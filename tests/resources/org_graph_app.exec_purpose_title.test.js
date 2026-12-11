const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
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
        this.parentElement = null;
        this.classList = {
            add() {},
            remove() {},
            contains() { return false; },
            toggle() { return false; },
        };
    }

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    querySelector() { return null; }
    querySelectorAll() { return []; }
    addEventListener() {}
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

class StubDocument {
    getElementById() { return null; }
    createElement() { return new StubHTMLElement(); }
    querySelector() { return null; }
    querySelectorAll() { return []; }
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
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: new StubDocument(),
        window: {},
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        HTMLInputElement: StubHTMLInputElement,
        HTMLTextAreaElement: StubHTMLTextAreaElement,
        HTMLSelectElement: StubHTMLSelectElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        structuredClone: global.structuredClone,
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
        `${TASK_VIEW_CODE}
        ${APP_CODE}
        this.__testExports = {
            U,
            execPurposeFromStep,
            toolDisplayTitle,
            renderExecutionRoundToolChip,
            applyCeoToolStepState,
        };`,
        context
    );
    return context.__testExports;
}

// 在飞 chip：applyCeoToolStepState 只按 chip 上记着的标签/标题节点写内容
// （buildCeoLiveToolChip 的挂法：label → [图标…] → title）。
function stubToolRow() {
    const item = new StubHTMLElement();
    const label = new StubHTMLElement();
    label.className = "task-trace-round-chip-label";
    const titleEl = new StubHTMLElement();
    titleEl.className = "task-trace-round-chip-title";
    label.appendChild(titleEl);
    item.appendChild(label);
    item.liveLabelEl = label;
    item.liveTitleEl = titleEl;
    item.liveIconEl = null;
    item.liveKindIconEl = null;
    return { item, titleEl };
}

const PURPOSE = "启动本地开发服务器并保持运行，后面的验收步骤还要连它";

test("exec 带 purpose 时工具卡标题只留 purpose，不挂 exec: 前缀，并挂上可横滚的 has-purpose", () => {
    const { renderExecutionRoundToolChip } = loadApp();
    const step = {
        tool_call_id: "call-1",
        tool_name: "exec",
        status: "success",
        // 账本存的是整份 JSON（frontdoor/turns.py 的 json.dumps(indent=2)）。
        arguments_text: JSON.stringify(
            { command: "python -m http.server 8000", background: true, purpose: PURPOSE },
            null,
            2,
        ),
    };
    const html = renderExecutionRoundToolChip({ round_id: "r1" }, step, 0);
    assert.ok(html.includes(`<span class="task-trace-round-chip-title">${PURPOSE}</span>`), html);
    assert.ok(!html.includes("exec:"), html);
    assert.ok(html.includes("has-purpose"), html);
});

test("摘要档把入参压平成一行后，purpose 仍然读得出来", () => {
    const { execPurposeFromStep } = loadApp();
    const flattened = `{ "command": "python -m http.server 8000", "background": true, "purpose": "${PURPOSE}" }`;
    assert.equal(execPurposeFromStep({ tool_name: "exec", arguments_text: flattened }), PURPOSE);
    // 转义过的引号与换行要还原成人读的那一句。
    assert.equal(
        execPurposeFromStep({ tool_name: "exec", arguments_text: '{"purpose": "keep the \\"server\\" up\\nfor later"}' }),
        'keep the "server" up for later',
    );
});

test("账本 chip 只有截断摘要时，tool_purpose 字段仍能把标题画成动机", () => {
    const { renderExecutionRoundToolChip } = loadApp();
    const html = renderExecutionRoundToolChip(
        { round_id: "r1" },
        {
            tool_call_id: "call-truncated",
            tool_name: "exec",
            status: "success",
            // 账本帧只带被压平截断的一行，purpose 不在里面
            arguments_text: "exec (command=python -m http.server 8000, background=true, ...)",
            tool_purpose: PURPOSE,
        },
        0,
    );
    assert.ok(html.includes(`<span class="task-trace-round-chip-title">${PURPOSE}</span>`), html);
    assert.ok(html.includes("has-purpose"), html);
});

test("没有 purpose 的 exec、以及别的工具，标题保持原样", () => {
    const { execPurposeFromStep, renderExecutionRoundToolChip } = loadApp();
    assert.equal(execPurposeFromStep({ tool_name: "exec", arguments_text: '{"command": "ls"}' }), "");
    // purpose 是 exec 独有的参数：别的工具即使带同名键也不改标题。
    assert.equal(execPurposeFromStep({ tool_name: "read_file", arguments_text: '{"purpose": "x"}' }), "");

    const html = renderExecutionRoundToolChip(
        { round_id: "r1" },
        { tool_call_id: "call-2", tool_name: "exec", status: "success", arguments_text: '{"command": "ls"}' },
        0,
    );
    assert.ok(html.includes(">exec</span>"), html);
    assert.ok(!html.includes("has-purpose"), html);
});

test("实时帧的 hint 串不是 JSON，不会把截断的参数当成 purpose", () => {
    const { execPurposeFromStep } = loadApp();
    const step = {
        tool_name: "exec",
        // tool_start 帧带的是 _tool_invocation_hint 那条串，purpose 常被 48 字上限砍断。
        arguments_text: "exec (command=python -m http.server 8000, background=True, purpose=启动本地开发服务器并保持运行，后面的验收...)",
    };
    assert.equal(execPurposeFromStep(step), "");
});

