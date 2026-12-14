const CEO_APPROVAL_DRAFT_STORAGE_PREFIX = "g3ku.ceo.approval-draft.v1";
const CEO_APPROVAL_ARGS_PREVIEW_MAX_CHARS = 260;

function createEmptyCeoApprovalFlow() {
    return {
        active: false,
        submitting: false,
        sessionId: "",
        interruptId: "",
        batchId: "",
        mode: "",
        submissionMode: "",
        reviewItems: [],
        decisions: {},
        currentIndex: 0,
        argsItemId: "",
    };
}

function ensureCeoGovernanceState() {
    if (!S.ceoGovernanceMode || typeof S.ceoGovernanceMode !== "object") {
        S.ceoGovernanceMode = {
            enabled: false,
            draftEnabled: null,
            loading: false,
            saving: false,
            loaded: false,
            updatedAt: "",
            panelOpen: false,
            whitelistTools: [],
            whitelistCustomized: false,
            whitelistDraft: [],
            whitelistToolsCatalog: [],
            toolsOpen: false,
            toolsSaving: false,
            toolsDraft: [],
            toolsCatalog: [],
            toolsContext: null,
        };
    }
    if (!S.ceoApprovalFlow || typeof S.ceoApprovalFlow !== "object") {
        S.ceoApprovalFlow = createEmptyCeoApprovalFlow();
    }
    // 模型/上下文面板打开时暂时收起审批浮层；审批状态本身不动。
    if (typeof S.ceoApprovalViewportSuppressed !== "boolean") {
        S.ceoApprovalViewportSuppressed = false;
    }
    if (!U.ceoApprovalViewport) U.ceoApprovalViewport = document.getElementById("ceo-approval-viewport");
    if (!U.ceoApprovalArgsBackdrop) U.ceoApprovalArgsBackdrop = document.getElementById("ceo-approval-args-backdrop");
    if (!U.ceoApprovalArgsDrawer) U.ceoApprovalArgsDrawer = document.getElementById("ceo-approval-args-drawer");
    if (!U.ceoApprovalArgsTitle) U.ceoApprovalArgsTitle = document.getElementById("ceo-approval-args-title");
    if (!U.ceoApprovalArgsSubtitle) U.ceoApprovalArgsSubtitle = document.getElementById("ceo-approval-args-subtitle");
    if (!U.ceoApprovalArgsBody) U.ceoApprovalArgsBody = document.getElementById("ceo-approval-args-body");
    if (!U.ceoApprovalArgsClose) U.ceoApprovalArgsClose = document.getElementById("ceo-approval-args-close");
    if (!U.ceoRiskButton) U.ceoRiskButton = document.getElementById("ceo-risk-btn");
    if (!U.ceoRiskPanel) U.ceoRiskPanel = document.getElementById("ceo-risk-panel");
    if (!U.ceoRiskSandboxButton) U.ceoRiskSandboxButton = document.getElementById("ceo-risk-sandbox-btn");
    if (!U.ceoRiskSandboxTitle) U.ceoRiskSandboxTitle = document.getElementById("ceo-risk-sandbox-title");
    if (!U.ceoRiskSandboxJailButton) U.ceoRiskSandboxJailButton = document.getElementById("ceo-risk-sandbox-jail-btn");
    if (!U.ceoRiskSandboxJailTitle) U.ceoRiskSandboxJailTitle = document.getElementById("ceo-risk-sandbox-jail-title");
    if (!U.ceoRiskSandboxJailHint) U.ceoRiskSandboxJailHint = document.getElementById("ceo-risk-sandbox-jail-hint");
    if (!U.ceoRiskApprovalButton) U.ceoRiskApprovalButton = document.getElementById("ceo-risk-approval-btn");
    if (!U.ceoRiskApprovalTitle) U.ceoRiskApprovalTitle = document.getElementById("ceo-risk-approval-title");
    if (!U.ceoRiskWhitelistButton) U.ceoRiskWhitelistButton = document.getElementById("ceo-risk-whitelist-btn");
    if (!U.ceoRiskWhitelistHint) U.ceoRiskWhitelistHint = document.getElementById("ceo-risk-whitelist-hint");
    if (!U.ceoRiskExecSettingsBtn) U.ceoRiskExecSettingsBtn = document.getElementById("ceo-risk-exec-settings-btn");
    if (!U.ceoRiskToolsButton) U.ceoRiskToolsButton = document.getElementById("ceo-risk-tools-btn");
    if (!U.ceoRiskToolsHint) U.ceoRiskToolsHint = document.getElementById("ceo-risk-tools-hint");
    if (!U.ceoRiskToolsBackdrop) U.ceoRiskToolsBackdrop = document.getElementById("ceo-risk-tools-backdrop");
    if (!U.ceoRiskToolsDialog) U.ceoRiskToolsDialog = document.getElementById("ceo-risk-tools-dialog");
    if (!U.ceoRiskToolsList) U.ceoRiskToolsList = document.getElementById("ceo-risk-tools-list");
    if (!U.ceoRiskToolsPassword) U.ceoRiskToolsPassword = document.getElementById("ceo-risk-tools-password");
    if (!U.ceoRiskToolsSaveBtn) U.ceoRiskToolsSaveBtn = document.getElementById("ceo-risk-tools-save-btn");
    if (!U.ceoRiskToolsResetBtn) U.ceoRiskToolsResetBtn = document.getElementById("ceo-risk-tools-reset-btn");
    if (!U.ceoRiskToolsCloseBtn) U.ceoRiskToolsCloseBtn = document.getElementById("ceo-risk-tools-close-btn");
    if (!U.ceoRiskModeDraft) U.ceoRiskModeDraft = document.getElementById("ceo-risk-mode-draft");
    if (!U.ceoRiskModeDraftText) U.ceoRiskModeDraftText = document.getElementById("ceo-risk-mode-draft-text");
    if (!U.ceoRiskModeSaveBtn) U.ceoRiskModeSaveBtn = document.getElementById("ceo-risk-mode-save-btn");
    if (!U.ceoRiskWhitelistBackdrop) U.ceoRiskWhitelistBackdrop = document.getElementById("ceo-risk-whitelist-backdrop");
    if (!U.ceoRiskWhitelistDialog) U.ceoRiskWhitelistDialog = document.getElementById("ceo-risk-whitelist-dialog");
    if (!U.ceoRiskWhitelistList) U.ceoRiskWhitelistList = document.getElementById("ceo-risk-whitelist-list");
    if (!U.ceoRiskWhitelistSaveBtn) U.ceoRiskWhitelistSaveBtn = document.getElementById("ceo-risk-whitelist-save-btn");
    if (!U.ceoRiskWhitelistCloseBtn) U.ceoRiskWhitelistCloseBtn = document.getElementById("ceo-risk-whitelist-close-btn");
    if (!U.execWhitelistBackdrop) U.execWhitelistBackdrop = document.getElementById("exec-whitelist-backdrop");
    if (!U.execWhitelistDialog) U.execWhitelistDialog = document.getElementById("exec-whitelist-dialog");
    if (!U.execApprovalList) U.execApprovalList = document.getElementById("exec-approval-list");
    if (!U.execWhitelistList) U.execWhitelistList = document.getElementById("exec-whitelist-list");
    if (!U.execApprovalRefreshBtn) U.execApprovalRefreshBtn = document.getElementById("exec-approval-refresh-btn");
    if (!U.execWhitelistCloseBtn) U.execWhitelistCloseBtn = document.getElementById("exec-whitelist-close-btn");
    if (!U.execWhitelistAddForm) U.execWhitelistAddForm = document.getElementById("exec-whitelist-add-form");
    if (!U.execWhitelistPatternInput) U.execWhitelistPatternInput = document.getElementById("exec-whitelist-pattern-input");
    if (!U.execWhitelistScopeInput) U.execWhitelistScopeInput = document.getElementById("exec-whitelist-scope-input");
    if (!U.execWhitelistReasonInput) U.execWhitelistReasonInput = document.getElementById("exec-whitelist-reason-input");
    if (!U.execApprovalWaitForm) U.execApprovalWaitForm = document.getElementById("exec-approval-wait-form");
    if (!U.execApprovalWaitInput) U.execApprovalWaitInput = document.getElementById("exec-approval-wait-input");
}

function governanceModeState() {
    ensureCeoGovernanceState();
    return S.ceoGovernanceMode;
}

function approvalFlowState() {
    ensureCeoGovernanceState();
    return S.ceoApprovalFlow;
}

function approvalDraftStorageKey(sessionId, batchId) {
    return `${CEO_APPROVAL_DRAFT_STORAGE_PREFIX}:${String(sessionId || "").trim()}:${String(batchId || "").trim()}`;
}

function readApprovalDraft(sessionId, batchId) {
    const key = approvalDraftStorageKey(sessionId, batchId);
    try {
        const raw = window.sessionStorage?.getItem(key);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === "object" ? parsed : null;
    } catch (error) {
        void error;
        return null;
    }
}

function persistApprovalDraft(flow = approvalFlowState()) {
    const sessionId = String(flow?.sessionId || "").trim();
    const batchId = String(flow?.batchId || "").trim();
    if (!sessionId || !batchId || (!flow?.active && !flow?.submitting)) return;
    const payload = {
        sessionId,
        batchId,
        currentIndex: Math.max(0, Number(flow.currentIndex) || 0),
        decisions: flow.decisions && typeof flow.decisions === "object" ? flow.decisions : {},
    };
    try {
        window.sessionStorage?.setItem(approvalDraftStorageKey(sessionId, batchId), JSON.stringify(payload));
    } catch (error) {
        void error;
    }
}

function clearApprovalDraft(sessionId, batchId) {
    const key = approvalDraftStorageKey(sessionId, batchId);
    try {
        window.sessionStorage?.removeItem(key);
    } catch (error) {
        void error;
    }
}

function normalizeApprovalDecision(value = "") {
    const normalized = String(value || "").trim().toLowerCase();
    return normalized === "approve" || normalized === "reject" ? normalized : "";
}

function approvalRiskLevel(level = "") {
    const normalized = String(level || "").trim().toLowerCase();
    if (normalized === "low" || normalized === "medium" || normalized === "high") return normalized;
    return "medium";
}

function approvalRiskIcon(level = "") {
    const normalized = approvalRiskLevel(level);
    if (normalized === "high") return "triangle-alert";
    if (normalized === "medium") return "shield";
    return "shield-check";
}

function approvalArgsPreview(args) {
    const raw = typeof args === "string"
        ? args
        : JSON.stringify(args ?? {}, null, 2);
    const text = String(raw || "").trim() || "{}";
    if (text.length <= CEO_APPROVAL_ARGS_PREVIEW_MAX_CHARS) return text;
    return `${text.slice(0, CEO_APPROVAL_ARGS_PREVIEW_MAX_CHARS).trimEnd()}...`;
}

function approvalArgsFullText(args) {
    if (typeof args === "string") return String(args || "").trim() || "{}";
    return JSON.stringify(args ?? {}, null, 2);
}

function approvalReviewItem(raw, index = 0) {
    const source = raw && typeof raw === "object" ? raw : {};
    const toolCallId = String(source.tool_call_id || source.id || `approval-call-${index + 1}`).trim() || `approval-call-${index + 1}`;
    const name = String(source.name || source.tool_name || "unknown_tool").trim() || "unknown_tool";
    const riskLevel = approvalRiskLevel(source.risk_level || source.riskLevel || "");
    const args = source.arguments !== undefined ? source.arguments : (source.args !== undefined ? source.args : {});
    return {
        tool_call_id: toolCallId,
        name,
        risk_level: riskLevel,
        arguments: args,
        args_preview: approvalArgsPreview(args),
    };
}

