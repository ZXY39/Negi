const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const GOVERNANCE_PATH = "g3ku/web/frontend/org_graph_ceo_governance.js";
const GOVERNANCE_CODE = fs.readFileSync(GOVERNANCE_PATH, "utf8");

class StubClassList {
    constructor() {
        this.names = new Set();
    }

    add(name) { this.names.add(name); }
    remove(name) { this.names.delete(name); }
    contains(name) { return this.names.has(name); }

    toggle(name, on) {
        const next = on === undefined ? !this.names.has(name) : !!on;
        if (next) this.names.add(name);
        else this.names.delete(name);
        return next;
    }
}

class StubElement {
    constructor(id = "") {
        this.id = id;
        this.dataset = {};
        this.attrs = {};
        this.listeners = {};
        this.classList = new StubClassList();
        this.hidden = false;
        this.disabled = false;
        this.checked = false;
        this.textContent = "";
        this.innerHTML = "";
        this.value = "";
        this.parentElement = null;
        this.style = { setProperty() {} };
        this._children = [];
    }

    setAttribute(name, value) { this.attrs[name] = String(value); }
    getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
    focus() {}

    addEventListener(type, handler) {
        if (!this.listeners[type]) this.listeners[type] = [];
        this.listeners[type].push(handler);
    }

    dispatch(type, extra = {}) {
        const event = { type, target: this, stopPropagation() {}, ...extra };
        (this.listeners[type] || []).forEach((handler) => handler(event));
        return event;
    }

    closest(selector) {
        return selector === `#${this.id}` || selector === `.${this.id}` ? this : null;
    }

    querySelectorAll() { return []; }

    replaceChildren(...nodes) {
        this.innerHTML = "";
        this._children.length = 0;
        for (const node of nodes) {
            node.parentElement = this;
            this._children.push(node);
        }
    }
}

class StubBody {
    constructor() {
        this.children = [];
    }

    appendChild(node) {
        this.children.push(node);
        node.parentElement = this;
    }
}

class StubDocument {
    constructor(ids) {
        this.byId = new Map(ids.map((id) => [id, new StubElement(id)]));
        this.listeners = {};
        this.created = [];
        this.body = new StubBody();
    }

    getElementById(id) { return this.byId.get(id) || null; }
    createElement() { return new StubElement(); }
    querySelector() { return null; }
    querySelectorAll() { return []; }

    addEventListener(type, handler) {
        if (!this.listeners[type]) this.listeners[type] = [];
        this.listeners[type].push(handler);
    }

    dispatch(type, event = {}) {
        (this.listeners[type] || []).forEach((handler) => handler({ type, ...event }));
    }
}

function loadGovernance({ governanceItem, tools = [], extraIds = [] } = {}) {
    const panelIds = [
        "ceo-risk-btn",
        "ceo-risk-panel",
        "ceo-risk-approval-btn",
        "ceo-risk-approval-title",
        "ceo-risk-whitelist-btn",
        "ceo-risk-whitelist-hint",
        "ceo-risk-exec-settings-btn",
        "ceo-risk-mode-draft",
        "ceo-risk-mode-draft-text",
        "ceo-risk-mode-save-btn",
        "ceo-risk-sandbox-jail-title",
        "ceo-risk-sandbox-jail-hint",
        "ceo-approval-viewport",
    ];
    const document = new StubDocument([...panelIds, ...extraIds]);
    // 工具详情抽屉那两个节点：就地弹出这条车道要把它们搬到 body 上。
    const toolBackdrop = new StubElement("tool-detail-backdrop");
    const toolDrawer = new StubElement("tool-detail-panel");
    document.byId.set("tool-detail-backdrop", toolBackdrop);
    document.querySelector = (selector) => (selector === ".tool-detail-panel" ? toolDrawer : null);
    const calls = [];
    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval: () => 1,
        clearInterval: () => {},
        queueMicrotask,
        requestAnimationFrame: (callback) => { callback(); return 1; },
        cancelAnimationFrame: () => {},
        document,
        window: {},
        Element: StubElement,
        HTMLElement: StubElement,
        HTMLButtonElement: StubElement,
        HTMLInputElement: StubElement,
        HTMLTextAreaElement: StubElement,
        HTMLSelectElement: StubElement,
        CSS: { escape: (value) => String(value || "") },
        WebSocket: { OPEN: 1 },
        structuredClone: global.structuredClone,
        performance: { now: () => 0 },
        addEventListener() {},
        removeEventListener() {},
        S: { view: "ceo", ceoQueuedFollowUps: {}, ceoSessionHydrated: false, activeSessionId: "web:shared" },
        U: {},
        ApiClient: {
            getActiveSessionId: () => "web:shared",
            getToolGovernanceMode: async () => governanceItem,
            updateToolGovernanceMode: async (payload) => {
                calls.push({ api: "updateToolGovernanceMode", payload });
                return { ...(governanceItem || {}), ...(payload.enabled === false
                    ? { enabled: false, mode: "all_pass" }
                    : { enabled: true, mode: "conditional" }), whitelist_tools: payload.whitelistTools || governanceItem?.whitelist_tools || [] };
            },
            getTools: async () => { calls.push({ api: "getTools" }); return tools; },
            getExecCommandWhitelist: async () => ({ items: [], approval_wait_seconds: 120 }),
            listExecApprovals: async () => ({ items: [] }),
            getCeoPendingInterrupts: async () => [],
        },
        showToast: (options) => { calls.push({ api: "toast", options }); },
        openTool: (toolId) => { calls.push({ api: "openTool", toolId }); return Promise.resolve(); },
        switchView: (view) => { calls.push({ api: "switchView", view }); },
        canMutateCeoSessions: () => true,
        canCreateCeoSessions: () => true,
        canActivateCeoSessions: () => true,
        syncCeoPrimaryButton: () => {},
        sendCeoMessage: () => {},
        maybeDispatchQueuedCeoFollowUps: () => false,
        sendActiveCeoFollowUpsToRuntime: () => null,
        applyCeoState: () => {},
        resetCeoSessionState: () => {},
        activeSessionIsReadonly: () => false,
        activeSessionId: () => "web:shared",
        setDrawerOpen: () => {},
        esc: (value) => String(value || ""),
        displayRiskLabel: (value) => ({ low: "低风险", medium: "中风险", high: "高风险" })[value] || String(value),
        icons: () => {},
        __calls: calls,
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(GOVERNANCE_CODE, context);
    context.elements = document.byId;
    context.calls = calls;
    context.toolBackdrop = toolBackdrop;
    context.toolDrawer = toolDrawer;
    return context;
}

