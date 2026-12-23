# Modes F and G · do gesture descriptions help?

Tap **LLM → Mode F** or **Mode G** and wait for the blue circle to pulse. Try a greeting, a longer question and then “What movements did you just make?” Open **Live details** to compare words, tools and outcomes. **End** returns to the picker. Leave room for Pepper's arms.

**The only intentional difference between F and G is the text beside each gesture ID.** Both backend prompts use this distinction. The voice prompt stays the same.

| Where | F | G |
|---|---|---|
| Automatic selection | 229 IDs, each with the saved short caption and full `movement_description` | The same 229 IDs alone |
| Explicit tasks | All 346 silent IDs with the same annotations | The same 346 IDs alone |
| GPT-Live voice | No gesture list | No gesture list |

The [prompts and tool schema](../voice-agent/src/mode_f.py) share one implementation. The [offline comparison](../voice-agent/tests/test_mode_f.py) checks every row against the original [annotations](../tools/animation_metadata/data/metadata/). Removing just the two annotation fields and their separator from F produces G in the same order. Neither prompt includes a separate duration column. The worker uses the same measured durations and eligibility rules for playback in both modes. The names themselves can carry meaning, so G still has clues such as `Explain` or `Happy`.

## How the conversation works

In [the Mode E trials](silent-gestures.md), a gesture tool result sometimes prompted a second spoken answer about the movement. In F and G, spontaneous gesture results stay outside the voice conversation.

- **GPT-Live 1.1** answers directly, follows the visitor's language and yields the turn. It can delegate explicit tasks.
- **Automatic expression** starts when the first reply words arrive, with audio onset as a fallback. A separate GPT-6.2 Sol request with low reasoning effort sees the latest visitor words, the opening of Pepper's reply and up to three recently completed IDs. It can skip, select one clip, or select two in speaking order using `play_gesture`. The model chooses from meaning and tone without a phrase-to-clip table.
- **Explicit tasks** go to GPT-6.2 Sol with the same reasoning effort. The four tools are `play_gesture`, `gesture_history`, `look_at_scene` and `lookup_person`. These results can inform a spoken reply. The 117 request-only clips play alone.
- **Playback** checks both IDs, prevents overlap and records actual bridge outcomes. A second clip requires a confirmed first clip, continued speech and an unchanged turn. See the [catalogue filters](../voice-agent/src/mode_e_catalog.py) and [worker](../voice-agent/src/agent_gpt_live.py).

Speech never waits for automatic selection. Only a choice that arrives during the same spoken reply can start a gesture. A short reply can finish without movement. The selection deadline is three seconds with no retry. A new visitor turn, foreground delegation, speech ending or closing the session cancels pending selection. “Stay still” or “Zůstaň v klidu” pauses new movements across turns. “You can move again” or “Můžeš se zase hýbat” resumes them. A clip already sent to Pepper can finish.

## Simulation on 23 December 2026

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

The [fixed replay](../tools/simulate_mode_f.py) bypasses voice generation and sends each selector the exact same visitor text and opening words with empty movement history. These are choices only. Playback is disabled.

| Visitor | Reply opening | F | G |
|---|---|---|---|
| Hello. | Hi there! | Hey_8 | Hey_1 |
| I passed my final exam! | That's wonderful news! | Happy_4 | Great_1 |
| Kdo jsi a co tady děláš? | Jsem Pepper a tady v laboratoři | Me_4 → Explain_7 | Me_1 → Explain_1 |
| Should I take the train or the bus? | The train is faster, but | But_1 | But_1 → Choice_1 |
| What did you just do with your hands? | Let me check. | No gesture | No gesture |

Across the five paired inputs, the automatic request used 21,865–21,883 input tokens in F and 1,443–1,461 in G. The full annotations added 20,422 input tokens per request. Median selection time was 1.190 s in F and 0.946 s in G. Latency includes network and model variability.

These small samples show that annotations changed the choices. To evaluate naturalness, use the same prompts across both modes, alternate which mode runs first and have raters score gesture fit and timing without seeing the mode label. Record missing or late gestures separately. Simulated playback cannot measure physical motion, audio delay at the robot or visitor preference.

## Reproduce the comparison

The first command runs ten fresh sessions with synthetic visitor speech, alternating which condition goes first. The harness replaces the robot bridge, camera and directory with timed playback, a red image and an empty directory. The second runs only the five paired text cases. Both use paid OpenAI calls. Neither opens an audio device or connects to Pepper.

```bash
uv run --with-requirements voice-agent/requirements-gpt-live.txt python tools/simulate_mode_f.py
PYTHONPATH=tools uv run --with-requirements voice-agent/requirements-gpt-live.txt python -c "import asyncio, simulate_mode_f as s; asyncio.run(s.fixed_replay())"
```

Each `sim_summary` lists spoken text, calls and gesture starts. In a private [tablet session log](../README.md#inspect-a-conversation), `motion_request` marks selection and `motion_selection` records latency and token usage when available. A `tool_start` with `source=isolated` shows the chosen IDs. `tool_end` indicates acceptance or rejection. Only `gesture_result` records playback. `motion_skip` and `motion_failed` explain missing gestures.
