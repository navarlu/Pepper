# Recover the LLM tablet app

The editable robot package lives in `robot/onboard/fel_receptionist_pkg/`.
Pepper identifies its behavior as `fel-receptionist/behavior_1`. Its HTML and
JavaScript implement the mode picker, conversation indicator, Home and volume
controls. The Choregraphe behavior opens that page and handles the bumpers.
The page shares icons and CSS with the installed CTU demo.

The Pi runs `robot/scripts/ctu_mode_controller.py` as a systemd user service.
The voice session runs in `voice-agent/src/agent_gpt_live.py`. Both sides
are needed for a working conversation.

## Build from a checkout

Run these Bash commands from the repository root. They build the LLM package
and regenerate both CTU home pages from the archived original.

```bash
set -e
archive="$PWD/archive/ctu-demo/20261203T101845Z"
build=$(mktemp -d)
mkdir "$build/ctu"
(cd "$archive" && sha256sum -c archive.sha256)
tar xzpf "$archive/ctu-demo.tar.gz" -C "$build/ctu"
(cd "$build/ctu" && sha256sum --quiet -c "$archive/robot-files.sha256")
python3 robot/onboard/ctu_menu_button.py "$build/ctu"
(cd robot/onboard/fel_receptionist_pkg && zip -qr "$build/fel-receptionist.pkg" manifest.xml behavior_1 html)
unzip -tq "$build/fel-receptionist.pkg"
```

## Restore on Pepper

Use the robot's SSH address and key. These examples use the lab Pi's settings.

```bash
robot=nao@10.42.0.205
key="$HOME/.ssh/pepper"
stage=$(ssh -i "$key" "$robot" mktemp -d)
scp -O -i "$key" "$build/fel-receptionist.pkg" "$robot:$stage/"
ssh -i "$key" "$robot" "qicli call PackageManager.install '$stage/fel-receptionist.pkg'"
ssh -i "$key" "$robot" 'qicli call ALBehaviorManager.isBehaviorInstalled fel-receptionist/behavior_1'
```

The behavior check should return `true`. If the CTU demo is installed and
matches the archived version, restore its two generated menu pages. This
replaces the installed Czech and English home pages.

```bash
app=/home/nao/.local/share/PackageManager/apps/demo_czc-10cb16
tar -C "$build/ctu" -cf - html/index.html html/html/index_enu.html |
  ssh -i "$key" "$robot" "tar -xpf - -C '$app'"
```

If the entire CTU demo is missing, package and install the full generated tree
instead. It includes the original CTU behavior, dialogs, images, and the two
updated home pages.

```bash
(cd "$build/ctu" && zip -qr "$build/demo_czc.pkg" .)
scp -O -i "$key" "$build/demo_czc.pkg" "$robot:$stage/"
ssh -i "$key" "$robot" "qicli call PackageManager.install '$stage/demo_czc.pkg'"
```

## Restore the Pi controller

Configure the Pi microphone, project `.env`, Docker, and NAOqi SDK as described
in the [project README](../../README.md). On a replacement Pi, adjust the
checkout and SDK paths in `robot/scripts/pepper-ctu-mode.service` and the
Compose SDK mounts to match that machine. The SSH private key and API
credentials must be provisioned separately.

```bash
touch .ctu-menu-enabled
docker compose --env-file .env -f docker/docker-compose.yml up -d --build livekit orchestrator bridge
docker compose --env-file .env -f docker/docker-compose.yml build agent user-client audio-bridge dispatcher
docker compose --env-file .env -f docker/docker-compose.yml restart bridge
systemctl --user enable --now "$PWD/robot/scripts/pepper-ctu-mode.service"
loginctl enable-linger "$USER"
```

Open the CTU home page on Pepper. Tap **LLM**, select a mode, and wait for the
circle to pulse. **End** returns to the picker. **Home** or a front bumper
returns to CTU. Inspect controller startup with
`journalctl --user -u pepper-ctu-mode.service -f`.
