// 新会话空态概览：会话 / 任务 / 记忆三条互斥 token 车道 + 运行态计数。
// 数据来自 GET /api/ceo/overview；用量是后台增量快照，状态计数随请求现算。
const CEO_OVERVIEW_POLL_MS = 15000;
const CEO_OVERVIEW_DEBOUNCE_MS = 1500;
const CEO_OVERVIEW_LANES = [
    { key: "session", label: "会话消耗", icon: "message-square" },
    { key: "task", label: "任务消耗", icon: "list-checks" },
    { key: "memory", label: "记忆消耗", icon: "brain" },
    { key: "total", label: "合计", icon: "sigma" },
];

const CeoOverviewState = {
    visible: false,
    sessionId: "",
    data: null,
    error: "",
    pollTimerId: 0,
    debounceTimerId: 0,
    requestToken: 0,
};

function ceoOverviewRoot() {
    return document.getElementById("ceo-overview");
}

function ceoOverviewNode(tag, className = "", text = "") {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== "" && text !== null && text !== undefined) node.textContent = String(text);
    return node;
}

function ceoOverviewIcon(name) {
    const icon = document.createElement("i");
    icon.setAttribute("data-lucide", name);
    icon.setAttribute("aria-hidden", "true");
    return icon;
}

function ceoOverviewCount(value) {
    const n = Math.max(0, Math.round(Number(value) || 0));
    return n.toLocaleString("zh-CN");
}

function ceoOverviewTokenText(value) {
    const n = Math.max(0, Number(value) || 0);
    if (n >= 1e8) return `${(n / 1e8).toFixed(n >= 1e10 ? 1 : 2)} 亿`;
    if (n >= 1e4) return `${(n / 1e4).toFixed(n >= 1e6 ? 0 : 1)} 万`;
    return ceoOverviewCount(n);
}

function ceoOverviewTokenTitle(usage) {
    return `输入 ${ceoOverviewCount(usage?.input_tokens)} · 输出 ${ceoOverviewCount(usage?.output_tokens)} · 缓存 ${ceoOverviewCount(usage?.cache_hit_tokens)}`;
}

function ceoOverviewCacheRatio(usage) {
    const input = Number(usage?.input_tokens) || 0;
    const cache = Number(usage?.cache_hit_tokens) || 0;
    const prompt = input + cache;
    return prompt > 0 ? Math.round((cache / prompt) * 100) : 0;
}

function ceoOverviewStatusLabel(status) {
    return {
        in_progress: "进行中",
        success: "已完成",
        failed: "失败",
        paused: "已暂停",
        cancelled: "已取消",
        pending: "排队中",
    }[String(status || "").trim().toLowerCase()] || String(status || "");
}

function ceoOverviewLaneMeta(lane, usage) {
    if (lane.key === "session") return `${ceoOverviewCount(usage?.sessions)} 个会话 · ${ceoOverviewCount(usage?.turns)} 回合`;
    if (lane.key === "task") return `${ceoOverviewCount(usage?.call_count)} 次模型调用`;
    if (lane.key === "memory") return `${ceoOverviewCount(usage?.requests)} 次记忆请求`;
    return "";
}

