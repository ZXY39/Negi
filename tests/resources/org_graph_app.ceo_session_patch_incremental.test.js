const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");
const {
    StubElement,
    StubHTMLElement,
    StubDocument,
    StubHTMLButtonElement,
    StubHTMLInputElement,
} = require("./support/frontend_stub.js");

// ceo.sessions.patch 只重建命中的那张卡：其余卡片的展开状态、DOM 节点与列表滚动
// 位置必须原样保留。拖拽、多选、渠道分组排序仍回退整表重建。

const APP_CODE = readFrontendSources(["app"]).join("\n");

class CardStub extends StubHTMLElement {
    constructor(sessionId) {
        super("DIV");
        this.dataset.ceoSessionCard = sessionId;
        this.expanded = true;
        this.selected = false;
        this.active = false;
        this.replacedHtml = "";
        this._replaced = false;
    }

    set outerHTML(value) {
        this.replacedHtml = String(value);
        this._replaced = true;
    }

    get outerHTML() {
        return this.replacedHtml;
    }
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
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        HTMLInputElement: StubHTMLInputElement,
        URLSearchParams,
        URL,
        AbortController,
        ApiClient: { getActiveSessionId: () => "", setActiveSessionId: () => {} },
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
        `${APP_CODE}\nthis.__testExports = { S, U, renderCeoSessions, renderCeoSessionCard, applyCeoSessionPatch, sortCeoSessionsByTime };`,
        context
    );
    const originalRenderCard = context.__testExports.renderCeoSessionCard;
    const counts = { card: 0 };
    context.renderCeoSessionCard = (...args) => {
        counts.card += 1;
        return originalRenderCard(...args);
    };
    return { ...context.__testExports, __context: context, counts };
}

function session(id, preview = "") {
    return {
        session_id: id,
        title: id,
        preview_text: preview,
        created_at: "2026-04-01T10:00:00+08:00",
        session_family: "local",
    };
}

function installCards(app, ids) {
    const list = new StubHTMLElement("DIV");
    const cards = ids.map((id) => new CardStub(id));
    list.children = cards;
    list.scrollTop = 120;
    list.scrollLeft = 7;
    list.querySelector = (selector) => {
        const match = /data-ceo-session-card="([^"]+)"/.exec(String(selector || ""));
        if (!match) return null;
        return list.children.find((card) => card.dataset.ceoSessionCard === match[1]) || null;
    };
    list.querySelectorAll = (selector) => (
        String(selector || "").includes("data-ceo-session-card") ? [...list.children] : []
    );
    app.U.ceoSessionList = list;
    return { list, cards };
}

test("patch 只更新命中卡片，其余卡片的节点/展开状态与滚动位置保持", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = app.sortCeoSessionsByTime([
        session("web:a"),
        session("web:b"),
        session("web:c"),
    ]);
    app.S.ceoSessions = [...app.S.ceoLocalSessions];
    app.S.activeSessionId = "web:a";
    app.S.ceoSessionTab = "local";
    const ids = app.S.ceoLocalSessions.map((item) => item.session_id);
    const { list, cards } = installCards(app, ids);
    const cardById = (id) => cards[ids.indexOf(id)];
    cardById("web:a").selected = true;
    cardById("web:a").active = true;

    app.applyCeoSessionPatch({ item: { session_id: "web:b", preview_text: "patched-preview" } });

    assert.equal(app.counts.card, 1, "patch 重建了不止一张卡片");
    assert.equal(cardById("web:a")._replaced, false);
    assert.equal(cardById("web:a").expanded, true);
    assert.equal(cardById("web:a").selected, true, "非命中卡片的选中态被重建抹掉");
    assert.equal(cardById("web:a").active, true, "非命中卡片的 active 态被重建抹掉");
    assert.equal(cardById("web:c")._replaced, false);
    assert.equal(cardById("web:c").expanded, true);
    assert.equal(cardById("web:b")._replaced, true, "命中的卡片未被替换");
    assert.match(cardById("web:b").replacedHtml, /patched-preview/);
    assert.match(cardById("web:b").replacedHtml, /data-ceo-session-card="web:b"/);
    assert.deepEqual(list.children.map((card) => card.dataset.ceoSessionCard), ids);
    assert.equal(list.scrollTop, 120, "列表滚动位置被重建重置");
    assert.equal(list.scrollLeft, 7);
});

test("多选模式下回退整表重建", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = app.sortCeoSessionsByTime([session("web:a"), session("web:b")]);
    app.S.ceoSessions = [...app.S.ceoLocalSessions];
    app.S.activeSessionId = "web:a";
    app.S.ceoSessionTab = "local";
    app.S.ceoBulkMode = true;
    installCards(app, app.S.ceoLocalSessions.map((item) => item.session_id));

    app.applyCeoSessionPatch({ item: { session_id: "web:b", preview_text: "x" } });

    assert.equal(app.counts.card, 2, "多选模式应整表重建而不是单卡更新");
});

test("渠道分组排序回退整表重建", () => {
    const app = loadApp();
    app.S.ceoSessionTab = "channel";
    app.S.activeSessionId = "china:group:1";
    app.S.ceoChannelGroups = [
        {
            channel_id: "group",
            label: "Group",
            items: [
                { ...session("china:group:1"), session_family: "channel" },
                { ...session("china:group:2"), session_family: "channel" },
            ],
        },
    ];
    installCards(app, ["china:group:1", "china:group:2"]);

    app.applyCeoSessionPatch({ item: { session_id: "china:group:2", preview_text: "x", session_family: "channel" } });

    assert.equal(app.counts.card, 2, "渠道页签应整表重建");
});

test("补丁带来新会话时回退整表重建", () => {
    const app = loadApp();
    app.S.ceoLocalSessions = app.sortCeoSessionsByTime([session("web:a")]);
    app.S.ceoSessions = [...app.S.ceoLocalSessions];
    app.S.activeSessionId = "web:a";
    app.S.ceoSessionTab = "local";
    installCards(app, ["web:a"]);

    app.applyCeoSessionPatch({ item: { session_id: "web:new", preview_text: "new" } });

    assert.equal(app.counts.card, 2, "新增会话必须整表重建才能插入节点");
    assert.equal(app.S.ceoLocalSessions.length, 2);
});