function normalizeApprovalInterrupt(interrupt, sessionId = activeSessionId()) {
    const source = interrupt && typeof interrupt === "object" ? interrupt : {};
    const value = source.value && typeof source.value === "object" ? source.value : source;
    const kind = String(value.kind || "").trim();
    if (kind === "frontdoor_tool_approval_batch") {
        const reviewItems = (Array.isArray(value.review_items) ? value.review_items : [])
            .map((item, index) => approvalReviewItem(item, index))
            .filter((item) => String(item.tool_call_id || "").trim());
        if (!reviewItems.length) return null;
        return {
            active: true,
            submitting: false,
            sessionId: String(sessionId || "").trim(),
            interruptId: String(source.id || "").trim(),
            batchId: String(value.batch_id || "").trim(),
            mode: String(value.mode || "").trim(),
            submissionMode: String(value.submission_mode || "").trim(),
            reviewItems,
            decisions: {},
            currentIndex: 0,
            argsItemId: "",
        };
    }
    if (kind === "frontdoor_tool_approval") {
        const toolCalls = Array.isArray(value.tool_calls) ? value.tool_calls : [];
        if (!toolCalls.length) return null;
        const reviewItems = toolCalls.map((item, index) => approvalReviewItem({
            tool_call_id: item?.id || item?.tool_call_id,
            name: item?.name || item?.tool_name,
            risk_level: item?.risk_level || "medium",
            arguments: item?.arguments,
        }, index));
        return {
            active: true,
            submitting: false,
            sessionId: String(sessionId || "").trim(),
            interruptId: String(source.id || "").trim(),
            batchId: `legacy:${String(source.id || "approval").trim() || "approval"}`,
            mode: "legacy_review",
            submissionMode: "batch_submit_only",
            reviewItems,
            decisions: {},
            currentIndex: 0,
            argsItemId: "",
        };
    }
    return null;
}

function hydrateApprovalDecisions(flow, draft = null) {
    const nextDecisions = {};
    const draftDecisions = draft && typeof draft.decisions === "object" ? draft.decisions : {};
    flow.reviewItems.forEach((item) => {
        const toolCallId = String(item.tool_call_id || "").trim();
        const current = flow.decisions && typeof flow.decisions === "object" ? flow.decisions[toolCallId] : null;
        const fallback = draftDecisions[toolCallId];
        const decision = normalizeApprovalDecision(current?.decision || fallback?.decision || "");
        const note = String(current?.note || fallback?.note || "").trim();
        nextDecisions[toolCallId] = { decision, note };
    });
    flow.decisions = nextDecisions;
    const maxIndex = Math.max(0, flow.reviewItems.length - 1);
    const draftIndex = Math.max(0, Number(draft?.currentIndex) || 0);
    flow.currentIndex = Math.min(maxIndex, Math.max(0, Number(flow.currentIndex) || 0, draftIndex));
    return flow;
}

function activeApprovalItem(flow = approvalFlowState()) {
    const items = Array.isArray(flow?.reviewItems) ? flow.reviewItems : [];
    if (!items.length) return null;
    const index = Math.min(items.length - 1, Math.max(0, Number(flow?.currentIndex) || 0));
    return items[index] || null;
}

function approvalDecisionFor(toolCallId, flow = approvalFlowState()) {
    const decisions = flow?.decisions && typeof flow.decisions === "object" ? flow.decisions : {};
    return decisions[String(toolCallId || "").trim()] || { decision: "", note: "" };
}

function countApprovalSelections(flow = approvalFlowState()) {
    const items = Array.isArray(flow?.reviewItems) ? flow.reviewItems : [];
    return items.filter((item) => !!normalizeApprovalDecision(approvalDecisionFor(item.tool_call_id, flow).decision)).length;
}

function hasActiveCeoApprovalBlockingState(sessionId = activeSessionId()) {
    const flow = approvalFlowState();
    return !!(flow?.active || flow?.submitting) && String(flow?.sessionId || "").trim() === String(sessionId || "").trim();
}

window.hasActiveCeoApprovalBlockingState = hasActiveCeoApprovalBlockingState;

function clearCeoApprovalFlow({ preserveDraft = true, sessionId = "", batchId = "" } = {}) {
    const flow = approvalFlowState();
    const targetSessionId = String(sessionId || flow.sessionId || "").trim();
    const targetBatchId = String(batchId || flow.batchId || "").trim();
    if (!preserveDraft && targetSessionId && targetBatchId) {
        clearApprovalDraft(targetSessionId, targetBatchId);
    }
    S.ceoApprovalFlow = createEmptyCeoApprovalFlow();
    renderCeoApprovalArgsModal();
    renderCeoApprovalFlow();
}

function applyCeoApprovalFlow(flow, { preserveExistingDecisions = false } = {}) {
    const next = flow && typeof flow === "object" ? { ...createEmptyCeoApprovalFlow(), ...flow } : createEmptyCeoApprovalFlow();
    const draft = readApprovalDraft(next.sessionId, next.batchId);
    if (preserveExistingDecisions) {
        const current = approvalFlowState();
        if (current?.sessionId === next.sessionId && current?.batchId === next.batchId) {
            next.decisions = current.decisions || next.decisions;
            next.currentIndex = current.currentIndex;
            next.submitting = current.submitting;
        }
    }
    hydrateApprovalDecisions(next, draft);
    S.ceoApprovalFlow = next;
    persistApprovalDraft(next);
    renderCeoApprovalArgsModal();
    renderCeoApprovalFlow();
}

function syncCeoApprovalFromInterrupts(interrupts = [], sessionId = activeSessionId(), { authoritative = false } = {}) {
    ensureCeoGovernanceState();
    const normalizedSessionId = String(sessionId || "").trim();
    const nextFlow = (Array.isArray(interrupts) ? interrupts : [])
        .map((item) => normalizeApprovalInterrupt(item, normalizedSessionId))
        .find(Boolean);
    if (!nextFlow) {
        if (authoritative && hasActiveCeoApprovalBlockingState(normalizedSessionId)) {
            clearCeoApprovalFlow({
                preserveDraft: approvalFlowState().submitting,
                sessionId: normalizedSessionId,
            });
        } else {
            renderCeoApprovalFlow();
        }
        return null;
    }
    applyCeoApprovalFlow(nextFlow, { preserveExistingDecisions: true });
    return nextFlow;
}

window.syncCeoApprovalFromInterrupts = syncCeoApprovalFromInterrupts;

const CEO_APPROVAL_REFRESH_MIN_INTERVAL_MS = 350;
const ceoApprovalRefreshState = new Map();

function refreshCeoApprovalFromServer(sessionId = activeSessionId(), { quiet = true } = {}) {
    const normalizedSessionId = String(sessionId || "").trim();
    if (!normalizedSessionId) {
        clearCeoApprovalFlow({ preserveDraft: true });
        return Promise.resolve([]);
    }
    let state = ceoApprovalRefreshState.get(normalizedSessionId);
    if (!state) {
        state = { inflight: null, lastAt: 0, timer: null, waiters: [] };
        ceoApprovalRefreshState.set(normalizedSessionId, state);
    }
    if (state.inflight) return state.inflight;
    const run = () => {
        state.lastAt = Date.now();
        const promise = (async () => {
            try {
                const items = await ApiClient.getCeoPendingInterrupts(normalizedSessionId);
                syncCeoApprovalFromInterrupts(items, normalizedSessionId, { authoritative: true });
                return items;
            } catch (error) {
                if (!quiet) {
                    showToast({
                        title: "审批状态获取失败",
                        text: error?.message || "无法读取当前审批状态。",
                        kind: "error",
                        durationMs: 2600,
                    });
                }
                return [];
            } finally {
                state.inflight = null;
            }
        })();
        state.inflight = promise;
        return promise;
    };
    const elapsed = Date.now() - state.lastAt;
    if (elapsed >= CEO_APPROVAL_REFRESH_MIN_INTERVAL_MS) return run();
    if (!state.timer) {
        state.timer = setTimeout(() => {
            state.timer = null;
            const promise = run();
            state.waiters.splice(0).forEach((resolve) => resolve(promise));
        }, CEO_APPROVAL_REFRESH_MIN_INTERVAL_MS - elapsed);
    }
    return new Promise((resolve) => { state.waiters.push(resolve); });
}

window.refreshCeoApprovalFromServer = refreshCeoApprovalFromServer;

function isApprovalInterruptKind(value = null) {
    const kind = String(value?.kind || "").trim();
    return kind === "frontdoor_tool_approval" || kind === "frontdoor_tool_approval_batch";
}

function clearApprovalInterruptsFromSnapshotCache(sessionId = activeSessionId()) {
    const normalizedSessionId = String(sessionId || "").trim();
    if (!normalizedSessionId || typeof patchCeoSessionSnapshotCache !== "function") return;
    patchCeoSessionSnapshotCache(normalizedSessionId, (entry) => {
        const currentEntry = entry && typeof entry === "object" ? entry : {};
        const stripInterrupts = (snapshot) => {
            if (!snapshot || typeof snapshot !== "object") return { snapshot, changed: false };
            const interrupts = Array.isArray(snapshot?.interrupts) ? snapshot.interrupts : [];
            if (!interrupts.length) return { snapshot, changed: false };
            const kept = interrupts.filter((item) => !isApprovalInterruptKind(item?.value || null));
            if (kept.length === interrupts.length) return { snapshot, changed: false };
            const nextSnapshot = { ...snapshot };
            if (kept.length) nextSnapshot.interrupts = kept;
            else delete nextSnapshot.interrupts;
            return { snapshot: nextSnapshot, changed: true };
        };
        const inflight = stripInterrupts(currentEntry.inflight_turn);
        const preserved = stripInterrupts(currentEntry.preserved_turn);
        if (!inflight.changed && !preserved.changed) return currentEntry;
        return {
            ...currentEntry,
            inflight_turn: inflight.snapshot,
            preserved_turn: preserved.snapshot,
        };
    });
}

function rebindActiveApprovalTurnToUserLane() {
    if (typeof getActiveCeoTurn !== "function") return;
    const turn = getActiveCeoTurn("approval");
    if (!turn || turn.finalized) return;
    turn.source = "user";
}

// 面板上不再单独挂一档说明：解释并进未保存提示，说的是"改完会怎样"。
const CEO_RISK_DRAFT_NOTE_ALL_PASS = "修改后，主 Agent 的 Tool 调用直接执行，不进审批，生效请点击「保存」。";
const CEO_RISK_DRAFT_NOTE_CONDITIONAL = "修改后，白名单外的 Tool 调用逐条送审，渠道会话会在当跳打回给模型，生效请点击「保存」。";

function normalizeGovernanceToolIds(values) {
    const seen = new Set();
    const ids = [];
    (Array.isArray(values) ? values : []).forEach((value) => {
        const toolId = String(value || "").trim();
        if (!toolId || seen.has(toolId)) return;
        seen.add(toolId);
        ids.push(toolId);
    });
    return ids;
}

function applyGovernanceModeItem(state, item) {
    const source = item && typeof item === "object" ? item : {};
    state.enabled = !!source.enabled;
    // 服务端回来的档位就是新基线：草稿要么已经落库，要么被覆盖。
    state.draftEnabled = null;
    state.whitelistTools = normalizeGovernanceToolIds(source.whitelist_tools);
    state.whitelistCustomized = !!source.whitelist_customized;
    state.updatedAt = String(source.updated_at || "").trim();
    state.loaded = true;
}

async function loadToolGovernanceMode({ quiet = true } = {}) {
    ensureCeoGovernanceState();
    const state = governanceModeState();
    if (state.loading) return state;
    state.loading = true;
    renderCeoRiskPanel();
    try {
        applyGovernanceModeItem(state, await ApiClient.getToolGovernanceMode());
        return state;
    } catch (error) {
        if (!quiet) {
            showToast({
                title: "审批档位加载失败",
                text: error?.message || "无法读取工具审批设置。",
                kind: "error",
                durationMs: 2600,
            });
        }
        return state;
    } finally {
        state.loading = false;
        renderCeoRiskPanel();
    }
}

window.loadToolGovernanceMode = loadToolGovernanceMode;

async function saveToolGovernanceMode({ enabled = null, whitelistTools = null } = {}) {
    ensureCeoGovernanceState();
    const state = governanceModeState();
    if (state.saving) return false;
    const payload = {};
    if (enabled !== null) payload.enabled = !!enabled;
    if (whitelistTools !== null) payload.whitelistTools = normalizeGovernanceToolIds(whitelistTools);
    state.saving = true;
    renderCeoRiskPanel();
    try {
        applyGovernanceModeItem(state, await ApiClient.updateToolGovernanceMode(payload));
        // 档位是全局的：保存后要说清这次改动波及所有会话与任务，不只是当前这个会话。
        if (enabled !== null) {
            showToast({
                title: "审批档位已保存",
                text: state.enabled
                    ? "当前所有会话以及任务中的工具调用将按「条件放行」执行，白名单外的调用逐条送审。"
                    : "当前所有会话以及任务中的工具调用将按「全部放行」执行。",
                kind: "success",
                durationMs: 2800,
            });
        }
        return true;
    } catch (error) {
        showToast({
            title: "审批设置保存失败",
            text: error?.message || "无法保存工具审批设置。",
            kind: "error",
            durationMs: 2800,
        });
        return false;
    } finally {
        state.saving = false;
        renderCeoRiskPanel();
    }
}

