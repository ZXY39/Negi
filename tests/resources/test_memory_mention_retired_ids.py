from __future__ import annotations

import importlib
from pathlib import Path

import pytest


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _manager(tmp_path: Path):
    schema = importlib.import_module("g3ku.config.schema")
    return _module().MemoryManager(tmp_path, schema.MemoryToolsConfig())


def _add(manager, *, body: str, minimal: str, now_iso: str = "2026-04-25T00:00:00+08:00") -> str:
    row = manager._memory_repo.create_memory(
        memory_body=body,
        minimal_memory=minimal,
        source="self",
        from_user=False,
        now_iso=now_iso,
    )
    return str(row["memory_id"])


def _retire(manager, memory_id: str, keyword: str) -> None:
    manager._memory_repo.retire_memories(
        [memory_id], retired_at="2026-04-25T00:00:00+08:00", keywords={memory_id: keyword}
    )


def _set_row(manager, memory_id: str, *, passed: int, refresh: int) -> None:
    conn = manager._memory_repo._connect()
    try:
        with conn:
            conn.execute(
                "UPDATE memories SET passed_count = ?, refresh_count = ? WHERE memory_id = ?",
                (passed, refresh, memory_id),
            )
    finally:
        conn.close()


def _row(manager, memory_id: str) -> dict:
    return manager._memory_repo.row_by_id(memory_id)


def _batch(manager, *, payload_text: str, trigger_source: str = "review_window"):
    module = _module()
    item = module.MemoryQueueRequest(
        op="write",
        decision_source="user",
        payload_text=payload_text,
        created_at=manager._now_iso(),
        request_id="review_test",
        trigger_source=trigger_source,
    )
    return module.MemoryBatch(op="write", items=[item])


def _session(manager):
    return _module()._MemoryToolSession(
        snapshot_text=manager.snapshot_text(),
        notes_dir=manager.notes_dir,
        index_dir=manager.index_dir,
        batch_op="write",
        summary_max_chars=300,
        owned_note_refs_fn=lambda: set(),
    )


def _validated(manager, session, batch):
    return manager._build_validated_write_from_apply_batch(
        before_text=manager.snapshot_text(), session=session, batch=batch
    )


def test_a_review_batch_warms_the_retired_rows_it_named(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        retired = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, retired, "反代端口")
        _set_row(manager, retired, passed=1200, refresh=7)
        payload = (
            "[turn_id] t1\n"
            "tool_records:\n"
            "--- tool record ---\n"
            "tool_name: memory_search\n"
            f"output_text: {{\"retired_memories\": [{{\"retired_memory_id\": \"{retired}\"}}]}}\n"
        )

        session = _session(manager)
        staged = session.apply_batch(noop_reason="本轮无需变更", inspired_memory_ids=[retired])
        assert staged["ok"] is True

        validated = _validated(manager, session, _batch(manager, payload_text=payload))
        assert validated.mention_retired_ids == [retired]
        manager._commit_validated_write(validated)

        row = _row(manager, retired)
        assert int(row["passed_count"]) == 0
        assert int(row["refresh_count"]) == 7, "a mention warms a retired row; it never refreshes it"
        assert str(row["last_touched_at"] or "").strip()
        assert str(row["consolidated_into"]) != "", "a mention does not bring the row back by itself"
    finally:
        manager.close()


def test_an_id_the_batch_never_showed_is_refused(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        retired = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, retired, "反代端口")

        session = _session(manager)
        assert session.apply_batch(noop_reason="本轮无需变更", inspired_memory_ids=[retired])["ok"] is True

        with pytest.raises(Exception) as excinfo:
            _validated(manager, session, _batch(manager, payload_text="[turn_id] t1\nuser_messages: 甲\n"))
        assert "was not shown in this batch's tool records" in str(excinfo.value)
        assert int(_row(manager, retired)["passed_count"]) == 0
    finally:
        manager.close()


def test_a_resident_row_cannot_be_named(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        resident = _add(manager, body="常驻的一条", minimal="常驻->一条")

        session = _session(manager)
        assert session.apply_batch(noop_reason="本轮无需变更", inspired_memory_ids=[resident])["ok"] is True

        with pytest.raises(Exception) as excinfo:
            _validated(
                manager,
                session,
                _batch(manager, payload_text=f"tool_records: {resident}\n"),
            )
        assert "is not retired" in str(excinfo.value)
    finally:
        manager.close()


def test_only_a_review_batch_accepts_the_mention(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        retired = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, retired, "反代端口")

        session = _session(manager)
        assert session.apply_batch(noop_reason="本轮无需变更", inspired_memory_ids=[retired])["ok"] is True

        with pytest.raises(Exception) as excinfo:
            _validated(
                manager,
                session,
                _batch(
                    manager,
                    payload_text=f"tool_records: {retired}\n",
                    trigger_source="memory_update_tool",
                ),
            )
        assert "only accepted by a review batch" in str(excinfo.value)
    finally:
        manager.close()


def test_the_prompt_carries_the_mention_rule() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "main" / "prompts" / "memory_agent.md").read_text(encoding="utf-8")
    assert "inspired_memory_ids?: string[]" in text
    assert "retired_memory_id" in text
