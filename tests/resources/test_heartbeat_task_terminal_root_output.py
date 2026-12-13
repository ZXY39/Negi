from __future__ import annotations

from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage
from g3ku.heartbeat import notice_bridge
from g3ku.heartbeat.prompt_lane import build_heartbeat_prompt_lane
from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.runtime import skill_roster_notice
from g3ku.session.manager import SessionManager
from main.protocol import now_iso
from main.service.task_terminal_callback import (
    build_task_terminal_payload,
    enrich_task_terminal_payload,
)


@pytest.fixture(autouse=True)
def _isolated_notice_ledgers():
    """通知台账与桥接回调都是进程级单例，用例之间必须从空开始。"""
    skill_roster_notice.clear_skill_roster_notice_stores()
    notice_bridge.clear()
    yield
    notice_bridge.clear()
    skill_roster_notice.clear_skill_roster_notice_stores()



class _Registry:
    def __init__(self) -> None:
        self._seq: dict[str, int] = {}
        self.published: list[tuple[str, dict[str, object]]] = []
        self.global_published: list[dict[str, object]] = []

    async def subscribe_ceo(self, session_id: str):
        _ = session_id
        return None

    async def subscribe_global_ceo(self):
        return None

    async def unsubscribe_ceo(self, session_id: str, queue) -> None:
        _ = session_id, queue

    async def unsubscribe_global_ceo(self, queue) -> None:
        _ = queue

    def next_ceo_seq(self, session_id: str) -> int:
        key = str(session_id or "")
        self._seq[key] = self._seq.get(key, 0) + 1
        return self._seq[key]

    def publish_ceo(self, session_id: str, envelope: dict[str, object]) -> None:
        self.published.append((str(session_id or ""), dict(envelope)))

    def publish_global_ceo(self, envelope: dict[str, object]) -> None:
        self.global_published.append(dict(envelope))


class _TaskService:
    def __init__(self) -> None:
        self.registry = _Registry()
        self.delivered: list[tuple[str, str]] = []
        self.store = SimpleNamespace(mark_task_terminal_outbox_delivered=self._mark_task_terminal_outbox_delivered)
        self.tasks: dict[str, object] = {}
        self.node_details: dict[tuple[str, str], dict[str, object]] = {}

    def _mark_task_terminal_outbox_delivered(self, dedupe_key: str, *, delivered_at: str) -> None:
        self.delivered.append((str(dedupe_key or ""), str(delivered_at or "")))

    def get_task(self, task_id: str):
        return self.tasks.get(str(task_id or "").strip())

    def get_node_detail_payload(self, task_id: str, node_id: str):
        key = (str(task_id or "").strip(), str(node_id or "").strip())
        return self.node_details.get(key)


class _RuntimeManager:
    def __init__(self, session) -> None:
        self._session = session

    def get_or_create(self, **kwargs):
        _ = kwargs
        return self._session


class _FakeHeartbeatSession:
    """普通回合替身：`prompt` 里照前门那处唯一装配点做通知节装配 + 销账。

    心跳唤醒起的是空正文普通回合，事件正文由通知节进请求体，所以替身必须自己走一遍
    `pending_events → deliver_for_scope → mark_consumed`，否则事件会一直留在队列里。
    """

    def __init__(self, *, outputs: list[str] | tuple[str, ...], session_key: str = "") -> None:
        self.state = SimpleNamespace(status="idle", is_running=False)
        self.prompts: list[UserInputMessage] = []
        self.persist_transcript_flags: list[bool] = []
        self.notice_messages: list[dict] = []
        self._outputs = [str(item or "") for item in list(outputs)]
        self._session_key = str(session_key or "")

    def subscribe(self, listener):
        _ = listener

        def _unsubscribe() -> None:
            return None

        return _unsubscribe

    async def prompt(self, user_message, persist_transcript: bool = False) -> SimpleNamespace:
        self.persist_transcript_flags.append(bool(persist_transcript))
        self.prompts.append(user_message)
        payload = notice_bridge.pending_events(self._session_key)
        if payload is not None:
            message, _ = skill_roster_notice.deliver_for_scope(
                skill_roster_notice.session_scope_key(self._session_key),
                [],
                now=now_iso(),
                heartbeat_events=payload,
            )
            if message is not None:
                self.notice_messages.append(dict(message))
                notice_bridge.mark_consumed(self._session_key, payload)
        output = self._outputs.pop(0) if self._outputs else ""
        return SimpleNamespace(output=output)


