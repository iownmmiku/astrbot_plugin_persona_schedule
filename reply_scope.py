"""Whether AstrBot itself would answer a message.

Queueing replaces AstrBot's normal reply while the character is busy, so it
must follow the same rules as the default reply. The checks mirror AstrBot's
process and agent stages, which run only after the plugin's message hook.
"""
from __future__ import annotations

from collections.abc import Mapping

# Segments AstrBot sends to the model even when a message has no text.
_CONTENT_PARTS = {"Image", "File", "Record", "Video", "Reply"}


def has_content(event) -> bool:
    """False for platform notices (recall, poke, typing), which carry nothing."""
    value = getattr(event, "message_str", "")
    if isinstance(value, str) and value.strip():
        return True
    parts = getattr(getattr(event, "message_obj", None), "message", None)
    if parts is None:
        return True  # Unknown shape: never drop a message because of it.
    return any(base.__name__ in _CONTENT_PARTS for part in parts for base in type(part).__mro__)


def _provider_settings(config) -> Mapping:
    value = config.get("provider_settings") if isinstance(config, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def addressed_to_ai(event, config) -> bool:
    """Wake state, suppression by other plugins and the extra AI wake prefix."""
    if not getattr(event, "is_at_or_wake_command", False) or getattr(event, "call_llm", False):
        return False
    prefix = _provider_settings(config).get("wake_prefix") or ""
    # AstrBot has already cut the bot prefix off the text and ignores it here.
    for bot_prefix in (config.get("wake_prefix") or ()) if prefix else ():
        if prefix.startswith(bot_prefix):
            prefix = prefix[len(bot_prefix):]
    return str(getattr(event, "message_str", "")).startswith(prefix)


async def ai_enabled(config, umo) -> bool:
    """The global AI switch and the switch of this one session."""
    if not _provider_settings(config).get("enable", True):
        return False
    try:
        from astrbot.core.star.session_llm_manager import SessionServiceManager

        return bool(await SessionServiceManager.is_llm_enabled_for_session(umo))
    except Exception:
        return True  # Missing or changed API: keep the previous behaviour.
