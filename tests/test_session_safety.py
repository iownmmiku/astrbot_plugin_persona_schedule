"""One failed send, a persona edit or a stray event must not cost messages or hand-made plans."""
from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
import time
import types
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from test_schedule import FakeConfig, FakeContext, FakeEvent, PersonaSchedule, Store, UMO, profile
from astrbot_plugin_persona_schedule.backups import create_backup


def component(name):
    return type(name, (), {})()


class SessionCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = FakeContext()
        with patch("astrbot_plugin_persona_schedule.main.StarTools.get_data_dir", return_value=self.temp.name):
            self.plugin = PersonaSchedule(self.ctx, FakeConfig())
        self.plugin.store.settings.update(enabled=True, all_chats_enabled=True, adaptive_enabled=False,
                                          transition_notice_enabled=False)
        self.persona = await self.plugin._persona("traveler")
        await self.plugin.ensure(self.persona, UMO)
        self.day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()

    async def asyncTearDown(self):
        await self.plugin.terminate()

    @property
    def record(self):
        return self.plugin.store.data["personas"]["traveler"]

    @property
    def queue(self):
        return self.plugin.store.data["queues"].get(UMO)

    def plan(self, status, title="活动"):
        self.record["days"][self.day]["slots"] = [{"start": "00:00", "end": "24:00", "title": title,
                                                   "status": status, "note": "", "locked": False}]

    async def say(self, message, **attributes):
        event = FakeEvent(message)
        for key, value in attributes.items():
            setattr(event, key, value)
        await self.plugin.intercept_message(event)
        return event

    async def tick(self):
        self.plugin.failures.clear()
        await self.plugin._session_tick(UMO, self.plugin.store.data["sessions"][UMO])

    def last_batch(self):
        return [row["text"] for row in json.loads(self.ctx.calls[-1]["prompt"])["queued_messages"]]


