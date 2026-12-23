# Pepper GPT Live receptionist

GPT Live 1.1 hears the visitor through LiveKit and streams its reply to Pepper’s speakers.
Pepper speaks as a robot in Matěj Hoffmann’s Humanoids Lab. She can gesture while talking.
Modes C, F and G also support camera checks and FEL staff contact lookup.

## Use Pepper’s CTU menu

Tap **LLM** on either CTU home page. Choose a mode and wait for the blue circle to pulse.

| Mode | How Pepper gestures |
|---|---|
| [C](docs/mode-c.md) | Original baseline with its own gesture controller and a small set of clips. |
| [F](docs/mode-f.md) | The gesture model sees each clip’s name, short caption and full movement description. |
| [G](docs/mode-f.md) | The gesture model sees only the clip names. |
| [H](docs/mode-f.md#mode-h) | GPT-Live answers directly. The gesture model uses the same full descriptions as F. |

F, G and H share a streaming gesture selector. During speech
the gesture model sees new words and can choose a movement or decide how long
to wait. There is no gesture count per reply. All three use only the 229 silent
conversational clips. Movement commands are disabled. The voice receives no
automatic movement receipts. Say “Zůstaň v klidu”
to pause new gestures and “Můžeš se zase hýbat” to resume.
[Modes A, B, D and E are archived](archive/llm-modes/README.md).

Standalone sessions default to Mode C. The worker receives
the mode and unique session ID in LiveKit dispatch metadata. The blue
circle pulses when the voice agent is ready. **End** returns to the mode
picker. **Home** and either front bumper return to CTU. The three speaker
buttons control Pepper’s volume on both LLM screens.

On the configured Pi, `.ctu-menu-enabled` selects menu mode.
`pepper-ctu-mode.service` watches the robot’s focus and selected session.
It keeps one LiveKit worker process warm without a microphone or model
session. Choosing a mode starts audio and dispatches a new job. End stops
the dispatcher and audio clients, deletes the dedicated room and clears
readiness markers before another session starts. Session logs are retained.
Restart the controller after changing worker code to reload the warm process. To inspect the
controller, run `journalctl --user -u pepper-ctu-mode.service -f`.
The current [CTU demo](robot/onboard/ctu_demo_pkg/) and [LLM app](robot/onboard/fel_receptionist_pkg/) are both tracked as editable, deployable packages.
[Build and recovery instructions](robot/onboard/LLM.md).

### Pepper microphones in all tablet modes

The Pi captures Pepper’s four synchronized 16 kHz μ-law channels over SSH.
It matches the agent’s audio track to the raw front-right mic to estimate playback
delay. A separate WebRTC filter cancels the speaker signal on each channel
before noise estimation, mic selection, gain and queueing. The Pi starts on
front-right and crossfades toward the mic with the strongest speech-band contrast.
A final check reduces any remaining speaker audio that closely matches the
reference. The microphone stays open so visitors can interrupt Pepper.

The Pi publishes one 16 kHz LiveKit track. If the speaker reference drops out,
the Pi keeps processing the array and resumes cancellation when audio returns.
A stalled microphone stream triggers reconnection. The USB microphone is used
only in standalone operation.

Run `uv run --offline python tools/benchmark_pepper_echo.py` to compare both
filters on simulated speech, interruptions, variable playback delay and delayed
mic packets. The benchmark uses the repository’s sample clip and any matching
cached synthetic utterances. It needs no robot or microphone.

The controller adds `docker/docker-compose.pepper-mic.yml` for all tablet sessions.
It needs the Pi user’s existing `~/.ssh/pepper` key and a verified entry for
`PEPPER_SSH_HOST` in `~/.ssh/known_hosts`. Both files are mounted read-only.
Check `docker compose --env-file .env -f docker/docker-compose.yml logs -f user-client`
for the selected channel, gain, frame count and echo cancellation status.
The picker reports Pepper ready only after the current session publishes audio.

Each mode limits the LiveKit source queue to 120 ms and buffers up to twelve
20 ms blocks before it. If the Pi falls behind, the oldest pending blocks
are dropped to keep speech current. The speaker bridge opens SSH during
startup. In every tablet mode it sends continuous 40 ms μ-law frames, including pauses
and quiet endings. It primes each new SSH connection with 120 ms of silence
and requests a 90 ms PulseAudio buffer. The extra lead absorbs Wi-Fi jitter
at the cost of some playback delay. It does not accumulate per reply.

### Inspect a conversation

In any mode, tap **Live details** under **End** to see the latest
completed transcripts, speaking state, recent tools, mic level, queue and
model response gap. All tablet modes also show the selected Pepper mic and speaker
underruns. The gap measures model speech onset, before speaker playback.
The panel polls every 400 ms while open. **Hide details** clears the screen
and stops polling. Each conversation starts with details hidden. Anyone
looking at the tablet can read the displayed text.

The Pi writes each tablet session to `services/data/conversations/<session>.jsonl`.
These private, Git-ignored files contain recognized speech from both sides,
tool arguments and results (up to 1,500 characters), and timing data. They
can contain names and contact details. No audio is saved by this logger.
Files remain on the Pi until removed. Standalone sessions log to Docker.

From the repository root, follow the newest tablet session after selecting a mode.

```bash
latest=$(ls -t services/data/conversations/*.jsonl | head -1)
tail -n +1 -f "$latest" | jq --unbuffered -c 'select(.event != "mic_capture")'
```

- `ts_ms` is Pi wall time in milliseconds. Use `controller_start` and `agent_ready`
  to separate startup from response timing. Final transcripts can arrive out of order.
- `model_voice_onset.model_speech_gap_ms` measures the gap between the last
  observed user word and the next assistant speech on GPT Live’s timeline.
  It can be negative for overlap or absent when timing is unavailable.
- `speaker_voice_onset` marks the first voiced frame after a pause at the
  Pi’s SSH pipe. `bridge_ms` covers the local frame handoff. Neither event
  measures acoustic playback at the robot. Look for `speaker_frame_gap`
  and `speaker_write_stall` when investigating stutter. The event
  `speaker_underrun` means Pepper’s PulseAudio stream ran out of samples.
  Compare it with `mic_gap` and `since_voice_ms` to distinguish a shared
  network stall from an idle period. `speaker_drain_estimate` is an estimate,
  not a hardware acknowledgement.
- `mic_echo` reports the latest estimated speaker delay, matches and realignments
  since the last reference reset. The five-second levels `raw_rms` and
  `filtered_rms` include visitor speech and room noise across all four channels
  before gain. `residual_blocks` counts 20 ms blocks attenuated after mixing.
  `echo_reference_gap` marks an exhausted reference buffer. `echo_failed`
  records WebRTC filter errors.
- `mic_gap` marks intervals over 150 ms between incoming Pepper microphone blocks.
  Compare `mic_capture` processing times with `mic_queue` depth, publish wait
  and cumulative dropped blocks. The SDK queue estimate can include a frame
  in flight. `tool_start` and `tool_end` share a call ID. `gesture_result`
  reports the separate physical movement outcome.

## Run on the Pi

From the repository root, copy `.env_example` to `.env` on first setup. Set
`OPENAI_API_KEY` to a key with access to the voice and backend models.
For standalone operation, set `USER_MIC_DEVICE` to the USB input device name (default `DJI`).
Set `PEPPER_SSH_HOST` and `PEPPER_QI_URL` to the same Pepper, and configure
`PEPPER_SSH_USER` and `PEPPER_SSH_PASSWORD` for speaker playback. The
`bridge` service needs the Pi’s local NAOqi SDK and library paths mounted
as shown in [the Compose file](docker/docker-compose.yml).

```bash
./start-conversation.sh
```

In menu mode the launcher selects the same tablet app. Either front bumper or
Ctrl+C returns to CTU home.

In standalone mode the launcher waits for a Pi capture input, starts the services, reopens the
microphone, and prints capture levels and worker and playback events. Press
Ctrl+C to stop the conversation. Run the same script for the next visitor.

After the first audio frame appears, say “Hello Pepper, can you wave to me?” into the Pi microphone. Listen for
the reply from Pepper and watch for the wave. Look for `gesture_result` with
`outcome=completed` when the bridge finishes the movement. Spoken conversation can continue if the bridge is offline.

Stop the stack with `docker compose --env-file .env -f docker/docker-compose.yml down`.

## Compare Pepper and DJI microphones on the Pi

Leave the LLM session stopped so the USB mic is free. Run `uv run python tools/mic_compare.py` from the repository root. The script uses `OPENAI_API_KEY` from the environment or `.env`. Pepper capture uses the Pi’s existing `~/.ssh/pepper` key and known host. DJI capture uses ALSA device `plughw:MINI,0`.

Both microphones are selected initially. Type `p` for Pepper, `d` for DJI or `b` for both, then press Enter. Enter a distance such as `1.5` to label subsequent takes in metres. Press Enter at an empty prompt and wait for **SPEAK**. Say the same short phrase at each distance. Type `q` to exit.

For individual Pepper microphones, type `a` and press Enter, then press Enter again to record. This captures all four channels together with remixing disabled and sends four separate transcription requests. To transcribe just one, select `p1` (rear-left), `p2` (rear-right), `p3` (front-left) or `p4` (front-right). These are Pepper’s PulseAudio labels. The original `p` and `b` modes still use Pepper’s mono mix. The loudest 100 ms reading helps spot short bursts that the seven-second average can hide.

Each seven-second take goes to OpenAI for transcription once per selected mic. Audio and transcripts are not saved to disk by the script. Compare words, names and numbers first. The level includes background noise and each device has its own gain. This test bypasses LiveKit and echo cancellation and leaves the receptionist configuration unchanged.

## Services

| Service | Role |
|---|---|
| `agent` | [GPT Live voice worker and gesture tool](voice-agent/src/agent_gpt_live.py) |
| `livekit`, `orchestrator`, `dispatcher` | Host the room, issue participant tokens, and dispatch the worker |
| `user-client` | Capture the selected microphone and use the agent audio track for echo cancellation |
| `audio-bridge` | Forward agent audio to Pepper over SSH and play it with paplay |
| `bridge` | Run Pepper animations through NAOqi |
| `tablet-server` | Serve Pepper’s tablet UI |

The worker defaults to `gpt-live-1.1` and the `marin` voice. Mode C uses `gpt-5.6-sol`
with reasoning disabled for delegated tools. Mode C independently uses
`gpt-6.2-sol` for spontaneous gestures. Modes F, G and H use `gpt-6.2-sol`
with low reasoning effort for gestures. H has no question backend or voice tools. Backend overrides apply only to Mode C. The corresponding settings are `GPT_LIVE_MODEL`,
`GPT_LIVE_VOICE`, and `GPT_LIVE_BACKEND_MODEL`. It starts in Czech and
follows the visitor’s language. [OpenAI model](https://developers.openai.com/api/docs/models/gpt-live-1.1) · [LiveKit integration](https://docs.livekit.io/agents/models/realtime/gpt-live/)

For gesture delegation, completion feedback, and examples to try on Pepper, see the
[GPT-Live gesture notes](docs/gpt-live-gestures.md).

## Animation catalog

The inline-gesture layer reads
[tools/animation_metadata/data/animation_catalog.json](tools/animation_metadata/data/animation_catalog.json).
[robot/scripts/build_agent_catalog.py](robot/scripts/build_agent_catalog.py)
regenerates it from the per-animation annotation files in
[tools/animation_metadata/data/metadata/](tools/animation_metadata/data/metadata/).

To reproduce the paper dataset from an animation inventory, see the
[recording and visual annotation pipeline](tools/animation_metadata/README.md).
