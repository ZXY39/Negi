const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const API_CLIENT_PATH = "g3ku/web/frontend/api_client.js";
const HTML_PATH = "g3ku/web/frontend/org_graph.html";
const CSS_PATH = "g3ku/web/frontend/org_graph.css";

const APP_CODE = readFrontendSources(["app"]).join("\n");
const API_CLIENT_CODE = readFrontendSources(["api_client"]).join("\n");
const HTML_CODE = fs.readFileSync(HTML_PATH, "utf8");
const CSS_CODE = fs.readFileSync(CSS_PATH, "utf8");

class StubElement {}

function makeClassList(owner) {
    const tokens = new Set();
    return {
        add: (name) => tokens.add(name),
        remove: (name) => tokens.delete(name),
        contains: (name) => tokens.has(name),
        toggle: (name, force) => {
            const shouldAdd = force === undefined ? !tokens.has(name) : !!force;
            if (shouldAdd) tokens.add(name);
            else tokens.delete(name);
            return shouldAdd;
        },
        _tokens: tokens,
    };
}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.hidden = false;
        this.disabled = false;
        this.textContent = "";
        this.className = "";
        this.dataset = {};
        this.attributes = {};
        this.style = {
            values: {},
            setProperty(name, value) {
                this.values[name] = String(value);
            },
            removeProperty(name) {
                delete this.values[name];
            },
        };
        this.children = [];
        this.scrollTop = 0;
        this.scrollHeight = 400;
        this.clientHeight = 300;
        this._innerHTML = "";
        this.classList = makeClassList(this);
    }

    addEventListener() {}
    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }
    removeAttribute(name) {
        delete this.attributes[name];
    }
    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }
    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }
    insertBefore(child, ref) {
        child.parentElement = this;
        const index = ref ? this.children.indexOf(ref) : -1;
        if (index < 0) this.children.push(child);
        else this.children.splice(index, 0, child);
        return child;
    }
    get parentNode() {
        return this.parentElement || null;
    }
    get nextSibling() {
        const siblings = this.parentElement?.children || [];
        return siblings[siblings.indexOf(this) + 1] || null;
    }
    remove() {
        if (!this.parentElement) return;
        this.parentElement.children = this.parentElement.children.filter((child) => child !== this);
        this.parentElement = null;
    }
    querySelector(selector) {
        const matched = this.querySelectorAll(selector);
        return matched.length ? matched[0] : null;
    }
    querySelectorAll(selector) {
        // 按选择器里出现的每一个类名都做包含匹配：只取第一个类名的话，
        // ".ceo-compression-divider.is-running" 会先命中同列表里的 paused 行，
        // 于是"摘掉进行中那条"实际摘掉的是别的东西。
        const needles = String(selector || "").split(",").map((part) =>
            part.trim().replace(/^\./, "").split(".").filter(Boolean)
        ).filter((list) => list.length);
        if (!needles.length) return [];
        return this.children.filter((child) => {
            const cls = ` ${String(child.className || "")} `;
            return needles.some((list) => list.every((needle) => cls.includes(` ${needle} `)));
        });
    }
    get lastElementChild() {
        return this.children[this.children.length - 1] || null;
    }

    set innerHTML(value) {
        const next = String(value);
        if (next === "") this.children = [];
        this._innerHTML = next;
    }

    get innerHTML() {
        return this._innerHTML;
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

function loadApp() {
    const clock = { now: 0 };
    // rAF 排成队列由测试按帧推进，才能分别验证「未满 2 秒松手」和「满 2 秒」两条分支。
    const frames = [];
    // setInterval 同样记成数组：压缩轮询要能一次一次手动触发才测得准容错。
    const intervals = [];

    class FakeDate {
        constructor() {}
        static now() {
            return clock.now;
        }
        toISOString() {
            return "2026-09-19T00:00:00.000Z";
        }
    }

    const context = {
        console,
        Date: FakeDate,
        JSON,
        Math,
        Number,
        String,
        Boolean,
        Array,
        Object,
        RegExp,
        Error,
        TypeError,
        Promise,
        setTimeout,
        clearTimeout,
        setInterval: (callback, ms) => {
            intervals.push({ callback, ms, cleared: false });
            return intervals.length;
        },
        clearInterval: (id) => {
            const entry = intervals[Number(id) - 1];
            if (entry) entry.cleared = true;
        },
        queueMicrotask,
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", origin: "http://localhost", pathname: "/org_graph.html" },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: {
            getElementById: () => null,
            createElement: () => new StubHTMLElement(),
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener: () => {},
            body: new StubHTMLElement(),
            documentElement: new StubHTMLElement(),
        },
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
        FormData,
        Blob,
        Headers,
        Request,
        Response,
        performance: { now: () => clock.now },
        requestAnimationFrame: (callback) => {
            frames.push(callback);
            return frames.length;
        },
        cancelAnimationFrame: (id) => {
            if (id > 0) frames[id - 1] = null;
        },
        WebSocket: function WebSocket() {},
        addEventListener: () => {},
        removeEventListener: () => {},
    };
    context.window = context;
    context.self = context;
    vm.createContext(context);
    vm.runInContext(
        `${API_CLIENT_CODE}\n${APP_CODE}
        this.__testExports = {
            S, U, ApiClient,
            beginCeoBrainHold, finishCeoBrainHold, ceoBrainHoldBlockedReason,
            activeCeoManualCompressionRunning, activeCeoSessionCompressionState,
            appendCeoCompressionDivider, syncCeoCompressionDivider,
            syncCeoCompressionRetryAffordances, removeCeoCompressionLiveDivider,
            normalizeCeoSnapshotMessage, activeCeoSessionHasHistory,
            setCeoSessionSnapshotCache, getCeoSessionSnapshotCache,
            applyCeoCompressionMarker, normalizeCeoSessionSnapshotCacheEntry,
            findCeoCompressionAnchor, normalizeCeoSnapshotCompressionMarker,
            refreshCeoComposerUsageEstimate, syncCeoModelModePanelUsage,
            startCeoContextCompressionPolling, applyCeoContextCompressionStatus,
            adoptCeoContextCompression, mirrorCeoContextCompression,
            convertCeoRunningDividerToTerminal, withCeoFeedBatch,
            CEO_BRAIN_LONG_PRESS_MS, CEO_COMPRESSION_POLL_FAIL_LIMIT,
        };`,
        context
    );
    const api = context.__testExports;
    api.clock = clock;
    api.intervals = intervals;
    api.pumpFrames = (count, stepMs = 1000) => {
        for (let index = 0; index < count; index += 1) {
            const callback = frames.shift();
            if (!callback) return index;
            clock.now += stepMs;
            callback();
        }
        return count;
    };
    api.pendingFetches = [];
    api.toasts = [];
    api.compressCalls = [];
    api.context = context;
    api.StubHTMLElement = StubHTMLElement;
    api.U.ceoFeed = new StubHTMLElement();
    api.U.ceoComposerUsageBrain = new StubHTMLElement();
    api.U.ceoComposerUsageBrainFill = new StubHTMLElement();
    api.U.ceoComposerUsageBrainRing = new StubHTMLElement();
    api.U.ceoModelModeBadge = new StubHTMLElement();
    api.U.ceoModelModePanel = new StubHTMLElement();
    api.U.ceoModelModeUsageFill = new StubHTMLElement();
    api.U.ceoModelModeUsageText = new StubHTMLElement();
    api.U.ceoInput = new StubHTMLTextAreaElement();
    api.S.activeSessionId = "web:test";
    api.S.ceoSessions = [];
    api.S.ceoUploads = [];
    context.showToast = (payload) => api.toasts.push(payload);
    context.openConfirm = (payload) => api.toasts.push({ confirm: payload });
    return api;
}

