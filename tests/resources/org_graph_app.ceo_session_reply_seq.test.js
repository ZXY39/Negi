const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// CEO 会话未读：从「message_count 差值」换成「服务端 reply_seq 差值」的记账契约。
// 每落盘一条可见回复 seq +1；用户消息 / 编辑 / 删除 / 压缩都不动，所以前端只比序号，
// 不再需要切换 / 自发送 / 自驱三套豁免窗口。本文件按切片增长（S9 起步）。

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

const EXPORTS = `this.__testExports = {
    S,
    syncCeoSessionUnreadState,
    markCeoSessionRead,
    markCeoSessionUnread,
    restoreCeoSessionUnreadState,
    sessionUnreadCount,
    sessionReplySeq,
    applyCeoSessionPatch,
    applyCeoSessionsPayload,
    createNewCeoSession,
    handleCeoForkClick,
    CEO_SESSION_UNREAD_STORE_KEY,
};`;

function loadApp({ stored = null } = {}) {
    const store = new Map();
    if (stored && typeof stored === "object") {
        Object.entries(stored).forEach(([key, value]) => store.set(key, String(value)));
    }
    const context = baseContext(store);
    context.window = context;
    vm.createContext(context);
    vm.runInContext(`${APP_CODE}\n${EXPORTS}`, context);
    const api = context.__testExports;
    const toasts = [];
    context.__toasts = toasts;
    vm.runInContext(`showToast = (payload) => { __toasts.push(payload); };`, context);
    return { api, context, store, toasts };
}

const seq = (sessionId, replySeq, extra = {}) => ({
    session_id: sessionId,
    reply_seq: replySeq,
    ...extra,
});

// -- S9：序号差值记账 --------------------------------------------------------

test("S9 基线 5、seq 7、非 active → unread 2 且弹一条 toast", () => {
    const { api, toasts } = loadApp();
    api.syncCeoSessionUnreadState([seq("A", 5), seq("B", 1)], "A");
    assert.equal(api.S.ceoSessionUnread.A, 0);

    api.syncCeoSessionUnreadState([seq("A", 7, { title: "甲乙丙丁戊己" }), seq("B", 1)], "B");

    assert.equal(api.S.ceoSessionUnread.A, 2);
    assert.equal(toasts.length, 1);
    assert.equal(toasts[0].title, "有新消息");
    assert.equal(toasts[0].text, "来自会话甲乙丙丁戊，共未读2条");
});

