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
        this.hidden = false;
        this.disabled = false;
        this.textContent = "";
        this.className = "";
        this.dataset = {};
        this.attributes = {};
        this.classList = {
            add: () => {},
            remove: () => {},
            contains: () => false,
            toggle: () => {},
        };
    }
    addEventListener() {}
    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }
    removeAttribute(name) {
        delete this.attributes[name];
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
}

function loadApp() {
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
        this.__testExports = { S, U, syncCeoCompressionDivider, syncCeoModelRetryToast, toggleCeoModelRetryFloat, setCeoModelRetryFloatOpen, ceoModelRetryPopoverParts, setCeoSessionSnapshotCache, handleCeoError, syncCeoPrimaryButton, normalizeCeoSnapshotCompressionMarker, ceoCompressionDividerInner, syncCeoCompressionRetryAffordances, convertCeoRunningDividerToTerminal, applyCeoSessionsPayload };`,
        context
    );
    context.__testExports.U.ceoModelRetryFloat = new StubHTMLElement();
    context.__testExports.U.ceoModelRetryFloat.hidden = true;
    context.__testExports.U.ceoModelRetryPill = new StubHTMLElement("BUTTON");
    context.__testExports.U.ceoModelRetryPopover = new StubHTMLElement();
    context.__testExports.U.ceoModelRetryPopover.hidden = true;
    context.__testExports.U.ceoModelRetryPopoverMeta = new StubHTMLElement();
    context.__testExports.U.ceoModelRetryPopoverDetail = new StubHTMLElement();
    context.__testExports.U.ceoInput = new StubHTMLTextAreaElement();
    context.__testExports.U.ceoSend = new StubHTMLButtonElement();
    context.__testExports.S.ceoUploads = [];
    context.__testExports.__toasts = [];
    context.showToast = (payload) => context.__testExports.__toasts.push(payload);
    context.ApiClient = { setActiveSessionId: () => {} };
    context.refreshCeoSessionLinkSummary = () => {};
    context.resetCeoComposerForSessionChange = () => {};
    context.patchCeoSessionRuntimeState = () => false;
    context.renderCeoSessions = () => {};
    context.syncCeoSessionActions = () => {};
    context.finalizeCeoTurn = () => {};
    context.syncCeoAttachButton = () => {};
    context.icons = () => {};
    context.activeSessionIsReadonly = () => false;
    context.__testExports.S.activeSessionId = "web:test";
    return context.__testExports;
}

test("压缩进度改由会话流区分线承载，输入区不再保留压缩 toast 元素", () => {
    const html = fs.readFileSync("g3ku/web/frontend/org_graph.html", "utf8");

    assert.equal(html.includes("ceo-compression-toast"), false);
    assert.equal(html.includes("ceoModelModeCurrent"), false);
    assert.equal(html.includes("id=\"ceo-model-mode-current\""), false);
    assert.equal(html.includes("ceo-context-usage-brain-ring"), true);
    assert.match(html, /<span id="ceo-context-usage-brain-hint"[^>]*>长按压缩上下文<\/span>/);
});

test("model retry status lives in a composer pill, not a chat banner", () => {
    const html = fs.readFileSync("g3ku/web/frontend/org_graph.html", "utf8");

    // 旧横幅整块撤掉；浮标与浮窗都挂在输入区里，浮标在输入框左上方。
    assert.equal(html.includes("ceo-model-retry-toast"), false);
    assert.match(html, /<div class="chat-input-area">\s*<div id="ceo-model-retry-float"/);
    assert.match(html, /id="ceo-model-retry-popover-meta"/);
    assert.match(html, /id="ceo-model-retry-popover-detail"/);
    assert.match(html, /class="ceo-retry-pill-label">请求自动重试中</);
});

test("retry pill only reflects the active session's own retry status", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast } = loadApp();
    S.activeSessionId = "web:a";
    setCeoSessionSnapshotCache("web:a", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:a",
            model_retry_status: { state: "retrying", retry_count: 2, error_message: "Error code: 429" },
        },
    });
    syncCeoModelRetryToast();
    assert.equal(U.ceoModelRetryFloat.hidden, false);

    // 切到另一个会话：它自己没在重试，浮标就不能跟过来。
    S.activeSessionId = "web:b";
    setCeoSessionSnapshotCache("web:b", {
        inflight_turn: { status: "running", turn_id: "turn:b" },
    });
    syncCeoModelRetryToast();
    assert.equal(U.ceoModelRetryFloat.hidden, true);
    assert.equal(U.ceoModelRetryPopoverDetail.textContent, "");

    // 连缓存都还没有的会话同样不显示。
    S.activeSessionId = "web:c";
    syncCeoModelRetryToast();
    assert.equal(U.ceoModelRetryFloat.hidden, true);
});

test("retry pill shows the provider error inside its popover", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast } = loadApp();
    S.activeSessionId = "web:test";
    setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:retry",
            model_retry_status: {
                state: "retrying",
                retry_count: 4,
                error_message: "Error code: 429 - Server is busy",
            },
        },
    });

    syncCeoModelRetryToast();

    // 状态本身落在小浮标上；错误原文不再铺在横幅里，点开才展开。
    assert.equal(U.ceoModelRetryFloat.hidden, false);
    assert.equal(U.ceoModelRetryPopover.hidden, true);
    assert.match(U.ceoModelRetryPopoverMeta.textContent, /第 4 次重试/);
    assert.match(U.ceoModelRetryPopoverDetail.textContent, /Error code: 429/);
});

test("model retry popover carries last and next retry clock times in the meta line", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast } = loadApp();
    S.activeSessionId = "web:test";
    setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:retry",
            model_retry_status: {
                state: "retrying",
                retry_count: 2,
                error_message: "Error code: 429 - Server is busy",
                last_retry_at: "2026-09-03T14:53:07+08:00",
                next_retry_at: "2026-09-03T14:55:07+08:00",
            },
        },
    });

    syncCeoModelRetryToast();

    const meta = U.ceoModelRetryPopoverMeta.textContent;
    assert.match(meta, /第 2 次重试/);
    assert.match(meta, /最新 14:53:07/);
    assert.match(meta, /下次 14:55:07/);
    // 节奏与错误原文分两行摆：长栈留在 detail，不把时间挤掉。
    assert.equal(U.ceoModelRetryPopoverDetail.textContent, "Error code: 429 - Server is busy");
});

test("clicking the retry pill toggles the popover open and closed", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast, toggleCeoModelRetryFloat, setCeoModelRetryFloatOpen } = loadApp();
    S.activeSessionId = "web:test";
    setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:retry",
            model_retry_status: { state: "retrying", retry_count: 1 },
        },
    });
    syncCeoModelRetryToast();
    assert.equal(U.ceoModelRetryPopover.hidden, true);

    toggleCeoModelRetryFloat();
    assert.equal(U.ceoModelRetryPopover.hidden, false);
    assert.equal(U.ceoModelRetryPill.attributes["aria-expanded"], "true");

    setCeoModelRetryFloatOpen(false);
    assert.equal(U.ceoModelRetryPopover.hidden, true);
    assert.equal(U.ceoModelRetryPill.attributes["aria-expanded"], "false");
});

test("model retry pill hides when live inflight retry state clears", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast } = loadApp();
    S.activeSessionId = "web:test";
    setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:retry",
            model_retry_status: null,
        },
    });

    syncCeoModelRetryToast();

    assert.equal(U.ceoModelRetryFloat.hidden, true);
    assert.equal(U.ceoModelRetryPopoverDetail.textContent, "");
});

test("primary button stays in pause state while compression is running", () => {
    const { syncCeoPrimaryButton, setCeoSessionSnapshotCache, S, U } = loadApp();
    // 压缩在途 = 会话没停稳：主按钮必须留着暂停入口。判据现算自会话级 compression，
    // 不再依赖调用方先把 S.ceoTurnActive 写成 true（那个布尔量逐帧被抹）。
    S.activeSessionId = "web:test";
    S.ceoSessions = [{ session_id: "web:test", is_readonly: false }];
    setCeoSessionSnapshotCache("web:test", {
        compression: { status: "running", source: "auto" },
    });
    U.ceoInput.value = "";

    syncCeoPrimaryButton();

    assert.equal(U.ceoSend.disabled, false);
    assert.match(U.ceoSend.innerHTML, /暂停/);
});

test("context window overflow errors show a toast", () => {
    const { handleCeoError, __toasts } = loadApp();

    handleCeoError({
        code: "frontdoor_context_window_exceeded",
        message: "上下文大小超出当前模型openai:gpt-5.2，请更改模型链配置后继续",
    });

    assert.equal(__toasts.length, 1);
    assert.equal(__toasts[0].title, "上下文超限");
    assert.match(String(__toasts[0].text || ""), /上下文大小超出当前模型openai:gpt-5\.2/);
});

test("model retry toast 在载荷静默时显示等待上游的秒数与分片数", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast } = loadApp();
    S.activeSessionId = "web:test";
    setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:wait",
            model_retry_status: {
                state: "waiting_upstream",
                retry_count: 1,
                waiting_seconds: 61,
                chunk_count: 1284,
                chunk_kinds: "line:1200,event:response.keepalive:84",
                model_refs: ["primary"],
                delay_seconds: 0,
            },
        },
    });

    syncCeoModelRetryToast();

    const text = U.ceoModelRetryPopoverMeta.textContent;
    assert.equal(U.ceoModelRetryFloat.hidden, false);
    assert.match(text, /等待上游响应 61 秒/);
    assert.match(text, /已收 1284 分片/);
    assert.equal(/次重试/.test(text), false);
});

test("model retry toast 不把未知状态当成等待上游", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast } = loadApp();
    S.activeSessionId = "web:test";
    setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:wait",
            model_retry_status: { state: "waiting-upstream", waiting_seconds: 61 },
        },
    });

    syncCeoModelRetryToast();

    assert.equal(U.ceoModelRetryFloat.hidden, true);
    assert.equal(U.ceoModelRetryPopoverMeta.textContent, "");
});
test("压缩失败线与暂停线一致：行内重新压缩，外部原话落到线下同宽一块", () => {
    const app = loadApp();
    const rejection = "Inappropriate input/output rejected for security reasons";
    const marker = app.normalizeCeoSnapshotCompressionMarker({
        state: "failed",
        source: "manual",
        stats: { error_text: rejection },
    });
    assert.equal(marker.state, "failed");
    assert.equal(marker.error_text, rejection);
    // 未知档仍然不画线：状态词表是白名单，不是"任何字符串都当一档"。
    assert.equal(app.normalizeCeoSnapshotCompressionMarker({ state: "cancelled", stats: {} }), null);

    const html = app.ceoCompressionDividerInner("failed", { detail: rejection, retry: true });
    // 线上只有标签与行内重试按钮，失败不再挂感叹号；原话不能挤进同一行。
    assert.match(html, /<div class="ceo-compression-divider-inner"><span>压缩失败<\/span><button[^>]*data-ceo-compress-retry/);
    assert.equal(html.includes("ceo-compression-divider-alert"), false);
    assert.equal(html.includes("压缩失败："), false);
    // 原话在线下独立的块里，重试动作留在线上。
    const retryIndex = html.indexOf("重新压缩");
    const detailIndex = html.indexOf('class="ceo-compression-divider-detail"');
    assert.ok(detailIndex > html.indexOf('class="ceo-compression-divider-inner"'));
    assert.ok(html.indexOf(rejection) > detailIndex);
    assert.ok(retryIndex > 0 && retryIndex < detailIndex);
    // 没有原话时只有线，不出现空的「：」，也不凭空长出一块正文。
    assert.equal(
        app.ceoCompressionDividerInner("paused", {}).includes("ceo-compression-divider-detail"),
        false,
    );
    assert.equal(
        app.ceoCompressionDividerInner("failed", { retry: true }).includes("ceo-compression-divider-detail"),
        false,
    );
});

test("失败线上的原话按文本处理，不当结构交给 innerHTML", () => {
    const app = loadApp();
    const rendered = app.ceoCompressionDividerInner("failed", {
        detail: 'rejected <img src=x onerror=alert(1)> & "quoted"',
    });
    assert.equal(rendered.includes("<img"), false);
    assert.equal(rendered.includes("&lt;img"), true);
    assert.equal(rendered.includes("&amp;"), true);
});

test("失败那条线也挂「重新压缩」，且只挂在最后一条上", () => {
    const app = loadApp();
    const row = {
        className: "ceo-compression-divider is-failed",
        dataset: { ceoCompressionState: "failed", ceoCompressionDetail: "provider said no" },
        innerHTML: "",
    };
    const older = { className: "is-failed", dataset: { ceoCompressionState: "failed" }, innerHTML: "" };
    app.U.ceoFeed = { querySelectorAll: () => [older, row] };
    app.syncCeoCompressionRetryAffordances();
    assert.equal(row.dataset.ceoCompressionRetry, "1");
    assert.equal(row.innerHTML.includes("重新压缩"), true);
    // 重挂时原话不能被丢掉，且重试按钮必须回到行内，而不是落进正文块。
    const retryIndex = row.innerHTML.indexOf("重新压缩");
    const detailIndex = row.innerHTML.indexOf('class="ceo-compression-divider-detail"');
    assert.ok(row.innerHTML.indexOf("provider said no") > detailIndex);
    assert.ok(retryIndex > 0 && retryIndex < detailIndex);
    assert.equal(older.dataset.ceoCompressionRetry || "", "");
});

test("轮询到 failed 时把进行中的线就地转成终态，不先删再等重连", () => {
    const app = loadApp();
    const running = {
        className: "ceo-compression-divider is-running",
        dataset: {},
        attributes: {},
        setAttribute(name, value) {
            this.attributes[name] = String(value);
        },
        innerHTML: "",
    };
    app.U.ceoFeed = {
        querySelector: () => running,
        querySelectorAll: () => [running],
    };
    assert.equal(app.convertCeoRunningDividerToTerminal("failed", "upstream refused the summary"), true);
    assert.equal(running.dataset.ceoCompressionState, "failed");
    assert.equal(running.dataset.ceoCompressionDetail, "upstream refused the summary");
    assert.equal(running.className.includes("is-running"), false);
    assert.equal(running.className.includes("is-failed"), true);
    assert.equal(running.innerHTML.includes("<span>压缩失败</span>"), true);
    assert.equal(running.innerHTML.includes("压缩失败："), false);
    assert.equal(running.innerHTML.includes("ceo-compression-divider-alert"), false);
    assert.equal(running.innerHTML.includes("upstream refused the summary"), true);
    assert.equal(running.innerHTML.includes("ceo-compression-divider-detail"), true);
});

test("新建会话切到没有重试的新会话时，浮标不能留在新会话上方", () => {
    const { S, U, setCeoSessionSnapshotCache, syncCeoModelRetryToast, applyCeoSessionsPayload } = loadApp();
    S.ceoSessions = [{ session_id: "web:old" }, { session_id: "web:new" }];
    S.activeSessionId = "web:old";
    setCeoSessionSnapshotCache("web:old", {
        inflight_turn: {
            status: "running",
            turn_id: "turn:old",
            model_retry_status: { state: "retrying", retry_count: 8, error_message: "Error code: 429 - tpm exhausted" },
        },
    });
    syncCeoModelRetryToast();
    assert.equal(U.ceoModelRetryFloat.hidden, false);

    // 新建会话的应答切到新会话：新会话没有 cache 条目，也没有重试。
    applyCeoSessionsPayload(
        {
            items: [{ session_id: "web:old" }, { session_id: "web:new" }],
            active_session_id: "web:new",
        },
        { preferLocalActive: false }
    );

    assert.equal(S.activeSessionId, "web:new");
    assert.equal(U.ceoModelRetryFloat.hidden, true, "新会话没有重试，浮标不能跟过来");
    assert.equal(U.ceoModelRetryPopoverMeta.textContent, "");
    assert.equal(U.ceoModelRetryPopoverDetail.textContent, "");
});
