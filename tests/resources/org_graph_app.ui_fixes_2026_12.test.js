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
    const context = { console, HTMLElement: class HTMLElement {} };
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
        dataset: { toolCallId: "call-1|fc-1", stepState: "success", ceoOwner: "live" },
        removed: false,
        remove() {
            this.removed = true;
            // 真 DOM 里 remove() 会把它从父节点摘掉；桩照做，prune 的「本轮空了」才判得出来。
            const index = strip.children.indexOf(this);
            if (index >= 0) strip.children.splice(index, 1);
        },
    };
    // 在飞结构：容器 → 一轮 → 条带 → chip（2026-12-11 起按模型轮次分条带）。
    const strip = { className: "task-trace-live-strip", children: [item], classList: { contains: (name) => name === "task-trace-live-strip" } };
    const round = {
        className: "task-trace-live-round",
        dataset: { turnSeq: "1" },
        children: [strip],
        classList: { contains: (name) => name === "task-trace-live-round" },
        remove() { this.removed = true; },
    };
    const host = {
        className: "task-trace-live-steps",
        children: [round],
        parentElement: null,
        remove() { this.removed = true; },
    };
    const turn = { liveToolStepsEl: host, liveToolBatchOpen: true };
    const summary = { turns: [{ tools: [{ tool_call_id: "call-1" }] }] };

    pruneCeoLiveToolSteps(turn, summary);
    assert.equal(item.removed, false, "批次内终态行被提前移除");
    assert.equal(round.removed, undefined, "批次内整轮也不许提前摘");

    turn.liveToolBatchOpen = false;
    pruneCeoLiveToolSteps(turn, summary);
    assert.equal(item.removed, true, "批次结束后账本已接手的行没有退场");
    assert.equal(round.removed, true, "chip 退空的轮一起摘掉，不留空行距");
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
        "this.__contentOpen = { contentOpenTarget, contentOpenDisplayTitle, toolKindDisplay, tracePathButtonHtml, injectTracePathButton, rememberTraceToolArgumentsPath, fileExtensionLabel };",
    ].join("\n"), context);
    return context.__contentOpen;
}

test("content_open 标题按真实扩展名本地化，后缀全大写不带点", () => {
    const api = loadContentOpen();
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "content_open", arguments_text: '{"path":"README.md"}' }), "打开 MD 文件");
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "content_open", arguments_text: '{"path":"C:/tmp/app.py"}' }), "打开 PY 文件");
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "content_open", arguments_text: '{"ref":"artifact:abc"}' }), "打开引用内容");
    assert.equal(api.contentOpenDisplayTitle({ tool_name: "exec", arguments_text: '{"path":"README.md"}' }), "");
    assert.equal(api.fileExtensionLabel("C:/tmp/archive.tar.gz"), "GZ");
    assert.equal(api.fileExtensionLabel("C:/tmp/Makefile"), "");
});

test("文件编辑/删除工具显示图标与真实扩展名", () => {
    const api = loadContentOpen();
    const edit = api.toolKindDisplay({ tool_name: "filesystem_edit", arguments_text: '{"path":"C:/tmp/app.py"}' });
    assert.equal(edit.icon, "pencil");
    assert.equal(edit.title, "编辑 PY 文件");
    const remove = api.toolKindDisplay({ tool_name: "filesystem_delete", arguments_text: '{"paths":["C:/tmp/a.md","C:/tmp/b.txt"]}' });
    assert.equal(remove.icon, "trash-2");
    assert.equal(remove.title, "删除 MD 文件");
    const write = api.toolKindDisplay({ tool_name: "filesystem_write", arguments_text: '{"path":"C:/tmp/notes.md"}' });
    assert.equal(write.icon, "file-pen");
    assert.equal(write.title, "写入 MD 文件");
    assert.equal(api.toolKindDisplay({ tool_name: "exec", arguments_text: "{}" }), null);
    assert.equal(
        api.toolKindDisplay({ tool_name: "filesystem_edit", arguments_path: "C:/x/app.py" }).title,
        "编辑 PY 文件",
    );
});

test("复制/移动/统计/补丁工具也显示类型图标与真实扩展名", () => {
    const api = loadContentOpen();
    const copy = api.toolKindDisplay({
        tool_name: "filesystem_copy",
        arguments_text: '{"operations":[{"source":"C:/tmp/a.md","destination":"C:/tmp/b"}]}',
    });
    assert.equal(copy.icon, "copy");
    assert.equal(copy.title, "复制 MD 文件");

    const move = api.toolKindDisplay({
        tool_name: "filesystem_move",
        arguments_path: "C:/tmp/report.xlsx",
        arguments_text: "",
    });
    assert.equal(move.icon, "move");
    assert.equal(move.title, "移动 XLSX 文件");

    const stat = api.toolKindDisplay({ tool_name: "filesystem_stat", arguments_text: '{"paths":["C:/tmp/a.json"]}' });
    assert.equal(stat.icon, "file-search");
    assert.equal(stat.title, "查看 JSON 信息");

    const patch = api.toolKindDisplay({
        tool_name: "filesystem_propose_patch",
        arguments_text: '{"path":"C:/tmp/app.ts"}',
    });
    assert.equal(patch.icon, "file-diff");
    assert.equal(patch.title, "提议修改 TS 文件");

    // 参数被截断、也没有 arguments_path 时：只留动作词，不退回裸工具名。
    const truncated = api.toolKindDisplay({
        tool_name: "filesystem_copy",
        arguments_text: "filesystem_copy (operations=[{'source': 'C:\\...",
    });
    assert.equal(truncated.icon, "copy");
    assert.equal(truncated.title, "复制文件");
});

