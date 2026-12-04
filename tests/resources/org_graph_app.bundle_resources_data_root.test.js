const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_CODE = readFrontendSources(["app"]).join("\n");

class StubElement {
    constructor() {
        this.clicks = [];
    }
}

class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.hidden = false;
        this.disabled = false;
        this.value = "";
        this.checked = false;
        this.files = [];
        this.textContent = "";
        this.innerHTML = "";
        this.className = "";
        this.dataset = {};
        this.attributes = {};
        this.style = { setProperty() {}, removeProperty() {} };
        this.classList = {
            add: () => {},
            remove: () => {},
            contains: () => false,
            toggle: () => false,
        };
    }
    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }
    getAttribute(name) {
        return this.attributes[name];
    }
    addEventListener() {}
    querySelector() {
        return null;
    }
    querySelectorAll() {
        return [];
    }
    focus() {
        this.focused = true;
    }
    click() {
        this.clicks.push(this.href || this.getAttribute("href"));
    }
    remove() {
        this.removed = true;
    }
}

function loadApp(apiClientOverrides = {}) {
    const calls = [];
    const toasts = [];
    const confirmCalls = [];
    const anchors = [];
    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        navigator: { clipboard: { writeText: async () => {} } },
        location: {
            protocol: "http:",
            host: "localhost",
            pathname: "/org_graph.html",
            reload() {
                calls.push(["reload"]);
            },
        },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: {
            getElementById: () => null,
            querySelector: () => null,
            querySelectorAll: () => [],
            addEventListener() {},
            createElement: (tag) => {
                const element = new StubHTMLElement();
                if (tag === "a") anchors.push(element);
                return element;
            },
            body: { appendChild() {} },
        },
        window: {},
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLElement,
        HTMLInputElement: StubHTMLElement,
        HTMLTextAreaElement: StubHTMLElement,
        HTMLSelectElement: StubHTMLElement,
        URLSearchParams,
        URL,
        AbortController,
        ApiClient: {
            getBootstrapStatus: async () => ({
                mode: "unlocked",
                runtime_ready: true,
                data_root: { data_root: "C:\\install", source: "default" },
                dir_picker: { available: false },
            }),
            getBootstrapExitCheck: async () => ({ has_running_work: false, summary_text: "" }),
            getSkills: async () => {
                calls.push(["skills"]);
                return [
                    { skill_id: "skill_a", display_name: "技能A" },
                    { skill_id: "builtin_skill", display_name: "内置技能" },
                ];
            },
            getTools: async () => {
                calls.push(["tools"]);
                return [{ tool_id: "tool_a", display_name: "工具A" }];
            },
            exportConfigBundle: async (options) => {
                calls.push(["export", options]);
                return { filename: "g3ku-config-bundle-20261204-010203.g3kucb", entry_count: 6 };
            },
            getConfigBundleDownloadUrl: (filename) => `http://localhost/download?filename=${filename}`,
            getConfigBundleProgress: async () => ({ active: false }),
            previewConfigBundle: async () => ({
                scopes: ["config"],
                entry_count: 6,
                resources: { skills: [], tools: [] },
                resource_selection: { skills: [], tools: [] },
            }),
            cancelConfigBundle: async () => {
                calls.push(["cancel"]);
                return { requested: true };
            },
            importConfigBundle: async (file, password, options) => {
                calls.push(["import", file.name, password, options]);
                return { entry_count: 6 };
            },
            pickBootstrapDataDir: async () => {
                calls.push(["pick-data-dir"]);
                return { path: "D:\\NegiData", cancelled: false };
            },
            changeBootstrapDataRoot: async (dataDir) => {
                calls.push(["data-root", dataDir]);
                return { data_root: dataDir, restart_required: true };
            },
            openBootstrapDataDir: async () => {
                calls.push(["open-data-dir"]);
                return { path: "C:\\install" };
            },
            restartBootstrap: async () => {
                calls.push(["restart"]);
                return { restarting: true };
            },
            ...apiClientOverrides,
        },
        fetch: async () => ({ ok: true, json: async () => ({}) }),
        lucide: { createIcons() {} },
        marked: { parse: (value) => String(value) },
        DOMPurify: { sanitize: (value) => String(value) },
        structuredClone: global.structuredClone,
        performance: { now: () => 0 },
        requestAnimationFrame: (callback) => {
            callback();
            return 1;
        },
        cancelAnimationFrame: () => {},
        WebSocket: function WebSocket() {},
        addEventListener() {},
        removeEventListener() {},
    };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `${APP_CODE}
        this.__testExports = {
            U,
            openConfigBundleDialog,
            closeConfigBundleDialog,
            isConfigBundleOpen,
            openProjectSettingsDialog,
            closeProjectSettingsDialog,
            submitConfigBundleExport,
            submitConfigBundleImport,
            openBundleResourcePicker,
            closeBundleResourcePicker,
            confirmBundleResourcePicker,
            setAllBundleResources,
            invertBundleResources,
            renderBundleResourcePicker,
            syncBundleResourceCount,
            isBundleResourcePickerOpen,
            confirmConfigBundleOutputExport,
            startConfigBundleProgress,
            stopConfigBundleProgress,
            requestBundleJobCancel,
            resumeBundleJobOnLoad,
            maybeReplayBundleResult,
            continueBundleImportFromPreview,
            closeBundleImportPreviewDialog,
            isBundleImportPreviewOpen,
            setAllBundleImportResources,
            invertBundleImportResources,
            syncProjectSettingsDataRoot,
            renderProjectSettingsDataRoot,
            changeProjectDataRoot,
            confirmDataRootChange,
            openProjectDataDir,
            restartProjectAndWatch,
            get bundleResourceSelection() { return bundleResourceSelection; },
        };`,
        context
    );
    vm.runInContext(
        `
        showToast = (payload) => { this.__toasts.push(payload); };
        openConfirm = (payload) => {
            this.__confirmCalls.push(payload);
            return { close() {} };
        };
        window.setTimeout = (callback) => {
            callback();
            return 1;
        };
    `,
        context
    );
    context.__toasts = toasts;
    context.__confirmCalls = confirmCalls;
    const app = { ...context.__testExports, calls, toasts, confirmCalls, anchors, __context: context };
    // 展开会把 getter 求值成快照；选择清单要活引用才能断言后续变化。
    Object.defineProperty(app, "bundleResourceSelection", {
        get() {
            return context.__testExports.bundleResourceSelection;
        },
    });
    mountElements(app);
    return app;
}

