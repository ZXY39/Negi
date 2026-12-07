// 执行树状态仓库：快照节点归一化、子节点平铺、状态标签与树模型推导。
// 纯状态函数，不碰 DOM；视图层只消费 buildExecutionTreeFromSnapshot 的结果。
// 节点树不再按派生轮次分组：一个父节点的全部子节点平铺显示（验收节点单独附着）。

function treeNormalizeInt(value, fallback = 0) {
    const numeric = Number.parseInt(String(value ?? ""), 10);
    return Number.isFinite(numeric) ? numeric : fallback;
}

function normalizeTaskTreeSnapshotNode(value = {}, existing = null) {
    const prior = existing && typeof existing === "object" ? existing : {};
    const rounds = (Array.isArray(value?.rounds) ? value.rounds : Array.isArray(prior?.rounds) ? prior.rounds : []);
    // `task.node.patch` 只带状态字段，不带任何子节点列表：合并时必须回退到既有
    // 归一化结果里的 all_child_ids，否则每一次状态补丁都会把这个节点的子节点
    // 从浏览器缓存里抹掉（树枝凭空消失，且 children_fingerprint 没变、不会触发
    // 分支重拉）。
    const priorChildIds = Array.isArray(prior?.auxiliary_child_ids)
        ? prior.auxiliary_child_ids
        : Array.isArray(prior?.all_child_ids)
            ? prior.all_child_ids
            : [];
    const auxiliary = (Array.isArray(value?.auxiliary_child_ids) ? value.auxiliary_child_ids : priorChildIds)
        .map((item) => String(item || "").trim())
        .filter(Boolean);
    const seenChildIds = new Set();
    const allChildIds = [];
    auxiliary.forEach((childId) => {
        if (childId && !seenChildIds.has(childId)) {
            seenChildIds.add(childId);
            allChildIds.push(childId);
        }
    });
    rounds.forEach((round) => {
        (Array.isArray(round?.child_ids) ? round.child_ids : []).forEach((item) => {
            const childId = String(item || "").trim();
            if (childId && !seenChildIds.has(childId)) {
                seenChildIds.add(childId);
                allChildIds.push(childId);
            }
        });
    });
    // 终态粘性：滞后快照/重复补丁不得把已终态节点倒退成非终态（或改判另一终态），
    // 除非携带更新的时间戳——那代表后端真实重开（如验收 pass 被未读挂起再跑一轮）。
    const priorStatus = String(prior?.status || "").trim().toLowerCase();
    const incomingStatus = String(value?.status || "").trim().toLowerCase();
    const priorUpdatedAt = String(prior?.updated_at || "").trim();
    const incomingUpdatedAt = String(value?.updated_at || "").trim();
    let status = String(value?.status || prior?.status || "in_progress").trim() || "in_progress";
    let updatedAt = String(value?.updated_at || prior?.updated_at || "").trim();
    const staleTerminalRegression = (priorStatus === "success" || priorStatus === "failed")
        && !!incomingStatus
        && incomingStatus !== priorStatus
        && (!incomingUpdatedAt || !priorUpdatedAt || incomingUpdatedAt <= priorUpdatedAt);
    if (staleTerminalRegression) {
        status = String(prior.status);
        updatedAt = priorUpdatedAt;
    }
    // 暂停粘性（与终态守卫同一形状，但只守"清位"方向）：暂停位是运行时已确认的
    // 事实，滞后载荷不得把它清掉。典型形态是在暂停落地之前发起、落地之后才回来的
    // 子树/整表快照——`is_paused` 带回来一个 false，徽章随即退回帧相位，被渲染成
    // 「运行中（工具在途）」，帧过期后还会变成「等待中」。只要载荷的 updated_at
    // 严格早于 prior，就认定它是旧读数并保留 prior 的三件套；真恢复会写更晚的
    // 时间戳，所以照旧生效。同秒内（updated_at 秒级）的真清位按"新读数"接受，
    // 避免把已恢复的节点钉在暂停位上。
    const priorPauseFlags = !!prior?.is_paused || !!prior?.pause_requested;
    const incomingClearsPause = value?.is_paused === false || value?.pause_requested === false;
    const stalePauseClear = priorPauseFlags
        && incomingClearsPause
        && (!incomingUpdatedAt || (!!priorUpdatedAt && incomingUpdatedAt < priorUpdatedAt));
    // 真清位（时间戳不旧）时连 reason 一起清：否则恢复后的节点会挂着上一次暂停的
    // 理由，按钮 tooltip 与 data-paused-reason 都在说谎。
    const pauseCleared = !stalePauseClear
        && value?.is_paused === false
        && value?.pause_requested === false;
    return {
        node_id: String(value?.node_id || prior?.node_id || "").trim(),
        parent_node_id: String(value?.parent_node_id || prior?.parent_node_id || "").trim() || null,
        node_kind: String(value?.node_kind || prior?.node_kind || "execution").trim() || "execution",
        status,
        is_paused: stalePauseClear ? !!prior?.is_paused : (value?.is_paused ?? prior?.is_paused ?? false),
        pause_requested: stalePauseClear ? !!prior?.pause_requested : (value?.pause_requested ?? prior?.pause_requested ?? false),
        pause_reason: pauseCleared ? "" : String(stalePauseClear ? prior?.pause_reason : (value?.pause_reason || prior?.pause_reason) || "").trim(),
        pause_remark: pauseCleared ? "" : String(stalePauseClear ? prior?.pause_remark : (value?.pause_remark || prior?.pause_remark) || "").trim(),
        title: String(value?.title || prior?.title || value?.goal || "").trim(),
        updated_at: updatedAt,
        children_fingerprint: String(value?.children_fingerprint || prior?.children_fingerprint || "").trim(),
        all_child_ids: allChildIds,
        // 连续（待命）节点标记：快照整表/子树都带全；task.node.patch 只带状态字段时
        // 回退 prior，不能把标记抖掉——树内「待命」徽标靠这两个字段与实时帧相位合成。
        continuous: value?.continuous ?? prior?.continuous ?? false,
        wait_external: value?.wait_external ?? prior?.wait_external ?? false,
        pending_notice_count: Math.max(0, treeNormalizeInt(value?.pending_notice_count ?? prior?.pending_notice_count, 0)),
        parent_visible: value?.parent_visible ?? prior?.parent_visible ?? true,
        acceptance_handshake_state: String(value?.acceptance_handshake_state || prior?.acceptance_handshake_state || "").trim(),
    };
}

