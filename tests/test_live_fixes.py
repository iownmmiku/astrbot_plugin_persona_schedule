"""Fixes for problems found by running 0.3.11 in a real AstrBot 4.28.0-beta.1.

Covers: the pre-release version range, scaled timeouts for long outputs,
keeping a first weekly profile when the calendar fails, not holding the first
chat message while a plan generates, in-place resets and unanswered openers.
"""
from __future__ import annotations

import asyncio
import copy
import json
import re
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from test_schedule import FakeConfig, FakeContext, FakeEvent, PersonaSchedule, UMO, slots
from astrbot_plugin_persona_schedule.generator import CALENDAR_TIMEOUT_SCALE, PROFILE_TIMEOUT_SCALE
from astrbot_plugin_persona_schedule.main import history_length

ROOT = Path(__file__).resolve().parents[1]
TWO_TURNS = json.dumps([{"role": "user", "content": "早"}, {"role": "assistant", "content": "早呀"}])


class MetadataTests(unittest.TestCase):
    def test_prerelease_core_satisfies_version_range(self):
        text = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        spec = re.search(r'^astrbot_version: "([^"]+)"', text, re.M).group(1)
        try:
            from packaging.specifiers import SpecifierSet
            from packaging.version import Version
        except ImportError:
            self.skipTest("packaging is not installed")
        allowed = SpecifierSet(spec)
        for version, expected in (("4.28.0-beta.1", True), ("4.28.0", True), ("4.28.1", True),
                                  ("4.27.9", False), ("5.0.0-beta.1", False), ("5.0.0", False)):
            with self.subTest(version=version):
                self.assertEqual(allowed.contains(Version(version), prereleases=True), expected)

    def test_history_length_handles_strings_lists_and_garbage(self):
        self.assertEqual(history_length(types.SimpleNamespace(history=TWO_TURNS)), 2)
        self.assertEqual(history_length({"history": [{"role": "user"}]}), 1)
        self.assertEqual(history_length(types.SimpleNamespace(history="[]")), 0)
        self.assertIsNone(history_length(types.SimpleNamespace(history="not json")))
        self.assertIsNone(history_length(None))


class LiveFixTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ctx = FakeContext()
        self.history = "[]"

        async def get_conversation(umo, cid):
            return types.SimpleNamespace(cid=cid, persona_id="traveler", history=self.history)

        self.ctx.conversation_manager.get_conversation = get_conversation
        with patch('astrbot_plugin_persona_schedule.main.StarTools.get_data_dir', return_value=self.temp.name):
            self.plugin = PersonaSchedule(self.ctx, FakeConfig({"all_chats_enabled": True, "adaptive_enabled": False,
                                                                "transition_notice_enabled": False}))
        self.plugin.store.settings["enabled"] = True
        self.persona = await self.plugin._persona("traveler")
        self.day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.temp.cleanup()

    def plan(self, status, title="休息"):
        self.plugin.store.data["personas"]["traveler"]["days"][self.day]["slots"] = slots(status, title)

    # Timeouts -----------------------------------------------------------
    async def test_profile_and_calendar_get_scaled_timeouts(self):
        seen = []
        original = self.plugin.generator.runtime.invoke

        async def spy(*args, **kwargs):
            seen.append(kwargs.get("timeout"))
            return await original(*args, **kwargs)

        self.plugin.generator.runtime.invoke = spy
        self.plugin.store.settings["timeout_seconds"] = 50
        await self.plugin.ensure(self.persona, UMO)
        self.assertEqual(seen, [50 * PROFILE_TIMEOUT_SCALE, 50 * CALENDAR_TIMEOUT_SCALE, 50])

    # Partial first-time generation ---------------------------------------
    async def test_failed_calendar_keeps_first_profile_and_retry_resumes(self):
        generator = self.plugin.generator
        original_profile, original_calendar = generator.profile, generator.calendar
        calls = []

        async def counting_profile(*args, **kwargs):
            calls.append("profile")
            return await original_profile(*args, **kwargs)

        async def failing_calendar(*args, **kwargs):
            raise TimeoutError()

        generator.profile, generator.calendar = counting_profile, failing_calendar
        with self.assertRaises(TimeoutError):
            await self.plugin.ensure(self.persona, UMO)
        record = self.plugin.store.data["personas"]["traveler"]
        self.assertIsNotNone(record["profile"])
        self.assertEqual((record["calendars"], record["days"]), ({}, {}))
        self.assertIsNone(self.plugin._ready_plan(self.persona))
        generator.calendar = original_calendar
        _, _, schedule = await self.plugin.ensure(self.persona, UMO)
        self.assertEqual(calls, ["profile"])
        self.assertEqual(schedule["date"], self.day)

    async def test_profile_rebuild_still_commits_atomically(self):
        await self.plugin.ensure(self.persona, UMO)
        before = copy.deepcopy(self.plugin.store.data["personas"]["traveler"])

        async def failing_calendar(*args, **kwargs):
            raise TimeoutError()

        self.plugin.generator.calendar = failing_calendar
        with self.assertRaises(TimeoutError):
            await self.plugin.ensure(self.persona, UMO, force="profile")
        self.assertEqual(self.plugin.store.data["personas"]["traveler"], before)

    # First chat ------------------------------------------------------------
    async def test_first_message_is_not_held_while_plan_generates(self):
        gate = asyncio.Event()
        original = self.plugin.generator.profile
        calls = []

        async def slow_profile(*args, **kwargs):
            calls.append("profile")
            await gate.wait()
            return await original(*args, **kwargs)

        self.plugin.generator.profile = slow_profile
        first = FakeEvent("你好")
        await asyncio.wait_for(self.plugin.intercept_message(first), 1)
        self.assertFalse(first.stopped)
        task = self.plugin.plan_tasks["traveler"]
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        second = FakeEvent("在吗")
        await asyncio.wait_for(self.plugin.intercept_message(second), 1)
        self.assertFalse(second.stopped)
        self.assertIs(self.plugin.plan_tasks["traveler"], task)
        gate.set()
        await task
        self.assertEqual(calls, ["profile"])
        self.assertIsNotNone(self.plugin._ready_plan(self.persona))

    async def test_background_plan_failure_pauses_the_session_briefly(self):
        async def failing_profile(*args, **kwargs):
            raise TimeoutError()

        self.plugin.generator.profile = failing_profile
        event = FakeEvent("你好")
        await self.plugin.intercept_message(event)
        await self.plugin.plan_tasks["traveler"]
        self.assertFalse(event.stopped)
        self.assertGreater(self.plugin.failures.get(UMO, 0), time.time())

    # In-place reset ----------------------------------------------------------
    async def queue_while_busy(self):
        await self.plugin.ensure(self.persona, UMO)
        self.plan("busy", "值班")
        self.history = TWO_TURNS
        await self.plugin.intercept_message(FakeEvent("重置前的消息"))
        self.assertEqual(self.plugin.store.data["queues"][UMO]["history_seen"], 2)

    async def test_in_place_reset_drops_messages_queued_before_it(self):
        await self.queue_while_busy()
        self.history = "[]"  # same conversation ID, history emptied by /reset
        await self.plugin.intercept_message(FakeEvent("重置后的消息"))
        queue = self.plugin.store.data["queues"][UMO]
        self.assertEqual([row["text"] for row in queue["messages"]], ["重置后的消息"])

    async def test_reset_without_new_message_is_noticed_on_tick(self):
        await self.queue_while_busy()
        self.history = "[]"
        self.plan("free")
        self.ctx.sent.clear()
        await self.plugin._session_tick(UMO, self.plugin.store.data["sessions"][UMO])
        self.assertNotIn(UMO, self.plugin.store.data["queues"])
        self.assertEqual(self.ctx.sent, [])

    async def test_unreadable_history_never_drops_the_queue(self):
        await self.queue_while_busy()
        self.history = None
        await self.plugin.intercept_message(FakeEvent("又一条"))
        self.assertEqual(len(self.plugin.store.data["queues"][UMO]["messages"]), 2)

    async def test_shorter_but_nonempty_history_keeps_the_queue(self):
        await self.queue_while_busy()
        self.history = json.dumps([{"role": "user", "content": "压缩后的摘要"}])
        await self.plugin.intercept_message(FakeEvent("又一条"))
        queue = self.plugin.store.data["queues"][UMO]
        self.assertEqual([row["text"] for row in queue["messages"]], ["重置前的消息", "又一条"])

    # Unanswered openers -------------------------------------------------------
    async def test_delivered_reply_counts_as_unanswered_outbound(self):
        await self.queue_while_busy()
        self.plan("free")
        queue = self.plugin.store.data["queues"][UMO]
        queue["due"] = time.time() - 1
        await self.plugin._session_tick(UMO, self.plugin.store.data["sessions"][UMO])
        self.assertEqual(len(self.ctx.sent), 1)
        meta = self.plugin.dialogue[UMO]
        self.assertGreater(meta["last_outbound"], meta["last_inbound"])

    async def test_proactive_waits_after_unanswered_reply(self):
        await self.plugin.ensure(self.persona, UMO)
        self.plugin.store.settings.update(proactive_enabled=True, proactive_sessions=[UMO],
                                          proactive_daily_max=2, proactive_min_gap_minutes=30)
        await self.plugin.intercept_message(FakeEvent("你好"))
        meta = self.plugin.dialogue[UMO]
        meta["last_inbound"] = time.time() - 3600
        meta["last_outbound"] = time.time() - 600
        self.plugin.store.data["proactive"] = {UMO: {"date": self.day, "sent": 0, "last_at": 0,
                                                     "times": [time.time() - 1]}}
        self.ctx.sent.clear()
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.assertEqual(self.ctx.sent, [])
        meta["last_outbound"] = time.time() - 31 * 60
        self.plugin.store.data["proactive"][UMO]["times"] = [time.time() - 1]
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.assertEqual(len(self.ctx.sent), 1)
        self.assertGreater(meta["last_outbound"], meta["last_inbound"])


if __name__ == "__main__":
    unittest.main()