function mountElements(app) {
    const { U } = app;
    const make = () => new StubHTMLElement();
    U.projectSettings = make();
    U.projectSettingsBackdrop = make();
    U.projectSettingsBackdrop.hidden = true;
    U.projectSettingsDialog = make();
    U.projectSettingsDataRootPath = make();
    U.projectSettingsDataRootSource = make();
    U.projectSettingsDataRootChange = make();
    U.projectSettingsDataRootOpen = make();
    U.configBundleBackdrop = make();
    U.configBundleBackdrop.hidden = true;
    U.configBundleDialog = make();
    U.configBundleMenu = make();
    U.configBundleExportPanel = make();
    U.configBundleImportPanel = make();
    U.configBundleBack = make();
    U.configBundleImportRest = make();
    U.configBundleUseProjectPassword = make();
    U.configBundleUseProjectPassword.checked = true;
    U.configBundleExportConfig = make();
    U.configBundleExportConfig.checked = true;
    U.configBundleExportMemory = make();
    U.configBundleExportPersona = make();
    U.configBundleExportStickers = make();
    U.configBundleExportResources = make();
    U.configBundleExportOutput = make();
    U.configBundleExportResourcesCount = make();
    U.configBundleExportPassword = make();
    U.configBundleExportConfirm = make();
    U.configBundleExportPasswordField = make();
    U.configBundleExportConfirmField = make();
    U.configBundleExport = make();
    U.configBundleImportFile = make();
    U.configBundleImportName = make();
    U.configBundleImportConfig = make();
    U.configBundleImportConfig.checked = true;
    U.configBundleImportMemory = make();
    U.configBundleImportPersona = make();
    U.configBundleImportStickers = make();
    U.configBundleImportResources = make();
    U.configBundleImportOutput = make();
    U.configBundleImportPassword = make();
    U.configBundleImport = make();
    U.bundleResourcePickerBackdrop = make();
    U.bundleResourcePickerBackdrop.hidden = true;
    U.bundleResourcePickerDialog = make();
    U.bundleResourcePickerClose = make();
    U.bundleResourcePickerCancel = make();
    U.bundleResourcePickerConfirm = make();
    U.bundleResourcePickerAll = make();
    U.bundleResourcePickerInvert = make();
    U.bundleResourcePickerCount = make();
    U.bundleResourcePickerStatus = make();
    // 选择清单容器：querySelectorAll 要能交出渲染出来的复选框桩件。
    const listContainer = () => {
        const container = make();
        container.inputs = [];
        container.querySelectorAll = () => container.inputs;
        Object.defineProperty(container, "innerHTML", {
            get() {
                return this._innerHTML || "";
            },
            set(html) {
                this._innerHTML = html;
                // 渲染即重建复选框桩件：与真 DOM 的 innerHTML 语义对齐。
                this.inputs = [];
                const pattern = /data-bundle-(?:import-)?resource-kind="(skills|tools)"\s+value="([^"]*)"(\s+checked)?/g;
                let match = pattern.exec(html);
                while (match) {
                    const input = make();
                    input.dataset.bundleResourceKind = match[1];
                    input.dataset.bundleImportResourceKind = match[1];
                    input.value = match[2];
                    input.checked = Boolean(match[3]);
                    this.inputs.push(input);
                    match = pattern.exec(html);
                }
            },
        });
        return container;
    };
    U.bundleResourcePickerSkills = listContainer();
    U.bundleResourcePickerTools = listContainer();
    // 导入预览层：同样的清单容器桩件。
    U.bundleImportPreviewBackdrop = make();
    U.bundleImportPreviewBackdrop.hidden = true;
    U.bundleImportPreviewDialog = make();
    U.bundleImportPreviewClose = make();
    U.bundleImportPreviewCancel = make();
    U.bundleImportPreviewContinue = make();
    U.bundleImportPreviewAll = make();
    U.bundleImportPreviewInvert = make();
    U.bundleImportPreviewCount = make();
    U.bundleImportPreviewSummary = make();
    U.bundleImportPreviewResources = make();
    U.bundleImportPreviewSkills = listContainer();
    U.bundleImportPreviewTools = listContainer();
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const plain = (value) => JSON.parse(JSON.stringify(value));
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

