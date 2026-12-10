const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const TASK_VIEW_PATH = "g3ku/web/frontend/org_graph_task_view.js";
const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.hidden = false;
        this.textContent = "";
        this.className = "";
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.children = [];
        this.parentElement = null;
        this._qs = {};
        this.classList = {
            add() {},
            remove() {},
            contains() { return false; },
            toggle() { return false; },
        };
    }

    querySelector(selector) {
        return this._qs[selector] || null;
    }

    querySelectorAll() {
        return [];
    }

    addEventListener() {}

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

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

    createElement() {
        return new StubHTMLElement();
    }

    querySelector() {
        return null;
    }

    querySelectorAll() {
        return [];
    }

    addEventListener() {}
}

function stubRect(left, top, width, height) {
    return { left, top, width, height, right: left + width, bottom: top + height, x: left, y: top };
}

function stubComputed(overrides = {}) {
    return {
        transform: "none",
        filter: "none",
        perspective: "none",
        willChange: "auto",
        contain: "none",
        borderLeftWidth: "0px",
        borderTopWidth: "0px",
        borderRightWidth: "0px",
        borderBottomWidth: "0px",
        zoom: "1",
        ...overrides,
    };
}

function loadApp(layout = null) {
    const artifactContent = new StubHTMLElement();
    const context = {
        console,
        innerWidth: 1256,
        innerHeight: 628,
        getComputedStyle: (element) => (element && element.__computed) || stubComputed(),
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
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { renderNodeContextPlaceholder, renderTaskNodeModelRetryToast, positionTaskNodeModelRetryPopover, setTaskNodeModelRetryFloatOpen, U };`,
        context
    );
    context.__testExports.U.artifactContent = artifactContent;
    const retryFloat = new StubHTMLElement();
    const retryPill = new StubHTMLElement();
    const retryLabel = new StubHTMLElement();
    retryPill._qs[".ceo-retry-pill-label"] = retryLabel;
    const retryPopover = new StubHTMLElement();
    retryPopover.hidden = true;
    context.__testExports.U.taskNodeModelRetryFloat = retryFloat;
    context.__testExports.U.taskNodeModelRetryPill = retryPill;
    context.__testExports.U.taskNodeModelRetryPopover = retryPopover;
    context.__testExports.U.taskNodeModelRetryPopoverMeta = new StubHTMLElement();
    context.__testExports.U.taskNodeModelRetryPopoverDetail = new StubHTMLElement();
    let retryDrawer = null;
    if (layout) {
        if (layout.drawer) {
            retryDrawer = new StubHTMLElement();
            retryDrawer.id = "task-detail-drawer";
            retryDrawer.__computed = stubComputed({
                transform: "matrix(1, 0, 0, 1, -560, -290)",
                borderLeftWidth: "1px",
                borderTopWidth: "1px",
                borderRightWidth: "1px",
                borderBottomWidth: "1px",
            });
            retryDrawer.getBoundingClientRect = () => layout.drawer;
            retryFloat.parentElement = retryDrawer;
        }
        retryPill.parentElement = retryFloat;
        retryPopover.parentElement = retryFloat;
        retryPill.getBoundingClientRect = () => layout.pill;
        retryPopover.getBoundingClientRect = () => layout.popover;
    }
    return { ...context.__testExports, artifactContent, retryFloat, retryPill, retryLabel, retryPopover, retryDrawer };
}

test("renderNodeContextPlaceholder decodes escaped display text for node context", () => {
    const { renderNodeContextPlaceholder, artifactContent } = loadApp();

    renderNodeContextPlaceholder('line1\\nline2\\t\\"quoted\\"\\\\path');

    assert.equal(artifactContent.textContent, 'line1\nline2\t"quoted"\\path');
});

test("task node retry toast renders live frame retry count and error", () => {
    const { renderTaskNodeModelRetryToast, U } = loadApp();

    renderTaskNodeModelRetryToast({
        model_retry_status: {
            state: "retrying",
            retry_count: 8,
            error_message: "Error code: 502 - upstream request failed",
        },
    });

    assert.equal(U.taskNodeModelRetryFloat.hidden, false);
    assert.match(U.taskNodeModelRetryPill.querySelector(".ceo-retry-pill-label").textContent, /第 8 次/);
    assert.match(U.taskNodeModelRetryPopoverMeta.textContent, /第 8 次重试/);
    assert.match(U.taskNodeModelRetryPopoverDetail.textContent, /Error code: 502/);
});

test("task node retry toast skips DOM writes when the retry text is unchanged", () => {
    const { renderTaskNodeModelRetryToast, U } = loadApp();
    let writes = 0;
    let value = "";
    Object.defineProperty(U.taskNodeModelRetryPopoverMeta, "textContent", {
        configurable: true,
        get: () => value,
        set: (next) => {
            writes += 1;
            value = String(next ?? "");
        },
    });
    const status = { model_retry_status: { state: "retrying", retry_count: 2, error_message: "boom" } };

    renderTaskNodeModelRetryToast(status);
    assert.equal(writes, 1);
    // 实时帧每秒多次补丁：文本没变时一次都不许再写，否则每帧强制重排，
    // 小框会以帧频抖动。
    renderTaskNodeModelRetryToast(status);
    renderTaskNodeModelRetryToast(status);
    assert.equal(writes, 1);
});

test("task node retry toast shows last and next retry clock times", () => {
    const { renderTaskNodeModelRetryToast, U } = loadApp();

    renderTaskNodeModelRetryToast({
        model_retry_status: {
            state: "retrying",
            retry_count: 3,
            error_message: "Error code: 502 - upstream request failed",
            last_retry_at: "2026-09-03T14:53:07+08:00",
            next_retry_at: "2026-09-03T14:56:07+08:00",
        },
    });

    assert.match(U.taskNodeModelRetryPopoverMeta.textContent, /第 3 次重试/);
    assert.match(U.taskNodeModelRetryPopoverMeta.textContent, /最新 14:53:07/);
    assert.match(U.taskNodeModelRetryPopoverMeta.textContent, /下次 14:56:07/);
    assert.match(U.taskNodeModelRetryPopoverDetail.textContent, /Error code: 502/);
});

test("task node retry toast keeps full error text for click-to-expand", () => {
    const { renderTaskNodeModelRetryToast, U } = loadApp();
    const longError = `Error code: 429 - ${"rpm exhausted ".repeat(40)}`;

    renderTaskNodeModelRetryToast({
        model_retry_status: {
            state: "retrying",
            retry_count: 4,
            error_message: longError,
        },
    });

    assert.match(U.taskNodeModelRetryPopoverMeta.textContent, /第 4 次重试/);
    assert.equal(U.taskNodeModelRetryPopoverDetail.textContent, longError.trim());
});

test("task node retry toast hides when live frame status is cleared", () => {
    const { renderTaskNodeModelRetryToast, U } = loadApp();

    renderTaskNodeModelRetryToast({ model_retry_status: null });

    assert.equal(U.taskNodeModelRetryFloat.hidden, true);
    assert.equal(U.taskNodeModelRetryPopoverMeta.textContent, "");
    assert.equal(U.taskNodeModelRetryPopoverDetail.textContent, "");
});

test("task node retry toast renders upstream wait seconds and chunk count", () => {
    const { renderTaskNodeModelRetryToast, U } = loadApp();

    renderTaskNodeModelRetryToast({
        model_retry_status: {
            state: "waiting_upstream",
            retry_count: 2,
            waiting_seconds: 95,
            chunk_count: 42,
            chunk_kinds: "line:42",
        },
    });

    const text = U.taskNodeModelRetryPopoverMeta.textContent;
    assert.equal(U.taskNodeModelRetryFloat.hidden, false);
    assert.match(text, /等待上游响应 95 秒/);
    assert.match(text, /已收 42 分片/);
    assert.equal(/次重试/.test(text), false);
    assert.equal(U.taskNodeModelRetryPopoverDetail.textContent, "");
});

test("task node retry popover hides upstream wait state once the frame clears", () => {
    const { renderTaskNodeModelRetryToast, U } = loadApp();

    renderTaskNodeModelRetryToast({ model_retry_status: { state: "waiting_upstream", waiting_seconds: 61 } });
    assert.equal(U.taskNodeModelRetryFloat.hidden, false);

    renderTaskNodeModelRetryToast({ model_retry_status: null });
    assert.equal(U.taskNodeModelRetryFloat.hidden, true);
    assert.equal(U.taskNodeModelRetryPopoverMeta.textContent, "");
    assert.equal(U.taskNodeModelRetryPopoverDetail.textContent, "");
});

// 实测现场（18791）：抽屉 1120×580 居中在 (68,24)，带 1px 边框与 translate(-50%,-50%)；
// 胶囊被 margin-left:auto 顶到标题行右端 (left 1019, bottom 134.4)。抽屉的 transform
// 让它成为浮窗（position:fixed）的包含块，坐标必须相对抽屉内沿算，否则整体被再平移一次。
test("task node retry popover sits under the pill inside the transformed drawer", () => {
    const { retryPopover, setTaskNodeModelRetryFloatOpen } = loadApp({
        drawer: stubRect(68, 24, 1120, 580),
        pill: stubRect(1019, 106.375, 98, 28),
        popover: stubRect(0, 0, 460, 80),
    });

    setTaskNodeModelRetryFloatOpen(true);

    // 抽屉内沿：左 69 / 上 25 / 宽 1118 / 高 578。
    // 浮窗右沿要留 12px：1118 - 460 - 12 = 646；纵向贴胶囊底 8px：134.375 - 25 + 8 ≈ 117。
    assert.equal(retryPopover.style.left, "646px");
    assert.equal(retryPopover.style.top, "117px");
    // 抽屉比视口窄，浮窗宽度也得跟着收：1118 - 12 * 2 = 1094。
    assert.equal(retryPopover.style.maxWidth, "1094px");
});

test("task node retry popover keeps viewport coordinates when no ancestor forms a containing block", () => {
    const { retryPopover, setTaskNodeModelRetryFloatOpen } = loadApp({
        drawer: null,
        pill: stubRect(1019, 106.375, 98, 28),
        popover: stubRect(0, 0, 460, 80),
    });

    setTaskNodeModelRetryFloatOpen(true);

    // 视口 1256 宽：1019 摆不下 460，回收成 1256 - 460 - 12 = 784；纵向 134.375 + 8 ≈ 142。
    assert.equal(retryPopover.style.left, "784px");
    assert.equal(retryPopover.style.top, "142px");
    assert.equal(retryPopover.style.maxWidth, undefined);
});
