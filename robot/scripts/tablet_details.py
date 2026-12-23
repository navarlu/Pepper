"""Small, opt-in snapshots for the tablet. Never send raw tool results or audio."""

import json
import logging
import socket
import time

log = logging.getLogger("ctu-mode.details")
KEY = "FEL/LLM/Details"
READ_LIMIT = 65536
SEQUENCE_PREFIXES = ("D-", "E-", "F-", "G-", "H-")


class Details:
    def __init__(self, directory):
        self.directory = directory
        self.request = ""
        self.pending = None
        self.last = None
        self.meter = None

    def close(self):
        if self.meter:
            self.meter.close()
            self.meter = None
        self.request = ""
        self.data = {}

    def _select(self, request):
        self.close()
        if not request:
            return
        self.request = request
        self.offset = 0
        self.data = {"session": request, "tools": [], "underruns": 0}
        self.last_level = 0
        # The user-client container shares the Pi's network namespace. An
        # abstract Unix datagram socket disappears automatically on close.
        self.meter = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.meter.setblocking(False)
        self.meter.bind("\0pepper-level-" + request)

    def _event(self, item):
        if item.get("session") != self.request:
            return
        event = item.get("event")
        if event == "transcript" and item.get("role") in ("user", "assistant"):
            self.data[item["role"]] = str(item.get("text") or "").strip()[-600:]
        elif event in ("agent_state", "user_state"):
            self.data[event] = item.get("state")
        elif event == "mic_queue":
            for key in ("queue_ms", "aec", "dropped_blocks_total"):
                self.data[key] = item.get(key)
        elif event == "mic_capture":
            self.data["channel"] = item.get("channel")
        elif event == "model_voice_onset" and item.get("model_speech_gap_ms") is not None:
            self.data["gap"] = item["model_speech_gap_ms"]
        elif event == "speaker_underrun":
            self.data["underruns"] += 1
        elif event == "tool_start":
            tool = {"id": item.get("call_id"), "name": item.get("name"), "status": "running"}
            rows = [tool]
            if tool["name"] == "play_gesture":
                args = json.loads(item.get("arguments") or "{}")
                if isinstance(args, dict):
                    tool["gesture"] = str(args.get("gesture", ""))[:40]
                    if args.get("follow_up"):
                        rows.append(dict(tool, gesture=str(args["follow_up"])[:40]))
            self.data["tools"] = (rows + self.data["tools"])[:3]
        elif event == "tool_end":
            # One gesture call can request two clips. Each gets its own later playback result.
            status = item.get("status")
            for tool in self.data["tools"]:
                if tool["id"] != item.get("call_id") or tool["status"] != "running":
                    continue
                if tool.get("gesture") and self.request.startswith(SEQUENCE_PREFIXES):
                    result = str(item.get("result") or "").lower()
                    if "skipped" in result or "unsupported" in result:
                        status = "skipped"
                    elif "requested" in result:
                        status = "pending"
                tool.update(status=status, ms=item.get("duration_ms"))
        elif event == "gesture_result":
            for tool in self.data["tools"]:
                if self.request.startswith(SEQUENCE_PREFIXES) and tool["status"] not in ("running", "pending"):
                    continue
                if tool.get("gesture") == item.get("gesture"):
                    tool.update(status=item.get("outcome"), ms=item.get("duration_ms"))
                    break

    def snapshot(self):
        try:
            with (self.directory / (self.request + ".jsonl")).open("rb") as stream:
                stream.seek(self.offset)
                chunk = stream.read(READ_LIMIT)
                # A writer may still be appending the last line.
                complete = chunk.rfind(b"\n") + 1
                self.offset += complete or (READ_LIMIT if len(chunk) == READ_LIMIT else 0)
                for line in chunk[:complete].splitlines():
                    try:
                        self._event(json.loads(line))
                    except (ValueError, TypeError, AttributeError) as exc:
                        log.warning("Skipping malformed diagnostic event: %s", exc)
        except FileNotFoundError:
            pass  # The worker may still be starting.
        for _ in range(16):
            try:
                level = self.meter.recv(1)
            except BlockingIOError:
                break
            if level:
                self.data["level"] = min(level[0], 100)
                self.last_level = time.monotonic()
        if time.monotonic() - self.last_level > 1:
            self.data["level"] = None
        return json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))

    def refresh(self, memory, request):
        try:
            if request != self.request:
                self._select(request)
                log.info("Tablet details %s", request or "off")
            if self.pending is not None:
                if not self.pending.isFinished():
                    return
                result, self.pending = self.pending, None
                result.value(0)
            payload = self.snapshot() if request else ""
            if payload != self.last:
                self.pending = memory.insertData(KEY, payload, _async=True)
                self.last = payload
        except Exception as exc:
            # Optional diagnostics must never trigger the focus-loss shutdown.
            self.last = None
            log.warning("Tablet details unavailable: %s", exc)
