const MODEL_SCOPES = [
    { key: "ceo", label: "主Agent" },
    { key: "execution", label: "执行Agent" },
    { key: "inspection", label: "检验Agent" },
    { key: "memory", label: "记忆Agent" },
];

const EMPTY_MODEL_ROLES = () => ({ ceo: [], execution: [], inspection: [], memory: [] });
const DEFAULT_MODEL_DEFAULTS = () => ({ ceo: "", execution: "", inspection: "", memory: "" });
const DEFAULT_ROLE_ITERATIONS = () => ({ ceo: null, execution: null, inspection: null, memory: null });
const DEFAULT_ROLE_CONCURRENCY = () => ({ ceo: null, execution: null, inspection: null, memory: 1 });
// 全局最大轮数弹窗只写这三条车道：记忆 Agent 不参与轮数配置。
const MODEL_ITERATIONS_DIALOG_SCOPES = ["ceo", "execution", "inspection"];
const TREE_SCALE_MIN = 0.12;
const TREE_SCALE_MAX = 3.5;
const TREE_SCALE_FACTOR = 1.12;
// 搜索定位节点时统一放大到的固定缩放值，保证节点文字清晰可读
const TREE_FOCUS_SCALE = 1.2;
// 定位命中节点的放大脉冲动画时长，与 .task-tree-node-locate 的 CSS 动画保持一致
const TREE_LOCATE_HIGHLIGHT_MS = 1200;
const TASK_MODEL_CALLS_PAGE_SIZE = 100;
const TASK_DEPTH_PRESET_VALUES = Object.freeze([0, 1, 2, 3, 4, 5]);
const TASK_DEPTH_PRESET_MAX = TASK_DEPTH_PRESET_VALUES[TASK_DEPTH_PRESET_VALUES.length - 1];
const TASK_DEPTH_CUSTOM_VALUE = "__custom__";
// 实时工具行展开但工具还没交结果时的输出区占位：结果只在用户点开后才出现，
// 行下不再常驻预览，避免同批并行工具被挤出可视区、条带高度随帧跳动。
const CEO_TOOL_OUTPUT_PENDING_TEXT = "正在等待输出";
const CEO_TOOL_PROGRESS_MAX_LINES = 4;
const TASK_DETAIL_SESSION_KEY = "g3ku.task-detail.session.v1";
const CEO_SESSION_SNAPSHOT_CACHE_KEY = "g3ku.ceo.session-snapshots.v2";
const CEO_SESSION_SNAPSHOT_CACHE_LIMIT = 6;
// 快照缓存按渲染窗口（CEO_FEED_WINDOW_SIZE）留行：缓存先行渲染要能铺满一屏，
// 否则切回已打开过的会话时先只画 24 行、其余等权威快照。
const CEO_SESSION_SNAPSHOT_MESSAGE_LIMIT = 80;
const CEO_SESSION_SNAPSHOT_TOOL_EVENT_LIMIT = 12;
// CEO websocket 解析失败后最多强制重连几次（拿到正常快照即清零），避免重连风暴。
const CEO_WS_PARSE_RESYNC_LIMIT = 3;
// 快照忙标志的兜底解除时长，见 initCeoWs 的 onopen。
const CEO_SNAPSHOT_BUSY_GUARD_MS = 10000;
const CEO_CONTEXT_LOAD_NOTICE_DURATION_MS = 10000;
// 长按上下文脑图标：按住先静置 200ms 起手，之后才开始计时并显示进度环。
// 目的是让普通点击（含手抖的短按）完全不出现压缩进度反馈，计时从起手完成的那一刻算满 2 秒。
const CEO_BRAIN_HOLD_ARM_MS = 200;
// 长按上下文脑图标满 2 秒即发起手动压缩；进度环按住期间连续刷新。
const CEO_BRAIN_LONG_PRESS_MS = 2000;
const AUDIT_LAST_SEEN_KEY = "g3ku.audit.last-seen.v1";
const AUDIT_VIEW_POLL_MS = 15000;
const AUDIT_BADGE_POLL_MS = 30000;
const AUDIT_PAGE_SIZE = 100;
const cloneModelRoles = (roles = EMPTY_MODEL_ROLES()) => {
    const next = EMPTY_MODEL_ROLES();
    MODEL_SCOPES.forEach(({ key }) => {
        next[key] = Array.isArray(roles?.[key])
            ? roles[key].map((item) => String(item || "").trim()).filter(Boolean)
            : [];
    });
    return next;
};
const cloneRoleIterations = (iterations = DEFAULT_ROLE_ITERATIONS()) => {
    const defaults = DEFAULT_ROLE_ITERATIONS();
    const next = DEFAULT_ROLE_ITERATIONS();
    MODEL_SCOPES.forEach(({ key }) => {
        const raw = iterations?.[key];
        if (raw == null || String(raw).trim() === "") {
            next[key] = defaults[key];
            return;
        }
        const value = Number(raw);
        next[key] = Number.isInteger(value) && value >= 0 ? value : defaults[key];
    });
    return next;
};
const cloneRoleConcurrency = (concurrency = DEFAULT_ROLE_CONCURRENCY()) => {
    const defaults = DEFAULT_ROLE_CONCURRENCY();
    const next = DEFAULT_ROLE_CONCURRENCY();
    MODEL_SCOPES.forEach(({ key }) => {
        const raw = concurrency?.[key];
        if (raw == null || String(raw).trim() === "") {
            next[key] = defaults[key];
            return;
        }
        const value = Number(raw);
        next[key] = Number.isInteger(value) && value >= 0 ? value : defaults[key];
    });
    return next;
};

const S = {
    view: "ceo",
    updateStatus: null,
    // 草稿会话：页面冷启动（或点「新建」）停在"还没有会话"的空态，左栏不落行，
    // 发出第一条内容时才建真会话。
    ceoDraftSession: false,
    // 存储写不进去（隐私模式）时，本次会话内记住用户关过 Star 引导，别让下一拍重绘把它翻回来。
    starGuideDismissed: false,
    ceoWs: null,
    ceoWsToken: 0,
    ceoWsLastErrorCode: "",
    ceoWsParseResyncs: 0,
    ceoPendingTurns: [],
    ceoPausedArchiveTurns: {},
    // 手动暂停确认后仍在路上的流式帧要按 turn_id 丢掉，否则会把已收尾的回合
    // 重新建回 live 回合、把清空的 inflight 写回 running（详见 noteCeoPausedTurnId）。
    ceoPausedTurnIds: {},
    ceoTurnActive: false,
    ceoPauseBusy: false,
    ceoUploads: [],
    ceoUploadBusy: false,
    // 语音输入：S.ceoVoice 只在录音期间非空（按钮即录音态开关），
    // S.ceoVoiceBusy 覆盖"已停止、正在本机转写"这段没有录音但也不能重开的窗口。
    ceoVoice: null,
    ceoVoiceBusy: false,
    // 自动发送开关：默认开（点麦克风的人就是要"说完就走"），实际取值由
    // restoreCeoVoiceAutoSend 从 localStorage 覆盖；null 表示还没读过存储值。
    ceoVoiceAutoSend: null,
    // 顶边拖拽得到的输入框高度；0 = 未拖过，仍按内容自动增高。
    ceoInputManualHeight: 0,
    // 编辑重发模式:{sessionId, turnId, text, uploads} | null;Fork/编辑相关辅助状态。
    ceoEditResend: null,
    ceoWsOpenWaiters: [],
    ceoSessions: [],
    ceoLocalSessions: [],
    ceoChannelGroups: [],
    ceoSessionTab: "local",
    // 左栏页签记的是"用户在看的板块"，不是"当前会话属于哪个板块"。用户亲手点过页签、
    // 点过会话卡片或新建过会话之后置 true：后台快照与补丁帧从此不得再改它。
    ceoSessionTabPinnedByUser: false,
    ceoSessionPanelExpanded: false,
    activeSessionFamily: "local",
    ceoSessionUnread: {},
    // 用户手动「标记为未读」的会话：显示至少 1，不冒充真实条数；点击会话时清除。
    ceoSessionManualUnread: {},
    // 各会话已记账到的服务端回复序号 reply_seq；差值即未读增量（缺基线只立基线）。
    ceoSessionReplySeq: {},
    // 兼容期：旧后端没有 reply_seq 时仍按可见消息计数做差。
    ceoSessionMessageCounts: {},
    ceoSessionHydrated: false,
    ceoBulkMode: false,
    ceoSelectedSessionIds: new Set(),
    // 拖动得到的手动位次：会话没有服务端顺序字段，顺序只在前端与 localStorage 生效。
    ceoSessionOrder: [],
    // 置顶块（本地页签）：数组顺序＝置顶区自上而下的位次，同样是纯前端偏好。
    ceoSessionPinned: [],
    // 渠道页签的组内位次：与本地顺序分开记，免得两条页签互相洗掉对方的手动顺序。
    ceoChannelOrder: [],
    // 当前会话的关联读数（关联输入框那颗图标按钮只认它）：{sessionId, linked, loading, loaded, requestToken}
    ceoSessionLinkSummary: { sessionId: "", linked: [], loading: false, loaded: false, requestToken: 0 },
    // 渠道分组折叠态同样只在前端与 localStorage 生效，键是 channel_id。
    ceoChannelCollapsed: [],
    ceoSessionDrag: null,
    ceoScrollToLatestOnSnapshot: false,
    ceoFeedFollowLatest: true,
    ceoFeedWindowSource: null,
    ceoFeedAppendTarget: null,
    ceoFeedRenderSessionId: "",
    ceoFeedRenderSignature: "",
    ceoFeedRenderedMessageKeys: [],
    ceoSnapshotCache: {},
    ceoSessionLoadingToastSessionId: "",
    ceoReplyDeltaBuffers: {},
    ceoReplyDeltaFrameId: 0,
    ceoSnapshotPersistId: null,
    ceoContextLoadNoticeSeq: 0,
    ceoContextLoadNoticeTimeoutIds: new Map(),
    ceoComposerDrafts: {},
    ceoComposerDraftPersistId: null,
    ceoQueuedFollowUps: {},
    ceoQueuedFollowUpsPersistId: null,
    // runtime 已经受理、正在排队的条目：来源是 ceo.state 的 queued_follow_up_messages。
    // 它是候选列表的真相，浏览器的 sessionStorage 只负责"还没发出去"的那一半。
    ceoServerQueuedFollowUps: {},
    ceoQueuedFollowUpDispatching: false,
    ceoComposerUsageEstimate: null,
    ceoComposerUsagePinnedEntries: null,
    ceoComposerUsageRefreshId: null,
    ceoComposerUsageRequestSeq: 0,
    ceoComposerUsageBusy: false,
    ceoComposerUsageNeedsRefresh: false,
    // 脑图标读数的按会话记忆（切回去先画上次那份）与"最后一次真的发过预检"的时刻
    // （帧驱动的自动刷新按它退避，读不出来的会话不再每帧重排一发 2–4 秒的预检）。
    ceoComposerUsageBySession: {},
    ceoComposerUsageAttempts: {},
    // 手动上下文压缩：本机按住脑图标满 2 秒后由服务端起跑。按会话记账
    // （sessionId → {status, pollId, pollFails}），服务端本来就每条会话各跑一个压缩任务。
    ceoContextCompression: {},
    ceoBrainHold: { active: false, startedAt: 0, rafId: null, sessionId: "" },
    // 长按满阈值后到达的那次 click 是副产物，不能顺带弹开模型面板。
    ceoBrainHoldConsumedClick: false,
    // 模型/上下文面板打开时收起重试浮标，避免浮标与 popover 压在面板上。
    ceoModelRetryFloatSuppressed: false,
    ceoModelSelection: {
        sessionId: "",
        mode: "chain",
        modelKey: "",
        pinnedAvailable: true,
        loaded: false,
        loading: false,
        saving: false,
        requestToken: 0,
        panelOpen: false,
        pickerOpen: false,
        paneTouched: false,
        pendingChainSwitch: false,
        search: "",
        // 打开 picker 的目的：pin=选一个固定模型，append=往会话链里加成员。
        pickerPurpose: "pin",
        chainKeys: [],
        // 链栏两态：false=只读（只有「编辑」），true=编辑（把手、叉号与三点动作行）。
        // 只读态永远显示当前生效的那条链，会话没自带链时就是全局链，随全局自动更新。
        chainEditing: false,
        // 会话链原文（空数组=跟随全局角色链）；chainKeys 是面板草稿，基线由两者共同决定。
        sessionChainKeys: [],
        isSessionChain: false,
        dragFrom: -1,
        dropIndex: null,
        error: "",
    },
    liveDurationIntervalId: null,
    activeSessionId: "",
    ceoSessionBusy: false,
    // 会话三点菜单的开态是数据态：运行中 ceo.sessions.patch 会整卡替换/整表重建，
    // 只活在 DOM class 里就会被补丁帧顺手关掉。渲染一律按它投影。
    ceoSessionMenuOpenId: "",
    ceoSessionCatalogBusy: false,
    ceoSessionSwitchToken: 0,
    taskDefaults: {
        scope: "global",
        maxDepth: 10,
        defaultMaxDepth: 10,
        hardMaxDepth: 4,
        customMode: false,
        customDraft: "",
        loading: false,
        saving: false,
        requestToken: 0,
    },
    taskWs: null,
    taskWsReconnectTimer: null,
    tasksWs: null,
    currentTaskId: null,
    tasks: [],
    currentTask: null,
    taskSummary: null,
    rootNode: null,
    frontier: [],
    recentModelCalls: [],
    taskModelCallPaging: null,
    taskModelCallPageRows: [],
    taskModelCallPageLoading: false,
    liveFrameMap: {},
    currentNodeDetail: null,
    taskDetailRenderToken: 0,
    taskNodeDetails: {},
    taskNodePatchSummaries: {},
    taskNodeDetailRequests: {},
    taskTraceEarlierRequests: {},
    taskMessagePages: {},
    taskNodeLatestContexts: {},
    taskNodeLatestContextRequests: {},
    treeRootNodeId: "",
    treeNodesById: {},
    treeSnapshotVersion: "",
    treeDirtyParentsById: {},
    treeBranchSyncInFlightById: {},
    treeBranchSyncQueuedById: {},
    treeBranchSyncTokenById: {},
    treeSnapshotSelfHealToken: null,
    treeSnapshotSelfHealAttempts: 0,
    treeLargeMode: false,
    // 大树分块加载：加载期间渲染门闩与一行式进度提示条的归属（见
    // org_graph_task_view.js loadTaskTreeSnapshot / renderTree）。
    treeBulkLoadingTaskId: "",
    treeBulkLoadToken: 0,
    // 树状态归属的任务：树快照与任务详情并行取数时，详情落位要靠它判断能不能清树
    // 状态（见 org_graph_task_view.js applyTaskPayload）。
    treeSnapshotTaskId: "",
    // 任务详情视图代次：离开详情视图时 +1，作废在途树请求的落地（见
    // org_graph_task_view.js cancelTaskTreeLoading / ensureTaskTreeSubtree）。
    treeDetailGeneration: 0,
    treeLoadNoticeTaskId: "",
    treeLoadNoticeTimer: null,
    treeLoadNoticeTimerTaskId: "",
    taskDetailViewStates: {},
    pendingTaskDetailRestore: null,
    taskNodeBusy: false,
    tasksWorkerOnline: true,
    tasksWorkerReportedOnline: true,
    tasksWorkerState: "online",
    tasksWorkerReportedState: "online",
    tasksWorkerLastSeenAt: "",
    tasksWorkerControlAvailable: true,
    tasksWorker: null,
    tasksWorkerStatusPayload: null,
    tasksWorkerStaleAfterSeconds: 15,
    taskWorkerStatusPollId: null,
    taskPerformanceRefreshId: null,
    taskPerfFreshness: null,
    taskTokenStatsOpen: false,
    taskTokenLedgerRefreshing: false,
    // 按模型明细是按任务取的：存"这份属于哪个任务"，窗口用它区分还在取数与真的没有。
    taskTokenLedgerTaskId: "",
    taskErrorLogs: [],
    taskErrorLogOpen: false,
    taskModelCallsPage: 1,
    taskModelCallsPageSize: TASK_MODEL_CALLS_PAGE_SIZE,
    taskModelCallsQuery: "",
    taskArtifacts: [],
    selectedArtifactId: "",
    artifactContent: "",
    traceOutputContentByKey: {},
    traceOutputRequestsByKey: {},
    selectedTaskIds: new Set(),
    multiSelectMode: false,
    taskFilterMenuOpen: false,
    taskBusy: false,
    // 任务卡三点菜单的开态同样是数据态：renderTasks() 的整网格重建带不过 DOM class。
    taskCardMenuOpenId: "",
    taskPage: 1,
    taskPageSize: RESOURCE_PAGE_SIZES[0],
    taskSortMode: "time",
    taskLongTermExpanded: false,
    // 任务大厅搜索：query 为空表示不过滤；MatchedIds 为服务端匹配到的任务 id
    // 集合（null=未启用）。匹配覆盖 Task ID / 标题 / 初始提示词，见
    // org_graph_tasks.js::runTaskHallSearch。
    taskSearchQuery: "",
    taskSearchMatchedIds: null,
    taskSearchTruncated: false,
    taskSearchError: "",
    taskSearchTimer: null,
    taskSearchSeq: 0,
    taskLongTermHintUntil: 0,
    taskLongTermHintTimer: null,
    taskTerminalReconcileId: null,
    tasksById: {},
    orderedTaskIds: [],
    visibleTaskIds: [],
    pendingTaskCardPatchIds: new Set(),
    taskCardPatchQueuedAt: {},
    taskCardPatchFlushId: null,
    taskListDirtyWhileHidden: false,
    taskListReconcileBusy: false,
    lastTaskSummaryPatchAt: "",
    lastTaskTokenPatchAt: "",
    taskListReconnectNeedsReconcile: false,
    taskGridSignature: "",
    taskMetricSnapshot: {},
    taskMetricAnimationTaskIds: new Set(),
    // 卡片数字的"谁写的"与"有没有回退过"两条观测（S.taskHallStats 同族，只在控制台读）。
    taskItemStateSource: {},
    taskMetricRollbacks: [],
    taskHallStats: {
        task_hall_full_render_count: 0,
        task_hall_card_patch_count: 0,
        task_hall_hidden_defer_count: 0,
        task_hall_max_patch_queue_age_ms: 0,
    },
    confirmState: null,
    toastState: { timeoutId: null, intervalId: null, remaining: 0, action: null, cancel: null },
    openResourceSelectId: "",
    modelCatalog: {
        items: [],
        catalog: [],
        roles: EMPTY_MODEL_ROLES(),
        roleDrafts: EMPTY_MODEL_ROLES(),
        roleIterations: DEFAULT_ROLE_ITERATIONS(),
        roleIterationDrafts: DEFAULT_ROLE_ITERATIONS(),
        roleConcurrency: DEFAULT_ROLE_CONCURRENCY(),
        roleConcurrencyDrafts: DEFAULT_ROLE_CONCURRENCY(),
        // 负载均衡组：链里用 `group:<key>` 记号占位，成员与预算放在这里。
        loadBalanceGroups: {},
        loadBalanceGroupDrafts: {},
        // 组配置弹窗的表单态：open=false 时不显示；editingKey="" 表示新建。
        // `baseline` 是打开那一刻的值，确认键的重点色按它判；`saving` 只在落盘请求在飞时为真。
        groupDialog: {
            open: false,
            editingKey: "",
            name: "",
            modelKeys: [],
            maxRetryRounds: 1,
            error: "",
            saving: false,
            baseline: { name: "", rounds: "", modelKeys: [] },
        },
        // 全局最大轮数弹窗：只覆盖 主/执行/检验 三条车道；值用输入框原文保存，
        // 空串与 -1 都按不限制（null）落盘。
        iterationsDialog: {
            open: false,
            values: {},
            baseline: {},
            error: "",
            saving: false,
        },
        defaults: DEFAULT_MODEL_DEFAULTS(),
        loading: false,
        saving: false,
        error: "",
        search: "",
        selectedModelKey: "",
        mode: "view",
        // 草稿会话由第一次交互自动开启（models/actions.js 的 ensureModelRoleDraftSession）：
        // 页面上没有「进入编辑」这一步。读侧仍按「有会话读草稿、没会话读服务端」分流，
        // 所以这颗初始值是 false，不是漏改。
        roleEditing: false,
        rolesDirty: false,
        dragState: null,
    },
    treeView: null,
    taskRuntimeSummary: null,
    treeSelectedRoundByNodeId: {},
    treeFocusView: null,
    treeAnchorNode: null,
    treeFoldedNodeIds: new Set(),
    treePan: {
        active: false,
        originNodeId: null,
        startX: 0,
        startY: 0,
        offsetX: 0,
        offsetY: 0,
        baseOffsetX: 0,
        baseOffsetY: 0,
        scale: 1,
        baseScale: 1,
        moved: false,
        suppressClickNodeId: null,
    },
    treeFitOnNextRender: false,
    treeLocateHighlight: null,
    selectedNodeId: null,
    memoryLoadedOnce: false,
    memoryBusy: false,
    memoryError: "",
    memoryQueueItems: [],
    memoryQueueTotal: 0,
    memoryQueueHasMore: false,
    memoryQueuePageSize: 20,
    memoryProcessedItems: [],
    memoryProcessedTotal: 0,
    memoryProcessedHasMore: false,
    memoryProcessedPageSize: 20,
    memoryFailedItems: [],
    memoryFailedTotal: 0,
    memoryFailedHasMore: false,
    memoryFailedPageSize: 20,
    memoryFailedMutationsEnabled: false,
    memoryFailedActionBusy: "",
    memoryDreamBusy: false,
    memoryQueueCancelBusy: "",
    memoryQueueExpanded: {},
    memoryProcessedExpanded: {},
    memoryDetailPreview: {
        open: false,
        kind: "",
        key: "",
        title: "",
        subtitle: "",
        fields: [],
        primaryText: "",
        secondaryText: "",
    },
    memoryNotePreview: {
        open: false,
        busy: false,
        ref: "",
        body: "",
        error: "",
        requestToken: 0,
        editMode: false,
        editBody: "",
        saving: false,
        editable: true,
        // 归并记忆浏览用同一个窗切换两种形态：index=分类列表，note=某份 note 正文。
        // trail 是从列表进来的那一串点开的 ref，最后一项即当前；非 index 入口不填它。
        mode: "note",
        origin: "direct",
        trail: [],
        indexItems: [],
        indexBusy: false,
        indexError: "",
        indexToken: 0,
    },
    memoryBrowser: {
        open: false,
        busy: false,
        error: "",
        items: [],
        total: 0,
        search: "",
        sortKey: "created_at",
        sortDir: "desc",
        requestToken: 0,
        mutationsEnabled: false,
        editMode: false,
        selected: {},
        actionBusy: "",
        editDialog: {
            open: false,
            memoryId: "",
            body: "",
            minimal: "",
            busy: false,
        },
        deleteDialog: {
            open: false,
            memoryIds: [],
            notes: [],
            busy: false,
        },
    },
    memoryLastAlertText: "",
    memoryLastBlockedText: "",
    memoryPollIntervalId: null,
    auditLoadedOnce: false,
    auditPollIntervalId: null,
    auditBadgePollIntervalId: null,
    auditPage: 1,
    auditPageCount: 1,
    auditTotal: 0,
    auditBusy: false,
    auditLatestEventTs: "",
};

const U = {
    nav: [...document.querySelectorAll(".nav-item")],
    theme: document.getElementById("theme-toggle"),
    ceoShell: document.getElementById("ceo-shell"),
    ceoSessionPanel: document.getElementById("ceo-session-panel"),
    ceoSessionPanelToggle: document.getElementById("ceo-session-panel-toggle"),
    ceoSessionTabs: document.getElementById("ceo-session-tabs"),
    ceoSessionTabLocal: document.getElementById("ceo-session-tab-local"),
    ceoSessionTabChannel: document.getElementById("ceo-session-tab-channel"),
    ceoSessionBulkToggle: document.getElementById("ceo-session-bulk-toggle"),
    ceoSessionList: document.getElementById("ceo-session-list"),
    ceoSessionBulkActions: document.getElementById("ceo-session-bulk-actions"),
    ceoSessionBulkDelete: document.getElementById("ceo-session-bulk-delete"),
    ceoSessionBulkSelectAll: document.getElementById("ceo-session-bulk-select-all"),
    ceoSessionCurrent: document.getElementById("ceo-session-current"),
    ceoSessionPinZone: document.getElementById("ceo-session-pin-zone"),
    ceoSessionLinkDrop: document.getElementById("ceo-session-link-drop"),
    ceoNewSession: document.getElementById("ceo-new-session-btn"),
    renameSessionBackdrop: document.getElementById("rename-session-backdrop"),
    renameSessionInput: document.getElementById("rename-session-input"),
    renameSessionCancel: document.getElementById("rename-session-cancel"),
    renameSessionAccept: document.getElementById("rename-session-accept"),
    ceoSessionLinkBackdrop: document.getElementById("ceo-session-link-backdrop"),
    ceoSessionLinkDialog: document.getElementById("ceo-session-link-dialog"),
    ceoSessionLinkBtn: document.getElementById("ceo-session-link-btn"),
    ceoSessionLinkBtnCount: document.getElementById("ceo-session-link-btn-count"),
    ceoSessionLinkedBackdrop: document.getElementById("ceo-session-linked-backdrop"),
    ceoSessionLinkedDialog: document.getElementById("ceo-session-linked-dialog"),
    ceoSessionLinkedList: document.getElementById("ceo-session-linked-list"),
    ceoSessionLinkedError: document.getElementById("ceo-session-linked-error"),
    ceoSessionLinkedSaveBtn: document.getElementById("ceo-session-linked-save-btn"),
    ceoSessionLinkedManageBtn: document.getElementById("ceo-session-linked-manage-btn"),
    ceoSessionLinkedCloseBtn: document.getElementById("ceo-session-linked-close-btn"),
    ceoSessionLinkTabs: document.getElementById("ceo-session-link-tabs"),
    ceoSessionLinkSort: document.getElementById("ceo-session-link-sort"),
    ceoSessionLinkList: document.getElementById("ceo-session-link-list"),
    ceoSessionLinkError: document.getElementById("ceo-session-link-error"),
    ceoSessionLinkSaveBtn: document.getElementById("ceo-session-link-save-btn"),
    ceoSessionLinkCloseBtn: document.getElementById("ceo-session-link-close-btn"),
    ceoFeed: document.getElementById("ceo-chat-feed"),
    ceoScrollToLatestBtn: document.getElementById("ceo-scroll-to-latest-btn"),
    ceoInput: document.getElementById("ceo-input"),
    ceoInputResizeHandle: document.getElementById("ceo-input-resize-handle"),
    ceoAttach: document.getElementById("ceo-attach-btn"),
    ceoVoiceBtn: document.getElementById("ceo-voice-btn"),
    ceoVoiceOptions: document.getElementById("ceo-voice-options"),
    ceoVoiceAutoSend: document.getElementById("ceo-voice-autosend"),
    ceoFileInput: document.getElementById("ceo-file-input"),
    ceoUploadList: document.getElementById("ceo-upload-list"),
    ceoFollowUpQueue: document.getElementById("ceo-follow-up-queue"),
    ceoEditResendBanner: document.getElementById("ceo-edit-resend-banner"),
    ceoContextLoadNotice: document.getElementById("ceo-context-load-notice"),
    ceoModelModePanel: document.getElementById("ceo-model-mode-panel"),
    ceoModelModeBadge: document.getElementById("ceo-model-mode-badge"),
    ceoModelModeUsageFill: document.getElementById("ceo-model-mode-usage-fill"),
    ceoModelModeUsageText: document.getElementById("ceo-model-mode-usage-text"),
    ceoModelModeChain: document.getElementById("ceo-model-mode-chain"),
    ceoModelModePinned: document.getElementById("ceo-model-mode-pinned"),
    ceoModelChainPane: document.getElementById("ceo-model-chain-pane"),
    ceoModelChainHint: document.getElementById("ceo-model-chain-hint"),
    ceoModelChainList: document.getElementById("ceo-model-chain-list"),
    ceoModelChainEmpty: document.getElementById("ceo-model-chain-empty"),
    ceoModelChainConfirm: document.getElementById("ceo-model-chain-confirm"),
    ceoModelChainConfirmText: document.getElementById("ceo-model-chain-confirm-text"),
    ceoModelChainConfirmAccept: document.getElementById("ceo-model-chain-confirm-accept"),
    ceoModelChainConfirmCancel: document.getElementById("ceo-model-chain-confirm-cancel"),
    ceoModelChainActions: document.getElementById("ceo-model-chain-actions"),
    ceoModelChainEdit: document.getElementById("ceo-model-chain-edit"),
    ceoModelChainReset: document.getElementById("ceo-model-chain-reset"),
    ceoModelChainAdd: document.getElementById("ceo-model-chain-add"),
    ceoModelChainApply: document.getElementById("ceo-model-chain-apply"),
    ceoModelPicker: document.getElementById("ceo-model-picker"),
    ceoModelPickerSearch: document.getElementById("ceo-model-picker-search"),
    ceoModelPickerList: document.getElementById("ceo-model-picker-list"),
    ceoModelPickerEmpty: document.getElementById("ceo-model-picker-empty"),
    ceoModelModeNote: document.getElementById("ceo-model-mode-note"),
    ceoMemoryIsolation: document.getElementById("ceo-memory-isolation"),
    ceoMemoryIsolationStatus: document.getElementById("ceo-memory-isolation-status"),
    ceoComposerUsageBrain: document.getElementById("ceo-context-usage-brain"),
    ceoComposerUsageBrainFill: document.getElementById("ceo-context-usage-brain-fill"),
    ceoComposerUsageBrainRing: document.getElementById("ceo-context-usage-brain-ring"),
    ceoComposerUsageBrainHint: document.getElementById("ceo-context-usage-brain-hint"),
    ceoModelRetryFloat: document.getElementById("ceo-model-retry-float"),
    ceoModelRetryPill: document.getElementById("ceo-model-retry-pill"),
    ceoModelRetryPopover: document.getElementById("ceo-model-retry-popover"),
    ceoModelRetryPopoverMeta: document.getElementById("ceo-model-retry-popover-meta"),
    ceoModelRetryPopoverDetail: document.getElementById("ceo-model-retry-popover-detail"),
    ceoBgJobs: document.getElementById("ceo-bg-jobs"),
    ceoBgJobsToggle: document.getElementById("ceo-bg-jobs-toggle"),
    ceoBgJobsCount: document.getElementById("ceo-bg-jobs-count"),
    ceoBgJobsPopover: document.getElementById("ceo-bg-jobs-popover"),
    ceoBgJobsList: document.getElementById("ceo-bg-jobs-list"),
    ceoSend: document.getElementById("ceo-send-btn"),
    ceoInterject: document.getElementById("ceo-interject-btn"),
    ceoModelLiveBadge: document.getElementById("ceo-model-live-badge"),
    viewCeo: document.getElementById("view-ceo"),
    viewTasks: document.getElementById("view-tasks-list"),
    viewSkills: document.getElementById("view-skills"),
    viewTools: document.getElementById("view-tools"),
    viewStickers: document.getElementById("view-stickers"),
    viewMemory: document.getElementById("view-memory"),
    viewModels: document.getElementById("view-models"),
    viewExternal: document.getElementById("view-external"),
    viewSandbox: document.getElementById("view-sandbox"),
    sandboxFrame: document.getElementById("sandbox-frame"),
    viewTaskDetails: document.getElementById("view-task-details"),
    viewAudit: document.getElementById("view-audit"),
    stickerRefresh: document.getElementById("sticker-refresh-btn"),
    stickerSearch: document.getElementById("sticker-search-input"),
    stickerPackList: document.getElementById("sticker-pack-list"),
    stickerPackInfo: document.getElementById("sticker-pack-info"),
    stickerDetail: document.getElementById("sticker-detail"),
    stickerBusyLabel: document.getElementById("sticker-busy-label"),
    stickerUploadInput: document.getElementById("sticker-upload-input"),
    stickerMaxPerReply: document.getElementById("sticker-max-per-reply"),
    stickerInjectedBanner: document.getElementById("sticker-injected-banner"),
    stickerCreatePackBtn: document.getElementById("sticker-create-pack-btn"),
    auditNavBadge: document.getElementById("audit-nav-badge"),
    auditEventList: document.getElementById("audit-event-list"),
    auditEventInfo: document.getElementById("audit-event-info"),
    auditPagePrev: document.getElementById("audit-page-prev"),
    auditPageNext: document.getElementById("audit-page-next"),
    auditRefresh: document.getElementById("audit-refresh-btn"),
    memoryAdminActions: document.getElementById("memory-admin-actions"),
    memoryLocalSyncBtn: document.getElementById("memory-local-sync-btn"),
    memoryLocalSyncBackdrop: document.getElementById("memory-local-sync-backdrop"),
    memoryLocalSyncDialog: document.getElementById("memory-local-sync-dialog"),
    memoryLocalSyncBody: document.getElementById("memory-local-sync-body"),
    memoryLocalSyncClose: document.getElementById("memory-local-sync-close-btn"),
    memoryLocalSyncCancel: document.getElementById("memory-local-sync-cancel-btn"),
    memoryLocalSyncSave: document.getElementById("memory-local-sync-save-btn"),
    memoryRefresh: document.getElementById("memory-refresh-btn"),
    memoryViewCurrent: document.getElementById("memory-view-current-btn"),
    memoryDomainPickerBackdrop: document.getElementById("memory-domain-picker-backdrop"),
    memoryDomainPickerBody: document.getElementById("memory-domain-picker-body"),
    memoryDomainPickerClose: document.getElementById("memory-domain-picker-close-btn"),
    memoryQueueList: document.getElementById("memory-queue-list"),
    memoryQueueInfo: document.getElementById("memory-queue-info"),
    memoryQueueMore: document.getElementById("memory-queue-more-btn"),
    memoryProcessedList: document.getElementById("memory-processed-list"),
    memoryProcessedInfo: document.getElementById("memory-processed-info"),
    memoryProcessedMore: document.getElementById("memory-processed-more-btn"),
    memoryFailedList: document.getElementById("memory-failed-list"),
    memoryFailedInfo: document.getElementById("memory-failed-info"),
    memoryFailedMore: document.getElementById("memory-failed-more-btn"),
    memoryFailedPanel: document.getElementById("memory-failed-panel"),
    memoryDetailBackdrop: null,
    memoryDetailDrawer: null,
    memoryDetailTitle: null,
    memoryDetailSubtitle: null,
    memoryDetailMeta: null,
    memoryDetailPrimary: null,
    memoryDetailSecondary: null,
    memoryDetailActions: null,
    memoryDetailClose: null,
    memoryNoteBackdrop: null,
    memoryNoteDrawer: null,
    memoryNoteTitle: null,
    memoryNoteSubtitle: null,
    memoryNoteStatus: null,
    memoryNoteBody: null,
    memoryNoteClose: null,
    modelHint: document.getElementById("sidebar-model-hint"),
    modelCreate: document.getElementById("model-create-btn"),
    modelRolesCancel: document.getElementById("model-roles-cancel-btn"),
    modelRolesSave: document.getElementById("model-roles-save-btn"),
    modelRoleEditors: document.getElementById("model-role-editors"),
    modelRoleLimitsBar: document.getElementById("model-role-limits-bar"),
    modelSearch: document.getElementById("model-search-input"),
    modelList: document.getElementById("model-list"),
    modelGroupList: document.getElementById("model-group-list"),
    modelGroupCreate: document.getElementById("model-group-create-btn"),
    modelGroupBackdrop: document.getElementById("model-group-backdrop"),
    modelGroupDialog: document.getElementById("model-group-dialog"),
    modelGroupDialogBody: document.getElementById("model-group-dialog-body"),
    modelGroupClose: document.getElementById("model-group-close-btn"),
    modelGroupTitle: document.getElementById("model-group-title"),
    modelGroupCancel: document.getElementById("model-group-cancel-btn"),
    modelGroupConfirm: document.getElementById("model-group-confirm-btn"),
    modelIterationsToggle: document.getElementById("model-iterations-toggle-btn"),
    modelIterationsBackdrop: document.getElementById("model-iterations-backdrop"),
    modelIterationsDialog: document.getElementById("model-iterations-dialog"),
    modelIterationsDialogBody: document.getElementById("model-iterations-dialog-body"),
    modelIterationsClose: document.getElementById("model-iterations-close-btn"),
    modelIterationsCancel: document.getElementById("model-iterations-cancel-btn"),
    modelIterationsConfirm: document.getElementById("model-iterations-confirm-btn"),
    modelDetailEmpty: document.getElementById("model-detail-empty"),
    modelDetail: document.getElementById("model-detail-content"),
    modelBackdrop: document.getElementById("model-detail-backdrop"),
    modelDrawer: document.querySelector(".model-detail-dialog"),
    taskGrid: document.getElementById("task-card-grid"),
    taskPerformanceBar: document.getElementById("task-performance-bar"),
    taskToolbar: document.getElementById("task-toolbar"),
    taskDepthSelect: document.getElementById("task-depth-select"),
    taskDepthHint: document.getElementById("task-depth-hint"),
    taskSearchInput: document.getElementById("task-search-input"),
    taskPageSize: document.getElementById("task-page-size"),
    taskPageInfo: document.getElementById("task-page-info"),
    taskPagePrev: document.getElementById("task-page-prev"),
    taskPageNext: document.getElementById("task-page-next"),
    taskMultiToggle: document.getElementById("task-multi-toggle"),
    taskSelectionBar: document.getElementById("task-selection-bar"),
    taskSelectionCount: document.getElementById("task-selection-count"),
    taskClearSelection: document.getElementById("task-clear-selection"),
    taskSortSelect: document.getElementById("task-sort-select"),
    taskFilterWrap: document.getElementById("task-filter-wrap"),
    taskFilterTrigger: document.getElementById("task-filter-menu-trigger"),
    taskFilterMenu: document.getElementById("task-filter-menu"),
    backToTasks: document.getElementById("back-to-tasks"),
    tdTitle: document.getElementById("td-prompt-text"),
    tdPromptDisclosure: document.getElementById("td-prompt-disclosure"),
    tdStatusPill: document.getElementById("td-status-pill"),
    tdStatus: document.getElementById("td-status"),
    tdActiveCount: document.getElementById("td-active-count"),
    taskErrorLogButton: document.getElementById("task-error-log-btn"),
    taskErrorLogBackdrop: document.getElementById("task-error-log-backdrop"),
    taskErrorLogDrawer: document.getElementById("task-error-log-drawer"),
    taskErrorLogClose: document.getElementById("task-error-log-close"),
    taskErrorLogSummary: document.getElementById("task-error-log-summary"),
    taskErrorLogContent: document.getElementById("task-error-log-content"),
    taskModelConfigButton: document.getElementById("task-model-config-btn"),
    taskModelConfigBackdrop: document.getElementById("task-model-config-backdrop"),
    taskModelConfigDrawer: document.getElementById("task-model-config-drawer"),
    taskModelConfigClose: document.getElementById("task-model-config-close"),
    taskModelConfigBody: document.getElementById("task-model-config-body"),
    taskModelConfigSave: document.getElementById("task-model-config-save"),
    taskModelConfigStatus: document.getElementById("task-model-config-status"),
    taskTreeResetRounds: document.getElementById("task-tree-reset-rounds-btn"),
    taskTreeSearch: document.getElementById("task-tree-search"),
    taskTreeSearchInput: document.getElementById("task-tree-search-input"),
    taskTreeSearchResults: document.getElementById("task-tree-search-results"),
    tree: document.getElementById("org-tree-container"),
    treeFloatingTools: document.getElementById("task-tree-floating-tools"),
    taskSelectionEmpty: document.getElementById("task-selection-empty-inline"),
    taskDetailBackdrop: document.getElementById("task-detail-backdrop"),
    taskDetailDrawer: document.getElementById("task-detail-drawer"),
    taskTokenButton: null,
    taskTokenBackdrop: null,
    taskTokenDrawer: null,
    taskTokenContent: null,
    taskTokenClose: null,
    artifactList: document.getElementById("artifact-list"),
    artifactContent: document.getElementById("artifact-content"),
    nodeContextDisclosure: document.getElementById("node-context-disclosure"),
    feedTitle: document.getElementById("feed-target-name"),
    detail: document.getElementById("agent-detail-view"),
    adStatus: document.getElementById("ad-status"),
    adTokenSummary: document.getElementById("ad-token-summary"),
    adInitialPrompt: document.getElementById("ad-initial-prompt"),
    taskFlowBox: document.getElementById("task-flow-box"),
    adFlow: document.getElementById("ad-input"),
    adMessages: document.getElementById("ad-messages"),
    adMessageTabs: document.getElementById("ad-message-tabs"),
    adNoticeComposer: document.getElementById("ad-notice-composer"),
    adNoticeInput: document.getElementById("ad-notice-input"),
    adNoticeSend: document.getElementById("ad-notice-send"),
    adSpawnReviews: document.getElementById("ad-spawn-reviews"),
    adOutput: document.getElementById("ad-output"),
    adAcceptance: document.getElementById("ad-check"),
    adErrorHistory: document.getElementById("ad-error-history"),
    adErrorHistoryRefresh: document.getElementById("ad-error-history-refresh"),
    adFlowHeading: document.getElementById("ad-input")?.closest(".agent-detail-section")?.querySelector("h4"),
    adMessagesHeading: document.getElementById("ad-messages")?.closest(".agent-detail-section")?.querySelector("h4"),
    adSpawnReviewsHeading: document.getElementById("ad-spawn-reviews")?.closest(".agent-detail-section")?.querySelector("h4"),
    adOutputHeading: document.getElementById("ad-output")?.closest(".agent-detail-section")?.querySelector("h4"),
    adAcceptanceHeading: document.getElementById("ad-check")?.closest(".agent-detail-section")?.querySelector("h4"),
    artifactHeading: document.getElementById("artifact-list")?.closest(".agent-detail-section")?.querySelector("h4"),
    adOutputSection: document.getElementById("ad-output")?.closest(".agent-detail-section"),
    adLogsSection: document.getElementById("ad-logs")?.closest(".agent-detail-section"),
    taskNodeModelRetryFloat: document.getElementById("task-node-model-retry-float"),
    taskNodeModelRetryPill: document.getElementById("task-node-model-retry-pill"),
    taskNodeModelRetryPopover: document.getElementById("task-node-model-retry-popover"),
    taskNodeModelRetryPopoverMeta: document.getElementById("task-node-model-retry-popover-meta"),
    taskNodeModelRetryPopoverDetail: document.getElementById("task-node-model-retry-popover-detail"),
    nodeEmpty: document.getElementById("task-node-empty"),
    closeAgent: document.getElementById("close-agent-btn"),
    skillSearch: document.getElementById("skill-search-input"),
    skillRisk: document.getElementById("skill-risk-filter"),
    skillStatus: document.getElementById("skill-status-filter"),
    skillList: document.getElementById("skill-list"),
    skillPageSize: document.getElementById("skill-page-size"),
    skillPageInfo: document.getElementById("skill-page-info"),
    skillPagePrev: document.getElementById("skill-page-prev"),
    skillPageNext: document.getElementById("skill-page-next"),
    skillEmpty: document.getElementById("skill-detail-empty"),
    skillDetail: document.getElementById("skill-detail-content"),
    skillBackdrop: document.getElementById("skill-detail-backdrop"),
    skillDrawer: document.querySelector(".skill-detail-panel"),
    skillRefresh: document.getElementById("skill-refresh-btn"),
    skillSave: document.getElementById("skill-save-btn"),
    toolSearch: document.getElementById("tool-search-input"),
    toolStatus: document.getElementById("tool-status-filter"),
    toolRisk: document.getElementById("tool-risk-filter"),
    toolList: document.getElementById("tool-list"),
    toolPageSize: document.getElementById("tool-page-size"),
    toolPageInfo: document.getElementById("tool-page-info"),
    toolPagePrev: document.getElementById("tool-page-prev"),
    toolPageNext: document.getElementById("tool-page-next"),
    toolEmpty: document.getElementById("tool-detail-empty"),
    toolDetail: document.getElementById("tool-detail-content"),
    toolBackdrop: document.getElementById("tool-detail-backdrop"),
    toolDrawer: document.querySelector(".tool-detail-panel"),
    toolRefresh: document.getElementById("tool-refresh-btn"),
    toolSave: document.getElementById("tool-save-btn"),
    toast: document.getElementById("app-toast"),
    toastTitle: document.getElementById("app-toast-title"),
    toastText: document.getElementById("app-toast-text"),
    toastClose: document.getElementById("app-toast-close"),
    toastIcon: document.getElementById("app-toast-icon"),
    toastAction: document.getElementById("app-toast-action"),
    toastCancel: document.getElementById("app-toast-cancel"),
    taskLoadNotice: document.getElementById("task-load-notice"),
    taskLoadNoticeText: document.getElementById("task-load-notice-text"),
    confirmBackdrop: document.getElementById("confirm-backdrop"),
    confirmTitle: document.getElementById("confirm-title"),
    confirmText: document.getElementById("confirm-text"),
    confirmOptions: document.getElementById("confirm-options"),
    confirmInputRow: document.getElementById("confirm-input-row"),
    confirmInputLabel: document.getElementById("confirm-input-label"),
    confirmInput: document.getElementById("confirm-input"),
    confirmError: document.getElementById("confirm-error"),
    confirmCheckbox: document.getElementById("confirm-checkbox"),
    confirmCheckboxLabel: document.getElementById("confirm-checkbox-label"),
    confirmCheckboxHint: document.getElementById("confirm-checkbox-hint"),
    confirmCheckboxDetails: document.getElementById("confirm-checkbox-details"),
    confirmCancel: document.getElementById("confirm-cancel"),
    confirmAccept: document.getElementById("confirm-accept"),
    projectSettings: document.getElementById("project-settings-btn"),
    projectSettingsBackdrop: document.getElementById("project-settings-backdrop"),
    projectSettingsDialog: document.getElementById("project-settings-dialog"),
    projectSettingsClose: document.getElementById("project-settings-close-btn"),
    projectSettingsQrBtn: document.getElementById("project-settings-qq-qr-btn"),
    projectSettingsQrPopover: document.getElementById("project-settings-qq-qr-popover"),
    projectSettingsQrImage: document.getElementById("project-settings-qq-qr-image"),
    projectSettingsQrPlaceholder: document.getElementById("project-settings-qq-qr-placeholder"),
    starGuideBanner: document.getElementById("star-guide-banner"),
    starGuideDismiss: document.getElementById("star-guide-dismiss-btn"),
    projectSettingsOpenPassword: document.getElementById("project-settings-open-password-btn"),
    projectSettingsOpenBundle: document.getElementById("project-settings-open-bundle-btn"),
    zoom: document.getElementById("project-settings-zoom"),
    zoomShell: document.getElementById("project-settings-zoom-shell"),
    zoomValue: document.getElementById("project-settings-zoom-value"),
    readingScale: document.getElementById("project-settings-reading-scale"),
    readingScaleShell: document.getElementById("project-settings-reading-scale-shell"),
    readingScaleValue: document.getElementById("project-settings-reading-scale-value"),
    updateNavDot: document.getElementById("update-nav-dot"),
    projectSettingsCheckDot: document.getElementById("project-settings-check-dot"),
    projectSettingsCheckUpdate: document.getElementById("project-settings-check-update-btn"),
    projectSettingsCheckUpdateLabel: document.getElementById("project-settings-check-update-label"),
    projectSettingsVersion: document.getElementById("project-settings-version"),
    updateConflictBlock: document.getElementById("update-conflict-block"),
    updateConflictHeadline: document.getElementById("update-conflict-headline"),
    updateConflictNegiBtn: document.getElementById("update-conflict-negi-btn"),
    updateReleaseBackdrop: document.getElementById("update-release-backdrop"),
    updateReleaseDialog: document.getElementById("update-release-dialog"),
    updateReleaseTitle: document.getElementById("update-release-title"),
    updateReleaseNotes: document.getElementById("update-release-notes"),
    updateReleaseHint: document.getElementById("update-release-hint"),
    updateReleaseManualLink: document.getElementById("update-release-manual-link"),
    updateReleaseCancel: document.getElementById("update-release-cancel-btn"),
    updateReleaseApply: document.getElementById("update-release-apply-btn"),
    configBundleBackdrop: document.getElementById("config-bundle-backdrop"),
    configBundleDialog: document.getElementById("config-bundle-dialog"),
    configBundleClose: document.getElementById("config-bundle-close-btn"),
    configBundleBack: document.getElementById("config-bundle-back-btn"),
    configBundleMenu: document.getElementById("config-bundle-menu"),
    configBundleMenuImport: document.getElementById("config-bundle-menu-import-btn"),
    configBundleMenuExport: document.getElementById("config-bundle-menu-export-btn"),
    configBundleExportPanel: document.getElementById("config-bundle-export-panel"),
    configBundleImportPanel: document.getElementById("config-bundle-import-panel"),
    configBundleImportRest: document.getElementById("config-bundle-import-rest"),
    configBundleUseProjectPassword: document.getElementById("config-bundle-use-project-password"),
    configBundleExportConfig: document.getElementById("config-bundle-export-config"),
    configBundleExportMemory: document.getElementById("config-bundle-export-memory"),
    configBundleExportPersona: document.getElementById("config-bundle-export-persona"),
    configBundleExportStickers: document.getElementById("config-bundle-export-stickers"),
    configBundleExportPasswordField: document.getElementById("config-bundle-export-password-field"),
    configBundleExportConfirmField: document.getElementById("config-bundle-export-confirm-field"),
    configBundleExportPassword: document.getElementById("config-bundle-export-password"),
    configBundleExportConfirm: document.getElementById("config-bundle-export-confirm"),
    configBundleExport: document.getElementById("config-bundle-export-btn"),
    configBundleImportFile: document.getElementById("config-bundle-import-file"),
    configBundleImportPick: document.getElementById("config-bundle-import-pick-btn"),
    configBundleImportName: document.getElementById("config-bundle-import-name"),
    configBundleImportConfig: document.getElementById("config-bundle-import-config"),
    configBundleImportMemory: document.getElementById("config-bundle-import-memory"),
    configBundleImportPersona: document.getElementById("config-bundle-import-persona"),
    configBundleImportStickers: document.getElementById("config-bundle-import-stickers"),
    configBundleImportPassword: document.getElementById("config-bundle-import-password"),
    configBundleImport: document.getElementById("config-bundle-import-btn"),
    configBundleExportResources: document.getElementById("config-bundle-export-resources"),
    configBundleExportOutput: document.getElementById("config-bundle-export-output"),
    configBundleImportResources: document.getElementById("config-bundle-import-resources"),
    configBundleImportOutput: document.getElementById("config-bundle-import-output"),
    configBundleExportResourcesCount: document.getElementById("config-bundle-export-resources-count"),
    configBundleExportSessions: document.getElementById("config-bundle-export-sessions"),
    configBundleImportSessions: document.getElementById("config-bundle-import-sessions"),
    configBundleExportSessionsCount: document.getElementById("config-bundle-export-sessions-count"),
    configBundleRecentList: document.getElementById("config-bundle-recent-list"),
    bundleSessionPickerBackdrop: document.getElementById("bundle-session-picker-backdrop"),
    bundleSessionPickerDialog: document.getElementById("bundle-session-picker-dialog"),
    bundleSessionPickerClose: document.getElementById("bundle-session-picker-close-btn"),
    bundleSessionPickerCancel: document.getElementById("bundle-session-picker-cancel-btn"),
    bundleSessionPickerConfirm: document.getElementById("bundle-session-picker-confirm-btn"),
    bundleSessionPickerAll: document.getElementById("bundle-session-picker-all-btn"),
    bundleSessionPickerInvert: document.getElementById("bundle-session-picker-invert-btn"),
    bundleSessionPickerList: document.getElementById("bundle-session-picker-list"),
    bundleSessionPickerCount: document.getElementById("bundle-session-picker-count"),
    bundleSessionPickerStatus: document.getElementById("bundle-session-picker-status"),
    bundleResourcePickerBackdrop: document.getElementById("bundle-resource-picker-backdrop"),
    bundleResourcePickerDialog: document.getElementById("bundle-resource-picker-dialog"),
    bundleResourcePickerClose: document.getElementById("bundle-resource-picker-close-btn"),
    bundleResourcePickerCancel: document.getElementById("bundle-resource-picker-cancel-btn"),
    bundleResourcePickerConfirm: document.getElementById("bundle-resource-picker-confirm-btn"),
    bundleResourcePickerAll: document.getElementById("bundle-resource-picker-all-btn"),
    bundleResourcePickerInvert: document.getElementById("bundle-resource-picker-invert-btn"),
    bundleResourcePickerSkills: document.getElementById("bundle-resource-picker-skills"),
    bundleResourcePickerTools: document.getElementById("bundle-resource-picker-tools"),
    bundleResourcePickerCount: document.getElementById("bundle-resource-picker-count"),
    bundleResourcePickerStatus: document.getElementById("bundle-resource-picker-status"),
    bundleImportPreviewBackdrop: document.getElementById("bundle-import-preview-backdrop"),
    bundleImportPreviewDialog: document.getElementById("bundle-import-preview-dialog"),
    bundleImportPreviewClose: document.getElementById("bundle-import-preview-close-btn"),
    bundleImportPreviewCancel: document.getElementById("bundle-import-preview-cancel-btn"),
    bundleImportPreviewContinue: document.getElementById("bundle-import-preview-continue-btn"),
    bundleImportPreviewAll: document.getElementById("bundle-import-preview-all-btn"),
    bundleImportPreviewInvert: document.getElementById("bundle-import-preview-invert-btn"),
    bundleImportPreviewSkills: document.getElementById("bundle-import-preview-skills"),
    bundleImportPreviewTools: document.getElementById("bundle-import-preview-tools"),
    bundleImportPreviewCount: document.getElementById("bundle-import-preview-count"),
    bundleImportPreviewSummary: document.getElementById("bundle-import-preview-summary"),
    bundleImportPreviewResources: document.getElementById("bundle-import-preview-resources"),
    passwordChangeBackdrop: document.getElementById("password-change-backdrop"),
    passwordChangeDialog: document.getElementById("password-change-dialog"),
    passwordChangeClose: document.getElementById("password-change-close-btn"),
    projectSettingsCurrentPassword: document.getElementById("project-settings-current-password"),
    projectSettingsNewPassword: document.getElementById("project-settings-new-password"),
    projectSettingsNewPasswordConfirm: document.getElementById("project-settings-new-password-confirm"),
    projectSettingsChangePassword: document.getElementById("project-settings-change-password-btn"),
    projectSettingsAutostartRow: document.getElementById("project-settings-autostart-row"),
    projectSettingsAutostart: document.getElementById("project-settings-autostart"),
    projectSettingsLock: document.getElementById("project-settings-lock-btn"),
    projectSettingsExit: document.getElementById("project-settings-exit-btn"),
    projectSettingsDataRootPath: document.getElementById("project-settings-data-root-path"),
    projectSettingsDataRootSource: document.getElementById("project-settings-data-root-source"),
    projectSettingsDataRootChange: document.getElementById("project-settings-data-root-change-btn"),
    projectSettingsDataRootOpen: document.getElementById("project-settings-data-root-open-btn"),
};

const esc = (v) => String(v ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;");
// lucide 把 `<i data-lucide>` 换成 `<svg>` 时连属性一起复制，所以 `[data-lucide]` 这个待渲染
// 集合永远非空：每一次 createIcons() 都会把整份文档的图标重画一遍（实测 1654 个 = 38–58 ms，
// 且随文档变大线性上涨：633→11–25 ms、2885→46–103 ms）。画完摘掉 svg 上的标记，下一趟只剩
// 真正待渲染的 `<i>`。没有代码读这个属性的值，CSS 也不选 `svg[data-lucide]`。
const ICON_MARKER_ATTR = "data-lucide";
const clearRenderedIconMarkers = () => {
    document.querySelectorAll(`svg[${ICON_MARKER_ATTR}]`).forEach((node) => node.removeAttribute(ICON_MARKER_ATTR));
};
const runIconPass = () => {
    if (!window.lucide || typeof lucide.createIcons !== "function") return;
    lucide.createIcons();
    clearRenderedIconMarkers();
};
let __iconsRafId = 0;
const icons = (force = false) => {
    if (!window.lucide || typeof lucide.createIcons !== "function") return;
    if (force) {
        if (__iconsRafId) window.cancelAnimationFrame(__iconsRafId);
        __iconsRafId = 0;
        runIconPass();
        return;
    }
    if (__iconsRafId) return;
    __iconsRafId = window.requestAnimationFrame(() => {
        __iconsRafId = 0;
        runIconPass();
    });
};
const roleKey = (v) => (["ceo", "inspection", "checker"].includes(String(v).toLowerCase()) ? (String(v).toLowerCase() === "ceo" ? "ceo" : "inspection") : "execution");
const roleLabel = (v) => ({ ceo: "主Agent", execution: "执行", inspection: "检验" }[roleKey(v)]);
const pStatus = (v) => String(v || "").trim().toLowerCase();
const MD_TOKEN_MARKER = "\uE000";
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
const activeSessionId = () => String(S.activeSessionId || ApiClient.getActiveSessionId()).trim() || ApiClient.getActiveSessionId();
// 轨迹根的会话锚点：轨道渲染的测试沙箱不带 ApiClient，取不到会话键时留空
// （节点侧与默认作用域解析都按本地走），不能为此抛错打断渲染。
function traceNoteSessionKey() {
    const stateId = String(S?.activeSessionId || "").trim();
    if (stateId) return stateId;
    if (typeof ApiClient !== "undefined" && typeof ApiClient.getActiveSessionId === "function") {
        return String(ApiClient.getActiveSessionId() || "").trim();
    }
    return "";
}

function activeSessionItem() {
    const key = activeSessionId();
    return (S.ceoSessions || []).find((item) => String(item?.session_id || "").trim() === key) || null;
}

function isChannelSessionItem(item) {
    if (String(item?.session_family || "").trim() === "channel") return true;
    const origin = String(item?.session_origin || "").trim();
    if (origin === "china" || origin === "external") return true;
    const sessionId = String(item?.session_id || "").trim();
    return sessionId.startsWith("china:") || sessionId.startsWith("ext:");
}

function deriveCeoChannelId(item = {}) {
    const explicit = String(item?.channel_id || "").trim();
    if (explicit) return explicit;
    const sessionId = String(item?.session_id || "").trim();
    if (sessionId.startsWith("ext:")) {
        const bridgeId = String(sessionId.split(":")[1] || "").trim();
        return bridgeId ? `ext:${bridgeId}` : "";
    }
    if (sessionId.startsWith("china:")) {
        return String(sessionId.split(":")[1] || "").trim();
    }
    return "";
}

function displayChannelGroupLabel(channelId) {
    const raw = String(channelId || "").trim();
    if (raw.startsWith("ext:")) {
        // 备注由后端写进 group.label / patch 的 channel_label；这里只是拿不到分组标题时的
        // 兜底，只按渠道类型命名，拿不到备注就退化成渠道名，不再拼「外部桥接 · <桥接 id>」。
        const bridgeId = raw.slice(4).trim().toLowerCase();
        return bridgeId === "qq-official" || bridgeId.startsWith("qq-official-") ? "QQ" : "外部桥接";
    }
    return displayChinaChannelLabel(raw);
}

function ceoChannelGroupLabel(channelId) {
    const key = String(channelId || "").trim();
    if (!key) return "";
    const group = (Array.isArray(S.ceoChannelGroups) ? S.ceoChannelGroups : [])
        .find((entry) => String(entry?.channel_id || "").trim() === key);
    return String(group?.label || "").trim();
}

function displayCeoChannelTag(item) {
    // 渠道备注优先：分组标题由后端按备注解析（QQ 账号备注 / 桥接 token 备注），
    // 目录里还没有该分组时才退化成渠道类型名。
    const channelId = deriveCeoChannelId(item);
    return ceoChannelGroupLabel(channelId) || displayChannelGroupLabel(channelId) || "渠道";
}

function activeSessionIsReadonly() {
    return !!activeSessionItem()?.is_readonly;
}

// 两条轴各判各的：can_message 管"能不能往里发"，is_readonly 管"历史能不能改"。
// 目录里查不到该行（刚建的本地会话）按可写处理，与服务端未下发时同样回退旧语义。
function activeSessionCanMessage() {
    const item = activeSessionItem();
    if (!item) return true;
    return typeof item.can_message === "boolean" ? item.can_message : !item.is_readonly;
}

function displayChinaChannelLabel(channelId) {
    return ({
        qqbot: "QQ Bot",
        dingtalk: "DingTalk",
        wecom: "企业微信",
        "wecom-app": "企业微信应用",
        "wecom-kf": "企业微信客服",
        "wechat-mp": "微信公众号",
        "feishu-china": "飞书",
    }[String(channelId || "").trim()] || String(channelId || "未知").trim() || "未知");
}

function flattenChannelGroups(groups = []) {
    const rows = [];
    (Array.isArray(groups) ? groups : []).forEach((group) => {
        const items = Array.isArray(group?.items) ? group.items : [];
        items.forEach((item) => rows.push(item));
    });
    return rows;
}

function ceoChannelUnreadTotal(items = []) {
    // 与卡片角标同一口径：当前会话的 unread 恒为 0，所以合计里也剔掉它。
    const activeId = activeSessionId();
    return (Array.isArray(items) ? items : [])
        .map((item) => String(item?.session_id || "").trim())
        .filter((sessionId) => sessionId && sessionId !== activeId)
        .reduce((total, sessionId) => total + sessionUnreadCount(sessionId), 0);
}

function clearCeoBulkSelection() {
    S.ceoSelectedSessionIds = new Set();
}

function isCeoBulkSessionSelected(sessionId) {
    const key = String(sessionId || "").trim();
    return !!key && S.ceoSelectedSessionIds instanceof Set && S.ceoSelectedSessionIds.has(key);
}

function toggleCeoBulkMode(force = null) {
    const next = force == null ? !S.ceoBulkMode : !!force;
    if (next && !S.ceoSessionPanelExpanded) return false;
    if (S.ceoBulkMode === next) return next;
    S.ceoBulkMode = next;
    closeCeoSessionMenus();
    if (!next) clearCeoBulkSelection();
    renderCeoSessions();
    syncCeoSessionActions();
    return next;
}

function toggleCeoBulkSessionSelection(sessionId) {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    const next = new Set(S.ceoSelectedSessionIds instanceof Set ? [...S.ceoSelectedSessionIds] : []);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    S.ceoSelectedSessionIds = next;
    return next.has(key);
}

function areAllVisibleCeoBulkSessionsSelected() {
    const ids = visibleCeoBulkSelectableSessionIds();
    return ids.length > 0 && ids.every((sessionId) => isCeoBulkSessionSelected(sessionId));
}

function toggleCeoBulkSelectAll() {
    const ids = visibleCeoBulkSelectableSessionIds();
    const allSelected = ids.length > 0 && ids.every((sessionId) => isCeoBulkSessionSelected(sessionId));
    S.ceoSelectedSessionIds = allSelected ? new Set() : new Set(ids);
    return S.ceoSelectedSessionIds.size;
}

function toggleCeoBulkChannelSelection(channelId) {
    // 渠道组级全选：整组已选则整组取消，否则补齐；组外已勾的会话原样保留。
    const ids = [...ceoChannelGroupSessionIds(channelId)];
    if (!ids.length) return 0;
    const next = new Set(S.ceoSelectedSessionIds instanceof Set ? [...S.ceoSelectedSessionIds] : []);
    const allSelected = ids.every((sessionId) => next.has(sessionId));
    ids.forEach((sessionId) => {
        if (allSelected) next.delete(sessionId);
        else next.add(sessionId);
    });
    S.ceoSelectedSessionIds = next;
    return next.size;
}

function ceoSessionCreatedTime(session) {
    const item = session && typeof session === "object" ? session : {};
    return String(item.created_at || item.updated_at || "").trim();
}

function ceoSessionManualRank(sessionId) {
    const order = Array.isArray(S.ceoSessionOrder) ? S.ceoSessionOrder : [];
    if (!order.length) return -1;
    return order.indexOf(String(sessionId || "").trim());
}

// 置顶位次 -1＝没置顶；置顶块整体排在手动区之上，块内按数组顺序。
function ceoSessionPinRank(sessionId) {
    const pinned = Array.isArray(S.ceoSessionPinned) ? S.ceoSessionPinned : [];
    if (!pinned.length) return -1;
    return pinned.indexOf(String(sessionId || "").trim());
}

function ceoChannelSessionManualRank(sessionId) {
    const order = Array.isArray(S.ceoChannelOrder) ? S.ceoChannelOrder : [];
    if (!order.length) return -1;
    return order.indexOf(String(sessionId || "").trim());
}

function sortChannelGroupItems(items = []) {
    const typeOrder = { dm: 0, group: 1, thread: 2 };
    return (Array.isArray(items) ? items : []).toSorted((left, right) => {
        // 组内手动位次优先（拖动过的行才有位次）；没位次的仍按类型+时间，
        // 且与新会话在本地的待遇一致：浮在位次区之上。
        const leftRank = ceoChannelSessionManualRank(left?.session_id);
        const rightRank = ceoChannelSessionManualRank(right?.session_id);
        if (leftRank !== rightRank) {
            if (leftRank < 0) return -1;
            if (rightRank < 0) return 1;
            return leftRank - rightRank;
        }
        const leftType = String(left?.chat_type || "dm").trim();
        const rightType = String(right?.chat_type || "dm").trim();
        const typeDiff = (typeOrder[leftType] ?? 9) - (typeOrder[rightType] ?? 9);
        if (typeDiff !== 0) return typeDiff;
        const leftTime = String(ceoSessionDisplayTime(left) || "");
        const rightTime = String(ceoSessionDisplayTime(right) || "");
        if (leftTime !== rightTime) return rightTime.localeCompare(leftTime);
        return String(left?.session_id || "").localeCompare(String(right?.session_id || ""));
    });
}

function normalizeCeoChannelGroups(groups = []) {
    return (Array.isArray(groups) ? groups : []).map((group) => ({
        ...group,
        items: sortChannelGroupItems(group?.items || []),
    }));
}

function ceoSessionGlyph(item = {}) {
    const title = String(item?.title || item?.channel_id || item?.session_id || "").trim();
    const compactChars = [...title].filter((ch) => String(ch || "").trim() && !/^[()[\]{}<>《》【】'"`~!@#$%^&*_=+|\\/:;,.?-]$/.test(ch));
    if (compactChars.length) {
        const cjkChars = compactChars.filter((ch) => /[\u3400-\u9fff]/.test(ch));
        if (cjkChars.length) return cjkChars.slice(0, 2).join("");
        const asciiTokens = title
            .split(/[\s_.\-/:|]+/)
            .map((token) => token.replace(/[^A-Za-z0-9]/g, ""))
            .filter(Boolean);
        if (asciiTokens.length >= 2) return `${asciiTokens[0][0]}${asciiTokens[1][0]}`.toUpperCase();
        const asciiChars = compactChars.filter((ch) => /[A-Za-z0-9]/.test(ch)).join("").toUpperCase();
        if (asciiChars) return asciiChars.slice(0, 2);
        return compactChars.slice(0, 2).join("").toUpperCase();
    }
    const chatType = String(item?.chat_type || "").trim().toLowerCase();
    if (chatType === "group") return "#";
    if (chatType === "thread") return "T";
    if (String(item?.session_family || "").trim() === "channel") return "@";
    return "S";
}

function formatSessionTime(value) {
    const raw = String(value || "").trim();
    if (!raw) return "No activity yet";
    return formatClock(raw, { withDate: true, withYear: true });
}

// 时钟读数的唯一出口：形状自己拼，一次都不问宿主 locale。
// `toLocaleString()` 在英文浏览器给 `9/23/2026, 11:55:11 PM`（连 12 小时制一起换）、
// 德文给 `23.9.2026, 23:55:11`，而这一串被静默行、回合轨道、记忆行、节点详情、
// 任务卡与会话列表共用；显式传 `"zh-CN"` 也仍随 ICU 数据变（月日不补零、年用斜杠），
// 判据只能写成正则——那正是这三条断言在英文 runner 上长期红着的成因。
function formatClock(value, { withDate = false, withYear = false } = {}) {
    const raw = String(value || "").trim();
    if (!raw) return "";
    const parsed = new Date(raw);
    if (Number.isNaN(parsed.getTime())) return raw;
    const pad = (part) => String(part).padStart(2, "0");
    const clock = `${pad(parsed.getHours())}:${pad(parsed.getMinutes())}:${pad(parsed.getSeconds())}`;
    if (!withDate) return clock;
    const month = pad(parsed.getMonth() + 1);
    const day = pad(parsed.getDate());
    if (!withYear) return `${month}/${day} ${clock}`;
    return `${parsed.getFullYear()}-${month}-${day} ${clock}`;
}

// 同一日历日（浏览器本地时区）：`formatCompactTime` 判「今天」与静默折叠行判
// 「区间跨日」都是这一个谓词，写成两份早晚会分叉。
function isSameClockDay(first, second) {
    return !!first && !!second
        && first.getFullYear() === second.getFullYear()
        && first.getMonth() === second.getMonth()
        && first.getDate() === second.getDate();
}

function parseClockDate(value) {
    const raw = String(value || "").trim();
    if (!raw) return null;
    const parsed = new Date(raw);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
}

function formatCompactTime(value) {
    const raw = String(value || "").trim();
    if (!raw) return "";
    const parsed = parseClockDate(raw);
    if (!parsed) return raw;
    // 同日只留时分秒，跨日补 `MM/DD`：这条形状的判据在
    // `org_graph_app.ceo_silent_turn.test.js` 里，形状本身归 formatClock。
    return formatClock(raw, { withDate: !isSameClockDay(parsed, new Date()) });
}

function ceoSessionDisplayTime(session) {
    const item = session && typeof session === "object" ? session : {};
    return String(item.last_llm_output_at || item.updated_at || item.created_at || "").trim();
}

function normalizeInt(value, fallback = 0) {
    const next = Number(value);
    return Number.isFinite(next) ? Math.trunc(next) : Math.trunc(fallback);
}

function parseNonNegativeInteger(value) {
    const trimmed = String(value ?? "").trim();
    if (!/^\d+$/.test(trimmed)) return null;
    const next = Number(trimmed);
    return Number.isSafeInteger(next) ? next : null;
}

function countMatches(text, pattern) {
    if (!(pattern instanceof RegExp)) return 0;
    const matches = String(text || "").match(pattern);
    return Array.isArray(matches) ? matches.length : 0;
}

function decodeJsonStringLiteral(text) {
    const trimmed = String(text || "").trim();
    if (!(trimmed.startsWith('"') && trimmed.endsWith('"'))) return "";
    try {
        const parsed = JSON.parse(trimmed);
        return typeof parsed === "string" ? parsed : "";
    } catch {
        return "";
    }
}

// 一格显示的正文上限与服务端「一屏内容」契约同源（g3ku/content/navigation.py 的
// OPEN_EXCERPT_CHAR_LIMIT），不是新档：超过它就不交给浏览器排版，改走「查看完整」。
const TRACE_DISPLAY_CHAR_LIMIT = 16000;
const TRACE_DISPLAY_OMITTED_PATTERN = /\n\n……（本面板只显示前[\s\S]*$/;

function capTraceDisplayText(text) {
    const value = String(text ?? "");
    if (value.length <= TRACE_DISPLAY_CHAR_LIMIT) return value;
    return `${value.slice(0, TRACE_DISPLAY_CHAR_LIMIT)}\n\n……（本面板只显示前 ${TRACE_DISPLAY_CHAR_LIMIT} 字符，点「查看完整」看全文）`;
}

function decodeEscapedDisplayText(value) {
    const raw = String(value ?? "");
    if (!raw.trim()) return "";
    // 巨型正文原样返回：下面五遍全文扫描 + 两次整串 replace 只是为了判断转义形态，
    // 几 MB 的载荷光这几步就够把主线程占满（2026-10-11 点开 7 MB 节点详情实测）。
    if (raw.length > TRACE_DISPLAY_CHAR_LIMIT) return raw;

    const quotedDecoded = decodeJsonStringLiteral(raw);
    if (quotedDecoded) return quotedDecoded;

    const actualLineBreaks = countMatches(raw, /\r\n|\r|\n/g);
    const escapedLineBreaks = countMatches(raw, /\\r\\n|\\n|\\r/g);
    const plainEscapedLineBreaks = countMatches(raw, /(^|[^\\])(?:\\r\\n|\\n|\\r)/g);
    const escapedQuotes = countMatches(raw, /\\"/g);
    const escapedUnicode = countMatches(raw, /\\u[0-9a-fA-F]{4}/g);
    const likelyStructured = /^[\s"'[{(]/.test(raw);
    const shouldDecodeEscapes = plainEscapedLineBreaks >= 1 || (
        actualLineBreaks === 0 && (
            escapedLineBreaks >= 2
            || (escapedLineBreaks >= 1 && (escapedQuotes > 0 || escapedUnicode > 0 || likelyStructured))
            || escapedUnicode > 0
        )
    );

    if (!shouldDecodeEscapes) return raw;

    try {
        return JSON.parse(`"${raw
            .replace(/\\/g, "\\\\")
            .replace(/"/g, '\\"')
            .replace(/\u2028/g, "\\u2028")
            .replace(/\u2029/g, "\\u2029")}"`);
    } catch {
        return raw
            .replace(/\\r\\n/g, "\n")
            .replace(/\\n/g, "\n")
            .replace(/\\r/g, "\n")
            .replace(/\\t/g, "\t")
            .replace(/\\"/g, '"')
            .replace(/\\\\/g, "\\");
    }
}

function readableText(value, { decodeEscapes = false, emptyText = "" } = {}) {
    const raw = String(value ?? "");
    if (!raw.trim()) return emptyText;
    return decodeEscapes ? decodeEscapedDisplayText(raw) : raw;
}

function shouldDecodeArtifactContent(artifact, content) {
    const kind = String(artifact?.kind || "").trim().toLowerCase();
    const title = String(artifact?.title || "").trim().toLowerCase();
    if (kind === "patch") return false;
    if (/(output|log|trace|result|stdout|stderr)/.test(kind)) return true;
    if (/(output|log|trace|stdout|stderr)/.test(title)) return true;
    const raw = String(content ?? "");
    return !!decodeJsonStringLiteral(raw) || countMatches(raw, /\\r\\n|\\n|\\r/g) >= 2;
}

function tryParseJsonText(text) {
    const raw = String(text ?? "").trim();
    if (!raw) return null;
    try {
        return JSON.parse(raw);
    } catch {
        return null;
    }
}

function hasMeaningfulArtifactValue(value) {
    if (value === null || value === undefined) return false;
    if (typeof value === "string") return !!value.trim();
    if (typeof value === "number" || typeof value === "boolean") return true;
    if (Array.isArray(value)) return value.some((item) => hasMeaningfulArtifactValue(item));
    if (typeof value === "object") return Object.values(value).some((item) => hasMeaningfulArtifactValue(item));
    return false;
}

function extractPrimaryArtifactText(value) {
    if (!value || typeof value !== "object" || Array.isArray(value)) return "";
    const keys = Object.keys(value);
    if (!keys.length || keys.length > 4) return "";
    const preferredFields = [
        "content",
        "text",
        "output",
        "result",
        "stdout",
        "stderr",
        "body",
        "message",
        "final_output",
        "answer",
        "summary",
    ];
    const matchedField = preferredFields.find((field) => typeof value[field] === "string" && String(value[field] || "").trim());
    if (!matchedField) return "";
    const remainingKeys = keys.filter((field) => field !== matchedField && hasMeaningfulArtifactValue(value[field]));
    if (remainingKeys.length > 1) return "";
    return String(value[matchedField] || "");
}

function formatArtifactDisplayValue(value, { depth = 0 } = {}) {
    if (depth > 3) return String(value ?? "");
    if (typeof value === "string") {
        const decoded = decodeEscapedDisplayText(value);
        // 超一屏就不再做 parse + indent 重排：那两步会把 7 MB 变成两份内存副本。
        if (decoded.length > TRACE_DISPLAY_CHAR_LIMIT) return decoded;
        const parsed = tryParseJsonText(decoded);
        if (parsed === null) return decoded;
        if (typeof parsed === "string") {
            return formatArtifactDisplayValue(parsed, { depth: depth + 1 });
        }
        const extractedText = extractPrimaryArtifactText(parsed);
        if (extractedText) {
            return formatArtifactDisplayValue(extractedText, { depth: depth + 1 });
        }
        try {
            return JSON.stringify(parsed, null, 2);
        } catch {
            return decoded;
        }
    }
    if (typeof value === "number" || typeof value === "boolean") return String(value);
    if (Array.isArray(value) || (value && typeof value === "object")) {
        const extractedText = extractPrimaryArtifactText(value);
        if (extractedText) {
            return formatArtifactDisplayValue(extractedText, { depth: depth + 1 });
        }
        try {
            return JSON.stringify(value, null, 2);
        } catch {
            return String(value);
        }
    }
    return String(value ?? "");
}

function artifactDisplayText(artifact, content) {
    const raw = String(content ?? "");
    if (!raw.trim()) return "Select an artifact to view details.";
    const kind = String(artifact?.kind || "").trim().toLowerCase();
    if (kind === "patch") return raw;
    if (!shouldDecodeArtifactContent(artifact, content)) return formatArtifactDisplayValue(raw);
    return formatArtifactDisplayValue(decodeEscapedDisplayText(raw));
}

function normalizeTraceOutputRef(outputRef = "") {
    return String(outputRef || "").trim();
}

function ensureTraceOutputContentState() {
    if (!S.traceOutputContentByKey || typeof S.traceOutputContentByKey !== "object") {
        S.traceOutputContentByKey = {};
    }
    if (!S.traceOutputRequestsByKey || typeof S.traceOutputRequestsByKey !== "object") {
        S.traceOutputRequestsByKey = {};
    }
}

function extractTraceOutputContentText(payload = null) {
    const raw = String(payload?.content || payload?.excerpt || "");
    return String(formatArtifactDisplayValue(raw) || "").trim();
}

const TRACE_OUTPUT_CLEANED_TEXT = "完整输出已被清理，仅保留预览片段";

// 只有 404 算终态（目标已被磁盘治理清理）；503/超时/传输失败仍要留重试机会。
function isTraceOutputMissingError(error) {
    return Number(error?.status) === 404;
}

function traceOutputMissingError() {
    const error = new Error("content_not_found");
    error.status = 404;
    return error;
}

function traceOutputWindowCacheKey(outputRef = "", view = "canonical", startLine = null, endLine = null) {
    const normalizedRef = normalizeTraceOutputRef(outputRef);
    if (!normalizedRef) return "";
    const normalizedView = String(view || "canonical").trim().toLowerCase() || "canonical";
    return `${normalizedView}:${normalizedRef}:${startLine ?? ""}-${endLine ?? ""}`;
}

// 输出正文按「服务端一屏」取，不再整份搬到浏览器：/api/content/read 会把 artifact
// 全文（实测单行 7,024,971 字符的节点详情）一次性交给页面，decode + indent 重排 +
// 一次性 DOM 注入三步都在主线程，整页就是这样冻住的。
// 首屏必须一个行参数都不传：navigation.open() 只要看到 start_line 就走区间分支，
// 缺 end_line 时把 finish 收成 start —— 只回一行。续读才带两端，跨度用服务端
// 首屏自己给出的行数，省得前端复刻 MAX_OPEN_LINES。
async function getTraceOutputWindowByRef(outputRef = "", { view = "canonical", startLine = null, endLine = null } = {}) {
    const emptyWindow = { text: "", startLine: 1, endLine: 0, lineCount: 0, truncated: false };
    const normalizedRef = normalizeTraceOutputRef(outputRef);
    if (!normalizedRef) return emptyWindow;
    ensureTraceOutputContentState();
    const cacheKey = traceOutputWindowCacheKey(normalizedRef, view, startLine, endLine);
    if (!cacheKey) return emptyWindow;
    if (Object.prototype.hasOwnProperty.call(S.traceOutputContentByKey, cacheKey)) {
        const cached = S.traceOutputContentByKey[cacheKey];
        if (cached && typeof cached === "object" && cached.missing) {
            throw traceOutputMissingError();
        }
        return cached || emptyWindow;
    }
    if (S.traceOutputRequestsByKey[cacheKey]) {
        return S.traceOutputRequestsByKey[cacheKey];
    }
    const request = (async () => {
        try {
            const payload = typeof ApiClient?.openContent === "function"
                ? await ApiClient.openContent({ ref: normalizedRef, view, startLine, endLine })
                : null;
            const chunk = {
                text: extractTraceOutputContentText(payload),
                startLine: Number(payload?.start_line ?? startLine ?? 1),
                endLine: Number(payload?.end_line || 0),
                lineCount: Number(payload?.line_count || 0),
                truncated: !!payload?.truncated,
            };
            S.traceOutputContentByKey[cacheKey] = chunk;
            return chunk;
        } catch (error) {
            if (isTraceOutputMissingError(error)) {
                S.traceOutputContentByKey[cacheKey] = { missing: true };
            }
            throw error;
        }
    })();
    S.traceOutputRequestsByKey[cacheKey] = request;
    try {
        return await request;
    } finally {
        delete S.traceOutputRequestsByKey[cacheKey];
    }
}

async function getTraceOutputContentByRef(outputRef = "", { view = "canonical" } = {}) {
    const chunk = await getTraceOutputWindowByRef(outputRef, { view });
    return String(chunk?.text || "");
}

// 继续加载的判据是"文件还有下文"，不是服务端的 truncated：后者只说"这一段没给全"，
// 正好发满一屏时它是 false，而 420 行里这才读到第 168 行。单行巨型 artifact 的
// end_line 恒等于 start_line（行窗推不动，再要一次只会拿回同一段），所以按推进过
// 才算数。
function setTraceOutputMoreState(element, chunk = null) {
    if (!(element instanceof HTMLElement) || typeof element.closest !== "function") return;
    const field = element.closest(".task-trace-field");
    const button = field?.querySelector?.(".task-trace-more");
    if (!(button instanceof HTMLElement)) return;
    const endLine = Number(chunk?.endLine || 0);
    const lineCount = Number(chunk?.lineCount || 0);
    const advanced = endLine > Number(chunk?.startLine || 1);
    const hasMore = lineCount ? endLine < lineCount : !!chunk?.truncated;
    button.hidden = !(advanced && hasMore);
    if (button.hidden) button.disabled = false;
}

async function loadMoreTraceOutputBlock(button) {
    if (!(button instanceof HTMLElement)) return;
    const field = typeof button.closest === "function" ? button.closest(".task-trace-field") : null;
    const block = field?.querySelector?.(".task-trace-output-value");
    if (!(block instanceof HTMLElement)) return;
    const outputRef = normalizeTraceOutputRef(block.dataset.outputRef || "");
    const startLine = Number(block.dataset.outputEndLine || 0) + 1;
    // 跨度取上一屏自己给出的行宽（首屏 endLine-startLine+1），不复制服务端的 200。
    const span = Math.max(1, Number(block.dataset.outputWindowSpan || 0));
    if (!outputRef || startLine < 2 || !span) return;
    const endLine = startLine + span - 1;
    button.disabled = true;
    try {
        const chunk = await getTraceOutputWindowByRef(outputRef, { startLine, endLine });
        const body = String(block.textContent || "").replace(TRACE_DISPLAY_OMITTED_PATTERN, "");
        const next = `${body}${body ? "\n" : ""}${String(chunk?.text || "").replace(/^\n+/, "")}`;
        setTextContentPreservingScroll(block, next);
        block.dataset.outputEndLine = String(chunk?.endLine || block.dataset.outputEndLine || "");
        setTraceOutputMoreState(block, chunk);
    } catch (error) {
        button.disabled = false;
        throw error;
    }
}

function traceHydrationIsCurrent(element, generation) {
    return element?.isConnected !== false && Number(element?.__ceoHydrationGeneration || 0) === generation;
}

async function ensureTraceOutputCodeBlockContent(
    element,
    {
        loadingText = "正在加载完整输出...",
        errorPrefix = "加载完整输出失败：",
        view = "canonical",
    } = {},
) {
    if (!(element instanceof HTMLElement)) return "";
    const hydrationGeneration = Number(element.__ceoHydrationGeneration || 0);
    const outputRef = normalizeTraceOutputRef(element.dataset.outputRef || "");
    if (!outputRef) return String(element.textContent || "");
    if (element.dataset.outputHydrated === "true") {
        return String(element.textContent || "");
    }
    const previewText = String(element.dataset.previewText || element.textContent || "");
    const emptyText = String(element.dataset.emptyText || "").trim();
    element.dataset.previewText = previewText;
    element.dataset.outputHydrating = "true";
    setTextContentPreservingScroll(element, loadingText);
    try {
        const chunk = await getTraceOutputWindowByRef(outputRef, { view });
        if (!traceHydrationIsCurrent(element, hydrationGeneration)) {
            return String(element.textContent || "");
        }
        const nextText = String(chunk?.text || previewText || emptyText).trim() || emptyText;
        setTextContentPreservingScroll(element, nextText);
        element.dataset.outputHydrated = "true";
        element.dataset.outputEndLine = String(chunk?.endLine || "");
        element.dataset.outputWindowSpan = String(Math.max(0,
            Number(chunk?.endLine || 0) - Number(chunk?.startLine || 1) + 1));
        setTraceOutputMoreState(element, chunk);
        return nextText;
    } catch (error) {
        if (!traceHydrationIsCurrent(element, hydrationGeneration)) return String(element.textContent || "");
        const fallbackText = String(previewText || emptyText).trim();
        if (isTraceOutputMissingError(error)) {
            setTextContentPreservingScroll(
                element,
                fallbackText ? `${fallbackText}\n\n${TRACE_OUTPUT_CLEANED_TEXT}` : TRACE_OUTPUT_CLEANED_TEXT,
            );
            element.dataset.outputHydrated = "cleaned";
            return fallbackText;
        }
        const message = typeof ApiClient?.friendlyErrorMessage === "function"
            ? ApiClient.friendlyErrorMessage(error, error?.message || "未知错误")
            : String(error?.message || error || "未知错误");
        setTextContentPreservingScroll(
            element,
            fallbackText
                ? `${fallbackText}\n\n${errorPrefix}${message}`
                : `${errorPrefix}${message}`
        );
        element.dataset.outputHydrated = "error";
        return fallbackText;
    } finally {
        if (traceHydrationIsCurrent(element, hydrationGeneration)) delete element.dataset.outputHydrating;
    }
}

const TRACE_ARGUMENTS_MISSING_TEXT = "完整入参已不在账本里，这里只有调用提示";

// 入参回取的作用域：会话轨道读 frontdoor 账本，节点详情读节点自己的窄口。
function traceArgumentsScopeFromElement(element) {
    const nodeId = String(element?.dataset?.argumentsNodeId || "").trim();
    if (!nodeId) return null;
    return {
        taskId: String(element?.dataset?.argumentsTaskId || "").trim(),
        nodeId,
    };
}

function traceArgumentsScopeCacheKey(scope) {
    return scope?.nodeId ? `node:${scope.taskId}:${scope.nodeId}` : "ceo";
}

// 入参的按需车道：转录投影会把超长入参清空，
// 原文仍在 frontdoor 账本里，所以点开工具面板时按 tool_call_id 回取一次。
async function getTraceArgumentsContentByCallId(toolCallId = "", scope = null) {
    const normalized = String(toolCallId || "").trim();
    if (!normalized) return "";
    ensureTraceOutputContentState();
    const cacheKey = `arguments:${traceArgumentsScopeCacheKey(scope)}:${normalized}`;
    if (Object.prototype.hasOwnProperty.call(S.traceOutputContentByKey, cacheKey)) {
        const cached = S.traceOutputContentByKey[cacheKey];
        if (cached && typeof cached === "object" && cached.missing) {
            throw traceOutputMissingError();
        }
        return String(cached || "");
    }
    if (S.traceOutputRequestsByKey[cacheKey]) {
        return S.traceOutputRequestsByKey[cacheKey];
    }
    const request = (async () => {
        try {
            const payload = scope?.nodeId
                ? await ApiClient.getTaskNodeToolArguments(scope.taskId, scope.nodeId, normalized)
                : await ApiClient.getCeoToolArguments(activeSessionId(), normalized);
            const text = String(payload?.arguments_text || "").trim();
            if (!text) {
                S.traceOutputContentByKey[cacheKey] = { missing: true };
                throw traceOutputMissingError();
            }
            S.traceOutputContentByKey[cacheKey] = text;
            return text;
        } catch (error) {
            if (isTraceOutputMissingError(error)) {
                S.traceOutputContentByKey[cacheKey] = { missing: true };
            }
            throw error;
        }
    })();
    S.traceOutputRequestsByKey[cacheKey] = request;
    try {
        return await request;
    } finally {
        delete S.traceOutputRequestsByKey[cacheKey];
    }
}

async function ensureTraceArgumentsCodeBlockContent(element) {
    if (!(element instanceof HTMLElement)) return "";
    const hydrationGeneration = Number(element.__ceoHydrationGeneration || 0);
    const lookupId = String(element.dataset.argumentsLookup || "").trim();
    if (!lookupId) return String(element.textContent || "");
    if (element.dataset.outputHydrated === "true") return String(element.textContent || "");
    const previewText = String(element.dataset.previewText || element.textContent || "");
    element.dataset.previewText = previewText;
    element.dataset.outputHydrating = "true";
    setTextContentPreservingScroll(element, "正在加载完整参数...");
    try {
        const fullText = await getTraceArgumentsContentByCallId(lookupId, traceArgumentsScopeFromElement(element));
        if (!traceHydrationIsCurrent(element, hydrationGeneration)) return String(element.textContent || "");
        const nextText = String(fullText || previewText).trim() || previewText;
        // 入参没有 ref 可以再取一次，只能就地封顶显示；复制仍拿全文。
        setTextContentPreservingScroll(element, capTraceDisplayText(nextText));
        element.dataset.outputHydrated = "true";
        return nextText;
    } catch (error) {
        if (!traceHydrationIsCurrent(element, hydrationGeneration)) return String(element.textContent || "");
        if (isTraceOutputMissingError(error)) {
            setTextContentPreservingScroll(element, `${previewText}\n\n${TRACE_ARGUMENTS_MISSING_TEXT}`);
            element.dataset.outputHydrated = "cleaned";
            return previewText;
        }
        const message = typeof ApiClient?.friendlyErrorMessage === "function"
            ? ApiClient.friendlyErrorMessage(error, error?.message || "未知错误")
            : String(error?.message || error || "未知错误");
        setTextContentPreservingScroll(element, `${previewText}\n\n加载完整参数失败：${message}`);
        element.dataset.outputHydrated = "error";
        return previewText;
    } finally {
        if (traceHydrationIsCurrent(element, hydrationGeneration)) delete element.dataset.outputHydrating;
    }
}

async function ensureCeoToolStepFullOutput(item, { view = "canonical" } = {}) {
    if (!(item instanceof HTMLElement)) return "";
    const hydrationGeneration = Number(item.__ceoHydrationGeneration || 0);
    const outputRef = normalizeTraceOutputRef(item.dataset.outputRef || "");
    if (!outputRef) return normalizeInteractionDetailText(item.dataset.detailText || "");
    if (item.dataset.outputHydrated === "true") {
        return normalizeInteractionDetailText(item.dataset.detailText || "");
    }
    const previewText = normalizeInteractionDetailText(item.dataset.previewDetailText || item.dataset.detailText || "");
    item.dataset.previewDetailText = previewText;
    item.dataset.outputHydrating = "true";
    setCeoToolStepOutput(item, "正在加载完整输出...");
    try {
        const fullText = await getTraceOutputContentByRef(outputRef, { view });
        if (!traceHydrationIsCurrent(item, hydrationGeneration)) return normalizeInteractionDetailText(item.dataset.detailText || "");
        const nextText = normalizeInteractionDetailText(fullText) || previewText;
        setCeoToolStepOutput(item, nextText);
        item.dataset.outputHydrated = "true";
        return nextText;
    } catch (error) {
        if (!traceHydrationIsCurrent(item, hydrationGeneration)) return normalizeInteractionDetailText(item.dataset.detailText || "");
        if (isTraceOutputMissingError(error)) {
            setCeoToolStepOutput(
                item,
                previewText ? `${previewText}\n\n${TRACE_OUTPUT_CLEANED_TEXT}` : TRACE_OUTPUT_CLEANED_TEXT,
            );
            item.dataset.outputHydrated = "cleaned";
            return previewText;
        }
        const message = typeof ApiClient?.friendlyErrorMessage === "function"
            ? ApiClient.friendlyErrorMessage(error, error?.message || "未知错误")
            : String(error?.message || error || "未知错误");
        const fallbackText = previewText
            ? `${previewText}\n\n加载完整输出失败：${message}`
            : `加载完整输出失败：${message}`;
        setCeoToolStepOutput(item, fallbackText);
        item.dataset.outputHydrated = "error";
        return previewText;
    } finally {
        if (traceHydrationIsCurrent(item, hydrationGeneration)) delete item.dataset.outputHydrating;
    }
}

function setElementScrollTop(element, value) {
    if (!(element instanceof HTMLElement)) return;
    const numericValue = Number(value);
    if (!Number.isFinite(numericValue)) return;
    element.scrollTop = Math.max(0, numericValue);
    recordScrollTop(element, numericValue);
}

// 选区按「元素内字符偏移」存取：整段重写会把选中的那个文本节点换掉，浏览器随之把选区收成
// 元素上的一个光标，用户刚选好的那段就没了。只覆盖选区整体落在该元素内的情况，不做跨 DOM
// 的通用序列化；新文本更短时偏移按新内容封顶。
function captureElementSelectionOffsets(element) {
    if (!(element instanceof HTMLElement)) return null;
    const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
    if (!selection || selection.rangeCount === 0) return null;
    const { anchorNode, anchorOffset, focusNode, focusOffset } = selection;
    if (!anchorNode || !focusNode) return null;
    if (!element.contains(anchorNode) || !element.contains(focusNode)) return null;
    const measure = (node, offset) => {
        const probe = document.createRange();
        probe.selectNodeContents(element);
        probe.setEnd(node, offset);
        return probe.toString().length;
    };
    try {
        return { anchor: measure(anchorNode, anchorOffset), focus: measure(focusNode, focusOffset) };
    } catch (error) {
        return null;
    }
}

function restoreElementSelectionOffsets(element, captured) {
    if (!(element instanceof HTMLElement) || !captured) return;
    const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
    if (!selection) return;
    const locate = (target) => {
        const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
        let node = walker.nextNode();
        if (!node) return null;
        let consumed = 0;
        let last = node;
        while (node) {
            const length = String(node.nodeValue || "").length;
            if (target <= consumed + length) return { node, offset: Math.max(0, target - consumed) };
            consumed += length;
            last = node;
            node = walker.nextNode();
        }
        return { node: last, offset: String(last.nodeValue || "").length };
    };
    const anchor = locate(Number(captured.anchor) || 0);
    const focus = locate(Number(captured.focus) || 0);
    if (!anchor || !focus) return;
    try {
        selection.setBaseAndExtent(anchor.node, anchor.offset, focus.node, focus.offset);
    } catch (error) {
        // 还原点落在已不存在的节点上时放弃：选区留在元素上，不影响正文。
    }
}

function setTextContentPreservingScroll(element, text) {
    // 工具输出框自身就是滚动容器(封顶 max-height + overflow auto)。重写 textContent
    // 会替换全部子节点、把内容高度瞬间压到 0,浏览器随之把 scrollTop 归零——用户正在
    // 回翻输出时任何一次新输出/每秒时长刷新都会把阅读位置丢掉。文本没变时整体跳过,
    // 变了则原位恢复,最长不越过新内容的最大滚动量。
    if (!(element instanceof HTMLElement)) return;
    const next = String(text ?? "");
    if (element.textContent === next) return;
    const previousTop = Number(element.scrollTop || 0);
    const selectionOffsets = captureElementSelectionOffsets(element);
    element.textContent = next;
    if (previousTop > 0) setElementScrollTop(element, previousTop);
    // 参数框里的「查看文件」钮挂在路径那行文字后面，重写正文会把它一起冲掉：
    // 正文落地后按框上记着的路径重新插回去（按钮不带文字，textContent 仍是全文）。
    if (String(element.dataset?.tracePath || "").trim()
        && typeof decorateTraceCodePathButton === "function") {
        decorateTraceCodePathButton(element);
        if (previousTop > 0) setElementScrollTop(element, previousTop);
    }
    if (selectionOffsets) restoreElementSelectionOffsets(element, selectionOffsets);
}

// 整段重建（innerHTML / replaceChildren）会把重建容器里**每一个**滚动容器归零：外层列表
// 的 scrollTop 有专门的捕获/还原道，卡内那些封顶滚动框没有——工具输出与参数框、横向工具
// 条、展开后的中途文本与思考、消息正文、派生正文、Markdown 代码块都在这一档。捕获按
// 「步的稳定键 + 类别 + 同类序号」记两个轴，重建后按同一键放回去；键对不上（内容换了一批）
// 就自然丢弃，不会把旧偏移写到别的框上。
const NESTED_SCROLL_KINDS = [
    ["task-trace-code", "code"],
    ["task-trace-round-strip", "strip"],
    // 在飞条带也按轮次有多条：整段重建后每一条的横向滚动位置都要带回去。
    ["task-trace-live-strip", "live"],
    // 在飞 chip 的参数 / 输出面板挂在条带下方（.task-trace-round-panel，与账本同一个类）：
    // 整段重建后要按同一套键把它内部的滚动位置带回去。
    ["task-trace-round-panel", "panel"],
    ["interaction-step-detail", "detail"],
    ["interaction-step-title", "title"],
    ["task-trace-message-body", "message"],
    ["spawn-node-text", "spawn"],
];
const NESTED_SCROLL_SELECTOR = `${NESTED_SCROLL_KINDS.map(([className]) => `.${className}`).join(", ")}, pre`;

function nestedScrollKind(element) {
    for (const [className, kind] of NESTED_SCROLL_KINDS) {
        if (element.classList?.contains?.(className)) return kind;
    }
    return "pre";
}

function nestedScrollTargets(scopeEl = null) {
    if (!(scopeEl instanceof HTMLElement)) return [];
    return Array.from(scopeEl.querySelectorAll(NESTED_SCROLL_SELECTOR) || [])
        .filter((el) => el instanceof HTMLElement);
}

// 滚动偏移按事件记，捕获时不再读 DOM：读 scrollTop/scrollLeft 会强制同步布局，而详情
// 打开期间每个区重建后布局都是脏的，一次读就是一次整页重排（实盘 4.4 万元素、一次打开
// 2.2 万次读 ≈ 2 s）。scroll 不冒泡，但捕获阶段挂在 document 上能收到所有后代；还原时
// 写下的意图值同步记一份，异步 scroll 事件落地前的那一帧也读得到正确位置。
const SCROLL_OFFSET_RECORDS = new WeakMap();

function recordScrollOffset(element, top, left) {
    if (!(element instanceof HTMLElement)) return;
    SCROLL_OFFSET_RECORDS.set(element, {
        top: Math.max(0, Number(top) || 0),
        left: Math.max(0, Number(left) || 0),
    });
}

function recordedScrollOffset(element) {
    if (!(element instanceof HTMLElement)) return null;
    return SCROLL_OFFSET_RECORDS.get(element) || null;
}

function recordedScrollTop(element) {
    return Number(recordedScrollOffset(element)?.top || 0);
}

function recordScrollTop(element, top) {
    const previous = recordedScrollOffset(element);
    recordScrollOffset(element, top, previous ? previous.left : 0);
}

function installScrollOffsetRecorder() {
    if (typeof document === "undefined" || installScrollOffsetRecorder.installed) return;
    installScrollOffsetRecorder.installed = true;
    document.addEventListener("scroll", (event) => {
        const target = event?.target;
        if (!(target instanceof HTMLElement)) return;
        recordScrollOffset(target, target.scrollTop, target.scrollLeft);
    }, { capture: true, passive: true });
}

function captureNestedScrollState(stepEl = null, traceKey = "", sink = null) {
    if (!sink || !traceKey) return;
    const counters = {};
    nestedScrollTargets(stepEl).forEach((el) => {
        const kind = nestedScrollKind(el);
        const index = counters[kind] || 0;
        counters[kind] = index + 1;
        const offset = recordedScrollOffset(el);
        if (!offset) return;
        if (offset.top > 0 || offset.left > 0) sink[`${traceKey}::${kind}::${index}`] = { top: offset.top, left: offset.left };
    });
}

function applyNestedScrollState(stepEl = null, traceKey = "", source = null) {
    if (!source || !traceKey) return;
    const counters = {};
    nestedScrollTargets(stepEl).forEach((el) => {
        const kind = nestedScrollKind(el);
        const index = counters[kind] || 0;
        counters[kind] = index + 1;
        const saved = source[`${traceKey}::${kind}::${index}`];
        if (!saved) return;
        const top = Number(saved.top || 0);
        if (top > 0) setElementScrollTop(el, top);
        const left = Number(saved.left || 0);
        if (left > 0) el.scrollLeft = left;
        if (top > 0 || left > 0) recordScrollOffset(el, top, left);
    });
}

// 步内滚动容器的还原：按与展开态同一套身份（traceKey → 标题 → 序号）认出这一步，
// 再把偏移放回去。必须排在 setTraceRoundActiveTool 之后——hidden 的面板没有布局，
// 早一步写会被浏览器夹成 0。
function applyTraceStepNestedScroll(stepEl, traceState, fallbackKey = "") {
    const key = String(traceState?.key || fallbackKey || "").trim();
    if (!key) return;
    applyNestedScrollState(stepEl, key, traceState?.scrolls);
}

async function copyTextToClipboard(text) {
    const value = String(text || "");
    if (!value) return false;
    if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
        return true;
    }
    const textarea = document.createElement("textarea");
    textarea.value = value;
    textarea.setAttribute("readonly", "readonly");
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    textarea.style.pointerEvents = "none";
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    let copied = false;
    try {
        copied = document.execCommand("copy");
    } finally {
        textarea.remove();
    }
    return copied;
}

function readSessionJson(key) {
    try {
        const raw = window.sessionStorage?.getItem?.(key);
        return raw ? JSON.parse(raw) : null;
    } catch {
        return null;
    }
}

function writeSessionJson(key, value) {
    try {
        window.sessionStorage?.setItem?.(key, JSON.stringify(value));
    } catch { }
}

function removeSessionJson(key) {
    try {
        window.sessionStorage?.removeItem?.(key);
    } catch { }
}

function normalizeCeoRuntimeUsageDiagnostics(payload = null) {
    const item = payload && typeof payload === "object" ? payload : {};
    const toInt = (value) => {
        const num = Number(value);
        return Number.isFinite(num) && num >= 0 ? Math.floor(num) : 0;
    };
    const finalRequestTokens = toInt(item.final_request_tokens ?? item.finalRequestTokens);
    const maxContextTokens = toInt(
        item.max_context_tokens
        ?? item.maxContextTokens
        ?? item.context_window_tokens
        ?? item.contextWindowTokens
    );
    const providerModel = String(item.provider_model || item.providerModel || "").trim();
    if (finalRequestTokens <= 0 || maxContextTokens <= 0 || !providerModel) return null;
    // 这一跳真正服务的模型：链上换成员（429 降档）后 provider_model 仍是预检那颗，
    // 实际服务的是 provider_request_body.model，落在 observed_input_truth 里。
    const observedTruth = item.observed_input_truth && typeof item.observed_input_truth === "object"
        ? item.observed_input_truth
        : {};
    return {
        final_request_tokens: finalRequestTokens,
        max_context_tokens: maxContextTokens,
        trigger_tokens: toInt(item.trigger_tokens ?? item.triggerTokens),
        effective_trigger_tokens: toInt(item.effective_trigger_tokens ?? item.effectiveTriggerTokens),
        effective_input_tokens: toInt(item.effective_input_tokens ?? item.effectiveInputTokens),
        estimate_source: String(item.estimate_source || item.estimateSource || "").trim(),
        provider_model: providerModel,
        resolved_model_key: String(item.resolved_model_key || item.resolvedModelKey || "").trim(),
        observed_provider_model: String(
            observedTruth.provider_model
            || observedTruth.providerModel
            || item.observed_provider_model
            || item.observedProviderModel
            || ""
        ).trim(),
        applied: !!item.applied,
    };
}

function normalizeCeoRuntimeUsageEstimate(sessionId, inflightTurn = null) {
    const key = String(sessionId || "").trim();
    if (!key || !inflightTurn || typeof inflightTurn !== "object") return null;
    const diagnostics = normalizeCeoRuntimeUsageDiagnostics(inflightTurn.frontdoor_token_preflight_diagnostics);
    if (!diagnostics) return null;
    const estimatedTotalTokens = Number(diagnostics.final_request_tokens || 0);
    const contextWindowTokens = Number(diagnostics.max_context_tokens || 0);
    if (!Number.isFinite(estimatedTotalTokens) || estimatedTotalTokens <= 0) return null;
    if (!Number.isFinite(contextWindowTokens) || contextWindowTokens <= 0) return null;
    const ratio = Math.max(0, estimatedTotalTokens / contextWindowTokens);
    const effectiveTriggerTokens = Number(diagnostics.effective_trigger_tokens || 0);
    const triggerTokens = Number(diagnostics.trigger_tokens || 0);
    const activeTriggerTokens = effectiveTriggerTokens > 0 ? effectiveTriggerTokens : triggerTokens;
    return {
        session_id: key,
        estimated_total_tokens: Math.floor(estimatedTotalTokens),
        context_window_tokens: Math.floor(contextWindowTokens),
        ratio,
        provider_model: String(diagnostics.provider_model || "").trim(),
        resolved_model_key: String(diagnostics.resolved_model_key || "").trim(),
        observed_provider_model: String(diagnostics.observed_provider_model || "").trim(),
        trigger_tokens: activeTriggerTokens > 0 ? Math.floor(activeTriggerTokens) : 0,
        would_trigger_token_compression: activeTriggerTokens > 0 && estimatedTotalTokens >= activeTriggerTokens,
        would_exceed_context_window: estimatedTotalTokens > contextWindowTokens,
        missing_context_window: false,
        effective_input_tokens: Number(diagnostics.effective_input_tokens || 0),
        estimate_source: String(diagnostics.estimate_source || "").trim(),
        source: "runtime_snapshot",
    };
}

function ceoCurrentUsageEstimate() {
    const activeSession = String(activeSessionId() || "").trim();
    const runtimeEstimate = activeCeoRuntimeUsageEstimate(activeSession);
    const composerEstimate = (
        S.ceoComposerUsageEstimate
        && String(S.ceoComposerUsageEstimate.session_id || "").trim() === activeSession
    ) ? S.ceoComposerUsageEstimate : null;
    // 回合刚起跑时 runtime usage 还没到货，此时仍要拿上一份 composer 读数顶上：
    // 读数归零成「等待 Leader 上下文预估」会让人以为上下文被清空了。
    // runtime 一有新值就自动压过它，所以这里不需要按回合状态分叉。
    return runtimeEstimate || composerEstimate;
}

// 组槽位按它当前的成员展开：一个组里混进不收图的成员，和链上直接写一个不收图的模型，
// 在运行时是同一个后果（整条链按不支持处理）。
// 混链＝链上既有收图的也有不收图的：收图的那些会被整条判掉，这才是这次保存让人失去的东西。
// 全链都不收图时不提示——那条链本来也看不了图，保存没有让它变得更差。
// 只有这三条链的图片能力会被运行时读到：记忆车道没有任何图片面，提示它等于说谎。
const IMAGE_JUDGED_MODEL_SCOPES = ["ceo", "execution", "inspection"];

function roleChainUpdateToChain(payload = {}) {
    if (Array.isArray(payload.modelKeys)) return payload.modelKeys;
    return (payload.routeEntries || []).map((entry) => (
        String(entry?.type || "") === "load_balance" ? groupRefToken(entry.group_key) : String(entry?.model_key || "")
    ));
}

// 一次批量保存可能改到多条链：把混链的成员名并成一个列表，只弹一次。
function chainsWithImageMix(chains) {
    const names = [];
    (chains || []).forEach((chain) => {
        if (!modelChainMixedImageCapability(chain)) return;
        modelChainImageIncapableNames(chain).forEach((name) => {
            if (!names.includes(name)) names.push(name);
        });
    });
    return names;
}

async function confirmChainsImageCapabilityMix(chains) {
    const names = chainsWithImageMix(chains);
    if (!names.length) return true;
    return await new Promise((resolve) => {
        openConfirm({
            title: "链中包含不支持图片的成员",
            text: `链中包含不支持图片的成员：${names.join("、")}，agent 将无法查看图片。是否确定？`,
            confirmLabel: "保存",
            confirmKind: "danger",
            onConfirm: () => resolve(true),
            onClose: () => resolve(false),
        });
    });
}

// 「同步全局模型链」＝把服务端此刻的那条全局链拉下来当底稿：本地缓存可能已经被模型页改过，
// 所以先重读一次目录，再按最新的全局链铺列表，而不是留一个空列表让人猜同步成功了没有。
// 固定模型被删除/禁用时运行时已回退模型链：面板按实际生效的模式展示。
// ---- 长按上下文脑图标：按住满 2 秒发起手动压缩 -----------------------------

function setCeoBrainHoldProgress(progress) {
    const shell = U.ceoComposerUsageBrain;
    const clamped = Math.max(0, Math.min(1, Number(progress) || 0));
    if (typeof shell?.style?.setProperty === "function") {
        shell.style.setProperty("--ceo-brain-hold", String(clamped));
    }
    shell?.classList?.toggle("is-holding", clamped > 0);
}

function ceoBrainHoldBlockedReason() {
    const sessionId = String(activeSessionId() || "").trim();
    if (!sessionId) return "";
    if (S.ceoUploadBusy) return "附件上传中，请稍后再试";
    if (activeCeoSessionCompressionState()) return "正在压缩上下文";
    return "";
}

function beginCeoBrainHold(event) {
    if (event?.button !== undefined && Number(event.button) !== 0) return;
    if (event?.pointerType === "touch") return;
    const hold = S.ceoBrainHold;
    if (hold.active) return;
    hold.active = true;
    hold.startedAt = Date.now();
    hold.sessionId = String(activeSessionId() || "").trim();
    stepCeoBrainHold();
}

function stepCeoBrainHold() {
    const hold = S.ceoBrainHold;
    if (!hold.active) return;
    const elapsed = Date.now() - Number(hold.startedAt || 0);
    if (elapsed < CEO_BRAIN_HOLD_ARM_MS) {
        // 起手窗口里什么都不画：短按（普通点击）不该先闪出一个进度环再取消。
        hold.rafId = window.requestAnimationFrame(() => stepCeoBrainHold());
        return;
    }
    const progress = Math.min(1, (elapsed - CEO_BRAIN_HOLD_ARM_MS) / CEO_BRAIN_LONG_PRESS_MS);
    setCeoBrainHoldProgress(progress);
    if (progress < 1) {
        hold.rafId = window.requestAnimationFrame(() => stepCeoBrainHold());
        return;
    }
    const sessionId = String(hold.sessionId || "");
    const blocked = ceoBrainHoldBlockedReason();
    // 满阈值后这次按住要吞掉随后到达的 click，否则松手会顺手把模型面板弹开。
    S.ceoBrainHoldConsumedClick = true;
    finishCeoBrainHold();
    if (blocked) {
        showToast({ title: "暂不能压缩上下文", text: blocked, kind: "warn" });
        return;
    }
    void beginCeoContextCompression(sessionId);
}

function finishCeoBrainHold() {
    const hold = S.ceoBrainHold;
    if (!hold.active) return false;
    hold.active = false;
    hold.startedAt = 0;
    hold.sessionId = "";
    if (hold.rafId !== null && hold.rafId !== undefined) {
        window.cancelAnimationFrame(hold.rafId);
    }
    hold.rafId = null;
    setCeoBrainHoldProgress(0);
    return true;
}


function activeCeoSessionHasHistory(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    const item = (S.ceoSessions || []).find((entry) => String(entry?.session_id || "").trim() === key) || null;
    if (item) return sessionMessageCount(item) > 0;
    // 目录里查不到时（例如刚从缓存渲染）退回已缓存的转录条数。
    const cached = getCeoSessionSnapshotCache(key);
    return !!(cached?.messages || []).length;
}

const CEO_MODEL_RETRY_LIVE_STATES = new Set(["retrying", "waiting_upstream"]);

function normalizeCeoModelRetryStatus(value = null) {
    if (!value || typeof value !== "object") return null;
    const state = String(value?.state || "").trim().toLowerCase();
    if (!CEO_MODEL_RETRY_LIVE_STATES.has(state)) return null;
    const rawCount = Number.parseInt(String(value?.retry_count ?? ""), 10);
    const retryCount = Number.isFinite(rawCount) && rawCount >= 0 ? rawCount : 0;
    const rawRound = Number.parseInt(String(value?.chain_round ?? ""), 10);
    const chainRound = Number.isFinite(rawRound) && rawRound > 0 ? rawRound : 0;
    const rawDelay = Number(value?.delay_seconds);
    const delaySeconds = Number.isFinite(rawDelay) && rawDelay >= 0 ? rawDelay : 0;
    const next = {
        state,
        retry_count: retryCount,
        delay_seconds: delaySeconds,
    };
    if (chainRound) next.chain_round = chainRound;
    const errorMessage = String(value?.error_message || "").trim();
    if (errorMessage) next.error_message = errorMessage;
    const modelRefs = (Array.isArray(value?.model_refs) ? value.model_refs : [])
        .map((item) => String(item || "").trim())
        .filter(Boolean);
    if (modelRefs.length) next.model_refs = modelRefs;
    const lastRetryAt = String(value?.last_retry_at || "").trim();
    if (lastRetryAt) next.last_retry_at = lastRetryAt;
    const nextRetryAt = String(value?.next_retry_at || "").trim();
    if (nextRetryAt) next.next_retry_at = nextRetryAt;
    if (state === "waiting_upstream") {
        const rawWaiting = Number.parseInt(String(value?.waiting_seconds ?? ""), 10);
        if (Number.isFinite(rawWaiting) && rawWaiting > 0) next.waiting_seconds = rawWaiting;
        const rawChunks = Number.parseInt(String(value?.chunk_count ?? ""), 10);
        if (Number.isFinite(rawChunks) && rawChunks > 0) next.chunk_count = rawChunks;
        const chunkKinds = String(value?.chunk_kinds || "").trim();
        if (chunkKinds) next.chunk_kinds = chunkKinds;
    }
    return next;
}

function ceoRunningInflightTurnForSession(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return null;
    const cacheEntry = getCeoSessionSnapshotCache(key);
    const inflightTurn = normalizeCeoSnapshotInflight(cacheEntry?.inflight_turn);
    const status = String(inflightTurn?.status || "").trim().toLowerCase();
    if (status && !["running", "in_progress", "active"].includes(status)) return null;
    return inflightTurn || null;
}

function activeCeoRuntimeUsageEstimate(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return null;
    return normalizeCeoRuntimeUsageEstimate(key, ceoRunningInflightTurnForSession(key));
}

// 图标自绘而不是取 lucide 字形：loader-circle 是中心对称圆环，转起来看不出动静；
// 这里的旋转弧负责「还在跑」，中间两条竖杠负责「点这里可以暂停」。
// 只有最后一条中断线带重试动作。它排在最后这件事本身就是安全条件：有回合在跑时新气泡
// 会插在它后面，往上翻历史时它又不在视口里；更早的中断线只是历史，不该长成控件。
// 转录里的回合行 key 是 `m:<turn_id>:assistant:<n>`（含 `:followup:` 变体），实时气泡是
// `turn:<turn_id>`。同一个回合可能留下多行，线跟着最后渲染的那一行。key 只打在 feed 的
// 直接子元素上，所以这里扫 children 而不是 querySelectorAll。
// 一条线的身份 = (回合, 状态, 边界)：同一回合压两次会得到两条边界不同的线，都该留下；
// 而"当场画的实时帧"与"重建按转录画的那一条"是同一件事，不能画两遍。
// 放置唯一判据：实时道与重建道都只消费这里的结果。
// boundary 0 是有效落点；null/缺失表示“没有边界”，退回行位置。
// 头段是冻结的那半：它不再收帧，所以没有正文可显示时不能把加载动画留在线上头。
// 实时道：把正在跑的那个回合就地切成两段——头段冻结在边界之前那几组，续跑段接住之后
// 的每一帧（轨道、流式文字、用量）。中间夹一条 feed 级的线，于是"压缩之后才发进来的用户
// 插话"按它既有的"插到当前气泡之前"规则落点，天然就落到了线下方。
//
// 判据分三种，都只为同一件事服务：**线上方定住，线下方继续长**。
//   - boundary 0，或已知轨道全在边界之下 ⇒ 这一回合没有任何组被折进摘要，整条气泡都在
//     线下方，线插在气泡之前，不切；
//   - 轨道还没到（total 0 且 boundary > 0）⇒ 不知道哪几组被折，但"当前已渲染的这一截"
//     就是压缩那一刻的界面，必须整段冻在线上方；照切，续跑段不设轨道窗口兜住之后的一切；
//   - 有组在线上方 ⇒ 按回合内 seq 切，头段只留 <= boundary 的那几组。
// 唯一不切的是已收尾的历史回合：它之后不会再有内容，线交给 findCeoCompressionAnchor 兜底。
// 压缩帧要切的那个实时回合。turn_id 对得上就用它；对不上时认下**唯一那条还没拿到
// turn_id 的实时气泡**——手动暂停/首帧竞态里，标记帧可能比第一条 turn patch 先到，
// 此时本地气泡还是匿名的，放过它就只能把线追到 feed 尾部，之后的新内容全在线上方。
// 压缩帧到达时这一回合还没有轨道（首跳就压缩、或轨道帧还没到）：线已经画在气泡
// 之间了，但两半都没法按 seq 分——于是续跑段先把整份轨道画出来，等轨道第一次
// 到达时再补切一次：<= boundary 的组搬回头段，续跑段只留边界之后的。
// 不补这一步，压缩之后新跑出来的内容会跟被折进去的那些混在同一段里，界面上看不出
// 哪些是"已经压过的历史"、哪些是"压缩之后的新内容"——正是用户报的那个形状。
// 刷新/重连后的整页重建：进行中回合由实时道画在 feed 尾部，而转录里的压缩标记行只能
// 落在它前面（这一回合自己的行还没落盘）。按行位置画的那条线会把"压缩之后才跑出来的
// 内容"整段留在线上方。所以重建后要把这条规则从行位置摘下来，改按回合边界切进进行中
// 回合里——与实时帧 announce 当场的切法保持同一落点。
// running 状态随快照缓存落 sessionStorage：刷新后能先挂线，不必等整份 snapshot.ceo。
// seen_at 每次确认 running 都刷新；终局写 null 清键。
// 终局不再先删线等重连：把当前 running 线就地改成终态，重连快照到达后由整页重建替换。
function convertCeoRunningDividerToTerminal(state, detail = "") {
    if (!U.ceoFeed) return false;
    if (state !== "completed" && state !== "paused" && state !== "failed") return false;
    // 换文案会改这一行的高度：进 feed 的守卫，压缩终态帧不再把视口夹走。
    const run = () => {
        const selector = `.${CEO_COMPRESSION_DIVIDER_CLASS}.is-running`;
        const first = typeof U.ceoFeed.querySelector === "function" ? U.ceoFeed.querySelector(selector) : null;
        const all = typeof U.ceoFeed.querySelectorAll === "function"
            ? Array.from(U.ceoFeed.querySelectorAll(selector))
            : [];
        const el = [first, ...all].find(Boolean);
        if (!el) return false;
        const classes = new Set(String(el.className || "").split(/\s+/).filter(Boolean));
        classes.delete("is-running");
        classes.add(`is-${state}`);
        el.className = [...classes].join(" ");
        if (el.dataset) {
            el.dataset.ceoCompressionState = state;
            // 就地转终态时先落原话，等转录行重建时它带的是同一句话，不会出现两种写法。
            if (detail) el.dataset.ceoCompressionDetail = String(detail);
        }
        el.setAttribute?.("aria-live", "off");
        el.innerHTML = ceoCompressionDividerInner(state, {
            interactive: false,
            detail: String(el.dataset?.ceoCompressionDetail || ""),
        });
        syncCeoCompressionRetryAffordances();
        return true;
    };
    return typeof mutateCeoFeed === "function" ? mutateCeoFeed(run, { scrollMode: "preserve" }) : run();
}

function activeCeoSessionModelRetryStatus() {
    const sessionKey = String(activeSessionId() || "").trim();
    if (!sessionKey) return null;
    const cacheEntry = getCeoSessionSnapshotCache(sessionKey);
    // 重试是**会话自己**的状态：条目必须就是这一条会话的缓存。切会话后旧条目的
    // inflight 还留在内存里，不核这一眼，浮标会把上个会话的重试画到新会话上。
    if (!cacheEntry || String(cacheEntry.session_id || "").trim() !== sessionKey) return null;
    const inflightTurn = normalizeCeoSnapshotInflight(cacheEntry?.inflight_turn);
    const inflightStatus = String(inflightTurn?.status || "").trim().toLowerCase();
    if (inflightStatus && !["running", "in_progress", "active"].includes(inflightStatus)) return null;
    return normalizeCeoModelRetryStatus(inflightTurn?.model_retry_status);
}

// 浮标点开后详情分两块：上行是重试节奏（第几次、退避、时间），下行是错误原文。
// 分开摆是因为错误原文经常是长栈，混在一行里会把节奏挤到看不见。
function ceoModelRetryPopoverParts(status = null) {
    const normalized = normalizeCeoModelRetryStatus(status);
    if (!normalized) return { meta: "", detail: "" };
    if (normalized.state === "waiting_upstream") {
        // 上游还在滴分片、只是没有任何可显示的产出：报秒数与分片数，不谎称在重试。
        const parts = [`等待上游响应 ${Math.max(0, Number(normalized.waiting_seconds || 0))} 秒`];
        const chunks = Math.max(0, Number(normalized.chunk_count || 0));
        if (chunks) parts.push(`已收 ${chunks} 分片`);
        return { meta: parts.join(" · "), detail: "" };
    }
    const parts = [];
    const count = Math.max(0, Number(normalized.retry_count || 0));
    parts.push(count > 0 ? `第 ${count} 次重试` : "自动重试");
    if (normalized.chain_round) parts.push(`第 ${normalized.chain_round} 轮`);
    if (normalized.delay_seconds) parts.push(`退避 ${normalized.delay_seconds}s`);
    // 时间戳后端已按本地带偏移下发，这里只取 HH:MM:SS 钟点显示。
    const lastClock = (String(normalized.last_retry_at || "").match(/T(\d{2}:\d{2}:\d{2})/) || [])[1] || "";
    if (lastClock) parts.push(`最新 ${lastClock}`);
    const nextClock = (String(normalized.next_retry_at || "").match(/T(\d{2}:\d{2}:\d{2})/) || [])[1] || "";
    if (nextClock) parts.push(`下次 ${nextClock}`);
    return {
        meta: parts.join(" · "),
        detail: String(normalized.error_message || "").trim(),
    };
}

// 浮窗是 fixed 定位，锚点是浮标本身：先按浮标左沿摆，右边界撞到视口就回收，
// 默认放在浮标上方（输入框上沿到消息区之间那块空白），顶部放不下才翻到下方。
// 坐标写回 body 子树前按 body 的 CSS zoom 反除（bodyUiZoomFactor），否则开了
// 界面缩放浮窗会按倍数飞走。
function positionCeoModelRetryPopover() {
    const pill = U.ceoModelRetryPill;
    const popover = U.ceoModelRetryPopover;
    if (!pill || !popover || popover.hidden) return;
    const zoom = typeof bodyUiZoomFactor === "function" ? bodyUiZoomFactor() : 1;
    const innerWidth = Number(window.innerWidth);
    if (!Number.isFinite(innerWidth) || innerWidth <= 0) return;
    const rect = pill.getBoundingClientRect();
    const box = popover.getBoundingClientRect();
    const width = box.width / zoom;
    const height = box.height / zoom;
    const edge = 12;
    const viewportWidth = innerWidth / zoom;
    const left = Math.max(edge, Math.min(rect.left / zoom, viewportWidth - width - edge));
    const above = rect.top / zoom - height - 8;
    const top = above >= edge ? above : rect.bottom / zoom + 8;
    popover.style.left = `${Math.round(left)}px`;
    popover.style.top = `${Math.round(top)}px`;
}

function setCeoModelRetryFloatOpen(open) {
    const pill = U.ceoModelRetryPill;
    const popover = U.ceoModelRetryPopover;
    if (!pill || !popover) return;
    const next = !!open;
    popover.hidden = !next;
    pill.setAttribute("aria-expanded", next ? "true" : "false");
    pill.title = next ? "点击收起重试详情" : "点击查看重试详情";
    if (next) positionCeoModelRetryPopover();
}

function toggleCeoModelRetryFloat() {
    const popover = U.ceoModelRetryPopover;
    if (!popover) return;
    setCeoModelRetryFloatOpen(popover.hidden);
}

// 错误全文进 DOM，折叠态由 CSS line-clamp 截断；点击/回车展开靠 is-expanded 切换。
function refreshModelRetryToastClamp(toastEl, textEl) {
    if (!toastEl || !textEl) return;
    if (toastEl.hidden) {
        toastEl.classList.remove("is-expanded", "is-clamped");
        toastEl.removeAttribute("tabindex");
        toastEl.removeAttribute("title");
        return;
    }
    if (toastEl.classList.contains("is-expanded")) {
        toastEl.setAttribute("tabindex", "0");
        toastEl.title = "点击收起";
        return;
    }
    // 展开阈值带滞后：正文正好卡在 2 行边界时，实时文本每变一个字符就会在
    // "可展开/不可展开"之间来回翻，框体高度跟着一跳一跳。
    const overflow = (textEl.scrollHeight || 0) - (textEl.clientHeight || 0);
    const wasClamped = toastEl.classList.contains("is-clamped");
    const clamped = wasClamped ? overflow > 1 : overflow > 8;
    toastEl.classList.toggle("is-clamped", clamped);
    if (clamped) {
        toastEl.setAttribute("tabindex", "0");
        toastEl.title = "点击展开完整错误信息";
    } else {
        toastEl.removeAttribute("tabindex");
        toastEl.removeAttribute("title");
    }
}

function toggleModelRetryToastExpanded(toastEl) {
    if (!toastEl || !toastEl.classList.contains("is-clamped")) return;
    const expanded = toastEl.classList.toggle("is-expanded");
    toastEl.title = expanded ? "点击收起" : "点击展开完整错误信息";
}

// 名字沿用旧称（调用点在 ceo/session-store.js 的快照落地处），承载的已经是
// 输入框左上方的状态浮标，不再是聊天流里的横幅。
function syncCeoModelRetryToast() {
    const floatEl = U.ceoModelRetryFloat;
    const pill = U.ceoModelRetryPill;
    if (!floatEl || !pill) return;
    // 抑制只影响视觉：重试状态仍从会话快照读取，关掉模型面板后下一次同步自动恢复。
    const status = S.ceoModelRetryFloatSuppressed ? null : activeCeoSessionModelRetryStatus();
    const visible = !!status;
    floatEl.hidden = !visible;
    pill.setAttribute("aria-hidden", visible ? "false" : "true");
    if (!visible) {
        setCeoModelRetryFloatOpen(false);
        // 收起并清空：切到别的会话时，旧会话的错误原文不该留在浮窗里。
        if (U.ceoModelRetryPopoverMeta) U.ceoModelRetryPopoverMeta.textContent = "";
        if (U.ceoModelRetryPopoverDetail) U.ceoModelRetryPopoverDetail.textContent = "";
        return;
    }
    const { meta, detail } = ceoModelRetryPopoverParts(status);
    if (U.ceoModelRetryPopoverMeta) U.ceoModelRetryPopoverMeta.textContent = meta;
    if (U.ceoModelRetryPopoverDetail) U.ceoModelRetryPopoverDetail.textContent = detail;
    // 没有可解释的内容（旧后端只给了 state）就别留一个空浮窗。
    if (!meta && !detail) setCeoModelRetryFloatOpen(false);
    else if (U.ceoModelRetryPopover && !U.ceoModelRetryPopover.hidden) positionCeoModelRetryPopover();
}

// 模型/上下文面板与重试浮标抢同一块输入框上方空间：面板打开时收浮标，关闭时恢复。
function setCeoModelRetryFloatSuppressed(suppressed) {
    const next = !!suppressed;
    if (S.ceoModelRetryFloatSuppressed === next) return;
    S.ceoModelRetryFloatSuppressed = next;
    if (next) setCeoModelRetryFloatOpen(false);
    syncCeoModelRetryToast();
}

// 输入区左侧的浮层（模型/上下文面板、风险面板）共用同一块空间：
// 任一打开时都收起重试浮标，全部关闭后才恢复。
function syncCeoComposerFloatingPill() {
    const modelOpen = !!S.ceoModelSelection?.panelOpen;
    const riskPanel = typeof document !== "undefined" ? document.getElementById("ceo-risk-panel") : null;
    const riskOpen = !!riskPanel && !riskPanel.hidden;
    setCeoModelRetryFloatSuppressed(modelOpen || riskOpen);
}

function ceoSnapshotHasEquivalentUserMessage(messages = [], candidate = null) {
    const normalizedCandidate = normalizeCeoSnapshotMessage(candidate);
    if (!normalizedCandidate || normalizedCandidate.role !== "user") return false;
    const candidateTurnId = normalizeCeoTurnId(normalizedCandidate.turn_id || "");
    const candidateAttachments = normalizeUploadList(normalizedCandidate.attachments);
    const candidateContent = String(normalizedCandidate.content || "");
    return trimCeoSessionSnapshotMessages(messages).some((item) => {
        if (String(item?.role || "").trim().toLowerCase() !== "user") return false;
        const itemTurnId = normalizeCeoTurnId(item?.turn_id || "");
        // 同一轮可以存在多条不同内容的 user 消息(中途补充被消费后)。只有
        // turn_id(若双方都有)、内容、附件三者全部一致才视为"已存在",避免把内容
        // 不同的补充消息误判成重复而跳过气泡渲染(表现为"消息凭空消失")。
        if ((candidateTurnId || itemTurnId) && itemTurnId !== candidateTurnId) return false;
        const sameAttachments = JSON.stringify(normalizeUploadList(item?.attachments)) === JSON.stringify(candidateAttachments);
        return String(item?.content || "") === candidateContent && sameAttachments;
    });
}

function appendMissingCeoUserMessages(messages = [], userMessages = []) {
    let next = trimCeoSessionSnapshotMessages(messages);
    normalizeCeoSnapshotUserMessages(userMessages).forEach((message) => {
        if (ceoSnapshotHasEquivalentUserMessage(next, message)) return;
        next = appendCeoSessionSnapshotMessage(next, message);
    });
    return next;
}

function dedupeInflightUserMessageAgainstMessages(messages = [], inflightTurn = null) {
    const normalizedInflight = normalizeCeoSnapshotInflight(inflightTurn);
    if (!normalizedInflight?.user_message && !(normalizedInflight?.user_messages || []).length) return normalizedInflight;
    const normalizedMessages = trimCeoSessionSnapshotMessages(messages);
    const inflightUserMessages = normalizeCeoSnapshotUserMessages(
        normalizedInflight?.user_messages,
        normalizedInflight?.user_message
    );
    const remainingUserMessages = inflightUserMessages.filter((message) => !ceoSnapshotHasEquivalentUserMessage(normalizedMessages, message));
    if (inflightUserMessages.length) {
        const deduped = { ...normalizedInflight };
        if (remainingUserMessages.length) {
            deduped.user_messages = remainingUserMessages;
            const lastUserMessage = remainingUserMessages[remainingUserMessages.length - 1];
            if (lastUserMessage) {
                deduped.user_message = { content: String(lastUserMessage.content || "") };
                const attachments = cloneCeoSnapshotAttachments(lastUserMessage.attachments);
                if (attachments.length) deduped.user_message.attachments = attachments;
            } else {
                delete deduped.user_message;
            }
            return deduped;
        }
        delete deduped.user_message;
        delete deduped.user_messages;
        return ceoNeedsAssistantTurn(deduped) ? deduped : null;
    }
    const inflightTurnId = normalizeCeoTurnId(normalizedInflight.turn_id || "");
    if (inflightTurnId) {
        const alreadyTracked = normalizedMessages.some((item) => (
            String(item?.role || "").trim().toLowerCase() === "user"
            && normalizeCeoTurnId(item?.turn_id || "") === inflightTurnId
        ));
        if (alreadyTracked) {
            const deduped = { ...normalizedInflight };
            delete deduped.user_message;
            delete deduped.user_messages;
            return ceoNeedsAssistantTurn(deduped) ? deduped : null;
        }
    }
    const lastUserMessage = normalizedMessages.findLast((item) => String(item?.role || "").trim().toLowerCase() === "user");
    if (!lastUserMessage || !normalizedInflight?.user_message) return normalizedInflight;
    const userContent = String(normalizedInflight.user_message?.content || "");
    const userAttachments = normalizeUploadList(normalizedInflight.user_message?.attachments);
    const lastContent = String(lastUserMessage?.content || "");
    const lastAttachments = normalizeUploadList(lastUserMessage?.attachments);
    const sameAttachments = JSON.stringify(lastAttachments) === JSON.stringify(userAttachments);
    if (lastContent !== userContent || !sameAttachments) return normalizedInflight;
    const deduped = { ...normalizedInflight };
    delete deduped.user_message;
    delete deduped.user_messages;
    return ceoNeedsAssistantTurn(deduped) ? deduped : null;
}

function ceoApprovalInterruptsFromSnapshotEntry(entry = null) {
    const snapshotEntry = entry && typeof entry === "object" ? entry : null;
    const inflightInterrupts = Array.isArray(snapshotEntry?.inflight_turn?.interrupts)
        ? snapshotEntry.inflight_turn.interrupts
        : [];
    if (inflightInterrupts.length) return inflightInterrupts;
    return Array.isArray(snapshotEntry?.preserved_turn?.interrupts)
        ? snapshotEntry.preserved_turn.interrupts
        : [];
}

function syncCeoApprovalFromSnapshotEntry(
    sessionId,
    entry = null,
    { authoritative = false, refreshServer = false } = {},
) {
    const normalizedSessionId = String(sessionId || "").trim();
    if (!normalizedSessionId) return;
    const snapshotEntry = entry && typeof entry === "object"
        ? entry
        : getCeoSessionSnapshotCache(normalizedSessionId);
    const interrupts = ceoApprovalInterruptsFromSnapshotEntry(snapshotEntry);
    if (typeof syncCeoApprovalFromInterrupts === "function") {
        syncCeoApprovalFromInterrupts(interrupts, normalizedSessionId, { authoritative });
    }
    if (refreshServer && typeof refreshCeoApprovalFromServer === "function") {
        void refreshCeoApprovalFromServer(normalizedSessionId, { quiet: true });
    }
}

function isTaskDetailsViewActive() {
    // 详情视图元素缺失（无真实 DOM 的测试环境）按可见处理：任务树管线的
    // "离开视图"守卫不能把元素缺失误判为未查看，否则无 DOM 环境语义全变。
    if (!U.viewTaskDetails) return true;
    return !!U.viewTaskDetails.classList.contains("active");
}

function taskDetailStateKey(taskId = S.currentTaskId, nodeId = S.selectedNodeId) {
    const normalizedTaskId = String(taskId || "").trim();
    const normalizedNodeId = String(nodeId || "").trim();
    if (!normalizedTaskId || !normalizedNodeId) return "";
    return `${normalizedTaskId}::${normalizedNodeId}`;
}

function normalizeTaskDetailViewState(value) {
    if (!value || typeof value !== "object") return null;
    const normalizeScrollTop = (input) => {
        const numericValue = Number(input);
        return Number.isFinite(numericValue) && numericValue > 0 ? numericValue : 0;
    };
    const normalizeRoundActiveToolKeys = (input) => (input && typeof input === "object" && !Array.isArray(input)
        ? Object.fromEntries(Object.entries(input)
            .map(([roundKey, toolKey]) => [String(roundKey || "").trim(), String(toolKey || "").trim()])
            .filter(([roundKey, toolKey]) => roundKey && toolKey))
        : {});
    const normalizeNestedScrolls = (input) => {
        if (!input || typeof input !== "object" || Array.isArray(input)) return {};
        const normalized = {};
        Object.entries(input).forEach(([key, value]) => {
            const normalizedKey = String(key || "").trim();
            if (!normalizedKey) return;
            const top = Number(value?.top ?? value);
            const left = Number(value?.left || 0);
            const entry = {};
            if (Number.isFinite(top) && top > 0) entry.top = top;
            if (Number.isFinite(left) && left > 0) entry.left = left;
            if (entry.top || entry.left) normalized[normalizedKey] = entry;
        });
        return normalized;
    };
    const normalizeTraceItems = (items) => (Array.isArray(items)
        ? items.map((item, index) => ({
            index: Number.isInteger(item?.index) && item.index >= 0 ? item.index : index,
            key: String(item?.key || "").trim(),
            title: String(item?.title || "").trim(),
            open: !!item?.open,
            activeToolKey: String(item?.activeToolKey || "").trim(),
            // 一个分组卡里可以有多轮，每轮各自选中一个工具面板。这份按轮账本是
            // 唯一能把选中态放回正确那一轮的依据：只留 activeToolKey 时还原器会把它
            // 兜到第一轮上，于是用户展开的工具面板在刷新后换轮、等于被折掉。
            roundActiveToolKeys: normalizeRoundActiveToolKeys(item?.roundActiveToolKeys),
            // 「读取记忆」面板里用户点开的 note 行：整段换代会换掉 <details>，这份账本把它放回原位。
            noteOpenKeys: (Array.isArray(item?.noteOpenKeys) ? item.noteOpenKeys : [])
                .map((key) => String(key || "").trim())
                .filter(Boolean),
            scrolls: normalizeNestedScrolls(item?.scrolls),
        }))
        : []);
    const traceItems = normalizeTraceItems(value.traceItems);
    const messageItems = normalizeTraceItems(value.messageItems);
    const spawnReviewItems = normalizeTraceItems(value.spawnReviewItems);
    const outputItems = normalizeTraceItems(value.outputItems);
    const acceptanceItems = normalizeTraceItems(value.acceptanceItems);
    return {
        detailScrollTop: normalizeScrollTop(value.detailScrollTop),
        traceScrollTop: normalizeScrollTop(value.traceScrollTop),
        messageScrollTop: normalizeScrollTop(value.messageScrollTop),
        spawnReviewScrollTop: normalizeScrollTop(value.spawnReviewScrollTop),
        outputScrollTop: normalizeScrollTop(value.outputScrollTop),
        acceptanceScrollTop: normalizeScrollTop(value.acceptanceScrollTop),
        artifactListScrollTop: normalizeScrollTop(value.artifactListScrollTop),
        artifactContentScrollTop: normalizeScrollTop(value.artifactContentScrollTop),
        traceItems,
        messageItems,
        spawnReviewItems,
        outputItems,
        acceptanceItems,
    };
}

function captureTaskDetailSessionSnapshot() {
    const currentTaskId = String(S.currentTaskId || "").trim();
    if (!currentTaskId || !isTaskDetailsViewActive()) return null;
    const nodeViewStates = { ...(S.taskDetailViewStates || {}) };
    const currentKey = taskDetailStateKey(currentTaskId, S.selectedNodeId);
    const currentViewState = normalizeTaskDetailViewState(captureTaskDetailViewState());
    if (currentKey && currentViewState) nodeViewStates[currentKey] = currentViewState;
    return {
        currentTaskId,
        selectedNodeId: String(S.selectedNodeId || "").trim(),
        selectedArtifactId: String(S.selectedArtifactId || "").trim(),
        treeSelectedRoundByNodeId: normalizeTreeRoundSelections(S.treeSelectedRoundByNodeId),
        nodeViewStates,
    };
}

let taskDetailSessionPersistTimer = 0;

function persistTaskDetailSessionNow() {
    const snapshot = captureTaskDetailSessionSnapshot();
    if (!snapshot) {
        removeSessionJson(TASK_DETAIL_SESSION_KEY);
        return;
    }
    writeSessionJson(TASK_DETAIL_SESSION_KEY, snapshot);
}

function scheduleTaskDetailSessionPersist() {
    if (taskDetailSessionPersistTimer) return;
    taskDetailSessionPersistTimer = window.setTimeout(() => {
        taskDetailSessionPersistTimer = 0;
        persistTaskDetailSessionNow();
    }, 120);
}

function flushTaskDetailSessionPersist() {
    if (taskDetailSessionPersistTimer) {
        window.clearTimeout(taskDetailSessionPersistTimer);
        taskDetailSessionPersistTimer = 0;
    }
    persistTaskDetailSessionNow();
}

function clearTaskDetailSession() {
    if (taskDetailSessionPersistTimer) {
        window.clearTimeout(taskDetailSessionPersistTimer);
        taskDetailSessionPersistTimer = 0;
    }
    S.taskDetailViewStates = {};
    S.pendingTaskDetailRestore = null;
    removeSessionJson(TASK_DETAIL_SESSION_KEY);
}

function stashTaskDetailViewState({ taskId = S.currentTaskId, nodeId = S.selectedNodeId, viewState = null } = {}) {
    const key = taskDetailStateKey(taskId, nodeId);
    if (!key) return null;
    const normalizedState = normalizeTaskDetailViewState(viewState || captureTaskDetailViewState());
    if (!normalizedState) return null;
    S.taskDetailViewStates = { ...(S.taskDetailViewStates || {}), [key]: normalizedState };
    scheduleTaskDetailSessionPersist();
    return normalizedState;
}

function getStoredTaskDetailViewState(taskId = S.currentTaskId, nodeId = S.selectedNodeId) {
    const key = taskDetailStateKey(taskId, nodeId);
    if (!key) return null;
    return normalizeTaskDetailViewState(S.taskDetailViewStates?.[key]);
}

function consumePendingTaskDetailRestore(nodeId) {
    const pending = S.pendingTaskDetailRestore;
    const normalizedNodeId = String(nodeId || "").trim();
    if (!pending || String(pending.nodeId || "").trim() !== normalizedNodeId) return null;
    S.pendingTaskDetailRestore = null;
    return normalizeTaskDetailViewState(pending.viewState);
}

function readTaskDetailSessionSnapshot() {
    const raw = readSessionJson(TASK_DETAIL_SESSION_KEY);
    const currentTaskId = String(raw?.currentTaskId || "").trim();
    if (!currentTaskId) return null;
    const nodeViewStates = {};
    Object.entries(raw?.nodeViewStates || {}).forEach(([key, value]) => {
        const normalizedKey = String(key || "").trim();
        const normalizedState = normalizeTaskDetailViewState(value);
        if (!normalizedKey || !normalizedState) return;
        nodeViewStates[normalizedKey] = normalizedState;
    });
    return {
        currentTaskId,
        selectedNodeId: String(raw?.selectedNodeId || "").trim(),
        selectedArtifactId: String(raw?.selectedArtifactId || "").trim(),
        treeSelectedRoundByNodeId: normalizeTreeRoundSelections(raw?.treeSelectedRoundByNodeId),
        nodeViewStates,
    };
}

function captureTraceSectionViewState(host) {
    const traceList = host?.querySelector?.(".task-trace-list");
    const traceItems = traceList instanceof HTMLElement
        ? Array.from(traceList.querySelectorAll(".task-trace-step")).map((step, index) => {
            const key = String(step.dataset.traceKey || "").trim();
            const scrolls = {};
            captureNestedScrollState(step, key, scrolls);
            return {
                index,
                key,
                title: String(step.querySelector(".interaction-step-title")?.textContent || "").trim(),
                open: !!step.open,
                activeToolKey: String(step.querySelector(".task-trace-round-chip.is-active")?.dataset.toolKey || "").trim(),
                roundActiveToolKeys: Array.from(step.querySelectorAll(".task-trace-round-tools")).reduce((acc, roundHost) => {
                    const roundKey = String(roundHost.dataset.roundKey || "").trim();
                    const activeToolKey = String(roundHost.querySelector(".task-trace-round-chip.is-active")?.dataset.toolKey || "").trim();
                    if (roundKey && activeToolKey) acc[roundKey] = activeToolKey;
                    return acc;
                }, {}),
                noteOpenKeys: typeof captureNoteReadOpenKeys === "function" ? captureNoteReadOpenKeys(step) : [],
                scrolls,
            };
        })
        : [];
    return {
        scrollTop: recordedScrollTop(traceList),
        items: traceItems,
    };
}

function captureTaskDetailViewState() {
    const traceState = captureTraceSectionViewState(U.adFlow);
    const messageState = captureTraceSectionViewState(U.adMessages);
    const spawnReviewState = captureTraceSectionViewState(U.adSpawnReviews);
    // 两区是与消息列表同构的折叠行列表，展开态/滚动位置走同一套捕获，切 tab 不丢。
    const outputState = captureTraceSectionViewState(U.adOutput);
    const acceptanceState = captureTraceSectionViewState(U.adAcceptance);
    return {
        detailScrollTop: recordedScrollTop(U.detail),
        traceScrollTop: traceState.scrollTop,
        messageScrollTop: messageState.scrollTop,
        spawnReviewScrollTop: spawnReviewState.scrollTop,
        outputScrollTop: outputState.scrollTop,
        acceptanceScrollTop: acceptanceState.scrollTop,
        artifactListScrollTop: recordedScrollTop(U.artifactList),
        artifactContentScrollTop: recordedScrollTop(U.artifactContent),
        traceItems: traceState.items,
        messageItems: messageState.items,
        spawnReviewItems: spawnReviewState.items,
        outputItems: outputState.items,
        acceptanceItems: acceptanceState.items,
    };
}

function applyTaskTraceItemViewState(traceList, traceItems) {
    if (!(traceList instanceof HTMLElement) || !Array.isArray(traceItems) || !traceItems.length) return;
    const keyState = new Map();
    const titleState = new Map();
    traceItems.forEach((item) => {
        if (item?.key && !keyState.has(item.key)) keyState.set(item.key, !!item.open);
        if (item?.title && !titleState.has(item.title)) titleState.set(item.title, !!item.open);
    });
    Array.from(traceList.querySelectorAll(".task-trace-step")).forEach((step, index) => {
        const traceKey = String(step.dataset.traceKey || "").trim();
        const title = String(step.querySelector(".interaction-step-title")?.textContent || "").trim();
        const traceState = keyState.has(traceKey)
            ? traceItems.find((item) => item?.key === traceKey)
            : (titleState.has(title) ? traceItems.find((item) => item?.title === title) : traceItems[index]);
        const nextOpen = typeof traceState?.open === "boolean"
            ? traceState.open
            : undefined;
        if (typeof nextOpen === "boolean") step.open = nextOpen;
        const activeToolKey = String(traceState?.activeToolKey || "").trim();
        if (typeof setTraceRoundActiveTool === "function") {
            const roundHosts = Array.from(step.querySelectorAll(".task-trace-round-tools"));
            const roundActiveToolKeys = traceState?.roundActiveToolKeys && typeof traceState.roundActiveToolKeys === "object"
                ? traceState.roundActiveToolKeys
                : null;
            const hasRoundActiveToolKeys = !!roundActiveToolKeys && Object.keys(roundActiveToolKeys).length > 0;
            roundHosts.forEach((roundHost, roundIndex) => {
                if (!(roundHost instanceof HTMLElement)) return;
                const roundKey = String(roundHost.dataset.roundKey || "").trim();
                const persistedToolKey = roundKey && roundActiveToolKeys
                    ? String(roundActiveToolKeys[roundKey] || "").trim()
                    : "";
                // 只有拿不到按轮账本（旧快照）时才退回"把这个卡里第一个选中项兜到第一轮"；
                // 有账本时再把同一个 key 抹到第一轮，等于替别的轮开面板。
                const fallbackToolKey = !hasRoundActiveToolKeys && roundIndex === 0 ? activeToolKey : "";
                setTraceRoundActiveTool(roundHost, persistedToolKey || fallbackToolKey);
            });
        }
        if (typeof applyNoteReadOpenKeys === "function") applyNoteReadOpenKeys(step, traceState?.noteOpenKeys);
        applyTraceStepNestedScroll(step, traceState, traceKey);
    });
}

// 输出框水合落地后内容变高：重建那一刻被预览夹住的偏移要再放一次。只补滚动位置，
// 不重放展开态——水合是网络往返，这段窗口里用户可能已经又点开了别的卡片。
function reapplyTaskTraceNestedScroll(state, { trace = true, messages = true, spawnReviews = true } = {}) {
    if (!state || typeof state !== "object") return;
    const reapply = (host, traceItems) => {
        const traceList = host?.querySelector?.(".task-trace-list");
        if (!(traceList instanceof HTMLElement) || !Array.isArray(traceItems) || !traceItems.length) return;
        const byKey = new Map();
        traceItems.forEach((item) => {
            const key = String(item?.key || "").trim();
            if (key && !byKey.has(key)) byKey.set(key, item);
        });
        Array.from(traceList.querySelectorAll(".task-trace-step")).forEach((step, index) => {
            const traceKey = String(step.dataset.traceKey || "").trim();
            const traceState = byKey.get(traceKey) || traceItems[index];
            applyTraceStepNestedScroll(step, traceState, traceKey);
        });
    };
    if (trace) reapply(U.adFlow, state.traceItems);
    if (messages) reapply(U.adMessages, state.messageItems);
    if (spawnReviews) reapply(U.adSpawnReviews, state.spawnReviewItems);
}

// 还原道的代次：输出框水合是异步的，落地时若已经又还原过一轮，旧偏移就不再补。
let taskDetailRestoreToken = 0;

function restoreTaskDetailViewState(
    state,
    {
        detail = true,
        trace = true,
        traceItems = true,
        messages = true,
        messageItems = true,
        spawnReviews = true,
        spawnReviewItems = true,
        output = true,
        outputItems = true,
        acceptance = true,
        acceptanceItems = true,
        artifactList = true,
        artifactContent = true,
    } = {},
) {
    if (!state || typeof state !== "object") return;
    const getTraceList = () => U.adFlow?.querySelector(".task-trace-list");
    const getMessageList = () => U.adMessages?.querySelector(".task-trace-list");
    const getSpawnReviewList = () => U.adSpawnReviews?.querySelector(".task-trace-list");
    const getOutputList = () => U.adOutput?.querySelector(".task-trace-list");
    const getAcceptanceList = () => U.adAcceptance?.querySelector(".task-trace-list");
    const getArtifactList = () => U.artifactList;
    const getArtifactContent = () => U.artifactContent;
    const applyTaskListScroll = (host, wanted) => {
        if (!(host instanceof HTMLElement)) return;
        if (typeof applyTaskListScrollTop === "function") {
            applyTaskListScrollTop(host, wanted);
            return;
        }
        setElementScrollTop(host, wanted);
    };
    const applyScrollPositions = () => {
        const traceList = getTraceList();
        const messageList = getMessageList();
        const spawnReviewList = getSpawnReviewList();
        if (detail) applyTaskListScroll(U.detail, state.detailScrollTop);
        if (trace) applyTaskListScroll(traceList, state.traceScrollTop);
        if (messages) applyTaskListScroll(messageList, state.messageScrollTop);
        if (spawnReviews) applyTaskListScroll(spawnReviewList, state.spawnReviewScrollTop);
        if (output) applyTaskListScroll(getOutputList(), state.outputScrollTop);
        if (acceptance) applyTaskListScroll(getAcceptanceList(), state.acceptanceScrollTop);
        if (artifactList) applyTaskListScroll(getArtifactList(), state.artifactListScrollTop);
        if (artifactContent) applyTaskListScroll(getArtifactContent(), state.artifactContentScrollTop);
    };
    if (trace && traceItems) applyTaskTraceItemViewState(getTraceList(), state.traceItems);
    if (messages && messageItems) applyTaskTraceItemViewState(getMessageList(), state.messageItems);
    if (spawnReviews && spawnReviewItems) applyTaskTraceItemViewState(getSpawnReviewList(), state.spawnReviewItems);
    if (output && outputItems) applyTaskTraceItemViewState(getOutputList(), state.outputItems);
    if (acceptance && acceptanceItems) applyTaskTraceItemViewState(getAcceptanceList(), state.acceptanceItems);
    applyScrollPositions();
    window.requestAnimationFrame(() => {
        applyScrollPositions();
        window.requestAnimationFrame(applyScrollPositions);
    });
    // 输出框水合是异步的：这一刻面板里还是预览，偏移被夹住；等这一批水合落地再补一次。
    // 期间若又还原过一轮（token 已换），这一份旧偏移就不再补——否则会把用户刚滚到的
    // 位置拽回去。
    const restoreToken = ++taskDetailRestoreToken;
    if (typeof whenTraceHydrationSettled === "function") {
        whenTraceHydrationSettled().then(() => {
            if (restoreToken !== taskDetailRestoreToken) return;
            reapplyTaskTraceNestedScroll(state, {
                trace: trace && traceItems,
                messages: messages && messageItems,
                spawnReviews: spawnReviews && spawnReviewItems,
            });
        });
    }
}

function renderTaskSectionHeading(heading, { icon, label, count = 0 } = {}) {
    if (!(heading instanceof HTMLElement)) return;
    heading.innerHTML = `
        <i data-lucide="${esc(icon || "circle")}"></i>
        <span>${esc(label || "")}</span>
        <span class="section-count-badge" data-empty="${count > 0 ? "false" : "true"}">${esc(count)}</span>
    `;
}

function renderFlowHeading() {
    if (!(U.adFlowHeading instanceof HTMLElement)) return;
    U.adFlowHeading.innerHTML = '<i data-lucide="workflow"></i><span>执行流程</span>';
    icons();
}

function renderMessageHeading(count = 0) {
    renderTaskSectionHeading(U.adMessagesHeading, { icon: "inbox", label: "消息列表", count });
    icons();
}

function renderSpawnReviewHeading(count = 0) {
    renderTaskSectionHeading(U.adSpawnReviewsHeading, { icon: "git-branch", label: "派生记录", count });
    icons();
}

function renderArtifactHeading(count = 0) {
    renderTaskSectionHeading(U.artifactHeading, { icon: "files", label: "文件", count });
    icons();
}

function sessionMessageCount(session) {
    return Math.max(0, normalizeInt(session?.message_count, 0));
}

// 服务端回复序号：缺失（旧后端 / 未升级）返回 -1，前端据此走 message_count 兼容分支。
function sessionReplySeq(session) {
    const raw = session?.reply_seq;
    if (raw === undefined || raw === null || raw === "") return -1;
    const value = normalizeInt(raw, -1);
    return value >= 0 ? value : -1;
}

function sessionUnreadCount(sessionId) {
    const key = String(sessionId || "").trim();
    if (!key) return 0;
    const unread = Math.max(0, normalizeInt(S.ceoSessionUnread?.[key], 0));
    const manual = S.ceoSessionManualUnread?.[key] ? 1 : 0;
    return Math.max(unread, manual);
}

/* 会话切换后的一次性 unread 豁免:
   列表通道(ceo.sessions.patch/snapshot、REST)的 message_count 更新滞后于聊天通道渲染,
   且切换瞬间 closeCeoWs 会丢掉在途 patch;切走之后迟到的计数补算会把用户已经看过的
   旧消息误判为原会话的 unread。用户发起的切换(切换/新建会话)时为被离开的会话武装一条
   窗口期豁免(多槽、互不覆盖):窗口期内其第一个正增量视为已读(只抬 baseline 不计 unread),
   消费即失效;窗口过期自动作废,不误吞真新消息。 */
const CEO_SESSION_UNREAD_EXEMPT_WINDOW_MS = 10000;

function normalizeResourcePageSize(value, fallback = RESOURCE_PAGE_SIZES[0]) {
    const next = normalizeInt(value, fallback);
    return RESOURCE_PAGE_SIZES.includes(next) ? next : fallback;
}

function paginateResources(items, page, pageSize) {
    const total = Array.isArray(items) ? items.length : 0;
    const size = normalizeResourcePageSize(pageSize, RESOURCE_PAGE_SIZES[0]);
    const totalPages = Math.max(1, Math.ceil(total / size));
    const currentPage = clamp(normalizeInt(page, 1), 1, totalPages);
    const startIndex = total ? ((currentPage - 1) * size) + 1 : 0;
    const endIndex = total ? Math.min(currentPage * size, total) : 0;
    const startOffset = total ? startIndex - 1 : 0;
    return {
        total,
        pageSize: size,
        totalPages,
        currentPage,
        startIndex,
        endIndex,
        items: total ? items.slice(startOffset, startOffset + size) : [],
    };
}

function syncResourcePagination(kind, meta) {
    const isSkill = kind === "skill";
    const pageInfo = isSkill ? U.skillPageInfo : U.toolPageInfo;
    const prevBtn = isSkill ? U.skillPagePrev : U.toolPagePrev;
    const nextBtn = isSkill ? U.skillPageNext : U.toolPageNext;
    const pageSizeSelect = isSkill ? U.skillPageSize : U.toolPageSize;
    const pageSize = isSkill ? ResourcesState.skillPageSize : ResourcesState.toolPageSize;

    if (pageInfo) {
        pageInfo.textContent = meta.total
            ? `第 ${meta.currentPage}/${meta.totalPages} 页 · 显示 ${meta.startIndex}-${meta.endIndex} / 共 ${meta.total} 项`
            : "共 0 项";
    }
    if (prevBtn) prevBtn.disabled = meta.currentPage <= 1 || meta.total === 0;
    if (nextBtn) nextBtn.disabled = meta.currentPage >= meta.totalPages || meta.total === 0;
    if (pageSizeSelect instanceof HTMLSelectElement) {
        const nextValue = String(pageSize);
        if (pageSizeSelect.value !== nextValue) pageSizeSelect.value = nextValue;
        syncResourceSelectUI(pageSizeSelect);
    }
}

function resetSkillPagination() {
    ResourcesState.skillPage = 1;
    renderSkills();
}

function resetToolPagination() {
    ResourcesState.toolPage = 1;
    renderTools();
}

function syncTaskPagination(meta) {
    if (U.taskPageInfo) {
        // 搜索结果被上限截断时总数未知，标一个 `+` 而不是谎报精确值。
        const truncatedMark = String(S.taskSearchQuery || "").trim() && S.taskSearchTruncated ? "+" : "";
        U.taskPageInfo.textContent = meta.total
            ? `第 ${meta.currentPage}/${meta.totalPages} 页 · 显示 ${meta.startIndex}-${meta.endIndex} / 共 ${meta.total}${truncatedMark} 项`
            : "共 0 项";
    }
    if (U.taskPagePrev) U.taskPagePrev.disabled = meta.currentPage <= 1 || meta.total === 0;
    if (U.taskPageNext) U.taskPageNext.disabled = meta.currentPage >= meta.totalPages || meta.total === 0;
    if (U.taskPageSize instanceof HTMLSelectElement) {
        const nextValue = String(S.taskPageSize);
        if (U.taskPageSize.value !== nextValue) U.taskPageSize.value = nextValue;
        syncResourceSelectUI(U.taskPageSize);
    }
}

function scrollTaskListToTop() {
    U.taskGrid?.scrollTo?.({ top: 0, behavior: "auto" });
    U.taskGrid?.closest(".project-list-container")?.scrollTo?.({ top: 0, behavior: "auto" });
}

function setTaskPage(page) {
    // 分页基准与大厅当前展示的条目同源（搜索态是匹配集合，否则是当前分组）。
    const meta = paginateResources(taskHallCurrentPageItems(), page, S.taskPageSize);
    S.taskPage = meta.currentPage;
    renderTasks();
    scrollTaskListToTop();
}

function setTaskPageSize(value) {
    S.taskPageSize = normalizeResourcePageSize(value, S.taskPageSize);
    S.taskPage = 1;
    renderTasks();
    scrollTaskListToTop();
}

function setSkillPage(page) {
    const meta = paginateResources(filterSkills(), page, ResourcesState.skillPageSize);
    ResourcesState.skillPage = meta.currentPage;
    renderSkills();
    U.skillList?.scrollTo?.({ top: 0, behavior: "auto" });
}

function setToolPage(page) {
    const meta = paginateResources(filterTools(), page, ResourcesState.toolPageSize);
    ResourcesState.toolPage = meta.currentPage;
    renderTools();
    U.toolList?.scrollTo?.({ top: 0, behavior: "auto" });
}

function setSkillPageSize(value) {
    ResourcesState.skillPageSize = normalizeResourcePageSize(value, ResourcesState.skillPageSize);
    ResourcesState.skillPage = 1;
    renderSkills();
    U.skillList?.scrollTo?.({ top: 0, behavior: "auto" });
}

function setToolPageSize(value) {
    ResourcesState.toolPageSize = normalizeResourcePageSize(value, ResourcesState.toolPageSize);
    ResourcesState.toolPage = 1;
    renderTools();
    U.toolList?.scrollTo?.({ top: 0, behavior: "auto" });
}

function ensureSkillPageForItem(skillId) {
    const targetId = String(skillId || "").trim();
    if (!targetId) return;
    const items = filterSkills();
    const index = items.findIndex((item) => item.skill_id === targetId);
    if (index < 0) return;
    ResourcesState.skillPage = Math.floor(index / ResourcesState.skillPageSize) + 1;
}

function ensureToolPageForItem(toolId) {
    const targetId = String(toolId || "").trim();
    if (!targetId) return;
    const items = filterTools();
    const index = items.findIndex((item) => item.tool_id === targetId);
    if (index < 0) return;
    ResourcesState.toolPage = Math.floor(index / ResourcesState.toolPageSize) + 1;
}

function applyTaskDefaultsPayload(payload = {}) {
    const runtime = payload?.main_runtime && typeof payload.main_runtime === "object"
        ? payload.main_runtime
        : payload?.mainRuntime && typeof payload.mainRuntime === "object"
            ? payload.mainRuntime
            : {};
    const taskDefaults = payload?.task_defaults && typeof payload.task_defaults === "object"
        ? payload.task_defaults
        : payload?.taskDefaults && typeof payload.taskDefaults === "object"
            ? payload.taskDefaults
            : {};
    const defaultMaxDepth = Math.max(0, normalizeInt(runtime.default_max_depth ?? runtime.defaultMaxDepth, S.taskDefaults.defaultMaxDepth));
    const maxDepth = Math.max(0, normalizeInt(taskDefaults.max_depth ?? taskDefaults.maxDepth, defaultMaxDepth));
    const hardMaxDepth = Math.max(
        defaultMaxDepth,
        normalizeInt(runtime.hard_max_depth ?? runtime.hardMaxDepth, S.taskDefaults.hardMaxDepth),
        TASK_DEPTH_PRESET_MAX,
        maxDepth,
    );
    S.taskDefaults.scope = String(payload?.scope || S.taskDefaults.scope || "global").trim() || "global";
    S.taskDefaults.defaultMaxDepth = defaultMaxDepth;
    S.taskDefaults.hardMaxDepth = hardMaxDepth;
    S.taskDefaults.maxDepth = maxDepth;
    S.taskDefaults.customMode = false;
    S.taskDefaults.customDraft = !TASK_DEPTH_PRESET_VALUES.includes(maxDepth) ? String(maxDepth) : "";
    S.taskDefaults.loading = false;
    S.taskDefaults.saving = false;
    renderTaskDepthControl();
    return S.taskDefaults;
}

function renderTaskDepthControl() {
    if (!U.taskDepthSelect || !U.taskDepthHint) return;
    const defaultMaxDepth = Math.max(0, normalizeInt(S.taskDefaults.defaultMaxDepth, 1));
    const currentMaxDepth = Math.max(0, normalizeInt(S.taskDefaults.maxDepth, defaultMaxDepth));
    const disabled = S.taskDefaults.loading || S.taskDefaults.saving;
    const currentIsCustomValue = !TASK_DEPTH_PRESET_VALUES.includes(currentMaxDepth);
    const editingCustomValue = !!S.taskDefaults.customMode;
    const select = U.taskDepthSelect;

    select.replaceChildren();
    TASK_DEPTH_PRESET_VALUES.forEach((depth) => {
        const option = document.createElement("option");
        option.value = String(depth);
        option.textContent = `${depth} 层`;
        option.selected = !editingCustomValue && depth === currentMaxDepth;
        select.appendChild(option);
    });
    if (currentIsCustomValue && !editingCustomValue) {
        const currentOption = document.createElement("option");
        currentOption.value = String(currentMaxDepth);
        currentOption.textContent = `${currentMaxDepth} 层`;
        currentOption.selected = true;
        select.appendChild(currentOption);
    }
    const customOption = document.createElement("option");
    customOption.value = TASK_DEPTH_CUSTOM_VALUE;
    customOption.textContent = "自定义";
    customOption.selected = editingCustomValue;
    select.appendChild(customOption);
    select.disabled = disabled;
    select.value = editingCustomValue ? TASK_DEPTH_CUSTOM_VALUE : String(currentMaxDepth);
    select.dataset.scope = "global";
    buildResourceSelect(select);
    syncResourceSelectUI(select);

    if (U.taskDepthHint) {
        U.taskDepthHint.textContent = "";
        U.taskDepthHint.hidden = true;
    }
}

async function loadTaskDefaults() {
    S.taskDefaults.requestToken += 1;
    const token = S.taskDefaults.requestToken;
    S.taskDefaults.loading = true;
    renderTaskDepthControl();
    try {
        const payload = await ApiClient.getMainRuntimeTaskDefaults();
        if (token !== S.taskDefaults.requestToken) return payload;
        return applyTaskDefaultsPayload(payload);
    } catch (e) {
        if (token !== S.taskDefaults.requestToken) return null;
        S.taskDefaults.loading = false;
        S.taskDefaults.saving = false;
        renderTaskDepthControl();
        showToast({ title: "深度设置加载失败", text: e.message || "Unknown error", kind: "error" });
        return null;
    }
}

async function saveTaskDefaultMaxDepth(value) {
    if (!U.taskDepthSelect) return;
    const nextDepth = Math.max(0, normalizeInt(value, S.taskDefaults.defaultMaxDepth));
    if (!S.taskDefaults.loading && !S.taskDefaults.saving && nextDepth === normalizeInt(S.taskDefaults.maxDepth, nextDepth)) {
        renderTaskDepthControl();
        return;
    }
    const previousDepth = S.taskDefaults.maxDepth;
    S.taskDefaults.maxDepth = nextDepth;
    S.taskDefaults.saving = true;
    renderTaskDepthControl();
    try {
        const payload = await ApiClient.updateMainRuntimeTaskDefaults({ max_depth: nextDepth });
        applyTaskDefaultsPayload(payload);
    } catch (e) {
        S.taskDefaults.maxDepth = previousDepth;
        S.taskDefaults.saving = false;
        renderTaskDepthControl();
        showToast({ title: "深度更新失败", text: e.message || "Unknown error", kind: "error" });
    }
}

async function submitCustomTaskDepth(rawValue) {
    if (S.taskDefaults.loading || S.taskDefaults.saving) return;
    const value = rawValue === undefined ? (S.taskDefaults.customDraft || "") : rawValue;
    const parsed = parseNonNegativeInteger(value);
    if (parsed === null) {
        showToast({ title: "自定义深度无效", text: "请输入不为负数的整数。", kind: "error" });
        const inlineInput = taskDepthInlineInput();
        inlineInput?.focus();
        inlineInput?.select();
        return;
    }
    S.taskDefaults.customDraft = String(parsed);
    S.taskDefaults.customMode = !TASK_DEPTH_PRESET_VALUES.includes(parsed);
    closeResourceSelects();
    await saveTaskDefaultMaxDepth(parsed);
}

function taskDepthInlineInput() {
    return document.querySelector("#task-depth-select-menu .task-depth-inline-input");
}

// “自定义”这一行本身就是输入位：选中它不提交值，只把光标放进行内输入框，
// 回车或“应用”才写入。以前是按钮旁边再挂一个独立输入框，占位又打断点击流。
function buildTaskDepthCustomOptionRow(shell, row) {
    row.classList.add("resource-select-option--custom");
    const label = document.createElement("span");
    label.className = "resource-select-option-label";
    label.textContent = "自定义";
    const input = document.createElement("input");
    input.type = "number";
    input.min = "0";
    input.step = "1";
    input.inputMode = "numeric";
    input.className = "task-depth-inline-input spinless-number-input";
    input.value = String(S.taskDefaults.customDraft || S.taskDefaults.maxDepth || "");
    input.setAttribute("aria-label", "自定义全局任务树深度");
    input.placeholder = "层数";
    const apply = document.createElement("button");
    apply.type = "button";
    apply.className = "toolbar-btn ghost small task-depth-inline-apply";
    apply.textContent = "应用";
    row.addEventListener("click", (e) => {
        e.stopPropagation();
        if (e.target === input || e.target === apply) return;
        input.focus();
        input.select();
    });
    input.addEventListener("click", (e) => e.stopPropagation());
    input.addEventListener("input", () => {
        S.taskDefaults.customDraft = String(input.value ?? "");
    });
    input.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) {
            e.preventDefault();
            e.stopPropagation();
            void submitCustomTaskDepth(input.value);
            return;
        }
        if (e.key === "Escape") {
            e.preventDefault();
            e.stopPropagation();
            closeResourceSelects({ restoreFocus: true });
        }
    });
    apply.addEventListener("click", (e) => {
        e.stopPropagation();
        void submitCustomTaskDepth(input.value);
    });
    row.append(label, input, apply);
    queueMicrotask(() => {
        if (!shell.classList.contains("is-open")) return;
        input.focus();
        input.select();
    });
    return row;
}

function taskCreatedSortValue(task) {
    const parsed = Date.parse(String(task?.created_at || ""));
    return Number.isFinite(parsed) ? parsed : Number.NEGATIVE_INFINITY;
}

function orderedTasks(tasks = S.tasks) {
    if (
        (tasks === S.tasks || tasks == null)
        && S.tasksById
        && typeof S.tasksById === "object"
        && Array.isArray(S.orderedTaskIds)
        && S.orderedTaskIds.length
    ) {
        return S.orderedTaskIds
            .map((taskId) => S.tasksById?.[taskId] || null)
            .filter(Boolean);
    }
    return (Array.isArray(tasks) ? tasks : []).toSorted((left, right) => {
        const timeDiff = taskCreatedSortValue(right) - taskCreatedSortValue(left);
        if (timeDiff !== 0) return timeDiff;
        const rightCreatedAt = String(right?.created_at || "");
        const leftCreatedAt = String(left?.created_at || "");
        if (rightCreatedAt !== leftCreatedAt) return rightCreatedAt.localeCompare(leftCreatedAt);
        return String(left?.task_id || "").localeCompare(String(right?.task_id || ""));
    });
}

function canSelectCeoBulkSessions() {
    return !(S.ceoPauseBusy || S.ceoUploadBusy || S.ceoSessionCatalogBusy);
}

function safeHref(value) {
    const href = String(value || "").trim();
    if (!href) return "#";
    if (/^(https?:|mailto:|tel:)/i.test(href) || href.startsWith("/") || href.startsWith("#")) return esc(href);
    return "#";
}

function ceoMarkdownImageSrc(href) {
    const src = String(href || "").trim();
    if (!src) return "";
    if (/^https?:\/\//i.test(src)) return esc(src);
    if (/^data:/i.test(src)) return "";
    if (src.startsWith("/") && !/^[A-Za-z]:[\\/]/.test(src)) return esc(src);
    const params = new URLSearchParams({
        session_id: String(activeSessionId() || "").trim(),
        path: src,
    });
    return esc(`/api/ceo/uploads/file?${params.toString()}`);
}

// 正文里点开的本地路径：走只读本地文件通道（会话上传目录之外的 Downloads /
// workspace 文件也能看），不要求文件属于当前会话的上传目录。
function ceoLocalFilePathHref(path) {
    const params = new URLSearchParams({ path: String(path || "") });
    return esc(`/api/ceo/local-file?${params.toString()}`);
}

function createMarkdownToken(tokens, html) {
    const token = `${MD_TOKEN_MARKER}${tokens.length}${MD_TOKEN_MARKER}`;
    tokens.push(html);
    return token;
}

// Markdown destination 里允许空格：Windows 路径（E:\Projects\Negi Data\…）几乎都有。
// 旧正则把空白当 destination 结束符，整条 `![]()` 原样漏成文本，签名 token 也跟着
// 摊在会话里。这里统一拆出 `<路径>` 尖括号形态和结尾的 ` "标题"` 槽。
function splitMarkdownTarget(value) {
    let target = String(value || "").trim();
    let title = "";
    const titleMatch = /^(.*?)\s+"([^"]*)"\s*$/.exec(target);
    if (titleMatch) {
        target = String(titleMatch[1] || "").trim();
        title = String(titleMatch[2] || "").trim();
    }
    if (target.startsWith("<") && target.endsWith(">")) {
        target = target.slice(1, -1).trim();
    }
    return { target, title };
}

// `![](路径)` 现在承载所有文件类型，不止图片：后缀决定渲染成图片还是文件卡片。
const CEO_MARKDOWN_IMAGE_SUFFIXES = new Set(["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"]);

function ceoMarkdownFileName(value) {
    // 查询串与 hash 不算文件名的一部分：签名链接的后缀来自 path 参数之外的那段原文，
    // 而这里只需要"末段 + 扩展名"做类型判断。
    const text = String(value || "").trim().split(/[?#]/)[0];
    return String(text.split(/[\\/]/).pop() || "").trim();
}

function ceoMarkdownFileSuffix(name) {
    const base = ceoMarkdownFileName(name);
    const dot = base.lastIndexOf(".");
    return dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
}

// 裸地址识别：网页链接按新标签打开；文件路径按「点击复制路径」处理。
// 行内代码与 markdown 链接在这之前已经 token 化，走到这里只剩纯文本。
function autolinkMarkdownText(text, tokens) {
    let output = String(text || "");
    // 句子边界字符集：全角标点本身就是中文句子的分隔符，半角 , ; 也按边界处理。
    // 半角 . : ! ? 不列进来：域名点、端口与查询串都靠它们，只能按「尾部标点」剥离。
    // 渲染占位符（私有区 U+E000 / 记忆页句柄占位 U+E001）也是边界：它们只该活在本次
    // 解析里，被路径/网址正则吞进链接就会出现无字形的方块字符（会话 web:ceo-81a4fd000735 的乱码实案）。
    const stopChars = "\\s<>\"'`|）】》，。；：！？、…～「」『』【】（）《》〈〉“”‘’,;" + MD_TOKEN_MARKER + "\uE001";
    output = output.replace(new RegExp(`https?://[^${stopChars}]+`, "g"), (match) => {
        const trailingMatch = match.match(/[.,;:!?]+$/);
        const trailing = trailingMatch ? trailingMatch[0] : "";
        const url = trailing ? match.slice(0, -trailing.length) : match;
        if (!url) return match;
        return createMarkdownToken(
            tokens,
            `<a href="${safeHref(url)}" target="_blank" rel="noreferrer noopener">${esc(url)}</a>`,
        ) + trailing;
    });
    const pathToken = (match) => {
        // 能打开就直接弹窗查看（本地只读文件通道），打不开时由点击处理回退成复制路径。
        const href = ceoLocalFilePathHref(match);
        const name = String(match).split(/[\\/]/).pop() || match;
        return createMarkdownToken(
            tokens,
            `<a class="msg-path-link" href="${href}" data-path-copy="${esc(match)}" data-path-open="1" data-media-open="auto" data-media-name="${esc(name)}" data-media-title="${esc(match)}" target="_blank" rel="noreferrer noopener" title="点击查看；打不开时复制路径">${esc(match)}</a>`,
        );
    };
    output = output.replace(new RegExp(`(?:[A-Za-z]:[\\\\/](?:[^${stopChars}*?]+[\\\\/])*[^${stopChars}*?]+|\\\\\\\\[^${stopChars}*?]+)`, "g"), pathToken);
    output = output.replace(/(?<![\w/.\-])((?:[\w.\-]+\/)+[\w.\-]+\.[A-Za-z0-9]{1,8})(?![\w/.\-])/g, pathToken);
    return output;
}

// `![alt](target)` / `[label](target)` 的标签允许成对嵌套方括号（CommonMark
// link text 的写法，如 `![[分类] 文件名.md](路径)`）。旧正则 `[^\]]*` 在第一个
// `]` 就截断，把整条引用漏成原文；这里按括号深度扫描。
function replaceMarkdownRefs(text, { image }, replacer) {
    const source = String(text ?? "");
    const pieces = [];
    let cursor = 0;
    let index = 0;
    while (index < source.length) {
        const isImage = source[index] === "!" && source[index + 1] === "[";
        if (image ? !isImage : source[index] !== "[") {
            index += 1;
            continue;
        }
        const open = isImage ? index + 1 : index;
        let depth = 0;
        let close = -1;
        for (let scan = open; scan < source.length; scan += 1) {
            const ch = source[scan];
            if (ch === "\\" && scan + 1 < source.length) {
                scan += 1;
                continue;
            }
            if (ch === "[") depth += 1;
            else if (ch === "]") {
                depth -= 1;
                if (depth === 0) {
                    close = scan;
                    break;
                }
            }
        }
        if (close < 0 || source[close + 1] !== "(") {
            index += 1;
            continue;
        }
        const label = source.slice(open + 1, close);
        if (!image && !label) {
            index += 1;
            continue;
        }
        const targetStart = close + 2;
        let targetEnd = targetStart;
        while (
            targetEnd < source.length
            && source[targetEnd] !== ")"
            && source[targetEnd] !== "\n"
        ) {
            targetEnd += 1;
        }
        if (source[targetEnd] !== ")" || targetEnd === targetStart) {
            index += 1;
            continue;
        }
        pieces.push(source.slice(cursor, index));
        pieces.push(
            String(
                replacer(
                    source.slice(index, targetEnd + 1),
                    label,
                    source.slice(targetStart, targetEnd)
                )
            )
        );
        cursor = targetEnd + 1;
        index = cursor;
    }
    pieces.push(source.slice(cursor));
    return pieces.join("");
}

function backtickRunEnd(source, index) {
    let cursor = index;
    while (cursor < source.length && source[cursor] === "`") cursor += 1;
    return cursor;
}

// 代码段按 CommonMark 配对：N 枚反引号开，下一个恰好 N 枚的串收尾，途中别的长度的
// 串保持字面，落单的串也是字面。旧的 /`([^`\n]+)`/g 在双反引号上会错配，把整句
// 正文吞进 <code>（会话 web:ceo-0907d7122739 实案）。不跨行：段落按行拼，跨行配对
// 会把整段吞掉。后端按同一套规则保护代码区，两边必须一致。
function tokenizeCodeSpans(text, tokens) {
    const source = String(text ?? "");
    let output = "";
    let cursor = 0;
    let index = 0;
    while (index < source.length) {
        if (source[index] !== "`") {
            index += 1;
            continue;
        }
        const openEnd = backtickRunEnd(source, index);
        const width = openEnd - index;
        let scan = openEnd;
        let closeStart = -1;
        while (scan < source.length && source[scan] !== "\n") {
            if (source[scan] !== "`") {
                scan += 1;
                continue;
            }
            const runEnd = backtickRunEnd(source, scan);
            if (runEnd - scan === width) {
                closeStart = scan;
                break;
            }
            scan = runEnd;
        }
        if (closeStart < 0) {
            index = openEnd;
            continue;
        }
        const closeEnd = backtickRunEnd(source, closeStart);
        output += source.slice(cursor, index);
        output += createMarkdownToken(tokens, `<code>${esc(source.slice(openEnd, closeStart))}</code>`);
        cursor = closeEnd;
        index = closeEnd;
    }
    return output + source.slice(cursor);
}

function renderInlineMarkdown(value, { allowLinks = true } = {}) {    let text = String(value ?? "");
    if (!text) return "";
    const tokens = [];

    text = tokenizeCodeSpans(text, tokens);
    if (allowLinks) {
        text = replaceMarkdownRefs(text, { image: true }, (_match, alt, target) => {
            const parsed = splitMarkdownTarget(target);
            const rawSrc = parsed.target;
            const safeSrc = ceoMarkdownImageSrc(rawSrc);
            if (!safeSrc) return _match;
            const label = esc(String(alt || "image").trim() || "image");
            // 后缀取自路径而不是 alt：alt 常是「三季度报告」这类描述，不带扩展名。
            const fileName = ceoMarkdownFileName(rawSrc);
            const clickHref = /^\/api\/ceo\/media\/original\?/.test(parsed.title)
                ? esc(parsed.title)
                : "";
            const openHref = clickHref || safeSrc;
            const openName = esc(fileName || String(alt || "file").trim() || "file");
            if (!CEO_MARKDOWN_IMAGE_SUFFIXES.has(ceoMarkdownFileSuffix(fileName))) {
                // 非图片不进 <img>：浏览器只会画一个破图标，而且点开也没内容。
                // 渲染成文件卡片，点开由 media-viewer 按后缀决定预览还是保存。
                return createMarkdownToken(
                    tokens,
                    `<a class="msg-file-chip" href="${openHref}" data-media-open="auto" data-media-name="${openName}" data-media-title="${label}">` +
                        `<svg class="msg-file-chip-icon" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">` +
                        `<path d="M4.5 1.5h5l2.5 2.5v10.5h-7.5z" fill="none" stroke="currentColor" stroke-width="1.1"/>` +
                        `<path d="M9.5 1.5V4h2.5" fill="none" stroke="currentColor" stroke-width="1.1"/></svg>` +
                        `<span>${label}</span></a>`
                );
            }
            const imgTag = `<img class="msg-inline-image" src="${safeSrc}" alt="${label}" title="${label}" loading="lazy">`;
            // 没有签名标题时过去只留一个不可点的 <img>；现在一律可点，href 退回内联取文件那条路。
            return createMarkdownToken(
                tokens,
                `<a class="msg-inline-image-link" href="${openHref}" data-media-open="auto" data-media-name="${openName}" data-media-title="${label}">${imgTag}</a>`
            );
        });
        text = replaceMarkdownRefs(text, { image: false }, (_match, label, target) => {
            const href = splitMarkdownTarget(target).target;
            if (/^\/api\/ceo\/media\/original\?/.test(href)) {
                const chipLabel = esc(String(label || "file").trim() || "file");
                return createMarkdownToken(
                    tokens,
                    `<a class="msg-file-chip" href="${esc(href)}" data-media-open="auto" data-media-name="${chipLabel}">` +
                        `<svg class="msg-file-chip-icon" viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">` +
                        `<path d="M4.5 1.5h5l2.5 2.5v10.5h-7.5z" fill="none" stroke="currentColor" stroke-width="1.1"/>` +
                        `<path d="M9.5 1.5V4h2.5" fill="none" stroke="currentColor" stroke-width="1.1"/></svg>` +
                        `<span>${chipLabel}</span></a>`
                );
            }
            return createMarkdownToken(
                tokens,
                `<a href="${safeHref(href)}" target="_blank" rel="noreferrer noopener">${renderInlineMarkdown(label, { allowLinks: false })}</a>`
            );
        });
        text = autolinkMarkdownText(text, tokens);
    }

    text = esc(text);
    text = text.replace(/\*\*([^*][\s\S]*?)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/__([^_][\s\S]*?)__/g, "<strong>$1</strong>");
    text = text.replace(/~~([^~][\s\S]*?)~~/g, "<del>$1</del>");
    text = text.replace(/(^|[\s(])\*([^*\n][^*\n]*?)\*(?=($|[\s).,!?:;]))/g, "$1<em>$2</em>");
    text = text.replace(/(^|[\s(])_([^_\n][^_\n]*?)_(?=($|[\s).,!?:;]))/g, "$1<em>$2</em>");

    return text
        .replace(new RegExp(`${MD_TOKEN_MARKER}(\\d+)${MD_TOKEN_MARKER}`, "g"), (_match, index) => tokens[Number(index)] || "")
        // 结算后仍残留的占位符（切错的文本里落单的标记）不能交给浏览器：私有区没有
        // 字形，只会显示成方块。正文本来就不该出现这个字符，清掉不会伤到正常文本。
        .split(MD_TOKEN_MARKER).join("");
}

function isMarkdownTableSeparator(line) {
    return /^\s*\|?(?:\s*:?-{3,}:?\s*\|)+(?:\s*:?-{3,}:?\s*)?\|?\s*$/.test(line);
}

function splitMarkdownTableCells(line) {
    let row = String(line || "").trim();
    if (row.startsWith("|")) row = row.slice(1);
    if (row.endsWith("|")) row = row.slice(0, -1);
    return row.split("|").map((cell) => cell.trim());
}

function isMarkdownBlockStart(lines, index) {
    const line = String(lines[index] || "");
    if (!line.trim()) return false;
    if (/^```/.test(line)) return true;
    if (/^ {0,3}(#{1,6})\s+/.test(line)) return true;
    if (/^ {0,3}([-*_]\s*){3,}$/.test(line)) return true;
    if (/^ {0,3}> ?/.test(line)) return true;
    if (/^\s*[-*+]\s+/.test(line)) return true;
    if (/^\s*\d+\.\s+/.test(line)) return true;
    if (line.includes("|") && lines[index + 1] && isMarkdownTableSeparator(lines[index + 1])) return true;
    return false;
}

const MD_ORDERED_ITEM = /^\s*\d+\.\s+(.*)$/;
const MD_BULLET_ITEM = /^\s*[-*+]\s+(.*)$/;

// 列表按「连续条目行」成段：条目之间夹空行或正文段落时列表就地结束，段落自己成段。
// 不再替模型合并跨段列表——合并会把模型插进来的小节标题当成上一条的正文（2026-12-10 已删）。
// 编号也不替它重排：模型写几号就发 <ol start>，写 1. 就如实显示 1.。
function _markdownListBlock(tag, items, start = 1) {
    const markup = items.map((item) => `<li>${renderInlineMarkdown(item)}</li>`).join("");
    const startAttr = tag === "ol" && Number(start) !== 1 ? ` start="${Number(start)}"` : "";
    return `<${tag}${startAttr}>${markup}</${tag}>`;
}

function renderMarkdownBlocks(value) {
    const text = String(value ?? "").replace(/\r\n?/g, "\n");
    const lines = text.split("\n");
    const blocks = [];

    for (let index = 0; index < lines.length;) {
        const line = String(lines[index] || "");
        if (!line.trim()) {
            index += 1;
            continue;
        }

        const fenceMatch = line.match(/^```([\w-]+)?\s*$/);
        if (fenceMatch) {
            const codeLines = [];
            const lang = String(fenceMatch[1] || "").trim();
            index += 1;
            while (index < lines.length && !/^```/.test(lines[index])) {
                codeLines.push(lines[index]);
                index += 1;
            }
            if (index < lines.length && /^```/.test(lines[index])) index += 1;
            const langClass = lang ? ` class="language-${esc(lang)}"` : "";
            blocks.push(`<pre><code${langClass}>${esc(codeLines.join("\n"))}</code></pre>`);
            continue;
        }

        const headingMatch = line.match(/^ {0,3}(#{1,6})\s+(.*)$/);
        if (headingMatch) {
            const level = headingMatch[1].length;
            blocks.push(`<h${level}>${renderInlineMarkdown(headingMatch[2])}</h${level}>`);
            index += 1;
            continue;
        }

        if (/^ {0,3}([-*_]\s*){3,}$/.test(line)) {
            blocks.push("<hr>");
            index += 1;
            continue;
        }

        if (line.includes("|") && lines[index + 1] && isMarkdownTableSeparator(lines[index + 1])) {
            const headerCells = splitMarkdownTableCells(line);
            const bodyRows = [];
            index += 2;
            while (index < lines.length && String(lines[index] || "").trim().includes("|")) {
                bodyRows.push(splitMarkdownTableCells(lines[index]));
                index += 1;
            }
            const headerHtml = headerCells.map((cell) => `<th>${renderInlineMarkdown(cell)}</th>`).join("");
            const bodyHtml = bodyRows.map((cells) => `<tr>${cells.map((cell) => `<td>${renderInlineMarkdown(cell)}</td>`).join("")}</tr>`).join("");
            blocks.push(`<table><thead><tr>${headerHtml}</tr></thead>${bodyHtml ? `<tbody>${bodyHtml}</tbody>` : ""}</table>`);
            continue;
        }

        if (/^ {0,3}> ?/.test(line)) {
            const quoteLines = [];
            while (index < lines.length) {
                const current = String(lines[index] || "");
                if (!current.trim()) {
                    quoteLines.push("");
                    index += 1;
                    continue;
                }
                if (!/^ {0,3}> ?/.test(current)) break;
                quoteLines.push(current.replace(/^ {0,3}> ?/, ""));
                index += 1;
            }
            // 引用块只做排版，不再挂块级复制按钮：整条消息的复制按钮已经覆盖这个需求，
            // 块内悬浮按钮会压住正文，点选引用文字时也容易误触。
            blocks.push(`<blockquote>${renderMarkdownBlocks(quoteLines.join("\n")).join("")}</blockquote>`);
            continue;
        }

        if (MD_ORDERED_ITEM.test(line)) {
            const startNumber = Number((String(line).match(/^\s*(\d+)\.\s+/) || [])[1] || 1);
            const items = [];
            while (index < lines.length && MD_ORDERED_ITEM.test(String(lines[index] || ""))) {
                items.push(String(lines[index]).match(MD_ORDERED_ITEM)[1]);
                index += 1;
            }
            blocks.push(_markdownListBlock("ol", items, startNumber));
            continue;
        }

        if (MD_BULLET_ITEM.test(line)) {
            const items = [];
            while (index < lines.length && MD_BULLET_ITEM.test(String(lines[index] || ""))) {
                items.push(String(lines[index]).match(MD_BULLET_ITEM)[1]);
                index += 1;
            }
            blocks.push(_markdownListBlock("ul", items));
            continue;
        }

        const paragraphLines = [];
        while (index < lines.length) {
            const current = String(lines[index] || "");
            if (!current.trim()) break;
            if (paragraphLines.length && isMarkdownBlockStart(lines, index)) break;
            paragraphLines.push(current.trimEnd());
            index += 1;
        }
        blocks.push(`<p>${renderInlineMarkdown(paragraphLines.join("\n")).replace(/\n/g, "<br>")}</p>`);
    }

    return blocks;
}

function renderMarkdown(value) {
    const blocks = renderMarkdownBlocks(value);
    return blocks.length ? blocks.join("") : "<p>Done.</p>";
}

function hint(text, err = false) {
    U.modelHint.textContent = text;
    U.modelHint.style.color = err ? "var(--danger, #ff6b6b)" : "";
}

function formatFileSize(value) {
    const size = Number(value || 0);
    if (!Number.isFinite(size) || size <= 0) return "";
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function hasRenderableText(value) {
    return String(value || "").trim().length > 0;
}

function normalizeUploadList(items = []) {
    return Array.isArray(items) ? items.filter((item) => item && typeof item === "object" && item.path) : [];
}

function summarizeUploads(items = []) {
    const uploads = normalizeUploadList(items);
    if (!uploads.length) return "已附加附件";
    const imageCount = uploads.filter((item) => String(item.kind || "") === "image").length;
    const audioCount = uploads.filter((item) => String(item.kind || "") === "audio").length;
    const fileCount = uploads.length - imageCount - audioCount;
    const parts = [];
    if (audioCount) parts.push(`${audioCount} 段语音`);
    if (imageCount) parts.push(`${imageCount} 张图片`);
    if (fileCount) parts.push(`${fileCount} 个文件`);
    return parts.length ? `已附加 ${parts.join("，")}` : "已附加附件";
}

function ceoAttachmentHref(item = {}, sessionId = activeSessionId()) {
    const explicitUrl = String(item?.url || "").trim();
    if (explicitUrl) return explicitUrl;
    const path = String(item?.path || "").trim();
    if (!path) return "";
    const params = new URLSearchParams({
        session_id: String(sessionId || activeSessionId() || "").trim(),
        path,
    });
    return `/api/ceo/uploads/file?${params.toString()}`;
}

function renderStructuredChatAttachmentCard(item = {}, { sessionId = activeSessionId() } = {}) {
    const href = ceoAttachmentHref(item, sessionId);
    const safeHref = esc(href || "#");
    const label = esc(String(item.name || item.path || "attachment"));
    const size = esc(formatFileSize(item.size));
    if (String(item.kind || "").trim() === "image") {
        // 缩略图完整显示，不再在下面挂文件名/大小：文件名只留在可访问名与悬停提示里。
        return `
            <a class="chat-attachment-link chat-attachment-image" role="listitem" href="${safeHref}" data-media-open="image" data-media-name="${label}" title="${label}">
                <img class="chat-attachment-thumb" src="${safeHref}" alt="${label}" title="${label}" loading="lazy">
            </a>
        `;
    }
    const kindIcon = typeof ceoUploadIconName === "function" ? ceoUploadIconName(item) : "file";
    return `
        <a class="chat-attachment-link chat-attachment-file" role="listitem" href="${safeHref}" data-media-open="auto" data-media-name="${label}">
            <span class="chat-attachment-kind" aria-hidden="true"><i data-lucide="${kindIcon}"></i></span>
            <span class="chat-attachment-meta">
                <span class="chat-attachment-name">${label}</span>
                <span class="chat-attachment-size">${size}</span>
            </span>
        </a>
    `;
}

function renderStructuredChatAttachments(items = [], { sessionId = activeSessionId() } = {}) {
    const uploads = normalizeUploadList(items).filter((item) => String(item.kind || "") !== "audio");
    if (!uploads.length) return "";
    return `
        <div class="chat-attachment-stack" role="list">
            ${uploads.map((item) => renderStructuredChatAttachmentCard(item, { sessionId })).join("")}
        </div>
    `;
}

function pickVoiceClip(items = []) {
    return normalizeUploadList(items).find((item) => String(item.kind || "") === "audio") || null;
}

// 语音转写的标记必须留在持久文本里给模型看（前门那条规则靠它触发），但不画在气泡上：
// 气泡改成一枚语音条，识别文字收到「转文字」后面。
function stripVoiceTranscriptMarkers(text) {
    const kept = [];
    let hasVoice = false;
    for (const line of String(text || "").split("\n")) {
        const lead = line.slice(0, line.length - line.trimStart().length);
        const body = line.trimStart();
        if (body.startsWith(VOICE_AUTO_SEND_PREFIX)) {
            hasVoice = true;
            const rest = body.slice(VOICE_AUTO_SEND_PREFIX.length).trim();
            if (rest) kept.push(`${lead}${rest}`);
            continue;
        }
        kept.push(line);
    }
    return { text: kept.join("\n").trim(), hasVoice };
}

function buildCeoVoiceBubbleMarkup(clip, transcript) {
    const src = String(clip.url || ceoAttachmentHref(clip) || "");
    const seconds = formatVoiceDuration("");
    return `
        <div class="msg-voice-bubble" role="group" aria-label="语音消息">
            <button type="button" class="msg-voice-play" data-ceo-voice-play aria-label="播放语音" aria-pressed="false">
                <i data-lucide="play"></i>
            </button>
            <span class="msg-voice-duration" data-ceo-voice-duration>${esc(seconds)}</span>
            ${transcript ? `<button type="button" class="msg-voice-transcript-toggle" data-ceo-voice-toggle aria-expanded="false" aria-label="转文字" title="转文字">T</button>` : ""}
            <audio class="msg-voice-audio" src="${esc(src)}" preload="metadata" data-ceo-voice-audio></audio>
        </div>
        ${transcript ? `<div class="msg-voice-transcript" data-ceo-voice-transcript hidden>${esc(transcript)}</div>` : ""}
    `;
}

function formatVoiceDuration(seconds) {
    const total = Number(seconds);
    if (!Number.isFinite(total) || total <= 0) return "--";
    const whole = Math.round(total);
    return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

function wireCeoVoiceBubble(host) {
    host.querySelectorAll?.("audio[data-ceo-voice-audio]").forEach((audio) => {
        if (audio.dataset.ceoVoiceWired === "1") return;
        audio.dataset.ceoVoiceWired = "1";
        const bubble = audio.closest?.(".msg-voice-bubble");
        const label = bubble?.querySelector?.("[data-ceo-voice-duration]");
        const button = bubble?.querySelector?.("[data-ceo-voice-play]");
        const setIcon = (name) => {
            if (!button) return;
            button.innerHTML = `<i data-lucide="${name}"></i>`;
            icons();
        };
        // 秒数以浏览器解出的真实时长为准：识别链路给的秒数与解码长度可能差零点几秒，
        // 回放气泡上写一个和音频对不上的数字比不写更糟。
        audio.addEventListener("loadedmetadata", () => {
            if (label) label.textContent = formatVoiceDuration(audio.duration);
        });
        audio.addEventListener("play", () => {
            if (button) button.setAttribute("aria-pressed", "true");
            setIcon("pause");
        });
        audio.addEventListener("pause", () => {
            if (button) button.setAttribute("aria-pressed", "false");
            setIcon("play");
        });
        audio.addEventListener("ended", () => {
            if (button) button.setAttribute("aria-pressed", "false");
            setIcon("play");
        });
        audio.addEventListener("error", () => {
            if (label) label.textContent = "无法播放";
        });
    });
}

function handleCeoVoiceBubbleClick(event) {
    const play = event.target?.closest?.("[data-ceo-voice-play]");
    if (play) {
        const audio = play.parentElement?.querySelector?.("audio[data-ceo-voice-audio]");
        if (!audio) return;
        if (audio.paused) {
            void audio.play();
        } else {
            audio.pause();
        }
        return;
    }
    const toggle = event.target?.closest?.("[data-ceo-voice-toggle]");
    if (!toggle) return;
    // T 在语音条里面，转写块在语音条下面，两者只在消息栈这一层相遇；
    // 一条消息只画一颗语音气泡，所以栈里那一个转写块就是它自己的。
    const panel = toggle.closest?.(".message-stack")?.querySelector?.("[data-ceo-voice-transcript]");
    if (!panel) return;
    panel.hidden = !panel.hidden;
    toggle.setAttribute("aria-expanded", panel.hidden ? "false" : "true");
}

function addCeoUserMessage(text = "", { attachments = [], scrollMode = "preserve", sessionId = activeSessionId(), timestamp = "", turnId = "", canEditFork = false, senderLabel = "", senderId = "", key = "" } = {}) {
    return addMsg(String(text || ""), "user", { attachments, scrollMode, sessionId, timestamp, turnId, canEditFork, senderLabel, senderId, key });
}

// 用户气泡的幂等键：同一 turn 的同一位置、或同一时间戳的同一段正文，只该画一次。
// 快照恢复、promote、增量补渲染都按它去重；正文摘要进 key，避免同 turn 多条消息串位。
function ceoUserMessageKey(sessionId, message = {}, index = 0) {
    const key = String(sessionId || "").trim();
    const turnId = String(message?.turn_id || "").trim();
    const stamp = String(message?.timestamp || "").trim();
    const content = String(message?.content || "").trim();
    const digest = content.length <= 48 ? content : `${content.slice(0, 40)}:${content.length}`;
    const anchor = turnId || stamp || "unknown";
    return `user:${key}:${anchor}:${index}:${digest}`;
}

// 气泡复制按钮:与元信息同行,点击这条消息才显形,按下后复制气泡里已渲染的可见文本。
// 轨道回合与 addMsg 气泡共用同一份标记,位置由 CSS 按角色分角。
function buildCeoBubbleCopyMarkup(label = "复制内容") {
    const safeLabel = esc(label);
    return `<button type="button" class="msg-copy-btn" data-ceo-copy="1" title="${safeLabel}" aria-label="${safeLabel}"><i data-lucide="copy"></i></button>`;
}

// 路径链接：能打开就直接弹窗查看（本地只读文件通道），打不开再回退成复制路径。
async function openCeoPathLink(target) {
    const href = String(target?.getAttribute?.("href") || target?.dataset?.pathHref || "").trim();
    const pathText = String(target?.dataset?.pathCopy || "").trim();
    if (!href || href === "#") {
        await copyCeoPathText(target);
        return false;
    }
    let reachable = false;
    try {
        const response = await fetch(href, { credentials: "same-origin" });
        reachable = !!response.ok;
        if (reachable) {
            // 只探测可达性，正文交给查看器按需再取。
            response.body?.cancel?.();
        }
    } catch (error) {
        reachable = false;
    }
    if (!reachable) {
        await copyCeoPathText(target);
        return false;
    }
    const name = pathText.split(/[\\/]/).pop() || pathText;
    if (typeof openMediaAnchor === "function") {
        const readNumber = (value) => {
            const number = Number(value);
            return Number.isFinite(number) && number > 0 ? Math.floor(number) : 0;
        };
        const highlight = {
            startLine: readNumber(target?.dataset?.readStartLine),
            endLine: readNumber(target?.dataset?.readEndLine),
            startChar: readNumber(target?.dataset?.readStartChar),
            endChar: readNumber(target?.dataset?.readEndChar),
        };
        const hasHighlight = Object.values(highlight).some((value) => value > 0);
        openMediaAnchor({
            url: href,
            name,
            kind: "auto",
            title: pathText,
            ...(hasHighlight ? { highlight } : {}),
        });
        return true;
    }
    window.open(href, "_blank", "noopener");
    return true;
}

// 正文里的文件路径：点击把路径抄到剪贴板，不跳转（本地路径没有可打开的 URL）。
async function copyCeoPathText(target) {
    const text = String(target?.dataset?.pathCopy || "").trim();
    if (!text) return false;
    let copied = false;
    try {
        copied = await copyTextToClipboard(text);
    } catch (error) {
        void error;
    }
    showToast({
        title: copied ? "已复制路径" : "复制失败",
        text: copied ? "文件路径已复制到剪贴板。" : "请手动选中路径后复制。",
        kind: copied ? "success" : "error",
    });
    return copied;
}

function buildCeoUserMessageEditMarkup({ turnId = "", canEditFork = false, sessionId = "" } = {}) {
    // 用户气泡的编辑重发：不单独成行，落在元信息行最右（时间在它左边），常驻显示。
    // can_edit_fork 要求会话没有活的执行体（它要改源转录），另有 web: 前缀 + 非只读
    // + feed 级 .ceo-turn-active 隐藏按钮三重防御。Fork 不在这里：那颗在回复行。
    const key = String(turnId || "").trim();
    if (!key || canEditFork !== true) return "";
    if (!String(sessionId || "").trim().startsWith("web:")) return "";
    if (typeof activeSessionIsReadonly === "function" && activeSessionIsReadonly()) return "";
    const safeTurn = esc(key);
    return `<button type="button" class="msg-action-btn msg-action-edit" data-ceo-edit-resend="${safeTurn}" title="编辑重发：发送后该消息及其后所有内容将被清空" aria-label="编辑重发"><i data-lucide="pencil"></i><span>编辑</span></button>`;
}

function buildCeoAssistantForkMarkup({ turnId = "", canForkReply = false, sessionId = "" } = {}) {
    // 模型回复的 Fork 按钮：与 token 用量同行，落在用量文字左边（它自己常驻，
    // 同行那些信息要点开消息才显示）。服务端只有一个切点——这条回复之后：复制
    // "这条回复及之前"的内容，尾部回复同样有按钮，不必等下一条提问发出来。
    const key = String(turnId || "").trim();
    if (canForkReply !== true || !key) return "";
    if (!String(sessionId || "").trim().startsWith("web:")) return "";
    if (typeof activeSessionIsReadonly === "function" && activeSessionIsReadonly()) return "";
    const safeTurn = esc(key);
    return `<button type="button" class="msg-action-btn msg-action-fork" data-ceo-fork="${safeTurn}" title="Fork：把这条回复及之前的内容复制成新会话，从它后面继续问" aria-label="Fork 会话"><i data-lucide="git-fork"></i><span>Fork</span></button>`;
}

function renderCeoAssistantForkAction(turn, { turnId = "", canForkReply = false, sessionId = "" } = {}) {
    // 轨道回合的元信息行是静态装配的（createPendingCeoTurn），这里按权威 flag 把
    // Fork 插到 .ceo-turn-usage 左边（或摘掉）；行本身常驻，用量文字的点开显隐在 CSS。
    const metaEl = turn?.el?.querySelector?.(".ceo-turn-meta");
    if (!metaEl || typeof metaEl.querySelector !== "function") return;
    const existing = metaEl.querySelector(".msg-action-fork");
    if (existing?.remove) existing.remove();
    const markup = buildCeoAssistantForkMarkup({ turnId, canForkReply, sessionId });
    if (!markup) return;
    const holder = document.createElement("div");
    holder.innerHTML = markup;
    const buttonEl = (holder.children && holder.children[0]) || null;
    if (!buttonEl) return;
    const usageEl = metaEl.querySelector(".ceo-turn-usage");
    if (usageEl && typeof metaEl.insertBefore === "function") metaEl.insertBefore(buttonEl, usageEl);
    else if (typeof metaEl.appendChild === "function") metaEl.appendChild(buttonEl);
}

function syncCeoInputHeight() {
    if (!U.ceoInput) return;
    // 拖出来的高度是用户的显式意图：不再按内容重排，内容超出时靠 overflow-y 滚动。
    if (S.ceoInputManualHeight) return;
    // 支持 field-sizing 的浏览器由 CSS 按内容增高、min/max-height 封顶；inline height 会覆盖它。
    if (typeof CSS !== "undefined" && CSS.supports("field-sizing", "content")) return;
    U.ceoInput.style.height = "auto";
    U.ceoInput.style.height = `${Math.min(U.ceoInput.scrollHeight, 200)}px`;
}

function beginCeoInputResize(event) {
    if (!U.ceoInput || event.button !== 0) return;
    event.preventDefault();
    const handle = event.currentTarget;
    const startY = event.clientY;
    const startHeight = U.ceoInput.getBoundingClientRect().height;
    const floor = Math.round(parseFloat(getComputedStyle(U.ceoInput).minHeight)) || 0;
    // 聊天列高度是唯一合理的上限：输入框最多吃掉六成，消息流不能被顶没。
    const wrapper = U.ceoInput.closest(".chat-wrapper");
    const ceiling = Math.floor((wrapper?.clientHeight || 0) * 0.6);
    handle.classList.add("is-resizing");
    const onMove = (moveEvent) => {
        const desired = startHeight + (startY - moveEvent.clientY);
        const height = Math.round(Math.min(Math.max(desired, floor), ceiling));
        S.ceoInputManualHeight = height;
        // 输入框带 CSS max-height，不抬起来刚写进去的高度就会被裁回原样。
        U.ceoInput.style.maxHeight = "none";
        U.ceoInput.style.height = `${height}px`;
    };
    const stop = () => {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", stop);
        handle.classList.remove("is-resizing");
    };
    // 把手只有 8px 高，鼠标一出发就会离开它；监听挂在 window 上才接得住后续事件。
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", stop);
}

// 输入区悬浮后不占布局，消息流得按它的实测高度留底部空间，否则最后几条永远压在
// 框底下。拖高、排队条、附件条都会改变这个高度，所以观察尺寸而不是在每条路径上补写。
// 队列每帧重画，展开态因此只能存在这里；DOM 上的开合下一次 render 就没了。
const ceoFollowUpExpandedIds = new Set();
// 实测"这一条一行放得下"的条目：放得下就没有可展开的东西，那颗三角也不该占位。
const ceoFollowUpSingleLineIds = new Set();
// 已被某个回合接走的补充消息 turn_id。镜像那一半只由 ceo.state 整表替换来摘，而"接走"
// 这一刻不在那条广播里；不记这份账，一条迟到的旧 state 帧会把已经画成气泡的补充消息
// 重新当"待发送"画一遍（实测双画 5.8 秒）。
const ceoTakenFollowUpTurnIds = new Map();

// 溢出要量出来，CSS 判不出"这一行放得不下"。宽度为 0（面板没显示、还没排版）时
// 不下结论：宁可留着那颗三角，也不能把唯一的展开入口藏掉。

// 输入区可拖宽窄、侧栏可折叠，放得下与否因此会变；观察队列容器而不是在每条改宽路径上补写。
// 服务端队列条目的 id 由 normalizeCeoServerQueuedFollowUpList 生成：server:<turn_id>。
// 一个判据、两处落点（在飞帧与收尾帧）：帧里带来的用户消息 turn_id 与镜像条目同号，
// 就说明这条补充已经被某个回合接走——候选条从此不再画它。
// 编辑与删除走同一条退场：服务端队列里的条目必须先删那边（否则下一帧原样画回来），
// 两者的差别只在正文还不还给输入框。
// 暂停入口的可见性判据：这条会话此刻是否还「不在稳定态」。
// 只认权威事实，不认某一次帧有没有带上下文——S.ceoTurnActive 是逐帧被赋值的一个
// 布尔量，心跳帧、内部轮收尾、缓存重建都会把它抹成 false，于是暂停按钮在回合仍在
// 跑的时候一闪一闪（按不下去）。反过来，报错停下的会话没有任何东西会把那个布尔量
// 置回 false，按钮就永久挂在屏幕上。所以这里每次现算：服务端状态、在飞快照、目录里
// 的运行标记、压缩在途、待审批中断，任一为真就是非稳定态。
function activeCeoSessionIsNonStable() {
    const sessionId = activeSessionId();
    if (!sessionId) return false;
    // 目录里的 is_running 是服务端会话目录的读数（含心跳内部轮），但它会滞后：
    // 只当作「在跑」的正向证据，不当否定证据。
    if (activeSessionItem()?.is_running === true) return true;
    const entry = getCeoSessionSnapshotCache(sessionId);
    const inflight = normalizeCeoSnapshotInflight(entry?.inflight_turn);
    const inflightStatus = String(inflight?.status || "").trim().toLowerCase();
    if (inflightStatus === "running" || inflightStatus === "in_progress" || inflightStatus === "active") return true;
    // 等审批是「回合没结束」的另一种形态：`is_running` 已经是 false，但这一轮还没走完，
    // 必须留着暂停入口（此时按下去走的是中断/放弃那条路）。
    if (ceoApprovalInterruptsFromSnapshotEntry(entry).length) return true;
    if (typeof ceoSessionHasActiveApprovalBlockingState === "function"
        && ceoSessionHasActiveApprovalBlockingState(sessionId)) return true;
    // 压缩在途同样是「没停稳」：回合外的压缩 is_running 为假，但那段时间里新消息
    // 会被挡住，用户需要一个可见的暂停入口。
    if (!!activeCeoSessionCompressionState()) return true;
    // 本地已经建了回合元素、还在等第一段内容：这一条是上面那些读数全都滞后时的兜底
    // （刚发出消息、服务端还没回第一帧）。只认仍挂着加载态的回合——已经流式出正文的
    // 回合有服务端帧撑着，而一个「未定稿但早已有内容」的回合如果永远等不到 final
    // （内部轮），拿它当判据会让暂停按钮重新变成永久挂着。
    return S.ceoPendingTurns.some((turn) => {
        if (!turn || turn.finalized) return false;
        return !!turn.textEl?.classList?.contains?.("assistant-text-loading");
    });
}

// 这条会话此刻还有没有「没走完的一轮」：插话按钮与待发送条目的可用性都按它判。
// 比 S.ceoTurnActive 稳：那个布尔量逐帧被赋值，切会话会被 resetCeoSessionState 清掉，
// 缓存恢复路径（patchCeoInflightTurn）又不把它置回；这里每次现算在飞快照与目录读数，
// 切回正在跑的会话也能立刻拿到 true。
function ceoSessionHasLiveTurn(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    if (ceoRunningInflightTurnForSession(key)) return true;
    // 等审批/暂停也是「这一轮还没结束」：插话要能排在这轮之后。
    const entry = getCeoSessionSnapshotCache(key);
    const inflight = normalizeCeoSnapshotInflight(entry?.inflight_turn);
    const status = String(inflight?.status || "").trim().toLowerCase();
    if (status === "paused") return true;
    if (key !== activeSessionId()) return false;
    return !!S.ceoTurnActive || activeCeoSessionIsNonStable();
}

// 暂停入口能不能按：本地回合未收尾（含派发闸门认的"还有未了结的活"）或权威读数说
// 会话没停稳，两者取并——任一为真都必须能按下去。这里不写回 S.ceoTurnActive：那个
// 布尔量还兼着"草稿入队还是直发"的判据，见 applyCeoState 的注释。
function ceoSessionPauseAvailable() {
    return !!S.ceoTurnActive || activeCeoSessionIsNonStable();
}

// 中途输入的第二个发送档：插话。只在「这一轮确实还在跑 + 输入区有东西」时出现。
// 它不替代主发送按钮的默认语义（本轮结束后发），只是把 after_turn 显式翻成 false：
// 当前轮在下一个工具批次结束时收尾，这条作为下一轮的第一句发出。
function syncCeoInterjectButton() {
    if (!U.ceoInterject) return;
    const text = String(U.ceoInput?.value || "").trim();
    const hasPayload = !!text || normalizeUploadList(S.ceoUploads).length > 0;
    const visible = !!activeSessionId()
        && activeSessionCanMessage()
        && hasPayload
        && !S.ceoEditResend
        && !S.ceoUploadBusy
        && !S.ceoPauseBusy
        && !S.ceoSessionBusy
        && !S.ceoSessionCatalogBusy
        && ceoSessionHasLiveTurn(activeSessionId());
    U.ceoInterject.hidden = !visible;
    U.ceoInterject.disabled = !visible;
}

function syncCeoPrimaryButton() {
    syncCeoFeedTurnActiveClass();
    syncCeoAttachButton();
    syncCeoInterjectButton();
    if (!U.ceoSend) return;
    const pauseAvailable = ceoSessionPauseAvailable();
    if (!activeSessionCanMessage()) {
        if (pauseAvailable) {
            // 归档渠道会话禁止发送，但运行中的回合必须能暂停：只读早期返回
            // 曾把唯一的暂停入口也禁掉，导致渠道回合无法在网页暂停。
            const label = S.ceoPauseBusy ? "暂停中" : "暂停";
            U.ceoSend.innerHTML = `<i data-lucide="pause"></i> ${label}`;
            U.ceoSend.disabled = !!S.ceoPauseBusy;
            U.ceoSend.setAttribute("aria-label", "暂停当前渠道会话回合");
        } else {
            U.ceoSend.innerHTML = '<i data-lucide="eye"></i> 渠道会话只读';
            U.ceoSend.disabled = true;
            U.ceoSend.setAttribute("aria-label", "渠道会话只读");
        }
        icons();
        return;
    }
    const composerText = String(U.ceoInput?.value || "").trim();
    const hasComposerPayload = !!composerText || normalizeUploadList(S.ceoUploads).length > 0;
    const editLocked = !!S.ceoEditResend;
    const isPause = pauseAvailable && !hasComposerPayload;
    const label = S.ceoPauseBusy ? "暂停中" : isPause ? "暂停" : "发送";
    const icon = isPause ? "pause" : "send";
    U.ceoSend.innerHTML = `<i data-lucide="${icon}"></i> ${label}`;
    U.ceoSend.disabled = (
        !!S.ceoUploadBusy
        || !!S.ceoPauseBusy
        || !!S.ceoSessionBusy
        || !!S.ceoSessionCatalogBusy
        || (!activeSessionId() && !S.ceoDraftSession)
        || (!pauseAvailable && !hasComposerPayload)
        || editLocked
    );
    if (editLocked) U.ceoSend.setAttribute("title", "正在编辑上方历史消息，先发送或取消");
    else if (U.ceoSend.getAttribute?.("title") === "正在编辑上方历史消息，先发送或取消") U.ceoSend.removeAttribute("title");
    U.ceoSend.setAttribute("aria-label", isPause ? "暂停当前 Leader 会话" : "发送消息");
    icons();
}

// 被暂停掐掉的工具永远进不了账本（账本只在工具周期收尾才写 tools[]）：按账本形状挂成
// 一条尾部 turn，重建出来的就是暂停图标 + 「已暂停」输出，而不是直接消失。
function appendCeoPausedToolsTurn(turns = [], turnId = "", tools = []) {
    const list = Array.isArray(turns) ? turns.slice() : [];
    const normalizedTools = (Array.isArray(tools) ? tools : []).filter(
        (item) => item && typeof item === "object" && String(item.tool_call_id || "").trim(),
    );
    if (!normalizedTools.length) return list;
    const lastSeq = list.reduce((max, item) => {
        const seq = Number.parseInt(String(item?.seq ?? ""), 10);
        return Number.isFinite(seq) && seq > max ? seq : max;
    }, 0);
    list.push({
        seq: lastSeq + 1,
        turn_id: String(turnId || "").trim(),
        text: "",
        status: "paused",
        tools: normalizedTools,
    });
    return list;
}

// 手动暂停确认后，同一 turn 的流式帧往往还在路上：取消任务不会立刻掐断已经发出的
// 流，reasoning / reply delta 与 in-flight patch 会在 ack 之后才到。它们照常处理会把
// 已收尾的回合重新建回 live 回合，并把 finalize 清掉的 inflight 写回 running，编辑门
// 于是永远判「回合进行中」。这里按会话 + turn_id 记一份暂停账，三个流式入口见到账内
// id 直接丢弃；服务端 resume 确认时清账，续跑的头几帧才不会被误丢。
function ceoPausedTurnIdStore(sessionId, { create = false } = {}) {
    const key = String(sessionId || "").trim();
    if (!key) return null;
    const store = S.ceoPausedTurnIds && typeof S.ceoPausedTurnIds === "object"
        ? S.ceoPausedTurnIds
        : (create ? (S.ceoPausedTurnIds = {}) : {});
    const existing = store[key];
    if (existing && typeof existing === "object") return existing;
    if (!create) return null;
    const next = {};
    store[key] = next;
    return next;
}

function noteCeoPausedTurnId(sessionId, turnId) {
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    if (!normalizedTurnId) return false;
    const bucket = ceoPausedTurnIdStore(sessionId, { create: true });
    if (!bucket) return false;
    bucket[normalizedTurnId] = true;
    return true;
}

function isCeoPausedTurnId(sessionId, turnId) {
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    if (!normalizedTurnId) return false;
    const bucket = ceoPausedTurnIdStore(sessionId);
    return !!bucket && bucket[normalizedTurnId] === true;
}

function clearCeoPausedTurnIds(sessionId, turnId = "") {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    const bucket = ceoPausedTurnIdStore(key);
    if (!bucket) return false;
    if (normalizedTurnId) {
        if (bucket[normalizedTurnId] !== true) return false;
        delete bucket[normalizedTurnId];
    } else {
        delete S.ceoPausedTurnIds[key];
        return true;
    }
    if (!Object.keys(bucket).length) delete S.ceoPausedTurnIds[key];
    return true;
}

function finalizePausedCeoTurn(text = "已暂停", { source = null, landTranscriptRows = false, turnId = "", pausedTools = [], userMessages = [] } = {}) {
    const hasExplicitSource = source !== null && source !== undefined && String(source || "").trim();
    const normalizedSource = hasExplicitSource ? normalizeCeoTurnSource(source) : null;
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    // 确认帧带下来的用户行：残留闸门把缓存 inflight 清掉之后，补行只能靠这一份。
    // 这一路只承载本轮的用户行，条目没带 role 时按 user 认。
    const ackUserMessages = normalizeCeoSnapshotUserMessages(
        (Array.isArray(userMessages) ? userMessages : [])
            .filter((item) => item && typeof item === "object")
            .map((item) => ({ role: "user", ...item }))
    );
    const turn = pullActiveCeoTurn(normalizedSource, normalizedTurnId);
    const pausedRailTurns = appendCeoPausedToolsTurn(
        Array.isArray(turn?.turns) ? turn.turns : [],
        normalizedTurnId,
        pausedTools,
    );
    // live 元素可能已经不在（心跳内部轮、或这一跳在别处被摘掉），但那不代表这一回合
    // 没发生过。收尾的两半——气泡就地定稿、缓存补转录行——必须各自独立：早退一次，
    // 随后补发的门槛帧会按缓存整页重建，把这一回合的用户行、回复行和分组卡一起抹掉，
    // 用户只能刷新才重新看见。
    if (turn?.textEl && turn?.flowEl) {
        mutateCeoFeed(() => {
            turn.finalized = true;
            turn.liveStreamText = "";
            renderCeoLiveStreamTextIntoTurn(turn);
            turn.textEl.textContent = String(text || "已暂停");
            turn.textEl.classList.remove("pending");
            if (pausedRailTurns.length) {
                // 暂停收尾与正常 finalize 同一条交接顺序：账本就位、收养同一节点、清残留。
                turn.liveToolBatchOpen = false;
                turn.liveToolBatchStepEl = null;
                renderCeoTurnsIntoTurn(turn, pausedRailTurns, { mode: "keyed" });
                clearCeoLiveToolSteps(turn);
                turn.flowEl.hidden = false;
                updateCeoTurnMeta(turn, "已暂停");
            } else if (turn.steps > 0) {
                turn.flowEl.hidden = false;
                updateCeoTurnMeta(turn, "已暂停");
            } else {
                turn.flowEl.hidden = true;
            }
            setCeoTurnUsageCollapsed(turn, true);
        }, { scrollMode: "preserve" });
    }
    const sessionId = activeSessionId();
    const landedRows = patchCeoSessionSnapshotCache(sessionId, (entry) => {
        const inflightTurn = normalizeCeoSnapshotInflight(entry?.inflight_turn);
        // 判空不能只看 inflight：暂停那一步之后残留闸门可能已经把它清掉，而这一帧自己
        // 带下来的用户行同样是一条该落地的转录行。两样都没有才是真的没东西可补。
        if (!inflightTurn && !ackUserMessages.length) return entry || {};
        const inflightSource = String(inflightTurn?.source || "").trim().toLowerCase();
        if (normalizedSource && inflightSource && normalizeCeoTurnSource(inflightSource) !== normalizedSource) {
            return entry || {};
        }
        if (!landTranscriptRows) {
            return {
                ...(entry || {}),
                inflight_turn: {
                    ...inflightTurn,
                    status: "paused",
                },
            };
        }
        // 手动暂停没有 ceo.reply.final，缓存里因此一行都没有，而补发的门槛帧只能给
        // 转录行打 flag ⇒ 刚暂停那条的编辑/Fork 按钮永远等不到，只能刷新。服务端这一轮
        // 已归档成转录行并清掉 inflight sidecar，这里按 finalizeCeoTurn 同一套构造补齐，
        // 让缓存形状与刷新后拿到的那份一致。
        // lane 的 user_message 不带 turn_id（normalizeCeoSnapshotInflight 只留 content/
        // timestamp），而门槛帧按 turn_id 匹配，所以行上的 turn_id 由本帧的回合 id 补上。
        const laneTurnId = normalizedTurnId || String(inflightTurn?.turn_id || "").trim();
        const laneUserMessages = (
            ackUserMessages.length
                ? ackUserMessages
                : normalizeCeoSnapshotUserMessages(
                    inflightTurn?.user_messages,
                    inflightTurn?.user_message
                )
        ).map((item) => (item.turn_id || !laneTurnId ? item : { ...item, turn_id: laneTurnId }));
        // 回合轨道优先取 live 回合自己渲染出的那份；live 元素已经不在时回退到在飞快照
        // 携带的 turns。少了这一步，暂停后重建出来的回复行没有轨道，工具组整段消失。
        const pausedTurns = appendCeoPausedToolsTurn(
            (Array.isArray(turn?.turns) && turn.turns.length)
                ? turn.turns
                : (Array.isArray(inflightTurn?.turns) ? inflightTurn.turns : []),
            laneTurnId,
            pausedTools,
        );
        const payload = buildFinalizedCeoTurnPayload(sessionId, {
            normalizedSource: normalizedSource || inflightSource,
            normalizedTurnId: laneTurnId,
            finalUserMessages: laneUserMessages,
            finalTurns: pausedTurns,
            text,
            meta: turn?.usage ? { usage: turn.usage } : {},
            completedAt: new Date().toISOString(),
            status: "paused",
        });
        return {
            ...(entry || {}),
            messages: payload.messages,
            inflight_turn: payload.inflight_turn,
        };
    });
    if (normalizedTurnId && turn?.el) {
        // 续跑轮复用同一个 turn_id（停机截断的那一半）：登记下来，接管时先摘掉这颗
        // 暂停气泡，而不是并排再画一条。历史行车道在渲染处已登记，这里覆盖直播暂停。
        S.ceoPausedArchiveTurns[normalizedTurnId] = turn;
    }
    return !!turn?.textEl || !!landedRows;
}

function isCeoApprovalPauseSourceLegacy(source = "") {
    return normalizeCeoTurnSource(source) === "approval";
}

function holdApprovalPausedCeoTurnLegacy(text = "", { source = "", turnId = "" } = {}) {
    const normalizedSource = normalizeCeoTurnSource(source || "approval");
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    const turn = ensureActiveCeoTurn({ source: normalizedSource, turnId: normalizedTurnId });
    if (!turn?.textEl || !turn.flowEl) return false;
    mutateCeoFeed(() => {
        renderCeoAssistantTextIntoTurn(turn, String(text || ""), { status: "paused" });
        turn.finalized = false;
        if (turn.steps > 0) {
            turn.flowEl.hidden = false;
        }
        updateCeoTurnMeta(turn, "绛夊緟瀹℃壒");
    }, { scrollMode: "preserve" });
    patchCeoSessionSnapshotCache(activeSessionId(), (entry) => {
        const inflightTurn = normalizeCeoSnapshotInflight(entry?.inflight_turn);
        if (!inflightTurn) return entry || {};
        const inflightSource = String(inflightTurn?.source || "").trim().toLowerCase();
        if (normalizedSource && inflightSource && normalizeCeoTurnSource(inflightSource) !== normalizedSource) {
            return entry || {};
        }
        return {
            ...(entry || {}),
            inflight_turn: {
                ...inflightTurn,
                status: "paused",
            },
        };
    });
    return true;
}

function applyCeoState(state = {}, meta = {}) {
    const status = String(state?.status || "").trim().toLowerCase();
    const source = String(meta?.source || state?.source || "").trim().toLowerCase();
    const turnId = String(meta?.turn_id || state?.turn_id || "").trim();
    const running = !!state?.is_running || status === "running";
    const paused = !!state?.paused || status === "paused";
    adoptCeoContextCompression(activeSessionId(), state?.compression);
    // 自动压缩不经过 adopt（没有手动任务），但每次 state 帧报告 running 时都要刷新
    // 缓存新鲜度，否则长压缩会被 TTL 误判成幽灵线。
    const stateCompression = normalizeCeoSnapshotCompression(state?.compression);
    if (String(stateCompression?.status || "").trim().toLowerCase() === "running") {
        mirrorCeoContextCompression(activeSessionId(), stateCompression);
    } else {
        // 终局也必须落在这条道上：回合内的自动压缩没有手动轮询状态道，缓存里那份
        // running 不清掉的话，下一次缓存写触发的 sync 会把线重新挂回 feed 尾部。
        clearCeoCachedRunningCompression(activeSessionId());
    }
    // 候选条以 runtime 的队列为真相：换标签页/重启后 sessionStorage 里没有的东西，
    // 也要在输入框上方看得见（它已经落在转录里，只是还没成回合）。
    if (adoptCeoServerQueuedFollowUpsFromState(state)) {
        // 镜像带着 turn_id 回来后，本地那份已经交出去的副本并进镜像；在飞条目如果在
        // turn_id 回来之前就被编辑/删除过，也在这里补撤服务端那一行。
        reconcileCeoQueuedFollowUpsWithServerMirror(activeSessionId());
        renderQueuedCeoFollowUps(activeSessionId());
    }
    const activeTurn = source || turnId ? getActiveCeoTurn(source, turnId) : getActiveCeoTurn();
    const hadTurnContext = !!activeTurn || !!S.ceoTurnActive;
    // 一帧 status 不为 running 不足以证明"这条会话没有回合在跑"：两个可见轮之间、
    // 服务端刚收下补充还没把 is_running 置起来时都会发这种帧，而本地那条还没等到 reply.final。
    // 这个标记是"草稿入待发送队列还是直接发出去"的唯一判据（sendCeoMessage 与
    // maybeDispatchQueuedCeoFollowUps 都只看它），它假一次，草稿就整批上线一次。
    // 所以只在帧里还留着未了结的活时维持 true；全空就是服务端自己说没事了，照常放行派发。
    const outstandingWork = (Array.isArray(state?.pending_tool_calls) ? state.pending_tool_calls.length : 0)
        + (Array.isArray(state?.pending_interrupts) ? state.pending_interrupts.length : 0)
        + (Array.isArray(state?.queued_follow_up_messages) ? state.queued_follow_up_messages.length : 0)
        + (String(state?.compression?.status || "").trim().toLowerCase() === "running" ? 1 : 0);
    S.ceoTurnActive = running || (!!activeTurn && activeTurn.finalized !== true && outstandingWork > 0);
    // 插话按钮跟着「这一轮还在不在」走：状态真变了才重画候选条。
    syncCeoFollowUpActionsForSession(activeSessionId());
    if (patchCeoSessionRuntimeState(activeSessionId(), running)) renderCeoSessions();
    if (!running) S.ceoPauseBusy = false;
    if (running) {
        if (activeTurn) {
            if (source) activeTurn.source = normalizeCeoTurnSource(source);
            if (turnId) activeTurn.turnId = turnId;
        } else if (hadTurnContext && (source || turnId)) {
            // Ignore stale running snapshots that arrive after the turn already finished.
            ensureActiveCeoTurn({ source, turnId });
        }
    }
    if (paused) {
        // 服务端明确这一轮已暂停：登记迟到帧账，ack 之后到达的 delta/patch 全部丢弃。
        noteCeoPausedTurnId(activeSessionId(), turnId);
        finalizePausedCeoTurn("已暂停", { source, turnId });
    }
    scheduleSyncCeoComposerUsageOutline();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    if (!running && !paused) {
        pruneRuntimeSentCeoFollowUps(activeSessionId());
        maybeDispatchQueuedCeoFollowUps();
    }
}

function handleCeoControlAck(payload = {}) {
    const action = String(payload?.action || "").trim().toLowerCase();
    if (action === "resume") {
        // 服务端确认续跑：把暂停账撤掉，否则续跑的头几帧会被当成迟到帧丢掉。
        clearCeoPausedTurnIds(activeSessionId());
        return;
    }
    if (action !== "pause") return;
    const source = String(payload?.source || "").trim().toLowerCase();
    const turnId = String(payload?.turn_id || "").trim();
    S.ceoPauseBusy = false;
    if (payload?.accepted === false) {
        syncCeoPrimaryButton();
        showToast({ title: "暂停失败", text: "当前没有可暂停的 Leader 回合。", kind: "error" });
        return;
    }
    S.ceoTurnActive = false;
    noteCeoPausedTurnId(activeSessionId(), turnId);
    if (patchCeoSessionRuntimeState(activeSessionId(), false)) renderCeoSessions();
    finalizePausedCeoTurn("已暂停", {
        source,
        turnId,
        landTranscriptRows: true,
        pausedTools: Array.isArray(payload?.paused_tools) ? payload.paused_tools : [],
        // 暂停后前端可能已经按残留闸门清掉在飞快照：这一轮的用户行只能靠确认帧补回来。
        userMessages: normalizeCeoSnapshotUserMessages(payload?.user_messages),
    });
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    pruneRuntimeSentCeoFollowUps(activeSessionId());
    maybeDispatchQueuedCeoFollowUps();
}

function handleCeoError(payload = {}) {
    const sessionId = activeSessionId();
    const representedUserMessages = normalizeCeoSnapshotUserMessages(payload?.user_messages);
    if (sessionId && representedUserMessages.length) {
        // 失败回合的用户消息已经进了请求上下文，不再重投。这里只退役「插话」提交的
        // 本地在飞副本；服务端镜像条由随后那帧空队列读数清掉，不在这里重复处理。
        consumeRepresentedRuntimeSentCeoFollowUps(sessionId, representedUserMessages);
        retireCeoTakenFollowUpsFromRepresentedMessages(sessionId, representedUserMessages);
    }
    S.ceoTurnActive = false;
    S.ceoPauseBusy = false;
    if (patchCeoSessionRuntimeState(activeSessionId(), false)) renderCeoSessions();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    pruneRuntimeSentCeoFollowUps(activeSessionId());
    if (["frontdoor_context_window_exceeded", "model_context_window_missing"].includes(String(payload?.code || "").trim())) {
        showToast({
            title: "上下文超限",
            text: String(payload?.message || "上下文大小超出当前模型，按这颗模型的窗口压缩后仍装不下"),
            kind: "error",
        });
    }
    finalizeCeoTurn(`运行出错：${String(payload?.message || "unknown error")}`, payload || {});
}

function requestCeoPause() {
    if (S.ceoPauseBusy) return;
    if (!ceoSessionPauseAvailable()) {
        syncCeoPrimaryButton();
        return;
    }
    if (!S.ceoWs || S.ceoWs.readyState !== WebSocket.OPEN) {
        addMsg("Connection is not ready yet. Please try again in a moment.", "system");
        initCeoWs();
        return;
    }
    try {
        S.ceoPauseBusy = true;
        syncCeoPrimaryButton();
        S.ceoWs.send(JSON.stringify({
            type: "client.pause_turn",
            session_id: activeSessionId(),
        }));
    } catch (e) {
        S.ceoPauseBusy = false;
        syncCeoPrimaryButton();
        addMsg(`Failed to pause message: ${e.message || "unknown error"}`, "system");
        initCeoWs();
    }
}

function sendImmediateCeoMessage({ text = "", uploads = [], scrollMode = "bottom" } = {}) {
    const normalizedText = String(text || "");
    const normalizedUploads = normalizeUploadList(uploads);
    if (!normalizedText.trim() && !normalizedUploads.length) return false;
    // 会话从这一条起就不再是空态：概览立刻让位，不等快照帧。
    if (typeof syncCeoOverview === "function") syncCeoOverview({ sessionId: activeSessionId(), empty: false });
    if (!S.ceoWs || S.ceoWs.readyState !== WebSocket.OPEN) {
        addMsg("Connection is not ready yet. Please try again in a moment.", "system");
        initCeoWs();
        return false;
    }
    S.ceoWs.send(JSON.stringify({
        type: "client.user_message",
        session_id: activeSessionId(),
        text: normalizedText,
        uploads: normalizedUploads.map((item) => ({
            name: item.name,
            path: item.path,
            mime_type: item.mime_type,
            kind: item.kind,
            size: item.size,
        })),
    }));
    const sentAt = new Date().toISOString();
    addCeoUserMessage(normalizedText, {
        attachments: normalizedUploads,
        scrollMode,
        sessionId: activeSessionId(),
        timestamp: sentAt,
    });
    const turn = createPendingCeoTurn("user", { scrollMode, requestedAt: sentAt });
    if (turn) S.ceoPendingTurns.push(turn);
    S.ceoTurnActive = true;
    S.ceoPauseBusy = false;
    setCeoComposerUsagePinnedEntries(activeSessionId(), [{ text: normalizedText, uploads: normalizedUploads }]);
    setCeoSessionSnapshotCache(activeSessionId(), {
        inflight_turn: {
            source: "user",
            status: "running",
            user_message: {
                content: normalizedText,
                attachments: normalizedUploads,
                timestamp: sentAt,
            },
        },
    });
    if (patchCeoSessionRuntimeState(activeSessionId(), true)) renderCeoSessions();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    scheduleSyncCeoComposerUsageOutline();
    scheduleCeoComposerUsageRefresh({ immediate: true });
    return true;
}

function sendImmediateCeoMessageBatch(entries = [], { scrollMode = "bottom" } = {}) {
    const normalizedEntries = (Array.isArray(entries) ? entries : [])
        .map((entry) => ({
            text: String(entry?.text || ""),
            uploads: normalizeUploadList(entry?.uploads),
        }))
        .filter((entry) => entry.text.trim() || entry.uploads.length > 0);
    if (!normalizedEntries.length) return false;
    if (!S.ceoWs || S.ceoWs.readyState !== WebSocket.OPEN) {
        addMsg("Connection is not ready yet. Please try again in a moment.", "system");
        initCeoWs();
        return false;
    }
    S.ceoWs.send(JSON.stringify({
        type: "client.user_message",
        session_id: activeSessionId(),
        messages: normalizedEntries.map((entry) => ({
            text: entry.text,
            uploads: entry.uploads.map((item) => ({
                name: item.name,
                path: item.path,
                mime_type: item.mime_type,
                kind: item.kind,
                size: item.size,
            })),
        })),
    }));
    const batchSentAt = new Date().toISOString();
    normalizedEntries.forEach((entry) => {
        addCeoUserMessage(entry.text, {
            attachments: entry.uploads,
            scrollMode,
            sessionId: activeSessionId(),
            timestamp: batchSentAt,
        });
    });
    const turn = createPendingCeoTurn("user", { scrollMode, requestedAt: batchSentAt });
    if (turn) S.ceoPendingTurns.push(turn);
    const lastEntry = normalizedEntries[normalizedEntries.length - 1];
    S.ceoTurnActive = true;
    S.ceoPauseBusy = false;
    setCeoComposerUsagePinnedEntries(activeSessionId(), normalizedEntries);
    setCeoSessionSnapshotCache(activeSessionId(), {
        inflight_turn: {
            source: "user",
            status: "running",
            user_message: {
                content: lastEntry.text,
                attachments: lastEntry.uploads,
                timestamp: batchSentAt,
            },
        },
    });
    if (patchCeoSessionRuntimeState(activeSessionId(), true)) renderCeoSessions();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    scheduleSyncCeoComposerUsageOutline();
    scheduleCeoComposerUsageRefresh({ immediate: true });
    return true;
}

function handleCeoPrimaryAction() {
    // 编辑期间底部输入区只保留草稿，不承接发送/暂停：上方那条编辑一发就会截断历史。
    if (S.ceoEditResend) return;
    const text = String(U.ceoInput?.value || "");
    const uploads = normalizeUploadList(S.ceoUploads);
    // 主按钮的两种语义由「会话是否还在跑」决定，而那个判据要现算：只看缓存的
    // S.ceoTurnActive，会在它被某一帧抹掉的瞬间把暂停点成一次空发送。
    if (ceoSessionPauseAvailable() && !text.trim() && !uploads.length) {
        requestCeoPause();
        return;
    }
    if (!activeSessionCanMessage()) {
        showToast({ title: "渠道会话只读", text: "当前只能查看渠道历史消息，不能在 Leader 面板直接发送。", kind: "info" });
        return;
    }
    sendCeoMessage();
}

// 插话入口：有活跃回合时才出现，与主发送共用同一条车道，只把 after_turn 翻成 false。
// 没有活跃回合时按钮本就隐藏，这里再兜一次，避免快捷键或残留点击把它当成插话。
function handleCeoInterjectAction() {
    if (S.ceoEditResend) return;
    if (!activeSessionCanMessage()) return;
    if (!ceoSessionHasLiveTurn(activeSessionId())) return;
    sendCeoMessage({ interject: true });
}

// 文件选择、拖入与粘贴走同一条上传车道：只在这里改 S.ceoUploads 与忙碌位，
// 三种入口的区别仅在于文件从哪里来。
async function uploadCeoComposerFiles(files = []) {
    const list = [...(files || [])];
    if (!list.length) return false;
    S.ceoUploadBusy = true;
    renderPendingCeoUploads();
    try {
        // 草稿态没有会话目录可落附件（上传读道按会话目录校验）：先把会话建出来。
        if (S.ceoDraftSession) await materializeCeoDraftSession();
        const uploaded = await ApiClient.uploadCeoFiles(list, activeSessionId());
        S.ceoUploads = [...normalizeUploadList(S.ceoUploads), ...normalizeUploadList(uploaded)];
        syncActiveCeoComposerDraft();
        renderPendingCeoUploads();
        showToast({ title: "上传完成", text: `已添加 ${uploaded.length} 个附件`, kind: "success" });
        return true;
    } catch (e) {
        addMsg(`附件上传失败：${e.message || "unknown error"}`, "system");
        return false;
    } finally {
        S.ceoUploadBusy = false;
        renderPendingCeoUploads();
        if (U.ceoFileInput) U.ceoFileInput.value = "";
    }
}

function ceoComposerUploadBlockedReason() {
    if (S.ceoUploadBusy) return "";
    if (!activeSessionId() && !S.ceoDraftSession) return "先在左侧选择一个会话。";
    if (!activeSessionCanMessage()) return "当前只能查看渠道历史消息，不能往这个会话添加附件。";
    return "";
}

function handleCeoFileSelection(event) {
    const files = [...(event?.target?.files || [])];
    if (!files.length) return;
    void uploadCeoComposerFiles(files);
}

function ceoComposerDragCarriesFiles(event) {
    const types = event?.dataTransfer?.types;
    return Array.isArray(types) ? types.includes("Files") : !!(types && typeof types.includes === "function" && types.includes("Files"));
}

function setCeoComposerDropActive(active) {
    const area = U.ceoInput?.closest(".chat-input-area");
    if (area?.classList) area.classList.toggle("is-dragover", !!active);
}

function handleCeoComposerFileDrop(event) {
    if (!ceoComposerDragCarriesFiles(event)) return;
    event.preventDefault();
    setCeoComposerDropActive(false);
    if (S.ceoUploadBusy) return;
    const blocked = ceoComposerUploadBlockedReason();
    if (blocked) {
        showToast({ title: "无法添加附件", text: blocked, kind: "warn" });
        return;
    }
    const files = [...(event?.dataTransfer?.files || [])];
    if (files.length) void uploadCeoComposerFiles(files);
}

function handleCeoComposerPaste(event) {
    const files = [...(event?.clipboardData?.files || [])];
    if (!files.length) return;
    event.preventDefault();
    if (S.ceoUploadBusy) return;
    const blocked = ceoComposerUploadBlockedReason();
    if (blocked) {
        showToast({ title: "无法添加附件", text: blocked, kind: "warn" });
        return;
    }
    void uploadCeoComposerFiles(files);
}

// ===== 语音输入（本机 whisper.cpp 转写） =====
// 采样率固定 16k：whisper 的工作率，也是 60 秒音频能压进 2MiB 上传上限的原因
// （16k/单声道/16bit ≈ 32KB/s）。重采样在浏览器里用 OfflineAudioContext 做完，
// 后端因此不需要 ffmpeg 也能吃下网页录音。
const VOICE_SAMPLE_RATE = 16000;
const VOICE_MAX_MS = 60000;

function encodePcmWav(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const writeText = (offset, text) => {
        for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
    };
    writeText(0, "RIFF");
    view.setUint32(4, 36 + samples.length * 2, true);
    writeText(8, "WAVE");
    writeText(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    writeText(36, "data");
    view.setUint32(40, samples.length * 2, true);
    let offset = 44;
    for (let i = 0; i < samples.length; i += 1) {
        const clamped = Math.max(-1, Math.min(1, samples[i]));
        view.setInt16(offset, clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff, true);
        offset += 2;
    }
    return new Blob([buffer], { type: "audio/wav" });
}

async function audioBlobToWav16k(blob) {
    const raw = await blob.arrayBuffer();
    // OfflineAudioContext 也提供 decodeAudioData，用它就不用真的打开音频输出设备。
    const scratch = new OfflineAudioContext(1, 1, VOICE_SAMPLE_RATE);
    const decoded = await scratch.decodeAudioData(raw);
    const frames = Math.max(1, Math.round(decoded.duration * VOICE_SAMPLE_RATE));
    const resampled = new OfflineAudioContext(1, frames, VOICE_SAMPLE_RATE);
    const source = resampled.createBufferSource();
    source.buffer = decoded;
    source.connect(resampled.destination);
    source.start();
    const rendered = await resampled.startRendering();
    return encodePcmWav(rendered.getChannelData(0), VOICE_SAMPLE_RATE);
}

function voiceCaptureSupported() {
    return Boolean(
        navigator.mediaDevices && navigator.mediaDevices.getUserMedia
        && typeof window.MediaRecorder !== "undefined"
        && typeof window.OfflineAudioContext !== "undefined"
    );
}

const VOICE_PREPARE_POLL_MS = 1200;
// 二进制走 GitHub CDN（实测这类网络 ~20 KB/s，8.2 MB 要几分钟起步），模型走
// hf-mirror（实测 20 MB/s）。30 分钟是给最坏那条通道留的止损，不是预期耗时。
const VOICE_PREPARE_MAX_MS = 30 * 60 * 1000;

function voiceEngineGate(status) {
    if (!status) return "unknown";
    if (status.ready) return "ready";
    // 开关是关的：这是操作员明确关掉的能力，不许替他打开，更不许开始下载。
    if (!status.enabled) return "disabled";
    return "provision";
}

function voicePrepareText(status) {
    const prep = (status && status.prepare) || {};
    const label = prep.stage === "model" ? "语音模型" : "语音程序";
    const total = Number(prep.total_bytes) || 0;
    const done = Number(prep.done_bytes) || 0;
    if (!total) return `正在下载${label}…`;
    const percent = Math.max(0, Math.min(99, Math.floor((done / total) * 100)));
    return `正在下载${label} ${formatVoiceBytes(done)} / ${formatVoiceBytes(total)}（${percent}%）`;
}

function voiceDownloadTotalText(status) {
    const plan = (status && status.download) || {};
    const total = (Number(plan.binary_bytes) || 0) + (Number(plan.model_bytes) || 0);
    return total ? `约 ${formatVoiceBytes(total)}，` : "";
}

function voiceFailureText(result) {
    const code = String((result && result.error_code) || "");
    if (code === "stt_disabled") return "语音识别未启用：在配置里打开 stt.enabled。";
    if (code === "stt_binary_missing" || code === "stt_model_missing") {
        return "语音识别未就绪：执行 negi stt prepare 下载 whisper.cpp 与模型。";
    }
    if (code === "stt_silent" || code === "stt_empty") return "这段录音几乎是静音，没有可识别的声音。";
    if (code === "stt_busy") return "正在处理另一段音频，请稍候再试。";
    if (code === "stt_too_long") return "录音超过时长上限，请说短一些。";
    if (code === "audio_decoder_missing") return "本机缺少 ffmpeg，无法解码这种音频格式。";
    return String((result && result.error) || "未知原因");
}

// 自动发送模式下用户没有复核机会，所以正文必须带上来源标识——前门提示词里那条
// 「看到该前缀就先复述确认」全靠它触发。手动模式不带：文本会被用户编辑，标着
// "机器识别结果"的那段很可能已经是用户自己改过的了。
const VOICE_AUTO_SEND_PREFIX = "用户语音，机器识别结果：";
const VOICE_AUTO_SEND_STORAGE_KEY = "g3ku.ceoVoiceAutoSend";

// ===== 用户消息编辑重发 / 模型回复 Fork =====
// 两颗按钮各吃一份服务端门槛：用户行的 can_edit_fork（内容判据 + 会话必须没有活的
// 执行体，因为它要改源转录），回复行的 can_fork_reply（只看内容判据，只读前缀）。
// 前端另有 .ceo-turn-active 隐藏编辑按钮与点击守卫。

function syncCeoFeedTurnActiveClass() {
    // 防御型显示:任何回合进行中(含 cron 内部轮)隐藏编辑按钮(Fork 不受影响)。
    if (!U.ceoFeed || !U.ceoFeed.classList) return;
    U.ceoFeed.classList.toggle("ceo-turn-active", !!S.ceoTurnActive);
    // 同一状态位驱动「回到最新」的呼吸:收尾后按钮只是常显,没有新内容要追就不该继续闪。
    U.ceoScrollToLatestBtn?.classList?.toggle("is-breathing", !!S.ceoTurnActive);
}

function applyCeoEditForkGates(payload = {}, sessionId = "") {
    // 回合收尾后服务端补发的权威门槛：把它落到缓存里对应的行上，再走
    // renderCeoSnapshot 的签名重建，编辑/Fork 按钮就不必等手动刷新才出现。
    // 整份替换语义（不在列表里的行一律收 flag）与 snapshot.ceo 一致：新回合会让
    // 上一轮失去"最近 12 轮"窗口，其后新建且仍未跑完的任务会收回整批资格。
    // 两份列表各自吃不同的闸门：turn_ids 额外吃会话稳定态（要改源转录），
    // fork_reply_turn_ids 只看内容判据（只读前缀）。
    const key = String(sessionId || activeSessionId() || "").trim();
    if (!key || key !== String(activeSessionId() || "").trim()) return;
    const entry = getCeoSessionSnapshotCache(key);
    const messages = Array.isArray(entry?.messages) ? entry.messages : [];
    if (!messages.length) return;
    let nextMessages = messages;
    let changed = false;
    [
        { flag: "can_edit_fork", ids: payload?.turn_ids, role: "user" },
        // Fork 资格只落 assistant 行：turn_id 在提问行和它的回复行上同值，
        // 共用一个键会让"这条提问可 Fork"冒充"上面那条回复之后可 Fork"。
        { flag: "can_fork_reply", ids: payload?.fork_reply_turn_ids, role: "assistant" },
    ].forEach(({ flag, ids, role }) => {
        const eligibleTurnIds = new Set((Array.isArray(ids) ? ids : [])
            .map((item) => String(item || "").trim())
            .filter(Boolean));
        const claimedTurnIds = new Set();
        nextMessages = nextMessages.map((item) => {
            if (!item || typeof item !== "object") return item;
            if (String(item.role || "").trim().toLowerCase() !== role) return item;
            const turnId = String(item.turn_id || "").trim();
            // 同一 run 的连续消息共享 turn_id，门槛只属首条行——与按下标编码的服务端一致。
            const allowed = !!turnId && eligibleTurnIds.has(turnId) && !claimedTurnIds.has(turnId);
            if (allowed) claimedTurnIds.add(turnId);
            if (allowed === (item[flag] === true)) return item;
            changed = true;
            const next = { ...item };
            if (allowed) next[flag] = true;
            else delete next[flag];
            return next;
        });
    });
    if (!changed) return;
    const updatedEntry = patchCeoSessionSnapshotCache(key, (current) => ({
        ...(current || {}),
        messages: nextMessages,
    }));
    const renderEntry = updatedEntry || getCeoSessionSnapshotCache(key);
    renderCeoSnapshot(
        renderEntry?.messages || nextMessages,
        renderEntry?.inflight_turn || null,
        { sessionId: key, preservedTurn: renderEntry?.preserved_turn || null }
    );
}

function applyCeoSnapshotUsage(payload = {}, sessionId = "") {
    // 历史行的 token 用量是握手后补发的一帧：首帧不带它，因为那笔请求工件聚合在大会话
    // 上要 3–17 秒。落到缓存与当前窗口源上，再走 renderCeoSnapshot 的签名重建（签名覆盖
    // per-message usage），token 行随后出现。
    const key = String(sessionId || activeSessionId() || "").trim();
    const usageByTurn = payload?.usage && typeof payload.usage === "object" ? payload.usage : null;
    if (!key || !usageByTurn) return;
    const windowSource = S.ceoFeedWindowSource;
    const windowMessages = (
        windowSource
        && String(windowSource.sessionId || "") === key
        && Array.isArray(windowSource.messages)
    ) ? windowSource.messages : null;
    // 重建必须走整份窗口源：快照缓存只留最后 CEO_SESSION_SNAPSHOT_MESSAGE_LIMIT 行，
    // 拿它重建会把更早的历史从会话面上截掉。
    const baseMessages = windowMessages || (getCeoSessionSnapshotCache(key)?.messages || []);
    if (!baseMessages.length) return;
    let changed = false;
    const nextMessages = baseMessages.map((item) => {
        if (!item || typeof item !== "object") return item;
        if (String(item.role || "").trim().toLowerCase() !== "assistant") return item;
        const turnId = String(item.turn_id || "").trim();
        const usage = turnId ? usageByTurn[turnId] : null;
        if (!usage || typeof usage !== "object") return item;
        // 只补缺失：transcript 级 usage 是权威读数，不能被工件聚合盖掉。
        if (item.usage && typeof item.usage === "object") return item;
        changed = true;
        return { ...item, usage };
    });
    if (!changed) return;
    patchCeoSessionSnapshotCache(key, (current) => ({
        ...(current || {}),
        messages: nextMessages,
    }));
    if (key !== String(activeSessionId() || "").trim()) return;
    const renderEntry = getCeoSessionSnapshotCache(key);
    renderCeoSnapshot(
        nextMessages,
        renderEntry?.inflight_turn || null,
        { sessionId: key, preservedTurn: renderEntry?.preserved_turn || null }
    );
}

function ceoHistoryEditBusyReason() {
    // 现算而不是读 S.ceoTurnActive：那个布尔量是逐帧写的，被心跳帧抹掉时这里会
    // 放行一次必然被服务端 409 拒掉的点击；反过来它卡住时又会挡住已经停稳的会话。
    if (activeCeoSessionIsNonStable()) return "回合进行中（含心跳内部轮），请等待结束或先暂停。";
    if (S.ceoSessionBusy || S.ceoSessionCatalogBusy) return "会话操作进行中，请稍后再试。";
    if (S.ceoUploadBusy) return "附件仍在上传，请稍候再试。";
    if (S.ceoPauseBusy) return "暂停请求进行中，请稍后再试。";
    return "";
}

function editForkErrorText(error) {
    const fallbackCode = typeof ApiClient !== "undefined" && ApiClient?.getErrorCode
        ? ApiClient.getErrorCode(error?.data || error?.payload)
        : "";
    const code = String(error?.code || fallbackCode || "").trim();
    const known = {
        edit_fork_blocked_by_async_task: "这条消息之后新建的任务还没跑完，编辑或 Fork 会截掉它的执行记录。",
        turn_not_run_first: "同批连续消息只支持在第一条上编辑/Fork。",
        boundary_unavailable: "该消息的上下文边界快照已超出保留窗口（最近 12 轮），无法编辑/Fork。",
        turn_not_editable: "该消息当前不支持编辑/Fork。",
        turn_not_found: "消息不存在或已被清空，请刷新后重试。",
        ceo_turn_in_progress: "回合进行中，请等待结束或先暂停后再操作。",
        channel_session_readonly: "渠道会话只读，不支持编辑或 Fork。",
        session_not_found: "会话不存在或已被删除。",
        no_model_configured: "尚未配置模型，无法执行该操作。",
    };
    if (code && known[code]) return known[code];
    return String(error?.message || "unknown error");
}

// 编辑历史消息：在气泡位置多放一个同款输入框，底部输入区原样保留（草稿、附件都不动）。
// 行内框是独立组件：自己的文本、附件、脑图标与权限按钮；模型/权限面板按需临时挪进来。
function buildCeoInlineEditorMarkup() {
    return `
        <div class="ceo-edit-resend-banner" data-ceo-inline-banner hidden></div>
        <div class="ceo-inline-edit-uploads" data-ceo-inline-uploads hidden></div>
        <div class="ceo-inline-edit-row" data-ceo-inline-row>
            <textarea id="ceo-inline-edit-input" data-ceo-inline-input rows="1" placeholder="编辑这条消息，也可以添加附件"></textarea>
            <div class="ceo-inline-edit-tools">
                <button type="button" class="ceo-inline-edit-tool" data-ceo-inline-brain aria-label="模型与上下文" title="模型与上下文"><i data-lucide="brain"></i></button>
                <button type="button" class="ceo-inline-edit-tool" data-ceo-inline-attach aria-label="上传附件" title="上传附件"><i data-lucide="paperclip"></i></button>
                <button type="button" class="ceo-inline-edit-tool" data-ceo-inline-risk aria-label="中高风险工具审批" title="中高风险工具审批"><i data-lucide="shield-alert"></i></button>
                <input type="file" data-ceo-inline-file multiple hidden>
            </div>
            <div class="ceo-inline-edit-sendcluster">
                <span class="ceo-inline-edit-model" data-ceo-inline-model hidden></span>
                <button type="button" class="ceo-inline-edit-send" data-ceo-inline-send aria-label="发送编辑后的消息"><i data-lucide="send"></i> 发送</button>
            </div>
        </div>
    `;
}

function ceoInlineEditorRefs(editorEl = null) {
    const editor = editorEl || S.ceoEditResend?.editorEl || null;
    if (!editor) return null;
    const find = (selector) => (typeof editor.querySelector === "function" ? editor.querySelector(selector) : null);
    return {
        editor,
        textarea: find("[data-ceo-inline-input]"),
        uploadList: find("[data-ceo-inline-uploads]"),
        banner: find("[data-ceo-inline-banner]"),
        fileInput: find("[data-ceo-inline-file]"),
        modelBadge: find("[data-ceo-inline-model]"),
        sendBtn: find("[data-ceo-inline-send]"),
        row: find("[data-ceo-inline-row]"),
    };
}

function ceoInlineEditPayload() {
    const state = S.ceoEditResend;
    const refs = ceoInlineEditorRefs();
    const text = refs?.textarea ? String(refs.textarea.value || "") : String(state?.text || "");
    return { text, uploads: normalizeUploadList(state?.uploads) };
}

function syncCeoInlineEditorInputHeight(textarea = null) {
    const input = textarea || ceoInlineEditorRefs()?.textarea;
    if (!input || typeof input.style !== "object") return;
    if (typeof CSS !== "undefined" && CSS.supports?.("field-sizing", "content")) return;
    input.style.height = "auto";
    input.style.height = `${Math.min(Number(input.scrollHeight) || 0, 200)}px`;
}

function syncCeoInlineEditSendState() {
    const state = S.ceoEditResend;
    const button = ceoInlineEditorRefs()?.sendBtn;
    if (!state || !button) return;
    const payload = ceoInlineEditPayload();
    button.disabled = !!state.uploadBusy || (!payload.text.trim() && !payload.uploads.length);
}

function syncCeoInlineEditModelBadge() {
    const badge = ceoInlineEditorRefs()?.modelBadge;
    if (!badge) return;
    const sessionId = String(activeSessionId() || "").trim();
    const running = !!ceoRunningInflightTurnForSession(sessionId) || !!S.ceoTurnActive;
    const label = typeof ceoLiveModelBadgeText === "function"
        ? ceoLiveModelBadgeText(ceoCurrentUsageEstimate(), { running })
        : "";
    badge.textContent = label;
    badge.hidden = !label;
}

function renderCeoInlineEditUploads() {
    const state = S.ceoEditResend;
    const list = ceoInlineEditorRefs()?.uploadList;
    if (!state || !list) return;
    const uploads = normalizeUploadList(state.uploads);
    list.hidden = !uploads.length && !state.uploadBusy;
    if (!uploads.length && !state.uploadBusy) {
        list.replaceChildren?.();
        return;
    }
    const status = state.uploadBusy ? '<div class="ceo-upload-status">附件上传中...</div>' : "";
    list.innerHTML = `${status}${uploads.map((item, index) => renderCeoUploadChip(item, index)).join("")}`;
    icons();
}

function renderCeoEditResendBanner() {
    const bottom = U.ceoEditResendBanner;
    if (bottom) {
        bottom.hidden = true;
        bottom.replaceChildren?.();
    }
    const state = S.ceoEditResend;
    const banner = state ? ceoInlineEditorRefs()?.banner : null;
    if (!banner) return;
    banner.hidden = false;
    banner.innerHTML = `
        <div class="ceo-edit-resend-chip">
            <i data-lucide="pencil"></i>
            <span class="ceo-edit-resend-text">正在编辑历史消息 · 发送后该消息及其后所有内容将被清空，并以新一轮重新执行</span>
            <button type="button" class="ceo-edit-resend-cancel" data-ceo-edit-resend-cancel="1" aria-label="取消编辑">
                <i data-lucide="x"></i><span>取消</span>
            </button>
        </div>
    `;
    icons();
}

function renderCeoInlineEditContent() {
    const state = S.ceoEditResend;
    const refs = ceoInlineEditorRefs();
    if (!state || !refs) return;
    if (refs.textarea && String(refs.textarea.value || "") !== String(state.text || "")) {
        refs.textarea.value = String(state.text || "");
    }
    syncCeoInlineEditorInputHeight(refs.textarea);
    renderCeoEditResendBanner();
    renderCeoInlineEditUploads();
    syncCeoInlineEditModelBadge();
    syncCeoInlineEditSendState();
}

function ensureCeoInlineEditorElement() {
    const state = S.ceoEditResend;
    if (!state) return null;
    if (state.editorEl) return state.editorEl;
    const editor = document.createElement("div");
    editor.className = "ceo-inline-edit";
    editor.setAttribute("data-ceo-inline-edit", "1");
    editor.innerHTML = buildCeoInlineEditorMarkup();
    editor.addEventListener("click", handleCeoInlineEditorClick);
    editor.addEventListener("input", handleCeoInlineEditorInput);
    editor.addEventListener("keydown", handleCeoInlineEditorKeydown);
    editor.addEventListener("change", handleCeoInlineEditorChange);
    state.editorEl = editor;
    return editor;
}

function mountCeoInlineEditor(messageEl) {
    const state = S.ceoEditResend;
    if (!state || !messageEl || typeof messageEl.appendChild !== "function") return false;
    const editor = ensureCeoInlineEditorElement();
    if (!editor) return false;
    messageEl.appendChild(editor);
    messageEl.classList?.add("is-inline-editing");
    state.messageEl = messageEl;
    state.rowEl = ceoInlineEditorRefs(editor)?.row || null;
    renderCeoInlineEditContent();
    icons();
    return true;
}

// 快照整页重建会换掉承载输入区的那条消息：按 turn_id 找回新节点再把同一个编辑器挂回去。
function remountCeoInlineEditor() {
    const state = S.ceoEditResend;
    const feed = U.ceoFeed;
    const turnId = String(state?.turnId || "").trim();
    if (!state || !feed || !turnId) return false;
    const candidates = typeof feed.querySelectorAll === "function"
        ? Array.from(feed.querySelectorAll("[data-ceo-edit-resend]") || [])
        : [];
    const button = candidates.find((el) => String(el?.dataset?.ceoEditResend || "").trim() === turnId);
    const messageEl = button && typeof button.closest === "function" ? button.closest(".message") : null;
    if (!messageEl) return false;
    return mountCeoInlineEditor(messageEl);
}

function handleCeoInlineEditorInput(event) {
    const textarea = event.target?.closest?.("[data-ceo-inline-input]") || null;
    if (!textarea) return;
    const state = S.ceoEditResend;
    if (state) state.text = String(textarea.value || "");
    syncCeoInlineEditorInputHeight(textarea);
    syncCeoInlineEditSendState();
}

function handleCeoInlineEditorKeydown(event) {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    if (!event.target?.closest?.("[data-ceo-inline-input]")) return;
    event.preventDefault();
    submitCeoInlineEditMessage();
}

function handleCeoInlineEditorChange(event) {
    const input = event.target?.closest?.("[data-ceo-inline-file]");
    if (!input) return;
    const files = [...(input.files || [])];
    if (files.length) void uploadCeoInlineEditFiles(files);
}

function handleCeoInlineEditorClick(event) {
    const target = event.target && typeof event.target.closest === "function" ? event.target : null;
    if (!target) return;
    const send = target.closest("[data-ceo-inline-send]");
    if (send) {
        event.preventDefault();
        submitCeoInlineEditMessage();
        return;
    }
    const brain = target.closest("[data-ceo-inline-brain]");
    if (brain) {
        event.preventDefault();
        if (S.ceoModelSelection.panelOpen) closeCeoModelModePanel({ fromInline: true });
        else openCeoModelModePanel({ fromInline: true });
        return;
    }
    const risk = target.closest("[data-ceo-inline-risk]");
    if (risk) {
        event.preventDefault();
        if (typeof toggleCeoRiskPanel === "function") toggleCeoRiskPanel({ fromInline: true });
        else openCeoRiskPanel({ fromInline: true });
        return;
    }
    const attach = target.closest("[data-ceo-inline-attach]");
    if (attach) {
        event.preventDefault();
        ceoInlineEditorRefs()?.fileInput?.click?.();
        return;
    }
    const remove = target.closest("[data-upload-remove]");
    if (remove) {
        event.preventDefault();
        removeCeoInlineEditUpload(Number(remove.dataset.uploadRemove));
        return;
    }
    const cancel = target.closest("[data-ceo-edit-resend-cancel]");
    if (cancel) {
        event.preventDefault();
        exitCeoEditResendMode({ restoreDraft: false });
    }
}

function submitCeoInlineEditMessage() {
    const state = S.ceoEditResend;
    if (!state) return;
    const payload = ceoInlineEditPayload();
    if (!payload.text.trim() && !payload.uploads.length) return;
    if (state.uploadBusy) {
        showToast({ title: "附件仍在上传", text: "请稍候再发送。", kind: "warn" });
        return;
    }
    void submitCeoEditResend({ text: payload.text, uploads: payload.uploads });
}

async function uploadCeoInlineEditFiles(files = []) {
    const state = S.ceoEditResend;
    const list = [...(files || [])];
    if (!state || !list.length || state.uploadBusy) return false;
    state.uploadBusy = true;
    renderCeoInlineEditUploads();
    syncCeoInlineEditSendState();
    try {
        const uploaded = await ApiClient.uploadCeoFiles(list, String(state.sessionId || activeSessionId()));
        if (S.ceoEditResend !== state) return false;
        state.uploads = [...normalizeUploadList(state.uploads), ...normalizeUploadList(uploaded)];
        showToast({ title: "上传完成", text: `已添加 ${uploaded.length} 个附件`, kind: "success" });
        return true;
    } catch (error) {
        addMsg(`附件上传失败：${error?.message || "unknown error"}`, "system");
        return false;
    } finally {
        if (S.ceoEditResend === state) {
            state.uploadBusy = false;
            renderCeoInlineEditUploads();
            syncCeoInlineEditSendState();
        }
        const input = ceoInlineEditorRefs()?.fileInput;
        if (input) input.value = "";
    }
}

function removeCeoInlineEditUpload(index) {
    const state = S.ceoEditResend;
    if (!state) return;
    const next = normalizeUploadList(state.uploads);
    if (!Number.isInteger(index) || index < 0 || index >= next.length) return;
    next.splice(index, 1);
    state.uploads = next;
    renderCeoInlineEditUploads();
    syncCeoInlineEditSendState();
}

// 模型/权限面板是单例：行内打开时临时挪进编辑框（位置仍锚在输入行），关闭/退出时搬回底部。
const CEO_INLINE_PANEL_IDS = ["ceo-model-mode-panel", "ceo-risk-panel"];

function placeCeoComposerPanel(panelId = "", fromInline = false) {
    const state = S.ceoEditResend;
    if (!state) return;
    if (!fromInline) {
        restoreCeoComposerPanelsFromInline();
        return;
    }
    const row = state.rowEl;
    if (!row) return;
    const homes = state.panelHomes || (state.panelHomes = {});
    CEO_INLINE_PANEL_IDS.forEach((id) => {
        const panel = document.getElementById(id);
        if (!panel || panel.parentElement === row) return;
        if (!homes[id]) homes[id] = { parent: panel.parentElement, nextSibling: panel.nextSibling || null };
        row.appendChild(panel);
    });
}

function restoreCeoComposerPanelsFromInline() {
    const state = S.ceoEditResend;
    const homes = state?.panelHomes;
    if (!homes) return;
    clearCeoInlineComposerPanelFlip();
    CEO_INLINE_PANEL_IDS.forEach((id) => {
        const panel = document.getElementById(id);
        const home = homes[id];
        if (!panel || !home?.parent) return;
        const next = home.nextSibling;
        if (next && next.parentNode === home.parent && typeof home.parent.insertBefore === "function") {
            home.parent.insertBefore(panel, next);
        } else if (typeof home.parent.appendChild === "function") {
            home.parent.appendChild(panel);
        }
    });
    state.panelHomes = null;
}

// 行内编辑时面板仍锚在输入行上方；消息流是滚动容器，离顶部太近就会被裁掉。
// 打开面板时量一次上下余量，上方放不下就翻到输入行下方展开。
function syncCeoInlineComposerPanelPlacement(panelEl = null) {
    const state = S.ceoEditResend;
    const row = state?.rowEl;
    const panel = panelEl;
    if (!row || !panel) return;
    if (panel.parentElement !== row) {
        panel.classList?.remove("is-flipped");
        return;
    }
    const feed = U.ceoFeed;
    if (!feed || typeof panel.getBoundingClientRect !== "function") return;
    const feedRect = feed.getBoundingClientRect();
    const rowRect = row.getBoundingClientRect();
    const panelHeight = Number(panel.getBoundingClientRect().height) || 0;
    const gap = 12;
    const spaceAbove = rowRect.top - feedRect.top;
    const spaceBelow = feedRect.bottom - rowRect.bottom;
    const flip = panelHeight > 0 && spaceAbove < panelHeight + gap && spaceBelow >= panelHeight + gap;
    panel.classList?.toggle?.("is-flipped", flip);
}

function syncCeoInlineComposerPanels() {
    const row = S.ceoEditResend?.rowEl;
    if (!row || typeof row.querySelectorAll !== "function") return;
    Array.from(row.querySelectorAll(".ceo-model-mode-panel, .ceo-risk-panel") || [])
        .forEach((panel) => syncCeoInlineComposerPanelPlacement(panel));
}

function clearCeoInlineComposerPanelFlip() {
    const row = S.ceoEditResend?.rowEl;
    if (!row || typeof row.querySelectorAll !== "function") return;
    Array.from(row.querySelectorAll(".is-flipped") || [])
        .forEach((panel) => panel.classList?.remove("is-flipped"));
}

function enterCeoEditResendMode(message = {}, turnId = "", messageEl = null) {
    const sessionId = activeSessionId();
    const key = String(turnId || "").trim();
    if (!sessionId || !key) return;
    if (S.ceoEditResend) exitCeoEditResendMode({ restoreDraft: false });
    S.ceoEditResend = {
        sessionId,
        turnId: key,
        text: String(message?.content || ""),
        uploads: normalizeUploadList(message?.attachments),
        uploadBusy: false,
        editorEl: null,
        rowEl: null,
        messageEl: null,
        panelHomes: null,
    };
    if (typeof closeCeoModelModePanel === "function") closeCeoModelModePanel({ fromInline: true });
    if (typeof closeCeoRiskPanel === "function") closeCeoRiskPanel({ fromInline: true });
    // 行内框会给消息流增高：先脱离「跟随最新」，否则编辑中的这条会被钉底逻辑拽出视野。
    if (typeof stopCeoFeedViewportHold === "function") stopCeoFeedViewportHold();
    if (typeof setCeoFeedFollowLatest === "function") setCeoFeedFollowLatest(false);
    const mounted = mountCeoInlineEditor(messageEl) || remountCeoInlineEditor();
    if (mounted && messageEl && typeof messageEl.scrollIntoView === "function") {
        try {
            messageEl.scrollIntoView({ block: "nearest" });
        } catch (error) {
            void error;
        }
    }
    syncCeoPrimaryButton();
    const textarea = ceoInlineEditorRefs()?.textarea;
    try {
        textarea?.focus?.({ preventScroll: true });
    } catch (error) {
        void error;
        textarea?.focus?.();
    }
}

function exitCeoEditResendMode({ restoreDraft = false } = {}) {
    void restoreDraft;
    const state = S.ceoEditResend;
    if (!state) {
        renderCeoEditResendBanner();
        return;
    }
    if (typeof closeCeoModelModePanel === "function") closeCeoModelModePanel({ fromInline: true });
    if (typeof closeCeoRiskPanel === "function") closeCeoRiskPanel({ fromInline: true });
    restoreCeoComposerPanelsFromInline();
    if (state.editorEl && typeof state.editorEl.remove === "function") state.editorEl.remove();
    if (state.messageEl) state.messageEl.classList?.remove("is-inline-editing");
    S.ceoEditResend = null;
    renderCeoEditResendBanner();
    syncCeoPrimaryButton();
}

function handleCeoEditResendClick(turnId, triggerEl = null) {
    const key = String(turnId || "").trim();
    if (!key) return;
    const messageEl = triggerEl && typeof triggerEl.closest === "function" ? triggerEl.closest(".message") : null;
    const busyReason = ceoHistoryEditBusyReason();
    if (busyReason) {
        showToast({ title: "当前不可编辑", text: busyReason, kind: "warn" });
        return;
    }
    if (activeSessionIsReadonly()) return;
    const sessionId = activeSessionId();
    const message = findCeoSnapshotMessageByTurnId(sessionId, key);
    if (!message) {
        showToast({ title: "无法编辑", text: "本地快照中未找到该消息，请刷新页面后重试。", kind: "warn" });
        return;
    }
    if (message?.can_edit_fork !== true) {
        // 陈旧快照兜底:服务端仍会复验,这里先行拦截给出可读提示。
        showToast({
            title: "无法编辑",
            text: "该消息当前不可编辑重发（其后创建的任务仍未跑完、非批次首条，或已超出最近 12 轮的可编辑窗口）。",
            kind: "warn",
            durationMs: 4200,
        });
        return;
    }
    if (S.ceoEditResend) exitCeoEditResendMode({ restoreDraft: true });
    enterCeoEditResendMode(message, key, messageEl);
}

function whenCeoWsOpen(timeoutMs = 10000) {
    return new Promise((resolve, reject) => {
        const socket = S.ceoWs;
        if (socket && socket.readyState === WebSocket.OPEN) {
            resolve();
            return;
        }
        if (!socket || socket.readyState !== WebSocket.CONNECTING) {
            reject(new Error("Connection is not ready"));
            return;
        }
        if (!Array.isArray(S.ceoWsOpenWaiters)) S.ceoWsOpenWaiters = [];
        let settled = false;
        const entry = { timer: 0 };
        entry.resolve = () => {
            if (settled) return;
            settled = true;
            window.clearTimeout(entry.timer);
            resolve();
        };
        entry.reject = (reason) => {
            if (settled) return;
            settled = true;
            window.clearTimeout(entry.timer);
            reject(reason instanceof Error ? reason : new Error(String(reason || "ws_closed")));
        };
        entry.timer = window.setTimeout(
            () => entry.reject(new Error("等待连接超时")),
            Math.max(1000, Number(timeoutMs) || 10000),
        );
        S.ceoWsOpenWaiters.push(entry);
    });
}

function settleCeoWsOpenWaiters(opened) {
    if (!Array.isArray(S.ceoWsOpenWaiters) || !S.ceoWsOpenWaiters.length) return;
    const waiters = S.ceoWsOpenWaiters.splice(0, S.ceoWsOpenWaiters.length);
    for (const waiter of waiters) {
        if (opened) waiter.resolve();
        else waiter.reject(new Error("连接已关闭"));
    }
}

// 等这条连接的**完整**握手快照落地。截断重发这类「先重连再发送」的时序里，
// 握手快照会把整页重建一次，而截断后的转录里还没有刚发的那条消息：先发后到就会
// 把乐观用户气泡整颗抹掉，后续 ceo.turn.patch 只补回合、不补用户气泡。
function whenCeoWsSnapshot(timeoutMs = 10000) {
    return new Promise((resolve, reject) => {
        const socket = S.ceoWs;
        if (!socket) {
            reject(new Error("Connection is not ready"));
            return;
        }
        if (socket.snapshotSeen) {
            resolve();
            return;
        }
        if (!Array.isArray(S.ceoWsSnapshotWaiters)) S.ceoWsSnapshotWaiters = [];
        let settled = false;
        const entry = { timer: 0 };
        entry.resolve = () => {
            if (settled) return;
            settled = true;
            window.clearTimeout(entry.timer);
            resolve();
        };
        entry.reject = (reason) => {
            if (settled) return;
            settled = true;
            window.clearTimeout(entry.timer);
            reject(reason instanceof Error ? reason : new Error(String(reason || "ws_closed")));
        };
        entry.timer = window.setTimeout(
            () => entry.reject(new Error("等待会话快照超时")),
            Math.max(1000, Number(timeoutMs) || 10000),
        );
        S.ceoWsSnapshotWaiters.push(entry);
    });
}

function settleCeoWsSnapshotWaiters(landed) {
    if (!Array.isArray(S.ceoWsSnapshotWaiters) || !S.ceoWsSnapshotWaiters.length) return;
    const waiters = S.ceoWsSnapshotWaiters.splice(0, S.ceoWsSnapshotWaiters.length);
    for (const waiter of waiters) {
        if (landed) waiter.resolve();
        else waiter.reject(new Error("连接已关闭"));
    }
}

async function submitCeoEditResend({ text = "", uploads = [] } = {}) {
    const state = S.ceoEditResend;
    if (!state) return false;
    const sessionId = String(state.sessionId || "").trim();
    if (!sessionId || sessionId !== activeSessionId()) {
        showToast({ title: "无法编辑", text: "会话已切换，已退出编辑模式。", kind: "warn" });
        exitCeoEditResendMode({ restoreDraft: false });
        renderCeoEditResendBanner();
        return false;
    }
    const normalizedText = String(text || "");
    const normalizedUploads = normalizeUploadList(uploads);
    if (!normalizedText.trim() && !normalizedUploads.length) return false;
    const busyReason = ceoHistoryEditBusyReason();
    if (busyReason) {
        showToast({ title: "当前不可发送", text: busyReason, kind: "warn" });
        return false;
    }
    S.ceoSessionBusy = true;
    renderCeoSessions();
    syncCeoPrimaryButton();
    let truncated = false;
    const restoreComposerPayload = () => {
        // 编辑框还在（截断前就失败）：回填行内框；截断后已经退出编辑，才回填底部输入区。
        if (S.ceoEditResend) {
            S.ceoEditResend.text = normalizedText;
            S.ceoEditResend.uploads = normalizedUploads;
            renderCeoInlineEditContent();
            return;
        }
        if (U.ceoInput) U.ceoInput.value = normalizedText;
        S.ceoUploads = normalizedUploads;
        renderPendingCeoUploads();
        syncCeoInputHeight();
        syncCeoPrimaryButton();
    };
    try {
        // 时序:关旧 WS → REST 截断 → 清本地轮状态 → 重连 → 等 open → 既有 WS 发送链。
        closeCeoWs();
        await ApiClient.truncateCeoSession(sessionId, { turn_id: String(state.turnId || "") });
        truncated = true;
        S.ceoQueuedFollowUps = { ...(S.ceoQueuedFollowUps || {}), [sessionId]: [] };
        renderQueuedCeoFollowUps(sessionId);
        clearCeoSessionSnapshotCache(sessionId);
        // 只收掉行内编辑框；底部输入区的草稿与附件不属于这次编辑，一律不动。
        exitCeoEditResendMode({ restoreDraft: false });
        resetCeoSessionState({ scrollToLatest: true });
        S.ceoSessionBusy = true;
        initCeoWs();
        await whenCeoWsOpen(10000);
        // 握手快照会整页重建一次，而截断后的转录里还没有这条新消息：先等完整快照落地
        // 再发，否则刚画的乐观气泡会被那一帧抹掉，而后续 turn.patch 只补回合、不补用户气泡，
        // 表现就是「重发后气泡消失，刷新才出现」。
        await whenCeoWsSnapshot(10000);
        const sent = sendImmediateCeoMessage({ text: normalizedText, uploads: normalizedUploads, scrollMode: "bottom" });
        if (!sent) {
            restoreComposerPayload();
            showToast({
                title: "已清空，请重新发送",
                text: "历史已截断，但新消息发送失败；内容已回填输入框，请再次点击发送。",
                kind: "warn",
                durationMs: 6000,
            });
        }
        return sent;
    } catch (e) {
        if (!truncated) {
            showToast({ title: "编辑重发失败", text: editForkErrorText(e), kind: "error", durationMs: 5200 });
            initCeoWs();
            return false;
        }
        // 截断已生效但重连/发送失败:内容回填输入框,用户可手动重发。
        restoreComposerPayload();
        initCeoWs();
        showToast({
            title: "已清空，请重新发送",
            text: "历史已截断，但新消息发送失败；内容已回填输入框，请再次点击发送。",
            kind: "warn",
            durationMs: 6000,
        });
        return false;
    } finally {
        S.ceoSessionBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
    }
}

async function handleCeoForkClick(turnId) {
    const key = String(turnId || "").trim();
    if (!key) return;
    const sessionId = activeSessionId();
    if (!sessionId) return;
    // Fork 不吃 ceoHistoryEditBusyReason()：那条守卫的语义是"回合在跑/转录缓存可能陈旧"，
    // 而 Fork 是只读前缀复制、源会话零变更，服务端 fork 端点也不查运行态。
    // 只留下 canCreateCeoSessions()（上传/暂停请求/会话目录操作在飞）这一道。
    if (typeof canCreateCeoSessions === "function" && !canCreateCeoSessions()) {
        showToast({ title: "当前不可新建", text: "请先等待当前上传、暂停请求或会话切换操作完成后再 Fork。", kind: "warn" });
        return;
    }
    S.ceoSessionCatalogBusy = true;
    renderCeoSessions();
    syncCeoPrimaryButton();
    try {
        const payload = await ApiClient.forkCeoSession(sessionId, { turn_id: key });
        // 与新建同一条：fork 应答里的 active_session_id 是新会话，本端操作要跟过去。
        const nextActiveId = applyCeoSessionsPayload(payload, { preferLocalActive: false });
        // Fork 出来的是新会话（与源会话同家族）：页签跟过去，用户才能看见它。
        setCeoSessionTab(S.activeSessionFamily, { pin: true });
        closeCeoWs();
        resetCeoSessionState({ scrollToLatest: true });
        const fork = payload?.fork && typeof payload.fork === "object" ? payload.fork : {};
        const newId = String(fork.session_id || nextActiveId || "").trim();
        if (newId) {
            // 被点击消息回填输入框(不自动发送);applyCeoSessionsPayload 已切好草稿上下文。
            setCeoComposerDraft(newId, {
                text: String(fork.composer?.text || ""),
                uploads: normalizeUploadList(fork.composer?.uploads),
            });
            restoreCeoComposerDraftForSession(newId);
            S.ceoSessionBusy = true;
            initCeoWs();
        }
        // 成功不再弹 toast：切到新会话 + 输入框里的原文就是回执，
        // 一层浮层只会盖住刚切好的会话列表。失败照旧要说话。
    } catch (e) {
        showToast({ title: "Fork 失败", text: editForkErrorText(e), kind: "error", durationMs: 5200 });
    } finally {
        S.ceoSessionCatalogBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
    }
}

// 首屏窗口化：全量消息可达数百条（渠道会话实测 771 条/4 万节点，整列重建
// 2-7s）；首帧只渲染尾部 N 条，向上滚动或锚点需要时再从内存数组补渲染分片。

// 用户「跟随最新」意图：true=贴底跟随；false=用户正在读历史，任何直播突变都不得
// 再动滚动位置。判定只认用户手势（滚轮/指针/触摸/键盘）引发的滚动——程序写
// scrollTop 触发的 scroll 事件不改变意图，这正是「上翻被反复拽回底部」的根因。
// 程序钉底(含 batch bottom 模式与图片异步 re-pin)派发的 scroll 绝不能重新武装
// 跟随；突变静默期之前的滚动事件一律不改意图位。

const CEO_FEED_SCROLL_UP_KEYS = new Set(["PageUp", "Home", "ArrowUp", "Up"]);

// 这次滚动会不会真的落到会话面：内层滚动容器（工具输出框、组代码框）还能吃掉
// 就轮不到会话面，已经滚到头才继续往外链。

// preserve 模式的滚动快照:贴底标志 + 上滚时的元素锚点 + 像素兜底。
// 旧实现是纯像素 clamp(min(prevTop, maxTop)):直播重建导致内容高度变化(展开的
// 分组被折叠、工具条撑高)时视口会跳变;锚点按「当前可见的 feed 子元素 + 元素内
// 偏移」还原,高度增减都稳定。用户原本贴底时视为跟随最新内容(聊天 stick-to-bottom),
// 不再被新产出的内容留在原地。
// 同一 key 的消息只该在 feed 里存在一份：快照恢复、promote、增量补渲染三条路
// 都可能把同一条用户消息送进来。key 由调用方按 turn_id/时间戳生成。
function ceoFeedMessageElementByKey(key = "") {
    const target = String(key || "").trim();
    if (!target || !U?.ceoFeed) return null;
    const children = Array.from(U.ceoFeed.children || []);
    return children.find((child) => {
        const value = ceoFeedElementDataKey(child) || String(child?.getAttribute?.("data-ceo-key") || "").trim();
        return value === target;
    }) || null;
}

function addMsg(text, role, { markdown = false, attachments = [], scrollMode = "preserve", sessionId = activeSessionId(), timestamp = "", usage = null, turnId = "", canEditFork = false, canForkReply = false, senderLabel = "", senderId = "", key = "" } = {}) {
    const messageKey = String(key || "").trim();
    if (messageKey) {
        const existing = ceoFeedMessageElementByKey(messageKey);
        if (existing) return existing;
    }
    return mutateCeoFeed(() => {
        const el = document.createElement("div");
        el.className = `message ${role}`;
        const voiceClip = role === "user" ? pickVoiceClip(attachments) : null;
        const voiceView = role === "user" ? stripVoiceTranscriptMarkers(text) : { text: String(text || ""), hasVoice: false };
        const displayText = role === "user" ? voiceView.text : String(text || "");
        const contentClass = markdown ? "msg-content markdown-content" : "msg-content";
        // 用户消息也做行内渲染：裸网址/文件路径要可点，其余仍是转义后的纯文本。
        const content = markdown ? renderMarkdown(displayText) : renderInlineMarkdown(displayText);
        const attachmentMarkup = renderStructuredChatAttachments(attachments, { sessionId });
        // 元信息行(发送/完成时间 + token 用量 + 复制按钮):时间仅在调用方提供数据
        // 时渲染,复制按钮只要有正文就跟着出现,两者显隐由 CSS 的 .meta-open 点击门控制。
        // 两颗动作按钮也挂在这一行、不吃点击门：Fork 排在读数左边（回复行），
        // 编辑排在读数右边（用户行）。有 meta 时用 message-stack 纵向包裹,
        // 保证这一行落在气泡下方而不是 flex 行内并排。
        const metaText = buildCeoMessageMetaText({ role, timestamp, usage, senderLabel });
        const copyMarkup = hasRenderableText(displayText) ? buildCeoBubbleCopyMarkup() : "";
        const forkMarkup = role === "user"
            ? ""
            : buildCeoAssistantForkMarkup({ turnId, canForkReply, sessionId });
        const editMarkup = role === "user"
            ? buildCeoUserMessageEditMarkup({ turnId, canEditFork, sessionId })
            : "";
        // 来源标签的完整 openid 只做 tooltip：气泡上显示编号/名字，不摊哈希。
        const metaTitle = String(senderId || "").trim();
        const metaMarkup = metaText || copyMarkup || forkMarkup || editMarkup
            ? `<div class="msg-meta">${forkMarkup}${metaText ? `<span class="msg-meta-text"${metaTitle ? ` title="${esc(metaTitle)}"` : ""}>${esc(metaText)}</span>` : ""}${copyMarkup}${editMarkup}</div>`
            : "";
        if (voiceClip) {
            el.innerHTML = `<div class="message-stack">${buildCeoVoiceBubbleMarkup(voiceClip, voiceView.text)}${attachmentMarkup}${metaMarkup}</div>`;
        } else if (role === "user" && (attachmentMarkup || metaMarkup)) {
            const textBubble = hasRenderableText(displayText)
                ? `<div class="${contentClass}">${content}</div>`
                : "";
            el.innerHTML = `<div class="message-stack">${textBubble}${attachmentMarkup}${metaMarkup}</div>`;
        } else if (metaMarkup) {
            el.innerHTML = `<div class="message-stack"><div class="${contentClass}">${content}${attachmentMarkup}</div>${metaMarkup}</div>`;
        } else {
            el.innerHTML = `<div class="${contentClass}">${content}${attachmentMarkup}</div>`;
        }
        const stamp = String(timestamp || "").trim();
        if (stamp) el.dataset.ceoTimestamp = stamp;
        if (messageKey) {
            if (typeof el.setAttribute === "function") el.setAttribute("data-ceo-key", messageKey);
            try { el.dataset.ceoKey = messageKey; } catch (error) { void error; }
        }
        ceoFeedAppendHost().appendChild(el);
        wireCeoVoiceBubble(el);
        icons();
        return el;
    }, { scrollMode });
}

function placeCeoUserBubbleByTimestamp(el, timestamp = "") {
    // inflight/preserved 回合携带的 user_messages 是"当前批次"而不是"刚刚发送"：批次里
    // 可能混着更早排队的消息，一律 append 会让旧提问冒到最新回复下面，读起来像用户重发。
    // 有可解析的原始时间戳时按时间落位到已渲染气泡之间；实时新输入没有时间戳，保持追加。
    const stamp = ceoMessageTimestampMs(timestamp);
    if (!Number.isFinite(stamp) || !el || !U || !U.ceoFeed || typeof U.ceoFeed.children === "undefined") return;
    const children = Array.from(U.ceoFeed.children || []);
    const anchor = children.find((child) => {
        if (child === el) return false;
        const other = ceoMessageTimestampMs(child?.dataset?.ceoTimestamp || "");
        return Number.isFinite(other) && other > stamp;
    });
    if (!anchor || anchor === el) return;
    try {
        U.ceoFeed.insertBefore(el, anchor);
    } catch (error) {
        void error;
    }
}



function resetCeoFeed() {
    if (!U.ceoFeed) return;
    if (typeof releaseCeoFeedResetSpacer === "function") releaseCeoFeedResetSpacer();
    // 脱离跟随时先撑住内容高度再清空：重建途中的强制布局否则会把 scrollTop 夹到接近 0。
    if (!(typeof holdCeoFeedResetHeight === "function" && holdCeoFeedResetHeight(U.ceoFeed))) {
        U.ceoFeed.replaceChildren();
    }
    S.ceoPendingTurns = [];
    S.ceoPausedArchiveTurns = {};
    // 旧内容的确认位置与高度跟着清掉：留着会让下一次 capture 拿一个属于旧内容的位置
    // 去救，目标不可达、位置卡住。
    if (typeof resetCeoFeedStablePosition === "function") resetCeoFeedStablePosition();
}

function ceoInflightTurnHasVisibleAssistantState(snapshot = null) {
    if (!snapshot || typeof snapshot !== "object") return false;
    const status = String(snapshot.status || "").trim().toLowerCase();
    const assistantText = String(snapshot.assistant_text || "").trim();
    const turnId = String(snapshot?.turn_id || "").trim();
    const turns = Array.isArray(snapshot?.turns) ? snapshot.turns : [];
    // 只有思考读数、正文还空的进行中帧也要建行：那一行就是这一跳的全部进度。
    const reasoning = normalizeCeoSnapshotReasoning(snapshot?.reasoning);
    return !!assistantText || !!turns.length || !!reasoning || status === "paused" || status === "error";
}

function ceoNeedsAssistantTurn(snapshot = null) {
    if (!snapshot || typeof snapshot !== "object") return false;
    const source = normalizeCeoTurnSource(snapshot?.source || "");
    const status = String(snapshot.status || "").trim().toLowerCase();
    return ceoInflightTurnHasVisibleAssistantState(snapshot) || status === "running";
}

const CEO_ASSISTANT_LOADING_LABEL = "正在处理中";
const CEO_ASSISTANT_LOADING_TEXTS = new Set([
    "处理中...",
    "正在处理中...",
    "正在请求 CEO 模型生成下一步响应...",
]);

function isCeoAssistantLoadingText(text = "") {
    const normalizedText = String(text || "").trim();
    return !!normalizedText && CEO_ASSISTANT_LOADING_TEXTS.has(normalizedText);
}

function syncCeoAssistantLoadingAria(textEl, label = "") {
    if (!textEl || typeof textEl.setAttribute !== "function" || typeof textEl.removeAttribute !== "function") return;
    const normalizedLabel = String(label || "").trim();
    if (normalizedLabel) {
        textEl.setAttribute("role", "status");
        textEl.setAttribute("aria-label", normalizedLabel);
        return;
    }
    textEl.removeAttribute("role");
    textEl.removeAttribute("aria-label");
}

function syncCeoTurnLoadingOnlyState(turn, isLoadingOnly = false) {
    const turnEl = turn?.el;
    if (!turnEl?.classList) return;
    if (isLoadingOnly) turnEl.classList.add("ceo-turn-loading-only");
    else turnEl.classList.remove("ceo-turn-loading-only");
}

function renderCeoAssistantLoadingMarkup() {
    return `<span class="assistant-loading-indicator interaction-step-icon is-spinning" aria-hidden="true"><span class="assistant-loading-ring"></span></span>`;
}

function renderCeoAssistantLoadingState(turn, label = CEO_ASSISTANT_LOADING_LABEL) {
    if (!turn?.textEl) return;
    turn.textEl.textContent = "";
    turn.textEl.innerHTML = renderCeoAssistantLoadingMarkup();
    turn.textEl.classList.add("pending");
    turn.textEl.classList.add("assistant-text-loading");
    turn.textEl.classList.remove("markdown-content");
    syncCeoAssistantLoadingAria(turn.textEl, label);
    syncCeoTurnLoadingOnlyState(turn, true);
    icons();
}

function renderCeoLiveStreamTextIntoTurn(turn) {
    if (!turn?.textEl) return;
    // pending 是「这行内容归直播车道」的标记：收尾 markdown、静默正文、已暂停都把它摘掉。
    // 没有这道闸门，旁白全部进轨之后的空 residual 会把那一份权威正文换成转圈。
    if (!turn.textEl.classList?.contains?.("pending")) return;
    // 流式文本一律走气泡车道（纯文本，ceo.reply.final 才换 markdown），不再挂进末位分组卡体。
    // 表情轮的正文不在轨道里，所以 residual 不会被它吸收；工具帧那一刻抓下来的正文记在回合上，
    // 下一段流式开始覆盖 latest_message 后垫在残段前面继续显示——中途文本不再闪一下就没。
    const text = ceoAssistantTextWithStickerSheetTurns(
        ceoLiveStreamResidual(turn, turn.lastExecutionTraceSummary),
        turn.stickerSheetStreamTexts
    );
    if (!text.trim()) {
        // 旁白都已经进轨：回到等待态。只在状态真的变化时重写 markup——
        // 这一句每帧都会跑到，而 loading markup 里带 <i data-lucide>，重写就牵动全文档图标扫描。
        if (!turn.textEl.classList?.contains?.("assistant-text-loading")) renderCeoAssistantLoadingState(turn);
        return;
    }
    // 同一段文本不重排：流式帧可能比实际字符变化更密。
    if (turn.liveStreamRenderedText === text
        && turn.textEl.classList?.contains?.("markdown-content")) return;
    turn.liveStreamRenderedText = text;
    turn.textEl.innerHTML = renderMarkdown(text);
    turn.textEl.classList.remove("assistant-text-loading");
    turn.textEl.classList.add("markdown-content");
    if (typeof syncCeoAssistantLoadingAria === "function") syncCeoAssistantLoadingAria(turn.textEl);
    if (typeof syncCeoTurnLoadingOnlyState === "function") syncCeoTurnLoadingOnlyState(turn, false);
}

// 流式帧可能比屏幕刷新还密：同一帧内的多个 delta 合并成一次渲染，最多推迟一帧。
// 收尾/final 路径仍直接调 renderCeoLiveStreamTextIntoTurn，保证终态立刻落地。
function scheduleCeoLiveStreamRender(turn) {
    if (!turn?.textEl) return;
    if (turn.liveStreamRenderQueued) return;
    turn.liveStreamRenderQueued = true;
    window.requestAnimationFrame(() => {
        turn.liveStreamRenderQueued = false;
        renderCeoLiveStreamTextIntoTurn(turn);
        // 渲染被推迟到帧末，滚动快照已经还原过；跟随最新时补一次钉底。
        // 用户在这半帧里拖走滚动条的不许再压回去：钉底前先看读数是不是已经被拿走，
        // 是就把跟随位摘掉（流式每帧续期的程序滚动窗口会把 scroll 事件吞掉，不能等它）。
        if (S.ceoFeedFollowLatest !== false && U?.ceoFeed) {
            if (typeof ceoFeedUserMovedFromProgrammaticTop === "function"
                && ceoFeedUserMovedFromProgrammaticTop(U.ceoFeed)) {
                setCeoFeedFollowLatest(false);
            } else if (typeof writeCeoFeedScrollTop === "function") {
                writeCeoFeedScrollTop(U.ceoFeed, U.ceoFeed.scrollHeight);
            } else {
                U.ceoFeed.scrollTop = U.ceoFeed.scrollHeight;
            }
        }
    });
}

function ceoLiveStreamResidual(turn, summary) {
    let residual = String(turn?.liveStreamText || "");
    if (!residual.trim()) return "";
    // 轨道上已渲染的文本（各组的正文）从 live 流里按
    // 出现位置删掉，剩下的才是真正还没进轨的尾巴。子串级删除对「间隙旁白、
    // 空白符差异」都不再断链；按轨道顺序找最早出现位置，
    // 避免 echo 场景删错新的那一段。
    const absorb = (text) => {
        const normalized = String(text || "").trim();
        if (!normalized) return;
        const index = residual.indexOf(normalized);
        if (index >= 0) {
            residual = residual.slice(0, index) + residual.slice(index + normalized.length);
        }
    };
    for (const turnItem of summary?.turns || []) {
        absorb(turnItem?.text);
    }
    return residual.trim();
}

function renderCeoAssistantTextIntoTurn(turn, text = "", { status = "" } = {}) {
    if (!turn?.textEl) return;
    const normalizedText = String(text || "").trim();
    const normalizedStatus = String(status || "").trim().toLowerCase();
    if (!normalizedText) {
        if (normalizedStatus === "paused") {
            turn.textEl.textContent = "已暂停";
            turn.textEl.classList.remove("pending");
            turn.textEl.classList.remove("markdown-content");
            turn.textEl.classList.remove("assistant-text-loading");
            syncCeoAssistantLoadingAria(turn.textEl);
            syncCeoTurnLoadingOnlyState(turn, false);
            return;
        }
        renderCeoAssistantLoadingState(turn);
        return;
    }
    if (normalizedStatus !== "paused" && normalizedStatus !== "error" && isCeoAssistantLoadingText(normalizedText)) {
        renderCeoAssistantLoadingState(turn, normalizedText);
        return;
    }
    turn.textEl.innerHTML = renderMarkdown(normalizedText);
    turn.textEl.classList.remove("pending");
    turn.textEl.classList.remove("assistant-text-loading");
    turn.textEl.classList.add("markdown-content");
    syncCeoAssistantLoadingAria(turn.textEl);
    syncCeoTurnLoadingOnlyState(turn, false);
}

// 折叠行读数：单条只读起点（`静默消息 01:01:33`），合并行读区间
// （`静默消息 01:01:33-16:56:59`）。区间跨日时两端都补 `MM/DD`，否则凌晨那一段会
// 读成一段倒退的时间；同日但不在今天时日期只印一次（`MM/DD 01:01:33-16:56:59`），
// 与单条折叠行「非今天补日期」的规则同源。时刻形状仍只由 `formatClock` 拼。
function ceoSilentLineText(firstValue, lastValue = "") {
    const first = String(firstValue || "").trim();
    if (!first) return "静默消息";
    const last = String(lastValue || "").trim();
    const from = parseClockDate(first);
    if (!last || last === first || !from) return `静默消息 ${formatCompactTime(first)}`;
    const to = parseClockDate(last);
    // 终点解析不出来时照实把原串摆上去：宁可读到一个坏时间，也不要假装只有一条。
    if (!to) return `静默消息 ${formatCompactTime(first)}-${formatCompactTime(last)}`;
    if (isSameClockDay(from, to)) {
        return `静默消息 ${formatClock(first, { withDate: !isSameClockDay(from, new Date()) })}-${formatClock(last)}`;
    }
    return `静默消息 ${formatClock(first, { withDate: true })}-${formatClock(last, { withDate: true })}`;
}

// 静默回合（模型调用 silent 工具）不外发，但正文与回合轨道是留给模型和运维的痕迹。
// 呈现方式：整条响应折成一行「静默消息 HH:MM:SS」+ 下箭头，这一行在气泡**外面**——
// 折叠时气泡整体不出现（不给它套一层壳），点开才露出正文、回合轨道与工具步骤。
// 不单独渲染静默原因：工具静默时正文本身就是 reason（finalize 取 accompanying_text or
// reason），再补一行会重复。折叠行用 DOM 节点 + textContent 装配，本文件没有 HTML
// 转义助手，拼进 innerHTML 等于开一个注入面。
function renderCeoSilentTurn(turn, { text = "", timestamp = "" } = {}) {
    if (!turn?.textEl || !turn?.el) return;
    const normalizedText = String(text || "").trim();
    turn.textEl.hidden = false;
    turn.textEl.classList.remove("pending");
    turn.textEl.classList.remove("assistant-text-loading");
    turn.textEl.innerHTML = normalizedText ? renderMarkdown(normalizedText) : "";
    syncCeoAssistantLoadingAria(turn.textEl);
    syncCeoTurnLoadingOnlyState(turn, false);
    turn.el.classList.add("ceo-silent-message");

    let line = turn.silentLineEl;
    if (!line) {
        line = document.createElement("button");
        line.type = "button";
        line.className = "ceo-silent-line";
        const label = document.createElement("span");
        label.className = "ceo-silent-label";
        const count = document.createElement("span");
        count.className = "ceo-silent-count";
        count.hidden = true;
        const rule = document.createElement("span");
        rule.className = "ceo-silent-rule";
        const caret = document.createElement("span");
        caret.className = "ceo-silent-caret";
        line.appendChild(label);
        line.appendChild(count);
        line.appendChild(rule);
        line.appendChild(caret);
        line.addEventListener("click", () => {
            const expanded = turn.el.classList.toggle("ceo-silent-expanded");
            line.setAttribute("aria-expanded", expanded ? "true" : "false");
            // 组内其余回合的显隐从组头的展开态派生，开合后重算一次即可。
            syncCeoSilentTurnGroups();
        });
        turn.el.insertBefore(line, turn.el.children[0] || null);
        turn.silentLineEl = line;
    }
    const clockAt = String(timestamp || turn.completedAt || "").trim();
    // 起点时刻留在 DOM 上：合并行的区间要读组头与末条各自的原始时刻，而折叠行
    // 文案是派生的——分组一旦解散（中间插进可见回合）还得能退回单条读数。
    if (line.dataset) line.dataset.silentAt = clockAt;
    const labelText = ceoSilentLineText(clockAt);
    if (line.children[0].textContent !== labelText) line.children[0].textContent = labelText;
    line.setAttribute("aria-expanded", turn.el.classList.contains("ceo-silent-expanded") ? "true" : "false");
}

// 待发送补充消息在工具批次边界接管本轮时的呈现：按正常结束画，只是没有最终正文。
// 不折叠、不补"已完成"这类机器文案；已经流出的中途文本与工具轨道原样留在回合里。
// 与静默回合的差别是语义：静默是模型选择不说，这里是被下一条输入接管。
function renderCeoInterruptedTurn(turn, { text = "" } = {}) {
    if (!turn?.textEl || !turn?.el) return;
    const normalizedText = String(text || "").trim();
    turn.textEl.hidden = false;
    turn.textEl.textContent = normalizedText;
    turn.textEl.classList.remove("pending");
    turn.textEl.classList.remove("assistant-text-loading");
    turn.textEl.classList.remove("markdown-content");
    if (normalizedText) {
        turn.textEl.innerHTML = renderMarkdown(normalizedText);
        turn.textEl.classList.add("markdown-content");
    }
    syncCeoAssistantLoadingAria(turn.textEl);
    syncCeoTurnLoadingOnlyState(turn, false);
}

// 相邻静默回合合并成一行：心跳/cron 连着一串静默时，每轮各占一行会把会话刷成一片
// 时间戳。只留第一轮的折叠行，读数改成「起点-最新」，行尾补「共N条」，其余回合整条
// 收进组内、不占高度。分组是纯派生态——不动 DOM 顺序、不动 data-ceo-key、折叠仍由各轮
// 自己的 ceo-silent-expanded 决定——所以任何一次重算都幂等；翻页补插、压缩线增删、
// 回合被丢弃引起的相邻关系变化，都靠重算收敛。
const CEO_SILENT_GROUP_MIN_SIZE = 2;

function ceoSilentLineEl(turnEl = null) {
    if (!turnEl?.classList?.contains?.("ceo-silent-message")) return null;
    for (const child of Array.from(turnEl.children || [])) {
        if (child?.classList?.contains?.("ceo-silent-line")) return child;
    }
    return null;
}

function ceoSilentLinePart(turnEl, partClass) {
    const line = ceoSilentLineEl(turnEl);
    if (!line) return null;
    for (const part of Array.from(line.children || [])) {
        if (part?.classList?.contains?.(partClass)) return part;
    }
    return null;
}

function ceoSilentGroupCountEl(turnEl = null) {
    return ceoSilentLinePart(turnEl, "ceo-silent-count");
}

// 折叠行读数按轮自己的时刻重算。只在真变了才写：这个函数跑在每个批次尾巴上，无谓的
// textContent 赋值会换掉文本节点，白触发一轮样式与布局。
function writeCeoSilentLineText(turnEl, text) {
    const labelEl = ceoSilentLinePart(turnEl, "ceo-silent-label");
    if (!labelEl) return;
    if (labelEl.textContent !== text) labelEl.textContent = text;
}

function ceoSilentTurnClock(turnEl = null) {
    const line = ceoSilentLineEl(turnEl);
    return String(line?.dataset?.silentAt || "").trim();
}

function syncCeoSilentTurnGroups() {
    const host = typeof ceoFeedAppendHost === "function" ? ceoFeedAppendHost() : U.ceoFeed;
    if (!host || !host.children) return;
    const children = Array.from(host.children || []);
    const runs = [];
    let run = [];
    children.forEach((child) => {
        if (child?.classList?.contains?.("ceo-silent-message")) {
            run.push(child);
            return;
        }
        if (run.length) runs.push(run);
        run = [];
    });
    if (run.length) runs.push(run);
    // 每轮这一遍要读成什么，先算完再动 DOM：复位那一遍就要把组头的区间写好，否则
    // 一个批次里组头会被写两次（区间→单点→区间），白触发两轮布局。
    const labels = new Map();
    runs.forEach((members) => {
        if (members.length < CEO_SILENT_GROUP_MIN_SIZE) return;
        const head = members[0];
        // 区间读「第一条的起点 - 组内最新的那一条」：末条就是 DOM 里的最后一个成员。
        labels.set(head, ceoSilentLineText(ceoSilentTurnClock(head), ceoSilentTurnClock(members[members.length - 1])));
    });
    // 先全量复位再按本次扫描重建：上一轮的分组可能已过期（中间插进了分隔线、
    // 成员被移除，或组头后来才补上）。组头自身的展开态不动，它是开合的唯一真相。
    // 读数在这一遍就按本次扫描落定：组头读区间，其余读自己的起点——分组解散后
    // 还留着「起点-最新」就是说过期的话。
    children.forEach((child) => {
        child?.classList?.remove?.("ceo-silent-group-head");
        child?.classList?.remove?.("ceo-silent-group-member");
        child?.classList?.remove?.("ceo-silent-group-open");
        const countEl = ceoSilentGroupCountEl(child);
        if (!countEl) return;
        writeCeoSilentLineText(child, labels.get(child) || ceoSilentLineText(ceoSilentTurnClock(child)));
        if (countEl.textContent) countEl.textContent = "";
        if (!countEl.hidden) countEl.hidden = true;
    });
    runs.forEach((members) => {
        if (members.length < CEO_SILENT_GROUP_MIN_SIZE) return;
        const [head, ...rest] = members;
        const open = !!head.classList?.contains?.("ceo-silent-expanded");
        head.classList?.add?.("ceo-silent-group-head");
        const countEl = ceoSilentGroupCountEl(head);
        if (countEl) {
            const label = `· 共${members.length}条`;
            if (countEl.textContent !== label) countEl.textContent = label;
            countEl.hidden = false;
        }
        rest.forEach((member) => {
            member.classList?.add?.("ceo-silent-group-member");
            member.classList?.toggle?.("ceo-silent-group-open", open);
        });
    });
}

// --- 思维链实时行（正文下方一行）--------------------------------------------------
// 为什么需要它：xhigh 档一跳能想 84 秒而界面只有一个转圈（实测 3,037 output 中 2,591
// token 是不可见思考）。这一行折叠时只占一行：耗时 + 思考 token + 最新一行；展开才给
// 固定高度的滚动窗。全文只活在内存里，回合结束即弃，所以历史行不再带展开能力。
function ensureCeoThinkingLineEl(turn) {
    if (turn?.thinkingLineEl?.isConnected) return turn.thinkingLineEl;
    if (!turn?.el) return null;
    const line = document.createElement("div");
    line.className = "ceo-thinking-line";
    line.hidden = true;
    const head = document.createElement("div");
    head.className = "ceo-thinking-line-head";
    const meta = document.createElement("span");
    meta.className = "ceo-thinking-line-meta";
    const tail = document.createElement("span");
    tail.className = "ceo-thinking-line-tail";
    const pane = document.createElement("div");
    pane.className = "ceo-thinking-line-pane";
    pane.setAttribute("role", "log");
    pane.hidden = true;
    pane.addEventListener("scroll", () => {
        // 用户手动上滑就停止自动跟随，滑回底部再恢复：滚动位置归用户，渲染层不抢。
        const nearTail = pane.scrollHeight - pane.scrollTop - pane.clientHeight <= 4;
        if (turn.thinkingFollowTail && !nearTail) {
            // 这个窗是渲染层自己钉着尾巴的：用户把它滚开就是在说「别再替我滚」。
            // 会话面同理——跟随位不摘的话，每一帧思考都会把整页拽回最下方，而这个窗
            // 就在那一页里，用户在窗里读到的位置跟着一起跑，等于哪儿都读不成。
            if (typeof stopCeoFeedViewportHold === "function") stopCeoFeedViewportHold();
            if (typeof setCeoFeedFollowLatest === "function") setCeoFeedFollowLatest(false);
        }
        turn.thinkingFollowTail = nearTail;
    });
    if (turn.thinkingExpandable === false) {
        // 历史行不给展开能力：思考全文从不落盘，那一格只有读数。
        line.classList.add("is-final");
    } else {
        // 整行头就是开关，不设独立按钮：折叠态只有一行，按钮要么占宽要么叠在行尾，
        // 两种都把"一行"撑成两格。aria-expanded 是状态位，也是 CSS 的 cursor 判据。
        head.setAttribute("role", "button");
        head.setAttribute("tabindex", "0");
        head.setAttribute("aria-expanded", "false");
        head.title = "点击展开思维链";
        const toggle = () => {
            const expanded = head.getAttribute("aria-expanded") !== "true";
            head.setAttribute("aria-expanded", expanded ? "true" : "false");
            head.title = expanded ? "点击收起思维链" : "点击展开思维链";
            pane.hidden = !expanded;
            line.classList.toggle("is-expanded", expanded);
            if (expanded) {
                turn.thinkingFollowTail = true;
                pane.scrollTop = pane.scrollHeight;
            }
        };
        head.addEventListener("click", toggle);
        head.addEventListener("keydown", (event) => {
            if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                toggle();
            }
        });
    }
    head.appendChild(meta);
    head.appendChild(tail);
    line.appendChild(head);
    line.appendChild(pane);
    // 思考行排在工具条之后：这一跳是"先调工具、再读结果"的，实时行压在工具上面
    // 会让工具看着像后发生的。收起态最终落到的每轮读数（task-trace-round-thinking）
    // 本来也在工具条下方，两处顺序由此一致。没有工具条时退回正文之后。
    const host = turn.flowEl?.parentElement || turn.textEl?.parentElement || turn.el;
    const anchor = turn.flowEl
        ? (turn.flowEl.nextElementSibling || null)
        : (turn.textEl?.nextElementSibling || null);
    host.insertBefore(line, anchor);
    turn.thinkingLineEl = line;
    turn.thinkingHeadEl = head;
    turn.thinkingMetaEl = meta;
    turn.thinkingTailEl = tail;
    turn.thinkingPaneEl = pane;
    turn.thinkingFollowTail = true;
    return line;
}

// 思考读数的唯一文案口径：前门气泡那一行与节点详情每轮那一行都从这里取，改措辞两面一起变。
// token 是估算：provider 的 usage 只在流尾给，不少网关连 reasoning_tokens 都不报，所以估算值
// 一律带 `~`；只有上报过的真值才不带。两个口径都没上报时这一段不印，不补 0。
function thinkingReadingParts({ seconds = 0, chars = 0, estTokens = 0, reportedTokens = 0 } = {}) {
    const parts = [];
    if (Number(seconds) > 0) parts.push(`思考 ${formatElapsedDuration(seconds)}`);
    const reported = Number(reportedTokens) || 0;
    if (reported > 0) {
        parts.push(`${formatTokenCount(reported)} tok`);
        return parts;
    }
    const tokens = Number(estTokens) || Math.round(Number(chars) / 4);
    if (tokens > 0) parts.push(`~${formatTokenCount(tokens)} tok`);
    return parts;
}

function renderCeoThinkingLineIntoTurn(turn) {
    if (!turn?.el) return;
    const text = String(turn.reasoningText || "");
    const seconds = Number(turn.reasoningSeconds || 0);
    const chars = Number(turn.reasoningChars || 0);
    const estTokens = Number(turn.reasoningEstTokens || 0);
    if (!text.trim() && !seconds && !chars) {
        if (turn.thinkingLineEl) turn.thinkingLineEl.hidden = true;
        return;
    }
    const line = ensureCeoThinkingLineEl(turn);
    if (!line) return;
    line.hidden = false;
    turn.thinkingMetaEl.textContent = thinkingReadingParts({
        seconds,
        chars,
        estTokens,
        reportedTokens: Number(turn.reasoningTokensReported || 0),
    }).join(" · ");
    const lines = text.replace(/\s+$/, "").split("\n");
    turn.thinkingTailEl.textContent = lines[lines.length - 1] || "";
    turn.thinkingTailEl.title = lines[lines.length - 1] || "";
    if (turn.thinkingPaneEl.textContent !== text) {
        // 思考窗是封顶滚动容器：整段重写 textContent 会把内容高度瞬间压到 0、浏览器随之
        // 把 scrollTop 归零。用户往上翻着看时（thinkingFollowTail 为假）必须原位留住。
        if (typeof setTextContentPreservingScroll === "function") {
            setTextContentPreservingScroll(turn.thinkingPaneEl, text);
        } else {
            turn.thinkingPaneEl.textContent = text;
        }
        if (turn.thinkingFollowTail && !turn.thinkingPaneEl.hidden) {
            turn.thinkingPaneEl.scrollTop = turn.thinkingPaneEl.scrollHeight;
        }
    }
}

function applyCeoReasoningDelta(payload = {}, { sessionId = activeSessionId() } = {}) {
    const key = String(sessionId || "").trim();
    const turnId = normalizeCeoTurnId(payload?.turn_id || "");
    if (!key || key !== activeSessionId() || !payload || typeof payload !== "object") return false;
    const delta = String(payload.delta || "");
    const attempt = Number(payload.attempt || 0);
    const seq = Number(payload.seq || 0);
    if (!delta) return false;
    // 暂停确认之后才到的思维链尾巴：这一轮已经收尾，不能为一个已暂停的 turn 重建实时回合。
    if (turnId && isCeoPausedTurnId(key, turnId)) return false;
    const turn = ensureActiveCeoTurn({
        source: String(payload.source || "user").trim().toLowerCase() || "user",
        turnId,
    });
    if (!turn) return false;
    if (Number(turn.reasoningAttempt || 0) !== attempt) {
        // 新的一段（同跳重发或换链降级）：整段重来，绝不与上一发拼接。
        turn.reasoningAttempt = attempt;
        turn.reasoningText = "";
        turn.reasoningLastSeq = 0;
    }
    if (seq && Number(turn.reasoningLastSeq || 0) >= seq) return false;
    turn.reasoningLastSeq = seq;
    turn.reasoningText = `${turn.reasoningText || ""}${delta}`;
    turn.reasoningChars = Number(payload.chars || 0);
    turn.reasoningEstTokens = Number(payload.est_tokens || 0);
    turn.reasoningSeconds = Number(payload.seconds || 0);
    mutateCeoFeed(() => renderCeoThinkingLineIntoTurn(turn), { scrollMode: "preserve" });
    return true;
}

function applyCeoThinkingFromInflightSnapshot(turn, raw = null) {
    // 重连时只有这份有界读数：思考帧是 append-only，错过的那几帧不补，
    // 但耗时/体量/最后一行必须立刻回到界面上。
    if (!turn) return;
    const reasoning = normalizeCeoSnapshotReasoning(raw);
    if (!reasoning) {
        if (turn.thinkingLineEl) turn.thinkingLineEl.hidden = true;
        return;
    }
    const attempt = Number(reasoning.attempt || 0);
    if (Number(turn.reasoningAttempt || 0) !== attempt) {
        turn.reasoningAttempt = attempt;
        turn.reasoningText = reasoning.tail_line || "";
    } else if (!String(turn.reasoningText || "").trim()) {
        turn.reasoningText = reasoning.tail_line || "";
    }
    turn.reasoningSeconds = reasoning.seconds;
    turn.reasoningChars = reasoning.chars;
    turn.reasoningEstTokens = reasoning.est_tokens;
    renderCeoThinkingLineIntoTurn(turn);
}

function renderCeoThinkingSummaryFromSnapshot(hostEl, thinking = null) {
    // 历史行只给读数、不给展开：思考全文从不落盘，能恢复的是"它想了多久、多大体量"。
    if (!(hostEl instanceof HTMLElement) || !thinking || typeof thinking !== "object") return;
    const reported = Number(thinking.tokens || 0);
    const seconds = Number(thinking.seconds || 0);
    const chars = Number(thinking.chars || 0);
    if (!seconds && !chars && !reported) return;
    const textEl = hostEl.querySelector(".assistant-text") || hostEl.querySelector(".msg-content") || hostEl;
    const anchorParent = textEl.parentElement || hostEl;
    const fakeTurn = {
        el: hostEl,
        textEl,
        thinkingExpandable: false,
        reasoningText: " ",
        reasoningSeconds: seconds,
        reasoningChars: chars,
        reasoningEstTokens: Number(thinking.est_tokens || 0),
        reasoningTokensReported: reported,
    };
    renderCeoThinkingLineIntoTurn(fakeTurn);
    if (fakeTurn.thinkingLineEl) {
        if (anchorParent !== hostEl && fakeTurn.thinkingLineEl.parentElement === hostEl) {
            anchorParent.insertBefore(fakeTurn.thinkingLineEl, textEl.nextSibling || null);
        }
    }
}

function clearCeoReplyDeltaBuffer(sessionId = "", { turnId = "" } = {}) {    const key = String(sessionId || "").trim();
    if (!key) return false;
    const current = S.ceoReplyDeltaBuffers && typeof S.ceoReplyDeltaBuffers === "object"
        ? S.ceoReplyDeltaBuffers[key]
        : null;
    if (!current || typeof current !== "object") return false;
    const expectedTurnId = normalizeCeoTurnId(turnId);
    const currentTurnId = normalizeCeoTurnId(current?.turnId || "");
    if (expectedTurnId && currentTurnId && expectedTurnId !== currentTurnId) return false;
    const next = { ...(S.ceoReplyDeltaBuffers || {}) };
    delete next[key];
    S.ceoReplyDeltaBuffers = next;
    if (!Object.keys(next).length && S.ceoReplyDeltaFrameId) {
        cancelAnimationFrame(S.ceoReplyDeltaFrameId);
        S.ceoReplyDeltaFrameId = 0;
    }
    return true;
}

function flushCeoReplyDeltaBuffers() {
    const buffered = S.ceoReplyDeltaBuffers && typeof S.ceoReplyDeltaBuffers === "object"
        ? { ...S.ceoReplyDeltaBuffers }
        : {};
    S.ceoReplyDeltaBuffers = {};
    S.ceoReplyDeltaFrameId = 0;
    const entries = Object.entries(buffered);
    if (!entries.length) return;
    entries.forEach(([sessionId, payload]) => {
        const normalizedSessionId = String(sessionId || "").trim();
        if (!normalizedSessionId || !payload || typeof payload !== "object") return;
        const source = normalizeCeoTurnSource(payload?.source || "user");
        const turnId = normalizeCeoTurnId(payload?.turnId || "");
        const text = String(payload?.text || "");
        // 暂停确认后仍在路上的正文增量：不建回合、也不把已清空的 inflight 写回 running。
        if (turnId && isCeoPausedTurnId(normalizedSessionId, turnId)) return;
        if (normalizedSessionId === activeSessionId()) {
            const isNewTurnBubble = !getActiveCeoTurn(source, turnId);
            const turn = ensureActiveCeoTurn({ source, turnId });
            if (turn?.textEl) {
                mutateCeoFeed(() => {
                    if (turnId) turn.turnId = turnId;
                    syncCeoTurnElementKey(turn);
                    if (source) turn.source = source;
                    turn.liveStreamText = text;
                    // 新的一段正文开始 = 上一批工具已经说完，下一批工具另起宿主。
                    turn.liveToolBatchOpen = false;
                    turn.liveToolBatchStepEl = null;
                    // 全文档 lucide 扫描只在真要新建气泡（带未实例化图标）的这一帧付；
                    // 每帧都扫一遍会把这一车道压到出帧节奏以下，表现为整页卡住不能滚。
                    if (isNewTurnBubble) icons();
                    scheduleCeoLiveStreamRender(turn);
                }, { scrollMode: "preserve" });
            }
        }
        patchCeoSessionSnapshotCache(normalizedSessionId, (entry) => {
            const inflightTurn = normalizeCeoSnapshotInflight(entry?.inflight_turn) || {};
            return {
                ...(entry || {}),
                inflight_turn: {
                    ...inflightTurn,
                    source: source || String(inflightTurn?.source || "").trim().toLowerCase() || "user",
                    turn_id: turnId || inflightTurn?.turn_id || "",
                    status: String(inflightTurn?.status || "running").trim().toLowerCase() || "running",
                    assistant_text: text,
                    assistant_stream_seq: Number(payload?.seq || 0),
                },
            };
        });
    });
}

function queueCeoReplyDelta(payload = {}, { sessionId = activeSessionId() } = {}) {
    const key = String(sessionId || "").trim();
    if (!key || !payload || typeof payload !== "object") return false;
    const seq = Number(payload?.seq || 0);
    const current = S.ceoReplyDeltaBuffers && typeof S.ceoReplyDeltaBuffers === "object"
        ? S.ceoReplyDeltaBuffers[key]
        : null;
    const currentSeq = Number(current?.seq || 0);
    // seq 是会话级单调自增的，但运行时一重启它就从头再数，而页面缓冲里还留着上一个回合
    // 的高 seq。只比 seq 会把重启后新回合的每一帧静默丢掉（回合在跑、气泡一直空）。
    // 换了回合就整块接管，不比序号；同一回合内才用"序号必须递增"防乱序回退。
    const incomingTurnId = normalizeCeoTurnId(payload?.turn_id || payload?.turnId || "");
    const bufferTurnId = normalizeCeoTurnId(current?.turnId || "");
    const turnChanged = !!(incomingTurnId && bufferTurnId && incomingTurnId !== bufferTurnId);
    if (current && !turnChanged && currentSeq > seq) return false;
    S.ceoReplyDeltaBuffers = {
        ...(S.ceoReplyDeltaBuffers || {}),
        [key]: {
            sessionId: key,
            turnId: normalizeCeoTurnId(payload?.turn_id || payload?.turnId || ""),
            source: normalizeCeoTurnSource(payload?.source || "user"),
            text: String(payload?.text || ""),
            seq,
        },
    };
    if (!S.ceoReplyDeltaFrameId) {
        S.ceoReplyDeltaFrameId = requestAnimationFrame(() => flushCeoReplyDeltaBuffers());
    }
    return true;
}

// --- 回合展开意图层 ---------------------------------------------------------------
// 折叠态不能只活在 DOM 上：renderCeoTurnsIntoTurn 每次整段重建，capture 只能看到
// 「当前长什么样」，分不清默认展开与用户要求。这里按 turnId 记「用户改过什么」，
// 渲染时先画默认值，再按意图覆盖；程序恢复写入用 WeakMap 屏蔽，不落成用户意图。
// 同一范式见会话菜单 S.ceoSessionMenuOpenId 与任务卡 S.taskCardMenuOpenId。
const CEO_EXPANSION_MAX_TURNS = 200;
const CEO_EXPANSION_WRITE_GUARD = new WeakMap();

function ceoExpansionStore({ create = true } = {}) {
    // 测试与极早启动阶段可能没有 ApiClient：只认已落地的 S.activeSessionId，
    // 认不出会话就不记意图（宁可回到默认折叠，也不跨会话串态）。
    const sessionId = String(S.activeSessionId || "").trim()
        || (typeof ApiClient !== "undefined" && typeof ApiClient?.getActiveSessionId === "function"
            ? String(ApiClient.getActiveSessionId() || "").trim()
            : "");
    if (!sessionId) return null;
    if (!S.ceoExpansion || typeof S.ceoExpansion !== "object") {
        if (!create) return null;
        S.ceoExpansion = {};
    }
    if (!S.ceoExpansion[sessionId] || typeof S.ceoExpansion[sessionId] !== "object") {
        if (!create) return null;
        S.ceoExpansion[sessionId] = {};
    }
    return S.ceoExpansion[sessionId];
}

function ceoTurnExpansionKey(turn) {
    const turnId = String(normalizeCeoTurnId(turn?.turnId || "") || "").trim();
    if (turnId) return turnId;
    // 历史回合没有 turnId：用消息级稳定 key（feed 渲染给每行都带 data-ceo-key）。
    const elementKey = String(turn?.el?.dataset?.ceoKey || "").trim();
    return elementKey ? `el:${elementKey}` : "";
}

function getTurnExpansion(turn) {
    const key = ceoTurnExpansionKey(turn);
    if (!key) return null;
    const store = ceoExpansionStore({ create: false });
    const entry = store?.[key];
    return entry && typeof entry === "object" ? entry : null;
}

function ensureTurnExpansion(turn) {
    const key = ceoTurnExpansionKey(turn);
    if (!key) return null;
    const store = ceoExpansionStore();
    if (!store) return null;
    if (!store[key] || typeof store[key] !== "object") {
        store[key] = { steps: {}, tools: {}, updatedAt: 0 };
    }
    store[key].updatedAt = Date.now();
    return store[key];
}

function pruneCeoExpansionState() {
    const store = ceoExpansionStore({ create: false });
    if (!store) return;
    const keys = Object.keys(store);
    if (keys.length <= CEO_EXPANSION_MAX_TURNS) return;
    keys
        .sort((a, b) => Number(store[a]?.updatedAt || 0) - Number(store[b]?.updatedAt || 0))
        .slice(0, keys.length - CEO_EXPANSION_MAX_TURNS)
        .forEach((key) => { delete store[key]; });
}

function recordFlowExpansion(turn, open) {
    const entry = ensureTurnExpansion(turn);
    if (!entry) return null;
    entry.flow = !!open;
    pruneCeoExpansionState();
    return entry;
}

function recordStepExpansion(turn, traceKey, open) {
    const key = String(traceKey || "").trim();
    const entry = ensureTurnExpansion(turn);
    if (!key || !entry) return null;
    if (!entry.steps || typeof entry.steps !== "object") entry.steps = {};
    entry.steps[key] = !!open;
    pruneCeoExpansionState();
    return entry;
}

function setExpansionState(el, open) {
    if (!el) return;
    const next = !!open;
    if (el.open === next) return;
    CEO_EXPANSION_WRITE_GUARD.set(el, next);
    el.open = next;
}

function handleCeoExpansionToggle(turn, target) {
    if (!turn || !target) return false;
    // 每个程序写只消费一次：事件到达即摘掉记录，残留不会把下一次用户操作吞掉。
    const guarded = CEO_EXPANSION_WRITE_GUARD.get(target);
    if (guarded !== undefined) {
        CEO_EXPANSION_WRITE_GUARD.delete(target);
        if (guarded === !!target.open) return false;
    }
    if (turn.flowEl && target === turn.flowEl) {
        recordFlowExpansion(turn, !!target.open);
        return true;
    }
    if (target.classList?.contains?.("task-trace-step")) {
        const traceKey = String(target.dataset?.traceKey || "").trim();
        if (traceKey) {
            recordStepExpansion(turn, traceKey, !!target.open);
            return true;
        }
    }
    return false;
}

function bindCeoExpansionIntent(turn) {
    const host = turn?.el;
    if (!host || host.ceoExpansionBound) return;
    if (typeof host.addEventListener !== "function") return;
    host.ceoExpansionBound = true;
    // toggle 不冒泡，只能挂在祖先的捕获阶段；flow 与组 details 都在这棵子树里。
    host.addEventListener("toggle", (event) => {
        handleCeoExpansionToggle(turn, event?.target || null);
    }, true);
}

function recordToolExpansion(turn, callKey, expanded) {
    const key = String(callKey || "").trim();
    const entry = ensureTurnExpansion(turn);
    if (!key || !entry) return null;
    if (!entry.tools || typeof entry.tools !== "object") entry.tools = {};
    if (expanded) {
        // 与在飞/账本现有的「一次只开一颗」同义：整批只保留一个调用。
        entry.tools = { [key]: true };
    } else {
        delete entry.tools[key];
    }
    pruneCeoExpansionState();
    return entry;
}

function ceoTurnFromElement(el) {
    const turnEl = el && typeof el.closest === "function" ? el.closest(".ceo-turn-message") : null;
    return turnEl?.__ceoTurn || el?.__ceoTurn || null;
}

// 账本 chip 的点击走 node-detail 的 setTraceRoundActiveTool；只有用户点击（reason=user）
// 才写意图，程序恢复（restore）不写。
function ceoTraceRoundToolIntentHook(roundHost, toolKey, { reason = "restore", previousToolKey = "" } = {}) {
    if (reason !== "user") return;
    const turn = ceoTurnFromElement(roundHost);
    if (!turn) return;
    const chips = Array.from(roundHost?.querySelectorAll?.(".task-trace-round-chip") || []);
    const normalizedToolKey = String(toolKey || "").trim();
    const targetToolKey = normalizedToolKey || String(previousToolKey || "").trim();
    const chip = chips.find((candidate) => String(candidate?.dataset?.toolKey || "").trim() === targetToolKey);
    const callKey = ceoToolCallKey(chip?.dataset?.toolCallId || "");
    chips.forEach((candidate) => {
        if (!candidate?.livePanelEl) return;
        candidate.dataset.outputExpanded = String(candidate.dataset.toolKey || "").trim() === normalizedToolKey ? "true" : "false";
    });
    if (!callKey) return;
    recordToolExpansion(turn, callKey, !!normalizedToolKey);
}

// 程序恢复面板开合：只改 DOM，不写意图（用户入口是 toggleCeoToolStepOutput）。
function setToolPanelExpanded(chip, expanded) {
    if (!(chip instanceof HTMLElement)) return;
    const next = expanded ? "true" : "false";
    if (chip.dataset.outputExpanded === next) return;
    chip.dataset.outputExpanded = next;
    if (next === "true") collapseSiblingCeoToolPanels(chip);
    syncCeoToolStepOutput(chip);
}

// 用户点开的面板要让它的宿主可见：组与流程框没有用户表态时临时打开（不写意图），
// 用户明确折叠过的不强行打开。
function ensureExpansionVisible(turn, el) {
    if (!turn || !el) return;
    const intent = getTurnExpansion(turn);
    const stepEl = typeof el.closest === "function" ? el.closest(".task-trace-step") : null;
    if (stepEl) {
        const traceKey = String(stepEl?.dataset?.traceKey || "").trim();
        const value = traceKey ? intent?.steps?.[traceKey] : undefined;
        if (typeof value !== "boolean" && !stepEl.open) setExpansionState(stepEl, true);
    }
    const flowValue = intent?.flow;
    if (turn.flowEl && typeof flowValue !== "boolean" && !turn.flowEl.open) {
        setExpansionState(turn.flowEl, true);
    }
}

function applyCeoExpansionIntent(turn) {
    if (!turn?.listEl) return;
    const intent = getTurnExpansion(turn);
    if (turn.flowEl && typeof intent?.flow === "boolean") {
        setExpansionState(turn.flowEl, intent.flow);
    }
    Array.from(turn.listEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
        const traceKey = String(stepEl?.dataset?.traceKey || "").trim();
        if (!traceKey) return;
        const value = intent?.steps?.[traceKey];
        if (typeof value === "boolean") setExpansionState(stepEl, value);
    });
    const tools = intent?.tools && typeof intent.tools === "object" ? intent.tools : {};
    const wantedCallKey = Object.keys(tools).find((key) => tools[key]) || "";
    if (!wantedCallKey) return;
    // 在飞条带优先：交接期同一次调用两边都在，账本那一颗本来就被 liveKeys 藏着。
    const liveChip = ceoLiveToolRounds(turn)
        .flatMap((roundEl) => Array.from(ceoLiveToolStripOf(roundEl)?.children || []))
        .find((item) => ceoToolCallKey(item?.dataset?.toolCallId || "") === wantedCallKey);
    if (liveChip) {
        setToolPanelExpanded(liveChip, true);
        ensureExpansionVisible(turn, liveChip);
        return;
    }
    // 账本条带：按 tool_call_id 前缀认同一颗 chip，恢复它自己的 toolKey。
    Array.from(turn.listEl.querySelectorAll(".task-trace-round-tools") || []).forEach((host) => {
        const chips = Array.from(host.querySelectorAll?.(".task-trace-round-chip") || []);
        const chip = chips.find((candidate) => ceoToolCallKey(candidate?.dataset?.toolCallId || "") === wantedCallKey);
        const toolKey = String(chip?.dataset?.toolKey || "").trim();
        if (!chip || !toolKey) return;
        if (typeof setTraceRoundActiveTool === "function") {
            setTraceRoundActiveTool(host, toolKey, { reason: "restore" });
        }
        ensureExpansionVisible(turn, chip);
    });
}

function syncCeoLedgerToolShadows(turn) {
    if (!turn?.listEl) return;
    const liveKeys = new Set();
    if (turn.liveToolBatchOpen) {
        ceoLiveToolChips(turn).forEach((item) => {
            if (item?.hidden) return;
            const key = ceoToolCallKey(item?.dataset?.toolCallId);
            if (key) liveKeys.add(key);
        });
    }
    Array.from(turn.listEl.querySelectorAll?.(".task-trace-round-tools") || []).forEach((hostEl) => {
        const chips = Array.from(hostEl.querySelectorAll?.(".task-trace-round-chip") || []);
        let hiddenCount = 0;
        chips.forEach((chip) => {
            const key = ceoToolCallKey(chip?.dataset?.toolCallId || "");
            const hidden = !!key && liveKeys.has(key);
            if (chip.hidden !== hidden) chip.hidden = hidden;
            if (hidden) hiddenCount += 1;
        });
        const hideHost = chips.length > 0 && hiddenCount === chips.length;
        if (hostEl.hidden !== hideHost) hostEl.hidden = hideHost;
        const groupEl = typeof hostEl.closest === "function" ? hostEl.closest(".task-trace-round-group") : null;
        const holdsLiveRows = !!(groupEl && turn.liveToolStepsEl
            && typeof groupEl.contains === "function"
            && groupEl.contains(turn.liveToolStepsEl));
        groupEl?.classList?.toggle?.("is-tool-shadowed", hideHost && !holdsLiveRows);
    });
}

function applyCeoExpansionIntentToCreated(turn, createdGroups = [], createdTools = []) {
    const intent = getTurnExpansion(turn);
    createdGroups.forEach((group) => {
        const traceKey = String(group?.dataset?.traceKey || "").trim();
        const value = traceKey ? intent?.steps?.[traceKey] : undefined;
        if (typeof value === "boolean") setExpansionState(group, value);
    });
    const wantedCallKey = Object.keys(intent?.tools || {}).find((key) => intent.tools[key]) || "";
    if (!wantedCallKey) return;
    createdTools.forEach(({ chip, host }) => {
        if (ceoToolCallKey(chip?.dataset?.toolCallId || "") !== wantedCallKey) return;
        const toolKey = String(chip?.dataset?.toolKey || "").trim();
        if (!toolKey || !(host instanceof HTMLElement)) return;
        setTraceRoundActiveTool(host, toolKey, { reason: "restore" });
        ensureExpansionVisible(turn, chip);
    });
}

function resetCeoToolFlow(turn) {
    if (!turn?.listEl || !turn?.flowEl) return;
    // 先撑住旧高度再清空：清空那一刻外层会把 scrollTop 夹到新的 maxTop，
    // 展开的工具块动辄几干像素，夹一次就把阅读位置甩回顶部附近。
    holdCeoToolFlowHeight(turn);
    turn.listEl.replaceChildren();
    turn.steps = 0;
    turn.hasError = false;
    turn.flowEl.hidden = true;
    turn.flowEl.open = false;
}

function renderCeoToolEventsIntoTurn(turn, toolEvents = [], { source = "" } = {}) {
    if (!turn?.listEl || !turn?.flowEl) return 0;
    const normalizedSource = normalizeCeoTurnSource(source || turn.source || "user");
    const events = normalizeCeoSnapshotToolEvents(toolEvents);
    const wasFlowOpen = !!turn.flowEl.open;
    resetCeoToolFlow(turn);
    events.forEach((event) => {
        applyCeoToolEventToTurn(turn, {
            ...(event && typeof event === "object" ? event : {}),
            source: String(event?.source || normalizedSource).trim().toLowerCase() || normalizedSource,
        });
    });
    if (events.length) syncCeoTurnLoadingOnlyState(turn, false);
    if (events.length) {
        turn.flowEl.hidden = false;
        // 外层执行流程框常开；可折叠的只有内部每条中途文本。
    }
    if (!events.length) updateCeoTurnMeta(turn, "等待工具开始...");
    // 这里的事件是同步整段重画的，没有异步 hydrate 要等：画完就让占位退场。
    releaseCeoToolFlowHeight(turn);
    return events.length;
}

// 滚动位置仍按 DOM 捕获（它不是「意图」）：展开态换成意图层后，只有 scrollTop 还需要
// 在整段重建前记一份、重建后放回去；hydrate 落地内容变高后再补一次。
function captureCeoTurnScrolls(turn = null) {
    if (!turn?.listEl || typeof turn.listEl.querySelectorAll !== "function") return null;
    const scrolls = {};
    Array.from(turn.listEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
        const traceKey = String(stepEl?.dataset?.traceKey || "").trim();
        if (traceKey) captureNestedScrollState(stepEl, traceKey, scrolls);
    });
    return scrolls;
}

function applyCeoTurnScrolls(turn = null, scrolls = null) {
    if (!scrolls || !turn?.listEl || typeof turn.listEl.querySelectorAll !== "function") return;
    Array.from(turn.listEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
        applyNestedScrollState(stepEl, String(stepEl?.dataset?.traceKey || "").trim(), scrolls);
    });
    turn.appliedTraceScrolls = scrolls;
    if (typeof whenTraceHydrationSettled === "function") {
        whenTraceHydrationSettled().then(() => {
            if (!turn?.listEl || turn.appliedTraceScrolls !== scrolls) return;
            Array.from(turn.listEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
                applyNestedScrollState(stepEl, String(stepEl?.dataset?.traceKey || "").trim(), scrolls);
            });
        });
    }
}

// 一个回合被压缩线切成两段时，两段各渲染自己那截：头段 seq <= 边界，续跑段 > 边界。
// 缺 seq 的条目（非前门来源）不参与切分，整段照旧渲染。
function sliceCeoRailTurns(turns, turn) {
    const from = Number.isFinite(turn?.turnWindowFrom) ? turn.turnWindowFrom : null;
    const to = Number.isFinite(turn?.turnWindowTo) ? turn.turnWindowTo : null;
    if (from === null && to === null) return turns;
    return turns.filter((item) => {
        const seq = Number(item?.seq);
        if (!Number.isFinite(seq)) return true;
        if (to !== null && seq > to) return false;
        if (from !== null && seq < from) return false;
        return true;
    });
}

// 表情分类总览是"给模型看一眼再挑一张"的载入动作，不是业务工具：会话轨道不画它，
// 改成与工具/技能载入同一族的提醒气泡（已加载表情 <pack>/<category>）。
// 只认成功的调用——失败仍按普通工具行画，原因要可诊断。
function isCeoStickerSheetToolName(toolName = "") {
    return String(toolName || "").trim().toLowerCase() === "show_sticker_category";
}

function ceoStickerSheetStepFailed(step = null) {
    return String(step?.status || "").trim().toLowerCase() === "error";
}

function ceoStickerSheetTargetFromText(raw = "") {
    const text = String(raw || "").trim();
    if (!text) return "";
    const payload = parseJsonObjectText(text);
    const pack = String(payload?.pack || "").trim();
    const category = String(payload?.category || "").trim();
    if (pack && category) return `${pack}/${category}`;
    // 实时工具帧的 arguments_text 是调用摘要（`show_sticker_category (pack=…, category=…)`），
    // 不是参数 JSON，所以还要认一遍键值形状。
    const packMatch = text.match(/pack\s*[=:]\s*"?([A-Za-z0-9._-]+)/i);
    const categoryMatch = text.match(/category\s*[=:]\s*"?([A-Za-z0-9._-]+)/i);
    return packMatch && categoryMatch ? `${packMatch[1]}/${categoryMatch[1]}` : "";
}

// 只调用了成功 show_sticker_category 的那一轮：它的正文是给用户看的答复，不属于内部工具流程。
// 从轨道里摘掉（工具行与这行标题都不画），正文改由气泡拼在最终回复前面显示。
// 同轮还调了别的工具时只摘那一行工具，正文仍留在轨道里。
function splitCeoStickerSheetTurns(turns = []) {
    const railTurns = [];
    const replyTexts = [];
    (Array.isArray(turns) ? turns : []).forEach((turn) => {
        if (!turn || typeof turn !== "object") return;
        const tools = Array.isArray(turn.tools) ? turn.tools : [];
        const stickerTools = tools.filter((tool) => (
            isCeoStickerSheetToolName(tool?.tool_name) && !ceoStickerSheetStepFailed(tool)
        ));
        if (!stickerTools.length) {
            railTurns.push(turn);
            return;
        }
        const otherTools = tools.filter((tool) => !stickerTools.includes(tool));
        if (otherTools.length) {
            railTurns.push({ ...turn, tools: otherTools });
            return;
        }
        const text = String(turn.text || "").trim();
        if (text) replyTexts.push(text);
    });
    return { railTurns, replyTexts };
}

// `silent` 是回合终态控制信号，不是一次工具活动：账本保留这次调用（模型后续轮次
// 靠它看见自己上次的静默选择），但会话的工具调用记录不画它——组数、调用数、展开
// 面板都按没有这次调用计；整轮只剩 silent 且没有正文时这一轮整条离开轨道。
function filterCeoSilentToolTurns(turns = []) {
    const filtered = [];
    (Array.isArray(turns) ? turns : []).forEach((turn) => {
        if (!turn || typeof turn !== "object") return;
        const tools = Array.isArray(turn.tools) ? turn.tools : [];
        const keptTools = tools.filter((tool) => !isCeoSilentToolName(tool?.tool_name));
        if (keptTools.length === tools.length) {
            filtered.push(turn);
            return;
        }
        if (!keptTools.length && !String(turn?.text || "").trim()) return;
        filtered.push({ ...turn, tools: keptTools });
    });
    return filtered;
}

// 拼接顺序就是先后：表情轮在最终答复之前发生，所以前置；最终正文里已经含着这段
// （收尾帧已由服务端拼好、或攒全正文的车道）时不再重复，同一段出现两次也只留一份。
function ceoAssistantTextWithStickerSheetTurns(text = "", replyTexts = []) {
    const finalText = String(text || "");
    const seen = new Set();
    const prefix = [];
    (Array.isArray(replyTexts) ? replyTexts : []).forEach((item) => {
        const normalized = String(item || "").trim();
        if (!normalized || seen.has(normalized) || finalText.includes(normalized)) return;
        seen.add(normalized);
        prefix.push(normalized);
    });
    if (!prefix.length) return finalText;
    return `${prefix.join("\n\n")}\n\n${finalText}`.trim();
}

// 表情轮的正文在实时回合里要"留在气泡里继续显示"，不能等账本落地才回来：
// 工具帧到达时这一刻的流式残留就是这一跳的正文，先把它记在回合上，下一段流式开始时
// 垫在残段前面继续显示。账本落地后再按 seq 补记（覆盖抓帧漏掉的情况）。
function rememberCeoStickerSheetStreamText(turn, text) {
    const normalized = String(text || "").trim();
    if (!turn || !normalized) return "";
    const list = Array.isArray(turn.stickerSheetStreamTexts) ? turn.stickerSheetStreamTexts : [];
    if (list.includes(normalized)) return normalized;
    turn.stickerSheetStreamTexts = [...list, normalized];
    return normalized;
}

// 一旦这段正文被轨道吸收（同轮还调了别的工具、或看图失败仍画普通工具行），
// 就从气泡的垫前段里摘掉——同一段文字不能轨道一份、气泡再一份。
function pruneCeoStickerSheetStreamTexts(turn, descriptors = []) {
    const list = Array.isArray(turn?.stickerSheetStreamTexts) ? turn.stickerSheetStreamTexts : [];
    if (!list.length) return;
    const railTexts = new Set(
        (Array.isArray(descriptors) ? descriptors : [])
            .map((step) => String(step?.turnText || "").trim())
            .filter(Boolean)
    );
    turn.stickerSheetStreamTexts = list.filter((text) => !railTexts.has(String(text || "").trim()));
}

function ceoTurnsEarliestToolStartMs(turns = []) {
    let earliest = null;
    (Array.isArray(turns) ? turns : []).forEach((group) => {
        (Array.isArray(group?.tools) ? group.tools : []).forEach((tool) => {
            const ms = Date.parse(String(tool?.started_at || ""));
            if (Number.isFinite(ms)) earliest = earliest === null ? ms : Math.min(earliest, ms);
        });
    });
    return earliest;
}

function ceoTurnEarliestToolStartMs(turn) {
    // 整轮优先（turn.turns），切片后的轨道只在它缺失时兜底：压缩切出的两段是同一轮，
    // 各按自己那半的工具算会得出两个不同的读数。
    let earliest = ceoTurnsEarliestToolStartMs(turn?.turns);
    const merge = (ms) => {
        if (Number.isFinite(ms)) earliest = earliest === null ? ms : Math.min(earliest, ms);
    };
    if (earliest === null) merge(ceoTurnsEarliestToolStartMs(turn?.lastExecutionTraceSummary?.turns));
    const host = turn?.liveToolStepsEl;
    if (host && typeof host.children !== "undefined") {
        // 在飞调用现在直接是条带上的 chip（button.task-trace-round-chip），不再按 .interaction-step 找；
        // 条带按轮次有多条，chip 要逐条带取。
        ceoLiveToolChips(turn).forEach((item) => {
            merge(Date.parse(String(item?.dataset?.startedAt || "")));
        });
    }
    return earliest;
}

// 头部秒数是本轮总时长：从第一条请求（提问行 / 在飞快照里的 user_message 时间戳）到最终文本输出。
// 起点缺失时退回本轮最早的工具开始时间，让没有可见提问行的内部轮也有可读的读数。
function ceoTurnElapsedSeconds(turn, { nowMs = Date.now() } = {}) {
    const requestedMs = Date.parse(String(turn?.requestedAt || ""));
    const startMs = Number.isFinite(requestedMs) ? requestedMs : ceoTurnEarliestToolStartMs(turn);
    if (startMs === null) return null;
    const completedMs = Date.parse(String(turn?.completedAt || ""));
    let endMs = Number.isFinite(completedMs) ? completedMs : null;
    if (endMs === null) {
        // 历史行没有完成时间就没有读数；在飞段（含压缩切出的头段/续跑段）算到当前时刻，
        // 于是一轮里的各段读数是同一个数，并一起往上走。
        if (String(turn?.source || "").trim().toLowerCase() === "history") return null;
        endMs = nowMs;
    }
    return Math.max(0, (endMs - startMs) / 1000);
}

function formatCeoExecutionSeconds(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value <= 0) return "";
    // 整秒读数：跨分钟也只写 172s，换算成 m/h 会让同一读数在长回合里改变单位。
    return `${Math.floor(value)}s`;
}

// 本轮总时长的起点：在飞快照里那批提问行中最早的一条时间戳（一次批量发送算同一个请求）。
function ceoSnapshotRequestedAt(snapshot = null) {
    const items = normalizeCeoSnapshotUserMessages(snapshot?.user_messages, snapshot?.user_message);
    let earliestMs = null;
    items.forEach((item) => {
        const ms = Date.parse(String(item?.timestamp || ""));
        if (Number.isFinite(ms)) earliestMs = earliestMs === null ? ms : Math.min(earliestMs, ms);
    });
    return earliestMs === null ? "" : new Date(earliestMs).toISOString();
}

// 转录里提问行与它的回复行共用 turn_id：按 turn_id 收最早一条提问行的时间戳，
// 刷新后重建的历史回合也能算出本轮总时长。
function buildCeoRequestedAtByTurn(messages = []) {
    const map = new Map();
    (Array.isArray(messages) ? messages : []).forEach((item) => {
        if (String(item?.role || "").trim().toLowerCase() !== "user") return;
        const turnId = String(item?.turn_id || "").trim();
        const ms = Date.parse(String(item?.timestamp || ""));
        if (!turnId || !Number.isFinite(ms)) return;
        const currentMs = map.get(turnId);
        if (currentMs === undefined || ms < currentMs) map.set(turnId, ms);
    });
    return map;
}

// 在飞快照的提问行时间戳：优先快照 user_messages 自带的 timestamp；行里没带时
// （旧版后端还在飞、或行还没落转录），按 turn_id 从本会话已提交的快照缓存里兜底
// 回填——起点缺失时头部秒数才会落成 `--`。快照自带的时间戳始终优先。
function resolveCeoInflightRequestedAt({ snapshot = null, turnId = "", sessionId = "" } = {}) {
    const requestedAt = ceoSnapshotRequestedAt(snapshot);
    if (requestedAt) return requestedAt;
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    if (!normalizedTurnId) return "";
    const cachedRequestedMs = buildCeoRequestedAtByTurn(
        getCeoSessionSnapshotCache(String(sessionId || "").trim())?.messages || [],
    ).get(normalizedTurnId);
    return Number.isFinite(cachedRequestedMs) ? new Date(cachedRequestedMs).toISOString() : "";
}

const CEO_FLOW_DOT_METRICS_CACHE = { key: "", metrics: null };
const CEO_FLOW_INK_CACHE = { key: "", half: null };
const CEO_FLOW_DOT_GEOMETRY_LAST = { y: "" };

// body 上的 CSS zoom（浏览器轨的前端缩放）决定「视口读数 → 本地像素」的换算，
// drawer.js 里已有同一个入口：手动定位的浮层都走它。桌面壳走宿主缩放，这里返回 1。
function ceoUiZoomFactor() {
    if (typeof bodyUiZoomFactor !== "function") return 1;
    try {
        const factor = bodyUiZoomFactor();
        return Number.isFinite(factor) && factor > 0 ? factor : 1;
    } catch (error) {
        void error;
        return 1;
    }
}

// 数字墨迹半高（基线到墨迹中心的距离）。用 SVG <text> 的 getBBox() 量：
// bbox 紧贴字形墨迹，且和页面正文走同一套字体解析（canvas 的 font 串可能解析成别的字体）。
function ceoFlowInkHalfPx(element) {
    if (typeof getComputedStyle !== "function") return null;
    const cs = getComputedStyle(element);
    const fontKey = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
    if (CEO_FLOW_INK_CACHE.key === fontKey) return CEO_FLOW_INK_CACHE.half;
    if (typeof document.createElementNS !== "function" || !document.body) return null;
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    const text = document.createElementNS(ns, "text");
    if (!svg || !text) return null;
    svg.setAttribute("width", "0");
    svg.setAttribute("height", "0");
    svg.style.cssText = "position:absolute;left:-9999px;top:0;overflow:visible;visibility:hidden;";
    text.setAttribute("x", "0");
    text.setAttribute("y", "40");
    text.style.fontStyle = cs.fontStyle;
    text.style.fontWeight = cs.fontWeight;
    text.style.fontSize = cs.fontSize;
    text.style.fontFamily = cs.fontFamily;
    text.textContent = "0123456789";
    svg.appendChild(text);
    document.body.appendChild(svg);
    let half = null;
    try {
        const box = text.getBBox?.();
        if (box && Number.isFinite(box.y) && box.height > 0) {
            const inkAbove = 40 - box.y;
            const inkBelow = box.y + box.height - 40;
            half = Math.round(((inkAbove - inkBelow) / 2) * 100) / 100;
        }
    } catch (error) {
        void error;
    }
    svg.remove?.();
    if (half === null) return null;
    CEO_FLOW_INK_CACHE.key = fontKey;
    CEO_FLOW_INK_CACHE.half = half;
    return half;
}

// 圆点的纵向依据只有两样：基线离盒子顶多远、数字墨迹半高多少。两者都是本地像素。
// 基线不靠字体的 ascent/descent 推算（canvas 与布局可能给出不同的一套），而是塞一个
// 零尺寸 inline-block 让浏览器把它摆在基线上、读它的底边——布局自己算的基线最准。
// 墨迹半高由 SVG getBBox() 量出的紧框给出（数字串固定，秒数只变长短）。
function ceoFlowDotMetricsPx(element) {
    if (!(element instanceof HTMLElement) || typeof getComputedStyle !== "function") return null;
    const cs = getComputedStyle(element);
    const box = element.getBoundingClientRect();
    if (!(box.height > 0)) return null;
    const cacheKey = `${cs.fontStyle} ${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}|${Math.round(box.height * 100)}`;
    if (CEO_FLOW_DOT_METRICS_CACHE.key === cacheKey) return CEO_FLOW_DOT_METRICS_CACHE.metrics;
    const inkHalf = ceoFlowInkHalfPx(element);
    if (inkHalf === null) return null;
    const probe = document.createElement("span");
    probe.setAttribute("aria-hidden", "true");
    probe.style.cssText = "display:inline-block;width:0;height:0;margin:0;padding:0;border:0;vertical-align:baseline;pointer-events:none;";
    element.appendChild(probe);
    const baseline = probe.getBoundingClientRect().bottom;
    probe.remove?.();
    if (!Number.isFinite(baseline)) return null;
    const metrics = { baselineFromBoxTop: baseline - box.top, inkHalf };
    CEO_FLOW_DOT_METRICS_CACHE.key = cacheKey;
    CEO_FLOW_DOT_METRICS_CACHE.metrics = metrics;
    return metrics;
}

// 圆点与引导线共用 --ceo-flow-dot-y：这里按秒数的基线 + 墨迹半高算出圆心。
// 两者都相对 flow 的定位盒，圆点圆心和线中心因此是同一个数，不存在两套原点。
function syncCeoFlowDotGeometry() {
    const root = document.documentElement;
    if (!root?.style?.setProperty) return;
    const usages = Array.from(document.querySelectorAll?.(".interaction-flow-usage") || []);
    const visible = usages.map((item) => {
        const flow = item.closest?.(".interaction-flow") || null;
        return flow && flow.offsetParent !== null ? { usage: item, flow } : null;
    }).find(Boolean);
    if (!visible) return;
    const metrics = ceoFlowDotMetricsPx(visible.usage);
    if (!metrics) {
        root.style.removeProperty("--ceo-flow-dot-y");
        return;
    }
    const usageRect = visible.usage.getBoundingClientRect();
    const flowRect = visible.flow.getBoundingClientRect();
    if (!(usageRect.height > 0) || !(flowRect.height > 0)) return;
    // getBoundingClientRect 在 CSS zoom 下给的是视口读数（已乘过 zoom），而 --ceo-flow-dot-y
    // 落在 body 子树里、渲染时还会再乘一次：基线距 flow 顶先反除回本地像素；墨迹半高本来就是
    // 本地像素（SVG 紧框与字号同一套本地单位），两者相减才是定位盒里的本地 y。
    // 少这一步时缩放 0.9 圆点偏上、1.25 偏下，越放大越明显。
    const baselineFromFlowTop = (usageRect.top - flowRect.top + metrics.baselineFromBoxTop) / ceoUiZoomFactor();
    const y = baselineFromFlowTop - metrics.inkHalf;
    const value = `${Math.round(y * 100) / 100}px`;
    if (CEO_FLOW_DOT_GEOMETRY_LAST.y === value) return;
    CEO_FLOW_DOT_GEOMETRY_LAST.y = value;
    root.style.setProperty("--ceo-flow-dot-y", value);
}

// 引导线只画到最后一个可见条目：列表下方还有内边距、Fork 行和框底留白，
// 线跟着整框走就会拖出一截空线。收起时交回 CSS 的 bottom，让线只够到汇总行。
function syncCeoFlowGuideLength(turn) {
    const flow = turn?.flowEl;
    const guide = flow?.querySelector?.(".interaction-flow-guide");
    const list = turn?.listEl;
    if (!(guide instanceof HTMLElement) || !(list instanceof HTMLElement)) return;
    if (typeof guide.style?.removeProperty !== "function") return;
    guide.style.removeProperty("height");
    if (!flow.open || flow.hidden) return;
    const steps = Array.from(list.children).filter((el) => el instanceof HTMLElement && el.getBoundingClientRect().height > 0);
    const last = steps[steps.length - 1];
    if (!last) return;
    const guideTop = guide.getBoundingClientRect().top;
    const listRect = list.getBoundingClientRect();
    const zoom = ceoUiZoomFactor();
    // 计算样式给的是本地像素，视口读数已乘过 zoom：内边距先乘回去才能和 rect 相减。
    const listPadBottom = (parseFloat(getComputedStyle(list).paddingBottom) || 0) * zoom;
    // 列表可滚动时以可见区底为界，线不追到滚动内容下面去。
    const contentBottom = Math.min(last.getBoundingClientRect().bottom, listRect.bottom - listPadBottom);
    // 线 height 写在 body 子树里，要的是本地像素，不是视口读数。
    const height = Math.round((contentBottom - guideTop) / zoom);
    if (height > 0) guide.style.height = `${height}px`;
}

function renderCeoTurnsIntoTurn(turn, turns = [], { interruptedMarker = false, mode = "rebuild" } = {}) {
    if (!turn?.listEl || !turn?.flowEl) return 0;
    if (typeof buildTurnGroupDescriptors !== "function" || typeof renderTraceStep !== "function") return 0;
    const visibleTurns = filterCeoSilentToolTurns(
        sliceCeoRailTurns(Array.isArray(turns) ? turns : [], turn)
    );
    // 表情轮的工具行与标题都不进轨道；它的正文提升到气泡里与最终回复拼接。
    const stickerSplit = splitCeoStickerSheetTurns(visibleTurns);
    stickerSplit.replyTexts.forEach((text) => rememberCeoStickerSheetStreamText(turn, text));
    if (!visibleTurns.length) {
        renderCeoLiveStreamTextIntoTurn(turn);
        return 0;
    }
    const railTurns = typeof ceoBgJobsDecorateTurns === "function"
        ? ceoBgJobsDecorateTurns(stickerSplit.railTurns)
        : stickerSplit.railTurns;
    // 账本帧的 exec 参数可能被压平成 48 字摘要（purpose 不在里面）：把开跑帧
    // 按 call id 记下的 purpose 补进 step，chip 标题就不会回落成裸 exec。
    const purposeByCallId = turn.liveToolPurposeByCallId && typeof turn.liveToolPurposeByCallId === "object"
        ? turn.liveToolPurposeByCallId
        : {};
    const railTurnsWithPurpose = railTurns.map((item) => {
        const tools = Array.isArray(item?.tools) ? item.tools : [];
        if (!tools.length) return item;
        return {
            ...item,
            tools: tools.map((tool) => {
                if (String(tool?.tool_name || "").trim() !== "exec") return tool;
                if (String(tool?.tool_purpose || "").trim()) return tool;
                const key = ceoToolCallKey(tool?.tool_call_id);
                const purpose = key ? purposeByCallId[key] : "";
                return purpose ? { ...tool, tool_purpose: purpose } : tool;
            }),
        };
    });
    const descriptors = buildTurnGroupDescriptors(railTurnsWithPurpose);
    if (!descriptors.length) {
        // 整轮只有表情工具时轨道画不出任何组：气泡里的流式正文仍要吐回去（收尾与后续帧同源）。
        renderCeoLiveStreamTextIntoTurn(turn);
        return 0;
    }
    // 按轨道实际吸收的正文剪一遍，避免同一段在轨道与气泡各显示一次。
    pruneCeoStickerSheetStreamTexts(turn, descriptors);
    syncCeoTurnLoadingOnlyState(turn, false);
    if (mode === "keyed" && typeof reconcileCeoToolRail === "function") {
        const reconciled = reconcileCeoToolRail(turn.listEl, descriptors, {
            interruptedMarker,
            protectedNode: turn.liveToolStepsEl || null,
        });
        if (reconciled) {
            if (turn.el) turn.el.__ceoTurn = turn;
            turn.el?.classList?.add?.("ceo-timeline");
            if (typeof bindTraceRoundToolStrips === "function") bindTraceRoundToolStrips(turn.listEl);
            if (typeof bindTraceFieldCopyActions === "function") bindTraceFieldCopyActions(turn.listEl);
            if (typeof bindTaskTraceListInteractions === "function") bindTaskTraceListInteractions(turn.listEl);
            turn.steps = descriptors.length;
            turn.railTurns = stickerSplit.railTurns;
            turn.railMetaLabel = ceoRailMetaLabel(turn, stickerSplit.railTurns) || `${descriptors.length} 组`;
            turn.lastExecutionTraceSummary = { turns: descriptors };
            turn.flowEl.hidden = false;
            turn.listEl.dataset.noteSessionKey = traceNoteSessionKey();
            refreshCeoFlowUsage(turn);
            syncCeoFlowDotGeometry();
            turn.adoptedCeoToolPanels = [];
            const adopted = pruneCeoLiveToolSteps(turn, turn.lastExecutionTraceSummary);
            if (adopted) {
                const adoptedPatch = reconcileCeoToolRail(turn.listEl, descriptors, {
                    interruptedMarker,
                    protectedNode: turn.liveToolStepsEl || null,
                });
                if (adoptedPatch) {
                    reconciled.changed = reconciled.changed || adoptedPatch.changed;
                    reconciled.iconsChanged = reconciled.iconsChanged || adoptedPatch.iconsChanged;
                }
            }
            if (typeof hydrateTraceOutputBlocks === "function") {
                turn.adoptedCeoToolPanels.forEach((panel) => {
                    if (!ceoPanelHasSelection(panel)) hydrateTraceOutputBlocks(panel);
                });
            }
            turn.adoptedCeoToolPanels = [];
            if (reconciled.iconsChanged && typeof icons === "function") icons();
            syncCeoLedgerToolShadows(turn);
            if (turn?.liveToolStepsEl?.children?.length) ceoLiveToolHostAttach(turn);
            applyCeoExpansionIntentToCreated(
                turn,
                reconciled.createdGroups,
                reconciled.createdTools.filter(({ chip }) => chip?.isConnected !== false),
            );
            updateCeoTurnMeta(turn, turn.railMetaLabel);
            if (typeof bindTraceOutputAutoLoad === "function") bindTraceOutputAutoLoad(turn.listEl);
            if (typeof hydrateTraceOutputBlocks === "function") {
                reconciled.createdPanels.filter((panel) => panel?.isConnected !== false).forEach((panel) => {
                    const step = typeof panel.closest === "function" ? panel.closest(".task-trace-step") : null;
                    if (step?.open) hydrateTraceOutputBlocks(panel);
                });
            }
            renderCeoLiveStreamTextIntoTurn(turn);
            syncCeoFlowGuideLength(turn);
            if (reconciled.changed) scrollCeoLiveToolListToBottom(turn);
            bindCeoExpansionIntent(turn);
            return turn.steps;
        }
    }
    const turnScrolls = captureCeoTurnScrolls(turn);
    resetCeoToolFlow(turn);
    if (turn.el) turn.el.__ceoTurn = turn;
    turn.el?.classList?.add?.("ceo-timeline");
    let lastGroupIndex = -1;
    descriptors.forEach((step, index) => {
        if (!step.textOnly) lastGroupIndex = index;
    });
    // 末组带中途正文时默认收起（与节点详情一致）：摘要只留一行，点击展开全文；
    // 无正文的末组（纯工具轮）仍保持原来的自动展开。
    const autoOpenLast = lastGroupIndex >= 0
        && !String(descriptors[lastGroupIndex]?.turnText || "").trim();
    turn.listEl.innerHTML = descriptors.map((step, index) => renderTraceStep({
        ...step,
        open: index === lastGroupIndex ? autoOpenLast : false,
        extraClass: interruptedMarker && index === descriptors.length - 1 ? "ceo-turn-interrupted" : "",
    })).join("");
    syncCeoLedgerToolShadows(turn);
    if (typeof bindTraceRoundToolStrips === "function") bindTraceRoundToolStrips(turn.listEl);
    if (typeof bindTraceFieldCopyActions === "function") bindTraceFieldCopyActions(turn.listEl);
    if (typeof bindTaskTraceListInteractions === "function") bindTaskTraceListInteractions(turn.listEl);
    turn.steps = descriptors.length;
    turn.railTurns = stickerSplit.railTurns;
    turn.railMetaLabel = ceoRailMetaLabel(turn, stickerSplit.railTurns) || `${descriptors.length} 组`;
    turn.lastExecutionTraceSummary = { turns: descriptors };
    turn.flowEl.hidden = false;
    // 「读取记忆」面板要按本会话的记忆域把句柄换回实名：把作用域锚点挂在轨迹根上，
    // 面板展开时 hydrateNoteReadNames 从这里取会话键。
    if (turn.listEl) {
        turn.listEl.dataset.noteSessionKey = traceNoteSessionKey();
    }
    // 框默认折叠；用户此前展开过的话由 applyCeoExpansionIntent 按意图还原。
    refreshCeoFlowUsage(turn);
    syncCeoFlowDotGeometry();
    // 整帧重建换掉了 listEl，实时行先躲在容器里；这一帧账本已经画上的调用让它退场，
    // 还在跑的挂回新的组体内——同一件事不再因为换帧而改变位置。
    pruneCeoLiveToolSteps(turn, turn.lastExecutionTraceSummary);
    if (turn?.liveToolStepsEl?.children?.length) ceoLiveToolHostAttach(turn);
    // 意图要在实时容器重挂之后应用：ensureExpansionVisible 需要完整的祖先链。
    applyCeoExpansionIntent(turn);
    applyCeoTurnScrolls(turn, turnScrolls);
    updateCeoTurnMeta(turn, turn.railMetaLabel);
    if (typeof bindTraceOutputAutoLoad === "function") bindTraceOutputAutoLoad(turn.listEl);
    if (typeof hydrateTraceOutputBlocks === "function") {
        Array.from(turn.listEl.querySelectorAll?.(".task-trace-step[open]") || []).forEach((item) => {
            if (item instanceof HTMLElement) hydrateTraceOutputBlocks(item);
        });
    }
    renderCeoLiveStreamTextIntoTurn(turn);
    syncCeoFlowGuideLength(turn);
    // 展开的组要等 hydrate 才把高度长回来：占位挂到高度追平（或 3 秒超时）再撤。
    releaseCeoToolFlowHeight(turn);
    // 整帧重建会换掉列表内容：跟随态下把视图送回底部。
    scrollCeoLiveToolListToBottom(turn);
    bindCeoExpansionIntent(turn);
    return turn.steps;
}

function patchCeoInflightTurn(snapshot = null, { sessionId = "", cacheField = "inflight_turn", promoteFollowUps = true } = {}) {
    if (!snapshot || typeof snapshot !== "object") {
        const targetSessionId = String(sessionId || activeSessionId()).trim();
        if (targetSessionId) setCeoSessionSnapshotCache(targetSessionId, { [cacheField]: null });
        return false;
    }
    const source = normalizeCeoTurnSource(snapshot?.source || "user");
    const turnId = normalizeCeoTurnId(snapshot?.turn_id || "");
    const targetSessionId = String(sessionId || activeSessionId()).trim();
    // 暂停确认后迟到的 in-flight 快照：不写回缓存、不重建实时回合，编辑门才能立刻放行。
    if (cacheField === "inflight_turn" && turnId && isCeoPausedTurnId(targetSessionId, turnId)) {
        return false;
    }
    // 一个 turn_id 只画一条轨道：账本行已经落了这个回合，这份快照（inflight 与 preserved 同理）
    // 就不再画第二遍，缓存里的残留一并清掉。
    if (!ceoTurnSnapshotShouldRender(snapshot, { sessionId: targetSessionId, cacheField })) {
        if (targetSessionId) setCeoSessionSnapshotCache(targetSessionId, { [cacheField]: null });
        return false;
    }
    const status = String(snapshot.status || "").trim().toLowerCase();
    const existingTurn = getActiveCeoTurn(source, turnId);
    const existingTurnSource = normalizeCeoTurnSource(existingTurn?.source || "user");
    const shouldReuseExistingTurn = !!existingTurn && (
        !!turnId
        || !normalizeCeoTurnId(existingTurn?.turnId || "")
        || source === "approval"
        || existingTurnSource === "approval"
    );
    if (!shouldReuseExistingTurn && !ceoNeedsAssistantTurn(snapshot)) {
        // 闸门只管"要不要建气泡"：缓存是后端在飞帧的镜像，被闸门丢掉的帧照样要写一份。
        // 不写的话，通知/心跳轮就永远停在上一条被放行的帧上——压缩进行中状态与 runtime
        // 用量读数都停在压缩前，区分线与脑图标只有整页刷新才纠正。
        if (targetSessionId) setCeoSessionSnapshotCache(targetSessionId, { [cacheField]: snapshot });
        return false;
    }
    let turn = shouldReuseExistingTurn ? existingTurn : null;
    if (!turn) {
        // 续跑轮的 turn patch 与被截断那一跳同 turn_id：先摘掉那条已渲染的暂停气泡，
        // 否则实时回合与它并排就是同一个回合两段轨道。
        if (turnId) discardPausedCeoArchiveTurn(turnId);
        turn = createPendingCeoTurn(source, { scrollMode: "preserve" });
        if (turnId && turn) turn.turnId = turnId;
        if (turn) syncCeoTurnElementKey(turn);
        if (turn) S.ceoPendingTurns.push(turn);
    }
    if (!turn?.textEl || !turn?.flowEl) {
        if (targetSessionId) setCeoSessionSnapshotCache(targetSessionId, { [cacheField]: snapshot });
        return false;
    }
    if (turnId && turn.turnId && turnId !== turn.turnId) {
        turn.lastExecutionTraceSummary = null;
        turn.ceoAdoptedToolCallKeys = new Set();
        turn.turns = [];
        turn.liveStreamText = "";
        turn.stickerSheetStreamTexts = [];
        // 跨 turn 复用同一回合对象时清空 sticky 元数据,避免上一轮的
        // token 用量/完成时间泄漏到新轮次的元信息里。
        turn.usage = null;
        turn.completedAt = "";
        turn.requestedAt = "";
        // 上一轮没收尾的实时行不能跟着回合对象带到新轮次里
        clearCeoLiveToolSteps(turn);
    }
    // 本轮第一条请求的时刻优先取服务端快照里的提问行时间戳：刷新重连后头部秒数
    // 才能从真正的请求时刻起算，而不是从第一个工具开始的时间起算。
    // 快照行没带 timestamp 时再按 turn_id 从会话快照缓存兜底（见 resolveCeoInflightRequestedAt）。
    const requestedAt = resolveCeoInflightRequestedAt({ snapshot, turnId, sessionId: targetSessionId });
    if (requestedAt && !turn.requestedAt) turn.requestedAt = requestedAt;
    if (turnId) {
        turn.turnId = turnId;
        // 视图状态保持依赖回合元素的稳定 key(reconnect/快照重渲染时锚定与展开态还原)。
        syncCeoTurnElementKey(turn);
    }
    turn.turns = Array.isArray(snapshot?.turns) ? snapshot.turns : [];
    mutateCeoFeed(() => {
        if (status === "running") {
            turn.liveStreamText = String(snapshot?.assistant_text || "");
            renderCeoAssistantTextIntoTurn(turn, "", { status });
        } else {
            turn.liveStreamText = "";
            renderCeoAssistantTextIntoTurn(turn, snapshot?.assistant_text || "", { status });
        }
        const renderedGroups = renderCeoTurnsIntoTurn(turn, turn.turns, { mode: "keyed" });
        // 压缩帧早于轨道到达时留下的半切状态：轨道一落地就把 <= boundary 的组补回头段。
        reconcileDeferredCeoCompressionSplit(turn);
        if (!renderedGroups) {
            const timelineActive = !!turn?.lastExecutionTraceSummary
                || (turn?.listEl instanceof HTMLElement && turn.listEl.children.length > 0);
            if (status === "paused") updateCeoTurnMeta(turn, "已暂停");
            else if (status === "error") updateCeoTurnMeta(turn, "运行出错");
            else if (!timelineActive) updateCeoTurnMeta(turn, "等待工具开始...");
        }
        if (renderedGroups) {
            turn.flowEl.hidden = false;
        }
        // 已收尾的在飞快照要把读数定稿：头部秒数没有 completedAt 就一直按「现在」往上加。
        // paused 不写终点：那一轮还可能同 turn_id 续跑，写死会让续跑段的读数停住。
        const settledCompletedAt = (status === "completed" || status === "error") && !turn.completedAt
            ? (String(snapshot?.completed_at || snapshot?.finished_at || snapshot?.ended_at || "").trim()
                || new Date().toISOString())
            : "";
        setCeoTurnUsage(turn, snapshot?.usage, { completedAt: settledCompletedAt });
        setCeoTurnUsageCollapsed(turn, status !== "running");
        applyCeoThinkingFromInflightSnapshot(turn, snapshot?.reasoning);
        icons();
    }, { scrollMode: "preserve" });
    if (targetSessionId) {
        const inflightTurn = dedupeInflightUserMessageAgainstMessages(
            getCeoSessionSnapshotCache(targetSessionId)?.messages || [],
            snapshot
        );
        setCeoSessionSnapshotCache(targetSessionId, { [cacheField]: inflightTurn });
        if (cacheField === "inflight_turn") {
            const representedUserMessages = normalizeCeoSnapshotUserMessages(inflightTurn?.user_messages, inflightTurn?.user_message);
            if (promoteFollowUps) {
                promoteRepresentedRuntimeSentCeoFollowUps(
                    targetSessionId,
                    representedUserMessages,
                    { scrollMode: "preserve", insertBefore: turn?.el || null }
                );
            } else {
                // 调用方（快照恢复）已经把这一批画成气泡了：只让候选条退场，不再画第二遍。
                retireCeoTakenFollowUpsFromRepresentedMessages(targetSessionId, representedUserMessages);
            }
            // 快照恢复是切回会话时唯一会把「在跑」事实带回来的一跳：这一跳不重画，
            // 候选条就会停在 reset 后的「无插话」形态，直到下一条真实帧。
            syncCeoFollowUpActionsForSession(targetSessionId);
        }
    }
    return true;
}

function restoreCeoInflightTurn(snapshot = null, { sessionId = "", cacheField = "inflight_turn" } = {}) {
    if (!snapshot || typeof snapshot !== "object") return;
    // 账本行已经落了这个回合：整份快照都不再恢复（用户行、回复行、工具轨道都不画第二遍）。
    if (!ceoTurnSnapshotShouldRender(snapshot, { sessionId, cacheField })) {
        if (sessionId) setCeoSessionSnapshotCache(sessionId, { [cacheField]: null });
        return;
    }
    const source = normalizeCeoTurnSource(snapshot?.source || "");
    const turnId = normalizeCeoTurnId(snapshot?.turn_id || "");
    const userMessages = normalizeCeoSnapshotUserMessages(snapshot?.user_messages, snapshot?.user_message);
    if (userMessages.length) {
        userMessages.forEach((userMessage, index) => {
            const attachments = normalizeUploadList(userMessage.attachments);
            const timestamp = String(userMessage.timestamp || "");
            const el = addCeoUserMessage(String(userMessage.content || ""), {
                attachments,
                scrollMode: "preserve",
                sessionId,
                timestamp,
                senderLabel: String(userMessage.sender_label || ""),
                senderId: String(userMessage.sender_id || ""),
                // 同一份快照（切回 + 重连）会反复走到这里：同一 key 只画一次。
                key: ceoUserMessageKey(sessionId, userMessage, index),
            });
            placeCeoUserBubbleByTimestamp(el, timestamp);
            const messageTurnId = String(userMessage.turn_id || "").trim();
            if (messageTurnId) noteCeoTakenFollowUpTurn(sessionId, messageTurnId);
        });
    } else {
        const userMessage = snapshot.user_message && typeof snapshot.user_message === "object" ? snapshot.user_message : null;
        if (!userMessage) {
            patchCeoInflightTurn(snapshot, { sessionId, cacheField });
            const status = String(snapshot.status || "").trim().toLowerCase();
            const assistantText = String(snapshot.assistant_text || "").trim();
            if (status === "paused") {
                finalizePausedCeoTurn(assistantText || "已暂停", { source, turnId });
                return;
            }
            if (status === "error") {
                const errorMessage = String(snapshot?.last_error?.message || "").trim() || "unknown error";
                finalizeCeoTurn(`运行出错：${errorMessage}`, { source, turnId });
            }
            return;
        }
        const attachments = normalizeUploadList(userMessage.attachments);
        const timestamp = String(userMessage.timestamp || "");
        const el = addCeoUserMessage(String(userMessage.content || ""), {
            attachments,
            scrollMode: "preserve",
            sessionId,
            timestamp,
            senderLabel: String(userMessage.sender_label || ""),
            senderId: String(userMessage.sender_id || ""),
            key: ceoUserMessageKey(sessionId, userMessage, 0),
        });
        placeCeoUserBubbleByTimestamp(el, timestamp);
    }
    // 本批用户行刚刚已画成气泡，这里只退候选条，不再让 promote 画第二遍。
    patchCeoInflightTurn(snapshot, { sessionId, cacheField, promoteFollowUps: false });
    const status = String(snapshot.status || "").trim().toLowerCase();
    const assistantText = String(snapshot.assistant_text || "").trim();
    if (status === "paused") {
        finalizePausedCeoTurn(assistantText || "已暂停", { source, turnId });
        return;
    }
    if (status === "error") {
        const errorMessage = String(snapshot?.last_error?.message || "").trim() || "unknown error";
        finalizeCeoTurn(`运行出错：${errorMessage}`, { source, turnId });
    }
}

function isCeoApprovalPauseSource(source = "") {
    return normalizeCeoTurnSource(source) === "approval";
}

function holdApprovalPausedCeoTurn({ source = "", turnId = "", text = "" } = {}) {
    const normalizedSource = normalizeCeoTurnSource(source || "approval");
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    const turn = ensureActiveCeoTurn({ source: normalizedSource, turnId: normalizedTurnId });
    if (!turn?.textEl || !turn?.flowEl) return false;
    mutateCeoFeed(() => {
        renderCeoAssistantTextIntoTurn(turn, String(text || ""), { status: "paused" });
        turn.finalized = false;
        if (turn.steps > 0) {
            turn.flowEl.hidden = false;
        }
        updateCeoTurnMeta(turn, "等待审批");
        icons();
    }, { scrollMode: "preserve" });
    patchCeoSessionSnapshotCache(activeSessionId(), (entry) => {
        const inflightTurn = normalizeCeoSnapshotInflight(entry?.inflight_turn);
        if (!inflightTurn) return entry || {};
        const inflightSource = String(inflightTurn?.source || "").trim().toLowerCase();
        if (normalizedSource && inflightSource && normalizeCeoTurnSource(inflightSource) !== normalizedSource) {
            return entry || {};
        }
        return {
            ...(entry || {}),
            inflight_turn: {
                ...inflightTurn,
                status: "paused",
            },
        };
    });
    return true;
}

const __approvalPauseBaseApplyCeoState = applyCeoState;
applyCeoState = function approvalAwareApplyCeoState(state = {}, meta = {}) {
    const status = String(state?.status || "").trim().toLowerCase();
    const source = String(meta?.source || state?.source || "").trim().toLowerCase();
    if (!(status === "paused" && shouldTreatCeoPauseAsApproval(state, { source }))) {
        return __approvalPauseBaseApplyCeoState.call(this, state, meta);
    }
    const turnId = String(meta?.turn_id || state?.turn_id || "").trim();
    const running = !!state?.is_running || status === "running";
    const paused = !!state?.paused || status === "paused";
    const activeTurn = source || turnId ? getActiveCeoTurn(source, turnId) : getActiveCeoTurn();
    const hadTurnContext = !!activeTurn || !!S.ceoTurnActive;
    S.ceoTurnActive = running;
    if (patchCeoSessionRuntimeState(activeSessionId(), running)) renderCeoSessions();
    if (!running) S.ceoPauseBusy = false;
    if (running) {
        if (activeTurn) {
            if (source) activeTurn.source = normalizeCeoTurnSource(source);
            if (turnId) activeTurn.turnId = turnId;
        } else if (hadTurnContext && (source || turnId)) {
            ensureActiveCeoTurn({ source, turnId });
        }
    }
    if (paused) holdApprovalPausedCeoTurn({ source, turnId });
    scheduleSyncCeoComposerUsageOutline();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    if (!running && !paused) {
        pruneRuntimeSentCeoFollowUps(activeSessionId());
        maybeDispatchQueuedCeoFollowUps();
    }
};

const __approvalPauseBaseRestoreCeoInflightTurn = restoreCeoInflightTurn;
restoreCeoInflightTurn = function approvalAwareRestoreCeoInflightTurn(
    snapshot = null,
    { sessionId = "", cacheField = "inflight_turn" } = {},
) {
    const status = String(snapshot?.status || "").trim().toLowerCase();
    const source = normalizeCeoTurnSource(snapshot?.source || "");
    if (!(status === "paused" && shouldTreatCeoPauseAsApproval(snapshot, { source, sessionId }))) {
        return __approvalPauseBaseRestoreCeoInflightTurn.call(this, snapshot, { sessionId, cacheField });
    }
    patchCeoInflightTurn(snapshot, { sessionId, cacheField });
    holdApprovalPausedCeoTurn({
        source,
        turnId: snapshot?.turn_id || "",
        text: snapshot?.assistant_text || "",
    });
};

function renderPersistedCeoAssistantTurn(item = {}, options = {}) {
    const content = String(item?.content || "");
    const turns = Array.isArray(item?.turns) ? item.turns : [];
    const silentReply = item?.silent_reply === true;
    const followUpInterrupt = item?.follow_up_interrupt === true;
    const silentReason = String(item?.silent_reason || "");
    const status = String(item?.status || "").trim().toLowerCase();
    // follow-up 归档半截回合(后端 archive turn_id = `{原 turn_id}:followup:{随机}`)：
    // 其最后一组工具在收到补充消息时被拦腰打断,需要打上打断标记。
    const isFollowUpArchive = String(item?.turn_id || "").includes(":followup:");
    const historyTimestamp = String(item?.timestamp || "").trim();
    const historyUsage = item?.usage || null;
    const canForkReply = item?.can_fork_reply === true;
    const forkTurnId = String(item?.turn_id || "").trim();
    const messageKey = String(options.key || "");
    const rules = (Array.isArray(options.compressionRules) ? options.compressionRules : [])
        .filter((rule) => rule && rule.state === "completed" && Number.isFinite(Number(rule.boundary)));
    const tagMessage = (el = null) => {
        const host = ceoFeedAppendHost();
        const target = el
            || host?.lastElementChild
            || (host?.children || [])[Math.max(0, (host?.children || []).length - 1)]
            || null;
        if (!target || !messageKey || typeof target.setAttribute !== "function") return;
        target.setAttribute("data-ceo-key", messageKey);
        if (target.dataset && typeof target.dataset.ceoKey !== "string") {
            try { target.dataset.ceoKey = messageKey; } catch (error) { void error; }
        }
    };
    if (status !== "paused" && !turns.length && !silentReply) {
        // 无轨道兜底气泡同样携带元信息(完成时间 + token 用量),同样是点击才显形。
        // 静默回合不走这条：它有自己的折叠行，落到下方共用路径渲染，避免两处装配。
        // 被接管的那一轮本来就可能没有最终正文：没有正文就不补一个空气泡。
        if (followUpInterrupt && !content.trim()) return rules.length > 0;
        const el = addMsg(content, "system", { markdown: true, scrollMode: "preserve", timestamp: historyTimestamp, usage: historyUsage, turnId: forkTurnId, canForkReply });
        renderCeoThinkingSummaryFromSnapshot(el, item?.thinking);
        if (rules.length) placeHistoryCompressionAroundElement(el, rules, forkTurnId);
        tagMessage(el);
        return rules.length > 0;
    }
    const turn = createPendingCeoTurn("history", { scrollMode: "preserve", requestedAt: options.requestedAt || "" });
    if (!turn) {
        if (!silentReply) {
            const el = addMsg(content, "system", { markdown: true, scrollMode: "preserve", timestamp: historyTimestamp, usage: historyUsage, turnId: forkTurnId, canForkReply });
            if (rules.length) placeHistoryCompressionAroundElement(el, rules, forkTurnId);
            tagMessage(el);
        }
        return rules.length > 0;
    }
    const historyTurnId = normalizeCeoTurnId(item?.turn_id || "");
    if (historyTurnId && turn.el && typeof turn.el.setAttribute === "function") {
        turn.el.setAttribute("data-ceo-key", `turn:${historyTurnId}`);
    }
    // 起点缺失（提问行被压缩掉、或这类回合本来就没有提问行）时把本轮最早的工具开始时间
    // 存成起点：切出的两段与基础气泡于是共用一个锚点，读数一致。
    if (!turn.requestedAt) {
        const fallbackStartMs = ceoTurnsEarliestToolStartMs(turns);
        if (Number.isFinite(fallbackStartMs)) turn.requestedAt = new Date(fallbackStartMs).toISOString();
    }
    S.ceoPendingTurns.push(turn);
    // 重建道：区分线按转录里的边界键放回这一回合的轨道中间（或气泡之前/之后），
    // 而不是照抄转录行的位置——自动压缩的行是在摘要落地时落的，可能在回复行之前。
    const segments = planHistoryCompressionSegments(turns, rules);
    const headEntries = [];
    for (const split of segments.splits) {
        const head = createHistoryCompressionHead(historyTurnId, split);
        if (head) headEntries.push({ head, split });
        else segments.after.push(split.rule);
    }
    const lastBoundary = headEntries.length
        ? headEntries[headEntries.length - 1].split.boundary
        : null;
    turn.turnWindowFrom = lastBoundary === null ? null : lastBoundary + 1;
    if (lastBoundary !== null) turn.compressionBoundary = lastBoundary;
    withCeoFeedBatch(() => {
        if (followUpInterrupt) renderCeoInterruptedTurn(turn, { text: content });
        else if (silentReply) renderCeoSilentTurn(turn, { text: content, timestamp: historyTimestamp });
        else renderCeoAssistantTextIntoTurn(turn, content || (status === "paused" ? "已暂停" : ""), { status });
        renderCeoTurnsIntoTurn(turn, turns, { interruptedMarker: isFollowUpArchive, mode: "keyed" });
        // 轨道被显示过滤成空时（整轮只有 silent / 成功的表情分类调用）不留空流程框。
        turn.flowEl.hidden = !(turn.steps > 0);
        setCeoTurnUsage(turn, historyUsage, { completedAt: historyTimestamp });
        setCeoTurnUsageCollapsed(turn, true);
        renderCeoThinkingSummaryFromSnapshot(turn.el, item?.thinking);
        renderCeoAssistantForkAction(turn, {
            turnId: forkTurnId,
            canForkReply,
            sessionId: activeSessionId(),
        });
        const parent = turn.el?.parentNode;
        if (parent) {
            // createPendingCeoTurn 先把每个头段追加到了 feed 尾部；这里按顺序搬到基础气泡之前。
            headEntries.forEach(({ head }) => {
                if (head.el?.parentNode === parent) parent.removeChild(head.el);
            });
            const firstEl = headEntries[0]?.head?.el || turn.el;
            // 倒序插到 firstEl 之前，最终顺序仍是升序。
            segments.before.toReversed().forEach((rule) => {
                const divider = buildHistoryCompressionDivider(rule, historyTurnId);
                if (divider) parent.insertBefore(divider, firstEl);
            });
            headEntries.forEach(({ head, split }) => {
                head.turns = turns;
                // 半切头段与基础气泡是同一轮：总时长的两端跟着走，否则头段退回落不成整轮的读数。
                if (turn.requestedAt) head.requestedAt = turn.requestedAt;
                if (turn.completedAt) head.completedAt = turn.completedAt;
                renderCeoTurnsIntoTurn(head, turns, { mode: "keyed" });
                settleCeoCompressionHeadText(head);
                parent.insertBefore(head.el, turn.el);
                const divider = buildHistoryCompressionDivider(split.rule, historyTurnId);
                if (divider) parent.insertBefore(divider, turn.el);
            });
            let anchor = turn.el;
            segments.after.forEach((rule) => {
                const divider = buildHistoryCompressionDivider(rule, historyTurnId);
                if (!divider) return;
                parent.insertBefore(divider, anchor.nextSibling || null);
                anchor = divider;
            });
            icons();
        }
    }, { scrollMode: "preserve" });
    if (messageKey) tagMessage(turn.el);
    if (status === "paused") {
        if (historyTurnId) {
            // 留档给续跑轮接管：后端复用同一个 turn_id 续跑，这条气泡就是那一轮的上一半。
            S.ceoPausedArchiveTurns[historyTurnId] = turn;
        }
        finalizePausedCeoTurn(content || "已暂停", { source: "history" });
        return headEntries.length > 0;
    }
    // meta 带上 usage/timestamp:随后的 finalizeCeoTurn 写缓存与 usage 行时
    // 用历史值而非当前时间,保证刷新后完成时间稳定。
    // silent_reason 必须一起带上：finalize 走 buildFinalizedCeoTurnPayload 重写缓存行，
    // 缺了它这一行的 silent_reason 就落成空串，刷新后审计面看不到静默理由。
    finalizeCeoTurn(content, {
        source: "history",
        usage: historyUsage,
        timestamp: historyTimestamp,
        silent_reply: silentReply,
        silent_reason: silentReason,
        follow_up_interrupt: followUpInterrupt,
    });
    return headEntries.length > 0;
}

// ---- CEO 会话视图状态保持 -----------------------------------------------------
// 整页重建(renderCeoSnapshot → resetCeoFeed)会丢三样东西:展开的分组/组内工具条/全部历史、
// 以及滚动锚点。重建前从 DOM 捕获、重建后按稳定 key 还原,key 失效时回退为像素 clamp。
// 身份 key:消息/回合元素上的 data-ceo-key;未打 key 的元素用"从底部计数"的位置兜底。
// 分组 step 用 data-trace-key,但纯序号兜底会在不同回合间撞车,所以按回合身份分域。

function ceoFeedMatchesIncrementalFinalize(messageKeys = [], turn = null) {
    // 增量 finalize 的前置契约:DOM 与记录的消息 key 完全一致,且最后一个
    // 子元素就是待收尾的回合元素。任何分歧(promote 过 follow-up、手动发送、
    // 多回合并存)都回退全量重建,保留旧路径的权威对齐语义。
    if (!U || !U.ceoFeed || !turn || !turn.el) return false;
    const children = Array.from(U.ceoFeed.children || []);
    if (!children.length || children[children.length - 1] !== turn.el) return false;
    if (children.length !== messageKeys.length + 1) return false;
    for (let index = 0; index < messageKeys.length; index += 1) {
        if (ceoFeedElementDataKey(children[index]) !== messageKeys[index]) return false;
    }
    return true;
}

function buildFinalizedCeoTurnPayload(sessionId, { normalizedSource = "", normalizedTurnId = "", finalUserMessages = [], finalTurns = [], text = "", meta = null, completedAt = "", status = "" } = {}) {
    // finalize 三个旧分支的缓存写入统一为一次计算:消息列表与 inflight 清空只在此处构建。
    const entry = getCeoSessionSnapshotCache(sessionId);
    const inflightTurn = normalizeCeoSnapshotInflight(entry?.inflight_turn);
    const inflightTurnId = normalizeCeoTurnId(inflightTurn?.turn_id);
    const inflightSource = normalizeCeoTurnSource(inflightTurn?.source || "user");
    const inflightMatchesSource = !inflightTurn
        || (normalizedTurnId && inflightTurnId && inflightTurnId !== normalizedTurnId ? false : true)
        || !String(inflightTurn?.source || "").trim()
        || ceoTurnSourceMatches(normalizedSource, inflightSource);
    const persistedTurns = Array.isArray(finalTurns) ? finalTurns : [];
    const userMessagesToAppend = finalUserMessages.length
        ? finalUserMessages
        : (inflightMatchesSource
            ? normalizeCeoSnapshotUserMessages(inflightTurn?.user_messages, inflightTurn?.user_message)
            : []);
    let messages = trimCeoSessionSnapshotMessages(entry?.messages);
    messages = appendMissingCeoUserMessages(messages, userMessagesToAppend);
    // usage/timestamp 无条件写入缓存:会话切换/刷新后从缓存渲染时,
    // 元信息(token 用量 + 完成时间)不再依赖服务端快照补齐。
    const completedTimestamp = String(completedAt || "").trim();
    const silentReply = meta?.silent_reply === true;
    const followUpInterrupt = meta?.follow_up_interrupt === true;
    // 暂停收尾写的这一行必须是「暂停的回复行」而不是「正常的最终回复」：刷新后服务端
    // 归档行带 status=paused，缓存行不带的话，同一回合在暂停后与刷新后是两种画法
    // （前者普通气泡、后者带暂停标记），分组卡的渲染分支也不同。
    const rowStatus = String(status || "").trim().toLowerCase();
    const rowTurnId = normalizeCeoTurnId(normalizedTurnId || inflightTurn?.turn_id || "");
    messages = appendCeoSessionSnapshotMessage(messages, {
        role: "assistant",
        // 静默回合的正文要留在缓存行里：那是折叠行「展开」的内容，也是与后端快照
        // 一致的形状（后端已不再抹空）。抹成 "" 会让刷新后折叠行展开出空白。
        // 被补充消息接管的一轮不补兜底文案：呈现就是"正常结束、无最终正文"。
        content: String(text || "").trim() || (silentReply || followUpInterrupt ? "" : "Done."),
        ...(silentReply ? { silent_reply: true, silent_reason: String(meta?.silent_reason || "") } : {}),
        ...(followUpInterrupt ? { follow_up_interrupt: true } : {}),
        ...(rowStatus ? { status: rowStatus } : {}),
        // turn_id 是这一行参与门槛帧（回复行 Fork）与去重（同 turn 的 preserved_turn）
        // 的唯一身份。缺了它，暂停收尾补出来的回复行既等不到 Fork 章，也不会阻止同一
        // 回合被 preserved_turn 再画一遍。
        ...(rowTurnId ? { turn_id: rowTurnId } : {}),
        ...(persistedTurns.length ? { turns: persistedTurns } : {}),
        usage: meta?.usage || null,
        ...(completedTimestamp ? { timestamp: completedTimestamp } : {}),
    });
    return { messages, inflight_turn: inflightMatchesSource ? null : inflightTurn };
}

// 转录行里的位置不代表线的真正位置：自动压缩的行是在摘要落地时落的，可能在回复行之前。
// 先把完成态标记按 turn_id 收成规则表，再把规则交给该回合**最后一条** assistant 行；
// 被它接管的标记行在按行渲染时直接跳过，避免“先按行画一条、再按边界画一条”。
// 输入必须是全量 messages（分页窗口只决定渲染哪一段，不参与规则计算）。
function renderCeoSnapshotMessageRange(messages, keys, fromIndex, toIndex, targetSessionId) {
    // 渲染 messages[fromIndex,toIndex) 到 ceoFeedAppendHost()；首屏窗口与
    // 分页补渲染共用。key 由 buildCeoMessageKeyList 全局算好传入，occ 计数
    // 与整列一致，窗口起点无关。
    const compressionPlan = buildCeoCompressionPlan(messages);
    const requestedAtByTurn = buildCeoRequestedAtByTurn(messages);
    for (let index = fromIndex; index < toIndex; index += 1) {
        const item = messages[index];
        const role = String(item?.role || "").trim().toLowerCase();
        const content = String(item?.content || "");
        const attachments = normalizeUploadList(item?.attachments);
        const tagRendered = () => {
            const host = ceoFeedAppendHost();
            const child = host?.lastElementChild || (host?.children || [])[ (host?.children || []).length - 1 ] || null;
            const key = String(keys[index] || "");
            if (!child || !key || typeof child.setAttribute !== "function") return;
            child.setAttribute("data-ceo-key", key);
            if (child.dataset && typeof child.dataset.ceoKey !== "string") {
                try { child.dataset.ceoKey = key; } catch (error) { void error; }
            }
        };
        if (role === "user") {
            if (!content.trim() && !attachments.length) continue;
            addCeoUserMessage(content, {
                attachments,
                scrollMode: "preserve",
                sessionId: targetSessionId,
                timestamp: String(item?.timestamp || ""),
                turnId: String(item?.turn_id || ""),
                canEditFork: item?.can_edit_fork === true,
                senderLabel: String(item?.sender_label || ""),
                senderId: String(item?.sender_id || ""),
            });
            tagRendered();
            continue;
        }
        if (role === "assistant") {
            const turnId = String(item?.turn_id || "").trim();
            const isLastRowForTurn = !!turnId && compressionPlan.lastAssistantRowByTurn.get(turnId) === index;
            const rules = isLastRowForTurn ? (compressionPlan.rulesByTurn.get(turnId) || []) : [];
            const requestedMs = turnId ? requestedAtByTurn.get(turnId) : undefined;
            renderPersistedCeoAssistantTurn(item, {
                compressionRules: rules,
                key: String(keys[index] || ""),
                requestedAt: Number.isFinite(requestedMs) ? new Date(requestedMs).toISOString() : "",
            });
            // assistant 行的 key 由 renderPersistedCeoAssistantTurn 打在基础气泡上；
            // 这里不能再 tagRendered：线可能在气泡之后，lastElementChild 会是线而不是气泡。
            continue;
        }
        if (role === "system" && content.trim()) {
            const marker = normalizeCeoSnapshotCompressionMarker(item?.compression_marker);
            if (marker) {
                // 被 assistant 行接管的标记不再按行位置画；消费方可能不在当前窗口，
                // 它进入窗口时会在边界处画线（plan 按全量 messages 计算）。
                if (compressionPlan.consumedMarkerRows.has(index)) continue;
                const rawBoundary = Number(marker.boundary_turn_seq);
                appendCeoCompressionDivider(marker.state, {
                    interactive: false,
                    turnId: String(marker.turn_id || ""),
                    boundary: Number.isFinite(rawBoundary) && rawBoundary > 0 ? rawBoundary : "",
                    origin: "row",
                    detail: String(marker.error_text || ""),
                });
                tagRendered();
            } else {
                addMsg(content, "system", { markdown: true, scrollMode: "preserve" });
                tagRendered();
            }
        }
    }
}

function renderCeoSnapshot(messages = [], inflightTurn = null, { sessionId = "", preservedTurn = null, freezeScroll = false } = {}) {
    const shouldScrollToLatest = !!S.ceoScrollToLatestOnSnapshot;
    S.ceoScrollToLatestOnSnapshot = false;
    const targetSessionId = String(sessionId || activeSessionId()).trim();
    // 跨会话渲染或显式"回到最新"：回到贴底跟随态，再走各自的滚动还原。
    if (shouldScrollToLatest || String(S.ceoFeedRenderSessionId || "") !== targetSessionId) {
        S.ceoFeedFollowLatest = true;
    }
    // 账本行已经落了这个回合，在飞/保留快照就不再画第二遍（同一 turn_id 两条轨道）。
    const normalizedPreservedTurn = ceoTurnSnapshotShouldRender(preservedTurn, { messages, sessionId: targetSessionId, cacheField: "preserved_turn" })
        ? preservedTurn
        : null;
    const dedupedInflightTurn = dedupeInflightUserMessageAgainstMessages(messages, inflightTurn);
    const normalizedInflightTurn = ceoTurnSnapshotShouldRender(dedupedInflightTurn, { messages, sessionId: targetSessionId, cacheField: "inflight_turn" })
        ? dedupedInflightTurn
        : null;
    const renderSignature = buildCeoRenderSignature(
        messages,
        dedupedInflightTurn,
        preservedTurn
    );
    // 同一会话收到与当前渲染完全相同的快照(重连引导重复推送等)时跳过整页重建,
    // 滚动与展开位置零抖动。初次加载(scrollToLatest)与跨会话渲染不跳过。
    if (
        !shouldScrollToLatest
        && renderSignature
        && String(S.ceoFeedRenderSessionId || "") === targetSessionId
        && S.ceoFeedRenderSignature === renderSignature
    ) {
        S.ceoScrollToLatestOnSnapshot = false;
        return;
    }
    // 空会话右栏不留白：改画概览（会话/任务/记忆消耗 + 趋势）。放在早退之后，
    // 重复快照不会让概览反复重拉；本端刚发出去的那一轮还在路上时，空快照不算空态。
    if (typeof syncCeoOverview === "function") {
        const hasLocalTurn = !!S.ceoTurnActive
            || (Array.isArray(S.ceoPendingTurns) && S.ceoPendingTurns.length > 0);
        syncCeoOverview({
            sessionId: targetSessionId,
            empty: (Array.isArray(messages) ? messages.length : 0) === 0
                && !normalizedInflightTurn
                && !normalizedPreservedTurn
                && !hasLocalTurn,
        });
    }
    // 重建前捕获用户视觉状态(展开项/锚点);跨会话时内部自动跳过。
    const viewState = captureCeoFeedViewState(targetSessionId);
    // 收尾帧不重排视口：只按像素把位置放回，不拿元素锚去对齐另一条消息。
    if (freezeScroll && viewState) viewState.anchor = null;
    hideCeoContextLoadNotice();
    const messageKeys = buildCeoMessageKeyList(messages);
    const windowStart = Math.max(0, (Array.isArray(messages) ? messages.length : 0) - CEO_FEED_WINDOW_SIZE);
    withCeoFeedBatch(() => {
        resetCeoFeed();
        renderCeoSnapshotMessageRange(messages, messageKeys, windowStart, (Array.isArray(messages) ? messages.length : 0), targetSessionId);
        restoreCeoInflightTurn(
            dedupeInflightUserMessageAgainstMessages(messages, normalizedPreservedTurn),
            { sessionId: targetSessionId, cacheField: "preserved_turn" }
        );
        restoreCeoInflightTurn(
            normalizedInflightTurn,
            { sessionId: targetSessionId, cacheField: "inflight_turn" }
        );
        // 编辑中的输入区挂在消息节点里：整页重建后按 turn_id 挂回新气泡，找不到就退出编辑。
        if (S.ceoEditResend && !remountCeoInlineEditor()) {
            exitCeoEditResendMode({ restoreDraft: true });
        }
        // 转录里进行中回合的压缩标记行改切进回合回合轨道（见函数注）。
        applyCeoInflightCompressionRule(messages, normalizedInflightTurn);
        const representedMessages = [
            ...normalizeCeoSnapshotUserMessages(messages),
            ...normalizeCeoSnapshotUserMessages(
                normalizedInflightTurn?.user_messages,
                normalizedInflightTurn?.user_message
            ),
        ];
        consumeRepresentedRuntimeSentCeoFollowUps(targetSessionId, representedMessages);
        if (targetSessionId) {
            setCeoSessionSnapshotCache(targetSessionId, {
                messages,
                inflight_turn: normalizedInflightTurn,
                preserved_turn: normalizedPreservedTurn,
            });
        }
        S.ceoFeedRenderSessionId = targetSessionId;
        S.ceoFeedRenderSignature = renderSignature;
        S.ceoFeedRenderedMessageKeys = messageKeys.slice(windowStart);
        S.ceoFeedWindowSource = {
            sessionId: targetSessionId,
            messages: Array.isArray(messages) ? messages : [],
            keys: messageKeys,
            start: windowStart,
        };
    }, {
        scrollMode: shouldScrollToLatest ? "bottom" : "preserve",
        anchor: !freezeScroll,
    });
    // 阅读位置锚点在首屏窗口之外：先补渲染历史分片（有页数上限），再精校。
    // 跟随底部或收尾冻结视口时不补页：这两种场景视口本来就不该被一个锚点带走，
    // 补页会把用户拽到很早的历史位置。
    if (!freezeScroll
        && viewState?.atBottom !== true
        && viewState?.anchor?.key
        && !ceoFeedAnchorRendered(viewState.anchor.key)) {
        loadOlderCeoFeedMessages({ upToKey: viewState.anchor.key, maxPages: CEO_FEED_ANCHOR_EXPANSION_PAGES });
    }
    // 「压缩中」那条实时线不属于转录数据，resetCeoFeed 每次重建都会把它抹掉：
    // 刷新页面时服务端先推 ceo.state（认领进行中、挂线）再推 snapshot.ceo（整页重建），
    // 不在这里重挂就会稳定地看不见。必须在滚动精校之前，补进去的那一行要参与锚定。
    syncCeoCompressionDivider();
    // 批次内的像素 clamp 之后再按捕获状态精校(锚定滚动/展开项)。
    applyCeoFeedViewState(viewState);
}

// 回合元素的稳定 key：锚点还原靠它认出「还是那条消息」。实时回合建出来时还没有 turn_id，
// 先挂一个会话内唯一的临时 key，turn_id 到手后升级成与归档回合同一套 `turn:{id}`——
// 没有 key 的子元素会让 ceoFeedNearScrollTop 直接返回 null，还原退回旧像素，视口就跳了。
let ceoLiveTurnKeySeq = 0;

function syncCeoTurnElementKey(turn = null) {
    if (!turn?.el || typeof turn.el.setAttribute !== "function") return;
    const turnId = normalizeCeoTurnId(turn.turnId || "");
    const key = turnId ? `turn:${turnId}` : String(turn.liveKey || "").trim();
    if (key) turn.el.setAttribute("data-ceo-key", key);
}

function createPendingCeoTurn(source = "user", { scrollMode = "preserve", requestedAt = "" } = {}) {
    return mutateCeoFeed(() => {
        if (!U.ceoFeed) return null;
        const el = document.createElement("div");
        el.className = "message system ceo-turn-message ceo-turn-loading-only";
        el.innerHTML = `
            <div class="msg-content ceo-turn-content">
                <div class="assistant-text pending">${renderCeoAssistantLoadingMarkup()}</div>
                <div class="ceo-turn-meta">
                    <div class="ceo-turn-usage" hidden></div>
                    ${buildCeoBubbleCopyMarkup("复制回复")}
                </div>
                <details class="interaction-flow" hidden>
                    <summary class="interaction-flow-summary">
                        <span class="interaction-flow-usage" data-flow-usage></span>
                        <span class="interaction-flow-meta" hidden>等待工具开始...</span>
                        <span class="interaction-flow-guide" aria-hidden="true"></span>
                    </summary>
                    <div class="interaction-flow-list task-trace-list" role="list"></div>
                </details>
            </div>
        `;
        ceoFeedAppendHost().appendChild(el);
        const liveKey = `live:${String(source || "user").trim().toLowerCase() || "user"}:${++ceoLiveTurnKeySeq}`;
        if (typeof el.setAttribute === "function") el.setAttribute("data-ceo-key", liveKey);
        const turn = {
            el,
            liveKey,
            textEl: el.querySelector(".assistant-text"),
            usageEl: el.querySelector(".ceo-turn-usage"),
            flowEl: el.querySelector(".interaction-flow"),
            flowUsageEl: el.querySelector("[data-flow-usage]"),
            metaEl: el.querySelector(".interaction-flow-meta"),
            listEl: el.querySelector(".interaction-flow-list"),
            // 静默折叠行（在气泡外面），由 renderCeoSilentTurn 建一次。
            silentLineEl: null,
            steps: 0,
            hasError: false,
            finalized: false,
            lastExecutionTraceSummary: null,
            // 表情轮里"先流式显示、后调用看图工具"的那几段正文（脱离内嵌轨道后留在气泡里）。
            stickerSheetStreamTexts: [],
            // 在飞工具容器（按模型轮次分条带，见 ceoLiveToolHostAttach / ceoLiveToolStepHost），
            // 卡片开合不由它们决定
            liveToolStepsEl: null,
            liveStreamText: "",
            // 元数据(sticky):token 用量与完成时间,由 setCeoTurnUsage 维护。
            usage: null,
            completedAt: "",
            // 本轮第一条请求的时刻;头部秒数(本轮总时长)的起点,缺失时按最早工具开始时间兜底。
            requestedAt: String(requestedAt || "").trim(),
            contextLoadNoticeKeys: new Set(),
            turnId: "",
            source: String(source || "").trim().toLowerCase() || "user",
        };
        turn.textEl?.classList?.add?.("assistant-text-loading");
        syncCeoAssistantLoadingAria(turn.textEl, CEO_ASSISTANT_LOADING_LABEL);
        // 展开/收起会换掉列表高度：线跟着重算，收起时交回 CSS。
        // toggle 不冒泡，用捕获接住内部每条中途正文的开合。
        turn.flowEl?.addEventListener?.("toggle", () => syncCeoFlowGuideLength(turn), true);
        // 波浪必须在 details 打开之前挂好：toggle 事件是异步的，等它到了再挂会先闪一帧全亮。
        // 线的行程按波浪总时长走完，不再自己 0.22s 先跑完。
        turn.flowEl?.addEventListener?.("click", (event) => {
            const summary = event.target instanceof Element ? event.target.closest(".interaction-flow-summary") : null;
            if (!summary || summary.parentElement !== turn.flowEl || turn.flowEl.open) return;
            if (typeof playTraceUnfoldWave !== "function") return;
            // 纯工具段没有标题行：波浪铺到段里的每一轮，否则整段只会作为一个大块滑一次。
            const rows = [];
            Array.from(turn.listEl?.children || []).forEach((step) => {
                const groups = step.classList?.contains?.("task-trace-step--bare")
                    ? Array.from(step.children || []).filter((el) => el.classList?.contains?.("task-trace-round-group"))
                    : [];
                rows.push(...(groups.length ? groups : [step]));
            });
            // 线的行程 = 最后一层开始淡入的时刻 + 一次淡入的时长，和波浪同时落定。
            const waveMs = 320 + Math.min(15, Math.max(0, rows.length - 1)) * 32;
            turn.flowEl.style?.setProperty?.("--ceo-flow-guide-duration", `${waveMs}ms`);
            playTraceUnfoldWave(rows);
        }, true);
        // 工具卡点开后插入参数/输出面板，末条也会被顶下去。
        turn.listEl?.addEventListener?.("click", () => {
            window.requestAnimationFrame?.(() => syncCeoFlowGuideLength(turn));
        });
        // 列表盒子一变（字号、展开、流式长高、视图重新可见）就重量引导线，不靠调用方记。
        observeCeoFlowResize(turn);
        icons();
        return turn;
    }, { scrollMode });
}

function isCeoApprovalInterruptValue(value = null) {
    const kind = String(value?.kind || "").trim();
    return kind === "frontdoor_tool_approval" || kind === "frontdoor_tool_approval_batch";
}

function ceoSnapshotHasApprovalInterrupts(snapshot = null) {
    if (!snapshot || typeof snapshot !== "object") return false;
    return normalizeCeoSnapshotInterrupts(snapshot?.interrupts)
        .some((item) => isCeoApprovalInterruptValue(item?.value || null));
}

function ceoSessionHasActiveApprovalBlockingState(sessionId = activeSessionId()) {
    try {
        return typeof hasActiveCeoApprovalBlockingState === "function"
            && !!hasActiveCeoApprovalBlockingState(sessionId);
    } catch (error) {
        void error;
        return false;
    }
}

function shouldTreatCeoPauseAsApproval(stateOrSnapshot = null, { source = "", sessionId = "" } = {}) {
    const normalizedSource = normalizeCeoTurnSource(source || stateOrSnapshot?.source || "");
    if (normalizedSource === "approval") return true;
    if (ceoSnapshotHasApprovalInterrupts(stateOrSnapshot)) return true;
    const normalizedSessionId = String(sessionId || activeSessionId()).trim();
    return !!normalizedSessionId && ceoSessionHasActiveApprovalBlockingState(normalizedSessionId);
}

function ceoTurnSourceMatches(expectedSource = "", actualSource = "") {
    const expected = normalizeCeoTurnSource(expectedSource);
    const actual = normalizeCeoTurnSource(actualSource);
    if (expected === actual) return true;
    const sameVisibleUserLane = (expected === "user" || expected === "approval")
        && (actual === "user" || actual === "approval");
    return sameVisibleUserLane;
}

function findActiveCeoTurnIndex({ source = null, turnId = "" } = {}) {
    const expectedTurnId = normalizeCeoTurnId(turnId);
    if (expectedTurnId) {
        for (let index = S.ceoPendingTurns.length - 1; index >= 0; index -= 1) {
            const turn = S.ceoPendingTurns[index];
            if (!turn || turn.finalized) continue;
            if (normalizeCeoTurnId(turn.turnId) === expectedTurnId) return index;
        }
    }
    const hasExpectedSource = source !== null && source !== undefined;
    const expectedSource = hasExpectedSource ? normalizeCeoTurnSource(source) : "";
    for (let index = S.ceoPendingTurns.length - 1; index >= 0; index -= 1) {
        const turn = S.ceoPendingTurns[index];
        if (!turn || turn.finalized) continue;
        if (!hasExpectedSource) return index;
        if (ceoTurnSourceMatches(expectedSource, turn.source)) return index;
    }
    return -1;
}

function getActiveCeoTurn(source = null, turnId = "") {
    const index = findActiveCeoTurnIndex({ source, turnId });
    return index >= 0 ? S.ceoPendingTurns[index] || null : null;
}

function pullActiveCeoTurn(source = null, turnId = "") {
    const index = findActiveCeoTurnIndex({ source, turnId });
    if (index < 0) return null;
    const [turn] = S.ceoPendingTurns.splice(index, 1);
    return turn || null;
}

function discardActiveCeoTurn({ source = "", turnId = "" } = {}) {
    const normalizedSource = String(source || "").trim() ? normalizeCeoTurnSource(source) : null;
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    const turn = pullActiveCeoTurn(normalizedSource, normalizedTurnId);
    if (!turn) return false;
    const discarded = mutateCeoFeed(() => {
        turn.finalized = true;
        turn.el?.remove?.();
        return true;
    }, { scrollMode: "preserve" });
    if (discarded) {
        patchCeoSessionSnapshotCache(activeSessionId(), (entry) => {
            const inflightTurn = normalizeCeoSnapshotInflight(entry?.inflight_turn);
            const preservedTurn = normalizeCeoSnapshotInflight(entry?.preserved_turn);
            const matchesSnapshot = (snapshot) => {
                if (!snapshot) return false;
                const snapshotTurnId = normalizeCeoTurnId(snapshot?.turn_id);
                if (normalizedTurnId && snapshotTurnId && snapshotTurnId !== normalizedTurnId) return false;
                const snapshotSource = String(snapshot?.source || "").trim().toLowerCase();
                if (normalizedSource && snapshotSource && !ceoTurnSourceMatches(normalizedSource, snapshotSource)) return false;
                return true;
            };
            const next = { ...(entry || {}) };
            let changed = false;
            if (matchesSnapshot(inflightTurn)) {
                next.inflight_turn = null;
                changed = true;
            }
            if (matchesSnapshot(preservedTurn)) {
                next.preserved_turn = null;
                changed = true;
            }
            return changed ? next : (entry || {});
        });
    }
    return discarded;
}

function hasRunningCeoToolStep(turn) {
    // 在飞与账本用的是同一颗 chip（.task-trace-round-chip）：两处任一在跑都算这轮还有工具没落定。
    return !!turn?.listEl?.querySelector?.(".task-trace-round-chip.running");
}

function discardPendingCeoTurns({ source = null, turnId = "" } = {}) {
    const hasExpectedSource = source !== null && source !== undefined && String(source || "").trim();
    const expectedSource = hasExpectedSource ? normalizeCeoTurnSource(source) : "";
    const expectedTurnId = normalizeCeoTurnId(turnId);
    const removed = [];
    for (let index = S.ceoPendingTurns.length - 1; index >= 0; index -= 1) {
        const turn = S.ceoPendingTurns[index];
        if (!turn || turn.finalized) {
            S.ceoPendingTurns.splice(index, 1);
            continue;
        }
        if (expectedTurnId && normalizeCeoTurnId(turn.turnId) !== expectedTurnId) continue;
        if (hasExpectedSource && !ceoTurnSourceMatches(expectedSource, turn.source)) continue;
        if (hasRunningCeoToolStep(turn)) continue;
        const [removedTurn] = S.ceoPendingTurns.splice(index, 1);
        if (removedTurn) removed.push(removedTurn);
    }
    // 收尾本身就是"这条会话没有回合在跑"的证据，而一个会话同时只跑一条回合。所以只挂着
    // 加载图标、一个字符都没有的气泡不可能属于另一条还在跑的回合：它某一跳没等到 final
    // （内部轮的最终回复为空时服务端就不转发那一帧），按 source/turnId 筛永远筛不到它，
    // 于是加载图标永久留在会话面上，刷新才被服务端的干净快照抹掉。
    for (let index = S.ceoPendingTurns.length - 1; index >= 0; index -= 1) {
        const turn = S.ceoPendingTurns[index];
        if (!turn || turn.finalized) continue;
        if (!turn.textEl?.classList?.contains?.("assistant-text-loading")) continue;
        const [removedTurn] = S.ceoPendingTurns.splice(index, 1);
        if (removedTurn) removed.push(removedTurn);
    }
    if (!removed.length) return false;
    return mutateCeoFeed(() => {
        removed.forEach((turn) => {
            turn.finalized = true;
            turn.el?.remove?.();
        });
        return true;
    }, { scrollMode: "preserve" });
}

function discardPausedCeoArchiveTurn(turnId = "") {
    // 停机截断那一跳的气泡是转录里的历史行，续跑轮与它同 turn_id（后端复用），
    // 不摘掉它就会和实时回合并排画出同一个回合两段轨道——正是"一个回合被切成两个气泡"。
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    if (!normalizedTurnId) return false;
    const pausedTurn = S.ceoPausedArchiveTurns?.[normalizedTurnId];
    if (!pausedTurn) return false;
    delete S.ceoPausedArchiveTurns[normalizedTurnId];
    return mutateCeoFeed(() => {
        pausedTurn.finalized = true;
        pausedTurn.el?.remove?.();
        return true;
    }, { scrollMode: "preserve" });
}

function ensureActiveCeoTurn({ source = "", turnId = "" } = {}) {
    const normalizedSource = normalizeCeoTurnSource(source);
    const normalizedTurnId = normalizeCeoTurnId(turnId);
    const existing = getActiveCeoTurn(normalizedSource, normalizedTurnId);
    if (existing) {
        existing.source = normalizedSource;
        if (normalizedTurnId) existing.turnId = normalizedTurnId;
        syncCeoTurnElementKey(existing);
        return existing;
    }
    if (normalizedTurnId) discardPausedCeoArchiveTurn(normalizedTurnId);
    const created = createPendingCeoTurn(normalizedSource);
    if (created && normalizedTurnId) created.turnId = normalizedTurnId;
    if (created) syncCeoTurnElementKey(created);
    if (created) S.ceoPendingTurns.push(created);
    return created;
}

function updateCeoTurnMeta(turn, stateLabel) {
    if (!turn?.metaEl) return;
    const nextStateLabel = String(stateLabel || "").trim();
    const railLabel = String(turn?.railMetaLabel || "").trim();
    // 轨道在场时这一行只报组数/调用数（见 `ceoRailMetaLabel`）；再在前面叠一层
    // "N 个步骤" 是同一件事的第二种口径，且组数并不等于交互步骤数。
    if (railLabel && nextStateLabel === railLabel) {
        turn.metaEl.textContent = railLabel;
        return;
    }
    const stepLabel = turn.steps > 0 ? `${turn.steps} 个步骤` : "等待工具开始...";
    turn.metaEl.textContent = nextStateLabel && nextStateLabel !== stepLabel ? `${stepLabel} - ${nextStateLabel}` : stepLabel;
}

// 轨道在气泡上唯一一直在动的一行：组数、轮数、以及此刻还在跑的工具数。
// 工具帧不许把它换成"正在处理中"这种静态句子——一个十几秒的并行批次里那读起来
// 就是"一直在加载、不刷新"，而刷新后快照重渲又把计数放了回来。
function ceoRailMetaLabel(turn, turns = null) {
    // 入参是账本 turn（带 tools），不是渲染分组；传渲染分组会把调用数恒算成 0。
    const items = Array.isArray(turns)
        ? turns
        : (Array.isArray(turn?.railTurns) ? turn.railTurns : []);
    if (!items.length) return "";
    const toolCount = items.reduce((sum, item) => sum + (Array.isArray(item?.tools) ? item.tools.length : 0), 0);
    const running = turn.liveToolStepsEl
        ? ceoLiveToolChips(turn).filter((item) => String(item?.dataset?.stepState || "") === "running").length
        : 0;
    return `${items.length} 组 · ${toolCount} 次调用${running ? ` · 正在跑 ${running} 个工具` : ""}`;
}

function formatCeoTokenCount(value) {
    const n = Number(value) || 0;
    if (n < 1000) return String(n);
    if (n < 1000000) {
        const k = n / 1000;
        return `${k >= 100 ? Math.round(k) : k.toFixed(1)}k`;
    }
    const m = n / 1000000;
    return `${m >= 100 ? Math.round(m) : m.toFixed(1)}M`;
}

// 会话回合行、消息元信息、节点详情头部共用这一份读数：同一串 token 文案只在一处印，
// 改口径时三处同时跟着变。
function buildTokenUsageParts(usage) {
    const normalized = normalizeCeoTurnUsage(usage);
    if (!normalized) return [];
    // 命中率按整份 prompt 算（未命中新增 + 缓存命中），与逐次调用明细表的 modelCallHitRate 同口径。
    const totalInput = normalized.input_tokens + normalized.cache_hit_tokens;
    const hitRateText = totalInput
        ? ` / ${((normalized.cache_hit_tokens / totalInput) * 100).toFixed(1)}%`
        : "";
    const parts = [
        `输入 ${formatCeoTokenCount(normalized.input_tokens)}`,
        `缓存命中 ${formatCeoTokenCount(normalized.cache_hit_tokens)}${hitRateText}`,
        `输出 ${formatCeoTokenCount(normalized.output_tokens)}`,
    ];
    if (normalized.call_count > 0) parts.push(`轮数 ${normalized.call_count}`);
    return parts;
}

function setCeoTurnUsage(turn, usage = null, { completedAt = "" } = {}) {
    if (!turn) return;
    // 元数据记忆在 turn 对象上（sticky）：历史渲染与 finalize 复用同一 turn 时，
    // 后续调用即使不带 usage 也能回填，避免历史回合的 usage 行被收尾流程清空。
    const normalized = normalizeCeoTurnUsage(usage);
    if (normalized) turn.usage = normalized;
    const nextCompletedAt = String(completedAt || "").trim();
    if (nextCompletedAt) turn.completedAt = nextCompletedAt;
    // 完成时间落地就是头部读数的终点：这里重算一次，收尾后不再依赖每秒 ticker。
    if (nextCompletedAt) refreshCeoFlowUsage(turn);
    if (!turn.usageEl) return;
    const parts = [];
    parts.push(...buildTokenUsageParts(turn.usage));
    const completedText = formatCompactTime(turn.completedAt);
    if (completedText) parts.push(`完成于 ${completedText}`);
    if (!parts.length) {
        turn.usageEl.textContent = "";
        turn.usageEl.hidden = true;
        turn.usageEl.setAttribute?.("aria-hidden", "true");
        return;
    }
    turn.usageEl.textContent = parts.join(" · ");
    turn.usageEl.hidden = false;
    turn.usageEl.removeAttribute?.("aria-hidden");
}

// 普通消息气泡(用户/无轨道助手兜底)的元信息文本:时间必带角色语义,
// usage 仅在数据可用时附加(用户消息只有发送时间)。
function buildCeoMessageMetaText({ role = "", timestamp = "", usage = null, senderLabel = "" } = {}) {
    const parts = [];
    // 渠道会话的来源标签排在最前：`第三方 0002 · 发送于 14:13`。
    const label = String(senderLabel || "").trim();
    if (label) parts.push(label);
    const timeText = formatCompactTime(timestamp);
    if (timeText) {
        const isUser = String(role || "").trim().toLowerCase() === "user";
        parts.push(`${isUser ? "发送于" : "完成于"} ${timeText}`);
    }
    parts.push(...buildTokenUsageParts(usage));
    return parts.join(" · ");
}

function setCeoTurnUsageCollapsed(turn, collapsed = true) {
    if (!turn?.el?.classList) return;
    turn.el.classList.toggle("usage-collapsed", !!collapsed);
}

// 元信息行（完成时间 / 输入·缓存命中·输出 / 复制 / Fork / 编辑）改为"点击这条消息才显示"。
// 悬停门在长会话里会把相邻两条同时点亮，而且鼠标扫过就闪；动作按钮也只占位，
// 点开气泡才跟着读数一起浮出来，行高不变、点按钮不会把气泡顶动。
function toggleCeoMessageMetaReveal(target = null) {
    if (!target || typeof target.closest !== "function") return;
    if (target.closest("button, a, summary, input, textarea, select, label")) return;
    const messageEl = target.closest(".message");
    if (!messageEl?.classList || typeof messageEl.classList.toggle !== "function") return;
    // 选中正文收尾的那次 click 不算"点开"——复制按钮之外的人常在选字
    const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
    if (selection && String(selection.toString() || "").trim()) return;
    messageEl.classList.toggle("meta-open");
}

function findCeoLedgerToolChip(turn, callKey, { adoptedOnly = false } = {}) {
    if (!turn?.listEl || !callKey) return null;
    return Array.from(turn.listEl.querySelectorAll?.(".task-trace-round-chip") || []).find((chip) => (
        !chip?.closest?.(".task-trace-live-steps")
        && ceoToolCallKey(chip?.dataset?.toolCallId || "") === callKey
        && (!adoptedOnly || chip.livePanelEl instanceof HTMLElement)
    )) || null;
}

function findCeoToolStep(turn, { toolCallId = "", toolName = "" } = {}) {
    // chip 分布在各轮条带里：先按「轮次升序 + 轮内顺序」摊平，再从后往前找最近的那颗。
    const items = ceoLiveToolChips(turn);
    if (toolCallId) {
        for (let index = items.length - 1; index >= 0; index -= 1) {
            const item = items[index];
            if (String(item?.dataset?.toolCallId || "").trim() === toolCallId) return item;
        }
        return findCeoLedgerToolChip(turn, ceoToolCallKey(toolCallId), { adoptedOnly: true });
    }
    if (toolName) {
        for (let index = items.length - 1; index >= 0; index -= 1) {
            const item = items[index];
            if (
                String(item?.dataset?.toolName || "").trim() === toolName
                && String(item?.dataset?.stepState || "").trim() === "running"
            ) {
                return item;
            }
        }
    }
    return null;
}

function ceoFriendlyToolName(toolName = "") {
    const normalized = String(toolName || "").trim().toLowerCase();
    const map = {
        "skill-installer": "技能安装",
        "filesystem": "文件处理",
        "load_tool_context": "工具说明",
        "load_skill_context": "技能说明",
    };
    return map[normalized] || String(toolName || "工具").trim() || "工具";
}

function parseJsonObjectText(raw = "") {
    const text = String(raw || "").trim();
    if (!text || !(text.startsWith("{") || text.startsWith("["))) return null;
    try {
        const parsed = JSON.parse(text);
        return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null;
    } catch {
        return null;
    }
}

// 这一族记的是"模型对上下文动的一次手"：三类载入加上记忆写入。它们都不值得占一条工具行——
// 载入的内容就躺在身后那段上下文里，写入的内容就是用户刚说的那句话；失败才要回到工具行，
// 因为失败是一个需要被看见的结果。
function ceoContextLoaderKind(toolName = "") {
    const normalized = String(toolName || "").trim().toLowerCase();
    if (normalized === "load_tool_context" || normalized === "load_tool_context_v2") return "tool";
    if (normalized === "load_skill_context" || normalized === "load_skill_context_v2") return "skill";
    if (normalized === "memory_note") return "note";
    if (normalized === "memory_update") return "memory";
    return "";
}

function isCeoContextLoaderToolName(toolName = "") {
    return !!ceoContextLoaderKind(toolName);
}

// 未水合工具被直接调用时，那一跳没有执行工具，只把契约交回。它与 loader 同一族：
// 会话不画普通工具行、改弹 notice；节点详情画「加载 tool」卡片。标记由运行时按调用行落盘。
function isCeoContractDeliveryStep(step = null) {
    return !!String(step?.contract_delivery || "").trim();
}

function isCeoContextLoadStep(step = null) {
    return isCeoContextLoaderToolName(step?.tool_name) || isCeoContractDeliveryStep(step);
}

// `silent` 是控制信号不是活动：它既不进 live 步骤也不进回合轨道。展开气泡里看到
// "模型调用了 silent"没有信息量（静默本身已由折叠行表达），失败时还会误导成任务出错。
function isCeoSilentToolName(toolName = "") {
    return String(toolName || "").trim().toLowerCase() === "silent";
}

function clearCeoContextLoadNoticeTimer(noticeId = "") {
    const normalizedNoticeId = String(noticeId || "").trim();
    const timers = S.ceoContextLoadNoticeTimeoutIds instanceof Map
        ? S.ceoContextLoadNoticeTimeoutIds
        : new Map();
    S.ceoContextLoadNoticeTimeoutIds = timers;
    if (!normalizedNoticeId) {
        timers.forEach((timeoutId) => {
            window.clearTimeout(timeoutId);
        });
        timers.clear();
        return;
    }
    if (!timers.has(normalizedNoticeId)) return;
    window.clearTimeout(timers.get(normalizedNoticeId));
    timers.delete(normalizedNoticeId);
}

function syncCeoContextLoadNoticeVisibility() {
    const noticeEl = U.ceoContextLoadNotice;
    if (!noticeEl) return;
    const hasChildren = Number(noticeEl.children?.length || 0) > 0;
    noticeEl.hidden = !hasChildren;
    noticeEl.setAttribute("aria-hidden", hasChildren ? "false" : "true");
}

function removeCeoContextLoadNoticeItem(noticeId = "") {
    const normalizedNoticeId = String(noticeId || "").trim();
    if (!normalizedNoticeId) return;
    clearCeoContextLoadNoticeTimer(normalizedNoticeId);
    const noticeEl = U.ceoContextLoadNotice;
    if (!noticeEl) return;
    const target = Array.from(noticeEl.children || []).find((item) => (
        String(item?.dataset?.noticeId || "").trim() === normalizedNoticeId
    ));
    target?.remove?.();
    syncCeoContextLoadNoticeVisibility();
}

function hideCeoContextLoadNotice() {
    clearCeoContextLoadNoticeTimer();
    const noticeEl = U.ceoContextLoadNotice;
    if (!noticeEl) return;
    Array.from(noticeEl.children || []).forEach((item) => item?.remove?.());
    noticeEl.replaceChildren();
    syncCeoContextLoadNoticeVisibility();
}

function normalizeNoticeRiskLevel(level = "") {
    const normalized = String(level || "").trim().toLowerCase();
    return ["low", "medium", "high"].includes(normalized) ? normalized : "medium";
}

function noticeRiskRank(level = "") {
    return ({ low: 1, medium: 2, high: 3 })[normalizeNoticeRiskLevel(level)] || 2;
}

function highestNoticeRiskLevel(levels = []) {
    let highest = "medium";
    (Array.isArray(levels) ? levels : []).forEach((level) => {
        const normalized = normalizeNoticeRiskLevel(level);
        if (noticeRiskRank(normalized) > noticeRiskRank(highest)) highest = normalized;
    });
    return highest;
}

function ceoContextLoadNoticeIconName(kind = "") {
    const normalizedKind = String(kind || "").trim().toLowerCase();
    if (normalizedKind === "tool") return "wrench";
    if (normalizedKind === "skill") return "sparkles";
    if (normalizedKind === "note") return "notebook-pen";
    if (normalizedKind === "memory") return "brain";
    if (normalizedKind === "sticker") return "sticker";
    return "";
}

function showCeoContextLoadNotice(text = "", { durationMs = CEO_CONTEXT_LOAD_NOTICE_DURATION_MS, kind = "", riskLevel = "medium" } = {}) {
    const normalizedText = String(text || "").trim();
    if (!normalizedText) {
        hideCeoContextLoadNotice();
        return null;
    }
    const noticeEl = U.ceoContextLoadNotice;
    if (!noticeEl || typeof document?.createElement !== "function") return null;
    const noticeId = `ceo-context-load-${(Number(S.ceoContextLoadNoticeSeq) || 0) + 1}`;
    S.ceoContextLoadNoticeSeq = (Number(S.ceoContextLoadNoticeSeq) || 0) + 1;
    const item = document.createElement("div");
    item.className = "ceo-context-load-notice-item";
    const normalizedKind = String(kind || "").trim().toLowerCase();
    if (["tool", "skill", "note", "memory", "sticker"].includes(normalizedKind)) {
        item.classList?.add?.(`is-${normalizedKind}`);
        item.dataset.noticeKind = normalizedKind;
    }
    const normalizedRiskLevel = normalizeNoticeRiskLevel(riskLevel);
    item.classList?.add?.(`risk-${normalizedRiskLevel}`);
    item.dataset.riskLevel = normalizedRiskLevel;
    item.dataset.noticeId = noticeId;
    const iconName = ceoContextLoadNoticeIconName(normalizedKind);
    if (iconName) {
        const kindIconEl = document.createElement("span");
        kindIconEl.className = "ceo-context-load-notice-kind-icon";
        kindIconEl.setAttribute("aria-hidden", "true");
        kindIconEl.innerHTML = `<i data-lucide="${iconName}"></i>`;
        item.appendChild(kindIconEl);
    }
    const textEl = document.createElement("span");
    textEl.className = "ceo-context-load-notice-text";
    textEl.textContent = normalizedText;
    item.appendChild(textEl);
    const riskDotEl = document.createElement("span");
    riskDotEl.className = `ceo-context-load-notice-risk-dot risk-${normalizedRiskLevel}`;
    riskDotEl.setAttribute("aria-hidden", "true");
    item.appendChild(riskDotEl);
    noticeEl.appendChild(item);
    syncCeoContextLoadNoticeVisibility();
    icons();
    if (Number.isFinite(durationMs) && durationMs > 0) {
        const timeoutId = window.setTimeout(() => {
            removeCeoContextLoadNoticeItem(noticeId);
        }, durationMs);
        const timers = S.ceoContextLoadNoticeTimeoutIds instanceof Map
            ? S.ceoContextLoadNoticeTimeoutIds
            : new Map();
        timers.set(noticeId, timeoutId);
        S.ceoContextLoadNoticeTimeoutIds = timers;
    }
    return item;
}

function extractCeoContextLoadTarget(toolName = "", rawText = "") {
    const loaderKind = ceoContextLoaderKind(toolName);
    const key = loaderKind === "skill" ? "skill_id" : loaderKind === "note" ? "ref" : loaderKind === "memory" ? "request_id" : "tool_id";
    const text = String(rawText || "").trim();
    if (!text) return "";
    const payload = parseJsonObjectText(text);
    const directCandidates = [
        payload?.[key],
        payload?.target_id,
        payload?.id,
        payload?.resource_id,
        payload?.resource?.[key],
        payload?.resource?.id,
        payload?.candidate?.[key],
        payload?.candidate?.id,
    ];
    for (const candidate of directCandidates) {
        const normalized = String(candidate || "").trim();
        if (normalized) return normalized;
    }
    const hydrationTargets = Array.isArray(payload?.hydration_targets) ? payload.hydration_targets : [];
    for (const candidate of hydrationTargets) {
        const normalized = String(candidate || "").trim();
        if (normalized) return normalized;
    }
    const match = text.match(new RegExp(`${key}"?\\s*[:=]\\s*"?(?<id>[A-Za-z0-9_.:/-]+)`));
    return String(match?.groups?.id || "").trim();
}

function buildCeoContextLoadNotice(toolName = "", targetId = "") {
    const loaderKind = ceoContextLoaderKind(toolName);
    const normalizedTargetId = String(targetId || "").trim();
    if (loaderKind === "skill") {
        return normalizedTargetId
            ? `\u5df2\u52a0\u8f7d skill ${normalizedTargetId}`
            : "\u5df2\u52a0\u8f7d skill";
    }
    if (loaderKind === "note") {
        // 读 note 的提醒只说这一件事，注意句柄/note id 不进界面文案。
        return "\u8bfb\u53d6\u8bb0\u5fc6";
    }
    return normalizedTargetId
        ? `\u5df2\u52a0\u8f7d\u5de5\u5177 ${normalizedTargetId}`
        : "\u5df2\u52a0\u8f7d\u5de5\u5177\u4e0a\u4e0b\u6587";
}

// 写侧的真实结局都来自同一个入队门的返回：queued / ignored。
// 气泡只承诺这一层——入队不等于记住，成不成由记忆 worker 判定，所以文案不许写成"已记住"。
function buildCeoMemoryNotice(payload = null) {
    const status = String(payload?.status || "").trim().toLowerCase();
    const requestId = String(payload?.request_id || "").trim();
    if (status === "queued") {
        return { text: requestId ? `记忆请求已入队 ${requestId}` : "记忆请求已入队", riskLevel: "low" };
    }
    if (status === "ignored") {
        return { text: "这条记忆请求内容为空，没有入队", riskLevel: "medium" };
    }
    return null;
}
// 资源目录一行一个工具，风险度直接挂在工具记录上。
function toolCatalogRiskLevel(record, targetId = "") {
    const normalizedTargetId = String(targetId || "").trim();
    if (!normalizedTargetId) return "";
    if (String(record?.tool_id || "").trim() !== normalizedTargetId) return "";
    return normalizeNoticeRiskLevel(record?.risk_level);
}

function resolveCeoContextLoadNoticeRiskLevel(kind = "", targetId = "") {
    const normalizedKind = String(kind || "").trim().toLowerCase();
    const normalizedTargetId = String(targetId || "").trim();
    if (normalizedKind === "skill") {
        const match = (Array.isArray(ResourcesState.skills) ? ResourcesState.skills : []).find((item) => (
            String(item?.skill_id || "").trim() === normalizedTargetId
        ));
        return normalizeNoticeRiskLevel(match?.risk_level || "medium");
    }
    if (normalizedKind === "tool") {
        const records = Array.isArray(ResourcesState.tools) ? ResourcesState.tools : [];
        for (const record of records) {
            const level = toolCatalogRiskLevel(record, normalizedTargetId);
            if (level) return level;
        }
        return "medium";
    }
    return "medium";
}

function ensureCeoContextLoadNoticeKeys(turn) {
    if (!turn || turn.contextLoadNoticeKeys instanceof Set) return turn?.contextLoadNoticeKeys || null;
    turn.contextLoadNoticeKeys = new Set();
    return turn.contextLoadNoticeKeys;
}

function maybeShowCeoContextLoadNotice(turn, { toolName = "", status = "", detailTexts = [], targetId: providedTargetId = "" } = {}) {
    const normalizedTool = String(toolName || "").trim().toLowerCase();
    const loaderKind = ceoContextLoaderKind(normalizedTool);
    const normalizedStatus = String(status || "").trim().toLowerCase();
    if (!loaderKind || normalizedStatus !== "success") return false;
    if (String(turn?.source || "").trim().toLowerCase() === "history") return false;
    const keys = ensureCeoContextLoadNoticeKeys(turn);
    // 直接调用投递的那一行，tool_name 是被加载的工具本身；目标由 marked step 直接给出。
    let resolvedTargetId = String(providedTargetId || "").trim();
    let payload = null;
    for (const candidate of Array.isArray(detailTexts) ? detailTexts : []) {
        payload = parseJsonObjectText(candidate) || payload;
        if (!resolvedTargetId) {
            resolvedTargetId = extractCeoContextLoadTarget(normalizedTool, candidate);
        }
    }
    const targetId = resolvedTargetId;
    const memoryNotice = loaderKind === "memory" ? buildCeoMemoryNotice(payload) : null;
    // 读不出 status 就不弹：写记忆这件事宁可没提示，也不能给出一条编出来的"已提交"。
    if (loaderKind === "memory" && !memoryNotice) return false;
    const noticeText = memoryNotice ? memoryNotice.text : buildCeoContextLoadNotice(normalizedTool, targetId);
    // note 提醒的文案不再带句柄：按文案去重，一轮里读多份 note 只留一条「读取记忆」。
    const signature = loaderKind === "note"
        ? `${normalizedTool}:${noticeText}`
        : `${normalizedTool}:${targetId || noticeText}`;
    if (keys?.has(signature)) return true;
    keys?.add(signature);
    showCeoContextLoadNotice(noticeText, {
        kind: loaderKind,
        riskLevel: memoryNotice ? memoryNotice.riskLevel : resolveCeoContextLoadNoticeRiskLevel(loaderKind, targetId),
    });
    return true;
}

// 表情拼图与工具/技能载入同一族呈现：成功那一跳只弹一条「已加载表情 <pack>/<category>」
// 气泡，不建工具行（图附在下一次请求里，这一跳没有用户可见的工具结果）。
// 风险度固定 low：渲染的是已注册表情的缓存拼图，不碰用户文件与网络。
function maybeShowCeoStickerSheetNotice(turn, { toolName = "", status = "", detailTexts = [] } = {}) {
    if (!isCeoStickerSheetToolName(toolName)) return false;
    if (String(status || "").trim().toLowerCase() !== "success") return false;
    if (String(turn?.source || "").trim().toLowerCase() === "history") return false;
    const keys = ensureCeoContextLoadNoticeKeys(turn);
    let targetId = "";
    for (const candidate of Array.isArray(detailTexts) ? detailTexts : []) {
        targetId = ceoStickerSheetTargetFromText(candidate);
        if (targetId) break;
    }
    const noticeText = targetId ? `已加载表情 ${targetId}` : "已加载表情分类总览";
    const signature = `sticker:${targetId || noticeText}`;
    if (keys?.has(signature)) return true;
    keys?.add(signature);
    showCeoContextLoadNotice(noticeText, { kind: "sticker", riskLevel: "low" });
    return true;
}

function ceoPayloadStatus(detail = "") {
    const payload = parseJsonObjectText(detail);
    return {
        payload,
        status: String(payload?.status || "").trim().toLowerCase(),
    };
}

function resolveCeoToolEventStatus(event = {}) {
    const fallback = String(event?.status || "running").trim().toLowerCase() || "running";
    const { status } = ceoPayloadStatus(event?.text || "");
    if (status === "background_running") return "running";
    if (status === "completed") return "success";
    // 成败不再在这里扫结果正文判第二遍：帧上的 status 由执行侧按同一条判据算出，
    // 与账本里那一行同源。这里再判一次就会两条车道分叉——正文写着 "stopped" 的
    // 成功取消被画成感叹号，退出码非零的 exec 反过来在账本里变回 √。
    return fallback;
}

function buildCeoBackgroundPayload({ elapsedSeconds = Number.NaN, snapshotSummary = "", waitSeconds = Number.NaN } = {}) {
    const payload = { status: "background_running" };
    if (Number.isFinite(elapsedSeconds) && elapsedSeconds >= 0) payload.elapsed_seconds = elapsedSeconds;
    if (Number.isFinite(waitSeconds) && waitSeconds > 0) payload.recommended_wait_seconds = waitSeconds;
    if (snapshotSummary) payload.runtime_snapshot = { summary_text: snapshotSummary };
    return payload;
}

function clearCeoBackgroundDetailState(item) {
    if (!(item instanceof HTMLElement)) return;
    delete item.dataset.backgroundRunning;
    delete item.dataset.backgroundSummary;
    delete item.dataset.backgroundWaitSeconds;
}

function updateCeoBackgroundDetail(item) {
    if (!(item instanceof HTMLElement) || item.dataset.backgroundRunning !== "true") return;
    const toolName = String(item.dataset.toolName || "tool").trim() || "tool";
    const kind = String(item.dataset.progressKind || "").trim();
    const snapshotSummary = String(item.dataset.backgroundSummary || "").trim();
    const waitSeconds = Number.parseFloat(String(item.dataset.backgroundWaitSeconds || ""));
    const elapsedSeconds = resolveRuntimeSeconds(item);
    setCeoToolStepOutput(item, ceoFriendlyToolDetail(
        toolName,
        JSON.stringify(
            buildCeoBackgroundPayload({
                elapsedSeconds,
                snapshotSummary,
                waitSeconds,
            })
        ),
        "running",
        kind
    ));
}

function syncCeoBackgroundDetailState(item, { rawDetail = "" } = {}) {
    if (!(item instanceof HTMLElement)) return;
    const { payload, status } = ceoPayloadStatus(rawDetail);
    if (status !== "background_running") {
        clearCeoBackgroundDetailState(item);
        return;
    }
    item.dataset.backgroundRunning = "true";
    item.dataset.backgroundSummary = String(payload?.runtime_snapshot?.summary_text || "").trim();
    const waitSeconds = Number(payload?.recommended_wait_seconds);
    if (Number.isFinite(waitSeconds) && waitSeconds > 0) {
        item.dataset.backgroundWaitSeconds = String(waitSeconds);
    } else {
        delete item.dataset.backgroundWaitSeconds;
    }
}

function ceoFriendlyToolDetail(toolName = "", detail = "", status = "running", kind = "") {
    const normalizedTool = String(toolName || "").trim().toLowerCase();
    const raw = String(detail || "").trim();
    const lower = raw.toLowerCase();
    const normalizedKind = String(kind || "").trim().toLowerCase();
    const { payload, status: payloadStatus } = ceoPayloadStatus(raw);
    if (!raw) {
        if (status === "error") return "处理失败，请检查错误信息";
        if (status === "success") return "处理完成";
        return "正在处理中...";
    }
    if (payloadStatus === "background_running") {
        const snapshotSummary = String(payload?.runtime_snapshot?.summary_text || "").trim();
        const elapsedSeconds = Number(payload?.elapsed_seconds);
        const waitSeconds = Number(payload?.recommended_wait_seconds);
        const fragments = ["已转入后台继续运行"];
        if (Number.isFinite(elapsedSeconds) && elapsedSeconds >= 0) {
            fragments.push(`已等待 ${Math.round(elapsedSeconds)} 秒`);
        }
        if (snapshotSummary) fragments.push(snapshotSummary);
        if (Number.isFinite(waitSeconds) && waitSeconds > 0) {
            fragments.push(`建议约 ${Math.round(waitSeconds)} 秒后再跟进`);
        }
        return fragments.join("。");
    }
    if (status === "background") return "已转入后台运行，完成后自动回填结果";
    if (status === "error") {
        if (payload?.error) return `处理失败：${String(payload.error || "").trim()}`;
        if (lower.includes("timed out")) return "等待超时，已停止当前步骤";
        if (lower.includes("download failed")) return "下载失败，请检查网络或仓库可访问性";
        if (lower.includes("git command timed out")) return "Git 操作超时，已停止当前步骤";
        return `处理失败：${raw}`;
    }
    if (status === "success") {
        if (normalizedTool === "skill-installer" && payload?.ok) {
            const skillId = String(payload.skill_id || "").trim();
            const installedPath = String(payload.installed_path || "").trim();
            if (skillId && installedPath) return `技能 ${skillId} 已安装完成`;
            if (skillId) return `技能 ${skillId} 已安装完成`;
            return "技能已安装完成";
        }
        return raw || "处理完成";
    }
    if (normalizedTool === "skill-installer") {
        if (lower.includes("started")) return "开始安装技能";
        if (lower.includes("resolving")) return "正在确认技能来源和安装位置";
        if (lower.includes("fetching upstream repository")) return "正在从远程仓库获取技能文件";
        if (lower.includes("upstream fetched via git")) return "已获取技能文件，正在准备复制到项目";
        if (lower.includes("upstream fetched via download")) return "已下载技能文件，正在准备复制到项目";
        if (lower.includes("copied files into")) return "已复制技能文件，正在整理本地资源";
        if (lower.includes("installed ")) return "安装已完成，正在刷新本地资源";
    }
    if (normalizedKind === "tool_plan") return "正在规划下一步工具操作";
    if (normalizedKind === "tool") return `正在处理：${raw}`;
    return raw;
}

function ceoToolStage(toolName = "", detail = "", status = "running") {
    const normalizedTool = String(toolName || "").trim().toLowerCase();
    const lower = String(detail || "").trim().toLowerCase();
    const { status: payloadStatus } = ceoPayloadStatus(detail);
    if (payloadStatus === "background_running") {
        return { icon: "clock-3", spinning: false, meta: "后台运行中" };
    }
    if (status === "background") {
        return { icon: "clock-3", spinning: false, meta: "已转入后台运行" };
    }
    if (status === "error") {
        return { icon: "alert-triangle", spinning: false, meta: "处理失败" };
    }
    if (status === "success") {
        return { icon: "check", spinning: false, meta: "处理完成" };
    }
    if (normalizedTool === "skill-installer") {
        if (lower.includes("resolving")) return { icon: "search", spinning: false, meta: "正在确认技能来源" };
        if (lower.includes("fetching upstream repository")) return { icon: "download", spinning: true, meta: "正在获取技能文件" };
        if (lower.includes("fetched via")) return { icon: "package", spinning: false, meta: "已获取技能文件" };
        if (lower.includes("copied files into")) return { icon: "folder-open", spinning: false, meta: "正在整理本地资源" };
        if (lower.includes("installed ")) return { icon: "refresh-cw", spinning: true, meta: "正在刷新资源索引" };
        if (lower.includes("started")) return { icon: "loader", spinning: true, meta: "正在准备安装技能" };
    }
    return { icon: "loader", spinning: true, meta: "正在处理中" };
}

function renderCeoToolIcon(iconWrap, iconName = "loader") {
    if (!(iconWrap instanceof HTMLElement)) return;
    const nextIcon = String(iconName || "loader").trim() || "loader";
    if (iconWrap.dataset.iconName === nextIcon && iconWrap.querySelector("svg")) return;
    iconWrap.dataset.iconName = nextIcon;
    iconWrap.innerHTML = `<i data-lucide="${esc(nextIcon)}"></i>`;
}

// 在飞工具与账本里的工具卡共用同一颗前置状态图标：运行中转圈、完成 √、失败 ！。
// 图标名与配色沿用工具卡那一套（tasks/node-detail.js 的 renderTraceToolStatusIcon）。
function ceoToolStatusIcon(status = "running") {
    const normalized = String(status || "").trim().toLowerCase();
    if (normalized === "success") return { name: "check", tone: "is-success" };
    if (normalized === "error") return { name: "alert-circle", tone: "is-error" };
    if (normalized === "paused") return { name: "pause", tone: "is-paused" };
    if (normalized === "background" || normalized === "background_running") return { name: "clock-3", tone: "is-running" };
    return { name: "loader", tone: "is-running" };
}

function normalizeInteractionDetailText(text = "") {
    return readableText(text, { decodeEscapes: true, emptyText: "" }).replace(/\r\n?/g, "\n").trim();
}

function ceoToolStepIsPending(status = "") {
    const normalized = String(status || "").trim().toLowerCase();
    return normalized === "running"
        || normalized === "queued"
        || normalized === "background"
        || normalized === "background_running";
}

function compactInteractionTime(value = "") {
    const text = String(value || "").trim();
    if (!text) return "";
    return typeof formatCompactTime === "function" ? formatCompactTime(text) : text;
}

// 实时工具行默认只画「状态图标 + 工具名」这一行，结果不常驻在行下：同一批并行工具
// 挤在一条 nowrap 条带里，预览会把兄弟行推出可视区，条带高度也会随帧跳动。点开这一
// 行得到与账本工具卡同一个「参数 / 工具输出」面板（同样是字段标题 + 各自封顶的代码
// 框）；工具还没交结果时输出框先写「正在等待输出」，结果帧到达后同一框换成结果正文。
function fillLiveToolField(fieldEl, labelText, codeText) {
    if (!(fieldEl instanceof HTMLElement)) return;
    const labelEl = fieldEl.querySelector(".task-trace-label");
    if (labelEl instanceof HTMLElement && labelEl.textContent !== labelText) labelEl.textContent = labelText;
    const codeEl = fieldEl.querySelector(".task-trace-code");
    if (codeEl instanceof HTMLElement) setTextContentPreservingScroll(codeEl, codeText);
}

// 在飞 chip 与它的面板分居两个容器（条带里 / 条带下方，与账本 .task-trace-round-tools 同构）。
// 一次只开一颗：展开这一颗时把**整条轨道**上其它已展开的面板收回（跨轮也收，条带有多条）。
// 条带 children 不变，只改下方高度。
function collapseSiblingCeoToolPanels(item) {
    const container = typeof item?.closest === "function"
        ? item.closest(".task-trace-live-steps")
        : null;
    const chips = container && typeof container.querySelectorAll === "function"
        ? Array.from(container.querySelectorAll(".task-trace-round-chip") || [])
        : Array.from(item?.parentElement?.children || []);
    chips.forEach((sibling) => {
        if (!sibling || sibling === item || typeof sibling !== "object") return;
        if (sibling.dataset?.outputExpanded !== "true") return;
        sibling.dataset.outputExpanded = "false";
        syncCeoToolStepOutput(sibling);
    });
}

function syncCeoToolStepOutput(item) {
    if (!(item instanceof HTMLElement)) return;
    const panelEl = ceoLiveToolPanelFor(item);
    const expanded = item.dataset.outputExpanded === "true";
    const detailText = normalizeInteractionDetailText(item.dataset.detailText || "");
    const rawArgumentsText = String(item.dataset.argumentsText || "").trim();
    // 参数框先显示截断 hint；点开时按 tool_call_id 回取完整 JSON 并排版。
    // outputHydrated 之后不要再用 hint 覆盖已回取的全文。
    const argumentsText = rawArgumentsText.startsWith("{") || rawArgumentsText.startsWith("[")
        ? rawArgumentsText
        : normalizeInteractionDetailText(rawArgumentsText);
    const pending = ceoToolStepIsPending(item.dataset.stepState);
    const startedText = compactInteractionTime(item.dataset.startedAt);
    const finishedText = compactInteractionTime(item.dataset.finishedAt);
    if (panelEl instanceof HTMLElement) {
        const argsField = panelEl.querySelector(".live-tool-field-arguments");
        const argsCode = argsField?.querySelector(".task-trace-code");
        const argsHydrated = argsCode?.dataset?.outputHydrated === "true";
        fillLiveToolField(
            argsField,
            startedText ? `参数 · 开始 ${startedText}` : "参数",
            argsHydrated ? String(argsCode.textContent || "") : (argumentsText || "无参数"),
        );
        fillLiveToolField(
            panelEl.querySelector(".live-tool-field-output"),
            finishedText ? `工具输出 · 结束 ${finishedText}` : "工具输出",
            detailText || (pending ? CEO_TOOL_OUTPUT_PENDING_TEXT : "暂无工具输出"),
        );
        const hidePanel = !expanded;
        // hidden 的往返赋值同样会触发浏览器回收滚动位置,状态没变就不写。
        if (panelEl.hidden !== hidePanel) panelEl.hidden = hidePanel;
        panelEl.classList?.toggle?.("is-active", expanded);
    }
    // chip 用账本的选中态：底色由 .task-trace-round-chip.is-active 给，读屏靠 aria-pressed。
    item.classList.toggle("is-active", expanded);
    if (typeof item.setAttribute === "function") item.setAttribute("aria-pressed", expanded ? "true" : "false");
}

function setCeoToolStepOutput(item, detail = "") {
    if (!(item instanceof HTMLElement)) return;
    item.dataset.detailText = normalizeInteractionDetailText(detail);
    syncCeoToolStepOutput(item);
}

function toggleCeoToolStepOutput(item) {
    if (!(item instanceof HTMLElement)) return;
    const next = item.dataset.outputExpanded === "true" ? "false" : "true";
    if (next === "true") collapseSiblingCeoToolPanels(item);
    item.dataset.outputExpanded = next;
    syncCeoToolStepOutput(item);
    if (item.dataset.outputExpanded === "true") {
        void ensureCeoToolStepFullOutput(item);
        const argsCode = ceoLiveToolPanelFor(item)?.querySelector?.(".live-tool-field-arguments .task-trace-code");
        if (argsCode) void ensureTraceArgumentsCodeBlockContent(argsCode);
    }
    // 用户点开/收起这一颗是意图，重建（含交接给账本）后还开在它上面。
    const turn = ceoTurnFromElement(item);
    const callKey = ceoToolCallKey(item.dataset?.toolCallId || "");
    if (turn && callKey) {
        recordToolExpansion(turn, callKey, next === "true");
    }
}

async function copyCeoBubbleContent(button) {
    if (!(button instanceof HTMLElement)) return;
    // 复制的是气泡里渲染出来的可见文本:轨道回合只取正文(不含回合轨道),
    // 普通气泡取 msg-content。历史回放与 live 收尾都走同一份 DOM,无需回源。
    const message = button.closest(".message");
    const source = message?.querySelector?.(".assistant-text") || message?.querySelector?.(".msg-content");
    const text = String(source?.innerText ?? source?.textContent ?? "").trim();
    if (!text) {
        if (typeof flashTraceCopyButton === "function") flashTraceCopyButton(button, false);
        showToast({ title: "没有可复制的内容", text: "该消息暂无正文。", kind: "error" });
        return;
    }
    const copied = await copyTextToClipboard(text);
    if (typeof flashTraceCopyButton === "function") flashTraceCopyButton(button, !!copied);
    showToast({
        title: copied ? "已复制" : "复制失败",
        text: copied ? "消息内容已复制到剪贴板。" : "请手动选中文本后复制。",
        kind: copied ? "success" : "error",
    });
}

async function copyCeoSessionId(button) {
    if (!(button instanceof HTMLElement)) return;
    const text = String(button.dataset.sessionCopyId || "").trim();
    if (!text) return;
    let copied = false;
    // copyTextToClipboard 不吞异常:剪贴板被拒时也必须落到失败反馈，否则点了毫无反应。
    try {
        copied = await copyTextToClipboard(text);
    } catch (error) {
        void error;
    }
    if (typeof flashTraceCopyButton === "function") flashTraceCopyButton(button, !!copied);
    showToast({
        title: copied ? "已复制" : "复制失败",
        text: copied ? "会话 ID 已复制到剪贴板。" : "请手动选中文本后复制。",
        kind: copied ? "success" : "error",
    });
}

// 在飞 chip 与账本 / 节点详情共用一份内容模型（tasks/node-detail.js 的 buildRoundToolChipModel）：
// 状态、标题、图标、has-purpose 宽度规则、data-tool-call-id 都从那里出，这里只负责把它建成 DOM。
// 账本渲染模块缺席时（只装 app 的精简宿主）退回最小一档，别让整条实时线因为少一个模块就崩。
function ceoLiveToolChipModel(step = {}) {
    if (typeof buildRoundToolChipModel === "function") return buildRoundToolChipModel(step);
    const status = String(step?.status || "running").trim().toLowerCase() || "running";
    const spec = ceoToolStatusIconSpec(status);
    return {
        toolCallId: String(step?.tool_call_id || "").trim(),
        status,
        normalizedStatus: status,
        titleText: toolDisplayTitle(step?.tool_name, normalizeToolPurposeText(step?.tool_purpose)),
        leadingIcon: { kind: "status", className: `tool-status-icon ${spec.tone}`, iconName: spec.name },
        kindIcon: null,
        classes: ["task-trace-round-chip", status],
    };
}

// 状态位图标与账本 chip 同一套：成功 √、失败 ！、暂停 ⏸、未收尾 ！(橙)、后台 🕒、在跑转圈。
// 这份映射只在账本渲染模块缺席的降级档用到，正式档由 buildRoundToolChipModel 给。
function ceoToolStatusIconSpec(status = "running") {
    const normalized = String(status || "").trim().toLowerCase();
    if (normalized === "success") return { name: "check", tone: "is-success" };
    if (normalized === "error") return { name: "alert-circle", tone: "is-error" };
    if (normalized === "paused") return { name: "pause", tone: "is-paused" };
    if (normalized === "interrupted") return { name: "alert-circle", tone: "is-interrupted" };
    if (normalized === "background" || normalized === "background_running") return { name: "clock-3", tone: "is-running" };
    return { name: "loader", tone: "is-running" };
}

function createCeoLiveToolIconEl(icon = null) {
    const el = document.createElement("span");
    el.setAttribute("aria-hidden", "true");
    el.className = String(icon?.className || "").trim() || "tool-status-icon is-running";
    if (icon?.iconName) el.dataset.iconName = icon.iconName;
    el.innerHTML = icon?.iconName ? `<i data-lucide="${esc(icon.iconName)}"></i>` : "";
    return el;
}

// 与账本 renderExecutionRoundToolChip 的标签同一副骨架（label → 图标 → 标题）：
// 在飞与落定后是同一颗 chip，只是画在不同容器里。
function buildCeoLiveToolChip(chip) {
    if (!(chip instanceof HTMLElement)) return null;
    const label = document.createElement("span");
    label.className = "task-trace-round-chip-label";
    const titleEl = document.createElement("span");
    titleEl.className = "task-trace-round-chip-title";
    label.appendChild(titleEl);
    chip.appendChild(label);
    chip.liveLabelEl = label;
    chip.liveTitleEl = titleEl;
    chip.liveIconEl = null;
    chip.liveKindIconEl = null;
    return chip;
}

// 状态帧只换左侧图标：图标位按模型重贴到标题之前，chip 本身（宽度、顺序、行数）不动。
function applyCeoLiveToolChipIcons(chip, model) {
    if (!(chip instanceof HTMLElement) || !(chip.liveLabelEl instanceof HTMLElement)) return;
    const label = chip.liveLabelEl;
    const leading = model?.leadingIcon || null;
    const kindIcon = model?.kindIcon || null;
    const iconKey = [
        leading ? `${leading.className}/${leading.iconName}` : "",
        kindIcon ? `${kindIcon.className}/${kindIcon.iconName}` : "",
    ].join("|");
    if (chip.dataset.iconKey === iconKey && (chip.liveIconEl || chip.liveKindIconEl || !iconKey)) return;
    // 旧图标先摘掉，再按顺序插回标题之前：图标位固定在左侧，标题永远在最后。
    [chip.liveIconEl, chip.liveKindIconEl].forEach((el) => {
        if (el instanceof HTMLElement && el.parentElement === label && typeof label.removeChild === "function") {
            label.removeChild(el);
        }
    });
    chip.liveIconEl = null;
    chip.liveKindIconEl = null;
    const insertIcon = (icon) => {
        const el = createCeoLiveToolIconEl(icon);
        if (typeof label.insertBefore === "function") label.insertBefore(el, chip.liveTitleEl || null);
        else label.appendChild(el);
        return el;
    };
    if (leading) chip.liveIconEl = insertIcon(leading);
    if (kindIcon) chip.liveKindIconEl = insertIcon(kindIcon);
    chip.dataset.iconKey = iconKey;
}

function applyCeoToolStepState(item, { status = "running", toolName = "tool", purpose = "", detail = "", toolCallId = "", kind = "", allowEmptyOutput = false } = {}) {
    if (!(item instanceof HTMLElement)) return;
    const statusLabel = ({ running: "进行中", success: "完成", error: "出错", background: "后台运行", background_running: "后台运行" })[status] || "更新";
    const chipStatus = String(status || "").trim().toLowerCase();
    item.dataset.stepState = status;
    item.dataset.traceStatus = chipStatus;
    item.dataset.toolName = String(toolName || "tool").trim() || "tool";
    if (toolCallId && item.dataset.ceoOwner !== "ledger") item.dataset.toolCallId = toolCallId;
    item.dataset.progressKind = String(kind || "").trim();
    // 面板建行时 chip 还没有 tool_call_id：这里补上，面板与 chip 按同一个 key 对得上。
    const livePanelEl = item.livePanelEl;
    if (livePanelEl instanceof HTMLElement && toolCallId && item.dataset.ceoOwner !== "ledger") {
        livePanelEl.dataset.toolKey = ceoToolCallKey(toolCallId) || toolCallId;
    }
    // 标题用原始 tool_id：与账本里工具卡（chip 标题）同字，运行中与完成后不换名字。
    // exec 带 purpose 时两边都只画那一句动机（toolDisplayTitle）。purpose 只有
    // 开跑帧带，后台收尾那条路重贴状态时不带，所以记在行上，后续帧不会把标题擦回去。
    const incomingPurpose = normalizeToolPurposeText(purpose);
    if (incomingPurpose) item.dataset.toolPurpose = incomingPurpose;
    const purposeText = incomingPurpose || String(item.dataset.toolPurpose || "").trim();
    // 实时帧只在开跑那一帧带路径；按 call id 记住，收尾帧/账本接手时标题不掉扩展名。
    if (typeof rememberTraceToolArgumentsPath === "function") {
        rememberTraceToolArgumentsPath(toolCallId, item.dataset.argumentsPath || "");
    }
    // 与账本 / 节点详情同一份模型：标题、图标、has-purpose 宽度规则、状态类都在里面。
    const model = ceoLiveToolChipModel({
        tool_name: toolName,
        tool_call_id: String(toolCallId || "").trim(),
        status: chipStatus,
        tool_purpose: purposeText,
        arguments_text: item.dataset.argumentsText || "",
        arguments_path: item.dataset.argumentsPath || "",
    });
    const classes = Array.isArray(model?.classes) && model.classes.length
        ? [...model.classes]
        : ["task-trace-round-chip", chipStatus];
    if (item.dataset.outputExpanded === "true") classes.push("is-active");
    item.className = classes.join(" ");
    const titleText = String(model?.titleText || "");
    if (item.liveTitleEl instanceof HTMLElement) {
        if (item.liveTitleEl.textContent !== titleText) item.liveTitleEl.textContent = titleText;
    } else {
        const titleEl = typeof item.querySelector === "function" ? item.querySelector(".task-trace-round-chip-title") : null;
        if (titleEl) titleEl.textContent = titleText;
    }
    applyCeoLiveToolChipIcons(item, model);
    setCeoToolStepOutput(item, allowEmptyOutput ? detail : (detail || `${ceoFriendlyToolName(toolName)}${statusLabel}`));
}

function parseIsoTimestamp(value) {
    const text = String(value || "").trim();
    if (!text) return null;
    const parsed = Date.parse(text);
    return Number.isFinite(parsed) ? parsed : null;
}

function formatElapsedDuration(totalSeconds) {
    const value = Number(totalSeconds);
    if (!Number.isFinite(value) || value < 0) return "";
    const seconds = Math.max(0, Math.floor(value));
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const remain = seconds % 60;
    if (hours > 0) return `${hours}小时${minutes}分${remain}秒`;
    if (minutes > 0) return `${minutes}分${remain}秒`;
    return `${remain}秒`;
}

function resolveRuntimeSeconds(element) {
    if (!(element instanceof HTMLElement)) return null;
    const explicitElapsed = Number.parseFloat(String(element.dataset.elapsedSeconds || ""));
    const status = String(element.dataset.stepState || element.dataset.traceStatus || "").trim().toLowerCase();
    const startedAt = parseIsoTimestamp(element.dataset.startedAt || "");
    if (startedAt === null) return null;
    const finishedAt = parseIsoTimestamp(element.dataset.finishedAt || "");
    const liveElapsed = Math.max(0, Math.floor(((finishedAt !== null ? finishedAt : Date.now()) - startedAt) / 1000));
    if (status === "running" && finishedAt === null) {
        return Number.isFinite(explicitElapsed) && explicitElapsed >= 0
            ? Math.max(explicitElapsed, liveElapsed)
            : liveElapsed;
    }
    if (Number.isFinite(explicitElapsed) && explicitElapsed >= 0) return explicitElapsed;
    return liveElapsed;
}

function updateRuntimeBadge(element, runtimeEl, { runningPrefix = "已运行 ", donePrefix = "耗时 " } = {}) {
    if (!(element instanceof HTMLElement) || !(runtimeEl instanceof HTMLElement)) return;
    const seconds = resolveRuntimeSeconds(element);
    if (!Number.isFinite(seconds)) {
        runtimeEl.hidden = true;
        runtimeEl.textContent = "";
        return;
    }
    const status = String(element.dataset.stepState || element.dataset.traceStatus || "").trim().toLowerCase();
    runtimeEl.hidden = false;
    runtimeEl.textContent = `${status === "running" ? runningPrefix : donePrefix}${formatElapsedDuration(seconds)}`;
}

// 折叠后只剩汇总行，秒数旁边报「最新收尾的那一跳工具」（`39s   编辑 XX 文件`）：
// 报中途文本条数没有信息量，模型调用轮数已经由 token 行的「轮数」表达。
// 标题与展开时的行同一份写法，没有专门写法的工具退成「调用 xxx 工具」。
const CEO_FLOW_TOOL_LABEL_MIN_GAP_MS = 200;

function ceoFlowToolRowTitle(row) {
    const titleEl = row?.querySelector?.(".interaction-step-title")
        || row?.querySelector?.(".task-trace-round-chip-title");
    return String(titleEl?.textContent || "").trim();
}

// 没有专门写法的工具，标题就是裸 tool_id（`create_async_task`）：补成人话的一句。
function ceoFlowToolLabel(title) {
    const text = String(title || "").trim();
    if (!text) return "";
    return /^[A-Za-z][A-Za-z0-9_.-]*$/.test(text) ? `调用 ${text} 工具` : text;
}

// 一批 chip 里只有「谁也说不清文件名/动机」的泛称：裸 tool id、被补成「调用 X 工具」的
// 那一形，以及文件类工具在参数被截断时的兜底写法。同一个 tool_call_id 会有两颗 chip
// （账本尾巴只有截断参数 → 泛称；实时帧带路径/purpose → 具体），读数要在两者里挑。
const CEO_FLOW_GENERIC_TITLES = new Set([
    "打开文件",
    "写入文件",
    "编辑文件",
    "删除文件",
    "复制文件",
    "移动文件",
    "查看文件信息",
    "提议修改文件",
]);

// 0 = 泛称，1 = 具体标题。只用于汇总行的取舍，不改 `ceoFlowToolLabel` 的文案。
function ceoFlowTitleRank(text) {
    const value = String(text || "").trim();
    if (!value) return 0;
    if (/^[A-Za-z][A-Za-z0-9_.-]*$/.test(value)) return 0;
    if (/^调用 [A-Za-z][A-Za-z0-9_.-]* 工具$/.test(value)) return 0;
    return CEO_FLOW_GENERIC_TITLES.has(value) ? 0 : 1;
}

// 轨道里的工具行（实时条带与账本 chip 同形，都按发起顺序追加）。身份用 tool_call_id：
// 同一次调用在两条车道上各有一颗 chip，靠它认成同一件事——两版只留信息量高的那版，
// 但位置仍按它第一次出现的次序（「最新发起的那一跳」指的是发起顺序，不是渲染顺序）。
function ceoFlowToolRows(turn) {
    const listEl = turn?.listEl;
    if (!listEl?.querySelectorAll) return [];
    const rows = Array.from(
        listEl.querySelectorAll(".task-trace-live-steps .interaction-step, .task-trace-round-chip") || []
    );
    const items = [];
    const indexByIdentity = new Map();
    rows.forEach((row) => {
        if (!row || row.hidden) return;
        // 批次被实时行接管时，账本里同一次调用的 chip 是藏着的（宿主的 hidden 或整组的
        // is-tool-shadowed）：藏着的那份不算"看得见的最新"。
        if (typeof row.closest === "function" && row.closest("[hidden], .is-tool-shadowed")) return;
        const title = ceoFlowToolRowTitle(row);
        const label = ceoFlowToolLabel(title);
        if (!label) return;
        const rawId = String(row.dataset?.toolCallId || "").trim();
        const identity = ceoToolCallKey(rawId) || (rawId ? rawId : `label:${label}`);
        const live = typeof row.closest === "function" && !!row.closest(".task-trace-live-steps");
        const candidate = { id: identity, label, rank: ceoFlowTitleRank(title), live };
        const position = indexByIdentity.get(identity);
        if (position === undefined) {
            indexByIdentity.set(identity, items.length);
            items.push(candidate);
            return;
        }
        // 标题信息量高者优先；同档 live 优先（实时帧带路径/purpose）；再同档取后到的。
        const current = items[position];
        if (candidate.rank > current.rank || (candidate.rank === current.rank && (candidate.live || !current.live))) {
            items[position] = candidate;
        }
    });
    return items.map((item) => ({ id: item.id, label: item.label }));
}

// 读数报"最新发起的那一跳"：按创建顺序取最后一行，不看完成时刻。完成时刻只到秒，同批
// 并行收尾会并列；收尾后的非终态帧还会把它删掉。按它决胜就会在两条工具之间来回跳。
//
// 只认"又有一个调用发起了"：记下已经当过读数的 tool_call_id，只有没见过的 id 才能改写
// 这一行。账本重建、实时条带搬到别的组、同一批重排都不会把读数拽回更早的那一跳。
//
// 同一次调用例外：两条车道标题不一致时（账本尾巴只有泛称、实时帧带真实标题），标题只
// 许升不许降——泛称能升级成具体标题，具体标题不许被后面的泛称盖回去。
function resolveCeoFlowToolUsageLabel(turn, nowMs) {
    const shown = String(turn?.flowUsageToolLabel || "");
    const rows = ceoFlowToolRows(turn);
    const seen = turn?.flowUsageSeenToolIds instanceof Set ? turn.flowUsageSeenToolIds : null;
    if (!seen) {
        // 首帧（刷新后重建、切会话、历史回合）：把现有调用都记下，读数取最新发起的那一跳。
        turn.flowUsageSeenToolIds = new Set(rows.map((row) => row.id));
        if (!rows.length) return shown;
        const latest = rows[rows.length - 1];
        turn.flowUsageToolLabel = latest.label;
        turn.flowUsageToolLabelId = latest.id;
        turn.flowUsageToolLabelAt = nowMs;
        return latest.label;
    }
    const latest = rows[rows.length - 1];
    const shownId = String(turn?.flowUsageToolLabelId || "");
    if (latest && shownId && latest.id === shownId) {
        // 同一次调用：只有"泛称 → 具体"算新信息，其余（包括具体 → 泛称）一个字都不改。
        if (ceoFlowTitleRank(latest.label) <= ceoFlowTitleRank(shown)) return shown;
        const lastAt = Number(turn?.flowUsageToolLabelAt) || 0;
        if (shown && nowMs - lastAt < CEO_FLOW_TOOL_LABEL_MIN_GAP_MS) {
            if (!turn.flowUsageToolLabelTimer && typeof setTimeout === "function") {
                turn.flowUsageToolLabelTimer = setTimeout(() => {
                    turn.flowUsageToolLabelTimer = null;
                    refreshCeoFlowUsage(turn);
                }, Math.max(0, CEO_FLOW_TOOL_LABEL_MIN_GAP_MS - (nowMs - lastAt)));
            }
            return shown;
        }
        turn.flowUsageToolLabel = latest.label;
        turn.flowUsageToolLabelAt = nowMs;
        return latest.label;
    }
    const fresh = rows.filter((row) => !seen.has(row.id));
    if (!fresh.length) return shown;
    const candidate = fresh[fresh.length - 1];
    if (candidate.label === shown) {
        fresh.forEach((row) => seen.add(row.id));
        // 读数没换字也要认账：不把 id 挪过来，后续同 id 的升级就全落空。
        turn.flowUsageToolLabelId = candidate.id;
        return shown;
    }
    const lastAt = Number(turn?.flowUsageToolLabelAt) || 0;
    if (!shown || nowMs - lastAt >= CEO_FLOW_TOOL_LABEL_MIN_GAP_MS) {
        fresh.forEach((row) => seen.add(row.id));
        turn.flowUsageToolLabel = candidate.label;
        turn.flowUsageToolLabelId = candidate.id;
        turn.flowUsageToolLabelAt = nowMs;
        return candidate.label;
    }
    if (!turn.flowUsageToolLabelTimer && typeof setTimeout === "function") {
        turn.flowUsageToolLabelTimer = setTimeout(() => {
            turn.flowUsageToolLabelTimer = null;
            refreshCeoFlowUsage(turn);
        }, Math.max(0, CEO_FLOW_TOOL_LABEL_MIN_GAP_MS - (nowMs - lastAt)));
    }
    return shown;
}

// 汇总行标题能长到哪儿：正文那条竖线的右缘减去这一行文字的起点。
// 省略号是 CSS 画在盒子右端的，所以正文实际写到的位置正好是「右缘 − 省略号长度」，
// 省略号自己贴在那条线上。多出来的那段落在汇总行的右内边距里，不出卡片。
function ceoFlowUsageMaxWidthPx(usage) {
    const flow = usage?.closest?.(".interaction-flow") || null;
    const column = flow?.parentElement || null;
    if (!(flow instanceof HTMLElement) || !(column instanceof HTMLElement)) return 0;
    const usageRect = usage.getBoundingClientRect();
    const columnRect = column.getBoundingClientRect();
    if (!(columnRect.width > 0) || !(usageRect.height > 0)) return 0;
    // 视口读数要减回本地像素：max-width 写在 body 子树里，渲染时会再乘一次 zoom。
    const width = (columnRect.right - usageRect.left) / ceoUiZoomFactor();
    return width > 0 ? width : 0;
}

function syncCeoFlowUsageWidth(usage) {
    if (!usage?.style || typeof usage.getBoundingClientRect !== "function") return 0;
    const width = ceoFlowUsageMaxWidthPx(usage);
    if (!(width > 0)) {
        usage.style.maxWidth = "";
        if (usage.dataset) delete usage.dataset.flowUsageMaxWidth;
        return 0;
    }
    const value = `${Math.round(width * 100) / 100}px`;
    if (usage.dataset?.flowUsageMaxWidth === value) return width;
    if (usage.dataset) usage.dataset.flowUsageMaxWidth = value;
    usage.style.maxWidth = value;
    return width;
}

// 窗口、字号、缩放变化都会让这条线挪位置：整页扫一遍，只有值真的变了才写。
function syncCeoFlowUsageWidths() {
    document.querySelectorAll?.(".interaction-flow-usage")?.forEach((usage) => syncCeoFlowUsageWidth(usage));
}

// 头部秒数按本轮起点与终点现算：整帧重建只算一次，长回合跑着的时候读数会停在上一帧；
// 每秒重算一次才会持续往上加，收尾帧落下 completedAt 后定稿。
// 标题按可用宽度自己截：CSS 的 ellipsis 在字符边界停下，右端会留 0~1 个字的空档，
// 跟正文右缘对不齐；这里直接拿这一行自己的排版当尺子（fits 写一次候选、读一次是否还溢出），
// 二分出「可用宽度 − 省略号」能放下的最长前缀，再补一个省略号。
function ceoFlowFitLabel(text, fits) {
    const value = String(text || "");
    if (!value || typeof fits !== "function") return value;
    const ellipsis = "\u2026";
    if (fits(value)) return value;
    let low = 0;
    let high = value.length;
    while (low < high) {
        const mid = Math.ceil((low + high) / 2);
        if (fits(`${value.slice(0, mid).trimEnd()}${ellipsis}`)) low = mid;
        else high = mid - 1;
    }
    return low > 0 ? `${value.slice(0, low).trimEnd()}${ellipsis}` : ellipsis;
}

// 头部秒数按本轮起点与终点现算：整帧重建只算一次，长回合跑着的时候读数会停在上一帧；
// 每秒重算一次才会持续往上加，收尾帧落下 completedAt 后定稿。
function refreshCeoFlowUsage(turn) {
    if (!turn?.flowUsageEl || !turn?.flowEl || turn.flowEl.hidden) return;
    const usage = turn.flowUsageEl;
    const seconds = ceoTurnElapsedSeconds(turn);
    const base = seconds === null ? "--" : (formatCeoExecutionSeconds(seconds) || "--");
    const label = resolveCeoFlowToolUsageLabel(turn, Date.now());
    const fullText = label ? `${base}\u00a0\u00a0\u00a0${label}` : base;
    // 先落一版完整读数：空盒量不出它所在的列，截断要靠这一行撑出来的高度。
    if (usage.textContent !== fullText) usage.textContent = fullText;
    const maxWidth = syncCeoFlowUsageWidth(usage);
    if (!label) {
        turn.flowUsageFitKey = "";
        return;
    }
    // 截断跟「读数 + 标签 + 可用宽度 + 字号 + 缩放」有关：都没变就复用上一帧量好的成品；
    // 真溢出了（换了缩放、字体晚到）也重截一次，同一段文字在不同缩放下排版宽度并不完全等价。
    const fitKey = `${base}|${label}|${Math.round(maxWidth * 100)}|${getComputedStyle?.(usage)?.fontSize || ""}|${ceoUiZoomFactor()}`;
    const overflowing = usage.clientWidth > 0 && usage.scrollWidth > usage.clientWidth;
    if (turn.flowUsageFitKey !== fitKey || overflowing) {
        turn.flowUsageFitKey = fitKey;
        // 量不了（这一行还没排出来）就原样放着，CSS 的省略号照样兜底。
        turn.flowUsageFitLabel = usage.clientWidth > 0
            ? ceoFlowFitLabel(label, (candidate) => {
                usage.textContent = `${base}\u00a0\u00a0\u00a0${candidate}`;
                return usage.scrollWidth <= usage.clientWidth;
            })
            : label;
    }
    const text = `${base}\u00a0\u00a0\u00a0${turn.flowUsageFitLabel || label}`;
    if (usage.textContent !== text) usage.textContent = text;
}

function refreshLiveDurationBadges() {
    // 在飞行不再挂本行计时（总时长只看流程头部），但后台转运行的那句读数
    // 里的“已等待 N 秒”仍要每秒跟着走。
    document.querySelectorAll(".task-trace-live-strip > .task-trace-round-chip").forEach((item) => {
        if (!(item instanceof HTMLElement)) return;
        updateCeoBackgroundDetail(item);
    });
    document.querySelectorAll(".task-trace-step").forEach((item) => {
        if (!(item instanceof HTMLElement)) return;
        const runtimeEl = item.querySelector(".task-trace-runtime");
        if (!(runtimeEl instanceof HTMLElement)) return;
        updateRuntimeBadge(item, runtimeEl);
    });
    (Array.isArray(S.ceoPendingTurns) ? S.ceoPendingTurns : []).forEach((turn) => {
        refreshCeoFlowUsage(turn);
        // 正文还在流式长高：线每秒跟一次末条的位置，别停在上一帧。
        syncCeoFlowGuideLength(turn);
    });
    // 每秒顺手校一次圆心：字体晚换、布局晚定都会让首帧量到的 y 过期，这里自愈（值没变就不写）。
    syncCeoFlowDotGeometry();
    if (typeof refreshTaskWorkerState === "function") {
        refreshTaskWorkerState({ render: S.view === "tasks" });
    }
}

function startLiveDurationTicker() {
    if (S.liveDurationIntervalId) return;
    S.liveDurationIntervalId = window.setInterval(refreshLiveDurationBadges, 1000);
    refreshLiveDurationBadges();
}

function stopLiveDurationTicker() {
    if (!S.liveDurationIntervalId) return;
    window.clearInterval(S.liveDurationIntervalId);
    S.liveDurationIntervalId = null;
}

function ceoLastTraceStepEl(turn) {
    if (!turn?.listEl || typeof turn.listEl.querySelectorAll !== "function") return null;
    const steps = turn.listEl.querySelectorAll(".task-trace-step");
    return steps && steps.length ? steps[steps.length - 1] : null;
}

// 账本里的 tool_call_id 是 "call_x|fc_y" 这种合成形
// （g3ku/providers/responses_protocol_helpers.py 拼的），实时帧可能只带前半段，
// 两边都按前半段比才认得出同一次调用。与 g3ku/runtime/tool_history.py 的
// extract_call_id 同一个口径。
function ceoToolCallKey(value = "") {
    const raw = String(value || "").trim();
    if (!raw) return "";
    const separator = raw.indexOf("|");
    return separator >= 0 ? raw.slice(0, separator) : raw;
}

function ceoCommittedToolCallKeys(summary = null) {
    const keys = new Set();
    (Array.isArray(summary?.turns) ? summary.turns : []).forEach((turn) => {
        (Array.isArray(turn?.tools) ? turn.tools : []).forEach((tool) => {
            const key = ceoToolCallKey(tool?.tool_call_id);
            if (key) keys.add(key);
        });
    });
    return keys;
}

// 实时工具行的跟随态：新行追加时贴底；用户上滚超过一行余量就停止跟随，
// 自己滑回底部再恢复。程序化贴底会打一个标记，避免被自己派发的 scroll 判成用户手势。
const CEO_LIVE_TOOL_FOLLOW_GAP_PX = 24;

function ceoLiveToolListScrollGap(list) {
    if (!list) return 0;
    const scrollHeight = Number(list.scrollHeight) || 0;
    const clientHeight = Number(list.clientHeight) || 0;
    const scrollTop = Number(list.scrollTop) || 0;
    return Math.max(0, scrollHeight - clientHeight - scrollTop);
}

function bindCeoLiveToolFollow(turn) {
    const list = turn?.listEl;
    if (!list || turn.liveToolFollowBound) return;
    if (typeof list.addEventListener !== "function") return;
    turn.liveToolFollowBound = true;
    if (turn.liveToolFollowLatest === undefined) turn.liveToolFollowLatest = true;
    // 贴底写到底部后 gap 为 0，浏览器随后派发的那次 scroll 同样会被判成"仍在跟随"，
    // 不需要额外标记；用户上滚时 gap 变大，这里自然把跟随关掉。
    list.addEventListener("scroll", () => {
        turn.liveToolFollowLatest = ceoLiveToolListScrollGap(list) <= CEO_LIVE_TOOL_FOLLOW_GAP_PX;
    }, { passive: true });
}

function scrollCeoLiveToolListToBottom(turn) {
    const list = turn?.listEl;
    if (!list) return;
    bindCeoLiveToolFollow(turn);
    if (turn.liveToolFollowLatest === false) return;
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn) => setTimeout(fn, 16);
    raf(() => {
        if (!turn?.listEl || turn.liveToolFollowLatest === false) return;
        list.scrollTop = list.scrollHeight;
    });
}

// 条带的横向跟随：追加新 chip 后贴右；用户主动往左滑超过同一道余量就停止跟随，
// 自己滑回右端再恢复。纵向仍由上面那条列表跟随负责（多条批次）。
// 跟随态挂在条带元素自己身上：一轮一条带，各滚各的。
function ceoLiveStripScrollGap(strip) {
    if (!strip) return 0;
    const scrollWidth = Number(strip.scrollWidth) || 0;
    const clientWidth = Number(strip.clientWidth) || 0;
    const scrollLeft = Number(strip.scrollLeft) || 0;
    return Math.max(0, scrollWidth - clientWidth - scrollLeft);
}

// 右缘渐隐只在「还能继续右滚」时画：滑到最右就撤掉，不靠 CSS 静态判断（CSS 量不出内容宽度）。
function syncCeoLiveStripEdgeFade(strip) {
    if (!strip || !strip.classList) return;
    const canScrollRight = ceoLiveStripScrollGap(strip) > 1;
    strip.classList.toggle("is-scrollable-right", canScrollRight);
}

function bindCeoLiveStripFollow(strip) {
    if (!strip || strip.liveStripFollowBound) return;
    if (typeof strip.addEventListener !== "function") return;
    strip.liveStripFollowBound = true;
    if (strip.liveStripFollowLatest === undefined) strip.liveStripFollowLatest = true;
    strip.addEventListener("scroll", () => {
        strip.liveStripFollowLatest = ceoLiveStripScrollGap(strip) <= CEO_LIVE_TOOL_FOLLOW_GAP_PX;
        syncCeoLiveStripEdgeFade(strip);
    }, { passive: true });
}

function scrollCeoLiveStripToEnd(strip) {
    if (!strip) return;
    bindCeoLiveStripFollow(strip);
    if (strip.liveStripFollowLatest === false) {
        syncCeoLiveStripEdgeFade(strip);
        return;
    }
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn) => setTimeout(fn, 16);
    raf(() => {
        if (!strip || strip.liveStripFollowLatest === false) return;
        strip.scrollLeft = Number(strip.scrollWidth) || 0;
        syncCeoLiveStripEdgeFade(strip);
    });
}

function ceoLiveToolRoundKey(turnSeq) {
    const value = Number(turnSeq);
    return Number.isFinite(value) && value > 0 ? Math.floor(value) : 0;
}

// 一次模型轮 = 一条条带。帧上带的 `turn_seq` 决定落在哪一轮；没有这个键（老进程仍在跑、
// 旁路执行）就是第 0 轮——整条退成原来那条单条带，前端不必等后端一起升级。
function ceoLiveToolRounds(turn) {
    return Array.from(turn?.liveToolStepsEl?.children || [])
        .filter((el) => el?.classList?.contains?.("task-trace-live-round"));
}

function ceoLiveToolStripOf(roundEl) {
    if (!roundEl) return null;
    return Array.from(roundEl.children || [])
        .find((el) => el?.classList?.contains?.("task-trace-live-strip")) || null;
}

function ceoLiveToolPanelsOf(roundEl) {
    if (!roundEl) return null;
    return Array.from(roundEl.children || []).find((el) => (
        el?.classList?.contains?.("task-trace-live-panels")
        || el?.classList?.contains?.("task-trace-round-panels")
    )) || null;
}

// 所有条带里的 chip，按「轮次升序 + 轮内到达顺序」展开：凡是「看全部在飞 chip」的判据都走这里，
// 别再去数容器的 children——那是轮次，不是 chip。
function ceoLiveToolChips(turn) {
    return ceoLiveToolRounds(turn)
        .flatMap((roundEl) => Array.from(ceoLiveToolStripOf(roundEl)?.children || []));
}

function ceoLiveToolRoundOfChip(chip) {
    const roundEl = typeof chip?.closest === "function" ? chip.closest(".task-trace-live-round") : null;
    if (roundEl) return roundEl;
    return chip?.parentElement?.parentElement || null;
}

function ceoLiveToolRoundHost(turn, turnSeq = 0) {
    const container = turn?.liveToolStepsEl;
    if (!container) return null;
    const key = ceoLiveToolRoundKey(turnSeq);
    const rounds = ceoLiveToolRounds(turn);
    const existing = rounds.find((el) => String(el.dataset?.turnSeq || "0") === String(key));
    if (existing) return existing;
    const roundEl = document.createElement("div");
    roundEl.className = "task-trace-live-round";
    roundEl.dataset.turnSeq = String(key);
    const stripEl = document.createElement("div");
    stripEl.className = "task-trace-live-strip";
    // chip 是按钮：条带按「一轮工具」标注，读屏不会逐个念成列表。
    stripEl.setAttribute("role", "group");
    stripEl.setAttribute("aria-label", key ? `第 ${key} 轮工具` : "本批工具");
    roundEl.appendChild(stripEl);
    // 轮次按号升序摆：帧一般按号来，但暂存回放/迟到的帧可能带着更小的号；一律 append 会把
    // 「上一轮」画到本轮下面去。
    const nextRound = rounds.find((el) => Number(el.dataset?.turnSeq || 0) > key);
    if (nextRound && typeof container.insertBefore === "function") container.insertBefore(roundEl, nextRound);
    else container.appendChild(roundEl);
    return roundEl;
}

// 面板容器：每轮一份，挂在**本轮条带下方**；空时 CSS 把它整层收掉。
// 两个类名都在：`task-trace-round-panels` 沿用账本那套排法（交接时不跳），
// `task-trace-live-panels` 是在飞这一侧的入口——按轮定位容器时用它，
// 不与账本 DOM 抢同一个选择器。
function ceoLiveToolPanelsHost(turn, roundEl = null) {
    if (!turn) return null;
    const round = roundEl || ceoLiveToolRounds(turn).slice(-1)[0] || ceoLiveToolRoundHost(turn, 0);
    if (!round) return null;
    const existing = ceoLiveToolPanelsOf(round);
    if (existing) return existing;
    const container = document.createElement("div");
    container.className = "task-trace-round-panels task-trace-live-panels";
    round.appendChild(container);
    return container;
}

// 在飞容器自己的账本孪生轮次：账本上那些因为同一批调用还在飞而被影子藏起来的 chip 所在的
// 轮次。取最后一个——在飞调用在时间上就落在它后面。
function ceoLiveToolTwinRound(turn) {
    if (!turn?.listEl || !turn.liveToolBatchOpen) return null;
    if (typeof turn.listEl.querySelectorAll !== "function") return null;
    const liveKeys = new Set();
    ceoLiveToolChips(turn).forEach((chip) => {
        if (chip?.hidden) return;
        const key = ceoToolCallKey(chip?.dataset?.toolCallId);
        if (key) liveKeys.add(key);
    });
    if (!liveKeys.size) return null;
    let last = null;
    Array.from(turn.listEl.querySelectorAll(".task-trace-round-group") || []).forEach((roundEl) => {
        const chips = Array.from(roundEl.querySelectorAll?.(".task-trace-round-chip") || []);
        const hit = chips.some((chip) => liveKeys.has(ceoToolCallKey(chip?.dataset?.toolCallId || "")));
        if (hit) last = roundEl;
    });
    return last;
}

// 在飞工具容器的家：同一批工具共用一条容器，容器里按模型轮次分成若干条带。
// 位置跟着**它自己的账本孪生轮次**走——账本上那些被影子藏起来的 chip 就是这些在飞调用，
// 容器紧跟最后一个孪生轮次之后才是时间上的正确位置；否则后来的账本行会被排到在飞车道
// 前面，先发生的调用反而显示在下面。批次开跑时另锁住那一组的元素本身（不是位置下标：
// 账本帧在前面插进新组时下标会指向另一组），孪生还没进账本时用锁定的组；两者都
// 没有才落在最后一组（那时在飞调用确实是最新的）。
// 卡片开合是用户的选择：这里只挂 chip，不替他展开（收起时 chip 随卡一起藏起来）。
function ceoLiveToolHostAttach(turn) {
    if (!turn?.listEl) return null;
    if (!(turn.liveToolStepsEl instanceof HTMLElement)) {
        const container = document.createElement("div");
        container.className = "task-trace-live-steps";
        turn.liveToolStepsEl = container;
    }
    const host = turn.liveToolStepsEl;
    const steps = typeof turn.listEl.querySelectorAll === "function"
        ? Array.from(turn.listEl.querySelectorAll(".task-trace-step") || [])
        : [];
    const twinRound = ceoLiveToolTwinRound(turn);
    let stepEl = null;
    if (twinRound && typeof twinRound.closest === "function") {
        stepEl = twinRound.closest(".task-trace-step") || null;
    }
    if (!stepEl && turn.liveToolBatchOpen) {
        // 锁的是那个组元素本身：位置下标会被前面插进来的新组顶歪，traceKey 在部分路径上不存在。
        const locked = turn.liveToolBatchStepEl;
        if (locked && steps.includes(locked)) stepEl = locked;
    }
    if (!stepEl) stepEl = steps.length ? steps[steps.length - 1] : null;
    turn.liveToolBatchStepEl = turn.liveToolBatchOpen ? stepEl : null;
    const body = stepEl instanceof HTMLElement && typeof stepEl.querySelector === "function"
        ? stepEl.querySelector(".task-trace-body")
        : null;
    // 纯工具段（裸块）没有 body：挂进裸块本身，与上面的轮次条落在同一条左缩进上；
    // 挂到列表层会退到裸块 26px 缩进之外，在飞工具就成了另一套对齐。
    const target = body instanceof HTMLElement
        ? body
        : (stepEl instanceof HTMLElement ? stepEl : turn.listEl);
    if (host === target) return host;
    // 组内位置：紧跟孪生轮次；没有孪生就在末尾。
    const anchor = twinRound && twinRound.parentElement === target ? twinRound : null;
    if (anchor) {
        const siblings = Array.from(target.children || []);
        const index = siblings.indexOf(anchor);
        const after = index >= 0 ? (siblings[index + 1] || null) : null;
        if (after !== host) target.insertBefore(host, after);
        return host;
    }
    if (host.parentElement !== target) target.appendChild(host);
    return host;
}

// 这一跳的工具该落在哪一条条带上：轮号相同就复用，没有轮号就是第 0 轮（单条带）。
function ceoLiveToolStepHost(turn, { turnSeq = 0 } = {}) {
    const host = ceoLiveToolHostAttach(turn);
    if (!host) return null;
    const roundEl = ceoLiveToolRoundHost(turn, turnSeq);
    return ceoLiveToolStripOf(roundEl);
}

// 实时行的退场时机：当前批次内 chip 原地保留，终态只换图标；批次结束后才交给账本。
// 批次还开着时即使账本帧先画上了同一次调用，也不移除 chip——账本那一条在
// renderCeoTurnTrace 里被隐藏，两边不会同时出现，工具也就不会中途消失/跳位。
// 面板引用建行时直接挂在 chip 上（livePanelEl）：展开时不从条带上再查一遍，
// chip 退场时也能把它的面板一起带走。
function bindCeoLiveToolInteractions(turn) {
    const list = turn?.listEl;
    if (!list || turn.liveToolInteractionsBound || typeof list.addEventListener !== "function") return;
    turn.liveToolInteractionsBound = true;
    if (typeof bindTraceFieldCopyActions === "function") bindTraceFieldCopyActions(list);
    list.addEventListener("click", (event) => {
        const origin = event?.target instanceof Element ? event.target : null;
        const chip = origin?.closest?.(".task-trace-round-chip");
        if (!(chip instanceof HTMLElement) || chip.dataset.ceoOwner !== "live" || !list.contains(chip)) return;
        event.preventDefault();
        mutateCeoFeed(() => {
            toggleCeoToolStepOutput(chip);
        }, { scrollMode: "preserve" });
    });
}

function ceoLiveToolPanelFor(item) {
    if (!item || typeof item !== "object") return null;
    const direct = item.livePanelEl;
    if (direct && typeof direct === "object") return direct;
    // 兼容旧结构：面板曾经挂在行内（.interaction-step-detail）。
    const inner = typeof item.querySelector === "function" ? item.querySelector(".interaction-step-detail") : null;
    return inner || null;
}

function ceoLedgerToolTarget(turn, callKey) {
    if (!turn?.listEl || !callKey) return null;
    const chips = Array.from(turn.listEl.querySelectorAll?.(".task-trace-round-tools .task-trace-round-chip") || [])
        .filter((chip) => {
            const roundEl = chip.closest?.(".task-trace-round-group");
            return chip.dataset.ceoOwner !== "live"
                && roundEl?.dataset?.ceoAdopted !== "true"
                && ceoToolCallKey(chip.dataset.toolCallId || "") === callKey;
        });
    if (chips.length !== 1) return null;
    const chip = chips[0];
    const host = chip.closest?.(".task-trace-round-tools");
    const toolKey = String(chip.dataset.toolKey || "").trim();
    const panels = Array.from(host?.querySelectorAll?.(".task-trace-round-panel") || [])
        .filter((panel) => String(panel.dataset.toolKey || "") === toolKey);
    if (!(host instanceof HTMLElement) || !toolKey || panels.length !== 1) return null;
    const roundEl = host.closest?.(".task-trace-round-group");
    if (!(roundEl instanceof HTMLElement)) return null;
    return { chip, host, panel: panels[0], roundEl, toolKey };
}

function setCeoLedgerRoundToolState(host, toolKey) {
    if (!(host instanceof HTMLElement)) return;
    host.dataset.activeToolKey = String(toolKey || "");
    Array.from(host.querySelectorAll?.(".task-trace-round-chip") || []).forEach((chip) => {
        const active = !!toolKey && String(chip.dataset.toolKey || "") === toolKey;
        chip.classList.toggle("is-active", active);
        chip.setAttribute("aria-pressed", active ? "true" : "false");
    });
    Array.from(host.querySelectorAll?.(".task-trace-round-panel") || []).forEach((panel) => {
        const active = !!toolKey && String(panel.dataset.toolKey || "") === toolKey;
        panel.hidden = !active;
        panel.classList.toggle("is-active", active);
    });
}

function ceoPanelHasSelection(panel) {
    const selection = typeof window.getSelection === "function" ? window.getSelection() : null;
    if (!selection || selection.isCollapsed) return false;
    return panel.contains?.(selection.anchorNode) || panel.contains?.(selection.focusNode);
}

function adoptCeoLiveToolItem(turn, item, committed) {
    const liveRound = ceoLiveToolRoundOfChip(item);
    if (!(liveRound instanceof HTMLElement)) return 0;
    if (liveRound.dataset.ceoAdopted === "true") return 0;
    const liveHost = turn?.liveToolStepsEl;
    if (!(liveHost instanceof HTMLElement) || !turn.listEl?.contains?.(liveHost)) return 0;
    const liveStrip = ceoLiveToolStripOf(liveRound);
    const livePanels = ceoLiveToolPanelsOf(liveRound);
    if (!(liveStrip instanceof HTMLElement) || !(livePanels instanceof HTMLElement)) return 0;
    const items = Array.from(liveStrip.children || []);
    if (!items.length) return 0;
    const adoptions = [];
    for (const liveItem of items) {
        const callKey = ceoToolCallKey(liveItem?.dataset?.toolCallId || "");
        const target = committed.has(callKey) ? ceoLedgerToolTarget(turn, callKey) : null;
        const livePanel = ceoLiveToolPanelFor(liveItem);
        if (!target || !(livePanel instanceof HTMLElement) || !(liveItem instanceof HTMLElement)) return 0;
        const liveFields = Array.from(livePanel.querySelectorAll?.(".task-trace-field") || []);
        const ledgerFields = Array.from(target.panel.querySelectorAll?.(".task-trace-field") || []);
        if (!liveFields.length || liveFields.length !== ledgerFields.length) return 0;
        adoptions.push({ liveItem, livePanel, target });
    }
    const placeholderRounds = new Set(adoptions.map(({ target }) => target.roundEl));
    if (placeholderRounds.size !== 1) return 0;
    placeholderRounds.forEach((roundEl) => roundEl.remove());
    liveRound.classList.remove("task-trace-live-round");
    liveRound.classList.add("task-trace-round-group", "task-trace-round-tools");
    liveRound.dataset.roundKey = String(adoptions[0].target.roundEl.dataset.roundKey || "");
    delete liveRound.dataset.turnSeq;
    liveRound.dataset.ceoAdopted = "true";
    liveStrip.classList.remove("task-trace-live-strip");
    liveStrip.classList.add("task-trace-round-strip");
    livePanels.classList.remove("task-trace-live-panels");
    let activeToolKey = "";
    let focusedItem = null;
    adoptions.forEach(({ liveItem, livePanel, target }) => {
        if (document.activeElement === liveItem) focusedItem = liveItem;
        Array.from(livePanel.querySelectorAll?.(".task-trace-code") || []).forEach((code) => {
            code.__ceoPreserveAdoptedText = true;
        });
        const outputCode = livePanel.querySelector?.(".live-tool-field-output .task-trace-code");
        if (outputCode instanceof HTMLElement) {
            if (liveItem.dataset.outputRef) outputCode.dataset.outputRef = liveItem.dataset.outputRef;
            if (liveItem.dataset.outputHydrated && liveItem.dataset.outputHydrated !== "false") {
                outputCode.dataset.outputHydrated = liveItem.dataset.outputHydrated;
            }
        }
        const targetOutputCode = target.panel.querySelector?.(".task-trace-output-value");
        const targetOutputRef = String(targetOutputCode?.dataset?.outputRef || "");
        liveItem.__ceoHydrationGeneration = Number(liveItem.__ceoHydrationGeneration || 0) + 1;
        liveItem.dataset.outputRef = targetOutputRef;
        liveItem.dataset.ceoOwner = "ledger";
        liveItem.dataset.toolKey = target.toolKey;
        liveItem.dataset.toolCallId = String(target.chip.dataset.toolCallId || "");
        liveItem.dataset.toolName = String(target.chip.dataset.toolName || "");
        livePanel.dataset.toolKey = target.toolKey;
        if (liveItem.dataset.outputExpanded === "true") activeToolKey = target.toolKey;
    });
    Array.from(turn.listEl.querySelectorAll?.(".task-trace-round-tools") || []).forEach((host) => {
        if (host !== liveRound) setCeoLedgerRoundToolState(host, "");
    });
    setCeoLedgerRoundToolState(liveRound, activeToolKey);
    focusedItem?.focus?.({ preventScroll: true });
    if (!(turn.ceoAdoptedToolCallKeys instanceof Set)) turn.ceoAdoptedToolCallKeys = new Set();
    adoptions.forEach(({ liveItem }) => {
        const callKey = ceoToolCallKey(liveItem.dataset.toolCallId || "");
        if (callKey) turn.ceoAdoptedToolCallKeys.add(callKey);
    });
    if (!Array.isArray(turn.adoptedCeoToolPanels)) turn.adoptedCeoToolPanels = [];
    adoptions.forEach(({ liveItem, livePanel }) => {
        if (liveItem.dataset.outputExpanded === "true") {
            turn.adoptedCeoToolPanels.push(livePanel);
        }
    });
    return adoptions.length;
}

function syncCeoLiveToolItemExpansionToLedger(turn, item) {
    const callKey = ceoToolCallKey(item?.dataset?.toolCallId || "");
    const target = ceoLedgerToolTarget(turn, callKey);
    if (!target) return;
    if (item.dataset.outputExpanded === "true") {
        setTraceRoundActiveTool(target.host, target.toolKey, { reason: "restore" });
    } else if (String(target.host.dataset.activeToolKey || "") === target.toolKey) {
        setTraceRoundActiveTool(target.host, "", { reason: "restore" });
    }
}

function pruneCeoLiveToolSteps(turn, summary = null) {
    const host = turn?.liveToolStepsEl;
    if (!host || typeof host.children === "undefined") return 0;
    if (turn.liveToolBatchOpen) return 0;
    let adopted = 0;
    const committed = ceoCommittedToolCallKeys(summary || turn?.lastExecutionTraceSummary);
    ceoLiveToolRounds(turn).forEach((roundEl) => {
        const stripEl = ceoLiveToolStripOf(roundEl);
        let roundAdopted = false;
        for (const item of Array.from(stripEl?.children || [])) {
            if (typeof item.remove !== "function" || item.dataset.ceoOwner !== "live") continue;
            const key = ceoToolCallKey(item?.dataset?.toolCallId);
            if (!key || !committed.has(key)) continue;
            const adoptedItems = adoptCeoLiveToolItem(turn, item, committed);
            if (adoptedItems) {
                adopted += adoptedItems;
                roundAdopted = true;
                break;
            }
            syncCeoLiveToolItemExpansionToLedger(turn, item);
            const panel = ceoLiveToolPanelFor(item);
            if (panel && typeof panel.remove === "function") panel.remove();
            item.remove();
        }
        if (!roundAdopted && stripEl && !stripEl.children.length) roundEl.remove?.();
    });
    if (adopted && !ceoLiveToolRounds(turn).length) {
        host.classList.remove("task-trace-live-steps");
        host.dataset.ceoRailRoundHost = "true";
        turn.liveToolStepsEl = null;
    } else if (!host.children.length) {
        if (host.parentElement && typeof host.remove === "function") host.remove();
        turn.liveToolStepsEl = null;
    }
    return adopted;
}

function clearCeoLiveToolSteps(turn) {
    turn.liveToolBatchOpen = false;
    turn.liveToolBatchStepEl = null;
    const host = turn?.liveToolStepsEl;
    ceoLiveToolRounds(turn).forEach((roundEl) => roundEl.remove?.());
    if (host instanceof HTMLElement) {
        const hasLedgerRounds = Array.from(host.children || []).some((child) => child?.classList?.contains?.("task-trace-round-group"));
        if (hasLedgerRounds) {
            host.classList.remove("task-trace-live-steps");
            host.dataset.ceoRailRoundHost = "true";
        } else if (host.parentElement && typeof host.remove === "function") {
            host.remove();
        }
    }
    turn.liveToolStepsEl = null;
}

// 面板里的一个字段（「参数」或「工具输出」）：标签行 + 复制钮 + 代码框。
// 结构与账本 renderTraceField 那一份对齐（同一批 class），样式不用另写。
function buildCeoLiveToolField({ fieldClass = "", labelText = "" } = {}) {
    const field = document.createElement("div");
    field.className = `task-trace-field ${fieldClass}`.trim();
    const labelRow = document.createElement("div");
    labelRow.className = "task-trace-label-row";
    const label = document.createElement("span");
    label.className = "task-trace-label";
    label.textContent = labelText;
    const copy = document.createElement("button");
    copy.setAttribute("type", "button");
    copy.className = "task-trace-copy";
    copy.setAttribute("aria-label", `复制 ${labelText}`);
    copy.setAttribute("title", `复制 ${labelText}`);
    copy.innerHTML = `<i data-lucide="copy"></i>`;
    const code = document.createElement("div");
    code.className = fieldClass.includes("output") ? "code-block task-trace-code task-trace-output-value" : "code-block task-trace-code";
    code.dataset.emptyText = fieldClass.includes("output") ? CEO_TOOL_OUTPUT_PENDING_TEXT : "无参数";
    labelRow.appendChild(label);
    labelRow.appendChild(copy);
    field.appendChild(labelRow);
    field.appendChild(code);
    return { field, copy };
}

// 在飞 chip 的面板：结构与账本 .task-trace-round-panel 同款，挂在本轮条带下方（ceoLiveToolPanelsHost）。
// 面板不塞进 chip —— 塞进去会把条带撑高、把兄弟 chip 推走；这也正是账本的分工。
function createCeoLiveToolPanel(turn, chip) {
    if (!(chip instanceof HTMLElement)) return null;
    const panels = ceoLiveToolPanelsHost(turn, ceoLiveToolRoundOfChip(chip));
    if (!(panels instanceof HTMLElement)) return null;
    const panel = document.createElement("section");
    panel.className = "task-trace-round-panel";
    const key = ceoToolCallKey(chip.dataset?.toolCallId || "") || String(chip.dataset?.toolCallId || "").trim();
    if (key) panel.dataset.toolKey = key;
    panel.hidden = true;
    const argumentsField = buildCeoLiveToolField({ fieldClass: "live-tool-field-arguments", labelText: "参数" });
    const outputField = buildCeoLiveToolField({ fieldClass: "live-tool-field-output", labelText: "工具输出" });
    panel.appendChild(argumentsField.field);
    panel.appendChild(outputField.field);
    chip.livePanelEl = panel;
    panels.appendChild(panel);
    return panel;
}

function applyCeoToolEventToTurn(turn, event = {}) {
    if (!turn?.listEl || !turn?.flowEl) return null;
    bindCeoLiveToolInteractions(turn);
    const status = resolveCeoToolEventStatus(event);
    const toolName = String(event.tool_name || "tool").trim() || "tool";
    const rawText = String(event.text || "").trim();
    if (isCeoSilentToolName(toolName)) return null;
    // 直接调用投递：tool_name 是被加载的工具本身，按 loader 的同一画法弹「已加载工具 X」，
    // 并且不建普通工具行（那一跳没有执行工具）。
    const contractDelivery = String(event.contract_delivery || "").trim();
    if (contractDelivery && status !== "error") {
        maybeShowCeoContextLoadNotice(turn, {
            toolName: "load_tool_context",
            status,
            targetId: toolName,
            detailTexts: [
                rawText,
                String(event.output_text || "").trim(),
                String(event.output_preview_text || "").trim(),
                String(event.arguments_text || "").trim(),
            ],
        });
        return null;
    }
    if (isCeoContextLoaderToolName(toolName) && status !== "error") {
        maybeShowCeoContextLoadNotice(turn, {
            toolName,
            status,
            detailTexts: [
                String(event.arguments_text || "").trim(),
                rawText,
                String(event.output_text || "").trim(),
                String(event.output_preview_text || "").trim(),
            ],
        });
        return null;
    }
    // 表情拼图与载入同一族：成功只弹「已加载表情 …」气泡，不建实时工具行；
    // 失败落回普通工具行，原因要留在轨道上。
    if (isCeoStickerSheetToolName(toolName) && status !== "error") {
        // 工具开跑这一刻，气泡里的流式残留就是这一跳的正文；先记在回合上，
        // 下一段流式开始覆盖它时才有东西可垫（账本落地通常晚于这里的抓帧）。
        // 成功帧只在没抓到开跑帧时补记，避免把下一段的文本误记成这一跳的正文。
        const retained = Array.isArray(turn?.stickerSheetStreamTexts) ? turn.stickerSheetStreamTexts : [];
        if (status === "running" || !retained.length) {
            rememberCeoStickerSheetStreamText(turn, ceoLiveStreamResidual(turn, turn.lastExecutionTraceSummary));
        }
        maybeShowCeoStickerSheetNotice(turn, {
            toolName,
            status,
            detailTexts: [
                rawText,
                String(event.output_text || "").trim(),
                String(event.output_preview_text || "").trim(),
                String(event.arguments_text || "").trim(),
            ],
        });
        return null;
    }
    const eventKind = String(event.kind || "").trim().toLowerCase();
    // 同一条 assistant 消息的多个 tool_calls 共享一个实时行宿主：第一跳开跑时
    // 打开批次并锁定当时那一组，后续 tool_start 不再跟着「最后一组」换位置。
    if (eventKind === "tool_start" && !turn.liveToolBatchOpen) {
        turn.liveToolBatchOpen = true;
        turn.liveToolBatchStepEl = null;
    }
    const detail = status === "running" && eventKind === "tool_start"
        ? ""
        : ceoFriendlyToolDetail(toolName, rawText, status, event.kind);
    const outputRef = normalizeTraceOutputRef(event.output_ref || "");
    const toolCallId = String(event.tool_call_id || "").trim();
    const callKey = ceoToolCallKey(toolCallId);
    // 开跑帧带的 purpose 比账本帧可靠（账本参数会被截断）：按 call id 记在回合上，
    // 等账本 chip 渲染时补进 step，标题就不会回落成裸 exec。
    const incomingPurpose = normalizeToolPurposeText(event.tool_purpose);
    if (callKey && incomingPurpose) {
        if (!turn.liveToolPurposeByCallId || typeof turn.liveToolPurposeByCallId !== "object") {
            turn.liveToolPurposeByCallId = {};
        }
        turn.liveToolPurposeByCallId[callKey] = incomingPurpose;
    }
    // 账本帧先到时不在这里跳过：账本里同一次调用的 chip 由 renderCeoTurnTrace 隐藏，
    // 两边不会同时可见；而 purpose 与参数只有开跑帧带，丢掉它就只能由终态帧新建
    // 一条「裸 exec + 无参数」的行，位置也会跟着当时那一组走。
    let item = findCeoToolStep(turn, { toolCallId, toolName });
    if (!(item instanceof HTMLElement) && toolCallId && turn.ceoAdoptedToolCallKeys?.has?.(ceoToolCallKey(toolCallId))) return null;
    // 账本换帧会把容器从旧组上摘下来：每次工具帧都校一次位置（轮次内容不受影响）。
    if (item?.dataset?.ceoOwner !== "ledger") ceoLiveToolHostAttach(turn);
    let stripEl = item instanceof HTMLElement ? ceoLiveToolStripOf(ceoLiveToolRoundOfChip(item)) : null;
    const stage = ceoToolStage(toolName, rawText, status);
    let createdLiveChip = false;
    if (!(item instanceof HTMLElement)) {
        // 与账本工具卡同款：button.task-trace-round-chip，append-only。
        // 同一轮的所有调用排在同一条横排条带里，新调用只往右加一颗；换轮就换条带。
        stripEl = ceoLiveToolStepHost(turn, { turnSeq: event.turn_seq });
        item = document.createElement("button");
        item.setAttribute("type", "button");
        item.className = "task-trace-round-chip running";
        // chip 出生就认自己的回合：用户点开时写意图不依赖 DOM 祖先链（整帧重建期间会断）。
        item.__ceoTurn = turn;
        item.dataset.ceoOwner = "live";
        if (callKey) item.dataset.toolKey = `live:${callKey}`;
        item.dataset.outputExpanded = "false";
        item.setAttribute("aria-pressed", "false");
        item.setAttribute("title", "展开输出");
        buildCeoLiveToolChip(item);
        if (stripEl && typeof stripEl.appendChild === "function") stripEl.appendChild(item);
        createCeoLiveToolPanel(turn, item);
        createdLiveChip = true;
    }
    const eventTimestamp = String(event.timestamp || "").trim();
    const eventElapsed = Number.parseFloat(String(event.elapsed_seconds ?? ""));
    if (!item.dataset.startedAt && eventTimestamp) item.dataset.startedAt = eventTimestamp;
    if (status === "success" || status === "error") {
        if (eventTimestamp) item.dataset.finishedAt = eventTimestamp;
    } else {
        delete item.dataset.finishedAt;
    }
    if (Number.isFinite(eventElapsed) && eventElapsed >= 0) {
        item.dataset.elapsedSeconds = String(eventElapsed);
    } else if (status === "running") {
        delete item.dataset.elapsedSeconds;
    }
    // 参数取帧上的调用提示（tool_start 的 arguments_text 与 text 同源）；后续帧不带
    // 参数时沿用开跑那一帧记下的，收尾/后台重贴状态不会把参数框擦空。要写在
    // applyCeoToolStepState 之前：面板按 dataset 现填，晚一步首帧就只剩「无参数」。
    // 开跑帧另带 arguments_path（path/paths 第一个）：只用于标题/图标；完整参数
    // 点开时按 tool_call_id 回取，不把 old_text/new_text 整段塞进 WS 帧。
    const argumentsPath = String(event.arguments_path || "").trim();
    // 只有开跑帧带路径：收尾帧不带时保留开跑那一帧记下的值（与 purpose 同一条规矩），
    // 否则工具一完成标题就退回「写入文件」。
    if (argumentsPath) item.dataset.argumentsPath = argumentsPath;
    const argumentsHint = normalizeInteractionDetailText(
        String(event.arguments_text || "").trim() || (eventKind === "tool_start" ? rawText : "")
    );
    if (argumentsHint) item.dataset.argumentsText = argumentsHint;
    // 参数框在条带下方的面板里（chip 内不再有第二层正文），按 chip 直连的面板引用取。
    const argsCode = ceoLiveToolPanelFor(item)?.querySelector?.(".live-tool-field-arguments .task-trace-code");
    if (argsCode) {
        if (toolCallId) argsCode.dataset.argumentsLookup = toolCallId;
        // 参数框里那颗「查看文件」钮按这个路径插：文本被续写/水合重写后会重新插回。
        if (argumentsPath) argsCode.dataset.tracePath = argumentsPath;
        if (argumentsHint) {
            argsCode.dataset.previewText = argumentsHint;
            delete argsCode.dataset.outputHydrated;
        }
    }
    applyCeoToolStepState(item, {
        status,
        toolName,
        purpose: event.tool_purpose,
        detail,
        toolCallId,
        kind: eventKind,
        allowEmptyOutput: status === "running" && eventKind === "tool_start",
    });
    // 新 chip 拿到 tool_call_id 之后才认得出它的账本孪生轮次：这时再校一次容器位置，
    // 否则开跑那一刻还看不到孪生，只能先落在「最后一组」。
    if (createdLiveChip) ceoLiveToolHostAttach(turn);
    if (outputRef) item.dataset.outputRef = outputRef;
    else delete item.dataset.outputRef;
    item.dataset.outputHydrated = "false";
    item.dataset.previewDetailText = normalizeInteractionDetailText(detail);
    syncCeoBackgroundDetailState(item, { rawDetail: rawText });
    turn.flowEl.hidden = false;
    turn.hasError = turn.hasError || status === "error";
    // 实时条带没有条数上限：steps 至少反映已落下的 chip 数（跨轮一起数），收尾前 flow 也能显示。
    turn.steps = Math.max(Number(turn.steps) || 0, ceoLiveToolChips(turn).length);
    // 横向贴右只滚「刚才追加的那一条」；纵向贴底仍管整条列表（多条批次）。
    scrollCeoLiveStripToEnd(stripEl);
    scrollCeoLiveToolListToBottom(turn);
    // 有轨道时保住那行一直在动的计数，只在没有轨道（纯工具回合）才用状态句子
    updateCeoTurnMeta(turn, ceoRailMetaLabel(turn) || stage.meta);
    updateCeoBackgroundDetail(item);
    icons();
    // 头部读数跟着这一跳走：工具一收尾，汇总行就换成它的名字，不等下一秒的 ticker。
    refreshCeoFlowUsage(turn);
    if (status === "background" && typeof ceoBgJobsApplyToFeed === "function") ceoBgJobsApplyToFeed();
    return item;
}

function appendCeoToolEvent(event = {}) {
    const explicitSource = String(event?.source || "").trim().toLowerCase();
    const turnId = String(event?.turn_id || "").trim();
    let source = explicitSource ? normalizeCeoTurnSource(explicitSource) : "";
    if (!source) {
        const snapshotSource = String(getCeoSessionSnapshotCache(activeSessionId())?.inflight_turn?.source || "").trim().toLowerCase();
        if (snapshotSource) source = normalizeCeoTurnSource(snapshotSource);
    }
    if (!source) {
        const activeTurns = S.ceoPendingTurns.filter((turn) => turn && !turn.finalized);
        if (activeTurns.length === 1) source = normalizeCeoTurnSource(activeTurns[0]?.source || "");
    }
    if (!source) return;
    const turn = ensureActiveCeoTurn({ source, turnId });
    if (!turn?.listEl || !turn.flowEl) return;
    if (turnId) turn.turnId = turnId;
    syncCeoTurnElementKey(turn);
    mutateCeoFeed(() => {
        applyCeoToolEventToTurn(turn, event);
    }, { scrollMode: "preserve" });
}

function finalizeCeoTurn(text, meta = {}) {
    const sessionId = activeSessionId();
    S.ceoTurnActive = false;
    S.ceoPauseBusy = false;
    syncCeoFollowUpActionsForSession(sessionId);
    if (patchCeoSessionRuntimeState(sessionId, false)) renderCeoSessions();
    syncCeoPrimaryButton();
    const normalizedSource = normalizeCeoTurnSource(meta?.source || "user");
    const normalizedTurnId = normalizeCeoTurnId(meta?.turn_id || "");
    const silentReply = meta?.silent_reply === true;
    const followUpInterrupt = meta?.follow_up_interrupt === true;
    const finalUserMessages = normalizeCeoSnapshotUserMessages(meta?.user_messages, meta?.user_message);
    let turn = pullActiveCeoTurn(normalizedSource, normalizedTurnId);
    // final 事件带的 turns 优先；缺失时回退到本轮 run 中自己渲染出的那份，
    // 避免「工具组在最终答复后消失、刷新才回来」。该兜底是当前轮的 turns，
    // 不会回填旧轮次全量轨迹；心跳轮没有 live turns（空）不受影响。
    const metaTurns = Array.isArray(meta?.turns) ? meta.turns : [];
    const finalTurns = metaTurns.length
        ? metaTurns
        : ((Array.isArray(turn?.turns) && turn.turns.length) ? turn.turns : []);
    // 只调用了 show_sticker_category 的那一轮正文已从轨道提升到气泡：收尾帧只带最终一句，
    // 不再把这段拼回来就等于收尾时把它折进内部。实时抓帧记下的那几段与账本按本段窗口
    // 收出来的合并去重（压缩切出的两段各管各的）。
    const collectedStickerTexts = splitCeoStickerSheetTurns(sliceCeoRailTurns(finalTurns, turn)).replyTexts;
    collectedStickerTexts.forEach((item) => rememberCeoStickerSheetStreamText(turn, item));
    const stickerReplyTexts = Array.isArray(turn?.stickerSheetStreamTexts)
        ? turn.stickerSheetStreamTexts
        : collectedStickerTexts;
    const displayText = ceoAssistantTextWithStickerSheetTurns(text, stickerReplyTexts);
    // 三个旧分支的缓存写入统一为一次计算:消息列表与 inflight 清空只在处构建,
    // 渲染层再决定走增量更新还是全量快照重建。完成时间:历史回合用消息自带
    // timestamp,live 回合用收尾时刻的本地时间。
    const completedAt = String(meta?.timestamp || "").trim() || new Date().toISOString();
    // 同一轮被压缩切出的头段收不到 final 帧：终点在这里补给它们，读数才会跟着本段定稿。
    if (normalizedTurnId) {
        (Array.isArray(S.ceoPendingTurns) ? S.ceoPendingTurns : []).forEach((segment) => {
            if (!segment || segment === turn || segment.completedAt) return;
            if (normalizeCeoTurnId(segment.turnId) !== normalizedTurnId) return;
            segment.completedAt = completedAt;
            refreshCeoFlowUsage(segment);
        });
    }
    const finalPayload = buildFinalizedCeoTurnPayload(sessionId, {
        normalizedSource,
        normalizedTurnId,
        finalUserMessages,
        finalTurns,
        text: displayText,
        meta,
        completedAt,
    });
    const updatedEntry = patchCeoSessionSnapshotCache(sessionId, (entry) => ({
        ...(entry || {}),
        messages: finalPayload.messages,
        inflight_turn: finalPayload.inflight_turn,
    }));
    const renderEntry = updatedEntry || getCeoSessionSnapshotCache(sessionId);
    const renderedKeys = Array.isArray(S.ceoFeedRenderedMessageKeys) ? S.ceoFeedRenderedMessageKeys : [];
    const nextKeys = buildCeoMessageKeyList(finalPayload.messages || []);
    // 无 user_messages 的收尾保持原位语义:回合元素就地 finalize(或 addMsg 兜底),
    // 不做全量重建;增量路径只用于 final 带 user_messages 的场景。
    if (!finalUserMessages.length) {
        if (!turn?.textEl || !turn?.flowEl) {
            // cron 内部轮不为"处理中"建 live 回合元素，模型选静默时往往
            // 无元素可收尾。这里按需补一个再画折叠行，让内部轮与用户轮同一种画法——
            // 否则同一轮静默在实时视图里什么都不留、刷新后才冒出来。用户轮保持原样：
            // 它的静默由转录行与快照渲染，找不到元素说明这一轮的元素已被丢弃。
            if (silentReply && !followUpInterrupt && normalizedSource === "cron") {
                turn = ensureActiveCeoTurn({ source: normalizedSource, turnId: normalizedTurnId });
            }
            if (followUpInterrupt && !turn?.textEl && finalTurns.length) {
                // 被打断的恢复轮同样是内部轮：有轨道要展示时补一个元素，把已经跑过的工具画出来；
                // 什么都没有（无正文也无轨道）就按正常结束处理，不留空回合。
                turn = ensureActiveCeoTurn({ source: normalizedSource, turnId: normalizedTurnId });
            }
            if (!turn?.textEl || !turn?.flowEl) {
                if (!silentReply) {
                    addMsg(displayText, "system", {
                        markdown: true,
                        scrollMode: "preserve",
                        key: `sys:${normalizedTurnId || completedAt || "final"}`,
                    });
                }
                discardPendingCeoTurns({
                    source: normalizedSource,
                    turnId: normalizedTurnId,
                });
                maybeDispatchQueuedCeoFollowUps();
                return;
            }
        }
        mutateCeoFeed(() => {
            turn.finalized = true;
            if (followUpInterrupt) {
                // 被补充消息接管：按正常结束画，没有最终正文就留空；中途文本与轨道原样保留。
                renderCeoInterruptedTurn(turn, {
                    text: String(displayText || "").trim()
                        || ceoLiveStreamResidual(turn, turn.lastExecutionTraceSummary),
                });
            } else {
                turn.liveStreamText = "";
                renderCeoLiveStreamTextIntoTurn(turn);
                if (silentReply) {
                    renderCeoSilentTurn(turn, { text, timestamp: completedAt });
                } else {
                    turn.textEl.hidden = false;
                    turn.textEl.innerHTML = renderMarkdown(String(displayText || "").trim() || "已完成。");
                    turn.textEl.classList.remove("pending");
                    turn.textEl.classList.add("markdown-content");
                    turn.textEl.classList.remove("assistant-text-loading");
                    syncCeoAssistantLoadingAria(turn.textEl);
                }
            }
            if (finalTurns.length) {
                // 先让账本轨道就位并收养同一 live chip/panel，再清掉没有账本接手的残留。
                turn.liveToolBatchOpen = false;
                turn.liveToolBatchStepEl = null;
                renderCeoTurnsIntoTurn(turn, finalTurns, { mode: "keyed" });
                clearCeoLiveToolSteps(turn);
            }
            if (turn.steps > 0) {
                const hasRunningStep = hasRunningCeoToolStep(turn);
                turn.flowEl.hidden = false;
                // 执行流程框默认折叠，收尾也不再强制展开。
                updateCeoTurnMeta(
                    turn,
                    turn.hasError
                        ? "处理完成，但有异常"
                        : (turn.railMetaLabel || (hasRunningStep ? "已返回当前判断，后台任务仍在运行" : "处理完成"))
                );
            } else {
                turn.flowEl.hidden = true;
            }
            setCeoTurnUsage(turn, meta?.usage || turn.usage || null, { completedAt: turn.completedAt || completedAt });
            setCeoTurnUsageCollapsed(turn, true);
            icons();
        }, { scrollMode: "preserve", anchor: false });
        discardPendingCeoTurns({
            source: normalizedSource,
            turnId: normalizedTurnId,
        });
        // 收尾后才对账：discardPendingCeoTurns / hasRunningCeoToolStep 都按 .running 判活，
        maybeDispatchQueuedCeoFollowUps();
        return;
    }
    const headMatches = nextKeys.length >= renderedKeys.length
        && nextKeys.slice(0, renderedKeys.length).every((key, index) => key === renderedKeys[index]);
    // 增量更新只在 DOM 与记录完全对齐且最后一个子元素就是本回合时启用;
    // 任何偏差(promote 过补充消息、手动发送、多回合并存)都回退全量重建,
    // 保留旧路径的权威对齐语义。
    const canIncremental = !!(turn?.textEl && turn?.flowEl)
        && headMatches
        && ceoFeedMatchesIncrementalFinalize(renderedKeys, turn);
    if (canIncremental) {
        const addedMessages = (finalPayload.messages || []).slice(renderedKeys.length, Math.max(renderedKeys.length, nextKeys.length - 1));
        const addedKeys = nextKeys.slice(renderedKeys.length, nextKeys.length - 1);
        mutateCeoFeed(() => {
            addedMessages.forEach((message, index) => {
                addMsg(String(message?.content || ""), "user", {
                    attachments: normalizeUploadList(message?.attachments),
                    scrollMode: "preserve",
                    sessionId,
                    timestamp: String(message?.timestamp || ""),
                    senderLabel: String(message?.sender_label || ""),
                    senderId: String(message?.sender_id || ""),
                });
                // addMsg 不返回元素;同一同步批次内它一定是 feed 的最后一个子节点,
                // 取出来补稳定 key 并移到回合元素之前。
                const feedChildren = U.ceoFeed && U.ceoFeed.children ? Array.from(U.ceoFeed.children) : [];
                const el = (U.ceoFeed && U.ceoFeed.lastElementChild) || feedChildren[feedChildren.length - 1] || null;
                if (!el) return;
                if (typeof el.setAttribute === "function") {
                    el.setAttribute("data-ceo-key", addedKeys[index] || "");
                }
                if (U.ceoFeed && turn.el && typeof U.ceoFeed.insertBefore === "function") {
                    try {
                        U.ceoFeed.insertBefore(el, turn.el);
                    } catch (error) {
                        void error;
                    }
                }
            });
            turn.finalized = true;
            if (followUpInterrupt) {
                renderCeoInterruptedTurn(turn, {
                    text: String(displayText || "").trim()
                        || ceoLiveStreamResidual(turn, turn.lastExecutionTraceSummary),
                });
            } else {
                turn.liveStreamText = "";
                renderCeoLiveStreamTextIntoTurn(turn);
                if (silentReply) {
                    renderCeoSilentTurn(turn, { text, timestamp: completedAt });
                } else {
                    turn.textEl.hidden = false;
                    turn.textEl.innerHTML = renderMarkdown(String(displayText || "").trim() || "已完成。");
                    turn.textEl.classList.remove("pending");
                    turn.textEl.classList.add("markdown-content");
                    turn.textEl.classList.remove("assistant-text-loading");
                    syncCeoAssistantLoadingAria(turn.textEl);
                }
            }
            if (finalTurns.length) {
                // 先让账本轨道就位并收养同一 live chip/panel，再清掉没有账本接手的残留。
                turn.liveToolBatchOpen = false;
                turn.liveToolBatchStepEl = null;
                renderCeoTurnsIntoTurn(turn, finalTurns, { mode: "keyed" });
                clearCeoLiveToolSteps(turn);
            }
            if (turn.steps > 0) {
                const hasRunningStep = hasRunningCeoToolStep(turn);
                turn.flowEl.hidden = false;
                // 执行流程框默认折叠，收尾也不再强制展开。
                updateCeoTurnMeta(
                    turn,
                    turn.hasError
                        ? "处理完成，但有异常"
                        : (turn.railMetaLabel || (hasRunningStep ? "已返回当前判断，后台任务仍在运行" : "处理完成"))
                );
            } else {
                turn.flowEl.hidden = true;
            }
            setCeoTurnUsage(turn, meta?.usage || turn.usage || null, { completedAt: turn.completedAt || completedAt });
            setCeoTurnUsageCollapsed(turn, true);
            icons();
        }, { scrollMode: "preserve", anchor: false });
        discardPendingCeoTurns({
            source: normalizedSource,
            turnId: normalizedTurnId,
        });
        S.ceoFeedRenderedMessageKeys = nextKeys;
        S.ceoFeedRenderSignature = buildCeoRenderSignature(
            finalPayload.messages || [],
            finalPayload.inflight_turn || null,
            (renderEntry && renderEntry.preserved_turn) || null
        );
        consumeRepresentedRuntimeSentCeoFollowUps(sessionId, finalUserMessages);
        retireCeoTakenFollowUpsFromRepresentedMessages(sessionId, finalUserMessages);
        maybeDispatchQueuedCeoFollowUps();
        return;
    }
    if (renderEntry) {
        // 收尾帧不搬视口：内容从「流式段落」换成「定稿气泡」时，元素锚会把视口
        // 重排到另一条消息上（用户看到的就是跳到上一轮回复）。只按像素保持。
        renderCeoSnapshot(renderEntry.messages || [], renderEntry.inflight_turn || null, {
            sessionId,
            preservedTurn: renderEntry.preserved_turn || null,
            freezeScroll: true,
        });
    } else {
        addMsg(text, "system", {
            markdown: true,
            scrollMode: "preserve",
            key: `sys:${normalizedTurnId || completedAt || "final"}`,
        });
    }
    consumeRepresentedRuntimeSentCeoFollowUps(sessionId, finalUserMessages);
    retireCeoTakenFollowUpsFromRepresentedMessages(sessionId, finalUserMessages);
    maybeDispatchQueuedCeoFollowUps();
}

function addNotice(notice, _bump = true) {
    const payload = notice && typeof notice === "object" ? notice : {};
    const kind = String(payload.kind || "").toLowerCase();
    showToast({ title: payload.title || "Notice", text: payload.text || "", kind: kind.includes("fail") || kind.includes("error") ? "error" : "success" });
}


function syncDetailSaveButton(kind) {
    const isSkill = kind === "skill";
    const root = isSkill ? U.skillDetail : U.toolDetail;
    const button = root?.querySelector(isSkill ? "#skill-modal-save" : "#tool-modal-save");
    const hint = root?.querySelector(".resource-draft-hint");
    const dirty = isSkill ? ResourcesState.skillDirty : ResourcesState.toolDirty;
    const busy = isSkill ? ResourcesState.skillBusy : ResourcesState.toolBusy;

    if (button) {
        button.textContent = busy ? "保存中…" : "保存";
        button.disabled = !!busy || !dirty;
    }
    if (hint) {
        hint.classList.toggle("is-dirty", dirty);
        hint.textContent = dirty ? (busy ? "正在保存…" : "有未保存的修改，请点击「保存」。") : "";
        hint.hidden = !dirty;
    }
}

function setSkillDirty(next = true) {
    ResourcesState.skillDirty = !!next;
    renderSkillActions();
}

function setToolDirty(next = true) {
    ResourcesState.toolDirty = !!next;
    renderToolActions();
}

function resourceDeleteErrorText(error) {
    const payload = error?.data;
    if (payload && typeof payload === "object") {
        const message = String(payload.message || "").trim();
        if (message) return message;
    }
    return error?.message || "Unknown error";
}

function configureTaskDetailSections() {
    renderFlowHeading(0);
    renderMessageHeading(0);
    renderSpawnReviewHeading(0);
    renderArtifactHeading(0);
    if (U.adOutputHeading) U.adOutputHeading.innerHTML = '<i data-lucide="arrow-up-from-line"></i> 提交输出';
    if (U.adOutput) {
        // 两区是与消息列表同构的折叠行列表：宿主只当列表容器，不再是代码框本身。
        U.adOutput.classList.remove("code-block");
        U.adOutput.classList.add("task-trace-host");
    }
    if (U.adAcceptanceHeading) U.adAcceptanceHeading.innerHTML = '<i data-lucide="shield-check"></i> 验收结果';
    if (U.adFlow) {
        U.adFlow.classList.remove("code-block");
        U.adFlow.classList.add("task-trace-host");
    }
    if (U.adMessages) {
        U.adMessages.classList.remove("code-block");
        U.adMessages.classList.add("task-trace-host");
    }
    if (U.adSpawnReviews) {
        U.adSpawnReviews.classList.remove("code-block");
        U.adSpawnReviews.classList.add("task-trace-host");
    }
    if (U.adAcceptance) {
        U.adAcceptance.classList.remove("code-block");
        U.adAcceptance.classList.add("task-trace-host");
    }
    if (U.nodeEmpty) U.nodeEmpty.textContent = "选择任务树中的节点后，这里会显示执行流程、提交输出、验收结果和工件。";
    if (typeof bindTaskMessageTabs === "function") bindTaskMessageTabs();
    if (U.adOutputSection) U.adOutputSection.hidden = false;
    if (U.adLogsSection) U.adLogsSection.hidden = true;
    icons();
}

function resourceSelectLabel(select) {
    const explicitLabel = String(select?.dataset?.resourceSelectLabel || "").trim();
    if (explicitLabel) return explicitLabel;
    const map = {
        "skill-risk-filter": "Skill risk filter",
        "skill-status-filter": "Skill status filter",
        "skill-page-size": "Skill 每页数量",
        "tool-status-filter": "Tool status filter",
        "tool-risk-filter": "Tool risk filter",
        "tool-page-size": "Tool 每页数量",
        "task-page-size": "Task 每页数量",
        "task-depth-select": "Task tree depth",
    };
    return map[String(select?.id || "").trim()] || "Resource filter";
}

function buildResourceSelectOptionButton(select, shell, option) {
    if (!(select instanceof HTMLSelectElement) || !(shell instanceof HTMLElement) || !(option instanceof HTMLOptionElement)) return null;
    const optionButton = document.createElement("button");
    optionButton.type = "button";
    optionButton.className = "resource-select-option";
    optionButton.dataset.value = option.value;
    optionButton.setAttribute("role", "option");
    optionButton.tabIndex = -1;

    if (select.id === "task-depth-select" && option.value === TASK_DEPTH_CUSTOM_VALUE) {
        return buildTaskDepthCustomOptionRow(shell, optionButton);
    }

    const label = document.createElement("span");
    label.className = "resource-select-option-label";
    label.textContent = String(option.textContent || "").trim();
    optionButton.append(label);
    optionButton.addEventListener("click", () => setResourceSelectValue(select, option.value));
    optionButton.addEventListener("keydown", (e) => {
        if (e.key === "ArrowDown") {
            e.preventDefault();
            focusResourceSelectOption(shell, "next");
        }
        if (e.key === "ArrowUp") {
            e.preventDefault();
            focusResourceSelectOption(shell, "prev");
        }
        if (e.key === "Home") {
            e.preventDefault();
            focusResourceSelectOption(shell, "first");
        }
        if (e.key === "End") {
            e.preventDefault();
            focusResourceSelectOption(shell, "last");
        }
        if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            setResourceSelectValue(select, option.value);
        }
        if (e.key === "Escape") {
            e.preventDefault();
            closeResourceSelects({ restoreFocus: true });
        }
        if (e.key === "Tab") closeResourceSelects();
    });
    return optionButton;
}

function rebuildResourceSelectOptions(select) {
    if (!(select instanceof HTMLSelectElement)) return;
    const shell = select.closest(".resource-select-shell");
    const menu = getResourceSelectMenu(shell);
    if (!(shell instanceof HTMLElement) || !(menu instanceof HTMLElement)) return;
    const signature = [...select.options]
        .map((option) => `${String(option.value)}\u0000${String(option.textContent || "").trim()}`)
        .join("\u0001");
    if (menu.dataset.optionsSignature === signature) return;
    menu.replaceChildren();
    [...select.options].forEach((option) => {
        const optionButton = buildResourceSelectOptionButton(select, shell, option);
        if (optionButton) menu.appendChild(optionButton);
    });
    menu.dataset.optionsSignature = signature;
}

function closeResourceSelects({ exceptId = "", restoreFocus = false } = {}) {
    const openShells = [...document.querySelectorAll(".resource-select-shell.is-open")];
    let closed = false;
    openShells.forEach((shell) => {
        const selectId = String(shell.dataset.selectId || "");
        if (exceptId && selectId === exceptId) return;
        const trigger = shell.querySelector(".resource-select-trigger");
        const menu = getResourceSelectMenu(shell);
        shell.classList.remove("is-open");
        if (menu) {
            menu.hidden = true;
            returnResourceSelectMenuPortal(shell, menu);
        }
        if (trigger) trigger.setAttribute("aria-expanded", "false");
        if (restoreFocus && trigger instanceof HTMLElement) trigger.focus();
        closed = true;
    });
    if (closed && (!exceptId || S.openResourceSelectId !== exceptId)) S.openResourceSelectId = exceptId || "";
    return closed;
}

function syncResourceSelectUI(select) {
    if (!(select instanceof HTMLSelectElement)) return;
    const shell = select.closest(".resource-select-shell");
    if (!shell) return;
    rebuildResourceSelectOptions(select);
    const trigger = shell.querySelector(".resource-select-trigger");
    const valueEl = shell.querySelector(".resource-select-value");
    const menu = getResourceSelectMenu(shell);
    const optionButtons = menu ? [...menu.querySelectorAll(".resource-select-option")] : [];
    const selectedOption = select.selectedOptions?.[0] || [...select.options].find((option) => option.value === select.value) || select.options[0];
    const selectedValue = String(selectedOption?.value ?? "");
    const isDisabled = !!select.disabled;

    if (valueEl) valueEl.textContent = String(selectedOption?.textContent || "").trim();
    shell.classList.toggle("is-disabled", isDisabled);
    if (trigger) {
        trigger.disabled = isDisabled;
        trigger.setAttribute("aria-disabled", isDisabled ? "true" : "false");
        trigger.dataset.value = selectedValue;
        trigger.setAttribute("aria-label", `${resourceSelectLabel(select)}: ${String(selectedOption?.textContent || "").trim()}`);
        if (isDisabled) trigger.setAttribute("aria-expanded", "false");
    }
    if (menu && isDisabled) {
        menu.hidden = true;
        shell.classList.remove("is-open");
        if (S.openResourceSelectId === select.id) S.openResourceSelectId = "";
    }
    optionButtons.forEach((button) => {
        const isSelected = String(button.dataset.value || "") === selectedValue;
        button.disabled = isDisabled;
        button.setAttribute("aria-disabled", isDisabled ? "true" : "false");
        button.classList.toggle("is-selected", isSelected);
        button.setAttribute("aria-selected", isSelected ? "true" : "false");
        button.tabIndex = !isDisabled && isSelected ? 0 : -1;
    });
}

function focusResourceSelectOption(shell, direction = "selected") {
    if (!(shell instanceof HTMLElement)) return;
    const menu = getResourceSelectMenu(shell);
    const options = menu ? [...menu.querySelectorAll(".resource-select-option")] : [];
    if (!options.length) return;
    const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const currentIndex = active ? options.indexOf(active) : -1;
    let nextIndex = options.findIndex((option) => option.classList.contains("is-selected"));
    if (direction === "first") nextIndex = 0;
    else if (direction === "last") nextIndex = options.length - 1;
    else if (direction === "next") nextIndex = currentIndex >= 0 ? Math.min(options.length - 1, currentIndex + 1) : Math.max(0, nextIndex);
    else if (direction === "prev") nextIndex = currentIndex >= 0 ? Math.max(0, currentIndex - 1) : Math.max(0, nextIndex);
    if (nextIndex < 0) nextIndex = 0;
    options[nextIndex]?.focus();
}

function setResourceSelectValue(select, value, { close = true } = {}) {
    if (!(select instanceof HTMLSelectElement)) return;
    if (select.disabled) return;
    const nextValue = String(value ?? "");
    if (select.value !== nextValue) {
        select.value = nextValue;
        syncResourceSelectUI(select);
        select.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
        syncResourceSelectUI(select);
    }
    if (close) closeResourceSelects({ restoreFocus: true });
}

const RESOURCE_SELECT_PORTAL_GAP = 10;

// 展开态的下拉面板默认绝对定位在 .resource-select-shell 里，一旦这个 shell 处在
// 滚动容器内（模型配置弹窗的 body），面板会把容器撑高、并被聚焦的选中项滚动到可视区，
// 整张表单就往上跳。带 data-resource-select-portal 的下拉改为挂到 body 上按视口定位。
// 视口坐标写回 body 子树前先按 body 的 CSS zoom 反除（bodyUiZoomFactor，见 ui/drawer.js），
// 否则开了界面缩放面板会按倍数飞出弹窗。
function getResourceSelectMenu(shell) {
    if (!(shell instanceof HTMLElement)) return null;
    const own = shell.querySelector(".resource-select-menu");
    if (own) return own;
    const selectId = String(shell.dataset.selectId || "");
    return selectId ? document.getElementById(`${selectId}-menu`) : null;
}

// 浮层落点：默认按下方空间够不够翻面；带 data-resource-select-placement="top"
// 的下拉（如表情包底栏那张）优先朝上开，只有上方真的放不下才落回下方。
function resolveResourceSelectMenuPlacement({
    top = 0,
    bottom = 0,
    menuHeight = 0,
    viewportHeight = 0,
    placement = "",
} = {}) {
    const gap = RESOURCE_SELECT_PORTAL_GAP;
    const below = Math.max(0, Number(viewportHeight) - Number(bottom));
    const above = Math.max(0, Number(top));
    if (String(placement || "").trim().toLowerCase() === "top") {
        return above >= Number(menuHeight) + gap ? "top" : "bottom";
    }
    return below < Number(menuHeight) + gap && above > below ? "top" : "bottom";
}

function positionResourceSelectMenuPortal(trigger, menu) {
    const zoom = bodyUiZoomFactor();
    const rect = trigger.getBoundingClientRect();
    menu.style.left = `${Math.round(rect.left / zoom)}px`;
    menu.style.width = `${Math.round(rect.width / zoom)}px`;
    menu.style.right = "auto";
    const menuHeight = menu.getBoundingClientRect().height;
    const select = menu.__resourceSelectOwner?.querySelector?.("select.resource-select");
    const placement = resolveResourceSelectMenuPlacement({
        top: rect.top,
        bottom: rect.bottom,
        menuHeight,
        viewportHeight: window.innerHeight,
        placement: select?.dataset?.resourceSelectPlacement || "",
    });
    if (placement === "top") {
        menu.style.top = "auto";
        menu.style.bottom = `${Math.round((window.innerHeight - rect.top + RESOURCE_SELECT_PORTAL_GAP) / zoom)}px`;
    } else {
        menu.style.bottom = "auto";
        menu.style.top = `${Math.round((rect.bottom + RESOURCE_SELECT_PORTAL_GAP) / zoom)}px`;
    }
}

function detachResourceSelectMenuPortal(menu) {
    menu.classList.remove("resource-select-menu--portal");
    menu.style.left = "";
    menu.style.top = "";
    menu.style.right = "";
    menu.style.bottom = "";
    menu.style.width = "";
    menu.__resourceSelectOwner = null;
    menu.remove();
}

function syncResourceSelectMenuPortals() {
    let liveCount = 0;
    document.querySelectorAll("body > .resource-select-menu--portal").forEach((menu) => {
        const owner = menu.__resourceSelectOwner;
        const trigger = owner?.querySelector(".resource-select-trigger");
        if (!owner || !owner.isConnected || !(trigger instanceof HTMLElement)) {
            detachResourceSelectMenuPortal(menu);
            return;
        }
        liveCount += 1;
        positionResourceSelectMenuPortal(trigger, menu);
    });
    if (!liveCount) {
        window.removeEventListener("scroll", syncResourceSelectMenuPortals, true);
        window.removeEventListener("resize", syncResourceSelectMenuPortals, true);
    }
}

function portalResourceSelectMenu(shell, trigger, menu) {
    if (!(menu instanceof HTMLElement) || !(trigger instanceof HTMLElement)) return;
    if (menu.parentElement !== document.body) document.body.appendChild(menu);
    menu.__resourceSelectOwner = shell;
    menu.classList.add("resource-select-menu--portal");
    positionResourceSelectMenuPortal(trigger, menu);
    window.addEventListener("scroll", syncResourceSelectMenuPortals, true);
    window.addEventListener("resize", syncResourceSelectMenuPortals, true);
}

function returnResourceSelectMenuPortal(shell, menu) {
    if (!(menu instanceof HTMLElement) || !menu.classList.contains("resource-select-menu--portal")) return;
    detachResourceSelectMenuPortal(menu);
    if (shell?.isConnected) shell.appendChild(menu);
    syncResourceSelectMenuPortals();
}

function openResourceSelect(select, { focus = "selected" } = {}) {
    if (!(select instanceof HTMLSelectElement)) return;
    if (select.disabled) return;
    const shell = select.closest(".resource-select-shell");
    if (!shell) return;
    const trigger = shell.querySelector(".resource-select-trigger");
    const menu = getResourceSelectMenu(shell);
    closeResourceSelects({ exceptId: select.id });
    shell.classList.add("is-open");
    if (menu) menu.hidden = false;
    if (trigger) trigger.setAttribute("aria-expanded", "true");
    if (select.dataset.resourceSelectPortal === "true") portalResourceSelectMenu(shell, trigger, menu);
    S.openResourceSelectId = select.id;
    focusResourceSelectOption(shell, focus);
}

// 容器重绘后把用户正开着的那个下拉框重新打开。下拉框的身份必须稳定
// （select.id），否则整块 DOM 重建等于把它关掉；S.openResourceSelectId 只在
// 真正开着时非空，所以选完值、按 Esc、点别处之后不会再被"恢复"打开。
function restoreOpenResourceSelect(container = document) {
    const openId = String(S.openResourceSelectId || "").trim();
    if (!openId) return false;
    if (!container || typeof container.querySelector !== "function") return false;
    const shell = container.querySelector(`.resource-select-shell[data-select-id="${openId}"]`);
    if (!shell || shell.classList.contains("is-open")) return false;
    const select = shell.querySelector("select.resource-select");
    if (!(select instanceof HTMLSelectElement)) return false;
    openResourceSelect(select);
    return true;
}

function buildResourceSelect(select) {
    if (!(select instanceof HTMLSelectElement) || select.dataset.customized === "true") return;
    const parent = select.parentElement;
    if (!parent) return;

    const shell = document.createElement("div");
    shell.className = "resource-select-shell";
    shell.dataset.selectId = select.id || `resource-select-${Math.random().toString(36).slice(2, 8)}`;

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "resource-select-trigger";
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", `${shell.dataset.selectId}-menu`);

    const valueEl = document.createElement("span");
    valueEl.className = "resource-select-value";
    const iconEl = document.createElement("span");
    iconEl.className = "resource-select-icon";
    iconEl.setAttribute("aria-hidden", "true");
    iconEl.innerHTML = `
        <svg viewBox="0 0 18 18" focusable="false" aria-hidden="true">
            <path d="M4.5 6.75L9 11.25L13.5 6.75" />
        </svg>
    `;
    trigger.append(valueEl, iconEl);

    const menu = document.createElement("div");
    menu.className = "resource-select-menu";
    menu.id = `${shell.dataset.selectId}-menu`;
    menu.setAttribute("role", "listbox");
    menu.hidden = true;
    menu.setAttribute("aria-label", resourceSelectLabel(select));

    [...select.options].forEach((option) => {
        const optionButton = document.createElement("button");
        optionButton.type = "button";
        optionButton.className = "resource-select-option";
        optionButton.dataset.value = option.value;
        optionButton.setAttribute("role", "option");
        optionButton.tabIndex = -1;

        const label = document.createElement("span");
        label.className = "resource-select-option-label";
        label.textContent = String(option.textContent || "").trim();
        optionButton.append(label);
        optionButton.addEventListener("click", () => setResourceSelectValue(select, option.value));
        optionButton.addEventListener("keydown", (e) => {
            if (e.key === "ArrowDown") {
                e.preventDefault();
                focusResourceSelectOption(shell, "next");
            }
            if (e.key === "ArrowUp") {
                e.preventDefault();
                focusResourceSelectOption(shell, "prev");
            }
            if (e.key === "Home") {
                e.preventDefault();
                focusResourceSelectOption(shell, "first");
            }
            if (e.key === "End") {
                e.preventDefault();
                focusResourceSelectOption(shell, "last");
            }
            if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                setResourceSelectValue(select, option.value);
            }
            if (e.key === "Escape") {
                e.preventDefault();
                closeResourceSelects({ restoreFocus: true });
            }
            if (e.key === "Tab") closeResourceSelects();
        });
        menu.appendChild(optionButton);
    });

    trigger.addEventListener("click", () => {
        if (select.disabled) return;
        const isOpen = shell.classList.contains("is-open");
        if (isOpen) closeResourceSelects({ restoreFocus: true });
        else openResourceSelect(select);
    });
    trigger.addEventListener("keydown", (e) => {
        if (select.disabled) return;
        if (e.key === "ArrowDown") {
            e.preventDefault();
            openResourceSelect(select, { focus: "first" });
        }
        if (e.key === "ArrowUp") {
            e.preventDefault();
            openResourceSelect(select, { focus: "last" });
        }
        if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            const isOpen = shell.classList.contains("is-open");
            if (isOpen) closeResourceSelects({ restoreFocus: true });
            else openResourceSelect(select);
        }
        if (e.key === "Escape") {
            e.preventDefault();
            closeResourceSelects({ restoreFocus: true });
        }
    });

    select.classList.add("resource-select-native");
    select.dataset.customized = "true";
    select.tabIndex = -1;
    select.setAttribute("aria-hidden", "true");
    select.addEventListener("change", () => syncResourceSelectUI(select));

    parent.insertBefore(shell, select);
    shell.append(select, trigger, menu);
    syncResourceSelectUI(select);
}

function enhanceResourceSelects() {
    syncResourceSelectMenuPortals();
    document.querySelectorAll("select.resource-select").forEach((select) => buildResourceSelect(select));
}

function finalizeProjectExit() {
    try {
        window.close();
    } catch (error) {
        void error;
    }
    window.setTimeout(() => {
        try {
            window.location.replace("about:blank");
        } catch (error) {
            window.location.href = "about:blank";
        }
    }, 120);
}

async function requestProjectExit() {
    const payload = await ApiClient.getBootstrapExitCheck();
    const hasRunning = !!payload?.has_running_work;
    const sessionCount = Array.isArray(payload?.running_sessions) ? payload.running_sessions.length : 0;
    const taskCount = Array.isArray(payload?.running_tasks) ? payload.running_tasks.length : 0;
    const memoryCount = Number(payload?.running_memory_count || 0);
    openConfirm({
        title: "确认退出项目？",
        text: hasRunning
            ? `检测到${sessionCount}个进行中的对话，${taskCount}个进行中的任务，${memoryCount}个正在处理的记忆。退出前将中断，下次启动项目时将自动恢复运行。`
            : "确认后会关闭项目服务与当前网页。",
        confirmLabel: "退出项目",
        confirmKind: "danger",
        returnFocus: U.projectSettings,
        onConfirm: async () => {
            // 不再向操作员要一次「是否暂停」的勾选：退出本身就是暂停授权，
            // 服务端按 shutdown 合同真实暂停并记账，下次启动自动恢复。
            await ApiClient.exitBootstrap({ pause_running_work: true });
            finalizeProjectExit();
        },
    });
}

const PROJECT_SETTINGS_ERROR_TEXT = {
    "invalid password": "当前密码不正确",
    "password is required": "请输入新密码",
    "password_confirmation_mismatch": "两次输入的新密码不一致",
    "project is locked": "项目已锁定，请先解锁",
    "secret key is not configured": "项目还没有设置密码",
};

function projectSettingsErrorText(error) {
    const key = String(error?.message || error?.code || "").trim();
    return PROJECT_SETTINGS_ERROR_TEXT[key] || key || "操作失败";
}

function isProjectSettingsOpen() {
    return !!U.projectSettingsBackdrop && !U.projectSettingsBackdrop.hidden;
}

function setProjectSettingsBusy(busy) {
    const disabled = Boolean(busy);
    [U.projectSettingsChangePassword, U.projectSettingsAutostart, U.projectSettingsLock, U.projectSettingsExit]
        .forEach((element) => {
            if (element) element.disabled = disabled;
        });
}

function clearProjectSettingsPasswords() {
    [U.projectSettingsCurrentPassword, U.projectSettingsNewPassword, U.projectSettingsNewPasswordConfirm]
        .forEach((element) => {
            if (element) element.value = "";
        });
}

function isPasswordChangeOpen() {
    return !!U.passwordChangeBackdrop && !U.passwordChangeBackdrop.hidden;
}

function openPasswordChangeDialog() {
    if (!U.passwordChangeBackdrop) return;
    U.passwordChangeBackdrop.hidden = false;
    U.passwordChangeBackdrop.classList.add("is-open");
    window.requestAnimationFrame(() => U.projectSettingsCurrentPassword?.focus?.());
}

function closePasswordChangeDialog() {
    if (!U.passwordChangeBackdrop) return;
    U.passwordChangeBackdrop.hidden = true;
    U.passwordChangeBackdrop.classList.remove("is-open");
    clearProjectSettingsPasswords();
}

function openProjectSettingsDialog() {
    if (!U.projectSettingsBackdrop) return;
    U.projectSettingsBackdrop.hidden = false;
    U.projectSettingsBackdrop.classList.add("is-open");
    U.projectSettings?.setAttribute("aria-expanded", "true");
    void syncProjectSettingsAutostart();
    void syncProjectSettingsDataRoot();
    renderProjectSettingsUpdate(S.updateStatus);
    renderStarGuide();
    void refreshUpdateStatus();
    window.requestAnimationFrame(() => U.projectSettingsDialog?.focus?.());
}

function closeProjectSettingsDialog() {
    if (!U.projectSettingsBackdrop) return;
    closeProjectSettingsQrPopover();
    closePasswordChangeDialog();
    closeConfigBundleDialog();
    closeUpdateReleaseDialog({ restoreFocus: false });
    U.projectSettingsBackdrop.hidden = true;
    U.projectSettingsBackdrop.classList.remove("is-open");
    U.projectSettings?.setAttribute("aria-expanded", "false");
    clearProjectSettingsPasswords();
}

// Star 引导：坐在设置弹窗之上那一条请求。判据只有两条，都不写在界面上——点叉号之后静默七天，
// 或者本机换了一个版本号就再出现一次；对用户那里只有那颗叉号。
const STAR_GUIDE_DISMISS_KEY = "g3ku.ui.star-guide.dismiss.v1";
const STAR_GUIDE_SILENCE_MS = 7 * 24 * 60 * 60 * 1000;

function starGuideCurrentVersion() {
    return String(S.updateStatus?.current_version || "").trim();
}

function starGuideDismissalFromStorage() {
    try {
        const raw = window.localStorage?.getItem?.(STAR_GUIDE_DISMISS_KEY);
        const parsed = raw ? JSON.parse(raw) : null;
        return parsed && typeof parsed === "object" ? parsed : null;
    } catch {
        return null;
    }
}

function isStarGuideDismissed(dismissal, currentVersion) {
    if (!dismissal) return false;
    const dismissedAt = Number(dismissal.at);
    if (!Number.isFinite(dismissedAt)) return false;
    if (Date.now() - dismissedAt >= STAR_GUIDE_SILENCE_MS) return false;
    // 换档判据要两边都有读数才成立：台账还没回来时只看时间，否则一次关在版本未知时的点击
    // 会被随后才拿到的版本号判成"换了版"，引导下一秒就回到屏幕上。
    const dismissedVersion = String(dismissal.v || "").trim();
    if (dismissedVersion && currentVersion && dismissedVersion !== currentVersion) return false;
    return true;
}

function renderStarGuide() {
    if (!U.starGuideBanner) return;
    U.starGuideBanner.hidden = S.starGuideDismissed
        || isStarGuideDismissed(starGuideDismissalFromStorage(), starGuideCurrentVersion());
}

function dismissStarGuide() {
    // 先落内存再落盘：隐私模式下写不进 localStorage 时，本次会话也得守住用户刚做的那一次关闭，
    // 不能靠 30 秒那一拍的重绘把横幅翻回来。
    S.starGuideDismissed = true;
    writeStoredUiPreference(
        STAR_GUIDE_DISMISS_KEY,
        JSON.stringify({ at: Date.now(), v: starGuideCurrentVersion() })
    );
    if (U.starGuideBanner) U.starGuideBanner.hidden = true;
}

function isProjectSettingsQrOpen() {
    return !!U.projectSettingsQrPopover && !U.projectSettingsQrPopover.hidden;
}

function setProjectSettingsQrOpen(open) {
    if (!U.projectSettingsQrPopover) return;
    U.projectSettingsQrPopover.hidden = !open;
    U.projectSettingsQrBtn?.setAttribute("aria-expanded", open ? "true" : "false");
}

function closeProjectSettingsQrPopover() {
    if (!isProjectSettingsQrOpen()) return false;
    setProjectSettingsQrOpen(false);
    return true;
}

// 二维码图片由后续上传的文件提供：文件缺席时弹层显示占位，而不是破图。
function syncProjectSettingsQrImage() {
    const image = U.projectSettingsQrImage;
    if (!image) return;
    const apply = (loaded) => {
        image.hidden = !loaded;
        if (U.projectSettingsQrPlaceholder) U.projectSettingsQrPlaceholder.hidden = loaded;
    };
    if (image.complete) {
        apply(image.naturalWidth > 0);
        return;
    }
    // lazy 图片在弹层打开前不会发起加载：占位先显形，load/error 再翻面。
    if (U.projectSettingsQrPlaceholder) U.projectSettingsQrPlaceholder.hidden = false;
    image.addEventListener("load", () => apply(true), { once: true });
    image.addEventListener("error", () => apply(false), { once: true });
}

function bindProjectSettingsQr() {
    syncProjectSettingsQrImage();
    U.projectSettingsQrBtn?.addEventListener("click", () => {
        setProjectSettingsQrOpen(!isProjectSettingsQrOpen());
    });
}

async function syncProjectSettingsAutostart() {
    try {
        const autostart = await ApiClient.getBootstrapAutostart();
        // 没有可用登记面（容器、没有 systemd 用户实例的机器）时这颗整颗不画：
        // 一颗永远勾不上的勾选框比没有更让人怀疑是界面坏了。
        if (U.projectSettingsAutostartRow) {
            U.projectSettingsAutostartRow.hidden = !Boolean(autostart && autostart.supported);
        }
        if (U.projectSettingsAutostart) {
            U.projectSettingsAutostart.checked = Boolean(autostart && autostart.installed);
        }
    } catch (error) {
        // 状态读不到时保持勾选框原样，让操作者自己决定。
    }
}

// ---- 数据目录：显示 / 更改 / 打开文件夹 ------------------------------------
const DATA_ROOT_SOURCE_LABELS = { default: "默认（安装目录）", pointer: "自定义", env: "环境变量" };
let dataRootPending = null;
let dataRootPickerAvailable = false;

function renderProjectSettingsDataRoot(info) {
    if (!U.projectSettingsDataRootPath) return;
    const root = String(dataRootPending?.data_root || info?.data_root || "");
    U.projectSettingsDataRootPath.textContent = root || "读取中…";
    U.projectSettingsDataRootPath.title = root;
    if (U.projectSettingsDataRootSource) {
        U.projectSettingsDataRootSource.textContent = dataRootPending
            ? "待重启生效"
            : (DATA_ROOT_SOURCE_LABELS[String(info?.source || "")] || "");
    }
}

async function syncProjectSettingsDataRoot() {
    try {
        const status = await ApiClient.getBootstrapStatus();
        dataRootPickerAvailable = Boolean(status?.dir_picker?.available);
        // 重启回来后指针已是新根：待生效标记随之作废。
        if (dataRootPending && String(status?.data_root?.data_root || "") === String(dataRootPending.data_root || "")) {
            dataRootPending = null;
        }
        renderProjectSettingsDataRoot(status?.data_root);
    } catch (error) {
        renderProjectSettingsDataRoot(null);
    }
}

async function openProjectDataDir() {
    try {
        await ApiClient.openBootstrapDataDir();
    } catch (error) {
        showToast({ title: "打开文件夹失败", text: projectSettingsErrorText(error), kind: "error" });
    }
}

function confirmDataRootChange(target) {
    const text = String(target || "").trim();
    if (!text) return;
    openConfirm({
        title: "确认更改数据目录？",
        text: `新目录：${text}。现有数据不会自动迁移：任务库、临时文件等仍留在旧目录，新目录从空开始；配置与密钥留在安装目录。更改后项目会自动重启，重启后使用新目录。`,
        confirmLabel: "更改并重启",
        confirmKind: "warn",
        returnFocus: U.projectSettingsDataRootChange,
        onConfirm: async () => {
            const item = await ApiClient.changeBootstrapDataRoot(text);
            dataRootPending = item;
            renderProjectSettingsDataRoot(null);
            closeProjectSettingsDialog();
            await restartProjectAndWatch("数据目录已更改", "正在重启项目，重启后使用新数据目录");
        },
    });
}

async function changeProjectDataRoot() {
    if (dataRootPickerAvailable) {
        let picked = null;
        try {
            picked = await ApiClient.pickBootstrapDataDir();
        } catch (error) {
            showToast({ title: "目录选择框不可用", text: projectSettingsErrorText(error), kind: "error" });
            return;
        }
        if (picked?.cancelled || !picked?.path) return;
        confirmDataRootChange(picked.path);
        return;
    }
    openConfirm({
        title: "更改数据目录",
        text: "当前环境不提供本机目录选择框，请输入新的数据目录绝对路径。",
        confirmLabel: "下一步",
        input: { label: "数据目录（绝对路径）", placeholder: "例如 D:\\NegiData", required: true },
        returnFocus: U.projectSettingsDataRootChange,
        onConfirm: async ({ value }) => {
            confirmDataRootChange(String(value || "").trim());
        },
    });
}

// ---- 重启守望：常驻 toast + 轮询状态，服务回来后整页刷新 --------------------
let restartWatchTimer = null;

function stopRestartWatch() {
    if (restartWatchTimer) {
        clearInterval(restartWatchTimer);
        restartWatchTimer = null;
    }
}

function watchProjectRestart(title, detail) {
    stopRestartWatch();
    const startedAt = Date.now();
    const render = (text) => showToast({ title, text, kind: "info", persistent: true, spin: true });
    render(`${detail}…`);
    restartWatchTimer = setInterval(async () => {
        const seconds = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        if (seconds > 240) {
            stopRestartWatch();
            showToast({ title: "重启等待超时", text: "服务长时间未恢复，请检查服务状态后手动刷新页面。", kind: "error", persistent: true });
            return;
        }
        try {
            const status = await ApiClient.getBootstrapStatus({ timeoutMs: 4000 });
            const mode = String(status?.mode || "").trim().toLowerCase();
            if (mode === "unlocked" && status?.runtime_ready) {
                stopRestartWatch();
                window.location.reload();
                return;
            }
            if (mode === "locked" || mode === "setup") {
                stopRestartWatch();
                window.location.reload();
                return;
            }
            render(`${detail}… 已等 ${seconds} 秒`);
        } catch (error) {
            render(`${detail}… 等待服务恢复（已等 ${seconds} 秒）`);
        }
    }, 1500);
}

async function restartProjectAndWatch(title, detail) {
    try {
        await ApiClient.restartBootstrap();
    } catch (error) {
        showToast({
            title,
            text: `${detail}。自动重启不可用（${projectSettingsErrorText(error)}），请手动重启项目。`,
            kind: "warn",
            persistent: true,
        });
        return;
    }
    watchProjectRestart(title, detail);
}

async function submitProjectPasswordChange() {
    const currentPassword = String(U.projectSettingsCurrentPassword?.value || "");
    const newPassword = String(U.projectSettingsNewPassword?.value || "");
    const passwordConfirm = String(U.projectSettingsNewPasswordConfirm?.value || "");
    if (!currentPassword || !newPassword) {
        showToast({ title: "请填写完整", text: "当前密码与新密码都不能为空。", kind: "error" });
        return;
    }
    if (newPassword !== passwordConfirm) {
        showToast({ title: "两次输入的新密码不一致", kind: "error" });
        return;
    }
    setProjectSettingsBusy(true);
    try {
        await ApiClient.changeBootstrapPassword({
            current_password: currentPassword,
            new_password: newPassword,
            password_confirm: passwordConfirm,
        });
        closePasswordChangeDialog();
        showToast({ title: "密码已修改", text: "自动解锁保存的是主密钥，改密后仍然有效。", kind: "success" });
    } catch (error) {
        showToast({ title: "修改密码失败", text: projectSettingsErrorText(error), kind: "error" });
    } finally {
        setProjectSettingsBusy(false);
    }
}

async function applyProjectAutostartChange(enabled) {
    setProjectSettingsBusy(true);
    try {
        const item = await ApiClient.setBootstrapAutostart(enabled);
        if (U.projectSettingsAutostart) {
            U.projectSettingsAutostart.checked = Boolean(item?.installed);
        }
        showToast({
            title: enabled ? "已开启开机自启" : "已关闭开机自启",
            text: enabled
                ? "这台机器登录后自动拉起 Negi；已经在跑的实例不受影响。"
                : "登录时不再自动拉起；已经在跑的实例不受影响。",
            kind: "success",
        });
    } catch (error) {
        if (U.projectSettingsAutostart) U.projectSettingsAutostart.checked = !enabled;
        showToast({ title: "开机自启设置失败", text: projectSettingsErrorText(error), kind: "error" });
    } finally {
        setProjectSettingsBusy(false);
    }
}

async function lockProjectFromSettings() {
    setProjectSettingsBusy(true);
    try {
        await ApiClient.lockBootstrap();
        closeProjectSettingsDialog();
        // 锁定后所有 /api 都会 423，直接回到解锁界面，而不是让界面留着报错。
        window.location.reload();
    } catch (error) {
        setProjectSettingsBusy(false);
        showToast({ title: "锁定失败", text: projectSettingsErrorText(error), kind: "error" });
    }
}

function isConfigBundleOpen() {
    return !!U.configBundleBackdrop && !U.configBundleBackdrop.hidden;
}

// 弹窗先只给「导入 / 导出」两个入口，选定方向后再展开那一面自己的控件：
// 同一屏里同时摆两套范围与口令，会把"我现在是在打包还是往本机落盘"读糊。
function setConfigBundleView(view) {
    const next = view === "export" || view === "import" ? view : "menu";
    if (U.configBundleMenu) U.configBundleMenu.hidden = next !== "menu";
    if (U.configBundleExportPanel) U.configBundleExportPanel.hidden = next !== "export";
    if (U.configBundleImportPanel) U.configBundleImportPanel.hidden = next !== "import";
    if (U.configBundleBack) U.configBundleBack.hidden = next === "menu";
    if (next === "export") void loadRecentConfigBundles();
    syncConfigBundleImportRest();
}

function setConfigBundleBusy(busy) {
    const disabled = Boolean(busy);
    [U.configBundleExport, U.configBundleImport]
        .forEach((element) => {
            if (element) element.disabled = disabled;
        });
}

// 导入面板在选包之前只露文件选择：范围与口令都等文件落定后再出现。
function syncConfigBundleImportRest() {
    if (!U.configBundleImportRest) return;
    U.configBundleImportRest.hidden = !U.configBundleImportFile?.files?.[0];
}

function syncConfigBundleFileName() {
    if (U.configBundleImportName) {
        const file = U.configBundleImportFile?.files?.[0];
        U.configBundleImportName.textContent = file ? String(file.name || "已选择") : "未选择文件";
    }
    syncConfigBundleImportRest();
}

function usesProjectBundlePassword() {
    return U.configBundleUseProjectPassword ? U.configBundleUseProjectPassword.checked !== false : true;
}

// 缺元素（未渲染/被裁掉）一律回默认值：配置在、其余面不在，与 HTML 的 checked 初始态一致。
function bundleScopeState(configElement, memoryElement, personaElement, stickersElement, resourcesElement, outputElement, sessionsElement) {
    const includeConfig = configElement ? configElement.checked !== false : true;
    const includeMemory = memoryElement ? memoryElement.checked === true : false;
    const includePersona = personaElement ? personaElement.checked === true : false;
    const includeStickers = stickersElement ? stickersElement.checked === true : false;
    const includeResources = resourcesElement ? resourcesElement.checked === true : false;
    const includeOutput = outputElement ? outputElement.checked === true : false;
    const includeSessions = sessionsElement ? sessionsElement.checked === true : false;
    return { includeConfig, includeMemory, includePersona, includeStickers, includeResources, includeOutput, includeSessions };
}

function configBundleExportScopes() {
    return bundleScopeState(
        U.configBundleExportConfig,
        U.configBundleExportMemory,
        U.configBundleExportPersona,
        U.configBundleExportStickers,
        U.configBundleExportResources,
        U.configBundleExportOutput,
        U.configBundleExportSessions,
    );
}

function configBundleImportScopes() {
    return bundleScopeState(
        U.configBundleImportConfig,
        U.configBundleImportMemory,
        U.configBundleImportPersona,
        U.configBundleImportStickers,
        U.configBundleImportResources,
        U.configBundleImportOutput,
        U.configBundleImportSessions,
    );
}

function bundleScopeLabels(scopes) {
    return [
        scopes.includeConfig ? "配置" : "",
        scopes.includeMemory ? "记忆" : "",
        scopes.includePersona ? "人设" : "",
        scopes.includeStickers ? "表情包" : "",
        scopes.includeResources ? "技能与工具" : "",
        scopes.includeOutput ? "产出" : "",
        scopes.includeSessions ? "会话" : "",
    ].filter(Boolean).join("、");
}

function bundleScopeSummary(item) {
    const memory = Number(item?.memory_entry_count || 0);
    const persona = Number(item?.persona_entry_count || 0);
    const stickers = Number(item?.sticker_entry_count || 0);
    const resources = Number(item?.resource_entry_count || 0);
    const output = Number(item?.output_entry_count || 0);
    const sessions = Number(item?.session_entry_count || 0);
    if (!memory && !persona && !stickers && !resources && !output && !sessions) return "";
    return `（配置 ${Number(item?.config_entry_count || 0)}、记忆 ${memory}、人设 ${persona}、表情包 ${stickers}、技能与工具 ${resources}、产出 ${output}、会话 ${sessions}）`;
}

function resetBundleScopeCheckboxes() {
    [U.configBundleExportConfig, U.configBundleImportConfig].forEach((element) => {
        if (element) element.checked = true;
    });
    [
        U.configBundleExportMemory,
        U.configBundleImportMemory,
        U.configBundleExportPersona,
        U.configBundleImportPersona,
        U.configBundleExportStickers,
        U.configBundleImportStickers,
        U.configBundleExportResources,
        U.configBundleImportResources,
        U.configBundleExportOutput,
        U.configBundleImportOutput,
        U.configBundleExportSessions,
        U.configBundleImportSessions,
    ].forEach((element) => {
        if (element) element.checked = false;
    });
    bundleResourceSelection = { skills: [], tools: [] };
    syncBundleResourceCount();
    bundleSessionSelection = [];
    bundleSessionWorkspaces = [];
    syncBundleSessionCount();
}

function syncConfigBundlePasswordField() {
    const useProject = usesProjectBundlePassword();
    if (U.configBundleExportPasswordField) U.configBundleExportPasswordField.hidden = useProject;
    if (U.configBundleExportConfirmField) U.configBundleExportConfirmField.hidden = useProject;
}

function clearConfigBundleInputs() {
    [U.configBundleExportPassword, U.configBundleExportConfirm, U.configBundleImportPassword]
        .forEach((element) => {
            if (element) element.value = "";
        });
    if (U.configBundleImportFile) U.configBundleImportFile.value = "";
    if (U.configBundleUseProjectPassword) U.configBundleUseProjectPassword.checked = true;
    resetBundleScopeCheckboxes();
    closeBundleImportPreviewDialog();
    syncConfigBundleFileName();
    syncConfigBundlePasswordField();
}

function openConfigBundleDialog() {
    if (!U.configBundleBackdrop) return;
    U.configBundleBackdrop.hidden = false;
    U.configBundleBackdrop.classList.add("is-open");
    setConfigBundleView("menu");
    syncConfigBundlePasswordField();
    window.requestAnimationFrame(() => U.configBundleDialog?.focus?.());
}

function closeConfigBundleDialog() {
    if (!U.configBundleBackdrop) return;
    U.configBundleBackdrop.hidden = true;
    U.configBundleBackdrop.classList.remove("is-open");
    clearConfigBundleInputs();
    setConfigBundleView("menu");
}

function downloadConfigBundleFile(filename) {
    triggerMediaDownload(ApiClient.getConfigBundleDownloadUrl(filename), filename);
}

// 「最近生成的包」：包本身要口令才读得开，内容面只有导出时落下的侧车记得，所以这一栏
// 只答三件事——文件名、导出时间与体积、这个包里各面各有多少文件。
function renderRecentConfigBundles(items) {
    if (!U.configBundleRecentList) return;
    const rows = Array.isArray(items) ? items : [];
    if (!rows.length) {
        U.configBundleRecentList.innerHTML = `<p class="config-bundle-file-name">这台机器还没有生成过配置包。</p>`;
        return;
    }
    U.configBundleRecentList.innerHTML = rows.map((item) => {
        const stamp = Number(item?.finished_at || 0) * 1000;
        const time = stamp > 0 ? formatClock(new Date(stamp).toISOString(), { withDate: true, withYear: true }) : "";
        const size = formatFileSize(item?.bytes);
        const faces = [
            ["配置", item?.config_entry_count],
            ["记忆", item?.memory_entry_count],
            ["人设", item?.persona_entry_count],
            ["表情包", item?.sticker_entry_count],
            ["技能与工具", item?.resource_entry_count],
            ["产出", item?.output_entry_count],
            ["会话", item?.session_entry_count],
        ]
            .filter(([, count]) => Number(count) > 0)
            .map(([label, count]) => `${label} ${Number(count)}`);
        const contents = item?.recorded
            ? `共 ${Number(item?.entry_count || 0)} 个文件（${faces.join("、")}）`
            : "内容无记录（这份包导出时还没有记账）";
        const filename = String(item?.filename || "");
        return `
            <div class="config-bundle-recent-item">
                <div class="config-bundle-recent-head">
                    <span class="config-bundle-recent-name">${esc(filename)}</span>
                    <span class="config-bundle-recent-actions">
                        <button class="toolbar-btn ghost" type="button"
                            data-bundle-download="${esc(filename)}">下载</button>
                        <button class="toolbar-btn ghost" type="button"
                            data-bundle-delete="${esc(filename)}">删除</button>
                    </span>
                </div>
                <div class="config-bundle-recent-meta">${esc([time, size].filter(Boolean).join(" · "))}</div>
                <div class="config-bundle-recent-contents">${esc(contents)}</div>
            </div>`;
    }).join("");
}

async function loadRecentConfigBundles() {
    if (!U.configBundleRecentList) return;
    try {
        renderRecentConfigBundles(await ApiClient.getRecentConfigBundles());
    } catch (error) {
        U.configBundleRecentList.innerHTML = `<p class="config-bundle-file-name">读取最近生成的包失败。</p>`;
    }
}

// 行内下载键走的是真点击：补发回执里那次自动下载没有用户手势，才会被浏览器或窗口壳拦掉。
function onRecentBundleDownloadClick(event) {
    const filename = String(event?.target?.closest?.("[data-bundle-download]")?.dataset?.bundleDownload || "").trim();
    if (filename) downloadConfigBundleFile(filename);
}

// 删除不可逆：包没了就只能重新导出一次，所以先过确认，再让服务端连侧车一起删。
function onRecentBundleDeleteClick(event) {
    const filename = String(event?.target?.closest?.("[data-bundle-delete]")?.dataset?.bundleDelete || "").trim();
    if (!filename) return;
    openConfirm({
        title: "删除这个配置包？",
        text: `${filename} 会连同它的记账文件一起从这台机器上移除，删掉之后只能重新导出。`,
        confirmLabel: "删除",
        confirmKind: "danger",
        onConfirm: async () => {
            try {
                await ApiClient.deleteConfigBundle(filename);
            } catch (error) {
                throw new Error(String(error?.message || "") === "bundle_busy"
                    ? "正在导出或导入配置包，等它结束后再删除。"
                    : "删除失败，请刷新列表后重试。");
            }
            await loadRecentConfigBundles();
            showToast({ title: "已删除配置包", text: `${filename} 已从磁盘移除。`, kind: "success" });
        },
    });
}

// 配置包长任务的进度：服务端单飞账本（收集/压缩/解压/落盘逐段上报），页面每秒轮询，
// 常驻 toast 画「阶段 · 百分比 · 已等 N 秒」。成功/失败用各自的结果 toast 覆盖它。
let bundleProgressTimer = null;
let bundleProgressGeneration = 0;
// 取消已提交：进度渲染改说「取消中」，取消键同时撤掉，避免重复点。
let bundleCancelRequested = false;

const BUNDLE_PHASE_LABELS = {
    start: "准备",
    collect: "收集文件",
    compress: "压缩",
    decrypt: "解密",
    decompress: "解压",
    backup: "备份现有数据",
    apply: "写入文件",
    done: "完成",
};

function stopConfigBundleProgress() {
    bundleProgressGeneration += 1;
    if (bundleProgressTimer) {
        clearInterval(bundleProgressTimer);
        bundleProgressTimer = null;
    }
}

function startConfigBundleProgress(title, detail, { onCancel = null } = {}) {
    stopConfigBundleProgress();
    bundleCancelRequested = false;
    const generation = bundleProgressGeneration;
    const startedAt = Date.now();
    let latest = null;
    const render = () => {
        if (generation !== bundleProgressGeneration) return;
        const seconds = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        let progressText = "";
        if (latest?.active && !bundleCancelRequested) {
            const label = BUNDLE_PHASE_LABELS[String(latest.phase || "")] || String(latest.phase || "");
            const total = Number(latest.total || 0);
            const done = Number(latest.done || 0);
            if (label) {
                progressText = total > 0
                    ? `${label} ${Math.min(100, Math.floor((done / total) * 100))}%（${done}/${total}）`
                    : (done > 0 ? `${label} ${done} 项` : label);
            }
        }
        if (bundleCancelRequested) {
            progressText = "取消中";
        }
        showToast({
            title,
            text: `${detail} · ${progressText ? `${progressText} · ` : ""}已等 ${seconds} 秒`,
            kind: "info",
            persistent: true,
            spin: true,
            cancel: onCancel && !bundleCancelRequested ? { label: "取消", onClick: onCancel } : null,
        });
    };
    const poll = async () => {
        try {
            latest = await ApiClient.getConfigBundleProgress();
        } catch (error) {
            // 读不到进度就退回纯计时：进度面是锦上添花，不能把它变成新的失败源。
        }
        render();
    };
    render();
    void poll();
    bundleProgressTimer = setInterval(() => void poll(), 1000);
}

// 取消入口：先二次确认，再向服务端发取消信号；真正的终态由在飞请求自己返回。
function requestBundleJobCancel(kindLabel) {
    openConfirm({
        title: `取消${kindLabel}？`,
        text: "已收集或已解压的部分会被丢弃；一旦进入写入阶段，任务会照常完成而不再中止。",
        confirmLabel: "取消任务",
        confirmKind: "danger",
        onConfirm: async () => {
            bundleCancelRequested = true;
            try {
                await ApiClient.cancelConfigBundle();
            } catch (error) {
                // 任务恰好已结束时服务端回 bundle_no_job：不打扰，等在飞请求给终态。
            }
        },
    });
}

// ---- 刷新恢复：进度账本在服务端，刷新掉页面后按账本重挂进度并补发回执 ----
const BUNDLE_RESULT_SEEN_KEY = "g3ku.ui.bundle-result-seen.v1";
let bundleResultHandledFinishedAt = null;
let bundleResumeStarted = false;

function markBundleResultSeen(finishedAt) {
    const stamp = String(finishedAt || "").trim();
    if (!stamp) return;
    bundleResultHandledFinishedAt = stamp;
    writeStoredUiPreference(BUNDLE_RESULT_SEEN_KEY, stamp);
}

// 失败/取消分支拿不到响应里的 finished_at：补读一次账本，把这条结果标记为已处理。
async function markLatestBundleResultSeen() {
    try {
        const snapshot = await ApiClient.getConfigBundleProgress();
        markBundleResultSeen(snapshot?.last_result?.finished_at);
    } catch (error) {
        // 账本读不到就不标记：下次刷新最多重播一次回执，不会丢结果。
    }
}

function maybeReplayBundleResult(result) {
    if (!result || typeof result !== "object") return;
    const stamp = String(result.finished_at || "").trim();
    if (!stamp) return;
    if (stamp === bundleResultHandledFinishedAt) return;
    if (stamp === String(readStoredUiPreference(BUNDLE_RESULT_SEEN_KEY) || "").trim()) return;
    markBundleResultSeen(stamp);
    const op = String(result.op || "");
    if (result.ok === false) {
        const code = String(result.code || "");
        if (code === "bundle_cancelled") {
            showToast({ title: op === "import" ? "已取消导入" : "已取消导出", kind: "info" });
            return;
        }
        showToast({
            title: op === "import" ? "导入失败" : "导出失败",
            text: projectSettingsErrorText({ message: code }),
            kind: "error",
        });
        return;
    }
    if (op === "import") {
        watchProjectRestart("配置包已导入", "导入任务已完成，正在重启项目");
        return;
    }
    const counts = `共 ${Number(result.entry_count || 0)} 个文件${bundleScopeSummary(result)}`;
    const skipped = Number(result.skipped_entry_count || 0);
    const skippedNote = skipped > 0 ? `已跳过 ${skipped} 个无法读取的文件。` : "";
    const filename = String(result.filename || "").trim();
    if (filename) downloadConfigBundleFile(filename);
    // 刷新后的补发落在页面加载或轮询里，没有用户手势：浏览器与桌面窗口壳都可能把这次
    // 程序化下载静默拦掉，而页面收不到任何失败信号。所以除照旧补发一次，还要留一颗真
    // 点击的下载入口，并且这条 toast 不自动消失。
    showToast({
        title: "配置包已生成",
        text: `${counts}。${skippedNote}下载已重新发起；若被浏览器拦截，点左侧箭头重新下载。`,
        kind: "success",
        persistent: true,
        action: filename ? { label: "下载配置包", onClick: () => downloadConfigBundleFile(filename) } : null,
    });
}

// 刷新后重挂正在跑的包任务：服务端继续执行，这里只负责把进度与取消入口还给操作员。
function watchResumedBundleJob(snapshot) {
    const op = snapshot?.op === "import" ? "import" : "export";
    const title = op === "import" ? "正在导入配置包" : "正在导出配置包";
    const kindLabel = op === "import" ? "导入配置包" : "导出配置包";
    const startedAt = Number(snapshot?.started_at || 0) > 0
        ? Number(snapshot.started_at) * 1000
        : Date.now();
    bundleCancelRequested = false;
    stopConfigBundleProgress();
    const generation = bundleProgressGeneration;
    let current = snapshot;
    const render = () => {
        if (generation !== bundleProgressGeneration) return;
        const seconds = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        let progressText = "";
        if (!bundleCancelRequested) {
            const label = BUNDLE_PHASE_LABELS[String(current?.phase || "")] || "";
            const total = Number(current?.total || 0);
            const done = Number(current?.done || 0);
            if (label) {
                progressText = total > 0
                    ? `${label} ${Math.min(100, Math.floor((done / total) * 100))}%（${done}/${total}）`
                    : (done > 0 ? `${label} ${done} 项` : label);
            }
        }
        if (bundleCancelRequested) progressText = "取消中";
        showToast({
            title,
            text: `${progressText ? `${progressText} · ` : ""}已等 ${seconds} 秒`,
            kind: "info",
            persistent: true,
            spin: true,
            cancel: bundleCancelRequested ? null : { label: "取消", onClick: () => requestBundleJobCancel(kindLabel) },
        });
    };
    render();
    bundleProgressTimer = setInterval(async () => {
        if (generation !== bundleProgressGeneration) return;
        try {
            current = await ApiClient.getConfigBundleProgress();
        } catch (error) {
            // 服务端可能在导入后的重启里：继续等，超时由轮询自然结束前不打扰。
            return;
        }
        if (current && current.active === false) {
            stopConfigBundleProgress();
            maybeReplayBundleResult(current.last_result);
            return;
        }
        render();
    }, 1500);
}

async function resumeBundleJobOnLoad() {
    if (bundleResumeStarted) return;
    bundleResumeStarted = true;
    let snapshot = null;
    try {
        snapshot = await ApiClient.getConfigBundleProgress();
    } catch (error) {
        return;
    }
    if (!snapshot) return;
    if (snapshot.active) {
        watchResumedBundleJob(snapshot);
        return;
    }
    maybeReplayBundleResult(snapshot.last_result);
}

// ---- 技能与工具选择窗口（导出侧）-------------------------------------------
let bundleResourceSelection = { skills: [], tools: [] };
let bundleResourcePickerLists = { skills: [], tools: [] };

function bundleResourceSelectionCount() {
    return bundleResourceSelection.skills.length + bundleResourceSelection.tools.length;
}

function syncBundleResourceCount() {
    if (!U.configBundleExportResourcesCount) return;
    const count = bundleResourceSelectionCount();
    U.configBundleExportResourcesCount.textContent = count ? `已选 ${count} 项` : "";
}

function bundleResourcePickerItems(kind) {
    const list = kind === "skills" ? bundleResourcePickerLists.skills : bundleResourcePickerLists.tools;
    return (Array.isArray(list) ? list : []).map((item) => ({
        id: String((kind === "skills" ? item?.skill_id : item?.tool_id) || "").trim(),
        name: String(item?.display_name || "").trim(),
    })).filter((item) => item.id);
}

function renderBundleResourcePicker() {
    const selected = {
        skills: new Set(bundleResourceSelection.skills),
        tools: new Set(bundleResourceSelection.tools),
    };
    let total = 0;
    [["skills", U.bundleResourcePickerSkills], ["tools", U.bundleResourcePickerTools]].forEach(([kind, container]) => {
        if (!container) return;
        const items = bundleResourcePickerItems(kind);
        total += items.length;
        container.innerHTML = items.map((item) => `
            <label class="ui-checkbox-row bundle-resource-picker-item">
                <input class="ui-checkbox-input" type="checkbox" data-bundle-resource-kind="${kind}"
                    value="${esc(item.id)}"${selected[kind].has(item.id) ? " checked" : ""}>
                <span class="ui-checkbox-box" aria-hidden="true"></span>
                <span class="bundle-resource-picker-item-name">${esc(item.name || item.id)}</span>
                <span class="bundle-resource-picker-item-id">${esc(item.id)}</span>
            </label>`).join("");
    });
    if (U.bundleResourcePickerCount) {
        U.bundleResourcePickerCount.textContent = `已选 ${bundleResourceSelectionCount()} / ${total} 项`;
    }
    if (U.bundleResourcePickerConfirm) U.bundleResourcePickerConfirm.disabled = false;
}

function readBundleResourcePickerDom() {
    const next = { skills: [], tools: [] };
    [U.bundleResourcePickerSkills, U.bundleResourcePickerTools].forEach((container) => {
        container?.querySelectorAll("input[data-bundle-resource-kind]").forEach((input) => {
            if (!input.checked) return;
            const kind = input.dataset.bundleResourceKind === "tools" ? "tools" : "skills";
            const id = String(input.value || "").trim();
            if (id && !next[kind].includes(id)) next[kind].push(id);
        });
    });
    return next;
}

function setAllBundleResources(checked) {
    bundleResourceSelection = checked
        ? {
            skills: bundleResourcePickerItems("skills").map((item) => item.id),
            tools: bundleResourcePickerItems("tools").map((item) => item.id),
        }
        : { skills: [], tools: [] };
    renderBundleResourcePicker();
}

function invertBundleResources() {
    const current = readBundleResourcePickerDom();
    const selected = { skills: new Set(current.skills), tools: new Set(current.tools) };
    bundleResourceSelection = {
        skills: bundleResourcePickerItems("skills").map((item) => item.id).filter((id) => !selected.skills.has(id)),
        tools: bundleResourcePickerItems("tools").map((item) => item.id).filter((id) => !selected.tools.has(id)),
    };
    renderBundleResourcePicker();
}

function isBundleResourcePickerOpen() {
    return !!U.bundleResourcePickerBackdrop && !U.bundleResourcePickerBackdrop.hidden;
}

function closeBundleResourcePicker({ revert = false } = {}) {
    if (!U.bundleResourcePickerBackdrop) return;
    U.bundleResourcePickerBackdrop.hidden = true;
    U.bundleResourcePickerBackdrop.classList.remove("is-open");
    if (revert && U.configBundleExportResources) U.configBundleExportResources.checked = false;
    syncBundleResourceCount();
}

async function openBundleResourcePicker() {
    if (!U.bundleResourcePickerBackdrop) {
        if (U.configBundleExportResources) U.configBundleExportResources.checked = false;
        return;
    }
    U.bundleResourcePickerBackdrop.hidden = false;
    U.bundleResourcePickerBackdrop.classList.add("is-open");
    if (U.bundleResourcePickerStatus) {
        U.bundleResourcePickerStatus.hidden = false;
        U.bundleResourcePickerStatus.textContent = "正在读取技能与工具清单…";
    }
    if (U.bundleResourcePickerConfirm) U.bundleResourcePickerConfirm.disabled = true;
    if (U.bundleResourcePickerSkills) U.bundleResourcePickerSkills.innerHTML = "";
    if (U.bundleResourcePickerTools) U.bundleResourcePickerTools.innerHTML = "";
    window.requestAnimationFrame(() => U.bundleResourcePickerDialog?.focus?.());
    try {
        // 与技能/工具页同一数据源（含内置条目）。
        const [skills, tools] = await Promise.all([ApiClient.getSkills(0, 300), ApiClient.getTools(0, 300)]);
        if (!isBundleResourcePickerOpen()) return;
        bundleResourcePickerLists = { skills: skills || [], tools: tools || [] };
        if (U.bundleResourcePickerStatus) U.bundleResourcePickerStatus.hidden = true;
        renderBundleResourcePicker();
    } catch (error) {
        closeBundleResourcePicker({ revert: true });
        showToast({ title: "读取技能与工具失败", text: projectSettingsErrorText(error), kind: "error" });
    }
}

function confirmBundleResourcePicker() {
    const next = readBundleResourcePickerDom();
    if (!next.skills.length && !next.tools.length) {
        showToast({ title: "请至少勾选一项", text: "一颗都不勾时请取消，而不是导出一个空的资源面。", kind: "error" });
        return;
    }
    bundleResourceSelection = next;
    closeBundleResourcePicker();
}

// ---- 会话选择窗口（导出侧）-------------------------------------------------
// 默认一颗不勾；勾选变化时实时统计这一面会让包变大多少。会话工作目录按会话单独勾选，
// 不进基础体积那一列。
let bundleSessionSelection = [];
let bundleSessionWorkspaces = [];
let bundleSessionPickerItemsCache = [];

function bundleSessionPickerItems() {
    return (Array.isArray(bundleSessionPickerItemsCache) ? bundleSessionPickerItemsCache : []).map((item) => {
        const key = String(item?.session_key || "").trim();
        return {
            key,
            title: String(item?.title || "").trim(),
            family: String(item?.family || "").trim(),
            bridgeId: key.startsWith("ext:") ? String(key.split(":")[1] || "").trim() : "",
            hasTranscript: !!item?.has_transcript,
            hasRegistry: !!item?.has_registry,
            domainKey: String(item?.domain_key || "").trim(),
            files: Number(item?.files || 0),
            bytes: Number(item?.bytes || 0),
            workspaceFiles: Number(item?.workspace_files || 0),
            workspaceBytes: Number(item?.workspace_bytes || 0),
        };
    }).filter((item) => item.key);
}

function bundleSessionGroups() {
    const groups = new Map();
    bundleSessionPickerItems().forEach((item) => {
        const label = item.family === "channel"
            ? `渠道 · ${item.bridgeId || "未知桥"}`
            : "本地会话";
        if (!groups.has(label)) groups.set(label, []);
        groups.get(label).push(item);
    });
    return [...groups.entries()].sort((left, right) => {
        const rank = (label) => (label.startsWith("渠道") ? 0 : 1);
        return rank(left[0]) - rank(right[0]) || left[0].localeCompare(right[0]);
    });
}

function bundleSessionSelectionBytes() {
    const byKey = new Map(bundleSessionPickerItems().map((item) => [item.key, item]));
    return bundleSessionSelection.reduce((total, key) => {
        const item = byKey.get(key);
        if (!item) return total;
        const workspace = bundleSessionWorkspaces.includes(key) ? item.workspaceBytes : 0;
        return total + item.bytes + workspace;
    }, 0);
}

function syncBundleSessionCount() {
    if (!U.configBundleExportSessionsCount) return;
    const count = bundleSessionSelection.length;
    U.configBundleExportSessionsCount.textContent = count
        ? `已选 ${count} 个 · +${formatFileSize(bundleSessionSelectionBytes()) || "0 B"}`
        : "";
}

function syncBundleSessionPickerSummary() {
    if (U.bundleSessionPickerCount) {
        const bytes = formatFileSize(bundleSessionSelectionBytes()) || "0 B";
        const workspaceNote = bundleSessionWorkspaces.length ? `（含 ${bundleSessionWorkspaces.length} 个工作目录）` : "";
        U.bundleSessionPickerCount.textContent = `已选 ${bundleSessionSelection.length} 个会话 · 增加 ${bytes}${workspaceNote}`;
    }
    if (U.bundleSessionPickerConfirm) U.bundleSessionPickerConfirm.disabled = false;
}

function renderBundleSessionPicker() {
    if (!U.bundleSessionPickerList) return;
    const selected = new Set(bundleSessionSelection);
    const workspaces = new Set(bundleSessionWorkspaces);
    U.bundleSessionPickerList.innerHTML = bundleSessionGroups().map(([label, items]) => `
        <div class="bundle-session-group">
            <div class="bundle-session-group-title">${esc(label)}</div>
            ${items.map((item) => `
            <div class="bundle-session-row">
                <label class="ui-checkbox-row">
                    <input class="ui-checkbox-input" type="checkbox" data-bundle-session-key="${esc(item.key)}"${selected.has(item.key) ? " checked" : ""}>
                    <span class="ui-checkbox-box" aria-hidden="true"></span>
                </label>
                <div class="bundle-session-row-main">
                    <span class="bundle-session-row-name" title="${esc(item.title || item.key)}">${esc(item.title || item.key)}</span>
                    <span class="bundle-session-row-key" title="${esc(item.key)}">${esc(item.key)}${item.hasTranscript ? "" : " · 无历史"}</span>
                </div>
                <span class="bundle-session-row-kind">${esc(item.family === "channel" ? "渠道" : "本地")}</span>
                <span class="bundle-session-row-bytes">${esc(formatFileSize(item.bytes) || "0 B")}</span>
                <label class="ui-checkbox-row bundle-session-row-workspace">
                    <span class="bundle-session-row-workspace-bytes">${item.workspaceFiles ? `+${esc(formatFileSize(item.workspaceBytes) || "0 B")}` : "无"}</span>
                    <input class="ui-checkbox-input" type="checkbox" data-bundle-session-workspace="${esc(item.key)}"${workspaces.has(item.key) ? " checked" : ""}${item.workspaceFiles ? "" : " disabled"}>
                    <span class="ui-checkbox-box" aria-hidden="true"></span>
                </label>
            </div>`).join("")}
        </div>`).join("");
    syncBundleSessionPickerSummary();
}

function readBundleSessionPickerDom() {
    const keys = [];
    const workspaces = [];
    U.bundleSessionPickerList?.querySelectorAll("input[data-bundle-session-key]").forEach((input) => {
        if (!input.checked) return;
        const key = String(input.dataset.bundleSessionKey || "").trim();
        if (key && !keys.includes(key)) keys.push(key);
    });
    U.bundleSessionPickerList?.querySelectorAll("input[data-bundle-session-workspace]").forEach((input) => {
        if (!input.checked) return;
        const key = String(input.dataset.bundleSessionWorkspace || "").trim();
        // 会话没勾上的工作目录不算数：它跟着那个会话走。
        if (key && keys.includes(key) && !workspaces.includes(key)) workspaces.push(key);
    });
    return { keys, workspaces };
}

function setAllBundleSessions(checked) {
    bundleSessionSelection = checked ? bundleSessionPickerItems().map((item) => item.key) : [];
    if (!checked) bundleSessionWorkspaces = [];
    renderBundleSessionPicker();
}

function invertBundleSessions() {
    const current = readBundleSessionPickerDom();
    const selected = new Set(current.keys);
    bundleSessionSelection = bundleSessionPickerItems().map((item) => item.key).filter((key) => !selected.has(key));
    bundleSessionWorkspaces = current.workspaces.filter((key) => bundleSessionSelection.includes(key));
    renderBundleSessionPicker();
}

function isBundleSessionPickerOpen() {
    return !!U.bundleSessionPickerBackdrop && !U.bundleSessionPickerBackdrop.hidden;
}

function closeBundleSessionPicker({ revert = false } = {}) {
    if (!U.bundleSessionPickerBackdrop) return;
    U.bundleSessionPickerBackdrop.hidden = true;
    U.bundleSessionPickerBackdrop.classList.remove("is-open");
    if (revert && U.configBundleExportSessions) U.configBundleExportSessions.checked = false;
    syncBundleSessionCount();
}

async function openBundleSessionPicker() {
    if (!U.bundleSessionPickerBackdrop) {
        if (U.configBundleExportSessions) U.configBundleExportSessions.checked = false;
        return;
    }
    U.bundleSessionPickerBackdrop.hidden = false;
    U.bundleSessionPickerBackdrop.classList.add("is-open");
    if (U.bundleSessionPickerStatus) {
        U.bundleSessionPickerStatus.hidden = false;
        U.bundleSessionPickerStatus.textContent = "正在读取会话清单与体积…";
    }
    if (U.bundleSessionPickerConfirm) U.bundleSessionPickerConfirm.disabled = true;
    if (U.bundleSessionPickerList) U.bundleSessionPickerList.innerHTML = "";
    window.requestAnimationFrame(() => U.bundleSessionPickerDialog?.focus?.());
    try {
        const items = await ApiClient.getConfigBundleSessions();
        if (!isBundleSessionPickerOpen()) return;
        bundleSessionPickerItemsCache = Array.isArray(items) ? items : [];
        if (U.bundleSessionPickerStatus) U.bundleSessionPickerStatus.hidden = true;
        renderBundleSessionPicker();
    } catch (error) {
        closeBundleSessionPicker({ revert: true });
        showToast({ title: "读取会话失败", text: projectSettingsErrorText(error), kind: "error" });
    }
}

function confirmBundleSessionPicker() {
    const next = readBundleSessionPickerDom();
    if (!next.keys.length) {
        showToast({ title: "请至少勾选一个会话", text: "一颗都不勾时请取消，而不是导出一个空的会话面。", kind: "error" });
        return;
    }
    bundleSessionSelection = next.keys;
    bundleSessionWorkspaces = next.workspaces;
    closeBundleSessionPicker();
}

function confirmConfigBundleStickerExport() {
    if (!U.configBundleExportStickers?.checked) return;
    openConfirm({
        title: "表情包会大幅增加导出时间",
        text: "整套表情图片都会打进包里：导出通常要几分钟，包体也会一起变大。仍要包含表情包吗？",
        confirmLabel: "包含表情包",
        confirmKind: "warn",
        returnFocus: U.configBundleExportStickers,
        onConfirm: () => {},
        // 只有"未确认"才会走 onClose：取消后回退勾选，避免下一次导出悄悄带上大包。
        onClose: () => {
            if (U.configBundleExportStickers) U.configBundleExportStickers.checked = false;
        },
    });
}

function confirmConfigBundleOutputExport() {
    if (!U.configBundleExportOutput?.checked) return;
    openConfirm({
        title: "产出会大幅增加导出时间",
        text: "整个 output 文件夹都会打进包里：导出与导入都会明显变慢，包体也会一起变大。仍要包含产出吗？",
        confirmLabel: "包含产出",
        confirmKind: "warn",
        returnFocus: U.configBundleExportOutput,
        onConfirm: () => {},
        onClose: () => {
            if (U.configBundleExportOutput) U.configBundleExportOutput.checked = false;
        },
    });
}

async function submitConfigBundleExport() {
    const useProject = usesProjectBundlePassword();
    const scopes = configBundleExportScopes();
    const scopeLabels = bundleScopeLabels(scopes);
    if (!scopeLabels) {
        showToast({ title: "请先勾选要导出的范围", kind: "error" });
        return;
    }
    if (scopes.includeResources && bundleResourceSelectionCount() === 0) {
        showToast({ title: "请先选择要导出的技能与工具", kind: "error" });
        return;
    }
    if (scopes.includeSessions && bundleSessionSelection.length === 0) {
        showToast({ title: "请先选择要导出的会话", kind: "error" });
        return;
    }
    const password = useProject ? "" : String(U.configBundleExportPassword?.value || "");
    const passwordConfirm = String(U.configBundleExportConfirm?.value || "");
    if (!useProject) {
        if (!password) {
            showToast({ title: "请输入导出口令", kind: "error" });
            return;
        }
        if (password !== passwordConfirm) {
            showToast({ title: "两次输入的口令不一致", kind: "error" });
            return;
        }
    }
    const run = () => runConfigBundleExport({ useProject, scopes, scopeLabels, password });
    // 配置与表情包同选：这两面正被运行中的任务/会话改写时最容易被读到半截状态。
    if (scopes.includeConfig && scopes.includeStickers) {
        openConfirm({
            title: "建议先暂停正在进行的任务和会话",
            text: "导出会逐个读取配置与表情包文件；有任务或会话在跑时文件可能正在变化，读取失败的文件会被跳过。建议等它们结束后再导出。",
            confirmLabel: "仍要导出",
            confirmKind: "warn",
            returnFocus: U.configBundleExport,
            onConfirm: async () => {
                await run();
            },
            onClose: () => {},
        });
        return;
    }
    await run();
}

async function runConfigBundleExport({ useProject, scopes, scopeLabels, password }) {
    setConfigBundleBusy(true);
    const heavyNotes = [
        scopes.includeStickers ? "表情包较大" : "",
        scopes.includeOutput ? "产出面较大" : "",
    ].filter(Boolean).join("、");
    startConfigBundleProgress(
        "正在导出配置包",
        heavyNotes ? `${scopeLabels}（${heavyNotes}）` : scopeLabels,
        { onCancel: () => requestBundleJobCancel("导出配置包") },
    );
    try {
        const item = await ApiClient.exportConfigBundle({
            password,
            useProjectPassword: useProject,
            includeConfig: scopes.includeConfig,
            includeMemory: scopes.includeMemory,
            includePersona: scopes.includePersona,
            includeStickers: scopes.includeStickers,
            includeResources: scopes.includeResources,
            includeOutput: scopes.includeOutput,
            includeSessions: scopes.includeSessions,
            resourceSelection: scopes.includeResources ? bundleResourceSelection : null,
            sessionSelection: scopes.includeSessions ? bundleSessionSelection : null,
            sessionWorkspaces: scopes.includeSessions ? bundleSessionWorkspaces : null,
        });
        downloadConfigBundleFile(item?.filename);
        void loadRecentConfigBundles();
        clearConfigBundleInputs();
        markBundleResultSeen(item?.finished_at);
        const counts = `共 ${item?.entry_count || 0} 个文件${bundleScopeSummary(item)}`;
        const skipped = Number(item?.skipped_entry_count || 0);
        const skippedNote = skipped > 0 ? `已跳过 ${skipped} 个无法读取的文件（导出期间文件在变化）。` : "";
        showToast({
            title: "配置包已生成",
            text: useProject
                ? `${counts}。${skippedNote}下载已发起，取消保存则不会落盘；导入时输项目解锁密码。`
                : `${counts}。${skippedNote}下载已发起，取消保存则不会落盘；口令不会随文件另存，丢了无法导入。`,
            kind: "success",
        });
    } catch (error) {
        void markLatestBundleResultSeen();
        if (String(error?.message || "") === "bundle_cancelled") {
            showToast({ title: "已取消导出", kind: "info" });
        } else {
            showToast({ title: "导出失败", text: projectSettingsErrorText(error), kind: "error" });
        }
    } finally {
        stopConfigBundleProgress();
        setConfigBundleBusy(false);
    }
}

function applyConfigBundleImportResult(item) {
    markBundleResultSeen(item?.finished_at);
    closeConfigBundleDialog();
    closeProjectSettingsDialog();
    const counts = `已还原 ${item?.entry_count || 0} 个文件${bundleScopeSummary(item)}`;
    const skippedExisting = Array.isArray(item?.resource_skipped_existing) ? item.resource_skipped_existing : [];
    const sameNameNote = skippedExisting.length
        ? `已跳过 ${skippedExisting.length} 个同名技能/工具（保持本机版本）。`
        : "";
    if (item?.restarting) {
        watchProjectRestart("配置包已导入", `${counts}，${sameNameNote}正在重启项目`);
        return;
    }
    const source = String(item?.source_app_version || "");
    const local = String(item?.local_app_version || "");
    const versionNote = source && local && source !== local ? `包来自 ${source}，本机 ${local}。` : "";
    showToast({
        title: "配置包已导入",
        text: `${versionNote}${counts}，${item?.password_kept ? "解锁口令保持不变" : "解锁口令改成包口令"}；${sameNameNote}重启后 worker 才用新配置。`,
        kind: "success",
    });
    window.setTimeout(() => window.location.reload(), 1500);
}

// ---- 导入预览：先解密（解锁包），列出技能/工具逐项勾选，再进入口令确认 ----
let bundleImportPreviewState = null;
let bundleImportPreviewSelection = { skills: [], tools: [] };

function bundleImportInventory(preview) {
    const resources = preview?.resources && typeof preview.resources === "object" ? preview.resources : {};
    return {
        skills: Array.isArray(resources.skills) ? resources.skills : [],
        tools: Array.isArray(resources.tools) ? resources.tools : [],
    };
}

function bundleImportPreviewItems(kind) {
    const inventory = bundleImportInventory(bundleImportPreviewState?.preview);
    return inventory[kind]
        .map((item) => ({ id: String(item?.id || "").trim(), files: Number(item?.files || 0) }))
        .filter((item) => item.id);
}

function bundleImportPreviewSelectionCount() {
    return bundleImportPreviewSelection.skills.length + bundleImportPreviewSelection.tools.length;
}

function renderBundleImportPreview() {
    const state = bundleImportPreviewState;
    if (!state) return;
    if (U.bundleImportPreviewSummary) {
        const preview = state.preview || {};
        const counts = `共 ${Number(preview.entry_count || 0)} 个文件${bundleScopeSummary(preview)}`;
        U.bundleImportPreviewSummary.textContent = `${counts}。同名技能/工具会自动跳过，不覆盖本机版本。`;
    }
    const selected = {
        skills: new Set(bundleImportPreviewSelection.skills),
        tools: new Set(bundleImportPreviewSelection.tools),
    };
    let total = 0;
    [["skills", U.bundleImportPreviewSkills], ["tools", U.bundleImportPreviewTools]].forEach(([kind, container]) => {
        if (!container) return;
        const items = bundleImportPreviewItems(kind);
        total += items.length;
        container.innerHTML = items.map((item) => `
            <label class="ui-checkbox-row bundle-resource-picker-item">
                <input class="ui-checkbox-input" type="checkbox" data-bundle-import-resource-kind="${kind}"
                    value="${esc(item.id)}"${selected[kind].has(item.id) ? " checked" : ""}>
                <span class="ui-checkbox-box" aria-hidden="true"></span>
                <span class="bundle-resource-picker-item-name">${esc(item.id)}</span>
                <span class="bundle-resource-picker-item-id">${item.files} 个文件</span>
            </label>`).join("");
    });
    if (U.bundleImportPreviewCount) {
        U.bundleImportPreviewCount.textContent = `已选 ${bundleImportPreviewSelectionCount()} / ${total} 项`;
    }
}

function readBundleImportPreviewDom() {
    const next = { skills: [], tools: [] };
    [U.bundleImportPreviewSkills, U.bundleImportPreviewTools].forEach((container) => {
        container?.querySelectorAll("input[data-bundle-import-resource-kind]").forEach((input) => {
            if (!input.checked) return;
            const kind = input.dataset.bundleImportResourceKind === "tools" ? "tools" : "skills";
            const id = String(input.value || "").trim();
            if (id && !next[kind].includes(id)) next[kind].push(id);
        });
    });
    return next;
}

function setAllBundleImportResources(checked) {
    bundleImportPreviewSelection = checked
        ? {
            skills: bundleImportPreviewItems("skills").map((item) => item.id),
            tools: bundleImportPreviewItems("tools").map((item) => item.id),
        }
        : { skills: [], tools: [] };
    renderBundleImportPreview();
}

function invertBundleImportResources() {
    const current = readBundleImportPreviewDom();
    const selected = { skills: new Set(current.skills), tools: new Set(current.tools) };
    bundleImportPreviewSelection = {
        skills: bundleImportPreviewItems("skills").map((item) => item.id).filter((id) => !selected.skills.has(id)),
        tools: bundleImportPreviewItems("tools").map((item) => item.id).filter((id) => !selected.tools.has(id)),
    };
    renderBundleImportPreview();
}

function isBundleImportPreviewOpen() {
    return !!U.bundleImportPreviewBackdrop && !U.bundleImportPreviewBackdrop.hidden;
}

function closeBundleImportPreviewDialog({ reset = true } = {}) {
    if (!U.bundleImportPreviewBackdrop) return;
    U.bundleImportPreviewBackdrop.hidden = true;
    U.bundleImportPreviewBackdrop.classList.remove("is-open");
    if (reset) {
        bundleImportPreviewState = null;
        bundleImportPreviewSelection = { skills: [], tools: [] };
    }
}

function openBundleImportPreviewDialog(state) {
    if (!U.bundleImportPreviewBackdrop) {
        // 没有预览层就退回直接导入（旧结构），不让功能整条不可用。
        void openConfigBundleImportConfirm({ ...state, resourceSelection: null });
        return;
    }
    bundleImportPreviewState = state;
    const inventory = bundleImportInventory(state.preview);
    bundleImportPreviewSelection = {
        skills: inventory.skills.map((item) => String(item?.id || "").trim()).filter(Boolean),
        tools: inventory.tools.map((item) => String(item?.id || "").trim()).filter(Boolean),
    };
    U.bundleImportPreviewBackdrop.hidden = false;
    U.bundleImportPreviewBackdrop.classList.add("is-open");
    const hasResources = bundleImportPreviewSelectionCount() > 0;
    if (U.bundleImportPreviewResources) U.bundleImportPreviewResources.hidden = !hasResources;
    renderBundleImportPreview();
    window.requestAnimationFrame(() => U.bundleImportPreviewDialog?.focus?.());
}

function continueBundleImportFromPreview() {
    const state = bundleImportPreviewState;
    if (!state) return;
    const hasResources = bundleImportPreviewItems("skills").length + bundleImportPreviewItems("tools").length > 0;
    let selection = null;
    if (hasResources) {
        const next = readBundleImportPreviewDom();
        if (!next.skills.length && !next.tools.length) {
            showToast({ title: "请至少勾选一项", text: "一项都不导入时请直接取消。", kind: "error" });
            return;
        }
        selection = next;
    }
    closeBundleImportPreviewDialog({ reset: false });
    const { file, password, scopes, scopeLabels } = state;
    void openConfigBundleImportConfirm({
        file,
        password,
        scopes,
        scopeLabels,
        resourceSelection: selection,
    });
}

async function openConfigBundleImportConfirm({ file, password, scopes, scopeLabels, resourceSelection }) {
    // 锁定态读不到在跑的工作，按"没有"处理：新机器上本来就没有。
    const snapshot = await ApiClient.getBootstrapExitCheck().catch(() => null);
    const hasRunning = !!snapshot?.has_running_work;
    const summary = String(snapshot?.summary_text || "").trim();
    const replaced = bundleScopeLabels({
        ...scopes, includeSessions: false, includeMemory: false, includeResources: false,
    });
    const details = [
        replaced ? `导入会整体替换当前${replaced}。` : "",
        scopes.includeResources ? "同名技能与工具保留本机版本。" : "",
        scopes.includeSessions ? "会话按会话键合并，恢复所选会话与任务共用的私有记忆。" : "",
        scopes.includeMemory
            ? "导入会整体替换当前记忆中与包内同域的记忆库，其他域保持不变。"
            : scopes.includeSessions ? "同域的私有记忆库会被覆盖。" : "",
        scopes.includeMemory || scopes.includeSessions
            ? "包中对应会话的隔离设置会生效，可能改变会话及其任务的全局记忆读写权限。"
            : "",
        scopes.includeStickers ? "表情包会显著增加导入时间。" : "",
        scopes.includeOutput ? "产出面会显著增加导入时间。" : "",
        hasRunning ? `检测到${summary}。需要先暂停它们。` : "",
        "输入当前项目解锁口令，导入后仍用它解锁。导入完成后项目会自动重启。",
    ].filter(Boolean).join("");
    openConfirm({
        title: "确认导入配置包？",
        text: details,
        confirmLabel: "导入配置包",
        confirmKind: "danger",
        // 口令错误等失败必须留在窗里：内联报错保住已填内容，窗口不关。
        inlineErrors: true,
        // 本机口令是这台机器自己的秘密，包不带着它走：先验一遍证明来的人知道，
        // 再把包里的新主密钥重裹到这把口令下——导入因此不再改项目口令。
        // 只导记忆时这一步同样要验：往这台机写知识必须由知道本机口令的人发起。
        input: {
            label: "当前项目解锁口令",
            placeholder: "导入后继续用它解锁",
            required: true,
        },
        checkbox: hasRunning ? {
            checked: false,
            label: "暂停正在进行的所有对话和任务",
            hint: summary,
        } : null,
        returnFocus: U.projectSettings,
        onConfirm: async ({ checked, value }) => {
            if (hasRunning && !checked) {
                throw new Error("请先勾选“暂停正在进行的所有对话和任务”。");
            }
            const currentPassword = String(value || "").trim();
            if (!currentPassword) {
                throw new Error("请输入当前项目解锁口令。");
            }
            startConfigBundleProgress(
                "正在导入配置包",
                scopes.includeStickers || scopes.includeOutput ? `${scopeLabels}（包体较大）` : scopeLabels,
                { onCancel: () => requestBundleJobCancel("导入配置包") },
            );
            let item = null;
            try {
                try {
                    item = await ApiClient.importConfigBundle(file, password, {
                        confirmRunningWork: !!checked,
                        currentPassword,
                        includeConfig: scopes.includeConfig,
                        includeMemory: scopes.includeMemory,
                        includePersona: scopes.includePersona,
                        includeStickers: scopes.includeStickers,
                        includeResources: scopes.includeResources,
                        includeOutput: scopes.includeOutput,
                        includeSessions: scopes.includeSessions,
                        resourceSelection: scopes.includeResources ? resourceSelection : null,
                    });
                } catch (error) {
                    void markLatestBundleResultSeen();
                    if (String(error?.message || "") === "bundle_cancelled") {
                        showToast({ title: "已取消导入", kind: "info" });
                        return;
                    }
                    throw error;
                }
            } finally {
                stopConfigBundleProgress();
            }
            applyConfigBundleImportResult(item);
        },
    });
}

async function submitConfigBundleImport() {
    const file = U.configBundleImportFile?.files?.[0];
    const password = String(U.configBundleImportPassword?.value || "");
    const scopes = configBundleImportScopes();
    const scopeLabels = bundleScopeLabels(scopes);
    if (!file) {
        showToast({ title: "请选择配置包文件", kind: "error" });
        return;
    }
    if (!scopeLabels) {
        showToast({ title: "请先勾选要导入的范围", kind: "error" });
        return;
    }
    if (!password) {
        showToast({ title: "请输入包口令", kind: "error" });
        return;
    }
    // 先解密预览：包口令错就停在这里——窗口、文件与已填内容原样保留，可改口令重试。
    setConfigBundleBusy(true);
    showToast({ title: "正在解锁配置包", text: "解密后可选择要导入的技能与工具。", kind: "info", persistent: true, spin: true });
    let preview = null;
    try {
        preview = await ApiClient.previewConfigBundle(file, password);
    } catch (error) {
        showToast({ title: "配置包解锁失败", text: projectSettingsErrorText(error), kind: "error" });
        return;
    } finally {
        setConfigBundleBusy(false);
    }
    closeToast();
    const state = { file, password, scopes, scopeLabels, preview };
    const inventory = bundleImportInventory(preview);
    if (scopes.includeResources && (inventory.skills.length || inventory.tools.length)) {
        openBundleImportPreviewDialog(state);
        return;
    }
    await openConfigBundleImportConfirm({ ...state, resourceSelection: null });
}

const GROUP_REF_PREFIX = "group:";
// 新建组弹窗里的默认值；配置侧不填时后端按 1 处理。上限刻意不设。
const GROUP_DEFAULT_MAX_RETRY_ROUNDS = 3;
// 与后端 LOAD_BALANCE_ROUTE_SCOPES 同步：四条车道都能引用组（按当时上游健康动态选成员）。
const LOAD_BALANCE_ROUTE_SCOPES = ["ceo", "execution", "inspection", "memory"];

const groupRefToken = (key) => `${GROUP_REF_PREFIX}${String(key || "").trim()}`;
const isGroupRef = (ref) => String(ref || "").startsWith(GROUP_REF_PREFIX);
const groupKeyFromRef = (ref) => String(ref || "").slice(GROUP_REF_PREFIX.length).trim();

// 链 → 后端 route_entries：`group:x` 记号翻译成组引用，其余是 direct model。
// 压缩尺子按"这一跳可能被达到的成员里最小那颗窗口"取（`chat_backend._hop_context_window_tokens`），
// 所以组里加一颗小窗口模型会压低整组的压缩目标。配置面必须把这颗成员点出来，否则这层
// 连带影响只有出事那天才看得见。
// 组弹窗里那一行「组内最大上下文对齐」：整组能用的上限是对齐后的那颗最小窗口。卡片（链上
// 组卡、组列卡）不显示这行——位置留给成员与链状态，窗口口径只在正改成员的那一刻要看。
// 链上「一跳是一个组」的那张卡。模型页的角色链由 org_graph_llm.js 渲染（它覆盖了
// window.renderModelRoleEditors），所以这张卡由两边共用，不要再各写一份。
// 组的增删改只走这一个弹窗：链与列表负责展示、拖入和打开配置，不再就地编辑。
// 只同步计数与错误行：整块重绘会把输入框光标和复选框焦点踢掉。
// ---- 上下文信息更新时间（空闲刷新边界）---------------------------------------
// 提交整份组集合，而不是只提交被链引用的那份：配置侧是按 scope 整份替换
// `models.loadBalanceGroups` 的，交子集会把没在这条链上用到的组（包括刚建好还没拖进链的）
// 一起删掉。成员为空的组不提交——后端会拒，而它也没被任何链引用。
function resetCeoComposerState({ clearDraft = false, sessionId = activeSessionId() } = {}) {
    S.ceoUploads = [];
    S.ceoUploadBusy = false;
    if (U.ceoInput) U.ceoInput.value = "";
    if (U.ceoFileInput) U.ceoFileInput.value = "";
    if (clearDraft) clearCeoComposerDraft(sessionId);
    renderPendingCeoUploads();
    renderQueuedCeoFollowUps(sessionId);
    syncCeoInputHeight();
}

function resetCeoComposerForSessionChange(previousSessionId, nextSessionId) {
    const previousId = String(previousSessionId || "").trim();
    const nextId = String(nextSessionId || "").trim();
    // 会话没换就不是"换会话"：`ceo.sessions.patch` / `ceo.sessions.snapshot` 在回合运行中
    // 会随每一帧状态反复到达（同一 session_id），这里若无条件当切换处理，操作者刚点开的
    // 模型与上下文面板会在下一次补丁时被关掉、面板里未保存的模型链草稿也一起丢掉。
    // 真正切换会话时两个 id 必然不同，仍走下面的关闭 + 重读。
    if (previousId && previousId === nextId) return false;
    closeCeoModelModePanel();
    resetCeoModelSelection(nextId);
    // 新会话的读数先按上次记的那份画出来：真读数要等一发 2–4 秒的预检，
    // 空着会被读成"上下文为空 / 还没准备好"。
    restoreCeoComposerUsageForSession(nextId);
    void refreshCeoModelSelection(nextId);
    void refreshCeoSessionLinkSummary(nextId);
    return switchCeoComposerDraft(previousId, nextId);
}

function closeCeoWs() {
    S.ceoWsToken += 1;
    const socket = S.ceoWs;
    S.ceoWs = null;
    settleCeoWsOpenWaiters(false);
    if (!socket) return;
    socket.onclose = null;
    socket.close();
}

// ---- 会话卡片拖动排序（照 CEO 模型链那一套：容器代理 + 垂直中点位次）------
// 落点计算与拖动状态机在 ceo/sessions-panel.js（本地重排、置顶归属、渠道组内重排共用一套）。

// ---- 草稿会话：冷启动与「新建」都停在"还没有会话"的空态 ----
// 左栏不落行、右栏画概览；发出第一条内容时才建真会话并把这条消息发出去。
const CEO_TAB_SESSION_STORAGE_KEY = "g3ku.ceo.tab-session.v1";

// 标签页内记住当前会话：刷新回到原会话；新开的页面没有这条记录，进草稿。
function rememberCeoTabSession(sessionId) {
    try {
        const id = String(sessionId || "").trim();
        if (id) window.sessionStorage.setItem(CEO_TAB_SESSION_STORAGE_KEY, id);
        else window.sessionStorage.removeItem(CEO_TAB_SESSION_STORAGE_KEY);
    } catch (e) {
        // 隐私模式写不进去：这一页按草稿处理，刷新后不会替用户恢复会话。
    }
}

function readRememberedCeoTabSession() {
    try {
        return String(window.sessionStorage.getItem(CEO_TAB_SESSION_STORAGE_KEY) || "").trim();
    } catch (e) {
        return "";
    }
}

function enterCeoDraftSession() {
    const previousActiveId = activeSessionId();
    closeCeoWs();
    S.ceoDraftSession = true;
    S.activeSessionId = "";
    S.activeSessionFamily = "local";
    ApiClient.setActiveSessionId("");
    rememberCeoTabSession("");
    hideCeoSessionLoadingToast(previousActiveId);
    resetCeoComposerForSessionChange(previousActiveId, "");
    resetCeoSessionState({ scrollToLatest: true });
    resetCeoFollowUpLiveState();
    void refreshCeoBackgroundJobs("");
    renderCeoSessions();
    syncCeoComposerReadonlyState();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    if (typeof syncCeoOverview === "function") syncCeoOverview({ sessionId: "", empty: true });
}

async function bootCeoSessions() {
    const payload = await ApiClient.listCeoSessions();
    const remembered = readRememberedCeoTabSession();
    const known = [
        ...(Array.isArray(payload?.items) ? payload.items : []),
        ...flattenChannelGroups(normalizeCeoChannelGroups(Array.isArray(payload?.channel_groups) ? payload.channel_groups : [])),
    ];
    const restoreId = remembered && known.some((item) => String(item?.session_id || "").trim() === remembered)
        ? remembered
        : "";
    applyCeoSessionsPayload(payload, { preferLocalActive: false, draft: !restoreId });
    if (restoreId) {
        initCeoWs();
        void refreshCeoBackgroundJobs(restoreId);
        return;
    }
    enterCeoDraftSession();
}

// 发送、附件和主动开启隔离共用。开启隔离时把尚未发送的草稿带到新会话。
async function materializeCeoDraftSession(options = {}) {
    const payload = await ApiClient.createCeoSession(options);
    const draftId = options.isolate_memory ? activeSessionId() : "";
    if (draftId && payload.active_session_id) {
        setCeoComposerDraft(payload.active_session_id, captureCeoComposerDraftFromUi());
    }
    const nextActiveId = applyCeoSessionsPayload(payload, { preferLocalActive: false });
    if (draftId && draftId !== nextActiveId) clearCeoComposerDraft(draftId);
    if (!nextActiveId) throw new Error("新建会话没有返回会话号");
    S.ceoDraftSession = false;
    setCeoSessionTab(S.activeSessionFamily, { pin: true });
    closeCeoWs();
    resetCeoSessionState({ scrollToLatest: true });
    initCeoWs();
    return nextActiveId;
}

async function sendCeoDraftMessage({ text = "", uploads = [] } = {}) {
    S.ceoSessionBusy = true;
    // 先清输入框（调用方按"清空即已发出"判成功，例如语音自动发送）；失败时把原文放回去。
    U.ceoInput.value = "";
    S.ceoUploads = [];
    syncCeoInputHeight();
    renderPendingCeoUploads();
    renderCeoSessions();
    syncCeoPrimaryButton();
    try {
        await materializeCeoDraftSession();
        await whenCeoWsOpen(10000);
        // 握手快照会整页重建一次，而新会话的转录里还没有这条消息：先等完整快照落地再发，
        // 否则刚画的乐观气泡会被那一帧抹掉（同编辑重发那条道的时序）。
        await whenCeoWsSnapshot(10000);
        sendImmediateCeoMessage({ text, uploads, scrollMode: "bottom" });
        clearCeoComposerDraft(activeSessionId());
        renderQueuedCeoFollowUps(activeSessionId());
    } catch (e) {
        U.ceoInput.value = text;
        S.ceoUploads = normalizeUploadList(uploads);
        syncCeoInputHeight();
        renderPendingCeoUploads();
        showToast({ title: "发送失败", text: String(e?.message || e || "新建会话失败"), kind: "error" });
    } finally {
        S.ceoSessionBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
    }
}

function applyCeoSessionsPayload(payload = {}, { preferLocalActive = true, draft = false } = {}) {
    const localSessions = sortCeoSessionsByTime(Array.isArray(payload?.items) ? payload.items : []);
    const channelGroups = normalizeCeoChannelGroups(Array.isArray(payload?.channel_groups) ? payload.channel_groups : []);
    const sessions = [...localSessions, ...flattenChannelGroups(channelGroups)];
    const previousActiveId = activeSessionId();
    const preferredActiveId = preferLocalActive ? previousActiveId : "";
    const preferredExists = !!preferredActiveId && sessions.some((item) => String(item?.session_id || "").trim() === preferredActiveId);
    const nextActiveId = draft
        ? ""
        : (preferredExists ? preferredActiveId : "")
            || String(payload?.active_session_id || "").trim()
            || String(sessions.find((item) => item?.is_active)?.session_id || "").trim()
            || activeSessionId();
    syncCeoSessionUnreadState(sessions, nextActiveId);
    S.ceoLocalSessions = localSessions;
    S.ceoChannelGroups = channelGroups;
    S.ceoSessions = sessions;
    S.activeSessionId = nextActiveId;
    // 切会话（含新建/Fork 的 active 变化）时浮标要按新会话重算：它的可见性来自
    // active 会话自己的快照条目。不重生一次，上一个会话的重试会留在新会话上方，
    // 直到新会话首帧快照写缓存才消失。后台刷新 active 不变时不重算。
    if (previousActiveId !== nextActiveId) syncCeoModelRetryToast();
    void refreshCeoSessionLinkSummary(nextActiveId);
    const activeItem = sessions.find((item) => String(item?.session_id || "").trim() === nextActiveId) || null;
    S.activeSessionFamily = String(payload?.active_session_family || activeItem?.session_family || "local").trim() || "local";
    // 快照到得比用户操作还勤：这里只能问"页签该不该跟随"，不许直接赋值。
    syncCeoSessionTabToActiveFamily();
    if (nextActiveId) ApiClient.setActiveSessionId(nextActiveId);
    rememberCeoTabSession(nextActiveId);
    resetCeoComposerForSessionChange(previousActiveId, nextActiveId);
    renderCeoSessions();
    if (nextActiveId) {
        const approvalSnapshotEntry = getCeoSessionSnapshotCache(nextActiveId);
        syncCeoApprovalFromSnapshotEntry(nextActiveId, approvalSnapshotEntry, {
            authoritative: true,
            refreshServer: false,
        });
        syncCeoComposerReadonlyState();
        syncCeoPrimaryButton();
    }
    if (S.view === "tasks" && previousActiveId !== nextActiveId) renderTasks();
    if (typeof refreshQqGroupHistoryStrip === "function") void refreshQqGroupHistoryStrip();
    return nextActiveId;
}

function applyCeoSessionPatch(payload = {}) {
    const item = payload?.item && typeof payload.item === "object" ? payload.item : null;
    if (!item) return;
    const sessionId = String(item.session_id || "").trim();
    if (!sessionId) return;
    const previousActiveId = activeSessionId();
    const channelLabel = String(payload?.channel_label || "").trim();
    if (isChannelSessionItem(item)) {
        const targetChannelId = deriveCeoChannelId(item);
        let found = false;
        S.ceoChannelGroups = normalizeCeoChannelGroups((S.ceoChannelGroups || []).map((group) => {
            const items = Array.isArray(group?.items) ? [...group.items] : [];
            const index = items.findIndex((entry) => String(entry?.session_id || "").trim() === sessionId);
            if (index >= 0) {
                items[index] = { ...items[index], ...item };
                found = true;
            } else if (String(group?.channel_id || "").trim() === targetChannelId && !found) {
                items.unshift(item);
                found = true;
            }
            // 渠道备注由后端按账号备注 / 桥接 token 备注解析；补丁带着它就顺手刷新组标题，
            // 备注改过之后不必等下一次完整快照。
            const label = String(group?.channel_id || "").trim() === targetChannelId && channelLabel
                ? channelLabel
                : group?.label;
            return { ...group, label, items };
        }));
        if (!found && targetChannelId) {
            S.ceoChannelGroups = normalizeCeoChannelGroups([
                ...(S.ceoChannelGroups || []),
                {
                    channel_id: targetChannelId,
                    label: channelLabel || displayChannelGroupLabel(targetChannelId),
                    items: [item],
                },
            ]);
        }
    } else {
        const next = [...(S.ceoLocalSessions || [])];
        const index = next.findIndex((entry) => String(entry?.session_id || "").trim() === sessionId);
        if (index >= 0) next[index] = { ...next[index], ...item };
        else next.unshift(item);
        S.ceoLocalSessions = sortCeoSessionsByTime(next);
    }
    rebuildCeoSessionIndex();
    // 多客户端不串台：patch 的 `active_session_id` 是服务端全局值，别的设备切会话
    // 也会带过来。本端 active 仍在列表里时一律以本地为准，只有本地没了才跟随服务端。
    const localActiveId = String(activeSessionId() || "").trim();
    const localActiveExists = !!localActiveId
        && (S.ceoSessions || []).some((entry) => String(entry?.session_id || "").trim() === localActiveId);
    // 草稿态不接服务端的全局 active：别的设备切会话不该把这一页从"新会话"拽走。
    const activeId = S.ceoDraftSession
        ? ""
        : (localActiveExists ? localActiveId : "")
            || String(payload?.active_session_id || "").trim()
            || localActiveId;
    syncCeoSessionUnreadState(S.ceoSessions, activeId);
    S.activeSessionId = activeId;
    const activeItem = activeSessionItem();
    S.activeSessionFamily = String(payload?.active_session_family || activeItem?.session_family || "local").trim() || "local";
    // 新消息补丁只改数据：A 在跑时它的每次更新都走这里，不能顺手把页签切回渠道。
    syncCeoSessionTabToActiveFamily();
    if (activeId) ApiClient.setActiveSessionId(activeId);
    resetCeoComposerForSessionChange(previousActiveId, activeId);
    // 普通运行态/预览补丁（active 未变）只替换命中那张卡；切会话、批量、拖拽、
    // 渠道分组时 renderCeoSessions 内部会回退整表重建。
    renderCeoSessions({ patchSessionId: activeId === previousActiveId ? sessionId : "" });
    if (activeId) {
        const approvalSnapshotEntry = getCeoSessionSnapshotCache(activeId);
        syncCeoApprovalFromSnapshotEntry(activeId, approvalSnapshotEntry, {
            authoritative: true,
            refreshServer: false,
        });
        syncCeoComposerReadonlyState();
        syncCeoPrimaryButton();
    }
}

function applyOptimisticCeoSessionSwitch(sessionId, session = null) {
    const targetId = String(sessionId || "").trim();
    const previousActiveId = activeSessionId();
    if (!targetId || targetId === previousActiveId) {
        return { previousActiveId, switched: false, renderedFromCache: false };
    }
    S.ceoDraftSession = false;
    hideCeoSessionLoadingToast(previousActiveId);
    closeCeoWs();
    S.activeSessionId = targetId;
    S.activeSessionFamily = String(
        session?.session_family
        || (isChannelSessionItem(session) || targetId.startsWith("china:") || targetId.startsWith("ext:") ? "channel" : "local")
    ).trim() || "local";
    // 用户亲手点了这张卡片：页签跟着它所在的栏走，并锁定归用户。
    S.ceoSessionTabPinnedByUser = true;
    S.ceoSessionTab = S.activeSessionFamily === "channel" ? "channel" : "local";
    ApiClient.setActiveSessionId(targetId);
    rememberCeoTabSession(targetId);
    resetCeoComposerForSessionChange(previousActiveId, targetId);
    resetCeoSessionState({ scrollToLatest: true });
    // 切会话会清掉 S.ceoTurnActive；候选条上次渲染用的活跃态也随之失效，
    // 切回来时由快照恢复那一跳重新判定并重画。
    resetCeoFollowUpLiveState();
    const renderedFromCache = renderCeoSessionSnapshotFromCache(targetId, { scrollToLatest: true });
    syncCeoFollowUpActionsForSession(targetId);
    if (!renderedFromCache) renderCeoSessionLoadingState(targetId, session);
    renderCeoSessions();
    syncCeoComposerReadonlyState();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    // 浮标跟着会话走：切走时上一个会话的重试不能继续挂在这张页面上。
    syncCeoModelRetryToast();
    if (typeof refreshQqGroupHistoryStrip === "function") void refreshQqGroupHistoryStrip();
    return { previousActiveId, switched: true, renderedFromCache };
}

async function refreshCeoSessions({ reconnect = false, background = false } = {}) {
    if (!background) {
        S.ceoSessionCatalogBusy = true;
        renderCeoSessions();
        syncCeoPrimaryButton();
    }
    try {
        const payload = await ApiClient.listCeoSessions();
        const nextActiveId = applyCeoSessionsPayload(payload, {
            preferLocalActive: background,
            draft: S.ceoDraftSession,
        });
        if (reconnect && nextActiveId) initCeoWs();
        return payload;
    } finally {
        if (!background) {
            S.ceoSessionCatalogBusy = false;
            renderCeoSessions();
            syncCeoPrimaryButton();
        }
    }
}

async function activateCeoSession(sessionId) {
    const targetId = String(sessionId || "").trim();
    if (!targetId || targetId === activeSessionId()) return;
    if (!canActivateCeoSessions()) {
        showToast({ title: "会话暂不可切换", text: "请先等待当前回合完成或暂停后再切换。", kind: "warn" });
        return;
    }
    const targetSession = S.ceoSessions.find((item) => String(item?.session_id || "") === targetId) || null;
    if (targetSession) markCeoSessionRead(targetId, { replySeq: sessionReplySeq(targetSession) });
    const switchToken = ++S.ceoSessionSwitchToken;
    S.ceoSessionBusy = true;
    const { previousActiveId, switched } = applyOptimisticCeoSessionSwitch(targetId, targetSession);
    if (!switched) {
        S.ceoSessionBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
        return;
    }
    initCeoWs();
    ceoBgJobsClose();
    void refreshCeoBackgroundJobs(targetId);
    try {
        const payload = await ApiClient.activateCeoSession(targetId);
        if (switchToken !== S.ceoSessionSwitchToken || activeSessionId() !== targetId) return;
        applyCeoSessionsPayload(payload, { preferLocalActive: true });
    } catch (e) {
        if (switchToken !== S.ceoSessionSwitchToken || activeSessionId() !== targetId) return;
        if (e?.status === 404 && previousActiveId && previousActiveId !== targetId) {
            showToast({ title: "切换失败", text: e.message || "Unknown error", kind: "error" });
            const previousSession = (S.ceoSessions || []).find((item) => String(item?.session_id || "").trim() === previousActiveId) || null;
            S.ceoSessionBusy = true;
            applyOptimisticCeoSessionSwitch(previousActiveId, previousSession);
            initCeoWs();
            return;
        }
        void refreshCeoSessions({ background: true });
    }
}

async function createNewCeoSession() {
    if (!canCreateCeoSessions()) {
        showToast({ title: "当前不可新建", text: "请先等待当前上传、暂停请求或会话切换操作完成后再新建会话。", kind: "warn" });
        return;
    }
    // 「新建」只回到草稿空态：会话要等第一条内容发出去才落行。
    enterCeoDraftSession();
}

async function renameCeoSession(sessionId) {
    const targetId = String(sessionId || "").trim();
    const current = (S.ceoSessions || []).find((item) => String(item?.session_id || "") === targetId);
    if (!targetId || !current || !U.renameSessionBackdrop || !U.renameSessionInput) return;
    if (!canMutateCeoSessions()) {
        showToast({ title: "当前不可重命名", text: "请先等待当前回合完成或暂停后再操作。", kind: "warn" });
        return;
    }
    // 渠道会话的卡片标题可能是「渠道 · 群号」这类派生串；输入框要用存下来的原始标题。
    U.renameSessionInput.value = String(current.rename_title ?? current.title ?? "");
    U.renameSessionBackdrop.hidden = false;
    U.renameSessionBackdrop.classList.add("is-open");
    U.renameSessionInput.focus();
    S.renameContext = { sessionId: targetId };
}

async function handleRenameAccept() {
    const sessionId = S.renameContext?.sessionId;
    const nextTitle = String(U.renameSessionInput?.value || "").trim();
    if (!sessionId || !nextTitle) {
        handleRenameCancel();
        return;
    }
    handleRenameCancel();
    S.ceoSessionCatalogBusy = true;
    renderCeoSessions();
    syncCeoPrimaryButton();
    showToast({ title: "正在重命名", text: "请稍候...", kind: "info", persistent: true });
    try {
        const payload = await ApiClient.renameCeoSession(sessionId, { title: nextTitle });
        applyCeoSessionsPayload(payload);
        // 记忆页的会话下拉读的是同一份标题；下次进入时重取，别停在旧名字。
        S.memoryScopesLoaded = false;
        showToast({ title: "成功", text: "会话已重命名", kind: "success" });
    } catch (e) {
        showToast({ title: "重命名失败", text: e.message || "Unknown error", kind: "error" });
    } finally {
        S.ceoSessionCatalogBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
    }
}

function handleRenameCancel() {
    if (U.renameSessionBackdrop) {
        U.renameSessionBackdrop.hidden = true;
        U.renameSessionBackdrop.classList.remove("is-open");
    }
    S.renameContext = null;
}

function formatSessionDeleteHint(payload = {}) {
    const related = payload?.related_tasks && typeof payload.related_tasks === "object" ? payload.related_tasks : {};
    const total = normalizeInt(related.total, 0);
    const deletable = normalizeInt(related.deletable, normalizeInt(related.terminal, 0));
    const inProgress = normalizeInt(related.in_progress, normalizeInt(related.unfinished, 0));
    if (total <= 0) return "当前会话没有关联任务记录。";
    if (deletable <= 0) return `共 ${total} 条任务记录，当前均为进行中，本次不会一并清理。`;
    if (inProgress <= 0) return `共 ${total} 条任务记录，可一并清理。`;
    return `共 ${total} 条任务记录，其中 ${deletable} 条可立即清理，${inProgress} 条进行中。进行中任务会保留。`;
}

function normalizeSessionDeleteTaskIds(items = []) {
    const seen = new Set();
    return (Array.isArray(items) ? items : [])
        .map((item) => String(item?.task_id || item || "").trim())
        .filter((taskId) => {
            if (!taskId || seen.has(taskId)) return false;
            seen.add(taskId);
            return true;
        });
}

function formatSessionDeleteTaskDetails(payload = {}) {
    const usage = payload?.usage && typeof payload.usage === "object" ? payload.usage : {};
    const completedIds = normalizeSessionDeleteTaskIds(usage.completed_tasks);
    const pausedIds = normalizeSessionDeleteTaskIds(usage.paused_tasks);
    const inProgressIds = normalizeSessionDeleteTaskIds(
        Array.isArray(usage.in_progress_tasks) ? usage.in_progress_tasks : usage.tasks
    );
    const lines = [];
    if (completedIds.length) {
        lines.push("已完成任务 ID：", ...completedIds);
    }
    if (pausedIds.length) {
        if (lines.length) lines.push("");
        lines.push("已暂停任务 ID：", ...pausedIds);
    }
    if (inProgressIds.length) {
        if (lines.length) lines.push("");
        lines.push("进行中任务 ID：", ...inProgressIds);
    }
    return lines.join("\n");
}

function shortSessionIdLabel(sessionId) {
    const raw = String(sessionId || "").trim();
    if (!raw) return "";
    const normalized = raw.replace(/^web:ceo-/, "");
    if (normalized.length <= 12) return normalized;
    return `${normalized.slice(0, 6)}...${normalized.slice(-4)}`;
}

async function performDeleteCeoSession(sessionId, { deleteTaskRecords = false, refreshTasks = true } = {}) {
    const targetId = String(sessionId || "").trim();
    if (!targetId) return false;
    const wasActive = targetId === activeSessionId();
    S.ceoSessionCatalogBusy = true;
    renderCeoSessions();
    syncCeoPrimaryButton();
    try {
        const payload = await ApiClient.deleteCeoSession(targetId, { delete_task_records: !!deleteTaskRecords });
        clearCeoSessionSnapshotCache(targetId);
        const nextActiveId = applyCeoSessionsPayload(payload);
        if (wasActive) {
            closeCeoWs();
            resetCeoSessionState({ scrollToLatest: true });
            if (nextActiveId) {
                S.ceoSessionBusy = true;
                initCeoWs();
            }
        }
        clearCeoComposerDraft(targetId);
        if (refreshTasks && S.view === "tasks") await loadTasks();
        clearCeoBulkSelection();
        if (payload?.identity_hidden) {
            showToast({ title: "已隐藏", text: "该渠道 token 还在，对方再次发消息时会话会回到列表。", kind: "success" });
        } else if (payload?.identity_forgotten) {
            showToast({ title: "已删除", text: "该渠道的 token 已不存在，外部身份一并注销。", kind: "success" });
        }
        return true;
    } catch (e) {
        showToast({ title: "删除失败", text: e.message || "Unknown error", kind: "error" });
        return false;
    } finally {
        S.ceoSessionCatalogBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
    }
}

const CEO_SESSION_LINK_SORT_KEY = "g3ku.ui.ceo.session-link-sort.v1";
const ceoSessionLinkState = {
    sessionId: "",
    linked: [],
    shortIds: {},
    saving: false,
    tab: "local",
    // 未保存草稿跨 tab/排序存活：DOM 只投影当前 tab，切走前把勾选合并回这份集合。
    draft: new Set(),
    sort: readStoredUiPreference(CEO_SESSION_LINK_SORT_KEY) === "created" ? "created" : "active",
};

function ceoSessionLinkCandidates() {
    const selfId = ceoSessionLinkState.sessionId;
    const all = Array.isArray(S.ceoSessions) ? S.ceoSessions : [];
    return all.filter((item) => {
        const id = String(item?.session_id || "").trim();
        return id && id !== selfId && !id.startsWith("internal:");
    });
}

function ceoSessionLinkTimestamp(item, mode) {
    const primary = mode === "created" ? item?.created_at : item?.updated_at;
    const fallback = mode === "created" ? item?.updated_at : item?.created_at;
    return String(primary || fallback || "").trim();
}

function sortCeoSessionLinkItems(items) {
    const mode = ceoSessionLinkState.sort;
    return [...items].sort((a, b) => {
        const byTime = ceoSessionLinkTimestamp(b, mode).localeCompare(ceoSessionLinkTimestamp(a, mode));
        if (byTime !== 0) return byTime;
        return String(a?.title || "").localeCompare(String(b?.title || ""))
            || String(a?.session_id || "").localeCompare(String(b?.session_id || ""));
    });
}

function syncCeoSessionLinkDraftFromDom() {
    const host = U.ceoSessionLinkList;
    if (!host?.querySelectorAll) return;
    host.querySelectorAll(".ceo-session-link-input").forEach((input) => {
        const id = String(input.getAttribute?.("data-link-session-id") || "").trim();
        if (!id) return;
        if (input.checked) ceoSessionLinkState.draft.add(id);
        else ceoSessionLinkState.draft.delete(id);
    });
}

function ceoSessionLinkRow(item, checked, tagLabel) {
    const id = String(item?.session_id || "");
    const title = String(item?.title || id);
    const shortId = String(ceoSessionLinkState.shortIds?.[id] || "").trim();
    return `
        <label class="ceo-risk-whitelist-item ceo-session-link-item">
            <input type="checkbox" class="ui-checkbox-input ceo-session-link-input"
                data-link-session-id="${esc(id)}" ${checked ? "checked" : ""}>
            <span class="ui-checkbox-box" aria-hidden="true"></span>
            <span class="ceo-risk-tool-name">${esc(title)}</span>
            ${shortId ? `<span class="meta-tag ceo-session-link-short-id" title="模型面会话短标识">${esc(shortId)}</span>` : ""}
            <span class="meta-tag">${esc(tagLabel)}</span>
        </label>
    `;
}

function renderCeoSessionLinkList() {
    const host = U.ceoSessionLinkList;
    if (!host) return;
    const channelTab = ceoSessionLinkState.tab === "channel";
    const items = sortCeoSessionLinkItems(
        ceoSessionLinkCandidates().filter((item) => isChannelSessionItem(item) === channelTab),
    );
    if (!items.length) {
        host.innerHTML = `<div class="empty-state">${channelTab ? "没有可关联的渠道会话。" : "没有可关联的本地会话。"}</div>`;
        return;
    }
    host.innerHTML = items.map((item) => ceoSessionLinkRow(
        item,
        ceoSessionLinkState.draft.has(String(item.session_id)),
        channelTab ? displayCeoChannelTag(item) : "本地",
    )).join("");
}

function syncCeoSessionLinkTabButtons() {
    U.ceoSessionLinkTabs?.querySelectorAll("[data-link-tab]")?.forEach((button) => {
        button.setAttribute("aria-pressed", button.getAttribute("data-link-tab") === ceoSessionLinkState.tab ? "true" : "false");
    });
}

function syncCeoSessionLinkSortButtons() {
    U.ceoSessionLinkSort?.querySelectorAll("[data-link-sort]")?.forEach((button) => {
        button.setAttribute("aria-pressed", button.getAttribute("data-link-sort") === ceoSessionLinkState.sort ? "true" : "false");
    });
}

function setCeoSessionLinkTab(tab) {
    const next = tab === "channel" ? "channel" : "local";
    if (next === ceoSessionLinkState.tab) return;
    syncCeoSessionLinkDraftFromDom();
    ceoSessionLinkState.tab = next;
    syncCeoSessionLinkTabButtons();
    renderCeoSessionLinkList();
}

function setCeoSessionLinkSort(mode) {
    const next = mode === "created" ? "created" : "active";
    if (next === ceoSessionLinkState.sort) return;
    syncCeoSessionLinkDraftFromDom();
    ceoSessionLinkState.sort = next;
    writeStoredUiPreference(CEO_SESSION_LINK_SORT_KEY, next);
    syncCeoSessionLinkSortButtons();
    renderCeoSessionLinkList();
}

// ---- 当前会话的关联读数（输入框那颗图标按钮的显隐判据）----------------------
// 按钮只在"这个会话已经有可交流的对端"时出现：没有关联时入口仍留在卡片 ⋯ 菜单里，
// 不占输入行的位置。

function ceoSessionLinkSummaryState() {
    if (!S.ceoSessionLinkSummary || typeof S.ceoSessionLinkSummary !== "object") {
        S.ceoSessionLinkSummary = { sessionId: "", linked: [], loading: false, loaded: false, requestToken: 0 };
    }
    return S.ceoSessionLinkSummary;
}

function applyCeoSessionLinkSummary(sessionId, linked) {
    const previous = ceoSessionLinkSummaryState();
    S.ceoSessionLinkSummary = {
        sessionId: String(sessionId || "").trim(),
        linked: (Array.isArray(linked) ? linked : [])
            .map((id) => String(id || "").trim())
            .filter(Boolean),
        loading: false,
        loaded: true,
        requestToken: previous.requestToken || 0,
    };
    syncCeoSessionLinkButton();
}

function ceoActiveSessionLinkCount() {
    const state = ceoSessionLinkSummaryState();
    if (String(state.sessionId || "") !== String(activeSessionId() || "")) return 0;
    return Array.isArray(state.linked) ? state.linked.length : 0;
}

function syncCeoSessionLinkButton() {
    const btn = U.ceoSessionLinkBtn;
    if (!btn) return;
    const count = ceoActiveSessionLinkCount();
    btn.hidden = count <= 0;
    const label = count > 0 ? `已关联 ${count} 个会话` : "已关联会话";
    btn.setAttribute("aria-label", label);
    btn.title = label;
    const badge = U.ceoSessionLinkBtnCount;
    if (badge) {
        badge.hidden = count <= 0;
        badge.textContent = count > 99 ? "99+" : String(count);
    }
}

async function refreshCeoSessionLinkSummary(sessionId = activeSessionId(), { force = false } = {}) {
    const id = String(sessionId || "").trim();
    const state = ceoSessionLinkSummaryState();
    if (!id) {
        S.ceoSessionLinkSummary = {
            sessionId: "",
            linked: [],
            loading: false,
            loaded: true,
            requestToken: (state.requestToken || 0) + 1,
        };
        syncCeoSessionLinkButton();
        return;
    }
    // 同一会话已经读过（或正在读）就不再打一趟；换会话必然重读。
    if (!force && state.sessionId === id && (state.loading || state.loaded)) {
        syncCeoSessionLinkButton();
        return;
    }
    const token = (state.requestToken || 0) + 1;
    S.ceoSessionLinkSummary = {
        sessionId: id,
        linked: state.sessionId === id ? state.linked : [],
        loading: true,
        loaded: false,
        requestToken: token,
    };
    syncCeoSessionLinkButton();
    let linked = [];
    try {
        const payload = await ApiClient.getSessionLinks(id);
        linked = Array.isArray(payload?.linked) ? payload.linked : [];
    } catch (error) {
        // 读失败按"没有关联"处理：按钮不出现，卡片 ⋯ 菜单里的入口照常能打开弹窗（那边会再读一次并报错）。
        linked = [];
    }
    if (ceoSessionLinkSummaryState().requestToken !== token) return;
    applyCeoSessionLinkSummary(id, linked);
}

async function openCeoSessionLinkDialog(sessionId) {
    const id = String(sessionId || "").trim();
    const backdrop = U.ceoSessionLinkBackdrop;
    if (!id || !backdrop) return;
    ceoSessionLinkState.sessionId = id;
    ceoSessionLinkState.saving = false;
    ceoSessionLinkState.linked = [];
    ceoSessionLinkState.shortIds = {};
    ceoSessionLinkState.tab = "local";
    ceoSessionLinkState.draft = new Set();
    if (U.ceoSessionLinkError) {
        U.ceoSessionLinkError.hidden = true;
        U.ceoSessionLinkError.textContent = "";
    }
    backdrop.hidden = false;
    backdrop.classList.add("is-open");
    if (U.ceoSessionLinkList) {
        U.ceoSessionLinkList.innerHTML = '<div class="empty-state">加载关联列表…</div>';
    }
    try {
        const payload = await ApiClient.getSessionLinks(id);
        ceoSessionLinkState.linked = Array.isArray(payload?.linked) ? payload.linked : [];
        ceoSessionLinkState.shortIds = (payload?.short_ids && typeof payload.short_ids === "object")
            ? payload.short_ids
            : {};
        ceoSessionLinkState.draft = new Set(ceoSessionLinkState.linked);
        applyCeoSessionLinkSummary(id, ceoSessionLinkState.linked);
        syncCeoSessionLinkTabButtons();
        syncCeoSessionLinkSortButtons();
        renderCeoSessionLinkList();
    } catch (error) {
        if (U.ceoSessionLinkList) {
            U.ceoSessionLinkList.innerHTML =
                `<div class="empty-state error">加载失败：${esc(error?.message || "未知错误")}</div>`;
        }
    }
    window.requestAnimationFrame(() => U.ceoSessionLinkCloseBtn?.focus?.());
}

function closeCeoSessionLinkDialog() {
    const backdrop = U.ceoSessionLinkBackdrop;
    if (!backdrop) return;
    backdrop.hidden = true;
    backdrop.classList.remove("is-open");
    ceoSessionLinkState.sessionId = "";
}

function readCheckedSessionLinkIds() {
    syncCeoSessionLinkDraftFromDom();
    return Array.from(ceoSessionLinkState.draft);
}

async function saveCeoSessionLinks() {
    const id = ceoSessionLinkState.sessionId;
    if (!id || ceoSessionLinkState.saving) return;
    ceoSessionLinkState.saving = true;
    const saveBtn = U.ceoSessionLinkSaveBtn;
    if (saveBtn) saveBtn.disabled = true;
    if (U.ceoSessionLinkError) {
        U.ceoSessionLinkError.hidden = true;
        U.ceoSessionLinkError.textContent = "";
    }
    try {
        const payload = await ApiClient.putSessionLinks(id, readCheckedSessionLinkIds());
        ceoSessionLinkState.linked = Array.isArray(payload?.linked) ? payload.linked : [];
        // 保存是"整集替换"，回来的 linked 就是权威读数：输入框旁边那颗图标按它显隐，
        // 若「已关联的会话」那扇窗还开着，它显示的名单也要跟着换。
        applyCeoSessionLinkSummary(id, ceoSessionLinkState.linked);
        closeCeoSessionLinkDialog();
        refreshCeoSessionLinkedDialogIfOpen();
        showToast({
            title: "会话关联已保存",
            text: `当前可交流 ${ceoSessionLinkState.linked.length} 个会话。`,
            kind: "success",
            durationMs: 2400,
        });
    } catch (error) {
        const data = error?.data;
        const text = data && typeof data === "object" && data.reason
            ? `${data.reason}${data.target ? `：${data.target}` : ""}`
            : (error?.message || "未知错误");
        if (U.ceoSessionLinkError) {
            U.ceoSessionLinkError.textContent = `保存失败：${text}`;
            U.ceoSessionLinkError.hidden = false;
        }
    } finally {
        ceoSessionLinkState.saving = false;
        if (saveBtn) saveBtn.disabled = false;
    }
}

// ---- 独立窗口「已关联的会话」------------------------------------------------
// 与管理关联那扇窗分开：这里只回答"现在跟谁连着、怎么断开"，行数按至少 10 条排；
// 挑新的对端是窗底那颗「关联其他会话」的事（它开管理窗，管理窗叠在上面）。

const ceoSessionLinkedState = {
    sessionId: "",
    linked: [],
    shortIds: {},
    draft: new Set(),
    loading: false,
    saving: false,
    requestToken: 0,
};

function ceoSessionLinkedItemFor(sessionId) {
    const id = String(sessionId || "").trim();
    if (!id) return null;
    return (Array.isArray(S.ceoSessions) ? S.ceoSessions : [])
        .find((entry) => String(entry?.session_id || "").trim() === id) || null;
}

function ceoSessionLinkedRow(sessionId) {
    const id = String(sessionId || "").trim();
    if (!id) return "";
    const item = ceoSessionLinkedItemFor(id);
    const title = String(item?.title || id);
    const shortId = String(ceoSessionLinkedState.shortIds?.[id] || "").trim();
    const tagLabel = item ? (isChannelSessionItem(item) ? displayCeoChannelTag(item) : "本地") : "";
    return `
        <label class="ceo-risk-whitelist-item ceo-session-link-item">
            <input type="checkbox" class="ui-checkbox-input ceo-session-link-input"
                data-link-session-id="${esc(id)}" ${ceoSessionLinkedState.draft.has(id) ? "checked" : ""}>
            <span class="ui-checkbox-box" aria-hidden="true"></span>
            <span class="ceo-risk-tool-name">${esc(title)}</span>
            ${shortId ? `<span class="meta-tag ceo-session-link-short-id" title="模型面会话短标识">${esc(shortId)}</span>` : ""}
            ${tagLabel ? `<span class="meta-tag">${esc(tagLabel)}</span>` : ""}
        </label>
    `;
}

function renderCeoSessionLinkedList() {
    const host = U.ceoSessionLinkedList;
    if (!host) return;
    const linked = Array.isArray(ceoSessionLinkedState.linked) ? ceoSessionLinkedState.linked : [];
    if (!linked.length) {
        host.innerHTML = `<div class="empty-state">这个会话还没有关联任何会话。点下面的「关联其他会话」挑一个。</div>`;
        return;
    }
    host.innerHTML = linked.map((id) => ceoSessionLinkedRow(id)).join("");
}

function ceoSessionLinkedErrorShow(text = "") {
    const node = U.ceoSessionLinkedError;
    if (!node) return;
    node.textContent = String(text || "");
    node.hidden = !text;
}

async function openCeoSessionLinkedDialog(sessionId) {
    const id = String(sessionId || "").trim();
    const backdrop = U.ceoSessionLinkedBackdrop;
    if (!id || !backdrop) return;
    const token = (ceoSessionLinkedState.requestToken || 0) + 1;
    ceoSessionLinkedState.sessionId = id;
    ceoSessionLinkedState.linked = [];
    ceoSessionLinkedState.shortIds = {};
    ceoSessionLinkedState.draft = new Set();
    ceoSessionLinkedState.loading = true;
    ceoSessionLinkedState.saving = false;
    ceoSessionLinkedState.requestToken = token;
    ceoSessionLinkedErrorShow("");
    backdrop.hidden = false;
    backdrop.classList.add("is-open");
    U.ceoSessionLinkBtn?.setAttribute("aria-expanded", "true");
    if (U.ceoSessionLinkedList) {
        U.ceoSessionLinkedList.innerHTML = '<div class="empty-state">加载已关联会话…</div>';
    }
    try {
        const payload = await ApiClient.getSessionLinks(id);
        if (ceoSessionLinkedState.requestToken !== token) return;
        ceoSessionLinkedState.linked = Array.isArray(payload?.linked) ? payload.linked : [];
        ceoSessionLinkedState.shortIds = (payload?.short_ids && typeof payload.short_ids === "object")
            ? payload.short_ids
            : {};
        ceoSessionLinkedState.draft = new Set(ceoSessionLinkedState.linked);
        // 同一个读数的第二个消费者（输入框那颗图标）也顺手校准。
        applyCeoSessionLinkSummary(id, ceoSessionLinkedState.linked);
    } catch (error) {
        if (ceoSessionLinkedState.requestToken !== token) return;
        ceoSessionLinkedState.loading = false;
        if (U.ceoSessionLinkedList) {
            U.ceoSessionLinkedList.innerHTML =
                `<div class="empty-state error">加载失败：${esc(error?.message || "未知错误")}</div>`;
        }
        return;
    }
    ceoSessionLinkedState.loading = false;
    renderCeoSessionLinkedList();
    window.requestAnimationFrame(() => U.ceoSessionLinkedCloseBtn?.focus?.());
}

function closeCeoSessionLinkedDialog() {
    const backdrop = U.ceoSessionLinkedBackdrop;
    if (!backdrop) return;
    backdrop.hidden = true;
    backdrop.classList.remove("is-open");
    U.ceoSessionLinkBtn?.setAttribute("aria-expanded", "false");
    ceoSessionLinkedState.sessionId = "";
    ceoSessionLinkedState.requestToken = (ceoSessionLinkedState.requestToken || 0) + 1;
}

// 关联集在别处被改（管理窗保存、拖动关联）时，这扇窗若开着就得重读，否则它显示的是旧名单。
function refreshCeoSessionLinkedDialogIfOpen() {
    const backdrop = U.ceoSessionLinkedBackdrop;
    if (!backdrop || backdrop.hidden) return;
    const id = ceoSessionLinkedState.sessionId;
    if (id) void openCeoSessionLinkedDialog(id);
}

async function saveCeoSessionLinkedChanges() {
    const id = ceoSessionLinkedState.sessionId;
    if (!id || ceoSessionLinkedState.saving) return;
    ceoSessionLinkedState.saving = true;
    const saveBtn = U.ceoSessionLinkedSaveBtn;
    if (saveBtn) saveBtn.disabled = true;
    ceoSessionLinkedErrorShow("");
    try {
        const payload = await ApiClient.putSessionLinks(id, Array.from(ceoSessionLinkedState.draft));
        ceoSessionLinkedState.linked = Array.isArray(payload?.linked) ? payload.linked : [];
        ceoSessionLinkedState.draft = new Set(ceoSessionLinkedState.linked);
        applyCeoSessionLinkSummary(id, ceoSessionLinkedState.linked);
        renderCeoSessionLinkedList();
        showToast({
            title: "会话关联已保存",
            text: ceoSessionLinkedState.linked.length
                ? `当前可交流 ${ceoSessionLinkedState.linked.length} 个会话。`
                : "当前会话没有关联任何会话了。",
            kind: "success",
            durationMs: 2400,
        });
    } catch (error) {
        const data = error?.data;
        const text = data && typeof data === "object" && data.reason
            ? `${data.reason}${data.target ? `：${data.target}` : ""}`
            : (error?.message || "未知错误");
        ceoSessionLinkedErrorShow(`保存失败：${text}`);
    } finally {
        ceoSessionLinkedState.saving = false;
        if (saveBtn) saveBtn.disabled = false;
    }
}

async function requestDeleteCeoSession(sessionId) {
    const current = (S.ceoSessions || []).find((item) => String(item?.session_id || "") === String(sessionId || "").trim());
    if (!current) return;
    if (!canMutateCeoSessions()) {
        showToast({ title: "当前不可删除", text: "请先等待当前回合完成或暂停后再操作。", kind: "warn" });
        return;
    }
    S.ceoSessionCatalogBusy = true;
    renderCeoSessions();
    syncCeoPrimaryButton();
    let deleteCheck = null;
    try {
        deleteCheck = await ApiClient.getCeoSessionDeleteCheck(current.session_id);
    } catch (e) {
        S.ceoSessionCatalogBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
        showToast({ title: "删除失败", text: e.message || "Unknown error", kind: "error" });
        return;
    }
    S.ceoSessionCatalogBusy = false;
    renderCeoSessions();
    syncCeoPrimaryButton();
    const relatedTasks = deleteCheck?.related_tasks && typeof deleteCheck.related_tasks === "object" ? deleteCheck.related_tasks : {};
    const hasRelatedTaskRecords = normalizeInt(relatedTasks.total, 0) > 0;
    const isChannel = isChannelSessionItem(current);
    // 渠道会话的「删除」按该桥的 token 条目分流，读数由目录带下来（判据在服务端一处）。
    const hidesOnDelete = isChannel && current?.hides_on_delete === true;
    openConfirm({
        title: isChannel ? (hidesOnDelete ? "隐藏渠道会话" : "删除渠道会话") : "删除会话",
        text: isChannel
            ? (hidesOnDelete
                ? `将清空渠道会话“${current.title || current.session_id}”的上下文并从列表隐藏，对方再次发消息时它会回来。`
                : `将删除渠道会话“${current.title || current.session_id}”的上下文与附件，卡片不会回到列表。`)
            : `将删除会话“${current.title || current.session_id}”（${shortSessionIdLabel(current.session_id)}）的聊天记录与附件。`,
        confirmLabel: isChannel && hidesOnDelete ? "隐藏" : "删除",
        confirmKind: "danger",
        returnFocus: U.ceoNewSession,
        checkbox: hasRelatedTaskRecords ? {
            label: "同时删除此对话创建的所有任务记录",
            hint: formatSessionDeleteHint(deleteCheck),
            details: formatSessionDeleteTaskDetails(deleteCheck),
            checked: false,
        } : null,
        onConfirm: ({ checked } = {}) => performDeleteCeoSession(current.session_id, { deleteTaskRecords: !!checked }),
    });
}

async function performDeleteSelectedCeoSessions(sessionIds = [], { deleteTaskRecords = false } = {}) {
    const ids = [...new Set((Array.isArray(sessionIds) ? sessionIds : []).map((sessionId) => String(sessionId || "").trim()).filter(Boolean))];
    if (!ids.length) return;
    const previousActiveId = activeSessionId();
    S.ceoSessionCatalogBusy = true;
    renderCeoSessions();
    syncCeoPrimaryButton();
    let successCount = 0;
    let failureCount = 0;
    try {
        const payload = await ApiClient.bulkDeleteCeoSessions(ids, { delete_task_records: !!deleteTaskRecords });
        const results = Array.isArray(payload?.results) ? payload.results : [];
        const succeededIds = results
            .map((item) => {
                const result = String(item?.result || "").trim().toLowerCase();
                return (result === "deleted" || result === "cleared") ? String(item?.session_id || "").trim() : "";
            })
            .filter(Boolean);
        successCount = Number.isFinite(Number(payload?.deleted_count)) ? Number(payload.deleted_count) : succeededIds.length;
        failureCount = Number.isFinite(Number(payload?.failed_count))
            ? Number(payload.failed_count)
            : Math.max(0, ids.length - successCount);
        succeededIds.forEach((sessionId) => {
            clearCeoSessionSnapshotCache(sessionId);
            clearCeoComposerDraft(sessionId);
        });
        const nextActiveId = applyCeoSessionsPayload(payload);
        if (succeededIds.includes(previousActiveId)) {
            closeCeoWs();
            resetCeoSessionState({ scrollToLatest: true });
            if (nextActiveId) {
                S.ceoSessionBusy = true;
                initCeoWs();
            }
        }
    } catch (e) {
        showToast({ title: "删除失败", text: e.message || "Unknown error", kind: "error" });
        return;
    } finally {
        S.ceoSessionCatalogBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
    }
    clearCeoBulkSelection();
    if (S.view === "tasks" && successCount > 0) await loadTasks();
    renderCeoSessions();
    syncCeoSessionActions();
    if (failureCount > 0) {
        showToast({
            title: "部分删除失败",
            text: `已删除 ${successCount} 个会话，${failureCount} 个会话删除失败。`,
            kind: "warn",
        });
        return;
    }
    if (successCount > 0) {
        showToast({
            title: "删除完成",
            text: `已删除 ${successCount} 个会话。`,
            kind: "success",
        });
    }
}

async function requestDeleteSelectedCeoSessions() {
    const selectedIds = [...(S.ceoSelectedSessionIds instanceof Set ? S.ceoSelectedSessionIds : new Set())]
        .map((sessionId) => String(sessionId || "").trim())
        .filter(Boolean);
    if (!selectedIds.length) return;
    if (!canMutateCeoSessions()) {
        showToast({ title: "当前不可删除", text: "请先等待当前回合完成或暂停后再操作。", kind: "warn" });
        return;
    }
    const selectedItems = selectedIds
        .map((sessionId) => (S.ceoSessions || []).find((item) => String(item?.session_id || "").trim() === sessionId) || null)
        .filter(Boolean);
    if (!selectedItems.length) return;
    S.ceoSessionCatalogBusy = true;
    renderCeoSessions();
    syncCeoPrimaryButton();
    let entries = [];
    try {
        const payload = await ApiClient.getCeoSessionsBulkDeleteCheck(selectedIds);
        const deleteCheckItems = Array.isArray(payload?.items) ? payload.items : [];
        const selectedById = new Map(
            selectedItems.map((item) => [String(item?.session_id || "").trim(), item]).filter((entry) => !!entry[0])
        );
        entries = deleteCheckItems.map((deleteCheck) => ({
            item: selectedById.get(String(deleteCheck?.session_id || "").trim()) || null,
            session_id: String(deleteCheck?.session_id || "").trim(),
            deleteCheck,
        }));
    } catch (e) {
        S.ceoSessionCatalogBusy = false;
        renderCeoSessions();
        syncCeoPrimaryButton();
        showToast({ title: "删除失败", text: e.message || "Unknown error", kind: "error" });
        return;
    }
    S.ceoSessionCatalogBusy = false;
    renderCeoSessions();
    syncCeoPrimaryButton();
    const summary = buildCeoBulkDeleteSummary(entries);
    openConfirm({
        title: summary.title,
        text: summary.text,
        confirmLabel: "删除",
        confirmKind: "danger",
        returnFocus: U.ceoSessionBulkToggle || U.ceoNewSession,
        checkbox: summary.hasRelatedTaskRecords ? {
            label: summary.checkboxLabel,
            hint: summary.checkboxHint,
            details: summary.checkboxDetails,
            checked: false,
        } : null,
        onConfirm: ({ checked } = {}) => performDeleteSelectedCeoSessions(summary.sessionIds, { deleteTaskRecords: !!checked }),
    });
}

function handleCeoWsUnparsableFrame(error) {
    // 服务端只会发 JSON：解析失败说明这条车道已经不干净，之后每一帧都会被这个异常吞掉，
    // 界面就永久停在半截回合上转圈 —— socket 还是开的，onclose 不触发，自动重连也就
    // 不会发生。所以主动重连一次重取快照；连着几次都还解析不了就不再重试（避免重连风暴）。
    S.ceoWsParseResyncs = Number(S.ceoWsParseResyncs || 0) + 1;
    if (S.ceoWsParseResyncs > CEO_WS_PARSE_RESYNC_LIMIT) {
        console.warn("ceo ws: frames still unparsable after resyncs, stop resyncing", error);
        return;
    }
    console.warn("ceo ws: unparsable frame, resyncing session snapshot", error);
    closeCeoWs();
    initCeoWs();
}

function initCeoWs() {
    // 草稿态没有会话可连：任何路径误触到这里都不该起一条空会话的 websocket。
    if (S.ceoDraftSession) {
        closeCeoWs();
        return;
    }
    const requestedSessionId = String(S.activeSessionId || "").trim();
    if (S.ceoWs && S.ceoWs.readyState <= 1 && S.ceoWs.sessionId === requestedSessionId) return;
    closeCeoWs();
    const token = ++S.ceoWsToken;
    const socket = new WebSocket(ApiClient.getCeoWsUrl(requestedSessionId));
    socket.sessionId = requestedSessionId;
    socket.snapshotSeen = false;
    S.ceoWs = socket;
    if (requestedSessionId && !getCeoSessionSnapshotCache(requestedSessionId)) {
        showCeoSessionLoadingToast(requestedSessionId);
    }
    socket.onopen = () => {
        if (token !== S.ceoWsToken || S.ceoWs !== socket) return;
        // 编辑重发的"截断→重连→发送"时序依赖 open 信号(whenCeoWsOpen)。
        settleCeoWsOpenWaiters(true);
        // 重连期间后台作业可能已提升/停止/终态；帧只在变化时推，重连后补拉一次。
        void refreshCeoBackgroundJobs(activeSessionId());
        // S.ceoSessionBusy 的两个解除点都依赖服务端产帧（snapshot.ceo / onclose），
        // 而这条车道已观测到静默不产出。忙标志挂住会把编辑/Fork 的点击整个吃掉
        // （ceoHistoryEditBusyReason），表现为"等一会儿才能点"。再挂一个不依赖对端的兜底。
        window.setTimeout(() => {
            if (token !== S.ceoWsToken || S.ceoWs !== socket) return;
            if (!S.ceoSessionBusy) return;
            S.ceoSessionBusy = false;
            renderCeoSessions();
            syncCeoPrimaryButton();
        }, CEO_SNAPSHOT_BUSY_GUARD_MS);
    };
    S.ceoWs.onmessage = (ev) => {
        if (token !== S.ceoWsToken || S.ceoWs !== socket) return;
        let payload = null;
        try {
            payload = JSON.parse(ev.data);
        } catch (error) {
            handleCeoWsUnparsableFrame(error);
            return;
        }
        const payloadSessionId = String(payload?.session_id || payload?.data?.session_id || "").trim();
        const effectiveSessionId = payloadSessionId || requestedSessionId || activeSessionId();
        dispatchCeoWsFrame(payload, effectiveSessionId);
        // 尾窗帧不是权威快照：等完整那一帧落地才算握手完成。
        if (payload?.type === "snapshot.ceo" && payload.data?.partial !== true) {
            socket.snapshotSeen = true;
            settleCeoWsSnapshotWaiters(true);
        }
    };
    S.ceoWs.onclose = () => {
        if (token !== S.ceoWsToken) return;
        S.ceoWs = null;
        S.ceoPauseBusy = false;
        S.ceoSessionBusy = false;
        hideCeoSessionLoadingToast(requestedSessionId);
        renderCeoSessions();
        syncCeoSessionActions();
        syncCeoPrimaryButton();
        settleCeoWsSnapshotWaiters(false);
        window.setTimeout(() => {
            if (token !== S.ceoWsToken) return;
            initCeoWs();
        }, 1000);
    };
}

function sendCeoMessage({ interject = false } = {}) {
    if (!activeSessionCanMessage()) return;
    if (S.ceoSessionBusy || S.ceoSessionCatalogBusy) return;
    const text = String(U.ceoInput.value || "");
    const uploads = normalizeUploadList(S.ceoUploads);
    if (!text.trim() && !uploads.length) return;
    if (S.ceoUploadBusy) {
        addMsg("附件仍在上传，请稍候再发送。", "system");
        return;
    }
    if (S.ceoEditResend) {
        // 底部输入区在编辑期间保持原样，但不接新消息：上方那条编辑一发就会截断历史。
        showToast({
            title: "请先完成编辑",
            text: "上方正在编辑历史消息，发送或取消后再发送新消息。",
            kind: "warn",
        });
        return;
    }
    // 草稿态：先把这条内容落成真会话，再连上 websocket 发出去。
    if (S.ceoDraftSession) {
        void sendCeoDraftMessage({ text, uploads });
        return;
    }
    if (!activeSessionId()) return;
    try {
        // 用「这条会话是否还有没走完的一轮」判定，而不是逐帧布尔量：
        // 切会话会把 S.ceoTurnActive 清零、快照恢复又不置回，只看它就会把
        // 中途输入直接发成新回合，而不是留在上方等待。
        if (ceoSessionHasLiveTurn(activeSessionId())) {
            // 默认不打断这一轮，但**立刻交给 runtime 排队**：after_turn 让服务端在本轮
            // 自然结束时自己接棒。只留在浏览器队列的话，切到别的会话、刷新或关掉标签
            // 页之后就没有人再发它了。输入区那颗「插话」把 after_turn 翻成 false：
            // 当前轮在下一个工具批次结束时收尾，这条接着发。
            const queuedItems = enqueueCeoFollowUp(activeSessionId(), {
                text,
                uploads,
                after_turn: !interject,
            });
            const created = queuedItems[queuedItems.length - 1];
            if (created && String(created.id || "").trim()) {
                sendActiveCeoFollowUpsToRuntime(
                    activeSessionId(),
                    [String(created.id || "").trim()],
                    { afterTurn: !interject }
                );
            }
        } else {
            const sent = sendImmediateCeoMessage({ text, uploads, scrollMode: "bottom" });
            if (!sent) return;
        }
        U.ceoInput.value = "";
        S.ceoUploads = [];
        clearCeoComposerDraft(activeSessionId());
        syncCeoInputHeight();
        renderPendingCeoUploads();
        renderQueuedCeoFollowUps(activeSessionId());
        syncCeoPrimaryButton();
    } catch (e) {
        addMsg(`Failed to send message: ${e.message || "unknown error"}`, "system");
        initCeoWs();
    }
}
const canPause = (task) => !!task && !task.is_paused && pStatus(task.status) === "in_progress";
const canResume = (task) => !!task && !!task.is_paused;
const taskFailureClass = (task) => String(task?.failure_class || task?.metadata?.failure_class || "").trim().toLowerCase();
const taskFinalAcceptanceStatus = (task) => String(task?.final_acceptance?.status || task?.metadata?.final_acceptance?.status || "").trim().toLowerCase();
const taskRetryCount = (task) => {
    const directCount = Number(task?.retry_count);
    if (Number.isInteger(directCount) && directCount >= 0) return directCount;
    const history = Array.isArray(task?.retry_history)
        ? task.retry_history
        : (Array.isArray(task?.metadata?.retry_history) ? task.metadata.retry_history : []);
    return history.length;
};
const taskRecoveryNotice = (task) => String(task?.recovery_notice || task?.metadata?.recovery_notice || "").trim();
const taskIsUnpassed = (task) => !!task && pStatus(task.status) === "success" && taskFinalAcceptanceStatus(task) === "failed";
const taskContinuationSummary = () => "";
const canRetry = () => false;
const canDelete = (task) => !!task && (!!task.is_paused || ["success", "failed"].includes(pStatus(task.status)));
// 与后端 clear_task_temp_files 的门槛逐字一致：只认终态，不含 paused
// （paused 任务可能被 resume，临时目录仍是工具默认落点）。
const canClearTemp = (task) => !!task && ["success", "failed"].includes(pStatus(task.status));
const EMPTY_TOKEN_USAGE = () => ({
    tracked: false,
    input_tokens: 0,
    output_tokens: 0,
    cache_hit_tokens: 0,
    call_count: 0,
    calls_with_usage: 0,
    calls_without_usage: 0,
    is_partial: false,
});

function taskStatusKey(task) {
    if (!task) return "unknown";
    if (task.is_paused) return "blocked";
    if (task.status === "in_progress" && task.standby) return "standby";
    if (taskIsUnpassed(task)) return "unpassed";
    return pStatus(task.status) || "unknown";
}

function normalizeTokenUsage(raw) {
    const source = raw && typeof raw === "object" ? raw : {};
    const toInt = (value) => {
        const num = Number(value);
        return Number.isFinite(num) && num >= 0 ? Math.floor(num) : 0;
    };
    const inputTokens = toInt(source.input_tokens);
    const cacheHitTokens = toInt(source.cache_hit_tokens);
    const effectiveInputTokens = Math.max(
        toInt(source.effective_input_tokens),
        inputTokens + cacheHitTokens,
    );
    return {
        tracked: !!source.tracked,
        input_tokens: inputTokens,
        output_tokens: toInt(source.output_tokens),
        cache_hit_tokens: cacheHitTokens,
        effective_input_tokens: effectiveInputTokens,
        call_count: toInt(source.call_count),
        calls_with_usage: toInt(source.calls_with_usage),
        calls_without_usage: toInt(source.calls_without_usage),
        is_partial: !!source.is_partial,
    };
}

function normalizeModelTokenUsage(raw) {
    const usage = normalizeTokenUsage(raw);
    return {
        ...usage,
        model_key: String(raw?.model_key || "").trim(),
        provider_id: String(raw?.provider_id || "").trim(),
        provider_model: String(raw?.provider_model || "").trim(),
    };
}

function normalizeTaskModelCall(raw) {
    const source = raw && typeof raw === "object" ? raw : {};
    const toInt = (value) => {
        const num = Number(value);
        return Number.isFinite(num) && num >= 0 ? Math.floor(num) : 0;
    };
    // 耗时/思考 token 是可选口径：null 表示 provider 未上报（旧记录、非流式请求、
    // 不回传 reasoning_tokens 的 provider），与真实的 0 区分，渲染为 "--"。
    const toOptionalInt = (value) => {
        if (value === null || value === undefined || value === "") return null;
        const num = Number(value);
        return Number.isFinite(num) && num >= 0 ? Math.floor(num) : null;
    };
    return {
        call_index: toInt(source.call_index),
        node_id: String(source.node_id || "").trim(),
        created_at: String(source.created_at || "").trim(),
        call_kind: String(source.call_kind || "").trim(),
        prepared_message_count: toInt(source.prepared_message_count),
        prepared_message_chars: toInt(source.prepared_message_chars),
        response_tool_call_count: toInt(source.response_tool_call_count),
        duration_ms: toOptionalInt(source.duration_ms),
        first_token_ms: toOptionalInt(source.first_token_ms),
        thinking_tokens: toOptionalInt(source.thinking_tokens),
        stream_incomplete: !!source.stream_incomplete,
        delta_usage: normalizeTokenUsage(source.delta_usage),
        delta_usage_by_model: Array.isArray(source.delta_usage_by_model)
            ? source.delta_usage_by_model.map(normalizeModelTokenUsage)
            : [],
    };
}

function modelCallHitRate(call) {
    const data = normalizeTaskModelCall(call);
    const inputTokens = Number(data.delta_usage.effective_input_tokens || 0);
    const cacheHitTokens = Number(data.delta_usage.cache_hit_tokens || 0);
    if (!inputTokens) return 0;
    return cacheHitTokens / inputTokens;
}

function formatTokenCount(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return "0";
    return new Intl.NumberFormat("zh-CN").format(Math.max(0, Math.floor(num)));
}

// 耗时列统一口径：<1s 用毫秒，<1min 用秒（一位小数），更长用 mSSs。
// null/undefined/负数/非法值一律 "--"，区分「未上报」与「0ms」。
function formatDurationMs(value) {
    const num = Number(value);
    if (value === null || value === undefined || value === "" || !Number.isFinite(num) || num < 0) return "--";
    if (num < 1000) return `${Math.round(num)}ms`;
    if (num < 60_000) return `${(num / 1000).toFixed(1)}s`;
    const minutes = Math.floor(num / 60_000);
    const seconds = Math.round((num % 60_000) / 1000);
    return `${minutes}m${String(seconds).padStart(2, "0")}s`;
}

function tokenKnownTotal(usage) {
    const data = normalizeTokenUsage(usage);
    return data.effective_input_tokens + data.output_tokens;
}

function taskTokenUsage(task = null, progress = null) {
    return normalizeTokenUsage(task?.token_usage || progress?.token_usage || EMPTY_TOKEN_USAGE());
}

function tokenDisplayUsage(usage) {
    const data = normalizeTokenUsage(usage);
    return {
        ...data,
        input_tokens: data.effective_input_tokens,
    };
}

function taskTokenDisplayUsage(task = null, progress = null) {
    return tokenDisplayUsage(taskTokenUsage(task, progress));
}

function taskTokenSummaryLine(usage) {
    const data = tokenDisplayUsage(usage);
    if (!data.tracked) return "历史任务未统计";
    if (!data.call_count) return "尚未发生模型调用";
    const parts = [
        `总输入 ${formatTokenCount(data.input_tokens)}`,
        `总输出 ${formatTokenCount(data.output_tokens)}`,
        `缓存命中 ${formatTokenCount(data.cache_hit_tokens)}`,
    ];
    if (data.is_partial) parts.push("部分缺失");
    return parts.join(" · ");
}

function ensureTaskTokenUi() {
    const view = U.viewTaskDetails;
    if (!view) return;
    if (!U.taskTokenButton) {
        const headerActions = view.querySelector(".project-header .header-actions");
        if (headerActions) {
            const button = document.createElement("button");
            button.id = "task-token-stats-btn";
            button.className = "task-detail-pill task-detail-token-btn";
            button.type = "button";
            button.innerHTML = '<i data-lucide="pie-chart"></i><span>Token统计</span>';
            button.disabled = true;
            headerActions.appendChild(button);
            U.taskTokenButton = button;
            icons();
        }
    }
    if (!U.taskTokenBackdrop || !U.taskTokenDrawer) {
        const backdrop = document.createElement("div");
        backdrop.id = "task-token-backdrop";
        backdrop.className = "detail-backdrop";
        backdrop.setAttribute("aria-hidden", "true");
        const drawer = document.createElement("section");
        drawer.id = "task-token-drawer";
        drawer.className = "panel detail-drawer task-token-modal";
        drawer.setAttribute("role", "dialog");
        drawer.setAttribute("aria-modal", "true");
        drawer.setAttribute("aria-hidden", "true");
        drawer.setAttribute("aria-labelledby", "task-token-title");
        drawer.tabIndex = -1;
        drawer.innerHTML = `
            <div class="detail-modal-header">
                <div>
                    <h2 id="task-token-title">Token统计</h2>
                    <p id="task-token-summary-text" class="subtitle">任务级 token 消耗统计；窗口打开期间不自动刷新，可点「刷新」手动更新。</p>
                </div>
                <button id="task-token-close-btn" class="toolbar-btn ghost" type="button" data-modal-close>关闭</button>
            </div>
            <div class="detail-modal-body">
                <div id="task-token-content" class="task-token-shell">
                    <div class="empty-state">请选择一个任务后查看 token 统计。</div>
                </div>
            </div>
        `;
        view.querySelector(".project-dashboard")?.appendChild(backdrop);
        view.querySelector(".project-dashboard")?.appendChild(drawer);
        U.taskTokenBackdrop = backdrop;
        U.taskTokenDrawer = drawer;
        U.taskTokenContent = drawer.querySelector("#task-token-content");
        U.taskTokenClose = drawer.querySelector("#task-token-close-btn");
    }
}



function syncActionButton(button, { idleLabel, busyLabel, busy = false, disabled = false } = {}) {
    if (!button) return;
    button.textContent = busy ? (busyLabel || idleLabel || button.textContent || "") : (idleLabel || button.textContent || "");
    button.disabled = !!disabled;
}

function renderSkillActions() {
    syncActionButton(U.skillRefresh, {
        idleLabel: "刷新",
        busyLabel: "刷新中...",
        busy: ResourcesState.skillBusy,
        disabled: ResourcesState.skillBusy,
    });
    syncActionButton(U.skillSave, {
        idleLabel: "保存",
        busyLabel: "保存中...",
        busy: ResourcesState.skillBusy,
        disabled: ResourcesState.skillBusy || !ResourcesState.selectedSkill || !ResourcesState.skillDirty,
    });
    const deleteButton = U.skillDetail?.querySelector("#skill-delete-btn");
    if (deleteButton) {
        deleteButton.textContent = ResourcesState.skillBusy ? "删除中..." : "删除";
        deleteButton.disabled = ResourcesState.skillBusy || !ResourcesState.selectedSkill;
    }
    const toggleButton = U.skillDetail?.querySelector(ResourcesState.selectedSkill?.enabled ? "#skill-disable-btn" : "#skill-enable-btn");
    if (toggleButton) toggleButton.disabled = ResourcesState.skillBusy || !ResourcesState.selectedSkill;
    syncDetailSaveButton("skill");
}

function renderToolActions() {
    syncActionButton(U.toolRefresh, {
        idleLabel: "刷新",
        busyLabel: "刷新中...",
        busy: ResourcesState.toolBusy,
        disabled: ResourcesState.toolBusy,
    });
    syncActionButton(U.toolSave, {
        idleLabel: "保存",
        busyLabel: "保存中...",
        busy: ResourcesState.toolBusy,
        disabled: ResourcesState.toolBusy || !ResourcesState.selectedTool || !ResourcesState.toolDirty,
    });
    const deleteButton = U.toolDetail?.querySelector("#tool-delete-btn");
    if (deleteButton) {
        if (ResourcesState.selectedTool?.is_core) {
            deleteButton.textContent = "核心工具不可删除";
            deleteButton.disabled = true;
        } else {
            deleteButton.textContent = ResourcesState.toolBusy ? "删除中..." : "删除";
            deleteButton.disabled = ResourcesState.toolBusy || !ResourcesState.selectedTool;
        }
    }
    const toggleButton = U.toolDetail?.querySelector(ResourcesState.selectedTool?.enabled ? "#tool-disable-btn" : "#tool-enable-btn");
    if (toggleButton) {
        toggleButton.disabled = ResourcesState.toolBusy || !ResourcesState.selectedTool;
    }
    syncDetailSaveButton("tool");
}


function clearSkillSelection() {
    if (ResourcesState.skillAutosaveTimerId) {
        window.clearTimeout(ResourcesState.skillAutosaveTimerId);
        ResourcesState.skillAutosaveTimerId = null;
    }
    ResourcesState.skillAutosavePending = false;
    ResourcesState.selectedSkill = null;
    ResourcesState.skillFiles = [];
    ResourcesState.skillContents = {};
    ResourcesState.skillFileLoads = {};
    ResourcesState.selectedSkillFile = "";
    ResourcesState.skillDirty = false;
    renderSkills();
    renderSkillDetail();
}

function clearToolSelection() {
    if (ResourcesState.toolAutosaveTimerId) {
        window.clearTimeout(ResourcesState.toolAutosaveTimerId);
        ResourcesState.toolAutosaveTimerId = null;
    }
    ResourcesState.toolAutosavePending = false;
    ResourcesState.selectedTool = null;
    ResourcesState.toolDirty = false;
    renderTools();
    renderToolDetail();
}

// 记忆三面（队列 / 已处理批次 / 失败停车区）的正文都只投首屏，取全文按字符一屏一屏点。
// 整份灌进正文节点的成本是排版：实盘一条 1.28MB 载荷让"点开一张卡片"占住主线程 2.9 秒。
const MEMORY_OP_KINDS = {
    add: { label: "增加", icon: "plus" },
    rewrite: { label: "修改", icon: "pencil" },
    delete: { label: "删除", icon: "trash-2" },
    note_upsert: { label: "更新 Note", icon: "notebook-pen" },
    note_edit: { label: "编辑 Note", icon: "notebook-pen" },
    note_reaped: { label: "回收 Note", icon: "trash-2" },
    category_note: { label: "归并记忆", icon: "notebook-pen" },
    consolidate: { label: "记忆退场", icon: "pencil" },
    reflux: { label: "记忆回流", icon: "undo-2" },
    category_purge: { label: "摘除分类导航", icon: "trash-2" },
    compress_for_capacity: { label: "容量降级", icon: "arrow-down-wide-narrow" },
};

// write_mode 把删除并进 rewrite 桶、把多种操作压成 mixed；只有持久化的 changes
// 逐笔记录了操作类型与顺序，因此它是显示的第一来源。
// 模型链这一行读的是这一批真实走过的 ref，末位就是最后一次答话的那颗：长度 > 1 即
// 链上降级过。整条配置链看不出这件事，旧记录没有途经账时显示 "-"，不拿配置链冒充。
const NOTE_REF_RE = /(?:\bref:|见noteid:)(note_[a-z0-9_]+)\b/g;
// note 正文里指回别的 note 的两种形状：旧标记 `ref:note_xxx`，以及常驻行同款句柄形状
// `note:n0bfc7` / `(note: n0bfc7)`。归并记忆浏览层用它在正文里画出"下一级"。
const NOTE_TOKEN_RE = /(?:\bref:|见noteid:)(note_[a-z0-9_]+)\b|\(\s*note:\s*([nc][0-9a-f]{5})\s*\)|\bnote:([nc][0-9a-f]{5})\b/g;
const MEMORY_VIEW_POLL_MS = 15000;

/* --- 记忆变更 diff 高亮：对"修改后"内容定位变化点 --- */
const MEMORY_CHANGE_DIFF_MAX_TOKENS = 1000;

const MEMORY_NOTE_REAP_REASONS = {
    memory_deleted: "拥有它的记忆被删除",
    ref_dropped: "改写后不再指向它",
    unreferenced: "没有记忆指向它",
};

// 轮询刷新会重渲染详情/列表；直接写 innerHTML 会把滚动条重置到顶部。
// 内容未变化时跳过重渲染，变化时保留原滚动位置（超出新内容高度时由浏览器钳制）。
// 日志审计：视图内 15s 自动刷新（与记忆视图同一模式，保留滚动按零内容变化策略处理）

function stopAuditViewAutoRefresh() {
    if (S.auditPollIntervalId) {
        window.clearInterval(S.auditPollIntervalId);
        S.auditPollIntervalId = null;
    }
}

function startAuditViewAutoRefresh() {
    if (S.auditPollIntervalId) return;
    S.auditPollIntervalId = window.setInterval(() => {
        if (S.view !== "audit") return;
        void loadAuditView({ quiet: true });
    }, AUDIT_VIEW_POLL_MS);
}

async function loadAuditView({ quiet = false } = {}) {
    if (S.auditBusy) return;
    S.auditBusy = true;
    // 静默轮询停留在当前页；显式刷新（按钮/首次进入）回到第 1 页（最新）。
    const page = quiet ? S.auditPage : 1;
    try {
        await loadAuditEvents({ quiet, page, preserveScroll: quiet });
        // 非首页的列表里没有最新事件，角标已读锚点需要单独取一次。
        if (page !== 1) await refreshAuditLatestEventTs();
        S.auditLoadedOnce = true;
        markAuditRead();
    } finally {
        S.auditBusy = false;
        renderAuditPager();
    }
}

function auditSubsystemLabel(subsystem) {
    const labels = {
        provider: "模型调用",
        task: "任务执行",
        web_api: "Web 接口",
        memory: "记忆处理",
    };
    return Object.prototype.hasOwnProperty.call(labels, subsystem) ? labels[subsystem] : String(subsystem || "未知来源");
}

async function refreshAuditLatestEventTs() {
    try {
        const latest = await ApiClient.getAuditEvents({ limit: 1 });
        const newest = String(latest?.items?.[0]?.timestamp || "");
        if (newest) S.auditLatestEventTs = newest;
    } catch {
        // 静默：锚点取不到时保持原值
    }
}

async function loadAuditEvents({ quiet = false, page = 1, preserveScroll = false } = {}) {
    const requested = Math.max(1, Math.floor(Number(page) || 1));
    try {
        const data = await ApiClient.getAuditEvents({
            limit: AUDIT_PAGE_SIZE,
            offset: (requested - 1) * AUDIT_PAGE_SIZE,
        });
        const items = Array.isArray(data.items) ? data.items : [];
        const total = Math.max(0, Number(data.total) || 0);
        const pageCount = Math.max(1, Math.ceil(total / AUDIT_PAGE_SIZE));
        // 事件被修剪/丢弃后当前页可能越界：回落到最后一页，避免空白页。
        if (total > 0 && requested > pageCount) {
            await loadAuditEvents({ quiet, page: pageCount, preserveScroll });
            return;
        }
        S.auditPage = requested;
        S.auditTotal = total;
        S.auditPageCount = pageCount;
        renderAuditEventList(items, { preserveScroll });
        renderAuditPager();
        if (requested === 1 && items.length) S.auditLatestEventTs = String(items[0]?.timestamp || "");
    } catch (error) {
        if (!quiet) {
            showToast({
                title: "审计事件加载失败",
                text: String(error?.message || ""),
                kind: "error",
                durationMs: 2600,
            });
        }
    }
}

async function goToAuditPage(page) {
    if (S.auditBusy) return;
    const target = Math.max(1, Math.floor(Number(page) || 1));
    if (target === S.auditPage) return;
    S.auditBusy = true;
    try {
        // 换页回到列表顶部（preserveScroll 为假）。
        await loadAuditEvents({ quiet: true, page: target });
    } finally {
        S.auditBusy = false;
        renderAuditPager();
    }
}

function auditPageSummary(page, pageCount, total) {
    if (!total) return "第 1/1 页 · 共 0 条";
    const current = Math.min(Math.max(1, Number(page) || 1), pageCount);
    const start = ((current - 1) * AUDIT_PAGE_SIZE) + 1;
    const end = Math.min(current * AUDIT_PAGE_SIZE, total);
    return `第 ${current}/${pageCount} 页 · 显示 ${start}-${end} / 共 ${total} 条`;
}

function renderAuditPager() {
    if (U.auditEventInfo) {
        U.auditEventInfo.textContent = auditPageSummary(S.auditPage, S.auditPageCount, S.auditTotal);
    }
    if (U.auditPagePrev) U.auditPagePrev.disabled = S.auditBusy || S.auditPage <= 1;
    if (U.auditPageNext) U.auditPageNext.disabled = S.auditBusy || S.auditPage >= S.auditPageCount;
}

function auditEventLevelClass(level) {
    if (level === "error") return "is-error";
    if (level === "warning") return "is-warning";
    return "";
}

function auditEventLevelLabel(level) {
    if (level === "error") return "错误";
    if (level === "warning") return "警告";
    return "信息";
}

// 日志时间统一渲染为浏览器所在系统的本地时间（YYYY-MM-DD HH:mm:ss），
// 事件本身带时区偏移的 ISO 串只用于角标 since 比较，不直接展示。
function formatAuditTimestamp(value) {
    const raw = String(value || "").trim();
    if (!raw) return "-";
    const parsed = new Date(raw);
    if (Number.isNaN(parsed.getTime())) return raw;
    const pad = (part) => String(part).padStart(2, "0");
    return `${parsed.getFullYear()}-${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())}`
        + ` ${pad(parsed.getHours())}:${pad(parsed.getMinutes())}:${pad(parsed.getSeconds())}`;
}

const AUDIT_EVENT_EXPAND_SELECTOR = "details.audit-event-expand";

function renderAuditEventCard(item = {}, { open = false } = {}) {
    // 原始日志：一行一条（时间 | 级别 | 来源 | 摘要），detail 可展开
    const level = String(item.level || "info");
    const timestamp = formatAuditTimestamp(item.timestamp);
    const source = auditSubsystemLabel(String(item.subsystem || "unknown"));
    const eventType = String(item.event_type || "");
    const summary = String(item.summary || "");
    const detail = item.detail;
    let detailHtml = "";
    if (detail && typeof detail === "object" && Object.keys(detail).length) {
        let pretty = "";
        try {
            pretty = JSON.stringify(detail, null, 2);
        } catch {
            pretty = String(detail);
        }
        detailHtml = `<details class="audit-event-expand"${open ? " open" : ""}><summary>详情</summary><pre class="audit-event-detail">${esc(pretty)}</pre></details>`;
    }
    return `<article class="audit-log-line ${auditEventLevelClass(level)}" data-audit-event-id="${esc(String(item.event_id || ""))}">
        <span class="audit-log-time">${esc(timestamp)}</span>
        <span class="audit-log-level">${esc(auditEventLevelLabel(level))}</span>
        <span class="audit-log-source">${esc(source)}</span>
        <span class="audit-log-summary">${esc(summary)}</span>
        ${eventType ? `<span class="audit-log-type">${esc(eventType)}</span>` : ""}
        ${detailHtml}
    </article>`;
}

function renderAuditEventList(items = [], { preserveScroll = false } = {}) {
    if (!U.auditEventList) return;
    // 静默轮询保留滚动位置，避免每 15s 把正在翻看旧日志的人弹回顶部；
    // 换页/显式刷新（preserveScroll 为假）回到列表顶部。
    const previousScrollTop = preserveScroll ? U.auditEventList.scrollTop : 0;
    // 展开态必须跟着 event_id 走：整表 innerHTML 重建会把已展开的「详情」收起，
    // 而一份 detail JSON 能有几万像素高，收起瞬间会把下方内容整体上提，
    // 数字 scrollTop 没变、眼里却是跳了一屏。
    const openEventIds = new Set(
        Array.from(U.auditEventList.querySelectorAll(`${AUDIT_EVENT_EXPAND_SELECTOR}[open]`))
            .map((node) => String(node.closest?.("[data-audit-event-id]")?.dataset.auditEventId || "").trim())
            .filter(Boolean)
    );
    U.auditEventList.innerHTML = items.map((item) => renderAuditEventCard(item, {
        open: openEventIds.has(String(item.event_id || "").trim()),
    })).join("");
    U.auditEventList.scrollTop = previousScrollTop;
}

// 未读角标：lastSeen 存 sessionStorage（tab 作用域）。
// 首访（无 lastSeen）以最新事件时间戳初始化，历史不点亮；打开审计视图即已读。

function renderAuditNavBadge(count = 0) {
    if (!U.auditNavBadge) return;
    const unread = Math.max(0, Number(count) || 0);
    U.auditNavBadge.textContent = unread > 99 ? "99+" : String(unread);
    U.auditNavBadge.hidden = unread <= 0;
}

function auditUnreadFromResponse(total) {
    return Math.max(0, Number(total) || 0);
}

function resolveAuditLastSeen(storedLastSeen, newestTimestamp) {
    // 首访语义：尚无 lastSeen 时锚定到最新事件时间戳（未读 0）；
    // 已有 lastSeen 原样保持。严格大于过滤由服务端 since 完成。
    return {
        lastSeen: String(storedLastSeen || "") || String(newestTimestamp || ""),
        unread: 0,
    };
}

function auditBadgeStateFromStorage() {
    return readSessionJson(AUDIT_LAST_SEEN_KEY) || null;
}

async function refreshAuditBadge() {
    try {
        const stored = auditBadgeStateFromStorage();
        const lastSeen = String(stored?.lastSeen || "");
        if (!lastSeen) {
            const latest = await ApiClient.getAuditEvents({ limit: 1 });
            const newest = String(latest?.items?.[0]?.timestamp || "");
            const resolved = resolveAuditLastSeen("", newest);
            writeSessionJson(AUDIT_LAST_SEEN_KEY, { lastSeen: resolved.lastSeen });
            renderAuditNavBadge(0);
            return;
        }
        const data = await ApiClient.getAuditEvents({ limit: 1, since: lastSeen });
        renderAuditNavBadge(auditUnreadFromResponse(data.total));
    } catch {
        // 静默：保持上一次角标状态
    }
}

function bindAuditBadge() {
    if (S.auditBadgePollIntervalId) return;
    S.auditBadgePollIntervalId = window.setInterval(() => {
        void refreshAuditBadge();
        // 版本红点搭同一拍：它读的是服务端台账（本地文件），不额外产生外网请求。
        void refreshUpdateStatus();
    }, AUDIT_BADGE_POLL_MS);
}

function markAuditRead() {
    const latest = S.auditLatestEventTs || "";
    writeSessionJson(AUDIT_LAST_SEEN_KEY, { lastSeen: latest });
    renderAuditNavBadge(0);
}

// 新版本提醒：红点只跟台账里的 `newer` 走。"从未检查"与"检查失败"都不亮 ——
// 把未知渲染成"已是最新"或凭空亮点，都会让用户无法区分这两种状态。
function renderUpdateNavDot(item) {
    if (!U.updateNavDot) return;
    U.updateNavDot.hidden = !Boolean(item?.newer);
}

function formatUpdateCheckedAt(value) {
    const raw = String(value || "").trim();
    if (!raw) return "从未";
    const stamp = new Date(raw);
    if (Number.isNaN(stamp.getTime())) return "未知";
    const month = String(stamp.getMonth() + 1).padStart(2, "0");
    const day = String(stamp.getDate()).padStart(2, "0");
    const time = stamp.toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
    return `${month}-${day} ${time}`;
}

const UPDATE_APPLY_OUTCOME_TEXT = {
    started: "升级执行中",
    upgrade_failed: "升级未完成：安装脚本非零退出",
    exit_refused: "升级未完成：服务拒绝退出",
    port_busy: "升级未完成：服务没退干净",
    port_unknown: "升级未完成：端口未知",
    not_this_service: "升级未完成：端口上没有本服务",
    interpreter_unhealthy: "升级未完成：本机解释器起不了子进程，服务未动",
    relaunch_failed: "升级未完成：服务未恢复",
};

// 检查失败的每一档各说一句各的话：只有"没通/超时"配得上"稍后再试"。结构性失败
// （这台设备没有 git、远端没有发布标签）重试多少次都是同一句谎话，用户会被留在"再点一次看看"里。
const UPDATE_CHECK_ERROR_TEXT = {
    git_missing: "这台设备找不着 git，发布页那条路也没读通。",
    remote_unreachable: "读不到 GitHub，稍后再试。",
    timeout: "远端读超时，稍后再试。",
    no_release_tag: "远端没有 vX.Y.Z 形状的发布标签。",
};

function updateCheckErrorText(item) {
    return UPDATE_CHECK_ERROR_TEXT[String(item?.error || "").trim()] || "读不到远端标签，稍后再试。";
}

function updateActionableHintText(item) {
    // 升不动的原因按档说话：开发检出与缺 git 是两件事，处置也不同。
    if (String(item?.actionable_lane || "").trim() === "dev_checkout") {
        return "这是完整历史的开发检出，应用内更新会把工作区从分支上切走（未推送提交留在原分支）。请用 git 自己升级；应用内更新面向浅克隆的装机设备。";
    }
    return "这台设备找不着 git，更新跑不起来：把 git 放回 PATH 后重启服务，再点「更新并重启」。";
}

function updateApplyOutcomeText(item) {
    // apply 端点回的是"已踢起执行体"，不是"升级成功"。执行体把终态写进结果文件，
    // 这里照实说，否则失败时界面永远停在"正在重启"。ok 与没有记录都不占这一行。
    const apply = item?.last_apply;
    const outcome = apply?.outcome;
    if (!outcome || outcome === "ok") return "";
    if (outcome === "started") {
        const stage = UPDATE_APPLY_STAGE_TEXT[String(apply?.stage || "").trim()] || "";
        return stage ? `升级执行中：${stage}` : "升级执行中";
    }
    return UPDATE_APPLY_OUTCOME_TEXT[outcome] || `升级未完成：${outcome}`;
}

function updateSettingsButtonTitle(item) {
    // 版本与"已是最新"常显在按钮右侧，title 只留那一行放不下的读数：检查时间、错误码、上次升级结果。
    const parts = [];
    const outcome = updateApplyOutcomeText(item);
    if (outcome) parts.push(outcome);
    if (!item?.has_ledger) {
        parts.push("还没查过远端标签；点「检查更新」立即查一次。");
    } else if (item.error) {
        parts.push(`上次检查失败：${item.error}${item.detail ? `（${item.detail}）` : ""}`);
    } else if (item.newer) {
        parts.push(`发现新版本 ${item.latest_tag}（当前 v${item.current_version}），点开看发布说明`);
    }
    // 主车道失败、发布页读到了：版本号是对的，但这一行要留下"为什么换了车道"的证据，
    // 否则 git 装坏了这类故障在界面上和正常状态长得一模一样。
    if (item?.degraded && item?.detail) parts.push(`主车道没读通，这一版读自发布页：${item.detail}`);
    if (item?.newer && item?.actionable === false) {
        parts.push(String(item?.actionable_lane || "").trim() === "dev_checkout"
            ? "开发检出请用 git 升级"
            : "本机更新车道跑不起来：git 不在 PATH 上");
    }
    if (item?.has_ledger) parts.push(`检查于 ${formatUpdateCheckedAt(item.checked_at)}`);
    const apply = item?.last_apply;
    const applyNote = apply && apply.outcome && apply.outcome !== "ok"
        ? ` · 上次升级 ${apply.outcome} ${formatUpdateCheckedAt(apply.at)}${apply.detail ? `：${apply.detail}` : ""}`
        : "";
    return parts.join(" · ") + applyNote;
}

function projectSettingsVersionText(item) {
    const current = String(item?.current_version || "").trim();
    if (!current) return "";
    if (item?.newer) {
        const latest = String(item?.latest_tag || "").trim();
        return latest ? `v${current} → ${latest}` : `v${current}`;
    }
    // "已是最新"只认"这次查成功了而且没有更新的版本"这一档：没查过与查失败仍只报版本号。
    // 分隔用中点而不是全角括号——括号那版实测 204px，超过这一行的 200px 预算会把按钮挤到第二行。
    const checkedClean = Boolean(item?.has_ledger) && !item?.error;
    return checkedClean ? `v${current} · 已是最新` : `v${current}`;
}

function projectSettingsCheckUpdateText(item) {
    // 有新版时这颗按钮换一档语义：点它是打开发布说明，不再重查；没有新版时才是"检查更新"。
    return item?.newer ? "查看新版本" : "检查更新";
}

function renderProjectSettingsUpdate(item) {
    if (U.projectSettingsCheckUpdate) U.projectSettingsCheckUpdate.title = updateSettingsButtonTitle(item);
    if (U.projectSettingsCheckUpdateLabel) {
        U.projectSettingsCheckUpdateLabel.textContent = projectSettingsCheckUpdateText(item);
    }
    if (U.projectSettingsVersion) {
        U.projectSettingsVersion.textContent = projectSettingsVersionText(item);
        U.projectSettingsVersion.classList.toggle("is-newer", Boolean(item?.newer));
    }
    if (U.projectSettingsCheckDot) U.projectSettingsCheckDot.hidden = !Boolean(item?.newer);
    renderUpdateConflictBlock(item);
}

async function refreshUpdateStatus() {
    try {
        const item = await ApiClient.getUpdateStatus();
        S.updateStatus = item || null;
    } catch {
        return;
    }
    renderUpdateNavDot(S.updateStatus);
    if (U.projectSettingsBackdrop && !U.projectSettingsBackdrop.hidden) {
        renderProjectSettingsUpdate(S.updateStatus);
        renderStarGuide();
    }
}

async function checkForUpdatesNow() {
    if (!U.projectSettingsCheckUpdate) return;
    U.projectSettingsCheckUpdate.disabled = true;
    try {
        const item = await ApiClient.checkUpdateNow();
        S.updateStatus = item || null;
        renderUpdateNavDot(item);
        renderProjectSettingsUpdate(item);
        if (item?.newer) {
            showToast({ title: "发现新版本", text: `${item.latest_tag}（当前 v${item.current_version}）`, kind: "info" });
        } else if (item?.error) {
            showToast({ title: "检查失败", text: updateCheckErrorText(item), kind: "warn" });
        }
    } catch (error) {
        showToast({ title: "检查失败", text: String(error?.message || error), kind: "error" });
    } finally {
        U.projectSettingsCheckUpdate.disabled = false;
    }
}

const UPDATE_APPLY_WATCH_INTERVAL_MS = 3000;
const UPDATE_APPLY_WATCH_TIMEOUT_MS = 11 * 60 * 1000;
let updateApplyWatchTimer = null;

function updateApplyTargetVersion(ref) {
    return String(ref || "").replace(/^v/, "").trim();
}

function stopUpdateApplyWatch() {
    if (updateApplyWatchTimer) {
        clearInterval(updateApplyWatchTimer);
        updateApplyWatchTimer = null;
    }
}

const UPDATE_APPLY_STAGE_TEXT = {
    requested: "已排入更新队列",
    preflight: "停机前检查本地改动与 uv",
    requesting_exit: "正在暂停进行中的对话与任务",
    waiting_exit: "等待服务退出",
    upgrading: "正在下载新版本并同步依赖",
    relaunching: "正在重新拉起服务",
    ok: "更新完成",
};

function updateApplyProgressText(apply, waitedSeconds) {
    // 执行体在服务停着的时段里仍会续写阶段记录，所以这里读到的可能是几秒前的
    // 阶段；秒数是页面自己从点击那刻起的。一个概念只放一个带标签的数：进度用
    // 页面的计时，执行体那句"已 42s"的 detail 不再叠上来。
    const stage = String(apply?.stage || "").trim();
    const label = UPDATE_APPLY_STAGE_TEXT[stage] || "正在更新";
    const seconds = Math.max(0, Math.floor(Number(waitedSeconds) || 0));
    return `${label} · 已等 ${seconds} 秒`;
}

function watchApplyUpdateFinish(targetVersion, { intervalMs = UPDATE_APPLY_WATCH_INTERVAL_MS, timeoutMs = UPDATE_APPLY_WATCH_TIMEOUT_MS } = {}) {
    // 确认框那句"服务回来本页会自动恢复"要真的做到：目标版本回来就自己刷新一次。
    // 停机期间 getUpdateStatus 会直接抛，吞掉继续等即可。
    const deadline = Date.now() + timeoutMs;
    const startedAt = Date.now();
    let lastApply = null;
    stopUpdateApplyWatch();
    showToast({ title: `更新到 v${targetVersion}`, text: updateApplyProgressText(null, 0), kind: "info", persistent: true, spin: true });
    updateApplyWatchTimer = setInterval(async () => {
        const waited = (Date.now() - startedAt) / 1000;
        if (Date.now() > deadline) {
            stopUpdateApplyWatch();
            showToast({ title: "更新未完成", text: `服务没在预期时间内回到 v${targetVersion}，请看 .g3ku/logs/update-apply.log。`, kind: "error", persistent: true });
            return;
        }
        let item = null;
        try {
            item = await ApiClient.getUpdateStatus();
        } catch {
            // 服务正在停机窗口里：阶段读数停在最后一次成功获取的那一步。
            showToast({ title: `更新到 v${targetVersion}`, text: updateApplyProgressText(lastApply, waited), kind: "info", persistent: true, spin: true });
            return;
        }
        if (!item) return;
        lastApply = item.last_apply || lastApply;
        const outcome = String(item.last_apply?.outcome || "");
        if (outcome && outcome !== "ok" && outcome !== "started") {
            stopUpdateApplyWatch();
            const stageLabel = UPDATE_APPLY_STAGE_TEXT[String(item.last_apply?.stage || "")] || "";
            showToast({
                title: "更新未完成",
                text: `${item.last_apply?.detail || `执行体停在 ${outcome}`}${stageLabel ? ` · 停在${stageLabel}` : ""}`,
                kind: "error",
                persistent: true,
            });
            void refreshUpdateStatus();
            return;
        }
        if (outcome === "ok" && updateApplyTargetVersion(item.current_version) === targetVersion) {
            stopUpdateApplyWatch();
            showToast({ title: `已更新到 v${targetVersion}`, text: "正在刷新页面。", kind: "success" });
            window.location.reload();
            // reload() 立刻返回：不 return 的话下面那句进度 toast 会把成功提示盖掉。
            return;
        }
        showToast({ title: `更新到 v${targetVersion}`, text: updateApplyProgressText(item.last_apply, waited), kind: "info", persistent: true, spin: true });
    }, intervalMs);
}

let updateReleaseRequestSeq = 0;
// 提示那句写在 HTML 里，这里只把它读来当底稿：弹窗只在"这台设备现在升不动"时改它，
// 关掉换回原句。句子抄两份进 JS 迟早会和页面上那句分叉。
const UPDATE_RELEASE_HINT_DEFAULT_TEXT = U.updateReleaseHint ? U.updateReleaseHint.textContent : "";

function isUpdateReleaseOpen() {
    return !!U.updateReleaseBackdrop && !U.updateReleaseBackdrop.hidden;
}

function closeUpdateReleaseDialog({ restoreFocus = true } = {}) {
    if (!U.updateReleaseBackdrop || U.updateReleaseBackdrop.hidden) return false;
    // 关掉或换一版之后，还在路上的那次读取不许回填。
    updateReleaseRequestSeq += 1;
    U.updateReleaseBackdrop.hidden = true;
    U.updateReleaseBackdrop.classList.remove("is-open");
    if (U.updateReleaseApply) U.updateReleaseApply.disabled = false;
    if (U.updateReleaseCancel) U.updateReleaseCancel.disabled = false;
    if (U.updateReleaseHint) U.updateReleaseHint.textContent = UPDATE_RELEASE_HINT_DEFAULT_TEXT;
    if (restoreFocus) U.projectSettingsCheckUpdate?.focus?.();
    return true;
}

function setUpdateReleaseNotes(text, { unavailable = false } = {}) {
    if (!U.updateReleaseNotes) return;
    U.updateReleaseNotes.textContent = text;
    U.updateReleaseNotes.classList.toggle("is-unavailable", Boolean(unavailable));
}

function setUpdateReleaseManualLink(url) {
    if (!U.updateReleaseManualLink) return;
    // href 是服务端台账带来的值，这里只按协议放行：读不出一个能点的绝对地址就不递链接，
    // 因为「点了停在原页」比没有这一枚更像界面坏了。
    const href = String(url || "").trim();
    const usable = /^https?:\/\//i.test(href);
    U.updateReleaseManualLink.hidden = !usable;
    U.updateReleaseManualLink.href = usable ? href : "#";
}

async function loadUpdateReleaseNotes(tag, requestSeq) {
    // 只认最后一次打开的请求：慢网络下先点开的那一页不许盖掉后点开的那一页。
    const stillCurrent = () => isUpdateReleaseOpen() && requestSeq === updateReleaseRequestSeq;
    try {
        const notes = await ApiClient.getUpdateReleaseNotes(tag);
        if (!stillCurrent()) return;
        const body = String(notes?.body || "").trim();
        if (body) {
            setUpdateReleaseNotes(body);
            return;
        }
        setUpdateReleaseNotes("读不到这一版的发布说明，可以直接更新，或到 GitHub 发布页查看。", { unavailable: true });
    } catch {
        if (!stillCurrent()) return;
        setUpdateReleaseNotes("读不到这一版的发布说明，可以直接更新，或到 GitHub 发布页查看。", { unavailable: true });
    }
}

function openUpdateReleaseDialog() {
    if (!U.updateReleaseBackdrop) return;
    const item = S.updateStatus || {};
    const tag = String(item.latest_tag || "").trim();
    if (U.updateReleaseTitle) U.updateReleaseTitle.textContent = tag ? `新版本 ${tag}` : "新版本";
    setUpdateReleaseManualLink(item.release_url);
    setUpdateReleaseNotes("正在读取发布说明…");
    // 报出去的这一版必须是这台设备升得上去的那一版：升不动时不给那颗按钮，而是说一句
    // 能照着做的真话。放行下去只会让用户白等一次停机再收到 upgrade_failed。
    const actionable = item.actionable !== false;
    if (U.updateReleaseApply) U.updateReleaseApply.disabled = !actionable;
    if (U.updateReleaseHint) {
        U.updateReleaseHint.textContent = actionable
            ? UPDATE_RELEASE_HINT_DEFAULT_TEXT
            : updateActionableHintText(item);
    }
    if (U.updateReleaseCancel) U.updateReleaseCancel.disabled = false;
    U.updateReleaseBackdrop.hidden = false;
    U.updateReleaseBackdrop.classList.add("is-open");
    window.requestAnimationFrame(() => U.updateReleaseDialog?.focus?.());
    const requestSeq = ++updateReleaseRequestSeq;
    void loadUpdateReleaseNotes(tag, requestSeq);
}

async function applyUpdateFromReleaseDialog() {
    const item = S.updateStatus || {};
    const tag = String(item.latest_tag || "").trim();
    if (U.updateReleaseApply) U.updateReleaseApply.disabled = true;
    if (U.updateReleaseCancel) U.updateReleaseCancel.disabled = true;
    try {
        const result = await ApiClient.applyUpdate({ ref: tag, pause_running_work: true });
        const target = updateApplyTargetVersion(result?.ref || tag);
        closeUpdateReleaseDialog({ restoreFocus: false });
        showToast({ title: "正在重启", text: "服务回来本页会自动恢复。", kind: "info", persistent: true });
        if (target) watchApplyUpdateFinish(target);
    } catch (error) {
        // 失败还留在这一页：用户能重试，也能看到后端拒绝的原话。
        if (U.updateReleaseApply) U.updateReleaseApply.disabled = false;
        if (U.updateReleaseCancel) U.updateReleaseCancel.disabled = false;
        showToast({ title: "更新未启动", text: String(error?.message || error), kind: "error" });
    }
}

function handleCheckUpdateClick() {
    if (S.updateStatus?.newer) {
        openUpdateReleaseDialog();
        return;
    }
    void checkForUpdatesNow();
}

function bindUpdateNotice() {
    U.projectSettingsCheckUpdate?.addEventListener("click", () => handleCheckUpdateClick());
    U.updateReleaseCancel?.addEventListener("click", () => closeUpdateReleaseDialog());
    U.updateReleaseApply?.addEventListener("click", () => void applyUpdateFromReleaseDialog());
    U.updateReleaseBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.updateReleaseBackdrop) closeUpdateReleaseDialog();
    });
}

function bindMemoryCardToggles() {
    if (U.memoryQueueList instanceof HTMLElement) {
        U.memoryQueueList.querySelectorAll("details[data-memory-card='queue']").forEach((card) => {
            if (!(card instanceof HTMLDetailsElement)) return;
            if (card.dataset.memoryToggleBound === "1") return;
            card.dataset.memoryToggleBound = "1";
            card.addEventListener("toggle", () => {
                setMemoryCardExpanded("queue", card.dataset.memoryKey || "", card.open);
            });
        });
    }
    if (U.memoryProcessedList instanceof HTMLElement) {
        U.memoryProcessedList.querySelectorAll("details[data-memory-card='processed']").forEach((card) => {
            if (!(card instanceof HTMLDetailsElement)) return;
            if (card.dataset.memoryToggleBound === "1") return;
            card.dataset.memoryToggleBound = "1";
            card.addEventListener("toggle", () => {
                setMemoryCardExpanded("processed", card.dataset.memoryKey || "", card.open);
            });
        });
    }
}

// 队列卡片正文固定显示两行（.memory-card-queue .memory-card-body 的 line-clamp），
// 这里的长度只是进 DOM 的上限，截断出的省略号落在两行之外。
const MEMORY_QUEUE_BODY_CHARS = 220;

function switchView(view) {
    const map = { ceo: U.viewCeo, tasks: U.viewTasks, skills: U.viewSkills, tools: U.viewTools, stickers: U.viewStickers, memory: U.viewMemory, models: U.viewModels, external: U.viewExternal, sandbox: U.viewSandbox, audit: U.viewAudit, "task-details": U.viewTaskDetails };
    const navView = view === "task-details" ? "tasks" : view;
    const leavingTaskDetails = view !== "task-details" && !!U.viewTaskDetails?.classList.contains("active");
    if (view !== "task-details" && typeof taskProcessesClose === "function") taskProcessesClose();
    if (view !== "ceo") ceoBgJobsClose();
    // 任务卡菜单只属于大厅网格：切走后网格只是被隐藏，不清理会在切回来时自己弹开。
    if (view !== "tasks" && typeof closeTaskMenusOnViewLeave === "function") closeTaskMenusOnViewLeave(view);
    S.view = navView;
    // 沙箱页按需加载：首次进入才挂 iframe，避免主界面一打开就多一份轮询。
    if (view === "sandbox" && U.sandboxFrame && U.sandboxFrame.getAttribute("src") === "about:blank") {
        U.sandboxFrame.setAttribute("src", "/sandbox.html");
    }
    U.nav.forEach((btn) => btn.classList.toggle("active", btn.dataset.view === navView));
    Object.entries(map).forEach(([key, el]) => {
        if (!el) return;
        const active = key === view;
        el.classList.toggle("active", active);
        el.style.display = active ? "" : "none";
    });
    if (view === "task-details" && typeof taskProcessesRefresh === "function") {
        window.setTimeout(() => {
            if (!U.viewTaskDetails?.classList.contains("active")) return;
            void taskProcessesRefresh({ quiet: true });
        }, 0);
    }
    if (view !== "task-details") {
        // 离开详情视图属于主动关闭，必须摘掉 onclose 防止触发重连。
        // 同时掐掉树加载尾巴：分块整树加载、分支重同步、快照自愈全部失效，
        // 避免回到任务大厅后剩余的树请求与整树 DOM 重建继续阻塞主线程。
        if (typeof cancelTaskTreeLoading === "function") cancelTaskTreeLoading();
        if (leavingTaskDetails) {
            // 立即掐掉详情 live 流，拆除期间不允许 live 事件继续改驻留状态/DOM。
            closeTaskDetailWs();
            // 详情退出的重步骤（视图状态捕获、大 DOM 拆除、持久化调度）推迟到下一个
            // 宏任务，时序上对齐"侧栏绕行两跳回大厅"：点击帧只做视图切换与大厅请求
            // （两者发起的请求完全一致：/api/tasks、/api/ws/tasks、worker-status），
            // 大片冷内存的集中触碰挪到下一帧，不再与大厅重绘、WS 重连同帧叠加。
            // 卸载语义见 releaseTaskDetailRetainedState：重开任务整包重载，无可见状态损失。
            window.setTimeout(() => {
                // 快速来回切换：用户已重新进入详情视图，本次拆除整体作废，状态留给新视图。
                if (U.viewTaskDetails?.classList.contains("active")) return;
                stashTaskDetailViewState();
                setTaskTokenStatsOpen(false);
                clearAgentSelection({ rerender: false });
                scheduleTaskDetailSessionPersist();
                if (typeof releaseTaskDetailRetainedState === "function") releaseTaskDetailRetainedState();
            }, 0);
        } else {
            stashTaskDetailViewState();
            setTaskTokenStatsOpen(false);
            clearAgentSelection({ rerender: false });
            closeTaskDetailWs();
            scheduleTaskDetailSessionPersist();
            // 卸载详情驻留大状态与 DOM（见 releaseTaskDetailRetainedState 注释）：
            // 降低标签页驻留内存，减轻内存吃紧机器上整页被裁剪换出造成的冻结。
            if (typeof releaseTaskDetailRetainedState === "function") releaseTaskDetailRetainedState();
        }
    }
    if (view === "tasks") {
        void loadTasks();
        initTasksWs();
        if (typeof ensureTaskListVisibleReconcile === "function") ensureTaskListVisibleReconcile();
    } else {
        closeTasksWs();
    }
    if (navView === "tasks" && typeof startTaskWorkerStatusPolling === "function") {
        startTaskWorkerStatusPolling();
    } else if (typeof stopTaskWorkerStatusPolling === "function") {
        stopTaskWorkerStatusPolling();
    }
    if (view !== "memory" && S.memoryNotePreview.open) closeMemoryNotePreview();
    if (view !== "memory" && S.memoryDetailPreview.open) closeMemoryDetailPreview();
    if (view !== "memory" && S.memoryBrowser.open) closeMemoryBrowser();
    if (view === "memory") startMemoryViewAutoRefresh();
    else stopMemoryViewAutoRefresh();
    if (view === "skills") void loadSkills();
    if (view === "tools") void loadTools();
    if (view === "stickers") void loadStickerView();
    if (view === "memory") {
        if (!S.memoryLoadedOnce) void loadMemoryView();
        else void loadMemoryView({ quiet: true });
    }
    if (view === "models") void loadModels();
    if (view === "external") void loadExternalApiView();
    if (view === "audit") startAuditViewAutoRefresh();
    else stopAuditViewAutoRefresh();
    if (view === "audit") {
        if (!S.auditLoadedOnce) void loadAuditView();
        else void loadAuditView({ quiet: true });
    }
}

function openSandboxViewForSession(sessionId) {
    const frame = U.sandboxFrame;
    if (frame) {
        const query = sessionId ? `?session=${encodeURIComponent(sessionId)}` : "";
        frame.setAttribute("src", `/sandbox.html${query}`);
    }
    switchView("sandbox");
}

function notifySandboxSessionModeChanged(sessionId) {
    try {
        // 沙箱页是同源 iframe；档位在输入区面板里改掉时，让它重读一次而不是停在旧状态。
        U.sandboxFrame?.contentWindow?.postMessage(
            { type: "negi-sandbox-refresh", sessionId: String(sessionId || "") },
            window.location.origin,
        );
    } catch (error) {
        void error;
    }
}

function toggleTheme() {
    const html = document.documentElement;
    const theme = html.getAttribute("data-theme") === "light" ? "dark" : "light";
    html.setAttribute("data-theme", theme);
    try {
        // 沙箱页是同源 iframe，主题不会跟着继承，切主题时主动通知一声。
        U.sandboxFrame?.contentWindow?.postMessage({ type: "negi-theme", theme }, window.location.origin);
    } catch (error) {
        // 跨源或还没挂载都无所谓：iframe 自己会按父页属性初始化。
    }
    syncThemeToggleIcons();
    updateThemeToggleA11y();
    writeStoredUiPreference(THEME_KEY, theme);
}

function bindCeoModelRetryFloat() {
    document.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;
        if (event.target.closest("#ceo-model-retry-pill")) {
            // 浮标是 button，但父级是 pointer-events:none 的浮层容器，默认聚焦路径
            // 不变；这里只接管显隐，别让点击顺手提交表单。
            event.preventDefault();
            toggleCeoModelRetryFloat();
            return;
        }
        // 点浮窗自己（选文字、滚动）不收起，点别处才收。
        if (event.target.closest("#ceo-model-retry-popover")) return;
        setCeoModelRetryFloatOpen(false);
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        if (U.ceoModelRetryPopover?.hidden) return;
        setCeoModelRetryFloatOpen(false);
    });
    // 视口变了浮窗还开着：重新按浮标锚一次，别让它挂在旧坐标上。
    window.addEventListener("resize", () => {
        if (U.ceoModelRetryPopover && !U.ceoModelRetryPopover.hidden) positionCeoModelRetryPopover();
    });
}

function bindTaskNodeModelRetryFloat() {
    document.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;
        if (event.target.closest("#task-node-model-retry-pill")) {
            // pill 在详情抽屉里：只接管显隐，别让点击冒泡触发外层折叠/切换。
            event.preventDefault();
            event.stopPropagation();
            toggleTaskNodeModelRetryFloat();
            return;
        }
        if (event.target.closest("#task-node-model-retry-popover")) return;
        if (U.taskNodeModelRetryPopover && !U.taskNodeModelRetryPopover.hidden) {
            setTaskNodeModelRetryFloatOpen(false);
        }
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        if (!U.taskNodeModelRetryPopover || U.taskNodeModelRetryPopover.hidden) return;
        setTaskNodeModelRetryFloatOpen(false);
    });
    window.addEventListener("resize", () => {
        if (U.taskNodeModelRetryPopover && !U.taskNodeModelRetryPopover.hidden) {
            positionTaskNodeModelRetryPopover();
        }
    });
}

function bindModelRetryToastExpansion() {
    document.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;
        const retryToast = event.target.closest(".model-retry-toast");
        if (retryToast) toggleModelRetryToastExpanded(retryToast);
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        if (!(event.target instanceof Element)) return;
        const retryToast = event.target.closest(".model-retry-toast");
        if (!retryToast) return;
        event.preventDefault();
        toggleModelRetryToastExpanded(retryToast);
    });
}

const THEME_KEY = "g3ku.ui.theme.v1";

function readStoredUiPreference(key) {
    try {
        return window.localStorage.getItem(key);
    } catch (error) {
        return null;
    }
}

function writeStoredUiPreference(key, value) {
    try {
        window.localStorage.setItem(key, value);
    } catch (error) {
        // 隐私模式或存储不可用：偏好退化为本次会话内有效。
    }
}

const CEO_SESSION_ORDER_KEY = "g3ku.ui.ceo.session-order.v1";

const CEO_SESSION_PIN_KEY = "g3ku.ui.ceo.session-pin.v1";

const CEO_CHANNEL_ORDER_KEY = "g3ku.ui.ceo.channel-order.v1";

const CEO_CHANNEL_COLLAPSE_KEY = "g3ku.ui.ceo.channel-collapse.v1";

function readStoredCeoChannelCollapse() {
    try {
        const parsed = JSON.parse(readStoredUiPreference(CEO_CHANNEL_COLLAPSE_KEY) || "[]");
        if (!Array.isArray(parsed)) return [];
        return [...new Set(parsed.map((id) => String(id || "").trim()).filter(Boolean))];
    } catch (error) {
        return [];
    }
}

function isCeoChannelCollapsed(channelId) {
    const key = String(channelId || "").trim();
    if (!key) return false;
    return (Array.isArray(S.ceoChannelCollapsed) ? S.ceoChannelCollapsed : []).includes(key);
}

function ceoChannelGroupSessionIds(channelId) {
    const key = String(channelId || "").trim();
    const ids = (Array.isArray(S.ceoChannelGroups) ? S.ceoChannelGroups : [])
        .filter((group) => String(group?.channel_id || "").trim() === key)
        .flatMap((group) => (Array.isArray(group?.items) ? group.items : []))
        .map((item) => String(item?.session_id || "").trim())
        .filter(Boolean);
    return new Set(ids);
}

function toggleCeoChannelCollapse(channelId) {
    const key = String(channelId || "").trim();
    if (!key) return false;
    const wasCollapsed = isCeoChannelCollapsed(key);
    const nextCollapsed = wasCollapsed
        ? S.ceoChannelCollapsed.filter((id) => id !== key)
        : [...(Array.isArray(S.ceoChannelCollapsed) ? S.ceoChannelCollapsed : []), key];
    S.ceoChannelCollapsed = nextCollapsed;
    writeStoredUiPreference(CEO_CHANNEL_COLLAPSE_KEY, JSON.stringify(nextCollapsed));
    if (!wasCollapsed && S.ceoSelectedSessionIds instanceof Set) {
        // 折叠把行从界面上拿走，多选作用集跟着退出，否则「删除 N 个」会数到看不见的会话。
        const hiddenIds = ceoChannelGroupSessionIds(key);
        S.ceoSelectedSessionIds = new Set([...S.ceoSelectedSessionIds].filter((id) => !hiddenIds.has(id)));
    }
    renderCeoSessions();
    return !wasCollapsed;
}

function syncThemeToggleIcons() {
    const dark = document.documentElement.getAttribute("data-theme") !== "light";
    const darkIcon = U.theme?.querySelector(".dark-icon");
    const lightIcon = U.theme?.querySelector(".light-icon");
    if (darkIcon) darkIcon.style.display = dark ? "block" : "none";
    if (lightIcon) lightIcon.style.display = dark ? "none" : "block";
}

function updateThemeToggleA11y() {
    if (!U.theme) return;
    const label = document.documentElement.getAttribute("data-theme") === "light" ? "切换到深色主题" : "切换到亮色主题";
    U.theme.setAttribute("aria-label", label);
    U.theme.setAttribute("title", label);
}

function initializeTheme() {
    const theme = readStoredUiPreference(THEME_KEY) === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", theme);
    syncThemeToggleIcons();
    updateThemeToggleA11y();
}

// 设置里的两行档位共用一套控件逻辑：拖动条与数字格是同一个倍数的两个入口，行与行的差别
// 只在落点（缩放写窗口，字号写阅读面变量）、默认档、存档键与拖动条两端。
// 两端之内分段线性，100% 落在轨道正中：缩放行 50→100→250，字号行 10→100→300。
// 两端同时是该行档位的上下限，数字格与拖动条共用，填越界值按端值收。
const SCALE_LOW_END = 0.1;
const SCALE_HIGH_END = 3;
const ZOOM_LOW_END = 0.5;
const ZOOM_HIGH_END = 2.5;
const SCALE_NEUTRAL = 1;
const SCALE_POS_CENTER = 50;

function normalizeScale(raw, fallback, lowEnd = 0, highEnd = Infinity) {
    const text = String(raw ?? "").trim();
    // 空串要当"没设过"：清空的数字格读出来就是空串，而 Number("") 是 0。
    if (!text) return fallback;
    const value = Number(text);
    if (!Number.isFinite(value) || value <= 0) return fallback;
    return Math.round(Math.min(highEnd, Math.max(lowEnd, value)) * 100) / 100;
}

// 数字格里那格是百分数（110 = 1.1 倍）；非正数或空一律算没填，交回调用方保留原值。
function parseScalePercent(raw) {
    const text = String(raw ?? "").trim();
    if (!text) return null;
    const percent = Number(text);
    if (!Number.isFinite(percent) || percent <= 0) return null;
    return percent / 100;
}

function scaleToPosition(raw, lowEnd = SCALE_LOW_END, highEnd = SCALE_HIGH_END) {
    const value = Math.min(highEnd, Math.max(lowEnd, Number(raw)));
    return value <= SCALE_NEUTRAL
        ? ((value - lowEnd) / (SCALE_NEUTRAL - lowEnd)) * SCALE_POS_CENTER
        : SCALE_POS_CENTER
            + ((value - SCALE_NEUTRAL) / (highEnd - SCALE_NEUTRAL)) * SCALE_POS_CENTER;
}

function positionToScale(raw, fallback, lowEnd = SCALE_LOW_END, highEnd = SCALE_HIGH_END) {
    const pos = Number(raw);
    if (!Number.isFinite(pos)) return fallback;
    return pos <= SCALE_POS_CENTER
        ? lowEnd + (pos / SCALE_POS_CENTER) * (SCALE_NEUTRAL - lowEnd)
        : SCALE_NEUTRAL
            + ((pos - SCALE_POS_CENTER) / SCALE_POS_CENTER) * (highEnd - SCALE_NEUTRAL);
}

function createScaleRow({
    range,
    shell,
    value,
    storageKey,
    fallback,
    lowEnd = SCALE_LOW_END,
    highEnd = SCALE_HIGH_END,
    write,
    onCommit,
}) {
    let current = fallback;

    function notify() {
        if (typeof onCommit === "function") onCommit();
    }

    function paint(scale, pos) {
        current = scale;
        if (value) value.value = String(Math.round(scale * 100));
        // 轨道填充与印着档位名的指针都得知道指针停在几成：CSS 画不出"到指针为止"的填充，
        // 也画不出跟着指针走的文字，所以把这个比例写成变量挂在壳上（两者都是壳的子节点）。
        const frac = Math.round((pos / 100) * 10000) / 10000;
        shell?.style?.setProperty?.("--scale-range-frac", String(frac));
        write(scale);
    }

    function render(scale) {
        const pos = Math.round(scaleToPosition(scale, lowEnd, highEnd) * 100) / 100;
        if (range) range.value = String(pos);
        // 填充跟着指针实际落到的那一格走：滑条按 step 会把值收进自己的网格，
        // 读回来的才是指针真正停下的位置，按它上色才不会差出半格。
        const shown = range ? Number(range.value) : pos;
        paint(scale, Number.isFinite(shown) ? shown : pos);
    }

    function apply(raw) {
        const scale = normalizeScale(raw, fallback, lowEnd, highEnd);
        render(scale);
        return scale;
    }

    // 从滑条读数：指针停在哪儿就按哪儿算，只把倍率取整，不动指针。
    function commitSlider() {
        const pos = Number(range.value);
        if (range.value === "" || !Number.isFinite(pos)) return current;
        const scale = normalizeScale(positionToScale(pos, fallback, lowEnd, highEnd), fallback, lowEnd, highEnd);
        paint(scale, pos);
        return scale;
    }

    function initialize() {
        const stored = readStoredUiPreference(storageKey);
        const scale = apply(stored ? stored : fallback);
        notify();
        return scale;
    }

    function bind() {
        // 滑条自己是指针的权威：input 与 change 都只按 1% 取整读值，绝不把取整后的位置写回
        // 滑条——写回会让指针退回上一格，键盘每按一次都被弹回原地（实测 Home 后连按 6 次不动）。
        range?.addEventListener("input", () => {
            commitSlider();
        });
        range?.addEventListener("change", () => {
            const scale = commitSlider();
            // 视口测量与圆点几何只在松手/按键落定这一次重量，不挂在每一帧上。
            notify();
            writeStoredUiPreference(storageKey, String(scale));
        });
        value?.addEventListener("change", () => {
            const typed = parseScalePercent(value.value);
            if (typed === null) {
                // 非正数与空串不改档位，也不落盘：把那格刷回当前值，别留下一个与实际不符的数字。
                render(current);
                return;
            }
            const scale = apply(typed);
            notify();
            writeStoredUiPreference(storageKey, String(scale));
        });
    }

    return { apply, bind, commitSlider, initialize, paint, render, current: () => current };
}

// WebView2 在页面脚本之前就注入 chrome.webview；pywebview 自己的 window.pywebview 要等
// 导航完成才注入，所以「是不是桌面壳」只能看前者，不能等后者。
function desktopShellReady() {
    return Boolean(window.chrome && window.chrome.webview);
}

function desktopShellZoomApi() {
    const api = window.pywebview && window.pywebview.api;
    return api && typeof api.set_window_zoom === "function" ? api : null;
}

const ZOOM_KEY = "g3ku.ui.zoom.v1";
// 缩放改的是整个界面的大小，两条轨各有各的落点：桌面壳写 WebView2 的宿主 ZoomFactor
// （原生缩放，视口跟着变，页面按新视口重排），起点与 g3ku/shells/desktop.py 的
// DEFAULT_ZOOM_FACTOR 同档；浏览器没有可写的宿主缩放，写 body 的 CSS zoom，并把倍数同步进
// --ui-zoom 让满视口的锚点反除——CSS zoom 不带动视口，不反除就会放大溢出、缩小留白。
const ZOOM_DEFAULT_DESKTOP = 0.9;
const ZOOM_DEFAULT_BROWSER = 1;

let pendingDesktopZoom = null;
let desktopZoomFrame = false;

function writeDesktopZoom(scale) {
    pendingDesktopZoom = scale;
    if (desktopZoomFrame) return;
    desktopZoomFrame = true;
    const flush = () => {
        desktopZoomFrame = false;
        const next = pendingDesktopZoom;
        pendingDesktopZoom = null;
        const api = desktopShellZoomApi();
        if (api === null || next === null) return;
        try {
            const result = api.set_window_zoom(next);
            if (result && typeof result.catch === "function") result.catch(() => {});
        } catch (_) {
            // 桥没接上时窗口仍按壳的默认比例显示；下次改档会再试。
        }
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(flush);
    else flush();
}

function writeWindowZoom(scale) {
    if (desktopShellReady()) {
        writeDesktopZoom(scale);
        return;
    }
    if (!document.body?.style) return;
    document.documentElement?.style?.setProperty?.("--ui-zoom", String(scale));
    document.body.style.zoom = String(scale);
}

function syncZoomLayout() {
    // 宿主缩放自己会触发 resize；浏览器轨的 CSS zoom 不会，依赖视口测量的视图要自己重算一次。
    if (!desktopShellReady() && typeof window.dispatchEvent === "function" && typeof Event === "function") {
        window.dispatchEvent(new Event("resize"));
    }
    if (typeof syncCeoFlowUsageWidths === "function") syncCeoFlowUsageWidths();
    if (typeof syncCeoFlowDotGeometry === "function") syncCeoFlowDotGeometry();
}

const zoomRow = createScaleRow({
    range: U.zoom,
    shell: U.zoomShell,
    value: U.zoomValue,
    storageKey: ZOOM_KEY,
    fallback: desktopShellReady() ? ZOOM_DEFAULT_DESKTOP : ZOOM_DEFAULT_BROWSER,
    lowEnd: ZOOM_LOW_END,
    highEnd: ZOOM_HIGH_END,
    write: writeWindowZoom,
    onCommit: syncZoomLayout,
});

const READING_SCALE_KEY = "g3ku.ui.reading-scale.v1";
// 字号乘会话阅读面的全部文字（气泡与 markdown 正文、中途输出、阶段/轮次标题、工具卡
// 标签与详情、节点详情的消息正文、记忆正文），控件与页面框架不跟，所以它是界面缩放
// 之外的第二个旋钮。默认 1.1：比基线大两号，每号 5%。
const READING_SCALE_DEFAULT = 1.1;

// 阅读面文字变高后，已展开流程框的引导线长度与圆点几何都会过期：按当前 DOM 重量一次，
// 不等下一次重绘。折叠框与没有流程行的会话会被 syncCeoFlowGuideLength 自己跳过。
function syncOpenCeoFlowGeometry() {
    document.querySelectorAll?.(".interaction-flow[open]")?.forEach?.((flow) => {
        const list = flow?.querySelector?.(".interaction-flow-list");
        if (list) syncCeoFlowGuideLength({ flowEl: flow, listEl: list });
    });
}

function syncReadingTextGeometry() {
    // 圆点必须先量：引导线的 top 读的就是 --ceo-flow-dot-y，先量线后移点时，
    // 线的长度是按旧圆心定下的，线尾会正好差一个墨迹中线的位移。
    if (typeof syncCeoFlowUsageWidths === "function") syncCeoFlowUsageWidths();
    if (typeof syncCeoFlowDotGeometry === "function") syncCeoFlowDotGeometry();
    syncOpenCeoFlowGeometry();
}

// 引导线长度是一段像素快照，字号、展开、流式长高、窗口换行都会让它过期。观察列表盒子的
// 尺寸，任何一次变化都在下一帧重量，不依赖每个调用方都记得补一次（字号档位、视图切回
// 可见时同样会走到这里）。盒子本身不变时（列表已达滚动封顶）线本来就封在可见底边。
const CEO_FLOW_RESIZE_OBSERVED = new WeakSet();
let ceoFlowResizeObserver = null;
let ceoFlowGeometryQueued = false;

function scheduleCeoFlowGeometrySync() {
    if (ceoFlowGeometryQueued) return;
    ceoFlowGeometryQueued = true;
    // 布尔闸而不是存 rAF 句柄：同步实现的帧调度（测试桩）里句柄要在回调之后才拿得到，
    // 存句柄会让下一轮永远被当成"已排队"。
    const run = () => {
        ceoFlowGeometryQueued = false;
        syncReadingTextGeometry();
    };
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
    else run();
}

function observeCeoFlowResize(turn) {
    const list = turn?.listEl;
    if (!(list instanceof HTMLElement) || CEO_FLOW_RESIZE_OBSERVED.has(list)) return;
    if (typeof ResizeObserver !== "function") return;
    if (!ceoFlowResizeObserver) {
        ceoFlowResizeObserver = new ResizeObserver(() => scheduleCeoFlowGeometrySync());
    }
    CEO_FLOW_RESIZE_OBSERVED.add(list);
    ceoFlowResizeObserver.observe(list);
}

function writeReadingScale(scale) {
    document.documentElement?.style?.setProperty?.("--reading-font-scale", String(scale));
}

const readingScaleRow = createScaleRow({
    range: U.readingScale,
    shell: U.readingScaleShell,
    value: U.readingScaleValue,
    storageKey: READING_SCALE_KEY,
    fallback: READING_SCALE_DEFAULT,
    write: writeReadingScale,
    onCommit: syncReadingTextGeometry,
});

function initializeScaleRows() {
    zoomRow.initialize();
    readingScaleRow.initialize();
    // 壳里的桥在页面脚本之后才建好；就绪事件到了再按当前档位调一次，
    // 否则启动时那次调用会落在还没有 api 的 window.pywebview 上。api 已就绪时不必重放。
    if (desktopShellReady() && desktopShellZoomApi() === null && typeof window.addEventListener === "function") {
        window.addEventListener("pywebviewready", () => writeDesktopZoom(zoomRow.current()));
    }
}

function bindScaleRows() {
    zoomRow.bind();
    readingScaleRow.bind();
}

function initializeUiPreferences() {
    // 本模块会被 tests/resources 的 vm 桩环境直接求值，那里没有 documentElement。
    if (!document.documentElement) return;
    initializeTheme();
    initializeScaleRows();
    S.ceoSessionOrder = readStoredCeoSessionOrder();
    S.ceoSessionPinned = readStoredCeoSessionPin();
    S.ceoChannelOrder = readStoredCeoChannelOrder();
    S.ceoChannelCollapsed = readStoredCeoChannelCollapse();
    if (typeof restoreCeoSessionUnreadState === "function") restoreCeoSessionUnreadState();
}

function bind() {
    bindProjectSettings();
    bindCeoFeedAndNav();
    bindMemoryAndAudit();
    bindTaskDetailLanes();
    bindCeoSessionsPanel();
    bindCeoComposerAndFeedActions();
    bindModelPage();
    bindTaskHall();
    bindResourcePages();
    bindStickerPage();
    bindMediaViewer();
    bindGlobalOverlays();
    renderPendingCeoUploads();
    syncCeoInputHeight();
    syncCeoComposerReadonlyState();
    renderCeoSessions();
    syncCeoSessionPanelState();
    renderTaskSessionScope();
    syncCeoPrimaryButton();
}

function bindProjectSettings() {
    U.theme?.addEventListener("click", toggleTheme);
    bindModelRetryToastExpansion();
    bindCeoModelRetryFloat();
    bindTaskNodeModelRetryFloat();
    bindScaleRows();
    bindProjectSettingsQr();
    U.projectSettings?.addEventListener("click", () => openProjectSettingsDialog());
    U.projectSettingsClose?.addEventListener("click", () => closeProjectSettingsDialog());
    U.projectSettingsBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.projectSettingsBackdrop) closeProjectSettingsDialog();
    });
    U.projectSettingsOpenPassword?.addEventListener("click", () => openPasswordChangeDialog());
    U.starGuideDismiss?.addEventListener("click", () => dismissStarGuide());
    U.projectSettingsOpenBundle?.addEventListener("click", () => openConfigBundleDialog());
    U.configBundleClose?.addEventListener("click", () => closeConfigBundleDialog());
    U.configBundleBack?.addEventListener("click", () => setConfigBundleView("menu"));
    U.configBundleMenuExport?.addEventListener("click", () => setConfigBundleView("export"));
    U.configBundleMenuImport?.addEventListener("click", () => setConfigBundleView("import"));
    // 列表是渲染出来的：整栏挂一次委托，按钮上只带文件名。
    U.configBundleRecentList?.addEventListener("click", onRecentBundleDownloadClick);
    U.configBundleRecentList?.addEventListener("click", onRecentBundleDeleteClick);
    U.configBundleBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.configBundleBackdrop) closeConfigBundleDialog();
    });
    U.configBundleExport?.addEventListener("click", () => void submitConfigBundleExport());
    U.configBundleExportStickers?.addEventListener("change", () => confirmConfigBundleStickerExport());
    U.configBundleExportOutput?.addEventListener("change", () => confirmConfigBundleOutputExport());
    U.configBundleExportResources?.addEventListener("change", () => {
        if (U.configBundleExportResources?.checked) {
            void openBundleResourcePicker();
        } else {
            bundleResourceSelection = { skills: [], tools: [] };
            syncBundleResourceCount();
        }
    });
    U.bundleResourcePickerClose?.addEventListener("click", () => closeBundleResourcePicker({ revert: true }));
    U.bundleResourcePickerCancel?.addEventListener("click", () => closeBundleResourcePicker({ revert: true }));
    U.bundleResourcePickerConfirm?.addEventListener("click", () => confirmBundleResourcePicker());
    U.bundleResourcePickerAll?.addEventListener("click", () => setAllBundleResources(true));
    U.bundleResourcePickerInvert?.addEventListener("click", () => invertBundleResources());
    U.bundleResourcePickerBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.bundleResourcePickerBackdrop) closeBundleResourcePicker({ revert: true });
    });
    U.configBundleExportSessions?.addEventListener("change", () => {
        if (U.configBundleExportSessions?.checked) {
            void openBundleSessionPicker();
        } else {
            bundleSessionSelection = [];
            syncBundleSessionCount();
        }
    });
    U.bundleSessionPickerClose?.addEventListener("click", () => closeBundleSessionPicker({ revert: true }));
    U.bundleSessionPickerCancel?.addEventListener("click", () => closeBundleSessionPicker({ revert: true }));
    U.bundleSessionPickerConfirm?.addEventListener("click", () => confirmBundleSessionPicker());
    U.bundleSessionPickerAll?.addEventListener("click", () => setAllBundleSessions(true));
    U.bundleSessionPickerInvert?.addEventListener("click", () => invertBundleSessions());
    U.bundleSessionPickerList?.addEventListener("change", () => {
        const next = readBundleSessionPickerDom();
        bundleSessionSelection = next.keys;
        bundleSessionWorkspaces = next.workspaces;
        syncBundleSessionPickerSummary();
    });
    U.bundleSessionPickerBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.bundleSessionPickerBackdrop) closeBundleSessionPicker({ revert: true });
    });
    U.bundleImportPreviewClose?.addEventListener("click", () => closeBundleImportPreviewDialog());
    U.bundleImportPreviewCancel?.addEventListener("click", () => closeBundleImportPreviewDialog());
    U.bundleImportPreviewContinue?.addEventListener("click", () => continueBundleImportFromPreview());
    U.bundleImportPreviewAll?.addEventListener("click", () => setAllBundleImportResources(true));
    U.bundleImportPreviewInvert?.addEventListener("click", () => invertBundleImportResources());
    U.bundleImportPreviewBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.bundleImportPreviewBackdrop) closeBundleImportPreviewDialog();
    });
    U.configBundleUseProjectPassword?.addEventListener("change", () => syncConfigBundlePasswordField());
    U.configBundleImport?.addEventListener("click", () => void submitConfigBundleImport());
    U.configBundleImportPick?.addEventListener("click", () => U.configBundleImportFile?.click());
    U.configBundleImportFile?.addEventListener("change", () => syncConfigBundleFileName());
    U.passwordChangeClose?.addEventListener("click", () => closePasswordChangeDialog());
    U.passwordChangeBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.passwordChangeBackdrop) closePasswordChangeDialog();
    });
    U.projectSettingsChangePassword?.addEventListener("click", () => void submitProjectPasswordChange());
    U.projectSettingsAutostart?.addEventListener("change", (e) => void applyProjectAutostartChange(Boolean(e.target?.checked)));
    U.projectSettingsLock?.addEventListener("click", () => void lockProjectFromSettings());
    U.projectSettingsDataRootChange?.addEventListener("click", () => void changeProjectDataRoot());
    U.projectSettingsDataRootOpen?.addEventListener("click", () => void openProjectDataDir());
    U.projectSettingsExit?.addEventListener("click", () => {
        closeProjectSettingsDialog();
        void requestProjectExit();
    });
    U.updateConflictNegiBtn?.addEventListener("click", () => {
        void handUpdateConflictsToNegi();
    });
}


function bindCeoFeedAndNav() {
    U.ceoFeed?.addEventListener("scroll", handleCeoFeedScrollEvent, { passive: true });
    // pointerdown 不在此列：点开工具卡、点复制都不产生滚动量，却会打开 1500ms 的手势窗口，
    // 塌陷救援与「手势后离底即脱离」都会被它误关。鼠标滚动走 wheel，滚动条拖拽不派发它。
    ["wheel", "keydown", "touchstart"].forEach((type) => {
        U.ceoFeed?.addEventListener(type, handleCeoFeedUserGesture, { passive: true });
    });
    U.ceoScrollToLatestBtn?.addEventListener("click", () => scrollCeoFeedToBottom());
    updateCeoScrollToLatestButton();
    U.nav.forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));
    U.backToTasks?.addEventListener("click", () => switchView("tasks"));
}


function bindMemoryAndAudit() {
    U.memoryLocalSyncBtn?.addEventListener("click", () => void openMemoryLocalSyncSettings());
    U.memoryLocalSyncClose?.addEventListener("click", () => closeMemoryLocalSyncSettings());
    U.memoryLocalSyncCancel?.addEventListener("click", () => closeMemoryLocalSyncSettings());
    U.memoryLocalSyncSave?.addEventListener("click", () => void runMemoryLocalSyncSave());
    U.memoryLocalSyncBackdrop?.addEventListener("click", (event) => {
        if (event.target === U.memoryLocalSyncBackdrop) closeMemoryLocalSyncSettings();
    });
    U.memoryLocalSyncBody?.addEventListener("change", (event) => {
        const input = event.target instanceof HTMLInputElement ? event.target : null;
        if (!input || !input.matches("[data-memory-local-sync-session]")) return;
        setMemoryLocalSyncSession(input.dataset.memoryLocalSyncSession || "", input.checked);
    });
    U.memoryLocalSyncBody?.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;
        const tab = event.target.closest("[data-memory-local-sync-tab]");
        if (tab) {
            setMemoryLocalSyncTab(tab.dataset.memoryLocalSyncTab || "");
            return;
        }
        if (!event.target.closest("[data-memory-local-sync-retry]")) return;
        void loadMemoryLocalSyncSessions();
    });
    U.memoryRefresh?.addEventListener("click", () => void loadMemoryView({ force: true }));
    U.memoryViewCurrent?.addEventListener("click", () => void openMemoryBrowser());
    U.memoryDomainPickerClose?.addEventListener("click", () => closeMemoryDomainPicker());
    U.memoryDomainPickerBackdrop?.addEventListener("click", (event) => {
        if (event.target === U.memoryDomainPickerBackdrop) closeMemoryDomainPicker();
    });
    U.memoryDomainPickerBody?.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;
        const tab = event.target.closest("[data-memory-domain-tab]");
        if (tab) {
            setMemoryDomainPickerTab(tab.dataset.memoryDomainTab || "");
            return;
        }
        const pick = event.target.closest("[data-memory-domain-pick]");
        if (!pick) return;
        selectMemoryBrowserDomain(pick.dataset.memoryDomainPick || "", pick.dataset.memoryDomainLabel || "");
    });
    U.memoryQueueMore?.addEventListener("click", () => void loadMoreMemoryQueue());
    U.memoryProcessedMore?.addEventListener("click", () => void loadMoreMemoryProcessed());
    U.memoryFailedMore?.addEventListener("click", () => void loadMoreMemoryFailed());
    U.auditRefresh?.addEventListener("click", () => void loadAuditView());
    U.auditPagePrev?.addEventListener("click", () => void goToAuditPage(S.auditPage - 1));
    U.auditPageNext?.addEventListener("click", () => void goToAuditPage(S.auditPage + 1));
    U.memoryQueueList?.addEventListener("click", (e) => {
        if (!(e.target instanceof Element)) return;
        const cancelTrigger = e.target.closest("[data-memory-queue-cancel]");
        if (cancelTrigger) {
            e.preventDefault();
            e.stopPropagation();
            if (cancelTrigger.disabled) return;
            requestMemoryQueueCancel(cancelTrigger.dataset.memoryQueueCancel || "");
            return;
        }
        const noteTrigger = e.target.closest("[data-memory-note-ref]");
        if (noteTrigger) {
            e.preventDefault();
            e.stopPropagation();
            void openMemoryNotePreview(noteTrigger.dataset.memoryNoteRef || "");
            return;
        }
        const detailTrigger = e.target.closest("[data-memory-detail-open]");
        if (!detailTrigger) return;
        e.preventDefault();
        openMemoryDetailPreview(detailTrigger.dataset.memoryDetailOpen || "", detailTrigger.dataset.memoryDetailKey || "");
    });
    U.memoryProcessedList?.addEventListener("click", (e) => {
        if (!(e.target instanceof Element)) return;
        const noteTrigger = e.target.closest("[data-memory-note-ref]");
        if (noteTrigger) {
            e.preventDefault();
            e.stopPropagation();
            void openMemoryNotePreview(noteTrigger.dataset.memoryNoteRef || "");
            return;
        }
        const detailTrigger = e.target.closest("[data-memory-detail-open]");
        if (!detailTrigger) return;
        e.preventDefault();
        openMemoryDetailPreview(detailTrigger.dataset.memoryDetailOpen || "", detailTrigger.dataset.memoryDetailKey || "");
    });
    U.memoryFailedList?.addEventListener("click", (e) => {
        if (!(e.target instanceof Element)) return;
        const retryTrigger = e.target.closest("[data-memory-failed-retry]");
        if (retryTrigger) {
            e.preventDefault();
            e.stopPropagation();
            if (retryTrigger.disabled) return;
            if (!S.memoryFailedMutationsEnabled) {
                showToast({
                    title: "重试不可用",
                    text: "服务端未启用记忆运维变更（G3KU_ENABLE_MEMORY_ADMIN_MUTATIONS）。",
                    kind: "warn",
                    durationMs: 5000,
                });
                return;
            }
            void runMemoryFailedAction("retry", retryTrigger.dataset.memoryFailedRetry || "");
            return;
        }
        const noteTrigger = e.target.closest("[data-memory-note-ref]");
        if (noteTrigger) {
            e.preventDefault();
            e.stopPropagation();
            void openMemoryNotePreview(noteTrigger.dataset.memoryNoteRef || "");
            return;
        }
        const detailTrigger = e.target.closest("[data-memory-detail-open]");
        if (!detailTrigger) return;
        e.preventDefault();
        openMemoryDetailPreview(detailTrigger.dataset.memoryDetailOpen || "", detailTrigger.dataset.memoryDetailKey || "");
    });
    [U.memoryQueueList, U.memoryProcessedList, U.memoryFailedList].forEach((root) => root?.addEventListener("keydown", (e) => {
        if (!(e.target instanceof Element)) return;
        if (e.key !== "Enter" && e.key !== " ") return;
        if (e.target.closest("[data-memory-failed-retry]")) return;
        if (e.target.closest("[data-memory-queue-cancel]")) return;
        const detailTrigger = e.target.closest("[data-memory-detail-open]");
        if (!detailTrigger) return;
        e.preventDefault();
        openMemoryDetailPreview(detailTrigger.dataset.memoryDetailOpen || "", detailTrigger.dataset.memoryDetailKey || "");
    }));
}


function bindTaskDetailLanes() {
    U.taskTokenButton?.addEventListener("click", () => setTaskTokenStatsOpen(true));
    U.taskTokenClose?.addEventListener("click", () => setTaskTokenStatsOpen(false));
    U.taskTokenBackdrop?.addEventListener("click", () => setTaskTokenStatsOpen(false));
    U.taskTokenContent?.addEventListener("click", (e) => {
        const target = e.target instanceof Element ? e.target : null;
        if (!target) return;
        const control = target.closest("[data-task-model-call-page]");
        if (control) {
            const direction = String(control.dataset.taskModelCallPage || "").trim();
            const current = Number(S.taskModelCallsPage || 1) || 1;
            if (direction === "prev") setTaskModelCallsPage(current - 1);
            if (direction === "next") setTaskModelCallsPage(current + 1);
            return;
        }
        // 翻页是"点了才取"：窗口内的页本地切片，越过窗口的那一跳走按页取数口。
        if (target.closest("[data-task-model-call-goto]")) {
            const box = U.taskTokenContent?.querySelector?.("[data-task-model-call-jump]");
            const value = Number(box?.value || 0);
            if (value >= 1) setTaskModelCallsPage(value);
            return;
        }
        if (target.closest("[data-task-model-call-live]")) {
            exitTaskModelCallHistory();
            return;
        }
        if (target.closest("[data-task-model-call-refresh]")) {
            // 快照态下「刷新」= 按最新账本重算页号并重取本页，不能把用户弹回最新。
            if (isTaskModelCallHistorical()) void loadTaskModelCallPage(Number(S.taskModelCallsPage || 1), { rebase: true });
            else void refreshTaskTokenLedger();
            return;
        }
    });
    // 搜索输入走事件委托：只重建表格区域，输入框本身不销毁，焦点与内容不丢失。
    // 搜索作用于全部记录（而非当前页），输入即筛选并回到第 1 页；快照态只搜已加载那一页、不动页号。
    U.taskTokenContent?.addEventListener("input", (e) => {
        const input = e.target instanceof Element ? e.target.closest("[data-task-model-call-search]") : null;
        if (!input) return;
        S.taskModelCallsQuery = input.value;
        if (!isTaskModelCallHistorical()) S.taskModelCallsPage = 1;
        refreshTaskTokenCallTable();
    });
    U.nodeContextDisclosure?.addEventListener("toggle", () => void handleNodeContextDisclosureToggle());
}


function bindCeoSessionsPanel() {
    U.ceoSessionPanelToggle?.addEventListener("click", () => setCeoSessionPanelExpanded(!S.ceoSessionPanelExpanded));
    U.ceoNewSession?.addEventListener("click", () => void createNewCeoSession());
    U.ceoSessionTabLocal?.addEventListener("click", () => setCeoSessionTab("local", { pin: true }));
    U.ceoSessionTabChannel?.addEventListener("click", () => setCeoSessionTab("channel", { pin: true }));
    U.ceoSessionBulkToggle?.addEventListener("click", () => toggleCeoBulkMode());
    U.ceoSessionBulkDelete?.addEventListener("click", () => void requestDeleteSelectedCeoSessions());
    U.ceoSessionBulkSelectAll?.addEventListener("click", () => {
        toggleCeoBulkSelectAll();
        renderCeoSessions();
        syncCeoSessionActions();
    });
    U.renameSessionCancel?.addEventListener("click", handleRenameCancel);
    U.renameSessionAccept?.addEventListener("click", handleRenameAccept);
    U.renameSessionInput?.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.isComposing && e.keyCode !== 229) handleRenameAccept();
        if (e.key === "Escape") handleRenameCancel();
    });
    U.ceoSessionList?.addEventListener("click", (e) => {
        const bulkCheckbox = e.target.closest("[data-session-bulk-checkbox]");
        if (bulkCheckbox) {
            e.stopPropagation();
            toggleCeoBulkSessionSelection(bulkCheckbox.dataset.sessionBulkCheckbox);
            renderCeoSessions();
            syncCeoSessionActions();
            return;
        }
        const channelBulkCheckbox = e.target.closest("[data-channel-bulk-checkbox]");
        if (channelBulkCheckbox) {
            e.stopPropagation();
            toggleCeoBulkChannelSelection(channelBulkCheckbox.dataset.channelBulkCheckbox);
            renderCeoSessions();
            syncCeoSessionActions();
            return;
        }
        const menuToggle = e.target.closest("[data-session-menu-toggle]");
        if (menuToggle) {
            e.stopPropagation();
            const sessionId = String(menuToggle.dataset.sessionMenuToggle || "").trim();
            const shell = menuToggle.closest(".ceo-session-actions");
            const isOpen = !!shell?.classList.contains("is-open");
            setCeoSessionMenuOpen(sessionId, !isOpen);
            return;
        }
        const collapse = e.target.closest("[data-channel-collapse]");
        if (collapse) {
            e.stopPropagation();
            toggleCeoChannelCollapse(collapse.dataset.channelCollapse);
            return;
        }
        const copyId = e.target.closest("[data-session-copy-id]");
        if (copyId) {
            e.stopPropagation();
            void copyCeoSessionId(copyId);
            return;
        }
        const activate = e.target.closest("[data-session-activate]");
        if (activate) {
            if (S.ceoBulkMode) {
                e.stopPropagation();
                toggleCeoBulkSessionSelection(activate.dataset.sessionActivate);
                renderCeoSessions();
                syncCeoSessionActions();
                return;
            }
            closeCeoSessionMenus();
            void activateCeoSession(activate.dataset.sessionActivate);
            return;
        }
        const markUnread = e.target.closest("[data-session-mark-unread]");
        if (markUnread) {
            e.stopPropagation();
            closeCeoSessionMenus();
            markCeoSessionUnread(markUnread.dataset.sessionMarkUnread);
            renderCeoSessions();
            return;
        }
        const pin = e.target.closest("[data-session-pin]");
        if (pin) {
            e.stopPropagation();
            closeCeoSessionMenus();
            toggleCeoSessionPin(pin.dataset.sessionPin);
            return;
        }
        const rename = e.target.closest("[data-session-rename]");
        if (rename) {
            e.stopPropagation();
            closeCeoSessionMenus();
            void renameCeoSession(rename.dataset.sessionRename);
            return;
        }
        const link = e.target.closest("[data-session-link]");
        if (link) {
            e.stopPropagation();
            closeCeoSessionMenus();
            void openCeoSessionLinkDialog(link.dataset.sessionLink);
            return;
        }
        const remove = e.target.closest("[data-session-delete]");
        if (remove) {
            e.stopPropagation();
            closeCeoSessionMenus();
            requestDeleteCeoSession(remove.dataset.sessionDelete);
        }
    });
    U.ceoSessionLinkSaveBtn?.addEventListener("click", () => void saveCeoSessionLinks());
    U.ceoSessionLinkTabs?.addEventListener("click", (e) => {
        const button = e.target.closest("[data-link-tab]");
        if (button) setCeoSessionLinkTab(button.getAttribute("data-link-tab"));
    });
    U.ceoSessionLinkSort?.addEventListener("click", (e) => {
        const button = e.target.closest("[data-link-sort]");
        if (button) setCeoSessionLinkSort(button.getAttribute("data-link-sort"));
    });
    U.ceoSessionLinkDialog?.addEventListener("click", (e) => {
        if (e.target.closest("[data-modal-close]")) closeCeoSessionLinkDialog();
    });
    U.ceoSessionLinkBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.ceoSessionLinkBackdrop) closeCeoSessionLinkDialog();
    });
    // 独立窗口「已关联的会话」：一行一个对端，取消勾选＝移出草稿，保存即解除关联。
    U.ceoSessionLinkedList?.addEventListener("change", (event) => {
        const input = event?.target;
        if (!input?.classList?.contains?.("ceo-session-link-input")) return;
        const id = String(input.getAttribute?.("data-link-session-id") || "").trim();
        if (!id) return;
        if (input.checked) ceoSessionLinkedState.draft.add(id);
        else ceoSessionLinkedState.draft.delete(id);
    });
    U.ceoSessionLinkedDialog?.addEventListener("click", (e) => {
        if (e.target.closest("[data-modal-close]")) closeCeoSessionLinkedDialog();
    });
    U.ceoSessionLinkedBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.ceoSessionLinkedBackdrop) closeCeoSessionLinkedDialog();
    });
    U.ceoSessionLinkedSaveBtn?.addEventListener("click", () => void saveCeoSessionLinkedChanges());
    // 窗里这颗键才通向"挑新的对端"那扇窗：它是从属动作，不是并列入口。
    U.ceoSessionLinkedManageBtn?.addEventListener("click", () => {
        const target = String(ceoSessionLinkedState.sessionId || activeSessionId() || "").trim();
        if (!target) return;
        void openCeoSessionLinkDialog(target);
    });
    U.ceoSessionList?.addEventListener("dragstart", (event) => beginCeoSessionCardDrag(event));
    U.ceoSessionList?.addEventListener("dragover", (event) => updateCeoSessionCardDropTarget(event));
    U.ceoSessionList?.addEventListener("drop", (event) => finishCeoSessionCardDrag(event));
    U.ceoSessionList?.addEventListener("dragend", () => cancelCeoSessionCardDrag());
    // 顶部的置顶落点区：拖到这里＝置顶并排到置顶块最上方（本地页签）。
    const pinZone = U.ceoSessionPinZone;
    pinZone?.addEventListener("dragover", (event) => {
        const drag = S.ceoSessionDrag;
        if (!drag || !drag.sessionId || drag.scope === "channel") return;
        event.preventDefault();
        event.stopPropagation();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "move";
        if (drag.pinZone === true) return;
        S.ceoSessionDrag = {
            ...drag,
            pinZone: true,
            dropIndex: null,
            anchorExists: false,
            anchorPinned: false,
        };
        clearCeoSessionDragDecorations();
        pinZone.classList.add("is-over");
    });
    pinZone?.addEventListener("dragleave", (event) => {
        if (event.relatedTarget && pinZone.contains(event.relatedTarget)) return;
        pinZone.classList.remove("is-over");
        if (S.ceoSessionDrag?.pinZone) S.ceoSessionDrag = { ...S.ceoSessionDrag, pinZone: false };
    });
    pinZone?.addEventListener("drop", (event) => finishCeoSessionCardDrag(event));
    // 右侧对话框：拖动任意非当前会话卡过来＝把两个会话关联起来（双向生效）。
    // 提示层只负责视觉，事件落在这张容器上，和文件拖入那条道同一位置判断。
    const chatArea = U.ceoFeed?.closest?.(".chat-wrapper");
    chatArea?.addEventListener("dragover", (event) => {
        const drag = S.ceoSessionDrag;
        if (!drag || !drag.sessionId) return;
        // 拖的是当前会话也照样接住这次放置（提示层不亮，但松手要给一句"不能关联自身"）。
        // 这里只要漏掉 preventDefault，浏览器就不发 drop，落点会整条静默——比给错提示更糟。
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "link";
        // 指针离开左栏后，列表里那条落点指示就不该再亮着。
        clearCeoSessionDragDecorations();
        if (ceoSessionLinkDropAllowed(drag.sessionId)) setCeoSessionLinkDropHover(true);
    });
    chatArea?.addEventListener("dragleave", (event) => {
        if (event.relatedTarget && chatArea.contains(event.relatedTarget)) return;
        setCeoSessionLinkDropHover(false);
    });
    chatArea?.addEventListener("drop", (event) => handleCeoSessionLinkDrop(event));
    // 拖动期间常有快照帧整段重建列表，来源卡可能已被换掉，dragend 就冒不到列表上；
    // 兜底在 window 上收一次，免得置顶区/关联提示停在页面上不走。
    window.addEventListener("dragend", () => cancelCeoSessionCardDrag());
}


function bindCeoComposerAndFeedActions() {
    U.ceoSend?.addEventListener("click", handleCeoPrimaryAction);
    U.ceoInterject?.addEventListener("click", handleCeoInterjectAction);
    // 「已关联会话」入口开的是独立窗口（只看/解除已在的关联），挑新的对端在那扇窗里再跳。
    U.ceoSessionLinkBtn?.addEventListener("click", () => {
        const target = String(activeSessionId() || "").trim();
        if (!target) return;
        void openCeoSessionLinkedDialog(target);
    });
    U.ceoAttach?.addEventListener("click", () => {
        if (S.ceoUploadBusy) return;
        U.ceoFileInput?.click();
    });
    U.ceoFileInput?.addEventListener("change", (e) => void handleCeoFileSelection(e));
    // 拖入与粘贴都落到同一张待发送列表；拖拽只认携带文件的 drag，
    // 会话卡/模型链那些 DOM 拖动没有 Files 类型，不受影响。
    const composerDropArea = U.ceoInput?.closest?.(".chat-input-area");
    composerDropArea?.addEventListener("dragover", (event) => {
        if (!ceoComposerDragCarriesFiles(event)) return;
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
        setCeoComposerDropActive(true);
    });
    composerDropArea?.addEventListener("dragleave", (event) => {
        if (event.relatedTarget && composerDropArea.contains(event.relatedTarget)) return;
        setCeoComposerDropActive(false);
    });
    composerDropArea?.addEventListener("drop", handleCeoComposerFileDrop);
    // 拖到别处松手不该把页面导航去打开本地文件（会丢掉整段会话视图）。
    window.addEventListener("dragover", (event) => {
        if (ceoComposerDragCarriesFiles(event)) event.preventDefault();
    });
    window.addEventListener("drop", (event) => {
        if (!ceoComposerDragCarriesFiles(event)) return;
        event.preventDefault();
        setCeoComposerDropActive(false);
    });
    U.ceoInput?.addEventListener("paste", handleCeoComposerPaste);
    U.ceoVoiceBtn?.addEventListener("click", handleCeoVoiceClick);
    U.ceoVoiceAutoSend?.addEventListener("change", (e) => {
        setCeoVoiceAutoSend(Boolean(e?.target?.checked));
    });
    restoreCeoVoiceAutoSend();
    bindCeoModelModeControls();
    U.ceoUploadList?.addEventListener("click", (e) => {
        const remove = e.target.closest("[data-upload-remove]");
        if (!remove) return;
        removePendingCeoUpload(Number(remove.dataset.uploadRemove));
    });
    U.ceoFollowUpQueue?.addEventListener("click", (e) => {
        const expand = e.target.closest("[data-follow-up-expand]");
        if (expand) {
            toggleCeoQueuedFollowUpExpansion(String(expand.dataset.followUpExpand || ""));
            return;
        }
        const flush = e.target.closest("[data-follow-up-flush]");
        if (flush) {
            flushCeoQueuedFollowUp(String(flush.dataset.followUpFlush || ""));
            return;
        }
        const withdraw = e.target.closest("[data-follow-up-withdraw]");
        if (withdraw) {
            void withdrawCeoQueuedFollowUp(String(withdraw.dataset.followUpWithdraw || ""));
            return;
        }
        const remove = e.target.closest("[data-follow-up-remove]");
        if (!remove) return;
        void discardCeoQueuedFollowUp(String(remove.dataset.followUpRemove || ""));
    });
    U.ceoFeed?.addEventListener("click", (e) => {
        handleCeoVoiceBubbleClick(e);
        const pathOpen = e.target.closest("[data-path-open]");
        if (pathOpen) {
            e.preventDefault();
            e.stopPropagation();
            void openCeoPathLink(pathOpen);
            return;
        }
        const pathCopy = e.target.closest("[data-path-copy]");
        if (pathCopy) {
            e.preventDefault();
            e.stopPropagation();
            void copyCeoPathText(pathCopy);
            return;
        }
        const copyBtn = e.target.closest("[data-ceo-copy]");
        if (copyBtn) {
            e.preventDefault();
            e.stopPropagation();
            void copyCeoBubbleContent(copyBtn);
            return;
        }
        const pauseCompressionBtn = e.target.closest("[data-ceo-compress-pause]");
        if (pauseCompressionBtn) {
            e.preventDefault();
            e.stopPropagation();
            requestCeoContextCompressionPause();
            return;
        }
        const retryCompressionBtn = e.target.closest("[data-ceo-compress-retry]");
        if (retryCompressionBtn) {
            e.preventDefault();
            e.stopPropagation();
            // 与长按脑图标同一条发起路径、同一道闸门、同一句拒绝文案；这里不再加二次确认：
            // 这条线是会话里最后一条线才存在，有回合在跑时它就不是最后一条了。
            const blocked = ceoBrainHoldBlockedReason();
            if (blocked) {
                showToast({ title: "暂不能压缩上下文", text: blocked, kind: "warn" });
                return;
            }
            void beginCeoContextCompression(activeSessionId());
            return;
        }
        const editBtn = e.target.closest("[data-ceo-edit-resend]");
        if (editBtn) {
            e.preventDefault();
            e.stopPropagation();
            handleCeoEditResendClick(String(editBtn.dataset.ceoEditResend || ""), editBtn);
            return;
        }
        const forkBtn = e.target.closest("[data-ceo-fork]");
        if (forkBtn) {
            e.preventDefault();
            e.stopPropagation();
            void handleCeoForkClick(String(forkBtn.dataset.ceoFork || ""));
            return;
        }
        // 落到消息正文上的点击：展开/收起这一条的元信息行
        toggleCeoMessageMetaReveal(e.target);
    });
    U.ceoEditResendBanner?.addEventListener("click", (e) => {
        const cancel = e.target.closest("[data-ceo-edit-resend-cancel]");
        if (!cancel) return;
        exitCeoEditResendMode({ restoreDraft: true });
        syncActiveCeoComposerDraft();
    });
    U.ceoInput?.addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
            e.preventDefault();
            handleCeoPrimaryAction();
        }
    });
    U.ceoInput?.addEventListener("input", () => {
        syncCeoInputHeight();
        syncActiveCeoComposerDraft();
        syncCeoPrimaryButton();
        scheduleSyncCeoComposerUsageOutline();
        scheduleCeoComposerUsageRefresh();
    });
    U.ceoInputResizeHandle?.addEventListener("pointerdown", beginCeoInputResize);
    watchCeoComposerInset();
    window.addEventListener("resize", () => scheduleSyncCeoComposerUsageOutline());
}


function bindModelPage() {
    U.modelCreate?.addEventListener("click", startCreateModel);
    U.modelRolesCancel?.addEventListener("click", cancelModelRoleEditing);
    U.modelRolesSave?.addEventListener("click", () => void handleModelRoleEditorAction());
    U.modelSearch?.addEventListener("input", (e) => {
        S.modelCatalog.search = String(e.target.value || "");
        renderModelList();
    });
    U.modelList?.addEventListener("click", (e) => {
        const open = e.target.closest("[data-model-open]");
        if (open) {
            openModel(open.dataset.modelOpen);
            return;
        }
    });
    U.modelRoleEditors?.addEventListener("click", (e) => {
        const open = e.target.closest("[data-model-open]");
        if (open) {
            openModel(open.dataset.modelOpen);
            return;
        }
        // 移出链的叉号在组卡内部，必须先判它；否则点叉号会被下面那条"整张卡都可点"的
        // 分支吃掉，只会把配置弹窗弹出来。
        const action = e.target.closest("[data-model-chain-action]");
        if (action) {
            const scope = String(action.dataset.scope || "");
            const index = Number(action.dataset.index || -1);
            const chain = modelScopeChain(scope);
            if (!scope || index < 0 || index >= chain.length) return;
            if (action.dataset.modelChainAction === "remove") {
                chain.splice(index, 1);
                updateRoleChainDraft(scope, chain);
            }
            return;
        }
        // 组卡的整张卡都是点击区，查看态也允许打开配置看成员与预算。
        const groupEdit = e.target.closest("[data-group-edit]");
        if (groupEdit) {
            openLoadBalanceGroupDialog(String(groupEdit.dataset.groupEdit || ""));
            return;
        }
    });
    U.modelGroupCreate?.addEventListener("click", () => openLoadBalanceGroupDialog());
    U.modelGroupList?.addEventListener("click", (e) => {
        // 「删除」在卡片内部，必须先判它，否则点删除会顺手把配置弹窗弹出来。
        const del = e.target.closest("[data-group-delete]");
        if (del) {
            void deleteLoadBalanceGroupDraft(String(del.dataset.groupDelete || ""));
            return;
        }
        const edit = e.target.closest("[data-group-edit]");
        if (edit) openLoadBalanceGroupDialog(String(edit.dataset.groupEdit || ""));
    });
    U.modelGroupDialogBody?.addEventListener("click", (e) => {
        const toggle = e.target.closest("[data-group-dialog-member]");
        if (!(toggle instanceof HTMLInputElement)) return;
        if (!toggleLoadBalanceGroupDialogMember(String(toggle.dataset.groupDialogMember || ""), toggle.checked)) return;
        toggle.closest("label")?.classList.toggle("is-selected", toggle.checked);
    });
    U.modelGroupDialogBody?.addEventListener("input", (e) => {
        const nameField = e.target.closest("[data-group-dialog-name]");
        if (nameField instanceof HTMLInputElement) setLoadBalanceGroupDialogField("name", nameField.value);
        const roundsInput = e.target.closest("[data-group-dialog-rounds]");
        if (roundsInput instanceof HTMLInputElement) setLoadBalanceGroupDialogField("rounds", roundsInput.value);
    });
    U.modelGroupDialogBody?.addEventListener("change", (e) => {
        const roundsField = e.target.closest("[data-group-dialog-rounds]");
        if (roundsField instanceof HTMLInputElement) setLoadBalanceGroupDialogField("rounds", roundsField.value);
    });
    U.modelGroupConfirm?.addEventListener("click", () => void confirmLoadBalanceGroupDialog());
    U.modelGroupCancel?.addEventListener("click", () => closeLoadBalanceGroupDialog());
    U.modelGroupClose?.addEventListener("click", () => closeLoadBalanceGroupDialog());
    U.modelGroupBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.modelGroupBackdrop) closeLoadBalanceGroupDialog();
    });
    U.modelIterationsToggle?.addEventListener("click", () => openModelIterationsDialog());
    U.modelIterationsDialogBody?.addEventListener("input", (e) => {
        const input = e.target.closest("[data-iterations-dialog-scope]");
        if (input instanceof HTMLInputElement) {
            setModelIterationsDialogField(String(input.dataset.iterationsDialogScope || ""), input.value);
        }
    });
    U.modelIterationsConfirm?.addEventListener("click", () => void confirmModelIterationsDialog());
    U.modelIterationsCancel?.addEventListener("click", () => closeModelIterationsDialog());
    U.modelIterationsClose?.addEventListener("click", () => closeModelIterationsDialog());
    U.modelIterationsBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.modelIterationsBackdrop) closeModelIterationsDialog();
    });
    document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        if (!S.modelCatalog.iterationsDialog.open) return;
        closeModelIterationsDialog();
    });
    // 组行拖进右侧任意角色链：ref 用 group token，链上的落位与模型走同一套 drop 逻辑。
    U.modelGroupList?.addEventListener("dragstart", (e) => {
        const item = e.target.closest("[data-model-group-ref]");
        if (!item) return;
        beginModelDrag(
            item,
            { ref: String(item.dataset.modelGroupRef || ""), source: "available" },
            e.dataTransfer,
        );
    });
    U.modelGroupList?.addEventListener("dragend", finishModelDrag);
    U.modelRoleEditors?.addEventListener("input", (e) => {
        const field = e.target.closest("[data-model-role-iterations], [data-model-role-limit-input]");
        if (!(field instanceof HTMLElement)) return;
        syncRoleIterationDraftsFromInputs({ requireValid: false });
    });
    U.modelRoleEditors?.addEventListener("change", (e) => {
        const field = e.target.closest("[data-model-role-iterations], [data-model-role-limit-input], [data-model-role-limit-mode]");
        if (!(field instanceof HTMLElement)) return;
        if (field.matches("[data-model-role-limit-mode]")) {
            syncRoleIterationDraftsFromInputs({ requireValid: false });
            renderModelCatalog();
            return;
        }
        try {
            syncRoleIterationDraftsFromInputs({ requireValid: true });
            renderModelCatalog();
        } catch (error) {
            S.modelCatalog.error = error.message || "save failed";
            hint(`模型配置错误：${S.modelCatalog.error}`, true);
        }
    });
    U.modelRoleLimitsBar?.addEventListener("click", (e) => {
        const toggle = e.target.closest("[data-role-limit-toggle]");
        if (!toggle) return;
        const kind = String(toggle.dataset.roleLimitToggle || "").trim();
        if (!kind) return;
        const expanded = S.modelCatalog.roleLimitsExpanded || (S.modelCatalog.roleLimitsExpanded = {});
        expanded[kind] = !expanded[kind];
        renderRoleLimitsBar();
    });
    U.modelRoleLimitsBar?.addEventListener("input", (e) => {
        if (!e.target.closest("[data-model-role-limit-input]")) return;
        syncRoleIterationDraftsFromInputs({ requireValid: false });
    });
    U.modelRoleLimitsBar?.addEventListener("change", (e) => {
        if (!e.target.closest("[data-model-role-limit-input]")) return;
        try {
            syncRoleIterationDraftsFromInputs({ requireValid: true });
            renderModelCatalog();
        } catch (error) {
            S.modelCatalog.error = error.message || "save failed";
            hint(`模型配置错误：${S.modelCatalog.error}`, true);
        }
    });
    U.modelRoleEditors?.addEventListener("dragstart", (e) => {
        const chainItem = e.target.closest("[data-model-chain-ref]");
        if (!chainItem) return;
        beginModelDrag(chainItem, {
            scope: String(chainItem.dataset.scope || ""),
            ref: String(chainItem.dataset.modelChainRef || ""),
            source: "chain",
        }, e.dataTransfer);
    });
    U.modelRoleEditors?.addEventListener("dragover", (e) => {
        const dragState = S.modelCatalog.dragState;
        if (!dragState?.ref) return;
        const chainList = resolveModelChainDropList(e.target);
        if (!chainList) return;
        const scope = String(chainList.dataset.modelChainList || "");
        const allowDrop = dragState.source === "available" || scope === dragState.scope;
        if (!scope || !allowDrop) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = dragState.source === "chain" ? "move" : "copy";
        const hoverZoneKey = `chain:${scope}`;
        if (dragState.hoverZoneKey !== hoverZoneKey) {
            clearModelDragDecorations();
            dragState.hoverZoneKey = hoverZoneKey;
        }
        let targetItem = e.target.closest("[data-model-chain-ref]");
        if (!(targetItem instanceof Element) || targetItem.parentElement !== chainList) {
            targetItem = null;
        }
        if (targetItem && dragState.source === "chain" && scope === dragState.scope && String(targetItem.dataset.modelChainRef || "") === dragState.ref) {
            targetItem = null;
        }
        if (!targetItem) targetItem = resolveModelChainDropTarget(chainList, e.clientY, dragState);
        ensureModelDropPlaceholder(chainList, targetItem, e.clientY);
        startModelAutoScroll(chainList, e.clientY);
    });
    U.modelRoleEditors?.addEventListener("drop", (e) => {
        const dragState = S.modelCatalog.dragState;
        if (!dragState?.ref) return;
        const chainList = resolveModelChainDropList(e.target);
        if (!chainList) return;
        const scope = String(chainList.dataset.modelChainList || "");
        const allowDrop = dragState.source === "available" || scope === dragState.scope;
        if (!scope || !allowDrop) return;
        e.preventDefault();
        const placeholder = chainList.querySelector('[data-model-drop-placeholder]');
        const children = [...chainList.children];
        const placeholderIndex = children.indexOf(placeholder);
        const targetIndex = placeholderIndex < 0
            ? resolveModelChainDropIndex(chainList, dragState, e.clientY)
            : children.slice(0, placeholderIndex).filter((child) => child.matches?.('[data-model-chain-ref]') && String(child.dataset.modelChainRef || '') !== dragState.ref).length;
        clearModelDragDecorations();
        stopModelAutoScroll();
        if (dragState.source === "chain") moveRoleChainItem(scope, dragState.ref, targetIndex);
        else insertRoleChainItem(scope, dragState.ref, targetIndex);
    });
    U.modelRoleEditors?.addEventListener("dragleave", (e) => {
        const dragState = S.modelCatalog.dragState;
        if (!dragState?.ref) return;
        const zone = e.target instanceof Element ? (e.target.closest(".model-chain-card") || resolveModelChainDropList(e.target)) : null;
        if (!zone) return;
        if (!didModelDragLeaveZone(zone, e)) return;
        dragState.hoverZoneKey = "";
        clearModelDragDecorations();
        stopModelAutoScroll();
    });
    U.modelRoleEditors?.addEventListener("dragend", finishModelDrag);
    U.modelList?.addEventListener("dragstart", (e) => {
        const availableItem = e.target.closest("[data-model-available-key]");
        if (!availableItem) return;
        beginModelDrag(availableItem, {
            ref: String(availableItem.dataset.modelAvailableKey || ""),
            source: "available",
        }, e.dataTransfer);
    });
    U.modelList?.addEventListener("dragover", (e) => {
        const dragState = S.modelCatalog.dragState;
        if (!dragState?.ref || dragState.source !== "chain") return;
        const availableList = e.target.closest("[data-model-available-list]");
        if (!availableList) return;
        e.preventDefault();
        e.dataTransfer.dropEffect = "move";
        const hoverZoneKey = `available:${String(availableList.dataset.modelAvailableList || "")}`;
        if (dragState.hoverZoneKey !== hoverZoneKey) {
            clearModelDragDecorations();
            dragState.hoverZoneKey = hoverZoneKey;
        }
        const targetItem = e.target.closest("[data-model-available-key]");
        highlightModelAvailableZone(availableList, targetItem);
        startModelAutoScroll(availableList, e.clientY);
    });
    U.modelList?.addEventListener("drop", (e) => {
        const dragState = S.modelCatalog.dragState;
        if (!dragState?.ref || dragState.source !== "chain") return;
        const availableList = e.target.closest("[data-model-available-list]");
        if (!availableList) return;
        e.preventDefault();
        clearModelDragDecorations();
        stopModelAutoScroll();
        removeRoleChainItem(dragState.scope, dragState.ref);
    });
    U.modelList?.addEventListener("dragleave", (e) => {
        const dragState = S.modelCatalog.dragState;
        if (!dragState?.ref) return;
        const zone = e.target instanceof Element ? e.target.closest("[data-model-available-list]") : null;
        if (!zone) return;
        if (!didModelDragLeaveZone(zone, e)) return;
        dragState.hoverZoneKey = "";
        clearModelDragDecorations();
        stopModelAutoScroll();
    });
    U.modelList?.addEventListener("dragend", finishModelDrag);
    U.modelDetail?.addEventListener("submit", (e) => {
        if (e.target?.id !== "model-detail-form") return;
        e.preventDefault();
        void saveModelDetail();
    });
    U.modelDetail?.addEventListener("click", (e) => {
        const cancel = e.target.closest("[data-model-detail-cancel]");
        if (cancel) {
            clearModelSelection();
            return;
        }
        const controlBtn = e.target.closest("[data-model-control]");
        if (controlBtn) {
            const action = controlBtn.dataset.modelControl;
            if (action === "delete") {
                void deleteModelDetail(controlBtn.dataset.key);
                return;
            }
            const checkbox = U.modelDetail.querySelector('input[name="enabled"]');
            if (checkbox) {
                checkbox.checked = action === "enable";
                saveModelDetail();
            }
        }
    });
}


function bindTaskHall() {
    U.taskDepthSelect?.addEventListener("change", (e) => {
        const nextValue = String(e.target.value || "").trim();
        if (nextValue === TASK_DEPTH_CUSTOM_VALUE) {
            // 选“自定义”不关面板：原地换成行内输入框，光标直接落在数字上。
            S.taskDefaults.customMode = true;
            S.taskDefaults.customDraft = String(Math.max(0, normalizeInt(S.taskDefaults.maxDepth, S.taskDefaults.defaultMaxDepth)));
            renderTaskDepthControl();
            queueMicrotask(() => {
                if (!(U.taskDepthSelect instanceof HTMLSelectElement)) return;
                openResourceSelect(U.taskDepthSelect);
                const inlineInput = taskDepthInlineInput();
                inlineInput?.focus();
                inlineInput?.select();
            });
            return;
        }
        S.taskDefaults.customMode = false;
        S.taskDefaults.customDraft = "";
        void saveTaskDefaultMaxDepth(nextValue);
    });
    U.taskSortSelect?.addEventListener("change", (e) => {
        setTaskSortMode(String(e.target.value || "time"));
    });
    U.taskSearchInput?.addEventListener("input", (e) => {
        scheduleTaskHallSearch(e.target.value);
    });
    U.taskSearchInput?.addEventListener("search", (e) => {
        // 原生清除键只保证发 search 事件：空值时立即撤掉过滤。
        if (!String(e.target.value || "").trim()) scheduleTaskHallSearch("");
    });
    U.taskSearchInput?.addEventListener("keydown", (event) => {
        if (event.key !== "Escape") return;
        if (!String(U.taskSearchInput.value || "")) return;
        event.preventDefault();
        U.taskSearchInput.value = "";
        scheduleTaskHallSearch("");
    });
    U.taskGrid?.addEventListener("click", (e) => {
        const toggle = e.target?.closest?.("[data-task-long-term-toggle]");
        if (!toggle) return;
        e.preventDefault();
        e.stopPropagation();
        setTaskLongTermExpanded(!S.taskLongTermExpanded);
    });
    U.taskPageSize?.addEventListener("change", (e) => setTaskPageSize(e.target.value));
    U.taskPagePrev?.addEventListener("click", () => setTaskPage(S.taskPage - 1));
    U.taskPageNext?.addEventListener("click", () => setTaskPage(S.taskPage + 1));
    U.taskMultiToggle?.addEventListener("click", () => setMultiSelectMode(!S.multiSelectMode));
    U.taskClearSelection?.addEventListener("click", () => clearTaskSelection());
    U.taskFilterTrigger?.addEventListener("click", (e) => {
        e.stopPropagation();
        setTaskMenuOpen("filter", !S.taskFilterMenuOpen);
    });
    U.taskFilterMenu?.querySelectorAll("[data-select-bucket]")?.forEach((button) => button.addEventListener("click", () => {
        S.selectedTaskIds = new Set(S.tasks.filter((task) => statusBucketMatches(task, button.dataset.selectBucket)).map((task) => task.task_id));
        closeTaskMenus();
        renderTasks();
    }));
    document.addEventListener("visibilitychange", () => {
        if (typeof ensureTaskListVisibleReconcile === "function") ensureTaskListVisibleReconcile();
    });
    U.taskSelectionBar?.querySelectorAll("[data-batch-action]")?.forEach((button) => button.addEventListener("click", async () => {
        await runTaskBatchAction(button.dataset.batchAction, { returnFocus: button });
    }));
    U.taskTreeResetRounds?.addEventListener("click", () => exitTaskTreeFocusView());
    U.taskErrorLogButton?.addEventListener("click", () => void openTaskErrorLog());
    U.taskErrorLogClose?.addEventListener("click", () => setTaskErrorLogOpen(false));
    U.taskErrorLogBackdrop?.addEventListener("click", () => setTaskErrorLogOpen(false));
    if (typeof bindTaskModelConfigPanel === "function") bindTaskModelConfigPanel();
    U.closeAgent?.addEventListener("click", () => clearAgentSelection());
    U.adErrorHistoryRefresh?.addEventListener("click", () => {
        const nodeId = String(S.selectedNodeId || "").trim();
        const taskId = String(S.currentTaskId || "").trim();
        if (!taskId || !nodeId) return;
        if (S.taskNodeErrorHistories) delete S.taskNodeErrorHistories[`${taskId}:${nodeId}`];
        void renderNodeErrorHistory({ node_id: nodeId }, { force: true });
    });
    // 消息列表标题右侧的节点消息输入框（投递到该节点的信箱）。
    U.adNoticeSend?.addEventListener("click", () => { void submitNodeNoticeComposer(); });
    U.adNoticeInput?.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.isComposing) {
            event.preventDefault();
            void submitNodeNoticeComposer();
        }
    });
    U.taskDetailBackdrop?.addEventListener("click", () => clearAgentSelection());
}


function bindResourcePages() {
    [U.skillSearch, U.skillRisk, U.skillStatus].forEach((el) => el?.addEventListener(el.tagName === "INPUT" ? "input" : "change", resetSkillPagination));
    U.skillPageSize?.addEventListener("change", (e) => setSkillPageSize(e.target.value));
    U.skillPagePrev?.addEventListener("click", () => setSkillPage(ResourcesState.skillPage - 1));
    U.skillPageNext?.addEventListener("click", () => setSkillPage(ResourcesState.skillPage + 1));
    U.skillRefresh?.addEventListener("click", () => void refreshSkills());
    U.skillSave?.addEventListener("click", () => void saveSkill());
    [U.toolSearch, U.toolStatus, U.toolRisk].forEach((el) => el?.addEventListener(el.tagName === "INPUT" ? "input" : "change", resetToolPagination));
    U.toolPageSize?.addEventListener("change", (e) => setToolPageSize(e.target.value));
    U.toolPagePrev?.addEventListener("click", () => setToolPage(ResourcesState.toolPage - 1));
    U.toolPageNext?.addEventListener("click", () => setToolPage(ResourcesState.toolPage + 1));
    U.toolRefresh?.addEventListener("click", () => void refreshTools());
    U.toolSave?.addEventListener("click", () => void saveTool());
    U.modelBackdrop?.addEventListener("click", clearModelSelection);
    U.skillBackdrop?.addEventListener("click", clearSkillSelection);
    U.toolBackdrop?.addEventListener("click", clearToolSelection);
}


function bindGlobalOverlays() {
    bindCeoBackgroundJobs();
    if (typeof bindTaskProcesses === "function") bindTaskProcesses();
    U.toastClose?.addEventListener("click", closeToast);
    // 行首箭头：先收起 toast，再跑这一次的动作（动作里可能切视图 / 换会话）。
    U.toastAction?.addEventListener("click", () => {
        const runAction = typeof S.toastState.action === "function" ? S.toastState.action : null;
        closeToast();
        if (runAction) runAction();
    });
    // 取消键不收起 toast：任务还在跑，点击只是把请求交回去（调用方自己开二次确认）。
    U.toastCancel?.addEventListener("click", () => {
        const runCancel = typeof S.toastState.cancel === "function" ? S.toastState.cancel : null;
        if (runCancel) runCancel();
    });
    U.confirmBackdrop?.addEventListener("click", (e) => {
        if (e.target === U.confirmBackdrop) closeConfirm();
    });
    U.confirmCancel?.addEventListener("click", () => closeConfirm());
    U.confirmAccept?.addEventListener("click", () => void acceptConfirm());
    document.addEventListener("click", (e) => {
        if (!(e.target instanceof Element)) return;
        if (!e.target.closest(".resource-select-shell")) closeResourceSelects();
        if (!e.target.closest("#confirm-backdrop") && !e.target.closest("#ceo-model-mode-panel") && !e.target.closest("#ceo-context-usage-brain") && !e.target.closest(".ceo-inline-edit")) {
            closeCeoModelModePanel();
        }
        if (!e.target.closest(".ceo-session-actions.toolbar-dropdown")) closeCeoSessionMenus();
        if (!e.target.closest(".toolbar-dropdown")) closeTaskMenus();
        if (!e.target.closest(".project-settings-meta")) closeProjectSettingsQrPopover();
        if (!e.target.closest("#ceo-bg-jobs, #ceo-bg-jobs-popover")) ceoBgJobsClose();
    });
    document.addEventListener("keydown", (e) => {
        if (e.key !== "Escape") return;
        // 预览层压在弹窗族之上（org_graph.css 的媒体查看器层位），所以它也第一个收：
        // 排在确认框之后会先关掉下面那张看不见的弹窗，屏幕上仍留着图片窗。
        if (closeMediaViewer()) return;
        if (closeResourceSelects({ restoreFocus: true })) return;
        if (!S.confirmState && closeCeoModelModePanel()) {
            U.ceoComposerUsageBrain?.focus?.();
            return;
        }
        if (ceoBgJobsClose()) return;
        if (closeCeoSessionMenus({ restoreFocus: true })) return;
        if (isUpdateReleaseOpen()) {
            closeUpdateReleaseDialog();
            return;
        }
        if (isPasswordChangeOpen()) {
            closePasswordChangeDialog();
            return;
        }
        if (closeProjectSettingsQrPopover()) {
            U.projectSettingsQrBtn?.focus?.();
            return;
        }
        // 确认框压在所有对话框之上：口令错误等失败留在窗里，Esc 第一个收起它。
        if (S.confirmState) {
            closeConfirm();
            return;
        }
        if (isBundleImportPreviewOpen()) {
            closeBundleImportPreviewDialog();
            return;
        }
        if (isBundleResourcePickerOpen()) {
            closeBundleResourcePicker({ revert: true });
            return;
        }
        if (isProjectSettingsOpen()) {
            closeProjectSettingsDialog();
            U.projectSettings?.focus?.();
            return;
        }
        if (closeTaskMenus({ restoreFocus: true })) return;
        if (S.taskErrorLogOpen) {
            setTaskErrorLogOpen(false);
            return;
        }
        if (S.taskModelConfig?.open) {
            closeTaskModelConfig();
            return;
        }
        if (S.taskTokenStatsOpen) {
            setTaskTokenStatsOpen(false);
            return;
        }
        if (S.memoryDetailPreview.open) {
            closeMemoryDetailPreview();
            return;
        }
        if (S.memoryNotePreview.open) {
            closeMemoryNotePreview();
            return;
        }
        if (U.taskDetailDrawer?.classList.contains("is-open")) {
            clearAgentSelection();
            return;
        }
        if (S.modelCatalog.mode === "create" || S.modelCatalog.selectedModelKey) {
            clearModelSelection();
            return;
        }
        if (ResourcesState.selectedSkill) clearSkillSelection();
        if (ResourcesState.selectedTool) clearToolSelection();
    });
}

let __g3kuAppInitialized = false;

function maybeInit() {
    if (__g3kuAppInitialized) return;
    if (window.G3kuBoot && typeof window.G3kuBoot.isUnlocked === "function" && !window.G3kuBoot.isUnlocked()) return;
    __g3kuAppInitialized = true;
    init();
}

function init() {
    ensureTaskTokenUi();
    enhanceResourceSelects();
    configureTaskDetailSections();
    bind();
    hydrateCeoComposerDraftCache();
    hydrateCeoFollowUpQueueCache();
    hydrateCeoSessionSnapshotCache();
    restoreCeoComposerDraftForSession(activeSessionId());
    startLiveDurationTicker();
    // 字体晚于首帧可用时墨迹会换一次：加载完成后把圆点的抬升量重量一遍。
    document.fonts?.ready?.then?.(() => {
        syncCeoFlowDotGeometry();
    })?.catch?.(() => {});
    bindAuditBadge();
    void refreshAuditBadge();
    bindUpdateNotice();
    void refreshUpdateStatus();
    // 刷新前发起、还在服务端跑的配置包任务：把进度与取消入口还给操作员。
    void resumeBundleJobOnLoad();
    window.addEventListener("beforeunload", () => {
        flushCeoComposerDraftCachePersist();
        flushCeoFollowUpQueueCachePersist();
        flushCeoSessionSnapshotCachePersist();
        flushTaskDetailSessionPersist();
        stopLiveDurationTicker();
    });
    window.addEventListener("pagehide", () => {
        flushCeoComposerDraftCachePersist();
        flushCeoFollowUpQueueCachePersist();
        flushCeoSessionSnapshotCachePersist();
        flushTaskDetailSessionPersist();
    });
    window.addEventListener("resize", () => {
        refreshTaskDetailScrollRegions();
        // 尺寸变化可能改变秒数盒子的位置，圆心的量法要跟着重算。
        syncCeoFlowDotGeometry();
    });
    bindTreePan();
    if (typeof bindTaskTreeSearch === "function") bindTaskTreeSearch();
    icons();
    renderTaskDepthControl();
    void loadTaskDefaults();
    renderSkillActions();
    renderToolActions();
    void loadModels();
    if (typeof initExternalApiView === "function") initExternalApiView();
    void loadTasks();
    void restoreTaskDetailSession();
    S.ceoScrollToLatestOnSnapshot = true;
    void bootCeoSessions().catch(() => {
        initCeoWs();
    });
}

initializeUiPreferences();
installScrollOffsetRecorder();
document.addEventListener("DOMContentLoaded", maybeInit);
window.addEventListener("g3ku:boot-unlocked", maybeInit);
