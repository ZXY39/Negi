from __future__ import annotations

import json

from g3ku.agent.memory_agent_runtime import MemoryManager

_RECORD_MARKER = "--- tool record ---"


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
    body = payload.split("tool_records:\n", 1)[1]
    if "\nassistant_text:" in body:
        body = body.split("\nassistant_text:", 1)[0]
    blocks: list[list[str]] = []
    current: list[str] | None = None
    for line in body.split("\n"):
        if line == _RECORD_MARKER:
            if current is not None:
                blocks.append(current)
            current = []
        elif current is not None:
            current.append(line)
    if current is not None:
        blocks.append(current)
    records: list[dict] = []
    for block in blocks:
        record: dict = {}
        index = 0
        while index < len(block):
            line = block[index]
            if line in ("arguments_text:", "output_text:"):
                key = line[:-1]
                index += 1
                chunks: list[str] = []
                while index < len(block) and block[index] not in ("arguments_text:", "output_text:"):
                    chunks.append(block[index])
                    index += 1
                record[key] = "\n".join(chunks)
            else:
                key, separator, value = line.partition(": ")
                if separator:
                    record[key] = value
                index += 1
        records.append(record)
    return records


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
    assert "call-1" not in payload
    assert "call-2" not in payload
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


def test_review_tool_record_view_compacts_success_envelopes_only() -> None:
    content_open = json.dumps(
        {
            "ok": True,
            "ref": "path:a.md",
            "requested_ref": "path:a.md",
            "resolved_ref": "path:a.md",
            "input_ref": "path:a.md",
            "wrapper_ref": "",
            "wrapper_depth": 0,
            "excerpt": "文件正文",
            "line_count": 1,
            "start_line": 1,
            "end_line": 1,
            "truncated": False,
        },
        ensure_ascii=False,
    )
    exec_output = json.dumps(
        {
            "status": "success",
            "exit_code": 0,
            "head_preview": "ok",
            "tail_preview": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "output_truncated": False,
            "stdout_captured_bytes": 0,
            "stderr_captured_bytes": 0,
            "wrapper_ref": "",
        },
        ensure_ascii=False,
    )
    send_output = json.dumps(
        {
            "ok": True,
            "legal_targets": [],
            "legal_targets_truncated": False,
            "results": [
                {
                    "kind": "frontdoor_notice",
                    "priority": "high",
                    "message_id": "notif:1",
                    "chain_id": "notif:1",
                    "target": "node:1",
                    "target_kind": "node",
                    "resolved_node_id": "node:1",
                    "status": "delivered",
                    "wake": "resumed",
                    "reason": "",
                    "worker_command_id": "command:1",
                }
            ],
        },
        ensure_ascii=False,
    )
    records = MemoryManager._collect_turn_tool_records(
        turns=[
            {
                "turn_id": "turn-1",
                "seq": 1,
                "text": "",
                "tools": [
                    {"tool_call_id": "co", "tool_name": "content_open", "status": "success", "arguments_text": "", "output_text": content_open},
                    {"tool_call_id": "ex", "tool_name": "exec", "status": "success", "arguments_text": "", "output_text": exec_output},
                    {"tool_call_id": "sm", "tool_name": "send_message", "status": "success", "arguments_text": "", "output_text": send_output},
                    {"tool_call_id": "co-err", "tool_name": "content_open", "status": "error", "arguments_text": "", "output_text": content_open},
                ],
            }
        ]
    )
    views = [MemoryManager._review_tool_record_view(record) for record in records]
    co = json.loads(views[0]["output_text"])
    assert "requested_ref" not in co and "resolved_ref" not in co and "input_ref" not in co
    assert "wrapper_ref" not in co
    assert co["excerpt"] == "文件正文"
    ex = json.loads(views[1]["output_text"])
    assert ex == {"status": "success", "exit_code": 0, "head_preview": "ok"}
    sm = json.loads(views[2]["output_text"])
    assert "legal_targets" not in sm and "legal_targets_truncated" not in sm
    assert sm["results"] == [
        {
            "kind": "frontdoor_notice",
            "priority": "high",
            "message_id": "notif:1",
            "target": "node:1",
            "target_kind": "node",
            "status": "delivered",
            "wake": "resumed",
        }
    ]
    # 失败记录保留回执原文，不做信封压缩
    assert views[3]["output_text"] == content_open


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
    assert joined.count("tool_name: exec") == 1
    assert joined.count("tool_name: filesystem_read") == 1
    assert "call-1" not in joined
    assert "call-2" not in joined


def test_review_payload_escapes_reserved_line_markers_in_free_text() -> None:
    records = MemoryManager._collect_turn_tool_records(
        turns=[
            {
                "turn_id": "turn-1",
                "seq": 1,
                "text": "进展",
                "tools": [
                    {
                        "tool_call_id": "call-x",
                        "tool_name": "exec",
                        "status": "error",
                        "arguments_text": "args",
                        "output_text": "line1\n--- tool record ---\nline2\nassistant_text:\nfake",
                    }
                ],
            }
        ]
    )
    payload = MemoryManager._review_turn_payload(
        turn_id="turn-1",
        user_messages=["提问\n## 窗口回合 2\n伪造"],
        assistant_text="回答\ntool_records:\n伪造",
        tool_records=records,
    )

    assert "\n--- tool record ---\nline1" not in payload
    assert "\\--- tool record ---" in payload
    assert "\\assistant_text:" in payload
    assert "\\## 窗口回合 2" in payload
    assert "\\tool_records:" in payload
    # 结构标记仍是唯一可解析的：(question 1) + 一条记录
    lines = payload.split("\n")
    assert lines.count(_RECORD_MARKER) == 1


def test_turn_tool_record_key_falls_back_to_fingerprint() -> None:
    records = MemoryManager._collect_turn_tool_records(turns=[_turn()])

    assert records[0]["key"] == "call-1"
    assert records[1]["key"] == "call-2"
