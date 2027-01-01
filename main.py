from __future__ import annotations

import asyncio
import copy
import json
import random
import time
import traceback
import uuid
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, StarTools, register

from .core import (DEFAULTS, LABELS, NAME, Store, maybe_await, active_events, active_rows, allowed, digest, field,
                   hold_rows, merge_locked_slots, preset_dialogs, release_rows, settle_queue, slow_bounds, slot_at, validate_settings, weekly_for_day)
from .generator import Generator
from .commands import is_command_event
from .reply_scope import addressed_to_ai, ai_enabled, has_content
from .adaptive import adjustment_summary
from .interaction import InteractionMixin
from .recurrence import apply_recurrences, is_recurring_event
from .diary_context import add_material, bind_initial_material, chat_enabled, material_summary, prune_materials, select_materials
from .workbench import WorkbenchMixin, _record_for_edit, mark_manual_profiles
from .maintenance import MaintenanceMixin
from .incidents import IncidentMixin
from .web import WebMixin
from .proactive import ProactiveMixin
from .model_runtime import BudgetExceeded
from .queue_media import (FOLDER as MEDIA_FOLDER, MAX_PER_QUEUE as MEDIA_PER_QUEUE, PLACEHOLDER as IMAGE_PLACEHOLDER,
                          image_components, image_paths, queued_count, remove as remove_media,
                          store_images, sweep as sweep_media)

GENERATED_DAY_CACHE = 45      # generated (non-manual) day plans kept per persona
LOCKED_DAY_ARCHIVE = 90       # date-specific lock archives kept per persona
FAILURE_RETRY_SECONDS = 300   # backoff after a failed task
# Automatic plan/diary tasks back off further on each consecutive failure so a
# persistently failing model is not called every five minutes for days.
AUTOMATIC_BACKOFF_SECONDS = (300, 900, 3600, 6 * 3600)


def history_length(conversation):
    """Number of stored history entries, or None when it cannot be read."""
    history = field(conversation, "history", None)
    if isinstance(history, str):
        try:
            history = json.loads(history or "[]")
        except ValueError:
            return None
    return len(history) if isinstance(history, list) else None