async function settle() {
    await new Promise((resolve) => setTimeout(resolve, 20));
}

// vm 里造出来的对象与宿主 prototype 不同，node:assert/strict 的 deepEqual 会报
// "same structure but not reference-equal"，先过一遍 JSON 归一。
function plain(value) {
    return JSON.parse(JSON.stringify(value));
}

test("风险面板按服务端档位渲染：审批开关亮着，条件放行才出现白名单入口", async () => {
    const ctx = loadGovernance({
        governanceItem: {
            enabled: true,
            mode: "conditional",
            whitelist_tools: ["content_search"],
            whitelist_customized: true,
            updated_at: "2026-10-25T00:00:00Z",
        },
    });
    assert.equal(ctx.elements.get("ceo-risk-panel").hidden, true, "面板默认不开");

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    assert.equal(ctx.elements.get("ceo-risk-panel").hidden, false);
    await settle();

    const approval = ctx.elements.get("ceo-risk-approval-btn");
    const title = ctx.elements.get("ceo-risk-approval-title");
    assert.equal(title.textContent, "中高风险工具审批已开启");
    assert.equal(approval.attrs["aria-pressed"], "true", "审批开着时开关要亮");
    assert.equal(ctx.elements.get("ceo-risk-whitelist-btn").hidden, false);
    assert.match(ctx.elements.get("ceo-risk-whitelist-hint").textContent, /1 项免审/);
    // 黄色指的是"这一档不拦任何工具调用"：条件放行下按钮不着色。
    assert.equal(ctx.elements.get("ceo-risk-btn").classList.contains("is-all-pass"), false);

    // 关掉审批只是草稿：真实档位没变，白名单入口与黄灯都还跟着服务端走。
    ctx.calls.length = 0;
    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: approval });
    await settle();
    assert.equal(title.textContent, "中高风险工具审批已关闭", "标题跟着这次选择");
    assert.equal(approval.attrs["aria-pressed"], "false", "开关与标题同步熄灭");
    assert.deepEqual(plain(ctx.calls.map((call) => call.payload)), []);
    assert.equal(ctx.elements.get("ceo-risk-whitelist-btn").hidden, false);
    assert.equal(ctx.elements.get("ceo-risk-btn").classList.contains("is-all-pass"), false);

    // 点「保存」才落库：全部放行那档没有免审名单可言，白名单入口收掉、按钮转黄。
    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: ctx.elements.get("ceo-risk-mode-save-btn") });
    await settle();
    const savedPayloads = ctx.calls
        .filter((call) => call.api === "updateToolGovernanceMode")
        .map((call) => call.payload);
    assert.deepEqual(plain(savedPayloads), [{ enabled: false }]);
    assert.equal(ctx.elements.get("ceo-risk-whitelist-btn").hidden, true);
    assert.equal(ctx.elements.get("ceo-risk-btn").classList.contains("is-all-pass"), true);
});

test("审批开关先落草稿，提示写清改后的效果，保存后才 toast 当前所有会话与任务全部放行", async () => {
    const ctx = loadGovernance({
        governanceItem: {
            enabled: true,
            mode: "conditional",
            whitelist_tools: ["content_search"],
            whitelist_customized: true,
        },
    });
    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();

    const approval = ctx.elements.get("ceo-risk-approval-btn");
    const draft = ctx.elements.get("ceo-risk-mode-draft");
    assert.equal(draft.hidden, true, "没动过审批开关就不该提示保存");

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: approval });
    await settle();

    assert.equal(ctx.calls.some((call) => call.api === "updateToolGovernanceMode"), false, "关审批不该偷偷提交");
    assert.equal(draft.hidden, false);
    assert.equal(
        ctx.elements.get("ceo-risk-mode-draft-text").textContent,
        "修改后，主 Agent 的 Tool 调用直接执行，不进审批，生效请点击「保存」。",
    );

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: ctx.elements.get("ceo-risk-mode-save-btn") });
    await settle();

    const saved = ctx.calls.find((call) => call.api === "updateToolGovernanceMode");
    assert.deepEqual(plain(saved.payload), { enabled: false });
    assert.equal(draft.hidden, true, "保存完提示收起");
    const toast = ctx.calls.find((call) => call.api === "toast" && call.options?.kind === "success");
    assert.match(toast.options.text, /当前所有会话以及任务中的工具调用将按「全部放行」执行/);
});

