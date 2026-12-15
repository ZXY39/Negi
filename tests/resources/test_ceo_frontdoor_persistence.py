from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.agent.tools.base import Tool
from g3ku.config.schema import MemoryAssemblyConfig
from g3ku.runtime import web_ceo_sessions
from g3ku.runtime.api import websocket_ceo
from g3ku.runtime.context.types import ContextAssemblyResult
from g3ku.runtime.frontdoor import _ceo_runtime_ops as ceo_runtime_ops
from g3ku.runtime.frontdoor import prompt_cache_contract
from g3ku.runtime.frontdoor.ceo_runner import CeoFrontDoorRunner
from g3ku.runtime.frontdoor.state_models import (
    CeoFrontdoorInterrupted,
    CeoRuntimeContext,
)
from g3ku.runtime.frontdoor.tool_contract import (
    clear_pinned_contract_stores,
    frontdoor_tool_contract_payload_from_message,
    is_frontdoor_tool_contract_message,
)
from g3ku.runtime.skill_roster_notice import clear_skill_roster_notice_stores
from g3ku.session.manager import SessionManager
from main.runtime.turn_overlay import is_turn_only_system_note_message


@pytest.fixture(autouse=True)
def _isolate_runtime_contract_stores():
    clear_pinned_contract_stores()
    clear_skill_roster_notice_stores()
    yield
    clear_pinned_contract_stores()
    clear_skill_roster_notice_stores()


def _frontdoor_tool_contract_payload(message: dict[str, object]) -> dict[str, object] | None:
    payload = frontdoor_tool_contract_payload_from_message(dict(message or {}))
    if not isinstance(payload, dict):
        return None
    return dict(payload)


def _without_pinned_head(messages):
    """比较持久化正文时剥掉**注入车道**：system 首条上的头部快照块，以及请求尾部的
    `[RUNTIME_NOTICE]` 行（P0 之后两者都会存在）。

    这两样都是装配点当轮注入的，不是会话正文的一部分；它们各有自己的合同用例
    （`test_runtime_contract_notice.py` / `test_skill_roster_notice_lane.py`），这里把它们
    剥掉才能让"正文 append-only / 工具面稳定"这两条判据不被一次通知投递牵着红。
    """
    from g3ku.runtime import skill_roster_notice as _notice_lane
    from g3ku.runtime.frontdoor.tool_contract import split_pinned_contract_from_system_text

    markers = (
        _notice_lane.RUNTIME_NOTICE_MARKER,
        _notice_lane.SKILL_ROSTER_NOTICE_MARKER,
    )
    normalized = []
    for item in list(messages or []):
        if not isinstance(item, dict):
            normalized.append(item)
            continue
        content = item.get("content")
        if str(item.get("role") or "").strip() == "system":
            base, _pinned = split_pinned_contract_from_system_text(content)
            normalized.append({**item, "content": base})
        elif isinstance(content, str) and content.startswith(markers):
            continue
        else:
            normalized.append(item)
    return normalized


def test_ceo_snapshot_carries_follow_up_interrupt_flag() -> None:
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "assistant",
                "content": "",
                "turn_id": "turn-cut",
                "metadata": {"silent_reply": True, "follow_up_interrupt": True},
            }
        ],
        frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": "turn-cut",
                "text": "",
                "tools": [{"tool_call_id": "call-1", "tool_name": "filesystem", "status": "success"}],
            }
        ],
    )

    assert snapshot[0]["follow_up_interrupt"] is True
    assert snapshot[0]["silent_reply"] is True
    assert snapshot[0]["turns"][0]["tools"][0]["tool_name"] == "filesystem"


def test_ceo_snapshot_orders_interrupted_turn_before_the_follow_up() -> None:
    """补充消息在排队时就落盘，被打断的那一轮收尾行落在它后面。

    界面按转录行序重放，所以快照必须把这条收尾行挪回它所属回合的末尾，否则中途
    消息会挤到上一轮上面。
    """
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {"role": "user", "content": "去检查一下", "metadata": {"_transcript_turn_id": "t1"}},
            {"role": "user", "content": "中途补充", "metadata": {"_transcript_turn_id": "t2"}},
            {
                "role": "assistant",
                "content": "",
                "turn_id": "t1",
                "metadata": {"silent_reply": True, "follow_up_interrupt": True},
            },
            {"role": "assistant", "content": "已暂停", "turn_id": "t2", "status": "paused"},
        ],
        session_id="web:ceo-a",
        frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": "t1",
                "text": "",
                "tools": [{"tool_call_id": "c1", "tool_name": "time", "status": "success"}],
            }
        ],
    )

    assert [(item["role"], item.get("turn_id")) for item in snapshot] == [
        ("user", "t1"),
        ("assistant", "t1"),
        ("user", "t2"),
        ("assistant", "t2"),
    ]


def test_ceo_snapshot_keeps_anchorless_interrupted_row_in_place() -> None:
    """内部提问行被快照过滤后，收尾行不能被追加到 feed 尾部。"""
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "user",
                "content": "[CRON INTERNAL EVENT]",
                "metadata": {"cron_internal": True, "_transcript_turn_id": "t-cron"},
            },
            {"role": "user", "content": "中途补充", "metadata": {"_transcript_turn_id": "t-user"}},
            {
                "role": "assistant",
                "content": "已回执工作群",
                "turn_id": "t-cron",
                "metadata": {"silent_reply": True, "follow_up_interrupt": True},
            },
            {"role": "assistant", "content": "后续回复", "turn_id": "t-user"},
        ],
        session_id="web:ceo-a",
    )

    assert [(item["role"], item.get("turn_id")) for item in snapshot] == [
        ("user", "t-user"),
        ("assistant", "t-cron"),
        ("assistant", "t-user"),
    ]


def test_ceo_snapshot_repairs_displaced_anchorless_assistant_row() -> None:
    """无锚行被后续回合收尾竖插挤到回复之后时，投影把它挪回打断它的用户行之前。"""
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "user",
                "content": "后续问题",
                "timestamp": "2026-12-15T08:56:04.010722",
                "metadata": {"_transcript_turn_id": "t-user"},
            },
            {
                "role": "assistant",
                "content": "最终答复",
                "turn_id": "t-user",
                "timestamp": "2026-12-15T08:58:11.809780",
            },
            {
                "role": "assistant",
                "content": "",
                "turn_id": "t-wake",
                "timestamp": "2026-12-15T08:56:27.670026",
                "thinking": {"seconds": 5.7, "chars": 1167, "est_tokens": 627, "tokens": 662},
                "metadata": {"silent_reply": True, "follow_up_interrupt": True},
            },
        ],
        session_id="web:ceo-a",
    )

    assert [(item["role"], item.get("turn_id")) for item in snapshot] == [
        ("assistant", "t-wake"),
        ("user", "t-user"),
        ("assistant", "t-user"),
    ]


def test_ceo_snapshot_leaves_later_anchorless_row_after_previous_reply() -> None:
    """完成时间晚于上一轮回复的无锚行保持原位，不被挪到对话前面。"""
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "user",
                "content": "后续问题",
                "timestamp": "2026-12-15T08:56:04.010722",
                "metadata": {"_transcript_turn_id": "t-user"},
            },
            {
                "role": "assistant",
                "content": "最终答复",
                "turn_id": "t-user",
                "timestamp": "2026-12-15T08:58:11.809780",
            },
            {
                "role": "assistant",
                "content": "后续唤醒汇报",
                "turn_id": "t-wake",
                "timestamp": "2026-12-15T09:05:00.000000",
                "metadata": {"silent_reply": True},
            },
        ],
        session_id="web:ceo-a",
    )

    assert [(item["role"], item.get("turn_id")) for item in snapshot] == [
        ("user", "t-user"),
        ("assistant", "t-user"),
        ("assistant", "t-wake"),
    ]


def test_ceo_snapshot_attaches_turn_ledger_and_compression_payloads() -> None:
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "assistant",
                "content": "turn running",
                "turn_id": "turn-1",
                "compression": {"status": "running", "text": "上下文压缩中", "source": "user"},
            }
        ],
        frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": "turn-1",
                "text": "inspect repository",
                "tools": [{"tool_call_id": "call-1", "tool_name": "filesystem", "status": "running"}],
            }
        ],
    )

    assert snapshot[0]["turns"][0]["text"] == "inspect repository"
    assert snapshot[0]["turns"][0]["tools"][0]["tool_name"] == "filesystem"
    assert "canonical_context" not in snapshot[0]
    assert "canonical_context_delta" not in snapshot[0]
    assert snapshot[0]["compression"]["status"] == "running"
    assert "execution_trace_summary" not in snapshot[0]
    assert "tool_events" not in snapshot[0]



def test_ceo_snapshot_projects_silent_turn_as_rail_only_assistant_row() -> None:
    ledger = [
        {
            "seq": 1,
            "turn_id": "turn-1",
            "text": "",
            "tools": [{"tool_call_id": "call-1", "tool_name": "filesystem", "status": "success"}],
        }
    ]

    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {"role": "user", "content": "静默测试", "turn_id": "turn-1"},
            {
                "role": "assistant",
                "content": "",
                "turn_id": "turn-1",
                "metadata": {"silent_reply": True, "prompt_visible": False},
            },
            # 改动前落盘的占位文案同样按静默归一化，不再显示到会话框。
            {
                "role": "assistant",
                "content": "信息已静默",
                "turn_id": "turn-2",
                "metadata": {"silent_reply": True},
            },
            # 空正文且没有任何 turns 的静默行没有可展示内容，整行跳过。
            {
                "role": "assistant",
                "content": "",
                "turn_id": "turn-3",
                "metadata": {"silent_reply": True},
            },
        ],
        frontdoor_turns=ledger,
    )

    assert [item["role"] for item in snapshot] == ["user", "assistant", "assistant"]
    assert [item["content"] for item in snapshot[1:]] == ["", ""]
    assert [item["silent_reply"] for item in snapshot[1:]] == [True, True]
    assert snapshot[1]["turns"][0]["tools"][0]["tool_call_id"] == "call-1"
    assert "turns" not in snapshot[2]
    assert all("canonical_context" not in item for item in snapshot[1:])
    assert all("canonical_context_delta" not in item for item in snapshot[1:])



def test_ceo_snapshot_keeps_turns_message_local() -> None:
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {"role": "assistant", "content": "first reply", "turn_id": "turn-1"},
            {"role": "assistant", "content": "second reply", "turn_id": "turn-2"},
        ],
        frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": "turn-1",
                "text": "collect sources",
                "tools": [{"tool_call_id": "filesystem:1", "tool_name": "filesystem", "status": "success"}],
            },
            {
                "seq": 2,
                "turn_id": "turn-2",
                "text": "rank candidates",
                "tools": [{"tool_call_id": "web_search:2", "tool_name": "web_search", "status": "success"}],
            },
        ],
    )

    assert [turn["turn_id"] for turn in snapshot[0]["turns"]] == ["turn-1"]
    assert [turn["turn_id"] for turn in snapshot[1]["turns"]] == ["turn-2"]
    assert snapshot[1]["turns"][0]["tools"][0]["tool_name"] == "web_search"



