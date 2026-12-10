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

// 会话三点菜单的开态必须是数据态：运行中 ceo.sessions.patch 会整卡替换/整表重建，
// 开态只活在 DOM 里就会被补丁帧关掉。这里钉住三件事：
// 1) 渲染按 S.ceoSessionMenuOpenId 输出开态（hidden / is-open / aria-expanded）；
// 2) 开合入口写数据态，close 在 DOM 已被重建时也要清；
// 3) 会话被移出可见列表（含渠道折叠组）时剪掉，避免切回来自己弹开。

const APP_CODE = readFrontendSources(["app"]).join("\n");

class CardStub extends StubHTMLElement {
    constructor(sessionId) {
        super("DIV");
        this.dataset.ceoSessionCard = sessionId;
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
        `${APP_CODE}\nthis.__testExports = { S, U, renderCeoSessions, renderCeoSessionCard, applyCeoSessionPatch, sortCeoSessionsByTime, setCeoSessionMenuOpen, closeCeoSessionMenus };`,
        context
    );
    return { ...context.__testExports, __context: context };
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
    list.scrollTop = 0;
    list.scrollLeft = 0;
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

function seedLocalSessions(app, ids) {
    app.S.ceoLocalSessions = app.sortCeoSessionsByTime(ids.map((id) => session(id)));
    app.S.ceoSessions = [...app.S.ceoLocalSessions];
    app.S.activeSessionId = ids[0] || "";
    app.S.ceoSessionTab = "local";
    app.S.ceoSessionPanelExpanded = true;
    return app.S.ceoLocalSessions.map((item) => item.session_id);
}

test("渲染契约：开态命中时输出 is-open / aria-expanded / 去 hidden", () => {
    const app = loadApp();
    app.S.ceoSessionMenuOpenId = "web:a";

    const open = app.renderCeoSessionCard(session("web:a"), { allowActions: true, index: 0 });
    assert.match(open, /class="ceo-session-card[^"]*is-menu-open/, "卡片没标 is-menu-open");
    assert.match(open, /class="ceo-session-actions toolbar-dropdown is-open"/, "操作壳没标 is-open");
    assert.match(open, /aria-expanded="true"/, "trigger 的 aria-expanded 没跟着开态");
    assert.doesNotMatch(open, /class="toolbar-menu ceo-session-menu" role="menu" hidden/, "开态菜单仍带 hidden");

    const closed = app.renderCeoSessionCard(session("web:b"), { allowActions: true, index: 1 });
    assert.match(closed, /class="ceo-session-actions toolbar-dropdown"/);
    assert.doesNotMatch(closed, /is-open/, "关态卡片不该有 is-open");
    assert.match(closed, /aria-expanded="false"/);
    assert.match(closed, /class="toolbar-menu ceo-session-menu" role="menu" hidden/, "关态菜单必须 hidden");
});

test("closeCeoSessionMenus 清数据态（DOM 已被整表重建也清）", () => {
    const app = loadApp();
    app.S.ceoSessionMenuOpenId = "web:a";
    app.U.ceoSessionList = new StubHTMLElement("DIV");

    app.closeCeoSessionMenus();

    assert.equal(app.S.ceoSessionMenuOpenId, "", "DOM 里没有 shell 时 close 仍要清数据态");
});

test("setCeoSessionMenuOpen 写数据态，close 指定会话时清空", () => {
    const app = loadApp();
    seedLocalSessions(app, ["web:a", "web:b"]);
    installCards(app, ["web:a", "web:b"]);

    app.setCeoSessionMenuOpen("web:b", true);
    assert.equal(app.S.ceoSessionMenuOpenId, "web:b");

    app.setCeoSessionMenuOpen("web:b", false);
    assert.equal(app.S.ceoSessionMenuOpenId, "");
});

test("补丁整卡替换命中卡片时保留开态", () => {
    const app = loadApp();
    const ids = seedLocalSessions(app, ["web:a", "web:b"]);
    const { cards } = installCards(app, ids);
    const cardById = (id) => cards[ids.indexOf(id)];
    app.S.ceoSessionMenuOpenId = "web:b";

    app.applyCeoSessionPatch({ item: { session_id: "web:b", preview_text: "patched-preview" } });

    assert.equal(app.S.ceoSessionMenuOpenId, "web:b", "补丁改写了数据态");
    assert.equal(cardById("web:b")._replaced, true, "命中卡片没被替换");
    assert.match(cardById("web:b").replacedHtml, /ceo-session-actions toolbar-dropdown is-open/, "替换后的卡片丢了开态");
    assert.doesNotMatch(cardById("web:b").replacedHtml, /class="toolbar-menu ceo-session-menu" role="menu" hidden/);
});

test("会话移出可见列表后开态被剪掉", () => {
    const app = loadApp();
    seedLocalSessions(app, ["web:a"]);
    installCards(app, ["web:a"]);
    app.S.ceoSessionMenuOpenId = "web:gone";

    app.renderCeoSessions();

    assert.equal(app.S.ceoSessionMenuOpenId, "", "已不在列表里的会话不该保留开态");
});

test("仍在列表里的开态不被误清", () => {
    const app = loadApp();
    seedLocalSessions(app, ["web:a", "web:b"]);
    installCards(app, ["web:a", "web:b"]);
    app.S.ceoSessionMenuOpenId = "web:a";

    app.renderCeoSessions();

    assert.equal(app.S.ceoSessionMenuOpenId, "web:a", "可见会话的开态被误清");
});

test("渠道折叠组里的会话不算可见，开态被剪掉", () => {
    const app = loadApp();
    app.S.ceoSessionTab = "channel";
    app.S.ceoSessionPanelExpanded = true;
    app.S.ceoChannelGroups = [
        {
            channel_id: "g",
            label: "G",
            items: [{ ...session("china:g:1"), session_family: "channel" }],
        },
    ];
    app.S.ceoChannelCollapsed = ["g"];
    installCards(app, []);
    app.S.ceoSessionMenuOpenId = "china:g:1";

    app.renderCeoSessions();

    assert.equal(app.S.ceoSessionMenuOpenId, "", "折叠组里的会话开态应被剪掉");
});
