"""Paths and inventory shared by recording and annotation."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")
TOOL_DIR = Path(__file__).resolve().parent
PAPER_DATA = TOOL_DIR / "data"
PAPER_INVENTORY = TOOL_DIR / "inputs/animations.json"
DATA_DIR = Path(os.getenv("PEPPER_DATASET_DIR", PAPER_DATA)).resolve()
ANIMATIONS_JSON = Path(os.getenv("PEPPER_ANIMATIONS_JSON", PAPER_INVENTORY))
RECORDINGS_DIR = DATA_DIR / "recordings"
METADATA_DIR = DATA_DIR / "metadata"
MANIFEST_PATH = DATA_DIR / "recordings_manifest.json"
SOUND_LIST_PATH = TOOL_DIR / "inputs/animations_with_sound.json"


def eligible_animations(inventory):
    """LED-only behaviors have no body movement. Looping behaviors never finish."""
    names = []
    for name, behavior in inventory.items():
        if not name or Path(name).name != name or "\\" in name or name in (".", ".."):
            raise ValueError(f"Expected a clip basename, got {name!r}")
        if behavior.startswith("animations/LED/") or "loop" in (name + behavior).lower():
            continue
        names.append(name)
    return names
