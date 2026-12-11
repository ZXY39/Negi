"""Turn executor for the External Agent API.

Generalized from the (since removed) China bridge turn runner with all
platform-specific branches dropped: turns execute through
``SessionRuntimeBridge`` and report to the per-session event hub. Carried
over verbatim in spirit:

- Terminal invariant: every turn emits exactly one ``turn.completed`` or
  ``turn.failed`` event on every path, including cancellation
  (``asyncio.CancelledError`` is a ``BaseException`` that slips past
  ``except Exception``; a missing terminal event wedged the legacy host's
  per-session dispatch queue, so this is contractual, not cosmetic).
- Running-session messages queue as follow-ups and are drained after the
  prompt returns, chaining turns under a single terminal event. The same
  hold also covers a manual context compression in flight, which is *not*
  visible as running: the gate asks ``frontdoor_inbound_hold``.
- Turn tasks register with a ``None`` key: registering under the real session
  key makes pause's ``cancel_session_tasks`` gather collect on itself and
  deadlock. Side effect an inbound gate cannot rely on: ``pause()`` neither
  cancels nor awaits a turn on this lane, which is why the durable baseline
  write is arbitrated by revision instead.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from g3ku.core.messages import UserInputMessage
from g3ku.runtime.bridge import SessionRuntimeBridge
from g3ku.runtime.external_events import get_session_event_hub, make_session_event_relay
from g3ku.runtime.external_sessions import (
    EXTERNAL_OUTBOUND_CHANNEL,
    ExternalSessionEntry,
    get_external_session_registry,
)
from g3ku.runtime.session_agent import TURN_FAILED_FRIENDLY_TEXT

QUEUED_RECEIPT_TEXT = "收到，将在当前任务中一并处理。"
IDEMPOTENCY_MEMORY_LIMIT = 256
# 终态回合记录只保留这么多条供幂等回查；超限从最旧的终态记录开始淘汰。
TURN_RECORD_MEMORY_LIMIT = 256
# 幂等表里排队条目没有回合 id，用空串占位（条目存在即视为重复提交）。
QUEUED_IDEMPOTENCY_SENTINEL = ""


@dataclass(slots=True)
class TurnRecord:
    turn_id: str
    session_key: str
    bridge_id: str
    external_key: str
    status: str
    started_at: str
    idempotency_key: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class ExternalTurnService:
    def __init__(
        self,
        *,
        runtime_bridge: SessionRuntimeBridge,
        register_task: Any | None = None,
    ):
        self._runtime_bridge = runtime_bridge
        self._register_task = register_task
        self._turns: dict[str, TurnRecord] = {}
        self._idempotency: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._submit_locks: dict[str, asyncio.Lock] = {}

    # -- registry -----------------------------------------------------------

    def get_turn(self, turn_id: str | None) -> TurnRecord | None:
        raw = str(turn_id or "").strip()
        return self._turns.get(raw) if raw else None

    def inflight_turn_id_for(self, session_key: str) -> str | None:
        raw = str(session_key or "").strip()
        for record in self._turns.values():
            if record.session_key == raw and record.status == "running":
                return record.turn_id
        return None

    def _remember_idempotency(self, session_key: str, idem: str, turn_id: str) -> None:
        self._idempotency[(session_key, idem)] = turn_id
        while len(self._idempotency) > IDEMPOTENCY_MEMORY_LIMIT:
            self._idempotency.popitem(last=False)

    def _evict_terminal_turn_records(self) -> None:
        """回合记录只用于幂等回查与状态展示；终态记录超限后从最旧开始淘汰，
        运行中的记录永不淘汰。淘汰不影响幂等判定——幂等表条目仍然存在，
        只是回查不到记录时按提交时的形态（排队/已完成）回报。"""
        if len(self._turns) <= TURN_RECORD_MEMORY_LIMIT:
            return
        for turn_id in list(self._turns.keys()):
            if len(self._turns) <= TURN_RECORD_MEMORY_LIMIT:
                break
            record = self._turns.get(turn_id)
            if record is None or record.status == "running":
                continue
            self._turns.pop(turn_id, None)

    def register_queued_batch_turn(
        self,
        *,
        turn_id: str,
        session_key: str,
        bridge_id: str,
        external_key: str,
        source: str = "",
    ) -> TurnRecord | None:
        """登记一条没有 HTTP 提交方的排队批次回合（唤醒/重连/压缩收尾排水）。

        这条车道过去只在内存 hub 上发 `turn.started`/终态，`get_turn` 与
        `inflight_turn_id_for` 都看不见它——用户在唤醒之后发的那一轮正在跑时，
        状态/暂停接口却答"没有在飞回合"。记录 id 直接取运行时批次的转录 turn_id，
        所以暂停接口、状态读数与回合原文读口指向同一个 id。
        """
        key = str(turn_id or "").strip()
        if not key:
            return None
        existing = self._turns.get(key)
        if existing is not None:
            return existing
        record = TurnRecord(
            turn_id=key,
            session_key=str(session_key or "").strip(),
            bridge_id=str(bridge_id or "").strip(),
            external_key=str(external_key or "").strip(),
            status="running",
            started_at=datetime.now().isoformat(),
            extra={
                "source": str(source or "").strip(),
                "queued_follow_up": True,
            },
        )
        self._turns[key] = record
        self._evict_terminal_turn_records()
        return record

    def settle_queued_batch_turn(self, turn_id: str, *, status: str) -> None:
        record = self._turns.get(str(turn_id or "").strip())
        if record is None:
            return
        normalized = str(status or "").strip().lower()
        if normalized in {"completed", "failed", "cancelled"}:
            record.status = normalized

    # -- submission ---------------------------------------------------------

    async def submit(
        self,
        *,
        entry: ExternalSessionEntry,
        user_message: str | UserInputMessage,
        idempotency_key: str | None = None,
        # 网页输入框显式选的「本轮结束后发送」：只在排队分支有意义；渠道入站
        # 调用方不传，保持缺省的插话语义。
        after_turn: bool = False,
    ) -> dict[str, Any]:
        session_key = entry.session_key
        idem = str(idempotency_key or "").strip() or None
        lock = self._submit_locks.setdefault(session_key, asyncio.Lock())
        async with lock:
            # 有人真的在跟这条会话说话了：操作员在网页上"删除"过它（该桥 token 还在 ⇒ 只是把
            # 卡片隐身、身份留着）时，入站回合要把它带回列表。命中既有映射不再重新注册的桥
            # （MCP 网关按 conversation 缓存在进程内）永远走不到 resolve_or_create，所以这条
            # 判据不能只长在注册车道上。出站重放不走这里——滞留回复的周期重注入会把整批
            # 隐身行当场复活。
            if getattr(entry, "hidden", False):
                get_external_session_registry().set_hidden(session_key, False)
                # 目录推送的这颗 helper 长在 external_v1，而 external_v1 在模块层 import 本模块，
                # 所以只能在冷分支里取；调用方测的是 external_v1 上那颗同名缝。
                from g3ku.runtime.api.external_v1 import _publish_ceo_catalog_best_effort

                _publish_ceo_catalog_best_effort()
            if idem and (session_key, idem) in self._idempotency:
                existing_turn_id = str(self._idempotency[(session_key, idem)] or "").strip()
                record = self._turns.get(existing_turn_id) if existing_turn_id else None
                if record is not None:
                    original_status = record.status
                elif existing_turn_id:
                    # 记录已被淘汰：能进幂等表的带 id 条目必然启动过回合。
                    original_status = "completed"
                else:
                    original_status = "queued"
                return {
                    "turn_id": record.turn_id if record is not None else None,
                    "status": "duplicate",
                    "original_status": original_status,
                }

            session = self._runtime_bridge.get_existing_session(session_key)
            # hold = 有回合在跑，或手动上下文压缩正在跑。两者都必须排队：压缩在途时
            # is_running 是假的 false（pause_first 只在点击时正在跑才 pause），此时投递
            # 会起一个真回合，并用压缩前的种子把 durable 基线写回去覆盖摘要。
            if session is not None and SessionRuntimeBridge.frontdoor_inbound_hold(session):
                await session.queue_follow_up_batch(
                    [user_message],
                    persist_transcript=True,
                    after_turn=after_turn,
                )
                if idem:
                    # 排队提交同样要占住幂等位：否则同一条渠道消息在回合运行
                    # 期间重试/重发会反复入队，用户看到多份重复回复。
                    self._remember_idempotency(session_key, idem, QUEUED_IDEMPOTENCY_SENTINEL)
                # 排队回执必须把"你排在谁后面"说出口：调用方在提交那一刻就知道这次是
                # 追加还是撞车（实测有 agent 因为看不见在飞回合，把同一道题派了两遍，
                # 第二份停在 paused-never-resumed）。回合本来就有这个读数，只是没往外给。
                state = getattr(session, "state", None)
                queued_now = len(list(getattr(state, "queued_follow_up_messages", None) or []))
                return {
                    "turn_id": None,
                    "status": "queued",
                    "receipt": QUEUED_RECEIPT_TEXT,
                    "running_turn_id": self.inflight_turn_id_for(session_key),
                    "queued_position": queued_now,
                }

            turn_id = uuid.uuid4().hex
            record = TurnRecord(
                turn_id=turn_id,
                session_key=session_key,
                bridge_id=entry.bridge_id,
                external_key=entry.external_key,
                status="running",
                started_at=datetime.now().isoformat(),
                idempotency_key=idem,
            )
            self._turns[turn_id] = record
            self._evict_terminal_turn_records()
            if idem:
                self._remember_idempotency(session_key, idem, turn_id)

            task = asyncio.create_task(self._execute_turn(record, user_message))
            if callable(self._register_task):
                # None-key contract: see module docstring.
                self._register_task(None, task)
            else:
                task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            return {"turn_id": turn_id, "status": "started"}

    # -- controls -----------------------------------------------------------

    async def pause_turn(self, turn_id: str | None) -> int:
        record = self.get_turn(turn_id)
        if record is None:
            raise KeyError(str(turn_id or ""))
        return await self._runtime_bridge.pause(record.session_key, manual=True)

    async def cancel_session(self, session_key: str) -> int:
        return await self._runtime_bridge.cancel(str(session_key or "").strip(), reason="external_api_cancel")

    # -- execution ----------------------------------------------------------

    async def _execute_turn(self, record: TurnRecord, user_message: str | UserInputMessage) -> None:
        hub = get_session_event_hub(record.session_key)
        relay = make_session_event_relay(
            record.session_key,
            turn_id=record.turn_id,
            external_key=record.external_key,
        )
        hub.publish("turn.started", turn_id=record.turn_id)
        try:
            await self._runtime_bridge.prompt(
                user_message,
                session_key=record.session_key,
                channel=EXTERNAL_OUTBOUND_CHANNEL,
                chat_id=record.external_key,
                runtime_channel=EXTERNAL_OUTBOUND_CHANNEL,
                runtime_chat_id=record.external_key,
                runtime_memory_channel=EXTERNAL_OUTBOUND_CHANNEL,
                runtime_memory_chat_id=record.external_key,
                listeners=[relay],
                register_task=self._register_task,
            )
            await self._drain_queued_follow_ups(record, relay)
            record.status = "completed"
            hub.publish("turn.completed", turn_id=record.turn_id)
        except asyncio.CancelledError:
            # Paused/cancelled mid-turn: emit the terminal event before
            # re-raising so consumers are never left without a closeout.
            record.status = "cancelled"
            hub.publish("turn.completed", turn_id=record.turn_id, cancelled=True)
            raise
        except Exception as exc:
            record.status = "failed"
            hub.publish(
                "turn.failed",
                turn_id=record.turn_id,
                error=str(exc).strip() or TURN_FAILED_FRIENDLY_TEXT,
                detail=str(exc),
            )

    async def _drain_queued_follow_ups(self, record: TurnRecord, relay: Any) -> None:
        """Drain-loop continuation: follow-ups queued while the turn ran get
        chained after the prompt returns; the whole chain keeps a single
        terminal event (mirrors the legacy transport drain contract)."""
        while True:
            session = self._runtime_bridge.get_existing_session(record.session_key)
            drained = session.drain_queued_follow_up_messages() if session is not None else []
            if not drained:
                return
            archive = getattr(session, "archive_follow_up_chain_transition", None)
            if callable(archive):
                follow_up_turn_ids = {
                    str((getattr(item, "metadata", None) or {}).get("_transcript_turn_id") or "").strip()
                    for item in drained
                }
                follow_up_turn_ids.discard("")
                await archive(pending_follow_up_turn_ids=follow_up_turn_ids)
            await self._runtime_bridge.prompt_batch(
                drained,
                session_key=record.session_key,
                channel=EXTERNAL_OUTBOUND_CHANNEL,
                chat_id=record.external_key,
                runtime_channel=EXTERNAL_OUTBOUND_CHANNEL,
                runtime_chat_id=record.external_key,
                runtime_memory_channel=EXTERNAL_OUTBOUND_CHANNEL,
                runtime_memory_chat_id=record.external_key,
                listeners=[relay],
                register_task=self._register_task,
            )


_SERVICE: ExternalTurnService | None = None


def set_external_turn_service(service: ExternalTurnService | None) -> None:
    """Install a service instance (production wiring or test fake)."""
    global _SERVICE
    _SERVICE = service


def get_external_turn_service() -> ExternalTurnService:
    """Return the process-wide service, building it from the live runtime on
    first use. Raises RuntimeError when the runtime is unavailable."""
    global _SERVICE
    if _SERVICE is None:
        from g3ku.shells.web import get_agent, get_runtime_manager

        agent = get_agent()
        if agent is None:
            raise RuntimeError("runtime_unavailable")
        runtime_bridge = SessionRuntimeBridge(get_runtime_manager(agent))
        registrar = getattr(agent, "_register_active_task", None)
        _SERVICE = ExternalTurnService(
            runtime_bridge=runtime_bridge,
            register_task=registrar if callable(registrar) else None,
        )
    return _SERVICE
