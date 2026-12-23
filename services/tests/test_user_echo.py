"""Exercise mic publication and reference lifecycle without a device or LiveKit room."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

import user_client as user
from pepper_mic import HOP, RATE


class UserEchoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ready = root / "services/data/pepper-mic-ready"
        self.ready.parent.mkdir(parents=True)
        self.enterContext(patch.multiple(user, ROOT_ENV_PATH=root / ".env",
                                         USER_MIC_SAMPLE_RATE=RATE, USER_MIC_CHANNELS=1,
                                         USER_CLIENT_TEST_MODE="publish"))
        self.enterContext(patch.object(user, "socket"))
        self.enterContext(patch.object(user, "SessionWatcher"))
        self.enterContext(patch.object(user, "trace"))
        self.enterContext(patch.object(user.UserAudioClient, "_resolve_sounddevice",
                                       side_effect=AssertionError("No audio hardware")))
        self.enterContext(patch.object(user.rtc, "Room", side_effect=AssertionError("No room")))
        self.source = self.enterContext(patch.object(user.rtc, "AudioSource")).return_value
        self.source.queued_duration = 0.
        self.published = asyncio.Queue()
        self.source.capture_frame = AsyncMock(side_effect=self.published.put)
        self.stream = self.enterContext(patch.object(user.rtc.AudioStream, "from_track"))
        self.apm = self.enterContext(patch.object(user, "AudioProcessingModule"))
        self.array = self.enterContext(patch("pepper_echo.PepperEcho"))
        self.events = {}
        self.agent = SimpleNamespace(identity="agent-test", kind=user.rtc.ParticipantKind.PARTICIPANT_KIND_AGENT)
        self.room = SimpleNamespace(on=self.register, disconnect=AsyncMock())

    def register(self, name, fn=None):
        def add(callback):
            self.events[name] = callback
            return callback
        return add(fn) if fn else add

    def client(self, mode):
        session = f"{mode}-1234567890123-4" if mode else ""
        with patch.dict(os.environ, PEPPER_LLM_SESSION=session):
            client = user.UserAudioClient()
        client._register_room_handlers(self.room)
        return client

    async def subscribe(self, sid, sample):
        track = SimpleNamespace(kind=user.rtc.TrackKind.KIND_AUDIO, sid=sid)
        frame = user.rtc.AudioFrame(bytes([sample, 0]) * user.APM_SAMPLES_PER_FRAME,
                                    RATE, 1, user.APM_SAMPLES_PER_FRAME)
        consumed = asyncio.Event()

        async def frames():
            yield SimpleNamespace(frame=frame)
            consumed.set()
            await asyncio.Event().wait()

        self.stream.return_value = frames()
        self.events["track_subscribed"](track, None, self.agent)
        await asyncio.wait_for(consumed.wait(), 1)
        return track, frame

    async def test_all_tablet_modes_use_the_pepper_array(self):
        for mode in "CFGH":
            with self.subTest(mode=mode):
                client = self.client(mode)
                client._reset_runtime_state()
                self.assertIs(client._pepper_echo, self.array.return_value)
                self.assertIsNone(client._resampler)
        self.apm.assert_not_called()

    async def test_pepper_capture_and_render_share_one_processor(self):
        client = self.client("F")
        processor = self.array.return_value

        async def connect():
            client.room = self.room
            _, frame = await self.subscribe("pepper", 42)
            processor.push_reference.assert_called_once_with(frame.data)

        async def capture(callback, stop, mic):
            self.assertIs(mic, processor)
            mono = np.linspace(-.2, .2, HOP)
            callback(mono, HOP, None, None)
            published = [await asyncio.wait_for(self.published.get(), 1) for _ in range(2)]
            self.assertEqual(b"".join(bytes(f.data) for f in published),
                             (mono * 32767).astype(np.int16).tobytes())
            self.assertEqual(self.ready.read_text(), client.session_id)
            processor.reset_reference.reset_mock()

        client.connect = connect
        with patch("pepper_mic.capture", new=capture):
            await client._run_once()
        self.room.disconnect.assert_awaited_once()
        self.assertFalse(client._reference_present.is_set())
        processor.reset_reference.assert_called()
        self.array.assert_called_once()
        self.apm.assert_not_called()

    async def test_switch_and_unsubscribe_clear_only_the_outgoing_reference(self):
        client = self.client("G")
        client._reset_runtime_state()
        processor = self.array.return_value
        old, _ = await self.subscribe("old", 11)
        previous = client._reference_task
        processor.reset_mock()
        new, frame = await self.subscribe("new", 22)
        await previous
        processor.reset_reference.assert_called_once()
        processor.push_reference.assert_called_once_with(frame.data)
        self.events["track_unsubscribed"](old, None, self.agent)
        self.assertTrue(client._reference_present.is_set())
        processor.reset_reference.assert_called_once()
        task = client._reference_task
        self.events["track_unsubscribed"](new, None, self.agent)
        await task
        self.assertFalse(client._reference_present.is_set())
        self.assertEqual(processor.reset_reference.call_count, 2)

    async def test_replacing_same_track_does_not_clear_new_reference(self):
        client = self.client("C")
        client._reset_runtime_state()
        await self.subscribe("shared", 1)
        previous = client._reference_task
        self.array.return_value.reset_mock()
        track, frame = await self.subscribe("shared", 2)
        await previous
        self.array.return_value.reset_reference.assert_called_once()
        self.array.return_value.push_reference.assert_called_once_with(frame.data)
        self.assertTrue(client._reference_present.is_set())
        current = client._reference_task
        self.events["track_unsubscribed"](track, None, self.agent)
        await current

    async def test_usb_resamples_and_filters_one_mono_stream(self):
        client = self.client("")
        with patch.object(user, "USER_MIC_SAMPLE_RATE", 48000), \
                patch.object(user.rtc, "AudioResampler") as resampler:
            client._reset_runtime_state()
        reference, frame = await self.subscribe("usb", 27)
        mono = bytes([5, 0]) * user.APM_SAMPLES_PER_FRAME
        resampler.return_value.push.return_value = [SimpleNamespace(data=mono)]
        raw = bytes(3 * len(mono))
        task = asyncio.create_task(client._audio_sender_loop())
        try:
            client.audio_queue.put_nowait((raw, len(raw) // 2, 0.))
            published = await asyncio.wait_for(self.published.get(), 1)
            self.array.assert_not_called()
            self.apm.assert_called_once()
            self.apm.return_value.process_reverse_stream.assert_called_once_with(frame)
            resampler.return_value.push.assert_called_once_with(raw)
            self.apm.return_value.process_stream.assert_called_once_with(published)
            self.assertEqual(bytes(published.data), mono)
            self.assertFalse(self.ready.exists())
        finally:
            ref_task = client._reference_task
            self.events["track_unsubscribed"](reference, None, self.agent)
            await ref_task
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
