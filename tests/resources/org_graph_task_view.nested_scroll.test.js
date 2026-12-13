"use strict";

// 节点详情「整段重建不把卡内滚动位置归零」合同。
//
// task.node.patch 每来一帧都会 showAgent(forceRefresh) → renderExecutionTrace 整段
// traceList.innerHTML 重建：外层列表的 scrollTop 有专门的捕获/还原道，卡内那些封顶滚动
// 框（工具输出/参数框、横向工具条、展开后的中途文本）没有，重建即归零——操作员正在回翻
// 工具输出时位置被拽回顶，就是这条缺口。

const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const CODE = readFrontendSources(["task_view", "app"]).join("\n");

function matchesOne(el, part) {
    const wanted = String(part || "").split(".").filter(Boolean);
    const own = String(el.className || "").split(/\s+/).filter(Boolean);
    (el._classes || []).forEach((name) => own.push(name));
    if (el.tagName) own.push(String(el.tagName).toLowerCase());
    return wanted.every((name) => own.includes(name));
}

function matches(el, selector) {
    return String(selector || "").split(",").map((s) => s.trim()).filter(Boolean)
        .some((part) => matchesOne(el, part));
}

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor(tagName = "DIV") {
        super();
        this.tagName = tagName;
        this.className = "";
        this.dataset = {};
        this.attributes = {};
        this.style = {};
        this.textContent = "";
        this.hidden = false;
        this.open = false;
        this.scrollTop = 0;
        this.scrollLeft = 0;
        this.children = [];
        this.parentElement = null;
        this._classes = new Set();
        this.classList = {
            add: (...names) => names.forEach((n) => this._classes.add(n)),
            remove: (...names) => names.forEach((n) => this._classes.delete(n)),
            contains: (n) => this._classes.has(n) || String(this.className || "").split(/\s+/).includes(n),
            toggle: (n, on) => {
                const next = on === undefined ? !this.classList.contains(n) : !!on;
                if (next) this.classList.add(n); else this.classList.remove(n);
                return next;
            },
        };
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === "data-trace-key") this.dataset.traceKey = String(value);
        if (name === "data-round-key") this.dataset.roundKey = String(value);
        if (name === "data-tool-key") this.dataset.toolKey = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector(selector) {
        for (const child of this.children) {
            if (matches(child, selector)) return child;
            const nested = child.querySelector(selector);
            if (nested) return nested;
        }
        return null;
    }

    querySelectorAll(selector) {
        const out = [];
        const walk = (node) => {
            node.children.forEach((child) => {
                if (matches(child, selector)) out.push(child);
                walk(child);
            });
        };
        walk(this);
        return out;
    }

    closest(selector) {
        let node = this;
        while (node) {
            if (matches(node, selector)) return node;
            node = node.parentElement;
        }
        return null;
    }

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

    addEventListener() {}
    getBoundingClientRect() { return { top: 0, bottom: 0, height: 0, left: 0, right: 0, width: 0 }; }
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

function el(tag, className = "") {
    const node = new StubHTMLElement(tag);
    node.className = className;
    return node;
}