function openCeoRiskPanel(options = {}) {
    const fromInline = options?.fromInline === true;
    ensureCeoGovernanceState();
    const state = governanceModeState();
    if (state.panelOpen) return;
    // 两栏都锚在同一处输入行左侧，同时开着会叠在一起。
    if (typeof closeCeoModelModePanel === "function") closeCeoModelModePanel();
    // 行内编辑时面板要临时挪进编辑框，否则会开在底部输入区。
    if (typeof placeCeoComposerPanel === "function") placeCeoComposerPanel("ceo-risk-panel", fromInline);
    state.panelOpen = true;
    renderCeoRiskPanel();
    // 行内编辑时面板可能得翻到输入行下方，避免被消息流的滚动容器裁掉。
    if (typeof syncCeoInlineComposerPanels === "function") {
        syncCeoInlineComposerPanels();
        window.requestAnimationFrame?.(syncCeoInlineComposerPanels);
    }
    if (typeof syncCeoComposerFloatingPill === "function") syncCeoComposerFloatingPill();
    if (!state.loaded && !state.loading) void loadToolGovernanceMode({ quiet: false });
}

function closeCeoRiskPanel() {
    ensureCeoGovernanceState();
    if (typeof restoreCeoComposerPanelsFromInline === "function") restoreCeoComposerPanelsFromInline();
    const state = governanceModeState();
    if (!state.panelOpen) return;
    state.panelOpen = false;
    renderCeoRiskPanel();
    if (typeof clearCeoInlineComposerPanelFlip === "function") clearCeoInlineComposerPanelFlip();
    if (typeof syncCeoComposerFloatingPill === "function") syncCeoComposerFloatingPill();
}

function toggleCeoRiskPanel(options = {}) {
    ensureCeoGovernanceState();
    if (governanceModeState().panelOpen) closeCeoRiskPanel();
    else openCeoRiskPanel(options);
}

function hoistToolDetailLayer() {
    // 工具详情抽屉本来就是 position:fixed 的居中层，只是坐在 #view-tools 里，而会话页时那个
    // section 是 display:none。把它连同遮罩搬到 body 上就能就地弹出，不必把操作员带去 Tool 页；
    // 抽屉内部的节点跟着走，U.toolDrawer / U.toolDetail 这些句柄按节点取，不受搬动影响。
    const backdrop = document.getElementById("tool-detail-backdrop");
    const drawer = document.querySelector(".tool-detail-panel");
    [backdrop, drawer].forEach((node) => {
        if (node && node.parentElement !== document.body) document.body.appendChild(node);
    });
}

function openExecToolSettings() {
    if (typeof openTool !== "function") return;
    hoistToolDetailLayer();
    void openTool("exec");
}

// 面板里的档位选择先落草稿：点一下不等于改全局设置，点「保存」才提交。
function ceoRiskModeDraftVisible(state = governanceModeState()) {
    return state.draftEnabled !== null && !!state.draftEnabled !== !!state.enabled;
}

function setCeoRiskModeDraft(nextEnabled) {
    const state = governanceModeState();
    if (state.loading || state.saving) return;
    const next = !!nextEnabled;
    // 选回当前已保存的那一档就是放弃修改，不必留一条"没改也算改"的提示。
    state.draftEnabled = next === !!state.enabled ? null : next;
    renderCeoRiskPanel();
}

// 开关表达的是"审批开着还是关着"：开=条件放行（白名单外逐条送审），关=全部放行。
function toggleCeoRiskModeDraft() {
    const state = governanceModeState();
    if (state.loading || state.saving) return;
    const current = ceoRiskModeDraftVisible(state) ? !!state.draftEnabled : !!state.enabled;
    setCeoRiskModeDraft(!current);
}

async function saveCeoRiskModeDraft() {
    const state = governanceModeState();
    if (state.saving || state.draftEnabled === null) return;
    await saveToolGovernanceMode({ enabled: !!state.draftEnabled });
}

function renderCeoRiskPanel() {
    ensureCeoGovernanceState();
    const state = governanceModeState();
    const panel = U.ceoRiskPanel;
    if (!panel) return;
    panel.hidden = !state.panelOpen;
    const button = U.ceoRiskButton;
    button?.setAttribute?.("aria-expanded", state.panelOpen ? "true" : "false");
    button?.classList?.toggle("is-panel-open", !!state.panelOpen);
    const conditional = !!state.enabled;
    const draftVisible = ceoRiskModeDraftVisible(state);
    // 选择态跟草稿走（用户要看到自己刚拨的开关），盾牌黄灯与白名单入口跟已保存档位走。
    const selectedConditional = draftVisible ? !!state.draftEnabled : conditional;
    const busy = !!state.loading || !!state.saving;
    // 黄色指的是"这一档不拦任何工具调用"，所以亮在全部放行上。
    button?.classList?.toggle("is-all-pass", !conditional);
    if (U.ceoRiskApprovalTitle) {
        U.ceoRiskApprovalTitle.textContent = selectedConditional
            ? "中高风险工具审批已开启"
            : "中高风险工具审批已关闭";
    }
    U.ceoRiskApprovalButton?.setAttribute?.("aria-pressed", selectedConditional ? "true" : "false");
    if (U.ceoRiskApprovalButton) U.ceoRiskApprovalButton.disabled = busy;
    if (U.ceoRiskModeDraft) {
        U.ceoRiskModeDraft.hidden = !draftVisible;
        // 与资源详情抽屉同款：显示即脏，实线高亮 + 绿点。
        U.ceoRiskModeDraft.classList?.toggle?.("is-dirty", draftVisible);
    }
    if (U.ceoRiskModeDraftText) {
        U.ceoRiskModeDraftText.textContent = state.saving
            ? "正在保存…"
            : (selectedConditional ? CEO_RISK_DRAFT_NOTE_CONDITIONAL : CEO_RISK_DRAFT_NOTE_ALL_PASS);
    }
    if (U.ceoRiskModeSaveBtn) U.ceoRiskModeSaveBtn.disabled = busy;
    if (U.ceoRiskWhitelistButton) U.ceoRiskWhitelistButton.hidden = !conditional;
    if (U.ceoRiskWhitelistHint) {
        U.ceoRiskWhitelistHint.textContent = conditional
            ? `${state.whitelistTools.length} 项免审${state.whitelistCustomized ? "" : "（默认低风险）"}`
            : "";
    }
    if (state.panelOpen) {
        renderCeoRiskEntryVisibility();
        void refreshCeoRiskSandboxHint();
    }
}

let ceoSandboxTierCache = {
    sessionId: "",
    restricted: null,
    mode: "",
    sandboxEnabled: false,
    sandboxFailed: false,
    runsInJail: false,
    sandboxAvailable: false,
    trust: "",
    installState: "",
    execAllowed: false,
    allowedTools: [],
    allowedToolsCustomized: false,
    at: 0,
};

// 一处映射：刷新 / 改档 / 改工具列表三个入口都走它，避免字段各写一份。
function ceoSandboxCacheFromItem(item, sessionId, at) {
    return {
        sessionId,
        restricted: item?.mode === "restricted",
        mode: String(item?.mode || ""),
        sandboxEnabled: !!item?.sandbox_enabled,
        sandboxFailed: !!item?.sandbox_failed,
        runsInJail: !!item?.runs_in_jail,
        sandboxAvailable: !!item?.sandbox_available,
        trust: String(item?.trust || ""),
        installState: String(item?.install_state || ""),
        execAllowed: !!item?.exec_allowed,
        allowedTools: Array.isArray(item?.allowed_tools) ? item.allowed_tools.slice() : [],
        allowedToolsCustomized: !!item?.allowed_tools_customized,
        at: at || Date.now(),
    };
}

function ceoRiskToolsVisible() {
    return ceoSandboxTierCache.restricted === true;
}

function ceoRiskExecSettingsVisible() {
    return ceoSandboxTierCache.restricted !== true || !!ceoSandboxTierCache.execAllowed;
}

function renderCeoRiskEntryVisibility() {
    if (U.ceoRiskToolsButton) U.ceoRiskToolsButton.hidden = !ceoRiskToolsVisible();
    if (U.ceoRiskToolsHint) {
        U.ceoRiskToolsHint.textContent = ceoRiskToolsVisible()
            ? `${ceoSandboxTierCache.allowedTools.length} 项${ceoSandboxTierCache.allowedToolsCustomized ? "（已自定义）" : "（默认）"}`
            : "";
    }
    if (U.ceoRiskExecSettingsBtn) U.ceoRiskExecSettingsBtn.hidden = !ceoRiskExecSettingsVisible();
}

// 全权限行：只表达"全权限模式"开/关，和沙箱行各管一件事。
function ceoSandboxRowTitle() {
    if (ceoSandboxTierCache.restricted === null) return "全权限模式";
    return ceoSandboxTierCache.restricted ? "全权限模式已关闭" : "全权限模式已开启";
}

// 沙箱行：项目沙箱可用才出现，开关表达"是否在 jail 里跑"。
function ceoSandboxJailVisible() {
    return !!ceoSandboxTierCache.sandboxAvailable;
}

function ceoSandboxJailHint() {
    if (!ceoSandboxJailVisible()) return "";
    if (ceoSandboxTierCache.sandboxEnabled && !ceoSandboxTierCache.runsInJail) {
        return "沙箱失效：jail 没接住，点开关重试";
    }
    return "";
}

function renderCeoRiskSandboxJail() {
    const button = U.ceoRiskSandboxJailButton;
    if (!button) return;
    const visible = ceoSandboxJailVisible();
    button.hidden = !visible;
    if (!visible) return;
    const on = !!ceoSandboxTierCache.runsInJail;
    button.setAttribute?.("aria-pressed", on ? "true" : "false");
    if (U.ceoRiskSandboxJailTitle) {
        U.ceoRiskSandboxJailTitle.textContent = on ? "沙箱模式已开启" : "沙箱模式已关闭";
    }
    if (U.ceoRiskSandboxJailHint) {
        const hint = ceoSandboxJailHint();
        U.ceoRiskSandboxJailHint.textContent = hint;
        U.ceoRiskSandboxJailHint.hidden = !hint;
    }
    button.title = on ? "关闭后回到受限模式。" : "在沙箱内执行这个会话的数据面工具。";
}

function renderCeoRiskSandboxState() {
    if (U.ceoRiskSandboxTitle) U.ceoRiskSandboxTitle.textContent = ceoSandboxRowTitle();
    // 开关亮的是"全权限"，受限档与未知态都不点亮。
    const fullAccess = ceoSandboxTierCache.restricted === false;
    U.ceoRiskSandboxButton?.setAttribute?.("aria-pressed", fullAccess ? "true" : "false");
    renderCeoRiskSandboxJail();
    renderCeoRiskEntryVisibility();
}

async function refreshCeoRiskSandboxHint() {
    const button = U.ceoRiskSandboxButton;
    if (!button && !U.ceoRiskSandboxTitle) return;
    const sessionId = String(typeof activeSessionId === "function" ? activeSessionId() : "").trim();
    if (!sessionId) {
        ceoSandboxTierCache = {
            sessionId: "",
            restricted: null,
            mode: "",
            sandboxEnabled: false,
            sandboxFailed: false,
            runsInJail: false,
            sandboxAvailable: false,
            trust: "",
            installState: "",
            execAllowed: false,
            allowedTools: [],
            allowedToolsCustomized: false,
            at: 0,
        };
        if (U.ceoRiskSandboxTitle) U.ceoRiskSandboxTitle.textContent = "全权限模式";
        button?.setAttribute?.("aria-pressed", "false");
        if (button) button.disabled = true;
        renderCeoRiskSandboxJail();
        return;
    }
    if (button) button.disabled = false;
    const now = Date.now();
    if (
        ceoSandboxTierCache.sessionId === sessionId
        && ceoSandboxTierCache.restricted !== null
        && now - ceoSandboxTierCache.at < 15000
    ) {
        renderCeoRiskSandboxState();
        return;
    }
    try {
        const response = await fetch(`/api/ceo/sessions/${encodeURIComponent(sessionId)}/sandbox`, {
            credentials: "same-origin",
        });
        if (!response.ok) {
            if (U.ceoRiskSandboxTitle) U.ceoRiskSandboxTitle.textContent = "档位不可用";
            return;
        }
        const payload = await response.json();
        const item = payload.item || {};
        ceoSandboxTierCache = ceoSandboxCacheFromItem(item, sessionId, now);
        renderCeoRiskSandboxState();
    } catch (error) {
        if (U.ceoRiskSandboxTitle) U.ceoRiskSandboxTitle.textContent = "档位不可用";
    }
}

