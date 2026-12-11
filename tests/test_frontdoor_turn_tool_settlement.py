"""回合收尾必须给每条在飞工具一个终态。

实盘现象：一轮里并行发出的工具，只要有一条没拿到终态帧，它就会停在 `running`，
之后每次刷新、每次新一轮重建都照这份脏状态重画加载图标，直到重启进程才消失。
根因不是磁盘脏，而是**收尾这一步没有兜底**：`_pending_tool_call_details` 只在
暂停/重建路径上被清空，正常结束、异常结束、被打断结束都留着它。

这两组用例守的就是收尾兜底：账本里不许残留 `running`/`queued`，内存里的在飞表
必须当场释放；`background`/`background_running` 是正常后台态，不能被顺手改掉。
"""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any

from g3ku.runtime.frontdoor.turns import (
    TOOL_INTERRUPTED_FINISH_REASON,
    build_frontdoor_turn_tools,
    interrupt_open_tools,
    interrupt_open_tools_in_turns,
    normalize_frontdoor_turns,
)
from g3ku.runtime.session_agent import RuntimeAgentSession


def _tool(call_id: str, status: str, **extra: Any) -> dict[str, Any]:
    return {
        "tool_call_id": call_id,
        "tool_name": "exec",
        "status": status,
        "arguments_text": "{}",
        "started_at": "2026-12-08T10:00:00",
        **extra,
    }


def test_open_tools_are_settled_as_interrupted_with_finish_reason() -> None:
    tools, settled = interrupt_open_tools(
        [_tool("call-1", "running"), _tool("call-2", "success")],
        finished_at="2026-12-08T10:00:30",
    )

    assert [tool["status"] for tool in tools] == ["interrupted", "success"]
    assert tools[0]["finished_at"] == "2026-12-08T10:00:30"
    assert tools[0]["finish_reason"] == TOOL_INTERRUPTED_FINISH_REASON
    assert [tool["tool_call_id"] for tool in settled] == ["call-1"], "只有残留行算被兜底"
    assert tools[1]["finished_at"] == "", "已经是终态的行一个字节都不许动"


def test_queued_and_running_are_both_settled_but_background_is_not() -> None:
    tools, settled = interrupt_open_tools(
        [
            _tool("call-1", "queued"),
            _tool("call-2", "background"),
            _tool("call-3", "background_running"),
            _tool("call-4", "paused"),
        ],
        finished_at="2026-12-08T10:00:30",
    )

    assert [tool["status"] for tool in tools] == [
        "interrupted",
        "background",
        "background_running",
        "paused",
    ], "后台态与暂停态是正常终局，不能被兜底改写成 interrupted"
    assert [tool["tool_call_id"] for tool in settled] == ["call-1"]


def test_turn_level_settlement_only_touches_the_finished_turn() -> None:
    turns = [
        {"seq": 1, "turn_id": "t1", "text": "", "status": "completed", "tools": [_tool("call-1", "running")]},
        {"seq": 2, "turn_id": "t2", "text": "", "status": "running", "tools": [_tool("call-2", "running")]},
    ]

    settled_turns, settled = interrupt_open_tools_in_turns(
        turns,
        turn_id="t1",
        finished_at="2026-12-08T10:00:30",
    )

    assert [tool["status"] for tool in settled_turns[0]["tools"]] == ["interrupted"]
    assert [tool["status"] for tool in settled_turns[1]["tools"]] == ["running"], "别的回合不受影响"
    assert [tool["tool_call_id"] for tool in settled] == ["call-1"]


def _settlement_agent() -> SimpleNamespace:
    agent = SimpleNamespace(
        _state=SimpleNamespace(session_key="web:test", pending_tool_calls=[], is_running=True, status="running"),
        _pending_tool_call_names={"call-1": "exec", "call-2": "web_fetch"},
        _pending_tool_name_calls={"exec": ["call-1"], "web_fetch": ["call-2"]},
        _pending_tool_call_details={
            "call-1": _tool("call-1", "running"),
            "call-2": _tool("call-2", "running"),
        },
        _frontdoor_turns=[
            {"seq": 1, "turn_id": "t1", "text": "", "status": "completed", "tools": [_tool("call-1", "running")]}
        ],
        _current_turn_id=lambda: "t1",
        _now=lambda: "2026-12-08T10:00:30",
    )
    agent._settle_unfinished_inflight_tool_calls = MethodType(
        RuntimeAgentSession._settle_unfinished_inflight_tool_calls, agent
    )
    return agent