function treeSnapshotNode(nodeId) {
    const key = String(nodeId || "").trim();
    if (!key) return null;
    return S.treeNodesById?.[key] || null;
}

function treeTaskIsTerminal(task = S.currentTask) {
    const status = String(task?.status || "").trim().toLowerCase();
    return status === "success" || status === "failed";
}

// 默认只看非终态（决策 C）的前提是任务还在跑：任务本身已结束时不存在"活跃视图"，
// 再按终态过滤只会剩下一根节点。用户手动切换过则以手动值为准（null/undefined = 自动）。
function treeShowTerminalEffective() {
    if (S.treeShowTerminal === true || S.treeShowTerminal === false) return S.treeShowTerminal;
    return treeTaskIsTerminal();
}

// 节点行内小挂件（未读角标 / 子树钮）的渲染签名。就地刷新只能改文字与 class，
// 增删这些元素要重排 DOM；签名一变就说明必须整树重建一次。
function treeNodeChipSignature(node) {
    return [
        treeNormalizeInt(node?.child_count, 0),
        String(node?.subtree_toggle || ""),
        treeNormalizeInt(node?.pending_notice_count, 0),
        node?.kind === "acceptance" ? "1" : "0",
    ].join("|");
}

function treeExpandedNodeIds() {
    if (!(S.treeExpandedNodeIds instanceof Set)) S.treeExpandedNodeIds = new Set();
    return S.treeExpandedNodeIds;
}

function treeFoldedNodeIds() {
    if (!(S.treeFoldedNodeIds instanceof Set)) S.treeFoldedNodeIds = new Set();
    return S.treeFoldedNodeIds;
}