function dividers(feed) {
    return feed.children.filter((child) => String(child.className || "").includes("ceo-compression-divider"));
}

// 手动压缩的发起账本按会话记，测试直接落这一本账，不去碰已经删掉的旧全局槽。
function setManual(api, sessionId, status = "running") {
    api.S.ceoContextCompression[sessionId] = { status, pollId: null, pollFails: 0 };
}

function manualEntry(api, sessionId) {
    return api.S.ceoContextCompression[sessionId] || null;
}

test("长按未满 2 秒松手不发起压缩，进度环归零", () => {
    const api = loadApp();
    api.context.beginCeoContextCompression = (sessionId) => {
        api.compressCalls.push(sessionId);
    };

    api.beginCeoBrainHold({ button: 0, pointerType: "mouse" });
    api.pumpFrames(2);
    api.finishCeoBrainHold();

    assert.deepEqual(api.compressCalls, []);
    assert.equal(api.clock.now, 2000);
    assert.equal(api.U.ceoComposerUsageBrain.style.values["--ceo-brain-hold"], "0");
    assert.equal(api.U.ceoComposerUsageBrain.classList.contains("is-holding"), false);
    assert.equal(api.S.ceoBrainHold.active, false);
});

test("起手 200ms 内不显示进度环，之后才开始计时", () => {
    const api = loadApp();
    api.context.beginCeoContextCompression = (sessionId) => {
        api.compressCalls.push(sessionId);
    };
    const shell = api.U.ceoComposerUsageBrain;

    api.beginCeoBrainHold({ button: 0, pointerType: "mouse" });
    // 静置窗口内（第 100、200ms 两帧）既不计时也不起环。
    api.pumpFrames(2, 100);
    assert.equal(shell.style.values["--ceo-brain-hold"], "0");
    assert.equal(shell.classList.contains("is-holding"), false);
    assert.equal(api.clock.now, 200);

    // 过了起手窗口才开始填环：第 300ms 时按 (300-200)/2000 计算。
    api.pumpFrames(1, 100);
    assert.equal(shell.style.values["--ceo-brain-hold"], "0.05");
    assert.equal(shell.classList.contains("is-holding"), true);
    api.finishCeoBrainHold();
    assert.deepEqual(api.compressCalls, []);
});

test("长按满 2 秒（起手 200ms 后起算）发起压缩并吞掉随后到达的 click", () => {
    const api = loadApp();
    api.context.beginCeoContextCompression = (sessionId) => {
        api.compressCalls.push(sessionId);
    };

    api.beginCeoBrainHold({ button: 0, pointerType: "mouse" });
    api.pumpFrames(3);

    assert.deepEqual(api.compressCalls, ["web:test"]);
    assert.equal(api.S.ceoBrainHoldConsumedClick, true);
    assert.equal(api.S.ceoBrainHold.active, false);
});

test("触摸与右键不启动长按", () => {
    const api = loadApp();
    api.context.beginCeoContextCompression = (sessionId) => {
        api.compressCalls.push(sessionId);
    };

    api.beginCeoBrainHold({ button: 0, pointerType: "touch" });
    api.clock.now += 10000;
    api.beginCeoBrainHold({ button: 2, pointerType: "mouse" });
    api.pumpFrames(6);

    assert.deepEqual(api.compressCalls, []);
    assert.equal(api.S.ceoBrainHold.active, false);
});

test("渠道会话同样可以长按压缩，上传中与正在压缩才拒绝", () => {
    const api = loadApp();
    api.context.beginCeoContextCompression = (sessionId) => {
        api.compressCalls.push(sessionId);
    };

    api.S.activeSessionId = "ext:qq";
    assert.equal(api.ceoBrainHoldBlockedReason(), "");
    api.beginCeoBrainHold({ button: 0, pointerType: "mouse" });
    api.pumpFrames(3);
    assert.deepEqual(api.compressCalls, ["ext:qq"]);

    api.S.ceoUploadBusy = true;
    assert.equal(api.ceoBrainHoldBlockedReason(), "附件上传中，请稍后再试");

    api.S.ceoUploadBusy = false;
    setManual(api, "ext:qq");
    assert.equal(api.ceoBrainHoldBlockedReason(), "正在压缩上下文");
});

test("另一条会话在压缩不拦住这条会话的长按：账本按会话记", async () => {
    const api = loadApp();
    const started = [];
    api.ApiClient.startCeoContextCompression = async (sessionId) => {
        started.push(sessionId);
        return { status: "running", session_id: sessionId };
    };
    api.ApiClient.getCeoContextCompression = async () => ({ status: "running" });

    // web:other 正在压缩（本机账本 + 它自己的镜像），当前看的是 web:test。
    setManual(api, "web:other");
    assert.equal(api.ceoBrainHoldBlockedReason(), "");
    assert.equal(api.activeCeoSessionCompressionState(), null);

    await api.context.beginCeoContextCompression("web:test");

    assert.deepEqual(started, ["web:test"], "别条会话在压缩时这条必须真发出请求");
    assert.equal(manualEntry(api, "web:test").status, "running");
    assert.equal(manualEntry(api, "web:other").status, "running", "两条同时在飞时旧那条不能被顶掉");
    const live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1, "发起当场就要有压缩条");
    assert.equal(live[0].dataset.ceoCompressionState, "running");
    assert.notEqual(manualEntry(api, "web:test").pollId, null, "这一条自己起轮询");
});

