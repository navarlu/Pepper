"""Offline speaker leakage and interruption check. Run `uv run python tools/benchmark_pepper_echo.py`.

No microphone, robot, network or model calls. Compare both pipelines on exactly
the same quantized, simulated four-channel capture. Positive echo reduction is
better. A visitor change near zero means similar signal strength to the old path.
"""

import audioop
import hashlib
from pathlib import Path
import sys
import wave

import numpy as np
from livekit import rtc
from livekit.rtc.apm import AudioProcessingModule

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services/src"))
from pepper_mic import HOP, RATE, PepperMic  # noqa: E402

CACHE = ROOT / "tools/data/mode_d"
UTTERANCES = ("Dokážeš mi ve třech větách vysvětlit, jak se robot učí pomáhat lidem?",
              "Ahoj Pepper, kdo jsi a co tady děláš?")
SECONDS = 18
FRAME = RATE // 100
OVERLAP = slice(6 * RATE, 10 * RATE)
VISITOR = slice(14 * RATE, 18 * RATE)
# Capture pauses while the render reference continues. The next delivery
# includes every held block, with no silent padding and no simulated drops.
STALLS_MS = ((3000, 3600), (7440, 7560), (8200, 8360), (9040, 9120))


def pcm(samples):
    return (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()


def ulaw(samples):
    return audioop.ulaw2lin(audioop.lin2ulaw(pcm(samples), 2), 2)


def fixtures():
    files = [CACHE / (hashlib.sha256(text.encode()).hexdigest() + ".pcm") for text in UTTERANCES]
    if all(path.exists() for path in files):
        print("Input: cached synthetic 24 kHz utterances")
        yield voices([path.read_bytes() for path in files], [24000, 24000])
    print("Input: repository hello.wav at two playback speeds")
    with wave.open(str(ROOT / "tools/animation_metadata/hello.wav")) as audio:
        raw = audio.readframes(audio.getnframes())
        rate = audio.getframerate()
    yield voices([raw, raw], [rate, int(rate * .79)])


def voices(raw, rates):
    for data, rate in zip(raw, rates):
        converted, _ = audioop.ratecv(data, 2, 1, rate, RATE, None)
        voice = np.frombuffer(converted, "<i2") / 32768.
        yield voice / np.sqrt(np.mean(voice ** 2))


def scene(speaker, visitor, jitter, onset=RATE):
    size = SECONDS * RATE
    reference = np.zeros(size)
    reference[onset:13 * RATE] = .09 * np.resize(speaker, 13 * RATE - onset)
    played = np.frombuffer(ulaw(reference), "<i2") / 32768.
    near = np.zeros(size)
    near[OVERLAP] = near[VISITOR] = .017 * np.resize(visitor, 4 * RATE)
    # A transport stall can change the relative delay after queued audio is
    # drained or discarded. Keep a direct path and two small room reflections.
    t = np.arange(size)
    delay = np.full(size, int(.22 * RATE))
    if jitter:
        for second, ms in ((3, 380), (5, 245), (8, 290), (11, 155)):
            delay[second * RATE:] = ms * RATE // 1000
    gain = np.where(t < 4 * RATE, .41, .26)
    capture = np.random.default_rng(42).normal(0, .0005, (size, 4))
    for ch in range(4):
        for lag, strength in ((0, 1), (73, .22), (217, -.12)):
            capture[:, ch] += gain * strength * played[np.maximum(0, t - delay - lag - ch)]
        capture[:, ch] += np.roll(near, 3 - ch)
    return pcm(reference), ulaw(capture), near


def frame(data):
    return rtc.AudioFrame(data=data, sample_rate=RATE, num_channels=1, samples_per_channel=FRAME)


class Original:
    """Original PepperMic preprocessing followed by LiveKit AEC on 10 ms chunks."""

    def __init__(self):
        self.mic = PepperMic()
        self.apm = AudioProcessingModule(echo_cancellation=True, noise_suppression=False,
                                         high_pass_filter=True, auto_gain_control=False)
        self.apm.set_stream_delay_ms(120)

    def push_reference(self, data):
        self.apm.process_reverse_stream(frame(data))

    def process(self, data):
        mono = pcm(self.mic.process(data))
        chunks = []
        for offset in range(0, len(mono), 2 * FRAME):
            af = frame(mono[offset:offset + 2 * FRAME])
            self.apm.process_stream(af)
            chunks.append(bytes(af.data))
        return np.frombuffer(b"".join(chunks), "<i2") / 32768.


def replay(processor, reference, capture, stalls=()):
    blocks = []
    captured = 0
    for pos in range(0, SECONDS * RATE, HOP):
        for i in range(pos, pos + HOP, FRAME):
            processor.push_reference(reference[2 * i:2 * (i + FRAME)])
        if any(start <= pos * 1000 // RATE < end for start, end in stalls):
            continue
        while captured <= pos:
            blocks.append(processor.process(capture[8 * captured:8 * (captured + HOP)]))
            captured += HOP
    samples = np.concatenate(blocks)
    assert samples.shape == (SECONDS * RATE,) and np.isfinite(samples).all()
    return samples


def rms(x):
    return np.sqrt(np.mean(x ** 2))


def db(x):
    return 20 * np.log10(max(x, 1e-10))


def visitor_db(samples, template):
    # Score the component correlated with the visitor, not overall loudness
    # (residual speaker leakage would otherwise inflate the overlap score).
    # Allow up to 100 ms of processing delay and avoid circular overlap.
    n = 1 << (2 * len(samples) - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(samples, n) * np.fft.rfft(template, n).conj(), n)
    return db(np.max(np.abs(corr[:RATE // 10])) / (len(samples) * rms(template)))


def scores(samples, near, onset=RATE):
    echo = np.r_[samples[onset:6 * RATE], samples[11 * RATE:13 * RATE]]
    return np.array([db(rms(echo)), visitor_db(samples[OVERLAP], near[OVERLAP]),
                     visitor_db(samples[VISITOR], near[VISITOR]), db(rms(samples[:onset]))])


def compare(speaker, visitor):
    from pepper_echo import PepperEcho

    print("path       pipeline   echo dBFS   visitor overlap dBFS   visitor solo dBFS   quiet dBFS")
    for name, jitter, onset, stalls in (("stable", False, RATE, ()),
                                         ("changing", True, RATE, ()),
                                         ("stalled", False, 3 * RATE // 10, STALLS_MS)):
        reference, capture, near = scene(speaker, visitor, jitter, onset)
        results = []
        for processor in (Original, PepperEcho):
            result = scores(replay(processor(), reference, capture, stalls), near, onset)
            results.append(result)
            print(f"{name:10} {processor.__name__:10}"
                  f"{result[0]:9.1f} {result[1]:22.1f} {result[2]:19.1f} {result[3]:12.1f}")
        delta = results[1] - results[0]
        print(f"Echo reduction {-delta[0]:+.1f} dB, visitor change during overlap {delta[1]:+.1f} dB,"
              f" solo {delta[2]:+.1f} dB")


if __name__ == "__main__":
    for speaker, visitor in fixtures():
        compare(speaker, visitor)
