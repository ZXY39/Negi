// 节点详情渲染：执行轨迹（回合/工具/参数/输出分页/复制）、消息投递、
// 派生评审、上下文与错误历史、模型重试提示。状态投影在 node-detail-store.js。

function taskNodeDisplayState(node, taskPaused = taskPauseDisplayActive()) {
    const status = String(node?.state || node?.status || "").trim().toLowerCase();
    if (taskPaused && !isTerminalTreeNodeStatus(status)) return "任务暂停";
    if (node?.is_paused) {
        const reason = String(node.pause_reason || "").trim() || "manual";
        // 暂停不再等于"子树也停了"的默认形态：显式单节点暂停会留下在跑的后代，
        // 徽章自己把这件事说出来，操作员不用点进详情才发现孩子在跑。
        const running = treeNormalizeInt(node?.subtree_running_count, 0);
        return running > 0 ? `\u5df2\u6682\u505c\uff08${reason}\uff09\u00b7\u5b50\u6811 ${running} \u5728\u8dd1` : `\u5df2\u6682\u505c\uff08${reason}\uff09`;
    }
    if (node?.pause_requested && !isTerminalTreeNodeStatus(status)) return "\u6682\u505c\u4e2d\uff08\u5f85\u751f\u6548\uff09";
    return String(node?.display_state || "").trim() || treeNodeStatusFallbackLabel(status);
}

function treeNodeStatusFallbackLabel(status) {
    const normalized = String(status || "").trim().toLowerCase();
    if (normalized === "success" || normalized === "failed") return normalized.toUpperCase();
    return "\u7b49\u5f85\u4e2d";
}

function singleLineNodeHeading(node) {
    const raw = repairAcceptanceTitle(String(node?.goal || node?.fullTitle || node?.title || node?.node_id || "Node"));
    return raw
        .replace(/\r\n|\r|\n/g, " ")
        .replace(/\s+/g, " ")
        .trim() || "Node";
}

function compactNodeHeading(node, maxChars = 72) {
    const singleLine = singleLineNodeHeading(node);
    const chars = Array.from(singleLine);
    if (chars.length <= maxChars) return singleLine;
    return `${chars.slice(0, maxChars).join("")}...`;
}

function formatNodeDetailHeading(node, { maxChars = 72, compact = true } = {}) {
    const nodeId = String(node?.node_id || "").trim();
    const heading = compact ? compactNodeHeading(node, maxChars) : singleLineNodeHeading(node);
    if (!nodeId) return compact ? `Node: ${heading}` : heading;
    if (!heading || heading === nodeId) return nodeId;
    return `${nodeId} | ${heading}`;
}

function renderTraceStep({ traceKey = "", title, status = "info", statusLabel = "", open = false, bodyHtml = "", showRuntime = true, showStatus = true, extraClass = "", leadHtml = "", sideHtml = "", turnText = "", bare = false }) {
    if (bare) {
        return `
        <div class="task-trace-step task-trace-step--bare" data-trace-key="${esc(traceKey)}">${bodyHtml}</div>
    `;
    }
    const classes = ["interaction-step", "task-trace-step", esc(status)];
    const normalizedExtraClass = String(extraClass || "").trim();
    if (normalizedExtraClass) classes.push(esc(normalizedExtraClass));
    // 模型中途输出：折叠时摘要行只占一行向右溢出；展开后在原位换成 Markdown 渲染，
    // 仍是同一个固定高度滚动框，体内不重复一遍正文。
    const assistantText = String(turnText || "").trim();
    if (assistantText) classes.push("task-trace-step--turn-text");
    // 渲染器住在 app bundle，节点详情/前门共用；单测沙箱里没有它时退回纯文本。
    const assistantMarkup = assistantText
        ? `<span class="task-trace-turn-plain">${esc(title)}</span>` +
          `<span class="task-trace-turn-md markdown-content">${typeof renderMarkdown === "function" ? renderMarkdown(assistantText) : esc(assistantText)}</span>`
        : esc(title);
    const bodyContent = bodyHtml;
    const sideParts = [];
    if (showRuntime) sideParts.push('<span class="task-trace-runtime" hidden></span>');
    if (showStatus && !assistantText) {
        const label = String(statusLabel || "").trim() || traceStatusLabel(status);
        sideParts.push(`<span class="interaction-step-status">${esc(label)}</span>`);
    }
    if (String(sideHtml || "").trim()) sideParts.push(sideHtml);
    // 中途正文行最左侧的展开钮：折叠时朝右，展开后转 90° 朝下。箭头用对称的 SVG 折线，
    // 墨迹中心与盒子中心重合——展开旋转绕的是圆心，不会像「>」或 CSS 折角那样转出偏心。
    const turnToggle = assistantText
        ? `<span class="task-trace-turn-toggle" aria-hidden="true">
                <svg viewBox="0 0 16 16" width="16" height="16" focusable="false"><path d="M6 4 L10 8 L6 12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
            </span>`
        : "";
    return `
        <details class="${classes.join(" ")}" data-trace-key="${esc(traceKey)}" data-default-open="${open ? "true" : "false"}"${open ? " open" : ""}>
            <summary class="task-trace-summary">
                ${turnToggle}
                <span class="interaction-step-lead">
                    ${leadHtml}
                    <span class="interaction-step-title"${assistantText ? ` title="${esc(assistantText)}"` : ""}>${assistantMarkup}</span>
                </span>
                <span class="interaction-step-side">
                    ${sideParts.join("")}
                </span>
            </summary>
            <div class="task-trace-body">${bodyContent}</div>
        </details>
    `;
}

function resolveTraceStepOpenState(step, state, index) {
    if (!state || typeof state !== "object") return !!step.open;
    const traceItems = Array.isArray(state.traceItems) ? state.traceItems : [];
    const stepKey = String(step.traceKey || "").trim();
    if (stepKey) {
        const keyed = traceItems.find((item) => String(item?.key || "").trim() === stepKey);
        if (keyed && typeof keyed.open === "boolean") return keyed.open;
    }
    const stepTitle = String(step.title || "").trim();
    if (stepTitle) {
        const titled = traceItems.find((item) => String(item?.title || "").trim() === stepTitle);
        if (titled && typeof titled.open === "boolean") return titled.open;
    }
    if (typeof traceItems[index]?.open === "boolean") return traceItems[index].open;
    return !!step.open;
}

function renderTraceMessage(value, emptyText = "暂无内容") {
    const text = String(value || "").trim() || emptyText;
    return `
        <div class="task-trace-field">
            <div class="code-block task-trace-code">${esc(text)}</div>
        </div>
    `;
}

function buildExecutionRoundToolKey(round, step, toolIndex) {
    const roundKey = String(round?.round_id || round?.round_index || "round").trim() || "round";
    const stepKey = String(step?.tool_call_id || toolIndex).trim() || String(toolIndex);
    return `${roundKey}:tool:${stepKey}`;
}

function contextLoadIconName(kind) {
    return typeof ceoContextLoadNoticeIconName === "function" ? ceoContextLoadNoticeIconName(kind) : "";
}

function contextLoadBodyFromStep(step) {
    const text = String(step?.output_text || "").trim();
    if (!text.startsWith("{")) return "";
    let parsed = null;
    try {
        parsed = JSON.parse(text);
    } catch {
        return "";
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed) || parsed.ok !== true) return "";
    return String(parsed.content || "").trim();
}

// memory_update 的成功回执只有 request_id / status，模型提交的记忆原文在入参 content 里。
// 「更新记忆」展开读的是那份原文；回执对操作员没有信息量，解析不出才退回输出车道。
function memoryRequestBodyFromStep(step) {
    const raw = String(step?.arguments_full || step?.arguments_text || step?.arguments_preview || "").trim();
    if (!raw) return "";
    let parsed = null;
    try {
        parsed = JSON.parse(raw);
    } catch {
        // 实时提示串/截断摘要不是合法 JSON：读不出就退回输出车道。
        return "";
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return "";
    return String(parsed.content || "").trim();
}

// 上下文加载器按「加载 skill / 加载 tool + 风险度配色」呈现；失败轮保留原始工具名与参数车道，
// 否则错误正文会被当成空正文。哪个名字算加载器、风险度怎么取，都复用会话提醒那一份判定。
// 冲动投递（未水合工具被直接调用）那一行的 tool_name 是目标工具本身，契约由它交回，
// 所以也按同一张「加载 tool」卡片画，目标名从 tool_name 直接取。














// 消息状态标签的唯一映射：分发链路上的每一档都从这里出，前端不再各自写字面量。
// received/frozen 是投递前的视图层投影（后端 message_list 直接给这两档），
// pending/consumed/merged 是既有三态，判定源仍是后端账本；merged 在消息行上
// 与 consumed 同显示「已消费」（内容是否已并入由账本表达，不再分两个词）。
// 原始账本 token（delivered 等）一律不得作为标签外泄，未知值走中性「待确认」。
const MESSAGE_STATUS_LABELS = {
    received: "已接收",
    frozen: "已冻结待释放",
    pending: "待处理",
    consumed: "已消费",
    merged: "已消费",
    skipped: "未下发",
};



// 「请求中」的判据与树徽标同源（isModelRequestInFlightFrame），不另立第二套：
// 同一个标记在两处给出不同结论，正是操作员判断"到底卡在哪"时最致命的误导。


// 分发结果三态映射：不再向前端暴露原始账本状态文本（delivered/consumed），
// 统一成语义标签 + lucide 图标；判定源是后端账本（status + merged_at），前端不做推断。











// 消息列表标题右侧的定向通知输入框：可用状态跟随当前选中节点
//（验收节点/终态节点/已结束任务不可作为定向目标，与后端校验一致）。
// —— 定向通知发送后的局部 settle 轮询 ——
// 分发链路（epoch 排队 → 分发节点决策回合 → 投递记账）是异步的，提交后新消息
// 不会立刻出现在 message_list。这里以固定间隔打目标节点的消息窄口
// （`GET …/nodes/{id}/messages`，只回两份消息列表），一旦
// 消息落表即局部刷新节点详情；超时（分发失败等）静默退出，由 WS task.node.patch
// 与手动刷新兜底。轮询只更新缓存与当前选中节点的渲染，不动全局视图。
const TASK_NOTICE_SETTLE_INTERVAL_MS = 2500;
const TASK_NOTICE_SETTLE_TIMEOUT_MS = 90000;
// 分发进行中不能按 90 秒收窗：一次根目标分发的排空+控制回合可以跑到 9 分钟以上，
// 固定窗口会让条目在消息真正落地前被丢弃，此后只剩手动刷新。
// 分发窗口已随 epoch 删除，不再有额外的长宽容上限。








const traceCopyFlashTimers = new WeakMap();














// 轮次下拉框的稳定身份：整树重绘时 shell.dataset.selectId 由它派生，
// 展开状态才能被 restoreOpenResourceSelect 认回来。
// 分发/分发失败期间被冻结（受影响）的节点集合：以 blocked 快照与目标节点
// 为种子，沿当前快照展开各自整棵子树。连线仅在这些节点之间染成分发色；
// epoch 完成（通知被消费/处理）后 distribution UI 退出，集合不再生效。
// 节点终态口径与后端 `main/types.py` 的 NodeStatus 一致（in_progress | success | failed）。
const TREE_TERMINAL_STATUSES = new Set(["success", "failed"]);

// 分发横幅的聚合读数：分母取应冻集中**仍非终态**的节点（blocked_node_ids 是 epoch 创建时的
// 快照，会残留已经跑完的分支），分子取排空账本与该集合的**交集**（账本可能残留已不在应冻集的
// 节点，取交集才不会分子超分母）。树里查不到任何节点状态时退回快照口径，不猜。
// 分子语义上是下界：未经检查点停住的节点不入账，所以这行只能读成「至少这些已经停了」，
// 不是精确进度条。合同见 docs/architecture/runtime-overview.md「frontdoor 与任务运行时的关系」。
// 在当前任务树快照中按节点 ID 或 goal 关键词搜索，返回按匹配度排序的候选节点
// 将已渲染的节点居中到树视口正中，并触发一次性放大脉冲动画；节点不在树中时返回 false
// renderTree 重建 DOM 后，若仍处在上次定位的高亮窗口期内，为新节点元素补挂放大动画；
// 用负 animation-delay 让动画从当前相位继续，避免频繁重渲染时动画反复从头播放
// 从目标节点向上找最近的、当前已在树中渲染的祖先节点 ID（目标本身已确认不可见时使用）
// 展开目标节点的所有祖先后定位该节点；给定 scale 时先固定缩放再居中。
// 祖先按目标所在轮次拉取子树（缺省会拉最新轮次，可能把旧轮节点移出快照）。
// 返回 Promise<{ located, reason?, fallbackNodeId? }>：
// - located=true 表示目标节点已居中；
// - located=false 且带 fallbackNodeId 表示目标当前不可见，已居中其最近可见祖先。
const RECOVERY_NOTICE_DISMISSALS_STORAGE_KEY = "g3ku.taskRecoveryNotice.dismissed.v1";






const TASK_NODE_MODEL_RETRY_LIVE_STATES = new Set(["retrying", "waiting_upstream"]);











// 抽屉的状态行与树徽标同源：task.live.patch 只重绘树、不重拉节点详情，
// 否则选中节点自己的标签会停在打开抽屉那一刻。
let treeVisualRefreshRaf = 0;

// memory_note 的成功返回有两种形状：单条直接回 note 正文，refs 批量回
// `{notes, errors}`。行标题是「note 名：正文首行」（首行为 Markdown 标题或
// 触发摘要句）；单条读取的 note 名从入参 ref 取，批量读取的 key 就是请求的 ref。
// 句柄形状的 ref 先原样显示，面板展开时再批量换回实名（见 hydrateNoteReadNames）。
function noteReadEntry(bodyText, noteRef = "") {
    const body = String(bodyText || "").trim();
    const firstLine = body.split(/\r?\n/).map((line) => line.trim()).find(Boolean) || "";
    const heading = firstLine.match(/^#+\s+(.+)$/);
    const title = (heading ? heading[1] : firstLine).trim();
    const ref = String(noteRef || "").trim();
    const label = ref && title ? `${ref}：${title}` : (ref || title);
    return { ref, title, label, body, failed: false };
}

// 单条读取的结果正文里没有 note 名，名字只在入参上：整份 JSON 直接解析，
// 摘要档的压缩入参退到宽松提取（ref 是第一个键，截断也通常还在）。
function noteRequestedRef(step) {
    const raw = String(step?.arguments_text || "").trim();
    if (!raw) return "";
    try {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
            const ref = String(parsed.ref || "").trim();
            if (ref) return ref;
        }
    } catch {
        // 压缩摘要不是合法 JSON：走下面的键值提取。
    }
    const match = raw.match(/\bref"?\s*[:=]\s*"?([A-Za-z0-9_.\-/]+)/);
    return String(match?.[1] || "").trim();
}

// 一份正文 → 若干行：`{notes, errors}` 批量形状按 key 逐行铺，单条正文原样成一行。
function noteReadEntriesFromText(text, noteRef = "") {
    const raw = String(text || "").trim();
    if (!raw) return [];
    let payload = null;
    if (raw.startsWith("{")) {
        try {
            payload = JSON.parse(raw);
        } catch {
            // 截断的批量 JSON（老摘要档的预览）解析不了：退回输出车道，别把半截 JSON 当名字。
            return [];
        }
    }
    const notes = payload && typeof payload === "object" && !Array.isArray(payload) ? payload.notes : null;
    if (!notes || typeof notes !== "object" || Array.isArray(notes)) {
        return [noteReadEntry(raw, noteRef)];
    }
    const entries = Object.entries(notes).map(([ref, body]) => noteReadEntry(body, ref));
    const errors = payload.errors && typeof payload.errors === "object" && !Array.isArray(payload.errors)
        ? payload.errors
        : {};
    Object.entries(errors).forEach(([ref, message]) => {
        const noteRef = String(ref || "").trim();
        entries.push({
            ref: noteRef,
            title: "",
            label: noteRef || "未命名 note",
            body: String(message || "").trim() || "读取失败",
            failed: true,
        });
    });
    return entries;
}

// `reuse_args` 批量执行把 N 份结果聚成**一个** tool_result（g3ku/runtime/tool_impulse.py
// `aggregate_reuse_results`）：`{ok, tool, executed, failed, items:[{index, args_digest,
// ok, result|error}]}`。逐份正文在 items[].result 里——不拆这一层，面板印的就是信封本身。
// 判据收紧到"每一项都带布尔 ok 与 result/error 文本"，普通 note 正文撞不上这个形状。
function reuseAggregateItems(payload) {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return null;
    const items = payload.items;
    if (!Array.isArray(items) || !items.length) return null;
    const shaped = items.every((item) => (
        item && typeof item === "object" && !Array.isArray(item)
        && typeof item.ok === "boolean"
        && (typeof item.result === "string" || typeof item.error === "string")
    ));
    return shaped ? items : null;
}

function noteReadEntriesFromStep(step) {
    const raw = String(step?.output_text || "").trim();
    if (!raw) return [];
    const requestedRef = noteRequestedRef(step);
    let payload = null;
    if (raw.startsWith("{")) {
        try {
            payload = JSON.parse(raw);
        } catch {
            // 截断的批量 JSON（老摘要档的预览）解析不了：退回输出车道，别把半截 JSON 当名字。
            return [];
        }
    }
    const aggregated = reuseAggregateItems(payload);
    if (!aggregated) return noteReadEntriesFromText(raw, requestedRef);
    // 批内逐份各自成行：成功的那份按自己的形状再解一层，失败的那份按失败行画。
    return aggregated.flatMap((item) => (
        typeof item.result === "string"
            ? noteReadEntriesFromText(item.result, requestedRef)
            : [{
                ref: requestedRef,
                title: "",
                label: requestedRef || "未命名 note",
                body: String(item.error || "").trim() || "读取失败",
                failed: true,
            }]
    ));
}

function contextLoadDisplayFor(step) {
    if (typeof ceoContextLoaderKind !== "function") return null;
    const toolName = String(step?.tool_name || "").trim();
    const contractDelivery = String(step?.contract_delivery || "").trim();
    const kind = contractDelivery ? "tool" : ceoContextLoaderKind(toolName);
    if (!kind) return null;
    if (CONTEXT_LOAD_HIDDEN_STATUSES.has(String(step?.status || "").trim().toLowerCase())) return null;
    let targetId = contractDelivery ? toolName : "";
    if (!targetId && typeof extractCeoContextLoadTarget === "function") {
        const targetTexts = kind === "note"
            ? [step?.arguments_text, step?.output_text]
            : [step?.output_text, step?.arguments_text];
        targetId = targetTexts
            .map((raw) => String(extractCeoContextLoadTarget(toolName, String(raw || "")) || "").trim())
            .find(Boolean) || "";
    }
    const baseTitle = CONTEXT_LOAD_TITLES[kind] || "加载内容";
    return {
        kind,
        targetId,
        noteEntries: kind === "note" ? noteReadEntriesFromStep(step) : null,
        riskLevel: typeof resolveCeoContextLoadNoticeRiskLevel === "function"
            ? resolveCeoContextLoadNoticeRiskLevel(kind, targetId)
            : "medium",
        iconName: contextLoadIconName(kind),
        // 句柄/note id 不进标题：读 note 统一叫「读取记忆」，其它加载器也只写动作名。
        title: baseTitle,
        body: kind === "memory"
            ? (memoryRequestBodyFromStep(step) || contextLoadBodyFromStep(step))
            : contextLoadBodyFromStep(step),
    };
}

function renderContextLoadIcon(contextLoad) {
    if (!contextLoad?.iconName) return "";
    return `<span class="context-load-icon risk-${esc(contextLoad.riskLevel)}" aria-hidden="true"><i data-lucide="${esc(contextLoad.iconName)}"></i></span>`;
}

function traceHasContextLoadStep(trace) {
    const steps = [];
    (Array.isArray(trace?.turns) ? trace.turns : []).forEach((turn) => {
        steps.push(...(Array.isArray(turn?.tools) ? turn.tools : []));
    });
    steps.push(...(Array.isArray(trace?.tool_steps) ? trace.tool_steps : []));
    return steps.some((step) => !!contextLoadDisplayFor(step));
}

// 「读取记忆」面板：行标题是「note 名：正文首行」；点整行展开，展开体右上角
// 放复制按钮（贴着正文上沿、无外圈），列表行本身不带任何常驻控件。
function renderNoteReadList(entries) {
    const rows = entries.map((entry) => {
        const noteRef = String(entry.ref || "").trim();
        const refAttr = noteRef ? ` data-note-ref="${esc(noteRef)}"` : "";
        const titleAttr = entry.title ? ` data-note-title="${esc(entry.title)}"` : "";
        const bodyText = String(entry.body || "");
        // note 正文本身就是 Markdown：面板内按 Markdown 排版，复制仍拿原文
        // （渲染丢掉的 `##`、`**` 不能在复制时一起丢）。读取失败的行不是正文，
        // 原样印出错误信息即可，别把 `**Error**` 渲染成一段排版。
        const bodyHtml = entry.failed || !bodyText.trim() || typeof renderMarkdown !== "function"
            ? `<div class="code-block task-trace-code" data-empty-text="暂无内容">${esc(bodyText)}</div>`
            : `<div class="task-trace-note-markdown markdown-content" data-copy-text="${esc(bodyText)}" data-empty-text="暂无内容">${renderMarkdown(bodyText)}</div>`;
        return `
        <div class="task-trace-field task-trace-note-item${entry.failed ? " is-error" : ""}">
            <details class="task-trace-note-details"${refAttr}>
                <summary class="task-trace-note-summary">
                    <span class="task-trace-note-name"${refAttr}${titleAttr} title="${esc(entry.label)}">${esc(entry.label)}</span>
                </summary>
                <div class="task-trace-note-body">
                    ${entry.failed ? "" : '<button type="button" class="task-trace-copy task-trace-note-copy" aria-label="复制 note 内容" title="复制 note 内容"><i data-lucide="copy"></i></button>'}
                    ${bodyHtml}
                </div>
            </details>
        </div>
    `;
    }).join("");
    return `<div class="task-trace-note-list">${rows}</div>`;
}

// note 行的展开态账本：面板整段重写与详情列表换代都会把 <details> 换成新节点，open 随之归零。
// 身份优先按 note ref 认（同一批里同一个 ref 可能出现多次，再叠一个出现序号），无 ref 的行退到行序。
// 还原只搬用户放下的位置，不替用户开没点过的行。
function noteReadRowKeys(root) {
    const occurrences = new Map();
    return Array.from(root?.querySelectorAll?.(".task-trace-note-details") || []).map((details, index) => {
        const ref = String(details?.dataset?.noteRef || "").trim();
        const base = ref ? `ref:${ref}` : `index:${index}`;
        const seen = occurrences.get(base) || 0;
        occurrences.set(base, seen + 1);
        return { details, key: `${base}#${seen}` };
    });
}

function captureNoteReadOpenKeys(root) {
    return noteReadRowKeys(root).filter(({ details }) => details?.open === true).map(({ key }) => key);
}

function applyNoteReadOpenKeys(root, keys) {
    if (!Array.isArray(keys) || !keys.length) return 0;
    const wanted = new Set(keys.map((key) => String(key || "").trim()).filter(Boolean));
    let applied = 0;
    noteReadRowKeys(root).forEach(({ details, key }) => {
        if (!details || details.open === true || !wanted.has(key)) return;
        details.open = true;
        applied += 1;
    });
    return applied;
}

// 句柄 → 实名的会话内缓存：同一份 note 在多次展开/重建里只解析一次。
const NOTE_NAME_RESOLVE_CACHE = new Map();
const NOTE_NAME_RESOLVE_INFLIGHT = new Set();

function applyResolvedNoteName(span, resolvedName) {
    const title = String(span.dataset.noteTitle || "").trim();
    const label = resolvedName && title ? `${resolvedName}：${title}` : (resolvedName || title || span.textContent);
    span.textContent = label;
    span.title = label;
}

// 面板展开时补全行标题：常驻块给模型的是不带主题的句柄，列表要显示 note 名。
// 解析按所在会话的记忆域走（轨迹根上的 data-note-session-key），失败保留原句柄。
function hydrateNoteReadNames(root) {
    if (!(root instanceof HTMLElement)) return;
    if (typeof ApiClient === "undefined" || typeof ApiClient.resolveMemoryNoteNames !== "function") return;
    const spans = Array.from(root.querySelectorAll(".task-trace-note-name[data-note-ref]"));
    if (!spans.length) return;
    const pending = [];
    spans.forEach((span) => {
        if (!(span instanceof HTMLElement)) return;
        const ref = String(span.dataset.noteRef || "").trim();
        if (!ref || !/^[nc][0-9a-f]{5}$/.test(ref)) return;
        const cached = NOTE_NAME_RESOLVE_CACHE.get(ref);
        if (cached !== undefined) {
            if (cached && cached !== ref) applyResolvedNoteName(span, cached);
            return;
        }
        pending.push({ span, ref });
    });
    const refs = [...new Set(pending.map((item) => item.ref))].filter((ref) => !NOTE_NAME_RESOLVE_INFLIGHT.has(ref));
    if (!refs.length) return;
    refs.forEach((ref) => NOTE_NAME_RESOLVE_INFLIGHT.add(ref));
    const sessionHost = typeof root.closest === "function" ? root.closest("[data-note-session-key]") : null;
    const sessionKey = String(sessionHost?.dataset?.noteSessionKey || "").trim();
    void ApiClient.resolveMemoryNoteNames(refs, { sessionKey })
        .then((names) => {
            refs.forEach((ref) => {
                const resolved = String(names?.[ref] || "").trim() || ref;
                NOTE_NAME_RESOLVE_CACHE.set(ref, resolved);
            });
            pending.forEach(({ span, ref }) => {
                const resolved = NOTE_NAME_RESOLVE_CACHE.get(ref);
                if (resolved && resolved !== ref) applyResolvedNoteName(span, resolved);
            });
        })
        .catch(() => null)
        .finally(() => {
            refs.forEach((ref) => NOTE_NAME_RESOLVE_INFLIGHT.delete(ref));
        });
}

function renderContextLoadBodyField(contextLoad, step) {
    if (contextLoad.kind === "note" && Array.isArray(contextLoad.noteEntries) && contextLoad.noteEntries.length) {
        return renderNoteReadList(contextLoad.noteEntries);
    }
    if (contextLoad.body) {
        return renderTraceField("内容", contextLoad.body, "暂无内容", { copyable: true });
    }
    if (String(step?.status || "").trim().toLowerCase() === "running") {
        return renderTraceOutputField("内容", "", "", "等待内容加载...", { decodeEscapes: true, copyable: true });
    }
    // 正文解不出来（例如结果被外置成信封）时退回输出车道，让 output_ref 水合继续工作。
    return renderTraceOutputField(
        "内容",
        step?.output_text,
        step?.output_ref,
        "暂无内容",
        { decodeEscapes: true, copyable: true },
    );
}

// 工具卡左侧那颗图标：成功 √、失败 ！、在跑转圈。位置就是「加载 tool / 加载 skill」
// 放类型图标的那一格，右侧那条状态药丸因此不再需要。
function traceToolStatusIconName(status) {
    const normalized = String(status || "").trim().toLowerCase();
    if (normalized === "success") return "check";
    if (normalized === "error") return "alert-circle";
    if (normalized === "paused") return "pause";
    // 收尾了却没拿到终态帧：这一行不是"在跑"，是"没跑完就没了"。它必须和
    // running 画成两个东西，否则脏数据与真在飞在界面上分不开。
    if (normalized === "interrupted") return "alert-circle";
    if (normalized === "background" || normalized === "background_running") return "clock-3";
    if (normalized === "running" || normalized === "queued") return "loader";
    return "";
}

function renderTraceToolStatusIcon(status) {
    const normalized = String(status || "").trim().toLowerCase();
    const name = traceToolStatusIconName(status);
    if (!name) return "";
    const tone = normalized === "interrupted"
        ? "is-interrupted"
        : name === "check"
            ? "is-success"
            : name === "alert-circle"
                ? "is-error"
                : name === "pause"
                    ? "is-paused"
                    : "is-running";
    return `<span class="tool-status-icon ${tone}" aria-hidden="true"><i data-lucide="${name}"></i></span>`;
}

// exec 的 purpose 是模型自己写的一句话动机，比工具名更能说明这一跳在干什么，
// 所以带 purpose 时标题只画这一句（不带 `exec:` 前缀），并且完整读出（见 CSS 里 .has-purpose 那格）。
// 入参有三种档：账本存的整份 JSON、被压平截断的摘要 preview、实时帧那条
// `exec (k=v, ...)` 提示串（不带引号，purpose 也常被 48 字上限砍掉——那一档由
// tool_start 事件的 tool_purpose 字段兜）。前两档都能在这里取到。
// purpose 按 schema 是"一句话"，但模型可能塞进换行；标题是一行读物，压成单空格。
function normalizeToolPurposeText(value) {
    return String(value ?? "").replace(/\s+/g, " ").trim();
}

function execPurposeFromStep(step) {
    if (String(step?.tool_name || "").trim() !== "exec") return "";
    // 节点详情归一化会把缺省的 arguments_full 补成空串：空串是"这一档没有"，
    // 必须回退到 arguments_text，否则标题会退回裸工具名（参数面板用的是 `||`）。
    const raw = String(step?.arguments_full || step?.arguments_text || "");
    if (!raw.trim()) return "";
    try {
        const parsed = JSON.parse(raw);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
            return normalizeToolPurposeText(parsed.purpose);
        }
    } catch (_error) {
        // 不是整份 JSON：落到下面的宽松提取，摘要档把换行压平后仍是同一形状。
    }
    const match = raw.match(/"purpose"\s*:\s*"((?:[^"\\]|\\.)*)"/);
    if (!match) return "";
    return normalizeToolPurposeText(
        match[1].replace(/\\(.)/g, (_all, escaped) => (escaped === "n" ? " " : escaped)),
    );
}

