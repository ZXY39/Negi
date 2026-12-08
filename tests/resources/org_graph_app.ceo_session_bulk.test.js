const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const APP_CODE = readFrontendSources(["app"]).join("\n");

const {
    StubElement,
    StubHTMLElement,
    StubDocument,
    StubHTMLButtonElement,
    StubHTMLInputElement,
    StubHTMLTextAreaElement,
    StubHTMLSelectElement,
} = require("./support/frontend_stub.js");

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
        ApiClient: {
            getActiveSessionId: () => "",
            getCeoSessionDeleteCheck: async () => ({ related_tasks: { total: 0, deletable: 0, in_progress: 0 } }),
            getCeoSessionsBulkDeleteCheck: async () => ({
                session_ids: [],
                items: [],
                related_tasks: { total: 0, deletable: 0, in_progress: 0 },
                usage: { completed_tasks: [], paused_tasks: [], in_progress_tasks: [] },
            }),
            bulkDeleteCeoSessions: async () => ({
                results: [],
                deleted_count: 0,
                failed_count: 0,
                active_session_id: "",
                active_session_family: "local",
                items: [],
                channel_groups: [],
            }),
            deleteCeoSession: async () => ({ items: [], channel_groups: [], active_session_id: "" }),
            getBootstrapExitCheck: async () => ({ has_running_work: false, summary_text: "" }),
        },
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        structuredClone: global.structuredClone,
        performance: { now: () => 0 },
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
        `${APP_CODE}\nthis.__testExports = { S, U, canCreateCeoSessions, syncCeoSessionActions, setCeoSessionTab, setCeoSessionPanelExpanded, renderCeoSessionCard, toggleCeoBulkSelectAll, buildCeoBulkDeleteSummary, requestDeleteSelectedCeoSessions, requestDeleteCeoSession, requestProjectExit, displayChinaChannelLabel };`,
        context
    );
    vm.runInContext(
        `
        renderCeoSessions = () => {};
        syncCeoPrimaryButton = () => {};
        syncCeoComposerReadonlyState = () => {};
        syncCeoAttachButton = () => {};
        syncCeoCompressionDivider = () => {};
    `,
        context
    );
    return {
        ...context.__testExports,
        __context: context,
        __makeSet(values = []) {
            context.__setSeed = values;
            return vm.runInContext("new Set(this.__setSeed)", context);
        },
    };
}

test("toggleCeoBulkSelectAll scopes selection to the current tab", () => {
    const { S, toggleCeoBulkSelectAll, __makeSet } = loadApp();

    S.ceoSessionTab = "local";
    S.ceoBulkMode = true;
    S.ceoSelectedSessionIds = __makeSet();
    S.ceoLocalSessions = [
        { session_id: "web:1", title: "Local 1" },
        { session_id: "web:2", title: "Local 2" },
    ];
    S.ceoChannelGroups = [
        { channel_id: "qqbot", label: "QQ Bot", items: [{ session_id: "china:1", title: "Channel 1" }] },
    ];

    toggleCeoBulkSelectAll();

    assert.deepEqual([...S.ceoSelectedSessionIds], ["web:1", "web:2"]);
});

test("displayChinaChannelLabel returns readable labels for built-in china channels", () => {
    const { displayChinaChannelLabel } = loadApp();

    assert.deepEqual(
        [
            ["wecom", displayChinaChannelLabel("wecom")],
            ["wecom-app", displayChinaChannelLabel("wecom-app")],
            ["wecom-kf", displayChinaChannelLabel("wecom-kf")],
            ["wechat-mp", displayChinaChannelLabel("wechat-mp")],
            ["feishu-china", displayChinaChannelLabel("feishu-china")],
        ],
        [
            ["wecom", "企业微信"],
            ["wecom-app", "企业微信应用"],
            ["wecom-kf", "企业微信客服"],
            ["wechat-mp", "微信公众号"],
            ["feishu-china", "飞书"],
        ]
    );
});

