"use strict";

// 域模块：只声明端点、请求体与响应归一；实际发请求统一走 ApiCore。
(function () {
    const domains = (window.ApiDomains = window.ApiDomains || {});
    // 作用域 = ""（本地）/ 群作用域键。请求键带上它，切域不会命中上一域的在途请求缓存。
    const scopeParams = (scope) => {
        const value = String(scope || "").trim();
        return value ? { scope: value } : {};
    };
    const scopeKey = (scope) => String(scope || "").trim() || "local";
    // 域键（global / session:<key> / group:<scope> / dm:<scope> / task:<id>）与作用域键
    // 是两套写法：服务端两条都认，前端按域走 `domain` 参数。
    const domainParams = (domain) => {
        const value = String(domain || "").trim();
        return value ? { domain: value } : {};
    };
    const domainKey = (domain) => String(domain || "").trim() || "global";
    domains.memory = {
    async getMemoryDomains() {
        const data = await this._request("GET", "/api/memory/domains", {
            requestKey: "memory:domains",
        });
        return { items: data.items || [] };
    },

    async getMemoryScopes() {
        const data = await this._request("GET", "/api/memory/scopes", {
            requestKey: "memory:scopes",
        });
        return { items: data.items || [] };
    },

    async getMemoryLocalSyncSessions(sessionKey = "") {
        const data = await this._request("GET", "/api/memory/local-sync/sessions", {
            params: { session_key: sessionKey },
            requestKey: `memory:local-sync:${sessionKey}`,
        });
        return { items: data.items || [] };
    },

    async updateMemoryLocalSyncSessions(items, password) {
        return this._request("PUT", "/api/memory/local-sync/sessions", {
            body: { items: Array.isArray(items) ? items : [], unlock_password: password },
            timeoutMs: 30000,
        });
    },

    async getMemoryQueue({ limit = 20, offset = 0, scope = "", domain = "" } = {}) {
        const data = await this._request("GET", "/api/memory/queue", {
            params: { limit, offset, ...scopeParams(scope), ...domainParams(domain) },
            requestKey: `memory:queue:${domainKey(domain)}:${scopeKey(scope)}:${offset}:${limit}`,
        });
        return {
            items: data.items || [],
            total: data.total || 0,
            hasMore: Boolean(data.has_more ?? data.hasMore),
        };
    },

    async getMemoryProcessed({ limit = 20, offset = 0, scope = "", domain = "" } = {}) {
        const data = await this._request("GET", "/api/memory/processed", {
            params: { limit, offset, ...scopeParams(scope), ...domainParams(domain) },
            requestKey: `memory:processed:${domainKey(domain)}:${scopeKey(scope)}:${offset}:${limit}`,
        });
        return {
            items: data.items || [],
            total: data.total || 0,
            hasMore: Boolean(data.has_more ?? data.hasMore),
        };
    },

    async listRetiredMemories({ q = "", limit = 20, offset = 0, scope = "", domain = "" } = {}) {
        const data = await this._request("GET", "/api/memory/retired", {
            params: { q, limit, offset, ...scopeParams(scope), ...domainParams(domain) },
            requestKey: `memory:retired:${domainKey(domain)}:${scopeKey(scope)}:${offset}:${limit}:${q}`,
        });
        return {
            items: data.items || [],
            total: data.total || 0,
            limit: data.limit || limit,
            offset: data.offset || offset,
            hasMore: Boolean(data.has_more ?? data.hasMore),
        };
    },

    async getMemoryNote(ref, scope = "", domain = "") {
        const data = await this._request("GET", `/api/memory/notes/${encodeURIComponent(ref)}`, {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            requestKey: `memory:note:${domainKey(domain)}:${scopeKey(scope)}:${String(ref || "").trim()}`,
        });
        return data.item || null;
    },

    // 轨迹里的 note 引用是模型拿到的句柄：批量换回实名再显示。
    // 带 session_key 时按该会话的记忆域解析（隔离域先、本地兜后）。
    async resolveMemoryNoteNames(refs = [], { sessionKey = "", scope = "" } = {}) {
        const normalized = (Array.isArray(refs) ? refs : [])
            .map((item) => String(item || "").trim())
            .filter(Boolean);
        if (!normalized.length) return {};
        const data = await this._request("GET", "/api/memory/note-names", {
            params: {
                refs: normalized.join(","),
                ...(String(sessionKey || "").trim() ? { session_key: String(sessionKey).trim() } : {}),
                ...scopeParams(scope),
            },
        });
        return data.names && typeof data.names === "object" ? data.names : {};
    },

    async getCurrentMemories(scope = "", domain = "") {
        const data = await this._request("GET", "/api/memory/current", {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            requestKey: `memory:current:${domainKey(domain)}:${scopeKey(scope)}`,
        });
        return {
            items: data.items || [],
            total: data.total || 0,
            mutationsEnabled: Boolean(data.mutations_enabled ?? data.mutationsEnabled),
        };
    },

    async updateCurrentMemory(memoryId, { memoryBody, minimalMemory = null, reason = "manual-ui", scope = "", domain = "" } = {}) {
        return this._request("POST", "/api/memory/current/update", {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: {
                memory_id: memoryId,
                memory_body: memoryBody,
                minimal_memory: minimalMemory,
                reason,
            },
        });
    },

    async deleteCurrentMemories(memoryIds, reason = "manual-ui", scope = "", domain = "") {
        return this._request("POST", "/api/memory/current/delete", {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: {
                memory_ids: Array.isArray(memoryIds) ? memoryIds : [memoryIds],
                reason,
            },
        });
    },

    async uncompressCurrentMemory(memoryId, reason = "manual-ui", scope = "", domain = "") {
        return this._request("POST", "/api/memory/current/uncompress", {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: { memory_id: memoryId, reason },
        });
    },

    async updateMemoryNote(ref, body, reason = "manual-ui", scope = "", domain = "") {
        return this._request("POST", `/api/memory/notes/${encodeURIComponent(ref)}/update`, {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: { body, reason },
        });
    },

    async getMemoryFailed({ limit = 20, offset = 0, scope = "", domain = "" } = {}) {
        const data = await this._request("GET", "/api/memory/failed", {
            params: { limit, offset, ...scopeParams(scope), ...domainParams(domain) },
            requestKey: `memory:failed:${domainKey(domain)}:${scopeKey(scope)}:${offset}:${limit}`,
        });
        return {
            items: data.items || [],
            total: data.total || 0,
            hasMore: Boolean(data.has_more ?? data.hasMore),
            mutationsEnabled: Boolean(data.mutations_enabled ?? data.mutationsEnabled),
        };
    },

    // 记忆正文的按需一屏：三面（failed / processed / queue）同一路径形状，服务端共用一个分页实现。
    // 列表口只投首屏，整份载荷不进浏览器。
    async getMemoryPayload({ kind = "", key = "", requestId = "", startChar = 1, scope = "", domain = "" } = {}) {
        return this.get(`/api/memory/${encodeURIComponent(kind)}/${encodeURIComponent(key)}/payload`, {
            request_id: requestId,
            start_char: startChar,
            ...scopeParams(scope),
            ...domainParams(domain),
        });
    },

    // 重试 / 放弃会把整本 ops.jsonl 台账读一遍再全量重写（当前 13.5 MB），
    // 默认 10s 会在服务端其实已经改完时先放弃，界面报「失败」而记录已经没了。
    async retryMemoryFailed(failedId, reason = "manual", scope = "", domain = "") {
        return this._request("POST", `/api/memory/failed/${encodeURIComponent(failedId)}/retry`, {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: { reason },
            timeoutMs: 30000,
        });
    },

    async discardMemoryFailed(failedId, reason = "manual", scope = "", domain = "") {
        return this._request("POST", `/api/memory/failed/${encodeURIComponent(failedId)}/discard`, {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: { reason },
            timeoutMs: 30000,
        });
    },

    // 手动触发一次全量整理：服务端入队一条 dream，由记忆 worker 消费（可能耗时数分钟）。
    async triggerMemoryDream(scope = "", domain = "") {
        return this._request("POST", "/api/memory/dream", {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: {},
            timeoutMs: 30000,
        });
    },

    // 取消一条尚未处理的队列请求：立即出队、不再处理，写废弃终态记录。
    async cancelMemoryQueue(requestId, reason = "manual-ui", scope = "", domain = "") {
        return this._request("POST", `/api/memory/queue/${encodeURIComponent(requestId)}/cancel`, {
            params: { ...scopeParams(scope), ...domainParams(domain) },
            body: { reason },
            timeoutMs: 30000,
        });
    }
    };
})();
