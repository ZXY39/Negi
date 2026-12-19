"use strict";

// CEO 会话流的滚动/窗口层：向上分页、贴底跟随、锚点快照、重建前后的视图状态还原。
// 依赖 app.js 的 S/U 与渲染入口；本文件必须在 org_graph_app.js 之前加载。

const CEO_FEED_WINDOW_SIZE = 80;
const CEO_FEED_ANCHOR_EXPANSION_PAGES = 3;
const CEO_FEED_SCROLL_DOWN_KEYS = new Set(["PageDown", "End", "ArrowDown", "Down"]);

let ceoFeedUserScrollIntentAt = 0;
let ceoFeedUserScrollIntentTop = -1;
let ceoFeedUserScrollIntentDirection = 0;
let ceoFeedProgrammaticScrollUntil = 0;
let ceoFeedScrollEventSequence = 0;
let ceoFeedUserScrollIntentSequence = 0;
let ceoFeedLastProgrammaticScrollSequence = 0;
let ceoFeedLastMutationAt = 0;
let ceoFeedBatchDepth = 0;

// 还原目标（视口位置）的单一真值：bottom = 跟随最新，anchor = 钉在某个元素内的偏移。
// 只在目标**当前可达**时写入；可达前一律挂起等高度回涨——写一个被夹小的值不只是当场
// 跳位，还会被下一次 capture 当成新基准，把错误固化下来（"重置置顶"就是这么留下的）。
let ceoFeedViewportTarget = null;
let ceoFeedViewportHoldSeq = 0;
// 用户可见位置：只由「手势」与「程序落位」更新。没有手势、却比它小一截的读数
// 一律当作环境改写（重建塌陷、浏览器夹取、别处误写），不采信成新基准。
let ceoFeedStableTop = 0;
let ceoFeedStableAnchor = null;
let ceoFeedStableSessionId = "";
// 确认位置那一帧的 feed 高度：高度骤降说明发生了塌陷，此时的 scroll 事件多半是
// 浏览器夹取派发的，不能当成用户滚动去更新确认位置。
let ceoFeedStableHeight = 0;
let ceoFeedMutationDepth = 0;
// 程序上一次写进 scrollTop 的「落定值」（写完后读回，已含浏览器夹取），以及写入时
// 渲染的是哪个会话。用户拖条/触摸把读数改走时，用这个基线判断「这一下是谁滚的」。
let ceoFeedLastProgrammaticTop = -1;
let ceoFeedLastProgrammaticHeight = 0;
let ceoFeedLastProgrammaticSessionId = "";
// mutator 期间主线程被占，操作员不可能滚动：这一段里读数变小只能是内容塌陷被浏览器夹取。
// 塌陷标记因此在每个 mutation 边界按读数补记一次，不再依赖谁恰好在塌陷那一刻读了 scrollHeight。
function noteCeoFeedMutationTopDrop(preTop = -1, feed = U?.ceoFeed) {
    if (preTop < 0 || !feed) return;
    if (Math.max(0, Number(feed.scrollTop || 0)) < preTop - 2) {
        ceoFeedCollapsedSinceProgrammatic = true;
    }
}

// 自上次程序落位以来内容是否塌陷过。塌陷会把读数夹小，内容回涨后「上次落定值」重新
// 生效，那一下读数偏离不是用户上翻——没有这道标记，回涨后的第一格读数必被判成用户离开。
let ceoFeedCollapsedSinceProgrammatic = false;

function loadOlderCeoFeedMessages({ upToKey = "", maxPages = 1 } = {}) {
    const source = S.ceoFeedWindowSource;
    if (!source || !U || !U.ceoFeed) return false;
    if (String(S.ceoFeedRenderSessionId || "") !== String(source.sessionId || "")) return false;
    let loaded = false;
    for (let page = 0; page < Math.max(1, maxPages); page += 1) {
        if (source.start <= 0) break;
        const newStart = Math.max(0, source.start - CEO_FEED_WINDOW_SIZE);
        const host = document.createElement("div");
        S.ceoFeedAppendTarget = host;
        try {
            renderCeoSnapshotMessageRange(source.messages, source.keys, newStart, source.start, source.sessionId);
        } finally {
            S.ceoFeedAppendTarget = null;
        }
        const beforeHeight = U.ceoFeed.scrollHeight || 0;
        const anchorChild = U.ceoFeed.firstChild;
        while (host.firstChild) U.ceoFeed.insertBefore(host.firstChild, anchorChild);
        // 新补的一页与既有顶部可能同属一段静默：分组要跨插入点重算，而且必须在量
        // grew 之前——被隐藏成员的高度变化不进入补偿量，视口就会漂。
        if (typeof syncCeoSilentTurnGroups === "function") syncCeoSilentTurnGroups();
        const grew = (U.ceoFeed.scrollHeight || 0) - beforeHeight;
        if (grew > 0) {
            markCeoFeedProgrammaticScroll();
            writeCeoFeedScrollTop(U.ceoFeed, Math.max(0, (Number(U.ceoFeed.scrollTop || 0) + grew)));
        }
        // 有挂起的还原目标时以目标为准：补页那一刻的 scrollTop 可能还是被夹小的中间态，
        // 像素补偿会把这个错误位置固化下来。只认带锚点的目标——纯像素目标会把上面刚做的
        // `top + grew` 补偿原样抹掉，视口直接掉回补进来的那一页。
        if (ceoFeedViewportTarget && ceoFeedViewportTarget.kind === "anchor" && ceoFeedViewportTarget.anchor) {
            applyCeoFeedViewportTarget(ceoFeedViewportTarget);
        }
        source.start = newStart;
        S.ceoFeedRenderedMessageKeys = source.keys.slice(newStart);
        observeCeoFeedChildren();
        updateCeoScrollToLatestButton();
        loaded = true;
        if (!upToKey) break;
        if (ceoFeedAnchorRendered(upToKey)) break;
    }
    return loaded;
}

function ceoFeedAppendHost() {
    // 窗口分页补渲染时，渲染器写进临时容器而不是 feed 尾部；平时行为不变。
    return S.ceoFeedAppendTarget || U.ceoFeed;
}

function ceoFeedAnchorRendered(key = "") {
    const needle = String(key || "").trim();
    if (!needle || !U || !U.ceoFeed) return false;
    const children = Array.from(U.ceoFeed.children || []);
    return children.some((child) => ceoFeedElementDataKey(child) === needle);
}

function ceoFeedNearBottom(threshold = 64) {
    if (!U.ceoFeed) return true;
    return U.ceoFeed.scrollHeight - U.ceoFeed.scrollTop - U.ceoFeed.clientHeight <= threshold;
}

// 一个节点是否真的能被滚轮纵向滚动消费。只看 scrollHeight > clientHeight 不够：
// overflow:hidden / visible 的容器内容超出时 scrollHeight 也会变大，但滚轮滚不动它，
// 把这种节点当成「内层可滚」会把整个手势吞掉（用户以为在滚会话面，其实什么都没动）。
// 计算样式拿不到时退回旧判据，保持无 CSSOM 环境（vm 桩、旧浏览器）的行为。
function ceoNodeConsumesVerticalScroll(node) {
    if (!node) return false;
    const scrollHeight = Number(node.scrollHeight || 0);
    const clientHeight = Number(node.clientHeight || 0);
    if (!(scrollHeight > clientHeight)) return false;
    if (typeof getComputedStyle === "function") {
        try {
            const overflowY = String(getComputedStyle(node)?.overflowY || "").trim().toLowerCase();
            if (overflowY && overflowY !== "auto" && overflowY !== "scroll" && overflowY !== "overlay") {
                return false;
            }
        } catch (error) {
            void error;
        }
    }
    return true;
}

function ceoFeedGestureReachesFeed(event, scrollingUp) {
    let node = event?.target;
    while (node && node !== U.ceoFeed) {
        if (ceoNodeConsumesVerticalScroll(node)) {
            const scrollHeight = Number(node.scrollHeight || 0);
            const clientHeight = Number(node.clientHeight || 0);
            const top = Number(node.scrollTop || 0);
            const canConsume = scrollingUp ? top > 0 : top + clientHeight < scrollHeight - 1;
            if (canConsume) return false;
        }
        node = node.parentElement;
    }
    return true;
}

function nextCeoFeedScrollEventSequence() {
    ceoFeedScrollEventSequence += 1;
    return ceoFeedScrollEventSequence;
}

function markCeoFeedProgrammaticScroll() {
    ceoFeedLastProgrammaticScrollSequence = nextCeoFeedScrollEventSequence();
    ceoFeedProgrammaticScrollUntil = Date.now() + 1000;
}

function ceoFeedMaxScrollTop(feed = U?.ceoFeed) {
    return Math.max(0, Number(feed?.scrollHeight || 0) - Number(feed?.clientHeight || 0));
}

// 程序滚动只走这里：写完读回落定值（浏览器会把越界写入夹到 maxTop），供手势判定
// 分辨「读数变化是程序钉的底，还是用户拖出来的」。记会话 id 防切会话后拿旧基线误判；
// 记下当时的内容高度，之后高度变矮导致的读数变小是浏览器夹取，不是用户在拖。
function writeCeoFeedScrollTop(feed, value) {
    if (!feed) return;
    feed.scrollTop = value;
    ceoFeedLastProgrammaticTop = Math.max(0, Number(feed.scrollTop || 0));
    ceoFeedLastProgrammaticHeight = Number(feed.scrollHeight || 0);
    ceoFeedLastProgrammaticSessionId = String(S.ceoFeedRenderSessionId || "");
    ceoFeedCollapsedSinceProgrammatic = false;
}

