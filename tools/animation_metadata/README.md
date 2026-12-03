# Reproduce the Pepper animation dataset

This tool builds the gesture descriptions used in the paper’s animation-selection study. Given an inventory of Pepper behaviors, it plays each eligible animation on the robot, records the movement with an external RealSense camera, and sends the clip to Gemini. It saves one JSON annotation per movement and bundles the captions and gesture metadata into a catalog the study agent can read.

The study compares choosing a gesture variant at random with letting a language model choose one from descriptions of the movements. Keeping the pipeline on the paper branch documents how the descriptions were produced. A researcher can inspect the prompt that produced a caption, rebuild the exact catalog from the saved annotations, or repeat the recording and annotation process with a new inventory. The two study conditions are implemented in the [random-variant worker](../../voice-agent/src/agent_gestures_random.py) and the [description-based worker](../../voice-agent/src/agent_gestures_described.py).

## Files in this tool

| Folder | Contents |
|---|---|
| [inputs/](inputs/) | Animation inventory and list of behaviors with sound |
| [data/](data/) | Paper recordings (local MP4s), capture manifest, per-animation annotations, and the generated agent catalog |
| `runs/` | Separate local datasets for new captures or annotation runs |

## Paper dataset

The paper dataset contains 390 silent, full-color recordings and one Gemini annotation per movement. The recorder excludes the LED-only effect and five looping behaviors in the 396-entry [animation inventory](inputs/animations.json). Gemini sees the video and the designer's behavior path. Its prompt asks it to describe visible motion and plausible interpretations. The annotator records the model ID, uses Pepper's measured playback time when available, and takes the sound flag from the [sound inventory](inputs/animations_with_sound.json).

## Rebuild the published catalog offline

From the repository root, run:

```bash
uv run python robot/scripts/build_agent_catalog.py
```

This uses only the [saved annotations](data/metadata/) and writes the [agent catalog](data/animation_catalog.json). The same annotations produce the same catalog bytes. Fresh Gemini annotations can differ from the published wording.

## Record and annotate a fresh run

1. On the recording workstation, use a Python 3.12 project environment (`uv venv --python 3.12` if needed). Install the rig dependencies with `uv pip install -r tools/animation_metadata/requirements.txt`.
2. Connect the RealSense D435 by USB, frame Pepper from head to base, and run `uv run python tools/animation_metadata/camera_preview.py`. Open the printed preview URL, check orientation and lighting, then stop the preview before recording. Adjust `ROTATE` in `realsense_camera.py` for the camera mount. The optional `record_test.py` writes a five-second camera check.
3. Start the robot bridge and stop the conversation worker for the session. Set `PEPPER_BRIDGE_URL` (defaults to `http://localhost:5000`), `PEPPER_SSH_HOST`, and `GEMINI_API_KEY` in the root `.env` or the environment. Verify SSH to Pepper from the workstation. The default SSH user is `nao`. Key authentication works directly. Password authentication uses `sshpass` and the `SSHPASS` environment variable. The recorder uses SSH for temperature checks, a clip-start chime, and temporary sound-file muting.
4. Choose an empty output directory for a new capture. Run the following from the repository root (Bash example). Omit the inventory override to use the published list.

```bash
export PEPPER_DATASET_DIR="$PWD/tools/animation_metadata/runs/session-01"
export PEPPER_ANIMATIONS_JSON="$PWD/tools/animation_metadata/inputs/animations.json"
uv run python tools/animation_metadata/run_pipeline.py
```

For a pilot, supply a JSON object such as `{"Salute_2": "animations/Stand/Gestures/Salute_2"}`. Use names and behavior paths installed on the robot and known to the bridge. Start a separate output directory when changing an existing name's behavior or rerunning the annotation model.

The recorder plays each eligible animation between neutral poses and saves `recordings/<name>.mp4` plus `recordings_manifest.json`. The annotator reads those clips and sends pending videos to Gemini (paper model `gemini-3.5-flash`, configurable with `GEMINI_ANNOTATION_MODEL`). Its full prompt and output schema are in [annotate_videos.py](annotate_videos.py). Each `metadata/<name>.json` includes the caption, detailed movement, communicative functions, timing, and quality flags. The runner builds `animation_catalog.json` after all selected entries have matching annotations. Rerun the same command to resume.

## Reuse the saved recordings

The paper dataset root is [data/](data/). This workstation already has its original MP4s in `recordings/`. Git includes the manifest, sound inventory, per-animation JSONs and catalog. Raw videos (about 4.1 GB) and scratch runs are ignored. On another machine, copy the recordings separately or record a new run.

To reannotate the original footage, set `PEPPER_DATASET_DIR` to a new run directory, copy the original `recordings/` and `recordings_manifest.json` into it, and run the pipeline. It skips capture and builds a new local catalog. To run individual stages, use `record_animations.py` or `annotate_videos.py` with the same environment. The historical manifest also lists two attempted looping animations without clips. The inventory exclusions keep them out of the paper dataset.

The [sound diagnostics](ANIMATION_SOUND_MUTING.md) cover the optional audio and latency checks.
