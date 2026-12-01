"""Tool for loading detailed memory notes by short ref."""

from __future__ import annotations

import json
from typing import Any

from g3ku.agent.tools.base import Tool


class MemoryNoteTool(Tool):
    # 内部入队工具、瞬时完成：不向模型暴露统一 timeout_seconds 参数。
    hide_universal_timeout_parameter = True

    def __init__(self, *, manager: Any):
        self._manager = manager

    @property
    def name(self) -> str:
        return "memory_note"

    @property
    def description(self) -> str:
        return (
            "Load notes by handle (not the label). Use ref for one or refs for many; "
            "batch returns {notes, errors}. Read before you state a rule; a row is not an answer."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "ref": {
                    "type": "string",
                    "description": "The handle token alone (what follows the block's 'note:' label), or a note name without the .md suffix.",
                },
                "refs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Several note handles or note names to read in one call.",
                },
            },
            "required": [],
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        errors = super().validate_params(params)
        payload = params or {}
        raw_refs = payload.get("refs")
        refs: list[Any] = raw_refs if isinstance(raw_refs, list) else []
        if raw_refs is not None and not isinstance(raw_refs, list):
            errors.append("refs should be array")
        if any(not str(item or "").strip() for item in refs):
            errors.append("refs items must not be empty")
        if not str(payload.get("ref") or "").strip() and not any(
            str(item or "").strip() for item in refs
        ):
            errors.append("ref or refs must not be empty")
        return errors

    async def execute(
        self,
        ref: str = "",
        refs: list[str] | None = None,
        **kwargs: Any,
    ) -> str:
        runtime_raw = kwargs.pop("__g3ku_runtime", None)
        runtime = runtime_raw if isinstance(runtime_raw, dict) else {}
        view = runtime.get("memory_view")
        session_key = str(runtime.get("session_key") or "")
        if view is None and session_key:
            try:
                from g3ku.runtime.memory_scope_router import active_memory_scope_router
                from g3ku.runtime.session_keys import is_channel_session_key

                router = active_memory_scope_router()
                if router is not None and is_channel_session_key(session_key):
                    view = router.view_for_session(session_key)
            except Exception:
                view = None
        if view is not None and callable(getattr(view, "read_note", None)):
            # 群聊只查本群；本地/第三方私聊查本地。群视图不回落读本地 note。
            read_note = view.read_note
        else:
            read_note = self._manager.load_note

        requested: list[str] = []
        for value in [ref, *(refs or [])]:
            normalized = str(value or "").strip()
            if normalized and normalized not in requested:
                requested.append(normalized)
        if refs is None and len(requested) == 1:
            return read_note(requested[0])

        notes: dict[str, str] = {}
        errors: dict[str, str] = {}
        for requested_ref in requested:
            try:
                notes[requested_ref] = read_note(requested_ref)
            except Exception as exc:
                errors[requested_ref] = str(exc or "memory note read failed").strip()
        return json.dumps({"notes": notes, "errors": errors}, ensure_ascii=False)
