"""Run with PYTHONPATH=services/src uv run python -m unittest discover services/tests."""

import unittest

import numpy as np

from pepper_mic import BLOCK_BYTES, HOP, RATE, PepperMic


class PepperMicTests(unittest.TestCase):
    def test_silence_and_loud_input(self):
        mic = PepperMic()
        for _ in range(50):
            np.testing.assert_array_equal(mic.process(bytes(BLOCK_BYTES)), np.zeros(HOP))
        rng = np.random.default_rng(42)
        for _ in range(50):
            output = mic.process(rng.bytes(BLOCK_BYTES))
            self.assertLessEqual(np.max(np.abs(output)), .751)

    def test_switches_for_speech_above_steady_noise(self):
        rng = np.random.default_rng(12)
        mic = PepperMic()
        tone = 3500 * np.sin(2 * np.pi * 500 * np.arange(HOP) / RATE)
        for i in range(175):
            frame = rng.normal(size=(HOP, 4)) * [800, 70, 70, 70]
            if i >= 75:
                frame[:, 1 if i < 125 else 2] += tone
            mic.process(frame.astype('<i2').tobytes())
            if i in (74, 124, 174):
                self.assertEqual(mic.selected, {74: 3, 124: 1, 174: 2}[i])
                self.assertAlmostEqual(mic.weights.sum(), 1)
