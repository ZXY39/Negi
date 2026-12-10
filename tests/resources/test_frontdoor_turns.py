from __future__ import annotations

from g3ku.runtime.frontdoor.turns import (
    FRONTDOOR_TURNS_MAX,
    append_frontdoor_turn,
    apply_frontdoor_turn_tool_terminal,
    build_frontdoor_turn_tools,
    find_frontdoor_turn_tool,
    frontdoor_turns_for_turn,
    next_frontdoor_turn_seq,
    normalize_frontdoor_turns,
)


def test_normalize_keeps_turn_text_and_tools() -> None:
    turns = normalize_frontdoor_turns(
        [
            {
                "seq": 2,
                "turn_id": "turn-1",
                "text": "progress",
                "created_at": "2026-10-22T10:00:00+08:00",
                "tools": [
                    {
                        "tool_call_id": "call-1",
                        "tool_name": "exec",
                        "status": "success",
                        "arguments_text": "{}",
                    }
                ],
            }
        ]
    )

    assert len(turns) == 1
    assert turns[0]["seq"] == 2
    assert turns[0]["text"] == "progress"
    assert turns[0]["tools"][0]["tool_call_id"] == "call-1"


def test_append_merges_same_tool_cycle_and_assigns_seq() -> None:
    turns = append_frontdoor_turn(
        [],
        turn_id="turn-1",
        text="first",
        tools=[{"tool_call_id": "call-1", "tool_name": "exec"}],
    )
    turns = append_frontdoor_turn(
        turns,
        turn_id="turn-1",
        text="first updated",
        tools=[{"tool_call_id": "call-1", "tool_name": "exec", "status": "success"}],
    )
    turns = append_frontdoor_turn(
        turns,
        turn_id="turn-1",
        text="second",
        tools=[{"tool_call_id": "call-2", "tool_name": "exec"}],
    )

    assert [turn["seq"] for turn in turns] == [1, 2]
    assert turns[0]["text"] == "first updated"
    assert turns[0]["tools"][0]["status"] == "success"
    assert turns[1]["text"] == "second"


def test_build_tools_keeps_full_arguments_and_result_text() -> None:
    tools = build_frontdoor_turn_tools(
        [
            {
                "id": "call-1",
                "name": "exec",
                "arguments": {"command": "Get-ChildItem"},
            }
        ],
        [{"status": "success", "result_text": "file.txt"}],
    )

    assert tools[0]["tool_call_id"] == "call-1"
    assert "Get-ChildItem" in tools[0]["arguments_text"]
    assert tools[0]["output_text"] == "file.txt"


def test_build_tools_defaults_missing_timing_and_derives_elapsed() -> None:
    """账本行必须带可解析计时：前端头部秒数会回退到"本轮最早工具开始时间"，
    契约下发/reuse 车道漏带计时空串会让整轮退成 `--`（2026-11-13 实盘事故）。"""
    started = "2026-11-13T00:16:00+08:00"
    finished = "2026-11-13T00:16:02+08:00"
    tools = build_frontdoor_turn_tools(
        [
            {"id": "call-timed", "name": "exec"},
            {"id": "call-untimed", "name": "filesystem_stat"},
            {"id": "call-error", "name": "exec"},
            {"id": "call-background", "name": "exec"},
        ],
        [
            {"status": "success", "result_text": "ok", "started_at": started, "finished_at": finished},
            {"status": "success", "result_text": "reuse result"},
            {"status": "error", "result_text": "Error: refused"},
            {"status": "background", "result_text": "dispatched", "started_at": started},
        ],
    )

    timed = tools[0]
    assert timed["started_at"] == started
    assert timed["finished_at"] == finished
    assert timed["elapsed_seconds"] == 2.0

    untimed = tools[1]
    # 无计时已收尾：起点终点都兜成落账时刻（零宽），不给前端"耗时"无限增长的口子。
    assert untimed["started_at"]
    assert untimed["finished_at"] == untimed["started_at"]
    assert untimed["elapsed_seconds"] == 0.0

    errored = tools[2]
    assert errored["started_at"]
    assert errored["finished_at"] == errored["started_at"]
    assert errored["elapsed_seconds"] == 0.0

    background = tools[3]
    assert background["started_at"] == started
    assert background["finished_at"] == ""
    assert background["elapsed_seconds"] is None


