// 节点详情状态层：执行轨迹摘要归一化、回合分组与 live 帧投影。
// 纯数据函数；渲染在 org_graph_task_view.js。

function normalizeLiveToolCalls(frame) {
    return (Array.isArray(frame?.tool_calls) ? frame.tool_calls : [])
        .map((item) => ({
            tool_call_id: String(item?.tool_call_id || ""),
            tool_name: String(item?.tool_name || "tool"),
            status: ["queued", "running", "success", "error"].includes(String(item?.status || ""))
                ? String(item.status)
                : "info",
            started_at: String(item?.started_at || ""),
            finished_at: String(item?.finished_at || ""),
            elapsed_seconds: Number.isFinite(Number(item?.elapsed_seconds)) ? Number(item.elapsed_seconds) : null,
        }))
        .filter((item) => item.tool_call_id || item.tool_name);
}

function normalizeLiveChildPipelines(frame) {
    return (Array.isArray(frame?.child_pipelines) ? frame.child_pipelines : [])
        .map((item, index) => ({
            index: normalizeInt(item?.index, index),
            goal: String(item?.goal || ""),
            status: ["queued", "running", "success", "error"].includes(String(item?.status || ""))
                ? String(item.status)
                : "info",
            child_node_id: String(item?.child_node_id || ""),
            acceptance_node_id: String(item?.acceptance_node_id || ""),
            check_status: String(item?.check_status || ""),
            started_at: String(item?.started_at || ""),
            finished_at: String(item?.finished_at || ""),
        }))
        .filter((item) => item.goal || item.child_node_id || item.acceptance_node_id);
}

function normalizeSummaryTraceToolCall(step, index = 0) {
    const rawStatus = String(step?.status || "").trim().toLowerCase();
    const explicitStatus = ({
        queued: "running",
        running: "running",
        success: "success",
        error: "error",
        warning: "warning",
        interrupted: "interrupted",
    }[rawStatus] || "");
    const argumentsText = String(step?.arguments_text || step?.arguments_preview || "");
    const outputText = String(step?.output_text || step?.output_preview || step?.text || "");
    const outputRef = String(step?.output_ref || "");
    const startedAt = String(step?.started_at || "");
    const finishedAt = String(step?.finished_at || "");
    return {
        tool_call_id: String(step?.tool_call_id || `summary-tool-${index + 1}`),
        tool_name: String(step?.tool_name || "tool"),
        arguments_text: argumentsText,
        output_text: outputText,
        output_ref: outputRef,
        started_at: startedAt,
        finished_at: finishedAt,
        elapsed_seconds: Number.isFinite(Number(step?.elapsed_seconds)) ? Number(step.elapsed_seconds) : null,
        status: explicitStatus || (finishedAt
            ? "success"
            : ((outputText.trim() || outputRef.trim())
                ? "success"
                : (startedAt ? "running" : "info"))),
        recovery_decision: String(step?.recovery_decision || ""),
        related_tool_call_ids: Array.isArray(step?.related_tool_call_ids) ? step.related_tool_call_ids.map((item) => String(item || "")) : [],
        attempted_tools: Array.isArray(step?.attempted_tools) ? step.attempted_tools.map((item) => String(item || "")) : [],
        evidence: Array.isArray(step?.evidence) ? step.evidence.filter((item) => item && typeof item === "object") : [],
        lost_result_summary: String(step?.lost_result_summary || ""),
        contract_delivery: String(step?.contract_delivery || ""),
        // 路径/全量入参是标题与参数面板的取数来源，归一化时原样带过：
        // 丢了就只能等刷新重新拉全量轨迹才恢复扩展名。
        arguments_path: String(step?.arguments_path || ""),
        arguments_full: String(step?.arguments_full || ""),
        arguments_truncated: step?.arguments_truncated === true,
        // exec 的一句话动机同理：掉了这一格，节点详情与 CEO 会话的工具 chip 就不是同字。
        tool_purpose: String(step?.tool_purpose || ""),
    };
}

