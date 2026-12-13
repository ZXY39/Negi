"""设计内待命：所有非终态执行节点都停在带外部唤醒源的停靠相位。

判据与等待图同源：有人声明了 `frontdoor`（`node_wait_external`）才是合法的无限
等待；只等任务内节点的停靠仍按失速处理，否则会掩盖真死锁。在臂的闹钟与已启用的
节点事件订阅同样算外部唤醒源（见 `node_ids_with_armed_wakes`）——时钟与外部事件
本就是合法唤醒源，每日档节点常态停靠 24h，不算它会每 10 分钟档误报失速。读法走
`frame_mode='stall'` 的列（`node_phases`），不搬帧正文。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from main.runtime.node_mailbox import notification_is_held
from main.runtime.wait_graph import NODE_WAIT_EXTERNAL_KEY, NODE_WAIT_TOOL_KEY

_PARKED_PHASES = frozenset({'waiting_explicit', 'waiting_children'})


def _idle_node_view(row: Any) -> Any:
    """窄读行 → 判据循环已经在用的属性形状（`metadata` 只带两个等待声明键）。"""
    if not isinstance(row, dict):
        return row
    metadata: dict[str, Any] = {}
    if row.get('wait_external'):
        metadata[NODE_WAIT_EXTERNAL_KEY] = True
    if row.get('wait_tool'):
        metadata[NODE_WAIT_TOOL_KEY] = True
    return SimpleNamespace(
        node_id=str(row.get('node_id') or '').strip(),
        node_kind=str(row.get('node_kind') or '').strip().lower(),
        status=str(row.get('status') or '').strip().lower(),
        is_paused=bool(row.get('is_paused')),
        pause_requested=bool(row.get('pause_requested')),
        metadata=metadata,
    )


def _load_idle_nodes(store: Any, task_id: str) -> list[Any]:
    """优先走窄读口；缺席或读失败（json1 不可用）时回落整行读。"""
    reader = getattr(store, 'list_node_idle_projections', None)
    if callable(reader):
        try:
            return [_idle_node_view(row) for row in list(reader(task_id) or [])]
        except Exception:
            pass
    return list(store.list_nodes(task_id) or [])


def node_ids_with_armed_wakes(store: Any, task_id: str) -> set[str]:
    """本任务里「有在臂唤醒源」的节点：自设闹钟与指向本任务节点的已启用事件订阅。

    两张表都是「行在＝唤醒在臂」：一次性闹钟投递成功即删行，周期闹钟算不出下一跳
    即删行（`MainRuntimeService.sweep_due_node_wakes`），所以不需要另设有效性判据；
    订阅由 `enabled` 把关，被摘掉的不派发。任一路读失败按「这一路没有」处理——
    读不到的不许冒充唤醒源。
    """
    normalized_task = str(task_id or '').strip()
    armed: set[str] = set()
    list_timers = getattr(store, 'list_task_node_timers', None)
    if callable(list_timers):
        try:
            for timer in list_timers(normalized_task) or []:
                node_id = str(getattr(timer, 'node_id', '') or '').strip()
                if node_id:
                    armed.add(node_id)
        except Exception:
            armed = set()
    list_subscriptions = getattr(store, 'list_event_subscriptions', None)
    if callable(list_subscriptions):
        try:
            subscriptions = list(list_subscriptions() or [])
        except Exception:
            subscriptions = []
        for item in subscriptions:
            if not bool(item.get('enabled')):
                continue
            if str(item.get('target_kind') or '').strip().lower() != 'node':
                continue
            if str(item.get('task_id') or '').strip() != normalized_task:
                continue
            node_id = str(item.get('node_id') or '').strip()
            if node_id:
                armed.add(node_id)
    return armed


def task_is_designed_idle(
    *,
    store: Any,
    log_service: Any,
    task_id: str,
    runtime_state: dict[str, Any] | None = None,
    check_unread: bool = True,
) -> bool:
    state = runtime_state if isinstance(runtime_state, dict) else (
        log_service.read_runtime_state(task_id, frame_mode='stall') or {}
    )
    phases = {
        str(key or '').strip(): str(value or '').strip()
        for key, value in dict(state.get('node_phases') or {}).items()
    }
    try:
        records = _load_idle_nodes(store, task_id)
    except Exception:
        return False
    armed_wake_node_ids = node_ids_with_armed_wakes(store, task_id)
    execution_count = 0
    external = False
    for node in records:
        node_id = str(getattr(node, 'node_id', '') or '').strip()
        kind = str(getattr(node, 'node_kind', '') or '').strip().lower()
        status = str(getattr(node, 'status', '') or '').strip().lower()
        if not node_id or status in {'success', 'failed'}:
            continue
        phase = str(phases.get(node_id) or '').strip()
        if kind == 'acceptance':
            # 未派发的验收节点没有帧；在飞或卡住的验收相位不豁免。
            if phase and phase not in _PARKED_PHASES and phase != 'waiting_acceptance':
                return False
            continue
        if kind != 'execution':
            continue
        execution_count += 1
        if bool(getattr(node, 'is_paused', False)) or bool(getattr(node, 'pause_requested', False)):
            return False
        if phase not in _PARKED_PHASES:
            return False
        metadata = dict(getattr(node, 'metadata', None) or {})
        if bool(metadata.get(NODE_WAIT_EXTERNAL_KEY)) or node_id in armed_wake_node_ids:
            external = True
        elif bool(metadata.get(NODE_WAIT_TOOL_KEY)) and node_has_live_background_work(
            store=store, task_id=task_id, node_id=node_id
        ):
            # 等自己的后台工作也是一条真唤醒源（always-waking 的终态投递），但只
            # 在台账里确实还有活工作时成立：台账空了仍按停滞上报，不能靠声明豁免。
            external = True
        if check_unread and node_has_unread_notifications(store=store, task_id=task_id, node_id=node_id):
            # 有可注入未读意味着派发车道马上要开回合；把"该醒没醒"藏进待命会漏报。
            return False
    return bool(execution_count) and external


def task_has_active_node_tool_jobs(*, store: Any, task_id: str) -> bool:
    """任务下是否还有活跃的节点后台工具作业。

    作业在跑时节点虽然停靠等通知，但任务仍有未完成的工作；展示层据此保持
    「运行中」而不是「待命」。读法走 `(owner_kind, task_id, status)` 索引；
    `stopping` 仍算活跃，终态投递完成前不把卡片翻回待命。
    """
    list_jobs = getattr(store, 'list_tool_jobs', None)
    if not callable(list_jobs):
        return False
    # 惰性导入：`tool_jobs` 反向依赖 `main.protocol`，模块加载期导入会成环。
    from g3ku.runtime.tool_jobs import TOOL_JOB_ACTIVE_STATUSES, TOOL_JOB_OWNER_KIND_NODE

    rows = list_jobs(
        owner_kind=TOOL_JOB_OWNER_KIND_NODE,
        task_id=str(task_id or '').strip(),
        statuses=TOOL_JOB_ACTIVE_STATUSES,
        limit=1,
    )
    return bool(rows)


def node_has_live_background_work(
    *,
    store: Any,
    task_id: str,
    node_id: str,
    manager: Any = None,
) -> bool:
    """本节点名下是否还有活着的后台工作（`waiting_for: tool` 的停靠判据）。

    三条来源并集，任一为真即算有：

    * 内存 runner 的活跃作业（`NodeBackgroundJobManager.active_tool_jobs_for_task`）——
      只在本进程持有该任务时存在；
    * `tool_jobs` 的耐久行——跨重启、孤儿行与 web 角色（那里没有 runner）靠它；
    * owned 进程登记表（`owned_process_task_items`）——`list_owned` 读时自愈，
      已退出或身份不符（PID 复用）的条目会被就地剪掉，所以这里不需要再探活。

    只认**本节点名下**的工作：终态投递只给创建节点，声明别人的作业是必然死等。
    任一路读取失败按"这一路没有"处理，其余来源仍可命中；三路全空才算没有。
    """
    normalized_task = str(task_id or '').strip()
    normalized_node = str(node_id or '').strip()
    if not normalized_task or not normalized_node:
        return False
    if manager is not None:
        try:
            for item in manager.active_tool_jobs_for_task(normalized_task) or []:
                if str(item.get('node_id') or '').strip() == normalized_node:
                    return True
        except Exception:
            pass
    from g3ku.runtime.tool_jobs import (
        TOOL_JOB_ACTIVE_STATUSES,
        TOOL_JOB_OWNER_KIND_NODE,
        owned_process_task_items,
    )

    list_jobs = getattr(store, 'list_tool_jobs', None)
    if callable(list_jobs):
        try:
            rows = list_jobs(
                owner_kind=TOOL_JOB_OWNER_KIND_NODE,
                task_id=normalized_task,
                statuses=tuple(TOOL_JOB_ACTIVE_STATUSES),
                limit=200,
            )
        except Exception:
            rows = []
        for row in rows:
            if str(row.get('node_id') or '').strip() == normalized_node:
                return True
    try:
        for item in owned_process_task_items(normalized_task) or []:
            if str(item.get('node_id') or '').strip() == normalized_node:
                return True
    except Exception:
        pass
    return False


def node_has_unread_notifications(*, store: Any, task_id: str, node_id: str) -> bool:
    try:
        rows = list(store.list_task_node_notifications(task_id, node_id) or [])
    except Exception:
        # 读不到按"有未读"处理：宁可告警，不把未知读成待命。
        return True
    for item in rows:
        status = str(getattr(item, 'status', '') or '').strip()
        if status == 'delivered' and not notification_is_held(item):
            return True
        if status == 'consumed' and not str(getattr(item, 'merged_at', '') or '').strip():
            return True
    return False
