const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 代码段配对：后端按同一套规则保护代码区（不往里注入签名链接），前端必须用同一套
// 规则切 <code>，否则注入的签名 URL 会以字面文本摊在气泡里（web:ceo-0907d7122739 实案）。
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
        ApiClient: { getActiveSessionId: () => "web:test", setActiveSessionId() {} },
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
        `${APP_CODE}\nthis.__testExports = { renderInlineMarkdown, renderMarkdown };`,
        context
    );
    return context.__testExports;
}

test("双反引号代码段按 CommonMark 配对，不吞掉后面的正文", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("每行格式为 `` `id` | name | description ``；按代码注释（`tool_contract.py:725-730`）。");

    assert.ok(html.includes("<code> `id` | name | description </code>"), html);
    // 旧正则会把「；按代码注释（」整段吞进上一个 <code>，后面的行内代码就消失了。
    assert.ok(html.includes("；按代码注释（"), html);
    assert.ok(html.includes("<code>tool_contract.py:725-730</code>"), html);
});

test("单反引号代码段行为不变", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("改 `g3ku/web/app.js` 与 `https://example.com/x`");

    assert.ok(html.includes("<code>g3ku/web/app.js</code>"), html);
    assert.ok(html.includes("<code>https://example.com/x</code>"), html);
});

test("落单的反引号保持字面，不切出代码段", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("落单 ` 的反引号");

    assert.equal(html.includes("<code>"), false, html);
    assert.ok(html.includes("`"), html);
});

test("代码段不跨行", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("前 `a\nb` 后");

    assert.equal(html.includes("<code>"), false, html);
});

test("双反引号段之后的签名链接不落进 <code>", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown(
        "格式 `` `id` | name `` 见 /api/ceo/media/original?token=body.signature"
    );

    for (const code of html.match(/<code>[\s\S]*?<\/code>/g) || []) {
        assert.equal(code.includes("token="), false, code);
    }
    assert.ok(html.includes("/api/ceo/media/original?token=body.signature"), html);
});

test("落在代码段里的签名链接只按字面文本渲染，不解析成可点链接", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("`![x](/api/ceo/media/original?token=body.signature)`");

    assert.ok(html.includes("<code>"), html);
    assert.equal(/<a\s/.test(html), false, html);
});