def test_ceo_snapshot_prefers_transcript_usage_over_artifact_aggregation(monkeypatch) -> None:
    """transcript 级 usage(收尾时持久化)优先于可被修剪的请求工件聚合。"""
    monkeypatch.setattr(
        websocket_ceo,
        "read_session_turn_token_usage",
        lambda session_id: {
            "t1": {"input_tokens": 1, "output_tokens": 1, "cache_hit_tokens": 1, "call_count": 1},
        },
    )

    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "assistant",
                "content": "reply",
                "turn_id": "t1",
                "usage": {
                    "input_tokens": 1200,
                    "output_tokens": 340,
                    "cache_hit_tokens": 800,
                    "call_count": 2,
                },
            }
        ],
        session_id="web:test",
    )

    assert snapshot[0]["usage"] == {
        "input_tokens": 1200,
        "output_tokens": 340,
        "cache_hit_tokens": 800,
        "call_count": 2,
    }


def test_ceo_snapshot_falls_back_to_artifact_usage_for_legacy_transcripts(monkeypatch) -> None:
    """旧 transcript 无消息级 usage 时回退工件聚合,保持历史行为。"""
    monkeypatch.setattr(
        websocket_ceo,
        "read_session_turn_token_usage",
        lambda session_id: {
            "t1": {"input_tokens": 90, "output_tokens": 10, "cache_hit_tokens": 5, "call_count": 3},
        },
    )

    snapshot = websocket_ceo._build_ceo_snapshot(
        [{"role": "assistant", "content": "reply", "turn_id": "t1"}],
        session_id="web:test",
    )

    assert snapshot[0]["usage"]["input_tokens"] == 90
    assert snapshot[0]["usage"]["call_count"] == 3


def test_ceo_snapshot_ignores_empty_or_invalid_transcript_usage(monkeypatch) -> None:
    monkeypatch.setattr(websocket_ceo, "read_session_turn_token_usage", lambda session_id: {})

    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "assistant",
                "content": "zero usage",
                "turn_id": "t1",
                "usage": {"input_tokens": 0, "output_tokens": 0, "cache_hit_tokens": 0, "call_count": 0},
            },
            {
                "role": "assistant",
                "content": "invalid usage",
                "turn_id": "t2",
                "usage": {"input_tokens": "not-a-number"},
            },
        ],
        session_id="web:test",
    )

    assert "usage" not in snapshot[0]
    assert "usage" not in snapshot[1]


def test_ceo_live_turn_payload_attaches_only_the_current_turn() -> None:
    persisted_session = SimpleNamespace(
        messages=[
            {"role": "assistant", "content": "older reply", "turn_id": "turn-old"},
        ]
    )
    session = SimpleNamespace(
        _frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": "turn-old",
                "text": "collect sources",
                "tools": [{"tool_call_id": "filesystem:1", "tool_name": "filesystem", "status": "success"}],
            },
            {
                "seq": 2,
                "turn_id": "turn-current",
                "text": "rank candidates",
                "tools": [{"tool_call_id": "web_search:2", "tool_name": "web_search", "status": "success"}],
            },
        ],
        inflight_turn_snapshot=lambda: {
            "turn_id": "turn-current",
            "source": "user",
            "status": "running",
            "assistant_text": "working",
        },
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", persisted_session)

    live_turn = payload["inflight_turn"]
    assert "canonical_context" not in live_turn
    assert [turn["turn_id"] for turn in live_turn["turns"]] == ["turn-current"]
    assert live_turn["turns"][0]["tools"][0]["tool_name"] == "web_search"



def test_ceo_snapshot_ignores_legacy_tool_events_without_canonical_context() -> None:
    snapshot = websocket_ceo._build_ceo_snapshot(
        [
            {
                "role": "assistant",
                "content": "",
                "tool_events": [
                    {
                        "status": "running",
                        "tool_name": "skill-installer",
                        "text": "starting install",
                        "tool_call_id": "skill-installer:1",
                        "source": "user",
                    }
                ],
            }
        ]
    )

    assert snapshot == []


def test_ceo_frontdoor_refresh_dynamic_contract_state_keeps_repair_required_lists() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    runner._selected_tool_schemas = lambda tool_names: [
        {"name": name, "description": "", "parameters": {"type": "object"}}
        for name in list(tool_names or [])
    ]

    refreshed = runner._refresh_frontdoor_dynamic_contract_state(
        state={
            "session_key": "web:shared",
            "messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "repair this"},
            ],
            "stable_messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "repair this"},
            ],
            "dynamic_appendix_messages": [],
            "tool_names": ["exec"],
            "provider_tool_names": ["filesystem_stat", "exec"],
            "candidate_tool_names": [],
            "candidate_tool_items": [],
            "visible_skill_ids": [],
            "candidate_skill_ids": [],
            "rbac_visible_tool_names": ["filesystem_stat", "exec", "agent_browser"],
            "rbac_visible_skill_ids": ["writing-skills"],
            "repair_required_tool_items": [
                {
                    "tool_id": "agent_browser",
                    "description": "Browser automation",
                    "reason": "missing required paths",
                }
            ],
            "repair_required_skill_items": [
                {
                    "skill_id": "writing-skills",
                    "description": "Skill maintenance workflow",
                    "reason": "missing required bins",
                }
            ],
            "model_refs": ["openai:gpt-4.1"],
            "cache_family_revision": "frontdoor:v1",
            "turn_overlay_text": "",
        }
    )

    contract_messages = [dict(message) for message in list(refreshed["dynamic_appendix_messages"] or [])]
    # 尾块退役：repair 列表留在 state（机器状态），不再渲染成合同消息。
    assert contract_messages == []
    assert refreshed["repair_required_tool_items"] == [
        {
            "tool_id": "agent_browser",
            "description": "Browser automation",
            "reason": "missing required paths",
        }
    ]
    assert refreshed["repair_required_skill_items"] == [
        {
            "skill_id": "writing-skills",
            "description": "Skill maintenance workflow",
            "reason": "missing required bins",
        }
    ]


def test_execution_snapshot_history_uses_turns_without_legacy_tool_events() -> None:
    runtime_session = SimpleNamespace(
        inflight_turn_snapshot=lambda: {
            "turn_id": "turn-1",
            "source": "user",
            "status": "running",
            "assistant_text": "installing weather skill",
            "user_message": {"content": "install weather skill"},
            "frontdoor_turns": [
                {
                    "seq": 1,
                    "turn_id": "turn-1",
                    "text": "install weather skill",
                    "tools": [
                        {
                            "tool_call_id": "skill-installer:1",
                            "tool_name": "skill-installer",
                            "status": "success",
                            "arguments_text": '{"skill_id": "weather"}',
                            "output_text": "installed weather",
                        }
                    ],
                }
            ],
        },
        paused_execution_context_snapshot=lambda: None,
        state=SimpleNamespace(session_key="web:shared"),
    )

    history, source = web_ceo_sessions.extract_execution_live_raw_tail(
        runtime_session,
        None,
        require_active_stage=False,
    )

    assert source == "live_runtime"
    assert history[0] == {"role": "user", "content": "install weather skill"}
    assert history[1]["turns"][0]["tools"][0]["tool_name"] == "skill-installer"
    assert "tool_events" not in history[1]



def test_inflight_snapshot_attaches_the_current_turn_not_durable_history() -> None:
    session = SimpleNamespace(
        _frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": "turn-old",
                "text": "old durable turn",
                "tools": [{"tool_call_id": "call-old", "tool_name": "filesystem"}],
            },
            {
                "seq": 2,
                "turn_id": "turn-current",
                "text": "current visible turn",
                "tools": [{"tool_call_id": "call-current", "tool_name": "filesystem"}],
            },
        ],
        inflight_turn_snapshot=lambda: {
            "turn_id": "turn-current",
            "source": "user",
            "status": "running",
            "assistant_text": "working",
        },
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", None)

    live_turn = payload["inflight_turn"]
    assert "canonical_context" not in live_turn
    assert [turn["turn_id"] for turn in live_turn["turns"]] == ["turn-current"]
    assert live_turn["turns"][0]["tools"][0]["tool_call_id"] == "call-current"




class _ExecTool(Tool):
    @property
    def name(self) -> str:
        return "exec"

    @property
    def description(self) -> str:
        return "run command"

    @property
    def parameters(self) -> dict[str, object]:
        return {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        }

    async def execute(self, **kwargs):
        return kwargs


@pytest.mark.asyncio
async def test_ceo_frontdoor_runner_passes_thread_id_and_runtime_context(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def _fake_run_step_loop(*, state, runtime, entry, resume_decision=None):
        captured["state"] = state
        captured["runtime"] = runtime
        captured["entry"] = entry
        return {"final_output": "ok", "route_kind": "tool_result", "verified_task_ids": []}

    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    monkeypatch.setattr(runner._impl, "_run_step_loop", _fake_run_step_loop)

    async def _on_progress(content: str, **kwargs) -> None:
        _ = content, kwargs

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
    )
    user_input = SimpleNamespace(content="persist this turn", metadata={"cron_job_id": "cron-1"})

    output = await runner.run_turn(
        user_input=user_input,
        session=session,
        on_progress=_on_progress,
    )

    assert output == "ok"
    assert getattr(session, "_last_route_kind") == "tool_result"
    assert captured["entry"] == "prepare_turn"

    runtime_context = getattr(captured["runtime"], "context")
    assert runtime_context is not None
    assert getattr(runtime_context, "session_key") == "web:shared"

    graph_input = dict(captured["state"] or {})
    assert graph_input["user_input"] == {
        "content": "persist this turn",
        "metadata": {"cron_job_id": "cron-1"},
    }
    json.dumps(graph_input)
    assert "session" not in graph_input
    assert "on_progress" not in graph_input


@pytest.mark.asyncio
async def test_ceo_frontdoor_run_turn_raises_structured_interrupt(monkeypatch) -> None:
    async def _raise_interrupt(*, state, runtime, entry, resume_decision=None):
        _ = state, runtime, entry
        raise CeoFrontdoorInterrupted(
            interrupts=[
                SimpleNamespace(interrupt_id="interrupt-1", value={"kind": "frontdoor_tool_approval"})
            ],
            values={"route_kind": "direct_reply"},
            resume_state={},
        )

    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    monkeypatch.setattr(runner._impl, "_run_step_loop", _raise_interrupt)
    session = SimpleNamespace(state=SimpleNamespace(session_key="web:shared"))

    with pytest.raises(CeoFrontdoorInterrupted) as exc_info:
        await runner.run_turn(
            user_input=SimpleNamespace(content="create a task", metadata={}),
            session=session,
            on_progress=None,
        )

    assert exc_info.value.interrupts[0].interrupt_id == "interrupt-1"
    assert exc_info.value.interrupts[0].value["kind"] == "frontdoor_tool_approval"


