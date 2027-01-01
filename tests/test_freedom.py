"""Admin freedom options: prompt additions, busy glances, incident bounds and proactive messages."""
from __future__ import annotations

import random
import tempfile
import time
import types
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from test_schedule import DEFAULTS, FakeConfig, FakeContext, FakeEvent, PersonaSchedule, UMO, slots, validate_settings
from astrbot_plugin_persona_schedule.core import prompt_extra
from astrbot_plugin_persona_schedule.incidents import incident_prompt, lottery_id, validate_incident
from astrbot_plugin_persona_schedule.proactive import HISTORY_PLACEHOLDER, plan_times

INCIDENT = {"suitable": True, "title": "去打工", "note": "临时被叫去店里帮忙。", "status": "busy",
            "duration_minutes": 90, "category": "打工", "reason": "下午有空"}


class SettingsTests(unittest.TestCase):
    def test_new_settings_are_bounded(self):
        settings = validate_settings({"busy_reply_probability": 0.3, "incident_daily_max": 3,
                                      "incident_min_minutes": 10, "incident_max_minutes": 120,
                                      "incident_categories": [" 打工 ", "约会", "打工"],
                                      "proactive_enabled": True, "proactive_sessions": [UMO],
                                      "prompt_diary": "  每篇 100 字以内  "}, DEFAULTS)
        self.assertEqual(settings["incident_categories"], ["打工", "约会"])
        self.assertEqual(settings["prompt_diary"], "每篇 100 字以内")
        for bad in ({"busy_reply_probability": 1.5}, {"incident_daily_max": 6},
                    {"incident_min_minutes": 90, "incident_max_minutes": 30},
                    {"incident_categories": ["x" * 21]}, {"proactive_sessions": ["not-an-umo"]},
                    {"prompt_reply": 5}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_settings(bad, DEFAULTS)

    def test_prompt_extra_is_empty_by_default_and_appended_when_set(self):
        self.assertEqual(prompt_extra(DEFAULTS, "diary"), "")
        self.assertIn("像随手记", prompt_extra({**DEFAULTS, "prompt_diary": "像随手记"}, "diary"))

    def test_incident_rules_follow_settings(self):
        rules = (10, 120, ["打工", "约会"])
        self.assertEqual(validate_incident(INCIDENT, (), rules)["duration_minutes"], 90)
        with self.assertRaises(ValueError):
            validate_incident(INCIDENT)  # default 15～60 and built-in categories
        prompt = incident_prompt({"incident_min_minutes": 10, "incident_max_minutes": 120,
                                  "incident_categories": ["打工", "约会"]})
        self.assertIn("10～120", prompt)
        self.assertIn("打工 / 约会", prompt)
        self.assertNotEqual(lottery_id({"id": "a", "key": "k"}, "2026-12-01", 1),
                            lottery_id({"id": "a", "key": "k"}, "2026-12-01"))

    def test_plan_times_pick_free_non_sleep_minutes_with_gap(self):
        day = "2026-12-01"
        schedule = {"date": day, "timezone": "Asia/Shanghai", "slots": [
            {"start": "00:00", "end": "08:00", "title": "睡觉", "status": "busy", "note": ""},
            {"start": "08:00", "end": "12:00", "title": "看书", "status": "free", "note": ""},
            {"start": "12:00", "end": "22:00", "title": "上班", "status": "busy", "note": ""},
            {"start": "22:00", "end": "24:00", "title": "睡觉", "status": "free", "note": ""}]}
        now = datetime.fromisoformat(day + "T07:00:00+08:00").timestamp()
        times = plan_times(schedule, now, 3, 60, random.Random(1))
        self.assertTrue(1 <= len(times) <= 3)
        for value in times:
            local = datetime.fromtimestamp(value, ZoneInfo("Asia/Shanghai"))
            self.assertTrue(8 <= local.hour < 12)
        self.assertTrue(all(b - a >= 3600 for a, b in zip(times, times[1:])))


class PluginFreedomTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ctx = FakeContext()
        with patch('astrbot_plugin_persona_schedule.main.StarTools.get_data_dir', return_value=self.temp.name):
            self.plugin = PersonaSchedule(self.ctx, FakeConfig({"all_chats_enabled": True, "adaptive_enabled": False,
                                                                "transition_notice_enabled": False}))
        self.plugin.store.settings["enabled"] = True
        self.persona = await self.plugin._persona("traveler")
        self.day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
        await self.plugin.ensure(self.persona, UMO)

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.temp.cleanup()

    def plan(self, status, title="休息"):
        self.plugin.store.data["personas"]["traveler"]["days"][self.day]["slots"] = slots(status, title)

    async def test_prompt_additions_reach_schedule_diary_and_reply_models(self):
        self.plugin.store.settings.update(prompt_schedule="写得像侦探小说", prompt_diary="一百字以内",
                                          prompt_reply="句尾加喵")
        await self.plugin.ensure(self.persona, UMO, force="day")
        self.assertIn("写得像侦探小说", self.ctx.calls[-1]["system_prompt"])
        await self.plugin.generator.diary(self.persona, self.plugin.store.data["personas"]["traveler"]["profile"],
                                          self.plugin.store.data["personas"]["traveler"]["days"][self.day], [], UMO)
        self.assertIn("一百字以内", self.ctx.calls[-1]["system_prompt"])
        schedule = self.plugin.store.data["personas"]["traveler"]["days"][self.day]
        await self.plugin.generator.reply(self.persona, [], schedule, schedule["slots"][0], UMO, [])
        self.assertIn("句尾加喵", self.ctx.calls[-1]["system_prompt"])

    async def test_busy_glance_lets_one_message_through_per_slot(self):
        self.plan("busy", "值班")
        self.plugin.store.settings["busy_reply_probability"] = 1.0
        first = FakeEvent("在吗")
        req = types.SimpleNamespace(system_prompt="人设", conversation=None, extra_user_content_parts=[])
        await self.plugin.intercept_message(first)
        await self.plugin.inject_schedule(first, req)
        self.assertFalse(first.stopped)
        self.assertIn("抽空看了一眼手机", req.extra_user_content_parts[-1].text)
        second = FakeEvent("还在忙吗")
        await self.plugin.intercept_message(second)
        self.assertTrue(second.stopped)
        self.assertIn(UMO, self.plugin.store.data["queues"])

    async def test_busy_glance_off_by_default(self):
        self.plan("busy")
        event = FakeEvent("在吗")
        await self.plugin.intercept_message(event)
        self.assertTrue(event.stopped)

    async def test_next_incident_draw_waits_for_previous_and_respects_daily_max(self):
        record = self.plugin.store.data["personas"]["traveler"]
        self.plugin.store.settings["incident_daily_max"] = 2
        now = time.time()
        self.assertEqual(self.plugin._next_draw("traveler", record, self.day, now), 0)
        incidents = self.plugin.store.data["incidents"]
        first = lottery_id(self.persona, self.day)
        incidents[first] = {"status": "active", "date": self.day}
        self.assertIsNone(self.plugin._next_draw("traveler", record, self.day, now))
        incidents[first] = {"status": "ended", "date": self.day, "started_at": now - 600, "actual_end": now + 60}
        self.assertIsNone(self.plugin._next_draw("traveler", record, self.day, now))
        self.assertEqual(self.plugin._next_draw("traveler", record, self.day, now + 120), 1)
        incidents[lottery_id(self.persona, self.day, 1)] = {"status": "missed", "date": self.day}
        self.assertIsNone(self.plugin._next_draw("traveler", record, self.day, now + 120))

    async def enable_proactive(self):
        self.plugin.store.settings.update(proactive_enabled=True, proactive_sessions=[UMO],
                                          proactive_daily_max=2, proactive_min_gap_minutes=30)
        await self.plugin.intercept_message(FakeEvent("你好"))  # registers the session
        self.plugin.dialogue[UMO]["last_inbound"] = time.time() - 3600
        self.plugin.store.data["proactive"] = {UMO: {"date": self.day, "sent": 0, "last_at": 0,
                                                     "times": [time.time() - 1]}}

    async def test_proactive_rechecks_list_and_ai_after_generation(self):
        await self.enable_proactive()
        async def revoke(*args):
            await self.plugin.web_settings({"proactive_sessions": []})
            return "撤销后不能发"
        self.plugin.generator.proactive = revoke
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.assertEqual(self.plugin.store.settings["proactive_sessions"], [])
        self.assertFalse(self.ctx.sent)

        await self.enable_proactive()
        async def disable(*args):
            self.ctx.get_config = lambda umo: {"provider_settings": {"enable": False}}
            return "关闭后不能发"
        self.plugin.generator.proactive = disable
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.assertFalse(self.ctx.sent)

    async def test_proactive_skips_generation_when_ai_off(self):
        await self.enable_proactive()
        self.ctx.get_config = lambda umo: {"provider_settings": {"enable": False}}
        with patch.object(self.plugin.generator, "proactive") as generate:
            self.plugin._schedule_proactive(time.time())
            await self.plugin.proactive_tasks[UMO]
            generate.assert_not_called()
        self.assertFalse(self.ctx.sent)

    async def test_proactive_sends_once_and_records_history(self):
        await self.enable_proactive()
        self.ctx.sent.clear()
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.assertEqual(len(self.ctx.sent), 1)
        plan = self.plugin.store.data["proactive"][UMO]
        self.assertEqual((plan["sent"], plan["times"]), (1, []))
        self.assertEqual(self.ctx.conversation_manager.pairs[-1][1]["content"], HISTORY_PLACEHOLDER)

    async def test_proactive_skips_when_busy_recently_chatted_or_not_listed(self):
        await self.enable_proactive()
        self.ctx.sent.clear()
        self.plan("busy")
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.plan("free")
        self.plugin.store.data["proactive"][UMO]["times"] = [time.time() - 1]
        self.plugin.dialogue[UMO]["last_inbound"] = time.time()
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.plugin.store.data["proactive"][UMO]["times"] = [time.time() - 1]
        self.plugin.dialogue[UMO]["last_inbound"] = time.time() - 3600
        self.plugin.store.settings["proactive_sessions"] = []
        self.plugin._schedule_proactive(time.time())
        self.assertEqual(self.ctx.sent, [])
        self.assertEqual(len(self.plugin.store.data["proactive"][UMO]["times"]), 1)  # unlisted: not even attempted

    async def test_new_day_plan_is_built_from_free_time(self):
        await self.enable_proactive()
        self.plugin.store.data["proactive"] = {}
        session = self.plugin.store.data["sessions"][UMO]
        tomorrow_safe = time.time()
        self.plugin._proactive_due(UMO, session, tomorrow_safe)
        plan = self.plugin.store.data["proactive"][UMO]
        self.assertEqual(plan["date"], self.day)
        self.assertLessEqual(len(plan["times"]), 2)
        self.assertTrue(all(t > tomorrow_safe for t in plan["times"]))
        self.assertTrue(all(b - a >= timedelta(minutes=30).total_seconds() for a, b in zip(plan["times"], plan["times"][1:])))
