"""Regression tests for the contract / turn-only-note de-accumulation fix.

Covers the "single production-site contract, no stale note/contract in carried
history" invariants:
- (a) each request carries exactly one newest contract at the tail; zero stale
      contracts in the carried prefix (node + frontdoor).
- (b) at most one turn-only note (the current one); zero stale notes in the
      carried prefix.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from main.runtime.react_loop import ReActToolLoop
from main.runtime.turn_overlay import (
    build_turn_only_system_note_message,
    is_turn_only_system_note_message,
    strip_turn_only_system_note_messages,
)


def _note(text: str = "overlay") -> dict:
    return build_turn_only_system_note_message(text)


def _contract(payload: str = "payload-1") -> dict[str, str]:
    return {"role": "assistant", "content": f"## Runtime Tool Contract\n{payload}"}


def test_tool_contract_echo_helpers_require_canonical_kind_marker() -> None:
    from g3ku.runtime.frontdoor.tool_contract import (
        is_frontdoor_tool_contract_echo_text,
        strip_frontdoor_tool_contract_echo,
    )

    contract = "## Runtime Tool Contract\nkind: frontdoor_runtime_tool_contract\ncallable_tools: `exec`"
    assert is_frontdoor_tool_contract_echo_text(contract) is True
    assert strip_frontdoor_tool_contract_echo(contract) == ""
    assert strip_frontdoor_tool_contract_echo("answer\n\n" + contract) == "answer"
    assert is_frontdoor_tool_contract_echo_text("## Runtime Tool Contract\nordinary prose") is False


# ---------------------------------------------------------------------------
# shared note helpers
# ---------------------------------------------------------------------------

def test_build_turn_only_note_message_returns_none_for_blank() -> None:
    assert build_turn_only_system_note_message(None) is None
    assert build_turn_only_system_note_message("   ") is None


def test_build_turn_only_note_message_uses_shared_prefix() -> None:
    message = build_turn_only_system_note_message("hello")
    assert message is not None
    assert message["role"] == "user"
    assert message["content"] == "hello"
    assert is_turn_only_system_note_message(message) is True


def test_is_turn_only_note_detects_only_user_prefix_records() -> None:
    assert is_turn_only_system_note_message(_note()) is True
    # 用户消息以退役前缀开头也不再算注入：识别只认来源标记。
    assert is_turn_only_system_note_message({"role": "user", "content": "System note for this turn only:"}) is False
    # Multimodal content list must never be treated as a note.
    assert is_turn_only_system_note_message({"role": "user", "content": [{"type": "image"}]}) is False
    assert is_turn_only_system_note_message({"role": "assistant", "content": "System note for this turn only:\nx"}) is False
    assert is_turn_only_system_note_message({"role": "user", "content": "plain"}) is False
    assert is_turn_only_system_note_message(None) is False
    assert is_turn_only_system_note_message("not a dict") is False


def test_strip_turn_only_notes_keeps_everything_else() -> None:
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        _note("stale-1"),
        _note("stale-2"),
        {"role": "assistant", "content": "reply"},
    ]
    stripped = strip_turn_only_system_note_messages(messages)
    assert stripped == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "reply"},
    ]
    assert strip_turn_only_system_note_messages(None) == []


# ---------------------------------------------------------------------------
# node same-turn append-only merge
# ---------------------------------------------------------------------------

def test_node_same_turn_merge_drops_stale_note_and_contract_from_carried_prefix() -> None:
    previous_request_messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
        {"role": "tool", "tool_call_id": "call-1", "name": "content_open", "content": "ok"},
        _note("stale-note"),
        _contract("stale-contract"),
    ]
    current_model_messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
    ]
    pending_delta_messages = [
        {"role": "assistant", "content": "assistant-2"},
        {"role": "tool", "tool_call_id": "call-2", "name": "content_open", "content": "ok"},
    ]
    request_tail_messages = [
        _note("current-note"),
        _contract("current-contract"),
    ]
    merged = ReActToolLoop._same_turn_append_only_request_messages(
        previous_request_messages=previous_request_messages,
        current_model_messages=current_model_messages,
        pending_delta_messages=pending_delta_messages,
        request_tail_messages=request_tail_messages,
    )
    carved_prefix = merged[: len(current_model_messages) + len(pending_delta_messages)]
    assert all(not is_turn_only_system_note_message(item) for item in carved_prefix)
    assert all(str(item.get("content") or "").startswith("## Runtime Tool Contract") is False for item in carved_prefix)
    tail_contents = [str(item.get("content") or "") for item in merged]
    assert sum(1 for item in merged if is_turn_only_system_note_message(item)) == 1
    assert sum(1 for c in tail_contents if c.startswith("## Runtime Tool Contract")) == 1
    assert tail_contents[-2:] == ["current-note", "## Runtime Tool Contract\ncurrent-contract"]


def test_node_same_turn_merge_multiple_rounds_only_keep_latest_tail() -> None:
    base = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
    ]
    built = list(base)
    running_previous: list[dict[str, str]] | None = None
    for index in range(1, 4):
        delta = [
            {"role": "assistant", "content": f"assistant-{index}"},
            {"role": "tool", "tool_call_id": f"call-{index}", "name": "content_open", "content": "ok"},
        ]
        tail = [_note(f"note-{index}"), _contract(f"contract-{index}")]
        merged = ReActToolLoop._same_turn_append_only_request_messages(
            previous_request_messages=running_previous,
            current_model_messages=built,
            pending_delta_messages=delta,
            request_tail_messages=tail,
        )
        contents = [str(item.get("content") or "") for item in merged]
        assert sum(1 for item in merged if is_turn_only_system_note_message(item)) == 1
        assert sum(1 for c in contents if c.startswith("## Runtime Tool Contract")) == 1
        assert contents[-1] == f"## Runtime Tool Contract\ncontract-{index}"
        running_previous = [dict(item) for item in merged]
        built = list(merged)[: (len(built) + 2)]


# ---------------------------------------------------------------------------
# node fresh-turn seed adoption (scaffold + derived delta)
# ---------------------------------------------------------------------------

def _adopt(**kwargs):
    return ReActToolLoop._adopt_fresh_turn_seed_scaffold(**kwargs)


def test_node_fresh_turn_seed_drops_stale_note_and_contract() -> None:
    seed_records = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
        {"role": "tool", "tool_call_id": "call-1", "name": "content_open", "content": "ok"},
        _note("stale-seed-note"),
        _contract("stale-seed-contract"),
    ]
    stable_records = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
        {"role": "tool", "tool_call_id": "call-1", "name": "content_open", "content": "ok"},
    ]
    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=stable_records,
    )
    assert source == "scaffold_seed"
    assert derived_delta == []
    assert adopted is not None
    # 陈旧 note/contract 被剥离，seed 只保留真实转录前缀
    assert adopted == stable_records
    # 调用方组装 [*adopted, *delta, *tail] 后尾部恰好各一份当前 note/contract
    merged = [*adopted, *derived_delta, _note("current-note"), _contract("current-contract")]
    contents = [str(item.get("content") or "") for item in merged]
    assert sum(1 for item in merged if is_turn_only_system_note_message(item)) == 1
    assert sum(1 for c in contents if c.startswith("## Runtime Tool Contract")) == 1
    assert contents[-2:] == ["current-note", "## Runtime Tool Contract\ncurrent-contract"]


def test_adopt_seed_derives_delta_when_projection_diverges_mid_body() -> None:
    # U1：投影中段被阶段压缩块改写、尾部追加了新 notice——头探针通过、
    # 尾对齐以 seed 末条为锚找到覆盖点，投影超出部分成为显式 delta。
    seed_records = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
        {"role": "tool", "tool_call_id": "call-1", "name": "exec", "content": "full-tool-body"},
        {"role": "assistant", "content": "assistant-2"},
        {"role": "tool", "tool_call_id": "call-2", "name": "exec", "content": "latest-result"},
    ]
    notice = {"role": "user", "content": "child node:worker-1 completed"}
    stable_records = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "system", "content": "[STAGE_COMPACT_V1]\n{}"},
        {"role": "assistant", "content": "assistant-2"},
        {"role": "tool", "tool_call_id": "call-2", "name": "exec", "content": "latest-result"},
        notice,
    ]
    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=stable_records,
    )
    assert source == "scaffold_seed_with_delta"
    assert adopted == seed_records
    assert derived_delta == [notice]


def test_adopt_seed_flush_tail_yields_empty_delta() -> None:
    # U2：投影与 seed 尾齐平（无新内容）→ 空 delta。
    seed_records = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
    ]
    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=list(seed_records),
    )
    assert source == "scaffold_seed"
    assert adopted == seed_records
    assert derived_delta == []


def test_adopt_seed_covers_lagging_projection_prefix() -> None:
    # U2b：frame 投影滞后于 seed（崩溃在 artifact 落盘与帧更新之间）——
    # 尾锚点在投影里找不到，但投影整体是 seed 的归一化前缀 → 直接采用 seed。
    seed_records = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
        {"role": "tool", "tool_call_id": "call-1", "name": "exec", "content": "ok"},
    ]
    lagging_projection = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
    ]
    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=lagging_projection,
    )
    assert source == "scaffold_seed"
    assert adopted == seed_records
    assert derived_delta == []


def test_adopt_seed_fallback_sources() -> None:
    # U3：三类回退全部显式落 source，禁止静默。
    stable_records = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
    ]
    # system 首条每轮重渲（记忆基座/名册/日期）：头取当刻投影、尾取种子，不再整条回退。
    adopted, delta, source = _adopt(
        seed_request_messages=[
            {"role": "system", "content": "sys-v2"},
            {"role": "user", "content": "prompt"},
            {"role": "assistant", "content": "a"},
        ],
        stable_messages=stable_records,
    )
    assert source == "scaffold_seed_head_refreshed"
    assert adopted == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "a"},
    ]
    assert delta == []
    # 身份记录漂移：不是同一个节点同一条链，整条回退。
    adopted, delta, source = _adopt(
        seed_request_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "other-node-bootstrap"},
            {"role": "assistant", "content": "a"},
        ],
        stable_messages=stable_records,
    )
    assert adopted is None and delta == [] and source == "fallback_seed_prefix_drift"
    # legacy wire 形态（/responses 项无 role）：回灌会被 adapter 丢弃，整条回退。
    adopted, delta, source = _adopt(
        seed_request_messages=[
            {"content": "sys"},
            {"content": "prompt"},
            {"role": "assistant", "content": "a"},
        ],
        stable_messages=stable_records,
    )
    assert adopted is None and delta == [] and source == "fallback_seed_prefix_drift"
    # 投影尾部出现 seed 之外的新记录：头对（system+首条 user）作为兜底锚点命中，
    # 新记录作为显式 delta 入链（frame 滞后 + 新尾部内容的合法拼接）。
    adopted, delta, source = _adopt(
        seed_request_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "prompt"},
            {"role": "assistant", "content": "never-projected"},
        ],
        stable_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "prompt"},
            {"role": "user", "content": "divergent-tail"},
        ],
    )
    assert source == "scaffold_seed_with_delta"
    assert adopted == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "never-projected"},
    ]
    assert delta == [{"role": "user", "content": "divergent-tail"}]
    # 种子缺失/降级：按 node_runner 侧状态映射
    for seed_state, expected in (
        ("", "fallback_no_artifact"),
        ("no_artifact", "fallback_no_artifact"),
        ("unreadable", "fallback_seed_unreadable"),
        ("parse_fail", "fallback_seed_parse_fail"),
        ("degraded", "fallback_seed_degraded"),
        ("empty", "fallback_seed_empty"),
    ):
        adopted, delta, source = _adopt(
            seed_request_messages=[],
            stable_messages=stable_records,
            seed_state=seed_state,
        )
        assert adopted is None and delta == [] and source == expected
    # 派生 delta 超限：按 misaligned 回退
    long_stable = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        *[{"role": "user", "content": f"extra-{index}"} for index in range(10)],
    ]
    adopted, delta, source = _adopt(
        seed_request_messages=long_stable[:2],
        stable_messages=long_stable,
        max_derived_delta=4,
    )
    assert adopted is None and delta == [] and source == "fallback_seed_misaligned"


def test_adopt_seed_refreshes_head_and_keeps_compacted_tail() -> None:
    # U6：重启后 system 首条重渲（记忆基座/名册/日期），种子尾仍是压缩投影基线——
    # 头取当刻投影、尾取种子，delta 只收投影超出覆盖点的新记录；整条回退会把全量账本
    # 重新压一遍（实盘：3839 条 / 652 万字符 → 预估 1,908,132 token → 分片压缩）。
    seed_records = [
        {"role": "system", "content": "sys-old"},
        {"role": "user", "content": "bootstrap-json"},
        {"role": "assistant", "content": "summary-block"},
        {"role": "assistant", "content": "assistant-last"},
        {"role": "tool", "tool_call_id": "call-1", "name": "exec", "content": "latest-result"},
    ]
    stable_records = [
        {"role": "system", "content": "sys-new"},
        {"role": "user", "content": "bootstrap-json"},
        *[{"role": "user", "content": f"old-row-{index}"} for index in range(600)],
        {"role": "assistant", "content": "assistant-last"},
        {"role": "tool", "tool_call_id": "call-1", "name": "exec", "content": "latest-result"},
        {"role": "user", "content": "notice-after-restart"},
    ]

    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=stable_records,
    )

    assert source == "scaffold_seed_head_refreshed_with_delta"
    assert adopted is not None
    assert adopted[0] == {"role": "system", "content": "sys-new"}
    assert adopted[1] == {"role": "user", "content": "bootstrap-json"}
    assert adopted[2:] == seed_records[2:]
    assert derived_delta == [{"role": "user", "content": "notice-after-restart"}]


def test_adopt_seed_after_restart_keeps_the_request_small_at_realistic_scale() -> None:
    # U7：实盘边界条件的形状——投影是全量账本（3800+ 条），system 首条在重启后重渲，
    # 身份记录不变，种子尾在投影末段窗口内命中，投影只多出几条新记录。
    # 期望：头取当刻投影、尾取种子，请求停在种子量级；整条回退会把全量账本重新压一遍。
    identity = {"role": "user", "content": '{"task_id":"task:1","node_id":"node:1","node_kind":"execution"}'}
    seed_tail = [
        {"role": "assistant", "content": f"assistant-{index}"} for index in range(96)
    ] + [
        {"role": "assistant", "content": "assistant-last"},
        {"role": "tool", "tool_call_id": "call-last", "name": "exec", "content": "latest-result"},
    ]
    seed_records = [
        {"role": "system", "content": "sys-with-old-memory-base"},
        identity,
        *seed_tail,
    ]
    new_rows = [
        {"role": "user", "content": "notice-after-restart"},
        {"role": "assistant", "content": "assistant-after-restart"},
        {"role": "user", "content": "current-user-turn"},
    ]
    stable_records = [
        {"role": "system", "content": "sys-with-fresh-memory-base"},
        identity,
        *[{"role": "user", "content": f"old-row-{index}"} for index in range(3800)],
        *seed_tail,
        *new_rows,
    ]

    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=stable_records,
    )

    assert source == "scaffold_seed_head_refreshed_with_delta"
    assert adopted is not None
    assert adopted[0] == {"role": "system", "content": "sys-with-fresh-memory-base"}
    assert adopted[1] == identity
    assert adopted[2:] == seed_tail
    assert derived_delta == new_rows
    assembled = [*adopted, *derived_delta]
    assert len(assembled) == len(seed_records) + len(new_rows)
    assert sum(1 for item in assembled if item.get("role") == "system") == 1
    assert sum(1 for item in assembled if item.get("content") == identity["content"]) == 1


def test_adopt_seed_after_restart_falls_back_when_new_rows_exceed_the_delta_limit() -> None:
    # U8：同一边界的另一侧——投影在种子覆盖点之后堆了超过 max_derived_delta 条，
    # 采纳按 misaligned 显式回退，不静默拼一条对不上的链。
    identity = {"role": "user", "content": '{"task_id":"task:1","node_id":"node:1"}'}
    seed_tail = [{"role": "assistant", "content": f"assistant-{index}"} for index in range(40)]
    seed_records = [
        {"role": "system", "content": "sys-old"},
        identity,
        *seed_tail,
    ]
    stable_records = [
        {"role": "system", "content": "sys-new"},
        identity,
        *seed_tail,
        *[{"role": "user", "content": f"new-row-{index}"} for index in range(300)],
    ]

    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=stable_records,
    )

    assert adopted is None and derived_delta == [] and source == "fallback_seed_misaligned"


def test_adopt_seed_head_refresh_needs_an_identity_record_on_both_sides() -> None:
    # U9：头刷新只在两侧都带身份记录时成立；种子只有一条 system 时不许凭空补头。
    adopted, derived_delta, source = _adopt(
        seed_request_messages=[{"role": "system", "content": "sys-old"}],
        stable_messages=[
            {"role": "system", "content": "sys-new"},
            {"role": "user", "content": "bootstrap"},
        ],
    )

    assert adopted is None and derived_delta == [] and source == "fallback_seed_prefix_drift"


def test_adopt_seed_strips_trailing_image_overlay_record() -> None:
    # U4：上一 run 末轮带 content_open 图像 overlay（末条被改写为多模态块）——
    # adoption 先剥掉 overlay 尾迹再以真实末条对齐。
    from main.runtime.react_loop import _CONTENT_OPEN_IMAGE_CONTEXT_TEXT

    body = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
    ]
    overlay_record = {
        "role": "user",
        "content": [
            {"type": "text", "text": f"tail-note\n\n{_CONTENT_OPEN_IMAGE_CONTEXT_TEXT}"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ],
    }
    seed_records = [*body, overlay_record]
    stable_records = [*body, {"role": "user", "content": "notice-after-image"}]
    adopted, derived_delta, source = _adopt(
        seed_request_messages=seed_records,
        stable_messages=stable_records,
    )
    assert source == "scaffold_seed_with_delta"
    assert adopted == body
    assert derived_delta == [{"role": "user", "content": "notice-after-image"}]


def test_same_turn_append_only_with_source_labels() -> None:
    # U5：链成功 / delta 空 / 探针失败三种 source；旧包装返回值保持兼容。
    previous = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
        {"role": "assistant", "content": "assistant-1"},
    ]
    current = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "prompt"},
    ]
    delta = [{"role": "assistant", "content": "assistant-2"}]
    tail = [_contract("current-contract")]
    merged, source = ReActToolLoop._same_turn_append_only_request_messages_with_source(
        previous_request_messages=previous,
        current_model_messages=current,
        pending_delta_messages=delta,
        request_tail_messages=tail,
    )
    assert source == "same_turn_chain"
    assert merged == [*previous, *delta, *tail]
    assert ReActToolLoop._same_turn_append_only_request_messages(
        previous_request_messages=previous,
        current_model_messages=current,
        pending_delta_messages=delta,
        request_tail_messages=tail,
    ) == merged
    # delta 空 → 投影重组装（现形，不再静默）
    _, source = ReActToolLoop._same_turn_append_only_request_messages_with_source(
        previous_request_messages=previous,
        current_model_messages=current,
        pending_delta_messages=[],
        request_tail_messages=tail,
    )
    assert source == "same_turn_reassembled"
    # 前 2 条探针失败 → 投影重组装
    _, source = ReActToolLoop._same_turn_append_only_request_messages_with_source(
        previous_request_messages=[{"role": "system", "content": "sys-v2"}, *previous[1:]],
        current_model_messages=current,
        pending_delta_messages=delta,
        request_tail_messages=tail,
    )
    assert source == "same_turn_reassembled"


# ---------------------------------------------------------------------------
# frontdoor prompt contract tail
# ---------------------------------------------------------------------------

def _frontdoor_prompt_contract_module():
    from g3ku.runtime.frontdoor import prompt_cache_contract

    return prompt_cache_contract


def _contract_record() -> dict[str, str]:
    return {"role": "user", "content": json.dumps({"message_type": "frontdoor_runtime_tool_contract"}, ensure_ascii=False)}


def test_frontdoor_append_tail_cleans_stale_contract_from_body() -> None:
    from g3ku.runtime.frontdoor import prompt_cache_contract

    contract = _contract_record()
    result = prompt_cache_contract._with_dynamic_appendix_at_tail(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello"},
            dict(contract),
            _note("stale-note"),
            dict(contract),
        ],
        dynamic_appendix_messages=[dict(contract)],
    )
    assert result == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        dict(contract),
    ]
    assert result[-1] == contract
    assert result.count(contract) == 1


def test_frontdoor_live_contract_rewrite_only_moves_the_tail() -> None:
    """同一回合内契约改写不得顶掉正文前缀。

    候选/修复名单每跳都可能重写契约。契约锚在正文
    任何前序位置时，断言的是"上一条尾帧之前逐字节不变"——只有尾插能满足。
    """
    from g3ku.runtime.frontdoor import prompt_cache_contract
    from g3ku.runtime.frontdoor.tool_contract import build_frontdoor_tool_contract

    def contract_for(stage_id: str) -> dict[str, str]:
        return build_frontdoor_tool_contract(
            callable_tool_names=["exec", "silent"],
            candidate_tool_names=["web_fetch"] if stage_id == "stage-2" else [],
            candidate_skill_ids=[],
            contract_revision="exp:test",
        ).to_message()

    carried = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
    ]
    first = prompt_cache_contract._with_dynamic_appendix_at_tail(
        carried, dynamic_appendix_messages=[contract_for("stage-1")]
    )
    grown = [
        *carried,
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "exec", "arguments": "{}"}}]},
        {"role": "tool", "name": "exec", "tool_call_id": "c1", "content": "result one"},
    ]
    second = prompt_cache_contract._with_dynamic_appendix_at_tail(
        grown, dynamic_appendix_messages=[contract_for("stage-2")]
    )

    assert first[-1]["content"].startswith("## Runtime Tool Contract")
    assert second[-1]["content"].startswith("## Runtime Tool Contract")
    assert first[-1] != second[-1]  # 活状态确实改写了契约
    body_before_contract = [item for item in first if not item["content"].startswith("## Runtime Tool Contract")]
    assert second[: len(body_before_contract)] == body_before_contract
    assert len(second) == len(first) + 2


def test_frontdoor_prompt_contract_key_stable_with_dirty_live_base() -> None:
    from g3ku.runtime.frontdoor.prompt_cache_contract import build_frontdoor_prompt_contract

    contract = _contract_record()
    clean = build_frontdoor_prompt_contract(
        scope="ceo_frontdoor",
        provider_model="openai:gpt-test",
        stable_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello"},
        ],
        dynamic_appendix_messages=[dict(contract)],
        live_request_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello"},
        ],
        tool_schemas=[],
        cache_family_revision="frontdoor:v1",
    )
    dirty = build_frontdoor_prompt_contract(
        scope="ceo_frontdoor",
        provider_model="openai:gpt-test",
        stable_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello"},
        ],
        dynamic_appendix_messages=[dict(contract)],
        live_request_messages=[
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hello"},
            dict(contract),
            _note("stale-note"),
            dict(contract),
        ],
        tool_schemas=[],
        cache_family_revision="frontdoor:v1",
    )
    assert clean.prompt_cache_key == dirty.prompt_cache_key
    assert list(clean.request_messages) == list(dirty.request_messages) == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        dict(contract),
    ]

# ---------------------------------------------------------------------------
# frontdoor fresh-turn seed: previous actual request that carried a note
# ---------------------------------------------------------------------------

def test_frontdoor_fresh_turn_seed_with_stale_note_keeps_real_prefix() -> None:
    from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner

    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace(main_task_service=None))
    # session carries inline history, not a file
    attempt = SimpleNamespace(
        _frontdoor_previous_actual_request_path="",
        _frontdoor_previous_actual_request_history=[
            {"path": "artifact:irrelevant", "turn_id": "turn-1"}
        ],
        _load_frontdoor_actual_request_payload=lambda **_: {
            "request_messages": [
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old retrieved"},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "call-1", "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }]},
                {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-1", "content": '{"status":"success"}'},
                _note("stale-seed-note"),
                _contract("stale-seed-contract"),
            ]
        },
    )
    previous_record = SimpleNamespace(
        get=lambda key, default=None: {
            "request_messages": [
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old retrieved"},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "call-1", "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }]},
                {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-1", "content": '{"status":"success"}'},
                _note("stale-seed-note"),
                _contract("stale-seed-contract"),
            ]
        }.get(key, default)
    )
    import g3ku.runtime.frontdoor._ceo_runtime_ops as ceo_runtime_ops

    def _fake_previous_actual_request_record(session):
        _ = session
        return previous_record

    original = ceo_runtime_ops.CeoFrontDoorRuntimeOps._frontdoor_previous_actual_request_record
    ceo_runtime_ops.CeoFrontDoorRuntimeOps._frontdoor_previous_actual_request_record = (
        staticmethod(lambda session: previous_record)
    )
    try:
        scaffold = runner._fresh_turn_live_request_messages_from_previous_actual_request(
            session=attempt,
            stable_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old retrieved"},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "call-1", "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }]},
                {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-1", "content": '{"status":"success"}'},
                {"role": "assistant", "content": "final answer"},
            ],
            live_request_messages=[
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "old question"},
                {"role": "assistant", "content": "old retrieved"},
                {"role": "assistant", "content": "", "tool_calls": [{
                    "id": "call-1", "type": "function",
                    "function": {"name": "filesystem_stat", "arguments": "{}"},
                }]},
                {"role": "tool", "name": "filesystem_stat", "tool_call_id": "call-1", "content": '{"status":"success"}'},
                {"role": "assistant", "content": "final answer"},
                {"role": "user", "content": "next user"},
            ],
        )
    finally:
        ceo_runtime_ops.CeoFrontDoorRuntimeOps._frontdoor_previous_actual_request_record = original

    contents = [str(item.get("content") or "") for item in scaffold]
    assert any(c == "old retrieved" for c in contents)
    assert any(c == '{"status":"success"}' for c in contents)
    assert any(c == "next user" for c in contents)
    # stale note/contract must not survive the seed
    assert sum(1 for item in scaffold if is_turn_only_system_note_message(item)) == 0
    assert sum(1 for c in contents if c.startswith("## Runtime Tool Contract")) == 0
