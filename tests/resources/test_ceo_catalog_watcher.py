"""会话目录 watcher：没有浏览器 relay 时，回合收尾仍要发布 ceo.sessions.patch。

实盘症状：切走一个正在跑的会话后，它跑完仍一直呼吸（`is_running` 停在 true），
也没有未读角标；只有点回该会话（重连握手重建目录）才恢复。原因是目录补丁原先
只从 websocket relay 发布，切走即 unsubscribe，后台回合的 message_end /
state_snapshot 没有订阅者，事件被 `_emit` 直接丢弃。

这组测试不跑真 websocket，直接锁 watcher 的行为：只挂 watcher、不挂 relay，
也必须能在 message_end 发布 is_running=false，并在 running 位翻转时发布一次。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from g3ku.runtime.api import websocket_ceo
from g3ku.runtime.web_ceo_sessions import WebCeoStateStore
from g3ku.session.manager import SessionManager


class _FakeSession:
    def __init__(self) -> None:
        self.listeners = []

    def subscribe(self, listener):
        self.listeners.append(listener)
        return lambda: None


def _reset_watchers() -> None:
    websocket_ceo._catalog_watchers.clear()
    websocket_ceo._catalog_last_running.clear()
    dirty = getattr(websocket_ceo, "_catalog_dirty", None)
    if isinstance(dirty, dict):
        dirty.clear()


def _install(monkeypatch, session: _FakeSession):
    calls: list[dict] = []
    monkeypatch.setattr(
        websocket_ceo,
        "_publish_ceo_session_patch",
        lambda **kwargs: calls.append(kwargs),
    )
    monkeypatch.setattr(
        websocket_ceo,
        "_session_is_running",
        lambda _manager, _key: False,
    )
    websocket_ceo._ensure_ceo_catalog_watcher(
        agent=object(),
        transcript_store=object(),
        runtime_manager=object(),
        state_store=object(),
        session=session,
        session_id="web:catalog-watcher",
    )
    return calls


def _emit(session: _FakeSession, event_type: str, payload: dict | None = None) -> None:
    async def run() -> None:
        await session.listeners[0](SimpleNamespace(type=event_type, payload=payload or {}))

    asyncio.run(run())


def test_message_end_publishes_without_any_relay_subscriber(monkeypatch):
    _reset_watchers()
    session = _FakeSession()
    calls = _install(monkeypatch, session)

    assert len(session.listeners) == 1, "watcher 应挂且只挂一次"
    _emit(session, "message_end")

    assert len(calls) == 1
    assert calls[0]["session_id"] == "web:catalog-watcher"
    assert calls[0]["is_running"] is False, "回合落盘必须把 is_running 广播成 false"


def test_watcher_is_attached_once_per_session(monkeypatch):
    _reset_watchers()
    session = _FakeSession()
    _install(monkeypatch, session)
    websocket_ceo._ensure_ceo_catalog_watcher(
        agent=object(),
        transcript_store=object(),
        runtime_manager=object(),
        state_store=object(),
        session=session,
        session_id="web:catalog-watcher",
    )
    assert len(session.listeners) == 1, "重复连接不得叠出多条常驻监听"


def test_state_snapshot_publishes_only_when_running_bit_flips(monkeypatch):
    _reset_watchers()
    session = _FakeSession()
    calls = _install(monkeypatch, session)

    _emit(session, "state_snapshot", {"state": {"is_running": True}})
    _emit(session, "state_snapshot", {"state": {"is_running": True}})
    _emit(session, "state_snapshot", {"state": {"is_running": False}})

    assert [call["is_running"] for call in calls] == [True, False]


def test_message_end_dirties_the_next_snapshot_even_when_running_bit_is_unchanged(monkeypatch):
    """message_end 与转录落盘的先后不保证：紧随的同 running 位快照必须再发一帧。

    旧去重只看 running 位，收尾快照与上次发布同为 True 时整帧 skip，目录就停在
    「差一条」上；message_end 置 dirty 后，那帧快照才能把落盘后的 reply_seq /
    message_count 补出去。
    """
    _reset_watchers()
    session = _FakeSession()
    calls = _install(monkeypatch, session)

    _emit(session, "state_snapshot", {"state": {"is_running": True}})
    _emit(session, "message_end")
    _emit(session, "state_snapshot", {"state": {"is_running": True}})
    assert len(calls) == 3, "message_end 之后同 running 位的快照仍要补一帧"

    # dirty 只补一帧：再来的同 running 位快照回到去重语义。
    _emit(session, "state_snapshot", {"state": {"is_running": True}})
    assert len(calls) == 3


class _RecordingRegistry:
    def __init__(self) -> None:
        self.frames = []

    def next_ceo_seq(self, _session_id):  # noqa: ANN001 - test double
        return 1

    def publish_global_ceo(self, payload):  # noqa: ANN001 - test double
        self.frames.append(payload)


def test_emitted_turn_end_reaches_global_catalog_without_relay(tmp_path, monkeypatch):
    """真实 emitter 链路：没有 WS 订阅者时，message_end 也必须广播目录补丁。"""
    _reset_watchers()
    store = SessionManager(tmp_path)
    session = store.get_or_create("web:catalog-e2e")
    session.messages.append({"role": "user", "content": "写一条"})
    session.messages.append({"role": "assistant", "content": "写好了"})
    store.save(session)

    state_store = WebCeoStateStore(tmp_path)
    state_store.set_active_session_id("web:catalog-e2e")
    registry = _RecordingRegistry()
    agent = SimpleNamespace(
        sessions=store,
        main_task_service=SimpleNamespace(registry=registry),
    )
    runtime_session = SimpleNamespace(
        state=SimpleNamespace(is_running=False, status="completed"),
    )
    runtime_manager = SimpleNamespace(get=lambda _key: runtime_session)

    from g3ku.runtime.session_agent import RuntimeAgentSession  # noqa: F401 - 确认真实运行时模块可加载

    emitted: list = []

    class _Emitter:
        def __init__(self) -> None:
            self._listeners = [emitted.append]

        def subscribe(self, listener):
            self._listeners.append(listener)
            return lambda: self._listeners.remove(listener)

        async def emit(self, event_type: str, payload: dict):
            event = SimpleNamespace(type=event_type, payload=payload)
            for listener in list(self._listeners):
                result = listener(event)
                if hasattr(result, "__await__"):
                    await result
            return event

    emitter = _Emitter()
    websocket_ceo._ensure_ceo_catalog_watcher(
        agent=agent,
        transcript_store=store,
        runtime_manager=runtime_manager,
        state_store=state_store,
        session=emitter,
        session_id="web:catalog-e2e",
    )

    asyncio.run(emitter.emit("message_end", {}))

    patches = [frame for frame in registry.frames if frame.get("type") == "ceo.sessions.patch"]
    assert patches, "没有 WS 订阅者时也必须发布目录补丁"
    item = patches[-1]["data"]["item"]
    assert item["session_id"] == "web:catalog-e2e"
    assert item["is_running"] is False
    assert item["message_count"] == 2
    assert RuntimeAgentSession  # import 只用于确认真实运行时模块可加载

