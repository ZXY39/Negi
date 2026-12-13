from __future__ import annotations

import asyncio
import json
import time
from contextvars import ContextVar
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from loguru import logger

from main.errors import NodePausedError, TaskPausedError, describe_exception, is_resource_exhaustion
from main.models import (
    NodeFinalResult,
    normalize_final_acceptance_metadata,
    normalize_result_payload,
)
from main.protocol import now_iso
from main.runtime.acceptance_handshake import (
    ACCEPTANCE_HANDSHAKE_KEY,
    ACCEPTANCE_STATE_ACCEPTED,
    ACCEPTANCE_STATE_CANCELED_BY_EXECUTION_FAILURE,
    ACCEPTANCE_STATE_REJECTED_TERMINAL,
    ACCEPTANCE_STATE_WAITING_ACCEPTANCE,
    normalize_acceptance_handshake,
)
from main.runtime.designed_idle import node_has_live_background_work, node_ids_with_armed_wakes
from main.runtime.node_mailbox import notification_is_held
from main.runtime.node_message_kind import KIND_ACCEPTANCE_VERDICT
from main.runtime.node_runner import (
    SKIPPED_CHECK_RESULT,
    _notification_awaits_injection,
    is_acceptance_pass_hold_result,
)
from main.runtime.node_wake import PARKED_PHASES
from main.runtime.wait_graph import (
    NODE_WAIT_EXTERNAL_KEY,
    NODE_WAIT_TARGETS_KEY,
    NODE_WAIT_TOOL_KEY,
    build_wait_nodes,
    find_all_parked_waits,
    find_wait_cycles,
)
from main.types import KIND_ACCEPTANCE, KIND_EXECUTION


def _decode_json_column(value: Any) -> Any:
    """窄读口对对象/数组回的是 JSON 文本，解析回 Python 值；解析失败按原值处理。"""
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except Exception:
        return value


_DEFAULT_NODE_DISPATCH_LIMITS = {
    'execution': 8,
    'inspection': 4,
}
# A3：释放后校验清扫的两段延迟（秒）。第一段后仍卡死则再 resume 一次，
# 第二段后仍卡死则落 ERROR（冻结→释放的终点必须可见）。
_RELEASE_VERIFICATION_DELAY_SECONDS = 5.0
# 根的"在飞相位"：这一回合的执行器本该活着。停在这些相位却没有执行器、
# 信箱也没有未读，说明唤醒源已断——那是引擎级中断留下的现场，不是停靠。
_ROOT_INFLIGHT_PHASES = frozenset({'before_model', 'waiting_tool_results', 'after_model'})
# 同一个 run_task 内最多就地重派根几次；用完仍回到同一形态就 park 给人看，
# 避免"启动→消失→再启动"每次烧一轮模型的热循环。
_ROOT_STRANDED_REVIVAL_ATTEMPTS = 2
# 兄弟节点还活着时，悬空根的探针节拍（秒）。调度循环稳态拍是 0.5s，而判悬空要读
# 节点行 + 运行帧 + 信箱，逐拍读没有收益：悬空根的事实不会在 30 秒里改变，等它
# 们跑完再判只会让根陪着等到最后一个兄弟收尾（实盘 task:93f215c1db72
# node:3820faa6df41：13:44 工具中断，14:10 兄弟收尾才复活，26 分钟）。
_STRANDED_ROOT_PROBE_INTERVAL_SECONDS = 30.0
# 等待图强制唤醒的冷却（秒）：同一节点在同一段静默里只点一次火。节点被叫醒后看一圈
# 无事可做又停靠回去，等待图下一拍看到的是同一个形态——没有记忆就会原地重烧一个模型
# 回合（实盘 task:cbc676aa83bd 5 分钟 3 次、task:413c2421877d 17 分钟 4 次，全部被消费）。
# 冷却只压"短时间重复点火"，不做全局关停：隔开这段时间后再次成死锁照旧点火。
_WAIT_GRAPH_REFIRE_COOLDOWN_SECONDS = 600.0
# 根回合在飞期间结算拍的兜底节拍（秒）：活动事件一置位立即开拍，超时只防
# clear-then-wait 的竞态漏拍，不是轮询节奏。取值高于调度循环 0.5s 的稳态拍，
# 保证结算拍比既有循环更轻。
_ROOT_ROUND_BEAT_TIMEOUT_SECONDS = 5.0
_CURRENT_DISPATCH_LEASE: ContextVar['_DispatchLease | None'] = ContextVar(
    'task_node_dispatch_lease',
    default=None,
)


def _normalize_dispatch_limit(value: int | None, *, default: int) -> int | None:
    if value is None:
        return None
    return max(1, int(value or default or 1))


class _AdaptiveRoleGate:
    """角色闸：与 `asyncio.Semaphore` 同形（await acquire() / 同步 release()），
    但容量由压力状态机实时决定（critical→1、throttled→冻结、磁盘紧急→0、恢复按步 +1）。

    换成它是因为 worker 模式下角色信号量被置 None：一次 resume 放出的节点数远大于槽位数时，
    每个执行器在拿到任何槽位之前就已经把自己那份上下文物化出来，工具/模型槽位的闸门拦不住
    这份"存在成本"。放在这里而不是新造控制器：`_DispatchLease` 的"嵌套等待时释放、回来重取"
    语义直接复用，等子节点的节点不会占着闸位。
    """

    def __init__(self, budget, role: str) -> None:
        self._budget = budget
        self._role = str(role or '').strip().lower()

    async def acquire(self) -> None:
        await self._budget.acquire_entry_slot(role=self._role)

    def release(self) -> None:
        self._budget.release_entry_slot(role=self._role)


@dataclass(slots=True)
class _DispatchEntry:
    node_id: str
    role: str
    future: asyncio.Future[NodeFinalResult]
    task: asyncio.Task[None] | None = None
    queued_counted: bool = False
    running_counted: bool = False
    # interrupt_node 预置的合成结果：cancel 落地后 future 用它解析，
    # 而不是 run_node 取消路径产出的 canceled/failed 结果。
    interrupt_result: NodeFinalResult | None = None


class _DispatchLease:
    def __init__(self, *, dispatcher: 'TaskNodeDispatcher', entry: _DispatchEntry, semaphore: asyncio.Semaphore | None) -> None:
        self.dispatcher = dispatcher
        self.entry = entry
        self._semaphore = semaphore
        self._lock = asyncio.Lock()
        self._nested_wait_count = 0
        self._holding_slot = True
        self._closed = False

    async def wait_for(self, future: asyncio.Future[NodeFinalResult]) -> NodeFinalResult:
        await self._enter_nested_wait()
        try:
            # B5：shield 保护子节点派发 future——等待方（父管线/看门狗取消链）被
            # cancel 时，asyncio 会顺着 _fut_waiter 把被等的 future 一并取消，
            # 子节点 entry 因此"活着但 future 已死"，释放复活永久跳过
            # （2026-09-15 孤儿子节点事故的致命一环）。取消只应打断等待，
            # 不得穿透销毁子节点的派发凭据。
            return await asyncio.shield(future)
        finally:
            await self._exit_nested_wait()

    async def close(self) -> None:
        should_release = False
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._holding_slot:
                self._holding_slot = False
                should_release = True
        self.dispatcher._finish_entry(self.entry)
        if should_release:
            if self._semaphore is not None:
                self._semaphore.release()

    async def _enter_nested_wait(self) -> None:
        should_release = False
        async with self._lock:
            if self._closed:
                return
            self._nested_wait_count += 1
            if self._nested_wait_count == 1 and self._holding_slot:
                self._holding_slot = False
                should_release = True
        if should_release:
            self.dispatcher._suspend_entry(self.entry)
            if self._semaphore is not None:
                self._semaphore.release()

    async def _exit_nested_wait(self) -> None:
        need_acquire = False
        async with self._lock:
            if self._nested_wait_count > 0:
                self._nested_wait_count -= 1
            if self._closed:
                return
            if self._nested_wait_count == 0 and not self._holding_slot:
                need_acquire = True
        if not need_acquire:
            return
        if self._semaphore is not None:
            await self._semaphore.acquire()
        should_resume = False
        async with self._lock:
            if self._closed:
                if self._semaphore is not None:
                    self._semaphore.release()
                return
            if self._nested_wait_count == 0 and not self._holding_slot:
                self._holding_slot = True
                should_resume = True
            else:
                if self._semaphore is not None:
                    self._semaphore.release()
                return
        if should_resume:
            self.dispatcher._resume_entry(self.entry)