function normalizeTurnThinking(thinking) {
    // 轮次上只有四个标量读数与外发来的思考正文（只挂最近一轮）；行上多带的键不许跟着进渲染。
    if (!thinking || typeof thinking !== "object") return null;
    const toNumber = (value) => {
        const num = Number(value);
        return Number.isFinite(num) && num >= 0 ? num : 0;
    };
    const reading = {
        seconds: toNumber(thinking.seconds),
        chars: toNumber(thinking.chars),
        est_tokens: toNumber(thinking.est_tokens),
        // 缺键＝这一族口径这次没上报，与真实的 0 分开，界面才敢标估算还是真值。
        tokens: thinking.tokens === null || thinking.tokens === undefined ? null : toNumber(thinking.tokens),
        text: String(thinking.text || ""),
        text_truncated: thinking.text_truncated === true,
    };
    if (!reading.seconds && !reading.chars && !reading.est_tokens && !reading.tokens && !reading.text.trim()) return null;
    return reading;
}

function normalizeTraceTurns(turns) {
    return (Array.isArray(turns) ? turns : [])
        .map((turn, turnIndex) => ({
            seq: normalizeInt(turn?.seq, turnIndex + 1),
            text: String(turn?.text || ""),
            text_ref: String(turn?.text_ref || ""),
            created_at: String(turn?.created_at || ""),
            status: String(turn?.status || ""),
            thinking: normalizeTurnThinking(turn?.thinking),
            tools: (Array.isArray(turn?.tools) ? turn.tools : []).map((step, stepIndex) => (
                normalizeSummaryTraceToolCall(step, stepIndex)
            )),
        }))
        .sort((left, right) => left.seq - right.seq);
}

function normalizeSummaryExecutionTrace(summary) {
    const toolSteps = (Array.isArray(summary?.tool_steps) ? summary.tool_steps : [])
        .map((step, stepIndex) => normalizeSummaryTraceToolCall(step, stepIndex));
    return {
        tool_steps: toolSteps,
        turns: normalizeTraceTurns(summary?.turns),
    };
}

function firstNonEmptyTraceText(...values) {
    return values
        .map((value) => String(value ?? ""))
        .find((value) => value.trim())
        || "";
}

function buildNodeExecutionTrace(node, detail, liveFrame = null) {
    const fullTrace = detail?.execution_trace && typeof detail.execution_trace === "object" ? detail.execution_trace : {};
    const summaryTrace = normalizeSummaryExecutionTrace(
        detail?.execution_trace_summary && typeof detail.execution_trace_summary === "object"
            ? detail.execution_trace_summary
            : {},
    );
    const source = Object.keys(fullTrace).length ? fullTrace : summaryTrace;
    const normalizedNodeKind = String(source.node_kind ?? detail?.node_kind ?? node?.node_kind ?? "").trim().toLowerCase();
    const normalizedStatus = String(
        source.status
        ?? detail?.status
        ?? node?.status
        ?? node?.state
        ?? ""
    ).trim().toLowerCase();
    const toolSteps = Array.isArray(source.tool_steps) ? source.tool_steps : [];
    const initialPrompt = firstNonEmptyTraceText(
        source.initial_prompt,
        detail?.prompt,
        detail?.goal,
        node?.prompt,
        node?.goal,
        node?.input,
    );
    const finalOutput = firstNonEmptyTraceText(
        source.final_output,
        detail?.final_output,
        detail?.final_output_preview,
        node?.final_output,
        normalizedStatus === "failed" ? detail?.failure_reason : "",
        normalizedStatus === "failed" ? node?.failure_reason : "",
    );
    const acceptanceResult = firstNonEmptyTraceText(
        source.acceptance_result,
        detail?.check_result,
        node?.check_result,
    );
    return {
        initial_prompt: initialPrompt,
        turns: normalizeTraceTurns(source.turns ?? summaryTrace.turns),
        tool_steps: toolSteps.map((step) => ({
            tool_call_id: String(step?.tool_call_id || ""),
            tool_name: String(step?.tool_name || "tool"),
            arguments_text: String(step?.arguments_text || step?.arguments_preview || ""),
            output_text: String(step?.output_text || step?.output_preview || step?.text || ""),
            output_ref: String(step?.output_ref || ""),
            started_at: String(step?.started_at || ""),
            finished_at: String(step?.finished_at || ""),
            elapsed_seconds: Number.isFinite(Number(step?.elapsed_seconds)) ? Number(step.elapsed_seconds) : null,
            status: ["running", "success", "error", "warning", "interrupted"].includes(String(step?.status || ""))
                ? String(step.status)
                : "info",
            recovery_decision: String(step?.recovery_decision || ""),
            related_tool_call_ids: Array.isArray(step?.related_tool_call_ids) ? step.related_tool_call_ids.map((item) => String(item || "")) : [],
            attempted_tools: Array.isArray(step?.attempted_tools) ? step.attempted_tools.map((item) => String(item || "")) : [],
            evidence: Array.isArray(step?.evidence) ? step.evidence.filter((item) => item && typeof item === "object") : [],
            lost_result_summary: String(step?.lost_result_summary || ""),
            contract_delivery: String(step?.contract_delivery || ""),
            // 全量轨迹里这两个字段就是标题/参数框的取数来源，别在映射里抹掉。
            arguments_path: String(step?.arguments_path || ""),
            arguments_full: String(step?.arguments_full || ""),
            arguments_truncated: step?.arguments_truncated === true,
            tool_purpose: String(step?.tool_purpose || ""),
        })),
        live_tool_calls: normalizeLiveToolCalls(liveFrame),
        live_child_pipelines: normalizeLiveChildPipelines(liveFrame),
        final_output: finalOutput,
        acceptance_result: acceptanceResult || (normalizedNodeKind === "acceptance" ? finalOutput : ""),
    };
}

