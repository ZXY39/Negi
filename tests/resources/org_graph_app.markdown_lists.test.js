const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_CODE = readFrontendSources(["app"]).join("\n");

// 聊天里的 markdown 列表按「连续条目行」成段：条目之间夹空行或正文段落时列表就地结束，
// 段落自己成段（2026-12-10 决定不再替模型兜底合并，也不替它把编号顺延）。
// 编号一律照抄模型写的起始号（<ol start>），模型写 1./1. 就如实显示成两段 1.。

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
        document: {
            getElementById: () => null,
            createElement: () => ({ style: {}, classList: { add() {}, remove() {} }, dataset: {}, setAttribute() {}, appendChild() {} }),
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener() {},
            documentElement: { setAttribute() {}, getAttribute: () => null, style: {}, classList: { add() {}, remove() {}, contains: () => false } },
            body: { appendChild() {}, removeChild() {}, classList: { add() {}, remove() {} } },
        },
        window: {},
        addEventListener() {},
        removeEventListener() {},
        matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
        requestAnimationFrame: (cb) => setTimeout(() => cb(Date.now()), 0),
        cancelAnimationFrame: () => {},
        getComputedStyle: () => ({ getPropertyValue: () => "" }),
        ResizeObserver: class { observe() {} disconnect() {} },
        IntersectionObserver: class { observe() {} disconnect() {} },
        MutationObserver: class { observe() {} disconnect() {} },
        Element: class {},
        HTMLElement: class {},
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}
        this.__t = { renderMarkdown };`,
        context,
    );
    return context.__t;
}

const app = loadApp();
const html = (value) => app.renderMarkdown(value);

test("整行加粗的小节标题不折进上一条列表项", () => {
    const out = html([
        "**① 托盘程序要不要也发工牌**",
        "",
        "- 纳入：以后换启动方式也杀不到它。",
        "- 代价：多改一处登记代码。",
        "",
        "**② 一条命令最多记录几个派生进程**",
        "",
        "- 这个数字决定什么：有多少个能被工具收掉。",
    ].join("\n"));

    // 标题必须是列表之外的独立段落，不能被缩进进 <li>
    assert.match(out, /<\/ul><p><strong>② 一条命令最多记录几个派生进程<\/strong><\/p><ul>/);
    assert.equal((out.match(/<ul>/g) || []).length, 2);
    assert.equal((out.match(/<li>(?:(?!<\/li>)[^])*?<strong>/g) || []).length, 0);
});

test("连续列表项照旧一项一行，段落与标题不会被吸进列表", () => {
    const out = html("1. 第一步\n2. 第二步\n\n以上是步骤。\n\n## 下一节");
    assert.match(out, /<ol><li>第一步<\/li><li>第二步<\/li><\/ol>/);
    assert.match(out, /<\/ol><p>以上是步骤。<\/p><h2>下一节<\/h2>/);
});

test("列表撞到标题就地结束，下一段的编号按模型写的续上", () => {
    const out = html("1. 甲\n\n## 分隔\n\n2. 乙");
    assert.equal((out.match(/<ol/g) || []).length, 2);
    assert.match(out, /<ol><li>甲<\/li><\/ol><h2>分隔<\/h2><ol start="2"><li>乙<\/li><\/ol>/);
});

test("空行断开的列表不再合并：正文自己成段，不折进条目", () => {
    const out = html("1. 甲\n\n甲正文。\n\n1. 乙\n\n乙正文。");
    assert.equal((out.match(/<ol>/g) || []).length, 2);
    assert.equal((out.match(/<li>(?:(?!<\/li>)[^])*?<p>/g) || []).length, 0);
    assert.match(out, /<ol><li>甲<\/li><\/ol><p>甲正文。<\/p><ol><li>乙<\/li><\/ol><p>乙正文。<\/p>/);
    // 每项都写 1. 时也不替模型重编号：各段各自从 1 开始，不补 start
    assert.doesNotMatch(out, /start=/);
});

test("有序列表照抄模型写的起始编号", () => {
    assert.match(html("2. 乙\n3. 丙"), /<ol start="2"><li>乙<\/li><li>丙<\/li><\/ol>/);
    assert.match(html("1. 甲\n2. 乙"), /<ol><li>甲<\/li><li>乙<\/li><\/ol>/);
});

test("项目符号列表同样按连续区间成段，正文不再折进条目", () => {
    const out = html("- 标题一\n\n说明一\n\n- 标题二\n\n说明二");
    assert.equal((out.match(/<ul>/g) || []).length, 2);
    assert.match(out, /<ul><li>标题一<\/li><\/ul><p>说明一<\/p><ul><li>标题二<\/li><\/ul><p>说明二<\/p>/);
});
