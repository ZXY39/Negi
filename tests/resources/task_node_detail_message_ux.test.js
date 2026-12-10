"use strict";

// 节点详情页五项优化的前端契约（空的节点详情面板、Fork/编辑按钮字号、正文可点内容基线、
// 打回消息的展示层词表、提交输出/验收结果两区的倒序陈列）。
//
// 这里只钉 CSS 与纯函数渲染的契约；真实几何（同宽同高、基线差 1px 内）由隔离实例上的
// 无头浏览器量，vm 沙箱里没有布局引擎。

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

test("空态不吃列表左右落指沟、高度与输出框对齐", () => {
    // 消息列表 / 派生记录 / 执行流程三处空态：列表里有内容时才留 24px 落指沟，
    // 空态要跟同页「提交输出 / 验收结果」的 .code-block 一样落在分区内容宽上。
    for (const host of ["#ad-messages", "#ad-spawn-reviews", "#ad-input"]) {
        const listSelector = `${host} .task-trace-list:has(> .task-trace-empty)`;
        const body = cssBody(listSelector);
        assert.match(body, /padding-left:\s*0/, `${listSelector} 的左侧落指沟没归零`);
        assert.match(body, /padding-right:\s*0/, `${listSelector} 的右侧落指沟没归零`);

        const emptyBody = cssBody(`${host} .task-trace-list > .task-trace-empty`);
        // 输出框是 72px（.task-trace-output / .task-trace-acceptance），空态与之同高。
        assert.match(emptyBody, /min-height:\s*72px/, `${host} 空态高度没跟输出框对齐`);
        assert.match(emptyBody, /border-radius:\s*14px/, `${host} 空态圆角没跟输出框对齐`);
    }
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

function loadOutputHistory() {
    const context = {
        console,
        esc: escapeHtml,
        formatAuditTimestamp: (value) => `T(${value})`,
    };
    vm.createContext(context);
    vm.runInContext([
        sliceBetween(DETAIL_CODE, "function taskNodeDisplayId(", "function renderChatboxRef("),
        sliceBetween(DETAIL_CODE, "const TASK_OUTPUT_EVENT_LABELS = {", "function renderFinalOutput("),
        "this.__out = { buildTaskOutputHistoryHtml };",
    ].join("\n"), context);
    return context.__out;
}

test("提交输出 / 验收结果按倒序陈列，每条带类型标记与去向药丸", () => {
    const { buildTaskOutputHistoryHtml } = loadOutputHistory();
    const html = buildTaskOutputHistoryHtml([
        {
            at: "2026-12-08T00:10:00+08:00",
            label: "submit",
            label_text: "提交",
            verdict: "reject",
            text: "第一版交付摘要",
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
            target_kind: "node",
            target_node_id: "node:acceptance-child",
            target_title: "验收 child",
        },
    ], { fallbackText: "无", emptyText: "暂无提交输出" });

    // 倒序：给定的是旧→新，铺出来必须是最新在前。
    const newestAt = html.indexOf("第二版交付摘要");
    const oldestAt = html.indexOf("第一版交付摘要");
    assert.ok(newestAt >= 0 && oldestAt > newestAt, "两区没有按倒序陈列");
    // 类型标记 + 去向药丸。
    assert.match(html, /data-tone="submit"/);
    assert.match(html, />提交</);
    assert.match(html, /data-node-jump="node:acceptance-child"/);
    assert.match(html, /class="task-node-ref-id">acceptance-child</);
    // 被裁决过的那条带状态。
    assert.match(html, /已打回/);
    // 每条正文仍复用提交输出的代码块样式。
    assert.match(html, /class="code-block task-output-entry-body"/);
});

test("最终提交的去向指向上级节点或任务会话", () => {
    const { buildTaskOutputHistoryHtml } = loadOutputHistory();
    const nodeTarget = buildTaskOutputHistoryHtml([{
        at: "2026-12-08T00:30:00+08:00",
        label: "final_submit",
        label_text: "最终提交",
        text: "通过：整份交付可用。",
        target_kind: "node",
        target_node_id: "node:root",
        target_title: "root",
    }], { fallbackText: "", emptyText: "暂无提交输出" });
    assert.match(nodeTarget, /data-tone="final_submit"/);
    assert.match(nodeTarget, />最终提交</);
    assert.match(nodeTarget, /data-node-jump="node:root"/);

    const sessionTarget = buildTaskOutputHistoryHtml([{
        at: "2026-12-08T00:30:00+08:00",
        label: "final_submit",
        label_text: "最终提交",
        text: "通过：整份交付可用。",
        target_kind: "session",
        target_session_id: "web:ceo-abc123",
    }], { fallbackText: "", emptyText: "暂无提交输出" });
    assert.match(sessionTarget, /data-session-jump="web:ceo-abc123"/);
});

test("没有历史记录时退回原来那块提交输出文本", () => {
    const { buildTaskOutputHistoryHtml } = loadOutputHistory();
    const html = buildTaskOutputHistoryHtml([], { fallbackText: "整份交付正文", emptyText: "暂无提交输出" });
    assert.match(html, /class="code-block task-output-entry-body"/);
    assert.match(html, /整份交付正文/);
    assert.doesNotMatch(html, /data-tone=/);

    const empty = buildTaskOutputHistoryHtml([], { fallbackText: "", emptyText: "暂无提交输出" });
    assert.match(empty, /暂无提交输出/);
});

test("两区单条正文的尺寸口径与原提交输出框一致", () => {
    // 宿主不再是代码框，单条正文自己带 .code-block：72px 起、15 行封顶，
    // 空态框与它同高那条对齐才算成立。
    const body = cssBody(".task-output-entry-body");
    assert.match(body, /min-height:\s*72px/);
    assert.match(body, /max-height:\s*calc\(15 \* 1\.65em\)/);
    assert.match(cssBody(".task-output-history"), /flex-direction:\s*column/);
});

test("代码块没有把这两个空态调回内缩的并行规则", () => {
    // 24px 落指沟那条规则本身要留着（有内容时滚动条要间距），只是不许再命中空态。
    const listBody = cssBody("#ad-messages .task-trace-list");
    assert.match(listBody, /padding-left:\s*24px/);
    assert.doesNotMatch(listBody, /:has\(/, "落指沟规则不该被整段改写");
});
