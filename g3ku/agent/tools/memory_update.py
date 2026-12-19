"""Queued tool for natural-language long-term memory requests."""

from __future__ import annotations

import json
from typing import Any

from g3ku.agent.tools.base import Tool

SCOPE_GLOBAL = "global"
SCOPE_PRIVATE = "private"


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
            "Queue a long-term memory change; do not edit `memory/` files. One call covers many needs, "
            "but it targets one area: the resident block (plain language, no ids) or retired memories "
            "(ids from memory_search's `retired_memory_id`). Fill at least one side; when both need a "
            "change, make two calls. Say in plain language what should be remembered, revised or "
            "forgotten: the memory agent reads the same memory this session sees and decides which "
            "memory domain the change belongs to, so there is no domain argument to pick. An id whose "
            "memory already came back to the resident block is queued as an ordinary resident request. "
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
                        "Natural-language memory request about the resident block, queued for the "
                        "memory agent: what to remember, revise, or forget."
                    ),
                },
                "retired_content": {
                    "type": "string",
                    "description": (
                        "Natural-language request about the retired memories named in "
                        "`retired_memory_ids`: what to revise in them, or why one of them goes."
                    ),
                },
                "retired_memory_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Ids of retired memories, copied from `retired_memory_id` in a memory_search "
                        "answer. Do not invent ids and do not pass ids of resident memories."
                    ),
                },
            },
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        errors = super().validate_params(params)
        payload = params or {}
        content = str(payload.get("content") or "").strip()
        retired_content = str(payload.get("retired_content") or "").strip()
        raw_ids = payload.get("retired_memory_ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            errors.append("retired_memory_ids should be array")
            raw_ids = None
        ids = [str(item or "").strip() for item in list(raw_ids or [])]
        if any(not item for item in ids):
            errors.append("retired_memory_ids items must not be empty")
        if ids and not retired_content:
            errors.append("retired_memory_ids needs retired_content: say what to change about them")
        elif not content and not retired_content:
            errors.append("content or retired_content must not be empty")
        return errors

    @staticmethod
    def _domain_for_manager(view: Any, manager: Any) -> tuple[str, str]:
        """Which domain a readable manager is, as the queue row records it."""

        if view is None:
            return SCOPE_GLOBAL, SCOPE_GLOBAL
        try:
            if manager is getattr(view, "local_manager", None):
                return SCOPE_GLOBAL, SCOPE_GLOBAL
            task_key = str(getattr(view, "task_domain_key", "") or "")
            if task_key and manager is view.task_domain_manager():
                return SCOPE_PRIVATE, f"task:{getattr(view, 'task_id', '')}"
            if manager is view.session_domain_manager():
                private_kind = str(getattr(view, "private_kind", "") or "")
                private_key = str(getattr(view, "private_key", "") or "")
                if private_kind == "session":
                    return SCOPE_PRIVATE, f"session:{getattr(view, 'session_key', '')}"
                if private_kind and private_key:
                    return SCOPE_PRIVATE, f"{private_kind}:{private_key}"
                return SCOPE_PRIVATE, str(getattr(view, "private_domain_key", "") or "")
        except Exception:
            return "", ""
        return "", ""

    def _resident_owner(self, view: Any) -> tuple[Any, str, str]:
        """常驻侧请求排进哪个队列：能读全局就排全局，否则排本会话/任务的私有域。

        落写域由记忆 agent 处理时自己选；这里只决定这条请求由哪个队列的 worker 接走，
        也就是记忆 agent 能看到哪些域（来源侧读得到的全部）。
        """

        if view is None:
            return self._manager, SCOPE_GLOBAL, SCOPE_GLOBAL
        try:
            if not view.isolated_from_global:
                manager = view.global_manager
                if manager is not None:
                    return manager, SCOPE_GLOBAL, SCOPE_GLOBAL
            private = view.manager_for_domain(SCOPE_PRIVATE, create=True)
            if private is not None:
                return private, SCOPE_PRIVATE, str(getattr(view, "private_domain_key", "") or "")
        except Exception:
            return None, "", ""
        return None, "", ""

    async def execute(
        self,
        content: str = "",
        retired_content: str = "",
        retired_memory_ids: list[str] | None = None,
        **kwargs: Any,
    ) -> str:
        runtime_raw = kwargs.pop("__g3ku_runtime", None)
        runtime = runtime_raw if isinstance(runtime_raw, dict) else {}
        session_key = str(runtime.get("session_key") or "")
        node_id = str(runtime.get("node_id") or "")
        task_id = str(runtime.get("task_id") or "")
        resident_text = str(content or "").strip()
        retired_text = str(retired_content or "").strip()
        ids = [str(item or "").strip() for item in list(retired_memory_ids or []) if str(item or "").strip()]
        if not resident_text and not retired_text:
            return json.dumps(
                {
                    "ok": False,
                    "status": "rejected",
                    "reason": "empty_request",
                    "message": "Nothing was queued: fill `content`, `retired_content`, or both.",
                },
                ensure_ascii=False,
            )
        if ids and not retired_text:
            return json.dumps(
                {
                    "ok": False,
                    "status": "rejected",
                    "reason": "retired_content_required",
                    "message": (
                        "Nothing was queued: `retired_memory_ids` needs `retired_content` "
                        "saying what to change about those memories."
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

        # Resolve every id before anything is queued: a bad id must not leave half a
        # request behind.
        retired_targets: list[tuple[Any, list[str]]] = []
        resident_targets: list[tuple[Any, list[str]]] = []
        if ids:
            readers = getattr(view, "readable_managers", None) if view is not None else None
            managers = list(readers()) if callable(readers) else [self._manager]
            for memory_id in ids:
                found_manager: Any = None
                found_row: dict[str, Any] | None = None
                for manager in managers:
                    lookup = getattr(manager, "memory_row", None)
                    if not callable(lookup):
                        continue
                    row = lookup(memory_id)
                    if row is not None:
                        found_manager = manager
                        found_row = row
                        break
                if found_manager is None or found_row is None:
                    return json.dumps(
                        {
                            "ok": False,
                            "status": "rejected",
                            "reason": "retired_memory_not_found",
                            "message": (
                                f"Nothing was queued: {memory_id} is not a memory this caller can "
                                "read. Ids come from memory_search's `retired_memory_id`; a memory "
                                "from a domain you cannot read is refused, not guessed."
                            ),
                        },
                        ensure_ascii=False,
                    )
                bucket = (
                    retired_targets
                    if str(found_row.get("consolidated_into") or "").strip()
                    else resident_targets
                )
                for entry in bucket:
                    if entry[0] is found_manager:
                        entry[1].append(memory_id)
                        break
                else:
                    bucket.append((found_manager, [memory_id]))

        resident_result: dict[str, Any] | None = None
        if resident_text:
            manager, memory_domain, domain_key = self._resident_owner(view)
            if manager is None:
                return json.dumps(
                    {
                        "ok": False,
                        "status": "rejected",
                        "reason": "memory_domain_unavailable",
                        "message": (
                            "This session has no writable memory domain, so nothing was queued. "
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
                memory_domain=memory_domain,
                domain_key=domain_key,
                decision_source="user",
                payload_text=resident_text,
                trigger_source="memory_update_tool",
            )
            if isinstance(result, dict):
                resident_result = {
                    **result,
                    "memory_domain": memory_domain,
                    "domain_key": domain_key,
                }
            else:
                resident_result = {"ok": True, "status": "queued"}

        retired_results: list[dict[str, Any]] = []
        for manager, manager_ids in retired_targets:
            memory_domain, domain_key = self._domain_for_manager(view, manager)
            enqueue = getattr(manager, "enqueue_retired_edit_request", None)
            if not callable(enqueue):
                return json.dumps(
                    {
                        "ok": False,
                        "status": "rejected",
                        "reason": "retired_edit_unavailable",
                        "message": "Nothing was queued: this memory domain cannot take retired edits.",
                    },
                    ensure_ascii=False,
                )
            result = await enqueue(
                session_key=session_key,
                node_id=node_id,
                task_id=task_id,
                memory_domain=memory_domain,
                domain_key=domain_key,
                decision_source="user",
                payload_text=retired_text,
                trigger_source="memory_update_tool",
                retired_memory_ids=list(manager_ids),
            )
            receipt = dict(result) if isinstance(result, dict) else {"ok": True, "status": "queued"}
            receipt["area"] = "retired"
            receipt["retired_memory_ids"] = list(manager_ids)
            retired_results.append(receipt)
        for manager, manager_ids in resident_targets:
            memory_domain, domain_key = self._domain_for_manager(view, manager)
            result = await manager.enqueue_write_request(
                session_key=session_key,
                node_id=node_id,
                task_id=task_id,
                memory_domain=memory_domain,
                domain_key=domain_key,
                decision_source="user",
                payload_text=(
                    f"{retired_text}\n"
                    f"（这些记忆现在在常驻块里，按内容找到它们：{', '.join(manager_ids)}）"
                ),
                trigger_source="memory_update_tool",
            )
            receipt = dict(result) if isinstance(result, dict) else {"ok": True, "status": "queued"}
            receipt["area"] = "resident"
            receipt["auto_resident_memory_ids"] = list(manager_ids)
            receipt["note"] = (
                "These memories already came back to the resident block, so the request was queued "
                "as an ordinary resident change."
            )
            retired_results.append(receipt)

        payload: dict[str, Any] = {"ok": True, "status": "queued"}
        for source in (resident_result, retired_results[0] if retired_results else None):
            if source:
                payload.update({key: value for key, value in dict(source).items() if key != "ok"})
        if retired_results:
            payload["retired_requests"] = retired_results
        return json.dumps(payload, ensure_ascii=False)
