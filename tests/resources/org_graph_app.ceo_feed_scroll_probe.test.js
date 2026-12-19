const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 阅读探针、滚动不变量（只读观测层）与两条落位修复的回归。
// 观测层不改任何位置真值；两条修复是：
//   修 1  内容停稳而目标仍够不着时，夹到可达最远落位（原来只停止重试、不写位置）
//   修 2  脱离跟随的整页清空先用占位撑住内容高度，重建途中不再被浏览器夹到接近 0

const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");

class TestNode {
    constructor(key = "", height = 1000) {
        this.dataset = key ? { ceoKey: key } : {};
        this.attributes = {};
        this.className = "";
        this.hidden = false;
        this.tagName = "DIV";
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
let probeHit = null;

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
    probeHit = null;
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
            elementFromPoint: () => probeHit,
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
        + ` ceoFeedTraceEntries, ceoFeedTraceNotes, ceoFeedTraceSample, ceoFeedScrollInvariantReport,`
        + ` holdCeoFeedViewportTarget, applyCeoFeedViewportTarget, resetCeoFeed,`
        + ` releaseCeoFeedResetSpacer, holdCeoFeedResetHeight,`
        + ` restoreCeoFeedScrollSnapshot, S, U };`,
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

function noteKinds(api) {
    return api.ceoFeedTraceNotes().map((note) => note.kind);
}

// ---- 观测层 -----------------------------------------------------------------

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
        { frame: 1, phase: "post", probe: { follow: false, gestureRecent: false, deep: null } },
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

test("帧跨度内落过手势：首尾窗口都已过期也豁免", () => {
    const { api } = loadApp();
    const entries = [
        {
            frame: 1,
            phase: "pre",
            probe: {
                follow: false, gestureRecent: false, gestureAt: 1000,
                anchor: { key: "k:2", offsetInElement: 0, screenTop: -100 },
            },
        },
        {
            frame: 1,
            phase: "settled",
            probe: {
                follow: false, gestureRecent: false, gestureAt: 5000,
                anchor: { key: "k:2", offsetInElement: 0, screenTop: 900 },
            },
        },
    ];
    assert.deepEqual(
        normalize(api.ceoFeedScrollInvariantReport(entries)),
        [],
        "跨度内手势时间戳变了，位置变化就分不清是程序还是操作员"
    );
});

test("帧跨度内没有手势：照常判违规", () => {
    const { api } = loadApp();
    const entries = [
        {
            frame: 1,
            phase: "pre",
            probe: {
                follow: false, gestureRecent: false, gestureAt: 1000,
                anchor: { key: "k:2", offsetInElement: 0, screenTop: -100 },
            },
        },
        {
            frame: 1,
            phase: "settled",
            probe: {
                follow: false, gestureRecent: false, gestureAt: 1000,
                anchor: { key: "k:2", offsetInElement: 0, screenTop: 900 },
            },
        },
    ];
    const report = normalize(api.ceoFeedScrollInvariantReport(entries));
    assert.equal(report.length, 1);
    assert.equal(report[0].kind, "anchor-moved");
});

test("深层探针停在最近的稳定 key 元素上，不走进没有 key 的深层节点", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    const turn = feed.children[1];
    const step = new TestNode("", 400);
    step.dataset.traceKey = "s1";
    const inner = new TestNode("", 100);
    step.appendChild(inner);
    turn.appendChild(step);
    probeHit = inner;

    const probe = normalize(api.ceoFeedReadingProbe());
    assert.equal(probe.deep.key, "s1", "认的是带 traceKey 的那一层");
    assert.equal(probe.deep.hitTag, "div", "命中点仍然记下来，只是不参与判定");
    assert.ok(
        probe.deep.path[probe.deep.path.length - 1].includes("[s1]"),
        "路径止于带 key 的元素：索引兜底只在结构容器上，重建后不会指到另一条内容"
    );
});

test("探针命中的元素往上找不到任何稳定 key：如实缺席", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    const orphan = new TestNode("", 100);
    orphan._parent = feed;
    probeHit = orphan;
    assert.equal(api.ceoFeedReadingProbe().deep, null, "没有 key 就不判，不拿序号当身份");
});

// ---- 修 1：内容停稳后必须落位 -------------------------------------------------

test("目标够不着但内容已停稳：夹到可达最远落位", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.ceoFeedTraceEnable(true);
    // 整页清空把读数夹到 0 之后重建回来，内容高度没丢，目标仍停在清空前的位置。
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600, height: 3000 });
    flushRaf();
    assert.equal(feed.scrollTop, 2500, "内容停稳后按可达最远落位，而不是停在夹取值上");
    assert.ok(noteKinds(api).includes("hold-clamped"), "必须留下 hold-clamped 注记");
});

test("内容真塌陷（丢了几千像素）不得把夹取值落成新基准", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.ceoFeedTraceEnable(true);
    feed._scrollTop = 0;
    // 捕获时 3000，现在只剩 900：这是真塌陷，等它长回来。
    feed.replaceChildren(new TestNode("k:1", 300), new TestNode("k:2", 300), new TestNode("k:3", 300));
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600, height: 3000 });
    flushRaf();
    assert.equal(feed.scrollTop, 0, "真塌陷不得写位置");
    assert.ok(!noteKinds(api).includes("hold-clamped"), "真塌陷不该夹取");
});

test("目标没带捕获高度时保守不夹取", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.ceoFeedTraceEnable(true);
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600 });
    flushRaf();
    assert.equal(feed.scrollTop, 0, "拿不到捕获高度就无法判内容是否回来，不写");
    assert.ok(!noteKinds(api).includes("hold-clamped"));
});

test("目标够不着且内容还在动：不落位，等它长回来", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.ceoFeedTraceEnable(true);
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600 });
    // 每一轮都把内容改矮一点：高度一直在动，不该被判成「停稳」。
    flushRaf((round) => {
        if (round < 70 && feed.children[0]) feed.children[0]._height = Math.max(50, 1000 - round * 10);
    });
    assert.equal(feed.scrollTop, 0, "内容还在动时不得写位置");
    assert.ok(!noteKinds(api).includes("hold-clamped"), "内容还在动时不该夹取");
});

test("hold 期间读数被别人改走：不得把位置压回去", () => {
    const { api, feed } = loadApp();
    seedReadingPosition(api, feed);
    api.ceoFeedTraceEnable(true);
    feed._scrollTop = 0;
    api.holdCeoFeedViewportTarget({ kind: "anchor", anchor: null, prevTop: 2600 });
    flushRaf((round) => {
        if (round === 1) feed._scrollTop = 420;
    });
    assert.equal(feed.scrollTop, 420, "用户把位置滚走后，hold 必须让路");
    assert.ok(noteKinds(api).includes("hold-aborted-by-drift"));
    assert.ok(!noteKinds(api).includes("hold-clamped"));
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