// 内容高度的采样点：任何读 scrollHeight 的入口都要先过一遍，否则「塌陷过又回涨」这件事
// 只在恰好被读到的那一帧才看得见。
function noteCeoFeedHeightSample(feed = U?.ceoFeed) {
    if (!feed || ceoFeedLastProgrammaticTop < 0) return;
    if (Number(feed.scrollHeight || 0) < ceoFeedLastProgrammaticHeight - 1) {
        ceoFeedCollapsedSinceProgrammatic = true;
    }
}

// 读数跑到程序上次落定值上方，就是用户在往回看。这条判据不看手势窗口：触摸滑动只有
// touchstart、原生滚动条拖拽连 pointerdown 都没有，而流式期间每一帧都在续期程序滚动窗口。
// 也不设「底部多少像素内不算离开」的阈值：阈值内的那一小段会被下一帧钉底抹掉，用户永远
// 攒不到阈值之外——触摸屏在底部附近翻不上去就是这么来的。
// 唯一的豁免是内容塌陷：变矮会把读数夹小，那是浏览器夹取，不是用户离开底部；塌陷之后
// 内容回涨时读数仍停在夹取值上，必须靠 ceoFeedCollapsedSinceProgrammatic 一并豁免。
function ceoFeedUserMovedFromProgrammaticTop(feed = U?.ceoFeed) {
    if (!feed || ceoFeedLastProgrammaticTop < 0) return false;
    if (String(S.ceoFeedRenderSessionId || "") !== ceoFeedLastProgrammaticSessionId) return false;
    noteCeoFeedHeightSample(feed);
    if (ceoFeedCollapsedSinceProgrammatic) return false;
    const top = Math.max(0, Number(feed.scrollTop || 0));
    // 2px 内是子像素与夹取的正常误差。
    return top < ceoFeedLastProgrammaticTop - 2;
}

function noteCeoFeedStablePosition(target = null) {
    const feed = U?.ceoFeed;
    if (!feed) return;
    noteCeoFeedHeightSample(feed);
    const next = Math.max(0, Number(feed.scrollTop || 0));
    const height = Number(feed.scrollHeight || 0);
    // 高度骤降、位置同时变小：这是浏览器夹取派发的 scroll，不是用户滚出来的。
    // 采信它会把「确认位置」污染成塌陷后的值，之后连兜底都救不回来。
    const collapsed = ceoFeedStableHeight > 0 && (ceoFeedStableHeight - height) > 24;
    if (collapsed && ceoFeedStableTop - next > 48) return;
    ceoFeedStableSessionId = String(S.ceoFeedRenderSessionId || "");
    ceoFeedStableTop = next;
    ceoFeedStableAnchor = target && target.kind === "anchor" ? (target.anchor || null) : null;
    ceoFeedStableHeight = height;
}

// 整页清空（切会话、重连、收尾回退的全量重建）之后，旧内容的确认位置与高度都失效：
// 不重置的话，下一次 capture 会拿一个属于旧内容的位置去救，目标不可达、位置卡住。
function resetCeoFeedStablePosition() {
    ceoFeedStableTop = 0;
    ceoFeedStableAnchor = null;
    ceoFeedStableSessionId = "";
    ceoFeedStableHeight = 0;
}

// 会话面关了浏览器滚动锚定（overflow-anchor: none），位置只由程序与用户改写。代价是
// 任何绕过 capture/restore 的异步撑高（图片落地、输出块水合、工具轨开合）都不再有浏览器
// 兜底，必须自己按「变化前记下的锚点」把视口放回去；贴底时则重新钉底。
let ceoFeedLayoutObserver = null;
const CEO_FEED_OBSERVED_CHILDREN = new WeakSet();
let ceoFeedStableAnchorTimer = 0;

function observeCeoFeedChildren() {
    const feed = U?.ceoFeed;
    if (!feed || typeof ResizeObserver !== "function") return;
    if (!ceoFeedLayoutObserver) {
        ceoFeedLayoutObserver = new ResizeObserver(() => reanchorCeoFeedAfterLayout());
    }
    Array.from(feed.children || []).forEach((child) => {
        if (!(child instanceof Element) || CEO_FEED_OBSERVED_CHILDREN.has(child)) return;
        CEO_FEED_OBSERVED_CHILDREN.add(child);
        ceoFeedLayoutObserver.observe(child);
    });
}

function reanchorCeoFeedAfterLayout() {
    const feed = U?.ceoFeed;
    if (!feed) return;
    // 用户正在滚：程序不跟用户抢位置。
    if (Date.now() - ceoFeedUserScrollIntentAt < 1500) return;
    // 挂起的还原目标自己逐帧落位，别叠一层。
    if (ceoFeedViewportTarget) return;
    if (S.ceoFeedFollowLatest !== false) {
        markCeoFeedProgrammaticScroll();
        writeCeoFeedScrollTop(feed, feed.scrollHeight);
        noteCeoFeedStablePosition(null);
        updateCeoScrollToLatestButton();
        return;
    }
    const anchor = ceoFeedStableAnchor;
    if (!anchor) return;
    applyCeoFeedViewportTarget({ kind: "anchor", anchor, prevTop: ceoFeedStableTop });
}

// 读历史时的锚点按滚动停稳后补记一次：逐个量 rect 太贵，不能挂在每一格 scroll 事件上。
// 塌陷期间不记——那一帧量到的是被夹取后的位置，写下去就成了新基准。
function scheduleCeoFeedStableAnchorRefresh() {
    if (S.ceoFeedFollowLatest !== false) return;
    if (ceoFeedStableAnchorTimer) clearTimeout(ceoFeedStableAnchorTimer);
    ceoFeedStableAnchorTimer = setTimeout(() => {
        ceoFeedStableAnchorTimer = 0;
        const feed = U?.ceoFeed;
        if (!feed || S.ceoFeedFollowLatest !== false || ceoFeedViewportTarget) return;
        const top = Math.max(0, Number(feed.scrollTop || 0));
        const height = Number(feed.scrollHeight || 0);
        if (ceoFeedStableHeight > 0 && (ceoFeedStableHeight - height) > 24) return;
        ceoFeedStableAnchor = ceoFeedNearScrollTop(feed, top);
        if (!ceoFeedStableAnchor) return;
        ceoFeedStableSessionId = String(S.ceoFeedRenderSessionId || "");
        ceoFeedStableTop = top;
        ceoFeedStableHeight = height;
    }, 200);
}

function ceoFeedViewportTargetFromSnapshot(snapshot = null) {
    if (!snapshot) return null;
    if (snapshot.atBottom) return { kind: "bottom" };
    return {
        kind: "anchor",
        anchor: snapshot.anchor || null,
        prevTop: Number(snapshot.prevTop || 0),
        height: Number(snapshot.scrollHeight || 0),
    };
}

// 落位：目标可达才写。不可达（重建中途内容塌陷、异步输出块还没 hydrate）时返回 false，
// 由 holdCeoFeedViewportTarget 挂起等待——旧实现的 clamp(wanted, maxTop) 在 maxTop≈0 时
// 就是「跳回顶部」那一下。
function applyCeoFeedViewportTarget(target = null) {
    if (!target) return true;
    const feed = U?.ceoFeed;
    if (!feed) return true;
    if (target.kind === "bottom") {
        // 跟随位已经脱离（用户上翻过）就不再钉底，免得把刚离开的用户拽回去。
        if (S.ceoFeedFollowLatest === false) return true;
        // 用户刚把位置拖走：这一帧不是跟随帧。直接把跟随位摘掉——若先写底再等
        // scroll 事件去改判，流式每帧续期的程序滚动窗口会把事件吞掉，位置又被钉回，
        // 表现就是拖一下弹回、再拖再弹回。
        if (ceoFeedUserMovedFromProgrammaticTop(feed)) {
            setCeoFeedFollowLatest(false);
            stopCeoFeedViewportHold();
            return true;
        }
        markCeoFeedProgrammaticScroll();
        writeCeoFeedScrollTop(feed, feed.scrollHeight);
        noteCeoFeedStablePosition(null);
        updateCeoScrollToLatestButton();
        return true;
    }
    const anchored = ceoFeedAnchoredScrollTop(feed, target.anchor);
    const wanted = Math.max(0, Number.isFinite(anchored) ? anchored : Number(target.prevTop || 0));
    if (wanted > ceoFeedMaxScrollTop(feed) + 1) {
        ceoFeedTraceNote("unreachable", {
            wanted,
            maxTop: ceoFeedMaxScrollTop(feed),
            over: wanted - ceoFeedMaxScrollTop(feed),
            hasAnchor: !!target.anchor,
            anchored: Number.isFinite(anchored) ? anchored : null,
            prevTop: Number(target.prevTop || 0),
        });
        return false;
    }
    markCeoFeedProgrammaticScroll();
    writeCeoFeedScrollTop(feed, wanted);
    noteCeoFeedStablePosition(target);
    updateCeoScrollToLatestButton();
    return true;
}

