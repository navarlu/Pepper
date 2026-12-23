"""Paid, robot-free comparison of F and G. Run from the project root (docs/mode-f.md)."""

import asyncio
import json

from simulate_mode_d import VISITOR, simulate, worker

GREETING_TRIALS = 3
ENGLISH = (
    "How do robots learn from people?", "Please wave to me.",
    "What movement did you just do?", "What color do you see through your camera?",
    "What is Professor Novak's email address?",
)
CZECH = (*VISITOR, "Zůstaň v klidu a řekni mi, co tady děláš.")


# Replaying the same opening in both conditions removes variation in Live's wording.
FIXED = (
    ("Hello.", "Hi there!"),
    ("I passed my final exam!", "That's wonderful news!"),
    ("Kdo jsi a co tady děláš?", "Jsem Pepper a tady v laboratoři"),
    ("Should I take the train or the bus?", "The train is faster, but"),
    ("What did you just do with your hands?", "Let me check."),
)


async def fixed_replay():
    """Run just the two real selectors on identical text, with no Live session or bridge."""
    clips = worker.mode_e_catalog.load(worker.CATALOG_PATH)
    for index, (visitor, opening) in enumerate(FIXED):
        for mode in ("FG" if index % 2 == 0 else "GF"):
            record = dict(mode=mode, visitor=visitor, opening=opening)

            def trace(event, **fields):
                if event == "motion_selection":
                    record.update(fields)
                elif event in ("motion_skip", "motion_failed"):
                    record["skip"] = fields.get("reason") or fields.get("error")

            async def capture(gesture, follow_up, *, automatic_turn):
                ids = [name for name in (gesture, follow_up) if name]
                assert all(clips[name]["automatic"] for name in ids)
                record["selected"] = ids
                return "Silent expression requested."

            selector = worker.mode_f.Motion(clips, mode, worker.backend_model(mode), capture, trace)
            try:
                selector.opening = opening
                selector.start(index + 1, visitor, [])
                await selector.pending
            finally:
                selector.close()
                await selector.cleanup
            print(json.dumps(record, ensure_ascii=False), flush=True)


async def main():
    # Reuse the same cached visitor recordings. Alternate which condition goes first.
    for trial, prompts in enumerate([("Hello.",)] * GREETING_TRIALS + [CZECH, ENGLISH]):
        for mode in ("FG" if trial % 2 == 0 else "GF"):
            await simulate(mode=mode, prompts=prompts, quiet_seconds=6 if len(prompts) == 1 else 3)


if __name__ == "__main__":
    asyncio.run(main())
