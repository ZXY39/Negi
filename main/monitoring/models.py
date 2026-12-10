from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator

from main.models import (
    Model,
    ModelTokenUsageRecord,
    NodeToolFileChange,
    TokenUsageSummary,
    normalize_optional_text,
    normalize_string_list,
)
from main.types import NodeStatus, TaskStatus


class TaskTreeSnapshotRound(Model):
    """已废弃：轮次分组下线后不再生成。保留类型只为旧响应反序列化。"""

    round_id: str = ''
    label: str = ''
    is_latest: bool = False
    total_children: int = 0
    completed_children: int = 0
    running_children: int = 0
    failed_children: int = 0
    child_ids: list[str] = Field(default_factory=list)


class TaskTreeSnapshotNode(Model):
    node_id: str
    parent_node_id: str | None = None
    node_kind: str = 'execution'
    status: NodeStatus = 'in_progress'
    is_paused: bool = False
    # 暂停是两阶段的：标志先落、节点在下一个安全边界才停。`pause_requested`
    # 与 `is_paused` 一起发给浏览器，树才能把这段窗口渲染成「暂停中（待生效）」
    # 而不是退回落后的帧相位（运行中/等待中）。值来自投影 payload。
    pause_requested: bool = False
    pause_reason: str = ''
    pause_remark: str = ''
    title: str = ''
    updated_at: str = ''
    children_fingerprint: str = ''
    # 已废弃：恒为空串 / 空列表，只为旧客户端保持响应形状；子节点关系看
    # auxiliary_child_ids（现在是全部直接子节点）与 parent_node_id。
    default_round_id: str = ''
    rounds: list[TaskTreeSnapshotRound] = Field(default_factory=list)
    auxiliary_child_ids: list[str] = Field(default_factory=list)
    pending_notice_count: int = 0
    distribution_status: str = ''
    parent_visible: bool = True
    acceptance_handshake_state: str = ''
    # 连续（待命）节点标记：停靠在声明了外部唤醒源的相位时，前端渲染「待命」。
    continuous: bool = False
    wait_external: bool = False

    @field_validator('distribution_status', mode='before')
    @classmethod
    def _normalize_distribution_status(cls, value: Any) -> str:
        return normalize_optional_text(value)

    @field_validator('acceptance_handshake_state', mode='before')
    @classmethod
    def _normalize_acceptance_handshake_state(cls, value: Any) -> str:
        return normalize_optional_text(value)


class TaskTreeSnapshot(Model):
    task_id: str
    root_node_id: str = ''
    generated_at: str = ''
    snapshot_version: str = ''
    nodes_by_id: dict[str, TaskTreeSnapshotNode] = Field(default_factory=dict)
    # 分块加载（大树打开超时治理）：truncated=true 表示本响应只是整树稳定排序下的一个
    # 前缀分块，next_after_node_id 是续传游标（下一批从它之后开始）。total_node_count
    # 是整树节点总数（按稳定排序计），供前端「加载中(x/xx)」进度展示。
    truncated: bool = False
    total_node_count: int | None = None
    next_after_node_id: str = ''


class LatestTaskNodeOutput(Model):
    node_id: str
    parent_node_id: str | None = None
    depth: int = 0
    status: NodeStatus = 'in_progress'
    title: str = ''
    updated_at: str = ''
    output: str = ''
    output_ref: str = ''


class TaskLiveToolCall(Model):
    tool_call_id: str = ''
    tool_name: str = ''
    status: str = 'queued'
    started_at: str = ''
    finished_at: str = ''
    elapsed_seconds: float | None = None


class TaskLiveChildPipeline(Model):
    index: int = 0
    goal: str = ''
    status: str = 'queued'
    child_node_id: str = ''
    acceptance_node_id: str = ''
    check_status: str = ''
    started_at: str = ''
    finished_at: str = ''


class TaskDispatchCounters(Model):
    execution: int = 0
    inspection: int = 0


class TaskLiveFrame(Model):
    node_id: str = ''
    depth: int = 0
    node_kind: str = 'execution'
    phase: str = ''
    stale: bool = False
    # 与 task.live.patch 的 frames 条目同源：那条通道直接展开帧 payload，天然带这个
    # 字段，快照这边漏掉的话「请求中」徽标就要等第一个 patch 才亮。
    await_marker: str = ''
    # 同一条规则的其余两个字段：树快照落地会整体替换前端的帧索引，快照缺的字段
    # 等于每次刷新都被抹掉——分发期间重试 toast 长期不显示即由此而来。
    await_started_at: str = ''
    model_retry_status: dict[str, Any] | None = None
    tool_calls: list[TaskLiveToolCall] = Field(default_factory=list)
    child_pipelines: list[TaskLiveChildPipeline] = Field(default_factory=list)


