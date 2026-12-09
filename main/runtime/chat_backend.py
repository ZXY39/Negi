from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlparse

from loguru import logger

from g3ku.config.schema import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    DEFAULT_REASONING_EFFORT,
    Config,
    normalize_reasoning_effort,
)
from g3ku.json_schema_utils import normalize_openai_tool_definitions
from g3ku.llm_config.runtime_resolver import resolve_chat_target
from g3ku.prompt_trace import render_model_chain_trace
from g3ku.providers.base import LLMModelAttempt, LLMResponse, normalize_usage_payload
from g3ku.providers.fallback import (
    DEFAULT_PROVIDER_ATTEMPT_TIMEOUT_SECONDS,
    MODEL_RETRY_LIVE_STATES,
    MODEL_RETRY_STATE_CLEARED,
    MODEL_RETRY_STATE_RETRYING,
    MODEL_RETRY_STATE_WAITING_UPSTREAM,
    current_runtime_config_revision,
    exception_chain_display_text,
    exhausted_model_chain_error,
    is_request_shape_error,
    is_retryable_model_error,
    model_retry_backoff_seconds,
    normalize_request_timeout_seconds,
    normalized_retry_count,
    response_requires_fallback,
    response_requires_retry,
    sanitize_terminal_model_error,
    should_fallback_model_error,
    wait_for_model_attempt,
)
from g3ku.providers.provider_factory import build_provider_from_model_key
from g3ku.utils.api_keys import iter_api_key_retry_slots
from main.errors import NodePausedError, TaskPausedError
from main.runtime.model_key_concurrency import ModelKeyConcurrencyController, ModelKeyPermitLease
from main.runtime.model_route import (
    LEASE_OUTCOME_GROUP_EXHAUSTED,
    MODEL_ROUTE_KIND_LOAD_BALANCE,
    MODEL_ROUTE_KIND_MODEL,
    RouteCandidateFilters,
)
from main.runtime.node_turn_controller import NodeTurnLease
from main.runtime.send_token_preflight import estimate_runtime_provider_request_preview_tokens

_MISSING = object()
# 前端折叠态只做视觉截断、点击展开需要全文，因此这里仅做防超大 payload 的宽上限。
_MODEL_RETRY_STATUS_ERROR_CHAR_LIMIT = 4096
# 运行途中改写模型链（`model_config` 工具 / 管理面保存）会让 runtime config
# revision 前进。链重试循环在退避边界检测到 revision 变化时，重新解析当前角色链
# 并按新链重启重试，而不是抛错中止回合。此上限只兜底"链反复变化 + 一直不成功"的
# 病态抖动，正常一次改链只消耗一次。
_MAX_CHAIN_CHANGE_RESTARTS = 12


def _model_retry_status_error_text(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= _MODEL_RETRY_STATUS_ERROR_CHAR_LIMIT:
        return text
    return f"{text[:_MODEL_RETRY_STATUS_ERROR_CHAR_LIMIT - 3].rstrip()}..."


class ChatBackend(Protocol):
    async def chat(
        self,
        *,
        messages: list[dict],
        tools: list[dict] | None,
        model_refs: list[str],
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        parallel_tool_calls: bool | None = None,
        prompt_cache_key: str | None = None,
        node_turn_lease: NodeTurnLease | None = None,
        model_concurrency_controller: ModelKeyConcurrencyController | None = None,
        on_text_delta: Any = None,
        on_reasoning_delta: Any = None,
        on_reasoning_segment: Any = None,
        model_refs_resolver: Any = None,
        single_request_timeout_seconds: float | None = None,
        on_model_retry_status: Any = None,
        required_context_window_tokens: int = 0,
        window_shortfall_compressor: Any = None,
        on_window_shortfall_compressed: Any = None,
        initial_tried_model_refs: list[str] | None = None,
        on_visible_text_reset: Any = None,
    ) -> LLMResponse: ...


@dataclass(frozen=True, slots=True)
class SendModelContextWindowInfo:
    model_key: str
    provider_id: str
    provider_model: str
    resolved_model: str
    context_window_tokens: int
    resolution_error: str = ""


def resolve_send_model_context_window_info(
    *,
    config: Config,
    model_refs: list[str] | None,
    target_windows: list[int] | None = None,
) -> SendModelContextWindowInfo:
    refs = [
        str(item or "").strip()
        for item in list(model_refs or [])
        if str(item or "").strip()
    ]
    model_key = refs[0] if refs else ""
    if not model_key:
        return SendModelContextWindowInfo(
            model_key="",
            provider_id="",
            provider_model="",
            resolved_model="",
            context_window_tokens=0,
            resolution_error="model_refs_empty",
        )
    try:
        target = build_provider_from_model_key(config, model_key)
    except Exception as exc:
        # 身份构造失败与"窗口知不知道"是两根轴：这里只记下身份故障，尺子照算。把窗口
        # 一起判成 0 会撞 `react_loop` 的 `context_window_tokens <= 25000` 硬门，那一跳的
        # 暂停正文指向窗口数字，而真正坏的是密钥。
        target = None
        build_error = str(exc or exc.__class__.__name__).strip() or exc.__class__.__name__
    else:
        build_error = ""
    context_window_tokens = _hop_context_window_tokens(
        config=config,
        refs=refs,
        first_target=target,
        target_windows=target_windows,
    )
    provider_id = str(getattr(target, "provider_id", "") or "").strip() if target is not None else ""
    resolved_model = str(getattr(target, "model_id", "") or "").strip() if target is not None else ""
    provider_model = f"{provider_id}:{resolved_model}" if provider_id and resolved_model else model_key
    if build_error:
        resolution_error = build_error
    elif target is None:
        resolution_error = "context_window_tokens_missing"
    else:
        resolution_error = "" if context_window_tokens > 0 else "context_window_tokens_missing"
    return SendModelContextWindowInfo(
        model_key=model_key,
        provider_id=provider_id,
        provider_model=provider_model if target is not None else "",
        resolved_model=resolved_model,
        context_window_tokens=max(0, int(context_window_tokens or 0)),
        resolution_error=resolution_error,
    )


def _chain_context_window_floor(config: Config, refs: list[str], first_target: Any) -> int:
    """链上所有正数窗口的最小值：只在链首那颗自己读不到窗口时当兜底用。"""
    windows: list[int] = []
    for index, ref in enumerate(refs):
        value = 0
        try:
            managed = config.get_managed_model(ref)
            value = int(getattr(managed, "context_window_tokens", 0) or 0) if managed is not None else 0
        except Exception:
            value = 0
        if value <= 0:
            # 不是受管键（或那份没值）：回落到 provider 记录那一本。
            try:
                target = first_target if index == 0 else build_provider_from_model_key(config, ref)
                raw = dict(getattr(target, "model_parameters", {}) or {}).get("context_window_tokens")
                value = int(raw or 0)
            except Exception:
                value = 0
        if value > 0:
            windows.append(value)
    return min(windows) if windows else 0


def _hop_context_window_tokens(
    *,
    config: Config,
    refs: list[str],
    first_target: Any,
    target_windows: list[int] | None = None,
) -> int:
    """压缩尺子 = **这一发落到的那颗模型**的窗口；落点是组时才是组内最小。

    压缩发生在选择之前，而选择又拿压缩后的体量当筛选条件（`react_loop.py` 把
    `estimated_total_tokens` 填进 `RouteCandidateFilters.required_context_window_tokens`），
    所以"这一跳落到谁"只能预测：`target_windows` 是准入那侧按同一份资格判据给出的**预测组**
    成员窗口，组内取最小（请求一旦超过某颗成员的窗口，准入就不把它授予这一跳，组内可用成员
    随之变少——实盘 10-05 起 6457 跳里有 5 跳 >390,000 ⇒ 一颗 6 成员的组当场只剩 2 颗；攒到
    链上没人塞得下就是 2026-10-12 task:d07d706989b4 的 110 分钟停摆形状）。

    没有组预测（direct 链位、无回合准入的前门与记忆车道）时**不再取整条链最小**：那会把
    链首 500,000 的会话压到链尾 390,000 的口径（实盘 2026-10-13 CEO 链，触发线 296,400 而非
    380,000）。链前进到塞不下的成员由 `required_context_window_tokens` 那条尺寸筛处理（不首发、
    塞得下的全失败后才回头用它），代价按"多前进一位"计，不是按"压错口径"计。

    链首那颗读不到窗口时才退回链级最小：一个 0 会把尺子打到
    `react_loop._NODE_SEND_CONTEXT_WINDOW_HARD_MIN_TOKENS` 硬门以下，等于让一条坏记录
    把该节点的所有后续跳全部拒发。
    """
    positive_targets = [int(item or 0) for item in list(target_windows or []) if int(item or 0) > 0]
    if positive_targets:
        return min(positive_targets)
    try:
        head_window = int(
            dict(getattr(first_target, "model_parameters", {}) or {}).get("context_window_tokens") or 0
        )
    except (TypeError, ValueError):
        head_window = 0
    if head_window > 0:
        return head_window
    return _chain_context_window_floor(config, refs, first_target)


def resolve_send_model_context_window_tokens(
    *,
    config: Config,
    model_refs: list[str] | None,
) -> int:
    """
    Runtime-authoritative context-window resolver for node/runtime sends.

    This deliberately goes through the managed config path (`resolve_chat_target` via
    `build_provider_from_model_key`) rather than role defaults or hard-coded heuristics.
    """

    info = resolve_send_model_context_window_info(config=config, model_refs=model_refs)
    return int(info.context_window_tokens or 0)


def build_send_provider_request_preview(
    *,
    config: Config,
    messages: list[dict],
    tools: list[dict] | None,
    model_refs: list[str],
    tool_choice: str | dict[str, Any] | None = None,
    max_tokens: int | None = None,
    temperature: float | None = None,
    reasoning_effort: str | None = None,
    parallel_tool_calls: bool | None = None,
    prompt_cache_key: str | None = None,
    pad_reasoning: bool | None = None,
) -> dict[str, Any]:
    """
    Shared provider-request preview surface for node/runtime sends.

    This mirrors the arguments that eventually reach the provider `chat(...)` method, but it is
    side-effect free and suitable for token estimation / preflight decisions.
    """

    refs = [str(item or "").strip() for item in list(model_refs or []) if str(item or "").strip()]
    if not refs:
        raise ValueError("model_refs must not be empty")
    target = build_provider_from_model_key(config, refs[0])
    pad = (
        deepseek_reasoning_pad_required(config, refs[0], target)
        if pad_reasoning is None
        else bool(pad_reasoning)
    )
    request_messages = sanitize_provider_messages(messages, pad_reasoning=pad)
    normalized_tools = normalize_openai_tool_definitions(tools)
    stable_prompt_cache_key = str(
        prompt_cache_key
        or build_stable_prompt_cache_key(
            request_messages,
            normalized_tools,
            str(getattr(target, "model_id", "") or ""),
        )
    ).strip()
    return {
        "messages": request_messages,
        "tools": normalized_tools or None,
        "model": str(getattr(target, "model_id", "") or ""),
        "tool_choice": tool_choice if tool_choice is not None else "auto",
        "parallel_tool_calls": parallel_tool_calls,
        "prompt_cache_key": stable_prompt_cache_key or None,
        **_resolve_model_request_parameters(
            target,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        ),
    }


def estimate_send_provider_request_preview_tokens(*, preview_payload: dict[str, Any] | None) -> int:
    """
    Token-estimation helper for send-side request previews.
    """

    payload = dict(preview_payload or {})
    if not payload:
        return 0
    return estimate_runtime_provider_request_preview_tokens(
        provider_request_body=payload,
        request_messages=[
            dict(item)
            for item in list(payload.get("messages") or [])
            if isinstance(item, dict)
        ],
        tool_schemas=[
            dict(item)
            for item in list(payload.get("tools") or [])
            if isinstance(item, dict)
        ],
    )


def _json_compact(value) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, default=str)


def _message_content_signature(message: dict) -> str:
    content = message.get('content')
    if isinstance(content, str):
        return content
    return _json_compact(content)


