"""Record missing clips, annotate missing outputs, then build the complete catalog."""
import json
import sys

from dataset import ANIMATIONS_JSON, DATA_DIR, METADATA_DIR, PAPER_DATA, PAPER_INVENTORY, RECORDINGS_DIR, ROOT, eligible_animations

sys.path.insert(0, str(ROOT / "robot/scripts"))
from build_agent_catalog import build_catalog


def main():
    inventory = json.loads(ANIMATIONS_JSON.read_text(encoding="utf-8"))
    names = eligible_animations(inventory)
    if not names:
        raise SystemExit("The inventory contains no recordable behaviors.")
    if DATA_DIR == PAPER_DATA and ANIMATIONS_JSON.resolve() != PAPER_INVENTORY:
        raise SystemExit("Set PEPPER_DATASET_DIR to a separate run directory for a custom inventory.")
    clips = [RECORDINGS_DIR / (name + ".mp4") for name in names]
    annotations = [METADATA_DIR / (name + ".json") for name in names]
    for clip, annotation in zip(clips, annotations):
        if annotation.is_file() and not clip.is_file():
            raise SystemExit(f"{clip.stem} already has a paper annotation but its clip is missing. "
                             "Restore the recording or use an empty PEPPER_DATASET_DIR for a new run.")
    if any(not clip.is_file() for clip in clips):
        import record_animations
        record_animations.main()
    missing = [clip.stem for clip in clips if not clip.is_file()]
    if missing:
        raise SystemExit("Missing recordings: " + ", ".join(missing))
    if any(not path.is_file() for path in annotations):
        import annotate_videos
        annotate_videos.main()
    for path in annotations:
        if not path.is_file():
            raise SystemExit(f"Missing annotation: {path}")
        annotation = json.loads(path.read_text(encoding="utf-8"))
        if annotation["name"] != path.stem or annotation["action_id"] != inventory[path.stem]:
            raise SystemExit(f"Annotation does not match the inventory: {path}")
    output = DATA_DIR / "animation_catalog.json"
    build_catalog(annotations, output)


if __name__ == "__main__":
    main()
