const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 工具输出框滚动位置保持:用户在回翻输出时,新输出/每秒时长刷新/整段重建都不得
// 把他正在读的位置清零。覆盖三处:setCeoToolStepOutput 的原位文本同步、
// hydrate 的填充、以及 renderCeoStageTraceIntoTurn 整段重建的嵌套滚动还原。

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}
class StubButtonElement extends StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.tagName = "DIV";
        this.className = "";
        this.hidden = false;
        this.open = false;
        this._text = "";
        this.dataset = {};
        this.attributes = {};
        this.children = [];
        this._scrollTop = 0;
        this._scrollResetCount = 0;
        this._maxScrollTop = Number.POSITIVE_INFINITY;
        this._qs = {};
        this._qsAll = {};
        this.classList = {
            add: () => {},
            remove: () => {},
            contains: (name) => String(this.className || "").split(/\s+/).includes(String(name || "")),
            toggle: () => {},
        };
        this.style = {};
    }

    // 真实浏览器语义:重写 textContent 会替换子节点、内容高度瞬间塌陷,滚动位置随之归零。
    get textContent() {
        return this._text === undefined ? "" : this._text;
    }

    set textContent(value) {
        this._text = String(value ?? "");
        this._scrollTop = 0;
    }

    get scrollTop() {
        return Number(this._scrollTop || 0);
    }

    set scrollTop(value) {
        const numeric = Number(value);
        const next = Number.isFinite(numeric) ? Math.max(0, numeric) : 0;
        this._scrollTop = Math.min(next, this._maxScrollTop);
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === "data-trace-key") this.dataset.traceKey = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector(selector) {
        return this._qs[selector] || null;
    }

    querySelectorAll(selector) {
        if (this._qsAll[selector]) return this._qsAll[selector];
        // 生产侧的选择器是一串类名/标签名，按 token 匹配即可，不必在用例里抄整串。
        const tokens = String(selector || "").split(",")
            .map((part) => part.trim())
            .filter(Boolean);
        const out = [];
        const walk = (node) => {
            node.children.forEach((child) => {
                const own = `${String(child.className || "")} ${String(child.tagName || "").toLowerCase()}`.split(/\s+/).filter(Boolean);
                if (tokens.some((token) => own.includes(token.replace(/^\./, "")))) out.push(child);
                walk(child);
            });
        };
        walk(this);
        return out;
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }
}

// 输出框自身:封顶 max-height + overflow auto 的滚动容器。
class ScrollBox extends StubHTMLElement {
    constructor(className = "") {
        super();
        this.className = className;
    }

    scrollTo(top) {
        this._scrollTop = Math.min(Math.max(0, Number(top) || 0), this._maxScrollTop);
    }
}

// 实时行的展开面板：外层 .interaction-step-detail 只做容器，参数/工具输出各是一个
// 封顶滚动代码框；刷新/新输出时不得把用户正在读的输出框位置清零。
function makeToolStep({ detailText = "", expanded = true, scrollTop = 0 } = {}) {
    const item = new StubHTMLElement();
    const panel = new StubHTMLElement();
    const argumentsField = new StubHTMLElement();
    const outputField = new StubHTMLElement();
    const outputCode = new ScrollBox("code-block task-trace-code task-trace-output-value");
    outputCode.scrollTo(scrollTop);
    argumentsField.querySelector = () => null;
    outputField.querySelector = (selector) => (selector === ".task-trace-code" ? outputCode : null);
    panel.querySelector = (selector) => (
        selector === ".live-tool-field-arguments" ? argumentsField
            : selector === ".live-tool-field-output" ? outputField
                : null
    );
    item.querySelector = (selector) => (
        selector === ".interaction-step-detail" ? panel : null
    );
    item.dataset.detailText = detailText;
    item.dataset.outputExpanded = expanded ? "true" : "false";
    item.__els = { panel, outputCode };
    return item;
}

const LONG_OUTPUT = ["line 1", "line 2", "line 3", "line 4", "line 5"].join("\n");

// 滚动偏移按事件记：桩件要真的派发一次 scroll，捕获才读得到位置。
const documentListeners = {};

function dispatchScroll(node) {
    (documentListeners.scroll || []).forEach((handler) => handler({ target: node }));
}

function makeTraceStep({ traceKey = "", traceScrollTop = 0, detailScrollTop = 0, traceScrollLeft = 0 } = {}) {
    const step = new StubHTMLElement();
    step.dataset.traceKey = traceKey;
    const code = new ScrollBox("code-block task-trace-code");
    code.scrollTo(traceScrollTop);
    code.scrollLeft = traceScrollLeft;
    const detail = new ScrollBox("interaction-step-detail");
    detail.scrollTo(detailScrollTop);
    dispatchScroll(code);
    dispatchScroll(detail);
    // 文档顺序:d 类(interaction-step-detail)与 c 类(task-trace-code)各自按出现次序编号。
    step.appendChild(detail);
    step.appendChild(code);
    step._qsAll[".interaction-step-detail, .task-trace-code"] = [detail, code];
    step.__els = { detail, code };
    return step;
}

