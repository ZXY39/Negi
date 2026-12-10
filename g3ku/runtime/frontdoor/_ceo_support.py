from __future__ import annotations

import inspect
import json
import time
from typing import Any

from loguru import logger

from g3ku.agent.tools.base import Tool
from g3ku.content import parse_content_envelope
from g3ku.core.timefmt import render_epoch_ms_local, render_local_time
from g3ku.json_schema_utils import normalize_runtime_tool_arguments_dict
from g3ku.runtime.config_refresh import refresh_loop_runtime_config
from g3ku.runtime.frontdoor.exposure_resolver import CeoExposureResolver
from g3ku.runtime.frontdoor.message_builder import CeoMessageBuilder
from g3ku.runtime.frontdoor.prompt_builder import CeoPromptBuilder
from g3ku.runtime.tool_error_guidance import (
    append_parameter_error_guidance,
    append_parameter_error_guidance_to_result,
    is_parameter_like_tool_exception,
)
from g3ku.runtime.tool_impulse import PreRenderedToolResult, tool_facing_runtime_context
from g3ku.runtime.tool_jobs import (
    ToolJobOutcome,
    stable_tool_args_hash,
    tool_job_purpose_from_arguments,
)
from g3ku.runtime.tool_result_status import is_error_like_tool_result
from g3ku.runtime.tool_watchdog import (
    actor_role_allows_watchdog,
    resolve_effective_tool_timeout,
    run_tool_with_hard_timeout,
    run_tool_with_watchdog,
)
from g3ku.runtime.web_ceo_sessions import (
    SESSION_TASK_DEFAULTS_SCOPE_SESSION,
    ceo_session_model_route_entries,
    ceo_session_pinned_model_key,
    ceo_session_task_defaults_scope,
)
from g3ku.utils.path_roots import pinned_read_roots
from main.protocol import now_iso
from main.runtime.chat_backend import (
    ConfigChatBackend,
    deepseek_api_base_family,
    sanitize_provider_messages,
)
from main.runtime.model_route import build_model_route_plan_from_entries
from main.runtime.tool_call_repair import format_xml_repair_failure_reason
from main.runtime.turn_overlay import (
    build_turn_only_system_note_message,
)

_CREATE_ASYNC_TASK_CONTRACT_TYPE_ERROR_HINTS = (
    "should be array",
    "should be object",
    "should be string",
    "should be a ",
    "should be an ",
    "should be one of",
    "must be an array",
    "must be an object",
    "must be array",
    "must be object",
    "must be string",
    "is not of type",
    "not a valid",
    "expected array",
    "expected object",
    "expected string",
    "invalid type",
    "type error",
)

_CREATE_ASYNC_TASK_PARAMETER_EXAMPLE_TEXT = (
    "合法参数示例：\n"
    " - execution_policy：{\"mode\": \"focus\"} 必须是 JSON 对象，不要传 JSON 字符串。\n"
    " - file_targets：[{\"path\": \"/absolute/path/to/file.docx\"}, {\"ref\": \"artifact:xxx\"}] "
    "必须是 JSON 数组；无依赖时请传 []（空数组），不要传 JSON 字符串。"
)


class _DirectProviderChatBackend:
    def __init__(self, provider: Any) -> None:
        self._provider = provider

    async def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        model_refs: list[str],
        max_tokens: int | None = None,
        temperature: float | None = None,
        reasoning_effort: str | None = None,
        parallel_tool_calls: bool | None = None,
        prompt_cache_key: str | None = None,
        on_text_delta: Any = None,
        on_reasoning_delta: Any = None,
        on_reasoning_segment: Any = None,
        on_model_retry_status: Any = None,
        on_visible_text_reset: Any = None,
    ):
        # 直连 provider 这条道本来就不投正文增量（`on_text_delta` 一直在此吞掉），
        # 所以思考增量同样吞掉——前端在这条道上只剩计时，不会出现半条车道有思考行。
        # 段号仍要起一次，保持与 chat_backend 的调用形状一致。
        _ = on_text_delta, on_reasoning_delta, on_model_retry_status, on_visible_text_reset
        if callable(on_reasoning_segment):
            segment_result = on_reasoning_segment()
            if inspect.isawaitable(segment_result):
                await segment_result
        model = str(model_refs[0] if model_refs else "").strip() or None
        kwargs: dict[str, Any] = {
            "messages": sanitize_provider_messages(
                messages,
                pad_reasoning=deepseek_api_base_family(getattr(self._provider, "api_base", "")),
            ),
            "tools": tools,
            "model": model,
            "tool_choice": "auto",
            "parallel_tool_calls": parallel_tool_calls,
            "prompt_cache_key": prompt_cache_key,
        }
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if temperature is not None:
            kwargs["temperature"] = temperature
        if reasoning_effort is not None:
            kwargs["reasoning_effort"] = reasoning_effort
        return await self._provider.chat(**kwargs)


