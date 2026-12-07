// 记忆页状态层：三列加载与分页、轮询、失败提示。渲染在 org_graph_app.js。

// 三列是全来源聚合读：不再按会话切换，带上域键反而会退化成单域视图。
function memoryScopeQuery() {
    return "";
}

// 「查看记忆」窗口的域：默认全局；切到私有后由「选择会话或任务」定到具体域。
function ensureMemoryDomainState() {
    if (!Array.isArray(S.memoryDomains)) S.memoryDomains = [];
    if (typeof S.memoryDomainsLoaded !== "boolean") S.memoryDomainsLoaded = false;
    if (!S.memoryBrowserDomain || typeof S.memoryBrowserDomain !== "object") {
        S.memoryBrowserDomain = { mode: "global", domainKey: "global", label: "全局记忆" };
    }
    if (!S.memoryDomainPicker || typeof S.memoryDomainPicker !== "object") {
        S.memoryDomainPicker = { open: false, loading: false, error: "", tab: "dm" };
    }
}

function memoryBrowserDomainQuery() {
    ensureMemoryDomainState();
    // 私有模式还没选域时返回空串：调用方必须先让操作员选，绝不能静默回落到全局。
    return String(S.memoryBrowserDomain.domainKey || "").trim();
}

function memoryBrowserDomainLabel() {
    ensureMemoryDomainState();
    return String(S.memoryBrowserDomain.label || "全局记忆");
}

async function loadMemoryDomains({ force = false } = {}) {
    ensureMemoryDomainState();
    if (S.memoryDomainsLoaded && !force) return;
    try {
        const payload = await ApiClient.getMemoryDomains();
        S.memoryDomains = Array.isArray(payload?.items) ? payload.items : [];
    } catch (error) {
        void error;
        S.memoryDomains = [];
    }
    S.memoryDomainsLoaded = true;
}

function setMemoryBrowserDomainMode(mode) {
    ensureMemoryDomainState();
    const next = String(mode || "").trim();
    if (next !== "global" && next !== "private") return;
    if (S.memoryBrowserDomain.mode === next) return;
    S.memoryBrowserDomain = next === "global"
        ? { mode: "global", domainKey: "global", label: "全局记忆" }
        : { mode: "private", domainKey: "", label: "" };
    renderMemoryBrowserDomainBar();
    void reloadMemoryBrowserForDomain();
}

function selectMemoryBrowserDomain(domainKey, label) {
    ensureMemoryDomainState();
    const key = String(domainKey || "").trim();
    if (!key) return;
    S.memoryBrowserDomain = { mode: "private", domainKey: key, label: String(label || key) };
    closeMemoryDomainPicker();
    renderMemoryBrowserDomainBar();
    void reloadMemoryBrowserForDomain();
}

async function reloadMemoryBrowserForDomain() {
    if (!S.memoryBrowser || !S.memoryBrowser.open) return;
    await loadMemoryBrowser();
    if (S.memoryNotePreview?.open && S.memoryNotePreview.mode === "index") await loadMemoryIndexNotes();
}

async function openMemoryDomainPicker() {
    ensureMemoryDomainState();
    const state = S.memoryDomainPicker;
    if (state.open) return;
    state.open = true;
    state.loading = true;
    state.error = "";
    renderMemoryDomainPicker();
    await loadMemoryDomains({ force: true });
    state.loading = false;
    renderMemoryDomainPicker();
}

function closeMemoryDomainPicker() {
    ensureMemoryDomainState();
    S.memoryDomainPicker.open = false;
    S.memoryDomainPicker.loading = false;
    S.memoryDomainPicker.error = "";
    renderMemoryDomainPicker();
}

function setMemoryDomainPickerTab(kind) {
    ensureMemoryDomainState();
    const next = String(kind || "").trim();
    if (!["dm", "session", "group", "task"].includes(next)) return;
    S.memoryDomainPicker.tab = next;
    renderMemoryDomainPicker();
}