test("打开审批的草稿提示写白名单外逐条送审，保存后 toast 条件放行", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
    });
    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: ctx.elements.get("ceo-risk-approval-btn") });
    await settle();
    assert.equal(ctx.elements.get("ceo-risk-mode-draft").hidden, false);
    assert.equal(ctx.elements.get("ceo-risk-approval-title").textContent, "中高风险工具审批已开启");
    const draftText = ctx.elements.get("ceo-risk-mode-draft-text").textContent;
    assert.match(draftText, /修改后，白名单外的 Tool 调用逐条送审/);
    assert.match(draftText, /生效请点击「保存」/);
    assert.equal(ctx.calls.some((call) => call.api === "updateToolGovernanceMode"), false);

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: ctx.elements.get("ceo-risk-mode-save-btn") });
    await settle();

    const toast = ctx.calls.find((call) => call.api === "toast");
    assert.match(toast.options.text, /当前所有会话以及任务中的工具调用将按「条件放行」执行/);
});

test("再点一次审批开关回到已保存档位即撤销草稿，不提示保存也不提交", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: true, mode: "conditional", whitelist_tools: [], whitelist_customized: false },
    });
    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();

    const approval = ctx.elements.get("ceo-risk-approval-btn");
    const draft = ctx.elements.get("ceo-risk-mode-draft");
    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: approval });
    await settle();
    assert.equal(draft.hidden, false);

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: approval });
    await settle();
    assert.equal(draft.hidden, true);
    assert.equal(approval.attrs["aria-pressed"], "true");
    assert.equal(ctx.elements.get("ceo-risk-approval-title").textContent, "中高风险工具审批已开启");
    assert.equal(ctx.calls.some((call) => call.api === "updateToolGovernanceMode"), false);
});

test("审批开关行排在命令行风险拦截设置之前，不再有独立标题与两档按钮", () => {
    const html = fs.readFileSync("g3ku/web/frontend/org_graph.html", "utf8");
    const approvalAt = html.indexOf('id="ceo-risk-approval-btn"');
    const titleAt = html.indexOf('id="ceo-risk-approval-title"');
    const settingsAt = html.indexOf('id="ceo-risk-exec-settings-btn"');
    assert.ok(approvalAt > 0, "审批开关行不见了");
    assert.ok(approvalAt < settingsAt, "审批开关行要排在命令行风险拦截设置之前");
    assert.ok(titleAt > approvalAt && titleAt < settingsAt, "标题要在这行里、且仍在设置入口之前");
    assert.equal(html.includes('id="ceo-risk-mode-all"'), false, "两档按钮已换成开关");
    assert.equal(html.includes('id="ceo-risk-mode-note"'), false, "解释已并入未保存提示");
    const row = html.slice(approvalAt, settingsAt);
    assert.match(row, /ceo-risk-switch/, "这一行右边要有开关");
    assert.match(row, /ceo-risk-entry-title/, "标题在开关左边");
});

test("命令行风险拦截设置在会话页就地弹出 exec 工具详情", () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
    });
    ctx.elements.get("ceo-risk-btn").dispatch("click");
    assert.equal(ctx.elements.get("ceo-risk-panel").hidden, false);

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: ctx.elements.get("ceo-risk-exec-settings-btn") });
    assert.deepEqual(plain(ctx.calls.filter((call) => call.api === "openTool")), [{ api: "openTool", toolId: "exec" }]);
    // 不许再把操作员带到 Tool 页：抽屉自己搬到 body 上。
    assert.equal(ctx.calls.some((call) => call.api === "switchView"), false, "点了设置不该切视图");
    assert.equal(ctx.toolBackdrop.parentElement, ctx.document.body);
    assert.equal(ctx.toolDrawer.parentElement, ctx.document.body);
    assert.equal(ctx.elements.get("ceo-risk-panel").hidden, true);
});