def _task_detail(*, node_id: str, node_kind: str, final_output: str, final_output_ref: str, check_result: str, failure_reason: str) -> dict[str, object]:
    return {
        "item": {
            "node_id": node_id,
            "task_id": "task:demo-acceptance-output",
            "node_kind": node_kind,
            "final_output": final_output,
            "final_output_ref": final_output_ref,
            "check_result": check_result,
            "failure_reason": failure_reason,
        }
    }


def _heartbeat_service(
    tmp_path,
    *,
    session_id: str,
    live_session,
    task_service,
    session_manager,
) -> WebSessionHeartbeatService:
    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(tool_execution_manager=None),
        runtime_manager=_RuntimeManager(live_session),
        main_task_service=task_service,
        session_manager=session_manager,
    )
    service._started = True
    notice_bridge.register(
        pending_reader=service.heartbeat_notice_payload,
        consumed_sink=service.heartbeat_notice_consumed,
    )
    return service


def test_enrich_task_terminal_payload_keeps_root_output_when_acceptance_failed() -> None:
    task_id = "task:demo-acceptance-output"
    task = SimpleNamespace(
        task_id=task_id,
        session_id="web:shared",
        title="demo acceptance output task",
        status="failed",
        root_node_id="node:root",
        metadata={
            "final_acceptance": {
                "required": True,
                "prompt": "check the final result",
                "node_id": "node:acceptance",
                "status": "failed",
            }
        },
        final_output="Fallback root output",
        final_output_ref="artifact:artifact:root-fallback",
        failure_reason="Acceptance Failure: evidence mismatch",
        finished_at="2026-03-27T01:35:32+08:00",
        brief_text="acceptance failed",
    )

    def _get_node_detail_payload(current_task_id: str, node_id: str):
        key = (str(current_task_id), str(node_id))
        details = {
            (task_id, "node:root"): _task_detail(
                node_id="node:root",
                node_kind="execution",
                final_output="Root node full output",
                final_output_ref="artifact:artifact:root-output",
                check_result="final acceptance failed",
                failure_reason="",
            ),
            (task_id, "node:acceptance"): _task_detail(
                node_id="node:acceptance",
                node_kind="acceptance",
                final_output="Acceptance node full output",
                final_output_ref="artifact:artifact:accept-output",
                check_result="acceptance failed",
                failure_reason="Acceptance Failure: evidence mismatch",
            ),
        }
        return details.get(key)

    payload = enrich_task_terminal_payload(
        build_task_terminal_payload(task),
        task=task,
        node_detail_getter=_get_node_detail_payload,
    )

    assert payload["terminal_output"] == "Acceptance node full output"
    assert payload["terminal_output_ref"] == "artifact:artifact:accept-output"
    assert payload["root_output"] == "Root node full output"
    assert payload["root_output_ref"] == "artifact:artifact:root-output"


def test_build_heartbeat_prompt_lane_includes_root_output_when_acceptance_failed() -> None:
    lane = build_heartbeat_prompt_lane(
        provider_model="openai:gpt-4.1",
        stable_rules_text="Keep the user informed without exposing internal mechanics.",
        events=[
            {
                "reason": "task_terminal",
                "task_id": "task:demo-acceptance-output",
                "title": "demo acceptance output task",
                "status": "failed",
                "brief_text": "acceptance failed",
                "terminal_node_id": "node:acceptance",
                "terminal_node_kind": "acceptance",
                "terminal_node_reason": "acceptance_failed",
                "terminal_output": "Acceptance node full output",
                "terminal_output_ref": "artifact:artifact:accept-output",
                "terminal_check_result": "acceptance failed",
                "terminal_failure_reason": "Acceptance Failure: evidence mismatch",
                "root_output": "Root node full output",
                "root_output_ref": "artifact:artifact:root-output",
            }
        ],
    )

    event_message = next(
        message
        for message in list(lane.request_messages)
        if str(message.get("role") or "").strip().lower() == "user"
    )
    event_text = str(event_message.get("content") or "")

    assert "Result output: Acceptance node full output" in event_text
    assert "Execution output: Root node full output" in event_text
    assert "Execution output ref: artifact:artifact:root-output" in event_text