function roundTraceStatus(round) {
    const tools = Array.isArray(round?.tools) ? round.tools : [];
    if (!tools.length) return "info";
    if (tools.some((item) => ["warning", "interrupted"].includes(String(item?.status || "")))) {
        return "warning";
    }
    if (tools.some((item) => ["running", "queued", "background", "background_running"].includes(String(item?.status || "")))) {
        return "running";
    }
    return "success";
}

function nodeFinalTraceStatus(node) {
    if (String(node?.state || "") === "in_progress") return "running";
    if (String(node?.state || "") === "failed") return "error";
    return "success";
}

// 节点详情各列表的滚动落位契约。
// 运行时每个 task.node.patch 都会整段重建列表（innerHTML 替换）：替换那一刻高度归零，
// 浏览器把 scrollTop 夹到新的 maxTop；展开的输出块是异步水合，高度稍后才长回来。
// 于是「先被夹小、再长高」的中间值会被下一次重建当成新基准，表现为定期回退。
// 这里补三件事：重建期间高度占位、落位只在可达时写、不可达挂起等高度回涨。
const TASK_DETAIL_SCROLL_HOLD_MAX_FRAMES = 120;
const TASK_DETAIL_SCROLL_HOLD_STABLE_FRAMES = 3;
const TASK_DETAIL_HEIGHT_HOLD_MAX_FRAMES = 180;

function applyTaskScrollTopIfReachable(host, wanted) {
    if (!(host instanceof HTMLElement)) return true;
    const target = Math.max(0, Number(wanted) || 0);
    const maxTop = Math.max(0, Number(host.scrollHeight || 0) - Number(host.clientHeight || 0));
    if (target > maxTop + 1) return false;
    host.scrollTop = target;
    if (typeof recordScrollTop === "function") recordScrollTop(host, target);
    return true;
}

// 没有位置要还（首帧，或这一节从没滚过）时什么都不做：读 scrollHeight/clientHeight 与写
// scrollTop 都会强制同步布局，而落位就排在整段重建之后，布局正脏；这一节从没滚过，元素
// 本来就在顶上，写下去只是白付一次整页重排。
function applyTaskListScrollTop(host, wanted) {
    if (!(host instanceof HTMLElement)) return;
    if (!(Number(wanted) > 0)) return;
    applyTaskScrollTopIfReachable(host, wanted);
    holdTaskDetailScrollTop(host, wanted);
}

function cancelTaskDetailScrollHold(host) {
    if (!(host instanceof HTMLElement)) return;
    host.__taskScrollHoldSeq = Number(host.__taskScrollHoldSeq || 0) + 1;
}

