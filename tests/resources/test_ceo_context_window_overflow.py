from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib
from types import SimpleNamespace

import pytest

from g3ku.runtime.cancellation import ToolCancellationToken
from g3ku.runtime.frontdoor import _ceo_runtime_ops as ceo_runtime_ops
from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner
from g3ku.runtime.frontdoor.state_models import CeoRuntimeContext
from g3ku.runtime.frontdoor.token_preflight_compaction import FrontdoorTokenPreflightResult
from g3ku.runtime.frontdoor.tool_contract import build_frontdoor_tool_contract


async def _announce_boundary_noop(**_kwargs) -> None:
    """真会话在摘要落地时会广播压缩边界；这里的假会话只需要接得住。"""
    return None


@pytest.fixture(autouse=True)
def _realistic_compaction_body_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    """这些用例用短字符串模拟 26k 请求，正文估算需按真实消息体量给权重。

    32k 窗口的 10% 预算是 3,200 tokens，按 600/条模拟时尾部仍是 5 条量级
    （工具组对齐后的旧基线）；不这样做，预算会把整段合成消息都当成尾部，
    压缩根本不会发生。
    """
    monkeypatch.setattr(
        CreateAgentCeoFrontDoorRunner,
        "_estimate_frontdoor_compression_body_tokens",
        staticmethod(lambda messages: 600 * len(list(messages or []))),
        raising=False,
    )


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(kind + data) & 0xFFFFFFFF
    return len(data).to_bytes(4, "big") + kind + data + crc.to_bytes(4, "big")


def _png_data_url(width: int, height: int, *, text_payload: str = "") -> str:
    header = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunks = [_png_chunk(b"IHDR", ihdr)]
    if text_payload:
        chunks.append(_png_chunk(b"tEXt", f"Comment\x00{text_payload}".encode("utf-8")))
    raw = b"".join([b"\x00" + (b"\x00\x00\x00" * width) for _ in range(height)])
    chunks.append(_png_chunk(b"IDAT", zlib.compress(raw)))
    chunks.append(_png_chunk(b"IEND", b""))
    encoded = base64.b64encode(header + b"".join(chunks)).decode("ascii")
    return f"data:image/png;base64,{encoded}"


@pytest.mark.asyncio
async def test_graph_call_model_attempts_token_compression_before_context_window_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    compression_attempted = False

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **_: [])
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
    monkeypatch.setattr(
        runner,
        "_estimate_frontdoor_send_total_tokens",
        lambda **_: 33001,
        raising=False,
    )

    state = {
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "hello"},
        ],
        "model_refs": ["ceo_primary"],
        "parallel_enabled": False,
        "prompt_cache_key": "cache-key",
        "iteration": 0,
        "max_iterations": 3,
        "session_key": "web:shared",
        "tool_names": [],
        "provider_tool_names": [],
        "candidate_tool_names": [],
        "candidate_tool_items": [],
        "visible_skill_ids": [],
        "candidate_skill_ids": [],
        "rbac_visible_tool_names": [],
        "rbac_visible_skill_ids": [],
        "turn_overlay_text": "",
        "repair_overlay_text": None,
        "frontdoor_history_shrink_reason": "",
        "frontdoor_token_preflight_diagnostics": {},
    }
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=SimpleNamespace(state=SimpleNamespace(session_key="web:shared"), announce_context_compression_boundary=_announce_boundary_noop), session_key="web:shared", on_progress=None)
    )

    async def _run_frontdoor_llm_token_compression(**kwargs):
        nonlocal compression_attempted
        compression_attempted = True
        return FrontdoorTokenPreflightResult(
            request_messages=list(kwargs.get("request_messages") or []),
            final_request_tokens=33_001,
            history_shrink_reason="token_compression",
            diagnostics={"applied": True, "mode": "llm", "final_request_tokens": 33_001},
        )

    monkeypatch.setattr(runner, "_run_frontdoor_llm_token_compression", _run_frontdoor_llm_token_compression)

    with pytest.raises(RuntimeError):
        await runner._graph_call_model(state, runtime=runtime)

    assert compression_attempted is True


@pytest.mark.asyncio
async def test_graph_call_model_surfaces_resolution_error_when_context_window_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **_: [])
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "ceo_primary",
            "provider_model": "openai:gpt-5.2",
            "context_window_tokens": 0,
            "resolution_error": "bad binding",
        },
        raising=False,
    )

    state = {
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "hello"},
        ],
        "model_refs": ["ceo_primary"],
        "parallel_enabled": False,
        "prompt_cache_key": "cache-key",
        "iteration": 0,
        "max_iterations": 3,
        "session_key": "web:shared",
        "tool_names": [],
        "provider_tool_names": [],
        "candidate_tool_names": [],
        "candidate_tool_items": [],
        "visible_skill_ids": [],
        "candidate_skill_ids": [],
        "rbac_visible_tool_names": [],
        "rbac_visible_skill_ids": [],
        "turn_overlay_text": "",
        "repair_overlay_text": None,
        "frontdoor_history_shrink_reason": "",
        "frontdoor_token_preflight_diagnostics": {},
    }
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=SimpleNamespace(state=SimpleNamespace(session_key="web:shared"), announce_context_compression_boundary=_announce_boundary_noop), session_key="web:shared", on_progress=None)
    )

    with pytest.raises(RuntimeError, match="bad binding"):
        await runner._graph_call_model(state, runtime=runtime)


