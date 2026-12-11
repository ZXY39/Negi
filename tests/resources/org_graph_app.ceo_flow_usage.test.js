const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 前门执行流程头部：本轮总时长（首个请求 → 最终文本输出），整秒自增；圆点与引导线同轴；在飞行不画轨道点。

const APP_CODE = readFrontendSources(["app"]).join("\n");
const CSS = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8").replace(/\r\n/g, "\n");

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.dataset = {};
        this.style = { cssText: "" };
        this.attributes = {};
    }

    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }

    appendChild(child) {
        this.appended = child;
        return child;
    }

    remove() {
        this.removed = true;
    }

    getBoundingClientRect() {
        return { top: 0, bottom: 0, height: 0, left: 0, right: 0, width: 0 };
    }
}

function loadApp() {
    const probe = {
        fontSize: "13.6px",
        baseline: 116,
        inkAbove: 10,
        inkBelow: 0,
        zoom: "1",
    };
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
        getComputedStyle: () => ({
            fontStyle: "normal",
            fontWeight: "600",
            fontSize: probe.fontSize,
            fontFamily: "Fira Sans",
            zoom: probe.zoom,
        }),
        document: {
            body: { appendChild() {} },
            getElementById: () => null,
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener: () => {},
            createElementNS: (ns, tag) => {
                const el = {
                    style: { cssText: "" },
                    attributes: {},
                    setAttribute(name, value) {
                        this.attributes[name] = String(value);
                    },
                    appendChild(child) {
                        this.child = child;
                        return child;
                    },
                    remove() {
                        this.removed = true;
                    },
                };
                if (String(tag).toLowerCase() === "text") {
                    // SVG 紧框：y=基线-墨高，高度=墨高+墨底。
                    el.getBBox = () => ({
                        x: 0,
                        y: 40 - probe.inkAbove,
                        width: 60,
                        height: probe.inkAbove + probe.inkBelow,
                    });
                }
                return el;
            },
            createElement: () => {
                const el = new StubHTMLElement();
                // 零尺寸基线探针：布局会把它摆在基线上，底边就是基线读数。
                el.getBoundingClientRect = () => ({ top: probe.baseline, bottom: probe.baseline, height: 0, left: 0, right: 0, width: 0 });
                return el;
            },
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
        structuredClone: global.structuredClone,
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => {
            callback();
            return 1;
        },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener: () => {},
        removeEventListener: () => {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}\nthis.__testExports = { formatCeoExecutionSeconds, ceoTurnElapsedSeconds, refreshCeoFlowUsage, refreshLiveDurationBadges, buildCeoRequestedAtByTurn, ceoFlowDotMetricsPx, ceoFlowFitLabel, syncCeoFlowDotGeometry, syncCeoFlowUsageWidth, setCeoTurnUsage, resolveCeoFlowToolUsageLabel, S, HTMLElement };`,
        context
    );
    return { ...context.__testExports, __probe: probe, __document: context.document };
}

const ISO = (ms) => new Date(ms).toISOString();

function makeTurn({ requestedAt = "", completedAt = "", finalized = false, source = "user", tools = [] } = {}) {
    return {
        source,
        finalized,
        flowEl: { hidden: false },
        flowUsageEl: { textContent: "" },
        requestedAt,
        completedAt,
        liveToolStepsEl: null,
        lastExecutionTraceSummary: tools.length ? { turns: [{ tools }] } : null,
    };
}

test("flow header duration stays whole seconds across minutes and hours", () => {
    const { formatCeoExecutionSeconds } = loadApp();

    assert.equal(formatCeoExecutionSeconds(0.4), "0s");
    assert.equal(formatCeoExecutionSeconds(59.9), "59s");
    assert.equal(formatCeoExecutionSeconds(172.4), "172s");
    assert.equal(formatCeoExecutionSeconds(3661), "3661s");
    assert.equal(formatCeoExecutionSeconds(0), "");
});

test("turn duration runs from the first request to the final output", () => {
    const { ceoTurnElapsedSeconds } = loadApp();
    const nowMs = Date.parse("2026-10-25T10:00:00+08:00");

    // 在飞：从请求时刻算到"现在"。
    const live = makeTurn({ requestedAt: ISO(nowMs - 65000) });
    assert.equal(ceoTurnElapsedSeconds(live, { nowMs }), 65);

    // 收尾：终点落在 completedAt，不再跟着时钟走。
    const done = makeTurn({
        requestedAt: ISO(nowMs - 65000),
        completedAt: ISO(nowMs - 23000),
        finalized: true,
    });
    assert.equal(ceoTurnElapsedSeconds(done, { nowMs }), 42);

    // 历史行没有完成时间：不给"到现在"的假读数。
    const stale = makeTurn({ requestedAt: ISO(nowMs - 65000), finalized: true, source: "history" });
    assert.equal(ceoTurnElapsedSeconds(stale, { nowMs }), null);

    // 在飞回合切出的头段：收不到 final 帧，按"到现在"继续走，与本轮续跑段同读数。
    const head = makeTurn({ requestedAt: ISO(nowMs - 65000), finalized: true });
    assert.equal(ceoTurnElapsedSeconds(head, { nowMs }), 65);
});

test("turn duration falls back to the earliest tool start when there is no request row", () => {
    const { ceoTurnElapsedSeconds } = loadApp();
    const nowMs = Date.parse("2026-10-25T10:00:00+08:00");
    const turn = makeTurn({
        tools: [
            { started_at: ISO(nowMs - 30000), finished_at: ISO(nowMs - 20000) },
            { started_at: ISO(nowMs - 50000), finished_at: ISO(nowMs - 45000) },
        ],
    });

    assert.equal(ceoTurnElapsedSeconds(turn, { nowMs }), 50);
});

test("flow header renders the turn duration and the live ticker refreshes it", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(Date.now() - 65000) });

    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s");

    turn.flowUsageEl.textContent = "";
    api.S.ceoPendingTurns = [turn];
    api.refreshLiveDurationBadges();
    assert.equal(turn.flowUsageEl.textContent, "65s");
});

function makeChipRow({ id = "", title = "", status = "success", finishedAt = "", hidden = false, live = false } = {}) {
    return {
        hidden,
        dataset: { toolCallId: id, traceStatus: status, finishedAt },
        querySelector: (selector) => (String(selector).includes("title") ? { textContent: title } : null),
        // 汇总行要分两件事：这颗 chip 藏没藏（宿主的 hidden / 整组 is-tool-shadowed），
        // 以及它是实时条带里的那颗、还是账本接手后的那颗。
        closest: (selector) => {
            const text = String(selector);
            if (text.includes("[hidden]") || text.includes("is-tool-shadowed")) return null;
            if (text.includes("task-trace-live-steps")) return live ? { className: "task-trace-live-steps" } : null;
            return null;
        },
    };
}

test("flow header reports the newest tool call, not the last one that finished", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(Date.now() - 65000) });

    // 还没有任何工具时只留秒数，不印一个 0。
    turn.listEl = { querySelectorAll: () => [] };
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s");

    // 并行发起：A 已收尾、B 还在跑 —— 报最新发起的那一跳（B），而不是最后收尾的 A。
    turn.listEl = {
        querySelectorAll: () => [
            makeChipRow({ id: "c1", title: "编辑 A 文件", status: "success", finishedAt: "2026-10-25T10:00:09+08:00" }),
            makeChipRow({ id: "c2", title: "写入 B 文件", status: "running" }),
        ],
    };
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0写入 B 文件");
});

test("a tool without a written title reads as a plain call sentence", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(Date.now() - 65000) });
    turn.listEl = {
        querySelectorAll: () => [
            makeChipRow({ title: "读取记忆", status: "success" }),
            makeChipRow({ title: "create_async_task", status: "success" }),
        ],
    };

    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0调用 create_async_task 工具");
});

test("a burst of finished tools lands once instead of strobing the header", async () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(Date.now() - 65000) });
    const rowsOf = (rows) => ({ querySelectorAll: () => rows });

    turn.listEl = rowsOf([makeChipRow({ title: "读取记忆", status: "success" })]);
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0读取记忆");

    // 间隔窗口里换了下一条：先不动字，窗口结束后再落到最新那一条。
    turn.listEl = rowsOf([makeChipRow({ title: "编辑 C 文件", status: "success" })]);
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0读取记忆");

    await new Promise((resolve) => setTimeout(resolve, 260));
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0编辑 C 文件");
});

test("completion time freezes the header at the final duration", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(Date.now() - 65000) });

    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s");

    api.setCeoTurnUsage(turn, null, { completedAt: ISO(Date.now() - 23000) });
    assert.equal(turn.flowUsageEl.textContent, "42s");
});

test("history pairing takes the earliest request row of a turn", () => {
    const { buildCeoRequestedAtByTurn } = loadApp();
    const map = buildCeoRequestedAtByTurn([
        { role: "user", turn_id: "t1", timestamp: "2026-10-25T10:00:09+08:00" },
        { role: "user", turn_id: "t1", timestamp: "2026-10-25T10:00:03+08:00" },
        { role: "assistant", turn_id: "t1", timestamp: "2026-10-25T10:01:00+08:00", turns: [] },
        { role: "user", turn_id: "t2", timestamp: "2026-10-25T11:00:00+08:00" },
    ]);

    assert.equal(map.get("t1"), Date.parse("2026-10-25T10:00:03+08:00"));
    assert.equal(map.get("t2"), Date.parse("2026-10-25T11:00:00+08:00"));
});

test("dot metrics follow the measured baseline and the ink box", () => {
    const api = loadApp();
    const usage = new api.HTMLElement();
    // 盒子 100..123，基线 116 → 基线距盒顶 16；墨高 10/墨底 0 → 墨迹半高 5。
    usage.getBoundingClientRect = () => ({ top: 100, bottom: 123, height: 23, left: 0, right: 20, width: 20 });
    assert.deepEqual({ ...api.ceoFlowDotMetricsPx(usage) }, { baselineFromBoxTop: 16, inkHalf: 5 });

    // 换字号/字体：基线 120、墨高 12/墨底 1 → 墨迹半高 5.5、基线距盒顶 20。
    api.__probe.fontSize = "20px";
    api.__probe.baseline = 120;
    api.__probe.inkAbove = 12;
    api.__probe.inkBelow = 1;
    assert.deepEqual({ ...api.ceoFlowDotMetricsPx(usage) }, { baselineFromBoxTop: 20, inkHalf: 5.5 });
});

test("live tool rows carry no rail status dot", () => {
    // 在飞调用现在是账本同款 .task-trace-round-chip：竖排 .interaction-step 那一套已经整段退场，
    // chip 自身也不带轨道状态点。
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step\s*\{/);
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step::before\s*\{/);
    assert.doesNotMatch(CSS, /\.task-trace-round-chip::before\s*\{/);
});

test("flow dot and guide line are painted from one box", () => {
    const usage = /\.interaction-flow-usage\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(usage, "usage rule not found");
    // 秒数行与下方正文/工具同轴：列表 6 + 条目 4 + 正文列 22。
    assert.match(usage[1], /padding-left:\s*32px/);
    // 旁边报的是工具名字，长短不一：单行 + 省略号，行高不跟着标题长短变。
    assert.match(usage[1], /white-space:\s*nowrap/);
    assert.match(usage[1], /text-overflow:\s*ellipsis/);
    assert.match(usage[1], /min-width:\s*0/);
    // 不参与 flex 收缩（否则永远够不到正文右缘），默认上限是整行宽 + 汇总行右内缩，
    // 并用负右边距抵消那段内缩；脚本按正文右缘算出的 max-width 再覆盖上限。
    assert.match(usage[1], /flex:\s*0 0 auto/);
    assert.match(usage[1], /max-width:\s*calc\(100% \+ var\(--ceo-flow-summary-inset/);
    assert.match(usage[1], /margin-right:\s*calc\(-1 \* var\(--ceo-flow-summary-inset/);

    const guide = /\.interaction-flow-guide\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(guide, "guide rule not found");
    assert.match(guide[1], /left:\s*calc\(var\(--ceo-flow-dot-x, 8\.5px\) - 4\.5px\)/);
    assert.match(guide[1], /top:\s*calc\(var\(--ceo-flow-dot-y, 23\.5px\) - 4\.5px\)/);
    assert.match(guide[1], /width:\s*9px/);
    // 圆点是写死 9×9 的 SVG 背景：不随盒子高度变形成椭圆。
    assert.match(guide[1], /background-image:\s*url\("data:image\/svg\+xml/);
    assert.match(guide[1], /background-size:\s*9px 9px/);
    assert.doesNotMatch(CSS, /\.interaction-flow-guide::before\s*\{/);

    const line = /\.interaction-flow-guide::after\s*\{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(line, "line rule not found");
    assert.match(line[1], /left:\s*4px/);
    assert.match(line[1], /width:\s*1px/);
    assert.match(line[1], /transform:\s*scaleY\(0\)/);
    assert.match(CSS, /\.interaction-flow\[open\] \.interaction-flow-guide::after\s*\{[\s\S]*?scaleY\(1\)/);
    assert.doesNotMatch(CSS, /\.interaction-flow::before\s*\{/);
    assert.doesNotMatch(CSS, /\.interaction-flow-chevron/);
});

test("dot geometry derives its center from the seconds box and the measured lift", () => {
    const api = loadApp();
    const props = {};
    api.__document.documentElement = {
        style: {
            setProperty: (name, value) => { props[name] = value; },
            removeProperty: (name) => { delete props[name]; },
        },
    };
    const flow = { offsetParent: {}, getBoundingClientRect: () => ({ top: 60, height: 47 }) };
    const usage = new api.HTMLElement();
    usage.closest = () => flow;
    usage.getBoundingClientRect = () => ({ top: 100, height: 23 });
    api.__document.querySelectorAll = () => [usage];

    api.syncCeoFlowDotGeometry();

    // 圆心 = 秒数盒中心 (100-60) + 23/2 = 51.5，再减 Fira Sans 的 0.5px 抬升。
    assert.equal(props["--ceo-flow-dot-y"], "51px");
});

test("dot center is measured in local pixels so any UI zoom keeps the same alignment", () => {
    const api = loadApp();
    const props = {};
    api.__document.documentElement = {
        style: {
            setProperty: (name, value) => { props[name] = value; },
            removeProperty: (name) => { delete props[name]; },
        },
    };
    const flow = { offsetParent: {}, getBoundingClientRect: () => ({ top: 60, height: 47 }) };
    const usage = new api.HTMLElement();
    usage.closest = () => flow;
    usage.getBoundingClientRect = () => ({ top: 100, height: 23 });
    api.__document.querySelectorAll = () => [usage];

    // 0.9 倍：getBoundingClientRect 给的是已乘过 zoom 的视口读数，基线距 flow 顶 56 视口像素
    // 在本地是 62.22，再减本地墨迹半高 5 → 57.22。圆点写在 body 子树里会被再乘一次 zoom，
    // 所以这里必须交本地像素，否则 0.9 倍时圆点整体偏上。
    api.__probe.zoom = "0.9";
    api.syncCeoFlowDotGeometry();
    assert.equal(props["--ceo-flow-dot-y"], "57.22px");

    api.__probe.zoom = "1.25";
    api.syncCeoFlowDotGeometry();
    assert.equal(props["--ceo-flow-dot-y"], "39.8px");
});

test("the summary label may run out to the right edge of the message text", () => {
    const api = loadApp();
    const column = new api.HTMLElement();
    column.getBoundingClientRect = () => ({ left: 80, right: 600, width: 520, top: 0, height: 40 });
    const flow = new api.HTMLElement();
    flow.parentElement = column;
    const usage = new api.HTMLElement();
    usage.closest = () => flow;
    usage.getBoundingClientRect = () => ({ left: 80, right: 180, width: 100, top: 0, height: 16 });

    // 正文右缘 600、这一行文字从 80 起：整行可用 520，比汇总行的内边距宽出 16px 也照样给它。
    assert.equal(api.syncCeoFlowUsageWidth(usage), 520);
    assert.equal(usage.style.maxWidth, "520px");

    // 缩放 0.9：视口里 520 是本地 577.78，同一套换算不能少。
    api.__probe.zoom = "0.9";
    api.syncCeoFlowUsageWidth(usage);
    assert.equal(usage.style.maxWidth, "577.78px");

    // 找不到所在列（脱离 DOM）时清掉上限，交回样式表里的默认行为。
    usage.closest = () => null;
    api.syncCeoFlowUsageWidth(usage);
    assert.equal(usage.style.maxWidth, "");
});

test("a long label is cut to the column and ends with exactly one ellipsis", () => {
    const { ceoFlowFitLabel } = loadApp();
    // 尺子：一行最多放 5 个字（含省略号）。
    const fits = (value) => value.length <= 5;

    assert.equal(ceoFlowFitLabel("abcd", fits), "abcd");
    assert.equal(ceoFlowFitLabel("abcdefgh", fits), "abcd\u2026");
    assert.equal(ceoFlowFitLabel("abcdefgh", () => false), "\u2026");
    // 没有尺子（这一行还没排出来）时原样返回，交给 CSS 的省略号兜底。
    assert.equal(ceoFlowFitLabel("abcdefgh", null), "abcdefgh");
});

test("the summary label only moves forward, never back to an older call", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(Date.now() - 65000) });
    const rowA = makeChipRow({ id: "c1", title: "编辑 A 文件", status: "success", finishedAt: "2026-10-25T10:00:12+08:00" });
    const rowB = makeChipRow({ id: "c2", title: "写入 B 文件", status: "running" });
    let rows = [rowA, rowB];
    turn.listEl = { querySelectorAll: () => rows };
    api.refreshCeoFlowUsage(turn);
    const first = turn.flowUsageEl.textContent;
    assert.equal(first, "65s\u00a0\u00a0\u00a0写入 B 文件");

    // 同一批重排（账本重建、实时条带换挂载位置）：读数不能跟着换。
    rows = [rowB, rowA];
    turn.flowUsageToolLabelAt = 0;
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, first);

    // 真有一个新调用发起时才往前走。
    rows = [rowB, rowA, makeChipRow({ id: "c3", title: "读取记忆", status: "running" })];
    turn.flowUsageToolLabelAt = 0;
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0读取记忆");
});

test("a call keeps its label when the ledger renders it with a shorter title", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(Date.now() - 65000) });
    const live = makeChipRow({ id: "c1", title: "编辑 JS 文件", status: "success", finishedAt: "2026-10-25T10:00:12+08:00" });
    turn.listEl = { querySelectorAll: () => [live] };
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0编辑 JS 文件");

    // 实时行退场、账本接手同一次调用：账本参数被截断，标题掉了扩展名，读数不该跟着变。
    turn.listEl = { querySelectorAll: () => [makeChipRow({ id: "c1", title: "编辑文件", status: "success" })] };
    turn.flowUsageToolLabelAt = 0;
    api.refreshCeoFlowUsage(turn);
    assert.equal(turn.flowUsageEl.textContent, "65s\u00a0\u00a0\u00a0编辑 JS 文件");
});

// -- 同一次调用在两条车道上两副标题 --------------------------------------------------
// 服务端先推 `turn.patch`（账本尾巴 chip 只有被截断的参数 → 泛称），再推 `ceo.agent.tool`
// （带 arguments_path / tool_purpose → 具体标题）。旧规则「id 见过就不再改写」把读数焊在
// 泛称上，于是几轮工具之后头部只剩「打开文件 / 写入文件 / 调用 exec 工具」。

const NOW = Date.parse("2026-12-11T10:00:00+08:00");
const rowsOf = (rows) => ({ querySelectorAll: () => rows });

test("the summary row upgrades one call from its generic title to the concrete one", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(NOW - 65000) });
    const ledger = makeChipRow({ id: "c1", title: "写入文件", status: "running" });

    // 首帧只有账本尾巴那颗：参数被截断，只能画泛称。
    turn.listEl = rowsOf([ledger]);
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW), "写入文件");

    // 实时 chip 带着真实标题到达（同一次调用）。
    const live = makeChipRow({ id: "c1", title: "写入 PY 文件", status: "running", live: true });
    turn.listEl = rowsOf([ledger, live]);
    // 合并窗内先不动字（避免闪字）。
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW + 10), "写入文件");
    // 窗口过后就地升级：不换行、不改顺序，只换这一行字。
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW + 300), "写入 PY 文件");
});

test("the concrete title never falls back to the generic one", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(NOW - 65000) });

    turn.listEl = rowsOf([makeChipRow({ id: "c1", title: "写入 PY 文件", status: "running", live: true })]);
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW), "写入 PY 文件");

    // 实时行退场、账本接手同一跳但只有泛称：读数保持具体。
    turn.listEl = rowsOf([makeChipRow({ id: "c1", title: "写入文件", status: "success" })]);
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW + 300), "写入 PY 文件");
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW + 900), "写入 PY 文件");
});

test("one call counts once even when both lanes render a chip", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(NOW - 65000) });

    // 账本那颗排在前面（渲染顺序不是发起顺序的保证）：不能因此取到泛称。
    turn.listEl = rowsOf([
        makeChipRow({ id: "c1", title: "写入文件", status: "running" }),
        makeChipRow({ id: "c1", title: "写入 PY 文件", status: "running", live: true }),
    ]);

    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW), "写入 PY 文件");
});

test("a composite ledger id and the live id are the same call", () => {
    const api = loadApp();
    const turn = makeTurn({ requestedAt: ISO(NOW - 65000) });
    // 账本里的 id 是 `call_x|fc_y` 合成形，实时帧只带前半段。
    const ledger = makeChipRow({ id: "call_x|fc_y", title: "调用 exec 工具", status: "running" });

    turn.listEl = rowsOf([ledger]);
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW), "调用 exec 工具");

    const live = makeChipRow({ id: "call_x", title: "检查测试", status: "running", live: true });
    turn.listEl = rowsOf([ledger, live]);
    assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW + 300), "检查测试");
    // 两条车道的 id 视为同一次调用：升级一次就定稿，不再来回改写。
    for (const offset of [600, 900, 1500]) {
        assert.equal(api.resolveCeoFlowToolUsageLabel(turn, NOW + offset), "检查测试");
    }
});