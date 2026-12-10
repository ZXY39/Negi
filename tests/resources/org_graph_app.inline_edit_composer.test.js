const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 编辑历史消息时输入区整块搬到气泡位置，取消/发送后按原位置放回；
// 快照重建换了消息节点后，要按 turn_id 找回新气泡再挂回去。
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubClassList {
    constructor() {
        this.set = new Set();
    }
    add(name) { this.set.add(name); }
    remove(name) { this.set.delete(name); }
    contains(name) { return this.set.has(name); }
}

class StubNode {
    constructor(tag = "div") {
        this.tagName = String(tag).toUpperCase();
        this.children = [];
        this.parentNode = null;
        this.dataset = {};
        this.classList = new StubClassList();
    }

    appendChild(child) {
        if (child.parentNode) child.parentNode.removeChild(child);
        this.children.push(child);
        child.parentNode = this;
        return child;
    }

    removeChild(child) {
        const index = this.children.indexOf(child);
        if (index >= 0) {
            this.children.splice(index, 1);
            child.parentNode = null;
        }
        return child;
    }

    insertBefore(child, reference) {
        if (child.parentNode) child.parentNode.removeChild(child);
        const index = this.children.indexOf(reference);
        if (index < 0) this.children.push(child);
        else this.children.splice(index, 0, child);
        child.parentNode = this;
        return child;
    }

    get nextSibling() {
        if (!this.parentNode) return null;
        const siblings = this.parentNode.children;
        return siblings[siblings.indexOf(this) + 1] || null;
    }

    closest(selector) {
        const className = String(selector || "").replace(/^\./, "");
        let node = this;
        while (node) {
            if (selector.startsWith(".") && node.classList.contains(className)) return node;
            node = node.parentNode;
        }
        return null;
    }

    querySelectorAll(selector) {
        const attr = /^\[data-([a-z0-9-]+)\]$/i.exec(String(selector || ""));
        const key = attr ? attr[1].replace(/-([a-z])/g, (_, ch) => ch.toUpperCase()) : "";
        const found = [];
        const walk = (node) => {
            for (const child of node.children) {
                if (attr && Object.prototype.hasOwnProperty.call(child.dataset || {}, key)) found.push(child);
                walk(child);
            }
        };
        walk(this);
        return found;
    }

    addEventListener() {}
    focus() {}
}

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.className = "";
        this.hidden = false;
        this.innerHTML = "";
        this.textContent = "";
        this.children = [];
        this.dataset = {};
        this.attributes = {};
        this.style = {};
        this.classList = new StubClassList();
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    appendChild(child) { this.children.push(child); return child; }
    addEventListener() {}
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
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = { S, U, mountCeoInlineEditComposer, restoreCeoInlineEditComposer, remountCeoInlineEditComposer };`,
        context
    );
    return context.__testExports;
}

function buildFixture() {
    const api = loadApp();
    const wrapper = new StubNode("div");
    const area = new StubNode("div");
    area.classList.add("chat-input-area");
    const sibling = new StubNode("div");
    wrapper.appendChild(area);
    wrapper.appendChild(sibling);
    api.U.ceoInput = { closest: (selector) => area.closest(selector), focus() {} };
    return { api, wrapper, area, sibling };
}

test("编辑模式把输入区挂进气泡，取消后回到原位置并保留后续兄弟节点", () => {
    const { api, wrapper, area, sibling } = buildFixture();
    api.S.ceoEditResend = { sessionId: "web:s1", turnId: "t1", prevDraft: null, composerHome: null, messageEl: null };
    const message = new StubNode("div");
    message.classList.add("message");

    assert.equal(api.mountCeoInlineEditComposer(message), true);
    assert.equal(area.parentNode, message);
    assert.equal(message.classList.contains("is-inline-editing"), true);
    assert.equal(area.classList.contains("is-inline-edit"), true);
    assert.equal(api.S.ceoEditResend.composerHome.parent, wrapper);
    assert.equal(api.S.ceoEditResend.composerHome.nextSibling, sibling);

    api.restoreCeoInlineEditComposer();
    assert.equal(area.parentNode, wrapper);
    assert.deepEqual(wrapper.children, [area, sibling]);
    assert.equal(message.classList.contains("is-inline-editing"), false);
    assert.equal(area.classList.contains("is-inline-edit"), false);
});

test("快照重建后按 turn_id 把输入区挂回新的气泡节点", () => {
    const { api, wrapper, area } = buildFixture();
    const feed = new StubNode("div");
    feed.classList.add("chat-feed");
    const message = new StubNode("div");
    message.classList.add("message");
    const button = new StubNode("button");
    button.dataset.ceoEditResend = "t9";
    message.appendChild(button);
    feed.appendChild(message);
    api.U.ceoFeed = feed;
    api.S.ceoEditResend = {
        sessionId: "web:s1",
        turnId: "t9",
        prevDraft: null,
        composerHome: { parent: wrapper, nextSibling: null },
        messageEl: null,
    };

    assert.equal(api.remountCeoInlineEditComposer(), true);
    assert.equal(area.parentNode, message);
    assert.equal(message.classList.contains("is-inline-editing"), true);

    api.S.ceoEditResend.messageEl = null;
    api.S.ceoEditResend.turnId = "missing";
    assert.equal(api.remountCeoInlineEditComposer(), false);
});
