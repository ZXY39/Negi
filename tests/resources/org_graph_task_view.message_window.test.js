const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { afterEach } = require("node:test");
const { readFrontendSources } = require("./support/frontend_sources.js");
const {
    StubElement,
    StubHTMLElement,
    StubDocument,
    StubHTMLButtonElement,
    StubHTMLInputElement,
    StubHTMLTextAreaElement,
    StubHTMLSelectElement,
} = require("./support/frontend_stub.js");

// 节点详情消息列表的合同：
// ① 详情随包只带最近一窗（服务端 NODE_DETAIL_MESSAGE_WINDOW，列表新→旧），前端把
//    已加载的整段铺开，标题计数读服务端全量条数；
// ② 窗口之外更旧的消息由列表底部「加载更多消息（还剩 N 条）」向 /message-page 现取，
//    按 notification_id 游标续翻，服务端回 has_more=false 时入口消失；
// ③ 翻出来的页按 任务/节点/收发方向 各自记账，切 tab 互不传染；
// ④ 任务暂停时抽屉状态胶囊用 data-paused 换灰，运行令牌本身不动。

const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASKS_CODE = readFrontendSources(["tasks"]).join("\n");

const PAGE_SIZE = 200;

class MessageHost extends StubHTMLElement {
    querySelector(selector) {
        const needle = String(selector || "").replace(/^\./, "");
        const walk = (node) => {
            for (const child of node.children || []) {
                if (String(child.className || "").split(/\s+/).includes(needle)) return child;
                const nested = walk(child);
                if (nested) return nested;
            }
            return null;
        };
        return walk(this);
    }
}

class ClickTarget extends StubHTMLElement {
    closest(selector) {
        return String(selector || "") === "[data-message-more]" ? this : null;
    }
}

let activeApi = null;
afterEach(() => {
    // renderMessageList 会挂 chatbox 回投轮询（5s 自续一拍），不摘掉进程退不出去。
    activeApi?.stopChatboxReplyPoll();
    activeApi = null;
});

function loadApp({ messagePage } = {}) {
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
        requestAnimationFrame: (callback) => { callback(); return 1; },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
        ApiClient: new Proxy({}, {
            get: (_target, name) => (name === "getTaskNodeMessagePage" && messagePage)
                ? messagePage
                : async () => null,
        }),
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\n${TASKS_CODE}\nthis.__x = { renderMessageList, loadMoreTaskMessages, setTaskMessageViewMode, renderTaskNodeDetailStatus, stopChatboxReplyPoll, S, U };`,
        context,
    );
    const api = context.__x;
    api.U.adMessages = new MessageHost("DIV");
    api.U.adMessagesHeading = new StubHTMLElement("H4");
    api.U.adStatus = new StubHTMLElement("SPAN");
    api.S.currentTaskId = "task:window";
    api.S.selectedNodeId = "node:msg";
    activeApi = api;
    return api;
}

function buildMessages(count, { prefix = "notif", from = "node:parent" } = {}) {
    return Array.from({ length: count }, (_unused, index) => ({
        notification_id: `${prefix}:${index}`,
        source_node_id: from,
        message: `消息 ${index}`,
        received_at: `2026-11-20T10:00:${String(index % 60).padStart(2, "0")}+08:00`,
        status: "pending",
    }));
}

function buildSentMessages(count) {
    return Array.from({ length: count }, (_unused, index) => ({
        notification_id: `sent:${index}`,
        target_node_id: "node:child",
        message: `发出 ${index}`,
        received_at: `2026-11-20T10:00:${String(index % 60).padStart(2, "0")}+08:00`,
        status: "pending",
    }));
}

function renderInbox(api, { inbox = 0, outbox = 0, inboxTotal = null, outboxTotal = null } = {}) {
    const node = {
        node_id: "node:msg",
        state: "in_progress",
        message_list: buildMessages(inbox),
        sent_message_list: buildSentMessages(outbox),
    };
    if (inboxTotal !== null) node.message_list_total = inboxTotal;
    if (outboxTotal !== null) node.sent_message_list_total = outboxTotal;
    api.S.currentNodeDetail = node;
    api.renderMessageList(node, { viewState: { messageScrollTop: 0, messageItems: [] } });
    return node;
}

function listHTML(api) {
    const list = api.U.adMessages.querySelector(".task-trace-list");
    assert.ok(list, "消息列表容器必须已渲染");
    return list.innerHTML;
}

function countRows(html, keyPrefix) {
    return (html.match(new RegExp(`data-trace-key="${keyPrefix}`, "g")) || []).length;
}


test("随包窗口整段铺开，全量条数进标题，底部给出加载更多入口", () => {
    const api = loadApp();
    renderInbox(api, { inbox: PAGE_SIZE, inboxTotal: 600 });

    const html = listHTML(api);
    assert.equal(countRows(html, "message:"), PAGE_SIZE, "随包那一窗全部铺开，不再在前端二次截断");
    assert.match(html, /data-message-more="inbox"/);
    assert.match(html, /还剩 400 条/);
    // 入口在已铺开的窗口之后（列表新→旧，更旧的在底部）。
    assert.ok(html.indexOf("data-message-more") > html.lastIndexOf("data-trace-key=\"message:"));
    // 标题计数读服务端全量条数，不数随包窗口。
    assert.match(api.U.adMessagesHeading.innerHTML, />600</);
});

