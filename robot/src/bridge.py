#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import print_function

import os
import socket
import subprocess
import sys
import time
import threading
import json

from urllib.parse import quote, unquote, urlparse, parse_qs
try:
    from BaseHTTPServer import BaseHTTPRequestHandler, HTTPServer
except Exception:
    from http.server import BaseHTTPRequestHandler, HTTPServer
try:
    from SocketServer import ThreadingMixIn
except Exception:
    from socketserver import ThreadingMixIn


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    """Threaded HTTP server so one blocking request (e.g. a sync
    /animation/<name>?wait=1 stuck on a looping behavior) can't freeze the
    whole control plane — POST /behaviors/stop must stay reachable."""
    daemon_threads = True
try:
    from Queue import Queue, Empty, Full
except Exception:
    from queue import Queue, Empty, Full

from config import (
    REPO_ROOT,
    ANIMATIONS_FILE,
    BRIDGE_BIND_HOST,
    BRIDGE_AUDIO_SERVICE_TIMEOUT_SEC,
    BRIDGE_LOG_TABLET_HTTP,
    BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC,
    BRIDGE_URL,
    HEAD_LOCK_ENABLED,
    HEAD_LOCK_PITCH_RAD,
    HEAD_LOCK_SPEED,
    HEAD_LOCK_YAW_RAD,
    SLEEP_HEAD_PITCH_RAD,
    SLEEP_HEAD_SPEED,
    WAKE_HEAD_PITCH_RAD,
    WAKE_HEAD_SPEED,
    LIFE_AUTONOMOUS_BLINKING,
    LIFE_BACKGROUND_MOVEMENT,
    LIFE_BASIC_AWARENESS,
    LIFE_LISTENING_MOVEMENT,
    LIFE_SPEAKING_MOVEMENT,
    PEPPER_APPS_DIR,
    PEPPER_OUTPUT_VOLUME,
    PEPPER_QI_URL,
    PEPPER_SSH_HOST,
    PEPPER_SSH_PASSWORD,
    PEPPER_SSH_USER,
    PEPPER_STREAM_RATE,
    STATE_FILE,
    TABLET_DEFAULT_ALIGN,
    TABLET_DEFAULT_BG,
    TABLET_DEFAULT_FG,
    TABLET_DEFAULT_SIZE,
    TABLET_DEBUG_MAX_LINES,
    TABLET_DEBUG_MIN_INTERVAL_AUDIO,
    TABLET_CHAT_HISTORY_HTML_TEMPLATE,
    TABLET_INLINE_HTML_TEMPLATE,
    TABLET_REPORTER_QUEUE_SIZE,
    TABLET_SPLIT_CHAT_HTML_TEMPLATE,
    TOUCH_AUTONOMOUS_LIFE,
)
from utils import (
    capture_camera_snapshot,
    connect_session,
    load_animations_map,
    normalize_output_volume,
    resolve_animation_name,
    to_text,
    wait_for_service,
)

CTU_MENU = os.path.isfile(os.path.join(REPO_ROOT, ".ctu-menu-enabled"))
RECEPTIONIST_ACTIVITY = "fel-receptionist/behavior_1"

AUTONOMOUS_LIFE_ABILITIES = (
    "AutonomousBlinking",
    "BackgroundMovement",
    "BasicAwareness",
    "ListeningMovement",
    "SpeakingMovement",
)

# Suffix used by the per-call animation-sound override (?sound=off). Distinct
# from the ".muted" suffix used by the manual session-wide tool
# (mute_animation_sounds.py, kept on `main`) so the two
# mechanisms can never rename each other's files.
_SOUND_MUTE_SUFFIX = ".tmpmuted"
# Suffix the session-wide tool uses; ?sound=on temporarily lifts it too.
_SESSION_MUTE_SUFFIX = ".muted"


def _ssh_pepper(remote_cmd, timeout=10.0):
    """Run one shell command on the robot; returns (rc, stdout, stderr)."""
    cmd = [
        "sshpass", "-p", PEPPER_SSH_PASSWORD,
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
        "-o", "ConnectTimeout=5",
        "%s@%s" % (PEPPER_SSH_USER, PEPPER_SSH_HOST),
        remote_cmd,
    ]
    result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    return result.returncode, to_text(result.stdout), to_text(result.stderr)


def _force_behavior_sounds(behavior_path, want_sound):
    """Put one behavior's sound files into the requested audible state for
    a single animation call — independent of the current on-disk state.

    Animation sounds are played by ALSoundFilesPlayer straight from files
    inside the behavior package (e.g. Sneeze/sneeze6.ogg) through its own
    ephemeral PulseAudio stream — no NAOqi volume API covers it, and the
    device master volume also kills the ssh+paplay TTS stream. Renaming the
    files is the only per-call control that leaves TTS untouched.

    want_sound=False: rename active *.ogg/*.wav/*.mp3 to *.tmpmuted.
    want_sound=True:  restore any *.muted (session-wide tool) and *.tmpmuted
                      files back to their playable names.

    The rename doubles as the state check: if nothing matched, the behavior
    was already in the requested state. Returns a zero-arg undo callable
    that restores the previous on-disk state (so a session-wide mute stays
    a session-wide mute after a ?sound=on call), or None if nothing changed.
    """
    behavior_dir = "%s/%s" % (PEPPER_APPS_DIR, behavior_path)
    if want_sound:
        remote = (
            'find "' + behavior_dir + '" -type f -iname "*' + _SESSION_MUTE_SUFFIX + '" '
            '! -iname "*' + _SOUND_MUTE_SUFFIX + '" '
            '-exec sh -c \'mv "$1" "${1%' + _SESSION_MUTE_SUFFIX + '}" && '
            'echo "' + _SESSION_MUTE_SUFFIX + ':${1%' + _SESSION_MUTE_SUFFIX + '}"\' _ {} \\; ; '
            'find "' + behavior_dir + '" -type f -iname "*' + _SOUND_MUTE_SUFFIX + '" '
            '-exec sh -c \'mv "$1" "${1%' + _SOUND_MUTE_SUFFIX + '}" && '
            'echo "' + _SOUND_MUTE_SUFFIX + ':${1%' + _SOUND_MUTE_SUFFIX + '}"\' _ {} \\;'
        )
    else:
        remote = (
            'find "' + behavior_dir + '" -type f '
            '\\( -iname "*.ogg" -o -iname "*.wav" -o -iname "*.mp3" \\) '
            '-exec sh -c \'mv "$1" "$1' + _SOUND_MUTE_SUFFIX + '" && '
            'echo "' + _SOUND_MUTE_SUFFIX + ':$1"\' _ {} \\;'
        )
    try:
        rc, out, err = _ssh_pepper(remote)
    except Exception as exc:
        print("[animation] sound override ssh error:", to_text(exc))
        return None
    if rc != 0:
        print("[animation] sound override failed rc=%d stderr=%s" % (rc, err[:200]))
    # Lines are "<suffix>:<original playable path>" for every renamed file.
    changed = []
    for line in out.splitlines():
        if ":" in line:
            suffix, path = line.split(":", 1)
            changed.append((suffix, path))
    if not changed:
        print("[animation] sounds already %s for %s" % (
            "audible" if want_sound else "silent", behavior_path,
        ))
        return None
    print("[animation] forced sounds %s for %s (%d file(s))" % (
        "on" if want_sound else "off", behavior_path, len(changed),
    ))

    def undo():
        commands = []
        for suffix, path in changed:
            if want_sound:
                # We made it audible; put the mute suffix back.
                commands.append('mv "%s" "%s%s"' % (path, path, suffix))
            else:
                # We muted it; restore the playable name.
                commands.append('mv "%s%s" "%s"' % (path, suffix, path))
        try:
            rc2, _, err2 = _ssh_pepper(" ; ".join(commands))
            if rc2 == 0:
                print("[animation] sound state restored for %s (%d file(s))"
                      % (behavior_path, len(changed)))
            else:
                print("[animation] sound state restore FAILED for %s rc=%d stderr=%s"
                      % (behavior_path, rc2, err2[:200]))
        except Exception as undo_exc:
            print("[animation] sound state restore error:", to_text(undo_exc))

    return undo

# Minimal zzz page pushed to the tablet at bridge startup so NAOqi's default
# app can't claim the screen before tablet_server.py posts its first render.
# Visual style matches tablet_server.py's .sleeping class so users don't see
# a different-looking page flash before the real one arrives.
_BOOT_ZZZ_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
    "<style>html,body{margin:0;height:100%;background:#f0eef9;color:#4b3f7a;"
    "font-family:-apple-system,'Segoe UI',Roboto,sans-serif;"
    "display:flex;flex-direction:column;justify-content:center;align-items:center;"
    "text-align:center;padding:40px 28px;}"
    ".zzz{font-size:120px;font-weight:800;letter-spacing:.05em;line-height:1;"
    "margin-bottom:18px;color:#7a6cb8;}"
    ".msg{font-size:38px;font-weight:700;margin-bottom:8px;}"
    ".sub{font-size:22px;color:#7d75a3;font-style:italic;}"
    "</style></head><body>"
    "<div class='zzz'>z z z</div>"
    "<div class='msg'>Pepper is sleeping</div>"
    "<div class='sub'>Please do not disturb &mdash; I'll wake up soon.</div>"
    "</body></html>"
)
_BOOT_ZZZ_DATA_URL = "data:text/html;charset=utf-8," + quote(_BOOT_ZZZ_HTML.encode("utf-8"))


