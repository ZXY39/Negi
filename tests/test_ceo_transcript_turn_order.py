"""回合收尾行在转录里的物理顺序。

补充消息入队时就把 pending 用户行写进转录，而本轮收尾行要到轮末才写。不按回合归属
插入的话，物理顺序会变成 [提问, 排队补充, 答复]——界面重放、历史编辑与 Fork 读到的
都是错序，截断还会把排在后面的上一轮答复当成被删轮一起切掉。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage

# 先加载 websocket_ceo：heartbeat.session_service 经 `main` 包间接回到
# `g3ku.runtime.tool_jobs`，反过来先导入 heartbeat 会撞上该模块的半初始化状态。
from g3ku.runtime.api import websocket_ceo  # noqa: F401,E402
from g3ku.runtime.session_agent import RuntimeAgentSession
from g3ku.session.manager import SessionManager


class _CancelToken:
    def cancel(self, *, reason: str = "") -> None:
        _ = reason


class _HeartbeatController:
    def clear_session(self, session_id: str) -> None:
        _ = session_id


@pytest.fixture(autouse=True)
def _patch_web_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _noop_refresh(*, force: bool = False, reason: str = "") -> None:
        _ = force, reason

    monkeypatch.setattr("g3ku.shells.web.refresh_web_agent_runtime", _noop_refresh)


def _runtime_session(tmp_path, key: str, *, runner=None) -> RuntimeAgentSession:
    registered: dict[str, set[asyncio.Task]] = {}

    async def _cancel_session_tasks(session_key: str) -> int:
        tasks = list(registered.pop(str(session_key or "").strip(), set()))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    loop = SimpleNamespace(
        model="gpt-test",
        reasoning_effort=None,
        sessions=SessionManager(tmp_path),
        multi_agent_runner=runner,
        memory_manager=None,
        commit_service=None,
        prompt_trace=False,
        web_session_heartbeat=_HeartbeatController(),
        create_session_cancellation_token=lambda _key: _CancelToken(),
        release_session_cancellation_token=lambda _key, _token: None,
        cancel_session_tasks=_cancel_session_tasks,
        _register_active_task=lambda _key, _task: None,
        _use_rag_memory=lambda: False,
    )
    return RuntimeAgentSession(loop, session_key=key, channel="web", chat_id=key.rsplit(":", 1)[-1])


async def _persist_turn(session: RuntimeAgentSession, user_input: UserInputMessage, text: str) -> None:
    await session._persist_turn_transcript(
        user_input=user_input,
        user_text=str(user_input.content or ""),
        assistant_text=text,
        interaction_flow=[],
        internal_source=None,
        route_kind="",
        assistant_metadata=None,
    )


def _reload(tmp_path, key: str):
    return SessionManager(tmp_path).get_or_create(key)


@pytest.mark.asyncio
async def test_turn_reply_is_inserted_before_queued_user_rows(tmp_path) -> None:
    key = "web:turn-order-s1"
    session = _runtime_session(tmp_path, key)

    first = UserInputMessage(content="原始问题")
    session._configure_user_batch([first], batch_id="batch-1")
    session._last_prompt = first
    await session._persist_pending_user_messages(user_inputs=[first])

    await session.queue_follow_up_batch(
        [UserInputMessage(content="排队补充")],
        persist_transcript=True,
    )

    await _persist_turn(session, first, "最终答复")

    reloaded = _reload(tmp_path, key)
    assert [(message["role"], message["content"]) for message in reloaded.messages] == [
        ("user", "原始问题"),
        ("assistant", "最终答复"),
        ("user", "排队补充"),
    ]


@pytest.mark.asyncio
async def test_turn_reply_stays_appended_without_queued_rows(tmp_path) -> None:
    key = "web:turn-order-s2"
    session = _runtime_session(tmp_path, key)

    first = UserInputMessage(content="原始问题")
    session._configure_user_batch([first], batch_id="batch-1")
    session._last_prompt = first
    await session._persist_pending_user_messages(user_inputs=[first])

    await _persist_turn(session, first, "最终答复")

    reloaded = _reload(tmp_path, key)
    assert [(message["role"], message["content"]) for message in reloaded.messages] == [
        ("user", "原始问题"),
        ("assistant", "最终答复"),
    ]


class _WakeInterruptedThenReplyRunner:
    """无自身用户行的唤醒回合被排队补充打断，补充回合再给出最终答复。"""

    def __init__(self) -> None:
        self.calls = 0

    async def run_turn(self, *, user_input, session, on_progress):
        _ = user_input, on_progress
        self.calls += 1
        if self.calls == 1:
            await session.queue_follow_up_batch(
                [UserInputMessage(content="插话补充")],
                persist_transcript=True,
            )
            session._last_silent_reply = True
            session._last_silent_reason = "本轮在工具批次结束后由待发送补充接管，收尾交给下一轮"
            session._last_follow_up_interrupt = True
            return ""
        session._last_silent_reply = False
        session._last_follow_up_interrupt = False
        session._last_silent_reason = ""
        return "最终答复"


@pytest.mark.asyncio
async def test_anchorless_interrupted_row_stays_before_queued_follow_up(tmp_path) -> None:
    key = "web:turn-order-anchorless"
    session = _runtime_session(tmp_path, key, runner=_WakeInterruptedThenReplyRunner())

    await session.prompt(UserInputMessage(content="", metadata={}))
    first_rows = _reload(tmp_path, key).messages
    assert [row["role"] for row in first_rows] == ["assistant", "user"]
    assert dict(first_rows[0].get("metadata") or {}).get("follow_up_interrupt") is True
    turn_a = str(first_rows[0].get("turn_id") or "")
    turn_b = str((first_rows[1].get("metadata") or {}).get("_transcript_turn_id") or "")
    assert turn_a and turn_b

    queued = session.drain_queued_follow_up_messages()
    assert len(queued) == 1
    await session.prompt_batch(queued)

    reloaded = _reload(tmp_path, key)
    assert [
        (
            message["role"],
            message.get("turn_id") or (message.get("metadata") or {}).get("_transcript_turn_id"),
            message.get("content") or "",
        )
        for message in reloaded.messages
    ] == [
        ("assistant", turn_a, ""),
        ("user", turn_b, "插话补充"),
        ("assistant", turn_b, "最终答复"),
    ]
    snapshot = websocket_ceo._build_ceo_snapshot(
        reloaded.messages,
        session_id=key,
        frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": turn_a,
                "text": "",
                "created_at": "2026-12-15T08:56:27+08:00",
                "status": "completed",
                "tools": [{"tool_call_id": "call-1", "tool_name": "exec", "status": "success"}],
            }
        ],
    )
    assert [(item["role"], item.get("turn_id")) for item in snapshot] == [
        ("assistant", turn_a),
        ("user", turn_b),
        ("assistant", turn_b),
    ]
    assert snapshot[0].get("follow_up_interrupt") is True


@pytest.mark.asyncio
async def test_turn_reply_does_not_jump_over_preexisting_anchorless_row(tmp_path) -> None:
    key = "web:turn-order-anchor-guard"
    session = _runtime_session(tmp_path, key)
    persisted = session._loop.sessions.get_or_create(key)
    persisted.add_message(
        "user",
        "后续问题",
        metadata={"_transcript_turn_id": "t-user", "_transcript_state": "pending"},
    )
    persisted.add_message(
        "assistant",
        "",
        turn_id="t-wake",
        metadata={"silent_reply": True, "follow_up_interrupt": True},
    )
    session._loop.sessions.save(persisted)
    session._turn_transcript_start_anchor = ("t-user", len(persisted.messages))

    queued_input = UserInputMessage(content="后续问题", metadata={"_transcript_turn_id": "t-user"})
    await _persist_turn(session, queued_input, "最终答复")

    reloaded = _reload(tmp_path, key)
    assert [
        (message["role"], message.get("turn_id") or (message.get("metadata") or {}).get("_transcript_turn_id"))
        for message in reloaded.messages
    ] == [
        ("user", "t-user"),
        ("assistant", "t-wake"),
        ("assistant", "t-user"),
    ]
