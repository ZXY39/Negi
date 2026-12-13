from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loguru import logger

# 前门装配每跳都要问"这条会话有没有待投的后台事件"，而心跳服务实例由 web 壳持有。
# 两边互相 import 会成环，所以用一个只装回调的叶子模块对接。
_pending_reader: Callable[[str], dict[str, Any] | None] | None = None
_consumed_sink: Callable[[str, dict[str, Any]], None] | None = None


def register(
    *,
    pending_reader: Callable[[str], dict[str, Any] | None],
    consumed_sink: Callable[[str, dict[str, Any]], None],
) -> None:
    global _pending_reader, _consumed_sink
    _pending_reader = pending_reader
    _consumed_sink = consumed_sink


def clear() -> None:
    global _pending_reader, _consumed_sink
    _pending_reader = None
    _consumed_sink = None


def pending_events(session_key: str) -> dict[str, Any] | None:
    reader = _pending_reader
    key = str(session_key or "").strip()
    if reader is None or not key:
        return None
    try:
        payload = reader(key)
    except Exception:
        logger.exception("heartbeat pending events failed for {}", key)
        return None
    return payload if isinstance(payload, dict) else None


def mark_consumed(session_key: str, payload: dict[str, Any]) -> None:
    sink = _consumed_sink
    key = str(session_key or "").strip()
    if sink is None or not key or not isinstance(payload, dict):
        return
    try:
        sink(key, payload)
    except Exception:
        # 事件正文已经在请求体里；销账失败不能撤回注入，下一次靠已注入去重键兜底。
        logger.exception("heartbeat event consume failed for {}", key)
