from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from g3ku.runtime.frontdoor import _ceo_runtime_ops as ceo_runtime_ops
from g3ku.runtime.frontdoor import prompt_cache_contract
from g3ku.runtime.frontdoor.ceo_runner import CeoFrontDoorRunner
from g3ku.runtime.frontdoor.state_models import CeoRuntimeContext, initial_persistent_state
from g3ku.runtime.frontdoor.tool_contract import split_pinned_contract_from_system_text
from g3ku.runtime.skill_roster_notice import clear_skill_roster_notice_stores


def _without_pinned_head(messages):
    normalized = []
    for item in list(messages or []):
        if isinstance(item, dict) and str(item.get("role") or "").strip() == "system":
            base, _pinned = split_pinned_contract_from_system_text(item.get("content"))
            normalized.append({**item, "content": base})
        else:
            normalized.append(item)
    return normalized


def _loop_with_session(session_key: str):
    runtime_session = SimpleNamespace(session_key=session_key, messages=[])
    return SimpleNamespace(
        sessions=SimpleNamespace(get_or_create=lambda key: runtime_session),
        main_task_service=None,
        tools={},
        max_iterations=8,
        workspace=None,
        temp_dir="",
    )


@pytest.mark.asyncio
async def test_prepare_turn_reuses_session_context_window_for_new_user_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)
    captured: dict[str, object] = {}

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec", "filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        captured.update(kwargs)
        seed_messages = list(kwargs.get("request_body_seed_messages") or kwargs.get("checkpoint_messages") or [])
        model_messages = list(seed_messages)
        if str(kwargs.get("user_content") or "").strip():
            model_messages.append({"role": "user", "content": kwargs["user_content"]})
        return SimpleNamespace(
            tool_names=["exec", "filesystem_stat"],
            model_messages=model_messages,
            stable_messages=list(seed_messages),
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["exec", "filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "exec", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "name": "exec",
                "tool_call_id": "call-1",
                "content": '{"status":"success"}',
            },
        ],
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={
            "stages": [
                {
                    "status": "active",
                    "rounds": [],
                }
            ],
        },
        _frontdoor_canonical_context={
            "stages": [
                {
                    "status": "completed",
                    "rounds": [],
                }
            ],
        },
        _compression_state={"status": "", "text": "", "source": "", "needs_recheck": False},
        _semantic_context_state={"summary_text": "", "needs_refresh": False},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert captured["checkpoint_messages"] == []
    assert captured["request_body_seed_messages"] == session._frontdoor_request_body_messages


@pytest.mark.asyncio
async def test_prepare_turn_passes_session_request_body_as_direct_continuation_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)
    captured: dict[str, object] = {}

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec", "filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        captured.update(kwargs)
        seed_messages = list(kwargs.get("request_body_seed_messages") or [])
        checkpoint_messages = list(kwargs.get("checkpoint_messages") or [])
        model_messages = [*seed_messages, *checkpoint_messages]
        if str(kwargs.get("user_content") or "").strip():
            model_messages.append({"role": "user", "content": kwargs["user_content"]})
        return SimpleNamespace(
            tool_names=["exec", "filesystem_stat"],
            model_messages=model_messages,
            stable_messages=list(seed_messages),
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["exec", "filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "old question"},
            {"role": "assistant", "content": "old answer"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "exec", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "name": "exec",
                "tool_call_id": "call-1",
                "content": '{"status":"success"}',
            },
        ],
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={},
        _compression_state={"status": "", "text": "", "source": "", "needs_recheck": False},
        _semantic_context_state={"summary_text": "", "needs_refresh": False},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert captured["checkpoint_messages"] == []
    assert captured["request_body_seed_messages"] == session._frontdoor_request_body_messages


@pytest.mark.asyncio
async def test_prepare_turn_prefers_session_request_body_seed_over_visible_checkpoint_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)
    captured: dict[str, object] = {}

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec", "filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        captured.update(kwargs)
        seed_messages = list(kwargs.get("request_body_seed_messages") or [])
        checkpoint_messages = list(kwargs.get("checkpoint_messages") or [])
        model_messages = [*seed_messages, *checkpoint_messages]
        if str(kwargs.get("user_content") or "").strip():
            model_messages.append({"role": "user", "content": kwargs["user_content"]})
        return SimpleNamespace(
            tool_names=["exec", "filesystem_stat"],
            model_messages=model_messages,
            stable_messages=list(seed_messages),
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["exec", "filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older answer"},
            {"role": "tool", "name": "exec", "tool_call_id": "call-1", "content": '{"status":"success"}'},
        ],
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={
            "stages": [
                {
                    "status": "completed",
                    "rounds": [],
                },
                {
                    "status": "active",
                    "rounds": [],
                },
            ],
        },
        _frontdoor_canonical_context={
            "stages": [
                {
                    "status": "completed",
                    "rounds": [],
                }
            ],
        },
        _compression_state={"status": "", "text": "", "source": "", "needs_recheck": False},
        _semantic_context_state={"summary_text": "", "needs_refresh": False},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    state = initial_persistent_state(user_input={"content": "fresh question", "metadata": {}})
    state["messages"] = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "assistant", "content": "[STAGE_RAW_V1]\n{\"stage_id\":\"frontdoor-stage-1\"}"},
        {"role": "assistant", "content": "[STAGE_RAW_V1]\n{\"stage_id\":\"frontdoor-stage-2\"}"},
    ]

    await runner._graph_prepare_turn(state, runtime=runtime)

    assert captured["request_body_seed_messages"] == session._frontdoor_request_body_messages
    assert captured["checkpoint_messages"] == []


