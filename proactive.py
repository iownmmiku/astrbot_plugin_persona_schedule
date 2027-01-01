"""Optional character-initiated messages in explicitly listed sessions."""
from __future__ import annotations

import inspect
import random
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from astrbot.api.event import MessageChain

from .reply_scope import ai_enabled
from .adaptive import policy_kind
from .core import allowed, digest, minute, slot_at

HISTORY_PLACEHOLDER = "[角色主动发起的消息，非用户消息]"


def plan_times(schedule, now, count, gap_minutes, rng=random):
    """Pick up to ``count`` future free (non-sleep) minutes, ``gap`` apart."""
    zone = ZoneInfo(schedule["timezone"])
    local = datetime.fromtimestamp(now, zone)
    if schedule["date"] != local.date().isoformat():
        return []
    earliest = local.hour * 60 + local.minute + 1
    day_start = datetime.fromisoformat(schedule["date"]).replace(tzinfo=zone)
    candidates = []
    for row in schedule.get("slots", []):
        if row.get("status") != "free" or policy_kind(row) == "sleep":
            continue
        candidates.extend(range(max(minute(row["start"]), earliest), minute(row["end"], end=True)))
    rng.shuffle(candidates)
    chosen = []
    for value in candidates:
        if len(chosen) >= count:
            break
        if all(abs(value - other) >= gap_minutes for other in chosen):
            chosen.append(value)
    return sorted((day_start + timedelta(minutes=value)).timestamp() for value in chosen)


class ProactiveMixin:
    def _proactive_plans(self):
        return self.store.data.setdefault("proactive", {})

    def _schedule_proactive(self, now):
        settings = self.store.settings
        if not settings.get("proactive_enabled"):
            return
        tasks = self.__dict__.setdefault("proactive_tasks", {})
        for umo in settings.get("proactive_sessions", []):
            session = self.store.data["sessions"].get(umo)
            # An empty list never means "all chats"; scope control still applies.
            if not session or not allowed(settings, umo):
                continue
            if umo in tasks and not tasks[umo].done():
                continue
            if self.failures.get("proactive:" + umo, 0) > now or not self._proactive_due(umo, session, now):
                continue
            tasks[umo] = self._spawn(self._proactive_send(umo, session), "schedule-proactive-" + digest(umo))

    def _proactive_due(self, umo, session, now):
        record = self.store.data["personas"].get(session.get("persona_id", ""), {})
        profile = record.get("profile")
        if not profile:
            return False
        today = datetime.fromtimestamp(now, ZoneInfo(profile["timezone"])).date().isoformat()
        plans = self._proactive_plans()
        plan = plans.get(umo)
        if not plan or plan.get("date") != today:
            schedule = self._cached_schedule({"id": session["persona_id"], "key": record["key"]}, today, now)
            if not schedule:
                return False
            settings = self.store.settings
            plan = {"date": today, "sent": 0, "last_at": (plan or {}).get("last_at", 0),
                    "times": plan_times(schedule, now, settings["proactive_daily_max"],
                                        settings["proactive_min_gap_minutes"])}
            plans[umo] = plan
            self.store.save()
        return bool(plan["times"]) and plan["times"][0] <= now

    async def _proactive_send(self, umo, session):
        plan = self._proactive_plans()[umo]
        plan["times"].pop(0)  # One chance per planned time; failures never retry it.
        self.store.save()
        try:
            env = await self.environment(umo, session.get("platform", ""))
            if not env or not env["cid"] or not await ai_enabled(self._config(umo), umo):
                return
            reason = self._proactive_blocked(env, plan)
            if reason:
                return
            profile = self.store.data["personas"][env["persona"]["id"]]["profile"]
            now = datetime.now(ZoneInfo(profile["timezone"]))
            schedule = self._cached_schedule(env["persona"], now.date().isoformat(), now)
            slot, _ = slot_at(schedule, now)
            slot = self._effective_slot(env, schedule, slot, now)
            with self.generator.task_scope("proactive", background=True):
                message = await self.generator.proactive(env["persona"], schedule, slot, umo, self._history(env))
            current = await self.environment(umo, session.get("platform", ""))
            if (not current or (current["cid"], current["persona"]["key"]) != (env["cid"], env["persona"]["key"])
                    or not await ai_enabled(self._config(umo), umo)
                    or self._proactive_blocked(current, plan)):
                return
            accepted = await self.context.send_message(umo, MessageChain().message(message))
            if accepted is False:
                self.store.log("主动消息未能发送：没有匹配到可主动发送的平台", defer=True)
                return
            plan["sent"] += 1
            plan["last_at"] = time.time()
            self._mark_outbound(env)
            self.store.save()
            self.store.log("角色主动发出了一条消息", defer=True)
            try:
                result = self.context.conversation_manager.add_message_pair(env["cid"],
                    {"role": "user", "content": HISTORY_PLACEHOLDER}, {"role": "assistant", "content": message})
                if inspect.isawaitable(result):
                    await result
            except Exception:
                self.store.log("主动消息已发送，写入对话历史失败", defer=True)
        except Exception as exc:
            self._report_failure("proactive:" + umo, exc)

    def _proactive_blocked(self, env, plan):
        """Return why a planned message should be skipped right now, or ''."""
        settings, umo = self.store.settings, env["umo"]
        if (not settings.get("enabled") or not settings.get("proactive_enabled")
                or umo not in settings.get("proactive_sessions", []) or not allowed(settings, umo)):
            return "disabled"
        if self._waiting_queue(env):
            return "queued"
        if plan["sent"] >= settings["proactive_daily_max"]:
            return "limit"
        now_ts = time.time()
        if now_ts - plan.get("last_at", 0) < settings["proactive_min_gap_minutes"] * 60:
            return "gap"
        meta = self.dialogue.get(umo) or {}
        # A conversation in progress needs no opener.
        if now_ts - meta.get("last_inbound", 0) < settings["active_conversation_minutes"] * 60:
            return "active"
        # The character spoke last (a delayed reply or notice) and got no answer
        # yet: wait the same minimum gap before opening again.
        last_outbound = meta.get("last_outbound", 0)
        if (last_outbound > meta.get("last_inbound", 0)
                and now_ts - last_outbound < settings["proactive_min_gap_minutes"] * 60):
            return "unanswered"
        record = self.store.data["personas"].get(env["persona"]["id"], {})
        profile = record.get("profile")
        if record.get("key") != env["persona"]["key"] or not profile:
            return "persona"
        now = datetime.now(ZoneInfo(profile["timezone"]))
        schedule = self._cached_schedule(env["persona"], now.date().isoformat(), now)
        if not schedule:
            return "schedule"
        slot, _ = slot_at(schedule, now)
        slot = self._effective_slot(env, schedule, slot, now)
        if slot["status"] != "free" or policy_kind(slot) == "sleep":
            return "busy"
        return ""
