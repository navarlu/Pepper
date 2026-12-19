"""Run with the GPT-Live worker dependencies and voice-agent/src and services/src on PYTHONPATH."""

import base64
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from agent_gpt_live import Pepper, backend_instructions
from tools.realtime.look_at_scene import look_at_scene


class SceneTests(IsolatedAsyncioTestCase):
    async def test_only_mode_c_offers_vision(self):
        for mode in ("A", "B", "C"):
            agent = Pepper(mode=mode)
            names = {tool.info.name for tool in agent.tools}
            self.assertTrue({"play_gesture", "gesture_history", "lookup_person"} <= names)
            self.assertEqual("look_at_scene" in names, mode == "C")
            self.assertEqual("look_at_scene" in backend_instructions(mode), mode == "C")
            self.assertEqual("visual question" in agent.instructions, mode == "C")

    @patch("tools.realtime.look_at_scene.AsyncOpenAI")
    @patch("bridge_client.urlopen")
    async def test_fresh_image_per_question(self, urlopen, client):
        camera = urlopen.return_value.__enter__.return_value
        camera.status = 200
        camera.headers.get_content_type.return_value = "image/jpeg"
        create = AsyncMock(return_value=SimpleNamespace(status="completed", output_text="Blue."))
        client.return_value.__aenter__.return_value.responses.create = create
        for frame in (b"one", b"two"):
            jpeg = b"\xff\xd8" + frame + b"\xff\xd9"
            camera.read.return_value = jpeg
            result = await look_at_scene("What color is the cup?")
            self.assertIn("Snapshot at", result)
            self.assertIn("Blue.", result)
            request = urlopen.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertTrue(request.full_url.endswith("/camera/snapshot"))
            args = create.await_args.kwargs
            self.assertFalse(args["store"])
            question, image = args["input"][0]["content"]
            self.assertEqual(question["text"], "What color is the cup?")
            self.assertEqual(base64.b64decode(image["image_url"].split(",")[1]), jpeg)
        self.assertEqual(create.await_count, 2)

    @patch("tools.realtime.look_at_scene.AsyncOpenAI")
    @patch("bridge_client.urlopen")
    async def test_bad_frame_or_timeout_skips_upload(self, urlopen, client):
        camera = urlopen.return_value.__enter__.return_value
        camera.status = 200
        camera.headers.get_content_type.return_value = "image/jpeg"
        camera.read.return_value = b"broken"
        self.assertIn("No fresh observation", await look_at_scene("What is here?"))
        urlopen.side_effect = TimeoutError
        self.assertIn("No fresh observation", await look_at_scene("What is here?"))
        client.assert_not_called()

    @patch("tools.realtime.look_at_scene.AsyncOpenAI")
    @patch("tools.realtime.look_at_scene.camera_snapshot", return_value=b"frame")
    async def test_unavailable_vision(self, snapshot, client):
        create = AsyncMock(side_effect=[TimeoutError(), SimpleNamespace(status="completed", output_text="")])
        client.return_value.__aenter__.return_value.responses.create = create
        for _ in range(2):
            self.assertIn("No fresh observation", await look_at_scene("What is here?"))
