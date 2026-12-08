"""同源排查的回归：其余几条"可能永远不落终态"的写入点。

方案里的四项逐一核过，两项是缺陷（已在第 1 层修掉），三项靠同一跳兜底收口，这里把
收口行为钉住，避免以后谁把兜底只接在某一个出口上：

1. 并行工具批处理：一个兄弟抛异常会整批抛出（`_merge_ordered_tool_results` 对缺结果
   直接 RuntimeError），其余兄弟进 `turn_failed` 兜底。
2. 直调投递与 loader 族：那一族在 `tool_start` 时就登记在飞条目，契约投递帧走的是
   `tool_result`，`_resolve_completed_tool_call` 会清条目（既有用例
   `test_resolving_a_tool_call_drops_its_detail` 已覆盖），所以前端不建实时行不会
   在服务端留下 running。
3. 后台作业分界：`tool_background` 帧同样走 `_resolve_completed_tool_call` 清条目，
   作业终态由 `apply_frontdoor_turn_tool_terminal` 盖回账本。
4. 打断/超时/重启：打断由 `turn_cancelled`、超时（看门狗取消）与异常同为一次收尾，
   重启后的陈旧快照由出站闸门掐掉。
"""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from typing import Any

from g3ku.runtime.api import websocket_ceo
from g3ku.runtime.session_agent import RuntimeAgentSession


def _tool(call_id: str, status: str) -> dict[str, Any]:
    return {
        "tool_call_id": call_id,
        "tool_name": "exec",
        "status": status,
        "arguments_text": "{}",
        "started_at": "2026-12-08T10:00:00",
    }


def _agent() -> SimpleNamespace:
    agent = SimpleNamespace(
        _state=SimpleNamespace(session_key="web:test", pending_tool_calls=[], is_running=True, status="running"),
        _pending_tool_call_names={"call-a": "exec", "call-b": "web_fetch"},
        _pending_tool_name_calls={"exec": ["call-a"], "web_fetch": ["call-b"]},
        _pending_tool_call_details={"call-a": _tool("call-a", "running"), "call-b": _tool("call-b", "running")},
        _frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": "t1",
                "text": "",
                "status": "completed",
                "tools": [_tool("call-a", "success"), _tool("call-b", "running")],
            }
        ],
        _current_turn_id=lambda: "t1",
        _now=lambda: "2026-12-08T10:00:30",
        _normalize_tool_name=lambda name: str(name or "").strip() or "tool",
        _event_tool_call_id=lambda data: str((data or {}).get("tool_call_id") or "").strip(),
    )
    agent._settle_unfinished_inflight_tool_calls = MethodType(
        RuntimeAgentSession._settle_unfinished_inflight_tool_calls, agent
    )
    agent._resolve_completed_tool_call = MethodType(RuntimeAgentSession._resolve_completed_tool_call, agent)
    agent._discard_pending_tool_call = MethodType(RuntimeAgentSession._discard_pending_tool_call, agent)
    agent._peek_pending_tool_call_id = MethodType(RuntimeAgentSession._peek_pending_tool_call_id, agent)
    return agent


def test_a_resolved_sibling_is_left_alone_when_the_batch_is_settled() -> None:
    agent = _agent()

    agent._resolve_completed_tool_call("exec", {"tool_call_id": "call-a"})
    settled = agent._settle_unfinished_inflight_tool_calls(reason="turn_failed")

    assert [item["tool_call_id"] for item in settled] == ["call-b"], "已经收回结果的那条不该被改"
    assert settled[0]["finish_reason"] == "turn_failed"
    ledger = {tool["tool_call_id"]: tool for tool in agent._frontdoor_turns[0]["tools"]}
    assert ledger["call-a"]["status"] == "success", "账本里已经是终态的那一行不归兜底管"
    assert ledger["call-b"]["status"] == "interrupted"


def test_cancelled_turn_records_its_own_reason() -> None:
    agent = _agent()

    settled = agent._settle_unfinished_inflight_tool_calls(reason="turn_cancelled")

    assert {item["finish_reason"] for item in settled} == {"turn_cancelled"}
    assert agent._pending_tool_call_details == {}, "超时/打断也要释放，不能只换状态"


def test_the_zombie_scenario_stays_clean_across_three_refreshes() -> None:
    """端到端场景的内存版：注入"发了 start 没发 finish"，收尾后连刷三次都不许复发。"""
    agent = _agent()
    leftover = agent._pending_tool_call_details["call-b"]

    # 注入：这一跳只发了 tool_start，终态帧永远没来（实盘 web_fetch / skill-installer）。
    assert leftover["status"] == "running"

    settled = agent._settle_unfinished_inflight_tool_calls()
    assert [item["tool_call_id"] for item in settled] == ["call-a", "call-b"], "注入的两条残留都要落终态"
    assert {item["status"] for item in settled} == {"interrupted"}

    live_session = SimpleNamespace(
        _state=SimpleNamespace(is_running=False, status="completed"),
        _active_turn_id="t1",
        _frontdoor_turns=agent._frontdoor_turns,
        inflight_turn_snapshot=lambda: {
            "status": "running",
            "turn_id": "t1",
            "assistant_text": "",
            "inflight_tools": [],
        },
        preserved_inflight_turn_snapshot=lambda: None,
    )
    for refresh in range(3):
        payload = websocket_ceo._build_live_turn_payload(live_session, "web:test", None)
        statuses = [
            str(tool.get("status") or "")
            for turn in list((payload.get("inflight_turn") or {}).get("turns") or [])
            for tool in list(turn.get("tools") or [])
        ]
        assert "running" not in statuses, f"第 {refresh + 1} 次刷新又冒出 running 工具行"

    snapshot = {
        "status": "running",
        "turn_id": "t1",
        "finished_at": "2026-12-08T10:00:30",
        "inflight_tools": [_tool("call-a", "running")],
    }
    session = SimpleNamespace(
        _state=SimpleNamespace(is_running=True, status="running"),
        _active_turn_id="t1",
        _frontdoor_turns=[],
        inflight_turn_snapshot=lambda: dict(snapshot),
        preserved_inflight_turn_snapshot=lambda: None,
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:test", None)

    assert payload["inflight_turn"] is None, "带结束时间的在飞快照是残留，不能被下发"

    unknown_state_session = SimpleNamespace(
        _frontdoor_turns=[],
        inflight_turn_snapshot=lambda: {**dict(snapshot), "finished_at": ""},
        preserved_inflight_turn_snapshot=lambda: None,
    )
    # 拿不到会话状态时按在飞处理：宁可多画一行，也不误删真活的行。
    assert websocket_ceo._build_live_turn_payload(unknown_state_session, "web:test", None)[
        "inflight_turn"
    ] is not None
