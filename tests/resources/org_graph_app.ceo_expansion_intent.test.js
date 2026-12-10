const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 回合展开意图层（B 方案）契约：
// 展开态不再是「DOM 现场」，而是按 turnId 存的用户意图；重建时先画默认值，再按意图覆盖。
// 覆盖：首帧保留、用户点开分组、用户收起默认展开的末组、程序恢复不落意图。

const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.tagName = "DIV";
        this.hidden = false;
        this.open = false;
        this.textContent = "";
        this.className = "";
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this._innerHTML = "";
        this._selectors = {};
        this._selectorLists = {};
        this._children = [];
        this.classList = {
            add: (...names) => {
                const set = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                names.forEach((name) => set.add(String(name)));
                this.className = [...set].join(" ");
            },
            remove: (...names) => {
                const drop = new Set(names.map((name) => String(name)));
                this.className = String(this.className || "").split(/\s+/).filter((name) => name && !drop.has(name)).join(" ");
            },
            contains: (name) => String(this.className || "").split(/\s+/).includes(String(name)),
            toggle: (name, force) => {
                const has = String(this.className || "").split(/\s+/).includes(String(name));
                const next = force === undefined ? !has : !!force;
                if (next && !has) this.classList.add(name);
                if (!next && has) this.classList.remove(name);
                return next;
            },
        };
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === "data-ceo-key") this.dataset.ceoKey = String(value);
        if (name === "data-trace-key") this.dataset.traceKey = String(value);
        if (name === "data-round-key") this.dataset.roundKey = String(value);
        if (name === "data-active-tool-key") this.dataset.activeToolKey = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector(selector) {
        return this._selectors[selector] || null;
    }

    querySelectorAll(selector) {
        return this._selectorLists[selector] || [];
    }

    addEventListener() {}

    appendChild(child) {
        this._children.push(child);
        return child;
    }

    remove() {
        this._children = [];
    }

    get children() {
        return this._children;
    }

    get innerHTML() {
        return this._innerHTML;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    replaceChildren(...nodes) {
        this.innerHTML = "";
        this._children.length = 0;
        for (const node of nodes) this.appendChild(node);
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

class StubDocument {
    getElementById() {
        return null;
    }

    createElement() {
        return new StubHTMLElement();
    }

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
    }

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
        getComputedStyle: (node) => ({ overflowY: String(node?.__overflowY || "") }),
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
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = {
            renderCeoTurnsIntoTurn,
            applyCeoToolEventToTurn,
            toggleCeoToolStepOutput,
            ceoLiveToolChips,
            applyCeoExpansionIntent,
            recordFlowExpansion,
            recordStepExpansion,
            recordToolExpansion,
            setExpansionState,
            getTurnExpansion,
            handleCeoExpansionToggle,
            S,
            U,
        };`,
        context
    );
    return context.__testExports;
}

// 真实 DOM 里 innerHTML 重建会把旧节点全部换成新节点；stub 里用 setter 钩子模拟：
// 每次赋值都按渲染产物中的 data-trace-key / data-round-key 重新生成默认态桩节点。
function makeRebuildingListEl() {
    const listEl = new StubHTMLElement();
    Object.defineProperty(listEl, "innerHTML", {
        configurable: true,
        get() {
            return this._innerHTML;
        },
        set(value) {
            this._innerHTML = String(value);
            const html = String(value);
            const traceKeys = [...html.matchAll(/data-trace-key="([^"]*)"/g)].map((match) => match[1]);
            const steps = traceKeys.map((key) => {
                const step = new StubHTMLElement();
                step.dataset.traceKey = key;
                step.open = false;
                return step;
            });
            this._selectorLists[".task-trace-step"] = steps;
            const roundKeys = [...html.matchAll(/data-round-key="([^"]*)"/g)].map((match) => match[1]);
            // 账本 chip：意图层按 tool_call_id 认它，桩要把 key 与 id 都带上。
            const chipTags = [...html.matchAll(/<button[^>]*class="[^"]*task-trace-round-chip[^"]*"[^>]*>/g)]
                .map((match) => match[0]);
            const chips = chipTags.map((tag) => {
                const chip = new StubHTMLElement();
                const key = /data-tool-key="([^"]*)"/.exec(tag);
                const callId = /data-tool-call-id="([^"]*)"/.exec(tag);
                chip.dataset.toolKey = key ? key[1] : "";
                chip.dataset.toolCallId = callId ? callId[1] : "";
                // 桩里补一条最近组链：ensureExpansionVisible 要沿着它判断宿主是否被折起。
                chip.closest = (selector) => (selector === ".task-trace-step" ? (steps[0] || null) : null);
                return chip;
            });
            this._selectorLists[".task-trace-round-tools"] = roundKeys.map((roundKey) => {
                const host = new StubHTMLElement();
                host.dataset.roundKey = roundKey;
                host.dataset.activeToolKey = "";
                host.closest = () => null;
                host._selectorLists[".task-trace-round-chip"] = chips;
                return host;
            });
        },
    });
    return listEl;
}

function makeTurn({ turnId = "turn-a", flowOpen = false } = {}) {
    return {
        turnId,
        textEl: new StubHTMLElement(),
        flowEl: { hidden: true, open: flowOpen },
        metaEl: { textContent: "" },
        listEl: makeRebuildingListEl(),
        footerEl: { hidden: true },
        toggleEl: { textContent: "", setAttribute() {} },
        el: new StubHTMLElement(),
    };
}

function turnFixture(seq, { withTools = false } = {}) {
    return {
        seq,
        turn_id: `turn-${seq}`,
        text: withTools ? `goal ${seq}` : `旁白 ${seq}`,
        created_at: "",
        status: "completed",
        tools: withTools
            ? [{ tool_call_id: "call-1", tool_name: "filesystem", status: "success", output_text: "ok" }]
            : [],
    };
}

test("首帧渲染保留用户在账本帧到达前展开的执行流程", () => {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    const turn = makeTurn();
    // 用户在第一条工具帧之后就点开了流程框；此时还没有任何账本渲染过。
    api.recordFlowExpansion(turn, true);
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);
    assert.equal(turn.flowEl.open, true, "首帧渲染不得把用户展开的流程框折回去");
});

test("用户点开的分组在后续重建后保持展开，新分组默认折叠", () => {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    const turn = makeTurn();
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);
    api.recordStepExpansion(turn, "turn:1", true);

    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true }), turnFixture(2)]);

    const steps = turn.listEl.querySelectorAll(".task-trace-step");
    const group1 = steps.find((step) => step.dataset.traceKey === "turn:1");
    const group2 = steps.find((step) => step.dataset.traceKey === "turn:2");
    assert.equal(group1.open, true, "用户点开的分组必须保持展开");
    assert.equal(group2.open, false, "新分组保持默认折叠");
});

test("用户先展开再收起的分组在重建后保持收起", () => {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    const turn = makeTurn();
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);

    api.recordStepExpansion(turn, "turn:1", true);
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);
    assert.equal(turn.listEl.querySelectorAll(".task-trace-step")[0].open, true);

    api.recordStepExpansion(turn, "turn:1", false);
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);

    assert.equal(
        turn.listEl.querySelectorAll(".task-trace-step")[0].open,
        false,
        "用户明确收起的分组不得被后续重建改回展开",
    );
});

test("程序恢复写入的 open 不落意图", () => {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    const turn = makeTurn();
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);
    const step = turn.listEl.querySelectorAll(".task-trace-step")[0];

    api.setExpansionState(step, true);
    api.handleCeoExpansionToggle(turn, step);

    const intent = api.getTurnExpansion(turn);
    assert.equal(intent?.steps?.["turn:1"], undefined, "程序恢复不能写成用户意图");
});

test("没有 turnId 的历史回合按消息 key 保持展开意图", () => {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    const turn = makeTurn({ turnId: "" });
    turn.el.dataset.ceoKey = "m:abc:assistant:0";

    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);
    api.recordStepExpansion(turn, "turn:1", true);
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);

    assert.equal(
        turn.listEl.querySelectorAll(".task-trace-step")[0].open,
        true,
        "历史回合没有 turnId 时要用消息 key 兜底",
    );
});

test("在飞 chip 点开后整帧重建仍保持展开", () => {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    const turn = makeTurn();
    api.applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        status: "running",
        kind: "tool_start",
        tool_call_id: "call-live-1",
        arguments_text: "exec (purpose=probe)",
        source: "user",
    });
    const chip = api.ceoLiveToolChips(turn)[0];
    assert.ok(chip, "工具帧要落到条带里");
    api.toggleCeoToolStepOutput(chip);
    assert.equal(chip.dataset.outputExpanded, "true");

    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);

    const again = api.ceoLiveToolChips(turn)[0];
    assert.equal(again.dataset.outputExpanded, "true", "在飞 chip 的展开态必须跨重建保持");
});

test("账本条带按 tool_call_id 恢复用户点开的 chip，并打开宿主", () => {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    const turn = makeTurn();
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);

    api.recordToolExpansion(turn, "call-1", true);
    api.renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);

    const host = turn.listEl.querySelectorAll(".task-trace-round-tools")[0];
    assert.equal(host.dataset.activeToolKey, "turn:1:tool:call-1", "按调用 id 找回账本 chip");
    const step = turn.listEl.querySelectorAll(".task-trace-step")[0];
    assert.equal(step.open, true, "宿主组要跟着打开，面板才看得见");
    assert.equal(turn.flowEl.open, true, "流程框没有用户表态时也要为可见性临时打开");
});