def test_resolve_frontdoor_send_model_context_window_prefers_live_runtime_config_over_loop_app_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(
        loop=SimpleNamespace(app_config=SimpleNamespace(source="loop-app-config"))
    )
    live_config = SimpleNamespace(source="live-runtime-config")

    monkeypatch.setattr(
        ceo_runtime_ops,
        "get_runtime_config",
        lambda force=False: (live_config, 7, False),
    )

    def _resolve_send_model_context_window_info(*, config, model_refs):
        assert config is live_config
        assert model_refs == ["ceo_primary"]
        return SimpleNamespace(
            provider_id="responses",
            provider_model="responses:gpt-5.2",
            resolved_model="gpt-5.2",
            context_window_tokens=64_000,
            resolution_error="",
        )

    monkeypatch.setattr(
        ceo_runtime_ops,
        "resolve_send_model_context_window_info",
        _resolve_send_model_context_window_info,
    )

    payload = runner._resolve_frontdoor_send_model_context_window(model_refs=["ceo_primary"])

    assert payload["context_window_tokens"] == 64_000
    assert payload["provider_model"] == "responses:gpt-5.2"


def test_frontdoor_send_preflight_snapshot_uses_provider_request_preview_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **_: [])
    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "responses:gpt-test",
            "provider_id": "responses",
            "provider_model": "responses:gpt-test",
            "resolved_model": "gpt-test",
            "context_window_tokens": 25_001,
        },
        raising=False,
    )
    monkeypatch.setattr(
        runner,
        "_frontdoor_prompt_contract",
        lambda **kwargs: SimpleNamespace(
            request_messages=list(kwargs.get("state", {}).get("messages") or []),
            prompt_cache_key="cache-key",
            diagnostics={"family": "ok"},
        ),
        raising=False,
    )

    # 40k 字符按本地估算只有 ~10,070 token，够不到 25000 窗口算出的 20,000 触发线；
    # 这条要证的是"发送前预检按最终 provider 请求体估算"，正例必须真的越线。
    huge_system_prompt = "S" * 120_000
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(
            loop=None,
            session=SimpleNamespace(state=SimpleNamespace(session_key="web:shared"), announce_context_compression_boundary=_announce_boundary_noop),
            session_key="web:shared",
            on_progress=None,
        )
    )
    preflight = runner._frontdoor_send_preflight_snapshot(
        state={
            "session_key": "web:shared",
            "model_refs": ["responses:gpt-test"],
            "messages": [
                {"role": "system", "content": huge_system_prompt},
                {"role": "user", "content": "hello"},
            ],
            "tool_names": [],
            "provider_tool_names": [],
            "parallel_enabled": False,
            "turn_overlay_text": "",
            "dynamic_appendix_messages": [],
        },
        runtime=runtime,
        tool_schemas=[],
    )

    assert preflight["trigger_tokens"] == 20_000
    assert preflight["estimated_total_tokens"] > preflight["trigger_tokens"]
    assert preflight["would_trigger_token_compression"] is True


def test_frontdoor_image_token_estimator_ignores_data_url_text_length_for_same_dimensions() -> None:
    short_url = _png_data_url(16, 16, text_payload="short")
    long_url = _png_data_url(16, 16, text_payload="x" * 8_000)

    def _payload(url: str) -> dict[str, object]:
        return {
            "model": "gpt-5.2",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "describe this image"},
                        {"type": "input_image", "image_url": url, "detail": "high"},
                    ],
                }
            ],
            "tools": [],
        }

    short_tokens = ceo_runtime_ops._estimate_frontdoor_provider_request_tokens(
        provider_request_body=_payload(short_url),
        request_messages=[],
        tool_schemas=[],
    )
    long_tokens = ceo_runtime_ops._estimate_frontdoor_provider_request_tokens(
        provider_request_body=_payload(long_url),
        request_messages=[],
        tool_schemas=[],
    )

    assert short_tokens == long_tokens
    assert short_tokens > 0


