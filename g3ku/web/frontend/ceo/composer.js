"use strict";

// CEO composer：草稿缓存、占用预估、待发送队列、附件列表与语音输入。
// 只读写 S/U 与既有全局入口；本文件必须在 org_graph_app.js 之前加载。

const CEO_COMPOSER_DRAFT_CACHE_KEY = "g3ku.ceo.composer-drafts.v1";
const CEO_COMPOSER_DRAFT_CACHE_LIMIT = 24;
const CEO_FOLLOW_UP_QUEUE_CACHE_KEY = "g3ku.ceo.follow-up-queues.v1";
const CEO_FOLLOW_UP_QUEUE_CACHE_LIMIT = 24;
const CEO_FOLLOW_UP_QUEUE_PER_SESSION_LIMIT = 20;

let ceoFollowUpResizeObserver = null;
let ceoVoiceEngineReady = false;
let ceoVoicePreparing = null;
// 上次渲染候选条时用的「这条会话有没有在跑的一轮」。renderQueuedCeoFollowUps
// 会把它同步进来；状态没变就不重画，避免快照每帧到达都重建一次 innerHTML + 全量图标扫描。
const ceoFollowUpLiveStateBySession = new Map();

function resetCeoFollowUpLiveState() {
    ceoFollowUpLiveStateBySession.clear();
}

// 会话的活跃态可能由快照恢复、真实帧、收尾三条路改变。三条路都调这里：
// 只有从「没在跑」翻到「在跑」（或反向）才重画候选条，插话按钮跟着出现/消失。
function syncCeoFollowUpActionsForSession(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key || key !== activeSessionId()) return;
    const live = !!ceoSessionHasLiveTurn(key);
    if (ceoFollowUpLiveStateBySession.get(key) === live) return;
    ceoFollowUpLiveStateBySession.set(key, live);
    if (typeof renderQueuedCeoFollowUps === "function") renderQueuedCeoFollowUps(key);
}
// 在 runtime 的 turn_id 尚未随 state 帧回来之前就被编辑/删除的在飞条目：已经从上方拿走，
// 等镜像帧把它带回 turn_id 时再补一次服务端撤回。键是会话 id。
const ceoPendingFollowUpWithdrawals = new Map();
// runtime 已受理、还没画成气泡的补充 turn_id（镜像帧一报回来就登记）。接走那一刻
// drain 先广播空队列 state、新回合的在飞帧后到，镜像届时已清空；画气泡的识别凭这份
// 账而不是当时的镜像，气泡才不会只剩刷新这一条出路。画成气泡/撤回/接走即销账。
const ceoArmedFollowUpTurnIds = new Map();

function normalizeCeoComposerDraftEntry(sessionId, entry = {}) {
    const key = String(sessionId || entry?.session_id || "").trim();
    if (!key) return null;
    const text = String(entry?.text || "");
    const uploads = cloneCeoSnapshotAttachments(entry?.uploads);
    if (!text.trim() && !uploads.length) return null;
    return {
        session_id: key,
        text,
        uploads,
        cached_at: String(entry?.cached_at || "").trim() || new Date().toISOString(),
    };
}

function cloneCeoComposerDraftEntry(entry = null) {
    if (!entry || typeof entry !== "object") return null;
    return normalizeCeoComposerDraftEntry(entry.session_id, entry);
}

function pruneCeoComposerDraftCache(cache = {}) {
    const entries = Object.values(cache || {})
        .map((entry) => cloneCeoComposerDraftEntry(entry))
        .filter(Boolean)
        .sort((left, right) => String(right.cached_at || "").localeCompare(String(left.cached_at || "")))
        .slice(0, CEO_COMPOSER_DRAFT_CACHE_LIMIT);
    return entries.reduce((acc, entry) => {
        acc[entry.session_id] = entry;
        return acc;
    }, {});
}

function persistCeoComposerDraftCache() {
    const items = Object.values(pruneCeoComposerDraftCache(S.ceoComposerDrafts || {}));
    if (!items.length) {
        removeSessionJson(CEO_COMPOSER_DRAFT_CACHE_KEY);
        return;
    }
    writeSessionJson(CEO_COMPOSER_DRAFT_CACHE_KEY, { items });
}

function schedulePersistCeoComposerDraftCache() {
    if (S.ceoComposerDraftPersistId) window.clearTimeout(S.ceoComposerDraftPersistId);
    S.ceoComposerDraftPersistId = window.setTimeout(() => {
        S.ceoComposerDraftPersistId = null;
        persistCeoComposerDraftCache();
    }, 120);
}

function flushCeoComposerDraftCachePersist() {
    if (S.ceoComposerDraftPersistId) {
        window.clearTimeout(S.ceoComposerDraftPersistId);
        S.ceoComposerDraftPersistId = null;
    }
    persistCeoComposerDraftCache();
}

function hydrateCeoComposerDraftCache() {
    const raw = readSessionJson(CEO_COMPOSER_DRAFT_CACHE_KEY);
    const items = Array.isArray(raw?.items) ? raw.items : (Array.isArray(raw) ? raw : []);
    const next = {};
    items.forEach((entry) => {
        const normalized = normalizeCeoComposerDraftEntry(entry?.session_id, entry);
        if (!normalized) return;
        next[normalized.session_id] = normalized;
    });
    S.ceoComposerDrafts = pruneCeoComposerDraftCache(next);
}

function getCeoComposerDraft(sessionId) {
    const key = String(sessionId || "").trim();
    if (!key) return null;
    return cloneCeoComposerDraftEntry(S.ceoComposerDrafts?.[key] || null);
}

function setCeoComposerDraft(sessionId, entry = {}) {
    const key = String(sessionId || entry?.session_id || "").trim();
    if (!key) return null;
    const previous = S.ceoComposerDrafts?.[key] && typeof S.ceoComposerDrafts[key] === "object"
        ? S.ceoComposerDrafts[key]
        : {};
    const normalized = normalizeCeoComposerDraftEntry(key, {
        ...previous,
        ...(entry && typeof entry === "object" ? entry : {}),
        session_id: key,
        cached_at: new Date().toISOString(),
    });
    if (!normalized) {
        clearCeoComposerDraft(key);
        return null;
    }
    S.ceoComposerDrafts = pruneCeoComposerDraftCache({
        ...(S.ceoComposerDrafts || {}),
        [key]: normalized,
    });
    schedulePersistCeoComposerDraftCache();
    return cloneCeoComposerDraftEntry(normalized);
}

function clearCeoComposerDraft(sessionId) {
    const key = String(sessionId || "").trim();
    if (!key || !S.ceoComposerDrafts?.[key]) return false;
    const next = { ...(S.ceoComposerDrafts || {}) };
    delete next[key];
    S.ceoComposerDrafts = pruneCeoComposerDraftCache(next);
    schedulePersistCeoComposerDraftCache();
    return true;
}

function captureCeoComposerDraftFromUi() {
    return {
        text: String(U.ceoInput?.value || ""),
        uploads: normalizeUploadList(S.ceoUploads),
    };
}

function syncActiveCeoComposerDraft() {
    const sessionId = activeSessionId();
    if (!sessionId) return null;
    return setCeoComposerDraft(sessionId, captureCeoComposerDraftFromUi());
}

function restoreCeoComposerDraftForSession(sessionId) {
    const key = String(sessionId || "").trim();
    // 切离编辑重发所在的会话时静默退出编辑模式(横幅随渲染消失)。
    if (S.ceoEditResend && String(S.ceoEditResend.sessionId || "") !== key) {
        exitCeoEditResendMode({ restoreDraft: false });
    }
    const draft = key ? getCeoComposerDraft(key) : null;
    S.ceoUploadBusy = false;
    S.ceoUploads = normalizeUploadList(draft?.uploads);
    if (U.ceoInput) U.ceoInput.value = String(draft?.text || "");
    if (U.ceoFileInput) U.ceoFileInput.value = "";
    renderPendingCeoUploads();
    renderQueuedCeoFollowUps(key);
    syncCeoInputHeight();
    // 切会话也是一次"重算读数"的时机，但不该每个会话都无条件付一发 2–4 秒的预检：
    // 同一个会话 30 秒内只算一次，读数由 restoreCeoComposerUsageForSession 先顶上。
    scheduleCeoComposerUsageAutoRefresh(key);
}

function switchCeoComposerDraft(previousSessionId, nextSessionId) {
    const previousId = String(previousSessionId || "").trim();
    const nextId = String(nextSessionId || "").trim();
    if (previousId === nextId) return false;
    if (previousId) setCeoComposerDraft(previousId, captureCeoComposerDraftFromUi());
    restoreCeoComposerDraftForSession(nextId);
    return true;
}

function normalizeCeoComposerUsageEstimate(sessionId, payload = null) {
    const key = String(sessionId || "").trim();
    const item = payload && typeof payload === "object" ? payload : {};
    const toInt = (value) => {
        const num = Number(value);
        return Number.isFinite(num) && num >= 0 ? Math.floor(num) : 0;
    };
    const contextWindowTokens = toInt(item.context_window_tokens ?? item.contextWindowTokens);
    const estimatedTotalTokens = toInt(item.estimated_total_tokens ?? item.estimatedTotalTokens);
    const providerModel = String(item.provider_model || item.providerModel || "").trim();
    if (contextWindowTokens <= 0 || estimatedTotalTokens <= 0 || !providerModel) return null;
    const ratio = contextWindowTokens > 0
        ? Math.max(0, estimatedTotalTokens) / contextWindowTokens
        : Math.max(0, Number(item.ratio) || 0);
    return {
        session_id: key,
        estimated_total_tokens: estimatedTotalTokens,
        context_window_tokens: contextWindowTokens,
        ratio: Math.max(0, Number.isFinite(ratio) ? ratio : 0),
        provider_model: providerModel,
        resolved_model_key: String(item.resolved_model_key || item.resolvedModelKey || "").trim(),
        trigger_tokens: toInt(item.trigger_tokens ?? item.triggerTokens),
        would_trigger_token_compression: !!(item.would_trigger_token_compression ?? item.wouldTriggerTokenCompression),
        would_exceed_context_window: !!(item.would_exceed_context_window ?? item.wouldExceedContextWindow),
        missing_context_window: !!(item.missing_context_window ?? item.missingContextWindow),
    };
}

