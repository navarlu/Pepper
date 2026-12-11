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

Both tablet modes now share a voice prompt, a lookup tool, and the same 16 silent clips.
Mode A shows the backend their names. Mode B also shows the generated short captions
from the animation catalog. Edit `PEPPER_FACTS` in the GPT-Live worker to change
what Pepper knows about her lab in both modes. The voice model can cue the backend during a visitor’s turn or when a point in Pepper’s reply would benefit from movement. The backend can choose a gesture or stay still. Delegation and playback have latency, so the timing is approximate.

The backend’s movement tool immediately records a pending request. A background task waits for the robot bridge’s completion receipt and sends the outcome to GPT-Live as private context. A completed movement means the NAOqi playback call finished successfully. Pepper has no independent visual check of the motion. If the bridge times out or returns an older response without a completion receipt, the outcome stays unconfirmed. Update both the bridge and the voice worker together. [NAOqi animation API](https://doc.aldebaran.com/2-5/naoqi/motion/alanimationplayer-api.html)

The read-only history tool reports counts and the five latest matching attempts in the current conversation. A question about a past wave can use the latest private update or query this history. A new conversation starts empty.

## Check on Pepper

| Visitor says | Expected behavior |
|---|---|
| “Ahoj!” | Pepper greets the visitor and can wave while speaking. |
| “Zamával jsi mi?” after the wave completes | Pepper can say “Ano, zamával jsem ti pravou rukou.” The question produces no second wave. |
| “Did you wave?” in a fresh conversation | Pepper answers from the session history without replaying the wave. |
| “Can you nod?” during a wave | If the nod request reaches the worker during playback, it is skipped. Pepper can still listen and reply. |
| “Did you nod?” after a bridge timeout | Pepper says it could not confirm the nod. |
| “Ve které laboratoři jsi?” | Pepper identifies Matěj Hoffmann’s Humanoids Lab from her facts. |
| “Jaké je pracovní telefonní číslo Matěje Hoffmanna?” | Pepper requests a directory lookup and gives the listed number if available, or explains the result. |
