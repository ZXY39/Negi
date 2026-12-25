// 记忆写路径：失败停车重试/放弃、note 保存、浏览器解压/删除/编辑保存。
// 状态与渲染仍在 memory/store.js 与 org_graph_app.js。

function confirmMemoryIsolationChanges(items, sessions, onSaved) {
    const enabling = [];
    const disabling = [];
    for (const change of items) {
        const row = sessions.find((entry) => entry.session_key === change.session_key);
        if (!row) return;
        const isolated = change.mode === "inherit" ? !row.default_enabled : change.mode === "disabled";
        (isolated ? enabling : disabling).push(row.title || row.session_key);
    }
    openMemoryIsolationConfirm({
        enabling, disabling,
        save: async (password) => {
            const payload = await ApiClient.updateMemoryLocalSyncSessions(items, password);
            onSaved(payload);
            if (items.some((change) => change.session_key === activeSessionId())) {
                scheduleCeoComposerUsageRefresh({ immediate: true });
            }
        },
    });
}

function openMemoryIsolationConfirm({ enabling = [], disabling = [], createSession = false, save }) {
    const lines = [];
    if (enabling.length) {
        lines.push("开启隔离（" + enabling.length + "） " + enabling.join("、"),
            "会话及其创建的任务只能使用私有记忆。全局记忆和笔记将从后续上下文中移除，不能读取或修改。指定 global 的写入也会转入私有记忆。");
        if (!createSession) lines.push("待处理的普通写入和自动复核将转到对应的会话或任务私有记忆。");
    }
    if (disabling.length) {
        lines.push("解除隔离（" + disabling.length + "） " + disabling.join("、"),
            "会话及其创建的任务将重新读取和修改全局记忆。全局记忆会进入上下文，新写入的全局内容可被其他未隔离会话使用。已进入私有队列的请求仍在私有域处理。");
    }
    lines.push(createSession
        ? "确认后将创建一个隔离的本地会话，保留输入框内容，从第一条消息开始生效。"
        : "确认后立即生效，包括正在运行的任务。已发送的请求和历史消息保持原样，已有记忆不会被迁移或删除。");
    const label = enabling.length && disabling.length ? "保存隔离设置" : enabling.length ? "开启记忆隔离" : "解除记忆隔离";
    openConfirm({
        title: label + "？",
        text: lines.join("\n\n"),
        confirmLabel: label,
        confirmKind: disabling.length ? "danger" : "success",
        input: { label: "项目解锁口令", type: "password", placeholder: "仅本次切换使用", required: true },
        inputPlain: true,
        textFull: enabling.length + disabling.length === 1,
        inlineErrors: true,
        onConfirm: async ({ value }) => {
            if (!value) throw new Error("请输入项目解锁口令。");
            await save(value);
            showToast({
                title: "记忆隔离设置已生效",
                text: createSession ? "已创建隔离的本地会话。" : "所选会话和它们创建的任务已同步更新。",
                kind: "success",
                durationMs: 3200,
            });
        },
    });
}

function runMemoryLocalSyncSave() {
    const state = ensureMemoryLocalSyncState();
    if (state.busy || state.loading) return;
    const items = memoryLocalSyncChanges();
    if (!items.length) {
        closeMemoryLocalSyncSettings();
        return;
    }
    confirmMemoryIsolationChanges(items, state.items, () => {
        closeMemoryLocalSyncSettings();
        void loadMemoryDomains({ force: true });
    });
}

async function runMemoryNoteSave(ref, body) {
    const preview = S.memoryNotePreview;
    if (preview.saving) return;
    preview.saving = true;
    renderMemoryNotePreview();
    try {
        await ApiClient.updateMemoryNote(ref, body, "manual-ui", "", memoryBrowserDomainQuery());
        preview.editMode = false;
        preview.body = body;
        preview.editBody = "";
    } catch (error) {
        showToast({ title: "保存失败", text: error?.message || "note 修改未成功，请稍后重试", kind: "error", durationMs: 5000 });
    } finally {
        preview.saving = false;
        renderMemoryNotePreview();
    }
}

