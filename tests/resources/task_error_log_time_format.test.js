const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { FRONTEND_DIR } = require("./support/frontend_sources.js");

// 任务级「错误日志」抽屉与节点详情「历史错误记录」的时间格必须与日志审计页
// 同一渲染口径：浏览器本地时区 `YYYY-MM-DD HH:mm:ss`，后端 ISO（带 T 与偏移）
// 不再直接上屏。两个渲染函数按函数边界切出单独跑，真实的 formatAuditTimestamp 一并加载。

const APP_CODE = fs.readFileSync(path.join(FRONTEND_DIR, "org_graph_app.js"), "utf8");
const TASKS_CODE = fs.readFileSync(path.join(FRONTEND_DIR, "org_graph_tasks.js"), "utf8");
const DETAIL_CODE = fs.readFileSync(path.join(FRONTEND_DIR, "tasks", "node-detail.js"), "utf8");

function sliceBetween(source, label, startMarker, endMarker) {
    const start = source.indexOf(startMarker);
    const end = start < 0 ? -1 : source.indexOf(endMarker, start + startMarker.length);
    assert.ok(start >= 0 && end > start, `${label} 切片边界未找到：${startMarker} → ${endMarker}`);
    return source.slice(start, end);
}

function loadRenderers() {
    const formatSource = sliceBetween(
        APP_CODE,
        "formatAuditTimestamp",
        "// 日志时间统一渲染为浏览器所在系统的本地时间",
        "const AUDIT_EVENT_EXPAND_SELECTOR"
    );
    const tasksSource = sliceBetween(
        TASKS_CODE,
        "renderTaskErrorLog",
        "function renderTaskErrorLog()",
        "async function openTaskErrorLog()"
    );
    const detailSource = sliceBetween(
        DETAIL_CODE,
        "paintTaskNodeErrorHistory",
        "function paintTaskNodeErrorHistory(items)",
        "async function renderNodeErrorHistory("
    );
    const context = {
        console,
        Date,
        String,
        esc: (value) => String(value ?? ""),
        U: {},
        S: {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(`${formatSource}\n${tasksSource}\n${detailSource}`, context);
    return context;
}

// 用本地时间构造再回读：断言与运行时区无关，始终等于本地的 10:00:00。
const LOCAL_ISO = new Date(2026, 8, 17, 10, 0, 0).toISOString();
const LOCAL_TEXT = "2026-09-17 10:00:00";

test("任务错误日志抽屉按日志页口径渲染时间", () => {
    const context = loadRenderers();
    const content = { innerHTML: "", querySelectorAll: () => [] };
    context.U.taskErrorLogContent = content;
    context.U.taskErrorLogSummary = { textContent: "" };
    context.S.taskErrorLogs = [
        { node_id: "node:1", node_title: "根节点", created_at: LOCAL_ISO, error_text: "boom" },
        { node_id: "node:2", node_title: "子节点", created_at: "", error_text: "dup" },
    ];

    context.renderTaskErrorLog();

    assert.ok(content.innerHTML.includes(`<time>${LOCAL_TEXT}</time>`), "本地时间应按 YYYY-MM-DD HH:mm:ss 上屏");
    assert.ok(!content.innerHTML.includes("T10:00:00"), "后端 ISO 不应原样展示");
    assert.ok(content.innerHTML.includes("<time>-</time>"), "缺失时间沿用日志页的 `-` 占位");
});

test("节点详情历史错误按日志页口径渲染时间", () => {
    const context = loadRenderers();
    context.U.adErrorHistory = { innerHTML: "" };

    const painted = context.paintTaskNodeErrorHistory([
        { created_at: LOCAL_ISO, node_title: "子节点", error_text: "boom" },
    ]);

    const html = context.U.adErrorHistory.innerHTML;
    assert.equal(painted, true);
    assert.ok(html.includes(`<time>${LOCAL_TEXT}</time>`), "本地时间应按 YYYY-MM-DD HH:mm:ss 上屏");
    assert.ok(!html.includes("T10:00:00"), "后端 ISO 不应原样展示");
});

test("节点详情历史错误为空时给出占位文案", () => {
    const context = loadRenderers();
    context.U.adErrorHistory = { innerHTML: "" };

    assert.equal(context.paintTaskNodeErrorHistory([]), false);
    assert.ok(context.U.adErrorHistory.innerHTML.includes("暂无历史错误"));
});

test("任务错误日志条目用节点药丸承载跳转入口", () => {
    const context = loadRenderers();
    const content = { innerHTML: "", querySelectorAll: () => [] };
    context.U.taskErrorLogContent = content;
    context.U.taskErrorLogSummary = { textContent: "" };
    context.S.taskErrorLogs = [
        { node_id: "node:3820faa6df41", node_title: "根节点", created_at: LOCAL_ISO, error_text: "boom" },
        { node_id: "", node_title: "无节点", created_at: LOCAL_ISO, error_text: "boom" },
    ];

    context.renderTaskErrorLog();

    const html = content.innerHTML;
    assert.ok(html.includes('<div class="task-error-log-head">'), "时间与节点药丸同处头行");
    assert.ok(html.includes('class="task-node-ref" data-error-node-id="node:3820faa6df41"'), "跳转入口用共用的节点药丸样式");
    assert.ok(html.includes('<i data-lucide="circle-dot"></i>'), "药丸带图标占位");
    assert.ok(!html.includes("task-error-log-node-link"), "旧的裸链接样式不再出现");
    assert.equal((html.match(/data-error-node-id=/g) || []).length, 1, "没有节点 id 的条目不画药丸");
});