"""Drive Modes F, G and H with fake Live events, streamed Responses and bridge ACKs."""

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
        for mode in ("C", "F", "G", "H"):
            self.assertEqual(worker.active_mode(f"{mode}-1770000000000-1"), mode)
        for mode in ("A", "B", "D", "E", "unknown"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                worker.active_mode(f"{mode}-1770000000000-1")


def selection(gesture="Yes_2", **overrides):
    fields = dict(type="function_call", status="completed", name="play_gesture",
                  call_id=f"call-{gesture}", arguments=json.dumps({"gesture": gesture}))
    return SimpleNamespace(type="response.output_item.done", item=SimpleNamespace(**(fields | overrides)))


def wait_for_speech(seconds):
    return selection(name="wait_for_speech", arguments=json.dumps({"seconds": seconds}))


class Stream:
    """Yield zero or more events, optionally pausing between items and the terminal event."""

    def __init__(self, *events):
        self.events = events
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        self.closed = True

    async def __aiter__(self):
        for event in self.events:
            if callable(event):
                await event()
            else:
                yield event
        response = SimpleNamespace(status="completed", usage=None)
        yield SimpleNamespace(type="response.completed", response=response)


class StreamingCase(IsolatedAsyncioTestCase):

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
        self.request.return_value = Stream(selection())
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
        self.duplex.delegate.assert_not_called()
        self.duplex.append_thinking.assert_not_called()
        self.duplex.send_event.assert_not_called()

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

    async def drain(self):
        if self.agent.motion.pending is not None:
            await asyncio.wait_for(self.agent.motion.pending, 3)
        if self.agent._playback is not None:
            await asyncio.wait_for(asyncio.shield(self.agent._playback), 3)

    def inputs(self):
        return [json.loads(call.kwargs["input"]) for call in self.request.call_args_list]


class ModeFTests(StreamingCase):
    MODE = "F"

    async def test_waits_for_both_speech_and_words_in_either_order(self):
        self.visitor("Ahoj.")
        self.transcript("output", "Ahoj!")
        self.assertIsNone(self.agent.motion.pending)
        self.speech(True)
        await self.drain()
        self.speech(False)
        self.visitor("Co děláš?")
        self.speech(True)
        self.assertIsNone(self.agent.motion.pending)
        self.request.assert_awaited_once()
        self.transcript("output", "Poslouchám tě.")
        await self.drain()
        self.assertEqual([x["new_words"] for x in self.inputs()], ["Ahoj!", "Poslouchám tě."])
        self.assertEqual(self.bridge.call_count, 2)

    async def test_only_conversational_clips_and_no_foreground_movement_tool(self):
        self.assertEqual(set(self.tools), {"gesture_history", "look_at_scene", "lookup_person"})
        self.assertEqual(set(self.agent._clips), {n for n, c in self.clips.items() if c["automatic"]})
        self.assertEqual(len(self.agent._clips), 229)
        self.request.return_value = Stream()
        self.reply()
        await self.drain()
        opts = self.request.call_args.kwargs
        self.assertEqual(opts["model"], "gpt-6.2-sol")
        self.assertEqual(opts["reasoning"], {"effort": "low"})
        self.assertTrue(opts["stream"])
        self.assertFalse(opts["store"])
        self.assertFalse(opts["parallel_tool_calls"])
        self.assertEqual(opts["tool_choice"], "required")
        schemas = {tool["name"]: set(tool["parameters"]["properties"]) for tool in opts["tools"]}
        self.assertEqual(schemas, {"play_gesture": {"gesture"}, "wait_for_speech": {"seconds"}})
        menu = set(opts["instructions"].splitlines())
        foreground = worker.backend_instructions(self.MODE)
        for name, clip in self.clips.items():
            self.assertNotIn(name, self.agent.instructions)
            self.assertNotIn(name, foreground)
            annotated = f"{name} — {clip['caption']} {clip['description']}"
            expected, other = (annotated, name) if self.MODE == "F" else (name, annotated)
            self.assertEqual(expected in menu, clip["automatic"], name)
            self.assertNotIn(other, menu)
        self.bridge.assert_not_called()

    async def test_dispatches_complete_item_before_stream_finishes(self):
        started = asyncio.Event()
        end = asyncio.Event()
        loop = asyncio.get_running_loop()

        def play(name, *, wait_seconds):
            loop.call_soon_threadsafe(started.set)
            return self.complete(name, wait_seconds=wait_seconds)

        self.bridge.side_effect = play
        stream = Stream(SimpleNamespace(type="response.function_call_arguments.delta",
                                        delta='{"gesture":"Me_4"}'),
                        selection(), end.wait, selection())
        self.request.return_value = stream
        self.reply()
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.assertEqual(self.bridge.call_args.args[0], "Yes_2")
        finally:
            end.set()
        await self.drain()
        self.assertTrue(stream.closed)
        self.bridge.assert_called_once()
        self.assertIn("1 matching attempts", await self.tools["gesture_history"]())

    async def test_long_reply_can_use_three_gestures_and_leave_a_beat_still(self):
        self.request.side_effect = [Stream(selection()), Stream(), Stream(selection("Me_4")),
                                    Stream(selection("Explain_7"))]
        self.reply()
        await self.drain()
        self.request.assert_awaited_once()
        self.assertEqual(self.inputs()[0], {
            "visitor": "Rozumíš mi?", "previous": "", "new_words": "Ano, rozumím ti.", "recent": [],
            "seconds_since_gesture": None,
        })
        for words in (" Na chvíli se zamyslím.", " Jsem Pepper.", " Takhle to funguje."):
            self.transcript("output", words)
            await self.drain()
            data = self.inputs()[-1]
            self.assertEqual(data["new_words"].strip(), words.strip())
            self.assertIn("rozumím", data["previous"])
        self.assertEqual(self.inputs()[-1]["recent"], ["Yes_2", "Me_4"])
        self.assertGreaterEqual(self.inputs()[-1]["seconds_since_gesture"], 0)
        self.assertEqual(self.request.await_count, 4)
        self.assertEqual([call.args[0] for call in self.bridge.call_args_list],
                         ["Yes_2", "Me_4", "Explain_7"])
        self.assertIn("3 completed", await self.tools["gesture_history"]())

    async def test_next_segment_after_pause_uses_new_words_and_same_question(self):
        self.request.side_effect = [Stream(), Stream(selection())]
        self.visitor("Tell me a joke.")
        self.speech(True)
        self.transcript("output", "Why did the robot go on a diet?")
        await self.drain()
        self.speech(False)
        self.transcript("output", "It had too many bytes.")
        self.request.assert_awaited_once()
        self.speech(True)
        await self.drain()
        self.assertEqual(self.request.await_count, 2)
        self.assertEqual(self.inputs()[-1]["visitor"], "Tell me a joke.")
        self.assertEqual(self.inputs()[-1]["new_words"], "It had too many bytes.")
        self.bridge.assert_called_once()

    async def test_foreground_task_does_not_animate_or_leak_into_next_turn(self):
        self.visitor("What was your last gesture?")
        self.events["delegation_created"](SimpleNamespace(source="model"))
        self.speech(True)
        self.transcript("output", "I waved.")
        self.speech(False)
        self.request.assert_not_awaited()
        self.reply()
        await self.drain()
        self.assertEqual(self.inputs()[0]["visitor"], "Rozumíš mi?")
        self.assertEqual(self.inputs()[0]["new_words"], "Ano, rozumím ti.")

    def hold_playback(self):
        started = asyncio.Event()
        release = asyncio.Event()
        finish = self.agent._finish_gesture

        async def hold(*args):
            started.set()
            await release.wait()
            return await finish(*args)

        self.enterContext(patch.object(self.agent, "_finish_gesture", new=hold))
        return started, release

    async def test_coalesces_new_words_while_bridge_busy_without_overlapping(self):
        started, release = self.hold_playback()
        self.request.side_effect = [Stream(selection()), Stream(selection("Me_4"))]
        self.reply()
        try:
            await asyncio.wait_for(started.wait(), 2)
            for delta in (" Dále", " vám povím", " o sobě."):
                self.transcript("output", delta)
                await asyncio.sleep(0)
            self.request.assert_awaited_once()
            self.assertTrue(self.agent._busy())
        finally:
            release.set()
        await self.drain()
        self.assertEqual(self.inputs()[-1]["new_words"].strip(), "Dále vám povím o sobě.")
        self.assertEqual([call.args[0] for call in self.bridge.call_args_list], ["Yes_2", "Me_4"])

    async def test_coalesces_new_words_while_selection_is_in_flight(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def deciding():
            started.set()
            await release.wait()

        self.request.side_effect = [Stream(deciding), Stream(selection())]
        task = self.reply()
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.transcript("output", " Začneme")
            self.transcript("output", " spolu.")
            await asyncio.sleep(0)
            self.assertIs(task, self.agent.motion.pending)
            self.request.assert_awaited_once()
        finally:
            release.set()
        await self.drain()
        self.assertEqual(self.request.await_count, 2)
        self.assertEqual(self.inputs()[-1]["new_words"].strip(), "Začneme spolu.")
        self.bridge.assert_called_once()

    async def test_model_chosen_pause_coalesces_new_words_then_reconsiders(self):
        decisions = []
        first = asyncio.Event()

        async def choose(**kwargs):
            decisions.append(asyncio.get_running_loop().time())
            first.set()
            return Stream(wait_for_speech(1.5) if len(decisions) == 1 else selection())

        self.request.side_effect = choose
        self.reply()
        await asyncio.wait_for(first.wait(), 2)
        self.transcript("output", " Mám")
        await asyncio.sleep(.05)
        self.transcript("output", " nápad.")
        await asyncio.sleep(.05)
        self.request.assert_awaited_once()
        self.bridge.assert_not_called()
        await self.drain()
        self.assertEqual(len(decisions), 2)
        self.assertGreaterEqual(decisions[1] - decisions[0], 1.45)
        self.assertEqual(self.inputs()[-1]["new_words"].strip(), "Mám nápad.")
        self.assertIsNone(self.inputs()[-1]["seconds_since_gesture"])
        self.bridge.assert_called_once()

    async def test_interruption_cancels_wait_and_drops_old_words(self):
        self.request.side_effect = [Stream(wait_for_speech(1.5)), Stream(selection())]
        # With no more words there should be no polling or sleeping worker.
        await asyncio.wait_for(self.reply(), .5)
        self.request.assert_awaited_once()
        self.transcript("output", " Old words.")
        waiting = self.agent.motion.pending
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.visitor("How about now?")
        self.speech(False)
        await asyncio.wait_for(asyncio.gather(waiting, return_exceptions=True), .5)
        self.request.assert_awaited_once()
        self.bridge.assert_not_called()
        self.speech(True)
        self.transcript("output", "Now is fine.")
        await self.drain()
        self.assertEqual(self.inputs()[-1]["new_words"], "Now is fine.")
        self.bridge.assert_called_once()

    async def test_invalid_partial_and_request_only_selections_are_silent(self):
        for result in (Stream(selection(arguments="{")), Stream(selection(status="incomplete")),
                       Stream(selection(name="look_at_scene")), Stream(selection(None)),
                       Stream(selection(arguments='{"gesture":"Yes_2","follow_up":"Me_4"}')),
                       Stream(selection("BowShort_1")), Stream(selection("bad/path")),
                       Stream(selection("AirGuitar_1")),
                       Stream(SimpleNamespace(type="response.failed"), selection()), TimeoutError()):
            with self.subTest(result=result):
                self.request.side_effect = [result]
                self.reply()
                await self.drain()
                self.assertIsNone(self.agent._playback)
                self.speech(False)
        self.bridge.assert_not_called()

    async def test_late_stream_after_cancellation_cannot_move(self):
        started = asyncio.Event()

        async def slow():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Model a stream that still yields its final buffered event.
                return

        for reason in ("foreground", "speech_end", "interruption", "stillness", "reconnect", "close"):
            with self.subTest(reason=reason):
                started.clear()
                stream = Stream(slow, selection())
                self.request.return_value = stream
                task = self.reply()
                await asyncio.wait_for(started.wait(), 2)
                if reason == "foreground":
                    self.events["delegation_created"](SimpleNamespace(source="model"))
                elif reason == "speech_end":
                    self.speech(False)
                elif reason == "interruption":
                    self.visitor("Actually, wait.")
                elif reason == "stillness":
                    self.transcript("input", " Stop moving.")
                elif reason == "reconnect":
                    self.events["openai_server_event_received"]({"type": "session.started"})
                else:
                    self.events["close"]()
                self.assertTrue(task.cancelling())
                await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(stream.closed)
                self.assertIsNone(self.agent._playback)
                if reason not in ("speech_end", "close"):
                    self.speech(False)
                if reason == "stillness":
                    self.visitor("Move again.")
                    self.speech(True)
                    self.speech(False)
        self.bridge.assert_not_called()

    async def test_interruption_drops_fresh_words_without_cancelling_inflight_playback(self):
        started, release = self.hold_playback()
        self.reply()
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.transcript("output", " A ještě něco.")
            await asyncio.sleep(0)
            self.visitor("One more thing.")
            self.transcript("output", " Stale fragment.")
            self.speech(False)
            self.assertTrue(self.agent._busy())
        finally:
            release.set()
        await self.drain()
        self.request.assert_awaited_once()
        self.bridge.assert_called_once()
        self.request.return_value = Stream()
        self.transcript("output", "Go ahead.")
        self.speech(True)
        await self.drain()
        data = self.inputs()[-1]
        self.assertEqual(data["visitor"], "One more thing.")
        self.assertEqual(data["previous"], "")
        self.assertEqual(data["new_words"], "Go ahead.")
        self.assertEqual(data["recent"], ["Yes_2"])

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
        self.reply()
        await self.drain()
        self.bridge.assert_called_once()

    async def test_unconfirmed_motion_preserves_bridge_lock_and_history(self):
        self.bridge.side_effect = TimeoutError()
        self.reply()
        await self.drain()
        self.transcript("output", " A ještě něco.")
        await self.drain()
        self.bridge.assert_called_once()
        self.assertTrue(self.agent._busy())
        self.assertIn("0 completed", await self.tools["gesture_history"]())


class ModeGTests(ModeFTests):
    MODE = "G"

    async def test_only_saved_annotations_differ_between_modes(self):
        with (patch.object(worker.Pepper, "duplex_session", new_callable=PropertyMock, return_value=Mock()),
              patch("mode_f.AsyncOpenAI", return_value=AsyncMock())):
            annotated = worker.Pepper(mode="F")
            annotated.start_body(Mock())
            annotated._close_motion()
            await annotated.motion.cleanup
        self.assertEqual(annotated.instructions, self.agent.instructions)
        self.assertEqual(worker.backend_instructions("F"), worker.backend_instructions("G"))
        self.assertEqual(annotated.motion.model, self.agent.motion.model)
        self.assertIs(type(annotated.motion), type(self.agent.motion))

        entries = {}
        for name in self.agent._clips:
            source = worker.CATALOG_PATH.with_name("metadata") / f"{name}.json"
            saved = json.loads(source.read_text(encoding="utf-8"))
            entries[f"{name} — {saved['short_caption']} {saved['movement_description']}"] = name
        stripped = "\n".join(entries.get(line, line) for line in annotated.motion.menu.split("\n"))
        self.assertEqual(stripped, self.agent.motion.menu)


class ModeHTests(StreamingCase):
    MODE = "H"

    def test_direct_voice_has_local_facts_and_no_question_model_or_tools(self):
        self.assertFalse(self.tools)
        self.assertIsNone(worker.backend_instructions("H"))
        for fact in ("Pepper", "Humanoids Lab", "Matěj Hoffmann", "Karlovo náměstí", "Prague"):
            self.assertIn(fact, self.agent.instructions)
        with patch.object(worker.openai.realtime, "GPTLiveModel") as factory:
            worker.create_model("H")
            options = factory.call_args.kwargs
            self.assertEqual(options["delegation"], "client")
            self.assertNotIn("responses_options", options)
            for mode in ("C", "F", "G"):
                worker.create_model(mode)
                self.assertEqual(factory.call_args.kwargs["delegation"], "responses")
                self.assertTrue(factory.call_args.kwargs["responses_options"]["instructions"])

    async def test_annotations_and_gesture_choices_match_f(self):
        f = worker.Pepper(mode="F")
        f.start_body(Mock())
        try:
            self.assertEqual(f.motion.menu, self.agent.motion.menu)
            self.assertEqual(f.motion.model, self.agent.motion.model)
            self.assertEqual(len(self.agent.motion.clips), 229)
            self.assertEqual(f._clips, self.agent._clips)
        finally:
            f._close_motion()
            await f.motion.cleanup
            self.client.close.reset_mock()

    async def test_unexpected_handoff_during_lab_question_keeps_gestures_running(self):
        self.visitor("What does the lab study?")
        self.speech(True)
        self.transcript("output", "We study")
        pending = self.agent.motion.pending
        self.events["delegation_created"](SimpleNamespace(source="model", id="local", mode="client"))
        self.assertIs(self.agent.motion.pending, pending)
        self.duplex.append_thinking.assert_called_once()
        self.assertEqual(self.duplex.append_thinking.call_args.kwargs, {"delegation_id": "local"})
        self.duplex.append_thinking.reset_mock()
        await self.drain()
        self.transcript("output", " how robots learn about their bodies.")
        await self.drain()
        self.assertEqual(self.bridge.call_count, 2)
        self.assertEqual(self.inputs()[-1]["visitor"], "What does the lab study?")
        self.assertEqual(self.inputs()[-1]["previous"], "We study")
        self.speech(False)

    async def test_direct_speech_still_respects_stillness(self):
        self.visitor("Stay still.")
        self.speech(True)
        self.transcript("output", "Okay.")
        self.speech(False)
        self.assertIsNone(self.reply())
        self.speech(False)
        self.request.assert_not_awaited()
        self.bridge.assert_not_called()
        self.visitor("You can move again.")
        self.speech(True)
        self.transcript("output", "Of course.")
        await self.drain()
        self.bridge.assert_called_once()
