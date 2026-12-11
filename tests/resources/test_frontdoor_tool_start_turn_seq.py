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


# -- 真实链路：event_data → AgentEvent → `ceo.agent.tool` 帧 -------------------
# 只测发帧侧不够：帧要穿过序列化层才到浏览器。那一层漏一个键，前端读到的就是
# undefined，所有 chip 都落回第 0 轮单条带——功能看起来"做了但没生效"。

from g3ku.core.events import AgentEvent  # noqa: E402
from g3ku.heartbeat.session_service import WebSessionHeartbeatService  # noqa: E402
from g3ku.runtime.api import websocket_ceo  # noqa: E402
from g3ku.runtime.frontdoor.turns import coerce_turn_seq  # noqa: E402


def _start_event(event_data: dict) -> AgentEvent:
    return AgentEvent(
        type="tool_execution_start",
        timestamp="2026-12-11T09:00:00",
        payload={
            "tool_name": str(event_data.get("tool_name") or "quick_tool"),
            "tool_call_id": str(event_data.get("tool_call_id") or "call-seq-1"),
            "text": "quick_tool ()",
            "kind": "tool_start",
            "source": "user",
            "data": dict(event_data),
        },
    )


def test_websocket_serializer_passes_the_round_number_through() -> None:
    serialized = websocket_ceo._serialize_tool_event(
        _start_event({"tool_name": "quick_tool", "tool_call_id": "call-seq-1", "turn_seq": 8})
    )

    assert serialized is not None
    assert serialized["turn_seq"] == 8
    # 前端按这几个键认身份、定条带：序列化层改了名字，前端读到的就是 undefined。
    assert serialized["kind"] == "tool_start"
    assert serialized["status"] == "running"
    assert serialized["tool_call_id"] == "call-seq-1"


@pytest.mark.parametrize("bogus", [0, -3, None, "5", True])
def test_websocket_serializer_omits_illegal_round_numbers(bogus) -> None:
    serialized = websocket_ceo._serialize_tool_event(
        _start_event({"tool_call_id": "call-seq-1", "turn_seq": bogus})
    )

    assert serialized is not None
    assert "turn_seq" not in serialized


def test_websocket_serializer_omits_turn_seq_when_the_frame_has_none() -> None:
    serialized = websocket_ceo._serialize_tool_event(_start_event({"tool_call_id": "call-seq-1"}))

    assert serialized is not None
    assert "turn_seq" not in serialized


def test_heartbeat_serializer_passes_the_round_number_through() -> None:
    # 心跳内部轮也跑 frontdoor 工具，这条车道的序列化同样要带轮号。
    service = object.__new__(WebSessionHeartbeatService)

    serialized = service._serialize_tool_event(
        _start_event({"tool_call_id": "call-seq-1", "turn_seq": 8})
    )

    assert serialized is not None
    assert serialized["turn_seq"] == 8


def test_heartbeat_serializer_omits_absent_or_illegal_round_numbers() -> None:
    service = object.__new__(WebSessionHeartbeatService)

    for data in (
        {"tool_call_id": "call-seq-1"},
        {"tool_call_id": "call-seq-1", "turn_seq": 0},
        {"tool_call_id": "call-seq-1", "turn_seq": "-2"},
        {"tool_call_id": "call-seq-1", "turn_seq": False},
    ):
        serialized = service._serialize_tool_event(_start_event(data))
        assert serialized is not None
        assert "turn_seq" not in serialized, data


@pytest.mark.asyncio
async def test_real_tool_start_frame_still_carries_the_round_number_after_serialization() -> None:
    """发帧侧 → 序列化层：一条真实 tool_start 的轮号必须活到 `ceo.agent.tool` 帧。"""
    events: list[tuple[str, dict]] = []
    harness = _Harness(_FakeLoop())

    def _on_progress(content, **kwargs):
        events.append((str(content), dict(kwargs)))

    await harness._execute_tool_call_with_raw_result(
        tool=_QuickTool(),
        tool_name="quick_tool",
        arguments={},
        runtime_context=_context(frontdoor_turn_seq=8),
        on_progress=_on_progress,
        tool_call_id="call-seq-1",
    )
    start_data = next(
        dict(payload.get("event_data") or {})
        for _content, payload in events
        if payload.get("event_kind") == "tool_start"
    )

    serialized = websocket_ceo._serialize_tool_event(_start_event(start_data))

    assert serialized is not None
    assert serialized["turn_seq"] == 8
    assert serialized["tool_call_id"] == "call-seq-1"
    assert serialized["kind"] == "tool_start"


