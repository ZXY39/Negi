"""`tool_start` 帧必须带模型轮号：前端按它把「同一次模型轮」的 chip 收进同一条条带。

轮号本身的口径在 `turns.next_frontdoor_turn_seq`（单测在 test_frontdoor_turns.py）；
这里只钉发帧这一侧：有正整数就带，没有就整格不带——老帧没有这个键时前端要能原样退化。
"""

from __future__ import annotations

import pytest

from g3ku.agent.tools.base import Tool
from g3ku.runtime.frontdoor._ceo_support import CeoFrontDoorSupport


class _FakeTools:
    def push_runtime_context(self, _context):
        return object()

    def pop_runtime_context(self, _token):
        return None


class _FakeLoop:
    def __init__(self) -> None:
        self.tools = _FakeTools()


class _Harness(CeoFrontDoorSupport):
    def __init__(self, loop) -> None:
        self._loop = loop


class _QuickTool(Tool):
    @property
    def name(self) -> str:
        return "quick_tool"

    @property
    def description(self) -> str:
        return "quick"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs):
        return "quick-result"


def _context(**extra) -> dict:
    return {
        "session_key": "web:test",
        "actor_role": "ceo",
        "fs_read_roots": (),
        "tool_watchdog": {
            "default_timeout_seconds": 600,
            "poll_interval_seconds": 0.01,
            "auto_background_seconds": 600,
        },
        **extra,
    }


async def _start_event_data(runtime_context: dict) -> dict:
    events: list[tuple[str, dict]] = []
    harness = _Harness(_FakeLoop())

    def _on_progress(content, **kwargs):
        events.append((str(content), dict(kwargs)))

    await harness._execute_tool_call_with_raw_result(
        tool=_QuickTool(),
        tool_name="quick_tool",
        arguments={},
        runtime_context=runtime_context,
        on_progress=_on_progress,
        tool_call_id="call-seq-1",
    )

    starts = [payload for _content, payload in events if payload.get("event_kind") == "tool_start"]
    assert len(starts) == 1, "一次调用只发一条 tool_start"
    return starts[0].get("event_data") or {}


@pytest.mark.asyncio
async def test_tool_start_carries_frontdoor_turn_seq() -> None:
    event_data = await _start_event_data(_context(frontdoor_turn_seq=7))

    assert event_data["turn_seq"] == 7
    # 同一条帧上的其它字段不受影响：前端按 tool_call_id 认身份，按轮号找条带。
    assert event_data["tool_name"] == "quick_tool"
    assert event_data["tool_call_id"] == "call-seq-1"


@pytest.mark.asyncio
async def test_tool_start_omits_turn_seq_without_a_round_number() -> None:
    # 没有轮号（老进程 / 旁路执行）：整格不带，前端退回单条带。
    assert "turn_seq" not in await _start_event_data(_context())


@pytest.mark.asyncio
async def test_tool_start_omits_non_positive_turn_seq() -> None:
    # 0 / None / 负数都不是合法轮号：塞进帧里会让前端把这些调用并到「第 0 轮」。
    for bogus in (0, -3, None, "5", True):
        assert "turn_seq" not in await _start_event_data(_context(frontdoor_turn_seq=bogus)), bogus