function toolArgumentsObject(step) {
    // 同 execPurposeFromStep：arguments_full 可能是归一化补出来的空串，空串要回退。
    const rawValue = step?.arguments_full || step?.arguments_text;
    if (rawValue && typeof rawValue === "object") return rawValue;
    const raw = String(rawValue || "").trim();
    if (!raw) return null;
    try {
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === "object" ? parsed : null;
    } catch (error) {
        return null;
    }
}

// 参数被截断时仍尽量把 path/paths 抠出来：标题要显示真实扩展名，不能退回裸工具名。
function looseArgumentString(step, keys = []) {
    const raw = String(step?.arguments_full || step?.arguments_text || "");
    for (const key of keys) {
        const match = raw.match(new RegExp(`"${key}"\\s*:\\s*(?:\\[\\s*)?\"((?:[^\"\\\\]|\\\\.)*)\"`));
        if (match) return match[1].replace(/\\(.)/g, "$1").trim();
    }
    return "";
}

function toolArgumentPath(step, keys = ["path"]) {
    const direct = String(step?.arguments_path || "").trim();
    if (direct) return direct;
    const args = toolArgumentsObject(step);
    if (args) {
        for (const key of keys) {
            const value = args[key];
            if (Array.isArray(value)) {
                const first = value.find((item) => typeof item === "string" && item.trim());
                if (first) return first.trim();
            } else if (typeof value === "string" && value.trim()) {
                return value.trim();
            }
        }
    }
    return looseArgumentString(step, keys);
}

// 复制/移动的参数是 operations=[{source, destination}]，标题要按真实扩展名说话就得
// 下钻一层：参数被截断时这里返回空，标题退回「复制文件」而不是裸工具名。
function fileOperationPath(step) {
    const args = toolArgumentsObject(step);
    const operations = Array.isArray(args?.operations) ? args.operations : [];
    for (const operation of operations) {
        if (typeof operation === "string" && operation.trim()) return operation.trim();
        if (!operation || typeof operation !== "object") continue;
        const source = String(operation.source || "").trim();
        if (source) return source;
        const destination = String(operation.destination || "").trim();
        if (destination) return destination;
    }
    return "";
}

function fileExtensionLabel(path = "") {
    const base = String(path || "").split(/[\\/]/).pop() || "";
    const dot = base.lastIndexOf(".");
    if (dot <= 0 || dot === base.length - 1) return "";
    // 只留后缀、全大写：标题里写「写入 PY 文件」，不再带那个像分隔符的点。
    return base.slice(dot + 1).toUpperCase();
}

function fileActionTitle(verb, path = "") {
    const extension = fileExtensionLabel(path);
    return extension ? `${verb} ${extension} 文件` : `${verb}文件`;
}

function contentOpenTarget(step) {
    const parsed = toolArgumentsObject(step) || {};
    const path = String(parsed.path || "").trim()
        || String(step?.arguments_path || "").trim()
        || toolArgumentPath(step, ["path"]);
    const ref = String(parsed.ref || "").trim() || looseArgumentString(step, ["ref"]);
    if (!path && !ref) return null;
    const numberOrZero = (value) => {
        const number = Number(value);
        return Number.isFinite(number) && number > 0 ? Math.floor(number) : 0;
    };
    return {
        path,
        ref,
        startLine: numberOrZero(parsed.start_line),
        endLine: numberOrZero(parsed.end_line),
        startChar: numberOrZero(parsed.start_char),
        endChar: numberOrZero(parsed.end_char),
    };
}

// content_open 的标题别再裸奔工具名：按参数里的真实扩展名说「打开 .md 文件」。
function contentOpenDisplayTitle(step) {
    if (String(step?.tool_name || "").trim() !== "content_open") return "";
    const target = contentOpenTarget(step);
    if (!target) return "打开文件";
    if (!target.path && target.ref) return "打开引用内容";
    return fileActionTitle("打开", target.path);
}

// 实时帧的 arguments_path 是开跑那一帧才带的；工具收尾帧、摘要档与账本接手那一段
// 可能只剩截断提示（`filesystem_write (path=C:\..., content=...)`）。按 tool_call_id
// 记住见过的真实路径，标题就不用等刷新才恢复扩展名。
const TRACE_TOOL_PATH_BY_CALL_ID = new Map();
const TRACE_TOOL_PATH_CACHE_LIMIT = 400;

function rememberTraceToolArgumentsPath(toolCallId, path) {
    const key = String(toolCallId || "").trim();
    const value = String(path || "").trim();
    if (!key || !value) return;
    TRACE_TOOL_PATH_BY_CALL_ID.set(key, value);
    // 只服务当前页面的补位：超量丢最早的一条，别让 Map 随长会话无限长。
    while (TRACE_TOOL_PATH_BY_CALL_ID.size > TRACE_TOOL_PATH_CACHE_LIMIT) {
        const oldest = TRACE_TOOL_PATH_BY_CALL_ID.keys().next().value;
        TRACE_TOOL_PATH_BY_CALL_ID.delete(oldest);
    }
}

function traceToolPath(step, keys = ["path"]) {
    const direct = toolArgumentPath(step, keys);
    if (direct) return direct;
    const callId = String(step?.tool_call_id || "").trim();
    return callId ? (TRACE_TOOL_PATH_BY_CALL_ID.get(callId) || "") : "";
}

// 工具类型图标 + 人话标题：文件类工具一律一个独有图标 + 动词，标题带真实扩展名，
// 不再各自退回 bare 工具名（content_open 看、edit 编辑、write 写、delete 删、
// copy 复制、move 移动、stat 量、propose_patch 提议修改）。
function toolKindDisplay(step) {
    const name = String(step?.tool_name || "").trim();
    if (name === "content_open") {
        return { icon: "eye", title: contentOpenDisplayTitle(step) };
    }
    if (name === "filesystem_edit") {
        return { icon: "pencil", title: fileActionTitle("编辑", traceToolPath(step, ["path"])) };
    }
    if (name === "filesystem_write") {
        return { icon: "file-pen", title: fileActionTitle("写入", traceToolPath(step, ["path"])) };
    }
    if (name === "filesystem_delete") {
        return { icon: "trash-2", title: fileActionTitle("删除", traceToolPath(step, ["paths", "path"])) };
    }
    if (name === "filesystem_copy") {
        return { icon: "copy", title: fileOperationActionTitle("复制", step) };
    }
    if (name === "filesystem_move") {
        return { icon: "move", title: fileOperationActionTitle("移动", step) };
    }
    if (name === "filesystem_stat") {
        const extension = fileExtensionLabel(traceToolPath(step, ["paths", "path"]));
        return { icon: "file-search", title: extension ? `查看 ${extension} 信息` : "查看文件信息" };
    }
    if (name === "filesystem_propose_patch") {
        return { icon: "file-diff", title: fileActionTitle("提议修改", traceToolPath(step, ["path"])) };
    }
    return null;
}

function fileOperationActionTitle(verb, step) {
    const path = toolArgumentPath(step, ["path"]) || fileOperationPath(step) || traceToolPath(step, ["path"]);
    return fileActionTitle(verb, path);
}

// 参数框里那行 `"path": "..."` 的右边挂一颗查看钮：不再另起一块「文件」字段，
// 路径只出现一次，打开入口就贴在路径后面。
function tracePathButtonHtml(path, target = {}) {
    const value = String(path || "").trim();
    if (!value) return "";
    const href = String(target.href || "").trim()
        || (typeof ceoLocalFilePathHref === "function" ? ceoLocalFilePathHref(value) : "");
    if (!href) return "";
    const name = value.split(/[\\/]/).pop() || value;
    const rangeAttrs = [
        target.startLine ? ` data-read-start-line="${target.startLine}"` : "",
        target.endLine ? ` data-read-end-line="${target.endLine}"` : "",
        target.startChar ? ` data-read-start-char="${target.startChar}"` : "",
        target.endChar ? ` data-read-end-char="${target.endChar}"` : "",
    ].join("");
    return `<button type="button" class="trace-code-path-open" data-path-open="1" data-path-href="${esc(href)}" data-path-copy="${esc(value)}" data-media-open="auto" data-media-name="${esc(name)}" data-media-title="${esc(value)}"${rangeAttrs} title="查看文件" aria-label="查看文件"><i data-lucide="eye"></i></button>`;
}

function injectTracePathButton(escapedText, path, buttonHtml) {
    const value = String(path || "").trim();
    if (!value || !buttonHtml) return escapedText;
    // JSON 里的路径是转义过的（Windows 反斜杠成对出现）：先按 JSON 形态找，
    // 找不到再退回原文形态（有些参数把路径当普通文字写）。
    const needles = [JSON.stringify(value), `"${value}"`];
    for (const needle of needles) {
        const marker = esc(needle);
        const at = escapedText.indexOf(marker);
        if (at < 0) continue;
        const cut = at + marker.length;
        return escapedText.slice(0, cut) + buttonHtml + escapedText.slice(cut);
    }
    return escapedText;
}

// 参数框正文被整段重写（水合、实时帧续写）后按钮会一起没掉：按 code 框自己记下的
// 路径把按钮重新插回那行路径后面。正文本身的 textContent 不变，复制走的还是全文。
function decorateTraceCodePathButton(codeEl) {
    if (!(codeEl instanceof HTMLElement)) return;
    const existing = codeEl.querySelector?.(".trace-code-path-open");
    if (existing instanceof HTMLElement) existing.remove();
    const path = String(codeEl.dataset?.tracePath || "").trim();
    if (!path) return;
    if (typeof codeEl.normalize === "function") codeEl.normalize();
    const text = String(codeEl.textContent || "");
    const needles = [JSON.stringify(path), `"${path}"`];
    let at = -1;
    let needleLength = 0;
    for (const needle of needles) {
        at = text.indexOf(needle);
        if (at >= 0) {
            needleLength = needle.length;
            break;
        }
    }
    if (at < 0) return;
    const splitAt = at + needleLength;
    const holder = document.createElement("span");
    holder.innerHTML = tracePathButtonHtml(path, {
        href: String(codeEl.dataset?.tracePathHref || ""),
        startLine: Number(codeEl.dataset?.traceReadStartLine || 0),
        endLine: Number(codeEl.dataset?.traceReadEndLine || 0),
        startChar: Number(codeEl.dataset?.traceReadStartChar || 0),
        endChar: Number(codeEl.dataset?.traceReadEndChar || 0),
    });
    const button = holder.firstElementChild;
    if (!button) return;
    let consumed = 0;
    let node = codeEl.firstChild;
    while (node) {
        if (node.nodeType === 3) {
            const length = String(node.nodeValue || "").length;
            if (splitAt <= consumed + length) {
                const tail = node.splitText(splitAt - consumed);
                codeEl.insertBefore(button, tail);
                if (typeof icons === "function") icons(true);
                return;
            }
            consumed += length;
        }
        node = node.nextSibling;
    }
}

// 实时工具行与账本工具卡共用这一份拼法，运行中与落地后标题不换字。
function toolDisplayTitle(toolName, purposeText) {
    const name = String(toolName || "tool").trim() || "tool";
    const purpose = String(purposeText || "").trim();
    if (!purpose) return name;
    // exec 的动机本身就是这一跳的人话说明，标题只留它，不再挂工具名前缀。
    return name === "exec" ? purpose : `${name}:${purpose}`;
}

