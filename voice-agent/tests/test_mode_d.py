"""Offline checks for Mode D. No model connection, directory or hardware."""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, PropertyMock, patch

import agent_gpt_live as worker
import mode_d_prompts


def completed(name, *, wait_seconds):
    assert wait_seconds == worker.D_CLIPS[name]["duration_s"]
    return 200, json.dumps(dict(name=name, ok=True, completed=True))


class ModeDTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.duplex = Mock()
        self.enterContext(patch.object(worker.Pepper, "duplex_session", new_callable=PropertyMock,
                                       return_value=self.duplex))
        self.bridge = self.enterContext(patch.object(worker, "post_animation", side_effect=completed))
        self.agent = worker.Pepper(mode="D")
        self.agent.start_body(Mock())
        self.tools = {tool.info.name: tool for tool in self.agent.tools}

    def speech(self, speaking):
        old, new = ("listening", "speaking") if speaking else ("speaking", "listening")
        self.agent._speech_state(SimpleNamespace(old_state=old, new_state=new))

    def visitor(self, text):
        self.agent._user_state(SimpleNamespace(new_state="speaking"))
        self.agent._visitor_input(dict(type="session.input_transcript.delta", delta=text))

    def test_isolation_and_model(self):
        self.assertIsNone(self.agent.body)
        self.assertEqual(set(self.tools), {"play_gesture", "gesture_history", "lookup_person", "look_at_scene"})
        self.assertEqual(len(self.agent.tools), 4)
        for name, clip in worker.D_CLIPS.items():
            self.assertFalse(clip["has_sound"])
            self.assertIn(name, worker.backend_instructions("D"))
            self.assertIn(clip["caption"], worker.backend_instructions("D"))
            self.assertNotIn(name, self.agent.instructions)
        with patch.object(worker.openai.realtime, "GPTLiveModel") as factory:
            worker.create_model("D")
            options = factory.call_args.kwargs["responses_options"]
            self.assertEqual(options["model"], "gpt-6.2-sol")
            self.assertEqual(options["reasoning"], {"effort": "low"})
            self.assertFalse(options["parallel_tool_calls"])
        for mode, count in (("A", 3), ("B", 3), ("C", 4)):
            self.assertEqual(len(worker.Pepper(mode=mode).tools), count)

    async def test_one_handoff_and_serial_pair(self):
        self.visitor("Tell me about space")
        self.speech(True)
        self.duplex.delegate.assert_called_once_with(mode_d_prompts.ON_SPEECH)
        self.agent._delegated(SimpleNamespace(source="manual"))
        play = self.tools["play_gesture"]
        self.assertIn("requested", await play("Yes_2", "SeeSomething_6"))
        self.assertIn("skipped", await play("Me_2"))
        await self.agent._playback
        self.assertEqual([call.args[0] for call in self.bridge.call_args_list], ["Yes_2", "SeeSomething_6"])
        self.assertIn("2 completed", await self.tools["gesture_history"]())
        self.assertIn("1 completed", await self.tools["gesture_history"]("SeeSomething_6"))
        self.speech(False)
        self.assertIn("skipped", await play("Yes_2"))
        self.speech(True)
        self.duplex.delegate.assert_called_once()

    async def test_explicit_request_returns_confirmed_result(self):
        self.agent._delegated(SimpleNamespace(source="model"))
        self.assertEqual(await self.tools["play_gesture"]("Hey_10"), "Hey_10: completed.")
        self.duplex.append_thinking.assert_not_called()

    async def test_foreground_task_and_invalid_plan(self):
        self.visitor("What did you do?")
        self.agent._delegated(SimpleNamespace(source="model"))
        self.speech(True)
        self.duplex.delegate.assert_not_called()
        for pair in (("unknown", ""), ("Yes_2", "unknown")):
            self.assertIn("Unsupported", await self.tools["play_gesture"](*pair))
        self.bridge.assert_not_called()

    async def test_interruption_does_not_restart_the_pair(self):
        self.visitor("Tell me about space")
        self.speech(True)
        self.agent._delegated(SimpleNamespace(source="manual"))
        await self.tools["play_gesture"]("Yes_2", "BodyTalk_4")
        self.speech(False)
        self.speech(True)
        await self.agent._playback
        self.bridge.assert_called_once()

    async def test_late_selection_is_discarded(self):
        self.visitor("Tell me about space")
        self.speech(True)
        self.visitor("Actually, wait")
        self.agent._delegated(SimpleNamespace(source="manual"))
        self.assertIn("skipped", await self.tools["play_gesture"]("Me_2"))
        self.bridge.assert_not_called()

    def test_unavailable_delegation_does_not_retry(self):
        self.duplex.delegate.side_effect = worker.llm.RealtimeError("busy")
        self.visitor("Hello")
        self.speech(True)
        self.speech(False)
        self.speech(True)
        self.duplex.delegate.assert_called_once()
        self.bridge.assert_not_called()

    async def test_stillness_and_close(self):
        self.visitor("Tell me about space")
        self.speech(True)
        self.agent._delegated(SimpleNamespace(source="manual"))
        await self.tools["play_gesture"]("Yes_2", "BodyTalk_4")
        self.visitor("Zůstaň v klidu")
        await self.agent._playback
        self.bridge.assert_called_once()
        self.assertIn("skipped", await self.tools["play_gesture"]("Me_2"))
        self.visitor("Můžeš se zase hýbat")
        self.agent._delegated(SimpleNamespace(source="model"))
        self.assertIn("completed", await self.tools["play_gesture"]("Me_2"))
        await self.agent._playback
        self.agent._close_motion()
        self.assertIn("skipped", await self.tools["play_gesture"]("Me_2"))

    async def test_missing_confirmation_suppresses_second(self):
        self.bridge.side_effect = TimeoutError()
        self.visitor("Tell me about space")
        self.speech(True)
        self.agent._delegated(SimpleNamespace(source="manual"))
        await self.tools["play_gesture"]("Yes_2", "Me_2")
        await self.agent._playback
        self.bridge.assert_called_once()
        self.assertIn("0 completed", await self.tools["gesture_history"]())
        self.assertTrue(self.agent._busy())

    @patch.object(worker, "camera_snapshot", return_value=b"frame")
    async def test_vision_queues_one_image_and_returns_text(self, snapshot):
        result = await self.tools["look_at_scene"]("What colour?")
        self.duplex.send_event.assert_called_once()
        event = self.duplex.send_event.call_args.args[0]
        self.assertEqual(event["type"], "response.item.create")
        image = event["item"]["content"][0]
        self.assertEqual(image["image_url"], "data:image/jpeg;base64,ZnJhbWU=")
        self.assertNotIn("base64", result)
        snapshot.side_effect = TimeoutError()
        self.assertIn("unavailable", await self.tools["look_at_scene"]("What colour?"))
        self.duplex.send_event.assert_called_once()