class HeldBatchTests(SessionCase):
    async def fail_one_send(self):
        self.plan("busy")
        await self.say("第一条")
        self.plan("free")
        self.ctx.send_error = True
        await self.tick()
        self.ctx.send_error = False
        self.assertEqual(self.queue["delivery"], "uncertain")

    async def test_review_survives_switch_and_only_retries_in_original_chat(self):
        await self.fail_one_send()
        self.ctx.conversation_manager.cid = "conv-2"
        self.plugin.store.enqueue(UMO, "conv-2", self.persona["key"], "u", "新", time.time(), time.time(), "busy")
        rows = (await self.plugin.web_state({}))["queues"]
        review = next(row for row in rows if row["review"])
        self.assertEqual(review["cid"], "conv-1")
        request = dict(review, action="retry")
        with self.assertRaisesRegex(ValueError, "切回"):
            await self.plugin.web_queue(request)
        self.assertEqual(self.queue["messages"][0]["text"], "新")
        self.assertIn(review["review"], Store(self.temp.name).reviews)
        await self.plugin.web_queue({"umo": UMO, "action": "clear"})
        self.ctx.conversation_manager.cid = "conv-1"
        await self.plugin.web_queue(request)
        await self.tick()
        self.assertEqual(self.last_batch(), ["第一条"])
        self.assertFalse(self.plugin.store.reviews)

    async def test_clear_held_preserves_new_and_rejects_stale_page(self):
        await self.fail_one_send()
        stale = (await self.plugin.web_state({}))["queues"][0]
        self.plan("busy")
        await self.say("新")
        with self.assertRaisesRegex(ValueError, "刷新"):
            await self.plugin.web_queue(dict(stale, action="clear"))
        await self.plugin.web_queue({"umo": UMO, "action": "clear", "scope": "held"})
        self.assertEqual([row["text"] for row in self.queue["messages"]], ["新"])

    async def test_queue_limit_does_not_evict_held_rows(self):
        await self.fail_one_send()
        store = self.plugin.store
        store.settings["queue_limit"] = 5
        for i in range(7):
            store.enqueue(UMO, "conv-1", self.persona["key"], "u", str(i), time.time(), time.time(), "busy")
        self.assertTrue(self.queue["messages"][0]["held"])
        self.assertEqual(self.queue["dropped"], 2)
        self.assertEqual(len(self.queue["messages"]), 6)

    async def test_session_ai_off_blocks_proactive_before_generation(self):
        self.plan("free")
        await self.say("你好")
        p = self.plugin
        p.store.settings.update(proactive_enabled=True, proactive_sessions=[UMO])
        p.dialogue[UMO]["last_inbound"] = time.time() - 86400
        p.store.data["proactive"] = {UMO: {"date": self.day, "sent": 0, "times": [time.time() - 1]}}
        module = types.ModuleType("astrbot.core.star.session_llm_manager")
        module.SessionServiceManager = types.SimpleNamespace(is_llm_enabled_for_session=AsyncMock(return_value=False))
        with patch.dict(sys.modules, {"astrbot.core": types.ModuleType("astrbot.core"),
                                      "astrbot.core.star": types.ModuleType("astrbot.core.star"),
                                      "astrbot.core.star.session_llm_manager": module}), patch.object(p.generator, "proactive") as generate:
            p._schedule_proactive(time.time())
            await p.proactive_tasks[UMO]
            module.SessionServiceManager.is_llm_enabled_for_session.assert_awaited_once_with(UMO)
            generate.assert_not_called()
        self.assertFalse(self.ctx.sent)

    async def test_review_expires_without_touching_new_queue(self):
        await self.fail_one_send()
        store = self.plugin.store
        self.queue["messages"][0]["at"] = 1
        store.enqueue(UMO, "conv-2", self.persona["key"], "u", "新", time.time(), time.time(), "busy")
        self.assertEqual(store.prune_expired(time.time()), 1)
        self.assertFalse(store.reviews)
        self.assertEqual(len(self.queue["messages"]), 1)

    async def test_tomorrow_uses_background_budget_and_slots(self):
        p = self.plugin
        runtime = p.generator.runtime
        usage = p.store.data["model_usage"]["days"][runtime._date()]
        p.store.settings.update(daily_background_call_limit=1, auto_schedule_enabled=False)
        usage["background_calls"] = 1
        tomorrow = (date.fromisoformat(self.day) + timedelta(days=1)).isoformat()
        self.ctx.calls.clear()
        p._prepare_next_day(self.persona, UMO, tomorrow)
        await p.plan_tasks["traveler"]
        self.assertFalse(self.ctx.calls)
        self.assertNotIn(tomorrow, self.record["days"])
        p.failures.clear()
        p.store.settings["daily_background_call_limit"] = 0
        async with runtime.limiter.slot(background=True), runtime.limiter.slot(background=True):
            p._prepare_next_day(self.persona, UMO, tomorrow)
            for _ in range(20):
                await asyncio.sleep(0)
                if runtime.limiter.waiters:
                    break
            self.assertTrue(runtime.limiter.waiters)
            self.assertTrue(runtime.limiter.waiters[0]["background"])
            self.assertFalse(self.ctx.calls)
        await p.plan_tasks["traveler"]
        self.assertIn(tomorrow, self.record["days"])
        self.assertGreater(p.store.data["model_usage"]["days"][runtime._date()]["background_calls"], 1)

    async def test_chat_continues_after_an_uncertain_send(self):
        await self.fail_one_send()
        self.assertFalse((await self.say("空闲时的新消息")).stopped)
        await self.tick()
        self.assertEqual(self.ctx.sent, [])
        self.assertEqual([row["text"] for row in self.queue["messages"]], ["第一条"])

    async def test_later_busy_messages_form_their_own_batch(self):
        await self.fail_one_send()
        self.plan("busy")
        self.assertTrue((await self.say("忙碌时的新消息")).stopped)
        self.assertGreater(self.queue["due"], time.time())
        self.plan("free")
        await self.tick()
        self.assertEqual(len(self.ctx.sent), 1)
        self.assertEqual(self.last_batch(), ["忙碌时的新消息"])
        self.assertEqual([row["text"] for row in self.queue["messages"]], ["第一条"])
        self.assertEqual(self.queue["delivery"], "uncertain")
        self.assertIn("核对", self.queue["reason"])
        await self.tick()
        self.assertEqual(len(self.ctx.sent), 1)

    async def test_manual_retry_releases_the_held_batch(self):
        await self.fail_one_send()
        await self.plugin.web_queue({"umo": UMO, "action": "retry"})
        await self.tick()
        self.assertEqual(self.last_batch(), ["第一条"])
        self.assertIsNone(self.queue)

    async def test_state_reports_held_messages_next_to_new_ones(self):
        await self.fail_one_send()
        self.plan("busy")
        await self.say("新消息")
        row = (await self.plugin.web_state({}))["queues"][0]
        self.assertEqual((row["count"], row["held"], row["delivery"]), (2, 1, "pending"))
        self.assertIn("核对", row["held_reason"])

    async def test_unmatched_platform_still_retries_the_same_batch(self):
        self.plan("busy")
        await self.say("第一条")
        self.plan("free")
        self.ctx.send_result = False
        await self.tick()
        self.assertEqual(self.queue["delivery"], "pending")
        self.ctx.send_result = True
        self.queue.update(due=0, retry_after=0)
        await self.tick()
        self.assertEqual(self.last_batch(), ["第一条"])
        self.assertIsNone(self.queue)

    async def test_state_file_error_before_sending_keeps_the_batch_waiting(self):
        self.plan("busy")
        await self.say("第一条")
        self.plan("free")
        original = self.plugin._send_health

        def failing(umo, status, **kwargs):
            if status == "sending":
                raise OSError("disk full")
            return original(umo, status, **kwargs)

        with patch.object(self.plugin, "_send_health", side_effect=failing):
            await self.tick()
        self.assertEqual((self.ctx.sent, self.queue["delivery"]), ([], "pending"))
        await self.tick()
        self.assertEqual(self.last_batch(), ["第一条"])
        self.assertIsNone(self.queue)

    async def test_held_messages_still_expire(self):
        await self.fail_one_send()
        self.plan("busy")
        await self.say("新消息")
        self.queue["messages"][1]["at"] = 1
        self.plugin.store.prune_expired(time.time())
        self.assertEqual(self.queue["delivery"], "uncertain")
        self.queue["messages"][0]["at"] = 1
        self.plugin.store.prune_expired(time.time())
        self.assertIsNone(self.queue)

    async def test_crash_while_sending_holds_only_the_batch_in_flight(self):
        self.plan("busy")
        await self.say("第一条")
        self.plan("free")

        async def crash(umo, chain):
            self.plan("busy")
            await self.say("发送途中的新消息")
            raise SystemExit

        self.ctx.send_message = crash
        with self.assertRaises(SystemExit):
            await self.tick()
        queue = Store(self.temp.name).data["queues"][UMO]
        self.assertEqual([(row["text"], bool(row.get("held"))) for row in queue["messages"]],
                         [("第一条", True), ("发送途中的新消息", False)])
        self.assertEqual(queue["delivery"], "pending")

    async def test_state_saved_by_an_older_version_is_not_resent(self):
        for delivery in ("uncertain", "sending"):
            with self.subTest(delivery=delivery):
                self.plan("busy")
                await self.say("旧版本留言")
                self.queue["delivery"] = delivery
                self.plugin.store.save()
                queue = Store(self.temp.name).data["queues"][UMO]
                self.assertTrue(all(row["held"] for row in queue["messages"]))
                self.assertEqual(queue["delivery"], "uncertain")

    async def test_messages_wait_out_a_disabled_persona(self):
        self.plan("busy")
        await self.say("第一条")
        self.plan("free")
        with patch.object(self.ctx.persona_manager, "resolve_selected_persona",
                          AsyncMock(return_value=("[%None]", None, None, False))):
            await self.tick()
        self.assertEqual(self.queue["delivery"], "paused")
        await self.tick()
        self.assertEqual(self.last_batch(), ["第一条"])
        self.assertIsNone(self.queue)

    async def test_queue_of_another_conversation_does_not_block_this_one(self):
        self.plan("busy")
        await self.say("旧对话留言")
        self.plan("free")
        self.ctx.conversation_manager.cid = "conv-2"
        self.assertFalse((await self.say("新对话消息")).stopped)
        await self.tick()
        self.assertEqual(self.ctx.sent, [])

    async def test_switching_back_resumes_messages_of_the_old_conversation(self):
        histories = {"conv-1": json.dumps([{"role": "user", "content": "早"}]), "conv-2": "[]"}

        async def conversation(umo, cid):
            return types.SimpleNamespace(cid=cid, persona_id="traveler", history=histories[cid])

        self.ctx.conversation_manager.get_conversation = conversation
        self.plan("busy")
        await self.say("旧对话留言")
        self.plan("free")
        self.ctx.conversation_manager.cid = "conv-2"
        await self.say("新对话消息")
        await self.tick()
        self.assertEqual((self.ctx.sent, self.queue["delivery"]), ([], "paused"))
        self.ctx.conversation_manager.cid = "conv-1"
        await self.tick()
        self.assertEqual(self.last_batch(), ["旧对话留言"])
        self.assertIsNone(self.queue)

    async def test_restored_backup_never_replays_but_chat_continues(self):
        self.plan("busy")
        await self.say("备份里的旧留言")
        create_backup(self.plugin.store)
        self.plugin.store.path.unlink()
        restored = Store(self.temp.name)
        restored.settings["enabled"] = True
        self.plugin.store.data["queues"] = restored.data["queues"]
        self.assertEqual(self.queue["delivery"], "paused")
        self.plan("free")
        self.assertFalse((await self.say("恢复后的新消息")).stopped)
        await self.tick()
        self.assertEqual(self.ctx.sent, [])
        self.assertEqual(self.queue["delivery"], "paused")