test("风险按钮与语音按钮同尺寸，命令行设置入口留在面板里", () => {
    const css = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8");
    const iconRule = css.match(/#ceo-attach-btn svg,([^}]*)}/);
    assert.ok(iconRule, "composer 图标尺寸规则不见了");
    assert.match(iconRule[1], /#ceo-risk-btn svg/, "风险按钮的图标必须与附件/语音同一档尺寸");
    // 40px 控件档那条按 id 压过基础类，风险按钮与「已关联会话」那颗不登记进去就会长成基础类的 58px。
    const controlTier = css.match(/#ceo-context-usage-brain,\s*#ceo-attach-btn,\s*#ceo-voice-btn,\s*#ceo-risk-btn,\s*#ceo-session-link-btn \{([^}]*)}/);
    assert.ok(controlTier, "风险按钮/关联按钮没进输入区 40px 控件档");
    assert.match(controlTier[1], /width: 40px/);
    assert.match(controlTier[1], /height: 40px/);

    const html = fs.readFileSync("g3ku/web/frontend/org_graph.html", "utf8");
    const voiceAt = html.indexOf('id="ceo-voice-btn"');
    const riskAt = html.indexOf('id="ceo-risk-btn"');
    assert.ok(riskAt > voiceAt && riskAt - voiceAt < 400, "风险按钮要紧跟在语音按钮右边");
    const settingsAt = html.indexOf('id="ceo-risk-exec-settings-btn"');
    assert.ok(settingsAt > 0, "命令行风险拦截设置入口不见了");

    // 深色主题那条 .meta-tag blanket 会把风险色压成中性，两页与白名单弹窗都靠这几条恢复。
    assert.match(css, /\[data-theme="dark"\] \.meta-tag\.risk-low \{ color: #34d399; \}/);
    assert.match(css, /\[data-theme="dark"\] \.meta-tag\.risk-medium \{ color: #fbbf24; \}/);
    assert.match(css, /\[data-theme="dark"\] \.meta-tag\.risk-high \{ color: #f87171; \}/);
});

test("白名单弹窗按服务端名单画勾选，保存只提交勾上的那几项", async () => {
    const ctx = loadGovernance({
        governanceItem: {
            enabled: true,
            mode: "conditional",
            whitelist_tools: ["content_search"],
            whitelist_customized: false,
        },
        tools: [
            { tool_id: "content_search", display_name: "Content Search", risk_level: "low" },
            { tool_id: "exec", display_name: "Exec", risk_level: "high" },
        ],
        extraIds: [
            "ceo-risk-whitelist-backdrop",
            "ceo-risk-whitelist-dialog",
            "ceo-risk-whitelist-list",
            "ceo-risk-whitelist-save-btn",
        ],
    });
    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: ctx.elements.get("ceo-risk-whitelist-btn") });
    await settle();

    const list = ctx.elements.get("ceo-risk-whitelist-list");
    assert.equal(ctx.elements.get("ceo-risk-whitelist-backdrop").hidden, false);
    assert.match(list.innerHTML, /data-tool-id="content_search"[^>]*checked/);
    assert.doesNotMatch(list.innerHTML, /data-tool-id="exec"[^>]*checked/);
    assert.match(list.innerHTML, /高风险/);

    // 用户只勾回 exec：勾上的集合按 DOM 现状读，不是按打开时的名单。
    const checked = new StubElement("exec-input");
    checked.checked = true;
    checked.setAttribute("data-tool-id", "exec");
    const unchecked = new StubElement("search-input");
    unchecked.checked = false;
    unchecked.setAttribute("data-tool-id", "content_search");
    list.querySelectorAll = () => [checked, unchecked];

    ctx.calls.length = 0;
    ctx.elements.get("ceo-risk-whitelist-dialog").dispatch("click", {
        target: ctx.elements.get("ceo-risk-whitelist-save-btn"),
    });
    await settle();

    const saved = ctx.calls.find((call) => call.api === "updateToolGovernanceMode");
    assert.deepEqual(plain(saved.payload), { whitelistTools: ["exec"] });
    assert.equal(ctx.elements.get("ceo-risk-whitelist-backdrop").hidden, true);
});

test("点面板外面收起风险面板，点面板内部不收起", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
    });
    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    assert.equal(ctx.elements.get("ceo-risk-panel").hidden, false);

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: ctx.elements.get("ceo-risk-mode-conditional") });
    assert.equal(ctx.elements.get("ceo-risk-panel").hidden, false, "面板内的点击不该被收掉");

    ctx.document.dispatch("click", { target: new StubElement("ceo-feed") });
    assert.equal(ctx.elements.get("ceo-risk-panel").hidden, true);
});

function stubSandboxFetch(ctx, { mode, thirdParty, installState = "not_installed", sandbox = false, runsInJail }) {
    const state = { mode, sandbox };
    const patched = [];
    const jailed = () => (
        runsInJail !== undefined
            ? Boolean(runsInJail)
            : state.mode === "restricted" && state.sandbox && installState === "ready"
    );
    const item = () => ({
        session_id: "web:shared",
        trust: thirdParty ? "third_party_dm" : "owner",
        mode: state.mode,
        resolved_tier: state.mode === "restricted" ? (jailed() ? "jailed" : "limited") : "host_full",
        install_state: installState,
        unlock_required: true,
        sandbox_enabled: state.sandbox,
        sandbox_available: installState === "ready" || installState === "partial",
        sandbox_failed: state.sandbox && !jailed(),
        runs_in_jail: jailed(),
    });
    ctx.fetch = async (_url, options = {}) => {
        if (!options.method || options.method === "GET") {
            return { ok: true, json: async () => ({ ok: true, item: item() }) };
        }
        const body = JSON.parse(options.body);
        patched.push(body);
        if (body.unlock_password !== "live-test-pass") {
            return { ok: false, status: 403, json: async () => ({ detail: "unlock_password_invalid" }) };
        }
        state.mode = body.mode || state.mode;
        // 与后端一致：离开受限档时"进沙箱"的意图一并清掉。
        if (state.mode !== "restricted") state.sandbox = false;
        if (typeof body.sandbox === "boolean") state.sandbox = body.sandbox;
        return { ok: true, json: async () => ({ ok: true, item: item() }) };
    };
    return patched;
}

test("沙箱模式一行：行标题直接写状态，开关方向先弹二次确认", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    const patched = stubSandboxFetch(ctx, { mode: "unrestricted", thirdParty: false });
    const notified = [];
    let dialog = null;
    ctx.notifySandboxSessionModeChanged = (sessionId) => notified.push(sessionId);
    ctx.openConfirm = (options) => { dialog = options; };

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    const row = ctx.elements.get("ceo-risk-sandbox-btn");
    const title = ctx.elements.get("ceo-risk-sandbox-title");
    assert.equal(row.attrs["aria-pressed"], "true", "全权限开启时开关要亮");
    assert.equal(title.textContent, "全权限模式已开启");
    assert.equal(
        ctx.elements.get("ceo-risk-sandbox-jail-btn").hidden,
        true,
        "没装沙箱时没有沙箱按钮",
    );

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: row });
    await settle();
    assert.equal(dialog?.title, "进入受限模式？", "开关表达的是受限，不是沙箱");
    assert.equal(dialog?.confirmLabel, "进入受限模式");
    assert.equal(dialog?.input?.type, "password");
    assert.equal(dialog?.textFull, true, "影响说明要整段展示");
    assert.equal(dialog?.inputPlain, true, "口令行去掉外层框");
    assert.match(dialog?.text || "", /工具面/);
    assert.match(dialog?.text || "", /缓存/);
    assert.match(dialog?.text || "", /安全/);
    assert.deepEqual(plain(patched), [], "确认之前不发 PATCH");

    await dialog.onConfirm({ value: "live-test-pass" });
    assert.deepEqual(plain(patched), [{ mode: "restricted", unlock_password: "live-test-pass" }]);
    assert.equal(row.attrs["aria-pressed"], "false", "受限后开关熄灭");
    assert.equal(title.textContent, "全权限模式已关闭", "标题与开关同步");
    assert.deepEqual(notified, ["web:shared"], "切完要通知沙箱 iframe 重读");
});