test("在飞的工具行用 event 里的 purpose 拼标题，收尾帧不带也不会擦回去", () => {
    const { applyCeoToolStepState } = loadApp();
    const { item, titleEl } = stubToolRow();
    applyCeoToolStepState(item, { status: "running", toolName: "exec", purpose: PURPOSE, toolCallId: "call-1" });
    assert.equal(titleEl.textContent, PURPOSE);
    // 匹配在飞步骤靠的是原始 tool_id，不能跟着标题一起变。
    assert.equal(item.dataset.toolName, "exec");
    assert.equal(item.dataset.toolPurpose, PURPOSE);

    // background-jobs.js 收尾时重贴状态，不带 purpose。
    applyCeoToolStepState(item, { status: "background", toolName: "exec", toolCallId: "call-1" });
    assert.equal(titleEl.textContent, PURPOSE);
});

// 账本尾巴那条 chip 只有一条被截断的 arguments_text（hint 串），路径与 purpose 取不
// 出来——标题就退成「打开文件 / 调用 exec 工具」。后端把开跑帧的两个字段补进账本行
// 之后，chip 模型必须直接用它们：这几条钉的就是「带着字段就别再退回泛称」。
test("账本 chip 只带 arguments_path 时标题带真实扩展名，不再退回「打开文件」", () => {
    const { renderExecutionRoundToolChip } = loadApp();
    const html = renderExecutionRoundToolChip(
        { round_id: "r1" },
        {
            tool_call_id: "call-open",
            tool_name: "content_open",
            status: "running",
            arguments_text: "content_open (path=C:/x/a.md)",
            arguments_path: "C:/x/a.md",
        },
        0,
    );
    assert.ok(html.includes('<span class="task-trace-round-chip-title">打开 MD 文件</span>'), html);
    assert.ok(!html.includes("打开文件"), html);
});

test("账本 chip 带 tool_purpose 时 exec 的标题就是那一句动机", () => {
    const { renderExecutionRoundToolChip } = loadApp();
    const html = renderExecutionRoundToolChip(
        { round_id: "r1" },
        {
            tool_call_id: "call-exec",
            tool_name: "exec",
            status: "running",
            arguments_text: "exec (command=pytest, purpose=检查测试)",
            tool_purpose: "检查测试",
        },
        0,
    );
    assert.ok(html.includes('<span class="task-trace-round-chip-title">检查测试</span>'), html);
    assert.ok(html.includes("has-purpose"), html);
});

test("在飞 chip 按 dataset 里的路径与 purpose 出标题", () => {
    const { applyCeoToolStepState } = loadApp();

    const { item: openItem, titleEl: openTitle } = stubToolRow();
    openItem.dataset.argumentsPath = "C:/x/a.md";
    applyCeoToolStepState(openItem, { status: "running", toolName: "content_open", toolCallId: "call-open" });
    assert.equal(openTitle.textContent, "打开 MD 文件");

    const { item: execItem, titleEl: execTitle } = stubToolRow();
    execItem.dataset.toolPurpose = "检查测试";
    applyCeoToolStepState(execItem, { status: "running", toolName: "exec", toolCallId: "call-exec" });
    assert.equal(execTitle.textContent, "检查测试");
});

// 节点详情归一化（tasks/node-detail-store.js）会把没有 arguments_full 的步骤补成空串：
// 空串是"这一档没有"，标题取数必须回退到 arguments_text，不能停在空串上退回裸工具名。
test("节点详情把 arguments_full 归一化成空串时，exec 标题仍读 arguments_text 的 purpose", () => {
    const { renderExecutionRoundToolChip } = loadApp();
    const html = renderExecutionRoundToolChip(
        { round_id: "r1" },
        {
            tool_call_id: "call-node-exec",
            tool_name: "exec",
            status: "success",
            arguments_full: "",
            arguments_text: JSON.stringify(
                {
                    command: "uv run --with pytest python -m pytest tests/resources/test_ceo_runtime_progress.py -q",
                    purpose: PURPOSE,
                    timeout_seconds: 300,
                },
                null,
                2,
            ),
        },
        0,
    );
    assert.ok(html.includes(`<span class="task-trace-round-chip-title">${PURPOSE}</span>`), html);
    assert.ok(html.includes("has-purpose"), html);
});

test("arguments_full 是空串时，复制工具仍按 operations 里的扩展名出标题", () => {
    const { renderExecutionRoundToolChip } = loadApp();
    const html = renderExecutionRoundToolChip(
        { round_id: "r1" },
        {
            tool_call_id: "call-node-copy",
            tool_name: "filesystem_copy",
            status: "success",
            arguments_full: "",
            arguments_text: JSON.stringify(
                { operations: [{ source: "C:/x/a.js", destination: "C:/x/b.js" }] },
                null,
                2,
            ),
        },
        0,
    );
    assert.ok(html.includes('<span class="task-trace-round-chip-title">复制 JS 文件</span>'), html);
});

test("arguments_full 是空串时，只带 ref 的 content_open 标题仍是「打开引用内容」", () => {
    const { renderExecutionRoundToolChip } = loadApp();
    const html = renderExecutionRoundToolChip(
        { round_id: "r1" },
        {
            tool_call_id: "call-node-open",
            tool_name: "content_open",
            status: "success",
            arguments_full: "",
            arguments_text: JSON.stringify({ ref: "artifact:abc123" }, null, 2),
        },
        0,
    );
    assert.ok(html.includes('<span class="task-trace-round-chip-title">打开引用内容</span>'), html);
});
