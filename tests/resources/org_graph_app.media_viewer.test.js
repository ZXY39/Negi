const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");
const { StubElement, StubHTMLElement: BaseStubHTMLElement, StubDocument } = require("./support/frontend_stub.js");

const CODE = readFrontendSources(["app"]).join("\n");

// 桩按 id 建子节点：生产代码用 innerHTML + querySelector 拿本层节点，
// 共享桩默认返回 null，这里只补媒体查看器自己那三个 id。
class TestElement extends BaseStubHTMLElement {
    constructor(tag) {
        super(tag);
        this.clicks = [];
    }

    get innerHTML() {
        return this._innerHTML;
    }

    // 真实 DOM 里赋 innerHTML 会换掉子节点；桩不跟着换就会把"关掉本层就摘掉内容"
    // 这条断言变成假绿。
    set innerHTML(value) {
        this._innerHTML = String(value);
        this.children.length = 0;
    }

    click() {
        this.clicks.push(this.href || this.getAttribute("href"));
    }

    querySelector(selector) {
        if (this._qs[selector]) return this._qs[selector];
        const id = /^#([A-Za-z0-9_-]+)$/.exec(String(selector || ""))?.[1];
        if (!id) return null;
        const created = new TestElement("DIV");
        created.id = id;
        this._qs[selector] = created;
        this.appendChild(created);
        return created;
    }
}

class TestDocument extends StubDocument {
    constructor() {
        super();
        this.created = [];
    }

    createElement(tag) {
        const element = new TestElement(String(tag || "div").toUpperCase());
        this.created.push(element);
        return element;
    }
}