async function runMemoryBrowserUncompress(memoryId) {
    const id = String(memoryId || "").trim();
    if (!id || S.memoryBrowser.actionBusy) return;
    S.memoryBrowser.actionBusy = `uncompress:${id}`;
    renderMemoryBrowserList();
    try {
        const result = await ApiClient.uncompressCurrentMemory(id, "manual-ui", "", memoryBrowserDomainQuery());
        const item = result?.item || {};
        showToast({
            title: item.changed ? "已回暖" : "这条本来就是全文",
            text: item.changed
                ? `这条记忆已恢复全文常驻，当前常驻 ${item.resident_chars_after} 字（触发线 ${item.compress_trigger_chars}）。`
                : "",
            kind: "success",
            durationMs: 4200,
        });
        await loadMemoryBrowser();
    } catch (error) {
        showToast({
            title: "回暖失败",
            text: error?.message || "这条记忆没能放回去，请稍后重试",
            kind: "error",
            durationMs: 5200,
        });
    } finally {
        S.memoryBrowser.actionBusy = "";
        renderMemoryBrowserList();
    }
}

async function runMemoryBrowserDelete(memoryIds) {
    const ids = [...new Set((Array.isArray(memoryIds) ? memoryIds : []).map((id) => String(id || "").trim()).filter(Boolean))];
    if (!ids.length || S.memoryBrowser.actionBusy) return;
    S.memoryBrowser.actionBusy = `delete:${ids.length}`;
    renderMemoryBrowserList();
    try {
        const result = await ApiClient.deleteCurrentMemories(ids, "manual-ui", "", memoryBrowserDomainQuery());
        const status = String(result?.item?.status || "").trim();
        showToast({
            title: status === "queued" ? "已提交删除" : "删除请求未被受理",
            text: status === "queued"
                ? `${ids.length} 条记忆的删除请求已交给记忆 agent，处理结果见「已处理批次」。`
                : "这条请求没有进入队列，记忆内容未改动。",
            kind: status === "queued" ? "success" : "warn",
            durationMs: 4200,
        });
        const selected = { ...(S.memoryBrowser.selected || {}) };
        ids.forEach((id) => delete selected[id]);
        S.memoryBrowser.selected = selected;
        S.memoryBrowser.deleteDialog = { open: false, memoryIds: [], notes: [], busy: false };
        renderMemoryDeleteDialog();
        await loadMemoryBrowser();
    } catch (error) {
        S.memoryBrowser.deleteDialog.busy = false;
        renderMemoryDeleteDialog();
        showToast({ title: "删除失败", text: error?.message || "记忆删除未成功，请稍后重试", kind: "error", durationMs: 5000 });
    } finally {
        S.memoryBrowser.actionBusy = "";
        renderMemoryBrowserList();
    }
}

async function runMemoryBrowserEditSave(memoryId, body, minimal) {
    if (S.memoryBrowser.actionBusy) return;
    S.memoryBrowser.editDialog = { ...S.memoryBrowser.editDialog, busy: true };
    S.memoryBrowser.actionBusy = `update:${memoryId}`;
    renderMemoryBrowserEditState();
    try {
        const original = (Array.isArray(S.memoryBrowser.items) ? S.memoryBrowser.items : [])
            .find((item) => String(item?.memory_id || "").trim() === memoryId);
        const originalMinimal = String(original?.minimal_memory || "");
        const minimalChanged = minimal.trim() !== originalMinimal;
        await ApiClient.updateCurrentMemory(memoryId, {
            memoryBody: body.trim(),
            minimalMemory: minimalChanged ? minimal.trim() : null,
            reason: "manual-ui",
            domain: memoryBrowserDomainQuery(),
        });
        showToast({ title: "已提交修改", text: "修改请求已交给记忆 agent 处理，落库结果以「已处理批次」的台账为准。", kind: "success" });
        S.memoryBrowser.editDialog = { open: false, memoryId: "", body: "", minimal: "", busy: false };
        await loadMemoryBrowser();
    } catch (error) {
        showToast({ title: "保存失败", text: error?.message || "记忆修改未成功，请稍后重试", kind: "error", durationMs: 5000 });
        S.memoryBrowser.editDialog = { ...S.memoryBrowser.editDialog, busy: false };
    } finally {
        S.memoryBrowser.actionBusy = "";
        renderMemoryBrowserEditState();
    }
}

