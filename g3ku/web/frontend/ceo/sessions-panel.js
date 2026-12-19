"use strict";

// CEO 会话列表面板：可见性/排序、未读豁免、批量动作、拖拽排序与卡片渲染。
// 只读写 S/U 与既有全局入口；本文件必须在 org_graph_app.js 之前加载。

function visibleCeoChannelGroups() {
    return (Array.isArray(S.ceoChannelGroups) ? S.ceoChannelGroups : [])
        .filter((group) => !isCeoChannelCollapsed(String(group?.channel_id || "").trim()));
}

function visibleCeoSessions() {
    if (S.ceoSessionTab === "channel") return flattenChannelGroups(S.ceoChannelGroups);
    return Array.isArray(S.ceoLocalSessions) ? S.ceoLocalSessions : [];
}

function visibleCeoBulkSelectableSessionIds() {
    // 折叠起来的渠道不在作用集里：「全选」与批量删除的条数只按看得见的行算。
    const rows = S.ceoSessionTab === "channel"
        ? flattenChannelGroups(visibleCeoChannelGroups())
        : visibleCeoSessions();
    return rows
        .map((item) => String(item?.session_id || "").trim())
        .filter(Boolean);
}

function rebuildCeoSessionIndex() {
    S.ceoSessions = [...(Array.isArray(S.ceoLocalSessions) ? S.ceoLocalSessions : []), ...flattenChannelGroups(S.ceoChannelGroups)];
}

function sortCeoSessionsByTime(items = []) {
    return (Array.isArray(items) ? items : []).toSorted((left, right) => {
        // 置顶块整体压在手动区之上，块内按置顶位次（数组顺序＝自上而下）。
        const leftPin = ceoSessionPinRank(left?.session_id);
        const rightPin = ceoSessionPinRank(right?.session_id);
        if (leftPin !== rightPin) {
            if (leftPin < 0) return 1;
            if (rightPin < 0) return -1;
            return leftPin - rightPin;
        }
        // 手动位次优先；没有位次的（拖动之后新建的）会话仍按创建时间倒序浮在手动区之上。
        const leftRank = ceoSessionManualRank(left?.session_id);
        const rightRank = ceoSessionManualRank(right?.session_id);
        if (leftRank !== rightRank) {
            if (leftRank < 0) return -1;
            if (rightRank < 0) return 1;
            return leftRank - rightRank;
        }
        const leftTime = String(ceoSessionCreatedTime(left) || "");
        const rightTime = String(ceoSessionCreatedTime(right) || "");
        if (leftTime !== rightTime) return rightTime.localeCompare(leftTime);
        return String(right?.session_id || "").localeCompare(String(left?.session_id || ""));
    });
}

function syncCeoSessionPanelState() {
    const expanded = !!S.ceoSessionPanelExpanded;
    U.ceoShell?.classList.toggle("is-session-panel-expanded", expanded);
    U.ceoSessionPanel?.setAttribute("data-panel-state", expanded ? "expanded" : "collapsed");
    if (U.ceoSessionPanelToggle) {
        U.ceoSessionPanelToggle.setAttribute("aria-expanded", expanded ? "true" : "false");
        U.ceoSessionPanelToggle.setAttribute("aria-label", expanded ? "收起会话列表" : "展开会话列表");
        U.ceoSessionPanelToggle.innerHTML = `<i data-lucide="${expanded ? "chevrons-left" : "chevrons-right"}"></i>`;
    }
    icons();
}

function setCeoSessionPanelExpanded(expanded) {
    S.ceoSessionPanelExpanded = !!expanded;
    if (!S.ceoSessionPanelExpanded) {
        S.ceoBulkMode = false;
        clearCeoBulkSelection();
        closeCeoSessionMenus();
    }
    syncCeoSessionPanelState();
    renderCeoSessions();
    syncCeoSessionActions();
}

function setCeoSessionTab(tab, { pin = false } = {}) {
    const next = String(tab || "local").trim() === "channel" ? "channel" : "local";
    // pin＝这次切换出自用户（点页签、点会话卡片、新建/Fork 会话）。记下之后，后台的
    // ceo.sessions.snapshot / ceo.sessions.patch 不再把页签拽回活跃会话所属板块。
    if (pin) S.ceoSessionTabPinnedByUser = true;
    if (S.ceoSessionTab === next) return;
    S.ceoSessionTab = next;
    clearCeoBulkSelection();
    closeCeoSessionMenus();
    renderCeoSessions();
    syncCeoSessionActions();
}

// 页签只跟"用户的选择"走：用户没亲手选过（点页签、点会话卡片、新建/Fork 会话）时，
// 让它对齐活跃会话所属板块，首屏能直接落在活跃那一栏；一旦用户选过
// （ceoSessionTabPinnedByUser），后台帧一律不许再动它。所有后台帧只能调这里。
function syncCeoSessionTabToActiveFamily() {
    if (S.ceoSessionTabPinnedByUser) return false;
    const next = S.activeSessionFamily === "channel" ? "channel" : "local";
    if (S.ceoSessionTab === next) return false;
    S.ceoSessionTab = next;
    return true;
}

function patchCeoSessionRuntimeState(sessionId, isRunning) {
    const key = String(sessionId || "").trim();
    if (!key || !Array.isArray(S.ceoSessions)) return false;
    const current = (S.ceoSessions || []).find((item) => String(item?.session_id || "").trim() === key) || null;
    if (!current) return false;
    const nextValue = !!isRunning;
    if (!!current.is_running === nextValue) return false;
    S.ceoLocalSessions = sortCeoSessionsByTime((S.ceoLocalSessions || []).map((item) =>
        String(item?.session_id || "").trim() === key ? { ...item, is_running: nextValue } : item
    ));
    S.ceoChannelGroups = normalizeCeoChannelGroups((S.ceoChannelGroups || []).map((group) => ({
        ...group,
        items: (group?.items || []).map((item) =>
            String(item?.session_id || "").trim() === key ? { ...item, is_running: nextValue } : item
        ),
    })));
    rebuildCeoSessionIndex();
    return true;
}

const CEO_SESSION_UNREAD_STORE_KEY = "g3ku.ceo.session-unread.v2";
const CEO_SESSION_UNREAD_STORE_KEY_V1 = "g3ku.ceo.session-unread.v1";

// 未读角标不能只活一次页面会话：刷新后要先读回序号基线/未读/手动标记，
// 首帧同步才有得比，否则会把当前 reply_seq 全当成已读。
// v2 记的是 { seq, unread, manual }；只有 v1 时迁移 unread/manual，
// seq 留空——升级不回溯历史未读，首帧按「无基线只立基线」处理。
function readStoredCeoSessionUnreadState() {
    try {
        const parsed = JSON.parse(readStoredUiPreference(CEO_SESSION_UNREAD_STORE_KEY) || "null");
        if (parsed && typeof parsed === "object") {
            return {
                seq: parsed.seq && typeof parsed.seq === "object" ? parsed.seq : {},
                unread: parsed.unread && typeof parsed.unread === "object" ? parsed.unread : {},
                manual: parsed.manual && typeof parsed.manual === "object" ? parsed.manual : {},
                // v2 不认识计数基线；兼容旧后端的计数分支从零开始，只影响刷新后的首帧。
                counts: {},
            };
        }
        const legacy = JSON.parse(readStoredUiPreference(CEO_SESSION_UNREAD_STORE_KEY_V1) || "null");
        if (!legacy || typeof legacy !== "object") return null;
        return {
            seq: {},
            unread: legacy.unread && typeof legacy.unread === "object" ? legacy.unread : {},
            manual: legacy.manual && typeof legacy.manual === "object" ? legacy.manual : {},
            counts: legacy.counts && typeof legacy.counts === "object" ? legacy.counts : {},
        };
    } catch (error) {
        void error;
        return null;
    }
}

function writeStoredCeoSessionUnreadState() {
    try {
        writeStoredUiPreference(CEO_SESSION_UNREAD_STORE_KEY, JSON.stringify({
            seq: S.ceoSessionReplySeq || {},
            unread: S.ceoSessionUnread || {},
            manual: S.ceoSessionManualUnread || {},
        }));
    } catch (error) {
        void error;
    }
}