def test_coerce_turn_seq_accepts_only_positive_integers() -> None:
    assert coerce_turn_seq(8) == 8
    assert coerce_turn_seq(1) == 1
    for bogus in (0, -3, None, "5", True, False, 3.5):
        assert coerce_turn_seq(bogus) == 0, bogus


# -- 标题数据：两条序列化出口都要透传 ----------------------------------------------
# 与轮号同一条教训：白名单出口漏一个键，前端读到的就是 undefined。`arguments_path` /
# `tool_purpose` 是 chip 标题唯一的取数来源，缺一个就退成「打开文件 / 调用 exec 工具」。


def test_websocket_serializer_passes_path_and_purpose_through() -> None:
    serialized = websocket_ceo._serialize_tool_event(
        _start_event(
            {
                "tool_name": "filesystem_write",
                "tool_call_id": "call-1",
                "arguments_path": "C:/x/a.md",
                "tool_purpose": "检查测试",
            }
        )
    )

    assert serialized is not None
    assert serialized["arguments_path"] == "C:/x/a.md"
    assert serialized["tool_purpose"] == "检查测试"


def test_heartbeat_serializer_passes_path_and_purpose_through() -> None:
    # 心跳内部轮跑的是同一批 frontdoor 工具，这条车道漏了就一直只有泛称标题。
    service = object.__new__(WebSessionHeartbeatService)

    serialized = service._serialize_tool_event(
        _start_event(
            {
                "tool_name": "filesystem_write",
                "tool_call_id": "call-1",
                "arguments_path": " C:/x/a.md ",
                "tool_purpose": " 检查测试 ",
            }
        )
    )

    assert serialized is not None
    assert serialized["arguments_path"] == "C:/x/a.md"
    assert serialized["tool_purpose"] == "检查测试"


def test_heartbeat_serializer_keeps_the_web_exit_shape_without_a_purpose() -> None:
    """与 web 出口同口径：路径带空串，purpose 只在非空时带（前端按 truthy 判）。"""
    service = object.__new__(WebSessionHeartbeatService)

    serialized = service._serialize_tool_event(_start_event({"tool_call_id": "call-1"}))

    assert serialized is not None
    assert serialized["arguments_path"] == ""
    assert "tool_purpose" not in serialized


@pytest.mark.asyncio
async def test_real_tool_start_frame_keeps_path_and_purpose_after_serialization() -> None:
    """发帧侧 → 两条序列化：真实 tool_start 的标题数据必须活到 `ceo.agent.tool` 帧。"""
    service = object.__new__(WebSessionHeartbeatService)

    for tool_name, arguments, expected in (
        ("content_open", {"path": "C:/x/a.md"}, {"arguments_path": "C:/x/a.md"}),
        ("exec", {"purpose": "检查测试"}, {"tool_purpose": "检查测试"}),
    ):
        events: list[tuple[str, dict]] = []
        harness = _Harness(_FakeLoop())

        def _on_progress(content, **kwargs):
            events.append((str(content), dict(kwargs)))

        await harness._execute_tool_call_with_raw_result(
            tool=_QuickTool(),
            tool_name=tool_name,
            arguments=arguments,
            runtime_context=_context(),
            on_progress=_on_progress,
            tool_call_id="call-title-1",
        )
        start_data = next(
            dict(payload.get("event_data") or {})
            for _content, payload in events
            if payload.get("event_kind") == "tool_start"
        )
        frame = _start_event(start_data)

        for serialized in (websocket_ceo._serialize_tool_event(frame), service._serialize_tool_event(frame)):
            assert serialized is not None
            for key, value in expected.items():
                assert serialized[key] == value, (tool_name, key)