def test_frontdoor_preflight_prefers_effective_input_tokens_plus_delta_when_preview_underestimates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())

    monkeypatch.setattr(
        runner,
        "_resolve_frontdoor_send_model_context_window",
        lambda **_: {
            "model_key": "responses:gpt-test",
            "provider_id": "responses",
            "provider_model": "responses:gpt-test",
            "resolved_model": "gpt-test",
            "context_window_tokens": 25_001,
        },
        raising=False,
    )
    monkeypatch.setattr(
        runner,
        "_frontdoor_prompt_contract",
        lambda **kwargs: SimpleNamespace(
            request_messages=list(kwargs.get("state", {}).get("messages") or []),
            prompt_cache_key="cache-key",
            diagnostics={"family": "ok"},
        ),
        raising=False,
    )
    monkeypatch.setattr(
        runner,
        "_selected_tool_schemas",
        lambda names: [
            {
                "name": str((list(names or []) or ["filesystem_stat"])[0]),
                "description": "",
                "parameters": {"type": "object"},
            }
        ],
        raising=False,
    )
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **_: 12840, raising=False)
    monkeypatch.setattr(
        runner.__class__,
        "_frontdoor_previous_observed_input_truth",
        lambda self, **_: {
            "effective_input_tokens": 20313,
            "input_tokens": 20313,
            "cache_hit_tokens": 0,
            "provider_model": "responses:gpt-test",
            "actual_request_hash": "prev-request-hash",
            "source": "provider_usage",
        },
        raising=False,
    )
    monkeypatch.setattr(
        runner.__class__,
        "_frontdoor_latest_actual_request_record",
        lambda self, **_: {
            "actual_request_hash": "prev-request-hash",
            "request_messages": [
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "hello"},
            ],
            "tool_schemas": [
                {
                    "name": "filesystem_stat",
                    "description": "",
                    "parameters": {"type": "object"},
                }
            ],
        },
        raising=False,
    )
    monkeypatch.setattr(
        runner.__class__,
        "_frontdoor_append_only_delta_estimate_tokens",
        lambda self, **_: (1800, True, 0),
        raising=False,
    )

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _frontdoor_actual_request_history=[],
        _frontdoor_previous_actual_request_history=[],
        _frontdoor_previous_actual_request_path="",
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )
    preflight = runner._frontdoor_send_preflight_snapshot(
        state={
            "session_key": "web:shared",
            "model_refs": ["responses:gpt-test"],
            "messages": [
                {"role": "system", "content": "SYSTEM"},
                {"role": "user", "content": "hello"},
            ],
            "tool_names": ["filesystem_stat"],
            "provider_tool_names": ["filesystem_stat"],
            "parallel_enabled": False,
            "turn_overlay_text": "",
            "dynamic_appendix_messages": [],
        },
        runtime=runtime,
        tool_schemas=[],
    )

    assert preflight["estimated_total_tokens"] == 22113
    assert preflight["estimate_source"] == "usage_plus_delta"
    assert preflight["effective_input_tokens"] == 20313


def test_frontdoor_append_only_comparison_tolerates_regenerated_dynamic_blocks() -> None:
    """长期记忆快照/工具契约块每轮重新生成,不得让 append-only 比对恒判不可比。

    已发出的真实请求带当轮动态块,而下一轮请求由 durable 基线重新拼装;按原始形态
    比对会让前缀恒不等,composer 空闲预估就会静默退化成全量 preview 估算。
    """
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    previous_request_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "assistant", "content": "## 长期记忆\n---\n旧摘要"},
        {"role": "user", "content": "hello"},
    ]
    current_request_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "assistant", "content": "## 长期记忆\n---\n重新生成的摘要"},
        {"role": "user", "content": "hello"},
        {"role": "user", "content": "新增内容 " * 40},
    ]

    delta, comparable, projection_shrink = runner._frontdoor_append_only_delta_estimate_tokens(
        previous_request_messages=previous_request_messages,
        current_request_messages=current_request_messages,
        previous_tool_schemas=[],
        current_tool_schemas=[],
    )

    assert comparable is True
    assert delta > 0
    # 没有阶段裁撤参与比对时不产生锚点修正量
    assert projection_shrink == 0


def test_frontdoor_seed_record_prefers_live_trace_over_stale_previous_slot(tmp_path) -> None:
    """种子记录必须解析到 usage 基线所用的同一条最新请求。

    空闲 composer 预估发生在回合开始之前,此时最新请求仍在实时轨迹里;
    用户回合开始才把它搬进 previous 槽位。若种子只认 previous 槽位,
    刷新/重启后的空闲预估会种到陈旧请求上,append-only 比对随之失效。
    """
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    latest_path = tmp_path / "latest.json"
    latest_path.write_text(json.dumps({"actual_request_hash": "latest-hash"}), encoding="utf-8")
    stale_path = tmp_path / "stale.json"
    stale_path.write_text(json.dumps({"actual_request_hash": "stale-hash"}), encoding="utf-8")
    session = SimpleNamespace(
        announce_context_compression_boundary=_announce_boundary_noop,
        _frontdoor_actual_request_history=[{"path": str(latest_path)}],
        _frontdoor_actual_request_path=str(latest_path),
        _frontdoor_previous_actual_request_history=[{"path": str(stale_path)}],
        _frontdoor_previous_actual_request_path=str(stale_path),
    )

    assert runner._frontdoor_seed_actual_request_record(session=session)["actual_request_hash"] == "latest-hash"


