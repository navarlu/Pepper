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

if [[ -f .ctu-menu-enabled ]]; then
    systemctl --user is-active --quiet pepper-ctu-mode.service || {
        echo "Pepper menu controller is offline." >&2
        exit 1
    }
    robot_host=$(sed -nE 's#^PEPPER_QI_URL=tcp://([^:]+):[0-9]+$#\1#p' .env)
    robot=(ssh -i "$HOME/.ssh/pepper" -o BatchMode=yes -o StrictHostKeyChecking=yes "nao@${robot_host:?missing Pepper address}")
    activity=fel-receptionist/behavior_1
    receptionist_has_focus() {
        local focused
        focused=$("${robot[@]}" qicli call ALAutonomousLife.focusedActivity | tail -n 1) || return 1
        [[ $focused == \"$activity\" ]]
    }
    return_to_menu() {
        if receptionist_has_focus; then
            "${robot[@]}" qicli call ALAutonomousLife.switchFocus demo_czc-10cb16/behavior_1
        fi
    }
    trap return_to_menu EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    "${robot[@]}" qicli call ALAutonomousLife.switchFocus "$activity"
    echo "Receptionist selected. Press either front bumper or Ctrl+C to return to the CTU menu."
    while receptionist_has_focus; do sleep 1; done
    exit 0
fi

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
