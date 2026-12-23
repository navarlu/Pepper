# Pepper GPT Live receptionist

Use the Pi’s USB microphone in Modes A and B or Pepper’s internal microphones in Modes C, D and E. GPT Live 1.1 hears
the visitor through LiveKit and streams its reply to Pepper’s speakers. Pepper speaks as a robot in Matěj Hoffmann’s Humanoids Lab. During conversation
she delegates body movement to a Responses backend, which can also look up a
FEL staff member’s work phone, email or office through the university directory.

## Use Pepper’s CTU menu

Tap **LLM** on either CTU home page, then choose **A**, **B**, **C**, **D** or **E**.
Modes A through C offer the backend the same 16 silent movements. Mode A lists clip names.
Modes B and C add each clip’s generated caption. Mode C also uses an
[independent body controller](docs/gpt-live-gestures.md#how-pepper-uses-this)
with six additional silent clips. Say “Zůstaň v klidu” to pause new gestures
and “Můžeš se zase hýbat” to resume. Mode C also offers
[on-demand camera vision](docs/gpt-live-gestures.md#mode-c-camera).
[Mode D](docs/mode-d.md) uses one backend for both gestures and visual checks.
It can select two successive movements in one call. It supports the same
stillness commands as C. [Mode E](docs/mode-e.md) expands D’s 19 gestures to
346 silent clips with their recorded descriptions. The backend can use 229
during ordinary speech and the others for explicit requests.
Standalone sessions use Mode A. The worker receives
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

### Pepper microphones in Modes C, D and E

Select **Mode C**, **Mode D** or **Mode E** and wait for the blue circle to pulse before speaking.
The Pi captures Pepper’s four synchronized 16 kHz μ-law channels over SSH, estimates
background noise separately on each, and crossfades toward the channel with
the strongest speech-band contrast. It starts on front-right, applies spectral
noise reduction and bounded gain, and publishes one 16 kHz LiveKit track.
The agent’s audio track supplies the echo cancellation reference. None of these modes
opens the USB microphone. A stalled stream triggers reconnection.

The controller adds `docker/docker-compose.pepper-mic.yml` only for C, D and E.
It needs the Pi user’s existing `~/.ssh/pepper` key and a verified entry for
`PEPPER_SSH_HOST` in `~/.ssh/known_hosts`. Both files are mounted read-only.
Check `docker compose --env-file .env -f docker/docker-compose.yml logs -f user-client`
for the selected channel, gain, frame count and echo cancellation status.
The picker reports Pepper ready only after the current session publishes audio.

Each mode limits the LiveKit source queue to 120 ms and buffers up to twelve
20 ms blocks before it. If the Pi falls behind, the oldest pending blocks
are dropped to keep speech current. The speaker bridge opens SSH during
startup. In all three modes it sends continuous 40 ms μ-law frames, including pauses
and quiet endings. It primes each new SSH connection with 120 ms of silence
and requests a 90 ms PulseAudio buffer. The extra lead absorbs Wi-Fi jitter
at the cost of some playback delay. It does not accumulate per reply.

### Inspect a conversation

In any mode, tap **Live details** under **End** to see the latest
completed transcripts, speaking state, recent tools, mic level, queue and
model response gap. Modes C, D and E also show the selected Pepper mic and speaker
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
  and `speaker_write_stall` when investigating stutter. In Modes C, D and E,
  `speaker_underrun` means Pepper’s PulseAudio stream ran out of samples.
  Compare it with `mic_gap` and `since_voice_ms` to distinguish a shared
  network stall from an idle period. `speaker_drain_estimate` is an estimate,
  not a hardware acknowledgement.
- `mic_gap` marks intervals over 150 ms between incoming Pepper microphone blocks.
  Compare `mic_capture` processing times with `mic_queue` depth, publish wait
  and cumulative dropped blocks. The SDK queue estimate can include a frame
  in flight. `tool_start` and `tool_end` share a call ID. `gesture_result`
  reports the separate physical movement outcome.

## Run on the Pi

From the repository root, copy `.env_example` to `.env` on first setup. Set
`OPENAI_API_KEY` to a key with access to the voice and backend models.
Set `USER_MIC_DEVICE` to the USB input device name (default `DJI`).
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
the reply from Pepper and watch for the wave. The agent log should show
`gesture=Hey_1 outcome=completed` when the bridge finishes
the movement. Spoken conversation can continue if the bridge is offline.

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
| `user-client` | Capture the Pi microphone and use the agent audio track for echo cancellation |
| `audio-bridge` | Forward agent audio to Pepper over SSH and play it with paplay |
| `bridge` | Run Pepper animations through NAOqi |
| `tablet-server` | Serve Pepper’s tablet UI |

The worker defaults to `gpt-live-1.1` and the `marin` voice. Modes A–C use `gpt-5.6-sol`
with reasoning disabled for delegated tools. Mode C independently uses
`gpt-6.2-sol` for spontaneous gestures. Modes D and E fix their backend at `gpt-6.2-sol`
with low reasoning effort. Backend overrides apply only to Modes A–C. The corresponding settings are `GPT_LIVE_MODEL`,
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
