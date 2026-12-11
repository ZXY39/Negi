const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 直播回合视图状态保持:renderCeoTurnsIntoTurn 整段重建前后的展开态捕获/还原,
// 以及 mutateCeoFeed preserve 模式的锚定滚动/贴底跟随契约。
// 覆盖:阶段 details 开合、轮次工具条选中、Interaction Flow 用户折叠、跨轮换轨不串态、
// 上滚锚定(上方内容增高/缩短不跳变)、贴底自动跟随、「回到最新」按钮的呼吸门控与动画载体。

const TASK_VIEW_PATH = "g3ku/web/frontend/org_graph_task_view.js";
const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const CSS_PATH = "g3ku/web/frontend/org_graph.css";
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
const APP_CODE = readFrontendSources(["app"]).join("\n");
const APP_CSS = fs.readFileSync(CSS_PATH, "utf8");

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.tagName = "DIV";
        this.hidden = false;
        this.open = false;
        this.textContent = "";
        this.className = "";
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this._innerHTML = "";
        this._selectors = {};
        this._selectorLists = {};
        this._children = [];
        this._contentTop = 0;
        this._height = 10;
        this._feed = null;
        this.classList = {
            add: () => {},
            remove: () => {},
            contains: () => false,
            toggle: () => {},
        };
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === "data-ceo-key") this.dataset.ceoKey = String(value);
        if (name === "data-trace-key") this.dataset.traceKey = String(value);
        if (name === "data-round-key") this.dataset.roundKey = String(value);
        if (name === "data-active-tool-key") this.dataset.activeToolKey = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector(selector) {
        return this._selectors[selector] || null;
    }

    querySelectorAll(selector) {
        return this._selectorLists[selector] || [];
    }

    getBoundingClientRect() {
        // 与真实 DOM 一致:rect.top 是视口相对坐标(内容顶 - 所属 feed 当前滚动量)。
        const feedScrollTop = this._feed && Number(this._feed.scrollTop || 0);
        return { top: this._contentTop - feedScrollTop, height: this._height };
    }

    addEventListener() {}

    appendChild(child) {
        this._children.push(child);
        return child;
    }

    remove() {
        this._children = [];
    }

    get children() {
        return this._children;
    }

    get innerHTML() {
        return this._innerHTML;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    replaceChildren(...nodes) {
        this.innerHTML = "";
        this._children.length = 0;
        for (const node of nodes) this.appendChild(node);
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
        // 真实浏览器里内层滚动容器靠计算样式判 overflow；桩按元素的 __overflowY 给值，
        // 没设值时返回空串（等同旧判据：只能看 scrollHeight/clientHeight）。
        getComputedStyle: (node) => ({ overflowY: String(node?.__overflowY || "") }),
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
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { renderCeoTurnsIntoTurn, recordFlowExpansion, recordStepExpansion, recordToolExpansion, mutateCeoFeed, scrollCeoFeedToBottom, updateCeoScrollToLatestButton, syncCeoFeedTurnActiveClass, setCeoFeedFollowLatest, handleCeoFeedUserGesture, handleCeoFeedScrollEvent, markCeoFeedProgrammaticScroll, S, U };`,
        context
    );
    return context.__testExports;
}

// 真实 DOM 里 innerHTML 重建会把旧节点全部换成新节点;stub 里用 setter 钩子模拟:
// 每次赋值都按渲染产物中的 data-trace-key / data-round-key 重新生成默认态桩节点。
function makeRebuildingListEl() {
    const listEl = new StubHTMLElement();
    Object.defineProperty(listEl, "innerHTML", {
        configurable: true,
        get() {
            return this._innerHTML;
        },
        set(value) {
            this._innerHTML = String(value);
            const html = String(value);
            const traceKeys = [...html.matchAll(/data-trace-key="([^"]*)"/g)].map((match) => match[1]);
            const steps = traceKeys.map((key) => {
                const step = new StubHTMLElement();
                step.dataset.traceKey = key;
                step.open = false;
                return step;
            });
            this._selectorLists[".task-trace-step"] = steps;
            const roundKeys = [...html.matchAll(/data-round-key="([^"]*)"/g)].map((match) => match[1]);
            // 账本 chip：意图层按 tool_call_id 找它，所以桩也要把这两个属性带上。
            const chipTags = [...html.matchAll(/<button[^>]*class="[^"]*task-trace-round-chip[^"]*"[^>]*>/g)]
                .map((match) => match[0]);
            const chips = chipTags.map((tag) => {
                const chip = new StubHTMLElement();
                const key = /data-tool-key="([^"]*)"/.exec(tag);
                const callId = /data-tool-call-id="([^"]*)"/.exec(tag);
                chip.dataset.toolKey = key ? key[1] : "";
                chip.dataset.toolCallId = callId ? callId[1] : "";
                return chip;
            });
            this._selectorLists[".task-trace-round-tools"] = roundKeys.map((roundKey) => {
                const host = new StubHTMLElement();
                host.dataset.roundKey = roundKey;
                host.dataset.activeToolKey = "";
                host.closest = () => null;
                host._selectorLists[".task-trace-round-chip"] = chips;
                return host;
            });
        },
    });
    return listEl;
}

function makeTurn({ flowOpen = false } = {}) {
    return {
        turnId: "turn-live-a",
        textEl: new StubHTMLElement(),
        flowEl: { hidden: true, open: flowOpen },
        metaEl: { textContent: "" },
        listEl: makeRebuildingListEl(),
        footerEl: { hidden: true },
        toggleEl: { textContent: "", setAttribute() {} },
        el: new StubHTMLElement(),
    };
}

function turnFixture(seq, { withTools = false } = {}) {
    return {
        seq,
        turn_id: `turn-${seq}`,
        text: withTools ? `goal ${seq}` : `旁白 ${seq}`,
        created_at: "",
        status: "completed",
        tools: withTools
            ? [{ tool_call_id: "call-1", tool_name: "filesystem", status: "success", output_text: "ok" }]
            : [],
    };
}

function parallelPurposeExecTools() {
    return ["检查服务状态", "读取本地端口"].map((purpose, index) => ({
        tool_call_id: `call-exec-${index + 1}`,
        tool_name: "exec",
        status: "success",
        arguments_text: JSON.stringify({ command: `echo ${index + 1}`, purpose }),
        output_text: "ok",
    }));
}

test("同一回合并行 purpose exec 保持一条横向工具条", () => {
    const { renderCeoTurnsIntoTurn } = loadApp();
    const turn = makeTurn();

    renderCeoTurnsIntoTurn(turn, [{ ...turnFixture(1), tools: parallelPurposeExecTools() }]);

    const html = turn.listEl.innerHTML;
    assert.equal((html.match(/class="task-trace-round-strip"/g) || []).length, 1);
    assert.equal((html.match(/task-trace-round-group/g) || []).length, 1);
    assert.equal((html.match(/task-trace-round-chip [^"]*has-purpose/g) || []).length, 2);
    assert.match(html, /data-tool-call-id="call-exec-1"/);
    assert.match(html, /data-tool-call-id="call-exec-2"/);

    // 条带规则与在飞条带共用一条选择器列表（两处必须逐项同值），所以按合并写法取。
    const strip = /\.task-trace-round-strip,\s*\n\.task-trace-live-strip\s*\{([^}]+)\}/.exec(APP_CSS);
    assert.ok(strip, "round strip rule not found");
    assert.match(strip[1], /flex-wrap:\s*nowrap;/);
    assert.match(strip[1], /overflow-x:\s*auto;/);
    const wrappingPurposeStrip = /\.task-trace-round-strip:has\(\.task-trace-round-chip\.has-purpose\)\s*\{([^}]+)\}/.exec(APP_CSS);
    assert.equal(Boolean(wrappingPurposeStrip), false, "purpose exec must not switch the shared strip to wrapping");
    const purposeChip = /\.task-trace-round-chip\.has-purpose\s*\{([^}]+)\}/.exec(APP_CSS);
    assert.ok(purposeChip, "purpose chip rule not found");
    assert.match(purposeChip[1], /flex:\s*0 0 auto;/);
    assert.match(purposeChip[1], /width:\s*max-content;/);
    assert.match(purposeChip[1], /max-width:\s*none;/);
    assert.doesNotMatch(purposeChip[1], /flex:\s*1 1 100%;/);

    const purposeTitle = /\.task-trace-round-chip\.has-purpose \.task-trace-round-chip-title\s*\{([^}]+)\}/.exec(APP_CSS);
    assert.ok(purposeTitle, "purpose title rule not found");
    assert.match(purposeTitle[1], /white-space:\s*nowrap;/);
});

test("直播重建保留用户展开的分组与折叠的 Interaction Flow", () => {
    const { renderCeoTurnsIntoTurn, recordFlowExpansion, recordStepExpansion, recordToolExpansion, S } = loadApp();
    S.activeSessionId = "s1";
    const turn = makeTurn();

    renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true })]);
    // 首渲染默认:执行流程总框折叠、组全部折叠。
    assert.equal(turn.flowEl.open, false);
    const firstSteps = turn.listEl.querySelectorAll(".task-trace-step");
    assert.equal(firstSteps.length, 1);
    assert.equal(firstSteps[0].open, false);

    // 用户操作:展开第一组、选中组里的某个工具、折叠 Flow 容器。
    recordStepExpansion(turn, "turn:1", true);
    recordToolExpansion(turn, "call-1", true);
    recordFlowExpansion(turn, false);

    // 新回合增量到达 → 整段重建。
    renderCeoTurnsIntoTurn(turn, [turnFixture(1, { withTools: true }), turnFixture(2)]);

    const steps = turn.listEl.querySelectorAll(".task-trace-step");
    assert.equal(steps.length, 2);
    const group1 = steps.find((step) => step.dataset.traceKey === "turn:1");
    const group2 = steps.find((step) => step.dataset.traceKey === "turn:2");
    assert.equal(group1.open, true, "用户展开的分组在重建后必须保持展开");
    assert.equal(group2.open, false, "新分组保持默认折叠");
    const hosts = turn.listEl.querySelectorAll(".task-trace-round-tools");
    assert.equal(hosts[0].dataset.activeToolKey, "turn:1:tool:call-1", "组内工具选中必须按调用 id 还原");
    assert.equal(turn.flowEl.open, false, "用户折叠的 Flow 容器不能被重建强制展开");
});

test("换轮(turnId 变更)不沿用上一轮的展开意图", () => {
    const { renderCeoTurnsIntoTurn, recordStepExpansion, S } = loadApp();
    S.activeSessionId = "s1";
    const turn = makeTurn();

    renderCeoTurnsIntoTurn(turn, [turnFixture(1)]);
    recordStepExpansion(turn, "turn:1", true);

    // 意图按 turnId 隔离：换轮后组 key 会重复，但不得沿用上一轮的表态。
    turn.turnId = "turn-live-b";
    turn.flowEl.open = false;
    renderCeoTurnsIntoTurn(turn, [turnFixture(1)]);

    assert.equal(turn.listEl.querySelectorAll(".task-trace-step")[0].open, false);
    assert.equal(turn.flowEl.open, false);
});

function makeFeed({ children = [], scrollTop = 0, scrollHeight = 0, clientHeight = 0 } = {}) {
    const feed = new StubHTMLElement();
    feed._children = children;
    children.forEach((child) => {
        child._feed = feed;
    });
    feed.scrollTop = scrollTop;
    feed.scrollHeight = scrollHeight;
    feed.clientHeight = clientHeight;
    return feed;
}

function makeFeedChild({ key = "", contentTop = 0, height = 10 } = {}) {
    const child = new StubHTMLElement();
    if (key) child.dataset.ceoKey = key;
    child._contentTop = contentTop;
    child._height = height;
    return child;
}

// 「回到最新」的呼吸和 feed 的回合进行中态都挂在类名上,被测元素需要一个能记事的 classList。
function withClassRecorder(el = {}) {
    const classes = new Set();
    el.classes = classes;
    el.classList = {
        toggle: (name, on) => {
            if (on) classes.add(name);
            else classes.delete(name);
            return classes.has(name);
        },
        contains: (name) => classes.has(name),
    };
    return el;
}

function setupScrollApi(feed) {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    api.U.ceoFeed = feed;
    api.U.ceoScrollToLatestBtn = { hidden: true };
    return api;
}

test("preserve 模式:上方内容增高时按锚点元素补偿,不再像素漂移", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 500 });
    const childB = makeFeedChild({ key: "m:2", contentTop: 500, height: 500 });
    const feed = makeFeed({ children: [childA, childB], scrollTop: 700, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false; // 新契约:上滚是意图位,不靠瞬时几何

    api.mutateCeoFeed(() => {
        // 视口上方的消息 A 增高 300(工具输出撑开),B 被推下去。
        childA._height = 800;
        childB._contentTop = 800;
        feed.scrollHeight = 1300;
    }, { scrollMode: "preserve" });

    // 锚点 = B 内容顶(500)+ 元素内偏移(200);增高后 B 顶到 800,应还原为 800+200=1000,
    // 旧像素 clamp 会停在 700(视口内容凭空漂移 300px)。
    assert.equal(feed.scrollTop, 1000);
});

test("preserve 模式:上方内容缩短(折叠)时锚点跟随,不被 clamp 甩到 maxTop", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 500 });
    const childB = makeFeedChild({ key: "m:2", contentTop: 500, height: 500 });
    const feed = makeFeed({ children: [childA, childB], scrollTop: 700, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false; // 新契约:上滚是意图位,不靠瞬时几何

    api.mutateCeoFeed(() => {
        childA._height = 100;
        childB._contentTop = 100;
        feed.scrollHeight = 600;
    }, { scrollMode: "preserve" });

    // 锚定 B 内同一位置:100+200=300;旧像素 clamp 会算出 min(700, 400)=400 产生跳变。
    assert.equal(feed.scrollTop, 300);
});

test("preserve 模式:贴底时直播内容增长自动跟随到底部", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });

    assert.equal(feed.scrollTop, 1200, "贴底用户应跟随最新内容(stick-to-bottom)");
    assert.equal(api.U.ceoScrollToLatestBtn.hidden, true);
});

test("preserve 模式:上滚用户不被贴底跟随打扰,回到底部提示按钮出现", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 100, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false; // 新契约:上滚是意图位,不靠瞬时几何

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });

    assert.equal(feed.scrollTop, 100, "上滚用户视口必须原地保持");
    assert.equal(api.U.ceoScrollToLatestBtn.hidden, false, "离开底部后应显示回到底部按钮");
});

test("意图脱离竞态:几何近底但用户已上滚,直播突变不得钉底", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    // scrollTop=750 距底部仅 12px<64 阈值——旧几何判定会误判"在底部"并钉回。
    const feed = makeFeed({ children: [childA], scrollTop: 750, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });

    assert.notEqual(feed.scrollTop, 1200, "跟随与否只看意图位,不再被瞬时几何骗走");
    assert.equal(feed.scrollTop, 750, "锚点(m:1 内偏移 750)保持原位");
});

test("跟随意图保持时:内容增长自动钉到最新底部", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 300, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    // S.ceoFeedFollowLatest 默认 true：上一次突变刚把新内容撑出视口，几何暂时远离底部。

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });

    assert.equal(feed.scrollTop, 1200);
});

test("脱离时按钮常显；scrollCeoFeedToBottom 恢复跟随并收起按钮", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 100, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;
    api.updateCeoScrollToLatestButton();
    assert.equal(api.U.ceoScrollToLatestBtn.hidden, false, "看不到最新输出时按钮必须可见(呼吸样式挂在可见态上)");

    api.scrollCeoFeedToBottom();
    assert.equal(api.S.ceoFeedFollowLatest, true);
    assert.equal(feed.scrollTop, 1000);
    assert.equal(api.U.ceoScrollToLatestBtn.hidden, true);
});

test("呼吸只在回合进行中:收尾后按钮常显但不再闪烁", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 100, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    const btn = withClassRecorder({ hidden: true });
    api.U.ceoScrollToLatestBtn = btn;
    api.S.ceoFeedFollowLatest = false;

    api.S.ceoTurnActive = true;
    api.updateCeoScrollToLatestButton();
    assert.equal(btn.hidden, false);
    assert.ok(btn.classes.has("is-breathing"), "回合进行中且看不到最新输出:按钮呼吸");

    // 回合收尾不回收可见性(操作者仍没在看最新输出),只停呼吸。
    api.S.ceoTurnActive = false;
    api.updateCeoScrollToLatestButton();
    assert.equal(btn.hidden, false, "会话收尾后按钮仍要常显");
    assert.ok(!btn.classes.has("is-breathing"), "会话已收尾:没有新内容要追,不该继续闪");
});

test("回合状态翻转经 syncCeoFeedTurnActiveClass 落到按钮,不依赖滚动事件", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 100, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    withClassRecorder(feed);
    const btn = withClassRecorder({ hidden: true });
    api.U.ceoScrollToLatestBtn = btn;
    api.S.ceoFeedFollowLatest = false;
    api.updateCeoScrollToLatestButton();

    api.S.ceoTurnActive = true;
    api.syncCeoFeedTurnActiveClass();
    assert.ok(btn.classes.has("is-breathing"));
    assert.ok(feed.classes.has("ceo-turn-active"), "同一状态位也要继续驱动 feed 的回合进行中类");

    api.S.ceoTurnActive = false;
    api.syncCeoFeedTurnActiveClass();
    assert.ok(!btn.classes.has("is-breathing"), "收尾必须即时停呼吸");
    assert.ok(!feed.classes.has("ceo-turn-active"));
});

test("呼吸画在伪元素的 opacity 上:不插值 box-shadow spread,按钮不带 backdrop-filter", () => {
    const breathe = APP_CSS.match(/@keyframes ceo-scroll-latest-breathe\s*\{[\s\S]*?\n\}/);
    assert.ok(breathe, "呼吸 keyframes 必须存在");
    assert.ok(!/box-shadow/.test(breathe[0]), "呼吸只能动 opacity:插值 spread 会让光晕随周期涨到周围内容上");
    assert.match(breathe[0], /opacity/);

    const btnRule = APP_CSS.match(/\.ceo-scroll-to-latest-btn\s*\{[\s\S]*?\n\}/);
    assert.ok(btnRule, "按钮基础样式必须存在");
    assert.ok(!/backdrop-filter/.test(btnRule[0]), "backdrop-filter 每帧重算,是这层光斑漫开的载体");

    assert.match(
        APP_CSS,
        /\.ceo-scroll-to-latest-btn\.is-breathing:not\(\[hidden\]\)::after\s*\{/,
        "呼吸必须由「进行中 + 未贴底」两个条件共同门控"
    );
});

test("竞态序列:程序钉底派发的 scroll 不得重新武装跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;
    api.handleCeoFeedUserGesture(); // 用户正在拖动，处于手势窗口内
    api.markCeoFeedProgrammaticScroll(); // 上一次突变刚钉过底

    api.handleCeoFeedScrollEvent();
    assert.equal(api.S.ceoFeedFollowLatest, false, "程序滚动落在手势窗口内也不得翻转意图位");
});

test("程序滚动窗口内拖回底部:手势晚于最后落位时恢复跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 300, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;

    api.markCeoFeedProgrammaticScroll();
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    feed.scrollTop = 790;
    api.handleCeoFeedScrollEvent();

    assert.equal(api.S.ceoFeedFollowLatest, true, "拖回底部必须重新武装跟随，不能被程序窗口吞掉");
    assert.equal(feed.scrollTop, 1000, "恢复跟随后应走现有钉底路径");
    assert.equal(api.U.ceoScrollToLatestBtn.hidden, true);
});

test("程序滚动窗口内拖回底部后内容变矮:位置仍钉在最新底部", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 300, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;

    api.markCeoFeedProgrammaticScroll();
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    feed.scrollTop = 790;
    api.handleCeoFeedScrollEvent();

    api.mutateCeoFeed(() => {
        childA._height = 800;
        feed.scrollHeight = 800;
    }, { scrollMode: "preserve" });

    assert.equal(api.S.ceoFeedFollowLatest, true);
    assert.equal(feed.scrollTop, 800, "内容合法变矮后不能停在被夹取的中间位置");
});

test("程序落位晚于手势:同一毫秒或程序后续写都不能恢复跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 790, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;

    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    api.markCeoFeedProgrammaticScroll();
    api.handleCeoFeedScrollEvent();

    assert.equal(api.S.ceoFeedFollowLatest, false, "手势之后又有程序落位时，这一格 scroll 属于程序滚动");
});

test("对照:无程序标记、用户往下回到近底且在手势窗口内,滚动事件会恢复跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 700, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    feed.scrollTop = 790; // 用户往下拖回近底
    api.mutateCeoFeed(() => {}, { scrollMode: "preserve" }); // 刷新最近突变时间戳之外的路径不带标记

    // 静默期不再压过「手势晚于最后程序落位」：这一格没有后续程序写，归属用户。
    api.handleCeoFeedScrollEvent();
    assert.equal(api.S.ceoFeedFollowLatest, true, "手势之后没有程序落位、且用户确实往下回到近底时，近底 scroll 应恢复跟随");
});

test("手势往上的一小步不因近底几何恢复跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.S.ceoFeedFollowLatest = false;
    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -30, target: {} });
    feed.scrollTop = 770; // 往上挪了一小步，仍在底部阈值内
    api.handleCeoFeedScrollEvent();
    assert.equal(api.S.ceoFeedFollowLatest, false, "往上的一步不能被当成回到最新，否则底部附近永远翻不上去");
});

// 流式车道(ceo.reply.delta)每帧都钉底并把「程序滚动」窗口续到 now+1000ms,
// 上面两条吞判据因此在这条车道里永远为真——跟随位脱不开,用户被按住无法滚动。
// 脱离必须发生在手势本身(方向可判)或突变前的几何上(方向不可判)。

test("流式钉底:滚轮上滚当场脱离跟随,不等被吞掉的 scroll 事件", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -120, target: {} });
    assert.equal(api.S.ceoFeedFollowLatest, false, "贴底时的上滚手势就是要离开底部");

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });
    assert.notEqual(feed.scrollTop, 1200, "已脱离跟随的那一帧不许再把视口钉回底部");
});

test("滚轮被内层滚动容器吃掉时不脱离会话跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    // 工具输出框自己能滚且还没到顶:这一格滚动属于内层,会话面没动。
    const inner = { scrollHeight: 500, clientHeight: 100, scrollTop: 40, parentElement: feed };

    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -120, target: inner });
    assert.equal(api.S.ceoFeedFollowLatest, true, "内层滚动不该被当成离开会话底部");
});

test("内层滚动框已到顶后继续上滚会链到会话面:脱离跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    const inner = { scrollHeight: 500, clientHeight: 100, scrollTop: 0, parentElement: feed };

    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -120, target: inner });
    assert.equal(api.S.ceoFeedFollowLatest, false);
});

test("键盘上翻(PageUp)当场脱离跟随; pointerdown 不凭方向脱离", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    api.handleCeoFeedUserGesture({ type: "keydown", key: "PageUp", target: {} });
    assert.equal(api.S.ceoFeedFollowLatest, false);

    const api2 = setupScrollApi(makeFeed({ children: [makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 })], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 }));
    api2.handleCeoFeedUserGesture({ type: "pointerdown", target: {} });
    assert.equal(api2.S.ceoFeedFollowLatest, true, "按下没有方向,不能凭它判脱离");
});

test("拖滚动条:手势之后几何已离开底部的那一帧不再钉底,并就地落跟随位", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    // 拖动已经把 scrollTop 拉离底部,而 scroll 事件被程序滚动窗口吞掉了。
    const feed = makeFeed({ children: [childA], scrollTop: 100, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    api.markCeoFeedProgrammaticScroll(); // 模拟直播帧刚续期过窗口
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: {} });

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });

    assert.equal(api.S.ceoFeedFollowLatest, false, "手势后已离开底部即视为脱离跟随");
    assert.equal(feed.scrollTop, 100, "脱离后视口原地保持");
    assert.equal(api.U.ceoScrollToLatestBtn.hidden, false, "脱离后「回到最新」出现");
});

test("内层滚动框展开内容把会话面顶离底部时不误伤跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    // 用户点阶段卡(指针手势)→ 同一次突变里内容才增高:捕获发生在增高前,几何仍在底部。
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: {} });

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });

    assert.equal(api.S.ceoFeedFollowLatest, true, "点击展开不是离开底部的意图,仍应跟随");
    assert.equal(feed.scrollTop, 1200);
});

// -- 流式车道的拖条 / 触摸：方向不可判的手势也要能脱离 ------------------------
//
// 流式 delta 每帧一次 mutate：restore 的 bottom 分支会把 scrollTop 写成 scrollHeight，
// 并且每次写入都把「程序滚动」窗口续期。scroll 事件因此一直被吞，拖滚动条（pointerdown，
// 没有方向）脱不开跟随，表现就是拖一下被弹回、再拖再弹回。

test("流式帧:拖条把位置拖离底部后,下一帧不得再钉回", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    // 第 1 帧：跟随态下内容长高，钉底并记下程序写入的位置。
    api.mutateCeoFeed(() => {
        childA._height = 1040;
        feed.scrollHeight = 1040;
    }, { scrollMode: "preserve" });
    assert.equal(feed.scrollTop, 1040);

    // 用户按住滚动条拖到 300。pointerdown 没有方向，不能靠手势本身判脱离。
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    feed.scrollTop = 300;
    api.handleCeoFeedScrollEvent();

    // 第 2 帧：流式 mutation 继续。
    api.mutateCeoFeed(() => {
        childA._height = 1080;
        feed.scrollHeight = 1080;
    }, { scrollMode: "preserve" });

    assert.equal(api.S.ceoFeedFollowLatest, false, "拖条也是用户意图，不能继续跟随");
    assert.equal(feed.scrollTop, 300, "视口应停在用户拖到的位置");
});

test("流式帧:拖条后的下一帧即使没有 scroll 事件也不得钉回", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    api.mutateCeoFeed(() => {
        childA._height = 1040;
        feed.scrollHeight = 1040;
    }, { scrollMode: "preserve" });
    assert.equal(feed.scrollTop, 1040);

    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    feed.scrollTop = 300;
    // 浏览器可能节流 scroll 事件：脱不脱离必须能在 mutation 前按读数判出来。
    api.mutateCeoFeed(() => {
        childA._height = 1080;
        feed.scrollHeight = 1080;
    }, { scrollMode: "preserve" });

    assert.equal(api.S.ceoFeedFollowLatest, false);
    assert.equal(feed.scrollTop, 300);
});

test("只是点击没有滚动:指针手势不误判成离开底部", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    api.mutateCeoFeed(() => {
        childA._height = 1200;
        feed.scrollHeight = 1200;
    }, { scrollMode: "preserve" });

    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    api.handleCeoFeedScrollEvent();

    assert.equal(api.S.ceoFeedFollowLatest, true, "按下没有滚动，读数也没变，仍应跟随");
});

test("向下滚动追最新:读数在程序落定值下方时不判离开跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    api.mutateCeoFeed(() => {
        childA._height = 1040;
        feed.scrollHeight = 1040;
    }, { scrollMode: "preserve" });
    assert.equal(feed.scrollTop, 1040);

    // 用户拖滚动条往下（目标是底部，不是离开最新）：位置在程序落定值之下。
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    feed.scrollTop = 1060;
    api.handleCeoFeedScrollEvent();

    assert.equal(api.S.ceoFeedFollowLatest, true, "向下追最新不能反被当成离开跟随");
});

test("外层 overflow:hidden 的容器不吞滚轮手势", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    // scrollHeight 比 clientHeight 大，但 overflow:hidden 的容器滚轮根本滚不动，
    // 这一格滚动实际落在会话面上。
    const inner = { scrollHeight: 500, clientHeight: 100, scrollTop: 40, parentElement: feed, __overflowY: "hidden" };

    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -120, target: inner });

    assert.equal(api.S.ceoFeedFollowLatest, false, "overflow:hidden 不能消费滚动，手势应落到会话面");
});

test("外层 overflow:auto 的容器仍然消费滚轮手势", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);
    const inner = { scrollHeight: 500, clientHeight: 100, scrollTop: 40, parentElement: feed, __overflowY: "auto" };

    api.handleCeoFeedUserGesture({ type: "wheel", deltaY: -120, target: inner });

    assert.equal(api.S.ceoFeedFollowLatest, true, "内层真的能滚，这一格不该算离开会话底部");
});

test("拖条/触摸往上挪一小步也算离开跟随", () => {
    const childA = makeFeedChild({ key: "m:1", contentTop: 0, height: 1000 });
    const feed = makeFeed({ children: [childA], scrollTop: 800, scrollHeight: 1000, clientHeight: 200 });
    const api = setupScrollApi(feed);

    api.mutateCeoFeed(() => {
        childA._height = 1040;
        feed.scrollHeight = 1040;
    }, { scrollMode: "preserve" });
    assert.equal(feed.scrollTop, 1040);

    // maxTop = 840：拖到 830 只离底部 10px。不能再设「底部阈值内不算离开」——流式期间
    // 这一小段会被下一帧钉底抹掉，用户永远攒不到阈值之外（触摸屏在底部翻不上去的根因）。
    api.handleCeoFeedUserGesture({ type: "pointerdown", target: feed });
    feed.scrollTop = 830;
    api.handleCeoFeedScrollEvent();

    assert.equal(api.S.ceoFeedFollowLatest, false, "用户往上拖的位置必须算数，不能被当成微调抹掉");
});
