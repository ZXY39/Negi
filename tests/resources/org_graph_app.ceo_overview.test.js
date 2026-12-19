const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const MODULE_PATH = path.join(__dirname, "../../g3ku/web/frontend/ceo/overview.js");
const MODULE_CODE = fs.readFileSync(MODULE_PATH, "utf8").replace(/\r\n/g, "\n");

class StubElement {
    constructor(tag = "DIV") {
        this.tagName = String(tag || "DIV").toUpperCase();
        this.children = [];
        this.dataset = {};
        this.attributes = {};
        this.listeners = {};
        this.style = {};
        this.className = "";
        this.textContent = "";
        this.title = "";
        this.hidden = false;
        this.tabIndex = -1;
        this.classList = { add: (name) => { this.className = `${this.className} ${name}`.trim(); } };
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    replaceChildren(...nodes) {
        this.children = [];
        for (const node of nodes) this.appendChild(node);
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    addEventListener(type, handler) {
        (this.listeners[type] = this.listeners[type] || []).push(handler);
    }

    find(predicate, out = []) {
        if (predicate(this)) out.push(this);
        for (const child of this.children) child.find(predicate, out);
        return out;
    }

    texts() {
        return this.find(() => true).map((node) => node.textContent).filter((text) => text !== "");
    }
}

function loadOverview(overrides = {}) {
    const root = new StubElement("DIV");
    const activated = [];
    const context = {
        console,
        setTimeout,
        clearTimeout,
        document: {
            getElementById: (id) => (id === "ceo-overview" ? root : null),
            createElement: (tag) => new StubElement(tag),
        },
        window: {
            setInterval: () => 1,
            clearInterval: () => {},
            setTimeout: () => 1,
            clearTimeout: () => {},
        },
        ApiClient: {
            getCeoOverview: async () => overrides.payload || { ok: true, generated_at: "2026-12-19T20:00:00", usage: {}, trend: [] },
        },
        formatCompactTime: (value) => `T(${value})`,
        icons: () => {},
        activateCeoSession: (sessionId) => activated.push(sessionId),
    };
    context.window.document = context.document;
    vm.createContext(context);
    vm.runInContext(
        `${MODULE_CODE}\nthis.__testExports = { CeoOverviewState, syncCeoOverview, hideCeoOverview, refreshCeoOverview, renderCeoOverview, ceoOverviewTokenText };`,
        context
    );
    return { root, activated, api: context.__testExports, context };
}

const PAYLOAD = {
    ok: true,
    generated_at: "2026-12-19T20:00:00",
    usage: {
        session: {
            all_time: { input_tokens: 100, output_tokens: 20, cache_hit_tokens: 900, total_tokens: 1020 },
            last_7d: { input_tokens: 10, output_tokens: 2, cache_hit_tokens: 90, total_tokens: 102 },
            today: { total_tokens: 12 },
            sessions: { all_time: 9, last_7d: 3 },
            turns: { all_time: 90, last_7d: 30 },
        },
        task: {
            all_time: { input_tokens: 10, output_tokens: 2, cache_hit_tokens: 40, total_tokens: 52 },
            last_7d: { input_tokens: 1, output_tokens: 1, cache_hit_tokens: 4, total_tokens: 6 },
            today: { total_tokens: 6 },
            by_model: { all_time: { m1: { total_tokens: 52 } }, last_7d: { m1: { total_tokens: 6 } } },
        },
        memory: {
            all_time: { input_tokens: 5, output_tokens: 1, cache_hit_tokens: 0, total_tokens: 6 },
            last_7d: { input_tokens: 5, output_tokens: 1, cache_hit_tokens: 0, total_tokens: 6 },
            today: { total_tokens: 6 },
            by_op: { all_time: { write: { total_tokens: 6 } }, last_7d: { write: { total_tokens: 6 } } },
            requests: { all_time: 40, last_7d: 4 },
        },
        total: {
            all_time: { input_tokens: 115, output_tokens: 23, cache_hit_tokens: 940, total_tokens: 1078 },
            last_7d: { input_tokens: 16, output_tokens: 4, cache_hit_tokens: 94, total_tokens: 114 },
            today: { total_tokens: 24 },
        },
    },
    trend: [
        { date: "2026-12-18", session: { total_tokens: 10 }, task: { total_tokens: 20 }, memory: { total_tokens: 5 }, total: { total_tokens: 35 } },
        { date: "2026-12-19", session: { total_tokens: 30 }, task: { total_tokens: 10 }, memory: { total_tokens: 5 }, total: { total_tokens: 45 } },
    ],
    top_sessions: {
        all_time: [
            { file: "web_a.jsonl", session_id: "web:a", title: "<img src=x onerror=alert(1)>", total_tokens: 900 },
            { file: "cron_x.jsonl", session_id: "", title: "", total_tokens: 100 },
        ],
        last_7d: [
            { file: "web_b.jsonl", session_id: "web:b", title: "近七日会话", total_tokens: 60 },
        ],
    },
};

test("空会话显示概览并拉取数据，非空会话收起", async () => {
    const { root, api } = loadOverview({ payload: PAYLOAD });
    api.syncCeoOverview({ sessionId: "web:a", empty: true });
    assert.equal(root.hidden, false);
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.ok(root.children.length === 1, "概览内容已挂载");
    const texts = root.texts();
    assert.ok(texts.includes("会话消耗"));
    assert.ok(texts.includes("任务消耗"));
    assert.ok(texts.includes("记忆消耗"));
    assert.ok(texts.includes("合计"));
    assert.ok(texts.includes("近 7 日消耗"));
    // 不留解释性文案，也不画运行态两栏。
    assert.ok(!texts.includes("概览"));
    assert.ok(!texts.includes("新会话 · 发送内容后开始对话"));
    assert.ok(!texts.includes("三条车道互不重叠"));
    assert.ok(!texts.includes("运行中"));
    assert.ok(!texts.includes("需要你处理"));
    // 四张卡的今日读数都在。
    assert.equal(texts.filter((text) => text.startsWith("今日 +")).length, 4);

    api.syncCeoOverview({ sessionId: "web:a", empty: false });
    assert.equal(root.hidden, true);
});

test("会话标题按纯文本渲染，不走 innerHTML", async () => {
    const { root, api } = loadOverview({ payload: PAYLOAD });
    api.syncCeoOverview({ sessionId: "web:a", empty: true });
    await new Promise((resolve) => setTimeout(resolve, 0));
    // 带恶意标题的那一行在「至今」榜里：切过去再验。
    const buttons = root.find((node) => node.className.includes("ceo-ov-range-button"));
    buttons[1].listeners.click[0]();
    const titleNode = root.find((node) => node.textContent.includes("<img src=x"));
    assert.equal(titleNode.length, 1);
    assert.equal(titleNode[0].innerHTML, undefined);
});

test("消耗排行可点击的会话行会切到该会话", async () => {
    const { root, activated, api } = loadOverview({ payload: PAYLOAD });
    api.syncCeoOverview({ sessionId: "web:a", empty: true });
    await new Promise((resolve) => setTimeout(resolve, 0));
    const rows = root.find((node) => node.className.includes("ceo-ov-top-row"));
    const clickable = rows.filter((row) => row.className.includes("is-clickable"));
    assert.equal(clickable.length, 1);
    clickable[0].listeners.click[0]();
    assert.deepEqual(activated, ["web:b"]);
});

test("token 文案按万/亿收敛", () => {
    const { api } = loadOverview();
    assert.equal(api.ceoOverviewTokenText(25_519_139_090), "255.2 亿");
    assert.equal(api.ceoOverviewTokenText(85_751_390), "8575 万");
    assert.equal(api.ceoOverviewTokenText(12_345), "1.2 万");
    assert.equal(api.ceoOverviewTokenText(512), "512");
});

test("统计范围默认 7 日，可切到至今", async () => {
    const { root, api } = loadOverview({ payload: PAYLOAD });
    api.syncCeoOverview({ sessionId: "web:a", empty: true });
    await new Promise((resolve) => setTimeout(resolve, 0));

    const buttons = root.find((node) => node.className.includes("ceo-ov-range-button"));
    assert.deepEqual(buttons.map((node) => node.textContent), ["7 日", "至今"]);
    assert.equal(buttons[0].className.includes("is-active"), true, "默认停在 7 日");
    assert.ok(root.texts().includes("消耗最高的会话 · 7 日"));
    assert.ok(root.texts().includes("3 个会话 · 30 回合"), "默认读 7 日口径");

    buttons[1].listeners.click[0]();

    const after = root.find((node) => node.className.includes("ceo-ov-range-button"));
    assert.equal(after[1].className.includes("is-active"), true);
    assert.ok(root.texts().includes("消耗最高的会话 · 至今"));
    assert.ok(root.texts().includes("9 个会话 · 90 回合"), "切到至今后读全量口径");
});