@pytest.mark.asyncio
async def test_prepare_turn_recovers_request_body_seed_from_paused_snapshot_when_session_memory_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)
    captured: dict[str, object] = {}

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["exec", "filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        captured.update(kwargs)
        seed_messages = list(kwargs.get("request_body_seed_messages") or kwargs.get("checkpoint_messages") or [])
        model_messages = list(seed_messages)
        if str(kwargs.get("user_content") or "").strip():
            model_messages.append({"role": "user", "content": kwargs["user_content"]})
        return SimpleNamespace(
            tool_names=["exec", "filesystem_stat"],
            model_messages=model_messages,
            stable_messages=list(seed_messages),
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["exec", "filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    paused_request_body_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "exec", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "name": "exec",
            "tool_call_id": "call-1",
            "content": '{"status":"success"}',
        },
    ]

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        paused_execution_context_snapshot=lambda: {
            "status": "paused",
            "frontdoor_request_body_messages": list(paused_request_body_messages),
            "frontdoor_history_shrink_reason": "stage_compaction",
        },
        _frontdoor_request_body_messages=[],
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={},
        _compression_state={"status": "", "text": "", "source": "", "needs_recheck": False},
        _semantic_context_state={"summary_text": "", "needs_refresh": False},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert captured["checkpoint_messages"] == []
    assert captured["request_body_seed_messages"] == paused_request_body_messages


@pytest.mark.asyncio
async def test_finalize_turn_preserves_authoritative_request_body_baseline() -> None:
    runner = CeoFrontDoorRunner(loop=_loop_with_session("web:shared"))
    state = {
        "query_text": "continue",
        "route_kind": "direct_reply",
        "final_output": "final answer",
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "latest user"},
        ],
        "frontdoor_request_body_messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older answer"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "exec", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "name": "exec",
                "tool_call_id": "call-1",
                "content": '{"status":"success"}',
            },
        ],
        "frontdoor_history_shrink_reason": "stage_compaction",
        "frontdoor_canonical_context": {"active_stage_id": "", "transition_required": False, "stages": []},
    }

    finalized = await runner._graph_finalize_turn(state)

    assert finalized["frontdoor_request_body_messages"] == [
        *state["frontdoor_request_body_messages"],
        {"role": "assistant", "content": "final answer"},
    ]
    assert finalized["frontdoor_history_shrink_reason"] == "stage_compaction"


