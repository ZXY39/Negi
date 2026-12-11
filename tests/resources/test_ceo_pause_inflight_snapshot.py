"""手动暂停那一轮只有工具在飞时，出站闸门不许把整条在飞快照丢掉。

暂停先把 `is_running` 置 false，随后「安全停止」那一步会推一次 turn patch：`_settle_stale_inflight_turn`
把这条快照判成残留、又因为 turns 与正文都还空而整条返回 `None`，前端随即清掉缓存 inflight，
本轮的用户行、暂停气泡与工具轨道一起消失（刷新才回来）。闸门只该丢弃连展示物都没有的空壳：
在飞工具本身就是展示物，收进 settled 之后照常下发；状态跟着快照走，paused 仍是 paused，
正常收尾仍是 completed，不许把 settled 的工具画回 running。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from g3ku.runtime.api.websocket_ceo import _settle_stale_inflight_turn


def _tool(status: str = "running") -> dict[str, Any]:
    return {
        "tool_call_id": "call-1",
        "tool_name": "exec",
        "status": status,
        "arguments_text": '{"command": "sleep 60"}',
        "started_at": "2026-12-11T10:00:00",
    }


def _session(*, is_running: bool, turn_id: str = "t1") -> SimpleNamespace:
    return SimpleNamespace(
        _state=SimpleNamespace(is_running=is_running),
        _active_turn_id=turn_id,
    )


def _snapshot(*, status: str, tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        "status": status,
        "turn_id": "t1",
        "source": "user",
        "assistant_text": "",
        "user_messages": [{"role": "user", "content": "运行一个60s的exec测试"}],
    }
    if tools:
        snapshot["inflight_tools"] = list(tools)
    return snapshot


def _statuses(payload: dict[str, Any] | None) -> list[str]:
    if not isinstance(payload, dict):
        return []
    statuses = [
        str(tool.get("status") or "")
        for tool in list(payload.get("settled_inflight_tools") or [])
        if isinstance(tool, dict)
    ]
    statuses.extend(
        str(tool.get("status") or "")
        for tool in list(payload.get("inflight_tools") or [])
        if isinstance(tool, dict)
    )
    return statuses


def test_paused_turn_with_only_inflight_tools_survives_the_gate() -> None:
    session = _session(is_running=False)
    snapshot = _snapshot(status="paused", tools=[_tool()])

    settled = _settle_stale_inflight_turn(session, snapshot)

    assert settled is not None, "只有工具在飞也是展示物，不许整条丢掉（否则暂停本轮凭空消失）"
    assert settled["status"] == "paused", "暂停的那一轮必须仍是 paused，别被抹成 completed"
    assert settled["inflight_tools"] == [], "在飞尾巴要转进 settled"
    assert [tool["tool_call_id"] for tool in settled["settled_inflight_tools"]] == ["call-1"]
    assert "running" not in _statuses(settled), "settled 的工具不许留着 running 再画一圈转圈"


def test_paused_turn_without_any_payload_is_still_dropped() -> None:
    session = _session(is_running=False)
    snapshot = _snapshot(status="paused")

    assert _settle_stale_inflight_turn(session, snapshot) is None, "连工具都没有的空壳照旧不下发"


def test_live_turn_passes_through_untouched() -> None:
    session = _session(is_running=True)
    snapshot = _snapshot(status="running", tools=[_tool()])

    settled = _settle_stale_inflight_turn(session, snapshot)

    assert settled is snapshot, "进行中的回合原样放行，不复制、不改写"
    assert settled["status"] == "running"
    assert [tool["status"] for tool in settled["inflight_tools"]] == ["running"], "活着的工具照常画 loader"


def test_completed_turn_keeps_settled_tools_without_running_them_again() -> None:
    session = _session(is_running=False)
    snapshot = _snapshot(status="completed", tools=[_tool()])

    settled = _settle_stale_inflight_turn(session, snapshot)

    assert settled is not None, "已收尾但那批工具没有终态帧：留成 settled 轨迹，别把用户行一起丢"
    assert settled["status"] == "completed", "正常收尾不许被改成 running 或 paused"
    assert settled["inflight_tools"] == []
    assert "running" not in _statuses(settled)
    assert settled["settled_inflight_tools"][0]["status"] == "interrupted"
