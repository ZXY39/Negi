from __future__ import annotations

from typing import Any

TURN_ONLY_SYSTEM_NOTE_PREFIX = "System note for this turn only:"
MEMORY_NOTE_READ_TURN_ONLY_OVERLAY = (
    "参考与上方问题相关的一个或多个记忆后继续，如果记忆带有notes则**必须**读取相关note 正文，"
    "不得只看外部简要记忆说明，"
    "**注意如果note已经在之前读取过，正文已经出现在上下文中可直接读，则不允许重复读取**。"
)
MEMORY_NOTE_READ_TURN_ONLY_OVERLAY_WITH_UPDATE_NOTICE = (
    "参考与上方问题相关的一个或多个记忆后继续，"
    "如果记忆带有notes（不限于本轮更新通知中的有关note）则**必须**读取相关note 正文，"
    "不得只看外部简要记忆说明，"
    "**注意如果note已经在之前读取过，正文已经出现在上下文中可直接读，则不允许重复读取**。"
)
_MEMORY_UPDATE_NOTICE_MARKERS = (
    "### Long-term memory updates",
    "### Group memory updates",
    "### Private chat memory updates",
)


def contains_memory_update_notice(messages: Any) -> bool:
    return any(
        marker in str(message.get("content") or "")
        for message in list(messages or [])
        if isinstance(message, dict)
        for marker in _MEMORY_UPDATE_NOTICE_MARKERS
    )


def build_memory_note_read_turn_only_overlay(*, has_update_notice: bool = False) -> str:
    if has_update_notice:
        return MEMORY_NOTE_READ_TURN_ONLY_OVERLAY_WITH_UPDATE_NOTICE
    return MEMORY_NOTE_READ_TURN_ONLY_OVERLAY


def build_turn_only_system_note_message(overlay_text: str | None) -> dict[str, Any] | None:
    text = str(overlay_text or '').strip()
    if not text:
        return None
    return {"role": "user", "content": f"{TURN_ONLY_SYSTEM_NOTE_PREFIX}\n{text}"}


def is_turn_only_system_note_message(message: Any) -> bool:
    if not isinstance(message, dict):
        return False
    if str((message or {}).get("role") or "").strip().lower() != "user":
        return False
    return str((message or {}).get("content") or "").strip().startswith(TURN_ONLY_SYSTEM_NOTE_PREFIX)


def strip_turn_only_system_note_messages(messages: Any) -> list[dict[str, Any]]:
    return [
        dict(item)
        for item in list(messages or [])
        if isinstance(item, dict) and not is_turn_only_system_note_message(item)
    ]


__all__ = [
    "MEMORY_NOTE_READ_TURN_ONLY_OVERLAY",
    "MEMORY_NOTE_READ_TURN_ONLY_OVERLAY_WITH_UPDATE_NOTICE",
    "TURN_ONLY_SYSTEM_NOTE_PREFIX",
    "build_memory_note_read_turn_only_overlay",
    "build_turn_only_system_note_message",
    "contains_memory_update_notice",
    "is_turn_only_system_note_message",
    "strip_turn_only_system_note_messages",
]