def test_find_tool_and_turn_filter() -> None:
    turns = append_frontdoor_turn(
        [],
        turn_id="turn-1",
        text="progress",
        tools=[{"tool_call_id": "call-1", "tool_name": "exec", "arguments_text": "{\"a\":1}"}],
    )
    turns = append_frontdoor_turn(turns, turn_id="turn-2", text="later")

    assert find_frontdoor_turn_tool(turns, "call-1")["tool_name"] == "exec"
    assert find_frontdoor_turn_tool(turns, "missing") is None
    assert [turn["text"] for turn in frontdoor_turns_for_turn(turns, "turn-2")] == ["later"]


def test_apply_terminal_covers_background_row_and_leaves_finished_rows_alone() -> None:
    turns = append_frontdoor_turn(
        [],
        turn_id="turn-1",
        text="",
        tools=[
            {"tool_call_id": "call-bg", "tool_name": "exec", "status": "background", "output_text": "[BACKGROUND] x"},
            {"tool_call_id": "call-done", "tool_name": "exec", "status": "success", "output_text": "ok"},
        ],
    )

    updated = apply_frontdoor_turn_tool_terminal(
        turns,
        tool_call_id="call-bg",
        status="success",
        finished_at="2026-10-22T10:05:00+08:00",
        elapsed_seconds=12.5,
        output_text="real result",
    )

    covered = find_frontdoor_turn_tool(updated, "call-bg")
    assert covered["status"] == "success"
    assert covered["finished_at"] == "2026-10-22T10:05:00+08:00"
    assert covered["elapsed_seconds"] == 12.5
    assert covered["output_text"] == "real result"
    # 已经落终态的行不被覆盖，也不新增第二条调用记录。
    assert find_frontdoor_turn_tool(updated, "call-done")["output_text"] == "ok"
    assert len(updated) == 1


def test_apply_terminal_ignores_unknown_call_and_keeps_input_untouched() -> None:
    turns = append_frontdoor_turn(
        [],
        turn_id="turn-1",
        text="",
        tools=[{"tool_call_id": "call-bg", "tool_name": "exec", "status": "background"}],
    )

    assert apply_frontdoor_turn_tool_terminal(turns, tool_call_id="missing", status="success") == turns
    assert find_frontdoor_turn_tool(turns, "call-bg")["status"] == "background"


# -- 下一轮序号：tool_start 帧要带的轮号 --------------------------------------
# 口径与 append_frontdoor_turn 落账时一致（max(已有 seq) + 1）：工具阶段先用它发帧，
# 同一轮落账时拿到的就是同一个号，前端才能把「同一次模型轮」的 chip 收进同一条条带。


def test_next_turn_seq_starts_from_one_on_empty_ledger() -> None:
    assert next_frontdoor_turn_seq([]) == 1
    assert next_frontdoor_turn_seq(None) == 1


def test_next_turn_seq_is_max_plus_one_not_count_plus_one() -> None:
    turns = [
        {"seq": 4, "turn_id": "a", "tools": []},
        {"seq": 7, "turn_id": "b", "tools": []},
    ]

    assert next_frontdoor_turn_seq(turns) == 8


def test_next_turn_seq_keeps_incrementing_after_ledger_trim() -> None:
    # 账本按 200 条裁剪：裁掉最老的之后 max 仍是最后一条，序号不能回落到「条数 + 1」。
    raw = [{"seq": seq, "turn_id": f"turn-{seq}", "tools": []} for seq in range(1, FRONTDOOR_TURNS_MAX + 12)]
    trimmed = normalize_frontdoor_turns(raw)

    assert len(trimmed) == FRONTDOOR_TURNS_MAX
    assert next_frontdoor_turn_seq(trimmed) == FRONTDOOR_TURNS_MAX + 12


def test_next_turn_seq_matches_the_seq_append_assigns() -> None:
    turns = append_frontdoor_turn([], turn_id="turn-1", text="first", tools=[{"tool_call_id": "c1"}])
    predicted = next_frontdoor_turn_seq(turns)

    turns = append_frontdoor_turn(
        turns,
        turn_id="turn-2",
        text="second",
        tools=[{"tool_call_id": "c2"}],
    )

    assert [turn["seq"] for turn in turns] == [1, predicted]
    assert predicted == 2