def _dynamic_appendix_hash(messages: list[dict[str, Any]] | None, *, pad_reasoning: bool = False) -> str:
    normalized = sanitize_provider_messages(messages, pad_reasoning=pad_reasoning)
    if not normalized:
        return ''
    return hashlib.sha256(_json_compact(normalized).encode('utf-8')).hexdigest()


def _request_messages_hash(messages: list[dict[str, Any]] | None, *, pad_reasoning: bool = False) -> str:
    normalized = sanitize_provider_messages(messages, pad_reasoning=pad_reasoning)
    if not normalized:
        return ''
    return hashlib.sha256(_json_compact(normalized).encode('utf-8')).hexdigest()


def _normalize_provider_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in list(tool_calls or []):
        if not isinstance(item, dict):
            continue
        function = item.get('function') if isinstance(item.get('function'), dict) else {}
        name = str(function.get('name') or item.get('name') or '').strip()
        arguments = _MISSING
        for container in (function, item):
            if not isinstance(container, dict):
                continue
            if 'arguments' in container:
                arguments = container.get('arguments')
                break
            if 'args' in container:
                arguments = container.get('args')
                break
        if arguments is _MISSING or arguments is None or not isinstance(arguments, dict | str):
            arguments = {}
        call_id = str(item.get('id') or '').strip()
        payload: dict[str, Any] = {
            'type': 'function',
            'function': {
                'name': name,
                'arguments': arguments,
            },
        }
        if call_id:
            payload['id'] = call_id
        normalized.append(payload)
    return normalized


def sanitize_provider_messages(
    messages: list[dict[str, Any]] | None,
    *,
    pad_reasoning: bool = False,
) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for item in list(messages or []):
        if not isinstance(item, dict):
            continue
        role = str(item.get('role') or '').strip().lower()
        if role not in {'system', 'user', 'assistant', 'tool'}:
            continue
        # 线体不变量：一条请求里 system 至多一份、且必须在首位。严格网关（glm 系
        # /responses 道）对违规直接 400 「no more than one system message」，这条改写把
        # 两条车道与存量记录一起兜住：续跑基线 sidecar 里仍有历史遗留的中段 system 块
        # （实测 164 份 continuity 中 51 份），生产者改成 user 也救不了它们。
        if role == 'system' and sanitized:
            role = 'user'
        payload: dict[str, Any] = {'role': role}
        content = item.get('content')
        if role in {'system', 'user'}:
            payload['content'] = content
            name = str(item.get('name') or '').strip()
            if name:
                payload['name'] = name
            sanitized.append(payload)
            continue
        if role == 'assistant':
            payload['content'] = content
            # 真思考按原位置随行无条件透传；决定「写不写进行」的闸门在落盘点。
            # pad_reasoning 是目标族投影（DeepSeek 思考模式只查字段存在、不查内容）：
            # 缺字段补 ""。哈希 / preflight / 线上体必须同值传入以保持同源，绝不在此
            # 按模型自行判定。
            reasoning = item.get('reasoning_content')
            if isinstance(reasoning, str) and reasoning.strip():
                payload['reasoning_content'] = reasoning
            elif pad_reasoning:
                payload['reasoning_content'] = ''
            reasoning_items = [
                entry
                for entry in list(item.get('reasoning_items') or [])
                if isinstance(entry, dict)
            ]
            if reasoning_items:
                payload['reasoning_items'] = reasoning_items
            thinking_blocks = [
                entry
                for entry in list(item.get('thinking_blocks') or [])
                if isinstance(entry, dict)
            ]
            if thinking_blocks:
                payload['thinking_blocks'] = thinking_blocks
            tool_calls = _normalize_provider_tool_calls(item.get('tool_calls'))
            if tool_calls:
                payload['tool_calls'] = tool_calls
            function_call = item.get('function_call')
            if isinstance(function_call, dict):
                function_name = str(function_call.get('name') or '').strip()
                if function_name:
                    payload['function_call'] = {
                        'name': function_name,
                        'arguments': function_call.get('arguments'),
                    }
            name = str(item.get('name') or '').strip()
            if name:
                payload['name'] = name
            sanitized.append(payload)
            continue
        payload['content'] = content
        tool_call_id = str(item.get('tool_call_id') or '').strip()
        if tool_call_id:
            payload['tool_call_id'] = tool_call_id
        name = str(item.get('name') or '').strip()
        if name:
            payload['name'] = name
        sanitized.append(payload)
    return sanitized


def model_chain_replays_reasoning(config: Config, model_refs: list[str] | None) -> bool:
    """这条请求的思考能否写进 assistant 历史行：解析出的候选链每一位都开启才算允许。

    按整条链而不是按实际应答那一位判定：行一旦落库就会被后续每一跳原样重发，其中包含降级
    到链上其他位的那些跳。按应答位判定会让上一跳的合法形状变成这一跳的畸形请求，而 400/422
    在这里按请求形状错误处理——跳过同模型其余 key、直接前进下一个模型。只读内存里的 managed
    profile，不构造 provider target。
    """
    refs = [str(item or '').strip() for item in list(model_refs or []) if str(item or '').strip()]
    if not refs:
        return False
    profile_of = getattr(config, 'get_model_runtime_profile', None)
    if not callable(profile_of):
        return False
    for ref in refs:
        profile = profile_of(ref)
        if profile is None or not bool(getattr(profile, 'reasoning_context_enabled', False)):
            return False
    return True


def deepseek_api_base_family(api_base: Any) -> bool:
    """api_base 是否落在 DeepSeek 官方域（思考模式硬合同的目标族判据）。"""
    host = (urlparse(str(api_base or '').strip()).hostname or '').lower()
    return 'deepseek.com' in host


def deepseek_reasoning_pad_required(
    config: Config,
    model_ref: str | None,
    target: Any = None,
) -> bool:
    """这一发要不要给 assistant 行补空 reasoning_content：目标族是 DeepSeek 且绑定不拒收。

    DeepSeek 思考模式（默认开）对带 tools 的请求硬校验历史每条 assistant 行带
    reasoning_content，但只查字段存在、不查内容（DSH #11029 / OpenClaw #71050 实测）。
    补空目标限定：flag-off 绑定语义是「网关拒收该字段」，一个字段都不加；profile 解析
    不到按关处理（fail-closed，与写入闸门同口径）。判定结果必须同值喂给哈希 / preflight /
    线上体三处投影，绝不各算各的。目标族＝api_base 官方域 OR wire 模型名以 deepseek 起头
    （后者盖住经网关 served 的 DeepSeek——本机 catalog 全走网关）；发送侧取 target.model_id、
    合同侧经 resolve_chat_target 取同一 resolved_model，两者同源。flag-off 与解析失败一律不补。
    """
    ref = str(model_ref or '').strip()
    if not ref:
        return False
    profile_of = getattr(config, 'get_model_runtime_profile', None)
    if not callable(profile_of):
        return False
    profile = profile_of(ref)
    if profile is None or not bool(getattr(profile, 'reasoning_context_enabled', False)):
        return False
    api_base = str(getattr(target, 'api_base', '') or '').strip()
    if not api_base:
        api_base = str(getattr(getattr(target, 'provider', None), 'api_base', '') or '').strip()
    if not api_base:
        getter = getattr(config, 'get_api_base', None)
        if callable(getter):
            api_base = str(getter(ref) or '').strip()
    if deepseek_api_base_family(api_base):
        return True
    model_id = str(getattr(target, 'model_id', '') or '').strip()
    if not model_id:
        try:
            model_id = str(resolve_chat_target(config, ref).resolved_model or '').strip()
        except Exception:
            return False
    return model_id.lower().startswith('deepseek')


def _tool_signature(tools: list[dict] | None) -> list[dict[str, object]]:
    signatures: list[dict[str, object]] = []
    for item in normalize_openai_tool_definitions(tools):
        function = item.get('function') if isinstance(item.get('function'), dict) else {}
        if not isinstance(function, dict):
            continue
        signatures.append(
            {
                'name': str(function.get('name') or '').strip(),
                'description': str(function.get('description') or '').strip(),
                'parameters': function.get('parameters') if isinstance(function.get('parameters'), dict) else {},
            }
        )
    signatures.sort(key=lambda value: (str(value.get('name') or ''), _json_compact(value.get('parameters') or {})))
    return signatures


def _tool_signature_hash(tools: list[dict] | None) -> str:
    tool_signatures = _tool_signature(tools)
    if not tool_signatures:
        return ''
    return hashlib.sha256(_json_compact(tool_signatures).encode('utf-8')).hexdigest()


def _normalize_model_attempts(attempts: list[LLMModelAttempt] | None) -> list[LLMModelAttempt]:
    normalized_attempts: list[LLMModelAttempt] = []
    for attempt in list(attempts or []):
        normalized_attempts.append(
            LLMModelAttempt(
                model_key=str(getattr(attempt, 'model_key', '') or '').strip(),
                provider_id=str(getattr(attempt, 'provider_id', '') or '').strip(),
                provider_model=str(getattr(attempt, 'provider_model', '') or '').strip(),
                usage=normalize_usage_payload(getattr(attempt, 'usage', None)),
                finish_reason=str(getattr(attempt, 'finish_reason', 'stop') or 'stop'),
                duration_ms=_normalize_optional_ms(getattr(attempt, 'duration_ms', None)),
                first_token_ms=_normalize_optional_ms(getattr(attempt, 'first_token_ms', None)),
                # 负载均衡归属：这张清单是逐字段重建 attempt 的，新字段不报进来就会被静默
                # 归一成哨兵值，落库时看起来像"这一发没有租约"。
                route_index=_normalize_route_slot(getattr(attempt, 'route_index', -1)),
                group_key=str(getattr(attempt, 'group_key', '') or '').strip(),
                quota_bucket_index=_normalize_route_slot(getattr(attempt, 'quota_bucket_index', -1)),
            )
        )
    return normalized_attempts


def _normalize_route_slot(value: Any) -> int:
    """链上格号/桶序号：非数值或负值一律收敛成哨兵 -1（= 这一发没有租约）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return -1
    numeric = int(value)
    return numeric if numeric >= 0 else -1


def _normalize_optional_ms(value: Any) -> float | None:
    """把可选的毫秒数值收敛为 float 或 None（非数值/负值一律视为缺失）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if numeric < 0:
        return None
    return numeric


def build_actual_request_diagnostics(
    *,
    request_messages: list[dict[str, Any]] | None,
    tool_schemas: list[dict[str, Any]] | None = None,
    pad_reasoning: bool = False,
) -> dict[str, object]:
    normalized_request_messages = sanitize_provider_messages(request_messages, pad_reasoning=pad_reasoning)
    return {
        'actual_request_hash': _request_messages_hash(normalized_request_messages, pad_reasoning=pad_reasoning),
        'actual_request_message_count': len(normalized_request_messages),
        'actual_tool_schema_hash': _tool_signature_hash(tool_schemas),
    }


def build_stable_prompt_cache_key(messages: list[dict], tools: list[dict] | None, provider_model: str) -> str:
    _ = tools
    system_prompt = ''
    bootstrap_user = ''
    for message in list(messages or []):
        role = str(message.get('role') or '').strip().lower()
        if role == 'system' and not system_prompt:
            system_prompt = _message_content_signature(message)
            continue
        if role == 'user' and not bootstrap_user:
            bootstrap_user = _message_content_signature(message)
            break
    payload = {
        'system': system_prompt,
        'bootstrap_user': bootstrap_user,
        'provider_model': str(provider_model or '').strip(),
    }
    return hashlib.sha256(_json_compact(payload).encode('utf-8')).hexdigest()


