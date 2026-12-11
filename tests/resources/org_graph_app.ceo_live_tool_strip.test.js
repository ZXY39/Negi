const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 在飞工具条带的四条契约（2026-12-11 起）：
// 1) 同一批连续 tool_start → 条带里 append-only 加 chip，顺序 = 到达顺序；
// 2) 终态帧只改 chip 的 class 与左侧图标，children、data-tool-call-id 序列、标题都不变；
// 3) 批次关闭后账本已接手的 chip（连同它的面板）才退场，仍在跑的那颗留下；
// 4) 展开面板只改条带下方，条带的 children 一个不动。

const APP_CODE = readFrontendSources(["app"]).join("\n");
const TASK_VIEW_CODE = readFrontendSources(["task_view"]).join("\n");

class StubElement {}

function dataKey(name) {
    return name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
}

class StubHTMLElement extends StubElement {
    constructor(tag = "div") {
        super();
        this.tagName = String(tag).toUpperCase();
        this.dataset = {};
        this.style = {};
        this.attributes = {};
        this.children = [];
        this.hidden = false;
        this.textContent = "";
        this.className = "";
        this.parentElement = null;
        this.scrollLeft = 0;
        this._innerHTML = "";
        this._listeners = new Map();
        this.classList = {
            add: (name) => this._setClass(name, true),
            remove: (name) => this._setClass(name, false),
            toggle: (name, force) => this._setClass(name, force === undefined ? !this._hasClass(name) : !!force),
            contains: (name) => this._hasClass(name),
        };
    }

    _tokens() {
        return String(this.className || "").split(/\s+/).filter(Boolean);
    }

    _hasClass(name) {
        return this._tokens().includes(name);
    }

    _setClass(name, on) {
        const tokens = new Set(this._tokens());
        if (on) tokens.add(name);
        else tokens.delete(name);
        this.className = Array.from(tokens).join(" ");
        return on;
    }

    set innerHTML(value) {
        this._innerHTML = String(value);
    }

    get innerHTML() {
        return this._innerHTML;
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
        if (String(name).startsWith("data-")) this.dataset[dataKey(String(name))] = String(value);
    }

    getAttribute(name) {
        return Object.prototype.hasOwnProperty.call(this.attributes, name) ? this.attributes[name] : null;
    }

    appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
    }

    insertBefore(child, ref) {
        const index = ref ? this.children.indexOf(ref) : -1;
        child.parentElement = this;
        if (index < 0) this.children.push(child);
        else this.children.splice(index, 0, child);
        return child;
    }

    replaceChild(next, previous) {
        const index = this.children.indexOf(previous);
        if (index < 0) this.children.push(next);
        else {
            this.children[index] = next;
            previous.parentElement = null;
        }
        next.parentElement = this;
        return previous;
    }

    removeChild(child) {
        const index = this.children.indexOf(child);
        if (index >= 0) this.children.splice(index, 1);
        if (child.parentElement === this) child.parentElement = null;
        return child;
    }

    remove() {
        if (this.parentElement) this.parentElement.removeChild(this);
        this.removed = true;
    }

    _matches(selector) {
        const part = String(selector || "").trim();
        if (!part) return false;
        return part.split(".").filter(Boolean).every((token) => this._hasClass(token));
    }

    _collect(selector) {
        const parts = String(selector || "").trim().split(/\s+/);
        const last = parts[parts.length - 1];
        const ancestors = parts.slice(0, -1);
        const hits = [];
        const walk = (node) => {
            (node.children || []).forEach((child) => {
                if (!(child instanceof StubHTMLElement)) return;
                if (child._matches(last)) {
                    let cursor = child.parentElement;
                    let ok = ancestors.length === 0;
                    while (!ok && cursor) {
                        ok = cursor._matches(ancestors[ancestors.length - 1]);
                        cursor = cursor.parentElement;
                    }
                    if (ok) hits.push(child);
                }
                walk(child);
            });
        };
        walk(this);
        return hits;
    }

    querySelector(selector) {
        return this._collect(selector)[0] || null;
    }

    querySelectorAll(selector) {
        return this._collect(selector);
    }

    closest(selector) {
        let node = this;
        while (node) {
            if (node instanceof StubHTMLElement && node._matches(selector)) return node;
            node = node.parentElement;
        }
        return null;
    }

    contains(node) {
        if (node === this) return true;
        return (this.children || []).some((child) => child?.contains?.(node));
    }

    addEventListener(type, handler) {
        if (!this._listeners.has(type)) this._listeners.set(type, []);
        this._listeners.get(type).push(handler);
    }

    fire(type, extra = {}) {
        (this._listeners.get(type) || []).forEach((handler) => handler({ type, target: this, preventDefault() {}, ...extra }));
    }
}