test("canCreateCeoSessions stays enabled during session switch busy", () => {
    const { S, canCreateCeoSessions } = loadApp();

    S.ceoPauseBusy = false;
    S.ceoUploadBusy = false;
    S.ceoSessionCatalogBusy = false;
    S.ceoSessionBusy = true;

    assert.equal(canCreateCeoSessions(), true);
});

test("syncCeoSessionActions keeps bulk selection controls enabled during session switch busy", () => {
    const { S, U, syncCeoSessionActions, __makeSet } = loadApp();

    const bulkToggle = {
        hidden: false,
        disabled: true,
        textContent: "",
        setAttribute() {},
    };
    const bulkSelectAll = {
        disabled: true,
        setAttribute() {},
    };
    const bulkDelete = {
        disabled: false,
    };
    const newSession = {
        disabled: true,
    };
    const bulkCheckboxes = [{ disabled: true }, { disabled: true }];
    const sessionList = {
        querySelectorAll(selector) {
            if (selector === "[data-session-bulk-checkbox]") {
                return bulkCheckboxes;
            }
            return [];
        },
    };

    U.ceoNewSession = newSession;
    U.ceoSessionBulkToggle = bulkToggle;
    U.ceoSessionBulkActions = { hidden: true };
    U.ceoSessionBulkDelete = bulkDelete;
    U.ceoSessionBulkSelectAll = bulkSelectAll;
    U.ceoSessionList = sessionList;
    U.ceoSessionTabLocal = null;
    U.ceoSessionTabChannel = null;
    U.ceoSessionTabs = null;

    S.ceoPauseBusy = false;
    S.ceoUploadBusy = false;
    S.ceoSessionCatalogBusy = false;
    S.ceoSessionBusy = true;
    S.ceoSessionPanelExpanded = true;
    S.ceoBulkMode = false;
    S.ceoSelectedSessionIds = __makeSet();
    S.ceoSessionTab = "local";
    S.ceoLocalSessions = [
        { session_id: "web:1", title: "Local 1" },
        { session_id: "web:2", title: "Local 2" },
    ];
    S.ceoChannelGroups = [];

    syncCeoSessionActions();

    assert.equal(newSession.disabled, false);
    assert.equal(bulkToggle.disabled, false);
    assert.equal(bulkSelectAll.disabled, false);
    assert.equal(bulkDelete.disabled, true);
    assert.deepEqual(bulkCheckboxes.map((item) => item.disabled), [false, false]);
});

test("requestDeleteCeoSession hides task checkbox when there are no related task records", async () => {
    const { S, requestDeleteCeoSession, __context } = loadApp();

    S.ceoSessions = [
        { session_id: "web:1", title: "Local Alpha", session_family: "local" },
    ];
    __context.ApiClient.getCeoSessionDeleteCheck = async () => ({
        related_tasks: { total: 0, deletable: 0, in_progress: 0 },
    });
    vm.runInContext(
        "openConfirm = (payload) => { this.__capturedConfirm = payload; };",
        __context
    );

    await requestDeleteCeoSession("web:1");

    assert.ok(__context.__capturedConfirm);
    assert.equal(__context.__capturedConfirm.checkbox, null);
});

test("channel delete confirm promises 隐藏 only while the bridge token is there", async () => {
    const { S, requestDeleteCeoSession, __context } = loadApp();

    S.ceoSessions = [
        { session_id: "ext:qq:1", title: "QQ 会话", session_family: "channel", hides_on_delete: true },
    ];
    __context.ApiClient.getCeoSessionDeleteCheck = async () => ({ related_tasks: { total: 0 } });
    vm.runInContext(
        "openConfirm = (payload) => { this.__capturedConfirm = payload; };",
        __context
    );

    await requestDeleteCeoSession("ext:qq:1");

    const confirm = __context.__capturedConfirm;
    assert.equal(confirm.title, "隐藏渠道会话");
    assert.equal(confirm.confirmLabel, "隐藏");
    assert.match(confirm.text, /从列表隐藏/);
    assert.match(confirm.text, /对方再次发消息时它会回来/);
    assert.doesNotMatch(confirm.text, /注销/);
});