function ceoSandboxModeErrorText(detail) {
    const map = {
        unlock_password_required: "这次切换需要项目解锁口令",
        unlock_password_invalid: "口令不正确",
        sandbox_mode_invalid: "档位取值不合法",
        sandbox_requires_restricted: "先进入受限模式，才能切换沙箱",
        sandbox_value_must_be_bool: "沙箱意图取值不合法",
        session_not_found: "会话不存在",
        allowed_tools_must_be_list: "工具列表格式不对",
        tool_id_too_long: "工具名过长",
    };
    return map[detail] || `切换失败：${detail || "未知错误"}`;
}

async function patchCeoSandboxBody(sessionId, body) {
    const response = await fetch(`/api/ceo/sessions/${encodeURIComponent(sessionId)}/sandbox`, {
        method: "PATCH",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
    });
    let payload = null;
    try {
        payload = await response.json();
    } catch (error) {
        payload = null;
    }
    if (!response.ok) {
        const detail = String(payload?.detail || response.status);
        const failure = new Error(detail);
        failure.detail = detail;
        throw failure;
    }
    return payload?.item || null;
}

async function patchCeoSandboxMode(sessionId, restricted, password) {
    const body = { mode: restricted ? "restricted" : "unrestricted" };
    if (password) body.unlock_password = password;
    return patchCeoSandboxBody(sessionId, body);
}

// 从任何档位一步进沙箱：mode 与 sandbox 一起提交，后端按"目标档就是 restricted"校验。
async function patchCeoSandboxEnterJail(sessionId, password) {
    return patchCeoSandboxBody(sessionId, {
        mode: "restricted",
        sandbox: true,
        unlock_password: password,
    });
}

function applyCeoSandboxMode(item, sessionId) {
    ceoSandboxTierCache = ceoSandboxCacheFromItem(item, sessionId, Date.now());
    if (U.ceoRiskSandboxButton) U.ceoRiskSandboxButton.disabled = false;
    renderCeoRiskSandboxState();
    if (typeof notifySandboxSessionModeChanged === "function") notifySandboxSessionModeChanged(sessionId);
}

function ceoSandboxInstalled() {
    return ceoSandboxTierCache.installState === "ready" || ceoSandboxTierCache.installState === "partial";
}

// 没装成后端时没有"沙箱"可开：同一颗开关表达的是"只读 / 无限制"，文案跟着安装态走。
// 模式开关只表达"受限 / 全权限"：进沙箱是旁边那颗独立按钮的事，文案不再借用"沙箱"。
function ceoSandboxConfirmLabels(turningOn) {
    return {
        title: turningOn ? "进入受限模式？" : "切到全权限模式？",
        confirm: turningOn ? "进入受限模式" : "切到全权限模式",
        done: turningOn ? "已进入受限模式" : "已切到全权限模式",
    };
}

// 开或关都改执行边界，也都会换掉暴露给模型的工具清单：二次确认要把这三件事说清。
function ceoSandboxImpactText(targetRestricted) {
    const thirdParty = ceoSandboxTierCache.trust !== "owner";
    const installed = ceoSandboxInstalled();
    const cacheText = "缓存：切档在下一回合生效；暴露给模型的工具清单会变，下一次请求的缓存前缀失效，首回合要重新预热。";
    if (targetRestricted) {
        return [
            installed
                ? "工具面：收窄到受限集合；数据面工具在 jail 内执行，具体可用工具以会话的允许列表为准。"
                : "工具面：收窄到受限集合；文件写入限本会话工作目录，默认不执行命令行、不派异步任务，具体可用工具以会话的允许列表为准。",
            cacheText,
            thirdParty
                ? "安全：允许列表外的工具调用会被拒绝；这是第三方会话，控制面拒绝继续生效。"
                : "安全：允许列表外的工具调用会被拒绝；这是操作员自己的会话，随时可以再关掉。",
        ].join("\n\n");
    }
    const blocks = [
        "工具面：数据面工具回到宿主执行；写文件、执行命令、联网恢复可用。",
        cacheText,
        thirdParty
            ? "安全：控制面拒绝与记忆门仍然生效，但宿主文件与命令只剩 exec 自身的形态守卫；这个群的发送者因此能触达本机能力。"
            : "安全：工具按你当前系统账号的权限执行；误操作没有第二道边界。",
    ];
    // 沙箱只活在受限档里：切全权限会顺手把沙箱关掉，确认里得说清这个连带动作。
    if (ceoSandboxTierCache.runsInJail) {
        blocks.push("沙箱：这个会话正在沙箱里跑，切到全权限会同时关闭沙箱，沙箱卷里的文件不再参与本会话。");
    }
    return blocks.join("\n\n");
}

// 沙箱只活在受限档：从全权限进沙箱会顺手把本会话降到受限，确认里要提一句。
function ceoSandboxEnterJailText() {
    const blocks = [
        "这个会话的数据面工具改为在沙箱内执行：文件读写落在会话卷，命令在 jail 里跑；控制面（记忆、任务、cron、配置）仍然拒绝或走宿主正常车道。",
    ];
    if (ceoSandboxTierCache.restricted === false) {
        blocks.push("权限：进入沙箱会同时把本会话从全权限切到受限模式，宿主上的写入与执行不再可用。");
    }
    return blocks.join("\n\n");
}

async function toggleCeoRiskSandboxJail() {
    const sessionId = String(typeof activeSessionId === "function" ? activeSessionId() : "").trim();
    if (!sessionId) {
        showToast({ title: "先选择会话", text: "沙箱按会话生效。", kind: "warn", durationMs: 2400 });
        return;
    }
    if (ceoSandboxTierCache.sessionId !== sessionId || ceoSandboxTierCache.restricted === null) {
        await refreshCeoRiskSandboxHint();
    }
    if (ceoSandboxTierCache.sessionId !== sessionId || ceoSandboxTierCache.restricted === null) {
        showToast({
            title: "档位不可用",
            text: "读不到这个会话的沙箱档位，稍后再试。",
            kind: "error",
            durationMs: 2800,
        });
        return;
    }
    if (!ceoSandboxJailVisible()) return;
    const entering = !ceoSandboxTierCache.runsInJail;
    openConfirm({
        title: entering ? "进入沙箱模式？" : "退出沙箱？",
        text: entering
            ? ceoSandboxEnterJailText()
            : "退出后回到受限模式：数据面回到宿主执行，只保留工具白名单与 exec 守卫；沙箱卷里的文件不再参与本会话。",
        confirmLabel: entering ? "进入沙箱模式" : "退出沙箱",
        input: { label: "项目解锁口令", type: "password", placeholder: "仅本次切换使用", required: true },
        textFull: true,
        inputPlain: true,
        onConfirm: async ({ value }) => {
            const password = String(value || "").trim();
            if (!password) throw new Error("请输入项目解锁口令。");
            const button = U.ceoRiskSandboxJailButton;
            if (button) button.disabled = true;
            try {
                const item = entering
                    ? await patchCeoSandboxEnterJail(sessionId, password)
                    : await patchCeoSandboxBody(sessionId, { sandbox: false, unlock_password: password });
                applyCeoSandboxMode(item, sessionId);
                if (entering && item && item.sandbox_failed) {
                    showToast({
                        title: "已记录，沙箱暂不可用",
                        text: "jail 后端还没接进执行道，本会话继续按受限模式运行。",
                        kind: "warn",
                        durationMs: 3200,
                    });
                    return;
                }
                showToast({
                    title: entering ? "已进入沙箱模式" : "已退出沙箱",
                    text: "下一回合生效。",
                    kind: "success",
                    durationMs: 2200,
                });
            } catch (error) {
                throw new Error(ceoSandboxModeErrorText(error.detail || error.message));
            } finally {
                if (button) button.disabled = false;
            }
        },
    });
}

async function toggleCeoRiskSandboxMode() {
    const sessionId = String(typeof activeSessionId === "function" ? activeSessionId() : "").trim();
    if (!sessionId) {
        showToast({ title: "先选择会话", text: "沙箱模式按会话生效。", kind: "warn", durationMs: 2400 });
        return;
    }
    if (ceoSandboxTierCache.sessionId !== sessionId || ceoSandboxTierCache.restricted === null) {
        await refreshCeoRiskSandboxHint();
    }
    if (ceoSandboxTierCache.sessionId !== sessionId || ceoSandboxTierCache.restricted === null) {
        showToast({
            title: "档位不可用",
            text: "读不到这个会话的沙箱档位，稍后再试。",
            kind: "error",
            durationMs: 2800,
        });
        return;
    }
    const targetRestricted = !ceoSandboxTierCache.restricted;
    const labels = ceoSandboxConfirmLabels(targetRestricted);
    openConfirm({
        title: labels.title,
        text: ceoSandboxImpactText(targetRestricted),
        confirmLabel: labels.confirm,
        input: { label: "项目解锁口令", type: "password", placeholder: "仅本次切换使用", required: true },
        textFull: true,
        inputPlain: true,
        onConfirm: async ({ value }) => {
            const password = String(value || "").trim();
            if (!password) throw new Error("请输入项目解锁口令。");
            const button = U.ceoRiskSandboxButton;
            if (button) button.disabled = true;
            try {
                const item = await patchCeoSandboxMode(sessionId, targetRestricted, password);
                applyCeoSandboxMode(item, sessionId);
                showToast({
                    title: labels.done,
                    text: "下一回合生效。",
                    kind: "success",
                    durationMs: 2200,
                });
            } catch (error) {
                throw new Error(ceoSandboxModeErrorText(error.detail || error.message));
            } finally {
                if (button) button.disabled = false;
            }
        },
    });
}

function execWhitelistToolRows(tools, selectedIds) {
    const list = Array.isArray(tools) ? tools : [];
    const selected = new Set(normalizeGovernanceToolIds(selectedIds));
    return list.map((tool) => {
        const toolId = String(tool?.tool_id || "").trim();
        if (!toolId) return "";
        const risk = String(tool?.risk_level || "medium").trim().toLowerCase();
        return `
            <label class="ceo-risk-whitelist-item">
                <input type="checkbox" class="ui-checkbox-input ceo-risk-tool-input" data-tool-id="${esc(toolId)}"
                    ${selected.has(toolId) ? "checked" : ""}>
                <span class="ui-checkbox-box" aria-hidden="true"></span>
                <span class="ceo-risk-tool-name">${esc(tool?.display_name || toolId)}</span>
                <span class="meta-tag risk-${esc(risk)}">${esc(displayRiskLabel(risk))}</span>
            </label>
        `;
    }).join("");
}

async function openCeoReviewWhitelistDialog() {
    ensureCeoGovernanceState();
    const state = governanceModeState();
    const dialog = U.ceoRiskWhitelistDialog;
    const backdrop = U.ceoRiskWhitelistBackdrop;
    if (!dialog || !backdrop) return;
    closeCeoRiskPanel();
    if (!state.loaded) await loadToolGovernanceMode({ quiet: false });
    state.whitelistDraft = normalizeGovernanceToolIds(state.whitelistTools);
    backdrop.hidden = false;
    backdrop.classList.add("is-open");
    if (U.ceoRiskWhitelistList) {
        U.ceoRiskWhitelistList.innerHTML = '<div class="empty-state">加载 Tool 列表…</div>';
    }
    try {
        const tools = await ApiClient.getTools(0, 300);
        state.whitelistToolsCatalog = Array.isArray(tools) ? tools : [];
        renderCeoReviewWhitelistList();
    } catch (error) {
        if (U.ceoRiskWhitelistList) {
            U.ceoRiskWhitelistList.innerHTML =
                `<div class="empty-state error">加载失败：${esc(error?.message || "未知错误")}</div>`;
        }
    }
    window.requestAnimationFrame(() => U.ceoRiskWhitelistCloseBtn?.focus?.());
}

