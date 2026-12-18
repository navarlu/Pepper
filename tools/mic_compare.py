"""Interactive Raspberry Pi mic comparison. Run with uv run python tools/mic_compare.py."""

import io
import os
import select
import subprocess
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
from dotenv import load_dotenv
from openai import OpenAI, OpenAIError

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
MODEL = "gpt-transcribe"
RATE = 24000
SECONDS = 7
DJI_DEVICE = "plughw:MINI,0"
HOST = os.getenv("PEPPER_SSH_HOST") or urlparse(os.getenv("PEPPER_QI_URL", "")).hostname or "10.42.0.205"
USER = os.getenv("PEPPER_SSH_USER") or "nao"
KEY = Path.home() / ".ssh/pepper"
CHANNELS = ("rear-left", "rear-right", "front-left", "front-right")
ARRAY = "Pepper 4 channels"
MODES = {"p": ("Pepper",), "d": ("DJI",), "b": ("Pepper", "DJI"),
         "a": (ARRAY,), **{f"p{i}": (ch,) for i, ch in enumerate(CHANNELS, 1)}}


def command(mic):
    if mic == "DJI":
        return ["arecord", "-q", "-D", DJI_DEVICE, "-t", "raw", "-f", "S16_LE",
                "-c", "1", "-r", str(RATE), "-d", str(SECONDS + 12)]
    layout = "--channels=1"
    if mic == ARRAY or mic in CHANNELS:
        # Match Pepper's PulseAudio source exactly to prevent automatic remixing.
        layout = f"--channels=4 --channel-map={','.join(CHANNELS)} --no-remix"
    return ["ssh", "-T", "-i", str(KEY), "-o", "BatchMode=yes", "-o",
            "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5", f"{USER}@{HOST}",
            f"timeout {SECONDS + 12} parec --raw -d alsa_input.PCH.input-microphones "
            f"--format=s16le --rate={RATE} {layout} --latency-msec=40"]


def record(mics):
    print("Opening", " + ".join(mics), "— wait for SPEAK", flush=True)
    targets = {name: SECONDS * RATE * 2 * (4 if name == ARRAY or name in CHANNELS else 1)
               for name in mics}
    clips = {name: bytearray() for name in mics}
    with ExitStack() as stack:
        streams = {}
        for name in mics:
            proc = stack.enter_context(subprocess.Popen(
                command(name), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE))
            stack.callback(proc.kill)
            streams[proc.stdout] = name

        # Drain startup audio until every device is delivering samples.
        ready = set()
        deadline = time.monotonic() + 8
        shown = None
        while streams:
            readable, _, _ = select.select(list(streams), [], [], max(0, deadline - time.monotonic()))
            if not readable or time.monotonic() > deadline:
                raise TimeoutError(f"No complete recording from {', '.join(streams.values())}")
            for stream in readable:
                name = streams[stream]
                chunk = os.read(stream.fileno(), 8192)
                if not chunk:
                    raise OSError(f"{name} stopped. Check the device or SSH error above.")
                if len(ready) < len(mics):
                    ready.add(name)
                    if len(ready) == len(mics):
                        start = time.monotonic()
                        deadline = start + SECONDS + 3
                        print(f"SPEAK now for {SECONDS} seconds", flush=True)
                    continue
                target = targets[name]
                clips[name].extend(chunk[:target - len(clips[name])])
                if len(clips[name]) == target:
                    del streams[stream]
            if len(ready) == len(mics):
                left = max(0, SECONDS - int(time.monotonic() - start))
                if left != shown:
                    print(f"  {left}s left  ", end="\r", flush=True)
                    shown = left
    for name in mics:
        if name == ARRAY or name in CHANNELS:
            frames = np.frombuffer(clips.pop(name), dtype="<i2").reshape(-1, 4)
            for i, channel in enumerate(CHANNELS):
                if name == ARRAY or name == channel:
                    clips[channel] = frames[:, i].tobytes()
            if len(set(clips.values())) < len(clips):
                print("Warning: identical channel data. Check Pepper's channel mapping.")
    print("Recording finished. Transcribing with OpenAI…", flush=True)
    return clips


def transcribe(client, item):
    name, pcm = item
    samples = np.frombuffer(pcm, dtype="<i2").astype(float)
    rms = np.sqrt(np.mean(samples ** 2))
    if not rms:
        return f"{name} | digital silence, skipped upload"
    level = 20 * np.log10(rms / 32768)
    loudest = np.sqrt(np.max(np.mean(samples.reshape(-1, RATE // 10) ** 2, axis=1)))
    burst = 20 * np.log10(loudest / 32768)
    clipped = np.mean(np.abs(samples) >= 32767)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", "NONE"))
        wav.writeframes(pcm)
    started = time.monotonic()
    try:
        result = client.audio.transcriptions.create(
            model=MODEL, file=("take.wav", buf.getvalue(), "audio/wav"))
        text = result.text.strip() or "[empty transcript]"
    except OpenAIError as exc:
        text = f"Transcription failed ({type(exc).__name__})"
        if getattr(exc, "status_code", None):
            text += f" HTTP {exc.status_code}"
    elapsed = time.monotonic() - started
    return f"{name} | {level:.1f} dBFS RMS | loudest 100 ms {burst:.1f} dBFS | {clipped:.2%} clipped | API {elapsed:.1f}s\n  {text}"


def main():
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("Set OPENAI_API_KEY in .env or your environment.")
    mode, distance = "b", "unlabelled"
    print(f"{MODEL} • {SECONDS}s per take • audio sent to OpenAI • no local files saved")
    print("a all four Pepper channels (4 requests) | " + " | ".join(
        f"p{i} {ch}" for i, ch in enumerate(CHANNELS, 1)))
    print("p Pepper mono | d DJI | b both | type a distance in metres | Enter record | q quit")
    with OpenAI(timeout=20, max_retries=0) as client, ThreadPoolExecutor(4) as pool:
        while True:
            mics = MODES[mode]
            choice = input(f"[{' + '.join(mics)} / {distance}] > ").strip().lower()
            if choice == "q":
                return
            if choice in MODES:
                mode = choice
            elif choice:
                try:
                    metres = float(choice.removesuffix("m").replace(",", "."))
                    if not 0 < metres < float("inf"):
                        raise ValueError
                    distance = f"{metres:g} m"
                except ValueError:
                    print("Use a, p1–p4, p, d, b, q, a distance like 1.5, or Enter to record.")
            else:
                try:
                    clips = record(mics)
                except OSError as exc:
                    print(f"Capture failed: {exc}")
                    continue
                for result in pool.map(lambda item: transcribe(client, item), clips.items()):
                    print(f"{distance} | {result}")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")
