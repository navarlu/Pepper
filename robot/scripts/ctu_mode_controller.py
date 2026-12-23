#!/usr/bin/env python3
"""Own the Pi conversation services while Pepper's receptionist has focus.

The robot's native behavior handles its own physical exit button. This process
never changes Pepper's focus or motion; it only reconciles the Pi-side services.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import threading
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
from urllib.parse import urlsplit

from tablet_details import Details

PROJECT = Path(__file__).resolve().parents[2]
FOCUS = "fel-receptionist/behavior_1"
CONVERSATION_WORKERS = ("user-client", "audio-bridge")
SERVICES = ("dispatcher", "tablet-server") + CONVERSATION_WORKERS
READY_FILE = PROJECT / "services/data/llm-agent-ready"
MIC_READY = PROJECT / "services/data/pepper-mic-ready"
PEPPER_MIC_PREFIXES = ("C-", "D-", "E-")
MIC_OVERRIDE = ("-f", str(PROJECT / "docker/docker-compose.pepper-mic.yml"))
POLL_SEC = 0.3
RECONNECT_SEC = 1.0
RETRY_SEC = 2.0
QI_CONNECT_MS = 2500
QI_CALL_MS = 3000
FOCUS_GRACE_SEC = 8.0
WORKER_HEALTH_URL = "http://127.0.0.1:8081/"
WORKER_HEALTH_BUDGET_SEC = 20.0
COMPOSE_TIMEOUT_SEC = 90
COMPOSE = (
    "/usr/bin/docker", "compose", "--env-file", str(PROJECT / ".env"),
    "-f", str(PROJECT / "docker" / "docker-compose.yml"),
)
log = logging.getLogger("ctu-mode")


def pepper_url() -> str:
    """Read the one needed dotenv key without executing or exporting the file."""
    value = None
    with (PROJECT / ".env").open(encoding="utf-8") as env_file:
        for line in env_file:
            match = re.match(r"^\s*(?:export\s+)?PEPPER_QI_URL\s*=\s*(.*?)\s*$", line)
            if match:
                parts = shlex.split(match.group(1), comments=True)
                if len(parts) != 1:
                    raise ValueError("PEPPER_QI_URL must be a single URL in .env")
                value = parts[0]
    if not value:
        raise ValueError("PEPPER_QI_URL is missing from .env")
    parsed = urlsplit(value)
    if parsed.scheme != "tcp" or not parsed.hostname or not parsed.port:
        raise ValueError("PEPPER_QI_URL must be tcp://host:port")
    return value


class ServiceController:
    """Run Compose actions serially, without blocking observation of focus."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._desired = ""  # fail closed until focus is confirmed
        self._applied: str | None = None  # reconcile existing containers on startup
        self._revision = 0
        self._pending_stop = True
        self._closing = False
        self._worker = threading.Thread(target=self._run, name="compose-controller")

    def start(self) -> None:
        self._worker.start()

    def select(self, request: str) -> None:
        with self._condition:
            if self._closing or request == self._desired:
                return
            if self._desired:
                # A confirmed exit must stop the old session even if the
                # visitor re-enters before the current Compose call returns.
                self._pending_stop = True
            self._desired = request
            self._revision += 1
            self._condition.notify_all()
        log.info("Conversation desired: %s", request or "inactive")

    def close(self) -> None:
        with self._condition:
            self._closing = True
            self._desired = ""
            self._revision += 1
            self._condition.notify_all()
        self._worker.join()

    @staticmethod
    def _compose(*args: str, request: str = "") -> bool:
        try:
            override = MIC_OVERRIDE if request.startswith(PEPPER_MIC_PREFIXES) else ()
            subprocess.run(COMPOSE + override + args, cwd=PROJECT, check=True, timeout=COMPOSE_TIMEOUT_SEC,
                           env={**os.environ, "PEPPER_LLM_SESSION": request})
            return True
        except (subprocess.SubprocessError, OSError) as exc:
            log.warning("Compose %s failed: %s", args[0], exc)
            return False

    def _still_active(self, revision: int) -> bool:
        with self._condition:
            return (not self._closing and self._desired and not self._pending_stop
                    and self._revision == revision)

    def _wait_for_worker(self, revision: int) -> bool:
        # LiveKit's production worker serves an HTTP health check on port 8081.
        # Do not inherit an HTTP proxy for this localhost-only readiness check.
        opener = build_opener(ProxyHandler({}))
        deadline = time.monotonic() + WORKER_HEALTH_BUDGET_SEC
        while self._still_active(revision) and time.monotonic() < deadline:
            try:
                with opener.open(WORKER_HEALTH_URL, timeout=0.7) as resp:
                    healthy = resp.status == 200 and resp.read(32).strip() == b"OK"
            except (URLError, OSError):
                healthy = False
            if healthy:
                log.info("Agent worker health check ready")
                return True
            with self._condition:
                self._condition.wait_for(lambda: not self._still_active(revision), timeout=0.25)
        if self._still_active(revision):
            log.warning("Agent worker health check timed out; retrying startup")
        return False

    def _reconcile(self, request: str, revision: int) -> bool:
        action = "start" if request else "stop"
        log.info("Reconcile: %s conversation services", action)
        if request:
            try:
                directory = PROJECT / "services/data/conversations"
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                # Create the trace as the Pi operator before root-owned containers append.
                with open(directory / f"{request}.jsonl", "a", encoding="utf-8",
                          opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600)) as stream:
                    stream.write(json.dumps({"ts_ms": time.time_ns() // 1_000_000,
                                             "session": request, "event": "controller_start"}) + "\n")
            except OSError as exc:
                log.warning("Cannot prepare conversation logs: %s", exc)
            # Keep the agent container independent of the selected session.
            # When warm, dispatch and audio setup can run concurrently.
            if not self._compose("up", "-d", "agent", "bridge"):
                return False
            if not self._wait_for_worker(revision) or not self._still_active(revision):
                return False
            if not self._compose("up", "-d", "--no-deps", *CONVERSATION_WORKERS,
                                 "dispatcher", request=request):
                return False
        else:
            # Stop the re-dispatch loop and audio clients before deleting
            # the room. Never allow a new selection past a failed cleanup.
            if not self._compose("stop", "-t", "3", *SERVICES):
                return False
            if not self._compose("up", "-d", "orchestrator", "bridge"):
                return False
            if not self._compose("exec", "-T", "orchestrator", "uv", "run", "python",
                                 "services/src/close_tablet_room.py"):
                return False
            for marker in (READY_FILE, MIC_READY):
                marker.unlink(missing_ok=True)
            if not self._closing and not self._compose("up", "-d", "agent"):
                return False
        log.info("Conversation services %s", "started" if request else "stopped")
        return True

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(
                    lambda: self._closing or self._pending_stop or self._applied != self._desired
                )
                target = "" if self._pending_stop else self._desired
                revision = self._revision
                closing = self._closing
            # Always reconcile to stopped on shutdown, even if we thought the
            # services were already stopped (an earlier command may have failed).
            success = self._reconcile(target, revision)
            if closing:
                if not self._compose("stop", "-t", "5", "agent") or not success:
                    log.error("Shutdown could not confirm conversation services stopped")
                return
            with self._condition:
                # A failed Compose command may have partially applied. Do not
                # assume the old state, even if focus changed during the call.
                self._applied = target if success else None
                if success and not target:
                    self._pending_stop = False
                if not success:
                    self._condition.wait_for(
                        lambda: self._closing or self._revision != revision,
                        timeout=RETRY_SEC,
                    )


