const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 流式车道「滚一点弹一点」的回归：用户滚轮上翻后（跟随位已摘、进入 1.5s 手势窗口），
// 下一帧 preserve mutation 若仍按「手势之前的那一帧」挂 hold，hold 会把用户刚滚出来的
// 位移写回去 —— 表现就是原地抽搐。这里用队列式 rAF 复现「用户滚动发生在 mutation 之后、
// hold tick 之前」这个真实顺序。

const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");

class TestNode {
    constructor(key = "", height = 1000) {
        this.dataset = key ? { ceoKey: key } : {};
        this.attributes = {};
        this.className = "";
        this.hidden = false;
        this.style = {};
        this._height = height;
        this._parent = null;
        this.classList = { add() {}, remove() {}, contains() { return false; }, toggle() {} };
    }
    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === "data-ceo-key") this.dataset.ceoKey = String(value);
    }
    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }
    getBoundingClientRect() {
        const feed = this._parent;
        if (!feed) return { top: 0, height: this._height };
        return { top: feed.contentTopOf(this) - feed.scrollTop, height: this._height };
    }
}

class TestFeed extends TestNode {
    constructor() {
        super("", 0);
        this.clientHeight = 572;
        this.children = [];
        this._scrollTop = 0;
        this.style = {};
    }
    get scrollTop() {
        return Math.max(0, Math.min(this._scrollTop, this.maxTop));
    }
    set scrollTop(value) {
        this._scrollTop = Math.max(0, Number(value) || 0);
    }
    get maxTop() {
        return Math.max(0, this.scrollHeight - this.clientHeight);
    }
    get scrollHeight() {
        return this.children.reduce((sum, child) => sum + (child._height || 0), 0);
    }
    contentTopOf(node) {
        let top = 0;
        for (const child of this.children) {
            if (child === node) return top;
            top += child._height || 0;
        }
        return top;
    }
    getBoundingClientRect() {
        return { top: 0, height: this.clientHeight };
    }
    appendChild(child) {
        child._parent = this;
        this.children.push(child);
        return child;
    }
    replaceChildren(...nodes) {
        this.children.forEach((child) => { child._parent = null; });
        this.children = [];
        nodes.forEach((node) => this.appendChild(node));
        this._scrollTop = this.scrollTop;
    }
    querySelector() { return null; }
    querySelectorAll() { return []; }
}

let rafQueue = [];
function flushRaf(limit = 200) {
    for (let round = 0; round < limit && rafQueue.length; round += 1) {
        const batch = rafQueue.splice(0, rafQueue.length);
        batch.forEach((callback) => callback(Date.now()));
    }
}

function loadApp() {
    rafQueue = [];
    const feed = new TestFeed();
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
            createElement: () => new TestNode(),
            addEventListener: () => {},
        },
        Element: TestNode,
        HTMLElement: TestNode,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        performance: { now: () => Date.now() },
        // 队列式 rAF：hold 的重试与还原都等到 flush 时才跑，才能复现「用户滚动发生在
        // mutation 之后、tick 之前」。
        requestAnimationFrame: (callback) => { rafQueue.push(callback); return rafQueue.length; },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { mutateCeoFeed, handleCeoFeedUserGesture, S, U };`,
        context
    );
    const api = context.__testExports;
    api.U.ceoFeed = feed;
    api.U.ceoScrollToLatestBtn = { hidden: true, classList: { toggle() {} } };
    vm.runInContext("syncCeoSilentTurnGroups = () => {};", context);
    return { api, feed };
}

test("滚轮上翻后：下一帧流式 mutation 不得把用户刚滚出的位置写回", () => {
    const { api, feed } = loadApp();
    feed.replaceChildren(new TestNode("m:1", 5000));
    // 用户本来在底部附近（跟随态），然后上翻。
    feed.scrollTop = 4600;
    if (api.ceoFeedViewportTarget !== undefined) api.ceoFeedViewportTarget = null;

    // 滚轮上翻：跟随位摘掉、进入 1.5s 手势窗口。
    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -120, target: feed });
    assert.equal(api.S.ceoFeedFollowLatest, false, "上翻应当场脱离跟随");

    // 流式下一帧：此刻 capture 读到的还是用户滚动前的 4600（滚动由浏览器在事件之后执行）。
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });

    // 用户实际滚到 3800（真实浏览器里发生在 mutation 之后、hold tick 之前）。
    feed.scrollTop = 3800;
    flushRaf();

    assert.equal(feed.scrollTop, 3800, "手势窗口内不得把位置写回手势前的快照");
});