function clearCeoComposerUsageEstimate() {
    S.ceoComposerUsageEstimate = null;
    syncCeoComposerUsageOutline();
}

// 脑图标读数按会话记一份：切回去先把它画出来，再等真正的预检。空着不等于「上下文为空」，
// 只是在等一条 2–4 秒的 REST（实测这份会话重建请求体 2.5 MB），而这段时间里界面读起来
// 像是「没准备好、发不出去」。
const CEO_COMPOSER_USAGE_CACHE_LIMIT = 6;
// 帧驱动的自动刷新按会话退避：读数刷不出来的会话（模型没配上下文窗口）以前会每帧重排一次，
// 实测连成 20 发 2.5–4.2 秒的串，把整条事件循环连带堵死。
const CEO_COMPOSER_USAGE_AUTO_REFRESH_MIN_INTERVAL_MS = 30000;

function rememberCeoComposerUsageEstimate(sessionId, estimate) {
    const key = String(sessionId || "").trim();
    if (!key) return null;
    if (!estimate) {
        if (S.ceoComposerUsageBySession?.[key]) {
            const next = { ...(S.ceoComposerUsageBySession || {}) };
            delete next[key];
            S.ceoComposerUsageBySession = next;
        }
        return null;
    }
    const kept = Object.entries(S.ceoComposerUsageBySession || {})
        .filter(([entryKey]) => entryKey !== key)
        .slice(-(CEO_COMPOSER_USAGE_CACHE_LIMIT - 1));
    S.ceoComposerUsageBySession = { ...Object.fromEntries(kept), [key]: estimate };
    return estimate;
}

function restoreCeoComposerUsageForSession(sessionId) {
    const key = String(sessionId || "").trim();
    const remembered = key ? (S.ceoComposerUsageBySession || {})[key] || null : null;
    S.ceoComposerUsageEstimate = remembered ? { ...remembered, session_id: key } : null;
    syncCeoComposerUsageOutline();
    return S.ceoComposerUsageEstimate;
}

// 每个会话最后一次「真的发过预检」的时刻。成功但读不出值（模型没配上下文窗口）也要记：
// 不记的话「有读数吗」永远为假，每一帧都会再排一次，而每次要 2–4 秒。
function markCeoComposerUsageAttempt(sessionId) {
    const key = String(sessionId || "").trim();
    if (!key) return;
    S.ceoComposerUsageAttempts = { ...(S.ceoComposerUsageAttempts || {}), [key]: Date.now() };
}

function ceoComposerUsageAttemptIsFresh(
    sessionId,
    minIntervalMs = CEO_COMPOSER_USAGE_AUTO_REFRESH_MIN_INTERVAL_MS
) {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    const attemptedAt = Number((S.ceoComposerUsageAttempts || {})[key] || 0);
    return !!attemptedAt && (Date.now() - attemptedAt) < minIntervalMs;
}

function setCeoComposerUsageEstimate(sessionId, payload) {
    const key = String(sessionId || "").trim();
    if (!key) {
        clearCeoComposerUsageEstimate();
        return null;
    }
    const normalized = normalizeCeoComposerUsageEstimate(key, payload);
    S.ceoComposerUsageEstimate = normalized;
    rememberCeoComposerUsageEstimate(key, normalized);
    syncCeoComposerUsageOutline();
    return normalized;
}

function setCeoComposerUsagePinnedEntries(sessionId, entries = []) {
    const key = String(sessionId || "").trim();
    const normalizedEntries = (Array.isArray(entries) ? entries : [])
        .map((entry) => ({
            text: String(entry?.text || ""),
            uploads: normalizeUploadList(entry?.uploads),
        }))
        .filter((entry) => entry.text.trim() || entry.uploads.length > 0);
    if (!key || !normalizedEntries.length) {
        S.ceoComposerUsagePinnedEntries = null;
        return null;
    }
    S.ceoComposerUsagePinnedEntries = {
        session_id: key,
        entries: normalizedEntries,
    };
    return S.ceoComposerUsagePinnedEntries;
}

function clearCeoComposerUsagePinnedEntries(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!S.ceoComposerUsagePinnedEntries) return;
    if (key && String(S.ceoComposerUsagePinnedEntries.session_id || "").trim() !== key) return;
    S.ceoComposerUsagePinnedEntries = null;
}

function buildCeoComposerPreflightEntries(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    const queued = getCeoQueuedFollowUps(key).map((item) => ({
        text: String(item?.text || ""),
        uploads: normalizeUploadList(item?.uploads),
    }));
    const draftText = String(U.ceoInput?.value || "");
    const draftUploads = normalizeUploadList(S.ceoUploads);
    if (draftText.trim() || draftUploads.length) {
        queued.push({ text: draftText, uploads: draftUploads });
    }
    return queued.filter((item) => String(item.text || "").trim() || normalizeUploadList(item.uploads).length > 0);
}

function buildCeoComposerOutlinePath(x, y, width, height, radius) {
    const safeX = Math.max(0, Number(x) || 0);
    const safeY = Math.max(0, Number(y) || 0);
    const safeWidth = Math.max(1, Number(width) || 0);
    const safeHeight = Math.max(1, Number(height) || 0);
    const safeRadius = Math.max(0, Math.min(Number(radius) || 0, safeWidth / 2, safeHeight / 2));
    return [
        `M ${safeX + safeRadius} ${safeY + 1}`,
        `H ${safeX + safeWidth - safeRadius}`,
        `A ${safeRadius} ${safeRadius} 0 0 1 ${safeX + safeWidth - 1} ${safeY + safeRadius}`,
        `V ${safeY + safeHeight - safeRadius}`,
        `A ${safeRadius} ${safeRadius} 0 0 1 ${safeX + safeWidth - safeRadius} ${safeY + safeHeight - 1}`,
        `H ${safeX + safeRadius}`,
        `A ${safeRadius} ${safeRadius} 0 0 1 ${safeX + 1} ${safeY + safeHeight - safeRadius}`,
        `V ${safeY + safeRadius}`,
        `A ${safeRadius} ${safeRadius} 0 0 1 ${safeX + safeRadius} ${safeY + 1}`,
    ].join(" ");
}

function scheduleSyncCeoComposerUsageOutline() {
    window.requestAnimationFrame(() => syncCeoComposerUsageOutline());
}

// 发送按钮左侧的模型徽标：运行中印这一跳实际服务的「配置名称:模型 ID」（逐跳随快照
// 更新，降档后下一跳立即改印新成员）；空闲时印下一回合将使用的同一组合。
// 两者都取不到就整个隐藏。
function syncCeoModelLiveBadge() {
    const badge = U.ceoModelLiveBadge;
    if (!badge) return;
    const sessionId = String(activeSessionId() || "").trim();
    const running = !!ceoRunningInflightTurnForSession(sessionId) || !!S.ceoTurnActive;
    const label = ceoLiveModelBadgeText(ceoCurrentUsageEstimate(), { running });
    badge.textContent = label;
    badge.hidden = !label;
    if (!label) {
        badge.removeAttribute?.("title");
        return;
    }
    badge.setAttribute?.("title", running ? `当前运行配置：${label}` : `下次发送将使用：${label}`);
}

function syncCeoComposerUsageOutline() {
    syncCeoModelLiveBadge();
    const shell = U.ceoComposerUsageBrain;
    const fill = U.ceoComposerUsageBrainFill;
    if (!shell || !fill) return;
    const estimate = ceoCurrentUsageEstimate();
    const hasEstimate = !!estimate;
    const ratio = hasEstimate ? Math.max(0, Math.min(1, Number(estimate.ratio) || 0)) : 0;
    const visualRatio = hasEstimate && ratio > 0 ? Math.max(ratio, 0.06) : 0;
    const hue = Math.max(0, Math.min(145, 145 - (visualRatio * 145)));
    // 占用色只描述「这一回合正在吃掉多少上下文」：回合没在跑（含手动/自动压缩之外的所有
    // 空闲态）统一用中性灰，避免一个静止的绿长期挂着被读成正在消耗。
    // 填充高度与 aria/面板数值不受影响，仍然按占用率显示。
    const usageLive = !!S.ceoTurnActive || !!activeCeoSessionCompressionState();
    const usageColor = usageLive ? `hsl(${hue.toFixed(1)} 82% 58%)` : "var(--text-muted)";
    const fillPercent = Math.max(0, Math.min(100, visualRatio * 100));
    if (typeof shell.style?.setProperty === "function") {
        shell.style.setProperty("--ceo-context-usage-color", usageColor);
    } else {
        shell.style["--ceo-context-usage-color"] = usageColor;
    }
    // 只推水位高度：脑的描边整圈常驻，水体在它下面被轮廓裁开，液面才是唯一会动的东西。
    fill.style.height = `${fillPercent}%`;
    shell.classList.toggle("is-active", hasEstimate);
    shell.classList.toggle("is-pending", false);
    shell.dataset.usageState = (
        !hasEstimate ? "idle"
            : estimate.would_exceed_context_window ? "overflow"
                : estimate.would_trigger_token_compression ? "warning"
                    : "active"
    );
    const tipLabel = hasEstimate
        ? `${ceoModelBadgeTitle(estimate) || "current-model"} · ${estimate.estimated_total_tokens}/${estimate.context_window_tokens} TOKEN`
        : "等待 Leader 上下文预估";
    // 数字只在面板头部展示；脑图标保留等价的无障碍名称，不用原生 title 浮层。
    shell.removeAttribute?.("title");
    if (shell.setAttribute) shell.setAttribute("aria-label", tipLabel);
    // 面板头部展示同一份预估，两处数字必须同源。
    if (S.ceoModelSelection.panelOpen) syncCeoModelModePanelUsage();
}

