"""Tablet privacy boundaries, slow readers and lifecycle ordering."""

import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.append(str(Path(__file__).resolve().parents[2] / "robot/scripts"))
from ctu_mode_controller import MIC_OVERRIDE, ServiceController
from tablet_details import Details
import session_trace


class TabletTest(unittest.TestCase):
    def test_microphone_routing(self):
        for mode in "ABCDE":
            session = mode + "-1234567890123-4"
            with self.subTest(mode=mode), patch("ctu_mode_controller.subprocess.run") as run:
                self.assertTrue(ServiceController._compose("up", "user-client", request=session))
                self.assertEqual(MIC_OVERRIDE[-1] in run.call_args.args[0], mode in "CDE")
                self.assertEqual(run.call_args.kwargs["env"]["PEPPER_LLM_SESSION"], session)

    def test_gesture_sequences(self):
        for mode in "DE":
            with self.subTest(mode=mode):
                self._check_sequence(mode + "-1234567890123-4")

    def _check_sequence(self, session):
        with tempfile.TemporaryDirectory() as root, patch.multiple(
            session_trace, DIRECTORY=Path(root), SESSION=session
        ):
            details = Details(Path(root))
            self.addCleanup(details.close)
            details._select(session)
            args = json.dumps({"gesture": "Yes_2", "follow_up": "BodyTalk_4"})
            session_trace.trace("tool_start", name="play_gesture", call_id="a", arguments=args)
            session_trace.trace("tool_end", call_id="a", status="done", result="requested")
            session_trace.trace("gesture_result", gesture="Yes_2", outcome="completed")
            session_trace.trace("gesture_result", gesture="BodyTalk_4", outcome="cancelled")
            tools = json.loads(details.snapshot())["tools"]
            self.assertEqual([(t["gesture"], t["status"]) for t in tools],
                             [("Yes_2", "completed"), ("BodyTalk_4", "cancelled")])
            session_trace.trace("tool_start", name="play_gesture", call_id="b", arguments=args)
            session_trace.trace("tool_end", call_id="b", status="done", result="Skipped because busy")
            tools = json.loads(details.snapshot())["tools"]
            self.assertEqual([t["status"] for t in tools], ["skipped", "skipped", "completed"])

    def test_details(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            details = Details(directory)
            self.addCleanup(details.close)
            memory = Mock()
            pending = memory.insertData.return_value
            pending.isFinished.return_value = True
            session = "C-1234567890123-12345"
            path = directory / (session + ".jsonl")
            line = json.dumps(dict(session=session, event="transcript", role="user", text="ahoj"))
            path.write_text(line)
            details.refresh(memory, "")
            self.assertIsNone(details.meter)
            details.refresh(memory, session)
            self.assertNotIn("ahoj", memory.insertData.call_args.args[1])
            with path.open("a") as stream:
                stream.write("\n" + line.replace(session, "other").replace("ahoj", "private") + "\n")
                stream.write(json.dumps(dict(session=session, event="tool_start", name="lookup_person",
                                             call_id="abc", arguments="private")) + "\n")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.sendto(bytes([52]), "\0pepper-level-" + session)
            pending.isFinished.return_value = False
            details.refresh(memory, session)
            self.assertEqual(memory.insertData.call_count, 2)
            pending.isFinished.return_value = True
            details.refresh(memory, session)
            payload = memory.insertData.call_args.args[1]
            self.assertNotIn("private", payload)
            self.assertEqual(json.loads(payload)["level"], 52)
            self.assertEqual(json.loads(payload)["user"], "ahoj")
            details.refresh(memory, "B-1234567890123-4")
            self.assertNotIn("ahoj", memory.insertData.call_args.args[1])
            details.refresh(memory, "")
            self.assertEqual(memory.insertData.call_args.args[1], "")
            self.assertIsNone(details.meter)

    def test_cleanup_before_reuse(self):
        controller = ServiceController()
        with patch.object(controller, "_compose", side_effect=[True, True, False]) as compose:
            self.assertFalse(controller._reconcile("", 0))
            stop, _, cleanup = compose.call_args_list
            self.assertIn("dispatcher", stop.args)
            self.assertIn("user-client", stop.args)
            self.assertIn("audio-bridge", stop.args)
            self.assertNotIn("agent", stop.args)
            self.assertIn("services/src/close_tablet_room.py", cleanup.args)