function renderCeoReviewWhitelistList() {
    ensureCeoGovernanceState();
    const state = governanceModeState();
    const host = U.ceoRiskWhitelistList;
    if (!host) return;
    const catalog = Array.isArray(state.whitelistToolsCatalog) ? state.whitelistToolsCatalog : [];
    if (!catalog.length) {
        host.innerHTML = '<div class="empty-state">没有可选的 Tool。</div>';
        return;
    }
    host.innerHTML = execWhitelistToolRows(catalog, state.whitelistDraft);
}

function closeCeoReviewWhitelistDialog() {
    const backdrop = U.ceoRiskWhitelistBackdrop;
    if (!backdrop) return;
    backdrop.hidden = true;
    backdrop.classList.remove("is-open");
}

function readCheckedWhitelistToolIds() {
    const host = U.ceoRiskWhitelistList;
    if (!host?.querySelectorAll) return [];
    const inputs = Array.from(host.querySelectorAll(".ceo-risk-tool-input"));
    return normalizeGovernanceToolIds(
        inputs.filter((input) => input.checked).map((input) => input.getAttribute?.("data-tool-id") || ""),
    );
}

async function saveCeoReviewWhitelist() {
    const saved = await saveToolGovernanceMode({ whitelistTools: readCheckedWhitelistToolIds() });
    if (!saved) return;
    closeCeoReviewWhitelistDialog();
    showToast({
        title: "白名单已保存",
        text: `条件放行下 ${governanceModeState().whitelistTools.length} 项 Tool 免审。`,
        kind: "success",
        durationMs: 2400,
    });
}

function ceoRiskToolsState() {
    return governanceModeState();
}

// 合成常驻工具（`mention_member` / `schedule_wake` 等）没有 `resource.yaml`，注册表目录里
// 没有它们；保存只读已渲染的复选框，少画一行就等于用户把它取消勾选。补行来源是服务端给的
// 默认集合与当前生效集合，前端不维护硬编码名字；固定项由服务端恒并回，不补可操作行。
function ceoRiskToolsCatalogWithDefaults(registryTools, item) {
    const all = Array.isArray(registryTools) ? registryTools : [];
    const byId = new Map();
    for (const tool of all) {
        const toolId = String(tool?.tool_id || "").trim();
        if (toolId && !byId.has(toolId)) byId.set(toolId, tool);
    }
    const catalog = all.filter((tool) => tool?.agent_visible !== false);
    const seen = new Set(catalog.map((tool) => String(tool?.tool_id || "").trim()).filter(Boolean));
    const fixed = new Set(Array.isArray(item?.fixed_tools) ? item.fixed_tools : []);
    const metadata = item?.tool_metadata && typeof item.tool_metadata === "object" ? item.tool_metadata : {};
    const wanted = [
        ...(Array.isArray(item?.default_allowed_tools) ? item.default_allowed_tools : []),
        ...(Array.isArray(item?.allowed_tools) ? item.allowed_tools : []),
    ];
    for (const rawName of wanted) {
        const name = String(rawName || "").trim();
        if (!name || seen.has(name) || fixed.has(name)) continue;
        const meta = metadata[name] && typeof metadata[name] === "object" ? metadata[name] : {};
        const record = byId.get(name) || {};
        catalog.push({
            tool_id: name,
            display_name: String(meta.display_name || record.display_name || name),
            risk_level: String(meta.risk_level || record.risk_level || "medium"),
            agent_visible: true,
        });
        seen.add(name);
    }
    return catalog;
}

function renderCeoRiskToolsList() {
    const state = ceoRiskToolsState();
    const host = U.ceoRiskToolsList;
    if (!host) return;
    const context = state.toolsContext || {};
    const catalog = Array.isArray(state.toolsCatalog) ? state.toolsCatalog : [];
    const fixed = new Set(Array.isArray(context.fixed_tools) ? context.fixed_tools : []);
    const warnings = context.tool_warnings && typeof context.tool_warnings === "object" ? context.tool_warnings : {};
    const selected = new Set(Array.isArray(state.toolsDraft) ? state.toolsDraft : []);
    const hardDenied = context.hard_denied_tools && typeof context.hard_denied_tools === "object" ? context.hard_denied_tools : {};
    const hardDeniedNames = new Set(Array.isArray(hardDenied.names) ? hardDenied.names : []);
    const hardDeniedPrefixes = (Array.isArray(hardDenied.prefixes) ? hardDenied.prefixes : [])
        .map((prefix) => String(prefix || ""))
        .filter(Boolean);
    const hardDeniedReason = String(hardDenied.reason || "");
    const isHardDenied = (toolId) => (
        hardDeniedNames.has(toolId) || hardDeniedPrefixes.some((prefix) => toolId.startsWith(prefix))
    );
    if (!catalog.length) {
        host.innerHTML = '<div class="empty-state">没有可选的 Tool。</div>';
        return;
    }
    host.innerHTML = catalog.map((tool) => {
        const toolId = String(tool?.tool_id || "").trim();
        if (!toolId) return "";
        const isFixed = fixed.has(toolId);
        const isBlocked = isHardDenied(toolId);
        const risk = String(tool?.risk_level || "medium").trim().toLowerCase();
        const warning = String(warnings[toolId] || (isBlocked ? hardDeniedReason : "") || "").trim();
        const checked = isFixed || selected.has(toolId);
        const disabled = isFixed || isBlocked;
        return `
            <label class="ceo-risk-whitelist-item">
                <input type="checkbox" class="ui-checkbox-input ceo-risk-tool-input" data-tool-id="${esc(toolId)}"
                    ${checked ? "checked" : ""} ${disabled ? "disabled" : ""}>
                <span class="ui-checkbox-box" aria-hidden="true"></span>
                <span class="ceo-risk-tool-name">${esc(tool?.display_name || toolId)}${isFixed ? "（固定）" : ""}${isBlocked ? "（受限档不可用）" : ""}</span>
                <span class="meta-tag risk-${esc(risk)}">${esc(displayRiskLabel(risk))}</span>
                ${warning ? `<span class="ceo-risk-tool-warning">${esc(warning)}</span>` : ""}
            </label>
        `;
    }).join("");
}

async function openCeoRiskToolsDialog() {
    ensureCeoGovernanceState();
    const sessionId = String(typeof activeSessionId === "function" ? activeSessionId() : "").trim();
    if (!sessionId) {
        showToast({ title: "先选择会话", text: "工具列表按会话生效。", kind: "warn", durationMs: 2400 });
        return;
    }
    closeCeoRiskPanel();
    const state = ceoRiskToolsState();
    try {
        const response = await fetch(`/api/ceo/sessions/${encodeURIComponent(sessionId)}/sandbox/tools`, {
            credentials: "same-origin",
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
            throw new Error(String(payload?.detail || response.status));
        }
        const item = payload.item || {};
        if (!item.applicable) {
            showToast({ title: "当前不是受限模式", text: "先开启受限模式再调整允许使用的工具。", kind: "warn", durationMs: 2600 });
            return;
        }
        const tools = await ApiClient.getTools(0, 300);
        state.toolsContext = item;
        state.toolsDraft = Array.isArray(item.allowed_tools) ? item.allowed_tools.slice() : [];
        // 目录 = 注册表里模型可见的工具 + 默认集合/当前生效集合里缺行的合成工具；
        // 只列模型可见的工具（memory_runtime 这类设置锚点 agent_visible=false 不画）。
        state.toolsCatalog = ceoRiskToolsCatalogWithDefaults(tools, item);
        state.toolsOpen = true;
        if (U.ceoRiskToolsList) U.ceoRiskToolsList.innerHTML = '<div class="empty-state">加载 Tool 列表…</div>';
        if (U.ceoRiskToolsBackdrop) {
            U.ceoRiskToolsBackdrop.hidden = false;
            U.ceoRiskToolsBackdrop.classList.add("is-open");
        }
        if (U.ceoRiskToolsPassword) U.ceoRiskToolsPassword.value = "";
        renderCeoRiskToolsList();
        window.requestAnimationFrame(() => U.ceoRiskToolsCloseBtn?.focus?.());
    } catch (error) {
        showToast({
            title: "加载工具列表失败",
            text: error?.message || "无法读取当前会话的工具列表。",
            kind: "error",
            durationMs: 2800,
        });
    }
}

function closeCeoRiskToolsDialog() {
    const backdrop = U.ceoRiskToolsBackdrop;
    if (!backdrop) return;
    backdrop.hidden = true;
    backdrop.classList.remove("is-open");
    const state = ceoRiskToolsState();
    state.toolsOpen = false;
    if (U.ceoRiskToolsPassword) U.ceoRiskToolsPassword.value = "";
}

function resetCeoRiskToolsDraft() {
    const state = ceoRiskToolsState();
    const context = state.toolsContext || {};
    state.toolsDraft = Array.isArray(context.default_allowed_tools) ? context.default_allowed_tools.slice() : [];
    renderCeoRiskToolsList();
}

function readCheckedRiskToolIds() {
    const host = U.ceoRiskToolsList;
    if (!host?.querySelectorAll) return [];
    const inputs = Array.from(host.querySelectorAll(".ceo-risk-tool-input"));
    return inputs.filter((input) => input.checked).map((input) => input.getAttribute?.("data-tool-id") || "").filter(Boolean);
}

async function saveCeoRiskTools() {
    const state = ceoRiskToolsState();
    if (state.toolsSaving) return;
    const sessionId = String(typeof activeSessionId === "function" ? activeSessionId() : "").trim();
    const password = String(U.ceoRiskToolsPassword?.value || "").trim();
    if (!sessionId) return;
    if (!password) {
        showToast({ title: "需要项目解锁口令", text: "保存工具列表前请输入项目解锁口令。", kind: "warn", durationMs: 2400 });
        return;
    }
    state.toolsSaving = true;
    if (U.ceoRiskToolsSaveBtn) U.ceoRiskToolsSaveBtn.disabled = true;
    try {
        const response = await fetch(`/api/ceo/sessions/${encodeURIComponent(sessionId)}/sandbox/tools`, {
            method: "PATCH",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ allowed_tools: readCheckedRiskToolIds(), unlock_password: password }),
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
            const detail = String(payload?.detail || response.status);
            throw new Error(ceoSandboxModeErrorText(detail));
        }
        const item = payload.item || {};
        ceoSandboxTierCache = ceoSandboxCacheFromItem(item, sessionId, Date.now());
        renderCeoRiskSandboxState();
        closeCeoRiskToolsDialog();
        showToast({ title: "工具列表已保存", text: "下一回合生效。", kind: "success", durationMs: 2200 });
    } catch (error) {
        showToast({
            title: "保存失败",
            text: error?.message || "无法保存工具列表。",
            kind: "error",
            durationMs: 2800,
        });
    } finally {
        state.toolsSaving = false;
        if (U.ceoRiskToolsSaveBtn) U.ceoRiskToolsSaveBtn.disabled = false;
    }
}

function setApprovalDecision(toolCallId, decision) {
    const flow = approvalFlowState();
    const key = String(toolCallId || "").trim();
    if (!key || !flow.decisions || typeof flow.decisions !== "object") return;
    const current = approvalDecisionFor(key, flow);
    flow.decisions[key] = {
        decision: normalizeApprovalDecision(decision),
        note: String(current?.note || "").trim(),
    };
    persistApprovalDraft(flow);
    renderCeoApprovalFlow();
}

function setApprovalDecisionNote(toolCallId, note = "") {
    const flow = approvalFlowState();
    const key = String(toolCallId || "").trim();
    if (!key || !flow.decisions || typeof flow.decisions !== "object") return;
    const current = approvalDecisionFor(key, flow);
    flow.decisions[key] = {
        decision: normalizeApprovalDecision(current?.decision || ""),
        note: String(note || "").trim(),
    };
    persistApprovalDraft(flow);
}

function openCeoApprovalArgsModal(toolCallId = "") {
    const flow = approvalFlowState();
    flow.argsItemId = String(toolCallId || "").trim();
    renderCeoApprovalArgsModal();
}

function closeCeoApprovalArgsModal() {
    const flow = approvalFlowState();
    flow.argsItemId = "";
    renderCeoApprovalArgsModal();
}

