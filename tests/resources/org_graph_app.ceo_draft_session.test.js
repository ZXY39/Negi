const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 草稿会话契约：页面冷启动（或点「新建」）停在"还没有会话"的空态，
// 左栏不落行、右栏画概览；发出第一条内容时才建真会话并把这条消息发出去。

const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.tagName = "DIV";
        this.className = "";
        this.hidden = false;
        this.textContent = "";
        this.dataset = {};
        this.attributes = {};
        this.children = [];
        this.style = {};
        this.classList = { add: () => {}, remove: () => {}, contains: () => false, toggle: () => {} };
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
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

function baseContext(sessionStore) {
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
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: {
            getItem: (key) => (sessionStore.has(key) ? sessionStore.get(key) : null),
            setItem: (key, value) => sessionStore.set(key, String(value)),
            removeItem: (key) => sessionStore.delete(key),
        },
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
    U,
    bootCeoSessions,
    enterCeoDraftSession,
    sendCeoMessage,
    applyCeoSessionsPayload,
    applyCeoSessionPatch,
    uploadCeoComposerFiles,
    CEO_TAB_SESSION_STORAGE_KEY,
};`;

function loadApp({ remembered = "", catalog = {}, created = null } = {}) {
    const sessionStore = new Map();
    if (remembered) sessionStore.set("g3ku.ceo.tab-session.v1", remembered);
    const context = baseContext(sessionStore);
    context.window = context;
    vm.createContext(context);
    context.__catalog = catalog;
    context.__created = created;
    context.__calls = { create: 0, overview: [], initWs: 0, toasts: [] };
    vm.runInContext(APP_CODE, context);
    // 桩必须打在 bundle 之后：app bundle 自己声明了这些函数，先打会被覆盖。
    vm.runInContext(
        `
        ApiClient = {
            setActiveSessionId: () => {},
            getActiveSessionId: () => "",
            getCeoWsUrl: () => "",
            listCeoSessions: async () => __catalog,
            createCeoSession: async () => { __calls.create += 1; return __created; },
        };
        setCeoSessionTab = () => {};
        closeCeoWs = () => {};
        resetCeoSessionState = () => {};
        initCeoWs = () => { __calls.initWs += 1; };
        hideCeoSessionLoadingToast = () => {};
        resetCeoComposerForSessionChange = () => {};
        resetCeoFollowUpLiveState = () => {};
        refreshCeoBackgroundJobs = async () => {};
        renderCeoSessions = () => {};
        syncCeoComposerReadonlyState = () => {};
        syncCeoSessionActions = () => {};
        syncCeoPrimaryButton = () => {};
        syncCeoInputHeight = () => {};
        renderPendingCeoUploads = () => {};
        renderQueuedCeoFollowUps = () => {};
        clearCeoComposerDraft = () => {};
        showToast = (payload) => { __calls.toasts.push(payload); };
        syncCeoOverview = (payload) => { __calls.overview.push(payload); };
        `,
        context
    );
    vm.runInContext(EXPORTS, context);
    return { api: context.__testExports, context, calls: context.__calls, sessionStore };
}

const CATALOG = {
    items: [{ session_id: "web:old", reply_seq: 3, title: "旧会话" }],
    channel_groups: [],
    active_session_id: "web:old",
    active_session_family: "local",
};

test("冷启动没有记住的会话：进草稿，不接服务端 active", async () => {
    const { api, calls } = loadApp({ catalog: CATALOG });
    await api.bootCeoSessions();
    assert.equal(api.S.ceoDraftSession, true);
    assert.equal(api.S.activeSessionId, "");
    assert.equal(calls.initWs, 0, "草稿态不连 websocket");
    assert.equal(calls.overview.at(-1)?.empty, true, "右栏画概览");
    assert.equal(calls.overview.at(-1)?.sessionId, "");
});

test("冷启动记得本标签页的会话且仍在目录里：恢复它，不进草稿", async () => {
    const { api, calls } = loadApp({ remembered: "web:old", catalog: CATALOG });
    await api.bootCeoSessions();
    assert.equal(api.S.ceoDraftSession, false);
    assert.equal(api.S.activeSessionId, "web:old");
    assert.equal(calls.initWs, 1);
});

test("记住的会话已经不在目录里：回落到草稿", async () => {
    const { api } = loadApp({ remembered: "web:gone", catalog: CATALOG });
    await api.bootCeoSessions();
    assert.equal(api.S.ceoDraftSession, true);
    assert.equal(api.S.activeSessionId, "");
});

test("草稿态不接别的设备推来的全局 active", () => {
    const { api } = loadApp({ catalog: CATALOG });
    api.enterCeoDraftSession();
    api.applyCeoSessionPatch({ item: { session_id: "web:old", reply_seq: 4 }, active_session_id: "web:old" });
    assert.equal(api.S.activeSessionId, "");
    assert.equal(api.S.ceoDraftSession, true);
});

test("草稿态发消息：先建真会话再发，连接没起来时把原文放回输入框", async () => {
    const { api, calls, context } = loadApp({
        catalog: CATALOG,
        created: {
            items: [{ session_id: "web:new", reply_seq: 0, is_active: true }],
            channel_groups: [],
            active_session_id: "web:new",
            active_session_family: "local",
        },
    });
    api.enterCeoDraftSession();
    api.U.ceoInput = { value: "第一条内容" };
    api.S.ceoUploads = [];

    api.sendCeoMessage();
    await new Promise((resolve) => setTimeout(resolve, 0));

    assert.equal(calls.create, 1, "发出内容才建会话");
    assert.equal(api.S.ceoDraftSession, false);
    assert.equal(api.S.activeSessionId, "web:new");
    assert.equal(calls.initWs, 1);
    // 测试沙箱里 websocket 起不来：文本必须回到输入框，不能被吞掉。
    assert.equal(api.U.ceoInput.value, "第一条内容");
    assert.equal(calls.toasts.at(-1)?.title, "发送失败");
});

test("草稿态加附件：先把会话建出来，再按它的目录上传", async () => {
    const { api, calls, context } = loadApp({
        catalog: CATALOG,
        created: {
            items: [{ session_id: "web:new", reply_seq: 0, is_active: true }],
            channel_groups: [],
            active_session_id: "web:new",
            active_session_family: "local",
        },
    });
    api.enterCeoDraftSession();
    context.__uploads = [];
    vm.runInContext(
        `
        ApiClient.uploadCeoFiles = async (files, sessionId) => { __uploads.push(sessionId); return []; };
        syncActiveCeoComposerDraft = () => {};
        normalizeUploadList = (list) => (Array.isArray(list) ? list : []);
        `,
        context
    );

    await api.uploadCeoComposerFiles([{ name: "a.png" }]);

    assert.equal(calls.create, 1, "加附件也要先落成真会话");
    assert.equal(api.S.ceoDraftSession, false);
    assert.deepEqual(context.__uploads, ["web:new"], "附件按新会话的目录上传");
});
