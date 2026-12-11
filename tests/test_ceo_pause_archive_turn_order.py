"""暂停归档行在转录里的物理顺序。

暂停时排队补充消息的用户行已经先落盘；归档行若直接 append，会排在排队行之后。
随后新轮收尾把回复插到「本轮最后一行之后」，又会把归档进一步挤到文件最末——
界面重放（刷新）看到的就是「已暂停」跑到了新轮回复下面。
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


def _reload(tmp_path, key: str):
    return SessionManager(tmp_path).get_or_create(key)


def _pause_snapshot(turn_id: str, user_text: str) -> dict:
    return {
        "status": "paused",
        "source": "user",
        "turn_id": turn_id,
        "user_message": {"content": user_text},
        "assistant_text": "",
        "frontdoor_turns": [],
        "inflight_tools": [],
    }


@pytest.mark.asyncio
async def test_pause_archive_row_sits_after_its_turn_before_queued_rows(tmp_path) -> None:
    key = "web:pause-order-s1"
    session = _runtime_session(tmp_path, key)

    first = UserInputMessage(content="原始问题")
    session._configure_user_batch([first], batch_id="batch-1")
    session._last_prompt = first
    await session._persist_pending_user_messages(user_inputs=[first])
    turn_id = session._ensure_user_turn_id(first)

    await session.queue_follow_up_batch(
        [UserInputMessage(content="排队补充")],
        persist_transcript=True,
    )

    session._set_paused_execution_context(_pause_snapshot(turn_id, "原始问题"))
    assert session._archive_paused_execution_context_rows() == "archived"

    reloaded = _reload(tmp_path, key)
    assert [(message["role"], message["content"]) for message in reloaded.messages] == [
        ("user", "原始问题"),
        ("assistant", "已暂停"),
        ("user", "排队补充"),
    ]


@pytest.mark.asyncio
async def test_pause_archive_stays_before_the_next_turn_reply(tmp_path) -> None:
    key = "web:pause-order-s2"
    session = _runtime_session(tmp_path, key)

    first = UserInputMessage(content="原始问题")
    session._configure_user_batch([first], batch_id="batch-1")
    session._last_prompt = first
    await session._persist_pending_user_messages(user_inputs=[first])
    turn_id = session._ensure_user_turn_id(first)

    queued = UserInputMessage(content="排队补充")
    await session.queue_follow_up_batch([queued], persist_transcript=True)

    session._set_paused_execution_context(_pause_snapshot(turn_id, "原始问题"))
    assert session._archive_paused_execution_context_rows() == "archived"

    # 暂停后接棒的新轮：沿用排队时已经落盘的 turn_id 收尾。
    session._configure_user_batch([queued], batch_id="batch-2")
    session._last_prompt = queued
    await session._persist_turn_transcript(
        user_input=queued,
        user_text="排队补充",
        assistant_text="新轮答复",
        interaction_flow=[],
        internal_source=None,
        route_kind="",
        assistant_metadata=None,
    )

    reloaded = _reload(tmp_path, key)
    assert [(message["role"], message["content"]) for message in reloaded.messages] == [
        ("user", "原始问题"),
        ("assistant", "已暂停"),
        ("user", "排队补充"),
        ("assistant", "新轮答复"),
    ]
