# Mode D · GPT-Live and one backend

> Archived on 23 December 2026. The original picker and worker are in the [research archive](../archive/llm-modes/README.md). See the [current F/G comparison](mode-f.md).

Mode D gives GPT-Live the conversation and GPT-6.2 Sol the four tools. **The backend chooses the gestures.** It receives physical descriptions and durations for 19 silent clips. No code maps words or topics to clip IDs. The only transcript rules control stillness and resume.

[Voice and backend prompts, speech cue and clip list](../voice-agent/src/mode_d_prompts.py) · [Worker and tool implementations](../voice-agent/src/agent_gpt_live.py) · [Mode C baseline](mode-c.md)

## What happens during a reply

1. A visitor starts speaking. If Live delegates a specific task, that task takes priority.
2. Otherwise, when Live starts speaking, the worker calls `duplex_session.delegate()` once with a short instruction to animate the current reply. Speech continues. The worker skips this handoff if movement is disabled or busy.
3. The same Responses backend can stay still or call `play_gesture(gesture, follow_up="")`. It chooses both IDs in one call. The second clip follows the first as soon as the bridge confirms completion, provided the same speech is still in progress.
4. The worker records each outcome. A history question retrieves those records. Explicit requests wait for playback evidence, while spontaneous movements return immediately and produce no separate spoken confirmation request.

The worker uses `gpt-live-1.1` and `marin` by default. Mode D fixes the backend at `gpt-6.2-sol` with reasoning effort `low`. A direct API check rejected `minimal` and confirmed `low` as the lowest supported value. Parallel tool calls are disabled. The same tablet and audio path as C is available in the source tree. No robot deployment was part of this experiment.

| Backend tool | Purpose |
|---|---|
| `play_gesture` | Select one or two silent clips for speech or fulfill an explicit request. Both IDs must be in D’s catalog. |
| `gesture_history` | Return attempt and completion counts plus the last five outcomes, optionally filtered by clip ID. |
| `look_at_scene` | Capture one fresh JPEG and queue it for the **same backend**. The tool returns a text receipt and LiveKit resumes the response. |
| `lookup_person` | Search for a named staff member’s phone, email or office. Clarify unclear matches. |

D never starts C’s independent body controller or its separate image interpretation request. The [LiveKit plugin](https://docs.livekit.io/agents/models/realtime/gpt-live/) exposes audio at the high level. D uses the [Responses image input protocol](https://developers.openai.com/api/docs/guides/live-delegation/#add-images-and-visual-context) through `send_event` before the tool returns. The application trace records image size only. Keep SDK wire debugging off when handling real images.

**Timing limits.** A pair runs sequentially. There is no word-level alignment. A short reply can finish before the backend responds. A change of turn, speech ending, loss of confirmation, stillness or session closure suppresses the follow-up. A clip already underway may finish. “Zůstaň v klidu” and “Můžeš se zase hýbat” rely on transcription and cannot serve as an emergency stop.

## Robot-free trials · 23 December 2026

The [simulation](../tools/simulate_mode_d.py) streamed the same cached Czech visitor audio into real GPT-Live sessions. The speaker consumed audio silently. The fake bridge waited for each catalog duration and returned success. The camera supplied a uniform red image and the directory returned no matches. No robot, microphone, physical speaker or LiveKit room was connected.

| Strategy | Greeting and introduction | Three-sentence explanation |
|---|---|---|
| C, separate controller | `Hey_10` at +80 ms | `Explain_1` at +858 ms |
| D, prompt Live to delegate as it finishes | No handoff | No handoff |
| D, prompt Live to delegate as it starts | `Hey_10` then `Me_2` | Both clips played during a brief acknowledgment before the explanation |
| **D, trigger on speech onset** | `Hey_10` at +1,102 ms then `Me_2` at +2,913 ms | `BodyTalk_4` at +1,007 ms then `Explain_6` at +2,557 ms |

Times are relative to the first LiveKit speaking event for that visitor prompt. Each row describes one run. Earlier onset trials chose a single wave for the introduction. The prompt-only approach could start faster but sometimes animated an acknowledgment. Its first trial also timed out waiting for LiveKit to leave the thinking state after a completed answer. The harness now checks the assistant transcript and a quiet interval.

In the last onset trial, all four clips started during speech and completed. A history call returned all four without replay. A separate explicit wave completed before the tool reported success. In an extended trial, Pepper correctly described the red image, asked for clarification on the empty directory result, stayed still on request and waved after resume. One earlier reply discussed an unsolicited gesture. The worker now keeps automatic completion receipts in history and only waits for explicit requests. The small sample demonstrates the flow. It cannot establish physical synchronization, perceived naturalness or a reliable success rate.

## Reproduce

From the repository root, run the offline tests without API or hardware calls.

```bash
PYTHONPATH=voice-agent/src:services/src uv run --with-requirements voice-agent/requirements-gpt-live.txt python -m unittest discover -s voice-agent/tests
PYTHONPATH=services/src uv run python -m unittest discover -s services/tests
```

The following simulation uses **paid OpenAI calls** for synthetic visitor speech, Live and the backend. Set `OPENAI_API_KEY` in the environment or project `.env`. Synthetic PCM is cached under ignored `tools/data/mode_d/`. The default trial asks for an introduction, an explanation and motion history.

```bash
uv run --with-requirements voice-agent/requirements-gpt-live.txt python tools/simulate_mode_d.py
```

For the C baseline with the same audio, run the following command.

```bash
PYTHONPATH=tools uv run --with-requirements voice-agent/requirements-gpt-live.txt python -c "import asyncio, simulate_mode_d as s; asyncio.run(s.simulate(mode='C'))"
```

Inspect `sim_summary` for tool calls, clip starts relative to speech, completion counts and timeouts. Compare `delegation.source` (`manual` for the worker’s onset cue, `model` for Live), `tool_start`, `sim_play`, `gesture_result` and the spoken transcript. For custom trials, pass a tuple of visitor utterances as `prompts` to `simulate`.