class TaskDistributionState(Model):
    active_epoch_id: str = ''
    state: str = ''
    mode: str = ''
    # 定向通知目标（子树屏障的 scope 根）；根目标即原全局模式。
    target_node_ids: list[str] = Field(default_factory=list)
    frontier_node_ids: list[str] = Field(default_factory=list)
    blocked_node_ids: list[str] = Field(default_factory=list)
    # 排空账本：blocked 是「应冻结」快照，frozen 是「已走到检查点停住」的子集。
    frozen_node_ids: list[str] = Field(default_factory=list)
    pending_notice_node_ids: list[str] = Field(default_factory=list)
    queued_epoch_count: int = 0
    pending_mailbox_count: int = 0
    error_text: str = ''

    @field_validator('active_epoch_id', 'state', 'mode', 'error_text', mode='before')
    @classmethod
    def _normalize_text_fields(cls, value: Any) -> str:
        return normalize_optional_text(value)

    @field_validator('frontier_node_ids', 'blocked_node_ids', 'frozen_node_ids', 'pending_notice_node_ids', mode='before')
    @classmethod
    def _normalize_node_id_lists(cls, value: Any) -> list[str]:
        return normalize_string_list(value)


class TaskLiveState(Model):
    active_node_ids: list[str] = Field(default_factory=list)
    runnable_node_ids: list[str] = Field(default_factory=list)
    waiting_node_ids: list[str] = Field(default_factory=list)
    dispatch_limits: TaskDispatchCounters = Field(default_factory=TaskDispatchCounters)
    dispatch_running: TaskDispatchCounters = Field(default_factory=TaskDispatchCounters)
    dispatch_queued: TaskDispatchCounters = Field(default_factory=TaskDispatchCounters)
    # 共享池的活闸位（10-12 起容量不按角色拆开算）。放进 counters 那份会被 running/queued
    # 一起复制出来，变成两个没有意义的 `pool: 0`。
    dispatch_pool: int = 0
    frames: list[TaskLiveFrame] = Field(default_factory=list)
    distribution: TaskDistributionState = Field(default_factory=TaskDistributionState)


class TaskSummaryResult(Model):
    total_tasks: int = 0
    in_progress_tasks: int = 0
    failed_tasks: int = 0
    unread_tasks: int = 0
    text: str = ''


class TaskListItem(Model):
    task_id: str
    session_id: str = ''
    title: str = ''
    brief: str = ''
    status: TaskStatus = 'in_progress'
    failure_class: str = ''
    final_acceptance: dict[str, Any] = Field(default_factory=dict)
    retry_count: int = 0
    recovery_notice: str = ''
    is_unread: bool = False
    is_paused: bool = False
    # 连续（待命）节点任务卡：REST 列表初填也要带待命态，否则整页刷新后卡片会
    # 回退成「运行」，直到下一次 summary patch 才修正（判据与 WS 摘要同口径）。
    standby: bool = False
    # 长期（连续）任务标记：读根节点 metadata.continuous（唯一真值，见
    # main/runtime/continuous_node.py），由 get_tasks 批量填充，两条读路径同源。
    continuous: bool = False
    created_at: str = ''
    updated_at: str = ''
    # 任务终态时间：仅 success/failed 时有值，供任务卡片「结束」行与总耗时定格。
    finished_at: str = ''
    # 待命任务的最近一次运行时间：仅 standby 时有值，占卡片「结束」那一格。
    # 取运行时 meta 的 `last_run_at`——只随真实可见输出前进的展示锚点（缺失时
    # 回退旧字段 `last_visible_output_at`）；不能退到 `updated_at`——mark_task_read
    # 等账本动作也刷新它，会把「刚查看过」印成「刚运行过」。
    last_run_at: str = ''
    max_depth: int = 0
    token_usage: TokenUsageSummary = Field(default_factory=TokenUsageSummary)
    # 磁盘治理（P1）：任务磁盘占用（增量记账 + 每小时/终态对账，展示允许 ≤1h 延迟）。
    disk_usage_bytes: int = 0
    # 任务卡片「节点数」：task_nodes 投影行数（一次分组计数，见 get_tasks）。
    node_count: int = 0
    # 任务错误读数：只算 kind='failure' 的错误行；节点数是被这些错误命中的节点数。
    error_count: int = 0
    error_node_count: int = 0


