const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 全局最大轮数弹窗的契约：只覆盖主/执行/检验三条车道；弹窗的保存只提交
// 这三条车道的 maxIterations（链与组保持服务端现状），草稿会话开着时同步轮数草稿。

const APP_CODE = readFrontendSources(["app"]).join("\n");

const sameJson = (actual, expected, message) => assert.equal(
    JSON.stringify(actual),
    JSON.stringify(expected),
    message,
);

function baseContext(elements = {}) {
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
            getElementById: (id) => elements[String(id)] || null,
            querySelector: () => null,
            querySelectorAll: () => [],
            createElement: () => ({ style: {} }),
            addEventListener: () => {},
            body: {},
        },
        Element: function Element() {},
        HTMLElement: function HTMLElement() {},
        HTMLInputElement: function HTMLInputElement() {},
        HTMLSelectElement: function HTMLSelectElement() {},
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => { callback(); return 1; },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
    };
}

function stubElement(extra = {}) {
    const classes = new Set();
    return {
        innerHTML: "",
        textContent: "",
        value: "",
        hidden: true,
        disabled: false,
        attributes: {},
        style: {},
        listeners: {},
        classList: {
            add: (name) => classes.add(name),
            remove: (name) => classes.delete(name),
            toggle: (name, force) => {
                const on = force === undefined ? !classes.has(name) : Boolean(force);
                if (on) classes.add(name); else classes.delete(name);
                return on;
            },
            contains: (name) => classes.has(name),
        },
        classes,
        setAttribute(name, value) { this.attributes[name] = value; },
        getAttribute(name) { return this.attributes[name]; },
        querySelector: () => null,
        querySelectorAll: () => [],
        addEventListener(type, handler) { (this.listeners[type] ||= []).push(handler); },
        replaceChildren(...nodes) {
            this.innerHTML = "";
            for (const node of nodes) this.appendChild(node);
        },
        appendChild() {},
        insertBefore() {},
        remove() {},
        closest: () => null,
        focus() {},
        getBoundingClientRect: () => ({ top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }),
        ...extra,
    };
}

function modelPageElements() {
    return {
        "sidebar-model-hint": stubElement(),
        "model-group-list": stubElement(),
        "model-group-create-btn": stubElement(),
        "model-group-backdrop": stubElement(),
        "model-group-dialog": stubElement(),
        "model-group-dialog-body": stubElement(),
        "model-group-close-btn": stubElement(),
        "model-group-title": stubElement(),
        "model-group-cancel-btn": stubElement(),
        "model-group-confirm-btn": stubElement(),
        "model-iterations-toggle-btn": stubElement(),
        "model-iterations-backdrop": stubElement(),
        "model-iterations-dialog": stubElement(),
        "model-iterations-dialog-body": stubElement(),
        "model-iterations-close-btn": stubElement(),
        "model-iterations-cancel-btn": stubElement(),
        "model-iterations-confirm-btn": stubElement(),
        "model-role-editors": stubElement(),
        "model-role-limits-bar": stubElement(),
        "model-roles-save-btn": stubElement(),
        "model-roles-cancel-btn": stubElement(),
        "model-search-input": stubElement(),
        "model-list": stubElement(),
    };
}

function catalogPayload() {
    return {
        catalog: [
            { key: "m_a", enabled: true, provider_model: "openai:model-a", context_window_tokens: 690000 },
        ],
        items: ["m_a"],
        roles: { ceo: ["m_a"], execution: ["m_a"], inspection: ["m_a"], memory: ["m_a"] },
        route_entries: {
            ceo: [{ type: "model", model_key: "m_a" }],
            execution: [{ type: "model", model_key: "m_a" }],
            inspection: [{ type: "model", model_key: "m_a" }],
            memory: [{ type: "model", model_key: "m_a" }],
        },
        load_balance_groups: {},
        roleIterations: { ceo: 40, execution: 16, inspection: 16, memory: 8 },
        roleConcurrency: { ceo: null, execution: null, inspection: null, memory: 1 },
    };
}

function loadModelPage(options = {}) {
    const elements = modelPageElements();
    const calls = [];
    const adopted = [];
    const failure = options.failWith ? String(options.failWith) : "";
    const context = baseContext(elements);
    context.window = context;
    vm.createContext(context);
    context.renderTaskSessionScope = () => {};
    context.ApiClient = {
        updateLlmRoutes: async (updates) => {
            calls.push(JSON.parse(JSON.stringify(updates)));
            if (failure) throw new Error(failure);
            return {
                routes: {},
                routeEntries: catalogPayload().route_entries,
                loadBalanceGroups: {},
                roleIterations: { ceo: null, execution: 16, inspection: 24, memory: 8 },
                roleConcurrency: { ceo: null, execution: null, inspection: null, memory: 1 },
            };
        },
    };
    context.adoptLlmModelCatalog = (payload) => adopted.push(payload);
    vm.runInContext(
        `${APP_CODE}\nthis.__exports = {
            S,
            applyModelCatalog,
            cloneRoleIterations,
            closeModelIterationsDialog,
            confirmModelIterationsDialog,
            modelIterationsDialogDirty,
            normalizeRoleIterations,
            openModelIterationsDialog,
            setModelIterationsDialogField,
            startModelRoleEditing,
        };`,
        context,
    );
    const app = context.__exports;
    app.applyModelCatalog(catalogPayload(), { preserveRoleDrafts: false });
    return { app, elements, calls, adopted };
}

