from __future__ import annotations

import asyncio
import json
from pathlib import Path

from g3ku.agent.memory_agent_runtime import MemoryManager
from g3ku.config.schema import MemoryToolsConfig
from g3ku.jsonl import dumps_jsonl_line, jsonl_lines


def test_jsonl_lines_keeps_rows_with_unicode_line_separators_whole() -> None:
    """U+0085 / U+2028 / U+2029 are legal inside a JSON string and json.dumps leaves
    them untouched, but str.splitlines() treats them as line breaks. Splitting a JSONL
    document with splitlines() therefore tears one row into several and every later
    json.loads() fails on an unterminated string."""
    payloads = [
        {"payload_text": "要求，工具流程\u0085内部文字过长\u2028换行\u2029显示"},
        {"payload_text": "second row"},
    ]
    document = "\n".join(json.dumps(item, ensure_ascii=False) for item in payloads) + "\n"

    lines = jsonl_lines(document)

    assert len(lines) == 2
    assert [json.loads(line) for line in lines] == payloads


def test_dumps_jsonl_line_escapes_separators_that_splitlines_treats_as_breaks() -> None:
    payload = {"payload_text": "a\u0085b\u2028c\u2029d"}

    line = dumps_jsonl_line(payload)

    assert "\n" not in line
    assert "\u0085" not in line
    assert "\u2028" not in line
    assert "\u2029" not in line
    assert line.splitlines() == [line]
    assert json.loads(line) == payload


def test_enqueue_write_request_survives_a_queue_row_with_unicode_separators(
    tmp_path: Path,
) -> None:
    """A single queue row containing U+0085 must not make every later enqueue fail.

    This is the production symptom: the 16:34 stale-buffer row carried U+0085 in
    its payload, ``splitlines()`` tore it into seven fragments, and every
    ``memory_update`` call then failed with "Unterminated string ... char 59"
    because the queue is read before it is appended to.
    """
    manager = MemoryManager(tmp_path, MemoryToolsConfig(), persona_enabled=False)
    poisoned = {
        "op": "write",
        "decision_source": "self",
        "payload_text": "poison\u0085row",
        "created_at": "2026-12-10T16:34:46+08:00",
        "request_id": "write_poison",
        "trigger_source": "stale_buffer",
        "session_key": "web:ceo-test",
        "node_id": "",
        "task_id": "",
        "memory_domain": "",
        "domain_key": "",
        "status": "pending",
        "processing_started_at": "",
        "last_error_text": "",
        "last_error_at": "",
        "retry_after": "",
        "capacity_replay_count": 0,
        "consolidation_memory_ids": [],
        "cancel_requested": False,
    }
    manager.queue_file.parent.mkdir(parents=True, exist_ok=True)
    manager.queue_file.write_text(
        json.dumps(poisoned, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    result = asyncio.run(
        manager.enqueue_write_request(
            session_key="web:ceo-test",
            decision_source="user",
            payload_text="记住：回复先给结论",
            trigger_source="memory_update_tool",
        )
    )

    assert result["ok"] is True
    rows = manager._read_queue_requests()
    assert len(rows) == 2
    # Active-lane submissions jump ahead of the review backlog (rows[0] is the
    # in-flight candidate); the poisoned row must still be readable behind it.
    assert rows[0].request_id == result["request_id"]
    assert rows[1].request_id == "write_poison"