async function runMemoryFailedAction(action, failedId) {
    const target = String(failedId || "").trim();
    if (!target || S.memoryFailedActionBusy) return;
    const isRetry = action === "retry";
    S.memoryFailedActionBusy = `${action}:${target}`;
    renderMemoryView();
    showToast({
        title: isRetry ? "正在重新入队" : "正在删除待处理记忆",
        text: "",
        kind: "info",
        durationMs: 0,
        persistent: true,
        spin: true,
    });
    try {
        if (isRetry) {
            await ApiClient.retryMemoryFailed(target, "manual-ui", "", memoryRowDomainKey("failed", target));
        } else {
            await ApiClient.discardMemoryFailed(target, "manual-ui", "", memoryRowDomainKey("failed", target));
        }
        closeMemoryDetailPreview();
        if (isRetry) {
            showToast({ title: "已重试", text: "失败记忆已重新入队尾，等待再次处理。", kind: "success" });
        } else {
            showToast({ title: "删除成功", text: "", kind: "success" });
        }
        await loadMemoryView({ force: true, quiet: true });
    } catch (error) {
        showToast({
            title: isRetry ? "重试失败" : "放弃失败",
            text: error?.message || "操作未成功，请稍后重试",
            kind: "error",
            durationMs: 5000,
        });
    } finally {
        S.memoryFailedActionBusy = "";
        renderMemoryView();
    }
}

async function runMemoryDreamTrigger() {
    if (S.memoryDreamBusy) return;
    if (!memoryBrowserDomainQuery()) {
        showToast({ title: "请先选择会话或任务", text: "整理记忆作用在「查看记忆」当前选中的域上。", kind: "warn" });
        return;
    }
    S.memoryDreamBusy = true;
    renderMemoryView();
    showToast({ title: "正在触发整理", text: "", kind: "info", durationMs: 0, persistent: true, spin: true });
    try {
        const result = await ApiClient.triggerMemoryDream("", memoryBrowserDomainQuery());
        const status = String(result?.item?.status || "").trim();
        showToast({
            title: status === "already_queued" ? "整理已在队列中" : "已触发整理",
            text: status === "already_queued"
                ? "已有一次整理在排队或处理中，不重复触发。"
                : "全量整理请求已入队，记忆 agent 会尽快处理，结果见「已处理批次」。",
            kind: "success",
            durationMs: 4200,
        });
        await loadMemoryView({ force: true, quiet: true });
    } catch (error) {
        showToast({ title: "触发失败", text: error?.message || "整理请求未成功，请稍后重试", kind: "error", durationMs: 5000 });
    } finally {
        S.memoryDreamBusy = false;
        renderMemoryView();
    }
}

async function runMemoryQueueCancel(requestId) {
    const target = String(requestId || "").trim();
    if (!target || S.memoryQueueCancelBusy) return;
    S.memoryQueueCancelBusy = target;
    renderMemoryView();
    try {
        await ApiClient.cancelMemoryQueue(target, "manual-ui", "", memoryRowDomainKey("queue", target));
        if (String(S.memoryDetailPreview?.key || "").trim() === target) closeMemoryDetailPreview();
        await loadMemoryView({ force: true, quiet: true });
    } catch (error) {
        showToast({ title: "取消失败", text: error?.message || "操作未成功，请稍后重试", kind: "error", durationMs: 5000 });
    } finally {
        S.memoryQueueCancelBusy = "";
        renderMemoryView();
    }
}