test("S9 active 会话恒为 0，且基线跟着 seq 走", () => {
    const { api } = loadApp();
    api.syncCeoSessionUnreadState([seq("A", 5), seq("B", 1)], "A");
    api.syncCeoSessionUnreadState([seq("A", 9), seq("B", 1)], "A");
    assert.equal(api.S.ceoSessionUnread.A, 0);

    // 切到 B 后 A 再来一条：只从 9 起算，不把 active 期间的 4 条补成未读。
    api.syncCeoSessionUnreadState([seq("A", 10), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 1);
});

test("S9 首帧没有基线只立基线，不亮历史未读", () => {
    const { api, toasts } = loadApp();
    api.syncCeoSessionUnreadState([seq("A", 42)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 0);
    assert.equal(toasts.length, 0);

    api.syncCeoSessionUnreadState([seq("A", 43)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 1);
});

// -- S10：删除 / 压缩不回落、不填坑 ------------------------------------------

test("S10 计数从 10 掉到 6 而 seq 不变 → unread 不动；随后 seq +1 仍只 +1", () => {
    const { api } = loadApp();
    api.syncCeoSessionUnreadState([seq("A", 5, { message_count: 10 }), seq("B", 1)], "A");
    api.syncCeoSessionUnreadState([seq("A", 7, { message_count: 10 }), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 2);

    // 删掉 4 条历史 / 压缩掉一段：计数回落不代表读过，未读与基线都不动。
    api.syncCeoSessionUnreadState([seq("A", 7, { message_count: 6 }), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 2);

    // 下一轮回复：只 +1，不需要先「填坑」。
    api.syncCeoSessionUnreadState([seq("A", 8, { message_count: 7 }), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 3);
});

test("S10 seq 回落（会话重建 / fork 复用键）不产生负未读", () => {
    const { api } = loadApp();
    api.syncCeoSessionUnreadState([seq("A", 9), seq("B", 1)], "A");
    api.syncCeoSessionUnreadState([seq("A", 12), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 3);

    api.syncCeoSessionUnreadState([seq("A", 2), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 3);

    api.syncCeoSessionUnreadState([seq("A", 3), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 4);
});

// -- S11：自己发消息不亮（只有用户行增长，seq 不动） --------------------------

test("S11 只有用户行增长（seq 不变）→ 不亮也不弹提醒", () => {
    const { api, toasts } = loadApp();
    api.syncCeoSessionUnreadState([seq("A", 5, { message_count: 10 }), seq("B", 1)], "A");
    // 自己在 A 里发了一条：服务端可见行数 +1，但 reply_seq 不动。
    api.syncCeoSessionUnreadState([seq("A", 5, { message_count: 11 }), seq("B", 1)], "A");
    assert.equal(api.S.ceoSessionUnread.A, 0);
    assert.equal(toasts.length, 0);
});

test("S11 自己在跑会话里发消息（非 active 的本地记账）也不亮", () => {
    const { api, toasts } = loadApp();
    api.syncCeoSessionUnreadState([seq("A", 5, { message_count: 10 }), seq("B", 1)], "B");
    api.syncCeoSessionUnreadState([seq("A", 5, { message_count: 12 }), seq("B", 1)], "B");
    assert.equal(api.S.ceoSessionUnread.A, 0);
    assert.equal(toasts.length, 0);
});

// -- S12：多客户端不串台 ------------------------------------------------------

function loadAppForPatch() {
    const loaded = loadApp();
    vm.runInContext(
        `
        ApiClient = {
            setActiveSessionId: () => {},
            getActiveSessionId: () => "",
            getCeoWsUrl: () => "",
        };
        refreshCeoSessionLinkSummary = () => {};
        resetCeoComposerForSessionChange = () => {};
        renderCeoSessions = () => {};
        getCeoSessionSnapshotCache = () => null;
        syncCeoApprovalFromSnapshotEntry = () => {};
        syncCeoComposerReadonlyState = () => {};
        syncCeoPrimaryButton = () => {};
        refreshQqGroupHistoryStrip = () => {};
        `,
        loaded.context
    );
    return loaded;
}

test("S12 patch 带别的设备的 active_session_id 时不改本地 active，未读照常累计", () => {
    const { api } = loadAppForPatch();
    api.applyCeoSessionsPayload({
        items: [
            { session_id: "A", reply_seq: 1, is_active: true },
            { session_id: "B", reply_seq: 5 },
        ],
        active_session_id: "A",
        active_session_family: "local",
    });
    assert.equal(api.S.activeSessionId, "A");

    // 另一台设备切到 B 并跑完一轮：patch 的服务端 active 是 B，本地仍应停在 A。
    api.applyCeoSessionPatch({
        item: { session_id: "B", reply_seq: 6 },
        active_session_id: "B",
        active_session_family: "local",
    });

    assert.equal(api.S.activeSessionId, "A", "本地 active 只能由本端操作改变");
    assert.equal(api.S.ceoSessionUnread.B, 1, "B 的未读按 seq 正常累计");
});

test("S12 本地 active 不在列表里时才采用 payload 的 active", () => {
    const { api } = loadAppForPatch();
    api.applyCeoSessionsPayload({
        items: [{ session_id: "A", reply_seq: 1, is_active: true }],
        active_session_id: "A",
        active_session_family: "local",
    });
    // 本地 active 的会话被删掉/移出列表：这时才跟随服务端 active。
    api.applyCeoSessionsPayload({
        items: [{ session_id: "B", reply_seq: 2, is_active: true }],
        active_session_id: "B",
        active_session_family: "local",
    });
    assert.equal(api.S.activeSessionId, "B");
});

// -- S14：本端「新建 / Fork」必须跟到服务端返回的新会话 ------------------------

// 本端操作与「另一台设备的 patch」是两件事：新建 / Fork 的应答里 active_session_id
// 就是刚建出来的会话，用户点了按钮就该切过去；把它按「后台刷新」静默掉，界面上
// 只是左栏多一行、右栏还停在旧会话，等于按钮没反应。
function loadAppForSessionActions(sessionPayload = {}) {
    const loaded = loadAppForPatch();
    loaded.context.__sessionPayload = sessionPayload;
    vm.runInContext(
        `
        canCreateCeoSessions = () => true;
        setCeoSessionTab = () => {};
        closeCeoWs = () => {};
        resetCeoSessionState = () => {};
        initCeoWs = () => {};
        setCeoComposerDraft = () => {};
        restoreCeoComposerDraftForSession = () => {};
        normalizeUploadList = (list) => (Array.isArray(list) ? list : []);
        hideCeoSessionLoadingToast = () => {};
        resetCeoComposerForSessionChange = () => {};
        resetCeoFollowUpLiveState = () => {};
        refreshCeoBackgroundJobs = async () => {};
        renderCeoSessions = () => {};
        syncCeoComposerReadonlyState = () => {};
        syncCeoSessionActions = () => {};
        syncCeoPrimaryButton = () => {};
        rememberCeoTabSession = () => {};
        syncCeoOverview = () => {};
        ApiClient = {
            setActiveSessionId: () => {},
            getActiveSessionId: () => "",
            getCeoWsUrl: () => "",
            createCeoSession: async () => __sessionPayload,
            forkCeoSession: async () => __sessionPayload,
        };
        `,
        loaded.context
    );
    return loaded;
}

test("S14 新建会话：只回到草稿空态，不落会话", async () => {
    const { api } = loadAppForSessionActions({
        items: [
            { session_id: "web:old", reply_seq: 3 },
            { session_id: "web:new", reply_seq: 0, is_active: true },
        ],
        active_session_id: "web:new",
        active_session_family: "local",
    });
    api.applyCeoSessionsPayload({
        items: [{ session_id: "web:old", reply_seq: 3, is_active: true }],
        active_session_id: "web:old",
        active_session_family: "local",
    });
    assert.equal(api.S.activeSessionId, "web:old");

    await api.createNewCeoSession();

    assert.equal(api.S.activeSessionId, "", "新建只回到草稿空态，左栏不落行");
    assert.equal(api.S.ceoDraftSession, true);
});

test("S14 Fork：源会话仍在 items 时也要切到新会话", async () => {
    const { api } = loadAppForSessionActions({
        items: [
            { session_id: "web:source", reply_seq: 9 },
            { session_id: "web:fork", reply_seq: 0, is_active: true },
        ],
        active_session_id: "web:fork",
        active_session_family: "local",
        fork: { session_id: "web:fork", composer: { text: "", uploads: [] } },
    });
    api.applyCeoSessionsPayload({
        items: [{ session_id: "web:source", reply_seq: 9, is_active: true }],
        active_session_id: "web:source",
        active_session_family: "local",
    });
    assert.equal(api.S.activeSessionId, "web:source");

    await api.handleCeoForkClick("turn-1");

    assert.equal(api.S.activeSessionId, "web:fork", "Fork 是只读复制出新的会话，页签要跟过去");
});

// -- S13：v1 迁移不回溯；v2 持久化 -------------------------------------------

test("S13 只有 v1 存储时保留未读，但首帧不因历史 seq 补亮", () => {
    const stored = {
        "g3ku.ceo.session-unread.v1": JSON.stringify({
            counts: { A: 5, B: 2 },
            unread: { B: 3 },
            manual: {},
        }),
    };
    const loaded = loadApp({ stored });
    assert.equal(loaded.api.restoreCeoSessionUnreadState(), true);
    assert.equal(loaded.api.S.ceoSessionUnread.B, 3);
    assert.equal(loaded.api.S.ceoSessionReplySeq.B, undefined, "迁移不带 seq 基线");

    // 首帧：B 历史 seq 9 → 只立基线，不把升级前的历史补成未读。
    loaded.api.syncCeoSessionUnreadState([seq("A", 12), seq("B", 9)], "A");
    assert.equal(loaded.api.S.ceoSessionUnread.B, 3);
    assert.equal(loaded.toasts.length, 0);

    loaded.api.syncCeoSessionUnreadState([seq("A", 12), seq("B", 10)], "A");
    assert.equal(loaded.api.S.ceoSessionUnread.B, 4);
});

test("S13 v2 持久化：刷新后序号基线还在，新消息继续累加", () => {
    const first = loadApp();
    first.api.syncCeoSessionUnreadState([seq("A", 5), seq("B", 1)], "A");
    first.api.syncCeoSessionUnreadState([seq("A", 7), seq("B", 1)], "B");
    assert.equal(first.api.S.ceoSessionUnread.A, 2);

    const stored = Object.fromEntries(first.store);
    assert.ok(stored["g3ku.ceo.session-unread.v2"], "新键是 v2");

    const second = loadApp({ stored });
    assert.equal(second.api.restoreCeoSessionUnreadState(), true);
    assert.equal(second.api.S.ceoSessionUnread.A, 2);
    assert.equal(second.api.S.ceoSessionReplySeq.A, 7);

    second.api.syncCeoSessionUnreadState([seq("A", 9), seq("B", 1)], "B");
    assert.equal(second.api.S.ceoSessionUnread.A, 4);
});
