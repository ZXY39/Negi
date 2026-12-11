"""已结束的回合不许再把在飞工具当成 `running` 下发。

第 1 层把收尾兜底补上了，但快照是另一条出站口：只要会话状态里还留着一条
`running` 的在飞快照，刷新三次就会拿到三次"还在跑"的工具行——前端没有别的判据，
只能照它画转圈。这一层是出站闸门：回合没活着就把在飞工具收成 settled 终态。

闸门的判空口径后来放宽过一次（暂停吞气泡那条根因）：只有工具在飞的一轮不再整条丢掉，
否则前端会清掉缓存 inflight，把这一轮的用户行、暂停气泡与工具轨道一起抹掉。不许重画
转圈这件事改由 settled 状态承担——工具一律 `interrupted`，账本与用户行因此留得住。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from g3ku.runtime.api import websocket_ceo


def _running_tool() -> dict[str, Any]:
    return {
        "tool_call_id": "call-1",
        "tool_name": "web_fetch",
        "status": "running",
        "arguments_text": "{}",
        "started_at": "2026-12-08T10:00:00",
    }


def _session(*, is_running: bool, turns: list[dict[str, Any]] | None = None) -> SimpleNamespace:
    snapshot = {
        "status": "running",
        "turn_id": "t1",
        "assistant_text": "",
        "inflight_tools": [_running_tool()],
    }
    return SimpleNamespace(
        _state=SimpleNamespace(is_running=is_running, status="running"),
        _active_turn_id="t1",
        _frontdoor_turns=list(turns or []),
        inflight_turn_snapshot=lambda: dict(snapshot),
        preserved_inflight_turn_snapshot=lambda: None,
    )


def _all_tool_statuses(payload: dict[str, Any]) -> list[str]:
    inflight = payload.get("inflight_turn") or {}
    statuses: list[str] = []
    for turn in list(inflight.get("turns") or []):
        for tool in list(turn.get("tools") or []):
            statuses.append(str(tool.get("status") or ""))
    for tool in list(inflight.get("inflight_tools") or []):
        statuses.append(str(tool.get("status") or ""))
    return statuses


def test_finished_turn_keeps_its_settled_tool_rows_instead_of_dropping_the_turn() -> None:
    session = _session(is_running=False)

    payload = websocket_ceo._build_live_turn_payload(session, "web:test", None)

    inflight = payload["inflight_turn"]
    assert inflight is not None, "只有工具在飞也是展示物，整条丢掉会把这一轮的用户行一起抹掉"
    assert inflight["status"] == "completed", "收尾就是 completed，不许回到 running"
    assert inflight["inflight_tools"] == [], "在飞尾巴要转进 settled"
    assert "running" not in _all_tool_statuses(payload), "已结束回合里不许出现 running 工具行"
    assert inflight["settled_inflight_tools"][0]["status"] == "interrupted"


def test_finished_turn_keeps_its_ledger_but_drops_the_open_tool_tail() -> None:
    turns = [{"seq": 1, "turn_id": "t1", "text": "先看目录", "status": "completed", "tools": []}]
    session = _session(is_running=False, turns=turns)

    payload = websocket_ceo._build_live_turn_payload(session, "web:test", None)

    inflight = payload["inflight_turn"]
    assert inflight is not None
    assert [turn["text"] for turn in inflight["turns"]] == ["先看目录"], "账本轨迹要留下"
    assert inflight["inflight_tools"] == [], "在飞尾巴不许跟着下发"
    assert "running" not in _all_tool_statuses(payload), "已结束回合里不许出现 running 工具行"
    assert inflight["settled_inflight_tools"][0]["finish_reason"] == "no_terminal_frame"


def test_live_turn_still_draws_the_loader_row() -> None:
    session = _session(is_running=True)

    payload = websocket_ceo._build_live_turn_payload(session, "web:test", None)

    inflight = payload["inflight_turn"]
    assert inflight is not None, "进行中的回合必须照常下发，否则工具行会消失"
    assert inflight["inflight_tools"][0]["status"] == "running"
    assert "running" in _all_tool_statuses(payload), "进行中就是该画 loader"
