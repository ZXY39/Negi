"""插话归档行在快照车道的呈现契约。

归档行（`source=follow_up_archive`）是「本轮被补充消息接管」的唯一历史载体：它的正文是
占位文案而不是内容，它的工具轨道挂在被归档的原轮次上（复合 turn_id 只用于转录侧身份）。
快照必须把占位正文还原成「无最终正文」，并按 `archived_from_turn_id` 把轨道挂回来。
"""

from __future__ import annotations

from g3ku.runtime.api import websocket_ceo


def _user(turn_id: str, text: str = "问题") -> dict:
    return {
        "role": "user",
        "content": text,
        "metadata": {"_transcript_turn_id": turn_id, "_transcript_state": "completed"},
    }


def _archive_row(archived_from_turn_id: str = "t1", content: str = "处理中...") -> dict:
    return {
        "role": "assistant",
        "content": content,
        "turn_id": f"{archived_from_turn_id}:followup:0e502103c06c44fb",
        "metadata": {
            "source": "follow_up_archive",
            "archived_from_turn_id": archived_from_turn_id,
            "ui_visible": True,
            "history_visible": True,
        },
    }


def _tool_turn(seq: int, turn_id: str = "t1") -> dict:
    return {
        "seq": seq,
        "turn_id": turn_id,
        "text": "",
        "created_at": f"2026-12-10T22:52:{50 + seq:02d}+08:00",
        "status": "completed",
        "tools": [
            {
                "tool_call_id": f"call-{seq}",
                "tool_name": "exec",
                "status": "success",
                "arguments_text": "{}",
                "output_text": "ok",
            }
        ],
    }


def test_follow_up_archive_placeholder_becomes_empty_interrupted_turn() -> None:
    items = websocket_ceo._build_ceo_snapshot(
        [_user("t1"), _archive_row()],
        session_id="web:test",
    )

    assistants = [item for item in items if item["role"] == "assistant"]
    assert len(assistants) == 1
    row = assistants[0]
    assert row["content"] == ""
    assert row["follow_up_interrupt"] is True


def test_follow_up_archive_attaches_turns_of_the_archived_turn() -> None:
    items = websocket_ceo._build_ceo_snapshot(
        [_user("t1"), _archive_row()],
        session_id="web:test",
        frontdoor_turns=[_tool_turn(1), _tool_turn(2)],
    )

    row = [item for item in items if item["role"] == "assistant"][0]
    assert [turn["seq"] for turn in row["turns"]] == [1, 2]
    assert row["turns"][0]["tools"][0]["tool_name"] == "exec"


def test_placeholder_text_outside_archive_rows_is_left_alone() -> None:
    plain = {
        "role": "assistant",
        "content": "处理中...",
        "turn_id": "t2",
        "metadata": {},
    }

    items = websocket_ceo._build_ceo_snapshot([_user("t2"), plain], session_id="web:test")

    row = [item for item in items if item["role"] == "assistant"][0]
    assert row["content"] == "处理中..."
    assert "follow_up_interrupt" not in row


def test_archive_row_without_matching_turns_stays_renderable() -> None:
    items = websocket_ceo._build_ceo_snapshot(
        [_user("t1"), _archive_row()],
        session_id="web:test",
        frontdoor_turns=[_tool_turn(1, turn_id="other")],
    )

    row = [item for item in items if item["role"] == "assistant"][0]
    assert row["content"] == ""
    assert row.get("turns") in (None, [])