// 行级写操作（取消 / 重试 / 放弃 / 取全文）按行自己的域走，聚合读面每行都带域键。
function memoryRowDomainKey(kind, key) {
    const normalizedKind = String(kind || "").trim();
    const normalizedKey = String(key || "").trim();
    const rows = normalizedKind === "processed"
        ? S.memoryProcessedItems
        : normalizedKind === "failed"
            ? S.memoryFailedItems
            : S.memoryQueueItems;
    const match = (Array.isArray(rows) ? rows : []).find((item) => {
        if (normalizedKind === "processed") return String(item?.batch_id || "").trim() === normalizedKey;
        if (normalizedKind === "failed") return String(item?.failed_id || "").trim() === normalizedKey;
        return String(item?.request_id || "").trim() === normalizedKey;
    });
    return String(match?.domain_key || "").trim();
}

function ensureMemoryLocalSyncState() {
    if (!S.memoryLocalSync || typeof S.memoryLocalSync !== "object") {
        S.memoryLocalSync = {
            open: false,
            loading: false,
            busy: false,
            error: "",
            items: [],
            draft: {},
            tab: "dm",
        };
    }
    const state = S.memoryLocalSync;
    if (typeof state.loading !== "boolean") state.loading = false;
    if (typeof state.busy !== "boolean") state.busy = false;
    if (typeof state.error !== "string") state.error = "";
    if (!Array.isArray(state.items)) state.items = [];
    if (!state.draft || typeof state.draft !== "object") state.draft = {};
    if (!["dm", "group"].includes(String(state.tab || ""))) state.tab = "dm";
    return state;
}

function setMemoryLocalSyncTab(kind) {
    const state = ensureMemoryLocalSyncState();
    const next = String(kind || "").trim();
    if (!["dm", "group"].includes(next) || state.tab === next) return;
    state.tab = next;
    renderMemoryLocalSyncSettings();
}

function memoryLocalSyncInitialMode(item) {
    if (item?.override_enabled === true) return "enabled";
    if (item?.override_enabled === false) return "disabled";
    return "inherit";
}

function memoryLocalSyncMode(item) {
    const state = ensureMemoryLocalSyncState();
    const key = String(item?.session_key || "");
    return Object.prototype.hasOwnProperty.call(state.draft, key)
        ? String(state.draft[key] || "inherit")
        : memoryLocalSyncInitialMode(item);
}

// 勾选框语义是「隔离」：勾上＝该会话不读本地记忆（后端 mode=disabled）。
function memoryLocalSyncChecked(item) {
    const mode = memoryLocalSyncMode(item);
    if (mode === "enabled") return false;
    if (mode === "disabled") return true;
    return !Boolean(item?.default_enabled);
}

function memoryLocalSyncDirty() {
    const state = ensureMemoryLocalSyncState();
    return Object.keys(state.draft || {}).length > 0;
}

function setMemoryLocalSyncSession(sessionKey, isolated) {
    const state = ensureMemoryLocalSyncState();
    const key = String(sessionKey || "").trim();
    const item = state.items.find((entry) => String(entry?.session_key || "") === key);
    if (!item || state.busy) return;
    const initial = memoryLocalSyncInitialMode(item);
    let next = "inherit";
    if (isolated) next = item.default_enabled ? "disabled" : "inherit";
    else next = item.default_enabled ? "inherit" : "enabled";
    if (next === initial) delete state.draft[key];
    else state.draft[key] = next;
    renderMemoryLocalSyncSettings();
}

function memoryLocalSyncChanges() {
    const state = ensureMemoryLocalSyncState();
    return Object.entries(state.draft || {})
        .map(([session_key, mode]) => ({ session_key, mode }))
        .filter((item) => item.session_key && item.mode);
}