function load() {
    const documentListeners = {};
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
        document: {
            getElementById: () => null,
            createElement: (tag) => new StubHTMLElement(tag || "DIV"),
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener: (type, handler) => { (documentListeners[type] ||= []).push(handler); },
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
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => { callback(); return 1; },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener: () => {},
        removeEventListener: () => {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${CODE}\nthis.__x = { captureTaskDetailViewState, normalizeTaskDetailViewState, restoreTaskDetailViewState, applyTaskTraceItemViewState, reapplyTaskTraceNestedScroll, trackTraceHydration, whenTraceHydrationSettled, setTraceRoundActiveTool, applyTaskScrollTopIfReachable, holdTaskDetailScrollTop, holdTaskDetailListHeight, releaseTaskDetailListHeight, S, U };`,
        context,
    );
    const api = context.__x;
    api.U.adFlow = el("DIV");
    api.U.adMessages = null;
    api.U.adSpawnReviews = null;
    api.U.detail = el("DIV");
    api.U.artifactList = el("DIV");
    api.U.artifactContent = el("DIV");
    // 滚动偏移按事件记：桩件要真的派发一次 scroll，捕获才读得到位置。
    api.scrollElement = (node, { top = 0, left = 0 } = {}) => {
        node.scrollTop = top;
        node.scrollLeft = left;
        (documentListeners.scroll || []).forEach((handler) => handler({ target: node }));
    };
    return api;
}

// 一张展开的轮次卡：一轮工具条（横向滚动）+ 一个已选中的工具面板（输出框纵向滚动）。
function buildTraceList(api, { stripLeft = 0, outputTop = 0, outputLeft = 0, titleTop = 0, panelHidden = false } = {}) {
    const list = el("DIV", "task-trace-list");
    const step = el("DETAILS", "interaction-step task-trace-step");
    step.open = true;
    step.setAttribute("data-trace-key", "turn:2");
    const title = el("SPAN", "interaction-step-title");
    title.textContent = "进展 2";
    api.scrollElement(title, { top: titleTop });
    step.appendChild(title);

    const host = el("DIV", "task-trace-round-tools");
    host.setAttribute("data-round-key", "turn:2");
    host.setAttribute("data-active-tool-key", panelHidden ? "" : "turn:2:tool:call-c");
    const strip = el("DIV", "task-trace-round-strip");
    api.scrollElement(strip, { left: stripLeft });
    const chip = el("BUTTON", "task-trace-round-chip");
    chip.setAttribute("data-tool-key", "turn:2:tool:call-c");
    if (!panelHidden) chip.classList.add("is-active");
    strip.appendChild(chip);
    host.appendChild(strip);

    const panel = el("SECTION", "task-trace-round-panel");
    panel.setAttribute("data-tool-key", "turn:2:tool:call-c");
    panel.hidden = panelHidden;
    const code = el("DIV", "code-block task-trace-code task-trace-output-value");
    api.scrollElement(code, { top: outputTop, left: outputLeft });
    panel.appendChild(code);
    host.appendChild(panel);

    step.appendChild(host);
    list.appendChild(step);
    api.U.adFlow.appendChild(list);
    return { list, step, host, strip, panel, code, title };
}

function nextTick() {
    return new Promise((resolve) => setTimeout(resolve, 0));
}

test("卡内滚动位置随视图状态一起捕获，重建后原位还原", () => {
    const api = load();
    buildTraceList(api, { stripLeft: 96, outputTop: 240, outputLeft: 18, titleTop: 40 });

    const state = api.captureTaskDetailViewState();
    const scrolls = state.traceItems[0].scrolls;
    assert.equal(scrolls["turn:2::strip::0"].left, 96);
    assert.equal(scrolls["turn:2::code::0"].top, 240);
    assert.equal(scrolls["turn:2::code::0"].left, 18);
    assert.equal(scrolls["turn:2::title::0"].top, 40);

    // 整段重建：新 DOM 的滚动位置全在 0，面板默认收起。
    api.U.adFlow.replaceChildren?.();
    api.U.adFlow.children = [];
    const rebuilt = buildTraceList(api, { panelHidden: true });
    api.restoreTaskDetailViewState(state);

    assert.equal(rebuilt.strip.scrollLeft, 96, "横向工具条不能被拽回最左");
    assert.equal(rebuilt.code.scrollTop, 240, "工具输出框不能被拽回顶");
    assert.equal(rebuilt.code.scrollLeft, 18);
    assert.equal(rebuilt.title.scrollTop, 40);
    assert.equal(rebuilt.panel.hidden, false, "选中的面板要先放回可见，滚动位置才有地方落");
});

test("输出框水合落地后，被预览夹住的偏移再放一次", async () => {
    const api = load();
    buildTraceList(api, { outputTop: 400 });
    const state = api.captureTaskDetailViewState();

    api.U.adFlow.children = [];
    const rebuilt = buildTraceList(api);

    let release = null;
    api.trackTraceHydration(new Promise((resolve) => { release = resolve; }));
    api.restoreTaskDetailViewState(state);
    // 重建那一刻面板里还是预览：内容不够高，浏览器把 400 夹成 0。
    rebuilt.code.scrollTop = 0;
    await nextTick();
    assert.equal(rebuilt.code.scrollTop, 0, "水合没落地前不补");

    release();
    await nextTick();
    assert.equal(rebuilt.code.scrollTop, 400, "水合落地后内容变高，偏移要补回去");
});

test("没滚过的框不写进状态，归一后零偏移全部丢掉", () => {
    const api = load();
    buildTraceList(api);

    const state = api.captureTaskDetailViewState();
    assert.deepEqual(Object.keys(state.traceItems[0].scrolls), []);

    const normalized = api.normalizeTaskDetailViewState({
        traceItems: [{ key: "turn:2", scrolls: { "turn:2::code::0": { top: 0, left: 0 }, "turn:2::strip::0": { top: 0, left: 12 } } }],
    });
    assert.deepEqual(Object.keys(normalized.traceItems[0].scrolls), ["turn:2::strip::0"]);
    assert.equal(normalized.traceItems[0].scrolls["turn:2::strip::0"].left, 12);
});

// ---- 外层列表的落位契约：可达才写、不可达挂起、重建前占位 ----
// 节点运行时每个 task.node.patch 都会整段重建 traceList；清空那一刻浏览器把 scrollTop
// 夹到新的 maxTop，异步水合再把高度长回来。旧实现把「夹取后的值」直接写回并只补两帧，
// 下一次捕获就把它当基准 —— 操作员看到的就是工具流程的滚动条定期回退。

function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
}

test("目标不可达时不写：不把夹取后的位置当成新基准", () => {
    const api = load();
    const list = el("DIV", "task-trace-list");
    list.scrollHeight = 1000;
    list.clientHeight = 500;   // maxTop = 500
    list.scrollTop = 0;

    api.applyTaskScrollTopIfReachable(list, 800);

    assert.equal(list.scrollTop, 0, "800 不可达之前不写");
});

test("高度回涨后挂起的落位补到目标", async () => {
    const api = load();
    const list = el("DIV", "task-trace-list");
    list.scrollHeight = 1000;
    list.clientHeight = 500;

    api.holdTaskDetailScrollTop(list, 800);
    await sleep(40);
    assert.equal(list.scrollTop, 0, "还没长回来，保持不动");

    list.scrollHeight = 2000;   // 水合落地，高度长回来
    await sleep(60);
    assert.equal(list.scrollTop, 800, "可达后补到目标位置");
});

test("重建前占位撑住高度，内容追平后撤销", async () => {
    const api = load();
    const list = el("DIV", "task-trace-list");
    list.offsetHeight = 1000;
    list.scrollHeight = 1000;
    list.clientHeight = 500;
    // 撑高度只为护住滚动位置：有位置要护时才占位。
    api.scrollElement(list, { top: 120 });

    api.holdTaskDetailListHeight(list);
    assert.equal(list.style.minHeight, "1000px", "重建期间高度不塌");

    const last = el("DIV");
    last.getBoundingClientRect = () => ({ top: 0, bottom: 1200, height: 1200 });
    list.appendChild(last);
    list.getBoundingClientRect = () => ({ top: 0, bottom: 0, height: 0, left: 0, right: 0, width: 0 });
    api.releaseTaskDetailListHeight(list);
    await sleep(40);

    assert.equal(list.style.minHeight, "", "内容追平后撤占位");
});

test("这一节与外层面板都没滚过时，重建前不占位", () => {
    const api = load();
    const list = el("DIV", "task-trace-list");
    list.offsetHeight = 1000;

    api.holdTaskDetailListHeight(list);

    assert.ok(!list.style.minHeight, "没有位置要护时不读布局");
});
