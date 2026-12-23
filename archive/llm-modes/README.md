# Archived Pepper modes

A, B, D and E retired from the tablet and live worker on 23 December 2026. C remains the baseline. The new [F/G comparison](../../docs/mode-f.md) isolates the effect of the saved gesture descriptions.

| Retired mode | Original setup |
|---|---|
| A | USB microphone, 16 named clips. |
| B | USB microphone, the same clips with short captions. |
| [D](../../docs/mode-d.md) | Pepper microphones, delegated expression and vision, 19 clips. |
| [E](../../docs/mode-e.md) | D with 346 annotated silent clips, including 229 for spontaneous motion. |

The [source snapshot](9b3e0c3.tar.gz) comes from Git commit `9b3e0c3816aa4142540a1146ad0a38ab7ae3897c`. It includes the original A–E picker, controller, audio routing, voice worker, prompts, tests, simulation scripts, metadata and experiment notes. The snapshot contains no local credentials, visitor logs or recordings. Keep local session histories on the Pi. The diagnostic reader still understands their mode IDs.

The live controller and worker reject retired selections. The historical presets remain importable by the robot-free simulation scripts. For the original worker and tests, extract the snapshot to a fresh directory from the repository root.

```bash
sha256sum -c archive/llm-modes/archive.sha256
dest=$(mktemp -d)
tar -xzf archive/llm-modes/9b3e0c3.tar.gz -C "$dest"
cd "$dest/pepper-llm-9b3e0c3"
PYTHONPATH=voice-agent/src:services/src uv run --with-requirements voice-agent/requirements-gpt-live.txt python -m unittest discover -s voice-agent/tests
PYTHONPATH=services/src uv run python -m unittest discover -s services/tests
```

The snapshot is for offline replay. To inspect the full original deployment tree, use `git worktree add --detach ../pepper-9b3e0c3 9b3e0c3816aa4142540a1146ad0a38ab7ae3897c` from the main checkout.
