from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import pytest


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _markdown_memory():
    return importlib.import_module("g3ku.agent.markdown_memory")


def _cfg(*, trigger: int = 16000, target: int = 13000, document_max: int = 20000):
    schema = importlib.import_module("g3ku.config.schema")
    cfg = schema.MemoryToolsConfig()
    cfg.document.compress_trigger_chars = trigger
    cfg.document.compress_target_chars = target
    cfg.document.document_max_chars = document_max
    return cfg


def _manager(tmp_path: Path, **cfg_kwargs):
    return _module().MemoryManager(tmp_path, _cfg(**cfg_kwargs))


def _add(
    manager,
    *,
    body: str,
    minimal: str,
    source: str = "self",
    from_user: bool = False,
    note_ref: str = "",
    now_iso: str = "2026-04-25T00:00:00+08:00",
) -> str:
    row = manager._memory_repo.create_memory(
        memory_body=body,
        minimal_memory=minimal,
        source=source,
        from_user=from_user,
        now_iso=now_iso,
        note_ref=note_ref,
    )
    return str(row["memory_id"])


def _batch(memory_ids):
    return SimpleNamespace(items=[SimpleNamespace(consolidation_memory_ids=list(memory_ids))])


def _session(manager, memory_ids):
    module = _module()
    return module._ConsolidationToolSession(
        notes_dir=manager.notes_dir,
        offered_ids={str(item) for item in memory_ids},
    )


def _validated(module, retirements):
    return module._MemoryValidatedWrite(
        document_text="",
        note_writes={},
        note_refs_written=[],
        memory_chars_after=0,
        document_preview="",
        is_consolidation=True,
        retirements=list(retirements),
    )