// 子树钮只切换自己（不继承、不级联）。每个节点有三档子节点可见性：折叠（全部收起）、
// 展开（全部显示）、默认过滤。钮永远在「显示更多」与「全部收起」之间走一格：
//   折叠 → 默认；默认（还有被藏的）→ 展开；展开 → 默认；默认（没有可藏的）→ 折叠。
function toggleTreeNodeChildren(node) {
    const key = String(node?.node_id || "").trim();
    if (!key) return;
    // 焦点视图的目标节点：折叠态记在视图自己身上，不写进全局折叠集——回到最新树时
    // 不该留下一个把子树藏起来的残留。
    const view = treeFocusView();
    if (view && view.nodeId === key) {
        S.treeFocusView = { ...S.treeFocusView, targetFolded: !node.folded };
        return;
    }
    const expanded = treeExpandedNodeIds();
    const folded = treeFoldedNodeIds();
    if (node.folded) {
        folded.delete(key);
        return;
    }
    if (node.expanded) {
        expanded.delete(key);
        return;
    }
    if (treeNormalizeInt(node.hidden_child_count, 0) > 0) {
        expanded.add(key);
        return;
    }
    folded.add(key);
}

// 焦点视图（派生记录的「查看树」与节点定位共用）：树上只留「任务根 → 该节点」这条链，
// 目标节点下再挂本轮派生的子节点（childIds 为空即只到该节点为止，此时目标默认折叠，
// 由它自己的子树钮放出来）。
function treeFocusView() {
    const view = S.treeFocusView;
    if (!view || typeof view !== "object") return null;
    const nodeId = String(view.nodeId || "").trim();
    if (!nodeId) return null;
    const childIds = (Array.isArray(view.childIds) ? view.childIds : [])
        .map((item) => String(item || "").trim())
        .filter(Boolean);
    return {
        nodeId,
        roundId: String(view.roundId || "").trim(),
        childIds,
        targetFolded: view.targetFolded === true,
    };
}

// 任务根 → 目标节点的父链（根在前）。父链断了就只返回已知的这一段。
function treeFocusPathIds(nodeId) {
    const targetId = String(nodeId || "").trim();
    if (!targetId) return [];
    const path = [];
    const seen = new Set();
    let currentId = targetId;
    while (currentId && !seen.has(currentId)) {
        seen.add(currentId);
        path.push(currentId);
        const node = treeSnapshotNode(currentId);
        currentId = String(node?.parent_node_id || "").trim();
    }
    return path.reverse();
}

function snapshotNodeDefaultRoundId(node) {
    return "";
}

// 兼容旧状态序列化：轮次分组已下线，选择集恒为空。
function normalizeTreeRoundSelections(value) {
    return {};
}

function snapshotNodeSelectedRoundId(node, selections = S.treeSelectedRoundByNodeId) {
    return "";
}

function snapshotNodeVisibleChildIds(node) {
    return (Array.isArray(node?.all_child_ids) ? node.all_child_ids : [])
        .map((item) => String(item || "").trim())
        .filter(Boolean);
}

function collectSnapshotSubtreeIds(rootNodeId, nodesById = S.treeNodesById) {
    const rootId = String(rootNodeId || "").trim();
    if (!rootId) return new Set();
    const collected = new Set();
    const queue = [rootId];
    while (queue.length) {
        const currentId = queue.shift();
        if (!currentId || collected.has(currentId)) continue;
        const node = nodesById?.[currentId];
        if (!node) continue;
        collected.add(currentId);
        snapshotNodeVisibleChildIds(node).forEach((childId) => {
            if (!collected.has(childId)) queue.push(childId);
        });
    }
    return collected;
}

