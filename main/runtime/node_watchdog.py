"""Node watchdog: three structural pause criteria (P6).

The watchdog never kills a turn. It only decides that a node has stopped making
*structural* progress, then asks the node runner to mark it as an abnormal pause
(``pause_reason='error'``) after the current synchronous tool call has ended.
The criteria are behavioural, not content-based:

* ``repeated_identical_tool_call`` — the last three terminal calls are the same
  tool with byte-identical arguments, so no new information can have entered the
  context (a success-only loop).
* ``tool_error_streak`` — same, but all three failed; the model neither changed
  the arguments nor switched tools.
* ``no_new_events`` — nothing happened for longer than the stall window. Parked
  phases (``waiting_explicit`` / ``waiting_acceptance``) and paused nodes are
  explicitly excluded: they are idle by design, not stalled. An in-flight model
  turn (``await_marker`` = ``model.chat.*`` / ``node_turn.*``) is work, not
  silence: the request may be queueing for a route, backing off a retry, or
  streaming, and the request layer owns its deadline. The one exception is
  ``model_retry_status.state == 'waiting_upstream'`` whose ``waiting_seconds``
  already spans the stall window: a single request that produced no payload for
  that long is the case this criterion still pauses.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from g3ku.providers.fallback import MODEL_RETRY_STATE_WAITING_UPSTREAM
from main.runtime.tool_names import PROGRESS_NEUTRAL_TOOL_NAMES

PARKED_PHASES = frozenset({'waiting_explicit', 'waiting_children', 'waiting_acceptance'})
MODEL_TURN_AWAIT_MARKER_PREFIXES = ('model.chat.', 'node_turn.')
REPEAT_THRESHOLD = 3
ERROR_STREAK_THRESHOLD = 3
_TERMINAL_TOOL_STATUSES = {'success', 'error', 'timeout', 'cancelled'}
WATCHDOG_HISTORY_KEY = 'watchdog_history'
WATCHDOG_TAIL_ROWS = 200
WATCHDOG_TAIL_MAX_ROWS = 4096


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or '').strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _signature(item: Any) -> tuple[str, str]:
    name = str(getattr(item, 'tool_name', '') or (item.get('tool_name') if isinstance(item, dict) else '') or '').strip()
    arguments = str(
        getattr(item, 'arguments_text', '') or (item.get('arguments_text') if isinstance(item, dict) else '') or ''
    ).strip()
    return name, arguments


def _status(item: Any) -> str:
    value = getattr(item, 'status', None)
    if value is None and isinstance(item, dict):
        value = item.get('status')
    return str(value or '').strip().lower()


def _finished_at(item: Any) -> str:
    value = getattr(item, 'finished_at', None)
    if value is None and isinstance(item, dict):
        value = item.get('finished_at')
    return str(value or '').strip()


def _terminal_progress_items(tool_results: list[Any]) -> list[Any]:
    """判停窗口只收终态、且不是时钟读数的调用。

    时钟读数不进这条窗口：`time` 逐字相同是它的本性，不是"没有新信息"的证据。
    不摘掉它的话，一个每轮校时的节点（报时节点正是这一类）会被判成重复调用循环并异常暂停。
    摘掉它也不会放松看门狗：`no_new_events` 取的是这份列表最后一项的 `finished_at`，
    所以"只在校时、没有真事件"照样按失速窗口判停——校时不算进展，这正是它应有的读法。
    """
    return [
        item
        for item in list(tool_results or [])
        if _status(item) in _TERMINAL_TOOL_STATUSES
        and _signature(item)[0] not in PROGRESS_NEUTRAL_TOOL_NAMES
    ]


def _frame_has_running_tool(frame: dict[str, Any] | None) -> bool:
    for call in list((frame or {}).get('tool_calls') or []):
        if isinstance(call, dict) and str(call.get('status') or '').strip().lower() == 'running':
            return True
    return False


def _model_turn_work_state(
    frame: dict[str, Any] | None,
    *,
    stall_seconds: float,
) -> str:
    """Return ``model_in_flight`` / ``model_no_payload`` / ``''``.

    The frame's await marker is the only signal that exists while a node turn is
    inside the model call: the node row and the tool table do not move whether the
    turn is queueing for a route, sleeping between retries, or streaming. The
    request layer owns that deadline (first/idle chunk timeouts plus the per-model
    round budget), so this criterion only re-enters when the request layer itself
    reports a whole stall window without a payload chunk.
    """
    marker = str((frame or {}).get('await_marker') or '').strip()
    if not marker.startswith(MODEL_TURN_AWAIT_MARKER_PREFIXES):
        return ''
    status = (frame or {}).get('model_retry_status')
    if isinstance(status, dict) and str(status.get('state') or '').strip() == MODEL_RETRY_STATE_WAITING_UPSTREAM:
        try:
            waiting_seconds = float(status.get('waiting_seconds') or 0.0)
        except (TypeError, ValueError):
            waiting_seconds = 0.0
        if waiting_seconds >= max(1.0, float(stall_seconds or 600.0)):
            return 'model_no_payload'
    return 'model_in_flight'


def watchdog_pause_reason(
    *,
    frame: dict[str, Any] | None,
    tool_results: list[Any],
    now: datetime | None = None,
    stall_seconds: float = 600.0,
    last_event_at: str = '',
) -> str:
    """Return the pause reason, or ``''`` when the node should keep running."""
    phase = str((frame or {}).get('phase') or '').strip()
    if phase in PARKED_PHASES:
        return ''
    # 协作式：工具还在跑就不判停，等它结束或超时后下一拍再看。
    if _frame_has_running_tool(frame):
        return ''

    terminal = _terminal_progress_items(tool_results)
    recent = terminal[-max(REPEAT_THRESHOLD, ERROR_STREAK_THRESHOLD):]
    if len(recent) >= REPEAT_THRESHOLD:
        signatures = {_signature(item) for item in recent}
        if len(signatures) == 1 and next(iter(signatures))[0] and next(iter(signatures))[1]:
            statuses = {_status(item) for item in recent}
            if statuses == {'error'}:
                return 'tool_error_streak'
            if len(statuses) == 1:
                return 'repeated_identical_tool_call'

    model_state = _model_turn_work_state(frame, stall_seconds=stall_seconds)
    if model_state == 'model_in_flight':
        return ''
    if model_state == 'model_no_payload':
        return 'no_new_events'

    current = now if now is not None else datetime.now(timezone.utc)
    last_event: datetime | None = _parse_iso(last_event_at)
    for item in terminal[-1:]:
        stamp = _parse_iso(_finished_at(item))
        if stamp is not None and (last_event is None or stamp > last_event):
            last_event = stamp
    if last_event is None:
        return ''
    if (current - last_event).total_seconds() >= max(1.0, float(stall_seconds or 600.0)):
        return 'no_new_events'
    return ''


class NodeWatchdog:
    """Per-task periodic scan that applies :func:`watchdog_pause_reason`."""

    def __init__(
        self,
        *,
        service: Any,
        interval_seconds: float = 30.0,
        stall_seconds: float = 600.0,
    ) -> None:
        self._service = service
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self.interval_seconds = max(1.0, float(interval_seconds or 30.0))
        self.stall_seconds = max(1.0, float(stall_seconds or 600.0))

    def start_task(self, task_id: str) -> None:
        key = str(task_id or '').strip()
        if not key:
            return
        self.cancel_task(key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        scheduled = loop.create_task(self._loop(key), name=f'node-watchdog:{key}')
        self._tasks[key] = scheduled
        scheduled.add_done_callback(lambda done, stored_key=key: self._cleanup(stored_key, done))

    def cancel_task(self, task_id: str) -> None:
        task = self._tasks.pop(str(task_id or '').strip(), None)
        if task is not None:
            task.cancel()

    def bootstrap_running_tasks(self) -> None:
        list_tasks = getattr(self._service.store, 'list_tasks', None)
        if not callable(list_tasks):
            return
        for task in list(list_tasks() or []):
            if str(getattr(task, 'status', '') or '').strip().lower() != 'in_progress':
                continue
            if bool(getattr(task, 'is_paused', False)) or bool(getattr(task, 'pause_requested', False)):
                continue
            self.start_task(str(getattr(task, 'task_id', '') or ''))

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _cleanup(self, task_id: str, done: asyncio.Task[None]) -> None:
        if self._tasks.get(task_id) is done:
            self._tasks.pop(task_id, None)

    async def _loop(self, task_id: str) -> None:
        while True:
            await asyncio.sleep(self.interval_seconds)
            try:
                # 读与判定挪出事件循环：这一拍即便在读锁上排队，也不再按住循环，
                # 状态补丁与摘要 flush 不会被看门狗拖住。
                decisions = await asyncio.to_thread(self.collect_pause_decisions, task_id)
                for node_id, reason in decisions:
                    self._pause_node(task_id=task_id, node_id=node_id, reason=reason)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 看门狗自身故障不得打死任务
                logger.debug(f'node watchdog scan skipped: {task_id}: {exc}')

    def scan_task(self, task_id: str) -> list[str]:
        """Scan one task; return the node ids paused by this scan."""
        paused: list[str] = []
        for node_id, reason in self.collect_pause_decisions(task_id):
            self._pause_node(task_id=task_id, node_id=node_id, reason=reason)
            paused.append(node_id)
        return paused

    def collect_pause_decisions(self, task_id: str) -> list[tuple[str, str]]:
        """读与判定，不写——暂停写入留给调用方所在线程。

        三样读都走窄口：投影标量、帧正文（不水合 `messages_ref` 指向的会话历史）、
        工具结果尾部。整节点读在长跑节点上是 839 ms 起（实盘 15,629 行 / 57.6 MB），
        叠上帧水合与整任务投影读，一拍扫描就能把事件循环按住几秒。
        """
        task = self._service.store.get_task(task_id)
        if task is None or str(getattr(task, 'status', '') or '').strip().lower() != 'in_progress':
            return []
        if bool(getattr(task, 'is_paused', False)) or bool(getattr(task, 'pause_requested', False)):
            return []
        decisions: list[tuple[str, str]] = []
        for projection in list(self._service.store.list_node_scan_projections(task_id) or []):
            node_id = str(projection.get('node_id') or '').strip()
            if not node_id:
                continue
            if str(projection.get('node_kind') or '').strip().lower() != 'execution':
                continue
            if str(projection.get('status') or '').strip().lower() != 'in_progress':
                continue
            if bool(projection.get('is_paused')) or bool(projection.get('pause_requested')):
                continue
            frame = self._service.log_service.read_runtime_frame_payload(task_id, node_id) or {}
            results = self._recent_tool_results(task_id, node_id)
            reason = watchdog_pause_reason(
                frame=frame if isinstance(frame, dict) else {},
                tool_results=results,
                stall_seconds=self.stall_seconds,
                last_event_at=str(projection.get('updated_at') or ''),
            )
            if reason:
                decisions.append((node_id, reason))
        return decisions

    def _recent_tool_results(self, task_id: str, node_id: str) -> list[Any]:
        """判停只看最后几条终态调用，所以只读尾部；尾部不够再翻倍重取。

        尾部必须凑满判停窗口（`REPEAT_THRESHOLD` 条终态非时钟调用），否则更早的
        同签名调用可能还在表里而读不到。凑不满才加余量，封顶 `WATCHDOG_TAIL_MAX_ROWS`。
        """
        store = self._service.store
        tail_reader = getattr(store, 'list_task_node_tool_results_tail', None)
        if not callable(tail_reader):
            return list(store.list_task_node_tool_results(task_id, node_id) or [])
        limit = WATCHDOG_TAIL_ROWS
        while True:
            results = list(tail_reader(task_id, node_id, limit=limit) or [])
            if len(results) < limit or limit >= WATCHDOG_TAIL_MAX_ROWS:
                return results
            if len(_terminal_progress_items(results)) >= max(REPEAT_THRESHOLD, ERROR_STREAK_THRESHOLD):
                return results
            limit = min(WATCHDOG_TAIL_MAX_ROWS, limit * 4)

    def _pause_node(self, *, task_id: str, node_id: str, reason: str) -> None:
        remark = {
            'repeated_identical_tool_call': '看门狗判停：同名工具携带完全相同的参数连续成功执行，没有新信息进入上下文。',
            'tool_error_streak': '看门狗判停：同名工具以相同参数连续失败，既未改参数也未换工具。',
            'no_new_events': '看门狗判停：超过失速窗口没有任何新事件。',
        }.get(reason, f'看门狗判停：{reason}')
        runner = self._service.node_runner
        entry = {
            'at': str(self._service._stall_now_iso()) if hasattr(self._service, '_stall_now_iso') else '',
            'reason': reason,
            'remark': remark,
        }

        def _mutate(metadata: dict[str, Any]) -> dict[str, Any]:
            history = list(metadata.get(WATCHDOG_HISTORY_KEY) or [])
            history.append(dict(entry))
            metadata[WATCHDOG_HISTORY_KEY] = history[-10:]
            return metadata

        self._service.log_service.update_node_metadata(node_id, _mutate)
        # 父节点升级由 `_mark_node_paused` 统一发出；根节点由 task_node_error 心跳负责。
        runner._mark_node_paused(task_id, node_id, reason='error', remark=remark)
        self._service.log_service.refresh_task_view(task_id, mark_unread=True)
