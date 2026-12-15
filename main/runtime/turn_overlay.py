"""本轮提示（turn-only note）的构造、识别与剥离。

新注入带 `metadata.mid_insert.kind == "turn_only_note"`，剥离只认这份标记。
正文不再使用英文前缀，也不再用前缀猜来源——否则用户照着这段前缀提问时，
消息会被当成运行时注入直接摘掉，模型侧表现为「本轮没有用户请求」。

存量转录里的老注入没有标记，按「旧前缀 + 固定正文全等」兜底识别：只认那两段
原文，不认任意前缀，避免把用户消息一起吞掉。
"""

from __future__ import annotations

from typing import Any

from g3ku.runtime.injection_meta import injection_kind, new_injection_metadata

TURN_ONLY_NOTE_KIND = "turn_only_note"

# 已退役的前缀：新注入不再写它，只为识别老转录里的存量块保留。
TURN_ONLY_SYSTEM_NOTE_PREFIX = "System note for this turn only:"

# 本轮提示正文：头部 + 可选的三条。记忆行只在同步记忆的节点上出现，
# 子 Agent 行只在能派生子节点/异步任务的节点上出现；skills 行恒有。
TURN_ONLY_NOTE_HEADER = '处理上方消息的内容前注意以下点：'
MEMORY_NOTE_READ_BULLET = (
    '- 必须参考上方或者通知中相关的一个或多个记忆，用memory_search工具搜索归并区有关联的关键词'
    '或者搜索可能的关键词定位记忆，如果记忆带有notes则**必须**读取相关note 正文，'
    '不得只看简要说明，**注意如果note已经在之前读取过，正文在上下文中可读，则不允许重复读取**，'
    '如果记忆存在错误则提交修改。'
)
SKILL_REFERENCE_BULLET = '- 必须读取描述上有关的skills作为参考或者标准'
AGENT_DELEGATION_BULLET = '- 注意评估任务是否需要派子Agents节点完成'


def build_node_turn_only_overlay(*, memory_synced: bool, can_delegate: bool) -> str:
    """按节点能力裁剪的本轮提示；调用点负责判定两个条件。"""
    lines = [TURN_ONLY_NOTE_HEADER]
    if memory_synced:
        lines.append(MEMORY_NOTE_READ_BULLET)
    lines.append(SKILL_REFERENCE_BULLET)
    if can_delegate:
        lines.append(AGENT_DELEGATION_BULLET)
    return '\n'.join(lines)


# 兼容旧调用点：三行全带的完整形态。
MEMORY_NOTE_READ_TURN_ONLY_OVERLAY = build_node_turn_only_overlay(
    memory_synced=True, can_delegate=True
)

# 存量老注入的正文（含/不含更新通知两版），只用于全等兜底。
_LEGACY_TURN_ONLY_BODIES = (
    "参考与上方问题相关的一个或多个记忆后继续，如果记忆带有notes则**必须**读取相关note 正文，"
    "不得只看外部简要记忆说明，"
    "**注意如果note已经在之前读取过，正文已经出现在上下文中可直接读，则不允许重复读取**。",
    "参考与上方问题相关的一个或多个记忆后继续，"
    "如果记忆带有notes（不限于本轮更新通知中的有关note）则**必须**读取相关note 正文，"
    "不得只看外部简要记忆说明，"
    "**注意如果note已经在之前读取过，正文已经出现在上下文中可直接读，则不允许重复读取**。",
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
    """旧入口：返回三行全带的完整形态，仅供未判能力的调用点兼容。

    `has_update_notice` 仅为调用点兼容保留，不参与分支。
    """
    _ = has_update_notice
    return MEMORY_NOTE_READ_TURN_ONLY_OVERLAY


def build_turn_only_system_note_message(overlay_text: str | None) -> dict[str, Any] | None:
    text = str(overlay_text or '').strip()
    if not text:
        return None
    return {
        "role": "user",
        "content": text,
        "metadata": new_injection_metadata(TURN_ONLY_NOTE_KIND),
    }


def _is_legacy_turn_only_note(message: dict[str, Any]) -> bool:
    content = str(message.get("content") or "").strip()
    if not content.startswith(TURN_ONLY_SYSTEM_NOTE_PREFIX):
        return False
    body = content[len(TURN_ONLY_SYSTEM_NOTE_PREFIX) :].strip()
    return body in _LEGACY_TURN_ONLY_BODIES


def is_turn_only_system_note_message(message: Any) -> bool:
    if not isinstance(message, dict):
        return False
    if str((message or {}).get("role") or "").strip().lower() != "user":
        return False
    if injection_kind(message) == TURN_ONLY_NOTE_KIND:
        return True
    return _is_legacy_turn_only_note(message)


def strip_turn_only_system_note_messages(messages: Any) -> list[dict[str, Any]]:
    return [
        dict(item)
        for item in list(messages or [])
        if isinstance(item, dict) and not is_turn_only_system_note_message(item)
    ]


__all__ = [
    "AGENT_DELEGATION_BULLET",
    "MEMORY_NOTE_READ_BULLET",
    "MEMORY_NOTE_READ_TURN_ONLY_OVERLAY",
    "SKILL_REFERENCE_BULLET",
    "TURN_ONLY_NOTE_HEADER",
    "TURN_ONLY_NOTE_KIND",
    "TURN_ONLY_SYSTEM_NOTE_PREFIX",
    "build_memory_note_read_turn_only_overlay",
    "build_node_turn_only_overlay",
    "build_turn_only_system_note_message",
    "contains_memory_update_notice",
    "is_turn_only_system_note_message",
    "strip_turn_only_system_note_messages",
]
