from __future__ import annotations

import asyncio
import importlib
from pathlib import Path


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _manager(tmp_path: Path):
    schema = importlib.import_module("g3ku.config.schema")
    return _module().MemoryManager(tmp_path, schema.MemoryToolsConfig())


def _add(manager, *, body: str, minimal: str, note_ref: str = "", now_iso: str = "2026-04-25T00:00:00+08:00") -> str:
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


def _set_row(manager, memory_id: str, *, passed: int | None = None, refresh: int | None = None) -> None:
    conn = manager._memory_repo._connect()
    try:
        with conn:
            if passed is not None:
                conn.execute("UPDATE memories SET passed_count = ? WHERE memory_id = ?", (passed, memory_id))
            if refresh is not None:
                conn.execute("UPDATE memories SET refresh_count = ? WHERE memory_id = ?", (refresh, memory_id))
    finally:
        conn.close()


def _write_note(manager, ref: str, body: str) -> None:
    path = manager.notes_dir / f"{ref}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _row(manager, memory_id: str) -> dict | None:
    return manager._memory_repo.row_by_id(memory_id)


def _batch(manager, memory_ids: list[str], payload: str = "按要求改掉这条记忆"):
    module = _module()
    item = module.MemoryQueueRequest(
        op="retired_edit",
        decision_source="user",
        payload_text=payload,
        created_at=manager._now_iso(),
        request_id="retired_edit_test",
        trigger_source="memory_update_tool",
        retired_memory_ids=list(memory_ids),
    )
    return module.MemoryBatch(op="retired_edit", items=[item])


def _session(manager, memory_ids: list[str]):
    rows = {memory_id: _row(manager, memory_id) for memory_id in memory_ids}
    return _module()._RetiredEditToolSession(
        notes_dir=manager.notes_dir,
        offered_ids=set(memory_ids),
        owned_note_refs={
            str((rows[memory_id] or {}).get("note_ref") or "").strip()
            for memory_id in memory_ids
            if str((rows[memory_id] or {}).get("note_ref") or "").strip()
        },
    )


def _land(manager, batch, session, *, now_iso: str = "2026-04-25T02:00:00+08:00"):
    validated = manager._build_retired_edit_from_apply_batch(batch=batch, session=session)
    manager._commit_retired_edit_locked(validated, now_iso=now_iso)
    return validated


