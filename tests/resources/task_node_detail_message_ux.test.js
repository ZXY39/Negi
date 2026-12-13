"use strict";

// 节点详情页的前端契约（空的节点详情面板、Fork/编辑按钮字号、正文可点内容基线、
// 打回消息的展示层词表、提交输出/验收结果两区与消息列表同构的折叠行、
// 空态占位盒与非空行框同宽、验收结果行的状态点按结论上色）。
//
// 这里只钉 CSS 与纯函数渲染的契约；真实几何（空态盒与行框的左右边差、状态点的
// 计算色）由隔离实例上的无头浏览器量，vm 沙箱里没有布局引擎。

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..", "..");
const FRONTEND = path.join(ROOT, "g3ku", "web", "frontend");
const DETAIL_CODE = fs.readFileSync(path.join(FRONTEND, "tasks", "node-detail.js"), "utf8")
    .replace(/\r\n/g, "\n");
const CSS_RAW = fs.readFileSync(path.join(FRONTEND, "org_graph.css"), "utf8").replace(/\r\n/g, "\n");
const ORG_HTML = fs.readFileSync(path.join(FRONTEND, "org_graph.html"), "utf8").replace(/\r\n/g, "\n");
const APP_CODE = fs.readFileSync(path.join(FRONTEND, "org_graph_app.js"), "utf8").replace(/\r\n/g, "\n");
const TASKS_CODE = fs.readFileSync(path.join(FRONTEND, "org_graph_tasks.js"), "utf8").replace(/\r\n/g, "\n");

const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "\"": "&quot;",
    "'": "&#39;",
}[char]));

