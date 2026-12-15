"""记忆时间标记这条道：退场不是修改、压缩不是修改；归并载荷只编号、日期由后端盖；常驻块形状不动。"""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _manager(tmp_path: Path):
    schema = importlib.import_module("g3ku.config.schema")
    cfg = schema.MemoryToolsConfig()
    cfg.document.summary_max_chars = 300
    cfg.document.document_max_chars = 20000
    cfg.document.compress_trigger_chars = 16000
    cfg.document.compress_target_chars = 13000
    return _module().MemoryManager(tmp_path, cfg)


def _add(manager, *, body: str, minimal: str, now_iso: str) -> str:
    row = manager._memory_repo.create_memory(
        memory_body=body, minimal_memory=minimal, source="self", from_user=False, now_iso=now_iso
    )
    return str(row["memory_id"])


def _row(manager, memory_id: str) -> dict:
    return {str(r["memory_id"]): r for r in manager._memory_repo.list_memories()}[memory_id]


def _set_times(manager, memory_id: str, *, created_at: str | None = None, updated_at: str | None = None) -> None:
    conn = manager._memory_repo._connect()
    try:
        if created_at is not None:
            conn.execute("UPDATE memories SET created_at = ? WHERE memory_id = ?", (created_at, memory_id))
        if updated_at is not None:
            conn.execute("UPDATE memories SET updated_at = ? WHERE memory_id = ?", (updated_at, memory_id))
        conn.commit()
    finally:
        conn.close()


def test_retiring_a_memory_is_not_a_modification(tmp_path: Path) -> None:
    """退场只写 consolidated_into：改了时间，note 里就没法印出归并前那次真实修改时间。"""
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="回信先给结论再给依据" + "细" * 40, minimal="回信->结论前置",
                         now_iso="2026-04-25T00:00:00+08:00")
        manager._memory_repo.apply_mutation(
            adds=[],
            rewrites=[{"id": memory_id, "content": "回信先给结论，结论不超过两句" + "粗" * 30, "minimal_memory": "回信->结论两句"}],
            deletes=[],
            inspired_memory_ids=[],
            now_iso="2026-04-26T09:00:00+08:00",
        )
        updated = str(_row(manager, memory_id)["updated_at"])
        assert updated.startswith("2026-04-26"), f"夹具要先证 rewrite 确实动了时间，实测 {updated}"

        retired = manager._memory_repo.retire_memories([memory_id], retired_at="2026-04-25T00:00:00+08:00", keywords={})

        assert retired == [memory_id]
        row = _row(manager, memory_id)
        assert str(row["consolidated_into"]) == "retired"
        assert str(row["updated_at"]) == updated, "归并不是修改，updated_at 必须留在归并前那一次"
        assert str(row["created_at"]).startswith("2026-04-25"), "创建时间也不许被动"
    finally:
        manager.close()


def test_compression_alone_leaves_the_modification_time_alone(tmp_path: Path) -> None:
    """回归护栏（在基线上就应成立）：降级只换渲染，不改内容，也就不是修改。"""
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="引用数字要带来源与统计口径" + "实" * 40, minimal="数字->带口径",
                         now_iso="2026-04-25T00:00:00+08:00")
        before = str(_row(manager, memory_id)["updated_at"])

        assert manager._memory_repo.mark_compressed(memory_id) is True
        assert str(_row(manager, memory_id)["updated_at"]) == before

        assert manager._memory_repo.mark_uncompressed(memory_id) is True
        assert str(_row(manager, memory_id)["updated_at"]) == before, "回暖同样不是内容修改"
    finally:
        manager.close()


def test_same_body_rewrite_keeps_the_content_timestamp(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        memory_id = _add(manager, body="同正文只换 note 或摘要", minimal="同正文->换关系",
                         now_iso="2026-04-25T00:00:00+08:00")
        before = str(_row(manager, memory_id)["updated_at"])
        manager._memory_repo.apply_mutation(
            adds=[],
            rewrites=[{"id": memory_id, "content": "同正文只换 note 或摘要", "minimal_memory": "同正文->新摘要", "note_ref": "note_new"}],
            deletes=[],
            inspired_memory_ids=[],
            now_iso="2026-04-26T09:00:00+08:00",
        )
        assert str(_row(manager, memory_id)["updated_at"]) == before
    finally:
        manager.close()


def test_the_resident_block_shape_does_not_change(tmp_path: Path) -> None:
    """常驻块是 prompt cache 载体：时间标记只进归并载荷与 note，一个都不进常驻块。"""
    manager = _manager(tmp_path)
    try:
        _add(manager, body="交付前自己按验收方的读法读一遍" + "读" * 60, minimal="交付前->读者读法",
             now_iso="2026-04-25T00:00:00+08:00")
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-04-28T00:00:00+08:00")

        snapshot = manager.snapshot_text()

        assert "创建" not in snapshot, "常驻块不加创建时间"
        assert "｜修改" not in snapshot
    finally:
        manager.close()
