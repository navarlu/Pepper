"""One independent, cancellable motion decision per Mode C reply."""

import asyncio
import json
import re
import time
import unicodedata

from openai import AsyncOpenAI

from mode_c_prompts import EXTRA, INTENTS, MOTION
from session_trace import trace

MODEL = "gpt-6.2-sol"
DEADLINE = 2.0
TAIL_SEC = 0.8
STOP = re.compile(r"\b(stay still|keep still|stop moving|stop gesturing|don t move|do not move|"
                  r"freeze|hold still|no gestures|nehybej|nehybat|bez gest|negestikuluj|zustan (?:v klidu|stat|nehybne))\b")
RESUME = re.compile(r"\b(resume gestures|resume moving|move again|you can move|"
                    r"muzes se (?:zase |znovu )?hybat|zase gestikuluj|pokracuj v gestech)\b")


def normalized(text):
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return re.sub("[^a-z]+", " ", plain).strip()


def command(visitor):
    words = normalized(visitor)
    if re.fullmatch(r"(?:prosim |please )?(?:zamavej(?: mi)?|wave(?: to me)?)(?: prosim| please)?", words):
        return "Hey_1"
    if re.fullmatch(r"(?:prosim |please )?(?:prikyvni|kyvni hlavou|nod(?: your head)?)(?: prosim| please)?", words):
        return "Yes_2"
    return None


def quick_cue(visitor, reply):
    """Short exchanges where a network round trip can outlast the reply."""
    words = normalized(visitor)
    if re.fullmatch(r"(?:(?:ahoj|hello|hi) )?(?:pepper )?(?:slysis me|can you hear me)", words):
        if normalized(reply).startswith(("ano", "jo", "slys", "yes", "i can", "jasn")):
            return "Yes_2"
    if re.fullmatch(r"(?:ahoj|cau|dobry den|hello|hi|bye|na shledanou)(?: pepper)?", words):
        return "Hey_10"
    if re.fullmatch(r"(?:ahoj |hello )?(?:pepper |peppe )?(?:kdo jsi|who are you|predstav se mi)", words):
        return "Me_2"
    return None


class BodyController:
    def __init__(self, clips, play, busy):
        self.play = play
        self.busy = busy
        self.clips = clips
        self.prompt = MOTION + "\n".join(
            f"{name} ({clips[name]['duration_s']}s) {intent}"
            for name, intent in (INTENTS | EXTRA).items() if name != "Listening_1"
        )
        self.client = AsyncOpenAI(max_retries=0, timeout=DEADLINE)
        self.visitor = ""
        self.reply = ""
        self.recent = []
        self.last_play = 0.0
        self.pending = None
        self.still = self.closed = self.delegated = False
        self.started = None
        self.played = None

    def attach(self, session, duplex):
        duplex.on("openai_server_event_received", self.event)
        duplex.on("delegation_created", self.delegation)
        session.on("close", self.close)
        session.on("agent_state_changed", self.speech_state)

    def speech_state(self, event):
        if event.old_state == "speaking" and event.new_state != "speaking":
            self.cancel()

    def cancel(self):
        if self.pending and not self.pending.done():
            self.pending.cancel()

    def close(self, *_):
        if not self.closed:
            self.closed = True
            self.cancel()
            self.cleanup = asyncio.create_task(self.client.close())

    def delegation(self, *_):
        # A foreground tool (camera, directory, explicit motion or history)
        # owns this turn, even when it arrives after the first spoken word.
        self.delegated = True
        self.cancel()

    def event(self, event):
        if self.closed:
            return
        kind = event.get("type")
        delta = event.get("delta")
        if kind == "session.started":
            self.cancel()
            self.visitor = self.reply = ""
            self.started = None
            self.delegated = False
            self.played = None
        elif kind == "session.input_transcript.delta" and delta:
            if self.started is not None:
                if not any(c.isalnum() for c in delta):
                    return
                # Duplex transcripts can finish the last word after speech
                # starts. Keep this tail with the question it belongs to.
                if time.monotonic() - self.started > TAIL_SEC:
                    self.cancel()
                    self.visitor = self.reply = ""
                    self.started = None
                    self.delegated = False
                    self.played = None
            self.visitor = (self.visitor + delta)[-1000:]
            words = normalized(self.visitor)
            if words == "stop" or STOP.search(words):
                self.set_still(True)
            elif RESUME.search(words):
                self.set_still(False)
        elif kind == "session.output_transcript.delta" and delta and self.visitor:
            self.reply = (self.reply + delta)[:200]
            if self.started is not None or not any(c.isalnum() for c in delta):
                return
            self.started = time.monotonic()
            if self.delegated:
                trace("motion_skip", reason="delegated")
            elif self.still or RESUME.search(normalized(self.visitor)):
                trace("motion_skip", reason="still" if self.still else "resume")
            elif self.busy():
                trace("motion_skip", reason="busy")
            else:
                self.pending = asyncio.create_task(self.choose())

    def set_still(self, value):
        if self.still != value:
            self.still = value
            self.cancel()
            trace("motion_still", enabled=value)

    async def choose(self):
        started = time.monotonic()
        try:
            async with asyncio.timeout(DEADLINE):
                # Collect the opening words without delaying speech playback.
                await asyncio.sleep(.22)
                explicit = command(self.visitor)
                name = explicit or quick_cue(self.visitor, self.reply)
                source = "local" if name else MODEL
                if not name:
                    trace("motion_request", model=MODEL)
                    result = await self.client.responses.create(
                        model=MODEL, store=False, instructions=self.prompt,
                        input=json.dumps(dict(visitor=self.visitor, reply_start=self.reply,
                                              recent=self.recent), ensure_ascii=False),
                    )
                    name = result.output_text.strip() if result.status == "completed" else ""
            elapsed = round((time.monotonic() - started) * 1000)
            if self.closed or self.delegated or self.still or self.busy() or self.pending is not asyncio.current_task():
                trace("motion_skip", reason="superseded")
                return
            if name not in self.clips or name == "Listening_1":
                trace("motion_skip", reason="still" if name == "STILL" else "invalid", duration_ms=elapsed)
                return
            if not explicit and self.recent and self.recent[-1] == name and time.monotonic() - self.last_play < 12:
                trace("motion_skip", reason="repeat", gesture=name)
                return
            trace("motion_choice", gesture=name, source=source, duration_ms=elapsed)
            await self.play(name)
            self.played = name
            self.last_play = time.monotonic()
            self.recent = (self.recent + [name])[-3:]
        except asyncio.CancelledError:
            trace("motion_skip", reason="cancelled")
            raise
        except Exception as exc:
            trace("motion_failed", error=type(exc).__name__, status=getattr(exc, "status_code", None),
                  duration_ms=round((time.monotonic() - started) * 1000))
