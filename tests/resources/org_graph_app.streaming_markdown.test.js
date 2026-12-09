const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 流式正文：气泡车道在 ceo.reply.final 之前也要按 Markdown 渲染，不再先露原文。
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
        this.classList = {
            _set: new Set(),
            add(name) { this._set.add(name); },
            remove(name) { this._set.delete(name); },
            contains(name) { return this._set.has(name); },
            toggle(name, force) {
                if (force === undefined) {
                    if (this._set.has(name)) this._set.delete(name); else this._set.add(name);
                } else if (force) this._set.add(name); else this._set.delete(name);
            },
        };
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
            S, U, renderCeoLiveStreamTextIntoTurn,
        };`,
        context
    );
    return context.__testExports;
}

function makeStreamTurn(text) {
    const textEl = new StubHTMLElement();
    textEl.classList.add("pending");
    return {
        textEl,
        liveStreamText: text,
        lastExecutionTraceSummary: null,
        stickerSheetStreamTexts: [],
    };
}

test("renderCeoLiveStreamTextIntoTurn: 流式正文按 Markdown 实时渲染", () => {
    const { renderCeoLiveStreamTextIntoTurn } = loadApp();
    const turn = makeStreamTurn("## 要测的 seam\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n**结论**");
    renderCeoLiveStreamTextIntoTurn(turn);
    const html = String(turn.textEl.innerHTML);
    assert.ok(html.includes("<h2>要测的 seam</h2>"), html);
    assert.ok(html.includes("<table>"), html);
    assert.ok(html.includes("<strong>结论</strong>"), html);
    assert.equal(turn.textEl.classList.contains("markdown-content"), true);
    // 不再把原文标记摊在气泡里
    assert.equal(html.includes("## 要测的 seam"), false, html);
});
