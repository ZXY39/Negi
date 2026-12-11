const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {
    constructor(id = "") {
        this.id = id;
        this.hidden = false;
        this.disabled = false;
        this.value = "";
        this.innerHTML = "";
        this.textContent = "";
        this.attributes = {};
        this.style = {};
        this.scrollHeight = 48;
        this.dataset = {};
        this.classList = {
            add() {},
            remove() {},
            toggle() {},
            contains() { return false; },
        };
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return this.attributes[name];
    }

    removeAttribute(name) {
        delete this.attributes[name];
    }

    replaceChildren(...nodes) {
        this.innerHTML = "";
        for (const node of nodes) this.appendChild?.(node);
    }

    addEventListener() {}

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
    }
}

class StubHTMLElement extends StubElement {}
class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

class StubDocument {
    constructor(elements) {
        this.elements = elements;
    }

    getElementById(id) {
        return this.elements[id] || null;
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
    const elements = {
        "ceo-input": new StubHTMLTextAreaElement("ceo-input"),
        "ceo-send-btn": new StubHTMLButtonElement("ceo-send-btn"),
        "ceo-interject-btn": new StubHTMLButtonElement("ceo-interject-btn"),
        "ceo-attach-btn": new StubHTMLButtonElement("ceo-attach-btn"),
        "ceo-file-input": new StubHTMLInputElement("ceo-file-input"),
        "ceo-upload-list": new StubHTMLElement("ceo-upload-list"),
        "ceo-follow-up-queue": new StubHTMLElement("ceo-follow-up-queue"),
    };
    const document = new StubDocument(elements);
    const socket = {
        readyState: 1,
        sent: [],
        send(payload) {
            this.sent.push(JSON.parse(payload));
        },
    };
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
        document,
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
        ApiClient: {
            getActiveSessionId: () => "web:test",
            withdrawCeoQueuedFollowUp: async (sessionId, payload) => {
                context.__withdrawCalls = context.__withdrawCalls || [];
                context.__withdrawCalls.push({ sessionId, payload });
                return { ok: true };
            },
        },
        activeSessionIsReadonly: () => false,
        icons: () => {},
        renderPendingCeoUploads: () => {},
        syncCeoAttachButton: () => {},
        syncCeoSessionActions: () => {},
        syncActiveCeoComposerDraft: () => {},
        syncCeoInputHeight: () => {},
        clearCeoComposerDraft: () => {},
        addMsg: () => {},
        showToast: (payload) => {
            context.__showToastCalls = context.__showToastCalls || [];
            context.__showToastCalls.push(payload);
        },
        patchCeoSessionRuntimeState: () => false,
        setCeoSessionSnapshotCache: () => ({}),
        createPendingCeoTurn: () => ({}),
        normalizeUploadList: (items) => Array.isArray(items) ? items : [],
        summarizeUploads: () => "",
        hasRenderableText: (value) => !!String(value || "").trim(),
        requestCeoPause: () => { context.__pauseRequested = (context.__pauseRequested || 0) + 1; },
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}
        this.__testExports = {
            S,
            U,
            syncCeoPrimaryButton,
            handleCeoPrimaryAction,
            handleCeoError,
            setCeoQueuedFollowUps,
            removeCeoQueuedFollowUp,
            enqueueCeoFollowUp,
            applyCeoState,
            ensureActiveCeoTurn,
            getMergedCeoQueuedFollowUps,
            promoteRepresentedRuntimeSentCeoFollowUps,
            renderQueuedCeoFollowUps,
            flushCeoQueuedFollowUp,
            withdrawCeoQueuedFollowUp,
            discardCeoQueuedFollowUp,
            toggleCeoQueuedFollowUpExpansion,
            measureCeoFollowUpSingleLine,
            sendCeoMessage,
        };`,
        context
    );
    vm.runInContext(
        `
        addMsg = () => {};
    `,
        context
    );
    context.__testExports.S.ceoWs = socket;
    context.__testExports.S.activeSessionId = "web:test";
    return {
        ...context.__testExports,
        socket,
        __context: context,
    };
}

test("primary button is disabled when idle and composer is empty", () => {
    const { S, U, syncCeoPrimaryButton } = loadApp();
    S.ceoTurnActive = false;
    U.ceoInput.value = "";

    syncCeoPrimaryButton();

    assert.equal(U.ceoSend.disabled, true);
    assert.match(U.ceoSend.innerHTML, /发送/);
});

test("removing a queued follow-up re-renders the visible queue", () => {
    const { U, setCeoQueuedFollowUps, removeCeoQueuedFollowUp } = loadApp();

    setCeoQueuedFollowUps("web:test", [
        { id: "first", text: "first follow-up" },
        { id: "second", text: "second follow-up" },
    ]);
    assert.equal(U.ceoFollowUpQueue.hidden, false);
    assert.match(U.ceoFollowUpQueue.innerHTML, /first follow-up/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /second follow-up/);

    removeCeoQueuedFollowUp("web:test", "first");

    assert.equal(U.ceoFollowUpQueue.hidden, false);
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /first follow-up/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /second follow-up/);
});

test("queued follow-up list renders chips without a queue title block", () => {
    const { U, setCeoQueuedFollowUps } = loadApp();

    setCeoQueuedFollowUps("web:test", [
        { id: "only", text: "only follow-up" },
    ]);

    assert.equal(U.ceoFollowUpQueue.hidden, false);
    assert.match(U.ceoFollowUpQueue.innerHTML, /only follow-up/);
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /ceo-follow-up-queue-title/);
});

test("primary button shows send when there is input during an active turn", () => {
    const { S, U, syncCeoPrimaryButton } = loadApp();
    S.ceoTurnActive = true;
    U.ceoInput.value = "前10个";

    syncCeoPrimaryButton();

    assert.equal(U.ceoSend.disabled, false);
    assert.match(U.ceoSend.innerHTML, /发送/);
});

test("interject button appears only while a turn runs and the composer has payload", () => {
    const { S, U, syncCeoPrimaryButton } = loadApp();

    // 没有活跃回合：中途发送不存在，插话档不出现。
    syncCeoPrimaryButton();
    assert.equal(U.ceoInterject.hidden, true);

    // 有回合但没有输入：主按钮此时是暂停，插话也没有可发的正文。
    S.ceoTurnActive = true;
    syncCeoPrimaryButton();
    assert.equal(U.ceoInterject.hidden, true);

    // 有回合 + 有输入：插话入口出现，和主发送按钮并存。
    U.ceoInput.value = "先停一下，看这个";
    syncCeoPrimaryButton();
    assert.equal(U.ceoInterject.hidden, false);
    assert.equal(U.ceoInterject.disabled, false);
});

test("interject send hands the follow-up over as an interrupt, not after-turn", () => {
    const { S, U, socket, sendCeoMessage } = loadApp();
    S.ceoTurnActive = true;
    U.ceoInput.value = "先停一下";

    sendCeoMessage({ interject: true });

    assert.equal(socket.sent.length, 1);
    assert.equal(socket.sent[0].type, "client.user_message");
    // 插话走的就是服务端现成的 after_turn=false：本轮在下一个工具批次结束时收尾。
    assert.equal(socket.sent[0].after_turn, false);
    assert.equal(socket.sent[0].messages.length, 1);
    assert.equal(socket.sent[0].messages[0].text, "先停一下");
    const local = S.ceoQueuedFollowUps["web:test"][0];
    assert.equal(local.after_turn, false);
    assert.ok(String(local.runtime_sent_at || ""));
    // 已转出也不能再把插话写成「本轮结束后发送」：那会把它说成本轮自然收尾后才发。
    assert.match(U.ceoFollowUpQueue.innerHTML, /插话即将发送/);
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /本轮结束后发送/);
});

test("server mirror keeps an after-turn entry labeled as next-round, an interrupt as sent", () => {
    const { U, applyCeoState } = loadApp();

    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            {
                content: "等这轮完再发",
                attachments: [],
                metadata: { _transcript_turn_id: "t-after", _queued_follow_up_after_turn: true },
            },
            {
                content: "现在就停下",
                attachments: [],
                metadata: { _transcript_turn_id: "t-interrupt" },
            },
        ],
    });

    assert.match(U.ceoFollowUpQueue.innerHTML, /等这轮完再发/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /本轮结束后发送/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /插话即将发送/);
});

test("sending while a turn is active hands the follow-up to the runtime for after-turn dispatch", () => {
    const { S, U, handleCeoPrimaryAction, socket, __context } = loadApp();
    S.ceoTurnActive = true;
    U.ceoInput.value = "前10个";

    handleCeoPrimaryAction();

    assert.equal(__context.__pauseRequested || 0, 0);
    assert.equal(Array.isArray(S.ceoQueuedFollowUps?.["web:test"]), true);
    assert.equal(S.ceoQueuedFollowUps["web:test"].length, 1);
    // 不打断这一轮，但必须现在就交给 runtime 排队：标签页关掉、刷新或切到别的会话后，
    // 由服务端在本轮结束时接棒，而不是等这个浏览器回来再发。
    assert.equal(socket.sent.length, 1);
    assert.equal(socket.sent[0].type, "client.user_message");
    assert.equal(socket.sent[0].after_turn, true);
    assert.equal(socket.sent[0].messages.length, 1);
    assert.equal(socket.sent[0].messages[0].text, "前10个");
    assert.equal(S.ceoQueuedFollowUps["web:test"][0].text, "前10个");
    assert.ok(String(S.ceoQueuedFollowUps["web:test"][0].runtime_sent_at || ""));
    assert.equal(U.ceoFollowUpQueue.hidden, false);
    assert.match(U.ceoFollowUpQueue.innerHTML, /前10个/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /本轮结束后发送/);
    assert.equal((__context.__showToastCalls || []).length, 0);
});

test("chip offers 插话 only for unsent items while a turn runs", () => {
    const { S, U, setCeoQueuedFollowUps } = loadApp();
    S.ceoTurnActive = true;
    setCeoQueuedFollowUps("web:test", [{ id: "draft", text: "还没发出去的补充" }]);

    // 插话是唯一带文字的那颗，图标在左、文字在右。
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-flush="draft"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /<i data-lucide="send"><\/i><span>插话<\/span>/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-withdraw="draft"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-remove="draft"/);
    // 编辑是"取回正文继续改"，图标用铅笔；左下转弯箭头读起来像"撤回/回车"。
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-lucide="pencil"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-lucide="trash-2"/);
    // 三颗都带悬停文字（图标按钮没有可见文案，功能只能在这里说）。
    assert.match(U.ceoFollowUpQueue.innerHTML, /title="编辑：把正文取回输入框继续改"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /title="删除这条待发送补充"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /title="插话：当前这轮跑完手上的工具就停下，这条接着发"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /title="展开正文"/);
    // 没量过之前三角一律在（放得下与否要等排版，缺证据就不能藏入口）。
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /ceo-follow-up-expand[\s\S]{0,160}?hidden/);
    // 「已受理」不再画：条目还挂在输入区上面就代表没发出去。
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /已受理/);

    // 回合结束后没有"下一轮"可并，插话按钮不再出现，编辑与删除留着。
    S.ceoTurnActive = false;
    setCeoQueuedFollowUps("web:test", [{ id: "draft", text: "还没发出去的补充" }]);
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /data-follow-up-flush/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-withdraw="draft"/);
});

test("正文默认一行，点三角切到滚动块并活过重绘", () => {
    const { U, setCeoQueuedFollowUps, toggleCeoQueuedFollowUpExpansion } = loadApp();
    setCeoQueuedFollowUps("web:test", [{ id: "draft", text: "一条很长的补充正文" }]);

    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /is-expanded/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-lucide="chevron-down"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /aria-expanded="false"/);

    toggleCeoQueuedFollowUpExpansion("draft");
    assert.match(U.ceoFollowUpQueue.innerHTML, /ceo-follow-up-chip is-expanded/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-lucide="chevron-up"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /aria-expanded="true"/);

    // 队列每帧重画，展开态必须跟着条目 id 活下来；再点一次收回。
    U.ceoFollowUpQueue.innerHTML = "";
    toggleCeoQueuedFollowUpExpansion("draft");
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /is-expanded/);
});

test("已交给 runtime 的条目：插话换成“本轮结束后发送”，编辑与删除仍在", () => {
    const { S, U, setCeoQueuedFollowUps } = loadApp();
    S.ceoTurnActive = true;
    // 已转出去、服务端状态帧还没跟上的那一小段：runtime 已经持有它，不能再来一次"插话"。
    setCeoQueuedFollowUps("web:test", [
        { id: "sent", text: "已经转出去的补充", runtime_sent_at: "2026-09-24T18:00:00.000Z" },
    ]);

    assert.match(U.ceoFollowUpQueue.innerHTML, /已经转出去的补充/);
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /已受理/);
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /data-follow-up-flush/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /本轮结束后发送/);
    // 这一行仍可编辑与删除：两者都先撤服务端那一行，不会点完还挂在上方。
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-withdraw="sent"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-remove="sent"/);
});

test("立即发送 arms a single queued item on the runtime lane", () => {
    const { S, U, socket, setCeoQueuedFollowUps, flushCeoQueuedFollowUp } = loadApp();
    S.ceoTurnActive = true;
    setCeoQueuedFollowUps("web:test", [
        { id: "a", text: "第一条" },
        { id: "b", text: "第二条" },
    ]);

    assert.equal(flushCeoQueuedFollowUp("a"), true);

    assert.equal(socket.sent.length, 1);
    assert.equal(socket.sent[0].type, "client.user_message");
    // 插话是唯一会截停当前轮的那一档：帧上显式写 after_turn=false。
    assert.equal(socket.sent[0].after_turn, false);
    // 只武装点的那一条：另一条继续留在浏览器队列里等收尾。
    assert.equal(socket.sent[0].messages.length, 1);
    assert.equal(socket.sent[0].messages[0].text, "第一条");
    const local = S.ceoQueuedFollowUps["web:test"];
    assert.ok(String(local.find((item) => item.id === "a").runtime_sent_at || ""));
    assert.equal(String(local.find((item) => item.id === "b").runtime_sent_at || ""), "");
    assert.match(U.ceoFollowUpQueue.innerHTML, /第二条/);
    // 点完插话当帧就换成状态提示，不等服务端镜像帧。
    assert.match(U.ceoFollowUpQueue.innerHTML, /本轮结束后发送/);
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /data-follow-up-flush="a"/);
});

test("撤下服务端条目时本地在飞副本一起清掉，不复活成幽灵", async () => {
    const api = loadApp();
    const { U, applyCeoState, setCeoQueuedFollowUps, getMergedCeoQueuedFollowUps, withdrawCeoQueuedFollowUp } = api;
    setCeoQueuedFollowUps("web:test", [
        { id: "local-sent", text: "同一条", runtime_sent_at: "2026-09-21T13:06:01" },
    ]);
    applyCeoState({
        status: "running",
        queued_follow_up_messages: [
            { content: "同一条", attachments: [], metadata: { _transcript_turn_id: "t-2" } },
        ],
    });
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 1);

    assert.equal(await withdrawCeoQueuedFollowUp("server:t-2"), true);

    // 服务端镜像撤下后，本地那份 runtime_sent_at 副本不得从去重里重新冒出来：
    // 它没有动作按钮，也不会再发送，只会永远卡在输入区上方。
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0);
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("清理已交给 runtime 的副本时不误删同文的未发送草稿", async () => {
    const api = loadApp();
    const { setCeoQueuedFollowUps, applyCeoState, getMergedCeoQueuedFollowUps, discardCeoQueuedFollowUp } = api;
    setCeoQueuedFollowUps("web:test", [
        { id: "sent", text: "同一条", runtime_sent_at: "2026-09-21T13:06:01" },
        { id: "draft", text: "同一条" },
    ]);
    applyCeoState({
        status: "running",
        queued_follow_up_messages: [
            { content: "同一条", attachments: [], metadata: { _transcript_turn_id: "t-20" } },
        ],
    });

    // 镜像代表的是已经交出去的那一份，用户另写的未发送草稿不属于它。
    const merged = getMergedCeoQueuedFollowUps("web:test");
    assert.equal(merged.length, 2);
    assert.equal(merged.filter((item) => item.id === "draft").length, 1);

    assert.equal(await discardCeoQueuedFollowUp("server:t-20"), true);
    const remaining = getMergedCeoQueuedFollowUps("web:test");
    assert.equal(remaining.length, 1);
    assert.equal(remaining[0].id, "draft");
});

test("在飞条目在 turn_id 回来前被编辑：立即消失、不发送，镜像到达后补撤服务端", async () => {
    const api = loadApp();
    const { S, U, applyCeoState, setCeoQueuedFollowUps, withdrawCeoQueuedFollowUp, socket, __context } = api;
    S.ceoTurnActive = true;
    setCeoQueuedFollowUps("web:test", [
        { id: "sent", text: "还在飞的补充", runtime_sent_at: "2026-09-24T18:00:00.000Z" },
    ]);
    U.ceoInput.value = "";

    assert.equal(await withdrawCeoQueuedFollowUp("sent"), true);

    // 点击当帧就退场并回填输入框；此时还没有 turn_id，先不碰服务端。
    assert.equal(U.ceoFollowUpQueue.hidden, true);
    assert.equal(U.ceoInput.value, "还在飞的补充");
    assert.equal((__context.__withdrawCalls || []).length, 0);
    assert.equal(socket.sent.length, 0);

    // 镜像帧带着 turn_id 回来：自动补一次服务端撤回，条目不会再出现在上方。
    applyCeoState({
        status: "running",
        queued_follow_up_messages: [
            { content: "还在飞的补充", attachments: [], metadata: { _transcript_turn_id: "t-11" } },
        ],
    });
    await new Promise((resolve) => setTimeout(resolve, 0));

    const calls = __context.__withdrawCalls || [];
    assert.equal(calls.length, 1);
    assert.equal(calls[0].payload.turn_id, "t-11");
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("在飞条目在 turn_id 回来前被删除：立即消失、不回填、不发送", async () => {
    const api = loadApp();
    const { S, U, setCeoQueuedFollowUps, discardCeoQueuedFollowUp, socket } = api;
    S.ceoTurnActive = true;
    setCeoQueuedFollowUps("web:test", [
        { id: "sent", text: "还在飞的补充", runtime_sent_at: "2026-09-24T18:00:00.000Z" },
    ]);
    U.ceoInput.value = "";

    assert.equal(await discardCeoQueuedFollowUp("sent"), true);

    assert.equal(U.ceoFollowUpQueue.hidden, true);
    assert.equal(U.ceoInput.value, "");
    assert.equal(socket.sent.length, 0);
});

test("撤回已受理条目走服务端删除并回填输入框", async () => {
    const api = loadApp();
    const { S, U, applyCeoState, withdrawCeoQueuedFollowUp, __context } = api;
    applyCeoState({
        status: "running",
        queued_follow_up_messages: [
            { content: "压缩途中发的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });
    U.ceoInput.value = "";

    assert.equal(await withdrawCeoQueuedFollowUp("server:t-9"), true);

    const calls = __context.__withdrawCalls || [];
    assert.equal(calls.length, 1);
    assert.equal(calls[0].sessionId, "web:test");
    assert.equal(calls[0].payload.turn_id, "t-9");
    // 撤回的落点是输入框，不是转录：回填后可继续编辑，不自动发送。
    assert.equal(U.ceoInput.value, "压缩途中发的那条");
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("撤回未受理条目不碰服务端，只把内容还给输入框", async () => {
    const api = loadApp();
    const { S, U, setCeoQueuedFollowUps, withdrawCeoQueuedFollowUp, __context } = api;
    S.ceoTurnActive = true;
    setCeoQueuedFollowUps("web:test", [{ id: "draft", text: "写错了要改", uploads: [] }]);
    U.ceoInput.value = "";

    assert.equal(await withdrawCeoQueuedFollowUp("draft"), true);

    assert.equal((__context.__withdrawCalls || []).length, 0);
    assert.equal(U.ceoInput.value, "写错了要改");
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("state snapshot with a runtime-held queue paints the accepted chip", () => {
    const { U, applyCeoState, getMergedCeoQueuedFollowUps } = loadApp();

    applyCeoState({
        status: "idle",
        queued_follow_up_messages: [
            { content: "压缩途中发的那条", attachments: [], metadata: { _transcript_turn_id: "t-1" } },
        ],
    });

    // 换标签页/重启后 sessionStorage 是空的，这条候选只能由服务端状态快照画出来。
    assert.equal(U.ceoFollowUpQueue.hidden, false);
    assert.match(U.ceoFollowUpQueue.innerHTML, /压缩途中发的那条/);
    // 已受理不再写成文字；条目还在队列里就是"还没被那一轮接走"。
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /已受理/);
    // 服务端排队里的条目一样可以编辑与删除（两颗都对应服务端那一行）。
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-withdraw="server:t-1"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-remove="server:t-1"/);
    // 已经交给 runtime 排队了，插话那颗不再出现。
    assert.doesNotMatch(U.ceoFollowUpQueue.innerHTML, /data-follow-up-flush/);
    const merged = getMergedCeoQueuedFollowUps("web:test");
    assert.equal(merged.length, 1);
    assert.equal(merged[0].accepted_by_runtime, true);
    assert.equal(merged[0].id, "server:t-1");
});

test("删除已受理条目撤下服务端那一行但不回填输入框", async () => {
    const api = loadApp();
    const { U, applyCeoState, discardCeoQueuedFollowUp, __context } = api;
    applyCeoState({
        status: "running",
        queued_follow_up_messages: [
            { content: "压缩途中发的那条", attachments: [], metadata: { _transcript_turn_id: "t-8" } },
        ],
    });
    U.ceoInput.value = "";

    assert.equal(await discardCeoQueuedFollowUp("server:t-8"), true);

    const calls = __context.__withdrawCalls || [];
    assert.equal(calls.length, 1);
    assert.equal(calls[0].payload.turn_id, "t-8");
    // 与编辑的分工：删除只把条目弄走，正文不进输入框。
    assert.equal(U.ceoInput.value, "");
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("a follow-up the runtime already holds is not painted twice", () => {
    const { U, applyCeoState, setCeoQueuedFollowUps, getMergedCeoQueuedFollowUps } = loadApp();
    setCeoQueuedFollowUps("web:test", [
        { id: "local-sent", text: "同一条", runtime_sent_at: "2026-09-21T13:06:01" },
    ]);

    applyCeoState({
        status: "idle",
        queued_follow_up_messages: [
            { content: "同一条", attachments: [], metadata: { _transcript_turn_id: "t-2" } },
        ],
    });

    const merged = getMergedCeoQueuedFollowUps("web:test");
    assert.equal(merged.length, 1);
    assert.equal(merged[0].id, "server:t-2");
    assert.equal((U.ceoFollowUpQueue.innerHTML.match(/同一条/g) || []).length, 1);
});

test("an unsent local draft stays removable beside the server queue", () => {
    const { S, U, applyCeoState, setCeoQueuedFollowUps, getMergedCeoQueuedFollowUps } = loadApp();
    setCeoQueuedFollowUps("web:test", [{ id: "local-unsent", text: "还没发出去的" }]);
    // 会话忙（压缩在途就是这个形状）：空闲快照会触发浏览器自己把未发送的草稿发出去。
    S.ceoSessionBusy = true;

    applyCeoState({
        status: "idle",
        queued_follow_up_messages: [
            { content: "服务端已在排队", attachments: [], metadata: { _transcript_turn_id: "t-3" } },
        ],
    });

    const merged = getMergedCeoQueuedFollowUps("web:test");
    // 不用 deepEqual：app 跑在 vm 沙箱里，沙箱内新建的数组与宿主 Array.prototype 不同域。
    assert.equal(merged.length, 2);
    assert.equal(merged[0].text, "服务端已在排队");
    assert.equal(merged[1].text, "还没发出去的");
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-remove="local-unsent"/);
    assert.match(U.ceoFollowUpQueue.innerHTML, /data-follow-up-remove="server:t-3"/);
});

function fakeChip({ id, clientWidth, scrollWidth, expanded = false, hidden = false }) {
    const name = new StubHTMLElement("name");
    name.clientWidth = clientWidth;
    name.scrollWidth = scrollWidth;
    const button = new StubHTMLElement("expand");
    button.hidden = hidden;
    const classes = new Set(expanded ? ["is-expanded"] : []);
    const chip = new StubHTMLElement("chip");
    chip.dataset.followUpId = id;
    // 桩 classList 是空实现，这里换成集合，断言才看得见摘类名的动作。
    chip.classList = {
        contains: (token) => classes.has(token),
        add: (token) => classes.add(token),
        remove: (token) => classes.delete(token),
    };
    chip.querySelector = (selector) => {
        if (selector === ".ceo-follow-up-name") return name;
        if (selector === ".ceo-follow-up-expand") return button;
        return null;
    };
    return { chip, button, classes };
}

test("一行放得下的条目收掉三角，放不下的留着", () => {
    const { U, measureCeoFollowUpSingleLine } = loadApp();
    const fits = fakeChip({ id: "short", clientWidth: 320, scrollWidth: 300 });
    const overflows = fakeChip({ id: "long", clientWidth: 320, scrollWidth: 900 });
    U.ceoFollowUpQueue.querySelectorAll = () => [fits.chip, overflows.chip];

    measureCeoFollowUpSingleLine();

    assert.equal(fits.button.hidden, true);
    assert.equal(overflows.button.hidden, false);
});

test("展开着的行不参与测量，宽度未知的行不下结论", () => {
    const { U, measureCeoFollowUpSingleLine } = loadApp();
    const expanded = fakeChip({ id: "open", clientWidth: 320, scrollWidth: 120, expanded: true, hidden: false });
    const unmeasured = fakeChip({ id: "hidden-panel", clientWidth: 0, scrollWidth: 0, hidden: false });
    U.ceoFollowUpQueue.querySelectorAll = () => [expanded.chip, unmeasured.chip];

    measureCeoFollowUpSingleLine();

    // 展开态的正文盒是换行排版的，量出来永远"放得下"，按这个结论收就会点开即塌。
    assert.equal(expanded.button.hidden, false);
    assert.equal(expanded.classes.has("is-expanded"), true);
    assert.equal(unmeasured.button.hidden, false);
});

test("量出放得下之后，重画不再画那颗三角", () => {
    const { U, setCeoQueuedFollowUps, measureCeoFollowUpSingleLine } = loadApp();
    U.ceoFollowUpQueue.querySelectorAll = () => [
        fakeChip({ id: "draft", clientWidth: 320, scrollWidth: 300 }).chip,
    ];
    setCeoQueuedFollowUps("web:test", [{ id: "draft", text: "一句话的补充" }]);
    assert.equal(/data-follow-up-expand="draft"/.test(U.ceoFollowUpQueue.innerHTML), true);

    measureCeoFollowUpSingleLine();
    U.ceoFollowUpQueue.querySelectorAll = () => [];
    setCeoQueuedFollowUps("web:test", [{ id: "draft", text: "一句话的补充" }]);

    const expandTag = U.ceoFollowUpQueue.innerHTML.match(/<button[^>]*ceo-follow-up-expand[^>]*>/)?.[0] || "";
    assert.match(expandTag, /hidden/);
});

test("409 撤下失败被当成退场信号：条目摘掉、提示是 info", async () => {
    const api = loadApp();
    const { U, applyCeoState, withdrawCeoQueuedFollowUp, __context } = api;
    applyCeoState({
        status: "idle",
        queued_follow_up_messages: [
            { content: "已被本轮接走的补充", attachments: [], metadata: { _transcript_turn_id: "t-7" } },
        ],
    });
    // 先证条目真的画出来了：回合运行中服务端会隐藏 pending 行，用 idle 帧才有候选条。
    assert.match(U.ceoFollowUpQueue.innerHTML, /已被本轮接走的补充/);
    // app.js 顶层的 function showToast 会盖掉沙箱里的桩，所以观察点要装在 vm 的全局上。
    const toasts = [];
    __context.showToast = (payload) => { toasts.push(payload); };
    __context.ApiClient = {
        ...__context.ApiClient,
        withdrawCeoQueuedFollowUp: async () => {
            const error = new Error("HTTP 409");
            error.status = 409;
            error.code = "follow_up_not_queued";
            throw error;
        },
    };

    assert.equal(await withdrawCeoQueuedFollowUp("server:t-7"), false);

    // 服务端说"这条已不在队列"，条目就不该继续占位等人再点一次同样的错。
    assert.equal(U.ceoFollowUpQueue.hidden, true);
    assert.equal(toasts.length, 1);
    assert.equal(toasts[0].kind, "info");
    assert.match(toasts[0].title, /已被本轮接走/);
});

test("一帧说没在跑，但本地回合未收尾且帧里还有未了结的活 ⇒ 不许放行派发", () => {
    const { S, applyCeoState } = loadApp();
    // 直接摆一个未收尾的本地回合（reply.final 还没到），不依赖建泡桩的形状。
    S.ceoPendingTurns = [{ source: "user", turnId: "t-live" }];
    S.ceoTurnActive = true;

    applyCeoState({ status: "idle", is_running: false, source: "user", turn_id: "t-live", pending_tool_calls: ["call-1"] });
    assert.equal(S.ceoTurnActive, true);

    // 帧里什么都没有了：这就是服务端自己说"没事了"，照常放行。
    applyCeoState({ status: "idle", is_running: false, source: "user", turn_id: "t-live" });
    assert.equal(S.ceoTurnActive, false);
});

test("补充消息被本轮接走之后，迟到的排队读数不得把它画回候选条", () => {
    const { U, applyCeoState, getMergedCeoQueuedFollowUps, promoteRepresentedRuntimeSentCeoFollowUps } = loadApp();

    // 点过插话：runtime 持有它，每帧状态读数把它当"排队中"报回来，候选条因此还在。
    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "插话的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 1);

    // 在飞帧显示本轮已经带上同一条（turn_id 同号）⇒ 这条补充从此不再是待发送。
    // 断言用长度而不是 deepEqual：沙箱里造的 Array 与测试域的 Array 不同 realm，deepStrictEqual 会判不等。
    promoteRepresentedRuntimeSentCeoFollowUps("web:test", [
        { role: "user", content: "正在跑的那条提问" },
        { role: "user", content: "插话的那条", turn_id: "t-9" },
    ]);
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0);
    assert.equal(U.ceoFollowUpQueue.hidden, true);

    // 迟到的旧读数再报一遍同样的排队条目：已接走的账是永久的，不能因为它再出现一次。
    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "插话的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0);
});

test("被接走的镜像条目也要画出用户气泡（本地 runtime_sent 副本已被并掉）", () => {
    const api = loadApp();
    const { U, applyCeoState, promoteRepresentedRuntimeSentCeoFollowUps, getMergedCeoQueuedFollowUps } = api;
    api.__context.__msgCalls = [];
    vm.runInContext("addMsg = (text, role) => { __msgCalls.push({ text, role }); };", api.__context);

    // 插话已被服务端受理：镜像帧到达后本地 runtime_sent 副本并进镜像，本地队列里没有它了。
    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "插话的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 1);

    // 回合在工具边界收尾、补充由下一轮接走：在飞帧带上同一条（同 turn_id）。
    const promoted = promoteRepresentedRuntimeSentCeoFollowUps("web:test", [
        { role: "user", content: "插话的那条", turn_id: "t-9", timestamp: "2026-11-09T12:24:41" },
    ]);

    assert.equal(api.__context.__msgCalls.length, 1, "镜像条目也必须画出用户气泡，不能只退候选条");
    assert.equal(api.__context.__msgCalls[0].text, "插话的那条");
    assert.equal(api.__context.__msgCalls[0].role, "user");
    assert.equal(promoted.length, 0, "默认返回值仍是本地副本；镜像那半不需要它");
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0, "候选条要退场");
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("真实发帧顺序：drain 的空队列 state 先到、在飞帧后到，也要画出用户气泡", () => {
    const api = loadApp();
    const { U, applyCeoState, promoteRepresentedRuntimeSentCeoFollowUps, getMergedCeoQueuedFollowUps } = api;
    api.__context.__msgCalls = [];
    vm.runInContext("addMsg = (text, role) => { __msgCalls.push({ text, role }); };", api.__context);

    // 插话受理：镜像帧带着 turn_id 到达，本地 runtime_sent 副本并进镜像。
    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "插话的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });

    // 回合链尾 drain 取走队列后先广播空队列 state，新回合的在飞帧还在后面
    // （websocket_ceo.py 的 _run_user_turn 循环）：候选条退场，但识别不能跟着失明。
    applyCeoState({ status: "idle", is_running: false, queued_follow_up_messages: [] });
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0, "候选条随空队列退场");

    promoteRepresentedRuntimeSentCeoFollowUps("web:test", [
        { role: "user", content: "插话的那条", turn_id: "t-9", timestamp: "2026-11-24T12:00:00" },
    ]);
    assert.equal(api.__context.__msgCalls.length, 1, "空队列帧先到也不许吞掉用户气泡");
    assert.equal(api.__context.__msgCalls[0].text, "插话的那条");
    assert.equal(api.__context.__msgCalls[0].role, "user");
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("armed 账画过即销：迟到的排队读数与重复在飞帧不得重画气泡", () => {
    const api = loadApp();
    const { applyCeoState, promoteRepresentedRuntimeSentCeoFollowUps, getMergedCeoQueuedFollowUps } = api;
    api.__context.__msgCalls = [];
    vm.runInContext("addMsg = (text, role) => { __msgCalls.push({ text, role }); };", api.__context);

    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "插话的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });
    applyCeoState({ status: "idle", is_running: false, queued_follow_up_messages: [] });
    promoteRepresentedRuntimeSentCeoFollowUps("web:test", [
        { role: "user", content: "插话的那条", turn_id: "t-9" },
    ]);
    assert.equal(api.__context.__msgCalls.length, 1);

    // 迟到的旧 state 又把这条报回队列，随后又一帧在飞 patch 带同一条：只许有一个气泡。
    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "插话的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });
    promoteRepresentedRuntimeSentCeoFollowUps("web:test", [
        { role: "user", content: "插话的那条", turn_id: "t-9" },
    ]);
    assert.equal(api.__context.__msgCalls.length, 1, "接走账是永久的，不许重画");
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0, "迟到读数也不许画回候选条");
});

test("撤回的补充销掉 armed 账：后续帧不得把它画成气泡", async () => {
    const api = loadApp();
    const { applyCeoState, discardCeoQueuedFollowUp, promoteRepresentedRuntimeSentCeoFollowUps } = api;
    api.__context.__msgCalls = [];
    vm.runInContext("addMsg = (text, role) => { __msgCalls.push({ text, role }); };", api.__context);

    applyCeoState({
        status: "running",
        is_running: true,
        queued_follow_up_messages: [
            { content: "插话的那条", attachments: [], metadata: { _transcript_turn_id: "t-9" } },
        ],
    });
    const released = await discardCeoQueuedFollowUp("server:t-9");
    assert.equal(released, true);

    applyCeoState({ status: "idle", is_running: false, queued_follow_up_messages: [] });
    promoteRepresentedRuntimeSentCeoFollowUps("web:test", [
        { role: "user", content: "插话的那条", turn_id: "t-9" },
    ]);
    assert.equal(api.__context.__msgCalls.length, 0, "撤回过的条目没有资格再画气泡");
});

test("失败回合的 ceo.error 带上本批用户消息时，本地在飞副本退场", () => {
    const { S, U, handleCeoError, setCeoQueuedFollowUps, getMergedCeoQueuedFollowUps } = loadApp();
    S.ceoTurnActive = true;
    setCeoQueuedFollowUps("web:test", [
        { id: "sent", text: "插话的那条", runtime_sent_at: "2026-09-24T18:00:00.000Z" },
    ]);
    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 1);

    handleCeoError({
        code: "turn_failed",
        message: "boom",
        source: "user",
        turn_id: "t-1",
        user_messages: [{ role: "user", content: "插话的那条", turn_id: "t-1", attachments: [] }],
    });

    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 0);
    assert.equal(U.ceoFollowUpQueue.hidden, true);
});

test("旧帧没有 user_messages 时，失败事件不会误删本地在飞副本", () => {
    const { S, handleCeoError, setCeoQueuedFollowUps, getMergedCeoQueuedFollowUps } = loadApp();
    S.ceoTurnActive = true;
    setCeoQueuedFollowUps("web:test", [
        { id: "sent", text: "插话的那条", runtime_sent_at: "2026-09-24T18:00:00.000Z" },
    ]);

    handleCeoError({ code: "turn_failed", message: "boom", source: "user", turn_id: "t-1" });

    assert.equal(getMergedCeoQueuedFollowUps("web:test").length, 1);
});