test("收尾帧只剩截断提示时，按 tool_call_id 补回路径与扩展名", () => {
    const api = loadContentOpen();
    api.rememberTraceToolArgumentsPath("call-write-1", "C:/tmp/probe-sessions.js");
    const step = {
        tool_name: "filesystem_write",
        tool_call_id: "call-write-1",
        arguments_text: "filesystem_write (path=C:\\NegiData\\temp\\..., content=# -*- coding: utf-8 -*-...)",
    };
    assert.equal(api.toolKindDisplay(step).title, "写入 JS 文件");
    // 没有记过路径的调用不瞎猜：仍退回动作词。
    assert.equal(
        api.toolKindDisplay({ tool_name: "filesystem_write", tool_call_id: "call-unknown", arguments_text: "" }).title,
        "写入文件",
    );
});

test("查看按钮贴在那行路径后面，参数里不再单列一块文件字段", () => {
    const api = loadContentOpen();
    const button = api.tracePathButtonHtml("C:/tmp/README.md", { startLine: 10, endLine: 20 });
    assert.match(button, /class="trace-code-path-open"/);
    assert.match(button, /data-path-open="1"/);
    assert.match(button, /data-read-start-line="10"/);
    assert.match(button, /data-read-end-line="20"/);
    assert.match(button, /\/api\/ceo\/local-file\?path=/);
    assert.match(button, /aria-label="查看文件"/);

    const text = '{\n  "path": "C:/tmp/README.md",\n  "start_line": 10\n}';
    const escaped = escapeHtml(text);
    const injected = api.injectTracePathButton(escaped, "C:/tmp/README.md", button);
    const marker = escapeHtml('"C:/tmp/README.md"');
    const markerEnd = injected.indexOf(marker) + marker.length;
    assert.ok(markerEnd > marker.length - 1, "注入后找不到路径本身");
    assert.equal(injected.slice(markerEnd, markerEnd + button.length), button);
    // 路径不在正文里（被截断）时原样返回，不硬塞到末尾。
    assert.equal(api.injectTracePathButton(escaped, "C:/tmp/other.py", button), escaped);
    // 旧的「文件」字段整块退役：面板不再渲染它。
    assert.doesNotMatch(DETAIL_CODE, /renderContentOpenPathField/);
});


function loadTraceField() {
    const context = {
        console,
        esc: escapeHtml,
        ceoLocalFilePathHref: (filePath) => `/api/ceo/local-file?path=${encodeURIComponent(filePath)}`,
        readableText: (value) => String(value ?? ""),
    };
    vm.createContext(context);
    vm.runInContext([
        sliceBetween(DETAIL_CODE, "function toolArgumentsObject(", "function renderTraceOutputField("),
        "this.__field = { renderTraceField };",
    ].join("\n"), context);
    return context.__field;
}

