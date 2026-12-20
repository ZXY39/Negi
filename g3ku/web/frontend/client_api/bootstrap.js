"use strict";

// 域模块：只声明端点、请求体与响应归一；实际发请求统一走 ApiCore。
(function () {
    const domains = (window.ApiDomains = window.ApiDomains || {});
    domains.bootstrap = {
    async getBootstrapStatus(options = {}) {
        const normalized = options && typeof options === "object" && !Array.isArray(options) ? options : {};
        const data = await this._request("GET", "/api/bootstrap/status", normalized);
        return data.item || null;
    },

    async setupBootstrap(payload) {
        const data = await this.post("/api/bootstrap/setup", payload || {});
        return data.item || null;
    },

    // 原生目录框由服务端弹出并等到用户操作完成，超时按分钟级给。
    async pickBootstrapDataDir() {
        const data = await this._request("POST", "/api/bootstrap/pick-data-dir", { timeoutMs: 600000 });
        return data.item || null;
    },

    async _waitForBootstrapRuntimeReady({ maxPolls = 6, pollIntervalMs = 1000, onProgress = null } = {}) {
        const totalPolls = Math.max(1, Number(maxPolls) || 1);
        for (let pollIndex = 0; pollIndex < totalPolls; pollIndex += 1) {
            if (pollIndex > 0) {
                await this._delay(pollIntervalMs);
            }
            try {
                const status = await this.getBootstrapStatus({ timeoutMs: 4000 });
                const runtime = status?.runtime && typeof status.runtime === "object" ? status.runtime : {};
                const mode = String(status?.mode || "").trim().toLowerCase();
                const runtimeReady = Boolean(status?.runtime_ready ?? runtime.ready);
                const runtimeBootstrapping = Boolean(status?.runtime_bootstrapping ?? runtime.bootstrapping);
                if (typeof onProgress === "function") {
                    onProgress({
                        mode,
                        status,
                        runtimeReady,
                        runtimeBootstrapping,
                        pollIndex: pollIndex + 1,
                        totalPolls,
                    });
                }
                if (mode === "unlocked" && runtimeReady) {
                    return status;
                }
                if (mode !== "unlocked" && !runtimeBootstrapping) {
                    return null;
                }
            } catch (error) {
                if (typeof onProgress === "function") {
                    onProgress({
                        mode: "",
                        status: null,
                        runtimeReady: false,
                        runtimeBootstrapping: false,
                        pollIndex: pollIndex + 1,
                        totalPolls,
                        error,
                    });
                }
            }
        }
        return null;
    },

    async unlockBootstrap(payload, { onRetry = null, onProgress = null } = {}) {
        const maxRetries = 3;
        let lastTimeoutError = null;
        for (let retryIndex = 0; retryIndex <= maxRetries; retryIndex += 1) {
            try {
                const data = await this._request("POST", "/api/bootstrap/unlock", {
                    body: payload || {},
                    requestKey: this._bootstrapUnlockRequestKey,
                    timeoutMs: 15000,
                });
                return data.item || null;
            } catch (error) {
                if (!this._isTimeoutError(error)) {
                    throw error;
                }
                lastTimeoutError = error;
                const recoveredStatus = await this._waitForBootstrapRuntimeReady({ onProgress });
                if (recoveredStatus) {
                    return recoveredStatus;
                }
                if (retryIndex >= maxRetries) {
                    break;
                }
                if (typeof onRetry === "function") {
                    onRetry({
                        retryIndex: retryIndex + 1,
                        maxRetries,
                    });
                }
                await this._delay(Math.min(1600, 450 * (retryIndex + 1)));
            }
        }
        const timeoutError = new Error("\u8d85\u65f6\u8bf7\u91cd\u8bd5");
        timeoutError.name = "AbortError";
        timeoutError.isTimeout = true;
        timeoutError.cause = lastTimeoutError;
        throw timeoutError;
    },

    async getBootstrapExitCheck() {
        const data = await this.get("/api/bootstrap/exit-check");
        return data.item || null;
    },

    async exitBootstrap(payload) {
        const data = await this.post("/api/bootstrap/exit", payload || {});
        return data.item || null;
    },

    async getUpdateStatus() {
        const data = await this.get("/api/update/status");
        return data.item || null;
    },

    async checkUpdateNow() {
        const data = await this.post("/api/update/check", {});
        return data.item || null;
    },

    async applyUpdate(payload) {
        const data = await this.post("/api/update/apply", payload || {});
        return data.item || null;
    },

    async getUpdateReleaseNotes(ref) {
        const data = await this.get("/api/update/release-notes", { ref: String(ref || "").trim() });
        return data.item || null;
    },

    async changeBootstrapPassword(payload) {
        const data = await this.post("/api/bootstrap/change-password", payload || {});
        return data.item || null;
    },

    async getBootstrapAutostart() {
        const data = await this.get("/api/bootstrap/autostart");
        return data.item || null;
    },

    async setBootstrapAutostart(enabled) {
        const data = await this.post("/api/bootstrap/autostart", { enabled: !!enabled });
        return data.item || null;
    },

    async lockBootstrap() {
        const data = await this.post("/api/bootstrap/lock", {});
        return data.item || null;
    },

    async exportConfigBundle({ password = "", useProjectPassword = true, includeConfig = true, includeMemory = false, includePersona = false, includeStickers = false, includeResources = false, includeOutput = false, includeSessions = false, resourceSelection = null, sessionSelection = null, sessionWorkspaces = null } = {}) {
        const body = {
            password,
            use_project_password: !!useProjectPassword,
            include_config: !!includeConfig,
            include_memory: !!includeMemory,
            include_persona: !!includePersona,
            include_stickers: !!includeStickers,
            include_resources: !!includeResources,
            include_output: !!includeOutput,
            include_sessions: !!includeSessions,
        };
        if (resourceSelection && typeof resourceSelection === "object") {
            body.resource_selection = {
                skills: Array.isArray(resourceSelection.skills) ? resourceSelection.skills : [],
                tools: Array.isArray(resourceSelection.tools) ? resourceSelection.tools : [],
            };
        }
        if (Array.isArray(sessionSelection)) {
            body.session_selection = sessionSelection.map((item) => String(item || "")).filter(Boolean);
        }
        if (Array.isArray(sessionWorkspaces)) {
            body.session_workspaces = sessionWorkspaces.map((item) => String(item || "")).filter(Boolean);
        }
        const data = await this._request("POST", "/api/bootstrap/config-bundle/export", {
            body,
            // 贴纸面会把几百 MB 图片打进包里，耗时由磁盘与素材量决定；客户端掐表
            // 只会在服务端已经写出包之后再报一次假失败。进度由页面自己的 toast 承担。
            timeoutMs: 0,
        });
        return data.item || null;
    },

    getConfigBundleDownloadUrl(filename) {
        return this._buildUrl("/api/bootstrap/config-bundle/download", { filename }).toString();
    },

    async getConfigBundleProgress() {
        const data = await this._request("GET", "/api/bootstrap/config-bundle/progress", { timeoutMs: 4000 });
        return data.item || null;
    },

    async getRecentConfigBundles() {
        const data = await this._request("GET", "/api/bootstrap/config-bundle/recent", { timeoutMs: 10000 });
        return Array.isArray(data.items) ? data.items : [];
    },

    async deleteConfigBundle(filename) {
        const data = await this.post("/api/bootstrap/config-bundle/delete", { filename: String(filename || "") });
        return data.item || null;
    },

    // 预览只解密不落盘；大包解密同样可能几十秒，客户端不掐表。
    async previewConfigBundle(file, password) {
        const formData = new FormData();
        formData.append("file", file);
        formData.append("password", String(password || ""));
        const data = await this._request("POST", "/api/bootstrap/config-bundle/preview", {
            body: formData,
            timeoutMs: 0,
        });
        return data.item || null;
    },

    async getConfigBundleSessions() {
        const data = await this._request("GET", "/api/bootstrap/config-bundle/sessions", { timeoutMs: 20000 });
        return Array.isArray(data.items) ? data.items : [];
    },

    async cancelConfigBundle() {
        const data = await this.post("/api/bootstrap/config-bundle/cancel", {});
        return data.item || null;
    },

    async importConfigBundle(
        file,
        password,
        { confirmRunningWork = false, currentPassword = "", includeConfig = true, includeMemory = false, includePersona = false, includeStickers = false, includeResources = false, includeOutput = false, includeSessions = false, resourceSelection = null } = {},
    ) {
        const formData = new FormData();
        formData.append("file", file);
        formData.append("password", password);
        formData.append("confirm_running_work", confirmRunningWork ? "true" : "false");
        formData.append("current_password", currentPassword || "");
        formData.append("include_config", includeConfig ? "true" : "false");
        formData.append("include_memory", includeMemory ? "true" : "false");
        formData.append("include_persona", includePersona ? "true" : "false");
        formData.append("include_stickers", includeStickers ? "true" : "false");
        formData.append("include_resources", includeResources ? "true" : "false");
        formData.append("include_output", includeOutput ? "true" : "false");
        formData.append("include_sessions", includeSessions ? "true" : "false");
        if (resourceSelection && typeof resourceSelection === "object") {
            formData.append("resource_selection", JSON.stringify({
                skills: Array.isArray(resourceSelection.skills) ? resourceSelection.skills : [],
                tools: Array.isArray(resourceSelection.tools) ? resourceSelection.tools : [],
            }));
        }
        const data = await this._request("POST", "/api/bootstrap/config-bundle/import", {
            body: formData,
            // 上传与逐面替换的时长跟着包体走：大包的读、解压和落盘都可能超过几分钟。
            timeoutMs: 0,
        });
        return data.item || null;
    },

    async changeBootstrapDataRoot(dataDir) {
        const data = await this.post("/api/bootstrap/data-root", { data_dir: String(dataDir || "") });
        return data.item || null;
    },

    async openBootstrapDataDir() {
        const data = await this.post("/api/bootstrap/open-data-dir", {});
        return data.item || null;
    },

    async restartBootstrap() {
        const data = await this._request("POST", "/api/bootstrap/restart", { timeoutMs: 15000 });
        return data.item || null;
    },

    getCeoWsUrl(sessionId = this.getActiveSessionId()) {
        const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
        const host = API_BASE_URL ? new URL(API_BASE_URL).host : window.location.host;
        const normalized = String(sessionId || "").trim();
        return normalized
            ? `${protocol}//${host}/api/ws/ceo?session_id=${encodeURIComponent(normalized)}`
            : `${protocol}//${host}/api/ws/ceo`;
    },

    getTaskWsUrl(taskId, sessionId = this.getActiveSessionId()) {
        const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
        const host = API_BASE_URL ? new URL(API_BASE_URL).host : window.location.host;
        return `${protocol}//${host}/api/ws/tasks/${encodeURIComponent(taskId)}?session_id=${encodeURIComponent(sessionId)}`;
    },

    getTasksWsUrl(sessionId = "all") {
        const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
        const host = API_BASE_URL ? new URL(API_BASE_URL).host : window.location.host;
        return `${protocol}//${host}/api/ws/tasks?session_id=${encodeURIComponent(sessionId)}`;
    }
    };
})();
