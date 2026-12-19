const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 会话流落位的三条回归：
//   1) 目标够不着而内容已停稳 → 夹到可达最远落位；真塌陷与内容还在动时不写。
//   2) 脱离跟随的整页清空先用占位撑住内容高度，重建途中不再被浏览器夹到接近 0。
//   3) mutator 期间主线程被占，操作员不可能滚动：这段里的读数下降不得摘掉跟随。
// 桩模拟浏览器语义：内容撑不住时读到的 scrollTop 就是被夹过的值。

const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");

class TestNode {
    constructor(key = "", height = 1000) {
        this.tagName = "DIV";
        this.dataset = key ? { ceoKey: key } : {};
        this.attributes = {};
        this.className = "";
        this.hidden = false;
        this.style = {};
        this.children = [];
        this._height = height;
        this._parent = null;
        this.classList = { add() {}, remove() {}, contains() { return false; }, toggle() {} };
    }
    get parentNode() { return this._parent; }
    get parentElement() { return this._parent; }
    appendChild(child) {
        child._parent = this;
        this.children.push(child);
        return child;
    }
    contains(node) {
        let current = node;
        while (current) {
            if (current === this) return true;
            current = current.parentElement;
        }
        return false;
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
    remove() {
        const parent = this._parent;
        if (!parent || !parent.children) return;
        const index = parent.children.indexOf(this);
        if (index >= 0) parent.children.splice(index, 1);
        this._parent = null;
    }
    getBoundingClientRect() {
        if (this._height === 0) return { top: 0, height: 0 };
        const feed = this._parent;
        if (!feed || typeof feed.contentTopOf !== "function") return { top: 0, height: this._height };
        return { top: feed.contentTopOf(this) - Number(feed.scrollTop || 0), height: this._height };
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
        return { top: 0, left: 0, width: 800, height: this.clientHeight };
    }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    replaceChildren(...nodes) {
        this.children.forEach((child) => { child._parent = null; });
        this.children = [];
        nodes.forEach((node) => this.appendChild(node));
        this._scrollTop = this.scrollTop;
    }
}

let rafQueue = [];

// eachRound 在每一轮 rAF 之前跑一次，用来模拟「内容还在动」「用户把位置滚走」。
function flushRaf(eachRound = null) {
    for (let round = 0; round < 200 && rafQueue.length; round += 1) {
        if (typeof eachRound === "function") eachRound(round);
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
        + ` mutateCeoFeed, holdCeoFeedViewportTarget, applyCeoFeedViewportTarget, resetCeoFeed,`
        + ` releaseCeoFeedResetSpacer, holdCeoFeedResetHeight, restoreCeoFeedScrollSnapshot, S, U };`,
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

// 读历史位置：视口上缘落在 k:2 内部 500px 处，脱离跟随、没有程序基线、没有手势。
function seedReadingPosition(api, feed) {
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed._scrollTop = 1500;
    assert.equal(feed.scrollTop, 1500);
}

// ---- 落位语义：元素锚 vs 像素 -------------------------------------------------

test("同一突变：元素锚把视口按锚点带走，像素还原原地不动", () => {
    const kept = loadApp();
    seedReadingPosition(kept.api, kept.feed);
    kept.api.mutateCeoFeed(() => { kept.feed.children[0]._height = 1500; }, { scrollMode: "preserve", anchor: true });
    flushRaf();
    assert.equal(kept.feed.scrollTop, 2000, "带元素锚：视口下移一个增长量，k:2 的屏幕偏移不变");

    const pixel = loadApp();
    seedReadingPosition(pixel.api, pixel.feed);
    pixel.api.mutateCeoFeed(() => { pixel.feed.children[0]._height = 1500; }, { scrollMode: "preserve", anchor: false });
    flushRaf();
    assert.equal(pixel.feed.scrollTop, 1500, "按像素还原：scrollTop 一像素没动，动的是内容");
});

// ---- 修 1：内容停稳后必须落位 -------------------------------------------------

test("目标够不着但内容已停稳：夹到可达最远落位", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    // 整页清空把读数夹到 0 之后重建回来，内容高度没丢，目标仍停在清空前的位置。
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600, height: 3000 });
    flushRaf();
    assert.equal(feed.scrollTop, 2500, "内容停稳后按可达最远落位，而不是停在夹取值上");
});

