"""`reply_seq`：CEO 会话目录的单调回复序号。

未读判据从「可见转录行数 message_count 的差值」换成「服务端回复序号 reply_seq 的
差值」：每落盘一条可见回复 +1，用户消息 / 编辑 / 删除 / 压缩 / 暂停归档都不动。
本文件按计划切片逐段增长（S1 起步），每条用例只钉一个行为。
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from g3ku.core.events import AgentEvent
from g3ku.core.messages import UserInputMessage

# 先加载 websocket_ceo：heartbeat.session_service 经 `main` 包间接回到
# `g3ku.runtime.tool_jobs`，反过来先导入 heartbeat 会撞上该模块的半初始化状态。
from g3ku.runtime.api import websocket_ceo  # noqa: F401,E402

from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.runtime import ceo_catalog_publish, web_ceo_sessions
from g3ku.runtime.api import websocket_ceo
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


# -- S6：写盘即发布（没有 websocket 订阅者也要发目录补丁） --------------------


class _RecordingRegistry:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    def next_ceo_seq(self, _session_id: str) -> int:
        return 1

    def publish_global_ceo(self, envelope: dict) -> None:
        self.frames.append(dict(envelope))


@pytest.mark.asyncio
async def test_turn_persist_publishes_catalog_patch_without_any_socket(tmp_path, monkeypatch) -> None:
    key = "web:reply-seq-s6"
    manager = SessionManager(tmp_path)
    manager.save(manager.get_or_create(key))
    session = _runtime_session(tmp_path, key)

    registry = _RecordingRegistry()
    agent = SimpleNamespace(
        sessions=session._loop.sessions,
        main_task_service=SimpleNamespace(registry=registry),
    )
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)
    monkeypatch.setattr(
        ceo_catalog_publish,
        "_runtime_manager_for",
        lambda _agent: SimpleNamespace(get=lambda _key: None),
    )
    ceo_catalog_publish.register_ceo_catalog_publisher(agent)
    try:
        await _persist_turn(
            session,
            UserInputMessage(content="后台问一句", metadata={"_transcript_turn_id": "turn-s6"}),
            "后台答一句",
        )
    finally:
        ceo_catalog_publish.reset_ceo_catalog_publisher()

    patches = [frame for frame in registry.frames if frame.get("type") == "ceo.sessions.patch"]
    assert patches, "没有 websocket 订阅者时也必须发布目录补丁"
    assert patches[-1]["data"]["item"]["session_id"] == key
    assert patches[-1]["data"]["item"]["reply_seq"] == 1


def test_publish_without_registration_is_a_silent_noop() -> None:
    ceo_catalog_publish.reset_ceo_catalog_publisher()
    # 未注册（纯脚本 / 单测 / 非 web 进程）时不能抛，也不能尝试建 state store。
    ceo_catalog_publish.publish_ceo_session_patch("web:never-registered")


# -- S7：空正文收尾（纯工具轮 / 纯思考轮）也要更新目录 -----------------------


class _WsRegistry:
    def __init__(self) -> None:
        self._seq: dict[str, int] = {}
        self.global_published: list[dict] = []

    async def subscribe_ceo(self, session_id: str):
        _ = session_id
        return asyncio.Queue()

    async def subscribe_global_ceo(self):
        return asyncio.Queue()

    async def unsubscribe_ceo(self, session_id: str, queue) -> None:
        _ = session_id, queue

    async def unsubscribe_global_ceo(self, queue) -> None:
        _ = queue

    def next_ceo_seq(self, session_id: str) -> int:
        key = str(session_id or "")
        self._seq[key] = self._seq.get(key, 0) + 1
        return self._seq[key]

    def publish_ceo(self, session_id: str, envelope: dict) -> None:
        _ = session_id, envelope

    def publish_global_ceo(self, envelope: dict) -> None:
        self.global_published.append(dict(envelope))


class _WsTaskService:
    def __init__(self) -> None:
        self.registry = _WsRegistry()
        self.store = SimpleNamespace(mark_task_terminal_outbox_delivered=lambda *_a, **_k: None)
        self.tasks: dict[str, object] = {}
        self.node_details: dict[tuple[str, str], dict] = {}

    async def startup(self) -> None:
        return None

    def get_task(self, task_id: str):
        return self.tasks.get(str(task_id or "").strip())

    def get_node_detail_payload(self, task_id: str, node_id: str):
        return self.node_details.get((str(task_id or "").strip(), str(node_id or "").strip()))


class _EmptyMessageEndSession:
    """只发一帧空正文 message_end 的运行会话：不发 state_snapshot、不发 final。"""

    def __init__(self) -> None:
        self.state = SimpleNamespace(status="idle", is_running=False)
        self._listeners: set = set()
        self.finished = threading.Event()
        self._trace = {"stages": []}

    def subscribe(self, listener):
        self._listeners.add(listener)

        def _unsubscribe() -> None:
            self._listeners.discard(listener)

        return _unsubscribe

    def state_dict(self) -> dict:
        return {"status": self.state.status, "is_running": self.state.is_running}

    def inflight_turn_snapshot(self):
        return None

    def _frontdoor_execution_trace_summary_snapshot(self):
        return dict(self._trace)

    async def _emit(self, event_type: str, **payload) -> None:
        event = AgentEvent(type=event_type, timestamp="2026-12-10T00:00:00", payload=payload)
        for listener in list(self._listeners):
            result = listener(event)
            if hasattr(result, "__await__"):
                await result

    async def prompt(self, user_message) -> SimpleNamespace:
        _ = user_message
        self.state.status = "running"
        self.state.is_running = True
        # 纯工具轮：正文为空、非 silent；旧代码在这里 return，目录补丁整帧丢失。
        await self._emit("message_end", role="assistant", text="", source="user", turn_id="turn-empty")
        self.state.status = "completed"
        self.state.is_running = False
        self.finished.set()
        return SimpleNamespace(output="")


def _build_ws_app():
    app = FastAPI()
    app.include_router(websocket_ceo.router, prefix="/api")
    return app


def _mock_ws_workspace(monkeypatch, workspace: Path) -> None:
    monkeypatch.setattr(websocket_ceo, "workspace_path", lambda: workspace)
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: workspace)
    monkeypatch.setattr(
        web_ceo_sessions,
        "load_config",
        lambda: SimpleNamespace(workspace_path=str(workspace)),
    )


def test_empty_text_message_end_publishes_catalog_patch(tmp_path, monkeypatch) -> None:
    _mock_ws_workspace(monkeypatch, tmp_path)

    async def _ensure_services(_agent) -> None:
        return None

    monkeypatch.setattr(websocket_ceo, "ensure_web_runtime_services", _ensure_services)
    monkeypatch.setattr(
        websocket_ceo,
        "get_bootstrap_security_service",
        lambda: SimpleNamespace(is_unlocked=lambda: True),
    )
    # 隔离 relay 这一条车道：watcher 是另一条（state_snapshot 去重那组用例覆盖它），
    # 这里验证「没有 watcher 的年代」relay 自己也不能把空正文收尾的补丁吞掉。
    monkeypatch.setattr(websocket_ceo, "_ensure_ceo_catalog_watcher", lambda **_kwargs: None)

    session_id = "web:reply-seq-s7"
    live_session = _EmptyMessageEndSession()
    agent = SimpleNamespace(sessions=SessionManager(tmp_path), main_task_service=_WsTaskService())
    monkeypatch.setattr(websocket_ceo, "get_agent", lambda: agent)
    monkeypatch.setattr(
        websocket_ceo,
        "get_runtime_manager",
        lambda _agent=None: SimpleNamespace(
            get=lambda _key: live_session,
            get_or_create=lambda **_kwargs: live_session,
        ),
    )

    client = TestClient(_build_ws_app())
    with client.websocket_connect(f"/api/ws/ceo?session_id={session_id}") as ws:
        for _ in range(4):  # hello / ceo.sessions.snapshot / ceo.state / snapshot.ceo
            ws.receive_json()
        ws.send_json({"type": "client.user_message", "text": "只跑工具，不写正文"})
        assert live_session.finished.wait(10), "空正文 message_end 的回合必须跑完"

    patches = [
        frame
        for frame in agent.main_task_service.registry.global_published
        if frame.get("type") == "ceo.sessions.patch"
        and frame.get("data", {}).get("item", {}).get("session_id") == session_id
        # 发送输入那一刻会先发一帧 is_running=True 的补丁；这里只认退场时那一帧。
        and frame.get("data", {}).get("item", {}).get("is_running") is False
    ]
    assert patches, "空正文 message_end 之后也必须刷新会话目录（is_running=false）"


# -- S8：被补充消息接管收尾的那一轮不推进序号 --------------------------------


@pytest.mark.asyncio
async def test_follow_up_interrupt_turn_does_not_bump_reply_seq(tmp_path) -> None:
    key = "web:reply-seq-s8"
    session = _runtime_session(tmp_path, key)

    # 操作者自己的补充消息在工具批次边界接管了这一轮：落下来的是同一轮的半截正文。
    session._last_follow_up_interrupt = True
    await _persist_turn(
        session,
        UserInputMessage(content="被打断的那一轮", metadata={"_transcript_turn_id": "turn-s8-a"}),
        "半截正文",
    )
    reloaded = _reload(tmp_path, key)
    assert [row["role"] for row in reloaded.messages].count("assistant") == 1
    assert ceo_session_reply_seq(reloaded) == 0

    # 补充消息起的下一轮是真回复，照常 +1。
    session._last_follow_up_interrupt = False
    await _persist_turn(
        session,
        UserInputMessage(content="插话", metadata={"_transcript_turn_id": "turn-s8-b"}),
        "对插话的回答",
    )
    assert ceo_session_reply_seq(_reload(tmp_path, key)) == 1