// 三处 chip（在飞 / 账本 / 节点详情）共用这一份内容模型：状态、标题、图标、has-purpose
// 宽度规则、data-tool-call-id 都从这里出。谁要画 chip 就取这份模型，别再各拼一份——
// 不然「同一跳工具在运行中、落定后、抽屉里」会各长一样。
// 账本与节点详情本来就走 renderExecutionRoundToolChip（同一个函数、同一份输出）。
function buildRoundToolChipModel(step = {}, { toolKey = "" } = {}) {
    const status = String(step?.status || "info").trim() || "info";
    const normalizedStatus = status.toLowerCase();
    const contextLoad = contextLoadDisplayFor(step);
    // 账本帧可能只带被压平截断的一行 arguments（48 字上限会把 purpose 砍掉）；
    // 前端把开跑帧的 tool_purpose 按 call id 补回 step，这里优先用它。
    const explicitPurpose = normalizeToolPurposeText(step?.tool_purpose);
    const purposeText = contextLoad ? "" : (explicitPurpose || execPurposeFromStep(step));
    const kind = typeof toolKindDisplay === "function" ? toolKindDisplay(step) : null;
    const baseTitleText = contextLoad
        ? contextLoad.title
        : (kind?.title || toolDisplayTitle(step?.tool_name, purposeText));
    // 文案也要说清"这不是在跑"：图标之外再给一句话，用户不用点开就知道这一行没收尾。
    const titleText = normalizedStatus === "interrupted" ? `${baseTitleText} · 未收尾` : baseTitleText;
    // 图标三档，顺序与旧输出一致：载入类（成功只留风险色图标，其余先状态位后载入图标）、
    // 文件类（类型图标，状态用颜色表达）、其余（√ / ！ / loader 状态位）。
    const statusIcon = renderTraceToolStatusIcon(status);
    let leadingIcon = null;
    if (contextLoad) {
        const contextLoadIcon = contextLoad.iconName
            ? { kind: "context-load", className: `context-load-icon risk-${contextLoad.riskLevel}`, iconName: contextLoad.iconName }
            : null;
        leadingIcon = normalizedStatus === "success" || !statusIcon
            ? contextLoadIcon
            : { kind: "status", className: `tool-status-icon ${roundToolStatusTone(normalizedStatus)}`, iconName: roundToolStatusIconName(normalizedStatus) };
    } else if (kind?.icon) {
        leadingIcon = { kind: "tool-kind", className: "task-trace-round-chip-kind", iconName: kind.icon };
    } else if (statusIcon) {
        leadingIcon = { kind: "status", className: `tool-status-icon ${roundToolStatusTone(normalizedStatus)}`, iconName: roundToolStatusIconName(normalizedStatus) };
    }
    // 类型图标那一格：文件类工具的类型图标在这里（非载入类时它同时就是上面那一格）。
    const kindIcon = kind?.icon && contextLoad
        ? { kind: "tool-kind", className: "task-trace-round-chip-kind", iconName: kind.icon }
        : null;
    const classes = ["task-trace-round-chip", status];
    if (contextLoad) classes.push("is-context-load", `is-${contextLoad.kind}`);
    if (purposeText) classes.push("has-purpose");
    return {
        toolKey: String(toolKey || "").trim(),
        toolCallId: String(step?.tool_call_id || "").trim(),
        status,
        normalizedStatus,
        contextLoad,
        titleText,
        hasPurpose: !!purposeText,
        purposeText,
        leadingIcon,
        kindIcon,
        classes,
        // 载入类的目标 id 挂成 title 提示；其余类不挂。
        titleAttr: contextLoad?.targetId && contextLoad.kind !== "note" ? contextLoad.targetId : "",
    };
}

// 状态位图标与色调：三处共用一份映射（与 CSS 里的 .tool-status-icon.is-* 对应）。
function roundToolStatusIconName(normalizedStatus = "") {
    return traceToolStatusIconName(normalizedStatus) || "";
}

function roundToolStatusTone(normalizedStatus = "") {
    const name = traceToolStatusIconName(normalizedStatus);
    if (normalizedStatus === "interrupted") return "is-interrupted";
    if (name === "check") return "is-success";
    if (name === "alert-circle") return "is-error";
    if (name === "pause") return "is-paused";
    return "is-running";
}

// 一颗图标格的 HTML：账本 / 节点详情走这里拼，在飞按同一份 className + iconName 建 DOM。
function roundToolChipIconHtml(icon = null) {
    if (!icon?.className || !icon?.iconName) return "";
    return `<span class="${esc(icon.className)}" aria-hidden="true"><i data-lucide="${esc(icon.iconName)}"></i></span>`;
}

// chip 正文：图标 → （类型图标）→ 标题。三处同一份。
function roundToolChipLabelHtml(model) {
    return `<span class="task-trace-round-chip-label">${roundToolChipIconHtml(model?.leadingIcon)}${roundToolChipIconHtml(model?.kindIcon)}<span class="task-trace-round-chip-title">${esc(model?.titleText || "")}</span></span>`;
}

function renderExecutionRoundToolChip(round, step, toolIndex) {
    const toolKey = buildExecutionRoundToolKey(round, step, toolIndex);
    const model = buildRoundToolChipModel(step, { toolKey });
    const titleAttr = model.titleAttr ? ` title="${esc(model.titleAttr)}"` : "";
    return `
        <button
            type="button"
            class="${esc(model.classes.join(" "))}"
            data-tool-key="${esc(toolKey)}"
            data-tool-call-id="${esc(model.toolCallId)}"
            data-tool-name="${esc(String(step?.tool_name || ""))}"
            data-trace-status="${esc(model.normalizedStatus)}"
            aria-pressed="false"${titleAttr}
        >
            ${roundToolChipLabelHtml(model)}
        </button>
    `;
}

// 入参被投影成预览时，面板先印提示、再按 tool_call_id 回取全量。
function traceArgumentsLookupId(step) {
    if (String(step?.arguments_full || "").trim()) return "";
    return step?.arguments_truncated ? String(step?.tool_call_id || "").trim() : "";
}

function renderExecutionRoundToolPanel(round, step, toolIndex, options = {}) {
    const toolKey = buildExecutionRoundToolKey(round, step, toolIndex);
    const contextLoad = contextLoadDisplayFor(step);
    if (contextLoad) {
        return `
        <section class="task-trace-round-panel is-context-load is-${esc(contextLoad.kind)}" data-tool-key="${esc(toolKey)}" hidden>
            ${renderContextLoadBodyField(contextLoad, step)}
        </section>
    `;
    }
    const evidenceSummary = (Array.isArray(step?.evidence) ? step.evidence : [])
        .map((item) => [String(item?.kind || "").trim(), String(item?.path || item?.ref || "").trim(), String(item?.note || "").trim()].filter(Boolean).join(" | "))
        .filter(Boolean)
        .join("\n");
    // 起止时刻跟着字段走：外层不再印 Started / 已运行，时间只有点开这一层才看得到，
    // 看参数时能对上"什么时候开始"，看输出时能对上"什么时候结束"。
    const compact = (value) => {
        const text = String(value || "").trim();
        if (!text) return "";
        return typeof formatCompactTime === "function" ? formatCompactTime(text) : text;
    };
    const startedText = compact(step?.started_at);
    const finishedText = compact(step?.finished_at);
    const argumentsLabel = startedText ? `参数 · 开始 ${startedText}` : "参数";
    const outputLabel = finishedText ? `工具输出 · 结束 ${finishedText}` : "工具输出";
    // 入参被投影清空时，面板先印提示、再按 tool_call_id 回取全量。
    const argumentsLookupId = traceArgumentsLookupId(step);
    // 参数里带着文件路径时，查看钮直接挂在参数框那行 `"path": "..."` 右边；
    // 不再另起一块「文件」字段（同一路径出现两次，还要多一层标题）。
    const argumentPath = toolArgumentPath(step, ["path", "paths"]) || fileOperationPath(step);
    const argumentTarget = contentOpenTarget(step) || {};
    const pathTarget = argumentPath
        ? {
            path: argumentPath,
            href: "",
            startLine: Number(argumentTarget.startLine || 0),
            endLine: Number(argumentTarget.endLine || 0),
            startChar: Number(argumentTarget.startChar || 0),
            endChar: Number(argumentTarget.endChar || 0),
        }
        : null;
    const recoveryFields = String(step?.tool_name || "") === "recovery_check"
        ? [
            renderTraceField("恢复检查结论", step?.recovery_decision, "暂无恢复检查结论"),
            renderTraceField("之前尝试执行了", (Array.isArray(step?.attempted_tools) ? step.attempted_tools : []).join(", "), "暂无尝试记录"),
            renderTraceField("证据摘要", evidenceSummary || step?.lost_result_summary, "暂无恢复证据"),
        ].join("")
        : "";
    return `
        <section class="task-trace-round-panel" data-tool-key="${esc(toolKey)}" hidden>
            ${[
                renderTraceField(argumentsLabel, step?.arguments_full || step?.arguments_text, "无参数", { copyable: true, argumentsLookupId, argumentsScope: options?.argumentsScope, pathTarget }),
                renderTraceOutputField(
                    outputLabel,
                    step?.output_text,
                    step?.output_ref,
                    String(step?.status || "").trim().toLowerCase() === "paused"
                        ? "已暂停"
                        : String(step?.status || "").trim().toLowerCase() === "interrupted"
                            ? "未收尾（这一跳没收到工具终态帧）"
                            : String(step?.status || "") === "running" ? "等待工具输出..." : "暂无工具输出",
                    { decodeEscapes: true, copyable: true },
                ),
                recoveryFields,
            ].join("")}
        </section>
    `;
}

function renderExecutionRoundToolStrip(round, tools, options = {}) {
    const toolList = Array.isArray(tools) ? tools : [];
    if (!toolList.length) {
        return renderTraceField("工具", "", "本轮暂无工具记录");
    }
    const roundKey = String(round?.round_id || round?.round_index || "").trim();
    return `
        <div class="task-trace-round-tools" data-round-key="${esc(roundKey)}" data-active-tool-key="">
            <div class="task-trace-round-strip">
                ${toolList.map((step, toolIndex) => renderExecutionRoundToolChip(round, step, toolIndex)).join("")}
            </div>
            <div class="task-trace-round-panels">
                ${toolList.map((step, toolIndex) => renderExecutionRoundToolPanel(round, step, toolIndex, options)).join("")}
            </div>
        </div>
    `;
}

function setTraceRoundActiveTool(roundHost, nextToolKey = "", { reason = "restore" } = {}) {
    if (!(roundHost instanceof HTMLElement)) return;
    const previousToolKey = String(roundHost.dataset.activeToolKey || "").trim();
    const normalizedToolKey = String(nextToolKey || "").trim();
    roundHost.dataset.activeToolKey = normalizedToolKey;
    const chips = Array.from(roundHost.querySelectorAll(".task-trace-round-chip"));
    const panels = Array.from(roundHost.querySelectorAll(".task-trace-round-panel"));
    chips.forEach((chip) => {
        const isActive = normalizedToolKey && String(chip.dataset.toolKey || "").trim() === normalizedToolKey;
        chip.classList.toggle("is-active", !!isActive);
        chip.setAttribute("aria-pressed", isActive ? "true" : "false");
    });
    panels.forEach((panel) => {
        const isActive = normalizedToolKey && String(panel.dataset.toolKey || "").trim() === normalizedToolKey;
        panel.hidden = !isActive;
        panel.classList.toggle("is-active", !!isActive);
        if (isActive) {
            hydrateTraceOutputBlocks(panel);
            hydrateNoteReadNames(panel);
        }
    });
    // 用户点开的这一颗要写进回合的展开意图（重建后还开在这一颗上）；程序恢复不写。
    if (typeof ceoTraceRoundToolIntentHook === "function") {
        ceoTraceRoundToolIntentHook(roundHost, normalizedToolKey, { reason, previousToolKey });
    }
}

function bindTraceRoundToolStrips(traceList) {
    if (!(traceList instanceof HTMLElement) || traceList.dataset.roundToolBindings === "true") return;
    traceList.dataset.roundToolBindings = "true";
    traceList.addEventListener("click", (event) => {
        const chip = event.target instanceof Element ? event.target.closest(".task-trace-round-chip") : null;
        if (!(chip instanceof HTMLElement) || !traceList.contains(chip)) return;
        const roundHost = chip.closest(".task-trace-round-tools");
        if (!(roundHost instanceof HTMLElement)) return;
        const toolKey = String(chip.dataset.toolKey || "").trim();
        const currentToolKey = String(roundHost.dataset.activeToolKey || "").trim();
        setTraceRoundActiveTool(roundHost, currentToolKey === toolKey ? "" : toolKey, { reason: "user" });
        if (typeof scheduleTaskDetailSessionPersist === "function") scheduleTaskDetailSessionPersist();
    });
}

// 展开执行记录时让条目从上往下逐层浮入：每层错开 32ms。只有这一处播波浪，
// 单条中途正文 / 单轮工具展开不播——点一行就让文字自己抹一遍会读成误触。
// 动画类只挂到这一小段结束，流式重绘不会反复触发。
const TRACE_UNFOLD_TIMERS = new WeakMap();

function playTraceUnfoldWave(items) {
    const list = Array.from(items || []).filter((el) => el instanceof HTMLElement);
    if (!list.length || typeof window === "undefined") return;
    // 阶梯最多排到第 16 层：更靠后的条目在滚动视窗外，没必要再往下数。
    const maxIndex = Math.min(list.length - 1, 15);
    list.forEach((el, index) => {
        el.style?.setProperty?.("--unfold-index", String(Math.min(index, maxIndex)));
        // 摘掉再加回去，同一元素连续展开两次也能重新播。
        el.classList?.remove?.("unfold-wave-row");
        void el.offsetWidth;
        el.classList?.add?.("unfold-wave-row");
    });
    const timerKey = list[0];
    // 类挂到最后一层的淡入结束再多一点，提前摘会看到动画被截断。
    const totalMs = 320 + maxIndex * 32 + 80;
    window.clearTimeout(TRACE_UNFOLD_TIMERS.get(timerKey));
    TRACE_UNFOLD_TIMERS.set(timerKey, window.setTimeout(() => {
        list.forEach((el) => {
            el.classList?.remove?.("unfold-wave-row");
            el.style?.removeProperty?.("--unfold-index");
        });
        TRACE_UNFOLD_TIMERS.delete(timerKey);
    }, totalMs));
}

function bindTraceOutputAutoLoad(traceList) {
    if (!(traceList instanceof HTMLElement) || traceList.dataset.traceOutputBindings === "true") return;
    traceList.dataset.traceOutputBindings = "true";
    traceList.addEventListener("toggle", (event) => {
        const traceStep = event.target instanceof Element ? event.target.closest(".task-trace-step") : null;
        if (!(traceStep instanceof HTMLElement) || !traceList.contains(traceStep) || !traceStep.open) return;
        hydrateTraceOutputBlocks(traceStep);
    }, true);
}

// 中途文本展开后，自带的工具轮直接定位到最新一轮（框底）：轮次按老→新排列，
// 展开一条读的是「它接着做了什么」，不该每次都从头翻。只在节点详情的执行流程
// 列表里生效——那里的工具轮有 10.5 条封顶、框内滚动，定位才有意义；会话轨的
// 工具轮不封顶，滚到底反而会把开头藏掉。toggle 不冒泡，照 output 自动加载的
// 同款用捕获相位监听。
function bindTurnToolWheelAutoScroll(traceList) {
    if (!(traceList instanceof HTMLElement) || traceList.dataset.turnWheelAutoScroll === "true") return;
    traceList.dataset.turnWheelAutoScroll = "true";
    traceList.addEventListener("toggle", (event) => {
        const step = event.target instanceof Element ? event.target.closest(".task-trace-step--turn-text") : null;
        if (!(step instanceof HTMLElement) || !traceList.contains(step) || !step.open) return;
        const body = step.querySelector(":scope > .task-trace-body");
        if (!(body instanceof HTMLElement)) return;
        window.requestAnimationFrame(() => {
            body.scrollTop = body.scrollHeight;
        });
    }, true);
}

// 展开执行流程总框时直接落到最新位置：列表先滚到框底；若最下方是一条
// 中途文本，连同它一起展开，并把内部工具轮（老→新、10.5 条封顶）滚到框底。
// 只响应用户打开总框这一次动作——列表重建、流式刷新都不碰开合与滚动。
function revealNewestFlowRows(traceList) {
    if (!(traceList instanceof HTMLElement)) return false;
    const steps = Array.from(traceList.querySelectorAll(".task-trace-step"));
    const last = steps.length ? steps[steps.length - 1] : null;
    const isTurnText = last instanceof HTMLElement
        && last.classList.contains("task-trace-step--turn-text");
    let opened = false;
    // 纯文本条（没有工具轮）展开也不多内容，只给带轮次的那档自动开。
    if (isTurnText && !last.open
        && last.querySelector(".task-trace-body .task-trace-round-group")) {
        // 程序化开合同样走既有 toggle 车道：正文水合与轮内定位由既有监听接手。
        last.open = true;
        opened = true;
    }
    traceList.scrollTop = traceList.scrollHeight;
    if (isTurnText) {
        const body = last.querySelector(":scope > .task-trace-body");
        if (body instanceof HTMLElement) body.scrollTop = body.scrollHeight;
    }
    return opened;
}

function bindTaskFlowBoxAutoReveal() {
    const box = U.taskFlowBox;
    if (!(box instanceof HTMLElement) || box.dataset.flowAutoReveal === "true") return;
    box.dataset.flowAutoReveal = "true";
    box.addEventListener("toggle", () => {
        if (!box.open) return;
        const traceList = U.adFlow?.querySelector(".task-trace-list");
        if (!(traceList instanceof HTMLElement)) return;
        // 展开后列表才可量：等一帧落滚动；再补一帧兜住自动展开正文带来的高度变化。
        window.requestAnimationFrame(() => {
            revealNewestFlowRows(traceList);
            window.requestAnimationFrame(() => revealNewestFlowRows(traceList));
        });
    });
}

function bindTaskTraceListInteractions(traceList) {
    if (!(traceList instanceof HTMLElement) || traceList.dataset.traceUiBindings === "true") return;
    traceList.dataset.traceUiBindings = "true";
    traceList.addEventListener("click", (event) => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        const nodeRef = target.closest("[data-node-jump]");
        if (nodeRef instanceof HTMLElement) {
            event.preventDefault();
            event.stopPropagation();
            void jumpToTaskNodeDetail(nodeRef.dataset.nodeJump || "");
            return;
        }
        // 参数框里的查看钮：与 CEO 会话车道同一个打开器（能开就弹查看器，打不开回退复制路径）。
        const pathOpen = target.closest("[data-path-open]");
        if (pathOpen instanceof HTMLElement) {
            event.preventDefault();
            event.stopPropagation();
            if (typeof openCeoPathLink === "function") void openCeoPathLink(pathOpen);
            else if (typeof copyCeoPathText === "function") void copyCeoPathText(pathOpen);
            return;
        }
        const sessionRef = target.closest("[data-session-jump]");
        if (sessionRef instanceof HTMLElement) {
            event.preventDefault();
            event.stopPropagation();
            jumpToCeoSession(sessionRef.dataset.sessionJump || "");
            return;
        }
        // 「新回复」图标：应用内媒体查看器的 Markdown 渲染档打开回复（开窗即销账）。
        const chatboxChip = target.closest("[data-chatbox-open]");
        if (chatboxChip instanceof HTMLElement) {
            event.preventDefault();
            event.stopPropagation();
            if (typeof openNodeChatboxReplies === "function") {
                openNodeChatboxReplies(chatboxChip.dataset.chatboxOpen || "");
            }
            return;
        }
        // 「加载更早轮次」：翻窗口之外的更早轮次，前插后走既有重绘道。
        const earlierBtn = target.closest("[data-trace-earlier]");
        if (earlierBtn instanceof HTMLElement) {
            event.preventDefault();
            event.stopPropagation();
            void loadEarlierTraceTurns(earlierBtn.dataset.traceEarlier || "");
            return;
        }
        // 「加载更多消息」：向 /message-page 取更早的一页，接在已铺开的后面。
        const messageMoreBtn = target.closest("[data-message-more]");
        if (messageMoreBtn instanceof HTMLElement) {
            event.preventDefault();
            event.stopPropagation();
            void loadMoreTaskMessages();
            return;
        }
        // 「查看树」：把本轮派生节点画进节点树（派生记录视图）。
        const viewTreeBtn = target.closest("[data-spawn-view-tree]");
        if (viewTreeBtn instanceof HTMLElement) {
            event.preventDefault();
            event.stopPropagation();
            openSpawnReviewRoundTree(viewTreeBtn.dataset.spawnViewTree || "");
            return;
        }
        // 展开态的中途输出正文：点文字照常折叠；只有拖选文本或点滚动条时才拦下
        // <details> 的默认切换，否则用户没法在滚动框里选中/拖动滚动条。
        const turnTitle = target.closest(".task-trace-step--turn-text[open] .interaction-step-title");
        if (turnTitle instanceof HTMLElement) {
            const selectionText = typeof window.getSelection === "function"
                ? String(window.getSelection() || "").trim()
                : "";
            const scrollbarWidth = Math.max(0, turnTitle.offsetWidth - turnTitle.clientWidth);
            const rect = turnTitle.getBoundingClientRect();
            const onScrollbar = scrollbarWidth > 0 && event.clientX - rect.left >= turnTitle.clientWidth;
            if (selectionText || onScrollbar) event.preventDefault();
        }
    });
}

// 回合已经收尾（账本写的就是终态）时，工具行还挂在 running/queued 只有一个来源：
// 这一跳没拿到终态帧。判据用回合自己的 status——进行中的在飞快照写 running，收尾的
// 账本行写 completed/paused/error。同一份脏数据在两种回合状态下必须画成两个样子。
const TRACE_OPEN_TOOL_STATUSES = ["running", "queued"];
const TRACE_SETTLED_TURN_STATUSES = ["completed", "paused", "error", "failed", "interrupted"];

function traceTurnIsSettled(turn) {
    const status = String(turn?.status || "").trim().toLowerCase();
    return TRACE_SETTLED_TURN_STATUSES.includes(status);
}

