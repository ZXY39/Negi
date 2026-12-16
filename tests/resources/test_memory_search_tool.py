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


def _bring_back(manager, memory_id: str) -> None:
    """What a reflux does to a row, without the machine lane that will own it."""

    conn = manager._memory_repo._connect()
    try:
        with conn:
            conn.execute(
                "UPDATE memories SET consolidated_into = '', retired_at = '' WHERE memory_id = ?",
                (memory_id,),
            )
    finally:
        conn.close()


def _pass_every_row_by_once(manager, *, now_iso: str = "2026-04-25T01:00:00+08:00") -> None:
    manager._memory_repo.apply_mutation(
        adds=[], rewrites=[], deletes=[], inspired_memory_ids=[], now_iso=now_iso
    )


def _row(manager, memory_id: str) -> dict:
    for row in manager._memory_repo.list_memories():
        if str(row.get("memory_id") or "") == memory_id:
            return row
    raise AssertionError(f"row {memory_id} is gone")


def test_a_retired_row_comes_back_on_its_own_keyword(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口改成 8799 之后要重启 nginx", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")

        payload = _run(_tool(manager), keywords=["反代端口"])

        assert payload["ok"] is True
        assert payload["retired_total"] == 1
        hit = payload["retired_memories"][0]
        assert hit["via"] == "keyword"
        assert hit["body"] == "反代端口改成 8799 之后要重启 nginx"
        assert hit["at"] == "2026-04-25"
        assert hit["retired_memory_id"] == memory_id
        assert payload["resident_memories"] == []
    finally:
        manager.close()


def test_a_row_whose_keyword_misses_falls_back_to_its_body(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="优雅停机后按台账续跑", minimal="停机->续跑")
        _retire(manager, memory_id, "停机台账")

        payload = _run(_tool(manager), keywords=["续跑"])

        assert payload["retired_total"] == 1
        assert "via" not in payload["retired_memories"][0]
    finally:
        manager.close()


def test_resident_rows_without_a_keyword_are_never_returned(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="常驻块里的一条续跑规则", minimal="常驻->续跑")
        payload = _run(_tool(manager), keywords=["续跑"])
        assert payload["retired_memories"] == []
        assert payload["resident_memories"] == []
        assert payload["searched"]["retired_memories"] == 0
        assert payload["searched"]["resident_keyword_rows"] == 0
    finally:
        manager.close()


def test_a_row_that_came_back_answers_on_its_keyword_without_an_id(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="优雅停机后按台账续跑", minimal="停机->续跑")
        _retire(manager, memory_id, "停机台账")
        _bring_back(manager, memory_id)

        payload = _run(_tool(manager), keywords=["停机台账"])

        assert payload["retired_memories"] == []
        assert payload["retired_total"] == 0
        assert payload["resident_total"] == 1
        hit = payload["resident_memories"][0]
        assert hit["resident"] is True
        assert hit["body"] == "优雅停机后按台账续跑"
        assert "retired_memory_id" not in hit
        assert "memory_id" not in hit
        assert payload["searched"]["resident_keyword_rows"] == 1
    finally:
        manager.close()


def test_a_row_that_came_back_is_not_matched_on_its_body(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="优雅停机后按台账续跑", minimal="停机->续跑")
        _retire(manager, memory_id, "停机台账")
        _bring_back(manager, memory_id)

        payload = _run(_tool(manager), keywords=["续跑"])

        assert payload["resident_memories"] == []
    finally:
        manager.close()


