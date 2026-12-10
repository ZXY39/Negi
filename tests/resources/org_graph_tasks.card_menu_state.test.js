const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

// 任务卡三点菜单与会话菜单同构：开态只存在 DOM 里，renderTasks() 的整网格重建
// （签名变化）、卡片被删除/搜索/分页移出集合、切视图都会把它关掉或让它在切回来
// 时自己弹开。这里钉住：开态进 S、渲染按 S 投影、离开渲染集合时剪枝、
// 离开任务视图时清理。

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
            add(name) { this._set.add(name); },
            remove(name) { this._set.delete(name); },
            contains(name) { return this._set.has(name); },
        },
        children: [],
        attrs: {},
        _html: "",
        get innerHTML() { return this._html; },
        set innerHTML(value) { this._html = String(value); this.children = []; },
        replaceChildren(...nodes) { this._html = ""; this.children = []; for (const node of nodes) this.appendChild(node); },
        appendChild(child) { this.children.push(child); return child; },
        append(...nodes) { for (const node of nodes) this.appendChild(node); },
        addEventListener() {},
        setAttribute(name, value) { this.attrs[String(name)] = String(value); },
        getAttribute(name) { return this.attrs[String(name)]; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        closest() { return null; },
    };
}

function makeContext(tasks) {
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
            taskCardMenuOpenId: "",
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
        taskCardActions: () => [{ action: "stop", label: "停止", tone: "danger" }],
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
            searchTasks: async () => ({ task_ids: [], truncated: false }),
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
    const menuStart = TASKS_CODE.indexOf("function setTaskMenuVisibility");
    const menuEnd = TASKS_CODE.indexOf("function formatTaskBytes");
    const helperStart = TASKS_CODE.indexOf("function formatTaskBytes");
    const helperEnd = TASKS_CODE.indexOf("async function loadTasks");
    assert.ok(renderStart > 0 && renderEnd > renderStart, "renderTasks slice not found");
    assert.ok(menuStart > 0 && menuEnd > menuStart, "task card menu slice not found");
    assert.ok(helperStart > 0 && helperEnd > helperStart, "hall helper slice not found");
    vm.runInContext(TASKS_CODE.slice(renderStart, renderEnd), context);
    vm.runInContext(TASKS_CODE.slice(menuStart, menuEnd), context);
    vm.runInContext(TASKS_CODE.slice(helperStart, helperEnd), context);
    return context;
}

function walk(element, predicate, out = []) {
    (element.children || []).forEach((child) => {
        if (predicate(child)) out.push(child);
        walk(child, predicate, out);
    });
    return out;
}

function cardById(context, taskId) {
    return walk(context.U.taskGrid, (child) => String(child.dataset?.taskId || "") === taskId)[0] || null;
}

const tasks = [
    { task_id: "t1", title: "任务一", status: "in_progress" },
    { task_id: "t2", title: "任务二", status: "success" },
];

function renderFresh(context) {
    context.S.taskGridSignature = "";
    context.renderTasks();
}

test("渲染契约：开态命中时任务卡输出 is-open / aria-expanded / 去 hidden", () => {
    const context = makeContext(tasks);
    context.S.taskCardMenuOpenId = "t1";

    renderFresh(context);

    const openCard = cardById(context, "t1");
    const closedCard = cardById(context, "t2");
    assert.ok(openCard && closedCard, "任务卡没渲染出来");
    assert.match(openCard._html, /class="pc-card-menu-shell toolbar-dropdown is-open"/);
    assert.match(openCard._html, /aria-expanded="true"/);
    assert.doesNotMatch(openCard._html, /class="toolbar-menu pc-card-menu" role="menu" hidden/);

    assert.match(closedCard._html, /class="pc-card-menu-shell toolbar-dropdown"/);
    assert.match(closedCard._html, /aria-expanded="false"/);
    assert.match(closedCard._html, /class="toolbar-menu pc-card-menu" role="menu" hidden/);
});

test("卡片被移出渲染集合后开态被剪掉", () => {
    const context = makeContext(tasks);
    context.S.taskCardMenuOpenId = "gone";

    renderFresh(context);

    assert.equal(context.S.taskCardMenuOpenId, "", "已不在渲染集合里的任务不该保留开态");
});

test("多选 / 忙碌态不渲染卡片菜单，开态被剪掉", () => {
    const multi = makeContext(tasks);
    multi.S.taskCardMenuOpenId = "t1";
    multi.S.multiSelectMode = true;
    renderFresh(multi);
    assert.equal(multi.S.taskCardMenuOpenId, "", "多选模式应剪掉开态");

    const busy = makeContext(tasks);
    busy.S.taskCardMenuOpenId = "t1";
    busy.S.taskBusy = true;
    renderFresh(busy);
    assert.equal(busy.S.taskCardMenuOpenId, "", "忙碌态应剪掉开态");
});

test("closeTaskCardMenus 清数据态（DOM 已被整网格重建也清）", () => {
    const context = makeContext(tasks);
    context.S.taskCardMenuOpenId = "t1";

    context.closeTaskCardMenus();

    assert.equal(context.S.taskCardMenuOpenId, "");
});

test("setTaskCardMenuOpen 写数据态，关闭时清空", () => {
    const context = makeContext(tasks);

    context.setTaskCardMenuOpen("t1", true);
    assert.equal(context.S.taskCardMenuOpenId, "t1");

    context.setTaskCardMenuOpen("t1", false);
    assert.equal(context.S.taskCardMenuOpenId, "");
});

test("离开任务视图才关任务菜单，进入任务视图不动", () => {
    const context = makeContext(tasks);
    context.S.taskCardMenuOpenId = "t1";

    assert.equal(context.closeTaskMenusOnViewLeave("tasks"), false);
    assert.equal(context.S.taskCardMenuOpenId, "t1", "进入任务视图不该清开态");

    assert.equal(context.closeTaskMenusOnViewLeave("ceo"), true);
    assert.equal(context.S.taskCardMenuOpenId, "", "离开任务视图必须清开态");
});
