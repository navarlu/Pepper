#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
compose=(docker compose --env-file .env -f docker/docker-compose.yml)

if ! grep -qw capture /proc/asound/pcm 2>/dev/null; then
    echo "Mic: the Pi has no capture device. Waiting for the USB receiver (Ctrl+C to cancel)."
    until grep -qw capture /proc/asound/pcm 2>/dev/null; do sleep 1; done
fi
echo "Pi capture inputs:"
grep -w capture /proc/asound/pcm
cat /proc/asound/cards

since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
"${compose[@]}" up -d
# Reopen PortAudio after USB hotplug and give this conversation a fresh agent session.
"${compose[@]}" restart agent user-client
"${compose[@]}" ps --format '{{.Service}}  {{.Status}}' agent user-client audio-bridge bridge
echo "Wait for 'first audio frame sent' in the status below, then speak. Ctrl+C ends the conversation."
trap '"${compose[@]}" stop dispatcher agent user-client' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
"${compose[@]}" logs --no-color --since "$since" -f user-client agent audio-bridge |
    grep --line-buffered -iE 'waiting for microphone|starting microphone device|microphone stream active|first audio frame sent|audio heartbeat|mic_muted=|No input device|service loop error|Starting GPT-Live|RoomIO linked|registered worker|gesture=|First audio frame from|paplay stderr|paplay pipe broken|"level": "ERROR"' |
    sed -u -E 's/sk-[[:alnum:]_-]+/[redacted]/g; s/eyJ[[:alnum:]_.-]+/[redacted]/g; s/", "level":.*$//; s/\{"message": "//'
