const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 静默回合（模型输出 [G3KU_SILENT]）的会话框契约：
// - 阶段轨道与工具步骤照常展示，只隐藏回复气泡本身；
// - 不再出现「信息已静默」占位，也不得退化成「已完成。」/「Done.」兜底文案。

const TASK_VIEW_PATH = "g3ku/web/frontend/org_graph_task_view.js";
const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.tagName = "DIV";
        this.className = "";
        this.hidden = false;
        this.open = false;
        this.textContent = "";
        this.dataset = {};
        this.attributes = {};
        this.children = [];
        this.scrollTop = 0;
        this.scrollHeight = 0;
        this.clientHeight = 0;
        this._qs = {};
        this._qsAll = {};
        this._contentTop = 0;
        this._height = 10;
        this._feed = null;
        this._innerHTML = "";
        this._listeners = {};
        this.parentElement = null;
        this.classList = {
            add: (...tokens) => {
                const classes = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                tokens.forEach((token) => classes.add(token));
                this.className = [...classes].join(" ");
            },
            remove: (...tokens) => {
                const classes = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                tokens.forEach((token) => classes.delete(token));
                this.className = [...classes].join(" ");
            },
            contains: (token) => String(this.className || "").split(/\s+/).includes(token),
            toggle: (token, force) => {
                const has = String(this.className || "").split(/\s+/).includes(token);
                const next = typeof force === "boolean" ? force : !has;
                if (next === has) return next;
                next
                    ? this.classList.add(token)
                    : this.classList.remove(token);
                return next;
            },
        };
    }

    get innerHTML() {
        return this._innerHTML;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    replaceChildren(...nodes) {
        for (const child of this.children) {
            if (child && child.parentElement === this) child.parentElement = null;
        }
        this.children = [];
        this._innerHTML = "";
        for (const node of nodes) this.appendChild(node);
    }

    get lastElementChild() {
        return this.children.length ? this.children[this.children.length - 1] : null;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (name === "data-ceo-key") this.dataset.ceoKey = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    removeAttribute(name) {
        delete this.attributes[name];
    }

    addEventListener(type, handler) {
        this._listeners = this._listeners || {};
        (this._listeners[type] = this._listeners[type] || []).push(handler);
    }

    removeEventListener() {}

    click() {
        (this._listeners && this._listeners.click ? this._listeners.click : []).forEach((handler) => handler());
    }

    querySelector(selector) {
        // 回合元素靠 querySelector 从模板里取子节点。桩把它建成**真实子节点**并缓存，
        // 这样 parentElement 与结构遍历跟浏览器一致（静默折叠行要找 textEl 的父容器）。
        if (!this._qs[selector]) {
            const child = new StubHTMLElement();
            child.className = String(selector).replace(/^\./, "");
            this.appendChild(child);
            this._qs[selector] = child;
        }
        return this._qs[selector];
    }

    querySelectorAll(selector) {
        return this._qsAll[selector] || [];
    }

    getBoundingClientRect() {
        const feedScrollTop = this._feed && Number(this._feed.scrollTop || 0);
        return { top: this._contentTop - feedScrollTop, height: this._height };
    }

    appendChild(child) {
        this.children.push(child);
        if (child && child._feed !== undefined) child._feed = this;
        if (child) child.parentElement = this;
        return child;
    }

    insertBefore(child, ref) {
        const next = this.children.filter((item) => item !== child);
        const index = next.indexOf(ref);
        if (index < 0) next.push(child);
        else next.splice(index, 0, child);
        this.children = next;
        if (child && child._feed !== undefined) child._feed = this;
        if (child) child.parentElement = this;
        return child;
    }

    remove() {
        const parentChildren = (this.parentElement && this.parentElement.children)
            || (this._feed && this._feed.children) || null;
        if (parentChildren) {
            const index = parentChildren.indexOf(this);
            if (index >= 0) parentChildren.splice(index, 1);
        }
        this._removed = true;
    }
}

class FeedStub extends StubHTMLElement {
    constructor({ children = [], scrollTop = 0, scrollHeight = 0, clientHeight = 0 } = {}) {
        super();
        this.children = [...children];
        children.forEach((child) => {
            if (child) child._feed = this;
        });
        this.scrollTop = scrollTop;
        this.scrollHeight = scrollHeight;
        this.clientHeight = clientHeight;
        this.resetCount = 0;
    }

    set innerHTML(value) {
        const next = String(value);
        if (next === "") {
            this.resetCount += 1;
            this.children = [];
        }
        this._innerHTML = next;
    }

    get innerHTML() {
        return this._innerHTML;
    }

    replaceChildren(...nodes) {
        for (const child of this.children) {
            if (child && child.parentElement === this) child.parentElement = null;
        }
        this.innerHTML = "";
        for (const node of nodes) this.appendChild(node);
    }

    querySelectorAll(selector) {
        if (selector === ".ceo-turn-message") {
            return this.children.filter((child) => child && child._isTurn);
        }
        if (selector === ".task-trace-step" || selector === "img" || selector === ".interaction-step") {
            return [];
        }
        return this._qsAll[selector] || [];
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLDetailsElement extends StubHTMLElement {}
class StubHTMLFormElement extends StubHTMLElement {}

const TURN_TRACE = [{
    seq: 1,
    turn_id: "t1",
    text: "inspect repository",
    status: "completed",
    tools: [{ tool_call_id: "c1", tool_name: "filesystem", status: "success", output_text: "ok" }],
}];

function silentToolStep(overrides = {}) {
    return {
        tool_call_id: "call-silent",
        tool_name: "silent",
        status: "success",
        output_text: '{"silenced": true}',
        ...overrides,
    };
}

function execToolStep(overrides = {}) {
    return {
        tool_call_id: "call-exec",
        tool_name: "exec",
        status: "success",
        output_text: "ok",
        ...overrides,
    };
}

function traceTurn(tools, { seq = 1, text = "" } = {}) {
    return { seq, turn_id: `t${seq}`, text, created_at: "", status: "completed", tools };
}

function makeTurn({ turnId = "", source = "user" } = {}) {
    // 真实结构是 .message > .msg-content.ceo-turn-content > [assistant-text, usage,
    // interaction-flow, reminder]，静默折叠行与原因行都挂在 content 上，
    // 所以桩必须把 parentElement 连起来（产品代码靠它定位容器）。
    const el = new StubHTMLElement();
    el._isTurn = true;
    el.className = "message system ceo-turn-message";
    if (turnId) el.dataset.ceoKey = `turn:${turnId}`;
    const contentEl = new StubHTMLElement();
    contentEl.className = "msg-content ceo-turn-content";
    el.appendChild(contentEl);
    const textEl = new StubHTMLElement();
    textEl.className = "assistant-text pending";
    contentEl.appendChild(textEl);
    const flowEl = new StubHTMLElement();
    flowEl.className = "interaction-flow";
    flowEl.open = false;
    flowEl.hidden = true;
    contentEl.appendChild(flowEl);
    return {
        el,
        contentEl,
        textEl,
        flowEl,
        listEl: new StubHTMLElement(),
        metaEl: new StubHTMLElement(),
        footerEl: new StubHTMLElement(),
        usageEl: new StubHTMLElement(),
        reminderEl: new StubHTMLElement(),
        silentLineEl: null,
        steps: 0,
        hasError: false,
        finalized: false,
        historyExpanded: false,
        liveStreamText: "",
        lastExecutionTraceSummary: null,
        turnId: String(turnId || ""),
        source: String(source || "user"),
    };
}

// createPendingCeoTurn 会把回合 push 进 S.ceoPendingTurns，而 finalize 又立刻 splice 掉；
// 记录 push 顺序才能在收尾之后继续断言回合元素本身。
function trackPushedTurns(api) {
    const pushed = [];
    const turns = [];
    turns.push = function tracked(...items) {
        pushed.push(...items);
        return Array.prototype.push.apply(this, items);
    };
    api.S.ceoPendingTurns = turns;
    return pushed;
}

function loadApp() {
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
            createElement: () => new StubHTMLElement(),
            addEventListener: () => {},
        },
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        HTMLDetailsElement: StubHTMLDetailsElement,
        HTMLFormElement: StubHTMLFormElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => {
            callback();
            return 1;
        },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
        setTraceRoundActiveTool: () => {},
        hydrateTraceOutputBlocks: () => {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { S, U, finalizeCeoTurn, renderPersistedCeoAssistantTurn, formatCompactTime };`,
        context
    );
    return context.__testExports;
}

function setup() {
    const api = loadApp();
    api.S.activeSessionId = "s1";
    api.S.ceoFeedRenderSessionId = "s1";
    api.S.ceoScrollToLatestOnSnapshot = false;
    return api;
}

const SILENT_TEXT = "这份 CSV 的链接已在 17:49 那轮汇报过了。";
const SILENT_REASON = "已被 task:9771d6c5469d 覆盖";
const SILENT_AT = "2026-09-23T23:55:11";

// 静默回合的呈现合同（2026-09-24 两次改版后）：整条响应折成一行「静默消息 HH:MM:SS」+
// 下箭头，默认折叠且**这一行在气泡外面**（折叠时看不到任何气泡壳）；点开露出正文、阶段
// 轨道与工具步骤。不再单独渲染静默原因行 —— 工具静默时正文本身就是 reason，补一行会重复。
// 折叠行与原因行都用 DOM 节点 + textContent 装配（本文件没有 HTML 转义助手，
// 拼进 innerHTML 等于开注入面），而桩的 appendChild 只记 children、不序列化 innerHTML，
// 所以断言走结构遍历而不是字符串比对。
function findByClass(root, className) {
    const queue = [...(((root && root.children) || []))];
    while (queue.length) {
        const node = queue.shift();
        if (!node) continue;
        if (String(node.className || "").split(/\s+/).includes(className)) return node;
        queue.push(...((node.children || [])));
    }
    return null;
}

function lineOf(turn) {
    return findByClass(turn.el, "ceo-silent-line");
}

function labelOf(turn) {
    const line = lineOf(turn);
    return line && line.children[0] ? String(line.children[0].textContent || "") : "";
}

function reasonNodes(turn) {
    return findAllByClass(turn.el, "ceo-silent-reason");
}

function findAllByClass(root, className) {
    const found = [];
    const queue = [...(((root && root.children) || []))];
    while (queue.length) {
        const node = queue.shift();
        if (!node) continue;
        if (String(node.className || "").split(/\s+/).includes(className)) found.push(node);
        queue.push(...((node.children || [])));
    }
    return found;
}

function silentLineNodes(turn) {
    const line = lineOf(turn);
    return line ? findAllByClass(line.parentElement || turn.el, "ceo-silent-line") : [];
}

function finalizeSilent(api, turn, overrides = {}) {
    api.S.ceoSnapshotCache["s1"] = { session_id: "s1", messages: [{ role: "user", content: "q1" }] };
    api.S.ceoFeedRenderedMessageKeys = ["m:-:user:0"];
    api.S.ceoPendingTurns = [turn];
    api.U.ceoFeed = null;
    api.finalizeCeoTurn(SILENT_TEXT, {
        source: "user",
        turn_id: "t1",
        silent_reply: true,
        silent_reason: SILENT_REASON,
        turns: TURN_TRACE,
        timestamp: SILENT_AT,
        ...overrides,
    });
}

test("live 静默收尾折成一行「静默消息 + 时间」，正文与回合轨道照常但默认收起", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    finalizeSilent(api, turn);

    assert.equal(turn.finalized, true);
    const line = lineOf(turn);
    assert.ok(line, "必须有一条折叠行");
    assert.equal(line.parentElement, turn.el, "折叠行挂在 turn 上，在 .msg-content 气泡外面");
    assert.equal(turn.el.children[0], line, "折叠行排在气泡上方");
    assert.equal(String(line.parentElement.className).includes("msg-content"), false);
    assert.equal(silentLineNodes(turn).length, 1, "重复收尾不得再插一条");
    assert.match(labelOf(turn), /^静默消息 (\d\d[-/]\d\d )?\d{2}:\d{2}:\d{2}$/);
    assert.equal(String(turn.el.className).includes("ceo-silent-message"), true);
    assert.equal(String(turn.el.className).includes("ceo-silent-expanded"), false, "默认折叠");
    assert.equal(line.getAttribute("aria-expanded"), "false");
    assert.equal(turn.textEl.hidden, false, "靠 CSS 折叠，不靠 hidden 属性");
    assert.equal(String(turn.textEl.innerHTML).includes("汇报过了"), true, "正文照常渲染，展开才可见");
    assert.equal(reasonNodes(turn).length, 0, "不再单独挂原因行");
    assert.equal(turn.flowEl.hidden, false, "回合轨道必须保持存在");
    assert.equal(String(turn.listEl.innerHTML).includes("inspect repository"), true);
    assert.equal(findByClass(turn.el, "ceo-silent-turn"), null, "旧的 details 折叠盒已去掉");
});

test("点击下箭头展开，再点收回", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    finalizeSilent(api, turn);
    const line = lineOf(turn);

    line.click();
    assert.equal(String(turn.el.className).includes("ceo-silent-expanded"), true);
    assert.equal(line.getAttribute("aria-expanded"), "true");

    line.click();
    assert.equal(String(turn.el.className).includes("ceo-silent-expanded"), false);
    assert.equal(line.getAttribute("aria-expanded"), "false");
});

test("原因与正文进缓存行，不落占位串也不回落兜底文案", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    finalizeSilent(api, turn);

    const row = api.S.ceoSnapshotCache["s1"].messages.at(-1);
    assert.equal(row.role, "assistant");
    assert.equal(row.content, SILENT_TEXT, "正文必须留在缓存行里，刷新后才能照样展开");
    assert.equal(row.silent_reply, true);
    assert.equal(row.silent_reason, SILENT_REASON);
});

test("reason 不再进渲染面，只留在缓存行里供审计", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    const hostile = "<img src=x onerror=alert(1)>";
    finalizeSilent(api, turn, { silent_reason: hostile, text: "" });

    assert.deepEqual(reasonNodes(turn), [], "没有原因节点，也就没有注入面");
    assert.equal(String(turn.textEl.innerHTML).includes("onerror"), false);
    assert.equal(api.S.ceoSnapshotCache["s1"].messages.at(-1).silent_reason, hostile, "原因仍随转录行留存");
});

test("没有理由时照样只有一行折叠行", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    finalizeSilent(api, turn, { silent_reason: "" });

    assert.ok(lineOf(turn));
    assert.equal(reasonNodes(turn).length, 0);
});

test("静默 final 找不到回合元素时不得补一个空 system 气泡", () => {
    const api = setup();
    api.S.ceoSnapshotCache["s1"] = { session_id: "s1", messages: [{ role: "user", content: "q1" }] };
    api.S.ceoFeedRenderedMessageKeys = ["m:-:user:0"];
    api.S.ceoPendingTurns = [];
    const feed = new FeedStub({ children: [], scrollHeight: 200, clientHeight: 200 });
    api.U.ceoFeed = feed;

    api.finalizeCeoTurn("", { source: "user", turn_id: "missing", silent_reply: true });

    assert.equal(feed.children.length, 0);
});

test("cron 内部轮静默没有 live 回合元素时按需补一个，画成折叠「静默消息」行", () => {
    // cron 内部轮不为"处理中"建元素，模型调 silent 后过去只收到一条
    // ceo.internal.ack（live-only、无正文无轨道），刷新后才从转录行冒出折叠行——
    // 同一事实两种画法。现在静默走 final 帧，这里必须当场画出与用户轮同款的折叠行。
    const api = setup();
    api.S.ceoSnapshotCache["s1"] = { session_id: "s1", messages: [{ role: "user", content: "q1" }] };
    api.S.ceoFeedRenderedMessageKeys = ["m:-:user:0"];
    const pushed = trackPushedTurns(api);
    const feed = new FeedStub({ children: [], scrollHeight: 200, clientHeight: 200 });
    api.U.ceoFeed = feed;

    api.finalizeCeoTurn(SILENT_TEXT, {
        source: "cron",
        turn_id: "turn-cron-silent",
        silent_reply: true,
        timestamp: SILENT_AT,
    });

    assert.equal(pushed.length, 1, "cron 内部轮静默要按需补一个回合元素");
    const turn = pushed[0];
    assert.equal(turn.finalized, true);
    assert.ok(lineOf(turn), "补出来的回合要画折叠行");
    assert.ok(labelOf(turn).startsWith("静默消息"), `折叠行文案不对：${labelOf(turn)}`);
    assert.equal(feed.children.length, 1, "收尾后的回合元素留在 feed 里，不被 discard 带走");
});

test("心跳 source 不再被特判：静默且找不到回合元素时不补元素、不补机器 ACK", () => {
    // 心跳唤醒轮是普通回合：它和用户轮走同一条画法，没有"按需补元素"的内部轮特判，
    // 也不再有任何 ceo.internal.ack 帧。找不到元素说明这一轮的元素已被丢弃，
    // 静默行由转录行与快照渲染。
    const api = setup();
    api.S.ceoSnapshotCache["s1"] = { session_id: "s1", messages: [{ role: "user", content: "q1" }] };
    api.S.ceoFeedRenderedMessageKeys = ["m:-:user:0"];
    const pushed = trackPushedTurns(api);
    const feed = new FeedStub({ children: [], scrollHeight: 200, clientHeight: 200 });
    api.U.ceoFeed = feed;

    api.finalizeCeoTurn(SILENT_TEXT, {
        source: "heartbeat",
        turn_id: "turn-hb-silent",
        silent_reply: true,
        timestamp: SILENT_AT,
    });

    assert.equal(pushed.length, 0, "心跳 source 不再按需补回合元素");
    assert.equal(feed.children.length, 0, "没有 ACK 帧，也不留空回合");
});

test("历史静默行渲染为带轨道的回合，折叠行取消息自带时间", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    api.renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: SILENT_TEXT,
        silent_reply: true,
        silent_reason: SILENT_REASON,
        turn_id: "t1",
        timestamp: SILENT_AT,
        turns: TURN_TRACE,
    });

    assert.equal(feed.children.length, 1);
    const turn = pushed.find((item) => item && item.textEl) || null;
    assert.ok(turn, "历史静默行必须创建回合元素");
    assert.match(labelOf(turn), /^静默消息 (\d\d[-/]\d\d )?\d{2}:\d{2}:\d{2}$/);
    assert.equal(String(turn.textEl.innerHTML).includes("汇报过了"), true);
    assert.equal(reasonNodes(turn).length, 0);
    assert.equal(turn.flowEl.hidden, false);
    assert.equal(String(turn.listEl.innerHTML).includes("inspect repository"), true);
});

test("历史静默行没有回合轨道时也要渲染折叠行", () => {
    // 合同：旧实现"无轨道 ⇒ 整行不渲染"，因为那时后端把静默行正文抹成空串。
    // 现在正文与理由都下发，折叠行本身就是可展示内容。
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    api.renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: SILENT_TEXT,
        silent_reply: true,
        turn_id: "t1",
    });

    assert.equal(feed.children.length, 1, "没有轨道也不再吞掉整行");
    const turn = pushed.find((item) => item && item.textEl) || null;
    assert.ok(turn);
    assert.equal(String(labelOf(turn)).startsWith("静默消息"), true, "没有时间时也只写「静默消息」");
});

// `silent` 是回合终态控制信号，不是一次工具活动：账本留它（模型要看自己上次的选择），
// 但会话的工具调用记录不画它——轨道、组数/调用数、展开面板都按没有这次调用计。
test("silent 调用不进会话轨道，组数与调用数按没有它计", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    finalizeSilent(api, turn, {
        turns: [traceTurn([execToolStep(), silentToolStep()], { text: "先跑一次命令" })],
    });

    const html = String(turn.listEl.innerHTML || "");
    assert.ok(html.includes("exec"), "同轮其它工具照常画");
    assert.equal(html.includes("silent"), false, "silent 调用不得出现在轨道里");
    assert.deepEqual(
        Array.from(turn.railTurns?.[0]?.tools || [], (tool) => tool.tool_name),
        ["exec"],
        "轨道账本里也不留这次调用"
    );
    assert.equal(turn.railMetaLabel, "1 组 · 1 次调用");
    assert.equal(turn.flowEl.hidden, false);
});

test("整轮只有 silent 时轨道不留空组，静默折叠行照常", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    finalizeSilent(api, turn, { turns: [traceTurn([silentToolStep()])] });

    assert.equal(turn.listEl.innerHTML, "");
    assert.equal(turn.steps, 0);
    assert.equal(turn.flowEl.hidden, true, "没有可画的工具就不出现执行流程框");
    assert.ok(lineOf(turn), "静默本身仍由折叠行表达");
});

test("历史静默行里的 silent 调用同样不进轨道", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    api.renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: SILENT_TEXT,
        silent_reply: true,
        turn_id: "t1",
        timestamp: SILENT_AT,
        turns: [traceTurn([silentToolStep(), execToolStep()])],
    });

    const turn = pushed.find((item) => item && item.textEl) || null;
    assert.ok(turn);
    const html = String(turn.listEl.innerHTML || "");
    assert.ok(html.includes("exec"));
    assert.equal(html.includes("silent"), false);
    assert.equal(turn.flowEl.hidden, false);
});

test("历史静默行整轮只有 silent 时不留空执行流程框", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    api.renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: SILENT_TEXT,
        silent_reply: true,
        turn_id: "t1",
        timestamp: SILENT_AT,
        turns: [traceTurn([silentToolStep()])],
    });

    const turn = pushed.find((item) => item && item.textEl) || null;
    assert.ok(turn);
    assert.equal(turn.listEl.innerHTML, "");
    assert.equal(turn.flowEl.hidden, true);
    assert.ok(lineOf(turn));
});

// 待发送补充消息在工具批次边界接管本轮（follow_up_interrupt）：投递侧仍然一声不出，
// 但呈现按"正常结束、只是没有最终正文"——不折叠成「静默消息」，不补兜底文案，
// 已经跑过的工具轨道与中途文本原样留在回合里，下一轮由补充消息自己开。
test("被补充消息接管的一轮按正常结束画：不折叠成静默行，也不补兜底文案", () => {
    const api = setup();
    const turn = makeTurn({ turnId: "t1" });
    api.S.ceoSnapshotCache["s1"] = { session_id: "s1", messages: [{ role: "user", content: "q1" }] };
    api.S.ceoFeedRenderedMessageKeys = ["m:-:user:0"];
    api.S.ceoPendingTurns = [turn];
    api.U.ceoFeed = null;
    api.finalizeCeoTurn("", {
        source: "user",
        turn_id: "t1",
        silent_reply: true,
        follow_up_interrupt: true,
        silent_reason: SILENT_REASON,
        turns: TURN_TRACE,
        timestamp: SILENT_AT,
    });

    assert.equal(turn.finalized, true);
    assert.equal(lineOf(turn), null, "不能画「静默消息」折叠行");
    assert.equal(String(turn.el.className).includes("ceo-silent-message"), false);
    assert.equal(turn.flowEl.hidden, false, "已经跑过的工具轨道要留下");
    assert.equal(String(turn.listEl.innerHTML).includes("inspect repository"), true);
    assert.equal(turn.textEl.textContent, "", "没有最终正文就留空");
    assert.equal(String(turn.textEl.textContent).includes("已完成"), false);
    assert.equal(String(turn.textEl.innerHTML).includes("Done."), false);

    const row = api.S.ceoSnapshotCache["s1"].messages.at(-1);
    assert.equal(row.role, "assistant");
    assert.equal(row.content, "", "被接管的一轮没有最终正文");
    assert.equal(row.follow_up_interrupt, true);
    assert.equal(row.silent_reply, true, "投递闸门仍然由静默标记关着");
});

test("历史行带 follow_up_interrupt 时同样按正常结束画，不出现折叠行", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    api.renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: "",
        silent_reply: true,
        follow_up_interrupt: true,
        turn_id: "t1",
        timestamp: SILENT_AT,
        turns: TURN_TRACE,
    });

    const turn = pushed.find((item) => item && item.textEl) || null;
    assert.ok(turn, "有轨道就要建回合元素");
    assert.equal(lineOf(turn), null);
    assert.equal(String(turn.el.className).includes("ceo-silent-message"), false);
    assert.equal(turn.flowEl.hidden, false);
    assert.equal(String(turn.listEl.innerHTML).includes("inspect repository"), true);
    assert.equal(turn.textEl.textContent, "");
    assert.equal(String(turn.textEl.textContent).includes("已暂停"), false, "不是暂停，也不是静默");
});

test("cron 内部轮被打断且没有轨道可展示时不留空回合", () => {
    const api = setup();
    api.S.ceoSnapshotCache["s1"] = { session_id: "s1", messages: [{ role: "user", content: "q1" }] };
    api.S.ceoFeedRenderedMessageKeys = ["m:-:user:0"];
    const pushed = trackPushedTurns(api);
    const feed = new FeedStub({ children: [], scrollHeight: 200, clientHeight: 200 });
    api.U.ceoFeed = feed;

    api.finalizeCeoTurn("", {
        source: "cron",
        turn_id: "turn-cron-cut",
        follow_up_interrupt: true,
        silent_reply: true,
    });

    assert.equal(pushed.length, 0, "无正文无轨道就不补元素");
    assert.equal(feed.children.length, 0);
});

// 相邻静默合并：心跳/cron 连着一串静默时只留第一行，行尾读「共N条」，读数读
// 「第一条起点-组内最新一条」；展开后其余回合逐条显形，每条仍可各自点开正文。
function countOf(turn) {
    const line = lineOf(turn);
    if (!line) return null;
    return (line.children || []).find((item) => String(item?.className || "").split(/\s+/).includes("ceo-silent-count")) || null;
}

function renderSilentHistoryRow(api, turnId, timestamp = SILENT_AT) {
    api.renderPersistedCeoAssistantTurn({
        role: "assistant",
        content: `${turnId} 的静默正文`,
        silent_reply: true,
        turn_id: turnId,
        timestamp,
    });
}

test("相邻静默回合合并成一行：组头读区间与「共N条」，其余整条收进组内", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    renderSilentHistoryRow(api, "t1", "2026-09-23T01:01:33");
    renderSilentHistoryRow(api, "t2", "2026-09-23T12:34:00");
    renderSilentHistoryRow(api, "t3", "2026-09-23T16:56:59");

    assert.equal(feed.children.length, 3, "每轮仍是独立元素，锚点与分页 key 不动");
    const [head, second, third] = pushed.filter((item) => item && item.textEl);
    assert.equal(String(head.el.className).includes("ceo-silent-group-head"), true);
    assert.equal(String(second.el.className).includes("ceo-silent-group-member"), true);
    assert.equal(String(third.el.className).includes("ceo-silent-group-member"), true);
    // 区间同一天只印一次日期（历史行不在今天才有日期），两端是第一条与最新一条。
    assert.match(
        labelOf(head),
        /^静默消息 (\d\d[-/]\d\d )?01:01:33-(\d\d[-/]\d\d )?16:56:59$/,
        `组头要读第一条到最新一条：${labelOf(head)}`,
    );
    const headCount = countOf(head);
    assert.ok(headCount, "组头必须有计数位");
    assert.equal(headCount.hidden, false);
    assert.equal(String(headCount.textContent), "· 共3条");
    assert.equal(countOf(second).hidden, true, "成员不挂计数");
    assert.equal(String(second.el.className).includes("ceo-silent-group-open"), false, "默认收起");
    assert.equal(String(third.el.className).includes("ceo-silent-group-open"), false);
});

test("合并区间跨日时两端都补日期，不读成一段倒退的时间", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    renderSilentHistoryRow(api, "t1", "2026-09-23T23:10:00");
    renderSilentHistoryRow(api, "t2", "2026-09-24T01:20:00");

    const [head] = pushed.filter((item) => item && item.textEl);
    assert.equal(labelOf(head), "静默消息 09/23 23:10:00-09/24 01:20:00");
    assert.equal(String(countOf(head).textContent), "· 共2条");
});

test("合并解散后组头读数退回单条形状，不留一段过期的区间", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    renderSilentHistoryRow(api, "t1", "2026-09-23T01:01:33");
    renderSilentHistoryRow(api, "t2", "2026-09-23T16:56:59");
    const [head, second] = pushed.filter((item) => item && item.textEl);

    // 中间插进一条可见回合：分组不再成立，下一次重算（点开组头会触发）要收敛。
    const visible = new StubHTMLElement();
    visible.className = "message system ceo-turn-message";
    feed.children = [head.el, visible, second.el];
    lineOf(head).click();

    assert.equal(String(head.el.className).includes("ceo-silent-group-head"), false);
    assert.equal(String(second.el.className).includes("ceo-silent-group-member"), false);
    assert.match(labelOf(head), /^静默消息 (\d\d[-/]\d\d )?01:01:33$/, "退回自己的起点");
    assert.equal(countOf(head).hidden, true, "解散后不挂计数");
});

test("点开合并行放出组内各条，再点收回；成员仍各自可开合", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    ["t1", "t2"].forEach((turnId) => renderSilentHistoryRow(api, turnId));
    const [head, second] = pushed.filter((item) => item && item.textEl);

    lineOf(head).click();
    assert.equal(String(head.el.className).includes("ceo-silent-expanded"), true, "组头连同自己的正文一起展开");
    assert.equal(String(second.el.className).includes("ceo-silent-group-open"), true, "组内其余回合显形");

    lineOf(second).click();
    assert.equal(String(second.el.className).includes("ceo-silent-expanded"), true, "成员仍可单独点开正文");
    assert.equal(String(head.el.className).includes("ceo-silent-expanded"), true, "成员开合不影响组头");

    lineOf(head).click();
    assert.equal(String(head.el.className).includes("ceo-silent-expanded"), false);
    assert.equal(String(second.el.className).includes("ceo-silent-group-open"), false, "收回后成员整条隐藏");
});

test("中间隔着可见回合的静默不合并", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;
    const pushed = trackPushedTurns(api);

    renderSilentHistoryRow(api, "t1");
    api.renderPersistedCeoAssistantTurn({ role: "assistant", content: "一条正常回复", turn_id: "t2" });
    renderSilentHistoryRow(api, "t3");

    const turns = pushed.filter((item) => item && item.textEl);
    turns.forEach((turn) => {
        assert.equal(String(turn.el.className).includes("ceo-silent-group-head"), false);
        assert.equal(String(turn.el.className).includes("ceo-silent-group-member"), false);
    });
    const silentTurns = turns.filter((turn) => String(turn.el.className).includes("ceo-silent-message"));
    assert.equal(silentTurns.length, 2);
    silentTurns.forEach((turn) => assert.equal(countOf(turn).hidden, true, "单条静默不显示计数"));
});

test("live 连续静默收尾并进同一组，组头计数随新回合增长", () => {
    const api = setup();
    const feed = new FeedStub({ children: [], scrollHeight: 400, clientHeight: 300 });
    api.U.ceoFeed = feed;

    const finalizeIntoFeed = (turn) => {
        api.S.ceoSnapshotCache["s1"] = { session_id: "s1", messages: [{ role: "user", content: "q1" }] };
        api.S.ceoFeedRenderedMessageKeys = ["m:-:user:0"];
        api.S.ceoPendingTurns = [turn];
        api.finalizeCeoTurn(SILENT_TEXT, {
            source: "user",
            turn_id: turn.turnId,
            silent_reply: true,
            silent_reason: SILENT_REASON,
            turns: TURN_TRACE,
            timestamp: SILENT_AT,
        });
    };

    const first = makeTurn({ turnId: "h1" });
    feed.appendChild(first.el);
    finalizeIntoFeed(first);
    assert.equal(countOf(first).hidden, true, "单条时没有计数");

    const second = makeTurn({ turnId: "h2" });
    feed.appendChild(second.el);
    finalizeIntoFeed(second);

    assert.equal(String(first.el.className).includes("ceo-silent-group-head"), true);
    assert.equal(String(second.el.className).includes("ceo-silent-group-member"), true);
    assert.equal(String(countOf(first).textContent), "· 共2条");
    assert.equal(countOf(first).hidden, false);
    assert.equal(countOf(second).hidden, true);
});

test("静默行的时间形状由代码钉住，不交给宿主 locale", () => {
    const api = loadApp();

    // 跨日给 MM/DD HH:MM:SS：`toLocaleString([], …)` 在英文宿主给 `09/23, 23:55:11`
    // （日期与时分之间多一个逗号）、德文宿主给 `23.09., 23:55:11`，两种都会让这一行
    // 与其余共用它的读数分叉，也会让 CI 那种英文 runner 永远读不齐。
    assert.equal(api.formatCompactTime("2026-09-23T23:55:11"), "09/23 23:55:11");
    assert.equal(api.formatCompactTime("2026-01-02T03:04:05"), "01/02 03:04:05");

    // 同一天只剩时分秒，24 小时制且个位补零：午夜画成 00:07:05，不是 12:07 AM 也不是 24:07。
    const today = new Date();
    const stamp = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}T00:07:05`;
    assert.equal(api.formatCompactTime(stamp), "00:07:05");

    // 读不出的一律原样回显，不编一个时间出来。
    assert.equal(api.formatCompactTime("not-a-time"), "not-a-time");
    assert.equal(api.formatCompactTime(""), "");
});