def _terminal_bundle_text(**fields: object) -> str:
    event = {
        "reason": "task_terminal",
        "task_id": "task:demo-failure-class",
        "title": "demo failure class task",
        "status": "failed",
        "brief_text": "acceptance failed",
        **fields,
    }
    lane = build_heartbeat_prompt_lane(
        provider_model="openai:gpt-4.1",
        stable_rules_text="rules",
        events=[event],
    )
    message = next(
        message
        for message in list(lane.request_messages)
        if str(message.get("role") or "").strip().lower() == "user"
    )
    return str(message.get("content") or "")


def test_task_terminal_bundle_renders_failure_class_and_final_acceptance() -> None:
    # frontdoor §3 的收尾分支挂在这个分类上：payload 一直带值但不渲染，模型就只能从
    # 摘要文案反推，会把不再打回的终局失败说成"仍在重试"。
    event_text = _terminal_bundle_text(
        failure_class="non_retryable_blocked",
        final_acceptance_status="rejected_terminal",
    )

    assert "Failure class: non_retryable_blocked" in event_text
    assert "Final acceptance: rejected_terminal" in event_text

    assert "Failure class:" not in _terminal_bundle_text()
    # pending 不渲染：未跑过最终验收的任务不该被读成"验收进行中"。
    assert "Final acceptance:" not in _terminal_bundle_text(final_acceptance_status="pending")


@pytest.mark.asyncio
async def test_web_session_heartbeat_includes_root_output_when_acceptance_failed(tmp_path) -> None:
    session_id = "web:ceo-heartbeat-task-terminal-root-output"
    session_manager = SessionManager(tmp_path)
    persisted = session_manager.get_or_create(session_id)
    session_manager.save(persisted)
    live_session = _FakeHeartbeatSession(outputs=[""], session_key=session_id)
    task_service = _TaskService()
    task_id = "task:demo-acceptance-output"
    task_service.tasks[task_id] = SimpleNamespace(
        task_id=task_id,
        root_node_id="node:root",
        metadata={
            "final_acceptance": {
                "required": True,
                "prompt": "check the final result",
                "node_id": "node:acceptance",
                "status": "failed",
            }
        },
        final_output="Execution Deliverable: root answer",
        final_output_ref="artifact:artifact:root-output",
        failure_reason="Acceptance Failure: evidence mismatch",
    )
    task_service.node_details[(task_id, "node:root")] = _task_detail(
        node_id="node:root",
        node_kind="execution",
        final_output="Root node full output",
        final_output_ref="artifact:artifact:root-output",
        check_result="final acceptance failed",
        failure_reason="",
    )
    task_service.node_details[(task_id, "node:acceptance")] = _task_detail(
        node_id="node:acceptance",
        node_kind="acceptance",
        final_output="Acceptance node full output",
        final_output_ref="artifact:artifact:accept-output",
        check_result="acceptance failed",
        failure_reason="Acceptance Failure: evidence mismatch",
    )
    service = _heartbeat_service(
        tmp_path,
        session_id=session_id,
        live_session=live_session,
        task_service=task_service,
        session_manager=session_manager,
    )

    accepted = service.enqueue_task_terminal_payload(
        {
            "task_id": task_id,
            "session_id": session_id,
            "title": "demo acceptance output task",
            "status": "failed",
            "brief_text": "acceptance failed",
            "failure_reason": "Acceptance Failure: evidence mismatch",
            "finished_at": "2026-03-27T01:35:32+08:00",
            "dedupe_key": "task-terminal:task:demo-acceptance-output:failed:2026-03-27T01:35:32+08:00",
        }
    )
    assert accepted is True

    next_delay = await service._run_session(session_id)

    assert next_delay is None
    # 唤醒起的是空正文普通回合；事件正文随 `[RUNTIME_NOTICE]` 的一节进请求体。
    assert str(live_session.prompts[0].content) == ""
    assert len(live_session.notice_messages) == 1
    notice_text = str(live_session.notice_messages[0].get("content") or "")
    assert notice_text.startswith(skill_roster_notice.RUNTIME_NOTICE_MARKER)
    assert "Result output: Acceptance node full output" in notice_text
    assert "Execution output: Root node full output" in notice_text
    assert "Execution output ref: artifact:artifact:root-output" in notice_text
    assert service._events.peek_ready(session_id) == []


