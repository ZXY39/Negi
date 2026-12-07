const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// `ceo.snapshot.usage` 的前端契约：历史行的 token 用量是握手后补发的一帧（首帧不带它，
// 因为请求工件聚合在大会话上要 3–17 秒）。这一帧只能补缺失的行、不能盖掉 transcript 级
// 读数，重建要走整份窗口源而不是被裁剪的快照缓存。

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
        this._qs = {};
        this._qsAll = {};
        this._innerHTML = "";
        this.classList = {
            add() {},
            remove() {},
            contains: () => false,
            toggle: () => false,
        };
    }

    get innerHTML() {
        return this._innerHTML;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    replaceChildren(...nodes) {
        this.children = [];
        this._innerHTML = "";
        for (const node of nodes) this.appendChild(node);
    }

    get lastElementChild() {
        return this.children.length ? this.children[this.children.length - 1] : null;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    removeAttribute(name) {
        delete this.attributes[name];
    }

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
    }

    getBoundingClientRect() {
        return { top: 0, height: 0 };
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    insertBefore(child) {
        this.children.push(child);
        return child;
    }

    remove() {}

    addEventListener() {}

    focus() {}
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
            addEventListener: () => {},
        },
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLElement,
        HTMLInputElement: StubHTMLElement,
        HTMLSelectElement: StubHTMLElement,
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
        `${APP_CODE}\nthis.__testExports = {
            S,
            U,
            activeSessionId,
            applyCeoSnapshotUsage,
            getCeoSessionSnapshotCache,
            setCeoSessionSnapshotCache,
        };`,
        context
    );
    const api = context.__testExports;
    // 整页重建在这里只做记录：这一帧关心的是"补了谁、拿什么去重建"，像素归 feed 自己的用例。
    const renders = [];
    context.renderCeoSnapshot = (messages, inflightTurn, options) => {
        renders.push({ messages, inflightTurn, options });
    };
    api.renders = renders;
    api.S.activeSessionId = "web:ceo-s1";
    api.S.ceoSessions = [{ session_id: "web:ceo-s1", is_readonly: false }];
    api.S.activeSessionFamily = "local";
    return api;
}

const SESSION_ID = "web:ceo-s1";

function seedWindow(api, messages) {
    api.setCeoSessionSnapshotCache(SESSION_ID, { messages, inflight_turn: null, preserved_turn: null });
    api.S.ceoFeedWindowSource = { sessionId: SESSION_ID, messages, keys: [], start: 0 };
}

test("补发帧只补缺 usage 的行，不盖掉 transcript 级读数", () => {
    const api = loadApp();
    const messages = [
        { role: "user", content: "q", turn_id: "t1" },
        { role: "assistant", content: "a1", turn_id: "t1", usage: { input_tokens: 7, output_tokens: 1, cache_hit_tokens: 0, call_count: 1 } },
        { role: "assistant", content: "a2", turn_id: "t2" },
    ];
    seedWindow(api, messages);

    api.applyCeoSnapshotUsage({
        usage: {
            t1: { input_tokens: 999, output_tokens: 999, cache_hit_tokens: 0, call_count: 9 },
            t2: { input_tokens: 20, output_tokens: 4, cache_hit_tokens: 5, call_count: 2 },
        },
    }, SESSION_ID);

    assert.equal(api.renders.length, 1, "有行被补上就必须重建一次");
    const rendered = api.renders[0].messages;
    assert.equal(rendered.length, messages.length, "重建必须拿整份窗口源，不能被裁剪的缓存截断");
    assert.equal(rendered[1].usage.input_tokens, 7, "transcript 级 usage 是权威读数");
    assert.deepEqual(rendered[2].usage, { input_tokens: 20, output_tokens: 4, cache_hit_tokens: 5, call_count: 2 });
    const cached = api.getCeoSessionSnapshotCache(SESSION_ID).messages;
    assert.equal(cached[2].usage.input_tokens, 20, "缓存也要带上，否则切回来又是缺读数");
});

test("没有行缺 usage 时不重建", () => {
    const api = loadApp();
    seedWindow(api, [
        { role: "assistant", content: "a1", turn_id: "t1", usage: { input_tokens: 7, output_tokens: 1, cache_hit_tokens: 0, call_count: 1 } },
    ]);

    api.applyCeoSnapshotUsage({ usage: { t1: { input_tokens: 999, output_tokens: 0, cache_hit_tokens: 0, call_count: 1 } } }, SESSION_ID);

    assert.equal(api.renders.length, 0);
});

test("后台会话的补发帧只落缓存，不动正在看的会话", () => {
    const api = loadApp();
    const messages = [{ role: "assistant", content: "a1", turn_id: "t1" }];
    api.setCeoSessionSnapshotCache("web:ceo-other", { messages, inflight_turn: null, preserved_turn: null });
    api.S.ceoFeedWindowSource = { sessionId: SESSION_ID, messages: [], keys: [], start: 0 };

    api.applyCeoSnapshotUsage({ usage: { t1: { input_tokens: 20, output_tokens: 4, cache_hit_tokens: 0, call_count: 1 } } }, "web:ceo-other");

    assert.equal(api.renders.length, 0, "非当前会话不得触发重建");
    assert.equal(api.getCeoSessionSnapshotCache("web:ceo-other").messages[0].usage.input_tokens, 20);
});

test("分发器登记了 ceo.snapshot.usage 并按会话归属投递", () => {
    assert.ok(APP_CODE.includes('"ceo.snapshot.usage": handleCeoSnapshotUsageFrame,'), "WS 分发缺少 ceo.snapshot.usage 处理");
    const start = APP_CODE.indexOf("function handleCeoSnapshotUsageFrame(");
    assert.notEqual(start, -1, "handleCeoSnapshotUsageFrame 缺失");
    const body = APP_CODE.slice(start, APP_CODE.indexOf("\nfunction ", start + 10));
    assert.ok(body.includes("effectiveSessionId"), body);
});
