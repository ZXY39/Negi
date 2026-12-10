"""`reply_seq`：CEO 会话目录的单调回复序号。

未读判据从「可见转录行数 message_count 的差值」换成「服务端回复序号 reply_seq 的
差值」：每落盘一条可见回复 +1，用户消息 / 编辑 / 删除 / 压缩 / 暂停归档都不动。
本文件按计划切片逐段增长（S1 起步），每条用例只钉一个行为。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage

# 先加载 websocket_ceo：heartbeat.session_service 经 `main` 包间接回到
# `g3ku.runtime.tool_jobs`，反过来先导入 heartbeat 会撞上该模块的半初始化状态。
from g3ku.runtime.api import websocket_ceo  # noqa: F401,E402

from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.runtime.session_agent import RuntimeAgentSession
from g3ku.runtime.web_ceo_sessions import (
    build_session_summary,
    bump_ceo_session_reply_seq,
    ceo_session_reply_seq,
)
from g3ku.session.manager import SessionManager


def _summary(metadata: dict | None = None) -> dict:
    session = SimpleNamespace(
        key="web:reply-seq-s1",
        metadata=dict(metadata or {}),
        messages=[],
        created_at=None,
    )
    return build_session_summary(session, is_active=False)


# -- S1：目录条目带序号 ------------------------------------------------------


def test_catalog_item_carries_reply_seq() -> None:
    assert _summary({"reply_seq": 7})["reply_seq"] == 7
    assert _summary({})["reply_seq"] == 0
    # 落盘的旧值可能是字符串；目录里必须是 int，前端才能直接比大小。
    assert _summary({"reply_seq": "9"})["reply_seq"] == 9


# -- S2：bump 单调且可持久化 -------------------------------------------------


def test_bump_is_monotonic_and_survives_save(tmp_path) -> None:
    manager = SessionManager(tmp_path)
    session = manager.get_or_create("web:reply-seq-s2")

    assert bump_ceo_session_reply_seq(session) == 1
    assert bump_ceo_session_reply_seq(session) == 2
    manager.save(session)

    reloaded = SessionManager(tmp_path).get_or_create("web:reply-seq-s2")
    assert ceo_session_reply_seq(reloaded) == 2


# -- S3：回合落盘推进序号（含覆盖写），暂停归档不推进 -------------------------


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
    # 每次都新建 manager：同一个实例会命中内存缓存，读不到磁盘上的新 metadata。
    return SessionManager(tmp_path).get_or_create(key)


@pytest.mark.asyncio
async def test_turn_persist_bumps_reply_seq_and_pause_archive_does_not(tmp_path) -> None:
    key = "web:reply-seq-s3"
    manager = SessionManager(tmp_path)

    # 暂停归档行是同一回合的半截正文，不是「一条回复」：先落归档 → 序号仍是 0。
    persisted = manager.get_or_create(key)
    persisted.messages.append(
        {
            "role": "assistant",
            "content": "半截正文",
            "turn_id": "turn-s3-a",
            "status": "paused",
            "metadata": {"source": "manual_pause_archive", "archived_paused_turn": True},
        }
    )
    manager.save(persisted)
    assert ceo_session_reply_seq(_reload(tmp_path, key)) == 0

    # 归档行先落盘、再建运行时会话：RuntimeAgentSession 构造时就会 get_or_create
    # 缓存会话对象，先建后写会让它拿着空会话，覆盖分支根本走不到。
    session = _runtime_session(tmp_path, key)

    # 同一回合续跑完成：最终正文覆盖归档行，同样算一条新回复。
    await _persist_turn(
        session,
        UserInputMessage(content="继续", metadata={"_transcript_turn_id": "turn-s3-a"}),
        "最终正文",
    )
    reloaded = _reload(tmp_path, key)
    assert ceo_session_reply_seq(reloaded) == 1
    assistant_rows = [row for row in reloaded.messages if row.get("role") == "assistant"]
    assert len(assistant_rows) == 1, "覆盖写必须就地替换归档行，不能另起一行"
    assert assistant_rows[0]["content"] == "最终正文"

    # 普通新回合（另起一行）再 +1。
    await _persist_turn(
        session,
        UserInputMessage(content="再来一条", metadata={"_transcript_turn_id": "turn-s3-b"}),
        "第二条回复",
    )
    assert ceo_session_reply_seq(_reload(tmp_path, key)) == 2


# -- S4：用户消息不推进 ------------------------------------------------------


@pytest.mark.asyncio
async def test_user_message_persist_does_not_bump_reply_seq(tmp_path) -> None:
    key = "web:reply-seq-s4"
    persisted = SessionManager(tmp_path).get_or_create(key)
    for _ in range(3):
        bump_ceo_session_reply_seq(persisted)
    SessionManager(tmp_path).save(persisted)
    session = _runtime_session(tmp_path, key)

    await session._persist_pending_user_messages(
        user_inputs=[UserInputMessage(content="用户自己发的一句")]
    )

    reloaded = _reload(tmp_path, key)
    assert [row["role"] for row in reloaded.messages].count("user") == 1
    assert ceo_session_reply_seq(reloaded) == 3


# -- S5：心跳写入推进序号（覆盖写只在正文变化时 +1） --------------------------


def _heartbeat_service(tmp_path, key: str) -> WebSessionHeartbeatService:
    manager = SessionManager(tmp_path)
    persisted = manager.get_or_create(key)
    manager.save(persisted)
    return WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(tool_execution_manager=None),
        runtime_manager=SimpleNamespace(get=lambda _key: None),
        main_task_service=SimpleNamespace(store=None, registry=None),
        session_manager=SessionManager(tmp_path),
    )


def _persist_heartbeat_reply(service, key: str, *, text: str, turn_id: str) -> None:
    service._persist_assistant_reply(
        key,
        text=text,
        task_ids=[],
        reason="测试心跳",
        turn_id=turn_id,
    )


def test_heartbeat_write_bumps_reply_seq_only_when_text_changes(tmp_path) -> None:
    key = "web:reply-seq-s5"
    service = _heartbeat_service(tmp_path, key)

    # 新建一条心跳回复 → +1。
    _persist_heartbeat_reply(service, key, text="第一条心跳结论", turn_id="hb-s5-1")
    assert ceo_session_reply_seq(_reload(tmp_path, key)) == 1

    # 同 turn 同正文覆盖：只是重写同一行，不是一条新回复。
    _persist_heartbeat_reply(service, key, text="第一条心跳结论", turn_id="hb-s5-1")
    assert ceo_session_reply_seq(_reload(tmp_path, key)) == 1

    # 同 turn 正文真变了（修复轮）：覆盖写也算一条新回复。
    _persist_heartbeat_reply(service, key, text="修正后的心跳结论", turn_id="hb-s5-1")
    assert ceo_session_reply_seq(_reload(tmp_path, key)) == 2


