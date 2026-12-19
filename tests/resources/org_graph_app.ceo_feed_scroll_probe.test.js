const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 阅读探针与滚动不变量（只读观测层）。
// 这一层不改任何位置真值：它只在观测开启时采样「视口上缘处那个元素是谁、它在视口里
// 哪个屏幕偏移」，并把一帧 mutation 前后的采样比成违规列表。
// 核心断言是第 4 条：同一个「上方内容长高」的突变，anchor:true 守得住阅读位置，
// anchor:false（收尾帧用的设置）守不住——这就是跳位的可执行根因。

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
        + ` mutateCeoFeed, ceoFeedReadingProbe, ceoFeedTraceEnable, ceoFeedTraceClear,`
        + ` ceoFeedTraceEntries, ceoFeedTraceSample, ceoFeedScrollInvariantReport, S, U };`,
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

function normalize(value) {
    return JSON.parse(JSON.stringify(value));
}

test("观测默认关闭：一帧 mutation 不产生任何采样", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.mutateCeoFeed(() => { feed.children[0]._height = 1500; }, { scrollMode: "preserve", anchor: false });
    flushRaf();
    assert.equal(api.ceoFeedTraceEntries().length, 0, "观测没开就不该有记录");
    assert.equal(feed.scrollTop, 1500, "观测层不写位置：像素还原后仍停在原读数");
});

test("探针读出视口上缘的锚点、元素内偏移与屏幕位置", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    const probe = normalize(api.ceoFeedReadingProbe());
    assert.equal(probe.top, 1500);
    assert.equal(probe.follow, false);
    assert.equal(probe.gestureRecent, false);
    assert.equal(probe.anchor.key, "k:2");
    assert.equal(probe.anchor.offsetInElement, 500);
    assert.equal(probe.anchor.screenTop, -500, "k:2 的顶在视口上缘之上 500px");
    assert.equal(probe.deep, null, "桩里没有 elementFromPoint：深层探针如实缺席，不假装命中");
});

test("一帧产生成对的 pre/post，settled 采样取代 post", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.ceoFeedTraceEnable(true);
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve", anchor: true });
    flushRaf();
    api.ceoFeedTraceSample("settled");
    const entries = normalize(api.ceoFeedTraceEntries());
    assert.deepEqual(entries.map((entry) => entry.phase), ["pre", "post", "settled"]);
    assert.equal(new Set(entries.map((entry) => entry.frame)).size, 1, "同一帧的三个采样共用 frame");
    api.ceoFeedTraceClear();
    assert.equal(api.ceoFeedTraceEntries().length, 0);
});

test("同一个上方长高的突变：anchor:true 守住阅读位置，anchor:false 守不住", () => {
    // anchor:true —— 元素锚把视口按 k:2 的屏幕偏移放回去。
    const kept = loadApp();
    seedReadingPosition(kept.api, kept.feed);
    kept.api.ceoFeedTraceEnable(true);
    kept.api.mutateCeoFeed(() => { kept.feed.children[0]._height = 1500; }, { scrollMode: "preserve", anchor: true });
    flushRaf();
    kept.api.ceoFeedTraceSample("settled");
    assert.deepEqual(
        normalize(kept.api.ceoFeedScrollInvariantReport()),
        [],
        "带元素锚时，上方长高不得移动用户正在看的 k:2"
    );
    assert.equal(kept.feed.scrollTop, 2000, "视口按锚点下移了一个增长量");

    // anchor:false —— 收尾帧（finalizeCeoTurn / freezeScroll）用的就是这一档。
    const lost = loadApp();
    seedReadingPosition(lost.api, lost.feed);
    lost.api.ceoFeedTraceEnable(true);
    lost.api.mutateCeoFeed(() => { lost.feed.children[0]._height = 1500; }, { scrollMode: "preserve", anchor: false });
    flushRaf();
    lost.api.ceoFeedTraceSample("settled");
    const report = normalize(lost.api.ceoFeedScrollInvariantReport());
    assert.equal(report.length, 1, "按像素还原必须被判成一次违规");
    assert.equal(report[0].kind, "anchor-moved");
    assert.equal(report[0].key, "k:2");
    assert.equal(report[0].moved, 500, "k:2 被顶下去 500px：视口落在比原来早 500px 的内容上");
    assert.equal(lost.feed.scrollTop, 1500, "scrollTop 一像素没动，动的是内容");
});

test("跟随态没贴底判 follow-unpinned", () => {
    const { api } = loadApp();
    const entries = [
        { frame: 1, phase: "pre", probe: { follow: true, gestureRecent: false, top: 2500, maxTop: 2500 } },
        { frame: 1, phase: "post", probe: { follow: true, gestureRecent: false, top: 1500, maxTop: 2500 } },
    ];
    const report = normalize(api.ceoFeedScrollInvariantReport(entries));
    assert.equal(report.length, 1);
    assert.equal(report[0].kind, "follow-unpinned");
    assert.equal(report[0].gap, 1000);
});

test("视口上缘换成了另一个元素判 anchor-lost", () => {
    const { api } = loadApp();
    const entries = [
        {
            frame: 1,
            phase: "pre",
            probe: { follow: false, gestureRecent: false, anchor: { key: "k:2", offsetInElement: 500, screenTop: -500 } },
        },
        {
            frame: 1,
            phase: "post",
            probe: { follow: false, gestureRecent: false, anchor: { key: "k:1", offsetInElement: 900, screenTop: -900 } },
        },
    ];
    const report = normalize(api.ceoFeedScrollInvariantReport(entries));
    assert.equal(report.length, 1);
    assert.equal(report[0].kind, "anchor-lost");
    assert.equal(report[0].key, "k:2");
});

test("深层探针的路径找不回来判 probe-lost", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    const entries = [
        {
            frame: 1,
            phase: "pre",
            probe: { follow: false, gestureRecent: false, deep: { path: ["div[turn:t1]", "div:k:9"], screenTop: -12 } },
        },
        {
            frame: 1,
            phase: "post",
            probe: { follow: false, gestureRecent: false, deep: null },
        },
    ];
    const report = normalize(api.ceoFeedScrollInvariantReport(entries));
    assert.equal(report.length, 1);
    assert.equal(report[0].kind, "probe-lost");
});

test("用户手势窗口内的帧不判违规", () => {
    const { api } = loadApp();
    const entries = [
        {
            frame: 1,
            phase: "pre",
            probe: { follow: false, gestureRecent: true, anchor: { key: "k:2", offsetInElement: 0, screenTop: -100 } },
        },
        {
            frame: 1,
            phase: "post",
            probe: { follow: false, gestureRecent: true, anchor: { key: "k:2", offsetInElement: 0, screenTop: 900 } },
        },
    ];
    assert.deepEqual(normalize(api.ceoFeedScrollInvariantReport(entries)), []);
});
