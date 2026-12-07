const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");
const {
    StubElement,
    StubHTMLElement,
    StubDocument,
    StubHTMLButtonElement,
    StubHTMLInputElement,
    StubHTMLTextAreaElement,
    StubHTMLSelectElement,
} = require("./support/frontend_stub.js");

// 待发送附件条（composer 上方）的显示与入口契约：
// 图标按类型出，chip 是可点开的媒体链接，文件名与大小共用一条基线；
// 文件选择、拖入、粘贴共用同一条上传车道。

const APP_CODE = readFrontendSources(["app"]).join("\n");
const APP_CSS = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8").replace(/\r\n/g, "\n");

function loadApp({ uploadCeoFiles = async () => [] } = {}) {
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
        HTMLInputElement: StubHTMLInputElement,
        HTMLTextAreaElement: StubHTMLTextAreaElement,
        HTMLSelectElement: StubHTMLSelectElement,
        URLSearchParams,
        URL,
        AbortController,
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        ApiClient: { uploadCeoFiles },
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
        addEventListener() {},
        removeEventListener() {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}
        this.__testExports = {
            S,
            U,
            ceoUploadIconName,
            renderCeoUploadChip,
            renderPendingCeoUploads,
            uploadCeoComposerFiles,
            handleCeoComposerPaste,
            handleCeoComposerFileDrop,
        };`,
        context
    );
    return context.__testExports;
}

function makeUploadsHost() {
    return new StubHTMLElement();
}

test("待发送附件图标按文件类型取，不再用图片/文件文字胶囊", () => {
    const { ceoUploadIconName } = loadApp();
    const cases = [
        [{ name: "shot.png", kind: "image" }, "file-image"],
        [{ name: "photo.heic", kind: "file" }, "file-image"],
        [{ name: "voice.wav", kind: "audio" }, "file-audio"],
        [{ name: "demo.mp4", kind: "file" }, "file-video"],
        [{ name: "clip", kind: "file", mime_type: "video/webm" }, "file-video"],
        [{ name: "report.docx", kind: "file" }, "file-text"],
        [{ name: "manual.pdf", kind: "file" }, "file-text"],
        [{ name: "sheet.xlsx", kind: "file" }, "file-spreadsheet"],
        [{ name: "bundle.zip", kind: "file" }, "file-archive"],
        [{ name: "main.py", kind: "file" }, "file-code"],
        [{ name: "payload.bin", kind: "file" }, "file"],
    ];
    for (const [item, expected] of cases) {
        assert.equal(ceoUploadIconName(item), expected, JSON.stringify(item));
    }
});

test("chip 是可点开的媒体链接，类型图标与基线 meta 都挂在里面", () => {
    const { S, U, renderPendingCeoUploads } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoUploads = [
        { name: "shot.png", path: "C:/tmp/shot.png", kind: "image", mime_type: "image/png", size: 38400 },
        { name: "report.docx", path: "C:/tmp/report.docx", kind: "file", size: 2048 },
    ];
    U.ceoUploadList = makeUploadsHost();

    renderPendingCeoUploads();

    const html = U.ceoUploadList.innerHTML;
    assert.equal(U.ceoUploadList.hidden, false);
    assert.match(html, /class="ceo-upload-open" href="\/api\/ceo\/uploads\/file\?session_id=web%3Atest/);
    assert.match(html, /data-media-open="image"/);
    assert.match(html, /data-media-name="shot\.png"/);
    assert.match(html, /data-lucide="file-image"/);
    assert.match(html, /data-lucide="file-text"/);
    assert.match(html, /class="ceo-upload-meta">\s*<span class="ceo-upload-name">/);
    assert.match(html, /data-upload-remove="0"/);
    assert.match(html, /data-upload-remove="1"/);
    assert.ok(!html.includes(">图片<"), "不应再画「图片」文字胶囊");
    assert.ok(!html.includes(">文件<"), "不应再画「文件」文字胶囊");
});

test("chip 里的文件名和大小按同一条基线排，不随缩放走形", () => {
    assert.match(APP_CSS, /\.ceo-upload-meta,\s*\.chat-attachment-meta\s*\{[^}]*align-items:\s*baseline/);
    assert.match(APP_CSS, /\.ceo-upload-chip\s*\{[^}]*max-width:\s*100%/);
    assert.match(APP_CSS, /\.ceo-upload-size,\s*\.chat-attachment-size\s*\{[^}]*white-space:\s*nowrap/);
});

test("拖入/粘贴与文件选择走同一条上传车道", async () => {
    const uploaded = [];
    const { S, U, uploadCeoComposerFiles, handleCeoComposerPaste } = loadApp({
        uploadCeoFiles: async (files, sessionId) => {
            uploaded.push({ files: [...files], sessionId });
            return [{ name: files[0].name, path: "/tmp/echo.png", kind: "image", size: 12 }];
        },
    });
    S.activeSessionId = "web:test";
    U.ceoUploadList = makeUploadsHost();

    let prevented = false;
    handleCeoComposerPaste({
        clipboardData: { files: [{ name: "shot.png" }] },
        preventDefault() { prevented = true; },
    });
    await uploadCeoComposerFiles([{ name: "second.png" }]);

    assert.equal(prevented, true);
    assert.equal(uploaded.length, 2);
    assert.equal(uploaded[0].sessionId, "web:test");
    assert.equal(uploaded[0].files[0].name, "shot.png");
    assert.equal(S.ceoUploads.length, 2);
    assert.equal(S.ceoUploads[0].path, "/tmp/echo.png");
    assert.equal(S.ceoUploadBusy, false);
});

test("渠道只读会话不接受拖入的文件", async () => {
    let called = 0;
    const { S, handleCeoComposerFileDrop } = loadApp({
        uploadCeoFiles: async () => {
            called += 1;
            return [];
        },
    });
    S.activeSessionId = "ext:qq:test";
    S.ceoSessions = [{ session_id: "ext:qq:test", can_message: false }];
    let prevented = false;

    handleCeoComposerFileDrop({
        dataTransfer: { types: ["Files"], files: [{ name: "a.png" }] },
        preventDefault() { prevented = true; },
    });
    await Promise.resolve();

    assert.equal(prevented, true);
    assert.equal(called, 0);
    assert.equal(S.ceoUploadBusy, false);
});