function ceoOverviewShareBar(usage) {
    const lanes = CEO_OVERVIEW_LANES.slice(0, 3);
    const total = lanes.reduce((sum, lane) => sum + (Number(usage?.[lane.key]?.total_tokens) || 0), 0);
    const wrap = ceoOverviewNode("div", "ceo-ov-share");
    const bar = ceoOverviewNode("div", "ceo-ov-share-bar");
    for (const lane of lanes) {
        const value = Number(usage?.[lane.key]?.total_tokens) || 0;
        const share = total > 0 ? value / total : 0;
        const segment = ceoOverviewNode("span", "ceo-ov-share-segment");
        segment.dataset.lane = lane.key;
        segment.style.flexGrow = String(Math.max(share, 0));
        segment.style.display = share > 0 ? "" : "none";
        bar.appendChild(segment);
    }
    wrap.appendChild(bar);
    const legend = ceoOverviewNode("div", "ceo-ov-share-legend");
    for (const lane of lanes) {
        const value = Number(usage?.[lane.key]?.total_tokens) || 0;
        const percent = total > 0 ? Math.round((value / total) * 100) : 0;
        const item = ceoOverviewNode("span", "ceo-ov-share-item");
        const dot = ceoOverviewNode("span", "ceo-ov-legend-dot");
        dot.dataset.lane = lane.key;
        item.appendChild(dot);
        item.appendChild(ceoOverviewNode("span", "", `${lane.label.replace("消耗", "")} ${percent}%`));
        legend.appendChild(item);
    }
    wrap.appendChild(legend);
    return wrap;
}

function ceoOverviewLaneCard(lane, usage, allUsage) {
    const card = ceoOverviewNode("article", "ceo-ov-lane");
    card.dataset.lane = lane.key;

    const head = ceoOverviewNode("div", "ceo-ov-lane-head");
    head.appendChild(ceoOverviewIcon(lane.icon));
    head.appendChild(ceoOverviewNode("span", "ceo-ov-lane-label", lane.label));
    card.appendChild(head);

    const value = ceoOverviewNode("div", "ceo-ov-lane-value", ceoOverviewTokenText(usage?.total_tokens));
    value.title = ceoOverviewTokenTitle(usage);
    card.appendChild(value);

    const sub = ceoOverviewNode("div", "ceo-ov-lane-sub");
    sub.appendChild(ceoOverviewNode("span", "", `输入 ${ceoOverviewTokenText(usage?.input_tokens)}`));
    sub.appendChild(ceoOverviewNode("span", "", `输出 ${ceoOverviewTokenText(usage?.output_tokens)}`));
    sub.appendChild(ceoOverviewNode("span", "", `缓存 ${ceoOverviewTokenText(usage?.cache_hit_tokens)}`));
    card.appendChild(sub);

    const foot = ceoOverviewNode("div", "ceo-ov-lane-foot");
    if (lane.key !== "total") {
        const today = usage?.today || {};
        const chip = ceoOverviewNode("span", "ceo-ov-chip", `今日 +${ceoOverviewTokenText(today.total_tokens)}`);
        chip.title = ceoOverviewTokenTitle(today);
        foot.appendChild(chip);
        foot.appendChild(ceoOverviewNode("span", "ceo-ov-muted", `缓存命中 ${ceoOverviewCacheRatio(usage)}%`));
    } else {
        foot.appendChild(ceoOverviewNode("span", "ceo-ov-muted", "三条车道互不重叠"));
    }
    card.appendChild(foot);

    const meta = ceoOverviewLaneMeta(lane, usage);
    if (meta) card.appendChild(ceoOverviewNode("div", "ceo-ov-lane-meta", meta));
    if (lane.key === "total") card.appendChild(ceoOverviewShareBar(allUsage));

    if (lane.key === "task" || lane.key === "memory") {
        const breakdown = lane.key === "task" ? usage?.by_model : usage?.by_op;
        const rows = Object.entries(breakdown || {}).slice(0, 3);
        if (rows.length) {
            const list = ceoOverviewNode("div", "ceo-ov-breakdown");
            for (const [name, item] of rows) {
                const row = ceoOverviewNode("div", "ceo-ov-breakdown-row");
                row.appendChild(ceoOverviewNode("span", "ceo-ov-breakdown-name", name));
                row.appendChild(ceoOverviewNode("span", "ceo-ov-breakdown-value", ceoOverviewTokenText(item?.total_tokens)));
                list.appendChild(row);
            }
            card.appendChild(list);
        }
    }
    return card;
}