test("勾选技能与工具弹出选择窗口，清单与资源页同源且含内置", async () => {
    const app = loadApp();
    app.U.configBundleExportResources.checked = true;

    await app.openBundleResourcePicker();

    assert.equal(app.isBundleResourcePickerOpen(), true);
    assert.ok(app.calls.some((call) => call[0] === "skills"));
    assert.ok(app.calls.some((call) => call[0] === "tools"));
    assert.match(app.U.bundleResourcePickerSkills.innerHTML, /skill_a/);
    assert.match(app.U.bundleResourcePickerSkills.innerHTML, /builtin_skill/);
    assert.match(app.U.bundleResourcePickerTools.innerHTML, /tool_a/);
    assert.equal(app.U.bundleResourcePickerCount.textContent, "已选 0 / 3 项");
});

test("一键全选与反选作用于技能与工具两组全部条目", async () => {
    const app = loadApp();
    await app.openBundleResourcePicker();

    app.setAllBundleResources(true);
    assert.deepEqual(plain(app.bundleResourceSelection), {
        skills: ["skill_a", "builtin_skill"],
        tools: ["tool_a"],
    });
    assert.equal(app.U.bundleResourcePickerCount.textContent, "已选 3 / 3 项");

    app.invertBundleResources();
    assert.deepEqual(plain(app.bundleResourceSelection), { skills: [], tools: [] });

    app.U.bundleResourcePickerSkills.inputs[0].checked = true;
    app.invertBundleResources();
    assert.deepEqual(plain(app.bundleResourceSelection), {
        skills: ["builtin_skill"],
        tools: ["tool_a"],
    });
});

