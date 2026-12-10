const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// CEO 前门「待发送补充 + 插话按钮 + 会话未读」的状态契约。
// 三个切片各自对应一条用户可见行为：
//   1a/1b 切会话再切回，插话按钮还在
//   2a/2b 自己发出的补充不记成未读、不弹「有新消息」
//   3a/3b 同一份快照恢复两次，用户气泡只画一次

const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor(tagName = "DIV") {
        super();
        this.tagName = tagName;
        this.className = "";
        this.hidden = false;
        this.disabled = false;
        this.checked = false;
        this.value = "";
        this.textContent = "";
        this.innerHTML = "";
        this.title = "";
        this.dataset = {};
        this.attributes = {};
        this.children = [];
        this._qs = {};
        this._qsAll = {};
        this.classList = {
            add: () => {},
            remove: () => {},
            contains: () => false,
            toggle: () => {},
        };
        this.style = {};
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

    querySelector(selector) {
        return this._qs[selector] || null;
    }

    querySelectorAll(selector) {
        return this._qsAll[selector] || [];
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    insertBefore(child) {
        this.children.unshift(child);
        return child;
    }

    closest() {
        return null;
    }

    focus() {}

    remove() {}
}

function baseContext() {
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
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: {
            getElementById: () => null,
            querySelector: () => null,
            querySelectorAll: () => [],
            createElement: (tagName) => new StubHTMLElement(tagName),
            addEventListener: () => {},
            body: new StubHTMLElement("BODY"),
        },
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        ApiClient: {},
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => {
            callback();
            return 1;
        },
        cancelAnimationFrame: () => {},
        WebSocket: Object.assign(function WebSocket() {}, { OPEN: 1 }),
        addEventListener() {},
        removeEventListener() {},
    };
}

