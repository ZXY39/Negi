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
        session: { input_tokens: 100, output_tokens: 20, cache_hit_tokens: 900, total_tokens: 1020, today: { total_tokens: 120 }, sessions: 3, turns: 9 },
        task: { input_tokens: 10, output_tokens: 2, cache_hit_tokens: 40, total_tokens: 52, today: { total_tokens: 52 }, by_model: { m1: { total_tokens: 52 } } },
        memory: { input_tokens: 5, output_tokens: 1, cache_hit_tokens: 0, total_tokens: 6, today: { total_tokens: 6 }, by_op: { write: { total_tokens: 6 } }, requests: 4 },
        total: { input_tokens: 115, output_tokens: 23, cache_hit_tokens: 940, total_tokens: 1078 },
    },
    trend: [
        { date: "2026-12-18", session: { total_tokens: 10 }, task: { total_tokens: 20 }, memory: { total_tokens: 5 }, total: { total_tokens: 35 } },
        { date: "2026-12-19", session: { total_tokens: 30 }, task: { total_tokens: 10 }, memory: { total_tokens: 5 }, total: { total_tokens: 45 } },
    ],
    sessions: { total: 3, running: 1, paused: 1, error: 0, idle: 1, pending_interrupts: 2 },
    tasks: { total: 2, by_status: { in_progress: 1, failed: 1 }, standby: 1, unread: 0, nodes: 7, failure_classes: { timeout: 1 } },
    attention: { node_pauses: 4, node_pauses_undelivered: 1, stall_alerts: 0 },
    worker: { online: true, state: "online", tool_pressure_state: "normal", node_running: 1, node_waiting: 0 },
    memory: { queue_depth: 2, failed_batches: 0, dream_pending: 3 },
    subscriptions: { total: 5, enabled: 4 },
    tool_jobs: { running: 2, owned_processes: 1 },
    top_sessions: [
        { file: "web_a.jsonl", session_id: "web:a", title: "<img src=x onerror=alert(1)>", total_tokens: 900 },
        { file: "cron_x.jsonl", session_id: "", title: "", total_tokens: 100 },
    ],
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
    assert.deepEqual(activated, ["web:a"]);
});

test("token 文案按万/亿收敛", () => {
    const { api } = loadOverview();
    assert.equal(api.ceoOverviewTokenText(25_519_139_090), "255.2 亿");
    assert.equal(api.ceoOverviewTokenText(85_751_390), "8575 万");
    assert.equal(api.ceoOverviewTokenText(12_345), "1.2 万");
    assert.equal(api.ceoOverviewTokenText(512), "512");
});
