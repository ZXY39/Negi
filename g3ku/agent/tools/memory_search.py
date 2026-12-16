"""Keyword search over the caller's readable long-term memory."""

from __future__ import annotations

import json
from typing import Any

from g3ku.agent.memory_search import merge_and_page, normalize_keywords, strip_private_fields
from g3ku.agent.tools.base import Tool

# A usage signal must not hold the read path behind the memory worker's transaction.
_TOUCH_BUSY_TIMEOUT_SECONDS = 1.0


class MemorySearchTool(Tool):
    # 瞬时只读工具：不向模型暴露统一 timeout_seconds 参数。
    hide_universal_timeout_parameter = True

    def __init__(self, *, manager: Any):
        self._manager = manager

    @property
    def name(self) -> str:
        return "memory_search"

    @property
    def description(self) -> str:
        return (
            "Find retired memories and notes by keyword when the resident block has nothing on "
            "the topic. The keyword list in context is highly compressed - one word per retired "
            "memory - so when a listed keyword fits exactly, pass it as is and do not expand it: "
            "that is what guarantees the hit. Otherwise pass divergent words (synonyms, Chinese "
            "and English spellings, broader and narrower terms), up to eight. Search once per "
            "question: if nothing comes back, answer from general knowledge and say so - do not "
            "retry with reworded keywords and do not go inspect the machine. Many hits mean the "
            "keywords are too wide; narrow them before paging with offset. A note name you "
            "already have is read with memory_note, not searched. `retired_memories` carry "
            "`retired_memory_id`, the id of that retired row; `resident_memories` are memories "
            "that already came back to the resident block and carry no id."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "keywords": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 8,
                    "description": (
                        "One to eight literal, case-insensitive terms; regex syntax is not "
                        "interpreted. A term from the context keyword list that fits exactly "
                        "goes in unchanged."
                    ),
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Hits to skip in every section; page with next_offset.",
                },
            },
            "required": ["keywords"],
        }

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        errors = super().validate_params(params)
        if not normalize_keywords((params or {}).get("keywords")):
            errors.append("keywords must contain at least one non-empty term")
        return errors

    @staticmethod
    def _warm_exact_hits(hits: list[dict[str, Any]]) -> None:
        """Count a recall only for the retired rows this page returned on their own keyword.

        The page is the boundary on purpose: hits beyond it were never shown to the caller,
        so warming them would let one call reset a whole library. The write is best effort -
        the manager swallows a busy or read-only store - and a row that is back in the
        resident block is not a retired row any more, so it is never touched here.
        """

        by_manager: dict[int, tuple[Any, list[str]]] = {}
        for hit in list(hits or []):
            if not hit.get("_exact"):
                continue
            manager = hit.get("_manager")
            memory_id = str(hit.get("retired_memory_id") or "").strip()
            if manager is None or not memory_id:
                continue
            bucket = by_manager.setdefault(id(manager), (manager, []))
            bucket[1].append(memory_id)
        for manager, memory_ids in by_manager.values():
            touch = getattr(manager, "touch_retired_rows", None)
            if not callable(touch):
                continue
            touch(memory_ids, timeout=_TOUCH_BUSY_TIMEOUT_SECONDS)

    async def execute(
        self,
        keywords: list[str] | None = None,
        offset: int = 0,
        **kwargs: Any,
    ) -> str:
        runtime_raw = kwargs.pop("__g3ku_runtime", None)
        runtime = runtime_raw if isinstance(runtime_raw, dict) else {}
        terms = normalize_keywords(keywords)
        if not terms:
            return json.dumps({"ok": False, "error": "keywords_required"}, ensure_ascii=False)

        view = runtime.get("memory_view")
        session_key = str(runtime.get("session_key") or "")
        task_id = str(runtime.get("task_id") or "")
        if view is None and (session_key or task_id):
            # 私有域（会话域 / 任务域）的记忆也要搜得到：没有前门视图时按会话键与任务 id
            # 问进程内活动路由，读侧不会凭空建域。
            try:
                from g3ku.runtime.memory_scope_router import active_memory_scope_router

                router = active_memory_scope_router()
                if router is not None:
                    view = router.view_for_session(session_key, task_id=task_id)
            except Exception:
                view = None
        readers = getattr(view, "readable_managers", None) if view is not None else None
        managers = list(readers()) if callable(readers) else [self._manager]

        sections: list[dict[str, Any]] = []
        for manager in managers:
            search = getattr(manager, "search_retired_and_notes", None)
            if not callable(search):
                continue
            try:
                section = search(terms)
            except Exception as exc:  # noqa: BLE001
                return json.dumps(
                    {"ok": False, "error": f"memory_search_failed: {exc}"},
                    ensure_ascii=False,
                )
            # A hit has to remember which store answered it: the usage signal is written
            # back into that store, not into whichever manager this tool was built with.
            for key in ("retired_memories", "resident_memories"):
                for hit in list(section.get(key) or []):
                    hit["_manager"] = manager
            sections.append(section)
        if not sections:
            return json.dumps({"ok": False, "error": "no_readable_memory"}, ensure_ascii=False)

        payload = merge_and_page(sections, offset=offset, keep_private=True)
        self._warm_exact_hits(list(payload.get("retired_memories") or []))
        payload["retired_memories"] = strip_private_fields(payload.get("retired_memories") or [])
        payload["resident_memories"] = strip_private_fields(payload.get("resident_memories") or [])
        payload["ok"] = True
        payload["keywords"] = terms
        payload["offset"] = max(int(offset or 0), 0)
        return json.dumps(payload, ensure_ascii=False)