class StubHTMLButtonElement extends StubHTMLElement {}

class StubDocument {
    getElementById() { return null; }
    createElement(tag) {
        return String(tag).toLowerCase() === "button" ? new StubHTMLButtonElement("button") : new StubHTMLElement(tag);
    }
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
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        ApiClient: {
            getCeoToolArguments: async () => ({ arguments_text: "" }),
            getCeoToolOutput: async () => ({ output_text: "" }),
            friendlyErrorMessage: (error, fallback) => String(fallback || ""),
        },
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        structuredClone: global.structuredClone,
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
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${TASK_VIEW_CODE}\n${APP_CODE}\nthis.__testExports = { applyCeoToolEventToTurn, toggleCeoToolStepOutput, pruneCeoLiveToolSteps, recordToolExpansion, getTurnExpansion, syncCeoLiveStripEdgeFade, ceoLiveStripScrollGap, ceoToolCallKey, renderExecutionRoundToolChip, renderExecutionRoundToolStrip, renderTurnRoundBlock, traceTurnRoundKey, buildTurnGroupDescriptors, HTMLElement, S };`,
        context
    );
    return context.__testExports;
}

function makeTurn() {
    return {
        listEl: new StubHTMLElement("div"),
        flowEl: { hidden: true },
        metaEl: new StubHTMLElement("div"),
        textEl: new StubHTMLElement("div"),
        footerEl: null,
        toggleEl: null,
        steps: 0,
        hasError: false,
        liveToolStepsEl: null,
        lastExecutionTraceSummary: null,
        railTurns: [],
        source: "user",
        turnId: "turn-strip",
    };
}

function startFrame(index, toolName = "exec", turnSeq) {
    const frame = {
        tool_name: toolName,
        status: "running",
        kind: "tool_start",
        tool_call_id: `call_strip_${index}`,
        tool_purpose: `probe ${index}`,
        arguments_text: `${toolName} (path=C:/temp/ceo/f${index})`,
        arguments_path: `C:/temp/ceo/f${index}`,
        timestamp: new Date(2026, 11, 11, 9, 0, index).toISOString(),
        source: "user",
    };
    if (turnSeq !== undefined) frame.turn_seq = turnSeq;
    return frame;
}

function endFrame(index, status = "success") {
    return {
        tool_name: "exec",
        status,
        kind: "tool_end",
        tool_call_id: `call_strip_${index}`,
        text: status === "success" ? "ok" : "boom",
        timestamp: new Date(2026, 11, 11, 9, 1, index).toISOString(),
        source: "user",
    };
}

function liveRounds(turn) {
    return Array.from(turn.liveToolStepsEl?.children || []);
}

function roundStrip(round) {
    return Array.from(round?.children || []).find((el) => el.classList?.contains?.("task-trace-live-strip")) || null;
}

function roundPanels(round) {
    return Array.from(round?.children || []).find((el) => el.classList?.contains?.("task-trace-round-panels")) || null;
}

function roundChips(round) {
    return Array.from(roundStrip(round)?.children || []);
}

// 所有条带里的 chip：轮次升序 + 轮内到达顺序。
function stripChildren(turn) {
    return liveRounds(turn).flatMap((round) => roundChips(round));
}

function callIdSeq(nodes) {
    return nodes.map((node) => String(node?.dataset?.toolCallId || ""));
}

test("同一批连续 3 个 tool_start：条带里三颗 chip，顺序 = 到达顺序", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 3; index += 1) {
        applyCeoToolEventToTurn(turn, startFrame(index));
    }

    const chips = stripChildren(turn);
    assert.equal(chips.length, 3, "每个 tool_start 加一颗 chip");
    chips.forEach((chip) => {
        assert.equal(chip.tagName, "BUTTON", "chip 是账本同款按钮");
        assert.match(chip.className, /task-trace-round-chip/);
        assert.doesNotMatch(chip.className, /interaction-step/, "不再建竖排 div.interaction-step");
    });
    assert.deepEqual(callIdSeq(chips), ["call_strip_1", "call_strip_2", "call_strip_3"]);
    // 标题也按到达顺序落：exec 带 purpose 时只画那一句动机（与账本同一条规则）。
    assert.deepEqual(
        chips.map((chip) => String(chip.querySelector(".task-trace-round-chip-title")?.textContent || "")),
        ["probe 1", "probe 2", "probe 3"],
    );
    // 一条批次只有一条条带（这一批不带轮号）：同一批不会再开第二个容器。
    const rounds = liveRounds(turn);
    assert.equal(rounds.length, 1, "缺 turn_seq 时整批落在同一条条带里");
    assert.equal(roundChips(rounds[0]).length, 3);
    assert.equal(turn.liveToolStepsEl.className, "task-trace-live-steps");
    // 面板按同一顺序挂在条带下方，一次一颗。
    const panels = Array.from(roundPanels(rounds[0])?.children || []);
    assert.equal(panels.length, 3);
    assert.deepEqual(panels.map((panel) => panel.dataset.toolKey), ["call_strip_1", "call_strip_2", "call_strip_3"]);
    panels.forEach((panel) => assert.equal(panel.hidden, true));
});

test("终态帧只改 class 与图标：children、id 序列、标题都不变", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 3; index += 1) {
        applyCeoToolEventToTurn(turn, startFrame(index));
    }
    const before = stripChildren(turn);
    const beforeIds = callIdSeq(before);
    const beforeTitles = before.map((chip) => String(chip.querySelector(".task-trace-round-chip-title")?.textContent || ""));
    const beforeIcons = before.map((chip) => String(chip.querySelector(".tool-status-icon")?.dataset?.iconName || ""));

    applyCeoToolEventToTurn(turn, endFrame(2));

    const after = stripChildren(turn);
    assert.equal(after.length, 3, "终态帧不新增也不删除 chip");
    assert.deepEqual(callIdSeq(after), beforeIds, "data-tool-call-id 序列不变");
    // 就是同一批元素：位置、顺序都没有换。
    after.forEach((chip, index) => assert.equal(chip, before[index]));
    assert.deepEqual(
        after.map((chip) => String(chip.querySelector(".task-trace-round-chip-title")?.textContent || "")),
        beforeTitles,
        "标题不因状态变化而改字",
    );
    // 第二颗已经是完成态，其余仍在跑。
    assert.match(after[1].className, /\bsuccess\b/);
    assert.equal(after[1].dataset.traceStatus, "success");
    assert.match(after[0].className, /\brunning\b/);
    const afterIconNames = after.map((chip) => String(chip.querySelector(".tool-status-icon")?.dataset?.iconName || ""));
    assert.deepEqual(afterIconNames, [beforeIcons[0], "check", beforeIcons[2]], "只有这一颗的左侧图标换成 √");
    assert.equal(after[1].querySelector(".task-trace-round-chip-title").textContent, beforeTitles[1]);
});

test("批次关闭后只摘账本已接手的 chip（连面板），仍在跑的那颗留在条带里", () => {
    const { applyCeoToolEventToTurn, pruneCeoLiveToolSteps } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 3; index += 1) {
        applyCeoToolEventToTurn(turn, startFrame(index));
    }
    const [first, second, third] = stripChildren(turn);
    const firstPanel = first.livePanelEl;
    const thirdPanel = third.livePanelEl;

    // 账本只接走了前两颗（第三颗还在跑，账本里还没有它）。
    turn.lastExecutionTraceSummary = {
        turns: [{ tools: [
            { tool_name: "exec", tool_call_id: "call_strip_1|fc_1" },
            { tool_name: "exec", tool_call_id: "call_strip_2|fc_2" },
        ] }],
    };

    // 批次还开着时一颗都不许动。
    turn.liveToolBatchOpen = true;
    pruneCeoLiveToolSteps(turn, turn.lastExecutionTraceSummary);
    assert.equal(stripChildren(turn).length, 3, "批次未结束时不得 prune 任何 chip");

    turn.liveToolBatchOpen = false;
    pruneCeoLiveToolSteps(turn, turn.lastExecutionTraceSummary);

    const remaining = stripChildren(turn);
    assert.deepEqual(callIdSeq(remaining), ["call_strip_3"], "只退账本已接手的两颗，在跑的那颗留下");
    assert.equal(remaining[0], third);
    assert.equal(firstPanel.removed, true, "chip 退场时面板一起退");
    assert.equal(thirdPanel.removed, undefined, "仍在跑的 chip 的面板不动");
    void second;
});

test("批次关闭 + 账本接手：点开的面板按 tool_call_id 进入展开意图", () => {
    const { applyCeoToolEventToTurn, toggleCeoToolStepOutput, pruneCeoLiveToolSteps, getTurnExpansion, S } = loadApp();
    S.activeSessionId = "s1";
    const turn = makeTurn();

    for (let index = 1; index <= 3; index += 1) {
        applyCeoToolEventToTurn(turn, startFrame(index));
    }
    // 用户点开了第二颗。
    toggleCeoToolStepOutput(stripChildren(turn)[1]);
    const intent = getTurnExpansion(turn);
    assert.deepEqual(Object.keys(intent.tools), ["call_strip_2"], "面板按 tool_call_id 进入展开意图");

    const liveOrder = callIdSeq(stripChildren(turn));
    turn.lastExecutionTraceSummary = {
        turns: [{ tools: liveOrder.map((id, index) => ({ tool_name: "exec", tool_call_id: `${id}|fc_${index}` })) }],
    };
    turn.liveToolBatchOpen = false;
    pruneCeoLiveToolSteps(turn, turn.lastExecutionTraceSummary);

    assert.equal(stripChildren(turn).length, 0, "账本全接手后条带退空");
    // 账本提交顺序与在飞条带一致：交接只是「藏起来那份出现」。
    assert.deepEqual(
        turn.lastExecutionTraceSummary.turns[0].tools.map((tool) => String(tool.tool_call_id).split("|")[0]),
        liveOrder,
    );
    // 容器连同它下面那一轮一起从 DOM 上摘掉，别留一格空行距。
    assert.equal(turn.liveToolStepsEl, null, "空容器释放后不再保留旧引用");
    assert.equal(liveRounds(turn).length, 0);
});

test("展开面板只改条带下方：条带 children 一个不动", () => {
    const { applyCeoToolEventToTurn, toggleCeoToolStepOutput } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 3; index += 1) {
        applyCeoToolEventToTurn(turn, startFrame(index));
    }
    const before = stripChildren(turn);
    const beforeIds = callIdSeq(before);

    toggleCeoToolStepOutput(before[1]);

    const after = stripChildren(turn);
    assert.equal(after.length, 3, "展开不新增 chip");
    assert.deepEqual(callIdSeq(after), beforeIds, "展开不改条带顺序");
    after.forEach((chip, index) => assert.equal(chip, before[index]));
    // 面板在条带外面：不是 chip 的子节点，挂在本轮条带下方。
    const panel = before[1].livePanelEl;
    assert.equal(panel.hidden, false);
    assert.equal(panel.parentElement, roundPanels(liveRounds(turn)[0]));
    assert.equal(before[1].querySelector(".task-trace-round-panel"), null);
    // 条带上没有任何 chip 因为展开而变宽/换类（只有选中态跟着切）。
    assert.match(before[1].className, /is-active/);
});

// 三处同形（计划 6.5）：在飞 chip、账本 chip、节点详情 chip 必须出自同一份构建契约。
// 账本与节点详情本来就同一条渲染（renderTurnRoundBlock → renderExecutionRoundToolStrip →
// renderExecutionRoundToolChip）；这条断言把在飞那一侧也钉到同一份模型上，防两侧漂移。
test("节点详情 chip、账本 chip、在飞 chip 出自同一份构建契约", () => {
    const {
        applyCeoToolEventToTurn,
        renderExecutionRoundToolChip,
        renderExecutionRoundToolStrip,
        renderTurnRoundBlock,
    } = loadApp();
    const round = { round_id: "turn:1", seq: 1 };
    const tools = [
        { tool_call_id: "call_same_1", tool_name: "exec", status: "success", arguments_text: '{"command": "ls"}' },
        {
            tool_call_id: "call_same_2",
            tool_name: "content_open",
            status: "running",
            arguments_text: 'content_open (path=C:/temp/ceo/a.md)',
            arguments_path: "C:/temp/ceo/a.md",
        },
    ];
    const squash = (html) => String(html).replace(/\s+/g, " ").trim();

    // ① 节点详情那条（renderTurnRoundBlock）与账本条带是同一次渲染，chip 逐个来自同一个函数。
    const ledgerStrip = squash(renderExecutionRoundToolStrip(round, tools));
    const nodeDetailBlock = squash(renderTurnRoundBlock({ seq: 1, tools }));
    assert.ok(nodeDetailBlock.includes(ledgerStrip), "节点详情与账本是同一次 chip 渲染");
    tools.forEach((tool, index) => {
        const chipHtml = squash(renderExecutionRoundToolChip(round, tool, index));
        assert.ok(ledgerStrip.includes(chipHtml), `账本条带必须由 renderExecutionRoundToolChip 拼出第 ${index} 颗`);
        assert.ok(nodeDetailBlock.includes(chipHtml), `节点详情必须由同一个函数拼出第 ${index} 颗`);
    });

    // ② 在飞 chip 与账本 chip：同一跳工具，标题 / 状态类 / 左侧图标逐项一致。
    const turn = makeTurn();
    const liveChips = [
        applyCeoToolEventToTurn(turn, {
            tool_name: "exec",
            tool_call_id: "call_same_1",
            status: "success",
            kind: "tool_end",
            output_text: "ok",
            timestamp: new Date(2026, 11, 11, 10, 0, 1).toISOString(),
        }),
        applyCeoToolEventToTurn(turn, {
            tool_name: "content_open",
            tool_call_id: "call_same_2",
            status: "running",
            kind: "tool_start",
            arguments_text: 'content_open (path=C:/temp/ceo/a.md)',
            arguments_path: "C:/temp/ceo/a.md",
            timestamp: new Date(2026, 11, 11, 10, 0, 2).toISOString(),
        }),
    ];
    const ledgerChips = tools.map((tool, index) => squash(renderExecutionRoundToolChip(round, tool, index)));
    const ledgerTitle = (html) => /task-trace-round-chip-title">([^<]*)</.exec(html)[1];
    const ledgerIconClass = (html) => /class="((?:tool-status-icon|task-trace-round-chip-kind)[^"]*)"/.exec(html)[1];
    const ledgerIconName = (html) => /data-lucide="([^"]*)"/.exec(html)[1];

    liveChips.forEach((chip, index) => {
        const html = ledgerChips[index];
        assert.equal(chipTitleOf(chip), ledgerTitle(html), "在飞与账本同标题");
        const icon = chip.querySelector(".tool-status-icon") || chip.querySelector(".task-trace-round-chip-kind");
        assert.equal(icon.className, ledgerIconClass(html), "在飞与账本同一个图标格");
        assert.equal(icon.dataset.iconName, ledgerIconName(html), "在飞与账本同一个图标名");
        assert.match(chip.className, new RegExp(`\\b${tools[index].status}\\b`), "在飞与账本同一个状态类");
        // 账本 chip 带 data-tool-call-id：在飞 chip 用同一个属性，交接/按 id 定位才一致。
        assert.match(html, new RegExp(`data-tool-call-id="${tools[index].tool_call_id}"`));
        assert.equal(chip.dataset.toolCallId, tools[index].tool_call_id);
    });
});

function chipTitleOf(chip) {
    return String(chip?.querySelector?.(".task-trace-round-chip-title")?.textContent || "");
}

test("右缘渐隐只按真实溢出量挂类，左侧内边距不动", () => {
    const { applyCeoToolEventToTurn, syncCeoLiveStripEdgeFade, ceoLiveStripScrollGap } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 6; index += 1) {
        applyCeoToolEventToTurn(turn, startFrame(index));
    }
    const strip = roundStrip(liveRounds(turn)[0]);

    // 未溢出：不画渐隐。
    strip.scrollWidth = 300;
    strip.clientWidth = 300;
    strip.scrollLeft = 0;
    syncCeoLiveStripEdgeFade(strip);
    assert.equal(strip.classList.contains("is-scrollable-right"), false);
    assert.equal(ceoLiveStripScrollGap(strip), 0);

    // 溢出且没滑到最右：画渐隐。
    strip.scrollWidth = 900;
    strip.scrollLeft = 0;
    syncCeoLiveStripEdgeFade(strip);
    assert.equal(strip.classList.contains("is-scrollable-right"), true);

    // 滑到最右：撤掉。
    strip.scrollLeft = 600;
    syncCeoLiveStripEdgeFade(strip);
    assert.equal(strip.classList.contains("is-scrollable-right"), false);
});

// 帧的形状照 `websocket_ceo._serialize_tool_event` 的实际出参拼：键名与类型都按那份来，
// 别只按"前端觉得该长什么样"造帧——序列化层漏一个键，这种用例才会红。
function serializedToolFrame({ index, turnSeq, status = "running", kind = "tool_start" }) {
    return {
        status,
        tool_name: "exec",
        text: kind === "tool_start" ? "exec (path=C:/temp/ceo/a)" : "ok",
        output_text: kind === "tool_start" ? "" : "ok",
        output_preview_text: "",
        arguments_text: "exec (path=C:/temp/ceo/a)",
        arguments_path: "C:/temp/ceo/a",
        timestamp: new Date(2026, 11, 11, 11, 0, index).toISOString(),
        tool_call_id: `call_serialized_${index}`,
        is_error: false,
        is_update: false,
        kind,
        source: "user",
        ...(turnSeq ? { turn_seq: turnSeq } : {}),
    };
}

test("按 ceo.agent.tool 帧的真实形状分组：1,1,2 → 2/1", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    applyCeoToolEventToTurn(turn, serializedToolFrame({ index: 1, turnSeq: 1 }));
    applyCeoToolEventToTurn(turn, serializedToolFrame({ index: 2, turnSeq: 1 }));
    applyCeoToolEventToTurn(turn, serializedToolFrame({ index: 3, turnSeq: 2 }));

    const rounds = liveRounds(turn);
    assert.deepEqual(rounds.map((round) => round.dataset.turnSeq), ["1", "2"]);
    assert.deepEqual(roundChips(rounds[0]).map((chip) => chip.dataset.toolCallId), [
        "call_serialized_1",
        "call_serialized_2",
    ]);
    assert.deepEqual(roundChips(rounds[1]).map((chip) => chip.dataset.toolCallId), ["call_serialized_3"]);
});

test("旧序列化层（帧上没 turn_seq）落到同一条单条带", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 3; index += 1) {
        applyCeoToolEventToTurn(turn, serializedToolFrame({ index, turnSeq: 0 }));
    }

    const rounds = liveRounds(turn);
    assert.equal(rounds.length, 1);
    assert.equal(rounds[0].dataset.turnSeq, "0");
    assert.equal(roundChips(rounds[0]).length, 3);
});

// 帧上的 `turn_seq`（= 账本 seq）决定落在哪一条：同一轮横排，换轮另起一条纵排。
// 老帧没有这个键时整条退成一条（第 0 轮），前端不必等后端进程重启。

test("两轮工具（turn_seq 1,1,2）→ 两条条带，chip 分布 2/1", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    applyCeoToolEventToTurn(turn, startFrame(1, "exec", 1));
    applyCeoToolEventToTurn(turn, startFrame(2, "exec", 1));
    applyCeoToolEventToTurn(turn, startFrame(3, "exec", 2));

    const rounds = liveRounds(turn);
    assert.equal(rounds.length, 2, "同一个 turn_seq 复用一条条带，换了号才另起一条");
    assert.deepEqual(rounds.map((round) => round.dataset.turnSeq), ["1", "2"]);
    assert.deepEqual(roundChips(rounds[0]).map((chip) => chip.dataset.toolCallId), ["call_strip_1", "call_strip_2"]);
    assert.deepEqual(roundChips(rounds[1]).map((chip) => chip.dataset.toolCallId), ["call_strip_3"]);
    // 每轮有自己的一条条带与一套面板容器。
    rounds.forEach((round) => {
        assert.ok(roundStrip(round), "每一轮都有自己的条带");
        assert.ok(roundPanels(round), "每一轮都有自己的面板容器");
    });
    // 面板容器在两个类名下都在：账本那份（视觉沿用）+ 在飞自己的入口
    // （`task-trace-live-panels`，验收与采集靠它按轮定位）。
    rounds.forEach((round) => {
        const panels = roundPanels(round);
        assert.match(panels.className, /task-trace-round-panels/, "沿用账本那份排法");
        assert.match(panels.className, /task-trace-live-panels/, "在飞容器要有自己的类名");
    });
    // 容器是纵向排（CSS 一条规则），chip 不再直接挂在容器上。
    assert.equal(turn.liveToolStepsEl.children.length, 2);
});

test("缺 turn_seq 的帧退回单条带：不因为「没号」另起一轮", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    for (let index = 1; index <= 3; index += 1) {
        applyCeoToolEventToTurn(turn, startFrame(index));
    }
    // 老进程还在跑：轮号一会出现、一会没有，缺号的仍然落在第 0 轮这条单条带上。
    applyCeoToolEventToTurn(turn, startFrame(4, "exec", 1));

    const rounds = liveRounds(turn);
    assert.deepEqual(rounds.map((round) => round.dataset.turnSeq), ["0", "1"]);
    assert.deepEqual(
        roundChips(rounds[0]).map((chip) => chip.dataset.toolCallId),
        ["call_strip_1", "call_strip_2", "call_strip_3"],
    );
});

test("终态帧不换条带：不带 turn_seq 的 tool_end 仍改原来那一颗", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    applyCeoToolEventToTurn(turn, startFrame(1, "exec", 1));
    applyCeoToolEventToTurn(turn, startFrame(2, "exec", 2));
    const before = liveRounds(turn).map((round) => roundChips(round).slice());

    // 账本帧（终态）不带轮号：按 tool_call_id 认身份，位置保持在第 1 轮那条条带上。
    applyCeoToolEventToTurn(turn, endFrame(1));

    const rounds = liveRounds(turn);
    assert.equal(rounds.length, 2, "终态帧不新开条带");
    assert.deepEqual(rounds.map((round) => round.dataset.turnSeq), ["1", "2"]);
    assert.equal(roundChips(rounds[0])[0], before[0][0], "还是同一颗 chip");
    assert.match(roundChips(rounds[0])[0].className, /\bsuccess\b/);
    assert.match(roundChips(rounds[0])[0].className, /task-trace-round-chip/);
});

test("轮号乱序到达时按号升序摆，不按到达顺序", () => {
    const { applyCeoToolEventToTurn } = loadApp();
    const turn = makeTurn();

    applyCeoToolEventToTurn(turn, startFrame(1, "exec", 2));
    // 暂存回放/迟到的帧带着更小的号：必须排在前面，不能被 append 到本轮下面。
    applyCeoToolEventToTurn(turn, startFrame(2, "exec", 1));

    assert.deepEqual(liveRounds(turn).map((round) => round.dataset.turnSeq), ["1", "2"]);
});

test("点第 1 轮的 chip，面板出现在第 1 轮的面板容器里，第 2 轮不受影响", () => {
    const { applyCeoToolEventToTurn, toggleCeoToolStepOutput } = loadApp();
    const turn = makeTurn();

    applyCeoToolEventToTurn(turn, startFrame(1, "exec", 1));
    applyCeoToolEventToTurn(turn, startFrame(2, "exec", 2));
    const rounds = liveRounds(turn);
    const firstChip = roundChips(rounds[0])[0];
    const secondChip = roundChips(rounds[1])[0];

    toggleCeoToolStepOutput(firstChip);

    assert.equal(firstChip.livePanelEl.hidden, false);
    assert.equal(firstChip.livePanelEl.parentElement, roundPanels(rounds[0]));
    assert.equal(secondChip.livePanelEl.hidden, true, "另一轮的面板不动");
    assert.equal(secondChip.livePanelEl.parentElement, roundPanels(rounds[1]));

    // 一次只开一颗：跨轮也收。
    toggleCeoToolStepOutput(secondChip);
    assert.equal(firstChip.livePanelEl.hidden, true, "展开另一轮的那颗时这一颗收回");
    assert.equal(secondChip.livePanelEl.hidden, false);
});

test("交接后顺序一致：两轮在飞 chip 全被账本接手，条带按轮退场", () => {
    const { applyCeoToolEventToTurn, pruneCeoLiveToolSteps } = loadApp();
    const turn = makeTurn();

    applyCeoToolEventToTurn(turn, startFrame(1, "exec", 1));
    applyCeoToolEventToTurn(turn, startFrame(2, "exec", 1));
    applyCeoToolEventToTurn(turn, startFrame(3, "exec", 2));
    const liveOrder = callIdSeq(stripChildren(turn));

    turn.lastExecutionTraceSummary = {
        turns: [
            { tools: [{ tool_name: "exec", tool_call_id: "call_strip_1|fc_1" }, { tool_name: "exec", tool_call_id: "call_strip_2|fc_2" }] },
            { tools: [{ tool_name: "exec", tool_call_id: "call_strip_3|fc_3" }] },
        ],
    };
    turn.liveToolBatchOpen = false;
    pruneCeoLiveToolSteps(turn, turn.lastExecutionTraceSummary);

    assert.deepEqual(callIdSeq(stripChildren(turn)), [], "账本接手后条带清空");
    assert.deepEqual(
        turn.lastExecutionTraceSummary.turns.flatMap((group) => (
            group.tools.map((tool) => String(tool.tool_call_id).split("|")[0])
        )),
        liveOrder,
        "账本按轮画出来的顺序与在飞时逐轮一致",
    );
    assert.equal(turn.liveToolStepsEl, null, "空容器释放后不再保留旧引用");
});

test("分组 descriptor 暴露纯 rounds 数据且不改变共享分组规则", () => {
    const { buildTurnGroupDescriptors, traceTurnRoundKey, renderTurnRoundBlock } = loadApp();
    const toolA = { tool_call_id: "call-a", tool_name: "exec", status: "success", output_text: "a" };
    const toolB = { tool_call_id: "call-b", tool_name: "exec", status: "success", output_text: "b" };

    const descriptors = buildTurnGroupDescriptors([
        { seq: 1, text: "先检查", status: "completed", tools: [toolA] },
        { seq: 2, text: "", status: "completed", tools: [toolB] },
        { seq: 3, text: "完成", status: "completed", tools: [] },
    ]);

    assert.equal(JSON.stringify(descriptors.map((step) => step.traceKey)), JSON.stringify(["turn:1", "turn:3"]));
    assert.equal(JSON.stringify(descriptors[0].rounds.map((round) => round.seq)), JSON.stringify([1, 2]));
    assert.equal(descriptors[0].rounds[0].tools[0], toolA);
    assert.equal(descriptors[0].rounds[1].tools[0], toolB);
    assert.equal(descriptors[1].rounds.length, 0);
    assert.equal(traceTurnRoundKey({ seq: 2 }), "turn:2");
    assert.match(renderTurnRoundBlock(descriptors[0].rounds[1]), /data-round-key="turn:2"/);
});

test("叙述前的工具轮 descriptor 保留 preamble 身份与 rounds", () => {
    const { buildTurnGroupDescriptors } = loadApp();
    const tool = { tool_call_id: "call-preamble", tool_name: "exec", status: "success", output_text: "ok" };

    const descriptors = buildTurnGroupDescriptors([
        { seq: 1, text: "", status: "completed", tools: [tool] },
        { seq: 2, text: "随后说明", status: "completed", tools: [] },
    ]);

    assert.equal(descriptors[0].traceKey, "turn:preamble");
    assert.equal(descriptors[0].bare, true);
    assert.equal(JSON.stringify(descriptors[0].rounds.map((round) => round.seq)), JSON.stringify([1]));
    assert.equal(descriptors[0].rounds[0].tools[0], tool);
    assert.equal(descriptors[1].rounds.length, 0);
});
