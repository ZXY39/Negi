"""注入消息的来源标记。

运行时往上下文里塞的每一类块（本轮提示、运行时通知、静默台账、通知尾块、
转述通知、心跳/cron 事件、工具契约块）都带一份 `metadata.mid_insert`：
`id` 是这一条注入的临时长 id，`kind` 是家族名。剥离与折叠只认这份标记，
不再靠正文前缀猜来源——前缀会把恰好以同样文字开头的用户消息一起吞掉。

老数据没有这份 metadata，判定侧仍保留前缀兜底，等存量转录自然淘汰。
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

INJECTION_META_KEY = "mid_insert"


def new_injection_metadata(kind: str) -> dict[str, dict[str, str]]:
    """给一条注入消息生成来源标记；kind 为空时返回空 dict（不标记）。"""
    normalized = str(kind or "").strip()
    if not normalized:
        return {}
    return {INJECTION_META_KEY: {"id": uuid4().hex, "kind": normalized}}


def _metadata_of(value: Any) -> dict[str, Any]:
    metadata = value.get("metadata") if isinstance(value, dict) else getattr(value, "metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def injection_kind(value: Any) -> str:
    block = _metadata_of(value).get(INJECTION_META_KEY)
    if not isinstance(block, dict):
        return ""
    return str(block.get("kind") or "").strip()


def injection_id(value: Any) -> str:
    block = _metadata_of(value).get(INJECTION_META_KEY)
    if not isinstance(block, dict):
        return ""
    return str(block.get("id") or "").strip()


def is_injection_of_kind(value: Any, *kinds: str) -> bool:
    current = injection_kind(value)
    if not current:
        return False
    return current in {str(kind or "").strip() for kind in kinds}


__all__ = [
    "INJECTION_META_KEY",
    "new_injection_metadata",
    "injection_kind",
    "injection_id",
    "is_injection_of_kind",
]
