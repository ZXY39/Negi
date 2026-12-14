"use strict";

// 程序内媒体查看器。界面里的图片/附件锚点过去写成 target="_blank"，那在 WebView2 里是一次
// 新窗请求，而 pywebview 把新窗请求交给系统浏览器——桌面窗口里点图片跳出去就是这样发生的。
// 现在所有 app 供的文件都在本层开窗：图片、音频、视频、markdown、文本/代码、csv 各有显示档，
// pdf 仍交浏览器内嵌，其余类型开信息卡；窗口是扁平的一具——动作键全在标题栏（行号 / 换行 /
// 复制 / 打开所在文件夹 / 下载 / 关闭），正文边到边铺满，不画分界线、没有底部按钮条。
// 真外链不带这些标记，仍然交系统浏览器。

const MEDIA_VIEWER_IMAGE_SUFFIXES = new Set(["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"]);
// 音频/视频进原生 <audio>/<video controls>：Chromium 认得的两族容器/编码。
const MEDIA_VIEWER_AUDIO_SUFFIXES = new Set(["mp3", "wav", "ogg", "oga", "m4a", "aac", "flac", "opus", "weba"]);
const MEDIA_VIEWER_VIDEO_SUFFIXES = new Set(["mp4", "webm", "m4v", "ogv", "mov"]);
// Markdown 不走 iframe 的 text/plain 原文：同源取回正文后用聊天同款渲染器排版。
const MEDIA_VIEWER_MARKDOWN_SUFFIXES = new Set(["md", "markdown"]);
// 只收服务端确实按 inline 供的类型：/api/ceo/media/original 的 inline 判定是 image（svg 除外）/
// audio/* / video/* / application/pdf/text/*，另加 `_INLINE_TEXT_SUFFIXES`（json/yaml/代码等被
// 显式按 text/plain 供）。收进 iframe 的 attachment 类型不会显示，只会变成一次下载。
// 刻意不收 html / css / js / svg：它们被同源 iframe 加载时会在应用 origin 里执行脚本。
const MEDIA_VIEWER_EMBED_SUFFIXES = new Set([
    "pdf",
    "txt", "log", "rst", "csv", "tsv", "srt", "vtt",
    "json", "jsonl", "yaml", "yml", "toml", "ini", "cfg", "conf", "xml",
    "py", "sh", "bash", "bat", "ps1", "sql", "java", "c", "h", "cpp", "hpp",
    "rs", "go", "rb", "php", "lua", "r", "kt", "swift",
]);
// 内嵌档里再分两族：能按文本取回、在窗口内排版的（等宽正文 / 表格），与只能交给浏览器内嵌的（pdf）。
const MEDIA_VIEWER_CSV_SUFFIXES = new Set(["csv", "tsv"]);
const MEDIA_VIEWER_TEXT_SUFFIXES = new Set([
    "txt", "log", "rst", "srt", "vtt",
    "json", "jsonl", "yaml", "yml", "toml", "ini", "cfg", "conf", "xml",
    "py", "sh", "bash", "bat", "ps1", "sql", "java", "c", "h", "cpp", "hpp",
    "rs", "go", "rb", "php", "lua", "r", "kt", "swift",
]);
// 只有语法形状稳定的这几族上着色；日志与纯文本保持原样，免得给噪音上色。
const MEDIA_VIEWER_HIGHLIGHT_SUFFIXES = new Set([
    "json", "jsonl", "yaml", "yml", "toml", "ini", "cfg", "conf",
    "py", "sh", "bash", "sql", "java", "c", "h", "cpp", "hpp", "rs", "go", "rb", "php", "lua", "kt", "swift",
]);
// 文件信息（真实文件名/大小/创建时间）与「打开所在文件夹」只对这些同源供文件路由成立：
// 查询参数带着 token 或会话路径，服务端能用与取字节完全相同的边界解析回本地路径。
// 其它 URL（外链、静态资源）没有本地路径可查，窗口只留下载。
const MEDIA_VIEWER_FILE_ACTION_PATHS = new Set([
    "/api/ceo/media/original",
    "/api/ceo/uploads/file",
    "/api/ceo/external-upload-file",
    "/api/content/file",
]);
// 正文取回的两道闸门：字符数防巨型文件把内存吃满，行数防 DOM 行盒把主线程冻住。
// 超限只截断显示并注明行数，全量仍走下载。
const MEDIA_VIEWER_TEXT_CHAR_LIMIT = 200000;
const MEDIA_VIEWER_TEXT_LINE_LIMIT = 6000;

const mediaViewerState = {
    backdrop: null,
    drawer: null,
    title: null,
    subtitle: null,
    badge: null,
    icon: null,
    body: null,
    saveBtn: null,
    revealBtn: null,
    copyBtn: null,
    lineBtn: null,
    wrapBtn: null,
    zoomBar: null,
    zoomLabel: null,
    imageEl: null,
    pan: null,
    codeEl: null,
    url: "",
    name: "",
    text: "",
    kind: "",
    suffix: "",
    sizeText: "",
    infoText: "",
    createdText: "",
    wrap: false,
    lineNumbers: true,
    zoom: "fit",
    open: false,
    openToken: 0,
    closeTimer: 0,
};

function mediaViewerSuffix(name = "") {
    const base = String(name || "").split(/[\\/]/).pop() || "";
    const dot = base.lastIndexOf(".");
    return dot > 0 ? base.slice(dot + 1).toLowerCase() : "";
}

function resolveMediaViewerMode({ kind = "", name = "" } = {}) {
    if (String(kind || "").trim() === "image") return "image";
    const suffix = mediaViewerSuffix(name);
    if (MEDIA_VIEWER_IMAGE_SUFFIXES.has(suffix)) return "image";
    if (MEDIA_VIEWER_AUDIO_SUFFIXES.has(suffix)) return "audio";
    if (MEDIA_VIEWER_VIDEO_SUFFIXES.has(suffix)) return "video";
    if (MEDIA_VIEWER_MARKDOWN_SUFFIXES.has(suffix)) return "markdown";
    if (MEDIA_VIEWER_EMBED_SUFFIXES.has(suffix)) return "embed";
    return "file";
}

