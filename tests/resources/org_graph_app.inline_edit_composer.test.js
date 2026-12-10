const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 编辑历史消息：气泡位置多出一只独立输入框，底部输入区原样保留；
// 快照重建换了消息节点后，同一个编辑器要能挂回新气泡。
const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubClassList {
    constructor() {
        this.set = new Set();
    }
    add(name) { this.set.add(name); }
    remove(name) { this.set.delete(name); }
    contains(name) { return this.set.has(name); }
    toggle(name, force) {
        if (force === undefined) {
            if (this.set.has(name)) this.set.delete(name);
            else this.set.add(name);
            return this.set.has(name);
        }
        if (force) this.set.add(name);
        else this.set.delete(name);
        return !!force;
    }
}

class StubNode {
    constructor(tag = "div") {
        this.tagName = String(tag).toUpperCase();
        this.children = [];
        this.parentNode = null;
        this.dataset = {};
        this.classList = new StubClassList();
        this.attributes = {};
        this._innerHTML = "";
        this.style = {};
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    get innerHTML() {
        return this._innerHTML;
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

    remove() {
        if (this.parentNode) this.parentNode.removeChild(this);
    }

    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null; }
    addEventListener() {}
    querySelector() { return null; }
    querySelectorAll() { return []; }
    closest() { return null; }
}

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() { super(); this.dataset = {}; this.classList = new StubClassList(); }
    setAttribute() {}
    removeAttribute() {}
    addEventListener() {}
    querySelector() { return null; }
    querySelectorAll() { return []; }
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
            createElement: (tag) => new StubNode(tag),
            addEventListener: () => {},
            body: new StubNode("body"),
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
        `${APP_CODE}\nthis.__testExports = { S, U, buildCeoInlineEditorMarkup, mountCeoInlineEditor, exitCeoEditResendMode };`,
        context
    );
    context.syncCeoPrimaryButton = () => {};
    return context.__testExports;
}

function newState(api) {
    api.S.ceoEditResend = {
        sessionId: "web:s1",
        turnId: "t1",
        text: "原文",
        uploads: [],
        uploadBusy: false,
        editorEl: null,
        rowEl: null,
        messageEl: null,
        panelHomes: null,
    };
}

test("行内编辑器标记包含文本框、附件与脑/权限按钮，且不复制底部输入框的 id", () => {
    const api = loadApp();
    const markup = api.buildCeoInlineEditorMarkup();
    assert.match(markup, /data-ceo-inline-input/);
    assert.match(markup, /id="ceo-inline-edit-input"/);
    assert.match(markup, /data-ceo-inline-send/);
    assert.match(markup, /data-ceo-inline-brain/);
    assert.match(markup, /data-ceo-inline-attach/);
    assert.match(markup, /data-ceo-inline-risk/);
    assert.match(markup, /data-ceo-inline-file/);
    assert.doesNotMatch(markup, /id="ceo-input"/);
    assert.doesNotMatch(markup, /data-ceo-copy/);
});

test("编辑器挂进气泡，且底部输入区的草稿保持不动", () => {
    const api = loadApp();
    api.U.ceoInput = { value: "底部草稿" };
    newState(api);
    const message = new StubNode("div");
    message.classList.add("message");

    assert.equal(api.mountCeoInlineEditor(message), true);
    assert.equal(message.children.length, 1);
    const editor = message.children[0];
    assert.match(String(editor.className || ""), /ceo-inline-edit/);
    assert.equal(message.classList.contains("is-inline-editing"), true);
    assert.equal(api.U.ceoInput.value, "底部草稿");

    // 快照重建换了消息节点：同一个编辑器挂到新节点，旧节点不残留。
    const nextMessage = new StubNode("div");
    nextMessage.classList.add("message");
    api.S.ceoEditResend.messageEl = null;
    assert.equal(api.mountCeoInlineEditor(nextMessage), true);
    assert.equal(nextMessage.children[0], editor);
    assert.equal(message.children.length, 0);

    api.exitCeoEditResendMode({});
    assert.equal(api.S.ceoEditResend, null);
    assert.equal(nextMessage.classList.contains("is-inline-editing"), false);
    assert.equal(nextMessage.children.length, 0);
    assert.equal(api.U.ceoInput.value, "底部草稿");
});
