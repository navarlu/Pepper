"""Bundle the per-animation metadata JSONs into one catalog file for the
voice agent.

Reads the 390 per-animation annotation files in
`robot/data/animation_metadata/metadata/` and extracts the fields the
inline-gesture layer needs (catalog line + dispatch flags) into a single
deterministic JSON bundle, `voice-agent/src/data/animation_catalog.json`.

Run after (re-)annotating:  uv run python robot/scripts/build_agent_catalog.py
"""
import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
METADATA_DIR = PROJECT_ROOT / "robot" / "data" / "animation_metadata" / "metadata"
OUTPUT_FILE = PROJECT_ROOT / "voice-agent" / "src" / "data" / "animation_catalog.json"


def build_catalog(paths, output_file: Path) -> None:
    entries = []
    for path in sorted(paths):
        d = json.loads(path.read_text(encoding="utf-8"))
        entries.append({
            "name": d["name"],
            "caption": d.get("short_caption", ""),
            "functions": d.get("communicative_functions", []),
            "tone": d.get("social_tone", []),
            "energy": d.get("motion_energy", ""),
            "has_sound": bool(d.get("has_sound", False)),
            "duration_s": d.get("duration_s"),
        })
    if not entries:
        raise SystemExit("no annotations to bundle")
    output_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_file.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(entries, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    temporary.replace(output_file)
    with_sound = sum(1 for e in entries if e["has_sound"])
    print(f"wrote {len(entries)} animations ({with_sound} with sound) -> {output_file}")


def main() -> None:
    build_catalog(METADATA_DIR.glob("*.json"), OUTPUT_FILE)


if __name__ == "__main__":
    main()