// 分派档（mode）之下再定显示族：embed 里 pdf 留在浏览器内嵌，文本族进窗口内排版。
function resolveMediaViewerKind(mode, name) {
    if (mode !== "embed") return mode;
    const suffix = mediaViewerSuffix(name);
    if (MEDIA_VIEWER_CSV_SUFFIXES.has(suffix)) return "csv";
    if (MEDIA_VIEWER_TEXT_SUFFIXES.has(suffix)) {
        return MEDIA_VIEWER_HIGHLIGHT_SUFFIXES.has(suffix) ? "code" : "text";
    }
    return "embed";
}

const MEDIA_VIEWER_KIND_ICONS = {
    image: "image",
    audio: "music",
    video: "film",
    markdown: "file-text",
    text: "align-left",
    code: "code",
    csv: "table",
    embed: "file-text",
    content: "file-text",
    file: "archive",
};

const MEDIA_VIEWER_KIND_TONES = {
    image: "image",
    audio: "audio",
    video: "video",
    markdown: "doc",
    text: "text",
    code: "code",
    csv: "data",
    embed: "doc",
    content: "text",
    file: "file",
};

function ensureMediaViewerSurface() {
    if (mediaViewerState.backdrop && mediaViewerState.drawer) return;
    const backdrop = document.createElement("div");
    backdrop.id = "media-viewer-backdrop";
    backdrop.className = "detail-backdrop";
    backdrop.setAttribute("aria-hidden", "true");

    const drawer = document.createElement("section");
    drawer.id = "media-viewer-drawer";
    drawer.className = "panel detail-drawer media-viewer-drawer";
    drawer.setAttribute("role", "dialog");
    drawer.setAttribute("aria-modal", "true");
    drawer.setAttribute("aria-hidden", "true");
    drawer.setAttribute("aria-labelledby", "media-viewer-title");
    drawer.tabIndex = -1;
    drawer.innerHTML = `
        <header class="media-viewer-header">
            <span class="media-viewer-icon" id="media-viewer-icon"><i data-lucide="file-text"></i></span>
            <div class="media-viewer-titles">
                <div class="media-viewer-name-row">
                    <h2 id="media-viewer-title" class="media-viewer-name">内容预览</h2>
                    <span id="media-viewer-badge" class="media-viewer-badge" hidden></span>
                </div>
                <p id="media-viewer-subtitle" class="media-viewer-meta" hidden></p>
            </div>
            <div class="media-viewer-actions">
                <button id="media-viewer-line-btn" class="media-viewer-btn" type="button" title="行号" aria-label="行号" aria-pressed="true" hidden><i data-lucide="hash"></i></button>
                <button id="media-viewer-wrap-btn" class="media-viewer-btn" type="button" title="自动换行" aria-label="自动换行" aria-pressed="false" hidden><i data-lucide="wrap-text"></i></button>
                <button id="media-viewer-copy-btn" class="media-viewer-btn" type="button" title="复制全文" aria-label="复制全文" hidden><i data-lucide="copy"></i></button>
                <button id="media-viewer-reveal-btn" class="media-viewer-btn" type="button" title="打开所在文件夹" aria-label="打开所在文件夹" hidden><i data-lucide="folder-open"></i></button>
                <button id="media-viewer-save-btn" class="media-viewer-btn" type="button" title="下载" aria-label="下载" hidden><i data-lucide="download"></i></button>
                <button id="media-viewer-close-btn" class="media-viewer-btn" type="button" title="关闭 (Esc)" aria-label="关闭" data-modal-close><i data-lucide="x"></i></button>
            </div>
        </header>
        <div id="media-viewer-body" class="media-viewer-body"></div>
        <div id="media-viewer-zoombar" class="media-viewer-zoombar" hidden>
            <button id="media-viewer-zoom-out" class="media-viewer-btn" type="button" title="缩小" aria-label="缩小"><i data-lucide="minus"></i></button>
            <span id="media-viewer-zoom-label" class="media-viewer-zoom-label">适应</span>
            <button id="media-viewer-zoom-in" class="media-viewer-btn" type="button" title="放大" aria-label="放大"><i data-lucide="plus"></i></button>
            <button id="media-viewer-zoom-fit" class="media-viewer-btn" type="button" title="适应窗口" aria-label="适应窗口"><i data-lucide="maximize"></i></button>
        </div>`;

    document.body.appendChild(backdrop);
    document.body.appendChild(drawer);
    mediaViewerState.backdrop = backdrop;
    mediaViewerState.drawer = drawer;
    mediaViewerState.title = drawer.querySelector("#media-viewer-title");
    mediaViewerState.subtitle = drawer.querySelector("#media-viewer-subtitle");
    mediaViewerState.badge = drawer.querySelector("#media-viewer-badge");
    mediaViewerState.icon = drawer.querySelector("#media-viewer-icon");
    mediaViewerState.body = drawer.querySelector("#media-viewer-body");
    mediaViewerState.saveBtn = drawer.querySelector("#media-viewer-save-btn");
    mediaViewerState.revealBtn = drawer.querySelector("#media-viewer-reveal-btn");
    mediaViewerState.copyBtn = drawer.querySelector("#media-viewer-copy-btn");
    mediaViewerState.lineBtn = drawer.querySelector("#media-viewer-line-btn");
    mediaViewerState.wrapBtn = drawer.querySelector("#media-viewer-wrap-btn");
    mediaViewerState.zoomBar = drawer.querySelector("#media-viewer-zoombar");
    mediaViewerState.zoomLabel = drawer.querySelector("#media-viewer-zoom-label");
    // wheel 必须 non-passive 才能 preventDefault：图片档拦下滚轮做缩放，其他档位放行滚动。
    mediaViewerState.body?.addEventListener("wheel", handleMediaViewerWheel, { passive: false });

    drawer.querySelector("#media-viewer-close-btn")?.addEventListener("click", () => closeMediaViewer());
    mediaViewerState.saveBtn?.addEventListener("click", () => {
        triggerMediaDownload(mediaViewerState.url, mediaViewerState.name);
    });
    mediaViewerState.revealBtn?.addEventListener("click", () => revealMediaViewerInFolder());
    mediaViewerState.copyBtn?.addEventListener("click", () => {
        void copyMediaViewerText();
    });
    mediaViewerState.lineBtn?.addEventListener("click", () => toggleMediaViewerOption("lineNumbers"));
    mediaViewerState.wrapBtn?.addEventListener("click", () => toggleMediaViewerOption("wrap"));
    drawer.querySelector("#media-viewer-zoom-out")?.addEventListener("click", () => stepMediaViewerZoom(1 / 1.25));
    drawer.querySelector("#media-viewer-zoom-in")?.addEventListener("click", () => stepMediaViewerZoom(1.25));
    drawer.querySelector("#media-viewer-zoom-fit")?.addEventListener("click", () => {
        mediaViewerState.zoom = "fit";
        applyMediaViewerZoom();
    });
    backdrop.addEventListener("click", (event) => {
        if (event.target === backdrop) closeMediaViewer();
    });
    // 续读沿用轨迹字段那条车道：正文按服务端一屏取，不整份搬进页面。
    drawer.addEventListener("click", (event) => {
        const more = event.target instanceof Element ? event.target.closest(".task-trace-more") : null;
        if (more && typeof loadMoreTraceOutputBlock === "function") {
            void loadMoreTraceOutputBlock(more);
        }
    });
}

