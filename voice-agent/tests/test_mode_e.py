"""Offline catalog and playback checks for the expanded backend menu."""

import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, PropertyMock, patch

import agent_gpt_live as worker
import mode_e_catalog


class ModeETests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = worker.Pepper(mode="E")
        self.clips = mode_e_catalog.load(worker.CATALOG_PATH)
        self.duplex = Mock()
        self.enterContext(patch.object(worker.Pepper, "duplex_session", new_callable=PropertyMock,
                                       return_value=self.duplex))
        self.agent.start_body(Mock())
        self.post = self.enterContext(patch.object(worker, "post_animation", side_effect=self.complete))
        self.play = next(tool for tool in self.agent.tools if tool.info.name == "play_gesture")

    def complete(self, name, *, wait_seconds):
        self.assertEqual(wait_seconds, self.clips[name]["duration_s"])
        return 200, json.dumps(dict(name=name, ok=True, completed=True))

    def start_reply(self):
        self.agent._user_state(SimpleNamespace(new_state="speaking"))
        self.agent._speech_state(SimpleNamespace(old_state="listening", new_state="speaking"))
        self.agent._delegated(SimpleNamespace(source="manual"))

    def test_expanded_menu_and_mode_isolation(self):
        self.assertIsNone(self.agent.body)
        self.assertEqual(self.agent.instructions, worker.Pepper(mode="D").instructions)
        self.assertEqual(worker.backend_model("E"), "gpt-6.2-sol")
        self.assertEqual({tool.info.name for tool in self.agent.tools},
                         {"play_gesture", "gesture_history", "look_at_scene", "lookup_person"})
        self.assertEqual(set(self.clips), {k for k, c in worker.CATALOG.items() if not c["has_sound"]})
        automatic = {k for k, c in self.clips.items() if c["automatic"]}
        self.assertTrue(set(worker.D_CLIPS) < automatic)
        self.assertGreater(len(automatic), 200)
        self.assertNotIn("Explain_10", worker.backend_instructions("D"))
        prompt = worker.backend_instructions("E")
        common, special = prompt.split("\nRequest only\n")
        for name, clip in self.clips.items():
            source = worker.CATALOG_PATH.with_name("metadata") / f"{name}.json"
            data = json.loads(source.read_text(encoding="utf-8"))
            self.assertEqual(clip["caption"], data["short_caption"])
            self.assertTrue(data["movement_description"])
            line = f"{name} ({clip['duration_s']:.2f}) {clip['caption']} {data['movement_description']}"
            self.assertIn(line, common if name in automatic else special)
            if name in automatic:
                self.assertTrue(data["conversational"])
                self.assertIn(data["speech_compatibility"], ("during_speech", "either"))
                self.assertLessEqual(clip["duration_s"], mode_e_catalog.MAX_AUTOMATIC_SECONDS)

    async def test_new_pair_uses_catalog_durations(self):
        self.start_reply()
        self.assertIn("requested", await self.play("Explain_10", "Give_3"))
        await self.agent._playback
        self.assertEqual([call.args[0] for call in self.post.call_args_list], ["Explain_10", "Give_3"])
        self.assertIn("2 completed", await self.agent.motion_history())

    async def test_rejects_unsuitable_pairs_and_sound(self):
        self.start_reply()
        for first, second in (("BowShort_1", ""), ("Hey_6", "BowShort_1"), ("Zombie_1", ""),
                              ("AirGuitar_1", ""), ("Hey_6", "AirGuitar_1"), ("bad/path", "")):
            await self.play(first, second)
            self.assertIsNone(self.agent._playback)
        self.agent._delegated(SimpleNamespace(source="model"))
        self.assertIn("skipped", await self.play("BowShort_1", "Hey_6"))
        self.assertIn("completed", await self.play("BowShort_1"))
        self.post.assert_called_once()
