const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.className = "";
        this.hidden = false;
        this.textContent = "";
        this._innerHTML = "";
        this._selectors = {};
        this.attributes = {};
        this.style = {};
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
        };
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
        if (!this._innerHTML.includes("assistant-text")) return;
        const assistantText = new StubHTMLElement();
        const assistantMatch = this._innerHTML.match(/<div class="assistant-text pending">([\s\S]*?)<\/div>/);
        assistantText.className = "assistant-text pending";
        assistantText.textContent = assistantMatch ? assistantMatch[1].replace(/<[^>]+>/g, "").trim() : "";
        assistantText._innerHTML = assistantMatch ? assistantMatch[1] : "";
        this._selectors[".assistant-text"] = assistantText;
        this._selectors[".interaction-flow"] = new StubHTMLElement();
        this._selectors[".interaction-flow-meta"] = new StubHTMLElement();
        this._selectors[".interaction-flow-list"] = new StubHTMLElement();
        this._selectors[".interaction-flow-footer"] = new StubHTMLElement();
        this._selectors[".interaction-flow-toggle"] = new StubHTMLButtonElement();
    }

    get innerHTML() {
        return this._innerHTML;
    }

    replaceChildren(...nodes) {
        this.innerHTML = "";
        for (const node of nodes) this.appendChild(node);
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

    removeAttribute(name) {
        delete this.attributes[name];
    }

    appendChild(child) {
        this._lastChild = child;
        return child;
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

class StubDocument {
    getElementById() {
        return null;
    }

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
    }

    addEventListener() {}

    createElement() {
        return new StubHTMLElement();
    }
}

function loadApp() {
    const markdownCalls = [];
    const rafQueue = [];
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
        window: {},
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        HTMLInputElement: StubHTMLInputElement,
        HTMLTextAreaElement: StubHTMLTextAreaElement,
        HTMLSelectElement: StubHTMLSelectElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: {
            parse: (value) => {
                markdownCalls.push(String(value));
                return String(value);
            },
        },
        DOMPurify: { sanitize: (value) => String(value) },
        structuredClone: global.structuredClone,
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => {
            rafQueue.push(callback);
            return rafQueue.length;
        },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {
            this.readyState = 0;
            this.close = () => {};
            this.send = () => {};
        },
        ApiClient: {
            getCeoWsUrl: (sessionId) => `ws://test/api/ws/ceo?session_id=${encodeURIComponent(String(sessionId || ""))}`,
        },
        addEventListener() {},
        removeEventListener() {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}
        this.__testExports = {
            S,
            U,
            createPendingCeoTurn,
            queueCeoReplyDelta,
            flushCeoReplyDeltaBuffers,
            renderCeoAssistantTextIntoTurn,
            getCeoSessionSnapshotCache,
            setCeoSessionSnapshotCache,
            handleCeoWsUnparsableFrame,
        };`,
        context
    );
    vm.runInContext(
        `
        renderMarkdown = (value) => {
            globalThis.__markdownCalls.push(String(value));
            return String(value);
        };
        `,
        Object.assign(context, { __markdownCalls: markdownCalls })
    );
    context.__testExports.U.ceoFeed = {
        scrollTop: 0,
        scrollHeight: 0,
        clientHeight: 0,
        appended: [],
        appendChild(element) {
            this.appended.push(element);
            return element;
        },
    };
    return {
        ...context.__testExports,
        markdownCalls,
        flushFrames() {
            while (rafQueue.length) {
                const callback = rafQueue.shift();
                callback();
            }
        },
    };
}

test("queueCeoReplyDelta updates assistant text with markdown rendering and coalesces by frame", () => {
    const {
        S,
        createPendingCeoTurn,
        queueCeoReplyDelta,
        getCeoSessionSnapshotCache,
        setCeoSessionSnapshotCache,
        markdownCalls,
        flushFrames,
    } = loadApp();

    S.activeSessionId = "web:shared";
    setCeoSessionSnapshotCache("web:shared", {
        inflight_turn: {
            source: "user",
            turn_id: "turn-stream-1",
            status: "running",
            assistant_text: "",
        },
    });
    const turn = createPendingCeoTurn("user");
    turn.turnId = "turn-stream-1";
    S.ceoPendingTurns.push(turn);

    queueCeoReplyDelta({ turn_id: "turn-stream-1", source: "user", text: "O", seq: 1 }, { sessionId: "web:shared" });
    queueCeoReplyDelta({ turn_id: "turn-stream-1", source: "user", text: "OK", seq: 2 }, { sessionId: "web:shared" });

    // 帧只在 flush 时落到气泡；两帧合并成一次渲染。
    assert.equal(markdownCalls.length, 0);
    assert.notEqual(S.ceoReplyDeltaFrameId, 0);

    flushFrames();

    assert.equal(String(turn.liveStreamText || ""), "OK");
    assert.equal(turn.flowEl.hidden, false);
    assert.ok(markdownCalls.length >= 1, "流式正文也要走 markdown 渲染");
    assert.equal(getCeoSessionSnapshotCache("web:shared")?.inflight_turn?.assistant_text, "OK");
});

test("运行时重启后 hub seq 从头计数：换回合的帧必须接管缓冲，不能被旧回合的高 seq 静默拒", () => {
    const {
        S,
        createPendingCeoTurn,
        queueCeoReplyDelta,
        setCeoSessionSnapshotCache,
        flushFrames,
    } = loadApp();

    S.activeSessionId = "web:shared";
    setCeoSessionSnapshotCache("web:shared", {
        inflight_turn: { source: "user", turn_id: "turn-old", status: "running", assistant_text: "" },
    });
    const oldTurn = createPendingCeoTurn("user");
    oldTurn.turnId = "turn-old";
    const newTurn = createPendingCeoTurn("user");
    newTurn.turnId = "turn-new";
    S.ceoPendingTurns.push(oldTurn, newTurn);

    queueCeoReplyDelta({ turn_id: "turn-old", source: "user", text: "旧回合的尾巴", seq: 7 }, { sessionId: "web:shared" });
    // 帧之间不 flush：缓冲里还留着 seq=7，模拟"运行时重启后新回合的第一帧序号更小"。
    // 旧写法在这里直接 return false，新回合从此再没有第二帧（seq 一直小于 7），
    // 表现就是回合在跑、气泡一直空。
    const accepted = queueCeoReplyDelta(
        { turn_id: "turn-new", source: "user", text: "重启后的第一帧", seq: 1 },
        { sessionId: "web:shared" }
    );
    assert.equal(accepted, true);

    flushFrames();

    assert.equal(String(newTurn.liveStreamText || ""), "重启后的第一帧");
    assert.equal(String(oldTurn.liveStreamText || ""), "");
});

test("同一回合内乱序的小序号仍然被拒，不能把已上屏的文本倒回去", () => {
    const {
        S,
        createPendingCeoTurn,
        queueCeoReplyDelta,
        setCeoSessionSnapshotCache,
        flushFrames,
    } = loadApp();

    S.activeSessionId = "web:shared";
    setCeoSessionSnapshotCache("web:shared", {
        inflight_turn: { source: "user", turn_id: "turn-same", status: "running", assistant_text: "" },
    });
    const turn = createPendingCeoTurn("user");
    turn.turnId = "turn-same";
    S.ceoPendingTurns.push(turn);

    queueCeoReplyDelta({ turn_id: "turn-same", source: "user", text: "第五帧", seq: 5 }, { sessionId: "web:shared" });
    assert.equal(
        queueCeoReplyDelta({ turn_id: "turn-same", source: "user", text: "第三帧", seq: 3 }, { sessionId: "web:shared" }),
        false
    );
    flushFrames();

    assert.equal(String(turn.liveStreamText || ""), "第五帧");
});

test("final assistant renderer re-renders markdown after streamed markdown", () => {
    const {
        S,
        createPendingCeoTurn,
        queueCeoReplyDelta,
        renderCeoAssistantTextIntoTurn,
        markdownCalls,
        flushFrames,
    } = loadApp();

    S.activeSessionId = "web:shared";
    const turn = createPendingCeoTurn("user");
    turn.turnId = "turn-stream-2";
    S.ceoPendingTurns.push(turn);

    queueCeoReplyDelta({ turn_id: "turn-stream-2", source: "user", text: "streamed text", seq: 1 }, { sessionId: "web:shared" });
    flushFrames();

    assert.ok(markdownCalls.length >= 1, "流式正文已经按 markdown 渲染过");

    renderCeoAssistantTextIntoTurn(turn, "**done**", { status: "completed" });

    assert.ok(markdownCalls.includes("**done**"), "收尾正文也要走同一条 markdown 渲染");
    // 测试里的 renderMarkdown 是记录桩，原样返回输入；这里只确认它被调过。
    assert.ok(String(turn.textEl.innerHTML || "").includes("**done**"));
});

test("解析不了的 WS 帧触发有界重连，而不是让这条车道永久静默", () => {
    const api = loadApp();
    api.S.activeSessionId = "web:ceo-delta";
    api.S.ceoWs = null;
    api.S.ceoWsParseResyncs = 0;

    api.handleCeoWsUnparsableFrame(new Error("bad frame"));

    assert.equal(api.S.ceoWsParseResyncs, 1);
    const firstSocket = api.S.ceoWs;
    assert.ok(firstSocket, "解析失败后必须重开一条 WS 重取快照");

    // 重连预算用尽后不再制造重连风暴。
    api.S.ceoWsParseResyncs = 3;
    api.handleCeoWsUnparsableFrame(new Error("bad frame"));
    api.handleCeoWsUnparsableFrame(new Error("bad frame"));
    assert.equal(api.S.ceoWs, firstSocket, "超过上限后不得再重连");

    // 接线：onmessage 必须包住 JSON.parse，收到干净快照即恢复预算。
    const onmessageBlock = APP_CODE.slice(
        APP_CODE.indexOf("S.ceoWs.onmessage = (ev) =>"),
        APP_CODE.indexOf('if (payload.type === "snapshot.ceo")')
    );
    assert.ok(onmessageBlock.includes("JSON.parse(ev.data)"), "onmessage 缺少帧解析");
    assert.ok(onmessageBlock.includes("handleCeoWsUnparsableFrame"), "JSON.parse 未被 try/catch 包住");
    assert.ok(APP_CODE.includes("S.ceoWsParseResyncs = 0;"), "成功快照未重置重连预算");
});
