from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from g3ku.core.events import AgentEvent
from g3ku.core.messages import UserInputMessage
from g3ku.heartbeat import notice_bridge
from g3ku.heartbeat.owned_process_scanner import SessionOwnedProcessScanner
from g3ku.heartbeat.prompt_lane import (
    build_heartbeat_prompt_lane,
    format_local_timestamp,
)
from g3ku.heartbeat.session_events import SessionHeartbeatEvent, SessionHeartbeatEventQueue
from g3ku.heartbeat.session_wake import SessionHeartbeatWakeQueue
from g3ku.runtime import skill_roster_notice as _skill_roster_notice
from g3ku.runtime.session_keys import normalize_account_id, parse_china_session_key
from g3ku.runtime.tool_jobs import TOOL_JOB_TERMINAL_STATUSES
from g3ku.runtime.web_ceo_sessions import (
    _extract_task_ids_from_text,
    bump_ceo_session_reply_seq,
    ensure_ceo_session_metadata,
    normalize_ceo_metadata,
)
from main.models import TaskRecord
from main.protocol import build_envelope, now_iso
from main.service.task_distribution_error_callback import normalize_task_distribution_error_payload
from main.service.task_stall_callback import (
    TASK_STALL_REASON_SUSPECTED_STALL,
    normalize_task_stall_payload,
)
from main.service.task_stall_notifier import (
    effective_silence_start,
    running_tool_deadline,
    stall_bucket_minutes,
    stalled_minutes_since,
)
from main.service.task_terminal_callback import (
    TASK_TERMINAL_OUTPUT_INLINE_CHAR_LIMIT,
    build_task_terminal_payload,
    build_terminal_output_resolver,
    enrich_task_terminal_payload,
)

HeartbeatReplyNotifier = Callable[[str, str], Awaitable[None] | None]
_TASK_TERMINAL_OUTPUT_INLINE_LIMIT = TASK_TERMINAL_OUTPUT_INLINE_CHAR_LIMIT
# task_node_error 事件没有用户可见的终态（节点仍停在 pause 状态），失败回合会被唤醒
# 队列重投。计数改为**按 node 持久化**（heartbeat_node_retry_state 表，跨进程重启、跨
# 节点重新暂停累积；只有模型成功响应才清零），连续失败达到上限后进入"升级"：仍按退避
# 重投，但提示词强制模型向用户报告，由用户决定是否判失败让任务继续。退避从 1 分钟起
# 翻倍、封顶 5 分钟（< stall 首桶 20 分钟，不会制造新的 stall 循环）。
_TASK_NODE_ERROR_MAX_CONSECUTIVE_FAILURES = 5
_NODE_ERROR_BACKOFF_BASE_SECONDS = 60.0
_NODE_ERROR_BACKOFF_CAP_SECONDS = 300.0


def _derive_session_channel_chat(key: str) -> tuple[str, str]:
    """Derive (channel, chat_id) for session registration.

    China session keys must be parsed with the china session-key rules. A
    naive first-colon split turns ``china:qqbot:default:dm`` into
    channel="china"/chat_id="qqbot:default:dm", which poisons the runtime
    session meta and later makes heartbeat reply routing publish
    ``channel="china"`` outbound messages that the china drain silently
    skips. Merged-DM keys carry no peer id; register without one so route
    resolution falls back to scanning session messages for the real target.
    """
    raw_key = str(key or "").strip()
    if raw_key.startswith("ext:"):
        # External bridge sessions: keep the full session key as chat_id so
        # outbound routing can resolve it through the external session
        # registry (a first-colon split would produce an unresolvable
        # "{bridge}:{hash}" fragment).
        return "ext", raw_key
    if raw_key.startswith("china:"):
        parsed = parse_china_session_key(raw_key)
        if parsed is not None:
            account = normalize_account_id(parsed.account_id)
            if parsed.chat_type == "group" and parsed.peer_id:
                chat_id = f"{account}:group:{parsed.peer_id}"
                if parsed.thread_id:
                    chat_id = f"{chat_id}:thread:{parsed.thread_id}"
            else:
                chat_id = f"{account}:dm"
            return parsed.channel, chat_id
    if ":" in raw_key:
        channel, chat_id = raw_key.split(":", 1)
        return channel, chat_id
    return "web", raw_key


# worker 消费 `.notice` 写出的 outbox 行常常落在 web 启动重放之后；pending 行不能
# 干等下一次重启。周期重放只处理 pending 行，事件队列按 dedupe_key 去重。
OUTBOX_REPLAY_INTERVAL_SECONDS = 30.0


