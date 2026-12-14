"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FRONTEND = path.join(__dirname, "..", "..", "g3ku", "web", "frontend", "tasks");
const STORE_CODE = fs.readFileSync(path.join(FRONTEND, "node-detail-store.js"), "utf8");
const DETAIL_CODE = fs.readFileSync(path.join(FRONTEND, "node-detail.js"), "utf8");
// CONTEXT_LOAD_TITLES / CONTEXT_LOAD_HIDDEN_STATUSES 住在前门那一支 bundle，按真页面
// 的加载顺序一起读进来，标题断言才是在证生产映射而不是测试自己抄的一份。
const VIEW_CODE = fs.readFileSync(path.join(FRONTEND, "..", "org_graph_task_view.js"), "utf8");
// 思考文案的唯一产出者住在前门那一支 bundle 里；这里按真页面的加载顺序把它读进同一个
// 沙箱，用例才是在证"节点页没有自己抄一份文案"。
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

function load({ contextLoaderKind = () => "" } = {}) {
    const context = {
        console,
        normalizeInt: (value, fallback = 0) => {
            const parsed = Number(value);
            return Number.isFinite(parsed) ? Math.trunc(parsed) : Math.trunc(fallback);
        },
        esc: (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
            "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
        }[char])),
        renderMarkdown: (value) => String(value ?? "").replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>"),
        formatCompactTime: () => "10:00",
        readableText: (value) => String(value ?? ""),
        repairAcceptanceTitle: (value) => String(value ?? ""),
        isTerminalTreeNodeStatus: () => false,
        taskPauseDisplayActive: () => false,
        ceoContextLoaderKind: contextLoaderKind,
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
            "this.__turns = { buildExecutionTraceSteps, buildNodeExecutionTrace, buildTraceRenderSignature, renderTraceStep, taskRoundThinkingText, contextLoadDisplayFor, renderExecutionRoundToolChip, renderExecutionRoundToolPanel };",
        ].join("\n"),
        context
    );
    return context.__turns;
}

function turn(seq, text, tools = []) {
    return {
        seq,
        text,
        text_ref: "",
        created_at: `2026-10-22T10:0${seq}:00+08:00`,
        status: "completed",
        tools: tools.map((name) => ({
            tool_call_id: `call-${name}`,
            tool_name: name,
            status: "success",
            arguments_text: "{}",
            output_text: "ok",
            output_ref: "",
            started_at: "",
            finished_at: "",
            elapsed_seconds: 1,
        })),
    };
}

test("turns group by progress text and keep the tools that follow", () => {
    const { buildExecutionTraceSteps, renderTraceStep } = load();
    const trace = {
        initial_prompt: "initial",
        turns: [
            turn(1, "", ["tool-a"]),
            turn(2, "第一批完成", ["tool-b", "tool-c"]),
            turn(3, "", ["tool-d"]),
            turn(4, "纯文本进展", []),
            turn(5, "最终检查", ["submit_final_result"]),
        ],
        tool_steps: [],
        stages: [],
    };

    const steps = buildExecutionTraceSteps(trace, {});

    assert.equal(steps.length, 5);
    assert.equal(steps[0].traceKey, "initial_prompt");
    assert.equal(steps[1].traceKey, "turn:preamble");
    // 首个叙述前的工具轮直接铺开，不再自动加「开始执行」标题。
    assert.equal(steps[1].title, "");
    assert.equal(steps[1].bare, true);
    const preambleHtml = renderTraceStep(steps[1]);
    assert.match(preambleHtml, /task-trace-step--bare/);
    assert.doesNotMatch(preambleHtml, /开始执行/);
    assert.doesNotMatch(preambleHtml, /task-trace-summary/);
    assert.equal(steps[2].traceKey, "turn:2");
    assert.equal(steps[2].title, "第一批完成");
    assert.match(steps[2].bodyHtml, /tool-b/);
    assert.match(steps[2].bodyHtml, /tool-c/);
    assert.match(steps[2].bodyHtml, /tool-d/);
    assert.doesNotMatch(steps[2].bodyHtml, /tool-a/);
    assert.equal((steps[2].bodyHtml.match(/task-trace-round-group/g) || []).length, 2);
    assert.equal(steps[3].traceKey, "turn:4");
    assert.equal(steps[3].textOnly, true);
    // 纯文本 turn 也走同一条「一行 + > 展开」的车道。
    assert.equal(steps[3].title, "纯文本进展");
    assert.equal(steps[3].turnText, "纯文本进展");
    assert.equal(steps[4].traceKey, "turn:5");
    assert.match(steps[4].bodyHtml, /submit_final_result/);
    // 末组带中途正文（「最终检查」）也默认收起：摘要一行，点击才展开全文。
    assert.equal(steps[4].open, false);
    assert.equal(steps[2].open, false);
});

