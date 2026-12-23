"""User Client — publishes the selected microphone into the LiveKit room.

Publishes one track as `user` from local USB audio or Pepper’s internal array.
Also listens on the `pepper.state` LiveKit data topic for soft
mute/unmute commands from the orchestrator; muted frames are zeroed
rather than disconnecting, so the user's room presence stays stable
across mute toggles.

Resilient reconnect: the `_room_monitor_loop` watches for token
rotations (via the session snapshot), WebRTC state changes, and
stuck-in-reconnecting timeouts — any of them forces a clean
re-dispatch through `_run_once`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import sys
import time
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from livekit import rtc
from livekit.rtc import AudioResamplerQuality
from livekit.rtc.apm import AudioProcessingModule

from config import (
    SESSION_ACTIVITY_DEBOUNCE_SEC,
    USER_CLIENT_TEST_MODE,
    USER_MIC_BLOCKSIZE,
    USER_MIC_CHANNELS,
    USER_MIC_DEVICE,
    USER_MIC_RMS_THRESHOLD,
    USER_MIC_SAMPLE_RATE,
)
from session_trace import trace
from session import SessionWatcher, is_agent_participant

ROOT_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"
TOPIC_CHAT = "lk.chat"

# ── AEC (WebRTC AEC3 via LiveKit's AudioProcessingModule) ────────────
# Cancels Pepper's chest-speaker leak into the DJI mic so VAD-based
# voice barge-in can be re-enabled in the streaming workers without
# the agent interrupting itself. Reference signal is the agent's
# LiveKit audio track (subscribed below). APM hard-requires exactly
# 10 ms frames at 8/16/32/48 kHz, int16 interleaved.
#
# We pick 16 kHz because the agent's TTS track is already 16 kHz mono
# (no resample on the reference side) and STT plugins downstream
# resample to 16 kHz anyway. AEC3 at 16 kHz is ~3× cheaper than 48 kHz.
APM_SAMPLE_RATE = 16000
APM_FRAME_MS = 10
APM_SAMPLES_PER_FRAME = APM_SAMPLE_RATE * APM_FRAME_MS // 1000  # 160
APM_BYTES_PER_FRAME = APM_SAMPLES_PER_FRAME * 2                 # int16 mono
# `set_stream_delay_ms` is the playback→capture delay AEC3 uses as
# its initial hint. The internal delay estimator then adapts within
# a ±~200 ms window. transport_probe.py + the user-client ALSA stack
# put us at ~120 ms end-to-end (ssh+paplay ~25 ms + room reverb +
# mic ALSA tail). Override via env if your setup differs.
APM_STREAM_DELAY_MS = int(os.environ.get("APM_STREAM_DELAY_MS", "120"))


def _load_root_env() -> None:
    if ROOT_ENV_PATH.exists():
        load_dotenv(dotenv_path=ROOT_ENV_PATH, override=False)


class UserAudioClient:
    """Publishes the host microphone into the LiveKit room as `user`.

    Orchestrated entirely by the session file: on every token rotation
    or WebRTC disconnect we tear down and re-run `_run_once`. The
    microphone stream itself uses `sounddevice` → async queue →
    `rtc.AudioSource.capture_frame` so the audio callback never blocks
    on I/O.

    Mute is *soft*: `mic_muted=True` zeroes outgoing frame bytes rather
    than disconnecting. That keeps the participant present in the room
    (agent keeps its `participant_identity` binding) across toggles.
    """

    def __init__(self) -> None:
        _load_root_env()
        self.session_id = os.getenv("PEPPER_LLM_SESSION", "")
        self.internal = self.session_id.startswith(("C-", "D-", "E-"))
        self._meter = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._meter.setblocking(False)
        self._token_watcher = SessionWatcher("user")
        self.source: rtc.AudioSource | None = None
        self.room: rtc.Room | None = None
        self.audio_queue: asyncio.Queue[tuple[bytes, int, float]] | None = None
        self._last_activity_post_monotonic = 0.0
        self._frames_sent = 0
        self._last_audio_log_monotonic = 0.0
        self._peak_rms = 0.0
        self._last_level_post_monotonic = 0.0
        self._last_dbg_post_monotonic = 0.0
        self.test_mode = str(USER_CLIENT_TEST_MODE or "publish").strip().lower()
        self.mic_muted = False
        # ── AEC ─────────────────────────────────────────────────────
        # One APM per process. The C++ adaptive filter is the only
        # interesting state; it re-adapts on its own when the agent
        # track changes (new dispatch / variant swap), so we do not
        # recreate the APM on reconnect.
        self._apm = AudioProcessingModule(
            echo_cancellation=True,
            noise_suppression=not self.internal,  # Pepper's mic array already filters each mic.
            high_pass_filter=True,
            # DJI MIC MINI does its own AGC; enabling another stage
            # here would cause pumping under loud speech.
            auto_gain_control=False,
        )
        self._apm.set_stream_delay_ms(APM_STREAM_DELAY_MS)
        # Reference-loop bookkeeping. `reference_present` gates AEC on
        # the capture side: skip `process_stream` when no agent track
        # is subscribed (pass-through). Feeding zeros instead would
        # teach AEC3 a false "no echo" model that takes hundreds of ms
        # to forget once the real reference returns.
        self._reference_present: asyncio.Event | None = None
        self._reference_task: asyncio.Task | None = None
        self._reference_track_sid: str | None = None
        # Resampler + carry buffer: mic blocks arrive as 50 ms @ 48 kHz
        # float32; AEC + the LiveKit source want int16 @ 16 kHz in
        # exactly-10 ms frames. Resampler is created per-room (cleared
        # on reset) so its internal buffer cannot carry stale samples
        # across reconnects.
        self._resampler: rtc.AudioResampler | None = None
        self._aec_carry: bytearray = bytearray()
        self._component_state = ""
        self._component_detail = ""
        self._last_component_status_monotonic = 0.0
        self._reconnect_requested = asyncio.Event()
        self._reconnect_reason = ""
        self._snapshot_signature = ""
        self._connected_room_name = ""
        self._connected_identity = ""

    def _connection_state_name(self, room: rtc.Room | None = None) -> str:
        target = room or self.room
        if target is None:
            return "detached"
        try:
            return rtc.ConnectionState.Name(target.connection_state)
        except Exception:
            return str(getattr(target, "connection_state", "unknown"))

    def _build_snapshot_signature(self, snapshot: dict) -> str:
        return "|".join(
            [
                str(snapshot.get("roomName") or ""),
                str(snapshot.get("wsUrl") or ""),
                str(snapshot.get("token") or ""),
            ]
        )

    def _request_reconnect(self, reason: str) -> None:
        clean = " ".join(str(reason).strip().split()) or "reconnect_requested"
        if not self._reconnect_requested.is_set():
            print("[user_client] reconnect requested reason={}".format(clean))
            self._reconnect_reason = clean
        self._reconnect_requested.set()

    def _room_detail(self, extra: str = "") -> str:
        state_name = self._connection_state_name()
        parts = [
            "room={}".format(self._connected_room_name or "<none>"),
            "state={}".format(state_name),
            "identity={}".format(self._connected_identity or "<none>"),
            "mic={}".format("muted" if self.mic_muted else "live"),
            "frames={}".format(self._frames_sent),
        ]
        if self.room is not None:
            try:
                parts.append("remote={}".format(len(self.room.remote_participants)))
            except Exception:
                pass
        if extra:
            parts.append(extra)
        return " | ".join(parts)

    def _register_room_handlers(self, room: rtc.Room) -> None:
        @room.on("connected")
        def _on_connected() -> None:
            print("[user_client] room event connected")

        @room.on("connection_state_changed")
        def _on_connection_state_changed(connection_state) -> None:
            state_name = self._connection_state_name(room)
            print("[user_client] room state changed -> {}".format(state_name))
            if state_name == "CONN_DISCONNECTED":
                self._request_reconnect("livekit state disconnected")

        @room.on("reconnecting")
        def _on_reconnecting() -> None:
            print("[user_client] room event reconnecting")

        @room.on("reconnected")
        def _on_reconnected() -> None:
            print("[user_client] room event reconnected")

        @room.on("disconnected")
        def _on_disconnected(reason) -> None:
            print("[user_client] room event disconnected reason={}".format(reason))
            self._request_reconnect("livekit disconnected reason={}".format(reason))

        @room.on("data_received")
        def _on_data(packet) -> None:
            # Listen for runtime state broadcasts from the orchestrator.
            # The orchestrator is the single source of truth; we just reflect
            # the latest mic_muted it announces.
            if str(getattr(packet, "topic", "") or "") != "pepper.state":
                return
            try:
                msg = json.loads(getattr(packet, "data", b"") or b"")
            except (json.JSONDecodeError, UnicodeDecodeError):
                return
            new_muted = bool(msg.get("mic_muted", False))
            if new_muted != self.mic_muted:
                self.mic_muted = new_muted
                print(f"[user_client] mic_muted={new_muted} (via pepper.state)")

        # ── Agent-track subscription for AEC reference ──────────────
        # The room is created with `auto_subscribe=False` (see
        # `connect()` below) so we have to explicitly subscribe to the
        # agent's audio track. Track publications
        # are surfaced via `track_published`; the actual track object
        # arrives via `track_subscribed` — and only then can we open
        # the AudioStream that drives the reference loop.

        room.on("track_published", self._subscribe_to_agent_audio)

        @room.on("track_subscribed")
        def _on_track_subscribed(track, publication, participant) -> None:
            if getattr(track, "kind", None) != rtc.TrackKind.KIND_AUDIO:
                return
            if not is_agent_participant(participant):
                return
            identity = str(getattr(participant, "identity", "") or "")
            track_sid = str(getattr(track, "sid", "") or "")
            # Replace any prior reference task — old agent may still be
            # tearing down after a variant swap, and we always want
            # `process_reverse_stream` fed from the freshest track.
            old_task = self._reference_task
            if old_task is not None and not old_task.done():
                old_task.cancel()
            self._reference_track_sid = track_sid
            self._reference_task = asyncio.create_task(
                self._reference_loop(track, identity, track_sid)
            )

        @room.on("track_unsubscribed")
        def _on_track_unsubscribed(track, publication, participant) -> None:
            track_sid = str(getattr(track, "sid", "") or "")
            if track_sid != self._reference_track_sid:
                return
            print(f"[user_client] agent track unsubscribed sid={track_sid}")
            if self._reference_task is not None:
                self._reference_task.cancel()
            self._reference_task = None
            self._reference_track_sid = None
            if self._reference_present is not None:
                self._reference_present.clear()

    def _subscribe_to_agent_audio(self, publication, participant) -> None:
        if publication.kind == rtc.TrackKind.KIND_AUDIO and is_agent_participant(participant):
            publication.set_subscribed(True)

    def _agent_ready_for_text(self) -> bool:
        if not self.room:
            return False
        remote_participants = getattr(self.room, "remote_participants", None) or {}
        values = remote_participants.values() if hasattr(remote_participants, "values") else remote_participants
        return any(is_agent_participant(participant) for participant in values)

    async def _report_component_status(
        self,
        state: str,
        detail: str,
        healthy: bool,
        force: bool = False,
    ) -> None:
        """Log component status locally (no longer POSTs to session manager)."""
        now = time.monotonic()
        if (
            not force
            and state == self._component_state
            and detail == self._component_detail
            and (now - self._last_component_status_monotonic) < 4.0
        ):
            return
        self._component_state = state
        self._component_detail = detail
        self._last_component_status_monotonic = now
        print(f"[user-client] {state} - {detail} (healthy={healthy})")

    def _reset_runtime_state(self) -> None:
        # The published audio track now runs at APM_SAMPLE_RATE (16 kHz)
        # rather than the mic's native USER_MIC_SAMPLE_RATE (48 kHz) —
        # we resample inside `_audio_sender_loop` so frames hit AEC at
        # the rate it expects, and downstream STT also wants 16 kHz.
        self.source = rtc.AudioSource(
            APM_SAMPLE_RATE,
            USER_MIC_CHANNELS,
            # A burst after a Wi-Fi stall must not become seconds of turn latency.
            queue_size_ms=120 if self.internal else 1500,
        )
        self.audio_queue = asyncio.Queue(maxsize=12 if self.internal else 32)
        self._dropped_blocks = 0
        self.room = None
        self._last_activity_post_monotonic = 0.0
        self._frames_sent = 0
        self._last_audio_log_monotonic = 0.0
        self._peak_rms = 0.0
        self._last_level_post_monotonic = 0.0
        self._last_dbg_post_monotonic = 0.0
        self._reconnect_requested = asyncio.Event()
        self._reconnect_reason = ""
        self._connected_room_name = ""
        self._connected_identity = ""
        # Fresh AEC state per connection.
        self._reference_present = asyncio.Event()
        self._reference_task = None
        self._reference_track_sid = None
        self._resampler = None if USER_MIC_SAMPLE_RATE == APM_SAMPLE_RATE else rtc.AudioResampler(
            USER_MIC_SAMPLE_RATE,
            APM_SAMPLE_RATE,
            num_channels=USER_MIC_CHANNELS,
            # `QUICK` is the cheapest mode — Pi 5 has no problem with
            # `MEDIUM` but QUICK keeps total per-block work well under
            # one ms and is indistinguishable for 48k→16k speech.
            quality=AudioResamplerQuality.QUICK,
        )
        self._aec_carry = bytearray()

    def _resolve_sounddevice(self):
        import sounddevice as sd

        return sd

    async def _report_activity(self, level: float) -> None:
        now = time.monotonic()
        if now - self._last_activity_post_monotonic < SESSION_ACTIVITY_DEBOUNCE_SEC:
            return
        self._last_activity_post_monotonic = now
        print("[user_client] speech activity detected rms={:.4f}".format(level))

    async def _report_debug_event(self, event: str, **payload) -> None:
        details = " ".join(f"{k}={v}" for k, v in payload.items())
        print(f"[user_client] {event} {details}"[:200])

    async def _reference_loop(self, track, identity: str, track_sid: str) -> None:
        """Feed the agent's audio track into AEC as the reference signal.

        `AudioStream.from_track(..., frame_size_ms=10)` makes the FFI
        deliver pre-sliced 10 ms AudioFrames, exactly what
        `process_reverse_stream` requires — no manual buffering on the
        reference side. The task lives as long as the track stays
        subscribed; cancellation comes from `track_unsubscribed` or
        room disconnect.
        """
        stream = rtc.AudioStream.from_track(
            track=track,
            sample_rate=APM_SAMPLE_RATE,
            num_channels=USER_MIC_CHANNELS,
            frame_size_ms=APM_FRAME_MS,
        )
        if self._reference_present is not None:
            self._reference_present.set()
        print(
            f"[user_client] aec_reference active identity={identity} "
            f"sid={track_sid} rate={APM_SAMPLE_RATE} frame_ms={APM_FRAME_MS}"
        )
        frames = 0
        try:
            async for ev in stream:
                try:
                    self._apm.process_reverse_stream(ev.frame)
                except Exception as exc:
                    # A single bad frame should not kill the loop —
                    # log and continue so subsequent frames keep AEC3
                    # adapting.
                    print(f"[user_client] aec reverse frame err={exc!r}")
                    continue
                frames += 1
                if frames % 500 == 0:  # every ~5s @ 10ms frames
                    print(
                        f"[user_client] aec_reference heartbeat frames={frames}",
                        flush=True,
                    )
        except asyncio.CancelledError:
            pass
        finally:
            if self._reference_present is not None and self._reference_track_sid == track_sid:
                self._reference_present.clear()
            try:
                await stream.aclose()
            except Exception:
                pass
            print(
                f"[user_client] aec_reference stopped identity={identity} "
                f"frames={frames}"
            )

    async def _audio_sender_loop(self) -> None:
        """Mic → resample → AEC → publish.

        Pipeline per dequeued mic block (50 ms @ 48 kHz, int16 mono):
          1. Push raw int16 bytes through the resampler → list of
             AudioFrames at APM_SAMPLE_RATE (16 kHz).
          2. Concatenate the resampler's output bytes onto the carry
             buffer (the resampler does not guarantee output is a
             multiple of 10 ms, so we accumulate and slice ourselves).
          3. Slice the carry into 10 ms frames; for each frame:
             a. If a reference is live, run `process_stream` in-place
                (AEC + NS + HPF). Otherwise pass through — feeding
                zeros to AEC3 would teach it a false "no echo" model
                that takes hundreds of ms to forget.
             b. If `mic_muted` is True (set by pepper.state), zero
                the frame after AEC so production downstream sees
                silence but AEC still gets to adapt on the real mic
                audio. (Cheap belt-and-braces — the streaming setup
                no longer publishes mic_muted, but if production
                user_client config ever does, it still works.)
             c. Publish the frame to the LiveKit source.
        """
        max_wait = max_queue = meter_peak = 0.
        max_pending = 0
        while True:
            if self.audio_queue is None or self.source is None:
                await asyncio.sleep(0.1)
                continue
            frame_bytes, samples_per_channel, rms = await self.audio_queue.get()
            max_pending = max(max_pending, self.audio_queue.qsize())
            now = time.monotonic()
            meter_peak = max(meter_peak, rms)
            if now - self._last_level_post_monotonic >= 0.25:
                if self.session_id:
                    # Only one byte, no audio. The receiver exists only while
                    # the current tablet session has Live details open.
                    level = 0 if self.mic_muted else min(100, int(250 * meter_peak ** .5))
                    try:
                        self._meter.sendto(bytes([level]), "\0pepper-level-" + self.session_id)
                    except (ConnectionRefusedError, BlockingIOError):
                        pass  # Closed panel or a slow reader. Never delay audio.
                    except OSError as exc:
                        print(f"[user_client] meter unavailable: {exc}")
                meter_peak = 0.
                self._last_level_post_monotonic = now
                await self._report_debug_event("mic_level", level=rms)
            captured_rms = rms
            ref_on = bool(self._reference_present and self._reference_present.is_set())
            # Post-AEC level of what was actually published this block —
            # `captured_rms` is the raw mic, before AEC/NS/mute.
            sent_sq_sum = 0.0
            sent_samples = 0

            # Pepper already captures at the AEC rate. USB normally needs resampling.
            if self._resampler is None:
                self._aec_carry.extend(frame_bytes)
            else:
                try:
                    for af in self._resampler.push(bytearray(frame_bytes)):
                        self._aec_carry.extend(bytes(af.data))
                except Exception as exc:
                    print(f"[user_client] resampler push failed: {exc!r}")
                    continue

            # 3. Slice into exact 10 ms chunks and publish.
            offset = 0
            while len(self._aec_carry) - offset >= APM_BYTES_PER_FRAME:
                chunk = bytes(self._aec_carry[offset : offset + APM_BYTES_PER_FRAME])
                offset += APM_BYTES_PER_FRAME

                af = rtc.AudioFrame(
                    data=chunk,
                    sample_rate=APM_SAMPLE_RATE,
                    num_channels=USER_MIC_CHANNELS,
                    samples_per_channel=APM_SAMPLES_PER_FRAME,
                )
                # AEC: in-place modification of af.data. Skip when no
                # reference is subscribed (pass-through).
                if ref_on:
                    try:
                        self._apm.process_stream(af)
                    except Exception as exc:
                        # Keep publishing even if a single AEC call
                        # errors — better the agent hears raw mic than
                        # nothing at all.
                        print(f"[user_client] aec stream frame err={exc!r}")
                if self.mic_muted:
                    # Replace the AudioFrame contents with silence.
                    # AudioFrame.data is a memoryview; rebuild the
                    # frame from zeros to avoid mutating a possibly
                    # read-only buffer.
                    af = rtc.AudioFrame(
                        data=bytes(APM_BYTES_PER_FRAME),
                        sample_rate=APM_SAMPLE_RATE,
                        num_channels=USER_MIC_CHANNELS,
                        samples_per_channel=APM_SAMPLES_PER_FRAME,
                    )

                sent = np.frombuffer(bytes(af.data), dtype=np.int16).astype(np.float64) / 32768.0
                sent_sq_sum += float(np.sum(np.square(sent)))
                sent_samples += sent.size

                try:
                    before = time.monotonic()
                    await self.source.capture_frame(af)
                    max_wait = max(max_wait, (time.monotonic() - before) * 1000)
                    max_queue = max(max_queue, self.source.queued_duration * 1000)
                except Exception as exc:
                    print(f"[user_client] capture_frame err={exc!r}")
                    continue

                self._frames_sent += 1
                if self.internal and self._frames_sent % 100 == 1:
                    heartbeat = ROOT_ENV_PATH.parent / "services/data/pepper-mic-ready"
                    try:
                        heartbeat.with_suffix(".tmp").write_text(self.session_id)
                        heartbeat.with_suffix(".tmp").replace(heartbeat)
                    except OSError as exc:
                        print(f"[user_client] microphone heartbeat failed: {exc}")
                if self._frames_sent == 1:
                    trace("mic_published", source="pepper" if self.internal else "usb", rate=APM_SAMPLE_RATE)
                    print(
                        f"[user_client] first audio frame sent "
                        f"rate={APM_SAMPLE_RATE} samples={APM_SAMPLES_PER_FRAME} "
                        f"rms={rms:.4f} aec={'on' if ref_on else 'off'}"
                    )
                    self._last_audio_log_monotonic = now

            # Drop consumed bytes from the carry.
            if offset > 0:
                del self._aec_carry[:offset]

            if now - self._last_dbg_post_monotonic >= 0.1:
                self._last_dbg_post_monotonic = now
                sent_rms = (sent_sq_sum / sent_samples) ** 0.5 if sent_samples else 0.0
                print(
                    f"[mic_dbg] muted={self.mic_muted} captured_rms={captured_rms:.4f} "
                    f"sent_rms={sent_rms:.4f} aec={'on' if ref_on else 'off'}",
                    flush=True,
                )

            # Rolling stats / activity reporting use the input-block RMS
            # (computed once in the InputStream callback) which is
            # cheaper than recomputing per 10 ms slice and good enough
            # for heartbeat / threshold purposes.
            self._peak_rms = max(self._peak_rms, rms)
            if now - self._last_audio_log_monotonic >= 5.0 and self._frames_sent > 0:
                queued_ms = self.source.queued_duration * 1000.0
                trace("mic_queue", frames=self._frames_sent, queue_ms=round(queued_ms, 1),
                      max_queue_ms=round(max_queue, 1), max_publish_wait_ms=round(max_wait, 1),
                      max_pending_blocks=max_pending, dropped_blocks_total=self._dropped_blocks,
                      aec=ref_on, peak_rms=round(self._peak_rms, 4))
                max_wait = max_queue = 0.
                max_pending = 0
                print(
                    f"[user_client] audio heartbeat frames={self._frames_sent} "
                    f"queue_ms={queued_ms:.1f} last_rms={rms:.4f} "
                    f"peak_rms={self._peak_rms:.4f} aec={'on' if ref_on else 'off'} "
                    f"carry_bytes={len(self._aec_carry)}"
                )
                self._last_audio_log_monotonic = now
                self._peak_rms = rms
            if rms >= USER_MIC_RMS_THRESHOLD:
                await self._report_activity(rms)

    async def _control_loop(self) -> None:
        # No longer polls session-manager for mic state or pending texts.
        # Kept as a no-op coroutine so the task structure stays intact.
        while True:
            await asyncio.sleep(60)

    def _log_devices(self, sd) -> None:
        try:
            devices = sd.query_devices()
            print("[user_client] available capture devices:")
            for idx, device in enumerate(devices):
                max_in = int(device.get("max_input_channels", 0) or 0)
                if max_in > 0:
                    print(
                        "[user_client]   idx={} name={} in={} out={}".format(
                            idx,
                            device.get("name", ""),
                            max_in,
                            int(device.get("max_output_channels", 0) or 0),
                        )
                    )
        except Exception as exc:
            print("[user_client] failed to query audio devices: {}".format(exc))

    async def connect(self) -> None:
        if self.source is None:
            self._reset_runtime_state()
        snapshot = await self._token_watcher.wait_for_initial_token()
        self._snapshot_signature = self._build_snapshot_signature(snapshot)
        await self._report_component_status(
            "connecting_livekit",
            "room={} | url={} | generatedAt={}".format(
                snapshot["roomName"],
                snapshot["wsUrl"],
                snapshot.get("generatedAt") or "?",
            ),
            healthy=False,
            force=True,
        )
        print(
            "[user_client] connecting to LiveKit room={} url={} as={}".format(
                snapshot["roomName"],
                snapshot["wsUrl"],
                snapshot["identity"],
            )
        )
        room = rtc.Room()
        self._register_room_handlers(room)
        connect_options = rtc.RoomOptions(auto_subscribe=False)
        print(
            "[user_client] connect options auto_subscribe={}".format(
                connect_options.auto_subscribe
            )
        )
        await room.connect(snapshot["wsUrl"], snapshot["token"], connect_options)
        # The SDK seeds existing publications during connect without firing
        # track_published. Restore the echo reference when the mic rejoins.
        for participant in room.remote_participants.values():
            for publication in participant.track_publications.values():
                self._subscribe_to_agent_audio(publication, participant)
        local_identity = str(getattr(room.local_participant, "identity", "") or "")
        print(
            "[user_client] room.connect succeeded local_identity={}".format(
                local_identity or "<unknown>"
            )
        )
        publication = None
        if self.test_mode == "connect-only":
            print("[user_client] test mode connect-only: skipping track publish")
        else:
            print("[user_client] creating local audio track name=user-mic")
            local_track = rtc.LocalAudioTrack.create_audio_track("user-mic", self.source)
            print("[user_client] publishing local audio track")
            publish_options = rtc.TrackPublishOptions()
            publish_options.source = rtc.TrackSource.SOURCE_MICROPHONE
            publication = await room.local_participant.publish_track(
                local_track,
                publish_options,
            )
            print(
                "[user_client] publish_track succeeded sid={} source={}".format(
                    str(getattr(publication, "sid", "") or "")
                    ,
                    publish_options.source,
                )
            )
        self.room = room
        self._connected_room_name = snapshot["roomName"]
        self._connected_identity = snapshot["identity"]
        print(
            f"[user_client] connected room={snapshot['roomName']} "
            f"as={snapshot['identity']} track_sid={getattr(publication, 'sid', '') if publication else ''}"
        )
        await self._report_component_status(
            "ready_in_room",
            self._room_detail(
                "track_sid={}".format(getattr(publication, "sid", "") if publication else "")
            ),
            healthy=True,
            force=True,
        )

    async def _room_monitor_loop(self) -> None:
        _reconnecting_since: float | None = None
        RECONNECTING_TIMEOUT_SEC = 45.0
        while not self._reconnect_requested.is_set():
            await asyncio.sleep(1.0)
            latest_snapshot = self._token_watcher.latest_token_info()
            if latest_snapshot:
                latest_signature = self._build_snapshot_signature(latest_snapshot)
                if latest_signature != self._snapshot_signature:
                    self._request_reconnect(
                        "session snapshot changed generatedAt={}".format(
                            latest_snapshot.get("generatedAt") or "?"
                        )
                    )
                    continue
            room = self.room
            if room is None:
                self._request_reconnect("room handle missing")
                continue
            state_name = self._connection_state_name(room)
            if state_name == "CONN_CONNECTED":
                component_state = "streaming_audio" if self._frames_sent else "ready_in_room"
                healthy = True
                _reconnecting_since = None
            elif state_name == "CONN_RECONNECTING":
                component_state = "reconnecting_livekit"
                healthy = False
                if _reconnecting_since is None:
                    _reconnecting_since = time.monotonic()
                    print("[user_client] room entered CONN_RECONNECTING — starting timeout")
                elapsed = time.monotonic() - _reconnecting_since
                if elapsed >= RECONNECTING_TIMEOUT_SEC:
                    self._request_reconnect(
                        "stuck in CONN_RECONNECTING for {:.0f}s".format(elapsed)
                    )
                    continue
            elif state_name == "CONN_DISCONNECTED":
                component_state = "detached"
                healthy = False
                _reconnecting_since = None
            else:
                component_state = "connecting_livekit"
                healthy = False
                _reconnecting_since = None
            await self._report_component_status(
                component_state,
                self._room_detail(),
                healthy=healthy,
            )
            if not room.isconnected() or state_name == "CONN_DISCONNECTED":
                self._request_reconnect("room not connected")

    async def _run_once(self) -> None:
        if not self.internal and self.test_mode != "connect-only":
            sd = self._resolve_sounddevice()
            self._log_devices(sd)
            try:
                sd.check_input_settings(device=USER_MIC_DEVICE, channels=USER_MIC_CHANNELS,
                                        samplerate=USER_MIC_SAMPLE_RATE, dtype="float32")
            except (ValueError, sd.PortAudioError) as exc:
                # PortAudio caches its ALSA device list for the process lifetime.
                # Reopen it before joining the room so a late USB receiver can appear.
                print(f"[user_client] waiting for microphone {USER_MIC_DEVICE!r}: {exc}", flush=True)
                await asyncio.sleep(3)
                os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
        self._reset_runtime_state()
        await self.connect()
        sender_task = asyncio.create_task(self._audio_sender_loop())
        control_task = asyncio.create_task(self._control_loop())
        monitor_task = asyncio.create_task(self._room_monitor_loop())
        loop = asyncio.get_running_loop()

        def _callback(indata, frames, _time_info, status) -> None:
            if status:
                print(f"[user_client] input status={status}")
            mono = np.array(indata, copy=True).reshape(-1)
            rms = float(np.sqrt(np.mean(np.square(mono), dtype=np.float64)))
            pcm = np.clip(mono, -1.0, 1.0)
            frame_bytes = (pcm * 32767.0).astype(np.int16).tobytes()
            item = (frame_bytes, int(frames), rms)

            def _push() -> None:
                if self.audio_queue is None:
                    return
                if self.audio_queue.full():
                    try:
                        self.audio_queue.get_nowait()
                        self._dropped_blocks += 1
                    except asyncio.QueueEmpty:
                        pass
                try:
                    self.audio_queue.put_nowait(item)
                except asyncio.QueueFull:
                    pass

            if self.internal:
                _push()  # Pepper capture already runs on this event loop.
            else:
                loop.call_soon_threadsafe(_push)

        try:
            if self.test_mode == "connect-only":
                print("[user_client] connect-only mode active; keeping room open without microphone")
                while not self._reconnect_requested.is_set():
                    await self._report_component_status(
                        "ready_in_room",
                        self._room_detail("connect-only"),
                        healthy=True,
                    )
                    await asyncio.sleep(1)
                return
            if self.internal:
                import pepper_mic

                if USER_MIC_SAMPLE_RATE != pepper_mic.RATE or USER_MIC_CHANNELS != 1:
                    raise RuntimeError("Internal audio requires the Pepper microphone Compose override")
                await pepper_mic.capture(_callback, self._reconnect_requested)
                return
            print(f"[user_client] starting microphone device={USER_MIC_DEVICE!r} "
                  f"rate={USER_MIC_SAMPLE_RATE} blocksize={USER_MIC_BLOCKSIZE}")
            with sd.InputStream(samplerate=USER_MIC_SAMPLE_RATE, blocksize=USER_MIC_BLOCKSIZE,
                                device=USER_MIC_DEVICE, channels=USER_MIC_CHANNELS,
                                dtype="float32", callback=_callback):
                print("[user_client] microphone stream active")
                while not self._reconnect_requested.is_set():
                    await asyncio.sleep(1)
        finally:
            print("[user_client] shutting down user client")
            sender_task.cancel()
            control_task.cancel()
            monitor_task.cancel()
            # Stop the AEC reference loop too — otherwise it would
            # keep running against a soon-to-be-dead `Room` and spam
            # errors.
            if self._reference_task is not None:
                self._reference_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sender_task
            with contextlib.suppress(asyncio.CancelledError):
                await control_task
            with contextlib.suppress(asyncio.CancelledError):
                await monitor_task
            if self._reference_task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._reference_task
                self._reference_task = None
            if self._reference_present is not None:
                self._reference_present.clear()
            self._reference_track_sid = None
            if self.room:
                print("[user_client] disconnecting room")
                await self.room.disconnect()
                self.room = None
            if self.audio_queue is not None:
                self.audio_queue = None
            self.source = None
            self._resampler = None
            self._aec_carry = bytearray()

    async def run(self) -> None:
        await self._report_component_status("starting", "user client booting", healthy=False, force=True)
        while True:
            try:
                await self._report_component_status(
                    "waiting_for_session",
                    "awaiting token snapshot",
                    healthy=False,
                )
                await self._run_once()
                reason = self._reconnect_reason or "connection refresh"
                await self._report_component_status(
                    "reconnecting",
                    reason,
                    healthy=False,
                    force=True,
                )
                await asyncio.sleep(1)
            except Exception as exc:
                print(f"[user_client] service loop error={exc!r} - retrying in 3s")
                await self._report_component_status(
                    "degraded",
                    str(exc),
                    healthy=False,
                    force=True,
                )
                await asyncio.sleep(3)


async def main() -> None:
    client = UserAudioClient()
    try:
        await client.run()
    finally:
        client._meter.close()
        await client._report_component_status("stopping", "user client stopped", healthy=False, force=True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("Stopped by interrupt", flush=True)
