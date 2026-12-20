"""压缩跳不得抹掉采纳结论：覆盖前的 `request_seed_source` 要跟着逐跳记录与请求工件走。

节点在预检压缩那一跳会把 `request_seed_source` 写成 `same_turn_token_compacted`，
"重启后第一跳被哪道门拒"因此在账本里查不出来。这两份载荷各自留一格覆盖前的来源。
"""

from __future__ import annotations

from types import SimpleNamespace

from main.monitoring.log_service import TaskLogService


def _usage_stub():
    return SimpleNamespace(model_dump=lambda mode=None: {})


def test_actual_request_artifact_payload_keeps_the_pre_compaction_seed_source() -> None:
    payload = TaskLogService._actual_request_artifact_payload(
        task_id="task:1",
        node_id="node:1",
        call_index=7,
        created_at="2026-12-20T22:00:00+08:00",
        model_messages=[{"role": "system", "content": "sys"}],
        request_messages=[{"role": "system", "content": "sys"}],
        prompt_cache_key="key",
        request_message_count=1,
        request_message_chars=3,
        request_seed_source="same_turn_token_compacted",
        request_seed_source_before_compaction="fallback_seed_misaligned",
    )

    assert payload is not None
    assert payload["request_seed_source"] == "same_turn_token_compacted"
    assert payload["request_seed_source_before_compaction"] == "fallback_seed_misaligned"


def test_model_call_payload_keeps_the_pre_compaction_seed_source() -> None:
    payload = TaskLogService._model_call_payload(
        task_id="task:1",
        node_id="node:1",
        call_index=7,
        model_messages=[{"role": "system", "content": "sys"}],
        request_messages=[{"role": "system", "content": "sys"}],
        prompt_cache_key="key",
        tool_calls=[],
        delta_usage=_usage_stub(),
        delta_usage_by_model=[],
        request_message_count=1,
        request_message_chars=3,
        request_seed_source="same_turn_token_compacted",
        request_seed_source_before_compaction="scaffold_seed_head_refreshed_with_delta",
    )

    assert payload["request_seed_source"] == "same_turn_token_compacted"
    assert payload["request_seed_source_before_compaction"] == "scaffold_seed_head_refreshed_with_delta"


def test_pre_compaction_seed_source_defaults_to_empty() -> None:
    payload = TaskLogService._model_call_payload(
        task_id="task:1",
        node_id="node:1",
        call_index=1,
        model_messages=[{"role": "system", "content": "sys"}],
        request_messages=[{"role": "system", "content": "sys"}],
        prompt_cache_key="",
        tool_calls=[],
        delta_usage=_usage_stub(),
        delta_usage_by_model=[],
        request_message_count=1,
        request_message_chars=3,
        request_seed_source="same_turn_chain",
    )

    assert payload["request_seed_source_before_compaction"] == ""


def test_unservable_failure_names_the_pre_compaction_seed_source() -> None:
    from main.runtime.react_loop import ReActToolLoop

    exc = SimpleNamespace(
        reason="no_candidate",
        required_window_tokens=1930434,
        largest_candidate_window_tokens=800000,
    )

    result = ReActToolLoop._node_turn_unservable_failure(
        exc=exc,
        diagnostics={
            "estimated_total_tokens": 1930434,
            "request_seed_source_before_compaction": "fallback_seed_misaligned",
        },
    )

    assert "采纳来源=fallback_seed_misaligned" in str(result.blocking_reason)


def test_unservable_failure_stays_quiet_without_a_seed_source() -> None:
    from main.runtime.react_loop import ReActToolLoop

    exc = SimpleNamespace(
        reason="no_candidate",
        required_window_tokens=10,
        largest_candidate_window_tokens=5,
    )

    result = ReActToolLoop._node_turn_unservable_failure(exc=exc, diagnostics={})

    assert "采纳来源=" not in str(result.blocking_reason)