// 图片放大后按住拖动：记录按下时的滚动位置，指针移动多少就把滚动反向补多少，
// 视觉上就是图片跟着手走。小图没有滚动余量时拖动不产生位移，也不会误触别的动作。
function beginMediaViewerPan(event) {
    const img = mediaViewerState.imageEl;
    const body = mediaViewerState.body;
    if (!mediaViewerState.open || !img || !body) return;
    if (event?.pointerType === "mouse" && event.button !== 0) return;
    mediaViewerState.pan = {
        pointerId: Number.isInteger(event?.pointerId) ? event.pointerId : null,
        startX: Number(event?.clientX) || 0,
        startY: Number(event?.clientY) || 0,
        scrollLeft: Number(body.scrollLeft) || 0,
        scrollTop: Number(body.scrollTop) || 0,
    };
    body.classList?.add("is-panning");
    if (typeof img.setPointerCapture === "function" && mediaViewerState.pan.pointerId !== null) {
        try {
            img.setPointerCapture(mediaViewerState.pan.pointerId);
        } catch (error) {
            void error;
        }
    }
    event?.preventDefault?.();
}

function moveMediaViewerPan(event) {
    const pan = mediaViewerState.pan;
    const body = mediaViewerState.body;
    if (!pan || !body) return;
    const pointerId = Number.isInteger(event?.pointerId) ? event.pointerId : null;
    if (pan.pointerId !== null && pointerId !== null && pan.pointerId !== pointerId) return;
    body.scrollLeft = Math.max(0, pan.scrollLeft - (Number(event?.clientX) - pan.startX || 0));
    body.scrollTop = Math.max(0, pan.scrollTop - (Number(event?.clientY) - pan.startY || 0));
    event?.preventDefault?.();
}

function endMediaViewerPan(event) {
    const pan = mediaViewerState.pan;
    if (!pan) return;
    const pointerId = Number.isInteger(event?.pointerId) ? event.pointerId : null;
    if (pan.pointerId !== null && pointerId !== null && pan.pointerId !== pointerId) return;
    const img = mediaViewerState.imageEl;
    mediaViewerState.pan = null;
    mediaViewerState.body?.classList?.remove("is-panning");
    if (img && typeof img.releasePointerCapture === "function" && pan.pointerId !== null) {
        try {
            img.releasePointerCapture(pan.pointerId);
        } catch (error) {
            void error;
        }
    }
}

function renderMediaViewerImage(url, title) {
    const img = document.createElement("img");
    img.className = "media-viewer-image";
    img.src = url;
    img.alt = title;
    // 放大后要能按住拖动：先关掉浏览器自带的图片拖拽与选中，再走指针拖动滚动。
    img.draggable = false;
    img.addEventListener("dragstart", (event) => event.preventDefault?.());
    img.addEventListener("pointerdown", beginMediaViewerPan);
    img.addEventListener("pointermove", moveMediaViewerPan);
    img.addEventListener("pointerup", endMediaViewerPan);
    img.addEventListener("pointercancel", endMediaViewerPan);
    img.addEventListener("lostpointercapture", endMediaViewerPan);
    img.addEventListener("error", () => {
        mediaViewerState.body.innerHTML = '<div class="empty-state">这个文件已经读不到了。</div>';
        if (mediaViewerState.zoomBar) mediaViewerState.zoomBar.hidden = true;
    });
    mediaViewerState.body.appendChild(img);
    mediaViewerState.imageEl = img;
    return img;
}

function renderMediaViewerVideo(url, title) {
    const video = document.createElement("video");
    video.className = "media-viewer-video";
    video.controls = true;
    video.preload = "metadata";
    video.src = url;
    if (title) video.title = title;
    mediaViewerState.body.appendChild(video);
    return video;
}

function renderMediaViewerEmbed(url, title) {
    const frame = document.createElement("iframe");
    frame.className = "media-viewer-frame";
    frame.src = url;
    frame.title = title;
    mediaViewerState.body.appendChild(frame);
}