test("弹窗只列主/执行/检验三条车道，值取自当前轮数", () => {
    const { app, elements } = loadModelPage();

    assert.equal(app.openModelIterationsDialog(), true);

    const dialog = app.S.modelCatalog.iterationsDialog;
    assert.equal(dialog.open, true);
    sameJson(dialog.values, { ceo: "40", execution: "16", inspection: "16" });

    const markup = elements["model-iterations-dialog-body"].innerHTML;
    assert.match(markup, /主Agent/);
    assert.match(markup, /执行Agent/);
    assert.match(markup, /检验Agent/);
    assert.match(markup, /data-iterations-dialog-scope="ceo"/);
    assert.match(markup, /data-iterations-dialog-scope="execution"/);
    assert.match(markup, /data-iterations-dialog-scope="inspection"/);
    assert.doesNotMatch(markup, /记忆Agent/);
    assert.doesNotMatch(markup, /data-iterations-dialog-scope="memory"/);
    assert.equal(elements["model-iterations-backdrop"].hidden, false);
    assert.equal(elements["model-iterations-backdrop"].classes.has("is-open"), true);
});

test("非法值被就地挡下，弹窗不关也不发请求", async () => {
    const { app, elements, calls } = loadModelPage();
    app.openModelIterationsDialog();

    app.setModelIterationsDialogField("ceo", "-2");
    assert.equal(await app.confirmModelIterationsDialog(), false);
    assert.match(app.S.modelCatalog.iterationsDialog.error, /不小于 -1 的整数/);

    app.setModelIterationsDialogField("ceo", "1.5");
    assert.equal(await app.confirmModelIterationsDialog(), false);
    assert.match(app.S.modelCatalog.iterationsDialog.error, /不小于 -1 的整数/);

    app.setModelIterationsDialogField("ceo", "abc");
    assert.equal(await app.confirmModelIterationsDialog(), false);
    assert.match(elements["model-iterations-dialog-body"].innerHTML, /不小于 -1 的整数/);

    assert.equal(calls.length, 0);
    assert.equal(app.S.modelCatalog.iterationsDialog.open, true);
});

test("保存只提交三条车道的 maxIterations，链与组不随请求发出", async () => {
    const { app, calls, adopted } = loadModelPage();
    app.openModelIterationsDialog();

    app.setModelIterationsDialogField("ceo", "-1");
    app.setModelIterationsDialogField("inspection", "24");

    assert.equal(await app.confirmModelIterationsDialog(), true);
    sameJson(calls[0], {
        ceo: { maxIterations: null },
        execution: { maxIterations: 16 },
        inspection: { maxIterations: 24 },
    });
    assert.equal(adopted.length, 1);
    assert.equal(app.S.modelCatalog.roleIterations.ceo, null);
    assert.equal(app.S.modelCatalog.roleIterations.inspection, 24);
    assert.equal(app.S.modelCatalog.iterationsDialog.open, false);
});

test("草稿会话开着时，保存后同步这三条车道的轮数草稿", async () => {
    const { app } = loadModelPage();
    app.startModelRoleEditing();
    app.openModelIterationsDialog();
    app.setModelIterationsDialogField("inspection", "24");

    assert.equal(await app.confirmModelIterationsDialog(), true);
    assert.equal(app.S.modelCatalog.roleIterationDrafts.ceo, null);
    assert.equal(app.S.modelCatalog.roleIterationDrafts.execution, 16);
    assert.equal(app.S.modelCatalog.roleIterationDrafts.inspection, 24);
});

test("保存失败时停在弹窗里并给出原因", async () => {
    const { app } = loadModelPage({ failWith: "boom" });
    app.openModelIterationsDialog();
    app.setModelIterationsDialogField("ceo", "10");

    assert.equal(await app.confirmModelIterationsDialog(), false);
    assert.equal(app.S.modelCatalog.iterationsDialog.open, true);
    assert.match(app.S.modelCatalog.iterationsDialog.error, /保存失败：boom/);
});

test("确认键只在内容改动后带重点色", () => {
    const { app, elements } = loadModelPage();
    const confirm = elements["model-iterations-confirm-btn"];

    app.openModelIterationsDialog();
    assert.equal(app.modelIterationsDialogDirty(), false);
    assert.equal(confirm.classes.has("is-dirty"), false);

    app.setModelIterationsDialogField("ceo", "10");
    assert.equal(app.modelIterationsDialogDirty(), true);
    assert.equal(confirm.classes.has("is-dirty"), true);

    app.setModelIterationsDialogField("ceo", "40");
    assert.equal(app.modelIterationsDialogDirty(), false);
    assert.equal(confirm.classes.has("is-dirty"), false);
});