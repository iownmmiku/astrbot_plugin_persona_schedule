"""Message-stage hooks share one session lookup; commands end pending replies' capture."""
from __future__ import annotations

import types
import unittest
from unittest.mock import patch

import test_diary_context
from test_schedule import FakeEvent, NAME, UMO


def command(text="/reset"):
    event = FakeEvent(text)
    event.set_extra("handlers_parsed_params", {"astrbot.builtin_stars.reset": {}})
    return event


class MessageHookTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_diary_context.DiaryContextTests.asyncSetUp
    asyncTearDown = test_diary_context.DiaryContextTests.asyncTearDown
    material = test_diary_context.DiaryContextTests.material

    def rows(self):
        return self.plugin.store.data.get("diary_chat", {}).get("messages", [])

    async def test_capture_and_busy_check_share_one_lookup(self):
        event = FakeEvent("一起吃饭吗")
        with patch.object(self.plugin, "environment", wraps=self.plugin.environment) as lookup:
            await self.plugin.capture_diary_input(event)
            await self.plugin.intercept_message(event)
            self.assertEqual(lookup.call_count, 1)
            self.assertTrue(event.get_extra(NAME + ":diary_capture"))

    async def test_llm_boundary_still_resolves_the_session_again(self):
        event = FakeEvent("一起吃饭吗")
        await self.plugin.capture_diary_input(event)
        await self.plugin.intercept_message(event)
        request = types.SimpleNamespace(conversation=None, extra_user_content_parts=[])
        with patch.object(self.plugin, "environment", wraps=self.plugin.environment) as lookup:
            await self.plugin.inject_schedule(event, request)
            self.assertGreaterEqual(lookup.call_count, 1)  # never the cached message-stage result

    async def test_every_event_gets_its_own_lookup(self):
        with patch.object(self.plugin, "environment", wraps=self.plugin.environment) as lookup:
            for text in ("第一条", "第二条"):
                event = FakeEvent(text)
                await self.plugin.capture_diary_input(event)
                await self.plugin.intercept_message(event)
            self.assertEqual(lookup.call_count, 2)

    async def test_reply_arriving_after_a_command_is_not_diary_material(self):
        event = FakeEvent("重置前的话")
        await self.plugin.capture_diary_input(event)
        self.assertTrue(self.plugin._control(command()))
        await self.plugin.intercept_message(command())
        await self.plugin.capture_diary_response(event, types.SimpleNamespace(completion_text="迟到的回复"))
        self.assertEqual([row["role"] for row in self.rows()], ["user"])

    async def test_replies_without_a_command_in_between_are_kept(self):
        await self.plugin.intercept_message(command())  # earlier commands do not matter
        event = FakeEvent("正常聊天")
        await self.plugin.capture_diary_input(event)
        await self.plugin.capture_diary_response(event, types.SimpleNamespace(completion_text="正常回复"))
        self.assertEqual([row["role"] for row in self.rows()], ["user", "assistant"])

    async def test_commands_in_other_sessions_do_not_matter(self):
        event = FakeEvent("这边在聊")
        await self.plugin.capture_diary_input(event)
        other = command()
        other.unified_msg_origin = UMO + "-other"
        await self.plugin.intercept_message(other)
        await self.plugin.capture_diary_response(event, types.SimpleNamespace(completion_text="照常记录"))
        self.assertEqual([row["role"] for row in self.rows()], ["user", "assistant"])


if __name__ == "__main__":
    unittest.main()