def test_ceo_frontdoor_run_turn_serializes_interrupt_payloads() -> None:
    class _OpaqueArg:
        def __str__(self) -> str:
            return "opaque-arg"

    payloads = [{"name": "create_async_task", "arguments": {"task": _OpaqueArg()}}]

    with pytest.raises(CeoFrontdoorInterrupted) as exc_info:
        ceo_runtime_ops.raise_frontdoor_approval_interrupt(
            state={
                "approval_request": {"kind": "frontdoor_tool_approval", "tool_calls": payloads},
                "tool_call_payloads": payloads,
            },
            payload={"kind": "frontdoor_tool_approval", "tool_calls": payloads},
        )

    assert exc_info.value.interrupts[0].value == {
        "kind": "frontdoor_tool_approval",
        "tool_calls": [{"name": "create_async_task", "arguments": {"task": "opaque-arg"}}],
    }
    assert exc_info.value.values == {
        "approval_request": {
            "kind": "frontdoor_tool_approval",
            "tool_calls": [{"name": "create_async_task", "arguments": {"task": "opaque-arg"}}],
        },
        "tool_call_payloads": [{"name": "create_async_task", "arguments": {"task": "opaque-arg"}}],
    }
    json.dumps(
        {
            "interrupts": [
                {
                    "id": exc_info.value.interrupts[0].interrupt_id,
                    "value": exc_info.value.interrupts[0].value,
                }
            ],
            "values": exc_info.value.values,
        }
    )


@pytest.mark.asyncio
async def test_ceo_frontdoor_resume_turn_uses_command_resume_on_same_thread(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def _fake_run_step_loop(*, state, runtime, entry, resume_decision=None):
        captured["state"] = state
        captured["entry"] = entry
        captured["resume_decision"] = resume_decision
        return {"final_output": "approved reply", "route_kind": "direct_reply", "verified_task_ids": []}

    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    monkeypatch.setattr(runner._impl, "_run_step_loop", _fake_run_step_loop)
    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        paused_execution_context_snapshot=lambda: {
            "graph_state": {"version": 2, "state": {"approval_request": {"kind": "frontdoor_tool_approval"}}}
        },
    )

    output = await runner.resume_turn(
        session=session,
        resume_value={"approved": True},
        on_progress=None,
    )

    assert output == "approved reply"
    assert captured["entry"] == "review_tool_calls"
    assert captured["resume_decision"] == {"approved": True}


def test_ceo_frontdoor_review_tool_calls_ignores_resume_payload_tool_call_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    original_payloads = [{"name": "create_async_task", "arguments": {"task": "original"}}]
    override_payloads = [{"name": "exec", "arguments": {"command": "mutated"}}]

    monkeypatch.setattr(
        ceo_runtime_ops,
        "raise_frontdoor_approval_interrupt",
        lambda *, state, payload: {"approved": True, "tool_calls": override_payloads},
    )

    result = runner._graph_review_tool_calls(
        {
            "approval_request": {"kind": "frontdoor_tool_approval", "tool_calls": original_payloads},
            "tool_call_payloads": original_payloads,
        }
    )

    assert result["approval_status"] == "approved"
    assert result["tool_call_payloads"] == original_payloads


def test_ceo_frontdoor_approval_request_disabled_by_default() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())

    result = runner._approval_request_for_tool_calls(
        [{"name": "create_async_task", "arguments": {"task": "demo"}}]
    )

    assert result is None


def test_ceo_frontdoor_approval_request_respects_enabled_flag() -> None:
    loop = SimpleNamespace(
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace(
                frontdoor_interrupt_approval_enabled=True,
                frontdoor_interrupt_tool_names=["create_async_task", "exec"],
            )
        )
    )
    runner = CeoFrontDoorRunner(loop=loop)

    result = runner._approval_request_for_tool_calls(
        [
            {"id": "call-low-1", "name": "content_open", "arguments": {"path": "/tmp/a"}},
            {"id": "call-risk-1", "name": "create_async_task", "arguments": {"task": "demo"}},
            {"id": "call-risk-2", "name": "exec", "arguments": {"command": "echo hi"}},
        ]
    )

    assert result == {
        "kind": "frontdoor_tool_approval_batch",
        "batch_id": result["batch_id"],
        "mode": "regulatory_review",
        "submission_mode": "batch_submit_only",
        # 会话键决定这一批有没有人可批；web 会话有审批界面。
        "channel_session": False,
        # 空会话键 = 无会话上下文，按不受限处理（见 sandbox.policy.session_policy）。
        "auto_reject": False,
        "policy_tier": "host_full",
        "tool_calls": [
            {"id": "call-low-1", "name": "content_open", "arguments": {"path": "/tmp/a"}},
            {"id": "call-risk-1", "name": "create_async_task", "arguments": {"task": "demo"}},
            {"id": "call-risk-2", "name": "exec", "arguments": {"command": "echo hi"}},
        ],
        "review_items": [
            {
                "tool_call_id": "call-risk-1",
                "name": "create_async_task",
                "risk_level": "high",
                "reason": "approval",
                "arguments": {"task": "demo"},
            },
            {
                "tool_call_id": "call-risk-2",
                "name": "exec",
                "risk_level": "high",
                "reason": "approval",
                "arguments": {"command": "echo hi"},
            },
        ],
        "pass_through_tool_call_ids": ["call-low-1"],
    }


def test_ceo_frontdoor_approval_request_uses_dynamic_governance_risk_map() -> None:
    captured: dict[str, object] = {}

    class _Service:
        def frontdoor_reviewable_tool_risk_map(self, *, actor_role: str, session_id: str) -> dict[str, str]:
            captured["actor_role"] = actor_role
            captured["session_id"] = session_id
            return {
                "exec": "high",
                "memory_update": "medium",
            }

    runner = CeoFrontDoorRunner(loop=SimpleNamespace(main_task_service=_Service()))

    result = runner._approval_request_for_tool_calls(
        [
            {"id": "call-low-1", "name": "content_open", "arguments": {"path": "/tmp/a"}},
            {"id": "call-risk-1", "name": "exec", "arguments": {"command": "echo hi"}},
            {"id": "call-risk-2", "name": "memory_update", "arguments": {"content": "remember this"}},
        ],
        session_key="web:ceo-dynamic",
    )

    assert captured == {
        "actor_role": "ceo",
        "session_id": "web:ceo-dynamic",
    }
    assert result == {
        "kind": "frontdoor_tool_approval_batch",
        "batch_id": result["batch_id"],
        "mode": "regulatory_review",
        "submission_mode": "batch_submit_only",
        "channel_session": False,
        "auto_reject": False,
        "policy_tier": "host_full",
        "tool_calls": [
            {"id": "call-low-1", "name": "content_open", "arguments": {"path": "/tmp/a"}},
            {"id": "call-risk-1", "name": "exec", "arguments": {"command": "echo hi"}},
            {"id": "call-risk-2", "name": "memory_update", "arguments": {"content": "remember this"}},
        ],
        "review_items": [
            {
                "tool_call_id": "call-risk-1",
                "name": "exec",
                "risk_level": "high",
                "reason": "approval",
                "arguments": {"command": "echo hi"},
            },
            {
                "tool_call_id": "call-risk-2",
                "name": "memory_update",
                "risk_level": "medium",
                "reason": "approval",
                "arguments": {"content": "remember this"},
            },
        ],
        "pass_through_tool_call_ids": ["call-low-1"],
    }




@pytest.mark.asyncio
async def test_ceo_frontdoor_prepare_turn_keeps_runtime_only_objects_out_of_checkpointed_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    async def _noop_ready() -> None:
        return None

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    loop = SimpleNamespace(
        _ensure_checkpointer_ready=_noop_ready,
        sessions=SessionManager(tmp_path),
        _checkpointer=None,
        _store=None,
        main_task_service=None,
        tools={},
        max_iterations=8,
        workspace=tmp_path,
        temp_dir=str(tmp_path / "tmp"),
    )
    runner = CeoFrontDoorRunner(loop=loop)

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["exec"],
            model_messages=[{"role": "system", "content": "SYSTEM PROMPT"}],
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=object(),
        inflight_turn_snapshot=lambda: {"snapshot": True},
    )
    user_input = SimpleNamespace(content="persist safely", metadata={"cron_job_id": "cron-1"})
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(
            loop=loop,
            session=session,
            session_key="web:shared",
            on_progress=lambda *args, **kwargs: None,
        )
    )

    state_update = await runner._graph_prepare_turn(
        {"user_input": user_input},
        runtime=runtime,
    )

    assert state_update["query_text"] == "persist safely"
    assert state_update["user_input"] == {
        "content": "persist safely",
        "metadata": {"cron_job_id": "cron-1"},
    }
    assert state_update["tool_names"] == ["exec"]
    assert state_update["prompt_cache_key"] == "cache-key"
    assert "runtime_context" not in state_update
    assert "visible_tools" not in state_update
    assert "tool_schemas" not in state_update
    checkpoint_state = {"user_input": user_input}
    checkpoint_state.update(state_update)
    json.dumps(checkpoint_state)


@pytest.mark.asyncio
async def test_ceo_frontdoor_prepare_turn_passes_checkpoint_messages_to_builder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    async def _noop_ready() -> None:
        return None

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    loop = SimpleNamespace(
        _ensure_checkpointer_ready=_noop_ready,
        sessions=SessionManager(tmp_path),
        _checkpointer=None,
        _store=None,
        main_task_service=None,
        tools={},
        max_iterations=8,
        workspace=tmp_path,
        temp_dir=str(tmp_path / "tmp"),
    )
    runner = CeoFrontDoorRunner(loop=loop)
    captured: dict[str, object] = {}

    runtime_session = loop.sessions.get_or_create("web:shared")
    runtime_session.add_message("user", "bootstrap transcript question")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec"]}

    async def _build_for_ceo(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            tool_names=["exec"],
            model_messages=[{"role": "system", "content": "SYSTEM PROMPT"}],
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
    )
    user_input = SimpleNamespace(content="new question", metadata={"_transcript_turn_id": "turn-2"})
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(
            loop=loop,
            session=session,
            session_key="web:shared",
            on_progress=None,
        )
    )
    checkpoint_messages = [
        {"role": "system", "content": "OLD SYSTEM"},
        {"role": "user", "content": "checkpoint question"},
        {"role": "assistant", "content": "checkpoint answer"},
    ]

    await runner._graph_prepare_turn(
        {"user_input": user_input, "messages": checkpoint_messages},
        runtime=runtime,
    )

    assert captured["persisted_session"] is runtime_session
    assert captured["checkpoint_messages"] == checkpoint_messages