class TabletDebugReporter(object):
    """Background publisher that renders HTML payloads on Pepper's tablet.

    Producers call `publish(...)` or `publish_payload(...)`; a worker
    thread drains a bounded queue and calls `ALTabletService.showWebview`
    with a `data:text/html` URL built from one of the templates in
    `config.py` (inline text, split-chat debug view, chat history).
    Rate-limited via `TABLET_DEBUG_MIN_INTERVAL_AUDIO` to avoid spamming the
    tablet during audio streaming. `enabled=False` disables publishing
    entirely — used in `main()` so `tablet_server.py` owns the screen.
    """

    def __init__(self, enabled, tablet):
        self.enabled = enabled and (tablet is not None)
        self._tablet = tablet
        self._queue = Queue(maxsize=int(TABLET_REPORTER_QUEUE_SIZE))
        self._stop = threading.Event()
        self._worker = None
        self._last_sent = 0.0

    def start(self):
        if self._tablet is None or self._worker is not None:
            return
        self._worker = threading.Thread(target=self._run, name="tablet-debug-audio")
        self._worker.daemon = True
        self._worker.start()

    def stop(self):
        if not self.enabled:
            return
        self._stop.set()
        if self._worker is not None:
            self._worker.join(1.0)
            self._worker = None

    def publish(self, title, body="", force=False):
        """Enqueue a simple centered-text screen (title + optional body).

        Drops old entries to make room if the queue is full. Respects
        `TABLET_DEBUG_MIN_INTERVAL_AUDIO` unless `force=True`.
        """
        if not self.enabled:
            return
        now = time.time()
        if (not force) and (now - self._last_sent) < TABLET_DEBUG_MIN_INTERVAL_AUDIO:
            return
        self._last_sent = now
        text = title.strip()
        if body.strip():
            text = text + "\n" + body.strip()
        payload = {
            "text": text,
            "size": int(TABLET_DEFAULT_SIZE),
            "bg": TABLET_DEFAULT_BG,
            "fg": TABLET_DEFAULT_FG,
            "align": TABLET_DEFAULT_ALIGN,
        }
        try:
            self._queue.put_nowait(payload)
        except Full:
            try:
                self._queue.get_nowait()
            except Empty:
                pass
            try:
                self._queue.put_nowait(payload)
            except Full:
                pass
    
    def publish_payload(self, payload, force=False):
        """Enqueue a raw payload dict — used by the `/tablet/text_inline`
        HTTP route so callers can drive the split-chat and chat-history
        views directly. The payload `ui` key selects the template
        rendered by `_post`.
        """
        if not self.enabled or self._tablet is None:
            return
        now = time.time()
        if (not force) and (now - self._last_sent) < TABLET_DEBUG_MIN_INTERVAL_AUDIO:
            return
        self._last_sent = now
        try:
            self._queue.put_nowait(payload)
        except Full:
            try:
                self._queue.get_nowait()
            except Empty:
                pass
            try:
                self._queue.put_nowait(payload)
            except Full:
                pass

    def _post(self, payload):
        def _esc(u):
            return (
                u.replace(u"&", u"&amp;")
                .replace(u"<", u"&lt;")
                .replace(u">", u"&gt;")
            )

        ui_mode = to_text(payload.get("ui", u""))
        if ui_mode == "split_chat_debug":
            user_text = to_text(payload.get("user_text", u""))
            pepper_text = to_text(payload.get("pepper_text", u""))
            debug_lines = payload.get("debug_lines", []) or []
            if not isinstance(debug_lines, list):
                debug_lines = [to_text(debug_lines)]
            life_state = to_text(payload.get("life_state", u"unknown"))
            active_animation = to_text(payload.get("active_animation", u""))
            session_state = to_text(payload.get("session_state", u""))
            idle_countdown = to_text(payload.get("idle_countdown", u""))
            life_abilities = payload.get("life_abilities", {}) or {}
            if not isinstance(life_abilities, dict):
                life_abilities = {}
            abilities_line = u", ".join(
                u"{}={}".format(
                    to_text(k),
                    u"on" if bool(v) else u"off",
                )
                for k, v in life_abilities.items()
            )
            if active_animation:
                status_line = u"Life: {} | Anim: {}".format(_esc(life_state), _esc(active_animation))
            else:
                status_line = u"Life: {}".format(_esc(life_state))
            if session_state:
                status_line += u" | Session: {}".format(_esc(session_state))
            if idle_countdown:
                status_line += u" | Idle: {}".format(_esc(idle_countdown))

            debug_html = u"".join(
                u"<div class='dbg-line'>{}</div>".format(_esc(to_text(line)))
                for line in debug_lines[-int(TABLET_DEBUG_MAX_LINES):]
            )
            html = TABLET_SPLIT_CHAT_HTML_TEMPLATE.format(
                status_line=status_line,
                abilities_line=_esc(abilities_line),
                debug_html=debug_html or u"<div class='dbg-line'>waiting for events...</div>",
                user_text=_esc(user_text or u"..."),
                pepper_text=_esc(pepper_text or u"..."),
            )
            data_url = "data:text/html;charset=utf-8," + quote(
                html.encode("utf-8")
            )
            self._tablet.showWebview(data_url)
            return

        if ui_mode == "chat_history":
            items = payload.get("transcript_items") or []
            if not isinstance(items, list):
                items = []
            session_state = to_text(payload.get("session_state", u"idle"))
            pill_cls = "active" if session_state == "active" else (
                "warm" if session_state == "warm" else "idle"
            )
            session_pill = u'<div class="pill {cls}">{state}</div>'.format(
                cls=pill_cls, state=_esc(session_state.capitalize()),
            )
            if not items:
                bubbles_html = u'<div class="empty">No conversation yet.</div>'
            else:
                parts = []
                for item in items:
                    kind = to_text(item.get("kind", u"message") if isinstance(item, dict) else u"message")
                    if kind == "session":
                        text_val = to_text(item.get("text", u"Session update") if isinstance(item, dict) else u"")
                        parts.append(
                            u'<div class="bubble system"><div class="session-divider">'
                            u'<div class="session-chip">{t}</div>'
                            u'</div></div>'.format(t=_esc(text_val))
                        )
                        continue
                    speaker = to_text(item.get("speaker", u"") if isinstance(item, dict) else u"")
                    text_val = to_text(item.get("text", u"") if isinstance(item, dict) else u"")
                    is_pepper = speaker == "Pepper" or kind == "tool"
                    bubble_cls = "pepper" if is_pepper else "user"
                    tool_cls = " tool-bubble" if kind == "tool" else ""
                    parts.append(
                        u'<div class="bubble {bc}{tc}">'
                        u'<div class="speaker">{sp}</div>'
                        u'<div class="body-text">{tx}</div>'
                        u'</div>'.format(
                            bc=bubble_cls, tc=tool_cls,
                            sp=_esc(speaker), tx=_esc(text_val),
                        )
                    )
                bubbles_html = u"".join(parts)
            html = TABLET_CHAT_HISTORY_HTML_TEMPLATE.format(
                session_pill=session_pill,
                bubbles_html=bubbles_html,
            )
            data_url = "data:text/html;charset=utf-8," + quote(
                html.encode("utf-8")
            )
            self._tablet.showWebview(data_url)
            return

        text = to_text(payload.get("text", u""))
        fg = to_text(payload.get("fg", u"#FFFFFF"))
        bg = to_text(payload.get("bg", u"#000000"))
        align = to_text(payload.get("align", u"center"))
        size = int(payload.get("size", 56))

        html = TABLET_INLINE_HTML_TEMPLATE.format(
            bg=bg, fg=fg, size=size, align=align, txt=_esc(text)
        )
        data_url = "data:text/html;charset=utf-8," + quote(
            html.encode("utf-8")
        )
        self._tablet.showWebview(data_url)

    def _run(self):
        while not self._stop.is_set():
            try:
                payload = self._queue.get(True, 0.2)
            except Empty:
                continue
            try:
                self._post(payload)
            except Exception:
                pass