async def test_task_terminal_silent_turn_skips_delivery_and_ack(tmp_path) -> None:
    """模型调 `silent` 工具收尾（runtime 归一化为 output=''+is_silent_reply）时：不投递渠道、
    不落兜底文案，也不再补一条 `ceo.internal.ack`。

    新契约下唤醒起的是空正文普通回合：助手行、未读角标、目录补丁与 WS 的 final 帧都由普通
    回合收尾落，唤醒层只补渠道投递。机器 ACK 车道已整体删除——静默回合没有第二行可发。

    原先这条测的是文本哨兵 `[G3KU_SILENT]`，该判据已在 P4 随文案出口一并删除；
    "哨兵只许整行精确匹配、绝不子串命中"这条约束改由
    test_frontdoor_silent_turn.py 的清洗用例承接。
    """
    session_id = "web:ceo-heartbeat-task-terminal-silent-reply"
    session_manager = SessionManager(tmp_path)
    persisted = session_manager.get_or_create(session_id)
    session_manager.save(persisted)

    class _SilentReplySession(_FakeHeartbeatSession):
        async def prompt(self, user_message, persist_transcript: bool = False) -> SimpleNamespace:
            self.persist_transcript_flags.append(bool(persist_transcript))
            self.prompts.append(user_message)
            payload = notice_bridge.pending_events(self._session_key)
            if payload is not None:
                message, _ = skill_roster_notice.deliver_for_scope(
                    skill_roster_notice.session_scope_key(self._session_key),
                    [],
                    now=now_iso(),
                    heartbeat_events=payload,
                )
                if message is not None:
                    self.notice_messages.append(dict(message))
                    notice_bridge.mark_consumed(self._session_key, payload)
            if self._outputs:
                self._outputs.pop(0)
            return SimpleNamespace(output="", is_silent_reply=True)

    live_session = _SilentReplySession(outputs=[""], session_key=session_id)
    task_service = _TaskService()
    task_id = "task:demo-silent-reply"
    task_service.tasks[task_id] = SimpleNamespace(
        task_id=task_id,
        root_node_id="node:root",
        metadata={},
        final_output="silent deliverable",
        final_output_ref="",
        failure_reason="",
    )
    notified: list[tuple[str, str]] = []

    async def _notifier(key: str, text: str) -> None:
        notified.append((str(key), str(text)))

    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(tool_execution_manager=None),
        runtime_manager=_RuntimeManager(live_session),
        main_task_service=task_service,
        session_manager=session_manager,
        reply_notifier=_notifier,
    )
    service._started = True
    notice_bridge.register(
        pending_reader=service.heartbeat_notice_payload,
        consumed_sink=service.heartbeat_notice_consumed,
    )
    accepted = service.enqueue_task_terminal_payload(
        {
            "task_id": task_id,
            "session_id": session_id,
            "title": "demo silent reply task",
            "status": "success",
            "brief_text": "done silently",
            "failure_reason": "",
            "finished_at": "2026-03-27T01:35:32+08:00",
            "dedupe_key": "task-terminal:task:demo-silent-reply:success:2026-03-27T01:35:32+08:00",
        }
    )
    assert accepted is True

    next_delay = await service._run_session(session_id)

    assert next_delay is None
    published_types = [env.get("type") for _, env in task_service.registry.published]
    assert "ceo.reply.final" not in published_types
    assert "ceo.internal.ack" not in published_types
    # 静默回合不推渠道；唤醒层也不再有任何机器侧兜底帧。
    assert notified == []
    # 事件照常经通知节注入并销账，唤醒层不起第二回合。
    assert len(live_session.notice_messages) == 1
    assert service._events.peek_ready(session_id) == []
    assert len(live_session.prompts) == 1


def _supplement_store_fixture() -> SimpleNamespace:
    """伪 store：一条 completed epoch（目标 node:child-a / node:child-b）供补充收集。"""

    def _epoch(epoch_id: str, state: str) -> SimpleNamespace:
        return SimpleNamespace(
            epoch_id=epoch_id,
            state=state,
            root_message="全树口径更新",
            created_at="2026-03-27T01:20:00+08:00",
            payload={
                "queued_root_messages": ["全树口径更新", "补充 b 的要求"],
                "target_node_ids": ["node:child-a", "node:child-b"],
            },
        )

    epochs = [_epoch("epoch:done", "completed"), _epoch("epoch:aborted", "failed")]

    def _list_active_task_message_distribution_epochs(task_id: str):
        return epochs if str(task_id) == "task:demo-supplements" else []

    def _get_node(node_id: str):
        titles = {"node:child-a": "抓取西安市 AI 相关岗位", "node:child-b": "branch b"}
        return SimpleNamespace(goal=titles.get(str(node_id), ""))

    return SimpleNamespace(list_active_task_message_distribution_epochs=_list_active_task_message_distribution_epochs, get_node=_get_node)