@pytest.mark.asyncio
async def test_graph_call_model_runs_llm_token_compression_before_main_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    captured_calls: list[list[dict[str, object]]] = []

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **_: [])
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

    def _estimate(**kwargs):
        rendered = "\n".join(str(item.get("content") or "") for item in list(kwargs.get("request_messages") or []))
        return 26000 if "[TOKEN_COMPACT_V2]" not in rendered else 18000

    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", _estimate, raising=False)

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        captured_calls.append(messages)
        if len(captured_calls) == 1:
            return {"content": "[压缩后的较早历史摘要]"}
        return {"content": "主请求回复"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_checkpoint_safe_model_response_payload", lambda _message: {"ok": True})
    monkeypatch.setattr(runner, "_persist_frontdoor_actual_request", lambda **_: {})

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _compression_state={},
        _semantic_context_state={},
        _emit_state_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )
    state = {
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older-1"},
            {"role": "assistant", "content": "older-2"},
            {"role": "user", "content": "older-3"},
            {"role": "assistant", "content": "older-4"},
            {"role": "user", "content": "recent-1"},
            {"role": "assistant", "content": "recent-2"},
            {"role": "user", "content": "recent-3"},
            {"role": "assistant", "content": "recent-4"},
        ],
        "model_refs": ["ceo_primary"],
        "parallel_enabled": False,
        "prompt_cache_key": "cache-key",
        "iteration": 0,
        "max_iterations": 3,
        "session_key": "web:shared",
        "tool_names": [],
        "provider_tool_names": [],
        "candidate_tool_names": [],
        "candidate_tool_items": [],
        "visible_skill_ids": [],
        "candidate_skill_ids": [],
        "rbac_visible_tool_names": [],
        "rbac_visible_skill_ids": [],
        "turn_overlay_text": "",
        "repair_overlay_text": None,
        "frontdoor_history_shrink_reason": "",
        "frontdoor_token_preflight_diagnostics": {},
    }

    result = await runner._graph_call_model(state, runtime=runtime)

    assert len(captured_calls) == 2
    assert "[TOKEN_COMPACT_V2]" in "\n".join(str(item.get("content") or "") for item in captured_calls[1])
    assert result["frontdoor_history_shrink_reason"] == "token_compression"


@pytest.mark.asyncio
async def test_graph_call_model_token_compression_keeps_prior_provider_tool_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    persisted_calls: list[dict[str, object]] = []

    # 渲染器就是 `tools[]` 的唯一来源（预检不再另渲一份），所以替身按钉住名单出字节，
    # 这条用例断言的"压缩跳不换成员"才仍然打在名单上。
    monkeypatch.setattr(
        runner,
        "_frontdoor_tool_schemas_for_state",
        lambda *, state, runtime: [
            {"type": "function", "function": {"name": str(name), "parameters": {"type": "object"}}}
            for name in list(state.get("provider_tool_names") or state.get("tool_names") or [])
        ],
    )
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

    def _estimate(**kwargs):
        rendered = "\n".join(str(item.get("content") or "") for item in list(kwargs.get("request_messages") or []))
        return 26000 if "[TOKEN_COMPACT_V2]" not in rendered else 18000

    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", _estimate, raising=False)

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        if "[TOKEN_COMPACT_V2]" not in "\n".join(str(item.get("content") or "") for item in messages):
            return {"content": "[压缩后的较早历史摘要]"}
        return {"content": "主请求回复"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_checkpoint_safe_model_response_payload", lambda _message: {"ok": True})
    monkeypatch.setattr(
        runner,
        "_persist_frontdoor_actual_request",
        lambda **kwargs: persisted_calls.append(dict(kwargs)) or {},
    )

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _compression_state={},
        _semantic_context_state={},
        _emit_state_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )
    state = {
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older-1"},
            {"role": "assistant", "content": "older-2"},
            {"role": "user", "content": "older-3"},
            {"role": "assistant", "content": "older-4"},
            {"role": "user", "content": "recent-1"},
            {"role": "assistant", "content": "recent-2"},
            {"role": "user", "content": "recent-3"},
            {"role": "assistant", "content": "recent-4"},
        ],
        "model_refs": ["ceo_primary"],
        "parallel_enabled": False,
        "prompt_cache_key": "cache-key",
        "iteration": 0,
        "max_iterations": 3,
        "session_key": "web:shared",
        "tool_names": ["exec", "web_fetch"],
        "provider_tool_names": ["exec"],
        "pending_provider_tool_names": ["exec", "web_fetch"],
        "provider_tool_exposure_pending": True,
        "provider_tool_exposure_revision": "pte:old",
        "provider_tool_exposure_commit_reason": "",
        "candidate_tool_names": [],
        "candidate_tool_items": [],
        "visible_skill_ids": [],
        "candidate_skill_ids": [],
        "rbac_visible_tool_names": [],
        "rbac_visible_skill_ids": [],
        "turn_overlay_text": "",
        "repair_overlay_text": None,
        "frontdoor_history_shrink_reason": "",
        "frontdoor_token_preflight_diagnostics": {},
        "dynamic_appendix_messages": [],
    }

    result = await runner._graph_call_model(state, runtime=runtime)

    assert result["frontdoor_history_shrink_reason"] == "token_compression"
    assert result["provider_tool_names"] == ["exec"]
    assert result["pending_provider_tool_names"] == []
    assert result["provider_tool_exposure_commit_reason"] == ""
    assert persisted_calls
    persisted_tool_schemas = list(persisted_calls[-1].get("tool_schemas") or [])
    persisted_tool_names = [item["function"]["name"] for item in persisted_tool_schemas]
    assert persisted_tool_names == ["exec"]