test("确定至少勾一项才收窗，取消回退勾选", async () => {
    const app = loadApp();
    app.U.configBundleExportResources.checked = true;
    await app.openBundleResourcePicker();

    app.confirmBundleResourcePicker();
    assert.equal(app.isBundleResourcePickerOpen(), true);
    assert.equal(app.toasts.at(-1).title, "请至少勾选一项");

    app.setAllBundleResources(true);
    app.confirmBundleResourcePicker();
    assert.equal(app.isBundleResourcePickerOpen(), false);
    assert.equal(app.U.configBundleExportResources.checked, true);
    assert.equal(app.U.configBundleExportResourcesCount.textContent, "已选 3 项");

    app.U.configBundleExportResources.checked = true;
    await app.openBundleResourcePicker();
    app.closeBundleResourcePicker({ revert: true });
    assert.equal(app.U.configBundleExportResources.checked, false);
});

test("勾了技能与工具却没选条目时导出不提交", async () => {
    const app = loadApp();
    app.U.configBundleExportResources.checked = true;

    await app.submitConfigBundleExport();

    assert.deepEqual(app.calls.filter((call) => call[0] === "export"), []);
    assert.equal(app.toasts.at(-1).title, "请先选择要导出的技能与工具");
});

test("导出载荷带上勾选清单，产出面单独提示包体较大", async () => {
    const app = loadApp();
    app.U.configBundleExportResources.checked = true;
    await app.openBundleResourcePicker();
    app.setAllBundleResources(true);
    app.confirmBundleResourcePicker();
    app.U.configBundleExportOutput.checked = true;

    await app.submitConfigBundleExport();

    const sent = app.calls.find((call) => call[0] === "export");
    assert.equal(sent[1].includeResources, true);
    assert.equal(sent[1].includeOutput, true);
    assert.deepEqual(plain(sent[1].resourceSelection), {
        skills: ["skill_a", "builtin_skill"],
        tools: ["tool_a"],
    });
    const progress = app.toasts.find((toast) => toast.title === "正在导出配置包");
    assert.match(progress.text, /产出面较大/);
    assert.doesNotMatch(progress.text, /高压/);
    assert.equal(progress.cancel?.label, "取消");
});

test("勾上产出先确认导出成本，取消则回退勾选", () => {
    const app = loadApp();
    app.U.configBundleExportOutput.checked = true;

    app.confirmConfigBundleOutputExport();
    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.title, /大幅增加导出时间/);
    assert.match(confirm.text, /整个 output 文件夹/);
    assert.doesNotMatch(confirm.text, /高压/);
    assert.equal(confirm.confirmLabel, "包含产出");

    confirm.onClose();
    assert.equal(app.U.configBundleExportOutput.checked, false);
});

test("导入载荷带上资源与产出两面勾选", async () => {
    const app = loadApp();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";
    app.U.configBundleImportResources.checked = true;
    app.U.configBundleImportOutput.checked = true;

    await app.submitConfigBundleImport();
    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.text, /自动重启/);
    await confirm.onConfirm({ checked: false, value: "local-pass-1" });
    await flush();

    const sent = app.calls.find((call) => call[0] === "import");
    assert.equal(sent[3].includeResources, true);
    assert.equal(sent[3].includeOutput, true);
});