@pytest.mark.asyncio
async def test_finalize_turn_appends_visible_output_for_self_execute_route() -> None:
    runner = CeoFrontDoorRunner(loop=_loop_with_session("web:shared"))
    state = {
        "query_text": "continue",
        "route_kind": "self_execute",
        "final_output": "final answer",
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "latest user"},
        ],
        "frontdoor_request_body_messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older answer"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "exec", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "name": "exec",
                "tool_call_id": "call-1",
                "content": "Command finished for final:ceo-demo",
            },
        ],
        "frontdoor_history_shrink_reason": "",
        "frontdoor_canonical_context": {"active_stage_id": "", "transition_required": False, "stages": []},
        "cron_internal": False,
    }

    finalized = await runner._graph_finalize_turn(state)

    assert finalized["frontdoor_request_body_messages"] == [
        *state["frontdoor_request_body_messages"],
        {"role": "assistant", "content": "final answer"},
    ]


@pytest.mark.asyncio
async def test_finalize_turn_appends_visible_wake_turn_reply_to_baseline() -> None:
    # 回归：唤醒回合（心跳改成的空正文普通回合）产生的真实用户可见回复，必须像普通回合
    # 一样进入 frontdoor_request_body_messages，否则下一轮上下文中模型会"失忆"。
    runner = CeoFrontDoorRunner(loop=_loop_with_session("web:shared"))
    visible_reply = "8/30 日报已收尾完成，落盘到 artifact:artifact:87386a520c68 可复查"
    state = {
        "query_text": "",
        "route_kind": "direct_reply",
        "final_output": visible_reply,
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "[RUNTIME_NOTICE]\n[SESSION EVENTS]\n## EVENT BUNDLE"},
        ],
        "frontdoor_request_body_messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older answer"},
        ],
        "frontdoor_history_shrink_reason": "stage_compaction",
        "frontdoor_canonical_context": {"active_stage_id": "", "transition_required": False, "stages": []},
    }

    finalized = await runner._graph_finalize_turn(state)

    assert finalized["frontdoor_request_body_messages"] == [
        *state["frontdoor_request_body_messages"],
        {"role": "assistant", "content": visible_reply},
    ]


@pytest.mark.asyncio
async def test_finalize_turn_does_not_append_empty_cron_internal_ack_to_baseline() -> None:
    # 空输出的内部 ACK 是 live-only 例外，不得污染跨回合基线（判据只剩 cron）。
    runner = CeoFrontDoorRunner(loop=_loop_with_session("web:shared"))
    state = {
        "query_text": "continue",
        "route_kind": "direct_reply",
        "final_output": "",
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "你接收到了之前你定时的任务，如下：\n当前定时任务 ID：job-1"},
        ],
        "frontdoor_request_body_messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older answer"},
        ],
        "frontdoor_history_shrink_reason": "",
        "frontdoor_canonical_context": {"active_stage_id": "", "transition_required": False, "stages": []},
        "cron_internal": True,
    }

    finalized = await runner._graph_finalize_turn(state)

    assert finalized["frontdoor_request_body_messages"] == [
        *state["frontdoor_request_body_messages"],
    ]


@pytest.mark.asyncio
async def test_finalize_turn_does_not_append_empty_wake_turn_output_to_baseline() -> None:
    # 唤醒回合空输出（保持静默）不追加空 assistant 记录：空正文一律转静默，不再有
    # 心跳专属的"空输出不转静默"分支。
    runner = CeoFrontDoorRunner(loop=_loop_with_session("web:shared"))
    state = {
        "query_text": "",
        "route_kind": "direct_reply",
        "final_output": "",
        "messages": [
            {"role": "system", "content": "SYSTEM"},
        ],
        "frontdoor_request_body_messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older answer"},
        ],
        "frontdoor_history_shrink_reason": "",
        "frontdoor_canonical_context": {"active_stage_id": "", "transition_required": False, "stages": []},
    }

    finalized = await runner._graph_finalize_turn(state)

    assert finalized["silent_reply"] is True
    assert finalized["frontdoor_request_body_messages"] == [
        *state["frontdoor_request_body_messages"],
    ]


