"""GPT-Live speech-to-speech worker with backend-selected Pepper gestures."""

import asyncio
import base64
import json
import logging
import os
import time
from pathlib import Path
from typing import Literal, get_args

from dotenv import load_dotenv
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, cli, function_tool, llm, room_io
from livekit.plugins import openai

load_dotenv(Path(__file__).resolve().parents[2] / '.env', override=False)
from conversation_events import observe, observe_duplex
import mode_c_prompts
import mode_d_prompts
import mode_e_catalog
import mode_f
from body_controller import BodyController, MODEL, STOP, RESUME, normalized
import session_trace
from session_trace import trace
from bridge_client import camera_snapshot, post_animation  # noqa: E402 (reads bridge URL at import)
from tools.realtime.lookup_person import lookup_person  # noqa: E402
from tools.realtime.look_at_scene import look_at_scene  # noqa: E402

logger = logging.getLogger('pepper.gpt-live')
server = AgentServer(num_idle_processes=1)

PEPPER_FACTS = """You are in Matěj Hoffmann’s Humanoids Lab at ČVUT FEL, Karlovo náměstí."""

VOICE_INSTRUCTIONS = """You are Pepper, a humanoid robot. Talk naturally with the person in front of you.
Start in Czech and follow their language. Keep replies brief and listen when interrupted.

Facts about you
{facts}

Body language
Your backend controls your body. Initiate gestures yourself, even when nobody asks you to move.
Delegate at the start of a meaningful moment, before saying the matching words. Keep talking
naturally while the backend works. Start with the actual answer, never a request to wait.
Do not narrate the movement or acknowledge a handoff, even briefly.

When you introduce yourself or describe your own role, {handoff} with "introducing myself".
When greeting someone, {handoff} with "greeting". When offering two alternatives,
{handoff} with "offering a choice". When a visitor shares a success such as passing an exam,
{handoff} with "celebrating good news" as you congratulate them. For other moments, use the
same approach when explaining a point or expressing uncertainty.
While listening to a longer story, you may {handoff} once to show attention without speaking.
Choose one salient cue per thought. Skip filler, repeated cues and routine factual replies.
Respect requests to stay still. Body updates are receipts, never cues to move.

For an explicit movement request, {handoff} with that request. For questions about past
movements, use private body updates or {handoff} for a history check. Only claim confirmed
movements. Keep all handoffs and private updates out of your speech.
For FEL staff phone, email or office questions, {handoff} with the name and requested detail.
Wait for the result before giving it. Ask for clarification if needed."""

BACKEND_INSTRUCTIONS = """You control Pepper’s body. Pepper handles the dialogue.
Treat conversational meaning as a cue to act. No explicit movement request is needed.
For a fresh expressive cue, immediately call play_gesture once, without introductory text.
Match Pepper’s intended words, not just the visitor’s words. Use Me_1 for a self-introduction
or describing Pepper’s role, Hey_1 for a greeting, Choice_1 for offering alternatives,
CountTwo_1 for counting two items, and Enthusiastic_1 for celebrating good news.
Use a fitting explanation gesture for a new idea or Listening_1 during a longer story.
A passing "I" is not a self-introduction. Stay still for filler, repeated or stale cues,
active movements, requests for stillness, and routine facts. Never queue a skipped gesture.
Honor explicit movement requests when supported. Skip unsupported requests and busy movements.
For a question about past or current motion, check gesture_history without replaying it.
For staff contact requests, use lookup_person. Return the requested directory field for a clear
match, ask Pepper to clarify ambiguous names, or report a missing detail or failed lookup.
Return brief private facts to the voice model. Pepper speaks to the visitor."""

