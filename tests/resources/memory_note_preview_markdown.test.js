"use strict";

// 记忆管理页的「Note 预览」：note 正文是 Markdown，只读态按 Markdown 排版；
// 正文里的 note 句柄仍要能点开下一层，代码块里的句柄只是示例文字，不该变按钮。

const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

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
        ApiClient: { getActiveSessionId: () => "web:test", setActiveSessionId() {} },
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => { callback(); return 1; },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
    };
}

function load() {
    const context = baseContext();
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = { renderMemoryNoteBodyHtml };`,
        context,
    );
    return context.__testExports;
}

test("记忆页 Note 预览: 正文按 Markdown 渲染", () => {
    const { renderMemoryNoteBodyHtml } = load();
    const html = renderMemoryNoteBodyHtml("## 长渲染编排\n\n**是否根治**（同类覆盖面）\n\n- 甲");
    assert.ok(html.includes("<h2>长渲染编排</h2>"), html);
    assert.ok(html.includes("<strong>是否根治</strong>"), html);
    assert.ok(html.includes("<li>甲</li>"), html);
});

test("记忆页 Note 预览: 正文里的 note 句柄仍是可点 chip", () => {
    const { renderMemoryNoteBodyHtml } = load();
    const html = renderMemoryNoteBodyHtml("见 note:n0bfc7 与 ref:note_play_x 两处。");
    assert.ok(html.includes('data-memory-note-ref="n0bfc7"'), html);
    assert.ok(html.includes('data-memory-note-ref="note_play_x"'), html);
    assert.ok(html.includes("memory-note-ref-trigger"), html);
});

test("记忆页 Note 预览: 代码块里的句柄只是示例文字", () => {
    const { renderMemoryNoteBodyHtml } = load();
    const html = renderMemoryNoteBodyHtml("行内 `note:n0bfc7` 示例\n\n```\nref:note_play_x\n```");
    assert.equal(html.includes('data-memory-note-ref="n0bfc7"'), false, html);
    assert.equal(html.includes('data-memory-note-ref="note_play_x"'), false, html);
    assert.ok(html.includes("<code>note:n0bfc7</code>"), html);
});

test("记忆页 Note 预览: 空正文给占位", () => {
    const { renderMemoryNoteBodyHtml } = load();
    assert.ok(renderMemoryNoteBodyHtml("").includes("当前 note 没有正文"));
});