test("参数框渲染出贴在路径后面的查看钮，正文仍是纯 JSON", () => {
    const api = loadTraceField();
    const html = api.renderTraceField("参数", '{\n  "path": "C:/tmp/a.py"\n}', "无参数", {
        copyable: true,
        pathTarget: { path: "C:/tmp/a.py" },
    });
    const buttonAt = html.indexOf('class="trace-code-path-open"');
    const pathAt = html.indexOf("&quot;C:/tmp/a.py&quot;");
    assert.ok(buttonAt > 0, "参数框里没有查看钮");
    assert.ok(buttonAt > pathAt, "查看钮没挂在路径后面");
    assert.match(html, /data-trace-path="C:\/tmp\/a\.py"/);
    // 钮里只有图标、没有文字：复制参数拿到的仍是整段 JSON。
    assert.doesNotMatch(html, /查看文件<\/button>/);
    assert.match(html, /aria-label="查看文件"/);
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

test("CSS 合同：插话与发送按钮的图标同尺寸、与文字同一行居中", () => {
    // 插话按钮不是 .btn-primary，如果不自己声明图标尺寸，lucide 默认 24px 会让
    // 图标比 13px 文字大一圈，和发送按钮的 16px 图标也不一致。
    assert.match(cssRule("#ceo-interject-btn svg"), /width:\s*16px/);
    assert.match(cssRule("#ceo-interject-btn svg"), /height:\s*16px/);
    assert.match(cssRule(":root .btn-primary svg"), /width:\s*16px/);
    // 两个按钮都用 flex 行内居中，图标与文字才不会一上一下。
    assert.match(cssRule("#ceo-interject-btn"), /display:\s*inline-flex/);
    assert.match(cssRule("#ceo-interject-btn"), /align-items:\s*center/);
    assert.match(cssRule("#ceo-interject-btn"), /font-size:\s*13px/);
});

test("CSS 合同：助手回复不装盒，特异性压过 V2 气泡层", () => {
    // V2 气泡规则是 `.message .msg-content.msg-content`（三个类）。回复不装盒若只写
    // `.message.system .msg-content` 就与它同档，而 V2 在文件更后面，按顺序赢——回复
    // 会重新长出圆角外框（2026-12-13 内部轮状态条样式退役时踩到过）。
    const body = cssRule(".message.system .msg-content.msg-content");
    assert.match(body, /border:\s*0/, "回复还被画着边框");
    assert.match(body, /padding:\s*0/, "回复还带着内边距");
    assert.match(body, /background:\s*transparent/, "回复还带着底色");
    // 单档选择器不许再出现：它一定输给 V2。
    assert.equal(
        new RegExp("(^|\\n)\\.message\\.system \\.msg-content \\{").test(CSS),
        false,
        "还有单档回复规则会输给 V2 气泡层",
    );
});

test("CSS 合同：滚动条、工具栏高度、文件窗口宽度与模型字号", () => {
    // 在飞条带与账本条带共用这一组滚动条规则（合并选择器）：轨道恒定占位，滑块默认透明、
    // 指针进这一行或压到滑块上才上色——溢出与不溢出的行同高，滚动条显隐不再推动下面的行。
    const stripBase = /\.task-trace-round-strip,\n\.task-trace-live-strip \{([\s\S]*?)\n\}/.exec(CSS);
    assert.ok(stripBase, "工具条基础规则没找到");
    assert.match(stripBase[1], /overflow-x:\s*scroll;/);
    assert.match(stripBase[1], /scrollbar-width:\s*auto;/);
    assert.match(
        CSS,
        /\.task-trace-round-strip::-webkit-scrollbar,\n\.task-trace-live-strip::-webkit-scrollbar \{\n\s*width: 10px;\n\s*height: 6px;/,
    );
    assert.match(
        CSS,
        /\.task-trace-round-strip::-webkit-scrollbar-thumb,\n\.task-trace-live-strip::-webkit-scrollbar-thumb \{[\s\S]*?background-color: transparent;/,
    );
    assert.match(
        CSS,
        /\.task-trace-round-strip:hover::-webkit-scrollbar-thumb,\n\.task-trace-live-strip:hover::-webkit-scrollbar-thumb,\n\.task-trace-round-strip:focus-within::-webkit-scrollbar-thumb,\n\.task-trace-live-strip:focus-within::-webkit-scrollbar-thumb \{\n\s*background-color: var\(--scrollbar-thumb\);/,
    );
    assert.match(
        CSS,
        /\.task-trace-round-strip::-webkit-scrollbar-thumb:hover,\n\.task-trace-live-strip::-webkit-scrollbar-thumb:hover \{\n\s*background-color: var\(--scrollbar-thumb-hover\);/,
    );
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
    // 字段是 grid：隐式轨道 auto 会按内容 min-content 撑到内容宽度（nowrap 的
    // note 标题、长正文），轨道比字段还宽，正文于是从字段右边漏出去被外壳裁掉。
    // 轨道钉成 minmax(0, 1fr)，宽度永远等于字段。
    assert.match(cssRule(".task-trace-field"), /grid-template-columns:\s*minmax\(0,\s*1fr\)/);
    // 参数行末尾的查看钮：跟文字基线走，且有图标尺寸约束。
    assert.match(cssRule(".trace-code-path-open"), /display:\s*inline-flex/);
    assert.match(cssRule(".trace-code-path-open"), /margin-left:\s*6px/);
    assert.match(cssRule(".trace-code-path-open"), /width:\s*20px/);
    assert.match(cssRule(".task-trace-round-panel .task-trace-code"), /overflow-x:\s*hidden/);
    assert.match(cssRule(".task-trace-round-panel .task-trace-code"), /overflow-wrap:\s*anywhere/);
});

test("CSS 合同：会话拖动落点是缝隙里的实线占位卡，不再给被覆盖卡描边", () => {
    const placeholder = cssRule(".ceo-session-drop-placeholder");
    assert.match(placeholder, /border:\s*1px solid/);
    assert.doesNotMatch(placeholder, /dashed/);
    assert.match(placeholder, /var\(--ui-brand\)/);
    assert.match(placeholder, /pointer-events:\s*none/);
    // 旧形态退役：锚点卡不再画品牌环，落点只由占位卡表达。
    assert.doesNotMatch(CSS, /\.ceo-session-card\.is-drop-target\s*\{/);
    // 占位卡会不停换槽，滚动锚定必须关掉，避免列表自己挪位置。
    assert.match(cssRule(".ceo-session-list.is-drop-zone"), /overflow-anchor:\s*none/);
});