test("turn text expands in place without a duplicate block or a status badge", () => {
    const { buildExecutionTraceSteps, renderTraceStep } = load();
    const longText = `${"模型中途输出".repeat(20)}——最后一句要求：必须把四个角色全部接好。`;
    const trace = {
        initial_prompt: "initial",
        turns: [turn(2, longText, ["tool-b"])],
        tool_steps: [],
        stages: [],
    };

    const steps = buildExecutionTraceSteps(trace, {});
    const turnStep = steps.find((step) => step.traceKey === "turn:2");
    // 不再按 80 字硬截断：标题与正文都是完整原文。
    assert.equal(turnStep.title, longText);
    assert.equal(turnStep.turnText, longText);
    assert.doesNotMatch(turnStep.title, /\.\.\.$/);

    const html = renderTraceStep({ ...turnStep, open: false });
    // 展开只是原文本换形态：体内不再重复一份正文，右侧也不再挂成功/失败状态。
    assert.match(html, /task-trace-step--turn-text/);
    assert.match(html, /task-trace-turn-toggle/);
    assert.doesNotMatch(html, /task-trace-turn-text/);
    assert.doesNotMatch(html, /interaction-step-status/);
    assert.ok(html.includes(longText));
    assert.match(html, /title="[^"]*最后一句要求/);
    assert.match(html, /tool-b/);

    // 展开态的固定高度滚动框就是标题自身，且不铺底色。
    const css = fs.readFileSync(path.join(FRONTEND, "..", "org_graph.css"), "utf8");
    assert.match(
        css,
        /\.task-trace-step--turn-text\[open\] \.interaction-step-title \{[^}]*max-height:\s*calc\(16\.5 \* 1\.6em\)[^}]*overflow-y:\s*auto[^}]*background:\s*transparent/
    );
    assert.doesNotMatch(css, /\.task-trace-turn-text\s*\{/);
});

test("expanded turn text renders markdown on the same scroll box", () => {
    const { buildExecutionTraceSteps, renderTraceStep } = load();
    const text = "先确认：**饭就是 Token**，再看下一段。";
    const steps = buildExecutionTraceSteps({
        initial_prompt: "initial",
        turns: [turn(2, text, ["tool-b"])],
        tool_steps: [],
        stages: [],
    }, {});
    const step = steps.find((item) => item.traceKey === "turn:2");
    const html = renderTraceStep({ ...step, open: true });

    // 折叠行仍是原始文本，展开块才是渲染结果；两份都挂在同一个标题滚动框里。
    assert.match(html, /task-trace-turn-plain/);
    assert.match(html, /task-trace-turn-md markdown-content/);
    assert.match(html, /<strong>饭就是 Token<\/strong>/);

    const css = fs.readFileSync(path.join(FRONTEND, "..", "org_graph.css"), "utf8");
    assert.match(css, /\.task-trace-step--turn-text\[open\] \.task-trace-turn-plain \{[^}]*display:\s*none/);
    assert.match(css, /\.task-trace-step--turn-text\[open\] \.task-trace-turn-md \{[^}]*display:\s*flex/);
});

test("memory tools carry their own loader title instead of 加载内容", () => {
    const { contextLoadDisplayFor, renderExecutionRoundToolChip } = load({
        contextLoaderKind: (name) => {
            if (name === "memory_update") return "memory";
            if (name === "memory_note") return "note";
            return "";
        },
    });

    const memory = contextLoadDisplayFor({ tool_name: "memory_update", status: "success", output_text: '{"ok":true}' });
    assert.equal(memory.title, "更新记忆");
    assert.equal(memory.kind, "memory");

    const noteStep = {
        tool_call_id: "call-note",
        tool_name: "memory_note",
        status: "success",
        arguments_text: '{"ref":"nb16a5"}',
        output_text: "# 单节点任务长命令\n\n正文",
    };
    const note = contextLoadDisplayFor(noteStep);
    assert.equal(note.targetId, "nb16a5");
    // 标题统一为「读取记忆」：句柄不进标题，也不再挂进 tooltip。
    assert.equal(note.title, "读取记忆");
    assert.equal(contextLoadDisplayFor({ tool_name: "memory_note", status: "running" }).title, "读取记忆");
    const chip = renderExecutionRoundToolChip({ round_id: "r1" }, noteStep, 0);
    assert.match(chip, /<span class="task-trace-round-chip-title">读取记忆<\/span>/);
    assert.doesNotMatch(chip, /nb16a5/);
});

