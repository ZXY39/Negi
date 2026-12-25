"""frontdoor token 压缩回归：append-only 形态、空响应重试、分块压缩。"""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from g3ku.runtime.chunk_compression_plan import output_headroom_tokens
from g3ku.runtime.frontdoor import _ceo_runtime_ops as ceo_runtime_ops
from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner
from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps
from g3ku.runtime.frontdoor.state_models import CeoRuntimeContext
from main.runtime.turn_overlay import is_turn_only_system_note_message


def _is_chunk_request(messages: list[dict[str, object]]) -> bool:
    """块请求按形状认：首位是压缩 system，块内是真实角色行，末位写明 `第 i/x 块`。

    单发的末位也带【上下文压缩指令】，但它的首位是会话自己的 system（不是压缩
    system），正文写的是"完整历史"而不是块号——两者必须能分开判，否则估算桩会把
    块请求当单发读数。
    """
    if not messages:
        return False
    first = str((messages[0] or {}).get("content") or "")
    last = str((messages[-1] or {}).get("content") or "")
    return (
        first == ceo_runtime_ops._FRONTDOOR_TOKEN_COMPRESSION_SYSTEM_PROMPT
        and last.startswith("【上下文压缩指令】")
        and bool(re.search(r"第 \d+/\d+ 块", last))
    )


def _chunk_index_of(messages: list[dict[str, object]]) -> int:
    match = re.search(r"第 (\d+)/\d+ 块", str((messages[-1] or {}).get("content") or ""))
    return int(match.group(1)) if match else 0


def _build_runner(monkeypatch: pytest.MonkeyPatch, *, context_window_tokens: int = 100_000):
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "ceo_primary",
            "provider_model": "openai:gpt-5.2",
            "context_window_tokens": context_window_tokens,
        },
        raising=False,
    )
    monkeypatch.setattr(
        runner,
        "_build_frontdoor_provider_request_body_preview",
        lambda **_: {},
        raising=False,
    )
    monkeypatch.setattr(runner, "_persist_frontdoor_internal_request_artifact", lambda **_: {}, raising=False)

    async def _emit(**_kwargs):
        return None

    monkeypatch.setattr(runner, "_emit_frontdoor_runtime_snapshot", _emit, raising=False)
    monkeypatch.setattr(runner, "_refresh_runtime_config_for_retry_invalidation", lambda: False, raising=False)
    monkeypatch.setattr(runner, "_resolve_ceo_model_refs_for_session", lambda *_a, **_k: [], raising=False)
    monkeypatch.setattr(runner, "_model_response_usage", lambda _message: {}, raising=False)
    # 重试判据取自模型绑定（`retry_on` 决定要不要重烧、`retry_count` 决定几轮；读不到绑定
    # 就是 0 轮＝一发都不重烧）。测试里没有真配置：固定成"默认关键词表 + 2 轮"，好让重烧
    # 这条通道真的被走到，同时不把用例拖长。判据本身的解析另有单独用例。
    monkeypatch.setattr(
        runner,
        "_frontdoor_compression_retry_policy",
        lambda _refs: (["network", "429"], 2),
        raising=False,
    )
    # 尾部预算按发送窗口比例算（`2f53c276a` 起的合同，形状由 `test_compaction_tail_budget.py`
    # 单独钉住）。这里的夹具历史很小，按真实预算会整段落进"最近尾部"、没有可压缩内容；
    # 本文件测的是压缩请求本身（append-only、重试、输出预算），把预算钉成 0 让非 system
    # 行全部成为可压缩历史。
    monkeypatch.setattr(ceo_runtime_ops, "compaction_tail_token_budget", lambda *a, **k: 0, raising=False)

    async def _fast_sleep(_seconds):
        return None

    monkeypatch.setattr(ceo_runtime_ops.asyncio, "sleep", _fast_sleep)
    return runner


def _build_runtime():
    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        _compression_state={},
    )
    return SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )


def _request_messages():
    return [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "older-1"},
        {"role": "assistant", "content": "older-2"},
        {"role": "user", "content": "older-3"},
        {"role": "assistant", "content": "older-4"},
        {"role": "user", "content": "recent-1"},
        {"role": "assistant", "content": "recent-2"},
        {"role": "user", "content": "recent-3"},
        {"role": "assistant", "content": "recent-4"},
    ]