function renderCeoApprovalArgsModal() {
    ensureCeoGovernanceState();
    const flow = approvalFlowState();
    const currentItem = (Array.isArray(flow.reviewItems) ? flow.reviewItems : [])
        .find((item) => String(item.tool_call_id || "").trim() === String(flow.argsItemId || "").trim()) || null;
    if (U.ceoApprovalArgsTitle) {
        U.ceoApprovalArgsTitle.textContent = currentItem ? `${currentItem.name} 工具入参` : "工具入参";
    }
    if (U.ceoApprovalArgsSubtitle) {
        U.ceoApprovalArgsSubtitle.textContent = currentItem
            ? `tool_call_id: ${currentItem.tool_call_id}`
            : "完整参数仅供审批查看，不会在这里修改。";
    }
    if (U.ceoApprovalArgsBody) {
        U.ceoApprovalArgsBody.textContent = currentItem ? approvalArgsFullText(currentItem.arguments) : "";
    }
    setDrawerOpen(U.ceoApprovalArgsBackdrop, U.ceoApprovalArgsDrawer, !!currentItem);
}

function setCeoApprovalViewportSuppressed(suppressed) {
    ensureCeoGovernanceState();
    const next = !!suppressed;
    if (S.ceoApprovalViewportSuppressed === next) return;
    S.ceoApprovalViewportSuppressed = next;
    renderCeoApprovalFlow();
}

function renderCeoApprovalFlow() {
    ensureCeoGovernanceState();
    const viewport = U.ceoApprovalViewport;
    if (!viewport) return;
    const flow = approvalFlowState();
    const shouldShow = hasActiveCeoApprovalBlockingState(activeSessionId())
        && !S.ceoApprovalViewportSuppressed;
    viewport.hidden = !shouldShow;
    if (!shouldShow) {
        viewport.replaceChildren();
        renderCeoApprovalArgsModal();
        return;
    }
    if (flow.submitting) {
        viewport.innerHTML = `
            <div class="ceo-approval-toast is-submitting">
                <div class="ceo-approval-title">审批结果等待处理中</div>
            </div>
        `;
        return;
    }
    const item = activeApprovalItem(flow);
    if (!item) {
        viewport.replaceChildren();
        return;
    }
    const currentIndex = Math.min((flow.reviewItems?.length || 1) - 1, Math.max(0, Number(flow.currentIndex) || 0));
    const total = flow.reviewItems.length || 1;
    const selectedCount = countApprovalSelections(flow);
    const decision = approvalDecisionFor(item.tool_call_id, flow);
    const canProceed = !!normalizeApprovalDecision(decision.decision);
    const isLast = currentIndex >= total - 1;
    const riskLabel = typeof displayRiskLabel === "function"
        ? displayRiskLabel(item.risk_level)
        : item.risk_level;
    const previewText = item.args_preview || "{}";
    viewport.innerHTML = `
        <div class="ceo-approval-toast">
            <div class="ceo-approval-head">
                <button type="button" class="icon-btn ceo-approval-nav" data-approval-back aria-label="回退到上一项" ${currentIndex <= 0 ? "disabled" : ""}>
                    <i data-lucide="arrow-left"></i>
                </button>
                <div class="ceo-approval-copy">
                    <div class="ceo-approval-kicker">监管模式</div>
                    <div class="ceo-approval-title">请求调用工具 ${esc(item.name)}</div>
                    <div class="ceo-approval-subtitle">第 ${currentIndex + 1} / ${total} 项 · 批次 ${esc(flow.batchId || "-")}</div>
                </div>
                <span class="risk-pill ceo-approval-risk-pill risk-${esc(item.risk_level)}">
                    <i data-lucide="${approvalRiskIcon(item.risk_level)}"></i>
                    <span>${esc(riskLabel)}</span>
                </span>
            </div>
            <div class="ceo-approval-body">
                <button type="button" class="ceo-approval-args-preview" data-approval-open-args="${esc(item.tool_call_id)}">
                    <span class="ceo-approval-args-preview-label">入参预览</span>
                    <span class="ceo-approval-args-preview-text">${esc(previewText)}</span>
                </button>
                <div class="ceo-approval-choice-list">
                    <button type="button" class="ceo-approval-choice ${decision.decision === "approve" ? "is-selected" : ""}" data-approval-decision="approve" data-tool-call-id="${esc(item.tool_call_id)}">
                        <span class="ceo-approval-choice-main">
                            <i data-lucide="check-circle-2"></i>
                            <span>同意</span>
                        </span>
                    </button>
                    <div class="ceo-approval-choice-note-wrap">
                        <button type="button" class="ceo-approval-choice is-reject ${decision.decision === "reject" ? "is-selected" : ""}" data-approval-decision="reject" data-tool-call-id="${esc(item.tool_call_id)}">
                            <span class="ceo-approval-choice-main">
                                <i data-lucide="ban"></i>
                                <span>拒绝</span>
                            </span>
                        </button>
                        <textarea
                            class="ceo-approval-choice-note"
                            data-approval-note="${esc(item.tool_call_id)}"
                            placeholder="补充信息（可选）"
                            rows="2"
                            ${decision.decision === "reject" ? "" : "hidden"}
                        >${esc(decision.note || "")}</textarea>
                    </div>
                </div>
            </div>
            <div class="ceo-approval-footer">
                <div class="ceo-approval-progress">已选择 ${selectedCount} / ${total}</div>
                <div class="ceo-approval-actions">
                    <button type="button" class="toolbar-btn ${isLast ? "success ceo-approval-submit" : "ghost"}" data-approval-next ${canProceed ? "" : "disabled"}>
                        ${isLast ? "提交" : "下一项"}
                    </button>
                </div>
            </div>
        </div>
    `;
    icons();
}

async function submitCeoApprovalFlow() {
    const flow = approvalFlowState();
    const sessionId = String(flow.sessionId || activeSessionId() || "").trim();
    if (!flow.active || !sessionId || !Array.isArray(flow.reviewItems) || !flow.reviewItems.length) return;
    const openState = Number(window.WebSocket?.OPEN ?? 1);
    if (!S.ceoWs || S.ceoWs.readyState !== openState) {
        showToast({
            title: "连接未就绪",
            text: "审批结果暂时无法提交，请等待连接恢复后重试。",
            kind: "error",
            durationMs: 2800,
        });
        initCeoWs();
        return;
    }
    const decisions = flow.reviewItems.map((item) => {
        const current = approvalDecisionFor(item.tool_call_id, flow);
        const decision = normalizeApprovalDecision(current.decision || "");
        const payload = {
            tool_call_id: item.tool_call_id,
            decision,
        };
        const note = String(current.note || "").trim();
        if (decision === "reject" && note) payload.note = note;
        return payload;
    });
    if (decisions.some((item) => !item.decision)) {
        showToast({
            title: "审批未完成",
            text: "请先为当前批次中的每个工具调用选择同意或拒绝。",
            kind: "warn",
            durationMs: 2400,
        });
        return;
    }
    try {
        S.ceoWs.send(JSON.stringify({
            type: "client.resume_interrupt",
            session_id: sessionId,
            resume: {
                type: "submit_batch_review",
                batch_id: flow.batchId,
                decisions,
            },
        }));
        rebindActiveApprovalTurnToUserLane();
        clearApprovalInterruptsFromSnapshotCache(sessionId);
        clearApprovalDraft(sessionId, flow.batchId);
        flow.submitting = true;
        renderCeoApprovalFlow();
    } catch (error) {
        showToast({
            title: "审批提交失败",
            text: error?.message || "无法提交当前审批结果。",
            kind: "error",
            durationMs: 2800,
        });
    }
}

function bindCeoRiskUi() {
    ensureCeoGovernanceState();
    if (U.ceoRiskButton && !U.ceoRiskButton.dataset.bound) {
        U.ceoRiskButton.dataset.bound = "true";
        U.ceoRiskButton.addEventListener("click", (event) => {
            event.stopPropagation?.();
            toggleCeoRiskPanel();
        });
    }
    if (U.ceoRiskPanel && !U.ceoRiskPanel.dataset.bound) {
        U.ceoRiskPanel.dataset.bound = "true";
        U.ceoRiskPanel.addEventListener("click", (event) => {
            // 面板内的点击不该被"点外面就关"那条收掉。
            event.stopPropagation?.();
            const target = event.target instanceof Element ? event.target : null;
            if (!target) return;
            if (target.closest("#ceo-risk-approval-btn")) toggleCeoRiskModeDraft();
            else if (target.closest("#ceo-risk-mode-save-btn")) void saveCeoRiskModeDraft();
            else if (target.closest("#ceo-risk-whitelist-btn")) void openCeoReviewWhitelistDialog();
            else if (target.closest("#ceo-risk-tools-btn")) void openCeoRiskToolsDialog();
            else if (target.closest("#ceo-risk-sandbox-btn")) void toggleCeoRiskSandboxMode();
            else if (target.closest("#ceo-risk-sandbox-jail-btn")) void toggleCeoRiskSandboxJail();
            else if (target.closest("#ceo-risk-exec-settings-btn")) {
                closeCeoRiskPanel();
                openExecToolSettings();
            }
        });
    }
    if (U.ceoRiskWhitelistDialog && !U.ceoRiskWhitelistDialog.dataset.bound) {
        U.ceoRiskWhitelistDialog.dataset.bound = "true";
        U.ceoRiskWhitelistDialog.addEventListener("click", (event) => {
            const target = event.target instanceof Element ? event.target : null;
            if (!target) return;
            if (target.closest("[data-modal-close]")) closeCeoReviewWhitelistDialog();
            else if (target.closest("#ceo-risk-whitelist-save-btn")) void saveCeoReviewWhitelist();
        });
    }
    if (U.ceoRiskWhitelistBackdrop && !U.ceoRiskWhitelistBackdrop.dataset.bound) {
        U.ceoRiskWhitelistBackdrop.dataset.bound = "true";
        U.ceoRiskWhitelistBackdrop.addEventListener("click", (event) => {
            if (event.target === U.ceoRiskWhitelistBackdrop) closeCeoReviewWhitelistDialog();
        });
    }
    if (U.ceoRiskToolsDialog && !U.ceoRiskToolsDialog.dataset.bound) {
        U.ceoRiskToolsDialog.dataset.bound = "true";
        U.ceoRiskToolsDialog.addEventListener("click", (event) => {
            const target = event.target instanceof Element ? event.target : null;
            if (!target) return;
            if (target.closest("[data-modal-close]")) closeCeoRiskToolsDialog();
            else if (target.closest("#ceo-risk-tools-save-btn")) void saveCeoRiskTools();
            else if (target.closest("#ceo-risk-tools-reset-btn")) resetCeoRiskToolsDraft();
        });
    }
    if (U.ceoRiskToolsBackdrop && !U.ceoRiskToolsBackdrop.dataset.bound) {
        U.ceoRiskToolsBackdrop.dataset.bound = "true";
        U.ceoRiskToolsBackdrop.addEventListener("click", (event) => {
            if (event.target === U.ceoRiskToolsBackdrop) closeCeoRiskToolsDialog();
        });
    }
    if (!U.ceoRiskOutsideBound) {
        U.ceoRiskOutsideBound = true;
        document.addEventListener("click", (event) => {
            // 行内编辑框里的点击（含临时挪进来的面板）不该被“点外面就关”收掉。
            if (event?.target instanceof Element && event.target.closest(".ceo-inline-edit")) return;
            closeCeoRiskPanel();
        });
    }
}

