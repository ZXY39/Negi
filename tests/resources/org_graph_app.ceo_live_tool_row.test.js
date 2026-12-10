const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 在飞工具行与普通工具同一副面孔：只有转圈图标 + 原始工具名，不套中文别名、
// 不挂“已运行 N 秒”；本轮总时长只由流程头部秒数表达。

const APP_CODE = readFrontendSources(["app"]).join("\n");
// 实时行的标题与账本工具卡共用 tasks/node-detail.js 里的 toolDisplayTitle /
// normalizeToolPurposeText（exec 带 purpose 时只画动机那一条），所以这里要连 task_view 一起装。
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
const CSS = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8").replace(/\r\n/g, "\n");

const LIVE_ROW_SELECTORS = [
    ".interaction-step-title",
    ".interaction-step-started",
    ".interaction-step-status",
    ".tool-status-icon",
    ".interaction-step-kind",
    ".interaction-step-detail",
];

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.children = [];
        this.hidden = false;
        this.textContent = "";
        this.parentElement = null;
        this._innerHTML = "";
        this._selectors = new Map();
        this.classList = {
            add() {},
            remove() {},
            toggle() {},
            contains() { return false; },
        };
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
        LIVE_ROW_SELECTORS.forEach((selector) => {
            const el = new StubHTMLElement();
            el.className = selector;
            this._selectors.set(selector, el);
        });
    }

    get innerHTML() {
        return this._innerHTML;
    }

    querySelector(selector) {
        return this._selectors.get(selector) || null;
    }

    querySelectorAll() {
        return [];
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

    addEventListener() {}

    remove() {
        this.removed = true;
        this.parentElement = null;
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}

class StubDocument {
    getElementById() { return null; }
    createElement() { return new StubHTMLElement(); }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    addEventListener() {}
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
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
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
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { ceoFriendlyToolName, applyCeoToolEventToTurn, resolveCeoToolEventStatus, toggleCeoToolStepOutput, setCeoToolStepOutput, syncPendingLedgerPanelKeys, activatePendingLedgerToolPanels, ceoLiveToolStepHost, HTMLElement };`,
        context
    );
    return context.__testExports;
}

function makeTurn() {
    return {
        listEl: new StubHTMLElement(),
        flowEl: { hidden: true },
        metaEl: new StubHTMLElement(),
        footerEl: null,
        toggleEl: null,
        steps: 0,
        hasError: false,
        liveToolStepsEl: null,
        lastExecutionTraceSummary: null,
        railTurns: [],
    };
}

test("exec keeps its raw tool id, same as ordinary tools", () => {
    const { ceoFriendlyToolName } = loadApp();

    assert.equal(ceoFriendlyToolName("exec"), "exec");
    assert.equal(ceoFriendlyToolName("read_file"), "read_file");
    // 其他中文别名不受影响。
    assert.equal(ceoFriendlyToolName("skill-installer"), "技能安装");
});

test("live tool row renders icon + raw name only, with no elapsed-time badge", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        status: "running",
        kind: "tool_start",
        tool_call_id: "call_live_1",
        timestamp: new Date().toISOString(),
    });

    assert.ok(item, "live row should be created");
    assert.equal(item.dataset.toolName, "exec");
    assert.equal(item.querySelector(".interaction-step-title").textContent, "exec");
    assert.doesNotMatch(item.innerHTML, /interaction-step-runtime/);
    assert.doesNotMatch(item.innerHTML, /已运行/);
    assert.equal(item.querySelector(".interaction-step-runtime"), null);
    // 与账本里的工具卡同一颗前置状态图标：运行中是转圈。
    const icon = item.querySelector(".tool-status-icon");
    assert.equal(icon.className, "tool-status-icon is-running");
    assert.match(icon.innerHTML, /data-lucide="loader"/);
});

test("a finished live tool flips the same row to the check icon", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();
    const base = {
        tool_name: "exec",
        tool_call_id: "call_live_1",
        timestamp: new Date().toISOString(),
    };

    applyCeoToolEventToTurn(turn, { ...base, status: "running", kind: "tool_start" });
    const item = applyCeoToolEventToTurn(turn, { ...base, status: "success", kind: "tool_end", output_text: "ok" });

    assert.equal(item.dataset.stepState, "success");
    assert.equal(item.querySelector(".interaction-step-title").textContent, "exec");
    const icon = item.querySelector(".tool-status-icon");
    assert.equal(icon.className, "tool-status-icon is-success");
    assert.match(icon.innerHTML, /data-lucide="check"/);
});

test("a failed exec frame keeps the alert icon its ledger row will draw", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_live_err",
        timestamp: new Date().toISOString(),
        status: "error",
        kind: "tool_end",
        text: '{"status": "error", "exit_code": 1, "head_preview": "STDERR: boom"}',
    });

    assert.equal(item.dataset.stepState, "error");
    const icon = item.querySelector(".tool-status-icon");
    assert.equal(icon.className, "tool-status-icon is-error");
    assert.match(icon.innerHTML, /data-lucide="alert-circle"/);
});

test("the live row does not judge failure from the result text a second time", () => {
    // 成败只读帧上那颗 status（执行侧按唯一判据算出，与账本同一源）。
    // 在飞行的文本面再扫一遍失败词，会和账本卡片分叉：一次成功的任务取消
    // （正文写 "stopped"）当场画感叹号，下一帧被 √ 顶掉。
    const { resolveCeoToolEventStatus } = loadApp();

    assert.equal(
        resolveCeoToolEventStatus({
            status: "success",
            text: '{"status": "stopped", "task_id": "task:a"}',
        }),
        "success",
    );
    assert.equal(
        resolveCeoToolEventStatus({
            status: "running",
            text: '{"status": "background_running", "job_id": "tooljob:1"}',
        }),
        "running",
    );
});

test("stylesheets give live rows the tool-card shape, not the rail", () => {
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step-runtime/);

    // 在飞行不画轨道：灰竖线与 16px 缩进都要归零，图标才能和上方工具卡同列。
    const item = /\.task-trace-live-steps \.interaction-step\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(item, "live item override not found");
    assert.match(item[1], /padding:\s*0;/);
    assert.match(item[1], /border-left:\s*0;/);
    assert.match(item[1], /flex:\s*0 0 auto;/);

    // 与 chip 同尺寸：3px 8px 内边距、8px 图标到名字的间距；block 级 flex +
    // line-height normal 让行高与按钮里的 chip 完全一致。
    const header = /\.task-trace-live-steps \.interaction-step-header\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(header, "live header rule not found");
    assert.match(header[1], /display:\s*flex;/);
    assert.match(header[1], /gap:\s*8px;/);
    assert.match(header[1], /padding:\s*3px 8px;/);
    assert.match(header[1], /line-height:\s*normal;/);

    const container = /\.task-trace-live-steps\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(container, "live container rule not found");
    assert.match(container[1], /display:\s*flex/);
    // 2026-12-09 起实时行纵向逐行：同批并行调用也各占一行，不再横向挤成一条带子。
    assert.match(container[1], /flex-direction:\s*column;/);
    assert.match(container[1], /gap:\s*0;/);
    assert.doesNotMatch(container[1], /flex-wrap:\s*nowrap;/);
    assert.match(container[1], /margin-left:\s*-8px;/);
});

// 在飞行与正式轮次工具卡必须落在同一条竖轴上，否则工具一进账本就换列。
// 轴位 = 列表 6 + 条目 4 + 正文列 22；缺了组卡的那两层要自己补回来。

test("a live row hung straight on the list keeps the tool column", () => {
    const orphan = /\.interaction-flow-list > \.task-trace-live-steps\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(orphan, "orphan live-row indent rule not found");
    assert.match(orphan[1], /padding-left:\s*calc\(4px \+ 16px \+ 6px\);/);
});

test("the flow list carries its trace-list padding from creation", () => {
    // 少了这个类，列表自身的左内边距是 16 而不是 6：第一轮在飞时整行偏右 10px，
    // 账本一落又跳回 6，同一颗图标在回合里换两次列。
    assert.match(APP_CODE, /class="interaction-flow-list task-trace-list"/);
});

test("the usage row sits beside the placeholder arc while the turn is loading", () => {
    const rule = /\.ceo-turn-content:has\(> \.assistant-text\.assistant-text-loading\)\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(rule, "loading-state grid rule not found");
    assert.match(rule[1], /display:\s*grid/);
    assert.match(rule[1], /grid-template-columns:\s*max-content minmax\(0, 1fr\)/);
    assert.match(rule[1], /align-items:\s*center/);

    const arc = /\.ceo-turn-content:has\(> \.assistant-text\.assistant-text-loading\)\s*>\s*\.assistant-text-loading\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(arc, "arc column rule not found");
    assert.match(arc[1], /grid-column:\s*1;/);

    const meta = /\.ceo-turn-content:has\(> \.assistant-text\.assistant-text-loading\)\s*>\s*\.ceo-turn-meta\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(meta, "meta column rule not found");
    assert.match(meta[1], /grid-column:\s*2;/);

    // 流程框与思考行仍通栏，不被挤进第二列。
    const wide = /\.ceo-turn-content:has\(> \.assistant-text\.assistant-text-loading\)\s*>\s*:not\(\.assistant-text-loading\):not\(\.ceo-turn-meta\)\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(wide, "full-width rule not found");
    assert.match(wide[1], /grid-column:\s*1 \/ -1;/);
});

// 结果不再常驻行下：同批并行工具挤在一条 nowrap 条带里，预览会把兄弟行推出可视区、
// 还会让条带高度随帧跳动。输出收进与账本工具卡同形的「参数 / 工具输出」面板。
function makePanelFixture({
    detailText = "",
    argumentsText = "",
    stepState = "running",
    expanded = false,
    startedAt = "",
    finishedAt = "",
} = {}) {
    const item = new StubHTMLElement();
    const panel = new StubHTMLElement();
    const argumentsField = new StubHTMLElement();
    const argumentsLabel = new StubHTMLElement();
    const argumentsCode = new StubHTMLElement();
    const outputField = new StubHTMLElement();
    const outputLabel = new StubHTMLElement();
    const outputCode = new StubHTMLElement();
    argumentsField.querySelector = (selector) => (
        selector === ".task-trace-label" ? argumentsLabel
            : selector === ".task-trace-code" ? argumentsCode
                : null
    );
    outputField.querySelector = (selector) => (
        selector === ".task-trace-label" ? outputLabel
            : selector === ".task-trace-code" ? outputCode
                : null
    );
    panel.querySelector = (selector) => (
        selector === ".live-tool-field-arguments" ? argumentsField
            : selector === ".live-tool-field-output" ? outputField
                : null
    );
    item.querySelector = (selector) => (
        selector === ".interaction-step-detail" ? panel : null
    );
    item.dataset.detailText = detailText;
    item.dataset.argumentsText = argumentsText;
    item.dataset.stepState = stepState;
    item.dataset.outputExpanded = expanded ? "true" : "false";
    if (startedAt) item.dataset.startedAt = startedAt;
    if (finishedAt) item.dataset.finishedAt = finishedAt;
    return { item, panel, argumentsLabel, argumentsCode, outputLabel, outputCode };
}

test("the live row ships the ledger-shaped panel and keeps it closed", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_live_collapsed",
        timestamp: new Date().toISOString(),
        status: "running",
        kind: "tool_start",
        arguments_text: "exec (command=dir, purpose=list files)",
    });

    assert.doesNotMatch(item.innerHTML, /interaction-step-preview/);
    assert.match(item.innerHTML, /class="interaction-step-detail task-trace-round-panel"/);
    assert.match(item.innerHTML, /live-tool-field-arguments/);
    assert.match(item.innerHTML, /live-tool-field-output/);
    assert.match(item.innerHTML, /data-empty-text="正在等待输出"/);
    assert.equal(item.querySelector(".interaction-step-detail").hidden, true);
    assert.equal(item.dataset.outputExpanded, "false");
    assert.match(item.dataset.argumentsText, /command=dir/);
});

test("opening a running row fills the panel with arguments and the waiting output", () => {
    const { setCeoToolStepOutput, toggleCeoToolStepOutput } = loadApp();
    const fixture = makePanelFixture({
        argumentsText: "exec (command=dir, purpose=list files)",
        stepState: "running",
        startedAt: "2026-12-07T03:00:25.000Z",
    });
    setCeoToolStepOutput(fixture.item, "");

    toggleCeoToolStepOutput(fixture.item);

    assert.equal(fixture.item.dataset.outputExpanded, "true");
    assert.equal(fixture.panel.hidden, false);
    assert.match(fixture.argumentsLabel.textContent, /^参数 · 开始 /);
    assert.match(fixture.argumentsCode.textContent, /command=dir/);
    assert.equal(fixture.outputLabel.textContent, "工具输出");
    assert.equal(fixture.outputCode.textContent, "正在等待输出");
});

test("a finished row shows the result and the finish time inside the panel", () => {
    const { setCeoToolStepOutput, toggleCeoToolStepOutput } = loadApp();
    const fixture = makePanelFixture({
        argumentsText: "filesystem_edit (path=C:/temp/ceo/text)",
        stepState: "success",
        startedAt: "2026-12-07T03:00:25.000Z",
        finishedAt: "2026-12-07T03:00:27.000Z",
    });
    setCeoToolStepOutput(fixture.item, "Successfully edited C:/temp/ceo/text");

    assert.equal(fixture.panel.hidden, true);

    toggleCeoToolStepOutput(fixture.item);

    assert.equal(fixture.panel.hidden, false);
    assert.match(fixture.outputLabel.textContent, /^工具输出 · 结束 /);
    assert.match(fixture.outputCode.textContent, /Successfully edited/);
});

test("the live row header carries the click-to-expand affordance", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();
    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_live_affordance",
        timestamp: new Date().toISOString(),
        status: "running",
        kind: "tool_start",
    });

    // 整行就是展开入口：不画右侧三角，也不挂其他展开钮。
    assert.match(item.innerHTML, /class="interaction-step-header" role="button"/);
    assert.doesNotMatch(item.innerHTML, /interaction-step-disclosure/);
});

test("the opened area spans the strip and is the ledger panel", () => {
    const expandedRule = /\.task-trace-live-steps \.interaction-step\.is-output-expanded\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(expandedRule, "expanded live row rule not found");
    // 纵向列里用宽度铺满；横向 flex 的 `flex: 1 1 100%` 在 column 下会误解成高度。
    assert.match(expandedRule[1], /width:\s*100%;/);
    assert.doesNotMatch(expandedRule[1], /flex:\s*1 1 100%/);

    // 面板外层不再自己封顶滚动：参数与工具输出两个代码框各自封顶。
    const detailRule = /\.task-trace-live-steps \.interaction-step-detail\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(detailRule, "live detail rule not found");
    assert.match(detailRule[1], /width:\s*100%;/);
    assert.match(detailRule[1], /max-height:\s*none;/);
    assert.match(detailRule[1], /overflow:\s*visible;/);

    // 预览规则整体退役：行下不再有第二个文本面。
    assert.doesNotMatch(CSS, /\.interaction-step-preview\s*\{/);
    // 头部复制钮随行下预览一起退役：复制入口在面板的两个字段里。
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step-copy\s*\{/);
});

// 用户点开的实时行面板在「行退场、账本接手」这一跳不能折回去：行被补丁帧摘掉后，
// 账本里同一次调用的 chip 要按先前点开的状态激活面板。
function ledgerHandoffTurn(callId = "call_patch", expanded = "true") {
    const row = new StubHTMLElement();
    row.dataset.toolCallId = callId;
    row.dataset.outputExpanded = expanded;
    const liveHost = { children: [row] };
    const chip = new StubHTMLElement();
    chip.dataset.toolCallId = `${callId}|fc_1`;
    chip.dataset.toolKey = `round:tool:${callId}|fc_1`;
    const panel = new StubHTMLElement();
    panel.dataset.toolKey = chip.dataset.toolKey;
    panel.hidden = true;
    const roundHost = new StubHTMLElement();
    roundHost.querySelectorAll = (selector) => (
        selector === ".task-trace-round-chip" ? [chip]
            : selector === ".task-trace-round-panel" ? [panel]
                : []
    );
    const listEl = new StubHTMLElement();
    listEl.querySelectorAll = (selector) => (selector === ".task-trace-round-tools" ? [roundHost] : []);
    return { turn: { liveToolStepsEl: liveHost, listEl }, liveHost, row, chip, panel };
}

test("an expanded live row hands its panel over to the ledger chip", () => {
    const { syncPendingLedgerPanelKeys, activatePendingLedgerToolPanels } = loadApp();
    const { turn, liveHost, panel } = ledgerHandoffTurn();

    const pending = syncPendingLedgerPanelKeys(turn);
    assert.deepEqual([...pending], ["call_patch"]);

    // 账本帧：实时行被摘掉之后才渲染 chip 面板。
    liveHost.children.length = 0;

    activatePendingLedgerToolPanels(turn);

    assert.equal(panel.hidden, false);
    assert.equal(pending.size, 0);
});

test("collapsing the live row before the ledger frame keeps the ledger panel closed", () => {
    const { syncPendingLedgerPanelKeys, activatePendingLedgerToolPanels } = loadApp();
    const { turn, liveHost, row, panel } = ledgerHandoffTurn();

    const pending = syncPendingLedgerPanelKeys(turn);
    assert.deepEqual([...pending], ["call_patch"]);

    row.dataset.outputExpanded = "false";
    syncPendingLedgerPanelKeys(turn);
    liveHost.children.length = 0;

    activatePendingLedgerToolPanels(turn);

    assert.equal(panel.hidden, true);
    assert.equal(pending.size, 0);
});

test("同批工具行在账本带来新组后仍留在开启批次时那一组，不搬家", () => {
    const { ceoLiveToolStepHost } = loadApp();
    const turn = makeTurn();
    const body0 = new StubHTMLElement();
    const body1 = new StubHTMLElement();
    const step0 = new StubHTMLElement();
    step0.querySelector = (selector) => (selector === ".task-trace-body" ? body0 : null);
    const step1 = new StubHTMLElement();
    step1.querySelector = (selector) => (selector === ".task-trace-body" ? body1 : null);
    const steps = [step0];
    turn.listEl.querySelectorAll = (selector) => (selector === ".task-trace-step" ? steps : []);

    turn.liveToolBatchOpen = true;
    const host = ceoLiveToolStepHost(turn);
    assert.equal(host.parentElement, body0);

    // 账本帧带来第二个组：批次没结束，行不能跟着「最后一组」搬过去
    steps.push(step1);
    ceoLiveToolStepHost(turn);
    assert.equal(host.parentElement, body0);
});

test("批次关闭后新一批工具行挂到当前最后一组", () => {
    const { ceoLiveToolStepHost } = loadApp();
    const turn = makeTurn();
    const body0 = new StubHTMLElement();
    const body1 = new StubHTMLElement();
    const step0 = new StubHTMLElement();
    step0.querySelector = (selector) => (selector === ".task-trace-body" ? body0 : null);
    const step1 = new StubHTMLElement();
    step1.querySelector = (selector) => (selector === ".task-trace-body" ? body1 : null);
    const steps = [step0];
    turn.listEl.querySelectorAll = (selector) => (selector === ".task-trace-step" ? steps : []);

    turn.liveToolBatchOpen = true;
    const host = ceoLiveToolStepHost(turn);
    assert.equal(host.parentElement, body0);

    steps.push(step1);
    turn.liveToolBatchOpen = false;
    turn.liveToolBatchGroupIndex = null;
    ceoLiveToolStepHost(turn);
    assert.equal(host.parentElement, body1);
});

test("账本在工具跑完前接手时，终态帧仍把实时行翻成完成", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();
    const base = {
        tool_name: "exec",
        tool_call_id: "call_late_end",
        timestamp: new Date().toISOString(),
    };

    const running = applyCeoToolEventToTurn(turn, { ...base, status: "running", kind: "tool_start" });
    assert.equal(running.dataset.stepState, "running");

    // 工具还在跑，账本补丁先到：这次调用已经进了 lastExecutionTraceSummary。
    turn.lastExecutionTraceSummary = {
        turns: [{ tools: [{ tool_name: "exec", tool_call_id: "call_late_end" }] }],
    };

    const item = applyCeoToolEventToTurn(turn, { ...base, status: "success", kind: "tool_end", output_text: "ok" });
    assert.ok(item, "终态帧要更新已存在的实时行，不能被账本判据整帧丢掉");
    assert.equal(item.dataset.stepState, "success");
});

test("账本已画过这次调用时，开跑帧仍要建出带 purpose 与参数的实时行", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();
    turn.lastExecutionTraceSummary = {
        turns: [{ tools: [{ tool_name: "exec", tool_call_id: "call_committed_start" }] }],
    };

    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_committed_start",
        status: "running",
        kind: "tool_start",
        tool_purpose: "Check pytest availability",
        arguments_text: "exec (command=python -c ...)",
        timestamp: new Date().toISOString(),
    });

    assert.ok(item, "开跑帧不能因为账本已经画过就丢掉——purpose 与参数只有这一帧带");
    assert.equal(item.dataset.toolPurpose, "Check pytest availability");
    assert.equal(item.dataset.argumentsText, "exec (command=python -c ...)");
    assert.equal(item.querySelector(".interaction-step-title").textContent, "Check pytest availability");
});

test("arguments_path 让实时行显示真实扩展名，完整参数仍按 tool_call_id 回取", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "filesystem_edit",
        tool_call_id: "call_edit_path",
        status: "running",
        kind: "tool_start",
        text: "filesystem_edit (new_text=..., old_text=..., path=C:\\Users\\...",
        arguments_text: "filesystem_edit (new_text=..., old_text=..., path=C:\\Users\\...",
        arguments_path: "C:/x/app.py",
        timestamp: new Date().toISOString(),
    });

    assert.equal(item.querySelector(".interaction-step-title").textContent, "编辑 PY 文件");
    assert.equal(item.dataset.argumentsPath, "C:/x/app.py");
    // 文件类工具不再显示 √/！/loader，只留类型图标；状态由颜色表达。
    assert.equal(item.querySelector(".tool-status-icon").hidden, true);
    const kindEl = item.querySelector(".interaction-step-kind");
    assert.equal(kindEl.hidden, false);
    assert.ok(kindEl.innerHTML.includes("pencil"));
    // 参数框不再塞完整参数，只保留截断 hint；展开时才按 tool_call_id 回取。
    assert.equal(item.dataset.argumentsText, "filesystem_edit (new_text=..., old_text=..., path=C:\\Users\\...");

    // 收尾帧不带 arguments_path：标题不许退回「编辑文件」，路径要沿用到落地。
    const finished = applyCeoToolEventToTurn(turn, {
        tool_name: "filesystem_edit",
        tool_call_id: "call_edit_path",
        status: "success",
        kind: "tool_end",
        output_text: "ok",
        timestamp: new Date().toISOString(),
    });
    assert.ok(finished, "终态帧要更新同一条实时行");
    assert.equal(finished.querySelector(".interaction-step-title").textContent, "编辑 PY 文件");
    assert.equal(finished.dataset.argumentsPath, "C:/x/app.py");
});