function renderMediaViewerAudio(url, title) {
    const card = document.createElement("div");
    card.className = "media-viewer-audio-card";
    const bars = [10, 18, 26, 14, 30, 22, 34, 16, 28, 20, 32, 12, 24, 30, 18, 26, 14, 22, 28, 16]
        .map((height) => `<i style="height:${height}px"></i>`).join("");
    card.innerHTML = `<span class="media-viewer-big-icon"><i data-lucide="music"></i></span><div class="media-viewer-wave">${bars}</div>`;
    const audio = document.createElement("audio");
    audio.className = "media-viewer-audio";
    audio.controls = true;
    audio.preload = "metadata";
    audio.src = url;
    if (title) audio.title = title;
    card.appendChild(audio);
    mediaViewerState.body.appendChild(card);
    return audio;
}

// 不可预览的类型不再点开即下载：开一张文件信息卡，动作仍在标题栏（打开所在文件夹 / 下载）。
function renderMediaViewerFileCard(name) {
    const card = document.createElement("div");
    card.className = "media-viewer-file-card";
    card.innerHTML =
        `<span class="media-viewer-big-icon"><i data-lucide="archive"></i></span>` +
        `<div class="media-viewer-file-name">${esc(name)}</div>` +
        `<div class="media-viewer-file-sub">这个格式不能直接预览</div>`;
    mediaViewerState.body.appendChild(card);
}

// 文件信息与打开文件夹挂在同一批供文件路由上（query 加 info=1 / reveal=1），
// 服务端用取字节同一套边界解析路径，前端不自己拼本地路径。
function mediaViewerActionUrl(url, action) {
    const raw = String(url || "").trim();
    if (!raw) return "";
    try {
        const base = typeof location !== "undefined" && location?.href ? location.href : "";
        const parsed = base ? new URL(raw, base) : new URL(raw);
        if (!MEDIA_VIEWER_FILE_ACTION_PATHS.has(parsed.pathname)) return "";
        if (base && parsed.origin !== location.origin) return "";
        parsed.searchParams.set(action, "1");
        return base ? parsed.toString() : `${parsed.pathname}${parsed.search}`;
    } catch (error) {
        void error;
        return "";
    }
}

function formatMediaViewerStamp(value) {
    const stamp = new Date(String(value || ""));
    if (Number.isNaN(stamp.getTime())) return "";
    const pad = (part) => String(part).padStart(2, "0");
    return `${stamp.getFullYear()}-${pad(stamp.getMonth() + 1)}-${pad(stamp.getDate())} ${pad(stamp.getHours())}:${pad(stamp.getMinutes())}`;
}

// 标题行下的读数：大小 · 行数/字数 · 创建时间。信息未到时只有锚点给的副标题。
function syncMediaViewerMeta() {
    const meta = mediaViewerState.subtitle;
    if (!meta) return;
    const bits = [mediaViewerState.sizeText, mediaViewerState.infoText, mediaViewerState.createdText]
        .map((bit) => String(bit || "").trim())
        .filter(Boolean);
    if (!bits.length) return;
    meta.textContent = bits.join(" · ");
    meta.hidden = false;
}

function applyMediaViewerFileInfo(info, openToken) {
    if (!info || mediaViewerState.openToken !== openToken) return;
    const name = String(info.name || "").trim();
    if (name) {
        // 下载键跟着真实文件名走（图片的 href 是缩略图，名字不能拿锚点标签）。
        mediaViewerState.title.textContent = name;
        mediaViewerState.name = name;
    }
    mediaViewerState.sizeText = typeof formatFileSize === "function" ? formatFileSize(info.size) : "";
    const created = formatMediaViewerStamp(info.created_at);
    mediaViewerState.createdText = created ? `创建于 ${created}` : "";
    if (mediaViewerState.revealBtn) mediaViewerState.revealBtn.hidden = !(info.reveal && name);
    syncMediaViewerMeta();
}

function syncMediaViewerFileInfo(url, openToken) {
    const endpoint = mediaViewerActionUrl(url, "info");
    if (!endpoint || typeof fetch !== "function") return;
    fetch(endpoint, { credentials: "same-origin" })
        .then((response) => (response.ok ? response.json() : null))
        .then((info) => applyMediaViewerFileInfo(info, openToken))
        .catch(() => null);
}

function revealMediaViewerInFolder() {
    const endpoint = mediaViewerActionUrl(mediaViewerState.url, "reveal");
    if (!endpoint || typeof fetch !== "function") return;
    const warn = () => {
        if (typeof showToast === "function") showToast({ title: "打不开所在文件夹", kind: "warn" });
    };
    fetch(endpoint, { credentials: "same-origin" })
        .then((response) => (response.ok ? response.json() : null))
        .then((result) => {
            if (!result || !result.ok) warn();
        })
        .catch(warn);
}

async function copyMediaViewerText() {
    const text = String(mediaViewerState.text || "");
    if (!text) return false;
    let copied = false;
    try {
        copied = typeof copyTextToClipboard === "function"
            ? await copyTextToClipboard(text)
            : await navigator.clipboard.writeText(text).then(() => true);
    } catch (error) {
        copied = false;
    }
    if (typeof showToast === "function") {
        showToast({ title: copied ? "已复制" : "复制失败", kind: copied ? "success" : "warn" });
    }
    return copied;
}

function toggleMediaViewerOption(name) {
    mediaViewerState[name] = !mediaViewerState[name];
    const code = mediaViewerState.codeEl;
    if (code) {
        code.classList.toggle("is-wrap", mediaViewerState.wrap);
        code.classList.toggle("no-ln", !mediaViewerState.lineNumbers);
    }
    if (mediaViewerState.lineBtn) mediaViewerState.lineBtn.setAttribute("aria-pressed", String(mediaViewerState.lineNumbers));
    if (mediaViewerState.wrapBtn) mediaViewerState.wrapBtn.setAttribute("aria-pressed", String(mediaViewerState.wrap));
}

