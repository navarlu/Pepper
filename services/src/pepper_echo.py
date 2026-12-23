"""Align Pepper's speaker reference to raw capture before gain and mic selection."""

import audioop

import numpy as np
from livekit.rtc import AudioFrame
from livekit.rtc.apm import AudioProcessingModule

from pepper_mic import CHANNELS, HOP, RATE, PepperMic
from session_trace import trace

FRAME = RATE // 100  # LiveKit APM consumes exactly 10 ms.
HISTORY = 16384  # Just over a second at 16 kHz, including the return SSH buffer.
WINDOW = 4 * HOP  # Match 80 ms of raw audio from a fixed physical microphone.
MATCH_CHANNEL = CHANNELS.index("front-right")
RECENT_MATCH_BLOCKS = 12  # 240 ms
RAMP = RATE // 500  # 2 ms
INITIAL_BUFFER = 12 * FRAME  # Allow 120 ms of render history until the first match.
LEAD = 5 * FRAME  # Feed the reference to WebRTC 50 ms ahead of its matching echo.


def find_echo(render, capture):
    """Locate a delayed copy of the speaker signal, regardless of microphone gain.

    Pre-emphasis reduces spurious matches between different voiced vowels.
    Only score complete windows (the valid part of circular correlation).
    """
    x = render.astype(np.float32)
    x[1:] -= .9 * x[:-1]
    y = capture.astype(np.float32)
    y[1:] -= .9 * y[:-1]
    y[0] = 0
    power = y @ y
    if power < len(y) * 10**2 or np.max(np.abs(x)) < 100:
        return None, 0.
    corr = np.fft.irfft(np.fft.rfft(x) * np.fft.rfft(y, len(x)).conj())
    energy = np.cumsum(np.r_[0., x * x], dtype=np.float64)
    denom = np.sqrt(power * np.maximum(energy[len(y):] - energy[:-len(y)], len(y) * 20**2))
    scores = np.abs(corr[:len(denom)]) / denom
    index = int(scores.argmax())
    return index + len(y), float(scores[index])