class CeoFrontDoorSupport:
    _CONTROL_TOOL_NAMES = {"stop_tool_execution"}

    def __init__(self, *, loop) -> None:
        self._loop = loop
        self._resolver = CeoExposureResolver(loop=loop)
        self._prompt_builder = CeoPromptBuilder(loop=loop)
        self._builder = CeoMessageBuilder(loop=loop, prompt_builder=self._prompt_builder)

    @staticmethod
    def _content_text(value: Any) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts: list[str] = []
            for item in value:
                if isinstance(item, str):
                    text = item.strip()
                    if text:
                        parts.append(text)
                    continue
                if not isinstance(item, dict):
                    continue
                item_type = str(item.get("type") or "").strip().lower()
                if item_type in {"image_url", "input_image"}:
                    parts.append("[image omitted]")
                    continue
                if item_type in {"file", "input_file"}:
                    filename = str(item.get("filename") or item.get("name") or "").strip()
                    parts.append(f"[file omitted: {filename}]" if filename else "[file omitted]")
                    continue
                text = item.get("text", item.get("content", ""))
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
            return "\n".join(parts).strip()
        return str(value or "")

    @classmethod
    def _is_empty_model_response(cls, response: Any) -> bool:
        if list(getattr(response, "tool_calls", None) or []):
            return False
        if cls._content_text(getattr(response, "content", "")).strip():
            return False
        if str(getattr(response, "error_text", None) or "").strip():
            return False
        if str(getattr(response, "reasoning_content", None) or "").strip():
            return False
        thinking_blocks = getattr(response, "thinking_blocks", None)
        if isinstance(thinking_blocks, list) and thinking_blocks:
            return False
        return True

    @staticmethod
    def _model_content(value: Any) -> Any:
        return value if isinstance(value, list) else str(value or "")

    @staticmethod
    def _cron_internal_system_message(metadata: dict[str, Any]) -> dict[str, str] | None:
        if not bool(metadata.get("cron_internal")):
            return None
        job_id = str(metadata.get("cron_job_id") or "").strip()
        max_runs = max(1, int(metadata.get("cron_max_runs", 1) or 1))
        delivery_index = max(1, int(metadata.get("cron_delivery_index", 1) or 1))
        delivered_at_text = (
            render_epoch_ms_local(metadata.get("cron_delivered_at_ms")) or render_local_time()
        )
        lines = [
            "你接收到了之前你定时的任务，如下：",
            f"当前定时任务 ID：{job_id or '(missing)'}",
            f"当前发送次数：{delivery_index}/{max_runs}",
            f"本次提醒送达时间：{delivered_at_text}",
        ]
        delay_reason = str(metadata.get("cron_delay_reason") or "").strip()
        if delay_reason:
            delayed_seconds = max(0, int(metadata.get("cron_delayed_seconds", 0) or 0))
            lines.append(
                f"本次触发因主动消息节流延迟了 {delayed_seconds} 秒：{delay_reason}"
            )
        lines.extend(
            [
                "注意：",
                "- 此定时任务提醒为内部指令，而非新的用户消息。",
                "- 判断“今天是哪天/现在几点”一律以上面的送达时间和事件里的 *_local 字段为准，不要自行心算毫秒时间戳。",
                "要求：",
                "- 请立即按任务要求执行。",
            ]
        )
        # user 角色：这条提醒与事件束落在历史中段/末位，严格网关只允许一份首位 system。
        return {"role": "user", "content": "\n".join(lines)}

    @staticmethod
    def _cron_internal_event_message(
        metadata: dict[str, Any],
        *,
        reminder_text: str,
    ) -> dict[str, str] | None:
        if not bool(metadata.get("cron_internal")):
            return None
        payload = {
            "message_type": "cron_internal_event",
            "cron_job_id": str(metadata.get("cron_job_id") or "").strip(),
            "delivery_index": max(1, int(metadata.get("cron_delivery_index", 1) or 1)),
            "max_runs": max(1, int(metadata.get("cron_max_runs", 1) or 1)),
            "delivered_runs_before_this_turn": max(0, int(metadata.get("cron_delivered_runs", 0) or 0)),
            "scheduled_run_at_ms": metadata.get("cron_scheduled_run_at_ms"),
            "last_delivered_at_ms": metadata.get("cron_last_delivered_at_ms"),
            "delivered_at_local": (
                render_epoch_ms_local(metadata.get("cron_delivered_at_ms")) or render_local_time()
            ),
            "reminder_text": str(reminder_text or metadata.get("cron_reminder_text") or "").strip(),
            "semantic_role": "internal_self_reminder",
        }
        delay_reason = str(metadata.get("cron_delay_reason") or "").strip()
        if delay_reason:
            payload["delay_reason"] = delay_reason
            payload["delayed_seconds"] = max(0, int(metadata.get("cron_delayed_seconds", 0) or 0))
            payload["delayed_from_ms"] = metadata.get("cron_delayed_from_ms")
        # 原始毫秒字段保留（契约兼容），旁边补充换算好的本地时间，模型不再心算时区。
        scheduled_run_at_local = render_epoch_ms_local(metadata.get("cron_scheduled_run_at_ms"))
        if scheduled_run_at_local:
            payload["scheduled_run_at_local"] = scheduled_run_at_local
        last_delivered_at_local = render_epoch_ms_local(metadata.get("cron_last_delivered_at_ms"))
        if last_delivered_at_local:
            payload["last_delivered_at_local"] = last_delivered_at_local
        return {
            "role": "user",
            "content": "[CRON INTERNAL EVENT]\n" + json.dumps(payload, ensure_ascii=False, indent=2),
        }

    @staticmethod
    def _session_task_defaults(session_record: Any) -> dict[str, Any]:
        metadata = getattr(session_record, "metadata", None)
        if not isinstance(metadata, dict):
            return {}
        if ceo_session_task_defaults_scope(metadata) != SESSION_TASK_DEFAULTS_SCOPE_SESSION:
            return {}
        payload = metadata.get("task_defaults", metadata.get("taskDefaults"))
        if not isinstance(payload, dict):
            return {}
        max_depth = payload.get("max_depth", payload.get("maxDepth"))
        if max_depth in (None, ""):
            return dict(payload)
        return {
            **dict(payload),
            "max_depth": max_depth,
        }

    def _resolve_ceo_model_refs(self) -> list[str]:
        refresh_loop_runtime_config(self._loop, force=False, reason="ceo_frontdoor")
        app_config = getattr(self._loop, "app_config", None)
        if app_config is not None:
            refs = [
                str(ref or "").strip()
                for ref in app_config.get_role_model_keys("ceo")
                if str(ref or "").strip()
            ]
            if refs:
                return refs
        default_ref = f"{getattr(self._loop, 'provider_name', '')}:{getattr(self._loop, 'model', '')}".strip(":")
        return [default_ref] if default_ref else [str(getattr(self._loop, "model", "") or "").strip()]

    def _resolve_ceo_model_refs_for_session(self, session_key: str | None = None) -> list[str]:
        """本轮模型引用：固定模型 > 会话链 > 全局角色链。

        ``session_key`` 缺省、既没有固定模型也没有会话链时与 ``_resolve_ceo_model_refs()``
        完全一致；固定模型被删除/禁用时回退下一档。
        """
        pinned_ref = self._session_pinned_model_ref(session_key)
        if pinned_ref:
            return [pinned_ref]
        chain_refs = self._session_model_chain_refs(session_key)
        if chain_refs:
            return chain_refs
        return self._resolve_ceo_model_refs()

    def _session_model_route_entries(self, session_key: str | None = None) -> list[dict]:
        """会话覆盖链的有序 route entries（含组槽位）；空表示无会话覆盖（跟随全局）。"""
        key = str(session_key or "").strip()
        if not key:
            return []
        sessions = getattr(self._loop, "sessions", None)
        getter = getattr(sessions, "get_or_create", None) or getattr(sessions, "get", None)
        if not callable(getter):
            return []
        try:
            record = getter(key)
        except Exception:
            logger.debug("session model chain lookup skipped; session={}", key)
            return []
        return ceo_session_model_route_entries(getattr(record, "metadata", None))

    def _session_model_chain_refs(self, session_key: str | None = None) -> list[str]:
        """会话链的生效视图（候选展开，扁平 model key）：组展开到成员，摘掉已删除/禁用项。

        与固定模型同一条判据——链上成员失效不报错也不钉死会话，剩余为空时回退全局角色链。
        含组的会话链经 route plan 解析展开，与全局链 `get_role_model_keys` 同口径。
        """
        entries = self._session_model_route_entries(session_key)
        if not entries:
            return []
        app_config = getattr(self._loop, "app_config", None)
        if app_config is None:
            return []
        try:
            plan = build_model_route_plan_from_entries(app_config, entries, revision=0)
        except Exception:
            logger.debug("session model chain plan build skipped; session={}", session_key)
            return []
        # 与固定模型同一条判据：缺失/禁用的成员逐个摘掉（plan 解析只跳禁用，缺失需要这里补），
        # 剩余为空才回退全局链。
        refs: list[str] = []
        for ref in plan.candidate_model_keys:
            model_key = str(ref or "").strip()
            if not model_key:
                continue
            try:
                managed = app_config.get_managed_model(model_key)
            except Exception:
                managed = None
            if managed is None or not bool(getattr(managed, "enabled", True)):
                continue
            refs.append(model_key)
        if not refs:
            logger.info("CEO session model chain empty after drop; fallback to ceo chain session={}", session_key)
            return []
        logger.info("CEO session model chain applied: session={} chain={}", session_key, ",".join(refs))
        return refs

    def _session_pinned_model_ref(self, session_key: str | None = None) -> str:
        key = str(session_key or "").strip()
        if not key:
            return ""
        sessions = getattr(self._loop, "sessions", None)
        getter = getattr(sessions, "get_or_create", None) or getattr(sessions, "get", None)
        if not callable(getter):
            return ""
        try:
            record = getter(key)
        except Exception:
            logger.debug("session pinned model lookup skipped; session={}", key)
            return ""
        pinned = ceo_session_pinned_model_key(getattr(record, "metadata", None))
        if not pinned:
            return ""
        app_config = getattr(self._loop, "app_config", None)
        if app_config is None:
            return ""
        try:
            managed = app_config.get_managed_model(pinned)
        except Exception:
            return ""
        # 固定模型被删除或禁用即视为失效：会话回退模型链，而不是带着不可用模型发请求。
        if managed is None or not bool(getattr(managed, "enabled", True)):
            logger.info("session pinned model unavailable; fallback to ceo chain session={} model={}", key, pinned)
            return ""
        return pinned

    def _resolve_chat_backend(self):
        app_config = getattr(self._loop, "app_config", None)
        if app_config is not None:
            return ConfigChatBackend(app_config)
        provider = getattr(self._loop, "provider", None)
        if provider is None:
            raise RuntimeError("CEO frontdoor requires an initialized provider or app_config.")
        return _DirectProviderChatBackend(provider)

    def _parallel_tool_settings(self) -> tuple[bool, int | None]:
        service = getattr(self._loop, "main_task_service", None)
        react_loop = getattr(service, "_react_loop", None) if service is not None else None
        enabled = bool(getattr(react_loop, "_parallel_tool_calls_enabled", True)) if react_loop is not None else True
        app_config = getattr(self._loop, "app_config", None)
        role_limit = (
            app_config.get_role_max_concurrency("ceo")
            if app_config is not None and hasattr(app_config, "get_role_max_concurrency")
            else None
        )
        max_parallel = role_limit if role_limit is not None else (
            getattr(react_loop, "_max_parallel_tool_calls", 10) if react_loop is not None else 10
        )
        return enabled, max_parallel

    def _registered_tools(self, tool_names: list[str]) -> dict[str, Tool]:
        tools: dict[str, Tool] = {}
        tool_registry = getattr(self._loop, "tools", None)
        getter = getattr(tool_registry, "get", None) if tool_registry is not None else None
        if not callable(getter):
            return tools
        for name in list(tool_names or []):
            tool = getter(str(name or "").strip())
            if isinstance(tool, Tool):
                tools[tool.name] = tool
        return tools

    @staticmethod
    def _route_kind_for_turn(*, used_tools: list[str], default: str, verified_task_ids: list[str] | None = None) -> str:
        verified = [
            str(task_id or "").strip()
            for task_id in list(verified_task_ids or [])
            if str(task_id or "").strip()
        ]
        if verified:
            return "task_dispatch"
        normalized = [str(name or "").strip() for name in list(used_tools or []) if str(name or "").strip()]
        non_dispatch_tools = [name for name in normalized if name != "create_async_task"]
        if non_dispatch_tools:
            return "self_execute"
        if "create_async_task" in normalized:
            return "direct_reply"
        return str(default or "direct_reply")

    @staticmethod
    def _empty_response_explanation(*, used_tools: list[str], verified_task_ids: list[str] | None = None) -> str:
        created_task = bool(
            [
                str(task_id or "").strip()
                for task_id in list(verified_task_ids or [])
                if str(task_id or "").strip()
            ]
        )
        if created_task:
            return (
                "The turn completed without any visible assistant text after creating an async task. "
                "The system stopped instead of pretending a successful reply was produced."
            )
        return (
            "The turn completed without visible assistant text and without additional tool calls. "
            "The system stopped instead of pretending a successful reply was produced."
        )

    @staticmethod
    def _xml_repair_explanation(*, count: int, tool_names: list[str], content_excerpt: str) -> str:
        reason = format_xml_repair_failure_reason(
            count=count,
            tool_names=tool_names,
            content_excerpt=content_excerpt,
        )
        return (
            "XML pseudo tool-call repair failed repeatedly and the turn was stopped. "
            f"{reason}"
        )

    @staticmethod
    def _tool_invocation_hint(tool_name: str, arguments: dict[str, Any]) -> str:
        parts: list[str] = []
        for key, value in list(arguments.items())[:3]:
            preview = str(value or "").replace("\n", "\\n")
            if len(preview) > 48:
                preview = preview[:48].rstrip() + "..."
            parts.append(f"{key}={preview}")
        suffix = ", ".join(parts)
        return f"{tool_name} ({suffix})" if suffix else tool_name

    @staticmethod
    def _tool_arguments_path(arguments: dict[str, Any]) -> str:
        """实时行只带一个文件路径：标题/图标够用，完整参数点开时按需回取。

        只认 path / paths 的第一个字符串；复制/移动的 operations=[{source,
        destination}] 下钻一层取 source（缺了取 destination），别的工具没有这些键
        就返回空，不把整份参数塞进 tool_start 帧。
        """
        for key in ("path", "paths"):
            value = arguments.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, str) and item.strip():
                        return item.strip()
        operations = arguments.get("operations")
        if isinstance(operations, list):
            for operation in operations:
                if isinstance(operation, str) and operation.strip():
                    return operation.strip()
                if not isinstance(operation, dict):
                    continue
                for key in ("source", "destination"):
                    value = operation.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
        return ""

    @staticmethod
    def _tool_display_purpose(tool_name: str, arguments: dict[str, Any]) -> str:
        """exec 的 purpose 原样外发：前端带 purpose 时把这一跳的标题画成这一句动机。

        实时帧的 `arguments_text` 是 `_tool_invocation_hint` 那条截断串（前 3 个键、
        值砍到 48 字），purpose 排在后面或写得长一点就不在里面了，所以单独带一个字段。
        """
        if str(tool_name or "").strip() != "exec":
            return ""
        payload = arguments if isinstance(arguments, dict) else {}
        return " ".join(str(payload.get("purpose") or "").split())

    async def _emit_progress(
        self,
        on_progress,
        content: str,
        *,
        event_kind: str | None = None,
        event_data: dict[str, Any] | None = None,
        tool_hint: bool = False,
    ) -> None:
        if not on_progress:
            return
        try:
            result = on_progress(
                content,
                tool_hint=tool_hint,
                event_kind=event_kind,
                event_data=event_data or {},
            )
        except TypeError:
            result = on_progress(content, tool_hint=tool_hint)
        if inspect.isawaitable(result):
            await result

    @staticmethod
    def _apply_turn_overlay(messages: list[dict[str, Any]], *, overlay_text: str | None) -> list[dict[str, Any]]:
        base_messages = list(messages or [])
        overlay_message = build_turn_only_system_note_message(overlay_text)
        if overlay_message is None:
            return base_messages
        from main.runtime import mid_insert as _mid_insert

        return _mid_insert.insert_mid_messages(
            base_messages,
            items=[overlay_message],
            position=_mid_insert.POSITION_TAIL,
            lane=_mid_insert.LANE_FRONTDOOR,
        )

    @staticmethod
    def _render_tool_result(result: Any) -> str:
        if isinstance(result, str):
            return result
        try:
            return json.dumps(result, ensure_ascii=False)
        except Exception:
            return str(result)

    def _externalize_message_content(
        self,
        value: Any,
        *,
        runtime_context: dict[str, Any],
        display_name: str,
        source_kind: str,
        delivery_metadata: dict[str, Any] | None = None,
    ) -> Any:
        service = getattr(self._loop, "main_task_service", None)
        content_store = getattr(service, "content_store", None) if service is not None else None
        externalize = getattr(content_store, "externalize_for_message", None) if content_store is not None else None
        if not callable(externalize):
            return value
        return externalize(
            value,
            runtime=runtime_context,
            display_name=display_name,
            source_kind=source_kind,
            compact=True,
            delivery_metadata=delivery_metadata,
        )

    @staticmethod
    def _tool_result_delivery_metadata(*, tool: Tool | None) -> dict[str, Any]:
        descriptor = getattr(tool, "_descriptor", None)
        metadata = getattr(descriptor, "metadata", None) or {}
        return {
            "tool_result_inline_full": bool(
                getattr(descriptor, "tool_result_inline_full", False)
                or metadata.get("tool_result_inline_full", False)
            ),
        }

    @staticmethod
    def _tool_invocation_text(tool_name: str, arguments: dict[str, Any]) -> str:
        normalized_name = str(tool_name or "").strip() or "tool"
        normalized_arguments = dict(arguments or {})
        if not normalized_arguments:
            return normalized_name
        return f"{normalized_name}({json.dumps(normalized_arguments, ensure_ascii=False, sort_keys=True)})"

    def _render_tool_message_content(
        self,
        result: Any,
        *,
        runtime_context: dict[str, Any],
        tool_name: str,
        tool: Tool | None = None,
        delivery_metadata: dict[str, Any] | None = None,
    ) -> str:
        if isinstance(result, PreRenderedToolResult):
            return str(result)
        rendered = result if isinstance(result, str) else self._render_tool_result(result)
        metadata = dict(delivery_metadata or self._tool_result_delivery_metadata(tool=tool))
        metadata.setdefault(
            "tool_status",
            self._tool_status(result if result is not None else rendered),
        )
        return self._externalize_message_content(
            rendered,
            runtime_context=runtime_context,
            display_name=f"tool:{tool_name}",
            source_kind=f"tool_result:{tool_name}",
            delivery_metadata=metadata,
        )

    @staticmethod
    def _tool_status(result: Any) -> str:
        return "error" if is_error_like_tool_result(result) else "success"

    @staticmethod
    def _rendered_result_ref(rendered: Any) -> str:
        envelope = parse_content_envelope(str(rendered or ""))
        if envelope is None:
            return ""
        return str(envelope.resolved_ref or envelope.ref or envelope.wrapper_ref or "").strip()

    @staticmethod
    def _looks_like_tool_timeout(result: Any, rendered: Any) -> bool:
        if isinstance(result, dict):
            error_text = str(result.get("error") or result.get("stderr") or "")
            lowered = error_text.lower()
            if "timed out" in lowered or "command timed out" in lowered:
                return True
        text = str(rendered or "")
        lowered = text.lower()
        return "timed out after" in lowered or "command timed out" in lowered

    @staticmethod
    def _background_tool_result_text(
        *,
        job: Any,
        tool_name: str,
        elapsed_seconds: float,
        timeout_seconds: float,
    ) -> str:
        timeout_text = f"{float(timeout_seconds):.0f}s" if float(timeout_seconds or 0) > 0 else "none"
        return (
            f"[BACKGROUND] job_id={getattr(job, 'job_id', '')} tool={tool_name} "
            f"elapsed={float(elapsed_seconds or 0):.0f}s timeout={timeout_text}\n"
            "This call is still running as a background job.\n"
            "Do not call it again. The result will arrive as a session event when it finishes, "
            "times out, or the process restarts."
        )

    @staticmethod
    def _tool_result_payload_ref(payload: dict[str, Any]) -> str:
        output_ref = str(
            payload.get("output_ref")
            or payload.get("resolved_ref")
            or payload.get("wrapper_ref")
            or payload.get("requested_ref")
            or payload.get("ref")
            or ""
        ).strip()
        if output_ref:
            return output_ref
        nested = parse_content_envelope(payload.get("content_ref"))
        if nested is not None:
            return str(nested.ref or nested.wrapper_ref or nested.resolved_ref or "").strip()
        return ""

    @staticmethod
    def _tool_result_progress_event_data(
        *,
        tool_name: str,
        result_text: str,
        tool_call_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"tool_name": str(tool_name or "tool").strip() or "tool"}
        normalized_tool_call_id = str(tool_call_id or "").strip()
        if normalized_tool_call_id:
            payload["tool_call_id"] = normalized_tool_call_id
        text = str(result_text or "").strip()
        if not text:
            return payload
        envelope = parse_content_envelope(text)
        if envelope is not None:
            output_ref = str(envelope.resolved_ref or envelope.ref or envelope.wrapper_ref or "").strip()
            if output_ref:
                payload["output_ref"] = output_ref
            summary = str(envelope.summary or "").strip()
            if summary:
                payload["output_preview_text"] = summary
            return payload
        if text[:1] not in {"{", "["}:
            return payload
        try:
            parsed = json.loads(text)
        except Exception:
            return payload
        if not isinstance(parsed, dict):
            return payload
        output_ref = CeoFrontDoorSupport._tool_result_payload_ref(parsed)
        if output_ref:
            payload["output_ref"] = output_ref
        preview = str(parsed.get("summary") or "").strip()
        if preview:
            payload["output_preview_text"] = preview
        return payload

    async def _emit_watchdog_progress(self, *, on_progress, tool_name: str, poll: dict[str, Any]) -> None:
        snapshot = poll.get("snapshot") if isinstance(poll, dict) else None
        summary_text = str(snapshot.get("summary_text") or "").strip() if isinstance(snapshot, dict) else ""
        elapsed = float(poll.get("elapsed_seconds") or 0.0) if isinstance(poll, dict) else 0.0
        next_handoff = float(poll.get("next_handoff_in_seconds") or 0.0) if isinstance(poll, dict) else 0.0
        text = f"{tool_name} is still running after {elapsed:.0f}s."
        if summary_text:
            text = f"{text} Current snapshot: {summary_text}"
        if next_handoff > 0:
            text = f"{text} Another watchdog snapshot will be returned in about {next_handoff:.0f}s if needed."
        await self._emit_progress(
            on_progress,
            text,
            event_kind="tool",
            event_data={"tool_name": tool_name, "watchdog": True},
        )

    @staticmethod
    def _tool_result_message(
        *,
        tool_call_id: str,
        tool_name: str,
        content: Any,
        started_at: str,
        finished_at: str,
        elapsed_seconds: float | None,
    ) -> dict[str, Any]:
        return {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "name": tool_name,
            "content": content,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_seconds": elapsed_seconds,
        }

    @staticmethod
    def _accepts_runtime_context(tool: Tool) -> bool:
        sig = inspect.signature(tool.execute)
        if "__g3ku_runtime" in sig.parameters:
            return True
        return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values())

    @staticmethod
    def _append_contract_error_example(error_text: str, *, tool_name: str) -> str:
        """契约类型错误（如 "file_targets should be array"）时，在错误文本末尾补充 create_async_task 的合法参数示例。

        仅对 create_async_task 生效；正常错误文本或非契约类型错误保持原样。
        该提示与 append_parameter_error_guidance 的 load_tool_context 指引并存，示例紧随其后。
        """
        text = str(error_text or "").strip()
        if str(tool_name or "").strip() != "create_async_task":
            return text
        lowercase = text.lower()
        if not any(hint in lowercase for hint in _CREATE_ASYNC_TASK_CONTRACT_TYPE_ERROR_HINTS):
            return text
        if _CREATE_ASYNC_TASK_PARAMETER_EXAMPLE_TEXT in text:
            return text
        return f"{text}\n{_CREATE_ASYNC_TASK_PARAMETER_EXAMPLE_TEXT}"

    async def _execute_tool_call(
        self,
        *,
        tool: Tool,
        tool_name: str,
        arguments: dict[str, Any],
        runtime_context: dict[str, Any],
        on_progress,
        tool_call_id: str | None = None,
    ) -> tuple[str, str, str, str, float | None]:
        _raw_result, rendered, status, started_at, finished_at, elapsed_seconds = await self._execute_tool_call_with_raw_result(
            tool=tool,
            tool_name=tool_name,
            arguments=arguments,
            runtime_context=runtime_context,
            on_progress=on_progress,
            tool_call_id=tool_call_id,
        )
        return rendered, status, started_at, finished_at, elapsed_seconds

    async def _execute_tool_call_with_raw_result(
        self,
        *,
        tool: Tool,
        tool_name: str,
        arguments: dict[str, Any],
        runtime_context: dict[str, Any],
        on_progress,
        tool_call_id: str | None = None,
    ) -> tuple[Any, str, str, str, str, float | None]:
        normalized_arguments = normalize_runtime_tool_arguments_dict(arguments)
        normalized_tool_call_id = str(tool_call_id or "").strip()
        # 上游把数组/对象参数发成它自己那段 JSON 文本时，按工具的权威 schema 剥回容器；
        # 校验与执行用同一份，剥掉的参数名按 call id 交给回合记录去数。
        normalized_arguments, coerced_paths = tool.coerce_arguments(normalized_arguments)
        if coerced_paths and normalized_tool_call_id:
            coercions = runtime_context.get("tool_argument_coercions")
            if not isinstance(coercions, dict):
                coercions = {}
                runtime_context["tool_argument_coercions"] = coercions
            coercions[normalized_tool_call_id] = list(coerced_paths)
        try:
            errors = tool.validate_params(normalized_arguments)
        except Exception as exc:
            error_text = append_parameter_error_guidance(
                f"Error validating {tool_name}: {exc}",
                tool_name=tool_name,
                tool=tool,
                arguments=normalized_arguments,
                runtime_context=runtime_context,
            )
            error_text = self._append_contract_error_example(error_text, tool_name=tool_name)
            return error_text, error_text, "error", "", "", None
        if errors:
            error_text = append_parameter_error_guidance(
                f"Error: {'; '.join(errors)}",
                tool_name=tool_name,
                tool=tool,
                arguments=normalized_arguments,
                runtime_context=runtime_context,
            )
            error_text = self._append_contract_error_example(error_text, tool_name=tool_name)
            return error_text, error_text, "error", "", "", None

        started_at = now_iso()
        started_monotonic = time.monotonic()
        # 装配路漏改的硬校验：会话在 jail 档，数据面工具却拿到了宿主实例 → 直接拒。
        # 只在 runtime_context 带 sandbox_id 时生效，宿主档不受影响。
        sandbox_id = str((runtime_context or {}).get("sandbox_id") or "").strip()
        if sandbox_id:
            from g3ku.sandbox.router import (
                JAILED_TOOL_NAMES,
                JailToolProxy,
                SandboxUnavailableProxy,
            )

            if tool_name in JAILED_TOOL_NAMES and not isinstance(
                tool, (JailToolProxy, SandboxUnavailableProxy)
            ):
                error_text = (
                    f"Error: refused to run {tool_name}: this session is jailed, but the tool "
                    "resolved to a host instance. Nothing was executed."
                )
                return error_text, error_text, "error", "", "", None
        tool_purpose = self._tool_display_purpose(tool_name, normalized_arguments)
        argument_path = self._tool_arguments_path(normalized_arguments)
        # 模型轮号：前端据此把同一次模型轮的 chip 收进同一条条带（同轮横排、轮间纵排）。
        # 只有正整数才带——老帧/旁路没有这个键时前端退回单条带，不能塞 0 或 None。
        turn_seq = (runtime_context or {}).get("frontdoor_turn_seq")
        turn_seq_value = (
            int(turn_seq)
            if isinstance(turn_seq, int) and not isinstance(turn_seq, bool) and int(turn_seq) > 0
            else 0
        )
        await self._emit_progress(
            on_progress,
            self._tool_invocation_hint(tool_name, normalized_arguments),
            event_kind="tool_start",
            event_data={
                "tool_name": tool_name,
                "arguments_text": self._tool_invocation_hint(tool_name, normalized_arguments),
                **({"arguments_path": argument_path} if argument_path else {}),
                **({"tool_purpose": tool_purpose} if tool_purpose else {}),
                **({"tool_call_id": normalized_tool_call_id} if normalized_tool_call_id else {}),
                **({"turn_seq": turn_seq_value} if turn_seq_value else {}),
            },
        )

        execute_kwargs = dict(normalized_arguments)
        session_cancel_token = runtime_context.get("cancel_token")
        per_call_cancel_token = (
            session_cancel_token.derive_child(reason=f"inline_tool:{tool_name}")
            if session_cancel_token is not None and hasattr(session_cancel_token, "derive_child")
            else session_cancel_token
        )
        background_items_changed = getattr(
            runtime_context.get("_runtime_agent_session"),
            "notify_background_items_changed",
            None,
        )
        adopt_owned_process = getattr(
            runtime_context.get("_runtime_agent_session"),
            "adopt_owned_process",
            None,
        )
        per_call_runtime = {
            **tool_facing_runtime_context(runtime_context),
            "tool_name": tool_name,
            "cancel_token": per_call_cancel_token,
            **({"tool_call_id": normalized_tool_call_id} if normalized_tool_call_id else {}),
            # 会话对象被 `tool_facing_runtime_context` 剥掉，工具只剩这个窄回调：
            # exec 后台进程启动/停止后，气泡与其它标签页要立刻重取，不能等下一次刷新。
            **(
                {"_notify_background_items_changed": background_items_changed}
                if callable(background_items_changed)
                else {}
            ),
            # 另一条窄回调：把进程句柄交给会话，`background=true` 的进程自己跑完时
            # 也能投终态事件。没有它这条道只剩 pid + log_path，结果留在日志里没人读。
            **(
                {"_adopt_background_process": adopt_owned_process}
                if callable(adopt_owned_process)
                else {}
            ),
        }
        if self._accepts_runtime_context(tool):
            execute_kwargs["__g3ku_runtime"] = per_call_runtime

        # 统一 timeout 合同：显式传参 > 全局默认（无上限）。自持工具消费统一值
        # 并自行结构化收尾；豁免工具（exempt_universal_timeout，如
        # wait/stop_tool_execution）不套外层时限；其余工具由外层（watchdog 硬
        # deadline 或薄包装）执行。
        self_enforced = bool(getattr(tool, "self_enforced_timeout", False))
        timeout_exempt = bool(getattr(tool, "exempt_universal_timeout", False))
        effective_timeout = resolve_effective_tool_timeout(normalized_arguments, per_call_runtime)
        if self_enforced:
            execute_kwargs["timeout_seconds"] = effective_timeout
        else:
            execute_kwargs.pop("timeout_seconds", None)

        async def _invoke() -> Any:
            resource_manager = getattr(self._loop, "resource_manager", None)
            # 档位读根随调用生效：工具实例是共享缓存对象，不能把会话根写进实例；
            # ContextVar 按 asyncio 任务隔离，并发会话不会互相串根。
            with pinned_read_roots(per_call_runtime.get("fs_read_roots") or ()):
                if resource_manager is not None and resource_manager.get_tool_descriptor(tool_name) is not None:
                    with resource_manager.acquire_tool(tool_name):
                        return await tool.execute(**execute_kwargs)
                return await tool.execute(**execute_kwargs)

        background_state = {"backgrounded": False}

        async def _run_tool_and_render() -> ToolJobOutcome:
            use_watchdog = actor_role_allows_watchdog(per_call_runtime)
            timed_out = False
            try:
                if use_watchdog:
                    watchdog_outcome = await run_tool_with_watchdog(
                        _invoke(),
                        tool_name=tool_name,
                        runtime_context=per_call_runtime,
                        snapshot_supplier=runtime_context.get("tool_snapshot_supplier"),
                        on_poll=None,
                        hard_timeout_seconds=None if (self_enforced or timeout_exempt) else effective_timeout,
                        universal_timeout_exempt=timeout_exempt,
                    )
                    result = watchdog_outcome.value
                    timed_out = bool(getattr(watchdog_outcome, "timed_out", False))
                elif self_enforced or timeout_exempt:
                    result = await _invoke()
                else:
                    result = await run_tool_with_hard_timeout(
                        _invoke(),
                        tool_name=tool_name,
                        timeout_seconds=effective_timeout,
                        cancel_token=per_call_cancel_token,
                    )
            except Exception as exc:
                finished_at = now_iso()
                elapsed_seconds = round(max(0.0, time.monotonic() - started_monotonic), 1)
                error_text = f"Error executing {tool_name}: {exc}"
                if is_parameter_like_tool_exception(exc):
                    error_text = append_parameter_error_guidance(
                        error_text,
                        tool_name=tool_name,
                        tool=tool,
                        arguments=normalized_arguments,
                        runtime_context=runtime_context,
                    )
                if not background_state["backgrounded"]:
                    await self._emit_progress(
                        on_progress,
                        error_text,
                        event_kind="tool_error",
                        event_data={
                            "tool_name": tool_name,
                            **({"tool_call_id": normalized_tool_call_id} if normalized_tool_call_id else {}),
                        },
                    )
                return ToolJobOutcome(
                    status="error",
                    result_text=error_text,
                    result_preview=error_text,
                    elapsed_seconds=float(elapsed_seconds or 0.0),
                    payload=(error_text, error_text, "error", started_at, finished_at, elapsed_seconds),
                )

            # 工具把参数类失败编码成结构化 `{"ok": false, "parameter_error": true}` 时，
            # 异常对象没机会到这一层；在这里用同一套指引材料补齐引导（资源工具实例、
            # 本次入参与运行时视图都在手边，指针分支不会退化）。
            result = append_parameter_error_guidance_to_result(
                result,
                tool_name=tool_name,
                tool=tool,
                arguments=normalized_arguments,
                runtime_context=runtime_context,
            )
            rendered = self._render_tool_message_content(
                result,
                runtime_context=runtime_context,
                tool_name=tool_name,
                tool=tool,
                delivery_metadata={
                    **self._tool_result_delivery_metadata(tool=tool),
                    "invocation_text": self._tool_invocation_text(tool_name, normalized_arguments),
                },
            )
            finished_at = now_iso()
            elapsed_seconds = round(max(0.0, time.monotonic() - started_monotonic), 1)
            ledger_status = self._tool_status(result if result is not None else rendered)
            job_status = (
                "timeout"
                if timed_out or self._looks_like_tool_timeout(result, rendered)
                else ledger_status
            )
            return ToolJobOutcome(
                status=job_status,
                result_text=str(rendered or ""),
                result_preview=str(rendered or ""),
                result_ref=self._rendered_result_ref(rendered),
                elapsed_seconds=float(elapsed_seconds or 0.0),
                payload=(result, rendered, ledger_status, started_at, finished_at, elapsed_seconds),
            )

        runtime_session = runtime_context.get("_runtime_agent_session")
        auto_background_seconds = 0.0
        watchdog_config = per_call_runtime.get("tool_watchdog")
        if isinstance(watchdog_config, dict):
            try:
                auto_background_seconds = max(
                    0.0, float(watchdog_config.get("auto_background_seconds") or 0.0)
                )
            except (TypeError, ValueError):
                auto_background_seconds = 0.0
        can_background = (
            auto_background_seconds > 0
            and runtime_session is not None
            and callable(getattr(runtime_session, "start_tool_job", None))
            and callable(getattr(runtime_session, "wait_tool_job", None))
        )
        job_timeout_seconds = 0.0 if timeout_exempt else float(effective_timeout or 0.0)

        token = self._loop.tools.push_runtime_context(per_call_runtime)
        detached_for_background = False
        try:
            if not can_background:
                foreground = await _run_tool_and_render()
                if foreground.payload is not None:
                    return tuple(foreground.payload)
                text = str(foreground.result_text or "")
                return text, text, "error", started_at, "", foreground.elapsed_seconds

            job, reused = runtime_session.start_tool_job(
                turn_id=str(per_call_runtime.get("turn_id") or "").strip(),
                tool_call_id=normalized_tool_call_id,
                tool_name=tool_name,
                args_hash=stable_tool_args_hash(normalized_arguments),
                hint=self._tool_invocation_hint(tool_name, normalized_arguments),
                purpose=tool_job_purpose_from_arguments(normalized_arguments),
                run=_run_tool_and_render,
                timeout_seconds=job_timeout_seconds,
                recovery_policy=(
                    "rerun_safe" if bool(getattr(tool, "rerun_safe", False)) else "model_decide"
                ),
                cancel_token=per_call_cancel_token,
            )
            if reused and bool(getattr(job, "backgrounded", False)):
                done = False
                job_outcome = None
            else:
                done, job_outcome = await runtime_session.wait_tool_job(
                    job, auto_background_seconds
                )
            if done:
                if job_outcome is not None and job_outcome.payload is not None:
                    return tuple(job_outcome.payload)
                text = str((job_outcome.result_text if job_outcome is not None else "") or "")
                return (
                    text,
                    text,
                    "error",
                    started_at,
                    "",
                    (job_outcome.elapsed_seconds if job_outcome is not None else None),
                )
            background_state["backgrounded"] = True
            if (
                session_cancel_token is not None
                and per_call_cancel_token is not None
                and per_call_cancel_token is not session_cancel_token
                and hasattr(session_cancel_token, "detach_child")
            ):
                # 交棒后 job 不再属于这次回合：会话暂停/停止不得级联杀掉它。
                session_cancel_token.detach_child(per_call_cancel_token)
                detached_for_background = True
            elapsed_seconds = round(max(0.0, time.monotonic() - started_monotonic), 1)
            synthetic = self._background_tool_result_text(
                job=job,
                tool_name=tool_name,
                elapsed_seconds=elapsed_seconds,
                timeout_seconds=job_timeout_seconds,
            )
            return synthetic, synthetic, "background", started_at, "", elapsed_seconds
        finally:
            if (
                not detached_for_background
                and session_cancel_token is not None
                and per_call_cancel_token is not None
                and per_call_cancel_token is not session_cancel_token
                and hasattr(session_cancel_token, "detach_child")
            ):
                session_cancel_token.detach_child(per_call_cancel_token)
            self._loop.tools.pop_runtime_context(token)

    @staticmethod
    def _parallel_slot_count(limit: int | None, item_count: int, *, enabled: bool) -> int:
        if not enabled or item_count <= 1:
            return 1
        if limit is None:
            return max(1, item_count)
        return max(1, int(limit) if int(limit) > 0 else 1)