async function refreshCeoComposerUsageEstimate() {
    const sessionId = String(activeSessionId() || "").trim();
    // 只读门槛不适用在这里：composer-preflight 不改写会话，渠道会话同样要常驻显示自己的
    // 上下文占用值（脑图标空着 = 需求里「非常驻显示 token 量」没做到）。
    if (!sessionId || S.ceoUploadBusy) {
        clearCeoComposerUsageEstimate();
        return null;
    }
    const runtimeEstimate = activeCeoRuntimeUsageEstimate(sessionId);
    if (runtimeEstimate) {
        // 不清 composer 读数：runtime 有值时它天然压过 composer，而这份旧值正是
        // 下一回合起跑、新 usage 还没到货时唯一能顶上的读数。
        return runtimeEstimate;
    }
    if (S.ceoTurnActive) {
        // 回合进行中不再发预检（读数归 runtime 通道），但也不能清零：保留上一份读数显示，
        // 直到 runtime usage 到货刷新（回归零会让 token 数在每次调用模型时闪成「等待预估」）。
        return ceoCurrentUsageEstimate();
    }
    const entries = buildCeoComposerPreflightEntries(sessionId);
    if (!entries.length && !activeCeoSessionHasHistory(sessionId)) {
        // 只有新会话（没有任何历史）才没有可显示的占用值。
        clearCeoComposerUsageEstimate();
        return null;
    }
    const requestSeq = ++S.ceoComposerUsageRequestSeq;
    try {
        const item = await ApiClient.estimateCeoComposerPreflight(sessionId, {
            messages: entries.map((entry) => ({
                text: String(entry.text || ""),
                uploads: normalizeUploadList(entry.uploads).map((upload) => ({
                    name: upload.name,
                    path: upload.path,
                    mime_type: upload.mime_type,
                    kind: upload.kind,
                    size: upload.size,
                })),
            })),
        });
        // 这一发已经付过账：不论读不读得出值都记一次，帧驱动的自动刷新据此退避。
        markCeoComposerUsageAttempt(sessionId);
        if (requestSeq !== S.ceoComposerUsageRequestSeq || sessionId !== String(activeSessionId() || "").trim()) {
            return null;
        }
        return setCeoComposerUsageEstimate(sessionId, item || {});
    } catch (error) {
        const name = String(error?.name || "").trim();
        const message = String(error?.message || "").trim();
        if (name === "AbortError" || message === "Stale request" || message === "Request aborted") return null;
        markCeoComposerUsageAttempt(sessionId);
        if (requestSeq === S.ceoComposerUsageRequestSeq) clearCeoComposerUsageEstimate();
        return null;
    }
}

async function runCeoComposerUsageRefresh() {
    if (S.ceoComposerUsageBusy) {
        S.ceoComposerUsageNeedsRefresh = true;
        return null;
    }
    S.ceoComposerUsageBusy = true;
    try {
        return await refreshCeoComposerUsageEstimate();
    } finally {
        S.ceoComposerUsageBusy = false;
        if (S.ceoComposerUsageNeedsRefresh) {
            S.ceoComposerUsageNeedsRefresh = false;
            scheduleCeoComposerUsageRefresh({ immediate: true });
        }
    }
}

function scheduleCeoComposerUsageRefresh({ immediate = false } = {}) {
    if (S.ceoComposerUsageRefreshId) window.clearTimeout(S.ceoComposerUsageRefreshId);
    S.ceoComposerUsageRefreshId = window.setTimeout(() => {
        S.ceoComposerUsageRefreshId = null;
        void runCeoComposerUsageRefresh();
    }, immediate ? 0 : 600);
}

// 帧驱动的自动刷新：只为当前会话、只在没在跑、且这个会话最近没发过预检时排。
// 帧本身不是"读数需要重算"的理由 —— 以前它被当成理由，于是切换/回合期间每一帧都排一发，
// 而每发要重建 2.5 MB 请求体（实测 2.5–4.2 秒），连发时整条事件循环一起堵住。
// 用户改了草稿/模型那条路仍走 scheduleCeoComposerUsageRefresh，不受这里的退避影响。
function scheduleCeoComposerUsageAutoRefresh(triggerSessionId = "", { immediate = false, force = false } = {}) {
    const triggerKey = String(triggerSessionId || "").trim();
    const activeKey = String(activeSessionId() || "").trim();
    // 别的会话的帧不驱动这块屏的读数：算出来也不是这里要显示的值。
    if (triggerKey && activeKey && triggerKey !== activeKey) return null;
    if (!activeKey) return null;
    if (S.ceoTurnActive) return null;
    if (!force && ceoComposerUsageAttemptIsFresh(activeKey)) return null;
    return scheduleCeoComposerUsageRefresh({ immediate });
}

function syncCeoComposerReadonlyState() {
    if (!U.ceoInput) return;
    if (!activeSessionCanMessage()) {
        U.ceoInput.setAttribute("readonly", "readonly");
        U.ceoInput.placeholder = "当前为渠道会话，只能查看来自渠道的历史消息";
    } else {
        U.ceoInput.removeAttribute("readonly");
        U.ceoInput.placeholder = "输入你的任务，可保留换行；也可以上传图片或文件作为补充";
    }
    syncCeoModelModeControl();
}

function watchCeoComposerInset() {
    const area = U.ceoInput?.closest(".chat-input-area");
    const wrapper = area?.closest(".chat-wrapper");
    if (!area || !wrapper || !window.ResizeObserver) return;
    // 叠加控件是绝对定位：它们随文本间距长高时 area/row 的高度不变，
    // 所以观察器必须同时挂控件，底留白按实测 band 高度单写（52px 只是无观察器时的 fallback）。
    const controls = [...area.querySelectorAll(".ceo-input-row button")];
    const apply = () => {
        wrapper.style.setProperty("--ceo-composer-inset", `${area.offsetHeight + 24}px`);
        const band = controls.reduce((max, el) => Math.max(max, el.offsetHeight), 40);
        U.ceoInput.style.setProperty("--ceo-input-band-pad", `${band + 12}px`);
    };
    apply();
    const observer = new ResizeObserver(apply);
    observer.observe(area);
    controls.forEach((el) => observer.observe(el));
}

function normalizeCeoQueuedFollowUpEntry(entry = {}) {
    const text = String(entry?.text || "");
    const uploads = cloneCeoSnapshotAttachments(entry?.uploads);
    if (!text.trim() && !uploads.length) return null;
    const normalized = {
        id: String(entry?.id || `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`).trim(),
        text,
        uploads,
        queued_at: String(entry?.queued_at || "").trim() || new Date().toISOString(),
    };
    const runtimeSentAt = String(entry?.runtime_sent_at || entry?.runtimeSentAt || "").trim();
    if (runtimeSentAt) normalized.runtime_sent_at = runtimeSentAt;
    // 缺省按「本轮结束后发送」：浏览器本地唯一的自动转出路径就是 after_turn，
    // 插话由发送入口显式写 false。旧缓存没有这个字段，不能把它们当成插话。
    normalized.after_turn = entry?.after_turn !== false;
    return normalized;
}

function cloneCeoQueuedFollowUpEntry(entry = null) {
    if (!entry || typeof entry !== "object") return null;
    return normalizeCeoQueuedFollowUpEntry(entry);
}

function normalizeCeoQueuedFollowUpList(items = []) {
    return (Array.isArray(items) ? items : [])
        .map((item) => cloneCeoQueuedFollowUpEntry(item))
        .filter(Boolean)
        .slice(0, CEO_FOLLOW_UP_QUEUE_PER_SESSION_LIMIT);
}

function ceoServerFollowUpText(item) {
    const rawText = String(item?.metadata?.web_ceo_raw_text || "").trim();
    if (rawText) return rawText;
    const content = item?.content;
    const contentText = typeof content === "string"
        ? content.trim()
        : (Array.isArray(content)
            ? content.map((part) => String(part?.text || "")).filter(Boolean).join(" ").trim()
            : "");
    // 通道会把附件说明拼进 content（`Uploaded attachments:` 那一段）：镜像条展示
    // 与等价判定都必须回到用户原文，否则同一条补充会被判成两条、删也删不掉。
    const marker = "\n\nUploaded attachments:";
    const index = contentText.indexOf(marker);
    if (index >= 0) return contentText.slice(0, index).trim();
    if (contentText.startsWith("Uploaded attachments:")) return "";
    return contentText;
}

function normalizeCeoServerQueuedFollowUpList(items = []) {
    return (Array.isArray(items) ? items : [])
        .map((item, index) => {
            // state 帧里的 attachments 是 UserInputMessage 的路径串列表，不是 upload 对象；
            // 两者都要认，否则镜像条会丢掉附件、也就无法和本地那份按附件对齐。
            const uploads = cloneCeoSnapshotAttachments(
                (Array.isArray(item?.attachments) ? item.attachments : [])
                    .map((attachment) => (typeof attachment === "string" ? { path: attachment } : attachment))
            );
            const text = ceoServerFollowUpText(item);
            if (!text && !uploads.length) return null;
            const turnId = String(item?.metadata?.["_transcript_turn_id"] || "").trim();
            return {
                id: `server:${turnId || index}`,
                text,
                uploads,
                queued_at: "",
                runtime_sent_at: "server",
                accepted_by_runtime: true,
                // 服务端缺省是插话（当前轮在工具批次边界收尾）；带
                // `_queued_follow_up_after_turn` 的才是等本轮自然结束。
                after_turn: item?.metadata?.["_queued_follow_up_after_turn"] === true,
            };
        })
        .filter(Boolean);
}

function ceoFollowUpAttachmentPaths(uploads = []) {
    return cloneCeoSnapshotAttachments(uploads)
        .map((item) => String(item.path || "").trim())
        .filter(Boolean);
}

function ceoFollowUpsEquivalent(left = null, right = null) {
    if (!left || !right) return false;
    const leftText = String(left.text || "").trim();
    const rightText = String(right.text || "").trim();
    if (leftText !== rightText) return false;
    // 只比路径:服务端镜像的附件来自 UserInputMessage 的路径串,没有 name/kind,
    // 按整个对象比会把同一条补充判成两条。
    const leftPaths = ceoFollowUpAttachmentPaths(left.uploads);
    const rightPaths = ceoFollowUpAttachmentPaths(right.uploads);
    if (!leftText && !leftPaths.length && !rightPaths.length) return false;
    return JSON.stringify(leftPaths) === JSON.stringify(rightPaths);
}