const CEO_FEED_VIEWPORT_HOLD_MAX_FRAMES = 60;
const CEO_FEED_VIEWPORT_HOLD_STABLE_FRAMES = 3;
// 目标够不着、内容却已经停稳：再等也等不来，夹到可达最远落位。
const CEO_FEED_VIEWPORT_HOLD_UNREACHABLE_STABLE_FRAMES = 6;
// 内容「基本回来了」的判据：比捕获时矮不超过这个量，才允许把够不着的目标夹到可达最远。
// 真塌陷（整页清空、输出块没水合）丢的是几千像素，夹取值不能落成新基准。
const CEO_FEED_HOLD_CLAMP_MAX_LOSS = 240;
const CEO_FEED_HOLD_CLAMP_MAX_LOSS_RATIO = 0.02;
// 回合轨道占位的上限：hydrate 一般一两帧就回来，给到 1 秒足够兜住慢网络；
// 超时或内容连续几帧不再长高就撤占位，免得分页/内容合法变矮时页面留一块空白。
const CEO_TOOL_FLOW_HEIGHT_HOLD_MAX_FRAMES = 60;
const CEO_TOOL_FLOW_HEIGHT_HOLD_STABLE_FRAMES = 6;

// 回合轨道 wipe 的占位。resetCeoToolFlow 会 listEl.replaceChildren() 再整段重画，
// 展开的工具块有几干像素高：清空那一刻浏览器立刻把外层 scrollTop 夹到新的 maxTop
// （实测 3000 掉到 796）。占位把容器撑到 wipe 之前的高度，等 hydrate 把内容长回来、
// 高度追平再撤——这样夹取根本没发生，外层也不需要靠事后还原去救。
function holdCeoToolFlowHeight(turn = null) {
    const list = turn?.listEl;
    if (!list) return;
    // 已经在占位里就沿用它：这时 offsetHeight 量到的是自己撑出来的高度，
    // 拿它当新目标会把历史最大高度锁死，内容合法变矮后释放那一下跳得更狠。
    if (Number(turn.liveFlowHeightHold || 0) > 0) return;
    const held = Number(list.offsetHeight || 0);
    if (!(held > 0)) return;
    turn.liveFlowHeightHold = held;
    if (list.style) list.style.minHeight = `${held}px`;
}

function releaseCeoToolFlowHeight(turn = null) {
    const list = turn?.listEl;
    if (!list || !(Number(turn.liveFlowHeightHold || 0) > 0)) return;
    const held = Number(turn.liveFlowHeightHold);
    const seq = Number(turn.liveFlowHeightHoldSeq || 0) + 1;
    turn.liveFlowHeightHoldSeq = seq;
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn) => setTimeout(fn, 16);
    let frames = 0;
    let lastHeight = -1;
    let stableFrames = 0;
    // min-height 生效时 scrollHeight 被占位撑着，内容的真实高度要看最后一个条目的底边。
    const contentHeight = () => {
        const last = list.lastElementChild;
        if (!last || typeof last.getBoundingClientRect !== "function" || typeof list.getBoundingClientRect !== "function") {
            return Number(list.scrollHeight || 0);
        }
        const rect = last.getBoundingClientRect();
        const listRect = list.getBoundingClientRect();
        return Math.max(0, Number(rect.bottom || 0) - Number(listRect.top || 0));
    };
    const finish = () => {
        if (seq !== turn.liveFlowHeightHoldSeq) return;
        turn.liveFlowHeightHold = 0;
        // 撤占位本身就是一次高度变化：先在占位还撑着、位置还正确的时候记下锚点，
        // 撤完按锚点重新落位。内容合法变矮（末组默认收起、中途文本进轨道）时，
        // 这样位置是「跟着卡片走」，而不是被浏览器夹到变矮后的最远处。
        const snapshot = typeof captureCeoFeedScrollSnapshot === "function"
            ? captureCeoFeedScrollSnapshot()
            : null;
        if (list.style) list.style.minHeight = "";
        if (snapshot && typeof restoreCeoFeedScrollSnapshot === "function") {
            restoreCeoFeedScrollSnapshot(snapshot);
        }
    };
    const tick = () => {
        if (seq !== turn.liveFlowHeightHoldSeq) return;
        if (list.isConnected === false) {
            // 列表已脱离文档：占位没有意义，别把 min-height 留在旧节点上。
            turn.liveFlowHeightHold = 0;
            if (list.style) list.style.minHeight = "";
            return;
        }
        frames += 1;
        const height = contentHeight();
        stableFrames = Math.abs(height - lastHeight) < 1 ? stableFrames + 1 : 0;
        lastHeight = height;
        // 高度追平、超时，或内容连续几帧不再长高（hydrate 没回来/内容合法变矮）：
        // 都撤掉占位，别让旧高度撑出一块空白。
        if (frames > CEO_TOOL_FLOW_HEIGHT_HOLD_MAX_FRAMES
            || height >= held - 1
            || (stableFrames >= CEO_TOOL_FLOW_HEIGHT_HOLD_STABLE_FRAMES && height < held - 1)) {
            finish();
            return;
        }
        raf(tick);
    };
    raf(tick);
}

// 整页清空（resetCeoFeed）那一刻内容高度归零，重建途中任何一次强制布局都会让浏览器
// 把 scrollTop 夹到接近 0；那个读数与阅读位置无关，却会被当成新基准。脱离跟随的重建
// 先用占位把内容高度撑住，夹取根本不发生；占位在还原前撤掉。
let ceoFeedResetSpacer = null;

function releaseCeoFeedResetSpacer() {
    const spacer = ceoFeedResetSpacer;
    ceoFeedResetSpacer = null;
    if (!spacer) return;
    if (typeof spacer.remove === "function") spacer.remove();
    else if (spacer.parentNode) spacer.parentNode.removeChild(spacer);
}

function holdCeoFeedResetHeight(feed = null) {
    if (!feed || S.ceoFeedFollowLatest !== false) return false;
    if (typeof document === "undefined" || typeof document.createElement !== "function") return false;
    const held = Number(feed.scrollHeight || 0);
    if (!(held > 0)) return false;
    const spacer = document.createElement("div");
    if (typeof spacer.setAttribute === "function") spacer.setAttribute("data-ceo-reset-spacer", "1");
    if (spacer.style) {
        spacer.style.height = `${held}px`;
        spacer.style.flex = "0 0 auto";
    }
    ceoFeedResetSpacer = spacer;
    feed.replaceChildren(spacer);
    return true;
}

function stopCeoFeedViewportHold() {
    ceoFeedViewportHoldSeq += 1;
    ceoFeedViewportTarget = null;
}

// 突变后守住目标位置：每帧重试落位，连续几帧高度稳定就收工。目标一直不可达时
// 只停止重试、不改写位置（见下面的超时分支）。用户手势会通过 stopCeoFeedViewportHold 直接撤掉。
function holdCeoFeedViewportTarget(target = null) {
    if (!target || !U?.ceoFeed) return;
    ceoFeedViewportTarget = target;
    const seq = ++ceoFeedViewportHoldSeq;
    const feed = U.ceoFeed;
    let frames = 0;
    let lastHeight = -1;
    let stableFrames = 0;
    let lastAppliedTop = null;
    let lastAppliedHeight = 0;
    let unreachableStableFrames = 0;
    let lastSeenTop = null;
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn) => setTimeout(fn, 16);
    const tick = () => {
        if (seq !== ceoFeedViewportHoldSeq || !ceoFeedViewportTarget) return;
        // 用户已经自己滚走了（原生滚动条拖拽没有手势窗口，只能靠读数偏离来认）：挂起的
        // 还原目标已过时，逐帧 apply 会把用户刚拖到的位置压回旧目标——拖一点弹一点。
        // 只认「hold 自己落位过、且内容没变矮」之后的偏离：目标还不可达时读数本来就对不上，
        // 那时候撤掉 hold 反而会把还没救回来的阅读位置丢掉。
        if (lastAppliedTop !== null) {
            const top = Math.max(0, Number(feed.scrollTop || 0));
            const heightNow = Number(feed.scrollHeight || 0);
            if (heightNow >= lastAppliedHeight - 1 && Math.abs(top - lastAppliedTop) > 2) {
                ceoFeedTraceNote("hold-aborted-by-drift", { top, lastAppliedTop });
                noteCeoFeedStablePosition(null);
                stopCeoFeedViewportHold();
                return;
            }
        }
        const applied = applyCeoFeedViewportTarget(target);
        if (applied) {
            lastAppliedTop = Math.max(0, Number(feed.scrollTop || 0));
            lastAppliedHeight = Number(feed.scrollHeight || 0);
        }
        const height = Number(feed.scrollHeight || 0);
        const heightStable = height === lastHeight;
        stableFrames = applied && heightStable ? stableFrames + 1 : 0;
        unreachableStableFrames = (!applied && heightStable) ? unreachableStableFrames + 1 : 0;
        const topNow = Math.max(0, Number(feed.scrollTop || 0));
        // 没人写、读数却自己变了：用户把位置滚走了（或浏览器又夹了一次），不能把 maxTop 压回去。
        const movedByOthers = !applied && lastSeenTop !== null && Math.abs(topNow - lastSeenTop) > 2;
        lastSeenTop = topNow;
        lastHeight = height;
        frames += 1;
        if (stableFrames >= CEO_FEED_VIEWPORT_HOLD_STABLE_FRAMES) {
            ceoFeedTraceNote("hold-settled", { frames, lastAppliedTop });
            stopCeoFeedViewportHold();
            return;
        }
        if (movedByOthers) {
            ceoFeedTraceNote("hold-aborted-by-drift", { top: topNow });
            noteCeoFeedStablePosition(null);
            stopCeoFeedViewportHold();
            return;
        }
        if (unreachableStableFrames >= CEO_FEED_VIEWPORT_HOLD_UNREACHABLE_STABLE_FRAMES) {
            // 内容停稳、目标仍够不着：maxTop 就是这个目标在当前内容下能达到的最近位置。
            // 不写只会让视口停在整页清空那一刻浏览器夹出来的、与阅读位置无关的读数上。
            const capturedHeight = Number(target.height || 0);
            const lostHeight = capturedHeight > 0 ? capturedHeight - height : Infinity;
            const allowedLoss = Math.max(
                CEO_FEED_HOLD_CLAMP_MAX_LOSS,
                capturedHeight * CEO_FEED_HOLD_CLAMP_MAX_LOSS_RATIO,
            );
            if (Date.now() - ceoFeedUserScrollIntentAt >= 1500 && lostHeight <= allowedLoss) {
                const maxTop = ceoFeedMaxScrollTop(feed);
                markCeoFeedProgrammaticScroll();
                writeCeoFeedScrollTop(feed, maxTop);
                noteCeoFeedStablePosition(null);
                updateCeoScrollToLatestButton();
                ceoFeedTraceNote("hold-clamped", { frames, top: Math.max(0, Number(feed.scrollTop || 0)), maxTop });
            }
            stopCeoFeedViewportHold();
            return;
        }
        if (frames >= CEO_FEED_VIEWPORT_HOLD_MAX_FRAMES) {
            // 到点只停止重试，不改成「当前可达最远」：那个值通常是塌陷时的夹取结果，
            // 写下去会被下一次 capture 当成基准，把丢掉的阅读位置彻底固化。
            ceoFeedTraceNote("hold-timeout", {
                frames,
                lastAppliedTop,
                top: Math.max(0, Number(feed.scrollTop || 0)),
                maxTop: ceoFeedMaxScrollTop(feed),
            });
            updateCeoScrollToLatestButton();
            stopCeoFeedViewportHold();
            return;
        }
        raf(tick);
    };
    raf(tick);
}