class WebSessionHeartbeatService:
    def __init__(
        self,
        *,
        workspace: Path | str,
        agent: Any,
        runtime_manager: Any,
        main_task_service: Any,
        session_manager: Any,
        reply_notifier: HeartbeatReplyNotifier | None = None,
    ) -> None:
        self._agent = agent
        self._runtime_manager = runtime_manager
        self._main_task_service = main_task_service
        self._session_manager = session_manager
        self._reply_notifier = reply_notifier if callable(reply_notifier) else None
        self._events = SessionHeartbeatEventQueue()
        self._wake = SessionHeartbeatWakeQueue(handler=self._run_session)
        self._started = False
        self._start_lock = asyncio.Lock()
        self._prompt_tasks: dict[str, asyncio.Task[Any]] = {}
        self._task_terminal_rejection_reasons: dict[str, str] = {}
        self._node_error_scanner = None
        self._task_node_error_failure_streaks: dict[str, int] = {}
        self._frontdoor_message_scanner = None
        self._session_message_scanner = None
        self._owned_process_scanner = None
        self._outbox_replay_task: asyncio.Task[Any] | None = None
        # 非 node_error 事件失败的内存计数保底（键为 (session_key, reasons)）。node_error
        # 路径已改为按 node 持久计数（heartbeat_node_retry_state 表），本字典仅用于
        # stall/task_terminal 等无 node 维度事件的有界退避（计划 2.2）。
        self._non_node_error_failure_streaks: dict[tuple[str, tuple[str, ...]], int] = {}

    async def start(self) -> None:
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            self._started = True
            notice_bridge.register(
                pending_reader=self.heartbeat_notice_payload,
                consumed_sink=self.heartbeat_notice_consumed,
            )
            for session_id in self._events.session_ids():
                delay_s = self._events.next_delay(session_id)
                self._wake.request(session_id, delay_s=0.25 if delay_s is None else max(0.0, delay_s))
            from g3ku.heartbeat.node_error_scanner import NodeErrorScanner
            self._node_error_scanner = NodeErrorScanner(
                main_task_service=self._main_task_service,
                heartbeat=self,
                interval_seconds=60.0,
            )
            await self._node_error_scanner.start()
            from g3ku.heartbeat.frontdoor_message_scanner import FrontdoorMessageScanner
            self._frontdoor_message_scanner = FrontdoorMessageScanner(
                main_task_service=self._main_task_service,
                heartbeat=self,
                interval_seconds=15.0,
            )
            await self._frontdoor_message_scanner.start()
            from g3ku.heartbeat.session_message_scanner import SessionMessageScanner
            self._session_message_scanner = SessionMessageScanner(
                main_task_service=self._main_task_service,
                heartbeat=self,
                runtime_manager=self._runtime_manager,
                session_manager=self._session_manager,
                interval_seconds=15.0,
            )
            await self._session_message_scanner.start()
            self._owned_process_scanner = SessionOwnedProcessScanner(heartbeat=self)
            await self._owned_process_scanner.start()
            self._outbox_replay_task = asyncio.create_task(
                self._outbox_replay_loop(), name="tool-job-outbox-replay"
            )

    async def stop(self) -> None:
        self._started = False
        notice_bridge.clear()
        scanner = self._node_error_scanner
        self._node_error_scanner = None
        if scanner is not None:
            await scanner.stop()
        frontdoor_scanner = self._frontdoor_message_scanner
        self._frontdoor_message_scanner = None
        if frontdoor_scanner is not None:
            await frontdoor_scanner.stop()
        session_scanner = self._session_message_scanner
        self._session_message_scanner = None
        if session_scanner is not None:
            await session_scanner.stop()
        owned_scanner = self._owned_process_scanner
        self._owned_process_scanner = None
        if owned_scanner is not None:
            await owned_scanner.stop()
        replay_task = self._outbox_replay_task
        self._outbox_replay_task = None
        if replay_task is not None:
            replay_task.cancel()
            await asyncio.gather(replay_task, return_exceptions=True)
        await self._wake.close()
        prompt_tasks = list(self._prompt_tasks.values())
        self._prompt_tasks.clear()
        for task in prompt_tasks:
            task.cancel()
        if prompt_tasks:
            await asyncio.gather(*prompt_tasks, return_exceptions=True)
        self._events.clear_all()

    def enqueue_task_terminal(self, task: TaskRecord) -> None:
        record = task if isinstance(task, TaskRecord) else None
        if record is None:
            return
        self.enqueue_task_terminal_payload(
            enrich_task_terminal_payload(
                build_task_terminal_payload(record),
                task=record,
                node_detail_getter=getattr(self._main_task_service, 'get_node_detail_payload', None),
                output_resolver=build_terminal_output_resolver(getattr(self._main_task_service, 'content_store', None)),
                supplement_getter=getattr(self._main_task_service, 'get_task_user_node_supplements', None),
            )
        )

    def enqueue_task_terminal_payload(self, payload: dict[str, Any] | None) -> bool:
        normalized_payload = enrich_task_terminal_payload(
            payload,
            task_getter=getattr(self._main_task_service, 'get_task', None),
            node_detail_getter=getattr(self._main_task_service, 'get_node_detail_payload', None),
            output_resolver=build_terminal_output_resolver(getattr(self._main_task_service, 'content_store', None)),
            supplement_getter=getattr(self._main_task_service, 'get_task_user_node_supplements', None),
        )
        session_id = str(normalized_payload.get("session_id") or "").strip()
        task_id = str(normalized_payload.get("task_id") or "").strip()
        status = str(normalized_payload.get("status") or "").strip().lower()
        dedupe_key = str(normalized_payload.get("dedupe_key") or f"task-terminal:{task_id}:{status}").strip()
        if not session_id or not task_id or status not in {"success", "failed"}:
            self._set_task_terminal_rejection_reason(dedupe_key, "invalid_payload")
            return False
        event = self._events.enqueue(
            session_id=session_id,
            source="main_runtime",
            reason="task_terminal",
            dedupe_key=dedupe_key,
            payload=dict(normalized_payload),
            delay_seconds=0.0,
        )
        if event is None:
            self._set_task_terminal_rejection_reason(dedupe_key, "duplicate_event")
            return False
        self._set_task_terminal_rejection_reason(dedupe_key, "")
        if self._started:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_channel_digest(self, session_id: str, payload: dict[str, Any] | None) -> bool:
        """Queue one group-message reminder for an external channel session.

        The bridge owns the timer and the history files; this lane only turns the
        rendered batch into a notice-lane event. Duplicate reminders for the same
        ``n_end`` are rejected by the event queue's dedupe set.
        """
        normalized = dict(payload or {})
        key = str(session_id or "").strip()
        if not key:
            return False
        n_end = int(normalized.get("n_end") or 0)
        dedupe = str(
            normalized.get("dedupe_key") or f"channel-digest:{key}:{n_end}"
        ).strip()
        if not dedupe:
            return False
        event = self._events.enqueue(
            session_id=key,
            source="external_api",
            reason="channel_digest",
            dedupe_key=dedupe,
            payload=normalized,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(key, delay_s=0.25)
        return True

    def enqueue_external_event(self, payload: dict[str, Any] | None) -> bool:
        """Queue one accepted external subscription event as an internal turn."""
        normalized = dict(payload or {})
        session_id = str(normalized.get("session_id") or normalized.get("target_session_key") or "").strip()
        subscription_id = str(normalized.get("subscription_id") or "").strip()
        event_id = str(normalized.get("event_id") or "").strip()
        if not session_id or not subscription_id or not event_id:
            return False
        dedupe_key = f"external-event:{subscription_id}:{event_id}"
        event = self._events.enqueue(
            session_id=session_id,
            source="external_api",
            reason="external_event",
            dedupe_key=dedupe_key,
            payload=normalized,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_delivery_failure(self, payload: dict[str, Any] | None) -> bool:
        """Wake the session once for one undeliverable proactive message.

        Dedupe is by `outbox_id`, not by wall-clock: every distinct failed
        message wakes the model (the operator explicitly asked not to throttle
        this lane), while duplicate acks/replays of the same message do not.
        """
        normalized = dict(payload or {})
        session_id = str(normalized.get("session_id") or "").strip()
        outbox_id = str(normalized.get("outbox_id") or "").strip()
        if not session_id or not outbox_id:
            return False
        event = self._events.enqueue(
            session_id=session_id,
            source="external_channel",
            reason="delivery_failure",
            dedupe_key=f"delivery-failure:{outbox_id}",
            payload=normalized,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_attachment_failure(self, payload: dict[str, Any] | None) -> bool:
        """Wake the session once for one reply whose attachments did not arrive.

        The text itself was delivered, so this lane must stay separate from
        ``delivery_failure``: that reason suppresses the turn's channel reply
        (``delivery_failure_only``), while here the model may need to resend the
        file or tell the user. Dedupe is by outbox id; every distinct failed
        reply wakes, duplicate acks/replays do not.
        """
        normalized = dict(payload or {})
        session_id = str(normalized.get("session_id") or "").strip()
        outbox_id = str(normalized.get("outbox_id") or "").strip()
        failures = [
            dict(item)
            for item in list(normalized.get("attachment_failures") or [])[:10]
            if isinstance(item, dict)
        ]
        if not session_id or not outbox_id or not failures:
            return False
        normalized["attachment_failures"] = failures
        normalized["event_reason"] = "attachment_failure"
        normalized["reason"] = "attachment_failure"
        event = self._events.enqueue(
            session_id=session_id,
            source="external_channel",
            reason="attachment_failure",
            dedupe_key=f"attachment-failure:{outbox_id}",
            payload=normalized,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_tool_job(self, payload: dict[str, Any] | None) -> bool:
        """Wake the session for one terminal background tool job.

        The payload is produced by `g3ku.runtime.tool_jobs`; the durable copy lives
        in `tool_job_outbox`, so this method only owns the in-memory enqueue and
        wake request. Duplicate dedupe keys are rejected by the event queue.
        """
        normalized = dict(payload or {})
        session_id = str(normalized.get("session_id") or "").strip()
        job_id = str(normalized.get("job_id") or "").strip()
        status = str(normalized.get("status") or "").strip().lower()
        # survived_restart 是唯一的非终态事件：进程挺过重启、还活着。它只被动并入
        # 下一次已有回合，不主动激活会话（新版本不再为它写 outbox 行，这里兜存量行）。
        survived_process = (
            str(normalized.get("kind") or "") == "process" and status == "survived_restart"
        )
        if not session_id or not job_id or (
            status not in TOOL_JOB_TERMINAL_STATUSES and not survived_process
        ):
            return False
        normalized["event_reason"] = "tool_job"
        normalized["reason"] = "tool_job"
        dedupe_key = str(normalized.get("dedupe_key") or f"tool-job:{job_id}:{status}").strip()
        event = self._events.enqueue(
            session_id=session_id,
            source="frontdoor",
            reason="tool_job",
            dedupe_key=dedupe_key,
            payload=normalized,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started and not survived_process:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_shutdown_resume(self, session_id: str, *, cycle_id: str = "") -> bool:
        """Wake a session that was paused by a graceful project shutdown.

        The paused user request is reconciled back into the request seed by the
        frontdoor continuation path, and this internal turn instructs the model
        to finish the interrupted work and produce a user-visible reply.
        The durable shutdown-pause ledger row is settled only after the resume
        turn completes and lands its transcript row.

        `cycle_id` scopes the dedupe key to one ledger row (`created_at`). The
        at-injection pre-check reads the transcript's persisted dedupe keys and
        treats a match as "bundle already in context", so a constant key made
        every shutdown after a session's first resume look already delivered:
        the wake was consumed without a model turn and the session stayed
        paused. The shutdown_resume event is exempted from that delivered-key
        pre-check because its ledger row surviving means the previous wake did
        not settle and must replay.
        """
        key = str(session_id or "").strip()
        if not key:
            return False
        cycle = str(cycle_id or "").strip()
        event = self._events.enqueue(
            session_id=key,
            source="main_runtime",
            reason="shutdown_resume",
            dedupe_key=f"shutdown-resume:{key}" + (f":{cycle}" if cycle else ""),
            payload={"session_id": key, "event_reason": "shutdown_resume"},
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(key, delay_s=0.25)
        return True

    def enqueue_turn_interrupted(self, payload: dict[str, Any] | None) -> bool:
        """Wake a session whose in-flight user turn was cut off by an abnormal restart.

        The durable marker is the transcript row (`_transcript_state=interrupted`), so
        this lane only owns the in-memory enqueue and wake request. A later boot that
        still sees the interrupted row re-enqueues the same dedupe key.
        """
        normalized = dict(payload or {})
        session_id = str(normalized.get("session_id") or "").strip()
        turn_id = str(normalized.get("turn_id") or "").strip()
        if not session_id or not turn_id:
            return False
        normalized["event_reason"] = "turn_interrupted"
        normalized["reason"] = "turn_interrupted"
        dedupe_key = str(
            normalized.get("dedupe_key") or f"turn-interrupted:{session_id}:{turn_id}"
        ).strip()
        event = self._events.enqueue(
            session_id=session_id,
            source="frontdoor",
            reason="turn_interrupted",
            dedupe_key=dedupe_key,
            payload=normalized,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_task_stall_payload(self, payload: dict[str, Any] | None) -> bool:
        normalized_payload = normalize_task_stall_payload(payload)
        session_id = str(normalized_payload.get("session_id") or "").strip()
        task_id = str(normalized_payload.get("task_id") or "").strip()
        bucket_minutes = int(normalized_payload.get("bucket_minutes") or 0)
        dedupe_key = str(
            normalized_payload.get("dedupe_key")
            or f"task-stall:{task_id}:{bucket_minutes}:{normalized_payload.get('last_visible_output_at') or ''}"
        ).strip()
        if not session_id or not task_id or bucket_minutes <= 0:
            return False
        service = self._main_task_service
        classify_reason = getattr(service, "classify_task_stall_reason", None) if service is not None else None
        if callable(classify_reason):
            try:
                current_reason = str(classify_reason(task_id) or "").strip().lower() or TASK_STALL_REASON_SUSPECTED_STALL
                normalized_payload["reason"] = current_reason
                if current_reason != TASK_STALL_REASON_SUSPECTED_STALL:
                    self._ack_task_stall_dedupe_key(dedupe_key)
                    return False
            except Exception:
                logger.debug("task stall actionability check skipped for {}", task_id)
        event = self._events.enqueue(
            session_id=session_id,
            source="main_runtime",
            reason="task_stall",
            dedupe_key=dedupe_key,
            payload=dict(normalized_payload),
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_task_distribution_error_payload(self, payload: dict[str, Any] | None) -> bool:
        normalized_payload = normalize_task_distribution_error_payload(payload)
        session_id = str(normalized_payload.get("session_id") or "").strip()
        task_id = str(normalized_payload.get("task_id") or "").strip()
        dedupe_key = str(normalized_payload.get("dedupe_key") or "").strip()
        if not session_id or not task_id or not dedupe_key:
            return False
        # notice_kind=skipped 走独立的 event_reason：分发已完成、任务没暂停，提示词与失败态
        # 不是一套（把降级说成失败暂停会诱导模型不再重投）。
        reason = (
            "task_distribution_skipped"
            if str(normalized_payload.get("notice_kind") or "").strip().lower() == "skipped"
            else "task_distribution_error"
        )
        event = self._events.enqueue(
            session_id=session_id,
            source="main_runtime",
            reason=reason,
            dedupe_key=dedupe_key,
            payload=dict(normalized_payload),
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(session_id, delay_s=0.25)
        return True

    def enqueue_task_node_error_payload(self, session_id: str, items: list[dict[str, Any]] | dict[str, Any] | None) -> bool:
        key = str(session_id or '').strip()
        if not key:
            return False
        raw_items = items.get('items') if isinstance(items, dict) else items
        if isinstance(raw_items, dict):
            raw_items = [raw_items]
        accepted = False
        for raw_item in list(raw_items or []):
            if not isinstance(raw_item, dict):
                continue
            task_id = str(raw_item.get('task_id') or '').strip()
            node_id = str(raw_item.get('node_id') or '').strip()
            pause_row_id = int(raw_item.get('pause_row_id') or raw_item.get('id') or 0)
            if not task_id or not node_id:
                continue
            dedupe_key = str(raw_item.get('dedupe_key') or f'node-error:{task_id}:{node_id}:{pause_row_id}').strip()
            payload = {
                **dict(raw_item),
                'task_id': task_id,
                'node_id': node_id,
                'pause_row_id': pause_row_id,
                'event_reason': 'task_node_error',
                'dedupe_key': dedupe_key,
            }
            event = self._events.enqueue(
                session_id=key,
                source='main_runtime',
                reason='task_node_error',
                dedupe_key=dedupe_key,
                payload=payload,
                delay_seconds=0.0,
            )
            if event is not None:
                accepted = True
        if accepted and self._started:
            self._wake.request(key, delay_s=0.25)
        return accepted

    def enqueue_frontdoor_node_message_payload(
        self,
        session_id: str,
        item: dict[str, Any] | None,
    ) -> bool:
        key = str(session_id or '').strip()
        raw = dict(item or {})
        message_id = str(raw.get('message_id') or '').strip()
        if not key or not message_id:
            return False
        dedupe_key = str(raw.get('dedupe_key') or f'frontdoor-node-message:{message_id}').strip()
        payload = {
            **raw,
            'message_id': message_id,
            'event_reason': 'frontdoor_node_message',
            'dedupe_key': dedupe_key,
        }
        event = self._events.enqueue(
            session_id=key,
            source='main_runtime',
            reason='frontdoor_node_message',
            dedupe_key=dedupe_key,
            payload=payload,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(key, delay_s=0.25)
        return True

    def enqueue_session_message_payload(
        self,
        session_id: str,
        item: dict[str, Any] | None,
    ) -> bool:
        """Peer-session inbox lane. 每条 pending 行都入队并请求唤醒。

        暂停闸在扫描器侧（行留 pending）。
        """
        key = str(session_id or '').strip()
        raw = dict(item or {})
        message_id = str(raw.get('message_id') or '').strip()
        if not key or not message_id:
            return False
        dedupe_key = str(raw.get('dedupe_key') or f'session-message:{message_id}').strip()
        payload = {
            **raw,
            'message_id': message_id,
            'event_reason': 'session_message',
            'dedupe_key': dedupe_key,
        }
        event = self._events.enqueue(
            session_id=key,
            source='session_link',
            reason='session_message',
            dedupe_key=dedupe_key,
            payload=payload,
            delay_seconds=0.0,
        )
        if event is None:
            return False
        if self._started:
            self._wake.request(key, delay_s=0.25)
        return True

    @staticmethod
    def _float_value(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def _int_value(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return int(default)

    def _refresh_task_stall_events(
        self,
        events: list[SessionHeartbeatEvent],
    ) -> tuple[list[SessionHeartbeatEvent], set[str]]:
        service = self._main_task_service
        refreshed: list[SessionHeartbeatEvent] = []
        discarded_event_ids: set[str] = set()
        grouped: dict[str, list[SessionHeartbeatEvent]] = {}
        for event in events:
            if str(event.reason or "").strip().lower() != "task_stall":
                refreshed.append(event)
                continue
            task_id = str((event.payload or {}).get("task_id") or "").strip()
            if not task_id:
                discarded_event_ids.add(event.event_id)
                continue
            grouped.setdefault(task_id, []).append(event)
        for task_id, bucket_events in grouped.items():
            bucket_events.sort(
                key=lambda item: (
                    int((item.payload or {}).get("bucket_minutes") or 0),
                    str(item.created_at or ""),
                    str(item.event_id or ""),
                ),
                reverse=True,
            )
            latest = bucket_events[0]
            discarded_event_ids.update(event.event_id for event in bucket_events[1:])
            task = service.get_task(task_id) if service is not None and hasattr(service, "get_task") else None
            if task is None:
                discarded_event_ids.add(latest.event_id)
                continue
            runtime_state = getattr(getattr(service, "log_service", None), "read_runtime_state", lambda _task_id: None)(task_id) or {}
            current_reason = TASK_STALL_REASON_SUSPECTED_STALL
            classify_reason = getattr(service, "classify_task_stall_reason", None)
            if callable(classify_reason):
                try:
                    current_reason = str(classify_reason(task_id, runtime_state=runtime_state) or "").strip().lower()
                    if current_reason != TASK_STALL_REASON_SUSPECTED_STALL:
                        discarded_event_ids.add(latest.event_id)
                        continue
                except Exception:
                    discarded_event_ids.add(latest.event_id)
                    continue
            else:
                if str(getattr(task, "status", "") or "").strip().lower() != "in_progress":
                    discarded_event_ids.add(latest.event_id)
                    continue
                if bool(getattr(task, "is_paused", False)) or bool(getattr(task, "pause_requested", False)):
                    discarded_event_ids.add(latest.event_id)
                    continue
                if bool(getattr(task, "cancel_requested", False)):
                    discarded_event_ids.add(latest.event_id)
                    continue
                if bool(runtime_state.get("paused")) or bool(runtime_state.get("pause_requested")):
                    discarded_event_ids.add(latest.event_id)
                    continue
                if bool(runtime_state.get("cancel_requested")):
                    discarded_event_ids.add(latest.event_id)
                    continue
            # 运行中工具仍在其统一超时截止时间内时，静默是预期行为（节点按要求等待
            # 工具完成），任务并非失速；此时入队的失速事件已过期，直接丢弃，避免误报。
            tool_deadline = running_tool_deadline(runtime_state)
            if tool_deadline is not None and tool_deadline > datetime.now(timezone.utc):
                discarded_event_ids.add(latest.event_id)
                continue
            last_visible_output_at = str(
                runtime_state.get("last_visible_output_at")
                or (latest.payload or {}).get("last_visible_output_at")
                or getattr(task, "created_at", "")
                or ""
            ).strip()
            # 与失速判定同一静默锚点：运行中工具截止时间晚于最近可见输出时以截止时间计。
            silence_start = effective_silence_start(runtime_state, last_visible_output_at)
            baseline_iso = silence_start.isoformat() if silence_start is not None else last_visible_output_at
            current_bucket = stall_bucket_minutes(baseline_iso)
            payload_bucket = int((latest.payload or {}).get("bucket_minutes") or 0)
            if current_bucket <= 0 or current_bucket < payload_bucket:
                discarded_event_ids.add(latest.event_id)
                continue
            detail = service.get_task_detail_payload(task_id, mark_read=False) if hasattr(service, "get_task_detail_payload") else {}
            origin_session_id = (
                str(service._task_origin_session_id(task) or "").strip()
                if hasattr(service, "_task_origin_session_id")
                else str(getattr(task, "session_id", "") or "").strip()
            ) or "web:shared"
            latest.payload = normalize_task_stall_payload(
                {
                    **dict(latest.payload or {}),
                    "task_id": task_id,
                    "session_id": str((latest.payload or {}).get("session_id") or origin_session_id).strip() or "web:shared",
                    "title": str((latest.payload or {}).get("title") or getattr(task, "title", "") or task_id).strip() or task_id,
                    "reason": current_reason,
                    "stalled_minutes": stalled_minutes_since(baseline_iso),
                    "bucket_minutes": current_bucket,
                    # 时长与展示锚点必须同源：这里曾经写原始 meta 值，而上面两行的读数从
                    # `baseline_iso`（运行中工具截止时间晚于最近可见输出时用它）算出，于是束里
                    # 同时印「最后可见输出 17:24:11」与「已静默 130 分钟」两个互相算不出的数，
                    # 也与入队时按 baseline 建的去重键不一致。发射侧本来就写 baseline。
                    "last_visible_output_at": baseline_iso,
                    "brief_text": str((latest.payload or {}).get("brief_text") or getattr(task, "brief_text", "") or "").strip(),
                    "latest_node_summary": (
                        service._task_stall_latest_node_summary(detail)
                        if hasattr(service, "_task_stall_latest_node_summary")
                        else str((latest.payload or {}).get("latest_node_summary") or "").strip()
                    ),
                    "runtime_summary_excerpt": (
                        service._task_stall_runtime_summary(detail)
                        if hasattr(service, "_task_stall_runtime_summary")
                        else str((latest.payload or {}).get("runtime_summary_excerpt") or "").strip()
                    ),
                    "perf_window_summary": (
                        service._perf_stall_window_summary(baseline_iso)
                        if hasattr(service, "_perf_stall_window_summary")
                        else str((latest.payload or {}).get("perf_window_summary") or "").strip()
                    ),
                }
            )
            if not latest.payload:
                discarded_event_ids.add(latest.event_id)
                continue
            refreshed.append(latest)
        return refreshed, discarded_event_ids

    def clear_session(self, session_id: str) -> None:
        key = str(session_id or "").strip()
        if not key:
            return
        queued_events = self._events.peek(key)
        if queued_events:
            removed = self._events.pop_many(key, event_ids={event.event_id for event in queued_events})
            self._ack_task_terminal_events(removed)
            self._ack_task_stall_events(removed)
        self._events.clear_session(key)
        self._wake.clear_session(key)
        self._task_node_error_failure_streaks.pop(key, None)
        task = self._prompt_tasks.pop(key, None)
        if task is not None:
            task.cancel()

    def _set_task_terminal_rejection_reason(self, dedupe_key: str, reason: str) -> None:
        key = str(dedupe_key or "").strip()
        if not key:
            return
        normalized_reason = str(reason or "").strip()
        if normalized_reason:
            self._task_terminal_rejection_reasons[key] = normalized_reason
            return
        self._task_terminal_rejection_reasons.pop(key, None)

    def task_terminal_rejection_reason(self, dedupe_key: str) -> str:
        key = str(dedupe_key or "").strip()
        if not key:
            return ""
        return str(self._task_terminal_rejection_reasons.get(key) or "").strip()

    def replay_pending_outbox(self, *, session_id: str | None = None, limit: int = 500) -> dict[str, int]:
        store = getattr(self._main_task_service, "store", None)
        if store is None:
            return {"task_terminal": 0, "task_stall": 0, "tool_job": 0}

        normalized_session_id = str(session_id or "").strip()
        replayed_terminal = 0
        replayed_stall = 0
        replayed_tool_job = 0
        max_items = max(1, int(limit or 500))

        list_task_terminal = getattr(store, "list_pending_task_terminal_outbox", None)
        mark_enqueue_result = getattr(store, "mark_task_terminal_outbox_enqueue_result", None)
        if callable(list_task_terminal):
            for entry in list_task_terminal(limit=max_items):
                payload = dict(entry.get("payload") or {})
                payload_session_id = str(payload.get("session_id") or entry.get("session_id") or "").strip()
                if normalized_session_id and payload_session_id != normalized_session_id:
                    continue
                dedupe_key = str(payload.get("dedupe_key") or entry.get("dedupe_key") or "").strip()
                accepted = self.enqueue_task_terminal_payload(payload)
                rejected_reason = self.task_terminal_rejection_reason(dedupe_key)
                if callable(mark_enqueue_result) and dedupe_key:
                    try:
                        mark_enqueue_result(
                            dedupe_key,
                            accepted=accepted,
                            rejected_reason=rejected_reason,
                            updated_at=now_iso(),
                        )
                    except Exception:
                        logger.debug("task terminal enqueue result mark skipped for {}", dedupe_key)
                if accepted:
                    replayed_terminal += 1

        list_task_stall = getattr(store, "list_pending_task_stall_outbox", None)
        if callable(list_task_stall):
            for entry in list_task_stall(limit=max_items):
                payload = dict(entry.get("payload") or {})
                payload_session_id = str(payload.get("session_id") or entry.get("session_id") or "").strip()
                if normalized_session_id and payload_session_id != normalized_session_id:
                    continue
                if self.enqueue_task_stall_payload(payload):
                    replayed_stall += 1

        list_tool_job = getattr(store, "list_pending_tool_job_outbox", None)
        mark_tool_job_result = getattr(store, "mark_tool_job_outbox_enqueue_result", None)
        if callable(list_tool_job):
            for entry in list_tool_job(limit=max_items):
                payload = dict(entry.get("payload") or {})
                payload_session_id = str(payload.get("session_id") or entry.get("session_id") or "").strip()
                if normalized_session_id and payload_session_id != normalized_session_id:
                    continue
                dedupe_key = str(payload.get("dedupe_key") or entry.get("dedupe_key") or "").strip()
                accepted = self.enqueue_tool_job(payload)
                if accepted and callable(mark_tool_job_result) and dedupe_key:
                    try:
                        mark_tool_job_result(
                            dedupe_key,
                            accepted=True,
                            rejected_reason="",
                            updated_at=now_iso(),
                        )
                    except Exception:
                        logger.debug("tool job enqueue result mark skipped for {}", dedupe_key)
                if accepted:
                    replayed_tool_job += 1

        return {
            "task_terminal": replayed_terminal,
            "task_stall": replayed_stall,
            "tool_job": replayed_tool_job,
        }

    async def _outbox_replay_loop(self) -> None:
        """周期重放 pending outbox：不依赖重启的投递保底。"""
        while True:
            await asyncio.sleep(OUTBOX_REPLAY_INTERVAL_SECONDS)
            try:
                replayed = self.replay_pending_outbox()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("periodic outbox replay failed")
                continue
            if any(int(value or 0) for value in replayed.values()):
                logger.info("periodic outbox replay: {}", replayed)

    def _session_manual_pause_waiting_reason(
        self,
        session_id: str,
        *,
        runtime_session: Any | None = None,
        persisted_session: Any | None = None,
    ) -> bool:
        _ = session_id, runtime_session, persisted_session
        return False

    def _session_exists(self, session_id: str) -> bool:
        get_path = getattr(self._session_manager, "get_path", None)
        if not callable(get_path):
            return False
        try:
            return bool(get_path(session_id).exists())
        except Exception:
            return False

    @staticmethod
    def _task_node_error_events(events: list[SessionHeartbeatEvent]) -> list[SessionHeartbeatEvent]:
        return [
            event
            for event in list(events or [])
            if str(event.reason or "").strip().lower() == "task_node_error"
        ]

    @staticmethod
    def _task_node_error_escalation_text(events: list[SessionHeartbeatEvent]) -> str:
        """连续失败达到上限后向用户报告、请其裁决的文案（取代旧的"避免反复打扰"放弃文案）。"""
        task_ids: list[str] = []
        node_lines: list[str] = []
        seen_nodes: set[str] = set()
        for event in list(events or []):
            if str(event.reason or "").strip().lower() != "task_node_error":
                continue
            payload = dict(event.payload or {})
            task_id = str(payload.get("task_id") or "").strip()
            node_id = str(payload.get("node_id") or "").strip()
            if task_id and task_id not in task_ids:
                task_ids.append(task_id)
            if node_id and node_id not in seen_nodes:
                seen_nodes.add(node_id)
                node_title = str(payload.get("node_title") or "").strip() or node_id
                node_lines.append(f"  - {node_id}：{node_title}")
        joined_tasks = "、".join(task_ids) or "未知任务"
        nodes_block = "\n".join(node_lines) or "  - 未知节点"
        return (
            f"这些节点已经连续 {_TASK_NODE_ERROR_MAX_CONSECUTIVE_FAILURES} 次无法启动，"
            f"是否判为失败让任务继续进行？任务：{joined_tasks}。这些节点的任务分别为：\n{nodes_block}\n"
            "你可以回复让我继续重试、或判失败让父流程继续，也可在任务面板对节点执行 resume/fail。"
        )

    def _heartbeat_node_retry_store(self) -> Any:
        return getattr(self._main_task_service, "store", None)

    @staticmethod
    def _node_error_backoff_seconds(consecutive_failures: int) -> float:
        """退避：1→2→4→5→5 分钟（翻倍封顶 5 分钟）。"""
        count = max(1, int(consecutive_failures or 1))
        delay = _NODE_ERROR_BACKOFF_BASE_SECONDS * (2.0 ** (count - 1))
        return min(_NODE_ERROR_BACKOFF_CAP_SECONDS, delay)

    def _record_node_error_failures(self, events: list[SessionHeartbeatEvent], session_key: str) -> tuple[int, float, bool]:
        """按 node 持久递增连续失败计数，返回 (本批最大计数, 应退避秒数, 是否刚跨入升级)。

        store 不可用时退回内存计数保底（不阻断重投）。计数**不因 give-up 清零**，只有
        `_reset_node_error_retry_state`（模型成功响应）才清零。"刚跨入升级"仅在本次递增
        使某节点从 <上限 跨到 >=上限 时为真，用于让运行时通知只落一次、不每轮刷屏。
        """
        node_error_events = self._task_node_error_events(events)
        store = self._heartbeat_node_retry_store()
        record = getattr(store, "record_heartbeat_node_failure", None)
        get_state = getattr(store, "get_heartbeat_node_retry_state", None)
        cap = _TASK_NODE_ERROR_MAX_CONSECUTIVE_FAILURES
        if not callable(record):
            streak = int(self._task_node_error_failure_streaks.get(session_key, 0)) + 1
            self._task_node_error_failure_streaks[session_key] = streak
            return streak, self._node_error_backoff_seconds(streak), streak == cap
        max_count = 0
        max_delay = _NODE_ERROR_BACKOFF_BASE_SECONDS
        just_escalated = False
        seen_nodes: set[str] = set()
        for event in node_error_events:
            payload = dict(event.payload or {})
            node_id = str(payload.get("node_id") or "").strip()
            task_id = str(payload.get("task_id") or "").strip()
            if not node_id or node_id in seen_nodes:
                # 同一批里同一 node 可能有多个事件（重新暂停时旧事件尚未出队），
                # 每个 node 每轮只递增一次，避免重复计数。
                continue
            seen_nodes.add(node_id)
            # 先读现有计数，算出递增后的计数与退避，再单次写入（record 内部会 +1，
            # 故这里预读的 existing 仅用于计算 next_eligible_at / escalated / 跨入判定）。
            existing_count = 0
            if callable(get_state):
                try:
                    existing = get_state(node_id) or {}
                    existing_count = int(existing.get("consecutive_failures") or 0)
                except Exception:
                    existing_count = 0
            new_count = existing_count + 1
            delay = self._node_error_backoff_seconds(new_count)
            next_eligible_at = (datetime.now().astimezone() + timedelta(seconds=delay)).isoformat(timespec="seconds")
            try:
                count = int(record(
                    node_id,
                    task_id=task_id,
                    session_id=session_key,
                    next_eligible_at=next_eligible_at,
                    escalated=new_count >= cap,
                ) or 0)
            except Exception:
                logger.debug("record_heartbeat_node_failure failed for {}", node_id)
                count = new_count
            if existing_count < cap <= new_count:
                just_escalated = True
            max_count = max(max_count, count or new_count)
            max_delay = max(max_delay, delay)
        if max_count == 0:
            # 事件里没有可用 node_id，退回内存计数保底
            streak = int(self._task_node_error_failure_streaks.get(session_key, 0)) + 1
            self._task_node_error_failure_streaks[session_key] = streak
            return streak, self._node_error_backoff_seconds(streak), streak == cap
        self._task_node_error_failure_streaks.pop(session_key, None)
        return max_count, max_delay, just_escalated

    def _reset_node_error_retry_state(self, events: list[SessionHeartbeatEvent], session_key: str) -> None:
        """模型成功响应该批事件后，按 node 粒度清零持久计数（不影响其他节点）。"""
        self._task_node_error_failure_streaks.pop(session_key, None)
        store = self._heartbeat_node_retry_store()
        reset = getattr(store, "reset_heartbeat_node_retry_state", None)
        if not callable(reset):
            return
        for event in self._task_node_error_events(events):
            node_id = str((event.payload or {}).get("node_id") or "").strip()
            if not node_id:
                continue
            try:
                reset(node_id)
            except Exception:
                logger.debug("reset_heartbeat_node_retry_state failed for {}", node_id)

    def _task_stall_delivery_index(self, task_id: str, anchor: str) -> int:
        """同一次静默窗口里这份通知是第几次送达（读数缺失时返回 0 = 不印这行）。

        计数与它所属的静默锚点成对存放在任务运行元数据里：锚点一变（节点重新产出可见输出、
        或任务级 pause/resume 之后重新静默）就是新一次窗口，从 1 重起，不需要额外的清零通路。
        这里只**读** `stored + 1`，写发生在注入成功那一刻（`_record_task_stall_deliveries`），
        所以注入失败重投时同一份通知仍是同一个序号。
        """
        clean_task = str(task_id or "").strip()
        clean_anchor = str(anchor or "").strip()
        if not clean_task or not clean_anchor:
            return 0
        service = self._main_task_service
        reader = getattr(getattr(service, "log_service", None), "read_task_runtime_meta", None)
        if not callable(reader):
            return 0
        try:
            meta = dict(reader(clean_task) or {})
        except Exception:
            return 0
        if str(meta.get("stall_notice_anchor") or "").strip() != clean_anchor:
            return 1
        try:
            return max(0, int(meta.get("stall_delivery_count") or 0)) + 1
        except (TypeError, ValueError):
            return 1

    def _record_task_stall_deliveries(self, events: list[SessionHeartbeatEvent]) -> None:
        """把本轮渲染出的送达序号落账；只在成功注入这一处调用。

        best-effort：写失败绝不阻断注入收尾（这条读数不是投递的前置条件），只留日志。
        """
        service = self._main_task_service
        writer = getattr(getattr(service, "log_service", None), "update_task_runtime_meta", None)
        if not callable(writer):
            return
        for event in list(events or []):
            if str(event.reason or "").strip().lower() != "task_stall":
                continue
            payload = dict(event.payload or {})
            task_id = str(payload.get("task_id") or "").strip()
            anchor = str(payload.get("last_visible_output_at") or "").strip()
            # 与渲染侧同一次读：本轮注入的那份束印的是第 index 次，落账就写 index。
            # 注入失败重投时读数不变，所以序号不会跳号。
            index = self._task_stall_delivery_index(task_id, anchor)
            if index <= 0:
                continue
            try:
                writer(task_id, stall_notice_anchor=anchor, stall_delivery_count=index)
            except Exception:
                logger.debug("stall delivery record skipped for %s", task_id)

    def _enrich_event_payload_for_lane(self, event: SessionHeartbeatEvent) -> dict[str, Any]:
        """给事件 payload 附上重试状态，供 prompt_lane 渲染进事件束（计划 2.4）。

        对 task_node_error 事件，从 heartbeat_node_retry_state 读连续失败计数/时间戳，从
        task_error_logs（复用 d87ba2eb 的 list_task_node_error_logs）读历史错误，让模型知道
        "这是第几次、上次何时、下次何时可重试、之前报过什么"，而不是每轮都以为是第一次。
        store 不可用或读取失败时静默跳过富化（事件束退回原始渲染，不阻断投递）。
        """
        payload = {**dict(event.payload or {}), "event_reason": str(event.reason or "").strip()}
        reason = str(event.reason or "").strip().lower()
        if reason == "task_stall":
            payload["delivery_index"] = self._task_stall_delivery_index(
                str(payload.get("task_id") or ""),
                str(payload.get("last_visible_output_at") or ""),
            )
            return payload
        if reason != "task_node_error":
            return payload
        node_id = str(payload.get("node_id") or "").strip()
        task_id = str(payload.get("task_id") or "").strip()
        if not node_id:
            return payload
        store = self._heartbeat_node_retry_store()
        cap = _TASK_NODE_ERROR_MAX_CONSECUTIVE_FAILURES
        state: dict[str, Any] = {}
        get_state = getattr(store, "get_heartbeat_node_retry_state", None)
        if callable(get_state):
            try:
                state = dict(get_state(node_id) or {})
            except Exception:
                state = {}
        attempt = int(state.get("consecutive_failures") or 0)
        payload["retry_attempt"] = attempt
        payload["retry_cap"] = cap
        payload["retry_last_attempt_at"] = format_local_timestamp(state.get("last_attempt_at"))
        payload["retry_next_eligible_at"] = format_local_timestamp(state.get("next_eligible_at"))
        payload["retry_escalated"] = bool(attempt >= cap or int(state.get("escalated") or 0))
        list_logs = getattr(store, "list_task_node_error_logs", None)
        if callable(list_logs) and task_id:
            try:
                logs = list(list_logs(task_id, node_id) or [])
            except Exception:
                logs = []
            previous: list[dict[str, str]] = []
            seen: set[str] = set()
            for record in reversed(logs):
                if str(getattr(record, "kind", "failure") or "failure").strip().lower() != "failure":
                    continue
                text = str(getattr(record, "error_text", "") or "").strip()
                if not text:
                    continue
                dedupe = text[:120]
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                previous.append({
                    "at": format_local_timestamp(getattr(record, "created_at", "")),
                    "text": text[:300],
                })
                if len(previous) >= 3:
                    break
            if previous:
                payload["previous_errors"] = previous
        return payload

    async def _emit_node_error_escalation(
        self,
        key: str,
        node_error_events: list[SessionHeartbeatEvent],
        persisted_session: Any,
        heartbeat_turn_id: str,
    ) -> None:
        """连续失败达到上限时，落一条请用户裁决的可见说明（只在刚跨入升级时调用一次）。

        这是"模型不可用"时的兜底通知——升级提示词（prompt_lane）要等模型能响应才生效，
        而本条由运行时直接发出，配额死掉时也能让用户看到节点卡住、需要裁决。
        """
        escalation_text = self._task_node_error_escalation_text(node_error_events)
        # 落盘失败（如磁盘满 Errno 28）不得阻断升级通知：消息此刻已 append 进内存
        # session（下一次成功 save 会连带写出），而渠道推送与 CEO final 都是内存
        # 链路，与这次写盘无关。该异常曾直接穿透 wake 任务把它杀死，导致磁盘满
        # 期间升级消息静默丢失、渠道端永远收不到裁决请求。
        reply_already_persisted = False
        try:
            reply_already_persisted = self._persist_assistant_reply(
                key,
                text=escalation_text,
                task_ids=[str((event.payload or {}).get("task_id") or "").strip() for event in node_error_events],
                reason="task_node_error_escalation",
                turn_id=heartbeat_turn_id,
            )
        except Exception:
            logger.exception("heartbeat escalation reply persist failed for {}; notifying anyway", key)
        if not reply_already_persisted:
            self._publish_ceo(
                key,
                "ceo.reply.final",
                self._build_heartbeat_final_payload(
                    key,
                    text=escalation_text,
                    turn_id=heartbeat_turn_id,
                ),
            )
        await self._notify_reply(key, escalation_text)

    def _handle_non_node_error_failure(self, key: str, events: list[SessionHeartbeatEvent]) -> float | None:
        """非 node_error 事件（stall/task_terminal）失败时的有界退避（计划 2.2）。

        旧实现是固定 `return 10.0` 无限重投。这里改为按 (session, reasons) 计数 + 退避
        1→5min，连续达到上限后出队本批事件、停止重投，避免无 node_error 时的无限循环。
        """
        reasons = tuple(sorted({str(event.reason or "").strip().lower() or "heartbeat" for event in events}))
        streak_key = (key, reasons)
        streak = int(self._non_node_error_failure_streaks.get(streak_key, 0)) + 1
        self._non_node_error_failure_streaks[streak_key] = streak
        cap = _TASK_NODE_ERROR_MAX_CONSECUTIVE_FAILURES
        if streak < cap:
            return self._node_error_backoff_seconds(streak)
        self._non_node_error_failure_streaks.pop(streak_key, None)
        event_ids = {event.event_id for event in events}
        popped = self._events.pop_many(key, event_ids=event_ids)
        self._ack_task_terminal_events(popped)
        self._ack_task_stall_events(popped)
        logger.warning(
            "heartbeat non-node-error give up after {} consecutive failures for {} ({})",
            streak,
            key,
            ", ".join(reasons),
        )
        remaining_events = self._events.peek_ready(key)
        return self._node_error_backoff_seconds(1) if remaining_events else None

    @staticmethod
    def _task_terminal_events(events: list[SessionHeartbeatEvent]) -> list[SessionHeartbeatEvent]:
        return [
            event
            for event in list(events or [])
            if str(event.reason or "").strip().lower() == "task_terminal"
        ]

    def _consume_heartbeat_events_at_injection(
        self,
        key: str,
        events: list[SessionHeartbeatEvent],
        persisted_session: Any,
        *,
        record_stall_deliveries: bool = True,
    ) -> None:
        """事件束已进入上下文后的唯一消费点。

        队列、outbox、扫描器源表、会话 dedupe key 都从这里派生。此后模型再失败
        也不会回到这里；下一次投递只能由新 event key 触发。
        """
        if not events:
            return
        event_ids = {event.event_id for event in events}
        self._events.consume_many(key, event_ids=event_ids)
        self._ack_task_terminal_events(events)
        self._ack_task_stall_events(events)
        if record_stall_deliveries:
            self._record_task_stall_deliveries(events)
        self._ack_tool_job_events(events)
        store = getattr(self._main_task_service, "store", None)
        for event in events:
            reason = str(event.reason or "").strip().lower()
            payload = dict(event.payload or {})
            try:
                if reason == "frontdoor_node_message":
                    mark = getattr(store, "mark_frontdoor_node_message_consumed", None)
                    message_id = str(payload.get("message_id") or "").strip()
                    if callable(mark) and message_id:
                        mark(message_id, consumed_at=now_iso())
                elif reason == "session_message":
                    mark = getattr(store, "mark_frontdoor_session_message_consumed", None)
                    message_id = str(payload.get("message_id") or "").strip()
                    if callable(mark) and message_id:
                        mark(message_id, consumed_at=now_iso())
                elif reason == "task_node_error":
                    mark = getattr(store, "mark_task_node_pause_delivered", None)
                    pause_id = int(payload.get("pause_row_id") or 0)
                    if callable(mark) and pause_id > 0:
                        mark(pause_id)
                elif reason == "channel_digest":
                    n_end = int(payload.get("n_end") or 0)
                    if n_end > 0:
                        from g3ku.qq_official.group_history import (
                            GroupHistoryStore,
                            group_history_root,
                        )

                        GroupHistoryStore(
                            root=group_history_root(key, create=True),
                            session_key=key,
                        ).mark_consumed(n_end)
                elif reason == "external_event":
                    event_id = str(payload.get("event_id") or "").strip()
                    subscription_id = str(payload.get("subscription_id") or "").strip()
                    mark = getattr(store, "mark_external_event_status", None) if store is not None else None
                    if callable(mark) and event_id:
                        mark(
                            event_id,
                            status="injected",
                            detail={
                                "stage": "injected",
                                "target_kind": "session",
                                "target_session_key": key,
                                "at": now_iso(),
                            },
                            updated_at=now_iso(),
                        )
                    touch = getattr(store, "touch_event_subscription", None) if store is not None else None
                    if callable(touch) and subscription_id:
                        touch(
                            subscription_id,
                            updated_at=now_iso(),
                            last_delivery_error="",
                        )
            except Exception:
                logger.exception(
                    "heartbeat source consume failed at injection for {} reason={} key={}",
                    key,
                    reason,
                    getattr(event, "dedupe_key", ""),
                )
        # 注入即消费：旧的重投计数不再适用于这批事件，下一次同 node/同 reason 的新事件
        # 从干净预算开始。模型失败不会走到这里，因此不会把旧计数留成高水位。
        self._reset_node_error_retry_state(events, key)
        self._non_node_error_failure_streaks.pop(
            (key, tuple(sorted({str(event.reason or "").strip().lower() or "heartbeat" for event in events}))),
            None,
        )
        logger.info(
            "heartbeat events consumed at injection: session={} events={}",
            key,
            ",".join(
                f"{event.reason}:{getattr(event, 'dedupe_key', '')}" for event in events
            ),
        )

    def _ack_task_terminal_events(self, events: list[SessionHeartbeatEvent]) -> None:
        task_events = self._task_terminal_events(events)
        if not task_events:
            return
        store = getattr(getattr(self._main_task_service, "store", None), "mark_task_terminal_outbox_delivered", None)
        if not callable(store):
            return
        delivered_at = now_iso()
        for event in task_events:
            dedupe_key = str(event.dedupe_key or "").strip()
            if not dedupe_key:
                continue
            try:
                store(dedupe_key, delivered_at=delivered_at)
            except Exception:
                logger.debug("task terminal outbox ack skipped for {}", dedupe_key)

    @staticmethod
    def _task_stall_events(events: list[SessionHeartbeatEvent]) -> list[SessionHeartbeatEvent]:
        return [
            event
            for event in list(events or [])
            if str(event.reason or "").strip().lower() == "task_stall"
        ]

    def _ack_task_stall_events(self, events: list[SessionHeartbeatEvent]) -> None:
        stall_events = self._task_stall_events(events)
        if not stall_events:
            return
        store = getattr(getattr(self._main_task_service, "store", None), "mark_task_stall_outbox_delivered", None)
        if not callable(store):
            return
        delivered_at = now_iso()
        for event in stall_events:
            dedupe_key = str(event.dedupe_key or "").strip()
            if not dedupe_key:
                continue
            try:
                store(dedupe_key, delivered_at=delivered_at)
            except Exception:
                logger.debug("task stall outbox ack skipped for {}", dedupe_key)

    def _ack_task_stall_dedupe_key(self, dedupe_key: str) -> None:
        key = str(dedupe_key or "").strip()
        if not key:
            return
        store = getattr(getattr(self._main_task_service, "store", None), "mark_task_stall_outbox_delivered", None)
        if not callable(store):
            return
        try:
            store(key, delivered_at=now_iso())
        except Exception:
            logger.debug("task stall outbox ack skipped for {}", key)

    @staticmethod
    def _tool_job_events(events: list[SessionHeartbeatEvent]) -> list[SessionHeartbeatEvent]:
        return [
            event
            for event in list(events or [])
            if str(event.reason or "").strip().lower() == "tool_job"
        ]

    def _ack_tool_job_events(self, events: list[SessionHeartbeatEvent]) -> None:
        tool_job_events = self._tool_job_events(events)
        if not tool_job_events:
            return
        store = getattr(getattr(self._main_task_service, "store", None), "mark_tool_job_outbox_delivered", None)
        if not callable(store):
            return
        delivered_at = now_iso()
        for event in tool_job_events:
            dedupe_key = str(event.dedupe_key or "").strip()
            if not dedupe_key:
                continue
            try:
                store(dedupe_key, delivered_at=delivered_at)
            except Exception:
                logger.debug("tool job outbox ack skipped for {}", dedupe_key)

    def _publish_ceo(self, session_id: str, event_type: str, data: dict[str, Any] | None = None) -> None:
        registry = getattr(self._main_task_service, "registry", None)
        if registry is None:
            return
        registry.publish_ceo(
            session_id,
            build_envelope(
                channel="ceo",
                session_id=session_id,
                seq=registry.next_ceo_seq(session_id),
                type=event_type,
                data=data or {},
            ),
        )

    def _persist_assistant_reply(
        self,
        session_id: str,
        *,
        text: str,
        task_ids: list[str],
        reason: str,
        task_results: list[dict[str, str]] | None = None,
        turn_id: str = "",
    ) -> bool:
        if not self._session_exists(session_id):
            return False
        # 心跳回复是模型原文：标记在转录、历史回放与刷新后的 web 渲染里都是不可读
        # 语法。与普通回合（`_persist_turn_transcript`）同一次确定性选图换成图片
        # markdown；没有标记时这一步什么都不做。
        from g3ku.stickers import render_marker_images

        text = render_marker_images(str(text or ""))
        session = self._session_manager.get_or_create(session_id)
        normalized_task_ids: list[str] = []
        for task_id in list(task_ids or []) + _extract_task_ids_from_text(text):
            task_id_text = str(task_id or "").strip()
            if not task_id_text or not task_id_text.startswith("task:") or task_id_text in normalized_task_ids:
                continue
            normalized_task_ids.append(task_id_text)
        normalized_results = [dict(item) for item in list(task_results or []) if isinstance(item, dict)]
        ensure_ceo_session_metadata(session)
        metadata_payload: dict[str, Any] = {
            "source": "heartbeat",
            "prompt_visible": True,
            "ui_visible": True,
            "reason": reason,
        }
        if normalized_task_ids:
            metadata_payload["task_ids"] = list(normalized_task_ids)
        if normalized_results:
            metadata_payload["task_results"] = [dict(item) for item in normalized_results]
        normalized_turn_id = str(turn_id or "").strip()
        existing_index: int | None = None
        if normalized_turn_id:
            for index in range(len(list(session.messages or [])) - 1, -1, -1):
                current = session.messages[index]
                if not isinstance(current, dict):
                    continue
                if str(current.get("role") or "").strip().lower() != "assistant":
                    continue
                current_turn_id = str(
                    current.get("turn_id")
                    or (
                        current.get("metadata", {}).get("_transcript_turn_id")
                        if isinstance(current.get("metadata"), dict)
                        else ""
                    )
                    or ""
                ).strip()
                if current_turn_id != normalized_turn_id:
                    continue
                existing_index = index
                break
        if existing_index is None:
            assistant_payload: dict[str, Any] = {"metadata": metadata_payload}
            if normalized_turn_id:
                assistant_payload["turn_id"] = normalized_turn_id
            session.add_message("assistant", str(text or "").strip(), **assistant_payload)
            reply_already_persisted = False
            reply_seq_changed = True
        else:
            existing = dict(session.messages[existing_index] or {})
            previous_text = str(existing.get("content") or "").strip()
            next_text = str(text or "").strip()
            existing["content"] = next_text
            if normalized_turn_id:
                existing["turn_id"] = normalized_turn_id
            merged_metadata = (
                dict(existing.get("metadata") or {})
                if isinstance(existing.get("metadata"), dict)
                else {}
            )
            merged_metadata.update(metadata_payload)
            existing["metadata"] = merged_metadata
            if not str(existing.get("timestamp") or "").strip():
                existing["timestamp"] = now_iso()
            session.messages[existing_index] = existing
            if hasattr(session, "updated_at"):
                session.updated_at = datetime.now()
            reply_already_persisted = True
            # 同 turn 同正文的覆盖只是重写同一行，不是「一条新回复」；正文真变了
            # （升级通知重写）才算，未读角标也就该亮。
            reply_seq_changed = previous_text != next_text
        if reply_seq_changed:
            try:
                bump_ceo_session_reply_seq(session)
            except Exception:
                logger.exception("reply_seq bump failed for heartbeat session {}", session_id)
        self._session_manager.save(session)
        # 心跳直接写盘车道同样要发布目录补丁：没人开着页面时也得出角标。
        from g3ku.runtime.ceo_catalog_publish import publish_ceo_session_patch

        publish_ceo_session_patch(session_id)
        return reply_already_persisted

    def _heartbeat_event_text_externalizer(self):
        """超限事件正文的外置注入点：全文写进 content store，返回 `content_open` 能取回的 ref。

        事件束对正文只做截断，而故障正文的关键句（该核对哪条记录、观测值是多少）写在后半
        段；取不到存储时返回空串，渲染面如实标"外置不可用"而不是给一个假 ref。
        """
        store = getattr(self._main_task_service, "content_store", None)
        persist = getattr(store, "summarize_for_storage", None)
        if not callable(persist):
            return None

        def _externalize(text: str, event: dict[str, Any]) -> str:
            payload = dict(event or {})
            runtime = {
                "task_id": str(payload.get("task_id") or "").strip(),
                "node_id": str(payload.get("node_id") or "").strip(),
                "session_key": str(payload.get("session_id") or "").strip(),
            }
            _summary, ref = persist(
                text,
                runtime=runtime,
                display_name="heartbeat event text",
                source_kind="heartbeat_event_text",
                force=True,
            )
            return str(ref or "").strip()

        return _externalize

    async def _run_session(self, session_id: str) -> float | None:
        """一次心跳唤醒，外加这条会话回到空闲时该做的收尾补发。

        排队补充消息的排水口原本只长在两个请求处理道里（网页 WS 的回合链、渠道
        ``/api/v1`` 的回合链），心跳唤醒没人提交回合，于是渠道消息在唤醒期间进来就只能
        挂在队列里读「本轮结束后发送」。静默轮让这件事变成永久：它不给渠道发
        ``reply.final``（``external_events`` 在登记与发布之前就 return），用户收不到东西
        也就不会发下一条，而那条排水道正是由下一条消息的回合链尾触发的。
        """
        next_delay = await self._run_heartbeat_wake(session_id)
        # 唤醒被取消（关机/重启）时上面那句会抛出，补发不会在收尾窗口里起新回合。
        await self._dispatch_queued_follow_ups_after_wake(session_id)
        return next_delay

    async def _dispatch_queued_follow_ups_after_wake(self, session_id: str) -> None:
        """唤醒结束时替这条会话把排队的补充消息起成一个回合（没有就什么都不做）。"""
        get_session = getattr(self._runtime_manager, "get", None)
        if not callable(get_session):
            return
        session = get_session(session_id)
        # 接棒任务归会话持有：唤醒只请求一次排水，不在这里内联等用户补发回合跑完。
        # 否则用户回复慢会把心跳自己的事件结算一起拖住（实盘多拖了约十分钟），
        # 而唤醒与用户回合本来就是两笔账。
        request_dispatch = getattr(session, "request_queued_follow_up_dispatch", None)
        if callable(request_dispatch):
            try:
                request_dispatch(source="heartbeat_wake")
            except Exception as exc:
                logger.debug(
                    "queued follow-up handoff request failed for {}: {}", session_id, exc
                )
            return
        dispatch = getattr(session, "dispatch_queued_follow_ups_if_idle", None)
        if not callable(dispatch):
            return
        try:
            result = dict(await dispatch(source="heartbeat_wake") or {})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("queued follow-up dispatch after heartbeat wake failed for {}: {}", session_id, exc)
            return
        dispatched = int(result.get("dispatched") or 0)
        if dispatched > 0:
            logger.info(
                "queued follow-ups dispatched after heartbeat wake: session={} dispatched={}",
                session_id,
                dispatched,
            )

    def _holds_group_reminder_for_follow_up(
        self,
        key: str,
        events: list[SessionHeartbeatEvent],
    ) -> bool:
        """群消息提醒要不要等排队的那条 follow-up。

        会话还有没被接走的补充消息时，提醒先不交：否则它会在在飞回合的下一跳先到，
        而 @ 本体要等工具边界后的下一回合才进来，模型可能先按提醒处理完。排队项被
        drain 后队列为空，本闸门自然放行，提醒与 @ 本体落在同一跳。
        """
        if not any(
            str(event.reason or "").strip().lower() == "channel_digest" for event in events
        ):
            return False
        get_session = getattr(self._runtime_manager, "get", None)
        if not callable(get_session):
            return False
        session = get_session(key)
        if session is None:
            return False
        probe = getattr(session, "has_any_queued_follow_up_messages", None)
        if not callable(probe):
            return False
        try:
            return bool(probe())
        except Exception:  # noqa: BLE001 - 探测失败按"没有排队项"处理，不卡住提醒
            return False

    def _select_ready_events(self, key: str) -> tuple[list[SessionHeartbeatEvent], Any] | None:
        """本会话此刻可投的事件（已刷新、已剔除注入过的）；没有就 None。

        选事件与渲染分开：唤醒只需要知道"有没有、是哪几条"，正文由真正装配的那一跳渲染，
        免得同一次投递渲染两遍。
        """
        if not self._started or not key or not self._events.has_events(key):
            return None
        events = self._events.peek_ready(key)
        if not events:
            return None
        persisted_session = self._session_manager.get_or_create(key)
        events, discarded_task_stall_ids = self._refresh_task_stall_events(events)
        if discarded_task_stall_ids:
            discarded_events = self._events.pop_many(key, event_ids=discarded_task_stall_ids)
            self._ack_task_stall_events(discarded_events)
            events = [event for event in events if event.event_id not in discarded_task_stall_ids]
        delivered_keys = set(
            _skill_roster_notice.notice_context_for(_skill_roster_notice.session_scope_key(key)).get(
                "heartbeat_event_keys_delivered"
            )
            or []
        )
        if delivered_keys:
            already_injected = [
                event
                for event in events
                if str(getattr(event, "dedupe_key", "") or "").strip() in delivered_keys
                # shutdown_resume 的台账只在续跑回合成功收尾后销账；同周期重放说明上次
                # 唤醒被重启/崩溃截断，不能被已投递去重键静默吞掉。
                and str(getattr(event, "reason", "") or "").strip().lower() != "shutdown_resume"
            ]
            if already_injected:
                # 这一批早已进过上下文：只销账，不重复记停滞送达序号。
                self._consume_heartbeat_events_at_injection(
                    key,
                    already_injected,
                    persisted_session,
                    record_stall_deliveries=False,
                )
                injected_ids = {event.event_id for event in already_injected}
                events = [event for event in events if event.event_id not in injected_ids]
        if self._holds_group_reminder_for_follow_up(key, events):
            events = [
                event
                for event in events
                if str(event.reason or "").strip().lower() != "channel_digest"
            ]
        if not events:
            return None
        return events, persisted_session

    def heartbeat_notice_payload(self, session_key: str) -> dict[str, Any] | None:
        """本会话此刻可投的后台事件，已渲染成通知正文；没有就 None。

        前门每跳装配都会问一次：会话在跑时事件由下一跳带走，会话空闲时由唤醒起的
        空正文回合带走。已注入过的去重键在选事件时静默销账，不进上下文第二次。
        """
        key = str(session_key or "").strip()
        selected = self._select_ready_events(key)
        if selected is None:
            return None
        events = list(selected[0])
        lane = build_heartbeat_prompt_lane(
            provider_model="",
            stable_rules_text="",
            events=[self._enrich_event_payload_for_lane(event) for event in events],
            output_externalizer=self._heartbeat_event_text_externalizer(),
        )
        text = str(lane.event_bundle_text or "").strip()
        if not text:
            return None
        return {
            "text": text,
            "keys": [
                str(getattr(event, "dedupe_key", "") or "").strip()
                for event in events
                if str(getattr(event, "dedupe_key", "") or "").strip()
            ],
            "events": events,
        }

    def heartbeat_notice_consumed(self, session_key: str, payload: dict[str, Any]) -> None:
        """通知正文已经进请求体：队列、outbox、源表、会话去重键在这里统一销账。"""
        key = str(session_key or "").strip()
        events = list((payload or {}).get("events") or [])
        if not key or not events:
            return
        persisted_session = self._session_manager.get_or_create(key)
        self._consume_heartbeat_events_at_injection(key, events, persisted_session)

    def _settle_shutdown_resume_ledger(
        self,
        key: str,
        events: list[SessionHeartbeatEvent],
    ) -> None:
        """续跑回合成功收尾后才销停机台账行；回合被截断时保留行供下次启动重试。"""
        if not any(
            str(getattr(event, "reason", "") or "").strip().lower() == "shutdown_resume"
            for event in list(events or [])
        ):
            return
        store = getattr(self._main_task_service, "store", None)
        mark = getattr(store, "mark_shutdown_pause_entry_consumed", None)
        if not callable(mark):
            return
        try:
            mark(kind="session", ref_id=key)
        except Exception:
            logger.exception("shutdown resume ledger settlement failed for {}", key)

    @staticmethod
    def _is_pure_shutdown_resume_events(events: list[SessionHeartbeatEvent]) -> bool:
        reasons = {
            str(getattr(event, "reason", "") or "").strip().lower()
            for event in list(events or [])
        }
        return reasons == {"shutdown_resume"}

    def _undelivered_events(
        self,
        key: str,
        events: list[SessionHeartbeatEvent],
    ) -> list[SessionHeartbeatEvent]:
        """这批事件里还没被任何一跳的装配带走的那些（仍在队列中）。"""
        queued = {event.event_id for event in self._events.peek(key)}
        return [event for event in events if event.event_id in queued]

    def _next_wake_delay(self, key: str) -> float | None:
        delay = self._events.next_delay(key)
        if delay is not None:
            return delay
        # 已就绪却仍在队列里的事件说明上一回合没走到装配：按秒级重查，别让它们悬着。
        return 1.0 if self._events.has_events(key) else None

    @staticmethod
    def _resume_turn_id_for_events(
        session: Any,
        persisted_session: Any,
        events: list[SessionHeartbeatEvent],
    ) -> str:
        """整束只有续跑类事件时，沿用被打断那一回合的 turn_id。

        这样续跑的回复落回同一条转录行，被截断的用户行也能按 turn_id 收口；混束不认领。
        """
        reasons = {str(event.reason or "").strip().lower() for event in events}
        if reasons == {"turn_interrupted"}:
            for event in events:
                turn_id = str((event.payload or {}).get("turn_id") or "").strip()
                if turn_id:
                    return turn_id
            return ""
        if reasons == {"shutdown_resume"}:
            finder = getattr(session, "_find_resumable_paused_archive_turn_id", None)
            if not callable(finder):
                return ""
            try:
                return str(finder(persisted_session) or "").strip()
            except Exception:
                return ""
        return ""

    async def _run_heartbeat_wake(self, session_id: str) -> float | None:
        key = str(session_id or "").strip()
        if not self._started or not key:
            return None
        if not self._events.has_events(key):
            return None
        if not self._session_exists(key):
            self.clear_session(key)
            return None

        persisted_session = self._session_manager.get_or_create(key)
        normalized_metadata = normalize_ceo_metadata(getattr(persisted_session, "metadata", None), session_key=key)
        if normalized_metadata != getattr(persisted_session, "metadata", None):
            persisted_session.metadata = normalized_metadata
            try:
                self._session_manager.save(persisted_session)
            except Exception:
                # 元数据规范化是尽力而为的前置落盘：失败（如磁盘满 Errno 28）不得
                # 中止本轮心跳——规范化结果已在内存 session 上，随下一次成功 save 写出。
                logger.exception("heartbeat metadata normalize save failed for {}; continuing", key)

        memory_scope = dict(normalized_metadata.get("memory_scope") or {})
        channel, chat_id = _derive_session_channel_chat(key)
        session = self._runtime_manager.get_or_create(
            session_key=key,
            channel=channel or "web",
            chat_id=chat_id or "shared",
            memory_channel=str(memory_scope.get("channel") or "web"),
            memory_chat_id=str(memory_scope.get("chat_id") or "shared"),
        )
        if self._session_manual_pause_waiting_reason(key, runtime_session=session, persisted_session=persisted_session):
            self.clear_session(key)
            return None
        state = getattr(session, "state", None)
        status = str(getattr(state, "status", "") or "").strip().lower()
        next_delay = self._events.next_delay(key)
        # 会话在跑就不起回合：事件留在队列里，由这一回合的下一跳通知装配带走。手动压缩
        # 跑在回合外，is_running 那时是假的 false，唤醒一次就会起真回合并用压缩前的种子
        # 覆盖摘要基线（实盘那次 13:07:41 的唤醒落在 13:06:46 的覆盖写之后），所以忙态
        # 判据沿用渠道/web 车道那一套；返回值只是唤醒循环的重查节奏，不推迟事件本身。
        inbound_hold = getattr(session, "frontdoor_inbound_hold", None)
        if (
            bool(getattr(state, "is_running", False))
            or status == "running"
            or (callable(inbound_hold) and str(inbound_hold() or "").strip())
        ):
            if next_delay is None:
                return 1.0
            return min(1.0, max(0.1, next_delay))

        selected = self._select_ready_events(key)
        if selected is None:
            return next_delay
        events = list(selected[0])
        if not events:
            return next_delay

        heartbeat_turn_id = ""

        async def _relay(event: AgentEvent) -> None:
            # 唤醒回合是普通回合：状态与工具帧由网页那条 relay 发，这里只取 turn_id。
            nonlocal heartbeat_turn_id
            if event.type == "message_end":
                payload = dict(event.payload or {})
                heartbeat_turn_id = str(payload.get("turn_id") or heartbeat_turn_id).strip() or heartbeat_turn_id

        turn_metadata: dict[str, Any] = {}
        resume_turn_id = self._resume_turn_id_for_events(session, persisted_session, events)
        if (
            self._is_pure_shutdown_resume_events(events)
            and callable(getattr(session, "_find_resumable_paused_archive_turn_id", None))
            and not resume_turn_id
        ):
            # 转录尾部已没有可续的暂停归档行（已被别的回合回答或取代）：
            # 退役台账并销掉事件，不再起一个没有认领对象的空唤醒回合。
            self._consume_heartbeat_events_at_injection(key, events, persisted_session)
            self._settle_shutdown_resume_ledger(key, events)
            return self._next_wake_delay(key)
        if resume_turn_id:
            turn_metadata["_transcript_turn_id"] = resume_turn_id
            if any(str(event.reason or "").strip().lower() == "turn_interrupted" for event in events):
                turn_metadata["turn_interrupted_turn_id"] = resume_turn_id
        wake_input = UserInputMessage(content="", metadata=turn_metadata)

        unsubscribe = session.subscribe(_relay)
        try:
            prompt_task = asyncio.create_task(session.prompt(wake_input, persist_transcript=True))
            self._prompt_tasks[key] = prompt_task
            register_task = getattr(self._agent, "_register_active_task", None)
            if callable(register_task):
                register_task(key, prompt_task)
            try:
                result = await prompt_task
            finally:
                current = self._prompt_tasks.get(key)
                if current is prompt_task:
                    self._prompt_tasks.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            undelivered = self._undelivered_events(key, events)
            if not undelivered:
                # 事件已经进上下文：模型失败不回到注入点重投。
                logger.exception(
                    "heartbeat turn failed after delivery; events stay consumed for {}",
                    key,
                )
                return self._next_wake_delay(key)
            logger.exception("heartbeat turn failed before delivery for {}", key)
            node_error_events = self._task_node_error_events(undelivered)
            if not node_error_events:
                # 非 node_error 事件失败：有界退避（计划 2.2），不再固定 10s 无限重投。
                return self._handle_non_node_error_failure(key, undelivered)
            # task_node_error 事件失败时不出队；改为按 node 持久计数 + 退避 1→5min 控制重投
            # 节奏。计数 give-up 不清零，只有模型成功响应才清零（见下方成功路径）。达到上限
            # 进入升级：刚跨入时落一条请用户裁决的可见说明，事件仍保留按退避重投。
            count, delay, just_escalated = self._record_node_error_failures(node_error_events, key)
            if just_escalated:
                await self._emit_node_error_escalation(
                    key,
                    node_error_events,
                    persisted_session,
                    heartbeat_turn_id,
                )
            logger.warning(
                "heartbeat node-error retry: {} consecutive failure(s) for {} ({}), backoff {:.0f}s{}",
                count,
                key,
                ", ".join(sorted(str(event.dedupe_key or "") for event in node_error_events)),
                delay,
                " [escalated]" if count >= _TASK_NODE_ERROR_MAX_CONSECUTIVE_FAILURES else "",
            )
            return delay
        finally:
            unsubscribe()

        output = str(getattr(result, "output", "") or "").strip()
        silent_reply = bool(getattr(result, "is_silent_reply", False))
        # 模型成功响应本批事件 → 按 node 粒度清零持久连续失败计数（不是按 session 全清，
        # 避免别的节点的成功抹掉本节点的累计失败）。同时清非 node_error 内存计数。
        self._reset_node_error_retry_state(events, key)
        self._non_node_error_failure_streaks.pop(
            (key, tuple(sorted({str(event.reason or "").strip().lower() or "heartbeat" for event in events}))),
            None,
        )
        if not self._session_exists(key):
            self.clear_session(key)
            return None
        self._settle_shutdown_resume_ledger(key, events)
        # 助手行、未读角标、目录补丁由普通回合收尾落；这里只补渠道投递——唤醒回合没有
        # 入站方在等这条回复。
        if output and not silent_reply:
            await self._notify_reply(key, output)
        return self._next_wake_delay(key)


    async def _notify_reply(self, session_id: str, text: str) -> None:
        notifier = self._reply_notifier
        payload = str(text or "").strip()
        if notifier is None or not payload:
            return
        try:
            maybe = notifier(str(session_id or "").strip(), payload)
            if hasattr(maybe, "__await__"):
                await maybe
        except Exception as exc:
            # 通知失败意味着渠道端收不到这条回复：必须留下可 grep 的告警，
            # debug 级会让这类丢失在排障时完全不可见。
            logger.warning("heartbeat reply notify failed for {}: {}", session_id, exc)

    def _build_heartbeat_final_payload(
        self,
        key: str,
        *,
        text: str,
        turn_id: str,
    ) -> dict[str, Any]:
        final_payload: dict[str, Any] = {
            "text": self._render_reply_for_web(key, text),
            "source": "heartbeat",
            "turn_id": str(turn_id or "").strip(),
        }
        return final_payload

    @staticmethod
    def _render_reply_for_web(session_id: str, text: str) -> str:
        """心跳帧正文的贴纸解析：这条帧不走 socket 的 `message_end` 渲染路。

        渲染失败不能吃掉这一帧（后面还有渠道投递），退化成只剥标记——原始语法
        出现在用户可见帧里比少一张图更糟。
        """
        raw = str(text or "").strip()
        if "[[sticker:" not in raw:
            return raw
        try:
            from g3ku.runtime.api.ceo_media import render_assistant_reply_media

            return str(render_assistant_reply_media(session_id, raw) or "").strip()
        except Exception as exc:  # noqa: BLE001 - the frame must still go out
            logger.warning(
                "heartbeat reply sticker render failed for {} ({}); markers stripped only",
                session_id,
                exc,
            )
            from g3ku.stickers import strip_markers_for_stream

            return str(strip_markers_for_stream(raw) or "").strip()