function ceoOverviewTrendSection(trend) {
    const section = ceoOverviewNode("section", "ceo-ov-panel ceo-ov-trend");
    const head = ceoOverviewNode("div", "ceo-ov-panel-head");
    head.appendChild(ceoOverviewNode("h3", "ceo-ov-panel-title", "近 7 日消耗"));
    const legend = ceoOverviewNode("div", "ceo-ov-legend");
    for (const lane of CEO_OVERVIEW_LANES.slice(0, 3)) {
        const item = ceoOverviewNode("span", "ceo-ov-legend-item");
        const dot = ceoOverviewNode("span", "ceo-ov-legend-dot");
        dot.dataset.lane = lane.key;
        item.appendChild(dot);
        item.appendChild(ceoOverviewNode("span", "", lane.label.replace("消耗", "")));
        legend.appendChild(item);
    }
    head.appendChild(legend);
    section.appendChild(head);

    const days = Array.isArray(trend) ? trend : [];
    const peak = days.reduce((max, day) => Math.max(max, Number(day?.total?.total_tokens) || 0), 0);
    const bars = ceoOverviewNode("div", "ceo-ov-bars");
    for (const day of days) {
        const column = ceoOverviewNode("div", "ceo-ov-bar-column");
        column.title = `${day?.date || ""}｜会话 ${ceoOverviewTokenText(day?.session?.total_tokens)}｜任务 ${ceoOverviewTokenText(day?.task?.total_tokens)}｜记忆 ${ceoOverviewTokenText(day?.memory?.total_tokens)}`;
        const track = ceoOverviewNode("div", "ceo-ov-bar-track");
        const total = Number(day?.total?.total_tokens) || 0;
        const height = peak > 0 ? Math.max(total > 0 ? 6 : 0, Math.round((total / peak) * 100)) : 0;
        const stack = ceoOverviewNode("div", "ceo-ov-bar-stack");
        stack.style.height = `${height}%`;
        for (const lane of CEO_OVERVIEW_LANES.slice(0, 3)) {
            const usage = day?.[lane.key] || {};
            const share = total > 0 ? (Number(usage.total_tokens) || 0) / total : 0;
            const segment = ceoOverviewNode("span", "ceo-ov-bar-segment");
            segment.dataset.lane = lane.key;
            segment.style.flexGrow = String(Math.max(share, 0));
            segment.style.display = share > 0 ? "" : "none";
            stack.appendChild(segment);
        }
        track.appendChild(stack);
        column.appendChild(track);
        column.appendChild(ceoOverviewNode("span", "ceo-ov-bar-label", String(day?.date || "").slice(5)));
        column.appendChild(ceoOverviewNode("span", "ceo-ov-bar-total", ceoOverviewTokenText(total)));
        bars.appendChild(column);
    }
    section.appendChild(bars);
    return section;
}

function ceoOverviewRow(label, parts) {
    const row = ceoOverviewNode("div", "ceo-ov-row");
    row.appendChild(ceoOverviewNode("span", "ceo-ov-row-label", label));
    const value = ceoOverviewNode("span", "ceo-ov-row-value");
    for (const part of parts) {
        if (!part) continue;
        if (typeof part === "string") {
            value.appendChild(ceoOverviewNode("span", "ceo-ov-muted", part));
        } else {
            const chip = ceoOverviewNode("span", "ceo-ov-chip");
            chip.dataset.tone = part.tone || "neutral";
            chip.textContent = part.text;
            value.appendChild(chip);
        }
    }
    row.appendChild(value);
    return row;
}

