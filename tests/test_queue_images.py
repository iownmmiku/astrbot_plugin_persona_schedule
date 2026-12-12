"""Images sent while the character is busy reach the later merged reply."""
from __future__ import annotations

import json
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from test_schedule import FakeConfig, FakeContext, FakeEvent, PersonaSchedule, UMO, slots
from astrbot_plugin_persona_schedule import queue_media
from astrbot_plugin_persona_schedule.queue_media import sweep

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


class Image:
    """Stands in for AstrBot's Image segment (matched by class name)."""

    def __init__(self, path):
        self.path = path

    async def convert_to_file_path(self):
        return str(self.path)


class Plain:
    text = "看看这个"


class QueueImageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.source = Path(self.temp.name) / "incoming"
        self.source.mkdir()
        self.ctx = FakeContext()
        self.modalities = ["text", "image"]
        self.ctx.get_provider_by_id = lambda pid: types.SimpleNamespace(
            provider_config={"modalities": self.modalities})
        with patch('astrbot_plugin_persona_schedule.main.StarTools.get_data_dir',
                   return_value=str(Path(self.temp.name) / "data")):
            self.plugin = PersonaSchedule(self.ctx, FakeConfig({"all_chats_enabled": True, "adaptive_enabled": False,
                                                                "transition_notice_enabled": False}))
        self.plugin.store.settings["enabled"] = True
        self.persona = await self.plugin._persona("traveler")
        self.day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        await self.plugin.ensure(self.persona, UMO)
        self.plan("busy", "值班")

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.temp.cleanup()

    def plan(self, status, title="休息"):
        self.plugin.store.data["personas"]["traveler"]["days"][self.day]["slots"] = slots(status, title)

    def image(self, name="a.png", content=PNG):
        path = self.source / name
        path.write_bytes(content)
        return Image(path)

    def event(self, text="看看这个", images=()):
        event = FakeEvent(text)
        event.message_obj = types.SimpleNamespace(message=[Plain(), *images] if text else list(images))
        return event

    def rows(self):
        return self.plugin.store.data["queues"][UMO]["messages"]

    async def deliver(self):
        self.plan("free")
        self.plugin.store.data["queues"][UMO]["due"] = time.time() - 1
        self.ctx.calls.clear()
        await self.plugin._session_tick(UMO, self.plugin.store.data["sessions"][UMO])
        return self.ctx.calls[-1]

    async def test_busy_image_is_kept_and_marked_in_text(self):
        await self.plugin.intercept_message(self.event(images=[self.image()]))
        await self.plugin.intercept_message(self.event("", images=[self.image("b.png")]))
        rows = self.rows()
        self.assertEqual([row["text"] for row in rows], ["看看这个 [图片]", "[图片]"])
        stored = self.plugin.media_dir / rows[0]["images"][0]
        self.assertEqual(stored.read_bytes(), PNG)
        self.assertEqual(stored.suffix, ".png")

    async def test_non_images_and_oversized_files_are_not_kept(self):
        fake = self.image("fake.png", b"not really an image")
        with patch.object(queue_media, "MAX_BYTES", 32):
            await self.plugin.intercept_message(self.event(images=[fake, self.image()]))
        row = self.rows()[0]
        self.assertEqual(row["text"], "看看这个 [图片] [图片]")
        self.assertNotIn("images", row)

    async def test_per_message_and_per_queue_limits(self):
        await self.plugin.intercept_message(self.event(images=[self.image(f"{i}.png") for i in range(5)]))
        await self.plugin.intercept_message(self.event(images=[self.image(f"x{i}.png") for i in range(5)]))
        await self.plugin.intercept_message(self.event(images=[self.image("late.png")]))
        counts = [len(row.get("images", [])) for row in self.rows()]
        self.assertEqual(counts, [3, 3, 0])

    async def test_reply_model_receives_images_in_message_order(self):
        await self.plugin.intercept_message(self.event("先发文字"))
        await self.plugin.intercept_message(self.event(images=[self.image()]))
        stored = str(self.plugin.media_dir / self.rows()[1]["images"][0])
        call = await self.deliver()
        self.assertEqual(call["image_urls"], [stored])
        payload = json.loads(call["prompt"])
        self.assertEqual([row.get("attached_images") for row in payload["queued_messages"]], [None, 1])
        self.assertNotIn("images", payload["queued_messages"][1])
        self.assertNotIn("images_unavailable", payload)
        self.assertIn("attached_images", call["system_prompt"])
        self.assertEqual(len(self.ctx.sent), 1)

    async def test_text_only_model_is_told_it_cannot_see_the_images(self):
        self.modalities = ["text"]
        await self.plugin.intercept_message(self.event(images=[self.image()]))
        call = await self.deliver()
        self.assertNotIn("image_urls", call)
        self.assertTrue(json.loads(call["prompt"])["images_unavailable"])

    async def test_queue_without_images_keeps_the_old_call(self):
        await self.plugin.intercept_message(self.event("只是文字"))
        call = await self.deliver()
        self.assertNotIn("image_urls", call)
        self.assertNotIn("attached_images", call["system_prompt"])

    async def test_delivered_and_dropped_images_are_swept_later(self):
        await self.plugin.intercept_message(self.event(images=[self.image()]))
        stored = self.plugin.media_dir / self.rows()[0]["images"][0]
        await self.deliver()
        self.assertNotIn(UMO, self.plugin.store.data["queues"])
        queues = self.plugin.store.data["queues"]
        self.assertEqual(sweep(self.plugin.media_dir, queues, time.time()), 0)  # grace period
        self.assertTrue(stored.exists())
        self.assertEqual(sweep(self.plugin.media_dir, queues, time.time() + 601), 1)
        self.assertFalse(stored.exists())

    async def test_referenced_images_survive_the_sweep(self):
        await self.plugin.intercept_message(self.event(images=[self.image()]))
        stored = self.plugin.media_dir / self.rows()[0]["images"][0]
        self.assertEqual(sweep(self.plugin.media_dir, self.plugin.store.data["queues"], time.time() + 601), 0)
        self.assertTrue(stored.exists())

    async def test_image_for_a_message_no_longer_queued_is_discarded(self):
        event = self.event(images=[self.image()])
        original = queue_media.store_images

        async def drop_queue_first(*args, **kwargs):
            names = await original(*args, **kwargs)
            self.plugin.store.data["queues"].pop(UMO)
            return names

        with patch("astrbot_plugin_persona_schedule.main.store_images", drop_queue_first):
            await self.plugin.intercept_message(event)
        self.assertEqual(list(self.plugin.media_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