function settleTraceToolsForRender(tools, settled) {
    const list = Array.isArray(tools) ? tools : [];
    if (!settled) return list;
    return list.map((tool) => {
        const status = String(tool?.status || "").trim().toLowerCase();
        if (!TRACE_OPEN_TOOL_STATUSES.includes(status)) return tool;
        return {
            ...tool,
            status: "interrupted",
            finish_reason: String(tool?.finish_reason || "").trim() || "no_terminal_frame",
        };
    });
}

function traceTurnRoundKey(round = null) {
    return `turn:${String(round?.seq ?? "").trim()}`;
}

function buildTurnGroupDescriptors(turns, options = {}) {
    const entries = [];
    (Array.isArray(turns) ? turns : []).forEach((turn) => {
        const text = String(turn?.text || "").trim();
        const tools = settleTraceToolsForRender(
            Array.isArray(turn?.tools) ? turn.tools : [],
            traceTurnIsSettled(turn),
        );
        if (text) {
            entries.push({
                kind: "text",
                seq: turn.seq,
                text,
                created_at: String(turn?.created_at || ""),
                rounds: [],
            });
        }
        if (!tools.length) return;
        let target = entries.findLast((entry) => entry.kind === "text");
        if (!target) {
            target = entries.find((entry) => entry.kind === "preamble");
            if (!target) {
                target = { kind: "preamble", seq: "", text: "", created_at: "", rounds: [] };
                entries.push(target);
            }
        }
        target.rounds.push({
            seq: turn.seq,
            created_at: String(turn?.created_at || ""),
            thinking: turn?.thinking || null,
            tools,
        });
    });

    const steps = [];
    entries.forEach((entry) => {
        const tools = entry.rounds.flatMap((round) => round.tools);
        if (entry.kind === "preamble") {
            // 第一段叙述之前的工具轮不再编一个「开始执行」标题，直接铺工具。
            steps.push({
                traceKey: "turn:preamble",
                title: "",
                bare: true,
                status: roundTraceStatus({ tools }),
                open: false,
                tools,
                rounds: entry.rounds,
                bodyHtml: entry.rounds.map((round) => renderTurnRoundBlock(round, options)).join(""),
            });
            return;
        }
        if (entry.rounds.length) {
            steps.push({
                traceKey: `turn:${entry.seq}`,
                // 标题保留全文：摘要行由 CSS 收成一行省略号，展开后正文给完整原文，
                // 不再按 80 字硬截断（截断会吃掉模型中途输出的后半段要求）。
                title: entry.text,
                turnText: entry.text,
                status: roundTraceStatus({ tools }),
                open: false,
                tools,
                rounds: entry.rounds,
                bodyHtml: entry.rounds.map((round) => renderTurnRoundBlock(round, options)).join(""),
            });
            return;
        }
        steps.push({
            traceKey: `turn:${entry.seq}`,
            title: entry.text,
            turnText: entry.text,
            textOnly: true,
            status: "info",
            open: false,
            tools: [],
            rounds: [],
            bodyHtml: "",
        });
    });
    return steps;
}

// 这一轮的思考读数：文案口径与前门气泡那一行同出一处（`thinkingReadingParts`），这里只喂数。
// 三个口径都没上报时返回空串，整行不画——空白读作"没上报"，不是"想了 0 秒"。
function taskRoundThinkingText(thinking) {
    if (!thinking || typeof thinking !== "object") return "";
    if (typeof thinkingReadingParts !== "function") return "";
    return thinkingReadingParts({
        seconds: thinking.seconds,
        chars: thinking.chars,
        estTokens: thinking.est_tokens,
        reportedTokens: thinking.tokens,
    }).join(" · ");
}

// 账本一行就是一轮：工具条与思考读数都属于这一轮。多轮叠在组体内纵向排列，
// 不并成一条横向长条，否则"哪一轮调了什么"会被抹平成一行。
// 时间不进外层：起止时刻在工具展开后的参数 / 输出两栏里，外层只留工具本身。
function renderTurnRoundBlock(round, options = {}) {
    const roundKey = traceTurnRoundKey(round);
    const thinkingText = taskRoundThinkingText(round?.thinking);
    return `
        <section class="task-trace-round-group" data-round-key="${esc(roundKey)}">
            ${renderExecutionRoundToolStrip({ round_id: roundKey, created_at: round?.created_at || "" }, round?.tools, options)}
            ${thinkingText ? `<div class="task-trace-round-thinking">${esc(thinkingText)}</div>` : ""}
        </section>
    `;
}

// 最新思考行取的那一轮：从后往前找第一轮带外发正文的（写侧只给最近一轮挂正文）。
// 读数那一行每轮都有，这一行只回答"它最近一次想了什么"。
function latestTraceThinking(trace) {
    const turns = Array.isArray(trace?.turns) ? trace.turns : [];
    for (let index = turns.length - 1; index >= 0; index -= 1) {
        const turn = turns[index] || {};
        const thinking = turn?.thinking && typeof turn.thinking === "object" ? turn.thinking : null;
        const text = String(thinking?.text || "");
        if (!text.trim()) continue;
        // 折叠态右侧沿用会话那一行的取法：去掉尾巴空白后的最后一行。
        const lines = text.replace(/\s+$/, "").split("\n");
        return {
            key: `thinking:${String(turn?.seq ?? "").trim()}`,
            meta: taskRoundThinkingText(thinking),
            tail: lines[lines.length - 1] || "",
            text,
            truncated: thinking?.text_truncated === true,
        };
    }
    return null;
}

// 执行流程最底部那一行，与会话气泡里的思考行同款（共用 `.ceo-thinking-line` 的样式与开关）：
// 左侧读数、右侧最后一行思考，点开在下方展开全文。没有外发正文的节点整行不画——
// 那一面上每轮的读数已经由轮次块给了。
function createLatestThinkingLine() {
    const line = document.createElement("div");
    line.className = "task-trace-latest-thinking ceo-thinking-line";
    const head = document.createElement("div");
    head.className = "ceo-thinking-line-head";
    head.setAttribute("role", "button");
    head.setAttribute("tabindex", "0");
    head.setAttribute("aria-expanded", "false");
    head.title = "点击展开思考过程";
    const meta = document.createElement("span");
    meta.className = "ceo-thinking-line-meta";
    const tail = document.createElement("span");
    tail.className = "ceo-thinking-line-tail";
    const pane = document.createElement("div");
    pane.className = "ceo-thinking-line-pane";
    pane.setAttribute("role", "log");
    pane.hidden = true;
    const toggle = () => {
        const expanded = head.getAttribute("aria-expanded") !== "true";
        head.setAttribute("aria-expanded", expanded ? "true" : "false");
        head.title = expanded ? "点击收起思考过程" : "点击展开思考过程";
        pane.hidden = !expanded;
        line.classList.toggle("is-expanded", expanded);
        if (expanded) pane.scrollTop = pane.scrollHeight;
    };
    head.addEventListener("click", toggle);
    head.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            toggle();
        }
    });
    head.appendChild(meta);
    head.appendChild(tail);
    line.appendChild(head);
    line.appendChild(pane);
    return line;
}

function renderLatestThinkingLine(trace) {
    const host = U.adFlow;
    if (!(host instanceof HTMLElement)) return;
    const latest = latestTraceThinking(trace);
    const existing = host.querySelector(".task-trace-latest-thinking");
    if (!latest) {
        existing?.remove();
        return;
    }
    const line = existing instanceof HTMLElement ? existing : createLatestThinkingLine();
    // 永远压在流程最下面：切节点后列表可能先被重建，靠这一步把位置找回来。
    host.appendChild(line);
    const head = line.querySelector(".ceo-thinking-line-head");
    const meta = line.querySelector(".ceo-thinking-line-meta");
    const tail = line.querySelector(".ceo-thinking-line-tail");
    const pane = line.querySelector(".ceo-thinking-line-pane");
    if (line.dataset.thinkingKey !== latest.key) {
        // 换了一轮的思考：折叠重来，不把上一轮展开的姿态带过来。
        line.dataset.thinkingKey = latest.key;
        head?.setAttribute("aria-expanded", "false");
        if (head) head.title = "点击展开思考过程";
        line.classList.remove("is-expanded");
        if (pane) pane.hidden = true;
    }
    if (meta) meta.textContent = latest.meta;
    if (tail) {
        tail.textContent = latest.tail;
        tail.title = latest.tail;
    }
    const paneText = latest.truncated ? `${latest.text}\n\n……（思考过长，仅显示前段）` : latest.text;
    // 思考窗自身是封顶滚动容器：换轮次/换节点时整段重写 textContent 会把阅读位置压成 0，
    // 用户正在往上翻思考过程时被拽回顶。文本没变时那条道自己会跳过。
    if (pane && pane.textContent !== paneText) {
        if (typeof setTextContentPreservingScroll === "function") setTextContentPreservingScroll(pane, paneText);
        else pane.textContent = paneText;
    }
}

function buildTurnTraceSteps(turns, initialPromptStep, options = {}) {
    const steps = [initialPromptStep, ...buildTurnGroupDescriptors(turns, options)];
    const last = steps[steps.length - 1];
    // 中途输出默认只占一行；带正文的末组也不再自动展开，点击才看全文。
    if (last && !last.textOnly && !String(last.turnText || "").trim()) last.open = true;
    return steps;
}

function buildExecutionTraceSteps(trace, node, options = {}) {
    const initialPromptStep = {
        traceKey: "initial_prompt",
        title: "初始提示词",
        status: "info",
        open: false,
        bodyHtml: renderTraceField("内容", trace.initial_prompt, "暂无初始提示词"),
    };
    if (Array.isArray(trace?.turns) && trace.turns.length) {
        return buildTurnTraceSteps(trace.turns, initialPromptStep, options);
    }
    return [
        initialPromptStep,
        ...trace.tool_steps.map((step, index) => {
            const contextLoad = contextLoadDisplayFor(step);
            return {
                traceKey: `tool:${step.tool_call_id || index}:${step.tool_name || "tool"}`,
                title: contextLoad
                    ? contextLoad.title
                    : `Tool - ${toolDisplayTitle(step.tool_name, execPurposeFromStep(step))}`,
                leadHtml: renderContextLoadIcon(contextLoad),
                status: step.status || "info",
                open: false,
                bodyHtml: contextLoad ? renderContextLoadBodyField(contextLoad, step) : [
                    renderTraceField("Arguments", step.arguments_text, "No arguments", {
                        copyable: true,
                        argumentsLookupId: traceArgumentsLookupId(step),
                        argumentsScope: options?.argumentsScope,
                    }),
                    renderTraceOutputField(
                        "Output",
                        step.output_text,
                        step.output_ref,
                        step.status === "running" ? "Waiting for tool output..." : "No tool output",
                        { decodeEscapes: true, copyable: true },
                    ),
                ].join(""),
            };
        }),
    ];
}

function messageStatusDescriptor(status) {
    const normalized = String(status || "").trim().toLowerCase();
    if (normalized === "pending" || normalized === "received" || normalized === "frozen") {
        return {
            key: normalized,
            label: MESSAGE_STATUS_LABELS[normalized],
            icon: normalized === "frozen" ? "pause" : "inbox",
        };
    }
    if (normalized === "consumed" || normalized === "merged") {
        return {
            key: normalized,
            label: MESSAGE_STATUS_LABELS[normalized],
            icon: normalized === "merged" ? "merge" : "circle-check",
        };
    }
    if (normalized === "skipped") {
        return { key: "skipped", label: MESSAGE_STATUS_LABELS.skipped, icon: "circle-slash" };
    }
    if (normalized === "delivered") {
        // 投递账本态等价于「已接收、待该节点处理」，但不回显原始 token。
        return { key: "delivered", label: MESSAGE_STATUS_LABELS.received, icon: "inbox" };
    }
    return { key: normalized || "unknown", label: "待确认", icon: "circle" };
}

function messageListStatusDescriptor(status) {
    const descriptor = messageStatusDescriptor(status);
    // 列表条目上的 key 是**视觉档位**（warning/info），与语义 key 是两套词表：
    // 这里只做映射，不得把两套并成一套，否则徽标配色合同会被改掉。
    const key = ["pending", "received", "frozen"].includes(descriptor.key) ? "warning" : "info";
    // merged 与 consumed 共用「已消费」文案，图标也统一成勾选，避免同义词两套图形。
    const icon = descriptor.key === "merged" ? "circle-check" : descriptor.icon;
    return { key, statusKey: descriptor.key, label: descriptor.label, icon };
}

function taskMessagePreviewText(message, maxChars = 140) {
    const text = String(message || "").replace(/\s+/g, " ").trim();
    if (!text) return "（无内容）";
    const chars = Array.from(text);
    return chars.length > maxChars ? `${chars.slice(0, maxChars).join("")}…` : text;
}

function taskMessageTimeText(entry) {
    const time = String(entry?.received_at || entry?.consumed_at || entry?.merged_at || "").trim();
    if (!time) return "暂无时间";
    return typeof formatCompactTime === "function" ? formatCompactTime(time) : time;
}

function renderTaskMessageBody(message) {
    const text = String(message || "").trim();
    if (!text) return `<div class="task-trace-message-body">暂无消息内容</div>`;
    // 消息正文按 Markdown 渲染（表格/代码块/列表）；renderMarkdown 内部先转义，
    // 不可用时回退纯文本转义，与回合文本那一行同一条车道。
    if (typeof renderMarkdown === "function") {
        return `<div class="task-trace-message-body markdown-content">${renderMarkdown(text)}</div>`;
    }
    return `<div class="task-trace-message-body">${esc(text)}</div>`;
}

function taskNodeDisplayId(nodeId) {
    const raw = String(nodeId || "").trim();
    return raw.startsWith("node:") ? raw.slice("node:".length) : raw;
}

// 节点关系预置词表：后端尚未下发关系字段，先给中性的「节点」占位；
// 接通后按 node_relation=parent/child/sibling 直接落到三档文案。
const TASK_NODE_RELATION_LABELS = {
    parent: "父节点",
    child: "子节点",
    sibling: "同级节点",
};
const TASK_NODE_RELATION_PLACEHOLDER = "节点";

function taskNodeRelationLabel(entry = null) {
    const raw = String(entry?.node_relation || entry?.relation || "").trim().toLowerCase();
    return TASK_NODE_RELATION_LABELS[raw] || TASK_NODE_RELATION_PLACEHOLDER;
}

// 节点 id 药丸：去 node: 前缀、带图标与关系文字，点击直接打开该节点详情
// （消息行与派生记录共用）。
function renderTaskNodeRef(nodeId, { icon = "circle-dot", relation = "" } = {}) {
    const raw = String(nodeId || "").trim();
    if (!raw) return "";
    const relationLabel = String(relation || "").trim() || TASK_NODE_RELATION_PLACEHOLDER;
    return `<button type="button" class="task-node-ref" data-node-jump="${esc(raw)}" title="打开节点 ${esc(raw)} 的详情"><i data-lucide="${esc(icon)}"></i><span class="task-node-ref-type">${esc(relationLabel)}</span><span class="task-node-ref-id">${esc(taskNodeDisplayId(raw))}</span></button>`;
}

// 节点 id 去掉 `node:` 后的长度，会话药丸按同一宽度取值。
const TASK_REF_ID_DISPLAY_CHARS = 12;

// 会话药丸：与节点药丸同宽，取会话键最后一段（`web:ceo-` 这类车道标签也摘掉）、
// 截到节点 id 的长度；完整键放 title，点击切到该会话。
function taskSessionDisplayId(sessionId) {
    const raw = String(sessionId || "").trim();
    if (!raw) return "";
    const tail = raw.slice(raw.lastIndexOf(":") + 1);
    const id = tail.startsWith("ceo-") ? tail.slice("ceo-".length) : tail;
    const chars = Array.from(id);
    return chars.length > TASK_REF_ID_DISPLAY_CHARS ? chars.slice(0, TASK_REF_ID_DISPLAY_CHARS).join("") : id;
}

function renderTaskSessionRef(sessionId, { icon = "arrow-up-right" } = {}) {
    const raw = String(sessionId || "").trim();
    if (!raw) return "";
    return `<button type="button" class="task-node-ref" data-session-jump="${esc(raw)}" title="打开会话 ${esc(raw)}"><i data-lucide="${esc(icon)}"></i><span class="task-node-ref-type">会话</span><span class="task-node-ref-id">${esc(taskSessionDisplayId(raw))}</span></button>`;
}

// 输入框药丸：chatbox 来源/去向的消息行没有可跳转的会话或节点，静态展示即可。
function renderChatboxRef({ icon = "message-square" } = {}) {
    return `<span class="task-node-ref task-node-ref--static" title="操作员输入框（chatbox 线程）"><i data-lucide="${esc(icon)}"></i><span class="task-node-ref-type">输入框</span></span>`;
}

function renderTaskMessageStatus(status) {
    const label = String(status?.label || "").trim();
    const icon = String(status?.icon || "circle").trim() || "circle";
    return `<span class="task-message-status" data-status="${esc(status?.statusKey || "unknown")}" data-tone="${esc(status?.key || "info")}" title="${esc(label)}" aria-label="${esc(label)}"><i data-lucide="${esc(icon)}"></i></span>`;
}

// 「新回复」图标：该消息行名下有回投时挂在折叠行右端（interaction-step-side
// 槽位）。归组来自轮询回投清单（chatboxReplyGroups），点击开文档式查看窗口。
// 未读用强调色；销账后保留为灰色读数，按钮不摘、仍可点开重看。
function renderChatboxReplyChip(replyTo, unread, total = 0) {
    const pending = unread > 0;
    const count = pending ? unread : Math.max(0, Number(total) || 0);
    const label = count > 1 ? `${pending ? "新回复" : "回复"}·${count}` : (pending ? "新回复" : "回复");
    const title = pending
        ? `查看该消息的节点回复（${count} 条未读）`
        : `查看该消息的节点回复（共 ${count} 条）`;
    return `<button type="button" class="task-chatbox-reply-chip${pending ? "" : " is-read"}" data-chatbox-open="${esc(replyTo)}" title="${esc(title)}" aria-label="${esc(title)}"><i data-lucide="${esc("corner-down-left")}"></i><span>${esc(label)}</span></button>`;
}

function chatboxReplyChipForEntry(entry) {
    const replyTo = String(entry?.notification_id || "").trim();
    if (!replyTo || typeof chatboxReplyGroups !== "function") return "";
    const groups = chatboxReplyGroups(S.currentTaskId, S.selectedNodeId || S.currentNodeDetail?.node_id);
    const group = groups ? groups[replyTo] : null;
    const total = Number(group?.total || 0);
    if (!(total > 0)) return "";
    return renderChatboxReplyChip(replyTo, Number(group?.unread || 0), total);
}

function buildNodeMessageListSteps(node = {}) {
    const entries = Array.isArray(node?.message_list) ? node.message_list : [];
    return entries.map((entry, index) => {
        const status = messageListStatusDescriptor(entry?.status);
        const sourceNodeId = String(entry?.source_node_id || "").trim();
        // 前门来信带来源会话：与发出侧同一颗「会话」药丸，方向图标反过来（来信）。
        const sourceSessionId = String(entry?.source_session_id || "").trim();
        const isChatbox = String(entry?.kind || "").trim() === "chatbox_direct";
        const leadHtml = [
            renderTaskMessageStatus(status),
            `<span class="task-message-time">${esc(taskMessageTimeText(entry))}</span>`,
            sourceSessionId
                ? renderTaskSessionRef(sourceSessionId, { icon: "arrow-down-left" })
                : isChatbox
                    ? renderChatboxRef({ icon: "arrow-down-left" })
                    : sourceNodeId
                        ? renderTaskNodeRef(sourceNodeId, {
                            icon: "arrow-down-left",
                            relation: taskNodeRelationLabel(entry),
                        })
                        : "",
        ].join("");
        return {
            traceKey: `message:${String(entry?.notification_id || entry?.epoch_id || index).trim() || index}`,
            // 折叠态一行：状态图标 · 时间 · 来源药丸 · 内容预览；右端挂「新回复」图标。
            title: taskMessagePreviewText(entry?.message),
            leadHtml,
            sideHtml: chatboxReplyChipForEntry(entry),
            status: status.key,
            showStatus: false,
            open: index === 0,
            extraClass: "task-trace-step--message",
            bodyHtml: renderTaskMessageBody(entry?.message),
        };
    });
}

function buildNodeSentMessageListSteps(node = {}) {
    const entries = Array.isArray(node?.sent_message_list) ? node.sent_message_list : [];
    return entries.map((entry, index) => {
        const status = messageListStatusDescriptor(entry?.status);
        const targetSessionId = String(entry?.target_session_id || "").trim();
        const targetNodeId = String(entry?.target_node_id || "").trim();
        const isChatbox = String(entry?.target_kind || "").trim() === "chatbox";
        const leadHtml = [
            renderTaskMessageStatus(status),
            `<span class="task-message-time">${esc(taskMessageTimeText(entry))}</span>`,
            isChatbox
                ? renderChatboxRef({ icon: "arrow-up-right" })
                : targetSessionId
                    ? renderTaskSessionRef(targetSessionId)
                    : targetNodeId
                        ? renderTaskNodeRef(targetNodeId, {
                            icon: "arrow-up-right",
                            relation: taskNodeRelationLabel(entry),
                        })
                        : "",
        ].join("");
        return {
            traceKey: `sent-message:${String(entry?.notification_id || index).trim() || index}`,
            title: taskMessagePreviewText(entry?.message),
            leadHtml,
            status: status.key,
            showStatus: false,
            open: index === 0,
            extraClass: "task-trace-step--message",
            bodyHtml: renderTaskMessageBody(entry?.message),
        };
    });
}