@pytest.mark.asyncio
async def test_ceo_frontdoor_call_model_returns_json_safe_response_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **kwargs: [])
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "openai_codex:gpt-test",
            "provider_id": "openai_codex",
            "provider_model": "openai_codex:gpt-test",
            "resolved_model": "gpt-test",
            "context_window_tokens": 32000,
        },
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        _ = kwargs
        return {
            "content": "tool reply",
            "tool_calls": [{"id": "call-1", "name": "filesystem", "args": {"path": "."}}],
            "finish_reason": "tool_calls",
            "provider_request_meta": {
                                                               "provider": "responses",
                                                               "endpoint": "https://example.test/v1/responses",
                                                           },
            "provider_request_body": {
                                                               "model": "gpt-5.4-mini",
                                                               "input": [{"role": "user", "content": [{"type": "input_text", "text": "list files"}]}],
                                                               "tool_choice": "auto",
                                                           },
            "reasoning_content": "reasoning trace",
            "thinking_blocks": [{"type": "thinking", "text": "step one"}],
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    update = await runner._graph_call_model(
        {
            "messages": [{"role": "user", "content": "list files"}],
            "turn_overlay_text": None,
            "repair_overlay_text": None,
            "model_refs": ["openai_codex:gpt-test"],
            "parallel_enabled": False,
            "prompt_cache_key": "cache-key",
            "iteration": 0,
            "max_iterations": 4,
        },
        runtime=SimpleNamespace(context=CeoRuntimeContext(loop=None, session=None, session_key="web:shared", on_progress=None)),
    )

    assert update["iteration"] == 1
    assert update["repair_overlay_text"] is None
    assert "response_message" not in update
    assert "response_content" not in update
    replaced_messages = list(update["messages"] or [])
    assert replaced_messages == [{"role": "user", "content": "list files"}]
    assert update["response_payload"] == {
        "content": "tool reply",
        "tool_calls": [{"id": "call-1", "name": "filesystem", "arguments": {"path": "."}}],
        "finish_reason": "tool_calls",
        "error_text": "",
        "error_kind": "",
        "error_code": "",
        "error_status": None,
        "reasoning_content": "reasoning trace",
        "thinking_blocks": [{"type": "thinking", "text": "step one"}],
        "reasoning_items": None,
        "reasoning_context_allowed": False,
        "stream_incomplete": False,
        "provider_request_meta": {
            "provider": "responses",
            "endpoint": "https://example.test/v1/responses",
        },
        "provider_request_body": {
            "model": "gpt-5.4-mini",
            "tool_choice": "auto",
            "input_count": 1,
            "tools_count": 0,
            "contains_multimodal": False,
        },
    }
    json.dumps(update["response_payload"])


@pytest.mark.asyncio
async def test_ceo_frontdoor_call_model_rebuilds_request_messages_from_stable_and_dynamic_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        prompt_cache_contract,
        "build_session_prompt_cache_key",
        lambda **kwargs: "rebuilt-cache-key",
    )

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **kwargs: [])
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "openai_codex:gpt-test",
            "provider_id": "openai_codex",
            "provider_model": "openai_codex:gpt-test",
            "resolved_model": "gpt-test",
            "context_window_tokens": 32000,
        },
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        captured.update(kwargs)
        return {
            "content": "plain reply",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    update = await runner._graph_call_model(
        {
            "messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "stable_messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "dynamic_appendix_messages": [
                {"role": "assistant", "content": "## Retrieved Context\n- memory"},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "message_type": "frontdoor_runtime_tool_contract",
                            "callable_tool_names": ["filesystem_stat"],
                            "candidate_tool_names": [],
                                            "visible_skill_ids": [],
                            "candidate_skill_ids": [],
                            "rbac_visible_tool_names": ["filesystem_stat"],
                            "rbac_visible_skill_ids": [],
                            "stage_summary": {
                                "active_stage": None,
                            },
                            "contract_revision": "exp:test",
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            "turn_overlay_text": "## Retrieved Context\n- memory",
            "repair_overlay_text": "repair only",
            "tool_names": ["filesystem_stat"],
            "candidate_tool_names": [],
            "visible_skill_ids": [],
            "candidate_skill_ids": [],
            "rbac_visible_tool_names": ["filesystem_stat"],
            "rbac_visible_skill_ids": [],
            "model_refs": ["openai_codex:gpt-test"],
            "parallel_enabled": False,
            "prompt_cache_key": "cache-key",
            "iteration": 0,
            "max_iterations": 4,
            "session_key": "web:shared",
        },
        runtime=SimpleNamespace(context=CeoRuntimeContext(loop=None, session=None, session_key="web:shared", on_progress=None)),
    )

    request_messages = list(captured["messages"] or [])
    # 尾块退役：历史里的旧合同被剥离，新请求不再追加合同消息。
    assert not any(is_frontdoor_tool_contract_message(dict(message)) for message in request_messages)
    assert any(str(message.get("content") or "").startswith("## Retrieved Context") for message in request_messages)
    assert not any(
        is_turn_only_system_note_message(dict(message))
        and "## Retrieved Context" in str(message.get("content") or "")
        for message in request_messages
    )
    assert any(
        is_turn_only_system_note_message(dict(message))
        and str(message.get("content") or "") == "repair only"
        for message in request_messages
        if str(message.get("role") or "").strip().lower() == "user"
    )
    assert captured["prompt_cache_key"] == "rebuilt-cache-key"
    assert update["iteration"] == 1
    assert update["prompt_cache_key"] == "rebuilt-cache-key"
    assert str(update["prompt_cache_diagnostics"]["prompt_cache_key_hash"] or "").strip()
    assert str(update["prompt_cache_diagnostics"]["actual_request_hash"] or "").strip()
    assert update["prompt_cache_diagnostics"]["actual_request_message_count"] == len(request_messages)


@pytest.mark.asyncio
async def test_ceo_frontdoor_call_model_persists_actual_request_to_disk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())

    # 记录面就是发送面：预检不再另渲一份代理数组，工件里 `tool_schemas` 那份由渲染器（＝线上
    # 那一份）供出，所以替身给的是投影后的线上形状。
    monkeypatch.setattr(
        runner,
        "_frontdoor_tool_schemas_for_state",
        lambda **kwargs: [
            {
                "type": "function",
                "function": {"name": "filesystem_stat", "description": "", "parameters": {"type": "object"}},
            }
        ],
    )
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "ceo_primary",
            "provider_model": "openai:gpt-5.2",
            "context_window_tokens": 32000,
        },
        raising=False,
    )
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **_: 1200, raising=False)

    async def _call_model_with_tools(**kwargs):
        return {
            "content": "plain reply",
            "finish_reason": "stop",
            "usage": {
                                               "input_tokens": 123,
                                               "output_tokens": 9,
                                               "cache_hit_tokens": 45,
                                           },
            "provider_request_meta": {
                                                               "provider": "responses",
                                                               "endpoint": "https://example.test/v1/responses",
                                                           },
            "provider_request_body": {
                                                               "model": "gpt-5.4-mini",
                                                               "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
                                                               "prompt_cache_key": "cache-key",
                                                               "tool_choice": "auto",
                                                           },
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _active_turn_id="turn-frontdoor-1",
        _frontdoor_actual_request_history=[],
        _current_turn_id=lambda prompt=None: "turn-frontdoor-1",
    )

    update = await runner._graph_call_model(
        {
            "messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "stable_messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "dynamic_appendix_messages": [
                {"role": "assistant", "content": "## Retrieved Context\n- memory"},
                {"role": "user", "content": '{"message_type":"frontdoor_runtime_tool_contract"}'},
            ],
            "turn_overlay_text": "## Retrieved Context\n- memory",
            "tool_names": ["filesystem_stat"],
            "candidate_tool_names": [],
            "candidate_tool_items": [],
            "visible_skill_ids": [],
            "candidate_skill_ids": [],
            "rbac_visible_tool_names": ["filesystem_stat"],
            "rbac_visible_skill_ids": [],
            "model_refs": ["openai_codex:gpt-test"],
            "parallel_enabled": False,
            "prompt_cache_key": "cache-key",
            "iteration": 0,
            "max_iterations": 4,
            "session_key": "web:shared",
        },
        runtime=SimpleNamespace(context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)),
    )

    request_path = Path(str(update["frontdoor_actual_request_path"]))
    assert request_path.exists()
    payload = json.loads(request_path.read_text(encoding="utf-8"))
    assert payload["session_id"] == "web:shared"
    assert payload["turn_id"] == "turn-frontdoor-1"
    assert "messages" not in payload
    assert payload["prompt_cache_key"] == update["prompt_cache_key"]
    assert payload["actual_request_hash"] == update["prompt_cache_diagnostics"]["actual_request_hash"]
    assert payload["actual_request_message_count"] == update["prompt_cache_diagnostics"]["actual_request_message_count"]
    assert payload["frontdoor_token_preflight_diagnostics"] == update["frontdoor_token_preflight_diagnostics"]
    assert payload["frontdoor_history_shrink_reason"] == update["frontdoor_history_shrink_reason"]
    assert payload["request_messages"]
    assert payload["tool_schemas"]
    # 记录口径跟着工件落盘：读到 `wire` 才说明这份 `tool_schemas` 就是发送体那一份，
    # 与切换前那批 `proxy` 记录不可比这件事也因此可查。
    assert payload["tools_record_basis"] == "wire"
    assert payload["provider_request_meta"] == {
        "provider": "responses",
        "endpoint": "https://example.test/v1/responses",
    }
    assert payload["provider_request_body"] == {
        "model": "gpt-5.4-mini",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        "prompt_cache_key": "cache-key",
        "tool_choice": "auto",
    }
    assert payload["usage"] == {
        "input_tokens": 123,
        "output_tokens": 9,
        "cache_hit_tokens": 45,
    }
    assert update["frontdoor_actual_request_history"]