def test_terminal_payload_collects_user_node_supplements() -> None:
    from main.service.task_terminal_callback import collect_task_user_node_supplements

    task = SimpleNamespace(task_id="task:demo-supplements")
    supplements = collect_task_user_node_supplements(task.task_id, store=_supplement_store_fixture())
    # 失败 epoch 跳过；completed epoch 的 2 个目标 × 2 条消息 = 4 行。
    assert len(supplements) == 4
    assert {str(item["node_id"]) for item in supplements} == {"node:child-a", "node:child-b"}
    child_a_rows = [item for item in supplements if item["node_id"] == "node:child-a"]
    assert {str(item["message"]) for item in child_a_rows} == {"全树口径更新", "补充 b 的要求"}
    assert child_a_rows[0]["node_title"] == "抓取西安市 AI 相关岗位"
    assert child_a_rows[0]["epoch_state"] == "completed"


def test_enrich_task_terminal_payload_renders_user_node_supplements_in_lane() -> None:
    from main.service.task_terminal_callback import (
        collect_task_user_node_supplements,
        enrich_task_terminal_payload,
    )

    task_id = "task:demo-supplements"
    task = SimpleNamespace(
        task_id=task_id,
        session_id="web:shared",
        title="demo supplements task",
        status="success",
        root_node_id="node:root",
        metadata={},
        final_output="root final output",
        final_output_ref="",
        failure_reason="",
        finished_at="2026-03-27T01:35:32+08:00",
        brief_text="done",
    )
    payload = enrich_task_terminal_payload(
        build_task_terminal_payload(task),
        task=task,
        supplement_getter=lambda current_task_id: collect_task_user_node_supplements(
            current_task_id, store=_supplement_store_fixture()
        ),
    )

    supplements = list(payload.get("user_node_supplements") or [])
    assert len(supplements) == 4
    assert {str(item["node_id"]) for item in supplements} == {"node:child-a", "node:child-b"}

    lane = build_heartbeat_prompt_lane(
        provider_model="openai:gpt-4.1",
        stable_rules_text="Keep the user informed without exposing internal mechanics.",
        events=[payload],
    )
    event_message = next(
        message
        for message in list(lane.request_messages)
        if str(message.get("role") or "").strip().lower() == "user"
    )
    event_text = str(event_message.get("content") or "")
    assert "User node supplements" in event_text
    assert "Node 抓取西安市 AI 相关岗位 (node:child-a): 全树口径更新" in event_text
    assert "Node branch b (node:child-b): 补充 b 的要求" in event_text
    # 内容排在任务结果之后（事件块末尾提醒）。
    assert event_text.index("User node supplements") > event_text.index("Result output")


def test_normalize_task_terminal_payload_preserves_worker_supplements() -> None:
    from main.service.task_terminal_callback import normalize_task_terminal_payload

    worker_payload = {
        "task_id": "task:demo-supplements",
        "session_id": "web:shared",
        "title": "demo supplements task",
        "status": "success",
        "finished_at": "2026-03-27T01:35:32+08:00",
        "user_node_supplements": [
            {"node_id": "node:child-a", "node_title": "child a", "message": "补充要求"},
            {"node_id": "", "message": "drop me"},
            {"nodeTitle": "no id either", "message": "drop me too"},
        ],
    }
    normalized = normalize_task_terminal_payload(worker_payload)
    assert normalized["user_node_supplements"] == [
        {"node_id": "node:child-a", "node_title": "child a", "message": "补充要求", "epoch_id": "", "created_at": "", "epoch_state": ""},
    ]

    # 无 getter 可用（--no-worker 拓扑：web 读不到 worker 库）：enrich 保留上游预计算值。
    enriched = enrich_task_terminal_payload(normalized, task=None, task_getter=lambda task_id: None)
    assert enriched["user_node_supplements"] == normalized["user_node_supplements"]