// 选择器 → 声明体列表。注释先摘掉，否则紧贴注释的规则会被吞进上一个匹配；
// 每条合并选择器拆开登记，`:has(> …)` 这类带括号的选择器照原样整段比较。
function cssBlocks() {
    const css = CSS_RAW.replace(/\/\*[\s\S]*?\*\//g, " ");
    const blocks = new Map();
    for (const match of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
        for (const part of match[1].split(",")) {
            const selector = part.trim().replace(/\s+/g, " ");
            if (!selector || selector.startsWith("@")) continue;
            const list = blocks.get(selector) || [];
            list.push(match[2]);
            blocks.set(selector, list);
        }
    }
    return blocks;
}

function cssBody(selector) {
    const bodies = cssBlocks().get(selector);
    assert.ok(bodies && bodies.length, `CSS 缺规则 ${selector}`);
    return bodies.join("\n");
}

function cssBodiesOf(selector) {
    return cssBlocks().get(selector) || [];
}

// 用户实拍：四个区没内容时，空态占位条比同区其他内容块（输入提示卡、历史错误记录卡）
// 左右各短一截。根因是空态作为列表的直接子元素，被左右 24px 落指沟 + 12px 滚动条槽
// 往里缩——空态这一刻没有行框要对指，这两道沟只是把占位条挤窄。
// 现在分两档：列表为空时让出这两道沟（占位条横跨整段），有内容时照旧保留（行框口径
// 与内层滚动条的落指间距不变）。执行流程那条列表嵌在 .task-flow-box 卡片里，不参与。
const DETAIL_LIST_HOSTS = ["#ad-input", "#ad-messages", "#ad-spawn-reviews", "#ad-output", "#ad-check"];
const DETAIL_FULLWIDTH_EMPTY_HOSTS = ["#ad-messages", "#ad-spawn-reviews", "#ad-output", "#ad-check"];

test("空态占位条横跨整段：列表为空时让出落指沟与滚动条槽", () => {
    for (const host of DETAIL_FULLWIDTH_EMPTY_HOSTS) {
        const emptyListBody = cssBody(`${host} .task-trace-list:has(> .task-trace-empty)`);
        assert.match(emptyListBody, /padding-left:\s*0/, `${host} 空态仍占着左侧落指沟`);
        assert.match(emptyListBody, /padding-right:\s*0/, `${host} 空态仍占着右侧落指沟`);
        // 空列表没有滚动条，稳定槽那 12px 只会让右边比左边多缩一截。
        assert.match(emptyListBody, /scrollbar-gutter:\s*auto/, `${host} 空态仍固定预留滚动条槽`);
    }

    // 执行流程的空态跟着流程卡走，不拉满卡片。
    assert.equal(
        cssBodiesOf("#ad-input .task-trace-list:has(> .task-trace-empty)").length,
        0,
        "#ad-input 的流程卡内列表不该被空态拉满",
    );
});

test("空态盒的高度与圆角、非空列表的落指沟保持原档", () => {
    for (const host of DETAIL_LIST_HOSTS) {
        // 宽度只由列表的沟给出：空态自己不许用外边距 / 独立左右内边距改宽度。
        const emptyBody = cssBody(`${host} .task-trace-list > .task-trace-empty`);
        assert.doesNotMatch(emptyBody, /margin(-left|-right|-inline)?:\s*[^0]/, `${host} 空态用外边距改宽度`);
        assert.doesNotMatch(emptyBody, /padding(-left|-right)?:\s*[^0]/, `${host} 空态用内边距改宽度`);
        // 高度与圆角仍是 72px / 14px（.task-trace-empty 基础档是 96px / 16px）。
        assert.match(emptyBody, /min-height:\s*72px/, `${host} 空态高度没跟输出框对齐`);
        assert.match(emptyBody, /border-radius:\s*14px/, `${host} 空态圆角没跟输出框对齐`);

        // 有内容时列表仍是左右 24px 落指沟 + 始终预留滚动条槽：行框不被滚动条挤窄，
        // 相邻两条滚动条之间也才有间距。
        const listBody = cssBody(`${host} .task-trace-list`);
        assert.match(listBody, /padding-left:\s*24px/, `${host} 的列表没收窄到行框口径`);
        assert.match(listBody, /padding-right:\s*24px/, `${host} 的列表没收窄到行框口径`);
        assert.match(listBody, /scrollbar-gutter:\s*stable/, `${host} 的列表没固定预留滚动条槽`);
    }
});

// 历史错误记录与文件（工件）两区原先各自为政：前者容器自带 8px 内边距 + 底色卡片，
// 后者通栏且没有封顶。用户口径是这两区的单条内容与消息列表、派生记录同宽、位置对齐，
// 并且都要有内部滚动。
test("历史错误记录与文件两区与消息列表同口径：落指沟、滚动条槽、10.5 条封顶", () => {
    for (const selector of ["#ad-error-history.node-error-history", "#artifact-list.artifact-list"]) {
        const body = cssBody(selector);
        assert.match(body, /padding-left:\s*24px/, `${selector} 没让出行框口径的左侧落指沟`);
        assert.match(body, /padding-right:\s*24px/, `${selector} 没让出行框口径的右侧落指沟`);
        assert.match(body, /scrollbar-gutter:\s*stable/, `${selector} 没固定预留滚动条槽`);
        assert.match(body, /overflow-y:\s*auto/, `${selector} 没有内部滚动`);
        assert.match(
            body,
            /max-height:\s*calc\(10\.5 \* 48px \+ 10 \* var\(--space-3\)\)/,
            `${selector} 的封顶档位与消息列表不一致`,
        );
    }
    // 宿主上的内联封顶优先级更高，留着会让 CSS 档位失效。
    assert.doesNotMatch(
        ORG_HTML,
        /id="ad-error-history"[^>]*max-height/,
        "历史错误记录还挂着内联 max-height，CSS 封顶不生效",
    );

    // 两区为空时同样让出落指沟与滚动条槽，占位文字与四个列表同一中轴。
    for (const selector of [
        "#ad-error-history.node-error-history:has(> .empty-state)",
        "#artifact-list.artifact-list:has(> .empty-state)",
    ]) {
        const body = cssBody(selector);
        assert.match(body, /padding-left:\s*0/, `${selector} 空态仍占着左落指沟`);
        assert.match(body, /padding-right:\s*0/, `${selector} 空态仍占着右落指沟`);
        assert.match(body, /scrollbar-gutter:\s*auto/, `${selector} 空态仍预留滚动条槽`);
    }
});

// 用户口径：占位条去掉边框，只保留内部的无内容提示；提示结尾统一不带句号。
test("节点详情空态只留文案：不画边框与底色，文案结尾不带句号", () => {
    const body = cssBody("#agent-detail-view .empty-state");
    assert.match(body, /border-color:\s*transparent/, "空态还画着边框");
    assert.match(body, /background:\s*none/, "空态还留着底色");

    for (const text of [
        "当前节点暂无消息。",
        "当前节点暂无发出消息。",
        "当前节点暂无派生记录。",
        "本轮无派生节点。",
        "暂无执行流程。",
        "暂无历史错误。",
        "请先选择节点。",
    ]) {
        assert.ok(!DETAIL_CODE.includes(text), `node-detail.js 的「${text}」还带句号`);
    }

    // 节点详情整段（#agent-detail-view 到 task-node-empty 之前）里的空态都不许以「。」收尾。
    const detailBlock = ORG_HTML.slice(
        ORG_HTML.indexOf('id="agent-detail-view"'),
        ORG_HTML.indexOf('id="task-node-empty"'),
    );
    assert.ok(detailBlock.length > 0, "没切到节点详情段");
    assert.doesNotMatch(
        detailBlock,
        /class="empty-state[^"]*"[^>]*>[^<]*。</,
        "节点详情里还有空态文案以句号收尾",
    );
});

