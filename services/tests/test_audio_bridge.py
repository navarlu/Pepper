"""Playback regression tests. No network or audio devices required."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import audio_bridge as bridge


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.player = bridge.AudioBridge()
        self.pipe = Mock()
        self.pipe.poll.return_value = None
        self.pipe.stdin.write.side_effect = len
        self.player._paplay_proc = self.pipe
        self.player._publish_speaker_first_sound = AsyncMock()
        self.player._publish_speaker_drained = AsyncMock()

    async def test_keepalive_preserves_tail_and_allows_drain(self):
        with patch.multiple(bridge, INTERNAL=True, PRIME_MS=120, FRAME_MS=40):
            self.assertIn("--format=ulaw", bridge._build_ssh_cmd()[-1])
            await self.player._write_paplay(bytes(320), voiced=False)
            await asyncio.sleep(0)
            self.player._publish_speaker_first_sound.assert_not_called()
            priming_samples = bridge.PEPPER_STREAM_RATE * 120 // 1000
            self.assertEqual(self.pipe.stdin.write.call_args.args[0], b"\xff" * (160 + priming_samples))
            await self.player._write_paplay(b"\x00\x20" * 160, voiced=True)
            self.assertEqual(len(self.pipe.stdin.write.call_args.args[0]), 160)
            task = asyncio.create_task(self.player._handle_drain_request())
            await asyncio.sleep(.04)
            # Quiet samples are sent even below the voice detection threshold.
            await self.player._write_paplay(b"\x10\x00" * 160, voiced=False)
            self.assertNotEqual(self.pipe.stdin.write.call_args.args[0], b"\xff" * 160)
            self.assertFalse(task.done())
            await asyncio.wait_for(task, 1)
            self.player._publish_speaker_drained.assert_awaited_once()
            self.player._publish_speaker_first_sound.assert_awaited_once()
            self.assertIsNone(self.player._first_sound_ts)

    async def test_usb_modes_keep_linear_pcm(self):
        with patch.object(bridge, "INTERNAL", False):
            self.assertIn("--format=s16le", bridge._build_ssh_cmd()[-1])
            data = bytes(range(160)) * 2
            await self.player._write_paplay(data, voiced=True)
            self.pipe.stdin.write.assert_called_once_with(data)