function setCeoFeedFollowLatest(on) {
    if (on === false && S.ceoFeedFollowLatest !== false) {
        const feed = U?.ceoFeed;
        ceoFeedTraceNote("follow-off", {
            top: feed ? Math.max(0, Number(feed.scrollTop || 0)) : null,
            height: feed ? Number(feed.scrollHeight || 0) : null,
            lastProgrammaticTop: ceoFeedLastProgrammaticTop,
            lastProgrammaticHeight: ceoFeedLastProgrammaticHeight,
            collapsedSinceProgrammatic: ceoFeedCollapsedSinceProgrammatic,
            gestureRecent: Date.now() - ceoFeedUserScrollIntentAt < 1500,
        });
    }
    S.ceoFeedFollowLatest = !!on;
    updateCeoScrollToLatestButton();
}

function handleCeoFeedUserGesture(event = null) {
    const type = String(event?.type || "");
    // 鼠标按下不算滚动手势：点开工具卡、点复制按钮都不产生滚动量，却会打开 1500ms 的
    // 手势窗口——窗口一开，塌陷救援被关掉，「手势后离底即脱离」还会把贴底漂移当成用户
    // 上翻。鼠标滚动只走 wheel，原生滚动条拖拽又不派发 pointerdown，去掉它没有损失。
    if (type === "pointerdown") return;
    ceoFeedUserScrollIntentAt = Date.now();
    ceoFeedUserScrollIntentSequence = nextCeoFeedScrollEventSequence();
    // 手势方向与起点读数：判「用户是回到底部还是只是从底部往上挪了一小步」要用。
    // 滚轮/翻页键方向在事件上就已知；拖滚动条与触摸只能靠起点读数比。
    const gestureFeed = U?.ceoFeed;
    ceoFeedUserScrollIntentTop = gestureFeed ? Math.max(0, Number(gestureFeed.scrollTop || 0)) : -1;
    if (type === "wheel") {
        ceoFeedUserScrollIntentDirection = Number(event?.deltaY || 0) < 0 ? -1 : 1;
    } else if (type === "keydown") {
        const key = String(event?.key || "");
        ceoFeedUserScrollIntentDirection = CEO_FEED_SCROLL_UP_KEYS.has(key)
            ? -1
            : (CEO_FEED_SCROLL_DOWN_KEYS.has(key) ? 1 : 0);
    } else {
        ceoFeedUserScrollIntentDirection = 0;
    }
    const scrollingUp = type === "wheel"
        ? Number(event?.deltaY || 0) < 0
        : (type === "keydown" && CEO_FEED_SCROLL_UP_KEYS.has(String(event?.key || "")));
    const reachesFeed = scrollingUp && ceoFeedGestureReachesFeed(event, true);
    // 用户一上翻就撤掉挂起的还原：程序永远不跟用户抢滚动位置。
    if (reachesFeed) stopCeoFeedViewportHold();
    // 直播钉底在下一帧就覆盖掉滚轮产生的滚动量，被派发的 scroll 事件读到的仍是底部，
    // 所以「上翻」必须在手势本身上脱离跟随，否则流式期间用户被按住无法滚动。
    if (S.ceoFeedFollowLatest === false) return;
    if (reachesFeed) setCeoFeedFollowLatest(false);
}

// 量序保证这格 scroll 来自用户手势之后，而不是同一毫秒里的程序钉底。
// 只认「往下回到最新」：手势本身就是往上的（滚轮/上翻键），或方向不可判但读数比手势起点
// 更靠上（从底部往上拖了一小步、仍在底部阈值内），那都不是回到最新——重新武装跟随会把
// 这一小步原样抹掉，用户在底部附近就永远翻不上去。
function ceoFeedUserGestureMovedDown(feed = U?.ceoFeed) {
    if (ceoFeedUserScrollIntentDirection > 0) return true;
    if (ceoFeedUserScrollIntentDirection < 0) return false;
    if (!feed || ceoFeedUserScrollIntentTop < 0) return true;
    return Math.max(0, Number(feed.scrollTop || 0)) > ceoFeedUserScrollIntentTop;
}

function ceoFeedUserReturnedToBottom(now = Date.now()) {
    if (S.ceoFeedFollowLatest !== false) return false;
    if (!ceoFeedUserScrollIntentSequence || ceoFeedUserScrollIntentSequence <= ceoFeedLastProgrammaticScrollSequence) return false;
    if (now - ceoFeedUserScrollIntentAt >= 1500) return false;
    if (!ceoFeedNearBottom()) return false;
    return ceoFeedUserGestureMovedDown();
}

function handleCeoFeedScrollEvent() {
    const now = Date.now();
    noteCeoFeedHeightSample(U?.ceoFeed);
    scheduleCeoFeedStableAnchorRefresh();
    if (ceoFeedUserReturnedToBottom(now)) {
        stopCeoFeedViewportHold();
        setCeoFeedFollowLatest(true);
        applyCeoFeedViewportTarget({ kind: "bottom" });
    }
    // 方向不可判的拖动（拖滚动条 / 触摸滑动）只能靠读数本身判：当前读数跑到程序上次
    // 落定值上方，说明这一格是用户往回滚的。必须放在「补页补偿 / 程序滚动窗口 /
    // 突变静默期」之前——补页补偿会改写基线、后两条在流式期间永远为真。
    // 已经脱离跟随后也要继续认：原生滚动条拖拽没有手势窗口，确认位置不跟着用户走的话，
    // 下一次 capture 会把用户拖出的位置当成环境改写，按旧的确认位置拽回去。
    if (ceoFeedUserMovedFromProgrammaticTop(U.ceoFeed)) {
        if (S.ceoFeedFollowLatest !== false) {
            setCeoFeedFollowLatest(false);
            stopCeoFeedViewportHold();
        }
        noteCeoFeedStablePosition(null);
    }
    // 接近顶部且还有未渲染的历史：从内存数组补一片（补偿滚动，视口不动）。
    if (U.ceoFeed && Number(U.ceoFeed.scrollTop || 0) < 400) {
        loadOlderCeoFeedMessages();
    }
    // 意图位只由"突变静默期之外、且非程序钉底派发"的滚动改写：
    // atBottom 分支的钉底/图片异步 re-pin 都会派发 scroll，若不隔离，
    // 手势后窗口内的程序滚动会被误判成"用户回到底部"而重新武装跟随，
    // 直播高频突变下用户永远翻不出底部。
    // 用户手势刚发生：即便落在这段「程序滚动窗口」里，读数也是用户滚出来的，
    // 及时把它记成可见位置，下一次 capture 才不会把用户刚翻到的地方当环境改写。
    if (now - ceoFeedUserScrollIntentAt < 1500 && S.ceoFeedFollowLatest === false) {
        noteCeoFeedStablePosition(null);
    }
    if (now < ceoFeedProgrammaticScrollUntil || now - ceoFeedLastMutationAt < 250) {
        updateCeoScrollToLatestButton();
        return;
    }
    if (ceoFeedNearBottom()) {
        // 手势窗口内只有「往下回到最新」才重新武装跟随：用户从底部往上挪一小步时读数仍在
        // 底部阈值内，重新武装会把这一步原样抹掉。没有手势时维持原判据（环境把位置夹回
        // 底部就继续跟）。
        if (now - ceoFeedUserScrollIntentAt >= 1500 || ceoFeedUserGestureMovedDown()) {
            setCeoFeedFollowLatest(true);
            noteCeoFeedStablePosition(null);
        }
    } else if (now - ceoFeedUserScrollIntentAt < 1500) {
        setCeoFeedFollowLatest(false);
        noteCeoFeedStablePosition(null);
    }
    updateCeoScrollToLatestButton();
}

