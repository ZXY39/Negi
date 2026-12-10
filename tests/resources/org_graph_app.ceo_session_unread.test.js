const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// CEO 会话未读状态机（reply_seq 版）：列表通道给出服务端回复序号，前端只按差值记账。
// 背景：message_count 会因用户消息 / 删除 / 压缩 / 覆盖写而变或不变，语义与「未读回复」
// 不一致，历史上靠切换 / 自发送 / 自驱三套豁免窗口兜底。序号的唯一来源是「每落盘一条
// 可见回复 +1」，三套豁免随之删除。
// 覆盖：基线 diff、active 归零、首帧立基线、提示 toast、持久化与 v1 迁移。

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
        this.classList = { add: () => {}, remove: () => {}, contains: () => false, toggle: () => {} };
        this.style = {};
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector(selector) {
        return this._qs[selector] || null;
    }

    querySelectorAll(selector) {
        return this._qsAll[selector] || [];
    }

    getBoundingClientRect() {
        return { top: 0, height: 10 };
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    remove() {}
}

function baseContext(store = null) {
    return {
        console,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        structuredClone: global.structuredClone,
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
        localStorage: store
            ? {
                getItem: (key) => (store.has(key) ? store.get(key) : null),
                setItem: (key, value) => store.set(key, String(value)),
                removeItem: (key) => store.delete(key),
            }
            : { getItem: () => null, setItem: () => {}, removeItem: () => {} },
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
}

function loadApp({ stored = null } = {}) {
    const store = new Map();
    if (stored && typeof stored === "object") {
        Object.entries(stored).forEach(([key, value]) => store.set(key, String(value)));
    }
    const context = baseContext(store);
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = {
            S,
            syncCeoSessionUnreadState,
            markCeoSessionRead,
            markCeoSessionUnread,
            restoreCeoSessionUnreadState,
            sessionUnreadCount,
            sessionReplySeq,
            CEO_SESSION_UNREAD_STORE_KEY,
        };`,
        context
    );
    const api = context.__testExports;
    const toasts = [];
    context.__toasts = toasts;
    vm.runInContext(`showToast = (payload) => { __toasts.push(payload); };`, context);
    return { api, context, store, toasts };
}

const mk = (sessionId, replySeq, extra = {}) => ({ session_id: sessionId, reply_seq: replySeq, ...extra });

// 初始 hydration：A 为 active，基线 A=5、B=2，unread 全零。
function setup() {
    const loaded = loadApp();
    const { api } = loaded;
    api.syncCeoSessionUnreadState([mk("A", 5), mk("B", 2)], "A");
    assert.equal(api.S.ceoSessionHydrated, true);
    assert.equal(api.S.ceoSessionUnread.A, 0);
    assert.equal(api.S.ceoSessionUnread.B, 0);
    return loaded;
}

test("基线机制：非 active 会话的正增量按 seq 差值累计", () => {
    const { api } = setup();
    api.syncCeoSessionUnreadState([mk("A", 8), mk("B", 2)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 3);
    assert.equal(api.S.ceoSessionReplySeq.A, 8);
});

test("active 会话恒 unread=0 且基线随 seq 刷新", () => {
    const { api } = setup();
    api.syncCeoSessionUnreadState([mk("A", 9), mk("B", 3)], "A");
    assert.equal(api.S.ceoSessionUnread.A, 0);
    assert.equal(api.S.ceoSessionReplySeq.A, 9);
    assert.equal(api.S.ceoSessionUnread.B, 1);
});

test("首帧没有基线只立基线，不亮历史未读", () => {
    const loaded = loadApp();
    loaded.api.syncCeoSessionUnreadState([mk("A", 5), mk("B", 9)], "A");
    assert.equal(loaded.api.S.ceoSessionUnread.B, 0);
});

test("markCeoSessionRead 清零 unread 并校准序号基线", () => {
    const { api } = setup();
    api.syncCeoSessionUnreadState([mk("A", 8), mk("B", 2)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 3);

    api.markCeoSessionRead("A", { replySeq: 8 });
    assert.equal(api.S.ceoSessionUnread.A, 0);
    assert.equal(api.S.ceoSessionReplySeq.A, 8);
});

test("标记为未读:显示至少 1,点击会话后清零", () => {
    const { api } = setup();
    api.markCeoSessionUnread("B");
    assert.equal(api.sessionUnreadCount("B"), 1);
    api.markCeoSessionRead("B", { replySeq: 2 });
    assert.equal(api.sessionUnreadCount("B"), 0);
});

// ---- 新消息提醒 toast ------------------------------------------------------

test("新消息提醒:非 active 会话出现 seq 增量时弹 5 秒 info toast,标题只取前 5 个字符", () => {
    const loaded = setup();
    const { toasts } = loaded;

    loaded.api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 5, title: "当前会话" },
        { session_id: "B", reply_seq: 3, title: "一二三四五六" },
    ], "A");

    assert.equal(toasts.length, 1);
    assert.equal(toasts[0].title, "有新消息");
    assert.equal(toasts[0].text, "来自会话一二三四五，共未读1条");
    assert.equal(toasts[0].kind, "info");
    assert.equal(toasts[0].durationMs, 5000);
    assert.equal(toasts[0].action.label, "跳转到最新未读会话");
    assert.equal(typeof toasts[0].action.onClick, "function");
});

test("新消息提醒的行首箭头切到最新未读会话", () => {
    const loaded = setup();
    const calls = [];
    loaded.context.switchView = (view) => calls.push(`view:${view}`);
    loaded.context.activateCeoSession = (sessionId) => {
        calls.push(`session:${sessionId}`);
        return Promise.resolve();
    };

    loaded.api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 5, title: "当前会话" },
        { session_id: "B", reply_seq: 3, title: "乙会话" },
    ], "A");

    loaded.toasts[0].action.onClick();
    assert.deepEqual(calls, ["view:ceo", "session:B"]);
});

test("新消息提醒:同一会话连续来回复时,提示里的未读数是累计值", () => {
    const loaded = setup();
    loaded.api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 5, title: "当前会话" },
        { session_id: "B", reply_seq: 3, title: "乙会话" },
    ], "A");
    loaded.api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 5, title: "当前会话" },
        { session_id: "B", reply_seq: 5, title: "乙会话" },
    ], "A");

    assert.deepEqual(loaded.toasts.map((toast) => toast.text), [
        "来自会话乙会话，共未读1条",
        "来自会话乙会话，共未读3条",
    ]);
});

test("新消息提醒:active 会话的正增量不弹提醒", () => {
    const { api, toasts } = setup();
    api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 8, title: "当前会话" },
        { session_id: "B", reply_seq: 2, title: "乙会话" },
    ], "A");
    assert.equal(toasts.length, 0, "active 会话的增量是用户眼前的内容");
});

test("新消息提醒:首次水合与没有基线的首次出现都不弹提醒", () => {
    const loaded = loadApp();
    loaded.api.syncCeoSessionUnreadState([{ session_id: "A", reply_seq: 5, title: "甲会话" }], "A");
    loaded.api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 5, title: "甲会话" },
        { session_id: "B", reply_seq: 9, title: "乙会话" },
    ], "A");
    assert.equal(loaded.toasts.length, 0);
});

test("新消息提醒:同一批多个会话涨数时只提示最近更新的那个", () => {
    const loaded = loadApp();
    loaded.api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 1, title: "甲会话" },
        { session_id: "B", reply_seq: 1, title: "乙会话标题", updated_at: "2026-10-25T10:00:00" },
        { session_id: "C", reply_seq: 1, title: "丙会话标题", updated_at: "2026-10-25T10:00:00" },
    ], "A");
    loaded.api.syncCeoSessionUnreadState([
        { session_id: "A", reply_seq: 1, title: "甲会话" },
        { session_id: "B", reply_seq: 3, title: "乙会话标题", updated_at: "2026-10-25T10:00:03" },
        { session_id: "C", reply_seq: 2, title: "丙会话标题", updated_at: "2026-10-25T10:00:01" },
    ], "A");

    assert.equal(loaded.toasts.length, 1);
    assert.equal(loaded.toasts[0].text, "来自会话乙会话标题，共未读2条");
});

test("未读持久化:刷新后恢复序号基线与角标,新回复继续累加", () => {
    const stored = {
        "g3ku.ceo.session-unread.v2": JSON.stringify({
            seq: { A: 5, B: 2 },
            unread: { B: 3 },
            manual: {},
        }),
    };
    const loaded = loadApp({ stored });
    const { api } = loaded;
    assert.equal(api.restoreCeoSessionUnreadState(), true);
    assert.equal(api.S.ceoSessionHydrated, true);
    assert.equal(api.S.ceoSessionUnread.B, 3);
    assert.equal(api.sessionUnreadCount("B"), 3);

    // 刷新期间 B 从 2 涨到 4：增量叠在恢复出来的 3 上，而不是归零。
    api.syncCeoSessionUnreadState([mk("A", 5), mk("B", 4)], "A");
    assert.equal(api.S.ceoSessionUnread.B, 5);
    assert.equal(api.sessionUnreadCount("B"), 5);
});