function stepMediaViewerZoom(factor) {
    // 以“当前实际显示尺寸”为基准：fit 档下图片可能被缩到自然尺寸的几成，
    // 直接拿 1 当基准会让滚一格从 30% 跳到 112%。
    const img = mediaViewerState.imageEl;
    let base = Number(mediaViewerState.zoom) || 1;
    if (mediaViewerState.zoom === "fit" && img) {
        const natural = Number(img.naturalWidth) || 0;
        const shown = typeof img.getBoundingClientRect === "function" ? Number(img.getBoundingClientRect().width) || 0 : 0;
        base = natural > 0 && shown > 0 ? shown / natural : 1;
    }
    mediaViewerState.zoom = Math.min(4, Math.max(0.2, base * factor));
    applyMediaViewerZoom();
}

// 缩放后把光标下那一点钉回原位：返回需要补的滚动量（正数 = 向右/向下滚）。
function mediaViewerZoomScrollShift({ clientX = 0, clientY = 0, anchorRatioX = 0, anchorRatioY = 0, afterRect = null } = {}) {
    if (!afterRect) return { left: 0, top: 0 };
    const targetLeft = clientX - Number(afterRect.width || 0) * anchorRatioX;
    const targetTop = clientY - Number(afterRect.height || 0) * anchorRatioY;
    return {
        left: Number(afterRect.left || 0) - targetLeft,
        top: Number(afterRect.top || 0) - targetTop,
    };
}

// 图片档的滚轮缩放：普通滚轮一格（deltaY≈100）约 ±12%，触控板的小增量也能连续缩放；
// 缩放以鼠标位置为中心，图片大于窗口时补滚动量，避免只往右下角长。
// 非图片档不拦滚轮，正文照常滚动。
function handleMediaViewerWheel(event) {
    if (!mediaViewerState.open || !mediaViewerState.imageEl) return false;
    // Ctrl/Cmd + 滚轮是浏览器自己的缩放，别抢。
    if (event?.ctrlKey || event?.metaKey) return false;
    const delta = Number(event?.deltaY) || 0;
    if (!delta) return false;
    if (typeof event.preventDefault === "function") event.preventDefault();
    const img = mediaViewerState.imageEl;
    const body = mediaViewerState.body;
    const before = typeof img.getBoundingClientRect === "function" ? img.getBoundingClientRect() : null;
    const clampRatio = (value) => Math.max(0, Math.min(1, Number(value) || 0));
    const anchorRatioX = before && before.width > 0 ? clampRatio((event.clientX - before.left) / before.width) : 0.5;
    const anchorRatioY = before && before.height > 0 ? clampRatio((event.clientY - before.top) / before.height) : 0.5;
    stepMediaViewerZoom(Math.exp(-delta * 0.0012));
    const after = typeof img.getBoundingClientRect === "function" ? img.getBoundingClientRect() : null;
    if (body && after) {
        const shift = mediaViewerZoomScrollShift({
            clientX: Number(event.clientX) || 0,
            clientY: Number(event.clientY) || 0,
            anchorRatioX,
            anchorRatioY,
            afterRect: after,
        });
        body.scrollLeft = Math.max(0, Number(body.scrollLeft || 0) + shift.left);
        body.scrollTop = Math.max(0, Number(body.scrollTop || 0) + shift.top);
    }
    return true;
}

function applyMediaViewerZoom() {
    const img = mediaViewerState.imageEl;
    if (!img) return;
    const label = mediaViewerState.zoomLabel;
    if (mediaViewerState.zoom === "fit") {
        img.style.removeProperty?.("width");
        img.style.maxWidth = "100%";
        img.style.maxHeight = "100%";
        if (label) label.textContent = "适应";
        return;
    }
    const natural = Number(img.naturalWidth) || 0;
    img.style.maxWidth = "none";
    img.style.maxHeight = "none";
    img.style.width = natural ? `${Math.round(natural * mediaViewerState.zoom)}px` : "";
    if (label) label.textContent = `${Math.round(mediaViewerState.zoom * 100)}%`;
}

// 取数封顶：能流式读就边读边截，整份 text() 只在没有 body 通道时兜底。
async function readMediaViewerText(response, limit = MEDIA_VIEWER_TEXT_CHAR_LIMIT) {
    const body = response?.body;
    if (!body || typeof body.getReader !== "function") {
        const text = await response.text();
        return { text: text.slice(0, limit), truncated: text.length > limit };
    }
    const reader = body.getReader();
    const decoder = new TextDecoder("utf-8");
    let text = "";
    let truncated = false;
    try {
        for (;;) {
            const { done, value } = await reader.read();
            if (done) break;
            text += decoder.decode(value, { stream: true });
            if (text.length >= limit) {
                truncated = true;
                break;
            }
        }
        text += decoder.decode();
    } finally {
        try {
            await reader.cancel();
        } catch (error) {
            void error;
        }
    }
    if (text.length > limit) {
        text = text.slice(0, limit);
        truncated = true;
    }
    return { text, truncated };
}