function pruneCeoFollowUpQueueCache(cache = {}) {
    const entries = Object.entries(cache || {})
        .map(([sessionId, items]) => {
            const normalizedItems = normalizeCeoQueuedFollowUpList(items);
            if (!normalizedItems.length) return null;
            return {
                session_id: String(sessionId || "").trim(),
                items: normalizedItems,
                cached_at: normalizedItems[normalizedItems.length - 1]?.queued_at || new Date().toISOString(),
            };
        })
        .filter(Boolean)
        .sort((left, right) => String(right.cached_at || "").localeCompare(String(left.cached_at || "")))
        .slice(0, CEO_FOLLOW_UP_QUEUE_CACHE_LIMIT);
    return entries.reduce((acc, entry) => {
        acc[entry.session_id] = entry.items;
        return acc;
    }, {});
}

function persistCeoFollowUpQueueCache() {
    const cache = pruneCeoFollowUpQueueCache(S.ceoQueuedFollowUps || {});
    const items = Object.entries(cache).map(([sessionId, queuedItems]) => ({
        session_id: sessionId,
        items: queuedItems,
    }));
    if (!items.length) {
        removeSessionJson(CEO_FOLLOW_UP_QUEUE_CACHE_KEY);
        return;
    }
    writeSessionJson(CEO_FOLLOW_UP_QUEUE_CACHE_KEY, { items });
}

function schedulePersistCeoFollowUpQueueCache() {
    if (S.ceoQueuedFollowUpsPersistId) window.clearTimeout(S.ceoQueuedFollowUpsPersistId);
    S.ceoQueuedFollowUpsPersistId = window.setTimeout(() => {
        S.ceoQueuedFollowUpsPersistId = null;
        persistCeoFollowUpQueueCache();
    }, 120);
}

function flushCeoFollowUpQueueCachePersist() {
    if (S.ceoQueuedFollowUpsPersistId) {
        window.clearTimeout(S.ceoQueuedFollowUpsPersistId);
        S.ceoQueuedFollowUpsPersistId = null;
    }
    persistCeoFollowUpQueueCache();
}

function hydrateCeoFollowUpQueueCache() {
    const raw = readSessionJson(CEO_FOLLOW_UP_QUEUE_CACHE_KEY);
    const items = Array.isArray(raw?.items) ? raw.items : [];
    const next = {};
    items.forEach((entry) => {
        const sessionId = String(entry?.session_id || "").trim();
        if (!sessionId) return;
        const normalizedItems = normalizeCeoQueuedFollowUpList(entry?.items);
        if (!normalizedItems.length) return;
        next[sessionId] = normalizedItems;
    });
    S.ceoQueuedFollowUps = pruneCeoFollowUpQueueCache(next);
}

function getCeoQueuedFollowUps(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    return normalizeCeoQueuedFollowUpList(S.ceoQueuedFollowUps?.[key] || []);
}

function getCeoServerQueuedFollowUps(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    // 已被回合接走的条目在这里就出局：镜像只是每帧的整表读数，而"接走"之后服务端还会
    // 在若干帧里继续报它。判据只用 turn_id（条目 id 是 `server:<turn_id>`），不读正文。
    return normalizeCeoServerQueuedFollowUpList(S.ceoServerQueuedFollowUps?.[key] || [])
        .filter((item) => !isCeoTakenFollowUpTurn(key, ceoServerQueuedFollowUpTurnId(item?.id)));
}

function getMergedCeoQueuedFollowUps(sessionId = activeSessionId()) {
    const serverItems = getCeoServerQueuedFollowUps(sessionId);
    // 浏览器这一侧只保留"还没发给 runtime"的条目：带 runtime_sent_at 的那一半服务端已经
    // 知道了，两份都画就会在候选条里重复出现。判等连附件一起比：只比正文会把一条
    // 带附件的补充错当成镜像。
    const localItems = getCeoQueuedFollowUps(sessionId).filter((item) => {
        if (!String(item?.runtime_sent_at || "").trim()) return true;
        return !serverItems.some((serverItem) => ceoFollowUpsEquivalent(item, serverItem));
    });
    return [...serverItems, ...localItems];
}

function adoptCeoServerQueuedFollowUpsFromState(state = {}, sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    // 只存原样数组，读的时候再规范化：存规范化结果会让第二次读把已规范化的条目再过滤一遍
    // （它们没有 content 字段），候选条于是自己把自己清空。
    const next = Array.isArray(state?.queued_follow_up_messages) ? state.queued_follow_up_messages : [];
    // 镜像报回来的 turn_id 先登记进 armed 账：队列被接走时镜像随空队列帧清空，
    // 画气泡的识别要靠这份账活过那一刻。已接走的账是永久的，迟到的旧帧不得重新登记。
    let armed = ceoArmedFollowUpTurnIds.get(key);
    next.forEach((item) => {
        const turnId = String(item?.metadata?.["_transcript_turn_id"] || "").trim();
        if (!turnId || isCeoTakenFollowUpTurn(key, turnId)) return;
        if (!armed) {
            armed = new Set();
            ceoArmedFollowUpTurnIds.set(key, armed);
        }
        armed.add(turnId);
    });
    const current = Array.isArray(S.ceoServerQueuedFollowUps?.[key]) ? S.ceoServerQueuedFollowUps[key] : [];
    if (JSON.stringify(next) === JSON.stringify(current)) return false;
    S.ceoServerQueuedFollowUps = { ...(S.ceoServerQueuedFollowUps || {}), [key]: next };
    return true;
}

function removeEquivalentCeoQueuedFollowUps(sessionId, target = null) {
    const key = String(sessionId || "").trim();
    if (!key || !target) return false;
    const current = getCeoQueuedFollowUps(key);
    // 只清"已经交给 runtime"的那一份：同文的未发送草稿是用户另写的一条，不能一起删。
    const kept = current.filter((item) => !(
        String(item?.runtime_sent_at || "").trim()
        && ceoFollowUpsEquivalent(item, target)
    ));
    if (kept.length === current.length) return false;
    setCeoQueuedFollowUps(key, kept);
    return true;
}

function rememberPendingCeoFollowUpWithdrawal(sessionId, item = null) {
    const key = String(sessionId || "").trim();
    if (!key || !item) return;
    const entries = ceoPendingFollowUpWithdrawals.get(key) || [];
    entries.push({
        text: String(item.text || ""),
        uploads: cloneCeoSnapshotAttachments(item.uploads),
    });
    ceoPendingFollowUpWithdrawals.set(key, entries);
}

async function withdrawCeoServerQueuedFollowUpEntry(sessionId, item = null) {
    const key = String(sessionId || "").trim();
    const turnId = ceoServerQueuedFollowUpTurnId(item?.id);
    if (!key || !turnId) return false;
    try {
        await ApiClient.withdrawCeoQueuedFollowUp(key, { turn_id: turnId });
    } catch (error) {
        const code = typeof ApiClient?.getErrorCode === "function" ? ApiClient.getErrorCode(error) : "";
        if (Number(error?.status) === 409 || code === "follow_up_not_queued") {
            pruneCeoServerQueuedFollowUpByTurn(key, turnId);
            renderQueuedCeoFollowUps(key);
            showToast({
                title: "已被本轮接走",
                text: "这条补充已经交给当前回合，不再排在待发送里。",
                kind: "info",
            });
            return false;
        }
        throw error;
    }
    pruneCeoServerQueuedFollowUpByTurn(key, turnId);
    renderQueuedCeoFollowUps(key);
    return true;
}

function reconcileCeoQueuedFollowUpsWithServerMirror(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    const serverItems = getCeoServerQueuedFollowUps(key);
    let changed = false;
    // 本地那份 runtime 已经持有的副本与镜像指向同一条时，本地副本退场：两份并成一行，
    // 之后编辑/删除只处理镜像那一行，不会在镜像被撤下后冒出没有动作的幽灵条目。
    const localItems = getCeoQueuedFollowUps(key);
    const keptLocal = localItems.filter((item) => {
        if (!String(item?.runtime_sent_at || "").trim()) return true;
        return !serverItems.some((serverItem) => ceoFollowUpsEquivalent(item, serverItem));
    });
    if (keptLocal.length !== localItems.length) {
        setCeoQueuedFollowUps(key, keptLocal);
        changed = true;
    }
    // 条目在 turn_id 回来之前就被编辑/删除了：镜像一出现就替用户撤掉服务端那一行。
    const pending = ceoPendingFollowUpWithdrawals.get(key) || [];
    if (pending.length) {
        const remaining = [];
        pending.forEach((entry) => {
            const matched = serverItems.find((serverItem) => ceoFollowUpsEquivalent(entry, serverItem));
            if (!matched) {
                remaining.push(entry);
                return;
            }
            void withdrawCeoServerQueuedFollowUpEntry(key, matched).catch(() => {});
        });
        if (remaining.length !== pending.length) {
            if (remaining.length) ceoPendingFollowUpWithdrawals.set(key, remaining);
            else ceoPendingFollowUpWithdrawals.delete(key);
        }
    }
    return changed;
}

function setCeoQueuedFollowUps(sessionId, items = []) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    const normalizedItems = normalizeCeoQueuedFollowUpList(items);
    const next = { ...(S.ceoQueuedFollowUps || {}) };
    if (normalizedItems.length) next[key] = normalizedItems;
    else delete next[key];
    S.ceoQueuedFollowUps = pruneCeoFollowUpQueueCache(next);
    schedulePersistCeoFollowUpQueueCache();
    const current = getCeoQueuedFollowUps(key);
    renderQueuedCeoFollowUps(key);
    syncCeoPrimaryButton();
    return current;
}

function enqueueCeoFollowUp(sessionId, entry = {}) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    const current = getCeoQueuedFollowUps(key);
    const normalized = normalizeCeoQueuedFollowUpEntry(entry);
    if (!normalized) return current;
    return setCeoQueuedFollowUps(key, [...current, normalized]);
}

