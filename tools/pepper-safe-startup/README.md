# Pepper boot workaround

Pepper runs `safe-startup-onboard.safestartup` once when NAOqi starts. The
[manifest](package/manifest.xml) registers the service with `autorun="true"`.
The [Python 2.7 script](package/safe_startup_onboard.py) runs on Pepper and
connects to NAOqi on localhost. The Pi can be offline during boot.

The script mutes the speakers, asks ALMotion to disable the diagnosis effect,
and requests the Autonomous Life state `disabled`. It reads the state back and
retries up to ten times until it sees `disabled`. It also disables autonomous
blinking, background movement, basic awareness, listening movement, and speaking
movement. It then asks Pepper to wake up and move to `StandInit` at speed 0.6,
records passive and active diagnoses, waits 35 seconds, and sets the output
volume to 60. In CTU mode the Pi bridge leaves volume control to Pepper.
Audio before ALAudioDevice becomes available cannot be muted by this script.

After the routine and the 35-second wait, just before restoring volume, the
script acknowledges the exact English Error 713 back-right laser notification
once if present. An aborted routine leaves alerts visible. It logs the warning in
`/home/nao/safe_startup_onboard.log` and leaves other alerts and later
recurrences alone. This removes the notification indicator only. Check
`ALDiagnosis.getPassiveDiagnosis` before use and keep the base stationary
while the laser fault persists.

On 3 December 2026 the installed script and manifest matched this package byte
for byte. The boot log recorded a passive `LaserSensor/Right` diagnosis and an
empty active diagnosis. NAOqi rejected the Life state change with a getting-started
wizard message, but the state already read `disabled` and all five abilities
read false. The diagnosis effect still read true, Pepper remained asleep in
`Crouch`, and the volume returned to 60. The log therefore ended with a warning.
The original cause of the sensor report is unconfirmed.

## Restore a missing package

Run these Bash commands from the repository root on the lab Pi, with `zip`,
OpenSSH, and the robot's SSH key available. Adjust the address and key for
another host. Check registration first:

```bash
robot=nao@10.42.0.205
key="$HOME/.ssh/pepper"
ssh -i "$key" "$robot" 'qicli call PackageManager.hasPackage safe-startup-onboard'
```

If this returns `true`, proceed to the log check below. If it returns
`false`, build and install the package below. Supervise installation and the
next boot with space around Pepper because the service requests physical motion.
If the Pi's safe-startup watchdog is configured, stop it before testing so
its commands do not interfere with the onboard run.

```bash
(
  set -eu
  build=$(mktemp -d)
  trap 'rm -rf "$build"' EXIT
  pkg=safe-startup-onboard.pkg
  (cd tools/pepper-safe-startup/package && zip -q "$build/$pkg" manifest.xml safe_startup_onboard.py)
  stage=$(ssh -i "$key" "$robot" mktemp -d)
  scp -O -i "$key" "$build/$pkg" "$robot:$stage/"
  ssh -i "$key" "$robot" "qicli call PackageManager.install '$stage/$pkg'"
  ssh -i "$key" "$robot" 'qicli call PackageManager.hasPackage safe-startup-onboard'
)
```

Expect `true` from the last command. The manifest supplies boot registration.
The existing [deployment helper](../../robot/onboard/deploy_onboard.sh) also
replaces an installed copy and explicitly starts the service for a smoke run.

## Verify the next boot

After a supervised boot, read the newest run on Pepper:

```bash
ssh -i "$key" "$robot" 'tail -n 60 /home/nao/safe_startup_onboard.log'
```

Look for a fresh `boot run started` timestamp followed by
`safe startup complete: final state verified`. For a completion warning,
inspect the getter values for diagnosis effect, Life state, individual abilities,
wake state, posture, and volume. For `safe startup aborted`, inspect the
exception in the same log. After the startup attempt the service stays alive
and checks notifications locally every five seconds. It acknowledges only
the exact English full-charge information message marked remove-on-read.
Reconnecting the monitor never repeats the startup routine.
