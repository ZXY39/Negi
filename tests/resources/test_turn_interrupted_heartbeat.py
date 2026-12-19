from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage
from g3ku.heartbeat import notice_bridge
from g3ku.heartbeat.prompt_lane import build_heartbeat_prompt_lane, turn_interrupted_lines
from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.runtime import skill_roster_notice
from main.protocol import now_iso

KEY = "web:crash"


@pytest.fixture(autouse=True)
def _isolated_notice_ledgers():
    """通知台账与桥接回调都是进程级单例，用例之间必须从空开始。"""
    skill_roster_notice.clear_skill_roster_notice_stores()
    notice_bridge.clear()
    yield
    notice_bridge.clear()
    skill_roster_notice.clear_skill_roster_notice_stores()


def _service(tmp_path: Path) -> WebSessionHeartbeatService:
    return WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=None,
        runtime_manager=None,
        main_task_service=None,
        session_manager=None,
        reply_notifier=None,
    )


class _FakeTurnSession:
    """普通回合替身：`prompt` 里照前门那处唯一装配点做通知节装配 + 销账。"""

    def __init__(self, *, resumable_turn_id: str = "") -> None:
        self.state = SimpleNamespace(status="idle", is_running=False)
        self.prompts: list[UserInputMessage] = []
        self.notice_messages: list[dict] = []
        self._resumable_turn_id = str(resumable_turn_id or "")

    def subscribe(self, listener):
        _ = listener

        def _unsubscribe() -> None:
            return None

        return _unsubscribe

    def _find_resumable_paused_archive_turn_id(self, persisted_session) -> str:
        _ = persisted_session
        return self._resumable_turn_id

    async def prompt(self, user_input, *, persist_transcript: bool = True) -> SimpleNamespace:
        _ = persist_transcript
        self.prompts.append(user_input)
        payload = notice_bridge.pending_events(KEY)
        if payload is not None:
            notice_message, _delivered, bundle_message = (
                skill_roster_notice.deliver_notice_and_bundle(
                    skill_roster_notice.session_scope_key(KEY),
                    [],
                    now=now_iso(),
                    heartbeat_events=payload,
                )
            )
            for message in (notice_message, bundle_message):
                if message is not None:
                    self.notice_messages.append(dict(message))
            if bundle_message is not None:
                notice_bridge.mark_consumed(KEY, payload)
        return SimpleNamespace(output="", is_silent_reply=True)


def _wake_service(tmp_path: Path, session: _FakeTurnSession) -> WebSessionHeartbeatService:
    session_path = tmp_path / "session.jsonl"
    session_path.write_text("", encoding="utf-8")
    persisted = SimpleNamespace(metadata={}, messages=[], updated_at="")
    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(),
        runtime_manager=SimpleNamespace(get_or_create=lambda **kwargs: session),
        main_task_service=SimpleNamespace(registry=None, store=None),
        session_manager=SimpleNamespace(
            get_path=lambda _key: session_path,
            get_or_create=lambda _key: persisted,
            save=lambda _session: None,
        ),
    )
    service._started = True
    notice_bridge.register(
        pending_reader=service.heartbeat_notice_payload,
        consumed_sink=service.heartbeat_notice_consumed,
    )
    return service


def test_turn_interrupted_lines_include_last_activity_now_and_stopped_duration() -> None:
    text = "\n".join(
        turn_interrupted_lines(
            {
                "turn_id": "turn-1",
                "last_activity_at": "2026-11-02T10:00:00+08:00",
            }
        )
    )

    assert "Previous turn: turn-1" in text
    assert "Last activity: 2026-11-02 10:00:00 +08:00" in text
    assert "Current time: " in text
    assert re.search(r"Stopped for: .+ \(\d+s\)", text)
    assert "The user did not send it again" in text


def test_turn_interrupted_bundle_uses_the_same_lines() -> None:
    lane = build_heartbeat_prompt_lane(
        provider_model="",
        stable_rules_text="rules",
        events=[
            {
                "reason": "turn_interrupted",
                "turn_id": "turn-1",
                "last_activity_at": "2026-11-02T10:00:00+08:00",
            }
        ],
    )

    text = str(lane.event_bundle_text)
    assert "Previous turn: turn-1" in text
    assert "Stopped for:" in text


def test_turn_interrupted_bundle_no_longer_forces_a_visible_reply() -> None:
    """内部回合的稳定规则段已删：没有"必须以可见回复收尾"，束头只留通用提醒。"""
    lane = build_heartbeat_prompt_lane(
        provider_model="",
        stable_rules_text="",
        events=[
            {
                "event_reason": "turn_interrupted",
                "turn_id": "turn-1",
                "last_activity_at": "2026-11-02T10:00:00+08:00",
            }
        ],
    )

    text = str(lane.event_bundle_text)
    assert "以下是后台事件，不是用户输入" in text
    assert "最后调用 silent 收尾" in text
    assert "always end with a user-visible reply" not in text
    assert not hasattr(WebSessionHeartbeatService, "_events_require_visible_reply")