@pytest.mark.asyncio
async def test_frontdoor_actual_request_trace_round_trips_usage_ground_truth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())

    # 记录面就是发送面：预检不再另渲一份代理数组，工件里 `tool_schemas` 那份由渲染器（＝线上
    # 那一份）供出，所以替身给的是投影后的线上形状。
    monkeypatch.setattr(
        runner,
        "_frontdoor_tool_schemas_for_state",
        lambda **kwargs: [
            {
                "type": "function",
                "function": {"name": "filesystem_stat", "description": "", "parameters": {"type": "object"}},
            }
        ],
    )
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "ceo_primary",
            "provider_model": "openai:gpt-5.2",
            "context_window_tokens": 32000,
        },
        raising=False,
    )
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **_: 1200, raising=False)

    async def _call_model_with_tools(**kwargs):
        return {
            "content": "plain reply",
            "finish_reason": "stop",
            "usage": {
                                               "input_tokens": 123,
                                               "output_tokens": 9,
                                               "cache_read_tokens": 45,
                                           },
            "provider_request_meta": {
                                                               "provider": "responses",
                                                               "endpoint": "https://example.test/v1/responses",
                                                           },
            "provider_request_body": {
                                                               "model": "gpt-5.4-mini",
                                                               "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
                                                               "prompt_cache_key": "cache-key",
                                                               "tool_choice": "auto",
                                                           },
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _active_turn_id="turn-frontdoor-usage-1",
        _frontdoor_actual_request_history=[],
        _current_turn_id=lambda prompt=None: "turn-frontdoor-usage-1",
    )

    update = await runner._graph_call_model(
        {
            "messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "stable_messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "dynamic_appendix_messages": [
                {"role": "assistant", "content": "## Retrieved Context\n- memory"},
                {"role": "user", "content": '{"message_type":"frontdoor_runtime_tool_contract"}'},
            ],
            "turn_overlay_text": "## Retrieved Context\n- memory",
            "tool_names": ["filesystem_stat"],
            "candidate_tool_names": [],
            "candidate_tool_items": [],
            "visible_skill_ids": [],
            "candidate_skill_ids": [],
            "rbac_visible_tool_names": ["filesystem_stat"],
            "rbac_visible_skill_ids": [],
            "model_refs": ["openai_codex:gpt-test"],
            "parallel_enabled": False,
            "prompt_cache_key": "cache-key",
            "iteration": 0,
            "max_iterations": 4,
            "session_key": "web:shared",
        },
        runtime=SimpleNamespace(context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)),
    )

    request_path = Path(str(update["frontdoor_actual_request_path"]))
    payload = json.loads(request_path.read_text(encoding="utf-8"))
    expected_truth = {
        "effective_input_tokens": 168,
        "input_tokens": 123,
        "cache_hit_tokens": 45,
        # 真值记的是这一跳实际发出去的模型（provider_request_body.model），不是链首。
        "provider_model": "gpt-5.4-mini",
        "actual_request_hash": str(payload["actual_request_hash"] or "").strip(),
        "source": "provider_usage",
    }

    assert payload["observed_input_truth"] == expected_truth
    assert payload["frontdoor_token_preflight_diagnostics"]["observed_input_truth"] == expected_truth
    assert payload["frontdoor_token_preflight_diagnostics"]["effective_input_tokens"] == 168
    assert update["frontdoor_token_preflight_diagnostics"]["observed_input_truth"] == expected_truth
    assert update["frontdoor_token_preflight_diagnostics"]["effective_input_tokens"] == 168
    assert update["frontdoor_actual_request_history"][-1]["observed_input_truth"] == expected_truth
    assert payload["usage"] == {
        "input_tokens": 123,
        "output_tokens": 9,
        "cache_hit_tokens": 45,
    }


@pytest.mark.asyncio
async def test_ceo_frontdoor_call_model_falls_back_to_preflight_truth_when_usage_has_no_input_tokens(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    # 记录面就是发送面：预检不再另渲，替身直接给线上那一份投影后的形状。
    monkeypatch.setattr(
        runner,
        "_frontdoor_tool_schemas_for_state",
        lambda **kwargs: [
            {
                "type": "function",
                "function": {"name": "filesystem_stat", "description": "", "parameters": {"type": "object"}},
            }
        ],
    )
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "ceo_primary",
            "provider_model": "openai:gpt-5.2",
            "context_window_tokens": 32000,
        },
        raising=False,
    )
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **_: 1200, raising=False)

    async def _call_model_without_input_usage(**kwargs):
        return {
            "content": "plain reply",
            "finish_reason": "stop",
            "usage": {
                                               "output_tokens": 9,
                                           },
            "provider_request_meta": {
                                                               "provider": "responses",
                                                               "endpoint": "https://example.test/v1/responses",
                                                           },
            "provider_request_body": {
                                                               "model": "gpt-5.4-mini",
                                                               "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
                                                               "prompt_cache_key": "cache-key",
                                                               "tool_choice": "auto",
                                                           },
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_without_input_usage)

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _active_turn_id="turn-frontdoor-estimate-fallback-1",
        _frontdoor_actual_request_history=[],
        _current_turn_id=lambda prompt=None: "turn-frontdoor-estimate-fallback-1",
    )

    update = await runner._graph_call_model(
        {
            "messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "stable_messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "dynamic_appendix_messages": [],
            "turn_overlay_text": "",
            "tool_names": ["filesystem_stat"],
            "candidate_tool_names": [],
            "candidate_tool_items": [],
            "visible_skill_ids": [],
            "candidate_skill_ids": [],
            "rbac_visible_tool_names": ["filesystem_stat"],
            "rbac_visible_skill_ids": [],
            "model_refs": ["openai_codex:gpt-test"],
            "parallel_enabled": False,
            "prompt_cache_key": "cache-key",
            "iteration": 0,
            "max_iterations": 4,
            "session_key": "web:shared",
        },
        runtime=SimpleNamespace(
            context=CeoRuntimeContext(
                loop=None,
                session=session,
                session_key="web:shared",
                on_progress=None,
            )
        ),
    )

    request_path = Path(str(update["frontdoor_actual_request_path"]))
    payload = json.loads(request_path.read_text(encoding="utf-8"))
    expected_truth = {
        "effective_input_tokens": 1200,
        "input_tokens": 1200,
        "cache_hit_tokens": 0,
        # 真值记的是这一跳实际发出去的模型（provider_request_body.model），不是链首。
        "provider_model": "gpt-5.4-mini",
        "actual_request_hash": str(payload["actual_request_hash"] or "").strip(),
        "source": "preflight_estimate",
    }

    assert payload["observed_input_truth"] == expected_truth
    assert payload["frontdoor_token_preflight_diagnostics"]["observed_input_truth"] == expected_truth
    assert payload["frontdoor_token_preflight_diagnostics"]["effective_input_tokens"] == 1200
    assert update["frontdoor_token_preflight_diagnostics"]["observed_input_truth"] == expected_truth
    assert update["frontdoor_token_preflight_diagnostics"]["effective_input_tokens"] == 1200
    assert update["frontdoor_actual_request_history"][-1]["observed_input_truth"] == expected_truth
    assert payload["usage"] == {
        "output_tokens": 9,
    }


@pytest.mark.asyncio
async def test_ceo_frontdoor_call_model_keeps_request_messages_append_only_inside_turn_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    runner._ceo_session_temp_dir = lambda _session_key: ""

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **kwargs: [])
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "openai_codex:gpt-test",
            "provider_id": "openai_codex",
            "provider_model": "openai_codex:gpt-test",
            "resolved_model": "gpt-test",
            "context_window_tokens": 32000,
        },
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        _ = kwargs
        return {
            "content": "plain reply",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    contract_text = json.dumps(
        {
            "message_type": "frontdoor_runtime_tool_contract",
            "callable_tool_names": ["filesystem_stat"],
            "candidate_tools": [],
            "candidate_skill_ids": [],
            "contract_revision": "frontdoor:v1",
        },
        ensure_ascii=False,
    )

    update = await runner._graph_call_model(
        {
            "messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
                {"role": "user", "content": contract_text},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "filesystem_stat", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "name": "filesystem_stat",
                    "tool_call_id": "call-1",
                    "content": '{"status":"success"}',
                },
            ],
            "stable_messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "dynamic_appendix_messages": [{"role": "user", "content": contract_text}],
            "turn_overlay_text": "",
            "tool_names": ["filesystem_stat"],
            "candidate_tool_names": [],
            "candidate_tool_items": [],
            "visible_skill_ids": [],
            "candidate_skill_ids": [],
            "rbac_visible_tool_names": ["filesystem_stat"],
            "rbac_visible_skill_ids": [],
            "model_refs": ["openai_codex:gpt-test"],
            "parallel_enabled": False,
            "prompt_cache_key": "cache-key",
            "iteration": 1,
            "max_iterations": 4,
            "session_key": "web:shared",
        },
        runtime=SimpleNamespace(context=CeoRuntimeContext(loop=None, session=None, session_key="web:shared", on_progress=None)),
    )

    replaced_messages = list(update["messages"] or [])
    replaced_body_messages = [dict(item) for item in replaced_messages if isinstance(item, dict)]
    expected_body_messages = [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "name": "filesystem_stat",
            "tool_call_id": "call-1",
            "content": '{"status":"success"}',
        },
    ]
    # The tool contract is turn-only and must never be persisted into state messages:
    # the stale contract carried inside the live body is dropped before the state update.
    assert _without_pinned_head(replaced_body_messages) == expected_body_messages
    assert all(not is_frontdoor_tool_contract_message(dict(item)) for item in replaced_body_messages)
    assert all(
        str(item.get("content") or "") != contract_text
        for item in replaced_body_messages
    )


@pytest.mark.asyncio
async def test_ceo_frontdoor_call_model_keeps_provider_tool_schema_set_stable_when_stage_transition_is_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    runner._ceo_session_temp_dir = lambda _session_key: ""

    # 这份用例的合同是"阶段要切换时，交给 `tools[]` 渲染器的名字集合不塌"。单源化之后渲染器
    # 就是唯一的参数表来源（预检不再另渲一份），所以探针打在渲染器收到的名单上——打在哪一份
    # 数组上都必须是同一份，这正是本次改造要买的性质。
    renderer_name_sets: list[list[str]] = []

    def _schemas_for_state(*, state, runtime):
        names = [
            str(name or "").strip()
            for name in list(state.get("provider_tool_names") or state.get("tool_names") or [])
            if str(name or "").strip()
        ]
        renderer_name_sets.append(names)
        return [
            {"type": "function", "function": {"name": name, "description": "", "parameters": {"type": "object"}}}
            for name in names
        ]

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", _schemas_for_state)
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "openai_codex:gpt-test",
            "provider_id": "openai_codex",
            "provider_model": "openai_codex:gpt-test",
            "resolved_model": "gpt-test",
            "context_window_tokens": 32000,
        },
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        _ = kwargs
        return {
            "content": "plain reply",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    update = await runner._graph_call_model(
        {
            "messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "stable_messages": [
                {"role": "system", "content": "stable system"},
                {"role": "user", "content": "hello"},
            ],
            "dynamic_appendix_messages": [],
            "turn_overlay_text": "",
            "tool_names": ["exec", "load_tool_context", "filesystem_stat"],
            "candidate_tool_names": [],
            "candidate_tool_items": [],
            "visible_skill_ids": [],
            "candidate_skill_ids": [],
            "rbac_visible_tool_names": ["exec", "load_tool_context", "filesystem_stat"],
            "rbac_visible_skill_ids": [],
            "model_refs": ["openai_codex:gpt-test"],
            "parallel_enabled": False,
            "prompt_cache_key": "cache-key",
            "iteration": 0,
            "max_iterations": 4,
            "session_key": "web:shared",
        },
        runtime=SimpleNamespace(
            context=CeoRuntimeContext(loop=None, session=None, session_key="web:shared", on_progress=None)
        ),
    )

    assert renderer_name_sets
    assert renderer_name_sets[-1] == ["exec", "load_tool_context", "filesystem_stat"]
    replaced_messages = [dict(item) for item in list(update["messages"] or []) if isinstance(item, dict)]
    # Turn-only tool contract must not be persisted into state messages, even when a
    # stage transition is required; the latest request still exposes it at its tail.
    assert _without_pinned_head(replaced_messages) == [
        {"role": "system", "content": "stable system"},
        {"role": "user", "content": "hello"},
    ]
    assert all(not is_frontdoor_tool_contract_message(dict(item)) for item in replaced_messages)
    assert "callable_tools:" not in str([
        item.get("content") for item in replaced_messages if isinstance(item, dict)
    ])