@pytest.mark.asyncio
async def test_finalize_turn_passes_tool_silent_signal_through_for_session_agent() -> None:
    # 回归（原为文本哨兵版）：静默信号必须在 finalize 层原样写回 state，供 run_turn
    # 透传给 session_agent 落痕迹。此前此处把 final_output 清零会吞掉静默信号，
    # 调用方把合法静默误判成"无效空回复"。判据现已换成 `silent` 工具，这条
    # 不变量不变：静默回合的正文不能被当成空回复。
    runner = CeoFrontDoorRunner(loop=_loop_with_session("web:shared"))
    accompanying = "这份 CSV 已在 17:49 那轮汇报过，本轮不再外发。"
    state = {
        "query_text": "",
        "route_kind": "direct_reply",
        "final_output": accompanying,
        "silent_reply": True,
        "silent_reason": "已被 task:9771d6c5469d 覆盖",
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "[RUNTIME_NOTICE]\n[SESSION EVENTS]\n## EVENT BUNDLE"},
            {
                "role": "assistant",
                "content": accompanying,
                "tool_calls": [
                    {
                        "id": "call-silent-1",
                        "type": "function",
                        "function": {"name": "silent", "arguments": '{"reason":"已被覆盖"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call-silent-1", "content": '{"silenced": true}'},
        ],
        "frontdoor_request_body_messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older user"},
            {"role": "assistant", "content": "older answer"},
        ],
        "frontdoor_history_shrink_reason": "",
        "frontdoor_canonical_context": {"active_stage_id": "", "transition_required": False, "stages": []},
    }

    finalized = await runner._graph_finalize_turn(state)

    assert finalized["silent_reply"] is True
    assert finalized["final_output"] == accompanying
    assert finalized["silent_reason"] == "已被 task:9771d6c5469d 覆盖"
    # 正文不额外回填：带 tool_calls 的那行已经把它带进基线了，再 append 一份就是同文两份。
    assert finalized["frontdoor_request_body_messages"] == state["frontdoor_request_body_messages"]
    assert (
        sum(1 for message in list(finalized.get("messages") or []) if str(message.get("content") or "") == accompanying)
        == 1
    )


@pytest.mark.asyncio
async def test_prepare_turn_quarantines_unexpected_context_shrink_without_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["filesystem_stat"],
            model_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            stable_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "tool", "name": "exec", "tool_call_id": "call-1", "content": '{"status":"success"}'},
        ],
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={"active_stage_id": "", "transition_required": False, "stages": []},
        _compression_state={},
        _semantic_context_state={},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    # 新的自愈语义：不裸抛冻结会话，而是以受控原因把新种子写回基线。
    await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )
    assert getattr(session, "_frontdoor_history_shrink_reason", "") == "context_shrink_quarantine"
    assert _without_pinned_head(session._frontdoor_request_body_messages) == _without_pinned_head(
        runner._durable_frontdoor_request_body_messages(
            [
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ]
        )
    )


@pytest.mark.asyncio
async def test_prepare_turn_ignores_runtime_only_tool_metadata_when_checking_context_shrink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["filesystem_stat"]}

    raw_baseline = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "u1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "exec", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "name": "exec",
            "tool_call_id": "call-1",
            "content": '{"status":"success"}',
            "status": "success",
            "started_at": "2026-04-19T14:41:05+08:00",
            "finished_at": "2026-04-19T14:41:20+08:00",
            "elapsed_seconds": 15.2,
        },
    ]
    normalized_baseline = [
        {
            key: value
            for key, value in message.items()
            if key in {"role", "content", "tool_calls", "tool_call_id", "name"}
        }
        for message in raw_baseline
    ]

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["filesystem_stat"],
            model_messages=[
                *normalized_baseline,
                {"role": "user", "content": "new question"},
            ],
            stable_messages=[
                *normalized_baseline,
                {"role": "user", "content": "new question"},
            ],
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=list(raw_baseline),
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={"active_stage_id": "", "transition_required": False, "stages": []},
        _compression_state={},
        _semantic_context_state={},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    prepared = await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert prepared["frontdoor_history_shrink_reason"] == ""
    assert _without_pinned_head(prepared["frontdoor_request_body_messages"]) == [
        *normalized_baseline,
        {"role": "user", "content": "new question"},
    ]


