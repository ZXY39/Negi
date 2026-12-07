const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 任务大厅搜索契约：
// 1) 搜索态按服务端匹配 id 集合过滤卡片，跨长期/一次性两组平铺（折叠的长期组
//    不能把匹配项藏起来），分页只按匹配数计；
// 2) 空结果 / 请求失败各自给出空态文案；清空查询恢复原列表与长期分组折叠条；
// 3) 结果回包晚于输入改写时丢弃，匹配到本地列表不认识的任务时补拉列表。

const TASKS_CODE = readFrontendSources(["tasks"]).join("\n");

function makeElement() {
    return {
        className: "",
        style: {},
        dataset: {},
        textContent: "",
        hidden: false,
        value: "",
        classList: {
            _set: new Set(),
            toggle(name, on) { if (on) this._set.add(name); else this._set.delete(name); },
            contains(name) { return this._set.has(name); },
        },
        children: [],
        attrs: {},
        _html: "",
        get innerHTML() { return this._html; },
        set innerHTML(value) { this._html = String(value); this.children = []; },
        replaceChildren(...nodes) { this._html = ""; this.children = []; for (const node of nodes) this.appendChild(node); },
        appendChild(child) { this.children.push(child); return child; },
        addEventListener() {},
        setAttribute(name, value) { this.attrs[String(name)] = String(value); },
        getAttribute(name) { return this.attrs[String(name)]; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        closest() { return null; },
    };
}

function makeContext(tasks, { searchTasks } = {}) {
    const timers = [];
    const context = {
        console,
        Promise,
        Number,
        Math,
        String,
        JSON,
        Date,
        Set,
        Array,
        S: {
            taskPageSize: 20,
            taskPage: 1,
            tasks,
            tasksById: Object.fromEntries(tasks.map((task) => [task.task_id, task])),
            orderedTaskIds: [],
            tasksWorkerState: "online",
            tasksWorkerLastSeenAt: "t1",
            taskBusy: false,
            multiSelectMode: false,
            selectedTaskIds: new Set(),
            taskGridSignature: "",
            taskHallStats: {},
            taskMetricSnapshot: {},
            taskMetricAnimationTaskIds: new Set(),
            pendingTaskCardPatchIds: new Set(),
            taskCardPatchQueuedAt: {},
            visibleTaskIds: [],
            taskLongTermExpanded: false,
            taskSortMode: "time",
            taskSearchQuery: "",
            taskSearchMatchedIds: null,
            taskSearchTruncated: false,
            taskSearchError: "",
            taskSearchTimer: null,
            taskSearchSeq: 0,
        },
        U: {
            taskGrid: makeElement(),
            taskSearchInput: makeElement(),
            // taskListViewVisible 读这个容器的 active 位；缺了它 apply 会静默跳过渲染。
            viewTasks: makeElement(),
        },
        paginateResources: (items, page, pageSize) => {
            const size = Number(pageSize) || 20;
            const total = items.length;
            const totalPages = Math.max(1, Math.ceil(total / size));
            const currentPage = Math.min(Math.max(1, Number(page) || 1), totalPages);
            const start = (currentPage - 1) * size;
            return {
                total,
                pageSize: size,
                totalPages,
                currentPage,
                startIndex: total ? start + 1 : 0,
                endIndex: Math.min(currentPage * size, total),
                items: items.slice(start, start + size),
            };
        },
        orderedTasks: (items) => [...(items || [])],
        syncTaskPagination: (meta) => { context.lastMeta = meta; },
        renderTaskPerformanceBar: () => {},
        updateTaskToolbar: () => {},
        icons: () => {},
        taskWorkerNoticeText: () => "",
        taskWorkerStatusMetrics: () => null,
        taskWorkerControlsAvailable: () => true,
        normalizeTaskWorkerState: (state) => String(state || "").toLowerCase(),
        taskSessionEmptyText: () => "No tasks yet.",
        esc: (value) => String(value ?? ""),
        taskStatusKey: (task) => String(task?.status || "running"),
        taskStatusLabel: () => "运行",
        taskCreatedAtText: () => "2026-01-01",
        taskTokenDisplayUsage: () => ({ tracked: false }),
        taskCardActions: () => [],
        taskPauseHintMarkup: () => "",
        taskPauseHintState: () => null,
        formatTokenCount: (value) => String(value),
        taskMetricValueMarkup: (text) => String(text),
        taskListViewVisible: () => true,
        taskSessionQueryValue: () => "all",
        isAbortLike: (error) => String(error?.name || "") === "AbortError",
        loadTasks: () => { context.loadTasksCalls += 1; },
        ApiClient: {
            friendlyErrorMessage: (error, fallback) => String(error?.message || fallback || ""),
            searchTasks: searchTasks || (async () => ({ task_ids: [], truncated: false })),
        },
        document: { visibilityState: "visible", createElement: () => makeElement() },
        setTimeout: (fn, delay) => { timers.push({ fn, delay }); return timers.length; },
        clearTimeout: () => {},
        __timers: timers,
        loadTasksCalls: 0,
    };
    context.window = context;
    context.U.viewTasks.classList.toggle("active", true);
    vm.createContext(context);
    const renderStart = TASKS_CODE.indexOf("function renderTasks");
    const renderEnd = TASKS_CODE.indexOf("function renderTaskTokenStats");
    const helperStart = TASKS_CODE.indexOf("function formatTaskBytes");
    const helperEnd = TASKS_CODE.indexOf("async function loadTasks");
    const searchStart = TASKS_CODE.indexOf("const TASK_HALL_SEARCH_DEBOUNCE_MS");
    assert.ok(renderStart > 0 && renderEnd > renderStart, "renderTasks slice not found");
    assert.ok(helperStart > 0 && helperEnd > helperStart, "hall helper slice not found");
    assert.ok(searchStart > helperEnd, "search runner slice not found");
    vm.runInContext(TASKS_CODE.slice(renderStart, renderEnd), context);
    vm.runInContext(TASKS_CODE.slice(helperStart, helperEnd), context);
    vm.runInContext(TASKS_CODE.slice(searchStart), context);
    return context;
}

function walk(element, predicate, out = []) {
    (element.children || []).forEach((child) => {
        if (predicate(child)) out.push(child);
        walk(child, predicate, out);
    });
    return out;
}

function cardIds(context) {
    return walk(context.U.taskGrid, (child) => String(child.dataset?.taskId || ""))
        .map((child) => child.dataset.taskId);
}

function textOf(context, className) {
    const node = walk(context.U.taskGrid, (child) => String(child.className || "").includes(className))[0];
    return node ? String(node.textContent || "") : "";
}

const tasks = [
    { task_id: "off1", title: "一次性 命中", status: "success" },
    { task_id: "lt1", title: "长期 命中", status: "in_progress", continuous: true },
    { task_id: "off2", title: "一次性 未命中", status: "in_progress" },
    { task_id: "lt2", title: "长期 未命中", status: "in_progress", continuous: true },
];

test("搜索态只渲染匹配卡片，长期组匹配项平铺出现且折叠条让位", () => {
    const context = makeContext(tasks);
    context.applyTaskHallSearchResult("命中", ["off1", "lt1"], false, "");
    assert.deepEqual(cardIds(context), ["off1", "lt1"]);
    assert.equal(
        walk(context.U.taskGrid, (child) => child.dataset?.taskLongTermToggle).length,
        0,
        "搜索态不渲染长期任务折叠条",
    );
    assert.equal(context.lastMeta.total, 2, "分页总数只算匹配项");
});

test("无匹配与请求失败分别给出空态文案", () => {
    const context = makeContext(tasks);
    context.applyTaskHallSearchResult("查无此项", [], false, "");
    assert.equal(textOf(context, "empty-state"), "未找到匹配任务");

    context.applyTaskHallSearchResult("坏请求", [], false, "服务器不可用");
    assert.equal(textOf(context, "empty-state"), "搜索失败：服务器不可用");
});

test("清空查询恢复原列表与长期分组折叠条", () => {
    const context = makeContext(tasks);
    context.applyTaskHallSearchResult("命中", ["off1", "lt1"], false, "");
    context.applyTaskHallSearchResult("", [], false, "");
    assert.deepEqual(cardIds(context), ["off1", "off2"], "清空后回到默认折叠的一次性任务");
    assert.equal(
        walk(context.U.taskGrid, (child) => child.dataset?.taskLongTermToggle).length,
        1,
        "清空后长期分组折叠条回来",
    );
});

test("搜索结果是候选全集：runTaskHallSearch 应用 id 集合与截断位", async () => {
    const calls = [];
    const context = makeContext(tasks, {
        searchTasks: async (query, options) => {
            calls.push({ query, options });
            return { task_ids: ["off1", "lt1"], truncated: true };
        },
    });
    context.U.taskSearchInput.value = "  命中  ";
    context.S.taskPage = 2;
    await context.runTaskHallSearch("命中");
    assert.equal(calls.length, 1);
    assert.equal(calls[0].query, "命中");
    assert.equal(calls[0].options.sessionId, "all");
    assert.equal(context.S.taskSearchQuery, "命中");
    assert.deepEqual([...context.S.taskSearchMatchedIds].sort(), ["lt1", "off1"]);
    assert.equal(context.S.taskSearchTruncated, true);
    assert.equal(context.S.taskPage, 1, "新查询回到第一页");
    assert.deepEqual(cardIds(context), ["off1", "lt1"]);
});

test("输入已被改写时丢弃旧查询的回包", async () => {
    const context = makeContext(tasks, {
        searchTasks: async () => ({ task_ids: ["off1"], truncated: false }),
    });
    context.U.taskSearchInput.value = "另一个词";
    await context.runTaskHallSearch("命中");
    assert.equal(context.S.taskSearchQuery, "");
    assert.deepEqual(cardIds(context).length, 0, "旧结果不得落到界面上");
});

test("请求失败落到搜索失败空态", async () => {
    const context = makeContext(tasks, {
        searchTasks: async () => { throw new Error("网络断了"); },
    });
    context.U.taskSearchInput.value = "命中";
    await context.runTaskHallSearch("命中");
    assert.equal(context.S.taskSearchQuery, "命中");
    assert.equal(textOf(context, "empty-state"), "搜索失败：网络断了");
});

test("匹配到本地列表没有的任务时补拉一次列表", async () => {
    const context = makeContext(tasks, {
        searchTasks: async () => ({ task_ids: ["off1", "task:new"], truncated: false }),
    });
    context.U.taskSearchInput.value = "命中";
    await context.runTaskHallSearch("命中");
    assert.equal(context.loadTasksCalls, 1);
});

test("输入防抖：连续输入只保留最后一拍并去掉首尾空白", () => {
    const calls = [];
    const context = makeContext(tasks, {
        searchTasks: async (query) => { calls.push(query); return { task_ids: [], truncated: false }; },
    });
    context.scheduleTaskHallSearch("  命中 ");
    assert.equal(context.__timers.length, 1);
    assert.equal(context.__timers[0].delay, 250);
    assert.equal(calls.length, 0, "防抖窗口内不发请求");
    context.__timers[0].fn();
    return Promise.resolve().then(() => {
        assert.deepEqual(calls, ["命中"]);
    });
});

test("清空输入立即撤销过滤，不等防抖", () => {
    const context = makeContext(tasks);
    context.S.taskSearchQuery = "命中";
    context.S.taskSearchMatchedIds = new Set(["off1"]);
    context.renderTasks();
    context.scheduleTaskHallSearch("");
    assert.equal(context.S.taskSearchQuery, "");
    assert.equal(context.S.taskSearchMatchedIds, null);
    assert.deepEqual(cardIds(context), ["off1", "off2"]);
});