function restoreCeoSessionUnreadState() {
    const stored = readStoredCeoSessionUnreadState();
    if (!stored) return false;
    const seq = {};
    Object.entries(stored.seq).forEach(([key, value]) => {
        const id = String(key || "").trim();
        if (!id) return;
        const next = normalizeInt(value, -1);
        if (next >= 0) seq[id] = next;
    });
    const counts = {};
    Object.entries(stored.counts).forEach(([key, value]) => {
        const id = String(key || "").trim();
        if (id) counts[id] = Math.max(0, normalizeInt(value, 0));
    });
    const unread = {};
    Object.entries(stored.unread).forEach(([key, value]) => {
        const id = String(key || "").trim();
        if (id) unread[id] = Math.max(0, normalizeInt(value, 0));
    });
    const manual = {};
    Object.entries(stored.manual).forEach(([key, value]) => {
        const id = String(key || "").trim();
        if (id && value) manual[id] = true;
    });
    S.ceoSessionReplySeq = seq;
    S.ceoSessionMessageCounts = counts;
    S.ceoSessionUnread = unread;
    S.ceoSessionManualUnread = manual;
    // 有持久化基线就视为已水合：首帧按基线算刷新期间的新增量，而不是全部归零。
    S.ceoSessionHydrated = true;
    return true;
}

function markCeoSessionUnread(sessionId) {
    const key = String(sessionId || "").trim();
    if (!key) return;
    S.ceoSessionManualUnread = { ...(S.ceoSessionManualUnread || {}), [key]: true };
    writeStoredCeoSessionUnreadState();
}

function markCeoSessionRead(sessionId, { replySeq = null, messageCount = null } = {}) {
    const key = String(sessionId || "").trim();
    if (!key) return;
    S.ceoSessionUnread = { ...S.ceoSessionUnread, [key]: 0 };
    if (S.ceoSessionManualUnread?.[key]) {
        const nextManual = { ...S.ceoSessionManualUnread };
        delete nextManual[key];
        S.ceoSessionManualUnread = nextManual;
    }
    // 点开即把序号基线写到现在：之后只按 seq 增量记账，不再补算「看之前的」。
    if (replySeq !== null && replySeq !== undefined) {
        const normalized = Math.max(0, normalizeInt(replySeq, 0));
        S.ceoSessionReplySeq = { ...(S.ceoSessionReplySeq || {}), [key]: normalized };
    }
    if (messageCount !== null && messageCount !== undefined) {
        S.ceoSessionMessageCounts = {
            ...S.ceoSessionMessageCounts,
            [key]: Math.max(0, normalizeInt(messageCount, 0)),
        };
    }
    writeStoredCeoSessionUnreadState();
}

// 新消息提醒只跟 unread 正增量走：active 会话不弹。
// 同一批里多个会话同时涨数时只提示 updated_at 最新的那个，角标仍逐个记账。
function ceoSessionUnreadTitle(item, sessionId) {
    const title = String(item?.title || "").trim() || String(sessionId || "").trim();
    return Array.from(title).slice(0, 5).join("");
}

function notifyCeoSessionUnread(arrivals = []) {
    if (!arrivals.length) return;
    const latest = arrivals.reduce((best, entry) => {
        const bestTime = String(best?.item?.updated_at || "");
        const entryTime = String(entry?.item?.updated_at || "");
        return entryTime > bestTime ? entry : best;
    }, arrivals[0]);
    const label = ceoSessionUnreadTitle(latest?.item, latest?.sessionId);
    if (!label) return;
    // 5 秒：够读完「哪个会话、几条未读」再决定点不点；行首箭头直接切到这条会话。
    showToast({
        title: "有新消息",
        text: `来自会话${label}，共未读${latest.unread}条`,
        kind: "info",
        durationMs: 5000,
        action: {
            label: "跳转到最新未读会话",
            onClick: () => {
                if (typeof switchView === "function") switchView("ceo");
                if (typeof activateCeoSession === "function") void activateCeoSession(latest?.sessionId);
            },
        },
    });
}

// 未读只按服务端 reply_seq 的差值记账：
// - 每条可见回复落盘 seq +1；用户消息 / 编辑 / 删除 / 压缩都不动 → 不需要任何豁免窗口。
// - 有基线才比较；首次见到只立基线（升级不回溯历史）。
// - active 会话归零并把基线推到现在；点开时同样由 markCeoSessionRead 推基线。
// - seq 回落（会话重建 / fork 复用键）保留未读、不产生负增量。
// - 旧后端没有 reply_seq（-1）时退回 message_count 差值兼容分支，一个版本后删。
function syncCeoSessionUnreadState(sessions = [], activeId = activeSessionId()) {
    const previousSeq = S.ceoSessionReplySeq && typeof S.ceoSessionReplySeq === "object"
        ? S.ceoSessionReplySeq
        : {};
    const previousCounts = S.ceoSessionMessageCounts && typeof S.ceoSessionMessageCounts === "object"
        ? S.ceoSessionMessageCounts
        : {};
    const previousUnread = S.ceoSessionUnread && typeof S.ceoSessionUnread === "object"
        ? S.ceoSessionUnread
        : {};
    const nextSeq = {};
    const nextCounts = {};
    const nextUnread = {};
    const arrivals = [];
    const hydrated = !!S.ceoSessionHydrated;

    (Array.isArray(sessions) ? sessions : []).forEach((item) => {
        const sessionId = String(item?.session_id || "").trim();
        if (!sessionId) return;
        const messageCount = sessionMessageCount(item);
        nextCounts[sessionId] = messageCount;
        const seq = sessionReplySeq(item);
        const existingUnread = Math.max(0, normalizeInt(previousUnread[sessionId], 0));

        if (seq >= 0) {
            if (sessionId === activeId) {
                nextSeq[sessionId] = seq;
                nextUnread[sessionId] = 0;
                return;
            }
            const hasBaseline = Object.prototype.hasOwnProperty.call(previousSeq, sessionId);
            if (!hydrated || !hasBaseline) {
                nextSeq[sessionId] = seq;
                nextUnread[sessionId] = existingUnread;
                return;
            }
            const baseline = Math.max(0, normalizeInt(previousSeq[sessionId], seq));
            if (seq > baseline) {
                nextSeq[sessionId] = seq;
                nextUnread[sessionId] = existingUnread + (seq - baseline);
                arrivals.push({ sessionId, item, unread: nextUnread[sessionId] });
                return;
            }
            // seq < baseline：会话被重建 / fork 复用键。保留未读，基线跟到新值。
            nextSeq[sessionId] = seq;
            nextUnread[sessionId] = existingUnread;
            return;
        }

        // 兼容分支：旧后端 / 未升级（没有 reply_seq），按可见消息计数做差。
        if (sessionId === activeId) {
            nextUnread[sessionId] = 0;
            return;
        }
        if (!hydrated || !Object.prototype.hasOwnProperty.call(previousCounts, sessionId)) {
            nextUnread[sessionId] = existingUnread;
            return;
        }
        const previousCount = Math.max(0, normalizeInt(previousCounts[sessionId], messageCount));
        if (messageCount > previousCount) {
            nextUnread[sessionId] = existingUnread + (messageCount - previousCount);
            arrivals.push({ sessionId, item, unread: nextUnread[sessionId] });
            return;
        }
        if (messageCount < previousCount) {
            // 删除 / 压缩会让计数合法回落，不等于「用户读过了」：基线不跟着降。
            nextCounts[sessionId] = previousCount;
            nextUnread[sessionId] = existingUnread;
            return;
        }
        nextUnread[sessionId] = existingUnread;
    });

    S.ceoSessionReplySeq = nextSeq;
    S.ceoSessionMessageCounts = nextCounts;
    S.ceoSessionUnread = nextUnread;
    S.ceoSessionHydrated = true;
    writeStoredCeoSessionUnreadState();
    notifyCeoSessionUnread(arrivals);
}

function canMutateCeoSessions() {
    return !(S.ceoPauseBusy || S.ceoUploadBusy || S.ceoSessionBusy || S.ceoSessionCatalogBusy);
}

function canCreateCeoSessions() {
    return !(S.ceoPauseBusy || S.ceoUploadBusy || S.ceoSessionCatalogBusy);
}

function canActivateCeoSessions() {
    return !(S.ceoPauseBusy || S.ceoUploadBusy || S.ceoSessionCatalogBusy);
}

