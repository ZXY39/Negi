from __future__ import annotations

import asyncio
import importlib
from pathlib import Path


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _manager(tmp_path: Path, *, trigger: int = 50000, target: int = 30000, document_max: int = 90000):
    schema = importlib.import_module("g3ku.config.schema")
    config = schema.MemoryToolsConfig(
        document=schema.MemoryDocumentConfig(
            compress_trigger_chars=trigger,
            compress_target_chars=target,
            document_max_chars=document_max,
        )
    )
    return _module().MemoryManager(tmp_path, config)


def _add(manager, *, body: str, minimal: str, now_iso: str = "2026-04-25T00:00:00+08:00") -> str:
    row = manager._memory_repo.create_memory(
        memory_body=body,
        minimal_memory=minimal,
        source="self",
        from_user=False,
        now_iso=now_iso,
    )
    return str(row["memory_id"])


def _retire(manager, memory_id: str, keyword: str, *, now_iso: str = "2026-04-25T00:00:00+08:00") -> None:
    manager._memory_repo.retire_memories([memory_id], retired_at=now_iso, keywords={memory_id: keyword})


def _set_row(
    manager,
    memory_id: str,
    *,
    passed: int | None = None,
    refresh: int | None = None,
    touched: str | None = None,
    compressed: int | None = None,
) -> None:
    conn = manager._memory_repo._connect()
    try:
        with conn:
            if passed is not None:
                conn.execute(
                    "UPDATE memories SET passed_count = ? WHERE memory_id = ?", (passed, memory_id)
                )
            if refresh is not None:
                conn.execute(
                    "UPDATE memories SET refresh_count = ? WHERE memory_id = ?", (refresh, memory_id)
                )
            if touched is not None:
                conn.execute(
                    "UPDATE memories SET last_touched_at = ? WHERE memory_id = ?", (touched, memory_id)
                )
            if compressed is not None:
                conn.execute(
                    "UPDATE memories SET is_compressed = ? WHERE memory_id = ?", (compressed, memory_id)
                )
    finally:
        conn.close()


def _row(manager, memory_id: str) -> dict:
    for row in manager._memory_repo.list_memories():
        if str(row.get("memory_id") or "") == memory_id:
            return row
    raise AssertionError(f"row {memory_id} is gone")


def _raw_queue(manager) -> list:
    return manager._read_queue_requests()


def _settle(manager, *, now_iso: str = "") -> dict:
    return manager._run_reflux_settlement(
        now_iso=str(now_iso or manager._now_iso()), request_ids=["reflux_test"]
    )