function buildExecutionTreeFromSnapshot(
    nodeId = S.treeRootNodeId,
    seen = new Set(),
    taskPaused = taskPauseDisplayActive(),
    showTerminal = treeShowTerminalEffective(),
    expandedNodeIds = treeExpandedNodeIds(),
    options = {},
) {
    const normalizedNodeId = String(nodeId || "").trim();
    if (!normalizedNodeId || seen.has(normalizedNodeId)) return null;
    const snapshotNode = treeSnapshotNode(normalizedNodeId);
    if (!snapshotNode) return null;
    seen.add(normalizedNodeId);
    const kind = String(snapshotNode.node_kind || "execution").trim().toLowerCase() || "execution";
    const status = String(snapshotNode.status || "unknown").trim().toLowerCase() || "unknown";
    const title = resolveNodeTitle(snapshotNode, snapshotNode);
    // 焦点视图：链上的节点只保留通往目标的那一个子节点；目标节点下只挂本轮子节点。
    const focusView = options.focusView || null;
    const focusPath = options.focusPath || null;
    const pathIndex = focusPath ? focusPath.indexOf(normalizedNodeId) : -1;
    const expanded = expandedNodeIds.has(normalizedNodeId);
    // 焦点视图的目标节点：折叠态记在视图上（定位进来时默认折叠，钮点开才放出子树）。
    const isFocusTarget = !!focusView && focusView.nodeId === normalizedNodeId;
    const folded = treeFoldedNodeIds().has(normalizedNodeId)
        || (isFocusTarget && focusView.targetFolded);
    let childIds = snapshotNodeVisibleChildIds(snapshotNode);
    if (focusView && pathIndex >= 0) {
        childIds = isFocusTarget
            ? (focusView.childIds.length ? focusView.childIds : snapshotNodeVisibleChildIds(snapshotNode))
            : [focusPath[pathIndex + 1]].map((item) => String(item || "").trim()).filter(Boolean);
    }
    const builtChildren = childIds
        .map((childId) => buildExecutionTreeFromSnapshot(childId, seen, taskPaused, showTerminal, expandedNodeIds, {
            focusView,
            focusPath,
        }))
        .filter(Boolean);
    const inspectionNodes = [];
    const childNodes = [];
    builtChildren.forEach((child) => {
        if (isAcceptanceNodeKind(child?.kind)) {
            // 验收节点无条件附着在被验收节点上：不参与默认过滤。
            inspectionNodes.push(child);
        } else if (!folded && (expanded || showTerminal || child?.contains_live)) {
            // contains_live：终态节点底下还有存活后代时必须显示，否则那些
            // 非终态节点连同祖先链一起消失，违反"非终态全部可见"与祖先链规则。
            childNodes.push(child);
        }
    });
    // 子树钮上的读数是直属子节点数（验收节点常驻显示，不计入）。
    const childCount = builtChildren.filter((child) => !isAcceptanceNodeKind(child?.kind)).length;
    // 默认过滤下会被藏起来的直属子节点数：它为零时"展开"没有可放出来的东西，
    // 钮就只剩"全部收起"这一个方向（任务终态整树自动铺开时正是这一档）。
    const hiddenChildCount = builtChildren.filter((child) => (
        !isAcceptanceNodeKind(child?.kind) && !(showTerminal || child?.contains_live)
    )).length;
    const subtreeToggle = (folded || (!expanded && hiddenChildCount > 0)) ? "expand" : "collapse";
    const containsLive = !isTerminalTreeNodeStatus(status)
        || builtChildren.some((child) => !!child?.contains_live);
    const inspectionPending = inspectionNodes.some((child) => !isTerminalTreeNodeStatus(child?.state));
    const effectiveIsPaused = effectiveTreeNodePaused(snapshotNode, taskPaused);
    const pausePending = !snapshotNode.is_paused && !!snapshotNode.pause_requested;
    const liveFrame = S.liveFrameMap?.[normalizedNodeId] || null;
    const inTurn = isLiveTurnFrame(liveFrame);
    // 已暂停的父节点底下还有在跑的节点：这是"暂停不停止子树"留下的形态（历史数据
    // 或显式 cascade=false）。徽章必须自己说出来，否则整棵树看着像"这条分支停了"。
    const subtreeRunningCount = effectiveIsPaused
        ? builtChildren.reduce((sum, child) => sum + countRunningTreeNodes(child), 0)
        : 0;
    const stateMeta = resolveTreeNodeStatusLabel(status, {
        kind,
        inTurn,
        modelInFlight: isModelRequestInFlightFrame(liveFrame),
        inspectionPending,
        isPaused: !!snapshotNode.is_paused,
        pauseRequested: !!snapshotNode.pause_requested,
        taskPaused,
        pauseReason: String(snapshotNode.pause_reason || "").trim(),
        phase: String(liveFrame?.phase || "").trim().toLowerCase(),
        standby: !!snapshotNode.continuous && !!snapshotNode.wait_external,
    });
    // 检验节点常驻显示后，"活跃"必须按真实在执行判定，否则每个未派发的检验节点
    // 都会被计入头部计数。
    const isActiveNode = !isTerminalTreeNodeStatus(status) && (inTurn || effectiveIsPaused);
    const activeNodeCount = (isActiveNode ? 1 : 0)
        + builtChildren.reduce((sum, child) => sum + treeNormalizeInt(child?.activeNodeCount, 0), 0);
    return {
        node_id: snapshotNode.node_id,
        parent_node_id: snapshotNode.parent_node_id,
        title: title.title,
        fullTitle: title.fullTitle,
        goal: title.goal,
        kind,
        state: status,
        visual_state: stateMeta.visualState,
        display_state: stateMeta.displayState,
        inspectionNodes,
        children: childNodes,
        activeNodeCount,
        contains_live: containsLive,
        expanded,
        pending_notice_count: Math.max(0, treeNormalizeInt(snapshotNode.pending_notice_count, 0)),
        child_count: childCount,
        hidden_child_count: hiddenChildCount,
        expanded,
        folded,
        subtree_toggle: subtreeToggle,
        parent_visible: snapshotNode.parent_visible !== false,
        acceptance_handshake_state: String(snapshotNode.acceptance_handshake_state || "").trim(),
        task_paused: taskPaused,
        effective_is_paused: effectiveIsPaused,
        is_paused: !!snapshotNode.is_paused,
        pause_requested: !!snapshotNode.pause_requested,
        pause_pending: pausePending,
        subtree_running_count: subtreeRunningCount,
        pause_reason: String(snapshotNode.pause_reason || "").trim(),
        pause_remark: String(snapshotNode.pause_remark || "").trim(),
    };
}