function removeCeoQueuedFollowUp(sessionId, entryId) {
    const key = String(sessionId || "").trim();
    const targetId = String(entryId || "").trim();
    if (!key || !targetId) return [];
    const current = getCeoQueuedFollowUps(key).filter((item) => String(item?.id || "").trim() !== targetId);
    return setCeoQueuedFollowUps(key, current);
}

function markCeoQueuedFollowUpsRuntimeSent(sessionId, entryIds = []) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    const targetIds = new Set(
        (Array.isArray(entryIds) ? entryIds : [])
            .map((item) => String(item || "").trim())
            .filter(Boolean)
    );
    if (!targetIds.size) return getCeoQueuedFollowUps(key);
    const sentAt = new Date().toISOString();
    const current = getCeoQueuedFollowUps(key).map((item) => {
        const entryId = String(item?.id || "").trim();
        if (!entryId || !targetIds.has(entryId)) return item;
        return {
            ...item,
            runtime_sent_at: sentAt,
        };
    });
    return setCeoQueuedFollowUps(key, current);
}

function pruneRuntimeSentCeoFollowUps(sessionId = activeSessionId()) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    return getCeoQueuedFollowUps(key);
}

function ceoSnapshotMessageMatchesQueuedFollowUp(message = null, followUp = null) {
    const normalizedMessage = normalizeCeoSnapshotMessage(message);
    if (!normalizedMessage || normalizedMessage.role !== "user") return false;
    const normalizedFollowUp = normalizeCeoQueuedFollowUpEntry(followUp);
    if (!normalizedFollowUp) return false;
    const sameAttachments = JSON.stringify(normalizeUploadList(normalizedMessage.attachments)) === JSON.stringify(normalizedFollowUp.uploads);
    return String(normalizedMessage.content || "") === String(normalizedFollowUp.text || "") && sameAttachments;
}

function consumeRepresentedRuntimeSentCeoFollowUps(sessionId = activeSessionId(), representedMessages = []) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    const normalizedMessages = normalizeCeoSnapshotUserMessages(representedMessages);
    if (!normalizedMessages.length) return getCeoQueuedFollowUps(key);
    const retained = getCeoQueuedFollowUps(key).filter((item) => {
        if (!String(item?.runtime_sent_at || "").trim()) return true;
        return !normalizedMessages.some((message) => ceoSnapshotMessageMatchesQueuedFollowUp(message, item));
    });
    return setCeoQueuedFollowUps(key, retained);
}

function sendActiveCeoFollowUpsToRuntime(
    sessionId = activeSessionId(),
    onlyIds = null,
    { afterTurn = false } = {}
) {
    const key = String(sessionId || "").trim();
    if (!key) return null;
    const targetIds = Array.isArray(onlyIds)
        ? new Set(onlyIds.map((item) => String(item || "").trim()).filter(Boolean))
        : null;
    const queued = getCeoQueuedFollowUps(key).filter((item) => {
        if (String(item?.runtime_sent_at || "").trim()) return false;
        return !targetIds || targetIds.has(String(item?.id || "").trim());
    });
    if (!queued.length) return null;
    const wsOpenState = Number(WebSocket?.OPEN ?? 1);
    if (!S.ceoWs || S.ceoWs.readyState !== wsOpenState) {
        addMsg("Connection is not ready yet. Please try again in a moment.", "system");
        initCeoWs();
        return null;
    }
    S.ceoWs.send(JSON.stringify({
        type: "client.user_message",
        session_id: key,
        // after_turn=true 是「本轮结束后发送」：服务端只排队，不打断当前轮；
        // false 是插话：当前轮在下一个工具批次结束时收尾，本条作为下一轮的第一条输入。
        after_turn: !!afterTurn,
        messages: queued.map((item) => ({
            text: String(item?.text || ""),
            uploads: normalizeUploadList(item?.uploads).map((upload) => ({
                name: upload.name,
                path: upload.path,
                mime_type: upload.mime_type,
                kind: upload.kind,
                size: upload.size,
            })),
        })),
    }));
    const queuedIds = queued.map((item) => String(item?.id || "").trim());
    markCeoQueuedFollowUpsRuntimeSent(key, queuedIds);
    return getCeoQueuedFollowUps(key).filter((item) => queuedIds.includes(String(item?.id || "").trim()));
}

function shiftCeoQueuedFollowUp(sessionId) {
    const key = String(sessionId || "").trim();
    const current = getCeoQueuedFollowUps(key);
    const [first, ...rest] = current;
    setCeoQueuedFollowUps(key, rest);
    return first || null;
}

function promoteRepresentedRuntimeSentCeoFollowUps(sessionId = activeSessionId(), representedMessages = [], { scrollMode = "preserve", insertBefore = null } = {}) {
    const key = String(sessionId || "").trim();
    if (!key) return [];
    const normalizedRepresented = normalizeCeoSnapshotUserMessages(representedMessages);
    if (!normalizedRepresented.length) return [];
    // 服务端镜像（`server:<turn_id>`）里的条目同样可能是"这一批被接走的补充"：本地那份
    // runtime_sent_at 副本在镜像帧到达时就退场了（reconcile 把两份并成一行），只认本地
    // 副本的话，接走这一刻候选条消失、气泡却永远不画，只能刷新后从转录里补出来。
    // 镜像本身也不可靠：drain 接走队列后先广播空队列 state、新回合的在飞帧后到，
    // 这一帧到达时镜像往往已经清空，所以识别再并上 armed 账（镜像登记、画泡才销）。
    const recognizedTurnIds = new Set(
        getCeoServerQueuedFollowUps(key)
            .map((item) => ceoServerQueuedFollowUpTurnId(item?.id))
            .filter(Boolean)
    );
    const armedTurnIds = ceoArmedFollowUpTurnIds.get(key);
    if (armedTurnIds) armedTurnIds.forEach((turnId) => recognizedTurnIds.add(turnId));
    // 这条帧同时负责服务端那一半的退场：本地条目早就被文本去重交给镜像画了，
    // 只摘本地那份的话，消息都进气泡了候选条还挂着。
    retireCeoTakenFollowUpsFromRepresentedMessages(key, normalizedRepresented);
    const current = getCeoQueuedFollowUps(key);
    const promotedEntries = current.filter((item) => (
        String(item?.runtime_sent_at || "").trim()
        && normalizedRepresented.some((message) => ceoSnapshotMessageMatchesQueuedFollowUp(message, item))
    ));
    const promotedMessages = normalizedRepresented.filter((message) => {
        const turnId = String(message?.turn_id || "").trim();
        if (turnId && recognizedTurnIds.has(turnId)) return true;
        return promotedEntries.some((item) => ceoSnapshotMessageMatchesQueuedFollowUp(message, item));
    });
    if (!promotedMessages.length) return [];
    promotedMessages.forEach((message, index) => {
        // 气泡按快照消息画：正文、附件与时间都是服务端权威那份；队列条目只用来判"该不该画"。
        addCeoUserMessage(String(message.content || ""), {
            attachments: normalizeUploadList(message.attachments),
            scrollMode,
            sessionId: key,
            timestamp: String(message.timestamp || ""),
            senderLabel: String(message.sender_label || ""),
            senderId: String(message.sender_id || ""),
            // 与 restore 共用同一把幂等键：同一条补充无论被哪条路先画，都只留一个气泡。
            key: typeof ceoUserMessageKey === "function" ? ceoUserMessageKey(key, message, index) : "",
        });
        // 本地副本先于镜像帧画出来时先记下 turn_id：镜像随后到达也不会再画第二遍。
        const turnId = String(message?.turn_id || "").trim();
        if (turnId) noteCeoTakenFollowUpTurn(key, turnId);
        // 补充消息应落在当前 live 回合之前,而不是 append 到流式输出之后;
        // 与 finalize 增量路径的 insertBefore 语义保持一致。
        if (U && U.ceoFeed && insertBefore && typeof U.ceoFeed.insertBefore === "function") {
            const el = U.ceoFeed.lastElementChild || (Array.from(U.ceoFeed.children || []).slice(-1)[0] || null);
            if (el && el !== insertBefore) {
                try {
                    U.ceoFeed.insertBefore(el, insertBefore);
                } catch (error) {
                    void error;
                }
            }
        }
    });
    const promotedIds = new Set(promotedEntries.map((item) => String(item?.id || "").trim()).filter(Boolean));
    setCeoQueuedFollowUps(key, current.filter((item) => !promotedIds.has(String(item?.id || "").trim())));
    return promotedEntries;
}

function noteCeoTakenFollowUpTurn(sessionId, turnId) {
    const key = String(sessionId || "").trim();
    const target = String(turnId || "").trim();
    if (!key || !target) return false;
    const taken = ceoTakenFollowUpTurnIds.get(key) || new Set();
    if (taken.has(target)) return false;
    taken.add(target);
    ceoTakenFollowUpTurnIds.set(key, taken);
    // 接走即销 armed 账：无论是画成气泡、收尾帧证明还是失败结算，都不许再画第二遍。
    ceoArmedFollowUpTurnIds.get(key)?.delete(target);
    return true;
}

function isCeoTakenFollowUpTurn(sessionId, turnId) {
    const key = String(sessionId || "").trim();
    const target = String(turnId || "").trim();
    if (!key || !target) return false;
    return !!ceoTakenFollowUpTurnIds.get(key)?.has(target);
}

function toggleCeoQueuedFollowUpExpansion(entryId) {
    const key = String(entryId || "").trim();
    if (!key) return;
    if (ceoFollowUpExpandedIds.has(key)) ceoFollowUpExpandedIds.delete(key);
    else ceoFollowUpExpandedIds.add(key);
    renderQueuedCeoFollowUps();
}