test("轮询按失败上限容错：单次超时不停跟踪", async () => {
    const api = loadApp();
    setManual(api, "web:test");
    const limit = api.CEO_COMPRESSION_POLL_FAIL_LIMIT;
    let remainingFailures = limit - 1;
    api.ApiClient.getCeoContextCompression = async () => {
        if (remainingFailures > 0) {
            remainingFailures -= 1;
            throw new Error("Request timeout");
        }
        return { status: "completed" };
    };

    api.startCeoContextCompressionPolling("web:test");
    const poll = api.intervals[api.intervals.length - 1];
    for (let index = 0; index < limit - 1; index += 1) {
        await poll.callback();
        // 大会话收尾会把事件循环占住数秒，单次超时不能把还在跑的压缩判成结束。
        assert.equal(poll.cleared, false);
        assert.equal(manualEntry(api, "web:test").status, "running");
    }
    await poll.callback();
    assert.equal(manualEntry(api, "web:test").status, "completed");
    assert.equal(poll.cleared, true);
});

test("轮询连续失败到上限才放弃跟踪", async () => {
    const api = loadApp();
    setManual(api, "web:test");
    api.ApiClient.getCeoContextCompression = async () => {
        throw new Error("Request timeout");
    };

    api.startCeoContextCompressionPolling("web:test");
    const poll = api.intervals[api.intervals.length - 1];
    for (let index = 0; index < api.CEO_COMPRESSION_POLL_FAIL_LIMIT - 1; index += 1) {
        await poll.callback();
        assert.equal(poll.cleared, false);
    }
    await poll.callback();
    assert.equal(poll.cleared, true);
});

test("压缩没有落区分线时给出原因而不是让线凭空消失", () => {
    const api = loadApp();
    setManual(api, "web:test");

    api.applyCeoContextCompressionStatus("web:test", { status: "not_needed", reason: "no_compressible_history" });

    const toast = api.toasts.find((entry) => entry.title === "上下文未压缩");
    assert.ok(toast, "not_needed 终局必须解释一句");
    assert.match(toast.text, /没有可压缩的历史/);
});

test("只读的渠道会话照样拉 composer 预估", async () => {
    const api = loadApp();
    let requested = "";
    api.S.activeSessionId = "ext:qq";
    api.S.ceoSessions = [
        { session_id: "ext:qq", session_family: "channel", is_readonly: true, message_count: 42 },
    ];
    api.ApiClient.estimateCeoComposerPreflight = async (sessionId) => {
        requested = sessionId;
        return {
            estimated_total_tokens: 15230,
            context_window_tokens: 390000,
            ratio: 0.039,
            provider_model: "openai:glm-5.2",
        };
    };

    const item = await api.refreshCeoComposerUsageEstimate();

    assert.equal(requested, "ext:qq");
    assert.equal(item?.estimated_total_tokens, 15230);
});

test("手动压缩进行中即视为该会话正在压缩", () => {
    const api = loadApp();

    setManual(api, "web:other");
    assert.equal(api.activeCeoManualCompressionRunning(), false);
    assert.equal(api.activeCeoSessionCompressionState(), null);

    setManual(api, "web:test");
    assert.equal(api.activeCeoManualCompressionRunning(), true);
    assert.equal(api.activeCeoSessionCompressionState().status, "running");
});

test("实时区分线只挂一条，进行中的图标即暂停按钮", () => {
    const api = loadApp();
    setManual(api, "web:test");

    api.syncCeoCompressionDivider();
    api.syncCeoCompressionDivider();

    const live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1);
    assert.equal(live[0].dataset.ceoCompressionState, "running");
    assert.match(live[0].innerHTML, /上下文压缩中/);
    assert.match(live[0].innerHTML, /data-ceo-compress-pause/);
    // 图标自绘：旋转环 + 中间两条竖杠，且不依赖 lucide 字形替换。
    assert.match(live[0].innerHTML, /class="ceo-compression-divider-spinner"/);
    assert.match(live[0].innerHTML, /<i><\/i><i><\/i>/);
    assert.doesNotMatch(live[0].innerHTML, /data-lucide/);

    setManual(api, "web:test", "idle");
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 0);
});

test("分块压缩的实时线显示块号并在同一行推进", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        compression: {
            status: "running",
            source: "token_compression",
            chunk_index: 1,
            chunk_count: 3,
        },
    });

    let live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1);
    assert.match(live[0].innerHTML, /上下文分块压缩中（1\/3）/);
    assert.match(live[0].innerHTML, /ceo-compression-divider-spinner/);

    api.setCeoSessionSnapshotCache("web:test", {
        compression: {
            status: "running",
            source: "token_compression",
            chunk_index: 2,
            chunk_count: 3,
        },
    });

    live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1, "块进度只改同一行，不追加第二条线");
    assert.match(live[0].innerHTML, /上下文分块压缩中（2\/3）/);
    assert.doesNotMatch(live[0].innerHTML, /上下文分块压缩中（1\/3）/);

    api.setCeoSessionSnapshotCache("web:test", {
        compression: {
            status: "running",
            source: "manual_context_compression",
            chunk_index: 3,
            chunk_count: 3,
            phase: "merge",
        },
    });
    live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1);
    assert.match(live[0].innerHTML, /上下文分块压缩中（归并摘要）/);

    api.setCeoSessionSnapshotCache("web:test", { compression: null });
    assert.equal(dividers(api.U.ceoFeed).length, 0);
});

test("手动压缩轮询不把块进度抹回单发文案", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        compression: {
            status: "running",
            source: "manual_context_compression",
            chunk_index: 2,
            chunk_count: 4,
        },
    });
    assert.match(dividers(api.U.ceoFeed)[0].innerHTML, /上下文分块压缩中（2\/4）/);

    // 轮询帧只说明"还活着"，不带块号；缓存里的进度必须保留。
    api.applyCeoContextCompressionStatus("web:test", {
        status: "running",
        source: "manual_context_compression",
    });

    const live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1);
    assert.match(live[0].innerHTML, /上下文分块压缩中（2\/4）/);
});

test("终态区分线不带暂停按钮，完成态只有文案", () => {
    const api = loadApp();

    const completed = api.appendCeoCompressionDivider("completed", { interactive: false });
    assert.equal(completed.dataset.ceoCompressionState, "completed");
    assert.match(completed.innerHTML, /会话已压缩/);
    assert.doesNotMatch(completed.innerHTML, /data-ceo-compress-pause/);
    assert.doesNotMatch(completed.innerHTML, /data-lucide/);
    assert.doesNotMatch(completed.innerHTML, /ceo-compression-divider-spinner/);

    // 中断线是"这件事断了"，天然带一个再来一次的动作：最新那条给按钮，
    // 但它带的绝不是"暂停"那颗（data-ceo-compress-pause 是停手，方向相反）。
    const paused = api.appendCeoCompressionDivider("paused", { interactive: false });
    assert.match(paused.innerHTML, /压缩已暂停/);
    assert.match(paused.innerHTML, /data-ceo-compress-retry/);
    assert.doesNotMatch(paused.innerHTML, /data-ceo-compress-pause/);
    assert.doesNotMatch(paused.innerHTML, /data-lucide/);

    const later = api.appendCeoCompressionDivider("paused", { interactive: false });
    assert.match(paused.innerHTML, /ceo-compression-divider-spinner is-bars-only/);
    assert.doesNotMatch(paused.innerHTML, /data-ceo-compress-retry/);
    assert.match(later.innerHTML, /data-ceo-compress-retry/);
});