@pytest.mark.asyncio
async def test_graph_call_model_token_compression_keeps_repair_required_contract_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    captured_calls: list[list[dict[str, object]]] = []

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **_: [])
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

    def _estimate(**kwargs):
        rendered = "\n".join(str(item.get("content") or "") for item in list(kwargs.get("request_messages") or []))
        return 26000 if "[TOKEN_COMPACT_V2]" not in rendered else 18000

    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", _estimate, raising=False)

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        captured_calls.append(messages)
        if len(captured_calls) == 1:
            return {"content": "[压缩后的较早历史摘要]"}
        return {"content": "主请求回复"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_checkpoint_safe_model_response_payload", lambda _message: {"ok": True})
    monkeypatch.setattr(runner, "_persist_frontdoor_actual_request", lambda **_: {})

    contract_message = build_frontdoor_tool_contract(
        callable_tool_names=["exec"],
        candidate_tool_names=[],
        candidate_tool_items=[],
        repair_required_tool_items=[
            {"tool_id": "agent_browser", "description": "Browser automation", "reason": "missing required paths"}
        ],
        candidate_skill_ids=[],
        repair_required_skill_items=[
            {"skill_id": "writing-skills", "description": "Skill maintenance workflow", "reason": "missing required bins"}
        ],
        contract_revision="frontdoor:v1",
    ).to_message()

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _compression_state={},
        _semantic_context_state={},
        _emit_state_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )
    state = {
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older-1"},
            {"role": "assistant", "content": "older-2"},
            {"role": "user", "content": "older-3"},
            {"role": "assistant", "content": "older-4"},
            {"role": "user", "content": "recent-1"},
            {"role": "assistant", "content": "recent-2"},
            {"role": "user", "content": "recent-3"},
            {"role": "assistant", "content": "recent-4"},
        ],
        "dynamic_appendix_messages": [contract_message],
        "repair_required_tool_items": [
            {"tool_id": "agent_browser", "description": "Browser automation", "reason": "missing required paths"}
        ],
        "repair_required_skill_items": [
            {"skill_id": "writing-skills", "description": "Skill maintenance workflow", "reason": "missing required bins"}
        ],
        "model_refs": ["ceo_primary"],
        "parallel_enabled": False,
        "prompt_cache_key": "cache-key",
        "iteration": 0,
        "max_iterations": 3,
        "session_key": "web:shared",
        "tool_names": [],
        "provider_tool_names": [],
        "candidate_tool_names": [],
        "candidate_tool_items": [],
        "visible_skill_ids": [],
        "candidate_skill_ids": [],
        "rbac_visible_tool_names": [],
        "rbac_visible_skill_ids": [],
        "turn_overlay_text": "",
        "repair_overlay_text": None,
        "frontdoor_history_shrink_reason": "",
        "frontdoor_token_preflight_diagnostics": {},
    }

    result = await runner._graph_call_model(state, runtime=runtime)

    assert len(captured_calls) == 2
    assert "[TOKEN_COMPACT_V2]" in "\n".join(str(item.get("content") or "") for item in captured_calls[1])
    # repair 清单走一次性 [RUNTIME_NOTICE] 的合同节（key 是 repair_required），
    # 不再依赖动态契约尾块的 repair_required_tools: 标签。
    notice_text = "\n".join(str(item.get("content") or "") for item in captured_calls[1])
    assert "- repair_required:" in notice_text
    assert "`agent_browser`" in notice_text
    assert "missing required paths" in notice_text
    # skill 的 repair 行已删：payload 仍带条目（机器状态），渲染交给 load 回执
    assert not any("repair_required_skills:" in str(item.get("content") or "") for item in captured_calls[1])
    assert result["frontdoor_history_shrink_reason"] == "token_compression"


@pytest.mark.asyncio
async def test_graph_call_model_discards_late_compression_result_after_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    captured_calls: list[list[dict[str, object]]] = []

    monkeypatch.setattr(runner, "_frontdoor_tool_schemas_for_state", lambda **_: [])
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

    def _estimate(**kwargs):
        rendered = "\n".join(str(item.get("content") or "") for item in list(kwargs.get("request_messages") or []))
        return 26000 if "[TOKEN_COMPACT_V2]" not in rendered else 18000

    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", _estimate, raising=False)

    cancel_token = ToolCancellationToken(session_key="web:shared")

    class _CompressionAwareSession:
        def __init__(self) -> None:
            self.state = SimpleNamespace(session_key="web:shared")
            self._compression_state = {}
            self._semantic_context_state = {}
            self._active_cancel_token = cancel_token
            self._active_frontdoor_compression_generation = None
            self._cancelled_frontdoor_compression_generations: set[int] = set()

        def _emit_state_snapshot(self):
            return None

        def _begin_frontdoor_compression_generation(self) -> int:
            next_generation = int(self._active_frontdoor_compression_generation or 0) + 1
            self._active_frontdoor_compression_generation = next_generation
            return next_generation

        def _finish_frontdoor_compression_generation(self, generation_id: int) -> None:
            if self._active_frontdoor_compression_generation == generation_id:
                self._active_frontdoor_compression_generation = None
            self._cancelled_frontdoor_compression_generations.discard(generation_id)

        def _cancel_active_frontdoor_compression_generation(self) -> None:
            generation_id = self._active_frontdoor_compression_generation
            if generation_id is not None:
                self._cancelled_frontdoor_compression_generations.add(generation_id)

        def _is_frontdoor_compression_generation_cancelled(self, generation_id: int) -> bool:
            return generation_id in self._cancelled_frontdoor_compression_generations

    session = _CompressionAwareSession()

    async def _call_model_with_tools(**kwargs):
        messages = list(kwargs.get("messages") or [])
        captured_calls.append(messages)
        session._cancel_active_frontdoor_compression_generation()
        cancel_token.cancel(reason="user_pause")
        return {"content": "[late-compression-result]"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    monkeypatch.setattr(runner, "_checkpoint_safe_model_response_payload", lambda _message: {"ok": True})
    monkeypatch.setattr(runner, "_persist_frontdoor_actual_request", lambda **_: {})

    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )
    state = {
        "messages": [
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older-1"},
            {"role": "assistant", "content": "older-2"},
            {"role": "user", "content": "older-3"},
            {"role": "assistant", "content": "older-4"},
            {"role": "user", "content": "recent-1"},
            {"role": "assistant", "content": "recent-2"},
            {"role": "user", "content": "recent-3"},
            {"role": "assistant", "content": "recent-4"},
        ],
        "model_refs": ["ceo_primary"],
        "parallel_enabled": False,
        "prompt_cache_key": "cache-key",
        "iteration": 0,
        "max_iterations": 3,
        "session_key": "web:shared",
        "tool_names": [],
        "provider_tool_names": [],
        "candidate_tool_names": [],
        "candidate_tool_items": [],
        "visible_skill_ids": [],
        "candidate_skill_ids": [],
        "rbac_visible_tool_names": [],
        "rbac_visible_skill_ids": [],
        "turn_overlay_text": "",
        "repair_overlay_text": None,
        "frontdoor_history_shrink_reason": "",
        "frontdoor_token_preflight_diagnostics": {},
    }

    with pytest.raises(asyncio.CancelledError):
        await runner._graph_call_model(state, runtime=runtime)

    assert len(captured_calls) == 1
    assert session._frontdoor_pending_shrink_reason == "token_compression"