def test_retiring_writes_the_columns_and_never_deletes_the_row(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    markdown_memory = _markdown_memory()
    try:
        memory_id = _add(manager, body="反代端口改成 8799 之后要重启 nginx", minimal="反代->端口")

        manager._commit_validated_write(
            _validated(module, [{"memory_id": memory_id, "keyword": "反代端口"}])
        )

        rows = {row["memory_id"]: row for row in manager._memory_repo.list_memories()}
        assert memory_id in rows, "retiring must not delete the row"
        assert rows[memory_id]["consolidated_into"] == module._MemorySqliteRepository.RETIRED_MARKER
        assert rows[memory_id]["memory_body"] == "反代端口改成 8799 之后要重启 nginx"
        assert rows[memory_id]["retrieval_keyword"] == "反代端口"
        assert rows[memory_id]["retired_at"]

        document = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
        entries_text, block_text = markdown_memory.split_consolidation_block(document)
        assert "反代端口改成" not in entries_text
        assert block_text.startswith(markdown_memory.CONSOLIDATION_HEADING)
        assert "反代端口" in block_text
        # 归并区只给关键词：既不给 note 名，也不给句柄，模型没有去读整份归并笔记的抓手。
        assert "note:" not in block_text
    finally:
        manager.close()


def test_the_keyword_list_renders_one_line_per_retired_row_oldest_first(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    markdown_memory = _markdown_memory()
    try:
        older = _add(manager, body="旧的一条", minimal="旧的")
        newer = _add(manager, body="新的一条", minimal="新的")
        without_keyword = _add(manager, body="没有关键词的一条", minimal="没有关键词")

        manager._memory_repo.retire_memories(
            [older], retired_at="2026-04-25T00:00:00+08:00", keywords={older: "旧关键词"}
        )
        manager._memory_repo.retire_memories(
            [newer], retired_at="2026-05-01T00:00:00+08:00", keywords={newer: "新关键词"}
        )
        manager._memory_repo.retire_memories(
            [without_keyword], retired_at="2026-05-02T00:00:00+08:00", keywords={}
        )
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-05-01T00:00:01+08:00")

        _entries_text, block_text = markdown_memory.split_consolidation_block(manager.snapshot_text())
        lines = [line for line in block_text.splitlines() if line.startswith("- ")]
        assert len(lines) == 2, lines
        assert "旧关键词" in lines[0] and "新关键词" in lines[1], "oldest retirement renders first"
        assert "没有关键词" not in block_text
    finally:
        manager.close()


def test_the_block_is_absent_until_a_retired_row_has_a_keyword(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    markdown_memory = _markdown_memory()
    try:
        _add(manager, body="普通一条记忆", minimal="普通->一条")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:02+08:00")
        assert markdown_memory.CONSOLIDATION_HEADING not in manager.snapshot_text()

        retired = _add(manager, body="退场的一条", minimal="退场")
        manager._memory_repo.retire_memories([retired], retired_at="", keywords={})
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:03+08:00")
        assert markdown_memory.CONSOLIDATION_HEADING not in manager.snapshot_text()
    finally:
        manager.close()


def test_the_keyword_list_is_capped_at_whole_lines_and_drops_the_oldest() -> None:
    markdown_memory = _markdown_memory()
    rows = [(f"2604{index:02d}", "词" * 400) for index in range(1, 81)]
    block = markdown_memory.render_consolidation_block(rows)
    lines = [line for line in block.splitlines() if line.startswith("- ")]
    assert lines
    assert all(line.endswith("词" * 400) for line in lines), "a line must never be cut in half"
    assert "260401" not in block, "the oldest retirement drops out first"
    assert "260480" in block
    assert len("\n".join(lines)) <= markdown_memory.CONSOLIDATION_KEYWORD_LIST_MAX_CHARS


def test_the_keyword_block_stays_out_of_both_counting_judgements(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    markdown_memory = _markdown_memory()
    try:
        _add(manager, body="常驻一条", minimal="常驻->一条")
        retired = _add(manager, body="退场一条", minimal="退场->一条")
        manager._memory_repo.retire_memories(
            [retired],
            retired_at="2026-04-25T00:00:00+08:00",
            keywords={retired: "退场关键词"},
        )
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:01+08:00")

        document = manager.snapshot_text()
        entries_text, block_text = markdown_memory.split_consolidation_block(document)
        assert block_text
        assert "退场关键词" not in entries_text
        # The block is permanent bytes no batch can retire away, so it must not price the
        # trigger line, and the document validator must not read it as memory entries.
        assert manager._resident_memory_chars() < len(document)
        manager._validate_memory_document_text(document)
    finally:
        manager.close()


def test_the_payload_prints_the_memory_id_the_agent_answers_with(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="要退场的一条", minimal="要退场")
        manager._memory_repo.mark_compressed(memory_id)
        payload, picked = manager._build_consolidation_payload(trigger=16000, target=1)
        assert picked == [memory_id]
        assert f"[memory_id={memory_id}]" in payload
        assert "现有分类 note" not in payload
    finally:
        manager.close()


def test_staging_refuses_ids_outside_the_offer_and_repeated_ids(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        offered = _add(manager, body="交来的一条", minimal="交来")
        session = _session(manager, [offered])

        outside = session.apply_batch(retirements=[{"memory_id": "not-offered", "keyword": "关键词"}])
        assert outside["ok"] is False
        assert "retirements[0].memory_id" in outside["errors"]

        twice = session.apply_batch(
            retirements=[
                {"memory_id": offered, "keyword": "关键词"},
                {"memory_id": offered, "keyword": "另一个"},
            ]
        )
        assert twice["ok"] is False
        assert "retirements[1].memory_id" in twice["errors"]
    finally:
        manager.close()


def test_staging_refuses_a_keyword_that_is_not_a_word(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        offered = _add(manager, body="交来的一条", minimal="交来")
        session = _session(manager, [offered])

        empty = session.apply_batch(retirements=[{"memory_id": offered, "keyword": "  "}])
        assert empty["ok"] is False and "retirements[0].keyword" in empty["errors"]

        too_short = session.apply_batch(retirements=[{"memory_id": offered, "keyword": "配"}])
        assert too_short["ok"] is False and "retirements[0].keyword" in too_short["errors"]

        too_long = session.apply_batch(retirements=[{"memory_id": offered, "keyword": "词" * 25}])
        assert too_long["ok"] is False and "retirements[0].keyword" in too_long["errors"]

        unknown_field = session.apply_batch(
            retirements=[{"memory_id": offered, "keyword": "关键词", "note_ref": "note_x"}]
        )
        assert unknown_field["ok"] is False and "retirements[0]" in unknown_field["errors"]
    finally:
        manager.close()


def test_staging_needs_retirements_or_a_reason_and_never_both(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        offered = _add(manager, body="交来的一条", minimal="交来")
        session = _session(manager, [offered])

        nothing = session.apply_batch()
        assert nothing["ok"] is False and "batch" in nothing["errors"]

        both = session.apply_batch(
            retirements=[{"memory_id": offered, "keyword": "关键词"}],
            no_consolidation_reason="这批都不该退场",
        )
        assert both["ok"] is False and "no_consolidation_reason" in both["errors"]

        reason_only = session.apply_batch(no_consolidation_reason="这批都不该退场")
        assert reason_only["ok"] is True
    finally:
        manager.close()


def test_the_builder_refuses_a_row_that_is_already_retired(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="已经退场的一条", minimal="已经退场")
        manager._memory_repo.retire_memories(
            [memory_id], retired_at="2026-04-25T00:00:00+08:00", keywords={memory_id: "旧词"}
        )
        session = _session(manager, [memory_id])
        session.apply_batch(retirements=[{"memory_id": memory_id, "keyword": "新词"}])

        with pytest.raises(module._MemoryAgentValidationError, match="already retired"):
            manager._build_consolidation_write_from_apply_batch(
                batch=_batch([memory_id]), session=session
            )
    finally:
        manager.close()


def test_a_keyword_covering_too_many_retired_rows_refuses_the_whole_batch(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        ids = [_add(manager, body=f"第 {index} 条", minimal=f"第{index}条") for index in range(6)]
        session = _session(manager, ids)
        session.apply_batch(retirements=[{"memory_id": item, "keyword": "同一个词"} for item in ids])

        with pytest.raises(module._MemoryAgentValidationError, match="would cover 6 retired memories"):
            manager._build_consolidation_write_from_apply_batch(batch=_batch(ids), session=session)
    finally:
        manager.close()


def test_a_keyword_may_be_shared_up_to_the_coverage_cap(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        ids = [_add(manager, body=f"第 {index} 条", minimal=f"第{index}条") for index in range(5)]
        session = _session(manager, ids)
        session.apply_batch(retirements=[{"memory_id": item, "keyword": "同一个词"} for item in ids])

        validated = manager._build_consolidation_write_from_apply_batch(
            batch=_batch(ids), session=session
        )
        assert [item["keyword"] for item in validated.retirements] == ["同一个词"] * 5
    finally:
        manager.close()


def test_a_consolidation_commit_records_no_revision(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        retired = _add(manager, body="要退场的规则", minimal="要退场")
        _add(manager, body="保留的规则", minimal="保留", now_iso="2026-04-25T00:00:01+08:00")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:02+08:00")

        manager._commit_validated_write(
            _validated(module, [{"memory_id": retired, "keyword": "退场关键词"}])
        )

        assert manager.latest_memory_revision() == 0, "a retirement must not reach the session"
        assert manager.memory_notice_delta(since_rev=0)["text"] == ""
    finally:
        manager.close()


def test_the_consolidation_tool_schema_exposes_memory_id_and_keyword(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        tools = {tool.name: tool for tool in manager._consolidation_agent_tools(_session(manager, []))}
        apply_tool = tools["memory_consolidation_apply"]
        schema = apply_tool.parameters
        properties = schema.get("properties") or {}
        assert "note_writes" not in properties
        item_ref = (((properties.get("retirements") or {}).get("anyOf") or [{}])[0].get("items") or {}).get(
            "$ref", ""
        )
        assert item_ref == "#/$defs/_ConsolidationRetirement"
        definition = (schema.get("$defs") or {}).get(item_ref.rsplit("/", 1)[-1]) or {}
        assert set(definition.get("properties") or {}) == {"memory_id", "keyword"}
        assert set(definition.get("required") or {}) == {"memory_id", "keyword"}
    finally:
        manager.close()


def test_both_prompt_carriers_state_the_keyword_contract(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        system_prompt = manager._consolidation_agent_system_prompt()
        assert "关键词" in system_prompt
        assert "memory_search" in system_prompt

        user_prompt = manager._consolidation_agent_user_prompt(
            batch=SimpleNamespace(items=[]), snapshot_text="", repair_reason=""
        )
        assert "memory_id" in user_prompt and "keyword" in user_prompt
        assert "note_writes" not in user_prompt
    finally:
        manager.close()


def test_doctor_and_reconcile_no_longer_carry_a_category_axis(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        report = manager.doctor_report()
        assert "broken_category_links" not in report
        assert "consolidated_categories" not in report
        result = manager.reconcile_notes()
        assert "broken_category_links" not in result
    finally:
        manager.close()
