const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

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

function loadApp({ getSessionLinks, putSessionLinks, storedSort = null } = {}) {
    const document = new StubDocument();
    for (const id of [
        "ceo-session-link-backdrop",
        "ceo-session-link-dialog",
        "ceo-session-link-tabs",
        "ceo-session-link-sort",
        "ceo-session-link-list",
        "ceo-session-link-error",
        "ceo-session-link-save-btn",
        "ceo-session-link-close-btn",
        "ceo-session-link-btn",
        "ceo-session-link-btn-count",
        "ceo-session-linked-backdrop",
        "ceo-session-linked-dialog",
        "ceo-session-linked-list",
        "ceo-session-linked-error",
        "ceo-session-linked-save-btn",
        "ceo-session-linked-manage-btn",
        "ceo-session-linked-close-btn",
    ]) {
        document._byId[id] = new StubHTMLElement("DIV");
    }
    const storage = new Map();
    if (storedSort) storage.set("g3ku.ui.ceo.session-link-sort.v1", storedSort);
    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
        localStorage: {
            getItem: (key) => (storage.has(key) ? storage.get(key) : null),
            setItem: (key, value) => storage.set(key, String(value)),
            removeItem: (key) => storage.delete(key),
        },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document,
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
            getSessionLinks: getSessionLinks || (async () => ({ ok: true, linked: [] })),
            putSessionLinks: putSessionLinks || (async () => ({ ok: true, linked: [] })),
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
        `${APP_CODE}\nthis.__testExports = { S, U, renderCeoSessionCard, openCeoSessionLinkDialog, closeCeoSessionLinkDialog, saveCeoSessionLinks, renderCeoSessionLinkList, readCheckedSessionLinkIds, setCeoSessionLinkTab, setCeoSessionLinkSort, syncCeoSessionLinkSortButtons, ceoSessionLinkState, ceoSessionLinkDropAllowed, linkCeoSessionPair, handleCeoSessionLinkDrop, applyCeoSessionLinkSummary, syncCeoSessionLinkButton, syncCeoSessionLinkDraftFromDom, openCeoSessionLinkedDialog, closeCeoSessionLinkedDialog, saveCeoSessionLinkedChanges, renderCeoSessionLinkedList, ceoSessionLinkedState };`,
        context
    );
    vm.runInContext(
        `
        renderCeoSessions = () => {};
        syncCeoPrimaryButton = () => {};
        syncCeoComposerReadonlyState = () => {};
        syncCeoAttachButton = () => {};
        syncCeoCompressionDivider = () => {};
        showToast = () => {};
    `,
        context
    );
    return { ...context.__testExports, __context: context, __storage: storage };
}

const SESSIONS = [
    { session_id: "web:ceo-a", title: "甲", session_family: "local", created_at: "2026-11-01T00:00:00", updated_at: "2026-11-10T00:00:00" },
    { session_id: "web:ceo-b", title: "乙", session_family: "local", created_at: "2026-11-05T00:00:00", updated_at: "2026-11-08T00:00:00" },
    { session_id: "ext:qq-official:abc123", title: "QQ 群", session_family: "channel", created_at: "2026-11-02T00:00:00", updated_at: "2026-11-12T00:00:00" },
    { session_id: "internal:persona_photo", title: "隐藏", session_family: "local" },
];

test("session card menu carries the link action", () => {
    const { renderCeoSessionCard } = loadApp();
    const html = renderCeoSessionCard(SESSIONS[0], { allowActions: true });
    assert.ok(html.includes('data-session-link="web:ceo-a"'));
    assert.ok(html.includes("关联其他会话"));
});

