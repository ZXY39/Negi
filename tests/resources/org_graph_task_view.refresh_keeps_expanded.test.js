const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 节点详情「工具刷新不折掉已展开内容」合同:
// 同一节点重绘时,工具组/初始提示词的 details 开合、以及每张卡里**按轮**选中的工具面板
// 都必须回到用户放下的位置——包括请求在飞窗口里才点开的那些。

const TASK_VIEW_PATH = "g3ku/web/frontend/org_graph_task_view.js";
const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const TASKS_PATH = "g3ku/web/frontend/org_graph_tasks.js";
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");
const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASKS_CODE = readFrontendSources(["tasks"]).join("\n");

function matches(el, selector) {
    const parts = String(selector || "").split(",").map((s) => s.trim()).filter(Boolean);
    return parts.some((part) => matchesOne(el, part));
}

function matchesOne(el, part) {
    if (part.includes("[")) return false;
    const wanted = part.split(".").filter(Boolean);
    const own = String(el.className || "").split(/\s+/).filter(Boolean);
    (el._classes || []).forEach((name) => own.push(name));
    if (el.tagName) own.push(el.tagName.toLowerCase());
    return wanted.every((name) => own.includes(name));
}

class StubElement {}

class StubHTMLElement extends StubElement {
    constructor(tagName = "DIV") {
        super();
        this.tagName = tagName;
        this.className = "";
        this.dataset = {};
        this.attributes = {};
        this.style = {};
        this.textContent = "";
        this.hidden = false;
        this.open = false;
        this.scrollTop = 0;
        this.scrollHeight = 0;
        this.clientHeight = 0;
        this.children = [];
        this.parentElement = null;
        this._html = "";
        this._classes = new Set();
        this.classList = {
            add: (...names) => names.forEach((n) => this._classes.add(n)),
            remove: (...names) => names.forEach((n) => this._classes.delete(n)),
            contains: (n) => this._classes.has(n),
            toggle: (n, on) => {
                const next = on === undefined ? !this._classes.has(n) : !!on;
                if (next) this._classes.add(n);
                else this._classes.delete(n);
                return next;
            },
        };
    }

    get innerHTML() {
        return this._html;
    }

    // 真实 DOM 里 innerHTML 重建会把旧节点全换成新节点:按渲染产物重建成带嵌套的桩树。
    set innerHTML(value) {
        this._html = String(value);
        this.children = parseStepsHtml(this._html).map((step) => {
            const node = buildStepEl(step);
            node.parentElement = this;
            return node;
        });
    }

