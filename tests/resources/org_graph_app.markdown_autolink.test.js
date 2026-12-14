const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// Markdown 行内地址：模型回复与用户气泡里的裸网址 / 文件路径都要可点。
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

function loadApp() {
    const context = baseContext();
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = {
            S, U, renderInlineMarkdown, renderMarkdown, addCeoUserMessage, activeSessionId, openCeoPathLink,
            __context: globalThis,
        };`,
        context
    );
    return context.__testExports;
}

test("renderInlineMarkdown: 裸网页链接变成新标签打开的可点链接", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("看 https://example.com/a?b=1 这里");
    assert.ok(
        html.includes('<a href="https://example.com/a?b=1" target="_blank" rel="noreferrer noopener">https://example.com/a?b=1</a>'),
        html,
    );
});

test("renderInlineMarkdown: 绝对路径与相对路径变成可点路径", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("改 C:\\work\\a.py 和 g3ku/providers/fallback.py");
    assert.ok(html.includes('data-path-copy="C:\\work\\a.py"'), html);
    assert.ok(html.includes('data-path-copy="g3ku/providers/fallback.py"'), html);
    // 能打开就直接弹窗查看：路径链接走本地只读文件通道，并交给 media viewer。
    assert.ok(html.includes('data-path-open="1"'), html);
    assert.ok(html.includes("/api/ceo/local-file?"), html);
    assert.ok(html.includes('data-media-open="auto"'), html);
});

test("renderInlineMarkdown: 行内代码里的地址不链接化", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("改 `g3ku/web/app.js` 与 `https://example.com/x`");
    assert.ok(html.includes("<code>g3ku/web/app.js</code>"), html);
    assert.ok(html.includes("<code>https://example.com/x</code>"), html);
    assert.equal(html.includes('data-path-copy="g3ku/web/app.js"'), false, html);
    assert.equal(html.includes('href="https://example.com/x"'), false, html);
});

test("addCeoUserMessage: 用户气泡里的网址也可点", () => {
    const { U, S, addCeoUserMessage, activeSessionId } = loadApp();
    const feed = new StubHTMLElement();
    U.ceoFeed = feed;
    S.activeSessionId = "web:a";
    addCeoUserMessage("帮我打开 https://example.com/report 看一下");
    const el = feed.children[0];
    assert.ok(el && String(el.innerHTML).includes('href="https://example.com/report"'), el ? el.innerHTML : "no bubble");
});

test("openCeoPathLink: 文件可达时弹窗查看，不可达时回退复制", async () => {
    const api = loadApp();
    const opened = [];
    api.__context.openMediaAnchor = (options) => { opened.push(options); return true; };
    const link = {
        getAttribute: () => "/api/ceo/local-file?path=X",
        dataset: { pathCopy: "C:\\x\\a.py" },
    };
    api.__context.fetch = async () => ({ ok: true, body: { cancel() {} } });
    assert.equal(await api.openCeoPathLink(link), true);
    assert.equal(opened.length, 1);
    assert.equal(opened[0].url, "/api/ceo/local-file?path=X");
    assert.equal(opened[0].name, "a.py");

    // 不可达：回退复制并提示。
    const toasts = [];
    api.__context.showToast = (payload) => toasts.push(payload);
    api.__context.fetch = async () => ({ ok: false, body: { cancel() {} } });
    assert.equal(await api.openCeoPathLink(link), false);
    assert.equal(opened.length, 1);
    assert.equal(toasts.length, 1);
});

// 标点就是句子边界，不分全角半角：链接只包到标点前，标点与后面的正文留在外面。
// 全角标点不在 URL 的合法字符集里，模型写「见 https://x/a，然后…」时过去会把
// 逗号和整段中文一起吞进 href，点开跳到一条不存在的地址。
test("renderInlineMarkdown: 裸网址遇全角标点就地收尾", () => {
    const { renderInlineMarkdown } = loadApp();
    const cases = [
        ["详见 https://example.com/a，然后继续写点别的", "，然后继续写点别的"],
        ["见 https://example.com/a。下一句", "。下一句"],
        ["顿号 https://example.com/a、后面", "、后面"],
        ["分号 https://example.com/a；后面", "；后面"],
        ["问句 https://example.com/a？后面", "？后面"],
    ];
    for (const [source, tail] of cases) {
        const html = renderInlineMarkdown(source);
        assert.ok(html.includes('href="https://example.com/a"'), html);
        assert.ok(html.includes(tail), html);
        assert.equal(html.includes("https://example.com/a，"), false, html);
        assert.equal(html.includes("https://example.com/a。"), false, html);
        assert.equal(html.includes("https://example.com/a、"), false, html);
        assert.equal(html.includes("https://example.com/a；"), false, html);
        assert.equal(html.includes("https://example.com/a？"), false, html);
    }
});

test("renderInlineMarkdown: 半角标点紧跟中文时也切开", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("英文逗号 https://example.com/a,然后中文");
    assert.ok(html.includes('href="https://example.com/a"'), html);
    assert.ok(html.includes(",然后中文"), html);
    // 句末半角点仍按旧规则收尾，不吞进 href。
    const dotted = renderInlineMarkdown("句末 https://example.com/a.");
    assert.ok(dotted.includes('href="https://example.com/a"'), dotted);
});

test("renderInlineMarkdown: 本地路径遇全角标点就地收尾", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("路径 C:\\work\\a.txt，后面的话");
    assert.ok(html.includes('data-path-copy="C:\\work\\a.txt"'), html);
    assert.equal(html.includes("a.txt，"), false, html);
    assert.ok(html.includes("，后面的话"), html);
});

// 渲染占位符（私有区 U+E000）绝不能进链接：模型用 `\`` 嵌套反引号时 inline code 会被
// 切错，切错后的 `e:` + `\` + 占位符会被本地路径正则当成盘符路径吞进链接文本，页面上
// 显示成方块、复制路径也拿到假路径（会话 web:ceo-81a4fd000735 实案）。
test("renderInlineMarkdown: 渲染占位符不进入链接文本", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("前缀 `x \\`note:\\` y` 结尾");
    assert.equal(html.includes("\uE000"), false, html);
    assert.equal(html.includes("msg-path-link"), false, html);
});

test("renderInlineMarkdown: 裸网址不吞渲染占位符", () => {
    const { renderInlineMarkdown } = loadApp();
    const html = renderInlineMarkdown("见 https://example.com/\uE000 这里");
    assert.equal(html.includes("\uE000"), false, html);
});
