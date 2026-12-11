"""在飞工具与被暂停的工具必须能从快照车道重建出来。

账本 `_frontdoor_turns` 只在**工具周期收尾**才写 `tools[]`，所以正在跑的工具在账本里
根本不存在；手动暂停又会掐掉整个回合链，工具永远走不到收尾。两条都要求这份明细另有
落点：运行中随在飞快照下发，暂停时钉在归档行的 metadata 上。
"""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any

from g3ku.runtime.api import websocket_ceo
from g3ku.runtime.session_agent import RuntimeAgentSession


def _session_stub() -> SimpleNamespace:
    agent = SimpleNamespace(
        _pending_tool_call_names={},
        _pending_tool_name_calls={},
        _pending_tool_call_details={},
        _tool_seq=0,
        _now=lambda: "2026-12-07T10:00:00",
        _normalize_tool_name=lambda name: str(name or "").strip() or "tool",
        _event_tool_call_id=lambda data: str((data or {}).get("tool_call_id") or "").strip(),
    )
    agent._discard_pending_tool_call = MethodType(RuntimeAgentSession._discard_pending_tool_call, agent)
    agent._register_pending_tool_call = MethodType(RuntimeAgentSession._register_pending_tool_call, agent)
    return agent


def test_registering_a_tool_call_keeps_its_ledger_shaped_detail() -> None:
    agent = _session_stub()

    call_id = agent._register_pending_tool_call(
        "exec",
        {"tool_call_id": "call-1", "arguments_text": '{"purpose":"跑 80 秒"}'},
    )

    assert call_id == "call-1"
    assert agent._pending_tool_call_details["call-1"] == {
        "tool_call_id": "call-1",
        "tool_name": "exec",
        "status": "running",
        "arguments_text": '{"purpose":"跑 80 秒"}',
        "started_at": "2026-12-07T10:00:00",
    }


def test_registering_a_tool_call_keeps_the_path_and_purpose_for_the_ledger_row() -> None:
    """在飞明细要自己带标题数据：尾巴 chip 只有 hint 串时标题只能退成「写入文件」。

    这两个键是账本那条路唯一的取数来源（实时帧的 `arguments_path` / `tool_purpose`
    传不到这里），少了它们同一跳工具在两条车道上就是两副标题。
    """
    agent = _session_stub()

    agent._register_pending_tool_call(
        "filesystem_write",
        {
            "tool_call_id": "call-1",
            "arguments_text": "filesystem_write (path=C:/x/a.py, content=...)",
            "arguments_path": " C:/x/a.py ",
            "tool_purpose": "",
        },
    )
    assert agent._pending_tool_call_details["call-1"]["arguments_path"] == "C:/x/a.py"
    # 空值不落键：旧调用方/旧断言看到的还是原来那五个键。
    assert "tool_purpose" not in agent._pending_tool_call_details["call-1"]

    agent._register_pending_tool_call(
        "exec",
        {"tool_call_id": "call-2", "arguments_path": "", "tool_purpose": " 检查测试 "},
    )
    assert agent._pending_tool_call_details["call-2"]["tool_purpose"] == "检查测试"
    assert "arguments_path" not in agent._pending_tool_call_details["call-2"]


def test_resolving_a_tool_call_drops_its_detail() -> None:
    agent = _session_stub()
    agent._register_pending_tool_call("exec", {"tool_call_id": "call-1"})
    assert "call-1" in agent._pending_tool_call_details

    agent._discard_pending_tool_call("call-1")

    assert agent._pending_tool_call_details == {}