// 整树渲染与就地刷新共用的一份模型：焦点视图下只留「任务根 → 目标节点」这条链
// （目标下再挂本轮子节点），且整条链与本批子树都不过滤终态。
function buildCurrentTaskTreeView() {
    const focusView = treeFocusView();
    const focusPath = focusView ? treeFocusPathIds(focusView.nodeId) : null;
    // 父链顶端就是渲染起点：链断了（祖先不在快照里）时也从已知的最上层起画。
    const rootId = focusPath && focusPath.length ? focusPath[0] : S.treeRootNodeId;
    return buildExecutionTreeFromSnapshot(
        rootId,
        new Set(),
        taskPauseDisplayActive(),
        focusView ? true : treeShowTerminalEffective(),
        treeExpandedNodeIds(),
        { focusView, focusPath },
    );
}

// 一棵（已构建的）子树里还在执行的节点数：终态与已挂暂停位（含待生效）的不算。
// 只用于"父暂停 + 树还在动"的读数；非终态节点在树上必定可见，所以计数是完整的。
function countRunningTreeNodes(node) {
    if (!node) return 0;
    if (isTerminalTreeNodeStatus(node.state || node.status)) return 0;
    const self = (node.effective_is_paused || node.is_paused || node.pause_requested) ? 0 : 1;
    return self + treeViewChildren(node).reduce((sum, child) => sum + countRunningTreeNodes(child), 0);
}

function countVisibleTreeNodes(root, predicate = null) {
    let count = 0;
    const walk = (node) => {
        if (!node) return;
        if (!predicate || predicate(node)) count += 1;
        treeViewChildren(node).forEach(walk);
    };
    walk(root);
    return count;
}

function isTerminalTreeNodeStatus(status) {
    const normalized = String(status || "").trim().toLowerCase();
    return normalized === "success" || normalized === "failed";
}

function isActiveChildPipelineStatus(status) {
    const normalized = String(status || "").trim().toLowerCase();
    return normalized === "queued" || normalized === "running";
}

function isLiveTurnFrame(frame) {
    if (!frame || typeof frame !== "object") return false;
    if (frame.stale === true) return false;
    if (isWaitingForChildResultsFrame(frame)) return false;
    const phase = String(frame?.phase || "").trim().toLowerCase();
    if (phase === "before_model" || phase === "after_model" || phase === "message_distribution") return true;
    return (Array.isArray(frame?.tool_calls) ? frame.tool_calls : [])
        .some((item) => isActiveChildPipelineStatus(item?.status || ""));
}