test("link dialog defaults to local tab, prechecks linked, excludes self/internal", async () => {
    const { S, U, openCeoSessionLinkDialog, ceoSessionLinkState } = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: ["web:ceo-b"] }),
    });
    S.ceoSessions = SESSIONS;
    await openCeoSessionLinkDialog("web:ceo-a");
    assert.deepEqual(ceoSessionLinkState.linked, ["web:ceo-b"]);
    assert.equal(ceoSessionLinkState.tab, "local");
    assert.equal(U.ceoSessionLinkBackdrop.hidden, false);
    const html = String(U.ceoSessionLinkList.innerHTML);
    assert.ok(html.includes('data-link-session-id="web:ceo-b"'));
    assert.ok(!html.includes('data-link-session-id="web:ceo-a"'));
    assert.ok(!html.includes("internal:persona_photo"));
    // Channel rows live behind the channel tab, not in the local projection.
    assert.ok(!html.includes("ext:qq-official"));
    const checkedB = html.match(/data-link-session-id="web:ceo-b"[^>]*checked/);
    assert.ok(checkedB, "linked peer must be prechecked");
});

test("link rows carry the model-facing short id when the API supplies it", async () => {
    const { S, U, openCeoSessionLinkDialog, setCeoSessionLinkTab } = loadApp({
        getSessionLinks: async () => ({
            ok: true,
            linked: ["web:ceo-b"],
            short_ids: { "web:ceo-b": "bbbb2222", "ext:qq-official:abc123": "abc12345" },
        }),
    });
    S.ceoSessions = SESSIONS;
    await openCeoSessionLinkDialog("web:ceo-a");
    let html = String(U.ceoSessionLinkList.innerHTML);
    assert.ok(html.includes(">bbbb2222</span>"), "local row shows its short id");
    assert.equal(html.split("ceo-session-link-short-id").length - 1, 1, "only rows with an id get a tag");
    U.ceoSessionLinkList.querySelectorAll = () => [];
    setCeoSessionLinkTab("channel");
    html = String(U.ceoSessionLinkList.innerHTML);
    assert.ok(html.includes(">abc12345</span>"), "channel row shows its short id too");
});

test("channel tab shows channel rows with bridge label; draft survives tab switches", async () => {
    const calls = [];
    const { S, U, openCeoSessionLinkDialog, setCeoSessionLinkTab, saveCeoSessionLinks, ceoSessionLinkState } = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: [] }),
        putSessionLinks: async (id, links) => {
            calls.push([id, [...links].sort()]);
            return { ok: true, linked: links };
        },
    });
    S.ceoSessions = SESSIONS;
    await openCeoSessionLinkDialog("web:ceo-a");
    const tabPressed = {};
    U.ceoSessionLinkTabs.querySelectorAll = () => [
        { getAttribute: () => "local", setAttribute: (k, v) => { tabPressed.local = v; } },
        { getAttribute: () => "channel", setAttribute: (k, v) => { tabPressed.channel = v; } },
    ];
    // Check a local row, switch to channel, check a channel row, switch back.
    U.ceoSessionLinkList.querySelectorAll = () => [
        { checked: true, getAttribute: () => "web:ceo-b" },
    ];
    setCeoSessionLinkTab("channel");
    assert.deepEqual(tabPressed, { local: "false", channel: "true" });
    let html = String(U.ceoSessionLinkList.innerHTML);
    assert.ok(html.includes('data-link-session-id="ext:qq-official:abc123"'));
    assert.ok(html.includes(">QQ</span>"), "channel row carries the bridge label");
    assert.ok(!html.includes('data-link-session-id="web:ceo-b"'), "local rows hidden on channel tab");
    U.ceoSessionLinkList.querySelectorAll = () => [
        { checked: true, getAttribute: () => "ext:qq-official:abc123" },
    ];
    setCeoSessionLinkTab("local");
    html = String(U.ceoSessionLinkList.innerHTML);
    assert.ok(html.match(/data-link-session-id="web:ceo-b"[^>]*checked/), "local draft preserved");
    assert.deepEqual([...ceoSessionLinkState.draft].sort(), ["ext:qq-official:abc123", "web:ceo-b"]);
    // Save sends the union of both tabs' drafts.
    U.ceoSessionLinkList.querySelectorAll = () => [
        { checked: true, getAttribute: () => "web:ceo-b" },
    ];
    await saveCeoSessionLinks();
    assert.deepEqual(calls, [["web:ceo-a", ["ext:qq-official:abc123", "web:ceo-b"]]]);
});

