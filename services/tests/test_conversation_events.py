"""Exercise the session callbacks offline with synthetic LiveKit events."""

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import session_trace

sys.path.append(str(Path(__file__).resolve().parents[2] / "voice-agent/src"))
from conversation_events import observe, observe_duplex


class Events(dict):
    def on(self, name):
        def register(callback):
            self[name] = callback
            return callback
        return register


class TraceTest(unittest.TestCase):
    def test_timeline(self):
        session = Events()
        observe(session)
        observe_duplex(session)
        with tempfile.TemporaryDirectory() as folder, patch.multiple(
            session_trace, DIRECTORY=Path(folder), SESSION="C-1234567890123-4"
        ):
            server = session["openai_server_event_received"]
            server({"type": "session.input_transcript.delta", "end_ms": 2400})
            server({"type": "session.output_transcript.delta", "start_ms": 2800, "end_ms": 3000})
            # Overlapping input must not split a continuous assistant reply.
            server({"type": "session.input_transcript.delta", "end_ms": 3200})
            server({"type": "session.output_transcript.delta", "start_ms": 3000, "end_ms": 3400})
            server({"type": "session.output_audio.delta", "delta": "DON'T RECORD AUDIO"})
            message = SimpleNamespace(type="message", role="user", text_content="Slyšíme se?",
                                      metrics={}, id="m1", interrupted=False)
            session["conversation_item_added"](SimpleNamespace(item=message))
            call = SimpleNamespace(call_id="call", name="gesture_history", arguments="{}")
            tool = session["tool_execution_updated"]
            tool(SimpleNamespace(update=SimpleNamespace(type="tool_call_started", function_call=call)))
            tool(SimpleNamespace(update=SimpleNamespace(type="tool_call_ended", call_id="call",
                                                        status="done", message="OK")))
            path = next(Path(folder).glob("*.jsonl"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            onset, text, start, end = map(json.loads, path.read_text().splitlines())
            self.assertEqual(onset["model_speech_gap_ms"], 400)
            self.assertEqual(text["text"], "Slyšíme se?")
            self.assertEqual(start["name"], end["name"])
            self.assertEqual(end["status"], "done")
            self.assertGreaterEqual(end["duration_ms"], 0)
