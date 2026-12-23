# Why Pepper explained the wave

**Keep gesture selection for spontaneous speech outside GPT-Live’s conversation.** The simulation used the same GPT-6.2 Sol backend model for expression and explicit tasks. Only explicit tasks used Live’s delegation channel. This experiment leaves the deployed Mode E worker unchanged.

[Timestamped simulation events](silent-gesture-timeline.csv) · [Experiment](../tools/simulate_silent_gestures.py) · [Audio harness](../tools/simulate_mode_d.py)

## What happened

On 23 December 2026 the real visitor said “Hello”. Mode E manually delegated a greeting gesture. The robot bridge confirmed completion of `Hey_6`, but Pepper subsequently explained the gesture and said it lacked confirmation. The production trace records tool output and playback separately. It does not record the backend's final message, so the exact intermediate text from that visit is unknown.

I added a simulation-only log of backend output messages. In the first replay, relative to Pepper starting to speak, the sequence was as follows.

| Time | Observed event |
|---:|---|
| +486 ms | The worker’s manual delegation appeared in the Live session. |
| +1,006 ms | The backend called `play_gesture("Hey_6")`. |
| +1,010 ms | The tool returned immediately and asked for silence. Simulated playback started. |
| +2,800 ms | Playback completed. Only local history received the outcome. |
| +3,716 ms | The backend returned “Greeting gesture requested once; playback not confirmed.” |
| +4,500 ms | Live started a second spoken segment, “Mávám na pozdrav.” |

The backend was continuing from the initial tool receipt. The later completion in local history could not change that receipt. Returning a confirmed result instead would still give Live a conversational result to act on.

## What the sources establish

- [OpenAI’s delegation guide](https://developers.openai.com/api/docs/guides/live-delegation/#handle-responses-delegation) requires pending tool results to be returned before the backend continues. Leaving a call unanswered would block subsequent work.
- [LiveKit Agents 1.8.13](https://github.com/livekit/agents/blob/livekit-agents@1.8.13/livekit-agents/livekit/agents/llm/_realtime/gpt_live.py#L1546-L1555), the installed version, continues a GPT-Live tool call even if the tool requests no reply. A continuation does not guarantee audible speech, but this path cannot guarantee silence.
- [LiveKit issue #7996](https://github.com/livekit/agents/issues/7996) describes unwanted autonomous speech in **client delegation**. [Boops PR #27](https://github.com/szokeptr/boops/pull/27) delays acknowledgments by 800 ms and immediately provides silent context. [OpenAI’s acknowledgment guidance](https://developers.openai.com/api/docs/guides/live-delegation/#suppress-automatic-acknowledgments-while-tools-run) explains why that can cancel a pending acknowledgment. Pepper’s second reply came after a Responses tool result, a different event.
- [OpenAI’s transcript-fragment guide](https://developers.openai.com/api/docs/guides/live-delegation/#react-to-transcript-fragments) supports starting application work from user and assistant transcripts in either delegation mode. The experiment applies that pattern to gestures. The [prompting guide](https://developers.openai.com/api/docs/guides/live-prompting/#give-a-caller-time-to-respond) informed the prompt-only comparison.

## Controlled comparison

The table covers nine fresh GPT-Live 1.1 sessions using the same synthetic “Hello.” recording, voice, catalog and GPT-6.2 Sol model with low reasoning effort. The harness waited for at least six quiet seconds after the last event and completion of simulated playback. A second segment means LiveKit entered the speaking state again without a new visitor turn. It can be a repeated greeting or an offer of help. The next column counts explicit movement commentary separately.

| Method | Second spoken segment | Mentioned movement | Completed wave | Median wave start after speech onset |
|---|---:|---:|---:|---:|
| Current E | 3/3 | 2/3 | 3/3 | 1,010 ms |
| E plus stronger instructions to yield the turn | 3/3 | 2/3 | 3/3 | 939 ms |
| Separate gesture request, original Live prompt | 0/3 | 0/3 | 3/3 | 1,917 ms |

These are small samples. All three isolated waves started during speech but finished after it. In the slowest case only 204 ms of speech remained when the wave started. Speech did not wait for gesture selection. The results support separating the calls and measuring timing again before deploying.

## How the isolated request works

The harness consumes the normal speech-onset trigger. After 150 ms it sends the latest visitor transcript and the opening of Pepper’s reply to a standalone Responses request with the 229 conversational descriptions. Only `play_gesture` is available. The result can select one clip, a pair, or no movement. The worker checks turn validity and uses E's existing playback lock and history. No gesture result or extra instruction goes back to Live. A foreground delegation, speech ending or closing the session cancels pending selection. The camera, contact directory, explicit motion and history tools remain available through the normal Live session.

## Multi-turn checks

Tool times below measure when the Python tool started relative to the first LiveKit speaking event for each answer. A positive offset means Live had already started speaking.

| Visitor request | Tool and timing | Outcome |
|---|---|---|
| English greeting | Isolated `play_gesture` +1,328 ms | One greeting with a wave. |
| How robots learn from people | Isolated `play_gesture` +1,039 ms | One explanation with `Explain_10`. |
| Please wave to me | Delegated `play_gesture` +443 ms | One wave, then confirmation after the bridge receipt. |
| What movement did you just do? | No tool | Correctly recalled the explicit wave from the previous exchange. |
| Camera color | Delegated `look_at_scene` +710 ms | Correctly reported a synthetic red image. |
| Professor Novak’s email | Delegated `lookup_person` +328 ms | Asked for spelling after the empty directory result. |
| Czech introduction | Isolated `play_gesture` +1,383 ms | `Hey_6` then `Me_2` during speech. |
| Czech question about previous movements | Delegated `gesture_history` +398 ms | Reported both completed movements in order without replaying them. |

The English and Czech sequences ran in separate sessions. The simulated bridge used catalog durations, the speaker consumed audio silently, and the camera and directory were stubbed. Results establish model behavior on synthetic audio, not physical synchronization.

## Reproduce

The following command makes paid OpenAI calls for nine greeting sessions and the two multi-turn sessions. It requires `OPENAI_API_KEY` and uses the project’s pinned GPT-Live dependencies.

```bash
uv run --with-requirements voice-agent/requirements-gpt-live.txt python tools/simulate_silent_gestures.py
```

In the CSV, `ms_from_input` starts when the visitor recording is queued and `ms_from_voice` starts at the first LiveKit speaking event. Transcript timestamps mark delivery of the completed text. Use `agent_state` for spoken boundaries. `sim_backend_message` is final backend output. `sim_play` and `gesture_result` mark simulated playback, separately from tool execution.
