// 新会话空态概览：会话 / 任务 / 记忆三条互斥 token 车道。
// 数据来自 GET /api/ceo/overview；用量是后台增量快照。
const CEO_OVERVIEW_POLL_MS = 15000;
const CEO_OVERVIEW_DEBOUNCE_MS = 1500;
const CEO_OVERVIEW_LANES = [
    { key: "session", label: "会话消耗", icon: "message-square" },
    { key: "task", label: "任务消耗", icon: "list-checks" },
    { key: "memory", label: "记忆消耗", icon: "database" },
    { key: "total", label: "合计", icon: "sigma" },
];
// 统计口径：默认近 7 日，可切到至今；每一处读数都跟着这个开关走。
const CEO_OVERVIEW_RANGES = [
    { key: "last_7d", label: "7 日" },
    { key: "all_time", label: "至今" },
];

const CeoOverviewState = {
    visible: false,
    sessionId: "",
    range: "last_7d",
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

function ceoOverviewRangeLabel(range) {
    return (CEO_OVERVIEW_RANGES.find((item) => item.key === range) || CEO_OVERVIEW_RANGES[0]).label;
}

function ceoOverviewLaneMeta(lane, usage, range) {
    if (lane.key === "session") {
        return `${ceoOverviewCount(usage?.sessions?.[range])} 个会话 · ${ceoOverviewCount(usage?.turns?.[range])} 回合`;
    }
    if (lane.key === "task") return `${ceoOverviewCount(usage?.[range]?.call_count)} 次模型调用`;
    if (lane.key === "memory") return `${ceoOverviewCount(usage?.requests?.[range])} 次记忆请求`;
    return "";
}

function ceoOverviewShareBar(usage, range) {
    const lanes = CEO_OVERVIEW_LANES.slice(0, 3);
    const total = lanes.reduce((sum, lane) => sum + (Number(usage?.[lane.key]?.[range]?.total_tokens) || 0), 0);
    const wrap = ceoOverviewNode("div", "ceo-ov-share");
    const bar = ceoOverviewNode("div", "ceo-ov-share-bar");
    for (const lane of lanes) {
        const value = Number(usage?.[lane.key]?.[range]?.total_tokens) || 0;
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
        const value = Number(usage?.[lane.key]?.[range]?.total_tokens) || 0;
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

function ceoOverviewSumToday(usage) {
    const sum = { input_tokens: 0, output_tokens: 0, cache_hit_tokens: 0, call_count: 0, total_tokens: 0 };
    for (const lane of CEO_OVERVIEW_LANES.slice(0, 3)) {
        const today = usage?.[lane.key]?.today || {};
        for (const field of Object.keys(sum)) {
            sum[field] += Number(today[field]) || 0;
        }
    }
    return sum;
}

function ceoOverviewLaneCard(lane, usage, allUsage, range) {
    const scoped = usage?.[range] || {};
    const card = ceoOverviewNode("article", "ceo-ov-lane");
    card.dataset.lane = lane.key;

    const head = ceoOverviewNode("div", "ceo-ov-lane-head");
    head.appendChild(ceoOverviewIcon(lane.icon));
    head.appendChild(ceoOverviewNode("span", "ceo-ov-lane-label", lane.label));
    card.appendChild(head);

    const value = ceoOverviewNode("div", "ceo-ov-lane-value", ceoOverviewTokenText(scoped.total_tokens));
    value.title = ceoOverviewTokenTitle(scoped);
    card.appendChild(value);

    const stats = ceoOverviewNode("div", "ceo-ov-lane-stats");
    for (const [label, field] of [["输入", "input_tokens"], ["输出", "output_tokens"], ["缓存", "cache_hit_tokens"]]) {
        const stat = ceoOverviewNode("div", "ceo-ov-stat");
        stat.appendChild(ceoOverviewNode("span", "ceo-ov-stat-label", label));
        const statValue = ceoOverviewNode("span", "ceo-ov-stat-value", ceoOverviewTokenText(scoped[field]));
        statValue.title = ceoOverviewCount(scoped[field]);
        stat.appendChild(statValue);
        stats.appendChild(stat);
    }
    card.appendChild(stats);

    const today = lane.key === "total" ? ceoOverviewSumToday(allUsage) : (usage?.today || {});
    const foot = ceoOverviewNode("div", "ceo-ov-lane-foot");
    const chip = ceoOverviewNode("span", "ceo-ov-chip", `今日 +${ceoOverviewTokenText(today.total_tokens)}`);
    chip.title = ceoOverviewTokenTitle(today);
    foot.appendChild(chip);
    foot.appendChild(ceoOverviewNode("span", "ceo-ov-muted", `缓存命中 ${ceoOverviewCacheRatio(scoped)}%`));
    card.appendChild(foot);

    const meta = ceoOverviewLaneMeta(lane, usage, range);
    if (meta) card.appendChild(ceoOverviewNode("div", "ceo-ov-lane-meta", meta));
    if (lane.key === "total") card.appendChild(ceoOverviewShareBar(allUsage, range));

    if (lane.key === "task" || lane.key === "memory") {
        const breakdown = lane.key === "task" ? usage?.by_model?.[range] : usage?.by_op?.[range];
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

function ceoOverviewTopSessionsSection(rows, range) {
    const section = ceoOverviewNode("section", "ceo-ov-panel ceo-ov-top");
    const head = ceoOverviewNode("div", "ceo-ov-panel-head");
    head.appendChild(ceoOverviewIcon("flame"));
    head.appendChild(ceoOverviewNode("h3", "ceo-ov-panel-title", `消耗最高的会话 · ${ceoOverviewRangeLabel(range)}`));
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
    const rangeToggle = ceoOverviewNode("div", "ceo-ov-range");
    rangeToggle.setAttribute("role", "group");
    rangeToggle.setAttribute("aria-label", "统计范围");
    for (const option of CEO_OVERVIEW_RANGES) {
        const button = ceoOverviewNode("button", "ceo-ov-range-button", option.label);
        button.type = "button";
        const active = CeoOverviewState.range === option.key;
        if (active) button.classList.add("is-active");
        button.setAttribute("aria-pressed", String(active));
        button.addEventListener("click", () => {
            if (CeoOverviewState.range === option.key) return;
            CeoOverviewState.range = option.key;
            renderCeoOverview();
        });
        rangeToggle.appendChild(button);
    }
    header.appendChild(rangeToggle);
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
    const range = CeoOverviewState.range;
    const lanes = ceoOverviewNode("section", "ceo-ov-lanes");
    for (const lane of CEO_OVERVIEW_LANES) {
        lanes.appendChild(ceoOverviewLaneCard(lane, usage[lane.key] || {}, usage, range));
    }
    inner.appendChild(lanes);

    if (Array.isArray(data?.trend) && data.trend.length) {
        inner.appendChild(ceoOverviewTrendSection(data.trend));
    }

    const topRows = Array.isArray(data?.top_sessions?.[range]) ? data.top_sessions[range] : [];
    const topSessions = topRows.filter((row) => (Number(row?.total_tokens) || 0) > 0);
    if (topSessions.length) inner.appendChild(ceoOverviewTopSessionsSection(topSessions.slice(0, 5), range));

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