def test_turn_end_releases_the_inflight_table_and_keeps_the_record() -> None:
    agent = _settlement_agent()

    settled = agent._settle_unfinished_inflight_tool_calls()

    assert [item["tool_call_id"] for item in settled] == ["call-1", "call-2"]
    assert all(item["status"] == "interrupted" for item in settled)
    assert all(item["finish_reason"] == TOOL_INTERRUPTED_FINISH_REASON for item in settled)
    # 释放：在飞表与名字索引都不许再留这几条，否则下一轮快照还会把它们挂成 running。
    assert agent._pending_tool_call_details == {}
    assert agent._pending_tool_call_names == {}
    assert agent._pending_tool_name_calls == {}
    # 留痕：账本里那一条同一次调用要跟着落终态，用户看到的是「未收尾」而不是消失。
    ledger_tool = agent._frontdoor_turns[0]["tools"][0]
    assert ledger_tool["status"] == "interrupted"
    assert ledger_tool["finished_at"] == "2026-12-08T10:00:30"


def test_turn_end_with_nothing_in_flight_is_a_no_op() -> None:
    agent = _settlement_agent()
    agent._pending_tool_call_details = {}
    agent._pending_tool_call_names = {}
    agent._pending_tool_name_calls = {}

    assert agent._settle_unfinished_inflight_tool_calls() == []


# -- 标题数据穿过账本归一化 ----------------------------------------------------------
# 账本 chip 的标题取 `arguments_path` / `tool_purpose`（有就直接用，没有才去解析入参）。
# 归一化是每次落账、每次重建都要走的咽喉点：这里丢掉它们，尾巴 chip 的标题就退成
# 「打开文件 / 调用 exec 工具」，而实时条带同时还是具体标题——同一跳两副标题。


def test_open_tool_settlement_keeps_the_title_fields() -> None:
    tools, _settled = interrupt_open_tools(
        [
            _tool("call-1", "running", arguments_path="C:/x/a.py", tool_purpose="检查测试"),
        ],
        finished_at="2026-12-08T10:00:30",
    )

    assert tools[0]["status"] == "interrupted"
    assert tools[0]["arguments_path"] == "C:/x/a.py"
    assert tools[0]["tool_purpose"] == "检查测试"


def test_turn_normalization_round_trips_the_title_fields() -> None:
    turns = [
        {
            "seq": 1,
            "turn_id": "t1",
            "text": "",
            "status": "completed",
            "tools": [
                _tool(
                    "call-1",
                    "success",
                    arguments_path="C:/x/a.py",
                    tool_purpose="检查测试",
                    contract_delivery="content_open",
                ),
                _tool("call-2", "success"),
            ],
        }
    ]

    normalized = normalize_frontdoor_turns(turns)

    first, second = normalized[0]["tools"]
    assert first["arguments_path"] == "C:/x/a.py"
    assert first["tool_purpose"] == "检查测试"
    # 与既有的条件键共存：谁都不覆盖谁。
    assert first["contract_delivery"] == "content_open"
    # 没有这两格的行保持原样（旧前端/旧数据都按缺键处理）。
    assert "arguments_path" not in second
    assert "tool_purpose" not in second


def test_build_turn_tools_derives_the_title_fields_from_arguments() -> None:
    tools = build_frontdoor_turn_tools(
        [
            {"id": "call-1", "name": "filesystem_write", "arguments": {"path": "C:/x/a.py", "content": "x"}},
            {"id": "call-2", "name": "exec", "arguments": {"command": "ls", "purpose": "  检查  测试 "}},
            # 入参是 JSON 字符串（历史回放/摘要档）：best-effort 解析，解析不了就不带。
            {"id": "call-3", "name": "filesystem_write", "arguments": '{"path": "C:/y/b.md"}'},
            {"id": "call-4", "name": "exec", "arguments": "exec (command=ls)"},
        ],
        [],
    )

    assert [(tool.get("arguments_path"), tool.get("tool_purpose")) for tool in tools] == [
        ("C:/x/a.py", None),
        (None, "检查 测试"),
        ("C:/y/b.md", None),
        (None, None),
    ]
