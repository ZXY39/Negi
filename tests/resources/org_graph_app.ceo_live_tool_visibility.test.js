const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 运行中工具流的可见性与贴底契约：
// 1) 同一批调用再长，每一行都要在实时行容器里可见（不再有 5 条上限把旧行藏掉）；
// 2) 追加新行时列表贴底；用户手动上滚后不被拽回，滚回底部恢复跟随。

const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");

const ROW_HEIGHT = 24;
const LIVE_ROW_SELECTORS = [
    ".interaction-step-title",
    ".interaction-step-kind",
    ".interaction-step-detail",
    ".tool-status-icon",
];

class StubHTMLElement {
    constructor() {
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.children = [];
        this.hidden = false;
        this.textContent = "";
        this.parentElement = null;
        this.className = "";
        this._innerHTML = "";
        this._selectors = new Map();
        this._listeners = new Map();
        this.classList = {
            add: (name) => {
                const set = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                set.add(name);
                this.className = Array.from(set).join(" ");
            },
            remove: (name) => {
                const set = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                set.delete(name);
                this.className = Array.from(set).join(" ");
            },
            toggle: (name, force) => {
                const set = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                const on = force === undefined ? !set.has(name) : !!force;
                if (on) set.add(name); else set.delete(name);
                this.className = Array.from(set).join(" ");
                return on;
            },
            contains: (name) => String(this.className || "").split(/\s+/).includes(name),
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
        if (index < 0) this.children.push(next);
        else {
            this.children[index] = next;
            previous.parentElement = null;
        }
        next.parentElement = this;
        return previous;
    }

    removeChild(child) {
        const index = this.children.indexOf(child);
        if (index >= 0) this.children.splice(index, 1);
        child.parentElement = null;
        return child;
    }

    remove() {
        if (this.parentElement) this.parentElement.removeChild(this);
        this.removed = true;
    }

    addEventListener(type, handler) {
        if (!this._listeners.has(type)) this._listeners.set(type, []);
        this._listeners.get(type).push(handler);
    }

    fire(type) {
        (this._listeners.get(type) || []).forEach((handler) => handler({ type, target: this }));
    }
}

// 实时行列表：scrollHeight 按可见行累计，scrollTop 像浏览器一样被夹到 [0, maxTop]。
class StubScrollList extends StubHTMLElement {
    constructor() {
        super();
        this.clientHeight = ROW_HEIGHT * 5;
        this._scrollTop = 0;
        this.className = "interaction-flow-list task-trace-list";
    }

    countRows(node = this) {
        let total = 0;
        (node.children || []).forEach((child) => {
            if (child.hidden) return;
            if (child.dataset && child.dataset.toolCallId) total += ROW_HEIGHT;
            total += this.countRows(child);
        });
        return total;
    }

    get scrollHeight() {
        return this.countRows() + 8;
    }

    get maxTop() {
        return Math.max(0, this.scrollHeight - this.clientHeight);
    }

    get scrollTop() {
        return Math.min(this._scrollTop, this.maxTop);
    }