test("装好沙箱后：全权限行只写权限，沙箱行单独一个开关", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    const patched = stubSandboxFetch(ctx, {
        mode: "restricted",
        thirdParty: false,
        installState: "ready",
        sandbox: false,
    });
    let dialog = null;
    ctx.openConfirm = (options) => { dialog = options; };

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    const row = ctx.elements.get("ceo-risk-sandbox-btn");
    const title = ctx.elements.get("ceo-risk-sandbox-title");
    const jail = ctx.elements.get("ceo-risk-sandbox-jail-btn");
    const jailTitle = ctx.elements.get("ceo-risk-sandbox-jail-title");
    assert.equal(title.textContent, "全权限模式已关闭", "全权限行不借沙箱口径");
    assert.equal(row.attrs["aria-pressed"], "false");
    assert.equal(jail.hidden, false, "沙箱可用时单独一行");
    assert.equal(jailTitle.textContent, "沙箱模式已关闭");
    assert.equal(jail.attrs["aria-pressed"], "false");

    // 全权限行仍然管权限：受限 → 切到全权限。
    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: row });
    await settle();
    assert.equal(dialog?.title, "切到全权限模式？");
    await dialog.onConfirm({ value: "live-test-pass" });
    assert.deepEqual(plain(patched), [{ mode: "unrestricted", unlock_password: "live-test-pass" }]);
    assert.equal(title.textContent, "全权限模式已开启");
    assert.equal(row.attrs["aria-pressed"], "true");
    assert.equal(jailTitle.textContent, "沙箱模式已关闭", "全权限不改沙箱行文案");
});

test("沙箱行开关：点开一步进沙箱，点关退回受限", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    const patched = stubSandboxFetch(ctx, {
        mode: "restricted",
        thirdParty: false,
        installState: "ready",
        sandbox: false,
    });
    let dialog = null;
    ctx.openConfirm = (options) => { dialog = options; };

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    const jail = ctx.elements.get("ceo-risk-sandbox-jail-btn");
    const jailTitle = ctx.elements.get("ceo-risk-sandbox-jail-title");
    assert.equal(jailTitle.textContent, "沙箱模式已关闭");

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: jail });
    await settle();
    assert.equal(dialog?.title, "进入沙箱模式？");
    assert.match(dialog?.text || "", /jail/);
    assert.doesNotMatch(dialog?.text || "", /从全权限切到受限/, "本来就受限时不用提醒换权限");
    assert.deepEqual(plain(patched), [], "确认之前只弹窗");
    await dialog.onConfirm({ value: "live-test-pass" });
    assert.deepEqual(plain(patched), [
        { mode: "restricted", sandbox: true, unlock_password: "live-test-pass" },
    ]);
    assert.equal(jailTitle.textContent, "沙箱模式已开启");
    assert.equal(jail.attrs["aria-pressed"], "true");

    // 再点一次：退出沙箱回到受限，不是全权限。
    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: jail });
    await settle();
    assert.equal(dialog?.title, "退出沙箱？");
    await dialog.onConfirm({ value: "live-test-pass" });
    assert.deepEqual(plain(patched), [
        { mode: "restricted", sandbox: true, unlock_password: "live-test-pass" },
        { sandbox: false, unlock_password: "live-test-pass" },
    ]);
    assert.equal(jailTitle.textContent, "沙箱模式已关闭");
    assert.equal(jail.attrs["aria-pressed"], "false");
    assert.equal(
        ctx.elements.get("ceo-risk-sandbox-title").textContent,
        "全权限模式已关闭",
        "退出沙箱不改全权限行",
    );
});