function measureCeoFollowUpSingleLine() {
    const chips = Array.from(U.ceoFollowUpQueue?.querySelectorAll?.(".ceo-follow-up-chip") || []);
    chips.forEach((chip) => {
        if (!(chip instanceof HTMLElement)) return;
        const entryId = String(chip.dataset.followUpId || "").trim();
        const name = chip.querySelector(".ceo-follow-up-name");
        const button = chip.querySelector(".ceo-follow-up-expand");
        if (!entryId || !(name instanceof HTMLElement) || !(button instanceof HTMLElement)) return;
        // 展开态的正文盒是换行排版的，量出来的宽度永远"放得下"——再按这个结论收回去
        // 就成了点开即塌。只量收起着的行。
        if (chip.classList?.contains("is-expanded")) return;
        const width = Number(name.clientWidth || 0);
        if (width <= 0) return;
        if (name.scrollWidth <= width + 1) {
            ceoFollowUpSingleLineIds.add(entryId);
            ceoFollowUpExpandedIds.delete(entryId);
            chip.classList.remove("is-expanded");
            button.hidden = true;
        } else {
            ceoFollowUpSingleLineIds.delete(entryId);
            button.hidden = false;
        }
    });
}

function watchCeoFollowUpWidth() {
    if (ceoFollowUpResizeObserver || !U.ceoFollowUpQueue || !window.ResizeObserver) return;
    ceoFollowUpResizeObserver = new ResizeObserver(() => measureCeoFollowUpSingleLine());
    ceoFollowUpResizeObserver.observe(U.ceoFollowUpQueue);
}

function renderQueuedCeoFollowUps(sessionId = activeSessionId()) {
    if (!U.ceoFollowUpQueue) return;
    const key = String(sessionId || "").trim();
    const items = getMergedCeoQueuedFollowUps(key);
    U.ceoFollowUpQueue.hidden = !items.length;
    // 本次渲染实际用的活跃态：syncCeoFollowUpActionsForSession 据此判断要不要重画。
    ceoFollowUpLiveStateBySession.set(key, !!ceoSessionHasLiveTurn(key));
    if (!items.length) {
        U.ceoFollowUpQueue.replaceChildren();
        return;
    }
    U.ceoFollowUpQueue.innerHTML = `
        <div class="ceo-follow-up-chip-list" role="list">
            ${items.map((item, index) => {
                const rawId = String(item.id || "");
                const entryId = esc(rawId);
                const singleLine = ceoFollowUpSingleLineIds.has(rawId);
                const expanded = !singleLine && ceoFollowUpExpandedIds.has(rawId);
                const expandLabel = expanded ? "收起正文" : "展开正文";
                const actions = [`
                    <button type="button" class="ceo-follow-up-action ceo-follow-up-expand" data-follow-up-expand="${entryId}"
                        aria-expanded="${expanded ? "true" : "false"}" aria-label="${expandLabel}" title="${expandLabel}"${singleLine ? " hidden" : ""}>
                        <i data-lucide="${expanded ? "chevron-up" : "chevron-down"}"></i>
                    </button>
                `];
                // 已交给 runtime 的条目（服务端已在排队，或本地刚转出去、镜像帧还没回来）
                // 不再给"插话"：那颗按钮的位置换成同一句话的状态提示。编辑与删除留着，
                // 两者都会先撤服务端那一行再退场，点完不会继续挂在输入区上方。
                // 在跑判定按会话现算（ceoSessionHasLiveTurn）：S.ceoTurnActive 会被切会话
                // 清零、缓存恢复又不置回，只看它切回正在跑的会话就会丢掉这颗按钮。
                const runtimeHeld = !!item.accepted_by_runtime || !!String(item.runtime_sent_at || "").trim();
                if (runtimeHeld) {
                    // 已转出的条目分两档：after_turn 等本轮自然收尾，插话让当前轮在
                    // 下一个工具批次结束时收尾。状态提示要跟着真实时机走，不能把插话
                    // 说成「本轮结束后发送」。
                    if (item.after_turn === false) {
                        actions.push(`<span class="ceo-follow-up-pending" title="插话已交给运行时，当前这轮跑完手上的工具就收尾，这条即将发出">插话即将发送</span>`);
                    } else {
                        actions.push(`<span class="ceo-follow-up-pending" title="已交给运行时，当前这轮跑完手上的工具就收尾，这条作为下一轮的第一句发出">本轮结束后发送</span>`);
                    }
                } else if (ceoSessionHasLiveTurn(key)) {
                    actions.push(`<button type="button" class="ceo-follow-up-action ceo-follow-up-flush" data-follow-up-flush="${entryId}"
                            aria-label="插话" title="插话：当前这轮跑完手上的工具就停下，这条接着发">
                            <i data-lucide="send"></i><span>插话</span>
                        </button>`);
                }
                actions.push(`<button type="button" class="ceo-follow-up-action" data-follow-up-withdraw="${entryId}" aria-label="编辑" title="编辑：把正文取回输入框继续改">
                        <i data-lucide="pencil"></i>
                    </button>`);
                actions.push(`<button type="button" class="ceo-follow-up-action ceo-follow-up-remove" data-follow-up-remove="${entryId}" aria-label="删除" title="删除这条待发送补充">
                        <i data-lucide="trash-2"></i>
                    </button>`);
                return `
                <div class="ceo-follow-up-chip${expanded ? " is-expanded" : ""}" role="listitem" data-follow-up-id="${entryId}">
                    <span class="ceo-follow-up-kind">${index + 1}</span>
                    <span class="ceo-follow-up-name">${esc(String(item.text || "").trim() || summarizeUploads(item.uploads || []))}</span>
                    ${actions.join("")}
                </div>
            `;
            }).join("")}
        </div>
    `;
    scheduleCeoComposerUsageRefresh();
    icons();
    watchCeoFollowUpWidth();
    measureCeoFollowUpSingleLine();
}

function findCeoQueuedFollowUpEntry(sessionId, entryId) {
    const key = String(sessionId || "").trim();
    const target = String(entryId || "").trim();
    if (!key || !target) return null;
    return getMergedCeoQueuedFollowUps(key).find((item) => String(item?.id || "").trim() === target) || null;
}

function ceoServerQueuedFollowUpTurnId(entryId) {
    const raw = String(entryId || "").trim();
    return raw.startsWith("server:") ? raw.slice("server:".length).trim() : "";
}

function flushCeoQueuedFollowUp(entryId) {
    const sessionId = activeSessionId();
    const item = findCeoQueuedFollowUpEntry(sessionId, entryId);
    if (!sessionId || !item || item.accepted_by_runtime) return false;
    const sent = sendActiveCeoFollowUpsToRuntime(sessionId, [String(item.id || "")]);
    if (!sent) {
        showToast({ title: "未能并入本轮", text: "连接未就绪，条目仍留在待发送里。", kind: "warn" });
        return false;
    }
    renderQueuedCeoFollowUps(sessionId);
    return true;
}

function pruneCeoServerQueuedFollowUpByTurn(sessionId, turnId) {
    const serverKey = String(sessionId || "").trim();
    const remaining = (Array.isArray(S.ceoServerQueuedFollowUps?.[serverKey]) ? S.ceoServerQueuedFollowUps[serverKey] : [])
        .filter((raw) => String(raw?.metadata?.["_transcript_turn_id"] || "").trim() !== turnId);
    S.ceoServerQueuedFollowUps = {
        ...(S.ceoServerQueuedFollowUps || {}),
        [serverKey]: remaining,
    };
    // 撤回的条目不会再被任何回合接走：armed 账一起销掉，别留给后面的帧误画。
    ceoArmedFollowUpTurnIds.get(serverKey)?.delete(String(turnId || "").trim());
}

function retireCeoTakenFollowUpsFromRepresentedMessages(sessionId = activeSessionId(), representedMessages = []) {
    const key = String(sessionId || "").trim();
    if (!key) return false;
    // 与 promote 同一套识别：镜像 ∪ armed。失败结算/快照恢复走到这里时镜像可能已被
    // 空队列帧清空，只认镜像会让 armed 账销不掉。
    const recognized = new Set(
        normalizeCeoServerQueuedFollowUpList(S.ceoServerQueuedFollowUps?.[key] || [])
            .map((item) => ceoServerQueuedFollowUpTurnId(item?.id))
            .filter(Boolean)
    );
    const armed = ceoArmedFollowUpTurnIds.get(key);
    if (armed) armed.forEach((turnId) => recognized.add(turnId));
    if (!recognized.size) return false;
    let retired = false;
    (Array.isArray(representedMessages) ? representedMessages : []).forEach((message) => {
        const turnId = String(message?.turn_id || "").trim();
        if (!turnId || !recognized.has(turnId)) return;
        if (noteCeoTakenFollowUpTurn(key, turnId)) retired = true;
    });
    if (!retired) return false;
    renderQueuedCeoFollowUps(key);
    return true;
}