    replaceChildren(...nodes) {
        for (const child of this.children) {
            if (child && child.parentElement === this) child.parentElement = null;
        }
        this.children = [];
        this._html = "";
        for (const node of nodes) this.appendChild(node);
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    querySelector(selector) {
        for (const child of this.children) {
            if (matches(child, selector)) return child;
            const nested = child.querySelector(selector);
            if (nested) return nested;
        }
        return null;
    }

    querySelectorAll(selector) {
        const out = [];
        const walk = (node) => {
            node.children.forEach((child) => {
                if (matches(child, selector)) out.push(child);
                walk(child);
            });
        };
        walk(this);
        return out;
    }

    closest(selector) {
        let node = this;
        while (node) {
            if (matches(node, selector)) return node;
            node = node.parentElement;
        }
        return null;
    }

    contains(node) {
        if (node === this) return true;
        return this.children.some((child) => child.contains(node));
    }

    addEventListener() {}

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

    getBoundingClientRect() {
        return { top: 0, bottom: 0, height: 0, left: 0, right: 0, width: 0 };
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

function attr(chunk, name) {
    const match = new RegExp(`${name}="([^"]*)"`).exec(chunk);
    return match ? match[1] : "";
}

function buildStepEl(step) {
    const el = new StubHTMLElement("DETAILS");
    el.className = step.className;
    el.dataset.traceKey = step.traceKey;
    el.dataset.defaultOpen = step.defaultOpen;
    el.open = step.open;

    const summary = new StubHTMLElement("SUMMARY");
    summary.className = "task-trace-summary";
    const titleSpan = new StubHTMLElement("SPAN");
    titleSpan.className = "interaction-step-title";
    titleSpan.textContent = step.title;
    summary.appendChild(titleSpan);
    const side = new StubHTMLElement("SPAN");
    side.className = "interaction-step-side";
    const runtime = new StubHTMLElement("SPAN");
    runtime.className = "task-trace-runtime";
    side.appendChild(runtime);
    summary.appendChild(side);
    el.appendChild(summary);

    const body = new StubHTMLElement("DIV");
    body.className = "task-trace-body";
    step.rounds.forEach((round) => {
        const host = new StubHTMLElement("DIV");
        host.className = "task-trace-round-tools";
        host.dataset.roundKey = round.roundKey;
        host.dataset.activeToolKey = round.activeToolKey;
        round.chips.forEach((chip) => {
            const chipEl = new StubHTMLElement("BUTTON");
            chipEl.className = `task-trace-round-chip ${chip.className}`.trim();
            chipEl.dataset.toolKey = chip.toolKey;
            if (chip.active) chipEl._classes.add("is-active");
            const label = new StubHTMLElement("SPAN");
            label.className = "task-trace-round-chip-label";
            const title = new StubHTMLElement("SPAN");
            title.className = "task-trace-round-chip-title";
            title.textContent = chip.title;
            label.appendChild(title);
            chipEl.appendChild(label);
            host.appendChild(chipEl);
        });
        round.panels.forEach((panel) => {
            const panelEl = new StubHTMLElement("SECTION");
            panelEl.className = "task-trace-round-panel";
            panelEl.dataset.toolKey = panel.toolKey;
            panelEl.hidden = panel.hidden;
            (panel.notes || []).forEach((note) => {
                const noteEl = new StubHTMLElement("DETAILS");
                noteEl.className = "task-trace-note-details";
                if (note.ref) noteEl.dataset.noteRef = note.ref;
                noteEl.open = false;
                panelEl.appendChild(noteEl);
            });
            host.appendChild(panelEl);
        });
        body.appendChild(host);
    });
    el.appendChild(body);
    return el;
}

// 卡片里还嵌着 note 行的 <details>：惰性正则会停在第一层，按配平读到本卡自己的收尾。
function readDetailsBody(html, from) {
    let depth = 1;
    let index = from;
    while (depth > 0) {
        const openRe = /<details\b/g;
        const closeRe = /<\/details>/g;
        openRe.lastIndex = index;
        closeRe.lastIndex = index;
        const nextOpen = openRe.exec(html);
        const nextClose = closeRe.exec(html);
        if (!nextClose) return { body: html.slice(from), end: html.length };
        if (nextOpen && nextOpen.index < nextClose.index) {
            depth += 1;
            index = nextOpen.index + nextOpen[0].length;
            continue;
        }
        depth -= 1;
        if (depth === 0) {
            return { body: html.slice(from, nextClose.index), end: nextClose.index + nextClose[0].length };
        }
        index = nextClose.index + nextClose[0].length;
    }
    return { body: html.slice(from), end: html.length };
}

function parseStepsHtml(html) {
    const out = [];
    const stepRe = /<details class="([^"]*)"([^>]*)>/g;
    let match = stepRe.exec(html);
    while (match) {
        const [, className, attrTail] = match;
        const { body, end } = readDetailsBody(html, match.index + match[0].length);
        stepRe.lastIndex = end;
        if (!/\btask-trace-step\b/.test(className)) {
            match = stepRe.exec(html);
            continue;
        }
        const step = {
            className,
            traceKey: attr(attrTail, "data-trace-key"),
            defaultOpen: attr(attrTail, "data-default-open"),
            open: /\sopen\s*$/.test(attrTail),
            title: (/class="interaction-step-title">([^<]*)</.exec(body) || [, ""])[1],
            rounds: [],
        };
        const roundRe = /<div class="task-trace-round-tools" data-round-key="([^"]*)" data-active-tool-key="([^"]*)">/g;
        const marks = [];
        let roundMatch = roundRe.exec(body);
        while (roundMatch) {
            marks.push({ roundKey: roundMatch[1], activeToolKey: roundMatch[2], start: roundMatch.index + roundMatch[0].length });
            roundMatch = roundRe.exec(body);
        }
        marks.forEach((mark, index) => {
            const chunk = body.slice(mark.start, index + 1 < marks.length ? marks[index + 1].start : body.length);
            const chipRe = /class="task-trace-round-chip ([^"]*)"\s+data-tool-key="([^"]*)"([\s\S]*?)<span class="task-trace-round-chip-title">([^<]*)</g;
            const chips = [];
            let chipMatch = chipRe.exec(chunk);
            while (chipMatch) {
                chips.push({
                    className: chipMatch[1],
                    toolKey: chipMatch[2],
                    title: chipMatch[4],
                    active: /aria-pressed="true"/.test(chipMatch[3]),
                });
                chipMatch = chipRe.exec(chunk);
            }
            const panelRe = /<section class="task-trace-round-panel([^"]*)" data-tool-key="([^"]*)"( hidden)?>([\s\S]*?)<\/section>/g;
            const panels = [];
            let panelMatch = panelRe.exec(chunk);
            while (panelMatch) {
                const notes = [];
                const noteRe = /<details class="task-trace-note-details"([^>]*)>/g;
                let noteMatch = noteRe.exec(panelMatch[4]);
                while (noteMatch) {
                    notes.push({ ref: attr(noteMatch[1], "data-note-ref") });
                    noteMatch = noteRe.exec(panelMatch[4]);
                }
                panels.push({ toolKey: panelMatch[2], hidden: panelMatch[3] !== undefined, notes });
                panelMatch = panelRe.exec(chunk);
            }
            step.rounds.push({
                roundKey: mark.roundKey,
                activeToolKey: mark.activeToolKey,
                chips,
                panels,
            });
        });
        out.push(step);
        match = stepRe.exec(html);
    }
    return out;
}

class StubDocument {
    getElementById() { return null; }
    createElement(tag) { return new StubHTMLElement(tag || "DIV"); }
    querySelector() { return null; }
    querySelectorAll() { return []; }
    addEventListener() {}
}

function loadApp({ apiClient = null } = {}) {
    // 详情接口以外的调用一律给空实现:这条车道只关心节点详情重绘。
    const client = apiClient
        ? new Proxy(apiClient, {
            get: (target, prop) => (prop in target ? target[prop] : async () => null),
        })
        : null;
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
    if (client) context.ApiClient = client;
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\n${TASKS_CODE}\nthis.__x = { showAgent, renderExecutionTrace, captureTaskDetailViewState, normalizeTaskDetailViewState, applyTaskTraceItemViewState, restoreTaskDetailViewState, setTraceRoundActiveTool, stashTaskDetailViewState, S, U };`,
        context,
    );
    const api = context.__x;
    const flowHost = new StubHTMLElement("DIV");
    flowHost.className = "task-trace-host";
    api.U.adFlow = flowHost;
    api.U.adMessages = null;
    api.U.adSpawnReviews = null;
    api.U.adFlowHeading = new StubHTMLElement();
    api.U.detail = new StubHTMLElement();
    api.U.detail.style.display = "flex";
    api.U.nodeEmpty = new StubHTMLElement();
    api.U.feedTitle = new StubHTMLElement();
    api.U.adTokenSummary = new StubHTMLElement();
    api.U.adStatus = new StubHTMLElement();
    api.U.adRole = new StubHTMLElement();
    api.U.adOutput = new StubHTMLElement();
    api.U.adAcceptance = new StubHTMLElement();
    api.U.adErrorHistory = new StubHTMLElement();
    api.U.artifactList = new StubHTMLElement();
    api.U.artifactHeading = new StubHTMLElement();
    api.U.artifactContent = new StubHTMLElement();
    api.U.nodeContextDisclosure = new StubHTMLElement();
    return api;
}

function tool(id, name, status, output) {
    return {
        tool_call_id: id,
        tool_name: name,
        status,
        arguments_text: `{"path":"${id}"}`,
        output_text: output,
    };
}

function turn(seq, toolGroups) {
    // 一个回合一条正文 + 紧接其后的一批工具；多条工具并到同一条工具条里。
    return {
        seq,
        turn_id: `turn-${seq}`,
        text: `进展 ${seq}`,
        created_at: `2026-10-09T10:0${seq}:00`,
        status: "completed",
        tools: toolGroups.flat(),
    };
}

function detailPayload(nodeId, turnDefs) {
    return {
        node_id: nodeId,
        state: "in_progress",
        // 带 full 档才不会被本地缓存判成"需要重拉"，首帧才走得通。
        detail_level: "full",
        token_usage: {
            tracked: true,
            input_tokens: 1200,
            output_tokens: 340,
            cache_hit_tokens: 800,
            call_count: 2,
        },
        execution_trace: {
            initial_prompt: "prompt",
            final_output: "",
            turns: turnDefs,
        },
    };
}

// 详情接口挂起等待放行，测试据此在「请求在飞」这段窗口里模拟用户操作。
function makeClient(payloadFor) {
    const gate = { resolve: null };
    return {
        letThrough() {
            const resolve = gate.resolve;
            gate.resolve = null;
            if (resolve) resolve();
        },
        getTaskNodeDetail: async (taskId, nodeId) => {
            await new Promise((resolve) => { gate.resolve = resolve; });
            return payloadFor(nodeId);
        },
    };
}

function traceList(api) {
    return api.U.adFlow.querySelector(".task-trace-list");
}

function readOut(api) {
    const steps = traceList(api).querySelectorAll(".task-trace-step");
    return steps.map((step) => ({
        key: step.dataset.traceKey,
        open: step.open,
        panels: step.querySelectorAll(".task-trace-round-tools").flatMap((host) => (
            host.querySelectorAll(".task-trace-round-panel").filter((panel) => !panel.hidden).map((panel) => (
                `${host.dataset.roundKey}=${panel.dataset.toolKey}`
            ))
        )),
    }));
}

function stepByKey(api, key) {
    return traceList(api).querySelectorAll(".task-trace-step").find((step) => step.dataset.traceKey === key);
}

function openChip(api, stepKey, roundKey, toolKey) {
    const step = stepByKey(api, stepKey);
    assert.ok(step, `step ${stepKey} 必须已渲染`);
    const host = step.querySelectorAll(".task-trace-round-tools")
        .find((item) => item.dataset.roundKey === roundKey);
    assert.ok(host, `round ${roundKey} 必须已渲染`);
    const chip = host.querySelectorAll(".task-trace-round-chip")
        .find((item) => item.dataset.toolKey === toolKey);
    assert.ok(chip, `chip ${toolKey} 必须已渲染`);
    // 点击 chip 走的就是这条选中道
    api.setTraceRoundActiveTool(host, toolKey);
}

function v1Turns() {
    return [
        turn(1, [[tool("call-a", "filesystem_read", "success", "aaa")]]),
        turn(2, [
            [tool("call-b", "filesystem_read", "success", "bbb")],
            [tool("call-c", "exec", "running", "")],
        ]),
    ];
}

function v2Turns() {
    // 工具刷新:在飞的那次调用返回,正文与状态都变了 ⇒ 轨道整段重建
    return [
        turn(1, [[tool("call-a", "filesystem_read", "success", "aaa")]]),
        turn(2, [
            [tool("call-b", "filesystem_read", "success", "bbb")],
            [tool("call-c", "exec", "success", "ccc done")],
        ]),
    ];
}

async function firstPaint(api) {
    api.S.currentTaskId = "t1";
    api.S.selectedNodeId = "n1";
    api.S.taskNodeDetails = { n1: detailPayload("n1", v1Turns()) };
    await api.showAgent({ node_id: "n1", title: "n1", state: "in_progress" }, { preserveViewState: false });
}

async function refresh(api, client, node, options) {
    const pending = api.showAgent(node, options);
    client.letThrough();
    await pending;
}

test("工具刷新后:展开的工具组与组内选中的工具面板回到同一组", async () => {
    const client = makeClient((nodeId) => detailPayload(nodeId, v2Turns()));
    const api = loadApp({ apiClient: client });
    await firstPaint(api);

    // 用户:展开第一张工具组,并在 turn 2 的工具条点开工具面板。
    stepByKey(api, "turn:1").open = true;
    openChip(api, "turn:2", "turn:2", "turn:2:tool:call-c");
    assert.deepEqual(readOut(api).find((item) => item.key === "turn:2").panels, [
        "turn:2=turn:2:tool:call-c",
    ]);

    // task.node.patch 那一步:先捕获+存档,再把同一节点按 forceRefresh 重绘。
    const patchViewState = api.captureTaskDetailViewState();
    api.stashTaskDetailViewState({ nodeId: "n1", viewState: patchViewState });
    api.S.pendingTaskDetailRestore = { nodeId: "n1", viewState: patchViewState };
    await refresh(api, client, { node_id: "n1", state: "in_progress" }, { preserveViewState: true, forceRefresh: true });

    const out = readOut(api);
    const group1 = out.find((item) => item.key === "turn:1");
    const group2 = out.find((item) => item.key === "turn:2");
    assert.equal(group1.open, true, "用户展开的工具组在刷新后必须仍展开");
    assert.deepEqual(group2.panels, ["turn:2=turn:2:tool:call-c"],
        "工具面板必须还原到用户选中的那一轮,不是兜到第一轮");
    assert.equal(out.find((item) => item.key === "initial_prompt").open, false,
        "还原只搬用户放下的位置,不能顺手替用户开别的卡片");
});

test("请求在飞窗口里新展开的内容不被上一次捕获折回", async () => {
    const client = makeClient((nodeId) => detailPayload(nodeId, v2Turns()));
    const api = loadApp({ apiClient: client });
    await firstPaint(api);

    stepByKey(api, "turn:1").open = true;
    openChip(api, "turn:2", "turn:2", "turn:2:tool:call-c");

    const pending = api.showAgent(
        { node_id: "n1", state: "in_progress" },
        { preserveViewState: true, forceRefresh: true },
    );
    // 详情请求在飞:用户在这段窗口里又展开了初始提示词与 turn 1 的工具面板。
    stepByKey(api, "initial_prompt").open = true;
    openChip(api, "turn:1", "turn:1", "turn:1:tool:call-a");
    client.letThrough();
    await pending;

    const out = readOut(api);
    assert.equal(out.find((item) => item.key === "initial_prompt").open, true,
        "在飞窗口里刚展开的卡片不能被刷新折回");
    assert.deepEqual(out.find((item) => item.key === "turn:1").panels, [
        "turn:1=turn:1:tool:call-a",
    ], "在飞窗口里刚点开的工具面板必须保持打开");
    assert.deepEqual(out.find((item) => item.key === "turn:2").panels, [
        "turn:2=turn:2:tool:call-c",
    ], "窗口之前放下的面板同样要保持");
});

test("切走再切回:按轮选中的工具面板从该节点自己的存档里回来", async () => {
    const client = makeClient((nodeId) => detailPayload(nodeId, v1Turns()));
    const api = loadApp({ apiClient: client });
    await firstPaint(api);

    stepByKey(api, "turn:1").open = true;
    openChip(api, "turn:2", "turn:2", "turn:2:tool:call-c");
    // 树上来回换节点时,离开的那一步会把当前节点的展开态存档（存档是要过一遍归一的）。
    api.stashTaskDetailViewState({ nodeId: "n1" });

    api.S.selectedNodeId = "n2";
    api.S.taskNodeDetails = {};
    await refresh(api, client, { node_id: "n2", state: "in_progress" }, { preserveViewState: false });

    api.S.selectedNodeId = "n1";
    await refresh(api, client, { node_id: "n1", state: "in_progress" }, { preserveViewState: false });

    const out = readOut(api);
    assert.equal(out.find((item) => item.key === "turn:1").open, true,
        "切回来时用户展开的工具组必须按存档回来");
    assert.deepEqual(out.find((item) => item.key === "turn:2").panels, [
        "turn:2=turn:2:tool:call-c",
    ], "按轮选中的工具面板必须一起进存档,否则切回来只剩第一轮");
});

test("换成另一个节点时按该节点自己的存档起板", async () => {
    const client = makeClient((nodeId) => detailPayload(nodeId, v1Turns()));
    const api = loadApp({ apiClient: client });
    await firstPaint(api);
    stepByKey(api, "turn:1").open = true;
    openChip(api, "turn:2", "turn:2", "turn:2:tool:call-c");

    api.S.selectedNodeId = "n2";
    api.S.taskNodeDetails = {};
    await refresh(api, client, { node_id: "n2", state: "in_progress" }, { preserveViewState: false });

    const out = readOut(api);
    assert.equal(out.find((item) => item.key === "turn:1").open, false,
        "另一个节点必须按自己的默认档起板,不能继承上一节点的展开");
    assert.deepEqual(out.find((item) => item.key === "turn:2").panels, [],
        "另一个节点不能继承上一节点选中的工具面板");
});

test("节点详情头部写与会话页同款的 token 读数行", async () => {
    const client = makeClient((nodeId) => detailPayload(nodeId, v1Turns()));
    const api = loadApp({ apiClient: client });
    await firstPaint(api);

    // 这一行原来印的是「第N轮树 | 最新 | x/y 完成 | 共 N 轮」；文案必须由 app bundle
    // 里的 buildTokenUsageParts 单点产出,节点页不许再抄一份。
    assert.equal(
        api.U.adTokenSummary.textContent,
        "输入 1.2k · 缓存命中 800 / 40.0% · 输出 340 · 轮数 2",
    );
});

// 「读取记忆」面板:note 行的展开态必须和卡片的开合、按轮选中的面板一样活过刷新。
function noteTool(id, notes) {
    return {
        tool_call_id: id,
        tool_name: "memory_note",
        status: "success",
        arguments_text: JSON.stringify({ ref: Object.keys(notes)[0] }),
        output_text: JSON.stringify({ notes }),
    };
}

function noteTurns(execStatus, execOutput) {
    return [
        turn(1, [[noteTool("call-n", { n1a2b3: "# 第一份\n正文一", n4c5d6: "# 第二份\n正文二" })]]),
        turn(2, [[tool("call-c", "exec", execStatus, execOutput)]]),
    ];
}

function noteRows(api, stepKey) {
    return stepByKey(api, stepKey).querySelectorAll(".task-trace-note-details");
}

test("工具刷新后:读取记忆面板里已展开的 note 正文不被折回", async () => {
    const client = makeClient((nodeId) => detailPayload(nodeId, noteTurns("success", "done")));
    const api = loadApp({ apiClient: client });
    api.S.currentTaskId = "t1";
    api.S.selectedNodeId = "n1";
    api.S.taskNodeDetails = { n1: detailPayload("n1", noteTurns("running", "")) };
    await api.showAgent({ node_id: "n1", title: "n1", state: "in_progress" }, { preserveViewState: false });

    // 用户:点开「读取记忆」面板,展开其中第二行 note 正文。
    openChip(api, "turn:1", "turn:1", "turn:1:tool:call-n");
    assert.equal(noteRows(api, "turn:1").length, 2, "读取记忆面板必须渲染出两行 note");
    noteRows(api, "turn:1")[1].open = true;

    // 另一轮的工具刷新:整张列表按新签名换代重建。
    await refresh(api, client, { node_id: "n1", state: "in_progress" }, { preserveViewState: true, forceRefresh: true });

    assert.deepEqual(noteRows(api, "turn:1").map((row) => row.open), [false, true],
        "刷新后必须仍停在用户点开的那一行,没点过的行不能被顺手打开");
});

test("读取记忆的展开态穿过视图态归一与存档", async () => {
    const client = makeClient((nodeId) => detailPayload(nodeId, noteTurns("success", "done")));
    const api = loadApp({ apiClient: client });
    api.S.currentTaskId = "t1";
    api.S.selectedNodeId = "n1";
    api.S.taskNodeDetails = { n1: detailPayload("n1", noteTurns("running", "")) };
    await api.showAgent({ node_id: "n1", title: "n1", state: "in_progress" }, { preserveViewState: false });

    openChip(api, "turn:1", "turn:1", "turn:1:tool:call-n");
    noteRows(api, "turn:1")[1].open = true;
    // 存档要过一遍归一:note 账本不在归一后的字段里,切走再切回就只剩默认档。
    api.stashTaskDetailViewState({ nodeId: "n1" });
    assert.equal(
        JSON.stringify(
            api.normalizeTaskDetailViewState(api.S.taskDetailViewStates["t1::n1"]).traceItems
                .flatMap((item) => item.noteOpenKeys),
        ),
        JSON.stringify(["ref:n4c5d6#0"]),
        "note 展开账本必须穿过归一",
    );

    api.S.selectedNodeId = "n2";
    api.S.taskNodeDetails = {};
    await refresh(api, client, { node_id: "n2", state: "in_progress" }, { preserveViewState: false });

    api.S.selectedNodeId = "n1";
    api.S.taskNodeDetails = { n1: detailPayload("n1", noteTurns("success", "done")) };
    await refresh(api, client, { node_id: "n1", state: "in_progress" }, { preserveViewState: false });

    assert.deepEqual(noteRows(api, "turn:1").map((row) => row.open), [false, true],
        "切回来时用户展开的 note 正文必须按存档回来");
});