@pytest.mark.asyncio
async def test_prepare_turn_allows_shorter_context_after_followup_token_compression_artifact(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["filesystem_stat"],
            model_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            stable_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    actual_request_path = tmp_path / "frontdoor-visible-request.json"
    actual_request_path.write_text(
        json.dumps(
            {
                "request_messages": [
                    {"role": "system", "content": "SYSTEM"},
                    {"role": "user", "content": "u1"},
                    {"role": "assistant", "content": "a1"},
                    {"role": "tool", "name": "exec", "tool_call_id": "call-1", "content": '{"status":"success"}'},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    token_compression_path = tmp_path / "frontdoor-token-compression.json"
    token_compression_path.write_text(
        json.dumps(
            {
                "request_lane": "token_compression",
                "parent_request_id": "visible-request-1",
                "turn_id": "turn-1",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "tool", "name": "exec", "tool_call_id": "call-1", "content": '{"status":"success"}'},
        ],
        _frontdoor_history_shrink_reason="",
        _frontdoor_actual_request_path=str(actual_request_path),
        _frontdoor_actual_request_history=[
            {
                "request_id": "visible-request-1",
                "turn_id": "turn-1",
                "path": str(actual_request_path),
            }
        ],
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={"active_stage_id": "", "transition_required": False, "stages": []},
        _compression_state={},
        _semantic_context_state={},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    prepared = await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert prepared["frontdoor_history_shrink_reason"] == "token_compression"


@pytest.mark.asyncio
async def test_prepare_turn_uses_previous_actual_request_history_for_followup_token_compression_artifact(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["filesystem_stat"],
            model_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            stable_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    actual_request_path = tmp_path / "frontdoor-visible-request.json"
    actual_request_path.write_text(
        json.dumps({"request_messages": [{"role": "system", "content": "SYSTEM"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    (tmp_path / "frontdoor-token-compression.json").write_text(
        json.dumps(
            {
                "request_lane": "token_compression",
                "parent_request_id": "visible-request-1",
                "turn_id": "turn-1",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "tool", "name": "exec", "tool_call_id": "call-1", "content": '{"status":"success"}'},
        ],
        _frontdoor_history_shrink_reason="",
        _frontdoor_actual_request_path="",
        _frontdoor_actual_request_history=[],
        _frontdoor_previous_actual_request_path=str(actual_request_path),
        _frontdoor_previous_actual_request_history=[
            {
                "request_id": "visible-request-1",
                "turn_id": "turn-1",
                "path": str(actual_request_path),
            }
        ],
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={"active_stage_id": "", "transition_required": False, "stages": []},
        _compression_state={},
        _semantic_context_state={},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    prepared = await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert prepared["frontdoor_history_shrink_reason"] == "token_compression"


@pytest.mark.asyncio
async def test_prepare_turn_allows_shorter_context_with_pending_token_compression_shrink_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["filesystem_stat"],
            model_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            stable_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "new question"},
            ],
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "tool", "name": "exec", "tool_call_id": "call-1", "content": '{"status":"success"}'},
        ],
        _frontdoor_history_shrink_reason="",
        _frontdoor_pending_shrink_reason="token_compression",
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={"active_stage_id": "", "transition_required": False, "stages": []},
        _compression_state={},
        _semantic_context_state={},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    prepared = await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert prepared["frontdoor_history_shrink_reason"] == "token_compression"
    assert session._frontdoor_pending_shrink_reason == ""


@pytest.mark.asyncio
async def test_prepare_turn_wake_turn_continues_previous_request_body_without_internal_seed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """唤醒回合是空正文普通回合：续跑基线照旧继承，但不再注入任何内部种子行。"""
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)
    captured: dict[str, object] = {}

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["filesystem_stat"]}

    async def _build_for_ceo(**kwargs):
        captured["builder_kwargs"] = kwargs
        seed_messages = list(kwargs.get("request_body_seed_messages") or [])
        user_content = kwargs.get("user_content")
        return SimpleNamespace(
            tool_names=["filesystem_stat"],
            model_messages=[*seed_messages, {"role": "user", "content": user_content}],
            stable_messages=[*seed_messages, {"role": "user", "content": user_content}],
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    existing_baseline = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
    ]
    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=list(existing_baseline),
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={"active_stage_id": "", "transition_required": False, "stages": []},
        _compression_state={},
        _semantic_context_state={},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    prepared = await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "", "metadata": {}}),
        runtime=runtime,
    )

    # 心跳专属的 state 字段已删除；内部种子行只剩 cron 一条车道。
    assert "heartbeat_internal" not in prepared
    assert captured["builder_kwargs"]["internal_seed_messages"] == []
    assert captured["builder_kwargs"]["user_content"] == ""
    builder_seed = list(captured["builder_kwargs"]["request_body_seed_messages"])
    assert builder_seed == existing_baseline
    assert [(item["role"], item["content"]) for item in _without_pinned_head(prepared["messages"])] == [
        ("system", "SYSTEM"),
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", ""),
    ]
    assert prepared["frontdoor_request_body_messages"] == prepared["messages"]


@pytest.mark.asyncio
async def test_apply_frontdoor_notice_delivers_pending_heartbeat_events_as_a_notice_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """心跳事件不再起内部回合：它作为 `[RUNTIME_NOTICE]` 里的一节装配进请求体。"""
    from g3ku.heartbeat import notice_bridge
    from g3ku.runtime import skill_roster_notice as _notice_lane

    clear_skill_roster_notice_stores()
    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    session_key = "web:shared"
    runner = CeoFrontDoorRunner(loop=_loop_with_session(session_key))

    consumed: list[dict] = []
    event_text = "[SESSION EVENTS]\n## EVENT BUNDLE\n- Task demo completed"
    notice_bridge.register(
        pending_reader=lambda key: {"text": event_text, "keys": ["task-terminal:demo"], "events": []}
        if str(key or "").strip() == session_key
        else None,
        consumed_sink=lambda key, payload: consumed.append({"key": key, "payload": dict(payload)}),
    )
    try:
        base_messages = [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
        ]
        delivered = runner._apply_frontdoor_skill_roster_notice(
            list(base_messages),
            session_key=session_key,
            state={},
            persona_adopted_digest="",
        )
    finally:
        notice_bridge.clear()
        clear_skill_roster_notice_stores()

    assert len(delivered) == len(base_messages) + 1
    notice = delivered[-1]
    assert notice["role"] == "user"
    assert str(notice.get("content") or "").startswith(_notice_lane.RUNTIME_NOTICE_MARKER)
    assert event_text in str(notice.get("content") or "")
    # 通知排在 live 请求尾部：当前轮 user 之后、turn-only 之前。
    assert delivered[:-1] == base_messages
    # 正文已进请求体 → 事件在这里销账，下一跳不再重复投递。
    assert [item["key"] for item in consumed] == [session_key]
    assert consumed[0]["payload"]["keys"] == ["task-terminal:demo"]


@pytest.mark.asyncio
async def test_prepare_turn_ignores_stale_turn_only_note_when_checking_context_shrink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn-only note is re-created fresh at the tail of every request, so its
    removal from carried history must never be treated as an illegal shrink."""
    session_key = "web:shared"
    loop = _loop_with_session(session_key)
    runner = CeoFrontDoorRunner(loop=loop)

    monkeypatch.setattr(ceo_runtime_ops, "current_project_environment", lambda workspace_root=None: {})
    monkeypatch.setattr(prompt_cache_contract, "build_session_prompt_cache_key", lambda **kwargs: "cache-key")

    async def _resolve_for_actor(*, actor_role: str, session_id: str):
        _ = actor_role, session_id
        return {"skills": [], "tool_families": [], "tool_names": ["filesystem_stat"]}

    stale_note = {"role": "user", "content": "System note for this turn only:\nstale overlay"}
    body_baseline = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "u1"},
        dict(stale_note),
    ]

    async def _build_for_ceo(**kwargs):
        _ = kwargs
        return SimpleNamespace(
            tool_names=["filesystem_stat"],
            model_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "u1"},
                {"role": "user", "content": "new question"},
            ],
            stable_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "u1"},
                {"role": "user", "content": "new question"},
            ],
            dynamic_appendix_messages=[],
            candidate_tool_names=[],
            candidate_tool_items=[],
            trace={
                "selected_skills": [],
                "semantic_frontdoor": {},
                "tool_selection": {},
                "capability_snapshot": {
                    "visible_tool_ids": ["filesystem_stat"],
                    "visible_skill_ids": [],
                },
            },
            cache_family_revision="frontdoor:v1",
            turn_overlay_text="",
        )

    monkeypatch.setattr(runner._resolver, "resolve_for_actor", _resolve_for_actor)
    monkeypatch.setattr(runner._builder, "build_for_ceo", _build_for_ceo)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs", lambda: ["openai_codex:gpt-test"])

    session = SimpleNamespace(
        state=SimpleNamespace(session_key=session_key),
        _memory_channel="web",
        _memory_chat_id="shared",
        _channel="web",
        _chat_id="shared",
        _active_cancel_token=None,
        inflight_turn_snapshot=lambda: None,
        _frontdoor_request_body_messages=list(body_baseline),
        _frontdoor_history_shrink_reason="",
        _frontdoor_stage_state={},
        _frontdoor_canonical_context={"active_stage_id": "", "transition_required": False, "stages": []},
        _compression_state={},
        _semantic_context_state={},
        _frontdoor_selection_debug={},
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=loop, session=session, session_key=session_key, on_progress=None)
    )

    prepared = await runner._graph_prepare_turn(
        initial_persistent_state(user_input={"content": "new question", "metadata": {}}),
        runtime=runtime,
    )

    assert prepared["frontdoor_history_shrink_reason"] == ""
    assert _without_pinned_head(prepared["frontdoor_request_body_messages"]) == [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "u1"},
        {"role": "user", "content": "new question"},
    ]


@pytest.mark.asyncio
async def test_normalize_model_output_retries_standalone_tool_contract_echo() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    contract = (
        "## Runtime Tool Contract\n"
        "kind: frontdoor_runtime_tool_contract\n"
        "callable_tools: `exec`"
    )
    state = {
        "response_payload": {
            "content": contract,
            "tool_calls": [],
            "finish_reason": "stop",
        },
        "tool_names": [],
        "provider_tool_names": [],
        "used_tools": [],
        "route_kind": "direct_reply",
        "verified_task_ids": [],
        "tool_contract_echo_attempt_count": 0,
    }

    normalized = await runner._graph_normalize_model_output(state, runtime=SimpleNamespace())

    assert normalized["next_step"] == "call_model"
    assert normalized["tool_contract_echo_attempt_count"] == 1
    assert "Runtime Tool Contract" in normalized["repair_overlay_text"]
    assert normalized["final_output"] == ""


@pytest.mark.asyncio
async def test_normalize_model_output_never_finalizes_repeated_tool_contract_echo() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    contract = (
        "## Runtime Tool Contract\n"
        "kind: frontdoor_runtime_tool_contract\n"
        "callable_tools: `exec`"
    )
    state = {
        "response_payload": {
            "content": contract,
            "tool_calls": [],
            "finish_reason": "stop",
        },
        "tool_names": [],
        "provider_tool_names": [],
        "used_tools": [],
        "route_kind": "direct_reply",
        "verified_task_ids": [],
        "tool_contract_echo_attempt_count": 1,
    }

    normalized = await runner._graph_normalize_model_output(state, runtime=SimpleNamespace())

    assert normalized["next_step"] == "finalize"
    assert normalized["tool_contract_echo_attempt_count"] == 2
    assert "Runtime Tool Contract" not in normalized["final_output"]
    assert normalized["final_output"]


@pytest.mark.asyncio
async def test_normalize_model_output_keeps_embedded_contract_echo_while_stripping_is_disabled() -> None:
    runner = CeoFrontDoorRunner(loop=SimpleNamespace())
    contract = (
        "## Runtime Tool Contract\n"
        "kind: frontdoor_runtime_tool_contract\n"
        "callable_tools: `exec`"
    )
    state = {
        "response_payload": {
            "content": "Visible answer\n\n" + contract,
            "tool_calls": [],
            "finish_reason": "stop",
        },
        "tool_names": [],
        "provider_tool_names": [],
        "used_tools": [],
        "route_kind": "direct_reply",
        "verified_task_ids": [],
        "tool_contract_echo_attempt_count": 0,
    }

    normalized = await runner._graph_normalize_model_output(state, runtime=SimpleNamespace())

    assert normalized["next_step"] == "finalize"
    # ECHO_STRIP_ENABLED=False 期间嵌在正文后的回显不再被齐根截断（合法内联引用
    # 共用同一条裁剪判据）。standalone 回显仍由修复守卫处理，见上一条用例。
    assert normalized["final_output"] == "Visible answer\n\n" + contract