async function loadMemoryLocalSyncSessions() {
    const state = ensureMemoryLocalSyncState();
    state.loading = true;
    state.error = "";
    renderMemoryLocalSyncSettings();
    try {
        const payload = await ApiClient.getMemoryLocalSyncSessions();
        state.items = Array.isArray(payload?.items) ? payload.items : [];
        state.draft = {};
    } catch (error) {
        state.error = String(error?.message || "隔离设置加载失败").trim() || "隔离设置加载失败";
    } finally {
        state.loading = false;
        renderMemoryLocalSyncSettings();
    }
}

async function openMemoryLocalSyncSettings() {
    const state = ensureMemoryLocalSyncState();
    if (state.open) return;
    state.open = true;
    state.items = [];
    state.draft = {};
    state.tab = "dm";
    renderMemoryLocalSyncSettings();
    await loadMemoryLocalSyncSessions();
}

function closeMemoryLocalSyncSettings() {
    const state = ensureMemoryLocalSyncState();
    if (state.busy) return;
    state.open = false;
    state.loading = false;
    state.error = "";
    state.items = [];
    state.draft = {};
    renderMemoryLocalSyncSettings();
}

function stopMemoryViewAutoRefresh() {
    if (S.memoryPollIntervalId) {
        window.clearInterval(S.memoryPollIntervalId);
        S.memoryPollIntervalId = null;
    }
}

function startMemoryViewAutoRefresh() {
    if (S.memoryPollIntervalId) return;
    S.memoryPollIntervalId = window.setInterval(() => {
        if (S.view !== "memory") return;
        void loadMemoryView({ quiet: true });
    }, MEMORY_VIEW_POLL_MS);
}

async function loadMoreMemoryQueue() {
    if (S.memoryBusy || !S.memoryQueueHasMore) return;
    S.memoryBusy = true;
    renderMemoryView();
    try {
        const payload = await ApiClient.getMemoryQueue({
            limit: S.memoryQueuePageSize,
            offset: S.memoryQueueItems.length,
            scope: memoryScopeQuery(),
        });
        S.memoryQueueItems = [...S.memoryQueueItems, ...(Array.isArray(payload?.items) ? payload.items : [])];
        S.memoryQueueTotal = normalizeInt(payload?.total, S.memoryQueueTotal);
        S.memoryQueueHasMore = !!payload?.hasMore;
    } catch (error) {
        showToast({ title: "加载失败", text: error?.message || "记忆队列加载失败", kind: "error" });
    } finally {
        S.memoryBusy = false;
        renderMemoryView();
    }
}

async function loadMoreMemoryProcessed() {
    if (S.memoryBusy || !S.memoryProcessedHasMore) return;
    S.memoryBusy = true;
    renderMemoryView();
    try {
        const payload = await ApiClient.getMemoryProcessed({
            limit: S.memoryProcessedPageSize,
            offset: S.memoryProcessedItems.length,
            scope: memoryScopeQuery(),
        });
        S.memoryProcessedItems = [...S.memoryProcessedItems, ...(Array.isArray(payload?.items) ? payload.items : [])];
        S.memoryProcessedTotal = normalizeInt(payload?.total, S.memoryProcessedTotal);
        S.memoryProcessedHasMore = !!payload?.hasMore;
    } catch (error) {
        showToast({ title: "加载失败", text: error?.message || "已处理记忆加载失败", kind: "error" });
    } finally {
        S.memoryBusy = false;
        renderMemoryView();
    }
}

function currentMemoryQueueBlockedText() {
    const queueHead = Array.isArray(S.memoryQueueItems) && S.memoryQueueItems.length ? S.memoryQueueItems[0] : null;
    const errorText = String(queueHead?.last_error_text || "").trim();
    if (!queueHead || String(queueHead?.status || "").trim().toLowerCase() !== "processing" || !errorText) return "";
    const retryAfter = String(queueHead?.retry_after || "").trim();
    const retryText = retryAfter ? `, 下次重试：${formatCompactTime(retryAfter) || retryAfter}` : "";
    return `队首阻塞：${errorText}${retryText}`;
}

