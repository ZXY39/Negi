from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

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


def _retire(manager, memory_id: str, keyword: str = "", *, now_iso: str = "2026-04-25T00:00:00+08:00") -> None:
    manager._memory_repo.retire_memories(
        [memory_id], retired_at=now_iso, keywords={memory_id: keyword} if keyword else {}
    )


def _batch(memory_ids):
    return SimpleNamespace(items=[SimpleNamespace(consolidation_memory_ids=list(memory_ids))])


def _session(manager, memory_ids):
    module = _module()
    return module._ConsolidationToolSession(
        notes_dir=manager.notes_dir,
        offered_ids={str(item) for item in memory_ids},
    )


def test_the_backfill_lane_is_a_single_row_lane() -> None:
    module = _module()
    assert module._memory_request_lane(op="keyword_backfill", trigger_source="") == "runtime"


def test_the_backfill_payload_offers_only_retired_rows_without_a_keyword(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        with_keyword = _add(manager, body="已经有关键词的一条", minimal="已有")
        without_keyword = _add(manager, body="还没有关键词的一条", minimal="未有")
        resident = _add(manager, body="仍在常驻块的一条", minimal="常驻")
        _retire(manager, with_keyword, "已有词")
        _retire(manager, without_keyword)

        payload, picked = manager._build_keyword_backfill_payload()

        assert picked == [without_keyword]
        assert f"[memory_id={without_keyword}]" in payload
        assert with_keyword not in payload and resident not in payload
    finally:
        manager.close()


def test_queueing_a_backfill_slice_refuses_a_second_one(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _retire(manager, _add(manager, body="待补关键词的一条", minimal="待补"))

        first = manager.queue_keyword_backfill(now_iso="2026-04-25T00:00:01+08:00")
        assert first["ok"] is True and first["reason"] == "queued"
        assert len(first["memory_ids"]) == 1

        second = manager.queue_keyword_backfill(now_iso="2026-04-25T00:00:02+08:00")
        assert second["ok"] is False and second["reason"] == "already_queued"
    finally:
        manager.close()


def test_queueing_reports_nothing_to_backfill_on_a_clean_store(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        _add(manager, body="仍在常驻块的一条", minimal="常驻")
        result = manager.queue_keyword_backfill(now_iso="2026-04-25T00:00:01+08:00")
        assert result["ok"] is False and result["reason"] == "nothing_to_backfill"
    finally:
        manager.close()


def test_the_backfill_builder_refuses_rows_it_may_not_touch(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    try:
        resident = _add(manager, body="仍在常驻块的一条", minimal="常驻")
        session = _session(manager, [resident])
        session.apply_batch(retirements=[{"memory_id": resident, "keyword": "关键词"}])
        with pytest.raises(module._MemoryAgentValidationError, match="is not retired"):
            manager._build_keyword_backfill_from_apply_batch(
                batch=_batch([resident]), session=session
            )

        already = _add(manager, body="已经有关键词的一条", minimal="已有")
        _retire(manager, already, "旧词")
        session = _session(manager, [already])
        session.apply_batch(retirements=[{"memory_id": already, "keyword": "新词"}])
        with pytest.raises(module._MemoryAgentValidationError, match="already has a keyword"):
            manager._build_keyword_backfill_from_apply_batch(batch=_batch([already]), session=session)
    finally:
        manager.close()


def test_the_backfill_commit_writes_the_keyword_and_nothing_else(tmp_path: Path) -> None:
    module = _module()
    manager = _manager(tmp_path)
    markdown_memory = importlib.import_module("g3ku.agent.markdown_memory")
    try:
        memory_id = _add(manager, body="退场后要补关键词的一条", minimal="退场")
        _retire(manager, memory_id, now_iso="2026-04-25T00:00:00+08:00")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-25T00:00:01+08:00")
        before = next(
            row for row in manager._memory_repo.list_memories() if row["memory_id"] == memory_id
        )

        session = _session(manager, [memory_id])
        session.apply_batch(retirements=[{"memory_id": memory_id, "keyword": "补上的词"}])
        validated = manager._build_keyword_backfill_from_apply_batch(
            batch=_batch([memory_id]), session=session
        )
        manager._commit_validated_write(validated)

        after = next(
            row for row in manager._memory_repo.list_memories() if row["memory_id"] == memory_id
        )
        assert after["retrieval_keyword"] == "补上的词"
        assert after["updated_at"] == before["updated_at"], "a keyword is not a content change"
        assert after["retired_at"] == before["retired_at"]
        assert after["memory_body"] == before["memory_body"]
        assert manager.latest_memory_revision() == 0, "a backfill must not notify the session"

        _entries_text, block_text = markdown_memory.split_consolidation_block(manager.snapshot_text())
        assert "补上的词" in block_text
    finally:
        manager.close()


def test_list_retired_memories_pages_and_searches(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        ids = []
        for index in range(5):
            memory_id = _add(
                manager,
                body=f"第 {index} 条退场记忆",
                minimal=f"第{index}条",
                now_iso=f"2026-04-25T00:00:0{index}+08:00",
            )
            _retire(manager, memory_id, f"关键词{index}", now_iso=f"2026-04-25T00:01:0{index}+08:00")
            ids.append(memory_id)
        _add(manager, body="仍在常驻块的一条", minimal="常驻")

        first = manager.list_retired_memories(limit=2, offset=0)
        assert first["total"] == 5
        assert len(first["items"]) == 2
        assert first["has_more"] is True
        assert first["items"][0]["retired_at"] > first["items"][1]["retired_at"], "newest first"

        second = manager.list_retired_memories(limit=2, offset=4)
        assert len(second["items"]) == 1
        assert second["has_more"] is False

        by_keyword = manager.list_retired_memories(query="关键词3", limit=10)
        assert by_keyword["total"] == 1
        assert by_keyword["items"][0]["keyword"] == "关键词3"

        by_body = manager.list_retired_memories(query="第 2 条", limit=10)
        assert by_body["total"] == 1
    finally:
        manager.close()