test("导入返回 restarting 时常驻 toast 守望重启，服务回来后刷新", async () => {
    const app = loadApp({
        importConfigBundle: async () => ({ entry_count: 6, restarting: true }),
    });
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";

    await app.submitConfigBundleImport();
    await app.confirmCalls.at(-1).onConfirm({ checked: false, value: "local-pass-1" });
    await flush();

    const toast = app.toasts.at(-1);
    assert.equal(toast.title, "配置包已导入");
    assert.equal(toast.persistent, true);
    assert.equal(toast.spin, true);
    assert.match(toast.text, /正在重启项目/);

    await wait(1700);
    assert.ok(app.calls.some((call) => call[0] === "reload"));
});

test("设置页显示数据目录与来源标签", async () => {
    const app = loadApp({
        getBootstrapStatus: async () => ({
            data_root: { data_root: "D:\\NegiData", source: "pointer" },
            dir_picker: { available: true },
        }),
    });

    await app.syncProjectSettingsDataRoot();

    assert.equal(app.U.projectSettingsDataRootPath.textContent, "D:\\NegiData");
    assert.equal(app.U.projectSettingsDataRootSource.textContent, "自定义");
});

test("更改数据目录走本机选择框，确认后换指针并自动重启", async () => {
    const app = loadApp({
        getBootstrapStatus: async () => ({
            data_root: { data_root: "C:\\install", source: "default" },
            dir_picker: { available: true },
        }),
    });
    await app.syncProjectSettingsDataRoot();

    await app.changeProjectDataRoot();

    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.text, /D:\\NegiData/);
    assert.match(confirm.text, /不会自动迁移/);
    assert.equal(confirm.confirmLabel, "更改并重启");

    await confirm.onConfirm({});
    await flush();
    assert.deepEqual(app.calls.find((call) => call[0] === "data-root"), ["data-root", "D:\\NegiData"]);
    assert.ok(app.calls.some((call) => call[0] === "restart"));
    assert.equal(app.U.projectSettingsDataRootSource.textContent, "待重启生效");
    assert.equal(app.toasts.at(-1).title, "数据目录已更改");
    app.__context.stopRestartWatch?.();
});

test("打开文件夹失败时报错，成功时不打扰", async () => {
    const ok = loadApp();
    await ok.openProjectDataDir();
    assert.ok(ok.calls.some((call) => call[0] === "open-data-dir"));
    assert.equal(ok.toasts.length, 0);

    const bad = loadApp({
        openBootstrapDataDir: async () => {
            throw new Error("打开文件夹失败：没有文件管理器");
        },
    });
    await bad.openProjectDataDir();
    assert.equal(bad.toasts.at(-1).title, "打开文件夹失败");
});
test("进度 toast 带取消键，二次确认后才发取消请求", async () => {
    const app = loadApp();
    try {
        app.startConfigBundleProgress("正在导出配置包", "配置", {
            onCancel: () => app.requestBundleJobCancel("导出配置包"),
        });

        const toast = app.toasts.at(-1);
        assert.equal(toast.cancel?.label, "取消");
        assert.match(toast.text, /已等 0 秒/);

        // 第一下只开二次确认，不发请求。
        toast.cancel.onClick();
        const confirm = app.confirmCalls.at(-1);
        assert.equal(confirm.title, "取消导出配置包？");
        assert.match(confirm.text, /写入阶段/);
        assert.deepEqual(app.calls.filter((call) => call[0] === "cancel"), []);

        await confirm.onConfirm({});
        assert.deepEqual(app.calls.filter((call) => call[0] === "cancel"), [["cancel"]]);

        await wait(1100);
        const cancelling = app.toasts.at(-1);
        assert.match(cancelling.text, /取消中/);
        assert.equal(cancelling.cancel, null);
    } finally {
        app.stopConfigBundleProgress();
    }
});

test("取消导入同样走二次确认与取消接口", async () => {
    const app = loadApp();
    try {
        app.startConfigBundleProgress("正在导入配置包", "配置", {
            onCancel: () => app.requestBundleJobCancel("导入配置包"),
        });

        app.toasts.at(-1).cancel.onClick();
        const confirm = app.confirmCalls.at(-1);
        assert.equal(confirm.title, "取消导入配置包？");
        await confirm.onConfirm({});
        assert.ok(app.calls.some((call) => call[0] === "cancel"));
    } finally {
        app.stopConfigBundleProgress();
    }
});

