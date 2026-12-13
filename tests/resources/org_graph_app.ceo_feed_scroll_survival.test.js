const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 会话流「重建不重置阅读位置」的契约：
// 1) 重建中途内容塌陷时不许把 scrollTop 写成被夹小的值，高度回涨后要回到原位；
// 2) 渲染中途抛错也必须走还原（try/finally），否则 feed 停在顶部。
// 桩在这里**模拟浏览器的夹取语义**：内容高度撑不住时读到的 scrollTop 就是被夹过的值，
// 且 replaceChildren 会把夹取结果落盘——这正是线上丢位置的那一下。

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
    getBoundingClientRect() {
        // 0 高等价于 display:none / hidden 的元素：rect 全 0，不能当锚点。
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
    appendChild(child) {
        child._parent = this;
        this.children.push(child);
        return child;
    }
    replaceChildren(...nodes) {
        this.children.forEach((child) => { child._parent = null; });
        this.children = [];
        nodes.forEach((node) => this.appendChild(node));
        // 浏览器在布局时把 scrollTop 夹到新的 maxTop；这一步必须落盘。
        this._scrollTop = this.scrollTop;
    }
    querySelector() { return null; }
    querySelectorAll() { return []; }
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
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { mutateCeoFeed, captureCeoFeedScrollSnapshot, captureCeoFeedViewState, applyCeoFeedViewportTarget, handleCeoFeedUserGesture, S, U };`,
        context
    );
    const api = context.__testExports;
    api.U.ceoFeed = feed;
    api.U.ceoScrollToLatestBtn = { hidden: true, classList: { toggle() {} } };
    // 静默分组会改高度，但它依赖深 DOM；这里只验滚动契约。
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

function rebuiltNodes() {
    return [new TestNode("k:1", 1000), new TestNode("k:2", 1000), new TestNode("k:3", 1000)];
}

test("重建把内容清空时不得写 0：挂起到内容回涨后回到原位", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;

    api.mutateCeoFeed(() => {
        // resetCeoFeed() 等价动作：内容高度归零，浏览器把 scrollTop 夹到 0。
        // 还原这一刻内容还没回来（异步 hydrate / 分片渲染的中间态）。
        feed.replaceChildren();
    }, { scrollMode: "preserve" });

    feed.replaceChildren(...rebuiltNodes());
    flushRaf();

    assert.equal(feed.scrollTop, 1200, "内容回涨后应回到原来的锚点位置，而不是停在顶部");
});

test("渲染中途抛错也要还原位置", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;

    assert.throws(() => {
        api.mutateCeoFeed(() => {
            feed.replaceChildren();
            feed.replaceChildren(...rebuiltNodes());
            throw new Error("render boom");
        }, { scrollMode: "preserve" });
    }, /render boom/);

    flushRaf();

    assert.equal(feed.scrollTop, 1200, "异常路径同样不能把位置丢在顶部");
});

test("落位超时只停止重试，不把位置改写成当前最远", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;

    api.mutateCeoFeed(() => {
        feed.replaceChildren();
    }, { scrollMode: "preserve" });
    // 内容只回来一小截：原目标（锚点 500）依旧不可达，hold 会跑满超时窗口。
    feed.replaceChildren(
        new TestNode("k:1", 300),
        new TestNode("k:2", 300),
        new TestNode("k:3", 300)
    );
    flushRaf();

    // 旧实现到点会写 maxTop（400），那个值会被下一次 capture 当成基准把丢失固化。
    assert.equal(feed.scrollTop, 0, "超时不得主动写当前位置，错位值不能落盘");
});

test("上一次落位仍挂着时，capture 沿用它的锚点而不是被夹过的读数", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;

    // 第一次重建：内容塌到 0，浏览器把位置夹成 0，目标 1200 挂起。
    api.mutateCeoFeed(() => {
        feed.replaceChildren();
    }, { scrollMode: "preserve" });
    assert.equal(feed.scrollTop, 0);

    // 第二次重建前 DOM 还是空的：若按当下读数保存，基准就变成 0。
    api.mutateCeoFeed(() => {
        feed.replaceChildren(...rebuiltNodes());
    }, { scrollMode: "preserve" });
    flushRaf();

    assert.equal(feed.scrollTop, 1200, "应沿用挂起锚点回到原位，而不是按夹取后的 0 落位");
});

test("没有手势却被改小的位置不采信：仍按确认过的位置重建", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;
    // 一次普通重建把 1200 记成确认位置。
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });
    flushRaf();
    assert.equal(feed.scrollTop, 1200);

    // 环境把位置改小（浏览器夹取 / 别处误写），用户并没有滚动。
    feed.scrollTop = 0;
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });
    flushRaf();

    assert.equal(feed.scrollTop, 1200, "无手势的改小不能成为新基准");
});

test("用户手势刚发生后位置被改小：按用户的新位置走，不拉回旧处", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });
    flushRaf();

    // 用户上翻到 200。
    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -120, target: feed });
    feed.scrollTop = 200;
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });
    flushRaf();

    assert.equal(feed.scrollTop, 200, "手势窗口内以用户滚到的位置为准");
});

test("锚点元素被隐藏时不用它算偏移：回退到像素位置", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;
    // k:2 在重建后收起/隐藏：rect 全 0，按它算出的偏移会偏小且「可达」。
    const k2 = feed.children.find((child) => child.dataset.ceoKey === "k:2");
    k2._height = 0;

    const applied = api.applyCeoFeedViewportTarget({
        kind: "anchor",
        anchor: { key: "k:2", offsetInElement: 200 },
        prevTop: 1200,
    });

    assert.equal(applied, true);
    assert.equal(feed.scrollTop, 1200, "隐藏锚点不能把位置算偏");
});

test("无稳定 key 的节点被跳过：锚到其后第一个带 key 的元素并保留负偏移", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    // 中间是压缩线这类没有 data-ceo-key 的节点。
    feed.replaceChildren(
        new TestNode("k:1", 1000),
        new TestNode("", 800),
        new TestNode("k:3", 1000)
    );
    feed.scrollTop = 1500;   // 停在压缩线上（1000~1800）

    const snapshot = api.captureCeoFeedScrollSnapshot();

    // 无 key 节点本身不当锚点（索引兜底在结构变化后会指到别的元素），但也不能退回像素：
    // 像素在内容高度一变就指向另一条消息。锚点落在其后第一个带 key 的元素上，偏移为负。
    assert.equal(snapshot.anchor?.key, "k:3");
    assert.equal(snapshot.anchor?.offsetInElement, -300);
    assert.equal(snapshot.prevTop, 1500);
});

test("收尾冻结模式只按像素保持：不产出元素锚", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;

    const snapshot = api.captureCeoFeedScrollSnapshot({ anchor: false });

    assert.equal(snapshot.anchor, null, "冻结模式不能拿锚点重排视口");
    assert.equal(snapshot.prevTop, 1200);
    assert.equal(snapshot.atBottom, false);
});


test("整页重建的视图态不采信被夹小的读数：锚点仍落在原消息", () => {
    const { api, feed } = loadApp();
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoFeedFollowLatest = false;
    seedFeed(feed);
    feed.scrollTop = 1200;
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" });
    flushRaf();
    assert.equal(feed.scrollTop, 1200);

    // 环境把位置夹小（没有手势）。旧实现会把这个小值当成 prevTop，锚点落到第一条消息，
    // 收尾整页重建再补页精校过去 —— 用户看到的就是「跳到非常前面」。
    // 夹取只会发生在内容变矮时（重建清空内容、maxTop 变小），所以这里连内容一起缩：
    // 高度不变却把读数写小，在浏览器里只能是用户自己滚上去了。
    feed.replaceChildren(new TestNode("k:1", 200));
    feed.scrollTop = 0;
    const viewState = api.captureCeoFeedViewState("s1");

    assert.equal(viewState.prevTop, 1200, "应沿用确认过的位置");
    assert.equal(viewState.anchor?.key, "k:2", "锚点仍落在原消息，而不是被夹后的第一条");
});

test("跟随底部或收尾冻结时不为锚点补历史页", () => {
    const app = APP_CODE;
    const start = app.indexOf("阅读位置锚点在首屏窗口之外");
    assert.ok(start >= 0, "补页注释必须存在");
    const block = app.slice(start, start + 500);
    assert.match(block, /!freezeScroll/, "收尾冻结时不补页");
    assert.match(block, /atBottom !== true/, "跟随底部时不补页");
});
