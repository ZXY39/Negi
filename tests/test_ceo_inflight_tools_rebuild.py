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
