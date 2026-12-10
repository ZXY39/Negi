"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..", "..");
const APP_CODE = fs.readFileSync(path.join(ROOT, "g3ku", "web", "frontend", "org_graph_app.js"), "utf8").replace(/\r\n/g, "\n");
const DETAIL_CODE = fs.readFileSync(path.join(ROOT, "g3ku", "web", "frontend", "tasks", "node-detail.js"), "utf8").replace(/\r\n/g, "\n");
const MEDIA_CODE = fs.readFileSync(path.join(ROOT, "g3ku", "web", "frontend", "ui", "media-viewer.js"), "utf8").replace(/\r\n/g, "\n");
const CSS = fs.readFileSync(path.join(ROOT, "g3ku", "web", "frontend", "org_graph.css"), "utf8").replace(/\r\n/g, "\n");

const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    "\"": "&quot;",
    "'": "&#39;",
}[char]));

function sliceBetween(source, startToken, endToken) {
    const start = source.indexOf(startToken);
    assert.ok(start >= 0, `缺少片段起点 ${startToken}`);
    const end = source.indexOf(endToken, start);
    assert.ok(end > start, `缺少片段终点 ${endToken}`);
    return source.slice(start, end);
}

function loadLiveToolPrune() {
    const context = { console };
    vm.createContext(context);
    vm.runInContext([
        sliceBetween(APP_CODE, "function ceoToolCallKey(", "function ceoCommittedToolCallKeys("),
        sliceBetween(APP_CODE, "function ceoCommittedToolCallKeys(", "function ceoLiveToolStepHost("),
        sliceBetween(APP_CODE, "// 实时行的退场时机", "function clearCeoLiveToolSteps("),
        "this.__prune = { pruneCeoLiveToolSteps, ceoToolCallKey };",
    ].join("\n"), context);
    return context.__prune;
}

test("批次开启时终态实时行不消失，批次结束且账本接手后才移除", () => {
    const { pruneCeoLiveToolSteps } = loadLiveToolPrune();
    const item = {
        dataset: { toolCallId: "call-1|fc-1", stepState: "success" },
        removed: false,
        remove() { this.removed = true; },
    };
    const host = { children: [item], parentElement: null, remove() {} };
    const turn = { liveToolStepsEl: host, liveToolBatchOpen: true };
    const summary = { turns: [{ tools: [{ tool_call_id: "call-1" }] }] };

    pruneCeoLiveToolSteps(turn, summary);
    assert.equal(item.removed, false, "批次内终态行被提前移除");

    turn.liveToolBatchOpen = false;
    pruneCeoLiveToolSteps(turn, summary);
    assert.equal(item.removed, true, "批次结束后账本已接手的行没有退场");
});

function loadContentOpen() {
    const context = {
        console,
        esc: escapeHtml,
        ceoLocalFilePathHref: (filePath) => `/api/ceo/local-file?path=${encodeURIComponent(filePath)}`,
    };
    vm.createContext(context);
    vm.runInContext([
        sliceBetween(DETAIL_CODE, "function toolArgumentsObject(", "// 实时工具行与账本工具卡共用"),
        "this.__contentOpen = { contentOpenTarget, contentOpenDisplayTitle, renderContentOpenPathField, toolKindDisplay };",
    ].join("\n"), context);
    return context.__contentOpen;
}

test("content_open 标题按真实扩展名本地化", () => {
    const api = loadContentOpen();
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "content_open", arguments_text: '{"path":"README.md"}' }), "打开 .md 文件");
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "content_open", arguments_text: '{"path":"C:/tmp/app.py"}' }), "打开 .py 文件");
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "content_open", arguments_text: '{"ref":"artifact:abc"}' }), "打开引用内容");
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "exec", arguments_text: '{"path":"README.md"}' }), "");
});

test("文件编辑/删除工具显示图标与真实扩展名", () => {
    const api = loadContentOpen();
    const edit = api.toolKindDisplay({ tool_name: "filesystem_edit", arguments_text: '{"path":"C:/tmp/app.py"}' });
    assert.equal(edit.icon, "pencil");
    assert.equal(edit.title, "编辑 .py 文件");
    const remove = api.toolKindDisplay({ tool_name: "filesystem_delete", arguments_text: '{"paths":["C:/tmp/a.md","C:/tmp/b.txt"]}' });
    assert.equal(remove.icon, "trash-2");
    assert.equal(remove.title, "删除 .md 文件");
    const write = api.toolKindDisplay({ tool_name: "filesystem_write", arguments_text: '{"path":"C:/tmp/notes.md"}' });
    assert.equal(write.icon, "file-pen");
    assert.equal(write.title, "写入 .md 文件");
    assert.equal(api.toolKindDisplay({ tool_name: "exec", arguments_text: "{}" }), null);
    assert.equal(
        api.toolKindDisplay({ tool_name: "filesystem_edit", arguments_path: "C:/x/app.py" }).title,
        "编辑 .py 文件",
    );
});