function closeCeoSessionMenus({ restoreFocus = false } = {}) {
    // 先清数据态：整表重建会把 shell 节点一起换掉，那时 DOM 里已经找不到可关的
    // shell，只清 DOM 会把开态留在 S 里，下一次渲染自己弹回来。
    const hadOpenState = !!S.ceoSessionMenuOpenId;
    S.ceoSessionMenuOpenId = "";
    const openMenus = [...(U.ceoSessionList?.querySelectorAll(".ceo-session-actions.is-open") || [])];
    let closed = false;
    openMenus.forEach((shell) => {
        shell.classList.remove("is-open");
        shell.closest(".ceo-session-card")?.classList.remove("is-menu-open");
        shell.querySelector(".ceo-session-menu")?.setAttribute("hidden", "hidden");
        const trigger = shell.querySelector("[data-session-menu-toggle]");
        if (trigger) {
            trigger.setAttribute("aria-expanded", "false");
            if (restoreFocus && trigger instanceof HTMLElement) trigger.focus();
        }
        closed = true;
    });
    return closed || hadOpenState;
}

function setCeoSessionMenuOpen(sessionId, open, { restoreFocus = false } = {}) {
    const targetId = String(sessionId || "").trim();
    if (!targetId) return false;
    // 数据态先落：后面即使有 shell 不在 DOM 里（刚被重建、渠道折叠），
    // 下一次渲染也知道该开哪一扇。open=false 一律全关，与下面的 shell 循环同义。
    S.ceoSessionMenuOpenId = open ? targetId : "";
    let matched = false;
    [...(U.ceoSessionList?.querySelectorAll(".ceo-session-actions[data-session-menu]") || [])].forEach((shell) => {
        const currentId = String(shell.dataset.sessionMenu || "").trim();
        const shouldOpen = !!open && currentId === targetId;
        const trigger = shell.querySelector("[data-session-menu-toggle]");
        const menu = shell.querySelector(".ceo-session-menu");
        if (currentId === targetId) matched = true;
        shell.classList.toggle("is-open", shouldOpen);
        shell.closest(".ceo-session-card")?.classList.toggle("is-menu-open", shouldOpen);
        if (menu) {
            if (shouldOpen) menu.removeAttribute("hidden");
            else menu.setAttribute("hidden", "hidden");
        }
        if (trigger) {
            trigger.setAttribute("aria-expanded", shouldOpen ? "true" : "false");
            if (!shouldOpen && restoreFocus && currentId === targetId && trigger instanceof HTMLElement) trigger.focus();
        }
    });
    return matched;
}

function syncCeoSessionActions() {
    const mutationDisabled = !canMutateCeoSessions();
    const creationDisabled = !canCreateCeoSessions();
    const bulkSelectionDisabled = !canSelectCeoBulkSessions();
    const activationDisabled = !canActivateCeoSessions();
    const bulkIds = visibleCeoBulkSelectableSessionIds();
    const allSelected = bulkIds.length > 0 && bulkIds.every((sessionId) => isCeoBulkSessionSelected(sessionId));
    if (U.ceoNewSession) U.ceoNewSession.disabled = creationDisabled;
    if (U.ceoSessionBulkToggle) {
        U.ceoSessionBulkToggle.hidden = !S.ceoSessionPanelExpanded;
        U.ceoSessionBulkToggle.disabled = bulkSelectionDisabled && !S.ceoBulkMode;
        U.ceoSessionBulkToggle.textContent = S.ceoBulkMode ? "取消" : "多选";
        U.ceoSessionBulkToggle.setAttribute("aria-pressed", S.ceoBulkMode ? "true" : "false");
    }
    if (U.ceoSessionBulkActions) U.ceoSessionBulkActions.hidden = !(S.ceoSessionPanelExpanded && S.ceoBulkMode);
    if (U.ceoSessionBulkDelete) U.ceoSessionBulkDelete.disabled = mutationDisabled || S.ceoSelectedSessionIds.size <= 0;
    if (U.ceoSessionBulkSelectAll) {
        U.ceoSessionBulkSelectAll.disabled = bulkSelectionDisabled || bulkIds.length <= 0;
        U.ceoSessionBulkSelectAll.setAttribute("aria-pressed", allSelected ? "true" : "false");
    }
    U.ceoSessionList?.querySelectorAll("[data-session-activate]")?.forEach((button) => {
        const targetId = String(button?.dataset?.sessionActivate || "").trim();
        button.disabled = S.ceoBulkMode ? false : activationDisabled || targetId === activeSessionId();
    });
    U.ceoSessionList?.querySelectorAll("[data-session-bulk-checkbox]")?.forEach((input) => {
        input.disabled = bulkSelectionDisabled;
    });
    // 组勾三态：全选 ✓、部分选中横杠、未选空。checked 由渲染时写进标记，这里只补 indeterminate。
    U.ceoSessionList?.querySelectorAll("[data-channel-bulk-checkbox]")?.forEach((input) => {
        const groupIds = [...ceoChannelGroupSessionIds(input.dataset.channelBulkCheckbox)];
        const selectedCount = groupIds.filter((sessionId) => isCeoBulkSessionSelected(sessionId)).length;
        const allSelected = groupIds.length > 0 && selectedCount === groupIds.length;
        input.checked = allSelected;
        input.indeterminate = !allSelected && selectedCount > 0;
        input.disabled = bulkSelectionDisabled || groupIds.length <= 0;
    });
    U.ceoSessionList?.querySelectorAll("[data-session-menu-toggle], [data-session-pin], [data-session-rename], [data-session-link], [data-session-delete]")?.forEach((button) => {
        button.disabled = mutationDisabled;
    });
    if (mutationDisabled || S.ceoBulkMode) closeCeoSessionMenus();
    if (U.ceoSessionTabLocal) U.ceoSessionTabLocal.setAttribute("aria-pressed", S.ceoSessionTab === "local" ? "true" : "false");
    if (U.ceoSessionTabChannel) U.ceoSessionTabChannel.setAttribute("aria-pressed", S.ceoSessionTab === "channel" ? "true" : "false");
    if (U.ceoSessionTabs) {
        U.ceoSessionTabs.style.setProperty("--ceo-session-tab-index", S.ceoSessionTab === "channel" ? "1" : "0");
        U.ceoSessionTabs.dataset.active = S.ceoSessionTab;
    }
}

function resetCeoSessionState({ scrollToLatest = false } = {}) {
    resetCeoFeed();
    if (typeof hideCeoOverview === "function") hideCeoOverview();
    S.ceoFeedRenderSessionId = "";
    S.ceoPendingTurns = [];
    S.ceoTurnActive = false;
    S.ceoPauseBusy = false;
    if (scrollToLatest) S.ceoScrollToLatestOnSnapshot = true;
    syncCeoCompressionDivider();
    syncCeoPrimaryButton();
}

