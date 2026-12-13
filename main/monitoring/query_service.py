from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator

from g3ku.runtime.tool_impulse import CONTRACT_DELIVERY_FIELD
from main.models import (
    ModelTokenUsageRecord,
    NodeRecord,
    TokenUsageSummary,
    normalize_failure_class,
    normalize_final_acceptance_metadata,
    normalize_tool_file_changes,
)
from main.monitoring.execution_trace import (
    attach_latest_thinking_text,
    build_execution_trace,
    thinking_reading_for_display,
)
from main.monitoring.frame_liveness import STALE_FRAME_MINUTES, frame_is_stale
from main.monitoring.models import (
    LatestTaskNodeOutput,
    TaskDistributionState,
    TaskListItem,
    TaskLiveChildPipeline,
    TaskLiveFrame,
    TaskLiveState,
    TaskLiveToolCall,
    TaskModelCallRecord,
    TaskNodeDetail,
    TaskProgressResult,
    TaskSummaryResult,
    TaskTreeSnapshot,
    TaskTreeSnapshotNode,
)
from main.runtime.acceptance_handshake import (
    ACCEPTANCE_HANDSHAKE_KEY,
    ACCEPTANCE_STATE_ACCEPTED,
    ACCEPTANCE_STATE_CANCELED_BY_EXECUTION_FAILURE,
    ACCEPTANCE_STATE_REJECTED_TERMINAL,
    ACCEPTANCE_STATE_WAITING_ACCEPTANCE,
    ACCEPTANCE_STATE_WAITING_EXECUTION_RETRY,
    normalize_acceptance_handshake,
)
from main.runtime.append_notice_context import (
    PENDING_APPEND_NOTICE_RECORDS_KEY,
    is_system_relay_notice,
    normalize_pending_append_notice_records,
)
from main.runtime.execution_trace_compaction import build_execution_trace_summary
from main.runtime.node_message_kind import (
    KIND_ACCEPTANCE_VERDICT,
    KIND_FRONTDOOR_NOTICE,
    NON_MESSAGE_KINDS,
)
from main.runtime.node_message_text import (
    notification_is_acceptance_handoff,
    notification_is_acceptance_verdict,
    notification_is_wait_graph_notice,
    notification_mirrored_from,
    parse_acceptance_handoff_body,
)
from main.token_usage import aggregate_node_token_usage

_CONTROL_TOOL_NAMES = {'wait_tool_execution', 'stop_tool_execution'}

# node_detail summary 档附带的「最新一批」工具调用完整信息条数;
# 与 Recent tool calls 摘要上限(5)保持一致,排查卡点看最后几步足够。
_LATEST_TOOL_CALLS_FULL_LIMIT = 5
# 完整出参的安全上限:超过后截断并置 output_truncated,ref 始终保留供按需再取。
_TOOL_CALL_FULL_OUTPUT_MAX_CHARS = 8000

# full 档轨迹按轮窗口:轮 = 一次模型回合(含其中途文本输出与该轮全部工具调用),
# 窗口永远按整轮对齐切片,不切半个回合。默认只随包下发最近这么多的轮次;更早的
# 轮次由前端经 /trace-turns 分页口按 execution_trace_ref 现取。窗口与分页口单页
# 同宽(200),所以「首屏那一段」与「加载更早轮次」每一拍是同一档大小。
# 实盘 task:93f215c1db72 根节点 6,956 轮:1000 轮窗口仍占 7.2 MB 且前端一次性
# innerHTML 全量渲染,窗口收到 200 轮后轨迹 ~1.4 MB、DOM 少一个数量级。
NODE_DETAIL_TRACE_TURN_WINDOW = 200
# /trace-turns 分页口单页轮数上限。前端"加载更早轮次"每拍 200 轮,分页按
# before_seq 向前翻;上限挡住把分页口重新变成整包轨迹的用法。
_NODE_DETAIL_TRACE_PAGE_MAX_TURNS = 1000
# full 档尾部全文直出的轮数:窗口内更早的轮保持「预览 + output_ref」(与 summary
# 档同形,前端已有按 ref 回取的车道),只有最近这几轮把出参解析成全文——操作员
# 打开详情最先看的就是刚跑完的轮次,这几轮不点开也要能读。
NODE_DETAIL_TRACE_HYDRATED_TAIL_TURNS = 2

# 尾部直取车道的取数余量。按 output 切片推出来的行位置只是估算:缺行(在飞调用
# 还没落账)让它更靠前,运行时补写的行(恢复核验等)让它更靠后。所以按估算减余量
# 取一页,再按 call id 校验覆盖;覆盖不全就把余量翻四倍重取,到上限仍不全则返回
# None,由调用方回落整表读。实盘 7,234 次调用 / 7,233 行里只有 3 条缺行、2 条补写,
# 初始余量 64 已经够;上限只是别让它无限翻倍。
_TAIL_READ_INITIAL_SLACK = 64
_TAIL_READ_MAX_SLACK = 4096
# 锚点最多试切片开头这么多个 call id:开头的调用可能还没落账(在飞),往后探几个就能落到
# 已落账的那一行上;一个都查不到就不猜,回落整表读。
_TAIL_READ_ANCHOR_PROBES = 8
# 只有超过这么多轮才走尾部直取:小节点整表读本来就便宜,不值得多一次校验往返。
_TAIL_READ_MIN_TURNS = 200
# 任务快照 root_node 带的轨迹尾巴轮数:看门狗只读最后 3 条工具行,带上最近这几轮
# 就够它那一档,不必为它把整份摘要(实盘 10.29 MB)随快照下发。
_SNAPSHOT_ROOT_TRACE_TAIL_TURNS = 5
# 节点详情随包下发的消息条数(收/发各一份)。消息正文是详情载荷里最大的一块——实盘
# 根节点 908 条收 + 242 条发共 2.47 MB,占 full 档 4.58 MB 的 54%,而前端只铺前
# `TASK_MESSAGE_LIST_PAGE_SIZE` 条。更早的消息由 `/message-page` 按 notification_id
# 游标现取。窗口与前端首屏页同宽,「加载更多消息」每拍取的就是这一档大小。
NODE_DETAIL_MESSAGE_WINDOW = 200
# `/message-page` 单页条数上限。
_NODE_DETAIL_MESSAGE_PAGE_MAX = 500
# 「提交输出 / 验收结果」两区各自最多陈列的历史条目数：两区都是倒序（新→旧），
# 只取最近这一段就够看当前状态与最近几轮来回，整表下发在多轮验收的节点上没有上限。
NODE_DETAIL_ACCEPTANCE_HISTORY_LIMIT = 20

# 提交输出区每条提交的展开正文：摘要只当折叠行标题，正文是该次提交自己的完整交付正文。
# 正文来源是既有字段——最新一次提交取节点终态 `final_output`，更早的提交取打回重审前
# `_stash_node_verdict_history` 记进 `metadata.rejection_history` 的上一轮正文（`at`
# 是 stash 时刻）。单条超限截断并打 `body_truncated`，免得一个多轮验收节点把整份历史
# 正文随详情一次下发；只为最近这几条配正文，更旧的条目保持摘要。
_SUBMISSION_BODY_MAX_CHARS = 20000
_SUBMISSION_BODY_ENTRY_LIMIT = 8
_REJECTION_HISTORY_KEY = 'rejection_history'


def _optional_int(value: Any) -> int | None:
    '''缺失/不可解析的口径保持 None（前端显示 "--"），不要塌成 0。'''
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_PENDING_PROJECTION_PREFIX = 'distribution-pending:'
# epoch 的状态词表与任务 meta 的分发状态词表不是一套（epoch 以 pause_requested 起步），
# 且 list_active_task_message_distribution_epochs 不做任何过滤。因此这里按
# 「排除已知终态」判定，而不是维护一份活跃态白名单——漏一个活跃态就会让空窗复现。
# failed 不投影：子树按设计保持冻结，红色横幅是它的权威展示面。
_NON_PROJECTABLE_EPOCH_STATES = frozenset({
    'completed',
    'cancelled',
    'cancelled_by_task_delete',
    'failed',
})
# 快照逐帧投影的复用上限（按任务存，FIFO 淘汰）：一帧正文几十 KB，实盘单任务 196 帧
# 合计 8.7 MB，热任务通常只有最近几个在跑。
_LIVE_FRAME_CACHE_MAX_TASKS = 4

# 任务快照带的逐次调用条数上限。账本按任务全量读回的实测：在飞单任务 31686 行 / 75 MB，
# SQL 235 ms + 建模 1463 ms + 序列化 281 ms（冷页首次 18.4 s），而任务详情面板每页 100 条、
# 「刷新」走的 token 账本口本来就按 300 取数。要更多请显式传 `model_call_limit`。
_TASK_SNAPSHOT_MODEL_CALL_ROWS = 300

# 按页取明细的单页上限。面板每页渲染 100 条，实测一页 100 行 = 76 KB / 建模 2.6 ms，
# 200 行是"跳转输入框"能要到的一次最多给多少，避免有人输 size=100000 把窗口变回全量账本。
_TASK_MODEL_CALL_PAGE_MAX_SIZE = 200

# 按模型 token 明细的记忆化上限（按任务存，FIFO 淘汰）。这份聚合每次都要用 JSON1 把该任务
# 全部 `task_node_details.payload_json` 解一遍（实盘在跑任务 938 行 / 61.07 MB），
# wall 采样里同一条栈累计 10.5 s / 180 s；快照是被反复读的一侧，节点写才是变更源。
_TASK_TOKEN_ROLLUP_CACHE_MAX_TASKS = 8

# 键用节点写戳，但 `updated_at` 只有秒级粒度：同一秒内的两次写入会读成同一个戳。
# 所以戳只保证"变了就一定重算"，另有 TTL 给"同秒没变戳"封顶——别把它当精确判据。
_TASK_TOKEN_ROLLUP_MAX_AGE_SECONDS = 2.0

# 根节点详情的快照档缓存：一次构造实测 449–780 ms（并发顶到 1082 ms），而读者是轮询方
# （工具看门狗、心跳停滞诊断、浏览器每次打开详情），戳没动时重算出来的那份完全相同。
_SNAPSHOT_ROOT_DETAIL_CACHE_MAX_TASKS = 8

# 同样只保证"变了必然重算"：`updated_at` 秒级粒度，同秒两写读成同一个戳，所以配 TTL 封顶。
_SNAPSHOT_ROOT_DETAIL_MAX_AGE_SECONDS = 5.0


def project_pending_distribution_entries(
    entries_by_id: dict[str, dict[str, Any]],
    active_epochs: list[dict[str, Any]],
    *,
    node_id: str,
) -> list[dict[str, Any]]:
    """投递前为该节点补「已接收 / 已冻结待释放」两条展示态。

    纯视图层投影：不写 task_node_notifications，不参与 pending_notice_node_ids /
    pending_mailbox_count / hold 谓词 / 释放集反算 / spawn 评审的
    consumed_distribution_notices。判定源是 epoch payload 的 scope 快照与排空账本，
    该节点在同一 epoch 上已有真实账本行时一律让位（投递落地即自动收敛，无需清理）。
    """
    normalized_node_id = str(node_id or '').strip()
    if not normalized_node_id:
        return []
    held_epochs = {
        str(entry.get('epoch_id') or '').strip()
        for entry in list(entries_by_id.values())
        if str(entry.get('epoch_id') or '').strip()
    }
    projected: list[dict[str, Any]] = []
    for epoch in list(active_epochs or []):
        epoch_id = str(epoch.get('epoch_id') or '').strip()
        message = str(epoch.get('root_message') or '').strip()
        state = str(epoch.get('state') or '').strip()
        if not epoch_id or not message or state in _NON_PROJECTABLE_EPOCH_STATES:
            continue
        if epoch_id in held_epochs:
            continue
        scope_node_ids = {
            str(item or '').strip()
            for item in list(epoch.get('scope_node_ids') or [])
            if str(item or '').strip()
        }
        if normalized_node_id not in scope_node_ids:
            continue
        frozen_node_ids = {
            str(item or '').strip()
            for item in list(epoch.get('frozen_node_ids') or [])
            if str(item or '').strip()
        }
        projected.append(
            {
                'notification_id': f'{_PENDING_PROJECTION_PREFIX}{epoch_id}:{normalized_node_id}',
                'epoch_id': epoch_id,
                'source_node_id': '',
                'message': message,
                'received_at': str(epoch.get('created_at') or '').strip(),
                'consumed_at': '',
                'merged_at': '',
                'status': 'frozen' if normalized_node_id in frozen_node_ids else 'received',
                'compression_stage_id': '',
                'deliveries': [],
                'projected': True,
            }
        )
    return projected