test("切走再切回同一会话，实时区分线与轮询都要恢复", () => {
    const api = loadApp();
    api.S.activeSessionId = "ext:qq";
    setManual(api, "ext:qq");

    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);

    // 切走：这条线属于那个会话，不该留在别的会话视图里。
    api.S.activeSessionId = "web:other";
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 0);
    // 切走时轮询自停（真实代码里由 stopCeoContextCompressionPolling 做）。
    manualEntry(api, "ext:qq").pollId = null;

    // 切回：线必须重新挂上，轮询必须续上，否则终局永远收不到，只能靠刷新网页。
    api.S.activeSessionId = "ext:qq";
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);
    assert.notEqual(manualEntry(api, "ext:qq").pollId, null);
});

test("刷新页面后收到 state.compression 仍会恢复进行中的压缩标识", () => {
    const api = loadApp();
    // 模拟刚刷新：本机没有任何发起痕迹，只有服务端 state 里的进行中压缩。
    api.S.ceoContextCompression = {};

    api.adoptCeoContextCompression("web:test", {
        status: "running", text: "上下文压缩中", source: "manual_context_compression",
    });

    assert.equal(manualEntry(api, "web:test").status, "running");
    const live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1);
    assert.equal(live[0].dataset.ceoCompressionState, "running");
    // 接回跟踪必须同时续上轮询，否则终局照样收不到。
    assert.notEqual(manualEntry(api, "web:test").pollId, null);
});

test("自动压缩的进行中状态不走手动恢复通道", () => {
    const api = loadApp();
    api.S.ceoContextCompression = {};

    api.adoptCeoContextCompression("web:test", {
        status: "running", text: "上下文压缩中", source: "token_compression",
    });

    assert.equal(manualEntry(api, "web:test"), null);
    assert.equal(dividers(api.U.ceoFeed).length, 0);
    // 接线本身也要有断言：两条权威消息（ceo.state 与 snapshot.ceo）都得认领，
    // 少一条就退化成"看消息顺序运气"的恢复。
    assert.match(APP_CODE, /adoptCeoContextCompression\(activeSessionId\(\), state\?\.compression\)/);
    assert.match(APP_CODE, /adoptCeoContextCompression\(effectiveSessionId, payload\.data\?\.compression\)/);
});

test("快照整页重建后必须重挂进行中的区分线", () => {
    const api = loadApp();
    // 刷新链路的真实顺序：先 snapshot.ceo 重建（内部 resetCeoFeed 会 innerHTML=""），
    // 进行中线不是转录数据，重建收尾不重挂就稳定地看不见。
    assert.match(
        APP_CODE.slice(
            APP_CODE.indexOf("function renderCeoSnapshot("),
            APP_CODE.indexOf("function createPendingCeoTurn(")
        ),
        /syncCeoCompressionDivider\(\);/
    );
    assert.match(
        APP_CODE.slice(
            APP_CODE.indexOf("function renderCeoSnapshot("),
            APP_CODE.indexOf("function createPendingCeoTurn(")
        ),
        /syncCeoCompressionDivider\(\);[\s\S]{0,160}applyCeoFeedViewState\(viewState\);/
    );

    // 往上翻历史时重挂不得把用户拽回底部（给足几何余量，避免被 maxTop 钳住干扰判断）。
    setManual(api, "web:test");
    api.S.ceoFeedFollowLatest = false;
    api.U.ceoFeed.scrollHeight = 5000;
    api.U.ceoFeed.clientHeight = 800;
    api.U.ceoFeed.scrollTop = 120;
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);
    assert.equal(api.U.ceoFeed.scrollTop, 120);

    api.S.ceoFeedFollowLatest = true;
    api.U.ceoFeed.children.length = 0;
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);
    // 跟随最新时才钉底（桩里 scrollTop 直接落到 scrollHeight，不锁死具体算法）。
    assert.ok(api.U.ceoFeed.scrollTop > 120, `预期钉底，实际 scrollTop=${api.U.ceoFeed.scrollTop}`);
});

test("转录标记只认 completed 与 paused 两种终态", () => {
    const api = loadApp();

    const kept = api.normalizeCeoSnapshotMessage({
        role: "system",
        content: "会话已压缩",
        compression_marker: { state: "COMPLETED", source: "manual" },
    });
    assert.equal(kept.compression_marker.state, "completed");
    assert.equal(kept.compression_marker.source, "manual");

    const running = api.normalizeCeoSnapshotMessage({
        role: "system",
        content: "上下文压缩中",
        compression_marker: { state: "running" },
    });
    assert.equal(running.compression_marker, undefined);
});

test("输入框为空时已有历史的会话仍常驻显示占用值", async () => {
    const api = loadApp();
    const requested = [];
    api.context.fetch = async (url, init = {}) => {
        requested.push({ url: String(url), method: String(init.method || "GET") });
        return {
            ok: true,
            status: 200,
            json: async () => ({
                item: {
                    estimated_total_tokens: 12000,
                    context_window_tokens: 390000,
                    provider_model: "alpha",
                },
            }),
            text: async () => "{}",
        };
    };
    api.U.ceoInput.value = "";
    api.S.ceoTurnActive = false;
    api.S.ceoSessions = [{ session_id: "web:test", message_count: 4 }];

    await api.refreshCeoComposerUsageEstimate();

    assert.equal(requested.filter((entry) => entry.url.includes("/composer-preflight")).length, 1);
    assert.equal(api.S.ceoComposerUsageEstimate.estimated_total_tokens, 12000);
});

test("手动压缩完成后立刻按新基线重估空闲读数，不等刷新页面", async () => {
    const api = loadApp();
    api.S.ceoSessions = [{ session_id: "web:test", message_count: 6 }];
    api.S.ceoTurnActive = false;
    api.S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        estimated_total_tokens: 180000,
        context_window_tokens: 200000,
        ratio: 0.9,
        provider_model: "alpha",
    };
    let calls = 0;
    api.ApiClient.estimateCeoComposerPreflight = async (sessionId) => {
        calls += 1;
        assert.equal(sessionId, "web:test");
        return {
            estimated_total_tokens: 42000,
            context_window_tokens: 200000,
            provider_model: "alpha",
        };
    };
    setManual(api, "web:test");

    api.applyCeoContextCompressionStatus("web:test", { status: "completed" });
    await new Promise((resolve) => setTimeout(resolve, 30));

    // 摘要已写回基线：空闲车道必须重估一次，否则水位一直停在压缩前，只有刷新页面才纠正。
    assert.equal(calls, 1);
    assert.equal(api.S.ceoComposerUsageEstimate?.estimated_total_tokens, 42000);
    assert.match(
        String(api.U.ceoComposerUsageBrain.attributes["aria-label"]),
        /42000\/200000 TOKEN/
    );
});

