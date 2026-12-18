# Recover the CTU demo and LLM tablet app

The current Czech and English CTU menus, presentations, dialogs, Choregraphe
behaviors, animations, and media live in [ctu_demo_pkg](ctu_demo_pkg/).
Edit the Czech home page in `html/index.html` and the English page in
`html/html/index_enu.html` inside that directory. The CTU behavior ID is
`demo_czc-10cb16/behavior_1`. The original pre-LLM backup remains under
`archive/ctu-demo/` for historical recovery.

The editable LLM package lives in `robot/onboard/fel_receptionist_pkg/`.
Pepper identifies its behavior as `fel-receptionist/behavior_1`. Its HTML and
JavaScript implement the mode picker, conversation indicator, Home and volume
controls. The receptionist behavior switches focus to CTU on either front
bumper. The CTU Show App box reloads the home page on either front bumper
and when CTU gains focus. This recovers from the bubbles screen replacing
the page between default behavior startup and Autonomous Life taking focus.
The page shares icons and CSS with the installed CTU demo.

Startup, bumper handling, CTU pages and notification cleanup run on Pepper
without the Pi. The LLM picker is also local. Voice sessions need the Pi.

The Pi runs `robot/scripts/ctu_mode_controller.py` as a systemd user service.
The voice session runs in `voice-agent/src/agent_gpt_live.py`. Both sides
are needed for a working conversation.

## Build from a checkout

Run from the repository root on a machine with Bash, `zip`, and `unzip`.
The build reads both package source directories directly.

```bash
build=$(mktemp -d)
./robot/onboard/build_tablet_packages.sh "$build"
```

## Restore on a reset Pepper

Restore network and SSH access first. Use a compatible NAOqi installation
(the lab robot runs 2.5.3.3) with the Czech and English speech resources
installed for the spoken modes. If the robot's SSH host key changed during
reset, verify its new identity before connecting.

The following Bash commands install both packages on a robot missing the apps.
Set the address and SSH key for the recovered robot. Each PackageManager
installation and each behavior check should return `true`.

```bash
set -e
robot=nao@10.42.0.205
key="$HOME/.ssh/pepper"
stage=$(ssh -i "$key" "$robot" mktemp -d)
scp -O -i "$key" "$build/demo_czc-10cb16.pkg" "$build/fel-receptionist.pkg" "$robot:$stage/"
for pkg in fel-receptionist demo_czc-10cb16; do
    ssh -i "$key" "$robot" "qicli call PackageManager.install '$stage/$pkg.pkg'" | grep -Fx true
    ssh -i "$key" "$robot" "qicli call ALBehaviorManager.isBehaviorInstalled '$pkg/behavior_1'" | grep -Fx true
done
```

With Autonomous Life running, select the restored CTU menu:

```bash
ssh -i "$key" "$robot" 'qicli call ALAutonomousLife.switchFocus demo_czc-10cb16/behavior_1'
```

Check the Czech and English home pages, select the language button, then open
a presentation or performance. The LLM button uses the Pi setup below.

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
