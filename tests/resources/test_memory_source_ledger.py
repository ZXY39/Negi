from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from g3ku.agent import memory_agent_runtime as module
from g3ku.config import schema


def _recent_iso(minutes_ago: int = 0) -> str:
    """A timestamp inside the ledger's rolling retention window, so the fixture never rots."""

    return (datetime.now().astimezone() - timedelta(minutes=minutes_ago)).isoformat()


def _manager(tmp_path):
    cfg = schema.MemoryToolsConfig()
    cfg.document.compress_trigger_chars = 1_000_000
    cfg.document.compress_target_chars = 900_000
    return module.MemoryManager(tmp_path, cfg)


def test_queue_rows_carry_the_node_lane_origin(tmp_path) -> None:
    manager = _manager(tmp_path)
    try:
        queued = asyncio.run(
            manager.enqueue_operator_request(
                op="write",
                decision_source="user",
                payload_text="记住甲",
                trigger_source="memory_update_tool",
                session_key="web:s1",
                node_id="node123",
                task_id="task9",
            )
        )
        page = asyncio.run(manager.list_queue_page(limit=20, offset=0))
        row = next(item for item in page["items"] if item["request_id"] == queued["request_id"])
        assert row["session_key"] == "web:s1"
        assert row["node_id"] == "node123"
        assert row["task_id"] == "task9"
    finally:
        manager.close()


def test_terminal_rows_carry_source_arrays_aligned_with_request_ids(tmp_path) -> None:
    manager = _manager(tmp_path)
    try:
        batch = module.MemoryBatch(
            op="write",
            items=[
                module.MemoryQueueRequest(
                    op="write",
                    decision_source="user",
                    payload_text="甲",
                    created_at=_recent_iso(5),
                    request_id="r1",
                    session_key="web:s1",
                ),
                module.MemoryQueueRequest(
                    op="write",
                    decision_source="user",
                    payload_text="乙",
                    created_at=_recent_iso(4),
                    request_id="r2",
                    session_key="web:s2",
                    node_id="node123",
                    task_id="task9",
                ),
            ],
        )
        payload = manager._append_terminal_history(
            batch=batch,
            status="discarded",
            op="write",
            processed_at=_recent_iso(0),
            discard_reason="operator_discarded",
        )
        # 三个数组与 request_ids 同下标对齐：管理页「来源」逐条取值。
        assert payload["request_ids"] == ["r1", "r2"]
        assert payload["session_keys"] == ["web:s1", "web:s2"]
        assert payload["node_ids"] == ["", "node123"]
        assert payload["task_ids"] == ["", "task9"]

        page = asyncio.run(manager.list_processed_page(limit=5, offset=0))
        row = next(item for item in page["items"] if item["batch_id"] == payload["batch_id"])
        assert row["session_keys"] == ["web:s1", "web:s2"]
        assert row["node_ids"] == ["", "node123"]
        assert row["task_ids"] == ["", "task9"]
    finally:
        manager.close()


def test_terminal_rows_without_node_origin_omit_the_node_arrays(tmp_path) -> None:
    manager = _manager(tmp_path)
    try:
        batch = module.MemoryBatch(
            op="write",
            items=[
                module.MemoryQueueRequest(
                    op="write",
                    decision_source="user",
                    payload_text="甲",
                    created_at=_recent_iso(5),
                    request_id="r1",
                    session_key="web:s1",
                )
            ],
        )
        payload = manager._append_terminal_history(
            batch=batch,
            status="discarded",
            op="write",
            processed_at=_recent_iso(0),
            discard_reason="operator_discarded",
        )
        assert payload["session_keys"] == ["web:s1"]
        assert "node_ids" not in payload
        assert "task_ids" not in payload
    finally:
        manager.close()
