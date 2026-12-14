"use strict";

// 域模块：只声明端点、请求体与响应归一；实际发请求统一走 ApiCore。
(function () {
    const domains = (window.ApiDomains = window.ApiDomains || {});
    domains.tasks = {
    async getTasks(scope = 1, sessionId = this.getActiveSessionId()) {
        const data = await this._request("GET", "/api/tasks", {
            params: { session_id: sessionId, scope },
            requestKey: `tasks:list:${sessionId}:${scope}`,
        });
        return data || { items: [] };
    },

    // 任务大厅搜索：服务端按 Task ID / 标题 / 初始提示词匹配，只回 id 集合；
    // 同一 requestKey 让后发请求中止前一条，乱序回包不会盖住新结果。
    async searchTasks(query, { sessionId = "all", limit = 200 } = {}) {
        const data = await this._request("GET", "/api/tasks/search", {
            params: { q: String(query || "").trim(), session_id: sessionId, limit },
            requestKey: "tasks:search",
        });
        return data || { task_ids: [], truncated: false };
    },

    async getTaskWorkerStatus() {
        const data = await this._request("GET", "/api/tasks/worker-status", {
            requestKey: "tasks:worker-status",
        });
        return data || {};
    },

    async getTask(taskId, markRead = false, { modelCallLimit = null } = {}) {
        // 大任务详情负载与节点数正相关（token 明细、调用记录、根节点详情等），
        // 10s 默认超时在大树上会误报 "Failed to open task: Request timeout"。
        // modelCallLimit=0 让服务端不带调用明细（Token 抽屉自己走 /token-ledger）。
        return this._request("GET", `/api/tasks/${taskId}`, {
            params: {
                mark_read: markRead,
                model_call_limit: modelCallLimit === null || modelCallLimit === undefined
                    ? undefined
                    : Math.max(0, Number(modelCallLimit) || 0),
            },
            requestKey: `tasks:detail:${taskId}`,
            timeoutMs: 120000,
        });
    },

    async getTaskModelConfig(taskId) {
        return this._request("GET", `/api/tasks/${taskId}/model-config`, {
            requestKey: `tasks:model-config:${taskId}`,
            timeoutMs: 15000,
        });
    },

    // 任务级模型链覆盖：只写任务行。缺席的车道不动，空数组＝恢复跟随全局；
    // 绝不走模型页的保存车道（那条会整份替换全局组字典）。
    // 载荷键与面板/后端同一形状（snake_case route entries）。
    async updateTaskModelConfig(taskId, { execution_route_entries = null, inspection_route_entries = null } = {}) {
        const body = {};
        if (execution_route_entries !== null) body.execution_route_entries = execution_route_entries;
        if (inspection_route_entries !== null) body.inspection_route_entries = inspection_route_entries;
        return this._request("PATCH", `/api/tasks/${taskId}/model-config`, {
            body,
            requestKey: `tasks:model-config-save:${taskId}`,
            timeoutMs: 15000,
        });
    },

    async getTaskTokenLedger(taskId, { limit = 300 } = {}) {
        // 独立的 requestKey：同 key 的后发请求会 abort 前一条，蹭 tasks:detail:* 会让
        // 点「刷新」打断一次正在加载的大任务详情。
        return this._request("GET", `/api/tasks/${taskId}/token-ledger`, {
            params: { limit },
            requestKey: `tasks:token-ledger:${taskId}`,
            timeoutMs: 30000,
        });
    },

    async getTaskModelCallPage(taskId, { page = 1, size = 100, anchor = null } = {}) {
        // 明细按页取数：只回一页，不带按模型 rollup。anchor 为 null 时服务端按当前账本
        // 尾部起算，之后每次翻页都回传同一个 anchor，页号才不会随新调用漂移。
        const params = { page, size };
        if (anchor !== null && anchor !== undefined && Number(anchor) > 0) params.anchor = Number(anchor);
        return this._request("GET", `/api/tasks/${taskId}/model-call-page`, {
            params,
            requestKey: `tasks:model-call-page:${taskId}`,
            timeoutMs: 30000,
        });
    },

    async getTaskNodeDetail(taskId, nodeId, { detailLevel = "summary" } = {}) {
        const normalizedDetailLevel = String(detailLevel || "summary").trim().toLowerCase() === "full"
            ? "full"
            : "summary";
        const data = await this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}`, {
            params: {
                detail_level: normalizedDetailLevel,
            },
            requestKey: `tasks:node:${taskId}:${nodeId}:${normalizedDetailLevel}`,
        });
        return data.item || null;
    },

    // 节点消息窄口：settle 轮询的取数道。只回 message_list + sent_message_list，
    // 不解析轨迹——full 详情的多 MB 轨迹对"判那条消息落账没"是纯浪费。
    async getTaskNodeMessages(taskId, nodeId) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/messages`, {
            requestKey: `tasks:node-messages:${taskId}:${nodeId}`,
            timeoutMs: 15000,
        });
    },

    // 「加载更多消息」的分页口：详情随包只带最近一窗消息，更早的按 notification_id
    // 游标现取。has_more=false 表示更旧再无消息。
    async getTaskNodeMessagePage(taskId, nodeId, { direction = "inbox", before = "", limit = 200 } = {}) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/message-page`, {
            params: {
                direction: direction === "outbox" ? "outbox" : "inbox",
                before: String(before || "").trim() || undefined,
                limit: Math.max(1, Number(limit) || 200),
            },
            requestKey: `tasks:node-message-page:${taskId}:${nodeId}:${direction}:${String(before || "").trim()}`,
            timeoutMs: 30000,
        });
    },

    // full 档轮次窗口的分页口：取 before_seq 之前的更早轮次（老→新），
    // 「加载更早轮次」每拍 limit 轮，has_more=false 表示再往前没有了。
    async getTaskNodeTraceTurns(taskId, nodeId, { beforeSeq = 0, limit = 200 } = {}) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/trace-turns`, {
            params: {
                before_seq: Number(beforeSeq) > 0 ? Number(beforeSeq) : undefined,
                limit: Math.max(1, Number(limit) || 200),
            },
            requestKey: `tasks:node-trace-turns:${taskId}:${nodeId}:${Number(beforeSeq) || 0}:${Math.max(1, Number(limit) || 200)}`,
            timeoutMs: 30000,
        });
    },

    // 窄口：一次工具调用的完整入参。摘要档工具步只带 160 字预览时按 call id 回取。
    async getTaskNodeToolArguments(taskId, nodeId, toolCallId) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/tool-arguments`, {
            params: {
                tool_call_id: String(toolCallId || "").trim(),
            },
        });
    },

    async pauseTaskNode(taskId, nodeId, { cascade = false, remark = "" } = {}) {
        const data = await this._request("POST", `/api/tasks/${taskId}/nodes/${nodeId}/pause`, {
            body: { cascade: !!cascade, remark: String(remark || "") },
        });
        return data.node || null;
    },

    async resumeTaskNode(taskId, nodeId) {
        const data = await this._request("POST", `/api/tasks/${taskId}/nodes/${nodeId}/resume`);
        return data.node || null;
    },

    async getTaskErrorLog(taskId) {
        return this._request("GET", `/api/tasks/${taskId}/error-log`, {
            requestKey: `tasks:error-log:${taskId}`,
        });
    },

    async getTaskProcesses(taskId) {
        return this._request("GET", `/api/tasks/${taskId}/processes`, {
            requestKey: `tasks:processes:${taskId}`,
            timeoutMs: 15000,
        });
    },

    async stopTaskProcess(taskId, pid) {
        return this._request("POST", `/api/tasks/${taskId}/processes/${pid}/stop`, {
            timeoutMs: 30000,
        });
    },

    async getTaskToolJobs(taskId) {
        // 节点后台工具作业（无 PID）；前端与 /processes 按 kind 合并渲染。
        return this._request("GET", `/api/tasks/${taskId}/tool-jobs`, {
            requestKey: `tasks:tool-jobs:${taskId}`,
            timeoutMs: 15000,
        });
    },

    async stopTaskToolJob(taskId, jobId) {
        return this._request("POST", `/api/tasks/${taskId}/tool-jobs/${encodeURIComponent(jobId)}/stop`, {
            timeoutMs: 30000,
        });
    },

    async getTaskNodeErrorLog(taskId, nodeId) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/error-log`, {
            requestKey: `tasks:node-error-log:${taskId}:${nodeId}`,
        });
    },

    // 派生记录窄口：详情响应不再带这一块（实盘 183 轮 864 KB），与 error-log 同批落地。
    async getTaskNodeSpawnRounds(taskId, nodeId) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/spawn-rounds`, {
            requestKey: `tasks:node-spawn-rounds:${taskId}:${nodeId}`,
        });
    },

    async getTaskNodeLatestContext(taskId, nodeId) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/latest-context`, {
            requestKey: `tasks:node-context:${taskId}:${nodeId}`,
        });
    },

    async getTaskTreeSnapshot(taskId, { maxNodes = null, afterNodeId = "" } = {}) {
        return this._request("GET", `/api/tasks/${taskId}/tree-snapshot`, {
            params: {
                max_nodes: maxNodes !== null && maxNodes !== undefined ? Math.max(1, Number(maxNodes) || 1) : undefined,
                after_node_id: afterNodeId || undefined,
            },
            // 游标进入 requestKey：不同分块的请求互不打断，重试相同分块时仍可去重。
            requestKey: `tasks:tree-snapshot:${taskId}:${String(afterNodeId || "")}`,
            timeoutMs: 30000,
        });
    },

    async getTaskTreeReconciliation(taskId) {
        return this._request("GET", `/api/tasks/${taskId}/tree-reconciliation`, {
            requestKey: `tasks:tree-reconciliation:${taskId}`,
            timeoutMs: 15000,
        });
    },

    async getTaskNodeTreeSubtree(taskId, nodeId, { roundId = "" } = {}) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/tree-subtree`, {
            params: {
                round_id: roundId || undefined,
            },
            requestKey: `tasks:tree-subtree:${taskId}:${nodeId}:${roundId || "default"}`,
        });
    },

    // 定向通知：节点详情页输入框（chatbox 来源），节点被回投提示引导回操作员线程。
    async appendTaskNodeNotice(taskId, nodeId, message) {
        return this._request("POST", `/api/tasks/${taskId}/nodes/${nodeId}/notice`, {
            body: { message: String(message || "") },
            timeoutMs: 30000,
        });
    },

    // chatbox 回投读数：该节点的回投清单（行带 reply_to/status），用于「新回复」图标归组。
    async getNodeChatbox(taskId, nodeId) {
        return this._request("GET", `/api/tasks/${taskId}/nodes/${nodeId}/chatbox`, {
            requestKey: `tasks:node-chatbox:${taskId}:${nodeId}`,
            timeoutMs: 15000,
        });
    },

    // 销账未读回投：replyTo 非空只销那条来信名下的；点开「新回复」图标即调用。
    async markNodeChatboxRead(taskId, nodeId, replyTo = "") {
        return this._request("POST", `/api/tasks/${taskId}/nodes/${nodeId}/chatbox/read`, {
            body: { reply_to: String(replyTo || "") },
            timeoutMs: 15000,
        });
    },

    async pauseTask(taskId) {
        const data = await this.post(`/api/tasks/${taskId}/pause`);
        return data.task || null;
    },

    async resumeTask(taskId) {
        const data = await this.post(`/api/tasks/${taskId}/resume`);
        return data.task || null;
    },

    async getTaskPauseState(taskId) {
        const data = await this._request("GET", `/api/tasks/${taskId}/pause-state`, {
            requestKey: `tasks:pause-state:${taskId}`,
            timeoutMs: 5000,
        });
        return data.item || null;
    },

    async cancelTask(taskId) {
        const data = await this.post(`/api/tasks/${taskId}/cancel`);
        return data.task || null;
    },

    async deleteTask(taskId, options = {}) {
        const normalized = options && typeof options === "object" && !Array.isArray(options) ? options : {};
        return this._request("DELETE", `/api/tasks/${taskId}`, normalized);
    },

    async clearTaskTempFiles(taskId, options = {}) {
        const normalized = options && typeof options === "object" && !Array.isArray(options) ? options : {};
        return this._request("POST", `/api/tasks/${taskId}/clear-temp`, normalized);
    },

    async bulkDeleteTasks(taskIds = [], options = {}) {
        const normalized = options && typeof options === "object" && !Array.isArray(options) ? options : {};
        const body = {
            task_ids: Array.isArray(taskIds) ? taskIds : [],
        };
        return this._request("POST", "/api/tasks/bulk-delete", {
            ...normalized,
            body,
        });
    },

    async getTaskArtifacts(taskId) {
        const data = await this.get(`/api/tasks/${taskId}/artifacts`);
        return data.items || [];
    },

    async getTaskArtifact(taskId, artifactId) {
        return this.get(`/api/tasks/${taskId}/artifacts/${artifactId}`);
    },

    async describeContent({ ref = "", path = "", view = "canonical" } = {}) {
        return this.get("/api/content/describe", { ref, path, view });
    },

    async searchContent({ query, ref = "", path = "", view = "canonical", limit = 10, before = 2, after = 2 } = {}) {
        return this.get("/api/content/search", { query, ref, path, view, limit, before, after });
    },

    async openContent({ ref = "", path = "", view = "canonical", startLine = null, endLine = null, aroundLine = null, window = null } = {}) {
        return this.get("/api/content/open", {
            ref,
            path,
            view,
            start_line: startLine,
            end_line: endLine,
            around_line: aroundLine,
            window,
        });
    },

    async readContent({ ref = "", path = "", view = "canonical" } = {}) {
        return this.get("/api/content/read", { ref, path, view });
    },

    async applyTaskArtifact(taskId, artifactId) {
        return this.post(`/api/tasks/${taskId}/artifacts/${artifactId}/apply`);
    }
    };
})();