test("memory update expands into the submitted memory text instead of the queue receipt", () => {
    const { renderExecutionRoundToolPanel } = load({
        contextLoaderKind: (name) => (name === "memory_update" ? "memory" : ""),
    });

    const remembered = "用户偏好：回答一律使用中文，代码保持简洁。";
    const panel = renderExecutionRoundToolPanel({ round_id: "r1" }, {
        tool_call_id: "call-memory",
        tool_name: "memory_update",
        status: "success",
        arguments_text: JSON.stringify({ content: remembered }),
        output_text: '{"ok": true, "request_id": "write_6aa5d00f6b29", "status": "queued"}',
    }, 0);
    assert.match(panel, /<span class="task-trace-label">内容<\/span>/);
    assert.match(panel, /用户偏好：回答一律使用中文，代码保持简洁。/);
    // 回执（request_id / status）不再当作「内容」正文展示。
    assert.doesNotMatch(panel, /request_id/);
    assert.doesNotMatch(panel, /queued/);

    // 入参已不在账本里（只剩回执）时才退回输出车道。
    const fallback = renderExecutionRoundToolPanel({ round_id: "r2" }, {
        tool_call_id: "call-memory-2",
        tool_name: "memory_update",
        status: "success",
        output_text: '{"ok": true, "request_id": "write_6aa5d00f6b29", "status": "queued"}',
    }, 0);
    assert.match(fallback, /request_id/);
});

test("a note read expands into a note-name plus first-line list", () => {
    const { renderExecutionRoundToolPanel } = load({
        contextLoaderKind: (name) => (name === "memory_note" ? "note" : ""),
    });

    const single = renderExecutionRoundToolPanel({ round_id: "r1" }, {
        tool_call_id: "call-note",
        tool_name: "memory_note",
        status: "success",
        arguments_text: '{"ref":"note_play_svg_ride_anim"}',
        output_text: "# 骑行/蹬踏 SVG 动画\n\n## 触发\n\n正文内容",
    }, 0);
    assert.match(single, /task-trace-note-list/);
    assert.match(
        single,
        /<span class="task-trace-note-name"[^>]*data-note-ref="note_play_svg_ride_anim"[^>]*>note_play_svg_ride_anim：骑行\/蹬踏 SVG 动画<\/span>/,
    );
    assert.match(single, /data-note-title="骑行\/蹬踏 SVG 动画"/);
    // 行内只有标题，复制按钮住进展开体右上角；行外观不再带三角折叠钮。
    const summary = single.match(/<summary class="task-trace-note-summary">([\s\S]*?)<\/summary>/)?.[1] || "";
    assert.doesNotMatch(summary, /task-trace-copy/);
    assert.match(single, /<div class="task-trace-note-body">\s*<button type="button" class="task-trace-copy task-trace-note-copy"/);
    // 正文按 Markdown 渲染：容器换成 note-markdown，原文留在 data-copy-text 供复制。
    assert.match(single, /<\/summary>\s*<div class="task-trace-note-body">[\s\S]*task-trace-note-markdown[^>]*data-copy-text="# 骑行\/蹬踏 SVG 动画/);

    const batch = renderExecutionRoundToolPanel({ round_id: "r2" }, {
        tool_call_id: "call-notes",
        tool_name: "memory_note",
        status: "success",
        arguments_text: '{"refs":["note_play_a","note_play_b"]}',
        output_text: JSON.stringify({
            notes: {
                note_play_a: "# 标题一\n正文一",
                note_play_b: "触发摘要第二份\n正文二",
            },
            errors: {},
        }),
    }, 0);
    assert.equal((batch.match(/task-trace-note-details/g) || []).length, 2);
    assert.match(batch, />note_play_a：标题一</);
    assert.match(batch, />note_play_b：触发摘要第二份</);
    assert.match(batch, /data-note-ref="note_play_a"/);
    assert.match(batch, /data-note-ref="note_play_b"/);

    // 三角折叠钮与复制按钮外圈都已撤掉；复制按钮浮在展开体右上角。
    const css = fs.readFileSync(path.join(FRONTEND, "..", "org_graph.css"), "utf8");
    assert.doesNotMatch(css, /\.task-trace-note-summary::after/);
    assert.match(css, /\.task-trace-note-item \.task-trace-note-copy \{[^}]*position:\s*absolute[^}]*border:\s*0[^}]*background:\s*transparent/);
});