@pytest.mark.asyncio
async def test_run_frontdoor_llm_token_compression_persists_internal_request_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
    captured_artifact: dict[str, object] = {}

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
    monkeypatch.setattr(
        runner,
        "_estimate_frontdoor_send_total_tokens",
        lambda **_: 18000,
        raising=False,
    )
    monkeypatch.setattr(runner, "_emit_frontdoor_runtime_snapshot", lambda **_: asyncio.sleep(0))
    monkeypatch.setattr(
        runner,
        "_persist_frontdoor_internal_request_artifact",
        lambda **kwargs: captured_artifact.update(kwargs) or {"request_id": "internal-request-1"},
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        _ = kwargs
        return {
            "content": "[压缩后的较早历史摘要]",
            "usage": {
                                               "input_tokens": 12709,
                                               "output_tokens": 552,
                                               "cache_hit_tokens": 0,
                                           },
            "provider_request_meta": {
                                                               "provider": "responses",
                                                               "endpoint": "https://example.test/v1/responses",
                                                           },
            "provider_request_body": {
                                                               "model": "gpt-5.2",
                                                               "input": [{"role": "user", "content": [{"type": "input_text", "text": "compress"}]}],
                                                           },
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _frontdoor_actual_request_path="D:/tmp/frontdoor-visible-request.json",
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "visible baseline"},
        ],
        _emit_state_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )

    result = await runner._run_frontdoor_llm_token_compression(
        state={
            "session_key": "web:shared",
            "model_refs": ["ceo_primary"],
        },
        runtime=runtime,
        request_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "older-1"},
            {"role": "assistant", "content": "older-2"},
            {"role": "user", "content": "older-3"},
            {"role": "assistant", "content": "older-4"},
            {"role": "user", "content": "recent-1"},
            {"role": "assistant", "content": "recent-2"},
            {"role": "user", "content": "recent-3"},
            {"role": "assistant", "content": "recent-4"},
        ],
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.history_shrink_reason == "token_compression"
    assert captured_artifact["request_lane"] == "token_compression"
    assert captured_artifact["usage"] == {
        "input_tokens": 12709,
        "output_tokens": 552,
        "cache_hit_tokens": 0,
    }
    assert session._frontdoor_actual_request_path == "D:/tmp/frontdoor-visible-request.json"