@pytest.mark.asyncio
async def test_frontdoor_compression_request_is_append_only_with_trailing_instruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _build_runner(monkeypatch)
    captured: list[list[dict[str, object]]] = []

    async def _call_model_with_tools(**kwargs):
        captured.append(list(kwargs.get("messages") or []))
        return {"content": "压缩后的摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(
        runner,
        "_estimate_frontdoor_send_total_tokens",
        lambda **kwargs: 10_000,
        raising=False,
    )

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_request_messages(),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert len(captured) == 1
    messages = captured[0]
    contents = [str(item.get("content") or "") for item in messages]
    # append-only：不再有整段历史 JSON 巨包
    assert not any("frontdoor_token_compression" in content for content in contents)
    assert not any('"older_history_messages"' in content for content in contents)
    # 前缀 = 原系统提示 + 较早历史（原位、原样），末尾是指令
    assert contents[0] == "SYSTEM"
    assert contents[1:5] == ["older-1", "older-2", "older-3", "older-4"]
    assert str(messages[-1].get("role") or "") == "user"
    assert "【上下文压缩指令】" in contents[-1]
    assert result.history_shrink_reason == "token_compression"
    assert result.diagnostics["mode"] == "llm"
    # 重写后请求体：系统前缀 + 压缩块 + 尾部 + 契约
    rewritten = result.request_messages
    assert str(rewritten[0].get("content") or "") == "SYSTEM"
    assert "[TOKEN_COMPACT_V2]" in str(rewritten[1].get("content") or "")
    assert [str(item.get("content") or "") for item in rewritten[2:6]] == [
        "recent-1",
        "recent-2",
        "recent-3",
        "recent-4",
    ]


