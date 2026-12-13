from __future__ import annotations

from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage
from g3ku.runtime.session_agent import RuntimeAgentSession
from g3ku.runtime.web_ceo_sessions import (
    clear_inflight_turn_snapshot,
    write_inflight_turn_snapshot,
    write_paused_execution_context,
)
from g3ku.session.manager import SessionManager


def _manager(tmp_path) -> SessionManager:
    return SessionManager(tmp_path / "workspace")


def _user_row(turn_id: str, text: str, *, state: str = "pending") -> dict:
    return {
        "content": text,
        "metadata": {
            "_transcript_turn_id": turn_id,
            "_transcript_state": state,
        },
    }


def _session(manager: SessionManager, key: str = "web:crash") -> RuntimeAgentSession:
    loop = SimpleNamespace(model="test-model", reasoning_effort=None, sessions=manager)
    return RuntimeAgentSession(loop, session_key=key, channel="web", chat_id="crash")


def _seed(manager: SessionManager, key: str, rows: list[dict], *, save: bool = True):
    persisted = manager.get_or_create(key)
    for row in rows:
        persisted.add_message("user", row["content"], metadata=row["metadata"])
    if save:
        manager.save(persisted)
    return persisted


def test_pending_primary_turn_becomes_interrupted_and_stays_out_of_queue(tmp_path):
    manager = _manager(tmp_path)
    _seed(manager, "web:crash", [_user_row("turn-1", "continue the deployment")])
    write_inflight_turn_snapshot(
        "web:crash",
        {"status": "running", "turn_id": "turn-1", "frontdoor_turns": []},
    )

    session = _session(manager)

    recovery = session.interrupted_turn_recovery_state()
    assert recovery is not None
    assert recovery["turn_id"] == "turn-1"
    assert recovery["last_activity_at"]
    assert session.state.queued_follow_up_messages == []
    persisted = manager.get_or_create("web:crash")
    assert persisted.messages[0]["metadata"]["_transcript_state"] == "interrupted"
    assert manager.keys_with_pending_or_interrupted_user_rows() == ["web:crash"]
    assert manager.keys_with_pending_user_rows() == []


def test_follow_up_with_another_turn_stays_pending(tmp_path):
    manager = _manager(tmp_path)
    _seed(
        manager,
        "web:crash",
        [
            _user_row("turn-1", "primary request"),
            _user_row("turn-2", "also check the logs"),
        ],
    )
    write_inflight_turn_snapshot(
        "web:crash",
        {"status": "running", "turn_id": "turn-1", "frontdoor_turns": []},
    )

    session = _session(manager)

    queued = list(session.state.queued_follow_up_messages)
    assert [item.content for item in queued] == ["also check the logs"]
    persisted = manager.get_or_create("web:crash")
    states = {row["content"]: row["metadata"]["_transcript_state"] for row in persisted.messages}
    assert states["primary request"] == "interrupted"
    assert states["also check the logs"] == "pending"


def test_no_inflight_snapshot_keeps_legacy_pending_replay(tmp_path):
    manager = _manager(tmp_path)
    _seed(manager, "web:crash", [_user_row("turn-1", "legacy queued input")])
    clear_inflight_turn_snapshot("web:crash")

    session = _session(manager)

    assert session.interrupted_turn_recovery_state() is None
    assert [item.content for item in session.state.queued_follow_up_messages] == [
        "legacy queued input"
    ]
    persisted = manager.get_or_create("web:crash")
    assert persisted.messages[0]["metadata"]["_transcript_state"] == "pending"


def test_assistant_reply_finishes_the_row_without_recovery(tmp_path):
    manager = _manager(tmp_path)
    persisted = _seed(manager, "web:crash", [_user_row("turn-1", "answered request")])
    persisted.add_message(
        "assistant",
        "already answered",
        turn_id="turn-1",
    )
    manager.save(persisted)
    write_inflight_turn_snapshot(
        "web:crash",
        {"status": "running", "turn_id": "turn-1", "frontdoor_turns": []},
    )

    session = _session(manager)

    assert session.interrupted_turn_recovery_state() is None
    persisted = manager.get_or_create("web:crash")
    assert persisted.messages[0]["metadata"]["_transcript_state"] == "completed"


def test_manual_pause_context_is_not_treated_as_crash(tmp_path):
    manager = _manager(tmp_path)
    _seed(manager, "web:crash", [_user_row("turn-1", "paused request")])
    write_paused_execution_context(
        "web:crash",
        {"status": "paused", "turn_id": "turn-1", "frontdoor_turns": []},
    )
    write_inflight_turn_snapshot(
        "web:crash",
        {"status": "running", "turn_id": "turn-1", "frontdoor_turns": []},
    )

    session = _session(manager)

    assert session.interrupted_turn_recovery_state() is None
    persisted = manager.get_or_create("web:crash")
    assert persisted.messages[0]["metadata"]["_transcript_state"] == "pending"