@pytest.mark.asyncio
async def test_run_frontdoor_llm_token_compression_aligns_tool_pair_tail_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 预算选出的尾部切片不得落在并行工具批次中间：否则声明 assistant 落入
    # 摘要区、请求里留下孤儿工具结果（节点通道事故 task:25745b5268dc 的
    # 会话侧孪生）。修复后边界向前对齐到声明消息。
    from g3ku.runtime.tool_history import analyze_tool_call_history

    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())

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
    monkeypatch.setattr(
        runner,
        "_estimate_frontdoor_send_total_tokens",
        lambda **_: 18000,
        raising=False,
    )
    monkeypatch.setattr(runner, "_emit_frontdoor_runtime_snapshot", lambda **_: asyncio.sleep(0))
    monkeypatch.setattr(
        runner,
        "_persist_frontdoor_internal_request_artifact",
        lambda **kwargs: {"request_id": "internal-request-align"},
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        _ = kwargs
        return {
            "content": "[压缩后的较早历史摘要]",
        }

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)

    session = SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _frontdoor_actual_request_path="",
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "visible baseline"},
        ],
        _emit_state_snapshot=lambda: None,
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )

    batch_calls = [
        {
            "id": f"call_batch_{index}",
            "type": "function",
            "function": {"name": "exec", "arguments": "{}"},
        }
        for index in range(4)
    ]
    request_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "older-1"},
        {"role": "assistant", "content": "older-2"},
        {"role": "user", "content": "older-3"},
        {"role": "assistant", "content": "", "tool_calls": batch_calls},
        *[
            {"role": "tool", "content": f"result-{index}", "tool_call_id": f"call_batch_{index}"}
            for index in range(4)
        ],
    ]

    result = await runner._run_frontdoor_llm_token_compression(
        state={
            "session_key": "web:shared",
            "model_refs": ["ceo_primary"],
        },
        runtime=runtime,
        request_messages=request_messages,
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.history_shrink_reason == "token_compression"
    rewritten = [dict(item) for item in list(result.request_messages or [])]
    analysis = analyze_tool_call_history(rewritten)
    assert analysis.orphan_tool_result_ids == []
    # 声明批次与全部 4 个结果都保留在压缩块之后的尾部。
    tail_call_ids = [
        str(tc.get("id"))
        for item in rewritten
        for tc in list(item.get("tool_calls") or [])
    ]
    assert all(f"call_batch_{index}" in tail_call_ids for index in range(4))
    tail_result_ids = [
        str(item.get("tool_call_id"))
        for item in rewritten
        if str(item.get("role") or "").strip().lower() == "tool"
    ]
    assert tail_result_ids == [f"call_batch_{index}" for index in range(4)]


# ---------------------------------------------------------------------------
# 压缩保护当前轮用户输入行（2026-11-11 ext:…f8a800 事故：回合中压缩把本回合
# user 行划进压缩区随摘要吞掉，模型失去"当前要答什么"锚点，被尾块里的陈旧
# mid-insert 带去回答别的事）
# ---------------------------------------------------------------------------


def _protected_rows_compression_runner(monkeypatch: pytest.MonkeyPatch) -> CreateAgentCeoFrontDoorRunner:
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace())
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
    monkeypatch.setattr(
        runner,
        "_estimate_frontdoor_send_total_tokens",
        lambda **_: 18000,
        raising=False,
    )
    monkeypatch.setattr(runner, "_emit_frontdoor_runtime_snapshot", lambda **_: asyncio.sleep(0))
    monkeypatch.setattr(
        runner,
        "_persist_frontdoor_internal_request_artifact",
        lambda **kwargs: {"request_id": "internal-request-protected-rows"},
        raising=False,
    )

    async def _call_model_with_tools(**kwargs):
        _ = kwargs
        return {"content": "[压缩后的较早历史摘要]"}

    monkeypatch.setattr(runner, "_call_model_with_tools", _call_model_with_tools)
    return runner


def _protected_rows_compression_session(**extra) -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(session_key="web:shared"),
        announce_context_compression_boundary=_announce_boundary_noop,
        _frontdoor_actual_request_path="",
        _frontdoor_request_body_messages=[
            {"role": "system", "content": "SYSTEM"},
            {"role": "user", "content": "visible baseline"},
        ],
        _emit_state_snapshot=lambda: None,
        **extra,
    )


def _compacted_history_message_count(content: str) -> int:
    payload_line = str(content or "").splitlines()[1]
    return int(json.loads(payload_line)["history_message_count"])


@pytest.mark.asyncio
async def test_run_frontdoor_llm_token_compression_keeps_current_turn_user_row_out_of_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 事故形状复刻：本回合 user 行之后累计多条工具行，位置型尾部切片加工具组
    # 对齐保住了工具行、却把 user 行留在压缩区。修复后该行摘出回插到摘要与
    # 保留尾之间，锚点跨压缩存活。
    runner = _protected_rows_compression_runner(monkeypatch)
    current_question = "看一下这个skill有什么不一样的"
    session = _protected_rows_compression_session(
        _active_user_batch_inputs=[SimpleNamespace(content=current_question)],
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )

    request_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "older-1"},
        {"role": "assistant", "content": "older-2"},
        {"role": "user", "content": "older-3"},
        {"role": "assistant", "content": "older-4"},
        {"role": "user", "content": current_question},
        {"role": "user", "content": "[SILENT_TRACE_LEDGER]\n已记录的静默决定：略"},
        {"role": "user", "content": "[RUNTIME_NOTICE]\n### Runtime contract updates"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call-1", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "content": "fetched-1", "tool_call_id": "call-1"},
        {"role": "assistant", "content": "我先读一下它的主文件"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call-2", "type": "function", "function": {"name": "exec", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "content": "fetched-2", "tool_call_id": "call-2"},
    ]

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "model_refs": ["ceo_primary"]},
        runtime=runtime,
        request_messages=request_messages,
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.history_shrink_reason == "token_compression"
    rewritten = [dict(item) for item in list(result.request_messages or [])]
    assert rewritten[0]["role"] == "system"
    assert "[TOKEN_COMPACT_V2]" in str(rewritten[1].get("content") or "")
    # 当前轮输入原样站在摘要之后、保留尾之前。
    assert rewritten[2] == {"role": "user", "content": current_question}
    assert [row.get("role") for row in rewritten[3:]] == [
        "assistant",
        "tool",
        "assistant",
        "assistant",
        "tool",
    ]
    # 摘要的历史计数不含被保护的行：5 = 4 条旧历史 + 1 条 RUNTIME_NOTICE
    # （SILENT_TRACE_LEDGER 行由台账机制摘除重建，零静默痕迹时不回插）。
    assert _compacted_history_message_count(rewritten[1].get("content")) == 5