function ceoOverviewRunningPanel(data) {
    const panel = ceoOverviewNode("section", "ceo-ov-panel");
    const head = ceoOverviewNode("div", "ceo-ov-panel-head");
    head.appendChild(ceoOverviewIcon("activity"));
    head.appendChild(ceoOverviewNode("h3", "ceo-ov-panel-title", "运行中"));
    panel.appendChild(head);

    const sessions = data?.sessions || {};
    panel.appendChild(ceoOverviewRow("会话", [
        { text: `运行 ${ceoOverviewCount(sessions.running)}`, tone: sessions.running ? "brand" : "neutral" },
        { text: `暂停 ${ceoOverviewCount(sessions.paused)}`, tone: sessions.paused ? "warning" : "neutral" },
        { text: `报错 ${ceoOverviewCount(sessions.error)}`, tone: sessions.error ? "danger" : "neutral" },
        { text: `待中断 ${ceoOverviewCount(sessions.pending_interrupts)}`, tone: sessions.pending_interrupts ? "warning" : "neutral" },
    ]));

    const tasks = data?.tasks || {};
    const byStatus = tasks.by_status || {};
    panel.appendChild(ceoOverviewRow("任务", [
        { text: `进行中 ${ceoOverviewCount(byStatus.in_progress)}`, tone: byStatus.in_progress ? "brand" : "neutral" },
        { text: `待命 ${ceoOverviewCount(tasks.standby)}`, tone: tasks.standby ? "info" : "neutral" },
        { text: `未读 ${ceoOverviewCount(tasks.unread)}`, tone: tasks.unread ? "warning" : "neutral" },
        `节点 ${ceoOverviewCount(tasks.nodes)}`,
    ]));

    const toolJobs = data?.tool_jobs || {};
    panel.appendChild(ceoOverviewRow("后台工具", [
        { text: `作业运行 ${ceoOverviewCount(toolJobs.running)}`, tone: toolJobs.running ? "brand" : "neutral" },
        { text: `进程 ${ceoOverviewCount(toolJobs.owned_processes)}`, tone: toolJobs.owned_processes ? "info" : "neutral" },
    ]));

    const subscriptions = data?.subscriptions || {};
    panel.appendChild(ceoOverviewRow("事件订阅", [
        { text: `启用 ${ceoOverviewCount(subscriptions.enabled)}`, tone: subscriptions.enabled ? "brand" : "neutral" },
        `共 ${ceoOverviewCount(subscriptions.total)}`,
    ]));

    const worker = data?.worker || {};
    const workerParts = [
        { text: worker.online ? "在线" : "离线", tone: worker.online ? "success" : "danger" },
    ];
    if (worker.tool_pressure_state) workerParts.push(`工具压力 ${worker.tool_pressure_state}`);
    if (worker.node_running || worker.node_waiting) {
        workerParts.push(`节点队列 ${ceoOverviewCount(worker.node_running)}/${ceoOverviewCount(worker.node_waiting)}`);
    }
    panel.appendChild(ceoOverviewRow("Worker", workerParts));
    return panel;
}

function ceoOverviewAttentionPanel(data) {
    const panel = ceoOverviewNode("section", "ceo-ov-panel");
    const head = ceoOverviewNode("div", "ceo-ov-panel-head");
    head.appendChild(ceoOverviewIcon("bell"));
    head.appendChild(ceoOverviewNode("h3", "ceo-ov-panel-title", "需要你处理"));
    panel.appendChild(head);

    const attention = data?.attention || {};
    panel.appendChild(ceoOverviewRow("节点暂停", [
        { text: `待处置 ${ceoOverviewCount(attention.node_pauses)}`, tone: attention.node_pauses ? "warning" : "neutral" },
        `未送达 ${ceoOverviewCount(attention.node_pauses_undelivered)}`,
    ]));

    panel.appendChild(ceoOverviewRow("失速告警", [
        { text: `${ceoOverviewCount(attention.stall_alerts)} 条`, tone: attention.stall_alerts ? "danger" : "neutral" },
    ]));

    const tasks = data?.tasks || {};
    const failed = Number(tasks.by_status?.failed) || 0;
    const failureParts = [{ text: `失败 ${ceoOverviewCount(failed)}`, tone: failed ? "danger" : "neutral" }];
    const failureClasses = Object.entries(tasks.failure_classes || {}).slice(0, 2);
    for (const [name, count] of failureClasses) failureParts.push(`${name} ${ceoOverviewCount(count)}`);
    panel.appendChild(ceoOverviewRow("任务失败", failureParts));

    const memory = data?.memory || {};
    panel.appendChild(ceoOverviewRow("记忆队列", [
        { text: `待处理 ${ceoOverviewCount(memory.queue_depth)}`, tone: memory.queue_depth ? "info" : "neutral" },
        { text: `dream 待整理 ${ceoOverviewCount(memory.dream_pending)}`, tone: memory.dream_pending ? "warning" : "neutral" },
        { text: `失败批次 ${ceoOverviewCount(memory.failed_batches)}`, tone: memory.failed_batches ? "danger" : "neutral" },
    ]));

    if (memory.dream_last_error) {
        panel.appendChild(ceoOverviewRow("dream 报错", [String(memory.dream_last_error).slice(0, 80)]));
    }
    return panel;
}

