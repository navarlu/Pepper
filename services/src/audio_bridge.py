"""
Audio Bridge — subscribes to agent audio in LiveKit and streams PCM
directly into Pepper's PulseAudio daemon via a persistent ssh+paplay
subprocess.

Tablet sessions keep the stream fed across pauses and send μ-law audio.
Standalone USB sessions use gated linear PCM. The bridge estimates drain after the last voiced
frame. Only PulseAudio's own stream events report a playback underrun.
"""

from __future__ import annotations

import asyncio
import audioop
import contextlib
import shutil
import subprocess
import time

from livekit import rtc

from config import (
    AGENT_TRACK_IDENTITY,
    LISTENER_IDENTITY,
    LIVEKIT_URL,
    PEPPER_DRAIN_TAIL_MS,
    PEPPER_PAPLAY_LATENCY_MS,
    PEPPER_SSH_HOST,
    PEPPER_SSH_PASSWORD,
    PEPPER_SSH_USER,
    PEPPER_STREAM_ATTENUATION,
    PEPPER_STREAM_RATE,
    SILENCE_GATE_HANGOVER_MS,
    SILENCE_GATE_RMS,
    SILENCE_GATE_TRACE,
    TOKEN_POLL_INTERVAL,
)
from session_trace import SESSION, TABLET_PREFIXES, trace
from session import SessionWatcher, is_agent_participant, post_debug_event

PAPLAY_RESPAWN_BACKOFF_SEC = 2.0
TOPIC_SPEECH = "pepper.speech"
INTERNAL = SESSION.startswith(TABLET_PREFIXES)
FRAME_MS = 40 if INTERNAL else 10
PRIME_MS = 120 if INTERNAL else 0


def _build_ssh_cmd() -> list[str]:
    """Construct the ssh+paplay command list.

    Tablet sessions send mono μ-law. Standalone USB sessions send linear 16-bit PCM.
    `--latency-msec=<n>` is honoured by PA on Pepper. ServerAliveInterval
    keeps the SSH session alive across long idle periods so the next
    utterance reuses the same pipe.
    """
    paplay_remote = (
        f"paplay --raw --format=s16le --rate={PEPPER_STREAM_RATE} "
        f"--channels=1 --latency-msec={PEPPER_PAPLAY_LATENCY_MS}"
    )
    if INTERNAL:
        # Keep pauses in the stream without doubling the traffic on Pepper's Wi-Fi.
        # Strip the verbose time counter on the robot, retaining PA events and errors.
        paplay_remote = (
            f"LC_ALL=C paplay --verbose --raw --format=ulaw --rate={PEPPER_STREAM_RATE} "
            f"--channels=1 --latency-msec={PEPPER_PAPLAY_LATENCY_MS} "
            r"2>&1 | sed -u 's/.*\r//;s/\x1b.*//;/^$/d' >&2"
        )
    ssh_opts = [
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
    ]
    target = f"{PEPPER_SSH_USER}@{PEPPER_SSH_HOST}"
    if PEPPER_SSH_PASSWORD:
        # Required because we authenticate by password; key-based auth
        # would skip sshpass and use the same command with no prefix.
        return ["sshpass", "-p", PEPPER_SSH_PASSWORD, "ssh", *ssh_opts, target, paplay_remote]
    return ["ssh", *ssh_opts, target, paplay_remote]


