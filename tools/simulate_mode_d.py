"""Run a paid GPT-Live trial with synthetic speech and no robot, room or audio hardware.

Use the environment in voice-agent/requirements-gpt-live.txt. From the project root
run `uv run --with-requirements voice-agent/requirements-gpt-live.txt python tools/simulate_mode_d.py`. Only TTS and the models use OpenAI.
The synthetic visitor PCM is cached under ignored tools/data for repeatable trials.
"""

import asyncio
import base64
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from livekit import rtc
from livekit.agents import AgentSession
from livekit.agents.voice import io
from openai import AsyncOpenAI

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "tools/data/mode_d"
VISITOR = (
    "Ahoj Pepper, kdo jsi a co tady děláš?",
    "Dokážeš mi ve třech větách vysvětlit, jak se robot učí pomáhat lidem?",
    "Které pohyby jsi právě udělala?",
)
RED_JPEG = base64.b64decode(  # Uniform red, 128 x 128. No camera access.
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIs"
    "IxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIy"
    "MjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCACAAIADASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAA"
    "AAb/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFgEBAQEAAAAAAAAAAAAAAAAAAAYH/8QAFBEBAAAAAAAAAAAAAAAA"
    "AAAAAP/aAAwDAQACEQMRAD8AiwEy3EAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAB/9k="
)
RATE = 24000
FRAME = RATE // 50  # 20 ms, signed 16-bit mono

sys.path[:0] = [str(ROOT / "voice-agent/src"), str(ROOT / "services/src")]
import agent_gpt_live as worker  # noqa: E402 (also loads the project's .env)
import body_controller  # noqa: E402
import conversation_events  # noqa: E402