@pytest.mark.asyncio
async def test_heartbeat_wake_no_longer_owns_the_transcript_row_or_the_final_frame(
    tmp_path,
) -> None:
    """唤醒层的成功路径不再落助手行、也不再自己发 `ceo.reply.final`。

    新契约下唤醒起的是空正文普通回合：转录行、未读角标、目录补丁与贴纸渲染都归普通回合
    收尾（`_persist_turn_transcript` + socket 的 `message_end` 渲染路），唤醒层只补渠道
    投递——那一轮没有入站方在等这条回复。
    """
    session_id = "web:ceo-heartbeat-sticker-reply"
    session_manager = SessionManager(tmp_path)
    persisted = session_manager.get_or_create(session_id)
    session_manager.save(persisted)
    live_session = _FakeHeartbeatSession(
        outputs=["任务完成\n[[sticker:atri/happy]]"],
        session_key=session_id,
    )
    task_service = _TaskService()
    task_id = "task:demo-sticker-reply"
    task_service.tasks[task_id] = SimpleNamespace(
        task_id=task_id,
        root_node_id="node:root",
        metadata={},
        final_output="sticker deliverable",
        final_output_ref="",
        failure_reason="",
    )
    notified: list[tuple[str, str]] = []

    async def _notifier(key: str, text: str) -> None:
        notified.append((str(key), str(text)))

    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(tool_execution_manager=None),
        runtime_manager=_RuntimeManager(live_session),
        main_task_service=task_service,
        session_manager=session_manager,
        reply_notifier=_notifier,
    )
    service._started = True
    notice_bridge.register(
        pending_reader=service.heartbeat_notice_payload,
        consumed_sink=service.heartbeat_notice_consumed,
    )
    accepted = service.enqueue_task_terminal_payload(
        {
            "task_id": task_id,
            "session_id": session_id,
            "title": "demo sticker reply task",
            "status": "success",
            "brief_text": "done",
            "failure_reason": "",
            "finished_at": "2026-03-27T01:35:32+08:00",
            "dedupe_key": "task-terminal:task:demo-sticker-reply:success:2026-03-27T01:35:32+08:00",
        }
    )
    assert accepted is True

    next_delay = await service._run_session(session_id)

    assert next_delay is None
    # 唤醒层一个字节都不往转录里写、不发 final 帧；贴纸渲染归普通回合。
    assert SessionManager(tmp_path).get_or_create(session_id).messages == []
    assert [env.get("type") for _, env in task_service.registry.published] == []
    # 渠道投递照常，且送的是模型原文（贴纸标记的渲染不在唤醒层）。
    assert notified == [(session_id, "任务完成\n[[sticker:atri/happy]]")]


@pytest.mark.asyncio
async def test_node_error_escalation_still_publishes_a_visible_frame(tmp_path) -> None:
    """连续失败跨入升级时，运行时仍直接落一条可见说明——不依赖模型是否响应。"""
    session_id = "web:ceo-heartbeat-node-error-escalation"
    session_manager = SessionManager(tmp_path)
    persisted = session_manager.get_or_create(session_id)
    session_manager.save(persisted)
    task_service = _TaskService()
    notified: list[tuple[str, str]] = []

    async def _notifier(key: str, text: str) -> None:
        notified.append((str(key), str(text)))

    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(tool_execution_manager=None),
        runtime_manager=_RuntimeManager(_FakeHeartbeatSession(outputs=[], session_key=session_id)),
        main_task_service=task_service,
        session_manager=session_manager,
        reply_notifier=_notifier,
    )
    service._started = True
    event = service._events.enqueue(
        session_id=session_id,
        source="main_runtime",
        reason="task_node_error",
        dedupe_key="node-error:task:x:node:n:34",
        payload={
            "task_id": "task:x",
            "node_id": "node:n",
            "node_title": "node n",
            "pause_row_id": 34,
        },
    )
    assert event is not None

    await service._emit_node_error_escalation(session_id, [event], persisted, "turn-escalation")

    row = SessionManager(tmp_path).get_or_create(session_id).messages[-1]
    assert str(row.get("role") or "") == "assistant"
    assert "node n" in str(row.get("content") or "")
    frames = [
        envelope
        for _, envelope in task_service.registry.published
        if envelope.get("type") == "ceo.reply.final"
    ]
    assert frames
    assert "node n" in str(dict(frames[-1].get("data") or {}).get("text") or "")
    assert notified and notified[0][0] == session_id