function maybeToastMemoryAlerts({ quiet = false } = {}) {
    const errorText = String(S.memoryError || "").trim();
    const blockedText = currentMemoryQueueBlockedText();
    if (errorText && errorText !== S.memoryLastAlertText) {
        S.memoryLastAlertText = errorText;
        if (!quiet) showToast({ title: "记忆加载失败", text: errorText, kind: "error" });
    }
    if (!errorText) {
        S.memoryLastAlertText = "";
    }
    if (blockedText && blockedText !== S.memoryLastBlockedText) {
        S.memoryLastBlockedText = blockedText;
        showToast({ title: "队列阻塞", text: blockedText, kind: "warn", durationMs: 4200 });
    }
    if (!blockedText) {
        S.memoryLastBlockedText = "";
    }
}

async function loadMemoryView({ force = false, quiet = false } = {}) {
    if (S.memoryBusy) return;
    S.memoryBusy = true;
    if (force) S.memoryError = "";
    renderMemoryView();
    try {
        const queueLimit = Math.max(normalizeInt(S.memoryQueueItems.length, 0), S.memoryQueuePageSize);
        const processedLimit = Math.max(normalizeInt(S.memoryProcessedItems.length, 0), S.memoryProcessedPageSize);
        const failedLimit = Math.max(normalizeInt(S.memoryFailedItems.length, 0), S.memoryFailedPageSize);
        const [queue, processed, failed] = await Promise.all([
            ApiClient.getMemoryQueue({ limit: queueLimit, offset: 0, scope: memoryScopeQuery() }),
            ApiClient.getMemoryProcessed({ limit: processedLimit, offset: 0, scope: memoryScopeQuery() }),
            ApiClient.getMemoryFailed({ limit: failedLimit, offset: 0, scope: memoryScopeQuery() }),
        ]);
        S.memoryQueueItems = Array.isArray(queue?.items) ? queue.items : [];
        S.memoryQueueTotal = normalizeInt(queue?.total, 0);
        S.memoryQueueHasMore = !!queue?.hasMore;
        S.memoryProcessedItems = Array.isArray(processed?.items) ? processed.items : [];
        S.memoryProcessedTotal = normalizeInt(processed?.total, 0);
        S.memoryProcessedHasMore = !!processed?.hasMore;
        S.memoryFailedItems = Array.isArray(failed?.items) ? failed.items : [];
        S.memoryFailedTotal = normalizeInt(failed?.total, 0);
        S.memoryFailedHasMore = !!failed?.hasMore;
        S.memoryFailedMutationsEnabled = !!failed?.mutationsEnabled;
        S.memoryLoadedOnce = true;
        S.memoryError = "";
    } catch (error) {
        S.memoryLoadedOnce = true;
        S.memoryError = error?.message || "记忆数据加载失败";
    } finally {
        S.memoryBusy = false;
        renderMemoryView();
        maybeToastMemoryAlerts({ quiet });
    }
}

async function loadMoreMemoryFailed() {
    if (S.memoryBusy || !S.memoryFailedHasMore) return;
    S.memoryBusy = true;
    renderMemoryView();
    try {
        const payload = await ApiClient.getMemoryFailed({
            limit: S.memoryFailedPageSize,
            offset: S.memoryFailedItems.length,
            scope: memoryScopeQuery(),
        });
        S.memoryFailedItems = [...S.memoryFailedItems, ...(Array.isArray(payload?.items) ? payload.items : [])];
        S.memoryFailedTotal = normalizeInt(payload?.total, S.memoryFailedTotal);
        S.memoryFailedHasMore = !!payload?.hasMore;
        S.memoryFailedMutationsEnabled = !!payload?.mutationsEnabled;
    } catch (error) {
        showToast({ title: "加载失败", text: error?.message || "失败记忆加载失败", kind: "error" });
    } finally {
        S.memoryBusy = false;
        renderMemoryView();
    }
}