// 用户口径：没有内容的部分直接隐藏，不常驻占位条。
test("空区整段隐藏：没内容的列表段不出现，消息列表只藏空列表", () => {
    for (const host of ["#ad-spawn-reviews", "#ad-output", "#ad-check"]) {
        const selector = `#agent-detail-view .agent-detail-section:has(> ${host} > .task-trace-list > .empty-state)`;
        assert.match(cssBody(selector), /display:\s*none/, `${host} 没内容时没有整段隐藏`);
    }
    for (const host of ["#ad-error-history", "#artifact-list"]) {
        const selector = `#agent-detail-view .agent-detail-section:has(> ${host} > .empty-state)`;
        assert.match(cssBody(selector), /display:\s*none/, `${host} 没内容时没有整段隐藏`);
    }

    // 消息列表整段要留着（发送框在标题行），只藏空列表本身。
    assert.match(
        cssBody("#agent-detail-view #ad-messages > .task-trace-list:has(> .empty-state)"),
        /display:\s*none/,
        "消息列表的空占位没藏掉",
    );
    assert.equal(
        cssBodiesOf("#agent-detail-view .agent-detail-section:has(> #ad-messages > .task-trace-list > .empty-state)").length,
        0,
        "消息列表整段被藏了，发送框会一起消失",
    );
});

test("Fork / 编辑按钮的字号与图标跟随阅读字号档位", () => {
    // 同一行的读数（.msg-meta / .ceo-turn-usage）都乘 --reading-font-scale；按钮写死
    // 0.76rem 就会在放大档位里缩成小字，与它旁边的「完成于 …」脱节。
    assert.match(cssBody(".msg-action-btn"), /font-size:\s*calc\(0\.76rem \* var\(--reading-font-scale\)\)/);
    const iconBody = cssBody(".msg-action-btn svg");
    assert.match(iconBody, /width:\s*calc\(13px \* var\(--reading-font-scale\)\)/);
    assert.match(iconBody, /height:\s*calc\(13px \* var\(--reading-font-scale\)\)/);
});

test("正文可点内容走行内流，图标按 em 定尺并与文字同基线", () => {
    // inline-flex 的基线取第一个 flex item（那颗 svg：替换元素的基线=底边），
    // chip 里的文字于是整体被抬到正文基线之上，字号越大越明显。
    assert.match(cssBody(".msg-file-chip"), /display:\s*inline[;}]/);
    assert.doesNotMatch(cssBody(".msg-file-chip"), /display:\s*inline-flex/);
    const iconBody = cssBody(".msg-file-chip-icon");
    assert.match(iconBody, /width:\s*0?\.\d+em/, "图标没按 em 定尺");
    assert.match(iconBody, /height:\s*0?\.\d+em/, "图标没按 em 定尺");
    assert.match(iconBody, /vertical-align:\s*-0?\.\d+em/, "图标没按基线微调");
    // 路径链接本来就是 inline，别再被改回 flex。
    assert.doesNotMatch(cssBody(".msg-path-link"), /display:\s*inline-flex/);
});

function sliceBetween(source, startToken, endToken) {
    const start = source.indexOf(startToken);
    assert.ok(start >= 0, `缺少片段起点 ${startToken}`);
    const end = source.indexOf(endToken, start);
    assert.ok(end > start, `缺少片段终点 ${endToken}`);
    return source.slice(start, end);
}