test("channel tab tag prefers the channel group remark label", async () => {
    const { S, U, openCeoSessionLinkDialog, setCeoSessionLinkTab } = loadApp();
    S.ceoSessions = SESSIONS;
    // 分组标题由后端按备注解析（QQ 账号备注 / 桥接 token 备注优先）。
    S.ceoChannelGroups = [
        { channel_id: "ext:qq-official", label: "主号", items: [SESSIONS[2]] },
    ];
    await openCeoSessionLinkDialog("web:ceo-a");
    setCeoSessionLinkTab("channel");
    const html = String(U.ceoSessionLinkList.innerHTML);
    assert.ok(html.includes(">主号</span>"), "tag syncs with the channel remark");
    assert.ok(!html.includes(">QQ</span>"), "generic type label is not used when a remark exists");
});

test("save sends checked ids and closes the dialog", async () => {
    const calls = [];
    const { S, U, openCeoSessionLinkDialog, saveCeoSessionLinks, ceoSessionLinkState } = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: [] }),
        putSessionLinks: async (id, links) => {
            calls.push([id, links]);
            return { ok: true, linked: links };
        },
    });
    S.ceoSessions = SESSIONS;
    await openCeoSessionLinkDialog("web:ceo-a");
    U.ceoSessionLinkList.querySelectorAll = () => [
        { checked: true, getAttribute: () => "web:ceo-b" },
        { checked: false, getAttribute: () => "ext:qq-official:abc123" },
    ];
    await saveCeoSessionLinks();
    assert.equal(JSON.stringify(calls), JSON.stringify([["web:ceo-a", ["web:ceo-b"]]]));
    assert.equal(U.ceoSessionLinkBackdrop.hidden, true);
    assert.equal(JSON.stringify(ceoSessionLinkState.linked), JSON.stringify(["web:ceo-b"]));
});

test("save failure stays in the dialog with the rejection reason", async () => {
    const { S, U, openCeoSessionLinkDialog, saveCeoSessionLinks } = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: [] }),
        putSessionLinks: async () => {
            const error = new Error("HTTP 400");
            error.data = { reason: "session_not_linkable", target: "web:ceo-b" };
            throw error;
        },
    });
    S.ceoSessions = SESSIONS;
    await openCeoSessionLinkDialog("web:ceo-a");
    U.ceoSessionLinkList.querySelectorAll = () => [
        { checked: true, getAttribute: () => "web:ceo-b" },
    ];
    await saveCeoSessionLinks();
    assert.equal(U.ceoSessionLinkBackdrop.hidden, false);
    assert.equal(U.ceoSessionLinkError.hidden, false);
    assert.ok(String(U.ceoSessionLinkError.textContent).includes("session_not_linkable"));
    assert.ok(String(U.ceoSessionLinkError.textContent).includes("web:ceo-b"));
});

test("default sort is latest-active within each group", async () => {
    const { S, U, openCeoSessionLinkDialog } = loadApp();
    S.ceoSessions = SESSIONS;
    await openCeoSessionLinkDialog("web:ceo-owner");
    const html = String(U.ceoSessionLinkList.innerHTML);
    // A updated 11-10 > B updated 11-08, while created order is the opposite.
    assert.ok(html.indexOf('data-link-session-id="web:ceo-a"') < html.indexOf('data-link-session-id="web:ceo-b"'));
});

