const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 同一 turn_id 只能有一条轨道：账本行已经落了这个回合，在飞快照（inflight / preserved）
// 不能再画第二遍；已收尾的在飞快照要把头部秒数定稿。
// 实盘：会话 web:ceo-2d082dfeb839 失败收尾后，快照里同时带着账本 assistant 行与同
// turn_id 的 inflight_turn，刷新后整轮工具画了两遍，第二条的秒数一直往上走。

const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.tagName = "DIV";
        this.className = "";
        this.hidden = false;
        this.open = false;
        this.textContent = "";
        this.dataset = {};
        this.attributes = {};
        this.children = [];
        this.scrollTop = 0;
        this.scrollHeight = 0;
        this.clientHeight = 0;
        this.clientWidth = 0;
        this.scrollWidth = 0;
        this._selectors = {};
        this._innerHTML = "";
        this.classList = {
            add: (...tokens) => {
                const classes = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                tokens.forEach((token) => classes.add(token));
                this.className = [...classes].join(" ");
            },
            remove: (...tokens) => {
                const classes = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                tokens.forEach((token) => classes.delete(token));
                this.className = [...classes].join(" ");
            },
            contains: (token) => String(this.className || "").split(/\s+/).includes(token),
            toggle: (token, force) => {
                const hasToken = String(this.className || "").split(/\s+/).includes(token);
                const shouldAdd = force == null ? !hasToken : !!force;
                if (shouldAdd) this.classList.add(token);
                else this.classList.remove(token);
                return shouldAdd;
            },
        };
    }

    get innerHTML() {
        return this._innerHTML;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
        if (!this._innerHTML.includes("assistant-text")) return;
        // createPendingCeoTurn 的骨架：按选择器把子元素备好，否则 textEl / flowEl 为 null，
        // patchCeoInflightTurn 会在闸门后直接早退。
        const assistantText = new StubHTMLElement();
        assistantText.className = "assistant-text pending";
        this._selectors[".assistant-text"] = assistantText;
        this._selectors[".ceo-turn-usage"] = new StubHTMLElement();
        this._selectors[".interaction-flow"] = new StubHTMLElement();
        this._selectors[".interaction-flow-meta"] = new StubHTMLElement();
        this._selectors[".interaction-flow-list"] = new StubHTMLElement();
        this._selectors["[data-flow-usage]"] = new StubHTMLElement();
    }

    querySelector(selector) {
        return this._selectors[selector] || null;
    }

    querySelectorAll() {
        return [];
    }

    addEventListener() {}

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    removeAttribute(name) {
        delete this.attributes[name];
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    insertBefore(child, ref) {
        const next = this.children.filter((item) => item !== child);
        const index = next.indexOf(ref);
        if (index < 0) next.push(child);
        else next.splice(index, 0, child);
        this.children = next;
        return child;
    }

    replaceChildren(...nodes) {
        this.children = [];
        for (const node of nodes) this.appendChild(node);
    }

    remove() {
        this.removed = true;
    }

    getBoundingClientRect() {
        return { top: 0, left: 0, width: 0, height: 0 };
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}
class StubHTMLDetailsElement extends StubHTMLElement {}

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
            addEventListener: () => {},
        },
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        HTMLInputElement: StubHTMLInputElement,
        HTMLTextAreaElement: StubHTMLTextAreaElement,
        HTMLSelectElement: StubHTMLSelectElement,
        HTMLDetailsElement: StubHTMLDetailsElement,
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
        `${APP_CODE}\nthis.__testExports = { S, U, renderCeoSnapshot, ceoTurnSnapshotShouldRender, ceoTurnElapsedSeconds };`,
        context
    );
    return context.__testExports;
}

function setup() {
    const api = loadApp();
    const feed = new StubHTMLElement();
    feed.id = "ceo-feed";
    api.S.activeSessionId = "s1";
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoScrollToLatestOnSnapshot = false;
    api.S.ceoPendingTurns = [];
    api.U.ceoFeed = feed;
    return { api, feed };
}

function turnElementCount(feed) {
    return feed.children.filter((child) => String(child.className || "").includes("ceo-turn-message")).length;
}