// 两区折叠行的纯函数切片：消息行工具（预览/正文/药丸）+ 行渲染器 + 两区构建器。
// 三段用注释锚点切开，锚点在 node-detail.js 里是稳定的段落边界。
function loadOutputRows() {
    const context = {
        console,
        esc: escapeHtml,
        formatAuditTimestamp: (value) => `T(${value})`,
        formatCompactTime: (value) => `C(${value})`,
        // showStatus=false 时不会被调用；留桩只为切片里那处引用能解析。
        traceStatusLabel: (status) => String(status || ""),
    };
    vm.createContext(context);
    vm.runInContext([
        sliceBetween(DETAIL_CODE, "function taskMessagePreviewText(", "function renderChatboxRef("),
        sliceBetween(DETAIL_CODE, "function renderTraceStep(", "function resolveTraceStepOpenState("),
        sliceBetween(DETAIL_CODE, "// ---- 两区折叠行", "function renderFinalOutput("),
        "this.__out = {",
        "    buildTaskOutputSteps,",
        "    taskOutputStepDescriptors,",
        "    buildTaskOutputListInnerHtml,",
        "    taskOutputTimeText,",
        "    renderTraceStep,",
        "};",
    ].join("\n"), context);
    return context.__out;
}

// 时间列与消息列表同口径：同一天只留时分秒、跨天补 MM/DD；绝不回退到审计全量时间戳
// （旧版大块留下的 `2026-12-10 20:39:17` 就是用户看到的「默认显示日期」）。
test("两区行的时间走消息列表同款紧凑格式", () => {
    const { taskOutputTimeText } = loadOutputRows();
    assert.equal(taskOutputTimeText({ at: "2026-12-10T20:39:17+08:00" }), "C(2026-12-10T20:39:17+08:00)");
    assert.equal(taskOutputTimeText({}), "");
    const slice = sliceBetween(DETAIL_CODE, "function taskOutputTimeText(", "function taskOutputTargetRef(");
    assert.doesNotMatch(slice, /formatAuditTimestamp/, "两区时间又退回审计全量时间戳");
    assert.match(slice, /formatCompactTime/);
});

// 提交历史：载荷给的是旧→新，两区必须铺成最新在前。
const OUTPUT_ENTRIES = [
    {
        at: "2026-12-08T00:10:00+08:00",
        label: "submit",
        label_text: "提交",
        verdict: "reject",
        text: "第一版交付摘要",
        submission_id: "sub-1",
        target_kind: "node",
        target_node_id: "node:acceptance-child",
        target_title: "验收 child",
    },
    {
        at: "2026-12-08T00:30:00+08:00",
        label: "submit",
        label_text: "提交",
        verdict: "",
        text: "第二版交付摘要",
        submission_id: "sub-2",
        target_kind: "node",
        target_node_id: "node:acceptance-child",
        target_title: "验收 child",
    },
];

test("两区每条是一行与消息列表同型的折叠行，倒序、首条展开", () => {
    const { buildTaskOutputSteps, renderTraceStep } = loadOutputRows();
    const steps = buildTaskOutputSteps(OUTPUT_ENTRIES, { tracePrefix: "output" });
    assert.equal(steps.length, 2, "两条历史没有铺成两行");
    const html = steps.map((step) => renderTraceStep(step)).join("");

    // 行容器与消息行同一组 class：details + interaction-step + task-trace-step--message。
    assert.equal((html.match(/<details /g) || []).length, 2, "两区不是一条一行");
    assert.match(html, /<details class="interaction-step task-trace-step info task-trace-step--message"/);
    assert.match(html, /class="task-trace-summary"/);
    assert.match(html, /class="task-trace-body"/);

    // 倒序：最新在前。
    const newestAt = html.indexOf("第二版交付摘要");
    const oldestAt = html.indexOf("第一版交付摘要");
    assert.ok(newestAt >= 0 && oldestAt > newestAt, "两区没有按倒序陈列");

    // 折叠态：只有第一条默认展开，其余折叠。
    assert.match(html, /data-trace-key="output:sub-2"[^>]*data-default-open="true" open/);
    assert.match(html, /data-trace-key="output:sub-1"[^>]*data-default-open="false"/);
    assert.equal((steps.filter((step) => step.open).length), 1, "只有最新一条默认展开");

    // 摘要行只有「时间 + 指向药丸」，药丸带方向图标。
    assert.match(html, /class="task-message-time">C\(2026-12-08T00:30:00\+08:00\)</);
    assert.match(html, /data-node-jump="node:acceptance-child"/);
    assert.match(html, /data-lucide="arrow-up-right"/);

    // 不画状态图标，也不写「已打回/去向/来源/提交/打回/最终提交」这些标签。
    assert.doesNotMatch(html, /task-message-status/, "两区不该有状态图标");
    assert.doesNotMatch(html, /interaction-step-status/, "摘要行不该有状态文案");
    assert.doesNotMatch(html, /已打回|去向|来源/);
    assert.doesNotMatch(html, /data-tone=|task-output-entry/);
    assert.doesNotMatch(html, />提交<|>打回<|>最终提交<|>最终通过</);
});