test("内容真塌陷（丢了几千像素）不得把夹取值落成新基准", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    feed._scrollTop = 0;
    // 捕获时 3000，现在只剩 900：这是真塌陷，等它长回来。
    feed.replaceChildren(new TestNode("k:1", 300), new TestNode("k:2", 300), new TestNode("k:3", 300));
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600, height: 3000 });
    flushRaf();
    assert.equal(feed.scrollTop, 0, "真塌陷不得写位置");
});

test("目标没带捕获高度时保守不夹取", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600 });
    flushRaf();
    assert.equal(feed.scrollTop, 0, "拿不到捕获高度就无法判内容是否回来，不写");
});

test("目标够不着且内容还在动：不落位，等它长回来", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600, height: 3000 });
    // 每一轮都把内容改矮一点：高度一直在动，不该被判成「停稳」。
    flushRaf((round) => {
        if (round < 70 && feed.children[0]) feed.children[0]._height = Math.max(50, 1000 - round * 10);
    });
    assert.equal(feed.scrollTop, 0, "内容还在动时不得写位置");
});

test("hold 期间读数被别人改走：不得把位置压回去", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600, height: 3000 });
    flushRaf((round) => {
        if (round === 1) feed._scrollTop = 420;
    });
    assert.equal(feed.scrollTop, 420, "用户把位置滚走后，hold 必须让路");
});

// ---- 修 3：mutator 期间的夹取不得摘掉跟随 -------------------------------------

test("mutator 内部塌陷再长回来：不得被判成用户上翻", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoFeedFollowLatest = true;
    seedFeed(feed);
    api.applyCeoFeedViewportTarget({ kind: "bottom" });
    assert.equal(feed.scrollTop, 2500, "先钉底并留下程序基线");

    // mutator 里内容塌一下再原样长回来：浏览器把读数夹小，mutator 结束时高度已恢复。
    api.mutateCeoFeed(() => {
        feed.replaceChildren();
        feed.replaceChildren(new TestNode("k:1", 1000), new TestNode("k:2", 1000), new TestNode("k:3", 1000));
    }, { scrollMode: "preserve" });
    flushRaf();

    assert.equal(api.S.ceoFeedFollowLatest, true, "mutator 期间的夹取不是用户上翻");
    assert.equal(feed.scrollTop, 2500, "跟随态重新钉底");
});

test("两帧之间被拖走的读数仍然摘掉跟随", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoFeedFollowLatest = true;
    seedFeed(feed);
    api.applyCeoFeedViewportTarget({ kind: "bottom" });
    assert.equal(feed.scrollTop, 2500);

    // 操作员在两帧之间把位置拖走：这不是 mutator 内部的变化，读数车道照旧生效。
    feed._scrollTop = 2000;
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });
    flushRaf();

    assert.equal(api.S.ceoFeedFollowLatest, false, "mutator 之外的拖动必须摘掉跟随");
});

// ---- 修 2：整页清空用占位撑住内容高度 -----------------------------------------

test("脱离跟随的整页清空先撑住内容高度，还原前撤掉占位", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    const before = feed.scrollHeight;
    api.resetCeoFeed();
    assert.equal(feed.children.length, 1, "清空后只剩一个占位");
    const spacer = feed.children[0];
    assert.equal(spacer.getAttribute("data-ceo-reset-spacer"), "1");
    assert.equal(spacer.style.height, `${before}px`, "占位撑住清空前的内容高度");
    api.restoreCeoFeedScrollSnapshot(null);
    assert.equal(feed.children.length, 0, "还原入口必须撤掉占位");
});

test("跟随态的整页清空不需要占位", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoFeedFollowLatest = true;
    seedFeed(feed);
    api.resetCeoFeed();
    assert.equal(feed.children.length, 0, "跟随态直接清空：钉底不需要保高度");
});

test("重复清空不会叠占位", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.resetCeoFeed();
    api.resetCeoFeed();
    const spacers = feed.children.filter((child) => child.getAttribute("data-ceo-reset-spacer") === "1");
    assert.ok(spacers.length <= 1, "旧占位必须先撤，不能叠第二块");
});
