const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 资源下拉浮层的落点规则：默认按下方剩余空间翻面；带
// data-resource-select-placement="top" 的下拉（表情包底栏）优先朝上开。
// 这里只测纯决策函数，DOM 应用部分走真机验收。

const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.tagName = "DIV";
        this.className = "";
        this.hidden = false;
        this.textContent = "";
        this.dataset = {};
        this.attributes = {};
        this.children = [];
        this.scrollTop = 0;
        this.scrollHeight = 0;
        this.clientHeight = 0;
        this._qs = {};
        this._qsAll = {};
        this.classList = {
            add: () => {},
            remove: () => {},
            contains: () => false,
            toggle: () => {},
        };
        this.style = {};
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector(selector) {
        return this._qs[selector] || null;
    }

    querySelectorAll(selector) {
        return this._qsAll[selector] || [];
    }

    getBoundingClientRect() {
        return { top: 0, height: 10 };
    }

    appendChild(child) {
        this.children.push(child);
        return child;
    }

    remove() {}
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
        },
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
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
}

function loadApi() {
    const context = baseContext();
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = { resolveResourceSelectMenuPlacement, RESOURCE_SELECT_PORTAL_GAP };`,
        context
    );
    return context.__testExports;
}

test("资源下拉浮层：下方放得下就往下开，放不下才翻到上方", () => {
    const api = loadApi();
    const gap = api.RESOURCE_SELECT_PORTAL_GAP;

    // 下方 400px，菜单 160px：往下。
    assert.equal(api.resolveResourceSelectMenuPlacement({
        top: 100,
        bottom: 400,
        menuHeight: 160,
        viewportHeight: 800,
    }), "bottom");

    // 下方只剩 60px、上方 500px：翻上去。
    assert.equal(api.resolveResourceSelectMenuPlacement({
        top: 500,
        bottom: 740,
        menuHeight: 160,
        viewportHeight: 800,
    }), "top");

    // 下方不够但上方更小：宁可在下方溢出，也不挤到更窄的一侧。
    assert.equal(api.resolveResourceSelectMenuPlacement({
        top: 30,
        bottom: 60,
        menuHeight: 160,
        viewportHeight: 220,
    }), "bottom");

    assert.ok(gap > 0);
});

test("资源下拉浮层：placement=top 优先朝上，上方放不下才落回下方", () => {
    const api = loadApi();

    assert.equal(api.resolveResourceSelectMenuPlacement({
        top: 500,
        bottom: 740,
        menuHeight: 160,
        viewportHeight: 800,
        placement: "top",
    }), "top");

    // 下方明明很宽，显式朝上的下拉仍往上。
    assert.equal(api.resolveResourceSelectMenuPlacement({
        top: 500,
        bottom: 520,
        menuHeight: 160,
        viewportHeight: 1200,
        placement: "top",
    }), "top");

    // 上方放不下：落回下方，不能把菜单顶出视口。
    assert.equal(api.resolveResourceSelectMenuPlacement({
        top: 120,
        bottom: 160,
        menuHeight: 160,
        viewportHeight: 800,
        placement: "top",
    }), "bottom");
});