test("channel delete confirm says the card never comes back once the token is gone", async () => {
    const { S, requestDeleteCeoSession, __context } = loadApp();

    S.ceoSessions = [
        { session_id: "ext:qq:2", title: "旧桥会话", session_family: "channel", hides_on_delete: false },
    ];
    __context.ApiClient.getCeoSessionDeleteCheck = async () => ({ related_tasks: { total: 0 } });
    vm.runInContext(
        "openConfirm = (payload) => { this.__capturedConfirm = payload; };",
        __context
    );

    await requestDeleteCeoSession("ext:qq:2");

    const confirm = __context.__capturedConfirm;
    assert.equal(confirm.title, "删除渠道会话");
    assert.equal(confirm.confirmLabel, "删除");
    assert.match(confirm.text, /卡片不会回到列表/);
    // 注销身份只在看得到结果之后才承诺：china 归档与无主行没有身份可注销。
    assert.doesNotMatch(confirm.text, /注销/);
});

test("buildCeoBulkDeleteSummary splits channel rows into 隐藏 and 彻底删除", () => {
    const { buildCeoBulkDeleteSummary } = loadApp();

    const summary = buildCeoBulkDeleteSummary([
        {
            session_id: "ext:qq:a",
            item: { session_id: "ext:qq:a", session_family: "channel", hides_on_delete: true },
            deleteCheck: { related_tasks: {} },
        },
        {
            session_id: "ext:qq:b",
            item: { session_id: "ext:qq:b", session_family: "channel", hides_on_delete: false },
            deleteCheck: { related_tasks: {} },
        },
        {
            session_id: "china:qqbot:default:dm",
            item: { session_id: "china:qqbot:default:dm", session_family: "channel", hides_on_delete: false },
            deleteCheck: { related_tasks: {} },
        },
    ]);

    assert.match(summary.text, /将隐藏 1 个渠道会话/);
    assert.match(summary.text, /将删除 2 个渠道会话的上下文与附件/);
});

test("requestProjectExit drops the pause checkbox and always pauses on exit", async () => {
    const { requestProjectExit, __context } = loadApp();

    __context.ApiClient.getBootstrapExitCheck = async () => ({
        has_running_work: true,
        running_sessions: [{ session_id: "web:1" }, { session_id: "web:2" }],
        running_tasks: [{ task_id: "task:1" }],
        running_memory_count: 3,
        summary_text: "2 个进行中的对话，1 个进行中的任务，3 个正在处理的记忆",
    });
    let exitArgs = null;
    __context.ApiClient.exitBootstrap = async (args) => {
        exitArgs = args;
        return { ok: true };
    };
    vm.runInContext(
        "openConfirm = (payload) => { this.__capturedConfirm = payload; };",
        __context
    );

    await requestProjectExit();

    const confirm = __context.__capturedConfirm;
    assert.ok(confirm);
    assert.ok(!confirm.checkbox);
    assert.match(confirm.text, /检测到2个进行中的对话/);
    assert.match(confirm.text, /1个进行中的任务/);
    assert.match(confirm.text, /3个正在处理的记忆/);
    assert.match(confirm.text, /退出前将中断/);
    assert.match(confirm.text, /下次启动项目时将自动恢复运行/);

    await confirm.onConfirm({ checked: false });
    assert.equal(exitArgs.pause_running_work, true);
});

test("setCeoSessionTab clears bulk selection when changing tabs", () => {
    const { S, setCeoSessionTab, __makeSet } = loadApp();

    S.ceoBulkMode = true;
    S.ceoSelectedSessionIds = __makeSet(["web:1"]);

    setCeoSessionTab("channel");

    assert.equal(S.ceoSelectedSessionIds.size, 0);
});