// 消息列表按 新→旧 排序，详情随包只带最近一窗（服务端 `NODE_DETAIL_MESSAGE_WINDOW`
// 与这里的页宽同档）；更旧的消息由列表底部按钮按页向 `/message-page` 现取。长驻
// 节点的信箱会线性增长（实盘根节点 908 条收 + 242 条发、正文 2.47 MB），整表随包下发
// 再一次性铺进 DOM 就是每次刷新重建成千上万行。已翻出来的页按 任务/节点/收发方向
// 各自记账，切 tab 与重绘都保留，离开任务详情视图时清空。
const TASK_MESSAGE_LIST_PAGE_SIZE = 200;

function taskMessageWindowKey(nodeId, mode) {
    return `${String(S.currentTaskId || "").trim()}:${String(nodeId || "").trim()}:${mode}`;
}

function taskMessagePageState(nodeId, mode) {
    const key = taskMessageWindowKey(nodeId, mode);
    const pages = S.taskMessagePages || {};
    return pages[key] || { entries: [], done: false, loading: false };
}

function taskMessageSourceEntries(node, mode) {
    const base = mode === "outbox"
        ? (Array.isArray(node?.sent_message_list) ? node.sent_message_list : [])
        : (Array.isArray(node?.message_list) ? node.message_list : []);
    const extra = taskMessagePageState(node?.node_id, mode).entries;
    return [...base, ...extra];
}

function taskMessageServerTotal(node, mode) {
    const raw = mode === "outbox" ? node?.sent_message_list_total : node?.message_list_total;
    const total = Number(raw);
    return Number.isFinite(total) ? total : 0;
}

// 消息列表只列真正的消息（节点、会话/前门、操作员输入）。运行时自投的三档机械
// 通知——定时唤醒、后台进程退出、后台工具作业终态——内容里没有发送方要说的话，
// 既不出行也不计入标题角标；验收打回裁决（acceptance_verdict）同理，它改由
// 「验收结果」区按裁决历史陈列。权威过滤在服务端 `_node_message_list`（它同时决定
// `message_list_total` 与分页，所以徽标与「还剩 N 条」不会与行数打架）；这里保留
// 同一份词表作展示层兜底，账本与模型上下文不受影响。
const TASK_MESSAGE_HIDDEN_KINDS = new Set([
    "wake_timer",
    "process_exit",
    "tool_job_finished",
    "acceptance_verdict",
]);

function isHiddenTaskMessageEntry(entry) {
    return TASK_MESSAGE_HIDDEN_KINDS.has(String(entry?.kind || "").trim().toLowerCase());
}

function activeTaskMessageListSteps(node) {
    const mode = S.taskMessageViewMode === "outbox" ? "outbox" : "inbox";
    const sourceEntries = taskMessageSourceEntries(node, mode);
    const entries = mode === "inbox"
        ? sourceEntries.filter((entry) => !isHiddenTaskMessageEntry(entry))
        : sourceEntries;
    const steps = mode === "outbox"
        ? buildNodeSentMessageListSteps({ sent_message_list: entries })
        : buildNodeMessageListSteps({ message_list: entries });
    // 标题计数读服务端全量条数，不数已铺开的：窗口只是随包预算，不是消息总数。
    const serverTotal = taskMessageServerTotal(node, mode);
    const total = Math.max(serverTotal, entries.length);
    const pageState = taskMessagePageState(node?.node_id, mode);
    const hasMore = !pageState.done && (pageState.loading || entries.length < total);
    return { mode, total, shown: entries.length, hasMore, loading: pageState.loading, steps };
}

function renderMessageListMoreRow(node, { mode = "inbox", total = 0, shown = 0, hasMore = false, loading = false } = {}) {
    const remaining = Math.max(0, (Number(total) || 0) - (Number(shown) || 0));
    if (!hasMore || !String(node?.node_id || "").trim()) return "";
    const label = loading ? "正在加载更早消息…" : `加载更多消息（还剩 ${remaining} 条）`;
    return `
        <div class="task-trace-earlier task-trace-more-messages">
            <button type="button" class="task-trace-earlier-btn" data-message-more="${esc(mode)}" data-remaining-messages="${remaining}"${loading ? " disabled" : ""}>${esc(label)}</button>
        </div>
    `;
}

async function loadMoreTaskMessages() {
    const node = S.currentNodeDetail;
    const nodeId = String(node?.node_id || "").trim();
    const taskId = String(S.currentTaskId || "").trim();
    if (!nodeId || !taskId) return false;
    const mode = S.taskMessageViewMode === "outbox" ? "outbox" : "inbox";
    const key = taskMessageWindowKey(nodeId, mode);
    const pages = { ...(S.taskMessagePages || {}) };
    const state = pages[key] || { entries: [], done: false, loading: false };
    if (state.loading || state.done) return false;
    const loaded = taskMessageSourceEntries(node, mode);
    const lastEntry = loaded[loaded.length - 1];
    const before = String(lastEntry?.notification_id || "").trim();
    if (!before) return false;
    pages[key] = { ...state, loading: true };
    S.taskMessagePages = pages;
    renderMessageList(node);
    try {
        const payload = await ApiClient.getTaskNodeMessagePage(taskId, nodeId, {
            direction: mode,
            before,
            limit: TASK_MESSAGE_LIST_PAGE_SIZE,
        });
        if (String(S.currentTaskId || "").trim() !== taskId) return false;
        if (String(S.selectedNodeId || "").trim() !== nodeId) return false;
        const incoming = (Array.isArray(payload?.entries) ? payload.entries : [])
            .filter((entry) => entry && typeof entry === "object");
        const known = new Set(loaded.map((entry) => String(entry?.notification_id || "").trim()));
        const fresh = incoming.filter((entry) => !known.has(String(entry?.notification_id || "").trim()));
        const next = { ...(S.taskMessagePages || {}) };
        next[key] = {
            entries: [...(next[key]?.entries || []), ...fresh],
            done: payload?.has_more !== true,
            loading: false,
        };
        S.taskMessagePages = next;
        renderMessageList(S.currentNodeDetail);
        return true;
    } catch (error) {
        if (!isAbortLike(error)) {
            showToast({ title: "更早消息加载失败", text: error?.message || "Unknown error", kind: "error" });
        }
        const next = { ...(S.taskMessagePages || {}) };
        next[key] = { ...(next[key] || state), loading: false };
        S.taskMessagePages = next;
        renderMessageList(S.currentNodeDetail);
        return false;
    }
}

function spawnReviewRoundStatus(round = {}) {
    const allowedIndexes = Array.isArray(round?.allowed_indexes) ? round.allowed_indexes : [];
    const blockedSpecs = Array.isArray(round?.blocked_specs) ? round.blocked_specs : [];
    if (blockedSpecs.length && !allowedIndexes.length) return "error";
    if (allowedIndexes.length && !blockedSpecs.length) return "success";
    if (allowedIndexes.length || blockedSpecs.length) return "info";
    return "info";
}

function spawnSpecModeDescriptor(spec = null) {
    const mode = String(spec?.execution_policy?.mode || "").trim().toLowerCase();
    if (mode === "coverage") return { key: "coverage", label: "全面", icon: "layers" };
    return { key: "focus", label: "专注", icon: "target" };
}

// 没有子节点的候选必须说清"为什么没派生"：评审否决看 blocked_reason，创建闸门
// （深度/节点额度）看 creation_reject_reason，物化或运行失败看 runtime_error_text。
// 三档都为空时也要给一句兜底，不能让轮次记录只剩一句"无派生节点"。
function spawnEntryRejectText(entry = {}) {
    const reviewDecision = String(entry?.review_decision || "").trim().toLowerCase();
    const childNodeId = String(entry?.child_node_id || "").trim();
    if (reviewDecision === "blocked") {
        return String(entry?.blocked_reason || "").trim() || "派生评审未通过（未记录原因）";
    }
    if (childNodeId) return "";
    const gateReason = String(entry?.creation_reject_reason || "").trim();
    if (gateReason) return gateReason;
    const runtimeError = String(entry?.runtime_error_text || "").trim();
    if (runtimeError) return runtimeError;
    return "未创建子节点（未记录原因）";
}

function renderSpawnNodeItem(entry = {}, spec = null, childResult = null) {
    const childNodeId = String(entry?.child_node_id || "").trim();
    const goal = String(entry?.goal || spec?.goal || childNodeId || "未命名节点").trim();
    const mode = spawnSpecModeDescriptor(spec);
    const prompt = String(spec?.prompt || "").trim() || "暂无提示词";
    const nodeRef = renderTaskNodeRef(childNodeId, { relation: taskNodeRelationLabel(entry) });
    const rejectText = spawnEntryRejectText(entry);
    if (rejectText) {
        const isReviewBlocked = String(entry?.review_decision || "").trim().toLowerCase() === "blocked";
        const suggestion = String(entry?.blocked_suggestion || "").trim();
        return `
        <details class="spawn-node spawn-node--rejected"${childNodeId ? ` data-spawn-node-id="${esc(childNodeId)}"` : ""}>
            <summary class="spawn-node-summary">
                <span class="spawn-node-mode spawn-node-mode--${mode.key}"><i data-lucide="${mode.icon}"></i>${mode.label}</span>
                <span class="spawn-node-goal">${esc(goal)}</span>
                ${nodeRef || `<span class="spawn-node-reject-badge"><i data-lucide="ban"></i>${isReviewBlocked ? "已拦截" : "未创建"}</span>`}
            </summary>
            <div class="spawn-node-body">
                <div class="spawn-node-field">
                    <span class="spawn-node-label">提示词</span>
                    <div class="spawn-node-text">${esc(prompt)}</div>
                </div>
                <div class="spawn-node-field">
                    <span class="spawn-node-label">${isReviewBlocked ? "拦截原因" : "失败原因"}</span>
                    <div class="spawn-node-text">${esc(rejectText)}</div>
                </div>
                ${suggestion ? `<div class="spawn-node-field">
                    <span class="spawn-node-label">建议</span>
                    <div class="spawn-node-text">${esc(suggestion)}</div>
                </div>` : ""}
            </div>
        </details>
    `;
    }
    // 旧轮次没有 `direct_child_results`：条目自己的 runtime_error_text 就是失败原因。
    // 两者都空时不占位——没有验收结果就不该有那一栏。
    const acceptance = String(childResult?.check_result || entry?.runtime_error_text || "").trim();
    return `
        <details class="spawn-node" data-spawn-node-id="${esc(childNodeId)}">
            <summary class="spawn-node-summary">
                <span class="spawn-node-mode spawn-node-mode--${mode.key}"><i data-lucide="${mode.icon}"></i>${mode.label}</span>
                <span class="spawn-node-goal">${esc(goal)}</span>
                ${nodeRef || '<span class="spawn-node-id">未派生</span>'}
            </summary>
            <div class="spawn-node-body">
                <div class="spawn-node-field">
                    <span class="spawn-node-label">提示词</span>
                    <div class="spawn-node-text">${esc(prompt)}</div>
                </div>
                ${acceptance ? `<div class="spawn-node-field">
                    <span class="spawn-node-label">验收结果</span>
                    <div class="spawn-node-text">${esc(acceptance)}</div>
                </div>` : ""}
            </div>
        </details>
    `;
}

function spawnReviewRoundKey(round = {}, index = 0) {
    return String(round?.round_id || index).trim() || String(index);
}

function spawnReviewRoundChildIds(round = {}) {
    return (Array.isArray(round?.entries) ? round.entries : [])
        .map((entry) => String(entry?.child_node_id || "").trim())
        .filter(Boolean);
}

// 「查看树」：节点树改画「任务根 → 当前节点 + 本轮派生节点」，居中并高亮当前节点。
function openSpawnReviewRoundTree(roundId) {
    const node = S.currentNodeDetail;
    const nodeId = String(node?.node_id || "").trim();
    const key = String(roundId || "").trim();
    const rounds = Array.isArray(node?.spawn_review_rounds) ? node.spawn_review_rounds : [];
    const round = rounds.find((item, index) => spawnReviewRoundKey(item, index) === key);
    const childIds = spawnReviewRoundChildIds(round);
    if (!nodeId || !childIds.length) return false;
    if (typeof enterTaskTreeFocusView !== "function") return false;
    return enterTaskTreeFocusView({ nodeId, roundId: key, childIds });
}

function buildSpawnReviewTraceSteps(rounds = [], childResults = []) {
    const results = Array.isArray(childResults) ? childResults : [];
    // 派生记录与消息列表同向：最新一轮在最上面。后端按创建顺序正序下发，
    // 倒序在这里收口；「第N轮」兜底文案读 round_index，不随展示顺序位移。
    return (Array.isArray(rounds) ? rounds : []).slice().reverse().map((round, index) => {
        const reviewedAt = String(round?.reviewed_at || "").trim();
        const formattedReviewedAt = reviewedAt
            ? (typeof formatCompactTime === "function" ? formatCompactTime(reviewedAt) : reviewedAt)
            : "";
        const parsedRoundIndex = Number(round?.round_index);
        const roundOrdinal = Number.isFinite(parsedRoundIndex) && parsedRoundIndex > 0
            ? parsedRoundIndex
            : index + 1;
        const titleHead = formattedReviewedAt || `第${roundOrdinal}轮`;
        const specs = Array.isArray(round?.requested_specs) ? round.requested_specs : [];
        const specByIndex = new Map(
            specs.map((spec, specIndex) => [
                Number.isFinite(Number(spec?.index)) ? Number(spec.index) : specIndex,
                spec,
            ]),
        );
        const entries = (Array.isArray(round?.entries) ? round.entries : [])
            .filter((entry) => entry && typeof entry === "object");
        // 旧轮次可能只留下 blocked_specs 而没有对应条目：按候选下标补出来，
        // 否则整轮又会退化成一句"无派生节点"。
        const entryIndexes = new Set(entries.map((entry, entryIndex) => (
            Number.isFinite(Number(entry?.index)) ? Number(entry.index) : entryIndex
        )));
        const missingBlockedEntries = (Array.isArray(round?.blocked_specs) ? round.blocked_specs : [])
            .filter((item) => item && !entryIndexes.has(Number(item?.index)))
            .map((item) => {
                const specIndex = Number(item?.index);
                return {
                    index: specIndex,
                    goal: String(specByIndex.get(specIndex)?.goal || "").trim(),
                    review_decision: "blocked",
                    blocked_reason: String(item?.reason || "").trim(),
                    blocked_suggestion: String(item?.suggestion || "").trim(),
                };
            });
        const displayEntries = [...entries, ...missingBlockedEntries];
        const nodeItems = displayEntries.map((entry, entryIndex) => {
            const specIndex = Number.isFinite(Number(entry?.index)) ? Number(entry.index) : entryIndex;
            const childNodeId = String(entry?.child_node_id || "").trim();
            const childResult = childNodeId
                ? results.find((item) => String(item?.child_node_id || "").trim() === childNodeId) || null
                : null;
            return renderSpawnNodeItem(entry, specByIndex.get(specIndex) || null, childResult);
        }).join("");
        // 标题读数：派生出来的节点数 + 被拦下的候选数（评审否决与未创建分开数）。
        const rejectedEntries = displayEntries.filter((entry) => !!spawnEntryRejectText(entry));
        const createdCount = displayEntries.length - rejectedEntries.length;
        const blockedCount = rejectedEntries.filter((entry) => (
            String(entry?.review_decision || "").trim().toLowerCase() === "blocked"
        )).length;
        const uncreatedCount = rejectedEntries.length - blockedCount;
        const countParts = [];
        if (createdCount) countParts.push(`${createdCount} 个节点`);
        if (blockedCount) countParts.push(`${blockedCount} 个候选被拦截`);
        if (uncreatedCount) countParts.push(`${uncreatedCount} 个候选未创建`);
        const countText = countParts.length ? ` · ${countParts.join(" · ")}` : "";
        const roundKey = spawnReviewRoundKey(round, index);
        // 整轮候选都被拦下或没创建出来时没有子树可看，这一轮不挂「查看树」。
        const viewTreeHtml = spawnReviewRoundChildIds(round).length
            ? `<button type="button" class="spawn-review-view-tree" data-spawn-view-tree="${esc(roundKey)}" title="在节点树中查看本轮派生的子节点">查看树</button>`
            : "";
        return {
            traceKey: `spawn-review:${roundKey}`,
            title: `${titleHead}${countText}`,
            status: spawnReviewRoundStatus(round),
            showStatus: false,
            open: false,
            sideHtml: viewTreeHtml,
            bodyHtml: nodeItems
                ? `<div class="spawn-node-list">${nodeItems}</div>`
                : '<div class="empty-state task-trace-empty">本轮无派生节点</div>',
        };
    });
}

function jumpToTaskNodeDetail(nodeId) {
    const key = String(nodeId || "").trim();
    if (!key) return;
    const node = (typeof findTreeNode === "function" ? findTreeNode(S.treeView, key) : null)
        || (typeof treeSnapshotNode === "function" ? treeSnapshotNode(key) : null)
        || S.taskNodeDetails?.[key]
        || null;
    if (!node) {
        if (typeof showToast === "function") {
            showToast({ title: "无法打开节点", text: `节点 ${key} 当前不在任务树中`, kind: "warn" });
        }
        return;
    }
    const previousNodeId = String(S.selectedNodeId || "").trim();
    if (previousNodeId && previousNodeId !== key && typeof stashTaskDetailViewState === "function") {
        stashTaskDetailViewState({ nodeId: previousNodeId });
    }
    S.selectedNodeId = key;
    if (typeof syncExecutionTreeSelection === "function") syncExecutionTreeSelection(previousNodeId, key);
    if (typeof showAgent === "function") void showAgent(node, { preserveViewState: false, forceRefresh: true });
    // 详情先开；定位/居中在后台做，不阻塞抽屉（隐藏窗口里 rAF 可能不跑）。
    if (typeof locateTaskNode === "function") {
        void locateTaskNode(key).catch(() => null);
    }
}

// 发出列表里的会话药丸：先切到 CEO 视图，再按完整会话键激活该会话。
// 渠道会话（ext:/china:）不在本地会话目录里，activateCeoSession 按前缀归车道，
// 所以这里不做「目录里有没有」的前置判断。
function jumpToCeoSession(sessionId) {
    const key = String(sessionId || "").trim();
    if (!key) return;
    if (typeof switchView === "function") switchView("ceo");
    if (typeof activateCeoSession !== "function") return;
    void activateCeoSession(key);
}

function syncTaskMessageTabs() {
    const tabs = U.adMessageTabs;
    if (!tabs) return;
    const mode = S.taskMessageViewMode === "outbox" ? "outbox" : "inbox";
    tabs.querySelectorAll("[data-message-tab]").forEach((button) => {
        const active = String(button.dataset.messageTab || "") === mode;
        button.classList.toggle("is-active", active);
        button.setAttribute("aria-selected", active ? "true" : "false");
    });
}

function setTaskMessageViewMode(mode) {
    const next = String(mode || "").trim() === "outbox" ? "outbox" : "inbox";
    if ((S.taskMessageViewMode === "outbox" ? "outbox" : "inbox") === next) return;
    S.taskMessageViewMode = next;
    syncTaskMessageTabs();
    if (S.currentNodeDetail) renderMessageList(S.currentNodeDetail);
}

function bindTaskMessageTabs() {
    const tabs = U.adMessageTabs;
    if (!tabs || tabs.dataset.bound === "true") {
        syncTaskMessageTabs();
        return;
    }
    tabs.dataset.bound = "true";
    tabs.addEventListener("click", (event) => {
        const button = event.target instanceof Element ? event.target.closest("[data-message-tab]") : null;
        if (!(button instanceof HTMLElement)) return;
        setTaskMessageViewMode(button.dataset.messageTab);
    });
    syncTaskMessageTabs();
}