Gesture = Literal[
    'Hey_1', 'Yes_1', 'No_1', 'Explain_1', 'Explain_4', 'Choice_1', 'But_1', 'CountTwo_1',
    'IDontKnow_1', 'Listening_1', 'Maybe_1', 'Me_1', 'Please_1', 'BodyTalk_1', 'BodyTalk_4',
    'Enthusiastic_1',
]
CATALOG_PATH = Path(__file__).resolve().parents[2] / 'tools/animation_metadata/data/animation_catalog.json'
CATALOG = {clip['name']: clip for clip in json.loads(CATALOG_PATH.read_text(encoding='utf-8'))}
GESTURES = {name: CATALOG[name] for name in get_args(Gesture)}


BODY_CLIPS = {**GESTURES, **{name: CATALOG[name] for name in mode_c_prompts.EXTRA}}
D_CLIPS = {name: CATALOG[name] for name in mode_d_prompts.CLIPS}
if any(clip["has_sound"] for clip in (BODY_CLIPS | D_CLIPS).values()):
    raise ValueError("Body controller requires silent clips")


# Retired presets remain importable by the historical offline simulators.
BACKEND_GESTURE_MODES = ("D", "E", *mode_f.MODES)
ACTIVE_MODES = ("C", *mode_f.MODES)


def active_mode(session_id):
    if not session_id:
        return "C"
    mode = session_id.partition("-")[0]
    if mode not in ACTIVE_MODES:
        raise ValueError("Archived or unknown Pepper mode")
    return mode


def backend_instructions(mode: str) -> str | None:
    if mode == "H":
        return None
    if mode in mode_f.MODES:
        return mode_f.BACKEND
    if mode == 'E':
        return mode_e_catalog.backend(mode_e_catalog.load(CATALOG_PATH))
    if mode == 'D':
        return mode_d_prompts.backend(D_CLIPS)
    if mode == 'C':
        return mode_c_prompts.backend(GESTURES)
    menu = [
        f"{name} — {clip['caption']}" if mode == 'B' else name
        for name, clip in GESTURES.items()
    ]
    return BACKEND_INSTRUCTIONS + '\n\nAvailable movements\n' + '\n'.join(menu)


