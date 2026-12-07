"""Queued tool for natural-language long-term memory requests."""

from __future__ import annotations

import json
from typing import Any

from g3ku.agent.tools.base import Tool

SCOPE_GLOBAL = "global"
SCOPE_PRIVATE = "private"
SCOPES = (SCOPE_GLOBAL, SCOPE_PRIVATE)


class MemoryUpdateTool(Tool):
    """Queue a durable memory request for the CEO agent."""

    # 内部入队工具、瞬时完成：不向模型暴露统一 timeout_seconds 参数。
    hide_universal_timeout_parameter = True

    def __init__(self, *, manager: Any):
        self._manager = manager

    @property
    def name(self) -> str:
        return "memory_update"

    @property
    def description(self) -> str:
        return (
            "Queue a long-term memory change; do not edit `memory/` files. One call covers many needs. "
            "`scope` picks the memory domain: `global`, the shared default, for content any session "
            "or task can reuse; `private` for content only the current session or task can use — "
            "temporary ids, addresses or workarounds that mean nothing once shared or once the task ends. "
            "This only submits it—never say it is saved, revised or removed."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": (
                        "Natural-language memory request to queue for the memory agent: "
                        "what to remember, revise, or forget."
                    ),
                },
                "scope": {
                    "type": "string",
                    "enum": list(SCOPES),
                    "description": (
                        "Memory domain this change belongs to. Use `global` for content any session "
                        "or task can reuse — it is shared by default. Use `private` for content only "
                        "the current session or task can use, where sharing it or keeping it after "
                        "the task ends makes no sense, such as a temporary id, an address, or a "
                        "workaround that only helps this task. In a session isolated from global "
                        "memory this argument has no effect: the change always lands in the private domain."
                    ),
                },
            },
            "required": ["content", "scope"],
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        # `scope` 的必填与取值由 schema（required + enum）判，基类已经报得足够精确。
        errors = super().validate_params(params)
        if not str((params or {}).get("content") or "").strip():
            errors.append("content must not be empty")
        return errors

    async def execute(
        self,
        content: str,
        scope: str = "",
        **kwargs: Any,
    ) -> str:
        runtime_raw = kwargs.pop("__g3ku_runtime", None)
        runtime = runtime_raw if isinstance(runtime_raw, dict) else {}
        session_key = str(runtime.get("session_key") or "")
        node_id = str(runtime.get("node_id") or "")
        task_id = str(runtime.get("task_id") or "")
        requested_scope = str(scope or "").strip().lower()
        if requested_scope not in SCOPES:
            return json.dumps(
                {
                    "ok": False,
                    "status": "rejected",
                    "reason": "scope_required",
                    "message": (
                        "Nothing was queued: `scope` must be `global` or `private`. "
                        "Use `global` for content any session or task can reuse; use `private` "
                        "for content only the current session or task can use, such as a "
                        "temporary id, an address, or a workaround that only helps this task."
                    ),
                },
                ensure_ascii=False,
            )
        view = runtime.get("memory_view")
        if view is None and (session_key or task_id):
            # 工具调用点（节点道/无视图的调用点）按会话键与任务 id 问进程内活动路由；
            # 全局写入仍走本工具自己的 manager，旧路由不会改变全局写入目标。
            try:
                from g3ku.runtime.memory_scope_router import active_memory_scope_router

                router = active_memory_scope_router()
                if router is not None:
                    view = router.view_for_session(session_key, task_id=task_id)
            except Exception:
                view = None
        from g3ku.runtime.memory_sync_settings import is_global_memory_isolated

        try:
            isolated = bool(is_global_memory_isolated(session_key)) if session_key else False
        except Exception:
            isolated = False
        effective_scope = requested_scope
        scope_void = False
        if requested_scope == SCOPE_GLOBAL and isolated:
            effective_scope = SCOPE_PRIVATE
            scope_void = True
        if effective_scope == SCOPE_GLOBAL:
            manager = self._manager
            domain_key = SCOPE_GLOBAL
        else:
            manager = (
                view.manager_for_domain("private", create=True) if view is not None else None
            )
            domain_key = str(getattr(view, "private_domain_key", "") or "") if view is not None else ""
            if manager is None:
                return json.dumps(
                    {
                        "ok": False,
                        "status": "rejected",
                        "reason": "memory_domain_unavailable",
                        "message": (
                            "This session has no writable private memory domain, so nothing was queued. "
                            "Do not retry; explain to the user that memory changes are unavailable here."
                        ),
                    },
                    ensure_ascii=False,
                )
        result = await manager.enqueue_write_request(
            session_key=session_key,
            # 节点道调用带上节点出处，管理页「来源」才能把请求指回具体节点。
            node_id=node_id,
            task_id=task_id,
            memory_domain=effective_scope,
            domain_key=domain_key,
            decision_source="user",
            payload_text=str(content or "").strip(),
            trigger_source="memory_update_tool",
        )
        if isinstance(result, dict):
            result = {
                **result,
                "memory_domain": effective_scope,
                "domain_key": domain_key,
            }
            if scope_void:
                result["scope_void"] = True
                result["scope_note"] = (
                    "This session is isolated from global memory, so `scope` has no effect here: "
                    "the change was queued into the private domain."
                )
        return json.dumps(result, ensure_ascii=False)