test("压缩暂停或失败不改基线，不重估空闲读数", async () => {
    const api = loadApp();
    api.S.ceoSessions = [{ session_id: "web:test", message_count: 6 }];
    api.S.ceoTurnActive = false;
    api.S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        estimated_total_tokens: 180000,
        context_window_tokens: 200000,
        ratio: 0.9,
        provider_model: "alpha",
    };
    let calls = 0;
    api.ApiClient.estimateCeoComposerPreflight = async () => {
        calls += 1;
        return {
            estimated_total_tokens: 42000,
            context_window_tokens: 200000,
            provider_model: "alpha",
        };
    };
    setManual(api, "web:test");

    api.applyCeoContextCompressionStatus("web:test", { status: "paused" });
    await new Promise((resolve) => setTimeout(resolve, 30));

    assert.equal(calls, 0);
    assert.equal(api.S.ceoComposerUsageEstimate?.estimated_total_tokens, 180000);
});

test("新会话空输入没有占用值可读", () => {
    const api = loadApp();

    api.S.ceoSessions = [{ session_id: "web:test", message_count: 0 }];
    assert.equal(api.activeCeoSessionHasHistory("web:test"), false);

    api.S.ceoSessions = [{ session_id: "web:test", message_count: 2 }];
    assert.equal(api.activeCeoSessionHasHistory("web:test"), true);
});

test("面板头部只显示模型配置名，进度条下方只显示 token 占用值", () => {
    const api = loadApp();
    api.S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        provider_model: "alpha",
        estimated_total_tokens: 12000,
        context_window_tokens: 390000,
        ratio: 0.0308,
    };

    api.syncCeoModelModePanelUsage();

    assert.equal(api.U.ceoModelModeBadge.textContent, "alpha");
    assert.equal(api.U.ceoModelModeUsageText.hidden, false);
    assert.equal(api.U.ceoModelModeUsageText.textContent, "12000/390000 TOKEN");

    api.S.ceoComposerUsageEstimate = null;
    api.syncCeoModelModePanelUsage();
    assert.equal(api.U.ceoModelModeUsageText.hidden, true);
    assert.equal(api.U.ceoModelModeBadge.textContent, "等待 Leader 上下文预估");
});

test("压缩端点走 compress-context 三个路由", async () => {
    const calls = [];
    const clientContext = {
        console,
        window: {},
        document: { addEventListener: () => {}, querySelector: () => null, querySelectorAll: () => [] },
        location: { protocol: "http:", host: "localhost", origin: "http://localhost", pathname: "/org_graph.html" },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        setTimeout,
        clearTimeout,
        AbortController,
        URLSearchParams,
        URL,
        FormData,
        Blob,
        Headers,
        Request,
        Response,
        fetch: async (url, init = {}) => {
            calls.push({ url, method: String(init.method || "GET").toUpperCase() });
            return { ok: true, status: 200, json: async () => ({}), text: async () => "{}" };
        },
    };
    clientContext.window = clientContext;
    vm.createContext(clientContext);
    vm.runInContext(
        `${API_CLIENT_CODE}\nthis.__exports = { ApiClient };`,
        clientContext
    );
    const { ApiClient } = clientContext.__exports;

    await ApiClient.startCeoContextCompression("web:a b");
    await ApiClient.getCeoContextCompression("web:a b");
    await ApiClient.cancelCeoContextCompression("web:a b");

    const encoded = encodeURIComponent("web:a b");
    const base = "http://localhost";
    assert.deepEqual(calls.map((call) => [call.method, call.url]), [
        ["POST", `${base}/api/ceo/sessions/${encoded}/compress-context`],
        ["GET", `${base}/api/ceo/sessions/${encoded}/compress-context`],
        ["POST", `${base}/api/ceo/sessions/${encoded}/compress-context/cancel`],
    ]);
});

