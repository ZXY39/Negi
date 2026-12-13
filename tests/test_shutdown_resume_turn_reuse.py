"""停机续跑轮复用被截断回合的 turn_id：一个请求在转录里只留一行回复。

回归的实盘症状：会话 `web:ceo-86b77d402872` 在 2026-10-04 23:26 被「重启」截断后，
同一个阶段在网页上画成两个气泡（6/10 已闭合 + 10/10 转圈），因为续跑轮拿到了新的
turn_id 并另起了一行助手回复。

新契约：续跑轮不再由会话侧认领，唤醒把被截断回合的 id 写进**空正文普通回合**的输入
metadata（`_transcript_turn_id`），会话照这份 metadata 落回同一回合。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from g3ku.core.messages import UserInputMessage
from g3ku.runtime.session_agent import (
    _TRANSCRIPT_STATE_COMPLETED,
    _TRANSCRIPT_STATE_PAUSED,
    _TRANSCRIPT_TURN_ID_KEY,
    RuntimeAgentSession,
)


class _FakeSessionStore:
    def __init__(self, session):
        self._session = session
        self.save_calls = 0

    def get_or_create(self, session_key):
        return self._session

    def save(self, session):
        self.save_calls += 1


class _FakePersistedSession:
    def __init__(self, messages=None):
        self.messages = list(messages or [])
        self.metadata = {}
        self.updated_at = None

    def add_message(self, role, content, **kwargs):
        record = {"role": role, "content": content}
        record.update(kwargs)
        self.messages.append(record)
        return record


def _build_agent(persisted_session):
    loop = SimpleNamespace(
        sessions=_FakeSessionStore(persisted_session),
        model="test-model",
        reasoning_effort=None,
        multi_agent_runner=None,
        prompt_trace=False,
    )
    return RuntimeAgentSession(
        loop,
        session_key="china:qqbot:default:dm",
        channel="qqbot",
        chat_id="dm",
    )


def _paused_user_row(text, *, turn_id):
    return {
        "role": "user",
        "content": text,
        "metadata": {
            _TRANSCRIPT_TURN_ID_KEY: turn_id,
            "_transcript_state": _TRANSCRIPT_STATE_PAUSED,
        },
    }


def _archive_row(*, turn_id):
    row = {
        "role": "assistant",
        "content": "继续定位：读取探测结果的尾部关键段落。",
        "turn_id": turn_id,
        "status": _TRANSCRIPT_STATE_PAUSED,
        "timestamp": "2026-10-04T23:26:16+08:00",
        "metadata": {
            "history_visible": False,
            "source": "manual_pause_archive",
            "archived_paused_turn": True,
        },
    }
    return row


def _wake_input(*, turn_id: str = "") -> UserInputMessage:
    """心跳唤醒起的是空正文普通回合；续跑轮由唤醒侧把被截断回合的 id 写进 metadata。"""
    metadata: dict[str, object] = {}
    if turn_id:
        metadata[_TRANSCRIPT_TURN_ID_KEY] = turn_id
    return UserInputMessage(content="", metadata=metadata)


def test_resumable_turn_id_comes_from_the_tail_archive_row():
    session = _FakePersistedSession([_paused_user_row("重做一个视频", turn_id="T1"), _archive_row(turn_id="T1")])
    agent = _build_agent(session)

    assert agent._find_resumable_paused_archive_turn_id(session) == "T1"


def test_resumable_turn_id_is_dropped_once_anything_answered_after_it():
    session = _FakePersistedSession(
        [
            _paused_user_row("重做一个视频", turn_id="T1"),
            _archive_row(turn_id="T1"),
            {"role": "assistant", "content": "另一轮已经回复过了", "turn_id": "T2", "metadata": {}},
        ]
    )
    agent = _build_agent(session)

    assert agent._find_resumable_paused_archive_turn_id(session) == ""


def test_wake_input_claims_the_interrupted_turn_id_from_its_metadata():
    """续跑轮的 turn_id 由唤醒写进输入 metadata 认领，不再由会话侧从归档行推断。"""
    session = _FakePersistedSession([_paused_user_row("重做一个视频", turn_id="T1"), _archive_row(turn_id="T1")])
    agent = _build_agent(session)

    claimed = agent._ensure_user_turn_id(_wake_input(turn_id="T1"))
    assert claimed == "T1"
    assert agent._active_turn_id == "T1"

    # 没写认领的输入起新回合：尾部那条归档行不再被自动接走。
    agent._active_turn_id = None
    fresh = agent._ensure_user_turn_id(_wake_input())
    assert fresh and fresh != "T1"
    assert agent._active_turn_id == fresh


def test_resume_turn_replaces_the_archive_row_instead_of_appending_a_second_one():
    session = _FakePersistedSession([_paused_user_row("重做一个视频", turn_id="T1"), _archive_row(turn_id="T1")])
    agent = _build_agent(session)
    agent._frontdoor_turn_usage = {
        "T1": {"input_tokens": 99786, "output_tokens": 26377, "cache_hit_tokens": 988928, "call_count": 17}
    }
    user_input = _wake_input(turn_id="T1")

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="",
            assistant_text="新视频任务已派发，正在后台执行",
            interaction_flow=[],
            internal_source=None,
            route_kind="direct_reply",
        )
    )

    assistant_rows = [row for row in session.messages if row.get("role") == "assistant"]
    assert len(assistant_rows) == 1
    assert assistant_rows[0]["content"] == "新视频任务已派发，正在后台执行"
    assert assistant_rows[0]["usage"]["input_tokens"] == 99786
    # 用户行仍留在 paused 会让种子对账在之后每一轮把这条已回答的提问补回请求体尾部。
    assert session.messages[0]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_COMPLETED
    assert agent._loop.sessions.save_calls == 1


def test_a_normal_turn_still_appends_when_no_archive_row_is_waiting():
    session = _FakePersistedSession([_paused_user_row("重做一个视频", turn_id="T1")])
    agent = _build_agent(session)
    user_input = _wake_input(turn_id="T2")

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="",
            assistant_text="任务已完成",
            interaction_flow=[],
            internal_source=None,
            route_kind="direct_reply",
        )
    )

    assert [row.get("role") for row in session.messages] == ["user", "assistant"]
    assert session.messages[1]["turn_id"] == "T2"