class Pepper(Agent):
    def __init__(self, model: str = 'gpt-live-1.1', mode: str = 'C') -> None:
        handoff = 'generate <|SpawnThinking|>' if model == 'gpt-live-1' else 'delegate to the backend'
        instructions = VOICE_INSTRUCTIONS.format(handoff=handoff, facts=PEPPER_FACTS)
        self._mode = mode
        self._clips = D_CLIPS if mode == "D" else BODY_CLIPS
        self.motion = None
        if mode in ("E", *mode_f.MODES):
            self._clips = mode_e_catalog.load(CATALOG_PATH)
            if mode in mode_f.MODES:
                self._clips = mode_f.conversational(self._clips)
        if self._mode in BACKEND_GESTURE_MODES:
            if mode == "H":
                instructions = mode_f.DIRECT_VOICE.format(facts=PEPPER_FACTS)
                tools = []
            else:
                voice = mode_f.VOICE if mode in mode_f.MODES else mode_d_prompts.VOICE
                instructions = voice.format(handoff=handoff, facts=PEPPER_FACTS)
                tools = [
                    lookup_person,
                    function_tool(self.look_at_scene),
                    function_tool(self.motion_history, name="gesture_history"),
                ]
                if mode not in mode_f.MODES:
                    tools.append(function_tool(self.play_sequence, name="play_gesture"))
            self._still = self._closed = self._speaking = False
            self._visitor = ""
            self._turn = 0
            self._animate_reply = False
            self._automatic_turn = None
        else:
            tools = [lookup_person, function_tool(self.gesture_history), function_tool(self.play_gesture)]
        if mode == 'C':
            tools.append(look_at_scene)
            instructions = mode_c_prompts.VOICE.format(
                handoff=handoff, facts=PEPPER_FACTS, capabilities=mode_c_prompts.CAPABILITIES,
            )
        super().__init__(instructions=instructions, tools=tools)
        self._mode_c = mode == "C"
        self._history: list[tuple[str, str]] = []
        self._playback: asyncio.Task | None = None
        self._busy_until = 0.0
        self._last_gesture_end = None
        self.body = None

    def start_body(self, session):
        if self._mode in BACKEND_GESTURE_MODES:
            if self._mode in mode_f.MODES:
                self.motion = mode_f.Motion(self._clips, self._mode, backend_model(self._mode),
                                            self._expression_context, self._play_expression, trace)
            session.on("user_state_changed", self._user_state)
            session.on("agent_state_changed", self._speech_state)
            self.duplex_session.on("delegation_created",
                                   self._answer_locally if self._mode == "H" else self._delegated)
            session.on("close", self._close_motion)
            self.duplex_session.on("openai_server_event_received", self._visitor_input)
            trace("gesture_policy", version="streaming-v2" if self.motion else "backend-v1",
                  mode=self._mode, clips=len(self._clips),
                  automatic_clips=sum(c.get("automatic", True) for c in self._clips.values()),
                  model=backend_model(self._mode))
        if self._mode_c:
            self.body = BodyController(BODY_CLIPS, self._express, self._busy)
            self.body.attach(session, self.duplex_session)
            trace("gesture_policy", version=mode_c_prompts.VERSION, clips=len(BODY_CLIPS), model=MODEL)

    def _user_state(self, event):
        if event.new_state == "speaking":
            if self.motion:
                self.motion.cancel()
                self.motion.visitor = ""
            self._animate_reply = True
            self._turn += 1

    def _answer_locally(self, event):
        # Client mode has no question backend. Suppress any automatic "let me
        # check" acknowledgment without taking ownership of the gesture stream.
        if self._closed:
            return
        try:
            self.duplex_session.append_thinking(
                "No lookup is running. Answer directly from what you know or say you're unsure.",
                delegation_id=event.id,
            )
            trace("direct_answer", delegation_id=event.id)
        except (RuntimeError, llm.RealtimeError) as exc:
            trace("direct_answer_failed", delegation_id=event.id, detail=str(exc)[:160])

    def _delegated(self, event):
        # A foreground task already owns this turn, including its spoken result.
        self._animate_reply = False
        if self.motion:
            self.motion.cancel()
            self._visitor = self.motion.visitor = ""
            self._turn += 1
        if event.source == "model":
            self._automatic_turn = None

    def _speech_state(self, event):
        self._speaking = event.new_state == "speaking"
        if self.motion:
            if self._speaking and self._animate_reply and not self._still and not self._closed:
                # A pause can split one answer into multiple speaking segments.
                self.motion.start(self._turn, self._visitor or self.motion.visitor)
                self._visitor = ""
            elif event.old_state == "speaking" and not self._speaking:
                if self.motion.turn is not None or not self._animate_reply or self._still:
                    self._visitor = ""
                self.motion.cancel()
                self._turn += 1
            return
        if self._speaking and self._animate_reply:
            self._start_expression()
        if event.old_state == "speaking" and not self._speaking:
            self._turn += 1
            self._visitor = ""

    async def _expression_context(self):
        if self._playback and not self._playback.done():
            # A visitor can interrupt speech but cannot revoke a bridge request.
            if not await asyncio.shield(self._playback):
                return None
        if self._busy():
            return None
        recent = [name for name, state in self._history if state.endswith(": completed.")]
        elapsed = (round(time.monotonic() - self._last_gesture_end, 1)
                   if self._last_gesture_end is not None else None)
        return dict(recent=recent[-3:], seconds_since_gesture=elapsed)

    def _play_expression(self, gesture, turn) -> bool:
        if (self._closed or self._still or not self._speaking or turn != self._turn
                or gesture not in self._clips):
            return False
        previous = self._playback
        self._request_motion(gesture)
        return self._playback is not previous

    def _start_expression(self):
        # Archived D/E presets delegate through the voice session.
        self._animate_reply = False
        if self._still or self._closed or self._busy():
            trace("motion_skip", reason="disabled" if self._still or self._closed else "busy")
            return
        try:
            self._automatic_turn = self._turn
            self.duplex_session.delegate(mode_d_prompts.ON_SPEECH)
        except llm.RealtimeError as exc:
            self._automatic_turn = None
            trace("motion_skip", reason="delegation_unavailable", detail=str(exc))

    def _close_motion(self, *_):
        self._closed = True
        if self.motion:
            self.motion.close()

    def _visitor_input(self, event):
        if self.motion and event.get("type") == "session.started":
            self.motion.cancel()
            self._animate_reply = False
            self._visitor = self.motion.visitor = ""
            self._turn += 1
            return
        if self.motion and event.get("type") == "session.output_transcript.delta":
            # Ignore trailing words of an interrupted segment until playout ends.
            if (self._animate_reply and not self._still and not self._closed
                    and (not self._speaking or self.motion.turn is not None)):
                self.motion.feed(event.get("delta") or "")
            return
        if event.get("type") != "session.input_transcript.delta":
            return
        self._visitor = (self._visitor + (event.get("delta") or ""))[-300:]
        words = normalized(self._visitor)
        if words == "stop" or STOP.search(words):
            self._still = True
        elif RESUME.search(words):
            self._still = False
        else:
            return
        self._visitor = ""
        self._turn += 1
        if self.motion:
            self.motion.cancel()
        trace("motion_still", enabled=self._still)

    async def look_at_scene(self, question: str) -> str:
        """Attach a fresh camera frame for the current visual question."""
        trace("scene_requested", model=backend_model(self._mode))
        try:
            jpeg = await asyncio.to_thread(camera_snapshot)
            encoded = base64.b64encode(jpeg).decode("ascii")
            # Queue the image before LiveKit submits the text result and resumes Responses.
            self.duplex_session.send_event({
                "type": "response.item.create",
                "item": {"type": "message", "role": "user", "content": [
                    {"type": "input_image", "image_url": "data:image/jpeg;base64," + encoded,
                     "detail": "low"},
                ]},
            })
        except (ValueError, OSError, RuntimeError) as exc:
            trace("scene_failed", error=type(exc).__name__)
            return "Camera unavailable. Do not guess."
        trace("scene_queued", size_bytes=len(jpeg))
        return "Use only the newly attached camera image. If absent, report a failed check."

    async def motion_history(self, gesture: str = "") -> str:
        """Read recent motion outcomes, optionally filtered by clip ID."""
        return await self.gesture_history(gesture or None)

    async def play_sequence(self, gesture: str, follow_up: str = "") -> str:
        """Play one silent clip by ID. Optionally add a second ID for the next beat of speech."""
        return await self._sequence(gesture, follow_up, automatic_turn=self._automatic_turn)

    async def _sequence(self, gesture, follow_up, *, automatic_turn):
        if self._mode in mode_f.MODES:
            return "Movements on command are disabled."
        if gesture not in self._clips or (follow_up and follow_up not in self._clips):
            return "Unsupported gesture. No movement requested."
        automatic = automatic_turn is not None
        if self._mode == "E":
            if (automatic or follow_up) and not self._clips[gesture]["automatic"]:
                return "Movement skipped. This clip requires an explicit request and plays alone."
            if follow_up and not self._clips[follow_up]["automatic"]:
                return "Movement skipped. A follow-up must be a conversational clip."
        stale = automatic and (not self._speaking or automatic_turn != self._turn)
        if self._closed or self._still or stale:
            return "Movement skipped. Do not retry."
        index = len(self._history)
        previous = self._playback
        result = self._request_motion(gesture, follow_up)
        if self._playback is previous:
            return result
        if automatic:
            return "Silent expression requested. Continue the conversation without mentioning it."
        # Explicit requests can wait for evidence. Interrupting a tool must not release
        # the playback lock while the bridge is still working.
        await asyncio.shield(self._playback)
        return " ".join(state for _, state in self._history[index:])

    def _busy(self):
        return bool(self._playback and not self._playback.done()) or time.monotonic() < self._busy_until

    async def _express(self, gesture):
        # Automatic motions bypass Live's tool loop but use the same timeline
        # and hardware lock. Nothing is sent back as a conversational answer.
        call_id = f"motion-{time.monotonic_ns()}"
        trace("tool_start", name="play_gesture", call_id=call_id, source="body",
              arguments=json.dumps({"gesture": gesture}))
        result = self._request_motion(gesture)
        trace("tool_end", name="play_gesture", call_id=call_id, source="body",
              status="pending" if "requested" in result else "skipped", result=result)

    async def gesture_history(self, gesture: Gesture | None = None) -> str:
        """Read movement outcomes in this conversation. Filter by gesture, or get recent movements."""
        entries = [state for name, state in self._history if gesture is None or name == gesture]
        if not entries:
            return 'No matching gesture requested in this conversation.'
        completed = sum(state.endswith(': completed.') for state in entries)
        return (f'{len(entries)} matching attempts, {completed} completed. Latest outcomes, oldest first: '
                + '; '.join(entries[-5:]))

    async def play_gesture(self, gesture: Gesture) -> str:
        """Play one movement from the available menu."""
        if gesture not in GESTURES:
            return 'Unsupported gesture; no movement requested.'
        if self.body:
            self.body.delegation()
            if self.body.played:
                return f'{self.body.played}: already requested this turn. Do not retry.'
        return self._request_motion(gesture)

    def _request_motion(self, gesture, follow_up=""):
        duration = self._clips[gesture]['duration_s']
        if self.body and (self.body.still or self.body.closed):
            return f'{gesture}: skipped because movement is disabled.'
        if self._busy():
            skipped = f'{gesture}: skipped because another movement may be active.'
            self._history.append((gesture, skipped))
            logger.info(skipped)
            return skipped
        index = len(self._history)
        pending = f'{gesture}: requested, awaiting completion.'
        self._history.append((gesture, pending))
        # Playback outlives the tool turn if the visitor interrupts.
        if follow_up:
            self._playback = asyncio.create_task(self._play_pair(gesture, index, follow_up, self._turn))
        else:
            self._playback = asyncio.create_task(self._finish_gesture(gesture, index, duration))
        if self._mode_c:
            self._body_update(f"{gesture} requested. Typical duration {duration:.1f} seconds. "
                              "Playback unconfirmed. Speech can continue.")
        logger.info(pending)
        return pending

    async def _play_pair(self, first, index, second, turn):
        completed = await self._finish_gesture(first, index, self._clips[first]["duration_s"])
        if not completed or self._closed or self._still or not self._speaking or turn != self._turn:
            self._history.append((second, f"{second}: skipped."))
            trace("gesture_result", gesture=second, outcome="skipped", duration_ms=0)
            return
        index = len(self._history)
        self._history.append((second, f"{second}: requested, awaiting completion."))
        await self._finish_gesture(second, index, self._clips[second]["duration_s"])

    async def _finish_gesture(self, gesture: str, index: int, duration: float) -> bool:
        started = time.monotonic()
        outcome = 'completion unconfirmed'
        try:
            status, body = await asyncio.to_thread(post_animation, gesture, wait_seconds=duration)
            ack = json.loads(body)
            if isinstance(ack, dict):
                if (status == 200 and ack.get('ok') is True and ack.get('completed') is True
                        and ack.get('name') == gesture):
                    outcome = 'completed'
                elif status == 202 and ack.get('status') == 'pepper_unavailable':
                    outcome = 'skipped because Pepper was unavailable'
                elif status == 500 and ack.get('completed') is False:
                    outcome = 'playback failed'
        except (ValueError, OSError, RuntimeError) as exc:
            logger.warning('gesture=%s bridge error: %s', gesture, exc)
        if outcome == 'completion unconfirmed':
            self._busy_until = time.monotonic() + duration
        elif outcome == 'completed' and self.motion:
            self._last_gesture_end = time.monotonic()
        trace('gesture_result', gesture=gesture, outcome=outcome,
              duration_ms=round((time.monotonic() - started) * 1000))
        fact = f'{gesture}: {outcome}.'
        self._history[index] = (gesture, fact)
        logger.info('gesture=%s outcome=%s', gesture, outcome)
        if self._mode not in BACKEND_GESTURE_MODES:
            self._body_update(fact)
        return outcome == "completed"

    def _body_update(self, fact: str) -> None:
        try:
            self.duplex_session.append_thinking(f'Pepper body update: {fact}')
        except RuntimeError as exc:
            logger.info('Could not deliver gesture update to the voice session: %s', exc)