test("点「加载更多消息」向分页口取一页并接在后面，翻到头后入口消失", async () => {
    const calls = [];
    const api = loadApp({
        messagePage: async (taskId, nodeId, { direction, before, limit }) => {
            calls.push({ taskId, nodeId, direction, before, limit });
            return {
                entries: buildMessages(PAGE_SIZE, { prefix: "older" }),
                has_more: false,
                total: 400,
            };
        },
    });
    renderInbox(api, { inbox: PAGE_SIZE, inboxTotal: 600 });

    await api.loadMoreTaskMessages();

    assert.equal(calls.length, 1);
    assert.equal(calls[0].direction, "inbox");
    assert.equal(calls[0].before, `notif:${PAGE_SIZE - 1}`, "游标是已铺开最旧一条的 notification_id");
    assert.equal(calls[0].limit, PAGE_SIZE);
    const html = listHTML(api);
    assert.equal(countRows(html, "message:"), PAGE_SIZE * 2);
    assert.ok(!html.includes("data-message-more"), "服务端回 has_more=false 后入口消失");
    assert.match(api.U.adMessagesHeading.innerHTML, />600</);
});

test("不足一页时不画入口", () => {
    const api = loadApp();
    renderInbox(api, { inbox: 12, inboxTotal: 12 });

    const html = listHTML(api);
    assert.equal(countRows(html, "message:"), 12);
    assert.ok(!html.includes("data-message-more"));
    assert.match(api.U.adMessagesHeading.innerHTML, />12</);
});

test("收发两个方向的翻页各自记账，切 tab 互不传染", async () => {
    const api = loadApp({
        messagePage: async (_taskId, _nodeId, { direction }) => ({
            entries: direction === "outbox"
                ? buildSentMessages(10)
                : buildMessages(PAGE_SIZE, { prefix: "older" }),
            has_more: false,
            total: 0,
        }),
    });
    renderInbox(api, { inbox: PAGE_SIZE, outbox: PAGE_SIZE, inboxTotal: 400, outboxTotal: 210 });

    await api.loadMoreTaskMessages();
    assert.equal(countRows(listHTML(api), "message:"), PAGE_SIZE * 2);

    api.setTaskMessageViewMode("outbox");
    const outboxHtml = listHTML(api);
    assert.equal(countRows(outboxHtml, "sent-message:"), PAGE_SIZE, "切到发出方向时收件箱翻出来的页不跟着过来");
    assert.match(outboxHtml, /data-message-more="outbox"/);
    assert.match(outboxHtml, /还剩 10 条/);

    api.setTaskMessageViewMode("inbox");
    const inboxHtml = listHTML(api);
    assert.equal(countRows(inboxHtml, "message:"), PAGE_SIZE * 2);
    assert.ok(!inboxHtml.includes("data-message-more"));
});

test("收件箱只列真正的消息：定时唤醒与后台工具/进程通知都不出行、也不计数", () => {
    const api = loadApp();
    const node = {
        node_id: "node:msg",
        state: "in_progress",
        message_list: [
            {
                notification_id: "notif:user",
                source_node_id: "node:parent",
                kind: "parent_notice",
                message: "正常消息",
                received_at: "2026-11-20T10:00:03+08:00",
                status: "pending",
            },
            {
                notification_id: "notif:job",
                source_node_id: "node:msg",
                kind: "tool_job_finished",
                message: "Background tool job finished: exec",
                received_at: "2026-11-20T10:00:02+08:00",
                status: "pending",
            },
            {
                notification_id: "notif:proc",
                source_node_id: "node:msg",
                kind: "process_exit",
                message: "Background process is no longer running",
                received_at: "2026-11-20T10:00:01+08:00",
                status: "pending",
            },
            {
                notification_id: "notif:legacy",
                source_node_id: "node:parent",
                message: "无 kind 旧行",
                received_at: "2026-11-20T10:00:00+08:00",
                status: "pending",
            },
            {
                notification_id: "notif:wake",
                source_node_id: "node:msg",
                kind: "wake_timer",
                message: "Scheduled wake",
                received_at: "2026-11-20T09:59:59+08:00",
                status: "pending",
            },
        ],
        sent_message_list: [],
    };
    api.S.currentNodeDetail = node;
    api.renderMessageList(node, { viewState: { messageScrollTop: 0, messageItems: [] } });

    const html = listHTML(api);
    assert.equal(countRows(html, "message:"), 2);
    assert.match(html, /data-trace-key="message:notif:user"/);
    assert.match(html, /data-trace-key="message:notif:legacy"/);
    assert.ok(!html.includes("notif:job"));
    assert.ok(!html.includes("notif:proc"));
    // 定时唤醒同样不是消息：它不是节点/会话/操作员说出来的话，既不出行也不计数。
    assert.ok(!html.includes("notif:wake"));
    // 标题计数读过滤后的可见条数：被隐藏的通知不再计入收件箱。
    assert.match(api.U.adMessagesHeading.innerHTML, />2</);
});

test("任务暂停时抽屉胶囊靠 data-paused 换灰，运行令牌本身不动", () => {
    const api = loadApp();
    api.S.currentTask = { task_id: "task:window", status: "in_progress", is_paused: true };
    const node = { node_id: "node:msg", state: "in_progress" };

    api.renderTaskNodeDetailStatus(node);

    assert.equal(api.U.adStatus.textContent, "任务暂停");
    assert.equal(api.U.adStatus.dataset.paused, "true");
    // 真实状态令牌保留：树卡片与其它读取方仍按 in_progress 走生命周期色。
    assert.equal(api.U.adStatus.dataset.status, "in_progress");
});