function isWaitingForChildResultsFrame(frame) {
    if (!frame || typeof frame !== "object") return false;
    const phase = String(frame?.phase || "").trim().toLowerCase();
    if (phase === "waiting_children" || phase === "waiting_acceptance") return true;
    return (Array.isArray(frame?.child_pipelines) ? frame.child_pipelines : [])
        .some((item) => isActiveChildPipelineStatus(item?.status || ""));
}

const MODEL_REQUEST_IN_FLIGHT_MARKERS = new Set(["model.chat.dispatch", "model.chat.await_response"]);

function isModelRequestInFlightFrame(frame) {
    if (!frame || typeof frame !== "object" || frame.stale === true) return false;
    return MODEL_REQUEST_IN_FLIGHT_MARKERS.has(String(frame.await_marker || "").trim());
}

function analyzeExecutionTreeLayout(root) {
    const stats = {
        totalItems: 0,
        totalBoxes: 0,
        maxBreadth: 0,
        maxDepth: 0,
        rootChildren: Array.isArray(root?.children) ? root.children.length : 0,
    };
    if (!root) return stats;
    const breadthByDepth = new Map();
    const queue = [{ node: root, depth: 1 }];
    for (let index = 0; index < queue.length; index += 1) {
        const current = queue[index];
        const node = current?.node || null;
        const depth = Number(current?.depth || 1);
        if (!node) continue;
        const inspectionCount = Array.isArray(node?.inspectionNodes) ? node.inspectionNodes.length : 0;
        const children = Array.isArray(node?.children) ? node.children : [];
        stats.totalItems += 1;
        stats.totalBoxes += 1 + inspectionCount;
        stats.maxDepth = Math.max(stats.maxDepth, depth);
        breadthByDepth.set(depth, (breadthByDepth.get(depth) || 0) + 1);
        children.forEach((child) => queue.push({ node: child, depth: depth + 1 }));
    }
    breadthByDepth.forEach((count) => {
        if (count > stats.maxBreadth) stats.maxBreadth = count;
    });
    return stats;
}

function resolveExecutionTreeDensity(root) {
    const stats = analyzeExecutionTreeLayout(root);
    if (
        stats.maxBreadth >= 8
        || stats.totalItems >= 24
        || (stats.maxBreadth >= 6 && stats.totalBoxes >= 18)
        || (stats.rootChildren >= 7 && stats.totalItems >= 12)
    ) {
        return { mode: "dense", stats };
    }
    if (
        stats.maxBreadth >= 5
        || stats.totalItems >= 14
        || stats.totalBoxes >= 16
        || stats.rootChildren >= 5
    ) {
        return { mode: "wide", stats };
    }
    return { mode: "default", stats };
}

function truncateNodeTitle(text, maxChars = 20) {
    const chars = Array.from(String(text || ""));
    if (chars.length <= maxChars) return chars.join("");
    return `${chars.slice(0, maxChars).join("")}...`;
}

function repairAcceptanceTitle(text) {
    const raw = String(text || "").trim();
    if (!raw) return "";
    return raw.replace(/^鏈€缁堥獙鏀(?:讹細|:|：|\?)?/, "最终验收:");
}

function resolveNodeTitle(node, detail) {
    const nodeKind = String(detail?.node_kind || node?.node_kind || "").trim().toLowerCase();
    const goal = repairAcceptanceTitle(String(detail?.goal || "").trim());
    const rawTitle = goal || repairAcceptanceTitle(String(node?.title || node?.node_id || "").trim()) || String(node?.node_id || "");
    const acceptanceTitle = rawTitle.replace(/^accept\s*:\s*/i, "").trim();
    const fullTitle = nodeKind === "acceptance"
        ? (acceptanceTitle ? `检验 · ${acceptanceTitle}` : "检验")
        : rawTitle;
    return {
        goal: nodeKind === "acceptance" ? fullTitle : (goal || fullTitle),
        fullTitle,
        title: truncateNodeTitle(fullTitle, 20),
    };
}

function isAcceptanceNodeKind(kind) {
    return String(kind || "").trim().toLowerCase() === "acceptance";
}

function taskPauseDisplayActive(task = S.currentTask) {
    return !!(task?.is_paused || task?.pause_requested);
}