function updateCeoScrollToLatestButton() {
    if (!U.ceoScrollToLatestBtn) return;
    const atLatest = S.ceoFeedFollowLatest !== false && ceoFeedNearBottom();
    U.ceoScrollToLatestBtn.hidden = atLatest;
    // 按钮常显但只在回合进行中呼吸:回合收尾后才出现的"上翻读历史"没有新内容要追。
    U.ceoScrollToLatestBtn.classList?.toggle("is-breathing", !!S.ceoTurnActive);
}

function scrollCeoFeedToBottom() {
    if (!U.ceoFeed) return;
    releaseCeoFeedResetSpacer();
    stopCeoFeedViewportHold();
    S.ceoFeedFollowLatest = true;
    ceoFeedLastMutationAt = Date.now();
    const applyBottom = () => {
        if (!U.ceoFeed) return;
        // 挂起的 rAF/图片 re-pin 迟到时用户可能已上滚：跟随位一旦脱离立即作废本次钉底。
        if (S.ceoFeedFollowLatest === false) return;
        markCeoFeedProgrammaticScroll();
        writeCeoFeedScrollTop(U.ceoFeed, U.ceoFeed.scrollHeight);
        noteCeoFeedStablePosition(null);
        updateCeoScrollToLatestButton();
    };
    applyBottom();
    window.requestAnimationFrame(applyBottom);

    // Lazy/async media can grow the feed after the initial scroll: attachment
    // and inline images render with no reserved space and load asynchronously,
    // and webfonts can reflow text. Without a re-apply, a freshly opened session
    // stops short of the true bottom once those settle, so re-pin the feed as
    // each pending image finishes and once fonts are ready.
    const images = Array.from(U.ceoFeed.querySelectorAll?.("img") || []);
    for (const img of images) {
        if (!img || img.complete || typeof img.addEventListener !== "function") continue;
        img.addEventListener("load", applyBottom, { once: true });
        img.addEventListener("error", applyBottom, { once: true });
    }
    if (typeof document.fonts?.ready?.then === "function") {
        document.fonts.ready.then(applyBottom).catch(() => {});
    }
}

function captureCeoFeedScrollSnapshot({ anchor = true } = {}) {
    if (!U || !U.ceoFeed) return null;
    const feed = U.ceoFeed;
    const domTop = Math.max(0, Number(feed.scrollTop || 0));
    // 没有手势、却比上一次确认的位置小了一截：这是环境改写的读数（重建塌陷、
    // 浏览器夹取、别处误写），不是用户意图。以确认过的位置为基准，别把丢失固化。
    const gestureRecent = Date.now() - ceoFeedUserScrollIntentAt < 1500;
    const heightNow = Number(feed.scrollHeight || 0);
    // 高度比确认位置那一帧矮了一截：塌陷已经发生。这时即使手势窗口还开着，也要按
    // 确认位置救——夹取后的读数不是用户意图。
    const collapsedSinceStable = ceoFeedStableHeight > 0 && (ceoFeedStableHeight - heightNow) > 24;
    const shrunk = (collapsedSinceStable || !gestureRecent)
        && String(S.ceoFeedRenderSessionId || "") === ceoFeedStableSessionId
        && ceoFeedStableTop - domTop > 48;
    // 原生滚动条拖拽不派发手势事件，scroll 事件又是异步派发的：突变可能抢在事件之前
    // 捕获。读数已经跑到程序上次落定值上方、且内容没变矮时，这个读数就是用户拖出来的，
    // 不能拿旧的确认位置顶替——否则每拖一格都被拽回去，永远翻不上去。
    const userDraggedUp = ceoFeedUserMovedFromProgrammaticTop(feed);
    const prevTop = (shrunk && !userDraggedUp) ? ceoFeedStableTop : domTop;
    // 用意图位而非瞬时几何：直播突变每几百毫秒一次，用户拖动滚动条的过程中
    // 几何判定会反复误判「还在底部」并把视口钉回去（“翻许多次才翻得动”的根因）。
    let atBottom = S.ceoFeedFollowLatest !== false;
    // 拖滚动条/触摸滑动没有方向可判，只在突变前的这一眼几何上补判一次：
    // 手势之后已经离开底部即视为脱离，本帧不再钉底。捕获发生在 DOM 突变之前，
    // 所以「点击展开卡片」那一类增高不会被误读成用户上翻。
    // 读数已被用户拖到程序基线之上时同样算脱离：scroll 事件是异步派发的，可能晚于这次捕获。
    if (atBottom && ((ceoFeedUserScrollIntentAt > ceoFeedLastMutationAt && !ceoFeedNearBottom()) || userDraggedUp)) {
        setCeoFeedFollowLatest(false);
        atBottom = false;
    }
    // 上一次落位还挂着（上一帧的重建把内容打塌、浏览器刚把 scrollTop 夹小）：这一刻
    // 的 DOM 读数不是用户要的位置。沿用挂起目标的锚点，夹取后的值才不会变成新基准。
    const pending = ceoFeedViewportTarget;
    if (!atBottom && pending && pending.kind === "anchor" && pending.anchor) {
        return { prevTop, atBottom: false, scrollHeight: heightNow, anchor: pending.anchor };
    }
    if (!atBottom && shrunk && ceoFeedStableAnchor) {
        return { prevTop, atBottom: false, scrollHeight: heightNow, anchor: ceoFeedStableAnchor };
    }
    return {
        prevTop,
        atBottom,
        scrollHeight: heightNow,
        // anchor=false：只按像素保持。收尾这类「内容换形态」的帧用这个，避免元素锚
        // 把视口重排到另一条消息上（用户看到的就是「跳到了上一个回合的回复」）。
        anchor: (atBottom || !anchor) ? null : ceoFeedNearScrollTop(feed, prevTop),
    };
}

function restoreCeoFeedScrollSnapshot(snapshot = null) {
    if (!U || !U.ceoFeed) return;
    releaseCeoFeedResetSpacer();
    ceoFeedLastMutationAt = Date.now();
    if (!snapshot) {
        updateCeoScrollToLatestButton();
        return;
    }
    // 用户正在动：手势窗口内且已脱离跟随，这一帧不写、也不挂。流式期间每 16ms 都会走
    // 一次 restore，若每次都把「用户动手前那一帧」的位置挂上去，hold 的每帧 apply 会把
    // 用户刚滚出来的位移抹掉——滚一点弹一点，就是原地抽搐。
    // 塌陷例外：内容已经矮了一截时，夹取发生了，必须按快照/确认位置把阅读位置救回来，
    // 否则手势窗口内任何一次重建塌陷都会把会话送到顶上。
    const feed = U.ceoFeed;
    const heightNow = Number(feed.scrollHeight || 0);
    const snapshotHeight = Number(snapshot.scrollHeight || 0);
    const collapsed = snapshotHeight > 0 && (snapshotHeight - heightNow) > 24;
    // 快照目标比当前读数大了一截：说明 capture 已经判定当前值不可信（塌陷在 capture
    // 之前就发生了），这一帧要救，不能按「用户正在滚」跳过。
    const current = Math.max(0, Number(feed.scrollTop || 0));
    const wantsRescue = Number(snapshot.prevTop || 0) - current > 48;
    if (!snapshot.atBottom
        && Date.now() - ceoFeedUserScrollIntentAt < 1500
        && S.ceoFeedFollowLatest === false
        && !collapsed
        && !wantsRescue) {
        updateCeoScrollToLatestButton();
        return;
    }
    // 跟随最新：直接钉底（不走 scrollCeoFeedToBottom 的异步 re-pin:流式期间每次
    // mutation 都会重新判定,而挂起的 rAF 会在用户上滚离开后把视口拽回底部）。
    // 其余按锚点还原；目标当前不可达就挂起，等高度回涨再落位。
    const target = ceoFeedViewportTargetFromSnapshot(snapshot);
    applyCeoFeedViewportTarget(target);
    holdCeoFeedViewportTarget(target);
}