test("renderCeoSessionCard shows checkbox markup in bulk mode", () => {
    const { S, renderCeoSessionCard, __makeSet } = loadApp();

    S.ceoBulkMode = true;
    S.ceoSelectedSessionIds = __makeSet(["web:1"]);

    const html = renderCeoSessionCard(
        { session_id: "web:1", title: "Alpha", preview_text: "", created_at: "2026-04-09T10:00:00+08:00" },
        { allowActions: true }
    );

    assert.match(html, /data-session-bulk-checkbox="web:1"/);
    assert.match(html, /ceo-session-checkbox/);
    assert.match(html, /class="ceo-session-checkbox__box"/);
    assert.match(html, /<input type="checkbox"[^>]*data-session-bulk-checkbox="web:1"[^>]*>\s*<span class="ceo-session-checkbox__box"/);
});

test("三点菜单在会话 ID 旁渲染复制按钮，会话 ID 为空时不渲染", () => {
    const { renderCeoSessionCard } = loadApp();

    const html = renderCeoSessionCard(
        { session_id: "web:1", title: "Alpha", preview_text: "", created_at: "2026-04-09T10:00:00+08:00" },
        { allowActions: true }
    );
    assert.match(html, /<span>会话 ID<\/span>\s*<span class="ceo-session-menu-info-value">\s*<code>web:1<\/code>/);
    assert.match(html, /<button type="button" class="ceo-session-menu-copy" data-session-copy-id="web:1"[^>]*>\s*<i data-lucide="copy">/);
    // 创建时间行不带复制按钮
    assert.match(html, /<span>创建时间<\/span><code>/);

    const blank = renderCeoSessionCard({ session_id: "", title: "Beta", preview_text: "" }, { allowActions: true });
    assert.ok(!blank.includes("data-session-copy-id"), blank);
});

test("复制会话 ID 走列表级委托并调用 copyTextToClipboard", () => {
    assert.ok(APP_CODE.includes('closest("[data-session-copy-id]")'), "session list click 需委托 [data-session-copy-id]");
    assert.ok(APP_CODE.includes("void copyCeoSessionId(copyId)"));
    const handler = APP_CODE.slice(APP_CODE.indexOf("async function copyCeoSessionId"));
    // 源文件是 CRLF，按 \n}\n 切尾会整段失配，这里显式兼容两种换行
    const end = handler.search(/\r?\n\}\r?\n/);
    assert.ok(end > 0, "应能在函数结尾处切出函数体");
    const body = handler.slice(0, end);
    assert.ok(body.includes("copied = await copyTextToClipboard(text)"), body);
    assert.ok(body.includes("flashTraceCopyButton(button, !!copied)"), body);
    // 剪贴板 reject 也要落到失败反馈（copyTextToClipboard 自己不吞异常）
    assert.ok(body.includes("} catch"), body);
});

test("setCeoSessionPanelExpanded drops bulk mode and re-renders so no checkbox survives collapse", () => {
    const { S, setCeoSessionPanelExpanded, __context, __makeSet } = loadApp();

    S.ceoSessionPanelExpanded = true;
    S.ceoBulkMode = true;
    S.ceoSelectedSessionIds = __makeSet(["web:1"]);
    vm.runInContext(
        "renderCeoSessions = () => { this.__renderCalls = (this.__renderCalls || 0) + 1; };",
        __context
    );

    setCeoSessionPanelExpanded(false);

    assert.equal(S.ceoSessionPanelExpanded, false);
    assert.equal(S.ceoBulkMode, false);
    assert.equal(S.ceoSelectedSessionIds.size, 0);
    assert.equal(__context.__renderCalls, 1);
});