const MEDIA_VIEWER_TOKEN_RE = /(?<comment>#[^\n]*|\/\/[^\n]*)|(?<key>"(?:\\.|[^"\\])*"(?=\s*:))|(?<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(?<number>\b\d+(?:\.\d+)?\b)|(?<keyword>\b(?:def|class|return|import|from|if|elif|else|for|while|try|except|finally|with|as|pass|break|continue|lambda|yield|async|await|None|True|False|and|or|not|in|is|raise|assert|del|global)\b)|(?<punct>[{}[\](),.:;])/g;

function highlightMediaViewerLine(line) {
    let out = "";
    let last = 0;
    MEDIA_VIEWER_TOKEN_RE.lastIndex = 0;
    let match = MEDIA_VIEWER_TOKEN_RE.exec(line);
    while (match) {
        out += esc(line.slice(last, match.index));
        const kind = Object.keys(match.groups).find((name) => match.groups[name] !== undefined);
        out += `<span class="media-viewer-tok-${kind}">${esc(match[0])}</span>`;
        last = match.index + match[0].length;
        match = MEDIA_VIEWER_TOKEN_RE.exec(line);
    }
    return out + esc(line.slice(last));
}

// 按行铺开：行号槽 + 正文槽，命中读取范围的行/字符给一层品牌色底。
function renderMediaViewerCodeHtml(text, { highlight = null, tokens = false } = {}) {
    const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
    const rawStartLine = Number(highlight?.startLine) || 0;
    const rawEndLine = Number(highlight?.endLine) || 0;
    const rawStartChar = Number(highlight?.startChar) || 0;
    const rawEndChar = Number(highlight?.endChar) || 0;
    const hasLineRange = rawStartLine > 0 || rawEndLine > 0;
    const hasCharRange = rawStartChar > 0 || rawEndChar > 0;
    const startLine = Math.max(1, rawStartLine || 1);
    const endLine = Math.max(startLine, Math.min(lines.length, rawEndLine || lines.length));
    const charLine = rawStartLine || 1;
    return lines.map((line, index) => {
        const lineNo = index + 1;
        const inLineRange = hasLineRange && lineNo >= startLine && lineNo <= endLine;
        const inCharRange = hasCharRange && !hasLineRange && lineNo === charLine;
        let body;
        if (inCharRange) {
            const chars = Array.from(line);
            const from = Math.max(0, rawStartChar ? rawStartChar - 1 : 0);
            const to = Math.min(chars.length, rawEndChar || chars.length);
            body = `${esc(chars.slice(0, from).join(""))}<mark>${esc(chars.slice(from, to).join(""))}</mark>${esc(chars.slice(to).join(""))}`;
        } else {
            body = tokens ? highlightMediaViewerLine(line) : esc(line);
        }
        const highlighted = inLineRange || inCharRange;
        return `<div class="media-viewer-line${highlighted ? " is-highlight" : ""}" data-line="${lineNo}">`
            + `<span class="media-viewer-ln">${lineNo}</span><span class="media-viewer-lc">${body || " "}</span></div>`;
    }).join("");
}

function scrollMediaViewerHighlightIntoView(container) {
    if (!container) return;
    const first = container.querySelector?.(".media-viewer-line.is-highlight");
    if (!first) return;
    const run = () => {
        if (typeof container.getBoundingClientRect !== "function" || typeof first.getBoundingClientRect !== "function") return;
        const containerRect = container.getBoundingClientRect();
        const lineRect = first.getBoundingClientRect();
        const delta = lineRect.top - containerRect.top;
        const maxScroll = Math.max(0, (container.scrollHeight || 0) - (container.clientHeight || 0));
        const target = container.scrollTop + delta - Math.max(0, (container.clientHeight - lineRect.height) / 2);
        container.scrollTop = Math.max(0, Math.min(maxScroll, target));
    };
    // 等这一帧把行盒排完再量，否则 clientHeight/scrollHeight 还是 0。
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(run);
    else run();
}

function splitMediaViewerCsvRow(line, delimiter) {
    const cells = [];
    let cell = "";
    let quoted = false;
    for (let index = 0; index < line.length; index += 1) {
        const char = line[index];
        if (quoted) {
            if (char === '"') {
                if (line[index + 1] === '"') {
                    cell += '"';
                    index += 1;
                } else {
                    quoted = false;
                }
            } else {
                cell += char;
            }
            continue;
        }
        if (char === '"') {
            quoted = true;
        } else if (char === delimiter) {
            cells.push(cell);
            cell = "";
        } else {
            cell += char;
        }
    }
    cells.push(cell);
    return cells;
}

function renderMediaViewerCsvHtml(text, delimiter = ",") {
    const rows = String(text ?? "").replace(/\r\n?/g, "\n").split("\n").filter((line) => line.trim() !== "")
        .map((line) => splitMediaViewerCsvRow(line, delimiter));
    if (!rows.length) return '<div class="empty-state">这个文件没有内容。</div>';
    const head = rows[0];
    const body = rows.slice(1);
    const isNum = (value) => /^-?[\d.,%]+$/.test(String(value ?? "").trim());
    const numericColumn = head.map((_, index) => body.length > 0 && body.every((row) => isNum(row[index])));
    const cell = (value, index, tag) => `<${tag} class="${numericColumn[index] ? "is-num" : ""}">${esc(value)}</${tag}>`;
    return `<table class="media-viewer-grid"><thead><tr>${head.map((value, index) => cell(value, index, "th")).join("")}</tr></thead>`
        + `<tbody>${body.map((row) => `<tr>${row.map((value, index) => cell(value, index, "td")).join("")}</tr>`).join("")}</tbody></table>`;
}

// 文本族：同源取回正文后在窗口内排版（等宽 + 行号 + 着色 / csv 表格）。
// 取数失败（外链、文件被回收）退回 iframe 原文，至少还能读到内容。
function renderMediaViewerText(url, title, openToken, { highlight = null, kind = "text" } = {}) {
    const container = document.createElement("div");
    container.className = kind === "csv"
        ? "media-viewer-sheet"
        : `media-viewer-code${mediaViewerState.wrap ? " is-wrap" : ""}${mediaViewerState.lineNumbers ? "" : " no-ln"}`;
    container.textContent = "正在加载…";
    mediaViewerState.body.appendChild(container);
    mediaViewerState.codeEl = container;
    const isCurrent = () => mediaViewerState.open === true && mediaViewerState.openToken === openToken;
    const fallbackToRaw = () => {
        if (!isCurrent()) return;
        mediaViewerState.body.replaceChildren();
        renderMediaViewerEmbed(url, title);
        if (typeof icons === "function") icons(true);
    };
    if (typeof fetch !== "function") {
        mediaViewerState.body.replaceChildren();
        renderMediaViewerEmbed(url, title);
        return container;
    }
    fetch(url, { credentials: "same-origin" })
        .then((response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return readMediaViewerText(response);
        })
        .then(({ text, truncated }) => {
            if (!isCurrent()) return;
            const lines = text.replace(/\r\n?/g, "\n").split("\n");
            const shown = lines.slice(0, MEDIA_VIEWER_TEXT_LINE_LIMIT);
            const cut = truncated || lines.length > shown.length;
            mediaViewerState.text = text;
            mediaViewerState.infoText = `${shown.length} 行 · ${text.length} 字`;
            container.innerHTML = kind === "csv"
                ? renderMediaViewerCsvHtml(shown.join("\n"), mediaViewerSuffix(title) === "tsv" ? "\t" : ",")
                : renderMediaViewerCodeHtml(shown.join("\n"), { highlight, tokens: kind === "code" });
            if (cut) {
                const note = document.createElement("div");
                note.className = "media-viewer-note";
                note.textContent = `只显示前 ${shown.length} 行`;
                container.appendChild(note);
            }
            syncMediaViewerMeta();
            scrollMediaViewerHighlightIntoView(container);
            if (typeof icons === "function") icons(true);
        })
        .catch(() => fallbackToRaw());
    return container;
}

// .md 附件按 Markdown 排版：iframe 只会把 text/plain 原文贴出来。取数用同源 fetch，
// 失败（外链、文件被回收）退回 iframe 原文，至少还能读到内容。
function renderMediaViewerMarkdown(url, title, openToken = 0) {
    const article = document.createElement("article");
    article.className = "markdown-content media-viewer-markdown";
    article.textContent = "正在加载…";
    mediaViewerState.body.appendChild(article);
    const isCurrent = () => mediaViewerState.open === true && mediaViewerState.openToken === openToken;
    const fallbackToRaw = () => {
        if (!isCurrent()) return;
        mediaViewerState.body.replaceChildren();
        renderMediaViewerEmbed(url, title);
        if (typeof icons === "function") icons(true);
    };
    if (typeof fetch !== "function") {
        // 没有 fetch 的环境没有渲染档可言，直接回到原文内嵌；这一步发生在 reveal 之前，
        // 不能走 isCurrent 闸门（那时窗还没标记为打开）。
        mediaViewerState.body.replaceChildren();
        renderMediaViewerEmbed(url, title);
        return article;
    }
    fetch(url, { credentials: "same-origin" })
        .then((response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return readMediaViewerText(response);
        })
        .then(({ text, truncated }) => {
            if (!isCurrent()) return;
            mediaViewerState.text = text;
            mediaViewerState.infoText = `${text.split("\n").length} 行 · ${text.length} 字`;
            if (typeof renderMarkdown === "function") {
                article.innerHTML = renderMarkdown(text);
            } else {
                article.textContent = text;
                article.classList.add("media-viewer-markdown-raw");
            }
            if (truncated) {
                const note = document.createElement("div");
                note.className = "media-viewer-note";
                note.textContent = "正文过长，只显示前段";
                article.appendChild(note);
            }
            syncMediaViewerMeta();
            if (typeof icons === "function") icons(true);
        })
        .catch(() => fallbackToRaw());
    return article;
}

function renderMediaViewerContent(outputRef, title) {
    // 与节点详情轨迹字段同形：.task-trace-field + .task-trace-output-value + .task-trace-more，
    // 这样首屏与续读都走既有的取数车道，本层不复刻行窗数学。
    mediaViewerState.body.innerHTML = `
        <div class="task-trace-field">
            <div class="task-trace-label-row">
                <span class="task-trace-label">${esc(title)}</span>
                <button type="button" class="task-trace-copy task-trace-more" data-trace-more="" hidden
                        aria-label="继续加载下一段" title="继续加载下一段"><i data-lucide="chevrons-down"></i></button>
            </div>
            <div class="code-block task-trace-code task-trace-output-value"
                 data-output-ref="${esc(outputRef)}" data-empty-text="暂无内容"></div>
        </div>
    `;
    const block = mediaViewerState.body.querySelector(".task-trace-output-value");
    if (typeof hydrateTraceOutputBlocks === "function") {
        hydrateTraceOutputBlocks(mediaViewerState.body);
        return block;
    }
    if (typeof ensureTraceOutputCodeBlockContent === "function" && block) {
        void ensureTraceOutputCodeBlockContent(block, { loadingText: "正在加载完整内容..." });
    }
    return block;
}

function openMediaViewer({ mode = "image", url = "", title = "内容预览", subtitle = "", outputRef = "", downloadName = "", highlight = null } = {}) {
    ensureMediaViewerSurface();
    const name = String(downloadName || title || "").trim();
    const suffix = mediaViewerSuffix(name);
    const hasHighlight = !!highlight && (mode === "markdown" || mode === "embed");
    const kind = hasHighlight ? "text" : resolveMediaViewerKind(mode, name);
    // 上一条关闭动画还没走完就重新打开：先撤掉延迟拆除，别把新内容一起清掉。
    if (mediaViewerState.closeTimer) {
        window.clearTimeout(mediaViewerState.closeTimer);
        mediaViewerState.closeTimer = 0;
    }
    const openToken = (mediaViewerState.openToken || 0) + 1;
    mediaViewerState.openToken = openToken;
    mediaViewerState.kind = kind;
    mediaViewerState.suffix = suffix;
    // content 模式（轨迹续读）没有文件 URL，此时不该出现「下载」。
    mediaViewerState.url = mode === "content" ? "" : String(url || "");
    mediaViewerState.name = name;
    mediaViewerState.text = "";
    mediaViewerState.imageEl = null;
    mediaViewerState.pan = null;
    mediaViewerState.body?.classList?.remove?.("is-panning");
    mediaViewerState.codeEl = null;
    mediaViewerState.sizeText = "";
    mediaViewerState.infoText = "";
    mediaViewerState.createdText = "";
    mediaViewerState.zoom = "fit";
    mediaViewerState.title.textContent = title;
    mediaViewerState.subtitle.textContent = subtitle;
    mediaViewerState.subtitle.hidden = !subtitle;
    if (mediaViewerState.badge) {
        const label = (suffix || kind || "").toUpperCase();
        mediaViewerState.badge.textContent = label;
        mediaViewerState.badge.hidden = !label;
    }
    if (mediaViewerState.icon) {
        mediaViewerState.icon.innerHTML = `<i data-lucide="${MEDIA_VIEWER_KIND_ICONS[kind] || "file-text"}"></i>`;
    }
    mediaViewerState.drawer.dataset.kind = kind;
    mediaViewerState.drawer.style?.setProperty?.("--mv-tone", `var(--mv-tone-${MEDIA_VIEWER_KIND_TONES[kind] || "text"})`);
    mediaViewerState.drawer.classList.toggle("is-content", mode === "content");
    mediaViewerState.body.replaceChildren();
    const isCode = kind === "text" || kind === "code";
    if (mediaViewerState.saveBtn) mediaViewerState.saveBtn.hidden = !mediaViewerState.url;
    if (mediaViewerState.revealBtn) mediaViewerState.revealBtn.hidden = true;
    if (mediaViewerState.copyBtn) mediaViewerState.copyBtn.hidden = !(isCode || kind === "csv" || kind === "markdown");
    if (mediaViewerState.lineBtn) {
        mediaViewerState.lineBtn.hidden = !isCode;
        mediaViewerState.lineBtn.setAttribute("aria-pressed", String(mediaViewerState.lineNumbers));
    }
    if (mediaViewerState.wrapBtn) {
        mediaViewerState.wrapBtn.hidden = !isCode;
        mediaViewerState.wrapBtn.setAttribute("aria-pressed", String(mediaViewerState.wrap));
    }
    if (mediaViewerState.zoomBar) mediaViewerState.zoomBar.hidden = kind !== "image";
    // 真实文件名/大小/创建时间由供文件路由顺带给出（info=1），到了再改写标题行。
    if (mediaViewerState.url) syncMediaViewerFileInfo(mediaViewerState.url, openToken);

    if (kind === "image") renderMediaViewerImage(url, title);
    else if (kind === "video") renderMediaViewerVideo(url, title);
    else if (kind === "audio") renderMediaViewerAudio(url, title);
    else if (kind === "file") renderMediaViewerFileCard(mediaViewerState.name || title);
    else if (kind === "embed") renderMediaViewerEmbed(url, title);
    else if (kind === "markdown") renderMediaViewerMarkdown(url, title, openToken);
    else if (kind === "csv") renderMediaViewerText(url, name || title, openToken, { kind: "csv" });
    else if (kind === "content") renderMediaViewerContent(outputRef, title);
    else renderMediaViewerText(url, name || title, openToken, { highlight, kind });

    setDrawerOpen(mediaViewerState.backdrop, mediaViewerState.drawer, true);
    mediaViewerState.open = true;
    if (typeof icons === "function") icons(true);
    return true;
}

function closeMediaViewer() {
    if (!mediaViewerState.open) return false;
    setDrawerOpen(mediaViewerState.backdrop, mediaViewerState.drawer, false);
    mediaViewerState.open = false;
    mediaViewerState.url = "";
    mediaViewerState.name = "";
    mediaViewerState.text = "";
    mediaViewerState.imageEl = null;
    mediaViewerState.pan = null;
    mediaViewerState.body?.classList?.remove?.("is-panning");
    mediaViewerState.codeEl = null;
    // 收起动画（160ms）走完再拆内容和尺寸：立刻清空会在淡出途中露出一张空白窗。
    if (mediaViewerState.closeTimer) window.clearTimeout(mediaViewerState.closeTimer);
    mediaViewerState.closeTimer = window.setTimeout(() => {
        mediaViewerState.closeTimer = 0;
        if (mediaViewerState.open) return;
        if (mediaViewerState.body) mediaViewerState.body.replaceChildren();
        if (mediaViewerState.zoomBar) mediaViewerState.zoomBar.hidden = true;
    }, 200);
    return true;
}

function isMediaViewerOpen() {
    return mediaViewerState.open;
}

function triggerMediaDownload(url, name = "") {
    if (!url) return false;
    const link = document.createElement("a");
    link.href = url;
    link.download = String(name || "");
    document.body.appendChild(link);
    link.click();
    link.remove();
    return true;
}

function openMediaAnchor({ url = "", name = "", kind = "", title = "", highlight = null } = {}) {
    if (!url || url === "#") return false;
    const mode = resolveMediaViewerMode({ kind, name });
    // name 决定模式与下载文件名（要带扩展名），title 只是给人看的标题（可以是不带扩展名的描述）。
    // 不可预览的类型也进这一层（信息卡），点文件不再直接触发下载。
    return openMediaViewer({ mode, url, title: title || name || "内容预览", downloadName: name, highlight });
}

function bindMediaViewer() {
    document.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;
        // 带修饰键的点击是"我要在别处打开"，留给浏览器默认行为。
        if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const anchor = event.target.closest("a[data-media-open]");
        if (!anchor) return;
        event.preventDefault();
        openMediaAnchor({
            url: String(anchor.getAttribute("href") || "").trim(),
            name: String(anchor.dataset?.mediaName || ""),
            kind: String(anchor.dataset?.mediaOpen || ""),
            title: String(anchor.dataset?.mediaTitle || ""),
        });
    });
}