async function releaseCeoQueuedFollowUp(entryId, { refillComposer }) {
    const sessionId = activeSessionId();
    const item = findCeoQueuedFollowUpEntry(sessionId, entryId);
    if (!sessionId || !item) return false;
    const turnId = ceoServerQueuedFollowUpTurnId(item.id);
    const accepted = !!item.accepted_by_runtime && !!turnId;
    ceoFollowUpExpandedIds.delete(String(item.id || ""));

    // 先把条目从输入区上方拿走：编辑与删除都该立即生效，不等一次网络往返。
    // 这里还必须顺手清掉本地那份 runtime_sent_at 副本：服务端镜像撤下后它会从
    // 文本去重里重新冒出来，画成一个没有动作按钮、也不会再发送的幽灵条目。
    let previousServerItems = null;
    if (accepted) {
        previousServerItems = Array.isArray(S.ceoServerQueuedFollowUps?.[sessionId])
            ? [...S.ceoServerQueuedFollowUps[sessionId]]
            : [];
        pruneCeoServerQueuedFollowUpByTurn(sessionId, turnId);
        removeEquivalentCeoQueuedFollowUps(sessionId, item);
    } else {
        removeCeoQueuedFollowUp(sessionId, item.id);
        removeEquivalentCeoQueuedFollowUps(sessionId, item);
        // 已经转出去、镜像帧还没带回 turn_id：先记下这一条，镜像一出现就补撤回。
        // 还没出门的草稿没有任何服务端状态，删掉即不会再发送。
        if (String(item.runtime_sent_at || "").trim()) {
            rememberPendingCeoFollowUpWithdrawal(sessionId, item);
        }
    }
    if (refillComposer) {
        // 编辑的落点是输入框，不是转录：回填后可继续编辑，不自动发送。
        setCeoComposerDraft(sessionId, {
            text: String(item.text || ""),
            uploads: normalizeUploadList(item.uploads),
        });
        restoreCeoComposerDraftForSession(sessionId);
    }
    renderQueuedCeoFollowUps(sessionId);
    syncCeoPrimaryButton();
    if (!accepted) return true;

    try {
        await ApiClient.withdrawCeoQueuedFollowUp(sessionId, { turn_id: turnId });
        // await 期间可能来了一帧 state 把镜像写回：成功后再清一次并重画。
        pruneCeoServerQueuedFollowUpByTurn(sessionId, turnId);
        removeEquivalentCeoQueuedFollowUps(sessionId, item);
        renderQueuedCeoFollowUps(sessionId);
        return true;
    } catch (error) {
        const code = typeof ApiClient?.getErrorCode === "function" ? ApiClient.getErrorCode(error) : "";
        if (Number(error?.status) === 409 || code === "follow_up_not_queued") {
            // 409 说的是"这条已经不在服务端队列里"（被某个安全边界接走了），
            // 那是退场信号而不是失败：条目已经拿走，不再画回来。
            pruneCeoServerQueuedFollowUpByTurn(sessionId, turnId);
            removeEquivalentCeoQueuedFollowUps(sessionId, item);
            renderQueuedCeoFollowUps(sessionId);
            showToast({
                title: "已被本轮接走",
                text: "这条补充已经交给当前回合，不再排在待发送里。",
                kind: "info",
            });
            return false;
        }
        // 服务端那一行还在：恢复镜像，免得界面说撤下了而下一轮照旧发出去。
        if (previousServerItems) {
            S.ceoServerQueuedFollowUps = {
                ...(S.ceoServerQueuedFollowUps || {}),
                [sessionId]: previousServerItems,
            };
        }
        renderQueuedCeoFollowUps(sessionId);
        showToast({
            title: "撤下失败",
            text: String(error?.message || "该条补充可能已被本轮接走，无法撤回。"),
            kind: "error",
        });
        return false;
    }
}

function withdrawCeoQueuedFollowUp(entryId) {
    return releaseCeoQueuedFollowUp(entryId, { refillComposer: true });
}

function discardCeoQueuedFollowUp(entryId) {
    return releaseCeoQueuedFollowUp(entryId, { refillComposer: false });
}

function maybeDispatchQueuedCeoFollowUps() {
    if (S.ceoQueuedFollowUpDispatching || S.ceoSessionBusy || S.ceoSessionCatalogBusy) return false;
    const sessionId = activeSessionId();
    if (!sessionId) return false;
    // 这一轮还没走完就不能派发：切会话会把 S.ceoTurnActive 清零、快照恢复又不置回，
    // 只看它会提前把队列发成新回合。
    if (ceoSessionHasLiveTurn(sessionId)) return false;
    const current = getCeoQueuedFollowUps(sessionId);
    const queued = current.filter((item) => !String(item?.runtime_sent_at || "").trim());
    if (!queued.length) return false;
    S.ceoQueuedFollowUpDispatching = true;
    try {
        const retained = current.filter((item) => String(item?.runtime_sent_at || "").trim());
        setCeoQueuedFollowUps(sessionId, retained);
        const sent = sendImmediateCeoMessageBatch(
            queued.map((item) => ({ text: item.text, uploads: item.uploads })),
            { scrollMode: "bottom" }
        );
        if (!sent) {
            setCeoQueuedFollowUps(sessionId, current);
            return false;
        }
        return true;
    } finally {
        S.ceoQueuedFollowUpDispatching = false;
    }
}

function syncCeoAttachButton() {
    if (!U.ceoAttach) return;
    U.ceoAttach.disabled = (
        !!S.ceoUploadBusy
        || !!S.ceoSessionBusy
        || !!S.ceoSessionCatalogBusy
        || !activeSessionId()
        || !activeSessionCanMessage()
    );
}

// 待发送 chip 的图标按文件类型取，不再画「图片」「文件」文字胶囊。
// 分组只影响图标；kind 已经判出 image/audio 时优先按 kind 走。
const CEO_UPLOAD_ICON_GROUPS = [
    { icon: "file-image", suffixes: ["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg", "avif", "ico", "heic", "heif", "tif", "tiff"] },
    { icon: "file-audio", suffixes: ["mp3", "wav", "ogg", "oga", "m4a", "aac", "flac", "opus", "weba"] },
    { icon: "file-video", suffixes: ["mp4", "webm", "m4v", "ogv", "mov", "avi", "mkv"] },
    { icon: "file-archive", suffixes: ["zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz", "zst"] },
    { icon: "file-spreadsheet", suffixes: ["csv", "tsv", "xls", "xlsx", "ods"] },
    { icon: "file-code", suffixes: ["json", "jsonl", "yaml", "yml", "toml", "ini", "cfg", "conf", "xml", "py", "js", "jsx", "ts", "tsx", "sh", "bash", "bat", "ps1", "sql", "java", "c", "h", "cpp", "hpp", "rs", "go", "rb", "php", "lua", "r", "kt", "swift", "css", "html", "htm"] },
    { icon: "file-text", suffixes: ["pdf", "doc", "docx", "txt", "md", "markdown", "rst", "rtf", "odt", "log", "srt", "vtt", "tex"] },
];

function ceoUploadFileSuffix(item = {}) {
    const base = String(item.name || item.path || "").split(/[\\/]/).pop() || "";
    const dot = base.lastIndexOf(".");
    return dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
}

function ceoUploadIconName(item = {}) {
    const kind = String(item.kind || "").trim();
    const mime = String(item.mime_type || item.mimeType || "").toLowerCase();
    if (kind === "image" || mime.startsWith("image/")) return "file-image";
    if (kind === "audio" || mime.startsWith("audio/")) return "file-audio";
    if (mime.startsWith("video/")) return "file-video";
    const suffix = ceoUploadFileSuffix(item);
    const group = CEO_UPLOAD_ICON_GROUPS.find((entry) => entry.suffixes.includes(suffix));
    return group ? group.icon : "file";
}

function renderCeoUploadChip(item = {}, index = 0) {
    const name = String(item.name || item.path || "附件");
    const href = typeof ceoAttachmentHref === "function"
        ? ceoAttachmentHref(item, activeSessionId())
        : String(item.url || "").trim();
    const kind = String(item.kind || "").trim() || "auto";
    return `
        <div class="ceo-upload-chip" role="listitem">
            <a class="ceo-upload-open" href="${esc(href || "#")}" data-media-open="${esc(kind)}"
               data-media-name="${esc(name)}" title="打开 ${esc(name)}">
                <span class="ceo-upload-kind" aria-hidden="true"><i data-lucide="${ceoUploadIconName(item)}"></i></span>
                <span class="ceo-upload-meta">
                    <span class="ceo-upload-name">${esc(name)}</span>
                    <span class="ceo-upload-size">${esc(formatFileSize(item.size))}</span>
                </span>
            </a>
            <button type="button" class="ceo-upload-remove" data-upload-remove="${index}" aria-label="移除附件">
                <i data-lucide="x"></i>
            </button>
        </div>
    `;
}

function renderPendingCeoUploads() {
    if (!U.ceoUploadList) return;
    const uploads = normalizeUploadList(S.ceoUploads);
    U.ceoUploadList.hidden = !uploads.length && !S.ceoUploadBusy;
    U.ceoUploadList.setAttribute("aria-busy", S.ceoUploadBusy ? "true" : "false");
    if (!uploads.length && !S.ceoUploadBusy) {
        U.ceoUploadList.replaceChildren();
    } else {
        const status = S.ceoUploadBusy ? '<div class="ceo-upload-status">附件上传中...</div>' : "";
        U.ceoUploadList.innerHTML = `
            ${status}
            <div class="ceo-upload-chip-list" role="list">
                ${uploads.map((item, index) => renderCeoUploadChip(item, index)).join("")}
            </div>
        `;
    }
    syncCeoAttachButton();
    syncCeoPrimaryButton();
    syncCeoSessionActions();
    scheduleCeoComposerUsageRefresh();
    icons();
}

function removePendingCeoUpload(index) {
    const next = normalizeUploadList(S.ceoUploads);
    if (index < 0 || index >= next.length) return;
    next.splice(index, 1);
    S.ceoUploads = next;
    syncActiveCeoComposerDraft();
    renderPendingCeoUploads();
}

function syncCeoVoiceButton() {
    const button = U.ceoVoiceBtn;
    syncCeoVoiceOptions();
    if (!button) return;
    const recording = Boolean(S.ceoVoice);
    button.setAttribute("aria-pressed", recording ? "true" : "false");
    button.classList.toggle("is-recording", recording);
    button.innerHTML = `<i data-lucide="${recording ? "mic-off" : "mic"}"></i>`;
    button.title = recording ? "停止并识别" : "语音输入";
    icons();
}

function stopCeoVoiceCapture() {
    const capture = S.ceoVoice;
    if (!capture) return;
    S.ceoVoice = null;
    if (capture.timer) window.clearTimeout(capture.timer);
    capture.stream.getTracks().forEach((track) => track.stop());
    syncCeoVoiceButton();
    // 不在这里取数据：MediaRecorder 的最后一片要等 stop() 之后的 ondataavailable
    // 才落地，提前读会吞掉尾音。收尾统一挂在 onstop。
    try {
        capture.recorder.stop();
    } catch (error) {
        void error;
    }
}

function formatVoiceBytes(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value <= 0) return "";
    const mb = value / (1024 * 1024);
    return mb >= 10 ? `${Math.round(mb)} MB` : `${Math.round(mb * 10) / 10} MB`;
}