def test_a_used_row_warmer_than_the_coldest_resident_row_comes_back(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        cold_resident = _add(manager, body="在驻最冷的一条", minimal="在驻->冷")
        warm_resident = _add(manager, body="在驻较暖的一条", minimal="在驻->暖")
        used_warm = _add(manager, body="被用过的退场记忆", minimal="退场->暖")
        used_cold = _add(manager, body="被用过但更冷的退场记忆", minimal="退场->冷")
        untouched = _add(manager, body="没人用过的退场记忆", minimal="退场->未触及")

        for memory_id, keyword in (
            (used_warm, "归并关键词甲"),
            (used_cold, "归并关键词乙"),
            (untouched, "归并关键词丙"),
        ):
            _retire(manager, memory_id, keyword)
        _set_row(manager, cold_resident, passed=5)
        _set_row(manager, warm_resident, passed=1)
        _set_row(manager, used_warm, passed=0, touched="2026-04-25T01:00:00+08:00", compressed=1)
        _set_row(manager, used_cold, passed=9, touched="2026-04-25T01:00:00+08:00")
        _set_row(manager, untouched, passed=0)
        updated_before = str(_row(manager, used_warm)["updated_at"])

        report = _settle(manager)

        assert report["refluxed"] == [used_warm]
        row = _row(manager, used_warm)
        assert str(row["consolidated_into"]) == ""
        assert str(row["retired_at"]) == ""
        assert str(row["retrieval_keyword"]) == "归并关键词甲"
        assert int(row["is_compressed"]) == 1
        assert str(row["updated_at"]) == updated_before
        for memory_id in (used_cold, untouched):
            assert str(_row(manager, memory_id)["consolidated_into"]) != ""

        mirror = manager.snapshot_text()
        assert "退场->暖" in mirror
        assert "归并关键词甲" not in mirror, "a row that came back leaves the derived keyword list"
        assert "归并关键词乙" in mirror

        ledger = [row for row in manager._read_processed_batches() if str(row.get("op")) == "reflux"]
        assert len(ledger) == 1
        assert [change["memory_id"] for change in ledger[0]["changes"]] == [used_warm]
        assert ledger[0]["changes"][0]["content"] == "被用过的退场记忆", "the ledger carries what came back"
    finally:
        manager.close()


def test_no_room_means_no_reflux(tmp_path: Path) -> None:
    manager = _manager(tmp_path, trigger=2000)
    try:
        resident = _add(manager, body="在驻的一条", minimal="在驻")
        used = _add(manager, body="被用过的退场记忆", minimal="退场->暖")
        _retire(manager, used, "归并关键词甲")
        _set_row(manager, resident, passed=5)
        _set_row(manager, used, passed=0, touched="2026-04-25T01:00:00+08:00")

        assert manager._reflux_budget_chars() == 0
        report = _settle(manager)

        assert report["refluxed"] == []
        assert str(_row(manager, used)["consolidated_into"]) != ""
        assert not [row for row in manager._read_processed_batches() if str(row.get("op")) == "reflux"]
    finally:
        manager.close()


def test_the_budget_stops_after_the_warmest_row_that_fits(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        resident = _add(manager, body="在驻的一条", minimal="在驻")
        older = _add(manager, body="较早的退场记忆", minimal="退场->旧", now_iso="2026-04-25T00:00:01+08:00")
        newer = _add(manager, body="较新的退场记忆", minimal="退场->新", now_iso="2026-04-25T00:00:02+08:00")
        _set_row(manager, resident, passed=5)
        for memory_id in (older, newer):
            _retire(manager, memory_id, "归并关键词")
            _set_row(manager, memory_id, passed=0, touched="2026-04-25T01:00:00+08:00", compressed=1)

        resident_chars = manager._resident_memory_chars()
        one_row = manager._reflux_row_cost(_row(manager, newer))
        manager.config.document.compress_trigger_chars = resident_chars + 2000 + one_row + 1

        report = _settle(manager)

        assert report["refluxed"] == [newer], "the warmest row spends the room first"
        assert str(_row(manager, older)["consolidated_into"]) != ""
    finally:
        manager.close()


def test_the_reflux_ledger_keeps_the_body_that_came_back(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        resident = _add(manager, body="在驻的一条", minimal="在驻")
        used = _add(manager, body="被用过的退场记忆", minimal="退场->暖")
        _retire(manager, used, "归并关键词甲")
        _set_row(manager, resident, passed=5)
        _set_row(manager, used, passed=0, touched="2026-04-25T01:00:00+08:00")

        report = _settle(manager)

        assert report["refluxed"] == [used]
        ledger = [row for row in manager._read_processed_batches() if str(row.get("op")) == "reflux"]
        assert ledger[0]["changes"][0]["content"] == "被用过的退场记忆"
    finally:
        manager.close()


def test_the_processed_read_backfills_bodies_for_old_reflux_rows(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        resident = _add(manager, body="在驻的一条", minimal="在驻")
        used = _add(manager, body="被用过的退场记忆", minimal="退场->暖")
        _retire(manager, used, "归并关键词甲")
        _set_row(manager, resident, passed=5)
        _set_row(manager, used, passed=0, touched="2026-04-25T01:00:00+08:00")
        _settle(manager)
        rows = manager._read_processed_batches()
        for row in rows:
            if str(row.get("op")) == "reflux":
                for change in row.get("changes") or []:
                    change.pop("content", None)
        manager._write_processed_batches(rows)

        page = asyncio.run(manager.list_processed_page(limit=5))

        reflux = next(item for item in page["items"] if str(item.get("op")) == "reflux")
        assert reflux["changes"][0]["content"] == "被用过的退场记忆"
        stored = [row for row in manager._read_processed_batches() if str(row.get("op")) == "reflux"]
        assert "content" not in (stored[0]["changes"][0] or {}), "read enrichment must not rewrite the ledger"
    finally:
        manager.close()


def test_a_reflux_writes_no_revision_and_no_notice(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        used = _add(manager, body="被用过的退场记忆", minimal="退场->暖")
        _retire(manager, used, "归并关键词甲")
        _set_row(manager, used, passed=0, touched="2026-04-25T01:00:00+08:00")
        revision_before = manager.latest_memory_revision()

        _settle(manager)

        assert manager.latest_memory_revision() == revision_before
        delta = manager.memory_notice_delta(since_rev=revision_before)
        assert str(delta.get("text") or "") == ""
    finally:
        manager.close()


def test_a_reflux_that_would_break_the_document_cap_rolls_back(tmp_path: Path) -> None:
    manager = _manager(tmp_path, trigger=100000, document_max=15)
    try:
        resident = _add(manager, body="在驻的一条", minimal="在驻")
        used = _add(manager, body="被用过的退场记忆", minimal="退场")
        _retire(manager, used, "归并关键词甲")
        _set_row(manager, resident, passed=5)
        _set_row(manager, used, passed=0, touched="2026-04-25T01:00:00+08:00")

        try:
            _settle(manager)
        except Exception:
            pass
        else:
            raise AssertionError("a reflux past the document cap must not land")

        assert str(_row(manager, used)["consolidated_into"]) != ""
        mirror = manager.snapshot_text()
        assert "260425:退场" not in mirror
        assert "归并关键词甲" in mirror
    finally:
        manager.close()


def test_doctor_reports_a_resident_row_that_still_carries_a_retirement_stamp(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="被用过的退场记忆", minimal="退场->暖")
        _retire(manager, memory_id, "归并关键词甲")
        manager._memory_repo.reflux_rows([memory_id])

        assert manager.doctor_report()["resident_retirement_leftovers"] == []

        conn = manager._memory_repo._connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE memories SET retired_at = ? WHERE memory_id = ?",
                    ("2026-04-25T01:00:00+08:00", memory_id),
                )
        finally:
            conn.close()

        report = manager.doctor_report()
        assert report["resident_retirement_leftovers"] == [memory_id]
        check = next(item for item in report["checks"] if item["name"] == "resident_retirement_leftovers")
        assert check["ok"] is False
    finally:
        manager.close()


def test_the_machine_row_is_hidden_from_the_operator_and_dropped_after_settlement(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        assert manager.enqueue_reflux_request() is True
        assert manager.enqueue_reflux_request() is False, "one settlement at a time"

        assert len(_raw_queue(manager)) == 1
        assert asyncio.run(manager.list_queue()) == []
        assert manager.count_queue_requests() == 0
        assert asyncio.run(manager.collect_due_batch(now_iso="2026-04-25T02:00:00+08:00")) is None

        manager._settle_pending_reflux("2026-04-25T02:00:00+08:00")

        assert _raw_queue(manager) == []
    finally:
        manager.close()


def test_a_failed_settlement_drops_the_row_without_parking(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        manager.enqueue_reflux_request()

        def _boom(**_kwargs):
            raise RuntimeError("store is busy")

        manager._run_reflux_settlement = _boom  # type: ignore[method-assign]
        manager._settle_pending_reflux("2026-04-25T02:00:00+08:00")

        assert _raw_queue(manager) == []
        assert not manager.failed_file.exists() or not manager.failed_file.read_text(encoding="utf-8").strip()
    finally:
        manager.close()


def test_a_usage_signal_asks_for_one_settlement(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        used = _add(manager, body="被用过的退场记忆", minimal="退场->暖")
        _retire(manager, used, "归并关键词甲")

        assert manager.touch_retired_rows([used], now_iso="2026-04-25T01:00:00+08:00") == [used]
        assert [row.op for row in _raw_queue(manager)] == ["reflux"]

        manager.touch_retired_rows([used], now_iso="2026-04-25T01:01:00+08:00")
        assert len(_raw_queue(manager)) == 1
    finally:
        manager.close()