def test_an_edit_zeroes_both_counters_and_moves_the_date_only_with_the_body(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")
        _set_row(manager, memory_id, passed=1200, refresh=7)
        updated_before = str(_row(manager, memory_id)["updated_at"])

        session = _session(manager, [memory_id])
        staged = session.apply_batch(
            edits=[{"memory_id": memory_id, "content": "反代端口改成 8799", "minimal_memory": "反代->8799"}]
        )
        assert staged["ok"] is True and staged["needs_confirm"] is False
        _land(manager, _batch(manager, [memory_id]), session)

        row = _row(manager, memory_id)
        assert str(row["memory_body"]) == "反代端口改成 8799"
        assert str(row["minimal_memory"]) == "反代->8799"
        assert int(row["refresh_count"]) == 0 and int(row["passed_count"]) == 0
        assert str(row["last_touched_at"] or "").strip()
        assert str(row["updated_at"]) != updated_before
        assert str(row["consolidated_into"]) != "", "an edit never brings the row back by itself"
    finally:
        manager.close()


def test_a_keyword_only_edit_keeps_the_date(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")
        _set_row(manager, memory_id, passed=1200, refresh=7)
        updated_before = str(_row(manager, memory_id)["updated_at"])

        session = _session(manager, [memory_id])
        assert session.apply_batch(edits=[{"memory_id": memory_id, "keyword": "反代端口8790"}])["ok"] is True
        _land(manager, _batch(manager, [memory_id]), session)

        row = _row(manager, memory_id)
        assert str(row["retrieval_keyword"]) == "反代端口8790"
        assert str(row["memory_body"]) == "反代端口是 8790"
        assert str(row["updated_at"]) == updated_before
        assert int(row["passed_count"]) == 0
    finally:
        manager.close()


def test_only_the_offered_rows_can_be_edited(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        offered = _add(manager, body="被点名的一条", minimal="点名->一条")
        other = _add(manager, body="没被点名的一条", minimal="别的->一条")
        _retire(manager, offered, "点名关键词")
        _retire(manager, other, "别的关键词")

        session = _session(manager, [offered])
        staged = session.apply_batch(edits=[{"memory_id": other, "content": "偷改这一条"}])

        assert staged["ok"] is False
        assert "not one of the memories offered" in staged["errors"]["edits[0].memory_id"]
        assert str(_row(manager, other)["memory_body"]) == "没被点名的一条"
    finally:
        manager.close()


def test_a_delete_needs_the_confirm_gate_and_reaps_the_note_it_owned(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _write_note(manager, "note_reverse_proxy", "反代端口的完整说明。\n")
        memory_id = _add(manager, body="反代端口是 8790", minimal="反代->端口", note_ref="note_reverse_proxy")
        _retire(manager, memory_id, "反代端口")

        session = _session(manager, [memory_id])
        staged = session.apply_batch(deletes=[{"memory_id": memory_id, "reason": "这条口径已经作废"}])
        assert staged["ok"] is True and staged["needs_confirm"] is True

        try:
            manager._build_retired_edit_from_apply_batch(batch=_batch(manager, [memory_id]), session=session)
        except Exception as exc:
            assert "memory_retired_confirm is required" in str(exc)
        else:
            raise AssertionError("a delete must not land without the confirm gate")

        assert session.confirm()["status"] == "batch_confirmed"
        validated = _land(manager, _batch(manager, [memory_id]), session)

        assert _row(manager, memory_id) is None
        assert not (manager.notes_dir / "note_reverse_proxy.md").exists()
        assert validated.reaped_notes == [{"note_ref": "note_reverse_proxy", "reason": "memory_deleted"}]
    finally:
        manager.close()


def test_a_note_another_row_still_owns_survives_a_delete(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _write_note(manager, "note_shared", "两条记忆共用的说明。\n")
        first = _add(manager, body="第一条共用记忆", minimal="共用->一", note_ref="note_shared")
        second = _add(manager, body="第二条共用记忆", minimal="共用->二", note_ref="note_shared")
        _retire(manager, first, "共用关键词一")
        _retire(manager, second, "共用关键词二")

        session = _session(manager, [first])
        assert session.apply_batch(deletes=[{"memory_id": first, "reason": "只删这一条"}])["ok"] is True
        assert session.confirm()["status"] == "batch_confirmed"
        validated = _land(manager, _batch(manager, [first]), session)

        assert _row(manager, first) is None
        assert _row(manager, second) is not None
        assert (manager.notes_dir / "note_shared.md").exists()
        assert validated.reaped_notes == []
    finally:
        manager.close()


def test_a_no_change_reason_lands_as_a_noop(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")

        session = _session(manager, [memory_id])
        assert session.apply_batch(no_change_reason="这条记忆现在就是对的")["ok"] is True
        validated = _land(manager, _batch(manager, [memory_id]), session)

        assert validated.noop_reason == "这条记忆现在就是对的"
        assert int(_row(manager, memory_id)["passed_count"]) == 0
    finally:
        manager.close()


def test_a_note_write_reaches_only_a_note_the_offered_row_owns(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _write_note(manager, "note_owned", "原来的一份说明。\n")
        _write_note(manager, "note_foreign", "别人的说明。\n")
        memory_id = _add(manager, body="拥有 note 的一条", minimal="拥有->note", note_ref="note_owned")
        _retire(manager, memory_id, "拥有关键词")

        session = _session(manager, [memory_id])
        refused = session.apply_batch(note_upserts={"note_foreign": "越权改写"})
        assert refused["ok"] is False
        assert "note_upserts[note_foreign]" in refused["errors"]

        assert session.apply_batch(note_upserts={"note_owned": "改写后的说明。\n"})["ok"] is True
        assert session.confirm()["status"] == "batch_confirmed"
        _land(manager, _batch(manager, [memory_id]), session)

        assert (manager.notes_dir / "note_owned.md").read_text(encoding="utf-8") == "改写后的说明。\n"
        assert (manager.notes_dir / "note_foreign.md").read_text(encoding="utf-8") == "别人的说明。\n"
    finally:
        manager.close()


def test_the_lane_takes_one_row_at_a_time(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        first = _add(manager, body="第一条退场记忆", minimal="退场->一")
        second = _add(manager, body="第二条退场记忆", minimal="退场->二")
        _retire(manager, first, "关键词一")
        _retire(manager, second, "关键词二")

        asyncio.run(
            manager.enqueue_retired_edit_request(
                session_key="cli:demo",
                decision_source="user",
                payload_text="改第一条",
                trigger_source="memory_update_tool",
                retired_memory_ids=[first],
            )
        )
        asyncio.run(
            manager.enqueue_retired_edit_request(
                session_key="cli:demo",
                decision_source="user",
                payload_text="改第二条",
                trigger_source="memory_update_tool",
                retired_memory_ids=[second],
            )
        )

        batch = asyncio.run(manager.collect_due_batch(now_iso=manager._now_iso()))
        assert batch is not None
        assert batch.op == "retired_edit"
        assert len(batch.items) == 1
        assert batch.items[0].retired_memory_ids == [first]
    finally:
        manager.close()


def test_a_row_that_came_back_is_re_routed_to_the_resident_lane(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")
        asyncio.run(
            manager.enqueue_retired_edit_request(
                session_key="cli:demo",
                decision_source="user",
                payload_text="把端口改成 8799",
                trigger_source="memory_update_tool",
                retired_memory_ids=[memory_id],
            )
        )
        conn = manager._memory_repo._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE memories SET consolidated_into = '', retired_at = '' WHERE memory_id = ?",
                    (memory_id,),
                )
        finally:
            conn.close()

        manager._reroute_retired_edit_rows(manager._now_iso())

        rows = manager._read_queue_requests()
        assert [row.op for row in rows] == ["write"]
        assert memory_id in str(rows[0].payload_text)
        assert "把端口改成 8799" in str(rows[0].payload_text)
    finally:
        manager.close()


def test_a_row_that_is_gone_is_dropped_with_a_ledger_line(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")
        asyncio.run(
            manager.enqueue_retired_edit_request(
                session_key="cli:demo",
                decision_source="user",
                payload_text="把端口改成 8799",
                trigger_source="memory_update_tool",
                retired_memory_ids=[memory_id],
            )
        )
        conn = manager._memory_repo._connect()
        try:
            with conn:
                conn.execute("DELETE FROM memories WHERE memory_id = ?", (memory_id,))
        finally:
            conn.close()

        manager._reroute_retired_edit_rows(manager._now_iso())

        assert manager._read_queue_requests() == []
        discarded = [
            row
            for row in manager._read_processed_batches()
            if str(row.get("discard_reason") or "") == "retired_memory_gone"
        ]
        assert len(discarded) == 1
    finally:
        manager.close()


def test_an_edit_asks_for_one_reflux_settlement(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="反代端口是 8790", minimal="反代->端口")
        _retire(manager, memory_id, "反代端口")

        session = _session(manager, [memory_id])
        assert session.apply_batch(edits=[{"memory_id": memory_id, "keyword": "反代端口8790"}])["ok"] is True
        _land(manager, _batch(manager, [memory_id]), session)

        assert [row.op for row in manager._read_queue_requests()] == ["reflux"]
    finally:
        manager.close()