function withCeoFeedBatch(mutator, { scrollMode = "preserve", anchor = true } = {}) {
    if (typeof mutator !== "function") return null;
    if (!U.ceoFeed) return mutator();
    // 只有最外层帧捕获/还原滚动快照;嵌套帧对 mutator 透明(与旧 prevTop 语义一致)。
    const snapshot = ceoFeedBatchDepth === 0 && scrollMode !== "bottom"
        ? captureCeoFeedScrollSnapshot({ anchor })
        : null;
    const traceFrame = ceoFeedBatchDepth === 0 ? ceoFeedTraceBegin() : 0;
    ceoFeedBatchDepth += 1;
    const preMutationTop = Math.max(0, Number(U.ceoFeed.scrollTop || 0));
    try {
        return mutator();
    } finally {
        noteCeoFeedMutationTopDrop(preMutationTop, U.ceoFeed);
        ceoFeedBatchDepth = Math.max(0, ceoFeedBatchDepth - 1);
        // 批次收尾放在 finally：mutator 中途抛错时 feed 已经重建到一半，
        // 不还原就是「整页被清空还停在顶部」，比异常本身更难查。
        if (ceoFeedBatchDepth === 0) {
            try {
                // 批次内只排队一次；把 live-only 的 running 线放到所有消息之后，再算滚动。
                if (ceoCompressionSyncQueued) {
                    ceoCompressionSyncQueued = false;
                    syncCeoCompressionDivider();
                }
                // 静默回合分组是纯派生态：一轮 DOM 落定后重算一次。压缩线增删、回合被丢、
                // 翻页补插都会改变相邻关系；成员整条隐藏还会改高度，所以必须在还原滚动之前算。
                if (typeof syncCeoSilentTurnGroups === "function") syncCeoSilentTurnGroups();
                if (scrollMode === "bottom") {
                    scrollCeoFeedToBottom();
                } else {
                    restoreCeoFeedScrollSnapshot(snapshot);
                }
                observeCeoFeedChildren();
            } catch (error) {
                void error;
            }
        }
        if (traceFrame) ceoFeedTraceEnd(traceFrame);
    }
}

function mutateCeoFeed(mutator, { scrollMode = "preserve", anchor = true } = {}) {
    if (typeof mutator !== "function") return null;
    if (!U.ceoFeed) return mutator();
    if (ceoFeedBatchDepth > 0) return mutator();
    // 已经在一次受保护的 mutation 里：内层直接执行，不重复捕获/还原。压缩线的
    // 几个入口会互相调用（换终态 → 删 running 线 → 重算分组），每层各存一份快照
    // 只会在同一任务里反复写回中间态。
    if (ceoFeedMutationDepth > 0) return mutator();
    ceoFeedMutationDepth += 1;
    const snapshot = scrollMode === "bottom" ? null : captureCeoFeedScrollSnapshot({ anchor });
    const traceFrame = ceoFeedTraceBegin();
    const preMutationTop = Math.max(0, Number(U.ceoFeed.scrollTop || 0));
    try {
        return mutator();
    } finally {
        noteCeoFeedMutationTopDrop(preMutationTop, U.ceoFeed);
        ceoFeedMutationDepth = Math.max(0, ceoFeedMutationDepth - 1);
        // 同 withCeoFeedBatch：异常路径也必须把位置放回去。
        try {
            if (typeof syncCeoSilentTurnGroups === "function") syncCeoSilentTurnGroups();
            if (scrollMode === "bottom") {
                scrollCeoFeedToBottom();
            } else {
                restoreCeoFeedScrollSnapshot(snapshot);
            }
            observeCeoFeedChildren();
        } catch (error) {
            void error;
        }
        if (traceFrame) ceoFeedTraceEnd(traceFrame);
    }
}

function ceoFeedElementDataKey(el = null) {
    return (el && el.dataset && typeof el.dataset.ceoKey === "string") ? String(el.dataset.ceoKey || "") : "";
}

function ceoFeedTurnIdentity(turnEl = null, endIndex = 0) {
    const dataKey = ceoFeedElementDataKey(turnEl);
    return dataKey ? `k:${dataKey}` : `e:${endIndex}`;
}

function ceoFeedNearScrollTop(feed, scrollTop) {
    // 找出当前滚动位置所锚定的第一个子元素:内容顶+高度压过 scrollTop 即命中。
    const children = Array.from((feed && feed.children) || []);
    if (!children.length || typeof feed.getBoundingClientRect !== "function") return null;
    const feedRect = feed.getBoundingClientRect();
    for (let index = 0; index < children.length; index += 1) {
        const child = children[index];
        if (!child || typeof child.getBoundingClientRect !== "function") continue;
        const rect = child.getBoundingClientRect();
        const height = Math.max(0, Number(rect.height || 0));
        // 隐藏 / 未布局的节点占 0 高，拿它做锚点等于把位置钉在一个不存在的地方。
        if (height <= 0) continue;
        const contentTop = rect.top - feedRect.top + (feed.scrollTop || 0);
        if (contentTop + height > scrollTop) {
            const dataKey = ceoFeedElementDataKey(child);
            // 没有稳定 key 的节点（加载占位、还没发 key 的气泡）不当锚点：索引兜底在结构
            // 变化后会指到另一个元素。但也不能就此退回像素——像素在内容高度一变就指向
            // 另一条消息。跳过它，改锚其后第一个带 key 的可见元素，并保留负偏移（那个
            // 元素在视口顶之下，偏移为负才能把视口放回原处）。
            if (!dataKey) continue;
            return { key: dataKey, offsetInElement: scrollTop - contentTop };
        }
    }
    return null;
}

function ceoFeedAnchoredScrollTop(feed, anchor = null) {
    if (!anchor || !feed || typeof feed.getBoundingClientRect !== "function") return null;
    const children = Array.from(feed.children || []);
    let el = null;
    if (anchor.key) el = children.find((child) => ceoFeedElementDataKey(child) === anchor.key) || null;
    // 只认稳定 key：索引兜底在子节点数量变化（压缩、分页、分组）后会指到另一个元素。
    if (!el || typeof el.getBoundingClientRect !== "function") return null;
    // 重建后锚点元素可能被收起 / 隐藏：rect 全 0 时算出来的偏移偏小，而且仍在可达
    // 范围内，写下去就是一次无声的跳顶。这种锚点直接作废，交给 prevTop 与挂起逻辑。
    if (typeof el.getClientRects === "function" && el.getClientRects().length === 0) return null;
    const elRect = el.getBoundingClientRect();
    if (!(Number(elRect.height || 0) > 0) && !(Number(elRect.width || 0) > 0)) return null;
    const feedRect = feed.getBoundingClientRect();
    // 元素内容顶坐标 = rect.top - feedRect.top + scrollTop;还原时按当前 rect 重新计算,
    // 上方内容高度变化不会把锚点漂走。
    return Math.max(0, elRect.top - feedRect.top + (feed.scrollTop || 0) + (anchor.offsetInElement || 0));
}

// 工具流程卡内部的滚动位置（参数框 / 输出框 / 详情面板都是封顶的独立滚动容器）：
// 整页重建会把它们的 scrollTop 一并清成 0，外层锚点只到 .ceo-turn-message 级管不到。
// 这里不另写一套量法——直接复用 turn 级重渲染与节点详情页共用的
// captureNestedScrollState / applyNestedScrollState（同一个 NESTED_SCROLL_SELECTOR、
// 同一套 kind+序号键），只在 key 前面加回合身份：traceKey 跨回合会重复。
function ceoFeedNestedScrollTraceKey(identity = "", traceKey = "") {
    const key = String(traceKey || "").trim();
    return key ? `${identity}::${key}` : "";
}

function captureCeoFeedNestedScrolls(turnEl, identity = "", sink = null) {
    if (!sink || typeof captureNestedScrollState !== "function") return;
    if (!turnEl || typeof turnEl.querySelectorAll !== "function") return;
    Array.from(turnEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
        const key = ceoFeedNestedScrollTraceKey(identity, stepEl?.dataset?.traceKey || "");
        if (key) captureNestedScrollState(stepEl, key, sink);
    });
}

function applyCeoFeedNestedScrolls(turnEl, identity = "", source = null) {
    if (!source || typeof applyNestedScrollState !== "function") return;
    if (!turnEl || typeof turnEl.querySelectorAll !== "function") return;
    Array.from(turnEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
        const key = ceoFeedNestedScrollTraceKey(identity, stepEl?.dataset?.traceKey || "");
        if (key) applyNestedScrollState(stepEl, key, source);
    });
}