function loadApp() {
    const context = baseContext();
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = {
            S, U, ApiClient,
            activeSessionId,
            ceoSessionHasLiveTurn,
            setCeoSessionSnapshotCache,
            getCeoSessionSnapshotCache,
            setCeoQueuedFollowUps,
            getCeoQueuedFollowUps,
            getMergedCeoQueuedFollowUps,
            normalizeCeoServerQueuedFollowUpList,
            releaseCeoQueuedFollowUp,
            renderQueuedCeoFollowUps,
            syncCeoSessionUnreadState,
            applyCeoSessionsPayload,
            applyCeoSessionPatch,
            renderCeoSessionCard,
            markCeoSessionUnread,
            noteCeoSelfSentMessages,
            sendCeoMessage,
            maybeDispatchQueuedCeoFollowUps,
            addCeoUserMessage,
            restoreCeoInflightTurn,
            resetCeoFeed,
            pushedToasts: () => __toasts,
            resetToasts: () => { __toasts.length = 0; },
        };`,
        context
    );
    context.__toasts = [];
    vm.runInContext(`showToast = (payload) => { __toasts.push(payload); };`, context);
    vm.runInContext(`scheduleCeoComposerUsageRefresh = () => {};`, context);
    return context.__testExports;
}

test("ceoSessionHasLiveTurn: 缓存里的 running 在飞回合算活跃，即使 S.ceoTurnActive 是 false", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoTurnActive = false;
    api.setCeoSessionSnapshotCache("web:a", {
        inflight_turn: {
            status: "running",
            source: "user",
            turn_id: "t1",
            user_message: { content: "跑着的那一问", timestamp: "2026-12-09T06:00:00Z" },
        },
    });
    assert.equal(api.ceoSessionHasLiveTurn("web:a"), true);
});

test("ceoSessionHasLiveTurn: 空闲会话且无在飞快照时为 false", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoTurnActive = false;
    api.setCeoSessionSnapshotCache("web:a", { inflight_turn: null });
    assert.equal(api.ceoSessionHasLiveTurn("web:a"), false);
});

test("renderQueuedCeoFollowUps: 缓存恢复后 S.ceoTurnActive=false 仍画插话按钮", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoTurnActive = false;
    api.setCeoSessionSnapshotCache("web:a", {
        inflight_turn: {
            status: "running",
            source: "user",
            turn_id: "t1",
            user_message: { content: "跑着的那一问", timestamp: "2026-12-09T06:00:00Z" },
        },
    });
    api.S.ceoQueuedFollowUps = { "web:a": [{ id: "q1", text: "补充一句", uploads: [] }] };
    const queue = new StubHTMLElement();
    api.U.ceoFollowUpQueue = queue;
    api.renderQueuedCeoFollowUps("web:a");
    assert.ok(String(queue.innerHTML).includes("data-follow-up-flush"));
});

test("renderQueuedCeoFollowUps: 会话没有活跃回合时不画插话按钮", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoTurnActive = false;
    api.S.ceoQueuedFollowUps = { "web:a": [{ id: "q1", text: "补充一句", uploads: [] }] };
    const queue = new StubHTMLElement();
    api.U.ceoFollowUpQueue = queue;
    api.renderQueuedCeoFollowUps("web:a");
    assert.equal(String(queue.innerHTML).includes("data-follow-up-flush"), false);
    assert.ok(String(queue.innerHTML).includes("data-follow-up-remove"));
});

test("noteCeoSelfSentMessages: 自己发出的补充推进基线，服务端随后报同一计数不记未读", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:b";
    api.S.ceoSessions = [{ session_id: "web:a", message_count: 10 }];
    api.S.ceoSessionMessageCounts = { "web:a": 10 };
    api.S.ceoSessionUnread = { "web:a": 0 };
    api.S.ceoSessionHydrated = true;
    api.noteCeoSelfSentMessages("web:a", 1);
    assert.equal(api.S.ceoSessionMessageCounts["web:a"], 11);
    api.syncCeoSessionUnreadState([{ session_id: "web:a", message_count: 11 }], "web:b");
    assert.equal(api.S.ceoSessionUnread["web:a"], 0);
    assert.equal(api.pushedToasts().length, 0);
});

test("noteCeoSelfSentMessages: 服务端补算多一条时由自发送豁免吃掉，不弹提醒", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:b";
    api.S.ceoSessionMessageCounts = { "web:a": 10 };
    api.S.ceoSessionUnread = { "web:a": 0 };
    api.S.ceoSessionHydrated = true;
    api.noteCeoSelfSentMessages("web:a", 1);
    api.syncCeoSessionUnreadState([{ session_id: "web:a", message_count: 12 }], "web:b");
    assert.equal(api.S.ceoSessionUnread["web:a"], 0);
    assert.equal(api.pushedToasts().length, 0);
});

test("noteCeoSelfSentMessages: 豁免只吞自己发出的条数，外部真消息仍记未读并提醒", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:b";
    api.S.ceoSessionMessageCounts = { "web:a": 10 };
    api.S.ceoSessionUnread = { "web:a": 0 };
    api.S.ceoSessionHydrated = true;
    api.noteCeoSelfSentMessages("web:a", 1);
    api.syncCeoSessionUnreadState([{ session_id: "web:a", message_count: 13 }], "web:b");
    assert.equal(api.S.ceoSessionUnread["web:a"], 1);
    assert.equal(api.pushedToasts().length, 1);
});

test("noteCeoSelfSentMessages: 没有基线时只武装豁免，不伪造基线", () => {
    const api = loadApp();
    api.S.ceoSessionMessageCounts = {};
    api.S.ceoSessionUnread = {};
    api.S.ceoSessionHydrated = true;
    api.noteCeoSelfSentMessages("web:a", 1);
    assert.equal(Object.prototype.hasOwnProperty.call(api.S.ceoSessionMessageCounts, "web:a"), false);
    api.S.activeSessionId = "web:b";
    api.syncCeoSessionUnreadState([{ session_id: "web:a", message_count: 120 }], "web:b");
    assert.equal(api.S.ceoSessionUnread["web:a"], 0);
});

test("addCeoUserMessage: 同一 key 第二次调用不再新增气泡", () => {
    const api = loadApp();
    const feed = new StubHTMLElement("DIV");
    api.U.ceoFeed = feed;
    api.S.activeSessionId = "web:a";
    api.addCeoUserMessage("同一句话", { key: "user:t1:0", timestamp: "2026-12-09T06:00:00Z" });
    api.addCeoUserMessage("同一句话", { key: "user:t1:0", timestamp: "2026-12-09T06:00:00Z" });
    assert.equal(feed.children.length, 1);
});

test("addCeoUserMessage: 不同 key 各画一条", () => {
    const api = loadApp();
    const feed = new StubHTMLElement("DIV");
    api.U.ceoFeed = feed;
    api.S.activeSessionId = "web:a";
    api.addCeoUserMessage("第一句", { key: "user:t1:0" });
    api.addCeoUserMessage("第二句", { key: "user:t1:1" });
    assert.equal(feed.children.length, 2);
});

test("restoreCeoInflightTurn: 同一快照恢复两次只画一条用户气泡", () => {    const api = loadApp();
    const feed = new StubHTMLElement("DIV");
    api.U.ceoFeed = feed;
    api.S.activeSessionId = "web:a";
    api.S.ceoTurnActive = true;
    const snapshot = {
        status: "running",
        source: "user",
        turn_id: "t1",
        user_messages: [{ role: "user", content: "插话正文", timestamp: "2026-12-09T06:00:00Z", turn_id: "t1" }],
    };
    api.restoreCeoInflightTurn(snapshot, { sessionId: "web:a" });
    api.restoreCeoInflightTurn(snapshot, { sessionId: "web:a" });
    const bubbles = feed.children.filter((child) => String(child.className || "").split(/\s+/).includes("user"));
    assert.equal(bubbles.length, 1);
});

test("sendCeoMessage: 快照 running 但 S.ceoTurnActive=false 时回车交给 runtime 排队而不是直发", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoSessions = [{ session_id: "web:a", can_message: true }];
    api.S.ceoTurnActive = false;
    api.S.ceoSessionBusy = false;
    api.S.ceoSessionCatalogBusy = false;
    api.S.ceoUploads = [];
    api.U.ceoInput = { value: "中途输入", style: {}, scrollHeight: 0 };
    api.U.ceoFeed = new StubHTMLElement("DIV");
    api.setCeoSessionSnapshotCache("web:a", {
        inflight_turn: {
            status: "running",
            source: "user",
            turn_id: "t1",
            user_message: { content: "跑着的那一问", timestamp: "2026-12-09T06:00:00Z" },
        },
    });
    const sent = [];
    api.S.ceoWs = { readyState: 1, send: (payload) => sent.push(JSON.parse(payload)), close() {} };
    api.sendCeoMessage();
    assert.equal(api.getCeoQueuedFollowUps("web:a").length, 1);
    // 交 runtime 排队（after_turn），不是直接起新回合：服务端在本轮结束时接棒。
    assert.equal(sent.length, 1);
    assert.equal(sent[0].type, "client.user_message");
    assert.equal(sent[0].after_turn, true);
    assert.equal(sent[0].messages[0].text, "中途输入");
});

test("maybeDispatchQueuedCeoFollowUps: 快照 running 时不提前派发队列", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoSessions = [{ session_id: "web:a", can_message: true }];
    api.S.ceoTurnActive = false;
    api.S.ceoSessionBusy = false;
    api.S.ceoSessionCatalogBusy = false;
    api.setCeoSessionSnapshotCache("web:a", {
        inflight_turn: {
            status: "running",
            source: "user",
            turn_id: "t1",
            user_message: { content: "跑着的那一问", timestamp: "2026-12-09T06:00:00Z" },
        },
    });
    api.setCeoQueuedFollowUps("web:a", [{ id: "q1", text: "排队的一条", uploads: [] }]);
    const sent = [];
    api.S.ceoWs = { readyState: 1, send: (payload) => sent.push(payload), close() {} };
    assert.equal(api.maybeDispatchQueuedCeoFollowUps(), false);
    assert.equal(api.getCeoQueuedFollowUps("web:a").length, 1);
    assert.equal(sent.length, 0);
});

test("镜像队列条目用 web_ceo_raw_text 作为正文，不显示内部附件说明", () => {
    const api = loadApp();
    const items = api.normalizeCeoServerQueuedFollowUpList([{
        content: "看这张图\n\nUploaded attachments:\n- image: image.png (local path: C:\\x\\image.png)",
        metadata: { _transcript_turn_id: "t1", web_ceo_raw_text: "看这张图" },
        attachments: ["C:\\x\\image.png"],
    }]);
    assert.equal(items.length, 1);
    assert.equal(items[0].text, "看这张图");
});

test("本地副本与镜像正文一致时合并成一条", () => {
    const api = loadApp();
    api.S.ceoServerQueuedFollowUps = {
        "web:a": [{
            content: "看这张图\n\nUploaded attachments:\n- image: image.png",
            metadata: { _transcript_turn_id: "t1", web_ceo_raw_text: "看这张图" },
            attachments: ["C:\\x\\image.png"],
        }],
    };
    api.S.ceoQueuedFollowUps = {
        "web:a": [{
            id: "q1",
            text: "看这张图",
            uploads: [{ path: "C:\\x\\image.png" }],
            runtime_sent_at: "2026-12-09T06:00:00Z",
        }],
    };
    const merged = api.getMergedCeoQueuedFollowUps("web:a");
    assert.equal(merged.length, 1);
});

test("编辑撤回：镜像与本地副本一起退场，不再从合并结果里冒出来", async () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoServerQueuedFollowUps = {
        "web:a": [{
            content: "看这张图\n\nUploaded attachments:\n- image: image.png",
            metadata: { _transcript_turn_id: "t1", web_ceo_raw_text: "看这张图" },
            attachments: ["C:\\x\\image.png"],
        }],
    };
    api.S.ceoQueuedFollowUps = {
        "web:a": [{
            id: "q1",
            text: "看这张图",
            uploads: [{ path: "C:\\x\\image.png" }],
            runtime_sent_at: "2026-12-09T06:00:00Z",
        }],
    };
    const withdrawn = [];
    api.ApiClient.withdrawCeoQueuedFollowUp = async (_sessionId, payload) => {
        withdrawn.push(payload.turn_id);
        return { ok: true };
    };
    assert.equal(await api.releaseCeoQueuedFollowUp("server:t1", { refillComposer: false }), true);
    assert.deepEqual(withdrawn, ["t1"]);
    assert.equal(api.getMergedCeoQueuedFollowUps("web:a").length, 0);
});

test("切到别的会话时，其它会话的未读角标保留", () => {
    const api = loadApp();
    api.ApiClient.setActiveSessionId = () => {};
    api.ApiClient.getActiveSessionId = () => "web:b";
    api.S.ceoSessionMessageCounts = { "web:a": 10, "web:b": 5 };
    api.S.ceoSessionUnread = { "web:a": 2 };
    api.S.ceoSessionHydrated = true;
    api.applyCeoSessionsPayload({
        items: [
            { session_id: "web:a", message_count: 10, session_family: "local", updated_at: "2026-12-09T07:00:00Z" },
            { session_id: "web:b", message_count: 5, session_family: "local", updated_at: "2026-12-09T07:10:00Z" },
        ],
        channel_groups: [],
        active_session_id: "web:b",
    });
    assert.equal(api.S.ceoSessionUnread["web:a"], 2);
});

test("后台会话新增回复时，目录补丁立即记一条未读", () => {
    const api = loadApp();
    api.ApiClient.setActiveSessionId = () => {};
    api.S.ceoSessionMessageCounts = { "web:a": 10, "web:b": 5 };
    api.S.ceoSessionUnread = { "web:a": 2 };
    api.S.ceoSessionHydrated = true;
    api.S.activeSessionId = "web:b";
    api.S.ceoSessions = [
        { session_id: "web:a", message_count: 10, session_family: "local" },
        { session_id: "web:b", message_count: 5, session_family: "local" },
    ];
    api.applyCeoSessionPatch({
        item: { session_id: "web:a", message_count: 11, session_family: "local", updated_at: "2026-12-09T07:20:00Z" },
        active_session_id: "web:b",
    });
    assert.equal(api.S.ceoSessionUnread["web:a"], 3);
});

test("目录计数回落时保留未读角标与基线", () => {
    const api = loadApp();
    api.S.ceoSessionMessageCounts = { "web:a": 11 };
    api.S.ceoSessionUnread = { "web:a": 3 };
    api.S.ceoSessionHydrated = true;
    api.syncCeoSessionUnreadState([
        { session_id: "web:a", message_count: 10 },
    ], "web:b");
    assert.equal(api.S.ceoSessionUnread["web:a"], 3);
    assert.equal(api.S.ceoSessionMessageCounts["web:a"], 11);
});

test("当前会话被标记为未读时，卡片立刻画角标", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:a";
    api.S.ceoSessionUnread = { "web:a": 0 };
    api.S.ceoSessionManualUnread = { "web:a": true };
    const html = api.renderCeoSessionCard({ session_id: "web:a", title: "A", message_count: 5 }, {});
    assert.ok(html.includes("ceo-session-unread"));
});