test("sort toggle reorders by created, keeps draft, persists preference", async () => {
    const { S, U, openCeoSessionLinkDialog, setCeoSessionLinkSort, ceoSessionLinkState, __storage } = loadApp();
    S.ceoSessions = SESSIONS;
    await openCeoSessionLinkDialog("web:ceo-owner");
    // Unsaved draft: A checked, B not.
    U.ceoSessionLinkList.querySelectorAll = () => [
        { checked: true, getAttribute: () => "web:ceo-a" },
        { checked: false, getAttribute: () => "web:ceo-b" },
    ];
    const pressed = {};
    U.ceoSessionLinkSort.querySelectorAll = () => [
        { getAttribute: () => "active", setAttribute: (k, v) => { pressed.active = v; } },
        { getAttribute: () => "created", setAttribute: (k, v) => { pressed.created = v; } },
    ];
    setCeoSessionLinkSort("created");
    assert.equal(ceoSessionLinkState.sort, "created");
    assert.equal(__storage.get("g3ku.ui.ceo.session-link-sort.v1"), "created");
    assert.deepEqual(pressed, { active: "false", created: "true" });
    const html = String(U.ceoSessionLinkList.innerHTML);
    // Created: B 11-05 > A 11-01.
    assert.ok(html.indexOf('data-link-session-id="web:ceo-b"') < html.indexOf('data-link-session-id="web:ceo-a"'));
    // Draft survived the re-render.
    const rowA = html.slice(html.indexOf('data-link-session-id="web:ceo-a"'));
    assert.ok(rowA.slice(0, 120).includes("checked"), "checked draft preserved across sort");
});

test("stored sort preference is restored on load", () => {
    const { ceoSessionLinkState } = loadApp({ storedSort: "created" });
    assert.equal(ceoSessionLinkState.sort, "created");
    const fresh = loadApp();
    assert.equal(fresh.ceoSessionLinkState.sort, "active");
});

// ---- 拖动会话卡到对话框＝关联两个会话（同一会话不能拖到自己身上） ----------

test("同一个会话不能作为关联落点：拖自己的卡片不给提示也不发请求", () => {
    const { S, ceoSessionLinkDropAllowed } = loadApp();
    S.activeSessionId = "web:ceo-a";
    assert.equal(ceoSessionLinkDropAllowed("web:ceo-a"), false);
    assert.equal(ceoSessionLinkDropAllowed(""), false);
    assert.equal(ceoSessionLinkDropAllowed("web:ceo-b"), true);
});

test("落点关联把新会话并进目标会话的关联集（先读后写，整集替换）", async () => {
    const calls = [];
    const { S, linkCeoSessionPair } = loadApp({
        getSessionLinks: async (id) => {
            calls.push(["get", id]);
            return { ok: true, linked: ["web:ceo-b"] };
        },
        putSessionLinks: async (id, links) => {
            calls.push(["put", id, links]);
            return { ok: true, linked: links, added: ["ext:qq-official:abc123"], removed: [] };
        },
    });
    S.ceoSessions = SESSIONS;

    await linkCeoSessionPair("ext:qq-official:abc123", "web:ceo-a");

    // vm 里建的数组与宿主的 Array 原型不同，深层比较走 JSON。
    assert.equal(JSON.stringify(calls), JSON.stringify([
        ["get", "web:ceo-a"],
        ["put", "web:ceo-a", ["web:ceo-b", "ext:qq-official:abc123"]],
    ]));
});

test("已关联的两个会话不重复写服务端", async () => {
    const calls = [];
    const { S, linkCeoSessionPair } = loadApp({
        getSessionLinks: async (id) => {
            calls.push(["get", id]);
            return { ok: true, linked: ["web:ceo-b"] };
        },
        putSessionLinks: async (id, links) => {
            calls.push(["put", id, links]);
            return { ok: true, linked: links };
        },
    });
    S.ceoSessions = SESSIONS;

    await linkCeoSessionPair("web:ceo-b", "web:ceo-a");

    assert.equal(JSON.stringify(calls), JSON.stringify([["get", "web:ceo-a"]]));
});