function renderMessageList(node, { viewState = null } = {}) {
    if (!U.adMessages) return false;
    // chatbox 回投轮询跟随节点详情面板：这里覆盖选中/刷新/切节点的全部路径。
    if (typeof syncChatboxReplyState === "function") syncChatboxReplyState();
    const effectiveViewState = normalizeTaskDetailViewState(viewState || captureTaskDetailViewState());
    const preservedScrollTop = Number(effectiveViewState?.messageScrollTop || 0);
    const { mode: messageMode, total: totalMessages, shown: shownMessages, hasMore: hasMoreMessages, loading: loadingMoreMessages, steps: stepDescriptors } = activeTaskMessageListSteps(node);
    const isOutbox = messageMode === "outbox";
    const emptyText = isOutbox ? "当前节点暂无发出消息" : "当前节点暂无消息";
    const steps = stepDescriptors.map((step, index) => renderTraceStep({
        ...step,
        open: resolveTraceStepOpenState(
            step,
            {
                traceItems: Array.isArray(effectiveViewState?.messageItems) ? effectiveViewState.messageItems : [],
            },
            index,
        ),
    }));
    // 「加载更多消息」行跟在已铺开的窗口之后（列表新→旧，更旧的在底部）。
    // 它进渲染签名：窗口读数变化会换掉这一行的剩余数，不重绘就会停在旧值上。
    const moreRowHtml = renderMessageListMoreRow(node, {
        mode: messageMode,
        total: totalMessages,
        shown: shownMessages,
        hasMore: hasMoreMessages,
        loading: loadingMoreMessages,
    });
    let traceList = U.adMessages.querySelector(".task-trace-list");
    if (!(traceList instanceof HTMLElement)) {
        traceList = document.createElement("div");
        traceList.className = "task-trace-list";
        U.adMessages.replaceChildren();
        U.adMessages.appendChild(traceList);
    }
    const renderSignature = `${messageMode}:${moreRowHtml}:${buildTraceRenderSignature(stepDescriptors)}`;
    const renderNodeId = String(node?.node_id || "").trim();
    const shouldReplace = traceList.dataset.renderSignature !== renderSignature
        || traceList.dataset.renderNodeId !== renderNodeId;
    if (shouldReplace) {
        // 替换前占住当前高度：innerHTML 换掉那一瞬列表会归零，浏览器把 scrollTop
        // 夹到新的 maxTop；撑住之后夹取根本不发生。
        holdTaskDetailListHeight(traceList);
        traceList.innerHTML = steps.length
            ? `${steps.join("")}${moreRowHtml}`
            : `<div class="empty-state task-trace-empty">${esc(emptyText)}</div>`;
        traceList.dataset.renderSignature = renderSignature;
        traceList.dataset.renderNodeId = renderNodeId;
        releaseTaskDetailListHeight(traceList);
        // 状态图标与节点 id 药丸是 lucide 占位，重建后立即水合（切 tab 时 showAgent 不会再兜底）。
        if (typeof icons === "function") icons();
    }
    bindTaskMessageTabs();
    bindTaskTraceListInteractions(traceList);
    // 标题计数读该方向的全量条数，不数窗口：窗口只是渲染预算，不是消息总数。
    renderMessageHeading(totalMessages);
    syncNoticeComposerState();
    if (shouldReplace) {
        const currentTraceList = U.adMessages?.querySelector(".task-trace-list");
        if (currentTraceList instanceof HTMLElement) {
            applyTaskListScrollTop(currentTraceList, preservedScrollTop);
        }
    }
    return shouldReplace;
}

// 派生记录走自己的窄车道：详情响应不带它（实盘 183 轮 864 KB，其中大半是展开才用到的
// 子节点提示词）。落地后写回节点详情缓存与当前详情，这一区就地重画一次。
async function loadNodeSpawnReviewRounds(node) {
    const nodeId = String(node?.node_id || "").trim();
    const taskId = String(S.currentTaskId || "").trim();
    if (!nodeId || !taskId) return null;
    if (!S.taskNodeSpawnRounds) S.taskNodeSpawnRounds = {};
    const key = `${taskId}:${nodeId}`;
    const state = S.taskNodeSpawnRounds[key];
    if (state?.loading || state?.failed) return null;
    if (Array.isArray(state?.rounds)) {
        applyNodeSpawnReviewRounds(taskId, nodeId, state.rounds);
        return state.rounds;
    }
    S.taskNodeSpawnRounds[key] = { loading: true };
    try {
        const payload = await ApiClient.getTaskNodeSpawnRounds(taskId, nodeId);
        const rounds = Array.isArray(payload?.spawn_review_rounds) ? payload.spawn_review_rounds : [];
        S.taskNodeSpawnRounds[key] = { rounds };
        applyNodeSpawnReviewRounds(taskId, nodeId, rounds);
        return rounds;
    } catch (error) {
        S.taskNodeSpawnRounds[key] = { failed: true };
        return null;
    }
}

function applyNodeSpawnReviewRounds(taskId, nodeId, rounds) {
    if (String(S.currentTaskId || "").trim() !== taskId) return;
    const cached = S.taskNodeDetails?.[nodeId];
    if (cached && typeof cached === "object") {
        S.taskNodeDetails = { ...S.taskNodeDetails, [nodeId]: { ...cached, spawn_review_rounds: rounds } };
    }
    if (String(S.currentNodeDetail?.node_id || "").trim() !== nodeId) return;
    S.currentNodeDetail = { ...S.currentNodeDetail, spawn_review_rounds: rounds };
    // 这一区可能正在被外层渲染：它触发补数后还会用自己那份（还没有轮次的）结果把列表盖回
    // 占位。补画排到微任务，等外层这一趟走完再画。
    queueMicrotask(() => {
        if (String(S.currentNodeDetail?.node_id || "").trim() !== nodeId) return;
        renderSpawnReviewTrace(S.currentNodeDetail);
    });
}

function renderSpawnReviewTrace(node, { viewState = null } = {}) {
    if (!U.adSpawnReviews) return false;
    const effectiveViewState = normalizeTaskDetailViewState(viewState || captureTaskDetailViewState());
    const preservedScrollTop = Number(effectiveViewState?.spawnReviewScrollTop || 0);
    // 详情响应不带这一块：窄车道已落地就直接用缓存画，没落地先画占位再补（见
    // loadNodeSpawnReviewRounds）。
    const laneKey = `${String(S.currentTaskId || "").trim()}:${String(node?.node_id || "").trim()}`;
    const laneRounds = S.taskNodeSpawnRounds?.[laneKey]?.rounds;
    const hasRounds = Array.isArray(node?.spawn_review_rounds) || Array.isArray(laneRounds);
    const rounds = Array.isArray(node?.spawn_review_rounds) ? node.spawn_review_rounds : (laneRounds || []);
    if (!hasRounds) void loadNodeSpawnReviewRounds(node);
    const stepDescriptors = buildSpawnReviewTraceSteps(rounds, node?.direct_child_results);
    const steps = stepDescriptors.map((step, index) => renderTraceStep({
        ...step,
        open: resolveTraceStepOpenState(
            step,
            {
                traceItems: Array.isArray(effectiveViewState?.spawnReviewItems) ? effectiveViewState.spawnReviewItems : [],
            },
            index,
        ),
    }));
    let traceList = U.adSpawnReviews.querySelector(".task-trace-list");
    if (!(traceList instanceof HTMLElement)) {
        traceList = document.createElement("div");
        traceList.className = "task-trace-list";
        U.adSpawnReviews.replaceChildren();
        U.adSpawnReviews.appendChild(traceList);
    }
    const renderSignature = buildTraceRenderSignature(stepDescriptors);
    const renderNodeId = String(node?.node_id || "").trim();
    const shouldReplace = traceList.dataset.renderSignature !== renderSignature
        || traceList.dataset.renderNodeId !== renderNodeId;
    if (shouldReplace) {
        holdTaskDetailListHeight(traceList);
        traceList.innerHTML = steps.length
            ? steps.join("")
            : hasRounds
                ? '<div class="empty-state task-trace-empty">当前节点暂无派生记录</div>'
                : '<div class="empty-state task-trace-empty">正在加载派生记录…</div>';
        traceList.dataset.renderSignature = renderSignature;
        traceList.dataset.renderNodeId = renderNodeId;
        releaseTaskDetailListHeight(traceList);
        if (typeof icons === "function") icons();
    }
    bindTaskTraceListInteractions(traceList);
    renderSpawnReviewHeading(stepDescriptors.length);
    if (shouldReplace) {
        const currentTraceList = U.adSpawnReviews?.querySelector(".task-trace-list");
        if (currentTraceList instanceof HTMLElement) {
            applyTaskListScrollTop(currentTraceList, preservedScrollTop);
        }
    }
    return shouldReplace;
}

function traceStatusLabel(status) {
    return ({
        info: "信息",
        running: "进行中",
        success: "成功",
        error: "失败",
        warning: "需处理",
        interrupted: "已中断",
    }[String(status || "")] || "信息");
}

function capTraceFieldBody(text) {
    // 封顶函数住在 app.js（那里是取数车道），这里按存在性调用：单独加载
    // task_view 的 harness 与 legacy 页面都还在渲染这些字段。
    const value = String(text ?? "");
    return typeof capTraceDisplayText === "function" ? capTraceDisplayText(value) : value;
}

function renderTraceLabelRow(label, { copyable = false, fullViewRef = "", loadMore = false } = {}) {
    // 字段标题行:需要时在标题旁挂一个复制按钮,点击复制下方代码块内容。
    const copyTitle = `复制 ${String(label || "").trim()}`.trim();
    const copyMarkup = copyable
        ? `<button type="button" class="task-trace-copy" aria-label="${esc(copyTitle)}" title="${esc(copyTitle)}"><i data-lucide="copy"></i></button>`
        : "";
    const fullViewMarkup = fullViewRef
        ? `<button type="button" class="task-trace-copy task-trace-full-view" data-full-view-ref="${esc(fullViewRef)}" aria-label="查看完整内容" title="查看完整内容"><i data-lucide="eye"></i></button>`
        : "";
    const loadMoreMarkup = loadMore
        ? `<button type="button" class="task-trace-copy task-trace-more" data-trace-more="" hidden aria-label="继续加载下一段" title="继续加载下一段"><i data-lucide="chevrons-down"></i></button>`
        : "";
    return `
        <div class="task-trace-label-row">
            <span class="task-trace-label">${esc(label)}</span>
            ${copyMarkup}
            ${fullViewMarkup}
            ${loadMoreMarkup}
        </div>
    `;
}

function renderTraceField(label, value, emptyText = "暂无内容", { decodeEscapes = false, copyable = false, argumentsLookupId = "", argumentsScope = null, pathTarget = null } = {}) {
    const text = capTraceFieldBody(readableText(value, { decodeEscapes, emptyText }));
    const lookupId = String(argumentsLookupId || "").trim();
    const lookupAttr = lookupId ? ` data-arguments-lookup="${esc(lookupId)}"` : "";
    // 回取作用域跟着 lookup 一起挂：会话轨道没有它就走 frontdoor 账本，
    // 节点详情带节点 id 才走节点自己的窄口。
    const scopeNodeId = String(argumentsScope?.nodeId || "").trim();
    const scopeAttrs = lookupId && scopeNodeId
        ? ` data-arguments-node-id="${esc(scopeNodeId)}" data-arguments-task-id="${esc(String(argumentsScope?.taskId || ""))}"`
        : "";
    const targetPath = String(pathTarget?.path || "").trim();
    const buttonHtml = targetPath ? tracePathButtonHtml(targetPath, pathTarget) : "";
    // 代码框自己记下路径与读取范围：正文被水合/续写整段重写后，装饰道按这几个值
    // 把查看钮插回同一行路径后面（见 decorateTraceCodePathButton）。
    const pathAttrs = targetPath
        ? ` data-trace-path="${esc(targetPath)}" data-trace-path-href="${esc(String(pathTarget?.href || ""))}"`
            + (pathTarget?.startLine ? ` data-trace-read-start-line="${pathTarget.startLine}"` : "")
            + (pathTarget?.endLine ? ` data-trace-read-end-line="${pathTarget.endLine}"` : "")
            + (pathTarget?.startChar ? ` data-trace-read-start-char="${pathTarget.startChar}"` : "")
            + (pathTarget?.endChar ? ` data-trace-read-end-char="${pathTarget.endChar}"` : "")
        : "";
    const bodyHtml = buttonHtml ? injectTracePathButton(esc(text), targetPath, buttonHtml) : esc(text);
    return `
        <div class="task-trace-field">
            ${renderTraceLabelRow(label, { copyable })}
            <div class="code-block task-trace-code"${lookupAttr}${scopeAttrs}${pathAttrs} data-empty-text="${esc(String(emptyText || ""))}">${bodyHtml}</div>
        </div>
    `;
}

function renderTraceOutputField(label, value, outputRef = "", emptyText = "暂无内容", { decodeEscapes = false, copyable = false } = {}) {
    const text = capTraceFieldBody(readableText(value, { decodeEscapes, emptyText }));
    const normalizedRef = String(outputRef || "").trim();
    const refAttrs = normalizedRef
        ? ` data-output-ref="${esc(normalizedRef)}" data-empty-text="${esc(String(emptyText || ""))}"`
        : ` data-empty-text="${esc(String(emptyText || ""))}"`;
    return `
        <div class="task-trace-field">
            ${renderTraceLabelRow(label, { copyable, fullViewRef: normalizedRef, loadMore: !!normalizedRef })}
            <div class="code-block task-trace-code task-trace-output-value"${refAttrs}>${esc(text)}</div>
        </div>
    `;
}

// 输出框的水合是异步的：整段重建后先按预览还原一次滚动偏移，水合落地后内容变高、
// 之前被预览夹住的那一段要再放一次。所有水合 promise 记在这里，还原道等这一批全部落地
// 再补一次（见 org_graph_app.js 的 restoreTaskDetailViewState）。
const TRACE_HYDRATION_PROMISES = new Set();

function trackTraceHydration(promise) {
    if (!promise || typeof promise.then !== "function") return promise;
    TRACE_HYDRATION_PROMISES.add(promise);
    const settle = () => TRACE_HYDRATION_PROMISES.delete(promise);
    promise.then(settle, settle);
    return promise;
}

function whenTraceHydrationSettled() {
    return Promise.allSettled([...TRACE_HYDRATION_PROMISES]);
}

function hydrateTraceOutputBlocks(root) {
    if (!(root instanceof HTMLElement)) return;
    if (typeof ensureTraceOutputCodeBlockContent !== "function") return;
    const selector = ".task-trace-output-value[data-output-ref]";
    const outputBlocks = Array.from(root.querySelectorAll(selector));
    if (!outputBlocks.length) {
        const single = root.querySelector(selector);
        if (single instanceof HTMLElement) outputBlocks.push(single);
    }
    outputBlocks.forEach((block) => {
        if (!(block instanceof HTMLElement)) return;
        void trackTraceHydration(ensureTraceOutputCodeBlockContent(block));
    });
    if (typeof ensureTraceArgumentsCodeBlockContent !== "function") return;
    Array.from(root.querySelectorAll(".task-trace-code[data-arguments-lookup]")).forEach((block) => {
        if (!(block instanceof HTMLElement) || block.dataset.outputHydrated === "true") return;
        void trackTraceHydration(ensureTraceArgumentsCodeBlockContent(block));
    });
    // 面板刚落地时路径钮已随 HTML 渲染；正文被水合换成全文后要再插一次
    // （按钮不在正文里，textContent 不变，复制仍拿整段参数）。
    Array.from(root.querySelectorAll(".task-trace-code[data-trace-path]")).forEach((block) => {
        if (block instanceof HTMLElement) decorateTraceCodePathButton(block);
    });
}

function setTraceCopyButtonIcon(button, iconName) {
    if (!(button instanceof HTMLButtonElement)) return;
    button.innerHTML = `<i data-lucide="${esc(iconName)}"></i>`;
    if (typeof icons === "function") icons(true);
}

function flashTraceCopyButton(button, succeeded = true) {
    // 复制结果反馈:短暂换成 check/x 图标,1.4s 后恢复 copy 图标。
    if (!(button instanceof HTMLButtonElement)) return;
    const previousTimer = traceCopyFlashTimers.get(button);
    if (previousTimer) window.clearTimeout(previousTimer);
    setTraceCopyButtonIcon(button, succeeded ? "check" : "x");
    button.classList.toggle("is-copied", !!succeeded);
    button.classList.toggle("is-copy-failed", !succeeded);
    traceCopyFlashTimers.set(button, window.setTimeout(() => {
        traceCopyFlashTimers.delete(button);
        if (!(button instanceof HTMLButtonElement)) return;
        setTraceCopyButtonIcon(button, "copy");
        button.classList.remove("is-copied", "is-copy-failed");
    }, 1400));
}

async function resolveTraceFieldCopyText(code) {
    if (!(code instanceof HTMLElement)) return "";
    // note 正文在面板里按 Markdown 渲染过：复制要的是原文（含 `##`、`**`），
    // 渲染后的可见文字只作兜底。
    const explicit = String(code.dataset?.copyText || "");
    if (explicit) return explicit;
    // 入参：显示面按一屏封顶过，DOM 里那句已经不是全量，复制一律按 call_id
    // 回取账本原文（同一份缓存，不再打网络）；取不到才退回屏幕上的文本。
    const lookupId = String(code.dataset.argumentsLookup || "").trim();
    if (lookupId && typeof getTraceArgumentsContentByCallId === "function") {
        try {
            const scope = typeof traceArgumentsScopeFromElement === "function"
                ? traceArgumentsScopeFromElement(code)
                : null;
            const fullText = String(await getTraceArgumentsContentByCallId(lookupId, scope) || "").trim();
            if (fullText) return fullText;
        } catch {
            // 终态缺失（404）等：留屏幕上那份提示可复制。
        }
    }
    // 懒加载输出块：复制走的是这条车道已经取到的那一屏正文（服务端行窗），
    // 整份不在这里搬——要全文用「查看完整」，它把渲染交给浏览器自己的新标签页。
    if (code.dataset.outputRef && code.dataset.outputHydrated !== "true"
        && typeof ensureTraceOutputCodeBlockContent === "function") {
        return String(await ensureTraceOutputCodeBlockContent(code) || "");
    }
    return String(code.textContent || "");
}

async function copyTraceFieldValue(button, label) {
    const field = button instanceof HTMLElement ? button.closest(".task-trace-field") : null;
    const code = field instanceof HTMLElement
        ? (field.querySelector(".task-trace-code") || field.querySelector(".task-trace-note-markdown"))
        : null;
    const fieldLabel = String(label || "").trim() || "内容";
    const emptyText = String(code?.dataset?.emptyText || "").trim();
    let text = String(await resolveTraceFieldCopyText(code) || "").trim();
    if (!text || (emptyText && text === emptyText)) text = "";
    if (!text) {
        flashTraceCopyButton(button, false);
        if (typeof showToast === "function") {
            showToast({ title: "没有可复制的内容", text: `${fieldLabel}当前为空。`, kind: "error" });
        }
        return;
    }
    const copied = typeof copyTextToClipboard === "function" && await copyTextToClipboard(text);
    flashTraceCopyButton(button, !!copied);
    if (typeof showToast === "function") {
        showToast({
            title: copied ? "已复制" : "复制失败",
            text: copied ? `${fieldLabel}已复制到剪贴板。` : "请手动选中文本后复制。",
            kind: copied ? "success" : "error",
        });
    }
}

function bindTraceFieldCopyActions(traceList) {
    // 与 bindTraceRoundToolStrips 一样按轨道根元素做一次委托绑定:
    // 内容重建(innerHTML 替换)不会丢失监听,通过 dataset 标记防重复绑定。
    if (!(traceList instanceof HTMLElement) || traceList.dataset.traceCopyBindings === "true") return;
    traceList.dataset.traceCopyBindings = "true";
    traceList.addEventListener("click", (event) => {
        const origin = event.target instanceof Element ? event.target : null;
        if (origin && typeof origin.closest === "function") {
            const fullView = origin.closest("[data-full-view-ref]");
            if (fullView && traceList.contains(fullView)) {
                event.preventDefault();
                event.stopPropagation();
                const ref = String(fullView.dataset?.fullViewRef || "").trim();
                if (ref && typeof openMediaViewer === "function") {
                    openMediaViewer({ mode: "content", title: "完整内容", outputRef: ref });
                }
                return;
            }
            const more = origin.closest("[data-trace-more]");
            if (more && traceList.contains(more)) {
                event.preventDefault();
                event.stopPropagation();
                if (typeof loadMoreTraceOutputBlock === "function") void loadMoreTraceOutputBlock(more);
                return;
            }
        }
        const button = event.target instanceof Element ? event.target.closest(".task-trace-copy") : null;
        if (!(button instanceof HTMLButtonElement) || !traceList.contains(button)) return;
        event.preventDefault();
        event.stopPropagation();
        const field = button.closest(".task-trace-field");
        const label = String(field?.querySelector?.(".task-trace-label")?.textContent || "").trim() || "内容";
        void copyTraceFieldValue(button, label);
    });
}

function renderLiveToolFields(toolCalls) {
    return toolCalls.map((step, index) => [
        renderTraceField(`Tool ${index + 1}`, `${step.tool_name || "tool"} [${step.status}]`, "No tool name"),
        renderTraceField(
            "Timing",
            [step.started_at, step.finished_at, Number.isFinite(step.elapsed_seconds) ? `${step.elapsed_seconds}s` : ""].filter(Boolean).join(" | "),
            "No timing",
        ),
    ].join("")).join("");
}

function renderLiveChildFields(childPipelines) {
    return childPipelines.map((step, index) => [
        renderTraceField(`Pipeline ${index + 1}`, `${step.goal || "(no goal)"} [${step.status}]`, "No child goal"),
        renderTraceField(
            "Nodes",
            [step.child_node_id ? `child=${step.child_node_id}` : "", step.acceptance_node_id ? `accept=${step.acceptance_node_id}` : ""]
                .filter(Boolean)
                .join(" | "),
            "No node ids yet",
        ),
        renderTraceField(
            "Check",
            `${step.check_status || "pending"}${step.started_at || step.finished_at ? ` | ${[step.started_at, step.finished_at].filter(Boolean).join(" -> ")}` : ""}`,
            "No check state",
        ),
    ].join("")).join("");
}