@pytest.mark.asyncio
async def test_frontdoor_shortfall_rebuilds_turn_only_note_from_compressed_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _build_runner(monkeypatch)

    async def _call_model_with_tools(**_kwargs):
        return {"content": "压缩后的摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **_: 10_000)
    state = {
        "session_key": "web:shared",
        "iteration": 0,
        "tool_names": ["memory_note", "memory_search"],
        "provider_tool_names": ["memory_note", "memory_search"],
    }
    messages = _request_messages()
    snapshot = {"role": "assistant", "content": "## 长期记忆\n## 归并记忆\n- 260101 关键词"}
    messages.insert(1, snapshot)
    initial_overlay = ceo_runtime_ops._turn_only_overlay_with_memory_note(state, messages)
    assert "用memory_search工具搜索" in initial_overlay

    result = await runner._run_frontdoor_llm_token_compression(
        state=state,
        runtime=_build_runtime(),
        request_messages=runner._apply_turn_overlay(messages, overlay_text=initial_overlay),
        model_refs=["ceo_primary"],
        tool_schemas=[],
        compression_source="window_shortfall",
    )

    assert result.history_shrink_reason == "token_compression"
    assert snapshot not in result.request_messages
    notes = [message for message in result.request_messages if is_turn_only_system_note_message(message)]
    assert len(notes) == 1
    assert notes[0] == result.request_messages[-1]
    assert "用memory_search工具搜索" not in notes[0]["content"]
    assert "**必须**读取相关note" in notes[0]["content"]


@pytest.mark.asyncio
async def test_frontdoor_compression_retries_empty_response_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _build_runner(monkeypatch)
    calls: list[int] = []

    async def _call_model_with_tools(**kwargs):
        calls.append(len(calls))
        if len(calls) == 1:
            return {"content": ""}
        return {"content": "第二次尝试得到的摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)

    async def _fast_sleep(_seconds):
        return None

    monkeypatch.setattr(ceo_runtime_ops.asyncio, "sleep", _fast_sleep)

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_request_messages(),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert len(calls) == 2
    assert "第二次尝试得到的摘要" in str(result.request_messages[1].get("content") or "")
    assert result.history_shrink_reason == "token_compression"


@pytest.mark.asyncio
async def test_frontdoor_compression_empty_retry_respects_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _build_runner(monkeypatch)
    cancel_state = {"cancelled": False}

    async def _call_model_with_tools(**kwargs):
        cancel_state["cancelled"] = True
        return {"content": ""}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)

    runtime = _build_runtime()
    runtime.context.session._active_cancel_token = SimpleNamespace(
        is_cancelled=lambda: cancel_state["cancelled"]
    )

    with pytest.raises(asyncio.CancelledError):
        await runner._run_frontdoor_llm_token_compression(
            state={"session_key": "web:shared", "prompt_cache_key": ""},
            runtime=runtime,
            request_messages=_request_messages(),
            model_refs=["ceo_primary"],
            tool_schemas=[],
        )


@pytest.mark.asyncio
async def test_frontdoor_compression_chunks_when_single_shot_exceeds_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = _build_runner(monkeypatch, context_window_tokens=2_000)
    captured: list[list[dict[str, object]]] = []
    snapshots: list[dict[str, object]] = []

    async def _capture_snapshot(*, state=None, **_kwargs):
        snapshots.append(dict((state or {}).get("compression_state") or {}))

    monkeypatch.setattr(runner, "_emit_frontdoor_runtime_snapshot", _capture_snapshot, raising=False)

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        captured.append(messages)
        rendered = json.dumps(messages, ensure_ascii=False, default=str)
        if "frontdoor_token_compression_merge" in rendered:
            return {"content": "归并后的总摘要"}
        if _is_chunk_request(messages):
            return {"content": f"块摘要{_chunk_index_of(messages)}"}
        return {"content": "归并后的总摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    def _instance_estimate(**kwargs):
        rendered = json.dumps(list(kwargs.get("request_messages") or []), ensure_ascii=False, default=str)
        if "【上下文压缩指令】" in rendered:
            return 2_100  # 单发压缩请求超窗 → 分块
        return 100  # 压缩后重写估算收敛

    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", _instance_estimate, raising=False)

    def _module_estimate(provider_request_body=None, request_messages=None, tool_schemas=None):
        messages = list(request_messages or [])
        rendered = json.dumps(messages, ensure_ascii=False, default=str)
        if "frontdoor_token_compression_merge" in rendered:
            return 100
        if _is_chunk_request(messages):
            return 100
        if len(messages) == 1 and str((messages[0] or {}).get("role") or "") == "assistant":
            text = str((messages[0] or {}).get("content") or "")
            if text.startswith("[分块摘要"):
                # 归并判据只看"拼接后的摘要本身超容量"：按内容形态识别这一读，
                # 否则某个只含一条 assistant 的原子组会被一起顶大。
                return 100_000
            return 300
        if "【上下文压缩指令】" in rendered:
            # 与"每条历史 300"同一口径：信封（前缀 + 指令）900 + 4 条历史 = 2100，
            # 落在 2000 窗口之外 ⇒ 必须分块。单发读数与组成它的历史读数必须由同一
            # 估算器给出，否则规划器算出的信封是假的（容量直接非正 ⇒ 整次压缩不跑）。
            return 900 + 300 * max(0, len(messages) - 2)
        return len(messages) * 300  # 按装载量给读数（原子组各 1 条 ⇒ 300 tok）

    monkeypatch.setattr(ceo_runtime_ops, "_estimate_frontdoor_provider_request_tokens", _module_estimate)

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_request_messages(),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    chunk_calls = [messages for messages in captured if _is_chunk_request(messages)]
    merge_calls = [
        messages
        for messages in captured
        if any("frontdoor_token_compression_merge" in str(item.get("content") or "") for item in messages)
    ]
    assert len(chunk_calls) >= 2
    assert len(merge_calls) == 1
    # 块的形状与单发同形：压缩 system 在首位，块内历史按真实角色逐条发，
    # 末尾才是那条 user 压缩指令；整段历史不再被打包成一个 user JSON。
    sample_chunk = chunk_calls[0]
    history_rows = sample_chunk[1:-1]
    assert str(sample_chunk[0].get("content") or "") == ceo_runtime_ops._FRONTDOOR_TOKEN_COMPRESSION_SYSTEM_PROMPT
    assert str((sample_chunk[-1] or {}).get("role") or "") == "user"
    assert history_rows, "块内必须带上这段历史的真实角色行"
    assert {str(item.get("role") or "") for item in history_rows} <= {"user", "assistant"}
    assert all(
        str(item.get("content") or "").startswith("o") for item in history_rows
    ), "块内正文就是历史行本身（超容量时允许被收成头尾两段）"
    assert not any(
        '"history_messages"' in str(item.get("content") or "") for item in sample_chunk
    ), "历史不得再打包成 JSON 大包"
    assert result.diagnostics["mode"] == "llm_chunked"
    planned_chunks = int(result.diagnostics["chunk_count"])
    assert planned_chunks == len(chunk_calls)
    assert result.diagnostics["merge_pass_applied"] is True
    assert "归并后的总摘要" in str(result.request_messages[1].get("content") or "")
    # 前端「上下文分块压缩中（i/x）」的契约：状态帧带结构化块号，文案按块号现算。
    chunk_states = [
        item
        for item in snapshots
        if str(item.get("status") or "") == "running"
        and int(item.get("chunk_count") or 0) == planned_chunks
        and str(item.get("phase") or "") != "merge"
    ]
    assert {int(item.get("chunk_index") or 0) for item in chunk_states} == set(range(1, planned_chunks + 1))
    assert all(
        str(item.get("text") or "") == f"上下文分块压缩中（{int(item['chunk_index'])}/{planned_chunks}）"
        for item in chunk_states
    )
    merge_states = [item for item in snapshots if str(item.get("phase") or "") == "merge"]
    assert merge_states, snapshots
    assert str(merge_states[0].get("text") or "") == "上下文分块压缩中（归并摘要）"
    assert int(merge_states[0].get("chunk_count") or 0) == planned_chunks


def _history_body(groups: int) -> list[dict[str, object]]:
    """system + `groups + 4` 条单消息历史（尾部固定留 4 条，与生产同一保留数）。"""
    messages: list[dict[str, object]] = [{"role": "system", "content": "SYSTEM"}]
    for index in range(groups + 4):
        role = "user" if index % 2 == 0 else "assistant"
        messages.append({"role": role, "content": f"h{index}"})
    return messages


@pytest.mark.asyncio
async def test_frontdoor_overflow_defers_the_tail_and_keeps_it_in_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """30 块装不下两轮（12+12）时，压不完的原始历史必须还在这份请求体里。

    旧处置是抛 `frontdoor_context_window_exceeded` 打死这一跳。现在第一轮 12 块、第二轮
    12 块，剩下 6 组原样留在摘要块之后：静默删掉它们才是真的丢内容。
    """
    runner = _build_runner(monkeypatch, context_window_tokens=4_000)
    captured: list[list[dict[str, object]]] = []

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        captured.append(messages)
        rendered = json.dumps(messages, ensure_ascii=False, default=str)
        if "frontdoor_token_compression_merge" in rendered:
            return {"content": "归并后的总摘要"}
        if _is_chunk_request(messages):
            return {"content": f"块摘要{_chunk_index_of(messages)}"}
        return {"content": "块摘要0"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 1_000, raising=False)

    def _module_estimate(provider_request_body=None, request_messages=None, tool_schemas=None):
        messages = list(request_messages or [])
        rendered = json.dumps(messages, ensure_ascii=False, default=str)
        if _is_chunk_request(messages):
            return 900
        if "【上下文压缩指令】" in rendered:
            loaded = sum(1 for item in messages if str(item.get("content") or "").startswith("h"))
            return 900 + 2100 * loaded
        if "frontdoor_token_compression_merge" in rendered:
            return 100
        if len(messages) == 1 and str((messages[0] or {}).get("content") or "").startswith("[分块摘要"):
            return 100_000  # 逼出一次归并，顺带证明归并不会吞掉"仍有原文在场"那行
        return 2100

    monkeypatch.setattr(ceo_runtime_ops, "_estimate_frontdoor_provider_request_tokens", _module_estimate)

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_history_body(30),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    diagnostics = result.diagnostics
    assert diagnostics.get("applied") is True, diagnostics
    assert diagnostics.get("mode") == "llm_chunked"
    assert int(diagnostics.get("chunk_count") or 0) == 30
    assert int(diagnostics.get("compression_pass_rounds") or 0) == 2
    assert len(captured) == 24 + 1, f'两轮各 12 块再加一次归并：{len(captured)}'
    assert int(diagnostics.get("deferred_message_count") or 0) == 6
    contents = [str(item.get("content") or "") for item in result.request_messages]
    assert "h0" not in contents, '压中的组必须真的不再在场'
    assert "h24" in contents and "h29" in contents, f'压不完的原样留在请求里：{contents[-12:]}'
    assert "归并后的总摘要" in contents[1]
    assert "下一跳按那时的窗口继续压缩" in contents[1]


@pytest.mark.asyncio
async def test_frontdoor_failed_chunk_discards_all_summaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 3 块没拿到摘要：all-or-nothing，前 2 块摘要也不交付，原请求体整体保留。

    失败块号与 provider 原话回给调用方；发送层按当前成员压缩失败跳过并 fallback。
    """
    runner = _build_runner(monkeypatch, context_window_tokens=4_000)
    captured: list[list[dict[str, object]]] = []

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        if _is_chunk_request(messages):
            captured.append(messages)
            # 按块号判失败，不按调用次数：helper 自己会重试，次数会漂。
            chunk_index = _chunk_index_of(messages)
            if chunk_index == 3:
                return {"content": "", "error_text": "HTTP 429: token plan entitlement exhausted"}
            return {"content": f"块摘要{chunk_index}"}
        captured.append(messages)
        return {"content": "归并后的总摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 1_000, raising=False)

    def _module_estimate(provider_request_body=None, request_messages=None, tool_schemas=None):
        messages = list(request_messages or [])
        rendered = json.dumps(messages, ensure_ascii=False, default=str)
        if _is_chunk_request(messages):
            return 100
        if "【上下文压缩指令】" in rendered:
            loaded = sum(1 for item in messages if str(item.get("content") or "").startswith("h"))
            return 900 + 2100 * loaded
        if "frontdoor_token_compression_merge" in rendered:
            return 100
        if len(messages) == 1 and str((messages[0] or {}).get("content") or "").startswith("[分块摘要"):
            return 300
        return 2100

    monkeypatch.setattr(ceo_runtime_ops, "_estimate_frontdoor_provider_request_tokens", _module_estimate)

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_history_body(8),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    diagnostics = result.diagnostics
    assert diagnostics.get("applied") is False, diagnostics
    assert diagnostics.get("failure_kind") == "compression"
    assert int(diagnostics.get("chunk_count") or 0) == 8
    assert int(diagnostics.get("chunk_failed_count") or 0) == 1
    assert int(diagnostics.get("chunk_committed_count") or 0) == 0
    assert int(diagnostics.get("deferred_message_count") or 0) == 0
    failure_text = str(diagnostics.get("compression_pass_failed") or "")
    assert "chunk 3/8" in failure_text
    assert "HTTP 429" in failure_text
    assert result.request_messages == _history_body(8), "失败时原请求体整体保留，不交付前缀摘要"


@pytest.mark.asyncio
async def test_frontdoor_append_only_request_under_window_stays_single_when_span_clamp_is_tight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实测跨度把**块容量**夹小时，不许把装得下的 append-only 单发切成多块。

    单发请求的前缀与刚被同一颗模型成功接受的那次发送字节一致，前缀缓存真实命中；块是
    重打包的新形状，才需要被实测跨度夹一刀。混用会把每个正常会话一进压缩就切成多块，
    正好毁掉 append-only 那条修复。
    """
    runner = _build_runner(monkeypatch, context_window_tokens=4_000)
    captured: list[list[dict[str, object]]] = []

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        captured.append(messages)
        return {"content": "压缩后的摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 1_000, raising=False)
    monkeypatch.setattr(runner, "_frontdoor_observed_request_span_tokens", lambda _state: 1_500, raising=False)

    def _module_estimate(provider_request_body=None, request_messages=None, tool_schemas=None):
        messages = list(request_messages or [])
        rendered = json.dumps(messages, ensure_ascii=False, default=str)
        if "【上下文压缩指令】" in rendered:
            loaded = sum(1 for item in messages if str(item.get("content") or "").startswith("h"))
            return 900 + 900 * loaded
        return 900

    monkeypatch.setattr(ceo_runtime_ops, "_estimate_frontdoor_provider_request_tokens", _module_estimate)

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_history_body(2),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert len(captured) == 1
    assert not _is_chunk_request(captured[0])
    # 单发仍是 append-only：首位是会话自己的 system（不是压缩 system），末尾才是指令。
    assert str((captured[0][0] or {}).get("content") or "") == "SYSTEM"
    assert str((captured[0][-1] or {}).get("content") or "").startswith("【上下文压缩指令】")
    assert "第 " not in str((captured[0][-1] or {}).get("content") or "")
    assert result.diagnostics.get("mode") == "llm"
    assert int(result.diagnostics.get("capacity_tokens") or 0) == int(1_500 * 0.9)


def test_frontdoor_planner_refuses_only_when_capacity_is_non_positive() -> None:
    """窗口连压缩请求的信封都装不下：规划器交回拒因，这一 pass 一次都不发。"""
    from g3ku.runtime.chunk_compression_plan import (
        COMPRESSION_MODE_NONE,
        REFUSAL_CAPACITY_NON_POSITIVE,
    )

    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    planned = runner._frontdoor_plan_token_compression_pass(
        grouped_history=[([{"role": "user", "content": "x"}], 1_000)],
        single_shot_request_tokens=9_000,
        context_window_tokens=4_000,
        observed_span_tokens=0,
    )

    assert planned.mode == COMPRESSION_MODE_NONE
    assert planned.refusal is not None
    assert planned.refusal.kind == REFUSAL_CAPACITY_NON_POSITIVE


def test_iter_compaction_atomic_groups_keeps_tool_call_runs_indivisible() -> None:
    from g3ku.runtime.tool_history import iter_compaction_atomic_groups

    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call:1"}]},
        {"role": "tool", "tool_call_id": "call:1", "content": "r1"},
        {"role": "tool", "tool_call_id": "call:1", "content": "r2"},
        {"role": "assistant", "content": "done"},
        {"role": "tool", "tool_call_id": "orphan", "content": "orphan-result"},
    ]
    groups = iter_compaction_atomic_groups(messages)
    assert [len(group) for group in groups] == [1, 3, 1, 1]
    assert groups[1][0]["role"] == "assistant"
    assert [item.get("role") for item in groups[1]] == ["assistant", "tool", "tool"]


@pytest.mark.asyncio
async def test_frontdoor_compression_aborts_and_keeps_body_when_helper_yields_no_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """helper 没拿到摘要就放弃这一 pass：原请求体照发，绝不拿空产物去替换历史。

    这里喂的是**没有任何失败签名**的空包：`retry_on` 无从命中，所以它按绑定的重试次数
    （测试里固定 2 轮）重烧后放弃，而不是把一次空包升级成一条拒因。
    """
    runner = _build_runner(monkeypatch)
    calls: list[int] = []

    async def _empty(*_args, **_kwargs):
        calls.append(len(calls))
        return {"content": ""}

    monkeypatch.setattr(runner, "_call_model_with_tools", _empty)
    monkeypatch.setattr(
        runner,
        "_estimate_frontdoor_send_total_tokens",
        lambda **kwargs: 10_000,
        raising=False,
    )
    original = _request_messages()

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=[dict(item) for item in original],
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.diagnostics.get("applied") is False, result.diagnostics
    assert [dict(item) for item in result.request_messages] == original
    assert result.history_shrink_reason == ""
    assert "no summary" in str(result.diagnostics.get("compression_pass_failed") or "")
    assert len(calls) == 2, f"重烧轮数取自绑定的重试次数：{len(calls)}"


@pytest.mark.asyncio
async def test_frontdoor_compression_reasks_once_when_helper_reasons_without_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """「只想不写」不是压缩失败：引用刚那段思考再问一次，第二发拿到正文就收口。

    实盘（2026-12-05 11:24:59，deepseek-flash）：1650 段增量里 1648 段是 reasoning_delta、
    0 段 text_delta、finish_reason=stop ⇒ helper 交回空正文；旧逻辑把空正文当"没拿到摘要"，
    绑定 retry_count=0 时一次都不重问就放弃这次压缩。
    """
    runner = _build_runner(monkeypatch)
    captured: list[list[dict[str, object]]] = []

    async def _call_model_with_tools(**kwargs):
        captured.append([dict(item) for item in list(kwargs.get("messages") or [])])
        if len(captured) == 1:
            return {"content": "", "reasoning_content": "先想一遍历史里发生过什么"}
        return {"content": "第二次尝试得到的摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_request_messages(),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert len(captured) == 2
    assert str(captured[1][-1].get("role") or "") == "user"
    repair = str(captured[1][-1].get("content") or "")
    assert "只输出了内部推理" in repair
    assert "先想一遍历史里发生过什么" in repair
    assert result.history_shrink_reason == "token_compression"
    assert "第二次尝试得到的摘要" in str(result.request_messages[1].get("content") or "")


@pytest.mark.asyncio
async def test_frontdoor_compression_reasks_reasoning_only_at_most_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """补写摘要只问一次：第二次仍是只想不写，就退回空包重烧/放弃，不无限追问。"""
    runner = _build_runner(monkeypatch)
    calls: list[int] = []

    async def _reasoning_only(**kwargs):
        calls.append(len(calls))
        return {"content": "", "reasoning_content": "又在想"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _reasoning_only)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)
    original = _request_messages()

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=[dict(item) for item in original],
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    # 1 发首问 + 1 发补写 + 绑定的 2 轮空包重烧（测试里固定 2 轮）。
    assert len(calls) == 3
    assert result.diagnostics.get("applied") is False, result.diagnostics
    assert [dict(item) for item in result.request_messages] == original


class _RecordingCompressionSession(SimpleNamespace):
    def __init__(self, *, turn_id: str = "turn-9ef") -> None:
        super().__init__(
            state=SimpleNamespace(session_key="web:shared"),
            _compression_state={},
            _active_turn_id=turn_id,
        )
        self.staged: list[tuple[str, str]] = []

    async def stage_context_compression_failure_marker(
        self,
        *,
        turn_id: str,
        error_text: str = "",
    ) -> bool:
        self.staged.append((str(turn_id), str(error_text)))
        return True


def _runtime_with_session(session: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )


@pytest.mark.asyncio
async def test_frontdoor_compression_failure_stages_a_durable_marker_for_auto_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检车道（自动压缩）放弃这一 pass 时把失败线交给会话记账，别再只活在 DOM 里。

    过去的失败只剩日志里一行 warning 与工件里的 failure_kind：实时线一撤，刷新或切会话
    就什么都没有；手动压缩失败会落 `failed` 行，自动失败必须同样落。
    """
    runner = _build_runner(monkeypatch)
    session = _RecordingCompressionSession()

    async def _empty(**_kwargs):
        return {"content": ""}

    monkeypatch.setattr(runner, "_call_model_with_tools", _empty)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)

    await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_runtime_with_session(session),
        request_messages=_request_messages(),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert session.staged == [("turn-9ef", "compression helper returned no summary")]


@pytest.mark.asyncio
async def test_frontdoor_compression_failure_leaves_the_marker_to_manual_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """手动压缩的失败线由 manual 收尾统一落（`_finish_manual_compression`），不能画两遍。"""
    runner = _build_runner(monkeypatch)
    session = _RecordingCompressionSession()

    async def _empty(**_kwargs):
        return {"content": ""}

    monkeypatch.setattr(runner, "_call_model_with_tools", _empty)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)

    await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_runtime_with_session(session),
        request_messages=_request_messages(),
        model_refs=["ceo_primary"],
        tool_schemas=[],
        compression_source="manual_context_compression",
    )

    assert session.staged == []


def test_over_window_messages_state_facts_and_never_order_a_chain_edit() -> None:
    """两条超窗故障文案只陈述事实：模型看得见的那句里不许出现"改模型链配置"。

    泛指"换配置"就是给模型一张改全局 CEO 链的许可证（实盘一次：降级文案写"换配置"，
    模型真去 PUT 了角色链）。两条车道同一条口径。
    """
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    model_info = {
        "model_key": "glm-5.2-3",
        "provider_model": "responses:glm-5.2",
        "context_window_tokens": 0,
        "resolution_error": "context_window_missing",
    }

    missing = runner._frontdoor_missing_context_window_error(model_info=model_info)
    exceeded = runner._frontdoor_context_window_exceeded_error(model_info=model_info, detail="capacity_non_positive")

    for error in (missing, exceeded):
        assert "更改模型链配置" not in error.message, error.message
        assert "请更改" not in error.message, error.message
        assert "responses:glm-5.2" in error.message, error.message
    assert "没有可用压缩窗口" in missing.message
    assert "原因: context_window_missing" in missing.message
    assert "按这颗模型的窗口压缩后仍装不下" in exceeded.message
    assert "capacity_non_positive" in exceeded.message


@pytest.mark.asyncio
async def test_frontdoor_compression_request_declares_planner_output_headroom(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """压缩请求的输出预算＝规划器划容量时预留的那颗余量，不再沿用绑定的 max_tokens。

    实盘 2026-10-28：一颗声明 100000 窗口的模型，容量按"窗口−信封−一成余量"装箱，
    发出去的压缩请求却带 `max_tokens=65536`——请求体从来没有被它自己算出的余量约束过。
    """
    runner = _build_runner(monkeypatch, context_window_tokens=100_000)
    captured: list[dict[str, object]] = []

    async def _call_model_with_tools(**kwargs):
        captured.append(dict(kwargs))
        return {"content": "压缩后的摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)

    await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_request_messages(),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert len(captured) == 1
    assert int(captured[0].get("max_tokens") or 0) == output_headroom_tokens(100_000) == 10_000


@pytest.mark.asyncio
async def test_frontdoor_chunk_and_merge_requests_share_the_same_output_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """分块与归并是同一条压缩车道的两种形状，输出预算必须与单发同一颗数。"""
    runner = _build_runner(monkeypatch, context_window_tokens=2_000)
    captured: list[dict[str, object]] = []

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        captured.append(dict(kwargs))
        if _is_chunk_request(messages):
            return {"content": "块摘要"}
        return {"content": "归并后的总摘要"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 1_000, raising=False)

    def _module_estimate(provider_request_body=None, request_messages=None, tool_schemas=None):
        messages = list(request_messages or [])
        rendered = json.dumps(messages, ensure_ascii=False, default=str)
        if _is_chunk_request(messages):
            return 900
        if "【上下文压缩指令】" in rendered:
            loaded = sum(1 for item in messages if str(item.get("content") or "").startswith("h"))
            return 900 + 2100 * loaded
        if "frontdoor_token_compression_merge" in rendered:
            return 100
        if len(messages) == 1 and str((messages[0] or {}).get("content") or "").startswith("[分块摘要"):
            return 300
        return 2100

    monkeypatch.setattr(ceo_runtime_ops, "_estimate_frontdoor_provider_request_tokens", _module_estimate)

    await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "prompt_cache_key": ""},
        runtime=_build_runtime(),
        request_messages=_history_body(8),
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert len(captured) >= 2, captured
    expected = output_headroom_tokens(2_000)
    assert all(int(dict(item).get("max_tokens") or 0) == expected for item in captured), [
        item.get("max_tokens") for item in captured
    ]


@pytest.mark.asyncio
async def test_frontdoor_compression_surfaces_unclassified_provider_rejection_verbatim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没命中 `retry_on` 的失败：第一跳就把 provider 原话抛出去，不重烧、不改写成"装不下"。

    实盘 2026-10-28 会话 ext:qq-official-1903529517:f8a8001865631301：第二块被上游内容审核
    拒（非流式回 `code 18`，流式表现为无声关流）。旧行为是按硬闸重烧同一批 82k 字节三次，
    再把整次压缩收口成"按这颗模型的窗口压缩后仍装不下"——那是与成因无关的判词。
    """
    runner = _build_runner(monkeypatch)
    calls: list[int] = []
    rejection = "Inappropriate input/output rejected for security reasons"

    async def _reject(*_args, **_kwargs):
        calls.append(len(calls))
        return {"content": "", "error_text": rejection, "finish_reason": "error", "error_status": 400}

    monkeypatch.setattr(runner, "_call_model_with_tools", _reject)
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **kwargs: 10_000, raising=False)

    with pytest.raises(ceo_runtime_ops.FrontdoorCompressionRuntimeError) as raised:
        await runner._run_frontdoor_llm_token_compression(
            state={"session_key": "web:shared", "prompt_cache_key": ""},
            runtime=_build_runtime(),
            request_messages=_request_messages(),
            model_refs=["ceo_primary"],
            tool_schemas=[],
        )

    assert raised.value.message == rejection, raised.value.message
    assert raised.value.code == "frontdoor_compression_provider_rejected"
    assert "装不下" not in raised.value.message
    assert len(calls) == 1, f"没命中 retry_on 的失败不许重烧：{len(calls)} 次"


def test_frontdoor_compression_retry_policy_reads_the_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """重试判据取操作员设的那颗：`retry_on` 决定要不要重烧，`retry_count` 决定几轮。"""
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    record = SimpleNamespace(retry_on=["429"], retry_count=5)
    never = SimpleNamespace(retry_on=[], retry_count=0)

    def _fake_config(ref: str) -> SimpleNamespace:
        return record if ref == "ceo_primary" else (never if ref == "ceo_never" else None)

    monkeypatch.setattr(
        runner,
        "_frontdoor_runtime_config",
        lambda: SimpleNamespace(get_managed_model=_fake_config),
        raising=False,
    )

    assert runner._frontdoor_compression_retry_policy(["ceo_primary"]) == (["429"], 5)
    # 显式空列表＝操作员说了"永不重试"，判据要原样交回 []，不是悄悄换成默认关键词表；
    # retry_count=0 同样按字面值交回 0（一次都不重烧）。
    assert runner._frontdoor_compression_retry_policy(["ceo_never"]) == ([], 0)
    # 查不到绑定才退默认关键词表、轮数退 0；三条道都不退"硬拦 3 次"，也不退内置轮数默认。
    assert runner._frontdoor_compression_retry_policy(["ceo_missing"]) == (None, 0)


def test_compaction_protects_the_current_turn_event_bundle_row() -> None:
    """本轮事件束不进摘要：它在注入时就已销账，被吞掉这一轮就等于什么都没发生。"""
    stale_bundle = {
        "role": "user",
        "content": "[RUNTIME_NOTICE]\n\n[SESSION EVENTS]\n## EVENT BUNDLE\n上一轮的后台事件",
    }
    current_bundle = {
        "role": "user",
        "content": "[RUNTIME_NOTICE]\n\n[SESSION EVENTS]\n## EVENT BUNDLE\n本轮的后台事件",
    }
    older = [
        {"role": "user", "content": "远古提问"},
        {"role": "assistant", "content": "远古回答"},
        stale_bundle,
        current_bundle,
    ]

    remaining, protected = CeoFrontDoorRuntimeOps._frontdoor_compaction_protected_user_rows(
        older,
        [],
        SimpleNamespace(),
    )

    # 只保护最后一次出现的那一行：更早的事件束照常随摘要退场。
    assert protected == [current_bundle]
    assert remaining == older[:3]
