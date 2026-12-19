"""GPT-Live speech-to-speech worker with backend-selected Pepper gestures."""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Literal, get_args

from dotenv import load_dotenv
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, cli, function_tool, room_io
from livekit.plugins import openai

load_dotenv(Path(__file__).resolve().parents[2] / '.env', override=False)
from conversation_events import observe, observe_duplex
import mode_c_prompts
from body_controller import BodyController, MODEL
import session_trace
from session_trace import trace
from bridge_client import post_animation  # noqa: E402 (reads bridge URL at import)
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
if any(clip["has_sound"] for clip in BODY_CLIPS.values()):
    raise ValueError("Body controller requires silent clips")


def backend_instructions(mode: str) -> str:
    if mode == 'C':
        return mode_c_prompts.backend(GESTURES)
    menu = [
        f"{name} — {clip['caption']}" if mode == 'B' else name
        for name, clip in GESTURES.items()
    ]
    return BACKEND_INSTRUCTIONS + '\n\nAvailable movements\n' + '\n'.join(menu)


class Pepper(Agent):
    def __init__(self, model: str = 'gpt-live-1.1', mode: str = 'A') -> None:
        handoff = 'generate <|SpawnThinking|>' if model == 'gpt-live-1' else 'delegate to the backend'
        instructions = VOICE_INSTRUCTIONS.format(handoff=handoff, facts=PEPPER_FACTS)
        tools = [lookup_person]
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
        self.body = None

    def start_body(self, session):
        if self._mode_c:
            self.body = BodyController(BODY_CLIPS, self._express, self._busy)
            self.body.attach(session, self.duplex_session)
            trace("gesture_policy", version=mode_c_prompts.VERSION, clips=len(BODY_CLIPS), model=MODEL)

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

    @function_tool
    async def gesture_history(self, gesture: Gesture | None = None) -> str:
        """Read movement outcomes in this conversation. Filter by gesture, or get recent movements."""
        entries = [state for name, state in self._history if gesture is None or name == gesture]
        if not entries:
            return 'No matching gesture requested in this conversation.'
        completed = sum(state.endswith(': completed.') for state in entries)
        return (f'{len(entries)} matching attempts, {completed} completed. Latest outcomes, oldest first: '
                + '; '.join(entries[-5:]))

    @function_tool
    async def play_gesture(self, gesture: Gesture) -> str:
        """Play one movement from the available menu."""
        if gesture not in GESTURES:
            return 'Unsupported gesture; no movement requested.'
        if self.body:
            self.body.delegation()
            if self.body.played:
                return f'{self.body.played}: already requested this turn. Do not retry.'
        return self._request_motion(gesture)

    def _request_motion(self, gesture):
        duration = BODY_CLIPS[gesture]['duration_s']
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
        self._playback = asyncio.create_task(self._finish_gesture(gesture, index, duration))
        if self._mode_c:
            self._body_update(f"{gesture} requested. Typical duration {duration:.1f} seconds. "
                              "Playback unconfirmed. Speech can continue.")
        logger.info(pending)
        return pending

    async def _finish_gesture(self, gesture: Gesture, index: int, duration: float) -> None:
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
        trace('gesture_result', gesture=gesture, outcome=outcome,
              duration_ms=round((time.monotonic() - started) * 1000))
        fact = f'{gesture}: {outcome}.'
        self._history[index] = (gesture, fact)
        logger.info('gesture=%s outcome=%s', gesture, outcome)
        self._body_update(fact)

    def _body_update(self, fact: str) -> None:
        try:
            self.duplex_session.append_thinking(f'Pepper body update: {fact}')
        except RuntimeError as exc:
            logger.info('Could not deliver gesture update to the voice session: %s', exc)


@server.rtc_session(agent_name=os.getenv('AGENT_NAME', 'pepper-agent-gpt-live'))
async def entrypoint(ctx: JobContext) -> None:
    model = os.getenv('GPT_LIVE_MODEL', 'gpt-live-1.1')
    backend = os.getenv('GPT_LIVE_BACKEND_MODEL', 'gpt-5.6-sol')
    voice = os.getenv('GPT_LIVE_VOICE', 'marin')
    # LiveKit runs each job in its own process. The warm parent has no
    # visitor identity and must never inherit the previous mode or trace.
    selected_session = ctx.job.metadata or os.getenv('PEPPER_LLM_SESSION', '')
    session_trace.SESSION = selected_session
    mode = selected_session.partition('-')[0] or 'A'
    identity = os.getenv('USER_IDENTITY', 'user')
    session = AgentSession(llm=openai.realtime.GPTLiveModel(
        model=model,
        voice=voice,
        delegation='responses',
        responses_options={
            'model': backend,
            'instructions': backend_instructions(mode),
            'parallel_tool_calls': False,
            # GPT-6.2 Sol rejects 'none'. Leave other models at their supported defaults.
            **({'reasoning': {'effort': 'none'}} if backend == 'gpt-5.6-sol' else {}),
        },
    ))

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
    logger.info("Gesture mode=%s session=%s clips=%d", mode, selected_session or "standalone", len(GESTURES))
    await ctx.connect()
    pepper = Pepper(model, mode)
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
