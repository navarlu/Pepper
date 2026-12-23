"""Drive Modes F and G with the same fake Live events, Responses calls and bridge ACKs."""

import asyncio
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import agent_gpt_live as worker
import mode_e_catalog


class ActiveModeTests(TestCase):
    def test_worker_accepts_only_current_tablet_modes(self):
        self.assertEqual(worker.active_mode(""), "C")
        for mode in ("C", "F", "G"):
            self.assertEqual(worker.active_mode(f"{mode}-1770000000000-1"), mode)
        for mode in ("A", "B", "D", "E", "unknown"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                worker.active_mode(f"{mode}-1770000000000-1")


def selection(gesture="Yes_2", follow_up=""):
    call = SimpleNamespace(type="function_call", name="play_gesture", call_id="test-call",
                           arguments=json.dumps(dict(gesture=gesture, follow_up=follow_up)))
    return SimpleNamespace(status="completed", output=[call])


class ModeFTests(IsolatedAsyncioTestCase):
    MODE = "F"

    def setUp(self):
        self.events = {}
        self.duplex = Mock()
        self.duplex.on.side_effect = self.events.__setitem__
        session = Mock()
        session.on.side_effect = self.events.__setitem__
        self.enterContext(patch.object(worker.Pepper, "duplex_session", new_callable=PropertyMock,
                                       return_value=self.duplex))
        self.client = AsyncMock()
        self.request = self.client.responses.create
        self.request.return_value = selection()
        self.enterContext(patch("mode_f.AsyncOpenAI", return_value=self.client))
        self.bridge = self.enterContext(patch.object(worker, "post_animation", side_effect=self.complete))
        self.clips = mode_e_catalog.load(worker.CATALOG_PATH)
        self.agent = worker.Pepper(mode=self.MODE)
        self.agent.start_body(session)
        self.tools = {tool.info.name: tool for tool in self.agent.tools}

    async def asyncTearDown(self):
        self.events["close"]()
        await self.agent.motion.cleanup
        self.client.close.assert_awaited_once()

    def complete(self, name, *, wait_seconds):
        self.assertEqual(wait_seconds, self.clips[name]["duration_s"])
        return 200, json.dumps(dict(name=name, ok=True, completed=True))

    def transcript(self, kind, text):
        self.events["openai_server_event_received"](
            {"type": f"session.{kind}_transcript.delta", "delta": text}
        )

    def visitor(self, text):
        self.events["user_state_changed"](SimpleNamespace(new_state="speaking"))
        self.transcript("input", text)

    def speech(self, speaking):
        old, new = ("listening", "speaking") if speaking else ("speaking", "listening")
        self.events["agent_state_changed"](SimpleNamespace(old_state=old, new_state=new))

    def reply(self):
        self.visitor("Rozumíš mi?")
        self.transcript("output", "Ano,")
        self.speech(True)
        self.transcript("output", " rozumím ti.")
        return self.agent.motion.pending

    def assert_private(self):
        self.duplex.delegate.assert_not_called()
        self.duplex.append_thinking.assert_not_called()
        self.duplex.send_event.assert_not_called()

    async def test_result_before_speech_is_discarded_without_retry(self):
        self.visitor("Rozumíš mi?")
        self.transcript("output", "Ano,")
        await self.agent.motion.pending
        self.request.assert_awaited_once()
        self.assertIsNone(self.agent._playback)
        self.speech(True)
        self.transcript("output", " rozumím ti.")
        await self.agent.motion.pending
        self.request.assert_awaited_once()
        self.bridge.assert_not_called()
        self.assert_private()

    async def test_speech_can_start_selection_with_late_or_missing_transcript(self):
        for opening in ("Ano, rozumím ti.", ""):
            with self.subTest(opening=opening):
                self.visitor("Rozumíš mi?")
                self.speech(True)
                pending = self.agent.motion.pending
                await asyncio.sleep(0)
                if opening:
                    self.transcript("output", opening)
                await pending
                await self.agent._playback
                data = json.loads(self.request.call_args.kwargs["input"])
                self.assertEqual(data["visitor"], "Rozumíš mi?")
                self.assertEqual(data["reply_start"], opening)
                self.speech(False)
        self.assertEqual(self.request.await_count, 2)
        self.assertEqual(self.bridge.call_count, 2)
        self.assert_private()

    async def test_only_conversational_clips_are_offered_for_spontaneous_motion(self):
        self.assertEqual(set(self.tools), {"play_gesture", "gesture_history", "look_at_scene",
                                          "lookup_person"})
        self.request.return_value = SimpleNamespace(status="completed", output=[])
        await self.reply()
        menu = set(self.request.call_args.kwargs["instructions"].splitlines())
        foreground = set(worker.backend_instructions(self.MODE).splitlines())
        for name, clip in self.clips.items():
            self.assertNotIn(name, self.agent.instructions)
            annotated = f"{name} — {clip['caption']} {clip['description']}"
            expected, other = (annotated, name) if self.MODE == "F" else (name, annotated)
            self.assertTrue(expected in foreground, name)
            self.assertEqual(expected in menu, clip["automatic"], name)
            self.assertFalse(other in foreground or other in menu, name)
        self.assertIsNone(self.agent._playback)
        self.bridge.assert_not_called()
        self.assert_private()

    async def test_private_selection_uses_both_transcripts_and_plays_in_order(self):
        self.request.return_value = selection("Yes_2", "SeeSomething_6")
        await self.reply()
        await self.agent._playback
        self.assertEqual([call.args[0] for call in self.bridge.call_args_list],
                         ["Yes_2", "SeeSomething_6"])
        self.assertIn("2 completed", await self.tools["gesture_history"]())
        self.speech(False)
        self.speech(True)
        self.request.assert_awaited_once()
        opts = self.request.call_args.kwargs
        self.assertEqual(opts["model"], "gpt-6.2-sol")
        self.assertEqual(opts["reasoning"], {"effort": "low"})
        self.assertFalse(opts["store"])
        self.assertFalse(opts["parallel_tool_calls"])
        self.assertEqual([tool["name"] for tool in opts["tools"]], ["play_gesture"])
        self.assertEqual(json.loads(opts["input"]), {
            "visitor": "Rozumíš mi?", "reply_start": "Ano, rozumím ti.", "recent": [],
        })
        self.assert_private()

    async def test_explicit_task_owns_turn_and_can_play_request_only_clip(self):
        self.visitor("Please bow.")
        self.events["delegation_created"](SimpleNamespace(source="model"))
        self.speech(True)
        self.assertIsNone(self.agent.motion.pending)
        self.assertIn("completed", await self.tools["play_gesture"]("BowShort_1"))
        self.assertIn("1 completed", await self.tools["gesture_history"]("BowShort_1"))
        self.bridge.assert_called_once()
        self.request.assert_not_awaited()
        self.assert_private()

    async def test_invalid_or_incomplete_selection_is_silent(self):
        malformed = selection()
        malformed.output[0].arguments = "{"
        incomplete = selection()
        incomplete.status = "incomplete"
        wrong_tool = selection()
        wrong_tool.output[0].name = "look_at_scene"
        multiple = selection()
        multiple.output.append(selection().output[0])
        for result in (malformed, incomplete, wrong_tool, multiple, selection("Yes_2", None),
                       selection("BowShort_1"), selection("Yes_2", "BowShort_1"),
                       selection("bad/path"), selection("AirGuitar_1"), TimeoutError()):
            with self.subTest(result=result):
                self.request.side_effect = [result]
                await self.reply()
                self.assertIsNone(self.agent._playback)
                self.speech(False)
        self.bridge.assert_not_called()
        self.assert_private()

    async def test_cancel_pending_decisions_even_if_api_returns_a_late_result(self):
        started = asyncio.Event()

        async def late_response(**kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return selection()

        self.request.side_effect = late_response
        for reason in ("foreground", "speech_end", "interruption", "close"):
            with self.subTest(reason=reason):
                started.clear()
                task = self.reply()
                await asyncio.wait_for(started.wait(), 1)
                if reason == "foreground":
                    self.events["delegation_created"](SimpleNamespace(source="model"))
                elif reason == "speech_end":
                    self.speech(False)
                elif reason == "interruption":
                    self.visitor("Actually, wait.")
                else:
                    self.events["close"]()
                self.assertTrue(task.cancelling())
                await task
                self.assertIsNone(self.agent._playback)
                if reason not in ("speech_end", "close"):
                    self.speech(False)
        self.bridge.assert_not_called()
        self.assert_private()

    async def test_interruption_drops_follow_up_without_cancelling_first_clip(self):
        self.request.return_value = selection("Yes_2", "SeeSomething_6")
        await self.reply()
        self.visitor("One more thing.")
        await self.agent._playback
        self.bridge.assert_called_once()
        self.assertIn("1 completed", await self.tools["gesture_history"]("Yes_2"))
        self.speech(False)
        self.request.return_value = SimpleNamespace(status="completed", output=[])
        self.transcript("output", "Go ahead.")
        self.speech(True)
        await self.agent.motion.pending
        self.assertEqual(json.loads(self.request.call_args.kwargs["input"]), {
            "visitor": "One more thing.", "reply_start": "Go ahead.", "recent": ["Yes_2"],
        })
        self.assert_private()

    async def test_stillness_latches_across_replies_until_resume(self):
        self.visitor("Zůstaň v ")
        self.transcript("input", "klidu.")
        self.speech(True)
        self.speech(False)
        self.assertIsNone(self.reply())
        self.speech(False)
        self.request.assert_not_awaited()
        self.visitor("Můžeš se zase hýbat.")
        self.speech(True)
        self.speech(False)
        await self.reply()
        await self.agent._playback
        self.bridge.assert_called_once()
        self.assert_private()

    async def test_unconfirmed_motion_prevents_follow_up_and_preserves_history(self):
        self.request.return_value = selection("Yes_2", "SeeSomething_6")
        self.bridge.side_effect = TimeoutError()
        await self.reply()
        await self.agent._playback
        self.bridge.assert_called_once()
        self.assertTrue(self.agent._busy())
        self.assertIn("0 completed", await self.tools["gesture_history"]())
        self.assert_private()


class ModeGTests(ModeFTests):
    MODE = "G"

    async def test_only_saved_annotations_differ_between_modes(self):
        # Compare actual worker prompts against the source files, including order and headings.
        with (patch.object(worker.Pepper, "duplex_session", new_callable=PropertyMock, return_value=Mock()),
              patch("mode_f.AsyncOpenAI", return_value=AsyncMock())):
            annotated = worker.Pepper(mode="F")
            annotated.start_body(Mock())
            annotated._close_motion()
            await annotated.motion.cleanup
        self.assertEqual(annotated.instructions, self.agent.instructions)
        self.assertEqual(annotated.motion.model, self.agent.motion.model)
        self.assertIs(type(annotated.motion), type(self.agent.motion))

        entries = {}
        for name in self.clips:
            source = worker.CATALOG_PATH.with_name("metadata") / f"{name}.json"
            saved = json.loads(source.read_text(encoding="utf-8"))
            entries[f"{name} — {saved['short_caption']} {saved['movement_description']}"] = name
        for full, bare in ((annotated.motion.menu, self.agent.motion.menu),
                           (worker.backend_instructions("F"), worker.backend_instructions("G"))):
            stripped = "\n".join(entries.get(line, line) for line in full.split("\n"))
            self.assertEqual(stripped, bare)