@pytest.mark.asyncio
async def test_ceo_frontdoor_finalize_turn_persists_direct_reply_into_checkpoint_messages(tmp_path) -> None:
    loop = SimpleNamespace(
        sessions=SessionManager(tmp_path),
    )
    runner = CeoFrontDoorRunner(loop=loop)

    result = await runner._graph_finalize_turn(
        {
            "messages": [
                {"role": "system", "content": "SYSTEM PROMPT"},
                {"role": "user", "content": "plain question"},
            ],
            "final_output": "plain answer",
            "route_kind": "direct_reply",
            "query_text": "plain question",
        }
    )

    assert result["final_output"] == "plain answer"
    assert result["messages"] == [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {"role": "user", "content": "plain question"},
        {"role": "assistant", "content": "plain answer"},
    ]


def test_memory_assembly_config_exposes_frontdoor_runtime_defaults() -> None:
    config = MemoryAssemblyConfig()

    assert not hasattr(config, "frontdoor_recent_message_count")
    assert not hasattr(config, "frontdoor_summary_trigger_message_count")
    assert not hasattr(config, "frontdoor_summarizer_trigger_message_count")
    assert not hasattr(config, "frontdoor_summarizer_keep_message_count")
    assert config.frontdoor_interrupt_approval_enabled is False
    assert config.frontdoor_interrupt_tool_names == ["create_async_task"]


def test_checkpoint_safe_model_response_payload_summarizes_provider_request_body() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    payload = runner._checkpoint_safe_model_response_payload(
        {
            "content": "ok",
            "provider_request_meta": {"provider": "responses"},
            "provider_request_body": {
                                                               "model": "gpt-5.4-mini",
                                                               "input": [
                                                                   {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                                                                   {
                                                                       "role": "user",
                                                                       "content": [
                                                                           {
                                                                               "type": "input_image",
                                                                               "image_url": "data:image/jpeg;base64," + ("A" * 2000),
                                                                           }
                                                                       ],
                                                                   },
                                                               ],
                                                               "tools": [{"type": "function", "name": "exec"}],
                                                               "prompt_cache_key": "cache-key",
                                                               "tool_choice": "auto",
                                                           },
        }
    )

    body = dict(payload["provider_request_body"] or {})
    assert body["model"] == "gpt-5.4-mini"
    assert body["input_count"] == 2
    assert body["tools_count"] == 1
    assert body["contains_multimodal"] is True
    assert body["prompt_cache_key"] == "cache-key"
    assert "input" not in body
    assert "tools" not in body


def test_persist_frontdoor_actual_request_degrades_after_memory_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)
    original_dump = json.dump
    call_count = {"value": 0}

    def _flaky_dump(payload, handle, *args, **kwargs):
        call_count["value"] += 1
        if call_count["value"] == 1:
            raise MemoryError()
        return original_dump(payload, handle, *args, **kwargs)

    monkeypatch.setattr(web_ceo_sessions.json, "dump", _flaky_dump)

    image_data = "data:image/png;base64," + ("A" * 4096)
    record = web_ceo_sessions.persist_frontdoor_actual_request(
        "web:shared",
        payload={
            "request_messages": [
                {"role": "system", "content": "SYSTEM"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Please inspect this image"},
                        {"type": "image_url", "image_url": {"url": image_data}},
                    ],
                },
            ],
            "provider_request_body": {
                "model": "gpt-5.4-mini",
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "Please inspect this image"},
                            {"type": "input_image", "image_url": image_data},
                        ],
                    }
                ],
                "tools": [{"type": "function", "name": "exec"}],
                "prompt_cache_key": "cache-key",
                "tool_choice": "auto",
            },
            "actual_request_hash": "request-hash",
            "actual_request_message_count": 2,
            "actual_tool_schema_hash": "tool-hash",
            "provider_model": "openai:gpt-5.4-mini",
        },
    )

    request_path = Path(str(record["path"]))
    serialized = request_path.read_text(encoding="utf-8")
    payload = json.loads(serialized)

    assert call_count["value"] == 2
    assert payload["artifact_persistence_mode"] == "memory_guard_degraded"
    assert payload["artifact_persistence_reason"] == "memory_error"
    assert payload["request_messages"][1]["content"] == "Please inspect this image"
    assert payload["provider_request_body"] == {}
    assert payload["provider_request_body_summary"]["contains_multimodal"] is True
    assert payload["provider_request_body_summary"]["input_count"] == 1
    assert payload["provider_request_body_summary"]["tools_count"] == 1
    assert "data:image" not in serialized
    assert "messages" not in payload


def test_checkpoint_safe_stable_messages_strip_multimodal_payloads() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    messages = [
        {"role": "system", "content": "SYSTEM"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look at this"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + ("B" * 2000)}},
            ],
        },
    ]

    durable = runner._checkpoint_safe_stable_messages(messages)

    assert durable[0]["content"] == "SYSTEM"
    serialized = json.dumps(durable, ensure_ascii=False)
    assert "data:image" not in serialized
    assert "base64" not in serialized


@pytest.mark.asyncio
async def test_ceo_frontdoor_prepare_turn_keeps_messages_uncompacted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    async def _noop_ready() -> None:
        return None

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    loop = SimpleNamespace(
        _ensure_checkpointer_ready=_noop_ready,
        sessions=SessionManager(tmp_path),
        _checkpointer=None,
        _store=None,
        main_task_service=None,
        tools={},
        max_iterations=8,
        workspace=tmp_path,
        temp_dir=str(tmp_path / "tmp"),
        _memory_runtime_settings=SimpleNamespace(
            assembly=SimpleNamespace()
        ),
    )
    runner = CeoFrontDoorRunner(loop=loop)
    runner._ceo_session_temp_dir = lambda _session_key: ""

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["exec"],
            model_messages=[
                {"role": "system", "content": "SYSTEM PROMPT"},
                {"role": "user", "content": "question one"},
                {"role": "assistant", "content": "answer one"},
                {"role": "user", "content": "question two"},
                {"role": "assistant", "content": "answer two"},
            ],
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(
            loop=loop,
            session=session,
            session_key="web:shared",
            on_progress=None,
        )
    )

    state_update = await runner._graph_prepare_turn(
        {"user_input": SimpleNamespace(content="question three", metadata={})},
        runtime=runtime,
    )

    messages = list(state_update["messages"] or [])
    assert _without_pinned_head(messages)[0] == {"role": "system", "content": "SYSTEM PROMPT"}
    assert _without_pinned_head(messages) == [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {"role": "user", "content": "question one"},
        {"role": "assistant", "content": "answer one"},
        {"role": "user", "content": "question two"},
        {"role": "assistant", "content": "answer two"},
        {"role": "user", "content": "question three"},
    ]
    contract_payloads = [
        dict(message)
        for message in list(state_update["dynamic_appendix_messages"] or [])
        if isinstance(message, dict) and is_frontdoor_tool_contract_message(dict(message))
    ]
    assert contract_payloads == []
    assert "callable_tools:" not in "\n".join(
        str(item.get("content") or "") for item in contract_payloads
    )
    assert "summary_text" not in state_update
    assert "summary_payload" not in state_update
    assert "summary_model_key" not in state_update


@pytest.mark.asyncio
async def test_ceo_frontdoor_finalize_turn_returns_stage_only_updates(tmp_path) -> None:
    loop = SimpleNamespace(
        sessions=SessionManager(tmp_path),
    )
    runner = CeoFrontDoorRunner(loop=loop)

    messages = [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {"role": "user", "content": "question one"},
        {"role": "assistant", "content": "answer one"},
        {"role": "user", "content": "question two"},
        {"role": "assistant", "content": "answer two"},
        {"role": "user", "content": "question three"},
    ]

    result = await runner._graph_finalize_turn(
        {
            "messages": messages,
            "final_output": "final answer",
            "route_kind": "direct_reply",
            "query_text": "question three",
        }
    )

    assert result["messages"][-1] == {"role": "assistant", "content": "final answer"}
    assert "summary_text" not in result
    assert "summary_payload" not in result
    assert "summary_model_key" not in result


@pytest.mark.asyncio
async def test_ceo_frontdoor_prepare_turn_prompt_cache_key_changes_when_stable_prefix_changes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    async def _noop_ready() -> None:
        return None

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})

    loop = SimpleNamespace(
        _ensure_checkpointer_ready=_noop_ready,
        sessions=SessionManager(tmp_path),
        _checkpointer=None,
        _store=None,
        main_task_service=None,
        tools={},
        max_iterations=8,
        workspace=tmp_path,
        temp_dir=str(tmp_path / "tmp"),
    )
    runner = CeoFrontDoorRunner(loop=loop)

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec"]}

    prompt_variants = iter(
        [
            SimpleNamespace(
                tool_names=["exec"],
                model_messages=[
                    {"role": "system", "content": "SYSTEM PROMPT A"},
                    {"role": "user", "content": "same question"},
                ],
            ),
            SimpleNamespace(
                tool_names=["exec"],
                model_messages=[
                    {"role": "system", "content": "SYSTEM PROMPT B"},
                    {"role": "user", "content": "same question"},
                ],
            ),
        ]
    )

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return next(prompt_variants)

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(
            loop=loop,
            session=session,
            session_key="web:shared",
            on_progress=None,
        )
    )

    first = await runner._graph_prepare_turn(
        {"user_input": SimpleNamespace(content="same question", metadata={})},
        runtime=runtime,
    )
    second = await runner._graph_prepare_turn(
        {"user_input": SimpleNamespace(content="same question", metadata={})},
        runtime=runtime,
    )

    assert str(first["prompt_cache_key"] or "").strip()
    assert str(second["prompt_cache_key"] or "").strip()
    assert first["prompt_cache_key"] != second["prompt_cache_key"]


