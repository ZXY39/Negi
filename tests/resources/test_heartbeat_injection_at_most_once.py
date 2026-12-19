"""心跳事件经通知节注入、且只注入一次。

新契约：心跳不再起内部回合。事件由前门每跳装配成独立的事件束行
（`notice_bridge.pending_events` → `skill_roster_notice.deliver_notice_and_bundle`），
那一行真正装配出来之后才 `notice_bridge.mark_consumed` 销账；心跳自己只保留"会话空闲时起一个
空正文普通回合"的能力。"已注入"去重键存在通知台账
（`heartbeat_event_keys_delivered`），随连续性侧车落盘，重启不重投。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage
from g3ku.heartbeat import notice_bridge
from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.runtime import skill_roster_notice
from g3ku.runtime.session_agent import RuntimeAgentSession
from main.protocol import now_iso

KEY = "ext:qq-official-1903529517:f8a8001865631301"
SCOPE = skill_roster_notice.session_scope_key(KEY)


@pytest.fixture(autouse=True)
def _isolated_notice_ledgers():
    """通知台账与桥接回调都是进程级单例，用例之间必须从空开始。"""
    skill_roster_notice.clear_skill_roster_notice_stores()
    notice_bridge.clear()
    yield
    notice_bridge.clear()
    skill_roster_notice.clear_skill_roster_notice_stores()


class _FakeStore:
    def __init__(self) -> None:
        self.terminal_acks: list[str] = []
        self.stall_acks: list[str] = []
        self.frontdoor_marks: list[str] = []
        self.node_marks: list[int] = []
        self.shutdown_marks: list[tuple[str, str]] = []

    def mark_task_terminal_outbox_delivered(self, dedupe_key: str, *, delivered_at: str) -> None:
        _ = delivered_at
        key = str(dedupe_key)
        if key not in self.terminal_acks:
            self.terminal_acks.append(key)

    def mark_task_stall_outbox_delivered(self, dedupe_key: str, *, delivered_at: str) -> None:
        _ = delivered_at
        key = str(dedupe_key)
        if key not in self.stall_acks:
            self.stall_acks.append(key)

    def mark_frontdoor_node_message_consumed(self, message_id: str, *, consumed_at: str) -> None:
        _ = consumed_at
        self.frontdoor_marks.append(str(message_id))

    def mark_task_node_pause_delivered(self, pause_id: int) -> None:
        self.node_marks.append(int(pause_id))

    def mark_shutdown_pause_entry_consumed(self, *, kind: str, ref_id: str) -> bool:
        self.shutdown_marks.append((str(kind), str(ref_id)))
        return True


class _FakeRegistry:
    def __init__(self) -> None:
        self.published: list[tuple[str, str, dict]] = []

    def next_ceo_seq(self, session_id: str) -> int:
        _ = session_id
        return len(self.published) + 1

    def publish_ceo(self, session_id: str, envelope: dict) -> None:
        self.published.append((str(session_id), str(envelope.get("type") or ""), dict(envelope)))


class _FakePersistedSession:
    def __init__(self) -> None:
        self.metadata: dict = {}
        self.messages: list[dict] = []
        self.updated_at = ""

    def add_message(self, role: str, content: str, **kwargs) -> dict:
        message = {"role": role, "content": content, **kwargs}
        self.messages.append(message)
        return message

    def save(self) -> None:
        return None


class _FakeSessionManager:
    def __init__(self, session: _FakePersistedSession, path: Path) -> None:
        self._session = session
        self._path = path
        self.saves = 0

    def get_path(self, session_id: str) -> Path:
        _ = session_id
        return self._path

    def get_or_create(self, session_id: str) -> _FakePersistedSession:
        _ = session_id
        return self._session

    def save(self, session) -> None:
        _ = session
        self.saves += 1


class _FakeRuntimeManager:
    def __init__(self, session) -> None:
        self._session = session

    def get(self, session_id):
        _ = session_id
        return self._session

    def get_or_create(self, **kwargs):
        _ = kwargs
        return self._session


class _FrontdoorTurnSession:
    """普通回合替身：`prompt` 里照前门那处唯一装配点做通知节装配 + 销账。

    `assemble=False` 模拟"回合没走到装配"（模型链在请求体成型前就失败）。
    """

    def __init__(
        self,
        *,
        output: str = "",
        is_silent_reply: bool = False,
        assemble: bool = True,
        fail_after_assembly: bool = False,
        state: SimpleNamespace | None = None,
        inbound_hold: str = "",
    ) -> None:
        self.state = state or SimpleNamespace(status="idle", is_running=False)
        self.prompts: list[UserInputMessage] = []
        self.persist_transcript_flags: list[bool] = []
        self.notice_messages: list[dict] = []
        self._output = output
        self._is_silent_reply = is_silent_reply
        self._assemble = assemble
        self._fail_after_assembly = fail_after_assembly
        self._inbound_hold = inbound_hold

    def frontdoor_inbound_hold(self) -> str:
        return self._inbound_hold

    def subscribe(self, relay) -> object:
        _ = relay
        return lambda: None

    async def prompt(self, user_input, *, persist_transcript: bool = True) -> SimpleNamespace:
        self.prompts.append(user_input)
        self.persist_transcript_flags.append(bool(persist_transcript))
        if self._assemble:
            payload = notice_bridge.pending_events(KEY)
            if payload is not None:
                notice_message, _delivered, bundle_message = (
                    skill_roster_notice.deliver_notice_and_bundle(
                        SCOPE,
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
        if self._fail_after_assembly:
            raise RuntimeError("model chain failed after injection")
        return SimpleNamespace(output=self._output, is_silent_reply=self._is_silent_reply)


def _build_service(
    tmp_path: Path,
    session,
    persisted: _FakePersistedSession,
    store: _FakeStore,
    *,
    registry: _FakeRegistry | None = None,
    reply_notifier=None,
) -> WebSessionHeartbeatService:
    path = tmp_path / "session.jsonl"
    path.write_text("", encoding="utf-8")
    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(),
        runtime_manager=_FakeRuntimeManager(session),
        main_task_service=SimpleNamespace(registry=registry, store=store),
        session_manager=_FakeSessionManager(persisted, path),
        reply_notifier=reply_notifier,
    )
    service._started = True
    notice_bridge.register(
        pending_reader=service.heartbeat_notice_payload,
        consumed_sink=service.heartbeat_notice_consumed,
    )
    return service


def _enqueue(service: WebSessionHeartbeatService, *, reason: str, dedupe_key: str, payload: dict):
    event = service._events.enqueue(
        session_id=KEY,
        source="test",
        reason=reason,
        dedupe_key=dedupe_key,
        payload=payload,
    )
    assert event is not None
    return event


def _delivered_keys() -> list[str]:
    return list(
        skill_roster_notice.notice_context_for(SCOPE).get("heartbeat_event_keys_delivered") or []
    )


TERMINAL_KEY = "task-terminal:task:x:success:2026-11-01T17:03:47+08:00"
TERMINAL_PAYLOAD = {"task_id": "task:x", "status": "success", "brief": "done"}


async def test_wake_starts_an_empty_ordinary_turn_and_injects_events_as_a_notice_section(
    tmp_path: Path,
) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    registry = _FakeRegistry()
    session = _FrontdoorTurnSession(output="")
    service = _build_service(tmp_path, session, persisted, store, registry=registry)
    event = _enqueue(
        service,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )

    assert await service._run_session(KEY) is None

    # 唤醒起的是空正文普通回合：事件正文不在 prompt 里，由通知节带进请求体。
    assert len(session.prompts) == 1
    wake_input = session.prompts[0]
    assert isinstance(wake_input, UserInputMessage)
    assert wake_input.content == ""
    assert session.persist_transcript_flags == [True]
    assert "heartbeat_internal" not in dict(wake_input.metadata or {})
    assert "heartbeat_event_dedupe_keys" not in dict(wake_input.metadata or {})

    assert len(session.notice_messages) == 1
    notice = session.notice_messages[0]
    assert str(notice.get("role") or "") == "user"
    content = str(notice.get("content") or "")
    assert content.startswith(skill_roster_notice.RUNTIME_NOTICE_MARKER)
    assert "task:x" in content
    assert "以下是后台事件，不是用户输入" in content

    # 装配成功即销账：队列、outbox、台账一次到位。
    assert service._events.peek_ready(KEY) == []
    assert store.terminal_acks == [event.dedupe_key]
    assert _delivered_keys() == [event.dedupe_key]
    # 唤醒层不再自己发帧：助手行与 final 帧由普通回合收尾落。
    assert registry.published == []


async def test_model_failure_after_injection_does_not_redeliver(tmp_path: Path) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession(fail_after_assembly=True)
    service = _build_service(tmp_path, session, persisted, store)
    event = _enqueue(
        service,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )

    assert await service._run_session(KEY) is None

    assert len(session.prompts) == 1
    assert len(session.notice_messages) == 1
    # 事件已被装配带走：模型失败不回到注入点重投，也不进退避计数。
    assert service._events.peek_ready(KEY) == []
    assert service._events.enqueue(
        session_id=KEY,
        source="test",
        reason="task_terminal",
        dedupe_key=event.dedupe_key,
        payload=event.payload,
    ) is None
    assert store.terminal_acks == [event.dedupe_key]
    assert _delivered_keys() == [event.dedupe_key]
    assert service._non_node_error_failure_streaks == {}

    # 同一事件不会再有第二回合。
    assert await service._run_session(KEY) is None
    assert len(session.prompts) == 1
    assert len(session.notice_messages) == 1


async def test_failure_before_delivery_backs_off_only_the_still_queued_events(
    tmp_path: Path,
) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession(assemble=False, fail_after_assembly=True)
    service = _build_service(tmp_path, session, persisted, store)
    _enqueue(
        service,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )

    delay = await service._run_session(KEY)

    # 事件没进上下文：留在队列、源表不销账，按非 node_error 有界退避重投。
    assert delay == 60.0
    assert len(session.prompts) == 1
    assert session.notice_messages == []
    assert service._events.peek_ready(KEY) != []
    assert store.terminal_acks == []
    assert _delivered_keys() == []
    assert service._non_node_error_failure_streaks[(KEY, ("task_terminal",))] == 1


async def test_node_error_failure_before_delivery_keeps_the_node_backoff(tmp_path: Path) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession(assemble=False, fail_after_assembly=True)
    service = _build_service(tmp_path, session, persisted, store)
    _enqueue(
        service,
        reason="task_node_error",
        dedupe_key="node-error:task:x:node:n:34",
        payload={
            "task_id": "task:x",
            "node_id": "node:n",
            "node_title": "node n",
            "pause_row_id": 34,
            "error_text": "boom",
        },
    )

    delay = await service._run_session(KEY)

    # node_error 不出队：按 node 持久计数 + 退避，源表 pause 行不销账。
    assert delay == 60.0
    assert service._events.peek_ready(KEY) != []
    assert store.node_marks == []
    assert _delivered_keys() == []


async def test_node_error_injection_success_does_not_retry_or_escalate(tmp_path: Path) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    registry = _FakeRegistry()
    session = _FrontdoorTurnSession(fail_after_assembly=True)
    service = _build_service(tmp_path, session, persisted, store, registry=registry)
    event = _enqueue(
        service,
        reason="task_node_error",
        dedupe_key="node-error:task:x:node:n:34",
        payload={
            "task_id": "task:x",
            "node_id": "node:n",
            "node_title": "node n",
            "pause_row_id": 34,
            "error_text": "boom",
        },
    )

    await service._run_session(KEY)

    assert len(session.prompts) == 1
    assert store.node_marks == [34]
    assert service._events.peek_ready(KEY) == []
    assert service._task_node_error_failure_streaks == {}
    assert service._non_node_error_failure_streaks == {}
    assert _delivered_keys() == [event.dedupe_key]
    # 升级通知只在"没投出去却连续失败"时由运行时兜底发；已注入后不再发。
    assert registry.published == []


@pytest.mark.parametrize(
    ("state", "inbound_hold"),
    [
        (SimpleNamespace(status="idle", is_running=True), ""),
        (SimpleNamespace(status="running", is_running=False), ""),
        (SimpleNamespace(status="idle", is_running=False), "manual_compression"),
    ],
)
async def test_busy_session_keeps_events_for_the_next_hop(
    tmp_path: Path,
    state: SimpleNamespace,
    inbound_hold: str,
) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession(state=state, inbound_hold=inbound_hold)
    service = _build_service(tmp_path, session, persisted, store)
    _enqueue(
        service,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )

    delay = await service._run_session(KEY)

    # 会话在跑就不起回合：事件留队列，由这一回合的下一跳通知装配带走。
    assert session.prompts == []
    assert service._events.peek_ready(KEY) != []
    assert store.terminal_acks == []
    assert _delivered_keys() == []
    assert delay == 1.0


async def test_already_delivered_key_is_silently_consumed_without_a_model_turn(
    tmp_path: Path,
) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession()
    service = _build_service(tmp_path, session, persisted, store)
    skill_roster_notice.set_notice_context(
        SCOPE,
        {"heartbeat_event_keys_delivered": ["frontdoor-node-message:m1"]},
    )
    _enqueue(
        service,
        reason="frontdoor_node_message",
        dedupe_key="frontdoor-node-message:m1",
        payload={"message_id": "m1"},
    )

    assert await service._run_session(KEY) is None

    # 已注入过的去重键在这里静默销账，不进上下文第二次，也不跑模型。
    assert session.prompts == []
    assert service._events.peek_ready(KEY) == []
    assert store.frontdoor_marks == ["m1"]


async def test_restored_notice_ledger_does_not_redeliver_after_a_restart(tmp_path: Path) -> None:
    """台账随连续性侧车落盘：进程内表清空、只把侧车载荷灌回来，同一事件也不重投。"""
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession()
    service = _build_service(tmp_path, session, persisted, store)
    _enqueue(
        service,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )
    await service._run_session(KEY)
    assert _delivered_keys() == [TERMINAL_KEY]

    sidecar_payload = skill_roster_notice.notice_context_for(SCOPE)
    skill_roster_notice.clear_skill_roster_notice_stores()
    skill_roster_notice.set_notice_context(SCOPE, sidecar_payload)

    # 新进程：事件队列是空的，源表重放把同一个去重键再入队一次。
    restarted_store = _FakeStore()
    restarted_session = _FrontdoorTurnSession()
    restarted = _build_service(tmp_path, restarted_session, persisted, restarted_store)
    _enqueue(
        restarted,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )

    assert await restarted._run_session(KEY) is None

    assert restarted_session.prompts == []
    assert restarted_session.notice_messages == []
    assert restarted._events.peek_ready(KEY) == []
    # 源表照样销账（否则 outbox 会一直重放同一条）。
    assert restarted_store.terminal_acks == [TERMINAL_KEY]


async def test_previous_shutdown_cycle_bundle_does_not_swallow_the_next_wake(
    tmp_path: Path,
) -> None:
    """shutdown_resume 的去重键按台账行分期：上一轮已注入的束不能让本轮唤醒静默作废。

    实盘 2026-12-08：会话在 11-08 已被关机唤醒过一次，转录里留着恒定键
    `shutdown-resume:<key>` 的事件束；再次重启时注入前查重把新事件当成"已注入"，
    直接消费台账行、不跑模型，会话停在「已暂停」。台账只按去重键认，新周期必须照常起回合。
    """
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession()
    service = _build_service(tmp_path, session, persisted, store)
    skill_roster_notice.set_notice_context(
        SCOPE,
        {"heartbeat_event_keys_delivered": [f"shutdown-resume:{KEY}:2026-11-08T22:52:16+08:00"]},
    )
    _enqueue(
        service,
        reason="shutdown_resume",
        dedupe_key=f"shutdown-resume:{KEY}:2026-12-08T00:38:55+08:00",
        payload={"session_id": KEY, "event_reason": "shutdown_resume"},
    )

    await service._run_session(KEY)

    assert len(session.prompts) == 1
    assert len(session.notice_messages) == 1
    assert service._events.peek_ready(KEY) == []
    assert store.shutdown_marks == [("session", KEY)]
    assert _delivered_keys() == [
        f"shutdown-resume:{KEY}:2026-11-08T22:52:16+08:00",
        f"shutdown-resume:{KEY}:2026-12-08T00:38:55+08:00",
    ]


async def test_shutdown_resume_ledger_survives_interrupted_wake_and_retries(
    tmp_path: Path,
) -> None:
    """续跑唤醒被模型失败/进程重启截断时台账不销账，同周期重放不被去重键吞掉。"""
    persisted = _FakePersistedSession()
    store = _FakeStore()
    key = f"shutdown-resume:{KEY}:2026-12-15T09:23:51+08:00"
    payload = {"session_id": KEY, "event_reason": "shutdown_resume"}

    failed_session = _FrontdoorTurnSession(fail_after_assembly=True)
    service = _build_service(tmp_path, failed_session, persisted, store)
    _enqueue(service, reason="shutdown_resume", dedupe_key=key, payload=payload)

    assert await service._run_session(KEY) is None

    assert len(failed_session.prompts) == 1
    assert len(failed_session.notice_messages) == 1
    assert service._events.peek_ready(KEY) == []
    # 事件文本虽然进了请求体，但回合没收尾：台账必须留着。
    assert store.shutdown_marks == []
    assert _delivered_keys() == [key]

    retry_session = _FrontdoorTurnSession(output="已继续完成被中断的任务")
    restarted = _build_service(tmp_path, retry_session, persisted, store)
    _enqueue(restarted, reason="shutdown_resume", dedupe_key=key, payload=payload)

    assert await restarted._run_session(KEY) is None

    assert len(retry_session.prompts) == 1
    assert len(retry_session.notice_messages) == 1
    assert store.shutdown_marks == [("session", KEY)]


async def test_cancelled_shutdown_resume_wake_keeps_ledger(tmp_path: Path) -> None:
    """续跑唤醒被 CancelledError（进程关停）截断时不销账，下次启动可再续。"""

    class _CancelledWakeSession(_FrontdoorTurnSession):
        async def prompt(self, user_input, *, persist_transcript: bool = True) -> SimpleNamespace:
            await super().prompt(user_input, persist_transcript=persist_transcript)
            raise asyncio.CancelledError()

    persisted = _FakePersistedSession()
    store = _FakeStore()
    service = _build_service(tmp_path, _CancelledWakeSession(), persisted, store)
    _enqueue(
        service,
        reason="shutdown_resume",
        dedupe_key=f"shutdown-resume:{KEY}:2026-12-15T09:23:51+08:00",
        payload={"session_id": KEY, "event_reason": "shutdown_resume"},
    )

    with pytest.raises(asyncio.CancelledError):
        await service._run_session(KEY)

    assert store.shutdown_marks == []
    assert service._events.peek_ready(KEY) == []


async def test_shutdown_resume_without_paused_archive_retires_ledger_without_wake(
    tmp_path: Path,
) -> None:
    """转录尾部已无暂停归档行时，不再起空唤醒回合，直接退役台账并销事件。"""

    class _NoResumableTargetSession(_FrontdoorTurnSession):
        @staticmethod
        def _find_resumable_paused_archive_turn_id(_persisted) -> str:
            return ""

    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _NoResumableTargetSession()
    service = _build_service(tmp_path, session, persisted, store)
    _enqueue(
        service,
        reason="shutdown_resume",
        dedupe_key=f"shutdown-resume:{KEY}:2026-12-15T09:23:51+08:00",
        payload={"session_id": KEY, "event_reason": "shutdown_resume"},
    )

    assert await service._run_session(KEY) is None

    assert session.prompts == []
    assert session.notice_messages == []
    assert service._events.peek_ready(KEY) == []
    assert store.shutdown_marks == [("session", KEY)]


async def test_silent_turn_neither_notifies_the_channel_nor_publishes_an_ack(
    tmp_path: Path,
) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    registry = _FakeRegistry()
    notified: list[tuple[str, str]] = []

    async def _notifier(session_id: str, text: str) -> None:
        notified.append((str(session_id), str(text)))

    session = _FrontdoorTurnSession(output="", is_silent_reply=True)
    service = _build_service(
        tmp_path, session, persisted, store, registry=registry, reply_notifier=_notifier
    )
    _enqueue(
        service,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )

    assert await service._run_session(KEY) is None

    # 静默回合不推渠道、不补机器 ACK、也不起修复轮。
    assert notified == []
    assert registry.published == []
    assert len(session.prompts) == 1


async def test_visible_turn_notifies_the_channel_without_publishing_heartbeat_frames(
    tmp_path: Path,
) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    registry = _FakeRegistry()
    notified: list[tuple[str, str]] = []

    async def _notifier(session_id: str, text: str) -> None:
        notified.append((str(session_id), str(text)))

    session = _FrontdoorTurnSession(output="任务已完成")
    service = _build_service(
        tmp_path, session, persisted, store, registry=registry, reply_notifier=_notifier
    )
    _enqueue(
        service,
        reason="task_terminal",
        dedupe_key=TERMINAL_KEY,
        payload=TERMINAL_PAYLOAD,
    )

    assert await service._run_session(KEY) is None

    # 唤醒回合没有入站方在等回复：这里只补渠道投递；助手行/角标/目录补丁归普通回合。
    assert notified == [(KEY, "任务已完成")]
    assert registry.published == []
    assert persisted.messages == []


async def test_delivery_failure_bundle_has_no_machine_gate(tmp_path: Path) -> None:
    """纯 delivery_failure 束不再被机器闸门挡掉渠道回复，由模型自己 silent 收尾。"""
    persisted = _FakePersistedSession()
    store = _FakeStore()
    registry = _FakeRegistry()
    notified: list[tuple[str, str]] = []

    async def _notifier(session_id: str, text: str) -> None:
        notified.append((str(session_id), str(text)))

    session = _FrontdoorTurnSession(output="已收到，改用被动窗口提醒你")
    service = _build_service(
        tmp_path, session, persisted, store, registry=registry, reply_notifier=_notifier
    )
    _enqueue(
        service,
        reason="delivery_failure",
        dedupe_key="delivery-failure:obx-1",
        payload={
            "session_id": KEY,
            "outbox_id": "obx-1",
            "kind": "active_denied",
            "external_key": KEY,
        },
    )

    assert await service._run_session(KEY) is None

    assert len(session.prompts) == 1
    assert len(session.notice_messages) == 1
    content = str(session.notice_messages[0].get("content") or "")
    assert "权限类失败不要反复重试" in content
    assert "最后调用 silent 收尾" in content
    # 机器闸门已删：模型给了可见正文就照常投递渠道。
    assert notified == [(KEY, "已收到，改用被动窗口提醒你")]


@pytest.mark.parametrize(
    ("reason", "dedupe_key", "payload", "expected"),
    [
        (
            "task_terminal",
            "task-terminal:task:x:success:2026-11-01T17:03:47+08:00",
            {"task_id": "task:x", "status": "success"},
            "terminal",
        ),
        (
            "task_stall",
            "task-stall:task:x:20:2026-11-01T16:00:00+08:00",
            {"task_id": "task:x", "bucket_minutes": 20},
            "stall",
        ),
        (
            "frontdoor_node_message",
            "frontdoor-node-message:m1",
            {"message_id": "m1"},
            "frontdoor",
        ),
        (
            "task_node_error",
            "node-error:task:x:node:n:34",
            {"task_id": "task:x", "node_id": "node:n", "pause_row_id": 34},
            "node",
        ),
        (
            "shutdown_resume",
            "shutdown-resume:ext:test",
            {"session_id": KEY},
            "deferred",
        ),
        (
            "task_distribution_error",
            "distribution-error:task:x",
            {"task_id": "task:x"},
            "queue_only",
        ),
        (
            "task_distribution_skipped",
            "distribution-skipped:task:x",
            {"task_id": "task:x"},
            "queue_only",
        ),
        (
            "delivery_failure",
            "delivery-failure:obx-1",
            {"outbox_id": "obx-1"},
            "queue_only",
        ),
        (
            "attachment_failure",
            "attachment-failure:obx-2",
            {"outbox_id": "obx-2", "attachment_failures": [{"name": "a.docx"}]},
            "queue_only",
        ),
    ],
)
def test_consume_at_injection_marks_every_source_once(
    tmp_path: Path,
    reason: str,
    dedupe_key: str,
    payload: dict,
    expected: str,
) -> None:
    persisted = _FakePersistedSession()
    store = _FakeStore()
    service = _build_service(tmp_path, _FrontdoorTurnSession(), persisted, store)
    event = _enqueue(service, reason=reason, dedupe_key=dedupe_key, payload=payload)

    service._consume_heartbeat_events_at_injection(KEY, [event], persisted)

    assert service._events.peek_ready(KEY) == []
    assert service._events.enqueue(
        session_id=KEY,
        source="test",
        reason=reason,
        dedupe_key=dedupe_key,
        payload=payload,
    ) is None
    if expected == "terminal":
        assert store.terminal_acks == [dedupe_key]
    elif expected == "stall":
        assert store.stall_acks == [dedupe_key]
    elif expected == "frontdoor":
        assert store.frontdoor_marks == ["m1"]
    elif expected == "node":
        assert store.node_marks == [34]
    elif expected == "deferred":
        # shutdown_resume 的台账延后到续跑回合成功收尾才销账，注入时不动。
        assert store.shutdown_marks == []
    else:
        assert store.terminal_acks == []
        assert store.stall_acks == []


def test_removed_heartbeat_mechanisms_are_gone() -> None:
    """内部回合那一族已删：不再有内部输入构造、强制可见回复、修复轮与机器 ACK。"""
    for name in (
        "_build_heartbeat_user_input",
        "_build_heartbeat_stable_rules",
        "_events_require_visible_reply",
        "_events_are_delivery_failure_only",
        "_internal_ack_label",
        "_clear_preserved_inflight_turn",
        "_split_handled_terminal_events",
        "_consume_handled_terminal_events",
        "_merge_handled_terminal_keys",
        "_normalize_handled_terminal_keys",
        "_handled_terminal_keys_from_session",
        "_adopt_interrupted_turn_id_for_resume",
        "prompt_heartbeat",
    ):
        assert not hasattr(WebSessionHeartbeatService, name), name
    assert not hasattr(RuntimeAgentSession, "prompt_heartbeat")


async def test_notice_bridge_registers_on_start_and_clears_on_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NoopScanner:
        def __init__(self, **kwargs) -> None:
            _ = kwargs

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

    monkeypatch.setattr("g3ku.heartbeat.node_error_scanner.NodeErrorScanner", _NoopScanner)
    monkeypatch.setattr(
        "g3ku.heartbeat.frontdoor_message_scanner.FrontdoorMessageScanner", _NoopScanner
    )
    monkeypatch.setattr(
        "g3ku.heartbeat.session_message_scanner.SessionMessageScanner", _NoopScanner
    )
    monkeypatch.setattr(
        "g3ku.heartbeat.session_service.SessionOwnedProcessScanner", _NoopScanner
    )

    persisted = _FakePersistedSession()
    store = _FakeStore()
    path = tmp_path / "session.jsonl"
    path.write_text("", encoding="utf-8")
    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(),
        runtime_manager=_FakeRuntimeManager(_FrontdoorTurnSession()),
        main_task_service=SimpleNamespace(registry=None, store=store),
        session_manager=_FakeSessionManager(persisted, path),
    )

    assert notice_bridge.pending_events(KEY) is None
    await service.start()
    try:
        _enqueue(
            service,
            reason="task_terminal",
            dedupe_key=TERMINAL_KEY,
            payload=TERMINAL_PAYLOAD,
        )
        payload = notice_bridge.pending_events(KEY)
        assert payload is not None
        assert payload["keys"] == [TERMINAL_KEY]
        assert "task:x" in str(payload.get("text") or "")
    finally:
        await service.stop()

    assert notice_bridge.pending_events(KEY) is None


def _build_session_agent(persisted: _FakePersistedSession) -> RuntimeAgentSession:
    class _Sessions:
        def __init__(self) -> None:
            self.saves = 0

        def get_or_create(self, session_key: str) -> _FakePersistedSession:
            _ = session_key
            return persisted

        def save(self, session) -> None:
            _ = session
            self.saves += 1

    agent = object.__new__(RuntimeAgentSession)
    agent._loop = SimpleNamespace(sessions=_Sessions())
    agent._state = SimpleNamespace(session_key=KEY)
    agent._active_turn_id = None
    return agent


def _heartbeat_metadata_input() -> UserInputMessage:
    return UserInputMessage(
        content="bundle",
        metadata={
            "heartbeat_internal": True,
            "heartbeat_stable_rules_text": "rules",
            "heartbeat_event_bundle_text": "bundle",
            "heartbeat_event_dedupe_keys": ["k1"],
        },
    )


def test_heartbeat_metadata_is_no_longer_an_internal_prompt_source() -> None:
    """`heartbeat_internal` 分支已删：心跳唤醒是普通回合，走可见用户回合那条道。"""
    agent = _build_session_agent(_FakePersistedSession())

    assert agent._internal_prompt_source(_heartbeat_metadata_input()) is None
    assert agent._internal_prompt_source(UserInputMessage(content="", metadata={})) is None
    assert (
        agent._internal_prompt_source(UserInputMessage(content="", metadata={"cron_internal": True}))
        == "cron"
    )


async def test_persist_internal_prompt_messages_only_handles_cron() -> None:
    persisted = _FakePersistedSession()
    agent = _build_session_agent(persisted)

    result = await agent._persist_internal_prompt_messages(
        user_input=_heartbeat_metadata_input(),
        internal_source="heartbeat",
    )

    assert result is None
    assert persisted.messages == []


def test_discard_internal_prompt_messages_leaves_heartbeat_rows_alone() -> None:
    persisted = _FakePersistedSession()
    agent = _build_session_agent(persisted)
    persisted.add_message(
        "user",
        "rules",
        metadata={
            "internal_prompt_kind": "heartbeat_rule",
            "_transcript_turn_id": "t1",
            "prompt_visible": True,
        },
    )
    persisted.add_message(
        "user",
        "bundle",
        metadata={
            "internal_prompt_kind": "heartbeat_event_bundle",
            "_transcript_turn_id": "t1",
            "prompt_visible": True,
            "heartbeat_event_dedupe_keys": ["k1"],
        },
    )

    flipped = agent._discard_internal_prompt_messages(
        persisted,
        "t1",
        preserve_kinds={"heartbeat_event_bundle"},
    )

    # 心跳内部提示词不再落盘，也就不在回收名单里；cron 那两族仍会被翻成 discarded。
    assert flipped == 0
    assert (persisted.messages[0].get("metadata") or {}).get("_transcript_state") is None
    assert (persisted.messages[1].get("metadata") or {}).get("_transcript_state") is None

    persisted.add_message(
        "user",
        "cron rules",
        metadata={
            "internal_prompt_kind": "cron_rule",
            "_transcript_turn_id": "t2",
            "prompt_visible": True,
        },
    )
    assert agent._discard_internal_prompt_messages(persisted, "t2") == 1
    assert (persisted.messages[2].get("metadata") or {}).get("_transcript_state") == "discarded"


async def test_group_reminder_waits_for_the_queued_follow_up(tmp_path: Path) -> None:
    """会话还有没被接走的排队 follow-up 时，群消息提醒不交给在飞回合的下一跳。

    否则提醒会比 @ 本体先到（@ 本体要等工具边界后的下一回合），模型可能先按提醒
    处理完。排队项被 drain 后队列为空，闸门放行，提醒与 @ 本体落在同一跳。
    """
    persisted = _FakePersistedSession()
    store = _FakeStore()
    session = _FrontdoorTurnSession(output="")
    session.has_any_queued_follow_up_messages = lambda: True  # type: ignore[attr-defined]
    service = _build_service(tmp_path, session, persisted, store)
    _enqueue(
        service,
        reason="channel_digest",
        dedupe_key="channel-digest:key:7",
        payload={
            "message_count": 1,
            "n_start": 7,
            "n_end": 7,
            "artifact_ref": "artifact:batch-7",
            "last_n": 7,
            "last_s": 2,
            "last_text": "hi",
        },
    )

    assert service.heartbeat_notice_payload(KEY) is None
    assert service._events.has_events(KEY)

    session.has_any_queued_follow_up_messages = lambda: False  # type: ignore[attr-defined]
    payload = service.heartbeat_notice_payload(KEY)
    assert payload is not None
    assert "Group messages arrived in the QQ group" in str(payload["text"])
    assert 'content_open(ref="artifact:batch-7")' in str(payload["text"])
