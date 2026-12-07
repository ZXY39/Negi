from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from g3ku.content import ContentNavigationService, parse_content_envelope
from g3ku.resources.tool_settings import ContentToolSettings, runtime_tool_settings
from g3ku.runtime.tool_error_guidance import is_parameter_like_tool_exception
from g3ku.utils.helpers import model_data_root, resolve_model_path


class ContentTool:
    def __init__(self, *, workspace: Path, content_store: ContentNavigationService | None = None) -> None:
        self._workspace = Path(workspace)
        self._content_store = content_store or ContentNavigationService(workspace=workspace)

    @staticmethod
    def _runtime_temp_root(runtime: dict[str, Any] | None) -> Path | None:
        raw = str((runtime or {}).get('task_temp_dir') or '').strip()
        if not raw:
            return None
        try:
            return Path(raw).expanduser()
        except Exception:
            return None

    def _normalize_model_path(self, raw_path: str, runtime: dict[str, Any] | None) -> str:
        """Bind the model's path to its anchor while the runtime context is still in hand."""
        if not raw_path or raw_path.startswith('artifact:'):
            return raw_path
        try:
            resolved = resolve_model_path(
                raw_path,
                workspace=self._workspace,
                temp_root=self._runtime_temp_root(runtime),
                data_root=model_data_root(),
            )
        except ValueError:
            return raw_path
        return str(resolved)

    @staticmethod
    def _normalize_ref(ref: str | None) -> str:
        envelope = parse_content_envelope(ref)
        if envelope is not None:
            return str(envelope.ref or '').strip()
        return str(ref or '').strip()
    @staticmethod
    def _runtime_image_multimodal_enabled(runtime: dict[str, Any] | None) -> bool:
        payload = runtime if isinstance(runtime, dict) else {}
        return bool(payload.get('image_multimodal_enabled'))

    @staticmethod
    def _runtime_image_model_display_name(runtime: dict[str, Any] | None) -> str:
        payload = runtime if isinstance(runtime, dict) else {}
        return str(payload.get('image_model_display_name') or '').strip()

    @staticmethod
    def _image_open_rejected_payload(display_name: str = '') -> dict[str, Any]:
        # 点名当前模型配置：模型要能自己判断"是这颗没勾"而不是"图坏了"，才会去换配置或
        # 告诉用户，而不是原地重试同一颗。
        if str(display_name or '').strip():
            return {
                'ok': False,
                'error': (
                    f'当前模型配置名称是({str(display_name).strip()})没有勾选多模态能力因此无法打开图片；'
                    f'需要看图请把**本会话**的模型选择切到已勾选多模态的配置后再试；不要为此改全局模型链。'
                ),
            }
        return {'ok': False, 'error': '非多模态模型无法打开图片'}

    @staticmethod
    def _image_open_success_payload(*, descriptor: dict[str, Any], target: str) -> dict[str, Any]:
        path = str(descriptor.get('path') or '').strip()
        requested_ref = str(descriptor.get('requested_ref') or '').strip()
        resolved_ref = str(descriptor.get('resolved_ref') or '').strip()
        wrapper_ref = str(descriptor.get('wrapper_ref') or '').strip()
        wrapper_depth = int(descriptor.get('wrapper_depth') or 0)
        mime_type = str(descriptor.get('mime_type') or 'image/png').strip() or 'image/png'
        display_name = str(descriptor.get('display_name') or Path(path).name or path).strip() or path or 'image'
        payload: dict[str, Any] = {
            'ok': True,
            'operation': 'open',
            'target': target,
            'content_kind': 'image',
            'mime_type': mime_type,
            'requested_path': path,
            'requested_ref': requested_ref,
            'resolved_ref': resolved_ref,
            'wrapper_ref': wrapper_ref,
            'wrapper_depth': wrapper_depth,
            'summary': (
                f'Image {display_name} is open. Its pixels ride the very next request of this session, '
                'appended at the end of that request, and stay in the retained-image appendix until the '
                'context budget retires them. If a hop ever shows no image, call content_open on the same '
                'path again before that hop: a re-open re-appends the pixels at the end of the next request.'
            ),
            'multimodal_open_pending': True,
            'runtime_image_target': {
                'path': path,
                'mime_type': mime_type,
                'source_ref': resolved_ref,
                'display_name': display_name,
            },
        }
        return payload

    def _open_image_target_payload(
        self,
        *,
        target: str,
        runtime: dict[str, Any] | None,
        ref: str | None = None,
        path: str | None = None,
        view: str | None = None,
    ) -> dict[str, Any] | None:
        descriptor = self._content_store.open_target_descriptor(
            ref=ref,
            path=path,
            view=str(view or 'canonical'),
        )
        if not self._content_store.is_image_mime_type(descriptor.get('mime_type')):
            return None
        if not self._runtime_image_multimodal_enabled(runtime):
            return self._image_open_rejected_payload(self._runtime_image_model_display_name(runtime))
        from g3ku.runtime import image_admission
        from g3ku.runtime.image_capability import build_image_invalid_text
        from g3ku.runtime.web_ceo_sessions import WEB_CEO_IMAGE_UPLOAD_MAX_BYTES

        admission = image_admission.admit_image(
            str(descriptor.get('path') or ''),
            display_name=str(descriptor.get('display_name') or '').strip(),
            mime_type=str(descriptor.get('mime_type') or '').strip(),
            max_bytes=WEB_CEO_IMAGE_UPLOAD_MAX_BYTES,
        )
        if not admission.ok:
            return {
                'ok': False,
                'content_kind': 'image',
                'requested_path': admission.path,
                'invalid_reason': admission.reason_code,
                'error': build_image_invalid_text(
                    path=admission.path,
                    reason_text=admission.reason_text,
                ),
            }
        return self._image_open_success_payload(descriptor=descriptor, target=target)

    def _execute_operation(
        self,
        *,
        operation: str,
        ref: str | None = None,
        path: str | None = None,
        query: str | None = None,
        view: str | None = None,
        limit: int | None = None,
        before: int | None = None,
        after: int | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        around_line: int | None = None,
        window: int | None = None,
        lines: int | None = None,
        start_char: int | None = None,
        end_char: int | None = None,
    ) -> dict[str, Any]:
        if operation == "describe":
            return self._content_store.describe(ref=ref, path=path, view=str(view or "canonical"))
        if operation == "search":
            return self._content_store.search(
                ref=ref,
                path=path,
                query=str(query or ""),
                view=str(view or "canonical"),
                limit=int(limit or 10),
                before=int(before or 2),
                after=int(after or 2),
            )
        if operation == "open":
            return self._content_store.open(
                ref=ref,
                path=path,
                view=str(view or "canonical"),
                start_line=int(start_line) if start_line is not None else None,
                end_line=int(end_line) if end_line is not None else None,
                around_line=int(around_line) if around_line is not None else None,
                window=int(window) if window is not None else None,
                start_char=int(start_char) if start_char is not None else None,
                end_char=int(end_char) if end_char is not None else None,
            )
        if operation == "head":
            return self._content_store.head(ref=ref, path=path, view=str(view or "canonical"), lines=int(lines or 80))
        if operation == "tail":
            return self._content_store.tail(ref=ref, path=path, view=str(view or "canonical"), lines=int(lines or 80))
        raise ValueError(f"Unsupported content action: {operation}")

    async def _run_operation(self, **kwargs: Any) -> dict[str, Any]:
        """search 走线程池：大目标流式搜索带 30s 超时，不能阻塞事件循环。"""
        operation = str(kwargs.get("operation") or "").strip().lower()
        if operation == "search":
            return await asyncio.to_thread(lambda: self._execute_operation(**kwargs))
        return self._execute_operation(**kwargs)

    async def _attempt_single_target_operation(
        self,
        *,
        operation: str,
        target: str,
        runtime: dict[str, Any] | None,
        ref: str | None = None,
        path: str | None = None,
        query: str | None = None,
        view: str | None = None,
        limit: int | None = None,
        before: int | None = None,
        after: int | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        around_line: int | None = None,
        window: int | None = None,
        lines: int | None = None,
        start_char: int | None = None,
        end_char: int | None = None,
    ) -> dict[str, Any]:
        try:
            if operation == 'open':
                image_payload = self._open_image_target_payload(
                    target=target,
                    runtime=runtime,
                    ref=ref,
                    path=path,
                    view=view,
                )
                if image_payload is not None:
                    payload = image_payload
                elif target == "ref":
                    payload = await self._run_operation(
                        operation=operation,
                        ref=ref,
                        query=query,
                        view=view,
                        limit=limit,
                        before=before,
                        after=after,
                        start_line=start_line,
                        end_line=end_line,
                        around_line=around_line,
                        window=window,
                        lines=lines,
                        start_char=start_char,
                        end_char=end_char,
                    )
                elif target == "path":
                    payload = await self._run_operation(
                        operation=operation,
                        path=path,
                        query=query,
                        view=view,
                        limit=limit,
                        before=before,
                        after=after,
                        start_line=start_line,
                        end_line=end_line,
                        around_line=around_line,
                        window=window,
                        lines=lines,
                        start_char=start_char,
                        end_char=end_char,
                    )
                else:
                    raise ValueError(f"unsupported content target: {target}")
            elif target == "ref":
                payload = await self._run_operation(
                    operation=operation,
                    ref=ref,
                    query=query,
                    view=view,
                    limit=limit,
                    before=before,
                    after=after,
                    start_line=start_line,
                    end_line=end_line,
                    around_line=around_line,
                    window=window,
                    lines=lines,
                )
            elif target == "path":
                payload = await self._run_operation(
                    operation=operation,
                    path=path,
                    query=query,
                    view=view,
                    limit=limit,
                    before=before,
                    after=after,
                    start_line=start_line,
                    end_line=end_line,
                    around_line=around_line,
                    window=window,
                    lines=lines,
                )
            else:
                raise ValueError(f"unsupported content target: {target}")
        except Exception as exc:
            payload = {"ok": False, "error": str(exc)}
            # 参数类异常在这里就被结构化成回执，异常对象出不了 content 层；执行道靠这个
            # 布尔决定是否追加引导（判据与异常车道同一个谓词：PermissionError /
            # FileNotFoundError 等一律不挂）。
            if is_parameter_like_tool_exception(exc):
                payload["parameter_error"] = True
        normalized = dict(payload)
        normalized.setdefault("ok", bool(normalized.get("ref") or normalized.get("hits") or normalized.get("excerpt") or normalized.get("content")))
        normalized["target"] = target
        if ref is not None:
            normalized.setdefault("input_ref", str(ref))
        if path is not None:
            normalized.setdefault("input_path", str(path))
        return normalized

    @staticmethod
    def _combine_target_results(
        *,
        operation: str,
        ref: str,
        path: str,
        ref_result: dict[str, Any],
        path_result: dict[str, Any],
    ) -> dict[str, Any]:
        targets = {"ref": ref_result, "path": path_result}
        successes = [name for name, payload in targets.items() if payload.get("ok") is True]
        failures = [name for name, payload in targets.items() if payload.get("ok") is not True]
        payload: dict[str, Any] = {
            "ok": bool(successes),
            "combined": True,
            "operation": operation,
            "requested_ref": str(ref or "").strip(),
            "requested_path": str(path or "").strip(),
            "targets": targets,
            "success_count": len(successes),
            "failure_count": len(failures),
            "partial": bool(successes) and bool(failures),
        }
        if not successes:
            payload["error"] = "all requested content targets failed"
        return payload

    async def execute(
        self,
        action: str,
        ref: str | None = None,
        path: str | None = None,
        query: str | None = None,
        view: str | None = None,
        limit: int | None = None,
        before: int | None = None,
        after: int | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        around_line: int | None = None,
        window: int | None = None,
        lines: int | None = None,
        start_char: int | None = None,
        end_char: int | None = None,
        __g3ku_runtime: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> str:
        runtime = __g3ku_runtime if isinstance(__g3ku_runtime, dict) else None
        if runtime is None:
            fallback_runtime = kwargs.get('__g3ku_runtime')
            runtime = fallback_runtime if isinstance(fallback_runtime, dict) else None
        operation = str(action or "").strip().lower()
        normalized_ref = str(ref or "").strip()
        path = self._normalize_model_path(str(path or "").strip(), runtime) or None
        normalized_path = str(path or "").strip()
        try:
            if normalized_ref and normalized_path and operation in {"search", "open"}:
                ref_result = await self._attempt_single_target_operation(
                    operation=operation,
                    target="ref",
                    runtime=runtime,
                    ref=normalized_ref,
                    view=view,
                    query=query,
                    limit=limit,
                    before=before,
                    after=after,
                    start_line=start_line,
                    end_line=end_line,
                    around_line=around_line,
                    window=window,
                    lines=lines,
                    start_char=start_char,
                    end_char=end_char,
                )
                path_result = await self._attempt_single_target_operation(
                    operation=operation,
                    target="path",
                    runtime=runtime,
                    path=normalized_path,
                    view=view,
                    query=query,
                    limit=limit,
                    before=before,
                    after=after,
                    start_line=start_line,
                    end_line=end_line,
                    around_line=around_line,
                    window=window,
                    lines=lines,
                    start_char=start_char,
                    end_char=end_char,
                )
                return json.dumps(
                    self._combine_target_results(
                        operation=operation,
                        ref=normalized_ref,
                        path=normalized_path,
                        ref_result=ref_result,
                        path_result=path_result,
                    ),
                    ensure_ascii=False,
                )
            if operation == 'open' and normalized_path:
                return json.dumps(
                    await self._attempt_single_target_operation(
                        operation=operation,
                        target='path',
                        runtime=runtime,
                        path=normalized_path,
                        query=query,
                        view=view,
                        limit=limit,
                        before=before,
                        after=after,
                        start_line=start_line,
                        end_line=end_line,
                        around_line=around_line,
                        window=window,
                        lines=lines,
                        start_char=start_char,
                        end_char=end_char,
                    ),
                    ensure_ascii=False,
                )
            if operation == 'open' and normalized_ref:
                return json.dumps(
                    await self._attempt_single_target_operation(
                        operation=operation,
                        target='ref',
                        runtime=runtime,
                        ref=normalized_ref,
                        query=query,
                        view=view,
                        limit=limit,
                        before=before,
                        after=after,
                        start_line=start_line,
                        end_line=end_line,
                        around_line=around_line,
                        window=window,
                        lines=lines,
                        start_char=start_char,
                        end_char=end_char,
                    ),
                    ensure_ascii=False,
                )
            return json.dumps(
                await self._run_operation(
                    operation=operation,
                    ref=ref,
                    path=path,
                    query=query,
                    view=view,
                    limit=limit,
                    before=before,
                    after=after,
                    start_line=start_line,
                    end_line=end_line,
                    around_line=around_line,
                    window=window,
                    lines=lines,
                    start_char=start_char,
                    end_char=end_char,
                ),
                ensure_ascii=False,
            )
        except Exception as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


class ContentActionTool:
    def __init__(self, delegate: ContentTool, *, action: str, fixed_kwargs: dict[str, Any] | None = None) -> None:
        self._delegate = delegate
        self._action = str(action or '').strip().lower()
        self._fixed_kwargs = dict(fixed_kwargs or {})

    async def execute(self, __g3ku_runtime: dict[str, Any] | None = None, **kwargs: Any) -> str:
        call_kwargs = dict(self._fixed_kwargs)
        call_kwargs.update(kwargs)
        call_kwargs.pop('action', None)
        return await self._delegate.execute(
            action=self._action,
            __g3ku_runtime=__g3ku_runtime,
            **call_kwargs,
        )


def build_content_tool(runtime) -> ContentTool:
    descriptor_name = str(getattr(getattr(runtime, 'resource_descriptor', None), 'name', '') or 'content_open').strip()
    settings = runtime_tool_settings(runtime, ContentToolSettings, tool_name=descriptor_name)
    service = getattr(runtime.services, "main_task_service", None)
    shared_store = getattr(service, "content_store", None) if service is not None else None
    artifact_store = getattr(shared_store, "_artifact_store", None)
    artifact_lookup = getattr(shared_store, "_artifact_lookup", None)
    if artifact_store is None and service is not None:
        artifact_store = getattr(service, "artifact_store", None)
    if artifact_lookup is None and service is not None:
        artifact_lookup = getattr(service, "store", None) or artifact_store
    content_store = ContentNavigationService(
        workspace=runtime.workspace,
        allowed_dir=runtime.workspace if settings.restrict_to_workspace else None,
        artifact_store=artifact_store,
        artifact_lookup=artifact_lookup,
        rg_threshold_bytes=settings.rg_search_threshold_bytes,
        rg_max_bytes=settings.rg_search_max_bytes,
        rg_path=settings.rg_path,
    )
    return ContentTool(workspace=runtime.workspace, content_store=content_store)


def build_single_purpose_content_tool(runtime, *, action: str, fixed_kwargs: dict[str, Any] | None = None) -> ContentActionTool:
    return ContentActionTool(
        build_content_tool(runtime),
        action=action,
        fixed_kwargs=fixed_kwargs,
    )