test("压缩 toast 让位给会话流区分线，长按进度条与提示进入 DOM", () => {
    assert.equal(HTML_CODE.includes("ceo-compression-toast"), false);
    assert.equal(HTML_CODE.includes('id="ceo-model-mode-current"'), false);
    assert.match(HTML_CODE, /class="ceo-context-usage-brain-ring"/);
    // 进度条沿按钮边缘跑：矩形周长被 pathLength 归一化成 100，dash 长度才是百分比。
    assert.match(HTML_CODE, /<rect[^>]*pathLength="100"/);
    assert.match(
        CSS_CODE,
        /\.ceo-context-usage-brain-ring rect\s*\{[^}]*stroke-dashoffset: calc\(100px - var\(--ceo-brain-hold, 0\) \* 100px\)/
    );
    // 内嵌圆环的 conic-gradient 画法已经退役，不能再回来。判据只钉这一枚进度环：
    // 会话占位加载环（.assistant-loading-ring）用的正是 conic-gradient 整环，
    // 全表禁写会把那枚无缝环当成回归。
    const brainRingRules = [...CSS_CODE.matchAll(/[#.]ceo-context-usage-brain[^{]*\{[^}]*\}/g)].map((match) => match[0]);
    assert.ok(brainRingRules.length, "缺少 .ceo-context-usage-brain-ring 规则");
    assert.equal(brainRingRules.some((rule) => rule.includes("conic-gradient")), false);
    assert.match(HTML_CODE, /<span id="ceo-context-usage-brain-hint"[^>]*>长按压缩上下文<\/span>/);
    assert.match(CSS_CODE, /\.message\.ceo-compression-divider\s*\{[^}]*\}/);
    assert.match(CSS_CODE, /--ceo-context-compress-color:\s*#39c5bb/);
    assert.match(CSS_CODE, /\.ceo-compression-divider\.is-running[^}]*animation/);
    // 压缩中的光效必须两侧对称：只挂 ::after 会让左半段静止。
    assert.match(
        CSS_CODE,
        /\.ceo-compression-divider\.is-running \.ceo-compression-divider-inner::before,\s*\.ceo-compression-divider\.is-running \.ceo-compression-divider-inner::after\s*\{[^}]*animation/
    );
});

test("区分线两端留白且文字居中，图标自绘旋转，长按 2 秒、悬停不发亮", () => {
    // 整条线两端留白，不顶到会话区边缘。
    assert.match(CSS_CODE, /\.ceo-compression-divider-inner\s*\{[^}]*padding-inline/);
    // 左右两条线等宽（都 flex:1）文字才居中；旧的 ::after 定宽写法会把文字推到右侧。
    assert.match(
        CSS_CODE,
        /\.ceo-compression-divider-inner::before,\s*\.ceo-compression-divider-inner::after\s*\{[^}]*flex: 1 1 0/
    );
    assert.equal(CSS_CODE.includes("width: 12%"), false);
    // 线条加粗。
    assert.match(CSS_CODE, /\.ceo-compression-divider-inner::before,[^}]*height: 2px/);
    // 进行中图标：环在转、中间两条竖杠，尺寸按 em 与文字同号。
    assert.match(CSS_CODE, /\.ceo-compression-divider-spinner\s*\{[^}]*width: 1\.15em/);
    assert.match(CSS_CODE, /\.ceo-compression-divider-spinner::before\s*\{[^}]*interaction-step-icon-spin/);
    // 图标/重试按钮和标签是同一个居中内容组：两条线等权、左右都不留补偿空白，
    // 所以进行中那条的 ::before 只带脉冲动画，不再按图标的推进宽度补一段 margin-right。
    assert.match(
        CSS_CODE,
        /\.ceo-compression-divider\.is-running \.ceo-compression-divider-inner::before,[^}]*animation: ceo-compression-pulse/
    );
    assert.equal(
        CSS_CODE.includes("margin-right: calc(1.15em + 10px)"),
        false,
        "左侧补偿间隙已取消：补回去整组就偏离中轴，线两端也不再对称"
    );
    // 全局 prefers-reduced-motion 规则把所有 animation 打成 none；压缩环必须豁免，
    // 否则「进行中」图标在这类机器上就是静态的（用户报的正是这个）。
    // 豁免名单是选择器列表（后来陆续并进了工具步图标与 toast 进行中弧），
    // 所以::before 后面到 { 之间允许跟别的 selector。
    assert.match(
        CSS_CODE,
        /@media \(prefers-reduced-motion: reduce\) \{\s*\.ceo-compression-divider-spinner::before[^{]*\{[^}]*!important/
    );
    // 悬停只露出提示，不再提亮光晕；长按阈值 2 秒；渠道会话不再是拒绝理由。
    assert.equal(CSS_CODE.includes(".ceo-context-usage-brain:hover::after"), false);
    assert.match(APP_CODE, /const CEO_BRAIN_LONG_PRESS_MS = 2000;/);
    assert.equal(APP_CODE.includes("只有本地会话可以压缩上下文"), false);
});

const AUTO_RUNNING = { status: "running", text: "上下文压缩中", source: "token_compression" };

test("内联轮的进行中压缩走会话级载体，没有回合气泡也画线", () => {
    const api = loadApp();
    // 实盘形状：回合是心跳唤醒的内联轮，服务端发了带 compression 的帧，而前端那道
    // "这帧值不值得有个回合" 的闸门把 inflight 整帧丢掉（见 ceoNeedsAssistantTurn）。
    // 进行中状态必须还能从 payload.compression 这条载体读回来，否则压缩全程没有信号。
    const entry = api.setCeoSessionSnapshotCache("web:test", { compression: AUTO_RUNNING });
    assert.equal(entry?.compression?.status, "running");
    assert.equal(api.activeCeoSessionCompressionState().source, "token_compression");
    api.syncCeoCompressionDivider();
    const live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1);
    assert.equal(live[0].dataset.ceoCompressionState, "running");
});

test("回合内自动压缩那条线不挂暂停按钮：端点只认手动任务", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", { compression: AUTO_RUNNING });
    api.syncCeoCompressionDivider();
    const live = dividers(api.U.ceoFeed);
    assert.equal(live.length, 1);
    // /compress-context/cancel 对回合内压缩回 409，按钮画上去就是一个假承诺；
    // 停手本来就是 composer 那颗主暂停键。
    assert.doesNotMatch(live[0].innerHTML, /data-ceo-compress-pause/);
    assert.match(live[0].innerHTML, /ceo-compression-divider-icon/);

    const manual = loadApp();
    setManual(manual, "web:test");
    manual.syncCeoCompressionDivider();
    assert.match(dividers(manual.U.ceoFeed)[0].innerHTML, /data-ceo-compress-pause/);
});

test("帧里不再带 compression 就把进行中的线摘掉（合并不许把 running 冻住）", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "跑一个长任务" }],
        compression: AUTO_RUNNING,
    });
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);
    // 压缩收口那一帧不带 compression 键：缓存是合并语义，必须按"没有在进行中"覆盖掉。
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "跑一个长任务" }],
        compression: null,
    });
    assert.equal(api.getCeoSessionSnapshotCache("web:test")?.compression, undefined);
    assert.equal(api.activeCeoSessionCompressionState(), null);
    assert.equal(dividers(api.U.ceoFeed).length, 0);
});

test("终态标记事件当场画线，并先摘掉进行中那条", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", { compression: AUTO_RUNNING });
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);

    assert.equal(api.applyCeoCompressionMarker("web:test", { state: "completed", source: "auto" }), true);
    const rows = dividers(api.U.ceoFeed);
    assert.deepEqual(rows.map((item) => item.dataset.ceoCompressionState), ["completed"]);
    assert.match(rows[0].innerHTML, /会话已压缩/);
    assert.doesNotMatch(rows[0].innerHTML, /data-ceo-compress-pause/);

    // 别的会话的标记不能画进当前这条消息流；非法状态一律不认。
    assert.equal(api.applyCeoCompressionMarker("web:other", { state: "paused", source: "auto" }), false);
    assert.equal(api.applyCeoCompressionMarker("web:test", { state: "running", source: "auto" }), false);
    assert.deepEqual(
        dividers(api.U.ceoFeed).map((item) => item.dataset.ceoCompressionState),
        ["completed"]
    );
});

const hasRetry = (row) => String(row.innerHTML || "").includes("data-ceo-compress-retry");

test("只有最后一条中断线带重试按钮，更早的与完成线都不带", () => {
    const api = loadApp();
    api.appendCeoCompressionDivider("paused", { interactive: false });
    api.appendCeoCompressionDivider("completed", { interactive: false });
    api.appendCeoCompressionDivider("paused", { interactive: false });

    const rows = dividers(api.U.ceoFeed);
    assert.deepEqual(rows.map((item) => item.dataset.ceoCompressionState), ["paused", "completed", "paused"]);
    assert.equal(hasRetry(rows[0]), false, "上一次中断只是历史，不该长成控件");
    assert.equal(hasRetry(rows[1]), false, "完成态没有待办动作");
    assert.equal(hasRetry(rows[2]), true);
    assert.match(rows[2].innerHTML, /重新压缩/);
    // 静态符号版与按钮版的标签一起居中：重试那颗是文字，推进宽度按 em 固定，
    // 按钮自己的内边距再由同宽负外边距抵掉，所以「可点与否」不移动整组落点。
    // 旧档是靠给左线补一段等宽 margin-right 把文字顶回中轴，那条已经取消。
    assert.match(CSS_CODE, /\.ceo-compression-divider-retry\s*\{[^}]*width: 4\.6em/);
    assert.match(CSS_CODE, /\.ceo-compression-divider-retry\s*\{[^}]*justify-content: center/);
    assert.match(CSS_CODE, /\.ceo-compression-divider-action\s*\{[^}]*margin: -2px/);
    assert.equal(
        CSS_CODE.includes(":has(.ceo-compression-divider-retry)"),
        false,
        ":has 补偿规则已随整组居中档一起删除"
    );
});