class LedEffectManager(object):
    """Background thread that continuously asserts the preferred LED
    state so the NAOqi mood/awareness painters (active during the
    interactive life state) can't hold the eyes pink or paint the
    "I'm listening" blue circling animation.

    Policy on Pepper:
      - Eyes: solid white (AutonomousBlinking still produces natural
        blinks because it interrupts the LED intensity briefly between
        our paints — we don't fight that).
      - Ears, chest, shoulders: always off in every mode.

    Modes:
      - "idle"         eyes solid white at ~6 Hz, others forced off
      - "search_pulse" dim-blue <-> bright-blue eye loop (~0.5 s each),
                       others forced off
      - "off"          everything off at ~20 Hz
    """

    EYE_GROUP = "FaceLeds"
    # Non-eye LED groups that we always force off. EarLeds is intentionally
    # excluded — the autonomous ear-cycling painter outruns any reasonable
    # off-tick we tried (tested up to 20 Hz), and the visual was no better
    # than just letting it animate. Listed individually because BrainLeds/
    # FeetLeds are NAO-only and raise on Pepper firmware.
    SILENT_GROUPS = ("ChestLeds", "ShoulderLeds", "BrainLeds", "FeetLeds")
    OFF_GROUP_ALL = "AllLeds"
    IDLE_COLOR = 0x00FFFFFF
    PULSE_DIM = 0x00001133
    PULSE_BRIGHT = 0x0040A0FF
    # Short fade so NAOqi's awareness painter can't slip a blue tint
    # in during a long fade window. 0.0 = instant set.
    IDLE_FADE = 0.0
    # ~6.7 Hz — tight enough to beat the BasicAwareness eye repaint
    # without masking AutonomousBlinking's brief dark blink frame.
    IDLE_TICK = 0.15
    PULSE_FADE = 0.5
    OFF_TICK = 0.05
    VALID_MODES = ("idle", "search_pulse", "off")

    def __init__(self, leds):
        self._leds = leds
        self._mode = "idle"
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker = None

    def start(self):
        if self._leds is None or self._worker is not None:
            return
        self._worker = threading.Thread(target=self._run, name="led-effects")
        self._worker.daemon = True
        self._worker.start()
        print("[leds] effect manager started mode={}".format(self._mode))

    def stop(self):
        self._stop.set()
        if self._worker is not None:
            self._worker.join(timeout=2.0)
            self._worker = None
        if self._leds is not None:
            try:
                self._leds.reset(self.EYE_GROUP)
            except Exception as exc:
                print("[leds] reset on stop warning:", to_text(exc))

    def set_mode(self, mode):
        mode = to_text(mode).strip().lower()
        if mode not in self.VALID_MODES:
            raise ValueError("unknown mode: {} (valid: {})".format(mode, self.VALID_MODES))
        with self._lock:
            prev = self._mode
            self._mode = mode
        if prev != mode:
            print("[leds] mode {} -> {}".format(prev, mode))

    def get_mode(self):
        with self._lock:
            return self._mode

    def _silence_non_eye_groups(self):
        # Force every non-eye LED group off. Wrapped per-group because some
        # group names are NAO-only and raise on Pepper — we don't want one
        # missing group to abort the entire tick.
        for group in self.SILENT_GROUPS:
            try:
                self._leds.off(group)
            except Exception:
                pass

    # region: led_worker_loop
    def _run(self):
        pulse_phase = 0
        while not self._stop.is_set():
            mode = self.get_mode()
            try:
                if mode == "idle":
                    self._leds.fadeRGB(self.EYE_GROUP, self.IDLE_COLOR, self.IDLE_FADE)
                    self._silence_non_eye_groups()
                    if self._stop.wait(self.IDLE_TICK):
                        break
                elif mode == "search_pulse":
                    color = self.PULSE_BRIGHT if pulse_phase else self.PULSE_DIM
                    pulse_phase ^= 1
                    self._leds.fadeRGB(self.EYE_GROUP, color, self.PULSE_FADE)
                    self._silence_non_eye_groups()
                elif mode == "off":
                    self._leds.off(self.OFF_GROUP_ALL)
                    if self._stop.wait(self.OFF_TICK):
                        break
                else:
                    if self._stop.wait(0.2):
                        break
            except Exception as exc:
                print("[leds] tick failed mode={} err={}".format(mode, to_text(exc)))
                if self._stop.wait(0.5):
                    break
    # endregion


