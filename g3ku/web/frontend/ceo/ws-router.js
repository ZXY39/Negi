"use strict";

// CEO websocket 的 type -> handler 表。连接生命周期（open/close/重连、token 陈旧守卫）
// 留在 org_graph_app.js 的 initCeoWs；这里只处理已解析帧的分发与各类型守卫。
// 本文件必须在 org_graph_app.js 之前加载。

function handleCeoSnapshotFrame(payload, effectiveSessionId) {
    clearCeoReplyDeltaBuffer(effectiveSessionId);
    S.ceoWsLastErrorCode = "";
    // 整帧快照解析成功 = 这条车道又干净了，重连预算重新充满。
    S.ceoWsParseResyncs = 0;
    const partial = payload.data?.partial === true;
    const previousEntry = getCeoSessionSnapshotCache(effectiveSessionId);
    let messages = payload.data?.messages || [];
    if (partial) {
        const cachedMessages = previousEntry?.messages || [];
        const cachedInflightRunning = String(previousEntry?.inflight_turn?.status || "").trim().toLowerCase() === "running";
        messages = cachedInflightRunning ? cachedMessages : mergeCeoSnapshotTailMessages(cachedMessages, messages);
    }
    const snapshotEntry = {
        session_id: effectiveSessionId,
        messages,
        inflight_turn: stampCeoInflightCompressionSeenAt(payload.data?.inflight_turn || null),
        preserved_turn: payload.data?.preserved_turn || null,
        compression: payload.data?.compression || null,
    };
    if (effectiveSessionId) {
        setCeoSessionSnapshotCache(effectiveSessionId, snapshotEntry);
        hideCeoSessionLoadingToast(effectiveSessionId);
    }
    // 快照自己也带会话级 compression：与 ceo.state 谁先到都能认领，恢复不依赖消息顺序。
    adoptCeoContextCompression(effectiveSessionId, payload.data?.compression);
    if (effectiveSessionId === activeSessionId()) {
        renderCeoSnapshot(
            messages,
            payload.data?.inflight_turn || null,
            { sessionId: effectiveSessionId, preservedTurn: payload.data?.preserved_turn || null }
        );
    }
    S.ceoSessionBusy = false;
    renderCeoSessions();
    syncCeoSessionActions();
    syncCeoPrimaryButton();
    if (effectiveSessionId === activeSessionId()) {
        syncCeoApprovalFromSnapshotEntry(effectiveSessionId, snapshotEntry, {
            authoritative: true,
            refreshServer: false,
        });
    }
}

// error 帧的标题与档位按码给：这条车道上的 error 不一定都是"连不上"，全兜成
// 「连接失败」会把"这条会话已经没有行可接了"报成网络故障。文案优先取帧里带的 `message`，
// 其次取本档的 `text`，最后才是 ApiClient 的通用文案——服务端在这条道上只印 `code`，
// 所以 `session_not_found` 这句必须长在显示侧，否则标题与正文会复读同一个词。
const CEO_WS_ERROR_TOASTS = {
    no_model_configured: { title: "未配置模型", kind: "warn" },
    session_not_found: {
        title: "会话已不存在",
        kind: "warn",
        text: "这条会话已经不在了（被删除，或作为渠道会话隐了身）。",
    },
};

function handleCeoWsErrorFrame(payload) {
    const code = ApiClient.getErrorCode(payload.data || {});
    if (code === "ceo_approval_pending") {
        showToast({
            title: "等待审批",
            text: ApiClient.friendlyErrorMessage(
                payload.data || {},
                payload.data?.message || "当前存在待审批工具调用，请先完成审批。",
            ),
            kind: "warn",
            durationMs: 2600,
        });
        if (typeof refreshCeoApprovalFromServer === "function") {
            void refreshCeoApprovalFromServer(activeSessionId(), { quiet: true });
        }
        return;
    }
    if (!code || code === S.ceoWsLastErrorCode) return;
    S.ceoWsLastErrorCode = code;
    const toast = CEO_WS_ERROR_TOASTS[code] || { title: "连接失败", kind: "error" };
    showToast({
        title: toast.title,
        text: ApiClient.friendlyErrorMessage(payload.data || {}, toast.text || "连接失败"),
        kind: toast.kind,
        durationMs: 5200,
    });
}

