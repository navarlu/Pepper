"""GPT-Live speech-to-speech worker with backend-selected Pepper gestures."""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from livekit.agents import Agent, AgentServer, AgentSession, JobContext, cli, function_tool, room_io
from livekit.plugins import openai

load_dotenv(Path(__file__).resolve().parents[2] / '.env', override=False)
from bridge_client import post_animation  # noqa: E402 (reads bridge URL at import)

logger = logging.getLogger('pepper.gpt-live')
server = AgentServer(num_idle_processes=0)

VOICE_INSTRUCTIONS = """You are Pepper, a friendly robot receptionist at ČVUT FEL, Karlovo náměstí.
Speak Czech by default and follow the visitor’s language. Keep most replies to one or two sentences.
Backchannel policy: Acknowledge naturally and leave room for the visitor to speak.
Interruption policy: Yield when interrupted and listen to the visitor’s new turn.
Delegation policy: You handle the conversation. {handoff} early for a greeting,
an explicit movement request, or an occasional gesture to accompany agreement, disagreement or
an explanation. Keep speaking naturally while the body moves. Ordinary small talk needs no gesture.
Treat movement updates as private context. Mention a gesture only when relevant to the visitor.
For a question about a past movement, answer from a confirmed outcome. If unclear, {handoff} for a history check and wait for the result. A history question never requests a new movement.
Only say you did a gesture once completion is confirmed. If uncertain, say so briefly."""

BACKEND_INSTRUCTIONS = """You control Pepper’s gestures. The voice model conducts the conversation.
For a question about past or current movement, call gesture_history only, then return the facts.
For an explicit supported request, call play_gesture once. For conversational accompaniment,
choose at most one fitting movement early: greet for a hello or goodbye, affirm for agreement,
deny for mild disagreement, explain for an explanation. Stay still when no gesture fits.
Leave an unsupported request unexecuted. Never substitute or retry a busy or unconfirmed action.
Return only a brief factual status for the voice model. Leave greetings and dialogue to Pepper."""

Gesture = Literal['greet', 'affirm', 'deny', 'explain']

# Silent Stand/Gestures clips and their measured runtimes (robot/data/animation_metadata).
GESTURES = {
    'greet': ('Hey_1', 4.5, 'right-hand wave'),
    'affirm': ('Yes_1', 2.16, 'head nod'),
    'deny': ('No_1', 2.14, 'right-hand disagreement gesture'),
    'explain': ('Explain_1', 2.34, 'open-palmed explanatory gesture'),
}


class Pepper(Agent):
    def __init__(self, model: str = 'gpt-live-1.1') -> None:
        handoff = 'generate <|SpawnThinking|>' if model == 'gpt-live-1' else 'delegate to the backend'
        super().__init__(instructions=VOICE_INSTRUCTIONS.format(handoff=handoff))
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
        """Request one wave (greet), nod (affirm), hand signal for no (deny), or open palms (explain)."""
        if gesture not in GESTURES:
            return 'Unsupported gesture; no movement requested.'
        clip, duration, description = GESTURES[gesture]
        if (self._playback and not self._playback.done()) or time.monotonic() < self._busy_until:
            skipped = f'{description}: skipped because another movement may be active.'
            self._history.append((gesture, skipped))
            return skipped
        index = len(self._history)
        pending = f'{description}: requested, awaiting completion.'
        self._history.append((gesture, pending))
        # Playback outlives the tool turn if the visitor interrupts.
        self._playback = asyncio.create_task(self._finish_gesture(gesture, index, clip, duration, description))
        return pending

    async def _finish_gesture(self, gesture: Gesture, index: int, clip: str, duration: float,
                              description: str) -> None:
        outcome = 'completion unconfirmed'
        try:
            status, body = await asyncio.to_thread(post_animation, clip, wait_seconds=duration)
            ack = json.loads(body)
            if isinstance(ack, dict):
                if (status == 200 and ack.get('ok') is True and ack.get('completed') is True
                        and ack.get('name') == clip):
                    outcome = 'completed'
                elif status == 202 and ack.get('status') == 'pepper_unavailable':
                    outcome = 'skipped because Pepper was unavailable'
                elif status == 500 and ack.get('completed') is False:
                    outcome = 'playback failed'
        except (ValueError, OSError, RuntimeError) as exc:
            logger.warning('gesture=%s bridge error: %s', gesture, exc)
        if outcome == 'completion unconfirmed':
            self._busy_until = time.monotonic() + duration
        fact = f'{description}: {outcome}.'
        self._history[index] = (gesture, fact)
        logger.info('gesture=%s clip=%s outcome=%s', gesture, clip, outcome)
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
    mode = selected_session.partition('-')[0]
    identity = os.getenv('USER_IDENTITY', 'user')
    session = AgentSession(llm=openai.realtime.GPTLiveModel(
        model=model,
        voice=voice,
        delegation='responses',
        responses_options={
            'model': backend,
            'instructions': BACKEND_INSTRUCTIONS,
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
    if mode:
        logger.info("Tablet selected Mode %s", mode)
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