function effectiveTreeNodePaused(node, taskPaused = taskPauseDisplayActive()) {
    const status = String(node?.state || node?.status || "").trim().toLowerCase();
    // pause_requested 也算"已停/正在停"：落盘标志先行、安全边界后生效，这段窗口
    // 里节点已经不再被视为活跃（否则树会把一个正在停的节点算成在跑）。
    return !isTerminalTreeNodeStatus(status) && (taskPaused || !!node?.is_paused || !!node?.pause_requested);
}

function resolveTreeNodeStatusLabel(status, { kind = "", inTurn = false, modelInFlight = false, inspectionPending = false, isPaused = false, pauseRequested = false, taskPaused = false, pauseReason = "", phase = "", standby = false } = {}) {
    const normalizedStatus = String(status || "").trim().toLowerCase() || "unknown";
    if (taskPaused && !isTerminalTreeNodeStatus(normalizedStatus)) {
        return {
            visualState: normalizedStatus,
            displayState: "任务暂停",
        };
    }
    if (isPaused) {
        const abnormal = String(pauseReason || "").trim().toLowerCase() === "error";
        return {
            visualState: abnormal ? "paused_abnormal" : "paused",
            displayState: abnormal ? "\u6682\u505c\u00b7\u5f02\u5e38" : "\u6682\u505c\u00b7\u666e\u901a",
        };
    }
    // 暂停请求已提交、还没在安全边界落地：不能显示成运行中/等待中，否则操作员会
    // 以为点击没生效并再点一次（pause 是异步两阶段的，这段窗口必然存在）。
    if (pauseRequested && !isTerminalTreeNodeStatus(normalizedStatus)) {
        return { visualState: "paused", displayState: "\u6682\u505c\u4e2d\uff08\u5f85\u751f\u6548\uff09" };
    }
    if (isTerminalTreeNodeStatus(normalizedStatus)) {
        // 已提交但验收子节点还没结论：交付物还没被接受，不算完成。
        if (normalizedStatus === "success" && inspectionPending) {
            return { visualState: "waiting", displayState: "\u7b49\u5f85\u4e2d" };
        }
        return {
            visualState: normalizedStatus,
            displayState: normalizedStatus.toUpperCase(),
        };
    }
    const normalizedPhase = String(phase || "").trim().toLowerCase();
    if (normalizedPhase === "waiting_explicit" && standby) {
        return { visualState: "standby", displayState: "\u5f85\u547d" };
    }
    if (normalizedPhase === "waiting_explicit") {
        return { visualState: "waiting", displayState: "\u7b49\u5f85\uff08\u663e\u5f0f\uff09" };
    }
    if (normalizedPhase === "waiting_acceptance") {
        return { visualState: "waiting", displayState: "\u7b49\u5f85\uff08\u9a8c\u6536\u5f85\u51b3\uff09" };
    }
    if (!inTurn) {
        return { visualState: "waiting", displayState: "\u7b49\u5f85\u4e2d" };
    }
    if (modelInFlight) {
        // \u8bf7\u6c42\u4e2d\u662f\u8fd0\u884c\u4e2d\u7684\u4e00\u79cd\uff0c\u4e0d\u53e6\u8d77\u989c\u8272\uff1a\u6cbf\u7528\u6267\u884c\u84dd\uff0c\u53ea\u628a"\u5728\u7b49 API \u56de\u5b8c"\u8bf4\u51fa\u53e3\u3002
        return { visualState: "running", displayState: "\u8bf7\u6c42\u4e2d" };
    }
    if (normalizedPhase === "waiting_tool_results" || normalizedPhase === "tool_running") {
        return { visualState: "running", displayState: "\u8fd0\u884c\u4e2d\uff08\u5de5\u5177\u5728\u9014\uff09" };
    }
    return isAcceptanceNodeKind(kind)
        ? { visualState: "inspecting", displayState: "\u68c0\u9a8c\u4e2d" }
        : { visualState: "running", displayState: "\u8fd0\u884c\u4e2d" };
}

function treeViewChildren(node) {
    return [
        ...(Array.isArray(node?.inspectionNodes) ? node.inspectionNodes : []),
        ...(Array.isArray(node?.children) ? node.children : []),
    ];
}
