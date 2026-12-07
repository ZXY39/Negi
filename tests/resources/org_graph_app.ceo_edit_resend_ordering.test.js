const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 编辑重发的时序契约：截断 → 重连 → **等完整握手快照落地** → 发送。
// 握手快照会整页重建一次，而截断后的转录里还没有刚发的那条消息：先发后到会把乐观
// 用户气泡整颗抹掉，后续 ceo.turn.patch 只补回合、不补用户气泡——症状是「重发后气泡
// 消失，刷新才出现」。尾窗帧（partial）不是权威快照，不算握手完成。

const APP_CODE = readFrontendSources(["api_client", "app"]).join("\n");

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
        this.scrollTop = 0;
        this.scrollHeight = 0;
        this.clientHeight = 0;
        this._innerHTML = "";
        this.classList = { add() {}, remove() {}, contains: () => false, toggle: () => false };
    }

    get innerHTML() {
        return this._innerHTML;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    replaceChildren(...nodes) {
        this.children = [];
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

const SESSION_ID = "web:ceo-s1";

function loadApp() {
    const sockets = [];
    class StubWebSocket {
        static CONNECTING = 0;
        static OPEN = 1;

        constructor(url) {
            this.url = url;
            this.readyState = 0;
            this.sent = [];
            this.onopen = null;
            this.onmessage = null;
            this.onclose = null;
            sockets.push(this);
        }

        send(payload) {
            this.sent.push(payload);
        }

        close() {
            this.readyState = 3;
            if (typeof this.onclose === "function") this.onclose();
        }

        open() {
            this.readyState = 1;
            if (typeof this.onopen === "function") this.onopen();
        }
    }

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
        WebSocket: StubWebSocket,
        addEventListener() {},
        removeEventListener() {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = { S, U, initCeoWs, submitCeoEditResend, activeSessionId };`,
        context
    );
    vm.runInContext(
        `
        globalThis.__sentPayloads = [];
        globalThis.__toasts = [];
        renderCeoSessions = () => {};
        syncCeoPrimaryButton = () => {};
        syncCeoSessionActions = () => {};
        renderQueuedCeoFollowUps = () => {};
        renderPendingCeoUploads = () => {};
        syncCeoInputHeight = () => {};
        resetCeoSessionState = () => {};
        exitCeoEditResendMode = () => {};
        clearCeoComposerDraft = () => {};
        clearCeoReplyDeltaBuffer = () => {};
        adoptCeoContextCompression = () => {};
        syncCeoApprovalFromSnapshotEntry = () => {};
        hideCeoSessionLoadingToast = () => {};
        showCeoSessionLoadingToast = () => {};
        renderCeoSnapshot = () => {};
        setCeoComposerUsagePinnedEntries = () => {};
        patchCeoSessionRuntimeState = () => false;
        scheduleSyncCeoComposerUsageOutline = () => {};
        scheduleCeoComposerUsageRefresh = () => {};
        ceoHistoryEditBusyReason = () => "";
        showToast = (options) => { globalThis.__toasts.push(options); };
        sendImmediateCeoMessage = (payload) => {
            globalThis.__sentPayloads.push(payload);
            return true;
        };
        ApiClient.truncateCeoSession = async () => ({ ok: true });
        ApiClient.getCeoWsUrl = () => "ws://test/api/ws/ceo";
        `,
        context
    );
    const api = context.__testExports;
    api.S.activeSessionId = SESSION_ID;
    api.S.ceoSessions = [{ session_id: SESSION_ID, is_readonly: false }];
    api.S.activeSessionFamily = "local";
    return { api, context, sockets };
}

function tick() {
    return new Promise((resolve) => setTimeout(resolve, 0));
}

function snapshotFrame(partial) {
    return {
        data: JSON.stringify({
            type: "snapshot.ceo",
            session_id: SESSION_ID,
            data: { messages: [], inflight_turn: null, ...(partial ? { partial: true } : {}) },
        }),
    };
}

test("编辑重发必须等完整握手快照落地后才发送", async () => {
    const { api, context, sockets } = loadApp();
    api.S.ceoEditResend = { sessionId: SESSION_ID, turnId: "t1" };

    const pending = api.submitCeoEditResend({ text: "重发的内容" });
    await tick();
    const socket = sockets[sockets.length - 1];
    assert.ok(socket, "截断后必须重连");
    socket.open();
    await tick();
    assert.equal(context.__sentPayloads.length, 0, "完整快照落地前不得发送");

    socket.onmessage(snapshotFrame(true));
    await tick();
    assert.equal(context.__sentPayloads.length, 0, "尾窗帧不算握手完成");

    socket.onmessage(snapshotFrame(false));
    await pending;
    assert.equal(context.__sentPayloads.length, 1, "完整快照落地后必须发送");
    assert.equal(context.__sentPayloads[0].text, "重发的内容");
});

test("连接在快照落地前断开时不得发送", async () => {
    const { api, context, sockets } = loadApp();
    api.S.ceoEditResend = { sessionId: SESSION_ID, turnId: "t1" };

    const pending = api.submitCeoEditResend({ text: "重发的内容" });
    await tick();
    const socket = sockets[sockets.length - 1];
    socket.open();
    await tick();
    socket.close();

    const sent = await pending;
    assert.equal(sent, false);
    assert.equal(context.__sentPayloads.length, 0);
    assert.ok(context.__toasts.length > 0, "截断已生效，必须回填输入框并提示");
});