def build_prompt_cache_diagnostics(
    *,
    stable_messages: list[dict] | None,
    dynamic_appendix_messages: list[dict] | None = None,
    tool_schemas: list[dict] | None,
    provider_model: str,
    scope: str,
    prompt_cache_key: str | None = None,
    overlay_text: str | None = None,
    overlay_section_count: int | None = None,
    cache_family_revision: str | None = None,
    stable_prefix_hash: str | None = None,
    dynamic_appendix_hash: str | None = None,
    prompt_lane: str | None = None,
    prefix_invalidation_reason: str | None = None,
    actual_request_messages: list[dict] | None = None,
    actual_tool_schemas: list[dict] | None = None,
    pad_reasoning: bool = False,
) -> dict[str, object]:
    normalized_messages = list(stable_messages or [])
    normalized_tools = list(tool_schemas or []) or None
    normalized_overlay = str(overlay_text or '').strip()
    normalized_overlay_sections = [
        section.strip()
        for section in normalized_overlay.split('\n\n')
        if section.strip()
    ]
    normalized_dynamic_messages = sanitize_provider_messages(dynamic_appendix_messages, pad_reasoning=pad_reasoning)
    if not normalized_dynamic_messages and normalized_overlay:
        normalized_dynamic_messages = [
            {
                'role': 'assistant',
                'content': normalized_overlay,
            }
        ]
    tool_signatures = _tool_signature(normalized_tools)
    resolved_stable_prefix_hash = str(stable_prefix_hash or '').strip() or build_stable_prompt_cache_key(
        normalized_messages,
        normalized_tools,
        str(provider_model or '').strip(),
    )
    resolved_dynamic_appendix_hash = (
        str(dynamic_appendix_hash or '').strip()
        or _dynamic_appendix_hash(normalized_dynamic_messages, pad_reasoning=pad_reasoning)
    )
    normalized_actual_request_messages = sanitize_provider_messages(
        actual_request_messages
        if actual_request_messages is not None
        else [*normalized_messages, *normalized_dynamic_messages],
        pad_reasoning=pad_reasoning,
    )
    normalized_actual_tool_schemas = list(actual_tool_schemas or normalized_tools or []) or None
    tool_signature_hash = _tool_signature_hash(normalized_tools)
    actual_request_diagnostics = build_actual_request_diagnostics(
        request_messages=normalized_actual_request_messages,
        tool_schemas=normalized_actual_tool_schemas,
        pad_reasoning=pad_reasoning,
    )
    return {
        'scope': str(scope or '').strip(),
        'prompt_lane': str(prompt_lane or scope or '').strip(),
        'provider_model': str(provider_model or '').strip(),
        'cache_family_revision': str(cache_family_revision or '').strip(),
        'prefix_invalidation_reason': str(prefix_invalidation_reason or '').strip(),
        'stable_prompt_signature': resolved_stable_prefix_hash,
        'stable_prefix_hash': resolved_stable_prefix_hash,
        'dynamic_appendix_hash': resolved_dynamic_appendix_hash,
        'stable_prefix_message_count': len(normalized_messages),
        'dynamic_appendix_message_count': len(normalized_dynamic_messages),
        'tool_signature_count': len(tool_signatures),
        'tool_signature_hash': tool_signature_hash,
        'overlay_present': bool(normalized_overlay),
        'overlay_section_count': max(
            len(normalized_overlay_sections),
            max(0, int(overlay_section_count or 0)),
        ),
        'overlay_text_hash': (
            hashlib.sha256(normalized_overlay.encode('utf-8')).hexdigest()
            if normalized_overlay
            else ''
        ),
        'prompt_cache_key_hash': (
            hashlib.sha256(str(prompt_cache_key or '').encode('utf-8')).hexdigest()
            if str(prompt_cache_key or '').strip()
            else ''
        ),
        **actual_request_diagnostics,
    }


def build_session_prompt_cache_key(
    *,
    session_key: str,
    provider_model: str,
    scope: str = 'chat',
    stable_messages: list[dict] | None = None,
    tool_schemas: list[dict] | None = None,
    cache_family_revision: str | None = None,
) -> str:
    payload = {
        'scope': str(scope or '').strip() or 'chat',
        'session_key': str(session_key or '').strip(),
        'provider_model': str(provider_model or '').strip(),
        'cache_family_revision': str(cache_family_revision or '').strip(),
    }
    if stable_messages is not None or tool_schemas is not None:
        payload['stable_prompt_signature'] = build_stable_prompt_cache_key(
            list(stable_messages or []),
            list(tool_schemas or []) or None,
            str(provider_model or '').strip(),
        )
    return hashlib.sha256(_json_compact(payload).encode('utf-8')).hexdigest()


def _message_stats(messages: list[dict]) -> tuple[int, int]:
    message_list = list(messages or [])
    try:
        payload = json.dumps(message_list, ensure_ascii=False, default=str)
    except Exception:
        payload = str(message_list)
    return len(message_list), len(payload)


def _resolve_model_request_parameters(
    target,
    *,
    max_tokens: int | None,
    temperature: float | None,
    reasoning_effort: str | None,
) -> dict[str, Any]:
    configured = dict(getattr(target, 'model_parameters', {}) or {})
    if configured.get('max_tokens') is None and getattr(target, 'max_tokens_limit', None) is not None:
        configured['max_tokens'] = getattr(target, 'max_tokens_limit', None)
    if configured.get('temperature') is None and getattr(target, 'default_temperature', None) is not None:
        configured['temperature'] = getattr(target, 'default_temperature', None)
    if not str(configured.get('reasoning_effort') or '').strip() and getattr(target, 'default_reasoning_effort', None) is not None:
        configured['reasoning_effort'] = getattr(target, 'default_reasoning_effort', None)
    resolved: dict[str, Any] = {}
    if max_tokens is not None:
        resolved['max_tokens'] = max(1, int(max_tokens))
    elif configured.get('max_tokens') is not None:
        resolved['max_tokens'] = max(1, int(configured['max_tokens']))
    else:
        resolved['max_tokens'] = max(1, int(DEFAULT_MAX_OUTPUT_TOKENS))
    if temperature is not None:
        resolved['temperature'] = float(temperature)
    elif configured.get('temperature') is not None:
        resolved['temperature'] = float(configured['temperature'])
    explicit_reasoning = normalize_reasoning_effort(reasoning_effort) if str(reasoning_effort or '').strip() else ''
    if explicit_reasoning:
        resolved['reasoning_effort'] = explicit_reasoning
    else:
        configured_reasoning = str(configured.get('reasoning_effort') or '').strip()
        if configured_reasoning:
            resolved['reasoning_effort'] = normalize_reasoning_effort(configured_reasoning)
        else:
            resolved['reasoning_effort'] = DEFAULT_REASONING_EFFORT
    if str(resolved.get('reasoning_effort') or '').strip().lower() == 'none':
        resolved.pop('reasoning_effort', None)
    return resolved


def _build_provider_target_compat(config: Config, model_ref: str, *, api_key_index: int | None = None):
    if api_key_index is None:
        return build_provider_from_model_key(config, model_ref)
    try:
        parameters = inspect.signature(build_provider_from_model_key).parameters
    except (TypeError, ValueError):
        parameters = {}
    if "api_key_index" in parameters:
        return build_provider_from_model_key(config, model_ref, api_key_index=api_key_index)
    return build_provider_from_model_key(config, model_ref)


def _model_chain_request_context_lines(messages: list[dict[str, Any]] | None) -> list[str]:
    for message in list(messages or []):
        if str(message.get("role") or "").strip().lower() != "user":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        text = str(content or "").strip()
        if not text.startswith("{"):
            continue
        try:
            payload = json.loads(text)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        task_id = str(payload.get("task_id") or "").strip()
        node_id = str(payload.get("node_id") or "").strip()
        goal = str(payload.get("goal") or "").strip()
        context_lines: list[str] = []
        if task_id or node_id:
            pair = " ".join(
                part
                for part in [
                    f"task_id={task_id}" if task_id else "",
                    f"node_id={node_id}" if node_id else "",
                ]
                if part
            ).strip()
            if pair:
                context_lines.append(pair)
        if goal:
            context_lines.append(f"goal: {goal}")
        return context_lines
    return []


def _route_slot_display_ref(slots: list[dict[str, Any]], refs: list[str], index: int) -> str:
    """链追踪里「下一个 entry」的显示口径。

    组槽位的成员要等下一圈由均衡器决定，打槽位占位成员会让文案与真实目标不符，读者会
    据此误判组内只有那一个成员在被用。实际成员紧随其后由 `Model node binding rebound` 报出。
    """
    slot = _route_slot_at(slots, index)
    if slot is not None and slot.get("kind") == "load_balance":
        group_key = str(slot.get("group_key") or "").strip()
        return f"group:{group_key or '?'}"
    if 0 <= index < len(refs):
        return str(refs[index] or "")
    return ""


def _log_model_chain_fallback(
    *,
    messages: list[dict[str, Any]] | None,
    model_ref: str,
    next_model_ref: str,
    reason: Any,
) -> None:
    lines = [
        *_model_chain_request_context_lines(messages),
        f"model_ref: {str(model_ref or '').strip()}",
        f"next_model_ref: {str(next_model_ref or '').strip()}",
        f"reason: {str(reason or '').strip()}",
    ]
    logger.warning(
        render_model_chain_trace(
            title="FALLBACK",
            severity="fallback",
            lines=lines,
        )
    )


def _model_error_status_code(error: Any) -> int | None:
    """从异常或 LLMResponse 上取结构化 HTTP 状态；取不到返回 None。

    只信任结构化状态，文本关键字不参与判定（与 `is_request_shape_error` 同一口径）。
    """
    for attr in ("error_status", "status_code", "status"):
        raw = getattr(error, attr, None)
        if raw is None:
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def _build_route_slots(model_routes: Any, *, node_turn_refs: list[str]) -> list[dict[str, Any]]:
    """把 route plan 铺成与 `refs` 下标对齐的槽位表。

    返回空列表表示「没有负载均衡组」，此时 chat 走完全不变的 direct 链。含组时链上每个
    槽位只有一个成员名额，成员由 balancer 的绑定决定，配置顺序不参与选择。
    """
    routes = list(getattr(model_routes, "routes", None) or [])
    if not routes or not any(bool(getattr(route, "is_load_balance", False)) for route in routes):
        return []
    slots: list[dict[str, Any]] = []
    for route in routes:
        is_group = bool(getattr(route, "is_load_balance", False))
        group = getattr(route, "group", None)
        candidates = [str(item or "").strip() for item in tuple(getattr(route, "candidates", ()) or ()) if str(item or "").strip()]
        if is_group:
            first_member = candidates[0] if candidates else ""
            member_windows: dict[str, int] = {}
            for member in list(getattr(group, "members", None) or []):
                member_key = str(getattr(member, "model_key", "") or "").strip()
                if not member_key or not bool(getattr(member, "enabled", True)):
                    continue
                try:
                    member_windows[member_key] = max(0, int(getattr(member, "context_window_tokens", 0) or 0))
                except (TypeError, ValueError):
                    member_windows[member_key] = 0
            slots.append(
                {
                    "kind": "load_balance",
                    "route_index": int(getattr(route, "index", len(slots))),
                    "group_key": str(getattr(route, "group_key", "") or ""),
                    "max_retry_rounds": int(getattr(group, "max_retry_rounds", 1) or 1) if group is not None else 1,
                    "members": candidates,
                    # 声明窗口跟着槽位走：链前进到更窄的组时要按**这个组**的窗口压缩，
                    # 而不是回头再按链首那颗的窗口重算。
                    "member_windows": member_windows,
                    # 占位成员：真正用哪个由准入绑定或组内重绑决定。
                    "placeholder": first_member,
                }
            )
            continue
        model_key = str(getattr(route, "model_key", "") or "").strip()
        slots.append({"kind": "model", "route_index": int(getattr(route, "index", len(slots))), "model_key": model_key})
    if not any(slot["kind"] == "load_balance" for slot in slots):
        return []
    refs = [slot.get("placeholder") or slot.get("model_key") or "" for slot in slots]
    refs = [item for item in refs if item]
    if not refs:
        return []
    # refs 会被调用方就地改写（组槽位换成实际成员），这里直接接管入参 refs。
    node_turn_refs[:] = refs
    return slots