test("textless rounds stay separate sections instead of one merged strip", () => {
    const { buildExecutionTraceSteps } = load();
    const trace = {
        initial_prompt: "initial",
        turns: [turn(1, "", ["tool-a"]), turn(2, "", ["tool-b"]), turn(3, "", ["tool-c", "tool-d"])],
        tool_steps: [],
        stages: [],
    };

    const steps = buildExecutionTraceSteps(trace, {});

    assert.equal(steps.length, 2);
    assert.equal(steps[1].traceKey, "turn:preamble");
    assert.equal((steps[1].bodyHtml.match(/task-trace-round-group/g) || []).length, 3);
    assert.equal((steps[1].bodyHtml.match(/task-trace-round-tools/g) || []).length, 3);
});

test("node detail keeps parallel purpose exec tools in one round strip", () => {
    const { buildExecutionTraceSteps } = load();
    const tools = ["检查服务状态", "读取本地端口"].map((purpose, index) => ({
        tool_call_id: `call-node-exec-${index + 1}`,
        tool_name: "exec",
        status: "success",
        arguments_text: JSON.stringify({ command: `echo ${index + 1}`, purpose }),
        output_text: "ok",
    }));
    const steps = buildExecutionTraceSteps({
        initial_prompt: "initial",
        turns: [{ ...turn(1, "", []), tools }],
        tool_steps: [],
        stages: [],
    }, {});
    const body = steps[1].bodyHtml;

    assert.equal((body.match(/task-trace-round-strip/g) || []).length, 1);
    assert.equal((body.match(/task-trace-round-group/g) || []).length, 1);
    assert.equal((body.match(/task-trace-round-chip [^"]*has-purpose/g) || []).length, 2);
    assert.match(body, /data-tool-call-id="call-node-exec-1"/);
    assert.match(body, /data-tool-call-id="call-node-exec-2"/);
});

test("buildNodeExecutionTrace keeps turns from full trace and summary", () => {
    const { buildNodeExecutionTrace } = load();
    const turns = [turn(1, "进展", ["tool-a"]), turn(2, "收尾", ["submit_final_result"])];
    const full = buildNodeExecutionTrace(
        { node_id: "node:1" },
        { execution_trace: { initial_prompt: "p", turns, tool_steps: [], stages: [] } }
    );
    const summary = buildNodeExecutionTrace(
        { node_id: "node:1" },
        { execution_trace_summary: { turns, stages: [] } }
    );

    assert.deepEqual(full.turns.map((item) => item.seq), [1, 2]);
    assert.deepEqual(summary.turns.map((item) => item.seq), [1, 2]);
    assert.equal(summary.turns[0].tools[0].tool_name, "tool-a");
});

test("render signature changes when progress text changes", () => {
    const { buildTraceRenderSignature } = load();
    const first = buildTraceRenderSignature([{ traceKey: "turn:1", title: "a", textOnly: true, text: "a" }]);
    const second = buildTraceRenderSignature([{ traceKey: "turn:1", title: "a", textOnly: true, text: "b" }]);
    assert.notEqual(first, second);
});

test("每轮块底部带这一轮的思考读数，文案取自前门那一份口径", () => {
    const { buildNodeExecutionTrace, buildExecutionTraceSteps, taskRoundThinkingText } = load();
    const turns = [
        { ...turn(1, "", ["tool-a"]), thinking: { seconds: 75, chars: 5200, est_tokens: 1300 } },
        { ...turn(2, "", ["tool-b"]), thinking: { chars: 40, tokens: 30 } },
        // 只有非读数键（写侧多塞的正文）：整行不画，正文也不许出现在详情里。
        { ...turn(3, "", ["tool-c"]), thinking: { reasoning_content: "思考全文不该出现在这里" } },
        { ...turn(4, "", ["tool-d"]) },
    ];
    const trace = buildNodeExecutionTrace(
        { node_id: "node:thinking" },
        { execution_trace: { initial_prompt: "p", turns, tool_steps: [] } }
    );
    const body = buildExecutionTraceSteps(trace, { node_id: "node:thinking" })
        .map((step) => step.bodyHtml || "")
        .join("");

    assert.match(body, /task-trace-round-thinking">思考 1分15秒 · ~1,300 tok</);
    // provider 报过真值就不带 `~`，且这一轮没思考时长时不印"思考 0秒"。
    assert.match(body, /task-trace-round-thinking">30 tok</);
    assert.equal((body.match(/task-trace-round-thinking/g) || []).length, 2);
    assert.ok(!body.includes("思考全文不该出现在这里"));
    // 没上报的那一轮连空 div 都不留，两条读路都在同一处判空。
    assert.equal(taskRoundThinkingText(null), "");
    assert.equal(taskRoundThinkingText({}), "");
});
