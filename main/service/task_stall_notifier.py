from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

from main.service.task_stall_callback import task_notice_audience_ok

# 被不可操作原因挡住（分发屏障、暂停、worker 离线）时，定时器必须活着：旧写法直接
# return，屏障期间的静默就此变成"无人再判"，只有可见输出或屏障解除那次复位能把
# 它救活——而救活的那一拍会用两份不同时刻读到的锚点，一次同秒齐发两档。
_STALL_BLOCKED_POLL_SECONDS = 60.0

# 设计内待命熄表标记（runtime meta）：`_schedule` 因 designed_idle 退出时落下，
# 下一次唤醒经 run_task → start_task 重新装填时消费。不重锚的话，待命前的旧锚点
# + 20 分钟首档在长待命下必然已过期（delay=0），而唤醒通知此刻恰好未读，
# designed_idle 的"无可注入未读"判据被它自己这次的唤醒通知击败——长待命之后的
# 每一次设计内唤醒都会立即误发一条停滞提醒（2026-11-07 task:c0430f2b6027 实盘）。
STALL_STANDBY_DISARMED_META_KEY = "stall_standby_disarmed_at"

# 暂停集合指纹（runtime meta）：同一次静默窗口里暂停集合没变就不再重复提醒，
# 只在集合变化或静默跨到长档时再发一次。dedupe key 含 bucket，每档都是新 key，
# outbox 去重拦不住重复提醒，抑制必须在这里显式做。
STALL_PAUSE_FINGERPRINT_META_KEY = "last_stall_pause_fingerprint"
_PAUSE_REPEAT_BUCKET_MINUTES = 60