function handleCeoTurnInterruptFrame(payload, effectiveSessionId) {
    if (typeof syncCeoApprovalFromInterrupts === "function") {
        syncCeoApprovalFromInterrupts(payload.data?.interrupts || [], effectiveSessionId, { authoritative: true });
    }
}

function handleCeoTurnPatchFrame(payload, effectiveSessionId) {
    clearCeoReplyDeltaBuffer(effectiveSessionId, {
        turnId: payload.data?.inflight_turn?.turn_id || payload.data?.preserved_turn?.turn_id || "",
    });
    // 会话级压缩载体每帧覆盖一次，缺键就当成"没有在进行中"：缓存是合并语义，
    // 不显式覆盖的话，压缩结束后的那一帧不会把上一帧的 running 摘掉，线会留在屏上。
    if (effectiveSessionId) {
        const patchCompression = normalizeCeoSnapshotCompression(payload.data?.compression);
        const compressionForCache = String(patchCompression?.status || "").trim().toLowerCase() === "running"
            ? { ...patchCompression, seen_at: Date.now() }
            : null;
        setCeoSessionSnapshotCache(effectiveSessionId, { compression: compressionForCache });
    }
    const patchEntry = {
        session_id: effectiveSessionId,
        inflight_turn: stampCeoInflightCompressionSeenAt(payload.data?.inflight_turn || null),
        preserved_turn: payload.data?.preserved_turn || null,
    };
    if (effectiveSessionId === activeSessionId()) {
        patchCeoInflightTurn(patchEntry.preserved_turn, {
            sessionId: effectiveSessionId,
            cacheField: "preserved_turn",
        });
        patchCeoInflightTurn(patchEntry.inflight_turn, {
            sessionId: effectiveSessionId,
            cacheField: "inflight_turn",
        });
    } else if (effectiveSessionId) {
        setCeoSessionSnapshotCache(effectiveSessionId, patchEntry);
    }
    if (effectiveSessionId === activeSessionId()) {
        const patchInterrupts = ceoApprovalInterruptsFromSnapshotEntry(patchEntry);
        if (patchInterrupts.length) {
            syncCeoApprovalFromSnapshotEntry(effectiveSessionId, patchEntry, {
                authoritative: true,
                refreshServer: false,
            });
        }
    }
}

function handleCeoReplyFinalFrame(payload, effectiveSessionId) {
    clearCeoReplyDeltaBuffer(effectiveSessionId, { turnId: payload.data?.turn_id || "" });
    finalizeCeoTurn(payload.data?.text || "", payload.data || {});
}

function handleCeoReplyDeltaFrame(payload, effectiveSessionId) {
    queueCeoReplyDelta(payload.data || {}, { sessionId: effectiveSessionId });
}

function handleCeoReasoningDeltaFrame(payload, effectiveSessionId) {
    applyCeoReasoningDelta(payload.data || {}, { sessionId: effectiveSessionId });
}

function handleCeoAgentToolFrame(payload) {
    appendCeoToolEvent(payload.data || {});
}

function handleCeoErrorFrame(payload) {
    handleCeoError(payload.data || {});
}

function handleCeoEditForkGatesFrame(payload, effectiveSessionId) {
    applyCeoEditForkGates(payload.data || {}, effectiveSessionId);
}

// 历史行的 token 用量是握手后补发的一帧：首帧不带它（请求工件聚合要 3–17 秒）。
function handleCeoSnapshotUsageFrame(payload, effectiveSessionId) {
    applyCeoSnapshotUsage(payload.data || {}, effectiveSessionId);
}

function handleCeoControlAckFrame(payload) {
    handleCeoControlAck(payload.data || {});
}