function buildTraceRenderSignature(stepDescriptors) {
    return (Array.isArray(stepDescriptors) ? stepDescriptors : []).map((step) => [
        String(step?.traceKey || ""),
        String(step?.title || ""),
        String(step?.status || ""),
        String(step?.bodyHtml || ""),
        String(step?.text || ""),
        String(step?.sideHtml || ""),
        step?.textOnly === true ? "1" : "0",
    ].join("\u0002")).join("\u0001");
}

function renderInitialPromptBox(step, node) {
    if (!U.adInitialPrompt || !step) return false;
    const nodeKey = `${S.currentTaskId || ""}:${node?.node_id || ""}`;
    const existing = U.adInitialPrompt.querySelector("details");
    const keepOpen = U.adInitialPrompt.dataset.renderNodeId === nodeKey && existing
        ? !!existing.open
        : false;
    const html = renderTraceStep({ ...step, open: keepOpen });
    if (U.adInitialPrompt.dataset.renderSignature === html
        && U.adInitialPrompt.dataset.renderNodeId === nodeKey) {
        return false;
    }
    U.adInitialPrompt.innerHTML = html;
    U.adInitialPrompt.dataset.renderSignature = html;
    U.adInitialPrompt.dataset.renderNodeId = nodeKey;
    const details = U.adInitialPrompt.querySelector("details");
    details?.addEventListener("toggle", () => {
        if (U.adInitialPrompt?.dataset.renderNodeId !== nodeKey) return;
        U.adInitialPrompt.dataset.open = details.open ? "true" : "false";
    });
    return true;
}

// 「加载更早轮次」：full 档轨迹按整轮窗口下发，窗口之外的更早轮次按 before_seq
// 向前翻页现取，前插进缓存详情后走 showAgent 的既有重绘道——展开态与滚动位置由
// 捕获/还原机制接管。契约见 docs/architecture/web-and-admin.md
// 「Node Detail Trace Turn Window And Narrow Lanes Contract」。
const TASK_TRACE_EARLIER_PAGE_TURNS = 200;

function taskTraceEarlierRemainingTurns(node) {
    const traceWindow = node?.execution_trace_window;
    if (!traceWindow || typeof traceWindow !== "object" || traceWindow.truncated !== true) return 0;
    const total = Number(traceWindow.total_turns);
    const loaded = Number(traceWindow.window_turns);
    if (total > 0 && total > loaded) return total - loaded;
    // 没有窗口读数时按最早一轮的 seq 推早轮数（seq 从 1 起）。
    const firstSeq = Number(traceWindow.first_seq);
    return firstSeq > 1 ? firstSeq - 1 : 0;
}

function taskTraceEarlierButtonLabel(remaining, loading) {
    return loading ? "正在加载更早轮次…" : `加载更早轮次（还剩约 ${remaining} 轮）`;
}

function renderTraceEarlierTurnsRow(node) {
    const remaining = taskTraceEarlierRemainingTurns(node);
    const nodeId = String(node?.node_id || "").trim();
    if (!(remaining > 0) || !nodeId) return "";
    const loading = !!S.taskTraceEarlierRequests?.[`${String(S.currentTaskId || "").trim()}:${nodeId}`];
    return `
        <div class="task-trace-earlier">
            <button type="button" class="task-trace-earlier-btn" data-trace-earlier="${esc(nodeId)}" data-remaining-turns="${remaining}"${loading ? " disabled" : ""}>${esc(taskTraceEarlierButtonLabel(remaining, loading))}</button>
        </div>
    `;
}

function paintTaskTraceEarlierButton(nodeId, loading) {
    const button = U.adFlow?.querySelector(".task-trace-earlier-btn");
    if (!(button instanceof HTMLElement)) return;
    if (String(button.dataset.traceEarlier || "").trim() !== String(nodeId || "").trim()) return;
    button.disabled = loading;
    button.textContent = taskTraceEarlierButtonLabel(Number(button.dataset.remainingTurns) || 0, loading);
}

async function loadEarlierTraceTurns(nodeId) {
    const key = String(nodeId || "").trim();
    const taskId = String(S.currentTaskId || "").trim();
    if (!taskId || !key) return false;
    if (String(S.selectedNodeId || "").trim() !== key) return false;
    const requestKey = `${taskId}:${key}`;
    // 在飞防重入：连点只发一拍，翻页锚点由已加载最早一轮决定，并发两拍会取回同一页。
    if (S.taskTraceEarlierRequests?.[requestKey]) return false;
    const beforeSeq = Number(S.taskNodeDetails?.[key]?.execution_trace_window?.first_seq);
    if (!(beforeSeq > 0)) return false;
    const request = (async () => {
        try {
            const payload = await ApiClient.getTaskNodeTraceTurns(taskId, key, {
                beforeSeq,
                limit: TASK_TRACE_EARLIER_PAGE_TURNS,
            });
            // 换任务/换节点后这一页没有落点：缓存与选中节点都已经不是请求时那个。
            if (String(S.currentTaskId || "").trim() !== taskId) return false;
            if (String(S.selectedNodeId || "").trim() !== key) return false;
            const detail = S.taskNodeDetails?.[key] || null;
            const traceWindow = detail?.execution_trace_window;
            const turns = (Array.isArray(payload?.turns) ? payload.turns : [])
                .filter((turn) => turn && typeof turn === "object");
            // 在飞期间缓存被更新的全量详情换掉（锚点已变）时丢弃这一页：前插会留下缺口。
            if (!detail || !traceWindow || Number(traceWindow.first_seq) !== beforeSeq) return false;
            if (!turns.length) return false;
            const trace = detail.execution_trace && typeof detail.execution_trace === "object" ? detail.execution_trace : {};
            const cachedTurns = Array.isArray(trace.turns) ? trace.turns : [];
            const merged = {
                ...detail,
                execution_trace: { ...trace, turns: [...turns, ...cachedTurns] },
                execution_trace_window: {
                    ...traceWindow,
                    first_seq: Number(payload?.next_before_seq) || Number(turns[0]?.seq) || traceWindow.first_seq,
                    window_turns: turns.length + cachedTurns.length,
                    truncated: payload?.has_more === true,
                },
            };
            S.taskNodeDetails = { ...S.taskNodeDetails, [key]: merged };
            if (String(S.currentNodeDetail?.node_id || "").trim() === key) S.currentNodeDetail = merged;
            if (typeof showAgent === "function") {
                const selected = (typeof findTreeNode === "function" ? findTreeNode(S.treeView, key) : null)
                    || { node_id: key, title: key, state: "in_progress" };
                await showAgent(selected, { preserveViewState: true });
            }
            return true;
        } catch (error) {
            if (!isAbortLike(error)) {
                showToast({ title: "更早轮次加载失败", text: error?.message || "Unknown error", kind: "error" });
            }
            return false;
        } finally {
            const nextRequests = { ...(S.taskTraceEarlierRequests || {}) };
            if (nextRequests[requestKey] === request) delete nextRequests[requestKey];
            S.taskTraceEarlierRequests = nextRequests;
            paintTaskTraceEarlierButton(key, false);
        }
    })();
    S.taskTraceEarlierRequests = { ...(S.taskTraceEarlierRequests || {}), [requestKey]: request };
    paintTaskTraceEarlierButton(key, true);
    return request;
}

function renderExecutionTrace(node, { viewState = null } = {}) {
    if (!U.adFlow) return;
    const effectiveViewState = normalizeTaskDetailViewState(viewState || captureTaskDetailViewState());
    const preservedTraceScrollTop = Number(effectiveViewState?.traceScrollTop || 0);
    const liveFrameMap = liveFramesByNodeId();
    const fallbackLiveFrame = liveFrameMap.get(String(node?.node_id || "").trim()) || null;
    const trace = node?.executionTrace || buildNodeExecutionTrace(node, node, fallbackLiveFrame);
    // 流程框头部用量每次重建都回填：切节点时的 loading 清空不会把它永久留在空态。
    if (U.adTokenSummary && typeof taskFlowUsageText === "function") {
        U.adTokenSummary.textContent = taskFlowUsageText(node, trace);
    }
    const allStepDescriptors = buildExecutionTraceSteps(trace, node, {
        // 入参回取要认节点：会话轨道的面板没有这两个 id，走 frontdoor 账本。
        argumentsScope: {
            taskId: String(node?.task_id || S.currentTaskId || "").trim(),
            nodeId: String(node?.node_id || "").trim(),
        },
    });
    const initialPromptStep = allStepDescriptors.find((step) => String(step?.traceKey || "") === "initial_prompt") || null;
    // 初始提示词独立成框，Execution Flow 只装中途文本与工具调用。
    // 没有独立宿主（旧页面/单测桩）时仍留在列表里，行为与改造前一致。
    const splitInitialPrompt = !!(U.adInitialPrompt && initialPromptStep);
    if (splitInitialPrompt) renderInitialPromptBox(initialPromptStep, node);
    const stepDescriptors = splitInitialPrompt
        ? allStepDescriptors.filter((step) => step !== initialPromptStep)
        : allStepDescriptors;
    const steps = stepDescriptors.map((step, index) => renderTraceStep({
        ...step,
        open: resolveTraceStepOpenState(step, effectiveViewState, index),
    }));
    let traceList = U.adFlow.querySelector(".task-trace-list");
    if (!(traceList instanceof HTMLElement)) {
        traceList = document.createElement("div");
        traceList.className = "task-trace-list";
        U.adFlow.replaceChildren();
        U.adFlow.appendChild(traceList);
    }
    // 「加载更早轮次」行落在列表最顶部（初始提示词之上）：它翻的是比已加载最早一轮
    // 更早的轮次，位置必须与轮次顺序老→新一致。行本身进渲染签名，加载态与剩余数变化才重绘。
    const earlierRowHtml = renderTraceEarlierTurnsRow(node);
    const renderSignature = [earlierRowHtml, buildTraceRenderSignature(stepDescriptors)].join("\u0001");
    const renderNodeId = String(node?.node_id || "").trim();
    const shouldReplace = traceList.dataset.renderSignature !== renderSignature
        || traceList.dataset.renderNodeId !== renderNodeId;
    if (shouldReplace) {
        const rowsHtml = [earlierRowHtml, ...steps].filter(Boolean).join("");
        holdTaskDetailListHeight(traceList);
        traceList.innerHTML = rowsHtml
            || '<div class="empty-state task-trace-empty">暂无执行流程</div>';
        traceList.dataset.renderSignature = renderSignature;
        traceList.dataset.renderNodeId = renderNodeId;
        releaseTaskDetailListHeight(traceList);
    }
    renderFlowHeading();
    renderLatestThinkingLine(trace);
    const traceItems = Array.from(traceList.querySelectorAll(".task-trace-step"));
    traceItems.forEach((item) => {
        if (!(item instanceof HTMLElement)) return;
        const runtimeEl = item.querySelector(".task-trace-runtime");
        if (runtimeEl instanceof HTMLElement) updateRuntimeBadge(item, runtimeEl);
    });
    bindTraceRoundToolStrips(traceList);
    bindTraceOutputAutoLoad(traceList);
    bindTurnToolWheelAutoScroll(traceList);
    bindTaskFlowBoxAutoReveal();
    bindTraceFieldCopyActions(traceList);
    bindTaskTraceListInteractions(traceList);
    traceItems.filter((item) => item instanceof HTMLElement && item.open).forEach((item) => hydrateTraceOutputBlocks(item));
    refreshTaskDetailScrollRegions();
    if (effectiveViewState && shouldReplace) {
        const currentTraceList = U.adFlow?.querySelector(".task-trace-list");
        if (currentTraceList instanceof HTMLElement) {
            applyTaskListScrollTop(currentTraceList, preservedTraceScrollTop);
        }
    }
    refreshLiveDurationBadges();
    return shouldReplace;
}

// ---- 两区折叠行：提交输出 / 验收结果 ----
// 两区不再是常驻展开的大块，而是和「消息列表」完全同一种行：
// <details class="interaction-step task-trace-step info task-trace-step--message">，
// summary 里只放「时间 + 指向药丸」，title 是正文首行预览，点开展开正文。
// 行右端不挂状态文案（renderTaskMessageStatus 不参与），也不写「提交/打回/最终提交/去向」
// 这些标签——类型差异由正文自己体现。行左上角的状态点只有验收结果区按裁决结论染色
// （通过绿 / 未通过红），提交输出区保持中性灰。

// 新→旧：后端已排过一次，这里再排一次防止载荷乱序。
function sortedTaskOutputEntries(entries) {
    return (Array.isArray(entries) ? entries : [])
        .filter((entry) => entry && typeof entry === "object")
        .slice()
        .sort((left, right) => String(right.at || "").localeCompare(String(left.at || "")));
}

// 与消息列表同一口径（taskMessageTimeText → formatCompactTime）：同一天只留时分秒，
// 跨天补 MM/DD。审计全量时间戳只留给历史错误这类审计面，消息行不摆年份。
function taskOutputTimeText(entry) {
    const at = String(entry?.at || "").trim();
    if (!at) return "";
    return typeof formatCompactTime === "function"
        ? String(formatCompactTime(at) || "").trim() || at
        : at;
}

// 指向药丸：提交交给验收节点/上级节点/任务会话，验收结果投给被校验节点。
// 不写「去向」「来源」这类文字，方向由图标表达（与消息列表的发出/来信同一套图标）。
function taskOutputTargetRef(entry) {
    const kind = String(entry?.target_kind || "").trim().toLowerCase();
    if (kind === "session") {
        const sessionId = String(entry?.target_session_id || "").trim();
        return sessionId ? renderTaskSessionRef(sessionId, { icon: "arrow-up-right" }) : "";
    }
    if (kind === "node") {
        const nodeId = String(entry?.target_node_id || "").trim();
        return nodeId ? renderTaskNodeRef(nodeId, { icon: "arrow-up-right", relation: "节点" }) : "";
    }
    return "";
}

// 行左上角状态点的取色档：验收结果行按裁决结论映射到 success / error 两档，
// 由 .interaction-step.success::before / .error::before 的既有状态色出绿/红；
// 没有结论（旧数据、还没裁决）不给色，落回中性 pending 档。
function taskOutputVerdictStatus(verdict) {
    const normalized = String(verdict || "").trim().toLowerCase();
    if (normalized === "pass") return "success";
    if (normalized === "reject" || normalized === "reject_no_progress") return "error";
    return "info";
}

// 一条历史 = 一个折叠行描述子，与 buildNodeMessageListSteps 同形，交给 renderTraceStep 铺。
// statusFromVerdict：验收结果区用它按 verdict 上色；提交输出区不看 verdict——提交本身
// 没有通过/不通过，行点保持中性。
function buildTaskOutputSteps(entries, { tracePrefix = "output", statusFromVerdict = false } = {}) {
    return sortedTaskOutputEntries(entries).map((entry, index) => {
        const text = String(entry?.text || "");
        // 展开正文用该次提交自己的完整交付正文（后端 `body`），摘要 `text` 只当折叠行标题。
        // 旧数据、没配到正文的历史条目仍退回摘要，不让行变空。
        const body = String(entry?.body || "").trim();
        const bodyText = body
            ? `${body}${entry?.body_truncated ? "\n\n……（提交正文超长，已截断显示）" : ""}`
            : text;
        const timeText = taskOutputTimeText(entry);
        const leadHtml = [
            timeText ? `<span class="task-message-time">${esc(timeText)}</span>` : "",
            taskOutputTargetRef(entry),
        ].join("");
        return {
            traceKey: `${tracePrefix}:${String(entry?.submission_id || entry?.at || index).trim() || index}`,
            // 折叠态一行：时间 + 指向药丸 + 正文首行预览；行右端不挂状态文案。
            title: taskMessagePreviewText(text),
            leadHtml,
            status: statusFromVerdict ? taskOutputVerdictStatus(entry?.verdict) : "info",
            showStatus: false,
            open: index === 0,
            extraClass: "task-trace-step--message",
            bodyHtml: renderTaskMessageBody(bodyText),
        };
    });
}

// 行描述子：历史条目各一行；没有历史但还留着整份正文（提交了还没进验收、或旧数据）时，
// 那段正文自己也占一行——中间态不该整块消失，也不退回常驻大块。整份正文那一行没有
// 裁决结论，永远给中性档。
function taskOutputStepDescriptors(entries, { tracePrefix = "output", fallbackText = "", statusFromVerdict = false } = {}) {
    const descriptors = buildTaskOutputSteps(entries, { tracePrefix, statusFromVerdict });
    const fallback = String(fallbackText || "").trim();
    if (!descriptors.length && fallback) {
        descriptors.push({
            traceKey: `${tracePrefix}:fallback`,
            title: taskMessagePreviewText(fallback),
            leadHtml: "",
            status: "info",
            showStatus: false,
            open: true,
            extraClass: "task-trace-step--message",
            bodyHtml: renderTaskMessageBody(fallback),
        });
    }
    return descriptors;
}

// 列表内容：有行铺行，没有行就是一条与消息列表同款的空态。
function buildTaskOutputListInnerHtml(stepHtmlList, { emptyText = "" } = {}) {
    const steps = Array.isArray(stepHtmlList) ? stepHtmlList : [];
    return steps.length ? steps.join("") : `<div class="empty-state task-trace-empty">${esc(emptyText)}</div>`;
}

// 两区宿主共用这一条渲染车道：与 renderMessageList 同构（内层 .task-trace-list、
// 渲染签名、展开态按视图状态还原、滚动位置还原），只是数据源换成了历史条目。
// statusFromVerdict 只有验收结果区打开：行左上角的状态点按裁决结论出绿/红。
function renderTaskOutputList(host, { entries, emptyText = "", fallbackText = "", viewState = null, tracePrefix = "output", statusFromVerdict = false } = {}) {
    if (!(host instanceof HTMLElement)) return false;
    const effectiveViewState = normalizeTaskDetailViewState(viewState || captureTaskDetailViewState());
    const itemsKey = `${tracePrefix}Items`;
    const scrollKey = `${tracePrefix}ScrollTop`;
    const preservedScrollTop = Number(effectiveViewState?.[scrollKey] || 0);
    const stepDescriptors = taskOutputStepDescriptors(entries, { tracePrefix, fallbackText, statusFromVerdict });
    const steps = stepDescriptors.map((step, index) => renderTraceStep({
        ...step,
        open: resolveTraceStepOpenState(
            step,
            {
                traceItems: Array.isArray(effectiveViewState?.[itemsKey]) ? effectiveViewState[itemsKey] : [],
            },
            index,
        ),
    }));
    let traceList = host.querySelector(".task-trace-list");
    if (!(traceList instanceof HTMLElement)) {
        traceList = document.createElement("div");
        traceList.className = "task-trace-list";
        host.replaceChildren();
        host.appendChild(traceList);
    }
    const renderSignature = buildTraceRenderSignature(stepDescriptors);
    const renderNodeId = String(S.selectedNodeId || "").trim();
    const shouldReplace = traceList.dataset.renderSignature !== renderSignature
        || traceList.dataset.renderNodeId !== renderNodeId;
    if (shouldReplace) {
        holdTaskDetailListHeight(traceList);
        traceList.innerHTML = buildTaskOutputListInnerHtml(steps, { emptyText });
        traceList.dataset.renderSignature = renderSignature;
        traceList.dataset.renderNodeId = renderNodeId;
        releaseTaskDetailListHeight(traceList);
        // 指向药丸是 lucide 占位，重建后立即水合（切 tab 时 showAgent 不会再兜底）。
        if (typeof icons === "function") icons();
    }
    bindTaskTraceListInteractions(traceList);
    if (shouldReplace) {
        const currentTraceList = host.querySelector(".task-trace-list");
        if (currentTraceList instanceof HTMLElement) {
            applyTaskListScrollTop(currentTraceList, preservedScrollTop);
        }
    }
    return shouldReplace;
}

function renderFinalOutput(text, entries = [], { viewState = null } = {}) {
    if (!U.adOutput) return false;
    const changed = renderTaskOutputList(U.adOutput, {
        entries,
        fallbackText: readableText(text, { decodeEscapes: true, emptyText: "" }),
        emptyText: "暂无提交输出",
        viewState,
        tracePrefix: "output",
    });
    return changed;
}

function renderAcceptanceResult(text, entries = [], { viewState = null } = {}) {
    if (!U.adAcceptance) return false;
    const changed = renderTaskOutputList(U.adAcceptance, {
        entries,
        fallbackText: readableText(text, { decodeEscapes: true, emptyText: "" }),
        emptyText: "暂无验收结果",
        viewState,
        tracePrefix: "acceptance",
        // 验收结果区每行左上角的状态点按裁决结论上色（pass 绿 / reject* 红）。
        statusFromVerdict: true,
    });
    return changed;
}