test("验收结果指向会话时用会话药丸，同样不带方向文字", () => {
    const { buildTaskOutputSteps, renderTraceStep } = loadOutputRows();
    const steps = buildTaskOutputSteps([{
        at: "2026-12-09T09:00:00+08:00",
        label: "final_submit",
        label_text: "最终提交",
        text: "通过：整份交付可用。",
        submission_id: "sub-final",
        target_kind: "session",
        target_session_id: "web:ceo-abc123",
    }], { tracePrefix: "output" });
    const html = renderTraceStep(steps[0]);
    assert.match(html, /data-session-jump="web:ceo-abc123"/);
    assert.match(html, /class="task-node-ref-type">会话</);
    assert.doesNotMatch(html, /已打回|去向|来源|最终提交/);
});

test("没有历史记录时铺与消息列表同款的空态", () => {
    const { buildTaskOutputListInnerHtml } = loadOutputRows();
    const empty = buildTaskOutputListInnerHtml([], { emptyText: "暂无提交输出" });
    assert.match(empty, /class="empty-state task-trace-empty"/);
    assert.match(empty, /暂无提交输出/);

    const filled = buildTaskOutputListInnerHtml(["<details></details>"], { emptyText: "暂无提交输出" });
    assert.equal(filled, "<details></details>", "有行时不该再铺空态");
});

test("没有历史但仍有一整份正文时，那段正文自己占一行", () => {
    const { taskOutputStepDescriptors, renderTraceStep } = loadOutputRows();
    const steps = taskOutputStepDescriptors([], { tracePrefix: "output", fallbackText: "整份交付正文" });
    assert.equal(steps.length, 1, "有整份正文时不该退成空态");
    assert.equal(steps[0].traceKey, "output:fallback");
    assert.ok(steps[0].open, "唯一一行默认展开");
    const html = renderTraceStep(steps[0]);
    assert.match(html, /整份交付正文/);
    assert.match(html, /task-trace-step--message/, "整份正文也走同一种行");
    assert.doesNotMatch(html, /task-message-time|data-node-jump/, "这一行没有时间与药丸");
    // 只有正文与历史都空，才是空态。
    assert.equal(taskOutputStepDescriptors([], { tracePrefix: "output", fallbackText: "   " }).length, 0);
});

test("两区悬浮复制按钮彻底退役", () => {
    // 用户口径：这两区的悬浮复制按钮不要了，相关代码不留死代码。
    for (const token of [
        "TASK_OUTPUT_COPY_TARGETS",
        "taskOutputCopyLedgers",
        "taskOutputCopyText",
        "taskOutputCopyPlainText",
        "joinTaskOutputBodies",
        "syncTaskOutputCopyButtons",
        "bindTaskOutputCopyActions",
    ]) {
        assert.equal(DETAIL_CODE.includes(token), false, `node-detail.js 里 ${token} 没删干净`);
    }
    for (const selector of [
        ".task-output-copy",
        ".task-output-copy:hover",
        ".task-output-copy[hidden]",
        ".task-output-shell",
    ]) {
        assert.equal(cssBodiesOf(selector).length, 0, `${selector} 规则应随按钮一起删掉`);
    }
    for (const token of ["task-output-copy", "task-output-shell", "ad-output-copy", "ad-check-copy"]) {
        assert.equal(ORG_HTML.includes(token), false, `org_graph.html 里还留着 ${token}`);
    }
    // 调用点一并清掉：app 的 U 引用与绑定入口、任务视图的重置路径。
    for (const token of ["adOutputCopy", "adAcceptanceCopy", "bindTaskOutputCopyActions"]) {
        assert.equal(APP_CODE.includes(token), false, `org_graph_app.js 里还留着 ${token}`);
    }
    assert.equal(TASKS_CODE.includes("syncTaskOutputCopyButtons"), false, "org_graph_tasks.js 的重置路径还在同步按钮");
});