function ceoOverviewTopSessionsSection(rows) {
    const section = ceoOverviewNode("section", "ceo-ov-panel ceo-ov-top");
    const head = ceoOverviewNode("div", "ceo-ov-panel-head");
    head.appendChild(ceoOverviewIcon("flame"));
    head.appendChild(ceoOverviewNode("h3", "ceo-ov-panel-title", "消耗最高的会话"));
    section.appendChild(head);

    const list = ceoOverviewNode("div", "ceo-ov-top-list");
    const peak = rows.reduce((max, row) => Math.max(max, Number(row?.total_tokens) || 0), 0);
    for (const row of rows) {
        const item = ceoOverviewNode("div", "ceo-ov-top-row");
        const sessionId = String(row?.session_id || "").trim();
        if (sessionId) {
            item.classList.add("is-clickable");
            item.setAttribute("role", "button");
            item.tabIndex = 0;
            const activate = () => {
                if (typeof activateCeoSession === "function") void activateCeoSession(sessionId);
            };
            item.addEventListener("click", activate);
            item.addEventListener("keydown", (event) => {
                if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    activate();
                }
            });
        }
        const title = ceoOverviewNode("span", "ceo-ov-top-title", String(row?.title || row?.file || ""));
        item.appendChild(title);
        const bar = ceoOverviewNode("span", "ceo-ov-top-bar");
        const fill = ceoOverviewNode("span", "ceo-ov-top-fill");
        fill.style.width = `${peak > 0 ? Math.max(2, Math.round(((Number(row?.total_tokens) || 0) / peak) * 100)) : 0}%`;
        bar.appendChild(fill);
        item.appendChild(bar);
        const value = ceoOverviewNode("span", "ceo-ov-top-value", ceoOverviewTokenText(row?.total_tokens));
        value.title = ceoOverviewTokenTitle(row);
        item.appendChild(value);
        list.appendChild(item);
    }
    section.appendChild(list);
    return section;
}