@pytest.mark.asyncio
async def test_run_frontdoor_llm_token_compression_protects_internal_prompt_rows_for_internal_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 心跳/cron 回合批次输入为空，本回合的规则行与事件束行同样不能被摘要吞掉：
    # 事件束是内部轮唯一的"要处理什么"载体。
    runner = _protected_rows_compression_runner(monkeypatch)
    session = _protected_rows_compression_session()
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )

    rules_row = {
        "role": "user",
        "content": "This is a background heartbeat. Do not explain internal mechanics.\n# Heartbeat Rules\n…",
    }
    bundle_row = {"role": "user", "content": "[SESSION EVENTS]\n## EVENT BUNDLE\n当前时间…"}
    request_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "older-1"},
        {"role": "assistant", "content": "older-2"},
        rules_row,
        bundle_row,
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "hb-1", "type": "function", "function": {"name": "exec", "arguments": "{}"}}],
        },
        {"role": "tool", "content": "hb-result-1", "tool_call_id": "hb-1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "hb-2", "type": "function", "function": {"name": "exec", "arguments": "{}"}}],
        },
        {"role": "tool", "content": "hb-result-2", "tool_call_id": "hb-2"},
    ]

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "model_refs": ["ceo_primary"]},
        runtime=runtime,
        request_messages=request_messages,
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.history_shrink_reason == "token_compression"
    rewritten = [dict(item) for item in list(result.request_messages or [])]
    assert rewritten[2] == rules_row
    assert rewritten[3] == bundle_row
    assert _compacted_history_message_count(rewritten[1].get("content")) == 2


@pytest.mark.asyncio
async def test_run_frontdoor_llm_token_compression_protects_merged_batch_row_by_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 多输入批次在请求体里合并成一条内容块列表行，逐条与合并文本都对不上：
    # 按位置兜底——整段 body 最后一条非内部提示词/非通知的 user 行就是当前回合输入。
    runner = _protected_rows_compression_runner(monkeypatch)
    session = _protected_rows_compression_session(
        _active_user_batch_inputs=[
            SimpleNamespace(content="第一问"),
            SimpleNamespace(content="第二问"),
        ],
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )

    merged_row = {"role": "user", "content": [{"type": "text", "text": "合并后的批次问题"}]}
    request_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "older-1"},
        {"role": "assistant", "content": "older-2"},
        merged_row,
        {"role": "user", "content": "[RUNTIME_NOTICE]\n### Runtime contract updates"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "mb-1", "type": "function", "function": {"name": "exec", "arguments": "{}"}}],
        },
        {"role": "tool", "content": "mb-result-1", "tool_call_id": "mb-1"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "mb-2", "type": "function", "function": {"name": "exec", "arguments": "{}"}}],
        },
        {"role": "tool", "content": "mb-result-2", "tool_call_id": "mb-2"},
    ]

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "model_refs": ["ceo_primary"]},
        runtime=runtime,
        request_messages=request_messages,
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.history_shrink_reason == "token_compression"
    rewritten = [dict(item) for item in list(result.request_messages or [])]
    assert rewritten[2] == merged_row
    # 窗口预算把 RUNTIME_NOTICE 也纳入了保留尾；压缩区只剩两条旧历史。
    assert _compacted_history_message_count(rewritten[1].get("content")) == 2


@pytest.mark.asyncio
async def test_run_frontdoor_llm_token_compression_does_not_duplicate_input_already_in_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 输入已落在保留尾时锚点本就保住：不得再从摘要区补一份造成双份提问。
    runner = _protected_rows_compression_runner(monkeypatch)
    current_question = "刚问的这个问题"
    session = _protected_rows_compression_session(
        _active_user_batch_inputs=[SimpleNamespace(content=current_question)],
    )
    runtime = SimpleNamespace(
        context=CeoRuntimeContext(loop=None, session=session, session_key="web:shared", on_progress=None)
    )

    request_messages = [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "older-1"},
        {"role": "assistant", "content": "older-2"},
        {"role": "user", "content": "older-3"},
        {"role": "assistant", "content": "older-4"},
        {"role": "user", "content": current_question},
        {"role": "user", "content": "[SILENT_TRACE_LEDGER]\n已记录的静默决定：略"},
        {"role": "user", "content": "[RUNTIME_NOTICE]\n### Runtime contract updates"},
    ]

    result = await runner._run_frontdoor_llm_token_compression(
        state={"session_key": "web:shared", "model_refs": ["ceo_primary"]},
        runtime=runtime,
        request_messages=request_messages,
        model_refs=["ceo_primary"],
        tool_schemas=[],
    )

    assert result.history_shrink_reason == "token_compression"
    rewritten = [dict(item) for item in list(result.request_messages or [])]
    occurrences = sum(
        1 for row in rewritten if str(row.get("content") or "") == current_question
    )
    assert occurrences == 1
    # 输入行留在保留尾原位（台账机制摘掉了 SILENT_TRACE_LEDGER 行，尾部少一条）。
    assert rewritten[-2] == {"role": "user", "content": current_question}
    assert _compacted_history_message_count(rewritten[1].get("content")) == 2