class TabletOverlayHttpServer(threading.Thread):
    """HTTP front door for every non-audio action the bridge exposes.

    Runs in its own thread so the TCP audio loop in `main()` never
    blocks on HTTP. Routes:
      - GET  /health                 — liveness probe
      - POST /animation/<name>       — resolve + run a NAOqi behavior
                                       asynchronously (acks 200 immediately)
      - POST /tablet/text_inline     — render a tablet screen via
                                       `TabletDebugReporter`
      - POST /tablet/url             — navigate the tablet to an arbitrary
                                       URL (used by `tablet_server.py`)
      - POST /leds/state             — set the eye-LED mode on the
                                       `LedEffectManager`
      - GET  /life/state             — read autonomous-life state and
                                       ability flags
      - POST /audio/volume           — adjust `ALAudioDevice` output volume
      - POST /camera/snapshot        — capture one JPEG from the top
                                       camera (optionally pausing awareness)
      - POST /motion/head_lock       — park the head at (yaw, pitch) and
                                       pause ALBasicAwareness; or resume
      - POST /motion/sleep           — between-session sleep: abilities off,
                                       head down, LEDs off (driven by tablet)
      - POST /motion/wake            — between-session wake: abilities on,
                                       head neutral, LEDs idle (driven by tablet)
      - POST /motion/recording       — stillness profile for the animation-
                                       recording rig: all movement abilities off
      - POST /motion/posture         — blocking ALRobotPosture.goToPosture
                                       (neutral-pose reset between clips)
      - GET  /notifications          — list active ALNotificationManager
                                       entries (shoulder/chest red blink)
      - POST /notifications/clear    — remove every active notification —
                                       the only way to silence shoulder/
                                       chest system-LED indicators

    All service proxies are optional — the server degrades cleanly
    (503 / 500) if a service was not available at startup.
    """

    def __init__(
        self,
        bridge_url,
        tablet_reporter,
        behavior_manager,
        animation_player,
        life_service,
        animations_map,
        audio_player=None,
        tts=None,
        audio_device=None,
        tablet_service=None,
        led_manager=None,
        video_device=None,
        awareness=None,
        motion=None,
        notification_manager=None,
        posture=None,
    ):
        super(TabletOverlayHttpServer, self).__init__()
        self.daemon = True
        self._tablet = tablet_reporter
        self._bm = behavior_manager
        self._anim = animation_player
        self._life = life_service
        self._animations_map = animations_map
        self._audio_player = audio_player
        self._tts = tts
        self._audio_device = audio_device
        self._tablet_service = tablet_service
        self._led_manager = led_manager
        self._video_device = video_device
        self._awareness = awareness
        self._motion = motion
        self._notifications = notification_manager
        self._posture = posture
        self._server = None
        parsed = urlparse(bridge_url or "")
        host = parsed.hostname or BRIDGE_BIND_HOST or "127.0.0.1"
        if host in ("127.0.0.1", "localhost") and BRIDGE_BIND_HOST == "0.0.0.0":
            host = BRIDGE_BIND_HOST
        port = parsed.port or 5000
        self._bind = (host, port)

    def run(self):
        server_self = self
        camera_lock = threading.Lock()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _is_disconnect_error(self, exc):
                err = getattr(exc, "errno", None)
                return err in (32, 104)  # EPIPE, ECONNRESET

            def _write_json(self, status_code, payload):
                try:
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return True
                except socket.error as exc:
                    if self._is_disconnect_error(exc):
                        return False
                    return False
                except Exception:
                    return False

            def handle_one_request(self):
                try:
                    BaseHTTPRequestHandler.handle_one_request(self)
                except socket.error as exc:
                    # Python2 can raise from internal flush() on client timeout/disconnect.
                    if self._is_disconnect_error(exc):
                        return
                    raise

            def finish(self):
                try:
                    BaseHTTPRequestHandler.finish(self)
                except socket.error as exc:
                    # Client disconnected before response flush; ignore noisy traceback.
                    if self._is_disconnect_error(exc):
                        return
                    raise

            def _write_bytes(self, status_code, content_type, body):
                try:
                    self.send_response(status_code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                    return True
                except socket.error as exc:
                    if self._is_disconnect_error(exc):
                        return False
                    return False
                except Exception:
                    return False

            def do_POST(self):
                path_only = self.path.split("?", 1)[0]
                tablet = server_self._tablet
                bm = server_self._bm
                anim = server_self._anim
                life = server_self._life
                animations_map = server_self._animations_map
                audio_player = server_self._audio_player
                tts = server_self._tts
                audio_device = server_self._audio_device
                tablet_service = server_self._tablet_service
                led_manager = server_self._led_manager
                video_device = server_self._video_device
                awareness = server_self._awareness
                motion = server_self._motion
                if CTU_MENU:
                    if path_only in ("/tablet/url", "/tablet/text_inline"):
                        self._write_json(409, {"ok": False, "error": "native LLM page owns the tablet"})
                        return
                    try:
                        focused = life and life.focusedActivity()
                    except Exception:
                        focused = None
                    if focused != RECEPTIONIST_ACTIVITY:
                        self._write_json(409, {"ok": False, "error": "CTU menu owns the robot"})
                        return
                    if path_only in ("/behaviors/stop", "/motion/sleep", "/motion/wake", "/motion/recording"):
                        self._write_json(409, {"ok": False, "error": "operation would interrupt the focused activity"})
                        return
                if path_only == "/camera/snapshot":
                    if video_device is None:
                        self._write_json(503, {"ok": False, "error": "video device unavailable"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else "{}"
                    try:
                        payload = json.loads(raw) if raw else {}
                        if not isinstance(payload, dict):
                            payload = {}
                    except Exception:
                        payload = {}
                    pause_awareness = bool(payload.get("pause_awareness", True))
                    t0 = time.time()
                    # Serialize camera access — ALVideoDevice ring buffer gets
                    # unhappy with concurrent subscribeCamera calls from the
                    # same client name.
                    acquired = camera_lock.acquire(False)
                    if not acquired:
                        self._write_json(429, {"ok": False, "error": "camera busy"})
                        return
                    try:
                        jpeg = capture_camera_snapshot(
                            video_device,
                            awareness=awareness if pause_awareness else None,
                            pause_awareness=pause_awareness,
                        )
                        took_ms = int((time.time() - t0) * 1000)
                        print("[camera] snapshot ok bytes=%d took=%dms pause=%s"
                              % (len(jpeg), took_ms, pause_awareness))
                        self._write_bytes(200, "image/jpeg", jpeg)
                    except Exception as exc:
                        print("[camera] snapshot failed:", to_text(exc))
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                    finally:
                        camera_lock.release()
                    return

                if path_only == "/leds/state":
                    if led_manager is None:
                        self._write_json(503, {"ok": False, "error": "led manager unavailable"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else "{}"
                    try:
                        payload = json.loads(raw)
                        mode = to_text(payload.get("mode", u"")).strip()
                    except Exception:
                        self._write_json(400, {"ok": False, "error": "invalid json"})
                        return
                    if not mode:
                        self._write_json(400, {"ok": False, "error": "missing mode"})
                        return
                    try:
                        led_manager.set_mode(mode)
                        self._write_json(200, {"ok": True, "mode": led_manager.get_mode()})
                    except ValueError as exc:
                        self._write_json(400, {"ok": False, "error": to_text(exc)})
                    except Exception as exc:
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                    return

                if path_only == "/motion/head_lock":
                    # Park the head + pause autonomous head tracking, or
                    # release back to free look-around. Body sway, blinking,
                    # speaking gestures and explicit /animation/* calls are
                    # untouched — this only stops ALBasicAwareness from
                    # turning the head toward faces/sound.
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else "{}"
                    try:
                        payload = json.loads(raw) if raw else {}
                        if not isinstance(payload, dict):
                            payload = {}
                    except Exception:
                        self._write_json(400, {"ok": False, "error": "invalid json"})
                        return
                    lock = bool(payload.get("lock", True))
                    if not HEAD_LOCK_ENABLED:
                        # Disabled via config: acknowledge the call so
                        # callers (voice-agent session start) keep working,
                        # but never touch the head or awareness.
                        print("[head_lock] disabled via HEAD_LOCK_ENABLED — ignoring lock={}".format(lock))
                        self._write_json(200, {"ok": True, "lock": lock, "disabled": True})
                        return
                    try:
                        yaw = float(payload.get("yaw", HEAD_LOCK_YAW_RAD))
                        pitch = float(payload.get("pitch", HEAD_LOCK_PITCH_RAD))
                        speed = float(payload.get("speed", HEAD_LOCK_SPEED))
                    except Exception:
                        self._write_json(400, {"ok": False, "error": "yaw/pitch/speed must be numbers"})
                        return

                    errors = {}
                    if lock:
                        if awareness is not None:
                            try:
                                awareness.pauseAwareness()
                            except Exception as exc:
                                errors["awareness"] = to_text(exc)
                        if motion is not None:
                            try:
                                motion.setAngles(["HeadYaw", "HeadPitch"], [yaw, pitch], speed)
                            except Exception as exc:
                                errors["motion"] = to_text(exc)
                        else:
                            errors["motion"] = "motion service unavailable"
                    else:
                        # Release: resume awareness; do NOT re-setAngles so the
                        # tracker is free to drive the head again immediately.
                        if awareness is not None:
                            try:
                                awareness.resumeAwareness()
                            except Exception as exc:
                                errors["awareness"] = to_text(exc)

                    print("[head_lock] lock={} yaw={} pitch={} speed={} errors={}".format(
                        lock, yaw, pitch, speed, errors or None,
                    ))
                    status = 200 if not errors else 500
                    self._write_json(
                        status,
                        {
                            "ok": not errors,
                            "lock": lock,
                            "yaw": yaw,
                            "pitch": pitch,
                            "errors": errors or None,
                        },
                    )
                    return

                if path_only == "/notifications/clear":
                    notifications = server_self._notifications
                    if notifications is None:
                        self._write_json(503, {"ok": False, "error": "ALNotificationManager unavailable"})
                        return
                    cleared = []
                    errors = {}
                    try:
                        items = notifications.notifications() or []
                    except Exception as exc:
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                        return
                    for item in items:
                        parsed = _notification_to_dict(item)
                        nid = parsed.get("id")
                        if nid is None:
                            continue
                        try:
                            notifications.remove(int(nid))
                            cleared.append(int(nid))
                        except Exception as exc:
                            errors[str(nid)] = to_text(exc)
                    print("[notifications] cleared {} ids errors={}".format(
                        len(cleared), errors or None,
                    ))
                    self._write_json(
                        200,
                        {"ok": True, "cleared": cleared, "errors": errors or None},
                    )
                    return

                if path_only in ("/motion/sleep", "/motion/wake", "/motion/recording"):
                    action = path_only.rsplit("/", 1)[1]
                    errors = apply_pepper_state(
                        action, life=life, motion=motion, led_manager=led_manager,
                    )
                    status = 200 if not errors else 500
                    self._write_json(
                        status,
                        {
                            "ok": not errors,
                            "action": action,
                            "errors": errors or None,
                        },
                    )
                    return

                if path_only == "/motion/posture":
                    # Blocking neutral-pose reset via ALRobotPosture — used by
                    # the animation-recording rig to return to the same base
                    # pose before every clip. goToPosture only returns once
                    # the posture is reached (or NAOqi gives up), so a 200
                    # here means the robot is genuinely back at neutral.
                    posture = server_self._posture
                    if posture is None:
                        self._write_json(503, {"ok": False, "error": "ALRobotPosture unavailable"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else "{}"
                    try:
                        payload = json.loads(raw) if raw else {}
                        if not isinstance(payload, dict):
                            payload = {}
                    except Exception:
                        self._write_json(400, {"ok": False, "error": "invalid json"})
                        return
                    posture_name = to_text(payload.get("posture", u"Stand")).strip() or u"Stand"
                    try:
                        speed = float(payload.get("speed", 0.5))
                        # Optional explicit head pose applied AFTER the posture
                        # (goToPosture bakes in its own head pitch, so this is
                        # the only way to end at a custom angle). Negative
                        # pitch = head up on Pepper.
                        head_pitch = payload.get("head_pitch")
                        head_pitch = None if head_pitch is None else float(head_pitch)
                        head_yaw = float(payload.get("head_yaw", 0.0))
                        head_speed = float(payload.get("head_speed", 0.2))
                    except Exception:
                        self._write_json(400, {"ok": False, "error": "speed/head_* must be numbers"})
                        return
                    started = time.time()
                    try:
                        reached = bool(posture.goToPosture(posture_name, speed))
                        if head_pitch is not None:
                            if motion is None:
                                raise RuntimeError("head_pitch requested but ALMotion unavailable")
                            # Blocking, so a 200 still means "fully settled".
                            motion.angleInterpolationWithSpeed(
                                ["HeadYaw", "HeadPitch"],
                                [head_yaw, head_pitch],
                                head_speed,
                            )
                        elapsed_s = round(time.time() - started, 3)
                        print("[posture] goToPosture %s speed=%.2f reached=%s head_pitch=%s elapsed=%.3fs"
                              % (posture_name, speed, reached, head_pitch, elapsed_s))
                        self._write_json(
                            200,
                            {"ok": True, "posture": posture_name,
                             "reached": reached, "head_pitch": head_pitch,
                             "elapsed_s": elapsed_s},
                        )
                    except Exception as exc:
                        print("[posture] goToPosture %s failed: %s" % (posture_name, to_text(exc)))
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                    return

                if path_only == "/audio/volume":
                    if audio_device is None:
                        self._write_json(500, {"ok": False, "error": "audio device unavailable"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else "{}"
                    try:
                        payload = json.loads(raw)
                    except Exception:
                        self._write_json(400, {"ok": False, "error": "invalid json"})
                        return
                    # Accept either absolute `volume` (0..100) or relative
                    # `delta` (e.g. +20 / -20). Delta lets remote callers step
                    # the volume without first reading the current value —
                    # keeps the bridge the only owner of Pepper's volume.
                    try:
                        previous_volume = int(audio_device.getOutputVolume())
                    except Exception as exc:
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                        return
                    if payload.get("delta") is not None:
                        try:
                            delta = int(payload.get("delta"))
                        except Exception:
                            self._write_json(400, {"ok": False, "error": "delta must be an integer"})
                            return
                        requested_volume = normalize_output_volume(previous_volume + delta)
                    elif "volume" in payload:
                        try:
                            requested_volume = normalize_output_volume(payload.get("volume"))
                        except Exception:
                            self._write_json(400, {"ok": False, "error": "volume must be an integer 0-100"})
                            return
                    else:
                        self._write_json(400, {"ok": False, "error": "missing volume or delta"})
                        return
                    try:
                        audio_device.setOutputVolume(requested_volume)
                        current_volume = int(audio_device.getOutputVolume())
                        clamped = current_volume != requested_volume or (
                            payload.get("delta") is not None
                            and current_volume != previous_volume + int(payload.get("delta"))
                        )
                        print("[bridge] output volume {} -> {}".format(previous_volume, current_volume))
                        _write_runtime_state({"pepper_output_volume": current_volume})
                        self._write_json(
                            200,
                            {
                                "ok": True,
                                "previous": previous_volume,
                                "volume": current_volume,
                                "clamped": clamped,
                                "persisted": True,
                            },
                        )
                    except Exception as exc:
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                    return
                if path_only == "/behaviors/stop":
                    # Emergency stop for running behaviors — the way out when
                    # a looping animation (ThinkingLoop_*, BreathLoop_*) never
                    # returns. Served from its own thread, so it works even
                    # while a sync /animation request is stuck.
                    if bm is None:
                        self._write_json(503, {"ok": False, "error": "behavior manager unavailable"})
                        return
                    try:
                        running = list(bm.getRunningBehaviors() or [])
                    except Exception:
                        running = []
                    try:
                        bm.stopAllBehaviors()
                        print("[behaviors] stopAllBehaviors (was running: %s)" % (running or "none"))
                        self._write_json(200, {"ok": True, "stopped": running})
                    except Exception as exc:
                        print("[behaviors] stopAllBehaviors failed:", to_text(exc))
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                    return

                if path_only.startswith("/animation/"):
                    # Validate quickly, then dispatch the actual playback in a
                    # background thread and ack 200 immediately. This keeps the
                    # agent's HTTP call latency in the millisecond range so the
                    # agent's WebRTC heartbeat to the LiveKit server is
                    # never starved by Pepper's animation runtime.
                    if bm is None and anim is None:
                        self._write_json(
                            202,
                            {
                                "ok": True,
                                "queued": False,
                                "status": "pepper_unavailable",
                                "message": "Animation service unavailable; Pepper is probably offline.",
                            },
                        )
                        return
                    raw_name = path_only[len("/animation/"):]
                    name = unquote(raw_name)
                    # Optional blocking mode (?wait=1): run the behavior in the
                    # request thread and only ack once Pepper has finished the
                    # gesture, returning the measured elapsed time. Used by the
                    # animation-recording rig to trim clips to the real gesture
                    # length. The default (async) path is untouched — the live
                    # voice agent still gets its immediate 200 ack.
                    query = parse_qs(urlparse(self.path).query)
                    wait_for_completion = query.get("wait", ["0"])[0] not in (
                        "0", "", "false", "False",
                    )
                    # Optional per-call sound override, independent of the
                    # current on-disk state (the session-wide tool may have
                    # renamed sound files to *.muted):
                    #   ?sound=off (or legacy ?mute=1) — guarantee silence
                    #   ?sound=on                      — guarantee sound
                    #   absent                         — play disk state as-is
                    # Implemented by temporarily renaming the behavior's sound
                    # files via ssh (ALSoundFilesPlayer has no usable volume
                    # API and the device master volume kills ssh+paplay TTS).
                    # Previous state is restored after the gesture. Costs up
                    # to two ssh round-trips (~0.4 s each) around the gesture.
                    sound_param = query.get("sound", [None])[0]
                    if sound_param is not None:
                        sound_override = to_text(sound_param).strip().lower() in (
                            "1", "on", "true", "yes",
                        )
                    elif query.get("mute", ["0"])[0] not in ("0", "", "false", "False"):
                        sound_override = False
                    else:
                        sound_override = None
                    try:
                        installed = bm.getInstalledBehaviors()
                    except Exception as exc:
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                        return
                    behavior = resolve_animation_name(name, animations_map, installed)
                    if not behavior:
                        self._write_json(
                            404,
                            {"ok": False, "error": "unknown animation", "name": name},
                        )
                        return

                    # region: animation_background
                    def _run_animation_bg(behavior_local, name_local, sound_override_local=None):
                        try:
                            undo_sounds = None
                            if sound_override_local is not None:
                                undo_sounds = _force_behavior_sounds(
                                    behavior_local, sound_override_local,
                                )
                            if life is not None and TOUCH_AUTONOMOUS_LIFE:
                                try:
                                    state = to_text(life.getState())
                                    print("[life] state before animation:", state)
                                    if state.lower() == "disabled":
                                        print("[life] state is disabled, switching to solitary")
                                        life.setState("solitary")
                                except Exception as life_exc:
                                    print("[life] warning:", to_text(life_exc))

                            # Mute both animation-sound paths so gestures don't
                            # overlap with the streamed (ssh+paplay) TTS audio:
                            #   - ALAudioPlayer: behaviors playing sound files
                            #   - ALTextToSpeech: behaviors voicing sounds via
                            #     the TTS engine (e.g. Sneeze's "achoo")
                            # Previous volumes are saved and restored so we
                            # don't clobber an externally configured level.
                            if audio_player is not None:
                                try:
                                    audio_player.setMasterVolume(0.0)
                                    print("[animation] muted ALAudioPlayer")
                                except Exception as mute_exc:
                                    print("[animation] player mute warning:", to_text(mute_exc))
                            previous_tts_volume = None
                            if tts is not None:
                                try:
                                    previous_tts_volume = float(tts.getVolume())
                                    tts.setVolume(0.0)
                                    print("[animation] muted ALTextToSpeech (was %.2f)"
                                          % previous_tts_volume)
                                except Exception as mute_exc:
                                    print("[animation] tts mute warning:", to_text(mute_exc))

                            print("[animation] running:", behavior_local)
                            try:
                                if anim is not None and behavior_local.startswith("animations/"):
                                    fut = anim.run(behavior_local)
                                    if fut is not None:
                                        fut.value()
                                else:
                                    bm.runBehavior(behavior_local)
                                print("[animation] done:", behavior_local)
                            finally:
                                if audio_player is not None:
                                    try:
                                        audio_player.setMasterVolume(1.0)
                                        print("[animation] restored ALAudioPlayer volume")
                                    except Exception as unmute_exc:
                                        print("[animation] player unmute warning:", to_text(unmute_exc))
                                if tts is not None and previous_tts_volume is not None:
                                    try:
                                        tts.setVolume(previous_tts_volume)
                                        print("[animation] restored ALTextToSpeech volume to %.2f"
                                              % previous_tts_volume)
                                    except Exception as unmute_exc:
                                        print("[animation] tts unmute warning:", to_text(unmute_exc))
                                if undo_sounds is not None:
                                    undo_sounds()
                        except Exception as bg_exc:
                            print("[animation] failed:", name_local, to_text(bg_exc))
                            return False
                        return True
                    # endregion

                    if wait_for_completion:
                        # Blocking: run inline and time the gesture so the
                        # recorder knows exactly when Pepper is done.
                        started = time.time()
                        if not _run_animation_bg(behavior, name, sound_override):
                            self._write_json(500, {"ok": False, "name": name, "completed": False})
                            return
                        elapsed_s = round(time.time() - started, 3)
                        print("[animation] completed (sync) behavior=%s name=%s elapsed=%.3fs"
                              % (behavior, name, elapsed_s))
                        self._write_json(
                            200,
                            {"ok": True, "name": name, "behavior": behavior,
                             "queued": False, "completed": True, "elapsed_s": elapsed_s,
                             "sound": ("default" if sound_override is None
                                       else ("on" if sound_override else "off"))},
                        )
                        return

                    worker = threading.Thread(
                        target=_run_animation_bg,
                        args=(behavior, name, sound_override),
                    )
                    worker.daemon = True
                    worker.start()
                    print("[animation] queued behavior=%s name=%s" % (behavior, name))
                    self._write_json(
                        200,
                        {"ok": True, "name": name, "behavior": behavior, "queued": True},
                    )
                    return

                if path_only == "/tablet/url":
                    if tablet_service is None:
                        self._write_json(503, {"ok": False, "error": "tablet service unavailable"})
                        return
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else "{}"
                    try:
                        payload = json.loads(raw)
                        url = to_text(payload.get("url", u"")).strip()
                    except Exception:
                        self._write_json(400, {"ok": False, "error": "invalid json"})
                        return
                    if not url:
                        self._write_json(400, {"ok": False, "error": "missing url"})
                        return
                    try:
                        if not tablet_service.showWebview(url):
                            self._write_json(502, {"ok": False, "error": "tablet rejected navigation"})
                            return
                        print("[bridge] tablet navigation accepted")
                        self._write_json(200, {"ok": True, "url": url})
                    except Exception as exc:
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                    return

                if self.path != "/tablet/text_inline":
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else "{}"
                if BRIDGE_LOG_TABLET_HTTP:
                    print("[tablet_http] POST /tablet/text_inline bytes=%s" % length)
                try:
                    payload = json.loads(raw)
                    if not isinstance(payload, dict):
                        payload = {"text": to_text(payload)}
                    preview = to_text(payload.get("text", u""))[:160]
                    if not preview:
                        preview = (
                            "ui=%s user=%s pepper=%s"
                            % (
                                to_text(payload.get("ui", u"")),
                                to_text(payload.get("user_text", u""))[:60],
                                to_text(payload.get("pepper_text", u""))[:60],
                            )
                        )
                    if BRIDGE_LOG_TABLET_HTTP:
                        print("[tablet_http] payload %s" % preview)
                    payload.setdefault("size", int(TABLET_DEFAULT_SIZE))
                    payload.setdefault("bg", TABLET_DEFAULT_BG)
                    payload.setdefault("fg", TABLET_DEFAULT_FG)
                    payload.setdefault("align", TABLET_DEFAULT_ALIGN)
                    if life is not None:
                        try:
                            payload.setdefault("life_state", to_text(life.getState()))
                            payload.setdefault(
                                "life_abilities",
                                _collect_life_state(life).get("abilities", {}),
                            )
                        except Exception:
                            pass
                    tablet.publish_payload(payload, force=True)
                    self._write_json(200, {"ok": True})
                except Exception as exc:
                    print("[tablet_http] ERROR %s" % to_text(exc))
                    self._write_json(
                        500,
                        {"ok": False, "error": to_text(exc).replace('"', "'")},
                    )

            def do_GET(self):
                path_only = self.path.split("?", 1)[0]
                if path_only == "/life/state":
                    life = server_self._life
                    if life is None:
                        self._write_json(503, {"ok": False, "error": "life service unavailable"})
                        return
                    self._write_json(200, _collect_life_state(life))
                    return
                if path_only == "/notifications":
                    notifications = server_self._notifications
                    if notifications is None:
                        self._write_json(503, {"ok": False, "error": "ALNotificationManager unavailable"})
                        return
                    try:
                        items = notifications.notifications() or []
                    except Exception as exc:
                        self._write_json(500, {"ok": False, "error": to_text(exc)})
                        return
                    out = [_notification_to_dict(item) for item in items]
                    self._write_json(200, {"ok": True, "count": len(out), "notifications": out})
                    return
                if path_only != "/health":
                    self.send_response(404)
                    self.end_headers()
                    return
                # Live probe, not just a handle check — after a network drop
                # the qi proxies still exist but every call fails ("Socket is
                # not connected"), and a stale "true" here made the recording
                # rig churn through clips against a dead robot.
                pepper_connected = False
                if server_self._audio_device is not None:
                    try:
                        server_self._audio_device.getOutputVolume()
                        pepper_connected = True
                    except Exception:
                        pepper_connected = False
                self._write_json(
                    200,
                    {
                        "ok": True,
                        "service": "bridge",
                        "pepper_connected": pepper_connected,
                        "animation_available": (
                            server_self._bm is not None or server_self._anim is not None
                        ),
                    },
                )

        self._server = _ThreadingHTTPServer(self._bind, Handler)
        print("[tablet_http] listening on http://%s:%s (threaded)" % self._bind)
        self._server.serve_forever()

    def stop(self):
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:
                pass

    def update_services(
        self,
        behavior_manager=None,
        animation_player=None,
        life_service=None,
        audio_player=None,
        tts=None,
        audio_device=None,
        tablet_service=None,
        led_manager=None,
        video_device=None,
        awareness=None,
        motion=None,
        notification_manager=None,
        posture=None,
    ):
        self._bm = behavior_manager
        self._anim = animation_player
        self._life = life_service
        self._audio_player = audio_player
        self._tts = tts
        self._audio_device = audio_device
        self._tablet_service = tablet_service
        self._led_manager = led_manager
        self._video_device = video_device
        self._awareness = awareness
        self._motion = motion
        self._notifications = notification_manager
        self._posture = posture


def _read_runtime_state():
    try:
        with open(STATE_FILE, "r") as fh:
            state = json.load(fh) or {}
            return state if isinstance(state, dict) else {}
    except Exception as exc:
        print("[bridge] state read failed path={} err={}".format(STATE_FILE, to_text(exc)))
        return {}


def _notification_to_dict(item):
    """Coerce one ALNotificationManager entry to a JSON-friendly dict.

    NAOqi returns entries as AnyValue maps that surface in Python as a
    list of [key, value] pairs, e.g.
        [['id', 1], ['message', '...'], ['severity', 'error'], ['removeOnRead', False]]
    Direct dict-style access fails on those. This walks the pairs and
    coerces booleans/ints sanely so /notifications and /clear don't
    blow up on the AnyValue shape.
    """
    if isinstance(item, dict):
        return {to_text(k): item[k] for k in item}
    out = {}
    try:
        for pair in item:
            if not hasattr(pair, "__len__") or len(pair) < 2:
                continue
            key = to_text(pair[0])
            value = pair[1]
            if isinstance(value, bytes):
                value = value.decode("utf-8", "replace")
            out[key] = value
    except Exception as exc:
        return {"raw": to_text(item), "parse_error": to_text(exc)}
    return out


def _acknowledge_full_charge(manager):
    # The charger may finish long after boot. Preserve all other indicators.
    try:
        for item in manager.notifications(_async=True).value(1500) or []:
            alert = _notification_to_dict(item)
            if (alert.get("severity") == "info"
                    and alert.get("message") == "My battery is now fully charged."
                    and alert.get("removeOnRead") is True):
                nid = int(alert["id"])
                manager.remove(nid, _async=True).value(1500)
                print("[notifications] acknowledged full charge id={}".format(nid))
    except Exception as exc:
        print("[notifications] full charge check failed: {}".format(to_text(exc)))


def _safe_life_call(life, method_name):
    try:
        return getattr(life, method_name)()
    except Exception as exc:
        return {"error": to_text(exc)}


def _collect_life_state(life):
    abilities = {}
    errors = {}
    for ability in AUTONOMOUS_LIFE_ABILITIES:
        try:
            abilities[ability] = bool(life.getAutonomousAbilityEnabled(ability))
        except Exception as exc:
            abilities[ability] = None
            errors[ability] = to_text(exc)

    payload = {
        "ok": True,
        "state": _safe_life_call(life, "getState"),
        "focus": _safe_life_call(life, "getFocus"),
        "activity": _safe_life_call(life, "getActivity"),
        "abilities": abilities,
    }
    if errors:
        payload["errors"] = errors
    return payload


def _write_runtime_state(patch):
    try:
        state = _read_runtime_state()
        state.update(patch)
        state["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        parent = os.path.dirname(STATE_FILE)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(state, fh, indent=2)
        os.rename(tmp, STATE_FILE)
        try:
            os.chmod(STATE_FILE, 0o666)
        except OSError:
            pass
    except Exception as exc:
        print("[bridge] state write failed path={} err={}".format(STATE_FILE, to_text(exc)))


def _state_output_volume(default_volume):
    state = _read_runtime_state()
    if "pepper_output_volume" not in state:
        return normalize_output_volume(default_volume)
    try:
        return normalize_output_volume(state.get("pepper_output_volume"))
    except Exception as exc:
        print("[bridge] invalid pepper_output_volume in state.json err={}".format(to_text(exc)))
        return normalize_output_volume(default_volume)


# --- Pepper wake / sleep state machine ------------------------------------

# Both the HTTP endpoints (/motion/sleep, /motion/wake) and the
# ExperimentStateWatcher below route through `apply_pepper_state` so
# the side-effects (life state, ability profile, head angle, LEDs) are
# defined exactly once. Returns a dict of {component: error_msg} —
# empty dict means full success.

# "Sleep" here is a light rest pose, not a full NAOqi shutdown: life_state
# stays "solitary" in both profiles so wake is effectively instant. We only
# toggle BackgroundMovement + BasicAwareness — disabling them on sleep is
# what keeps the head pinned to SLEEP_HEAD_PITCH_RAD instead of springing
# back up. The tablet "zzz" UI is driven separately by experiment_active.
PEPPER_STATE_PROFILES = {
    "sleep": {
        "life_state": "solitary",
        "abilities": {
            "AutonomousBlinking": True,
            "BackgroundMovement": False,
            "BasicAwareness": False,
            "ListeningMovement": False,
            "SpeakingMovement": True,
        },
        "head_pitch": SLEEP_HEAD_PITCH_RAD,
        "head_speed": SLEEP_HEAD_SPEED,
        "led_mode": "off",
    },
    "wake": {
        "life_state": "solitary",
        "abilities": {
            "AutonomousBlinking": True,
            "BackgroundMovement": True,
            "BasicAwareness": True,
            "ListeningMovement": False,
            "SpeakingMovement": True,
        },
        "head_pitch": WAKE_HEAD_PITCH_RAD,
        "head_speed": WAKE_HEAD_SPEED,
        "led_mode": "idle",
    },
    # Stillness profile for the animation-recording rig: life fully DISABLED
    # (not solitary — NAOqi escalates solitary -> interactive whenever it
    # detects a person, and the interactive activity re-enables
    # BasicAwareness/BackgroundMovement on its own). Disabled is the only
    # state nothing can escalate out of. wake_up keeps motor stiffness on so
    # posture resets and animations still run. Ability flags are set for
    # completeness; they only matter once life is re-enabled.
    "recording": {
        "life_state": "disabled",
        "wake_up": True,
        "abilities": {
            "AutonomousBlinking": True,
            "BackgroundMovement": False,
            "BasicAwareness": False,
            "ListeningMovement": False,
            "SpeakingMovement": False,
        },
        "head_pitch": WAKE_HEAD_PITCH_RAD,
        "head_speed": WAKE_HEAD_SPEED,
        "led_mode": "idle",
    },
}


def apply_pepper_state(action, life=None, motion=None, led_manager=None):
    """Apply the "sleep" or "wake" profile to Pepper.

    Idempotent and best-effort. Both profiles keep life_state at
    "solitary" so wake is effectively instant — sleep is just a rest
    pose (head lowered, BackgroundMovement/BasicAwareness off so the
    head stays put), not a full NAOqi shutdown. The visible "she's
    asleep" cue is the tablet "zzz" UI driven by experiment_active.
    Note: with life_state staying solitary, NAOqi's LED mood painter
    keeps running and may repaint FaceLeds/EarLeds over our "off"
    setting — accepted trade-off for fast wake.
    """
    profile = PEPPER_STATE_PROFILES.get(action)
    if profile is None:
        return {"action": "unknown action: {}".format(action)}
    errors = {}
    if life is not None:
        try:
            life.setState(profile["life_state"])
        except Exception as exc:
            errors["life_state"] = to_text(exc)
        for ability, enabled in profile["abilities"].items():
            try:
                life.setAutonomousAbilityEnabled(ability, bool(enabled))
            except Exception as exc:
                errors[ability] = to_text(exc)
    else:
        errors["life"] = "life service unavailable"

    # Disabling life can drop motor stiffness; wakeUp restores it so the
    # robot keeps standing and posture/animation commands still work.
    if profile.get("wake_up") and motion is not None:
        try:
            motion.wakeUp()
        except Exception as exc:
            errors["wake_up"] = to_text(exc)

    if motion is not None:
        try:
            motion.setAngles(
                ["HeadYaw", "HeadPitch"],
                [0.0, profile["head_pitch"]],
                profile["head_speed"],
            )
        except Exception as exc:
            errors["motion"] = to_text(exc)
    else:
        errors["motion"] = "motion service unavailable"

    if led_manager is not None:
        try:
            led_manager.set_mode(profile["led_mode"])
        except Exception as exc:
            errors["leds"] = to_text(exc)

    print("[motion] {} pitch={} speed={} leds={} errors={}".format(
        action, profile["head_pitch"], profile["head_speed"],
        profile["led_mode"], errors or None,
    ))
    return errors


class RuntimeVolumeWatcher(threading.Thread):
    """Applies services/data/state.json pepper_output_volume changes live."""

    def __init__(self, audio_device, initial_volume, poll_sec=1.0):
        super(RuntimeVolumeWatcher, self).__init__()
        self.daemon = True
        self._audio = audio_device
        self._volume = int(initial_volume)
        self._poll_sec = float(poll_sec)
        self._stop_event = threading.Event()
        self._last_mtime = None

    def stop(self):
        self._stop_event.set()

    def run(self):
        while not self._stop_event.wait(self._poll_sec):
            try:
                mtime = os.path.getmtime(STATE_FILE)
            except OSError:
                continue
            if self._last_mtime == mtime:
                continue
            self._last_mtime = mtime
            state = _read_runtime_state()
            if "pepper_output_volume" not in state:
                continue
            try:
                requested_volume = normalize_output_volume(state.get("pepper_output_volume"))
            except Exception as exc:
                print("[bridge] ignoring invalid pepper_output_volume err={}".format(to_text(exc)))
                continue
            if requested_volume == self._volume:
                continue
            try:
                self._audio.setOutputVolume(requested_volume)
                current_volume = int(self._audio.getOutputVolume())
                self._volume = current_volume
                print("[bridge] output volume applied from state.json:", current_volume)
            except Exception as exc:
                print("[bridge] failed applying state volume err={}".format(to_text(exc)))


class ExperimentStateWatcher(threading.Thread):
    """Drives Pepper's wake/sleep state from `experiment_active` in
    services/data/state.json.

    The experiment runner is the sole writer. It sets
    `experiment_active: true` + refreshes `experiment_heartbeat_ts`
    every 2 s while it's running, and writes `experiment_active: false`
    on every exit path. If it dies hard (kill -9), the heartbeat ages
    out and we treat the experiment as inactive — Pepper falls asleep
    on her own.

    Polls every 0.5 s. On every poll, re-derives the desired state
    from the file (not just on mtime change) so stale heartbeats are
    detected even when nothing else has written to state.json.
    """

    HEARTBEAT_STALE_SEC = 10.0
    POLL_SEC = 0.5

    def __init__(self, life, motion, led_manager):
        super(ExperimentStateWatcher, self).__init__()
        self.daemon = True
        self._life = life
        self._motion = motion
        self._led_manager = led_manager
        self._stop_event = threading.Event()
        self._last_active = None  # None = unknown, force first apply

    def stop(self):
        self._stop_event.set()

    def update_services(self, life=None, motion=None, led_manager=None):
        # Allow main() to attach service handles as they get resolved.
        if life is not None:
            self._life = life
        if motion is not None:
            self._motion = motion
        if led_manager is not None:
            self._led_manager = led_manager

    def _derive_active(self):
        state = _read_runtime_state()
        if not bool(state.get("experiment_active", False)):
            return False
        try:
            hb = float(state.get("experiment_heartbeat_ts", 0))
        except Exception:
            hb = 0.0
        if hb <= 0:
            # No heartbeat yet — trust the flag once, the wrapper writes
            # heartbeat together with the flag so this only happens on a
            # stale file from before this feature shipped.
            return True
        return (time.time() - hb) < self.HEARTBEAT_STALE_SEC

    def run(self):
        # First tick happens immediately so the bridge converges on the
        # correct state as soon as it's wired up, no race with restart.
        while True:
            try:
                active = self._derive_active()
            except Exception as exc:
                print("[experiment_state] derive failed err={}".format(to_text(exc)))
                active = False
            if active != self._last_active:
                print("[experiment_state] active={} (was {})".format(active, self._last_active))
                self._last_active = active
                apply_pepper_state(
                    "wake" if active else "sleep",
                    life=self._life,
                    motion=self._motion,
                    led_manager=self._led_manager,
                )
            if self._stop_event.wait(self.POLL_SEC):
                return


def main():
    """Bridge entry point.

    Startup sequence:
      1. Connect to Pepper via `qi.Session` (blocks until reachable).
      2. Resolve NAOqi services — `ALAudioDevice` is required (used
         for `setOutputVolume` and animation-sound mute); the rest
         (`ALBehaviorManager`, `ALAnimationPlayer`, `ALAutonomousLife`,
         `ALAudioPlayer`, `ALTextToSpeech`, `ALLeds`, `ALVideoDevice`,
         `ALBasicAwareness`, `ALTabletService`) are best-effort.
      3. Apply the autonomous-life ability profile from config.
      4. Configure audio output: open the device, set output volume.
         Streaming audio to Pepper's speaker is now handled entirely
         by `services/src/audio_bridge.py` via ssh+paplay — this
         process no longer touches `sendRemoteBufferToOutput`.
      5. Start auxiliary threads: `LedEffectManager`,
         `TabletDebugReporter`, `TabletOverlayHttpServer` (HTTP).
      6. Idle: the HTTP control plane runs in a daemon thread; main
         just stays alive so the qi.Session and auxiliary threads
         keep running. Shut down on SIGINT/SIGTERM.
    """
    qi_url = PEPPER_QI_URL
    print("[pepper_audio] Python version:", sys.version)
    print("[pepper_audio] Connecting to Pepper:", qi_url)

    animations_map = load_animations_map(ANIMATIONS_FILE)
    tablet = TabletDebugReporter(False, None)
    tablet_http = TabletOverlayHttpServer(
        BRIDGE_URL,
        tablet,
        None,
        None,
        None,
        animations_map,
    )
    tablet_http.start()
    print("[bridge] HTTP control plane started; waiting for Pepper services")

    sess = connect_session(qi_url)
    try:
        audio = wait_for_service(sess, "ALAudioDevice", timeout_sec=BRIDGE_AUDIO_SERVICE_TIMEOUT_SEC)
    except Exception as exc:
        print("[bridge] FATAL:", to_text(exc))
        return
    behavior_manager = None
    try:
        behavior_manager = wait_for_service(sess, "ALBehaviorManager", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
    except Exception:
        behavior_manager = None

    animation_player = None
    try:
        animation_player = wait_for_service(sess, "ALAnimationPlayer", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
    except Exception:
        animation_player = None

    life_service = None
    try:
        life_service = wait_for_service(sess, "ALAutonomousLife", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        try:
            current_state = to_text(life_service.getState())
            print("[life] current state:", current_state)
            if not CTU_MENU and TOUCH_AUTONOMOUS_LIFE and current_state.lower() == "disabled":
                print("[life] enabling autonomous life -> solitary")
                life_service.setState("solitary")
        except Exception as life_exc:
            print("[life] warning:", to_text(life_exc))
    except Exception:
        life_service = None

    if not CTU_MENU and life_service is not None and TOUCH_AUTONOMOUS_LIFE:
        ability_profile = {
            "AutonomousBlinking": LIFE_AUTONOMOUS_BLINKING,
            "BackgroundMovement": LIFE_BACKGROUND_MOVEMENT,
            "BasicAwareness": LIFE_BASIC_AWARENESS,
            "ListeningMovement": LIFE_LISTENING_MOVEMENT,
            "SpeakingMovement": LIFE_SPEAKING_MOVEMENT,
        }
        for ability, enabled in ability_profile.items():
            try:
                life_service.setAutonomousAbilityEnabled(ability, bool(enabled))
            except Exception as ability_exc:
                print("[life] ability enable warning", ability, to_text(ability_exc))
    elif life_service is not None:
        print("[life] TOUCH_AUTONOMOUS_LIFE=False -> bridge will not modify life state/abilities")

    audio_player_service = None
    try:
        audio_player_service = wait_for_service(sess, "ALAudioPlayer", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        print("[bridge] ALAudioPlayer available — animation sounds will be muted")
    except Exception:
        print("[bridge] ALAudioPlayer not available — animation sounds cannot be muted")
        audio_player_service = None

    tts_service = None
    try:
        tts_service = wait_for_service(sess, "ALTextToSpeech", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        print("[bridge] ALTextToSpeech available — will be muted during animations")
    except Exception:
        print("[bridge] ALTextToSpeech not available")
        tts_service = None

    leds_service = None
    try:
        leds_service = wait_for_service(sess, "ALLeds", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        print("[bridge] ALLeds available — LED effect manager will run")
    except Exception:
        print("[bridge] ALLeds not available — LED effects disabled")
        leds_service = None

    led_manager = LedEffectManager(leds_service) if leds_service is not None else None

    video_device = None
    try:
        video_device = wait_for_service(sess, "ALVideoDevice", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        print("[bridge] ALVideoDevice available — /camera/snapshot enabled")
    except Exception:
        print("[bridge] ALVideoDevice not available — /camera/snapshot disabled")
        video_device = None

    awareness_service = None
    try:
        awareness_service = wait_for_service(sess, "ALBasicAwareness", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        print("[bridge] ALBasicAwareness available — snapshots will pause tracking")
    except Exception:
        print("[bridge] ALBasicAwareness not available — snapshots will skip pauseAwareness")
        awareness_service = None

    motion_service = None
    try:
        motion_service = wait_for_service(sess, "ALMotion", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        print("[bridge] ALMotion available — /motion/head_lock enabled")
    except Exception:
        print("[bridge] ALMotion not available — /motion/head_lock disabled")
        motion_service = None

    posture_service = None
    try:
        posture_service = wait_for_service(sess, "ALRobotPosture", timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC)
        print("[bridge] ALRobotPosture available — /motion/posture enabled")
    except Exception:
        print("[bridge] ALRobotPosture not available — /motion/posture disabled")
        posture_service = None

    tablet_service = None
    try:
        tablet_service = sess.service("ALTabletService")
    except Exception:
        tablet_service = None

    # ALNotificationManager owns the chest-button red blink and the
    # shoulder-LED white+red flash — those are system notifications
    # (thermal / battery / joint fault), not behavior animations, and
    # ALLeds cannot override them. Exposing it lets /notifications and
    # /notifications/clear actually do something.
    notification_manager = None
    try:
        notification_manager = wait_for_service(
            sess, "ALNotificationManager",
            timeout_sec=BRIDGE_OPTIONAL_SERVICE_TIMEOUT_SEC,
        )
        print("[bridge] ALNotificationManager available — /notifications enabled")
    except Exception:
        print("[bridge] ALNotificationManager not available — /notifications disabled")
        notification_manager = None

    # Clear any pre-existing notifications at startup so a stale
    # hardware fault (laser/joint/thermal) left over from a previous
    # session doesn't keep the shoulder/chest LEDs blinking. If the
    # fault is still live, NAOqi will re-raise it — at which point
    # POST /notifications/clear can be called again manually.
    if notification_manager is not None and not CTU_MENU:
        try:
            items = notification_manager.notifications() or []
            cleared = 0
            for item in items:
                parsed = _notification_to_dict(item)
                nid = parsed.get("id")
                if nid is None:
                    continue
                try:
                    notification_manager.remove(int(nid))
                    cleared += 1
                except Exception as exc:
                    print("[notifications] startup remove id={} failed err={}".format(
                        nid, to_text(exc),
                    ))
            print("[notifications] startup cleared {} of {} entries".format(
                cleared, len(items),
            ))
        except Exception as exc:
            print("[notifications] startup clear failed err={}".format(to_text(exc)))

    # Immediately claim the screen with a zzz placeholder before NAOqi's
    # default tablet app (Aldebaran demo / Hey-Pepper) can take over.
    # tablet_server.py will overwrite this within a couple of seconds, but
    # this guarantees the gap between bridge-up and tablet_server's first
    # successful POST /tablet/url shows our content, not a foreign app.
    if tablet_service is not None and not CTU_MENU:
        try:
            tablet_service.showWebview(_BOOT_ZZZ_DATA_URL)
            print("[bridge] tablet seeded with boot zzz placeholder")
        except Exception as exc:
            print("[bridge] failed to seed boot zzz placeholder err={}".format(to_text(exc)))

    # The tablet-display service (services/src/tablet_server.py) owns the
    # tablet screen via POST /tablet/url. We silence TabletDebugReporter so
    # this bridge's legacy data-URL publishes don't fight over showWebview().
    tablet_http.update_services(
        behavior_manager=behavior_manager,
        animation_player=animation_player,
        life_service=life_service,
        audio_player=audio_player_service,
        tts=tts_service,
        audio_device=audio,
        tablet_service=tablet_service,
        led_manager=led_manager,
        video_device=video_device,
        awareness=awareness_service,
        motion=motion_service,
        notification_manager=notification_manager,
        posture=posture_service,
    )

    if led_manager is not None:
        led_manager.start()
    tablet.publish(
        "Pepper audio server starting",
        "qi={}\nrate={}".format(qi_url, PEPPER_STREAM_RATE),
        force=True,
    )

    try:
        audio.openAudioOutputs()
    except Exception as e:
        print("[pepper_audio] openAudioOutputs warning:", to_text(e))

    try:
        audio.setParameter("outputSampleRate", PEPPER_STREAM_RATE)
        print("[pepper_audio] set outputSampleRate to", PEPPER_STREAM_RATE)
    except Exception as e:
        print("[pepper_audio] setParameter warning:", to_text(e))

    runtime_volume_watcher = None
    if CTU_MENU:
        # The onboard startup service owns the quiet window and restores
        # volume. A reconnect must also preserve the tablet's volume choice.
        print("[pepper_audio] CTU mode: leaving output volume to Pepper")
    else:
        try:
            startup_volume = _state_output_volume(PEPPER_OUTPUT_VOLUME)
            audio.setOutputVolume(startup_volume)
            current_volume = audio.getOutputVolume()
            print("[pepper_audio] output volume set to", current_volume)
            _write_runtime_state({"pepper_output_volume": int(current_volume)})
            runtime_volume_watcher = RuntimeVolumeWatcher(audio, int(current_volume))
            runtime_volume_watcher.start()
        except Exception as e:
            print("[pepper_audio] setOutputVolume warning:", to_text(e))

    # Drive Pepper's wake/sleep state from state.json.experiment_active.
    # The experiment runner writes that flag (+ heartbeat); this watcher
    # mirrors it onto the robot. Starts after life/motion/leds are
    # resolved so the very first tick has the handles it needs.
    experiment_state_watcher = ExperimentStateWatcher(
        life=life_service,
        motion=motion_service,
        led_manager=led_manager,
    )
    if not CTU_MENU:
        experiment_state_watcher.start()

    # Audio streaming used to live here: a TCP server that received
    # mono PCM from `services/src/audio_bridge.py` and pushed it
    # to `ALAudioDevice.sendRemoteBufferToOutput`. That path imposed
    # ~1.3 s of NAOqi-side buffer latency. Audio now flows directly
    # from audio-bridge → ssh+paplay → Pepper PulseAudio (~120 ms
    # end-to-end), so the TCP server, pacing, drain protocol, and
    # batching constants are all gone from this process. This bridge
    # is now strictly a NAOqi-side control plane (HTTP, tablet,
    # animations, LEDs, life, motion).
    print("[bridge] audio path: ssh+paplay (NAOqi audio queue bypassed)")
    tablet.publish(
        "Bridge ready",
        "audio via ssh+paplay\nHTTP control plane on {}".format(BRIDGE_URL),
        force=True,
    )

    try:
        # Idle loop with a session watchdog. The qi.Session cannot recover
        # from a network drop — every proxy call fails forever with "Socket
        # is not connected". On sustained failure we exit(1) so Docker
        # (restart: unless-stopped) respawns the bridge, which then blocks
        # in connect_session until Pepper is reachable again.
        consecutive_probe_failures = 0
        while True:
            time.sleep(5.0)
            try:
                audio.getOutputVolume()
                consecutive_probe_failures = 0
                if CTU_MENU and notification_manager is not None:
                    _acknowledge_full_charge(notification_manager)
            except Exception as exc:
                consecutive_probe_failures += 1
                print("[watchdog] qi session probe failed (%d/3): %s"
                      % (consecutive_probe_failures, to_text(exc)))
                if consecutive_probe_failures >= 3:
                    print("[watchdog] qi session is dead — exiting for docker restart")
                    os._exit(1)
    finally:
        if runtime_volume_watcher is not None:
            runtime_volume_watcher.stop()
        experiment_state_watcher.stop()
        if led_manager is not None:
            led_manager.stop()
        tablet_http.stop()
        tablet.publish("Pepper bridge stopped", force=True)
        tablet.stop()
        print("[bridge] shut down")


if __name__ == "__main__":
    main()
