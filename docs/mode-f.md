# Modes F, G and H · streaming gestures

Tap **LLM** and choose **Mode F**, **Mode G** or **Mode H** and wait for the blue circle to pulse. Try a greeting and a longer question. In F and G you can also ask “What movements did you just make?” Open **Live details** to compare words, tools and outcomes. **End** returns to the picker. Leave room for Pepper's arms.

## Mode H

Choose **H** for simple conversation while studying gestures. The
[voice prompt](../voice-agent/src/mode_f.py) gives Pepper her name, the lab
location at Karlovo náměstí in Prague, Matěj Hoffmann's name and a short
description of [the lab's research](https://cyber.felk.cvut.cz/en/research/groups-teams/humanoids/).
GPT-Live answers directly. The only other model is the same GPT-6.2 Sol
gesture selector as F, with all 229 annotated conversational clips. H has
no camera, directory, movement-history or movement-command tools.

In F and G a foreground handoff suppresses gestures for that reply. H uses
[client delegation](https://developers.openai.com/api/docs/guides/live-delegation/)
with no question handler that calls a model. If Live emits a handoff, the
worker sends a fixed private reminder to answer directly and logs `direct_answer`.
That event leaves the gesture selector running. A visitor can still interrupt
or ask Pepper to stay still.

On 23 December 2026 two robot-free GPT-Live sessions covered six synthetic
questions in English and Czech. No question was delegated. The English
introduction and location answer triggered `Hey_8` and `This_10`. The lab
explanation triggered `BodyTalk_6` and `Explain_4`. Live declined a camera
check, and Pepper stayed still when asked in Czech. The simulated bridge
confirmed eight movements across the six turns. See
[`simulate_mode_h.py`](../tools/simulate_mode_h.py) to repeat the paid trials.

## Streaming gestures in F and G

The gesture model in **F** receives the ID, short caption and full saved
`movement_description` for every conversational clip. **G** receives the same
IDs in the same order, without annotations. Both use the same 229 silent clips
and the same GPT-6.2 Sol settings. The 117 clips reserved for explicit requests
remain in the [catalogue](../voice-agent/src/mode_e_catalog.py) and are disabled
in these modes. Mode C keeps its original controller.

- GPT-Live speaks normally. It can delegate movement history, camera checks
  and staff lookup. It has no movement tool or gesture list.
- The [worker](../voice-agent/src/agent_gpt_live.py) collects the live output
  transcript. Selection starts once speech and the first words are both present.
  Each [decision](../voice-agent/src/mode_f.py) sees the visitor's words, earlier
  speech, fresh speech, the three latest completed gestures and the time since
  the last one ended. The earlier and fresh text windows each retain up to 1,000
  characters.
- The model chooses `play_gesture(gesture)` or `wait_for_speech(seconds)`.
  A wait collects more words for the chosen interval, with a 0.5 second minimum
  to avoid polling on single fragments. New words are required for another
  decision. Speech proceeds independently. There is no gesture quota per reply.
- Each decision uses a separate [streamed Responses request](https://developers.openai.com/api/docs/guides/function-calling/#streaming).
  A complete, validated function call can start motion immediately. Partial
  arguments cannot trigger playback. A decision times out after three seconds.
  During playback the worker collects words and waits for the bridge to finish
  before choosing again. It never queues a list of future gestures.
- A new visitor turn, foreground delegation, speech ending or session closure
  cancels outstanding decisions. A clip already sent to Pepper can finish.
  “Stay still” or “Zůstaň v klidu” pauses movement across turns. “You can move
  again” or “Můžeš se zase hýbat” resumes it.

## Streaming simulation on 23 December 2026

A real selector in each mode received the same 33.6-second English answer
about giving a first science talk. The [replay](../tools/simulate_mode_f.py)
supplied words at speech speed and simulated each movement for its catalogue
duration. Neither run had overlap, invalid IDs or starts outside speech.

| Mode | Decisions | Model-chosen waits | Gesture starts after speech onset | Reported input tokens across decisions |
|---|---:|---:|---|---:|
| F | 13 | 8 | 2.52 s BodyTalk_11, 8.05 s Explain_8, 20.29 s CalmDown_6, 28.56 s Yes_3, 33.29 s Listening_7 | 286,451 |
| G | 13 | 10 | 2.80 s CountOne_1, 8.12 s Choice_1, 25.18 s CalmDown_1 | 20,901 |

Both runs reported zero cached tokens. Repeated decisions increase input
usage, especially in F. A separate interruption at 12.5 seconds in G stopped
a pending wait with no further starts. In GPT-Live audio simulations, F used
two gestures in a Czech explanation, then checked history without another
movement. G used one gesture in a shorter English explanation.

These are individual trials. No robot moved. Naturalness and physical timing
still need evaluation with people. A gesture can finish after speech ends,
as happened with the last F clip.

## Earlier comparison with the two-clip limit

The results below describe the previous implementation at revision `92b23a8`.
That version allowed movement requests and saw only the opening of a reply.

The [24-turn timeline](mode-f-g-trials.csv) includes spoken replies, selected tools, start times and playback outcomes. All ten synthetic voice sessions completed. All 19 simulated clips started during speech and finished successfully, nine in F and ten in G. Each mode handled an explicit wave, recognized the simulated red camera frame and asked for clarification when the test directory had no match. Explicit tasks can still elicit an acknowledgment and a spoken result.

In the CSV, `voice_ms_from_input` starts when the visitor recording is queued. Tool and playback offsets start at the first LiveKit speaking event for that reply. `selection_ms` measures the independent model call including any wait for transcript text. A cancelled automatic selection alongside a delegated call means the foreground task took priority. A vertical bar separates multiple entries in one cell.

### Same recorded greeting, fresh Live sessions

Three trials per condition used the same synthetic “Hello.” with six seconds of quiet observation. Every session produced one spoken greeting and one completed simulated gesture. There was no movement commentary. The start times below are relative to the first LiveKit speaking event.

| Condition | Selection in all three trials | Catalogue duration | Median start | Range |
|---|---|---:|---:|---:|
| F | [Hey_8](../tools/animation_metadata/data/metadata/Hey_8.json), subtle head tilt and nod | 2.14 s | +2.195 s | +0.927 to +2.397 s |
| G | [Hey_1](../tools/animation_metadata/data/metadata/Hey_1.json), high right-hand wave | 4.50 s | +1.777 s | +0.828 to +2.051 s |

Both modes also completed two gestures during the same Czech explanation. F started `Explain_11` at +1.062 s and `Give_6` at +5.003 s. G started `Explain_4` at +1.192 s and `Give_2` at +3.823 s. Both checked history when asked and stayed still on request. The speech model chose its own wording in each run.

### Identical visitor and reply text

The earlier fixed replay sent each selector identical visitor text and opening words with empty movement history. Playback was disabled.

| Visitor | Reply opening | F | G |
|---|---|---|---|
| Hello. | Hi there! | Hey_8 | Hey_1 |
| I passed my final exam! | That's wonderful news! | Happy_4 | Great_1 |
| Kdo jsi a co tady děláš? | Jsem Pepper a tady v laboratoři | Me_4 → Explain_7 | Me_1 → Explain_1 |
| Should I take the train or the bus? | The train is faster, but | But_1 | But_1 → Choice_1 |
| What did you just do with your hands? | Let me check. | No gesture | No gesture |

Across the five paired inputs, the automatic request used 21,865–21,883 input tokens in F and 1,443–1,461 in G. The full annotations added 20,422 input tokens per request. Median selection time was 1.190 s in F and 0.946 s in G. Latency includes network and model variability.

These small samples show that annotations changed the choices. To evaluate naturalness, use the same prompts across both modes, alternate which mode runs first and have raters score gesture fit and timing without seeing the mode label. Record missing or late gestures separately. Simulated playback cannot measure physical motion, audio delay at the robot or visitor preference.

## Run the streaming comparison

The first command runs ten fresh sessions with synthetic visitor speech, alternating which condition goes first. The harness replaces the robot bridge, camera and directory with timed playback, a red image and an empty directory. The second replays the same 33.6-second reply in both modes. To test interruption, replace `s.fixed_replay()` with `s.replay('G', interrupt_at=12.5)`. Both use paid OpenAI calls. Neither opens an audio device or connects to Pepper.

```bash
uv run --with-requirements voice-agent/requirements-gpt-live.txt python tools/simulate_mode_f.py
PYTHONPATH=tools uv run --with-requirements voice-agent/requirements-gpt-live.txt python -c "import asyncio, simulate_mode_f as s; asyncio.run(s.fixed_replay())"
```

In the [tablet session log](../README.md#inspect-a-conversation) look for
`gesture_policy` version `streaming-v2`. Each `motion_request` starts a decision.
`motion_wait` records a deliberate pause. `motion_selection` records final latency
and token usage. A `tool_start` with `source=isolated` shows the chosen ID.
`tool_end` indicates acceptance or rejection. Only `gesture_result` records
playback. `motion_cancelled` shows whether a wait, playback check or selection
ended with the turn. `motion_skip` and `motion_failed` explain other outcomes.