// 验收结果区每行的左上角状态点按裁决结论上色：通过绿、未通过红；提交输出区保持中性。
const VERDICT_ENTRIES = [
    {
        at: "2026-12-09T09:10:00+08:00",
        label: "reject",
        label_text: "打回",
        verdict: "reject",
        text: "打回：空态仍然偏宽。",
        submission_id: "sub-1",
    },
    {
        at: "2026-12-09T09:20:00+08:00",
        label: "reject",
        label_text: "打回",
        verdict: "reject_no_progress",
        text: "打回：同一个缺陷重复出现。",
        submission_id: "sub-2",
    },
    {
        at: "2026-12-09T09:30:00+08:00",
        label: "pass",
        label_text: "通过",
        verdict: "pass",
        text: "通过：三处修正都已核对。",
        submission_id: "sub-3",
    },
];

test("验收结果行的状态点按结论上色：通过绿、未通过红、无结论中性", () => {
    const { buildTaskOutputSteps, renderTraceStep } = loadOutputRows();
    const checkHtml = buildTaskOutputSteps(VERDICT_ENTRIES, {
        tracePrefix: "acceptance",
        statusFromVerdict: true,
    }).map((step) => renderTraceStep(step)).join("");

    // reject / reject_no_progress → error（红），pass → pass → success（绿）。
    assert.match(
        checkHtml,
        /class="interaction-step task-trace-step error task-trace-step--message"/,
        "未通过的验收行没落到 error 档",
    );
    assert.equal(
        (checkHtml.match(/task-trace-step error/g) || []).length,
        2,
        "reject 与 reject_no_progress 两条都应给红点",
    );
    assert.match(
        checkHtml,
        /class="interaction-step task-trace-step success task-trace-step--message"/,
        "通过的验收行没落到 success 档",
    );
    assert.doesNotMatch(checkHtml, /task-trace-step info/, "验收行不该再统一给中性档");

    // 无裁决结论（旧数据 / 未裁决）仍回中性档。
    const neutralHtml = buildTaskOutputSteps([
        { at: "2026-12-09T09:40:00+08:00", label: "reject", verdict: "", text: "等待裁决。", submission_id: "sub-4" },
    ], { tracePrefix: "acceptance", statusFromVerdict: true }).map((step) => renderTraceStep(step)).join("");
    assert.match(neutralHtml, /class="interaction-step task-trace-step info task-trace-step--message"/);

    // 提交输出区不看 verdict：同一条 reject 也只给中性档——提交本身没有通过/不通过。
    const outputHtml = buildTaskOutputSteps(VERDICT_ENTRIES, { tracePrefix: "output" })
        .map((step) => renderTraceStep(step)).join("");
    assert.doesNotMatch(outputHtml, /task-trace-step (success|error)/, "提交输出区不该被裁决结论染色");

    // 状态文案仍不画（showStatus=false），颜色只由 status class 与现有状态色给出。
    assert.doesNotMatch(checkHtml, /interaction-step-status/);
    assert.match(cssBody(".interaction-step.success::before"), /background:\s*var\(--status-success-text\)/);
    assert.match(cssBody(".interaction-step.error::before"), /background:\s*var\(--status-failed-text\)/);
    assert.match(cssBody(".interaction-step::before"), /background:\s*var\(--status-pending-text\)/);
});

test("两区列表吃消息列表那套落指沟与内滚封顶", () => {
    for (const host of ["#ad-output", "#ad-check"]) {
        const listBody = cssBody(`${host} .task-trace-list`);
        assert.match(listBody, /padding-left:\s*24px/, `${host} 的列表没吃落指沟`);
        assert.match(listBody, /padding-right:\s*24px/, `${host} 的列表没吃落指沟`);
        assert.match(listBody, /overflow-y:\s*auto/, `${host} 的列表没封顶内滚`);
        assert.match(
            listBody,
            /max-height:\s*calc\(10\.5 \* 48px \+ 10 \* var\(--space-3\)\)/,
            `${host} 的封顶档位与消息列表不一致`,
        );

        const stepBody = cssBody(`${host} .task-trace-step`);
        assert.match(stepBody, /padding-right:\s*30px/, `${host} 的行内右让位与消息行不一致`);
    }
});

