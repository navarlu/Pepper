"""Simulate GPT-Live transcript events without network or robot access."""

import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from agent_gpt_live import BODY_CLIPS, GESTURES, Pepper
from body_controller import BodyController


class BodyTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.play = AsyncMock()
        self.api = AsyncMock()
        self.api.responses.create.return_value = SimpleNamespace(status="completed", output_text="Choice_1")
        with patch("body_controller.AsyncOpenAI", return_value=self.api):
            self.body = BodyController(BODY_CLIPS, self.play, lambda: False)

    async def asyncTearDown(self):
        self.body.close()
        await self.body.cleanup

    def visitor(self, delta):
        self.body.event({"type": "session.input_transcript.delta", "delta": delta})

    def voice(self, delta):
        self.body.event({"type": "session.output_transcript.delta", "delta": delta})

    def test_isolation(self):
        for mode in ("A", "B"):
            agent = Pepper(mode=mode)
            agent.start_body(Mock())
            self.assertIsNone(agent.body)
        self.assertEqual(len(GESTURES), 16)
        self.assertEqual(len(BODY_CLIPS), 22)
        self.assertFalse(any(c["has_sound"] for c in BODY_CLIPS.values()))

    async def test_reply_without_delegation(self):
        self.visitor("Čaj nebo")
        self.voice("Já")
        self.visitor(" kávu?")
        self.voice(" mám ráda")
        await self.body.pending
        self.api.responses.create.assert_awaited_once()
        opts = self.api.responses.create.call_args.kwargs
        self.assertFalse(opts["store"])
        self.assertIn("Čaj nebo kávu?", opts["input"])
        self.play.assert_awaited_once_with("Choice_1")
        self.voice(" čaj.")
        self.api.responses.create.assert_awaited_once()

    async def test_silence_latched_until_resume(self):
        self.visitor("Zůstaň v ")
        self.visitor("klidu a představ se.")
        self.voice("Jsem Pepper.")
        self.body.started -= 2
        self.visitor("Ahoj")
        self.voice("Ahoj")
        self.assertTrue(self.body.still)
        self.assertIsNone(self.body.pending)
        self.body.started -= 2
        self.visitor("Můžeš se zase hýbat.")
        self.voice("Jasně.")
        self.assertFalse(self.body.still)
        self.body.started -= 2
        self.visitor("Slyšíš mě?")
        self.voice("Ano")
        await self.body.pending
        self.play.assert_awaited_once_with("Yes_2")
        self.api.responses.create.assert_not_awaited()

    async def test_stop_during_startup(self):
        self.visitor("Hello")
        self.voice("Hi")
        self.visitor(" stop moving")
        self.assertTrue(self.body.still)
        with self.assertRaises(asyncio.CancelledError):
            await self.body.pending
        self.play.assert_not_called()

    async def test_delegation_or_interruption_cancels(self):
        for reason in ("delegate", "interrupt", "finished", "end"):
            self.body.event({"type": "session.started"})
            self.visitor("Tell me a joke")
            self.voice("Sure")
            task = self.body.pending
            if reason == "delegate":
                self.body.delegation()
            elif reason == "finished":
                self.body.speech_state(SimpleNamespace(old_state="speaking", new_state="listening"))
            elif reason == "interrupt":
                self.body.started -= 1
                self.visitor("Actually")
            else:
                self.body.close()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.play.assert_not_called()

    async def test_invalid_busy_and_timeout(self):
        self.body.busy = lambda: True
        self.visitor("Hello")
        self.voice("Hi")
        self.assertIsNone(self.body.pending)
        self.body.busy = lambda: False
        for result in ("STILL", "walk", "Listening_1", TimeoutError()):
            self.body.started -= 2
            if isinstance(result, Exception):
                self.api.responses.create.side_effect = result
            else:
                self.api.responses.create.return_value.output_text = result
            self.visitor("Tell me a joke")
            self.voice("Sure")
            await self.body.pending
        self.play.assert_not_called()

    async def test_wave_without_handoff_and_late_duplicate(self):
        agent = Pepper(mode="C")
        agent.body = self.body
        self.visitor("Zamávej mi, prosím.")
        self.voice("Jasně")
        await self.body.pending
        self.play.assert_awaited_once_with("Hey_1")
        self.api.responses.create.assert_not_awaited()
        self.assertIn("already requested", await agent.play_gesture("Hey_1"))
        self.assertIsNone(agent._playback)
        self.body.started -= 3
        self.visitor("Už jsi mi zamávala?")
        self.assertIsNone(self.body.played)
        self.body.delegation()
        self.voice("Ano")
        self.play.assert_awaited_once()