test("关联失败不把异常抛给拖拽落点，也不动会话目录", async () => {
    const { S, linkCeoSessionPair } = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: [] }),
        putSessionLinks: async () => {
            const error = new Error("request failed");
            error.data = { reason: "session_not_linkable", target: "ext:qq-official:abc123" };
            throw error;
        },
    });
    S.ceoSessions = SESSIONS;

    await linkCeoSessionPair("ext:qq-official:abc123", "web:ceo-a");

    // 失败不改变会话目录，也不抛给调用方（拖拽落点不能把回合打断）。
    assert.deepEqual(S.ceoSessions, SESSIONS);
});

// ---- 输入框旁边那颗「已关联会话」入口，以及弹窗顶部的已关联区 -----------------

test("只有当前会话真的有关联时，输入框旁边那颗图标才出现", () => {
    const { S, U, applyCeoSessionLinkSummary } = loadApp();
    S.activeSessionId = "web:ceo-a";

    applyCeoSessionLinkSummary("web:ceo-a", ["web:ceo-b", "ext:qq-official:abc123"]);
    assert.equal(U.ceoSessionLinkBtn.hidden, false);
    assert.equal(U.ceoSessionLinkBtnCount.textContent, "2");
    assert.equal(U.ceoSessionLinkBtnCount.hidden, false);
    assert.equal(U.ceoSessionLinkBtn.getAttribute("aria-label"), "已关联 2 个会话");

    applyCeoSessionLinkSummary("web:ceo-a", []);
    assert.equal(U.ceoSessionLinkBtn.hidden, true);
    assert.equal(U.ceoSessionLinkBtnCount.hidden, true);

    // 读数是按会话记的：换到别的会话时旧读数不算数。
    applyCeoSessionLinkSummary("web:ceo-b", ["web:ceo-a"]);
    assert.equal(U.ceoSessionLinkBtn.hidden, true);
});

test("已关联会话是独立窗口：开窗即列出对端，取消勾选后保存即解除关联", async () => {
    const puts = [];
    const { S, U, openCeoSessionLinkedDialog, saveCeoSessionLinkedChanges, ceoSessionLinkedState } = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: ["web:ceo-b"], short_ids: { "web:ceo-b": "a1b2c3d4" } }),
        putSessionLinks: async (id, links) => {
            puts.push([id, links]);
            return { ok: true, linked: links, added: [], removed: ["web:ceo-b"] };
        },
    });
    S.ceoSessions = SESSIONS;
    S.activeSessionId = "web:ceo-a";

    await openCeoSessionLinkedDialog("web:ceo-a");

    assert.equal(U.ceoSessionLinkedBackdrop.hidden, false, "独立窗口要打开");
    const html = String(U.ceoSessionLinkedList.innerHTML);
    assert.ok(html.includes('data-link-session-id="web:ceo-b"'));
    assert.match(html, /data-link-session-id="web:ceo-b"[^>]*checked/);
    assert.ok(html.includes("a1b2c3d4"), "窗里也带模型面短标识");
    // 开窗同时校准输入框旁边那颗图标（同一份读数的第二个消费者）。
    assert.equal(U.ceoSessionLinkBtn.hidden, false);

    // 取消勾选：窗口里的勾选框直接改草稿，保存只提交仍勾着的集合。
    ceoSessionLinkedState.draft.delete("web:ceo-b");
    await saveCeoSessionLinkedChanges();

    assert.equal(JSON.stringify(puts), JSON.stringify([["web:ceo-a", []]]));
    assert.match(String(U.ceoSessionLinkedList.innerHTML), /empty-state/);
    assert.equal(U.ceoSessionLinkBtn.hidden, true);
});

