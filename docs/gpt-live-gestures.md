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

Mode C and the [archived A/B presets](../archive/llm-modes/README.md) share
16 delegated clips. [Modes F and G](mode-f.md) use the larger vocabulary.
Edit `PEPPER_FACTS` in the GPT-Live worker to change the lab description.

Mode C runs an [independent body controller](../voice-agent/src/body_controller.py)
alongside GPT-Live. The voice model handles dialogue. Its usual tool backend
handles explicit gesture requests, history, staff and camera checks.
Spontaneous motion can start even when the voice model never delegates.
The controller uses up to one silent movement per reply. It has six additional
short clips and reserves the listening clip for explicit requests.

After the first spoken words, the controller collects 220 ms of context.
For simple Czech and English greetings, introductions and positive hearing
checks it can select a clip locally. Simple direct wave and nod requests also have a local fallback when GPT-Live skips delegation. Other eligible replies incur a separate
OpenAI Responses request to GPT-6.2 Sol with storage disabled. This sends up
to 1,000 characters of the visitor transcript, 200 of the opening reply and
three recent clip names. No audio, camera frames or tool outputs are attached.
Speech does not wait. Late, invalid, busy or superseded choices are discarded.
Foreground delegation takes priority. A movement already underway may finish.

Say “Zůstaň v klidu” or “Stay still” to suppress new gestures for the session
until “Můžeš se zase hýbat” or “Resume gestures”. These are transcript-based
commands. They depend on speech recognition and cannot serve as an emergency stop.

Compare against the previous Mode C prompts at revision `18373ff`. Look for
`gesture_policy` version `independent-v2`. Follow `motion_choice`, `motion_skip`,
`motion_failed` and `motion_still` in the session trace. Automatic gestures
appear as `play_gesture` with source `body` and use the same playback lock and
`gesture_result` receipts as explicit commands. Choice latency starts at the
opening transcript, before bridge playback. It does not measure visible motion onset.

The default backend is [GPT-5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol) with reasoning effort set to `none`. Other `GPT_LIVE_BACKEND_MODEL` values use the model default. [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) rejects `none`.

The movement tool immediately records a pending request. In C, GPT-Live also receives a private pending update with the typical clip duration. A background task waits for the robot bridge’s completion receipt and sends the outcome to GPT-Live as private context. A completed movement means the NAOqi playback call finished successfully. Pepper has no independent visual check of the motion. If the bridge times out or returns an older response without a completion receipt, the outcome stays unconfirmed. Update both the bridge and the voice worker together. [NAOqi animation API](https://doc.aldebaran.com/2-5/naoqi/motion/alanimationplayer-api.html)

The read-only history tool reports counts and the five latest matching attempts in the current conversation. A question about a past wave can use the latest private update or query this history. A new conversation starts empty.

## Mode C camera

Hold an object in front of Pepper’s top camera and ask “Co držím v ruce?”
Keep it in view for a few seconds. Swap objects and ask “A co teď?” to check
that Pepper requests a fresh frame. Archived modes A and B have no camera tool.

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