test("复制/移动/统计/补丁工具也显示类型图标与真实扩展名", () => {
    const api = loadContentOpen();
    const copy = api.toolKindDisplay({
        tool_name: "filesystem_copy",
        arguments_text: '{"operations":[{"source":"C:/tmp/a.md","destination":"C:/tmp/b"}]}',
    });
    assert.equal(copy.icon, "copy");
    assert.equal(copy.title, "复制 .md 文件");

    const move = api.toolKindDisplay({
        tool_name: "filesystem_move",
        arguments_path: "C:/tmp/report.xlsx",
        arguments_text: "",
    });
    assert.equal(move.icon, "move");
    assert.equal(move.title, "移动 .xlsx 文件");

    const stat = api.toolKindDisplay({ tool_name: "filesystem_stat", arguments_text: '{"paths":["C:/tmp/a.json"]}' });
    assert.equal(stat.icon, "file-search");
    assert.equal(stat.title, "查看 .json 信息");

    const patch = api.toolKindDisplay({
        tool_name: "filesystem_propose_patch",
        arguments_text: '{"path":"C:/tmp/app.ts"}',
    });
    assert.equal(patch.icon, "file-diff");
    assert.equal(patch.title, "提议修改 .ts 文件");

    // 参数被截断、也没有 arguments_path 时：只留动作词，不退回裸工具名。
    const truncated = api.toolKindDisplay({
        tool_name: "filesystem_copy",
        arguments_text: "filesystem_copy (operations=[{'source': 'C:\\...",
    });
    assert.equal(truncated.icon, "copy");
    assert.equal(truncated.title, "复制文件");
});

test("content_open 参数区给出可点的文件按钮并带上读取范围", () => {
    const api = loadContentOpen();
    const html = api.renderContentOpenPathField({
        tool_name: "content_open",
        arguments_text: '{"path":"C:/tmp/README.md","start_line":10,"end_line":20}',
    });
    assert.match(html, /data-path-open="1"/);
    assert.match(html, /data-read-start-line="10"/);
    assert.match(html, /data-read-end-line="20"/);
    assert.match(html, /\/api\/ceo\/local-file\?path=/);
    assert.match(html, /title="点击查看文件"/);
    assert.doesNotMatch(html, /复制/);
});

function loadHighlight() {
    const context = { console, esc: escapeHtml };
    vm.createContext(context);
    vm.runInContext([
        sliceBetween(MEDIA_CODE, "const MEDIA_VIEWER_TOKEN_RE", "function scrollMediaViewerHighlightIntoView("),
        "this.__highlight = { renderMediaViewerCodeHtml };",
    ].join("\n"), context);
    return context.__highlight;
}

test("读取范围按行高亮，单行字符范围用 mark 包住", () => {
    const { renderMediaViewerCodeHtml } = loadHighlight();
    const lineHtml = renderMediaViewerCodeHtml("one\ntwo\nthree", { highlight: { startLine: 2, endLine: 3 } });
    assert.match(lineHtml, /class="media-viewer-line is-highlight" data-line="2">[\s\S]*?two/);
    assert.match(lineHtml, /class="media-viewer-line is-highlight" data-line="3">[\s\S]*?three/);
    assert.doesNotMatch(lineHtml, /class="media-viewer-line is-highlight" data-line="1"/);

    const charHtml = renderMediaViewerCodeHtml("abcdef", { highlight: { startChar: 2, endChar: 4 } });
    assert.match(charHtml, /a<mark>bcd<\/mark>ef/);

    const plainHtml = renderMediaViewerCodeHtml("one\ntwo");
    assert.doesNotMatch(plainHtml, /is-highlight/);
});

function cssRule(selector) {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const match = new RegExp(`(^|\\n)${escaped}[^{]*\\{([\\s\\S]*?)\\n\\}`).exec(CSS);
    assert.ok(match, `缺少规则 ${selector}`);
    return match[2];
}

