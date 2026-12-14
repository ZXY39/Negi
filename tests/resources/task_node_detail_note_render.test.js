"use strict";

// 「读取记忆」面板的正文：note 本身就是 Markdown（标题/列表/粗体/代码块），
// 面板内部要按 Markdown 排版，而不是把 `##`、`**` 原样印给用户。
// 复制按钮仍应复制 Markdown 原文：渲染丢掉的标记不能跟着丢。

const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_CODE = readFrontendSources(["app", "task_view"]).join("\n");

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
        `${APP_CODE}\nthis.__testExports = { renderNoteReadList, resolveTraceFieldCopyText };`,
        context,
    );
    return context.__testExports;
}

test("读取记忆面板: note 正文按 Markdown 渲染", () => {
    const { renderNoteReadList } = load();
    const body = "## 长渲染编排\n\n**是否根治**（同类覆盖面与残余缺口）\n\n- 甲\n- 乙";
    const html = renderNoteReadList([
        { ref: "n98e48", title: "长渲染编排", label: "n98e48：长渲染编排", body, failed: false },
    ]);
    assert.ok(html.includes("<h2>长渲染编排</h2>"), html);
    assert.ok(html.includes("<strong>是否根治</strong>"), html);
    assert.ok(html.includes("<li>甲</li>"), html);
    // 可见正文里不能再出现 Markdown 标记（原文只留在 data-copy-text 里）。
    const visible = html.slice(html.indexOf('data-empty-text="暂无内容">'));
    assert.equal(visible.includes("## 长渲染编排"), false, html);
    assert.equal(visible.includes("**是否根治**"), false, html);
});

test("读取记忆面板: 复制仍然拿 Markdown 原文", () => {
    const { renderNoteReadList } = load();
    const body = "## 长渲染编排\n\n**是否根治**（同类覆盖面与残余缺口）";
    const html = renderNoteReadList([
        { ref: "n98e48", title: "长渲染编排", label: "n98e48：长渲染编排", body, failed: false },
    ]);
    assert.ok(html.includes('data-copy-text="## 长渲染编排'), html);
    assert.ok(html.includes("**是否根治**"), html);
});

test("读取记忆面板: 读取失败的行保持纯文本", () => {
    const { renderNoteReadList } = load();
    const html = renderNoteReadList([
        { ref: "ndead1", title: "", label: "ndead1", body: "**note not found**", failed: true },
    ]);
    assert.ok(html.includes("**note not found**"), html);
    assert.equal(html.includes("<strong>note not found</strong>"), false, html);
});