test("进行中线插到后面时收回重试，摘掉后又还给最后一条中断线", () => {
    const api = loadApp();
    api.appendCeoCompressionDivider("paused", { interactive: false });
    let rows = dividers(api.U.ceoFeed);
    assert.equal(hasRetry(rows[0]), true);

    api.appendCeoCompressionDivider("running");
    rows = dividers(api.U.ceoFeed);
    assert.equal(hasRetry(rows[0]), false, "新压缩已经接管这一行，旧中断线不能再可点");

    assert.equal(api.removeCeoCompressionLiveDivider(), true);
    api.syncCeoCompressionRetryAffordances();
    rows = dividers(api.U.ceoFeed);
    assert.equal(hasRetry(rows[0]), true);
});

test("重试点击走长按同一条发起路径，且不带二次确认", () => {
    loadApp();
    const branch = APP_CODE.slice(
        APP_CODE.indexOf('const retryCompressionBtn = e.target.closest("[data-ceo-compress-retry]");'),
        APP_CODE.indexOf('const editBtn = e.target.closest("[data-ceo-edit-resend]");')
    );
    assert.ok(branch.length > 0 && branch.length < 1200, `重试分支没找到或吞掉了后续处理：${branch.length}`);
    // 闸门与文案复用长按那一份（同一句拒绝），动作复用同一个发起函数。
    assert.match(branch, /ceoBrainHoldBlockedReason\(\)/);
    assert.match(branch, /beginCeoContextCompression\(activeSessionId\(\)\)/);
    // 二次确认是给"打断正在跑的回合"准备的；这条线只有在没有回合在跑时才可点，
    // 因为任何新回合的气泡都会排在它后面。
    assert.equal(branch.includes("openConfirm"), false);
});

function addRow(api, key, className = "message system") {
    const row = new api.StubHTMLElement();
    row.className = className;
    if (key) row.setAttribute("data-ceo-key", key);
    api.U.ceoFeed.appendChild(row);
    return row;
}

const feedOrder = (api) => api.U.ceoFeed.children.map(
    (child) => child.getAttribute("data-ceo-key")
        || (String(child.className || "").includes("ceo-compression-divider")
            ? `divider:${child.dataset.ceoCompressionState}` : "?")
);

test("终态线插回它所属的那一回合之后，不追到 feed 尾部", () => {
    const api = loadApp();
    // 实测形状：压缩属于 a1 那一回合（它在 17:16 就结束了），b1 是之后才发起来的新回合。
    addRow(api, "m:a1:user:0");
    addRow(api, "turn:a1");
    addRow(api, "m:b1:user:0", "message user");
    addRow(api, "turn:b1");

    assert.equal(api.applyCeoCompressionMarker("web:test", {
        state: "completed", source: "auto", stats: { turn_id: "a1" },
    }), true);
    assert.deepEqual(feedOrder(api), [
        "m:a1:user:0", "turn:a1", "divider:completed", "m:b1:user:0", "turn:b1",
    ]);
});

test("转录里的同一回合有多行时，线跟着最后渲染的那一行", () => {
    const api = loadApp();
    addRow(api, "m:a1:user:0");
    addRow(api, "m:a1:assistant:0");
    // 续跑归档行与实时气泡都挂同一个 turn id。
    addRow(api, "m:a1:followup:x1:assistant:0");
    addRow(api, "turn:a1");
    addRow(api, "m:b1:user:0", "message user");

    api.applyCeoCompressionMarker("web:test", { state: "paused", stats: { turn_id: "a1" } });
    assert.deepEqual(feedOrder(api), [
        "m:a1:user:0", "m:a1:assistant:0", "m:a1:followup:x1:assistant:0",
        "turn:a1", "divider:paused", "m:b1:user:0",
    ]);
});

test("认不出所属回合时退回 feed 尾部（回合外手动压缩那条道）", () => {
    const api = loadApp();
    addRow(api, "m:a1:user:0");
    addRow(api, "turn:a1");
    addRow(api, "m:b1:user:0", "message user");

    api.applyCeoCompressionMarker("web:test", { state: "completed", source: "manual", stats: {} });
    assert.deepEqual(feedOrder(api).slice(-1), ["divider:completed"]);
    api.applyCeoCompressionMarker("web:test", { state: "completed", stats: { turn_id: "zz" } });
    assert.deepEqual(feedOrder(api).slice(-1), ["divider:completed"]);
});

test("重建已经画过的那条线，迟到的标记帧不再补第二条", () => {
    const api = loadApp();
    addRow(api, "m:a1:assistant:0");
    // 整页重建按转录顺序画的那一条，带同一个 turn id。
    api.appendCeoCompressionDivider("completed", { interactive: false, turnId: "a1" });
    addRow(api, "m:b1:user:0", "message user");

    assert.equal(api.applyCeoCompressionMarker("web:test", {
        state: "completed", stats: { turn_id: "a1" },
    }), true);
    assert.equal(dividers(api.U.ceoFeed).length, 1);
    assert.deepEqual(feedOrder(api), ["m:a1:assistant:0", "divider:completed", "m:b1:user:0"]);

    // 同一回合的另一种终态是另一件事（先完成后又被中断），该画第二条。
    api.applyCeoCompressionMarker("web:test", { state: "paused", stats: { turn_id: "a1" } });
    assert.equal(dividers(api.U.ceoFeed).length, 2);
});

test("转录标记把 stats.turn_id 带下来，没有 stats 的老行不受影响", () => {
    const api = loadApp();
    // vm 里的对象与字面量不同 realm，deepEqual 会因原型判否，这里按 JSON 比结构。
    assert.equal(JSON.stringify(api.normalizeCeoSnapshotCompressionMarker({
        state: "completed", source: "auto", stats: { turn_id: "a1", tokens: 12 },
    })), JSON.stringify({ state: "completed", source: "auto", turn_id: "a1" }));
    assert.equal(JSON.stringify(api.normalizeCeoSnapshotCompressionMarker({
        state: "completed", source: "manual",
    })), JSON.stringify({ state: "completed", source: "manual" }));
    assert.equal(api.normalizeCeoSnapshotCompressionMarker({ state: "running" }), null);
    assert.equal(api.findCeoCompressionAnchor(""), null);
});