function captureCeoFeedViewState(sessionId = "") {
    const key = String(sessionId || "").trim();
    if (!key) return null;
    // 跨会话保护:feed 当前渲染的会话与 target 不一致时(切换会话的瞬间)不捕获,避免把
    // 上一个会话的展开态/锚点套到新会话上。
    if (String(S.ceoFeedRenderSessionId || "") !== key) return null;
    if (!U || !U.ceoFeed || typeof U.ceoFeed.querySelectorAll !== "function") return null;
    const feed = U.ceoFeed;
    const domTop = Math.max(0, Number(feed.scrollTop || 0));
    // 与 captureCeoFeedScrollSnapshot 同一套兜底：没有手势却比确认位置小了一截，是环境
    // 改写（重建塌陷、浏览器夹取），不是用户意图。整页重建若采信这个小值，锚点会落到
    // 很早的一条消息上，再靠补页精校过去——表现就是「跳到非常前面」。
    const gestureRecent = Date.now() - ceoFeedUserScrollIntentAt < 1500;
    const shrunk = !gestureRecent
        && String(S.ceoFeedRenderSessionId || "") === ceoFeedStableSessionId
        && ceoFeedStableTop - domTop > 48;
    // 与 captureCeoFeedScrollSnapshot 同一条：读数已是用户拖出来的（在程序基线之上、内容
    // 没变矮）就采信它，整页重建也不能把用户拖到的位置换成旧确认位置。
    const userDraggedUp = ceoFeedUserMovedFromProgrammaticTop(feed);
    const trustedTop = (shrunk && !userDraggedUp) ? ceoFeedStableTop : domTop;
    const state = {
        sessionId: key,
        atBottom: S.ceoFeedFollowLatest !== false,
        prevTop: trustedTop,
        height: Number(feed.scrollHeight || 0),
        turnFlows: {},
        steps: {},
        roundTools: {},
        scrolls: {},
        anchor: null,
    };
    state.anchor = (shrunk && !userDraggedUp && ceoFeedStableAnchor) ? ceoFeedStableAnchor : ceoFeedNearScrollTop(feed, state.prevTop);
    const turns = Array.from(feed.querySelectorAll(".ceo-turn-message") || []);
    turns.forEach((turnEl, index) => {
        if (!turnEl) return;
        const identity = ceoFeedTurnIdentity(turnEl, turns.length - 1 - index);
        const flowEl = turnEl.querySelector(".interaction-flow");
        state.turnFlows[identity] = {
            flowOpen: !!(flowEl && flowEl.open),
        };
        Array.from(turnEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
            if (!stepEl?.dataset || typeof stepEl.dataset.traceKey !== "string") return;
            const traceKey = String(stepEl.dataset.traceKey || "").trim();
            if (traceKey) state.steps[`${identity}::${traceKey}`] = !!stepEl.open;
        });
        // activeToolKey 按回合内 DOM 顺序分域,规避 roundKey 为空时跨轮次 tool key 撞车。
        Array.from(turnEl.querySelectorAll(".task-trace-round-tools") || []).forEach((host, hostIndex) => {
            if (!(host instanceof HTMLElement)) {
                const attr = host && typeof host.getAttribute === "function" ? host.getAttribute("data-active-tool-key") : "";
                const active = String(attr || "").trim();
                if (active) state.roundTools[`${identity}::${hostIndex}`] = active;
                return;
            }
            const active = String(host.dataset?.activeToolKey || host.getAttribute?.("data-active-tool-key") || "").trim();
            if (active) state.roundTools[`${identity}::${hostIndex}`] = active;
        });
        // 工具流程卡内部的滚动位置：重建后这些子容器的 scrollTop 归 0，必须一起带走。
        // 走与 turn 级重渲染同一套 captureNestedScrollState；键里带回合身份，防止 traceKey 跨轮回撞。
        const scrolls = {};
        captureCeoFeedNestedScrolls(turnEl, identity, scrolls);
        if (Object.keys(scrolls).length) state.scrolls[identity] = scrolls;
    });
    return state;
}

function applyCeoFeedViewState(viewState = null) {
    if (!viewState || typeof viewState !== "object") return;
    if (!U || !U.ceoFeed || typeof U.ceoFeed.querySelectorAll !== "function") return;
    if (String(viewState.sessionId || "").trim() !== String(activeSessionId() || "").trim()) return;
    const feed = U.ceoFeed;
    const turns = Array.from(feed.querySelectorAll(".ceo-turn-message") || []);
    const pendingInnerScrolls = [];
    turns.forEach((turnEl, index) => {
        if (!turnEl) return;
        const identity = ceoFeedTurnIdentity(turnEl, turns.length - 1 - index);
        const flowState = viewState.turnFlows && viewState.turnFlows[identity];
        if (flowState) {
            const flowEl = turnEl.querySelector(".interaction-flow");
            if (flowEl && typeof flowState.flowOpen === "boolean") flowEl.open = flowState.flowOpen;
        }
        Array.from(turnEl.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
            if (!stepEl?.dataset || typeof stepEl.dataset.traceKey !== "string") return;
            const traceKey = String(stepEl.dataset.traceKey || "").trim();
            const captured = traceKey && viewState.steps ? viewState.steps[`${identity}::${traceKey}`] : undefined;
            if (typeof captured === "boolean") stepEl.open = captured;
        });
        Array.from(turnEl.querySelectorAll(".task-trace-round-tools") || []).forEach((host, hostIndex) => {
            if (!(host instanceof HTMLElement)) return;
            const toolKey = viewState.roundTools ? viewState.roundTools[`${identity}::${hostIndex}`] : "";
            if (toolKey && typeof setTraceRoundActiveTool === "function") setTraceRoundActiveTool(host, toolKey);
        });
        const savedNestedScrolls = viewState.scrolls && viewState.scrolls[identity];
        if (savedNestedScrolls) {
            applyCeoFeedNestedScrolls(turnEl, identity, savedNestedScrolls);
            pendingInnerScrolls.push({ turnEl, identity, saved: savedNestedScrolls });
        }
    });
    // 直接赋 open 属性不触发 toggle 事件,补一次懒加载副作用,与任务详情视图还原行为一致。
    Array.from(feed.querySelectorAll(".task-trace-step") || []).forEach((stepEl) => {
        if (stepEl?.open && typeof hydrateTraceOutputBlocks === "function") hydrateTraceOutputBlocks(stepEl);
    });
    // 输出块是懒 hydrate 的：重建那一刻面板里还是短预览，浏览器会把偏移夹到 0，
    // 内容落地后要把这份偏移再放一次；期间若又重建过一帧就不再补，
    // 免得把用户刚滚到的位置拽回旧处（与 turn 级 appliedTraceViewState 同一套语义）。
    if (pendingInnerScrolls.length) {
        S.ceoFeedAppliedViewState = viewState;
        const applyAll = () => pendingInnerScrolls.forEach(({ turnEl, identity, saved }) => {
            applyCeoFeedNestedScrolls(turnEl, identity, saved);
        });
        if (typeof whenTraceHydrationSettled === "function") {
            whenTraceHydrationSettled().then(() => {
                if (S.ceoFeedAppliedViewState !== viewState) return;
                applyAll();
            });
        } else {
            const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (fn) => fn();
            raf(() => {
                applyAll();
                raf(applyAll);
            });
        }
    }
    restoreCeoFeedScroll(viewState);
}

function restoreCeoFeedScroll(viewState = null) {
    if (!viewState || !U || !U.ceoFeed) return;
    ceoFeedLastMutationAt = Date.now();
    if (viewState.atBottom) {
        scrollCeoFeedToBottom();
        return;
    }
    // 异步资源(图片/输出块)稍后撑开高度会改变几何：落位交给 hold，
    // 连续几帧高度稳定才收工，比固定补两帧 rAF 更稳。
    const target = {
        kind: "anchor",
        anchor: viewState.anchor || null,
        prevTop: Number(viewState.prevTop || 0),
        height: Number(viewState.height || 0),
    };
    applyCeoFeedViewportTarget(target);
    holdCeoFeedViewportTarget(target);
}
// ---- 阅读探针与不变量观测（只读）---------------------------------------------
// 「用户正在看的东西」在这里变成可读、可断言的量：视口上缘处那个元素的稳定路径，加它
// 在视口里的屏幕偏移。位置真值仍由上面那套车道决定；这里只在观测开启时采样，任何分支
// 都不写 scrollTop、不改跟随位、不挂还原目标——关掉观测时行为与现在逐字节一致。
const CEO_FEED_TRACE_MAX_ENTRIES = 400;
const ceoFeedScrollTraceState = { enabled: false, seq: 0, frame: 0, entries: [], notes: [] };

function ceoFeedTraceEnable(on = true) {
    ceoFeedScrollTraceState.enabled = !!on;
    if (!ceoFeedScrollTraceState.enabled) {
        ceoFeedScrollTraceState.entries = [];
        ceoFeedScrollTraceState.notes = [];
        ceoFeedScrollTraceState.frame = 0;
    }
    return ceoFeedScrollTraceState.enabled;
}

function ceoFeedTraceClear() {
    ceoFeedScrollTraceState.entries = [];
    ceoFeedScrollTraceState.notes = [];
    ceoFeedScrollTraceState.frame = 0;
    ceoFeedScrollTraceState.seq = 0;
}

function ceoFeedTraceNotes() {
    return ceoFeedScrollTraceState.notes.slice();
}

// 机制注记：落位为什么没写。只进 notes，不参与 pre/post 配对。
function ceoFeedTraceNote(kind = "", data = null) {
    if (!ceoFeedScrollTraceState.enabled) return;
    ceoFeedScrollTraceState.notes.push({
        frame: ceoFeedScrollTraceState.frame,
        kind: String(kind || ""),
        at: Date.now(),
        callSite: ceoFeedTraceCallSite(),
        data: data && typeof data === "object" ? data : null,
    });
    if (ceoFeedScrollTraceState.notes.length > CEO_FEED_TRACE_MAX_ENTRIES) {
        ceoFeedScrollTraceState.notes.splice(0, ceoFeedScrollTraceState.notes.length - CEO_FEED_TRACE_MAX_ENTRIES);
    }
}

function ceoFeedTraceEntries() {
    return ceoFeedScrollTraceState.entries.slice();
}

function ceoFeedProbeStableKey(el = null) {
    if (!el) return "";
    const dataset = el.dataset || {};
    return String(
        dataset.ceoKey || dataset.traceKey || dataset.roundKey || dataset.toolKey || dataset.toolCallId || ""
    ).trim();
}

function ceoFeedProbeNodeIdentity(el = null) {
    if (!el) return "";
    const dataset = el.dataset || {};
    const key = String(
        dataset.ceoKey || dataset.traceKey || dataset.roundKey || dataset.toolKey || dataset.toolCallId || ""
    ).trim();
    const tag = String(el.tagName || "").toLowerCase();
    if (key) return `${tag}[${key}]`;
    const parent = el.parentElement || null;
    const siblings = parent && parent.children ? Array.from(parent.children) : [];
    const index = siblings.indexOf(el);
    return `${tag}:${index < 0 ? "?" : index}`;
}