test("导出被取消时提示已取消而不是失败", async () => {
    const app = loadApp({
        exportConfigBundle: async () => {
            throw new Error("bundle_cancelled");
        },
    });

    await app.submitConfigBundleExport();

    assert.equal(app.toasts.at(-1).title, "已取消导出");
    assert.equal(app.U.configBundleExport.disabled, false);
});

test("导入被取消时提示已取消且不刷新页面", async () => {
    const app = loadApp({
        importConfigBundle: async () => {
            throw new Error("bundle_cancelled");
        },
    });
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";

    await app.submitConfigBundleImport();
    await app.confirmCalls.at(-1).onConfirm({ checked: false, value: "local-pass-1" });
    await flush();

    assert.equal(app.toasts.at(-1).title, "已取消导入");
    assert.deepEqual(app.calls.filter((call) => call[0] === "reload"), []);
    assert.ok(!app.toasts.some((toast) => toast.title === "配置包已导入"));
});

test("刷新后重挂导出进度，结束后补下载并给回执", async () => {
    const snapshots = [
        { active: true, op: "export", phase: "collect", done: 3, total: 0, started_at: Date.now() / 1000 },
        {
            active: false,
            last_result: {
                ok: true,
                op: "export",
                finished_at: 111,
                filename: "g3ku-config-bundle-20261204-010203.g3kucb",
                entry_count: 5,
                config_entry_count: 5,
                skipped_entry_count: 0,
            },
        },
    ];
    let index = 0;
    const app = loadApp({
        getConfigBundleProgress: async () => snapshots[Math.min(index++, snapshots.length - 1)],
    });
    try {
        await app.resumeBundleJobOnLoad();

        const running = app.toasts.at(-1);
        assert.equal(running.title, "正在导出配置包");
        assert.equal(running.persistent, true);
        assert.equal(running.cancel?.label, "取消");

        await wait(1700);
        const done = app.toasts.at(-1);
        assert.equal(done.title, "配置包已生成");
        assert.match(done.text, /共 5 个文件/);
        assert.equal(app.anchors.length, 1);
        assert.match(app.anchors[0].clicks.at(-1), /filename=g3ku-config-bundle-20261204-010203\.g3kucb/);

        // 同一条结果不重播（页内去重；跨刷新由本地存储标记兜底）。
        const countBefore = app.toasts.length;
        app.maybeReplayBundleResult(snapshots[1].last_result);
        assert.equal(app.toasts.length, countBefore);
    } finally {
        app.stopConfigBundleProgress();
    }
});

test("刷新后重挂导入进度，结束后进入重启守望", async () => {
    const snapshots = [
        { active: true, op: "import", phase: "apply", done: 1, total: 2, started_at: Date.now() / 1000 },
        { active: false, last_result: { ok: true, op: "import", finished_at: 222, entry_count: 3, restarting: true } },
    ];
    let index = 0;
    const app = loadApp({
        getConfigBundleProgress: async () => snapshots[Math.min(index++, snapshots.length - 1)],
    });
    try {
        await app.resumeBundleJobOnLoad();
        assert.equal(app.toasts.at(-1).title, "正在导入配置包");

        await wait(3400);
        assert.equal(app.toasts.at(-1).title, "配置包已导入");
        assert.ok(app.calls.some((call) => call[0] === "reload"));
    } finally {
        app.stopConfigBundleProgress();
        app.__context.stopRestartWatch?.();
    }
});

test("刷新时任务已取消：账本结果直接给出已取消", async () => {
    const app = loadApp({
        getConfigBundleProgress: async () => ({
            active: false,
            last_result: { ok: false, op: "export", code: "bundle_cancelled", finished_at: 333 },
        }),
    });
    await app.resumeBundleJobOnLoad();
    assert.equal(app.toasts.at(-1).title, "已取消导出");
    assert.equal(app.toasts.at(-1).kind, "info");
});

