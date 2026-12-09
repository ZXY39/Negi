"use strict";

// 已收尾的回合不许把工具画成"还在跑"。
//
// 服务端两道闸门都补上之后，页面仍要能分辨两种输入：回合进行中（该转圈）与回合已
// 收尾但工具行残留 running（只能是没收到终态帧，该画「未收尾」）。同一份脏数据在两种
// 回合状态下必须渲染出不同图标，否则这一层就是摆设。

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FRONTEND = path.join(__dirname, "..", "..", "g3ku", "web", "frontend", "tasks");
const STORE_CODE = fs.readFileSync(path.join(FRONTEND, "node-detail-store.js"), "utf8");
const DETAIL_CODE = fs.readFileSync(path.join(FRONTEND, "node-detail.js"), "utf8");
const VIEW_CODE = fs.readFileSync(path.join(FRONTEND, "..", "org_graph_task_view.js"), "utf8");
const APP_CODE = fs.readFileSync(
    path.join(__dirname, "..", "..", "g3ku", "web", "frontend", "org_graph_app.js"),
    "utf8",
).replace(/\r\n/g, "\n");

function sliceAppFunction(name) {
    const start = APP_CODE.indexOf(`function ${name}(`);
    assert.ok(start >= 0, `找不到 app bundle 里的 ${name}`);
    const end = APP_CODE.indexOf("\n}\n", start);
    assert.ok(end > start, `${name} 的结尾无法定位`);
    return APP_CODE.slice(start, end + 2);
}

function load() {
    const context = {
        console,
        normalizeInt: (value, fallback = 0) => {
            const parsed = Number(value);
            return Number.isFinite(parsed) ? Math.trunc(parsed) : Math.trunc(fallback);
        },
        esc: (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
            "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
        }[char])),
        renderMarkdown: (value) => String(value ?? ""),
        formatCompactTime: () => "10:00",
        readableText: (value) => String(value ?? ""),
        repairAcceptanceTitle: (value) => String(value ?? ""),
        isTerminalTreeNodeStatus: () => false,
        taskPauseDisplayActive: () => false,
        ceoContextLoaderKind: () => "",
        ceoContextLoadNoticeIconName: () => "",
        normalizeUploadList: (items) => (Array.isArray(items) ? items : []),
        document: { querySelector: () => null, querySelectorAll: () => [] },
    };
    vm.createContext(context);
    vm.runInContext(
        [
            sliceAppFunction("formatElapsedDuration"),
            sliceAppFunction("formatTokenCount"),
            sliceAppFunction("thinkingReadingParts"),
            sliceAppFunction("parseJsonObjectText"),
            sliceAppFunction("extractCeoContextLoadTarget"),
            STORE_CODE,
            DETAIL_CODE,
            VIEW_CODE,
            "this.__turns = { buildExecutionTraceSteps, renderExecutionRoundToolChip };",
        ].join("\n"),
        context,
    );
    return context.__turns;
}

function traceWithTurn(status) {
    return {
        initial_prompt: "initial",
        turns: [
            {
                seq: 1,
                text: "",
                text_ref: "",
                created_at: "2026-12-08T10:00:00+08:00",
                status,
                tools: [
                    {
                        tool_call_id: "call-1",
                        tool_name: "web_fetch",
                        status: "running",
                        arguments_text: "{}",
                        output_text: "",
                        output_ref: "",
                        started_at: "2026-12-08T10:00:00",
                        finished_at: "",
                        elapsed_seconds: null,
                    },
                ],
            },
        ],
        tool_steps: [],
        stages: [],
    };
}

test("a finished turn paints a leftover running tool as interrupted, not as a loader", () => {
    const { buildExecutionTraceSteps } = load();

    const steps = buildExecutionTraceSteps(traceWithTurn("completed"), {});
    const preamble = steps.find((step) => step.traceKey === "turn:preamble");
    assert.ok(preamble, "工具轮要落进轨迹");

    assert.match(preamble.bodyHtml, /data-trace-status="interrupted"/);
    assert.doesNotMatch(preamble.bodyHtml, /tool-status-icon is-running/);
    assert.doesNotMatch(preamble.bodyHtml, /data-lucide="loader"/);
    assert.match(preamble.bodyHtml, /未收尾/);
});

test("the same data inside a live turn still renders the loader", () => {
    const { buildExecutionTraceSteps } = load();

    const steps = buildExecutionTraceSteps(traceWithTurn("running"), {});
    const preamble = steps.find((step) => step.traceKey === "turn:preamble");

    assert.match(preamble.bodyHtml, /tool-status-icon is-running/);
    assert.match(preamble.bodyHtml, /data-lucide="loader"/);
    assert.doesNotMatch(preamble.bodyHtml, /未收尾/);
});

test("文件类工具 chip 只显示类型图标，状态交给颜色", () => {
    const { renderExecutionRoundToolChip } = load();

    const chip = renderExecutionRoundToolChip(
        { round_id: "r1" },
        { tool_name: "filesystem_edit", status: "success", arguments_text: '{"path":"C:/x/app.py"}' },
        0,
    );

    assert.doesNotMatch(chip, /tool-status-icon/);
    assert.match(chip, /task-trace-round-chip-kind/);
    assert.match(chip, /data-lucide="pencil"/);
    assert.match(chip, /task-trace-round-chip success/);
});
