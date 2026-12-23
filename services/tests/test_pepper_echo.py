"""Robot-free alignment and capture tests for Pepper's four-channel echo path."""

import unittest
from unittest.mock import patch

import numpy as np

from pepper_echo import FRAME, HISTORY, LEAD, WINDOW, PepperEcho, find_echo
from pepper_mic import CHANNELS, HOP, PepperMic


class RecordingFilter:
    """Pass through capture, recording the raw samples supplied to one APM."""

    def __init__(self):
        self.far = []
        self.near = []
        self.remove = 0

    def set_stream_delay_ms(self, delay):
        self.delay = delay

    def process_reverse_stream(self, frame):
        self.far.append(np.frombuffer(frame.data, "<i2").copy())

    def process_stream(self, frame):
        samples = np.frombuffer(frame.data, "<i2")
        self.near.append(samples.copy())
        samples -= self.remove


class PepperEchoTests(unittest.TestCase):
    def setUp(self):
        self.rng = np.random.default_rng(42)
        self.filters = []

        def make_filter(**kwargs):
            apm = RecordingFilter()
            self.filters.append(apm)
            return apm

        self.enterContext(patch("pepper_echo.AudioProcessingModule", side_effect=make_filter))
        self.mic = PepperEcho()

    def capture(self):
        return self.rng.integers(-6000, 6000, size=(HOP, len(CHANNELS)), dtype=np.int16)

    def push(self, render):
        for frame in render.reshape(-1, FRAME):
            self.mic.push_reference(frame.tobytes())

    def test_find_echo_attenuated_delayed_copy_and_independent_voice(self):
        render = self.rng.integers(-12000, 12000, size=HISTORY, dtype=np.int16)
        end = HISTORY - 3527  # Delay need not be a multiple of the audio frame size.
        independent = self.rng.integers(-800, 800, size=WINDOW, dtype=np.int16)
        capture = render[end - WINDOW:end] // 4 + independent
        matched, confidence = find_echo(render, capture)
        self.assertEqual(matched, end)
        self.assertGreater(confidence, .9)
        self.assertLess(find_echo(render, independent)[1], .25)
        self.assertEqual(find_echo(render, np.zeros_like(capture)), (None, 0.))
        self.assertEqual(find_echo(np.zeros_like(render), capture), (None, 0.))

    def test_without_reference_and_after_reset_preserve_microphone_processing(self):
        baseline = PepperMic()
        for _ in range(5):
            pcm = self.capture().tobytes()
            np.testing.assert_array_equal(self.mic.process(pcm), baseline.process(pcm))
        self.assertFalse(self.filters)
        self.push(self.capture()[:, 0])
        pcm = self.capture().tobytes()
        np.testing.assert_array_equal(self.mic.process(pcm), baseline.process(pcm))
        self.assertTrue(self.filters)
        counts = [len(f.near) for f in self.filters]
        self.mic.reset_reference()
        for _ in range(3):
            pcm = self.capture().tobytes()
            np.testing.assert_array_equal(self.mic.process(pcm), baseline.process(pcm))
        self.assertEqual([len(f.near) for f in self.filters], counts)

    def test_each_filter_receives_one_raw_mic_before_gain_and_selection(self):
        self.push(self.rng.integers(-5000, 5000, size=16 * HOP, dtype=np.int16))
        # Simulate different APM outputs, then verify the four channels are
        # reassembled in their original order before PepperMic selects a mic.
        baseline = PepperMic()
        blocks = [self.capture() for _ in range(5)]
        for block in blocks:
            offsets = [apm.remove for apm in self.filters] or [0] * len(CHANNELS)
            cleaned = block - np.array(offsets, dtype=np.int16)
            np.testing.assert_array_equal(self.mic.process(block.tobytes()),
                                          baseline.process(cleaned.tobytes()))
            for i, apm in enumerate(self.filters):
                apm.remove = 100 * (i + 1)
        self.assertEqual(len(self.filters), len(CHANNELS))
        for index, apm in enumerate(self.filters):
            self.assertTrue(all(len(frame) == FRAME for frame in apm.near + apm.far))
            np.testing.assert_array_equal(np.concatenate(apm.near), np.vstack(blocks)[:, index])
            np.testing.assert_array_equal(apm.far, self.filters[0].far)

    def test_burst_does_not_skip_render_samples_during_unrelated_speech(self):
        # Establish the acoustic delay, withhold 280 ms of capture while render
        # continues, then deliver that capture in one burst. The visitor speaks
        # over this interval, so there is no echo match to rescue a bad cursor.
        delay = 13 * HOP
        batches = [1] * 8 + [14] + [1] * 4
        render = self.rng.integers(-10000, 10000, size=delay + sum(batches) * HOP, dtype=np.int16)
        self.push(render[:delay])
        pos = 0
        for batch in batches:
            self.push(render[delay + pos:delay + pos + batch * HOP])
            for _ in range(batch):
                channels = self.capture()
                if batch == 1:
                    channels[:, 3] = render[pos:pos + HOP] // 2
                self.mic.process(channels.tobytes())
                pos += HOP
        far = np.concatenate(self.filters[0].far)
        start = 8 * HOP
        np.testing.assert_array_equal(far[start:], render[start + LEAD:pos + LEAD])

    def test_residual_echo_attenuation_releases_for_independent_speech(self):
        delay = 13 * HOP
        render = self.rng.integers(-10000, 10000, size=delay + 24 * HOP, dtype=np.int16)
        self.push(render[:delay])
        baseline = PepperMic()
        levels = []
        # The fake APM leaves an exact copy of the playback in every channel.
        # Switch to an independent visitor while playback continues.
        for pos in range(0, 24 * HOP, HOP):
            self.push(render[delay + pos:delay + pos + HOP])
            samples = render[pos:pos + HOP] if pos < 18 * HOP else self.capture()[:, 0]
            pcm = np.repeat((samples // 3)[:, None], len(CHANNELS), axis=1).tobytes()
            actual = self.mic.process(pcm)
            normal = baseline.process(pcm)
            if pos:
                levels.append(np.linalg.norm(actual) / np.linalg.norm(normal))
        self.assertLess(max(levels[10:17]), .1)
        self.assertGreater(min(levels[-3:]), .9)
        report = self.mic.diagnostics()
        self.assertEqual(report["blocks"], 24)
        self.assertGreater(report["residual_blocks"], 0)
        self.assertEqual(report["last_delay_ms"], 260)
        self.assertEqual(report["raw_rms"], report["filtered_rms"])
        next_report = self.mic.diagnostics()
        self.assertEqual(next_report["blocks"], 0)
        self.assertEqual(next_report["residual_blocks"], 0)
        self.assertEqual(next_report["matches"], report["matches"])

    def test_stalled_reference_expires_without_cutting_off_microphone(self):
        baseline = PepperMic()
        self.push(self.capture()[:, 0])
        with patch("pepper_echo.trace") as trace:
            for _ in range(20):
                pcm = self.capture().tobytes()
                np.testing.assert_array_equal(self.mic.process(pcm), baseline.process(pcm))
            trace.assert_called_once()
            self.assertEqual(trace.call_args.args[0], "echo_reference_gap")
            self.assertEqual(trace.call_args.kwargs["reason"], "render_behind")
        self.assertFalse(self.mic.active)
        self.push(self.capture()[:, 0])
        self.mic.process(self.capture().tobytes())
        self.assertTrue(self.mic.active)
        self.assertEqual(len(self.filters), 2 * len(CHANNELS))

    def test_rejects_bad_reference_frames(self):
        for samples in (0, FRAME - 1, FRAME + 1):
            with self.subTest(samples=samples), self.assertRaises(ValueError):
                self.mic.push_reference(bytes(samples * 2))

    def test_filter_failure_falls_back_to_unmodified_audio_and_drops_stale_reference(self):
        baseline = PepperMic()
        self.push(self.capture()[:, 0])
        with (
            patch.object(RecordingFilter, "process_stream", side_effect=RuntimeError("test")),
            patch("pepper_echo.trace") as trace,
        ):
            for _ in range(3):
                pcm = self.capture().tobytes()
                np.testing.assert_array_equal(self.mic.process(pcm), baseline.process(pcm))
            trace.assert_called_once()
            self.assertEqual(trace.call_args.args[0], "echo_failed")