function paintTaskNodeErrorHistory(items) {
    if (!U.adErrorHistory) return false;
    const rows = Array.isArray(items) ? items : [];
    if (!rows.length) {
        U.adErrorHistory.innerHTML = '<div class="empty-state">暂无历史错误</div>';
        return false;
    }
    // 时间与日志页同一渲染口径：浏览器本地时区 YYYY-MM-DD HH:mm:ss，不直接展示后端 ISO。
    U.adErrorHistory.innerHTML = rows.map((item) => `
        <article class="node-error-item">
            <div class="node-error-meta"><time>${esc(formatAuditTimestamp(item.created_at))}</time>${item.node_title ? `<span>${esc(item.node_title)}</span>` : ""}</div>
            <pre class="node-error-text">${esc(item.error_text || "")}</pre>
        </article>`).join("");
    return true;
}

async function renderNodeErrorHistory(node, { force = false } = {}) {
    if (!U.adErrorHistory) return false;
    const nodeId = String(node?.node_id || "").trim();
    const taskId = String(S.currentTaskId || "").trim();
    if (!nodeId || !taskId) {
        U.adErrorHistory.innerHTML = '<div class="empty-state">请先选择节点</div>';
        return false;
    }
    if (!S.taskNodeErrorHistories) S.taskNodeErrorHistories = {};
    const cacheKey = `${taskId}:${nodeId}`;
    if (!force && cacheKey in S.taskNodeErrorHistories) {
        return paintTaskNodeErrorHistory(S.taskNodeErrorHistories[cacheKey]);
    }
    U.adErrorHistory.innerHTML = '<div class="empty-state">正在加载历史错误...</div>';
    try {
        const payload = await ApiClient.getTaskNodeErrorLog(taskId, nodeId);
        if (String(S.currentTaskId || "").trim() !== taskId || String(S.selectedNodeId || "").trim() !== nodeId) return false;
        const items = Array.isArray(payload?.items) ? payload.items : [];
        S.taskNodeErrorHistories[cacheKey] = items;
        return paintTaskNodeErrorHistory(items);
    } catch (error) {
        if (isAbortLike(error)) return false;
        U.adErrorHistory.innerHTML = `<div class="empty-state error">${esc(error?.message || "历史错误加载失败")}</div>`;
        return true;
    }
}

function renderNodeContextPlaceholder(text = "展开后查看节点完整上下文。", { preserveViewState = false } = {}) {
    const viewState = preserveViewState && typeof captureTaskDetailViewState === "function"
        ? captureTaskDetailViewState()
        : null;
    if (U.artifactContent) {
        const decodedText = readableText(text, {
            decodeEscapes: true,
            emptyText: "展开后查看节点完整上下文。",
        });
        U.artifactContent.textContent = String(decodedText || "")
            .replace(/\\r\\n/g, "\n")
            .replace(/\\n/g, "\n")
            .replace(/\\r/g, "\n")
            .replace(/\\t/g, "\t")
            .replace(/\\"/g, '"')
            .replace(/\\\\/g, "\\")
            .trim();
    }
    if (viewState && typeof restoreTaskDetailViewState === "function") {
        restoreTaskDetailViewState(viewState, {
            detail: true,
            trace: false,
            traceItems: false,
            artifactList: false,
            artifactContent: true,
        });
    }
}

async function ensureTaskNodeLatestContext(nodeId, { force = false } = {}) {
    const key = String(nodeId || "").trim();
    const taskId = String(S.currentTaskId || "").trim();
    if (!taskId || !key) return null;
    if (!force && S.taskNodeLatestContexts[key]) return S.taskNodeLatestContexts[key];
    if (!force && S.taskNodeLatestContextRequests[key]) return S.taskNodeLatestContextRequests[key];
    const request = (async () => {
        try {
            const payload = await ApiClient.getTaskNodeLatestContext(taskId, key);
            if (!payload) return null;
            if (String(S.currentTaskId || "").trim() !== taskId) return null;
            S.taskNodeLatestContexts = { ...(S.taskNodeLatestContexts || {}), [key]: payload };
            return payload;
        } catch (error) {
            if (!isAbortLike(error)) throw error;
            return null;
        } finally {
            const nextRequests = { ...(S.taskNodeLatestContextRequests || {}) };
            delete nextRequests[key];
            S.taskNodeLatestContextRequests = nextRequests;
        }
    })();
    S.taskNodeLatestContextRequests = { ...(S.taskNodeLatestContextRequests || {}), [key]: request };
    return request;
}

async function loadSelectedNodeLatestContext({ force = false } = {}) {
    const taskId = String(S.currentTaskId || "").trim();
    const nodeId = String(S.selectedNodeId || "").trim();
    if (!taskId || !nodeId) return null;
    renderNodeContextPlaceholder("正在加载节点完整上下文...", { preserveViewState: true });
    try {
        const payload = await ensureTaskNodeLatestContext(nodeId, { force });
        if (String(S.currentTaskId || "").trim() !== taskId) return null;
        if (String(S.selectedNodeId || "").trim() !== nodeId) return null;
        const content = String(payload?.content || "");
        renderNodeContextPlaceholder(content.trim() || "当前节点暂无可用上下文快照。", { preserveViewState: true });
        return payload;
    } catch (error) {
        renderNodeContextPlaceholder(`加载完整上下文失败：${error?.message || error || "未知错误"}`, { preserveViewState: true });
        return null;
    }
}

async function handleNodeContextDisclosureToggle() {
    if (!U.nodeContextDisclosure) return;
    if (!U.nodeContextDisclosure.open) {
        renderNodeContextPlaceholder();
        return;
    }
    await loadSelectedNodeLatestContext({ force: true });
}

function renderTaskNodeDetailStatus(node) {
    if (!U.adStatus || !node) return;
    const taskPaused = taskPauseDisplayActive();
    const effectivePaused = effectiveTreeNodePaused(node, taskPaused);
    U.adStatus.textContent = taskNodeDisplayState(node, taskPaused);
    U.adStatus.dataset.status = node.visual_state || node.state || node.status || "";
    U.adStatus.dataset.paused = effectivePaused ? "true" : "false";
}

function normalizeTaskNodeModelRetryStatus(value = null) {
    if (!value || typeof value !== "object") return null;
    const state = String(value?.state || "").trim().toLowerCase();
    if (!TASK_NODE_MODEL_RETRY_LIVE_STATES.has(state)) return null;
    const rawCount = Number.parseInt(String(value?.retry_count ?? ""), 10);
    const retryCount = Number.isFinite(rawCount) && rawCount >= 0 ? rawCount : 0;
    const next = {
        state,
        retry_count: retryCount,
        error_message: String(value?.error_message || "").trim(),
    };
    const rawDelay = Number(value?.delay_seconds);
    if (Number.isFinite(rawDelay) && rawDelay >= 0) next.delay_seconds = rawDelay;
    const modelRefs = (Array.isArray(value?.model_refs) ? value.model_refs : [])
        .map((item) => String(item || "").trim())
        .filter(Boolean);
    if (modelRefs.length) next.model_refs = modelRefs;
    const lastRetryAt = String(value?.last_retry_at || "").trim();
    if (lastRetryAt) next.last_retry_at = lastRetryAt;
    const nextRetryAt = String(value?.next_retry_at || "").trim();
    if (nextRetryAt) next.next_retry_at = nextRetryAt;
    if (state === "waiting_upstream") {
        const rawWaiting = Number.parseInt(String(value?.waiting_seconds ?? ""), 10);
        if (Number.isFinite(rawWaiting) && rawWaiting > 0) next.waiting_seconds = rawWaiting;
        const rawChunks = Number.parseInt(String(value?.chunk_count ?? ""), 10);
        if (Number.isFinite(rawChunks) && rawChunks > 0) next.chunk_count = rawChunks;
    }
    return next;
}

function taskNodeModelRetryPopoverParts(status = null) {
    const normalized = normalizeTaskNodeModelRetryStatus(status);
    if (!normalized) return { meta: "", detail: "" };
    if (normalized.state === "waiting_upstream") {
        // 与 CEO 会话同一读数口径：秒数 + 分片数，不写成重试。
        const parts = [`等待上游响应 ${Math.max(0, Number(normalized.waiting_seconds || 0))} 秒`];
        const chunks = Math.max(0, Number(normalized.chunk_count || 0));
        if (chunks) parts.push(`已收 ${chunks} 分片`);
        return { meta: parts.join(" · "), detail: "" };
    }
    const parts = [];
    const count = Math.max(0, Number(normalized.retry_count || 0));
    parts.push(count > 0 ? `第 ${count} 次重试` : "自动重试");
    // 时间戳后端已按本地带偏移下发，这里只取 HH:MM:SS 钟点显示。
    const lastClock = (String(normalized.last_retry_at || "").match(/T(\d{2}:\d{2}:\d{2})/) || [])[1] || "";
    if (lastClock) parts.push(`最新 ${lastClock}`);
    const nextClock = (String(normalized.next_retry_at || "").match(/T(\d{2}:\d{2}:\d{2})/) || [])[1] || "";
    if (nextClock) parts.push(`下次 ${nextClock}`);
    return {
        meta: parts.join(" · "),
        detail: String(normalized.error_message || "").trim(),
    };
}

function taskNodeModelRetryPillText(status = null) {
    const normalized = normalizeTaskNodeModelRetryStatus(status);
    if (!normalized) return "";
    if (normalized.state === "waiting_upstream") return "等待上游响应";
    const count = Math.max(0, Number(normalized.retry_count || 0));
    return count > 0 ? `自动重试 · 第 ${count} 次` : "自动重试中";
}

// 兼容旧调用/测试：把节奏与错误原文拼成一行。
function taskNodeModelRetryToastText(status = null) {
    const { meta, detail } = taskNodeModelRetryPopoverParts(status);
    return [meta, detail].filter(Boolean).join(" · ");
}

function setTaskNodeModelRetryFloatOpen(open) {
    const pill = U.taskNodeModelRetryPill;
    const popover = U.taskNodeModelRetryPopover;
    if (!pill || !popover) return;
    const next = !!open;
    popover.hidden = !next;
    pill.setAttribute("aria-expanded", next ? "true" : "false");
    pill.title = next ? "点击收起重试详情" : "点击查看重试详情";
    if (next) positionTaskNodeModelRetryPopover();
}

// 浮窗是 fixed 定位，但祖先若有 transform / filter / contain，包含块就不是视口而是那个祖先：
// 节点详情把它挂在 .detail-drawer（fixed + translate(-50%, -50%)）里，继续按视口算 left/top
// 会被抽屉再平移一次，浮窗飞到右边、再被抽屉的 overflow:hidden 裁掉。这里先找出真正的
// 包含块，坐标与夹取范围都换算成相对它 padding box 的值。
function taskNodeModelRetryContainingBlock(popover) {
    let el = popover ? popover.parentElement : null;
    while (el && el !== document.body && el !== document.documentElement) {
        const style = window.getComputedStyle(el);
        const willChange = String(style.willChange || "");
        const contain = String(style.contain || "");
        if ((style.transform || "none") !== "none"
            || (style.filter || "none") !== "none"
            || (style.perspective || "none") !== "none"
            || /transform|filter|perspective/.test(willChange)
            || /paint|layout|strict|content/.test(contain)) {
            return el;
        }
        el = el.parentElement;
    }
    return null;
}

function positionTaskNodeModelRetryPopover() {
    const pill = U.taskNodeModelRetryPill;
    const popover = U.taskNodeModelRetryPopover;
    if (!pill || !popover || popover.hidden) return;
    const zoom = typeof bodyUiZoomFactor === "function" ? bodyUiZoomFactor() : 1;
    const innerWidth = Number(window.innerWidth);
    const innerHeight = Number(window.innerHeight);
    if (!Number.isFinite(innerWidth) || innerWidth <= 0) return;
    const rect = pill.getBoundingClientRect();
    // 抽屉还没展开时胶囊量到的是 0：别按 0 坐标把浮窗摆到左上角。
    if (!rect.width && !rect.height) return;
    const edge = 12;
    const block = taskNodeModelRetryContainingBlock(popover);
    let originLeft = 0;
    let originTop = 0;
    let blockWidth = innerWidth / zoom;
    let blockHeight = Number.isFinite(innerHeight) && innerHeight > 0 ? innerHeight / zoom : 0;
    if (block) {
        const blockRect = block.getBoundingClientRect();
        const blockStyle = window.getComputedStyle(block);
        const borderLeft = parseFloat(blockStyle.borderLeftWidth) || 0;
        const borderTop = parseFloat(blockStyle.borderTopWidth) || 0;
        const borderRight = parseFloat(blockStyle.borderRightWidth) || 0;
        const borderBottom = parseFloat(blockStyle.borderBottomWidth) || 0;
        originLeft = blockRect.left / zoom + borderLeft;
        originTop = blockRect.top / zoom + borderTop;
        blockWidth = Math.max(0, blockRect.width / zoom - borderLeft - borderRight);
        blockHeight = Math.max(0, blockRect.height / zoom - borderTop - borderBottom);
        // 抽屉比视口窄：浮窗宽度也跟着收，否则夹到抽屉右沿仍会被 overflow:hidden 切掉。
        const maxWidth = Math.max(0, Math.round(blockWidth - edge * 2));
        if (maxWidth > 0 && popover.style.maxWidth !== `${maxWidth}px`) {
            popover.style.maxWidth = `${maxWidth}px`;
        }
    } else if (popover.style.maxWidth) {
        popover.style.maxWidth = "";
    }
    const box = popover.getBoundingClientRect();
    const width = box.width / zoom;
    const height = box.height / zoom;
    const left = Math.max(edge, Math.min(rect.left / zoom - originLeft, Math.max(edge, blockWidth - width - edge)));
    // 节点详情按用户指定「点击在下方悬浮显示」：下方优先，放不下才翻到上方。
    const below = rect.bottom / zoom - originTop + 8;
    const above = rect.top / zoom - originTop - height - 8;
    const top = blockHeight > 0 && below + height <= blockHeight - edge
        ? below
        : Math.max(edge, above);
    popover.style.left = `${Math.round(left)}px`;
    popover.style.top = `${Math.round(top)}px`;
}

function toggleTaskNodeModelRetryFloat() {
    const popover = U.taskNodeModelRetryPopover;
    if (!popover) return;
    setTaskNodeModelRetryFloatOpen(popover.hidden);
}

function renderTaskNodeModelRetryToast(nodeOrStatus = null) {
    const floatEl = U.taskNodeModelRetryFloat;
    const pill = U.taskNodeModelRetryPill;
    if (!floatEl || !pill) return;
    const rawStatus = nodeOrStatus && typeof nodeOrStatus === "object"
        ? (nodeOrStatus.model_retry_status ?? nodeOrStatus)
        : null;
    const status = normalizeTaskNodeModelRetryStatus(rawStatus);
    const visible = !!status;
    const nextHidden = !visible;
    const labelEl = pill.querySelector(".ceo-retry-pill-label");
    const labelText = taskNodeModelRetryPillText(status);
    // 实时帧每秒会打好几次补丁：文本没变就不写 DOM，避免无谓的重排。
    if (labelEl && labelEl.textContent !== labelText) labelEl.textContent = labelText;
    const { meta, detail } = taskNodeModelRetryPopoverParts(status);
    if (U.taskNodeModelRetryPopoverMeta && U.taskNodeModelRetryPopoverMeta.textContent !== meta) {
        U.taskNodeModelRetryPopoverMeta.textContent = meta;
    }
    if (U.taskNodeModelRetryPopoverDetail && U.taskNodeModelRetryPopoverDetail.textContent !== detail) {
        U.taskNodeModelRetryPopoverDetail.textContent = detail;
    }
    if (floatEl.hidden !== nextHidden) floatEl.hidden = nextHidden;
    const ariaHidden = visible ? "false" : "true";
    if (floatEl.getAttribute?.("aria-hidden") !== ariaHidden) floatEl.setAttribute("aria-hidden", ariaHidden);
    if (!visible) {
        setTaskNodeModelRetryFloatOpen(false);
        if (U.taskNodeModelRetryPopoverMeta) U.taskNodeModelRetryPopoverMeta.textContent = "";
        if (U.taskNodeModelRetryPopoverDetail) U.taskNodeModelRetryPopoverDetail.textContent = "";
    } else if (U.taskNodeModelRetryPopover && !U.taskNodeModelRetryPopover.hidden) {
        positionTaskNodeModelRetryPopover();
    }
}

function showTaskNodeLoadingState(node) {
    S.currentNodeDetail = { ...node };
    U.detail.style.display = "flex";
    if (U.nodeEmpty) U.nodeEmpty.style.display = "none";
    setTaskSelectionEmptyVisible(false);
    renderTaskNodeDetailStatus(node);
    renderTaskNodeModelRetryToast(null);
    if (U.adTokenSummary) U.adTokenSummary.textContent = "";
    if (U.adFlow) U.adFlow.innerHTML = '<div class="empty-state task-trace-empty">Loading node details...</div>';
    if (U.adMessages) U.adMessages.innerHTML = '<div class="empty-state task-trace-empty">Loading node details...</div>';
    if (U.adSpawnReviews) U.adSpawnReviews.innerHTML = '<div class="empty-state task-trace-empty">Loading node details...</div>';
    renderFlowHeading(0);
    renderMessageHeading(0);
    renderSpawnReviewHeading(0);
    syncNoticeComposerState();
    renderFinalOutput("");
    renderAcceptanceResult("");
    if (U.nodeContextDisclosure) U.nodeContextDisclosure.open = false;
    renderNodeContextPlaceholder();
    U.feedTitle.textContent = formatNodeDetailHeading(node);
    U.feedTitle.title = formatNodeDetailHeading(node, { compact: false });
    setTaskDetailOpen(true);
    icons();
    refreshTaskDetailScrollRegions();
}

function taskNodePatchSummary(nodeId) {
    const key = String(nodeId || "").trim();
    return key ? ((S.taskNodePatchSummaries || {})[key] || null) : null;
}

function taskNodeTerminalSummaryIncomplete(detail) {
    if (!detail || typeof detail !== "object") return true;
    const normalizedStatus = String(detail?.status || detail?.state || "").trim().toLowerCase();
    if (!["success", "failed"].includes(normalizedStatus)) return false;
    return !String(detail?.final_output || "").trim()
        && !String(detail?.failure_reason || "").trim()
        && !String(detail?.check_result || "").trim();
}

function taskNodePatchSummaryIsNewer(detail, patchSummary) {
    if (!detail || typeof detail !== "object" || !patchSummary || typeof patchSummary !== "object") return false;
    const detailUpdatedAt = String(detail?.updated_at || "").trim();
    const patchUpdatedAt = String(patchSummary?.updated_at || "").trim();
    if (patchUpdatedAt && detailUpdatedAt && patchUpdatedAt !== detailUpdatedAt) return true;
    const normalizedPatchStatus = String(patchSummary?.status || "").trim().toLowerCase();
    const normalizedDetailStatus = String(detail?.status || detail?.state || "").trim().toLowerCase();
    if (normalizedPatchStatus && normalizedPatchStatus !== normalizedDetailStatus) return true;
    if (String(patchSummary?.final_output || "").trim() && String(patchSummary?.final_output || "").trim() !== String(detail?.final_output || "").trim()) {
        return true;
    }
    if (String(patchSummary?.failure_reason || "").trim() && String(patchSummary?.failure_reason || "").trim() !== String(detail?.failure_reason || "").trim()) {
        return true;
    }
    if (String(patchSummary?.check_result || "").trim() && String(patchSummary?.check_result || "").trim() !== String(detail?.check_result || "").trim()) {
        return true;
    }
    return false;
}

function taskNodeDetailNeedsRefresh(detail, { patchSummary = null } = {}) {
    if (!detail || typeof detail !== "object") return true;
    if (String(detail?.detail_level || "").trim().toLowerCase() !== "full") return true;
    if (taskNodeTerminalSummaryIncomplete(detail) && taskNodePatchSummaryIsNewer(detail, patchSummary)) return true;
    return false;
}

async function ensureTaskNodeDetail(nodeId, { force = false } = {}) {
    const key = String(nodeId || "").trim();
    const taskId = String(S.currentTaskId || "").trim();
    if (!taskId || !key) return null;
    const cachedDetail = S.taskNodeDetails[key];
    const patchSummary = taskNodePatchSummary(key);
    if (!force && cachedDetail && !taskNodeDetailNeedsRefresh(cachedDetail, { patchSummary })) return cachedDetail;
    if (!force && S.taskNodeDetailRequests[key]) return S.taskNodeDetailRequests[key];
    S.taskNodeBusy = true;
    const request = (async () => {
        try {
            const detail = await ApiClient.getTaskNodeDetail(taskId, key, { detailLevel: "full" });
            if (!detail) return null;
            if (String(S.currentTaskId || "").trim() !== taskId) return null;
            S.taskNodeDetails = { ...S.taskNodeDetails, [key]: detail };
            if (String(S.selectedNodeId || "") === key) S.currentNodeDetail = detail;
            return detail;
        } catch (error) {
            if (!isAbortLike(error)) {
                showToast({ title: "Node load failed", text: error.message || "Unknown error", kind: "error" });
            }
            return S.taskNodeDetails[key] || null;
        } finally {
            const nextRequests = { ...S.taskNodeDetailRequests };
            if (nextRequests[key] === request) delete nextRequests[key];
            S.taskNodeDetailRequests = nextRequests;
            S.taskNodeBusy = Object.keys(nextRequests).length > 0;
        }
    })();
    S.taskNodeDetailRequests = { ...S.taskNodeDetailRequests, [key]: request };
    return request;
}
