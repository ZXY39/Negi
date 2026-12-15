from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _manager(tmp_path: Path):
    schema = importlib.import_module("g3ku.config.schema")
    return _module().MemoryManager(tmp_path, schema.MemoryToolsConfig())


def _tool(manager):
    return importlib.import_module("g3ku.agent.tools.memory_search").MemorySearchTool(manager=manager)


def _run(tool, **kwargs) -> dict:
    return json.loads(asyncio.run(tool.execute(**kwargs)))


def _add(
    manager,
    *,
    body: str,
    minimal: str,
    note_ref: str = "",
    now_iso: str = "2026-04-25T00:00:00+08:00",
) -> str:
    row = manager._memory_repo.create_memory(
        memory_body=body,
        minimal_memory=minimal,
        source="self",
        from_user=False,
        now_iso=now_iso,
        note_ref=note_ref,
    )
    return str(row["memory_id"])


def _retire(manager, memory_id: str, keyword: str, *, now_iso: str = "2026-04-25T00:00:00+08:00") -> None:
    manager._memory_repo.retire_memories([memory_id], retired_at=now_iso, keywords={memory_id: keyword})


def _write_note(manager, ref: str, body: str) -> None:
    path = manager.notes_dir / f"{ref}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def test_a_retired_row_comes_back_on_its_own_keyword(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口改成 8799 之后要重启 nginx", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")

        payload = _run(_tool(manager), keywords=["反代端口"])

        assert payload["ok"] is True
        assert payload["memories_total"] == 1
        hit = payload["memories"][0]
        assert hit["via"] == "keyword"
        assert hit["body"] == "反代端口改成 8799 之后要重启 nginx"
        assert hit["at"] == "2026-04-25"
        assert "memory_id" not in hit, "the model cannot read a row by id, so it is not handed one"
    finally:
        manager.close()


def test_a_row_whose_keyword_misses_falls_back_to_its_body(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="优雅停机后按台账续跑", minimal="停机->续跑")
        _retire(manager, memory_id, "停机台账")

        payload = _run(_tool(manager), keywords=["续跑"])

        assert payload["memories_total"] == 1
        assert "via" not in payload["memories"][0]
    finally:
        manager.close()


def test_resident_rows_are_never_returned(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="常驻块里的一条续跑规则", minimal="常驻->续跑")
        payload = _run(_tool(manager), keywords=["续跑"])
        assert payload["memories"] == []
        assert payload["searched"]["retired_memories"] == 0
    finally:
        manager.close()


def test_notes_come_back_with_one_snippet_and_the_keyword_count(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _write_note(manager, "note_restart_resume_gate", "启动锁续跑台账\n续跑台账不得被第二份 worker 抢读。\n")
        _write_note(manager, "note_other_topic", "与续跑无关的一份笔记。\n")

        payload = _run(_tool(manager), keywords=["续跑", "启动锁"])

        assert [hit["note"] for hit in payload["notes"]] == ["note_restart_resume_gate", "note_other_topic"]
        first = payload["notes"][0]
        assert first["matched"] == 2
        assert first["hits"] >= 3
        assert "续跑" in first["snippet"] and len(first["snippet"]) <= 202
        assert payload["notes"][1]["matched"] == 1
    finally:
        manager.close()


def test_a_note_named_by_a_returned_memory_is_not_repeated(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(
            manager,
            body="续跑台账的写入时机",
            minimal="续跑->台账",
            note_ref="note_restart_resume_gate",
        )
        _retire(manager, memory_id, "续跑台账")
        _write_note(manager, "note_restart_resume_gate", "续跑台账由停机流程写入。\n")

        payload = _run(_tool(manager), keywords=["续跑台账"])

        assert payload["memories_total"] == 1
        assert payload["memories"][0]["note"] == "note_restart_resume_gate"
        assert payload["notes"] == [], "the caller already has that memory and the note name"
    finally:
        manager.close()


def test_paging_is_stable_and_reports_totals(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        ids = [
            _add(manager, body=f"第 {index} 条续跑规则", minimal=f"第{index}条", now_iso=f"2026-04-25T00:00:{index:02d}+08:00")
            for index in range(25)
        ]
        for memory_id in ids:
            _retire(manager, memory_id, "续跑")

        first = _run(_tool(manager), keywords=["续跑"])
        assert len(first["memories"]) == 20
        assert first["memories_total"] == 25
        assert first["has_more"] is True and first["next_offset"] == 20

        second = _run(_tool(manager), keywords=["续跑"], offset=20)
        assert len(second["memories"]) == 5
        assert second["has_more"] is False and second["next_offset"] is None

        first_bodies = {hit["body"] for hit in first["memories"]}
        second_bodies = {hit["body"] for hit in second["memories"]}
        assert not (first_bodies & second_bodies), "paging must not repeat a hit"
        assert len(first_bodies | second_bodies) == 25
    finally:
        manager.close()


def test_keywords_must_not_be_empty(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        tool = _tool(manager)
        assert any("keywords" in item for item in tool.validate_params({}))
        payload = _run(tool, keywords=["   "])
        assert payload["ok"] is False and payload["error"] == "keywords_required"
    finally:
        manager.close()


def test_a_caller_without_readable_memory_gets_an_error(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        view = SimpleNamespace(readable_managers=lambda: [])
        payload = _run(
            _tool(manager),
            keywords=["续跑"],
            __g3ku_runtime={"memory_view": view},
        )
        assert payload["ok"] is False and payload["error"] == "no_readable_memory"
    finally:
        manager.close()


def test_the_tool_reads_the_caller_view_first(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="视图里的一条续跑规则", minimal="视图->续跑")
        _retire(manager, memory_id, "续跑")
        view = SimpleNamespace(readable_managers=lambda: [manager])

        payload = _run(_tool(manager), keywords=["续跑"], __g3ku_runtime={"memory_view": view})
        assert payload["memories_total"] == 1
        assert payload["searched"]["retired_memories"] == 1
    finally:
        manager.close()
