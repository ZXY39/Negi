const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 在飞回合的头部起点：快照提问行自带 timestamp 优先；行没带时按 turn_id 从本会话
// 已提交的快照缓存兜底——刷新重连后头部秒数不再因为起点缺失落成 `--`。

const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.className = "";
        this.hidden = false;
        this.textContent = "";
        this.innerHTML = "";
        this.children = [];
        this.dataset = {};
        this.attributes = {};
        this.style = {};
        this.parentElement = null;
        this.classList = {
            add() {},
            remove() {},
            contains() { return false; },
            toggle() { return false; },
        };
    }

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
    }

    addEventListener() {}
}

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
        // 定时器全部不点火：setCeoSessionSnapshotCache 会排 160ms 的延迟刷新，
        // 测试结束后再跑会碰到未打桩的 ApiClient，制造无关的 unhandledRejection。
        setTimeout: () => 0,
        clearTimeout: () => {},
        setInterval: () => 0,
        clearInterval: () => {},
        queueMicrotask,
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: new StubDocument(),
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        // 快照缓存写入要问一句"这是不是当前会话"（只有当前会话才排读数刷新），
        // 而 activeSessionId() 读的就是这个方法：桩里不给会在读之前抛。这里没有"当前会话"。
        ApiClient: class ApiClient {
            static getActiveSessionId() {
                return "";
            }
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
        `${APP_CODE}
        this.__testExports = {
            resolveCeoInflightRequestedAt,
            ceoSnapshotRequestedAt,
            buildCeoRequestedAtByTurn,
            setCeoSessionSnapshotCache,
            getCeoSessionSnapshotCache,
            S,
        };`,
        context
    );
    return context.__testExports;
}

const T_QUESTION = "2026-11-13T00:15:23+08:00";
const T_COMMITTED = "2026-11-13T00:15:24+08:00";

test("inflight snapshot timestamps win over the cached transcript row", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "继续", turn_id: "t1", timestamp: T_COMMITTED }],
    });

    const resolved = api.resolveCeoInflightRequestedAt({
        snapshot: { user_messages: [{ role: "user", content: "继续", turn_id: "t1", timestamp: T_QUESTION }] },
        turnId: "t1",
        sessionId: "web:test",
    });
    assert.equal(resolved, new Date(T_QUESTION).toISOString());
});

test("missing snapshot timestamp falls back to the committed row by turn_id", () => {
    const api = loadApp();
    // 服务端快照的 user_messages 行不带 timestamp（旧行为）：缓存里已提交的提问行兜底。
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [
            { role: "user", content: "继续", turn_id: "t1", timestamp: T_COMMITTED },
            { role: "assistant", content: "", turn_id: "t1" },
        ],
    });

    const resolved = api.resolveCeoInflightRequestedAt({
        snapshot: { user_messages: [{ role: "user", content: "继续", turn_id: "t1" }] },
        turnId: "t1",
        sessionId: "web:test",
    });
    assert.equal(resolved, new Date(T_COMMITTED).toISOString());
});

test("committed rows of another turn never leak into this turn's start", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "上一轮", turn_id: "t0", timestamp: T_COMMITTED }],
    });

    const resolved = api.resolveCeoInflightRequestedAt({
        snapshot: { user_messages: [{ role: "user", content: "继续", turn_id: "t1" }] },
        turnId: "t1",
        sessionId: "web:test",
    });
    assert.equal(resolved, "");
});

test("no snapshot rows and no cache keeps the start empty", () => {
    const api = loadApp();
    const resolved = api.resolveCeoInflightRequestedAt({
        snapshot: { user_messages: [{ role: "user", content: "继续", turn_id: "t1" }] },
        turnId: "t1",
        sessionId: "web:other",
    });
    assert.equal(resolved, "");
});
