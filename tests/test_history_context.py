"""Chat history handed to models, using the row shapes AstrBot really stores.

AstrBot saves a user message as a list of content parts as soon as a request
carried any extra part (this plugin always adds one), always saves its own
replies as lists, and keeps tool rows and WebChat checkpoints in between.
"""
from __future__ import annotations

import json
import tempfile
import time
import types
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import AsyncMock, patch

from test_schedule import FakeConfig, FakeContext, FakeEvent, PersonaSchedule, UMO
import test_adaptive as adaptive
from astrbot_plugin_persona_schedule.adaptive import target_activity
from astrbot_plugin_persona_schedule.interaction import InteractionMixin


def part(value):
    return {"type": "text", "text": value}


def said(role, value):
    return {"role": role, "content": [part(value)]}


def tool_turn(index):
    call = {"id": f"c{index}", "type": "function", "function": {"name": "search", "arguments": "{}"}}
    return [said("user", f"问{index}"),
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": f"c{index}", "content": "工具原文" * 300},
            {"role": "assistant", "content": [{"type": "think", "think": "内部思考"}, part(f"答{index}")]},
            {"role": "_checkpoint", "content": {"id": f"cp{index}"}}]


def recent(history):
    return InteractionMixin._history({"conversation": types.SimpleNamespace(history=history)})


class RecentDialogueTests(unittest.TestCase):
    def test_part_lists_become_plain_text_for_both_sides(self):
        self.assertEqual(recent(json.dumps([said("user", "早"), said("assistant", "早呀")])),
                         [{"role": "user", "content": "早"}, {"role": "assistant", "content": "早呀"}])

    def test_tools_checkpoints_and_thoughts_neither_leak_nor_use_up_the_limit(self):
        rows = recent([row for index in range(10) for row in tool_turn(index)])
        self.assertEqual([row["content"] for row in rows],
                         [f"{side}{index}" for index in range(4, 10) for side in ("问", "答")])

    def test_text_around_a_tool_call_stays_one_assistant_message(self):
        turn = tool_turn(1)
        turn[1]["content"] = [part("我查一下")]
        self.assertEqual(recent(turn), [{"role": "user", "content": "问1"},
                                        {"role": "assistant", "content": "我查一下\n答1"}])

    def test_media_is_marked_but_its_data_is_not_resent(self):
        rows = recent([{"role": "user", "content": [part("看这个"),
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
            {"role": "user", "content": [part("[图片]"),
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}])
        self.assertEqual([row["content"] for row in rows], ["看这个\n[图片]", "[图片]"])

    def test_unreadable_or_malformed_history_is_empty(self):
        for value in (None, "", "not json", "{}", 3, [None, "x", {"role": "user"}, {"role": "user", "content": [None, 3]},
                                                     {"role": "assistant", "content": "  "}]):
            with self.subTest(value=value):
                self.assertEqual(recent(value), [])


class AdaptiveHistoryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = adaptive.AdaptiveGeneratorTests.asyncSetUp
    asyncTearDown = adaptive.AdaptiveGeneratorTests.asyncTearDown

    async def test_decision_sees_both_sides_without_identifiers(self):
        self.context.llm_generate = AsyncMock(return_value=types.SimpleNamespace(
            completion_text=json.dumps(adaptive.decision("keep", 0))))
        reminder = part("<system_reminder>User ID: 10001, Nickname: 某人</system_reminder>")
        history = [{"role": "user", "content": [part("今天好累"), reminder]}, said("assistant", "辛苦了"),
                   {"role": "user", "content": [reminder]}]
        day = adaptive.day()
        await self.generator.adaptive({"prompt": "角色"}, adaptive.fixtures.profile(), day,
                                      target_activity(day, adaptive.at()), "再聊会儿", recent(history))
        prompt = self.context.llm_generate.await_args.kwargs["prompt"]
        self.assertEqual(json.loads(prompt)["recent_conversation"],
                         [{"role": "user", "content": "今天好累"}, {"role": "assistant", "content": "辛苦了"}])
        self.assertNotIn("10001", prompt)


class DeliveryHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = FakeContext()
        with patch("astrbot_plugin_persona_schedule.main.StarTools.get_data_dir", return_value=self.temp.name):
            self.plugin = PersonaSchedule(self.ctx, FakeConfig())
        self.plugin.store.settings.update(enabled=True, all_chats_enabled=True, adaptive_enabled=False)
        self.history = json.dumps([row for index in range(10) for row in tool_turn(index)])

        async def conversation(umo, cid):
            return types.SimpleNamespace(cid=cid, persona_id="traveler", history=self.history)

        self.ctx.conversation_manager.get_conversation = conversation
        self.persona = await self.plugin._persona("traveler")
        await self.plugin.ensure(self.persona, UMO)

    def plan(self, status):
        record = self.plugin.store.data["personas"]["traveler"]
        today = datetime.now(ZoneInfo(record["profile"]["timezone"])).date().isoformat()
        record["days"][today]["slots"] = [{"start": "00:00", "end": "24:00", "title": "活动", "status": status,
                                           "note": "", "locked": False}]
        return today

    def assert_clean_contexts(self):
        contexts = self.ctx.calls[-1]["contexts"]
        self.assertEqual([row["content"] for row in contexts],
                         [f"{side}{index}" for index in range(4, 10) for side in ("问", "答")])
        self.assertTrue(all(set(row) == {"role", "content"} for row in contexts))

    async def test_batched_reply_gets_spoken_lines_only(self):
        self.plan("busy")
        await self.plugin.intercept_message(FakeEvent("忙完了吗"))
        self.plan("free")
        self.plugin.store.data["queues"][UMO]["due"] = time.time() - 1
        await self.plugin._session_tick(UMO, self.plugin.store.data["sessions"][UMO])
        self.assertEqual(len(self.ctx.sent), 1)
        self.assert_clean_contexts()

    async def test_proactive_message_gets_spoken_lines_only(self):
        today = self.plan("free")
        self.plugin.store.settings.update(proactive_enabled=True, proactive_sessions=[UMO])
        await self.plugin.intercept_message(FakeEvent("你好"))
        self.plugin.dialogue[UMO]["last_inbound"] = time.time() - 86400
        self.plugin.store.data["proactive"] = {UMO: {"date": today, "sent": 0, "last_at": 0,
                                                     "times": [time.time() - 1]}}
        self.plugin._schedule_proactive(time.time())
        await self.plugin.proactive_tasks[UMO]
        self.assertEqual(len(self.ctx.sent), 1)
        self.assert_clean_contexts()


if __name__ == "__main__":
    unittest.main()
