const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const APP_CODE = readFrontendSources(["app"]).join("\n");

const ORDER_KEY = "g3ku.ui.ceo.session-order.v1";
const PIN_KEY = "g3ku.ui.ceo.session-pin.v1";
const CHANNEL_ORDER_KEY = "g3ku.ui.ceo.channel-order.v1";

const {
    StubElement,
    StubHTMLElement,
    StubDocument,
    StubHTMLButtonElement,
    StubHTMLInputElement,
    StubHTMLTextAreaElement,
    StubHTMLSelectElement,
} = require("./support/frontend_stub.js");

function loadApp(seedStorage = {}) {
    const store = new Map(Object.entries(seedStorage));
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
            getItem: (key) => (store.has(key) ? store.get(key) : null),
            setItem: (key, value) => store.set(key, String(value)),
            removeItem: (key) => store.delete(key),
        },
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
        `${APP_CODE}\nthis.__testExports = { S, U, sortCeoSessionsByTime, sortChannelGroupItems, renderCeoSessionCard, ceoSessionDragEnabled, setCeoSessionDragActive, beginCeoSessionCardDrag, ceoSessionDragSourceId, updateCeoSessionCardDropTarget, ensureCeoSessionDropPlaceholder, clearCeoSessionDragDecorations, restoreCeoSessionDragState, finishCeoSessionCardDrag, finishCeoChannelSessionDrag, cancelCeoSessionCardDrag, setCeoSessionOrder, readStoredCeoSessionOrder, readStoredCeoSessionPin, toggleCeoSessionPin, ceoSessionPinRank, setCeoChannelOrder, readStoredCeoChannelOrder, normalizeCeoChannelGroups };`,
        context
    );
    vm.runInContext(
        `
        renderCeoSessions = () => { this.__renderCalls = (this.__renderCalls || 0) + 1; };
        showToast = () => {};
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
        __store: store,
    };
}

const session = (id, createdAt) => ({
    session_id: id,
    title: id,
    preview_text: "",
    created_at: createdAt,
    session_family: "local",
});

const LOCAL = [
    session("web:first", "2026-04-01T10:00:00+08:00"),
    session("web:middle", "2026-04-02T10:00:00+08:00"),
    session("web:newest", "2026-04-03T10:00:00+08:00"),
];

const idsOf = (items) => items.map((item) => item.session_id);

// 拖动状态机的新形状：sessionId + 作用域 + 落点锚点。本地与渠道共用一个状态对象。
const dragState = (overrides = {}) => ({
    sessionId: "web:first",
    scope: "local",
    groupId: "",
    from: 0,
    dropIndex: null,
    anchorExists: false,
    anchorPinned: false,
    pinZone: false,
    ...overrides,
});

test("落位把手动顺序写入列表：第一项拖到第二项之前得到 [middle, first, newest]", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];
    app.S.ceoSessionOrder = idsOf(LOCAL);
    app.S.ceoSessionDrag = dragState({ dropIndex: 2, anchorExists: true });

    app.finishCeoSessionCardDrag({ preventDefault() {} });

    assert.deepEqual(Array.from(app.S.ceoSessionOrder), ["web:middle", "web:first", "web:newest"]);
    // 落位后源数组立刻按新手顺排好，不等下一次快照。
    assert.deepEqual(Array.from(app.S.ceoLocalSessions.map((item) => item.session_id)), ["web:middle", "web:first", "web:newest"]);
    assert.equal(app.__context.__renderCalls, 1);
    assert.equal(app.S.ceoSessionDrag, null);
});

test("拖到末尾按越过自身补位：第一项拖到列表尾得到 [middle, newest, first]", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];
    app.S.ceoSessionOrder = idsOf(LOCAL);
    app.S.ceoSessionDrag = dragState({ dropIndex: 3 });

    app.finishCeoSessionCardDrag({ preventDefault() {} });

    assert.deepEqual(Array.from(app.S.ceoSessionOrder), ["web:middle", "web:newest", "web:first"]);
});

test("拖回原位不写顺序、不重绘", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];
    app.S.ceoSessionOrder = idsOf(LOCAL);
    app.S.ceoSessionDrag = dragState({ dropIndex: 1, anchorExists: true });

    app.finishCeoSessionCardDrag({ preventDefault() {} });

    assert.deepEqual(Array.from(app.S.ceoSessionOrder), ["web:first", "web:middle", "web:newest"]);
    assert.equal(app.__context.__renderCalls, undefined);
    assert.equal(app.__store.get(ORDER_KEY), undefined);
});

test("手动位次优先，未编号的新会话浮在手动区之上", () => {
    const app = loadApp();
    app.S.ceoSessionOrder = ["web:first", "web:newest"];

    const sorted = app.sortCeoSessionsByTime([...LOCAL]);

    // middle 没有位次 → 置顶；first 位次在前，尽管时间上更旧。
    assert.deepEqual(Array.from(idsOf(sorted)), ["web:middle", "web:first", "web:newest"]);
});

test("顺序写入 localStorage，启动时读回；脏数据退化为空顺序", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];
    app.S.ceoSessionOrder = idsOf(LOCAL);
    app.S.ceoSessionDrag = dragState({ sessionId: "web:newest", from: 2, dropIndex: 0, anchorExists: true });

    app.finishCeoSessionCardDrag({ preventDefault() {} });

    assert.equal(app.__store.get(ORDER_KEY), '["web:newest","web:first","web:middle"]');

    const restored = loadApp({ [ORDER_KEY]: app.__store.get(ORDER_KEY) });
    assert.deepEqual(Array.from(restored.readStoredCeoSessionOrder()), ["web:newest", "web:first", "web:middle"]);

    const broken = loadApp({ [ORDER_KEY]: "{not json" });
    assert.deepEqual(Array.from(broken.readStoredCeoSessionOrder()), []);
});

test("本地卡片带 draggable、会话序号与置顶归属标记，批量模式不带", () => {
    const app = loadApp();
    const item = session("web:1", "2026-04-01T10:00:00+08:00");

    const localHtml = app.renderCeoSessionCard(item, { allowActions: true, index: 1 });
    assert.match(localHtml, /draggable="true"/);
    assert.match(localHtml, /data-ceo-session-index="1"/);
    assert.match(localHtml, /data-ceo-session-pinned="0"/);
    // 本地卡片有置顶菜单项。
    assert.match(localHtml, /data-session-pin="web:1"/);

    app.S.ceoBulkMode = true;
    assert.equal(app.ceoSessionDragEnabled(), false);
    const bulkHtml = app.renderCeoSessionCard(item, { allowActions: true, index: 1 });
    assert.doesNotMatch(bulkHtml, /draggable="true"/);
    assert.doesNotMatch(bulkHtml, /data-ceo-session-index=/);
});

test("渠道卡片只在所属分组内可拖：带组 id 与组内序号，不含置顶菜单", () => {
    const app = loadApp();
    app.S.ceoSessionTab = "channel";
    assert.equal(app.ceoSessionDragEnabled(), true);
    const item = session("ext:1", "2026-04-01T10:00:00+08:00");

    const channelHtml = app.renderCeoSessionCard(item, { allowActions: true, index: 0, channelGroup: "qq:1" });
    assert.match(channelHtml, /draggable="true"/);
    assert.match(channelHtml, /data-ceo-channel-group="qq:1"/);
    assert.match(channelHtml, /data-ceo-channel-index="0"/);
    assert.doesNotMatch(channelHtml, /data-ceo-session-index=/);
    assert.doesNotMatch(channelHtml, /data-session-pin=/);
});

test("未开始的拖动（状态缺失）不改变顺序", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];

    app.finishCeoSessionCardDrag({ preventDefault() {} });

    assert.deepEqual(Array.from(app.S.ceoSessionOrder), []);
    assert.equal(app.__context.__renderCalls, undefined);
});

// ---- 置顶 -----------------------------------------------------------------

test("置顶块整体压在手动区之上，块内按置顶位次；取消置顶后回到手动区", () => {
    const app = loadApp();
    app.S.ceoSessionPinned = ["web:first"];
    app.S.ceoSessionOrder = ["web:newest", "web:middle", "web:first"];

    assert.deepEqual(Array.from(idsOf(app.sortCeoSessionsByTime([...LOCAL]))), ["web:first", "web:newest", "web:middle"]);

    app.S.ceoSessionPinned = ["web:first", "web:newest"];
    assert.deepEqual(Array.from(idsOf(app.sortCeoSessionsByTime([...LOCAL]))), ["web:first", "web:newest", "web:middle"]);

    app.S.ceoSessionPinned = [];
    assert.deepEqual(Array.from(idsOf(app.sortCeoSessionsByTime([...LOCAL]))), ["web:newest", "web:middle", "web:first"]);
});

test("菜单置顶写 localStorage 并立刻重排；再点一次取消置顶", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];
    app.S.ceoSessionOrder = idsOf(LOCAL);

    app.toggleCeoSessionPin("web:first");

    assert.deepEqual(Array.from(app.S.ceoSessionPinned), ["web:first"]);
    assert.equal(app.__store.get(PIN_KEY), '["web:first"]');
    assert.deepEqual(Array.from(app.S.ceoLocalSessions.map((item) => item.session_id)), ["web:first", "web:middle", "web:newest"]);
    assert.match(app.renderCeoSessionCard(LOCAL[0], { allowActions: true, index: 0 }), /data-session-pin-state="1"/);
    assert.match(app.renderCeoSessionCard(LOCAL[0], { allowActions: true, index: 0 }), /取消置顶/);

    app.toggleCeoSessionPin("web:first");

    assert.deepEqual(Array.from(app.S.ceoSessionPinned), []);
    assert.equal(app.__store.get(PIN_KEY), "[]");
    assert.match(app.renderCeoSessionCard(LOCAL[0], { allowActions: true, index: 0 }), /data-session-pin-state="0"/);

    const restored = loadApp({ [PIN_KEY]: '["web:middle"]' });
    assert.deepEqual(Array.from(restored.readStoredCeoSessionPin()), ["web:middle"]);
    const broken = loadApp({ [PIN_KEY]: "{oops" });
    assert.deepEqual(Array.from(broken.readStoredCeoSessionPin()), []);
});

test("拖到置顶落点区＝置顶并排到最上方；置顶卡拖进非置顶区＝取消置顶", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];
    app.S.ceoSessionOrder = idsOf(LOCAL);
    app.S.ceoSessionDrag = dragState({ sessionId: "web:newest", from: 2, pinZone: true });

    app.finishCeoSessionCardDrag({ preventDefault() {} });

    assert.deepEqual(Array.from(app.S.ceoSessionPinned), ["web:newest"]);
    assert.deepEqual(Array.from(app.S.ceoLocalSessions.map((item) => item.session_id)), ["web:newest", "web:first", "web:middle"]);

    // 第二张也拖进置顶区 → 排到最上方。
    app.S.ceoSessionDrag = dragState({ sessionId: "web:middle", from: 2, pinZone: true });
    app.finishCeoSessionCardDrag({ preventDefault() {} });
    assert.deepEqual(Array.from(app.S.ceoSessionPinned), ["web:middle", "web:newest"]);

    // 置顶卡落到非置顶卡上 → 取消置顶，落点按锚点算。
    app.S.ceoSessionDrag = dragState({ sessionId: "web:middle", from: 0, dropIndex: 2, anchorExists: true, anchorPinned: false });
    app.finishCeoSessionCardDrag({ preventDefault() {} });
    assert.deepEqual(Array.from(app.S.ceoSessionPinned), ["web:newest"]);
    assert.deepEqual(Array.from(app.S.ceoLocalSessions.map((item) => item.session_id)), ["web:newest", "web:middle", "web:first"]);
});

test("非置顶卡落到置顶卡上＝加入置顶块（落点跟着锚点走）", () => {
    const app = loadApp();
    app.S.ceoSessionPinned = ["web:first"];
    app.S.ceoSessionOrder = ["web:first", "web:middle", "web:newest"];
    app.S.ceoLocalSessions = app.sortCeoSessionsByTime([...LOCAL]);
    app.S.ceoSessionDrag = dragState({ sessionId: "web:newest", from: 2, dropIndex: 1, anchorExists: true, anchorPinned: true });

    app.finishCeoSessionCardDrag({ preventDefault() {} });

    assert.deepEqual(Array.from(app.S.ceoSessionPinned), ["web:first", "web:newest"]);
    assert.deepEqual(Array.from(app.S.ceoLocalSessions.map((item) => item.session_id)), ["web:first", "web:newest", "web:middle"]);
});

// ---- 渠道组内拖动 ---------------------------------------------------------

const channelSession = (id, chatType, updatedAt) => ({
    session_id: id,
    title: id,
    preview_text: "",
    chat_type: chatType,
    created_at: updatedAt,
    updated_at: updatedAt,
    session_family: "channel",
});

test("渠道会话能在自己的分组内重排，其它分组不动", () => {
    const app = loadApp();
    const groups = [
        { channel_id: "qq:1", label: "QQ 一号", items: [
            channelSession("ext:a", "dm", "2026-04-03T10:00:00+08:00"),
            channelSession("ext:b", "dm", "2026-04-02T10:00:00+08:00"),
            channelSession("ext:c", "group", "2026-04-01T10:00:00+08:00"),
        ] },
        { channel_id: "qq:2", label: "QQ 二号", items: [
            channelSession("ext:z", "dm", "2026-04-03T10:00:00+08:00"),
            channelSession("ext:y", "dm", "2026-04-02T10:00:00+08:00"),
        ] },
    ];
    app.S.ceoChannelGroups = app.normalizeCeoChannelGroups(groups);

    app.finishCeoChannelSessionDrag(dragState({
        sessionId: "ext:c", scope: "channel", groupId: "qq:1", from: 2, dropIndex: 0, anchorExists: true,
    }));

    assert.deepEqual(Array.from(app.S.ceoChannelGroups[0].items.map((item) => item.session_id)), ["ext:c", "ext:a", "ext:b"]);
    assert.deepEqual(Array.from(app.S.ceoChannelGroups[1].items.map((item) => item.session_id)), ["ext:z", "ext:y"]);
    assert.deepEqual(Array.from(app.S.ceoChannelOrder), ["ext:c", "ext:a", "ext:b", "ext:z", "ext:y"]);
    assert.equal(app.__store.get(CHANNEL_ORDER_KEY), '["ext:c","ext:a","ext:b","ext:z","ext:y"]');
    assert.equal(app.__context.__renderCalls, 1);

    const restored = loadApp({ [CHANNEL_ORDER_KEY]: app.__store.get(CHANNEL_ORDER_KEY) });
    assert.deepEqual(Array.from(restored.readStoredCeoChannelOrder()), ["ext:c", "ext:a", "ext:b", "ext:z", "ext:y"]);
});

test("渠道拖到自己原位不写位次、不重绘", () => {
    const app = loadApp();
    app.S.ceoChannelGroups = app.normalizeCeoChannelGroups([
        { channel_id: "qq:1", label: "QQ 一号", items: [
            channelSession("ext:a", "dm", "2026-04-03T10:00:00+08:00"),
            channelSession("ext:b", "dm", "2026-04-02T10:00:00+08:00"),
        ] },
    ]);

    app.finishCeoChannelSessionDrag(dragState({
        sessionId: "ext:a", scope: "channel", groupId: "qq:1", from: 0, dropIndex: 1, anchorExists: true,
    }));

    assert.deepEqual(Array.from(app.S.ceoChannelOrder), []);
    assert.equal(app.__store.get(CHANNEL_ORDER_KEY), undefined);
    assert.equal(app.__context.__renderCalls, undefined);
});

test("已置顶的会话拖动时不再出现置顶落点区", () => {
    const app = loadApp();
    const classList = {
        _set: new Set(),
        add(name) { this._set.add(name); },
        remove(name) { this._set.delete(name); },
        toggle(name, on) { if (on) this._set.add(name); else this._set.delete(name); },
        contains(name) { return this._set.has(name); },
    };
    app.U.ceoSessionPinZone = { hidden: true, classList };
    app.S.ceoSessionTab = "local";
    app.S.ceoSessionPinned = ["web:first"];

    app.setCeoSessionDragActive(true, "web:middle");
    assert.equal(app.U.ceoSessionPinZone.hidden, false, "普通会话拖动要看到落点区");

    app.setCeoSessionDragActive(true, "web:first");
    assert.equal(app.U.ceoSessionPinZone.hidden, true, "已置顶的会话不再给置顶落点");

    app.setCeoSessionDragActive(false);
    assert.equal(app.U.ceoSessionPinZone.hidden, true);
});

test("拖动载荷允许两侧落点：effectAllowed=all（列表要 move、对话区要 link）", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = [...LOCAL];
    app.S.ceoSessionTab = "local";

    // 拖动起点要落在列表容器里，否则 beginCeoSessionCardDrag 第一道就返回。
    app.U.ceoSessionList = { querySelectorAll: () => [], classList: { remove() {} } };
    const card = {
        dataset: { ceoSessionDrag: "web:middle", ceoSessionIndex: "1", ceoSessionPinned: "0" },
        classList: { add() {}, remove() {} },
    };
    const target = new (require("./support/frontend_stub.js").StubElement)();
    target.closest = () => card;
    const transfer = { effectAllowed: "uninitialized", setData() {} };

    app.beginCeoSessionCardDrag({ target, dataTransfer: transfer });

    // 只声明 move 时，对话区那句 dropEffect="link" 会被判成"不能放"，drop 直接不触发。
    assert.equal(transfer.effectAllowed, "all");
    assert.equal(app.S.ceoSessionDrag.sessionId, "web:middle");
    assert.equal(app.S.ceoSessionDrag.scope, "local");
});

test("拖动源可从拖动载荷回读：拖动状态被抢先清掉也认得出是谁被拖", () => {
    const app = loadApp();
    app.S.ceoSessionDrag = null;
    const event = { dataTransfer: { getData: () => "web:newest" } };
    assert.equal(app.ceoSessionDragSourceId(event), "web:newest");

    app.S.ceoSessionDrag = { sessionId: "web:first" };
    assert.equal(app.ceoSessionDragSourceId(event), "web:first");

    app.S.ceoSessionDrag = null;
    assert.equal(app.ceoSessionDragSourceId({ dataTransfer: { getData() { throw new Error("denied"); } } }), "");
    assert.equal(app.ceoSessionDragSourceId({}), "");
});

// ---- 落点占位卡：拖动时在卡片缝隙里空出一格，而不是给被覆盖卡描边 ----

function eachDropNode(root, visit) {
    for (const child of root.children || []) {
        visit(child);
        eachDropNode(child, visit);
    }
}

function makeDropList(children = []) {
    const list = new StubHTMLElement("DIV");
    list.className = "ceo-session-list";
    children.forEach((child) => list.appendChild(child));
    const collect = (selector) => {
        const found = [];
        eachDropNode(list, (node) => {
            const data = node.dataset || {};
            if (selector === "[data-ceo-session-index]" && data.ceoSessionIndex !== undefined) found.push(node);
            else if (selector === "[data-ceo-channel-index]" && data.ceoChannelIndex !== undefined) found.push(node);
            else if (selector === "[data-ceo-session-drop-placeholder]" && data.ceoSessionDropPlaceholder) found.push(node);
            else if (selector === "[data-ceo-session-drag]" && data.ceoSessionDrag) found.push(node);
            else if (selector === "[data-channel-group]" && data.channelGroup !== undefined) found.push(node);
        });
        return found;
    };
    list.querySelectorAll = (selector) => collect(selector);
    list.querySelector = (selector) => collect(selector)[0] || null;
    return list;
}

function makeDropCard(id, index, { top = 0, height = 60, pinned = false, groupId = "" } = {}) {
    const card = new StubHTMLElement("DIV");
    card.className = "ceo-session-card";
    card.dataset.ceoSessionDrag = id;
    card.dataset.ceoSessionPinned = pinned ? "1" : "0";
    if (groupId) {
        card.dataset.ceoChannelGroup = groupId;
        card.dataset.ceoChannelIndex = String(index);
    } else {
        card.dataset.ceoSessionIndex = String(index);
    }
    card.getBoundingClientRect = () => ({
        top,
        bottom: top + height,
        left: 0,
        right: 200,
        width: 200,
        height,
    });
    return card;
}

function makeDropGroup(groupId, cards) {
    const section = new StubHTMLElement("SECTION");
    section.dataset.channelGroup = groupId;
    const groupList = new StubHTMLElement("DIV");
    groupList.className = "ceo-session-group-list";
    cards.forEach((card) => groupList.appendChild(card));
    section.appendChild(groupList);
    section.querySelector = (selector) => (selector === ".ceo-session-group-list" ? groupList : null);
    return section;
}

const placeholderOf = (list) => list.children.find((node) => node.dataset?.ceoSessionDropPlaceholder) || null;

test("拖动落点：占位卡插进缝隙，被覆盖卡不再描边", () => {
    const app = loadApp();
    const first = makeDropCard("web:first", 0, { top: 0 });
    const second = makeDropCard("web:middle", 1, { top: 70 });
    const list = makeDropList([first, second]);
    app.U.ceoSessionList = list;
    app.S.ceoSessionDrag = dragState({ sessionId: "web:newest", from: 2, dropIndex: null, placeholderHeight: 64 });

    // 指针在第二张卡中点（100）上方、第一张中点（30）下方 → 落点在两张卡之间。
    app.updateCeoSessionCardDropTarget({ clientY: 80, preventDefault() {}, dataTransfer: null });

    const placeholder = placeholderOf(list);
    assert.ok(placeholder, "应该在缝隙里插入占位卡");
    assert.equal(placeholder.className, "ceo-session-drop-placeholder");
    assert.equal(placeholder.style.height, "64px");
    assert.equal(list.children[1], placeholder);
    assert.equal(list.children[2], second);
    assert.equal(first.classList.contains("is-drop-target"), false);
    assert.equal(second.classList.contains("is-drop-target"), false);
    assert.equal(app.S.ceoSessionDrag.dropIndex, 1);
    assert.equal(app.S.ceoSessionDrag.anchorSessionId, "web:middle");
});

test("拖动落点：指针越过最后一张卡时占位卡落到列表尾", () => {
    const app = loadApp();
    const first = makeDropCard("web:first", 0, { top: 0 });
    const second = makeDropCard("web:middle", 1, { top: 70 });
    const list = makeDropList([first, second]);
    app.U.ceoSessionList = list;
    app.S.ceoSessionDrag = dragState({ sessionId: "web:newest", from: 2, dropIndex: null, placeholderHeight: 52 });

    app.updateCeoSessionCardDropTarget({ clientY: 140, preventDefault() {}, dataTransfer: null });

    const placeholder = placeholderOf(list);
    assert.ok(placeholder);
    assert.equal(placeholder.style.height, "52px");
    assert.equal(list.children[list.children.length - 1], placeholder);
    assert.equal(app.S.ceoSessionDrag.dropIndex, 2);
});

test("拖动落点：同一目标重复划过不会叠出第二张占位卡", () => {
    const app = loadApp();
    const first = makeDropCard("web:first", 0, { top: 0 });
    const second = makeDropCard("web:middle", 1, { top: 70 });
    const list = makeDropList([first, second]);
    app.U.ceoSessionList = list;
    app.S.ceoSessionDrag = dragState({ sessionId: "web:newest", from: 2, dropIndex: null, placeholderHeight: 64 });

    const event = { clientY: 80, preventDefault() {}, dataTransfer: null };
    app.updateCeoSessionCardDropTarget(event);
    app.updateCeoSessionCardDropTarget(event);

    assert.equal(list.querySelectorAll("[data-ceo-session-drop-placeholder]").length, 1);
});

test("快照重建列表后按拖动状态补回占位卡与来源卡压暗", () => {
    const app = loadApp();
    const first = makeDropCard("web:first", 0, { top: 0 });
    const second = makeDropCard("web:middle", 1, { top: 70 });
    const list = makeDropList([]);
    app.U.ceoSessionList = list;
    app.S.ceoSessionDrag = dragState({
        sessionId: "web:newest",
        from: 2,
        dropIndex: 1,
        anchorExists: true,
        anchorSessionId: "web:middle",
        placeholderHeight: 64,
    });

    // 模拟快照帧整段重建：拖动态与占位都不在 DOM 里。
    list.appendChild(first);
    list.appendChild(second);
    app.restoreCeoSessionDragState();

    assert.equal(placeholderOf(list).style.height, "64px");
    assert.equal(list.children[1], placeholderOf(list));
    // 来源卡不在当前列表里时只补占位，不凭空造卡。
    assert.equal(list.querySelectorAll(".is-dragging").length, 0);
});

test("拖动落点：清装饰会移除占位卡", () => {
    const app = loadApp();
    const list = makeDropList([makeDropCard("web:first", 0, { top: 0 })]);
    app.U.ceoSessionList = list;
    app.S.ceoSessionDrag = { sessionId: "web:first" };
    app.ensureCeoSessionDropPlaceholder(list.children[0], 64);
    assert.ok(placeholderOf(list));

    app.clearCeoSessionDragDecorations();

    assert.equal(placeholderOf(list), null);
    assert.equal(list.classList.contains("is-drop-zone"), false);
});

test("拖动落点：渠道页签的占位卡只落在本组列表里", () => {
    const app = loadApp();
    const first = makeDropCard("qq:a", 0, { top: 0, groupId: "g1" });
    const second = makeDropCard("qq:b", 1, { top: 70, groupId: "g1" });
    const other = makeDropCard("qq:c", 0, { top: 140, groupId: "g2" });
    const groupOne = makeDropGroup("g1", [first, second]);
    const groupTwo = makeDropGroup("g2", [other]);
    const list = makeDropList([groupOne, groupTwo]);
    app.U.ceoSessionList = list;
    app.S.ceoSessionDrag = dragState({
        sessionId: "qq:a",
        scope: "channel",
        groupId: "g1",
        from: 0,
        dropIndex: null,
        placeholderHeight: 60,
    });

    app.updateCeoSessionCardDropTarget({ clientY: 80, preventDefault() {}, dataTransfer: null });

    const groupList = groupOne.children[0];
    assert.equal(groupList.children.length, 3);
    assert.equal(groupList.children[1].className, "ceo-session-drop-placeholder");
    assert.equal(groupList.children[2], second);
    assert.equal(app.S.ceoSessionDrag.dropIndex, 1);
});

test("拖动落点：指针落到别的渠道分组上方时不画占位、也不接受放置", () => {
    const app = loadApp();
    const first = makeDropCard("qq:a", 0, { top: 0, groupId: "g1" });
    const second = makeDropCard("qq:b", 1, { top: 70, groupId: "g1" });
    const other = makeDropCard("qq:c", 0, { top: 140, groupId: "g2" });
    const list = makeDropList([makeDropGroup("g1", [first, second]), makeDropGroup("g2", [other])]);
    app.U.ceoSessionList = list;
    const transfer = { dropEffect: "move" };
    app.S.ceoSessionDrag = dragState({
        sessionId: "qq:a",
        scope: "channel",
        groupId: "g1",
        from: 0,
        dropIndex: null,
        placeholderHeight: 60,
    });

    app.updateCeoSessionCardDropTarget({ clientY: 150, preventDefault() {}, dataTransfer: transfer });

    assert.equal(placeholderOf(list), null);
    assert.equal(app.S.ceoSessionDrag.dropIndex, null);
    assert.equal(transfer.dropEffect, "none");
});

test("拖动落点：本组最后一张卡下方时占位卡挂到本组列表末尾", () => {
    const app = loadApp();
    const first = makeDropCard("qq:a", 0, { top: 0, groupId: "g1" });
    const second = makeDropCard("qq:b", 1, { top: 70, groupId: "g1" });
    const other = makeDropCard("qq:c", 0, { top: 240, groupId: "g2" });
    const groupOne = makeDropGroup("g1", [first, second]);
    const list = makeDropList([groupOne, makeDropGroup("g2", [other])]);
    app.U.ceoSessionList = list;
    app.S.ceoSessionDrag = dragState({
        sessionId: "qq:a",
        scope: "channel",
        groupId: "g1",
        from: 0,
        dropIndex: null,
        placeholderHeight: 60,
    });

    // 150 在本组两张卡中点（30 / 100）之下，但还没进下一个分组（240 起）。
    app.updateCeoSessionCardDropTarget({ clientY: 150, preventDefault() {}, dataTransfer: null });

    const groupList = groupOne.children[0];
    assert.equal(groupList.children.length, 3);
    assert.equal(groupList.children[2].className, "ceo-session-drop-placeholder");
    assert.equal(app.S.ceoSessionDrag.dropIndex, 2);
});