// 选择器整行精确匹配（cssRule 的 [^{]* 会吞掉 "*,\n*::before" 这类并列选择器）
function cssRuleStrict(selector) {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const match = new RegExp(`(^|\\n)${escaped} \\{([\\s\\S]*?)\\n\\}`).exec(CSS);
    assert.ok(match, `缺少规则 ${selector}`);
    return match[2];
}

test("CSS 合同：滚动条默认隐形，鼠标进入可滚动区域才显形", () => {
    // 默认透明：滑块与轨道都不画；::-webkit-scrollbar 的 12px 轨道仍在，显隐不挤动布局。
    assert.match(cssRuleStrict("*"), /scrollbar-color: transparent transparent/);
    assert.match(cssRuleStrict("*:hover"), /scrollbar-color: var\(--scrollbar-thumb\)/);
    assert.match(cssRule("*::-webkit-scrollbar"), /width: 12px/);
    assert.match(cssRule("*::-webkit-scrollbar-thumb"), /background-color: transparent/);
    assert.match(cssRule("*:hover::-webkit-scrollbar-thumb"), /background-color: var\(--scrollbar-thumb\)/);
    assert.match(cssRule("*::-webkit-scrollbar-thumb:hover"), /var\(--scrollbar-thumb-hover\)/);
});

test("CSS 合同：滚动条、工具栏高度、文件窗口宽度与模型字号", () => {
    assert.match(cssRule(".task-trace-round-strip,\n.task-trace-live-steps"), /scrollbar-width: none/);
    assert.match(cssRule(".task-trace-round-strip:hover,\n.task-trace-live-steps:hover,\n.task-trace-round-strip:focus-within,\n.task-trace-live-steps:focus-within"), /scrollbar-width: thin/);
    assert.match(cssRule(".ceo-shell.is-session-panel-expanded .ceo-session-tabs"), /--ceo-session-tab-pad: 3px/);
    assert.match(cssRule(".ceo-session-bulk-toggle"), /height: 42px/);
    // 整屏查看器：位置锚在 top/left，尺寸按 --ui-zoom 反除，缩放档位下不漂不偏。
    assert.match(cssRule("#media-viewer-drawer.media-viewer-drawer"), /top:\s*0/);
    assert.match(cssRule("#media-viewer-drawer.media-viewer-drawer"), /width:\s*calc\(100vw \/ var\(--ui-zoom, 1\)\)/);
    assert.match(cssRule("#media-viewer-drawer.media-viewer-drawer"), /transform:\s*none/);
    // 扁平窗口：不画外框，标题栏与正文之间也不画分界线。
    assert.match(cssRule("#media-viewer-drawer.media-viewer-drawer"), /border:\s*0/);
    assert.match(cssRule(".media-viewer-header"), /padding: 12px 12px 12px 18px/);
    assert.match(cssRule(".ceo-model-live-badge"), /calc\(11px \* var\(--reading-font-scale\)\)/);
    assert.match(cssRule(".ceo-model-picker-item-title"), /calc\(0\.8rem \* var\(--reading-font-scale\)\)/);
    assert.match(cssRule(".media-viewer-line.is-highlight"), /brand-primary/);
    assert.match(cssRule(".task-trace-round-chip-kind,\n.interaction-step-kind"), /width: 14px/);
    assert.match(cssRule(".task-trace-round-chip.success .task-trace-round-chip-kind,\n.interaction-step.success .interaction-step-kind"), /status-success-text/);
    assert.match(cssRule(".task-trace-round-chip.error .task-trace-round-chip-kind,\n.interaction-step.error .interaction-step-kind"), /status-failed-text/);
    // 工具面板正文折行：路径按钮与参数/输出框按容器宽度收缩，长路径/长 JSON
    // 不会把面板撑宽（撑宽后文字会被抽屉边缘裁掉、底部多出一条横向滚动条）。
    assert.match(cssRule(".task-trace-field"), /min-width:\s*0/);
    assert.match(cssRule(".task-trace-path-field .trace-path-open"), /min-width:\s*0/);
    assert.match(cssRule(".task-trace-round-panel .task-trace-code"), /overflow-x:\s*hidden/);
    assert.match(cssRule(".task-trace-round-panel .task-trace-code"), /overflow-wrap:\s*anywhere/);
});
