"""回合收尾行在转录里的物理顺序。

补充消息入队时就把 pending 用户行写进转录，而本轮收尾行要到轮末才写。不按回合归属
插入的话，物理顺序会变成 [提问, 排队补充, 答复]——界面重放、历史编辑与 Fork 读到的
都是错序，截断还会把排在后面的上一轮答复当成被删轮一起切掉。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

# 先加载 websocket_ceo：heartbeat.session_service 经 `main` 包间接回到
# `g3ku.runtime.tool_jobs`，反过来先导入 heartbeat 会撞上该模块的半初始化状态。
from g3ku.runtime.api import websocket_ceo  # noqa: F401,E402

from g3ku.core.messages import UserInputMessage
from g3ku.runtime.session_agent import RuntimeAgentSession
from g3ku.session.manager import SessionManager


def _runtime_session(tmp_path, key: str) -> RuntimeAgentSession:
    loop = SimpleNamespace(
        model="gpt-test",
        reasoning_effort=None,
        sessions=SessionManager(tmp_path),
        multi_agent_runner=None,
        memory_manager=None,
        commit_service=None,
        prompt_trace=False,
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