class TaskQueryService:
    def __init__(self, *, store, file_store, log_service, debug_recorder=None):
        self._store = store
        self._file_store = file_store
        self._log_service = log_service
        self._debug_recorder = debug_recorder
        # task_id → (node_id → (payload_digest, 已建好的 TaskLiveFrame))
        self._live_frame_cache: dict[str, dict[str, tuple[str, Any]]] = {}
        # task_id → ((节点写戳, 节点行数), 聚合好的按模型明细, 算出的时刻)
        self._token_rollup_cache: dict[str, tuple[tuple[str, int], list[Any], float]] = {}
        # task_id → ((明细行戳, 节点 id), 已 dump 好的根节点详情【不含轨迹正文】, 算出的时刻)
        # 缓存的是**只读**那份：别处没有写 `root_node[...]` 的读者（前端也把它展开成
        # 新对象再合并），所以返回同一对象不会串味。
        self._snapshot_root_detail_cache: dict[
            str, tuple[tuple[str, str], dict[str, Any] | None, float]
        ] = {}

    def summary(self, session_id: str | None = None) -> TaskSummaryResult:
        # session_id 为空 = 全局口径（跨会话全量任务）；非空 = 该会话口径。
        normalized_session = str(session_id or '').strip()
        tasks = self._store.list_tasks(normalized_session or None)
        total = len(tasks)
        in_progress = sum(1 for item in tasks if item.status == 'in_progress')
        # in_progress 且 paused 的任务并没有真在跑，单独报出避免口径误读
        paused = sum(1 for item in tasks if item.status == 'in_progress' and bool(item.is_paused))
        failed = sum(1 for item in tasks if item.status == 'failed')
        unread = sum(1 for item in tasks if bool(item.is_unread))
        scope_label = f'session {normalized_session}' if normalized_session else 'global'
        return TaskSummaryResult(
            total_tasks=total,
            in_progress_tasks=in_progress,
            failed_tasks=failed,
            unread_tasks=unread,
            text=f'Tasks[{scope_label}]: {total} total, {in_progress} in progress ({paused} paused), {failed} failed, {unread} unread',
        )

    def _delivered_notice_counts_by_node(self, task_id: str) -> dict[str, int]:
        """整任务「后代转上来的待处理通知」按节点计数：一次查询，不逐节点回表。

        转述族与非消息档（定时唤醒、后台进程/工具作业终态）不抬高徽标，所以只在
        这一层过滤；delivered 行本就稀少（实盘一个 1227 节点的
        任务里 1288 条通知全是 consumed），一次读的代价可以忽略。
        """
        counts: dict[str, int] = {}
        for item in list(self._store.list_task_delivered_notifications(task_id) or []):
            if is_system_relay_notice(item):
                continue
            if notification_mirrored_from(item) or notification_is_acceptance_handoff(item):
                continue
            if notification_is_acceptance_verdict(item):
                # 打回裁决改由「验收结果」区按裁决历史陈列，消息列表与角标都不再算它。
                continue
            if notification_is_wait_graph_notice(item):
                # 等待图兜底通知只解释"为什么被叫醒"，节点详情不列行、不计角标。
                continue
            if str(getattr(item, 'kind', '') or '').strip() in NON_MESSAGE_KINDS:
                continue
            node_id = str(getattr(item, 'node_id', '') or '').strip()
            if not node_id:
                continue
            counts[node_id] = counts.get(node_id, 0) + 1
        return counts

    def _node_pending_notice_count(
        self,
        *,
        node_id: str,
        pending_root_count: int | None,
        delivered_child_counts: dict[str, int],
    ) -> int:
        if pending_root_count is None:
            # 旧投影行没有 pending_append_notice_count，退回读运行时节点元数据。
            node = self._store.get_node(node_id)
            metadata = dict(node.metadata or {}) if node is not None and isinstance(node.metadata, dict) else {}
            pending_root_count = len(normalize_pending_append_notice_records(metadata.get(PENDING_APPEND_NOTICE_RECORDS_KEY)))
        return int(pending_root_count or 0) + int(delivered_child_counts.get(node_id, 0))

    def _message_distribution_deliveries(
        self,
        *,
        task_id: str,
        epoch_id: str,
        source_node_id: str,
        node_titles: dict[str, str],
    ) -> list[dict[str, Any]]:
        normalized_epoch_id = str(epoch_id or '').strip()
        normalized_source_node_id = str(source_node_id or '').strip()
        if not normalized_epoch_id or not normalized_source_node_id:
            return []
        deliveries: list[dict[str, Any]] = []
        delivered_target_ids: set[str] = set()
        for item in list(self._store.list_task_epoch_notifications(task_id, normalized_epoch_id) or []):
            if str(item.source_node_id or '').strip() != normalized_source_node_id:
                continue
            target_node_id = str(item.node_id or '').strip()
            if not target_node_id or target_node_id == normalized_source_node_id:
                continue
            delivered_target_ids.add(target_node_id)
            deliveries.append(
                {
                    'notification_id': str(item.notification_id or '').strip(),
                    'target_node_id': target_node_id,
                    'target_title': str(node_titles.get(target_node_id) or target_node_id).strip(),
                    'message': str(item.message or '').strip(),
                    'reason': '',
                    'decision': 'distributed',
                    'status': str(item.status or '').strip(),
                    # 供前端推导分发三态（已分发·待处理/已消费/已并入上下文），
                    # 前端不再直接展示原始账本状态文本。
                    'consumed_at': str(item.consumed_at or '').strip(),
                    'merged_at': str(item.merged_at or '').strip(),
                    'received_at': str(item.delivered_at or item.created_at or '').strip(),
                }
            )
        epoch = self._store.get_task_message_distribution_epoch(task_id, normalized_epoch_id)
        if epoch is not None and isinstance(epoch.payload, dict):
            for record in list(epoch.payload.get('decision_records') or []):
                if not isinstance(record, dict):
                    continue
                if str(record.get('source_node_id') or '').strip() != normalized_source_node_id:
                    continue
                for skipped in list(record.get('skipped_child_decisions') or []):
                    if not isinstance(skipped, dict):
                        continue
                    target_node_id = str(skipped.get('target_node_id') or '').strip()
                    if (
                        not target_node_id
                        or target_node_id == normalized_source_node_id
                        or target_node_id in delivered_target_ids
                    ):
                        continue
                    deliveries.append(
                        {
                            'notification_id': '',
                            'target_node_id': target_node_id,
                            'target_title': str(node_titles.get(target_node_id) or target_node_id).strip(),
                            'message': '',
                            'reason': str(skipped.get('reason') or '').strip(),
                            'decision': 'skipped',
                            'status': '',
                            'consumed_at': '',
                            'merged_at': '',
                            'received_at': '',
                        }
                    )
        deliveries.sort(
            key=lambda item: (
                0 if str(item.get('decision') or '').strip() == 'distributed' else 1,
                str(item.get('received_at') or ''),
                str(item.get('notification_id') or ''),
                str(item.get('target_node_id') or ''),
            )
        )
        return deliveries

    def _node_message_list(
        self,
        *,
        task_id: str,
        node_id: str,
        runtime_node: NodeRecord | None,
        session_id: str = '',
    ) -> list[dict[str, Any]]:
        metadata = dict(runtime_node.metadata or {}) if runtime_node is not None and isinstance(runtime_node.metadata, dict) else {}
        append_notice_context = self._log_service.read_node_notice_context(node_id)
        pending_root_records = normalize_pending_append_notice_records(metadata.get(PENDING_APPEND_NOTICE_RECORDS_KEY))
        # 消息三态数据源：delivered=待处理；consumed 且 merged_at 为空=已消费
        # （控制/决策回合处理过、内容尚未并入）；consumed 且已 merged 的行也
        # 保留（正常情况下会被同名归档记录 replace 成 merged 展示）。
        node_notifications = list(self._store.list_task_node_notifications(task_id, node_id) or [])
        pending_child_notifications = [
            item.model_dump(mode='json')
            for item in node_notifications
            if str(item.status or '').strip() in {'delivered', 'consumed'}
        ]
        # 验收镜像行（`payload.mirrored_from`）是发给被验执行节点的原信在验收节点
        # 信箱里的副本；待验交付交接单（`payload.acceptance_handoff`）是执行节点
        # 提交结果的指针；打回裁决（`acceptance_verdict`）是验收节点投给被验节点的
        # 裁定；等待图兜底通知（`payload.wait_graph_notice`）是被强制唤醒的节点读的
        # 说明。四者都不进消息列表：节点详情不列行、不计 `message_list_total`
        # 与「加载更多」，树上两种未读角标也同口径不抬。台账行与模型上下文照常保留。
        # 打回裁决另由「验收结果」区按裁决历史陈列（见 `_node_acceptance_history`）。
        hidden_notification_ids = {
            str(item.notification_id or '').strip()
            for item in node_notifications
            if notification_mirrored_from(item)
            or notification_is_acceptance_handoff(item)
            or notification_is_acceptance_verdict(item)
            or notification_is_wait_graph_notice(item)
        }
        node_titles = self._task_node_titles(task_id)
        # 同一 epoch 会落在多条消息上（一轮分发给多个来源节点的场景除外），
        # deliveries 按 (epoch_id, source_node_id) 备忘录化：每条消息一次台账读
        # 的 N+1 在消息多的节点上叠加得很快，且 settle 窄口每 2.5s 都走这里。
        deliveries_memo: dict[tuple[str, str], list[dict[str, Any]]] = {}

        def _distribution_deliveries(epoch_id: str) -> list[dict[str, Any]]:
            key = (str(epoch_id or '').strip(), str(node_id or '').strip())
            if key not in deliveries_memo:
                deliveries_memo[key] = self._message_distribution_deliveries(
                    task_id=task_id,
                    epoch_id=key[0],
                    source_node_id=key[1],
                    node_titles=node_titles,
                )
            return deliveries_memo[key]

        entries_by_id: dict[str, dict[str, Any]] = {}

        def _store_entry(entry: dict[str, Any], *, replace: bool = False) -> None:
            notification_id = str(entry.get('notification_id') or '').strip()
            if not notification_id:
                return
            current = entries_by_id.get(notification_id)
            if current is None or replace:
                entries_by_id[notification_id] = dict(entry)

        for item in list(append_notice_context.get('notice_records') or []):
            if not isinstance(item, dict) or not str(item.get('message') or '').strip():
                continue
            epoch_id = str(item.get('epoch_id') or '').strip()
            source_node_id = str(item.get('source_node_id') or '').strip()
            received_at = str(item.get('received_at') or item.get('consumed_at') or '').strip()
            merged_at = str(item.get('merged_at') or '').strip()
            consumed_at = str(item.get('consumed_at') or '').strip()
            entry = {
                'notification_id': str(item.get('notification_id') or '').strip(),
                'epoch_id': epoch_id,
                'source_node_id': source_node_id,
                # kind 随行透出：网页消息列表按它分来源药丸（chatbox_direct=输入框）。
                'kind': str(item.get('kind') or '').strip(),
                'message': str(item.get('message') or '').strip(),
                'received_at': received_at,
                'consumed_at': consumed_at,
                'merged_at': merged_at or consumed_at,
                # 归档只发生在内容真正并入上下文时 ⇒ 归档记录一律「已并入上下文」；
                # 旧数据没有 merged_at 字段，用 consumed_at 兜底（免迁移）。
                'status': 'merged' if (merged_at or consumed_at) else 'consumed',
                'compression_stage_id': str(item.get('compression_stage_id') or '').strip(),
                'deliveries': _distribution_deliveries(epoch_id),
            }
            _store_entry(entry, replace=True)

        for item in list(pending_root_records or []):
            if not isinstance(item, dict) or not str(item.get('message') or '').strip():
                continue
            processed_at = str(item.get('processed_at') or '').strip()
            entry = {
                'notification_id': str(item.get('notification_id') or '').strip(),
                'epoch_id': str(item.get('epoch_id') or '').strip(),
                'source_node_id': str(item.get('source_node_id') or '').strip(),
                'kind': '',
                'message': str(item.get('message') or '').strip(),
                'received_at': str(item.get('created_at') or '').strip(),
                'consumed_at': processed_at,
                'merged_at': '',
                # 控制/决策回合处理过（processed_at 有值）→ 已消费；否则待处理。
                'status': 'consumed' if processed_at else 'pending',
                'compression_stage_id': '',
                'deliveries': _distribution_deliveries(str(item.get('epoch_id') or '')),
            }
            _store_entry(entry)

        for item in list(pending_child_notifications or []):
            if not isinstance(item, dict) or not str(item.get('message') or '').strip():
                continue
            # 定向通知转述族是系统自动生成的包装内容，消息列表只展示真实消息；
            # 仅影响展示（模型上下文/存储不动）。
            if is_system_relay_notice(item):
                continue
            epoch_id = str(item.get('epoch_id') or '').strip()
            source_node_id = str(item.get('source_node_id') or '').strip()
            ledger_status = str(item.get('status') or '').strip()
            ledger_merged_at = str(item.get('merged_at') or '').strip()
            if ledger_status == 'consumed':
                display_status = 'merged' if ledger_merged_at else 'consumed'
            else:
                display_status = 'pending'
            entry = {
                'notification_id': str(item.get('notification_id') or '').strip(),
                'epoch_id': epoch_id,
                'source_node_id': source_node_id,
                'kind': str(item.get('kind') or '').strip(),
                'message': str(item.get('message') or '').strip(),
                'received_at': str(item.get('delivered_at') or item.get('created_at') or '').strip(),
                'consumed_at': str(item.get('consumed_at') or '').strip(),
                'merged_at': ledger_merged_at,
                # delivered=待处理；consumed 未 merged=已消费；consumed+merged=已并入上下文。
                'status': display_status,
                'compression_stage_id': '',
                'deliveries': _distribution_deliveries(epoch_id),
            }
            _store_entry(entry)

        for entry in project_pending_distribution_entries(
            entries_by_id,
            [
                {
                    **dict(item.payload or {}),
                    'epoch_id': str(item.epoch_id or '').strip(),
                    'state': str(item.state or '').strip(),
                    'root_message': str(item.root_message or '').strip(),
                    'created_at': str(item.created_at or '').strip(),
                }
                for item in list(self._store.list_active_task_message_distribution_epochs(task_id) or [])
            ],
            node_id=node_id,
        ):
            _store_entry(entry)

        # 只列真正的消息（节点 / 会话·前门 / 操作员输入）：运行时自投的三档机械通知
        # ——定时唤醒、后台进程退出、后台工具作业终态——内容里没有发送方要说的话，
        # 一并不列行；验收流程的两种行（交接单、打回裁决）同理，只在验收上下文里用。
        # 过滤放在这里而不是渲染层：`message_list_total`、「加载更多」的
        # 剩余数与 `/message-page` 的分页都从这一份列表算，只过滤展示会让徽标永远比
        # 行数大、剩余数永远翻不干净。账本行、模型上下文与 append_notice_messages
        # 仍照常带这几档，唤醒与落账语义不受影响。
        entries = [
            entry
            for entry in entries_by_id.values()
            if str(entry.get('kind') or '').strip() not in NON_MESSAGE_KINDS
            and str(entry.get('kind') or '').strip() != KIND_ACCEPTANCE_VERDICT
            and str(entry.get('notification_id') or '').strip() not in hidden_notification_ids
        ]
        # 前门来信的会话地址：任务归属会话就是发信的那条会话（投递侧按
        # `task.session_id` 校验发送方），消息行据此挂「会话」药丸并跳会话页。
        # 其余来源（节点 / 操作员输入框 / 运行时自投）没有会话地址。
        normalized_session_id = str(session_id or '').strip()
        for entry in entries:
            entry['source_session_id'] = (
                normalized_session_id
                if normalized_session_id
                and str(entry.get('kind') or '').strip() == KIND_FRONTDOOR_NOTICE
                else ''
            )
        entries.sort(
            key=lambda entry: (
                str(entry.get('received_at') or entry.get('consumed_at') or ''),
                str(entry.get('notification_id') or ''),
            ),
            reverse=True,
        )
        return entries

    def _task_node_titles(self, task_id: str) -> dict[str, str]:
        """节点 id → 标题：收信人/派生目标那一栏的显示名。"""
        return {
            str(item.node_id or '').strip(): str(item.title or item.node_id or '').strip()
            for item in list(self._store.list_task_nodes(task_id) or [])
        }

    def _node_sent_message_list(self, *, task_id: str, node_id: str) -> list[dict[str, Any]]:
        """本节点发出的消息：通知台账里 `source_node_id=本节点` 的行，加上前门收件箱台账里本节点的行。

        `node_id` 列是收信人，发送方只在 payload 里，所以发送方下推到 SQL
        （`list_task_notifications_from_source`）——整任务读一遍再在 Python 里过滤，实盘是
        2,401 行里挑 937 行，每开一次节点详情都为别人的通知付解析钱。
        节点→前门走 `deliver_frontdoor_message`，只落 `frontdoor_node_messages`、不写通知台账，
        所以这里必须并第二本账，否则节点对前门的发言在发出列表里没有落点。
        """
        normalized_node_id = str(node_id or '').strip()
        if not normalized_node_id:
            return []
        node_titles = self._task_node_titles(task_id)
        entries: list[dict[str, Any]] = []
        for item in list(self._store.list_task_notifications_from_source(task_id, normalized_node_id) or []):
            if str(item.source_node_id or '').strip() != normalized_node_id:
                continue
            target_node_id = str(item.node_id or '').strip()
            # 自投行是运行时告知本节点的系统来信（唤醒、进程退出、后台作业终态）。
            if target_node_id == normalized_node_id:
                continue
            message = str(item.message or '').strip()
            if not message or is_system_relay_notice(item):
                continue
            # 待验交付交接单只服务验收判定：节点详情「发出」列表不列行、不计条数。
            if notification_is_acceptance_handoff(item):
                continue
            # 打回裁决同理：它进「验收结果」区按裁决历史陈列，不在消息列表里当来信。
            if notification_is_acceptance_verdict(item):
                continue
            ledger_status = str(item.status or '').strip()
            consumed_at = str(item.consumed_at or '').strip()
            merged_at = str(item.merged_at or '').strip()
            if ledger_status == 'consumed':
                display_status = 'merged' if merged_at else 'consumed'
            elif ledger_status == 'delivered':
                display_status = 'pending'
            else:
                display_status = ledger_status or 'pending'
            entries.append(
                {
                    'notification_id': str(item.notification_id or '').strip(),
                    'target_node_id': target_node_id,
                    'target_title': str(node_titles.get(target_node_id) or target_node_id).strip(),
                    'message': message,
                    'received_at': str(item.delivered_at or item.created_at or '').strip(),
                    'consumed_at': consumed_at,
                    'merged_at': merged_at,
                    'status': display_status,
                }
            )
        for item in list(self._store.list_frontdoor_node_messages_by_task(task_id) or []):
            if str(item.source_node_id or '').strip() != normalized_node_id:
                continue
            content = str(item.content or '').strip()
            if not content:
                continue
            consumed_at = str(item.consumed_at or '').strip()
            entries.append(
                {
                    'notification_id': str(item.message_id or '').strip(),
                    'target_node_id': '',
                    'target_title': '',
                    'target_kind': 'session',
                    'target_session_id': str(item.session_id or '').strip(),
                    'message': content,
                    'received_at': str(item.created_at or '').strip(),
                    'consumed_at': consumed_at,
                    'merged_at': '',
                    # 前门台账只有 pending/consumed：被会话取走即「已消费」，没有第三档。
                    'status': 'consumed'
                    if consumed_at or str(item.status or '').strip() == 'consumed'
                    else 'pending',
                }
            )
        for item in list(self._store.list_chatbox_messages_by_task(task_id) or []):
            # chatbox 回投按 (task, node) 分线程：node_id 是发送方，发送列表按它过滤。
            if str(item.node_id or '').strip() != normalized_node_id:
                continue
            content = str(item.content or '').strip()
            if not content:
                continue
            entries.append(
                {
                    'notification_id': str(item.message_id or '').strip(),
                    'target_node_id': '',
                    'target_title': '',
                    'target_kind': 'chatbox',
                    'target_session_id': '',
                    'message': content,
                    'received_at': str(item.created_at or '').strip(),
                    'consumed_at': '',
                    'merged_at': '',
                    # chatbox 台账只有 unread/read：操作员取走即「已读」，映射到
                    # 展示三态时 read=已消费，unread=待处理。
                    'status': 'consumed' if str(item.status or '').strip() == 'read' else 'pending',
                }
            )
        entries.sort(
            key=lambda entry: (
                str(entry.get('received_at') or entry.get('consumed_at') or ''),
                str(entry.get('notification_id') or ''),
            ),
            reverse=True,
        )
        return entries

    # 「提交 / 打回 / 最终提交」三档的中文标记：文案由后端给，前端不另抄一份词表。
    _ACCEPTANCE_EVENT_LABELS = {
        'submit': '提交',
        'reject': '打回',
        'final_submit': '最终提交',
        'pass': '最终通过',
    }

    @staticmethod
    def _acceptance_event_at(item: Any) -> str:
        return str(
            getattr(item, 'delivered_at', '') or getattr(item, 'created_at', '') or ''
        ).strip()

    @classmethod
    def _acceptance_event_sort_key(cls, item: Any) -> tuple[str, str]:
        return (cls._acceptance_event_at(item), str(getattr(item, 'notification_id', '') or ''))

    def _node_acceptance_history(
        self,
        *,
        task: Any,
        node_id: str,
        node_record: Any = None,
        runtime_node: NodeRecord | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """「提交输出」「验收结果」两区要陈列的倒序历史（新→旧）。

        数据源只有两样：台账行与节点既有字段，不为它新建表，也不改写入路径。

        * 提交（`acceptance_handoff`）：执行节点每次提交待验交付时投给验收节点的
          交接单；正文骨架见 `node_message_text.ACCEPTANCE_HANDOFF_*`，摘要与载荷
          ref 由 `parse_acceptance_handoff_body` 还原。
        * 打回（`acceptance_verdict`）：验收节点投给被验节点的裁决行。
        * 最终提交：验收节点自己的 `final_output`（提交失败时退回 `failure_reason`
          侧的同形字段），去向标记指向**被校验节点的父节点**（被校验节点是根时指
          向任务会话）——它校验的是那一层要的东西，不是被校验节点本身。
        * 最终通过：执行节点握手 `accepted` 时补一条，正文取验收节点的最终裁定。

        两侧都只取最近 `NODE_DETAIL_ACCEPTANCE_HISTORY_LIMIT` 条，且各条只出现一次。
        """
        node_key = str(node_id or '').strip()
        if not node_key:
            return [], []
        node_titles = {
            str(item.node_id or '').strip(): str(item.title or item.node_id or '').strip()
            for item in list(self._store.list_task_nodes(task.task_id) or [])
        }
        handoffs: list[Any] = []
        verdicts_sent: list[Any] = []
        verdicts_received: list[Any] = []
        for item in list(self._store.list_task_notifications(task.task_id) or []):
            source_node_id = str(item.source_node_id or '').strip()
            if notification_is_acceptance_handoff(item):
                if source_node_id == node_key:
                    handoffs.append(item)
                continue
            if notification_is_acceptance_verdict(item):
                if source_node_id == node_key:
                    verdicts_sent.append(item)
                elif str(item.node_id or '').strip() == node_key:
                    verdicts_received.append(item)
        handoffs.sort(key=self._acceptance_event_sort_key)
        verdicts_sent.sort(key=self._acceptance_event_sort_key)
        verdicts_received.sort(key=self._acceptance_event_sort_key)

        node_kind = self._acceptance_history_node_kind(node_record, runtime_node)
        submission_history: list[dict[str, Any]] = []
        verdict_history: list[dict[str, Any]] = []
        if node_kind == 'acceptance':
            final_entry = self._acceptance_final_submit_entry(
                task=task,
                node_record=node_record,
                runtime_node=runtime_node,
                node_titles=node_titles,
            )
            if final_entry:
                submission_history.append(final_entry)
            for item in verdicts_sent:
                verdict_history.append(
                    self._acceptance_verdict_entry(
                        item,
                        target_node_id=str(item.node_id or '').strip(),
                        node_titles=node_titles,
                    )
                )
        else:
            for index, item in enumerate(handoffs):
                summary, result_ref = parse_acceptance_handoff_body(item.message)
                next_at = (
                    self._acceptance_event_at(handoffs[index + 1])
                    if index + 1 < len(handoffs)
                    else ''
                )
                verdict_item = self._acceptance_verdict_for_submission(
                    verdicts_received,
                    submitted_at=self._acceptance_event_at(item),
                    next_submitted_at=next_at,
                )
                target_node_id = str(item.node_id or '').strip()
                submission_history.append(
                    {
                        'at': self._acceptance_event_at(item),
                        'label': 'submit',
                        'label_text': self._ACCEPTANCE_EVENT_LABELS['submit'],
                        'verdict': str(getattr(verdict_item, 'verdict', '') or '').strip(),
                        'text': summary,
                        'text_ref': result_ref,
                        'submission_id': str(getattr(verdict_item, 'submission_id', '') or '').strip(),
                        'target_kind': 'node' if target_node_id else '',
                        'target_node_id': target_node_id,
                        'target_session_id': '',
                        'target_title': str(node_titles.get(target_node_id) or target_node_id).strip(),
                    }
                )
            for item in verdicts_received:
                verdict_history.append(
                    self._acceptance_verdict_entry(item, target_node_id='', node_titles=node_titles)
                )
            pass_entry = self._acceptance_pass_entry(
                runtime_node=runtime_node,
                node_titles=node_titles,
            )
            if pass_entry:
                verdict_history.append(pass_entry)
        submission_history.sort(key=lambda entry: (str(entry.get('at') or ''),), reverse=True)
        verdict_history.sort(key=lambda entry: (str(entry.get('at') or ''),), reverse=True)
        if node_kind != 'acceptance':
            self._attach_submission_bodies(
                entries=submission_history,
                runtime_node=runtime_node,
            )
        return (
            submission_history[:NODE_DETAIL_ACCEPTANCE_HISTORY_LIMIT],
            verdict_history[:NODE_DETAIL_ACCEPTANCE_HISTORY_LIMIT],
        )

    def _attach_submission_bodies(
        self,
        *,
        entries: list[dict[str, Any]],
        runtime_node: NodeRecord | None,
    ) -> None:
        """给每条提交配它自己那一轮的完整正文（摘要只作折叠行标题）。

        配对窗口是「这次提交之后、下一次提交之前」：执行节点被打回重审前
        `_stash_node_verdict_history` 会把上一轮 `final_output` 记进
        `metadata.rejection_history`（`at` 是 stash 时刻）；最新一次提交没有再被
        打回，正文就在节点终态 `final_output` 上。两处都是既有写入路径，这里只读。
        拿不到正文的条目留空串——不在展示层把摘要冒充成正文。
        """
        if not entries:
            return
        final_output = ''
        metadata: dict[str, Any] = {}
        if runtime_node is not None:
            final_output = str(getattr(runtime_node, 'final_output', '') or '').strip()
            metadata = dict(getattr(runtime_node, 'metadata', None) or {})
        stashes: list[tuple[str, str]] = []
        for item in list(metadata.get(_REJECTION_HISTORY_KEY) or []):
            if not isinstance(item, dict):
                continue
            text = str(item.get('final_output') or '').strip()
            if not text:
                continue
            stashes.append((str(item.get('at') or '').strip(), text))
        stashes.sort(key=lambda pair: pair[0])

        for index, entry in enumerate(entries[:_SUBMISSION_BODY_ENTRY_LIMIT]):
            submitted_at = str(entry.get('at') or '').strip()
            newer_at = str(entries[index - 1].get('at') or '').strip() if index > 0 else ''
            body = ''
            for stashed_at, stashed_text in stashes:
                if submitted_at and stashed_at <= submitted_at:
                    continue
                if newer_at and stashed_at >= newer_at:
                    continue
                body = stashed_text
                break
            if not body and index == 0:
                body = final_output
            if not body:
                entry['body'] = ''
                continue
            if len(body) > _SUBMISSION_BODY_MAX_CHARS:
                entry['body'] = body[:_SUBMISSION_BODY_MAX_CHARS]
                entry['body_truncated'] = True
            else:
                entry['body'] = body

    @staticmethod
    def _acceptance_history_node_kind(node_record: Any, runtime_node: NodeRecord | None) -> str:
        for value in (
            str(getattr(runtime_node, 'node_kind', '') or '').strip() if runtime_node is not None else '',
            str(dict(getattr(node_record, 'payload', None) or {}).get('node_kind') or '').strip()
            if node_record is not None
            else '',
        ):
            if value:
                return value.lower()
        return 'execution'

    def _acceptance_verdict_for_submission(
        self,
        verdicts: list[Any],
        *,
        submitted_at: str,
        next_submitted_at: str,
    ) -> Any | None:
        """时间上落在「本次提交之后、下一次提交之前」的那条裁决。

        交接单行没有 `submission_id`（投递口当时只写标记），所以按提交区间对齐；
        每个区间只认第一条，多次打回时以最靠近下一次提交的那条为准不合理——先到
        的那条才是对本次提交的判定。
        """
        if not submitted_at:
            return None
        for item in verdicts:
            at = self._acceptance_event_at(item)
            if not at or at < submitted_at:
                continue
            if next_submitted_at and at >= next_submitted_at:
                continue
            return item
        return None

    def _acceptance_verdict_entry(
        self,
        item: Any,
        *,
        target_node_id: str,
        node_titles: dict[str, str],
    ) -> dict[str, Any]:
        target = str(target_node_id or '').strip()
        return {
            'at': self._acceptance_event_at(item),
            'label': 'reject',
            'label_text': self._ACCEPTANCE_EVENT_LABELS['reject'],
            'verdict': str(getattr(item, 'verdict', '') or '').strip(),
            'text': str(item.message or '').strip(),
            'text_ref': str(getattr(item, 'ref', '') or '').strip(),
            'submission_id': str(getattr(item, 'submission_id', '') or '').strip(),
            'target_kind': 'node' if target else '',
            'target_node_id': target,
            'target_session_id': '',
            'target_title': str(node_titles.get(target) or target).strip() if target else '',
        }

    def _acceptance_final_submit_entry(
        self,
        *,
        task: Any,
        node_record: Any,
        runtime_node: NodeRecord | None,
        node_titles: dict[str, str],
    ) -> dict[str, Any] | None:
        text = str(getattr(runtime_node, 'final_output', '') or '').strip()
        text_ref = str(getattr(runtime_node, 'final_output_ref', '') or '').strip()
        if not text and runtime_node is not None:
            text = str(getattr(runtime_node, 'check_result', '') or '').strip()
            text_ref = text_ref or str(getattr(runtime_node, 'check_result_ref', '') or '').strip()
        if not text and node_record is not None:
            payload = dict(getattr(node_record, 'payload', None) or {})
            text = str(payload.get('final_output') or getattr(node_record, 'final_output', '') or '').strip()
            text_ref = text_ref or str(payload.get('final_output_ref') or '').strip()
        if not text:
            return None
        at = str(
            getattr(runtime_node, 'finished_at', '')
            or getattr(runtime_node, 'updated_at', '')
            or (getattr(node_record, 'updated_at', '') if node_record is not None else '')
            or ''
        ).strip()
        inspected_node_id = str(
            (getattr(node_record, 'parent_node_id', '') if node_record is not None else '')
            or (getattr(runtime_node, 'parent_node_id', '') if runtime_node is not None else '')
            or ''
        ).strip()
        target_node_id = ''
        target_session_id = ''
        inspected = None
        if inspected_node_id:
            inspected = self._store.get_task_node(inspected_node_id) or self._store.get_node(inspected_node_id)
        if inspected is not None:
            parent_of_inspected = str(getattr(inspected, 'parent_node_id', '') or '').strip()
            if parent_of_inspected:
                target_node_id = parent_of_inspected
            else:
                # 被校验节点是根节点：这一层的上级就是任务会话本身。
                target_session_id = str(getattr(task, 'session_id', '') or '').strip()
        return {
            'at': at,
            'label': 'final_submit',
            'label_text': self._ACCEPTANCE_EVENT_LABELS['final_submit'],
            'verdict': '',
            'text': text,
            'text_ref': text_ref,
            'submission_id': '',
            'target_kind': 'node' if target_node_id else ('session' if target_session_id else ''),
            'target_node_id': target_node_id,
            'target_session_id': target_session_id,
            'target_title': str(node_titles.get(target_node_id) or target_node_id).strip()
            if target_node_id
            else '',
        }

    def _acceptance_pass_entry(
        self,
        *,
        runtime_node: NodeRecord | None,
        node_titles: dict[str, str],
    ) -> dict[str, Any] | None:
        if runtime_node is None:
            return None
        metadata = dict(runtime_node.metadata or {}) if isinstance(runtime_node.metadata, dict) else {}
        handshake = normalize_acceptance_handshake(metadata.get(ACCEPTANCE_HANDSHAKE_KEY))
        if str(handshake.get('state') or '').strip() != ACCEPTANCE_STATE_ACCEPTED:
            return None
        acceptance_node_id = str(handshake.get('acceptance_node_id') or '').strip()
        acceptance = self._store.get_node(acceptance_node_id) if acceptance_node_id else None
        text = str(getattr(acceptance, 'final_output', '') or '').strip()
        if not text:
            return None
        return {
            'at': str(handshake.get('updated_at') or getattr(acceptance, 'updated_at', '') or '').strip(),
            'label': 'pass',
            'label_text': self._ACCEPTANCE_EVENT_LABELS['pass'],
            'verdict': 'pass',
            'text': text,
            'text_ref': str(getattr(acceptance, 'final_output_ref', '') or '').strip(),
            'submission_id': str(handshake.get('latest_execution_submission_id') or '').strip(),
            'target_kind': '',
            'target_node_id': '',
            'target_session_id': '',
            'target_title': str(node_titles.get(acceptance_node_id) or '').strip(),
        }

    def get_tasks(
        self,
        session_id: str | None,
        status: str = 'all',
        *,
        long_term: bool | None = None,
        unread_only: bool = False,
    ) -> list[TaskListItem]:
        # 窄读路径优先：json_extract 摘要避免逐任务全量解析 payload_json；
        # 窄读不可用（老 sqlite 无 json1 等）时回退整包 TaskRecord 解析。
        summaries = None
        try:
            summaries = self._store.list_task_summaries(session_id)
        except Exception:
            summaries = None
        # 待命判定的暂停旗标要和 WS 摘要同口径（pause_requested 单独翻面也算
        # 暂停中），TaskListItem 不携带该字段，从源行先留一份映射。
        pause_requested_by_task: dict[str, bool] = {}
        if summaries is None:
            task_records = list(self._store.list_tasks(session_id) or [])
            items = [self._task_list_item_from_record(task) for task in task_records]
            pause_requested_by_task = {
                str(task.task_id or ''): bool(task.pause_requested) for task in task_records
            }
        else:
            items = [self._task_list_item_from_summary(summary) for summary in summaries]
            pause_requested_by_task = {
                str(summary.get('task_id') or ''): bool(summary.get('pause_requested'))
                for summary in summaries
            }
        normalized_status = str(status or 'all').strip().lower()
        if normalized_status not in {'all', 'in_progress', 'success', 'failed'}:
            raise ValueError('invalid_status')
        if normalized_status != 'all':
            items = [item for item in items if item.status == normalized_status]
        if unread_only:
            items = [item for item in items if bool(item.is_unread)]
        # 长期（连续）维度：唯一真值是根节点 metadata.continuous
        # （main/runtime/continuous_node.py），这里批量读一次；过滤与标记共用
        # 同一份读数，窄读/整包两条路径在汇合后同源填充，等价性不受影响。
        if items:
            try:
                continuous_map = self._store.map_task_root_continuous([item.task_id for item in items])
            except Exception:
                continuous_map = {}
            for item in items:
                item.continuous = bool(continuous_map.get(item.task_id, False))
        if long_term is not None:
            items = [item for item in items if bool(item.continuous) is bool(long_term)]
        try:
            disk_usages = self._store.get_task_disk_usages([item.task_id for item in items])
        except Exception:
            disk_usages = {}
        try:
            node_counts = self._store.count_task_nodes_by_task([item.task_id for item in items])
        except Exception:
            node_counts = {}
        try:
            error_counts = self._store.count_task_error_logs_by_task([item.task_id for item in items])
        except Exception:
            error_counts = {}
        # 待命（连续节点空闲）是派生态：REST 列表初填也必须带上，否则整页刷新
        # 后卡片回退成「运行」，直到下一次 summary patch 才修正。只对在跑且未
        # 暂停的任务做判定（判据内部读帧与节点行，过滤后通常只剩少数任务）。
        standby_flags: dict[str, bool] = {}
        for item in items:
            if item.status != 'in_progress' or bool(item.is_paused):
                continue
            standby_flags[item.task_id] = self._log_service.task_standby_for_display(
                item.task_id,
                status=item.status,
                is_paused=bool(item.is_paused),
                pause_requested=bool(pause_requested_by_task.get(item.task_id, False)),
            )
        for item in items:
            item.disk_usage_bytes = int(disk_usages.get(item.task_id, 0) or 0)
            item.node_count = int(node_counts.get(item.task_id, 0) or 0)
            error_stats = dict(error_counts.get(item.task_id) or {})
            item.error_count = int(error_stats.get('error_count') or 0)
            item.error_node_count = int(error_stats.get('node_count') or 0)
            item.standby = bool(standby_flags.get(item.task_id, False))
            if item.standby:
                item.last_run_at = self._log_service.task_last_run_for_display(
                    item.task_id,
                    fallback_at=item.created_at,
                )
        return items

    _TASK_SEARCH_LIMIT = 200

    def search_tasks(
        self,
        query: str,
        session_id: str | None,
        *,
        limit: int = _TASK_SEARCH_LIMIT,
    ) -> dict[str, Any]:
        """任务大厅搜索：ID / 标题 / 初始提示词子串匹配，只回 id 集合。

        窄读不可用（老 sqlite 无 json1）时回退整包 TaskRecord 解析，两条路径
        同口径（大小写不敏感子串）。多取一条用于判定结果是否被上限截断。"""
        normalized_query = str(query or '').strip()
        capped_limit = max(1, int(limit))
        if not normalized_query:
            return {'task_ids': [], 'truncated': False}
        try:
            task_ids = self._store.search_task_ids(
                normalized_query,
                session_id,
                limit=capped_limit + 1,
            )
        except Exception:
            task_ids = self._search_task_ids_from_records(
                normalized_query,
                session_id,
                limit=capped_limit + 1,
            )
        truncated = len(task_ids) > capped_limit
        return {'task_ids': list(task_ids[:capped_limit]), 'truncated': truncated}

    def _search_task_ids_from_records(
        self,
        query: str,
        session_id: str | None,
        *,
        limit: int,
    ) -> list[str]:
        needle = query.casefold()
        matched: list[str] = []
        for task in list(self._store.list_tasks(session_id) or []):
            task_id = str(getattr(task, 'task_id', '') or '')
            if not task_id:
                continue
            haystacks = (
                task_id,
                str(getattr(task, 'title', '') or ''),
                str(getattr(task, 'user_request', '') or ''),
            )
            if not any(needle in value.casefold() for value in haystacks):
                continue
            matched.append(task_id)
            if len(matched) >= limit:
                break
        return matched

    def _task_list_item_from_record(self, item: Any) -> TaskListItem:
        metadata = item.metadata or {}
        return TaskListItem(
            task_id=item.task_id,
            session_id=item.session_id,
            title=item.title or item.task_id,
            brief=item.brief_text or '',
            status=item.status,
            failure_class=normalize_failure_class(metadata.get('failure_class')),
            final_acceptance=normalize_final_acceptance_metadata(metadata.get('final_acceptance')).model_dump(mode='json'),
            retry_count=len(list(metadata.get('retry_history') or [])),
            recovery_notice=str(metadata.get('recovery_notice') or '').strip(),
            is_unread=bool(item.is_unread),
            is_paused=bool(item.is_paused),
            created_at=item.created_at,
            updated_at=item.updated_at,
            finished_at=str(item.finished_at or ''),
            max_depth=int(item.max_depth or 0),
            token_usage=item.token_usage,
        )

    def _task_list_item_from_summary(self, summary: dict[str, Any]) -> TaskListItem:
        metadata = summary.get('metadata') or {}
        raw_unread = summary.get('is_unread')
        return TaskListItem(
            task_id=str(summary.get('task_id') or ''),
            session_id=str(summary.get('session_id') or ''),
            title=str(summary.get('title') or '') or str(summary.get('task_id') or ''),
            brief=str(summary.get('brief_text') or ''),
            status=str(summary.get('status') or '') or 'in_progress',
            failure_class=normalize_failure_class(metadata.get('failure_class')),
            final_acceptance=normalize_final_acceptance_metadata(metadata.get('final_acceptance')).model_dump(mode='json'),
            retry_count=len(list(metadata.get('retry_history') or [])),
            recovery_notice=str(metadata.get('recovery_notice') or '').strip(),
            # 字段缺失（NULL）对齐 TaskRecord 默认值：is_unread=True。
            is_unread=True if raw_unread is None else bool(raw_unread),
            is_paused=bool(summary.get('is_paused')),
            created_at=str(summary.get('created_at') or ''),
            updated_at=str(summary.get('updated_at') or ''),
            finished_at=str(summary.get('finished_at') or ''),
            max_depth=int(summary.get('max_depth') or 0),
            token_usage=TokenUsageSummary.model_validate(summary.get('token_usage') or {}),
        )

    def view_progress(self, task_id: str, *, mark_read: bool = True) -> TaskProgressResult | None:
        task = self._store.get_task(task_id)
        if task is None:
            return None
        if mark_read:
            self._log_service.mark_task_read(task_id)
            task = self._store.get_task(task_id) or task
        node_map, rounds_by_parent, direct_children = self._projection_maps(task.task_id)
        token_usage = task.token_usage
        node_modeling_started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        node_modeling_started_mono = time.perf_counter()
        runtime_nodes = self._store.list_nodes(task.task_id)
        # 这条车道把整任务的 NodeRecord 建出来（实盘在跑任务 932 行 / 225 MB），而记录器
        # 原先只有 5–6 个 section，秒级块落在这里时榜上完全无名——`worst_long_blocks` 之外
        # 还得先有名字。
        self._record_debug(
            'query_service.view_progress.list_nodes',
            started_at=node_modeling_started_at,
            started_mono=node_modeling_started_mono,
        )
        _runtime_token_usage, token_usage_by_model = aggregate_node_token_usage(
            runtime_nodes,
            tracked=bool(getattr(token_usage, 'tracked', False)),
        )
        latest_node = self._latest_projection_node(task_id)
        live_state = self._projection_live_state(task_id)
        activity_by_node = self._node_activity_labels(task_id)
        final_acceptance_label = self._final_acceptance_display_label(task)
        try:
            error_counts_by_node = dict(self._store.count_task_error_logs_by_node(task.task_id) or {})
        except Exception:
            error_counts_by_node = {}
        error_count = sum(int(value or 0) for value in error_counts_by_node.values())
        error_node_count = len([key for key, value in error_counts_by_node.items() if int(value or 0) > 0])
        latest_error = None
        if error_count:
            try:
                latest_error = self._store.latest_task_error_log(task.task_id)
            except Exception:
                latest_error = None
        tree_text = self._render_projection_tree_text(
            task.task_id,
            root_node_id=str(task.root_node_id or '').strip(),
            node_map=node_map,
            rounds_by_parent=rounds_by_parent,
            direct_children=direct_children,
            activity_by_node=activity_by_node,
            final_acceptance_label=final_acceptance_label,
            error_counts_by_node=error_counts_by_node,
        )
        latest_node = self._with_display_fallback_for_latest_node(
            task_id,
            latest_node=latest_node,
            live_state=live_state,
        )
        model_calls = self._recent_model_calls(task_id)
        text = f'Task status: {task.status}'
        if error_count:
            recent_line = ''
            if latest_error is not None:
                recent_line = f'，最近 {latest_error.node_id} @ {latest_error.created_at}'
            text = f'{text}\n错误: {error_count} 条（{error_node_count} 个节点{recent_line}）'
        header_lines = self._task_progress_activity_lines(
            task,
            live_state=live_state,
            final_acceptance_label=final_acceptance_label,
            fallback_activity_at=self._latest_node_activity_at(runtime_nodes),
        )
        if header_lines:
            text = f'{text}\n' + '\n'.join(header_lines)
        if tree_text:
            text = f'{text}\n{tree_text}'
        if error_count and latest_error is not None:
            text = (
                f'{text}\n错误原文: task_node_detail(task_id={task.task_id}, '
                f'node_id={latest_error.node_id}) → errors 段'
            )
        return TaskProgressResult(
            task_id=task.task_id,
            task_status=task.status,
            tree_text=str(tree_text or '(empty tree)'),
            latest_node=latest_node,
            live_state=live_state,
            nodes=[self._serialize_node(node) for node in runtime_nodes],
            token_usage=token_usage,
            token_usage_by_model=token_usage_by_model,
            model_calls=model_calls,
            error_count=error_count,
            error_node_count=error_node_count,
            error_counts_by_node=error_counts_by_node,
            text=text,
        )

    def failed_node_ids(self, task_id: str) -> list[str] | None:
        task = self._store.get_task(task_id)
        if task is None:
            return None
        root_node_id = str(task.root_node_id or '').strip()
        if not root_node_id:
            return []
        node_map, rounds_by_parent, direct_children = self._projection_maps(task.task_id)
        if root_node_id not in node_map:
            return []

        failed_node_ids: list[str] = []

        def _walk(node_id: str, seen: set[str]) -> None:
            normalized_node_id = str(node_id or '').strip()
            if not normalized_node_id or normalized_node_id in seen:
                return
            record = node_map.get(normalized_node_id)
            if record is None:
                return
            seen.add(normalized_node_id)
            status = str(getattr(record, 'status', 'in_progress') or 'in_progress').strip()
            if normalized_node_id and status == 'failed':
                failed_node_ids.append(normalized_node_id)
            for child_id in self._projection_visible_child_ids(
                normalized_node_id,
                node_map=node_map,
                rounds_by_parent=rounds_by_parent,
                direct_children=direct_children,
            ):
                _walk(child_id, seen)

        _walk(root_node_id, set())
        return failed_node_ids

    def get_task_snapshot(
        self,
        task_id: str,
        *,
        mark_read: bool = True,
        model_call_limit: int | None = None,
    ) -> dict[str, Any] | None:
        started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        started_mono = time.perf_counter()
        task = self._store.get_task(task_id)
        if task is None:
            return None
        if mark_read:
            self._log_service.mark_task_read(task_id)
            task = self._store.get_task(task_id) or task
        with self._debug_track('query_service.get_task_snapshot.live_state'):
            live_state = self._projection_live_state(task.task_id)
        with self._debug_track('query_service.get_task_snapshot.root_node_detail'):
            # 快照档不带轨迹正文（1.82 MB 里那 1.42 MB），并按明细行写戳复用：
            # 打开任务时前端不选中任何节点，正文是选中后走 detail_level='full' 取的。
            root_node = self._snapshot_root_node_detail(task.task_id, task.root_node_id)
        # 帧表先投影成 JSON 一次，`runtime_summary` 与 `frontier` 共用这一份。
        # 旧写法是 `live_state.model_dump()`（含 195 帧）再为 frontier 逐帧 dump 第二遍：
        # 两遍序列化同一个列表，是 `get_task_snapshot` 长块里除整表建模之外的另一头。
        frontier = [
            frame.model_dump(mode='json')
            for frame in list(live_state.frames or [])
        ] if live_state is not None else []
        if live_state is None:
            runtime_summary = {
                'active_node_ids': [],
                'runnable_node_ids': [],
                'waiting_node_ids': [],
                'dispatch_limits': {'execution': 0, 'inspection': 0, 'pool': 0},
                'dispatch_running': {'execution': 0, 'inspection': 0},
                'dispatch_queued': {'execution': 0, 'inspection': 0},
                'distribution': TaskDistributionState().model_dump(mode='json'),
                'frames': [],
            }
        else:
            runtime_summary = {
                **live_state.model_dump(mode='json', exclude={'frames'}),
                'frames': list(frontier),
            }
        counts = {
            # 这几个数一律走计数口，不靠整表建模：为了一个整数把全任务节点/轮次/调用
            # 建成模型，实测单次 222–443 ms（节点与轮次）到秒级（调用账本 31686 行 /
            # 75 MB），是 `recent_long_blocks` 的头名（`query_service.get_task_snapshot`）。
            # `total_model_calls` 也是界面那句"任务开始以来共 N 次调用"的出处——明细行
            # 只带最近一窗，条数不能从明细行的长度反推。
            'total_nodes': self._store.count_task_nodes(task.task_id),
            # 轮次投影已停写：保留键（旧前端可能读），恒为 0，不再查表。
            'total_rounds': 0,
            'total_model_calls': self._store.count_task_model_calls(task.task_id),
            'active_node_count': len(list(runtime_summary.get('active_node_ids') or [])),
            'runnable_node_count': len(list(runtime_summary.get('runnable_node_ids') or [])),
            'waiting_node_count': len(list(runtime_summary.get('waiting_node_ids') or [])),
        }
        # 按模型明细不在这一档算：它唯一读者是 Token 统计窗口，而窗口现在一打开就自己走
        # `get_task_token_ledger` 取。实测这一格冷页扫全任务明细行 **4447 ms**（989 行 / 71 MB，
        # 85% 是存量内联摘要），热态只要 41–105 ms——所以它只在"重启后第一次点开详情"那一下咬人。
        # 任务级总量走 `task.token_usage`（记录自带），与这一格无关。
        task_payload = task.model_dump(mode='json')
        # 详情页头部胶囊与大厅卡同口径：待命（连续节点空闲）随快照一起给出，
        # 判据与 WS 摘要/列表 item 同源（task_standby_for_display）。
        task_payload['standby'] = self._log_service.task_standby_for_display(
            task.task_id,
            status=task.status,
            is_paused=bool(task.is_paused),
            pause_requested=bool(task.pause_requested),
        )
        payload = {
            'task': task_payload,
            'summary': {
                'task_id': task.task_id,
                'status': task.status,
                'brief': task.brief_text,
                'updated_at': task.updated_at,
                **counts,
            },
            'runtime_summary': runtime_summary,
            'root_node': root_node,
            'frontier': frontier,
            'counts': counts,
            'recent_model_calls': [
                item.model_dump(mode='json')
                for item in self._recent_model_calls(task.task_id, limit=model_call_limit)
            ],
        }
        self._record_debug('query_service.get_task_snapshot', started_at=started_at, started_mono=started_mono)
        return payload

    def get_task_token_ledger(self, task_id: str, *, model_call_limit: int = 300) -> dict[str, Any] | None:
        # Token 统计窗口的「刷新」取数口。整份任务详情带的是全量账本（实盘单任务
        # 8071 行 / 6.79 MB / 6.5s），窗口打开期间的手动刷新不该重付那次传输，
        # 所以只回窗口要渲染的三样：任务级总量、按模型明细、最近若干条调用。
        task = self._store.get_task(task_id)
        if task is None:
            return None
        limit = max(1, min(int(model_call_limit or 0), 1000))
        # 冷页扫全任务明细行的那一格现在只在这条车道上跑（窗口打开/点刷新）。
        # 段名跟着成本走：它不在快照榜上，就该在这条道自己的榜上。
        with self._debug_track('query_service.get_task_token_ledger.token_rollup'):
            per_model = [
                item.model_dump(mode='json')
                for item in self._projection_token_usage_by_model(task.task_id)
            ]
        return {
            'task_id': task.task_id,
            'token_usage': task.token_usage.model_dump(mode='json'),
            'token_usage_by_model': per_model,
            'model_calls': [
                item.model_dump(mode='json')
                for item in self._recent_model_calls(task.task_id, limit=limit)
            ],
        }

    def _snapshot_root_node_detail(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        """任务快照用的根节点**瘦身投影**：标量 + 一小段轨迹尾巴，按明细行写戳复用。

        这一档的读者只有三个：浏览器打开任务（`S.rootNode` 全仓只读 `.node_id`，塞进
        `S.taskNodeDetails` 的那份又因 `detail_level != full` 必定触发重取）、工具看门狗
        每 5 s 一拍（`summarize_runtime_snapshot` 只读 node_id / status / goal / title /
        updated_at / output / final_output / failure_reason 与最后 3 条工具行）、心跳的
        停滞诊断。整份 summary 档详情对它就是纯浪费：实盘 6,956 轮的根节点那一份是
        **14.6 MB**（轨迹摘要 10.29 MB + 消息 3.8 MB），打开任务 4.3–7.8 s。
        所以这里只带标量，轨迹只带最近 `_SNAPSHOT_ROOT_TRACE_TAIL_TURNS` 轮——看门狗
        要的「最后 3 条工具行」就落在这一段里。
        """
        record = self._store.get_task_node_detail(node_id)
        if record is None:
            return None
        stamp = (
            str(getattr(record, 'updated_at', '') or ''),
            str(getattr(record, 'execution_trace_ref', '') or ''),
        )
        key = (stamp, str(node_id))
        now_mono = time.monotonic()
        cached = self._snapshot_root_detail_cache.get(task_id)
        if (
            cached is not None
            and cached[0] == key
            and (now_mono - cached[2]) < _SNAPSHOT_ROOT_DETAIL_MAX_AGE_SECONDS
        ):
            return cached[1]
        dumped = self._snapshot_root_node_projection(task_id, node_id, record)
        while len(self._snapshot_root_detail_cache) >= _SNAPSHOT_ROOT_DETAIL_CACHE_MAX_TASKS:
            self._snapshot_root_detail_cache.pop(next(iter(self._snapshot_root_detail_cache)), None)
        self._snapshot_root_detail_cache[task_id] = (key, dumped, now_mono)
        return dumped

    def _snapshot_root_node_projection(
        self,
        task_id: str,
        node_id: str,
        record: Any,
    ) -> dict[str, Any]:
        payload = dict(record.payload or {})
        node_record = self._store.get_task_node(node_id)
        if node_record is not None and str(node_record.task_id or '').strip() != task_id:
            node_record = None
        node_payload = dict(getattr(node_record, 'payload', None) or {}) if node_record is not None else {}
        runtime_node = self._store.get_node(node_id)
        if runtime_node is not None and str(runtime_node.task_id or '').strip() != task_id:
            runtime_node = None
        entries = self._node_output_entries(runtime_node)
        tail_entries = entries[-_SNAPSHOT_ROOT_TRACE_TAIL_TURNS:]
        trace_summary: dict[str, Any] = {}
        if runtime_node is not None and tail_entries:
            sliced = self._execution_trace_for_output_slice(
                task_id=task_id,
                node=runtime_node,
                entries=tail_entries,
            )
            if sliced is None:
                # 尾部直取覆盖不成立时回落整份解析再切片：宁可付一次整表读，
                # 也不能给看门狗一份空的工具行。
                sliced, _window = self._window_full_execution_trace(
                    self._resolve_execution_trace(
                        detail_record=record,
                        runtime_node=runtime_node,
                        payload=payload,
                    ),
                    window_turns=_SNAPSHOT_ROOT_TRACE_TAIL_TURNS,
                )
            trace_summary = self._sanitize_execution_trace_summary(
                build_execution_trace_summary(sliced)
            )
        output_text = str(payload.get('output_text') or record.output_text or '')
        final_output_text = str(payload.get('final_output') or record.final_output or '')
        check_result_text = str(payload.get('check_result') or record.check_result or '')
        return {
            'node_id': str(payload.get('node_id') or record.node_id),
            'task_id': str(payload.get('task_id') or record.task_id),
            'parent_node_id': payload.get('parent_node_id', node_payload.get('parent_node_id')),
            'depth': int(payload.get('depth') or node_payload.get('depth') or 0),
            'node_kind': str(payload.get('node_kind') or node_payload.get('node_kind') or 'execution'),
            'status': str(payload.get('status') or node_payload.get('status') or 'in_progress'),
            'is_paused': bool(getattr(runtime_node, 'is_paused', False) or node_payload.get('is_paused')),
            'pause_reason': str(getattr(runtime_node, 'pause_reason', '') or node_payload.get('pause_reason') or '').strip(),
            'goal': str(payload.get('goal') or ''),
            'title': str(getattr(node_record, 'title', '') or ''),
            # 刻意不是 full：前端 `taskNodeDetailNeedsRefresh` 对非 full 一律重取，
            # 选中根节点时正文走 detail_level=full 那条道。
            'detail_level': 'summary',
            'prompt_summary': str(payload.get('prompt_summary') or record.prompt_summary or ''),
            'updated_at': str(payload.get('updated_at') or record.updated_at or ''),
            'children_fingerprint': str(payload.get('children_fingerprint') or node_payload.get('children_fingerprint') or ''),
            'execution_trace_summary': trace_summary,
            'execution_trace_ref': str(payload.get('execution_trace_ref') or record.execution_trace_ref or '').strip(),
            'execution_trace_total_turns': len(entries),
            'output': self._summary_inline_text(output_text, str(payload.get('output_ref') or record.output_ref or '')),
            'output_preview': self._preview_text(output_text),
            'output_ref': str(payload.get('output_ref') or record.output_ref or ''),
            'check_result': self._summary_inline_text(check_result_text, str(payload.get('check_result_ref') or record.check_result_ref or '')),
            'check_result_preview': self._preview_text(check_result_text),
            'check_result_ref': str(payload.get('check_result_ref') or record.check_result_ref or ''),
            'final_output': self._summary_inline_text(final_output_text, str(payload.get('final_output_ref') or record.final_output_ref or '')),
            'final_output_preview': self._preview_text(final_output_text),
            'final_output_ref': str(payload.get('final_output_ref') or record.final_output_ref or ''),
            'failure_reason': str(payload.get('failure_reason') or record.failure_reason or ''),
            'latest_spawn_round_id': str(payload.get('latest_spawn_round_id') or ''),
            'token_usage': TokenUsageSummary.model_validate(payload.get('token_usage') or {}).model_dump(mode='json'),
            'token_usage_by_model': [
                ModelTokenUsageRecord.model_validate(item).model_dump(mode='json')
                for item in list(payload.get('token_usage_by_model') or [])
                if isinstance(item, dict)
            ],
        }

    def get_node_detail(
        self,
        task_id: str,
        node_id: str,
        *,
        detail_level: str = 'summary',
        ship_execution_trace_body: bool = True,
        runtime_node: NodeRecord | None = None,
    ) -> TaskNodeDetail | None:
        """`ship_execution_trace_body=False`：照旧解析（摘要与 `latest_tool_calls_full` 依它而造），
        但**不把轨迹正文外发**。任务快照走这一档。

        实盘 `task:1d9cddf9858e`：详情响应 1.82 MB 里 `root_node.execution_trace` 占
        1.42 MB，而摘要只要 85 KB；打开任务时前端不选中任何节点，`S.rootNode` 全项目
        只被读了 `.node_id`，节点面板要的正文是选中后另走 `detail_level='full'` 那条道取的。
        """
        task = self._store.get_task(task_id)
        detail_record = self._store.get_task_node_detail(node_id)
        node_record = self._store.get_task_node(node_id)
        if runtime_node is None:
            runtime_node = self._store.get_node(node_id)
        if task is None or detail_record is None or detail_record.task_id != task.task_id:
            return None
        if node_record is not None and str(node_record.task_id or '').strip() != task.task_id:
            node_record = None
        if runtime_node is not None and str(runtime_node.task_id or '').strip() != task.task_id:
            runtime_node = None
        normalized_detail_level = str(detail_level or 'summary').strip().lower()
        if normalized_detail_level not in {'summary', 'full'}:
            normalized_detail_level = 'summary'
        payload = dict(detail_record.payload or {})
        node_payload = dict(getattr(node_record, 'payload', None) or {}) if node_record is not None else {}
        # 空 ref 是在飞车道作废过的痕迹。读侧按需现算（`_resolve_execution_trace` 的
        # 兜底 / 下面的尾部直取），**不再**顺手补一次外置——补那一次要把整份轨迹重新
        # 序列化再 gzip 落盘（实盘 38.5 MB → 11.4 MB gz，约 3.4 s），是节点详情打开慢
        # 的头名。投影自愈也只在真的有待收副本时才做：它要重算 children fingerprint
        # 并把节点行再解析一遍，实盘占这条请求线程的约 20%，而正常行根本没有第二份。
        execution_trace_ref = str(payload.get('execution_trace_ref') or detail_record.execution_trace_ref or '').strip()
        if not execution_trace_ref and runtime_node is not None:
            legacy_input_text = str(
                payload.get('input_text') or getattr(detail_record, 'input_text', '') or ''
            ).strip()
            if legacy_input_text:
                refreshed = self._log_service.sync_node_read_model(
                    task.task_id,
                    node_id,
                    externalize_execution_trace=False,
                )
                if refreshed is not None:
                    detail_record = refreshed
                    payload = dict(detail_record.payload or {})
        # 摘要只服务 summary 档，以及 full 档「轨迹一轮都没有」那条兜底。full 档的摘要
        # 由 runtime_service 直接丢弃，构造它（实盘 6,956 轮 0.33 s + 一次全量 sanitize）
        # 是纯浪费，所以这里按档惰性取。
        execution_trace_summary: dict[str, Any] = {}
        if normalized_detail_level != 'full':
            execution_trace_summary = self._sanitize_execution_trace_summary(
                dict(payload.get('execution_trace_summary') or {})
                if isinstance(payload.get('execution_trace_summary'), dict)
                else {}
            )
        execution_trace = {}
        # 只有 full 档切片，其余档不带窗口读数：零值字典会被读成「切过窗口且节点 0 轮」。
        trace_window: dict[str, Any] = {}
        if normalized_detail_level == 'full':
            execution_trace, trace_window = self._full_detail_execution_trace(
                task_id=task.task_id,
                detail_record=detail_record,
                runtime_node=runtime_node,
                payload=payload,
            )
            # full 档不再对全部轮次逐步水合出参全文:工具行与 summary 档同形,
            # 保持「预览 + output_ref」由前端按 ref 回取;只有尾部几轮全文直出,
            # 且同样按 _TOOL_CALL_FULL_OUTPUT_MAX_CHARS 封顶。实盘每个工具步一次
            # artifact 读,O(全部轮次工具步) 次 IO 是多轮节点详情打开慢的另一主因。
            execution_trace = self._hydrate_execution_trace_output_texts(
                execution_trace,
                recent_turns=NODE_DETAIL_TRACE_HYDRATED_TAIL_TURNS,
                max_output_chars=_TOOL_CALL_FULL_OUTPUT_MAX_CHARS,
            )
        elif not execution_trace_summary or not self._execution_trace_summary_has_content(execution_trace_summary):
            execution_trace = self._resolve_execution_trace(
                detail_record=detail_record,
                runtime_node=runtime_node,
                payload=payload,
            )
            if execution_trace:
                execution_trace_summary = self._sanitize_execution_trace_summary(
                    build_execution_trace_summary(execution_trace)
                )
        if normalized_detail_level == 'summary' and not execution_trace:
            # 现成摘要已含工具行时此前不会解析完整轨迹;summary 档要附带
            # 「最新一批」工具调用的完整入参/状态/出参,兜底解析一次
            # (节点级低频诊断路径,成本可接受;只解析最后几步的出参,不全量水合)。
            execution_trace = self._resolve_execution_trace(
                detail_record=detail_record,
                runtime_node=runtime_node,
                payload=payload,
            )
        message_list = self._node_message_list(
            task_id=task_id,
            node_id=node_id,
            runtime_node=runtime_node,
            session_id=str(getattr(task, 'session_id', '') or '').strip(),
        )
        sent_message_list = self._node_sent_message_list(
            task_id=task_id,
            node_id=node_id,
        )
        # 两份列表都是新→旧；随包只带最近 `NODE_DETAIL_MESSAGE_WINDOW` 条，全量条数
        # 另走 `*_total`，更早的由 `/message-page` 按 notification_id 游标现取。
        message_list_total = len(message_list)
        sent_message_list_total = len(sent_message_list)
        message_list = list(message_list[:NODE_DETAIL_MESSAGE_WINDOW])
        sent_message_list = list(sent_message_list[:NODE_DETAIL_MESSAGE_WINDOW])
        # 「提交输出 / 验收结果」两区的倒序历史：只读聚合台账行 + 节点既有字段。
        submission_history, verdict_history = self._node_acceptance_history(
            task=task,
            node_id=node_id,
            node_record=node_record,
            runtime_node=runtime_node,
        )
        # 节点正文只存 `nodes.input`，明细行不再抄一份；旧行里仍有，所以按
        # payload → 平铺 → 运行节点依次取，避免同一任务内两种来源打架。
        #
        # 这里**不解析 `input_ref` 指向的 artifact**：`detail.input` 在 Python 侧只有
        # HTTP 裁剪与 `_preview_text` 两个读者，前端零引用，而实盘根节点那一份是 3.8 MB
        # ——整次 artifact 读 + gunzip + 解析只为了留下 400 字。行内那份信封摘要本来就
        # 带着 ref 与读法（`Use content_search/content_open with ref=…`），verbatim 正文
        # 由内容车道按 `input_ref` 取。需要全文的读点（`capture_retry_resume_snapshot`）
        # 照旧走 `resolve_node_input_text`，不受这里影响。
        node_input_text = str(
            payload.get('input_text') or detail_record.input_text
            or (str(runtime_node.input or '') if runtime_node is not None else '') or ''
        )
        node_input_ref = str(
            payload.get('input_ref') or detail_record.input_ref
            or (runtime_node.input_ref if runtime_node is not None else '') or ''
        )
        detail = TaskNodeDetail(
            node_id=str(payload.get('node_id') or detail_record.node_id),
            task_id=str(payload.get('task_id') or detail_record.task_id),
            parent_node_id=payload.get('parent_node_id', node_payload.get('parent_node_id')),
            depth=int(payload.get('depth') or node_payload.get('depth') or 0),
            node_kind=str(payload.get('node_kind') or node_payload.get('node_kind') or 'execution'),
            status=str(payload.get('status') or node_payload.get('status') or 'in_progress'),
            is_paused=bool(getattr(runtime_node, 'is_paused', False) or node_payload.get('is_paused')),
            pause_reason=str(getattr(runtime_node, 'pause_reason', '') or node_payload.get('pause_reason') or '').strip(),
            pause_remark=str((self._store.get_task_node_pause(node_id).remark if self._store.get_task_node_pause(node_id) is not None else '') or node_payload.get('pause_remark') or '').strip(),
            goal=str(payload.get('goal') or ''),
            detail_level=normalized_detail_level,
            prompt=str(payload.get('prompt_summary') or detail_record.prompt_summary or ''),
            prompt_summary=str(payload.get('prompt_summary') or detail_record.prompt_summary or ''),
            input=node_input_text,
            input_preview=node_input_text,
            input_ref=node_input_ref,
            actual_request_ref=str(payload.get('actual_request_ref') or ''),
            prompt_cache_key_hash=str(payload.get('prompt_cache_key_hash') or ''),
            actual_request_hash=str(payload.get('actual_request_hash') or ''),
            actual_request_message_count=int(payload.get('actual_request_message_count') or 0),
            actual_tool_schema_hash=str(payload.get('actual_tool_schema_hash') or ''),
            output=str(payload.get('output_text') or detail_record.output_text or ''),
            output_preview=str(payload.get('output_text') or detail_record.output_text or ''),
            output_ref=str(payload.get('output_ref') or detail_record.output_ref or ''),
            check_result=str(payload.get('check_result') or detail_record.check_result or ''),
            check_result_preview=str(payload.get('check_result') or detail_record.check_result or ''),
            check_result_ref=str(payload.get('check_result_ref') or detail_record.check_result_ref or ''),
            final_output=str(payload.get('final_output') or detail_record.final_output or ''),
            final_output_preview=str(payload.get('final_output') or detail_record.final_output or ''),
            final_output_ref=str(payload.get('final_output_ref') or detail_record.final_output_ref or ''),
            failure_reason=str(payload.get('failure_reason') or detail_record.failure_reason or ''),
            updated_at=str(
                payload.get('updated_at')
                or (str(runtime_node.updated_at or '') if runtime_node is not None else '')
                or node_payload.get('updated_at')
                or detail_record.updated_at
                or ''
            ),
            children_fingerprint=str(payload.get('children_fingerprint') or node_payload.get('children_fingerprint') or ''),
            execution_trace=execution_trace,
            execution_trace_summary=execution_trace_summary,
            execution_trace_ref=execution_trace_ref,
            execution_trace_total_turns=int(trace_window.get('total_turns') or 0),
            execution_trace_window=dict(trace_window),
            latest_spawn_round_id=str(payload.get('latest_spawn_round_id') or ''),
            message_list=message_list,
            message_list_total=message_list_total,
            sent_message_list=sent_message_list,
            sent_message_list_total=sent_message_list_total,
            submission_history=submission_history,
            verdict_history=verdict_history,
            direct_child_results=[
                dict(item)
                for item in list(payload.get('direct_child_results') or [])
                if isinstance(item, dict)
            ],
            spawn_review_rounds=[
                dict(item)
                for item in list(payload.get('spawn_review_rounds') or [])
                if isinstance(item, dict)
            ],
            tool_file_changes=normalize_tool_file_changes(payload.get('tool_file_changes')),
            token_usage=TokenUsageSummary.model_validate(payload.get('token_usage') or {}),
            token_usage_by_model=[
                ModelTokenUsageRecord.model_validate(item)
                for item in list(payload.get('token_usage_by_model') or [])
                if isinstance(item, dict)
            ],
        )
        if normalized_detail_level == 'summary':
            detail.input_preview = self._preview_text(detail.input)
            detail.output_preview = self._preview_text(detail.output)
            detail.check_result_preview = self._preview_text(detail.check_result)
            detail.final_output_preview = self._preview_text(detail.final_output)
            detail.input = self._summary_inline_text(detail.input, detail.input_ref)
            detail.output = self._summary_inline_text(detail.output, detail.output_ref)
            detail.check_result = self._summary_inline_text(detail.check_result, detail.check_result_ref)
            detail.final_output = self._summary_inline_text(detail.final_output, detail.final_output_ref)
        if normalized_detail_level == 'full':
            # 底部「最新思考」那一行要正文：账本里每一轮都有全文，轨迹只带读数，
            # 读侧在这里补最近一轮。摘要只在轨迹没带回合时兜底（前端优先读轨迹），
            # 所以也只在那时才构造——full 档其余情况这一份会被 runtime_service 丢掉。
            attach_latest_thinking_text(execution_trace, self._node_with_full_output(runtime_node))
            if not list(execution_trace.get('turns') or []):
                execution_trace_summary = self._sanitize_execution_trace_summary(
                    build_execution_trace_summary(execution_trace)
                )
                attach_latest_thinking_text(execution_trace_summary, self._node_with_full_output(runtime_node))
            final_output_full = self._resolve_detail_text(detail.final_output, detail.final_output_ref)
            if final_output_full:
                detail.final_output = final_output_full
                detail.execution_trace['final_output'] = final_output_full
            acceptance_result_full = self._resolve_detail_text(detail.check_result, detail.check_result_ref)
            if acceptance_result_full:
                detail.check_result = acceptance_result_full
                detail.execution_trace['acceptance_result'] = acceptance_result_full
        if normalized_detail_level == 'summary':
            latest_tool_calls_full = self._latest_tool_calls_full(
                execution_trace,
                limit=_LATEST_TOOL_CALLS_FULL_LIMIT,
                max_output_chars=_TOOL_CALL_FULL_OUTPUT_MAX_CHARS,
            )
            if latest_tool_calls_full:
                detail.execution_trace_summary = {
                    **dict(detail.execution_trace_summary or {}),
                    'latest_tool_calls_full': latest_tool_calls_full,
                }
        if not ship_execution_trace_body:
            # 摘要已带齐（含 latest_tool_calls_full），正文对这一档的读者没有用途。
            detail.execution_trace = {}
        return detail

    def get_node_trace_turns(
        self,
        task_id: str,
        node_id: str,
        *,
        before_seq: int = 0,
        limit: int = 200,
    ) -> dict[str, Any] | None:
        """full 档轮次窗口的分页口：返回 `before_seq` 之前（不含）的最多 `limit` 轮，老→新排序。

        「加载更早轮次」的取数道：full 档只随包下发最近窗口的轮次，更早的轮次在这里
        现取。轮数多时走尾部直取——只为这一页那几轮造轨迹，工具结果只取它们引用的
        那几行，不再每次把整份轨迹读回来。工具步保持「预览 + output_ref」不水合，与
        full 档窗口内的行为一致。`before_seq<=0` 退化为最新窗口（同 full 档切片口径），
        `has_more=false` 表示更早再无轮次，`next_before_seq` 是本页最老一轮的 seq。
        """
        task = self._store.get_task(task_id)
        detail_record = self._store.get_task_node_detail(node_id)
        runtime_node = self._store.get_node(node_id)
        if task is None or detail_record is None or detail_record.task_id != task.task_id:
            return None
        if runtime_node is not None and str(runtime_node.task_id or '').strip() != task.task_id:
            runtime_node = None
        payload = dict(detail_record.payload or {})
        normalized_limit = min(max(1, int(limit or 200)), _NODE_DETAIL_TRACE_PAGE_MAX_TURNS)
        anchor = int(before_seq or 0)
        entries = self._node_output_entries(runtime_node)
        total = len(entries)
        if runtime_node is not None and total > max(normalized_limit, _TAIL_READ_MIN_TURNS):
            seqs = [self._output_entry_seq(entry, index) for index, entry in enumerate(entries, start=1)]
            candidate_indexes = [
                index for index, seq in enumerate(seqs) if seq < anchor
            ] if anchor > 0 else list(range(total))
            page_indexes = candidate_indexes[-normalized_limit:]
            if page_indexes:
                start, end = page_indexes[0], page_indexes[-1] + 1
                sliced = self._execution_trace_for_output_slice(
                    task_id=task.task_id,
                    node=runtime_node,
                    entries=entries[start:end],
                )
                if sliced is not None:
                    turns = [turn for turn in list(sliced.get('turns') or []) if isinstance(turn, dict)]
                    turns.sort(key=lambda turn: int(turn.get('seq') or 0))
                    if anchor > 0:
                        turns = [turn for turn in turns if int(turn.get('seq') or 0) < anchor]
                    page = turns[-normalized_limit:]
                    return {
                        'node_id': node_id,
                        'task_id': task.task_id,
                        'total_turns': total,
                        'before_seq': anchor,
                        'limit': normalized_limit,
                        'turns': page,
                        'returned_turns': len(page),
                        'has_more': len(candidate_indexes) > len(page_indexes),
                        'next_before_seq': int(page[0].get('seq') or 0) if page else 0,
                    }
        execution_trace = self._resolve_execution_trace(
            detail_record=detail_record,
            runtime_node=runtime_node,
            payload=payload,
        )
        turns = [turn for turn in list(execution_trace.get('turns') or []) if isinstance(turn, dict)]
        turns.sort(key=lambda turn: int(turn.get('seq') or 0))
        total = len(turns)
        candidates = [turn for turn in turns if int(turn.get('seq') or 0) < anchor] if anchor > 0 else turns
        page = candidates[-normalized_limit:]
        has_more = len(candidates) > len(page)
        return {
            'node_id': node_id,
            'task_id': task.task_id,
            'total_turns': total,
            'before_seq': anchor,
            'limit': normalized_limit,
            'turns': page,
            'returned_turns': len(page),
            'has_more': has_more,
            'next_before_seq': int(page[0].get('seq') or 0) if page else 0,
        }

    def get_node_messages(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        """节点消息窄口：只回 message_list + sent_message_list，不解析轨迹、不水合出参。

        读者是前端发消息后的 settle 轮询（2.5s 一拍，最长 90s）：它只判「那条消息落账没」,
        过去重拉 full 详情意味着每拍一次全轨迹解析 + 逐步出参水合，多轮节点上把轮询
        变成最重的请求。节点归属校验与 get_node_detail 同口径。

        两份列表与详情同窗口（新→旧的前 `NODE_DETAIL_MESSAGE_WINDOW` 条）并带全量条数：
        settle 判的是刚发的那条，永远落在最新一端；更早的消息由 `/message-page` 现取，
        轮询不该每拍把 2.47 MB 的历史正文重新推一遍。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return None
        runtime_node = self._store.get_node(node_id)
        node_record = self._store.get_task_node(node_id)
        if runtime_node is None and node_record is None:
            return None
        if node_record is not None and str(node_record.task_id or '').strip() != task.task_id:
            return None
        if runtime_node is not None and str(runtime_node.task_id or '').strip() != task.task_id:
            runtime_node = None
        message_list = self._node_message_list(
            task_id=task.task_id,
            node_id=node_id,
            runtime_node=runtime_node,
            session_id=str(getattr(task, 'session_id', '') or '').strip(),
        )
        sent_message_list = self._node_sent_message_list(
            task_id=task.task_id,
            node_id=node_id,
        )
        return {
            'node_id': node_id,
            'task_id': task.task_id,
            'message_list': list(message_list[:NODE_DETAIL_MESSAGE_WINDOW]),
            'message_list_total': len(message_list),
            'sent_message_list': list(sent_message_list[:NODE_DETAIL_MESSAGE_WINDOW]),
            'sent_message_list_total': len(sent_message_list),
        }

    def get_node_tool_arguments(self, task_id: str, node_id: str, tool_call_id: str) -> dict[str, Any] | None:
        """窄口：一次工具调用的完整入参，按 tool_call_id 现取。

        摘要档的工具步只带 160 字预览（`arguments_truncated`），面板点开时走这条道。
        落账的调用读工具结果行；在飞调用还没落账，入参原文在节点 output 的模型调用行里。
        节点不存在返回 None；节点在但没有这一次调用返回 `found=False`。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return None
        runtime_node = self._store.get_node(node_id)
        node_record = self._store.get_task_node(node_id)
        if runtime_node is None and node_record is None:
            return None
        if node_record is not None and str(node_record.task_id or '').strip() != task.task_id:
            return None
        if runtime_node is not None and str(runtime_node.task_id or '').strip() != task.task_id:
            runtime_node = None
        call_id = str(tool_call_id or '').strip()
        record = self._store.get_task_node_tool_result(task.task_id, node_id, call_id) if call_id else None
        arguments_text = str(getattr(record, 'arguments_text', '') or '') if record is not None else ''
        found = record is not None
        if not arguments_text.strip() and call_id:
            for entry in self._node_output_entries(runtime_node):
                match = next(
                    (
                        call
                        for call in list(getattr(entry, 'tool_calls', None) or [])
                        if isinstance(call, dict) and str(call.get('id') or '').strip() == call_id
                    ),
                    None,
                )
                if match is None:
                    continue
                found = True
                arguments = match.get('arguments')
                arguments_text = (
                    json.dumps(arguments, ensure_ascii=False, indent=2)
                    if isinstance(arguments, (dict, list))
                    else str(arguments or '')
                )
                break
        return {
            'node_id': node_id,
            'task_id': task.task_id,
            'tool_call_id': call_id,
            'found': found,
            # 行在场但入参为空是「这次调用本来就没带参数」，不是「原文没了」。
            'arguments_text': (arguments_text.strip() or '{}') if found else '',
        }

    def get_node_spawn_review_rounds(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        """派生记录窄口：只回 `spawn_review_rounds`，不解析轨迹、不读消息台账。

        派生记录是详情响应里最大的一块（实盘 183 轮 864 KB，其中 696 KB 是展开某一条
        才用到的子节点提示词），而它在屏上只是一串折叠行。详情把它带在身上，等于每开
        一次节点都为一个默认折叠的区付全量正文的钱；走自己的窄车道后它与 error-log /
        chatbox 同批落地，不再压在主详情上。节点归属校验与 get_node_detail 同口径。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return None
        detail_record = self._store.get_task_node_detail(node_id)
        if detail_record is None or str(detail_record.task_id or '').strip() != task.task_id:
            return None
        payload = dict(detail_record.payload or {})
        rounds = [dict(item) for item in list(payload.get('spawn_review_rounds') or []) if isinstance(item, dict)]
        return {
            'node_id': node_id,
            'task_id': task.task_id,
            'spawn_review_rounds': rounds,
            'spawn_review_rounds_total': len(rounds),
        }

    def get_node_message_page(
        self,
        task_id: str,
        node_id: str,
        *,
        direction: str = 'inbox',
        before: str = '',
        limit: int = NODE_DETAIL_MESSAGE_WINDOW,
    ) -> dict[str, Any] | None:
        """「加载更多消息」的分页口：返回 `before` 之后（更旧）的最多 `limit` 条。

        两份列表都按新→旧排，`before` 是已铺开最旧一条的 `notification_id`；空游标
        退化为从头取。`has_more=false` 表示更旧再无消息，`next_before` 是本页最旧一条
        的 id（下一拍用它续翻）。按 id 游标而不是偏移翻页：轮询期间新消息会插到列表
        头部，偏移会把同一条读两遍。
        """
        normalized_direction = 'outbox' if str(direction or '').strip().lower() == 'outbox' else 'inbox'
        normalized_limit = min(max(1, int(limit or NODE_DETAIL_MESSAGE_WINDOW)), _NODE_DETAIL_MESSAGE_PAGE_MAX)
        anchor = str(before or '').strip()
        task = self._store.get_task(task_id)
        if task is None:
            return None
        runtime_node = self._store.get_node(node_id)
        node_record = self._store.get_task_node(node_id)
        if runtime_node is None and node_record is None:
            return None
        if node_record is not None and str(node_record.task_id or '').strip() != task.task_id:
            return None
        if runtime_node is not None and str(runtime_node.task_id or '').strip() != task.task_id:
            runtime_node = None
        if normalized_direction == 'outbox':
            entries = self._node_sent_message_list(task_id=task.task_id, node_id=node_id)
        else:
            entries = self._node_message_list(
                task_id=task.task_id,
                node_id=node_id,
                runtime_node=runtime_node,
                session_id=str(getattr(task, 'session_id', '') or '').strip(),
            )
        total = len(entries)
        start = 0
        if anchor:
            for index, entry in enumerate(entries):
                if str(entry.get('notification_id') or '').strip() == anchor:
                    start = index + 1
                    break
            else:
                # 游标不在这一档里（被清理或换了节点）：从列表头部重新起页，不猜位置。
                start = 0
        page = list(entries[start: start + normalized_limit])
        return {
            'node_id': node_id,
            'task_id': task.task_id,
            'direction': normalized_direction,
            'before': anchor,
            'limit': normalized_limit,
            'total': total,
            'entries': page,
            'returned': len(page),
            'has_more': (start + len(page)) < total,
            'next_before': str(page[-1].get('notification_id') or '').strip() if page else '',
        }

    def get_tree_snapshot(
        self,
        task_id: str,
        *,
        max_nodes: int | None = None,
        after_node_id: str = '',
    ) -> TaskTreeSnapshot | None:
        task = self._store.get_task(task_id)
        if task is None:
            return None
        with self._debug_track('query_service.get_tree_snapshot'):
            return self._build_tree_snapshot(
                task_id=task.task_id,
                root_node_id=task.root_node_id,
                max_nodes=max_nodes,
                after_node_id=after_node_id,
            )

    def get_tree_subtree(
        self,
        task_id: str,
        node_id: str,
        *,
        round_id: str | None = None,
    ) -> TaskTreeSnapshot | None:
        task = self._store.get_task(task_id)
        root = self._store.get_task_node(node_id)
        if task is None or root is None or str(root.task_id or '').strip() != task.task_id:
            return None
        return self._build_tree_snapshot(
            task_id=task.task_id,
            root_node_id=task.root_node_id,
            scope_root_id=str(node_id or '').strip(),
            root_round_id=str(round_id or '').strip(),
        )

    def get_tree_reconciliation(self, task_id: str) -> dict[str, Any] | None:
        task = self._store.get_task(task_id)
        if task is None:
            return None
        with self._debug_track('query_service.get_tree_reconciliation'):
            node_map, _rounds_by_parent, direct_children = self._projection_maps(task.task_id)
        nodes_by_id = {}
        for node_id, record in node_map.items():
            payload = dict(getattr(record, 'payload', {}) or {})
            is_paused = bool(getattr(record, 'is_paused', False) or payload.get('is_paused'))
            nodes_by_id[node_id] = {
                'node_id': node_id,
                'parent_node_id': str(getattr(record, 'parent_node_id', '') or '').strip() or None,
                'node_kind': str(getattr(record, 'node_kind', '') or 'execution').strip() or 'execution',
                'status': str(getattr(record, 'status', '') or 'in_progress').strip() or 'in_progress',
                'updated_at': str(getattr(record, 'updated_at', '') or '').strip(),
                'children_fingerprint': str(getattr(record, 'children_fingerprint', '') or '').strip(),
                'auxiliary_child_ids': list(direct_children.get(node_id) or []),
                'is_paused': is_paused,
                'pause_requested': bool(payload.get('pause_requested')) or is_paused,
                'pause_reason': str(getattr(record, 'pause_reason', '') or payload.get('pause_reason') or '').strip(),
            }
        projection_meta = self._store.get_task_projection_meta(task.task_id)
        return {
            'task_id': task.task_id,
            'root_node_id': str(task.root_node_id or '').strip(),
            'task_status': str(task.status or '').strip(),
            'task_updated_at': str(task.updated_at or '').strip(),
            'snapshot_version': str(getattr(projection_meta, 'version', '') or '').strip() or str(max(0, len(node_map))),
            'nodes_by_id': nodes_by_id,
        }

    def _projection_maps(self, task_id: str) -> tuple[dict[str, Any], dict[str, list[Any]], dict[str, list[str]]]:
        projection_nodes = list(self._store.list_task_nodes(task_id) or [])
        node_map = {
            str(item.node_id or '').strip(): item
            for item in projection_nodes
            if str(item.node_id or '').strip()
        }
        # 轮次投影已停写：不再读 task_node_rounds。第三个返回值保留（恒空）只为
        # 签名稳定；子节点关系一律由投影节点的 parent_node_id 直接推导。
        rounds_by_parent: dict[str, list[Any]] = {}
        direct_children: dict[str, list[str]] = {}
        for item in projection_nodes:
            parent_id = str(getattr(item, 'parent_node_id', '') or '').strip()
            node_id = str(getattr(item, 'node_id', '') or '').strip()
            if not parent_id or not node_id:
                continue
            direct_children.setdefault(parent_id, []).append(node_id)
        for parent_id, child_ids in list(direct_children.items()):
            direct_children[parent_id] = sorted(
                [child_id for child_id in child_ids if child_id in node_map],
                key=lambda child_id: (
                    str(getattr(node_map[child_id], 'sort_key', '') or ''),
                    str(child_id or ''),
                ),
            )
        return node_map, rounds_by_parent, direct_children

    def _resolve_detail_text(self, text: str, ref: str) -> str:
        normalized_ref = str(ref or '').strip()
        if normalized_ref:
            resolver = getattr(self._log_service, 'resolve_content_ref', None)
            if callable(resolver):
                resolved = str(resolver(normalized_ref) or '')
                if resolved:
                    return resolved
        return str(text or '')

    def _latest_tool_calls_full(
        self,
        execution_trace: dict[str, Any] | None,
        *,
        limit: int,
        max_output_chars: int,
    ) -> list[dict[str, Any]]:
        """summary 档附带的「最新一批」工具调用完整信息。

        取轨迹最后 limit 步(`tool_steps` 扁平列表,其按时间序且已合并 live 状态与
        完整入参)。出参只在工具结束后解析输出 ref 全文,超 max_output_chars 截断并置
        output_truncated, output_ref 始终保留供按需再取。
        """
        trace = dict(execution_trace or {}) if isinstance(execution_trace, dict) else {}
        steps = [item for item in list(trace.get('tool_steps') or []) if isinstance(item, dict)]
        normalized_limit = max(1, int(limit or _LATEST_TOOL_CALLS_FULL_LIMIT))
        recent = [item for item in steps if isinstance(item, dict)][-normalized_limit:]
        batch: list[dict[str, Any]] = []
        for step in recent:
            tool_call_id = str(step.get('tool_call_id') or '').strip()
            status = str(step.get('status') or '').strip() or 'queued'
            output_ref = str(step.get('output_ref') or '').strip()
            output_full = ''
            output_truncated = False
            if status.lower() not in {'queued', 'running'}:
                output_full = self._resolve_detail_text(
                    str(step.get('output_text') or ''),
                    output_ref,
                ).strip()
                if len(output_full) > max_output_chars:
                    output_full = f'{output_full[: max_output_chars - 3].rstrip()}...'
                    output_truncated = True
            entry: dict[str, Any] = {
                'tool_call_id': tool_call_id,
                'tool_name': str(step.get('tool_name') or '').strip() or 'tool',
                'status': status,
                'started_at': str(step.get('started_at') or '').strip(),
                'finished_at': str(step.get('finished_at') or '').strip(),
                'arguments_full': str(step.get('arguments_text') or ''),
                'output_ref': output_ref,
                'output_full': output_full,
                'output_truncated': output_truncated,
            }
            if step.get('elapsed_seconds') is not None:
                entry['elapsed_seconds'] = step.get('elapsed_seconds')
            batch.append(entry)
        return batch

    def _hydrate_execution_trace_output_texts(
        self,
        execution_trace: dict[str, Any] | None,
        *,
        recent_turns: int | None = None,
        max_output_chars: int | None = None,
    ) -> dict[str, Any]:
        """把逐轮工具步的出参从预览换成 ref 解析出的全文。

        `recent_turns` 只水合最后 N 轮（None=全部,summary 档兜底路径仍用全量语义）;
        flat `tool_steps` 不再在这里水合——窗口后的 full 档与 summary 档一致,
        工具行保持「预览 + output_ref」由前端按 ref 回取,`latest_tool_calls_full`
        自己按 ref 解析,都不依赖这里。`max_output_chars` 截断超长全文并置
        `output_truncated`,ref 始终保留,前端「继续加载」走分页车道。
        """
        trace = dict(execution_trace or {}) if isinstance(execution_trace, dict) else {}

        def _hydrate_step(step: Any) -> None:
            if not isinstance(step, dict):
                return
            hydrated = self._resolve_detail_text(
                str(step.get('output_text') or ''),
                str(step.get('output_ref') or ''),
            )
            if hydrated:
                text = hydrated
                if max_output_chars is not None and len(text) > max_output_chars:
                    text = f'{text[: max_output_chars - 3].rstrip()}...'
                    step['output_truncated'] = True
                step['output_text'] = text

        turns = [turn for turn in list(trace.get('turns') or []) if isinstance(turn, dict)]
        if recent_turns is not None:
            turns = turns[-max(0, int(recent_turns)):]
        for turn in turns:
            for step in list(turn.get('tools') or []):
                _hydrate_step(step)
        return trace

    def _window_full_execution_trace(
        self,
        execution_trace: dict[str, Any] | None,
        *,
        window_turns: int,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """full 档轨迹按整轮切片:只外发最近 `window_turns` 轮（每轮含中途文本输出与该轮工具）,
        边界永远落在轮与轮之间,不切半个回合。更早的轮次保留在 execution_trace_ref 指向的
        artifact 里,由 /trace-turns 分页口现取。

        扁平 `tool_steps` 收敛到窗口内轮次引用的 call id:前端在 turns 在场时不读扁平表,
        summary 档的 `latest_tool_calls_full` 用的是切片前的完整列表,不受影响。
        返回 (切片后轨迹, 窗口读数);窗口读数原样进 `execution_trace_window`,
        总轮数另进 `execution_trace_total_turns`（前端「轮数 N」读总数,不数窗口）。
        """
        trace = dict(execution_trace or {}) if isinstance(execution_trace, dict) else {}
        turns = [turn for turn in list(trace.get('turns') or []) if isinstance(turn, dict)]
        total = len(turns)
        limit = max(1, int(window_turns or 1))
        if total <= limit:
            return trace, {
                'total_turns': total,
                'window_turns': total,
                'truncated': False,
                'first_seq': int(turns[0].get('seq') or 0) if turns else 0,
                'last_seq': int(turns[-1].get('seq') or 0) if turns else 0,
            }
        ordered = sorted(turns, key=lambda turn: int(turn.get('seq') or 0))
        kept = ordered[-limit:]
        trace['turns'] = kept
        window_call_ids = {
            str(step.get('tool_call_id') or '').strip()
            for turn in kept
            for step in list(turn.get('tools') or [])
            if isinstance(step, dict)
        }
        flat = [step for step in list(trace.get('tool_steps') or []) if isinstance(step, dict)]
        trace['tool_steps'] = [
            step for step in flat
            if str(step.get('tool_call_id') or '').strip() in window_call_ids
        ]
        return trace, {
            'total_turns': total,
            'window_turns': len(kept),
            'truncated': True,
            'first_seq': int(kept[0].get('seq') or 0),
            'last_seq': int(kept[-1].get('seq') or 0),
        }

    @staticmethod
    def _preview_text(value: str, *, max_chars: int = 400) -> str:
        text = str(value or '').strip()
        if len(text) <= max_chars:
            return text
        return f'{text[: max_chars - 3].rstrip()}...'

    @classmethod
    def _summary_inline_text(cls, value: str, ref: str, *, max_chars: int = 160) -> str:
        text = str(value or '').strip()
        if not text:
            return ''
        if not str(ref or '').strip():
            return text
        if len(text) <= max_chars:
            return text
        return ''

    def _full_detail_execution_trace(
        self,
        *,
        task_id: str,
        detail_record: Any,
        runtime_node: NodeRecord | None,
        payload: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """full 档的窗口轨迹 + 窗口读数。

        节点轮数超过窗口时走尾部直取：只为最近那 `NODE_DETAIL_TRACE_TURN_WINDOW` 轮
        现造轨迹，工具结果只取它们引用的那几行，不再为了一个窗口把整份轨迹读回来
        （实盘 6,956 轮 / 46.7 MB artifact：读+解压+解析 0.52 s；整表重建 0.67 s）。
        轮数不超过窗口、或尾部直取校验不通过时，回落原有的整份解析再切片。
        """
        window_turns = NODE_DETAIL_TRACE_TURN_WINDOW
        entries = self._node_output_entries(runtime_node)
        if runtime_node is not None and len(entries) > max(window_turns, _TAIL_READ_MIN_TURNS):
            head, tail = entries[:-window_turns], entries[-window_turns:]
            if all(self._output_entry_seq(entry, index) > 0 for index, entry in enumerate(tail, start=1)):
                sliced = self._execution_trace_for_output_slice(
                    task_id=task_id,
                    node=runtime_node,
                    entries=tail,
                )
                if sliced is not None:
                    turns = [turn for turn in list(sliced.get('turns') or []) if isinstance(turn, dict)]
                    ordered = sorted(turns, key=lambda turn: int(turn.get('seq') or 0))
                    sliced['turns'] = ordered
                    return sliced, {
                        'total_turns': len(entries),
                        'window_turns': len(ordered),
                        'truncated': True,
                        'first_seq': int(ordered[0].get('seq') or 0) if ordered else 0,
                        'last_seq': int(ordered[-1].get('seq') or 0) if ordered else 0,
                    }
        execution_trace = self._resolve_execution_trace(
            detail_record=detail_record,
            runtime_node=runtime_node,
            payload=payload,
        )
        # 按整轮切片:响应体只带最近 NODE_DETAIL_TRACE_TURN_WINDOW 轮,更早的轮次
        # 经 /trace-turns 分页口按 execution_trace_ref 现取。切片先行,尾部全文水合只花在窗口内。
        return self._window_full_execution_trace(execution_trace, window_turns=window_turns)

    def _tool_results_for_output_slice(
        self,
        *,
        task_id: str,
        node_id: str,
        entries: list[Any],
    ) -> list[Any] | None:
        """按 output 切片取它引用的工具结果行——尾部直取，不整表读。

        行位置与调用顺序在实盘上零逆序（`order_index` 连续且单调），所以切片引用的那些行在表里
        是**一段连续区间** `[p, q]`。起点**不估**：按切片第一个已落账的 call id 做主键查拿真实
        `order_index`，再换成行偏移起页——output 历史有缺口（折叠丢段）的节点上，「窗口之前有多少
        条条目」与行数不再对齐，按条目数估偏移会落在离真实位置上万行的地方（实盘一个丢了前
        11,898 条条目的节点：估算偏移 190，真实位置 12,631）。缺行（在飞调用还没落账）让 `p`
        更靠前，运行时补写的行让它更靠后，所以减余量取一页后仍用**位置**判覆盖：

        - 起点够靠前 ⇔ 偏移已经是 0，或取回的第一行不属于切片（那一行必然在 `p` 之前）；
        - 终点够靠后 ⇔ 这一页已经取到表尾，或取回的最后一行不属于切片（必然在 `q` 之后）；
        - **命中 0 不算覆盖**：整页与切片不相交时上面两条同时成立，却分不出这一页在切片前面还是
          后面——那种情况下返回空结果集，会把切片里每一个工具步都画成在飞。

        前两条都成立且至少命中一行时，切片引用的行全部落在这一页里，缺行就是真的没有行——
        **不能**按「每个 call id 都要有一行」判覆盖，那会把在飞调用误读成没取够（实盘根节点
        7,234 次调用 / 7,233 行，就是这样把尾部直取打回整表读 0.86 s 的）。
        锚点查不到（切片开头的调用都还没落账）或覆盖不成立就把余量翻四倍重取，到上限返回 None
        由调用方回落整表读。
        """
        call_ids: list[str] = []
        for entry in entries:
            for call in list(getattr(entry, 'tool_calls', None) or []):
                call_id = str((call or {}).get('id') or '').strip() if isinstance(call, dict) else ''
                if call_id:
                    call_ids.append(call_id)
        if not call_ids:
            return []
        wanted = set(call_ids)
        total = self._store.count_task_node_tool_results(task_id, node_id)
        anchor_order_index = None
        for call_id in call_ids[:_TAIL_READ_ANCHOR_PROBES]:
            anchor_order_index = self._store.get_task_node_tool_result_order_index(task_id, node_id, call_id)
            if anchor_order_index is not None:
                break
        if anchor_order_index is None:
            return None
        anchor_offset = self._store.count_task_node_tool_results_before(task_id, node_id, anchor_order_index)
        slack = _TAIL_READ_INITIAL_SLACK
        while slack <= _TAIL_READ_MAX_SLACK:
            offset = max(0, anchor_offset - slack)
            rows = self._store.list_task_node_tool_results_range(
                task_id,
                node_id,
                offset=offset,
                limit=len(call_ids) + 2 * slack,
            )
            if not rows:
                return []
            by_id: dict[str, Any] = {}
            for row in rows:
                call_id = str(getattr(row, 'tool_call_id', '') or '').strip()
                if call_id in wanted:
                    by_id[call_id] = row
            if len(by_id) == len(wanted):
                return [by_id[call_id] for call_id in call_ids if call_id in by_id]
            if by_id:
                first_id = str(getattr(rows[0], 'tool_call_id', '') or '').strip()
                last_id = str(getattr(rows[-1], 'tool_call_id', '') or '').strip()
                start_covered = offset == 0 or first_id not in wanted
                end_covered = (offset + len(rows)) >= total or last_id not in wanted
                if start_covered and end_covered:
                    return [by_id[call_id] for call_id in call_ids if call_id in by_id]
            slack *= 4
        return None

    def _execution_trace_for_output_slice(
        self,
        *,
        task_id: str,
        node: NodeRecord,
        entries: list[Any],
    ) -> dict[str, Any] | None:
        """只为 `entries` 这几轮现造轨迹；工具结果只取它们引用的那几行。

        行位置由切片自己的锚点定（见 `_tool_results_for_output_slice`），切片在表尾还是在中段
        （分页口往前翻）都走同一条道。
        运行时补写的独立工具步不在任何一轮里，与窗口口径一致地被排除——现有
        `_window_full_execution_trace` 本来就把扁平 `tool_steps` 收敛到窗口内轮次
        引用的 call id。
        """
        rows = self._tool_results_for_output_slice(
            task_id=task_id,
            node_id=node.node_id,
            entries=entries,
        )
        if rows is None:
            return None
        frame = self._log_service.read_runtime_frame_payload(task_id, node.node_id)
        live_tool_calls = [
            dict(item)
            for item in list((frame or {}).get('tool_calls') or [])
            if isinstance(item, dict)
        ]
        return build_execution_trace(
            node.model_copy(update={'output': entries}),
            tool_results=rows,
            live_tool_calls=live_tool_calls,
        )

    @staticmethod
    def _output_entry_seq(entry: Any, fallback_index: int) -> int:
        return int(getattr(entry, 'seq', 0) or fallback_index)

    def _resolve_execution_trace(
        self,
        *,
        detail_record: Any,
        runtime_node: NodeRecord | None,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        execution_trace_ref = str(payload.get('execution_trace_ref') or getattr(detail_record, 'execution_trace_ref', '') or '').strip()
        if execution_trace_ref:
            resolver = getattr(self._log_service, 'resolve_content_ref', None)
            if callable(resolver):
                resolved = str(resolver(execution_trace_ref) or '')
                if resolved:
                    try:
                        parsed = self._parse_execution_trace_text(resolved)
                    except Exception:
                        parsed = {}
                    if parsed:
                        return parsed
        if runtime_node is not None:
            return self._execution_trace(runtime_node)
        return dict(payload.get('execution_trace') or {}) if isinstance(payload.get('execution_trace'), dict) else {}

    @staticmethod
    def _parse_execution_trace_text(value: str) -> dict[str, Any]:
        try:
            parsed = json.loads(str(value or ''))
        except Exception:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}

    @staticmethod
    def _sanitize_execution_trace_summary(summary: dict[str, Any] | None) -> dict[str, Any]:
        payload = summary if isinstance(summary, dict) else {}
        turns_payload: list[dict[str, Any]] = []
        for turn in list(payload.get('turns') or []):
            if not isinstance(turn, dict):
                continue
            compact_tools = [
                compact_step
                for compact_step in (
                    TaskQueryService._compact_execution_trace_tool_call(step)
                    for step in list(turn.get('tools') or [])
                )
                if compact_step is not None
            ]
            turns_payload.append(
                {
                    'seq': int(turn.get('seq') or 0),
                    'text': str(turn.get('text') or ''),
                    'text_ref': str(turn.get('text_ref') or ''),
                    'created_at': str(turn.get('created_at') or ''),
                    'status': str(turn.get('status') or ''),
                    'thinking': thinking_reading_for_display(turn.get('thinking')),
                    'tools': compact_tools,
                }
            )
        tool_steps_payload = [
            compact_step
            for compact_step in (
                TaskQueryService._compact_execution_trace_tool_call(step)
                for step in list(payload.get('tool_steps') or [])
            )
            if compact_step is not None
        ]
        return {'turns': turns_payload, 'tool_steps': tool_steps_payload}

    @staticmethod
    def _execution_trace_summary_has_content(summary: dict[str, Any] | None) -> bool:
        payload = summary if isinstance(summary, dict) else {}
        for turn in list(payload.get('turns') or []):
            if not isinstance(turn, dict):
                continue
            if list(turn.get('tools') or []) or str(turn.get('text') or '').strip():
                return True
        return bool(list(payload.get('tool_steps') or []))

    @staticmethod
    def _compact_execution_trace_tool_call(step: Any) -> dict[str, Any] | None:
        """工具步 → 显示档（`arguments_text` / `output_text`）。

        入站有两种档：写侧存的 `*_preview`（已按 160 字截过，幂等）与整份轨迹的
        `*_text`（原文）。这里只做**改名与取值**，不再二次截断——二次截断会把存量
        摘要里的 160 字参数砍成 24 字。只认 `arguments_text` 而漏掉 `arguments_preview`
        会让存量摘要的参数整列变空（实盘 node:8e2382a036e3 的 425 条工具行 0 条有参数）。
        """
        if not isinstance(step, dict):
            return None
        output_ref = str(step.get('output_ref') or '').strip()
        preview_text = str(step.get('output_preview') or step.get('output_preview_text') or '').strip()
        output_text = preview_text
        if not output_text and not output_ref:
            output_text = str(step.get('output_text') or '').strip()
        elif not output_text and output_ref:
            output_text = 'output captured in ref'
        contract_delivery = str(step.get(CONTRACT_DELIVERY_FIELD) or '').strip()
        return {
            'tool_call_id': str(step.get('tool_call_id') or '').strip(),
            'tool_name': str(step.get('tool_name') or '').strip() or 'tool',
            'arguments_text': str(step.get('arguments_text') or step.get('arguments_preview') or ''),
            **({'arguments_truncated': True} if step.get('arguments_truncated') is True else {}),
            'output_text': output_text,
            'output_ref': output_ref,
            'status': str(step.get('status') or '').strip(),
            'started_at': str(step.get('started_at') or ''),
            'finished_at': str(step.get('finished_at') or ''),
            'elapsed_seconds': step.get('elapsed_seconds'),
            **({CONTRACT_DELIVERY_FIELD: contract_delivery} if contract_delivery else {}),
            'recovery_decision': str(step.get('recovery_decision') or '').strip(),
            'related_tool_call_ids': [
                str(item or '').strip()
                for item in list(step.get('related_tool_call_ids') or [])
                if str(item or '').strip()
            ],
            'attempted_tools': [
                str(item or '').strip()
                for item in list(step.get('attempted_tools') or [])
                if str(item or '').strip()
            ],
            'evidence': [dict(item) for item in list(step.get('evidence') or []) if isinstance(item, dict)],
            'lost_result_summary': str(step.get('lost_result_summary') or '').strip(),
            'kind': str(step.get('kind') or '').strip(),
        }

    def _projection_auxiliary_child_ids(
        self,
        parent_node_id: str,
        *,
        node_map: dict[str, Any],
        rounds_by_parent: dict[str, list[Any]],
        direct_children: dict[str, list[str]],
    ) -> list[str]:
        # 轮次分组下线后，“辅助子节点”就是全部直接子节点（保持原有排序）。
        _ = rounds_by_parent
        return [
            child_id
            for child_id in list(direct_children.get(str(parent_node_id or '').strip(), []) or [])
            if child_id in node_map
        ]

    def _projection_visible_child_ids(
        self,
        parent_node_id: str,
        *,
        node_map: dict[str, Any],
        rounds_by_parent: dict[str, list[Any]],
        direct_children: dict[str, list[str]],
        round_override: str = '',
    ) -> list[str]:
        # 子节点平铺：全部直接子节点都可见，轮次选择参数只为旧调用签名保留。
        _ = (rounds_by_parent, round_override)
        return self._projection_auxiliary_child_ids(
            parent_node_id,
            node_map=node_map,
            rounds_by_parent={},
            direct_children=direct_children,
        )

    def _snapshot_node_from_projection(
        self,
        record: Any,
        *,
        node_map: dict[str, Any],
        rounds_by_parent: dict[str, list[Any]],
        direct_children: dict[str, list[str]],
        pending_root_counts: dict[str, int | None] | None = None,
        delivered_child_counts: dict[str, int],
    ) -> TaskTreeSnapshotNode:
        node_id = str(getattr(record, 'node_id', '') or '').strip()
        # 轮次投影已停写：快照不再携带 rounds，子节点全部平铺在 auxiliary_child_ids。
        auxiliary_child_ids = self._projection_auxiliary_child_ids(
            node_id,
            node_map=node_map,
            rounds_by_parent=rounds_by_parent,
            direct_children=direct_children,
        )
        payload = dict(getattr(record, 'payload', {}) or {})
        node_kind = str(getattr(record, 'node_kind', '') or 'execution').strip() or 'execution'
        status = str(getattr(record, 'status', '') or 'in_progress').strip() or 'in_progress'
        # 窄读路径：暂停/握手状态均落在投影列（写入时同步），快照构建不再为每个
        # 节点全量读 nodes.payload（单节点 payload 可达数 MB，逐节点读是大任务
        # tree-snapshot 超时的根因之一）。只保留一处兜底：旧投影行缺
        # acceptance_handshake_state 时从运行时元数据补握手状态。
        is_paused = bool(getattr(record, 'is_paused', False) or payload.get('is_paused'))
        # 暂停请求与落地分开读：只发 is_paused 会让"已提交、待生效"的窗口在整树
        # 加载时读成在跑，浏览器只能等下一次 patch 才纠正。
        pause_requested = bool(payload.get('pause_requested')) or is_paused
        pause_reason = str(getattr(record, 'pause_reason', '') or payload.get('pause_reason') or '').strip()
        pause_row = self._store.get_task_node_pause(node_id)
        pause_remark = str(getattr(pause_row, 'remark', '') or payload.get('pause_remark') or '').strip()
        handshake_state = str(payload.get('acceptance_handshake_state') or '').strip()
        if not handshake_state:
            runtime_node = self._store.get_node(node_id)
            metadata = dict(runtime_node.metadata or {}) if runtime_node is not None and isinstance(runtime_node.metadata, dict) else {}
            acceptance_handshake = normalize_acceptance_handshake(metadata.get(ACCEPTANCE_HANDSHAKE_KEY))
            handshake_state = str(acceptance_handshake.get('state') or '').strip()
        parent_visible = True
        if str(getattr(record, 'parent_node_id', '') or '').strip():
            if node_kind in {'execution', 'acceptance'} and status in {'success', 'failed'}:
                parent_visible = False
            elif node_kind == 'execution' and handshake_state in {
                ACCEPTANCE_STATE_WAITING_ACCEPTANCE,
            }:
                parent_visible = False
        return TaskTreeSnapshotNode(
            node_id=node_id,
            parent_node_id=str(getattr(record, 'parent_node_id', '') or '').strip() or None,
            node_kind=node_kind,
            status=status,
            is_paused=is_paused,
            pause_requested=pause_requested,
            pause_reason=pause_reason,
            pause_remark=pause_remark,
            title=str(getattr(record, 'title', '') or node_id).strip() or node_id,
            updated_at=str(getattr(record, 'updated_at', '') or '').strip(),
            children_fingerprint=str(getattr(record, 'children_fingerprint', '') or '').strip(),
            default_round_id='',
            rounds=[],
            auxiliary_child_ids=auxiliary_child_ids,
            pending_notice_count=self._node_pending_notice_count(
                node_id=node_id,
                pending_root_count=(
                    (pending_root_counts or {}).get(node_id)
                    if payload.get('pending_append_notice_count') is None
                    else payload.get('pending_append_notice_count')
                ),
                delivered_child_counts=delivered_child_counts,
            ),
            parent_visible=parent_visible,
            acceptance_handshake_state=handshake_state,
            continuous=bool(payload.get('continuous')),
            wait_external=bool(payload.get('wait_external')),
        )

    def _build_tree_snapshot(
        self,
        *,
        task_id: str,
        root_node_id: str,
        scope_root_id: str = '',
        root_round_id: str = '',
        max_nodes: int | None = None,
        after_node_id: str = '',
    ) -> TaskTreeSnapshot:
        with self._debug_track('query_service.build_tree_snapshot.projection_maps'):
            node_map, rounds_by_parent, direct_children = self._projection_maps(task_id)
        effective_max_nodes = max(1, int(max_nodes)) if max_nodes is not None else None
        included_ids: set[str]
        next_after_node_id = ''
        truncated = False
        total_node_count: int | None = None
        normalized_scope_root_id = str(scope_root_id or '').strip()
        if normalized_scope_root_id:
            # 子树范围（懒加载分支修正）：沿用 BFS 可见子节点语义，不分块。
            included_ids = set()
            queue: list[tuple[str, str]] = [(normalized_scope_root_id, str(root_round_id or '').strip())]
            while queue:
                current_id, round_override = queue.pop(0)
                if current_id in included_ids:
                    continue
                if current_id not in node_map:
                    continue
                included_ids.add(current_id)
                for child_id in self._projection_visible_child_ids(
                    current_id,
                    node_map=node_map,
                    rounds_by_parent=rounds_by_parent,
                    direct_children=direct_children,
                    round_override=round_override,
                ):
                    if child_id not in included_ids:
                        queue.append((child_id, ''))
        elif effective_max_nodes is not None:
            # 整树分块：全部节点按稳定排序（sort_key, node_id）切片，游标续传。
            # 相比按可见性 BFS 分块，排序切片保证各块的并集与"无分块全量快照"
            # 完全一致（含仅经非默认轮次可见的节点），且各块之间无重复。
            ordered_ids = sorted(
                node_map.keys(),
                key=lambda node_id: (
                    str(getattr(node_map[node_id], 'sort_key', '') or ''),
                    str(node_id),
                ),
            )
            total_node_count = len(ordered_ids)
            start_index = 0
            normalized_after = str(after_node_id or '').strip()
            if normalized_after:
                try:
                    start_index = ordered_ids.index(normalized_after) + 1
                except ValueError:
                    # 游标节点已不存在（任务树中途收缩）：从头重发，合并按 id 幂等，
                    # 不会丢节点。
                    start_index = 0
            chunk_ids = ordered_ids[start_index:start_index + effective_max_nodes]
            included_ids = set(chunk_ids)
            truncated = start_index + len(chunk_ids) < len(ordered_ids)
            if truncated and chunk_ids:
                next_after_node_id = str(chunk_ids[-1])
        else:
            included_ids = set(node_map.keys())
        # pending_notice_count 的元数据部分来自投影（pending_append_notice_count，
        # 写入时同步）。旧投影行还没有该字段：批量补读一次运行时节点元数据，
        # 避免逐节点 get_node（单节点 payload 可达数 MB，是大任务 tree-snapshot
        # 超时的根因之一）；新投影行不需要任何 nodes 表读取。
        missing_pending_ids = [
            node_id
            for node_id in sorted(included_ids)
            if node_id in node_map
            and not isinstance(dict(getattr(node_map[node_id], 'payload', {}) or {}).get('pending_append_notice_count'), int)
        ]
        pending_root_counts: dict[str, int | None] = {}
        if missing_pending_ids:
            runtime_by_id: dict[str, NodeRecord] = {}
            for node in self._store.iter_nodes(task_id):
                normalized_node_id = str(getattr(node, 'node_id', '') or '').strip()
                if normalized_node_id and normalized_node_id in missing_pending_ids:
                    runtime_by_id[normalized_node_id] = node
            for node_id in missing_pending_ids:
                runtime_node = runtime_by_id.get(node_id)
                if runtime_node is None:
                    pending_root_counts[node_id] = None
                    continue
                metadata = dict(runtime_node.metadata or {}) if isinstance(runtime_node.metadata, dict) else {}
                pending_root_counts[node_id] = len(normalize_pending_append_notice_records(metadata.get(PENDING_APPEND_NOTICE_RECORDS_KEY)))
        # 只物化本响应包含的节点。旧实现先物化整树再过滤，每个节点都带多次额外
        # 存储查询，是大树 tree-snapshot 超时的根因之一。
        with self._debug_track('query_service.build_tree_snapshot.node_materialization'):
            delivered_child_counts = self._delivered_notice_counts_by_node(task_id)
            snapshot_nodes = {
                node_id: self._snapshot_node_from_projection(
                    node_map[node_id],
                    node_map=node_map,
                    rounds_by_parent=rounds_by_parent,
                    direct_children=direct_children,
                    pending_root_counts=pending_root_counts,
                    delivered_child_counts=delivered_child_counts,
                )
                for node_id in included_ids
                if node_id in node_map
            }
        # distribution epoch 已删除：runtime_meta.distribution 恒为空，不再读取；
        # 快照节点的 distribution_status 保持空串（字段仅为旧客户端保留）。
        projection_meta = self._store.get_task_projection_meta(task_id)
        snapshot_version = str(getattr(projection_meta, 'version', '') or '').strip() or str(
            max(0, len(node_map))
        )
        return TaskTreeSnapshot(
            task_id=task_id,
            root_node_id=normalized_scope_root_id or str(root_node_id or '').strip(),
            generated_at=datetime.now().astimezone().isoformat(timespec='seconds'),
            snapshot_version=snapshot_version,
            nodes_by_id={node_id: snapshot_nodes[node_id] for node_id in included_ids if node_id in snapshot_nodes},
            truncated=truncated,
            total_node_count=total_node_count,
            next_after_node_id=next_after_node_id,
        )

    @contextmanager
    def _debug_track(self, section: str) -> Iterator[None]:
        started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        started_mono = time.perf_counter()
        try:
            yield
        finally:
            self._record_debug(section, started_at=started_at, started_mono=started_mono)

    def _record_debug(self, section: str, *, started_at: str, started_mono: float) -> None:
        recorder = self._debug_recorder
        if recorder is None or not hasattr(recorder, 'record'):
            return
        try:
            recorder.record(
                section=section,
                elapsed_ms=(time.perf_counter() - started_mono) * 1000.0,
                started_at=started_at,
            )
        except Exception:
            return

    @staticmethod
    def _model_call_record(event: dict[str, Any]) -> TaskModelCallRecord:
        payload = dict(event.get('payload') or {})
        return TaskModelCallRecord(
            call_index=int(payload.get('call_index') or 0),
            node_id=str(event.get('node_id') or payload.get('node_id') or '').strip(),
            created_at=str(event.get('created_at') or ''),
            call_kind=str(payload.get('call_kind') or '').strip(),
            prepared_message_count=int(payload.get('prepared_message_count') or 0),
            prepared_message_chars=int(payload.get('prepared_message_chars') or 0),
            response_tool_call_count=int(payload.get('response_tool_call_count') or 0),
            delta_usage=TokenUsageSummary.model_validate(payload.get('delta_usage') or {}),
            delta_usage_by_model=[
                ModelTokenUsageRecord.model_validate(item)
                for item in list(payload.get('delta_usage_by_model') or [])
                if isinstance(item, dict)
            ],
            duration_ms=_optional_int(payload.get('duration_ms')),
            first_token_ms=_optional_int(payload.get('first_token_ms')),
            thinking_tokens=_optional_int(payload.get('thinking_tokens')),
            stream_incomplete=bool(payload.get('stream_incomplete') or False),
            # 缺键（本次改造之前的历史行）落哨兵而不是落 0：-1 读得出"这一跳没有租约"，
            # 0 会被读成"服务的是档位 0"。
            route_admission_group=str(payload.get('route_admission_group') or '').strip(),
            route_admission_index=int(payload.get('route_admission_index', -1)),
            route_served_group=str(payload.get('route_served_group') or '').strip(),
            route_served_index=int(payload.get('route_served_index', -1)),
            route_escalation_count=int(payload.get('route_escalation_count') or 0),
            route_escalation_reason=str(payload.get('route_escalation_reason') or '').strip(),
            route_throttle_dimensions=str(payload.get('route_throttle_dimensions') or '').strip(),
        )

    def _recent_model_calls(self, task_id: str, *, limit: int | None = 50) -> list[TaskModelCallRecord]:
        """最近若干条逐次调用。`limit=None` 按 `_TASK_SNAPSHOT_MODEL_CALL_ROWS` 收口，
        不等于"整任务账本"——账本随调用数线性增长（实盘单任务 31686 行 / 75 MB），
        读口一旦不带 LIMIT 就是每次详情一跳的秒级块。`0` 才是"不取"。
        """
        records: list[TaskModelCallRecord] = []
        if limit is not None and int(limit) <= 0:
            return records
        rows = max(1, int(limit)) if limit is not None else _TASK_SNAPSHOT_MODEL_CALL_ROWS
        for event in list(self._store.list_task_model_calls(task_id, limit=rows) or []):
            records.append(self._model_call_record(event))
        return records[-rows:]

    def get_task_model_call_page(
        self,
        task_id: str,
        *,
        page: int = 1,
        size: int = 100,
        anchor_seq: int | None = None,
    ) -> dict[str, Any] | None:
        """逐次调用明细的按页取数口：只回一页，**不回按模型 rollup**。

        翻页要的是"点了才取那一页"，而 `token_usage_by_model` 那份聚合与明细行无关
        （它读 `task_node_details`，实盘 1,227 行 / 14.33 MB，实测一跳 80–160 ms），
        带上它就把每页 8 ms 的窄口变成 150 ms。

        `anchor_seq` 是进入翻页态那一刻的账本尾部 seq：计数与偏移都在它之下发生，所以
        页数不会随新到达的调用往后漂（实盘活跃窗口 2.9 行/分 ⇒ 一整页 34 分钟漂完）。
        """
        normalized = str(task_id or '').strip()
        if self._store.get_task(normalized) is None:
            return None
        size = max(1, min(int(size or 0), _TASK_MODEL_CALL_PAGE_MAX_SIZE))
        anchor = int(anchor_seq or 0)
        if anchor <= 0:
            anchor = self._store.get_task_model_call_max_seq(normalized)
        if anchor <= 0:
            return {
                'task_id': normalized,
                'page': 1,
                'size': size,
                'anchor_seq': 0,
                'total_calls': 0,
                'total_pages': 1,
                'model_calls': [],
            }
        total = self._store.count_task_model_calls(normalized, max_seq=anchor)
        total_pages = max(1, (total + size - 1) // size)
        current = min(max(1, int(page or 1)), total_pages)
        events = list(
            self._store.list_task_model_calls(
                normalized,
                limit=size,
                offset=(current - 1) * size,
                max_seq=anchor,
            ) or []
        )
        return {
            'task_id': normalized,
            'page': current,
            'size': size,
            'anchor_seq': anchor,
            'total_calls': total,
            'total_pages': total_pages,
            'model_calls': [self._model_call_record(event).model_dump(mode='json') for event in events],
        }


    def _projection_token_usage_by_model(self, task_id: str) -> list[ModelTokenUsageRecord]:
        """按模型 token 明细，按节点写戳记忆化。

        每次都从 `task_node_details` 重聚合一次实测要 200–400 ms（在跑任务 938 行 /
        61.07 MB 全部用 JSON1 解析），而快照是常被反复读的那一侧：同一个节点写戳下重算
        出来的东西逐字节相同。键用 `(MAX(nodes.updated_at), COUNT(*))` 两个平铺列——
        所有会改到 `token_usage_by_model` 的写点都同时推进节点 `updated_at`。
        """
        normalized_task_id = str(task_id or '').strip()
        if not normalized_task_id:
            return []
        fingerprint = self._store.read_task_node_write_fingerprint(normalized_task_id)
        cached = self._token_rollup_cache.get(normalized_task_id)
        if (
            cached is not None
            and cached[0] == fingerprint
            and (time.monotonic() - cached[2]) < _TASK_TOKEN_ROLLUP_MAX_AGE_SECONDS
        ):
            return cached[1]
        items = self._compute_projection_token_usage_by_model(normalized_task_id)
        while len(self._token_rollup_cache) >= _TASK_TOKEN_ROLLUP_CACHE_MAX_TASKS:
            self._token_rollup_cache.pop(next(iter(self._token_rollup_cache)), None)
        self._token_rollup_cache[normalized_task_id] = (fingerprint, items, time.monotonic())
        return items

    def _compute_projection_token_usage_by_model(self, task_id: str) -> list[ModelTokenUsageRecord]:
        aggregates: dict[tuple[str, str, str], dict[str, Any]] = {}
        for usage_items in list(self._store.list_task_node_token_usage_payloads(task_id) or []):
            for item in usage_items:
                if not isinstance(item, dict):
                    continue
                model_usage = ModelTokenUsageRecord.model_validate(item)
                key = (
                    str(model_usage.model_key or '').strip(),
                    str(model_usage.provider_id or '').strip(),
                    str(model_usage.provider_model or '').strip(),
                )
                bucket = aggregates.setdefault(
                    key,
                    {
                        'model_key': key[0],
                        'provider_id': key[1],
                        'provider_model': key[2],
                        'tracked': False,
                        'input_tokens': 0,
                        'output_tokens': 0,
                        'cache_hit_tokens': 0,
                        'call_count': 0,
                        'calls_with_usage': 0,
                        'calls_without_usage': 0,
                        'is_partial': False,
                    },
                )
                bucket['tracked'] = bool(bucket['tracked']) or bool(model_usage.tracked)
                bucket['input_tokens'] += int(model_usage.input_tokens or 0)
                bucket['output_tokens'] += int(model_usage.output_tokens or 0)
                bucket['cache_hit_tokens'] += int(model_usage.cache_hit_tokens or 0)
                bucket['call_count'] += int(model_usage.call_count or 0)
                bucket['calls_with_usage'] += int(model_usage.calls_with_usage or 0)
                bucket['calls_without_usage'] += int(model_usage.calls_without_usage or 0)
                bucket['is_partial'] = bool(bucket['is_partial']) or bool(model_usage.is_partial)
        items = [ModelTokenUsageRecord.model_validate(item) for item in aggregates.values()]
        items.sort(
            key=lambda item: (
                -(int(item.input_tokens or 0) + int(item.output_tokens or 0)),
                str(item.model_key or ''),
                str(item.provider_model or ''),
            )
        )
        return items

    def _projection_live_state(self, task_id: str) -> TaskLiveState | None:
        heads = list(self._store.list_task_runtime_frame_heads(task_id) or [])
        runtime_meta = self._log_service.read_task_runtime_meta(task_id) or {}
        dispatch_limits = self._sanitize_dispatch_counters(runtime_meta.get('dispatch_limits'))
        # 与 log_service._runtime_summary_from_state 同一口径：池位数单独一份。
        dispatch_pool = int(dispatch_limits.pop('pool', 0) or 0)
        dispatch_running = self._sanitize_dispatch_counters(runtime_meta.get('dispatch_running'))
        dispatch_queued = self._sanitize_dispatch_counters(runtime_meta.get('dispatch_queued'))
        # epoch 下线后 runtime_meta.distribution 恒为空：不读，直接给空结构保持响应形状。
        distribution = TaskDistributionState()
        if not heads:
            self._live_frame_cache.pop(task_id, None)
            if any(dispatch_limits.values()) or any(dispatch_running.values()) or any(dispatch_queued.values()):
                return TaskLiveState(
                    active_node_ids=[],
                    runnable_node_ids=[],
                    waiting_node_ids=[],
                    dispatch_limits=dispatch_limits,
                    dispatch_running=dispatch_running,
                    dispatch_queued=dispatch_queued,
                    dispatch_pool=dispatch_pool,
                    frames=[],
                    distribution=distribution,
                )
            if distribution.active_epoch_id or distribution.state or distribution.frontier_node_ids or distribution.pending_mailbox_count or distribution.queued_epoch_count:
                return TaskLiveState(
                    active_node_ids=[],
                    runnable_node_ids=[],
                    waiting_node_ids=[],
                    dispatch_limits=dispatch_limits,
                    dispatch_running=dispatch_running,
                    dispatch_queued=dispatch_queued,
                    dispatch_pool=dispatch_pool,
                    frames=[],
                    distribution=distribution,
                )
            return None
        cache = self._live_frame_cache_for(task_id)
        live_frames: list[TaskLiveFrame] = []
        active_node_ids: list[str] = []
        runnable_node_ids: list[str] = []
        waiting_node_ids: list[str] = []
        live_node_ids: set[str] = set()
        for head in heads:
            node_id = str(head['node_id'] or '').strip()
            if not node_id:
                continue
            live_node_ids.add(node_id)
            if bool(head['active']):
                active_node_ids.append(node_id)
            if bool(head['runnable']):
                runnable_node_ids.append(node_id)
            if bool(head['waiting']):
                waiting_node_ids.append(node_id)
            frame = self._live_frame_from_head(task_id, head, cache)
            if frame is None:
                continue
            live_frames.append(frame)
        for gone_node_id in [key for key in cache if key not in live_node_ids]:
            cache.pop(gone_node_id, None)
        return TaskLiveState(
            active_node_ids=sorted(active_node_ids),
            runnable_node_ids=sorted(runnable_node_ids),
            waiting_node_ids=sorted(waiting_node_ids),
            dispatch_limits=dispatch_limits,
            dispatch_running=dispatch_running,
            dispatch_queued=dispatch_queued,
            dispatch_pool=dispatch_pool,
            frames=live_frames,
            distribution=distribution,
        )

    def _live_frame_cache_for(self, task_id: str) -> dict[str, tuple[str, TaskLiveFrame]]:
        cache = self._live_frame_cache.get(task_id)
        if cache is not None:
            return cache
        while len(self._live_frame_cache) >= _LIVE_FRAME_CACHE_MAX_TASKS:
            self._live_frame_cache.pop(next(iter(self._live_frame_cache)), None)
        cache = {}
        self._live_frame_cache[task_id] = cache
        return cache

    def _live_frame_from_head(
        self,
        task_id: str,
        head: Any,
        cache: dict[str, tuple[str, TaskLiveFrame]],
    ) -> TaskLiveFrame | None:
        """帧头列 + `payload_digest` 决定要不要回表把这一帧正文建成模型。

        实盘一个任务 196 帧合计 8.7 MB，逐帧建模在负载窗口占 worker 的 10.3%
        （`get_task_snapshot → _projection_live_state → list_task_runtime_frames`），
        而一次快照之间通常只有一两个节点的正文真的变了。判据用 digest 不用
        `updated_at`（秒级粒度会把同秒的两次写入读成没变）；digest 为空（迁移前的行）
        一律按没缓存处理。
        """
        node_id = str(head['node_id'] or '').strip()
        depth = int(head['depth'] or 0)
        node_kind = str(head['node_kind'] or 'execution')
        phase = str(head['phase'] or '')
        stale = frame_is_stale(str(head['updated_at'] or ''))
        digest = str(head['payload_digest'] or '').strip()
        cached = cache.get(node_id)
        frame = cached[1] if cached is not None and digest and cached[0] == digest else None
        if frame is None:
            record = self._store.get_task_runtime_frame(task_id, node_id)
            if record is None:
                return None
            payload = dict(record.payload or {})
            frame = TaskLiveFrame(
                node_id=node_id,
                depth=depth,
                node_kind=node_kind,
                phase=phase,
                stale=stale,
                await_marker=str(payload.get('await_marker') or ''),
                await_started_at=str(payload.get('await_started_at') or ''),
                # 重试态过同一个白名单：直接展开原始 dict 会把未列出的字段带进快照。
                model_retry_status=self._log_service._sanitize_model_retry_status(
                    payload.get('model_retry_status')
                ),
                tool_calls=[
                    TaskLiveToolCall(
                        tool_call_id=str(item.get('tool_call_id') or ''),
                        tool_name=str(item.get('tool_name') or ''),
                        status=str(item.get('status') or 'queued'),
                        started_at=str(item.get('started_at') or ''),
                        finished_at=str(item.get('finished_at') or ''),
                        elapsed_seconds=self._coerce_elapsed_seconds(item.get('elapsed_seconds')),
                    )
                    for item in list(payload.get('tool_calls') or [])
                    if isinstance(item, dict)
                ],
                child_pipelines=[
                    TaskLiveChildPipeline(
                        index=int(item.get('index') or 0),
                        goal=str(item.get('goal') or ''),
                        status=str(item.get('status') or 'queued'),
                        child_node_id=str(item.get('child_node_id') or ''),
                        acceptance_node_id=str(item.get('acceptance_node_id') or ''),
                        check_status=str(item.get('check_status') or ''),
                        started_at=str(item.get('started_at') or ''),
                        finished_at=str(item.get('finished_at') or ''),
                    )
                    for item in list(payload.get('child_pipelines') or [])
                    if isinstance(item, dict)
                ],
            )
            if digest:
                cache[node_id] = (digest, frame)
            return frame
        # 抬头派生的四个字段每拍重算后覆盖：写进缓存会把一帧的"过期"时刻与抬头
        # 冻结在第一次读取那一刻。
        return frame.model_copy(update={
            'depth': depth,
            'node_kind': node_kind,
            'phase': phase,
            'stale': stale,
        })

    @staticmethod
    def _sanitize_dispatch_counters(payload: Any) -> dict[str, int]:
        counters = dict(payload or {}) if isinstance(payload, dict) else {}
        sanitized = {
            'execution': max(0, int(counters.get('execution') or 0)),
            'inspection': max(0, int(counters.get('inspection') or 0)),
        }
        # 与 log_service 同一口径：共享池位数不能被这道清洗吃掉。
        if 'pool' in counters:
            sanitized['pool'] = max(0, int(counters.get('pool') or 0))
        return sanitized

    @staticmethod
    def _parse_iso_utc(value: Any) -> datetime | None:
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

    @classmethod
    def _elapsed_minutes(cls, iso_value: Any, *, now: datetime | None = None) -> float | None:
        started = cls._parse_iso_utc(iso_value)
        if started is None:
            return None
        current = now or datetime.now(timezone.utc)
        return max(0.0, (current - started).total_seconds() / 60.0)

    @classmethod
    def _elapsed_display(cls, iso_value: Any, *, now: datetime | None = None) -> str:
        minutes = cls._elapsed_minutes(iso_value, now=now)
        if minutes is None:
            return ''
        if minutes < 1:
            return '刚刚'
        if minutes < 60:
            return f'{int(minutes)} 分钟前'
        if minutes < 60 * 24:
            return f'{int(minutes // 60)} 小时 {int(minutes % 60)} 分钟前'
        return f'{int(minutes // (60 * 24))} 天前'

    def _node_activity_labels(self, task_id: str, *, now: datetime | None = None) -> dict[str, str]:
        """node_id -> 活性标注(只读推算,不写任何状态)。

        「运行中」只授予新鲜的 active 帧;陈旧 active 帧降级为「疑似中断」,
        避免把没有真实执行活动的节点表述成正在运行。"""
        labels: dict[str, str] = {}
        for record in list(self._store.list_task_runtime_frames(task_id) or []):
            node_id = str(record.node_id or '').strip()
            if not node_id:
                continue
            age_minutes = self._elapsed_minutes(record.updated_at, now=now)
            if bool(record.active):
                if age_minutes is not None and age_minutes >= STALE_FRAME_MINUTES:
                    labels[node_id] = f'疑似中断(活跃帧{int(age_minutes)}分钟未更新)'
                else:
                    labels[node_id] = '运行中'
            elif bool(record.runnable):
                labels[node_id] = '排队待运行'
            elif bool(record.waiting):
                labels[node_id] = '等待中'
            else:
                labels[node_id] = '无活跃调度'
        return labels

    def _waiting_node_output_line(self, task_id: str, *, now: datetime | None = None) -> str:
        """任务当前正在等待哪些节点产出(只读推算,不写任何状态)。

        新鲜 active 帧 = 真正在执行的节点,把它们当作任务眼下等的人;
        没有任何新鲜 active 帧时,取最新更新的帧节点作为「最后活动节点」——
        正是疑似卡死时最想定位的目标。无帧则不输出该行(无可定位对象)。
        """
        store = self._store
        if store is None or not callable(getattr(store, 'list_task_runtime_frames', None)):
            return ''
        frames = list(store.list_task_runtime_frames(task_id) or [])
        if not frames:
            return ''
        fresh_active: list[tuple[str, str]] = []
        latest_activity: tuple[str, str] = ('', '')
        for record in frames:
            node_id = str(record.node_id or '').strip()
            if not node_id:
                continue
            updated_at = str(record.updated_at or '').strip()
            if not latest_activity[1] or updated_at > latest_activity[1]:
                latest_activity = (node_id, updated_at)
            if bool(record.active):
                age_minutes = self._elapsed_minutes(updated_at, now=now)
                if age_minutes is None or age_minutes < STALE_FRAME_MINUTES:
                    fresh_active.append((node_id, updated_at))
        if fresh_active:
            fresh_active.sort(key=lambda item: item[1], reverse=True)
            node_ids = [node_id for node_id, _unused in fresh_active]
        elif latest_activity[0]:
            node_ids = [latest_activity[0]]
        else:
            node_ids = []
        if not node_ids:
            return ''
        return '任务当前正在等待节点输出: ({})'.format(', '.join(node_ids))

    @classmethod
    def _latest_node_activity_at(cls, nodes: Iterable[Any]) -> str:
        best_at = ''
        best_dt: datetime | None = None
        for node in list(nodes or []):
            raw = str(getattr(node, 'updated_at', '') or '').strip()
            dt = cls._parse_iso_utc(raw)
            if dt is None:
                continue
            if best_dt is None or dt > best_dt:
                best_dt = dt
                best_at = raw
        return best_at

    @staticmethod
    def _final_acceptance_display_label(task: Any) -> str:
        try:
            metadata = dict(getattr(task, 'metadata', None) or {}) if isinstance(getattr(task, 'metadata', None), dict) else {}
            final_acceptance = normalize_final_acceptance_metadata(metadata.get('final_acceptance'))
            if not bool(getattr(final_acceptance, 'required', False)):
                return ''
            label_by_status = {
                ACCEPTANCE_STATE_WAITING_ACCEPTANCE: '等待验收',
                ACCEPTANCE_STATE_WAITING_EXECUTION_RETRY: '等待执行节点重试',
                'running': '验收运行中',
                'passed': '验收通过',
                'failed': '验收失败',
                ACCEPTANCE_STATE_ACCEPTED: '验收已接收',
                ACCEPTANCE_STATE_REJECTED_TERMINAL: '验收终态驳回',
                ACCEPTANCE_STATE_CANCELED_BY_EXECUTION_FAILURE: '验收因执行失败取消',
            }
            status = str(getattr(final_acceptance, 'status', '') or '').strip().lower()
            if not status or status == 'pending':
                return '验收待定'
            return label_by_status.get(status, f'验收 {status}')
        except Exception:
            return ''

    def _task_progress_activity_lines(
        self,
        task: Any,
        *,
        live_state: TaskLiveState | None,
        final_acceptance_label: str,
        fallback_activity_at: str = '',
    ) -> list[str]:
        if str(getattr(task, 'status', '') or '').strip().lower() != 'in_progress':
            return []
        wait_line = self._waiting_node_output_line(str(task.task_id or ''))
        runtime_meta = self._log_service.read_task_runtime_meta(str(task.task_id or '')) or {}
        # 注意:不能回退到 task.updated_at——mark_task_read 等账本动作会刷新它,
        # 会把「刚查看过」误当「有真实执行活动」。优先级:
        # 停滞追踪的可见输出时间 > 最新节点更新 > 创建时间。
        last_visible = str(runtime_meta.get('last_visible_output_at') or fallback_activity_at or '').strip()
        if not last_visible:
            last_visible = str(getattr(task, 'created_at', '') or '').strip()
        lines: list[str] = [wait_line] if wait_line else []
        parts: list[str] = []
        activity_text = self._elapsed_display(last_visible)
        if activity_text:
            parts.append(f'最近活动: {activity_text}')
        if live_state is not None:
            parts.append(
                '调度: execution(运行{}/排队{}) inspection(运行{}/排队{})'.format(
                    int(getattr(live_state.dispatch_running, 'execution', 0) or 0),
                    int(getattr(live_state.dispatch_queued, 'execution', 0) or 0),
                    int(getattr(live_state.dispatch_running, 'inspection', 0) or 0),
                    int(getattr(live_state.dispatch_queued, 'inspection', 0) or 0),
                )
            )
        if parts:
            lines.append(' | '.join(parts))
        if final_acceptance_label:
            lines.append(f'验收: {final_acceptance_label}')
        return lines

    def _latest_projection_node(self, task_id: str) -> LatestTaskNodeOutput | None:
        details = self._store.list_task_node_details(task_id)
        if not details:
            return None
        nodes = {item.node_id: item for item in self._store.list_task_nodes(task_id)}
        scored = []
        for detail in details:
            payload = dict(detail.payload or {})
            output = str(payload.get('output_text') or detail.output_text or '').strip()
            final_output = str(payload.get('final_output') or detail.final_output or '').strip()
            failure_reason = str(payload.get('failure_reason') or detail.failure_reason or '').strip()
            effective_output = final_output or output or failure_reason
            node = nodes.get(detail.node_id)
            scored.append((bool(effective_output), str(detail.updated_at or ''), detail.node_id, effective_output, node))
        best = max(scored, key=lambda item: (item[0], item[1], item[2]))
        _has_output, _updated_at, detail_node_id, effective_output, node = best
        detail = next((item for item in details if item.node_id == detail_node_id), None)
        return LatestTaskNodeOutput(
            node_id=detail_node_id,
            parent_node_id=getattr(node, 'parent_node_id', None),
            depth=int(getattr(node, 'depth', 0) or 0),
            status=getattr(node, 'status', 'in_progress'),
            title=str(getattr(node, 'title', detail_node_id) or detail_node_id),
            updated_at=str(_updated_at or ''),
            output=effective_output,
            output_ref=str(getattr(detail, 'output_ref', '') or getattr(detail, 'final_output_ref', '') or ''),
        )

    def _with_display_fallback_for_latest_node(
        self,
        task_id: str,
        *,
        latest_node: LatestTaskNodeOutput | None,
        live_state: TaskLiveState | None,
    ) -> LatestTaskNodeOutput | None:
        if latest_node is None:
            return None
        if str(latest_node.output or '').strip():
            return latest_node
        projection_output, projection_ref = self._latest_projection_plain_output(task_id)
        if projection_output:
            return latest_node.model_copy(
                update={
                    'output': projection_output,
                    'output_ref': projection_ref or latest_node.output_ref,
                }
            )
        live_output = self._live_tool_call_summary(live_state, preferred_node_id=latest_node.node_id)
        if live_output:
            return latest_node.model_copy(update={'output': live_output})
        historical_output = self._historical_tool_call_summary(task_id, preferred_node_id=latest_node.node_id)
        if not historical_output:
            return latest_node
        return latest_node.model_copy(update={'output': historical_output})

    def _latest_projection_plain_output(self, task_id: str) -> tuple[str, str]:
        details = self._store.list_task_node_details(task_id)
        scored: list[tuple[str, str, str, str]] = []
        for detail in details:
            payload = dict(detail.payload or {})
            output = str(payload.get('output_text') or detail.output_text or '').strip()
            if not output:
                continue
            output_ref = str(payload.get('output_ref') or detail.output_ref or '').strip()
            scored.append((str(detail.updated_at or ''), str(detail.node_id or ''), output, output_ref))
        if not scored:
            return '', ''
        _updated_at, _node_id, output, output_ref = max(scored, key=lambda item: (item[0], item[1]))
        return output, output_ref

    @staticmethod
    def _live_tool_call_summary(
        live_state: TaskLiveState | None,
        *,
        preferred_node_id: str = '',
        limit: int = 5,
    ) -> str:
        if live_state is None or not list(live_state.frames or []):
            return ''
        frames = list(live_state.frames or [])
        selected = None
        preferred = str(preferred_node_id or '').strip()
        if preferred:
            selected = next((frame for frame in frames if str(frame.node_id or '').strip() == preferred), None)
        if selected is None:
            frames_by_node_id = {str(frame.node_id or '').strip(): frame for frame in frames if str(frame.node_id or '').strip()}
            for node_id in [
                *list(live_state.active_node_ids or []),
                *list(live_state.runnable_node_ids or []),
                *list(live_state.waiting_node_ids or []),
            ]:
                selected = frames_by_node_id.get(str(node_id or '').strip())
                if selected is not None:
                    break
        if selected is None:
            selected = frames[0]
        lines: list[str] = []
        tool_calls = [item for item in list(selected.tool_calls or []) if str(item.tool_name or '').strip()]
        if tool_calls:
            lines.append('Recent tool calls:')
            for item in tool_calls[-max(1, int(limit or 1)) :]:
                tool_name = str(item.tool_name or 'tool').strip() or 'tool'
                status = str(item.status or 'queued').strip() or 'queued'
                lines.append(f'- {tool_name} [{status}]')
        return '\n'.join(lines)


    def _historical_tool_call_summary(
        self,
        task_id: str,
        *,
        preferred_node_id: str = '',
        limit: int = 5,
    ) -> str:
        tool_steps = self._historical_tool_steps(task_id, preferred_node_id=preferred_node_id)
        return self._tool_steps_summary(tool_steps, limit=limit)

    def _historical_tool_steps(
        self,
        task_id: str,
        *,
        preferred_node_id: str = '',
    ) -> list[dict[str, Any]]:
        details = list(self._store.list_task_node_details(task_id) or [])
        selected_detail = None
        preferred = str(preferred_node_id or '').strip()
        if preferred:
            selected_detail = next((item for item in details if str(item.node_id or '').strip() == preferred), None)
        if selected_detail is None and details:
            selected_detail = max(details, key=lambda item: (str(item.updated_at or ''), str(item.node_id or '')))
        node_id = preferred or str(getattr(selected_detail, 'node_id', '') or '').strip()
        if not node_id:
            return []
        node = self._store.get_node(node_id)
        if node is None:
            return []
        execution_trace = self._execution_trace(node)
        return [item for item in list(execution_trace.get('tool_steps') or []) if isinstance(item, dict)]

    @staticmethod
    def _tool_steps_summary(tool_steps: list[dict[str, Any]], *, limit: int = 5) -> str:
        steps = [item for item in list(tool_steps or []) if isinstance(item, dict) and str(item.get('tool_name') or '').strip()]
        if not steps:
            return ''
        lines = ['Recent tool calls:']
        for item in steps[-max(1, int(limit or 1)) :]:
            tool_name = str(item.get('tool_name') or 'tool').strip() or 'tool'
            status = str(item.get('status') or 'queued').strip() or 'queued'
            lines.append(f'- {tool_name} [{status}]')
        return '\n'.join(lines)

    def _render_projection_tree_text(
        self,
        task_id: str,
        *,
        root_node_id: str,
        node_map: dict[str, Any],
        rounds_by_parent: dict[str, list[Any]],
        direct_children: dict[str, list[str]],
        activity_by_node: dict[str, str] | None = None,
        final_acceptance_label: str = '',
        error_counts_by_node: dict[str, int] | None = None,
    ) -> str:
        normalized_root_node_id = str(root_node_id or '').strip()
        if not normalized_root_node_id or normalized_root_node_id not in node_map:
            return '(empty tree)'
        lines: list[str] = []
        progress_by_node = self._node_progress_text_map(task_id)
        activities = dict(activity_by_node or {})
        error_counts = dict(error_counts_by_node or {})

        def _walk(node_id: str, prefix: str = '', *, is_root: bool = False, seen: set[str]) -> None:
            normalized_node_id = str(node_id or '').strip()
            if not normalized_node_id or normalized_node_id in seen:
                return
            record = node_map.get(normalized_node_id)
            if record is None:
                return
            seen.add(normalized_node_id)
            label = self._tree_text_label(
                record,
                progress_by_node,
                activity_label=activities.get(normalized_node_id, ''),
                final_acceptance_label=final_acceptance_label,
                error_count=int(error_counts.get(normalized_node_id, 0) or 0),
            )
            lines.append(label if is_root else f'{prefix}|-{label}')
            child_prefix = '' if is_root else f'{prefix}  '
            for child_id in self._projection_visible_child_ids(
                str(getattr(record, 'node_id', '') or '').strip(),
                node_map=node_map,
                rounds_by_parent=rounds_by_parent,
                direct_children=direct_children,
            ):
                _walk(child_id, child_prefix, is_root=False, seen=seen)

        _walk(normalized_root_node_id, is_root=True, seen=set())
        return '\n'.join(lines)

    def _node_progress_text_map(self, task_id: str) -> dict[str, str]:
        goals: dict[str, str] = {}
        # 进展文案读投影表，不再读整任务明细：明细里那份内联轨迹摘要（实盘 71.0 MB/989 行
        # 里占 85%）已经不是它的家，取一个字符串要为整表买单（投影同任务 1.26 MB / 8.3 ms）。
        for item in list(self._store.list_task_nodes(task_id) or []):
            node_id = str(getattr(item, 'node_id', '') or '').strip()
            if not node_id:
                continue
            payload = dict(getattr(item, 'payload', {}) or {})
            progress_text = str(payload.get('latest_progress_text') or '').strip()
            if progress_text:
                goals[node_id] = progress_text
        return goals

    @staticmethod
    def _tree_display_progress_text(
        node: Any,
        progress_by_node: dict[str, str],
        *,
        activity_label: str = '',
        final_acceptance_label: str = '',
    ) -> str:
        progress_text = str(progress_by_node.get(str(node.node_id or '').strip()) or '').strip()
        if progress_text:
            return progress_text
        if str(getattr(node, 'node_kind', 'execution') or 'execution').strip().lower() != 'acceptance':
            return '暂无进展'
        # 验收节点只有存在新鲜运行证据(活跃帧)时才能表述为「检验中」;
        # 否则如实显示等待态或已有检验结果——禁止把从未被真正派发的
        # 验收节点渲染成「检验中」。
        if activity_label == '运行中':
            return '检验中'
        check_result = str(getattr(node, 'check_result', '') or '').strip()
        if check_result:
            preview = TaskQueryService._preview_text(check_result, max_chars=60)
            return f'检验结果:{preview}'
        if final_acceptance_label:
            return final_acceptance_label
        return '待检验'

    @staticmethod
    def _tree_pause_display(node: Any) -> str:
        # 顶层字段优先，payload 兜底：兼容尚未重投影的历史节点，
        # 与 _snapshot_node_from_projection 的读取口径保持一致。
        payload = dict(getattr(node, 'payload', {}) or {}) if isinstance(getattr(node, 'payload', None), dict) else {}
        is_paused = bool(getattr(node, 'is_paused', False) or payload.get('is_paused'))
        if not is_paused:
            return str(getattr(node, 'status', '') or '').strip()
        pause_reason = str(getattr(node, 'pause_reason', '') or payload.get('pause_reason') or '').strip()
        return f'paused({pause_reason})' if pause_reason else 'paused'

    @classmethod
    def _tree_text_label(
        cls,
        node: Any,
        progress_by_node: dict[str, str],
        *,
        activity_label: str = '',
        final_acceptance_label: str = '',
        error_count: int = 0,
    ) -> str:
        node_id = str(getattr(node, 'node_id', '') or '').strip()
        status = cls._tree_pause_display(node)
        progress_text = cls._tree_display_progress_text(
            node,
            progress_by_node,
            activity_label=activity_label,
            final_acceptance_label=final_acceptance_label,
        )
        if str(getattr(node, 'node_kind', 'execution') or 'execution').strip().lower() == 'acceptance':
            parent_node_id = str(getattr(node, 'parent_node_id', '') or '').strip() or '?'
            label = f'([验收上层父节点:{parent_node_id}] {node_id},{status},{progress_text}'
        else:
            label = f'({node_id},{status},{progress_text}'
        if activity_label:
            label = f'{label},{activity_label}'
        if int(error_count or 0) > 0:
            label = f'{label},错误:{int(error_count)}'
        return f'{label})'

    def _serialize_node(self, node: NodeRecord) -> dict[str, object]:
        final_output = str(node.final_output or '')
        acceptance_result = str(node.check_result or '')
        return {
            'node_id': node.node_id,
            'task_id': node.task_id,
            'parent_node_id': node.parent_node_id,
            'root_node_id': node.root_node_id,
            'depth': int(node.depth or 0),
            'node_kind': str(node.node_kind or 'execution'),
            'status': node.status,
            'goal': str(node.goal or ''),
            'title': str(node.goal or node.node_id),
            'output': self._log_service.node_output_text(node),
            'output_ref': self._log_service.node_output_ref(node),
            'check_result': acceptance_result,
            'check_result_ref': str(node.check_result_ref or ''),
            'final_output': final_output,
            'final_output_ref': str(getattr(node, 'final_output_ref', '') or ''),
            'failure_reason': str(node.failure_reason or ''),
            'updated_at': str(node.updated_at or ''),
            'execution_trace': {
                'initial_prompt': '',
                'turns': [],
                'tool_steps': [],
                'live_tool_calls': [],
                'live_child_pipelines': [],
                'final_output': final_output,
                'acceptance_result': acceptance_result,
            },
        }

    def _node_output_entries(self, node: NodeRecord | None) -> list[Any]:
        """节点 output 的全量条目（行内只留尾部，前缀在 artifact 里）。"""
        if node is None:
            return []
        return self._log_service.resolve_node_output_entries(node)

    def _node_with_full_output(self, node: NodeRecord | None) -> NodeRecord | None:
        if node is None:
            return None
        return node.model_copy(update={'output': self._node_output_entries(node)})

    def _execution_trace(self, node: NodeRecord) -> dict[str, object]:
        frame = self._log_service.read_runtime_frame_payload(node.task_id, node.node_id)
        live_tool_calls = [dict(item) for item in list((frame or {}).get('tool_calls') or []) if isinstance(item, dict)]
        tool_results = list(self._store.list_task_node_tool_results(node.task_id, node.node_id) or [])
        return build_execution_trace(
            self._node_with_full_output(node) or node,
            tool_results=tool_results,
            live_tool_calls=live_tool_calls,
        )
    @staticmethod
    def _coerce_elapsed_seconds(value: Any) -> float | None:
        try:
            if value is None or value == '':
                return None
            return round(max(0.0, float(value)), 1)
        except (TypeError, ValueError):
            return None