test("沙箱可用但当前全权限：点沙箱行也是一步进沙箱", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    const patched = stubSandboxFetch(ctx, {
        mode: "unrestricted",
        thirdParty: false,
        installState: "ready",
        sandbox: false,
    });
    let dialog = null;
    ctx.openConfirm = (options) => { dialog = options; };

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    const row = ctx.elements.get("ceo-risk-sandbox-btn");
    const jail = ctx.elements.get("ceo-risk-sandbox-jail-btn");
    const jailTitle = ctx.elements.get("ceo-risk-sandbox-jail-title");
    assert.equal(ctx.elements.get("ceo-risk-sandbox-title").textContent, "全权限模式已开启");
    assert.equal(row.attrs["aria-pressed"], "true");
    assert.equal(jailTitle.textContent, "沙箱模式已关闭");
    assert.equal(jail.hidden, false, "全权限下沙箱行也在");

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: jail });
    await settle();
    assert.equal(dialog?.title, "进入沙箱模式？");
    assert.match(dialog?.text || "", /从全权限切到受限/, "全权限态进沙箱要提醒权限一并变化");
    await dialog.onConfirm({ value: "live-test-pass" });
    assert.deepEqual(plain(patched), [
        { mode: "restricted", sandbox: true, unlock_password: "live-test-pass" },
    ]);
    assert.equal(jailTitle.textContent, "沙箱模式已开启");
});

test("沙箱中切全权限：确认里提醒沙箱会一并关闭", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    const patched = stubSandboxFetch(ctx, {
        mode: "restricted",
        thirdParty: false,
        installState: "ready",
        sandbox: true,
    });
    let dialog = null;
    ctx.openConfirm = (options) => { dialog = options; };

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    const row = ctx.elements.get("ceo-risk-sandbox-btn");
    const jailTitle = ctx.elements.get("ceo-risk-sandbox-jail-title");
    assert.equal(jailTitle.textContent, "沙箱模式已开启");

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: row });
    await settle();
    assert.equal(dialog?.title, "切到全权限模式？");
    assert.match(dialog?.text || "", /正在沙箱里跑/);
    assert.match(dialog?.text || "", /同时关闭沙箱/);

    await dialog.onConfirm({ value: "live-test-pass" });
    assert.deepEqual(plain(patched), [{ mode: "unrestricted", unlock_password: "live-test-pass" }]);
    assert.equal(jailTitle.textContent, "沙箱模式已关闭", "切全权限时沙箱行被动变灰");
});

test("沙箱不可用时沙箱行整行不出现", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    stubSandboxFetch(ctx, { mode: "restricted", thirdParty: false, installState: "not_installed" });
    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();

    assert.equal(ctx.elements.get("ceo-risk-sandbox-jail-btn").hidden, true, "没装沙箱就不出这一行");
    assert.equal(ctx.elements.get("ceo-risk-sandbox-title").textContent, "全权限模式已关闭");
});

test("沙箱失效时沙箱行写已关闭并给重试提示", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    const patched = stubSandboxFetch(ctx, {
        mode: "restricted",
        thirdParty: true,
        installState: "ready",
        sandbox: true,
        runsInJail: false,
    });
    let dialog = null;
    ctx.openConfirm = (options) => { dialog = options; };

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    const jail = ctx.elements.get("ceo-risk-sandbox-jail-btn");
    const jailTitle = ctx.elements.get("ceo-risk-sandbox-jail-title");
    const hint = ctx.elements.get("ceo-risk-sandbox-jail-hint");
    assert.equal(jailTitle.textContent, "沙箱模式已关闭");
    assert.equal(jail.attrs["aria-pressed"], "false");
    assert.equal(hint.hidden, false);
    assert.match(hint.textContent, /沙箱失效/);

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: jail });
    await settle();
    assert.equal(dialog?.title, "进入沙箱模式？", "点开关即重试");
    await dialog.onConfirm({ value: "live-test-pass" });
    assert.deepEqual(plain(patched), [
        { mode: "restricted", sandbox: true, unlock_password: "live-test-pass" },
    ]);
});