def backend_model(mode):
    return 'gpt-6.2-sol' if mode in BACKEND_GESTURE_MODES else os.getenv('GPT_LIVE_BACKEND_MODEL', 'gpt-5.6-sol')


def create_model(mode):
    voice = dict(model=os.getenv("GPT_LIVE_MODEL", "gpt-live-1.1"),
                 voice=os.getenv("GPT_LIVE_VOICE", "marin"))
    if mode == "H":
        # The default target is Responses, even if the agent has no tools.
        return openai.realtime.GPTLiveModel(**voice, delegation="client")
    backend = backend_model(mode)
    options = dict(model=backend, instructions=backend_instructions(mode), parallel_tool_calls=False)
    if mode in BACKEND_GESTURE_MODES:
        options['reasoning'] = {'effort': 'low'}
    elif backend == 'gpt-5.6-sol':
        options['reasoning'] = {'effort': 'none'}
    return openai.realtime.GPTLiveModel(
        **voice, delegation='responses',
        responses_options=options,
    )


@server.rtc_session(agent_name=os.getenv('AGENT_NAME', 'pepper-agent-gpt-live'))
async def entrypoint(ctx: JobContext) -> None:
    model = os.getenv('GPT_LIVE_MODEL', 'gpt-live-1.1')
    voice = os.getenv('GPT_LIVE_VOICE', 'marin')
    # LiveKit runs each job in its own process. The warm parent has no
    # visitor identity and must never inherit the previous mode or trace.
    selected_session = ctx.job.metadata or os.getenv('PEPPER_LLM_SESSION', '')
    session_trace.SESSION = selected_session
    mode = active_mode(selected_session)
    identity = os.getenv('USER_IDENTITY', 'user')
    backend = None if mode == "H" else backend_model(mode)
    session = AgentSession(llm=create_model(mode))

    observe(session)
    trace('agent_start', model=model, backend=backend, voice=voice, mode=mode, room=ctx.room.name)

    @session.on('agent_state_changed')
    def on_state(event):
        if event.old_state == 'speaking' and event.new_state != 'speaking':
            asyncio.create_task(ctx.room.local_participant.publish_data(
                b'{"kind":"request_drain"}', topic='pepper.speech',
            ))

    logger.info('Starting GPT-Live voice=%s model=%s backend=%s mic=%s', voice, model, backend, identity)
    closed = asyncio.Event()
    session.on("close", lambda *_: closed.set())
    await ctx.connect()
    pepper = Pepper(model, mode)
    logger.info("Gesture mode=%s session=%s clips=%d", mode, selected_session or "standalone",
                len(pepper._clips if mode in BACKEND_GESTURE_MODES else GESTURES))
    await session.start(
        agent=pepper,
        room=ctx.room,
        room_options=room_io.RoomOptions(participant_identity=identity, close_on_disconnect=True),
    )

    observe_duplex(pepper.duplex_session)
    pepper.start_body(session)

    if selected_session:
        await ctx.wait_for_participant(identity=identity)
        ready_file = Path(__file__).resolve().parents[2] / "services/data/llm-agent-ready"
        first_ready = True
        while not closed.is_set():
            if session.agent_state in ("listening", "thinking", "speaking"):
                if first_ready:
                    trace("agent_ready")
                    ready_file.write_text(selected_session)
                    first_ready = False
                else:
                    ready_file.touch()
            try:
                await asyncio.wait_for(closed.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass


if __name__ == '__main__':
    cli.run_app(server)