// ---- P1-b：running 缓存新鲜度与终局就地过渡 ----

test("P1-b 标记归一化保留 boundary 0（0 是有效落点）", () => {
    const api = loadApp();
    const marker = api.normalizeCeoSnapshotCompressionMarker({
        state: "completed",
        source: "auto",
        stats: { turn_id: "a1", boundary_turn_seq: 0 },
    });
    assert.equal(marker.boundary_turn_seq, 0);
    const absent = api.normalizeCeoSnapshotCompressionMarker({
        state: "completed",
        source: "auto",
        stats: { turn_id: "a1" },
    });
    assert.equal(absent.boundary_turn_seq, undefined);
});

test("P1-b running 缓存镜像带 seen_at，过期旧镜像不画线", () => {
    const api = loadApp();
    api.mirrorCeoContextCompression("web:test", {
        status: "running",
        source: "manual_context_compression",
    });
    const cached = api.getCeoSessionSnapshotCache("web:test");
    assert.equal(typeof cached.compression.seen_at, "number");
    assert.equal(api.activeCeoSessionCompressionState().status, "running");

    api.S.ceoContextCompression = {};
    api.setCeoSessionSnapshotCache("web:test", {
        compression: {
            status: "running",
            source: "manual_context_compression",
            seen_at: -999999999,
        },
    });
    assert.equal(api.activeCeoSessionCompressionState(), null);
});

test("P1-b 终局就地改线：running -> completed，不先消失", () => {
    const api = loadApp();
    setManual(api, "web:test");
    api.syncCeoCompressionDivider();
    const before = dividers(api.U.ceoFeed);
    assert.equal(before.length, 1);
    assert.equal(before[0].dataset.ceoCompressionState, "running");

    assert.equal(api.convertCeoRunningDividerToTerminal("completed"), true);
    const after = dividers(api.U.ceoFeed);
    assert.equal(after.length, 1);
    assert.equal(after[0].dataset.ceoCompressionState, "completed");
    assert.match(after[0].innerHTML, /会话已压缩/);
    assert.equal(String(after[0].className).includes("is-completed"), true);
});

test("P1-b 批次内 sync 延迟到批次结束，running 线在 feed 尾部", () => {
    const api = loadApp();
    setManual(api, "web:test");
    const feed = new api.StubHTMLElement();
    api.U.ceoFeed = feed;

    api.withCeoFeedBatch(() => {
        const first = new api.StubHTMLElement();
        first.className = "message system";
        feed.appendChild(first);
        api.syncCeoCompressionDivider();
        const second = new api.StubHTMLElement();
        second.className = "message system";
        feed.appendChild(second);
    });

    assert.equal(feed.children.length, 3);
    assert.equal(String(feed.children[2].className).includes("is-running"), true);
    assert.equal(feed.children[2].dataset.ceoCompressionState, "running");
});

test("终态标记帧清掉缓存里的进行中载体：之后的缓存写不会把线挂回尾部", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "跑一个长任务" }],
        compression: AUTO_RUNNING,
        inflight_turn: {
            turn_id: "t1",
            source: "heartbeat",
            status: "running",
            compression: AUTO_RUNNING,
        },
    });
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);

    assert.equal(api.applyCeoCompressionMarker("web:test", { state: "completed", source: "auto" }), true);
    const cached = api.getCeoSessionSnapshotCache("web:test");
    assert.equal(cached?.compression, undefined);
    assert.equal(cached?.inflight_turn?.compression, undefined);
    assert.equal(api.activeCeoSessionCompressionState(), null);

    // 标记帧只摘 DOM 上的线；缓存里还留着 running 的话，下一次缓存写的 sync 会把它挂回来。
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "跑一个长任务" }],
    });
    assert.deepEqual(
        dividers(api.U.ceoFeed).map((item) => item.dataset.ceoCompressionState),
        ["completed"]
    );
});

test("state 帧报告不在压缩时清掉缓存里的进行中载体", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "跑一个长任务" }],
        compression: AUTO_RUNNING,
    });
    api.syncCeoCompressionDivider();
    assert.equal(dividers(api.U.ceoFeed).length, 1);

    api.context.applyCeoState({ status: "running", is_running: true });
    assert.equal(api.getCeoSessionSnapshotCache("web:test")?.compression, undefined);
    assert.equal(api.activeCeoSessionCompressionState(), null);
    assert.equal(dividers(api.U.ceoFeed).length, 0);
});

test("被闸门丢掉的内部轮帧照样写缓存：压缩状态与用量读数不再停在上一条放行帧", () => {
    const api = loadApp();
    api.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "上一轮" }],
        inflight_turn: {
            turn_id: "old",
            source: "user",
            status: "running",
            assistant_text: "上一轮的正文",
            frontdoor_token_preflight_diagnostics: {
                final_request_tokens: 180000,
                max_context_tokens: 200000,
                provider_model: "gpt",
            },
        },
    });

    // 通知/心跳轮：没有正文也没有轨道，闸门判"不需要建回合"——但缓存是后端帧的镜像。
    const dropped = api.context.patchCeoInflightTurn({
        turn_id: "hb1",
        source: "heartbeat",
        status: "running",
        compression: AUTO_RUNNING,
        frontdoor_token_preflight_diagnostics: {
            final_request_tokens: 40000,
            max_context_tokens: 200000,
            provider_model: "gpt",
        },
    }, { sessionId: "web:test", cacheField: "inflight_turn" });
    assert.equal(dropped, false);

    const cached = api.getCeoSessionSnapshotCache("web:test");
    assert.equal(cached?.inflight_turn?.turn_id, "hb1");
    assert.equal(cached?.inflight_turn?.compression?.status, "running");
    assert.equal(cached?.inflight_turn?.frontdoor_token_preflight_diagnostics?.final_request_tokens, 40000);
    assert.equal(api.activeCeoSessionCompressionState()?.status, "running");
});

test("在飞帧里的进行中压缩带 seen_at：帧断了之后幽灵线会过期", () => {
    const api = loadApp();
    api.context.handleCeoTurnPatchFrame({
        data: {
            inflight_turn: {
                turn_id: "hb1",
                source: "heartbeat",
                status: "running",
                compression: AUTO_RUNNING,
            },
        },
    }, "web:test");
    const cached = api.getCeoSessionSnapshotCache("web:test");
    assert.equal(typeof cached?.inflight_turn?.compression?.seen_at, "number");
    assert.equal(api.activeCeoSessionCompressionState()?.status, "running");

    // 帧不再来：seen_at 过期后幽灵线必须自己撤掉（缓存写会刷新 cached_at，不能拿它当判据）。
    api.setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            ...cached.inflight_turn,
            compression: { ...cached.inflight_turn.compression, seen_at: -999999999 },
        },
    });
    assert.equal(api.activeCeoSessionCompressionState(), null);
});
