"""Gesture study, condition B: variants with VLM descriptions.

Runs the `agent.py` worker with GESTURE_MODE=described. The LLM sees
every ANIMATION_GROUPS variant, listed under its category with its VLM
description (movement | communicative functions | tone | energy), and
starts each sentence with the variant it picks (`[Explain_3] ...`).
Condition A is `agent_gestures_random.py` — same worker, same variant
pool, same prompt text; only the animation list differs.

Run (worker):
    uv run python voice-agent/src/agent_gestures_described.py dev
"""

import os

# Set before importing `agent`: config reads it at import time, and
# LiveKit's job subprocesses inherit it from this process.
os.environ["GESTURE_MODE"] = "described"

from agent import main  # noqa: E402

if __name__ == "__main__":
    main()