class PersonaEditTests(SessionCase):
    RULE = {"id": "birthday", "title": "生日", "kind": "anniversary", "calendar": "gregorian", "month": 5, "day": 1,
            "duration_days": 1, "leap_policy": "skip", "mapping": "", "description": "", "day_off": False,
            "enabled": True, "start_year": None, "end_year": None}

    async def save(self, kind, value, day=None):
        return await self.plugin.web_save({"persona_id": "traveler", "kind": kind, "date": day or self.day, "value": value})

    async def add_manual_plans(self):
        self.later = (date.fromisoformat(self.day) + timedelta(days=3)).isoformat()
        await self.plugin.web_save_recurrences({"persona_id": "traveler", "rules": [self.RULE]})
        await self.plugin.ensure(self.persona, UMO)
        await self.save("day", {"summary": "手工安排", "slots": [
            {"start": "00:00", "end": "12:00", "title": "手工活动", "status": "busy", "note": "", "locked": True},
            {"start": "12:00", "end": "24:00", "title": "休息", "status": "free", "note": ""}]}, self.later)

    async def edit_persona(self, suffix="。"):
        item = self.ctx.persona_manager.item
        self.ctx.persona_manager.item = {**item, "system_prompt": item["system_prompt"] + suffix}
        self.persona = await self.plugin._persona("traveler")
        return self.persona

    async def test_small_persona_edit_keeps_hand_made_plans(self):
        await self.add_manual_plans()
        self.record["days"][self.day]["summary"] = "模型写的旧安排"
        self.record["profile"]["identity"] = "模型写的旧身份"
        await self.edit_persona()
        await self.plugin.ensure(self.persona, UMO)
        self.assertEqual(self.record["key"], self.persona["key"])
        self.assertEqual([row["id"] for row in self.record["recurrences"]], ["birthday"])
        self.assertEqual(self.record["days"][self.later]["summary"], "手工安排")
        self.assertIn(self.later, self.record["locked_days"])
        self.assertEqual(self.record["days"][self.day]["summary"], "旅人的一天")
        self.assertEqual(self.record["profile"]["identity"], "旅人")
        self.assertEqual(Store(self.temp.name).data["personas"]["traveler"], self.record)

    async def test_hand_edited_profile_and_year_survive_a_persona_edit(self):
        await self.save("profile", {**profile(world="original"), "lifestyle": "手工习惯"})
        await self.plugin.ensure(self.persona, UMO)
        await self.save("calendar", [{"title": "手工节日", "start": self.day, "end": self.day, "kind": "festival"}])
        await self.edit_persona()
        self.ctx.calls.clear()
        await self.plugin.ensure(self.persona, UMO)
        self.assertEqual(self.record["profile"]["lifestyle"], "手工习惯")
        self.assertEqual([row["title"] for row in self.record["calendars"][self.day[:4]]["events"]], ["手工节日"])
        self.assertEqual(len(self.ctx.calls), 1)  # only today's plan is written again

    async def test_profile_rebuilt_by_the_model_is_no_longer_hand_made(self):
        await self.save("profile", {**profile(world="original"), "lifestyle": "手工习惯"})
        await self.plugin.ensure(self.persona, UMO, force="profile")
        self.record["profile"]["lifestyle"] = "模型写的旧习惯"
        await self.edit_persona()
        await self.plugin.ensure(self.persona, UMO)
        self.assertEqual(self.record["profile"]["lifestyle"], "按人设生活")

    async def test_everything_hand_made_still_moves_to_the_new_persona(self):
        await self.save("profile", {**profile(world="original"), "lifestyle": "手工习惯"})
        await self.plugin.ensure(self.persona, UMO)
        await self.save("calendar", [])
        await self.save("day", {"summary": "手工今天", "slots": self.record["profile"]["weekly"]})
        await self.edit_persona()
        self.ctx.calls.clear()
        _, _, schedule = await self.plugin.ensure(self.persona, UMO)
        self.assertEqual((schedule["summary"], self.ctx.calls), ("手工今天", []))
        self.assertEqual(self.record["key"], self.persona["key"])

    async def test_plan_before_the_edit_can_be_restored(self):
        await self.add_manual_plans()
        self.record["days"][self.day]["summary"] = "改人设前的今天"
        await self.edit_persona()
        await self.plugin.ensure(self.persona, UMO)
        entries = (await self.plugin.web_history({"persona_id": "traveler"}))["entries"]
        saved = [row for row in entries if row["kind"] == "persona"]
        self.assertEqual([row["can_restore"] for row in saved], [True])
        await self.plugin.web_restore({"persona_id": "traveler", "id": saved[0]["id"]})
        self.assertEqual(self.record["days"][self.day]["summary"], "改人设前的今天")
        self.assertEqual(self.record["key"], self.persona["key"])

    async def test_failed_rebuild_or_save_leaves_plan_and_history_alone(self):
        await self.add_manual_plans()
        before = copy.deepcopy((self.record, self.plugin.store.data["edit_history"]))
        await self.edit_persona()
        with patch.object(self.plugin.generator, "profile", AsyncMock(side_effect=RuntimeError("offline"))):
            with self.assertRaises(RuntimeError):
                await self.plugin.ensure(self.persona, UMO)
        self.assertEqual((self.record, self.plugin.store.data["edit_history"]), before)
        with patch.object(self.plugin.store, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await self.plugin.ensure(self.persona, UMO)
        self.assertEqual((self.record, self.plugin.store.data["edit_history"]), before)

    async def test_manual_save_right_after_the_edit_does_not_drop_the_rest(self):
        await self.add_manual_plans()
        await self.edit_persona()
        rules = await self.plugin.web_recurrences({"persona_id": "traveler", "date": self.day})
        self.assertEqual([row["id"] for row in rules["rules"]], ["birthday"])
        other = (date.fromisoformat(self.day) + timedelta(days=5)).isoformat()
        await self.save("day", {"summary": "另一天", "slots": self.record["days"][self.later]["slots"]}, other)
        self.assertEqual({self.later, other} - set(self.record["days"]), set())
        self.assertEqual([row["id"] for row in self.record["recurrences"]], ["birthday"])
        history = self.plugin.store.data["edit_history"]["traveler"]
        self.assertIn("persona", [row["kind"] for row in history])

    async def test_kept_days_follow_the_new_timezone(self):
        await self.add_manual_plans()
        await self.edit_persona()
        with patch.object(self.plugin.generator, "profile", AsyncMock(
                return_value={**profile(world="original"), "timezone": "Asia/Tokyo"})):
            await self.plugin.ensure(self.persona, UMO)
        self.assertEqual(self.record["days"][self.later]["timezone"], "Asia/Tokyo")

    async def test_hand_edits_made_before_upgrading_are_recognised(self):
        await self.save("profile", {**profile(world="original"), "lifestyle": "旧版手工习惯"})
        self.record.pop("profile_origin", None)
        self.plugin.store.data.pop("profile_origin_migrated", None)
        self.plugin.store.save()
        with patch("astrbot_plugin_persona_schedule.main.StarTools.get_data_dir", return_value=self.temp.name):
            self.plugin = PersonaSchedule(self.ctx, FakeConfig())
        await self.edit_persona()
        await self.plugin.ensure(self.persona, UMO)
        self.assertEqual(self.record["profile"]["lifestyle"], "旧版手工习惯")


class AnswerableTests(SessionCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.plan("busy")

    def configure(self, **settings):
        self.ctx.get_config = lambda umo: {"wake_prefix": ["/"], "provider_settings": settings}

    async def assert_ignored(self, message="你好", **attributes):
        event = await self.say(message, **attributes)
        self.assertFalse(event.stopped)
        self.assertIsNone(self.queue)

    async def test_platform_notices_are_not_messages(self):
        for parts in ([], [component("Poke")]):  # recall / typing, then a poke
            with self.subTest(parts=parts):
                await self.assert_ignored("", message_obj=types.SimpleNamespace(message=parts))

    async def test_media_without_text_still_waits_for_a_reply(self):
        for name in ("Record", "Video", "File", "Reply", "Image"):
            with self.subTest(name=name):
                event = await self.say("", message_obj=types.SimpleNamespace(message=[component(name)]))
                self.assertTrue(event.stopped)

    async def test_private_message_without_required_wake_word(self):
        await self.assert_ignored(is_at_or_wake_command=False)

    async def test_ai_switched_off_for_the_bot(self):
        self.configure(enable=False)
        await self.assert_ignored()

    async def test_default_reply_suppressed_by_another_plugin(self):
        await self.assert_ignored(call_llm=True)

    async def test_extra_ai_wake_prefix(self):
        self.configure(enable=True, wake_prefix="/ai")
        await self.assert_ignored("你好")
        self.assertTrue((await self.say("ai 你好")).stopped)

    async def test_ai_switched_off_for_this_session_also_holds_waiting_messages(self):
        self.assertTrue((await self.say("关闭前的留言")).stopped)
        module = types.ModuleType("astrbot.core.star.session_llm_manager")
        module.SessionServiceManager = types.SimpleNamespace(is_llm_enabled_for_session=AsyncMock(return_value=False))
        with patch.dict(sys.modules, {"astrbot.core": types.ModuleType("astrbot.core"),
                                      "astrbot.core.star": types.ModuleType("astrbot.core.star"),
                                      "astrbot.core.star.session_llm_manager": module}):
            self.assertFalse((await self.say("关闭后的消息")).stopped)
            self.plan("free")
            await self.tick()
            self.assertEqual(self.ctx.sent, [])
            self.assertIn("AI", self.queue["reason"])
        await self.tick()
        self.assertEqual(self.last_batch(), ["关闭前的留言"])


if __name__ == "__main__":
    unittest.main()