function renderCeoSessionCard(item, { allowActions = false, index = -1, channelGroup = "" } = {}) {
    const sessionId = String(item?.session_id || "");
    const groupId = String(channelGroup || "").trim();
    // 开态只认数据态：这张卡会被 ceo.sessions.patch 整卡替换，DOM class 带不过去。
    const menuOpen = !!sessionId && sessionId === S.ceoSessionMenuOpenId;
    const isActive = sessionId === activeSessionId();
    const isRunning = !!item?.is_running;
    const isErrored = String(item?.status || "").trim().toLowerCase() === "error";
    // 黄档＝需要人来接手的停住：等审批挂起（有未答复中断）或这一轮异常停止。
    // 手动暂停与停机暂停同落 status=paused，按口径不算异常，不画。
    const isAttention = isErrored || !!item?.has_pending_interrupts;
    const sessionStatusLabel = isErrored
        ? "（异常停止）"
        : (item?.has_pending_interrupts ? "（等待审批）" : (isRunning ? "（运行中）" : ""));
    const isBulkMode = !!S.ceoBulkMode;
    const isSelected = isCeoBulkSessionSelected(sessionId);
    // 置顶只属于本地页签的扁平列表：渠道页签按分组排列，组内顺序由渠道位次管。
    const isPinned = !groupId && ceoSessionPinRank(sessionId) >= 0;
    const dragIndex = Number.isInteger(index) ? index : -1;
    // 序号的命名空间按页签分：本地用 data-ceo-session-index，渠道用
    // data-ceo-channel-index + data-ceo-channel-group（渠道只允许组内拖动）。
    const dragAttrs = ceoSessionDragEnabled() && dragIndex >= 0
        ? (groupId
            ? ` draggable="true" data-ceo-session-drag="${esc(sessionId)}" data-ceo-channel-index="${dragIndex}" data-ceo-channel-group="${esc(groupId)}"`
            : ` draggable="true" data-ceo-session-drag="${esc(sessionId)}" data-ceo-session-index="${dragIndex}" data-ceo-session-pinned="${isPinned ? "1" : "0"}"`)
        : "";
    const preview = String(item?.preview_text || "").trim() || "No messages yet.";
    const title = String(item?.title || sessionId || "Session");
    const glyph = ceoSessionGlyph(item);
    // 当前会话的自动未读恒为 0（打开即已读），但「标记为未读」是用户显式动作：
    // 它要立刻在这张卡上看到角标，不能等切走才出现。
    const manualUnread = S.ceoSessionManualUnread?.[sessionId] ? 1 : 0;
    const unreadCount = isActive ? manualUnread : sessionUnreadCount(sessionId);
    const unreadText = unreadCount > 99 ? "99+" : String(unreadCount);
    const createdText = formatSessionTime(item?.created_at);
    const type = String(item?.chat_type || "").trim();
    const trust = String(item?.trust || "").trim().toLowerCase();
    // 私聊要标出信任档：未注册按第三方私聊，注册后是 Master；群聊的信任整会话
    // 恒为第三方，仍只标「群」，避免每张群卡都挂同一条噪音。
    let typeLabel = type === "group" ? "群" : type === "thread" ? "Thread" : "";
    if (type === "dm" || type === "guild_dm") {
        typeLabel = trust === "owner" ? "Master" : "第三方私聊";
    }
    const badges = [
        typeLabel ? `<span class="ceo-session-pill">${esc(typeLabel)}</span>` : "",
        item?.is_readonly && !item?.can_message ? '<span class="ceo-session-pill readonly">只读</span>' : "",
    ].filter(Boolean).join("");
    return `
        <div class="ceo-session-card${isActive ? " is-active" : ""}${unreadCount > 0 ? " has-unread" : ""}${isRunning ? " is-running" : ""}${isAttention ? " is-attention" : ""}${isBulkMode ? " is-bulk-mode" : ""}${isSelected ? " is-bulk-selected" : ""}${isPinned ? " is-pinned" : ""}${menuOpen ? " is-menu-open" : ""}" role="listitem" data-ceo-session-card="${esc(sessionId)}"${dragAttrs}>
            ${isBulkMode ? `
                <label class="ceo-session-checkbox" aria-label="${esc(`选择会话 ${title}`)}">
                    <input type="checkbox" data-session-bulk-checkbox="${esc(sessionId)}" ${isSelected ? "checked" : ""}>
                    <span class="ceo-session-checkbox__box" aria-hidden="true"></span>
                </label>
            ` : ""}
            <button
                type="button"
                class="ceo-session-main ceo-session-select"
                data-session-activate="${esc(sessionId)}"
                aria-pressed="${isBulkMode ? (isSelected ? "true" : "false") : (isActive ? "true" : "false")}"
                aria-label="${esc(`${title}${sessionStatusLabel}`)}"
                title="${esc(title)}"
            >
                <span class="ceo-session-glyph" aria-hidden="true">${esc(glyph)}</span>
                <span class="ceo-session-body">
                    <span class="ceo-session-head">
                        <span class="ceo-session-title">${esc(title)}</span>
                        ${isPinned ? '<span class="ceo-session-pin-mark" title="已置顶" aria-label="已置顶"><i data-lucide="pin"></i></span>' : ""}
                    </span>
                    <span class="ceo-session-preview">${esc(preview)}</span>
                    ${badges ? `<span class="ceo-session-badges">${badges}</span>` : ""}
                </span>
                ${unreadCount > 0 ? `<span class="ceo-session-unread" aria-label="${esc(`${unreadCount} unread message${unreadCount > 1 ? "s" : ""}`)}">${esc(unreadText)}</span>` : ""}
            </button>
            ${allowActions && !isBulkMode ? `
                <div class="ceo-session-actions toolbar-dropdown${menuOpen ? " is-open" : ""}" data-session-menu="${esc(sessionId)}" aria-label="Session actions">
                    <button type="button" class="ceo-session-action ceo-session-menu-trigger" data-session-menu-toggle="${esc(sessionId)}" aria-label="More session actions" aria-haspopup="menu" aria-expanded="${menuOpen ? "true" : "false"}">
                        <i data-lucide="more-horizontal"></i>
                    </button>
                    <div class="toolbar-menu ceo-session-menu" role="menu"${menuOpen ? "" : " hidden"}>
                        <div class="ceo-session-menu-info">
                            <span class="ceo-session-menu-info-row">
                                <span>会话 ID</span>
                                <span class="ceo-session-menu-info-value">
                                    <code>${esc(sessionId || "-")}</code>
                                    ${sessionId ? `<button type="button" class="ceo-session-menu-copy" data-session-copy-id="${esc(sessionId)}" aria-label="复制会话 ID" title="复制会话 ID"><i data-lucide="copy"></i></button>` : ""}
                                </span>
                            </span>
                            <span class="ceo-session-menu-info-row"><span>创建时间</span><code>${esc(createdText || "-")}</code></span>
                        </div>
                        ${groupId ? "" : `<button type="button" class="toolbar-menu-item" data-session-pin="${esc(sessionId)}" data-session-pin-state="${isPinned ? "1" : "0"}" role="menuitem">${isPinned ? "取消置顶" : "置顶"}</button>`}
                        ${item?.can_rename === false ? "" : `<button type="button" class="toolbar-menu-item" data-session-rename="${esc(sessionId)}" role="menuitem">命名</button>`}
                        <button type="button" class="toolbar-menu-item" data-session-mark-unread="${esc(sessionId)}" role="menuitem">标记为未读</button>
                        <button type="button" class="toolbar-menu-item" data-session-link="${esc(sessionId)}" role="menuitem">关联其他会话</button>
                        ${item?.can_delete === false ? "" : `<button type="button" class="toolbar-menu-item danger" data-session-delete="${esc(sessionId)}" role="menuitem">删除</button>`}
                    </div>
                </div>
            ` : ""}
        </div>
    `;
}