function renderCeoOverview() {
    const root = ceoOverviewRoot();
    if (!root) return;
    const data = CeoOverviewState.data;
    const inner = ceoOverviewNode("div", "ceo-ov-inner");

    const header = ceoOverviewNode("header", "ceo-ov-header");
    const titleGroup = ceoOverviewNode("div", "ceo-ov-title-group");
    titleGroup.appendChild(ceoOverviewNode("h2", "ceo-ov-title", "概览"));
    titleGroup.appendChild(ceoOverviewNode("span", "ceo-ov-subtitle", "新会话 · 发送内容后开始对话"));
    header.appendChild(titleGroup);

    const meta = ceoOverviewNode("div", "ceo-ov-meta");
    const generated = String(data?.generated_at || "").trim();
    const stamp = generated
        ? `数据截至 ${typeof formatCompactTime === "function" ? formatCompactTime(generated) : generated}`
        : (data?.pending ? "统计中…" : "暂无数据");
    meta.appendChild(ceoOverviewNode("span", "ceo-ov-muted", stamp));
    const refresh = ceoOverviewNode("button", "ceo-ov-refresh");
    refresh.type = "button";
    refresh.appendChild(ceoOverviewIcon("refresh-cw"));
    refresh.appendChild(ceoOverviewNode("span", "", "刷新"));
    refresh.addEventListener("click", () => void refreshCeoOverview());
    meta.appendChild(refresh);
    header.appendChild(meta);
    inner.appendChild(header);

    const usage = data?.usage || {};
    const lanes = ceoOverviewNode("section", "ceo-ov-lanes");
    for (const lane of CEO_OVERVIEW_LANES) {
        lanes.appendChild(ceoOverviewLaneCard(lane, usage[lane.key] || {}, usage));
    }
    inner.appendChild(lanes);

    if (Array.isArray(data?.trend) && data.trend.length) {
        inner.appendChild(ceoOverviewTrendSection(data.trend));
    }

    const columns = ceoOverviewNode("div", "ceo-ov-columns");
    columns.appendChild(ceoOverviewRunningPanel(data));
    columns.appendChild(ceoOverviewAttentionPanel(data));
    inner.appendChild(columns);

    const topSessions = (Array.isArray(data?.top_sessions) ? data.top_sessions : []).filter(
        (row) => (Number(row?.total_tokens) || 0) > 0
    );
    if (topSessions.length) inner.appendChild(ceoOverviewTopSessionsSection(topSessions.slice(0, 5)));

    root.replaceChildren(inner);
    if (typeof icons === "function") icons();
}

function ceoOverviewSetVisible(visible, sessionId = "") {
    const root = ceoOverviewRoot();
    if (!root) return;
    CeoOverviewState.visible = !!visible;
    CeoOverviewState.sessionId = String(sessionId || "");
    root.hidden = !visible;
    if (!visible) {
        ceoOverviewStopPolling();
        return;
    }
    if (!CeoOverviewState.data) renderCeoOverview();
    ceoOverviewStartPolling();
}

function ceoOverviewStartPolling() {
    if (CeoOverviewState.pollTimerId) return;
    CeoOverviewState.pollTimerId = window.setInterval(() => {
        void refreshCeoOverview();
    }, CEO_OVERVIEW_POLL_MS);
}

function ceoOverviewStopPolling() {
    if (CeoOverviewState.pollTimerId) {
        window.clearInterval(CeoOverviewState.pollTimerId);
        CeoOverviewState.pollTimerId = 0;
    }
    if (CeoOverviewState.debounceTimerId) {
        window.clearTimeout(CeoOverviewState.debounceTimerId);
        CeoOverviewState.debounceTimerId = 0;
    }
}

async function refreshCeoOverview() {
    if (!CeoOverviewState.visible) return;
    const token = ++CeoOverviewState.requestToken;
    try {
        const data = await ApiClient.getCeoOverview();
        if (token !== CeoOverviewState.requestToken) return;
        CeoOverviewState.data = data || {};
        CeoOverviewState.error = "";
    } catch (error) {
        if (token !== CeoOverviewState.requestToken) return;
        CeoOverviewState.error = String(error?.message || error || "");
    }
    renderCeoOverview();
}

// 会话目录 / 后台作业帧到达时只标脏：防抖后重拉一次，避免逐帧打接口。
function notifyCeoOverviewChanged() {
    if (!CeoOverviewState.visible) return;
    if (CeoOverviewState.debounceTimerId) return;
    CeoOverviewState.debounceTimerId = window.setTimeout(() => {
        CeoOverviewState.debounceTimerId = 0;
        void refreshCeoOverview();
    }, CEO_OVERVIEW_DEBOUNCE_MS);
}

function syncCeoOverview({ sessionId = "", empty = false } = {}) {
    if (!empty) {
        ceoOverviewSetVisible(false);
        return;
    }
    const wasVisible = CeoOverviewState.visible;
    ceoOverviewSetVisible(true, sessionId);
    if (!wasVisible || !CeoOverviewState.data) void refreshCeoOverview();
}

function hideCeoOverview() {
    ceoOverviewSetVisible(false);
}
