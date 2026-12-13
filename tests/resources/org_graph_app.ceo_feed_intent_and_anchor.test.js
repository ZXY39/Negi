const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { readFrontendSources, FRONTEND_DIR } = require("./support/frontend_sources.js");

// 会话流滚动意图与锚点契约（路线 A + 三条配套）：
// 1) 会话面必须关掉浏览器滚动锚定——它是第三方 scrollTop 写入源；
// 2) 塌陷夹取之后内容回涨，不得被判成「用户上翻」（基线必须带塌陷标记）；
// 3) 点击不是滚动手势：贴底漂移后点一下不得摘掉跟随；
// 4) feed 的直接子元素（含压缩分隔线、实时回合）必须带稳定 key，否则锚点退化成像素。
// 桩模拟浏览器语义：内容撑不住时读到的 scrollTop 就是被夹过的值。

const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");

class TestNode {
    constructor(key = "", height = 1000) {
        this.dataset = key ? { ceoKey: key } : {};
        this.attributes = {};
        this.className = "";
        this.hidden = false;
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
    addEventListener() {}
    querySelector() { return new TestNode(); }
    querySelectorAll() { return []; }
    getBoundingClientRect() {
        if (this._height === 0) return { top: 0, height: 0 };
        const feed = this._parent;
        if (!feed) return { top: 0, height: this._height };
        return { top: feed.contentTopOf(this) - feed.scrollTop, height: this._height };
    }
}

class TestFeed extends TestNode {
    constructor() {
        super("", 0);
        this.clientHeight = 500;
        this.children = [];
        this._scrollTop = 0;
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
    querySelector() { return null; }
    querySelectorAll() { return []; }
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
}

let rafQueue = [];

function flushRaf() {
    for (let round = 0; round < 200 && rafQueue.length; round += 1) {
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
        requestAnimationFrame: (callback) => { rafQueue.push(callback); return rafQueue.length; },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = {`
        + ` mutateCeoFeed, captureCeoFeedScrollSnapshot, captureCeoFeedViewState, applyCeoFeedViewportTarget,`
        + ` handleCeoFeedUserGesture, handleCeoFeedScrollEvent, ceoFeedUserMovedFromProgrammaticTop,`
        + ` createPendingCeoTurn, buildCeoCompressionDividerElement, S, U };`,
        context
    );
    const api = context.__testExports;
    api.U.ceoFeed = feed;
    api.U.ceoScrollToLatestBtn = { hidden: true, classList: { toggle() {} } };
    vm.runInContext("syncCeoSilentTurnGroups = () => {};", context);
    return { api, feed };
}

function seedFeed(feed) {
    feed.replaceChildren(
        new TestNode("k:1", 1000),
        new TestNode("k:2", 1000),
        new TestNode("k:3", 1000)
    );
}

test("会话面必须关闭浏览器滚动锚定", () => {
    const css = fs.readFileSync(path.join(FRONTEND_DIR, "org_graph.css"), "utf8");
    const blocks = css.match(/\.chat-feed\s*\{[^}]*\}/g) || [];
    assert.ok(blocks.length > 0, "org_graph.css 里必须还有 .chat-feed 规则");
    assert.ok(
        blocks.some((block) => /overflow-anchor:\s*none/.test(block)),
        ".chat-feed 必须声明 overflow-anchor: none：浏览器锚定会在上方内容塌陷时自己压低 scrollTop，"
        + "读数车道会把那一下当成用户上翻并摘掉跟随"
    );
});

test("塌陷夹取后内容回涨，不得被判成用户上翻", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoFeedFollowLatest = true;
    seedFeed(feed);
    api.applyCeoFeedViewportTarget({ kind: "bottom" });
    assert.equal(feed.scrollTop, 2500, "先钉到底并留下程序基线");

    // 上方内容塌陷：浏览器把读数夹小，并为此派发一格 scroll（内容变矮时的夹取不是用户滚动）。
    feed.children[0]._height = 200;
    feed._scrollTop = feed.scrollTop;
    assert.equal(feed.scrollTop, 1700, "夹取后的读数");
    api.handleCeoFeedScrollEvent();
    // 内容在别处回涨（输出块水合 / 图片落地），总高度回到原值之上。
    feed.children[2]._height = 1800;
    assert.ok(feed.scrollHeight >= 3000 - 1, "总高度已回到基线高度");

    assert.equal(
        api.ceoFeedUserMovedFromProgrammaticTop(feed),
        false,
        "基线只跟「上次写入时的高度」比，塌陷后回涨会让旧基线重新生效，把夹取当成用户上翻"
    );
    api.handleCeoFeedScrollEvent();
    assert.equal(api.S.ceoFeedFollowLatest, true, "塌陷后回涨不得摘掉跟随");
});

test("点击不算滚动手势：贴底漂移后点一下不得摘掉跟随", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoFeedFollowLatest = true;
    seedFeed(feed);
    api.applyCeoFeedViewportTarget({ kind: "bottom" });

    // 贴底之后内容又长高（懒水合 / 图片）：视口离开底部，但用户仍在「跟随最新」。
    feed.appendChild(new TestNode("k:4", 800));
    assert.equal(api.S.ceoFeedFollowLatest, true);

    // 用户在会话面里点了一下（展开工具卡 / 复制），并没有滚动。
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });
    flushRaf();

    assert.equal(
        api.S.ceoFeedFollowLatest,
        true,
        "pointerdown 不该打开滚动手势窗口：它既不产生滚动量，也不代表用户离开最新"
    );
});

test("压缩分隔线必须带稳定 key", () => {
    const { api } = loadApp();
    const el = api.buildCeoCompressionDividerElement("running", {
        turnId: "t1",
        boundary: 3,
        origin: "row",
    });
    assert.ok(el, "分隔线元素必须建得出来");
    assert.ok(
        String(el.getAttribute("data-ceo-key") || "").trim(),
        "分隔线没有 data-ceo-key：它当视口首元素时 ceoFeedNearScrollTop 直接返回 null，还原退回旧像素"
    );
});

test("实时回合元素必须带稳定 key", () => {
    const { api } = loadApp();
    const turn = api.createPendingCeoTurn("user", { scrollMode: "preserve" });
    assert.ok(turn?.el, "回合元素必须建得出来");
    assert.ok(
        String(turn.el.getAttribute("data-ceo-key") || "").trim(),
        "实时回合没有 data-ceo-key：收尾与整页重建时锚点退化成像素，视口会跳到更早的消息"
    );
});
