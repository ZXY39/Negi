from __future__ import annotations

from types import SimpleNamespace

import pytest

from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner
from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps
from g3ku.runtime.frontdoor.state_models import CeoRuntimeContext
from g3ku.runtime.tool_history import (
    compaction_tail_token_budget,
    select_compaction_keep_recent,
)
from main.runtime.react_loop import ReActToolLoop


async def _announce_boundary_noop(**_kwargs) -> None:
    return None


def test_compaction_tail_token_budget_clamps() -> None:
    assert compaction_tail_token_budget(
        128_000,
        ratio=0.10,
        min_tokens=2_000,
        max_tokens=16_000,
    ) == 12_800
    assert compaction_tail_token_budget(
        16_000,
        ratio=0.10,
        min_tokens=2_000,
        max_tokens=16_000,
    ) == 2_000
    assert compaction_tail_token_budget(
        1_000_000,
        ratio=0.10,
        min_tokens=2_000,
        max_tokens=16_000,
    ) == 16_000
    assert compaction_tail_token_budget(
        0,
        ratio=0.10,
        min_tokens=2_000,
        max_tokens=16_000,
    ) == 0


def test_lane_tail_budgets_follow_window_ratios() -> None:
    assert CeoFrontDoorRuntimeOps._FRONTDOOR_COMPACTION_TAIL_BUDGET_RATIO == 0.10
    assert CeoFrontDoorRuntimeOps._FRONTDOOR_COMPACTION_TAIL_BUDGET_MIN_TOKENS == 2_000
    assert CeoFrontDoorRuntimeOps._FRONTDOOR_COMPACTION_TAIL_BUDGET_MAX_TOKENS == 16_000
    assert ReActToolLoop._node_compaction_tail_token_budget(128_000) == 19_200
    assert ReActToolLoop._node_compaction_tail_token_budget(16_000) == 4_000
    assert ReActToolLoop._node_compaction_tail_token_budget(1_000_000) == 24_000


def test_select_compaction_keep_recent_keeps_latest_tool_group_over_budget() -> None:
    messages = [
        {"role": "assistant", "content": "history-1"},
        {"role": "assistant", "content": "history-2"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call-1", "type": "function", "function": {"name": "exec", "arguments": "{}"}},
                {"id": "call-2", "type": "function", "function": {"name": "exec", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "content": "result-1", "tool_call_id": "call-1"},
        {"role": "tool", "content": "result-2", "tool_call_id": "call-2"},
    ]

    keep_recent, retained_tokens = select_compaction_keep_recent(
        messages,
        token_budget=250,
        estimate_tokens=lambda group: 100 * len(group),
    )

    assert keep_recent == 3
    assert retained_tokens == 300
    assert messages[-keep_recent]["role"] == "assistant"
    assert messages[-keep_recent]["tool_calls"]


def test_node_compaction_split_uses_token_budget() -> None:
    parts = ReActToolLoop._split_request_messages_for_token_compaction(
        request_messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": '{"task_id":"t","goal":"g"}'},
            *[{"role": "assistant", "content": f"history-{index}"} for index in range(10)],
        ],
        recent_tail_budget_tokens=300,
        estimate_message_tokens=lambda group: 100 * len(group),
    )

    assert [item["content"] for item in parts["recent_tail"]] == [
        "history-7",
        "history-8",
        "history-9",
    ]
    assert len(parts["compressible_history"]) == 7


def test_node_compaction_rewrite_records_tail_budget() -> None:
    rewritten, payload = ReActToolLoop._rewrite_request_messages_for_token_compaction(
        node_id="node-budget",
        request_messages=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": '{"task_id":"t","goal":"g"}'},
            *[{"role": "assistant", "content": f"history-{index}"} for index in range(10)],
        ],
        compressed_text="summary",
        recent_tail_budget_tokens=300,
        estimate_message_tokens=lambda group: 100 * len(group),
    )

    assert payload["retained_recent_tail_count"] == 3
    assert payload["recent_tail_token_budget"] == 300
    assert [item["content"] for item in rewritten[-3:]] == [
        "history-7",
        "history-8",
        "history-9",
    ]


@pytest.mark.asyncio
async def test_frontdoor_compression_uses_window_token_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "ceo_primary",
            "provider_model": "openai:gpt-5.2",
            "context_window_tokens": 25_001,
        },
        raising=False,
    )
    monkeypatch.setattr(
        runner,
        "_estimate_frontdoor_compression_body_tokens",
        staticmethod(lambda messages: 100 * len(list(messages or []))),
        raising=False,
    )
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **_: 26_000, raising=False)
    monkeypatch.setattr(runner, "_emit_frontdoor_runtime_snapshot", lambda **_: _completed(), raising=False)
    monkeypatch.setattr(
        runner,
        "_persist_frontdoor_internal_request_artifact",
        lambda **_: {"request_id": "internal-request-budget"},
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        _ = kwargs
        return {"content": "[压缩摘要]"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:budget"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _frontdoor_actual_request_path="",
        _frontdoor_request_body_messages=[],
        _emit_state_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:budget", on_progress=None)
    )

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:budget", "model_refs": ["ceo_primary"]},
        runtime=runtime,
        request_messages=[
            {"role": "system", "content": "SYSTEM"},
            *[{"role": "assistant", "content": f"history-{index}"} for index in range(30)],
        ],
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.history_shrink_reason == "token_compression"
    assert result.diagnostics["recent_tail_token_budget"] == 2_500
    assert result.diagnostics["retained_recent_tail_count"] == 25
    assert result.diagnostics["compressed_history_message_count"] == 5


def _completed():
    async def _noop() -> None:
        return None

    return _noop()