class PepperEcho(PepperMic):
    """One stable echo path per physical mic. The visitor can speak at any time."""

    def __init__(self):
        super().__init__()
        self.reset_reference()

    def reset_reference(self):
        self._render = np.zeros(HISTORY, dtype=np.int16)
        self._capture = np.zeros(WINDOW, dtype=np.int16)
        self._cursor = None
        self._candidate = None
        self._filters = []
        self._available = False
        self._matches = self._relocks = 0
        self._delay = None
        self._last_match = -RECENT_MATCH_BLOCKS
        self._residual_gain = 1.
        self._attenuated = 0
        self._input_power = self._output_power = self._processed = 0

    @property
    def active(self):
        return bool(self._filters)

    def diagnostics(self):
        """Aggregate levels over each reporting interval. No PCM leaves this object."""
        samples = max(1, self._processed)
        stats = dict(active=self.active, matches=self._matches, realignments=self._relocks,
                     last_delay_ms=self._delay, blocks=self._processed,
                     residual_blocks=self._attenuated,
                     raw_rms=round((self._input_power / samples) ** .5 / 32768, 5),
                     filtered_rms=round((self._output_power / samples) ** .5 / 32768, 5))
        self._input_power = self._output_power = self._processed = 0
        self._attenuated = 0
        return stats

    def push_reference(self, pcm):
        samples = np.frombuffer(pcm, "<i2")
        if len(samples) != FRAME:
            raise ValueError("Expected 10 ms speaker frame")
        self._render[:-FRAME] = self._render[FRAME:]
        self._render[-FRAME:] = samples
        if self._cursor is not None:
            self._cursor -= FRAME
        self._available = True

    def _aligned(self, channels):
        self._capture[:-HOP] = self._capture[HOP:]
        self._capture[-HOP:] = channels[:, MATCH_CHANNEL]
        if self._cursor is None:
            self._cursor = HISTORY - INITIAL_BUFFER - HOP
        # Both remote PCM streams are continuous even if SSH delivers several
        # mic blocks at once. Advance by samples, not by packet arrival time.
        self._cursor += HOP
        if self.blocks % 3 == 0:
            end, score = find_echo(self._render, self._capture)
            # A visitor speaking at the same time can produce an isolated
            # pitch match. Require a strong copy or two consistent offsets.
            candidate = None
            if score >= .35 and end + LEAD <= HISTORY:
                shift = end + LEAD - self._cursor
                repeat = self._candidate is not None and abs(shift - self._candidate) < FRAME // 2
                if score >= .65 or repeat:
                    self._matches += 1
                    self._last_match = self.blocks
                    self._delay = round((HISTORY - end) * 1000 / RATE)
                    if abs(shift) > FRAME:
                        self._relocks += 1
                        self._cursor += shift
                else:
                    candidate = shift
            self._candidate = candidate
        if self._cursor > HISTORY or self._cursor < HOP:
            trace("echo_reference_gap", reason="render_behind" if self._cursor > HISTORY else "capture_behind",
                  **self.diagnostics())
            self.reset_reference()
            return None
        return self._render[self._cursor - HOP:self._cursor]

    def _cancel(self, channels, render):
        if not self._filters:
            # One multichannel APM can downmix the inputs, losing directionality.
            for _ in CHANNELS:
                apm = AudioProcessingModule(echo_cancellation=True, high_pass_filter=True)
                apm.set_stream_delay_ms(LEAD * 1000 // RATE)
                self._filters.append(apm)
        clean = np.empty_like(channels)
        for pos in range(0, HOP, FRAME):
            block = slice(pos, pos + FRAME)
            far = render[block].tobytes()
            for i, apm in enumerate(self._filters):
                apm.process_reverse_stream(AudioFrame(far, RATE, 1, FRAME))
                near = AudioFrame(channels[block, i].tobytes(), RATE, 1, FRAME)
                apm.process_stream(near)
                clean[block, i] = np.frombuffer(near.data, "<i2")
        return clean.tobytes()

    def _reduce_residual(self, mono):
        # The adaptive filters can leak their first syllables or briefly lose
        # lock. Only attenuate copies that survive in the actual mixed output.
        # Allow one analysis hop plus WebRTC's short internal processing delay.
        end = self._cursor - LEAD
        if end < WINDOW or not self._matches:
            self._residual_gain = 1.
            return mono
        _, score = find_echo(self._render[end - WINDOW:end], mono * 32768)
        # After a pause, require a stronger match until the raw path locks again.
        threshold = .32 if self.blocks - self._last_match < RECENT_MATCH_BLOCKS else .60
        gain = 10 ** (-2 * np.clip((score - threshold) / .30, 0., 1.))
        # A short release bridges gaps between adjacent voiced frames without
        # gating an entire turn. Independent speech recovers within 40 ms.
        gain = min(gain, self._residual_gain * 10)
        if gain < 1:
            self._attenuated += 1
        if gain != self._residual_gain:
            mono[:RAMP] *= np.linspace(self._residual_gain, gain, RAMP)
            mono[RAMP:] *= gain
            self._residual_gain = gain
        else:
            mono *= gain
        return mono

    def process(self, pcm):
        if self._available:
            channels = np.frombuffer(pcm, "<i2").reshape(HOP, len(CHANNELS))
            render = self._aligned(channels)
            if render is not None:
                try:
                    filtered = self._cancel(channels, render)
                    # Keep the array's automatic gain from boosting an echo
                    # back up to conversational level as the filters adapt.
                    if self.blocks - self._last_match < RECENT_MATCH_BLOCKS:
                        peak = np.max(np.abs(channels[:, self.selected].astype(float))) / 32768
                        self.gain = min(self.gain, max(1.5, .50 / max(peak, .001)))
                    self._input_power += audioop.rms(pcm, 2) ** 2
                    self._output_power += audioop.rms(filtered, 2) ** 2
                    self._processed += 1
                    pcm = filtered
                except (RuntimeError, ValueError) as exc:
                    trace("echo_failed", error=type(exc).__name__, detail=str(exc)[:160])
                    self.reset_reference()
        mono = super().process(pcm)
        return self._reduce_residual(mono) if self.active else mono