def _direct_refs_from_routes(model_routes: Any) -> list[str]:
    """从 route plan 取出纯 direct 链的有序模型引用；组槽位由 balancer 决定，这里不猜成员。"""
    refs: list[str] = []
    for route in list(getattr(model_routes, "routes", []) or []):
        if bool(getattr(route, "is_load_balance", False)):
            continue
        model_key = str(getattr(route, "model_key", "") or "").strip()
        if model_key:
            refs.append(model_key)
    return refs


def _route_entries_status_payload(slots: list[dict[str, Any]], refs: list[str]) -> list[dict[str, Any]]:
    """retry status 里的「用户配置的 fallback 链」视图。"""
    if not slots:
        return [{'type': MODEL_ROUTE_KIND_MODEL, 'model_key': str(ref)} for ref in list(refs or [])]
    payload: list[dict[str, Any]] = []
    for slot in slots:
        if slot.get('kind') == MODEL_ROUTE_KIND_LOAD_BALANCE:
            payload.append(
                {
                    'type': MODEL_ROUTE_KIND_LOAD_BALANCE,
                    'group_key': str(slot.get('group_key') or ''),
                    'model_keys': [str(item) for item in list(slot.get('members') or [])],
                    'max_retry_rounds': int(slot.get('max_retry_rounds') or 1),
                }
            )
            continue
        payload.append({'type': MODEL_ROUTE_KIND_MODEL, 'model_key': str(slot.get('model_key') or '')})
    return payload


def _route_candidate_status_refs(slots: list[dict[str, Any]], refs: list[str]) -> list[str]:
    """retry status 里 `model_refs` 的兼容口径：候选展开列表，而不是「一槽一位」。

    含组时内部 `refs` 每个组只占一个槽位（槽位内容随绑定变化），旧 UI 读到的仍是这条
    链会用到的全部模型，不会因为组而被压缩成一个。
    """
    if not slots:
        return list(refs or [])
    keys: list[str] = []
    seen: set[str] = set()
    for slot in slots:
        candidates = list(slot.get('members') or []) if slot.get('kind') == MODEL_ROUTE_KIND_LOAD_BALANCE else [slot.get('model_key')]
        for candidate in candidates:
            key = str(candidate or '').strip()
            if key and key not in seen:
                seen.add(key)
                keys.append(key)
    return keys


def _route_slot_at(slots: list[dict[str, Any]], index: int) -> dict[str, Any] | None:
    if not slots:
        return None
    if 0 <= index < len(slots):
        return slots[index]
    return None


def _slot_widest_available_window(slot: dict[str, Any], excluded: set[str] | frozenset[str]) -> int:
    """组里还没试过的成员中最宽的声明窗口；读不到窗口返回 0（判不出来就不压）。"""
    windows = dict(slot.get("member_windows") or {})
    available = [
        max(0, int(window or 0))
        for model_key, window in windows.items()
        if str(model_key or "").strip() and str(model_key) not in excluded
    ]
    return max(available) if available else 0


def _slot_available_members(
    slot: dict[str, Any],
    excluded: set[str] | frozenset[str],
    *,
    min_window: int = 0,
) -> tuple[str, ...]:
    """组里还没试过、声明窗口不小于 `min_window` 的成员：交给压缩 helper 当候选链。

    只取至少能装下目标窗口的成员——把更窄的成员放进 helper 链，会让分块请求在链尾
    再撞一次窗口，白白多烧一轮。
    """
    windows = dict(slot.get("member_windows") or {})
    return tuple(
        str(model_key)
        for model_key, window in windows.items()
        if str(model_key or "").strip()
        and str(model_key) not in excluded
        and int(window or 0) >= int(min_window or 0) > 0
    )


def _slot_max_retry_rounds(slot: dict[str, Any] | None) -> int | None:
    if not slot or slot.get("kind") != "load_balance":
        return None
    try:
        rounds = int(slot.get("max_retry_rounds") or 1)
    except (TypeError, ValueError):
        rounds = 1
    return max(1, rounds)


def _model_round_budget(route_slot: dict[str, Any] | None, base_target: Any) -> int:
    """本模型轮循环的预算：组槽位用组的 `maxRetryRounds`，direct 用绑定的 `retry_count`。

    两条车道都没有内置默认：0＝不重烧（首发那一趟仍然发）。入口与每一轮边界都走这一份，
    槽位表被活刷新换掉之后预算才会跟着换。
    """
    group_budget = _slot_max_retry_rounds(route_slot)
    if group_budget is not None:
        return int(group_budget)
    return normalized_retry_count(getattr(base_target, "retry_count", 0))