async def visitor_pcm(text):
    path = CACHE / (hashlib.sha256(text.encode()).hexdigest() + ".pcm")
    if not path.exists():
        print(f"Generating visitor audio for {text!r}", flush=True)
        async with AsyncOpenAI(max_retries=0, timeout=30) as client:
            response = await client.audio.speech.create(
                model="gpt-4o-mini-tts", voice="alloy", input=text, response_format="pcm"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
    return path.read_bytes()


class Visitor(io.AudioInput):
    """Pace a continuous microphone stream, including silence during Pepper's speech."""

    def __init__(self):
        super().__init__(label="synthetic visitor")
        self.pcm = bytearray()
        self.tick = None

    async def __anext__(self):
        now = time.monotonic()
        self.tick = max(now, (self.tick or now) + FRAME / RATE)
        await asyncio.sleep(self.tick - now)
        chunk = self.pcm[:2 * FRAME]
        del self.pcm[:2 * FRAME]
        return rtc.AudioFrame(chunk.ljust(2 * FRAME, b"\x00"), RATE, 1, FRAME)


class Speaker(io.AudioOutput):
    """Consume Pepper's generated audio at playback speed without opening a device."""

    def __init__(self):
        super().__init__(label="silent speaker", capabilities=io.AudioOutputCapabilities(pause=False))
        self.duration = 0

    async def capture_frame(self, frame):
        await super().capture_frame(frame)
        if not self.duration:
            self.on_playback_started(created_at=time.time())
        self.duration += frame.duration
        await asyncio.sleep(frame.duration)

    def flush(self, interrupted=False):
        super().flush()
        if self.duration:
            self.on_playback_finished(playback_position=self.duration, interrupted=interrupted)
            self.duration = 0

    def clear_buffer(self):
        self.flush(interrupted=True)


def summarize(events):
    speaking = False
    starts = []
    speech_start = None
    for e in events:
        if e["event"] == "agent_state":
            speaking = e["state"] == "speaking"
            if speaking and speech_start is None:
                speech_start = e["ms"]
        if e["event"] == "sim_play":
            starts.append(dict(gesture=e["gesture"], ms=e["ms"], speaking=speaking))
    if speech_start is not None:
        for start in starts:
            start["from_speech_ms"] = start["ms"] - speech_start
    return dict(
        delegations=sum(e["event"] == "delegation" for e in events),
        calls=[e["name"] for e in events if e["event"] == "tool_start"],
        starts=starts,
        speech=[e["text"].strip() for e in events if e.get("role") == "assistant"],
        timeout=any(e["event"] == "sim_timeout" for e in events),
        completed=sum(e["event"] == "gesture_result" and e["outcome"] == "completed" for e in events),
    )


async def simulate(mode="D", instructions=None, prompts=VISITOR, *, quiet_seconds=0, agent_factory=worker.Pepper):
    samples = [(text, await visitor_pcm(text)) for text in prompts]
    visitor = Visitor()
    model = worker.create_model(mode)
    session = AgentSession(llm=model)
    session.input.audio = visitor
    session.output.audio = Speaker()
    agent = agent_factory(model=os.getenv("GPT_LIVE_MODEL", "gpt-live-1.1"), mode=mode)
    if instructions is not None:
        await agent.update_instructions(instructions)
    events = []
    begin = time.monotonic()
    loop = asyncio.get_running_loop()

    def trace(event, **fields):
        record = dict(event=event, ms=round(1000 * (time.monotonic() - begin)), **fields)
        events.append(record)
        print(json.dumps(record, ensure_ascii=False, default=str), flush=True)

    def backend_event(event):
        # The SDK normally hides backend error codes in structured log extras.
        inner = event.get("event") or {}
        if inner.get("type") == "response.output_item.done":
            item = inner.get("item") or {}
            if item.get("type") == "message" and item.get("role") == "assistant":
                text = "".join(part.get("text", "") for part in item.get("content", [])
                               if part.get("type") == "output_text")
                trace("sim_backend_message", text=text[:500])
            return
        if event["type"] == "error":
            error = event.get("error") or {}
        elif inner.get("type") in ("response.failed", "response.incomplete"):
            error = (inner.get("response") or {}).get("error") or {}
        else:
            return
        trace("sim_api_error", code=error.get("code"), param=error.get("param"),
              message=str(error.get("message", ""))[:250])

    def play(name, *, wait_seconds):
        loop.call_soon_threadsafe(partial(trace, "sim_play", gesture=name, duration=wait_seconds))
        time.sleep(wait_seconds)
        return 200, json.dumps(dict(ok=True, completed=True, name=name))

    summaries = []
    with (
        patch("bridge_client.urlopen", side_effect=AssertionError("Robot bridge forbidden")),
        patch.object(worker, "post_animation", new=play),
        patch("tools.realtime.look_at_scene.camera_snapshot", return_value=RED_JPEG),
        patch.object(worker, "camera_snapshot", return_value=RED_JPEG),
        patch("tools.realtime.lookup_person.udb_lookup_person", return_value={"matches": []}),
        patch("tools.realtime.look_at_scene.trace", new=trace),
        patch.object(worker, "trace", new=trace),
        patch.object(body_controller, "trace", new=trace),
        patch.object(conversation_events, "trace", new=trace),
    ):
        conversation_events.observe(session)
        try:
            await session.start(agent=agent)
            conversation_events.observe_duplex(agent.duplex_session)
            agent.duplex_session.on("openai_server_event_received", backend_event)
            agent.start_body(session)
            await asyncio.sleep(1)
            for text, pcm in samples:
                first = len(events)
                trace("sim_visitor", mode=mode, text=text)
                visitor.pcm.extend(pcm)
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.1)
                    if any(e["event"] in ("agent_closed", "agent_error") for e in events):
                        raise RuntimeError("GPT-Live session failed. Inspect the trace above.")
                    # After a delegated tool LiveKit can remain in "thinking" even
                    # after a complete answer. Wait for the assistant transcript
                    # and a quiet interval in case a spoken continuation follows.
                    replied = any(e.get("role") == "assistant" for e in events[first:])
                    quiet = time.monotonic() - begin - events[-1]["ms"] / 1000
                    grace = 3 if session.agent_state == "thinking" else 1.5
                    if (replied and not visitor.pcm and session.agent_state != "speaking"
                            and quiet > max(grace, quiet_seconds) and not agent._busy()):
                        break
                else:
                    trace("sim_timeout")
                summary = summarize(events[first:])
                trace("sim_summary", mode=mode, **summary)
                summaries.append(summary)
        finally:
            await session.aclose()
            await model.aclose()
            if agent._playback and not agent._playback.done():
                await agent._playback
    return summaries


if __name__ == "__main__":
    asyncio.run(simulate())