class TaskRuntimeSummary(Model):
    active_node_ids: list[str] = Field(default_factory=list)
    runnable_node_ids: list[str] = Field(default_factory=list)
    waiting_node_ids: list[str] = Field(default_factory=list)
    dispatch_limits: TaskDispatchCounters = Field(default_factory=TaskDispatchCounters)
    dispatch_running: TaskDispatchCounters = Field(default_factory=TaskDispatchCounters)
    dispatch_queued: TaskDispatchCounters = Field(default_factory=TaskDispatchCounters)
    dispatch_pool: int = 0
    frames: list[TaskLiveFrame] = Field(default_factory=list)
    distribution: TaskDistributionState = Field(default_factory=TaskDistributionState)


class TaskNodeDetail(Model):
    node_id: str
    task_id: str
    parent_node_id: str | None = None
    depth: int = 0
    node_kind: str = 'execution'
    status: NodeStatus = 'in_progress'
    goal: str = ''
    detail_level: str = 'summary'
    prompt: str = ''
    prompt_summary: str = ''
    input: str = ''
    input_preview: str = ''
    input_ref: str = ''
    actual_request_ref: str = ''
    prompt_cache_key_hash: str = ''
    actual_request_hash: str = ''
    actual_request_message_count: int = 0
    actual_tool_schema_hash: str = ''
    output: str = ''
    output_preview: str = ''
    output_ref: str = ''
    check_result: str = ''
    check_result_preview: str = ''
    check_result_ref: str = ''
    final_output: str = ''
    final_output_preview: str = ''
    final_output_ref: str = ''
    failure_reason: str = ''
    updated_at: str = ''
    children_fingerprint: str = ''
    execution_trace: dict[str, Any] = Field(default_factory=dict)
    execution_trace_summary: dict[str, Any] = Field(default_factory=dict)
    execution_trace_ref: str = ''
    # full 档轨迹按整轮窗口切片后的读数：total_turns 是全量轮数（前端「轮数 N」读它，
    # 不数窗口），window_turns 是本次随包下发的轮数，truncated=true 时更早的轮次走
    # /trace-turns 分页口按 execution_trace_ref 现取。
    execution_trace_total_turns: int = 0
    execution_trace_window: dict[str, Any] = Field(default_factory=dict)
    latest_spawn_round_id: str = ''
    message_list: list[dict[str, Any]] = Field(default_factory=list)
    # 两份消息列表按 `NODE_DETAIL_MESSAGE_WINDOW` 开窗后的全量条数：窗口只是随包
    # 预算，更早的消息由 `/message-page` 按 notification_id 游标现取。
    message_list_total: int = 0
    # 节点发出的消息（通知台账里 source_node_id=本节点的行），供「发出」分栏。
    sent_message_list: list[dict[str, Any]] = Field(default_factory=list)
    sent_message_list_total: int = 0
    # 「提交输出 / 验收结果」两区的倒序陈列数据：只读聚合台账行（待验交付交接单、
    # 打回裁决）与节点既有字段，不新建表。条目形状见
    # `query_service.TaskQueryService._node_acceptance_history`。
    submission_history: list[dict[str, Any]] = Field(default_factory=list)
    verdict_history: list[dict[str, Any]] = Field(default_factory=list)
    direct_child_results: list[dict[str, Any]] = Field(default_factory=list)
    spawn_review_rounds: list[dict[str, Any]] = Field(default_factory=list)
    artifacts_preview: list[dict[str, Any]] = Field(default_factory=list)
    artifact_count: int = 0
    tool_file_changes: list[NodeToolFileChange] = Field(default_factory=list)
    token_usage: TokenUsageSummary = Field(default_factory=TokenUsageSummary)
    token_usage_by_model: list[ModelTokenUsageRecord] = Field(default_factory=list)


class TaskEventEnvelope(Model):
    seq: int = 0
    task_id: str = ''
    session_id: str = ''
    type: str = ''
    data: dict[str, Any] = Field(default_factory=dict)


class TaskProjectionMetaRecord(Model):
    task_id: str
    version: int = 1
    updated_at: str = ''


class TaskProjectionNodeRecord(Model):
    node_id: str
    task_id: str
    parent_node_id: str | None = None
    root_node_id: str = ''
    depth: int = 0
    node_kind: str = 'execution'
    status: NodeStatus = 'in_progress'
    is_paused: bool = False
    pause_reason: str = ''
    pause_remark: str = ''
    title: str = ''
    updated_at: str = ''
    default_round_id: str = ''
    selected_round_id: str = ''
    round_options_count: int = 0
    children_fingerprint: str = ''
    sort_key: str = ''
    payload: dict[str, Any] = Field(default_factory=dict)


