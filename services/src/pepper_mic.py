"""Modes C, F and G use four synchronous microphone channels on Pepper and one mono track on the Pi."""

import asyncio
import audioop
from collections import deque
import time

import numpy as np

from config import PEPPER_SSH_HOST, PEPPER_SSH_USER
from session_trace import trace

RATE = 16000
HOP = RATE // 50  # 20 ms, half of the 40 ms analysis window
CHANNELS = ("rear-left", "rear-right", "front-left", "front-right")
BLOCK_BYTES = HOP * len(CHANNELS) * 2
# PulseAudio compands each sample to one byte for the shared Wi-Fi link.
WIRE_BYTES = HOP * len(CHANNELS)


class PepperMic:
    """Track speech above each channel's background and crossfade between mics."""

    def __init__(self):
        self.window = np.sqrt(np.hanning(2 * HOP))[:, None]
        self.previous = np.zeros((HOP, 4))
        self.tail = np.zeros(HOP)
        self.profiles = deque(maxlen=12)
        self.total = np.zeros((HOP + 1, 4))
        self.noise = None
        self.score = np.zeros(4)
        self.selected = 3  # P4 was the clearest initial choice in lab recordings.
        self.weights = np.eye(4)[self.selected]
        self.gain = 4.0
        self.blocks = 0

    def process(self, pcm):
        current = np.frombuffer(pcm, '<i2').reshape(HOP, 4) / 32768.0
        frames = np.concatenate((self.previous, current))
        self.previous = current
        spectrum = np.fft.rfft(frames * self.window, axis=0)
        power = np.abs(spectrum) ** 2
        self.blocks += 1
        # Estimate stationary noise from the quietest half-second windows
        # in the last six seconds. Average before taking minima to avoid
        # treating random spectral dips as a permanently silent background.
        self.total += power
        if self.blocks <= 25:
            self.noise = self.total / self.blocks
        if self.blocks % 25 == 0:
            self.profiles.append(self.total / 25)
            self.total.fill(0)
            self.noise = np.quantile(self.profiles, .2, axis=0)

        # 150–4000 Hz. Require a sustained advantage before switching. Mixing
        # distant mics continuously can cancel speech at some frequencies.
        band = slice(6, 161)
        ratio = (power[band].sum(0) + 1e-7) / (self.noise[band].sum(0) + 1e-7)
        self.score += .12 * (10 * np.log10(ratio) - self.score)
        # Penalize persistent broadband interference. Prefer P4 on close calls.
        floor = self.noise[band].sum(0) + 1e-7
        rank = self.score - 5 * np.log10(floor / floor.min())
        rank[3] += 3
        best = int(rank.argmax())
        if self.blocks > 25 and self.score[best] > 6 and rank[best] > rank[self.selected] + 4:
            self.selected = best
        self.weights *= .8
        self.weights[self.selected] += .2

        mask = np.maximum(.07, 1 - 1.6 * self.noise / (power + 1e-10))
        mask[:6] = 0
        mono = (spectrum * mask * self.weights).sum(axis=1)
        clean = np.fft.irfft(mono) * self.window[:, 0]
        out = self.tail + clean[:HOP]
        self.tail = clean[HOP:]

        # Limit loud speaker leakage quickly and only raise gain during speech.
        target = min(24., .75 / max(.001, np.max(np.abs(out))))
        old_gain = self.gain
        if target < self.gain:
            self.gain = target
            old_gain = target
        elif self.score[self.selected] > 4:
            self.gain += .06 * (target - self.gain)
        return out * np.linspace(old_gain, self.gain, HOP)


async def capture(callback, stop):
    remote = (f"exec parec --raw -d alsa_input.PCH.input-microphones --format=ulaw "
              f"--rate={RATE} --channels=4 --channel-map={','.join(CHANNELS)} "
              "--no-remix --latency-msec=40")
    print(f"[pepper-mic] opening {PEPPER_SSH_HOST} channels={CHANNELS} rate={RATE}")
    proc = await asyncio.create_subprocess_exec(
        "ssh", "-T", "-i", "/run/secrets/pepper", "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5",
        "-oServerAliveInterval=3", "-oServerAliveCountMax=2",
        f"{PEPPER_SSH_USER}@{PEPPER_SSH_HOST}", remote,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE)
    try:
        mic = PepperMic()
        logged = 0
        previous = None
        max_gap = 0.
        max_process = 0.
        trace("mic_open", rate=RATE, channels=CHANNELS, encoding="ulaw")
        while not stop.is_set():
            try:
                block = await asyncio.wait_for(proc.stdout.readexactly(WIRE_BYTES), 3 if mic.blocks else 8)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError) as exc:
                trace("mic_failed", blocks=mic.blocks, error=type(exc).__name__)
                raise RuntimeError(f"Pepper audio stalled or disconnected after {mic.blocks} blocks") from exc
            received = time.monotonic()
            if previous is not None:
                gap = (received - previous) * 1000
                max_gap = max(max_gap, gap)
                if gap > 150:
                    trace("mic_gap", interval_ms=round(gap), blocks=mic.blocks)
            previous = received
            callback(mic.process(audioop.ulaw2lin(block, 2)), HOP, None, None)
            max_process = max(max_process, (time.monotonic() - received) * 1000)
            if time.monotonic() - logged >= 5:
                logged = time.monotonic()
                trace("mic_capture", channel=CHANNELS[mic.selected], blocks=mic.blocks,
                      contrast_db=mic.score.round(1).tolist(), gain=round(mic.gain, 1),
                      max_interval_ms=round(max_gap, 1), max_process_ms=round(max_process, 1))
                max_gap = max_process = 0.
                print(f"[pepper-mic] channel={CHANNELS[mic.selected]} "
                      f"contrast_db={mic.score.round(1)} gain={mic.gain:.1f} blocks={mic.blocks}")
    finally:
        if proc.returncode is None:
            proc.terminate()
        try:
            await asyncio.wait_for(proc.communicate(), 2)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
        print(f"[pepper-mic] closed status={proc.returncode}")