test("旧的常驻大块陈列彻底退役", () => {
    for (const selector of [
        ".task-output-entry",
        ".task-output-entry-head",
        ".task-output-entry-body",
        ".task-output-entry-tag",
        ".task-output-entry-verdict",
        ".task-output-history",
        ".task-output-shell > .code-block",
    ]) {
        assert.equal(cssBodiesOf(selector).length, 0, `${selector} 规则应随旧版陈列一起删掉`);
    }
    // 渲染车道里也不再留旧版大块的痕迹。
    assert.equal(DETAIL_CODE.includes("task-output-entry"), false, "旧版大块的渲染器没删干净");
    assert.equal(DETAIL_CODE.includes("buildTaskOutputHistoryHtml"), false, "旧版陈列器没删干净");
    assert.equal(DETAIL_CODE.includes("TASK_OUTPUT_EVENT_LABELS"), false, "「提交/打回/最终提交」词表没删干净");
    assert.equal(DETAIL_CODE.includes("taskOutputVerdictLabel"), false, "「已打回」标签词表没删干净");
});

test("宿主不再是代码框，与消息列表一样只当列表容器", () => {
    for (const id of ["ad-output", "ad-check"]) {
        const tag = ORG_HTML.match(new RegExp(`<div class="([^"]*)" id="${id}">`));
        assert.ok(tag, `org_graph.html 里找不到 #${id}`);
        assert.doesNotMatch(tag[1], /code-block/, `#${id} 仍是代码框`);
        assert.match(tag[1], /task-trace-host/, `#${id} 没按消息列表那样当容器`);
    }
    // 复制按钮退役后不再需要那层只为定位按钮的包裹：宿主直接挂在分区下。
    assert.doesNotMatch(ORG_HTML, /task-output-shell/, "两区还包在复制按钮的定位层里");
});

// 提交行的展开正文：摘要只当折叠行标题，正文用该次提交自己的完整交付正文。
test("提交行展开的是该次提交的完整正文，摘要只当折叠标题", () => {
    const { buildTaskOutputSteps, renderTraceStep } = loadOutputRows();
    const summary = "交付说明口径已修正（代码未动）：三条提交真实哈希为 c68575f9 / f176bf92 / b562284d";
    const fullBody = "## 交付说明修正（本轮只改口径，代码未动）\n\n上一版说明有三处口径错误，已逐条改正。";
    const steps = buildTaskOutputSteps([{
        at: "2026-12-10T23:31:33+08:00",
        label: "submit",
        label_text: "提交",
        text: summary,
        body: fullBody,
        submission_id: "sub-1",
        target_kind: "node",
        target_node_id: "node:acceptance-child",
        target_title: "验收 child",
    }], { tracePrefix: "output" });
    const html = renderTraceStep(steps[0]);

    // 折叠行标题仍是摘要首行预览。
    assert.match(html, /交付说明口径已修正（代码未动）：三条提交真实哈希为 c68575f9/);
    // 展开正文是该次提交的完整正文，不是摘要的第二次渲染。
    assert.match(html, /上一版说明有三处口径错误/);
    assert.equal(html.split("c68575f9").length - 1, 1, "摘要被当成正文重复渲染了");
});

test("没有正文来源的旧条目退回摘要，超长正文带截断提示", () => {
    const { buildTaskOutputSteps, renderTraceStep } = loadOutputRows();
    const fallback = buildTaskOutputSteps([{
        at: "2026-12-08T00:10:00+08:00",
        label: "submit",
        label_text: "提交",
        text: "旧数据只有摘要",
        submission_id: "sub-old",
    }], { tracePrefix: "output" });
    assert.match(renderTraceStep(fallback[0]), /旧数据只有摘要/);

    const truncated = buildTaskOutputSteps([{
        at: "2026-12-08T00:10:00+08:00",
        label: "submit",
        label_text: "提交",
        text: "超长正文摘要",
        body: "正文开头",
        body_truncated: true,
        submission_id: "sub-huge",
    }], { tracePrefix: "output" });
    const truncatedHtml = renderTraceStep(truncated[0]);
    assert.match(truncatedHtml, /正文开头/);
    assert.match(truncatedHtml, /提交正文超长，已截断显示/);
});