test("buildCeoBulkDeleteSummary deduplicates related task ids across sessions", () => {
    const { buildCeoBulkDeleteSummary } = loadApp();

    const summary = buildCeoBulkDeleteSummary([
        {
            session_id: "web:1",
            deleteCheck: {
                related_tasks: { total: 1, deletable: 1, in_progress: 0 },
                usage: {
                    completed_tasks: ["task:1"],
                    paused_tasks: [],
                    in_progress_tasks: [],
                },
            },
        },
        {
            session_id: "china:1",
            deleteCheck: {
                related_tasks: { total: 2, deletable: 1, in_progress: 1 },
                usage: {
                    completed_tasks: ["task:1"],
                    paused_tasks: ["task:2"],
                    in_progress_tasks: [],
                },
            },
        },
    ]);

    assert.match(summary.checkboxDetails, /task:1/);
    assert.match(summary.checkboxDetails, /task:2/);
    assert.equal((summary.checkboxDetails.match(/task:1/g) || []).length, 1);
});

test("requestDeleteSelectedCeoSessions opens one aggregated confirm dialog", async () => {
    const { S, requestDeleteSelectedCeoSessions, __context, __makeSet } = loadApp();
    let confirmPayload = null;

    S.ceoSelectedSessionIds = __makeSet(["web:1", "china:1"]);
    S.ceoSessions = [
        { session_id: "web:1", title: "Local Alpha", session_family: "local" },
        { session_id: "china:1", title: "Channel Beta", session_family: "channel", session_origin: "china" },
    ];
    let bulkDeleteCheckCalls = 0;
    let receivedSessionIds = null;
    __context.ApiClient.getCeoSessionsBulkDeleteCheck = async (sessionIds) => {
        bulkDeleteCheckCalls += 1;
        receivedSessionIds = [...sessionIds];
        return {
            session_ids: ["web:1", "china:1"],
            items: [
                {
                    session_id: "web:1",
                    related_tasks: { total: 1, deletable: 1, in_progress: 0 },
                    usage: {
                        completed_tasks: ["task:1"],
                        paused_tasks: [],
                        in_progress_tasks: [],
                    },
                },
                {
                    session_id: "china:1",
                    related_tasks: { total: 2, deletable: 1, in_progress: 1 },
                    usage: {
                        completed_tasks: ["task:1"],
                        paused_tasks: ["task:2"],
                        in_progress_tasks: [],
                    },
                },
            ],
            related_tasks: { total: 2, deletable: 2, in_progress: 0 },
            usage: {
                completed_tasks: ["task:1"],
                paused_tasks: ["task:2"],
                in_progress_tasks: [],
            },
        };
    };
    vm.runInContext(
        "openConfirm = (payload) => { this.__capturedConfirm = payload; };",
        __context
    );

    await requestDeleteSelectedCeoSessions();

    confirmPayload = __context.__capturedConfirm;

    assert.equal(bulkDeleteCheckCalls, 1);
    assert.deepEqual(receivedSessionIds, ["web:1", "china:1"]);
    assert.ok(confirmPayload);
    assert.equal(confirmPayload.title, "批量清理会话");
    assert.match(confirmPayload.text, /将删除所选 1 个本地会话的聊天记录与附件。/);
    assert.match(confirmPayload.text, /将删除 1 个渠道会话的上下文与附件，卡片不会回到列表。/);
    assert.doesNotMatch(confirmPayload.text, /会话列表：/);
    assert.doesNotMatch(confirmPayload.text, /Local Alpha/);
    assert.doesNotMatch(confirmPayload.text, /Channel Beta/);
    assert.equal(confirmPayload.checkbox.label, "清除关联任务");
    assert.match(confirmPayload.checkbox.details, /task:1/);
    assert.match(confirmPayload.checkbox.details, /task:2/);
});