function lastPendingTurn(api) {
    const turns = Array.isArray(api.S.ceoPendingTurns) ? api.S.ceoPendingTurns : [];
    return turns[turns.length - 1] || null;
}

const SETTLED_INFLIGHT = {
    turn_id: "t1",
    status: "completed",
    source: "user",
    assistant_text: "这一轮处理失败：Responses stream idle timeout",
    user_messages: [{ role: "user", content: "问", timestamp: "2026-12-16T15:31:34" }],
    turns: [{ seq: 1, turn_id: "t1", tools: [{ tool_name: "exec", status: "success" }] }],
};

test("同一 turn_id 已落账本时，已收尾的在飞快照不再画第二遍", () => {
    const { ceoTurnSnapshotShouldRender } = loadApp();
    const messages = [{ role: "assistant", turn_id: "t1", content: "已归档的最终回复" }];

    // 在飞车道：已收尾不再画；仍在跑照画（续跑轮接手被暂停的归档气泡）。
    assert.equal(ceoTurnSnapshotShouldRender({ turn_id: "t1", status: "completed" }, { messages, sessionId: "s1" }), false);
    assert.equal(ceoTurnSnapshotShouldRender({ turn_id: "t1", status: "error" }, { messages, sessionId: "s1" }), false);
    assert.equal(ceoTurnSnapshotShouldRender({ turn_id: "t1", status: "running" }, { messages, sessionId: "s1" }), true);
    // 保留车道是「停着的旧轮」：已落账本一律不再画。
    assert.equal(
        ceoTurnSnapshotShouldRender({ turn_id: "t1", status: "running" }, { messages, sessionId: "s1", cacheField: "preserved_turn" }),
        false
    );
    // 账本里没有这个回合：照画。
    assert.equal(ceoTurnSnapshotShouldRender({ turn_id: "t2", status: "completed" }, { messages, sessionId: "s1" }), true);
    assert.equal(ceoTurnSnapshotShouldRender(null, { messages, sessionId: "s1" }), false);
});

test("刷新后同一回合只画一条轨道：账本行与在飞快照同 turn_id", () => {
    const control = setup();
    control.api.renderCeoSnapshot([], SETTLED_INFLIGHT, { sessionId: "s1" });
    assert.equal(turnElementCount(control.feed), 1, "账本里没有这个回合时，在飞快照照画一条");

    const { api, feed } = setup();
    api.renderCeoSnapshot(
        [{ role: "assistant", turn_id: "t1", content: "这一轮处理失败", timestamp: "2026-12-16T16:02:05" }],
        SETTLED_INFLIGHT,
        { sessionId: "s1" }
    );
    assert.equal(turnElementCount(feed), 0, "账本行已经落了这个回合，在飞快照不再画第二条轨道");
});

test("已收尾的在飞快照写完成时间，头部秒数定稿", () => {
    const { api } = setup();
    api.renderCeoSnapshot([], SETTLED_INFLIGHT, { sessionId: "s1" });

    const turn = lastPendingTurn(api);
    assert.ok(turn, "在飞回合要建出来");
    assert.ok(turn.completedAt, "已收尾的在飞快照要写完成时间");

    const startMs = Date.parse(turn.requestedAt);
    assert.ok(Number.isFinite(startMs), "起点取快照里的提问行时间戳");
    assert.equal(
        api.ceoTurnElapsedSeconds(turn, { nowMs: startMs + 60_000 }),
        api.ceoTurnElapsedSeconds(turn, { nowMs: startMs + 600_000 }),
        "定稿后读数不再随时间往上加"
    );
});

test("仍在跑的在飞快照不写完成时间，读数继续往上走", () => {
    const { api } = setup();
    api.renderCeoSnapshot([], { ...SETTLED_INFLIGHT, status: "running" }, { sessionId: "s1" });

    const turn = lastPendingTurn(api);
    assert.ok(turn, "在飞回合要建出来");
    assert.equal(turn.completedAt, "", "在跑的那一轮不写终点");

    const startMs = Date.parse(turn.requestedAt);
    assert.ok(
        api.ceoTurnElapsedSeconds(turn, { nowMs: startMs + 600_000 })
        > api.ceoTurnElapsedSeconds(turn, { nowMs: startMs + 60_000 }),
        "在跑时读数跟着时间走"
    );
});
