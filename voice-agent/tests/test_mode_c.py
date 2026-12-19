"""Offline checks for gesture prompt selection and private motion receipts."""

import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, PropertyMock, patch

import mode_c_prompts
from agent_gpt_live import GESTURES, Pepper, VOICE_INSTRUCTIONS, PEPPER_FACTS, backend_instructions


class ModeCTests(IsolatedAsyncioTestCase):
    def test_prompts(self):
        for mode in ('A', 'B'):
            self.assertEqual(Pepper(mode=mode).instructions, VOICE_INSTRUCTIONS.format(
                handoff='delegate to the backend', facts=PEPPER_FACTS))
            self.assertNotIn(mode_c_prompts.CAPABILITIES, backend_instructions(mode))
        voice = Pepper(mode='C').instructions
        backend = backend_instructions('C')
        self.assertIn(mode_c_prompts.CAPABILITIES, voice)
        self.assertIn(mode_c_prompts.CAPABILITIES, backend)
        self.assertNotIn('SpawnThinking', voice)
        self.assertEqual(set(GESTURES), set(mode_c_prompts.INTENTS))
        for name, clip in GESTURES.items():
            self.assertIn(f"{name} ({clip['duration_s']:.2f} s)", backend)
            self.assertIn(mode_c_prompts.INTENTS[name], backend)
            self.assertIn(clip['caption'], backend)

    @patch('agent_gpt_live.post_animation')
    async def test_private_receipts_and_no_overlap(self, post):
        post.return_value = (200, json.dumps(dict(ok=True, completed=True, name='Hey_1')))
        for mode in ('A', 'B', 'C'):
            agent = Pepper(mode=mode)
            duplex = Mock()
            with patch.object(Pepper, 'duplex_session', new_callable=PropertyMock, return_value=duplex):
                self.assertIn('requested', await agent.play_gesture('Hey_1'))
                self.assertIn('skipped', await agent.play_gesture('Me_1'))
                self.assertEqual(duplex.append_thinking.call_count, int(mode == 'C'))
                if mode == 'C':
                    self.assertIn('requested', duplex.append_thinking.call_args.args[0])
                await agent._playback
                self.assertIn('Hey_1: completed', duplex.append_thinking.call_args.args[0])
                self.assertIn('1 completed', await agent.gesture_history())
        self.assertEqual(post.call_count, 3)

    @patch('agent_gpt_live.post_animation', side_effect=TimeoutError())
    async def test_unconfirmed_motion_stays_unconfirmed(self, post):
        agent = Pepper(mode='C')
        duplex = Mock()
        with patch.object(Pepper, 'duplex_session', new_callable=PropertyMock, return_value=duplex):
            await agent.play_gesture('Me_1')
            await agent._playback
            self.assertIn('completion unconfirmed', duplex.append_thinking.call_args.args[0])
            self.assertIn('skipped', await agent.play_gesture('Hey_1'))
            self.assertIn('0 completed', await agent.gesture_history())
            post.assert_called_once()
