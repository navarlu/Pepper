# Project Overview

**Author:** Lukas Navara
**Context:** Pepper as a receptionist in Building E of CTU FEE (scenario from the earlier thesis work)
**Code:** this branch (`paper`), see [README.md](README.md) for services and setup

## Goal

Compare two ways for the LLM to choose Pepper's gestures:

- **A: category + random.** The LLM picks a gesture category (for example
  `explain`), and a random variant from that category plays. The LLM does not
  know what the movement looks like. This is how gestures worked in the thesis.
- **B: described variants.** The LLM sees every variant with a short
  description of the movement (made offline by a VLM) and picks the variant
  itself.

The question: does giving the LLM more information about each gesture make
Pepper's gestures better?

## The two agents

| | **A** [agent_gestures_random.py](voice-agent/src/agent_gestures_random.py) | **B** [agent_gestures_described.py](voice-agent/src/agent_gestures_described.py) |
|---|---|---|
| `GESTURE_MODE` | `random` | `described` |
| What the LLM sees | 15 category names | 119 variants grouped under the 15 categories, each with its description |
| What the LLM writes | `[explain] The canteen is on the ground floor.` | `[Explain_3] The canteen is on the ground floor.` |
| Who picks the variant | `random.choice` over the category | The LLM |
| Gesture section of the prompt | ~800 chars | ~25,000 chars |

Both scripts only set `GESTURE_MODE` and start the same worker,
[agent.py](voice-agent/src/agent.py). So everything else is identical: LLM,
STT, TTS, system prompt, tools, and the dispatch queue. The gesture section of
the prompt uses the same text in both; only the example tags and the list of
animations differ.

**Gesture pool.** Both use the 15 groups in `ANIMATION_GROUPS`
([config.py](voice-agent/src/config.py)), 119 unique variants from the
`Stand/Gestures/*` and `Stand/BodyTalk/*` subtrees, none with embedded sound.

**Descriptions.** Condition B reads them from
[animation_catalog.json](tools/animation_metadata/data/animation_catalog.json), built by
[build_agent_catalog.py](robot/scripts/build_agent_catalog.py) from the VLM
annotations in
[tools/animation_metadata/data/metadata/](tools/animation_metadata/data/metadata/).
Each line reads `Name: movement | communicative functions | tone | energy`, for example:

```
Explain_3: extends its left hand forward, palm up, to explain a point or present an idea | explaining, emphasis, listener_reference | friendly, welcoming, formal, helpful | medium
```

The code lives in
[_inline_gestures.py](voice-agent/src/tools/utils/_inline_gestures.py):
one `GestureVocabulary` per mode (prompt section, valid tags, variant picker),
plus the stream parser that strips tags before TTS.

## Running

Only one agent runs at a time; all three use the agent name the dispatcher targets.

```bash
docker compose -f docker/docker-compose.yml stop agent

# Condition A
docker compose --profile gestures -f docker/docker-compose.yml up -d agent-gestures-random
docker compose -f docker/docker-compose.yml logs -f agent-gestures-random

# Condition B
docker compose -f docker/docker-compose.yml stop agent-gestures-random
docker compose --profile gestures -f docker/docker-compose.yml up -d agent-gestures-described
```

Without Docker: `uv run python voice-agent/src/agent_gestures_random.py dev`
(or `..._described.py`).

## What gets logged

The startup line and the `session_start` event show `gesture_mode`. Per gesture and per turn:

| Event | Fields |
|---|---|
| `gesture_tag_fired` | `gesture_mode`, `tag` the LLM wrote, `variant_name` picked, `group` |
| `gesture_tag_unresolved` | `gesture_mode`, `tag`, closest valid tags |
| `animation_requested` / `animation_dispatched` / `animation_dropped` | variant, group, bridge status, or why it was dropped (queue full) |
| `llm_response_end` | `gesture_tags_fired`, `gesture_variants_picked`, `raw_text` (model output with tags, to pair each gesture with its sentence) |

Stdout shows the same information as `[gest] tag fired mode=... tag=... variant=... group=...` lines and one `[gest] turn summary` per turn.
