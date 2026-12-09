"use strict";

// 程序内媒体查看器。界面里的图片/附件锚点过去写成 target="_blank"，那在 WebView2 里是一次
// 新窗请求，而 pywebview 把新窗请求交给系统浏览器——桌面窗口里点图片跳出去就是这样发生的。
// 现在所有 app 供的文件都在本层开窗：图片、音频、视频、pdf/文本、markdown 各有显示档，
// 其余类型开信息卡；窗口底部固定「打开所在文件夹 / 下载 / 关闭」三键，点文件本身不再
// 直接触发下载。真外链不带这些标记，仍然交系统浏览器。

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
// 文件信息（真实文件名/大小/创建时间）与「打开所在文件夹」只对这些同源供文件路由成立：
// 查询参数带着 token 或会话路径，服务端能用与取字节完全相同的边界解析回本地路径。
// 其它 URL（外链、静态资源）没有本地路径可查，窗口只留下载。
const MEDIA_VIEWER_FILE_ACTION_PATHS = new Set([
    "/api/ceo/media/original",
    "/api/ceo/uploads/file",
    "/api/ceo/external-upload-file",
    "/api/content/file",
]);

const mediaViewerState = {
    backdrop: null,
    drawer: null,
    title: null,
    subtitle: null,
    body: null,
    saveBtn: null,
    revealBtn: null,
    url: "",
    name: "",
    open: false,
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

function resetMediaViewerSize() {
    const drawer = mediaViewerState.drawer;
    if (typeof drawer?.style?.removeProperty !== "function") return;
    drawer.style.removeProperty("width");
    drawer.style.removeProperty("height");
}

// 图片/视频窗口跟着内容走：按自然尺寸和视口上限算出实际显示尺寸，再把抽屉收到
// 「媒体 + 头部 + 底部按钮条 + 内边距」。开窗前就要量好——打开后再改尺寸会先亮出默认大窗。
function mediaViewerNaturalSize(media) {
    return {
        width: Number(media?.naturalWidth || media?.videoWidth) || 0,
        height: Number(media?.naturalHeight || media?.videoHeight) || 0,
    };
}

function syncMediaViewerImageSize() {
    const drawer = mediaViewerState.drawer;
    const img = mediaViewerState.body?.querySelector?.(".media-viewer-image, .media-viewer-video");
    if (!drawer?.style || !img) {
        resetMediaViewerSize();
        return;
    }
    const { width: naturalWidth, height: naturalHeight } = mediaViewerNaturalSize(img);
    if (!(naturalWidth > 0) || !(naturalHeight > 0)) return;
    const headerEl = drawer.querySelector(".detail-modal-header");
    const footerEl = drawer.querySelector(".media-viewer-footer");
    const bodyEl = drawer.querySelector(".detail-modal-body");
    const bodyStyle = bodyEl && typeof getComputedStyle === "function" ? getComputedStyle(bodyEl) : null;
    const padX = bodyStyle ? (parseFloat(bodyStyle.paddingLeft) || 0) + (parseFloat(bodyStyle.paddingRight) || 0) : 0;
    const padY = bodyStyle ? (parseFloat(bodyStyle.paddingTop) || 0) + (parseFloat(bodyStyle.paddingBottom) || 0) : 0;
    const maxWidth = Math.min(1770, window.innerWidth - 32);
    const maxHeight = Math.min(window.innerHeight * 0.86, window.innerHeight - 48);
    const availWidth = Math.max(160, maxWidth - padX);
    // 头部标题会随窗宽折行：先在临时窗宽上量一次头部/底部，再按算出的最终窗宽复量。
    const measure = (width) => {
        drawer.style.width = `${Math.round(width)}px`;
        const headerHeight = headerEl ? headerEl.getBoundingClientRect().height : 0;
        const footerHeight = footerEl ? footerEl.getBoundingClientRect().height : 0;
        const availHeight = Math.max(120, maxHeight - headerHeight - footerHeight - padY - 2);
        const scale = Math.min(1, availWidth / naturalWidth, availHeight / naturalHeight);
        return { headerHeight, footerHeight, scale };
    };
    const provisionalWidth = Math.min(maxWidth, Math.max(300, naturalWidth + padX + 2));
    let pass = measure(provisionalWidth);
    let displayWidth = Math.round(naturalWidth * pass.scale);
    let displayHeight = Math.round(naturalHeight * pass.scale);
    let width = Math.min(maxWidth, Math.max(300, displayWidth + padX + 2));
    if (Math.abs(width - provisionalWidth) > 1) {
        pass = measure(width);
        displayWidth = Math.round(naturalWidth * pass.scale);
        displayHeight = Math.round(naturalHeight * pass.scale);
        width = Math.min(maxWidth, Math.max(300, displayWidth + padX + 2));
    }
    // 图片自己也按算出的尺寸封顶：只收窗框的话，图片会撑满内容宽再把底部按钮顶出去。
    img.style.maxWidth = `${displayWidth}px`;
    img.style.maxHeight = `${displayHeight}px`;
    drawer.style.width = `${Math.round(width)}px`;
    drawer.style.height = `${Math.round(Math.min(maxHeight, Math.max(220, displayHeight + pass.headerHeight + pass.footerHeight + padY + 2)))}px`;
}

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
        <div class="detail-modal-header">
            <div>
                <h2 id="media-viewer-title">内容预览</h2>
                <p id="media-viewer-subtitle" class="subtitle" hidden></p>
            </div>
        </div>
        <div class="detail-modal-body">
            <div id="media-viewer-body" class="media-viewer-body"></div>
        </div>
        <div class="media-viewer-footer">
            <button id="media-viewer-reveal-btn" class="toolbar-btn ghost" type="button" hidden>打开所在文件夹</button>
            <button id="media-viewer-save-btn" class="toolbar-btn ghost" type="button" hidden>下载</button>
            <button id="media-viewer-close-btn" class="toolbar-btn ghost" type="button" data-modal-close>关闭</button>
        </div>
    `;

    document.body.appendChild(backdrop);
    document.body.appendChild(drawer);
    mediaViewerState.backdrop = backdrop;
    mediaViewerState.drawer = drawer;
    mediaViewerState.title = drawer.querySelector("#media-viewer-title");
    mediaViewerState.subtitle = drawer.querySelector("#media-viewer-subtitle");
    mediaViewerState.body = drawer.querySelector("#media-viewer-body");
    mediaViewerState.saveBtn = drawer.querySelector("#media-viewer-save-btn");
    mediaViewerState.revealBtn = drawer.querySelector("#media-viewer-reveal-btn");

    drawer.querySelector("#media-viewer-close-btn")?.addEventListener("click", () => closeMediaViewer());
    mediaViewerState.saveBtn?.addEventListener("click", () => {
        triggerMediaDownload(mediaViewerState.url, mediaViewerState.name);
    });
    mediaViewerState.revealBtn?.addEventListener("click", () => revealMediaViewerInFolder());
    backdrop.addEventListener("click", (event) => {
        if (event.target === backdrop) closeMediaViewer();
    });
    // 视口变化后重新量：图片窗口跟着剩余空间收缩，不留下超出屏幕的旧尺寸。
    window.addEventListener("resize", () => {
        if (mediaViewerState.open) syncMediaViewerImageSize();
    });
    // 续读沿用轨迹字段那条车道：正文按服务端一屏取，不整份搬进页面。
    drawer.addEventListener("click", (event) => {
        const more = event.target instanceof Element ? event.target.closest(".task-trace-more") : null;
        if (more && typeof loadMoreTraceOutputBlock === "function") {
            void loadMoreTraceOutputBlock(more);
        }
    });
}

function renderMediaViewerImage(url, title, { onReady = null } = {}) {
    const img = document.createElement("img");
    img.className = "media-viewer-image";
    img.src = url;
    img.alt = title;
    img.addEventListener("load", () => {
        if (typeof onReady === "function") onReady();
    });
    img.addEventListener("error", () => {
        mediaViewerState.body.innerHTML = '<div class="empty-state">这个文件已经读不到了。</div>';
        if (typeof onReady === "function") onReady();
    });
    mediaViewerState.body.appendChild(img);
    return img;
}

function renderMediaViewerEmbed(url, title) {
    const frame = document.createElement("iframe");
    frame.className = "media-viewer-frame";
    frame.src = url;
    frame.title = title;
    mediaViewerState.body.appendChild(frame);
}

function renderMediaViewerAudio(url, title) {
    const audio = document.createElement("audio");
    audio.className = "media-viewer-audio";
    audio.controls = true;
    audio.preload = "metadata";
    audio.src = url;
    if (title) audio.title = title;
    mediaViewerState.body.appendChild(audio);
}

function renderMediaViewerVideo(url, title, { onReady = null } = {}) {
    const video = document.createElement("video");
    video.className = "media-viewer-video";
    video.controls = true;
    video.preload = "metadata";
    video.src = url;
    if (title) video.title = title;
    if (typeof onReady === "function") {
        // 等元数据到了再开窗：宽高已知才能和图片一样按内容收窗；
        // 编码不受支持时 error 同样放行，至少播放器带着错误提示露出来。
        video.addEventListener("loadedmetadata", () => onReady());
        video.addEventListener("error", () => onReady());
    }
    mediaViewerState.body.appendChild(video);
    return video;
}

// 不可预览的类型不再点开即下载：开一张文件信息卡，动作全部收到窗口底部
// （打开所在文件夹 / 下载）。卡面只留类型字样，文件名与时间在标题行。
function renderMediaViewerFileCard(name) {
    const card = document.createElement("div");
    card.className = "media-viewer-file-card";
    const ext = mediaViewerSuffix(name).toUpperCase();
    card.innerHTML =
        `<svg class="media-viewer-file-icon" viewBox="0 0 24 24" aria-hidden="true">` +
        `<path d="M6 2.5h8l4 4v15H6z" fill="none" stroke="currentColor" stroke-width="1.3"/>` +
        `<path d="M14 2.5V7h4" fill="none" stroke="currentColor" stroke-width="1.3"/></svg>` +
        (ext ? `<span class="media-viewer-file-ext">${esc(ext)}</span>` : "");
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

function applyMediaViewerFileInfo(info, openToken) {
    if (!info || mediaViewerState.openToken !== openToken) return;
    const name = String(info.name || "").trim();
    const bits = [];
    const created = formatMediaViewerStamp(info.created_at);
    if (created) bits.push(`创建于 ${created}`);
    const size = typeof formatFileSize === "function" ? formatFileSize(info.size) : "";
    if (size) bits.push(size);
    if (name) {
        mediaViewerState.title.textContent = name;
        // 下载键跟着真实文件名走（图片的 href 是缩略图，名字不能拿锚点标签）。
        mediaViewerState.name = name;
    }
    if (bits.length) {
        mediaViewerState.subtitle.textContent = bits.join(" · ");
        mediaViewerState.subtitle.hidden = false;
    }
    if (mediaViewerState.revealBtn) mediaViewerState.revealBtn.hidden = !(info.reveal && name);
    // 图片窗按头部/底部实测高度算过尺寸，标题行多出副标题后要复量一次，
    // 否则图片或底部按钮会被挤出窗框。
    if (mediaViewerState.open) syncMediaViewerImageSize();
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
        resetMediaViewerSize();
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
            return response.text();
        })
        .then((text) => {
            if (!isCurrent()) return;
            if (typeof renderMarkdown === "function") {
                article.innerHTML = renderMarkdown(text);
            } else {
                article.textContent = text;
                article.classList.add("media-viewer-markdown-raw");
            }
            if (typeof icons === "function") icons(true);
        })
        .catch(() => fallbackToRaw());
    return article;
}

function renderHighlightedTextHtml(text, highlight = null) {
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
    return `<pre class="media-viewer-text-pre">${lines.map((line, index) => {
        const lineNo = index + 1;
        const inLineRange = hasLineRange && lineNo >= startLine && lineNo <= endLine;
        const inCharRange = hasCharRange && !hasLineRange && lineNo === charLine;
        let body = esc(line);
        if (inCharRange) {
            const chars = Array.from(line);
            const from = Math.max(0, rawStartChar ? rawStartChar - 1 : 0);
            const to = Math.min(chars.length, rawEndChar || chars.length);
            body = `${esc(chars.slice(0, from).join(""))}<mark>${esc(chars.slice(from, to).join(""))}</mark>${esc(chars.slice(to).join(""))}`;
        }
        const highlighted = inLineRange || inCharRange;
        return `<span class="media-viewer-text-line${highlighted ? " is-highlight" : ""}" data-line="${lineNo}">${body || " "}</span>`;
    }).join("\n")}</pre>`;
}

function scrollMediaViewerHighlightIntoView(container) {
    if (!container) return;
    const first = container.querySelector?.(".media-viewer-text-line.is-highlight");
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

// 有读取范围时走源码文本档：iframe 无法只高亮某几行，先把文本取回来按行渲染。
function renderMediaViewerHighlightedText(url, title, openToken = 0, highlight = null) {
    const article = document.createElement("article");
    article.className = "media-viewer-text";
    article.textContent = "正在加载…";
    mediaViewerState.body.appendChild(article);
    const isCurrent = () => mediaViewerState.open === true && mediaViewerState.openToken === openToken;
    const fallbackToRaw = () => {
        if (!isCurrent()) return;
        mediaViewerState.body.replaceChildren();
        renderMediaViewerEmbed(url, title);
        resetMediaViewerSize();
        if (typeof icons === "function") icons(true);
    };
    if (typeof fetch !== "function") {
        fallbackToRaw();
        return article;
    }
    fetch(url, { credentials: "same-origin" })
        .then((response) => {
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            return response.text();
        })
        .then((text) => {
            if (!isCurrent()) return;
            article.innerHTML = renderHighlightedTextHtml(text, highlight);
            scrollMediaViewerHighlightIntoView(article);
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
    const hasHighlight = !!highlight && (mode === "markdown" || mode === "embed");
    // Markdown 档按阅读栏宽收窗（CSS .is-markdown），音频/信息卡按内容收窗（.is-compact），
    // 不让固定大窗在内容两侧留白；正文档（.is-content）保持固定窗，正文盒撑满窗口正文区、
    // 自己滚动，不套详情页那条 260px 封顶；图片档仍由 syncMediaViewerImageSize 逐像素定宽。
    // 这里只负责摘掉旧档位的标记。
    mediaViewerState.drawer.classList.toggle("is-markdown", mode === "markdown" && !hasHighlight);
    mediaViewerState.drawer.classList.toggle("is-compact", mode === "audio" || mode === "file");
    mediaViewerState.drawer.classList.toggle("is-content", mode === "content" || hasHighlight);
    // 上一条关闭动画还没走完就重新打开：先撤掉延迟拆除，别把新内容一起清掉。
    if (mediaViewerState.closeTimer) {
        window.clearTimeout(mediaViewerState.closeTimer);
        mediaViewerState.closeTimer = 0;
    }
    const openToken = (mediaViewerState.openToken || 0) + 1;
    mediaViewerState.openToken = openToken;
    mediaViewerState.title.textContent = title;
    mediaViewerState.subtitle.textContent = subtitle;
    if (mediaViewerState.subtitle) mediaViewerState.subtitle.hidden = !subtitle;
    mediaViewerState.body.replaceChildren();
    // content 模式（轨迹续读）没有文件 URL，此时不该出现「下载」。
    mediaViewerState.url = mode === "content" ? "" : String(url || "");
    mediaViewerState.name = String(downloadName || title || "").trim();
    if (mediaViewerState.saveBtn) mediaViewerState.saveBtn.hidden = !mediaViewerState.url;
    if (mediaViewerState.revealBtn) mediaViewerState.revealBtn.hidden = true;
    // 真实文件名/大小/创建时间由供文件路由顺带给出（info=1），到了再改写标题行。
    if (mediaViewerState.url) syncMediaViewerFileInfo(mediaViewerState.url, openToken);
    let revealed = false;
    const reveal = () => {
        if (revealed) return;
        revealed = true;
        // 期间又开了别的图/正文：这一枪作废，别把旧内容顶上来。
        if (mediaViewerState.openToken !== openToken) return;
        syncMediaViewerImageSize();
        setDrawerOpen(mediaViewerState.backdrop, mediaViewerState.drawer, true);
        mediaViewerState.open = true;
        if (typeof icons === "function") icons(true);
    };
    if (mode === "image") {
        // 先等图片解码、把窗框量到最终尺寸再开：否则首帧会先亮出一个默认大小的空白窗
        // （图片走缓存时该帧几乎看不到，所以只有刷新后的第一张图会闪）。
        const img = renderMediaViewerImage(url, title, { onReady: reveal });
        if (img.complete && img.naturalWidth) reveal();
        return true;
    }
    if (mode === "video") {
        // 视频同理等元数据（宽高）到位再开，窗框直接按视频尺寸收。
        const video = renderMediaViewerVideo(url, title, { onReady: reveal });
        if (Number(video.videoWidth) > 0) reveal();
        return true;
    }
    if (hasHighlight) renderMediaViewerHighlightedText(url, title, openToken, highlight);
    else if (mode === "embed") renderMediaViewerEmbed(url, title);
    else if (mode === "audio") renderMediaViewerAudio(url, title);
    else if (mode === "file") renderMediaViewerFileCard(mediaViewerState.name || title);
    else if (mode === "markdown") renderMediaViewerMarkdown(url, title, openToken);
    else if (mode === "content") renderMediaViewerContent(outputRef, title);
    resetMediaViewerSize();
    reveal();
    return true;
}

function closeMediaViewer() {
    if (!mediaViewerState.open) return false;
    setDrawerOpen(mediaViewerState.backdrop, mediaViewerState.drawer, false);
    mediaViewerState.open = false;
    mediaViewerState.url = "";
    mediaViewerState.name = "";
    // 收起动画（160ms）走完再拆内容和尺寸：立刻清空会在淡出途中露出一张空白窗。
    if (mediaViewerState.closeTimer) window.clearTimeout(mediaViewerState.closeTimer);
    mediaViewerState.closeTimer = window.setTimeout(() => {
        mediaViewerState.closeTimer = 0;
        if (mediaViewerState.open) return;
        resetMediaViewerSize();
        if (mediaViewerState.body) mediaViewerState.body.replaceChildren();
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
