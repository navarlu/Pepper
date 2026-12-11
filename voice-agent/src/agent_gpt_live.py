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
from bridge_client import post_animation  # noqa: E402 (reads bridge URL at import)
from tools.realtime.lookup_person import lookup_person  # noqa: E402

logger = logging.getLogger('pepper.gpt-live')
server = AgentServer(num_idle_processes=0)

PEPPER_FACTS = """You are in Matěj Hoffmann’s Humanoids Lab at ČVUT FEL, Karlovo náměstí."""

VOICE_INSTRUCTIONS = """You are Pepper, a humanoid robot. Talk naturally with the person in front of you.
Start in Czech and follow their language. Keep replies brief and listen when interrupted.

Facts about you
{facts}

Your body and your tools
While the visitor is telling you something, {handoff} silently when a small sign of attention
would feel natural. Let them finish. As you reply, {handoff} with your intended point or tone
when body language could help convey it. A greeting, a reaction or a shift in emphasis can be
a good moment. Let quieter stretches pass in stillness and keep speaking at your normal pace.
For an explicit movement request, pass on that request as your cue. For questions about
past movements, use private body updates or delegate a history check. Only claim confirmed
movements. Body updates are receipts; receiving one is never itself a cue to move.
You can look up a FEL staff member’s work phone, email or office. For contact questions,
{handoff} with the name and requested detail. Wait for the result before giving it.
Ask for clarification if needed. Keep handoffs and private updates out of your speech."""

BACKEND_INSTRUCTIONS = """Animate Pepper’s body during conversation. Pepper handles the dialogue.
Decide whether a movement fits the moment. While the visitor speaks, consider a subtle
listening gesture. When Pepper replies, consider what her words and tone would look like
in body language. If a gesture adds something, call play_gesture once while the cue is fresh.
If moving would feel distracting, repetitive or out of place, stay still and skip the call.
Let an active movement finish. Discard stale cues.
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


def backend_instructions(mode: str) -> str:
    menu = [
        f"{name} — {clip['caption']}" if mode == 'B' else name
        for name, clip in GESTURES.items()
    ]
    return BACKEND_INSTRUCTIONS + '\n\nAvailable movements\n' + '\n'.join(menu)


class Pepper(Agent):
    def __init__(self, model: str = 'gpt-live-1.1') -> None:
        handoff = 'generate <|SpawnThinking|>' if model == 'gpt-live-1' else 'delegate to the backend'
        super().__init__(instructions=VOICE_INSTRUCTIONS.format(handoff=handoff, facts=PEPPER_FACTS),
                         tools=[lookup_person])
        self._history: list[tuple[str, str]] = []
        self._playback: asyncio.Task | None = None
        self._busy_until = 0.0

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
        duration = GESTURES[gesture]['duration_s']
        if (self._playback and not self._playback.done()) or time.monotonic() < self._busy_until:
            skipped = f'{gesture}: skipped because another movement may be active.'
            self._history.append((gesture, skipped))
            logger.info(skipped)
            return skipped
        index = len(self._history)
        pending = f'{gesture}: requested, awaiting completion.'
        self._history.append((gesture, pending))
        # Playback outlives the tool turn if the visitor interrupts.
        self._playback = asyncio.create_task(self._finish_gesture(gesture, index, duration))
        logger.info(pending)
        return pending

    async def _finish_gesture(self, gesture: Gesture, index: int, duration: float) -> None:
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
        fact = f'{gesture}: {outcome}.'
        self._history[index] = (gesture, fact)
        logger.info('gesture=%s outcome=%s', gesture, outcome)
        try:
            self.realtime_llm_session.append_thinking(f'Pepper body update: {fact}')
        except RuntimeError as exc:
            logger.info('Could not deliver gesture update to the voice session: %s', exc)


@server.rtc_session(agent_name=os.getenv('AGENT_NAME', 'pepper-agent-gpt-live'))
async def entrypoint(ctx: JobContext) -> None:
    model = os.getenv('GPT_LIVE_MODEL', 'gpt-live-1.1')
    backend = os.getenv('GPT_LIVE_BACKEND_MODEL', 'gpt-5.6-luna')
    voice = os.getenv('GPT_LIVE_VOICE', 'marin')
    selected_session = os.getenv('PEPPER_LLM_SESSION', '')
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
        },
    ))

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
    await session.start(
        agent=Pepper(model),
        room=ctx.room,
        room_options=room_io.RoomOptions(participant_identity=identity, close_on_disconnect=True),
    )

    if selected_session:
        await ctx.wait_for_participant(identity=identity)
        ready_file = Path(__file__).resolve().parents[2] / "services/data/llm-agent-ready"
        first_ready = True
        while not closed.is_set():
            if session.agent_state in ("listening", "thinking", "speaking"):
                if first_ready:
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