@pytest.mark.asyncio
async def test_ceo_frontdoor_prepare_turn_records_prompt_cache_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    class _ExecTool(Tool):
        @property
        def name(self) -> str:
            return "exec"

        @property
        def description(self) -> str:
            return "run command"

        @property
        def parameters(self) -> dict[str, object]:
            return {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            }

        async def execute(self, **kwargs):
            return kwargs

    async def _noop_ready() -> None:
        return None

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})

    loop = SimpleNamespace(
        _ensure_checkpointer_ready=_noop_ready,
        sessions=SessionManager(tmp_path),
        _checkpointer=None,
        _store=None,
        main_task_service=None,
        tools={"exec": _ExecTool()},
        max_iterations=8,
        workspace=tmp_path,
        temp_dir=str(tmp_path / "tmp"),
    )
    runner = CeoFrontDoorRunner(loop=loop)

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["exec"],
            model_messages=[
                {"role": "system", "content": "SYSTEM PROMPT"},
                {"role": "user", "content": "question one"},
            ],
            turn_overlay_text="## Retrieved Context\n- memory",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key="web:shared", on_progress=None)
    )

    state_update = await runner._graph_prepare_turn(
        {"user_input": SimpleNamespace(content="question one", metadata={})},
        runtime=runtime,
    )

    diagnostics = dict(state_update["prompt_cache_diagnostics"] or {})
    assert str(diagnostics["stable_prompt_signature"] or "").strip()
    assert diagnostics["tool_signature_count"] == 1
    assert str(diagnostics["tool_signature_hash"] or "").strip()
    assert diagnostics["overlay_present"] is True
    assert diagnostics["overlay_section_count"] == 1
    assert str(diagnostics["overlay_text_hash"] or "").strip()
    assert str(diagnostics["actual_request_hash"] or "").strip()
    assert diagnostics["actual_request_message_count"] == (
        len(list(state_update["messages"] or []))
        + len(list(state_update["dynamic_appendix_messages"] or []))
    )
    assert str(diagnostics["actual_tool_schema_hash"] or "") == str(diagnostics["tool_signature_hash"] or "")


@pytest.mark.asyncio
async def test_graph_prepare_turn_does_not_call_removed_summary_model() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    assert not hasattr(runner, "_invoke_summary_model")

    result = await runner._graph_prepare_turn(
        {
            "messages": [{"role": "user", "content": f"message {idx}"} for idx in range(10)],
            "user_input": {"content": "follow up", "metadata": {}},
        },
        runtime=SimpleNamespace(context=SimpleNamespace(session=None)),
    )

    assert result["messages"] == [{"role": "user", "content": f"message {idx}"} for idx in range(10)]
    assert "summary_text" not in result
    assert "summary_payload" not in result
    assert "summary_model_key" not in result


@pytest.mark.asyncio
async def test_graph_prepare_turn_no_longer_emits_removed_compaction_progress(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    progress_calls: list[tuple[str, str | None, dict[str, object]]] = []
    loop = SimpleNamespace(
        sessions=SessionManager(tmp_path),
        tools=SimpleNamespace(get=lambda _name: None),
        main_task_service=None,
    )
    runner = CeoFrontDoorRunner(loop=loop)

    async def _on_progress(content: str, *, event_kind=None, event_data=None, **kwargs):
        _ = kwargs
        progress_calls.append((str(content), event_kind, dict(event_data or {})))

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": []}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return ContextAssemblyResult(
            model_messages=[
                {"role": "system", "content": "SYSTEM PROMPT"},
                {"role": "user", "content": "one"},
                {"role": "assistant", "content": "two"},
                {"role": "user", "content": "three"},
                {"role": "assistant", "content": "four"},
            ],
            tool_names=[],
            trace={},
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai:gpt-4.1"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key="web:shared", on_progress=_on_progress)
    )

    await runner._graph_prepare_turn(
        {"user_input": {"content": "follow up", "metadata": {}}},
        runtime=runtime,
    )

    assert progress_calls == []


@pytest.mark.asyncio
async def test_graph_prepare_turn_real_session_path_drops_summary_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    async def _noop_ready() -> None:
        return None

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    loop = SimpleNamespace(
        _ensure_checkpointer_ready=_noop_ready,
        sessions=SessionManager(tmp_path),
        _checkpointer=None,
        _store=None,
        main_task_service=None,
        tools={"exec": _ExecTool()},
        max_iterations=8,
        workspace=tmp_path,
        temp_dir=str(tmp_path / "tmp"),
    )
    runner = CeoFrontDoorRunner(loop=loop)

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["exec"],
            model_messages=[
                {"role": "system", "content": "SYSTEM PROMPT"},
                {"role": "user", "content": "question one"},
                {"role": "assistant", "content": "answer one"},
                {"role": "user", "content": "question two"},
                {"role": "assistant", "content": "answer two"},
            ],
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(
            loop=loop,
            session=session,
            session_key="web:shared",
            on_progress=None,
        )
    )

    result = await runner._graph_prepare_turn(
        {"user_input": SimpleNamespace(content="question three", metadata={})},
        runtime=runtime,
    )

    assert _without_pinned_head(result["messages"] or []) == [
        {"role": "system", "content": "SYSTEM PROMPT"},
        {"role": "user", "content": "question one"},
        {"role": "assistant", "content": "answer one"},
        {"role": "user", "content": "question two"},
        {"role": "assistant", "content": "answer two"},
        {"role": "user", "content": "question three"},
    ]
    contract_payloads = [
        dict(message)
        for message in list(result["dynamic_appendix_messages"] or [])
        if isinstance(message, dict) and is_frontdoor_tool_contract_message(dict(message))
    ]
    assert contract_payloads == []
    assert "summary_text" not in result
    assert "summary_payload" not in result
    assert "summary_model_key" not in result


@pytest.mark.asyncio
async def test_graph_finalize_turn_ignores_stale_summary_fields_on_direct_reply() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())

    result = await runner._graph_finalize_turn(
        {
            "messages": [{"role": "user", "content": f"message {idx}"} for idx in range(6)],
            "final_output": "final answer",
            "route_kind": "direct_reply",
            "query_text": "message 5",
            "summary_payload": {"stable_facts": ["old fact"]},
            "summary_model_key": "summary-model",
        }
    )

    assert result["messages"][-1] == {"role": "assistant", "content": "final answer"}
    assert "summary_text" not in result
    assert "summary_payload" not in result
    assert "summary_model_key" not in result






def test_prune_frontdoor_request_artifacts_keeps_referenced_and_newest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)
    directory = web_ceo_sessions.actual_request_dir_for_session("web:test")
    referenced = directory / "20260101T000000_000000_referenced.json"
    stale = directory / "20260101T000001_000000_stale.json"
    newest = directory / "29991231T000000_000000_newest.json"
    for path in (referenced, stale, newest):
        path.write_text("{}", encoding="utf-8")
    web_ceo_sessions.write_completed_continuity_snapshot(
        "web:test",
        {
            "frontdoor_request_body_messages": [{"role": "user", "content": "hello"}],
            "frontdoor_actual_request_path": str(referenced.resolve()),
            "source_reason": "actual_request_sync",
            "updated_at": "2026-09-01T00:00:00",
        },
    )

    deleted = web_ceo_sessions.prune_frontdoor_actual_request_artifacts("web:test", keep=1)

    assert deleted == 1
    assert referenced.exists()
    assert newest.exists()
    assert not stale.exists()


def test_persist_frontdoor_request_survives_pruning_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)

    def _fail(*args, **kwargs):
        raise RuntimeError("pruning unavailable")

    monkeypatch.setattr(web_ceo_sessions, "prune_frontdoor_actual_request_artifacts", _fail)

    record = web_ceo_sessions.persist_frontdoor_actual_request(
        "web:test",
        payload={
            "created_at": "2026-09-01T00:00:00",
            "request_messages": [{"role": "user", "content": "hello"}],
        },
    )

    assert Path(record["path"]).exists()


def _internal_prompt_message(role: str, content: str, kind: str, *, state: str = "completed") -> dict:
    return {
        "role": role,
        "content": content,
        "metadata": {
            "internal_prompt_kind": kind,
            "prompt_visible": True,
            "ui_visible": False,
            "source": "cron",
            "_transcript_state": state,
        },
    }


def test_fold_internal_prompt_history_collapses_duplicates_keeping_last() -> None:
    rule = "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1"
    bundle_a = '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1","run":1}'
    bundle_b = '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1","run":2}'
    messages: list[dict] = []
    for _ in range(4):
        messages.append(_internal_prompt_message("system", rule, "cron_rule"))
        messages.append(_internal_prompt_message("user", bundle_a, "cron_event_bundle"))
    messages.append({"role": "assistant", "content": "我恢复了节点", "metadata": {}})
    for _ in range(5):
        messages.append(_internal_prompt_message("system", rule, "cron_rule"))
        messages.append(_internal_prompt_message("user", bundle_b, "cron_event_bundle"))

    folded = web_ceo_sessions.fold_internal_prompt_history(messages)

    kinds = [m["metadata"].get("internal_prompt_kind") for m in folded if m.get("metadata")]
    # 9 份相同规则折叠为 1；两种不同事件束各保留最后一份；助手消息原样保留
    assert kinds.count("cron_rule") == 1
    assert kinds.count("cron_event_bundle") == 2
    assert sum(1 for m in folded if m["role"] == "assistant") == 1
    # keep-last：最新事件（bundle_b）位于末尾，当前轮提示词不被前移
    assert folded[-1]["content"] == bundle_b
    # 非内部消息相对顺序不变（assistant 仍在 bundle_a 之后、bundle_b 之前）
    contents = [m["content"] for m in folded]
    assert contents.index(bundle_a) < contents.index("我恢复了节点") < contents.index(bundle_b)


def test_fold_internal_prompt_history_recognizes_cron_prefixes_without_metadata() -> None:
    """暖基线剥掉 metadata 后，cron 规则/事件束也要能被折叠识别。"""
    cron_rule = "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1"
    cron_event = '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1"}'
    messages = [
        {"role": "user", "content": cron_rule},
        {"role": "user", "content": cron_event},
        {"role": "assistant", "content": "上一轮回复", "metadata": {}},
        {"role": "user", "content": cron_rule},
        {"role": "user", "content": cron_event},
    ]

    folded = web_ceo_sessions.fold_internal_prompt_history(messages)

    contents = [m["content"] for m in folded]
    assert contents.count(cron_rule) == 1
    assert contents.count(cron_event) == 1
    assert contents[-2:] == [cron_rule, cron_event]


def test_is_prompt_visible_message_excludes_discarded_state() -> None:
    discarded = _internal_prompt_message(
        "user", '[CRON INTERNAL EVENT]\n{"stale":1}', "cron_event_bundle", state="discarded"
    )
    completed = _internal_prompt_message(
        "user", '[CRON INTERNAL EVENT]\n{"live":1}', "cron_event_bundle", state="completed"
    )
    assert web_ceo_sessions.is_prompt_visible_message(discarded) is False
    assert web_ceo_sessions.is_prompt_visible_message(completed) is True