def pause_set_fingerprint(paused_nodes: Any, anchor: str = "") -> str:
    """暂停集合指纹；锚点一起进指纹。

    换了一次静默窗口（重新有可见输出后又静默）即使暂停集合相同也要重新提醒一次，
    否则"停过又停"会被上一条指纹压掉。
    """
    items = [
        f"{str(item.get('node_id') or '').strip()}:{str(item.get('pause_reason') or '').strip().lower()}"
        for item in list(paused_nodes or [])
        if isinstance(item, dict) and str(item.get('node_id') or '').strip()
    ]
    if not items:
        return ""
    raw = "|".join(sorted(items)) + "|" + str(anchor or "").strip()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _elapsed_minutes(
    started_at: datetime,
    *,
    now: datetime | None = None,
    minute_seconds: float = 60.0,
) -> int:
    current = now if now is not None else _now_utc()
    unit_seconds = max(0.001, float(minute_seconds or 60.0))
    elapsed_seconds = max(0.0, (current - started_at).total_seconds())
    return int(elapsed_seconds // unit_seconds)


def _bucket_from_elapsed_minutes(elapsed_minutes: int) -> int:
    if elapsed_minutes < 20:
        return 0
    if elapsed_minutes < 30:
        return 20
    return int(elapsed_minutes // 10) * 10


def stall_bucket_minutes(
    last_visible_output_at: str,
    *,
    now: datetime | None = None,
    minute_seconds: float = 60.0,
) -> int:
    started_at = _parse_iso(last_visible_output_at)
    if started_at is None:
        return 0
    return _bucket_from_elapsed_minutes(
        _elapsed_minutes(started_at, now=now, minute_seconds=minute_seconds)
    )


def stalled_minutes_since(
    last_visible_output_at: str,
    *,
    now: datetime | None = None,
    minute_seconds: float = 60.0,
) -> int:
    started_at = _parse_iso(last_visible_output_at)
    if started_at is None:
        return 0
    return max(0, _elapsed_minutes(started_at, now=now, minute_seconds=minute_seconds))


def _coerce_positive_seconds(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed or parsed in (float("inf"), float("-inf")):  # NaN/inf 防御
        return None
    return parsed if parsed > 0 else None


def running_tool_deadline(runtime_state: Any) -> datetime | None:
    """返回当前仍在运行的节点工具调用里最晚的「本次调用截止时间」。

    截止时间 = ``started_at + timeout_seconds``，其中 ``timeout_seconds`` 是统一
    工具 Timeout 合同为这次调用解析出的保底运行时长（显式 ``timeout`` 参数优先，
    否则全局默认，见 tool-and-skill-system.md「统一工具 Timeout 合同」）。

    只统计 ``status`` 为 ``running`` 且记录了正 ``timeout_seconds`` 的调用；豁免
    工具（无外层时限）不记录 ``timeout_seconds``，因此不参与，保持原有失速行为。
    无此类调用时返回 ``None``。
    """
    frames: list[Any] = []
    if isinstance(runtime_state, dict):
        frames = list(runtime_state.get("frames") or [])
    latest: datetime | None = None
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        for call in list(frame.get("tool_calls") or []):
            if not isinstance(call, dict):
                continue
            if str(call.get("status") or "").strip().lower() != "running":
                continue
            timeout_seconds = _coerce_positive_seconds(call.get("timeout_seconds"))
            if timeout_seconds is None:
                continue
            started_at = _parse_iso(call.get("started_at"))
            if started_at is None:
                continue
            deadline = started_at + timedelta(seconds=timeout_seconds)
            if latest is None or deadline > latest:
                latest = deadline
    return latest


def effective_silence_start(runtime_state: Any, last_visible_output_at: str) -> datetime | None:
    """失速判定的有效「静默起点」。

    若有正在运行且带已知截止时间的工具调用，则其截止时间晚于最近可见输出时，
    用截止时间作为静默起点：工具运行期间以及截止时间之后，运行时先强制终止工具、
    再由模型回合产出可见输出，静默是预期行为，不应计入失速；只有截止时间过后
    仍持续静默，才算真正的失速候选。
    """
    base = _parse_iso(last_visible_output_at)
    deadline = running_tool_deadline(runtime_state)
    if deadline is not None and (base is None or deadline > base):
        return deadline
    return base


def _next_bucket_minutes(last_bucket_minutes: int) -> int:
    bucket = max(0, int(last_bucket_minutes or 0))
    if bucket <= 0:
        return 20
    return bucket + 10


class TaskStallNotifier:
    def __init__(self, *, service: Any, minute_seconds: float = 60.0) -> None:
        self._service = service
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self.minute_seconds = max(0.001, float(minute_seconds or 60.0))

    @staticmethod
    def _has_notice_audience(service: Any, task: Any) -> bool:
        origin_getter = getattr(service, "_task_origin_session_id", None)
        if callable(origin_getter):
            session_id = str(origin_getter(task) or "").strip()
        else:
            session_id = str(getattr(task, "session_id", "") or "").strip()
        return task_notice_audience_ok(session_id)

    def start_task(self, task_id: str) -> None:
        task = self._service.get_task(task_id)
        if task is None or not self._has_notice_audience(self._service, task):
            self.cancel_task(task_id)
            return
        runtime_meta = self._service.log_service.read_task_runtime_meta(task.task_id) or {}
        last_visible_output_at = str(runtime_meta.get("last_visible_output_at") or task.created_at or "").strip()
        if not last_visible_output_at:
            last_visible_output_at = str(getattr(task, "created_at", "") or "").strip()
        # 设计内待命的重新装填：静默窗口从唤醒这一拍重算，不沿用待命前的旧锚点。
        # 非待命路径（真失速恢复、暂停恢复、bootstrap）没有这个标记，行为不变。
        standby_disarmed = bool(str(runtime_meta.get(STALL_STANDBY_DISARMED_META_KEY) or "").strip())
        if standby_disarmed:
            last_visible_output_at = self._service._stall_now_iso()
        meta_update: dict[str, Any] = {
            "last_visible_output_at": last_visible_output_at,
            "last_stall_notice_bucket_minutes": (
                0
                if standby_disarmed
                else max(0, int(runtime_meta.get("last_stall_notice_bucket_minutes") or 0))
            ),
        }
        if standby_disarmed:
            meta_update[STALL_STANDBY_DISARMED_META_KEY] = ""
        self._service.log_service.update_task_runtime_meta(task.task_id, **meta_update)
        self._schedule(task.task_id)

    def record_visible_output(self, task_id: str, *, occurred_at: str | None = None) -> None:
        """可见输出监听入口：静默锚点与卡片展示锚点（`last_run_at`）一起推进。

        展示锚点只随真实可见输出前进；本类其余重锚写点（恢复暂停、待命重锚、
        启动恢复）只移动静默锚点，不碰它——否则任务卡「最近」在重启后会全部
        变成启动时刻。
        """
        self._reset_visible_output(task_id, occurred_at=occurred_at, record_display=True)

    def reset_visible_output(self, task_id: str, *, occurred_at: str | None = None) -> None:
        self._reset_visible_output(task_id, occurred_at=occurred_at, record_display=False)

    def _reset_visible_output(
        self,
        task_id: str,
        *,
        occurred_at: str | None = None,
        record_display: bool,
    ) -> None:
        task = self._service.get_task(task_id)
        if task is None or not self._has_notice_audience(self._service, task):
            self.cancel_task(task_id)
            return
        reset_at = str(occurred_at or "").strip() or self._service._stall_now_iso()
        meta_update: dict[str, Any] = {
            "last_visible_output_at": reset_at,
            "last_stall_notice_bucket_minutes": 0,
            # 可见输出即待命结束：熄表标记一并清掉（正常情况下已被 start_task 消费）。
            **{STALL_STANDBY_DISARMED_META_KEY: ""},
        }
        if record_display:
            meta_update["last_run_at"] = reset_at
        self._service.log_service.update_task_runtime_meta(task.task_id, **meta_update)
        self._schedule(task.task_id)

    def pause_task(self, task_id: str) -> None:
        self.cancel_task(task_id)

    def cancel_requested(self, task_id: str) -> None:
        self.cancel_task(task_id)

    def terminal_task(self, task: Any) -> None:
        task_id = str(getattr(task, "task_id", "") or "").strip()
        self.cancel_task(task_id)

    def bootstrap_running_tasks(self) -> None:
        list_tasks = getattr(self._service.store, "list_tasks", None)
        if not callable(list_tasks):
            return
        for task in list(list_tasks() or []):
            task_id = str(getattr(task, "task_id", "") or "").strip()
            if not task_id:
                continue
            if str(getattr(task, "status", "") or "").strip().lower() != "in_progress":
                continue
            if bool(getattr(task, "is_paused", False)):
                continue
            self.start_task(task_id)

    def cancel_task(self, task_id: str) -> None:
        key = str(task_id or "").strip()
        task = self._tasks.pop(key, None)
        if task is not None:
            task.cancel()

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _schedule(self, task_id: str) -> None:
        key = str(task_id or "").strip()
        if not key:
            return
        self.cancel_task(key)
        task = self._service.get_task(key)
        if task is None or not self._has_notice_audience(self._service, task):
            return
        runtime_state = self._service.log_service.read_runtime_state(key, frame_mode='stall') or {}
        # 设计内待命（连续节点停在声明的外部唤醒源上）既不投递也不重新计时：
        # 下一次唤醒会经 run_task → start_task 重新装填。熄表时落标记，装填方据此重锚。
        designed_idle = getattr(self._service, "is_task_stall_designed_idle", None)
        if callable(designed_idle):
            try:
                standby = bool(designed_idle(key, runtime_state=runtime_state))
            except Exception:
                standby = False
            if standby:
                self._mark_standby_disarm(key)
                return
        is_actionable = getattr(self._service, "is_task_stall_actionable", None)
        if callable(is_actionable):
            try:
                if not bool(is_actionable(key, runtime_state=runtime_state)):
                    self._schedule_blocked_retry(key)
                    return
            except Exception:
                self._schedule_blocked_retry(key)
                return
        elif (
            str(getattr(task, "status", "") or "").strip().lower() != "in_progress"
            or bool(getattr(task, "is_paused", False))
            or bool(getattr(task, "pause_requested", False))
            or bool(getattr(task, "cancel_requested", False))
        ):
            self._schedule_blocked_retry(key)
            return
        last_visible_output_at = str(runtime_state.get("last_visible_output_at") or task.created_at or "").strip()
        if not last_visible_output_at:
            return
        last_bucket_minutes = max(0, int(runtime_state.get("last_stall_notice_bucket_minutes") or 0))
        next_bucket_minutes = _next_bucket_minutes(last_bucket_minutes)
        base_time = effective_silence_start(runtime_state, last_visible_output_at)
        if base_time is None:
            return
        due_at = base_time + timedelta(seconds=(next_bucket_minutes * self.minute_seconds))
        delay_seconds = max(0.0, (due_at - _now_utc()).total_seconds())
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        scheduled = loop.create_task(
            self._sleep_then_emit(key, delay_seconds),
            name=f"task-stall:{key}",
        )
        self._tasks[key] = scheduled
        scheduled.add_done_callback(lambda done_task, stored_key=key: self._cleanup(stored_key, done_task))

    def _mark_standby_disarm(self, task_id: str) -> None:
        """设计内待命熄表：落标记，供下一次唤醒的 start_task 重锚静默窗口。

        读到标记已存在就跳过写入——待命期间 blocked-retry 与重复 _schedule 都会走到
        这里，不做幂等会变成每拍一次 meta 写。写失败只损失"下次唤醒重锚"这一次，
        待命本身仍按原合同熄表。
        """
        try:
            meta = self._service.log_service.read_task_runtime_meta(task_id) or {}
            if str(meta.get(STALL_STANDBY_DISARMED_META_KEY) or "").strip():
                return
            self._service.log_service.update_task_runtime_meta(
                task_id,
                **{STALL_STANDBY_DISARMED_META_KEY: self._service._stall_now_iso()},
            )
        except Exception:
            pass

    def _schedule_blocked_retry(self, task_id: str) -> None:
        """屏障/暂停挡住时保持定时器存活：隔一拍再判，别把"屏蔽"做成"停表"。"""
        key = str(task_id or "").strip()
        if not key:
            return
        self.cancel_task(key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        scheduled = loop.create_task(
            self._sleep_then_schedule(key, _STALL_BLOCKED_POLL_SECONDS),
            name=f"task-stall:{key}",
        )
        self._tasks[key] = scheduled
        scheduled.add_done_callback(lambda done_task, stored_key=key: self._cleanup(stored_key, done_task))

    async def _sleep_then_schedule(self, task_id: str, delay_seconds: float) -> None:
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        self._schedule(task_id)

    def _cleanup(self, task_id: str, done_task: asyncio.Task[None]) -> None:
        current = self._tasks.get(task_id)
        if current is done_task:
            self._tasks.pop(task_id, None)

    async def _sleep_then_emit(self, task_id: str, delay_seconds: float) -> None:
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        await self._emit_if_still_due(task_id)

    async def _emit_if_still_due(self, task_id: str) -> None:
        task = self._service.get_task(task_id)
        if task is None or not self._has_notice_audience(self._service, task):
            return
        runtime_state = self._service.log_service.read_runtime_state(task_id, frame_mode='stall') or {}
        is_actionable = getattr(self._service, "is_task_stall_actionable", None)
        if callable(is_actionable):
            try:
                if not bool(is_actionable(task_id, runtime_state=runtime_state)):
                    self._schedule_blocked_retry(task_id)
                    return
            except Exception:
                self._schedule_blocked_retry(task_id)
                return
        elif (
            str(getattr(task, "status", "") or "").strip().lower() != "in_progress"
            or bool(getattr(task, "is_paused", False))
            or bool(getattr(task, "pause_requested", False))
            or bool(getattr(task, "cancel_requested", False))
        ):
            self._schedule_blocked_retry(task_id)
            return
        last_visible_output_at = str(runtime_state.get("last_visible_output_at") or task.created_at or "").strip()
        last_bucket_minutes = max(0, int(runtime_state.get("last_stall_notice_bucket_minutes") or 0))
        silence_start = effective_silence_start(runtime_state, last_visible_output_at)
        current_bucket_minutes = (
            _bucket_from_elapsed_minutes(
                _elapsed_minutes(silence_start, minute_seconds=self.minute_seconds)
            )
            if silence_start is not None
            else 0
        )
        if current_bucket_minutes <= last_bucket_minutes:
            self._schedule(task_id)
            return
        paused_nodes = []
        lister = getattr(self._service, "list_paused_nodes", None)
        if callable(lister):
            try:
                paused_nodes = list(lister(task_id) or [])
            except Exception:
                paused_nodes = []
        fingerprint = pause_set_fingerprint(paused_nodes, last_visible_output_at)
        if fingerprint:
            meta = self._service.log_service.read_task_runtime_meta(task_id) or {}
            if (
                str(meta.get(STALL_PAUSE_FINGERPRINT_META_KEY) or "").strip() == fingerprint
                and current_bucket_minutes < _PAUSE_REPEAT_BUCKET_MINUTES
            ):
                # 暂停集合与上一次送达相同：这一档不再重复提醒，保留定时器等集合
                # 变化或静默跨到长档（每 60 分钟兜底一次）。
                self._schedule(task_id)
                return
        payload = self._service.build_task_stall_payload(
            task_id,
            bucket_minutes=current_bucket_minutes,
            last_visible_output_at=last_visible_output_at,
        )
        if not payload:
            self._schedule(task_id)
            return
        meta_update: dict[str, Any] = {"last_stall_notice_bucket_minutes": current_bucket_minutes}
        # 暂停集合清空时把指纹一并清掉：留着会让"清空后又停在同一批节点"被旧指纹压住。
        meta_update[STALL_PAUSE_FINGERPRINT_META_KEY] = fingerprint
        self._service.log_service.update_task_runtime_meta(task_id, **meta_update)
        self._service.emit_task_stall(payload)
        self._schedule(task_id)