    set scrollTop(value) {
        this._scrollTop = Math.max(0, Number(value) || 0);
    }
}

class StubDocument {
    createElement(tag) {
        return String(tag).toLowerCase() === "div" ? new StubHTMLElement() : new StubHTMLElement();
    }
    getElementById() { return null; }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    addEventListener() {}
}

let rafQueue = [];

function flushRaf() {
    for (let round = 0; round < 100 && rafQueue.length; round += 1) {
        const batch = rafQueue.splice(0, rafQueue.length);
        batch.forEach((callback) => callback(Date.now()));
    }
}

function loadApp() {
    rafQueue = [];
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
        document: new StubDocument(),
        Element: StubHTMLElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        performance: { now: () => Date.now() },
        requestAnimationFrame: (callback) => {
            rafQueue.push(callback);
            return rafQueue.length;
        },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { applyCeoToolEventToTurn, renderCeoTurnsIntoTurn };`,
        context
    );
    return context.__testExports;
}

function makeTurn() {
    return {
        listEl: new StubScrollList(),
        flowEl: { hidden: true, open: true },
        metaEl: new StubHTMLElement(),
        textEl: new StubHTMLElement(),
        footerEl: null,
        toggleEl: null,
        steps: 0,
        hasError: false,
        liveToolStepsEl: null,
        lastExecutionTraceSummary: null,
        railTurns: [],
        source: "user",
        turnId: "turn-visibility",
    };
}

function toolFrame(index) {
    return {
        tool_name: index % 2 === 0 ? "exec" : "content_open",
        status: "running",
        kind: "tool_start",
        tool_call_id: `call_visibility_${index}`,
        tool_purpose: `probe ${index}`,
        text: "{}",
        timestamp: new Date(2026, 11, 10, 13, 0, index).toISOString(),
        source: "user",
    };
}

function liveRows(turn) {
    // 容器里是「轮」，chip 在每轮的条带里（2026-12-11 起按模型轮次分条带）。
    return Array.from(turn.liveToolStepsEl?.children || []).flatMap((round) => {
        const strip = Array.from(round?.children || [])
            .find((el) => el.classList?.contains?.("task-trace-live-strip"));
        return Array.from(strip?.children || []);
    });
}

test("同一批 12 次调用全部可见，不再折叠较早的行", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 12; index += 1) {
        applyCeoToolEventToTurn(turn, toolFrame(index));
    }

    const rows = liveRows(turn);
    assert.equal(rows.length, 12, "每一跳都应落一行");
    assert.equal(rows.filter((row) => row.hidden).length, 0, "不允许再把较早的行隐藏");
});

test("追加新行时实时列表贴底", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 12; index += 1) {
        applyCeoToolEventToTurn(turn, toolFrame(index));
    }
    flushRaf();

    assert.ok(turn.listEl.maxTop > 0, "12 行应超出视口，才有贴底可言");
    assert.equal(turn.listEl.scrollTop, turn.listEl.maxTop, "新行落下后列表应在底部");
});

test("用户上滚后，新行不再把列表拽回底部", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 12; index += 1) {
        applyCeoToolEventToTurn(turn, toolFrame(index));
    }
    flushRaf();

    // 用户滚到顶部：这是手势，不是程序化滚动。
    turn.listEl.scrollTop = 0;
    turn.listEl.fire("scroll");

    applyCeoToolEventToTurn(turn, toolFrame(13));
    flushRaf();

    assert.equal(turn.listEl.scrollTop, 0, "用户离开底部后，新行不得把视图拽回去");
});

test("用户滚回底部后恢复跟随，新行继续贴底", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 12; index += 1) {
        applyCeoToolEventToTurn(turn, toolFrame(index));
    }
    flushRaf();

    turn.listEl.scrollTop = 0;
    turn.listEl.fire("scroll");
    applyCeoToolEventToTurn(turn, toolFrame(13));
    flushRaf();

    // 用户主动滑回最底部：下一行应该重新贴底。
    turn.listEl.scrollTop = turn.listEl.maxTop;
    turn.listEl.fire("scroll");
    applyCeoToolEventToTurn(turn, toolFrame(14));
    flushRaf();

    assert.equal(turn.listEl.scrollTop, turn.listEl.maxTop, "回到底部后应恢复跟随");
});

test("程序化贴底自身派发的 scroll 不被当成用户上滚", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 12; index += 1) {
        applyCeoToolEventToTurn(turn, toolFrame(index));
    }
    flushRaf();
    const topAfterFollow = turn.listEl.scrollTop;

    // 浏览器会在程序化写入后异步派发一次 scroll；此刻仍在底部。
    turn.listEl.fire("scroll");
    applyCeoToolEventToTurn(turn, toolFrame(13));
    flushRaf();

    assert.equal(turn.listEl.scrollTop, turn.listEl.maxTop, "程序化滚动不应关掉跟随");
    assert.ok(turn.listEl.scrollTop >= topAfterFollow, "跟随态下位置只应向下");
});