test("资源包导入先预览勾选，再进入口令确认", async () => {
    const previews = [];
    const app = loadApp({
        previewConfigBundle: async (file, password) => {
            previews.push([file.name, password]);
            return {
                scopes: ["resources"],
                entry_count: 6,
                resource_entry_count: 6,
                resources: {
                    skills: [{ id: "s1", files: 2 }, { id: "s2", files: 1 }],
                    tools: [{ id: "t1", files: 3 }],
                },
                resource_selection: { skills: ["s1", "s2"], tools: ["t1"] },
            };
        },
    });
    app.openProjectSettingsDialog();
    app.openConfigBundleDialog();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "qaz";
    app.U.configBundleImportConfig.checked = false;
    app.U.configBundleImportResources.checked = true;

    await app.submitConfigBundleImport();

    assert.deepEqual(previews, [["bundle.g3kucb", "qaz"]]);
    assert.equal(app.isBundleImportPreviewOpen(), true);
    assert.equal(app.isConfigBundleOpen(), true);
    assert.equal(app.U.projectSettingsBackdrop.hidden, false);
    assert.match(app.U.bundleImportPreviewSummary.textContent, /同名技能\/工具会自动跳过/);
    assert.match(app.U.bundleImportPreviewSkills.innerHTML, /s1/);
    assert.match(app.U.bundleImportPreviewTools.innerHTML, /t1/);
    assert.equal(app.U.bundleImportPreviewCount.textContent, "已选 3 / 3 项");

    app.U.bundleImportPreviewSkills.inputs[1].checked = false;
    app.continueBundleImportFromPreview();
    await flush();

    const confirm = app.confirmCalls.at(-1);
    assert.equal(confirm.title, "确认导入配置包？");
    assert.equal(confirm.inlineErrors, true);
    assert.equal(app.isBundleImportPreviewOpen(), false);

    await confirm.onConfirm({ checked: false, value: "local-pass" });
    await flush();
    const sent = app.calls.find((call) => call[0] === "import");
    assert.deepEqual(plain(sent[3].resourceSelection), { skills: ["s1"], tools: ["t1"] });
    assert.equal(sent[3].includeResources, true);
    assert.equal(sent[3].includeConfig, false);
});

test("预览取消不进入导入，文件与口令原样保留", async () => {
    const app = loadApp({
        previewConfigBundle: async () => ({
            scopes: ["resources"],
            entry_count: 2,
            resources: { skills: [{ id: "s1", files: 2 }], tools: [] },
            resource_selection: { skills: ["s1"], tools: [] },
        }),
    });
    app.openProjectSettingsDialog();
    app.openConfigBundleDialog();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "qaz";
    app.U.configBundleImportConfig.checked = false;
    app.U.configBundleImportResources.checked = true;

    await app.submitConfigBundleImport();
    assert.equal(app.isBundleImportPreviewOpen(), true);

    app.closeBundleImportPreviewDialog();

    assert.equal(app.isBundleImportPreviewOpen(), false);
    assert.deepEqual(app.confirmCalls, []);
    assert.equal(app.isConfigBundleOpen(), true);
    assert.equal(app.U.configBundleImportFile.files.length, 1);
    assert.equal(app.U.configBundleImportPassword.value, "qaz");
});

test("同名技能/工具被跳过时回执里报数", async () => {
    const app = loadApp({
        importConfigBundle: async () => ({
            entry_count: 2,
            resource_entry_count: 2,
            resource_imported: ["tools/t1"],
            resource_skipped_existing: ["skills/s1"],
            password_kept: true,
        }),
    });
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "qaz";
    app.U.configBundleImportConfig.checked = false;
    app.U.configBundleImportResources.checked = true;

    await app.submitConfigBundleImport();
    await app.confirmCalls.at(-1).onConfirm({ checked: false, value: "local-pass" });
    await flush();

    assert.equal(app.toasts.at(-1).title, "配置包已导入");
    assert.match(app.toasts.at(-1).text, /已跳过 1 个同名技能\/工具（保持本机版本）/);
});