// 目标当前不可达（内容还没长回来）时每帧重试，连续几帧高度稳定才收工；到点也不写
// 「当前可达的最远位置」——那个值通常就是夹取结果，写下去会把丢失固化。
function holdTaskDetailScrollTop(host, wanted, { maxFrames = TASK_DETAIL_SCROLL_HOLD_MAX_FRAMES, stableFrames = TASK_DETAIL_SCROLL_HOLD_STABLE_FRAMES } = {}) {
    if (!(host instanceof HTMLElement)) return;
    const seq = Number(host.__taskScrollHoldSeq || 0) + 1;
    host.__taskScrollHoldSeq = seq;
    const target = Math.max(0, Number(wanted) || 0);
    let frames = 0;
    let lastHeight = -1;
    let stable = 0;
    const later = (fn) => (typeof setTimeout === "function" ? setTimeout(fn, 16) : null);
    // 用户一动手就撤：程序不跟人抢滚动位置。
    const cancel = () => cancelTaskDetailScrollHold(host);
    const types = ["wheel", "touchstart", "pointerdown"];
    types.forEach((type) => {
        if (typeof host.addEventListener === "function") host.addEventListener(type, cancel, { passive: true });
    });
    const cleanup = () => {
        types.forEach((type) => {
            if (typeof host.removeEventListener === "function") host.removeEventListener(type, cancel);
        });
    };
    const tick = () => {
        if (Number(host.__taskScrollHoldSeq) !== seq) {
            cleanup();
            return;
        }
        const applied = applyTaskScrollTopIfReachable(host, target);
        const height = Number(host.scrollHeight || 0);
        stable = applied && height === lastHeight ? stable + 1 : 0;
        lastHeight = height;
        frames += 1;
        if (stable >= stableFrames || frames >= maxFrames) {
            cleanup();
            return;
        }
        later(tick);
    };
    // 输出块水合是异步网络往返，落地后高度才真正回来：那时再补一次落位。
    if (typeof whenTraceHydrationSettled === "function") {
        Promise.resolve(whenTraceHydrationSettled()).then(() => {
            if (Number(host.__taskScrollHoldSeq) !== seq) return;
            applyTaskScrollTopIfReachable(host, target);
        }).catch(() => {});
    }
    later(tick);
}

// 重建前把列表高度撑住：innerHTML 替换那一下不塌，浏览器就没有夹取的机会。
// 撑高度只为护住滚动位置：这一节与外层面板的偏移记录都是 0 时没有可夹取的东西，
// 而读 offsetHeight 会强制一次整页重排（实盘一次节点打开约 250 ms 花在这上面）。
function holdTaskDetailListHeight(host) {
    if (!(host instanceof HTMLElement)) return;
    if (Number(host.__taskListHeightHold || 0) > 0) return;
    if (typeof recordedScrollTop === "function") {
        const outer = typeof U !== "undefined" ? U?.detail : null;
        if (recordedScrollTop(host) <= 0 && recordedScrollTop(outer) <= 0) return;
    }
    const height = Number(host.offsetHeight || 0);
    if (!(height > 0)) return;
    host.__taskListHeightHold = height;
    if (host.style) host.style.minHeight = `${height}px`;
}

// 等内容追平占位高度（或 180 帧超时，兜住内容真的变短）再撤占位。
function releaseTaskDetailListHeight(host) {
    if (!(host instanceof HTMLElement) || !(Number(host.__taskListHeightHold || 0) > 0)) return;
    const held = Number(host.__taskListHeightHold);
    const seq = Number(host.__taskListHeightHoldSeq || 0) + 1;
    host.__taskListHeightHoldSeq = seq;
    const later = (fn) => (typeof setTimeout === "function" ? setTimeout(fn, 16) : null);
    let frames = 0;
    const contentHeight = () => {
        const last = host.lastElementChild;
        if (!last || typeof last.getBoundingClientRect !== "function" || typeof host.getBoundingClientRect !== "function") {
            return Number(host.scrollHeight || 0);
        }
        return Math.max(0, Number(last.getBoundingClientRect().bottom || 0) - Number(host.getBoundingClientRect().top || 0));
    };
    const finish = () => {
        if (Number(host.__taskListHeightHoldSeq) !== seq) return;
        host.__taskListHeightHold = 0;
        if (host.style) host.style.minHeight = "";
    };
    const tick = () => {
        if (Number(host.__taskListHeightHoldSeq) !== seq) return;
        frames += 1;
        if (frames > TASK_DETAIL_HEIGHT_HOLD_MAX_FRAMES || contentHeight() >= held - 1) {
            finish();
            return;
        }
        later(tick);
    };
    later(tick);
}

