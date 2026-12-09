const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 图片附件：缩略图完整显示，不再在下面挂一行文件名/大小。
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.className = "";
        this.hidden = false;
        this.textContent = "";
        this.innerHTML = "";
        this.children = [];
        this.dataset = {};
        this.attributes = {};
        this.style = {};
        this.classList = { add() {}, remove() {}, contains() { return false; }, toggle() {} };
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    appendChild(child) { this.children.push(child); return child; }
    addEventListener() {}
}

function baseContext() {
    return {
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
            body: new StubHTMLElement(),
        },
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        ApiClient: {},
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => { callback(); return 1; },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
    };
}

function loadApp() {
    const context = baseContext();
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = {
            S, renderStructuredChatAttachmentCard, activeSessionId,
        };`,
        context
    );
    return context.__testExports;
}

test("图片附件卡片不再显示文件名条，文件名只留在可访问名里", () => {
    const { S, renderStructuredChatAttachmentCard } = loadApp();
    S.activeSessionId = "web:a";
    const html = renderStructuredChatAttachmentCard(
        { kind: "image", name: "image.png", path: "C:\\work\\image.png", size: 23654 },
        { sessionId: "web:a" },
    );
    assert.ok(html.includes("chat-attachment-image"), html);
    assert.equal(html.includes("chat-attachment-image-meta"), false, html);
    assert.equal(html.includes("chat-attachment-name"), false, html);
    assert.equal(html.includes("23.1 KB"), false, html);
    assert.ok(html.includes('data-media-name="image.png"'), html);
    assert.ok(html.includes('alt="image.png"'), html);
});