test("requestDeleteSelectedCeoSessions hides task checkbox when no selected sessions have related task records", async () => {
    const { S, requestDeleteSelectedCeoSessions, __context, __makeSet } = loadApp();

    S.ceoSelectedSessionIds = __makeSet(["web:1"]);
    S.ceoSessions = [
        { session_id: "web:1", title: "Local Alpha", session_family: "local" },
    ];
    __context.ApiClient.getCeoSessionsBulkDeleteCheck = async () => ({
        session_ids: ["web:1"],
        items: [],
        related_tasks: { total: 0, deletable: 0, in_progress: 0 },
        usage: {
            completed_tasks: [],
            paused_tasks: [],
            in_progress_tasks: [],
        },
    });
    vm.runInContext(
        "openConfirm = (payload) => { this.__capturedConfirm = payload; };",
        __context
    );

    await requestDeleteSelectedCeoSessions();

    assert.ok(__context.__capturedConfirm);
    assert.equal(__context.__capturedConfirm.checkbox, null);
});

test("requestDeleteSelectedCeoSessions confirm callback uses one bulk delete request", async () => {
    const { S, requestDeleteSelectedCeoSessions, __context, __makeSet } = loadApp();

    S.ceoSelectedSessionIds = __makeSet(["web:1", "web:2"]);
    S.ceoSessions = [
        { session_id: "web:1", title: "Local Alpha", session_family: "local" },
        { session_id: "web:2", title: "Local Beta", session_family: "local" },
    ];
    __context.ApiClient.getCeoSessionsBulkDeleteCheck = async () => ({
        session_ids: ["web:1", "web:2"],
        items: [
            {
                session_id: "web:1",
                related_tasks: { total: 0, deletable: 0, in_progress: 0 },
                usage: { completed_tasks: [], paused_tasks: [], in_progress_tasks: [] },
            },
            {
                session_id: "web:2",
                related_tasks: { total: 0, deletable: 0, in_progress: 0 },
                usage: { completed_tasks: [], paused_tasks: [], in_progress_tasks: [] },
            },
        ],
        related_tasks: { total: 0, deletable: 0, in_progress: 0 },
        usage: { completed_tasks: [], paused_tasks: [], in_progress_tasks: [] },
    });
    let bulkDeleteCalls = 0;
    let receivedDeleteSessionIds = null;
    let receivedDeletePayload = null;
    __context.ApiClient.bulkDeleteCeoSessions = async (sessionIds, payload) => {
        bulkDeleteCalls += 1;
        receivedDeleteSessionIds = [...sessionIds];
        receivedDeletePayload = { ...(payload || {}) };
        return {
            results: [
                { session_id: "web:1", deleted: true, deleted_task_count: 0 },
                { session_id: "web:2", deleted: true, deleted_task_count: 0 },
            ],
            deleted_count: 2,
            failed_count: 0,
            active_session_id: "",
            active_session_family: "local",
            items: [],
            channel_groups: [],
        };
    };
    vm.runInContext(
        `
        openConfirm = (payload) => { this.__capturedConfirm = payload; };
        applyCeoSessionsPayload = (payload) => payload.active_session_id || "";
        clearCeoSessionSnapshotCache = () => {};
        closeCeoWs = () => {};
        resetCeoSessionState = () => {};
        clearCeoComposerDraft = () => {};
        clearCeoBulkSelection = () => { this.__clearBulkSelectionCalls = (this.__clearBulkSelectionCalls || 0) + 1; S.ceoSelectedSessionIds = new Set(); };
        showToast = (payload) => { this.__lastToast = payload; };
        renderCeoSessions = () => {};
        syncCeoSessionActions = () => {};
        syncCeoPrimaryButton = () => {};
        `,
        __context
    );

    await requestDeleteSelectedCeoSessions();
    await __context.__capturedConfirm.onConfirm({ checked: true });

    assert.equal(bulkDeleteCalls, 1);
    assert.deepEqual(receivedDeleteSessionIds, ["web:1", "web:2"]);
    assert.deepEqual(receivedDeletePayload, { delete_task_records: true });
    assert.equal(__context.__lastToast.title, "删除完成");
});
