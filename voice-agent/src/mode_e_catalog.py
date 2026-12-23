"""Mode E uses the recorded annotations with Mode D's voice and tool backend."""

from functools import cache
import json

import mode_d_prompts

MAX_AUTOMATIC_SECONDS = 5.0


@cache
def load(catalog_path):
    """Read the detailed files only for E. Keep the published catalog as the allowlist."""
    clips = {}
    for clip in json.loads(catalog_path.read_text(encoding="utf-8")):
        if clip["has_sound"]:
            continue
        name = clip["name"]
        path = catalog_path.with_name("metadata") / f"{name}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        if (data["name"] != name or data["has_sound"] or not clip["caption"]
                or data["duration_s"] != clip["duration_s"] or clip["duration_s"] <= 0):
            raise ValueError(f"Inconsistent Mode E gesture metadata for {name}")
        automatic = (
            data["conversational"]
            and data["speech_compatibility"] in ("during_speech", "either")
            and data["starts_in_neutral_posture"] and data["ends_in_neutral_posture"]
            and clip["duration_s"] <= MAX_AUTOMATIC_SECONDS
        )
        clips[name] = dict(clip, automatic=automatic, description=data["movement_description"])
    return clips


def backend(clips):
    lines = [mode_d_prompts.BACKEND,
             "For spontaneous gestures and every follow_up use only the conversational list.",
             "Use a request-only clip alone, only for an explicit request for that motion."]
    for automatic, heading in ((True, "Conversational"), (False, "Request only")):
        lines.append(heading)
        for name, clip in clips.items():
            if clip["automatic"] == automatic:
                lines.append(f"{name} ({clip['duration_s']:.2f}) {clip['caption']} {clip['description']}")
    return "\n".join(lines)