function provisionCeoVoiceEngine() {
    if (ceoVoicePreparing) return ceoVoicePreparing;
    const run = async () => {
        const startedAt = Date.now();
        try {
            await ApiClient.prepareCeoVoice();
            while (true) {
                const status = await ApiClient.getCeoVoiceStatus();
                if (status && status.ready) {
                    closeToast();
                    ceoVoiceEngineReady = true;
                    showToast({ title: "语音已就绪", text: "点麦克风开始录音，说完再点一次。", kind: "success", durationMs: 4000 });
                    return true;
                }
                const prep = (status && status.prepare) || {};
                if (prep.state === "error") {
                    showToast({ title: "语音下载失败", text: String(prep.error || "未知错误"), kind: "error", durationMs: 9000 });
                    return false;
                }
                if (Date.now() - startedAt > VOICE_PREPARE_MAX_MS) {
                    showToast({ title: "语音下载超时", text: "这台机器到下载源太慢，稍后再点一次麦克风会继续下载（支持断点续传）。", kind: "error", durationMs: 9000 });
                    return false;
                }
                showToast({
                    title: "首次使用需要下载语音",
                    text: voicePrepareText(status),
                    kind: "info",
                    persistent: true,
                });
                await new Promise((resolve) => window.setTimeout(resolve, VOICE_PREPARE_POLL_MS));
            }
        } catch (error) {
            showToast({
                title: "语音下载失败",
                text: String(error && error.message ? error.message : error),
                kind: "error",
                durationMs: 9000,
            });
            return false;
        }
    };
    ceoVoicePreparing = run().finally(() => { ceoVoicePreparing = null; });
    return ceoVoicePreparing;
}

async function ensureCeoVoiceEngine() {
    if (ceoVoiceEngineReady) return true;
    let status;
    try {
        status = await ApiClient.getCeoVoiceStatus();
    } catch (error) {
        showToast({
            title: "无法确认语音状态",
            text: String(error && error.message ? error.message : error),
            kind: "error",
            durationMs: 8000,
        });
        return false;
    }
    const gate = voiceEngineGate(status);
    if (gate === "ready") {
        ceoVoiceEngineReady = true;
        return true;
    }
    if (gate === "disabled") {
        showToast({
            title: "语音识别已关闭",
            text: "这台设备的配置里 stt.enabled 是关的，打开后才能用麦克风。",
            kind: "error",
            durationMs: 8000,
        });
        return false;
    }
    showToast({
        title: "首次使用需要下载语音",
        text: `${voiceDownloadTotalText(status)}下载完自动开始录音。`,
        kind: "info",
        persistent: true,
    });
    return await provisionCeoVoiceEngine();
}

async function startCeoVoiceCapture() {
    if (S.ceoVoice || S.ceoVoiceBusy) return;
    if (!voiceCaptureSupported()) {
        // getUserMedia 只在安全上下文可用：用局域网 IP 走 http 打开面板时浏览器
        // 直接禁麦克风，这里必须把原因说出来，否则按钮看起来像坏了。
        showToast({
            title: "无法录音",
            text: "当前页面不是安全上下文，浏览器禁止访问麦克风。请用 http://127.0.0.1 或 HTTPS 地址打开面板。",
            kind: "error",
            durationMs: 8000,
        });
        return;
    }
    // 新设备上那 150 MB 还没下来：先下、下完再开录音。反过来做就是用户说完一段话，
    // 才被告知"其实还没装模型"。
    if (!(await ensureCeoVoiceEngine())) return;
    let stream;
    try {
        stream = await navigator.mediaDevices.getUserMedia({
            audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
        });
    } catch (error) {
        showToast({ title: "麦克风不可用", text: String(error && error.message ? error.message : error), kind: "error" });
        return;
    }
    const recorder = new window.MediaRecorder(stream);
    const capture = { recorder, stream, chunks: [], startedAt: Date.now(), timer: null };
    recorder.ondataavailable = (event) => {
        if (event && event.data && event.data.size) capture.chunks.push(event.data);
    };
    recorder.onstop = () => { void finishCeoVoiceTranscription(capture); };
    capture.mimeType = recorder.mimeType || "audio/webm";
    // 到点自己停：上限同时受后端 stt.max_audio_seconds 约束，超了会被拒。
    capture.timer = window.setTimeout(() => stopCeoVoiceCapture(), VOICE_MAX_MS);
    S.ceoVoice = capture;
    recorder.start();
    syncCeoVoiceButton();
}

async function finishCeoVoiceTranscription(capture) {
    S.ceoVoiceBusy = true;
    syncCeoVoiceOptions();
    showToast({ title: "识别中", text: "正在本机转写，通常需要几秒", kind: "info", persistent: true });
    try {
        const blob = new Blob(capture.chunks, { type: capture.mimeType });
        const wav = await audioBlobToWav16k(blob);
        const result = await ApiClient.transcribeCeoVoice(wav);
        closeToast();
        if (result && result.ok && result.text) {
            // 字节留不留，取决于这条会不会以"语音"的身份发出去：自动发送才带标记，
            // 才配挂一段可回放的录音；手动模式会被编辑，留下字节就是让音频和文本各说
            // 一套，所以用完即扔。判定与上传都在 deliverVoiceText 里一次做完。
            await deliverVoiceText(String(result.text), wav);
            return;
        }
        const missingCode = String((result && result.error_code) || "");
        if (missingCode === "stt_binary_missing" || missingCode === "stt_model_missing") {
            // 过了状态那道门还会缺件，只可能是刚被删掉或换过数据目录：同样按下载处理，
            // 而不是把一句 CLI 命令甩给用户。
            ceoVoiceEngineReady = false;
            closeToast();
            await provisionCeoVoiceEngine();
            return;
        }
        showToast({
            title: "没有识别到文字",
            text: voiceFailureText(result),
            kind: "error",
            durationMs: 9000,
        });
    } catch (error) {
        closeToast();
        showToast({ title: "识别失败", text: String(error && error.message ? error.message : error), kind: "error" });
    } finally {
        S.ceoVoiceBusy = false;
        syncCeoVoiceOptions();
    }
}

function attachVoiceClip(wavBlob) {
    // 复用附件车道：服务端按 audio/wav 判出 kind='audio'，渲染层据此画语音气泡。
    // 上传失败不吞掉转写文字——顶多退化成一条普通文字气泡，比整条消息消失好。
    const file = new File([wavBlob], `voice-${Date.now()}.wav`, { type: "audio/wav" });
    return ApiClient.uploadCeoFiles([file], activeSessionId())
        .then((uploaded) => {
            const clips = normalizeUploadList(uploaded);
            if (!clips.length) return;
            S.ceoUploads = [...normalizeUploadList(S.ceoUploads), ...clips];
            syncActiveCeoComposerDraft();
            renderPendingCeoUploads();
        })
        .catch(() => {});
}

function ceoVoiceAutoSendEnabled() {
    if (S.ceoVoiceAutoSend === null || S.ceoVoiceAutoSend === undefined) return true;
    return Boolean(S.ceoVoiceAutoSend);
}

function setCeoVoiceAutoSend(enabled) {
    S.ceoVoiceAutoSend = Boolean(enabled);
    try {
        window.localStorage.setItem(VOICE_AUTO_SEND_STORAGE_KEY, S.ceoVoiceAutoSend ? "1" : "0");
    } catch (error) {
        void error; // 隐私模式写不进去不影响本次使用
    }
}

function restoreCeoVoiceAutoSend() {
    let stored = null;
    try {
        stored = window.localStorage.getItem(VOICE_AUTO_SEND_STORAGE_KEY);
    } catch (error) {
        void error;
    }
    S.ceoVoiceAutoSend = stored === null ? true : stored === "1";
    if (U.ceoVoiceAutoSend) U.ceoVoiceAutoSend.checked = S.ceoVoiceAutoSend;
}

function syncCeoVoiceOptions() {
    const box = U.ceoVoiceOptions;
    if (!box) return;
    box.hidden = !(S.ceoVoice || S.ceoVoiceBusy);
    if (U.ceoVoiceAutoSend) U.ceoVoiceAutoSend.checked = ceoVoiceAutoSendEnabled();
}

function insertVoiceTextAtCursor(text) {
    const el = U.ceoInput;
    if (!el) return;
    const value = String(el.value || "");
    // 插在光标处、不动两侧：已有草稿不能被语音结果覆盖，也不能被推到末尾。
    const from = Number.isFinite(el.selectionStart) ? el.selectionStart : value.length;
    const to = Number.isFinite(el.selectionEnd) ? el.selectionEnd : from;
    el.value = `${value.slice(0, from)}${text}${value.slice(to)}`;
    const caret = from + text.length;
    if (typeof el.setSelectionRange === "function") {
        try {
            el.setSelectionRange(caret, caret);
        } catch (error) {
            void error;
        }
    }
    syncCeoInputHeight();
    syncActiveCeoComposerDraft();
    syncCeoPrimaryButton();
    el.focus();
}

async function deliverVoiceText(text, clip) {
    const draftBefore = String(U.ceoInput ? U.ceoInput.value : "");
    if (ceoVoiceAutoSendEnabled() && !draftBefore.trim()) {
        U.ceoInput.value = `${VOICE_AUTO_SEND_PREFIX}${text}`;
        if (clip) {
            // 带标记发出的这一条才留字节：语音气泡要能回放，而服务端
            // /api/ceo/transcribe 转写完就把字节丢了（不落盘是它的契约）。
            await attachVoiceClip(clip);
        }
        sendCeoMessage();
        // sendCeoMessage 成功时会清空输入框；没清空说明这条发不出去
        // （会话忙、只读、没选中会话），把文本留在框里比吞掉它好。
        if (String(U.ceoInput.value || "") !== "") {
            showToast({ title: "未能自动发送", text: "语音文字已留在输入框，可手动发送。", kind: "info", durationMs: 7000 });
            syncCeoPrimaryButton();
        }
        return;
    }
    // 走到这里就是不落字节的那条道：识别文字进输入框由用户改，改完当普通文本发。
    insertVoiceTextAtCursor(text);
    if (ceoVoiceAutoSendEnabled()) {
        // 自动发送开着但框里已有草稿：不替用户决定要不要把草稿一起发出去。
        showToast({ title: "已插入语音文字", text: "输入框里原有内容，本次未自动发送。", kind: "info", durationMs: 7000 });
    }
}

function handleCeoVoiceClick() {
    if (S.ceoVoice) {
        stopCeoVoiceCapture();
        return;
    }
    void startCeoVoiceCapture();
}
