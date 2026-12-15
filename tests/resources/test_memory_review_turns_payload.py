from __future__ import annotations

import json

from g3ku.agent.memory_agent_runtime import MemoryManager


def _turn(seq: int = 1) -> dict:
    return {
        "seq": seq,
        "turn_id": "turn-1",
        "text": "检查第一批文件",
        "tools": [
            {
                "tool_call_id": "call-1",
                "tool_name": "exec",
                "status": "error",
                "arguments_text": "{\"command\": \"dir\"}",
                "output_text": "permission denied",
            },
            {
                "tool_call_id": "call-2",
                "tool_name": "filesystem_read",
                "status": "success",
                "arguments_text": "{\"path\": \"a.txt\"}",
                "output_text": "ok",
            },
        ],
    }


def _records_from_payload(payload: str) -> list[dict]:
    return json.loads(payload.split("tool_records:\n", 1)[1].split("\nassistant_text:", 1)[0])


def test_review_turn_payload_uses_flat_tool_records() -> None:
    payload = MemoryManager._review_turn_payload(
        turn_id="turn-1",
        user_messages=["检查文件"],
        assistant_text="已完成",
        tool_records=MemoryManager._collect_turn_tool_records(turns=[_turn()]),
    )

    assert "tool_records:" in payload
    assert "stages:" not in payload
    records = _records_from_payload(payload)
    assert [record["tool_name"] for record in records] == ["exec", "filesystem_read"]
    assert records[0]["status"] == "error"
    assert records[0]["mid_text"] == "检查第一批文件"
    assert records[0]["arguments_text"] == '{"command": "dir"}'
    assert records[0]["output_text"] == "permission denied"
    assert records[1]["status"] == "success"
    assert records[1]["arguments_text"] == '{"path": "a.txt"}'
    assert records[1]["output_text"] == "ok"
    for record in records:
        for internal_key in ("key", "tool_call_id", "turn_id", "seq", "is_error"):
            assert internal_key not in record


def test_review_tool_record_view_keeps_receipts_and_previews_arguments() -> None:
    records = MemoryManager._collect_turn_tool_records(
        turns=[
            {
                "turn_id": "turn-1",
                "seq": 2,
                "text": "写文件并跑脚本",
                "tools": [
                    {
                        "tool_call_id": "call-ok",
                        "tool_name": "filesystem_write",
                        "status": "success",
                        "arguments_text": "A" * 500,
                        "output_text": "B" * 500,
                        "arguments_path": "C:/tmp/a.py",
                    },
                    {
                        "tool_call_id": "call-note",
                        "tool_name": "memory_note",
                        "status": "success",
                        "arguments_text": '{"ref": "note_x"}',
                        "output_text": "N" * 500,
                    },
                    {
                        "tool_call_id": "call-bad",
                        "tool_name": "exec",
                        "status": "error",
                        "arguments_text": "C" * 500,
                        "output_text": "D" * 500,
                        "tool_purpose": "跑脚本",
                    },
                ],
            }
        ]
    )
    payload = MemoryManager._review_turn_payload(
        turn_id="turn-1",
        user_messages=["写文件"],
        assistant_text="完成",
        tool_records=records,
    )

    ok, note, bad = _records_from_payload(payload)
    assert ok["arguments_path"] == "C:/tmp/a.py"
    assert ok["arguments_text"].endswith("…")
    assert len(ok["arguments_text"]) <= 401
    # 成功回执原样保留：查看文件与命令结果可能只有回执里才有
    assert ok["output_text"] == "B" * 500
    # 可复读的既有文档读取：文档回执只留短预览，入参保留 ref
    assert note["arguments_text"] == '{"ref": "note_x"}'
    assert note["output_text"].endswith("…")
    assert len(note["output_text"]) <= 241
    assert bad["tool_purpose"] == "跑脚本"
    assert bad["arguments_text"] == "C" * 500
    assert bad["output_text"] == "D" * 500
    assert "call-ok" not in payload
    assert "call-note" not in payload
    assert "call-bad" not in payload


def test_review_window_splits_flat_tool_records_without_losing_header() -> None:
    section = MemoryManager._review_turn_payload(
        turn_id="turn-1",
        user_messages=["检查文件"],
        assistant_text="已完成",
        tool_records=MemoryManager._collect_turn_tool_records(turns=[_turn()]),
    )

    pieces = MemoryManager._window_turn_sections(section, max_tokens=40)

    assert len(pieces) >= 2
    assert all("[turn_id] turn-1" in piece for piece in pieces)
    assert all("assistant_text:" in piece for piece in pieces)
    joined = "\n".join(pieces)
    assert joined.count('"tool_name": "exec"') == 1
    assert joined.count('"tool_name": "filesystem_read"') == 1
    assert '"tool_call_id"' not in joined


def test_turn_tool_record_key_falls_back_to_fingerprint() -> None:
    records = MemoryManager._collect_turn_tool_records(turns=[_turn()])

    assert records[0]["key"] == "call-1"
    assert records[1]["key"] == "call-2"