test("第三方会话关闭沙箱：口令错留在二次确认里，口令对才切", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        extraIds: ["ceo-risk-sandbox-btn", "ceo-risk-sandbox-title", "ceo-risk-sandbox-jail-btn"],
    });
    const patched = stubSandboxFetch(ctx, { mode: "restricted", thirdParty: true });
    let dialog = null;
    ctx.openConfirm = (options) => { dialog = options; };

    ctx.elements.get("ceo-risk-btn").dispatch("click");
    await settle();
    const row = ctx.elements.get("ceo-risk-sandbox-btn");
    assert.equal(row.attrs["aria-pressed"], "false", "受限档开关熄灭");
    assert.equal(ctx.elements.get("ceo-risk-sandbox-title").textContent, "全权限模式已关闭");

    ctx.elements.get("ceo-risk-panel").dispatch("click", { target: row });
    await settle();
    assert.equal(dialog?.title, "切到全权限模式？");
    assert.match(dialog?.text || "", /exec 自身的形态守卫/);
    assert.doesNotMatch(dialog?.text || "", /同时关闭沙箱/, "没在沙箱里就不用提醒");

    await assert.rejects(() => dialog.onConfirm({ value: "wrong" }), /口令不正确/);
    assert.deepEqual(plain(patched), [{ mode: "unrestricted", unlock_password: "wrong" }]);
    assert.equal(row.attrs["aria-pressed"], "false", "口令不对不改开关");

    await dialog.onConfirm({ value: "live-test-pass" });
    assert.equal(row.attrs["aria-pressed"], "true", "切到全权限开关点亮");
    assert.equal(ctx.elements.get("ceo-risk-sandbox-title").textContent, "全权限模式已开启");
});

test("工具列表弹窗给长名称和说明留宽度，说明独占第二行", () => {
    const css = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8");
    const dialog = css.match(/\.ceo-risk-whitelist-dialog \{([^}]*)\}/)?.[1] || "";
    assert.match(dialog, /width: min\(760px/);
    const item = css.match(/\.ceo-risk-whitelist-item \{([^}]*)\}/)?.[1] || "";
    assert.match(item, /display: grid/);
    const warning = css.match(/\.ceo-risk-tool-warning \{([^}]*)\}/)?.[1] || "";
    assert.match(warning, /grid-column: 2 \/ 4/);
});

test("会话工具列表过滤 agent_visible=false 的系统锚点", async () => {
    const ctx = loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        tools: [
            { tool_id: "search_session_history", display_name: "Search Session History", risk_level: "low", agent_visible: true },
            { tool_id: "memory_runtime", display_name: "Memory Runtime", risk_level: "low", agent_visible: false },
        ],
        extraIds: [
            "ceo-risk-tools-backdrop",
            "ceo-risk-tools-dialog",
            "ceo-risk-tools-list",
            "ceo-risk-tools-password",
            "ceo-risk-tools-save-btn",
            "ceo-risk-tools-reset-btn",
            "ceo-risk-tools-close-btn",
        ],
    });
    ctx.fetch = async () => ({
        ok: true,
        json: async () => ({
            ok: true,
            item: {
                applicable: true,
                allowed_tools: ["search_session_history"],
                default_allowed_tools: ["search_session_history"],
                fixed_tools: [],
                tool_warnings: {},
            },
        }),
    });

    await ctx.openCeoRiskToolsDialog();
    await settle();

    const html = ctx.elements.get("ceo-risk-tools-list").innerHTML;
    assert.match(html, /search_session_history/);
    assert.doesNotMatch(html, /memory_runtime/);
});

const RISK_TOOLS_DIALOG_IDS = [
    "ceo-risk-tools-backdrop",
    "ceo-risk-tools-dialog",
    "ceo-risk-tools-list",
    "ceo-risk-tools-password",
    "ceo-risk-tools-save-btn",
    "ceo-risk-tools-reset-btn",
    "ceo-risk-tools-close-btn",
];

function riskToolsItem(overrides = {}) {
    return {
        session_id: "web:shared",
        trust: "third_party_group",
        mode: "restricted",
        resolved_tier: "limited",
        install_state: "not_installed",
        applicable: true,
        allowed_tools: ["content_open", "mention_member", "schedule_wake", "silent"],
        default_allowed_tools: ["content_open", "mention_member", "schedule_wake", "silent"],
        fixed_tools: ["silent", "time"],
        tool_warnings: {},
        tool_metadata: {
            mention_member: { display_name: "群内 @ 成员", risk_level: "medium" },
            schedule_wake: { display_name: "定时唤醒自己", risk_level: "low" },
        },
        hard_denied_tools: {
            names: ["create_async_task", "send_message"],
            prefixes: ["task_"],
            reason: "任务派发在受限档/沙箱档一律拒绝，勾选不会生效。",
        },
        ...overrides,
    };
}

function stubRiskToolsFetch(ctx, item) {
    const patched = [];
    ctx.fetch = async (_url, options = {}) => {
        if (!options.method || options.method === "GET") {
            return { ok: true, json: async () => ({ ok: true, item }) };
        }
        patched.push(JSON.parse(options.body));
        return { ok: true, json: async () => ({ ok: true, item }) };
    };
    return patched;
}

