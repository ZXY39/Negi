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
    ".interaction-step-detail",
    ".interaction-step-disclosure",
    ".interaction-step-copy",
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
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { ceoFriendlyToolName, applyCeoToolEventToTurn, resolveCeoToolEventStatus, toggleCeoToolStepOutput, HTMLElement };`,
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
    assert.match(container[1], /flex-wrap:\s*nowrap;/);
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
// 还会让条带高度随帧跳动。输出只在用户点开这一行后出现。
test("the live row keeps no preview line below the chip", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_live_collapsed",
        timestamp: new Date().toISOString(),
        status: "running",
        kind: "tool_start",
    });

    assert.doesNotMatch(item.innerHTML, /interaction-step-preview/);
    assert.equal(item.querySelector(".interaction-step-detail").hidden, true);
    assert.equal(item.dataset.outputExpanded, "false");
});

test("opening a running live row shows the waiting placeholder", () => {
    const { applyCeoToolEventToTurn, toggleCeoToolStepOutput } = loadApp();
    const turn = makeTurn();
    const item = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_live_wait",
        timestamp: new Date().toISOString(),
        status: "running",
        kind: "tool_start",
    });

    toggleCeoToolStepOutput(item);

    const detail = item.querySelector(".interaction-step-detail");
    assert.equal(item.dataset.outputExpanded, "true");
    assert.equal(detail.hidden, false);
    assert.equal(detail.textContent, "正在等待输出");
});

test("a finished live row reveals its result only after opening it", () => {
    const { applyCeoToolEventToTurn, toggleCeoToolStepOutput } = loadApp();
    const turn = makeTurn();
    const base = {
        tool_name: "filesystem_edit",
        tool_call_id: "call_live_done",
        timestamp: new Date().toISOString(),
    };
    applyCeoToolEventToTurn(turn, { ...base, status: "running", kind: "tool_start" });
    const item = applyCeoToolEventToTurn(turn, {
        ...base,
        status: "success",
        kind: "tool_end",
        text: "Successfully edited C:\\temp\\ceo\\text",
    });
    const detail = item.querySelector(".interaction-step-detail");

    assert.equal(detail.hidden, true);
    assert.doesNotMatch(item.innerHTML, /interaction-step-preview/);

    toggleCeoToolStepOutput(item);

    assert.equal(detail.hidden, false);
    assert.match(detail.textContent, /Successfully edited/);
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

    assert.match(item.innerHTML, /class="interaction-step-header" role="button"/);
    assert.match(item.innerHTML, /class="interaction-step-disclosure" aria-expanded="false"/);
});

test("the opened output area spans the strip and wraps long lines", () => {
    const expandedRule = /\.task-trace-live-steps \.interaction-step\.is-output-expanded\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(expandedRule, "expanded live row rule not found");
    assert.match(expandedRule[1], /flex:\s*1 1 100%;/);

    const detailRule = /\.task-trace-live-steps \.interaction-step-detail\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(detailRule, "live detail rule not found");
    assert.match(detailRule[1], /width:\s*100%;/);
    assert.match(detailRule[1], /overflow-wrap:\s*anywhere;/);

    // 预览规则整体退役：行下不再有第二个文本面。
    assert.doesNotMatch(CSS, /\.interaction-step-preview\s*\{/);
});
