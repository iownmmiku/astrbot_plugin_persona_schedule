"""Chat control before today's plan exists, and preset dialogues in the plugin's own messages."""
from __future__ import annotations

import asyncio
import copy
import json
import time
import types
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from test_schedule import FakeEvent, UMO
from test_session_safety import SessionCase
from astrbot_plugin_persona_schedule.adaptive import create_adjustment, target_activity

DIALOGS = [{"role": "user", "content": "你是谁？", "_no_save": True},
           {"role": "assistant", "content": "路过的旅人呀。", "_no_save": True}]
PLAIN = [{"role": row["role"], "content": row["content"]} for row in DIALOGS]


class GapCase(SessionCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.gate = asyncio.Event()
        self.attempts, self.error = 0, None
        generate = self.plugin.generator.day

        async def day(*args, **kwargs):
            self.attempts += 1
            await self.gate.wait()
            if self.error:
                raise self.error
            return await generate(*args, **kwargs)

        self.plugin.generator.day = day

    async def asyncTearDown(self):
        self.gate.set()
        await super().asyncTearDown()

    def weekly(self, status, title="每周作息", **extra):
        self.record["profile"]["weekly"] = [{"start": "00:00", "end": "24:00", "title": title, "status": status,
                                             "note": "", "locked": False, "days": list(range(1, 8)), **extra}]

    def forget_today(self):
        self.record["days"].clear()

    async def generated(self):
        self.gate.set()
        await asyncio.wait_for(self.plugin.plan_tasks["traveler"], 5)

    async def tick(self):
        # Never wait here for the generation held back by the test.
        await asyncio.wait_for(super().tick(), 3)

    async def request(self, message="你好"):
        event = await self.say(message)
        req = types.SimpleNamespace(conversation=None, extra_user_content_parts=[])
        if not event.stopped:
            await self.plugin.inject_schedule(event, req)
        return event, "".join(part.text for part in req.extra_user_content_parts)


class PlanGapTests(GapCase):
    async def test_weekly_routine_keeps_a_busy_character_quiet(self):
        self.weekly("busy", "睡觉")
        self.forget_today()
        event = await asyncio.wait_for(self.say("睡了吗"), 1)
        self.assertTrue(event.stopped)
        self.assertEqual(self.queue["messages"][0]["activity"], "睡觉")
        self.assertGreater(self.queue["due"], time.time())
        await asyncio.sleep(0)
        self.assertEqual(self.attempts, 1)
        self.assertEqual(self.record["days"], {})

    async def test_free_routine_replies_with_its_activity(self):
        self.weekly("free", "晨间散步")
        self.forget_today()
        event, context = await self.request()
        self.assertFalse(event.stopped)
        self.assertIn("晨间散步", context)

    async def test_generated_plan_takes_over(self):
        self.weekly("busy", "睡觉")
        self.forget_today()
        await self.say("睡了吗")
        await self.generated()
        self.assertIn(self.day, self.record["days"])
        await self.tick()
        self.assertEqual(self.last_batch(), ["睡了吗"])
        self.assertIsNone(self.queue)

    async def test_failed_generation_keeps_the_routine_and_backs_off(self):
        self.weekly("busy", "睡觉")
        self.forget_today()
        self.error = TimeoutError()
        await self.say("第一条")
        await self.generated()
        self.assertNotIn(UMO, self.plugin.failures)
        self.assertTrue((await self.say("第二条")).stopped)
        await asyncio.sleep(0)
        self.assertEqual((self.attempts, len(self.queue["messages"])), (1, 2))
        self.plugin.failures.clear()
        self.error = None
        await self.say("第三条")
        await self.plugin.plan_tasks["traveler"]
        self.assertIn(self.day, self.record["days"])

    async def test_waiting_messages_do_not_wait_for_the_generation(self):
        self.plan("busy")
        await self.say("昨晚的留言")
        self.weekly("free")
        self.forget_today()
        await self.tick()
        self.assertEqual(self.last_batch(), ["昨晚的留言"])
        self.assertEqual(len(self.ctx.sent), 1)
        await asyncio.sleep(0)
        self.assertEqual(self.attempts, 1)

    async def test_waiting_messages_stay_while_the_routine_is_busy(self):
        self.plan("busy")
        await self.say("昨晚的留言")
        self.queue["due"] = 0
        self.weekly("busy", "睡觉")
        self.forget_today()
        await self.tick()
        self.assertEqual(self.ctx.sent, [])
        self.assertGreater(self.queue["due"], time.time())

    async def test_plan_arriving_while_replying_is_respected(self):
        self.plan("busy")
        await self.say("昨晚的留言")
        self.weekly("free")
        self.forget_today()
        reply = self.plugin.generator.reply

        async def slow_reply(*args, **kwargs):
            await self.generated()
            self.plan("busy", "临时有事")
            return await reply(*args, **kwargs)

        self.plugin.generator.reply = slow_reply
        await self.tick()
        self.assertEqual(self.ctx.sent, [])
        self.assertEqual(len(self.queue["messages"]), 1)

    async def test_slow_plan_does_not_inherit_a_long_busy_wait(self):
        self.weekly("busy", "睡觉")
        self.forget_today()
        await self.say("早")
        await self.generated()
        self.plan("slow")
        self.queue["due"] = time.time() + 6 * 3600
        await self.tick()
        self.assertLessEqual(self.queue["due"], time.time() + self.plugin.store.settings["slow_max_seconds"])

    async def test_plan_removed_during_the_last_check_uses_the_routine(self):
        self.plan("free")
        self.weekly("busy", "睡觉")
        environment, calls = self.plugin.environment, 0

        async def removed(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:  # After both busy checks, right before the request goes out.
                self.forget_today()
            return await environment(*args, **kwargs)

        self.plugin.environment = removed
        event, context = await self.request()
        self.assertEqual((event.stopped, context), (True, ""))
        self.assertEqual(self.queue["messages"][0]["activity"], "睡觉")

    async def test_panel_shows_the_routine_that_is_in_effect(self):
        self.weekly("busy", "睡觉")
        self.assertEqual(self.plugin._persona_runtime("traveler")["current_activity"], "休息")
        self.forget_today()
        runtime = self.plugin._persona_runtime("traveler")
        self.assertEqual((runtime["current_status"], runtime["current_activity"]), ("busy", "睡觉（暂按每周作息）"))
        self.assertIsNone(runtime["next_contact_at"])

    async def test_first_plan_and_edited_persona_still_reply_normally(self):
        self.weekly("busy", "旧人设的作息")
        self.forget_today()
        self.ctx.persona_manager.item["system_prompt"] += "现在换了工作。"
        self.assertFalse((await self.say("你好")).stopped)
        self.plugin.store.data["personas"].clear()
        self.assertFalse((await self.say("你好")).stopped)
        self.assertIsNone(self.queue)

    async def test_urgent_message_can_still_get_a_short_reply(self):
        self.plugin.store.settings["adaptive_enabled"] = True
        self.weekly("busy", "整理仓库")
        self.forget_today()

        async def adaptive(*args, **kwargs):
            return {"action": "brief_exception", "activity_kind": "personal", "importance": "urgent",
                    "delay_minutes": 5, "reason": "需要立即回应", "tone": "concerned", "notice": ""}

        self.plugin.generator.adaptive = adaptive
        event, context = await self.request("我受伤了")
        self.assertFalse(event.stopped)
        self.assertIn("整理仓库", context)


class RoutineScheduleTests(GapCase):
    def routine(self, day):
        return self.plugin._schedule_for(self.persona, day)

    async def test_saved_plan_always_wins(self):
        self.weekly("busy")
        self.assertEqual(self.routine(self.day), self.plugin._cached_schedule(self.persona, self.day))

    async def test_locked_slots_and_events_of_the_day_apply(self):
        self.weekly("free")
        self.forget_today()
        self.record["locked_days"] = {self.day: [{"start": "08:00", "end": "09:00", "title": "复诊", "status": "busy",
                                                  "note": "", "locked": True}]}
        today = date.fromisoformat(self.day)
        self.record["recurrences"] = [{"id": "birthday", "title": "生日", "month": today.month, "day": today.day}]
        self.record["calendars"].clear()  # As on New Year's Day.
        plan = self.routine(self.day)
        self.assertEqual([row["title"] for row in plan["slots"]], ["每周作息", "复诊", "每周作息"])
        self.assertEqual([row["title"] for row in plan["events"]], ["生日"])
        self.assertEqual(self.record["calendars"], {})

    async def test_day_off_uses_the_sunday_routine(self):
        monday = date.fromisoformat(self.day) + timedelta(days=7 - date.fromisoformat(self.day).weekday())
        row = {"start": "00:00", "end": "24:00", "note": "", "locked": False}
        self.record["profile"]["weekly"] = [{**row, "title": "上学", "status": "busy", "days": [1, 2, 3, 4, 5, 6]},
                                            {**row, "title": "在家", "status": "free", "days": [7]}]
        day = monday.isoformat()
        self.assertEqual(self.routine(day)["slots"][0]["title"], "上学")
        self.record["calendars"][day[:4]] = {"year": int(day[:4]), "notes": [], "revision": 1, "events": [
            {"id": "holiday", "title": "假日", "start": day, "end": day, "kind": "holiday", "day_off": True,
             "description": "", "origin": "manual", "source_urls": []}]}
        self.assertEqual(self.routine(day)["slots"][0]["title"], "在家")

    async def test_postponed_bedtime_continues_across_midnight(self):
        self.weekly("busy", "睡觉")
        midnight = datetime.fromisoformat(self.day).replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        yesterday = (midnight - timedelta(days=1)).date().isoformat()
        evening = {"start": "00:00", "end": "23:50", "title": "活动", "status": "free", "note": "", "locked": False}
        self.record["days"] = {yesterday: {**self.record["days"][self.day], "date": yesterday, "slots": [
            evening, {**evening, "start": "23:50", "end": "24:00", "title": "睡觉", "status": "busy"}]}}
        self.plugin.store.settings["adaptive_enabled"] = True
        env = await self.plugin.environment(UMO, "test")
        target = target_activity(self.record["days"][yesterday], midnight - timedelta(minutes=15))
        self.plugin.adjustments[UMO] = create_adjustment(
            {"action": "defer", "activity_kind": "sleep", "importance": "important", "delay_minutes": 20,
             "reason": "再聊一会儿", "tone": "tired", "notice": ""}, target, midnight - timedelta(minutes=15),
            umo=UMO, cid=env["cid"], persona_key=env["persona"]["key"], schedule_revision=1)
        plan = self.routine(self.day)
        for minutes, status in ((5, "free"), (15, "busy")):
            slot = self.plugin._effective_slot(env, plan, plan["slots"][0], midnight + timedelta(minutes=minutes))
            self.assertEqual(slot["status"], status)

    async def test_unusable_routine_falls_back_to_a_normal_reply(self):
        self.forget_today()
        self.record["profile"]["weekly"] = []
        self.assertIsNone(self.routine(self.day))
        self.assertFalse((await self.say("你好")).stopped)


class PresetDialogueTests(SessionCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.history = [{"role": "user", "content": "早"}, {"role": "assistant", "content": "早呀"}]

        async def conversation(umo, cid):
            return types.SimpleNamespace(cid=cid, persona_id="traveler", history=json.dumps(self.history))

        self.ctx.conversation_manager.get_conversation = conversation

    async def deliver(self):
        self.plan("busy")
        await self.say("在吗")
        self.plan("free")
        await self.tick()
        return self.ctx.calls[-1]["contexts"]

    async def test_catch_up_reply_starts_with_the_preset_dialogue(self):
        self.ctx.persona_manager.item["_begin_dialogs_processed"] = copy.deepcopy(DIALOGS)
        self.assertEqual(await self.deliver(), PLAIN + self.history)
        self.assertNotIn("路过的旅人", json.dumps(self.ctx.conversation_manager.pairs, ensure_ascii=False))

    async def test_database_personas_only_carry_plain_texts(self):
        self.ctx.persona_manager.item["begin_dialogs"] = [row["content"] for row in DIALOGS]
        self.assertEqual(await self.deliver(), PLAIN + self.history)

    async def test_malformed_dialogues_are_ignored_like_astrbot_does(self):
        for value in (["只有一句"], ["你好", None], "文字", [1, 2]):
            with self.subTest(value=value):
                self.ctx.persona_manager.item["begin_dialogs"] = value
                self.assertEqual(await self.deliver(), self.history)

    async def test_proactive_message_and_notice_use_them_too(self):
        self.ctx.persona_manager.item["_begin_dialogs_processed"] = copy.deepcopy(DIALOGS)
        env = await self.plugin.environment(UMO, "test")
        schedule = self.record["days"][self.day]
        generator, slot = self.plugin.generator, schedule["slots"][0]
        await generator.proactive(env["persona"], schedule, slot, UMO, self.plugin._history(env))
        self.assertEqual(self.ctx.calls[-1]["contexts"], PLAIN + self.history)
        await generator.transition_notice(env["persona"], schedule, {"slot": slot}, UMO)
        self.assertEqual(self.ctx.calls[-1]["contexts"], PLAIN)

    async def test_dialogues_change_neither_the_plan_nor_the_real_history(self):
        self.ctx.persona_manager.item["_begin_dialogs_processed"] = copy.deepcopy(DIALOGS)
        env = await self.plugin.environment(UMO, "test")
        self.assertEqual(env["persona"]["key"], self.persona["key"])
        self.assertIsNotNone(self.plugin._ready_plan(env["persona"]))
        self.assertEqual(self.plugin._history(env), self.history)


if __name__ == "__main__":
    unittest.main()