def test_mixed_task_terminal_and_turn_interrupted_does_not_disallow_silent() -> None:
    """混束不再有"不要用 silent 工具"的禁令：是否告知用户由模型自己判断。"""
    lane = build_heartbeat_prompt_lane(
        provider_model="",
        stable_rules_text="",
        events=[
            {
                "event_reason": "task_terminal",
                "task_id": "task-1",
                "status": "failed",
                "session_id": KEY,
            },
            {
                "event_reason": "turn_interrupted",
                "turn_id": "turn-1",
                "last_activity_at": "2026-11-02T10:00:00+08:00",
            },
        ],
    )

    text = str(lane.event_bundle_text)
    assert "This mixed bundle also contains a restart-resume event" not in text
    assert "do not use the silent tool" not in text
    assert "最后调用 silent 收尾" in text


async def test_wake_input_is_empty_and_carries_the_interrupted_turn_id(tmp_path: Path) -> None:
    """整束只有 turn_interrupted：唤醒起空正文普通回合，并把被截断回合的 id 写进 metadata。"""
    session = _FakeTurnSession()
    service = _wake_service(tmp_path, session)
    service._events.enqueue(
        session_id=KEY,
        source="frontdoor",
        reason="turn_interrupted",
        dedupe_key="turn-interrupted:web:crash:turn-1",
        payload={
            "session_id": KEY,
            "turn_id": "turn-1",
            "last_activity_at": "2026-11-02T10:00:00+08:00",
            "event_reason": "turn_interrupted",
        },
        delay_seconds=0.0,
    )

    assert await service._run_session(KEY) is None

    assert len(session.prompts) == 1
    wake_input = session.prompts[0]
    assert isinstance(wake_input, UserInputMessage)
    assert wake_input.content == ""
    metadata = dict(wake_input.metadata or {})
    assert metadata["_transcript_turn_id"] == "turn-1"
    assert metadata["turn_interrupted_turn_id"] == "turn-1"
    # 事件正文只走通知节，不在唤醒输入里。
    assert "heartbeat_reason" not in metadata
    assert "heartbeat_event_bundle_text" not in metadata
    assert len(session.notice_messages) == 1


async def test_shutdown_resume_only_wake_adopts_the_archived_turn_id(tmp_path: Path) -> None:
    """整束只有 shutdown_resume：沿用被打断那一回合的 turn_id，但不写 turn_interrupted 键。"""
    session = _FakeTurnSession(resumable_turn_id="turn-archived")
    service = _wake_service(tmp_path, session)
    service._events.enqueue(
        session_id=KEY,
        source="main_runtime",
        reason="shutdown_resume",
        dedupe_key="shutdown-resume:web:crash:2026-12-08T00:38:55+08:00",
        payload={"session_id": KEY, "event_reason": "shutdown_resume"},
        delay_seconds=0.0,
    )

    assert await service._run_session(KEY) is None

    metadata = dict(session.prompts[0].metadata or {})
    assert metadata["_transcript_turn_id"] == "turn-archived"
    assert "turn_interrupted_turn_id" not in metadata


async def test_mixed_bundle_wake_does_not_claim_any_turn_id(tmp_path: Path) -> None:
    """混束不认领：续跑回复落回同一条转录行只在整束都是续跑类事件时成立。"""
    session = _FakeTurnSession(resumable_turn_id="turn-archived")
    service = _wake_service(tmp_path, session)
    service._events.enqueue(
        session_id=KEY,
        source="frontdoor",
        reason="turn_interrupted",
        dedupe_key="turn-interrupted:web:crash:turn-1",
        payload={
            "session_id": KEY,
            "turn_id": "turn-1",
            "last_activity_at": "2026-11-02T10:00:00+08:00",
            "event_reason": "turn_interrupted",
        },
        delay_seconds=0.0,
    )
    service._events.enqueue(
        session_id=KEY,
        source="main_runtime",
        reason="task_terminal",
        dedupe_key="task-terminal:task-1:failed",
        payload={
            "session_id": KEY,
            "task_id": "task-1",
            "status": "failed",
            "event_reason": "task_terminal",
        },
        delay_seconds=0.0,
    )

    await service._run_session(KEY)

    metadata = dict(session.prompts[0].metadata or {})
    assert metadata == {}


def test_enqueue_turn_interrupted_dedupes_and_requests_wake(monkeypatch, tmp_path: Path) -> None:
    service = _service(tmp_path)
    service._started = True
    requests: list[tuple[str, float]] = []
    monkeypatch.setattr(
        service._wake,
        "request",
        lambda session_id, *, delay_s: requests.append((str(session_id), float(delay_s))),
    )
    payload = {
        "session_id": "web:crash",
        "turn_id": "turn-1",
        "last_activity_at": "2026-11-02T10:00:00+08:00",
    }

    assert service.enqueue_turn_interrupted(payload) is True
    assert service.enqueue_turn_interrupted(payload) is False
    assert requests == [("web:crash", 0.25)]