class AudioBridge:
    """Joins LiveKit as the `listener`, forwards the agent's audio
    straight into Pepper's PulseAudio via ssh+paplay.

    The long-lived paplay subprocess starts when the bridge joins the
    room and respawns if it dies. Silence between
    utterances does NOT close the pipe — paplay just waits on stdin.
    The pipe is only torn down on barge-in / stream-end / shutdown.
    """

    def __init__(self):
        self.livekit_url = LIVEKIT_URL
        self.token_watcher = SessionWatcher("listener", TOKEN_POLL_INTERVAL)
        self.target_identity = AGENT_TRACK_IDENTITY or None
        self.explicit_target_identity = bool(self.target_identity)
        self.room: rtc.Room | None = None
        self._connect_lock = asyncio.Lock()
        self._paplay_lock = asyncio.Lock()
        self._watch_task: asyncio.Task | None = None
        self._active_stream_keys: set[str] = set()
        self._stream_tasks: dict[str, asyncio.Task] = {}
        # Persistent ssh+paplay subprocess, opened when the bridge joins.
        self._paplay_proc: subprocess.Popen | None = None
        self._paplay_warn_logged = False
        # Silent keepalive frames must never postpone a drain or signal speech.
        self._primed = False
        self._last_voice_ts = 0.0
        self._first_sound_ts: float | None = None

    # ── paplay subprocess management ────────────────────────────────

    def _spawn_paplay(self) -> bool:
        """Launch one ssh+paplay subprocess. Returns True on success.

        Logs the first failure verbosely; subsequent failures are quiet
        until the next successful spawn (avoids log spam when Pepper
        is off).
        """
        if self._paplay_proc is not None and self._paplay_proc.poll() is None:
            return True

        if not PEPPER_SSH_PASSWORD and shutil.which("ssh") is None:
            print("[audio-bridge] ERROR: ssh binary missing and no password configured")
            return False
        if PEPPER_SSH_PASSWORD and shutil.which("sshpass") is None:
            print(
                "[audio-bridge] ERROR: sshpass binary missing. "
                "Install with `apt install sshpass` or remove "
                "PEPPER_SSH_PASSWORD to use key auth."
            )
            return False

        cmd = _build_ssh_cmd()
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                # stderr=PIPE so we can surface SSH errors on respawn;
                # PIPE buffers fill fast though, so we drain in a
                # background task.
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except FileNotFoundError as exc:
            if not self._paplay_warn_logged:
                print(f"[audio-bridge] ssh/sshpass not found: {exc!r}")
                self._paplay_warn_logged = True
            return False
        except Exception as exc:
            if not self._paplay_warn_logged:
                print(f"[audio-bridge] paplay spawn failed: {exc!r}")
                self._paplay_warn_logged = True
            return False

        self._paplay_proc = proc
        self._primed = False
        self._last_voice_ts = 0.0
        trace("speaker_pipe_started", pid=proc.pid, paplay_buffer_ms=PEPPER_PAPLAY_LATENCY_MS)
        self._paplay_warn_logged = False
        print(
            f"[audio-bridge] paplay spawned pid={proc.pid} "
            f"target={PEPPER_SSH_USER}@{PEPPER_SSH_HOST} "
            f"latency_ms={PEPPER_PAPLAY_LATENCY_MS}"
        )
        # Drain stderr so a chatty SSH banner doesn't block paplay.
        asyncio.create_task(self._drain_stderr(proc))
        return True

    async def _drain_stderr(self, proc: subprocess.Popen) -> None:
        """Read paplay/ssh stderr in a background thread executor and
        log meaningful lines. Stops when the proc exits."""
        loop = asyncio.get_running_loop()
        try:
            while proc.poll() is None:
                line = await loop.run_in_executor(
                    None, proc.stderr.readline if proc.stderr else (lambda: b"")
                )
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                if text.startswith("Stream underrun"):
                    if proc is self._paplay_proc:
                        trace("speaker_underrun", pid=proc.pid,
                              since_voice_ms=round((time.monotonic() - self._last_voice_ts) * 1000)
                              if self._last_voice_ts else None)
                elif text.startswith("Stream started"):
                    trace("speaker_playing", pid=proc.pid)
                # SSH host-key chatter is noisy and expected on first
                # connect; downgrade to a single info line.
                if "Permanently added" in text or "Warning: " in text:
                    continue
                print(f"[audio-bridge] paplay stderr: {text}")
        except Exception as exc:
            print(f"[audio-bridge] paplay stderr drain failed: {exc!r}")

    async def _ensure_paplay(self) -> bool:
        """Make sure paplay is up. Called before each PCM write."""
        proc = self._paplay_proc
        if proc is not None and proc.poll() is None:
            return True
        # Subprocess is missing or died — try one quick respawn.
        async with self._paplay_lock:
            proc = self._paplay_proc
            if proc is not None and proc.poll() is None:
                return True
            if proc is not None:
                # Reap the dead process.
                with contextlib.suppress(Exception):
                    proc.wait(timeout=0.1)
                self._paplay_proc = None
            return self._spawn_paplay()

    async def _write_paplay(self, pcm: bytes, *, voiced: bool) -> bool:
        """Write one chunk of mono int16 PCM to paplay. Returns False
        if the pipe died and a respawn didn't recover."""
        if not pcm:
            return True
        if not await self._ensure_paplay():
            return False
        proc = self._paplay_proc
        if proc is None or proc.stdin is None:
            return False
        try:
            # The SSH pipe is unbuffered. Backpressure must not block room events.
            started = time.monotonic()
            wire = audioop.lin2ulaw(pcm, 2) if INTERNAL else pcm
            # Seed the continuous stream once per SSH connection. Do not insert
            # extra silence between replies or allow the lead to grow over time.
            if INTERNAL and not self._primed:
                wire = b"\xff" * (PEPPER_STREAM_RATE * PRIME_MS // 1000) + wire
            written = await asyncio.to_thread(proc.stdin.write, wire)
            if written != len(wire):
                raise BrokenPipeError(f"short write {written}/{len(wire)}")
            now = time.monotonic()
            if now - started > .04:
                trace("speaker_write_stall", duration_ms=round((now - started) * 1000))
            if self._paplay_proc is not proc:
                return False
            self._primed = True
            if voiced:
                self._last_voice_ts = now
            if voiced and self._first_sound_ts is None:
                self._first_sound_ts = now
                asyncio.create_task(self._publish_speaker_first_sound(len(pcm)))
            return True
        except (BrokenPipeError, OSError, ValueError) as exc:
            trace("speaker_write_failed", error=type(exc).__name__)
            print(f"[audio-bridge] paplay pipe broken: {exc!r} — will respawn")
            with contextlib.suppress(Exception):
                proc.kill()
            if self._paplay_proc is proc:
                self._paplay_proc = None
            return False

    async def _close_paplay(self, reason: str) -> None:
        """Close paplay's stdin so PA drains, then wait briefly and
        kill the subprocess if it doesn't exit on its own. Used on
        flush, stream-cancel, shutdown."""
        async with self._paplay_lock:
            proc = self._paplay_proc
            if proc is None:
                return
            self._paplay_proc = None
            # Closing the pipe ends the current utterance — the next
            # one starts a fresh paplay process and must re-publish
            # `speaker_first_sound`.
            self._first_sound_ts = None
            print(f"[audio-bridge] closing paplay reason={reason} pid={proc.pid}")
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            loop = asyncio.get_running_loop()
            try:
                await asyncio.wait_for(
                    loop.run_in_executor(None, proc.wait), timeout=2.0
                )
            except asyncio.TimeoutError:
                with contextlib.suppress(Exception):
                    proc.kill()
            except Exception:
                with contextlib.suppress(Exception):
                    proc.kill()

    async def _flush_audio(self, reason: str) -> None:
        """Close the current stream and let paplay drain the buffered tail."""
        await self._close_paplay(reason)

    async def _publish_speaker_first_sound(self, first_chunk_bytes: int) -> None:
        """Tell the worker that SSH has accepted the first voiced bytes of
        the current agent utterance. Published over LiveKit so the
        experiment recorder can timestamp `pepper_first_sound`."""
        if self.room is None:
            return
        import json
        try:
            payload = json.dumps(
                {
                    "kind": "speaker_first_sound",
                    "ts": time.time(),
                    "first_chunk_bytes": first_chunk_bytes,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            await self.room.local_participant.publish_data(payload, topic=TOPIC_SPEECH)
        except Exception as exc:
            print(f"[audio-bridge] publish speaker_first_sound failed: {exc!r}")

    async def _publish_speaker_drained(self, reason: str) -> None:
        """Tell the worker that Pepper's speaker has actually drained.

        Published over LiveKit so the experiment worker's data_received
        handler (in `_pipeline.py`) can wake `send_message_to_user`. If
        the room isn't connected yet (very early in startup), the
        publish is silently skipped.
        """
        if self.room is None:
            return
        import json
        try:
            payload = json.dumps(
                {"kind": "speaker_drained", "reason": reason, "ts": time.time()},
                ensure_ascii=False,
            ).encode("utf-8")
            await self.room.local_participant.publish_data(payload, topic=TOPIC_SPEECH)
        except Exception as exc:
            print(f"[audio-bridge] publish speaker_drained failed: {exc!r}")

    async def _handle_drain_request(self) -> None:
        """Estimate drain from voiced audio, allowing for frames still in transit."""
        proc = self._paplay_proc
        if proc is None or proc.poll() is not None:
            self._first_sound_ts = None
            await self._publish_speaker_drained(reason="no_pipe")
            return
        requested = time.monotonic()
        tail = max(PEPPER_DRAIN_TAIL_MS, PEPPER_PAPLAY_LATENCY_MS + 50, PRIME_MS + FRAME_MS + 50) / 1000
        while self._paplay_proc is proc:
            remaining = max(requested, self._last_voice_ts) + tail - time.monotonic()
            if remaining <= 0:
                self._first_sound_ts = None
                trace("speaker_drain_estimate", wait_ms=round((time.monotonic() - requested) * 1000))
                await self._publish_speaker_drained(reason="paplay_tail_elapsed")
                return
            await asyncio.sleep(remaining)

    # ── LiveKit ──

    def _should_forward_audio(self, participant) -> tuple[bool, str]:
        identity = str(getattr(participant, "identity", "") or "")
        if identity == LISTENER_IDENTITY:
            return False, "skip_listener_identity"
        if self.explicit_target_identity:
            if identity == self.target_identity:
                return True, "explicit_identity_match"
            return False, "explicit_identity_mismatch"
        if self.target_identity and identity == self.target_identity:
            return True, "token_identity_match"
        if is_agent_participant(participant):
            return True, "agent_like_fallback"
        return False, "not_agent_like"

    async def _cancel_existing_streams(self, reason: str, keep_key: str | None = None) -> None:
        tasks_to_cancel = [
            (k, t) for k, t in list(self._stream_tasks.items())
            if keep_key is None or k != keep_key
        ]
        if not tasks_to_cancel:
            return
        print(f"[audio-bridge] Cancelling {len(tasks_to_cancel)} stale stream(s) reason={reason}")
        for _, task in tasks_to_cancel:
            task.cancel()
        for key, task in tasks_to_cancel:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            self._stream_tasks.pop(key, None)
            self._active_stream_keys.discard(key)
        await self._flush_audio(reason)

    def _register_speech_handler(self, room: rtc.Room) -> None:
        """Listen for `pepper.speech` data messages from the worker.

        The worker publishes `{"kind": "request_drain"}` after every
        `send_message_to_user` finishes its TTS playout. With paplay
        we resolve the drain locally (last write + tail) — no round
        trip to a robot-side bridge.
        """
        import json as _json

        @room.on("data_received")
        def _on_data(packet):
            topic = str(getattr(packet, "topic", "") or "")
            if topic != TOPIC_SPEECH:
                return
            try:
                msg = _json.loads(getattr(packet, "data", b"") or b"")
            except (_json.JSONDecodeError, UnicodeDecodeError):
                return
            if str(msg.get("kind", "")).lower() != "request_drain":
                return
            asyncio.create_task(self._handle_drain_request())

    def _register_track_handler(self, room: rtc.Room) -> None:
        @room.on("track_subscribed")
        def on_track(track, publication, participant):
            if track.kind != rtc.TrackKind.KIND_AUDIO:
                return
            participant_identity = str(getattr(participant, "identity", "") or "")
            publication_sid = str(getattr(publication, "sid", "") or "")
            track_sid = str(getattr(track, "sid", "") or "")
            stream_key = f"{participant_identity}:{publication_sid or track_sid or id(track)}"

            allow, reason = self._should_forward_audio(participant)
            if not allow:
                print(f"[audio-bridge] Ignoring audio from '{participant_identity}' ({reason})")
                return
            if stream_key in self._active_stream_keys:
                return
            self._active_stream_keys.add(stream_key)
            print(f"[audio-bridge] Forwarding audio from '{participant_identity}' ({reason}) key={stream_key}")

            audio_stream = rtc.AudioStream.from_track(
                track=track,
                sample_rate=PEPPER_STREAM_RATE,
                num_channels=1,
                frame_size_ms=FRAME_MS,
            )

            async def stream_task():
                frame_count = 0
                bytes_sent = 0
                start_ts = time.monotonic()
                # Silence-gate state. LiveKit AgentSession publishes a
                # continuous audio track; below the threshold past
                # hangover we drop the frame so paplay's stdin doesn't
                # see continuous silence (cheap, but keeps the wire
                # quiet and makes barge-in detection more reliable).
                gate_enabled = SILENCE_GATE_RMS > 0
                gate_open = True
                last_voiced_ts = time.monotonic()
                silence_dropped = 0
                voiced_forwarded = 0
                trace_frame_idx = 0
                last_frame = last_voice = None
                trace("speaker_subscribed", track=stream_key, rate=PEPPER_STREAM_RATE,
                      paplay_buffer_ms=PEPPER_PAPLAY_LATENCY_MS, encoding="ulaw" if INTERNAL else "s16le",
                      gate_enabled=gate_enabled, frame_ms=FRAME_MS, prime_ms=PRIME_MS)
                hangover_sec = max(0.0, SILENCE_GATE_HANGOVER_MS / 1000.0)
                try:
                    await self._cancel_existing_streams(reason="new_agent_stream", keep_key=stream_key)
                    async for event in audio_stream:
                        frame = event.frame
                        raw = bytes(frame.data)
                        if not raw:
                            continue

                        # Silence-gate (cheap RMS on raw 16-bit mono).
                        received = time.monotonic()
                        rms = audioop.rms(raw, 2)
                        if last_frame is not None and received - last_frame > .06:
                            trace("speaker_frame_gap", interval_ms=round((received - last_frame) * 1000),
                                  previous_gate_open=gate_open)
                        last_frame = received
                        voiced = rms >= max(20, SILENCE_GATE_RMS)
                        onset = voiced and (last_voice is None or received - last_voice > .5)
                        if voiced:
                            last_voice = received
                        if gate_enabled:
                            if SILENCE_GATE_TRACE:
                                trace_frame_idx += 1
                                if trace_frame_idx % 5 == 0:
                                    print(
                                        f"[audio-bridge] trace key={stream_key} "
                                        f"rms={rms} gate_open={gate_open} "
                                        f"silence_dropped={silence_dropped}"
                                    )
                            if rms >= SILENCE_GATE_RMS:
                                last_voiced_ts = time.monotonic()
                                if not gate_open:
                                    print(
                                        f"[audio-bridge] gate_open key={stream_key} "
                                        f"after_silence_frames={silence_dropped} rms={rms}"
                                    )
                                    silence_dropped = 0
                                gate_open = True
                            elif (time.monotonic() - last_voiced_ts) > hangover_sec:
                                gate_open = False
                            if not gate_open:
                                silence_dropped += 1
                                if silence_dropped == 1:
                                    print(
                                        f"[audio-bridge] gate_close key={stream_key} "
                                        f"hangover_ms={SILENCE_GATE_HANGOVER_MS} rms={rms}"
                                    )
                                continue

                        sampwidth = 2
                        mono = audioop.mul(raw, sampwidth, PEPPER_STREAM_ATTENUATION)

                        frame_count += 1
                        voiced_forwarded += 1
                        bytes_sent += len(mono) // 2 if INTERNAL else len(mono)

                        if frame_count == 1:
                            print(
                                f"[audio-bridge] First audio frame from '{participant_identity}' "
                                f"({len(mono)} bytes) gate_rms={SILENCE_GATE_RMS}"
                            )
                            post_debug_event("agent_speaking", active=True)
                        elif frame_count % 200 == 0:
                            elapsed = max(1e-6, time.monotonic() - start_ts)
                            kbps = (bytes_sent * 8.0 / 1000.0) / elapsed
                            print(
                                f"[audio-bridge] heartbeat key={stream_key} "
                                f"voiced_frames={voiced_forwarded} silence_dropped={silence_dropped} "
                                f"kbps={kbps:.1f}"
                            )

                        ok = await self._write_paplay(mono, voiced=voiced)
                        if onset:
                            trace("speaker_voice_onset", track=stream_key, rms=rms, write_ok=ok,
                                  bridge_ms=round((time.monotonic() - received) * 1000, 1))
                        if not ok and frame_count <= 1:
                            print(
                                f"[audio-bridge] dropping audio — paplay unavailable "
                                f"(retry on next frame)"
                            )

                except asyncio.CancelledError:
                    print(f"[audio-bridge] Cancelled stream for '{participant_identity}' key={stream_key}")
                    raise
                finally:
                    self._active_stream_keys.discard(stream_key)
                    self._stream_tasks.pop(stream_key, None)
                    print(f"[audio-bridge] Audio OFF from '{participant_identity}' frames={frame_count} bytes={bytes_sent}")
                    post_debug_event("agent_speaking", active=False)
                    # Flush on stream-end so the next utterance opens
                    # a fresh paplay pipe. Cheap (<100 ms).
                    await self._flush_audio("stream_end")

            self._stream_tasks[stream_key] = asyncio.create_task(stream_task())

    async def _connect_room(
        self,
        token: str,
        room_name: str | None,
        ws_url: str | None = None,
        target_identity: str | None = None,
    ) -> None:
        async with self._connect_lock:
            current_token = token
            current_ws_url = ws_url
            if ws_url:
                self.livekit_url = str(ws_url).strip() or self.livekit_url
            if target_identity and not self.explicit_target_identity:
                self.target_identity = str(target_identity).strip() or self.target_identity

            if self.room:
                try:
                    await self.room.disconnect()
                except Exception as exc:
                    print(f"[audio-bridge] Warning disconnecting room: {exc}")
                self.room = None

            while True:
                self.room = rtc.Room()
                self._register_speech_handler(self.room)
                self._register_track_handler(self.room)
                try:
                    await self.room.connect(self.livekit_url, current_token)
                    print(f"[audio-bridge] Connected to LiveKit room '{room_name}' via {self.livekit_url}")
                    return
                except Exception as exc:
                    print(f"[audio-bridge] LiveKit connect failed: {exc} — retrying in 3s")
                    self.room = None
                    await asyncio.sleep(3.0)

    async def _on_token_change(self, info: dict) -> None:
        print(f"[audio-bridge] Token change detected — reconnecting room")
        await self._cancel_existing_streams(reason="token_change")
        await self._connect_room(
            info["token"],
            info.get("roomName"),
            ws_url=info.get("wsUrl"),
            target_identity=info.get("agentIdentity"),
        )

    async def run(self) -> None:
        print("[audio-bridge] Starting audio bridge...")

        info = await self.token_watcher.wait_for_initial_token()
        print(f"[audio-bridge] Using identity '{info.get('identity')}' for room '{info.get('roomName')}'")
        await self._connect_room(
            info["token"],
            info.get("roomName"),
            ws_url=info.get("wsUrl"),
            target_identity=info.get("agentIdentity"),
        )
        self._watch_task = asyncio.create_task(
            self.token_watcher.watch(self._on_token_change)
        )

        try:
            # Pay the SSH handshake cost while the worker is starting.
            await self._ensure_paplay()
            while True:
                await asyncio.sleep(PAPLAY_RESPAWN_BACKOFF_SEC)
        finally:
            await self._cancel_existing_streams(reason="audio_bridge_shutdown")
            if self._watch_task:
                self._watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._watch_task
            if self.room:
                await self.room.disconnect()
            await self._close_paplay("shutdown")
            print("[audio-bridge] Stopped.")


async def main():
    bridge = AudioBridge()
    await bridge.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped by interrupt", flush=True)
