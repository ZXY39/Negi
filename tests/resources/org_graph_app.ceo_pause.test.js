const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const APP_CODE = readFrontendSources(["app"]).join("\n");
const PAUSED_LABEL = "\u5df2\u6682\u505c";
const PROCESSING_LABEL = "\u5904\u7406\u4e2d...";

class StubElement {}
class StubHTMLElement extends StubElement {}
class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

class StubDocument {
    getElementById() {
        return null;
    }

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
    }

    addEventListener() {}

    createElement() {
        return {
            className: "",
            innerHTML: "",
            hidden: false,
            querySelector(selector) {
                if (selector === ".assistant-text") {
                    return {
                        textContent: "",
                        innerHTML: "",
                        classList: makeClassList("pending"),
                        setAttribute() {},
                        removeAttribute() {},
                    };
                }
                if (selector === ".interaction-flow") return { hidden: true, open: false };
                if (selector === ".interaction-flow-meta") return { textContent: "" };
                if (selector === ".interaction-flow-list") {
                    return {
                        innerHTML: "",
                        querySelectorAll: () => [],
                        replaceChildren(...nodes) {
                            this.innerHTML = "";
                            for (const node of nodes) this.appendChild?.(node);
                        },
                    };
                }
                if (selector === ".interaction-flow-footer") return { hidden: true };
                if (selector === ".interaction-flow-toggle") return { textContent: "", setAttribute() {}, addEventListener() {} };
                return null;
            },
            remove() {},
        };
    }
}

function makeClassList(...initialTokens) {
    const tokens = new Set(initialTokens);
    return {
        add: (...nextTokens) => nextTokens.forEach((token) => tokens.add(token)),
        remove: (...nextTokens) => nextTokens.forEach((token) => tokens.delete(token)),
        contains: (token) => tokens.has(token),
    };
}

function makeTurn({ text = PROCESSING_LABEL, source = "user", steps = 1 } = {}) {
    return {
        finalized: false,
        source,
        turnId: "",
        steps,
        renderMode: "",
        lastExecutionTraceSummary: null,
        textEl: {
            textContent: text,
            innerHTML: text,
            classList: makeClassList("pending"),
        },
        flowEl: { hidden: false, open: true },
        metaEl: { textContent: "" },
        listEl: {
            innerHTML: "",
            querySelectorAll: () => [],
            replaceChildren(...nodes) {
                this.innerHTML = "";
                for (const node of nodes) this.appendChild?.(node);
            },
        },
        footerEl: { hidden: false },
        toggleEl: { textContent: "", setAttribute() {} },
        el: { remove() {} },
    };
}