function handleCeoStateFrame(payload) {
    applyCeoState(payload.data?.state || {}, payload.data || {});
}

function handleCeoCompressionMarkerFrame(payload, effectiveSessionId) {
    applyCeoCompressionMarker(effectiveSessionId, payload.data || {});
}

function handleCeoTurnDiscardFrame(payload) {
    discardActiveCeoTurn({ source: payload.data?.source || "", turnId: payload.data?.turn_id || "" });
}

function handleCeoSessionsSnapshotFrame(payload) {
    applyCeoSessionsPayload(payload.data || {});
}

function handleCeoSessionsPatchFrame(payload) {
    applyCeoSessionPatch(payload.data || {});
}

function handleTaskArtifactAppliedFrame() {
    void loadTaskArtifacts();
}

// 守卫留在条目内部：上提到 dispatcher 会把"后台会话也更新"的行为一起改掉。
const CEO_WS_HANDLERS = {
    "snapshot.ceo": handleCeoSnapshotFrame,
    error: handleCeoWsErrorFrame,
    "ceo.state": handleCeoStateFrame,
    "ceo.control_ack": handleCeoControlAckFrame,
    "ceo.turn.interrupt": (payload, effectiveSessionId) => {
        if (effectiveSessionId === activeSessionId()) handleCeoTurnInterruptFrame(payload, effectiveSessionId);
    },
    "ceo.compression.marker": handleCeoCompressionMarkerFrame,
    "ceo.turn.patch": handleCeoTurnPatchFrame,
    "ceo.edit_fork.gates": (payload, effectiveSessionId) => {
        if (effectiveSessionId === activeSessionId()) handleCeoEditForkGatesFrame(payload, effectiveSessionId);
    },
    "ceo.snapshot.usage": handleCeoSnapshotUsageFrame,
    "ceo.agent.tool": (payload, effectiveSessionId) => {
        if (effectiveSessionId === activeSessionId()) handleCeoAgentToolFrame(payload);
    },
    "ceo.error": (payload, effectiveSessionId) => {
        if (effectiveSessionId === activeSessionId()) handleCeoErrorFrame(payload);
    },
    "ceo.reasoning.delta": handleCeoReasoningDeltaFrame,
    "ceo.reply.delta": handleCeoReplyDeltaFrame,
    "ceo.reply.final": (payload, effectiveSessionId) => {
        if (effectiveSessionId === activeSessionId()) handleCeoReplyFinalFrame(payload, effectiveSessionId);
    },
    "ceo.turn.discard": (payload, effectiveSessionId) => {
        if (effectiveSessionId === activeSessionId()) handleCeoTurnDiscardFrame(payload);
    },
    "ceo.sessions.snapshot": handleCeoSessionsSnapshotFrame,
    "ceo.sessions.patch": handleCeoSessionsPatchFrame,
    "ceo.tool_jobs": (payload, effectiveSessionId) => {
        if (typeof handleCeoToolJobsFrame === "function") handleCeoToolJobsFrame(payload, effectiveSessionId);
    },
    "task.artifact.applied": (payload) => {
        if (payload.data?.task_id === S.currentTaskId) handleTaskArtifactAppliedFrame(payload);
    },
};

// 概览只在这几类帧上标脏：会话目录与后台作业变了才值得重拉，回复增量不必。
const CEO_OVERVIEW_DIRTY_FRAMES = new Set([
    "ceo.sessions.snapshot",
    "ceo.sessions.patch",
    "ceo.tool_jobs",
    "ceo.state",
]);

function dispatchCeoWsFrame(payload, effectiveSessionId) {
    const handler = CEO_WS_HANDLERS[payload?.type];
    if (handler) handler(payload, effectiveSessionId);
    if (CEO_OVERVIEW_DIRTY_FRAMES.has(payload?.type) && typeof notifyCeoOverviewChanged === "function") {
        notifyCeoOverviewChanged();
    }
}