function ceoSessionCardSelector(sessionId) {
    const escaped = String(sessionId || "").replace(/\\/g, "\\\\").replace(/"/g, '\\"');
    return `[data-ceo-session-card="${escaped}"]`;
}

function ceoSessionCardIdsInDom(list) {
    return [...(list?.querySelectorAll?.("[data-ceo-session-card]") || [])]
        .map((card) => String(card?.dataset?.ceoSessionCard || "").trim());
}

function ceoSessionIncrementalPatchAllowed() {
    // 渠道页签是分组排序、批量模式整卡是勾选区、拖动期间节点位置在变：这三类
    // 一律整表重建；本地页签的普通补丁才可以只替换命中的那张卡。
    return S.ceoSessionTab !== "channel" && !S.ceoBulkMode && !S.ceoSessionDrag;
}

function patchCeoSessionCard(sessionId) {
    const list = U.ceoSessionList;
    if (!list) return false;
    const sessions = visibleCeoSessions();
    const index = sessions.findIndex((item) => String(item?.session_id || "").trim() === sessionId);
    if (index < 0) return false;
    const existing = list.querySelector?.(ceoSessionCardSelector(sessionId));
    if (!existing) return false;
    const domIds = ceoSessionCardIdsInDom(list);
    if (domIds.length !== sessions.length) return false;
    if (domIds.some((id, position) => id !== String(sessions[position]?.session_id || "").trim())) {
        return false;
    }
    const preservedScrollTop = Number(list.scrollTop || 0);
    const preservedScrollLeft = Number(list.scrollLeft || 0);
    // 只替换这一张卡：其余卡片的节点、展开态、勾选态与滚动位置都不动。
    existing.outerHTML = renderCeoSessionCard(sessions[index], { allowActions: true, index });
    icons();
    if (preservedScrollTop > 0) {
        if (typeof setElementScrollTop === "function") setElementScrollTop(list, preservedScrollTop);
        else list.scrollTop = preservedScrollTop;
    }
    if (preservedScrollLeft > 0) list.scrollLeft = preservedScrollLeft;
    return true;
}

// 开态只跟"这一帧真正会画出来的卡片"走：会话被删除、被筛选移出、渠道组折叠、
// 进入多选、收起面板时把开态剪掉，否则下一次渲染会把它重新画出来。
function pruneCeoSessionMenuState() {
    const openId = String(S.ceoSessionMenuOpenId || "").trim();
    if (!openId) return false;
    const rows = S.ceoSessionTab === "channel"
        // 渠道页签按未折叠的组算：visibleCeoSessions() 对渠道返回的扁平列表
        // 包含折叠组，用它判会让"折叠再展开"时菜单自己复活。
        ? flattenChannelGroups(visibleCeoChannelGroups())
        : (Array.isArray(S.ceoLocalSessions) ? S.ceoLocalSessions : []);
    const stillVisible = !!S.ceoSessionPanelExpanded
        && !S.ceoBulkMode
        && rows.some((item) => String(item?.session_id || "").trim() === openId);
    if (stillVisible) return false;
    S.ceoSessionMenuOpenId = "";
    return true;
}

function renderCeoSessions(options = {}) {
    if (!U.ceoSessionList) return;
    pruneCeoSessionMenuState();
    const patchSessionId = String(options?.patchSessionId || "").trim();
    if (patchSessionId && ceoSessionIncrementalPatchAllowed() && patchCeoSessionCard(patchSessionId)) {
        syncCeoComposerReadonlyState();
        syncCeoAttachButton();
        syncCeoSessionActions();
        syncCeoCompressionDivider();
        return;
    }
    const sessions = visibleCeoSessions();
    // 会话列表自身是封顶滚动容器，而这一帧在每个 CEO 快照帧上都会整段重建：用户往下翻着
    // 找会话时，任何一次新消息/状态帧都会把位置拽回顶。先记下两个轴的偏移，重建后放回去。
    const list = U.ceoSessionList;
    const preservedScrollTop = Number(list.scrollTop || 0);
    const preservedScrollLeft = Number(list.scrollLeft || 0);
    const restoreListScroll = () => {
        if (preservedScrollTop > 0) {
            if (typeof setElementScrollTop === "function") setElementScrollTop(list, preservedScrollTop);
            else list.scrollTop = preservedScrollTop;
        }
        if (preservedScrollLeft > 0) list.scrollLeft = preservedScrollLeft;
    };
    if (U.ceoSessionCurrent) {
        U.ceoSessionCurrent.replaceChildren();
        U.ceoSessionCurrent.hidden = true;
    }
    if (!sessions.length) {
        U.ceoSessionList.innerHTML = `<div class="empty-state ceo-session-empty">${S.ceoSessionTab === "channel" ? "暂无渠道会话。" : "No sessions yet."}</div>`;
        syncCeoComposerReadonlyState();
        syncCeoAttachButton();
        syncCeoSessionActions();
        syncCeoCompressionDivider();
        return;
    }
    if (S.ceoSessionTab === "channel") {
        U.ceoSessionList.innerHTML = (Array.isArray(S.ceoChannelGroups) ? S.ceoChannelGroups : []).map((group) => {
            const items = Array.isArray(group?.items) ? group.items : [];
            const channelId = String(group?.channel_id || "").trim();
            const label = String(group?.label || group?.channel_id || "渠道");
            const collapsed = isCeoChannelCollapsed(channelId);
            const unreadTotal = collapsed ? ceoChannelUnreadTotal(items) : 0;
            const unreadText = unreadTotal > 99 ? "99+" : String(unreadTotal);
            // 窄栏只剩一颗字母块，渠道 tile 用它替掉的那张卡片同一个 glyph，读起来是"这组被折起来了"。
            const channelGlyph = collapsed ? (items.length ? ceoSessionGlyph(items[0]) : "@") : "";
            // 组勾只跟着看得见的行走：折叠组不画（其会话已被移出批量作用集），与「全选」同一条规矩。
            const groupSessionIds = items.map((item) => String(item?.session_id || "").trim()).filter(Boolean);
            const groupAllSelected = groupSessionIds.length > 0 && groupSessionIds.every((id) => isCeoBulkSessionSelected(id));
            const groupCheckboxLabel = `选择渠道 ${label} 的全部会话`;
            return `
                <section class="ceo-session-group${collapsed ? " is-collapsed" : ""}" data-channel-group="${esc(channelId)}">
                    <div class="ceo-session-group-head">
                        <button type="button" class="ceo-session-group-title" data-channel-collapse="${esc(channelId)}" aria-expanded="${collapsed ? "false" : "true"}" title="${esc(collapsed ? "展开该渠道" : "折叠该渠道")}">
                            <span class="ceo-session-group-caret" aria-hidden="true"><i data-lucide="chevron-down"></i></span>
                            <span class="ceo-session-group-label">${esc(label)}</span>
                            ${unreadTotal > 0 ? `<span class="ceo-session-group-unread" aria-label="${esc(`新消息 ${unreadTotal} 条`)}">${esc(unreadText)}</span>` : ""}
                        </button>
                        ${S.ceoBulkMode && !collapsed ? `
                        <label class="ceo-session-checkbox ceo-session-group-checkbox" aria-label="${esc(groupCheckboxLabel)}" title="${esc(groupCheckboxLabel)}">
                            <input type="checkbox" data-channel-bulk-checkbox="${esc(channelId)}"${groupAllSelected ? " checked" : ""}>
                            <span class="ceo-session-checkbox__box" aria-hidden="true"></span>
                        </label>` : ""}
                    </div>
                    ${collapsed ? `
                    <button type="button" class="ceo-session-channel-tile" data-channel-collapse="${esc(channelId)}" aria-expanded="false" aria-label="${esc(`展开渠道 ${label}`)}" title="${esc(label)}">
                        <span class="ceo-session-glyph" aria-hidden="true">${esc(channelGlyph)}</span>
                        ${unreadTotal > 0 ? `<span class="ceo-session-channel-unread" aria-hidden="true">${esc(unreadText)}</span>` : ""}
                    </button>` : ""}
                    ${collapsed ? "" : `
                    <div class="ceo-session-group-list" role="list">
                        ${items.map((item, index) => renderCeoSessionCard(item, { allowActions: true, index, channelGroup: channelId })).join("")}
                    </div>`}
                </section>
            `;
        }).join("");
    } else {
        U.ceoSessionList.innerHTML = sessions.map((item, index) => renderCeoSessionCard(item, { allowActions: true, index })).join("");
    }
    syncCeoComposerReadonlyState();
    syncCeoAttachButton();
    syncCeoSessionActions();
    syncCeoCompressionDivider();
    icons();
    // 快照帧会整段重建列表：拖动中的来源卡压暗与落点占位按状态补回来。
    restoreCeoSessionDragState();
    // 图标水合会把占位 <i> 换成 <svg>，行高可能晚一步才定；放在它之后还原才不会被夹住。
    restoreListScroll();
}

function ceoSessionDragEnabled() {
    // 批量模式整卡是勾选区，不拖动。渠道页签可以拖动，但只在所属分组内重排
    // （序号按组算，跨组落点一律不接）。
    return !S.ceoBulkMode;
}

function clearCeoSessionDragDecorations() {
    const list = U.ceoSessionList;
    if (!list) return;
    // 只清落点占位，不碰 .is-dragging：来源卡在整段拖动期间都该保持压暗。
    list.querySelectorAll("[data-ceo-session-drop-placeholder]").forEach((item) => item.remove());
    list.classList.remove("is-drop-zone");
    U.ceoSessionPinZone?.classList.remove("is-over");
}

function clearCeoSessionDraggingCards() {
    U.ceoSessionList?.querySelectorAll(".is-dragging").forEach((item) => item.classList.remove("is-dragging"));
}

function ceoSessionDragCard(event) {
    return event?.target instanceof Element ? event.target.closest("[data-ceo-session-drag]") : null;
}

function beginCeoSessionCardDrag(event) {
    const list = U.ceoSessionList;
    const card = ceoSessionDragCard(event);
    if (!list || !card || !ceoSessionDragEnabled()) return;
    const sessionId = String(card.dataset.ceoSessionDrag || "").trim();
    if (!sessionId) return;
    const groupId = String(card.dataset.ceoChannelGroup || "").trim();
    const scope = groupId ? "channel" : "local";
    const from = Number(scope === "channel" ? card.dataset.ceoChannelIndex : card.dataset.ceoSessionIndex);
    // 占位卡按被拖卡的实际高度开槽：展开/折叠两种栏宽下都能得到同尺寸的空卡。
    const measured = Number(card.getBoundingClientRect?.().height || 0);
    S.ceoSessionDrag = {
        sessionId,
        scope,
        groupId,
        from: Number.isInteger(from) ? from : -1,
        dropIndex: null,
        anchorExists: false,
        anchorSessionId: "",
        anchorPinned: false,
        placeholderHeight: measured > 0 ? Math.round(measured) : 64,
        pinZone: false,
    };
    card.classList.add("is-dragging");
    // 置顶区与右侧「关联两个会话」落点都只在拖动期间出现；拖的是当前会话时
    // 关联落点不出现（同一个会话没有可关联的对象）。
    setCeoSessionDragActive(true, sessionId);
    if (event.dataTransfer) {
        // 必须给 "all"：本页有两个落点——列表要 move、右侧对话区要 link。
        // 只声明 move 时，对话区那句 dropEffect="link" 不在允许集合里，浏览器按
        // "这里不能放"处理，drop 事件根本不发（表面上就是拖过去毫无反应）。
        event.dataTransfer.effectAllowed = "all";
        try {
            event.dataTransfer.setData("text/plain", sessionId);
        } catch (error) {
            void error;
        }
    }
}

function updateCeoSessionCardDropTarget(event) {
    const list = U.ceoSessionList;
    const drag = S.ceoSessionDrag;
    if (!list || !drag || !drag.sessionId) return;
    const scope = drag.scope === "channel" ? "channel" : "local";
    const cards = scope === "channel"
        ? [...list.querySelectorAll("[data-ceo-channel-index]")]
        : [...list.querySelectorAll("[data-ceo-session-index]")];
    // 渠道按组算序号：落点只认本组的卡片，组尾下标也是本组的张数。
    const scopeCards = scope === "channel"
        ? cards.filter((card) => String(card.dataset.ceoChannelGroup || "") === drag.groupId)
        : cards;
    const anchor = ceoSessionDropAnchor(scopeCards, event.clientY);
    // 渠道只在自己的分组里落位：指针跑到别的分组上方就不给落点，也不接受这次放置。
    const outOfGroup = scope === "channel" && !anchor && cards.some((card) => {
        if (String(card.dataset.ceoChannelGroup || "") === drag.groupId) return false;
        const rect = card.getBoundingClientRect();
        return event.clientY >= rect.top && event.clientY <= rect.bottom;
    });
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = outOfGroup ? "none" : "move";
    const anchorIndex = anchor
        ? Number(scope === "channel" ? anchor.dataset.ceoChannelIndex : anchor.dataset.ceoSessionIndex)
        : scopeCards.length;
    const anchorPinned = scope === "local" && anchor ? anchor.dataset.ceoSessionPinned === "1" : false;
    // 目标没变且占位还在，就不重画；快照帧重建会把占位冲掉，这时要补插。
    if (!outOfGroup && drag.pinZone === false && drag.dropIndex === anchorIndex && drag.anchorPinned === anchorPinned
        && list.querySelector("[data-ceo-session-drop-placeholder]")) return;
    S.ceoSessionDrag = {
        ...drag,
        dropIndex: outOfGroup ? null : anchorIndex,
        anchorExists: !outOfGroup && !!anchor,
        anchorSessionId: !outOfGroup && anchor ? String(anchor.dataset.ceoSessionDrag || "") : "",
        anchorPinned,
        pinZone: false,
    };
    clearCeoSessionDragDecorations();
    if (outOfGroup) return;
    ensureCeoSessionDropPlaceholder(anchor, drag.placeholderHeight);
    list.classList.add("is-drop-zone");
}

// 落点占位卡：模型链的落点用虚线占位，会话卡本身是实底卡，这里用实线品牌
// 描边 + 淡底画一张同尺寸空卡，把「会落在这里」画在卡片之间的缝隙里。
function ceoSessionDropHost(list, drag, anchor) {
    if (anchor?.parentElement) return anchor.parentElement;
    if (drag.scope !== "channel") return list;
    // 组尾落点：分组列表里没有锚点时，占位要挂回本组列表末尾；
    // 折叠组没有列表，就不画占位（放置仍按组内下标处理）。
    for (const section of list.querySelectorAll("[data-channel-group]")) {
        if (String(section.dataset.channelGroup || "") !== String(drag.groupId || "")) continue;
        return section.querySelector(".ceo-session-group-list");
    }
    return null;
}

function ensureCeoSessionDropPlaceholder(anchor, height) {
    const list = U.ceoSessionList;
    const drag = S.ceoSessionDrag;
    if (!list || !drag || !drag.sessionId) return null;
    const host = ceoSessionDropHost(list, drag, anchor);
    if (!host) return null;
    let placeholder = list.querySelector("[data-ceo-session-drop-placeholder]");
    if (!placeholder) {
        placeholder = document.createElement("div");
        placeholder.className = "ceo-session-drop-placeholder";
        placeholder.dataset.ceoSessionDropPlaceholder = "1";
    }
    const px = Math.max(1, Math.round(Number(height) || 0) || 64);
    placeholder.style.height = `${px}px`;
    // 同一宿主内 insertBefore 会移动节点，跨宿主（本地列表 ↔ 渠道组列表）
    // 也能正确换位置；先摘掉再挂，避免旧宿主里残留一张。
    if (placeholder.parentNode) placeholder.remove();
    host.insertBefore(placeholder, anchor && anchor.parentElement === host ? anchor : null);
    return placeholder;
}

// 快照帧会整段重建列表：拖动中的来源卡压暗与落点占位按当前状态补回来，
// 否则鼠标不动时它们会凭空消失。
function restoreCeoSessionDragState() {
    const list = U.ceoSessionList;
    const drag = S.ceoSessionDrag;
    if (!list || !drag || !drag.sessionId) return;
    const cards = [...list.querySelectorAll("[data-ceo-session-drag]")];
    const source = cards.find((card) => String(card.dataset.ceoSessionDrag || "") === drag.sessionId);
    if (source) source.classList.add("is-dragging");
    if (!Number.isInteger(drag.dropIndex)) return;
    list.classList.add("is-drop-zone");
    const anchor = drag.anchorExists
        ? cards.find((card) => String(card.dataset.ceoSessionDrag || "") === String(drag.anchorSessionId || "")) || null
        : null;
    ensureCeoSessionDropPlaceholder(anchor, drag.placeholderHeight);
}

// 落点锚点＝指针下第一张「中点还在指针下方」的卡片；没有则是组/列表尾部。
function ceoSessionDropAnchor(cards, clientY) {
    for (const card of cards) {
        const rect = card.getBoundingClientRect();
        if (clientY < rect.top + (rect.height / 2)) return card;
    }
    return null;
}

function cancelCeoSessionCardDrag() {
    clearCeoSessionDragDecorations();
    clearCeoSessionDraggingCards();
    S.ceoSessionDrag = null;
    setCeoSessionDragActive(false);
}

function finishCeoSessionCardDrag(event) {
    event.preventDefault();
    const drag = S.ceoSessionDrag;
    cancelCeoSessionCardDrag();
    if (!drag || !drag.sessionId) return;
    if (drag.scope === "channel") finishCeoChannelSessionDrag(drag);
    else finishCeoLocalSessionDrag(drag);
}

// 拖动落位后的插入下标：位次按"插到锚点之前"计，越过自身时补回一格（与模型链同一算法）。
function ceoSessionInsertIndex(dropIndex, from, length) {
    const raw = Number.isInteger(dropIndex) ? dropIndex : length;
    const insertAt = raw > from ? raw - 1 : raw;
    return Math.max(0, Math.min(length, insertAt));
}

function finishCeoLocalSessionDrag(drag) {
    const ids = visibleCeoSessions()
        .map((item) => String(item?.session_id || "").trim())
        .filter(Boolean);
    const from = ids.indexOf(drag.sessionId);
    if (from < 0) return;
    const rest = ids.filter((id) => id !== drag.sessionId);
    // 置顶区落点＝插到置顶块最上；其余落点按锚点补位。
    const insertAt = drag.pinZone ? 0 : ceoSessionInsertIndex(drag.dropIndex, from, rest.length);
    const next = [...rest];
    next.splice(insertAt, 0, drag.sessionId);
    // 置顶归属跟着落点走：拖到置顶区、或落在某张置顶卡上 → 置顶；
    // 落在非置顶区（含列表尾）→ 取消置顶。这样"拖进置顶块即置顶、拖出即取消"是同一个动作。
    const pinnedSet = new Set((S.ceoSessionPinned || []).filter((id) => id !== drag.sessionId));
    if (drag.pinZone || (drag.anchorExists && drag.anchorPinned)) pinnedSet.add(drag.sessionId);
    const nextPinned = next.filter((id) => pinnedSet.has(id));
    const pinnedChanged = nextPinned.join("\n") !== (S.ceoSessionPinned || []).join("\n");
    const orderChanged = next.join("\n") !== ids.join("\n");
    if (!pinnedChanged && !orderChanged) return;
    if (pinnedChanged) writeCeoSessionPin(nextPinned);
    setCeoSessionOrder(next);
    // 顺序只在入站时重算，这里立刻按新手顺排一次，否则要到下一次快照才看得见。
    S.ceoLocalSessions = sortCeoSessionsByTime(S.ceoLocalSessions);
    rebuildCeoSessionIndex();
    renderCeoSessions();
    if (pinnedChanged) notifyCeoSessionPinChanged(drag.sessionId, pinnedSet.has(drag.sessionId));
}

function finishCeoChannelSessionDrag(drag) {
    const groups = Array.isArray(S.ceoChannelGroups) ? S.ceoChannelGroups : [];
    const group = groups.find((item) => String(item?.channel_id || "").trim() === drag.groupId) || null;
    if (!group) return;
    const ids = (group.items || [])
        .map((item) => String(item?.session_id || "").trim())
        .filter(Boolean);
    const from = ids.indexOf(drag.sessionId);
    if (from < 0) return;
    if (!Number.isInteger(drag.dropIndex)) return;
    const rest = ids.filter((id) => id !== drag.sessionId);
    const insertAt = ceoSessionInsertIndex(drag.dropIndex, from, rest.length);
    if (insertAt === from) return;
    const next = [...rest];
    next.splice(insertAt, 0, drag.sessionId);
    if (next.join("\n") === ids.join("\n")) return;
    // 位次是全局扁平序列（组间顺序不动），组内比较只认相对位次。
    const flat = [];
    groups.forEach((entry) => {
        const groupId = String(entry?.channel_id || "").trim();
        const items = groupId === drag.groupId
            ? next
            : (entry?.items || []).map((item) => String(item?.session_id || "").trim()).filter(Boolean);
        items.forEach((id) => flat.push(id));
    });
    setCeoChannelOrder(flat);
    S.ceoChannelGroups = normalizeCeoChannelGroups(groups);
    rebuildCeoSessionIndex();
    renderCeoSessions();
}

// ---- 置顶：本地页签的纯前端偏好，数组顺序＝置顶块自上而下的位次 -------------

function readStoredCeoSessionPin() {
    try {
        const parsed = JSON.parse(readStoredUiPreference(CEO_SESSION_PIN_KEY) || "[]");
        if (!Array.isArray(parsed)) return [];
        return [...new Set(parsed.map((id) => String(id || "").trim()).filter(Boolean))];
    } catch (error) {
        return [];
    }
}

function writeCeoSessionPin(pinned) {
    S.ceoSessionPinned = [...new Set((Array.isArray(pinned) ? pinned : []).map((id) => String(id || "").trim()).filter(Boolean))];
    writeStoredUiPreference(CEO_SESSION_PIN_KEY, JSON.stringify(S.ceoSessionPinned));
}

function notifyCeoSessionPinChanged(sessionId, pinned) {
    const title = String((S.ceoSessions || []).find((item) => String(item?.session_id || "").trim() === String(sessionId || "").trim())?.title || "").trim();
    showToast({
        title: pinned ? "已置顶" : "已取消置顶",
        text: title
            ? `「${Array.from(title).slice(0, 8).join("")}」${pinned ? "已排到会话列表最上方。" : "已回到普通会话区。"}`
            : (pinned ? "会话已排到列表最上方。" : "会话已回到普通会话区。"),
        kind: pinned ? "success" : "info",
        durationMs: 1800,
    });
}

function toggleCeoSessionPin(sessionId) {
    const id = String(sessionId || "").trim();
    if (!id) return false;
    const pinnedNow = ceoSessionPinRank(id) >= 0;
    writeCeoSessionPin(pinnedNow
        ? (S.ceoSessionPinned || []).filter((item) => item !== id)
        : [id, ...(S.ceoSessionPinned || []).filter((item) => item !== id)]);
    S.ceoLocalSessions = sortCeoSessionsByTime(S.ceoLocalSessions);
    rebuildCeoSessionIndex();
    renderCeoSessions();
    notifyCeoSessionPinChanged(id, !pinnedNow);
    return true;
}

// ---- 拖动跨度：左侧置顶落点区与右侧「关联两个会话」落点 ---------------------

function ceoSessionLinkDropAllowed(sessionId) {
    const id = String(sessionId || "").trim();
    const target = String(activeSessionId() || "").trim();
    return !!id && !!target && id !== target;
}

function setCeoSessionDragActive(active, sessionId = "") {
    U.ceoSessionPanel?.classList.toggle("is-session-dragging", !!active);
    const pinZone = U.ceoSessionPinZone;
    if (pinZone) {
        // 置顶只发生在本地页签的扁平列表上；渠道页签、批量模式不出现落点区，
        // 已经在置顶块里的会话也不出现——它拖动的含义只剩块内换位。
        const alreadyPinned = ceoSessionPinRank(sessionId) >= 0;
        const showZone = !!active && S.ceoSessionTab === "local" && !S.ceoBulkMode && !alreadyPinned;
        pinZone.hidden = !showZone;
        if (!showZone) pinZone.classList.remove("is-over");
    }
    const hint = U.ceoSessionLinkDrop;
    if (hint) {
        hint.hidden = !(!!active && ceoSessionLinkDropAllowed(sessionId));
        hint.classList.remove("is-over");
    }
}

function setCeoSessionLinkDropHover(over) {
    const hint = U.ceoSessionLinkDrop;
    if (!hint || hint.hidden) return;
    hint.classList.toggle("is-over", !!over);
}

async function linkCeoSessionPair(sourceId, targetId) {
    const source = String(sourceId || "").trim();
    const target = String(targetId || "").trim();
    if (!source || !target) return;
    if (source === target) {
        showToast({
            title: "无法关联",
            text: "同一个会话不能和自己关联。",
            kind: "warn",
            durationMs: 2400,
        });
        return;
    }
    const labelOf = (id) => String((S.ceoSessions || []).find((item) => String(item?.session_id || "").trim() === id)?.title || id);
    const shortLabel = (id) => Array.from(labelOf(id)).slice(0, 8).join("");
    // 先落一条进行中的回执：读 + 写两趟网络，冷的时候能到几秒，中间不显示会被当成"没反应"。
    // 全站只有一颗 toast，结果出来时直接把它顶掉，不需要额外的收尾。
    showToast({
        title: "正在关联会话",
        text: `正在把「${shortLabel(source)}」关联到「${shortLabel(target)}」…`,
        kind: "info",
        spin: true,
        persistent: true,
    });
    try {
        // 先读后写的整集替换：PUT 只收完整集合，差集由服务端算（并双向生效）。
        const payload = await ApiClient.getSessionLinks(target);
        const linked = Array.isArray(payload?.linked) ? payload.linked : [];
        if (linked.some((id) => String(id || "").trim() === source)) {
            // 已经关联也要给回执：否则拖了一次什么都没发生，操作员只会怀疑落点没生效。
            applyCeoSessionLinkSummary(target, linked);
            refreshCeoSessionLinkedDialogIfOpen();
            showToast({
                title: "两个会话已关联",
                text: `「${shortLabel(source)}」与「${shortLabel(target)}」本来就可以互相发消息。`,
                kind: "info",
                durationMs: 2400,
            });
            return;
        }
        const saved = await ApiClient.putSessionLinks(target, [...linked, source]);
        const nextLinked = Array.isArray(saved?.linked) ? saved.linked : [...linked, source];
        // 服务端回的是整集，直接当权威读数：输入框旁边那颗图标靠它显隐，
        // 开着的「已关联的会话」窗也要换名单。
        applyCeoSessionLinkSummary(target, nextLinked);
        refreshCeoSessionLinkedDialogIfOpen();
        showToast({
            title: "会话已关联",
            text: `「${shortLabel(source)}」已关联到「${shortLabel(target)}」，两者现在可以互相发消息。`,
            kind: "success",
            durationMs: 2400,
        });
    } catch (error) {
        const data = error?.data;
        const text = data && typeof data === "object" && data.reason
            ? `${data.reason}${data.target ? `：${data.target}` : ""}`
            : (error?.message || "未知错误");
        showToast({ title: "关联失败", text, kind: "error" });
    }
}

// 拖动源的两个出处：拖动状态，以及 dragstart 写进拖动载荷的会话键。
// 只认状态的话，某些引擎里 dragend 先把状态清掉、drop 随后才到，这条道就静默了。
function ceoSessionDragSourceId(event) {
    const fromState = String(S.ceoSessionDrag?.sessionId || "").trim();
    if (fromState) return fromState;
    try {
        return String(event?.dataTransfer?.getData("text/plain") || "").trim();
    } catch (error) {
        return "";
    }
}

function handleCeoSessionLinkDrop(event) {
    const sourceId = ceoSessionDragSourceId(event);
    if (!sourceId) return;
    event.preventDefault();
    event.stopPropagation();
    const targetId = String(activeSessionId() || "").trim();
    cancelCeoSessionCardDrag();
    // 落点上每一次放置都要有回执：路径上没有"静默成功"或"静默拒绝"这一档。
    if (!targetId) {
        showToast({ title: "没有可关联的会话", text: "先在左侧选中一个会话，再把卡片拖到这里。", kind: "warn" });
        return;
    }
    void linkCeoSessionPair(sourceId, targetId);
}

function readStoredCeoSessionOrder() {
    try {
        const parsed = JSON.parse(readStoredUiPreference(CEO_SESSION_ORDER_KEY) || "[]");
        if (!Array.isArray(parsed)) return [];
        return parsed.map((id) => String(id || "").trim()).filter(Boolean);
    } catch (error) {
        return [];
    }
}

function setCeoSessionOrder(order) {
    S.ceoSessionOrder = [...(Array.isArray(order) ? order : [])];
    writeStoredUiPreference(CEO_SESSION_ORDER_KEY, JSON.stringify(S.ceoSessionOrder));
}

function readStoredCeoChannelOrder() {
    try {
        const parsed = JSON.parse(readStoredUiPreference(CEO_CHANNEL_ORDER_KEY) || "[]");
        if (!Array.isArray(parsed)) return [];
        return parsed.map((id) => String(id || "").trim()).filter(Boolean);
    } catch (error) {
        return [];
    }
}

// 渠道组内位次与本地顺序分开记：两条页签各自写自己的键，互不洗掉对方的位次。
function setCeoChannelOrder(order) {
    S.ceoChannelOrder = [...(Array.isArray(order) ? order : [])];
    writeStoredUiPreference(CEO_CHANNEL_ORDER_KEY, JSON.stringify(S.ceoChannelOrder));
}

function buildCeoBulkDeleteSummary(items = []) {
    const entries = (Array.isArray(items) ? items : [])
        .map((entry) => {
            const item = entry?.item && typeof entry.item === "object"
                ? entry.item
                : (S.ceoSessions || []).find((session) => String(session?.session_id || "").trim() === String(entry?.session_id || "").trim()) || null;
            const sessionId = String(entry?.session_id || item?.session_id || "").trim();
            if (!sessionId) return null;
            return {
                item,
                sessionId,
                deleteCheck: entry?.deleteCheck && typeof entry.deleteCheck === "object" ? entry.deleteCheck : {},
            };
        })
        .filter(Boolean);
    const completedTaskIds = new Set();
    const pausedTaskIds = new Set();
    const inProgressTaskIds = new Set();
    let fallbackTotal = 0;
    let fallbackDeletable = 0;
    let fallbackInProgress = 0;
    let channelCount = 0;
    let channelHideCount = 0;
    let channelRetireCount = 0;
    let localCount = 0;
    entries.forEach(({ item, sessionId }) => {
        if (isChannelSessionItem(item) || sessionId.startsWith("china:")) {
            channelCount += 1;
            if (item?.hides_on_delete === true) channelHideCount += 1;
            else channelRetireCount += 1;
        } else localCount += 1;
        const deleteCheck = entries.find((entry) => entry.sessionId === sessionId)?.deleteCheck || {};
        const relatedTasks = deleteCheck?.related_tasks && typeof deleteCheck.related_tasks === "object" ? deleteCheck.related_tasks : {};
        fallbackTotal += normalizeInt(relatedTasks.total, 0);
        fallbackDeletable += normalizeInt(relatedTasks.deletable, normalizeInt(relatedTasks.terminal, 0));
        fallbackInProgress += normalizeInt(relatedTasks.in_progress, normalizeInt(relatedTasks.unfinished, 0));
        normalizeSessionDeleteTaskIds(deleteCheck?.usage?.completed_tasks).forEach((taskId) => completedTaskIds.add(taskId));
        normalizeSessionDeleteTaskIds(deleteCheck?.usage?.paused_tasks).forEach((taskId) => pausedTaskIds.add(taskId));
        normalizeSessionDeleteTaskIds(deleteCheck?.usage?.in_progress_tasks).forEach((taskId) => inProgressTaskIds.add(taskId));
        normalizeSessionDeleteTaskIds(deleteCheck?.usage?.tasks).forEach((taskId) => inProgressTaskIds.add(taskId));
    });
    const totalTaskIds = new Set([...completedTaskIds, ...pausedTaskIds, ...inProgressTaskIds]);
    const deletableTaskIds = new Set([...completedTaskIds, ...pausedTaskIds]);
    const relatedPayload = {
        related_tasks: {
            total: totalTaskIds.size || fallbackTotal,
            deletable: deletableTaskIds.size || fallbackDeletable,
            in_progress: inProgressTaskIds.size || fallbackInProgress,
            terminal: deletableTaskIds.size || fallbackDeletable,
            unfinished: inProgressTaskIds.size || fallbackInProgress,
        },
        usage: {
            completed_tasks: [...completedTaskIds],
            paused_tasks: [...pausedTaskIds],
            in_progress_tasks: [...inProgressTaskIds],
        },
    };
    const onlyChannel = channelCount > 0 && localCount === 0;
    const onlyLocal = localCount > 0 && channelCount === 0;
    const title = onlyChannel
        ? (entries.length > 1 ? "批量删除渠道会话" : "删除渠道会话")
        : onlyLocal
            ? (entries.length > 1 ? "批量删除会话" : "删除会话")
            : "批量清理会话";
    const textLines = [];
    if (localCount > 0) {
        textLines.push(`将删除所选 ${localCount} 个本地会话的聊天记录与附件。`);
    }
    if (channelHideCount > 0) {
        textLines.push(`将隐藏 ${channelHideCount} 个渠道会话，对方再发消息时它们会回到列表。`);
    }
    if (channelRetireCount > 0) {
        textLines.push(`将删除 ${channelRetireCount} 个渠道会话的上下文与附件，卡片不会回到列表。`);
    }
    const text = textLines.join("\n");
    return {
        title,
        text,
        checkboxLabel: "清除关联任务",
        checkboxHint: formatSessionDeleteHint(relatedPayload),
        checkboxDetails: formatSessionDeleteTaskDetails(relatedPayload),
        hasRelatedTaskRecords: normalizeInt(relatedPayload?.related_tasks?.total, 0) > 0,
        sessionIds: entries.map((entry) => entry.sessionId),
    };
}