def test_prompt_history_messages_drops_discarded_and_folds_internal_prompts() -> None:
    rule = "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1"
    live_bundle = '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1","run":2}'
    stale_bundle = '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1","run":1}'
    session = SimpleNamespace(messages=[
        # 失败回合：规则 + 事件束被翻成 discarded，应整体排除
        _internal_prompt_message("system", rule, "cron_rule", state="discarded"),
        _internal_prompt_message("user", stale_bundle, "cron_event_bundle", state="discarded"),
        # 成功回合：规则 + 事件束 completed，应保留并折叠
        _internal_prompt_message("system", rule, "cron_rule"),
        _internal_prompt_message("user", live_bundle, "cron_event_bundle"),
        {"role": "assistant", "content": "处理完成", "metadata": {}},
        # 又一次成功回合：相同规则/事件束，折叠后只留最后一份
        _internal_prompt_message("system", rule, "cron_rule"),
        _internal_prompt_message("user", live_bundle, "cron_event_bundle"),
    ])

    history = web_ceo_sessions.prompt_history_messages(session)

    contents = [m["content"] for m in history]
    assert stale_bundle not in contents  # discarded 被排除
    assert contents.count(rule) == 1  # 规则折叠为 1
    assert contents.count(live_bundle) == 1  # 同一事件束折叠为 1
    assert "处理完成" in contents  # 助手消息保留


def test_fold_no_longer_recognizes_heartbeat_prefixes_without_metadata() -> None:
    """心跳不再注入内部提示词行：事件束改由 `[RUNTIME_NOTICE]` 通知节装配。

    因此续跑基线里的心跳前缀文本不再被按内容标记识别成内部提示词，也就不再被折叠。
    """
    rule = "This is a background heartbeat. Do not explain internal mechanics.\n# Heartbeat Rules"
    bundle = "[SESSION EVENTS]\n## EVENT BUNDLE\n- Task X (task:t) has a node paused after an error"
    msgs: list[dict] = []
    for _ in range(5):
        msgs.append({"role": "user", "content": rule})
        msgs.append({"role": "user", "content": bundle})
    msgs.append({"role": "assistant", "content": "处理完成"})

    folded = web_ceo_sessions.fold_internal_prompt_history(msgs)
    assert len(folded) == len(msgs)
    assert sum(1 for m in folded if str(m.get("content") or "").startswith("This is a background heartbeat")) == 5
    assert sum(1 for m in folded if str(m.get("content") or "").startswith("[SESSION EVENTS]")) == 5
    assert sum(1 for m in folded if m["role"] == "assistant") == 1  # 助手消息保留


def test_trailing_turn_record_skips_rule_rows_not_event_bundles() -> None:
    """内部规则行落在 user 之后不得冒充"本轮用户回合"。

    cron 提醒正文现在是 user 角色，"末位是不是本轮 user"的三个判据
    （_history_has_current_user / _transcript_has_current_user / 继承路径的追加闸门）
    都会把它当成本轮内容，于是本轮事件束永不追加——模型收不到触发它的那件事。
    事件束行确实代表本轮内容，同回合重投时仍要由它挡住重复追加。
    """
    rule_row = {"role": "user", "content": "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1",
                "metadata": {"internal_prompt_kind": "cron_rule"}}
    bundle_row = {"role": "user", "content": '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1"}',
                  "metadata": {"internal_prompt_kind": "cron_event_bundle"}}

    assert web_ceo_sessions.trailing_turn_record(
        [{"role": "system", "content": "head"},
         {"role": "user", "content": "prior request"},
         {"role": "assistant", "content": "prior answer"},
         rule_row]
    ) == {"role": "assistant", "content": "prior answer"}

    # 本轮事件束已经在末位 → 交回它，让调用方判"当前用户已在历史里"
    assert web_ceo_sessions.trailing_turn_record(
        [{"role": "system", "content": "head"}, rule_row, bundle_row]
    ) == bundle_row

    assert web_ceo_sessions.trailing_turn_record([]) is None
    assert web_ceo_sessions.trailing_turn_record([rule_row]) is None


def test_fold_does_not_collapse_ordinary_user_messages() -> None:
    """普通用户消息（不以内部前缀开头）即使内容相同也不折叠，避免误删真实对话。"""
    normal = [
        {"role": "user", "content": "请帮我查一下这个文件"},
        {"role": "assistant", "content": "好的"},
        {"role": "user", "content": "请帮我查一下这个文件"},  # 与上面相同但非内部提示词
    ]
    folded = web_ceo_sessions.fold_internal_prompt_history(normal)
    assert len(folded) == 3  # 原样保留，不折叠


def _warm_loop_bundle_messages(messages):
    return [
        m for m in messages
        if m.get("role") == "user" and str(m.get("content") or "").lstrip().startswith("[CRON INTERNAL EVENT]")
    ]


def _warm_loop_rule_messages(messages):
    return [
        m for m in messages
        if str(m.get("content") or "").lstrip().startswith("你接收到了之前你定时的任务，如下：")
    ]


def test_warm_path_baseline_bundle_count_stays_bounded_across_failed_cron_turns() -> None:
    """集成：模拟 provider 永久不可用、同一定时事件连续 10 轮重投（每轮模型调用失败）。

    warm 路径的累积循环：每轮请求体 = 上一轮续跑基线（checkpoint）+ 本轮注入（cron
    规则 user + 事件束 user），随后 _persist_frontdoor_actual_request 在**每个请求**
    （含失败回合）把请求体经 _durable_frontdoor_request_body_messages 提交回基线。
    折叠按内容标记识别（基线无 metadata），同一事件的 bundle 不应随轮数增长。
    """
    helpers = ceo_runtime_ops.CeoFrontDoorRuntimeOps
    rule = "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1"
    bundle = (
        '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1",'
        '"reminder_text":"日报任务","delivery_index":2}'
    )

    baseline: list[dict] = []
    for round_index in range(10):
        request_body = list(baseline) + [
            {"role": "user", "content": rule},
            {"role": "user", "content": bundle},
        ]
        # 模型实际看到的请求体：事件束/规则有界（首轮 1，之后"基线折叠副本 + 当前注入"= 2，不再增长）
        assert len(_warm_loop_bundle_messages(request_body)) <= 2, (
            f"第 {round_index + 1} 轮请求体事件束数应 ≤2，实际 {len(_warm_loop_bundle_messages(request_body))}"
        )
        assert len(_warm_loop_rule_messages(request_body)) <= 2
        # 提交回基线（真实函数，chokepoint 折叠）
        baseline = helpers._durable_frontdoor_request_body_messages(request_body)
        assert len(_warm_loop_bundle_messages(baseline)) == 1, (
            f"第 {round_index + 1} 轮基线事件束数应 =1，实际 {len(_warm_loop_bundle_messages(baseline))}"
        )
    # 10 轮失败后基线仍只有 1 份事件束，而非逐轮堆积
    assert len(_warm_loop_bundle_messages(baseline)) == 1


def test_warm_path_baseline_keeps_distinct_events_but_collapses_redispatches() -> None:
    """不同事件（内容不同）各自保留最后一份；同一事件重复重投折叠到 1 份，不混叠。"""
    helpers = ceo_runtime_ops.CeoFrontDoorRuntimeOps
    rule = "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1"
    bundle_a = '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-1","reminder_text":"A"}'
    bundle_b = '[CRON INTERNAL EVENT]\n{"cron_job_id":"job-2","reminder_text":"B"}'

    baseline: list[dict] = []
    # 事件 A 连续重投 3 次（同一内容）→ 折叠到 1
    for _ in range(3):
        request_body = list(baseline) + [{"role": "user", "content": rule}, {"role": "user", "content": bundle_a}]
        baseline = helpers._durable_frontdoor_request_body_messages(request_body)
    assert len(_warm_loop_bundle_messages(baseline)) == 1

    # 事件 B 出现 → 基线保留两个不同事件
    baseline = helpers._durable_frontdoor_request_body_messages(
        list(baseline) + [{"role": "user", "content": bundle_b}]
    )
    contents = [str(m.get("content")) for m in _warm_loop_bundle_messages(baseline)]
    assert contents.count(bundle_a) == 1 and contents.count(bundle_b) == 1 and len(contents) == 2

    # 事件 B 再次重投 → 仍不增长
    baseline = helpers._durable_frontdoor_request_body_messages(
        list(baseline) + [{"role": "user", "content": bundle_b}]
    )
    assert len(_warm_loop_bundle_messages(baseline)) == 2




def test_ceo_snapshot_skips_artifact_usage_scan_when_transcript_usage_complete(monkeypatch) -> None:
    """每行都带 transcript usage 时不再扫描请求工件目录（大会话 1s+ 的固定成本）。"""
    calls: list[str] = []
    monkeypatch.setattr(
        websocket_ceo,
        "read_session_turn_token_usage",
        lambda session_id: calls.append(session_id) or {},
    )
    rows = [
        {
            "role": "assistant",
            "content": "reply",
            "turn_id": "t1",
            "usage": {"input_tokens": 5, "output_tokens": 2, "cache_hit_tokens": 0, "call_count": 1},
        }
    ]
    snapshot = websocket_ceo._build_ceo_snapshot(rows, session_id="web:ceo-a")
    assert calls == []
    assert snapshot[0]["usage"]["input_tokens"] == 5

    legacy_rows = [{"role": "assistant", "content": "old reply", "turn_id": "t0"}]
    websocket_ceo._build_ceo_snapshot(legacy_rows, session_id="web:ceo-a")
    assert calls == ["web:ceo-a"]


def test_ceo_snapshot_skips_uncoverable_artifact_usage_rows(monkeypatch) -> None:
    """复合 follow-up id 与 runtime_error 行永远匹配不到工件，不触发扫描。

    follow-up 归档行落的是 ``{原}:followup:{新}``（或以 ``followup:`` 开头），
    工件里的 turn_id 永远是普通 id；runtime_error 行没有模型调用，不落工件。
    这两类行即使缺 usage 也不能把整个 artifact 目录再扫一遍。
    """
    calls: list[str] = []
    monkeypatch.setattr(
        websocket_ceo,
        "read_session_turn_token_usage",
        lambda session_id: calls.append(session_id) or {},
    )
    rows = [
        {"role": "assistant", "content": "archived", "turn_id": "t1:followup:t2"},
        {"role": "assistant", "content": "orphan archive", "turn_id": "followup:t3"},
        {
            "role": "assistant",
            "content": "failed",
            "turn_id": "t4",
            "metadata": {"source": "runtime_error"},
        },
    ]
    snapshot = websocket_ceo._build_ceo_snapshot(rows, session_id="web:ceo-a")
    assert calls == []
    assert [item["content"] for item in snapshot] == ["archived", "orphan archive", "failed"]

    manual_pause_rows = [
        {
            "role": "assistant",
            "content": "paused",
            "turn_id": "t5",
            "metadata": {"source": "manual_pause_archive"},
        }
    ]
    websocket_ceo._build_ceo_snapshot(manual_pause_rows, session_id="web:ceo-a")
    assert calls == ["web:ceo-a"]
