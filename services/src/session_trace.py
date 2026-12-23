"""Append one private JSONL timeline per tablet session, shared by the Pi services."""

import json
import logging
import os
from pathlib import Path
import re
import time

DIRECTORY = Path(__file__).resolve().parents[1] / "data/conversations"
SESSION = os.getenv("PEPPER_LLM_SESSION", "")
TABLET_PREFIXES = ("C-", "F-", "G-", "H-")
log = logging.getLogger("pepper.trace")


def trace(event, **fields):
    record = dict(ts_ms=time.time_ns() // 1_000_000, session=SESSION, event=event, **fields)
    line = json.dumps(record, ensure_ascii=False, default=str)
    if not SESSION:
        log.info("%s", line)
        return
    # Keep historical session IDs valid for diagnostics, independent of the picker.
    if not re.fullmatch(r"[ABCDEFGH]-[0-9]{10,16}-[0-9]{1,6}", SESSION):
        log.warning("Invalid tablet session ID, skipping trace")
        return
    try:
        # Each append is one write, even with multiple containers sharing this file.
        path = DIRECTORY / f"{SESSION}.jsonl"
        with open(path, "ab", buffering=0, opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW, 0o600)) as stream:
            stream.write((line + "\n").encode())
    except OSError as exc:
        log.warning("Cannot append session trace: %s", exc)