test("管理窗恢复原样：不再自带已关联区，只留候选列表；新窗口底部那颗键才通向它", () => {
    const fs = require("node:fs");
    const htmlFile = fs.readFileSync("g3ku/web/frontend/org_graph.html", "utf8");
    assert.ok(!htmlFile.includes("ceo-session-link-current"), "管理窗里不再有已关联区");
    assert.ok(htmlFile.includes('id="ceo-session-linked-dialog"'), "已关联独立窗口存在");
    assert.ok(htmlFile.includes('id="ceo-session-linked-manage-btn"'), "独立窗口底部有「关联其他会话」键");
    // 打开管理窗的既有入口（卡片 ⋯ 菜单）保持不动。
    const { renderCeoSessionCard } = loadApp();
    assert.ok(renderCeoSessionCard(SESSIONS[0], { allowActions: true }).includes('data-session-link="web:ceo-a"'));
});

test("关联途中先给一条进行中的 toast，结果出来再顶掉它", async () => {
    const seen = [];
    let releasePut;
    const app = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: [] }),
        putSessionLinks: async (id, links) => {
            await new Promise((resolve) => { releasePut = resolve; });
            return { ok: true, linked: links, added: ["web:ceo-b"] };
        },
    });
    app.__context.showToast = (payload) => seen.push({
        title: String(payload?.title || ""),
        spin: !!payload?.spin,
        persistent: !!payload?.persistent,
    });
    app.S.ceoSessions = SESSIONS;
    app.S.activeSessionId = "web:ceo-a";

    const inflight = app.linkCeoSessionPair("web:ceo-b", "web:ceo-a");
    await new Promise((resolve) => setTimeout(resolve, 0));

    // 请求还挂在 PUT 上时，屏幕上必须已经有一条转圈的进行中提示。
    assert.equal(seen.at(-1).title, "正在关联会话");
    assert.equal(seen.at(-1).spin, true);
    assert.equal(seen.at(-1).persistent, true);

    releasePut();
    await inflight;

    assert.equal(seen.at(-1).title, "会话已关联");
    assert.equal(seen.at(-1).spin, false);
});

test("拖到对话区：拖动状态已被清掉也照样按拖动载荷给回执", async () => {
    const toasts = [];
    const puts = [];
    const app = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: [] }),
        putSessionLinks: async (id, links) => {
            puts.push([id, links]);
            return { ok: true, linked: links, added: ["web:ceo-b"] };
        },
    });
    app.__context.showToast = (payload) => toasts.push(String(payload?.title || ""));
    app.S.ceoSessions = SESSIONS;
    app.S.activeSessionId = "web:ceo-a";
    app.S.ceoSessionDrag = null;

    app.handleCeoSessionLinkDrop({
        dataTransfer: { getData: () => "web:ceo-b" },
        preventDefault() {},
        stopPropagation() {},
    });
    await new Promise((resolve) => setTimeout(resolve, 0));

    assert.equal(toasts.at(-1), "会话已关联");
    assert.equal(JSON.stringify(puts), JSON.stringify([["web:ceo-a", ["web:ceo-b"]]]));
});

test("拖到对话区：自关联给劝阻、成功给回执，都不静默", async () => {
    const toasts = [];
    const app = loadApp({
        getSessionLinks: async () => ({ ok: true, linked: [] }),
        putSessionLinks: async (id, links) => ({ ok: true, linked: links, added: ["web:ceo-b"] }),
    });
    app.__context.showToast = (payload) => toasts.push(String(payload?.title || ""));
    app.S.ceoSessions = SESSIONS;
    app.S.activeSessionId = "web:ceo-a";

    app.S.ceoSessionDrag = { sessionId: "web:ceo-a", scope: "local", groupId: "", from: 0 };
    app.handleCeoSessionLinkDrop({ preventDefault() {}, stopPropagation() {} });
    assert.equal(toasts.at(-1), "无法关联");

    app.S.ceoSessionDrag = { sessionId: "web:ceo-b", scope: "local", groupId: "", from: 1 };
    app.handleCeoSessionLinkDrop({ preventDefault() {}, stopPropagation() {} });
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(toasts.at(-1), "会话已关联");
});