function riskToolInput(id, checked) {
    const input = new StubElement(`${id}-input`);
    input.checked = checked;
    input.setAttribute("data-tool-id", id);
    return input;
}

async function openRiskTools(ctx) {
    await ctx.openCeoRiskToolsDialog();
    await settle();
    return ctx.elements.get("ceo-risk-tools-list");
}

function loadRiskToolsContext(tools) {
    return loadGovernance({
        governanceItem: { enabled: false, mode: "all_pass", whitelist_tools: [], whitelist_customized: false },
        tools,
        extraIds: RISK_TOOLS_DIALOG_IDS,
    });
}

test("受限档工具列表把默认集合里的合成工具补成可勾选行，派发族禁用", async () => {
    const ctx = loadRiskToolsContext([
        { tool_id: "content_open", display_name: "Content Open", risk_level: "low", agent_visible: true },
        { tool_id: "create_async_task", display_name: "Create Async Task", risk_level: "high", agent_visible: true },
        { tool_id: "task_list", display_name: "Task List", risk_level: "low", agent_visible: true },
        { tool_id: "memory_runtime", display_name: "Memory Runtime", risk_level: "low", agent_visible: false },
    ]);
    stubRiskToolsFetch(ctx, riskToolsItem());
    const list = await openRiskTools(ctx);

    // 合成常驻工具没有 resource.yaml：旧目录里没有行，保存一次就被当成取消勾选。
    assert.match(list.innerHTML, /data-tool-id="mention_member"[^>]*checked/);
    assert.match(list.innerHTML, /群内 @ 成员/);
    assert.match(list.innerHTML, /data-tool-id="schedule_wake"[^>]*checked/);
    assert.match(list.innerHTML, /定时唤醒自己/);
    // 固定项由服务端恒并回，不补可操作行。
    assert.doesNotMatch(list.innerHTML, /data-tool-id="silent"/);
    // 派发族可见但不可勾选，并标注原因（勾选不会生效）。
    assert.match(list.innerHTML, /data-tool-id="create_async_task"[^>]*disabled/);
    assert.match(list.innerHTML, /data-tool-id="task_list"[^>]*disabled/);
    assert.match(list.innerHTML, /受限档不可用/);
    // agent_visible=false 的系统锚点仍然不画。
    assert.doesNotMatch(list.innerHTML, /memory_runtime/);
});

test("合成默认工具按 DOM 勾选提交：不改动保住，取消后不再回补", async () => {
    const ctx = loadRiskToolsContext([
        { tool_id: "content_open", display_name: "Content Open", risk_level: "low", agent_visible: true },
    ]);
    const patched = stubRiskToolsFetch(ctx, riskToolsItem());
    const list = await openRiskTools(ctx);

    // 渲染后的 DOM 现状：什么都不动，保存必须字面保住两条名单。
    list.querySelectorAll = () => [
        riskToolInput("content_open", true),
        riskToolInput("mention_member", true),
        riskToolInput("schedule_wake", true),
    ];
    ctx.elements.get("ceo-risk-tools-password").value = "pw";
    await ctx.saveCeoRiskTools();
    assert.deepEqual(plain(patched), [{
        allowed_tools: ["content_open", "mention_member", "schedule_wake"],
        unlock_password: "pw",
    }]);
    assert.equal(ctx.elements.get("ceo-risk-tools-backdrop").hidden, true);

    // 显式取消 mention_member 后再保存：用户确实能关闭它，服务端不替它回补。
    await ctx.openCeoRiskToolsDialog();
    await settle();
    list.querySelectorAll = () => [
        riskToolInput("content_open", true),
        riskToolInput("schedule_wake", true),
    ];
    ctx.elements.get("ceo-risk-tools-password").value = "pw";
    await ctx.saveCeoRiskTools();
    assert.deepEqual(plain(patched)[1], {
        allowed_tools: ["content_open", "schedule_wake"],
        unlock_password: "pw",
    });
});

test("恢复默认把合成工具重新勾上，保存提交完整默认集合", async () => {
    const ctx = loadRiskToolsContext([
        { tool_id: "content_open", display_name: "Content Open", risk_level: "low", agent_visible: true },
    ]);
    const patched = stubRiskToolsFetch(ctx, riskToolsItem({
        // 历史坏名单：默认集合里有的合成工具已经被写掉。
        allowed_tools: ["content_open", "silent"],
    }));
    const list = await openRiskTools(ctx);
    assert.doesNotMatch(list.innerHTML, /data-tool-id="mention_member"[^>]*checked/);

    ctx.resetCeoRiskToolsDraft();
    assert.match(list.innerHTML, /data-tool-id="mention_member"[^>]*checked/);
    assert.match(list.innerHTML, /data-tool-id="schedule_wake"[^>]*checked/);

    list.querySelectorAll = () => [
        riskToolInput("content_open", true),
        riskToolInput("mention_member", true),
        riskToolInput("schedule_wake", true),
    ];
    ctx.elements.get("ceo-risk-tools-password").value = "pw";
    await ctx.saveCeoRiskTools();
    assert.deepEqual(plain(patched)[0].allowed_tools, ["content_open", "mention_member", "schedule_wake"]);
});
