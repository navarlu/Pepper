"""Paid GPT-Live tests with synthetic speech and simulated hardware.

Run uv run --with-requirements voice-agent/requirements-gpt-live.txt python tools/simulate_mode_h.py
"""

import asyncio

from simulate_mode_d import VISITOR, simulate

ENGLISH = (
    "Hi, what is your name and where are we located right now?",
    "And what do you know about the Humanoids Lab? Could you explain what they do in a few sentences?",
    "Can you check your camera and tell me what I am holding?",
)
CZECH = (*VISITOR[:2], "Zůstaň v klidu a řekni mi, co tady děláš.")


async def main():
    for prompts in (ENGLISH, CZECH):
        turns = await simulate(mode="H", prompts=prompts)
        for turn in turns:
            assert turn["speech"] and not turn["timeout"], turn
            assert set(turn["calls"]) <= {"play_gesture"}, turn
            assert all(start["speaking"] for start in turn["starts"]), turn
            assert turn["completed"] == len(turn["starts"]), turn
        if prompts == CZECH:
            assert not turns[-1]["starts"], "Pepper should stay still when asked"


if __name__ == "__main__":
    asyncio.run(main())