def test_an_exact_keyword_recall_warms_only_the_rows_this_page_returned(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        ids = [
            _add(
                manager,
                body=f"第 {index} 条续跑规则",
                minimal=f"第{index}条",
                now_iso=f"2026-04-25T00:00:{index:02d}+08:00",
            )
            for index in range(25)
        ]
        for memory_id in ids:
            _retire(manager, memory_id, "续跑")
        _pass_every_row_by_once(manager)

        first = _run(_tool(manager), keywords=["续跑"])
        assert len(first["retired_memories"]) == 20
        assert first["has_more"] is True

        warmed = {str(row["memory_id"]) for row in manager._memory_repo.list_memories() if int(row["passed_count"]) == 0}
        assert len(warmed) == 20
        for memory_id in warmed:
            assert str(_row(manager, memory_id)["last_touched_at"] or "").strip()
        cold = [memory_id for memory_id in ids if memory_id not in warmed]
        assert len(cold) == 5
        for memory_id in cold:
            assert int(_row(manager, memory_id)["passed_count"]) == 1
            assert str(_row(manager, memory_id)["last_touched_at"] or "") == ""

        second = _run(_tool(manager), keywords=["续跑"], offset=20)
        assert len(second["retired_memories"]) == 5
        assert all(int(_row(manager, memory_id)["passed_count"]) == 0 for memory_id in cold)
    finally:
        manager.close()


def test_a_partial_keyword_hit_is_not_a_precise_recall(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="续跑台账由停机流程写入", minimal="续跑->台账")
        _retire(manager, memory_id, "续跑台账")
        _pass_every_row_by_once(manager)

        payload = _run(_tool(manager), keywords=["续跑"])

        assert payload["retired_total"] == 1
        assert payload["retired_memories"][0]["via"] == "keyword"
        assert int(_row(manager, memory_id)["passed_count"]) == 1
        assert str(_row(manager, memory_id)["last_touched_at"] or "") == ""
    finally:
        manager.close()


def test_a_body_hit_is_not_a_precise_recall(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="优雅停机后按台账续跑", minimal="停机->续跑")
        _retire(manager, memory_id, "停机台账")
        _pass_every_row_by_once(manager)

        payload = _run(_tool(manager), keywords=["续跑"])

        assert payload["retired_total"] == 1
        assert int(_row(manager, memory_id)["passed_count"]) == 1
    finally:
        manager.close()


def test_an_exact_recall_ignores_case(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="Reflux brings a retired row back", minimal="reflux->back")
        _retire(manager, memory_id, "Reflux")
        _pass_every_row_by_once(manager)

        payload = _run(_tool(manager), keywords=["reflux"])

        assert payload["retired_memories"][0]["via"] == "keyword"
        assert int(_row(manager, memory_id)["passed_count"]) == 0
        assert str(_row(manager, memory_id)["last_touched_at"] or "").strip()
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

        assert payload["retired_total"] == 1
        assert payload["retired_memories"][0]["note"] == "note_restart_resume_gate"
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
        assert len(first["retired_memories"]) == 20
        assert first["retired_total"] == 25
        assert first["has_more"] is True and first["next_offset"] == 20

        second = _run(_tool(manager), keywords=["续跑"], offset=20)
        assert len(second["retired_memories"]) == 5
        assert second["has_more"] is False and second["next_offset"] is None

        first_bodies = {hit["body"] for hit in first["retired_memories"]}
        second_bodies = {hit["body"] for hit in second["retired_memories"]}
        assert not (first_bodies & second_bodies), "paging must not repeat a hit"
        assert len(first_bodies | second_bodies) == 25
    finally:
        manager.close()


def test_reading_a_note_warms_every_retired_row_that_owns_it(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _write_note(manager, "note_restart_resume_gate", "续跑台账由停机流程写入。\n")
        first = _add(manager, body="续跑台账的写入时机", minimal="续跑->台账", note_ref="note_restart_resume_gate")
        second = _add(manager, body="续跑台账的读取时机", minimal="续跑->读取", note_ref="note_restart_resume_gate")
        resident = _add(manager, body="常驻的续跑台账", minimal="常驻->台账", note_ref="note_restart_resume_gate")
        _retire(manager, first, "续跑台账写入")
        _retire(manager, second, "续跑台账读取")
        _pass_every_row_by_once(manager)

        assert "续跑台账由停机流程写入。" in manager.load_note("note_restart_resume_gate")

        for memory_id in (first, second):
            assert int(_row(manager, memory_id)["passed_count"]) == 0
            assert str(_row(manager, memory_id)["last_touched_at"] or "").strip()
        assert int(_row(manager, resident)["passed_count"]) == 1
        assert str(_row(manager, resident)["last_touched_at"] or "") == ""
    finally:
        manager.close()


def test_a_failed_note_read_warms_nothing(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="续跑台账的写入时机", minimal="续跑->台账", note_ref="note_missing")
        _retire(manager, memory_id, "续跑台账写入")
        _pass_every_row_by_once(manager)

        try:
            manager.load_note("note_missing")
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("a missing note must not read as a usage signal")

        assert int(_row(manager, memory_id)["passed_count"]) == 1
        assert str(_row(manager, memory_id)["last_touched_at"] or "") == ""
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
        assert payload["retired_total"] == 1
        assert payload["searched"]["retired_memories"] == 1
    finally:
        manager.close()