def speech_status() -> str:
    """Inspect the actual speech containers, including after an external stop."""
    try:
        result = subprocess.run(COMPOSE + ("ps", "--services", "--status=running"),
                                check=True, capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Cannot inspect speech containers: %s", exc)
        return "unavailable"
    running = set(result.stdout.splitlines())
    required = {"livekit", "orchestrator", "dispatcher", "agent", *CONVERSATION_WORKERS}
    if not running.intersection(CONVERSATION_WORKERS + ("dispatcher",)):
        return "idle"
    if not required.issubset(running):
        return "partial"
    return "running"


def observe_focus(url: str, controller: ServiceController, exiting: threading.Event) -> None:
    import qi

    session = None
    memory = None
    details = Details(PROJECT / "services/data/conversations")
    next_status = 0.0
    published_ready = None
    last_focus = None
    last_error = None
    last_active_seen = None

    def timeout_ms(default: int) -> int:
        if last_active_seen is None:
            return default
        remaining_ms = int((FOCUS_GRACE_SEC - (time.monotonic() - last_active_seen)) * 1000)
        return min(default, max(100, remaining_ms))

    def expire_grace() -> None:
        nonlocal last_active_seen
        if last_active_seen is not None and time.monotonic() - last_active_seen >= FOCUS_GRACE_SEC:
            log.warning("Pepper focus unavailable for %.0fs; stopping conversation", FOCUS_GRACE_SEC)
            controller.select("")
            last_active_seen = None

    try:
        while not exiting.is_set():
            expire_grace()
            try:
                if memory is None:
                    session = qi.Session()
                    session.connect(url, _async=True).value(timeout_ms(QI_CONNECT_MS))
                    memory = session.service("ALMemory", _async=True).value(timeout_ms(QI_CALL_MS))
                    published_ready = None
                    details.last = details.pending = None
                    log.info("Connected to Pepper")
                # Focus is the menu's authoritative state, so do not infer it
                # from the last successful bumper event or running processes.
                # NAOqi mirrors the focused activity into ALMemory. Reading it
                # together with the selection avoids waiting on a busy Life service.
                focus, selected, details_for = memory.getListData(
                    ["AutonomousLife/FocusedActivity", "FEL/LLM/Request", "FEL/LLM/DetailsFor"], _async=True
                ).value(timeout_ms(QI_CALL_MS))
                if focus != last_focus:
                    log.info("Pepper focused activity: %s", focus or "(none)")
                    last_focus = focus
                last_error = None
                request = ""
                if focus == FOCUS and isinstance(selected, str) and re.fullmatch(r"[ABCDE]-[0-9]{10,16}-[0-9]{1,6}", selected):
                    request = selected
                if request != controller._desired:
                    next_status = 0.0
                controller.select(request)
                details.refresh(memory, request if details_for == request else "")
                last_active_seen = time.monotonic() if request else None
                if focus == FOCUS:
                    if time.monotonic() >= next_status:
                        state = speech_status()
                        try:
                            if request.startswith(PEPPER_MIC_PREFIXES):
                                missing_mic = not (
                                    time.time() - MIC_READY.stat().st_mtime < 4
                                    and MIC_READY.read_text() == request
                                )
                            else:
                                missing_mic = "capture" not in Path("/proc/asound/pcm").read_text()
                        except FileNotFoundError:
                            missing_mic = True
                        sample = json.dumps([time.monotonic_ns(), state, missing_mic])
                        memory.insertData("FEL/LLM/SpeechStatus", sample, _async=True).value(timeout_ms(QI_CALL_MS))
                        next_status = time.monotonic() + (0.8 if request and state != "running" else 3)
                    ready = ""
                    if request:
                        try:
                            if time.time() - READY_FILE.stat().st_mtime < 6 and READY_FILE.read_text() == request:
                                ready = request
                        except FileNotFoundError:
                            pass
                    if ready != published_ready:
                        next_status = 0.0
                        memory.insertData("FEL/LLM/Ready", ready, _async=True).value(timeout_ms(QI_CALL_MS))
                        published_ready = ready
                else:
                    next_status = 0.0
                    published_ready = None
                exiting.wait(POLL_SEC)
            except Exception as exc:
                if str(exc) != last_error:
                    log.warning("Pepper focus unavailable: %s", exc)
                    last_error = str(exc)
                expire_grace()
                if last_active_seen is None:
                    controller.select("")
                # A single slow qi result is not proof of a disconnected
                # session. Retry the existing proxy during the grace period.
                # Other failures trigger a fresh session immediately.
                if last_active_seen is not None and memory is not None and "timeout" in str(exc).lower():
                    exiting.wait(POLL_SEC)
                    continue
                memory = None
                if session is not None:
                    try:
                        session.close()
                    except Exception:
                        pass
                    session = None
                exiting.wait(RECONNECT_SEC)
    finally:
        details.close()
        controller.select("")
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [ctu-mode] %(levelname)s %(message)s")
    url = pepper_url()
    exiting = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: exiting.set())
    controller = ServiceController()
    controller.start()
    try:
        observe_focus(url, controller, exiting)
    finally:
        controller.close()


if __name__ == "__main__":
    main()