function loadApp() {
    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: new StubDocument(),
        window: {},
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        HTMLInputElement: StubHTMLInputElement,
        HTMLTextAreaElement: StubHTMLTextAreaElement,
        HTMLSelectElement: StubHTMLSelectElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        structuredClone: global.structuredClone,
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => {
            callback();
            return 1;
        },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
        ApiClient: {
            getCeoWsUrl: () => "ws://localhost/api/ws/ceo?session_id=web:test",
            setActiveSessionId() {},
        },
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = { handleCeoControlAck, patchCeoInflightTurn, finalizeCeoTurn, finalizePausedCeoTurn, renderPersistedCeoAssistantTurn, ensureActiveCeoTurn, applyCeoReasoningDelta, queueCeoReplyDelta, flushCeoReplyDeltaBuffers, ceoHistoryEditBusyReason, isCeoPausedTurnId, getActiveCeoTurn, renderCeoSnapshot, dedupeInflightUserMessageAgainstMessages, applyCeoState, maybeDispatchQueuedCeoFollowUps, setCeoQueuedFollowUps, getCeoQueuedFollowUps, getMergedCeoQueuedFollowUps, sendCeoMessage, S, U, WebSocket, setAddMsg(fn) { addMsg = fn; }, setCreatePendingCeoTurn(fn) { createPendingCeoTurn = fn; }, setSetCeoSessionSnapshotCache(fn) { setCeoSessionSnapshotCache = fn; }, setPatchCeoSessionSnapshotCache(fn) { patchCeoSessionSnapshotCache = fn; }, getPatchSnapshotCalls: () => globalThis.__patchSnapshotCalls || 0 };`,
        context
    );
    vm.runInContext(
        `
        globalThis.__patchSnapshotCalls = 0;
        renderCeoSessions = () => {};
        syncCeoPrimaryButton = () => {};
        syncCeoSessionActions = () => {};
        patchCeoSessionRuntimeState = () => false;
        maybeDispatchQueuedCeoFollowUps = () => false;
        patchCeoSessionSnapshotCache = () => {
            globalThis.__patchSnapshotCalls += 1;
            return {};
        };
        setCeoSessionSnapshotCache = () => ({});
        renderCeoTurnsIntoTurn = (turn, turns) => {
            const items = Array.isArray(turns) ? turns : [];
            if (!items.length) return 0;
            turn.renderMode = "turns";
            turn.lastExecutionTraceSummary = { turns: items };
            turn.steps = items.length;
            turn.flowEl.hidden = false;
            turn.flowEl.open = true;
            turn.listEl.innerHTML = "turns-trace";
            return turn.steps;
        };
        renderCeoToolEventsIntoTurn = (turn, toolEvents) => {
            const count = Array.isArray(toolEvents) ? toolEvents.length : 0;
            turn.renderMode = count > 0 ? "tool" : turn.renderMode;
            turn.steps = count;
            turn.flowEl.hidden = count === 0;
            turn.flowEl.open = true;
            turn.listEl.innerHTML = count > 0 ? "tool-events" : turn.listEl.innerHTML;
            return count;
        };
    `,
        context
    );
    context.__testExports.U.ceoFeed = {
        scrollTop: 0,
        scrollHeight: 0,
        clientHeight: 0,
        appended: [],
        appendChild(element) {
            this.appended.push(element);
            return element;
        },
        replaceChildren(...nodes) {
            this.appended = [];
            for (const node of nodes) this.appendChild(node);
        },
    };
    context.__testExports.S.activeSessionId = "web:test";
    return {
        ...context.__testExports,
        __context: context,
    };
}

test("manual pause ack replaces pending label with paused label and keeps tool flow", () => {
    const { handleCeoControlAck, S } = loadApp();
    const turn = makeTurn({ steps: 2 });

    S.ceoPendingTurns = [turn];
    S.ceoTurnActive = true;

    handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
    });

    assert.equal(turn.textEl.textContent, PAUSED_LABEL);
    assert.equal(turn.textEl.classList.contains("pending"), false);
    assert.equal(turn.flowEl.hidden, false);
    assert.equal(turn.flowEl.open, true);
    assert.equal(turn.finalized, true);
    assert.equal(S.ceoPendingTurns.length, 0);
});

test("manual pause ack ignores legacy waiting-reason flag", () => {
    const baseline = loadApp();
    const baselineTurn = makeTurn({ steps: 1 });
    baseline.S.ceoPendingTurns = [baselineTurn];
    baseline.S.ceoTurnActive = true;
    baseline.handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
    });

    const legacy = loadApp();
    const legacyTurn = makeTurn({ steps: 1 });
    legacy.S.ceoPendingTurns = [legacyTurn];
    legacy.S.ceoTurnActive = true;
    legacy.handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
        manual_pause_waiting_reason: true,
    });

    assert.equal(legacyTurn.textEl.textContent, PAUSED_LABEL);
    assert.equal(legacyTurn.finalized, true);
    assert.equal(legacy.S.ceoPendingTurns.length, 0);
    assert.equal(legacy.getPatchSnapshotCalls(), baseline.getPatchSnapshotCalls());
});

test("approval pause keeps the current pending turn instead of finalizing a paused history bubble", () => {
    const { applyCeoState, S } = loadApp();
    const turn = makeTurn({ steps: 2, source: "approval" });

    S.ceoPendingTurns = [turn];
    S.ceoTurnActive = true;

    applyCeoState(
        { status: "paused", paused: true, is_running: false },
        { source: "approval", turn_id: "turn-approval-1" }
    );

    assert.equal(turn.finalized, false);
    assert.equal(turn.turnId, "turn-approval-1");
    assert.equal(turn.textEl.textContent, PAUSED_LABEL);
    assert.equal(turn.flowEl.hidden, false);
    assert.equal(turn.flowEl.open, true);
    assert.match(turn.metaEl.textContent, /\u7b49\u5f85\u5ba1\u6279/);
    assert.equal(S.ceoPendingTurns.length, 1);
});

test("approval pause reuses the existing user turn when turn id is not yet known locally", () => {
    const { applyCeoState, S } = loadApp();
    const turn = makeTurn({ steps: 2, source: "user" });

    S.ceoPendingTurns = [turn];
    S.ceoTurnActive = true;

    applyCeoState(
        { status: "paused", paused: true, is_running: false },
        { source: "approval", turn_id: "turn-approval-1" }
    );

    assert.equal(S.ceoPendingTurns.length, 1);
    assert.equal(S.ceoPendingTurns[0], turn);
    assert.equal(turn.turnId, "turn-approval-1");
    assert.equal(turn.textEl.textContent, PAUSED_LABEL);
    assert.match(turn.metaEl.textContent, /\u7b49\u5f85\u5ba1\u6279/);
});

test("paused inflight snapshot does not fall back to processing placeholder", () => {
    const { patchCeoInflightTurn, S } = loadApp();
    const turn = makeTurn({ text: "", steps: 0 });

    S.ceoPendingTurns = [turn];

    const patched = patchCeoInflightTurn({
        source: "user",
        status: "paused",
        assistant_text: "",
        turns: [
            { seq: 1, text: "install skill", tools: [] },
        ],
    });

    assert.equal(patched, true);
    assert.equal(turn.textEl.textContent, PAUSED_LABEL);
    assert.notEqual(turn.textEl.textContent, PROCESSING_LABEL);
    assert.equal(turn.textEl.classList.contains("pending"), false);
    assert.equal(turn.flowEl.hidden, false);
});

test("approval inflight snapshot restore keeps a single active turn instead of finalizing a paused bubble", () => {
    const { renderCeoSnapshot, S } = loadApp();

    renderCeoSnapshot(
        [],
        {
            source: "approval",
            turn_id: "turn-approval-restore",
            status: "paused",
            turns: [
                { seq: 1, text: "inspect repo", tools: [] },
            ],
        },
    );

    assert.equal(S.ceoPendingTurns.length, 1);
    assert.equal(S.ceoPendingTurns[0].finalized, false);
    assert.equal(S.ceoPendingTurns[0].turnId, "turn-approval-restore");
    assert.match(S.ceoPendingTurns[0].metaEl.textContent, /\u7b49\u5f85\u5ba1\u6279/);
});

test("approval inflight snapshot with source user still keeps a single active turn when approval interrupts are present", () => {
    const { renderCeoSnapshot, S } = loadApp();

    renderCeoSnapshot(
        [],
        {
            source: "user",
            turn_id: "turn-approval-user-source",
            status: "paused",
            interrupts: [
                {
                    id: "interrupt-approval-1",
                    value: {
                        kind: "frontdoor_tool_approval_batch",
                        batch_id: "batch:1",
                        review_items: [{ tool_call_id: "call-1", name: "exec", risk_level: "high", arguments: { command: "dir" } }],
                    },
                },
            ],
            turns: [
                { seq: 1, text: "inspect repo", tools: [] },
            ],
        },
    );

    assert.equal(S.ceoPendingTurns.length, 1);
    assert.equal(S.ceoPendingTurns[0].finalized, false);
    assert.equal(S.ceoPendingTurns[0].turnId, "turn-approval-user-source");
    assert.match(S.ceoPendingTurns[0].metaEl.textContent, /\u7b49\u5f85\u5ba1\u6279/);
});

test("paused ceo.state reuses the current turn when approval flow is already active even if source is user", () => {
    const { applyCeoState, S, __context } = loadApp();
    const turn = makeTurn({ steps: 2, source: "user" });

    __context.hasActiveCeoApprovalBlockingState = () => true;
    S.ceoPendingTurns = [turn];
    S.ceoTurnActive = true;

    applyCeoState(
        { status: "paused", paused: true, is_running: false },
        { source: "user", turn_id: "turn-approval-live-1" }
    );

    assert.equal(S.ceoPendingTurns.length, 1);
    assert.equal(S.ceoPendingTurns[0], turn);
    assert.equal(turn.finalized, false);
    assert.equal(turn.turnId, "turn-approval-live-1");
    assert.match(turn.metaEl.textContent, /\u7b49\u5f85\u5ba1\u6279/);
});

test("running patch without turn id reuses the existing approval turn instead of creating a new bubble", () => {
    const { patchCeoInflightTurn, S } = loadApp();
    const turn = makeTurn({ text: PAUSED_LABEL, source: "approval", steps: 2 });
    turn.turnId = "turn-approval-restore";

    S.ceoPendingTurns = [turn];
    S.ceoTurnActive = true;

    const patched = patchCeoInflightTurn({
        source: "user",
        status: "running",
        assistant_text: "still working",
    });

    assert.equal(patched, true);
    assert.equal(S.ceoPendingTurns.length, 1);
    assert.equal(S.ceoPendingTurns[0], turn);
    assert.equal(turn.source, "approval");
    assert.equal(String(turn.liveStreamText || ""), "still working");
});

test("persisted paused assistant history renders as a paused bubble", () => {
    const context = loadApp();
    const { renderPersistedCeoAssistantTurn, setCreatePendingCeoTurn, S } = context;
    const turn = makeTurn({ text: "", source: "history", steps: 0 });

    setCreatePendingCeoTurn(() => turn);
    S.ceoPendingTurns = [];

    renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: "",
        status: "paused",
        turns: [
            { seq: 1, text: "inspect repo", tools: [] },
        ],
    });

    assert.equal(turn.textEl.textContent, PAUSED_LABEL);
    assert.equal(turn.finalized, true);
    assert.equal(turn.renderMode, "turns");
    assert.equal(turn.flowEl.hidden, false);
    assert.equal(turn.flowEl.open, true);
    assert.equal(S.ceoPendingTurns.length, 0);
});

test("shutdown-resume live turn takes over the paused archive bubble of the same turn_id", () => {
    const context = loadApp();
    const { renderPersistedCeoAssistantTurn, ensureActiveCeoTurn, setCreatePendingCeoTurn, S } = context;
    const paused = makeTurn({ text: "", source: "history", steps: 0 });
    paused.turnId = "turn-cut";
    let removed = 0;
    paused.el = {
        remove() {
            removed += 1;
        },
    };
    setCreatePendingCeoTurn(() => paused);
    S.ceoPendingTurns = [];

    renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: "继续定位：读取探测结果的尾部关键段落。",
        status: "paused",
        turn_id: "turn-cut",
        turns: [
            { seq: 1, text: "定位证据目录", tools: [] },
        ],
    });
    assert.equal(S.ceoPausedArchiveTurns["turn-cut"], paused);

    const live = makeTurn({ text: "", source: "user", steps: 0 });
    setCreatePendingCeoTurn(() => live);

    const active = ensureActiveCeoTurn({ source: "user", turnId: "turn-cut" });

    // 后端让续跑轮复用同一个 turn_id，这条暂停气泡就是同一回合的上一半：留着它
    // 就是同一个阶段并排两张卡（实盘 23:26 那次重启的形态）。
    assert.equal(removed, 1);
    assert.equal(S.ceoPausedArchiveTurns["turn-cut"], undefined);
    assert.equal(active, live);
    assert.equal(active.turnId, "turn-cut");
});

test("a resume turn patch takes over the paused archive bubble instead of adding a second one", () => {
    const context = loadApp();
    const { renderPersistedCeoAssistantTurn, patchCeoInflightTurn, setCreatePendingCeoTurn, S } = context;
    const paused = makeTurn({ text: "", source: "history", steps: 0 });
    let removed = 0;
    paused.el = {
        remove() {
            removed += 1;
        },
    };
    setCreatePendingCeoTurn(() => paused);
    S.ceoPendingTurns = [];

    renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: "继续定位：读取探测结果的尾部关键段落。",
        status: "paused",
        turn_id: "turn-cut",
        turns: [
            { seq: 1, text: "定位证据目录", tools: [] },
        ],
    });

    // 实盘那条转圈气泡是 turn patch 建的（心跳轮回合同一个 runtime session），
    // 所以接管必须发生在这条车道，而不只是 appendCeoToolEvent 那条。
    const live = makeTurn({ text: "", source: "heartbeat", steps: 0 });
    setCreatePendingCeoTurn(() => live);
    const patched = patchCeoInflightTurn({
        turn_id: "turn-cut",
        source: "heartbeat",
        status: "running",
        turns: [
            { seq: 1, text: "定位证据目录", tools: [] },
        ],
    });

    assert.equal(patched, true);
    assert.equal(removed, 1);
    assert.equal(S.ceoPausedArchiveTurns["turn-cut"], undefined);
    assert.equal(S.ceoPendingTurns[0], live);
    assert.equal(live.turnId, "turn-cut");
});

test("a live turn of another turn_id leaves the paused archive bubble mounted", () => {
    const context = loadApp();
    const { renderPersistedCeoAssistantTurn, ensureActiveCeoTurn, setCreatePendingCeoTurn, S } = context;
    const paused = makeTurn({ text: "", source: "history", steps: 0 });
    let removed = 0;
    paused.el = {
        remove() {
            removed += 1;
        },
    };
    setCreatePendingCeoTurn(() => paused);
    S.ceoPendingTurns = [];

    renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: "上一件被截断的事",
        status: "paused",
        turn_id: "turn-cut",
        turns: [
            { seq: 1, text: "定位证据目录", tools: [] },
        ],
    });
    setCreatePendingCeoTurn(() => makeTurn({ text: "", source: "user", steps: 0 }));

    ensureActiveCeoTurn({ source: "heartbeat", turnId: "turn-other" });

    assert.equal(removed, 0);
    assert.ok(S.ceoPausedArchiveTurns["turn-cut"]);
});

test("deduped running inflight snapshot is preserved so the assistant placeholder can render", () => {
    const { dedupeInflightUserMessageAgainstMessages } = loadApp();

    const deduped = dedupeInflightUserMessageAgainstMessages(
        [{ role: "user", content: "继续完成Claude Code Haha那个任务" }],
        {
            status: "running",
            user_message: { content: "继续完成Claude Code Haha那个任务" },
        }
    );

    assert.equal(deduped?.status, "running");
    assert.equal("user_message" in (deduped || {}), false);
});

test("discard and final match the target pending turn by turn_id before source", () => {
    const context = loadApp();
    const { S, patchCeoInflightTurn, handleCeoControlAck, finalizeCeoTurn } = context;
    const older = makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 });
    older.turnId = "turn-old";
    const newer = makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 });
    newer.turnId = "turn-new";

    S.ceoPendingTurns = [older, newer];
    S.ceoTurnActive = true;

    patchCeoInflightTurn({
        turn_id: "turn-old",
        source: "user",
        status: "running",
        assistant_text: "Older turn is still active",
    });

    assert.equal(String(older.liveStreamText || ""), "Older turn is still active");
    assert.equal(newer.textEl.innerHTML, PROCESSING_LABEL);

    finalizeCeoTurn("done", { source: "user", turn_id: "turn-old" });

    assert.equal(older.finalized, true);
    assert.equal(newer.finalized, false);
    assert.equal(S.ceoPendingTurns.length, 1);

    handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
        turn_id: "turn-new",
    });

    assert.equal(newer.textEl.textContent, PAUSED_LABEL);
    assert.equal(newer.finalized, true);
    assert.equal(S.ceoPendingTurns.length, 0);
});

test("finalize uses final canonical context instead of stale inflight trace", () => {
    const context = loadApp();
    const { S, patchCeoInflightTurn, finalizeCeoTurn } = context;
    const turn = makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 });
    turn.turnId = "turn-final";

    S.ceoPendingTurns = [turn];
    S.ceoTurnActive = true;

    patchCeoInflightTurn({
        turn_id: "turn-final",
        source: "user",
        status: "running",
        turns: [
            { seq: 4, text: "write file", tools: [] },
        ],
    });

    finalizeCeoTurn("done", {
        source: "user",
        turn_id: "turn-final",
        turns: [
            {
                seq: 4,
                text: "write file",
                tools: [{ tool_call_id: "call-1", tool_name: "filesystem_write", status: "success" }],
            },
        ],
    });

    assert.equal(turn.finalized, true);
    assert.equal(turn.renderMode, "turns");
    assert.equal(turn.lastExecutionTraceSummary.turns.length, 1);
    assert.equal(turn.lastExecutionTraceSummary.turns[0].tools[0].tool_name, "filesystem_write");
});

test("running state without source does not create a phantom pending turn", () => {
    const { applyCeoState, S } = loadApp();

    S.ceoPendingTurns = [];
    S.ceoTurnActive = true;

    applyCeoState({ status: "running", is_running: true }, {});

    assert.equal(S.ceoPendingTurns.length, 0);
});

test("stage trace stays visible when a later patch only carries assistant text", () => {
    const { patchCeoInflightTurn, S } = loadApp();
    const turn = makeTurn({ text: "", steps: 0 });

    S.ceoPendingTurns = [turn];

    patchCeoInflightTurn({
        source: "user",
        status: "running",
        turns: [
            { seq: 1, text: "inspect repo", tools: [] },
        ],
        turns: [
            { seq: 1, text: "inspect repo", tools: [] },
        ],
    });

    assert.equal(turn.renderMode, "turns");
    assert.equal(turn.listEl.innerHTML, "turns-trace");

    patchCeoInflightTurn({
        source: "user",
        status: "running",
        assistant_text: "still working",
    });

    assert.equal(turn.renderMode, "turns");
    assert.equal(turn.listEl.innerHTML, "turns-trace");
});

test("render snapshot keeps preserved user flow separate from current heartbeat bubble", () => {
    const { renderCeoSnapshot, S } = loadApp();

    renderCeoSnapshot(
        [],
        {
            source: "heartbeat",
            turn_id: "turn-heartbeat-current",
            status: "running",
            assistant_text: "heartbeat processing",
        },
        {
            sessionId: "web:test",
            preservedTurn: {
                source: "user",
                turn_id: "turn-user-preserved",
                status: "running",
                user_message: { content: "Install the skill" },
                assistant_text: "Still working on it...",
                turns: [
                    { seq: 1, text: "install skill", tools: [] },
                ],
            },
        },
    );

    assert.equal(S.ceoPendingTurns.length, 2);
    const userTurn = S.ceoPendingTurns.find((turn) => turn.turnId === "turn-user-preserved");
    const heartbeatTurn = S.ceoPendingTurns.find((turn) => turn.turnId === "turn-heartbeat-current");

    assert.equal(userTurn?.renderMode, "turns");
    assert.equal(userTurn?.listEl?.innerHTML, "turns-trace");
    assert.equal(heartbeatTurn?.renderMode || "", "");
    assert.equal(heartbeatTurn?.lastExecutionTraceSummary || null, null);
    assert.equal(heartbeatTurn?.flowEl?.hidden, true);
});

test("preserved turn is not re-rendered when an assistant message with the same turn_id already exists", () => {
    const { renderCeoSnapshot, S } = loadApp();

    renderCeoSnapshot(
        [
            {
                role: "assistant",
                turn_id: "turn-user-preserved",
                content: "Already persisted final reply",
                turns: [
                    { seq: 1, text: "install skill", tools: [] },
                ],
            },
        ],
        {
            source: "heartbeat",
            turn_id: "turn-heartbeat-current",
            status: "running",
            assistant_text: "heartbeat processing",
        },
        {
            sessionId: "web:test",
            preservedTurn: {
                source: "user",
                turn_id: "turn-user-preserved",
                status: "running",
                user_message: { content: "Install the skill" },
                assistant_text: "Still working on it...",
                turns: [
                    { seq: 1, text: "install skill", tools: [] },
                ],
            },
        },
    );

    const preservedTurns = S.ceoPendingTurns.filter((turn) => turn.turnId === "turn-user-preserved");
    const heartbeatTurns = S.ceoPendingTurns.filter((turn) => turn.turnId === "turn-heartbeat-current");

    assert.equal(preservedTurns.length, 0);
    assert.equal(heartbeatTurns.length, 1);
});

test("anonymous user inflight turn does not reuse preserved user stage trace", () => {
    const { renderCeoSnapshot, S } = loadApp();

    renderCeoSnapshot(
        [],
        {
            source: "user",
            status: "running",
            assistant_text: "new turn processing",
        },
        {
            sessionId: "web:test",
            preservedTurn: {
                source: "user",
                turn_id: "turn-user-preserved",
                status: "running",
                user_message: { content: "Install the skill" },
                assistant_text: "Still working on it...",
                turns: [
                    { seq: 1, text: "install skill", tools: [] },
                ],
            },
        },
    );

    assert.equal(S.ceoPendingTurns.length, 2);
    const preservedTurn = S.ceoPendingTurns.find((turn) => turn.turnId === "turn-user-preserved");
    const anonymousTurns = S.ceoPendingTurns.filter((turn) => !String(turn.turnId || "").trim());

    assert.equal(preservedTurn?.renderMode, "turns");
    assert.equal(preservedTurn?.listEl?.innerHTML, "turns-trace");
    assert.equal(anonymousTurns.length, 1);
    assert.equal(anonymousTurns[0]?.renderMode || "", "");
    assert.equal(anonymousTurns[0]?.lastExecutionTraceSummary || null, null);
});

test("render snapshot dedupes already-persisted user messages before restoring consumed follow-up", () => {
    const context = loadApp();
    const { renderCeoSnapshot, S, setAddMsg } = context;
    const userBubbles = [];

    setAddMsg((text, role) => {
        if (role === "user") userBubbles.push(String(text || ""));
    });

    renderCeoSnapshot(
        [
            { role: "user", content: "Original request", turn_id: "turn-live" },
            {
                role: "assistant",
                content: "处理中...",
                turn_id: "turn-live:followup:archive",
                turns: [
                    { seq: 1, text: "inspect repo", tools: [] },
                ],
            },
        ],
        {
            source: "user",
            turn_id: "turn-live",
            status: "running",
            assistant_text: "Still working",
            user_messages: [
                { role: "user", content: "Original request", turn_id: "turn-live" },
                { role: "user", content: "Queued follow-up", turn_id: "turn-follow-up" },
            ],
        },
        { sessionId: "web:test" },
    );

    assert.deepEqual(userBubbles, ["Original request", "Queued follow-up"]);
    assert.equal(S.ceoPendingTurns.length, 1);
    assert.equal(S.ceoPendingTurns[0].turnId, "turn-live");
});

test("render snapshot separates text bubble from file attachments and keeps file clickable", () => {
    const { renderCeoSnapshot, U } = loadApp();

    renderCeoSnapshot(
        [
            {
                role: "user",
                content: "Who is this?",
                attachments: [
                    {
                        path: "D:/NewProjects/G3KU/.g3ku/web-ceo-uploads/web_test/report.pdf",
                        name: "report.pdf",
                        kind: "file",
                        size: 51200,
                    },
                ],
            },
        ],
        null,
        { sessionId: "web:test" },
    );

    const markup = String(U.ceoFeed.appended[0]?.innerHTML || "");
    assert.match(markup, /Who is this\?/);
    assert.match(markup, /chat-attachment-stack/);
    assert.match(markup, /chat-attachment-file/);
    assert.match(markup, /chat-attachment-link/);
    assert.match(markup, /data-media-open="auto"/);
    assert.doesNotMatch(markup, /target="_blank"/);
    assert.match(markup, /\/api\/ceo\/uploads\/file\?/);
});

test("render snapshot with attachment-only user message does not recreate a text bubble", () => {
    const { renderCeoSnapshot, U } = loadApp();

    renderCeoSnapshot(
        [
            {
                role: "user",
                content: "",
                attachments: [
                    {
                        path: "D:/NewProjects/G3KU/.g3ku/web-ceo-uploads/web_test/report.pdf",
                        name: "report.pdf",
                        kind: "file",
                        size: 51200,
                    },
                ],
            },
        ],
        null,
        { sessionId: "web:test" },
    );

    const markup = String(U.ceoFeed.appended[0]?.innerHTML || "");
    assert.doesNotMatch(markup, /Uploaded attachments:/);
    assert.doesNotMatch(markup, /class="msg-content"/);
    assert.match(markup, /chat-attachment-file/);
});

test("render snapshot shows image attachments as thumbnail bubbles", () => {
    const { renderCeoSnapshot, U } = loadApp();

    renderCeoSnapshot(
        [
            {
                role: "user",
                content: "",
                attachments: [
                    {
                        path: "D:/NewProjects/G3KU/.g3ku/web-ceo-uploads/web_test/photo.png",
                        name: "photo.png",
                        mime_type: "image/png",
                        kind: "image",
                        size: 4096,
                    },
                ],
            },
        ],
        null,
        { sessionId: "web:test" },
    );

    const markup = String(U.ceoFeed.appended[0]?.innerHTML || "");
    assert.match(markup, /chat-attachment-image/);
    assert.match(markup, /<img /);
    assert.match(markup, /photo\.png/);
});

test("queued follow-ups drain as one batch request and render multiple user bubbles", () => {
    const context = loadApp();
    const { maybeDispatchQueuedCeoFollowUps, setCeoQueuedFollowUps, getCeoQueuedFollowUps, S } = context;
    const sent = [];
    const userBubbles = [];
    const seenMessages = [];
    let pendingTurnCount = 0;

    context.WebSocket.OPEN = 1;
    S.ceoWs = {
        readyState: 1,
        send(payload) {
            sent.push(JSON.parse(payload));
        },
    };
    context.activeSessionId = () => "web:test";
    context.setAddMsg((text, role) => {
        userBubbles.push({ text, role });
    });
    context.setCreatePendingCeoTurn(() => {
        pendingTurnCount += 1;
        return makeTurn({ source: "user", steps: 0 });
    });

    setCeoQueuedFollowUps("web:test", [
        { id: "follow-1", text: "先补齐 skill 元数据", uploads: [] },
        { id: "follow-2", text: "再检查 filesystem_write 是否可用", uploads: [] },
    ]);

    const dispatched = maybeDispatchQueuedCeoFollowUps();

    assert.equal(dispatched, true);
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0], {
        type: "client.user_message",
        session_id: "web:test",
        messages: [
            { text: "先补齐 skill 元数据", uploads: [] },
            { text: "再检查 filesystem_write 是否可用", uploads: [] },
        ],
    });
    assert.deepEqual(userBubbles, [
        { text: "先补齐 skill 元数据", role: "user" },
        { text: "再检查 filesystem_write 是否可用", role: "user" },
    ]);
    assert.equal(pendingTurnCount, 1);
    assert.equal(getCeoQueuedFollowUps("web:test").length, 0);
});

test("running-turn follow-up is queued on the runtime without rendering a user bubble yet", () => {
    const context = loadApp();
    const {
        S,
        U,
        WebSocket,
        sendCeoMessage,
        patchCeoInflightTurn,
        setAddMsg,
        setSetCeoSessionSnapshotCache,
        setPatchCeoSessionSnapshotCache,
    } = context;
    const userBubbles = [];
    const seenMessages = [];
    const snapshotStore = {};

    setAddMsg((text, role) => {
        seenMessages.push({ text: String(text || ""), role: String(role || "") });
        if (role === "user") userBubbles.push(String(text || ""));
    });
    setSetCeoSessionSnapshotCache((sessionId, entry = {}) => {
        const key = String(sessionId || entry?.session_id || "").trim();
        if (!key) return null;
        const previous = snapshotStore[key] && typeof snapshotStore[key] === "object"
            ? snapshotStore[key]
            : {};
        snapshotStore[key] = {
            ...previous,
            ...(entry && typeof entry === "object" ? entry : {}),
            session_id: key,
        };
        S.ceoSnapshotCache = { ...snapshotStore };
        return snapshotStore[key];
    });
    setPatchCeoSessionSnapshotCache((sessionId, updater) => {
        const key = String(sessionId || "").trim();
        const current = snapshotStore[key] && typeof snapshotStore[key] === "object"
            ? { ...snapshotStore[key] }
            : {};
        const next = typeof updater === "function" ? updater(current) : current;
        if (next === null) {
            delete snapshotStore[key];
            S.ceoSnapshotCache = { ...snapshotStore };
            return null;
        }
        snapshotStore[key] = {
            ...current,
            ...(next && typeof next === "object" ? next : {}),
            session_id: key,
        };
        S.ceoSnapshotCache = { ...snapshotStore };
        return snapshotStore[key];
    });

    WebSocket.OPEN = 1;
    S.ceoWs = {
        readyState: 1,
        sent: [],
        send(payload) {
            this.sent.push(JSON.parse(payload));
        },
        close() {},
    };
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoUploads = [];
    S.ceoPendingTurns = [makeTurn({ source: "user", steps: 1 })];
    S.ceoPendingTurns[0].turnId = "turn-live";
    snapshotStore["web:test"] = {
        session_id: "web:test",
        messages: [],
        inflight_turn: {
            source: "user",
            turn_id: "turn-live",
            status: "running",
            user_message: { content: "Original request" },
            assistant_text: "Still working",
        },
    };
    S.ceoSnapshotCache = { ...snapshotStore };
    U.ceoInput = { value: "Queued follow-up", style: {}, scrollHeight: 48 };

    sendCeoMessage();

    assert.deepEqual(
        seenMessages.filter((item) => item.role !== "user"),
        []
    );
    // 不打断正在跑的这一轮，但立刻交给 runtime 排队（after_turn）：服务端在本轮结束时
    // 自己接棒，浏览器刷新/切页/关标签都不影响投递。排队受理不画用户气泡。
    assert.equal(S.ceoWs.sent.length, 1);
    assert.equal(S.ceoWs.sent[0].type, "client.user_message");
    assert.equal(S.ceoWs.sent[0].after_turn, true);
    assert.equal(S.ceoWs.sent[0].messages.length, 1);
    assert.equal(S.ceoWs.sent[0].messages[0].text, "Queued follow-up");
    assert.equal(Array.isArray(S.ceoQueuedFollowUps?.["web:test"]), true);
    assert.equal(S.ceoQueuedFollowUps["web:test"].length, 1);
    assert.ok(String(S.ceoQueuedFollowUps["web:test"][0].runtime_sent_at || ""));
    assert.deepEqual(userBubbles, []);
    assert.equal(U.ceoInput.value, "");

    // runtime 只会带着它真正持有的消息回来：上面这一帧已经打过 runtime_sent_at，
    // 在飞帧按 turn_id/正文认领它并在候选条退场、画出唯一一个用户气泡。
    S.ceoQueuedFollowUps["web:test"] = S.ceoQueuedFollowUps["web:test"].map((item) => ({
        ...item,
        runtime_sent_at: "2026-09-23T15:00:00.000Z",
    }));

    patchCeoInflightTurn({
        source: "user",
        turn_id: "turn-live",
        status: "running",
        assistant_text: "Still working",
        user_messages: [
            { role: "user", content: "Original request" },
            { role: "user", content: "Queued follow-up" },
        ],
    }, { sessionId: "web:test", cacheField: "inflight_turn" });

    assert.deepEqual(userBubbles, ["Queued follow-up"]);
    assert.equal(S.ceoQueuedFollowUps["web:test"]?.length || 0, 0);
});

test("finalize reorders same-turn follow-up bubbles before the assistant reply", () => {
    const context = loadApp();
    const {
        S,
        finalizeCeoTurn,
        setAddMsg,
        setSetCeoSessionSnapshotCache,
        setPatchCeoSessionSnapshotCache,
    } = context;
    const userBubbles = [];
    const snapshotStore = {};

    setAddMsg((text, role) => {
        if (role === "user") userBubbles.push(String(text || ""));
    });
    setSetCeoSessionSnapshotCache((sessionId, entry = {}) => {
        const key = String(sessionId || entry?.session_id || "").trim();
        if (!key) return null;
        const previous = snapshotStore[key] && typeof snapshotStore[key] === "object"
            ? snapshotStore[key]
            : {};
        snapshotStore[key] = {
            ...previous,
            ...(entry && typeof entry === "object" ? entry : {}),
            session_id: key,
        };
        S.ceoSnapshotCache = { ...snapshotStore };
        return snapshotStore[key];
    });
    setPatchCeoSessionSnapshotCache((sessionId, updater) => {
        const key = String(sessionId || "").trim();
        const current = snapshotStore[key] && typeof snapshotStore[key] === "object"
            ? { ...snapshotStore[key] }
            : {};
        const next = typeof updater === "function" ? updater(current) : current;
        if (next === null) {
            delete snapshotStore[key];
            S.ceoSnapshotCache = { ...snapshotStore };
            return null;
        }
        snapshotStore[key] = {
            ...current,
            ...(next && typeof next === "object" ? next : {}),
            session_id: key,
        };
        S.ceoSnapshotCache = { ...snapshotStore };
        return snapshotStore[key];
    });

    S.activeSessionId = "web:test";
    S.ceoPendingTurns = [makeTurn({ source: "user", steps: 1 })];
    S.ceoPendingTurns[0].turnId = "turn-live";
    S.ceoQueuedFollowUps = {
        "web:test": [
            {
                id: "follow-1",
                text: "Queued follow-up",
                uploads: [],
                queued_at: "2026-04-21T10:00:00.000Z",
                runtime_sent_at: "2026-04-21T10:00:01.000Z",
            },
        ],
    };
    snapshotStore["web:test"] = {
        session_id: "web:test",
        messages: [],
        inflight_turn: {
            source: "user",
            turn_id: "turn-live",
            status: "running",
            user_message: { content: "Original request" },
            assistant_text: "Still working",
        },
    };
    S.ceoSnapshotCache = { ...snapshotStore };

    finalizeCeoTurn("done", {
        source: "user",
        turn_id: "turn-live",
        user_messages: [
            { role: "user", content: "Original request" },
            { role: "user", content: "Queued follow-up" },
        ],
    });

    assert.deepEqual(
        (S.ceoSnapshotCache["web:test"]?.messages || []).map((item) => String(item?.content || "")),
        ["Original request", "Queued follow-up", "done"]
    );
    assert.deepEqual(userBubbles, ["Original request", "Queued follow-up"]);
    assert.equal(S.ceoQueuedFollowUps["web:test"]?.length || 0, 0);
});

test("在飞帧接走补充消息后，候选条不再画它", () => {
    const context = loadApp();
    const {
        S,
        applyCeoState,
        patchCeoInflightTurn,
        setAddMsg,
        setSetCeoSessionSnapshotCache,
        setPatchCeoSessionSnapshotCache,
        getMergedCeoQueuedFollowUps,
    } = context;
    const snapshotStore = {};

    setAddMsg(() => {});
    setSetCeoSessionSnapshotCache((sessionId, entry = {}) => {
        const key = String(sessionId || entry?.session_id || "").trim();
        if (!key) return null;
        snapshotStore[key] = { ...(snapshotStore[key] || {}), ...(entry || {}), session_id: key };
        S.ceoSnapshotCache = { ...snapshotStore };
        return snapshotStore[key];
    });
    setPatchCeoSessionSnapshotCache((sessionId, updater) => {
        const key = String(sessionId || "").trim();
        const current = snapshotStore[key] ? { ...snapshotStore[key] } : {};
        const next = typeof updater === "function" ? updater(current) : current;
        snapshotStore[key] = { ...current, ...(next || {}), session_id: key };
        S.ceoSnapshotCache = { ...snapshotStore };
        return snapshotStore[key];
    });

    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoUploads = [];
    S.ceoPendingTurns = [makeTurn({ source: "user", steps: 1 })];
    S.ceoPendingTurns[0].turnId = "turn-live";
    snapshotStore["web:test"] = {
        session_id: "web:test",
        messages: [],
        inflight_turn: {
            source: "user",
            turn_id: "turn-live",
            status: "running",
            user_message: { content: "Original request" },
            assistant_text: "Still working",
        },
    };
    S.ceoSnapshotCache = { ...snapshotStore };

    // 点过插话之后的某一帧：runtime 报"这条还在我队列里"，候选条因此画它。
    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "Queued follow-up", attachments: [], metadata: { _transcript_turn_id: "t-fold" } },
        ],
    });
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 1);

    // 同一轮的在飞帧带上 turn_id 同号的那条：本轮已经把它接走了。
    patchCeoInflightTurn({
        source: "user",
        turn_id: "turn-live",
        status: "running",
        assistant_text: "Still working",
        user_messages: [
            { role: "user", content: "Original request" },
            { role: "user", content: "Queued follow-up", turn_id: "t-fold" },
        ],
    }, { sessionId: "web:test", cacheField: "inflight_turn" });

    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0);
});

test("暂停确认后迟到的正文增量不得把回合复活", () => {
    const api = loadApp();
    const { S } = api;
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    const turn = makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 });
    turn.turnId = "turn-pause";
    S.ceoPendingTurns = [turn];

    api.handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
        turn_id: "turn-pause",
    });
    assert.equal(turn.finalized, true);
    assert.equal(api.isCeoPausedTurnId("web:test", "turn-pause"), true);

    // 暂停确认之后才到的正文增量：不许再建一个同 turn 的实时回合。
    api.setCreatePendingCeoTurn(() => makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 }));
    api.queueCeoReplyDelta({ turn_id: "turn-pause", source: "user", seq: 1, text: "迟到的正文" });
    api.flushCeoReplyDeltaBuffers();

    assert.equal(S.ceoPendingTurns.length, 0);
    assert.equal(api.ceoHistoryEditBusyReason(), "");
});

test("暂停确认后迟到的在飞快照不得写回运行态", () => {
    const api = loadApp();
    const { S } = api;
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    const turn = makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 });
    turn.turnId = "turn-pause";
    S.ceoPendingTurns = [turn];

    api.handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
        turn_id: "turn-pause",
    });
    api.setCreatePendingCeoTurn(() => makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 }));

    const patched = api.patchCeoInflightTurn({
        source: "user",
        turn_id: "turn-pause",
        status: "running",
        assistant_text: "迟到的快照",
    }, { sessionId: "web:test", cacheField: "inflight_turn" });

    assert.equal(patched, false);
    assert.equal(S.ceoPendingTurns.length, 0);
    assert.equal(api.ceoHistoryEditBusyReason(), "");
});

test("暂停确认后迟到的思维链帧不得重建实时回合", () => {
    const api = loadApp();
    const { S } = api;
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    const turn = makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 });
    turn.turnId = "turn-pause";
    S.ceoPendingTurns = [turn];

    api.handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
        turn_id: "turn-pause",
    });
    api.setCreatePendingCeoTurn(() => makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 }));

    const applied = api.applyCeoReasoningDelta({
        turn_id: "turn-pause",
        source: "user",
        delta: "迟到的思维链",
        seq: 1,
    });

    assert.equal(applied, false);
    assert.equal(S.ceoPendingTurns.length, 0);
});

test("恢复确认清掉暂停账，同一回合的后续帧重新放行", () => {
    const api = loadApp();
    const { S } = api;
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    const turn = makeTurn({ text: PROCESSING_LABEL, source: "user", steps: 1 });
    turn.turnId = "turn-pause";
    S.ceoPendingTurns = [turn];

    api.handleCeoControlAck({
        action: "pause",
        accepted: true,
        source: "user",
        turn_id: "turn-pause",
    });
    assert.equal(api.isCeoPausedTurnId("web:test", "turn-pause"), true);

    api.handleCeoControlAck({ action: "resume", accepted: true });
    assert.equal(api.isCeoPausedTurnId("web:test", "turn-pause"), false);
});