function loadApp() {
    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        structuredClone: global.structuredClone,
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: {
            getElementById: () => null,
            querySelector: () => null,
            querySelectorAll: () => [],
            createElement: () => new StubHTMLElement(),
            addEventListener: (type, handler) => { (documentListeners[type] ||= []).push(handler); },
        },
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubButtonElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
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
        `${APP_CODE}\nthis.__testExports = { setCeoToolStepOutput, setTextContentPreservingScroll, captureCeoTurnScrolls, applyCeoTurnScrolls };`,
        context
    );
    return context.__testExports;
}

test("同一份输出重复同步时不重置滚动位置", () => {
    const api = loadApp();
    const item = makeToolStep({ detailText: LONG_OUTPUT, scrollTop: 40 });
    const { outputCode } = item.__els;

    api.setCeoToolStepOutput(item, LONG_OUTPUT);

    assert.equal(outputCode.scrollTop, 40);
});

test("输出增长时保留用户正在读的位置,不被新输出清零", () => {
    const api = loadApp();
    const item = makeToolStep({ detailText: LONG_OUTPUT, scrollTop: 40 });
    const { outputCode } = item.__els;

    api.setCeoToolStepOutput(item, `${LONG_OUTPUT}\nline 6`);

    assert.equal(outputCode.scrollTop, 40);
    assert.match(outputCode.textContent, /line 6/);
});

test("内容缩短到不足原滚动量时按新内容上限收敛,而不是归零", () => {
    const api = loadApp();
    const item = makeToolStep({ detailText: LONG_OUTPUT, scrollTop: 40 });
    const { outputCode } = item.__els;
    outputCode._maxScrollTop = 8;

    api.setCeoToolStepOutput(item, "只剩两行\n第二行");

    assert.equal(outputCode.scrollTop, 8);
});

test("文本未变时整体跳过写入，折叠态不放出面板", () => {
    const api = loadApp();
    const item = makeToolStep({ detailText: LONG_OUTPUT, expanded: false });
    const { panel, outputCode } = item.__els;

    api.setCeoToolStepOutput(item, LONG_OUTPUT);

    // 行下不再常驻输出：面板整块隐藏，内容仍留在输出框里等展开。
    assert.equal(panel.hidden, true);
    assert.match(outputCode.textContent, /line 5/);

    item.dataset.outputExpanded = "true";
    api.setCeoToolStepOutput(item, LONG_OUTPUT);
    assert.equal(panel.hidden, false);
});

test("整段重建按阶段键还原输出框与阶段代码块的滚动位置", () => {
    const api = loadApp();
    const oldStep = makeTraceStep({
        traceKey: "ceo:stage:s1",
        traceScrollTop: 30,
        detailScrollTop: 55,
        traceScrollLeft: 12,
    });
    const oldTurn = {
        listEl: new StubHTMLElement(),
        flowEl: { open: true },
        lastExecutionTraceSummary: { stages: [{ stage_id: "s1" }] },
    };
    oldTurn.listEl._qsAll[".task-trace-step"] = [oldStep];
    oldTurn.listEl._qsAll[".task-trace-round-tools"] = [];

    const state = api.captureCeoTurnScrolls(oldTurn);
    assert.equal(state["ceo:stage:s1::detail::0"].top, 55);
    assert.equal(state["ceo:stage:s1::code::0"].top, 30);
    assert.equal(state["ceo:stage:s1::code::0"].left, 12);

    const newStep = makeTraceStep({ traceKey: "ceo:stage:s1" });
    const newTurn = { listEl: new StubHTMLElement(), flowEl: { open: false } };
    newTurn.listEl._qsAll[".task-trace-step"] = [newStep];
    newTurn.listEl._qsAll[".task-trace-round-tools"] = [];

    api.applyCeoTurnScrolls(newTurn, state);

    const { detail, code } = newStep.__els;
    assert.equal(detail.scrollTop, 55);
    assert.equal(code.scrollTop, 30);
    assert.equal(code.scrollLeft, 12);
});

test("没有滚动过的输出框不写入状态,避免污染重建快照", () => {
    const api = loadApp();
    const step = makeTraceStep({ traceKey: "ceo:stage:s2" });
    const turn = {
        listEl: new StubHTMLElement(),
        flowEl: { open: true },
        lastExecutionTraceSummary: { stages: [{ stage_id: "s2" }] },
    };
    turn.listEl._qsAll[".task-trace-step"] = [step];
    turn.listEl._qsAll[".task-trace-round-tools"] = [];

    const state = api.captureCeoTurnScrolls(turn);

    assert.deepEqual(Object.keys(state), []);
});