function bindCeoApprovalUi() {
    ensureCeoGovernanceState();
    if (U.ceoApprovalViewport && !U.ceoApprovalViewport.dataset.bound) {
        U.ceoApprovalViewport.dataset.bound = "true";
        U.ceoApprovalViewport.addEventListener("click", (event) => {
            const target = event.target instanceof Element ? event.target : null;
            if (!target) return;
            const backButton = target.closest("[data-approval-back]");
            if (backButton) {
                const flow = approvalFlowState();
                flow.currentIndex = Math.max(0, (Number(flow.currentIndex) || 0) - 1);
                persistApprovalDraft(flow);
                renderCeoApprovalFlow();
                return;
            }
            const argsTrigger = target.closest("[data-approval-open-args]");
            if (argsTrigger) {
                openCeoApprovalArgsModal(argsTrigger.getAttribute("data-approval-open-args") || "");
                return;
            }
            const decisionButton = target.closest("[data-approval-decision]");
            if (decisionButton) {
                const toolCallId = decisionButton.getAttribute("data-tool-call-id") || "";
                const nextDecision = decisionButton.getAttribute("data-approval-decision") || "";
                setApprovalDecision(
                    toolCallId,
                    nextDecision,
                );
                if (nextDecision === "reject") {
                    window.requestAnimationFrame(() => {
                        const escapedToolCallId = window.CSS?.escape
                            ? window.CSS.escape(toolCallId)
                            : toolCallId.replace(/["\\]/g, "\\$&");
                        const noteField = U.ceoApprovalViewport?.querySelector(`[data-approval-note="${escapedToolCallId}"]`);
                        noteField?.focus?.();
                    });
                }
                return;
            }
            const nextButton = target.closest("[data-approval-next]");
            if (nextButton) {
                const flow = approvalFlowState();
                const isLast = (Number(flow.currentIndex) || 0) >= ((flow.reviewItems?.length || 1) - 1);
                if (isLast) void submitCeoApprovalFlow();
                else {
                    flow.currentIndex = Math.min((flow.reviewItems?.length || 1) - 1, (Number(flow.currentIndex) || 0) + 1);
                    persistApprovalDraft(flow);
                    renderCeoApprovalFlow();
                }
            }
        });
        U.ceoApprovalViewport.addEventListener("input", (event) => {
            const target = event.target instanceof HTMLTextAreaElement ? event.target : null;
            if (!target || !target.matches("[data-approval-note]")) return;
            setApprovalDecisionNote(target.getAttribute("data-approval-note") || "", target.value || "");
        });
    }
    if (U.ceoApprovalArgsBackdrop && !U.ceoApprovalArgsBackdrop.dataset.bound) {
        U.ceoApprovalArgsBackdrop.dataset.bound = "true";
        U.ceoApprovalArgsBackdrop.addEventListener("click", (event) => {
            if (event.target === U.ceoApprovalArgsBackdrop) closeCeoApprovalArgsModal();
        });
    }
    if (U.ceoApprovalArgsClose && !U.ceoApprovalArgsClose.dataset.bound) {
        U.ceoApprovalArgsClose.dataset.bound = "true";
        U.ceoApprovalArgsClose.addEventListener("click", () => closeCeoApprovalArgsModal());
    }
}

const EXEC_WHITELIST_POLL_INTERVAL_MS = 10000;
const EXEC_APPROVAL_REFRESH_INTERVAL_MS = 5000;
const EXEC_WHITELIST_MAX_PENDING_LIMIT = 50;
const EXEC_WHITELIST_SCOPE_LABELS = { all: "全部角色", ceo: "仅CEO会话", tasks: "仅任务节点" };
const EXEC_WHITELIST_DECISIONS = ["approve_once", "approve_whitelist", "deny"];

function ensureExecWhitelistState() {
    if (!S.execWhitelist || typeof S.execWhitelist !== "object") {
        S.execWhitelist = {
            loading: false,
            deciding: false,
            opened: false,
            approvalWaitSeconds: 120,
            pendingCount: 0,
            pollIntervalId: null,
            refreshIntervalId: null,
        };
    }
    return S.execWhitelist;
}

function execWhitelistScopeLabel(scope = "") {
    const key = String(scope || "").trim().toLowerCase();
    return EXEC_WHITELIST_SCOPE_LABELS[key] || EXEC_WHITELIST_SCOPE_LABELS.all;
}

function renderExecWhitelistBadge(count = 0) {
    ensureExecWhitelistState();
    const pending = Math.max(0, Number(count) || 0);
    S.execWhitelist.pendingCount = pending;
    // 入口在 exec 详情抽屉里，每次重绘都会换成一个新节点，按 id 现取而不是缓存。
    const badge = document.getElementById("exec-whitelist-badge");
    if (!badge) return;
    badge.textContent = pending > 99 ? "99+" : String(pending);
    badge.hidden = pending <= 0;
}

async function loadExecPendingCount({ quiet = true } = {}) {
    ensureExecWhitelistState();
    if (typeof ApiClient?.listExecApprovals !== "function") return;
    try {
        const data = await ApiClient.listExecApprovals({ status: "pending", limit: EXEC_WHITELIST_MAX_PENDING_LIMIT });
        renderExecWhitelistBadge(Array.isArray(data.items) ? data.items.length : 0);
    } catch (error) {
        if (!quiet) {
            showToast({
                title: "待审批数量获取失败",
                text: error?.message || "无法读取待审批数量。",
                kind: "error",
                durationMs: 2600,
            });
        }
    }
}

function stopExecPendingPolling() {
    const state = ensureExecWhitelistState();
    if (state.pollIntervalId) {
        window.clearInterval(state.pollIntervalId);
        state.pollIntervalId = null;
    }
}

function startExecPendingPolling() {
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    if (state.pollIntervalId) return;
    if (typeof window.setInterval !== "function") return;
    void loadExecPendingCount({ quiet: true });
    state.pollIntervalId = window.setInterval(() => {
        void loadExecPendingCount({ quiet: true });
    }, EXEC_WHITELIST_POLL_INTERVAL_MS);
}

function syncExecWhitelistPolling() {
    if (S.view === "tools") startExecPendingPolling();
    else stopExecPendingPolling();
}

function renderExecApprovalWaitValue() {
    const state = ensureExecWhitelistState();
    const input = U.execApprovalWaitInput;
    if (!input) return;
    const clamped = Math.max(5, Math.min(3600, Math.round(Number(state.approvalWaitSeconds) || 120)));
    state.approvalWaitSeconds = clamped;
    input.value = String(clamped);
}

function renderExecWhitelistEmptyLists() {
    if (U.execApprovalList) U.execApprovalList.replaceChildren();
    if (U.execWhitelistList) U.execWhitelistList.replaceChildren();
}

function renderExecApprovalList(items) {
    const host = U.execApprovalList;
    if (!host) return;
    const list = Array.isArray(items) ? items : [];
    if (!list.length) {
        host.innerHTML = '<div class="empty-state">当前没有待审批的 exec 命令。</div>';
        return;
    }
    host.innerHTML = list.map((item, index) => {
        const source = item && typeof item === "object" ? item : {};
        const approvalId = String(source.approval_id || `pending-${index + 1}`).trim();
        const commandText = String(source.command_text || "").trim() || "-";
        const actorRole = String(source.actor_role || "").trim() || "-";
        const lane = String(source.lane || "").trim() || "-";
        const contextId = String(source.context_id || "").trim() || "-";
        const guardReason = String(source.guard_reason || "").trim() || "-";
        const createdAt = String(source.created_at || "").trim() || "-";
        return `
            <div class="exec-approval-item" data-approval-id="${esc(approvalId)}">
                <div class="exec-approval-main">
                    <div class="code-block exec-approval-command">${esc(commandText)}</div>
                    <div class="resource-list-meta">
                        <span class="meta-tag" title="发起角色">${esc(actorRole)}</span>
                        <span class="meta-tag" title="通道">${esc(lane)}</span>
                        <span class="meta-tag" title="上下文">${esc(contextId)}</span>
                        <span class="meta-tag" title="创建时间">${esc(createdAt)}</span>
                    </div>
                    <p class="exec-approval-reason">触发原因：${esc(guardReason)}</p>
                </div>
                <div class="exec-approval-actions">
                    <button type="button" class="toolbar-btn success small" data-exec-approval-decision="approve_once">放行一次</button>
                    <span class="exec-approval-whitelist-group">
                        <select class="resource-select exec-approval-scope-select" aria-label="加白名单适用范围">
                            <option value="all">全部角色</option>
                            <option value="ceo">仅CEO会话</option>
                            <option value="tasks">仅任务节点</option>
                        </select>
                        <button type="button" class="toolbar-btn ghost small" data-exec-approval-decision="approve_whitelist">放行并加白名单</button>
                    </span>
                    <button type="button" class="toolbar-btn danger small" data-exec-approval-decision="deny">拒绝</button>
                </div>
            </div>
        `;
    }).join("");
}

function renderExecWhitelistList(items) {
    const host = U.execWhitelistList;
    if (!host) return;
    const list = Array.isArray(items) ? items : [];
    if (!list.length) {
        host.innerHTML = '<div class="empty-state">白名单为空，可以添加常用 exec 命令以直接放行。</div>';
        return;
    }
    host.innerHTML = list.map((item, index) => {
        const source = item && typeof item === "object" ? item : {};
        const pattern = String(source.pattern || "").trim();
        const scope = String(source.scope || "all").trim() || "all";
        const reason = String(source.reason || "").trim();
        const createdBy = String(source.created_by || "").trim();
        const createdAt = String(source.created_at || "").trim();
        const sourceCommand = String(source.source_command || "").trim();
        const metaParts = [
            `<span class="meta-tag">${esc(execWhitelistScopeLabel(scope))}</span>`,
            ...(reason ? [`<span class="meta-tag" title="${esc(reason)}">${esc(reason.length > 40 ? `${reason.slice(0, 37)}...` : reason)}</span>`] : []),
            ...(createdAt ? [`<span class="meta-tag" title="创建时间">${esc(createdAt)}</span>`] : []),
            ...(createdBy ? [`<span class="meta-tag" title="创建者">${esc(createdBy)}</span>`] : []),
        ];
        return `
            <div class="exec-whitelist-item">
                <div class="exec-whitelist-main">
                    <code class="exec-whitelist-pattern">${esc(pattern || `entry-${index + 1}`)}</code>
                    <div class="resource-list-meta">${metaParts.join("")}</div>
                    ${sourceCommand ? `<p class="exec-approval-reason">来源命令：${esc(sourceCommand)}</p>` : ""}
                </div>
                <button type="button" class="toolbar-btn danger small"
                    data-exec-whitelist-delete="${esc(pattern)}" data-exec-whitelist-delete-scope="${esc(scope)}">删除</button>
            </div>
        `;
    }).join("");
}

function renderExecWhitelistLoading() {
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    if (U.execApprovalRefreshBtn) {
        U.execApprovalRefreshBtn.textContent = state.loading ? "刷新中..." : "刷新";
        U.execApprovalRefreshBtn.disabled = state.loading;
    }
}

async function loadExecWhitelistData({ quiet = true } = {}) {
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    state.loading = true;
    renderExecWhitelistLoading();
    try {
        const whitelistData = await ApiClient.getExecCommandWhitelist();
        const approvalsData = await ApiClient.listExecApprovals({ status: "pending", limit: EXEC_WHITELIST_MAX_PENDING_LIMIT });
        state.approvalWaitSeconds = Math.max(5, Number(whitelistData?.approval_wait_seconds) || 120);
        renderExecWhitelistList(Array.isArray(whitelistData?.items) ? whitelistData.items : []);
        renderExecApprovalList(Array.isArray(approvalsData?.items) ? approvalsData.items : []);
        renderExecApprovalWaitValue();
        renderExecWhitelistBadge(Array.isArray(approvalsData?.items) ? approvalsData.items.length : 0);
    } catch (error) {
        renderExecWhitelistEmptyLists();
        if (U.execApprovalList) {
            U.execApprovalList.innerHTML = `<div class="empty-state error">加载失败：${esc(error?.message || "未知错误")}</div>`;
        }
        if (!quiet) {
            showToast({
                title: "白名单加载失败",
                text: error?.message || "无法读取白名单或待审批列表。",
                kind: "error",
                durationMs: 2800,
            });
        }
    } finally {
        state.loading = false;
        renderExecWhitelistLoading();
    }
}

function execWhitelistAddErrorText(error) {
    const code = String(error?.code || "").trim().toLowerCase();
    if (code) {
        switch (code) {
            case "pattern_too_broad":
                return "命令模式过宽：请使用更精确的模式（例如带完整子命令）。";
            case "pattern_already_exists":
                return "该命令模式已存在于白名单中。";
            case "scope_invalid":
                return "适用范围无效：请选择全部角色、仅CEO会话或仅任务节点。";
            case "pattern_required":
                return "请填写命令模式。";
            default:
                break;
        }
    }
    if (Number(error?.status) === 400) return "添加失败：请检查命令模式与适用范围。";
    return error?.message || "添加失败。";
}

async function addExecWhitelistEntryFromForm(event) {
    event?.preventDefault?.();
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    if (state.deciding) return;
    const pattern = String(U.execWhitelistPatternInput?.value || "").trim();
    const scope = String(U.execWhitelistScopeInput?.value || "all").trim() || "all";
    const reason = String(U.execWhitelistReasonInput?.value || "").trim();
    state.deciding = true;
    try {
        await ApiClient.addExecCommandWhitelistEntry({ pattern, scope, reason });
        if (U.execWhitelistPatternInput) U.execWhitelistPatternInput.value = "";
        if (U.execWhitelistReasonInput) U.execWhitelistReasonInput.value = "";
        await loadExecWhitelistData({ quiet: true });
    } catch (error) {
        showToast({
            title: "添加失败",
            text: execWhitelistAddErrorText(error),
            kind: "error",
            durationMs: 3200,
        });
    } finally {
        state.deciding = false;
    }
}

async function removeExecWhitelistEntry(pattern, scope = "all") {
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    if (state.deciding) return;
    state.deciding = true;
    try {
        const removed = await ApiClient.removeExecCommandWhitelistEntry({ pattern, scope });
        showToast({
            title: "白名单已更新",
            text: removed ? "已移除该命令模式。" : "该命令模式已不在白名单中。",
            kind: "success",
            durationMs: 2200,
        });
        await loadExecWhitelistData({ quiet: true });
    } catch (error) {
        showToast({
            title: "删除失败",
            text: error?.message || "无法移除该命令模式。",
            kind: "error",
            durationMs: 2800,
        });
    } finally {
        state.deciding = false;
    }
}

async function decideExecApproval(approvalId, decision, scope = "all") {
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    const normalizedDecision = EXEC_WHITELIST_DECISIONS.includes(String(decision || "").trim()) ? String(decision).trim() : "";
    if (!approvalId || !normalizedDecision || state.deciding) return;
    state.deciding = true;
    try {
        const payload = { decision: normalizedDecision };
        if (normalizedDecision === "approve_whitelist") payload.scope = String(scope || "all").trim() || "all";
        const item = await ApiClient.decideExecApproval(approvalId, payload);
        const status = String(item?.status || "").trim();
        const duplicate = status === "duplicate" || !!item?.duplicate;
        const title = duplicate ? "消息已处理" : "审批已处理";
        const text = status === "denied"
            ? "该命令已被拒绝。"
            : duplicate
                ? "该请求已被处理，请以最新列表为准。"
                : normalizedDecision === "deny"
                    ? "该命令已被拒绝。"
                    : "已放行该命令。";
        showToast({ title, text, kind: "success", durationMs: 2400 });
        await loadExecWhitelistData({ quiet: true });
        void loadExecPendingCount({ quiet: true });
    } catch (error) {
        showToast({
            title: "审批处理失败",
            text: error?.message || "无法处理该审批请求。",
            kind: "error",
            durationMs: 2800,
        });
    } finally {
        state.deciding = false;
    }
}

async function saveExecApprovalWaitFromForm(event) {
    event?.preventDefault?.();
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    if (state.deciding) return;
    const raw = String(U.execApprovalWaitInput?.value || "").trim();
    const seconds = Math.max(5, Math.min(3600, Math.round(Number(raw) || 120)));
    state.deciding = true;
    try {
        const saved = await ApiClient.updateExecApprovalWait(seconds);
        const next = Math.max(5, Math.min(3600, Math.round(Number(saved) || seconds)));
        state.approvalWaitSeconds = next;
        renderExecApprovalWaitValue();
        showToast({
            title: "设置已保存",
            text: next === seconds
                ? `审批等待时间已更新为 ${next} 秒。`
                : `审批等待时间已按 5-3600 自动钳制为 ${next} 秒。`,
            kind: "success",
            durationMs: 2400,
        });
    } catch (error) {
        showToast({
            title: "保存失败",
            text: error?.message || "无法保存审批等待时间。",
            kind: "error",
            durationMs: 2800,
        });
    } finally {
        state.deciding = false;
    }
}

function openExecWhitelistDialog() {
    ensureCeoGovernanceState();
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    if (state.refreshIntervalId) window.clearInterval(state.refreshIntervalId);
    state.opened = true;
    state.refreshIntervalId = typeof window.setInterval === "function"
        ? window.setInterval(() => {
            void loadExecWhitelistData({ quiet: true });
        }, EXEC_APPROVAL_REFRESH_INTERVAL_MS)
        : null;
    if (U.execWhitelistBackdrop) {
        U.execWhitelistBackdrop.hidden = false;
        U.execWhitelistBackdrop.classList.add("is-open");
    }
    void loadExecWhitelistData({ quiet: true });
    window.requestAnimationFrame(() => U.execWhitelistCloseBtn?.focus?.());
}

function closeExecWhitelistDialog() {
    ensureExecWhitelistState();
    const state = S.execWhitelist;
    state.opened = false;
    if (state.refreshIntervalId) {
        window.clearInterval(state.refreshIntervalId);
        state.refreshIntervalId = null;
    }
    if (U.execWhitelistBackdrop) {
        U.execWhitelistBackdrop.hidden = true;
        U.execWhitelistBackdrop.classList.remove("is-open");
    }
}

function bindExecWhitelistUi() {
    ensureCeoGovernanceState();
    if (U.execWhitelistBackdrop && !U.execWhitelistBackdrop.dataset.bound) {
        U.execWhitelistBackdrop.dataset.bound = "true";
        U.execWhitelistBackdrop.addEventListener("click", (event) => {
            if (event.target === U.execWhitelistBackdrop) closeExecWhitelistDialog();
        });
    }
    if (U.execApprovalRefreshBtn && !U.execApprovalRefreshBtn.dataset.bound) {
        U.execApprovalRefreshBtn.dataset.bound = "true";
        U.execApprovalRefreshBtn.addEventListener("click", () => void loadExecWhitelistData({ quiet: false }));
    }
    if (U.execWhitelistDialog && !U.execWhitelistDialog.dataset.bound) {
        U.execWhitelistDialog.dataset.bound = "true";
        U.execWhitelistDialog.addEventListener("click", (event) => {
            const target = event.target instanceof Element ? event.target : null;
            if (!target) return;
            const closeButton = target.closest("[data-modal-close]");
            if (closeButton) {
                closeExecWhitelistDialog();
                return;
            }
            const decisionButton = target.closest("[data-exec-approval-decision]");
            if (decisionButton) {
                const row = decisionButton.closest("[data-approval-id]");
                const approvalId = String(row?.getAttribute("data-approval-id") || "").trim();
                const scopeSelect = row?.querySelector(".exec-approval-scope-select");
                const scope = String(scopeSelect?.value || "all").trim() || "all";
                void decideExecApproval(approvalId, decisionButton.getAttribute("data-exec-approval-decision") || "", scope);
                return;
            }
            const deleteButton = target.closest("[data-exec-whitelist-delete]");
            if (deleteButton) {
                const pattern = String(deleteButton.getAttribute("data-exec-whitelist-delete") || "").trim();
                const scope = String(deleteButton.getAttribute("data-exec-whitelist-delete-scope") || "all").trim() || "all";
                if (pattern) void removeExecWhitelistEntry(pattern, scope);
            }
        });
        U.execWhitelistDialog.addEventListener("submit", (event) => {
            const form = event.target;
            if (!form || typeof form.id !== "string") return;
            if (form.id === "exec-whitelist-add-form") void addExecWhitelistEntryFromForm(event);
            else if (form.id === "exec-approval-wait-form") void saveExecApprovalWaitFromForm(event);
        });
    }
}

bindCeoRiskUi();
bindExecWhitelistUi();
bindCeoApprovalUi();
renderCeoRiskPanel();
renderCeoApprovalFlow();
// 水合之前不能去问审批状态：activeSessionId() 在会话清单落地前回退到 ApiClient 的兜底 id
// "web:shared"，拿它查到的挂起批次会被画成阻塞浮层，等清单落地换成真会话才消失——
// 用户看到的就是"会话还没加载完先弹出一个跟自己无关的审批窗"。
// 水合后的首次同步由 applyCeoSessionsPayload 按服务端确认的会话发起。
if (S.ceoSessionHydrated) {
    if (typeof syncCeoApprovalFromSnapshotEntry === "function") {
        syncCeoApprovalFromSnapshotEntry(activeSessionId(), null, {
            authoritative: true,
            refreshServer: true,
        });
    } else if (typeof refreshCeoApprovalFromServer === "function") {
        void refreshCeoApprovalFromServer(activeSessionId(), { quiet: true });
    }
}
// 档位是全局的一份设置（所有会话共享，新会话继承最新一次修改），所以按钮指示位
// 在启动时就按服务端读数点亮，而不是等面板第一次被打开。
void loadToolGovernanceMode({ quiet: true });
if (S.view === "tools") startExecPendingPolling();

// exec 详情抽屉每次重绘都会重建那颗命令白名单入口，待审批数字要跟着回灌一次，
// 否则按钮要等到下一轮 10 秒轮询才带上计数。
if (typeof renderToolDetail === "function") {
    const __baseRenderToolDetail = renderToolDetail;
    renderToolDetail = function renderToolDetailWithExecBadge(...args) {
        const result = __baseRenderToolDetail.apply(this, args);
        renderExecWhitelistBadge(ensureExecWhitelistState().pendingCount);
        return result;
    };
}

const __baseCanMutateCeoSessions = canMutateCeoSessions;
canMutateCeoSessions = function wrappedCanMutateCeoSessions(...args) {
    return __baseCanMutateCeoSessions.apply(this, args);
};

const __baseSwitchView = switchView;
switchView = function approvalNonBlockingSwitchView(view, ...args) {
    const result = __baseSwitchView.call(this, view, ...args);
    syncExecWhitelistPolling();
    return result;
};

const __baseCanCreateCeoSessions = canCreateCeoSessions;
canCreateCeoSessions = function wrappedCanCreateCeoSessions(...args) {
    return __baseCanCreateCeoSessions.apply(this, args);
};

const __baseCanActivateCeoSessions = canActivateCeoSessions;
canActivateCeoSessions = function wrappedCanActivateCeoSessions(...args) {
    return __baseCanActivateCeoSessions.apply(this, args);
};

const __baseSyncCeoPrimaryButton = syncCeoPrimaryButton;
syncCeoPrimaryButton = function wrappedSyncCeoPrimaryButton(...args) {
    __baseSyncCeoPrimaryButton.apply(this, args);
    if (!hasActiveCeoApprovalBlockingState() || activeSessionIsReadonly()) return;
    if (!U.ceoSend) return;
    U.ceoSend.innerHTML = '<i data-lucide="shield"></i> 审批中';
    U.ceoSend.disabled = true;
    U.ceoSend.setAttribute("aria-label", "当前存在待审批工具调用");
    icons();
};

const __baseSendCeoMessage = sendCeoMessage;
sendCeoMessage = function wrappedSendCeoMessage(...args) {
    if (hasActiveCeoApprovalBlockingState()) {
        showToast({
            title: "等待审批",
            text: "请先完成当前工具审批，再继续发送新消息。",
            kind: "warn",
            durationMs: 2400,
        });
        void refreshCeoApprovalFromServer(activeSessionId(), { quiet: true });
        return;
    }
    return __baseSendCeoMessage.apply(this, args);
};

const __baseMaybeDispatchQueuedCeoFollowUps = maybeDispatchQueuedCeoFollowUps;
maybeDispatchQueuedCeoFollowUps = function wrappedMaybeDispatchQueuedCeoFollowUps(...args) {
    if (hasActiveCeoApprovalBlockingState()) return false;
    return __baseMaybeDispatchQueuedCeoFollowUps.apply(this, args);
};

const __baseSendActiveCeoFollowUpsToRuntime = sendActiveCeoFollowUpsToRuntime;
sendActiveCeoFollowUpsToRuntime = function wrappedSendActiveCeoFollowUpsToRuntime(...args) {
    if (hasActiveCeoApprovalBlockingState()) return null;
    return __baseSendActiveCeoFollowUpsToRuntime.apply(this, args);
};

const __baseApplyCeoState = applyCeoState;
applyCeoState = function wrappedApplyCeoState(state = {}, meta = {}) {
    const result = __baseApplyCeoState.call(this, state, meta);
    const status = String(state?.status || "").trim().toLowerCase();
    if (status && status !== "paused" && hasActiveCeoApprovalBlockingState()) {
        clearCeoApprovalFlow({
            preserveDraft: false,
            sessionId: activeSessionId(),
        });
    }
    return result;
};

const __baseResetCeoSessionState = resetCeoSessionState;
resetCeoSessionState = function wrappedResetCeoSessionState(...args) {
    const result = __baseResetCeoSessionState.apply(this, args);
    renderCeoApprovalFlow();
    return result;
};