function ceoFeedProbePath(el = null, feed = null) {
    if (!el || !feed) return null;
    const path = [];
    let node = el;
    while (node && node !== feed) {
        path.unshift(ceoFeedProbeNodeIdentity(node));
        node = node.parentElement || null;
    }
    return node === feed ? path : null;
}

function ceoFeedProbeResolvePath(feed = null, path = []) {
    if (!feed || !Array.isArray(path) || !path.length) return null;
    let node = feed;
    for (const identity of path) {
        const children = node && node.children ? Array.from(node.children) : [];
        const next = children.find((child) => ceoFeedProbeNodeIdentity(child) === identity) || null;
        if (!next) return null;
        node = next;
    }
    return node === feed ? null : node;
}

function ceoFeedProbeScreenTop(el = null, feed = null) {
    if (!el || !feed
        || typeof el.getBoundingClientRect !== "function"
        || typeof feed.getBoundingClientRect !== "function") return null;
    return Number(el.getBoundingClientRect().top || 0) - Number(feed.getBoundingClientRect().top || 0);
}

// 视口上缘下的最深元素：整页重建之后「还是不是同一个东西」只有它看得见；回合级锚点
// 在同一回合内部长高时会判成没动。
function ceoFeedDeepProbe(feed = null) {
    if (!feed || typeof feed.getBoundingClientRect !== "function") return null;
    if (typeof document === "undefined" || typeof document.elementFromPoint !== "function") return null;
    if (typeof feed.contains !== "function") return null;
    const feedRect = feed.getBoundingClientRect();
    const left = Number(feedRect.left || 0);
    const width = Number(feedRect.width || 0);
    const top = Number(feedRect.top || 0);
    let el = null;
    // 视口上缘那一行先扫一遍：feed 自己的 padding 会让 elementFromPoint 落回 feed，
    // 那样路径为空、深层探针永远缺席。
    for (const y of [top + 4, top + 12, top + 28]) {
        for (let x = left + 8; x < left + width - 8; x += 24) {
            let hit = null;
            try {
                hit = document.elementFromPoint(x, y);
            } catch (error) {
                return null;
            }
            if (hit && hit !== feed && feed.contains(hit)) { el = hit; break; }
        }
        if (el) break;
    }
    if (!el) return null;
    // 探针停在最近的带稳定 key 的元素上：路径只跨结构容器，索引兜底不会在重建后指到
    // 另一条内容上（命中点本身常常是 p / img 这类没有 key 的节点）。
    let target = el;
    while (target && target !== feed && !ceoFeedProbeStableKey(target)) {
        target = target.parentElement || null;
    }
    if (!target || target === feed) return null;
    const key = ceoFeedProbeStableKey(target);
    if (!key) return null;
    const path = ceoFeedProbePath(target, feed);
    if (!path || !path.length) return null;
    return {
        path,
        key,
        screenTop: ceoFeedProbeScreenTop(target, feed),
        height: Number(target.getBoundingClientRect().height || 0),
        tag: String(target.tagName || "").toLowerCase(),
        hitTag: String(el.tagName || "").toLowerCase(),
    };
}

function ceoFeedReadingProbe(feed = U?.ceoFeed) {
    if (!feed) return null;
    const top = Math.max(0, Number(feed.scrollTop || 0));
    const anchor = ceoFeedNearScrollTop(feed, top);
    let anchorEl = null;
    if (anchor && anchor.key) {
        anchorEl = Array.from(feed.children || []).find((child) => ceoFeedElementDataKey(child) === anchor.key) || null;
    }
    return {
        top,
        height: Number(feed.scrollHeight || 0),
        clientHeight: Number(feed.clientHeight || 0),
        maxTop: ceoFeedMaxScrollTop(feed),
        follow: S.ceoFeedFollowLatest !== false,
        gestureRecent: Date.now() - ceoFeedUserScrollIntentAt < 1500,
        gestureAt: ceoFeedUserScrollIntentAt,
        anchor: anchor
            ? {
                key: String(anchor.key || ""),
                offsetInElement: Number(anchor.offsetInElement || 0),
                screenTop: ceoFeedProbeScreenTop(anchorEl, feed),
            }
            : null,
        deep: ceoFeedDeepProbe(feed),
    };
}

function ceoFeedTraceCallSite() {
    if (!ceoFeedScrollTraceState.enabled) return "";
    try {
        const frames = String(new Error().stack || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
        return frames.filter((line) => line.includes(".js:") && !line.includes("feed-view.js")).slice(0, 3).join(" | ") || "";
    } catch (error) {
        return "";
    }
}

function ceoFeedTraceRecord(frame = 0, phase = "") {
    if (!ceoFeedScrollTraceState.enabled || !frame) return;
    ceoFeedScrollTraceState.seq += 1;
    ceoFeedScrollTraceState.entries.push({
        seq: ceoFeedScrollTraceState.seq,
        frame,
        phase: String(phase || ""),
        at: Date.now(),
        callSite: ceoFeedTraceCallSite(),
        probe: ceoFeedReadingProbe(),
    });
    if (ceoFeedScrollTraceState.entries.length > CEO_FEED_TRACE_MAX_ENTRIES) {
        ceoFeedScrollTraceState.entries.splice(0, ceoFeedScrollTraceState.entries.length - CEO_FEED_TRACE_MAX_ENTRIES);
    }
}

function ceoFeedTraceBegin() {
    if (!ceoFeedScrollTraceState.enabled) return 0;
    ceoFeedScrollTraceState.frame += 1;
    const frame = ceoFeedScrollTraceState.frame;
    ceoFeedTraceRecord(frame, "pre");
    return frame;
}

function ceoFeedTraceEnd(frame = 0) {
    if (!ceoFeedScrollTraceState.enabled || !frame) return;
    ceoFeedTraceRecord(frame, "post");
}

// 挂起落位（rAF）收工之后再采一次：不变量要判的是「这一帧最终停在哪」，不是 finally
// 那一刻的中间态。
function ceoFeedTraceSample(phase = "settled", frame = ceoFeedScrollTraceState.frame) {
    if (!ceoFeedScrollTraceState.enabled || !frame) return;
    ceoFeedTraceRecord(frame, phase);
}

// 不变量：没有用户手势时，一帧 mutation 不得移动用户正在看的那个元素；跟随态的对应
// 不变量是「仍然贴底」。返回违规列表，空数组 = 这一帧守住了。
function ceoFeedScrollInvariantReport(entries = ceoFeedTraceEntries(), { tolerance = 2 } = {}) {
    const violations = [];
    const frames = new Map();
    (Array.isArray(entries) ? entries : []).forEach((entry) => {
        if (!entry || !entry.frame) return;
        const pair = frames.get(entry.frame) || { pre: null, last: null, all: [] };
        if (entry.phase === "pre") pair.pre = entry;
        pair.last = entry;
        pair.all.push(entry);
        frames.set(entry.frame, pair);
    });
    const feed = U?.ceoFeed;
    frames.forEach((pair, frame) => {
        const pre = pair.pre;
        const post = pair.last;
        if (!pre || !post || post === pre || !pre.probe || !post.probe) return;
        // 这一帧的跨度里只要来过手势，位置变化就分不清是程序还是操作员：不判。
        // 手势时间戳单调递增，首尾两格不等即说明跨度内落过手势——不看窗口是否还开着。
        const gestureInSpan = pair.all.some((entry) => entry.probe?.gestureRecent)
            || Number(pre.probe.gestureAt || 0) !== Number(post.probe.gestureAt || 0);
        if (gestureInSpan) return;
        const callSite = String(post.callSite || pre.callSite || "");
        if (pre.probe.follow) {
            const gap = Number(post.probe.maxTop || 0) - Number(post.probe.top || 0);
            if (gap > tolerance) {
                violations.push({ frame, kind: "follow-unpinned", callSite, gap, pre: pre.probe, post: post.probe });
            }
            return;
        }
        const deep = pre.probe.deep;
        if (deep && Array.isArray(deep.path) && deep.path.length) {
            const after = ceoFeedProbeResolvePath(feed, deep.path);
            if (!after || (deep.key && ceoFeedProbeStableKey(after) !== deep.key)) {
                violations.push({ frame, kind: "probe-lost", callSite, path: deep.path, key: deep.key || "", pre: pre.probe, post: post.probe });
                return;
            }
            const screenTop = ceoFeedProbeScreenTop(after, feed);
            const moved = screenTop === null ? null : screenTop - Number(deep.screenTop || 0);
            if (moved !== null && Math.abs(moved) > tolerance) {
                violations.push({ frame, kind: "probe-moved", callSite, moved, path: deep.path, pre: pre.probe, post: post.probe });
            }
            return;
        }
        const anchorBefore = pre.probe.anchor;
        if (!anchorBefore || !anchorBefore.key) return;
        const anchorAfter = post.probe.anchor;
        if (!anchorAfter || anchorAfter.key !== anchorBefore.key) {
            violations.push({ frame, kind: "anchor-lost", callSite, key: anchorBefore.key, pre: pre.probe, post: post.probe });
            return;
        }
        const moved = Number(anchorAfter.screenTop ?? 0) - Number(anchorBefore.screenTop ?? 0);
        if (Math.abs(moved) > tolerance) {
            violations.push({ frame, kind: "anchor-moved", callSite, moved, key: anchorBefore.key, pre: pre.probe, post: post.probe });
        }
    });
    return violations;
}
