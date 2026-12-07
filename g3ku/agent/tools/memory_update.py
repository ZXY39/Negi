"""Queued tool for natural-language long-term memory requests."""

from __future__ import annotations

import json
from typing import Any

from g3ku.agent.tools.base import Tool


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
                }
            },
            "required": ["content"],
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        errors = super().validate_params(params)
        if not str((params or {}).get("content") or "").strip():
            errors.append("content must not be empty")
        return errors

    async def execute(
        self,
        content: str,
        **kwargs: Any,
    ) -> str:
        runtime_raw = kwargs.pop("__g3ku_runtime", None)
        runtime = runtime_raw if isinstance(runtime_raw, dict) else {}
        session_key = str(runtime.get("session_key") or "")
        manager = self._manager
        view = runtime.get("memory_view")
        if view is None and session_key:
            # 节点道/未携带视图的调用点：只有渠道会话需要问进程内活动路由（群作用域），
            # 本地会话直接用自己的 manager，避免测试/重启留下的旧路由改变本地写入目标。
            try:
                from g3ku.runtime.memory_scope_router import active_memory_scope_router
                from g3ku.runtime.session_keys import is_channel_session_key

                router = active_memory_scope_router()
                if router is not None and is_channel_session_key(session_key):
                    view = router.view_for_session(session_key)
            except Exception:
                view = None
        if view is not None:
            # 分域路由：群/DM 写各自隔离块；本地/owner 写本地。
            manager = getattr(view, "writable_manager", None)
            if manager is None:
                return json.dumps(
                    {
                        "ok": False,
                        "status": "rejected",
                        "reason": "memory_read_only",
                        "message": (
                            "This session has no writable memory manager, so nothing was queued. "
                            "Do not retry; explain to the user that memory changes are unavailable here."
                        ),
                    },
                    ensure_ascii=False,
                )
        result = await manager.enqueue_write_request(
            session_key=session_key,
            # 节点道调用带上节点出处，管理页「来源」才能把请求指回具体节点。
            node_id=str(runtime.get("node_id") or ""),
            task_id=str(runtime.get("task_id") or ""),
            decision_source="user",
            payload_text=str(content or "").strip(),
            trigger_source="memory_update_tool",
        )
        return json.dumps(result, ensure_ascii=False)