class ConfigChatBackend:
    def __init__(self, config: Config):
        self._config = config
        self._model_attempt_timeout_seconds: float | None = DEFAULT_PROVIDER_ATTEMPT_TIMEOUT_SECONDS

    def _normalized_model_attempt_timeout_seconds(self) -> float | None:
        return normalize_request_timeout_seconds(getattr(self, "_model_attempt_timeout_seconds", None))

    def model_configured_request_timeout_seconds(self, model_ref: str | None) -> float | None:
        """模型配置里的 `request_timeout_seconds`（请求超时时间，秒）。

        与 context_window 同源：优先走 provider target 的 `model_parameters`
        （llm-config record 真相，表单保存即时生效），catalog 档案作兜底。
        未配置返回 None，由调用方回退到全局默认（600s）。"""
        key = str(model_ref or "").strip()
        if not key:
            return None
        try:
            target = build_provider_from_model_key(self._config, key)
            raw = dict(getattr(target, "model_parameters", {}) or {}).get("request_timeout_seconds")
            resolved = normalize_request_timeout_seconds(raw)
            if resolved is not None:
                return resolved
        except Exception:
            pass
        try:
            profile = self._config.get_model_runtime_profile(key)
        except Exception:
            return None
        if profile is None:
            return None
        return normalize_request_timeout_seconds(getattr(profile, "request_timeout_seconds", None))

    def recommended_model_response_timeout_seconds(self, *, model_refs: list[str] | None = None) -> float | None:
        """Response-time limit for a single (one-round) provider request.

        No longer accumulated as "attempt timeout x attempts x chain rounds":
        retryable chain retries are unbounded and paced by backoff, so the only
        hard cap left is how long one provider request may take. Resolution
        order: first model in the chain that configures
        `request_timeout_seconds`, else the global default (600s).
        """
        for ref in list(model_refs or []):
            configured = self.model_configured_request_timeout_seconds(ref)
            if configured is not None:
                return configured
        return self._normalized_model_attempt_timeout_seconds()

    @staticmethod
    def _target_context_window_tokens(target: Any) -> int:
        """这颗绑定的声明窗口：读 provider target 的 `model_parameters`（记录那一本真值）。

        与压缩尺子同一来源；读不到（记录没这个字段）返回 0，调用方按"判不出来就不拦"处理。
        """
        raw = dict(getattr(target, "model_parameters", {}) or {}).get("context_window_tokens")
        try:
            return max(0, int(raw or 0))
        except (TypeError, ValueError):
            return 0

    def _degrade_image_blocks_for_target(
        self,
        *,
        target: Any,
        request_messages: list[dict[str, Any]],
        preview_payload: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """这一发的目标模型不收图时，把请求体里的图片块原地换成"路径 + 原因"文本块。

        判据与装配层同源（`g3ku/config/model_manager.image_multimodal_target_decision`），
        按 `target.provider_ref` 这一颗读而不是整条链。咽喉点没有上传记录，路径落
        `(inline)`——它是诚实的占位，不是编出来的路径。
        """
        from g3ku.config.model_manager import image_multimodal_target_decision
        from g3ku.runtime.image_capability import degrade_image_blocks_in_messages

        model_ref = str(getattr(target, "provider_ref", "") or "").strip()
        enabled, display_name = image_multimodal_target_decision(self._config, model_ref)
        if enabled:
            return request_messages
        degraded, degraded_count = degrade_image_blocks_in_messages(
            list(request_messages or []),
            display_name=display_name,
        )
        if not degraded_count:
            return request_messages
        if isinstance(preview_payload, dict):
            # 落盘 artifact 与实发体保持同一份消息，否则取证会读到"发出去了图"的假象。
            preview_payload["messages"] = list(degraded)
        logger.warning(
            "Model {} does not accept images: {} image block(s) degraded to path notes for this request",
            model_ref,
            degraded_count,
        )
        return degraded

    def _resolve_group_slot_ref(
        self,
        *,
        controller: Any,
        lease: Any,
        slot: dict[str, Any],
        model_index: int,
        tried_model_refs: set[str],
        filters: RouteCandidateFilters | None = None,
        force_rebind: bool = False,
    ) -> str | None:
        """该组槽位本次用哪个成员；返回 None 表示这个组给不出可用候选。

        准入阶段已经绑好的成员优先直接复用（它的 permit 就在 lease 上），否则向 balancer
        重绑一次。没有任何准入可依赖时（embedded/web 无 controller）退回槽位占位成员，
        保持旧配置与旧进程形态可读。`filters` 只给"压缩后放宽窗口判据"这一条路径用；
        默认沿用 lease 上准入时的那份要求。
        """
        if controller is None or lease is None:
            member = str(slot.get("placeholder") or "")
            return member if member and member not in tried_model_refs else None
        if not force_rebind:
            bound = getattr(lease, "route_lease", None)
            lease_route_index = int(getattr(lease, "route_index", 0) or 0)
            if (
                bound is not None
                and lease_route_index == int(model_index)
                and str(getattr(lease, "group_key", "") or "") == str(slot.get("group_key") or "")
                and str(getattr(bound, "model_key", "") or "") not in tried_model_refs
            ):
                return str(bound.model_key)
        selected = controller.rebind_turn(
            lease,
            route_index=int(model_index),
            filters=filters,
            excluded_model_keys=frozenset(tried_model_refs),
            rebind_reason="route_entry",
        )
        return str(getattr(selected, "model_key", "") or "") if selected is not None else None

    async def _advance_group_member(
        self,
        *,
        controller: Any,
        lease: Any,
        refs: list[str],
        model_index: int,
        slot: dict[str, Any],
        tried_model_refs: set[str],
        rotation_number: int,
    ) -> bool:
        """组内换下一个未试成员，并沿用同模型轮之间的退避节拍。

        跨模型前进本身零等待，而组预算是每成员一份、跑满就让位，一次 pass 打满整组会变成对着
        分钟级 RPM 窗口的背靠背请求；这里把节拍从模型维度搬到组维度。`rotation_number`
        是本请求在本组内第几次换人，第 1 次用最小退避档。
        """
        if controller is None or lease is None:
            return False
        excluded = frozenset(tried_model_refs)
        members = [str(item or "").strip() for item in list(slot.get("members") or []) if str(item or "").strip()]
        if not [item for item in members if item not in excluded]:
            return False
        delay_seconds = model_retry_backoff_seconds(max(1, int(rotation_number)))
        logger.warning(
            "Model load-balance member {} exhausted in group {}; rotating to another member in {:.1f}s",
            str(refs[model_index] if model_index < len(refs) else ""),
            str(slot.get("group_key") or ""),
            float(delay_seconds or 0.0),
        )
        if delay_seconds:
            await asyncio.sleep(delay_seconds)
        selected = controller.rebind_turn(
            lease,
            route_index=int(model_index),
            excluded_model_keys=excluded,
            rebind_reason="fallback_after_failure",
        )
        if selected is None:
            return False
        refs[model_index] = str(selected.model_key)
        return True

    async def chat(
        self,
        *,
        messages: list[dict],
        tools: list[dict] | None,
        model_refs: list[str],
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        parallel_tool_calls: bool | None = None,
        prompt_cache_key: str | None = None,
        node_turn_lease: NodeTurnLease | None = None,
        model_concurrency_controller: ModelKeyConcurrencyController | None = None,
        on_text_delta: Any = None,
        on_reasoning_delta: Any = None,
        on_reasoning_segment: Any = None,
        model_refs_resolver: Any = None,
        model_routes_supplier: Any = None,
        single_request_timeout_seconds: float | None = None,
        on_model_retry_status: Any = None,
        model_routes: Any = None,
        node_turn_controller: Any = None,
        required_context_window_tokens: int = 0,
        window_shortfall_compressor: Any = None,
        on_window_shortfall_compressed: Any = None,
        initial_tried_model_refs: list[str] | None = None,
        on_visible_text_reset: Any = None,
    ) -> LLMResponse:
        refs = [str(item or '').strip() for item in list(model_refs or []) if str(item or '').strip()]
        if not refs:
            raise ValueError('model_refs must not be empty')
        # 本轮请求体需要的窗口下限（压缩/预检之后的真实体量）。>0 时声明窗口塞不下的
        # 候选先按自己的窗口补压；压不下来或没有压缩器就跳过该成员、前进到下一个。
        # 默认 0 = 不判，helper/评审等没有体量读数的车道保持原行为。
        required_window = max(0, int(required_context_window_tokens or 0))
        # route plan 里出现负载均衡组时，模型序列由 balancer 的绑定驱动；纯 direct 链
        # 沿用现有 refs 走位，行为与改造前一致。
        route_slots = _build_route_slots(model_routes, node_turn_refs=refs)
        # 重试状态里 `model_refs` 继续发扁平候选（兼容旧 UI），同时给出真正的 fallback
        # 链、本次实际试过的模型和当前选中的组，避免把候选数组当成 fallback 顺序。
        route_entries_payload = _route_entries_status_payload(route_slots, refs)
        explicit_attempt_timeout = single_request_timeout_seconds is not None
        request_attempt_timeout_seconds = normalize_request_timeout_seconds(
            single_request_timeout_seconds
            if explicit_attempt_timeout
            else self._model_attempt_timeout_seconds
        )

        def _attempt_timeout_for_target(base_target: Any, ref: str) -> float | None:
            # 超时解析顺序：调用方显式传入 → 该模型配置的 request_timeout_seconds
            # → 全局默认（600s）。链式回退因此天然按各模型自己的超时执行。
            # 直接读已构建 target 的 model_parameters（llm-config record 真相），
            # 避免每个 attempt 重复构建 provider。
            if explicit_attempt_timeout:
                return request_attempt_timeout_seconds
            raw = dict(getattr(base_target, "model_parameters", {}) or {}).get("request_timeout_seconds")
            configured = normalize_request_timeout_seconds(raw)
            if configured is not None:
                return configured
            return request_attempt_timeout_seconds

        def _resolved_model_refs() -> list[str]:
            if not callable(model_refs_resolver):
                return []
            try:
                candidate = model_refs_resolver()
            except Exception:
                return []
            return [str(item or '').strip() for item in list(candidate or []) if str(item or '').strip()]

        def _live_route_plan() -> Any:
            if not callable(model_routes_supplier):
                return None
            try:
                return model_routes_supplier()
            except Exception:
                return None

        def _refreshed_route_chain() -> tuple[list[str], list[dict[str, Any]], Any, bool]:
            """按活配置重建链，返回 (链, 槽位表, plan, 成员列表是否变了)；不写回状态。

            含组的链只认 route plan，并且 refs 与槽位表一起重建：两者必须同长同序
            （一槽一位）。拿候选展开的扁平列表替换 refs 会让 refs 长于槽位，下标 >=
            槽位数的组成员从此查不到槽位，退化成按配置顺序取用的 direct 模型——组内
            least_load 选人、`maxRetryRounds` 预算与换人退避节拍一并失效。

            最后一个判据只回答「成员列表变了没」：槽位表（组预算、成员名册、窗口）是
            无条件交回去的，操作员在重试途中改组定义时，下一轮就该按新值走；只有链的
            成员列表真的变了才需要清已试集合、从链首重新评估。
            """
            if route_slots:
                plan = _live_route_plan()
                if plan is None:
                    return refs, route_slots, model_routes, False
                new_refs: list[str] = []
                new_slots = _build_route_slots(plan, node_turn_refs=new_refs)
                if not new_slots:
                    new_refs = _direct_refs_from_routes(plan)
                    if not new_refs:
                        return refs, route_slots, model_routes, False
                else:
                    # 换人后的成员不能被抹回槽位占位成员，否则已试过的成员会重新占住槽位。
                    for index, slot in enumerate(new_slots):
                        if slot.get("kind") != "load_balance" or index >= len(refs):
                            continue
                        current_ref = str(refs[index] or "")
                        if current_ref and current_ref in list(slot.get("members") or []):
                            new_refs[index] = current_ref
                return new_refs, new_slots, plan, new_refs != refs
            fresh_refs = _resolved_model_refs()
            if fresh_refs and fresh_refs != refs:
                return fresh_refs, route_slots, model_routes, True
            return refs, route_slots, model_routes, False

        def _adopt_route_chain(
            new_refs: list[str],
            new_slots: list[dict[str, Any]],
            new_plan: Any,
        ) -> None:
            """把刷新结果落成在用链：refs、槽位表、plan 与重试 toast 的链视图一起换。"""
            nonlocal refs, route_slots, model_routes, route_entries_payload
            refs = list(new_refs)
            route_slots = new_slots
            model_routes = new_plan
            route_entries_payload = _route_entries_status_payload(new_slots, new_refs)
            # lease 的 route_plan 必须与在用链同步换：rebind_turn 按 lease.route_plan
            # 取组，留在旧 plan 上会让跳内跨组改链（全局或任务覆盖）永远重绑旧组。
            if node_turn_lease is not None and new_plan is not None:
                node_turn_lease.route_plan = new_plan

        last_error: Exception | None = None
        last_response: LLMResponse | None = None
        attempts: list[LLMModelAttempt] = []
        held_turn_lease = node_turn_lease
        start_revision = current_runtime_config_revision()
        retry_status_emitted = False
        # provider 实际请求次数（含 key 轮换/跨模型 fallback/可重试退避的每一发请求）。
        # 前端重试 toast 的 retry_count 用它，避免轮换/单模型轮次的真实请求被少计、
        # 低于实际打到 provider 的次数。
        provider_request_count = 0
        # 上一发请求的模型 ref：用于区分"同模型重发（轮换/可重试轮转）"与"跨模型 fallback"。
        # 只在同模型重发与退避重试时发 toast；跨模型 fallback 属链路正常工作，只计数不发。
        last_request_model_ref = ""
        # 退避重试已发过 status 后，抑制同模型下一发请求在咽喉点的重复发射
        # （退避那次已带"下次重试时间"，再发一发 delay=0 会把它盖掉）。
        suppress_next_request_retry_emission = False
        # 已耗尽预算/已试过的模型 ref：模型前进边界的链刷新后据此跳过，不回头重试。
        tried_model_refs: set[str] = {
            str(item or '').strip()
            for item in list(initial_tried_model_refs or [])
            if str(item or '').strip()
        }
        # 本请求在负载均衡组内已经换过几个成员：决定下一次换人前的退避档位。
        group_member_rotations = 0
        # 链变更重启次数：链在重试途中被改写时按新链重启，此计数跨重启累计，
        # 只兜底病态抖动，不随单模型轮预算重置。
        chain_restart_count = 0
        # 声明窗口塞不下本轮请求体、压缩器也没把它压下来的成员。只用于日志与终态点名；
        # 不再有"塞得下的成员全失败后回头强发最宽一颗"的第二轮。
        window_skipped: list[dict[str, Any]] = []
        # 最近一次 _fit_body_to_window 失败的原因（成功时清空）。压缩器返回带 failure
        # 的 dict 时带上 chunk 号/provider 原文；没有就落通用原因。
        window_fit_last_failure: dict[str, Any] = {}
        # 按候选窗口压缩过的请求体：键是目标窗口。同一跳里多个成员共用一档窗口时只压一次；
        # 压缩失败的档也缓存下来，避免对同一档反复烧压缩 helper。
        window_shortfall_cache: dict[int, dict[str, Any] | None] = {}

        def _window_skip_summary() -> str:
            """终态点名：required / 最宽声明 / 每个被跳过成员及其压缩失败原因。"""
            widest_declared = max(
                (int(item.get("declared_window_tokens") or 0) for item in window_skipped),
                default=0,
            )
            required = (
                int(window_skipped[0].get("required_window_tokens") or required_window)
                if window_skipped
                else int(required_window)
            )
            parts: list[str] = []
            for item in window_skipped:
                piece = (
                    f"{str(item.get('model_ref') or '?')}:"
                    f"declared={int(item.get('declared_window_tokens') or 0)}:"
                    f"{str(item.get('reason_kind') or 'compression_failed')}"
                )
                chunk_index = int(item.get("chunk_index") or 0)
                if chunk_index > 0:
                    piece += f":chunk {chunk_index}/{int(item.get('chunk_planned') or 0)}"
                detail = str(item.get("detail") or "").strip()
                if detail:
                    piece += f":{detail[:200]}"
                parts.append(piece)
            return (
                f"required={required} widest_declared={int(widest_declared)} "
                f"[{'; '.join(parts) if parts else '-'}]"
            )

        async def _fit_body_to_window(
            *,
            target_window_tokens: int,
            model_ref: str,
            candidate_refs: tuple[str, ...] = (),
        ) -> bool:
            """把请求体压到 `target_window_tokens` 以内；成功返回 True 并就地替换 `messages`。

            窗口不再是"拒收候选"的理由：链前进到更窄的档时，用那一档的窗口重做一次分片
            压缩再发。压缩器由调用方（前门/节点）注入；没有压缩器、压完仍塞不下或压缩器
            返回 failure 时返回 False，调用方按"当前成员失败"跳过并前进到下一个成员。
            """
            nonlocal messages, required_window, window_fit_last_failure
            window_fit_last_failure = {}
            if not callable(window_shortfall_compressor):
                window_fit_last_failure = {
                    "kind": "no_compressor",
                    "detail": "window_shortfall_compressor is not callable",
                    "model_ref": str(model_ref or ""),
                }
                return False
            target = max(0, int(target_window_tokens or 0))
            if target <= 0 or required_window <= 0 or target >= required_window:
                window_fit_last_failure = {
                    "kind": "invalid_target",
                    "detail": f"target={target} required={int(required_window)}",
                    "model_ref": str(model_ref or ""),
                }
                return False
            required_before = int(required_window)
            if target not in window_shortfall_cache:
                try:
                    compressed = window_shortfall_compressor(
                        [dict(item) for item in list(messages or []) if isinstance(item, dict)],
                        target,
                        str(model_ref or ""),
                        tuple(candidate_refs),
                    )
                    if inspect.isawaitable(compressed):
                        compressed = await compressed
                except asyncio.CancelledError:
                    raise
                except (TaskPausedError, NodePausedError):
                    # 压缩 helper 跑在回合里：暂停/取消是控制流，不能被"压缩失败"吞成
                    # 一次普通 fallback。
                    raise
                except Exception as exc:
                    logger.warning(
                        "Model window shortfall compression failed: model={} target_window={} "
                        "error={}",
                        str(model_ref or ""),
                        target,
                        str(exc or exc.__class__.__name__),
                    )
                    # 压缩器自身没归类的异常 = 系统错误：停止，不冒充 provider fallback。
                    raise
                window_shortfall_cache[target] = compressed if isinstance(compressed, dict) else None
            compressed = window_shortfall_cache.get(target)
            if not isinstance(compressed, dict):
                window_fit_last_failure = {
                    "kind": "compression_failed",
                    "detail": "",
                    "model_ref": str(model_ref or ""),
                }
                return False
            failure = compressed.get("failure")
            if isinstance(failure, dict):
                window_fit_last_failure = {
                    **dict(failure),
                    "model_ref": str(failure.get("model_ref") or model_ref or ""),
                }
                failure_kind = str(window_fit_last_failure.get("kind") or "").strip()
                if failure_kind in {"system", "capacity"}:
                    # 系统/配置错误：按裁决停止，不冒充 provider fallback。
                    raise RuntimeError(
                        f"window compression {failure_kind} for {str(model_ref or '')}: "
                        f"{str(window_fit_last_failure.get('detail') or '')[:300]}"
                    )
                return False
            compressed_messages = compressed.get("messages")
            if not isinstance(compressed_messages, list) or not compressed_messages:
                window_fit_last_failure = {
                    "kind": "compression_failed",
                    "detail": "compressor returned no messages",
                    "model_ref": str(model_ref or ""),
                }
                return False
            try:
                compressed_tokens = max(0, int(compressed.get("estimated_tokens") or 0))
            except (TypeError, ValueError):
                window_fit_last_failure = {
                    "kind": "compression_failed",
                    "detail": "invalid estimated_tokens",
                    "model_ref": str(model_ref or ""),
                }
                return False
            if compressed_tokens <= 0 or compressed_tokens > target:
                window_fit_last_failure = {
                    "kind": "compression_failed",
                    "detail": f"estimated_tokens={compressed_tokens} target={target}",
                    "model_ref": str(model_ref or ""),
                }
                return False
            messages = [dict(item) for item in compressed_messages if isinstance(item, dict)]
            required_window = compressed_tokens
            window_fit_last_failure = {}
            logger.warning(
                "Model window shortfall compressed to candidate window: model={} target_window={} "
                "required_before={} required_after={} compression_mode={} chunks={}",
                str(model_ref or ""),
                target,
                required_before,
                compressed_tokens,
                str(compressed.get("compression_mode") or ""),
                int(compressed.get("chunk_count") or 0),
            )
            if callable(on_window_shortfall_compressed):
                try:
                    notified = on_window_shortfall_compressed(
                        {
                            "messages": [dict(item) for item in messages],
                            "estimated_tokens": compressed_tokens,
                            "required_before": required_before,
                            "target_window_tokens": target,
                            "model_ref": str(model_ref or ""),
                            "compression_mode": str(compressed.get("compression_mode") or ""),
                            "chunk_count": int(compressed.get("chunk_count") or 0),
                            "chunk_failed_count": int(compressed.get("chunk_failed_count") or 0),
                        }
                    )
                    if inspect.isawaitable(notified):
                        await notified
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning(
                        "Model window shortfall notification failed: model={} target_window={}",
                        str(model_ref or ""),
                        target,
                    )
            return True

        async def _emit_model_retry_status(status: dict[str, Any]) -> None:
            nonlocal retry_status_emitted
            if not callable(on_model_retry_status):
                return
            if str(status.get("state") or "").strip() in MODEL_RETRY_LIVE_STATES:
                retry_status_emitted = True
            try:
                result = on_model_retry_status(dict(status))
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.debug("Model retry status callback failed")

        def _waiting_upstream_status(info: dict[str, Any]) -> dict[str, Any]:
            # 上游一直在滴分片、却没有任何载荷可给界面：这不是重试（没失败过），所以不带
            # error_message 与重试时刻，只给"等了多久 + 收了多少分片"两个可数的读数。
            return {
                "state": MODEL_RETRY_STATE_WAITING_UPSTREAM,
                "retry_count": provider_request_count,
                "chain_round": rounds_used,
                "waiting_seconds": int(info.get("waiting_seconds") or 0),
                "chunk_count": int(info.get("chunk_count") or 0),
                "chunk_kinds": str(info.get("chunk_kinds") or ""),
                "model_refs": _route_candidate_status_refs(route_slots, refs),
                "route_entries": list(route_entries_payload),
                "attempted_model_keys": sorted(tried_model_refs),
                "selected_group_key": str((route_slot or {}).get("group_key") or ''),
                "delay_seconds": 0.0,
            }

        async def _notice_upstream_wait(info: dict[str, Any]) -> None:
            if bool(info.get("cleared")):
                await _emit_model_retry_status({"state": MODEL_RETRY_STATE_CLEARED})
                return
            await _emit_model_retry_status(_waiting_upstream_status(info))

        try:
            # 发送前先做一次活解析（与旧首轮行为一致）：拿到调用前刚发生的链变更。
            previous_refs = list(refs)
            fresh_refs, fresh_slots, fresh_plan, chain_changed = _refreshed_route_chain()
            _adopt_route_chain(fresh_refs, fresh_slots, fresh_plan)
            if chain_changed:
                logger.info(
                    "Model chain refreshed before first model: {} -> {}",
                    ", ".join(previous_refs),
                    ", ".join(refs),
                )
            model_index = 0
            slot_tried_refs: set[str] = set()
            last_slot_index = -1
            while True:
                if model_index != last_slot_index:
                    # 每个路由槽位独立记账：别的槽位试过的成员不应让这个槽位消失。
                    slot_tried_refs.clear()
                    last_slot_index = model_index
                if model_index >= len(refs):
                    break
                ref = refs[model_index]
                route_slot = _route_slot_at(route_slots, model_index)
                if route_slot is not None and route_slot["kind"] == "load_balance":
                    chosen = self._resolve_group_slot_ref(
                        controller=node_turn_controller,
                        lease=node_turn_lease,
                        slot=route_slot,
                        model_index=model_index,
                        tried_model_refs=slot_tried_refs,
                    )
                    if chosen is None:
                        # 组给不出成员时先分清原因：若只是声明窗口塞不下，就按这一组最宽的
                        # 可用成员窗口压一次请求体，再用压完的体量重绑；容量/成员耗尽的组
                        # 不会进压缩（最宽窗口仍 >= 本轮体量）。
                        fit_window = _slot_widest_available_window(route_slot, tried_model_refs)
                        if fit_window and await _fit_body_to_window(
                            target_window_tokens=fit_window,
                            model_ref=ref,
                            candidate_refs=_slot_available_members(
                                route_slot,
                                tried_model_refs,
                                min_window=fit_window,
                            ),
                        ):
                            chosen = self._resolve_group_slot_ref(
                                controller=node_turn_controller,
                                lease=node_turn_lease,
                                slot=route_slot,
                                model_index=model_index,
                                tried_model_refs=slot_tried_refs,
                                filters=RouteCandidateFilters(
                                    required_context_window_tokens=int(required_window),
                                ),
                            )
                    if chosen is None:
                        # 这个组给不出任何成员（全容量满 / 全被过滤 / 全已试过）：按链前进。
                        tried_model_refs.add(ref)
                        model_index += 1
                        continue
                    ref = chosen
                    refs[model_index] = ref
                tried_model_refs.add(ref)
                slot_tried_refs.add(ref)
                try:
                    base_target = build_provider_from_model_key(self._config, ref)
                except Exception as exc:
                    last_error = exc
                    if should_fallback_model_error(exc) and model_index < len(refs) - 1:
                        _log_model_chain_fallback(
                            messages=messages,
                            model_ref=ref,
                            next_model_ref=_route_slot_display_ref(route_slots, refs, model_index + 1),
                            reason=exc,
                        )
                        model_index += 1
                        continue
                    if should_fallback_model_error(exc):
                        profile = self._config.get_model_runtime_profile(ref)
                        raise exhausted_model_chain_error(
                            exc,
                            retry_on=list(profile.retry_on) if profile is not None else None,
                            model_chain=list(refs),
                        ) from exc
                    raise
                declared_window = self._target_context_window_tokens(base_target)
                if required_window > 0 and 0 < declared_window < required_window:
                    # 这一位塞不下本轮请求体：先按这颗自己的窗口压一次再发；压不下去时
                    # 才退回旧语义（留到塞得下的成员试完再兜底），不让尺寸判据把整跳
                    # 打成"链耗尽"。
                    if await _fit_body_to_window(
                        target_window_tokens=declared_window,
                        model_ref=ref,
                        candidate_refs=(str(ref),),
                    ):
                        tried_model_refs.discard(ref)
                        continue
                    if not any(str(item.get("model_ref") or "") == ref for item in window_skipped):
                        window_skipped.append(
                            {
                                "model_index": int(model_index),
                                "model_ref": str(ref),
                                "declared_window_tokens": int(declared_window),
                                "required_window_tokens": int(required_window),
                                "reason_kind": str(
                                    window_fit_last_failure.get("kind") or "compression_failed"
                                ),
                                "detail": str(window_fit_last_failure.get("detail") or ""),
                                "chunk_index": int(window_fit_last_failure.get("chunk_index") or 0),
                                "chunk_planned": int(window_fit_last_failure.get("chunk_planned") or 0),
                            }
                        )
                        logger.warning(
                            "Model window compression failed; skipping member: model={} "
                            "declared_window={} required_window={} reason={} chunk={}/{} detail={}",
                            str(ref),
                            int(declared_window),
                            int(required_window),
                            str(window_fit_last_failure.get("kind") or "compression_failed"),
                            int(window_fit_last_failure.get("chunk_index") or 0),
                            int(window_fit_last_failure.get("chunk_planned") or 0),
                            str(window_fit_last_failure.get("detail") or "")[:300],
                        )
                    model_index += 1
                    continue
                configured_api_key_indexes = getattr(base_target, "api_key_indexes", None)
                if configured_api_key_indexes is None:
                    api_key_indexes = list(range(max(1, int(getattr(base_target, "api_key_count", 0) or 0))))
                else:
                    api_key_indexes = [int(item) for item in configured_api_key_indexes]
                if int(getattr(base_target, "api_key_count", 0) or 0) > 0 and not api_key_indexes:
                    raise RuntimeError(f"All configured API keys are disabled for model {ref}")
                # 准入已经握着这颗 permit 的 key：把那一把排到轮序最前，第一次 attempt
                # 才会命中 `use_held_turn_permit` 并消费它，而不是再 acquire 第二颗。
                if api_key_indexes and (
                    node_turn_lease is not None
                    and node_turn_lease.initial_model_permit is not None
                    and str(node_turn_lease.model_ref or "") == str(ref)
                ):
                    held_key_index = int(node_turn_lease.key_index)
                    if held_key_index in api_key_indexes:
                        api_key_indexes = [held_key_index] + [item for item in api_key_indexes if item != held_key_index]
                # 本模型的可重试轮数预算：direct 链按字面用绑定 retry_count（0＝不重烧）。
                # 负载均衡组不继承成员 catalog 的值，否则 9999999 这类配置会让该成员永远
                # 不让位、组内平级 fallback 失效。同一份判据在每轮边界重读一次，组预算被
                # 改值时这一发才追得上。
                budget_rounds = _model_round_budget(route_slot, base_target)
                model_retry_on = list(getattr(base_target, "retry_on", []) or [])
                pad_reasoning = deepseek_reasoning_pad_required(self._config, ref, base_target)
                preview_payload = build_send_provider_request_preview(
                    config=self._config,
                    messages=messages,
                    tools=tools,
                    model_refs=[ref],
                    tool_choice=tool_choice,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    reasoning_effort=reasoning_effort,
                    parallel_tool_calls=parallel_tool_calls,
                    prompt_cache_key=prompt_cache_key,
                    pad_reasoning=pad_reasoning,
                )
                request_messages = sanitize_provider_messages(
                    preview_payload.get("messages"), pad_reasoning=pad_reasoning
                )
                request_tools = list(preview_payload.get("tools") or []) or None
                # 图片能力按**这一发落到的这颗模型**判：装配层（前门/节点拼图道）手里有上传
                # 路径，能就地给出"路径 + 原因"；这里兜住其余车道与"链前进到不收图的成员"。
                # 降级不抛错、也不让链前进——收不收图与"该用哪颗模型"是两条独立判断，混在
                # 一起会让一次带图请求把整条链烧穿。
                request_messages = self._degrade_image_blocks_for_target(
                    target=base_target,
                    request_messages=request_messages,
                    preview_payload=preview_payload,
                )
                rounds_used = 0
                model_last_error: Exception | None = None
                model_last_response: LLMResponse | None = None
                model_last_failure_reason: Any = None
                advance_to_next_model = False
                restart_with_refreshed_chain = False
                while True:  # 本模型轮循环：一轮 = 完整轮过该模型所有 key
                    round_retryable_failed = False
                    last_failure_was_stream_truncation = False
                    # 单轮 = 每个 key 各试一次（retry_count=0 → 单趟 key 遍历）；
                    # 可重试错误的重跑由外层轮预算驱动，不走 slot 轮次。
                    for slot in iter_api_key_retry_slots(api_key_count=getattr(base_target, "api_key_count", 0), retry_count=0, key_indexes=api_key_indexes):
                        target = base_target
                        request_message_count, request_message_chars = _message_stats(request_messages)
                        permit_lease: ModelKeyPermitLease | None = None
                        attempt_visible_text_streamed = False
                        use_held_turn_permit = bool(
                            held_turn_lease is not None
                            and held_turn_lease.initial_model_permit is not None
                            and str(ref or '').strip() == str(held_turn_lease.model_ref or '').strip()
                            and int(slot.key_index) == int(held_turn_lease.key_index)
                            and int(slot.attempt_number) == 1
                        )
                        try:
                            selected_api_key_index = int(held_turn_lease.key_index) if use_held_turn_permit and held_turn_lease is not None else int(slot.key_index)
                            target = _build_provider_target_compat(
                                self._config,
                                ref,
                                api_key_index=selected_api_key_index,
                            )
                            attempt_timeout_seconds = _attempt_timeout_for_target(base_target, ref)
                            if use_held_turn_permit and held_turn_lease is not None:
                                permit_lease = held_turn_lease.initial_model_permit
                                held_turn_lease.initial_model_permit = None
                                # permit 归这次 attempt 所有：从 balancer 的 route lease 上
                                # 摘下来，避免 attempt 释放之后 lease 再释放一次（双减）。
                                route_lease = getattr(held_turn_lease, "route_lease", None)
                                if route_lease is not None and getattr(route_lease, "permit", None) is permit_lease:
                                    route_lease.permit = None
                            elif model_concurrency_controller is not None:
                                permit_lease = await model_concurrency_controller.acquire_specific(
                                    model_ref=target.provider_ref,
                                    key_index=selected_api_key_index,
                                )

                            def _provider_text_delta_callback(text: Any) -> Any:
                                nonlocal attempt_visible_text_streamed
                                normalized_text = str(text or "")
                                if not normalized_text:
                                    return None
                                attempt_visible_text_streamed = True
                                if on_text_delta is None:
                                    return None
                                return on_text_delta(normalized_text)

                            def _provider_reasoning_delta_callback(text: Any) -> Any:
                                # 刻意不碰 attempt_visible_text_streamed：思考分片不算"正文已投出"。
                                # 一旦置真，:1602 那条"正文已流出就不换槽"的纪律会把纯思考跳的
                                # StreamIncomplete 容灾车道堵掉。
                                normalized_text = str(text or "")
                                if not normalized_text or on_reasoning_delta is None:
                                    return None
                                return on_reasoning_delta(normalized_text)

                            provider_kwargs = {
                                **dict(preview_payload or {}),
                                'messages': request_messages,
                                'tools': request_tools,
                                'model': target.model_id,
                                'request_timeout_seconds': attempt_timeout_seconds,
                            }
                            if on_text_delta is not None and bool(getattr(target.provider, 'supports_streaming', False)):
                                provider_kwargs['on_text_delta'] = _provider_text_delta_callback
                            if (
                                on_reasoning_delta is not None
                                and bool(getattr(target.provider, 'supports_streaming', False))
                                and bool(getattr(target.provider, 'supports_reasoning_delta_streaming', False))
                            ):
                                provider_kwargs['on_reasoning_delta'] = _provider_reasoning_delta_callback
                            if bool(getattr(target.provider, 'supports_upstream_wait_notice', False)):
                                provider_kwargs['on_upstream_wait'] = _notice_upstream_wait
                            outer_attempt_timeout_seconds = None if bool(getattr(target.provider, 'manages_request_timeout_internally', False)) else attempt_timeout_seconds
                            # 咽喉点统计真实请求次数：除第一发外的每次请求都是一次重试。
                            # 同模型重发（轮换/可重试轮转）在此发 retrying status；跨模型
                            # fallback 只计数不发（属链路正常工作）；退避重试已在退避分支
                            # 发过、此处按 suppress 跳过。
                            current_model_ref = str(ref or '').strip()
                            if provider_request_count >= 1:
                                if suppress_next_request_retry_emission:
                                    suppress_next_request_retry_emission = False
                                elif current_model_ref == last_request_model_ref:
                                    await _emit_model_retry_status(
                                        {
                                            "state": MODEL_RETRY_STATE_RETRYING,
                                            "retry_count": provider_request_count,
                                            "chain_round": rounds_used + 1,
                                            "error_message": _model_retry_status_error_text(
                                                str(model_last_failure_reason or "")
                                            ),
                                            "model_refs": _route_candidate_status_refs(route_slots, refs),
                                            "route_entries": list(route_entries_payload),
                                            "attempted_model_keys": sorted(tried_model_refs),
                                            "selected_group_key": str(
                                                (route_slot or {}).get('group_key') or ''
                                            ),
                                            "delay_seconds": 0.0,
                                            "last_retry_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                            "next_retry_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                        }
                                    )
                            provider_request_count += 1
                            last_request_model_ref = current_model_ref
                            # 负载均衡观测的唯一上报点：这一发真的要打到 provider 了。
                            if node_turn_controller is not None:
                                node_turn_controller.record_route_request_start(node_turn_lease)
                            attempt_started_monotonic = time.perf_counter()
                            if callable(on_reasoning_segment):
                                # 每一发都是一段新的思考：思考文本是按 attempt 产生的，
                                # 同跳重发/换链必须让前端丢掉上一段重计，否则两条道会叠两份。
                                segment_result = on_reasoning_segment()
                                if inspect.isawaitable(segment_result):
                                    await segment_result
                            response = await wait_for_model_attempt(
                                target.provider.chat(
                                    **provider_kwargs,
                                ),
                                timeout_seconds=outer_attempt_timeout_seconds,
                                model_ref=str(getattr(target, "provider_ref", ref) or ref),
                                provider_id=str(getattr(target, "provider_id", "") or ""),
                                provider_model=str(getattr(target, "model_id", "") or ""),
                                key_index=selected_api_key_index,
                            )
                            attempt_duration_ms = max(
                                0.0, (time.perf_counter() - attempt_started_monotonic) * 1000.0
                            )
                            attempt_first_token_ms = _normalize_optional_ms(
                                getattr(response, 'first_token_ms', None)
                            )
                        except Exception as exc:
                            last_error = model_last_error = exc
                            model_last_response = None
                            model_last_failure_reason = exception_chain_display_text(exc)
                            if node_turn_controller is not None:
                                node_turn_controller.record_route_outcome(
                                    node_turn_lease,
                                    status_code=_model_error_status_code(exc),
                                    error_text=model_last_failure_reason,
                                )
                            if attempt_visible_text_streamed:
                                raise
                            if is_request_shape_error(exc):
                                # 请求形状错误（结构化 400/422）：换 key 修不了畸形
                                # payload，直接切下一模型，不消耗重试轮。
                                advance_to_next_model = True
                                break
                            if not should_fallback_model_error(exc):
                                raise  # 内部运行时错误 / API key 配置错误直接上抛
                            if is_retryable_model_error(exc, retry_on=target.retry_on):
                                round_retryable_failed = True
                                last_failure_was_stream_truncation = False
                                continue  # 轮内继续轮过该模型下一个 key
                            continue  # 非可重试：每个 key 各试一次，轮完切下一模型
                        finally:
                            if permit_lease is not None and model_concurrency_controller is not None:
                                model_concurrency_controller.release(permit_lease)
                        response.usage = normalize_usage_payload(response.usage)
                        response.request_message_count = request_message_count
                        response.request_message_chars = request_message_chars
                        response.reasoning_context_allowed = model_chain_replays_reasoning(
                            self._config, refs
                        )
                        response_attempts = _normalize_model_attempts(response.attempts)
                        if not response_attempts:
                            response_attempts = [
                                LLMModelAttempt(
                                    model_key=target.provider_ref,
                                    provider_id=target.provider_id,
                                    provider_model=target.model_id,
                                    usage=dict(response.usage or {}),
                                    finish_reason=str(response.finish_reason or 'stop'),
                                )
                            ]
                        # 耗时归属：同一次 provider 请求产生的 attempt 共享该请求的墙钟耗时；
                        # 首 token 耗时只有 provider 的流式诊断能给（非流式请求保持 None）。
                        bound_route_lease = getattr(node_turn_lease, 'route_lease', None)
                        for attempt in response_attempts:
                            if attempt.duration_ms is None:
                                attempt.duration_ms = attempt_duration_ms
                            if attempt.first_token_ms is None and attempt_first_token_ms is not None:
                                attempt.first_token_ms = attempt_first_token_ms
                            # 负载均衡归属：只有这一发确实打在**当前绑定的那颗成员**上才盖章，
                            # 否则保持哨兵——那意味着这一发不是这个租约服务的（direct 模型、
                            # 前门/辅助车道无租约），写成别的档就是把观测造假。
                            if (
                                bound_route_lease is not None
                                and str(getattr(bound_route_lease, 'model_key', '') or '') == str(attempt.model_key or '')
                            ):
                                attempt.route_index = int(bound_route_lease.route_index)
                                attempt.group_key = str(bound_route_lease.group_key or '')
                                attempt.quota_bucket_index = int(getattr(bound_route_lease, 'quota_bucket_index', -1))
                        attempts.extend(response_attempts)
                        response.attempts = list(attempts)
                        response.visible_text_streamed = bool(
                            getattr(response, 'visible_text_streamed', False) or attempt_visible_text_streamed
                        )
                        last_response = response
                        retryable_response = response_requires_retry(response, retry_on=target.retry_on)
                        fallback_response = response_requires_fallback(response)
                        if not fallback_response:
                            if node_turn_controller is not None:
                                # 成功终态：清掉该成员的连续不可用计数，但保留 RPM 观测。
                                node_turn_controller.record_route_outcome(node_turn_lease)
                            return response  # 成功终态（或内部错误响应按原样返回）
                        if str(getattr(response, "error_kind", "") or "").strip() == "StreamIncomplete":
                            # 断流不续写：已经流出去的正文按"不留中途文本"丢弃，清空可见
                            # 气泡后同模型重发；预算 = max(2, retry_count) 并加硬帽，
                            # 跑满再降级到下一颗。可见文本只有真接到 on_text_delta 才算，
                            # 节点车道的 provider 标记不算（没人看见过它）。
                            model_last_response = response
                            model_last_error = None
                            model_last_failure_reason = str(
                                response.error_text or response.content or response.finish_reason or ""
                            )
                            if node_turn_controller is not None:
                                node_turn_controller.record_route_outcome(
                                    node_turn_lease,
                                    status_code=_model_error_status_code(response),
                                    error_text=model_last_failure_reason,
                                )
                            if callable(on_visible_text_reset) and callable(on_text_delta) and attempt_visible_text_streamed:
                                try:
                                    reset_result = on_visible_text_reset()
                                    if inspect.isawaitable(reset_result):
                                        await reset_result
                                except Exception as reset_exc:
                                    logger.warning(
                                        "Visible text reset failed before stream retry: {}", reset_exc
                                    )
                            round_retryable_failed = True
                            last_failure_was_stream_truncation = True
                            continue  # 轮内继续轮过该模型下一个 key
                        if callable(on_text_delta) and response.visible_text_streamed:
                            # 只有"文字真的外发给了可见 sink"（CEO/渠道的流式投递）才禁止透明
                            # 换槽：重发会把同一篇半截回答再投一遍。节点车道不接 on_text_delta，
                            # 那里的 visible_text_streamed 只代表 provider 收到过文字分片、没有
                            # 任何人看到过它——按原样拦会把断流换槽只覆盖到"纯思考段被掐"那一半。
                            return response  # 已出现可见流式文本：不做透明重试/回退
                        model_last_response = response
                        model_last_error = None
                        model_last_failure_reason = str(response.error_text or response.content or response.finish_reason or "")
                        if node_turn_controller is not None:
                            node_turn_controller.record_route_outcome(
                                node_turn_lease,
                                status_code=_model_error_status_code(response),
                                error_text=model_last_failure_reason,
                            )
                        if is_request_shape_error(response):
                            advance_to_next_model = True
                            break
                        if retryable_response:
                            round_retryable_failed = True
                            last_failure_was_stream_truncation = False
                        continue  # 轮内继续轮过该模型下一个 key
                    if advance_to_next_model:
                        break
                    rounds_used += 1
                    # 每一轮之前先看活配置：槽位表（组预算、成员名册、声明窗口）无条件采纳，
                    # 只有链的成员列表真的变了才重启整条链。判据刻意放在预算比较之前——旧的
                    # 预算小时那扇门根本进不去（调大追不上），旧预算大时会按旧值一路烧完。
                    if current_runtime_config_revision() != start_revision:
                        previous_refs = list(refs)
                        refreshed_refs, refreshed_slots, refreshed_plan, chain_refreshed = _refreshed_route_chain()
                        _adopt_route_chain(refreshed_refs, refreshed_slots, refreshed_plan)
                        start_revision = current_runtime_config_revision()
                        # 在用槽位跟着新槽位表走，预算才会当场改值。
                        route_slot = _route_slot_at(route_slots, model_index)
                        if route_slot is not None and route_slot["kind"] == "load_balance":
                            budget_rounds = _model_round_budget(route_slot, base_target)
                        if chain_refreshed and chain_restart_count < _MAX_CHAIN_CHANGE_RESTARTS:
                            # 链在重试途中被改写：按新链重启重试，而不是抛错中止回合。
                            chain_restart_count += 1
                            logger.warning(
                                "Model chain changed during retry; restarting chain {} -> {} (restart {}/{})",
                                ", ".join(previous_refs),
                                ", ".join(refreshed_refs),
                                chain_restart_count,
                                _MAX_CHAIN_CHANGE_RESTARTS,
                            )
                            # 新链等价于新的一轮预算账本：清掉已试集合，让新链里
                            # 之前被跳过的模型重新获得机会。
                            tried_model_refs.clear()
                            restart_with_refreshed_chain = True
                            break
                    effective_round_budget = (
                        max(2, budget_rounds)
                        if last_failure_was_stream_truncation
                        else budget_rounds
                    )
                    if round_retryable_failed and rounds_used < effective_round_budget:
                        delay_seconds = 0.0
                        if node_turn_controller is not None:
                            retry_after = getattr(node_turn_controller, "retry_after_seconds", None)
                            if callable(retry_after):
                                delay_seconds = float(retry_after(ref) or 0.0)
                        if delay_seconds <= 0:
                            delay_seconds = model_retry_backoff_seconds(1)
                        logger.warning(
                            "Stream truncated for {} (round {}/{}); discarded partial reply, retrying in {:.1f}s: {}"
                            if last_failure_was_stream_truncation
                            else "Retryable model failure for {} (round {}/{}); retrying in {:.1f}s: {}",
                            ref,
                            rounds_used,
                            effective_round_budget,
                            delay_seconds,
                            model_last_failure_reason,
                        )
                        # retry_count 用 provider 实际请求次数（含轮换/跨模型），避免少报；
                        # 并 suppress 新一轮第一发在咽喉点的重复发射。
                        suppress_next_request_retry_emission = True
                        await _emit_model_retry_status(
                            {
                                "state": MODEL_RETRY_STATE_RETRYING,
                                "retry_count": provider_request_count,
                                "chain_round": rounds_used,
                                "error_message": _model_retry_status_error_text(str(model_last_failure_reason or "")),
                                "model_refs": _route_candidate_status_refs(route_slots, refs),
                                "route_entries": list(route_entries_payload),
                                "attempted_model_keys": sorted(tried_model_refs),
                                "selected_group_key": str((route_slot or {}).get("group_key") or ''),
                                "delay_seconds": float(delay_seconds or 0.0),
                                # 绝对时刻（本地带偏移），供前端 toast 显示"最新重试时间/下次重试时间"。
                                "last_retry_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                "next_retry_at": (
                                    datetime.now().astimezone() + timedelta(seconds=float(delay_seconds or 0.0))
                                ).isoformat(timespec="seconds"),
                            }
                        )
                        if route_slot is not None and route_slot["kind"] == "load_balance":
                            selected = self._resolve_group_slot_ref(
                                controller=node_turn_controller,
                                lease=node_turn_lease,
                                slot=route_slot,
                                model_index=model_index,
                                tried_model_refs=set(),
                                force_rebind=True,
                                filters=RouteCandidateFilters(
                                    required_context_window_tokens=int(required_window)
                                ),
                            )
                            if selected is not None and selected != ref:
                                ref = selected
                                refs[model_index] = ref
                                tried_model_refs.add(ref)
                                base_target = build_provider_from_model_key(self._config, ref)
                        await asyncio.sleep(delay_seconds)
                        continue  # 重跑一轮（组槽位已按相对空闲重选成员）
                    break  # 预算耗尽或本轮无可重试失败 → 本模型耗尽
                if restart_with_refreshed_chain:
                    # 链在重试途中被改写：已按新链更新 refs 与已试集合，回到外层从
                    # 新链链首重新评估。不记成"跨模型 fallback"。
                    model_index = 0
                    continue
                # 负载均衡组：先在同组内换一个未试成员，成员之间沿用同一套封顶指数退避。
                # 现网请求量集中在失败尾（跨模型回合扛三成 provider 请求），今天的节拍
                # 全部来自退避；组预算收缩后若不补节拍，一次 pass 会背靠背打满整组，而
                # 对手是按分钟计的 RPM 窗口。
                group_budget = (
                    _model_round_budget(route_slot, base_target)
                    if route_slot is not None and route_slot["kind"] == "load_balance"
                    else 0
                )
                if (
                    route_slot is not None
                    and route_slot["kind"] == "load_balance"
                    and rounds_used < group_budget
                ):
                    moved = await self._advance_group_member(
                        controller=node_turn_controller,
                        lease=node_turn_lease,
                        refs=refs,
                        model_index=model_index,
                        slot=route_slot,
                        tried_model_refs=tried_model_refs,
                        rotation_number=group_member_rotations + 1,
                    )
                    if moved:
                        group_member_rotations += 1
                        continue
                    if node_turn_controller is not None:
                        # 组内还剩成员、但全都比这一份体量窄：按最宽的剩余成员窗口补压
                        # 一次，再在同一个组上重绑。异构组的宽成员 429 之后，窄成员
                        # 不该因为"上一发太大"被整组判死。
                        fit_window = _slot_widest_available_window(route_slot, tried_model_refs)
                        if fit_window and await _fit_body_to_window(
                            target_window_tokens=fit_window,
                            model_ref=ref,
                            candidate_refs=_slot_available_members(
                                route_slot,
                                tried_model_refs,
                                min_window=fit_window,
                            ),
                        ):
                            selected = node_turn_controller.rebind_turn(
                                node_turn_lease,
                                route_index=int(model_index),
                                filters=RouteCandidateFilters(
                                    required_context_window_tokens=int(required_window),
                                ),
                                excluded_model_keys=frozenset(slot_tried_refs),
                                rebind_reason="window_shortfall",
                            )
                            if selected is not None:
                                refs[model_index] = str(getattr(selected, "model_key", "") or "")
                                group_member_rotations += 1
                                continue
                        # 组整体耗尽：归还组侧 permit 与 reserved，再按链向后前进，
                        # 不允许一边占着组成员 permit 一边跑 direct 模型。
                        logger.warning(
                            "Model load-balance group exhausted: group={} tried_model_keys={} -> next route entry",
                            str(route_slot.get('group_key') or ''),
                            ','.join(sorted(tried_model_refs)) or '-',
                        )
                        node_turn_controller.release_route_lease(
                            node_turn_lease,
                            outcome=LEASE_OUTCOME_GROUP_EXHAUSTED,
                            error=str(model_last_failure_reason or "") or (str(model_last_error) if model_last_error is not None else ""),
                        )
                # 本模型耗尽：在模型前进边界活刷新链（运行中新增的 fallback 模型
                # 在此可见），跳过已试模型后决定前进还是落终态。槽位表无条件采纳，
                # 成员列表真的变了才回到链首重新评估。
                model_index += 1
                previous_refs = list(refs)
                fresh_refs, fresh_slots, fresh_plan, chain_refreshed = _refreshed_route_chain()
                _adopt_route_chain(fresh_refs, fresh_slots, fresh_plan)
                if chain_refreshed:
                    logger.info(
                        "Model chain refreshed at model boundary: {} -> {}",
                        ", ".join(previous_refs),
                        ", ".join(refs),
                    )
                    model_index = 0
                    # 链刷新会把指针拉回链首；已试模型仍要跳过，否则同一颗会被重打一遍。
                    while model_index < len(refs) and refs[model_index] in tried_model_refs:
                        model_index += 1
                if model_index < len(refs):
                    _log_model_chain_fallback(
                        messages=messages,
                        model_ref=ref,
                        next_model_ref=_route_slot_display_ref(route_slots, refs, model_index),
                        reason=(
                            model_last_failure_reason
                            if model_last_failure_reason is not None
                            else (model_last_error or "")
                        ),
                    )
                    continue
                # 全链（含刷新新增模型）都已耗尽：落终态。
                if model_last_error is not None:
                    if window_skipped:
                        logger.warning(
                            "Model chain exhausted with window skips: {}", _window_skip_summary()
                        )
                    if should_fallback_model_error(model_last_error):
                        raise exhausted_model_chain_error(
                            model_last_error, retry_on=model_retry_on, model_chain=list(refs)
                        ) from model_last_error
                    raise model_last_error
                if model_last_response is not None:
                    model_last_response.attempts = list(attempts)
                    if window_skipped:
                        summary = _window_skip_summary()
                        logger.warning("Model chain exhausted with window skips: {}", summary)
                        previous_text = str(model_last_response.error_text or "").strip()
                        model_last_response.error_text = (
                            (previous_text + "\n" if previous_text else "")
                            + f"window_skip: {summary}"
                        )
                    return sanitize_terminal_model_error(model_last_response)
                if window_skipped:
                    summary = _window_skip_summary()
                    logger.warning(
                        "Model chain exhausted without a servable member: {}", summary
                    )
                    return LLMResponse(
                        content="",
                        finish_reason="error",
                        error_text=f"no model can hold this request: {summary}",
                        error_kind="NoModelFitsWindow",
                    )
                raise RuntimeError('chat backend returned no response')
            if last_error is not None:
                if window_skipped:
                    logger.warning(
                        "Model chain exhausted with window skips: {}", _window_skip_summary()
                    )
                if should_fallback_model_error(last_error):
                    raise exhausted_model_chain_error(last_error, model_chain=list(refs)) from last_error
                raise last_error
            if last_response is not None:
                if window_skipped:
                    summary = _window_skip_summary()
                    logger.warning("Model chain exhausted with window skips: {}", summary)
                    previous_text = str(last_response.error_text or "").strip()
                    last_response.error_text = (
                        (previous_text + "\n" if previous_text else "")
                        + f"window_skip: {summary}"
                    )
                last_response.attempts = list(attempts)
                return sanitize_terminal_model_error(last_response)
            if window_skipped:
                summary = _window_skip_summary()
                logger.warning("Model chain exhausted without a servable member: {}", summary)
                return LLMResponse(
                    content="",
                    finish_reason="error",
                    error_text=f"no model can hold this request: {summary}",
                    error_kind="NoModelFitsWindow",
                )
            raise RuntimeError('chat backend returned no response')
            last_response.attempts = list(attempts)
            return sanitize_terminal_model_error(last_response)
        finally:
            if retry_status_emitted:
                await _emit_model_retry_status({"state": "cleared"})
            if held_turn_lease is not None and held_turn_lease.initial_model_permit is not None and model_concurrency_controller is not None:
                model_concurrency_controller.release(held_turn_lease.initial_model_permit)
                held_turn_lease.initial_model_permit = None
