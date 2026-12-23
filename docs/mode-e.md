# Mode E · expanded gesture vocabulary

> Archived on 23 December 2026. The original picker and worker are in the [research archive](../archive/llm-modes/README.md). See the [current F/G comparison](mode-f.md).

Select **LLM → Mode E**. D remains available for comparison. Both modes use the same GPT-Live voice prompt, GPT-6.2 Sol backend with low reasoning effort, four tools, and [speech-onset handoff](mode-d.md). Only the delegated backend receives the movement descriptions.

## Which gestures are available?

The [catalog](../tools/animation_metadata/data/animation_catalog.json) has 390 unique entries. [Mode E](../voice-agent/src/mode_e_catalog.py) reads each silent clip’s ID, duration and short caption, then adds the full `movement_description` from its [individual annotation](../tools/animation_metadata/data/metadata/). For example, [Hey_6](../tools/animation_metadata/data/metadata/Hey_6.json) describes the wave from start to finish.

| Group | Clips | Playback |
|---|---:|---|
| Conversational | 229 | A single gesture or either part of a pair. Includes all 19 D gestures. |
| Request only | 117 | A single gesture when explicitly requested, such as a bow. |
| With sound | 44 | Excluded to avoid overlapping the voice. |

A conversational clip must be silent, marked conversational, compatible with speech (`during_speech` or `either`), start and end in neutral and last at most five seconds. The five-second cutoff keeps longer animations from occupying the body during short answers. The backend picks the IDs. The worker checks both IDs and rejects request-only clips on automatic handoffs or in pairs. Interruption suppresses a pending second clip. A clip already underway may finish. Leave room for Pepper’s arm movements.

## Context and timing

On 23 December 2026, [OpenAI’s input token counter](https://developers.openai.com/api/docs/guides/token-counting) measured the following with GPT-6.2 Sol, the four tool schemas and the speech-onset cue. [The model specification](https://developers.openai.com/api/docs/models/gpt-6.2-sol) lists 1,050,000 total context tokens and a 922,000-token input limit.

| Backend input | Tokens |
|---|---:|
| D, 19 short captions | 1,163 |
| E, 346 short captions plus detailed descriptions and grouping rules | 35,314 |
| Comparison, all 390 short captions plus detailed descriptions | 40,382 |
| Comparison, all 390 complete annotation files as compact JSON | 144,869 |

E uses about 3.8% of the input limit before conversation history, image inputs and tool results. The expanded prompt increases input costs and can add latency. No separate retrieval step is needed.

In a robot-free trial using the real voice and backend models, a Czech greeting triggered `Hey_6` at +1.09 s. An explanation triggered `Explain_10` at +1.10 s and `Give_3` at +2.71 s. All three started during speech and completed on the simulated bridge. Times are relative to the first speaking event, not measurements of physical motion. These two examples verify that the handoff accepts the menu and can use new IDs. They do not measure conversational quality.

To rerun these two prompts with synthetic speech and no robot, use the following from the repository root. This uses paid OpenAI calls.

```bash
PYTHONPATH=tools uv run --with-requirements voice-agent/requirements-gpt-live.txt python -c "import asyncio, simulate_mode_d as s; asyncio.run(s.simulate(mode='E', prompts=s.VISITOR[:2]))"
```