def test_wake_input_claims_the_interrupted_turn_id_from_its_metadata(tmp_path):
    """续跑 id 由唤醒写进输入 metadata 认领；会话侧不再按束内容自行推断。"""
    manager = _manager(tmp_path)
    _seed(manager, "web:crash", [_user_row("turn-1", "primary request", state="interrupted")])

    session = _session(manager)
    wake = UserInputMessage(
        content="",
        metadata={
            "turn_interrupted_turn_id": "turn-1",
            "_transcript_turn_id": "turn-1",
        },
    )

    assert session._ensure_user_turn_id(wake) == "turn-1"
    assert session._active_turn_id == "turn-1"
    assert wake.metadata["_transcript_turn_id"] == "turn-1"


def test_only_a_pure_turn_interrupted_bundle_claims_a_turn_id():
    """整束只有 turn_interrupted 时才认领被打断那一回合；混束不认领。"""
    from g3ku.heartbeat.session_events import SessionHeartbeatEventQueue
    from g3ku.heartbeat.session_service import WebSessionHeartbeatService

    queue = SessionHeartbeatEventQueue()
    interrupted = queue.enqueue(
        session_id="web:crash",
        source="main_runtime",
        reason="turn_interrupted",
        dedupe_key="turn-interrupted:web:crash:turn-1",
        payload={"turn_id": "turn-1", "last_activity_at": "2026-12-08T00:38:55+08:00"},
    )
    terminal = queue.enqueue(
        session_id="web:crash",
        source="main_runtime",
        reason="task_terminal",
        dedupe_key="task-terminal:task:x:success",
        payload={"task_id": "task:x", "status": "success"},
    )
    assert interrupted is not None and terminal is not None

    assert (
        WebSessionHeartbeatService._resume_turn_id_for_events(None, None, [interrupted]) == "turn-1"
    )
    assert (
        WebSessionHeartbeatService._resume_turn_id_for_events(
            None, None, [interrupted, terminal]
        )
        == ""
    )
    assert WebSessionHeartbeatService._resume_turn_id_for_events(None, None, [terminal]) == ""


def test_completion_marks_interrupted_row_completed(tmp_path):
    manager = _manager(tmp_path)
    persisted = _seed(
        manager,
        "web:crash",
        [_user_row("turn-1", "primary request", state="interrupted")],
    )
    write_inflight_turn_snapshot(
        "web:crash",
        {"status": "running", "turn_id": "turn-1", "frontdoor_turns": []},
    )
    session = _session(manager)
    assert session.interrupted_turn_recovery_state() is not None

    completed = session._complete_interrupted_user_messages(
        persisted,
        turn_id="turn-1",
        persist=True,
    )

    assert completed == 1
    assert session.interrupted_turn_recovery_state() is None
    persisted = manager.get_or_create("web:crash")
    assert persisted.messages[0]["metadata"]["_transcript_state"] == "completed"


@pytest.mark.asyncio
async def test_recovery_turn_transcript_completes_interrupted_row(tmp_path):
    manager = _manager(tmp_path)
    _seed(
        manager,
        "web:crash",
        [_user_row("turn-1", "primary request", state="interrupted")],
    )
    write_inflight_turn_snapshot(
        "web:crash",
        {"status": "running", "turn_id": "turn-1", "frontdoor_turns": []},
    )
    session = _session(manager)

    # 唤醒起的是空正文普通回合：续跑 id 与被截断回合 id 都由输入 metadata 认领。
    await session._persist_turn_transcript(
        user_input=UserInputMessage(
            content="",
            metadata={"_transcript_turn_id": "turn-1", "turn_interrupted_turn_id": "turn-1"},
        ),
        user_text="",
        assistant_text="continued and finished",
        interaction_flow=[],
        internal_source=None,
        route_kind="",
        assistant_metadata={"turn_interrupted_turn_id": "turn-1"},
    )

    persisted = manager.get_or_create("web:crash")
    assert persisted.messages[0]["metadata"]["_transcript_state"] == "completed"
    assistant_rows = [row for row in persisted.messages if row.get("role") == "assistant"]
    assert assistant_rows and assistant_rows[-1]["turn_id"] == "turn-1"
    assert session.interrupted_turn_recovery_state() is None