@register(NAME, "iownmmiku", "按人设生成生活日程、活动、日记和合并补回消息", "0.3.16")
class PersonaSchedule(ProactiveMixin, WebMixin, MaintenanceMixin, IncidentMixin, WorkbenchMixin, InteractionMixin, Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.context, self.config = context, config
        self.store = Store(StarTools.get_data_dir(NAME))
        self.store.data["settings"] = validate_settings({k: v for k, v in config.items() if k in DEFAULTS}, self.store.settings)
        if self.store.data.get("recovery_info", {}).get("requires_review"):
            self.store.settings["enabled"] = False
        prune_materials(self.store, time.time())
        mark_manual_profiles(self.store.data)
        self.store.save()
        self.generator = Generator(context, self.store)
        self.persona_locks, self.session_locks = {}, {}
        self.diary_locks, self.diary_tasks = {}, {}
        self.plan_tasks = {}
        self.interaction_locks = {}
        self.dialogue = self.store.data.setdefault("dialogue_state", {})
        self.adjustments = self.store.data.setdefault("contact_adjustments", {})
        self.store.data.setdefault("adaptation_log", [])
        for meta in self.dialogue.values():
            for notice in meta.get("notices", {}).values():
                if notice.get("status") == "sending":
                    notice["status"] = "uncertain"
                elif notice.get("status") == "generating":
                    notice.update(status="failed", retry_at=time.time() + 60)
        self.tasks = set()
        self.jobs = self.store.data.setdefault("jobs", {})
        for job in self.jobs.values():
            if job.get("status") == "running":
                job.update(status="failed", stage="interrupted", updated_at=time.time(),
                           message="插件已重载，生成任务中断；原日程仍保留，请重新生成")
        self.health = self.store.data.setdefault("delivery_health", {})
        for umo, health in self.health.items():
            if health.get("status") == "sending":
                health.update(status="uncertain", verified=False, error="上次发送期间进程退出，请核对平台")
            elif health.get("status") == "generating":
                health.update(status="deferred", verified=False, error="上次回复生成已中断，等待重新检查日程")
        # Provider calls share the purpose-aware limiter in Generator.runtime.
        # This optional outer gate also supports isolated cancellation tests.
        self.generation_slots = nullcontext()
        self.failures = {}
        self.command_counts = {}  # per session; a command ends interest in replies still pending
        self.failure_streaks = {}
        self.glances = {}
        self.closing = False
        self.worker = None
        self.last_tick, self.worker_error = 0, ""
        self.import_previews = {}
        self.init_incidents()
        self.store.save()
        self._migrate_queued_commands()
        self._register_web()

    async def initialize(self):
        self.worker = self._spawn(self._run(), "persona-schedule-worker")

    def _spawn(self, coroutine, name):
        task = asyncio.create_task(coroutine, name=name)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def terminate(self):
        self.closing = True
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*list(self.tasks), return_exceptions=True)
        self.store.save()

    def _lock(self, mapping, key):
        return mapping.setdefault(key, asyncio.Lock())

    def _waiting_queue(self, env):
        """The queue this chat must wait behind, if any.

        Messages held for manual review and those of another conversation or
        persona stay stored, but never keep the current chat from replying.
        """
        queue = self.store.data["queues"].get(env["umo"])
        if (not queue or (queue["cid"], queue["persona_key"]) != (env["cid"], env["persona"]["key"])
                or queue["delivery"] != "sending" and not active_rows(queue)):
            return None
        return queue

    def _interaction_allowed(self, umo):
        return allowed(self.store.settings, umo)

    def _migrate_queued_commands(self):
        if self.store.data.get("commands_migrated"):
            return
        removed = 0
        for umo, queue in list(self.store.data["queues"].items()):
            try:
                config = self.context.get_config(umo)
            except Exception:
                config = {}
            messages = queue["messages"]
            queue["messages"] = [r for r in messages if not is_command_event(SimpleNamespace(message_str=r.get("text", "")), config)]
            removed += len(messages) - len(queue["messages"])
            if not queue["messages"]:
                self.store.data["queues"].pop(umo, None)
        self.store.data["commands_migrated"] = True
        if removed:
            self.store.log(f"升级时移除了 {removed} 条旧版误暂存的命令，其余留言保留")
        self.store.save()

    async def _persona(self, persona_id):
        item = await maybe_await(self.context.persona_manager.get_persona(persona_id))
        return self._persona_data(item, persona_id)

    async def _require_current_persona(self, persona):
        current = await self._persona(persona["id"])
        if (current["id"], current["key"]) != (persona["id"], persona["key"]):
            raise ValueError("人设已变化，已取消旧操作，请刷新后重试")

    def _persona_data(self, item, persona_id=""):
        if not item:
            raise ValueError("当前没有可用的人设")
        pid = str(field(item, "persona_id") or field(item, "name") or persona_id)
        prompt = str(field(item, "system_prompt") or field(item, "prompt") or "")
        # Preset dialogues only shape wording; editing them must not discard plans.
        return {"id": pid, "prompt": prompt, "key": digest({"id": pid, "prompt": prompt}),
                "begin_dialogs": preset_dialogs(item)}

    async def environment(self, umo, platform_name="", conversation=None):
        if not platform_name:
            getter = getattr(self.context, "get_platform_inst", None)
            platform = await maybe_await(getter(umo.split(":", 1)[0])) if callable(getter) else None
            if platform:
                platform_name = str(field(await maybe_await(platform.meta()), "name", "") or "")
        manager = self.context.conversation_manager
        cid = field(conversation, "cid")
        if conversation is None:
            cid = await maybe_await(manager.get_curr_conversation_id(umo))
            if cid:
                conversation = await maybe_await(manager.get_conversation(umo, cid))
        manager_persona = self.context.persona_manager
        persona_id = field(conversation, "persona_id")
        resolver = getattr(manager_persona, "resolve_selected_persona", None)
        if resolver:
            pid, item, _, _ = await maybe_await(resolver(
                umo=umo, conversation_persona_id=persona_id, platform_name=platform_name,
                provider_settings=self.context.get_config(umo).get("provider_settings", {})))
            if pid == "[%None]" or item is None:
                return None
            persona = self._persona_data(item, pid)
        else:
            # Per-session overrides take precedence over conversation/default.
            from astrbot.api import sp
            service = await sp.get_async(scope="umo", scope_id=umo, key="session_service_config", default={})
            persona_id = (service or {}).get("persona_id") or persona_id
            if persona_id == "[%None]":
                return None
            if persona_id is not None:
                persona = await self._persona(persona_id)
            else:
                persona = self._persona_data(await maybe_await(manager_persona.get_default_persona_v3(umo)))
        return {"umo": umo, "cid": cid or "", "persona": persona,
                "conversation": conversation, "platform": platform_name}

    def _preserve_locks(self, record, days):
        archive = record.setdefault("locked_days", {})
        for day, schedule in days.items():
            # Generated rows may inherit weekly locks. Only explicitly saved
            # dates should become independent date-specific overrides.
            if schedule.get("origin") != "manual":
                continue
            locks = [copy.deepcopy(row) for row in schedule["slots"] if row.get("locked")]
            if locks:
                archive[day] = locks
            else:
                archive.pop(day, None)
        for old in sorted(archive)[:-LOCKED_DAY_ARCHIVE]:
            archive.pop(old)

    def _ready_plan(self, persona, day=""):
        """Return the saved (profile, calendar, schedule) when no model call is needed."""
        cached = self.store.data["personas"].get(persona["id"], {})
        profile = cached.get("profile")
        if cached.get("key") != persona["key"] or not profile:
            return None
        requested_day = day or datetime.now(ZoneInfo(profile["timezone"])).date().isoformat()
        year = str(date.fromisoformat(requested_day).year)
        calendar = cached.get("calendars", {}).get(year)
        schedule = cached.get("days", {}).get(requested_day)
        rules = cached.get("recurrences", [])
        if (calendar is not None and schedule is not None
                and (not rules and not any(is_recurring_event(row) for row in calendar.get("events", []))
                     or apply_recurrences(calendar, rules, int(year)) == calendar)):
            return profile, calendar, self.effective_schedule(persona, schedule)
        return None

    def _start_chat_plan(self, persona, umo):
        """Generate a missing plan in the background; the chat never waits for it."""
        pid, retry_key = persona["id"], "chat-plan:" + persona["id"]
        task = self.plan_tasks.get(pid)
        if task and not task.done() or self.failures.get(retry_key, 0) > time.time():
            return
        if any(j["persona_id"] == pid and j["status"] == "running" for j in self.jobs.values()):
            return

        async def run():
            try:
                result = await self.ensure(persona, umo)
                if result:
                    self.store.log(f"已在后台生成 {pid} 的 {result[2]['date']} 日程", defer=True)
            except Exception as exc:
                # Retry after a while, not on every message. The weekly routine
                # carries the chats meanwhile; without one, pause this
                # session's checks so that it keeps replying normally.
                self._report_failure(retry_key if self._chat_plan(persona) else umo, exc)

        meanwhile = "先按每周作息判断是否方便回复" if self._chat_plan(persona) else "生成前的消息照常回复"
        self.store.log(f"{pid} 还没有今天的日程，已转入后台生成；{meanwhile}", defer=True)
        self.plan_tasks[pid] = self._spawn(run(), "schedule-chat-plan-" + digest(pid))

    async def ensure(self, persona, umo="", day="", *, force="", progress=None, automatic=False, background=False):
        if progress:
            progress("waiting", 5, "等待角色档案生成锁")
        with self.generator.task_scope("schedule", background=automatic or background):
            return await self._ensure_plan(persona, umo, day, force=force, progress=progress, automatic=automatic)

    async def _ensure_plan(self, persona, umo="", day="", *, force="", progress=None, automatic=False):
        def inactive():
            return automatic and not (self.store.settings["enabled"] and self.store.settings["auto_schedule_enabled"])
        def stage(name, percent, message):
            if progress:
                progress(name, percent, message)
        if not force:
            if inactive():
                return None
            await self._require_current_persona(persona)
            if inactive():
                return None
            # Complete plans are immutable while a background rebuild waits on
            # the model. Chats can use that saved snapshot without waiting for
            # tomorrow's optional generation to release the persona write lock.
            ready = self._ready_plan(persona, day)
            if ready is not None:
                return ready
        async with self._lock(self.persona_locks, persona["id"]):
            if inactive():
                return None
            await self._require_current_persona(persona)
            records = self.store.data["personas"]
            previous = records.get(persona["id"])
            fingerprint = digest(previous)
            async def check_generation():
                await self._require_current_persona(persona)
                if inactive():
                    raise ValueError("日程自动生成已关闭，已取消本次模型调用")
                if digest(records.get(persona["id"])) != fingerprint:
                    raise ValueError("生成期间日程已变化，已取消旧模型调用，请重试")

            replaced = bool(previous) and previous.get("key") != persona["key"]
            original = previous if previous and not replaced else {}
            record = _record_for_edit(records, persona)
            record.setdefault("locked_days", {})
            changed = bool(force) or replaced

            def commit(value):
                """Store the plan and, after a persona edit, its undo snapshot."""
                histories = self.store.data.get("edit_history")
                saved_history = None if histories is None else dict(histories)
                self._archive_persona_change(persona, value)
                records[persona["id"]] = value
                try:
                    self.store.save()
                except Exception:
                    if previous is None:
                        records.pop(persona["id"], None)
                    else:
                        records[persona["id"]] = previous
                    if saved_history is None:
                        self.store.data.pop("edit_history", None)
                    else:
                        self.store.data["edit_history"] = saved_history
                    self.store.history_changed()
                    raise

            if force == "profile":
                self._preserve_locks(record, record["days"])
                record.update(profile=None, calendars={}, days={})
                record.pop("profile_origin", None)
            if record["profile"] is None:
                stage("profile", 15, "分析人设与每周生活节奏")
                async with self.generation_slots:
                    if inactive():
                        return None
                    record["profile"] = await self.generator.profile(persona, umo, before_generate=check_generation)
                # Locked weekly rows are the user's own, also after a persona edit.
                old_weekly = ((previous or {}).get("profile") or {}).get("weekly", [])
                record["profile"]["weekly"] = merge_locked_slots(record["profile"]["weekly"], old_weekly, weekly=True)
                changed = True
                timezone = record["profile"]["timezone"]
                today = datetime.now(ZoneInfo(timezone)).date().isoformat()
                for kept_day, kept in record["days"].items():
                    if kept_day >= today:
                        kept["timezone"] = timezone
                if not original.get("profile"):
                    # First-time setup: keep the new weekly profile even if the
                    # yearly calendar fails, so a retry resumes from there. A
                    # rebuild of an existing profile still commits atomically.
                    await self._require_current_persona(persona)
                    if digest(records.get(persona["id"])) != fingerprint:
                        raise ValueError("生成期间日程已变化，已保留最新安排，请重试")
                    staged = copy.deepcopy(record)
                    commit(staged)
                    previous, fingerprint = staged, digest(staged)
            profile = record["profile"]
            now = datetime.now(ZoneInfo(profile["timezone"]))
            day = day or now.date().isoformat()
            year = str(date.fromisoformat(day).year)
            if force == "calendar":
                self._preserve_locks(record, {k: v for k, v in record["days"].items() if k.startswith(year)})
                record["calendars"].pop(year, None)
                record["days"] = {k: v for k, v in record["days"].items() if not k.startswith(year)}
            if year not in record["calendars"]:
                stage("calendar", 40, "整理节庆、休假与世界观活动；已启用时检索参考资料")
                async with self.generation_slots:
                    if inactive():
                        return None
                    record["calendars"][year] = await self.generator.calendar(persona, profile, int(year), umo,
                                                                           before_generate=check_generation)
                changed = True
                # A preview must not evict the current calendar or hand edits.
                # Legacy saves may only identify manual ownership by revision
                # or event provenance, including a deliberately emptied year.
                protected_years = {str(now.year + offset) for offset in (-1, 0, 1)} | {year}
                for old in list(record["calendars"]):
                    calendar = record["calendars"][old]
                    manual = (calendar.get("origin") == "manual" or calendar.get("revision", 1) > 1
                              or any(row.get("origin") == "manual" for row in calendar.get("events", [])))
                    if old not in protected_years and not manual:
                        del record["calendars"][old]
            recurring_calendar = apply_recurrences(record["calendars"][year], record.get("recurrences", []), int(year))
            if recurring_calendar != record["calendars"][year]:
                recurring_calendar["revision"] = record["calendars"][year].get("revision", 0) + 1
                record["calendars"][year] = recurring_calendar
                cached = record["days"].get(day)
                if cached:
                    current_events = active_events(recurring_calendar["events"], day)
                    if cached.get("events", []) != current_events:
                        if cached.get("origin") == "manual":
                            cached.update(events=current_events, revision=cached.get("revision", 0) + 1)
                        else:
                            record["days"].pop(day)
                changed = True
            if force == "day":
                self._preserve_locks(record, {day: record["days"][day]} if day in record["days"] else {})
                record["days"].pop(day, None)
            if day not in record["days"]:
                stage("day", 70, "编排当天日程并保留锁定时段")
                recent = [{"date": k, "summary": v["summary"]} for k, v in sorted(record["days"].items()) if k < day][-3:]
                async with self.generation_slots:
                    if inactive():
                        return None
                    record["days"][day] = await self.generator.day(persona, profile, record["calendars"][year], day, recent, umo,
                                                                 before_generate=check_generation)
                record["days"][day]["revision"] = original.get("days", {}).get(day, {}).get("revision", 0) + 1
                # A date-specific lock takes precedence over the weekly lock.
                base = merge_locked_slots(weekly_for_day(profile, day), record["locked_days"].get(day, []))
                record["days"][day]["slots"] = merge_locked_slots(record["days"][day]["slots"], base)
                changed = True
                # Generated plans are a bounded cache. User-saved dates are
                # durable, and neither today's plan nor this request may be
                # discarded before the caller can use the returned result.
                generated = sorted(k for k, value in record["days"].items() if value.get("origin") != "manual")
                excess = max(0, len(generated) - GENERATED_DAY_CACHE)
                protected_days = {day, now.date().isoformat()}
                for old in generated:
                    if not excess:
                        break
                    if old not in protected_days:
                        del record["days"][old]
                        excess -= 1
            if changed:
                await self._require_current_persona(persona)
                if inactive():
                    return None
                if digest(records.get(persona["id"])) != fingerprint:
                    raise ValueError("生成期间日程已变化，已保留最新安排，请重试")
                # Commit all generated pieces together. A failed rebuild leaves
                # previously edited profiles/calendars/schedules intact.
                stage("saving", 95, "校验并保存完整日程")
                previous_incidents = copy.deepcopy(self.store.data.get("incidents", {}))
                previous_adjustments = copy.deepcopy(self.adjustments)
                if force:
                    self._cancel_persona_incidents(persona, "日程已重新生成", persist=False)
                    for origin, adjustment in list(self.adjustments.items()):
                        if adjustment.get("persona_key") == persona["key"]:
                            self.adjustments.pop(origin)
                try:
                    commit(record)
                except Exception:
                    self.store.data["incidents"] = previous_incidents
                    self.adjustments.clear()
                    self.adjustments.update(previous_adjustments)
                    raise
            else:
                # Retain the stored object identity used by final delivery checks.
                record = previous
            return record["profile"], record["calendars"][year], self.effective_schedule(persona, record["days"][day])

    def _cached_schedule(self, persona, day, now=None):
        record = self.store.data["personas"].get(persona["id"], {})
        if record.get("key") != persona["key"]:
            return None
        base = record.get("days", {}).get(day)
        return self.effective_schedule(persona, base, now) if base else None

    def _routine_schedule(self, persona, day):
        """The weekly routine as a stand-in for a day without a plan; never saved."""
        record = self.store.data["personas"].get(persona["id"], {})
        profile = record.get("profile")
        if not day or not profile or record.get("key") != persona["key"]:
            return None
        try:
            current = date.fromisoformat(day)
            calendar = record.get("calendars", {}).get(str(current.year)) or {"events": []}
            events = active_events(apply_recurrences(calendar, record.get("recurrences", []), current.year)["events"], day)
            rows = weekly_for_day(profile, day)
            if any(row.get("day_off") for row in events):
                # No plan says how this day off is spent; a Sunday comes closest.
                sunday = current + timedelta(days=7 - current.isoweekday())
                rows = merge_locked_slots(weekly_for_day(profile, sunday.isoformat()), rows)
            rows = merge_locked_slots(rows, record.get("locked_days", {}).get(day, []))
        except (KeyError, TypeError, ValueError):
            return None
        return {"date": day, "timezone": profile["timezone"], "summary": "按平时的作息生活", "slots": rows,
                "events": events, "origin": "routine", "revision": 0}

    def _schedule_for(self, persona, day, now=None):
        """What the character is doing that day, for deciding how to chat."""
        return self._cached_schedule(persona, day, now) or self._routine_schedule(persona, day)

    def _chat_plan(self, persona):
        """(profile, today's schedule) without waiting for a model, or None."""
        record = self.store.data["personas"].get(persona["id"], {})
        profile = record.get("profile")
        if record.get("key") != persona["key"] or not profile:
            return None
        schedule = self._schedule_for(persona, datetime.now(ZoneInfo(profile["timezone"])).date().isoformat())
        return (profile, schedule) if schedule else None

    def _schedule_plans(self, now):
        settings = self.store.settings
        if not settings["auto_schedule_enabled"]:
            return
        selected = settings["auto_schedule_personas"] or [pid for pid, record in self.store.data["personas"].items() if record.get("profile")]
        for pid in selected:
            if pid in self.plan_tasks and not self.plan_tasks[pid].done():
                continue
            if self.failures.get("plan:" + pid, 0) > now or any(j["persona_id"] == pid and j["status"] == "running" for j in self.jobs.values()):
                continue
            record = self.store.data["personas"].get(pid, {})
            tz = (record.get("profile") or {}).get("timezone", settings["timezone"])
            local = datetime.fromtimestamp(now, ZoneInfo(tz))
            if local.strftime("%H:%M") < settings["auto_schedule_time"] or local.date().isoformat() in record.get("days", {}):
                continue
            self.plan_tasks[pid] = self._spawn(self._automatic_plan(pid), "schedule-plan-" + digest(pid))

    async def _automatic_plan(self, pid):
        try:
            persona = await self._persona(pid)
            session = next((s for s in self.store.data["sessions"].values() if s["persona_id"] == pid), {})
            result = await self.ensure(persona, session.get("umo", ""), automatic=True)
            if result:
                self.store.log(f"已主动生成 {pid} 的 {result[2]['date']} 日程")
            self.failure_streaks.pop("plan:" + pid, None)
        except Exception as exc:
            self._report_failure("plan:" + pid, exc)

    async def get_proactive_context(self, umo):
        """Optional public integration for Persona Canvas; never queues a push.

        Read cached plans before its decision and immediately before send.
        The caller must cancel when allowed=False or context_key has changed.
        """
        settings = self.store.settings
        inactive = {"enabled": settings["canvas_integration_enabled"], "applicable": False,
                    "allowed": True, "status": "unavailable", "prompt": "", "reason": "联动未启用或会话不在日程控制范围", "context_key": ""}
        if not settings["canvas_integration_enabled"] or not allowed(settings, umo):
            return inactive
        unavailable = {**inactive, "applicable": True, "allowed": False, "reason": "当前日程不可用，已跳过这次主动联系"}
        try:
            session = self.store.data["sessions"].get(umo, {})
            env = await self.environment(umo, session.get("platform", ""))
            if not env:
                return {**inactive, "reason": "当前会话没有生效人设"}
            record = self.store.data["personas"].get(env["persona"]["id"], {})
            if record.get("key") != env["persona"]["key"] or not record.get("profile"):
                return unavailable
            profile = record["profile"]
            day = datetime.now(ZoneInfo(profile["timezone"])).date().isoformat()
            schedule = self._cached_schedule(env["persona"], day)
            if not schedule:
                return unavailable
            current = await self.environment(umo, session.get("platform", ""))
            if not current or current["persona"]["key"] != env["persona"]["key"] or current["cid"] != env["cid"]:
                return {**unavailable, "reason": "人设或对话已切换，已取消旧主动内容"}
            if not self.store.settings["canvas_integration_enabled"] or not allowed(self.store.settings, umo):
                return {**inactive, "reason": "联动设置已变化"}
            # environment() awaits the database. WebUI edits may have replaced
            # the plan in that gap, so read the latest snapshot after all awaits.
            record = self.store.data["personas"].get(env["persona"]["id"], {})
            if record.get("key") != env["persona"]["key"] or not record.get("profile"):
                return unavailable
            profile = record["profile"]
            now = datetime.now(ZoneInfo(profile["timezone"]))
            schedule = self._cached_schedule(env["persona"], now.date().isoformat(), now)
            if not schedule:
                return unavailable
            if schedule["date"] != now.date().isoformat():
                return unavailable
            slot, end = slot_at(schedule, now)
            effective = self._effective_slot(env, schedule, slot, now)
            if effective.get("adaptive", {}).get("action") == "defer":
                slot = effective
                # The drawing plugin needs the contact state, not a reason that
                # could paraphrase private details from the user's conversation.
                slot["adaptive"].pop("reason", None)
            data = {"persona_id": env["persona"]["id"], "persona_key": env["persona"]["key"], "cid": env["cid"],
                    "date": schedule["date"], "timezone": profile["timezone"], "summary": schedule["summary"],
                    "activity": slot, "events": schedule["events"]}
            return {**unavailable, "allowed": slot["status"] != "busy", "status": slot["status"],
                    "persona_id": env["persona"]["id"], "persona_key": env["persona"]["key"], "cid": env["cid"],
                    "date": schedule["date"], "context_key": digest(data), "activity_end": end,
                    "reason": "角色忙碌，取消本次主动联系" if slot["status"] == "busy" else "当前可主动联系",
                    "prompt": "\n[角色日程资料，仅作生活背景]\n" + json.dumps(data, ensure_ascii=False) +
                              "\n主动回复及照片的场景、服装、动作应符合当前活动和当天事件，不得声称正在做相冲突的事情。半忙时简短自然，不必逐条报告日程。"}
        except Exception as exc:
            self._report_failure("canvas:" + digest(umo), exc)
            return unavailable

    def _diary_source(self, persona, day):
        record = self.store.data["personas"].get(persona["id"], {})
        if record.get("key") != persona["key"]:
            raise ValueError("人设已变化，请先生成新日程；历史日记仍可查看")
        profile, schedule = record.get("profile"), self._cached_schedule(persona, day)
        if not profile or not schedule:
            archived = self.store.data["diaries"].get(persona["id"], {}).get(day, {})
            if archived.get("persona_key") == persona["key"]:
                source = archived.get("source", {})
                profile, schedule = source.get("profile"), source.get("schedule")
        if not profile or not schedule:
            raise ValueError("这一天没有已保存的日程，不能凭空补写日记")
        profile = {k: v for k, v in profile.items() if k != "weekly"}
        schedule = copy.deepcopy(schedule)
        archived = self.store.data["diaries"].get(persona["id"], {}).get(day, {})
        past = (archived.get("source", {}).get("schedule", {}).get("contact_adjustments", [])
                if archived.get("persona_key") == persona["key"] else [])
        # The runtime log rotates globally. Already archived, anonymous facts
        # must not disappear or mark a diary stale just because that log aged out.
        adjustments = {digest(item): item for item in past}
        for row in self.store.data["adaptation_log"]:
            if row.get("persona_id") == persona["id"] and row.get("date") == day and row.get("persona_key") == persona["key"]:
                item = adjustment_summary(row)
                adjustments[digest(item)] = item
        if adjustments:
            schedule["contact_adjustments"] = list(adjustments.values())[-20:]
        tz = schedule.get("timezone") or profile["timezone"]
        return copy.deepcopy({"profile": profile, "schedule": schedule,
                              "chat_context": select_materials(self.store, persona, day, tz)})

    def _check_diary_date(self, persona, day):
        self._year(day)
        source = self._diary_source(persona, day)
        tz = source["schedule"].get("timezone") or source["profile"]["timezone"]
        if day >= datetime.now(ZoneInfo(tz)).date().isoformat():
            raise ValueError("这一天尚未结束，请等角色当地日期结束后写日记")
        return source, tz

    async def ensure_diary(self, persona, day, umo="", *, force=False, automatic=False, progress=None):
        with self.generator.task_scope("diary", background=automatic):
            return await self._ensure_diary(persona, day, umo, force=force, automatic=automatic, progress=progress)

    async def _ensure_diary(self, persona, day, umo="", *, force=False, automatic=False, progress=None):
        # A separate lock avoids duplicate automatic/manual writes. Snapshot and
        # commit hold the persona lock briefly; a diary never blocks chat LLMs.
        async with self._lock(self.diary_locks, persona["id"]):
            if automatic and not (self.store.settings["enabled"] and self.store.settings["diary_enabled"]):
                return None
            entries = self.store.data["diaries"].setdefault(persona["id"], {})
            previous = entries.get(day)
            if previous and not force:
                return previous
            async with self._lock(self.persona_locks, persona["id"]):
                source, tz = self._check_diary_date(persona, day)
            if progress:
                progress("diary", 40, "回顾已结束的日程与白名单对话，按角色语气写日记")
            async def check_source():
                await self._require_current_persona(persona)
                if automatic and not (self.store.settings["enabled"] and self.store.settings["diary_enabled"]):
                    raise ValueError("日记自动生成已关闭，已取消本次模型调用")
                if digest(self._diary_source(persona, day)) != digest(source):
                    raise ValueError("生成期间日程或白名单聊天素材已变化，请重试")

            recent = [{"date": d, "title": e["title"], "content": e["content"][:1200]}
                      for d, e in sorted(entries.items()) if d < day and e.get("persona_key") == persona["key"]][-2:]
            async with self.generation_slots:
                if automatic and not (self.store.settings["enabled"] and self.store.settings["diary_enabled"]):
                    return None
                await check_source()
                diary_day = {**source["schedule"], "conversation_material": source["chat_context"]}
                value = await self.generator.diary(persona, source["profile"], diary_day, recent, umo,
                                                   before_generate=check_source)
            async with self._lock(self.persona_locks, persona["id"]):
                if automatic and not (self.store.settings["enabled"] and self.store.settings["diary_enabled"]):
                    return None
                current_persona = await self._persona(persona["id"])
                if current_persona["key"] != persona["key"] or digest(self._diary_source(persona, day)) != digest(source):
                    raise ValueError("生成期间人设或当天日程已变化，已保留旧日记，请重试")
                if progress:
                    progress("saving", 95, "归档日记与当天日程快照")
                now = time.time()
                archived_source = copy.deepcopy(source)
                # Raw conversations have a short, bounded retention. The archive
                # records counts and schedule evidence, never the sampled text.
                archived_source["chat_context"] = material_summary(source["chat_context"])
                entry = {**value, "date": day, "timezone": tz, "persona_key": persona["key"],
                         "created_at": previous["created_at"] if previous else now, "updated_at": now,
                         "revision": previous.get("revision", 0) + 1 if previous else 1, "source": archived_source}
                entry["source_tracking"] = self._diary_tracking(persona, day, source)
                saved_entries, saved_logs = dict(entries), list(self.store.data["logs"])
                try:
                    entries[day] = entry
                    for old in sorted(entries)[:-self.store.settings["diary_limit"]]:
                        del entries[old]
                    self.store.log(f"已归档 {persona['id']} 的 {day} 日记")
                except Exception:
                    entries.clear()
                    entries.update(saved_entries)
                    self.store.data["logs"] = saved_logs
                    raise
                return entry

    def _schedule_diaries(self, now):
        if not self.store.settings["diary_enabled"]:
            return
        for pid, record in list(self.store.data["personas"].items()):
            if pid in self.diary_tasks and not self.diary_tasks[pid].done():
                continue
            if not record.get("profile") or any(j["persona_id"] == pid and j["status"] == "running" for j in self.jobs.values()):
                continue
            entries = self.store.data["diaries"].get(pid, {})
            # Catch up recent saved days after downtime, one per persona/tick.
            # Missing plans are never generated retrospectively for this task.
            pending = []
            for d, schedule in sorted(record["days"].items(), reverse=True):
                tz = schedule.get("timezone") or record["profile"]["timezone"]
                today = datetime.fromtimestamp(now, ZoneInfo(tz)).date()
                ended_at = datetime.combine(date.fromisoformat(d) + timedelta(days=1), datetime.min.time(), ZoneInfo(tz)).timestamp()
                if ((today - timedelta(days=7)).isoformat() <= d < today.isoformat()
                        and now >= ended_at + self.store.settings["diary_archive_delay_minutes"] * 60
                        and d not in entries and self.failures.get(f"diary:{pid}:{d}", 0) <= now):
                    pending.append(d)
            if pending:
                self.diary_tasks[pid] = self._spawn(self._automatic_diary(pid, pending[0]), "schedule-diary-" + digest(pid))

    async def _automatic_diary(self, pid, day):
        try:
            persona = await self._persona(pid)
            session = next((s for s in self.store.data["sessions"].values() if s["persona_id"] == pid), {})
            await self.ensure_diary(persona, day, session.get("umo", ""), automatic=True)
            self.failure_streaks.pop(f"diary:{pid}:{day}", None)
        except Exception as exc:
            self._report_failure(f"diary:{pid}:{day}", exc)

    def _remember_session(self, env, title=""):
        sessions = self.store.data["sessions"]
        previous = sessions.get(env["umo"], {})
        sessions[env["umo"]] = {"umo": env["umo"], "cid": env["cid"], "persona_id": env["persona"]["id"],
            "platform": env["platform"], "title": title or previous.get("title", env["umo"]), "last_seen": time.time()}
        # Message materials for diaries are stored separately with short bounds.
        if len(sessions) > 2000:
            oldest = min(sessions, key=lambda u: sessions[u]["last_seen"])
            sessions.pop(oldest)
        # Titles and last_seen are bookkeeping; the next flush or any critical
        # save (such as queueing this message) persists them.
        self.store.save_soon()

    def _config(self, umo):
        try:
            return self.context.get_config(umo) or {}
        except Exception:
            return {}

    def _control(self, event):
        return is_command_event(event, self._config(event.unified_msg_origin))

    def _report_failure(self, key, exc):
        # Provider exceptions may contain credentials; expose only the type.
        now = time.time()
        if self.failures.get(key, 0) < now:
            delay = FAILURE_RETRY_SECONDS
            if key.startswith(("plan:", "diary:")) and not isinstance(exc, BudgetExceeded):
                streak = self.failure_streaks.get(key, 0) + 1
                self.failure_streaks[key] = streak
                delay = AUTOMATIC_BACKOFF_SECONDS[min(streak, len(AUTOMATIC_BACKOFF_SECONDS)) - 1]
            self.failures[key] = now + delay
            operation = "日记归档" if key.startswith("diary:") else "主动日程生成" if key.startswith("plan:") else "日程处理"
            if isinstance(exc, BudgetExceeded):
                local = datetime.fromtimestamp(now, ZoneInfo(self.store.settings["timezone"]))
                self.failures[key] = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
                message = f"{operation}已跳过：今日后台模型预算已用完，保留现有安排，次日再检查"
            else:
                wait = f"{delay // 3600} 小时" if delay >= 3600 else f"{delay // 60} 分钟"
                streak = self.failure_streaks.get(key)
                repeat = f"已连续失败 {streak} 次，" if streak and streak > 1 else ""
                message = f"{operation}失败（{type(exc).__name__}），{repeat}{wait}后重试；请检查模型和配置"
            self.store.log(message, defer=True)
            # Only the raise site is logged; exception text may hold credentials.
            frames = traceback.extract_tb(exc.__traceback__)
            where = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "?"
            logger.warning("[角色日程] %s（%s）", message, where)

    async def _message_environment(self, event):
        """One lookup shared by the message-stage hooks of the same event.

        The diary capture and the busy check run back to back for each message;
        hooks at the LLM boundary still resolve the session again on purpose.
        """
        cached = event.get_extra(NAME + ":message_env", None)
        if cached is not None:
            return cached["env"]
        env = await self.environment(event.unified_msg_origin, event.get_platform_name())
        event.set_extra(NAME + ":message_env", {"env": env})
        return env

    async def _intercept(self, event, conversation=None, *, shared=False):
        umo = event.unified_msg_origin
        event.set_extra(NAME + ":checked_context", None)
        if not allowed(self.store.settings, umo) or self._control(event):
            return None
        result = getattr(event, "get_result", None)
        if getattr(event, "_has_send_oper", False) or callable(result) and result() is not None:
            return None
        if event.get_extra(NAME + ":queued", False):
            event.stop_event()
            return None
        if self.failures.get(umo, 0) > time.time():
            return None
        try:
            if shared and conversation is None:
                env = await self._message_environment(event)
            else:
                env = await self.environment(umo, event.get_platform_name(), conversation)
            if not env:
                return None
            self._remember_session(env, event.get_sender_name())
            self._drop_queue_after_reset(umo, env["conversation"])
            if self._ready_plan(env["persona"]) is None:
                # Generating a plan can take minutes; never wait for it here.
                self._start_chat_plan(env["persona"], umo)
            plan = self._chat_plan(env["persona"])
            if plan is None:
                return None  # Not even a weekly routine yet: reply normally.
            profile, schedule = plan
            if not allowed(self.store.settings, umo):
                return None
            now = datetime.now(ZoneInfo(profile["timezone"]))
            await self._adaptive_interaction(event, env, profile, schedule, now)
            record = self.store.data["personas"].get(env["persona"]["id"], {})
            if record.get("key") != env["persona"]["key"] or not allowed(self.store.settings, umo):
                return None
            profile = record.get("profile") or profile
            now = datetime.now(ZoneInfo(profile["timezone"]))
            schedule = self._schedule_for(env["persona"], now.date().isoformat(), now)
            if schedule is None:
                return None
            slot, end = slot_at(schedule, now)
            slot = self._effective_slot(env, schedule, slot, now)
            queue = self._waiting_queue(env)
            slot = self._maybe_glance(event, env, schedule, slot, queue)
            if slot["status"] == "free" and queue is None:
                event.set_extra(NAME + ":checked_context", {"umo": umo, "cid": env["cid"],
                    "persona_id": env["persona"]["id"], "persona_key": env["persona"]["key"]})
                return schedule, slot
            row_id = self._queue_schedule_message(event, env, slot, end)
            await self._attach_queue_images(event, umo, row_id)
            return None
        except Exception as exc:
            self._report_failure(umo, exc)
            # A missing model/bad profile must not accidentally silence a bot.
            return None

    def _maybe_glance(self, event, env, schedule, slot, queue):
        """While busy, occasionally let one message through for a short reply.

        The draw happens once per message and at most once per busy slot and
        session; earlier queued messages keep waiting for the batch reply.
        """
        if slot["status"] != "busy" or queue or slot.get("locked"):
            return slot
        token = f'{schedule["date"]}|{slot["start"]}|{slot["title"]}'
        decided = event.get_extra(NAME + ":glance", None)
        if decided is None:
            chance = self.store.settings.get("busy_reply_probability", 0)
            lucky = chance > 0 and self.glances.get(env["umo"]) != token and random.random() < chance
            decided = token if lucky else ""
            event.set_extra(NAME + ":glance", decided)
            if lucky:
                self.glances[env["umo"]] = token
        if decided != token:
            return slot
        return {**slot, "status": "free", "glance": True}

    def _queue_schedule_message(self, event, env, slot, end):
        if slot["status"] == "busy":
            due = end
        elif slot["status"] == "slow":
            due = time.time() + random.uniform(*slow_bounds(slot, self.store.settings))
        else:
            due = time.time() + 2
        parts = [event.message_str.strip()] if event.message_str.strip() else []
        parts += [IMAGE_PLACEHOLDER] * len(image_components(event))
        message = " ".join(parts) or "[非文本消息，附件内容未解析]"
        queue = self.store.enqueue(env["umo"], env["cid"], env["persona"]["key"], event.get_sender_name(),
                                   message, time.time(), due, slot["status"], slot["title"])
        # Lets an in-place reset (same conversation ID, emptied history) be told apart.
        queue["history_seen"] = max(queue.get("history_seen", 0), history_length(env.get("conversation")) or 0)
        event.set_extra(NAME + ":queued", True)
        event.stop_event()
        return queue["messages"][-1]["id"]

    @property
    def media_dir(self):
        return self.store.root / MEDIA_FOLDER

    async def _attach_queue_images(self, event, umo, row_id):
        """Keep a local copy of images sent while busy, for the later reply."""
        components = image_components(event)
        queue = self.store.data["queues"].get(umo)
        if not components or queue is None:
            return
        names = await store_images(self.media_dir, components, MEDIA_PER_QUEUE - queued_count(queue))
        if not names:
            return
        queue = self.store.data["queues"].get(umo)
        row = next((r for r in queue["messages"] if r["id"] == row_id), None) if queue else None
        if row is None or queue.get("delivery") == "sending":
            remove_media(self.media_dir, names)
            return
        row["images"] = names
        try:
            self.store.save()
        except Exception as exc:
            row.pop("images", None)
            remove_media(self.media_dir, names)
            logger.warning("[角色日程] 暂存图片写盘失败（%s），留言保留文字", type(exc).__name__)

    def _drop_queue_after_reset(self, umo, conversation):
        """Discard messages queued before an in-place reset and return the live queue.

        Some AstrBot versions reset by emptying the current conversation's
        history while keeping its ID, so the ID check alone cannot see it.
        """
        queue = self.store.data["queues"].get(umo)
        if (not queue or conversation is None or queue.get("delivery") == "sending"
                or field(conversation, "cid", queue["cid"]) != queue["cid"]):
            return queue  # A new, still empty conversation says nothing about the old one.
        length = history_length(conversation)
        if length is None:  # unknown, never a reason to drop messages
            return queue
        seen = max(queue.get("history_seen", 0), length)
        if seen and not length:
            self.store.data["queues"].pop(umo, None)
            self.store.log("对话已被重置，已丢弃重置前暂存的消息")
            self.store.save()
            return None
        if seen != queue.get("history_seen", 0):
            queue["history_seen"] = seen
            self.store.save_soon()
        return queue

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-100)
    async def intercept_message(self, event: AstrMessageEvent):
        if not event.is_at_or_wake_command:
            return
        if self._control(event):
            # Runs after AstrBot's own command handlers. /reset may empty the
            # history in place (same conversation ID), so a reply that was still
            # being generated must not become diary material afterwards.
            umo = event.unified_msg_origin
            self.command_counts[umo] = self.command_counts.get(umo, 0) + 1
            return
        if not allowed(self.store.settings, event.unified_msg_origin):
            return
        # What AstrBot would leave unanswered must not be answered later either.
        config = self._config(event.unified_msg_origin)
        if (has_content(event) and addressed_to_ai(event, config)
                and await ai_enabled(config, event.unified_msg_origin)):
            await self._intercept(event, shared=True)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-90)
    async def capture_diary_input(self, event: AstrMessageEvent, *, shared=True):
        """Record only text addressed to the bot in an explicit diary whitelist."""
        if (not chat_enabled(self.store.settings, event.unified_msg_origin)
                or event.get_extra(NAME + ":diary_capture", None) or self._control(event)
                or not (event.is_at_or_wake_command or not shared and event.is_private_chat())):
            return
        value = getattr(event, "message_str", "")
        if not isinstance(value, str) or not value.strip():
            return
        received_at = time.time()
        try:
            if shared:
                env = await self._message_environment(event)
            else:
                env = await self.environment(event.unified_msg_origin, event.get_platform_name())
            if not env:
                return
            message_id = field(getattr(event, "message_obj", None), "message_id", "")
            token = str(message_id) if message_id else uuid.uuid4().hex
            identity = {"umo": env["umo"], "cid": env["cid"], "persona": {k: env["persona"][k] for k in ("id", "key")}}
            if add_material(self.store, identity, "user", value, received_at, token):
                event.set_extra(NAME + ":diary_capture", {"env": identity, "token": token,
                                "commands": self.command_counts.get(env["umo"], 0)})
        except Exception as exc:
            logger.warning("[角色日程] 日记文本采集失败（%s），聊天继续", type(exc).__name__)

    @filter.on_llm_response(priority=-100)
    async def capture_diary_response(self, event: AstrMessageEvent, response):
        marker = event.get_extra(NAME + ":diary_capture", None)
        value = field(response, "completion_text", "")
        if (not marker or not chat_enabled(self.store.settings, event.unified_msg_origin)
                or marker.get("commands", 0) != self.command_counts.get(event.unified_msg_origin, 0)
                or field(response, "role", "assistant") != "assistant"
                or field(response, "tools_call_name", None) or field(response, "tool_calls", None)):
            return
        if not isinstance(value, str) or not value.strip():
            return
        generated_at = time.time()
        try:
            env = await self.environment(event.unified_msg_origin, event.get_platform_name())
            original = marker["env"]
            if (not env or (env["umo"], env["cid"], env["persona"]["key"], env["persona"]["id"])
                    != (original["umo"], original["cid"], original["persona"]["key"], original["persona"]["id"])):
                return
            add_material(self.store, original, "assistant", value, generated_at, marker["token"] + ":" + digest(value))
        except Exception as exc:
            logger.warning("[角色日程] 日记回复采集失败（%s），聊天继续", type(exc).__name__)

    async def _bind_diary_request(self, event, req):
        marker = event.get_extra(NAME + ":diary_capture", None)
        conversation = getattr(req, "conversation", None)
        if (not marker or marker["env"]["cid"] or not field(conversation, "cid")
                or not chat_enabled(self.store.settings, event.unified_msg_origin)):
            return
        try:
            requested = await self.environment(event.unified_msg_origin, event.get_platform_name(), conversation)
            current = await self.environment(event.unified_msg_origin, event.get_platform_name())
            if (not requested or not current
                    or (requested["cid"], requested["persona"]["key"])
                    != (current["cid"], current["persona"]["key"])):
                return
            if bind_initial_material(self.store, marker["env"], current, marker["token"]):
                marker["env"] = {"umo": current["umo"], "cid": current["cid"],
                                 "persona": {k: current["persona"][k] for k in ("id", "key")}}
        except Exception as exc:
            logger.warning("[角色日程] 日记首次会话绑定失败（%s），聊天继续", type(exc).__name__)

    @filter.on_llm_request(priority=-100)
    async def inject_schedule(self, event: AstrMessageEvent, req):
        await self.capture_diary_input(event, shared=False)
        await self._bind_diary_request(event, req)
        # Only replace our own transient block if the same request is checked
        # again. Preserve the user's text, history and other plugins' parts.
        previous = getattr(req, "_persona_schedule_content_part", None)
        if previous is not None:
            req.extra_user_content_parts = [part for part in (getattr(req, "extra_user_content_parts", None) or []) if part is not previous]
            req._persona_schedule_content_part = None
        reservation = getattr(req, "_persona_schedule_notice_reservation", None)

        def clear_request():
            self._release_notice_reservation(reservation)
            req._persona_schedule_notice_reservation = None
            event.set_extra(NAME + ":checked_context", None)

        # Recheck at the actual LLM boundary, including plugins which wake later.
        info = await self._intercept(event, getattr(req, "conversation", None))
        checked = event.get_extra(NAME + ":checked_context", None)
        if not info or not checked:
            clear_request()
            return
        # Re-resolve the current session, then use only its latest cached plan.
        # No await follows the final snapshot read and the busy/slow decision.
        env = await self.environment(event.unified_msg_origin, event.get_platform_name())
        identity = (event.unified_msg_origin, checked["cid"], checked["persona_key"])
        if (not env or (env["umo"], env["cid"], env["persona"]["key"]) != identity
                or env["persona"]["id"] != checked["persona_id"]):
            clear_request()
            event.stop_event()  # Never hand an old request to a new identity.
            return
        if not allowed(self.store.settings, env["umo"]) or self._control(event):
            clear_request()
            return
        record = self.store.data["personas"].get(env["persona"]["id"], {})
        profile = record.get("profile")
        if record.get("key") != checked["persona_key"] or not profile:
            clear_request()
            event.stop_event()
            return
        now = datetime.now(ZoneInfo(profile["timezone"]))
        schedule = self._schedule_for(env["persona"], now.date().isoformat(), now)
        if schedule is None:
            clear_request()
            event.stop_event()
            return
        slot, end = slot_at(schedule, now)
        slot = self._effective_slot(env, schedule, slot, now)
        queue = self._waiting_queue(env)
        slot = self._maybe_glance(event, env, schedule, slot, queue)
        if slot["status"] != "free" or queue:
            clear_request()
            row_id = self._queue_schedule_message(event, env, slot, end)
            await self._attach_queue_images(event, env["umo"], row_id)
            return
        if not isinstance(reservation, dict) or reservation.get("identity") != identity:
            self._release_notice_reservation(reservation)
            reservation = {"identity": identity, "owner": uuid.uuid4().hex, "tokens": set()}
        req._persona_schedule_notice_reservation = reservation
        from astrbot.core.agent.message import TextPart
        part = TextPart(text=self._life_context(env, schedule, slot, now,
            notice_reservation=reservation)).mark_as_temp()
        if getattr(req, "extra_user_content_parts", None) is None:
            req.extra_user_content_parts = []
        req.extra_user_content_parts.append(part)
        req._persona_schedule_content_part = part

    async def _run(self):
        while not self.closing:
            try:
                await self.tick()
                self.worker_error = ""
            except Exception as exc:
                self.worker_error = type(exc).__name__
                self._report_failure("worker", exc)
            await asyncio.sleep(self.store.settings["tick_seconds"])

    async def tick(self):
        # Work per session concurrently so one slow model does not stall everyone.
        now = time.time()
        self.last_tick = now
        if prune_materials(self.store, now):
            self.store.save_soon()
        if self.store.prune_expired(now):
            self.store.log("已逐条清理超过保留期限的留言，保留期限内的新留言", defer=True)
        self.store.flush()
        if now - getattr(self, "_media_swept_at", 0) >= 600:
            self._media_swept_at = now
            sweep_media(self.media_dir, {**self.store.data["queues"], **self.store.reviews}, now)
        self._prune_runtime(now)
        self._schedule_incidents(now)
        if not self.store.settings["enabled"]:
            return
        self._schedule_plans(now)
        self._schedule_diaries(now)
        self._schedule_proactive(now)
        for umo, session in list(self.store.data["sessions"].items()):
            if not allowed(self.store.settings, umo) or self.failures.get(umo, 0) > now:
                continue
            lock = self._lock(self.session_locks, umo)
            if not lock.locked():
                # Lock is acquired by this coroutine before the next tick.
                self._spawn(self._session_tick(umo, session), "schedule-session-" + digest(umo))

    def _clear_failures(self):
        """A settings change or manual action retries everything promptly."""
        self.failures.clear()
        self.failure_streaks.clear()

    def _prune_runtime(self, now):
        """Drop idle in-memory bookkeeping so long-running bots do not grow it."""
        for mapping in (self.persona_locks, self.session_locks, self.interaction_locks, self.diary_locks):
            for key, lock in list(mapping.items()):
                if not lock.locked() and not getattr(lock, "_waiters", None):
                    del mapping[key]
        for key in [k for k, until in self.failures.items() if until <= now]:
            del self.failures[key]
        for tasks in (self.plan_tasks, self.diary_tasks, self.__dict__.get("proactive_tasks", {})):
            for key in [k for k, task in tasks.items() if task.done()]:
                del tasks[key]

    def _notice_possible(self, umo):
        settings = self.store.settings
        if not settings["transition_notice_enabled"]:
            return False
        meta = self.dialogue.get(umo)
        if not meta:
            return False
        idle = time.time() - meta.get("last_inbound", 0)
        return 0 < idle <= settings["active_conversation_minutes"] * 60

    async def _session_tick(self, umo, session):
        async with self._lock(self.session_locks, umo):
            if not allowed(self.store.settings, umo):
                return
            try:
                self.store.prune_expired(time.time(), umo)
                queue = self.store.data["queues"].get(umo)
                if queue and not active_rows(queue):
                    queue = None  # Only messages held for manual review.
                if not queue and not self._notice_possible(umo):
                    # Nothing queued and no recent conversation to notify:
                    # skip resolving persona/conversation for idle sessions.
                    return
                env = await self.environment(umo, session["platform"])
                if not env:
                    if queue:
                        self._pause_queue(queue, "当前未启用人设，恢复后继续补回")
                    return
                # Persist the resolved current persona so a switch takes effect.
                session["persona_id"] = env["persona"]["id"]
                session["cid"] = env["cid"]
                if queue and (queue["persona_key"] != env["persona"]["key"] or queue["cid"] != env["cid"]):
                    self._pause_queue(queue, "对话或人设已切换，切换回来后继续补回，也可以清除")
                    queue = None
                elif queue:
                    queue = self._drop_queue_after_reset(umo, env["conversation"])
                if not queue:
                    record = self.store.data["personas"].get(env["persona"]["id"], {})
                    profile = record.get("profile")
                    if profile and record.get("key") == env["persona"]["key"]:
                        day = datetime.now(ZoneInfo(profile["timezone"])).date().isoformat()
                        schedule = self._schedule_for(env["persona"], day)
                        if schedule:
                            await self._maybe_transition_notice(env, profile, schedule)
                    return
                if queue["delivery"] == "sending":
                    return
                if queue["delivery"] != "pending":
                    # Paused before anything was sent, and the same persona and
                    # conversation are back. Held messages stay held.
                    settle_queue(queue)
                    self.store.save()
                plan = self._chat_plan(env["persona"])
                if plan is None:
                    profile, _, schedule = await self.ensure(env["persona"], umo)
                else:
                    profile, schedule = plan
                    if self._ready_plan(env["persona"]) is None:
                        self._start_chat_plan(env["persona"], umo)
                if queue.get("retry_after", 0) > time.time():
                    return
                if not await self._ai_available(umo, queue):
                    return
                now = datetime.now(ZoneInfo(profile["timezone"]))
                slot, end = slot_at(schedule, now)
                slot = self._effective_slot(env, schedule, slot, now)
                if slot["status"] == "busy":
                    # The busy slot's end stays the same for its whole span;
                    # only persist when it actually moves.
                    if queue["due"] != end:
                        queue["due"] = end
                        self.store.save()
                    return
                if slot["status"] == "free":
                    queue["due"] = min(queue["due"], time.time())
                else:
                    # A wait set by an earlier plan, such as the end of a busy
                    # slot that is gone now, must not outlast a slow reply.
                    latest = time.time() + slow_bounds(slot, self.store.settings)[1]
                    if queue["due"] > latest:
                        queue["due"] = latest
                        self.store.save()
                if queue["due"] > time.time():
                    return
                await self._deliver(env, profile, schedule, slot, queue)
            except Exception as exc:
                if self.health.get(umo, {}).get("status") == "generating":
                    self._send_health(umo, "failed", error=type(exc).__name__, verified=False)
                self._report_failure(umo, exc)

    async def _ai_available(self, umo, queue):
        """Messages wait while the administrator has switched AI off here."""
        reason = "AstrBot 已关闭这里的 AI 回复，重新开启后再补回"
        enabled = await ai_enabled(self._config(umo), umo)
        if enabled == (queue["reason"] == reason):
            queue["reason"] = "" if enabled else reason
            self.store.save_soon()
        return enabled

    def _pause_queue(self, queue, reason):
        if (queue["delivery"], queue["reason"]) != ("paused", reason):
            queue.update(delivery="paused", reason=reason)
            self.store.save()

    async def _deliver(self, env, profile, schedule, slot, queue):
        umo = env["umo"]
        messages = copy.deepcopy(active_rows(queue))
        ids = {r["id"] for r in messages}
        contexts = self._history(env)
        images, prompt_rows = [], []
        for row in messages:
            paths = image_paths(self.media_dir, [row])
            images += paths
            prompt_rows.append({**{k: v for k, v in row.items() if k != "images"},
                                **({"attached_images": len(paths)} if paths else {})})
        self._send_health(umo, "generating", verified=False)
        try:
            async with self.generation_slots:
                reply = (await self.generator.reply(env["persona"], prompt_rows, schedule, slot, umo, contexts,
                                                    images=images)).strip()
        except Exception as exc:
            self._send_health(umo, "failed", error=type(exc).__name__, verified=False)
            raise
        if not reply:
            self._send_health(umo, "failed", error="模型未生成有效补回消息", verified=False)
            raise ValueError("模型未生成补回消息")
        reply = reply[:1200]
        # Recheck permissions, persona, conversation and time *after* model wait.
        self.store.prune_expired(time.time(), umo)
        available = await self._ai_available(umo, queue)
        current = await self.environment(umo, env["platform"])
        if (not available or not allowed(self.store.settings, umo)
                or self.store.data["queues"].get(umo) is not queue):
            self._send_health(umo, "deferred")
            return
        if not ids.issubset({row["id"] for row in queue["messages"]}):
            self._send_health(umo, "deferred")
            return
        if not current or current["cid"] != env["cid"] or current["persona"]["key"] != env["persona"]["key"]:
            queue.update(delivery="paused", reason="生成回复期间切换了对话或人设")
            self._send_health(umo, "paused")
            self.store.save()
            return
        if self._drop_queue_after_reset(umo, current["conversation"]) is not queue:
            self._send_health(umo, "deferred")
            return
        record = self.store.data["personas"].get(current["persona"]["id"], {})
        current_profile = record.get("profile")
        if record.get("key") != current["persona"]["key"] or not current_profile:
            self._send_health(umo, "deferred")
            return
        now = datetime.now(ZoneInfo(current_profile["timezone"]))
        current_schedule = self._schedule_for(current["persona"], now.date().isoformat(), now)
        if current_schedule is None:
            self._send_health(umo, "deferred")
            return
        current_slot, end = slot_at(current_schedule, now)
        current_slot = self._effective_slot(current, current_schedule, current_slot, now)
        if current_slot["status"] == "busy":
            queue["due"] = end
            self._send_health(umo, "deferred")
            self.store.save()
            return
        # Edits or a boundary crossing can invalidate the reply's context.
        if digest(current_schedule) != digest(schedule) or current_slot != slot or queue["due"] > time.time():
            self._send_health(umo, "deferred")
            return
        # Marked before sending, so a crash here never sends this batch twice.
        hold_rows(queue, "uncertain", "平台发送发生异常，请核对是否送达；不会自动重复发送", ids)
        queue["delivery"] = "sending"
        try:
            self._send_health(umo, "sending")
        except Exception:
            release_rows(queue, ids)  # Nothing was sent; try again later.
            settle_queue(queue)
            raise
        try:
            sent = await self.context.send_message(umo, MessageChain().message(reply))
        except Exception as exc:
            # The platform may or may not have delivered it. Only this batch
            # waits for a manual check; the session keeps talking.
            settle_queue(queue)
            self._send_health(umo, "uncertain", error=type(exc).__name__, verified=False)
            self.store.log("补回消息发送结果不确定，这批留言已留待核对，之后的消息照常处理", defer=True)
            return
        if sent is False:
            release_rows(queue, ids)
            queue.update(delivery="pending", due=time.time() + 300, retry_after=time.time() + 300,
                         reason="平台未匹配，5 分钟后重试")
            self._send_health(umo, "unmatched", error="未匹配可主动发送的平台", verified=False)
            self.store.save()
            return
        self._send_health(umo, "accepted", verified=sent is True, sent_at=time.time())
        self._mark_outbound(env)
        try:
            add_material(self.store, env, "assistant", reply, time.time(), "aggregate:" + digest(sorted(ids)))
        except Exception as exc:
            logger.warning("[角色日程] 补回日记采集失败（%s），继续完成已发送批次", type(exc).__name__)
        self.store.finish_batch(umo, ids)
        # A history write failure must never trigger another platform send.
        try:
            manager = self.context.conversation_manager
            if env["cid"]:
                combined = "\n".join(f'{r["sender"]}: {r["text"]}' for r in messages)
                await maybe_await(manager.add_message_pair(env["cid"],
                    {"role": "user", "content": combined}, {"role": "assistant", "content": reply}))
        except Exception:
            self.store.log("补回消息已发送，但未能写入 AstrBot 对话历史", defer=True)
        self.store.log("已合并补回一条消息", defer=True)

    def _send_health(self, umo, status, *, error="", verified=None, sent_at=None):
        health = self.health.setdefault(umo, {"last_send_at": None, "verified": False})
        health.update(status=status, error=error)
        if verified is not None:
            health["verified"] = verified
        if sent_at is not None:
            health["last_send_at"] = sent_at
        # Bound diagnostics to the same session scale; no message content here.
        if len(self.health) > 2000:
            self.health.pop(next(iter(self.health)))
        self.store.save()

    @filter.command("日程")
    async def schedule_command(self, event: AstrMessageEvent):
        """查看当前角色的日程；插件关闭时也可预览。"""
        try:
            env = await self.environment(event.unified_msg_origin, event.get_platform_name())
            if not env:
                yield event.plain_result("当前对话没有启用人设，请先选择人设。")
                return
            self._remember_session(env, event.get_sender_name())
            profile, _, schedule = await self.ensure(env["persona"], env["umo"])
            slot, _ = slot_at(schedule, datetime.now(ZoneInfo(profile["timezone"])))
            lines = [f'{env["persona"]["id"]} · {schedule["date"]} ({profile["timezone"]})',
                     f'现在：{slot["title"]} · {LABELS[slot["status"]]}', schedule["summary"]]
            lines += [f'{r["start"]}–{r["end"]} {LABELS[r["status"]]} · {r["title"]}' for r in schedule["slots"]]
            yield event.plain_result("\n".join(lines))
        except Exception as exc:
            self._report_failure(event.unified_msg_origin, exc)
            yield event.plain_result("日程生成失败，请在插件 WebUI 查看设置或重试。")
        finally:
            event.stop_event()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("日程重建")
    async def rebuild_command(self, event: AstrMessageEvent):
        """管理员：重建当前角色今天的日程。"""
        try:
            env = await self.environment(event.unified_msg_origin, event.get_platform_name())
            if env:
                await self.ensure(env["persona"], env["umo"], force="day")
                yield event.plain_result("已重建今日日程，发送 /日程 查看。")
        except Exception as exc:
            self._report_failure(event.unified_msg_origin, exc)
            yield event.plain_result("重建失败，请检查模型配置。")
        finally:
            event.stop_event()

    @filter.command("日程会话")
    async def session_command(self, event: AstrMessageEvent):
        """查看当前会话来源 ID，供白名单选择。"""
        yield event.plain_result("会话来源 ID：" + event.unified_msg_origin + "\n可在插件 WebUI 的对话白名单中选择。")
        event.stop_event()