class TaskNodeDispatcher:
    def __init__(
        self,
        *,
        task_id: str,
        store,
        log_service,
        node_runner,
        execution_limit: int | None = _DEFAULT_NODE_DISPATCH_LIMITS['execution'],
        inspection_limit: int | None = _DEFAULT_NODE_DISPATCH_LIMITS['inspection'],
        entry_budget=None,
    ) -> None:
        self._task_id = str(task_id or '').strip()
        self._store = store
        self._log_service = log_service
        self._node_runner = node_runner
        self._limits = {
            'execution': _normalize_dispatch_limit(execution_limit, default=_DEFAULT_NODE_DISPATCH_LIMITS['execution']),
            'inspection': _normalize_dispatch_limit(inspection_limit, default=_DEFAULT_NODE_DISPATCH_LIMITS['inspection']),
        }
        if entry_budget is not None:
            entry_budget.configure_entry_ceilings(
                {
                    role: int(limit)
                    for role, limit in self._limits.items()
                    if limit is not None
                }
            )
        self._entry_budget = entry_budget
        if entry_budget is not None:
            # 每角色一个 gate 句柄（release 要按角色归还保留格账本），但格子本身是共享池：
            # `acquire_entry_slot(role=...)` 在池上判容量与保留格，不再各自封顶。
            self._semaphores = {
                role: (_AdaptiveRoleGate(entry_budget, role) if limit is not None else None)
                for role, limit in self._limits.items()
            }
        else:
            # 没接回合闸的部署（测试/嵌入式）也要共享，否则两个 Semaphore 各自封顶，
            # 一侧空转另一侧排队——正是拆开算的实盘病灶（10% 的采样拍）。任一角色不限
            # 时整个池视为不限，保持"这里没有闸门"的原语义。
            shared_total = sum(int(limit) for limit in self._limits.values() if limit is not None)
            shared = asyncio.Semaphore(shared_total) if (shared_total > 0 and all(
                limit is not None for limit in self._limits.values()
            )) else None
            self._semaphores = {role: shared for role in self._limits}
        self._entries: dict[str, _DispatchEntry] = {}
        self._closed = False
        self._last_snapshot_fingerprint: tuple[tuple[str, int], ...] | None = None
        # 任务演员的等待/唤醒信号：entry 创建/结束、节点复活都算一次"现场变化"。
        # `run_task` 的空转循环等它而不是忙轮询；超时只是兜底，不是判据。
        self._activity_event = asyncio.Event()
        self._publish_dispatch_state(force=True)

    def _notify_activity(self) -> None:
        event = getattr(self, '_activity_event', None)
        if event is not None:
            event.set()

    def has_live_entries(self) -> bool:
        return any(
            entry.task is not None and not entry.task.done()
            for entry in self._entries.values()
        )

    async def wait_activity(self, timeout: float = 0.5) -> None:
        event = getattr(self, '_activity_event', None)
        if event is None:
            self._activity_event = asyncio.Event()
            event = self._activity_event
        event.clear()
        try:
            await asyncio.wait_for(event.wait(), timeout=max(0.05, float(timeout)))
        except asyncio.TimeoutError:
            return

    def schedule_node(self, node_id: str) -> None:
        """非阻塞派发：保证该节点有一条在跑的 entry，不等待它结束。

        与 `resume_node` 的区别只在返回形态——两者最终都落到 `_get_or_create_entry`。
        子节点创建后由这里立即起跑，父节点不再等整批子管线。
        """
        normalized_node_id = str(node_id or '').strip()
        if not normalized_node_id:
            return
        self._get_or_create_entry(normalized_node_id)
        self._notify_activity()

    def snapshot(self) -> dict[str, dict[str, int]]:
        return {
            'dispatch_limits': self._effective_dispatch_limits(),
            'dispatch_running': {
                role: sum(1 for entry in self._entries.values() if entry.role == role and entry.running_counted)
                for role in self._limits
            },
            'dispatch_queued': {
                role: sum(1 for entry in self._entries.values() if entry.role == role and entry.queued_counted)
                for role in self._limits
            },
        }

    def _effective_dispatch_limits(self) -> dict[str, int]:
        """活闸位是**共享池**；角色键回显同一个池位数（该角色此刻真的最多能开到这么多）。

        接了回合闸就读存活池位（余量目标每拍推它），没接就回落到配置地板。只报地板会让
        "闸在动"这件事在 UI 上读不出来；而继续报"execution 8 / inspection 4"这种拆开的上限
        更错——它让人以为验收最多只能同时跑 4 个，实际它能借到整池。磁盘紧急时池位是 0，
        角色回显也如实是 0。每角色的保留格在 worker 心跳的 `entry_gate_reserved` 里，
        不在这里重复一份（两处真值迟早分叉）。
        """
        pool_floor = sum(int(limit) for limit in self._limits.values() if limit is not None)
        fallback = {**{role: pool_floor for role in self._limits}, 'pool': pool_floor}
        getter = getattr(self._entry_budget, 'entry_snapshot', None)
        if not callable(getter):
            return fallback
        try:
            live = dict(getter() or {})
        except Exception:
            return fallback
        pool = dict(live.get('pool') or {})
        if not pool:
            return fallback
        pool_limit = max(0, int(pool.get('limit') or 0))
        return {**{role: pool_limit for role in self._limits}, 'pool': pool_limit}

    async def execute_node(self, task_id: str, node_id: str) -> NodeFinalResult:
        normalized_task_id = str(task_id or '').strip()
        if normalized_task_id != self._task_id:
            raise ValueError(f'mismatched dispatcher task id: {normalized_task_id} != {self._task_id}')
        entry = self._get_or_create_entry(node_id)
        current_lease = _CURRENT_DISPATCH_LEASE.get()
        if current_lease is not None and current_lease.dispatcher is self:
            if current_lease.entry.node_id == entry.node_id:
                raise RuntimeError(f'node dispatch cannot wait on itself: {entry.node_id}')
            return await current_lease.wait_for(entry.future)
        # B5：同 wait_for——外层（run_task/控制回合驱动）被取消时不得顺带
        # 取消 entry future；生命周期由 dispatcher.close()/cancel_nodes 权威管理。
        return await asyncio.shield(entry.future)

    def entry_future(self, node_id: str) -> 'asyncio.Future[NodeFinalResult]':
        """同步取（或建）entry 的 future，不等待它。

        `execute_node` 是"入队+等待"一体；run_task 的结算拍包装需要把两步拆开——
        入队时机必须与直接 await 相同（同步），等待才可以让位给活动事件。取自
        `_get_or_create_entry` 的同一入口，生命周期归 dispatcher 权威管理。
        """
        return self._get_or_create_entry(str(node_id or '').strip()).future

    def node_is_being_driven(self, node_id: str) -> bool | None:
        """这个节点此刻是不是本进程在驱动。三态，且每一态都可据此做不同的事。

        `True`  ＝ 有派发 entry 且协程未结束：进度在发生，等下去是有依据的。
        `False` ＝ 有 entry 但协程已结束：本进程的驱动已经停了，节点行现在是稳定的。
        `None`  ＝ 本进程没有这个节点的 entry。同进程内这是权威答案（entry 只在
        `future.done()` 且状态非终态时才会被摘掉，见 `_get_or_create_entry`）；但重启之后
        整张表是空的，这时它退化成「我说不出谁在驱动它」——所以调用方必须把 `None` 当
        未知处理，既不能当「还活着」也不能当「死了」。
        """
        entry = self._entries.get(str(node_id or '').strip())
        if entry is None:
            return None
        task = entry.task
        if task is None:
            return False
        return not task.done()

    async def cancel_nodes(self, node_ids: list[str], reason: str = '') -> set[str]:
        """取消这批节点的在飞执行体、把它们落定，并返回**本进程确实持有其 entry 的那些**节点 id。

        返回值是调用方唯一需要的活性结论：出现在返回值里的节点在这里已经等到协程真停并被
        落定，调用方不需要、也没有资格再判一次；没出现的（跨进程、重启后、非常规形态）是本
        进程「不知道谁在驱动」，只许上报，不许就地落终态。

        `reason` 由发起清扫的一方给出（例如 `superseded by newer spawn round: X`）：是这里
        停掉了它的执行体，就该由这里把「为什么停」写进行，而不是留一个 `canceled` 让操作员
        回头去猜这是人工取消还是被取代。
        """
        landing_reason = str(reason or '').strip() or 'canceled'
        entries: list[_DispatchEntry] = []
        owned: set[str] = set()
        seen: set[str] = set()
        for raw_node_id in list(node_ids or []):
            node_id = str(raw_node_id or '').strip()
            if not node_id or node_id in seen:
                continue
            seen.add(node_id)
            entry = self._entries.get(node_id)
            if entry is None:
                continue
            owned.add(node_id)
            entries.append(entry)
            if entry.task is not None and not entry.task.done():
                entry.task.cancel()
            elif not entry.future.done():
                try:
                    entry.future.set_result(
                        self._node_runner.fail_paused_node(
                            self._task_id, node_id, landing_reason, notify_parent=False
                        )
                    )
                except Exception:
                    entry.future.set_exception(asyncio.CancelledError())
        # 先等被取消的协程真停：直接 shield-await future 会永远等不到解析——
        # supersede-kill 会死锁（B3 配套修复）。
        running_tasks = [entry.task for entry in entries if entry.task is not None and not entry.task.done()]
        if running_tasks:
            await asyncio.gather(*running_tasks, return_exceptions=True)
        # 落定这批节点。判据必须是**节点行**而不是 future 状态：普通取消路径上
        # `_run_entry` 把 future 置成 cancelled（已经 done），只补「未解析的 future」就会
        # 漏掉真正在飞的那批，把它们留在 in_progress——那正是过去调用方要自己轮询库行再强判
        # 的原因。`fail_paused_node` 对已终态的节点原样返回既有结果，所以这里不会把
        # success 改写掉。
        for entry in entries:
            try:
                # supersede/cancel 是清理车道，不是子节点的"结果"：给父节点发 child_final
                # 会让父节点把一次内部清扫读成子节点失败，也会误满足 all_children。
                result = self._node_runner.fail_paused_node(
                    self._task_id, entry.node_id, landing_reason, notify_parent=False
                )
            except Exception:
                if not entry.future.done():
                    entry.future.set_exception(asyncio.CancelledError())
                continue
            if not entry.future.done():
                entry.future.set_result(result)
        if owned:
            try:
                logger.warning(
                    'cancel_nodes settled owned entries: task={} nodes={} reason={}',
                    self._task_id,
                    sorted(owned),
                    landing_reason,
                )
            except Exception:
                pass
        return owned

    async def resume_node(self, node_id: str) -> None:
        normalized_node_id = str(node_id or '').strip()
        entry = self._entries.get(normalized_node_id)
        if entry is None:
            entry = self._get_or_create_entry(normalized_node_id)
        if entry.future.done():
            return
        if entry.task is None or entry.task.done():
            # 重新挂上协程的同时要把"在闸外排队"这件事记账并 publish。旧写法只建任务，
            # 于是分发释放后根节点在回合闸外排了 40 分钟，而 runtime_meta 仍报
            # dispatch_running 0 / dispatch_queued 0（实盘 task:edf015cc47dc，10-12），
            # 界面「调度」与停滞判据都读这份假 0。
            entry.queued_counted = True
            entry.task = asyncio.create_task(
                self._run_entry(entry),
                name=f'task-node-resume:{self._task_id}:{normalized_node_id}',
            )
            self._publish_dispatch_state()
            self._notify_activity()

    async def interrupt_node(self, node_id: str, result: NodeFinalResult, *, on_stopped: Any = None) -> None:
        """定向中断一个运行中的节点，用合成结果解析其 future。

        用于验收打断（决策回合 resume_execution）：cancel 运行中的协程，
        等它真正停下后先执行 on_stopped（作废/清 frame 等权威重置），再
        以预置结果解析 future——父管线因此走正常结果分支，不会把
        CancelledError 转成 spawn 运行时错误杀死整条分支。
        """
        normalized_node_id = str(node_id or '').strip()
        entry = self._entries.get(normalized_node_id)
        if entry is None:
            if callable(on_stopped):
                outcome = on_stopped()
                if asyncio.iscoroutine(outcome):
                    await outcome
            return
        entry.interrupt_result = result
        if entry.task is not None and not entry.task.done():
            entry.task.cancel()
            await asyncio.gather(entry.task, return_exceptions=True)
        if callable(on_stopped):
            outcome = on_stopped()
            if asyncio.iscoroutine(outcome):
                await outcome
        if not entry.future.done():
            entry.future.set_result(result)

    async def fail_node(
        self,
        node_id: str,
        reason: str = '',
        *,
        notify_parent: bool = True,
    ) -> NodeFinalResult:
        normalized_node_id = str(node_id or '').strip()
        entry = self._entries.get(normalized_node_id)
        result = self._node_runner.fail_paused_node(
            self._task_id, normalized_node_id, reason, notify_parent=notify_parent
        )
        if entry is not None and not entry.future.done():
            entry.future.set_result(result)
        return result

    async def succeed_node(
        self,
        node_id: str,
        remark: str = '',
        *,
        notify_parent: bool = True,
    ) -> NodeFinalResult:
        """控制面人工成功收尾的派发口：验收节点走人工判通过，其余走普通成功。

        与 fail_node 一样必须解析本进程持有的 entry future，否则排在该节点 future
        上的父管线会永远等一个已经落定的终态。
        """
        normalized_node_id = str(node_id or '').strip()
        entry = self._entries.get(normalized_node_id)
        node = self._store.get_node(normalized_node_id)
        if node is not None and str(getattr(node, 'node_kind', '') or '').strip().lower() == KIND_ACCEPTANCE:
            result = self._node_runner.pass_paused_acceptance_node(
                self._task_id, normalized_node_id, remark
            )
        else:
            result = self._node_runner.succeed_paused_node(
                self._task_id, normalized_node_id, remark, notify_parent=notify_parent
            )
        if entry is not None and not entry.future.done():
            entry.future.set_result(result)
        return result

    def _entry_frame_phase(self, node_id: str) -> str:
        try:
            frame = self._log_service.read_runtime_frame(self._task_id, node_id)
        except Exception:
            return ''
        return str((frame or {}).get('phase') or '') if isinstance(frame, dict) else ''

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        live_entries = [entry for entry in self._entries.values() if entry.task is not None and not entry.task.done()]
        tasks = [entry.task for entry in live_entries]
        if live_entries:
            try:
                logger.warning(
                    'dispatcher closing with live node entries: task={} nodes={}',
                    self._task_id,
                    [entry.node_id for entry in live_entries],
                )
            except Exception:
                pass
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for entry in self._entries.values():
            if not entry.future.done():
                entry.future.cancel()
            self._finish_entry(entry)
        self._publish_dispatch_state(force=True)

    def _get_or_create_entry(self, node_id: str) -> _DispatchEntry:
        normalized_node_id = str(node_id or '').strip()
        node = self._store.get_node(normalized_node_id)
        if node is None:
            raise ValueError(f'node not found: {normalized_node_id}')
        entry = self._entries.get(normalized_node_id)
        if entry is not None:
            status = str(getattr(node, 'status', '') or '').strip().lower()
            if entry.future.done() and status not in {'success', 'failed'}:
                self._finish_entry(entry)
                self._entries.pop(normalized_node_id, None)
            else:
                return entry
        role = 'inspection' if str(node.node_kind or '').strip().lower() == 'acceptance' else 'execution'
        loop = asyncio.get_running_loop()
        future: asyncio.Future[NodeFinalResult] = loop.create_future()
        entry = _DispatchEntry(
            node_id=normalized_node_id,
            role=role,
            future=future,
            queued_counted=True,
        )
        entry.task = loop.create_task(
            self._run_entry(entry),
            name=f'task-node-dispatch:{self._task_id}:{normalized_node_id}',
        )
        self._entries[normalized_node_id] = entry
        self._publish_dispatch_state()
        self._notify_activity()
        return entry

    async def _run_entry(self, entry: _DispatchEntry) -> None:
        semaphore = self._semaphores[entry.role]
        lease: _DispatchLease | None = None
        context_token = None
        try:
            if semaphore is not None:
                await semaphore.acquire()
                if self._closed:
                    semaphore.release()
                    raise asyncio.CancelledError()
            elif self._closed:
                raise asyncio.CancelledError()
            self._mark_entry_running(entry)
            lease = _DispatchLease(dispatcher=self, entry=entry, semaphore=semaphore)
            context_token = _CURRENT_DISPATCH_LEASE.set(lease)
            result = await self._node_runner.run_node(self._task_id, entry.node_id)
        except NodePausedError as exc:
            # Child entries keep their waiter future pending so the parent
            # pipeline pauses naturally. The root has no parent waiter, so it
            # must surface the pause to the task actor instead.
            root = self._store.get_task(self._task_id)
            if root is not None and str(root.root_node_id or '').strip() == entry.node_id and not entry.future.done():
                entry.future.set_exception(exc)
            return
        except TaskPausedError as exc:
            # 任务级暂停：在飞协程在这里终止。节点必须留下 `pause_reason='task'`，
            # 否则它就是"没有执行器、没有暂停标记、帧停在在飞相位"的非终态行，
            # 会被下一次拾取的孤儿收尸判成 spawn_orphan_candidate。
            try:
                self._node_runner.mark_task_paused_node(self._task_id, entry.node_id)
            except Exception:
                logger.exception(
                    'task pause marker failed: task={} node={}', self._task_id, entry.node_id
                )
            try:
                logger.info(
                    'node entry suspended by task pause: task={} node={}',
                    self._task_id,
                    entry.node_id,
                )
            except Exception:
                pass
            if not entry.future.done():
                entry.future.set_exception(exc)
            return
        except asyncio.CancelledError:
            interrupt_result = entry.interrupt_result
            if interrupt_result is not None:
                # 定向中断（验收打断）：吞掉取消，用合成结果解析 future，
                # 让父管线走正常结果分支而不是 CancelledError→spawn 运行时错误。
                if not entry.future.done():
                    entry.future.set_result(interrupt_result)
                return
            if not entry.future.done():
                entry.future.cancel()
                try:
                    current = asyncio.current_task()
                    logger.warning(
                        'node entry cancelled before settling: task={} node={} cancelling={} phase={}',
                        self._task_id,
                        entry.node_id,
                        int(current.cancelling())
                        if current is not None and hasattr(current, 'cancelling')
                        else -1,
                        self._entry_frame_phase(entry.node_id),
                    )
                except Exception:
                    pass
            raise
        except Exception as exc:
            # A2：搁浅异常必须留痕——future 可能无人消费（父链路已死时连
            # asyncio 的 never-retrieved 告警都不会出现），日志是唯一线索。
            try:
                logger.error(
                    'node entry crashed; exception parked on dispatch future '
                    '(consumers may be gone): task={} node={} error={!r}',
                    self._task_id,
                    entry.node_id,
                    exc,
                )
            except Exception:
                pass
            if not entry.future.done():
                entry.future.set_exception(exc)
        else:
            if not entry.future.done():
                entry.future.set_result(
                    entry.interrupt_result if entry.interrupt_result is not None else result
                )
        finally:
            if context_token is not None:
                _CURRENT_DISPATCH_LEASE.reset(context_token)
            if lease is not None:
                await lease.close()
            else:
                self._finish_entry(entry)

    def _mark_entry_running(self, entry: _DispatchEntry) -> None:
        changed = False
        if entry.queued_counted:
            entry.queued_counted = False
            changed = True
        if not entry.running_counted:
            entry.running_counted = True
            changed = True
        if changed:
            self._publish_dispatch_state()

    def _suspend_entry(self, entry: _DispatchEntry) -> None:
        if not entry.running_counted:
            return
        entry.running_counted = False
        self._publish_dispatch_state()

    def _resume_entry(self, entry: _DispatchEntry) -> None:
        if entry.running_counted:
            return
        entry.running_counted = True
        self._publish_dispatch_state()

    def _finish_entry(self, entry: _DispatchEntry) -> None:
        changed = False
        if entry.queued_counted:
            entry.queued_counted = False
            changed = True
        if entry.running_counted:
            entry.running_counted = False
            changed = True
        if changed:
            self._publish_dispatch_state()
        self._notify_activity()

    def _publish_dispatch_state(self, *, force: bool = False) -> None:
        snapshot = self.snapshot()
        fingerprint = (
            ('limits_execution', int(snapshot['dispatch_limits'].get('execution') or 0)),
            ('limits_inspection', int(snapshot['dispatch_limits'].get('inspection') or 0)),
            ('limits_pool', int(snapshot['dispatch_limits'].get('pool') or 0)),
            ('running_execution', int(snapshot['dispatch_running']['execution'])),
            ('running_inspection', int(snapshot['dispatch_running']['inspection'])),
            ('queued_execution', int(snapshot['dispatch_queued']['execution'])),
            ('queued_inspection', int(snapshot['dispatch_queued']['inspection'])),
        )
        if not force and fingerprint == self._last_snapshot_fingerprint:
            return
        self._last_snapshot_fingerprint = fingerprint
        self._log_service.update_task_runtime_meta(self._task_id, **snapshot)


