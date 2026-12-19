const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 在飞工具与账本工具卡同一副面孔：同一颗 button.task-trace-round-chip，只有转圈图标 +
// 原始工具名；不套中文别名、不挂「已运行 N 秒」；面板挂在条带下方，点开才看输出。

const APP_CODE = readFrontendSources(["app"]).join("\n");
// chip 的标题与图标规则共用 tasks/node-detail.js 里的 toolDisplayTitle /
// normalizeToolPurposeText / toolKindDisplay（exec 带 purpose 时只画动机那一条），
// 所以这里要连 task_view 一起装。
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");

class StubElement {}

function dataKey(name) {
    return name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

// 只实现这些用例要用到的那一层：按 class 找子节点（含后代选择器），append/replace/remove。
class StubHTMLElement extends StubElement {
    constructor(tag = "div") {
        super();
        this.tagName = String(tag).toUpperCase();
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.children = [];
        this.hidden = false;
        this.textContent = "";
        this.className = "";
        this.parentElement = null;
        this._innerHTML = "";
        this._listeners = new Map();
        this.classList = {
            add: (name) => this._setClass(name, true),
            remove: (name) => this._setClass(name, false),
            toggle: (name, force) => this._setClass(name, force === undefined ? !this._hasClass(name) : !!force),
            contains: (name) => this._hasClass(name),
        };
    }

    _tokens() {
        return String(this.className || "").split(/\s+/).filter(Boolean);
    }

    _hasClass(name) {
        return this._tokens().includes(name);
    }

    _setClass(name, on) {
        const tokens = new Set(this._tokens());
        if (on) tokens.add(name);
        else tokens.delete(name);
        this.className = Array.from(tokens).join(" ");
        return on;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    get innerHTML() {
        return this._innerHTML;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (String(name).startsWith("data-")) this.dataset[dataKey(String(name))] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

    insertBefore(child, ref) {
        const index = ref ? this.children.indexOf(ref) : -1;
        child.parentElement = this;
        if (index < 0) this.children.push(child);
        else this.children.splice(index, 0, child);
        return child;
    }

    replaceChild(next, previous) {
        const index = this.children.indexOf(previous);
        if (index < 0) {
            this.children.push(next);
        } else {
            this.children[index] = next;
            previous.parentElement = null;
        }
        next.parentElement = this;
        return previous;
    }

    removeChild(child) {
        const index = this.children.indexOf(child);
        if (index >= 0) this.children.splice(index, 1);
        if (child.parentElement === this) child.parentElement = null;
        return child;
    }

    remove() {
        if (this.parentElement) this.parentElement.removeChild(this);
        this.removed = true;
    }

    _matches(selector) {
        const part = String(selector || "").trim();
        if (!part) return false;
        return part.split(".").filter(Boolean).every((token) => this._hasClass(token));
    }

    _collect(selector) {
        const parts = String(selector || "").trim().split(/\s+/);
        const last = parts[parts.length - 1];
        const ancestors = parts.slice(0, -1);
        const hits = [];
        const walk = (node, matchedAncestors) => {
            (node.children || []).forEach((child) => {
                if (!(child instanceof StubHTMLElement)) return;
                const nextAncestors = matchedAncestors || child._matches(ancestors[0] || "");
                if (child._matches(last) && (matchedAncestors || !ancestors.length)) hits.push(child);
                walk(child, nextAncestors && ancestors.length > 1 ? undefined : null);
            });
        };
        // 简化版后代匹配：只要存在某个祖先命中前面的选择器即可。
        const simple = (node, depth) => {
            (node.children || []).forEach((child) => {
                if (!(child instanceof StubHTMLElement)) return;
                if (child._matches(last)) {
                    let cursor = child.parentElement;
                    let ok = ancestors.length === 0;
                    while (!ok && cursor) {
                        ok = cursor._matches(ancestors[ancestors.length - 1]);
                        cursor = cursor.parentElement;
                    }
                    if (ok) hits.push(child);
                }
                simple(child, depth + 1);
            });
        };
        void walk;
        simple(this, 0);
        return hits;
    }

    querySelector(selector) {
        return this._collect(selector)[0] || null;
    }

    querySelectorAll(selector) {
        return this._collect(selector);
    }

    closest(selector) {
        let node = this;
        while (node) {
            if (node instanceof StubHTMLElement && node._matches(selector)) return node;
            node = node.parentElement;
        }
        return null;
    }

    contains(node) {
        if (node === this) return true;
        return (this.children || []).some((child) => child?.contains?.(node));
    }

    addEventListener(type, handler) {
        if (!this._listeners.has(type)) this._listeners.set(type, []);
        this._listeners.get(type).push(handler);
    }

    fire(type, extra = {}) {
        (this._listeners.get(type) || []).forEach((handler) => handler({ type, target: this, preventDefault() {}, ...extra }));
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}

class StubDocument {
    getElementById() { return null; }
    createElement(tag) {
        const element = String(tag).toLowerCase() === "button" ? new StubHTMLButtonElement("button") : new StubHTMLElement(tag);
        return element;
    }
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
        // 展开 chip 会触发按 call id 回取完整参数；这里给一个空回包，别让异步线抛到用例之外。
        ApiClient: {
            getCeoToolArguments: async () => ({ arguments_text: "" }),
            getCeoToolOutput: async () => ({ output_text: "" }),
            friendlyErrorMessage: (error, fallback) => String(fallback || ""),
        },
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
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { ceoFriendlyToolName, applyCeoToolEventToTurn, resolveCeoToolEventStatus, toggleCeoToolStepOutput, setCeoToolStepOutput, applyCeoExpansionIntent, recordToolExpansion, getTurnExpansion, ceoLiveToolStepHost, ceoLiveToolPanelsHost, ceoToolCallKey, HTMLElement, S };`,
        context
    );
    return context.__testExports;
}

function makeTurn() {
    return {
        listEl: new StubHTMLElement("div"),
        flowEl: { hidden: true },
        metaEl: new StubHTMLElement("div"),
        footerEl: null,
        toggleEl: null,
        steps: 0,
        hasError: false,
        liveToolStepsEl: null,
        liveToolPanelsEl: null,
        lastExecutionTraceSummary: null,
        railTurns: [],
    };
}

function chipTitle(chip) {
    return String(chip?.querySelector?.(".task-trace-round-chip-title")?.textContent || "");
}

test("exec keeps its raw tool id, same as ordinary tools", () => {
    const { ceoFriendlyToolName } = loadApp();

    assert.equal(ceoFriendlyToolName("exec"), "exec");
    assert.equal(ceoFriendlyToolName("read_file"), "read_file");
    // 其他中文别名不受影响。
    assert.equal(ceoFriendlyToolName("skill-installer"), "技能安装");
});

test("在飞调用落成一颗账本同款 chip：状态图标 + 原始工具名，没有时长徽标", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const chip = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        status: "running",
        kind: "tool_start",
        tool_call_id: "call_live_1",
        timestamp: new Date().toISOString(),
    });

    assert.ok(chip, "live chip should be created");
    assert.equal(chip.tagName, "BUTTON");
    assert.match(chip.className, /task-trace-round-chip/);
    assert.match(chip.className, /running/);
    // 不再是竖排的 div.interaction-step。
    assert.doesNotMatch(chip.className, /interaction-step/);
    assert.equal(chip.dataset.toolName, "exec");
    assert.equal(chipTitle(chip), "exec");
    assert.doesNotMatch(chip.innerHTML, /interaction-step-runtime/);
    assert.doesNotMatch(chip.innerHTML, /已运行/);
    // 与账本里的工具卡同一颗前置状态图标：运行中是转圈。
    const icon = chip.querySelector(".tool-status-icon");
    assert.equal(icon.className, "tool-status-icon is-running");
    assert.match(icon.innerHTML, /data-lucide="loader"/);
});

test("终态帧把同一颗 chip 翻成 √，标题不动", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();
    const base = {
        tool_name: "exec",
        tool_call_id: "call_live_1",
        timestamp: new Date().toISOString(),
    };

    applyCeoToolEventToTurn(turn, { ...base, status: "running", kind: "tool_start" });
    const chip = applyCeoToolEventToTurn(turn, { ...base, status: "success", kind: "tool_end", output_text: "ok" });

    assert.equal(chip.dataset.stepState, "success");
    assert.equal(chip.dataset.traceStatus, "success");
    assert.equal(chipTitle(chip), "exec");
    const icon = chip.querySelector(".tool-status-icon");
    assert.equal(icon.className, "tool-status-icon is-success");
    assert.match(icon.innerHTML, /data-lucide="check"/);
});

test("失败的一跳保留账本那一行的感叹号", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const chip = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_live_err",
        timestamp: new Date().toISOString(),
        status: "error",
        kind: "tool_end",
        text: '{"status": "error", "exit_code": 1, "head_preview": "STDERR: boom"}',
    });

    assert.equal(chip.dataset.stepState, "error");
    const icon = chip.querySelector(".tool-status-icon");
    assert.equal(icon.className, "tool-status-icon is-error");
    assert.match(icon.innerHTML, /data-lucide="alert-circle"/);
});

test("the live row does not judge failure from the result text a second time", () => {
    // 成败只读帧上那颗 status（执行侧按唯一判据算出，与账本同一源）。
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

test("the flow list carries its trace-list padding from creation", () => {
    // 少了这个类，列表自身的左内边距是 16 而不是 6：第一轮在飞时整行偏右 10px，
    // 账本一落又跳回 6，同一颗图标在回合里换两次列。
    assert.match(APP_CODE, /class="interaction-flow-list task-trace-list"/);
});

test("the usage row sits beside the placeholder arc while the turn is loading", () => {
    const CSS = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8").replace(/\r\n/g, "\n");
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

test("点开的输出面板挂在条带下方，与账本同一个 .task-trace-round-panel", () => {
    const { applyCeoToolEventToTurn, ceoLiveToolPanelsHost } = loadApp();
    const turn = makeTurn();
    const chip = applyCeoToolEventToTurn(turn, {
        tool_name: "content_open",
        tool_call_id: "call_panel_1",
        status: "running",
        kind: "tool_start",
        arguments_text: 'content_open (path=C:/temp/ceo/text)',
        timestamp: "2026-12-07T03:00:25.000Z",
    });

    const panelsHost = ceoLiveToolPanelsHost(turn);
    assert.ok(panelsHost, "面板容器应建出来");
    // 两个类名：账本那套排法 + 在飞自己的入口。
    assert.match(panelsHost.className, /task-trace-round-panels/);
    assert.match(panelsHost.className, /task-trace-live-panels/);
    // 面板容器挂在这一轮的条带下方（轮内两层：条带 + 面板）。
    assert.equal(panelsHost.parentElement.className, "task-trace-live-round");
    const panel = panelsHost.querySelector(".task-trace-round-panel");
    assert.ok(panel, "面板应挂在条带下方");
    assert.equal(panel, chip.livePanelEl);
    // chip 体内不再有第二层正文。
    assert.equal(chip.querySelector(".task-trace-round-panel"), null);
    assert.equal(panel.hidden, true);
});

test("展开一颗 chip 时面板显形，再点一次收起", () => {
    const { applyCeoToolEventToTurn, setCeoToolStepOutput, toggleCeoToolStepOutput } = loadApp();
    const turn = makeTurn();
    const chip = applyCeoToolEventToTurn(turn, {
        tool_name: "filesystem_edit",
        tool_call_id: "call_panel_2",
        status: "running",
        kind: "tool_start",
        timestamp: "2026-12-07T03:00:25.000Z",
    });
    const panel = chip.livePanelEl;

    setCeoToolStepOutput(chip, "Successfully edited C:/temp/ceo/text");
    assert.equal(panel.hidden, true);

    toggleCeoToolStepOutput(chip);
    assert.equal(panel.hidden, false);
    assert.equal(chip.getAttribute("aria-pressed"), "true");
    const outputCode = panel.querySelector(".live-tool-field-output").querySelector(".task-trace-code");
    assert.match(String(outputCode.textContent || ""), /Successfully edited/);

    toggleCeoToolStepOutput(chip);
    assert.equal(panel.hidden, true);
    assert.equal(chip.getAttribute("aria-pressed"), "false");
});

test("一次只开一颗：展开第二颗时第一颗的面板收回", () => {
    const { applyCeoToolEventToTurn, toggleCeoToolStepOutput } = loadApp();
    const turn = makeTurn();
    const first = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_multi_1",
        status: "running",
        kind: "tool_start",
        timestamp: new Date().toISOString(),
    });
    const second = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_multi_2",
        status: "running",
        kind: "tool_start",
        timestamp: new Date().toISOString(),
    });

    toggleCeoToolStepOutput(first);
    assert.equal(first.livePanelEl.hidden, false);

    toggleCeoToolStepOutput(second);
    assert.equal(second.livePanelEl.hidden, false);
    assert.equal(first.livePanelEl.hidden, true, "展开第二颗时第一颗应收回");
    assert.equal(first.dataset.outputExpanded, "false");
});

test("点 chip 就走同一条开合车道", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();
    const chip = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_click_1",
        status: "running",
        kind: "tool_start",
        timestamp: new Date().toISOString(),
    });

    assert.equal(chip.livePanelEl.hidden, true);
    turn.listEl.fire("click", { target: chip });
    assert.equal(chip.livePanelEl.hidden, false);
});

// 用户点开的实时面板在「行退场、账本接手」这一跳不能折回去：chip 被补丁帧摘掉后，
// 账本里同一次调用的 chip 要按先前点开的状态激活面板。
function ledgerHandoffTurn(callId = "call_patch", expanded = "true") {
    const row = new StubHTMLElement("button");
    row.dataset.toolCallId = callId;
    row.dataset.outputExpanded = expanded;
    // 在飞结构：容器 → 一轮 → 条带 → chip。
    const strip = new StubHTMLElement("div");
    strip.className = "task-trace-live-strip";
    strip.appendChild(row);
    const round = new StubHTMLElement("div");
    round.className = "task-trace-live-round";
    round.dataset.turnSeq = "1";
    round.appendChild(strip);
    const liveHost = new StubHTMLElement("div");
    liveHost.className = "task-trace-live-steps";
    liveHost.appendChild(round);
    const chip = new StubHTMLElement("button");
    chip.dataset.toolCallId = `${callId}|fc_1`;
    chip.dataset.toolKey = `round:tool:${callId}|fc_1`;
    const panel = new StubHTMLElement("section");
    panel.dataset.toolKey = chip.dataset.toolKey;
    panel.hidden = true;
    const roundHost = new StubHTMLElement("div");
    roundHost.querySelectorAll = (selector) => (
        selector === ".task-trace-round-chip" ? [chip]
            : selector === ".task-trace-round-panel" ? [panel]
                : []
    );
    const listEl = new StubHTMLElement("div");
    listEl.querySelectorAll = (selector) => (selector === ".task-trace-round-tools" ? [roundHost] : []);
    return { turn: { liveToolStepsEl: liveHost, listEl }, liveHost, round, row, chip, panel };
}

test("an expanded live chip hands its panel over to the ledger chip", () => {
    const { applyCeoExpansionIntent, recordToolExpansion, S } = loadApp();
    S.activeSessionId = "s1";
    const { turn, liveHost, panel } = ledgerHandoffTurn();
    turn.turnId = "turn-handoff";

    // 用户在实时行上点开了这一颗：意图按调用 id 记在回合上。
    recordToolExpansion(turn, "call_patch", true);

    // 账本帧：实时行被摘掉之后才渲染 chip 面板。
    liveHost.children.length = 0;

    applyCeoExpansionIntent(turn);

    assert.equal(panel.hidden, false);
});

test("collapsing the live chip before the ledger frame keeps the ledger panel closed", () => {
    const { applyCeoExpansionIntent, recordToolExpansion, S } = loadApp();
    S.activeSessionId = "s1";
    const { turn, liveHost, panel } = ledgerHandoffTurn();
    turn.turnId = "turn-handoff";

    recordToolExpansion(turn, "call_patch", true);
    recordToolExpansion(turn, "call_patch", false);
    liveHost.children.length = 0;

    applyCeoExpansionIntent(turn);

    assert.equal(panel.hidden, true);
});

test("同批 chip 在账本带来新组后仍留在开启批次时那一组，不搬家", () => {
    const { ceoLiveToolStepHost, ceoLiveToolPanelsHost } = loadApp();
    const turn = makeTurn();
    const body0 = new StubHTMLElement("div");
    const body1 = new StubHTMLElement("div");
    const step0 = new StubHTMLElement("details");
    step0.querySelector = (selector) => (selector === ".task-trace-body" ? body0 : null);
    const step1 = new StubHTMLElement("details");
    step1.querySelector = (selector) => (selector === ".task-trace-body" ? body1 : null);
    const steps = [step0];
    turn.listEl.querySelectorAll = (selector) => (selector === ".task-trace-step" ? steps : []);

    turn.liveToolBatchOpen = true;
    const strip = ceoLiveToolStepHost(turn);
    assert.equal(turn.liveToolStepsEl.parentElement, body0, "整条容器挂在开批时那一组");
    assert.equal(strip.parentElement.className, "task-trace-live-round", "chip 挂在这一轮的条带上");

    // 账本帧带来第二个组：批次没结束，条带不能跟着「最后一组」搬过去
    steps.push(step1);
    ceoLiveToolStepHost(turn);
    assert.equal(turn.liveToolStepsEl.parentElement, body0);
    // 面板容器跟着条带落在同一轮里。
    assert.equal(ceoLiveToolPanelsHost(turn).parentElement.parentElement, turn.liveToolStepsEl);
});

test("在飞调用有账本孪生轮次时，容器跟到孪生轮次之后", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    // 账本已经画出两组：前一组是这次在飞调用的孪生，后一组是之后才发生的调用。
    const body0 = new StubHTMLElement("div");
    body0.className = "task-trace-body";
    const round0 = new StubHTMLElement("div");
    round0.className = "task-trace-round-group";
    const twinChip = new StubHTMLElement("button");
    twinChip.className = "task-trace-round-chip";
    twinChip.setAttribute("data-tool-call-id", "call_twin");
    round0.appendChild(twinChip);
    body0.appendChild(round0);
    const step0 = new StubHTMLElement("details");
    step0.className = "task-trace-step";
    step0.appendChild(body0);

    const body1 = new StubHTMLElement("div");
    body1.className = "task-trace-body";
    const round1 = new StubHTMLElement("div");
    round1.className = "task-trace-round-group";
    const laterChip = new StubHTMLElement("button");
    laterChip.className = "task-trace-round-chip";
    laterChip.setAttribute("data-tool-call-id", "call_later");
    round1.appendChild(laterChip);
    body1.appendChild(round1);
    const step1 = new StubHTMLElement("details");
    step1.className = "task-trace-step";
    step1.appendChild(body1);

    turn.listEl.appendChild(step0);
    turn.listEl.appendChild(step1);

    applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        status: "running",
        kind: "tool_start",
        tool_call_id: "call_twin",
        timestamp: new Date().toISOString(),
    });

    assert.equal(turn.liveToolStepsEl.parentElement, body0, "在飞容器必须回到孪生轮次所在的那一组");
    assert.deepEqual(
        body0.children.map((child) => child.className),
        ["task-trace-round-group", "task-trace-live-steps"],
        "容器紧跟孪生轮次之后；后来的账本行排在它下面，不能把先发生的调用压到底"
    );
});

test("在飞调用还没有账本孪生时，容器落在最后一组", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    const body0 = new StubHTMLElement("div");
    body0.className = "task-trace-body";
    const step0 = new StubHTMLElement("details");
    step0.className = "task-trace-step";
    step0.appendChild(body0);
    const body1 = new StubHTMLElement("div");
    body1.className = "task-trace-body";
    const step1 = new StubHTMLElement("details");
    step1.className = "task-trace-step";
    step1.appendChild(body1);
    turn.listEl.appendChild(step0);
    turn.listEl.appendChild(step1);

    applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        status: "running",
        kind: "tool_start",
        tool_call_id: "call_brand_new",
        timestamp: new Date().toISOString(),
    });

    assert.equal(turn.liveToolStepsEl.parentElement, body1, "没有孪生时它就是最新的，落在最后一组");
});

test("批次关闭后新一批 chip 挂到当前最后一组", () => {
    const { ceoLiveToolStepHost } = loadApp();
    const turn = makeTurn();
    const body0 = new StubHTMLElement("div");
    const body1 = new StubHTMLElement("div");
    const step0 = new StubHTMLElement("details");
    step0.querySelector = (selector) => (selector === ".task-trace-body" ? body0 : null);
    const step1 = new StubHTMLElement("details");
    step1.querySelector = (selector) => (selector === ".task-trace-body" ? body1 : null);
    const steps = [step0];
    turn.listEl.querySelectorAll = (selector) => (selector === ".task-trace-step" ? steps : []);

    turn.liveToolBatchOpen = true;
    ceoLiveToolStepHost(turn);
    assert.equal(turn.liveToolStepsEl.parentElement, body0);

    steps.push(step1);
    turn.liveToolBatchOpen = false;
    turn.liveToolBatchGroupIndex = null;
    ceoLiveToolStepHost(turn);
    assert.equal(turn.liveToolStepsEl.parentElement, body1);
});

test("账本在工具跑完前接手时，终态帧仍把在飞 chip 翻成完成", () => {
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

    const chip = applyCeoToolEventToTurn(turn, { ...base, status: "success", kind: "tool_end", output_text: "ok" });
    assert.ok(chip, "终态帧要更新已存在的在飞 chip，不能被账本判据整帧丢掉");
    assert.equal(chip.dataset.stepState, "success");
});

test("账本已画过这次调用时，开跑帧仍要建出带 purpose 与参数的在飞 chip", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();
    turn.lastExecutionTraceSummary = {
        turns: [{ tools: [{ tool_name: "exec", tool_call_id: "call_committed_start" }] }],
    };

    const chip = applyCeoToolEventToTurn(turn, {
        tool_name: "exec",
        tool_call_id: "call_committed_start",
        status: "running",
        kind: "tool_start",
        tool_purpose: "Check pytest availability",
        arguments_text: "exec (command=python -c ...)",
        timestamp: new Date().toISOString(),
    });

    assert.ok(chip, "开跑帧不能因为账本已经画过就丢掉——purpose 与参数只有这一帧带");
    assert.equal(chip.dataset.toolPurpose, "Check pytest availability");
    assert.equal(chip.dataset.argumentsText, "exec (command=python -c ...)");
    assert.equal(chipTitle(chip), "Check pytest availability");
    // exec 带 purpose 时与账本一样用 has-purpose 那格（宽度按内容给）。
    assert.match(chip.className, /has-purpose/);
});
