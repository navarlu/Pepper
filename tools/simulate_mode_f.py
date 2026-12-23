"""Paid, robot-free comparison of F and G. Run from the project root (docs/mode-f.md)."""

import asyncio
from collections import Counter
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from simulate_mode_d import VISITOR, simulate, worker

GREETING_TRIALS = 3
ENGLISH = (
    "How do robots learn from people?", "What movement did you just do?",
    "What color do you see through your camera?", "What is Professor Novak's email address?",
)
CZECH = (*VISITOR, "Zůstaň v klidu a řekni mi, co tady děláš.")

# Speech timing only. Both selectors hear the same words without any gesture cues.
QUESTION = "I have to give my first science talk tomorrow and I'm nervous. Any advice?"
REPLY = (
    (0., "Of course. My first tip is to start with a question."),
    (4., "Imagine holding a tiny seed in one hand and a whole apple in the other."),
    (9., "Ask your audience how something so small can become a tree."),
    (13.5, "Then pause for a moment."),
    (16.5, "You don't need to memorize every sentence. I wouldn't even try."),
    (21., "If you forget a word, take a breath and look at someone friendly."),
    (26., "You've done the hard part already. You know your science."),
    (30., "What are you most excited to show them?"),
)
DURATION = 33.6
LEAD = .20


async def replay(mode, *, interrupt_at=None):
    """Feed a word at a time through the worker, using measured clip durations."""
    stop = DURATION if interrupt_at is None else interrupt_at
    assert 0 < stop <= DURATION
    callbacks = {}
    duplex = Mock()
    duplex.on.side_effect = callbacks.__setitem__
    starts = []
    counts = Counter()
    origin = time.monotonic()

    def trace(event, **fields):
        counts[event] += 1
        if event == "motion_selection":
            counts["input_tokens"] += fields.get("input_tokens") or 0
        record = dict(event=event, ms=round((time.monotonic() - origin) * 1000), **fields)
        print(json.dumps(record, ensure_ascii=False), flush=True)

    def simulate_play(name, *, wait_seconds):
        at = time.monotonic() - origin
        starts.append((at, wait_seconds, name))
        time.sleep(wait_seconds)
        return 200, json.dumps(dict(name=name, completed=True, ok=True))

    def state(kind, speaking):
        old, new = ("listening", "speaking") if speaking else ("speaking", "listening")
        callbacks[f"{kind}_state_changed"](SimpleNamespace(old_state=old, new_state=new))

    def delta(kind, text):
        callbacks["openai_server_event_received"](
            dict(type=f"session.{kind}_transcript.delta", delta=text))

    async def until(at):
        await asyncio.sleep(max(0., origin + at - time.monotonic()))

    with (
        patch.object(worker.Pepper, "duplex_session", new_callable=PropertyMock, return_value=duplex),
        patch("bridge_client.urlopen", side_effect=AssertionError("Bridge disabled")),
        patch.object(worker, "post_animation", new=simulate_play),
        patch.object(worker, "trace", new=trace),
    ):
        agent = worker.Pepper(mode=mode)
        agent.start_body(SimpleNamespace(on=callbacks.__setitem__))
        origin = time.monotonic() + LEAD
        try:
            trace("sim_visitor", mode=mode, text=QUESTION)
            state("user", True)
            delta("input", QUESTION)
            state("user", False)
            for i, (at, phrase) in enumerate(REPLY):
                end = REPLY[i + 1][0] if i + 1 < len(REPLY) else DURATION
                words = phrase.split()
                interval = (end - at - (.95 if i == 3 else .25)) / len(words)
                for j, word in enumerate(words):
                    start = at + j * interval
                    if start >= stop:
                        break
                    await until(start - LEAD)
                    if j == 0:
                        trace("sim_phrase", at_s=at, text=phrase)
                    delta("output", (" " if i or j else "") + word)
                    if i == j == 0:
                        await until(0)
                        state("agent", True)
            await until(stop)
            if interrupt_at is not None:
                state("user", True)
                delta("input", "Actually, wait.")
                await until(stop + .15)
            state("agent", False)
        finally:
            callbacks["close"]()
            if agent._playback:
                await agent._playback
            await agent.motion.cleanup

    for at, _, name in starts:
        assert 0 <= at < stop and agent._clips[name]["automatic"], (at, name)
    for (at, duration, _), (next_at, _, _) in zip(starts, starts[1:]):
        assert at + duration <= next_at, "Overlapping movements"
    assert len(starts) == sum(state.endswith(": completed.") for _, state in agent._history)
    trace("sim_summary", mode=mode, starts=[(round(t, 2), name) for t, _, name in starts],
          requests=counts["motion_request"], waits=counts["motion_wait"],
          failures=counts["motion_failed"], input_tokens=counts["input_tokens"])


async def fixed_replay():
    for mode in ("F", "G"):
        await replay(mode)


async def main():
    # Reuse the same cached visitor recordings. Alternate which condition goes first.
    for trial, prompts in enumerate([("Hello.",)] * GREETING_TRIALS + [CZECH, ENGLISH]):
        for mode in ("FG" if trial % 2 == 0 else "GF"):
            await simulate(mode=mode, prompts=prompts, quiet_seconds=6 if len(prompts) == 1 else 3)


if __name__ == "__main__":
    asyncio.run(main())
