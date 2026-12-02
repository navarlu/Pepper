"""Gesture study, condition A: category + random variant (thesis behaviour).

Runs the `agent.py` worker with GESTURE_MODE=random. The LLM sees only
the ANIMATION_GROUPS category names and starts each sentence with one
(`[explain] ...`); the variant that plays is picked at random from that
category. Condition B is `agent_gestures_described.py` — same worker,
same variant pool, same prompt text; only the animation list differs.

Run (worker):
    uv run python voice-agent/src/agent_gestures_random.py dev
"""

import os

# Set before importing `agent`: config reads it at import time, and
# LiveKit's job subprocesses inherit it from this process.
os.environ["GESTURE_MODE"] = "random"

from agent import main  # noqa: E402

if __name__ == "__main__":
    main()
