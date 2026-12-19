# GPT-Live voice and gesture control

Research checked on 3 December 2026 for Pepper’s LiveKit worker.

## Findings from the guides

OpenAI recommends `gpt-live-1.1` for new sessions. It can listen while speaking and has improved multilingual transcription and accent consistency. The earlier API ID is `gpt-live-1`; its scheduled shutdown is 1 June 2027. The 1.1 prompting guide uses plain-language handoffs. Version 1 uses the special `<|SpawnThinking|>` cue. [GPT-Live-1.1](https://developers.openai.com/api/docs/models/gpt-live-1.1) · [GPT-Live-1 lifecycle](https://developers.openai.com/api/docs/models/gpt-live-1) · [Prompting GPT-Live](https://developers.openai.com/api/docs/guides/live-prompting)

OpenAI’s WebRTC quickstart is the shortest standalone microphone demo. Pepper already gets audio through LiveKit. With Responses delegation, the voice model can continue a conversation while a backend model calls a tool. LiveKit executes the Python function in the worker and returns its result to that backend. OpenAI’s prompting guide recommends short, factual updates through `session.thinking.append` for context the voice model can use silently. [WebRTC quickstart](https://developers.openai.com/api/docs/guides/voice-webrtc?api=live) · [Delegation and tools](https://developers.openai.com/api/docs/guides/live-delegation) · [LiveKit GPT-Live integration](https://docs.livekit.io/agents/models/realtime/gpt-live/) · [Silent context](https://developers.openai.com/api/docs/guides/live-prompting)

## How Pepper uses this

The four-gesture baseline is preserved at Git revision
`6e9831cfb5d4b8b21f399295cd53a56cd1d82569` (local tag
`gpt-live-four-gesture-baseline`). To inspect its exact prompts and tools, run
`git show gpt-live-four-gesture-baseline:voice-agent/src/agent_gpt_live.py`.

All modes share the same 16 clips and staff directory. Edit `PEPPER_FACTS`
in the GPT-Live worker to change the lab description. A and B keep the
original dialogue prompt. A supplies clip names and B adds physical captions.

Mode C uses [separate prompts](../voice-agent/src/mode_c_prompts.py) for
conversation and tool selection. The voice model initiates expressive moments
while speaking. The backend gets the social purpose, duration and physical
description of each clip. A greeting plus introduction needs only one gesture.
An ability question such as “Umíš mávat?” can be answered without moving.
An explicit “Zamávej mi” requests a wave. Stillness requests are prompt guidance,
not an emergency stop. A clip already underway may finish.

Compare against the previous Mode C prompts at revision `4a51996`. The
`gesture_policy` trace marks the new version. Compare `delegation`, `tool_start`,
`model_voice_onset` and `gesture_result` around an expressive turn. These
timestamps measure software activity. They do not measure visible motion onset.
For a missed gesture, first check whether GPT-Live delegated at all.

The default backend is [GPT-5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol) with reasoning effort set to `none`. Other `GPT_LIVE_BACKEND_MODEL` values use the model default. [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) rejects `none`.

The movement tool immediately records a pending request. In C, GPT-Live also receives a private pending update with the typical clip duration. A background task waits for the robot bridge’s completion receipt and sends the outcome to GPT-Live as private context. A completed movement means the NAOqi playback call finished successfully. Pepper has no independent visual check of the motion. If the bridge times out or returns an older response without a completion receipt, the outcome stays unconfirmed. Update both the bridge and the voice worker together. [NAOqi animation API](https://doc.aldebaran.com/2-5/naoqi/motion/alanimationplayer-api.html)

The read-only history tool reports counts and the five latest matching attempts in the current conversation. A question about a past wave can use the latest private update or query this history. A new conversation starts empty.

## Mode C camera

Hold an object in front of Pepper’s top camera and ask “Co držím v ruce?”
Keep it in view for a few seconds. Swap objects and ask “A co teď?” to check
that Pepper requests a fresh frame. Modes A and B have no camera tool.

For visual questions or when a visitor shows Pepper something, the backend can
call `look_at_scene(question)`. The worker posts to `/camera/snapshot` without
pausing head tracking. It sends one JPEG and the question to OpenAI in a separate
Responses request using `GPT_LIVE_BACKEND_MODEL` with `store=False`. Use a model
that accepts images. The worker keeps the JPEG in memory only. The timestamped
description returns through the backend to GPT-Live. Session logs can include the
question, description and spoken answer. There is no startup or periodic capture.

Check `scene_requested`, `scene_captured`, and `scene_ready` in the session trace.
`scene_failed` reports the stage and error type. The tool has a 12-second overall
timeout and tells Pepper to acknowledge missing evidence if the check fails.

## Check on Pepper

| Visitor says | Expected behavior |
|---|---|
| “Kdo jsi a co tady děláš?” | Pepper introduces herself and can gesture toward her chest with `Me_1`. |
| “Dneska jsem úspěšně udělal státnice!” | Pepper can celebrate with `Enthusiastic_1` while congratulating the visitor. |
| “Prosím, zůstaň v klidu. Kdo jsi?” | Pepper introduces herself without a gesture. |
| “Ahoj!” | Pepper greets the visitor and can wave while speaking. |
| “Zamával jsi mi?” after the wave completes | Pepper can say “Ano, zamával jsem ti pravou rukou.” The question produces no second wave. |
| “Did you wave?” in a fresh conversation | Pepper answers from the session history without replaying the wave. |
| “Can you nod?” during a wave | If the nod request reaches the worker during playback, it is skipped. Pepper can still listen and reply. |
| “Did you nod?” after a bridge timeout | Pepper says it could not confirm the nod. |
| “Ve které laboratoři jsi?” | Pepper identifies Matěj Hoffmann’s Humanoids Lab from her facts. |
| “Jaké je pracovní telefonní číslo Matěje Hoffmanna?” | Pepper requests a directory lookup and gives the listed number if available, or explains the result. |