def test_live_turn_payload_carries_inflight_tools_as_a_ledger_turn() -> None:
    inflight = {
        "status": "running",
        "turn_id": "t1",
        "assistant_text": "",
        "inflight_tools": [
            {
                "tool_call_id": "call-1",
                "tool_name": "exec",
                "status": "running",
                "arguments_text": "{}",
                "started_at": "2026-12-07T10:00:00",
            }
        ],
    }
    session = SimpleNamespace(
        _frontdoor_turns=[{"seq": 1, "turn_id": "t1", "text": "先看目录", "tools": []}],
        inflight_turn_snapshot=lambda: inflight,
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:test", None)

    turns = payload["inflight_turn"]["turns"]
    assert len(turns) == 2, "在飞工具要挂成一条尾部 turn，而不是并进已有那条"
    assert turns[0]["text"] == "先看目录"
    assert turns[1]["seq"] == 2
    assert turns[1]["tools"][0]["tool_call_id"] == "call-1"
    assert turns[1]["tools"][0]["status"] == "running"


def test_inflight_tool_keeps_its_path_and_purpose_on_the_trailing_ledger_turn() -> None:
    """在飞明细 → 快照 → 尾部 turn：路径与 purpose 一路不能掉。

    掉一个字段，尾巴 chip 的标题就只能从被截断的 hint 串里猜，于是同一跳工具在
    「实时条带」与「账本尾巴」上是两副标题。
    """
    agent = _session_stub()
    agent._register_pending_tool_call(
        "filesystem_write",
        {
            "tool_call_id": "call-1",
            "arguments_text": "filesystem_write (path=C:/x/a.py, content=...)",
            "arguments_path": "C:/x/a.py",
            "tool_purpose": "",
        },
    )
    agent._register_pending_tool_call(
        "exec",
        {"tool_call_id": "call-2", "arguments_text": "exec (command=ls)", "tool_purpose": "检查测试"},
    )
    inflight = {
        "status": "running",
        "turn_id": "t1",
        "assistant_text": "",
        # 与 `_build_execution_context_snapshot` 同一口径：明细原样进快照。
        "inflight_tools": [dict(detail) for detail in agent._pending_tool_call_details.values()],
    }
    session = SimpleNamespace(
        _frontdoor_turns=[],
        inflight_turn_snapshot=lambda: inflight,
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:test", None)

    tools = payload["inflight_turn"]["turns"][-1]["tools"]
    assert [(tool["tool_name"], tool.get("arguments_path"), tool.get("tool_purpose")) for tool in tools] == [
        ("filesystem_write", "C:/x/a.py", None),
        ("exec", None, "检查测试"),
    ]


def test_snapshot_projects_paused_tools_of_an_archived_pause_row() -> None:
    rows: list[dict[str, Any]] = [
        {
            "role": "assistant",
            "content": "已暂停",
            "turn_id": "t1",
            "status": "paused",
            "metadata": {
                "source": "manual_pause_archive",
                "history_visible": False,
                "archived_paused_turn": True,
                "paused_tools": [
                    {
                        "tool_call_id": "call-1",
                        "tool_name": "exec",
                        "status": "paused",
                        "arguments_text": "{}",
                        "started_at": "2026-12-07T10:00:00",
                    }
                ],
            },
        }
    ]

    snapshot = websocket_ceo._build_ceo_snapshot(rows, session_id="web:test", defer_artifact_usage=True)

    assert len(snapshot) == 1
    tools = snapshot[0]["turns"][-1]["tools"]
    assert tools[0]["tool_call_id"] == "call-1"
    assert tools[0]["status"] == "paused"


def test_snapshot_keeps_a_pause_row_whose_only_content_is_the_paused_tool() -> None:
    rows: list[dict[str, Any]] = [
        {
            "role": "assistant",
            "content": "",
            "turn_id": "t1",
            "status": "paused",
            "metadata": {
                "source": "manual_pause_archive",
                "paused_tools": [{"tool_call_id": "call-1", "tool_name": "exec", "status": "paused"}],
            },
        }
    ]

    snapshot = websocket_ceo._build_ceo_snapshot(rows, session_id="web:test", defer_artifact_usage=True)

    assert len(snapshot) == 1, "只带暂停工具的归档行不能被空行过滤掉"
    assert snapshot[0]["turns"][-1]["tools"][0]["status"] == "paused"