function loadApp({ onHydrate = null, fetchImpl = null } = {}) {
    const document = new TestDocument();
    const context = {
        console,
        setTimeout,
        clearTimeout,
        document,
        window: {},
        innerWidth: 1440,
        innerHeight: 900,
        Element: StubElement,
        HTMLElement: TestElement,
        URL,
        URLSearchParams,
        lucide: { createIcons() {} },
        requestAnimationFrame: (callback) => {
            callback();
            return 1;
        },
        addEventListener() {},
        removeEventListener() {},
        ApiClient: {
            getActiveSessionId: () => "web:test",
            getConfigBundleDownloadUrl: (filename) => `http://localhost/api/bootstrap/config-bundle/download?filename=${filename}`,
        },
    };
    if (onHydrate) context.hydrateTraceOutputBlocks = onHydrate;
    if (fetchImpl) context.fetch = fetchImpl;
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${CODE}\nthis.__testExports = { renderInlineMarkdown, renderStructuredChatAttachmentCard, resolveMediaViewerMode, openMediaAnchor, openMediaViewer, closeMediaViewer, isMediaViewerOpen, bindMediaViewer, mediaViewerState, downloadConfigBundleFile, handleMediaViewerWheel, mediaViewerZoomScrollShift, beginMediaViewerPan, moveMediaViewerPan, endMediaViewerPan };`,
        context
    );
    return { ...vm.runInContext("this.__testExports", context), context, document };
}

function findCreated(document, predicate) {
    return document.created.find(predicate) || null;
}

test("内联图片与文件 chip 不再要求开新窗口", () => {
    const { renderInlineMarkdown } = loadApp();

    // 后缀决定行为，所以 data-media-open 一律交给 auto：图片仍按图片开，
    // 非图片由 media-viewer 按扩展名决定预览还是保存。
    const imageMarkup = renderInlineMarkdown('![截图](/x.png "/api/ceo/media/original?token=abc")');
    assert.match(imageMarkup, /data-media-open="auto"/);
    assert.match(imageMarkup, /data-media-name="x\.png"/);
    assert.match(imageMarkup, /data-media-title="截图"/);
    assert.match(imageMarkup, /href="\/api\/ceo\/media\/original\?token=abc"/);
    assert.doesNotMatch(imageMarkup, /target="_blank"/);

    const chipMarkup = renderInlineMarkdown("[报告.pdf](/api/ceo/media/original?token=abc)");
    assert.match(chipMarkup, /data-media-open="auto"/);
    assert.match(chipMarkup, /data-media-name="报告\.pdf"/);
    assert.doesNotMatch(chipMarkup, /target="_blank"/);
});

test("`![]()` 包住非图片文件时渲染成文件卡片而不是破图", () => {
    const { renderInlineMarkdown } = loadApp();

    // 服务端会保留 `![]` 形状交给前端判类型；这里盯的是渲染器别把它当 <img>。
    const card = renderInlineMarkdown('![季度报告](report.md "/api/ceo/media/original?token=abc")');
    assert.match(card, /msg-file-chip/);
    assert.doesNotMatch(card, /<img/);
    assert.match(card, /data-media-name="report\.md"/);
    assert.match(card, /data-media-title="季度报告"/);
    assert.match(card, /href="\/api\/ceo\/media\/original\?token=abc"/);

    // 没有签名标题的图片也要可点：过去这条只留一个不可点的 <img>。
    const bare = renderInlineMarkdown("![图](/tmp/a.png)");
    assert.match(bare, /<a class="msg-inline-image-link"/);
    assert.match(bare, /data-media-open="auto"/);
    assert.match(bare, /<img class="msg-inline-image"/);
});

test("带空格的本地路径仍渲染成图片，而不是把 markdown 和 token 漏成文本", () => {
    const { renderInlineMarkdown } = loadApp();
    const path = "E:\\Projects\\Negi Data\\.g3ku\\web-ceo-uploads\\sess\\inline_media\\anim_abc.gif";
    const markup = renderInlineMarkdown(
        `![小N酱的表情包.gif](${path} "/api/ceo/media/original?token=abc")`
    );
    assert.match(markup, /<img class="msg-inline-image"/);
    assert.match(markup, /data-media-name="anim_abc\.gif"/);
    assert.match(markup, /data-media-title="小N酱的表情包\.gif"/);
    assert.doesNotMatch(markup, /E:\\Projects/);

    const bracketed = renderInlineMarkdown(`![图](<${path}>)`);
    assert.match(bracketed, /<img class="msg-inline-image"/);
    assert.doesNotMatch(bracketed, /E:\\Projects/);
});

test("标签内嵌成对方括号的图片与文件引用仍按引用解析", () => {
    const { renderInlineMarkdown } = loadApp();

    const card = renderInlineMarkdown(
        '![[Python 八股答案集] interview_prep_python_八股_20261217.md](interview_prep_python_八股_20261217.md "/api/ceo/media/original?token=abc")'
    );
    assert.match(card, /class="msg-file-chip"/);
    assert.doesNotMatch(card, /!\[/);
    assert.match(card, /data-media-name="interview_prep_python_八股_20261217\.md"/);
    assert.match(card, /data-media-title="\[Python 八股答案集\] interview_prep_python_八股_20261217\.md"/);

    const image = renderInlineMarkdown('![[截图] 结果.png](/x.png "/api/ceo/media/original?token=abc")');
    assert.match(image, /<img class="msg-inline-image"/);
    assert.doesNotMatch(image, /!\[/);
    assert.match(image, /data-media-title="\[截图\] 结果\.png"/);

    const chip = renderInlineMarkdown("[[报告] 周报.pdf](/api/ceo/media/original?token=abc)");
    assert.match(chip, /class="msg-file-chip"/);
    assert.match(chip, /data-media-name="\[报告\] 周报\.pdf"/);
});

test("会话附件卡按类型标记，图片显式声明 image", () => {
    const { renderStructuredChatAttachmentCard } = loadApp();

    const image = renderStructuredChatAttachmentCard({ kind: "image", name: "a.png", path: "a.png", size: 10 });
    assert.match(image, /data-media-open="image"/);
    assert.match(image, /data-media-name="a\.png"/);
    assert.doesNotMatch(image, /target="_blank"/);

    const file = renderStructuredChatAttachmentCard({ kind: "file", name: "b.docx", path: "b.docx", size: 10 });
    assert.match(file, /data-media-open="auto"/);
    assert.doesNotMatch(file, /target="_blank"/);
});

test("外部链接仍保留新窗口语义", () => {
    const { renderInlineMarkdown } = loadApp();

    assert.match(renderInlineMarkdown("[仓库](https://example.com/a)"), /target="_blank"/);
});

test("按类型分派：图片预览、音视频播放、Markdown 渲染、pdf/文本内嵌、其余进信息卡", () => {
    const { resolveMediaViewerMode } = loadApp();

    assert.equal(resolveMediaViewerMode({ kind: "image", name: "noext" }), "image");
    assert.equal(resolveMediaViewerMode({ name: "photo.PNG" }), "image");
    assert.equal(resolveMediaViewerMode({ name: "a\\b\\c.jpeg" }), "image");
    assert.equal(resolveMediaViewerMode({ name: "voice.mp3" }), "audio");
    assert.equal(resolveMediaViewerMode({ name: "clip.WEBM" }), "video");
    assert.equal(resolveMediaViewerMode({ name: "spec.md" }), "markdown");
    assert.equal(resolveMediaViewerMode({ name: "README.MARKDOWN" }), "markdown");
    assert.equal(resolveMediaViewerMode({ name: "deck.pdf" }), "embed");
    // 不可预览的类型不再走点开即下载，一律开信息卡窗口。
    assert.equal(resolveMediaViewerMode({ name: "book.docx" }), "file");
    assert.equal(resolveMediaViewerMode({ name: "no-suffix" }), "file");
});

test("Markdown 附件取回正文后按渲染结果打开，而不是 iframe 原文", async () => {
    const requests = [];
    const { openMediaAnchor, mediaViewerState, document } = loadApp({
        fetchImpl: async (url) => {
            requests.push(url);
            return { ok: true, text: async () => "# 标题\n\n这是 **重点**。" };
        },
    });

    const opened = openMediaAnchor({ url: "/api/ceo/media/original?token=abc", name: "notes.md", kind: "auto", title: "笔记" });
    assert.equal(opened, true);
    assert.ok(findCreated(document, (el) => el.id === "media-viewer-drawer"), "预览抽屉未挂上");
    assert.equal(findCreated(document, (el) => el.tagName === "IFRAME"), null, "Markdown 不该退回 iframe 原文");
    const article = mediaViewerState.body.children.find((child) => String(child.className).includes("media-viewer-markdown"));
    assert.ok(article, "Markdown 渲染容器未挂上");
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.deepEqual(requests, ["/api/ceo/media/original?token=abc"]);
    assert.match(article.innerHTML, /<h1>标题<\/h1>/);
    assert.match(article.innerHTML, /<strong>重点<\/strong>/);
    assert.equal(mediaViewerState.open, true);
});

test("分派族写进 data-kind，正文档挂撑满标记，档位互不残留", () => {
    const { openMediaViewer, mediaViewerState } = loadApp();

    openMediaViewer({ mode: "markdown", url: "/notes.md", title: "笔记" });
    assert.equal(mediaViewerState.drawer.dataset.kind, "markdown");
    assert.equal(mediaViewerState.drawer.classList.contains("is-content"), false);
    assert.equal(mediaViewerState.drawer.classList.contains("is-compact"), false);

    openMediaViewer({ mode: "content", title: "完整内容", outputRef: "artifact:x" });
    assert.equal(mediaViewerState.drawer.classList.contains("is-content"), true);
    assert.equal(mediaViewerState.drawer.classList.contains("is-compact"), false);
});

test("正文档的正文盒撑满查看器正文区，不再套详情页那条 260px 封顶", () => {
    const css = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8").replace(/\r\n/g, "\n");
    const blocks = [...css.matchAll(/^([^{}]+)\{([^{}]*)\}/gm)]
        .filter((match) => match[1].includes(".is-content"))
        .map((match) => ({ selector: match[1], body: match[2] }));

    const shell = blocks.filter((block) => block.selector.includes(".media-viewer-body"));
    assert.ok(shell.length, "查看器正文档缺少正文外壳规则");
    assert.match(shell.map((block) => block.body).join("\n"), /flex:\s*1 1 auto/, "正文外壳没撑满窗口正文区");

    const field = blocks.filter((block) => block.selector.includes(".task-trace-field"));
    assert.ok(field.length, "查看器正文档缺少字段盒规则");
    const fieldBody = field.map((block) => block.body).join("\n");
    assert.match(fieldBody, /grid-template-rows:\s*auto minmax\(0, 1fr\)/, "正文盒没有接管剩余的网格行");
    assert.match(fieldBody, /min-height:\s*0/);

    const code = blocks.filter((block) => block.selector.includes(".task-trace-code"));
    assert.ok(code.length, "查看器正文档缺少正文盒规则");
    assert.match(code.map((block) => block.body).join("\n"), /max-height:\s*none/, "查看器里的正文盒还套着详情页封顶");
});

test("Markdown 取数失败时退回 iframe 原文", async () => {
    const { openMediaAnchor, mediaViewerState, document } = loadApp({
        fetchImpl: async () => {
            throw new Error("network down");
        },
    });

    openMediaAnchor({ url: "https://example.com/notes.md", name: "notes.md", kind: "auto" });
    await new Promise((resolve) => setTimeout(resolve, 0));
    const frame = findCreated(document, (el) => el.tagName === "IFRAME");
    assert.ok(frame, "取数失败时没有退回原文 iframe");
    assert.equal(frame.src, "https://example.com/notes.md");
    assert.equal(mediaViewerState.body.children.includes(frame), true);
});

test("图片锚点在程序内开预览层显示", () => {
    const { openMediaAnchor, mediaViewerState, document } = loadApp();

    const opened = openMediaAnchor({ url: "http://localhost/api/ceo/media/original?token=abc", name: "截图.png", kind: "image" });

    assert.equal(opened, true);
    assert.ok(findCreated(document, (el) => el.id === "media-viewer-drawer"), "预览抽屉未挂上");
    const image = mediaViewerState.body.children.find((child) => child.tagName === "IMG");
    assert.ok(image, "图片未进本层显示");
    assert.equal(image.src, "http://localhost/api/ceo/media/original?token=abc");
    assert.equal(mediaViewerState.title.textContent, "截图.png");
    // 图片模式要等解码完再开窗，避免首帧先亮一个空白窗。
    image.naturalWidth = 800;
    image.naturalHeight = 600;
    image.dispatchEvent({ type: "load" });
    assert.equal(mediaViewerState.open, true);
});

test("文档类锚点开信息窗口，不再点开即下载", () => {
    const { openMediaAnchor, mediaViewerState, document } = loadApp();

    const opened = openMediaAnchor({ url: "http://localhost/a.docx", name: "book.docx", kind: "auto" });

    assert.equal(opened, true);
    assert.equal(mediaViewerState.open, true);
    const card = mediaViewerState.body.children.find((child) => String(child.className).includes("media-viewer-file-card"));
    assert.ok(card, "信息卡未挂上");
    assert.equal(mediaViewerState.drawer.dataset.kind, "file");
    assert.equal(mediaViewerState.saveBtn.hidden, false, "下载键该留在窗口里");
    // 点文件本身不该再触发一次下载锚点。
    assert.equal(findCreated(document, (el) => el.tagName === "A"), null);
});

test("音频与视频进原生播放器档", () => {
    const audioApp = loadApp();
    audioApp.openMediaAnchor({ url: "http://localhost/voice.mp3", name: "voice.mp3", kind: "auto" });
    const audioCard = audioApp.mediaViewerState.body.children.find((child) => String(child.className).includes("media-viewer-audio-card"));
    assert.ok(audioCard, "音频信息卡未挂上");
    const audio = audioCard.children.find((child) => child.tagName === "AUDIO");
    assert.ok(audio, "音频未进播放器");
    assert.equal(audio.src, "http://localhost/voice.mp3");
    assert.equal(audio.controls, true);
    assert.equal(audioApp.mediaViewerState.open, true);
    assert.equal(audioApp.mediaViewerState.drawer.dataset.kind, "audio");

    const videoApp = loadApp();
    videoApp.openMediaAnchor({ url: "http://localhost/clip.mp4", name: "clip.mp4", kind: "auto" });
    const video = videoApp.mediaViewerState.body.children.find((child) => child.tagName === "VIDEO");
    assert.ok(video, "视频未进播放器");
    assert.equal(video.src, "http://localhost/clip.mp4");
    assert.equal(video.controls, true);
    // 窗口固定尺寸后不再等元数据：开窗即显示，缩放条只在图片档出现。
    assert.equal(videoApp.mediaViewerState.open, true);
    assert.equal(videoApp.mediaViewerState.zoomBar.hidden, true);
});

test("文本类附件取回正文后在窗口内排版，不再退回 iframe 原文", async () => {
    const requests = [];
    const { openMediaAnchor, mediaViewerState, document } = loadApp({
        fetchImpl: async (url) => {
            requests.push(url);
            return { ok: true, text: async () => "第一行\n第二行" };
        },
    });

    openMediaAnchor({ url: "/api/ceo/media/original?token=abc", name: "notes.txt", kind: "auto" });
    assert.equal(findCreated(document, (el) => el.tagName === "IFRAME"), null, "文本档不该建 iframe");
    const code = mediaViewerState.body.children.find((child) => String(child.className).includes("media-viewer-code"));
    assert.ok(code, "等宽正文容器未挂上");
    await new Promise((resolve) => setTimeout(resolve, 0));

    assert.deepEqual(requests, ["/api/ceo/media/original?token=abc"]);
    assert.match(code.innerHTML, /media-viewer-ln">1</);
    assert.match(code.innerHTML, /第一行/);
    assert.equal(mediaViewerState.text, "第一行\n第二行");
    assert.equal(mediaViewerState.copyBtn.hidden, false, "复制键该留给有正文的档");
    assert.equal(mediaViewerState.lineBtn.hidden, false, "行号键只在文本族出现");
});

test("行号与换行开关改的是同一只正文容器", () => {
    const { openMediaAnchor, mediaViewerState } = loadApp({
        fetchImpl: async () => ({ ok: true, text: async () => "一\n二" }),
    });

    openMediaAnchor({ url: "/notes.txt", name: "notes.txt", kind: "auto" });
    const code = mediaViewerState.body.children.find((child) => String(child.className).includes("media-viewer-code"));
    mediaViewerState.lineBtn.dispatchEvent({ type: "click" });
    assert.equal(code.classList.contains("no-ln"), true);
    mediaViewerState.wrapBtn.dispatchEvent({ type: "click" });
    assert.equal(code.classList.contains("is-wrap"), true);
    assert.equal(mediaViewerState.lineBtn.getAttribute("aria-pressed"), "false");
    assert.equal(mediaViewerState.wrapBtn.getAttribute("aria-pressed"), "true");
});

test("csv 附件渲染成表格，数字列右对齐", async () => {
    const { openMediaAnchor, mediaViewerState } = loadApp({
        fetchImpl: async () => ({ ok: true, text: async () => "月份,新增\n2026-07,1820" }),
    });

    openMediaAnchor({ url: "/data.csv", name: "data.csv", kind: "auto" });
    const sheet = mediaViewerState.body.children.find((child) => String(child.className).includes("media-viewer-sheet"));
    assert.ok(sheet, "表格容器未挂上");
    await new Promise((resolve) => setTimeout(resolve, 0));

    assert.match(sheet.innerHTML, /<table class="media-viewer-grid">/);
    assert.match(sheet.innerHTML, /<th class="is-num">新增<\/th>/);
    assert.match(sheet.innerHTML, /<td class="is-num">1820<\/td>/);
});

test("查看窗口从供文件路由读取真实文件名、创建时间与打开文件夹能力", async () => {
    const requests = [];
    const { openMediaAnchor, mediaViewerState } = loadApp({
        fetchImpl: async (url) => {
            requests.push(url);
            return {
                ok: true,
                json: async () => ({
                    ok: true,
                    name: "季度报告.docx",
                    size: 2048,
                    // 本地日历时刻 → ISO：前端再按宿主时区渲染回同一串，任何时区的 runner 都印 15:22。
                    created_at: new Date(2026, 11, 4, 15, 22, 31).toISOString(),
                    reveal: true,
                }),
            };
        },
    });

    openMediaAnchor({
        url: "http://localhost/api/ceo/media/original?token=abc",
        name: "report.docx",
        kind: "auto",
        title: "季度报告",
    });
    await new Promise((resolve) => setTimeout(resolve, 0));

    assert.deepEqual(requests, ["/api/ceo/media/original?token=abc&info=1"]);
    assert.equal(mediaViewerState.title.textContent, "季度报告.docx");
    assert.equal(mediaViewerState.name, "季度报告.docx", "下载键要带真实文件名");
    assert.match(mediaViewerState.subtitle.textContent, /创建于 2026-12-04 15:22/);
    assert.match(mediaViewerState.subtitle.textContent, /2\.0 KB/);
    assert.equal(mediaViewerState.revealBtn.hidden, false);
});

test("打开所在文件夹按钮走 reveal 旁路，服务端拒绝时只提示不重试", async () => {
    const requests = [];
    const { openMediaAnchor, mediaViewerState } = loadApp({
        fetchImpl: async (url) => {
            requests.push(url);
            return {
                ok: true,
                json: async () => ({ ok: false, name: "a.docx", size: 10, created_at: "", reveal: true }),
            };
        },
    });

    openMediaAnchor({
        url: "http://localhost/api/ceo/uploads/file?session_id=web:test&path=a.docx",
        name: "a.docx",
        kind: "auto",
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.equal(mediaViewerState.revealBtn.hidden, false);
    requests.length = 0;

    mediaViewerState.revealBtn.dispatchEvent({ type: "click" });
    await new Promise((resolve) => setTimeout(resolve, 0));
    assert.deepEqual(requests, [
        "/api/ceo/uploads/file?session_id=web%3Atest&path=a.docx&reveal=1",
    ]);
});

test("文本 ref 走服务端一屏那条车道，不整份搬进页面", () => {
    const hydrated = [];
    const { openMediaViewer, mediaViewerState } = loadApp({
        onHydrate: (root) => {
            hydrated.push(root);
        },
    });

    openMediaViewer({ mode: "content", title: "完整内容", outputRef: "artifact:e9f4b91c3391" });

    assert.match(mediaViewerState.body.innerHTML, /task-trace-output-value/);
    assert.match(mediaViewerState.body.innerHTML, /data-output-ref="artifact:e9f4b91c3391"/);
    assert.match(mediaViewerState.body.innerHTML, /task-trace-more/);
    assert.deepEqual(hydrated, [mediaViewerState.body], "未用既有取数车道水合首屏");
});

test("委托点击接管媒体锚点，带修饰键的点击留给浏览器", () => {
    const { bindMediaViewer, mediaViewerState, document } = loadApp();
    bindMediaViewer();

    const anchor = new TestElement("A");
    anchor.setAttribute("href", "http://localhost/pic.jpg");
    anchor.setAttribute("data-media-open", "image");
    anchor.setAttribute("data-media-name", "pic.jpg");

    const img = new TestElement("IMG");
    img.closest = (selector) => (selector === "a[data-media-open]" ? anchor : null);
    let prevented = 0;
    const preventDefault = () => {
        prevented += 1;
    };
    document.dispatchEvent({ type: "click", button: 0, target: img, preventDefault });
    assert.equal(prevented, 1);
    // 图片模式等解码完、量好窗框再开：桩里手动补一次 load。
    const opener = mediaViewerState.body.children[0];
    opener.naturalWidth = 640;
    opener.naturalHeight = 480;
    opener.dispatchEvent({ type: "load" });
    assert.equal(mediaViewerState.open, true);

    const plain = new TestElement("A");
    plain.closest = () => anchor;
    document.dispatchEvent({ type: "click", button: 0, ctrlKey: true, target: plain, preventDefault });
    assert.equal(prevented, 1, "修饰键点击不该被接管");
});

test("关闭预览层等淡出走完再收掉本层内容并回报是否真的关过", async () => {
    const { openMediaViewer, closeMediaViewer, mediaViewerState } = loadApp();

    assert.equal(closeMediaViewer(), false, "没开过就不该报告关闭");
    openMediaViewer({ mode: "image", url: "http://localhost/a.png", title: "a.png" });
    const opener = mediaViewerState.body.children[0];
    opener.naturalWidth = 400;
    opener.naturalHeight = 300;
    opener.dispatchEvent({ type: "load" });
    assert.equal(closeMediaViewer(), true);
    assert.equal(mediaViewerState.open, false);
    // 收起动画期间内容还在：立刻清空会在淡出途中露出一张空白窗。
    assert.equal(mediaViewerState.body.children.length, 1);
    await new Promise((resolve) => setTimeout(resolve, 240));
    assert.equal(mediaViewerState.body.children.length, 0, "淡出结束后 iframe/图片该被摘掉");
});

test("图片档滚轮缩放：拦下滚轮并改变缩放倍数", () => {
    const { handleMediaViewerWheel, mediaViewerState } = loadApp();
    mediaViewerState.open = true;
    mediaViewerState.imageEl = { naturalWidth: 800, style: { removeProperty() {} } };
    mediaViewerState.zoomLabel = null;
    mediaViewerState.zoom = 1;
    let prevented = 0;

    assert.equal(
        handleMediaViewerWheel({ deltaY: -100, preventDefault: () => { prevented += 1; } }),
        true
    );
    assert.ok(mediaViewerState.zoom > 1, `滚轮向上要放大，实际 ${mediaViewerState.zoom}`);
    assert.equal(prevented, 1, "图片档必须拦下滚轮，避免同时滚动正文");

    handleMediaViewerWheel({ deltaY: 100, preventDefault() {} });
    assert.ok(Math.abs(mediaViewerState.zoom - 1) < 0.001, "反向滚动要回到原倍数");

    mediaViewerState.zoom = 3.9;
    handleMediaViewerWheel({ deltaY: -1000, preventDefault() {} });
    assert.equal(mediaViewerState.zoom, 4, "放大上限仍是 4 倍");

    let modified = 0;
    assert.equal(
        handleMediaViewerWheel({ deltaY: -100, ctrlKey: true, preventDefault: () => { modified += 1; } }),
        false,
        "Ctrl+滚轮留给浏览器缩放"
    );
    assert.equal(modified, 0);
});

test("滚轮缩放以光标为中心：图片放大后补滚动量", () => {
    const { handleMediaViewerWheel, mediaViewerZoomScrollShift, mediaViewerState } = loadApp();
    mediaViewerState.open = true;
    const img = {
        naturalWidth: 400,
        style: {
            _width: "",
            removeProperty(name) { delete this[name]; },
            set width(value) { this._width = value; },
            get width() { return this._width; },
        },
        getBoundingClientRect() {
            const width = Number.parseFloat(String(this.style.width || "")) || 400;
            return { left: 100, top: 100, width, height: width / 2 };
        },
    };
    mediaViewerState.imageEl = img;
    mediaViewerState.zoom = 1;
    mediaViewerState.zoomLabel = null;
    mediaViewerState.body = { scrollLeft: 0, scrollTop: 0 };

    // 光标在图片中心：放大后图片左/上边被推到光标左上方，滚动量要把它拉回来。
    handleMediaViewerWheel({ deltaY: -100, clientX: 300, clientY: 200, preventDefault() {} });
    assert.ok(mediaViewerState.zoom > 1, "滚轮向上要放大");
    const afterWidth = Number.parseFloat(String(img.style.width)) || 0;
    assert.ok(afterWidth > 400);
    assert.ok(mediaViewerState.body.scrollLeft > 0, "放大后要向右补滚动量");
    assert.ok(mediaViewerState.body.scrollTop > 0, "放大后要向下补滚动量");

    // 光标在图片左上角：那一点本来就是原点，不该产生滚动。
    const shift = mediaViewerZoomScrollShift({
        clientX: 100,
        clientY: 100,
        anchorRatioX: 0,
        anchorRatioY: 0,
        afterRect: { left: 100, top: 100, width: 800, height: 400 },
    });
    assert.equal(shift.left, 0);
    assert.equal(shift.top, 0);
});

test("图片按住拖动：滚动量跟着指针反向移动，松手清状态", () => {
    const { beginMediaViewerPan, moveMediaViewerPan, endMediaViewerPan, mediaViewerState } = loadApp();
    const classes = new Set();
    const body = {
        scrollLeft: 50,
        scrollTop: 20,
        classList: {
            add(name) { classes.add(name); },
            remove(name) { classes.delete(name); },
            contains(name) { return classes.has(name); },
        },
    };
    const img = { setPointerCapture() {}, releasePointerCapture() {} };
    mediaViewerState.open = true;
    mediaViewerState.body = body;
    mediaViewerState.imageEl = img;

    beginMediaViewerPan({ pointerId: 1, pointerType: "mouse", button: 0, clientX: 100, clientY: 100, preventDefault() {} });
    assert.equal(mediaViewerState.pan.startX, 100);
    assert.equal(classes.has("is-panning"), true);

    moveMediaViewerPan({ pointerId: 1, clientX: 60, clientY: 80 });
    assert.equal(body.scrollLeft, 90, "向左拖 40px，滚动条往右补 40px");
    assert.equal(body.scrollTop, 40, "向上拖 20px，滚动条往下补 20px");

    // 拖过头时夹到 0，不出现负滚动。
    moveMediaViewerPan({ pointerId: 1, clientX: 400, clientY: 400 });
    assert.equal(body.scrollLeft, 0);
    assert.equal(body.scrollTop, 0);

    endMediaViewerPan({ pointerId: 1 });
    assert.equal(mediaViewerState.pan, null);
    assert.equal(classes.has("is-panning"), false);
});

test("非左键不进入拖动", () => {
    const { beginMediaViewerPan, mediaViewerState } = loadApp();
    mediaViewerState.open = true;
    mediaViewerState.body = { scrollLeft: 0, scrollTop: 0, classList: { add() {}, remove() {}, contains() { return false; } } };
    mediaViewerState.imageEl = { setPointerCapture() {} };
    beginMediaViewerPan({ pointerId: 2, pointerType: "mouse", button: 2, clientX: 10, clientY: 10 });
    assert.equal(mediaViewerState.pan, null);
});

test("非图片档不吃滚轮", () => {
    const { handleMediaViewerWheel, mediaViewerState } = loadApp();
    mediaViewerState.open = true;
    mediaViewerState.imageEl = null;
    let prevented = 0;

    assert.equal(handleMediaViewerWheel({ deltaY: -100, preventDefault: () => { prevented += 1; } }), false);
    assert.equal(prevented, 0, "文本/视频档的滚轮要留给正文滚动");
});

test("导出配置包共用同一条下载车道", () => {
    const { downloadConfigBundleFile, document } = loadApp();

    downloadConfigBundleFile("g3ku-config-bundle-20260924-010203.g3kucb");

    const anchor = findCreated(document, (el) => el.tagName === "A");
    assert.ok(anchor, "导出未触发下载");
    assert.equal(anchor.download, "g3ku-config-bundle-20260924-010203.g3kucb");
    assert.deepEqual(anchor.clicks, [
        "http://localhost/api/bootstrap/config-bundle/download?filename=g3ku-config-bundle-20260924-010203.g3kucb",
    ]);
});