class TaskProjectionNodeDetailRecord(Model):
    node_id: str
    task_id: str
    updated_at: str = ''
    input_text: str = ''
    input_ref: str = ''
    output_text: str = ''
    output_ref: str = ''
    check_result: str = ''
    check_result_ref: str = ''
    final_output: str = ''
    final_output_ref: str = ''
    failure_reason: str = ''
    prompt_summary: str = ''
    execution_trace_ref: str = ''
    payload: dict[str, Any] = Field(default_factory=dict)


class TaskProjectionRuntimeFrameRecord(Model):
    task_id: str
    node_id: str
    depth: int = 0
    node_kind: str = 'execution'
    phase: str = ''
    active: bool = False
    runnable: bool = False
    waiting: bool = False
    updated_at: str = ''
    payload: dict[str, Any] = Field(default_factory=dict)


class TaskProjectionToolResultRecord(Model):
    task_id: str
    node_id: str
    tool_call_id: str
    order_index: int = 0
    tool_name: str = ''
    arguments_text: str = ''
    status: str = 'queued'
    started_at: str = ''
    finished_at: str = ''
    elapsed_seconds: float | None = None
    output_preview_text: str = ''
    output_ref: str = ''
    ephemeral: bool = False
    payload: dict[str, Any] = Field(default_factory=dict)


class TaskModelCallRecord(Model):
    call_index: int = 0
    node_id: str = ''
    created_at: str = ''
    # 请求类型：'' 表示常规节点回合（历史行没有这个键），'message_distribution' 表示
    # 分发控制回合。前端「类型」列据此标注并允许按它筛选。
    call_kind: str = ''
    prepared_message_count: int = 0
    prepared_message_chars: int = 0
    response_tool_call_count: int = 0
    delta_usage: TokenUsageSummary = Field(default_factory=TokenUsageSummary)
    delta_usage_by_model: list[ModelTokenUsageRecord] = Field(default_factory=list)
    # 逐次调用的耗时与思考 token（web「模型调用明细」三列）。None 表示该口径没有任何
    # provider 上报（旧记录、非流式请求、未回传 reasoning_tokens 的 provider），与 0
    # 区分开，前端据此显示 "--" 而不是伪造一个 0。
    # duration_ms 含同一 turn 内所有重试请求的墙钟耗时之和；first_token_ms 取最后一次
    # 上报的首 token 耗时；thinking_tokens 为各次 provider usage 的求和。
    duration_ms: int | None = None
    first_token_ms: int | None = None
    thinking_tokens: int | None = None
    # 上游在没有任何分片带 finish_reason 的情况下关闭了这条流（长思考被掐断是主因）。
    # 这类回包不会回 usage 块，所以三个 token 口径全是 0——没有这个标志，前端只能把
    # 它渲染成一个像"这次没花钱"的真 0，事后也分不出断流与内部 429 重试。
    stream_incomplete: bool = False
    # 逐跳路由归属（档位、组、升档、限流维度）。哨兵与写侧一致：'' / -1 表示这一跳
    # 没有租约（前门与辅助车道结构上恒为哨兵），不是"读失败"。
    route_admission_group: str = ''
    route_admission_index: int = -1
    route_served_group: str = ''
    route_served_index: int = -1
    route_escalation_count: int = 0
    route_escalation_reason: str = ''
    route_throttle_dimensions: str = ''


class TaskProjectionRoundRecord(Model):
    task_id: str
    parent_node_id: str
    round_id: str
    round_index: int = 0
    label: str = ''
    is_latest: bool = False
    created_at: str = ''
    source: str = 'explicit'
    total_children: int = 0
    completed_children: int = 0
    running_children: int = 0
    failed_children: int = 0
    child_node_ids: list[str] = Field(default_factory=list)


class TaskProgressResult(Model):
    task_id: str
    task_status: TaskStatus = 'in_progress'
    tree_text: str = ''
    latest_node: LatestTaskNodeOutput | None = None
    live_state: TaskLiveState | None = None
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    token_usage: TokenUsageSummary = Field(default_factory=TokenUsageSummary)
    token_usage_by_model: list[ModelTokenUsageRecord] = Field(default_factory=list)
    model_calls: list[TaskModelCallRecord] = Field(default_factory=list)
    error_count: int = 0
    error_node_count: int = 0
    error_counts_by_node: dict[str, int] = Field(default_factory=dict)
    text: str = ''

