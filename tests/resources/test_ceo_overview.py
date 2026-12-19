"""概览聚合读面的合同：三条 token 车道增量不重不漏，状态计数口径稳定。

车道来源与游标各不相同（转录按 size+mtime、任务按 seq、记忆按目录水位），所以
这里逐条钉住"再跑一遍不多算、文件少了会重算"这两条不变量。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from g3ku.runtime import ceo_overview

TODAY = date(2026, 12, 19)


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_transcript(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def _memory_artifact(path: Path, *, created_at: str, batch_op: str, usage: dict, padding: int = 0) -> None:
    payload = {
        "artifact_id": path.stem,
        "created_at": created_at,
        "phase": "agent",
        "batch_op": batch_op,
        "request_messages": [{"role": "user", "content": "x" * padding}],
        "usage": usage,
        "usage_counted": True,
    }
    _write_json(path, payload)


class _FakeStore:
    def __init__(self, rows) -> None:
        self.rows = list(rows)
        self.calls: list[tuple[int, int]] = []

    def list_task_model_call_usage(self, *, after_seq: int = 0, limit: int = 5000):
        self.calls.append((after_seq, limit))
        return [row for row in self.rows if int(row["seq"]) > after_seq][:limit]


def test_session_lane_sums_usage_and_buckets_days(tmp_path: Path) -> None:
    _write_transcript(
        tmp_path / "sessions" / "web_a.jsonl",
        [
            {"role": "user", "content": "hi", "timestamp": "2026-12-19T10:00:00"},
            {
                "role": "assistant",
                "timestamp": "2026-12-19T10:00:05",
                "usage": {"input_tokens": 100, "output_tokens": 20, "cache_hit_tokens": 900, "call_count": 2},
            },
            {
                "role": "assistant",
                "timestamp": "2026-12-18T09:00:00",
                "usage": {"input_tokens": 10, "output_tokens": 5, "cache_hit_tokens": 0, "call_count": 1},
            },
            {"role": "assistant", "timestamp": "2026-12-18T09:10:00"},
        ],
    )
    state = ceo_overview._load_state(tmp_path)
    ceo_overview._refresh_session_lane(tmp_path, state, today=TODAY)

    entry = state["session_files"]["web_a.jsonl"]
    assert entry["totals"] == {
        "input_tokens": 110,
        "output_tokens": 25,
        "cache_hit_tokens": 900,
        "call_count": 3,
    }
    assert entry["turns"] == 2
    assert entry["by_day"]["2026-12-19"]["input_tokens"] == 100
    assert entry["by_day"]["2026-12-18"]["output_tokens"] == 5

    snapshot = ceo_overview._snapshot_from_state(state, today=TODAY)
    session = snapshot["usage"]["session"]
    assert session["all_time"]["total_tokens"] == 1035
    assert session["last_7d"]["total_tokens"] == 1035
    assert session["today"]["total_tokens"] == 1020
    assert session["sessions"] == {"all_time": 1, "last_7d": 1}
    assert session["turns"] == {"all_time": 2, "last_7d": 2}


def test_session_lane_rescans_changed_file_and_drops_deleted(tmp_path: Path) -> None:
    path = tmp_path / "sessions" / "web_a.jsonl"
    _write_transcript(
        path,
        [{"role": "assistant", "timestamp": "2026-12-19T10:00:00", "usage": {"input_tokens": 5, "call_count": 1}}],
    )
    state = ceo_overview._load_state(tmp_path)
    ceo_overview._refresh_session_lane(tmp_path, state, today=TODAY)
    assert state["session_files"]["web_a.jsonl"]["totals"]["input_tokens"] == 5

    _write_transcript(
        path,
        [
            {"role": "assistant", "timestamp": "2026-12-19T10:00:00", "usage": {"input_tokens": 5, "call_count": 1}},
            {"role": "assistant", "timestamp": "2026-12-19T11:00:00", "usage": {"input_tokens": 7, "call_count": 1}},
        ],
    )
    ceo_overview._refresh_session_lane(tmp_path, state, today=TODAY)
    assert state["session_files"]["web_a.jsonl"]["totals"]["input_tokens"] == 12

    path.unlink()
    ceo_overview._refresh_session_lane(tmp_path, state, today=TODAY)
    assert state["session_files"] == {}


def test_memory_lane_reads_head_and_tail_without_double_counting(tmp_path: Path) -> None:
    directory = tmp_path / ".g3ku" / "memory-requests"
    _memory_artifact(
        directory / "memory_request_a.json",
        created_at="2026-12-19T08:00:00+08:00",
        batch_op="write",
        usage={"input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 100},
        padding=20000,
    )
    _memory_artifact(
        directory / "memory_request_b.json",
        created_at="2026-12-18T08:00:00+08:00",
        batch_op="dream",
        usage={"input_tokens": 3, "output_tokens": 1, "cache_read_tokens": 0},
    )
    _write_json(directory / "dream_plan_x.json", {"request_id": "dream_x", "plan": {"version": 1}})

    state = ceo_overview._load_state(tmp_path)
    ceo_overview._refresh_memory_lane(tmp_path, state, today=TODAY)
    snapshot = ceo_overview._snapshot_from_state(state, today=TODAY)
    memory = snapshot["usage"]["memory"]

    assert memory["requests"] == {"all_time": 2, "last_7d": 2}
    assert memory["all_time"]["input_tokens"] == 13
    assert memory["all_time"]["cache_hit_tokens"] == 100
    assert memory["by_op"]["all_time"]["write"]["total_tokens"] == 112
    assert memory["by_op"]["all_time"]["dream"]["total_tokens"] == 4
    assert memory["by_op"]["last_7d"]["write"]["total_tokens"] == 112
    assert memory["today"]["total_tokens"] == 112

    ceo_overview._refresh_memory_lane(tmp_path, state, today=TODAY)
    assert ceo_overview._snapshot_from_state(state, today=TODAY)["usage"]["memory"] == memory


def test_memory_lane_rebuilds_domain_when_a_file_disappears(tmp_path: Path) -> None:
    directory = tmp_path / ".g3ku" / "memory-requests"
    _memory_artifact(
        directory / "memory_request_a.json",
        created_at="2026-12-19T08:00:00+08:00",
        batch_op="write",
        usage={"input_tokens": 10, "cache_read_tokens": 0},
    )
    _memory_artifact(
        directory / "memory_request_b.json",
        created_at="2026-12-19T09:00:00+08:00",
        batch_op="write",
        usage={"input_tokens": 5, "cache_read_tokens": 0},
    )
    state = ceo_overview._load_state(tmp_path)
    ceo_overview._refresh_memory_lane(tmp_path, state, today=TODAY)
    assert ceo_overview._snapshot_from_state(state, today=TODAY)["usage"]["memory"]["all_time"]["input_tokens"] == 15

    (directory / "memory_request_b.json").unlink()
    ceo_overview._refresh_memory_lane(tmp_path, state, today=TODAY)
    assert ceo_overview._snapshot_from_state(state, today=TODAY)["usage"]["memory"]["all_time"]["input_tokens"] == 10


def test_task_lane_walks_seq_cursor_once(tmp_path: Path) -> None:
    rows = [
        {
            "seq": 1,
            "created_at": "2026-12-19T10:00:00+08:00",
            "payload": json.dumps(
                {
                    "delta_usage": {"input_tokens": 10, "output_tokens": 2, "cache_hit_tokens": 100, "call_count": 1},
                    "delta_usage_by_model": [
                        {"model_key": "m1", "input_tokens": 10, "output_tokens": 2, "cache_hit_tokens": 100}
                    ],
                }
            ),
        },
        {
            "seq": 2,
            "created_at": "2026-12-18T10:00:00+08:00",
            "payload": json.dumps({"delta_usage": {"input_tokens": 4, "call_count": 1}}),
        },
    ]
    store = _FakeStore(rows)
    state = ceo_overview._load_state(tmp_path)
    ceo_overview._refresh_task_lane(store, state, today=TODAY)

    snapshot = ceo_overview._snapshot_from_state(state, today=TODAY)
    task = snapshot["usage"]["task"]
    assert state["task_seq"] == 2
    assert task["all_time"]["input_tokens"] == 14
    assert task["by_model"]["all_time"]["m1"]["total_tokens"] == 112
    assert task["by_model"]["all_time"]["unknown"]["input_tokens"] == 4
    assert task["by_model"]["last_7d"]["m1"]["total_tokens"] == 112
    assert task["today"]["total_tokens"] == 112

    ceo_overview._refresh_task_lane(store, state, today=TODAY)
    assert store.calls[-1][0] == 2
    assert ceo_overview._snapshot_from_state(state, today=TODAY)["usage"]["task"] == task


def test_queue_depth_skips_reflux_rows(tmp_path: Path) -> None:
    queue = tmp_path / "memory" / "queue.jsonl"
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(
        "\n".join(
            [
                json.dumps({"request_id": "a", "op": "write"}),
                json.dumps({"request_id": "b", "op": "reflux"}),
                json.dumps({"request_id": "c", "op": "review"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert ceo_overview._count_queue_rows(queue) == 2


def test_status_counts_split_sessions_and_attach_titles(tmp_path: Path) -> None:
    catalog = {
        "items": [
            {"session_id": "web:a", "status": "running", "is_running": True, "pending_interrupt_count": 0, "title": "甲"},
            {"session_id": "web:b", "status": "paused", "pending_interrupt_count": 2, "title": "乙"},
        ],
        "channel_groups": [{"items": [{"session_id": "ext:1", "status": "error", "title": "丙"}]}],
    }
    status = ceo_overview.build_overview_status(agent=None, catalog=catalog, workspace=tmp_path)
    assert status["sessions"] == {
        "total": 3,
        "running": 1,
        "paused": 1,
        "error": 1,
        "idle": 0,
        "pending_interrupts": 2,
    }

    class _Manager:
        def get_path(self, key: str) -> Path:
            return tmp_path / "sessions" / f"{key.replace(':', '_')}.jsonl"

    rows = ceo_overview.attach_top_session_meta(
        {"all_time": [{"file": "web_a.jsonl", "total_tokens": 5}], "last_7d": [{"file": "cron_x.jsonl", "total_tokens": 1}]},
        catalog=catalog,
        session_manager=_Manager(),
    )
    assert rows["all_time"][0]["session_id"] == "web:a"
    assert rows["all_time"][0]["title"] == "甲"
    assert rows["last_7d"][0]["session_id"] == ""