class TaskActorService:
    def __init__(
        self,
        *,
        store,
        log_service,
        node_runner,
        stall_notifier=None,
        node_dispatch_execution_limit: int | None = _DEFAULT_NODE_DISPATCH_LIMITS['execution'],
        node_dispatch_inspection_limit: int | None = _DEFAULT_NODE_DISPATCH_LIMITS['inspection'],
        node_dispatch_entry_budget=None,
    ) -> None:
        self._store = store
        self._log_service = log_service
        self._node_runner = node_runner
        self._stall_notifier = stall_notifier
        # P6 节点看门狗：结构判停（三条判据）。由 MainRuntimeService 注入。
        self.node_watchdog = None
        # 等待图环检测命中时的系统通知口（由 MainRuntimeService 注入）。
        self.wait_cycle_notifier = None
        self._dispatchers: dict[str, TaskNodeDispatcher] = {}
        self._node_dispatch_entry_budget = node_dispatch_entry_budget
        self._node_dispatch_limits = {
            'execution': _normalize_dispatch_limit(
                node_dispatch_execution_limit,
                default=_DEFAULT_NODE_DISPATCH_LIMITS['execution'],
            ),
            'inspection': _normalize_dispatch_limit(
                node_dispatch_inspection_limit,
                default=_DEFAULT_NODE_DISPATCH_LIMITS['inspection'],
            ),
        }
        # 引擎级中断（无取消/暂停标志的 CancelledError）后的尽力即时重排钩子：
        # 由 MainRuntimeService 接到 global_scheduler.enqueue_task。进程退出中
        # 调度器关闭时自然无效，任务由下一个 worker 启动恢复兜底。
        self.interrupted_task_requeue_callback = None
        # A3：释放后校验清扫任务（每任务替换式单飞，run_task finally 取消）。
        self._release_sweeps: dict[str, asyncio.Task[None]] = {}
        # 悬空根探针的上次读数时刻（monotonic 秒）：兄弟节点还在跑时节流用。
        self._stranded_root_probe_at: dict[str, float] = {}
        # 等待图上次强制唤醒的时刻（monotonic 秒，按 (task_id, node_id) 记）：冷却用。
        self._wait_graph_fired_at: dict[tuple[str, str], float] = {}
        self._node_runner.nested_node_executor = self._execute_nested_node
        self._node_runner.cancel_node_subtree_executor = self._cancel_node_subtree
        self._node_runner.node_liveness_probe = self._node_is_being_driven
        # 子节点创建后的立即派发：拆掉阻塞承诺后，父节点不再等子管线，
        # 创建完成就必须交给调度器起跑。
        self._node_runner.dispatch_node_callback = self.schedule_node_nowait
        # 验收交接单落箱后的重排口：验收节点的唯一派发入口是本演员的可派发扫描，
        # 而交接信按设计 `wake=False`。提交后不重排一趟，就没有任何东西会起验收。
        self._node_runner.acceptance_handoff_requeue_callback = self._requeue_interrupted_task_best_effort

    def _pending_notices_wakeable(self, task_id: str, node_id: str) -> bool:
        """通知复派的开回合判据：信箱里是否还有**能叫醒本节点**的待注入行。

        「待注入」是内容判定（delivered ∪ consumed-未merged），「能叫醒」是唤醒
        判定——`wait_all_children` 批次的 held 行是内容不是唤醒源（批次静默），
        它们的注入由批次释放车道负责：释放时若仍有待注入内容会显式唤醒父节点。
        本道若把"欠注入"直接读成"该叫醒"，重启后就会为一批未释放的 held 行
        提前开回合并把它们就地消费（实盘 task:8eddc069c91c）。读失败按
        "可唤醒"处理：宁可多开一回合，不吞真消息。
        """
        try:
            rows = list(self._store.list_task_node_notifications(task_id, node_id) or [])
        except Exception:
            return True
        for item in rows:
            if _notification_awaits_injection(item) and not notification_is_held(item):
                return True
        # 信箱行全是 held 时，根节点 pending 通知那半（root append records）仍可能欠注入。
        node = self._store.get_node(node_id)
        if node is None:
            return False
        try:
            return bool(self._node_runner._pending_root_notice_records(node=node))
        except Exception:
            return True

    async def _resume_pending_notice_nodes(self, task_id: str) -> bool:
        # 通知账本以节点级状态为准（epoch 下线后任务级 meta 不再维护该索引）：
        # “还欠一次上下文注入”的节点就是需要被重新派发的节点。
        pending_node_ids = [
            str(item or '').strip()
            for item in list(self._node_runner.nodes_with_pending_distribution_notices(task_id=task_id) or [])
            if str(item or '').strip()
        ]
        if not pending_node_ids:
            return False
        task = self._store.get_task(task_id)
        if task is None:
            return False
        resumed_any = False
        skipped_premature_acceptance = False
        for node_id in pending_node_ids:
            if not self._pending_notices_wakeable(task_id, node_id):
                # 批次静默：信箱里只剩 held 行的节点不由本道叫醒，行留给批次释放
                # 车道注入与唤醒；混有任何一条非 held 待注入行时照常复派。
                continue
            if self._final_acceptance_awaiting_execution_submission(task_id, node_id):
                # 门控：被检验执行节点尚未提交结果（握手未进入等待验收）时，
                # 不得由 notice-resume 抢跑最终验收——否则会对仍在执行的节点
                # 判出「交付物缺失」，绕过打回循环把任务提前终态
                # （事故复盘：task:eb6dda95055b 重启后验收抢跑，零打回终结）。
                skipped_premature_acceptance = True
                continue
            node = self._store.get_node(node_id)
            if node is not None and self._node_operator_paused(node):
                # 暂停节点只由显式恢复动作复活；通知复派不是唤醒源（A5=A）。
                continue
            if (
                node is not None
                and str(getattr(node, 'node_kind', '') or '').strip().lower() == KIND_ACCEPTANCE
                and self._node_runner.acceptance_dispatch_block_reason(task=task, node=node)
            ):
                # 验收节点只由绑定执行节点的待裁定提交开回合；其余未读/待注入
                # 通知留在原处，等下一次合法验收回合并入。
                continue
            unread_rows = self._unread_rows(task_id, node_id) if node is not None else []
            if node is not None and self._execution_dispatch_held_by_acceptance(
                node=node,
                unread_rows=unread_rows,
            ):
                # I1：通知复派也不能把等验收的执行节点叫起来；待注入的未读
                # 留在信箱里，等打回裁决或验收通过终局。
                logger.debug(
                    'node dispatch skipped: under acceptance with unread notice: '
                    'task={} node={} unread={}',
                    task_id,
                    node_id,
                    len(unread_rows),
                )
                continue
            result = await self._execute_node(task_id, node_id)
            resumed_any = True
            await self._settle_final_acceptance_notice_result(task_id, node_id, result)
        if not resumed_any:
            # 只剩过早的最终验收节点：返回 False，让 run_task 落回根节点正常
            # 执行路径（执行节点先干活，提交后握手自然放行验收）。
            return False
        if skipped_premature_acceptance:
            # 其他节点消费了通知但最终验收仍过早：run_task 的派发循环会在回到
            # 静止后重新扫描，无需再显式补入队。
            pass
        return True

    def _is_root_final_acceptance_node(self, *, task, node) -> bool:
        if task is None or node is None:
            return False
        if str(getattr(node, 'node_kind', '') or '').strip().lower() != KIND_ACCEPTANCE:
            return False
        final_acceptance = normalize_final_acceptance_metadata((task.metadata or {}).get('final_acceptance'))
        if not bool(final_acceptance.required):
            return False
        node_id = str(getattr(node, 'node_id', '') or '').strip()
        if str(final_acceptance.node_id or '').strip() == node_id:
            return True
        metadata = getattr(node, 'metadata', None)
        return bool(dict(metadata or {}).get('final_acceptance')) if isinstance(metadata, dict) else False

    def _final_acceptance_awaiting_execution_submission(self, task_id: str, node_id: str) -> bool:
        """最终验收抢跑门控：是根最终验收节点且执行节点尚未提交待验时返回 True。

        仅当握手处于 waiting_acceptance（执行节点已提交结果、正等待验收）时
        放行；idle（从未提交）、waiting_execution_retry（应先跑执行节点）及
        各类终态一律拦截。
        """
        task = self._store.get_task(task_id)
        node = self._store.get_node(node_id)
        if not self._is_root_final_acceptance_node(task=task, node=node):
            return False
        execution = self._node_runner._accepted_execution_node(task_id=task_id, acceptance=node)
        if execution is None:
            return True
        if str(getattr(execution, 'node_id', '') or '').strip() != str(getattr(task, 'root_node_id', '') or '').strip():
            return False
        handshake = normalize_acceptance_handshake(
            (getattr(execution, 'metadata', None) or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
        )
        return str(handshake.get('state') or '').strip() not in {
            ACCEPTANCE_STATE_WAITING_ACCEPTANCE,
        }

    async def _settle_final_acceptance_notice_result(
        self,
        task_id: str,
        node_id: str,
        result: NodeFinalResult | None,
    ) -> None:
        """把 notice-resume 跑完的最终验收结果接入打回循环。

        历史上该结果被直接丢弃，任务生死由 _terminal_result_after_notice_resume
        读取投影状态决定，打回从未被消费。现在统一经
        _handle_acceptance_node_result 路由（对齐子节点管线的打回语义）：
        - 验收通过 → 正常进入终态；
        - 任何一次拒绝 → 打回：执行节点带反馈复活，补入队下轮重跑（无次数上限）；
        """
        if result is None:
            return
        task = self._store.get_task(task_id)
        node = self._store.get_node(node_id)
        if not self._is_root_final_acceptance_node(task=task, node=node):
            return
        acceptance = node
        while True:
            handled = await self._node_runner._handle_acceptance_node_result(
                task=task, acceptance=acceptance, result=result
            )
            if not is_acceptance_pass_hold_result(handled):
                return
            latest = self._store.get_node(node_id)
            if latest is None or self._node_operator_paused(latest):
                return
            acceptance = latest
            result = await self._execute_node(task_id, node_id)
            if result is None:
                return

    async def _resume_inflight_final_acceptance(self, task_id: str) -> bool:
        """重派发「握手在等、但回合半路断掉」的最终验收节点——通知账本之外的兜底路径。

        验收节点进入回合的第一步就消费并合并自己的交接通知，所以
        `_resume_pending_notice_nodes` 在重启后永远看不到它。这里以握手状态为凭据
        把它重新派发，并复用同一套结算路径（`_settle_final_acceptance_notice_result`）
        与终态判定（`_terminal_result_after_notice_resume`）：命中即返回 True，
        一次 run_task 不会同时驱动根节点与验收节点。
        """
        node_id = str(self._node_runner.resumable_final_acceptance_node_id(task_id) or '').strip()
        if not node_id:
            return False
        acceptance_node = self._store.get_node(node_id)
        if acceptance_node is not None and self._node_operator_paused(acceptance_node):
            return False
        dispatcher = self._dispatchers.get(str(task_id or '').strip())
        entry = None if dispatcher is None else dispatcher._entries.get(node_id)
        if entry is not None and entry.task is not None and not entry.task.done():
            return False
        task = self._store.get_task(task_id)
        root = None if task is None else self._store.get_node(str(task.root_node_id or '').strip())
        handshake = normalize_acceptance_handshake((getattr(root, 'metadata', None) or {}).get(ACCEPTANCE_HANDSHAKE_KEY))
        logger.info(
            'handshake-driven acceptance dispatch: '
            'task={} acceptance_node={} inspected_execution_node={} state={} entry=none',
            task_id,
            node_id,
            str(getattr(root, 'node_id', '') or '').strip(),
            str(handshake.get('state') or '').strip(),
        )
        result = await self._execute_node(task_id, node_id)
        await self._settle_final_acceptance_notice_result(task_id, node_id, result)
        return True

    def configure_node_dispatch_limits(self, *, execution: int | None, inspection: int | None) -> None:
        self._node_dispatch_limits = {
            'execution': _normalize_dispatch_limit(execution, default=_DEFAULT_NODE_DISPATCH_LIMITS['execution']),
            'inspection': _normalize_dispatch_limit(inspection, default=_DEFAULT_NODE_DISPATCH_LIMITS['inspection']),
        }
        # 已经活着的闸位对象要跟着改：配置刷新只重建"以后"的 dispatcher，不重建闸。
        budget = self._node_dispatch_entry_budget
        if budget is not None:
            budget.configure_entry_ceilings(
                {
                    role: int(limit)
                    for role, limit in self._node_dispatch_limits.items()
                    if limit is not None
                }
            )

    async def run_task(self, task_id: str) -> None:
        task_record = self._store.get_task(task_id)
        if task_record is None:
            return
        blocker = getattr(self, 'web_role_blocked', None)
        if callable(blocker) and blocker():
            # web 进程在 worker 在线时没有任务执行体。这里若放行，web 与 worker 会
            # 同时驱动同一棵树：web 侧新建的 dispatcher 看不到 worker 在跑的子节点，
            # 孤儿收尸器会把健康子节点暂停（2026-10-25 前门唤醒实盘）。
            logger.warning('task actor refused in web runtime role: task={}', task_id)
            return
        if self._stall_notifier is not None and hasattr(self._stall_notifier, 'start_task'):
            self._stall_notifier.start_task(task_id)
        if self.node_watchdog is not None and hasattr(self.node_watchdog, 'start_task'):
            self.node_watchdog.start_task(task_id)
        control_only_return = False
        result = NodeFinalResult(
            status='failed',
            delivery_status='blocked',
            summary='task failed',
            answer='',
            evidence=[],
            remaining_work=[],
            blocking_reason='task failed',
        )
        root_node = self._store.get_node(task_record.root_node_id)
        dispatcher = self._create_dispatcher(task_id)
        self._dispatchers[task_id] = dispatcher
        try:
            if root_node is None:
                result = NodeFinalResult(
                    status='failed',
                    delivery_status='blocked',
                    summary='missing root node',
                    answer='',
                    evidence=[],
                    remaining_work=[],
                    blocking_reason='missing root node',
                )
            else:
                # C：孤儿收尸/重派发——每次 worker 拾取都决断"DB 非终态但无执行器
                # 也无重放路径"的节点，杜绝幽灵 in_progress（2026-09-15 事故 L3）。
                await self._resume_task_paused_nodes(task_id)
                # 上面这一步会清掉节点的 `pause_reason='task'` 位；开头那份 root_node
                # 快照还带着旧旗标，不重读会把刚恢复的根误判成"暂停根"而跳过回合
                # （waiting_children 的未完成 spawn 轮就永远等不到重放）。
                refreshed_root = self._store.get_node(root_node.node_id)
                if refreshed_root is not None:
                    root_node = refreshed_root
                # resume 意图必须先于收尸器消费：它留下的 entry 是"这个非终态节点
                # 有人点名要复活"的唯一凭据；先收尸会把刚清位的节点重新 park。
                await self._consume_resume_intents(task_id, dispatcher)
                await self._reconcile_orphan_in_progress_nodes(task_id, dispatcher)
                # 先扫一次可派发集合，再做通知复派。复派是逐节点串行 `await` 回合的，
                # 一个长回合就能把待验节点饿在它后面（实盘 task:4555863a6a49：22:08 那趟
                # pass 复派三个角色，验收节点到 22:19 才被扫到，白等 11 分钟）。派发本身
                # 幂等——entry 按节点单一，复派随后 `_execute_node` 等的是同一份 future，
                # 不会重复驱动。
                await self._dispatch_runnable_nodes(task_id, dispatcher)
                resumed_offroot_nodes = await self._resume_pending_notice_nodes(task_id)
                if not resumed_offroot_nodes:
                    # 通知账本里没人可派发时，再看握手：半路断掉的验收回合已经从
                    # 账本里消失，落回根节点会让被检验节点白跑一轮新回合。
                    resumed_offroot_nodes = await self._resume_inflight_final_acceptance(task_id)
                if resumed_offroot_nodes:
                    await self._drain_acceptance_verdicts(task_id)
                    await self._node_runner.wait_pending_terminal_messages()
                    resumed_result = self._terminal_result_after_notice_resume(task_id)
                    if resumed_result is not None:
                        result = resumed_result
                    result, control_only_return = await self._drive_scheduler_loop(
                        task_id=task_id,
                        dispatcher=dispatcher,
                        root_node_id=root_node.node_id,
                        current_result=result,
                    )
                    if control_only_return:
                        return
                else:
                    root_phase = self._frame_phase(task_id, root_node.node_id)
                    if root_phase in PARKED_PHASES or self._node_operator_paused(root_node):
                        # 根节点停下时恢复拾取不得点火：
                        # - 停靠相位：等下一次投递按 wake_on 判据复活（第一回合没有帧，
                        #   由下面的执行分支处理）；
                        # - 暂停态：只停根，不退出 actor；非根节点照常驱动（P2）。
                        logger.info(
                            'root turn deferred: phase={} paused={} task={}',
                            root_phase,
                            self._node_operator_paused(root_node),
                            task_id,
                        )
                        result = NodeFinalResult(
                            status='success',
                            delivery_status='partial',
                            summary='root is parked; waiting for a wake source',
                            answer='',
                            evidence=[],
                            remaining_work=[],
                            blocking_reason='',
                        )
                    else:
                        try:
                            # 结算拍包装：根回合在飞期间验收裁决落地即结算并提醒上游，
                            # 不再等根回合收口（实盘 task:f6c64108e01d）。
                            result = await self._execute_root_with_settlement_beats(
                                task_id=task_id,
                                dispatcher=dispatcher,
                                root_node_id=root_node.node_id,
                            )
                        except NodePausedError as exc:
                            # 根在回合中暂停（error/manual/agent）：落暂停，根停着，
                            # actor 继续把非根节点驱动到静止，而不是直接 return 让
                            # finally 的 dispatcher.close() 取消全部在飞子节点。
                            self._land_node_pause_from_signal(
                                task_id,
                                exc.node_id or root_node.node_id,
                            )
                            result = NodeFinalResult(
                                status='success',
                                delivery_status='partial',
                                summary='root paused; driving remaining nodes',
                                answer='',
                                evidence=[],
                                remaining_work=[],
                                blocking_reason='',
                            )
                        else:
                            if self._is_final_submission_result(result):
                                result = await self._run_final_acceptance_if_needed(task_id)
                    # 根回合（或最终验收）结束后，子节点与验收节点由派发循环独立推进；
                    # 根停靠/暂停时循环返回 control_only，等下一次投递或显式 resume。
                    result, control_only_return = await self._drive_scheduler_loop(
                        task_id=task_id,
                        dispatcher=dispatcher,
                        root_node_id=root_node.node_id,
                        current_result=result,
                    )
                    if control_only_return:
                        return
        except NodePausedError as exc:
            control_only_return = True
            # 磁盘治理（P0）：pause 状态落库是表现层写入，磁盘满时失败只丢展示，
            # 不得让二次写盘异常穿透 run_task（2026-09-09 连锁暂停事故路径）。
            self._land_node_pause_from_signal(
                task_id,
                exc.node_id or str(getattr(root_node, 'node_id', '') or ''),
            )
            # 兜底：根暂停也绝不以 dispatcher.close() 取消仍活着的非根 entry。
            # 先把它们驱动到静止，actor 才退出。
            try:
                await self._drive_scheduler_loop(
                    task_id=task_id,
                    dispatcher=dispatcher,
                    root_node_id=str(
                        getattr(root_node, 'node_id', '') or task_record.root_node_id or ''
                    ),
                    current_result=NodeFinalResult(
                        status='success',
                        delivery_status='partial',
                        summary='root paused; driving remaining nodes',
                        answer='',
                        evidence=[],
                        remaining_work=[],
                        blocking_reason='',
                    ),
                )
            except Exception:
                logger.exception('root-pause fallback scheduler drive failed: task={}', task_id)
            return
        except TaskPausedError:
            try:
                self._log_service.set_pause_state(task_id, pause_requested=True, is_paused=True)
            except Exception:
                pass
            return
        except asyncio.CancelledError:
            latest = self._store.get_task(task_id)
            if latest is not None and bool(latest.pause_requested) and not bool(latest.cancel_requested):
                try:
                    self._log_service.set_pause_state(task_id, pause_requested=True, is_paused=True)
                except Exception:
                    pass
                return
            if latest is None or not bool(latest.cancel_requested):
                # 引擎级中断（worker 进程退出收尾、进程内杂散取消），不是用户
                # 取消：绝不落 failed/canceled 终态——任务保持 in_progress，交给
                # 下一个 worker 启动的 _recover_interrupted_task 恢复重排；进程
                # 仍活着时尽力即时重排（2026-09-16 task:eacd0f0467b7 事故：
                # 有序退出把任务终态化成 canceled，抢先于启动恢复，任务永久丢失）。
                # 用户取消的终态由 cancel_task 服务路径与 cancel_requested 分支保证。
                self._requeue_interrupted_task_best_effort(task_id)
                control_only_return = True
                return
            result = NodeFinalResult(
                status='failed',
                delivery_status='blocked',
                summary='canceled',
                answer='',
                evidence=[],
                remaining_work=[],
                blocking_reason='canceled',
            )
        except Exception as exc:
            if is_resource_exhaustion(exc) and root_node is not None:
                # 资源耗尽（内存/ENOMEM/SQLite out of memory）是环境问题，不是任务
                # 业务失败：把根节点转成可恢复的 error 暂停，任务保持 in_progress，
                # 交给 resume 或重启恢复。直接判 failed 会把可恢复的引擎级错误写成
                # 不可逆终态（2026-12-10 task:93f215c1db72）。
                text = describe_exception(exc)
                try:
                    self._node_runner._mark_node_paused(
                        task_id,
                        root_node.node_id,
                        reason='error',
                        remark=text,
                        escalation_reason=text,
                    )
                except Exception:
                    pass
                control_only_return = True
                return
            text = describe_exception(exc)
            result = NodeFinalResult(
                status='failed',
                delivery_status='blocked',
                summary=text,
                answer='',
                evidence=[],
                remaining_work=[],
                blocking_reason=text,
            )
        finally:
            # getattr 防御：轻量 stub（object.__new__）不经过 __init__。
            sweeps = getattr(self, '_release_sweeps', None)
            if sweeps is not None:
                sweep = sweeps.pop(task_id, None)
                if sweep is not None and not sweep.done():
                    sweep.cancel()
            await dispatcher.close()
            self._dispatchers.pop(task_id, None)
            if self.node_watchdog is not None and hasattr(self.node_watchdog, 'cancel_task'):
                self.node_watchdog.cancel_task(task_id)
            latest = self._store.get_task(task_id)
            root = self._store.get_node(latest.root_node_id) if latest is not None else None
            if (
                latest is not None
                and not latest.is_paused
                and not control_only_return
                and result.status in {'success', 'failed'}
                # 与 `_mark_finished` 同一判据：partial（enter_wait 停靠/等子/等验收/
                # 冻结）不是交付，绝不能由这条裸写把根节点推成终态。
                and (result.status == 'failed' or str(result.delivery_status or '').strip() == 'final')
            ):
                if root is not None and root.status == 'in_progress':
                    self._log_service.update_node_status(
                        task_id,
                        latest.root_node_id,
                        status=result.status,
                        final_output=result.output,
                        failure_reason='' if result.status == 'success' else result.failure_text,
                    )
                else:
                    self._log_service.refresh_task_view(task_id, mark_unread=True)
            latest = self._store.get_task(task_id)
            if self._stall_notifier is not None and latest is not None:
                if bool(getattr(latest, 'is_paused', False)) or bool(getattr(latest, 'pause_requested', False)):
                    self._stall_notifier.pause_task(task_id)
                elif str(getattr(latest, 'status', '') or '').strip().lower() in {'success', 'failed'}:
                    self._stall_notifier.terminal_task(latest)

    async def _drain_acceptance_verdicts(self, task_id: str) -> bool:
        """验收节点终局后，把裁决落到被验执行节点上（调度闸门模型的收口）。

        旧模型里 `_run_child_pipeline` 在同一个协程里依次驱动执行与验收，裁决的落账
        是它的私有步骤；拆掉那条循环后，验收节点的回合由调度器独立跑完，必须由这里
        把"验收节点已终局 + 握手仍在等裁决"这个持久组合翻译成下一步动作：

        * 通过 → 给被验执行节点签发成功终态（会向父节点发 `child_final`）；
        * 普通驳回 → 已有逻辑把双方复活、写回反馈；下一轮由可派发扫描重新拾起；
        * 不可修复驳回 → 给被验执行节点签发失败终态。

        只按持久状态判定，因此**幂等**：裁定落账后握手不再是"待裁决"，重复扫描是空转。
        这是 R13 的收口点——漏掉它，子节点提交后会永久停在 `waiting_acceptance`。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return False
        progressed = False
        pending_states = {
            ACCEPTANCE_STATE_WAITING_ACCEPTANCE,
        }
        for projection in list(self._store.list_acceptance_node_projections(task_id) or []):
            node_id = str(projection.get('node_id') or '').strip()
            if not node_id:
                continue
            node_terminal = str(projection.get('status') or '').strip().lower() in {'success', 'failed'}
            persisted_verdict = normalize_result_payload(_decode_json_column(projection.get('result_payload')))
            if not node_terminal and persisted_verdict is None:
                continue
            node = self._store.get_node(node_id)
            if node is None:
                continue
            execution = self._node_runner._accepted_execution_node(task_id=task_id, acceptance=node)
            if execution is None:
                continue
            handshake = normalize_acceptance_handshake(
                (execution.metadata or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
            )
            handshake_state = str(handshake.get('state') or '').strip()
            named_node_id = str(handshake.get('acceptance_node_id') or '').strip()
            if named_node_id and named_node_id != str(node.node_id or '').strip():
                continue
            if not node_terminal:
                # 验收 entry 还在飞时不实时结算：这个分支本来只为崩溃窗口设计
                # （写结果→落终态之间被杀）。结算拍会把它实时观察到——活回合
                # 的 payload 写入与终态落库之间可能有 await 缝隙，抢跑会与回合
                # 自己的收口交叠。跳过；entry 收口必触发活动事件，下一拍再读。
                beat_dispatcher = self._dispatchers.get(str(task_id or '').strip())
                if beat_dispatcher is not None and beat_dispatcher.node_is_being_driven(
                    str(node.node_id or '').strip()
                ) is True:
                    continue
                # 裁决已落盘、节点行还没收口（pass 后被重放回路重置，或进程在
                # “写结果→落终态”之间被杀）：只认绑定当前提交的裁决，陈旧载荷不得
                # 被当成本次裁定。
                persisted_submission_id = str(getattr(persisted_verdict, 'submission_id', '') or '').strip()
                handshake_submission_id = str(handshake.get('latest_execution_submission_id') or '').strip()
                if (
                    persisted_submission_id
                    and handshake_submission_id
                    and persisted_submission_id != handshake_submission_id
                ):
                    continue
                if handshake_state not in pending_states:
                    continue
                result = persisted_verdict
                handled = await self._node_runner._handle_acceptance_node_result(
                    task=task,
                    acceptance=node,
                    result=result,
                )
                if is_acceptance_pass_hold_result(handled):
                    # pass 没落账：验收节点已被重置回 in_progress，由派发扫描再跑
                    # 一轮。这里不能算 progressed，否则派发循环会在同一静止拍空转。
                    continue
                progressed = True
                if str(getattr(handled, 'verdict', '') or '').strip() == 'reject_no_progress':
                    continue
                handled_status = str(getattr(handled, 'status', '') or '').strip().lower()
                handled_delivery = str(getattr(handled, 'delivery_status', '') or '').strip().lower()
                if handled_status == 'success' and handled_delivery == 'final':
                    self._node_runner.finalize_inspected_execution_node(
                        task_id=task_id, node_id=execution.node_id
                    )
                continue
            execution_terminal = str(getattr(execution, 'status', '') or '').strip().lower() in {
                'success',
                'failed',
            }
            if handshake_state not in pending_states:
                # 旧管线（或本函数的上一次运行）已经落过账，只差把执行节点行收尾：
                # 握手 accepted / rejected_terminal 且执行节点仍非终态，是旧模型把
                # "结果"记在 spawn entry 上、节点行没动留下的形态。补上终态才会
                # 触发 child_final，也才会让父节点的批次完成判据满足。
                if execution_terminal:
                    continue
                if bool(getattr(execution, 'is_paused', False)) or bool(
                    getattr(execution, 'pause_requested', False)
                ):
                    # 异常暂停（reject_no_progress 或看门狗）是人工裁决面：不许在这里
                    # 被 "补终态" 静默改写成 failed。
                    continue
                if handshake_state == ACCEPTANCE_STATE_ACCEPTED and str(node.status or '').strip().lower() == 'success':
                    self._node_runner.finalize_inspected_execution_node(
                        task_id=task_id, node_id=execution.node_id
                    )
                    progressed = True
                elif handshake_state == ACCEPTANCE_STATE_REJECTED_TERMINAL and str(node.status or '').strip().lower() == 'failed':
                    self._node_runner.finalize_inspected_execution_node(
                        task_id=task_id,
                        node_id=execution.node_id,
                        failure_reason=str(node.failure_reason or 'acceptance rejected without retry').strip()
                        or 'acceptance rejected without retry',
                    )
                    progressed = True
                continue
            result = self._node_runner._result_from_record(node)
            handled = await self._node_runner._handle_acceptance_node_result(
                task=task,
                acceptance=node,
                result=result,
            )
            if is_acceptance_pass_hold_result(handled):
                continue
            progressed = True
            if str(getattr(handled, 'verdict', '') or '').strip() == 'reject_no_progress':
                # 被验节点已在裁决处理里转暂停·abnormal；这里不能再补终态。
                continue
            handled_status = str(getattr(handled, 'status', '') or '').strip().lower()
            handled_delivery = str(getattr(handled, 'delivery_status', '') or '').strip().lower()
            if handled_status == 'success' and handled_delivery == 'final':
                self._node_runner.finalize_inspected_execution_node(
                    task_id=task_id, node_id=execution.node_id
                )
            elif handled_status == 'failed' and handled_delivery == 'blocked':
                self._node_runner.finalize_inspected_execution_node(
                    task_id=task_id,
                    node_id=execution.node_id,
                    failure_reason=str(
                        getattr(handled, 'blocking_reason', '') or getattr(handled, 'summary', '') or ''
                    ).strip()
                    or 'acceptance rejected without retry',
                )
        return progressed

    async def _run_root_round_settlement_beat(self, task_id: str) -> None:
        """根回合在飞期间的结算拍（实盘 task:f6c64108e01d）。

        run_task 阻塞在 `execute_node(root)` 等根回合收口时调度循环不运行，
        验收裁决的结算随之悬置——子验收早已 pass 并终局，被验执行节点却停在
        `waiting_acceptance`，`child_final` 与上游唤醒（默认档即时、批次档
        全部完成才放行）一并迟到。结算拍借 dispatcher 活动事件在这段窗口里
        跑与调度循环序言相同的三步：冲刷终局消息（批次放行由 `child_final`
        投递内的 `release_wait_all_batch_if_settled` 驱动，随投递及时）、对齐
        spawn 轮完成度、收验收裁决。

        拍内只做结算：可派发扫描、等待图破环、全员停靠不变量仍归调度循环，
        根回合收口后照常执行。拍内异常只记日志，绝不打断根回合等待。
        """
        try:
            await self._node_runner.wait_pending_terminal_messages()
            self._node_runner.reconcile_spawn_round_completion(task_id)
            await self._drain_acceptance_verdicts(task_id)
        except Exception:
            logger.exception('root-round settlement beat failed: task={}', task_id)

    async def _execute_root_with_settlement_beats(
        self,
        *,
        task_id: str,
        dispatcher: 'TaskNodeDispatcher',
        root_node_id: str,
    ) -> NodeFinalResult:
        """`execute_node(root)` 的结算拍包装：等根回合的同时及时结算验收裁决。

        入队必须同步（`entry_future`，与直接 await 同一时机）——若用
        `ensure_future(execute_node(...))` 推迟一拍，恢复路径先建的 entry 会在
        缝隙里跑完，`_get_or_create_entry` 看到"future 已解析 + 节点非终态"就
        弹出重建，根被跑两轮（test_task_paused_root_runs_in_the_same_pickup
        抓到的回归）。等待让位给活动事件：验收 entry 一收口立即返回并跑一拍；
        `wait_activity` 是 clear-then-wait，超时兜底防竞态漏拍。调度循环此刻
        尚未启动，本协程是唯一等待者。取消语义与 `await shield(...)` 一致：
        取消只打断等待，entry future 由 dispatcher 权威管理。
        """
        entry_future = dispatcher.entry_future(root_node_id)
        while not entry_future.done():
            activity_wait = asyncio.ensure_future(
                dispatcher.wait_activity(timeout=_ROOT_ROUND_BEAT_TIMEOUT_SECONDS)
            )
            await asyncio.wait({entry_future, activity_wait}, return_when=asyncio.FIRST_COMPLETED)
            activity_wait.cancel()
            if entry_future.done():
                break
            await self._run_root_round_settlement_beat(task_id)
        return entry_future.result()

    def schedule_node_nowait(self, task_id: str, node_id: str) -> bool:
        """NodeRunner 的子节点立即派发口。没有活跃 dispatcher 时返回 False，
        由下一次 `run_task` 的可派发扫描兜底。"""
        dispatcher = self._dispatchers.get(str(task_id or '').strip())
        if dispatcher is None:
            return False
        dispatcher.schedule_node(str(node_id or '').strip())
        return True

    def _frame_phase(self, task_id: str, node_id: str) -> str:
        try:
            frame = self._log_service.read_runtime_frame(task_id, node_id)
        except Exception:
            return ''
        return str((frame or {}).get('phase') or '') if isinstance(frame, dict) else ''

    @staticmethod
    def _is_final_submission_result(result: NodeFinalResult) -> bool:
        """只有真实提交（success + final）才允许进入最终验收。

        `enter_wait` 等控制回合也返回 `success`，但 `delivery_status='partial'`；
        把它们当成提交会凭空创建一颗最终验收节点。
        """
        return (
            str(getattr(result, 'status', '') or '').strip().lower() == 'success'
            and str(getattr(result, 'delivery_status', '') or '').strip().lower() == 'final'
        )

    def _unread_rows(self, task_id: str, node_id: str) -> list[Any]:
        try:
            return [
                item
                for item in list(self._store.list_task_node_notifications(task_id, node_id) or [])
                if str(item.status or '').strip() == 'delivered'
                and not notification_is_held(item)
            ]
        except Exception:
            return []

    def _node_has_unread(self, task_id: str, node_id: str) -> bool:
        return bool(self._unread_rows(task_id, node_id))

    def _execution_dispatch_held_by_acceptance(
        self,
        *,
        node: Any,
        unread_rows: list[Any],
    ) -> bool:
        """I1：等裁决的执行节点只由 `acceptance_verdict` 开新回合。

        未消费的用户/前门/父级消息只落箱：验收回合尾块会把它们镜像给验收方，
        pass 落账前还会复核"这一轮没看过的通知"。把有未读当成派发理由，会让
        节点在"提交在审"期间继续跑（实盘 task:4cbfa55c5ab1：提交后 40 秒被
        19:16:15 的前门通知重新带起，连续工作 32 分钟，验收一次没起跑）。
        """
        if str(getattr(node, 'node_kind', '') or '').strip().lower() != KIND_EXECUTION:
            return False
        handshake = normalize_acceptance_handshake(
            (getattr(node, 'metadata', None) or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
        )
        if str(handshake.get('state') or '').strip() != ACCEPTANCE_STATE_WAITING_ACCEPTANCE:
            return False
        return not any(
            str(getattr(row, 'kind', '') or '').strip() == KIND_ACCEPTANCE_VERDICT
            for row in unread_rows
        )

    def _wake_policy_allows_dispatch(
        self,
        *,
        task_id: str,
        node: Any,
        unread_rows: list[Any],
        records: list[Any],
    ) -> bool:
        """停靠中的节点只要有可注入未读就复派；批次等待不再参与停靠判据。

        唯一例外是 I1：执行节点正在等验收裁决时，未读不构成开回合的理由。
        """
        _ = records
        if not unread_rows:
            return False
        if self._execution_dispatch_held_by_acceptance(node=node, unread_rows=unread_rows):
            logger.debug(
                'node dispatch skipped: under acceptance with unread notice: '
                'task={} node={} unread={}',
                task_id,
                str(getattr(node, 'node_id', '') or '').strip(),
                len(unread_rows),
            )
            return False
        return True

    async def _dispatch_runnable_nodes(self, task_id: str, dispatcher: 'TaskNodeDispatcher') -> bool:
        """把"现在就该跑、却没人跑"的节点交给调度器。

        判据只看持久状态，不看"上一次是不是刚跑过"：

        * 执行节点：信箱有未读，或**还没有任何运行帧**（刚创建、第一次起跑）。
          有帧且无未读 = 停靠中（等待消息/等验收），再派发只会让它空转一回合。
          停靠中的节点只要有可注入未读就复派；批次 held 行不计入未读。
          例外是 I1：握手 `waiting_acceptance` 的执行节点不因未读复派，
          只有 `acceptance_verdict` 能让它开新回合。
        * 验收节点：只认绑定执行节点的待裁定提交（与回合入口同一冻结判据）；
          未读消息、定时唤醒等只落箱，不参与派发。被验节点已终态时不派发
          （没有可检验的对象；T15 的联动由 P4 收口）。

        根节点不在本道：它的第一回合由 `run_task` 显式驱动，之后的复活走唤醒路径。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return False
        root_node_id = str(getattr(task, 'root_node_id', '') or '').strip()
        dispatched = False
        # 整任务全行读（`list_nodes`）在实盘是秒级的同步 IO，放在调度循环里每次迭代都
        # 付一次；这里先窄读过滤键，活下来的候选才回表取整行。
        projections = list(self._store.list_node_dispatch_projections(task_id) or [])
        for projection in projections:
            node_id = str(projection.get('node_id') or '').strip()
            if not node_id:
                continue
            if str(projection.get('status') or '').strip().lower() in {'success', 'failed'}:
                continue
            if bool(projection.get('is_paused')) or bool(projection.get('pause_requested')):
                continue
            if dispatcher.node_is_being_driven(node_id) is True:
                continue
            node = self._store.get_node(node_id)
            if node is None:
                continue
            unread_rows = self._unread_rows(task_id, node_id)
            unread = bool(unread_rows)
            if node_id == root_node_id:
                # 根的第一回合由 run_task 显式驱动；这里只处理"根停靠着、信箱里有未读"
                # 的复活（投递时唤醒可能已失败，或消息是在进程重启前落箱的）。没有
                # 未读就不能重派：那会让一个等待中的根空转一回合。
                if not unread:
                    continue
                if not self._wake_policy_allows_dispatch(
                    task_id=task_id, node=node, unread_rows=unread_rows, records=projections
                ):
                    continue
                dispatcher.schedule_node(node_id)
                dispatched = True
                continue
            if str(getattr(node, 'node_kind', '') or '').strip().lower() == KIND_ACCEPTANCE:
                execution = self._node_runner._accepted_execution_node(task_id=task_id, acceptance=node)
                if execution is None:
                    continue
                if str(getattr(execution, 'status', '') or '').strip().lower() in {'success', 'failed'}:
                    continue
                if bool(getattr(execution, 'is_paused', False)) or bool(
                    getattr(execution, 'pause_requested', False)
                ):
                    # 被验节点处于暂停（看门狗/人工）：它这一轮没有结束，验收不得先跑。
                    # 实盘 task:a0d1bd9bc9fa：执行节点 14:42:52 被判停后，验收仍在跑。
                    continue
                if dispatcher.node_is_being_driven(execution.node_id) is True:
                    # 被验节点此刻在跑（可能被别的消息重新激活）：派发验收只会去审一份
                    # 它正在改写中的旧提交。等它停靠（waiting_acceptance）或再次提交
                    # （握手 ref 变化）后再派。
                    continue
                if self._node_runner.acceptance_dispatch_block_reason(task=task, node=node):
                    continue
                dispatcher.schedule_node(node_id)
                dispatched = True
                continue
            if not unread:
                # 已提交、正等验收裁决的节点不重派：收尾回合会删掉运行帧，
                # “无帧”不等于“没起跑过”；再派一次只会在等裁决期间重复提交
                # （实盘：同一子节点 11 秒内三次交付，把刚通过的验收反复重开）。
                if self._execution_dispatch_held_by_acceptance(node=node, unread_rows=[]):
                    continue
                try:
                    frame = self._log_service.read_runtime_frame(task_id, node_id)
                except Exception:
                    frame = None
                if frame is not None:
                    continue
            if unread and not self._wake_policy_allows_dispatch(
                task_id=task_id, node=node, unread_rows=unread_rows, records=projections
            ):
                continue
            dispatcher.schedule_node(node_id)
            dispatched = True
        return dispatched

    def _consume_root_entry_pause(self, dispatcher: 'TaskNodeDispatcher', root_node_id: str) -> bool:
        """后起根回合被暂停时，异常留在没人 await 的 future 上——这里取走并报告。"""
        entry = dispatcher._entries.get(str(root_node_id or '').strip())
        if entry is None or not entry.future.done() or entry.future.cancelled():
            return False
        exc = entry.future.exception()
        return isinstance(exc, (NodePausedError, TaskPausedError))

    def _fail_remaining_nodes(self, task_id: str, dispatcher: 'TaskNodeDispatcher', reason: str) -> None:
        """任务已终局/取消：非根非终态节点不再有消费者，落成可解释的终态。

        T15：验收节点不按“残留节点”处理，而是随被验收节点终局、状态一致。
        """
        task = self._store.get_task(task_id)
        root_node_id = str(getattr(task, 'root_node_id', '') or '').strip() if task is not None else ''
        for node in list(self._store.list_nodes(task_id) or []):
            node_id = str(getattr(node, 'node_id', '') or '').strip()
            if not node_id or node_id == root_node_id:
                continue
            if str(getattr(node, 'status', '') or '').strip().lower() in {'success', 'failed'}:
                continue
            if str(getattr(node, 'node_kind', '') or '').strip().lower() == KIND_ACCEPTANCE:
                execution = self._node_runner._accepted_execution_node(task_id=task_id, acceptance=node)
                execution_status = (
                    str(getattr(execution, 'status', '') or '').strip().lower() if execution is not None else ''
                )
                if execution_status in {'success', 'failed'}:
                    try:
                        self._log_service.update_node_status(
                            task_id,
                            node_id,
                            status=execution_status,
                            final_output=(
                                '随被验收节点终局（T15）：被验收节点已完成。'
                                if execution_status == 'success'
                                else '随被验收节点终局（T15）：被验收节点已失败。'
                            ),
                            failure_reason='' if execution_status == 'success' else '被验收节点已失败',
                        )
                        current = normalize_acceptance_handshake(
                            (execution.metadata or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
                        )
                        self._node_runner._update_execution_acceptance_handshake(
                            node_id=execution.node_id,
                            state=(
                                ACCEPTANCE_STATE_ACCEPTED
                                if execution_status == 'success'
                                else ACCEPTANCE_STATE_CANCELED_BY_EXECUTION_FAILURE
                            ),
                            acceptance_node_id=node_id,
                            rejection_count=int(current.get('rejection_count') or 0),
                            latest_execution_result_ref=str(current.get('latest_execution_result_ref') or ''),
                            latest_execution_result_summary=str(current.get('latest_execution_result_summary') or ''),
                            latest_rejection_feedback_ref=str(current.get('latest_rejection_feedback_ref') or ''),
                            latest_rejection_feedback_summary=str(current.get('latest_rejection_feedback_summary') or ''),
                        )
                    except Exception:
                        logger.exception('failed to settle acceptance node: task={} node={}', task_id, node_id)
                    continue
            try:
                self._node_runner.fail_paused_node(
                    task_id, node_id, reason, notify_parent=False
                )
            except Exception:
                logger.exception('failed to settle leftover node: task={} node={}', task_id, node_id)

    async def _break_wait_cycles(self, task_id: str) -> bool:
        """等待图环检测（P6 兜底）：命中则强制唤醒环里最靠近根的节点。

        判据只读持久事实：节点行 + 帧相位 + 握手状态。停靠节点可被任意消息唤醒，
        不参与成环；终态节点会发出终局消息，也不参与。

        全员停靠分支还要排掉三类"其实有人能推进"的形态：信箱里有可注入未读
        （派发路径会开回合）、帧里挂着在飞工具调用（它在做事，交给 stranded
        重派与看门狗）、以及自设闹钟或节点事件订阅在臂（唤醒源在场，见
        `node_ids_with_armed_wakes`）。缺这几条会把正常排队读成死锁。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return False
        records = self._wait_graph_records(task_id)
        frames = self._wait_graph_frames(task_id)
        wakeable_node_ids: list[str] = []
        busy_node_ids: list[str] = []
        for node_id, frame in frames.items():
            if str(frame.get('phase') or '').strip() != 'waiting_explicit':
                continue
            if self._node_has_unread(task_id, node_id):
                # 可注入未读本身就是唤醒源：派发路径会为它开回合。
                wakeable_node_ids.append(node_id)
            if self._frame_has_inflight_tools(frame):
                # 相位写着停靠、工具却还在飞：这是 stranded 形态，不归等待图点火。
                busy_node_ids.append(node_id)
        nodes = build_wait_nodes(
            records=records,
            frames=frames,
            handshake_lookup=lambda record: normalize_acceptance_handshake(
                (getattr(record, 'metadata', None) or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
                if isinstance(getattr(record, 'metadata', None), dict)
                else {}
            ),
        )
        # `waiting_for: tool` 的声明只有在后台台账确实还有活工作时才算唤醒源。
        # 台账空了就说明那条 always-waking 消息永远不会来——此时它必须落回强制
        # 唤醒集合，这正是"可证伪声明"相对 frontdoor 的差别所在。
        tool_live_node_ids: list[str] = []
        manager = getattr(self._node_runner, '_node_background_job_manager', None)
        for node in nodes:
            if not node.wait_tool or node.phase != 'waiting_explicit':
                continue
            if node_has_live_background_work(
                store=self._store,
                task_id=task_id,
                node_id=node.node_id,
                manager=manager,
            ):
                tool_live_node_ids.append(node.node_id)
        cycles = find_wait_cycles(nodes)
        if not cycles:
            # 没有可证明的环，仍可能全员停靠：每个执行节点都不持有回合，而没有任何
            # 一个声明在等外部输入。那种状态没有唤醒源，只能等失速告警——把它当成
            # 一个环来打破，让"静默全员停靠"在结构上不可达。
            all_parked = find_all_parked_waits(
                nodes,
                wakeable_node_ids=wakeable_node_ids,
                busy_node_ids=busy_node_ids,
                tool_live_node_ids=tool_live_node_ids,
                armed_wake_node_ids=node_ids_with_armed_wakes(self._store, task_id),
            )
            if not all_parked:
                return False
            return await self._force_wake_parked(
                task_id=task_id,
                node_ids=all_parked,
                label='all-parked deadlock',
                reason=(
                    '【运行时等待图检测】任务里所有执行节点都已停靠，且没有任何节点声明在等外部输入：'
                    + '、'.join(all_parked)
                    + '。没有谁会来唤醒它们，已强制唤醒本节点；请根据当前事实决定继续推进、调整要求还是终止这条分支。'
                ),
            )
        broke = False
        for cycle in cycles:
            broke = await self._force_wake_parked(
                task_id=task_id,
                node_ids=cycle,
                label='wait-for cycle',
                reason=(
                    '【运行时等待图检测】检测到等待成环：'
                    + ' → '.join(cycle)
                    + '。已强制唤醒本节点以打破死锁；请根据当前事实决定继续推进、调整要求还是终止这条分支。'
                ),
            ) or broke
        return broke

    def _wait_graph_records(self, task_id: str) -> list[Any]:
        """等待图建模用的节点行：优先走窄读口，缺席或读失败时回落整行读。

        整行读在实盘大任务上是秒级的（273 行 / 46.8 MB：取数 379 ms + 解析 575 ms），
        而等待图只用到父子关系、深度、类型、状态、两个暂停位与四个停靠/握手键。
        """
        reader = getattr(self._store, 'list_node_reconcile_projections', None)
        rows: list[dict[str, Any]] | None = None
        if callable(reader):
            try:
                rows = list(reader(task_id) or [])
            except Exception:
                rows = None
        if rows is None:
            return list(self._store.list_nodes(task_id) or [])
        records: list[Any] = []
        for row in rows:
            metadata: dict[str, Any] = {
                NODE_WAIT_TARGETS_KEY: list(row.get('wait_targets') or []),
                NODE_WAIT_EXTERNAL_KEY: bool(row.get('wait_external')),
                NODE_WAIT_TOOL_KEY: bool(row.get('wait_tool')),
            }
            if row.get('accepted_node_id'):
                metadata['accepted_node_id'] = row.get('accepted_node_id')
            if row.get('acceptance_handshake'):
                metadata[ACCEPTANCE_HANDSHAKE_KEY] = row.get('acceptance_handshake')
            records.append(
                SimpleNamespace(
                    node_id=str(row.get('node_id') or '').strip(),
                    parent_node_id=str(row.get('parent_node_id') or '').strip(),
                    depth=int(row.get('depth') or 0),
                    node_kind=str(row.get('node_kind') or '').strip(),
                    status=str(row.get('status') or '').strip(),
                    is_paused=bool(row.get('is_paused')),
                    pause_requested=bool(row.get('pause_requested')),
                    metadata=metadata,
                )
            )
        return records

    def _wait_graph_frames(self, task_id: str) -> dict[str, dict[str, Any]]:
        """等待图用的帧：相位走列读（一次查询），只有停靠节点才读帧正文。

        在飞工具判据要 `active_round_tool_call_ids` 与 `tool_calls`，判定档的列读不含
        这两个字段，所以仍按节点读正文——但只读相位是 `waiting_explicit` 的那几个，
        不再为整任务的每个节点各读一次帧。
        """
        frames: dict[str, dict[str, Any]] = {}
        try:
            state = self._log_service.read_runtime_state(task_id, frame_mode='stall') or {}
        except Exception:
            state = {}
        for raw_node_id, raw_phase in dict(state.get('node_phases') or {}).items():
            node_id = str(raw_node_id or '').strip()
            if not node_id:
                continue
            frames[node_id] = {'phase': str(raw_phase or '').strip()}
        for node_id, frame in frames.items():
            if str(frame.get('phase') or '').strip() != 'waiting_explicit':
                continue
            try:
                payload_reader = getattr(self._log_service, 'read_runtime_frame_payload', None)
                payload = payload_reader(task_id, node_id) if callable(payload_reader) else None
                if payload is None:
                    payload = self._log_service.read_runtime_frame(task_id, node_id)
            except Exception:
                payload = None
            if isinstance(payload, dict):
                frame.update(payload)
                frame['phase'] = str(payload.get('phase') or frame.get('phase') or '').strip()
        return frames

    async def _force_wake_parked(
        self,
        *,
        task_id: str,
        node_ids: list[str],
        label: str,
        reason: str,
    ) -> bool:
        """唤醒 `node_ids` 里最浅的那个停靠节点，并投一条说明原因的通知。

        通知走 `create_task` 异步投递，调用方不能假设它已经落箱。同一节点在冷却窗口
        内不重复点火：节点被叫醒后立刻又停靠回去，等待图看到的仍是同一个形态。
        """
        node_id = str((node_ids or [''])[0] or '').strip()
        if not node_id:
            return False
        node = self._store.get_node(node_id)
        if node is not None and self._node_operator_paused(node):
            # 等待图不是唤醒源：暂停节点只由显式恢复动作复活。
            try:
                logger.info('parked-wake skipped: node paused task={} node={}', task_id, node_id)
            except Exception:
                pass
            return False
        cooldown_key = (str(task_id or '').strip(), node_id)
        last_fired_at = self._wait_graph_fired_at.get(cooldown_key)
        now = time.monotonic()
        if last_fired_at is not None and (now - last_fired_at) < _WAIT_GRAPH_REFIRE_COOLDOWN_SECONDS:
            try:
                logger.info(
                    'parked-wake skipped: cooldown task={} node={} since={:.1f}s',
                    task_id,
                    node_id,
                    now - last_fired_at,
                )
            except Exception:
                pass
            return False
        try:
            await self.resume_node_entry(task_id, node_id)
        except Exception:
            logger.exception('parked-wake resume failed: task={} node={}', task_id, node_id)
        self._wait_graph_fired_at[cooldown_key] = time.monotonic()
        notifier = self.wait_cycle_notifier
        if callable(notifier):
            try:
                notifier(task_id=task_id, node_id=node_id, reason=reason)
            except Exception:
                logger.exception('parked-wake notice failed: task={} node={}', task_id, node_id)
        try:
            logger.warning('{} broken: task={} nodes={}', label, task_id, node_ids)
        except Exception:
            pass
        return True

    async def _drive_scheduler_loop(
        self,
        *,
        task_id: str,
        dispatcher: 'TaskNodeDispatcher',
        root_node_id: str,
        current_result: NodeFinalResult,
    ) -> tuple[NodeFinalResult, bool]:
        """任务演员的派发循环：跑到静止，再决定"继续等消息"还是"任务终局"。

        返回 `(result, control_only)`。`control_only=True` 表示根节点仍非终态且已无可
        派发的工作——它停靠在信箱上，下一次投递会重新入队/直接复活它的执行器。

        循环顺序是固定的：
        1. 等终局消息投递完（父节点的唤醒由投递完成触发；等待有界，超时留读数后
           继续跑循环，收工判定仍由 `has_pending_terminal_messages` 挡住）；
        2. 收验收裁决（可能复活执行节点或给执行节点签发终态）；
        3. 把"该跑却没人在跑"的节点交给调度器（含刚创建的子节点）；
        4. 有活执行器就等一次现场变化——但先按节流判一次"根是不是悬空"
           （兄弟在跑也可能根没人跑）；全都静止再看根节点与任务状态。
        """
        task_snapshot = None
        root_revivals = 0
        while True:
            await self._node_runner.wait_pending_terminal_messages()
            # 非阻塞派生的轮次完成度从节点行派生：没有父协程的 gather 来宣布它。
            self._node_runner.reconcile_spawn_round_completion(task_id)
            if await self._drain_acceptance_verdicts(task_id):
                continue
            if await self._dispatch_runnable_nodes(task_id, dispatcher):
                continue
            # 有执行器活着就还没到"全员停靠"：先让它跑，结束（`_finish_entry` 会
            # set 活动事件）后再判等待图。顺序反了会把"刚派发、尚未被事件循环
            # 调度"的 entry 读成死锁；而强制唤醒这条路径没有真正的让出点，
            # 事件循环被独占后那个 entry 永远拿不到 CPU——实盘
            # task:fae072c92fb6 同一对日志重复 291,777 次、持续 5.8 小时。
            if dispatcher.has_live_entries():
                # "兄弟还活着"不等于"根有执行器"：根的回合可能在兄弟跑之前就没了
                # （进程重启 / 引擎级中断），而它停在在飞相位上。旧写法靠下面这条
                # `wait_activity` 一直等到最后一个兄弟收尾，根只能陪等——实盘
                # task:93f215c1db72 node:3820faa6df41：13:44:26 的 exec 被退出中断，
                # 14:10 最后一个兄弟结束才复活，26 分钟。探针按 30s 节流，成本有界。
                if (
                    root_revivals < _ROOT_STRANDED_REVIVAL_ATTEMPTS
                    and self._stranded_root_probe_due(task_id)
                    and self._root_stranded_without_executor(task_id, dispatcher, root_node_id)
                ):
                    root_revivals += 1
                    outcome = await self._try_revive_stranded_root(
                        task_id, root_node_id, attempt=root_revivals
                    )
                    if outcome in {'resumed', 'deferred'}:
                        continue
                await dispatcher.wait_activity()
                continue
            # 只剩停靠节点时哨一次等待图：成环就强制唤醒最靠近根的节点。
            if await self._break_wait_cycles(task_id):
                continue
            # 静止一拍：让最后排定的唤醒/投递任务先跑，避免把"消息还在路上"当成无事可做。
            await asyncio.sleep(0)
            if dispatcher.has_live_entries() or self._node_runner.has_pending_terminal_messages():
                continue
            task_snapshot = self._store.get_task(task_id)
            root = self._store.get_node(root_node_id)
            if task_snapshot is None or root is None:
                return current_result, False
            if bool(getattr(task_snapshot, 'cancel_requested', False)):
                self._fail_remaining_nodes(task_id, dispatcher, 'canceled')
                return (
                    NodeFinalResult(
                        status='failed',
                        delivery_status='blocked',
                        summary='canceled',
                        answer='',
                        evidence=[],
                        remaining_work=[],
                        blocking_reason='canceled',
                    ),
                    False,
                )
            if bool(getattr(task_snapshot, 'is_paused', False)) or bool(
                getattr(task_snapshot, 'pause_requested', False)
            ):
                return current_result, True
            if str(getattr(root, 'status', '') or '').strip().lower() in {'success', 'failed'}:
                self._fail_remaining_nodes(task_id, dispatcher, 'parent task terminal')
                # 根在同一轮里刚被最终验收收口时，`current_result` 带着验收摘要与
                # check_result；只有它和节点行状态一致才沿用它，否则以库行为准。
                root_status = str(getattr(root, 'status', '') or '').strip().lower()
                if (
                    str(getattr(current_result, 'status', '') or '').strip().lower() == root_status
                    and str(getattr(current_result, 'delivery_status', '') or '').strip() == 'final'
                ):
                    return current_result, False
                return self._result_from_node(root), False
            if self._consume_root_entry_pause(dispatcher, root_node_id):
                return current_result, True
            if self._root_stranded_without_executor(task_id, dispatcher, root_node_id):
                if root_revivals < _ROOT_STRANDED_REVIVAL_ATTEMPTS:
                    root_revivals += 1
                    outcome = await self._try_revive_stranded_root(
                        task_id, root_node_id, attempt=root_revivals
                    )
                    if outcome in {'resumed', 'deferred'}:
                        continue
                self._park_stranded_root(task_id, root_node_id)
            return current_result, True

    def _stranded_root_probe_due(self, task_id: str) -> bool:
        """兄弟节点还活着时的悬空根探针节流：真值表示"这一拍可以判一次"。

        稳态拍是 0.5s，而判悬空要读节点行 + 运行帧 + 信箱；悬空这件事不会在 30 秒里
        改变，逐拍读只是白烧读车道。判据本身幂等，节流不改变结论，只改变读数频率。
        """
        normalized_task_id = str(task_id or '').strip()
        now = time.monotonic()
        last = self._stranded_root_probe_at.get(normalized_task_id, 0.0)
        if last and (now - last) < _STRANDED_ROOT_PROBE_INTERVAL_SECONDS:
            return False
        self._stranded_root_probe_at[normalized_task_id] = now
        return True

    async def _try_revive_stranded_root(self, task_id: str, root_node_id: str, *, attempt: int) -> str:
        """就地重派悬空根，返回 `resume_node_entry` 的 outcome（失败也不穿透）。

        调用方负责"这是不是悬空根"的判定与次数预算：这里只负责点一次火并留下读数，
        因为点不着火之后的处置（兄弟都跑完后 park，或继续陪等兄弟）取决于调用现场。
        """
        phase = self._frame_phase(task_id, root_node_id)
        try:
            outcome = await self.resume_node_entry(task_id, root_node_id, arm_verification=False)
        except Exception as exc:  # noqa: BLE001 - 复活失败也必须落到可解释的 outcome，不能穿透
            outcome = f'error:{exc!r}'
        try:
            logger.warning(
                'stranded root revival: task={} node={} phase={} attempt={} outcome={}',
                task_id,
                root_node_id,
                phase,
                attempt,
                outcome,
            )
        except Exception:
            pass
        return str(outcome or '')

    def _root_stranded_without_executor(
        self,
        task_id: str,
        dispatcher: 'TaskNodeDispatcher',
        root_node_id: str,
    ) -> bool:
        """根停在在飞相位却没有执行器 ⇒ 唤醒源已断，不是停靠。

        停靠（`waiting_explicit` / `waiting_acceptance`）的静止由下一次投递负责复活，
        所以 `run_task` 返回 control_only 是设计语义。停在 `before_model` /
        `waiting_tool_results` / `after_model` 却没有执行器、也没有未读，则相反：
        这一回合的执行体已经消失（引擎级中断、取消），dispatcher 里没有活 entry，
        根也不在派发扫描的范围内（`_dispatch_runnable_nodes` 对根只处理"有未读"）。
        `run_task` 若照旧返回 control_only 并关闭 dispatcher，任务会静默悬空到
        下一次 worker 启动（实盘 task:d82fca788a41：工具行 running 悬空 12 分钟）。

        判据是"**根自己**有没有执行器"，不是"整个任务还有没有活 entry"：兄弟子节点
        在跑的时候根同样可能是悬空的，而旧写法让这里一律返回 False，于是根只能等到
        最后一个兄弟收尾（实盘 task:93f215c1db72 node:3820faa6df41：13:44 工具中断，
        14:10 兄弟跑完才复活，26 分钟）。
        """
        if dispatcher.node_is_being_driven(root_node_id) is True:
            return False
        root = self._store.get_node(str(root_node_id or '').strip())
        if root is None:
            return False
        if str(getattr(root, 'status', '') or '').strip().lower() in {'success', 'failed'}:
            return False
        if self._node_operator_paused(root):
            return False
        if self._node_has_unread(task_id, root_node_id):
            return False
        try:
            frame = self._log_service.read_runtime_frame(task_id, root_node_id)
        except Exception:
            return False
        if not isinstance(frame, dict):
            return False
        if str(frame.get('phase') or '').strip() not in _ROOT_INFLIGHT_PHASES:
            return False
        return self._frame_has_inflight_tools(frame)

    @staticmethod
    def _frame_has_inflight_tools(frame: dict[str, Any]) -> bool:
        """帧里还挂着没有结果的工具调用——这一跳的送达判据（不是结果表有没有行）。

        只看相位不够：回合正常结束但节点未落终态（partial / 停靠）也会留下一个
        非终态行，那种形态由帧相位与投递负责，重派它只会白跑一回合。真正需要
        救的是"工具已经发出、结果没回来、执行器也没了"。
        """
        if list(frame.get('active_round_tool_call_ids') or []):
            return True
        for item in list(frame.get('tool_calls') or []):
            if not isinstance(item, dict):
                continue
            if str(item.get('status') or '').strip().lower() in {'running', 'queued'}:
                return True
        return False

    def _land_node_pause_from_signal(self, task_id: str, node_id: str) -> None:
        """把 `NodePausedError` 落的暂停位写进节点行（幂等，失败只丢展示）。"""
        normalized_node_id = str(node_id or '').strip()
        if not normalized_node_id:
            return
        try:
            self._log_service.set_node_pause_state(
                task_id,
                normalized_node_id,
                pause_requested=True,
                is_paused=True,
            )
        except Exception:
            pass

    def _park_stranded_root(self, task_id: str, root_node_id: str) -> None:
        """重派也点不着火：可见地 park，交给有裁定权的一方。

        错误行带 `pause_reason='error'`，正好是 `task_node_error` 心跳车道的选择条件，
        所以这里不需要新通报机制。pause 是可逆的（`resume_node` 能救回来），
        比留一个静默 `in_progress` 幽灵诚实——后者只能等 worker 重启。
        """
        phase = self._frame_phase(task_id, root_node_id)
        reason = (
            f'stranded_root: 根节点停在 {phase or "无帧"} 相位、没有执行器、信箱也没有未读；'
            '就地重派没能得到可运行的执行器。'
            '任务不会自己前进，需要确认是 resume 继续还是终止。这不是"节点失败了"。'
        )
        try:
            logger.warning(
                'stranded root parked: task={} node={} phase={}',
                task_id,
                root_node_id,
                phase,
            )
        except Exception:
            pass
        root = self._store.get_node(root_node_id)
        try:
            self._log_service.append_task_error_log(
                task_id=task_id,
                node_id=root_node_id,
                node_title=str(getattr(root, 'title', '') or getattr(root, 'goal', '') or ''),
                error_text=reason,
            )
        except Exception:
            logger.exception('stranded root error log failed: task={}', task_id)
            return
        try:
            self._node_runner._mark_node_paused(task_id, root_node_id, reason='error', remark=reason)
        except Exception:
            logger.exception('stranded root park failed: task={}', task_id)

    async def _resume_task_paused_nodes(self, task_id: str) -> list[str]:
        """恢复任务时重新挂起因任务暂停而停的节点。

        `resume_task` 只清任务标志。子节点带 `pause_reason='task'` 时如果没人清位、
        也没人重派，它们会永远停在 `in_progress + paused`：`_dispatch_runnable_nodes`
        跳过暂停节点，而有帧的非根节点本来就不在派发扫描范围内。

        只碰 `'task'`：`manual` / `agent` / `error` 是人工与故障暂停，恢复任务不得代清。
        停靠相位（`waiting_explicit` / `waiting_acceptance`）只清位不点火——恢复本身
        不是唤醒源；它们等下一次投递。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return []
        if bool(getattr(task, 'is_paused', False)) or bool(getattr(task, 'pause_requested', False)):
            return []
        resumed: list[str] = []
        for row in list(self._store.list_node_reconcile_projections(task_id) or []):
            node_id = str(row.get('node_id') or '').strip()
            if not node_id:
                continue
            if str(row.get('status') or '').strip().lower() in {'success', 'failed'}:
                continue
            if str(row.get('pause_reason') or '').strip().lower() != 'task':
                continue
            if not (bool(row.get('is_paused')) or bool(row.get('pause_requested'))):
                continue
            try:
                self._log_service.set_node_pause_state(
                    task_id,
                    node_id,
                    pause_requested=False,
                    is_paused=False,
                    pause_reason='',
                    remark='',
                )
            except Exception:
                logger.exception(
                    'task-paused node resume failed to clear flags: task={} node={}', task_id, node_id
                )
                continue
            if self._frame_phase(task_id, node_id) in PARKED_PHASES:
                try:
                    logger.info('task-paused node unparked (parked phase): task={} node={}', task_id, node_id)
                except Exception:
                    pass
                continue
            try:
                outcome = await self.resume_node_entry(task_id, node_id, arm_verification=False)
            except Exception:
                logger.exception('task-paused node resume failed: task={} node={}', task_id, node_id)
                continue
            if outcome in {'resumed', 'deferred'}:
                resumed.append(node_id)
            try:
                logger.info(
                    'task-paused node resumed: task={} node={} outcome={}',
                    task_id,
                    node_id,
                    outcome,
                )
            except Exception:
                pass
        return resumed

    async def _consume_resume_intents(self, task_id: str, dispatcher: 'TaskNodeDispatcher') -> list[str]:
        """在拾取道里消费点名 resume 意图，返回本轮落定的节点 id。

        顺序是合同的一部分：本条先于孤儿收尸。点名 resume 已把暂停位清掉，
        此刻节点"非终态 + 有帧 + 无执行器"与真正孤儿无法区分；唯一能证明它
        该被复活的就是这条持久意图。
        """
        list_due = getattr(self._store, 'list_due_task_node_resume_intents', None)
        claim = getattr(self._store, 'claim_task_node_resume_intent', None)
        finish = getattr(self._store, 'finish_task_node_resume_intent', None)
        if not callable(list_due) or not callable(claim) or not callable(finish):
            return []
        current = now_iso()
        try:
            intents = list(list_due(task_id, now=current) or [])
        except Exception:
            # 意图读不出来时按"没有意图"处理：收尸器照旧 park，不猜测（I4）。
            logger.exception('resume intent list failed: task={}', task_id)
            return []
        settled: list[str] = []
        for intent in intents:
            node_id = str(getattr(intent, 'node_id', '') or '').strip()
            if not node_id:
                continue
            claimed = claim(node_id, claimed_at=current)
            if claimed is None:
                continue  # 另一个拾取已领走
            try:
                outcome, reason, done = await self._apply_resume_intent(task_id, dispatcher, node_id)
            except Exception:
                # 不落 failed：消费途中异常（存储抖动/进程收尾）留给下一个拾取
                # 在 claim 过期后重试；failed 只表达确定不会复活的结局。
                logger.exception('resume intent consume failed: task={} node={}', task_id, node_id)
                settled.append(node_id)
                continue
            if not done:
                # 没有 dispatcher 等非常规形态：保留 pending，让下一次拾取再来。
                logger.info(
                    'resume intent deferred at pickup: task={} node={} outcome={} reason={}',
                    task_id,
                    node_id,
                    outcome,
                    reason,
                )
                settled.append(node_id)
                continue
            finish(
                node_id=node_id,
                command_id=str(getattr(claimed, 'command_id', '') or ''),
                state='applied',
                outcome=outcome,
                reason=reason,
                finished_at=now_iso(),
            )
            try:
                logger.info(
                    'resume intent consumed: task={} node={} outcome={} reason={}',
                    task_id,
                    node_id,
                    outcome,
                    reason,
                )
            except Exception:
                pass
            settled.append(node_id)
        return settled

    async def _apply_resume_intent(
        self,
        task_id: str,
        dispatcher: 'TaskNodeDispatcher',
        node_id: str,
    ) -> tuple[str, str, bool]:
        """执行一条已领取的 intent，返回 `(outcome, reason, settled)`。

        `settled=False` 表示意图必须保持 pending（dispatcher 意外缺席）。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return 'task_terminal', 'task_missing', True
        if str(getattr(task, 'status', '') or '').strip().lower() != 'in_progress':
            return 'task_terminal', str(getattr(task, 'status', '') or ''), True
        if bool(getattr(task, 'cancel_requested', False)):
            return 'cancel_requested', 'task_cancel_requested', True
        if bool(getattr(task, 'is_paused', False)) or bool(getattr(task, 'pause_requested', False)):
            # 任务暂停时恢复任何节点（含根）都不会产生执行，如实消耗成 task_paused；
            # 恢复任务走 resume_task。
            return 'task_paused', 'task_paused', True
        node = self._store.get_node(node_id)
        if node is None or str(getattr(node, 'task_id', '') or '').strip() != str(task_id or '').strip():
            return 'not_found', 'node_missing', True
        if str(getattr(node, 'status', '') or '').strip().lower() in {'success', 'failed'}:
            return 'node_terminal', 'node_terminal', True
        try:
            settled_reason = str(self._node_runner.spawn_entry_settlement_reason(node_id) or '').strip()
        except Exception:
            settled_reason = ''
        if settled_reason:
            # 父节点已把这一轮读成失败：复活不会被采纳，下一轮清扫还会连验收一起取代。
            return 'entry_settled', settled_reason, True
        # 点名 resume 的第一效果是清位；设计内停靠（等验收 / 停靠相位）也照清，
        # 只是不起新回合——否则意图结算成 deferred 却把暂停位留在节点上。
        try:
            self._log_service.set_node_pause_state(
                task_id,
                node_id,
                pause_requested=False,
                is_paused=False,
                pause_reason='',
                remark='',
            )
        except Exception:
            logger.exception('resume intent pause clear failed: task={} node={}', task_id, node_id)
        handshake = normalize_acceptance_handshake(
            (getattr(node, 'metadata', None) or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
        )
        if str(handshake.get('state') or '').strip() == ACCEPTANCE_STATE_WAITING_ACCEPTANCE:
            return 'deferred', 'waiting_acceptance', True
        phase = self._frame_phase(task_id, node_id)
        if str(phase or '').strip() in PARKED_PHASES:
            return 'deferred', f'parked_phase:{phase}', True
        if dispatcher.node_is_being_driven(node_id) is True:
            return 'resumed', 'already_driven', True
        entry_outcome = await self.resume_node_entry(task_id, node_id)
        outcome, reason = self._resume_outcome_from_entry(entry_outcome)
        if outcome == 'queued':
            return outcome, reason, False
        return outcome, reason, True

    @staticmethod
    def _resume_outcome_from_entry(entry_outcome: str) -> tuple[str, str]:
        normalized = str(entry_outcome or '').strip()
        if normalized == 'resumed':
            return 'resumed', ''
        if normalized == 'deferred':
            return 'deferred', ''
        if normalized == 'no_dispatcher':
            return 'queued', 'no_dispatcher'
        if normalized == 'skipped:node_missing':
            return 'not_found', 'node_missing'
        if normalized == 'skipped:node_terminal':
            return 'node_terminal', 'node_terminal'
        if normalized == 'skipped:operator_paused':
            return 'deferred', 'operator_paused'
        if normalized:
            return 'deferred', normalized
        return 'queued', 'unknown_entry_outcome'

    def _resume_intent_blocks_orphan_reap(self, node_id: str) -> bool:
        """持有未落定 resume 意图的节点不是孤儿；读失败按"没有意图"处理（I4）。"""
        getter = getattr(self._store, 'get_task_node_resume_intent', None)
        if not callable(getter):
            return False
        try:
            intent = getter(node_id)
        except Exception:
            return False
        if intent is None:
            return False
        return str(getattr(intent, 'state', '') or '').strip() in {'pending', 'claimed'}

    async def _reconcile_orphan_in_progress_nodes(self, task_id: str, dispatcher: 'TaskNodeDispatcher') -> None:
        """C：孤儿收尸/重派发（每次 run_task 拾取时执行，幂等）。

        不变式：DB 里的 in_progress 执行节点必须对应"在跑/即将被派发"、"可由根重放
        恢复"，或"已可见地停等、等人裁定"，否则就是幽灵态——本道把它停成人能看见的
        形状，绝不把一次读不出来宣成节点失败（2026-09-15 孤儿子节点事故 L3 的原始
        诉求就是消灭幽灵态，消灭它靠让它可见，不靠替它签终态）。

        范围：只决断派生树内的 execution 节点（metadata 带 spawn_owner_kind='child'
        且 spawn_owner_round_id 非空）；acceptance 节点的生命周期由验收握手与
        `_resume_pending_notice_nodes`/最终验收机制管理，不在此收尸。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return
        if bool(getattr(task, 'is_paused', False)) or bool(getattr(task, 'pause_requested', False)):
            # 任务暂停期不判孤儿：暂停终止在飞协程后，节点行会短暂处于"非终态 +
            # 没有执行器"，那正是暂停造成的形态，不是孤儿。恢复后再判。
            return
        root_node_id = str(getattr(task, 'root_node_id', '') or '').strip()
        try:
            records = list(self._store.list_node_reconcile_projections(task_id) or [])
        except Exception:
            return
        for record in records:
            node_id = str(record.get('node_id') or '').strip()
            if not node_id or node_id == root_node_id:
                continue
            if str(record.get('node_kind') or '').strip().lower() != 'execution':
                continue
            if str(record.get('status') or '').strip().lower() in {'success', 'failed'}:
                continue
            if str(record.get('spawn_owner_kind') or '').strip().lower() != 'child':
                continue
            if not str(record.get('spawn_owner_round_id') or '').strip():
                # 未挂派生轮的节点（非常规形态）不武断收尸，交由父管线/失速监控。
                continue
            if bool(record.get('pause_requested')) or bool(record.get('is_paused')):
                continue
            if self._resume_intent_blocks_orphan_reap(node_id):
                # 点名 resume 已清位、consumer 还没跑或正在跑：这不是孤儿，
                # 是"下一次拾取必须先消费的复活请求"。
                continue
            # 活下来的候选才回表取整行：后面的重放链与 park 都要完整节点行。
            node = self._store.get_node(node_id)
            if node is None:
                continue
            # 非阻塞派生下，"in_progress 且没有执行器"有四种正常形态，收尸器不能
            # 把其中任何一种读成幽灵：
            #   * 停靠中（waiting_explicit / waiting_acceptance）——等消息，唤醒源到达即继续；
            #   * 信箱有未读——复活/派发由可派发扫描负责；
            #   * 还没有运行帧——刚创建、尚未起跑；
            #   * 正在被本进程驱动。
            # 只有"有帧、不在停靠态、没有未读、也没有执行器"才是真正说不清去向的形态。
            phase = self._frame_phase(task_id, node_id)
            if phase in {'waiting_explicit', 'waiting_acceptance'}:
                continue
            if self._node_has_unread(task_id, node_id):
                continue
            try:
                frame_exists = self._log_service.read_runtime_frame(task_id, node_id) is not None
            except Exception:
                frame_exists = True  # 读不到就按"有帧"处理，宁可上报也不忽略
            if not frame_exists:
                continue
            if dispatcher.node_is_being_driven(node_id) is True:
                continue  # 已有活执行器（问持有者，不问投影）
            if self._orphan_recovery_chain_reachable(
                task_id=task_id,
                node=node,
                root_node_id=root_node_id,
                dispatcher=dispatcher,
            ):
                try:
                    logger.warning(
                        'orphan node re-dispatched at task pickup (recoverable via parent replay): '
                        'task={} node={}',
                        task_id,
                        node_id,
                    )
                except Exception:
                    pass
                await self.resume_node_entry(task_id, node_id)
                continue
            self._report_orphan_candidate(
                task_id=task_id,
                node=node,
                node_id=node_id,
            )

    def _report_orphan_candidate(self, *, task_id: str, node, node_id: str) -> None:
        """没人驱动、又没有重放路径 ⇒ 可见地暂停并请人裁定，**不**由收尸器签发终态。

        三载体合取里任何一环都可能只是"读不到"：父节点正常 success 之后它的帧本就是被
        `_mark_finished` 删掉的（那是设计态），而父行读到 None 也不等于父已经结束。用一条
        读不出来的合取去 `fail_paused_node` 是不可逆的——2026-10-15 就是这条把 6 个仍在跑的
        节点判死了，其中四个属于唯一还没交付分片的那一支。

        暂停是可逆的：`resume_node` 能救回来，看完现场的会话 agent／操作者也能用它本来就
        有的出口（`manage_task_nodes` 的 fail 要求节点先处于暂停态）把这一批落成 `canceled`。
        暂停与父节点升级都由 `_mark_node_paused` 的统一异常暂停道完成：非根节点向父节点
        信箱发 `child_abnormal_pause`（high 优先级、必唤醒），根节点才由 `task_node_error`
        心跳报会话。收尸器不自行发第二套通知。
        """
        reason = (
            'spawn_orphan_candidate: in_progress without executor or replay path — '
            '本进程没有它的执行体，父侧也找不到重放路径；这不是"节点失败了"，'
            '需要核对它到底在别处跑着还是已经停了，再决定 resume 还是落 canceled。'
        )
        try:
            logger.warning('orphan node parked as candidate: task={} node={}', task_id, node_id)
        except Exception:
            pass
        try:
            self._log_service.append_task_error_log(
                task_id=task_id,
                node_id=node_id,
                node_title=str(getattr(node, 'title', '') or getattr(node, 'goal', '') or ''),
                error_text=reason,
            )
        except Exception:
            logger.exception('orphan candidate error log failed: task={} node={}', task_id, node_id)
            return
        try:
            self._node_runner._mark_node_paused(task_id, node_id, reason='error', remark=reason)
        except Exception:
            logger.exception('orphan candidate park failed: task={} node={}', task_id, node_id)

    def _orphan_recovery_chain_reachable(
        self,
        *,
        task_id: str,
        node,
        root_node_id: str,
        dispatcher: 'TaskNodeDispatcher',
    ) -> bool:
        """孤儿可恢复 ⟺ 向上逐跳：父非终态、父的最新未完成 spawn 轮仍绑定该节点、
        且父帧保留该轮重放意图（waiting_children / pending_tool_calls 含轮 id），
        一路抵达根（run_task 即将派发）或某个活 entry。"""
        current = node
        seen: set[str] = set()
        while True:
            node_id = str(getattr(current, 'node_id', '') or '').strip()
            if not node_id or node_id in seen:
                return False
            seen.add(node_id)
            parent_id = str(getattr(current, 'parent_node_id', '') or '').strip()
            if not parent_id:
                return False
            parent = self._store.get_node(parent_id)
            if parent is None:
                return False
            if str(getattr(parent, 'status', '') or '').strip().lower() in {'success', 'failed'}:
                return False  # 父已终态，不会再重放
            round_id = self._parent_round_binding_node(parent=parent, node_id=node_id)
            if not round_id:
                return False  # 父的最新未完成轮已不绑定该节点
            parent_entry = dispatcher._entries.get(parent_id)
            if parent_entry is not None and parent_entry.task is not None and not parent_entry.task.done():
                return True  # 父有活执行器，重放进行中
            if not self._parent_frame_intends_round_replay(task_id=task_id, parent=parent, round_id=round_id):
                return False
            if parent_id == root_node_id:
                return True  # 根即将被 run_task 派发且保留重放意图
            current = parent

    def _parent_round_binding_node(self, *, parent, node_id: str) -> str:
        """父节点最新未完成 spawn 轮若经 child/acceptance 绑定该节点，返回轮 id。"""
        try:
            latest = self._node_runner._latest_incomplete_spawn_round(parent=parent)
        except Exception:
            return ''
        if not latest:
            return ''
        round_id, payload = latest
        for item in list((payload or {}).get('entries') or []):
            if not isinstance(item, dict):
                continue
            for field in ('child_node_id', 'acceptance_node_id'):
                if str(item.get(field) or '').strip() == str(node_id or '').strip():
                    return str(round_id or '').strip()
        return ''

    def _parent_frame_intends_round_replay(self, *, task_id: str, parent, round_id: str) -> bool:
        """父帧是否保留对指定 spawn 轮的重放意图（释放/恢复后会同 id 重放）。"""
        normalized_round_id = str(round_id or '').strip()
        if not normalized_round_id:
            return False
        frame: dict[str, Any] = {}
        getter = getattr(self._log_service, 'read_runtime_frame', None)
        if callable(getter):
            try:
                frame = dict(getter(task_id, str(getattr(parent, 'node_id', '') or '').strip()) or {})
            except Exception:
                frame = {}
        if str(frame.get('phase') or '').strip() == 'waiting_children':
            return True
        for item in list(frame.get('pending_tool_calls') or []):
            if not isinstance(item, dict):
                continue
            candidate = str(item.get('id') or item.get('tool_call_id') or '').strip()
            if candidate and candidate == normalized_round_id:
                return True
        for item in list(frame.get('active_round_tool_call_ids') or []):
            if str(item or '').strip() == normalized_round_id:
                return True
        return False

    def request_cancel(self, task_id: str) -> None:
        self._log_service.request_cancel(task_id)
        if self._stall_notifier is not None and hasattr(self._stall_notifier, 'cancel_requested'):
            self._stall_notifier.cancel_requested(task_id)

    def request_pause(self, task_id: str) -> None:
        self._log_service.set_pause_state(task_id, pause_requested=True, is_paused=True)
        if self._stall_notifier is not None and hasattr(self._stall_notifier, 'pause_task'):
            self._stall_notifier.pause_task(task_id)

    def clear_pause(self, task_id: str) -> None:
        self._log_service.set_pause_state(task_id, pause_requested=False, is_paused=False)
        if self._stall_notifier is not None and hasattr(self._stall_notifier, 'reset_visible_output'):
            self._stall_notifier.reset_visible_output(task_id)

    def _requeue_interrupted_task_best_effort(self, task_id: str) -> None:
        """引擎级中断后的尽力即时重排（进程仍活着时避免任务悬空）。

        钩子由 MainRuntimeService 注入；进程退出收尾中调度器即将关闭，
        重排自然无效并由下一个 worker 的启动恢复兜底，因此这里绝不抛错。
        """
        callback = self.interrupted_task_requeue_callback
        if not callable(callback):
            return
        try:
            callback(task_id)
        except Exception:
            try:
                logger.debug('interrupted task requeue skipped: task={}', task_id)
            except Exception:
                pass

    async def _execute_nested_node(self, task_id: str, node_id: str) -> NodeFinalResult:
        dispatcher = self._dispatchers.get(str(task_id or '').strip())
        if dispatcher is not None:
            return await dispatcher.execute_node(task_id, node_id)
        return await self._node_runner.run_node(task_id, node_id)

    def _node_is_being_driven(self, task_id: str, node_id: str) -> bool | None:
        """注入给 NodeRunner 的活性探针；没有 dispatcher 就说不出结论（返回 None）。"""
        dispatcher = self._dispatchers.get(str(task_id or '').strip())
        if dispatcher is None:
            return None
        return dispatcher.node_is_being_driven(node_id)

    async def _cancel_node_subtree(self, task_id: str, node_ids: list[str], reason: str = '') -> set[str]:
        """注入给 NodeRunner 的取消执行体；返回本进程实际持有的节点 id。

        没有 dispatcher（任务不在本进程跑）时返回空集——那是「不知道有没有人在驱动」，
        调用方必须按未持有处理：标记上报，绝不就地落终态。
        """
        dispatcher = self._dispatchers.get(str(task_id or '').strip())
        if dispatcher is None:
            return set()
        return await dispatcher.cancel_nodes(node_ids, reason)

    async def _execute_node(self, task_id: str, node_id: str) -> NodeFinalResult:
        return await self._execute_nested_node(task_id, node_id)

    def _create_dispatcher(self, task_id: str) -> TaskNodeDispatcher:
        return TaskNodeDispatcher(
            task_id=task_id,
            store=self._store,
            log_service=self._log_service,
            node_runner=self._node_runner,
            execution_limit=self._node_dispatch_limits['execution'],
            inspection_limit=self._node_dispatch_limits['inspection'],
            entry_budget=self._node_dispatch_entry_budget,
        )

    @staticmethod
    def _node_operator_paused(node) -> bool:
        return bool(getattr(node, 'pause_requested', False)) or bool(getattr(node, 'is_paused', False))

    def _reset_stall_clock(self, task_id: str) -> None:
        notifier = self._stall_notifier
        if notifier is not None and hasattr(notifier, 'reset_visible_output'):
            try:
                notifier.reset_visible_output(task_id)
            except Exception:
                pass

    async def _revive_dispatch_entry_for_resume(
        self,
        task_id: str,
        dispatcher: 'TaskNodeDispatcher',
        node_id: str,
    ) -> str:
        """把单个已登记 entry 恢复到"有活执行器"，并回报现场判读。

        返回 `resumed` / `deferred` / `missing` / `skipped:<reason>`。分发释放与
        resume 命令两条道共用这一份判读，避免命令道把"什么都没重启"报成成功
        （2026-09-22 node:abaf5c7d6e11：暂停标志被清、执行器从未复活，幽灵态悬空
        82 分钟后才被孤儿收尸）。`missing` 只回报不重建，由调用方决定要不要建
        新 entry——释放道对无 entry 的节点保持不介入。
        """
        entry = dispatcher._entries.get(node_id)
        if entry is None:
            return 'missing'
        node = self._store.get_node(node_id)
        if node is None:
            return 'skipped:node_missing'
        if str(getattr(node, 'status', '') or '').strip().lower() in {'success', 'failed'}:
            return 'skipped:node_terminal'
        if self._node_operator_paused(node):
            # 人工暂停的节点保持暂停，不因分发释放被唤醒。
            try:
                logger.info('release skip (operator paused): task={} node={}', task_id, node_id)
            except Exception:
                pass
            return 'skipped:operator_paused'
        if entry.future.done():
            self._log_stranded_entry_future(task_id, node_id, entry)
            if entry.task is not None and not entry.task.done():
                # future 已解析但协程还在跑：不重建（防双跑），执行器仍然活着。
                try:
                    logger.warning(
                        'node resume triage deferred (future resolved while coroutine still runs): '
                        'task={} node={}',
                        task_id,
                        node_id,
                    )
                except Exception:
                    pass
                return 'deferred'
            # B5 兜底：future 被取消/异常搁浅而节点非终态——弹出残骸重建
            # entry 复活（resume_node 对已弹出节点走 _get_or_create_entry）。
            dispatcher._entries.pop(node_id, None)
            await dispatcher.resume_node(node_id)
            return 'resumed'
        await dispatcher.resume_node(node_id)
        return 'resumed'

    async def resume_node_entry(self, task_id: str, node_id: str, *, arm_verification: bool = True) -> str:
        """复活一个非终态节点的执行器入口：保证留下活执行器，并回报现场判读。

        `arm_verification=False` 供延迟校验清扫自身调用——它已在 sweep 协程里，
        再装填会把正在跑的清扫 cancel 掉。
        """
        normalized_task_id = str(task_id or '').strip()
        normalized_node_id = str(node_id or '').strip()
        dispatcher = self._dispatchers.get(normalized_task_id)
        if dispatcher is None:
            return 'no_dispatcher'
        outcome = await self._revive_dispatch_entry_for_resume(normalized_task_id, dispatcher, normalized_node_id)
        if outcome == 'missing':
            await dispatcher.resume_node(normalized_node_id)
            outcome = 'resumed'
        if arm_verification and outcome in {'resumed', 'deferred'}:
            self._schedule_release_verification(normalized_task_id, [normalized_node_id])
        try:
            logger.info(
                'node resume triage: task={} node={} outcome={}',
                normalized_task_id,
                normalized_node_id,
                outcome,
            )
        except Exception:
            pass
        return outcome

    def _log_stranded_entry_future(self, task_id: str, node_id: str, entry: _DispatchEntry) -> None:
        """A2：done future 若被取消或携带无人消费的异常，落日志（否则永久静默）。"""
        try:
            future = entry.future
            if future.cancelled():
                logger.warning(
                    'release: dispatch future was cancelled while node non-terminal (rebuilding entry): '
                    'task={} node={}',
                    task_id,
                    node_id,
                )
                return
            exc = future.exception()
            if exc is not None:
                logger.error(
                    'release: dispatch future already failed with stranded exception (rebuilding entry): '
                    'task={} node={} error={!r}',
                    task_id,
                    node_id,
                    exc,
                )
        except Exception:
            pass

    def _schedule_release_verification(self, task_id: str, node_ids: list[str]) -> None:
        """A3：释放后延迟校验（每任务替换式单飞；run_task finally 取消）。"""
        normalized = [str(item or '').strip() for item in list(node_ids or []) if str(item or '').strip()]
        if not normalized:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        previous = self._release_sweeps.pop(task_id, None)
        if previous is not None and not previous.done():
            previous.cancel()
        sweep = loop.create_task(
            self._verify_release_revival(task_id, normalized),
            name=f'task-release-verification:{task_id}',
        )
        self._release_sweeps[task_id] = sweep

        def _cleanup(completed_task: 'asyncio.Task[None]', *, tid: str = task_id) -> None:
            if self._release_sweeps.get(tid) is completed_task:
                self._release_sweeps.pop(tid, None)

        sweep.add_done_callback(_cleanup)

    async def _verify_release_revival(self, task_id: str, node_ids: list[str]) -> None:
        await asyncio.sleep(_RELEASE_VERIFICATION_DELAY_SECONDS)
        wedged = self._collect_wedged_release_nodes(task_id, node_ids)
        if not wedged:
            return
        dispatcher = self._dispatchers.get(task_id)
        if dispatcher is None:
            return
        for node_id in wedged:
            try:
                logger.warning(
                    'release verification: node still frozen after release, re-resuming once: '
                    'task={} node={}',
                    task_id,
                    node_id,
                )
            except Exception:
                pass
            await self.resume_node_entry(task_id, node_id, arm_verification=False)
        await asyncio.sleep(_RELEASE_VERIFICATION_DELAY_SECONDS)
        for node_id in self._collect_wedged_release_nodes(task_id, wedged):
            try:
                logger.error(
                    'release verification failed: node wedged after re-resume (needs attention): '
                    'task={} node={}',
                    task_id,
                    node_id,
                )
            except Exception:
                pass

    def _collect_wedged_release_nodes(self, task_id: str, node_ids: list[str]) -> list[str]:
        """卡死形态：future pending + entry task done + 非终态 + 非人工暂停。"""
        dispatcher = self._dispatchers.get(task_id)
        if dispatcher is None:
            return []
        wedged: list[str] = []
        for raw_node_id in list(node_ids or []):
            node_id = str(raw_node_id or '').strip()
            if not node_id:
                continue
            entry = dispatcher._entries.get(node_id)
            if entry is None or entry.future.done():
                continue
            if entry.task is not None and not entry.task.done():
                continue
            node = self._store.get_node(node_id)
            if node is None:
                continue
            if str(getattr(node, 'status', '') or '').strip().lower() in {'success', 'failed'}:
                continue
            if self._node_operator_paused(node):
                continue
            wedged.append(node_id)
        return wedged

    async def _run_final_acceptance_if_needed(self, task_id: str) -> NodeFinalResult:
        task = self._store.get_task(task_id)
        if task is None:
            return NodeFinalResult(
                status='failed',
                delivery_status='blocked',
                summary='missing task',
                answer='',
                evidence=[],
                remaining_work=[],
                blocking_reason='missing task',
            )
        final_acceptance = normalize_final_acceptance_metadata((task.metadata or {}).get('final_acceptance'))
        if not final_acceptance.required:
            root = self._store.get_node(task.root_node_id)
            if root is None:
                return NodeFinalResult(
                    status='failed',
                    delivery_status='blocked',
                    summary='missing root node',
                    answer='',
                    evidence=[],
                    remaining_work=[],
                    blocking_reason='missing root node',
                )
            return self._result_from_node(root)

        root = self._store.get_node(task.root_node_id)
        if root is None:
            return NodeFinalResult(
                status='failed',
                delivery_status='blocked',
                summary='missing root node',
                answer='',
                evidence=[],
                remaining_work=[],
                blocking_reason='missing root node',
            )
        if str(final_acceptance.status or '').strip().lower() in {'waiting_acceptance', 'waiting_execution_retry'}:
            return self._result_from_node(root)

        # 最终验收只对真实提交开放：根仍是 in_progress（例如刚执行完 enter_wait
        # 控制回合，或恢复后尚未重新提交）时，创建/执行验收节点只会对不存在的
        # 交付下判词。真实提交落成后根状态为 success；握手 waiting_acceptance
        # 覆盖"提交已排队、节点行尚未刷新"的窗口。
        handshake = normalize_acceptance_handshake(
            (getattr(root, 'metadata', None) or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
        )
        if str(handshake.get('state') or '').strip() == ACCEPTANCE_STATE_ACCEPTED:
            # 裁决已记账：重放终态根得到的 success+final 不是新提交，不得再开一轮。
            return self._result_from_node(root)
        root_status = str(getattr(root, 'status', '') or '').strip().lower()
        if root_status != 'success' and str(handshake.get('state') or '').strip() != ACCEPTANCE_STATE_WAITING_ACCEPTANCE:
            logger.info(
                'final acceptance deferred: execution node has not submitted: task={} root={} status={} handshake={}',
                task_id,
                root.node_id,
                root_status or '(empty)',
                str(handshake.get('state') or '(empty)'),
            )
            return NodeFinalResult(
                status='success',
                delivery_status='partial',
                summary='final acceptance deferred: execution node has not submitted',
                answer='',
                evidence=[],
                remaining_work=[],
                blocking_reason='',
            )

        existing_acceptance_node_id = str(final_acceptance.node_id or '').strip()
        existing_acceptance = self._store.get_node(existing_acceptance_node_id) if existing_acceptance_node_id else None
        if existing_acceptance is not None:
            freeze_reason = self._node_runner._final_acceptance_freeze_reason(task=task, node=existing_acceptance)
            if freeze_reason:
                return NodeFinalResult(
                    status='success',
                    delivery_status='partial',
                    summary=freeze_reason,
                    answer='',
                    evidence=[],
                    remaining_work=[],
                    blocking_reason='',
                )

        acceptance = await self._get_or_create_final_acceptance_node(
            task_id=task_id,
            task=task,
            root=root,
            final_acceptance=final_acceptance,
        )
        while True:
            acceptance_result = await self._execute_node(task_id, acceptance.node_id)
            acceptance = self._store.get_node(acceptance.node_id) or acceptance
            acceptance_result = await self._node_runner._handle_acceptance_node_result(
                task=task,
                acceptance=acceptance,
                result=acceptance_result,
            )
            if not is_acceptance_pass_hold_result(acceptance_result):
                break
            # 这条车道里根已是 success，外层静止判定会把验收按 T15 收掉；
            # 所以"再核验一轮"必须在本函数内跑完，不能退回派发循环。
            acceptance = self._store.get_node(acceptance.node_id) or acceptance
            if self._node_operator_paused(acceptance):
                break
        if str(acceptance_result.delivery_status or '').strip() == 'partial':
            return acceptance_result
        acceptance = self._store.get_node(acceptance.node_id) or acceptance
        root = self._store.get_node(root.node_id) or root
        execution_output = str(root.final_output or '').strip()
        check_result = str(acceptance_result.summary or acceptance_result.output or acceptance.failure_reason or '').strip() or SKIPPED_CHECK_RESULT
        self._log_service.update_node_check_result(task_id, root.node_id, check_result)
        if acceptance_result.status == 'success':
            return NodeFinalResult(
                status='success',
                delivery_status='final',
                summary=check_result or execution_output or 'final acceptance passed',
                answer=execution_output,
                evidence=[],
                remaining_work=[],
                blocking_reason='',
            )

        failure_reason = acceptance_result.failure_text or check_result
        self._log_service.refresh_task_view(task_id, mark_unread=True)
        return NodeFinalResult(
            status='failed',
            delivery_status=(
                'blocked'
                if str(acceptance_result.delivery_status or '').strip().lower() == 'blocked'
                else 'final'
            ),
            summary=check_result,
            answer=execution_output,
            evidence=list(acceptance_result.evidence or []),
            remaining_work=[],
            blocking_reason=failure_reason,
        )

    async def _get_or_create_final_acceptance_node(self, *, task_id: str, task, root, final_acceptance) -> object:
        node_id = str(final_acceptance.node_id or '').strip()
        acceptance = self._store.get_node(node_id) if node_id else None
        if acceptance is None:
            # 指针丢失（恢复清洗/旧数据）时先收养现有根最终验收节点，不能直接
            # 新建第二颗；子节点验收的 `_ensure_spawn_acceptance_node` 同款顺序。
            acceptance = self._find_existing_root_final_acceptance_node(task_id=task_id, root=root)
            if acceptance is not None:
                logger.info(
                    'adopted existing root final acceptance node: task={} node={}',
                    task_id,
                    acceptance.node_id,
                )
        if acceptance is None:
            acceptance = self._node_runner.create_acceptance_node(
                task=task,
                accepted_node=root,
                goal=f'最终验收:{root.goal}',
                acceptance_prompt=final_acceptance.prompt,
                parent_node_id=root.node_id,
                metadata={'final_acceptance': True},
            )
        elif str(getattr(acceptance, 'status', '') or '').strip().lower() in {'success', 'failed'}:
            # 旧裁决可能是在本轮交付之前下的；新提交到达时作废重验。
            acceptance = self._node_runner._reset_terminal_acceptance_for_reverify(
                task=task,
                acceptance=acceptance,
            )
        self._update_final_acceptance_state(task_id, node_id=acceptance.node_id)
        return acceptance

    def _find_existing_root_final_acceptance_node(self, *, task_id: str, root) -> object | None:
        """按 `accepted_node_id=root` + `final_acceptance=true` 收养，不依赖指针。"""
        root_node_id = str(getattr(root, 'node_id', '') or '').strip()
        if not root_node_id:
            return None
        candidates = []
        for node in self._store.list_nodes(task_id) or []:
            if str(getattr(node, 'node_kind', '') or '').strip().lower() != KIND_ACCEPTANCE:
                continue
            if str(getattr(node, 'parent_node_id', '') or '').strip() != root_node_id:
                continue
            metadata = getattr(node, 'metadata', None) if isinstance(getattr(node, 'metadata', None), dict) else {}
            if str(metadata.get('accepted_node_id') or '').strip() != root_node_id:
                continue
            if not bool(metadata.get('final_acceptance')):
                continue
            candidates.append(node)
        if not candidates:
            return None

        def _sort_key(node) -> tuple[int, str, str]:
            status = str(getattr(node, 'status', '') or '').strip().lower()
            return (
                1 if status in {'success', 'failed'} else 0,
                str(getattr(node, 'created_at', '') or ''),
                str(getattr(node, 'node_id', '') or ''),
            )

        chosen = sorted(candidates, key=_sort_key)[0]
        if len(candidates) > 1:
            logger.warning(
                'multiple root final acceptance nodes; adopting one: task={} chosen={} count={}',
                task_id,
                getattr(chosen, 'node_id', ''),
                len(candidates),
            )
        return chosen

    def _update_final_acceptance_state(self, task_id: str, *, node_id: str | None = None) -> None:
        def _mutate(metadata):
            final_acceptance = normalize_final_acceptance_metadata(metadata.get('final_acceptance')).model_dump(mode='json')
            if node_id is not None:
                final_acceptance['node_id'] = str(node_id or '').strip()
            metadata['final_acceptance'] = final_acceptance
            return metadata

        self._log_service.update_task_metadata(task_id, _mutate, mark_unread=True)

    def _record_final_execution_output(self, task_id: str, value: str) -> None:
        execution_output = str(value or '').strip()

        def _mutate(metadata):
            if execution_output:
                metadata['final_execution_output'] = execution_output
            else:
                metadata.pop('final_execution_output', None)
            return metadata

        self._log_service.update_task_metadata(task_id, _mutate, mark_unread=False)

    @staticmethod
    def _result_from_node(node) -> NodeFinalResult:
        payload = normalize_result_payload((getattr(node, 'metadata', None) or {}).get('result_payload'))
        if payload is not None:
            return payload
        final_output = str(node.final_output or '').strip()
        failure_reason = str(node.failure_reason or '').strip()
        return NodeFinalResult(
            status='success' if str(node.status or '') == 'success' else 'failed',
            delivery_status='final' if str(node.status or '') == 'success' else 'blocked',
            summary=failure_reason or final_output or 'node finished',
            answer=final_output,
            evidence=[],
            remaining_work=[],
            blocking_reason=failure_reason if str(node.status or '') == 'failed' else '',
        )

    def _terminal_result_after_notice_resume(self, task_id: str) -> NodeFinalResult | None:
        task = self._store.get_task(task_id)
        if task is None:
            return None
        root = self._store.get_node(task.root_node_id)
        if root is None:
            return NodeFinalResult(
                status='failed',
                delivery_status='blocked',
                summary='missing root node',
                answer='',
                evidence=[],
                remaining_work=[],
                blocking_reason='missing root node',
            )
        root_result = self._result_from_node(root)
        root_status = str(getattr(root, 'status', '') or '').strip().lower()
        if root_status in {'success', 'failed'}:
            return root_result
        final_acceptance = normalize_final_acceptance_metadata((task.metadata or {}).get('final_acceptance'))
        if not bool(final_acceptance.required):
            return None
        acceptance_node_id = str(final_acceptance.node_id or '').strip()
        acceptance_status = str(final_acceptance.status or '').strip().lower()
        execution_output = str(root_result.answer or root_result.summary or '').strip()
        check_result = str(getattr(root, 'check_result', '') or '').strip()

        if acceptance_status == 'passed':
            self._reconcile_root_acceptance_handshake_after_notice_resume(
                root=root,
                acceptance_node_id=acceptance_node_id,
                state=ACCEPTANCE_STATE_ACCEPTED,
                rejection_feedback='',
                root_result=root_result,
            )
            summary = check_result or execution_output or 'final acceptance passed'
            return NodeFinalResult(
                status='success',
                delivery_status='final',
                summary=summary,
                answer=execution_output,
                evidence=list(root_result.evidence or []),
                remaining_work=[],
                blocking_reason='',
            )
        if acceptance_status == 'failed':
            handshake = normalize_acceptance_handshake((root.metadata or {}).get(ACCEPTANCE_HANDSHAKE_KEY))
            if str(handshake.get('state') or '').strip() == ACCEPTANCE_STATE_REJECTED_TERMINAL:
                failure_text = (
                    str(getattr(root, 'failure_reason', '') or '').strip()
                    or str(task.failure_reason or '').strip()
                    or str(final_acceptance.prompt or '').strip()
                    or 'final acceptance rejected without retry'
                )
                return NodeFinalResult(
                    status='failed',
                    delivery_status='blocked',
                    summary=failure_text,
                    answer=execution_output,
                    evidence=[],
                    remaining_work=[],
                    blocking_reason=failure_text,
                )
            # 普通 failed+final 拒收没有次数上限：它只是打回的中转态，
            # 交还控制权让驱动层复活执行节点重跑。
            return None

        if acceptance_status == ACCEPTANCE_STATE_CANCELED_BY_EXECUTION_FAILURE:
            failure_text = (
                str(getattr(root, 'failure_reason', '') or '').strip()
                or str(task.failure_reason or '').strip()
                or str(root_result.failure_text or '').strip()
                or 'execution retry failed'
            )
            self._reconcile_root_acceptance_handshake_after_notice_resume(
                root=root,
                acceptance_node_id=acceptance_node_id,
                state=ACCEPTANCE_STATE_CANCELED_BY_EXECUTION_FAILURE,
                rejection_feedback=failure_text,
                root_result=root_result,
            )
            return NodeFinalResult(
                status='failed',
                delivery_status='blocked',
                summary=failure_text,
                answer=str(getattr(root, 'final_output', '') or execution_output).strip(),
                evidence=[],
                remaining_work=[],
                blocking_reason=failure_text,
            )

        return None

    def _reconcile_root_acceptance_handshake_after_notice_resume(
        self,
        *,
        root,
        acceptance_node_id: str,
        state: str,
        rejection_feedback: str,
        root_result: NodeFinalResult,
    ) -> None:
        updater = getattr(self._node_runner, '_update_execution_acceptance_handshake', None)
        if not callable(updater):
            return
        metadata = dict(getattr(root, 'metadata', {}) or {})
        handshake = dict(metadata.get('acceptance_handshake') or {})
        result_ref = (
            str(handshake.get('latest_execution_result_ref') or '').strip()
            or str(metadata.get('result_payload_ref') or '').strip()
        )
        result_summary = (
            str(handshake.get('latest_execution_result_summary') or '').strip()
            or str(root_result.summary or root_result.answer or '').strip()
        )
        updater(
            node_id=str(getattr(root, 'node_id', '') or '').strip(),
            state=str(state or '').strip(),
            acceptance_node_id=acceptance_node_id or str(handshake.get('acceptance_node_id') or '').strip(),
            rejection_count=int(handshake.get('rejection_count') or 0),
            latest_execution_result_ref=result_ref,
            latest_execution_result_summary=result_summary,
            latest_rejection_feedback_ref='',
            latest_rejection_feedback_summary=str(rejection_feedback or '').strip(),
        )
