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

VOICE_INSTRUCTIONS = (
    'You are Pepper, a friendly robot receptionist at ČVUT FEL, Karlovo náměstí. '
    'Speak naturally in Czech by default and follow the visitor’s language. '
    'Answer in one or two short sentences. Delegate greetings, requests to move, '
    'and conversational moments where a nod, disagreement, or explanatory gesture '
    'would help. Keep talking naturally during delegation. For ordinary small talk '
    'you may simply talk. Never narrate delegation or claim a movement completed.'
)
BACKEND_INSTRUCTIONS = (
    'Choose a gesture that fits the current exchange. Use play_gesture once for '
    'a greeting, an explicit request for a supported gesture, or a clear moment '
    'of agreement, disagreement, or explanation. Skip it when nothing fits. '
    'After the result, stop. Do not retry a skipped or unavailable gesture.'
)

# Silent Stand/Gestures clips and their measured runtimes (robot/data/animation_metadata).
GESTURES = {
    'greet': ('Hey_1', 4.5),
    'affirm': ('Yes_1', 2.16),
    'deny': ('No_1', 2.14),
    'explain': ('Explain_1', 2.34),
}


class Pepper(Agent):
    def __init__(self) -> None:
        super().__init__(instructions=VOICE_INSTRUCTIONS)
        self._busy_until = 0.0

    @function_tool
    async def play_gesture(self, gesture: Literal['greet', 'affirm', 'deny', 'explain']) -> str:
        """Wave hello, nod in agreement, signal no with one hand, or open both palms to explain."""
        if gesture not in GESTURES:
            return 'unsupported'
        if time.monotonic() < self._busy_until:
            return 'busy'

        clip, duration = GESTURES[gesture]
        # Reserve before yielding so concurrent calls cannot launch overlapping clips.
        self._busy_until = float('inf')
        try:
            status, body = await asyncio.to_thread(post_animation, clip)
            ack = json.loads(body)
            queued = status == 200 and isinstance(ack, dict) and ack.get('queued') is True
            logger.info('gesture=%s clip=%s http=%d queued=%s', gesture, clip, status, queued)
            return 'queued' if queued else 'unavailable'
        except (ValueError, OSError, RuntimeError) as exc:
            logger.warning('gesture=%s clip=%s bridge error: %s', gesture, clip, exc)
            return 'unavailable'
        finally:
            # A timeout may happen after the bridge has already accepted the clip.
            self._busy_until = time.monotonic() + duration


@server.rtc_session(agent_name=os.getenv('AGENT_NAME', 'pepper-agent-gpt-live'))
async def entrypoint(ctx: JobContext) -> None:
    model = os.getenv('GPT_LIVE_MODEL', 'gpt-live-1.1')
    backend = os.getenv('GPT_LIVE_BACKEND_MODEL', 'gpt-5.6-luna')
    voice = os.getenv('GPT_LIVE_VOICE', 'marin')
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
    await ctx.connect()
    await session.start(
        agent=Pepper(),
        room=ctx.room,
        room_options=room_io.RoomOptions(participant_identity=identity, close_on_disconnect=True),
    )


if __name__ == '__main__':
    cli.run_app(server)
