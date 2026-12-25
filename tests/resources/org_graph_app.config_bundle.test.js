const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
const APP_CODE = readFrontendSources(["app"]).join("\n");
const BASE_CSS_PATH = "g3ku/web/frontend/org_graph.css";
const BASE_CSS_CODE = fs.readFileSync(BASE_CSS_PATH, "utf8");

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
            getBootstrapExitCheck: async () => {
                calls.push(["exit-check"]);
                return { has_running_work: false, summary_text: "" };
            },
            exportConfigBundle: async (options) => {
                calls.push(["export", options]);
                return { filename: "g3ku-config-bundle-20260924-010203.g3kucb", entry_count: 6 };
            },
            getConfigBundleDownloadUrl: (filename) => `http://localhost/api/bootstrap/config-bundle/download?filename=${filename}`,
            getConfigBundleProgress: async () => ({ active: false }),
            // 默认包不带资源面：预览直接过，走原有口令确认。
            previewConfigBundle: async () => ({
                scopes: ["config"],
                entry_count: 6,
                resources: { skills: [], tools: [] },
                resource_selection: { skills: [], tools: [] },
            }),
            importConfigBundle: async (file, password, options) => {
                calls.push(["import", file.name, password, options]);
                return { entry_count: 6 };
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
            setConfigBundleView,
            isConfigBundleOpen,
            submitConfigBundleExport,
            submitConfigBundleImport,
            syncConfigBundleFileName,
            syncConfigBundlePasswordField,
            usesProjectBundlePassword,
            closeProjectSettingsDialog,
            openProjectSettingsDialog,
            confirmConfigBundleStickerExport,
            openBundleSessionPicker,
            closeBundleSessionPicker,
            setAllBundleSessions,
            confirmBundleSessionPicker,
            resumeBundleJobOnLoad,
            onRecentBundleDownloadClick,
            onRecentBundleDeleteClick,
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
        // 导入收尾用 setTimeout 延后刷新，测试里立即执行以便断言刷新。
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
    mountDialogs(app);
    return app;
}

function mountDialogs(app) {
    const { U } = app;
    U.projectSettings = new StubHTMLElement();
    U.projectSettingsBackdrop = new StubHTMLElement();
    U.projectSettingsBackdrop.hidden = true;
    U.projectSettingsDialog = new StubHTMLElement();
    U.projectSettingsClose = new StubHTMLElement();
    U.projectSettingsOpenPassword = new StubHTMLElement();
    U.projectSettingsOpenBundle = new StubHTMLElement();
    U.passwordChangeBackdrop = new StubHTMLElement();
    U.passwordChangeBackdrop.hidden = true;
    U.passwordChangeDialog = new StubHTMLElement();
    U.passwordChangeClose = new StubHTMLElement();
    U.projectSettingsCurrentPassword = new StubHTMLElement();
    U.projectSettingsNewPassword = new StubHTMLElement();
    U.projectSettingsNewPasswordConfirm = new StubHTMLElement();
    U.projectSettingsChangePassword = new StubHTMLElement();
    U.projectSettingsAutostartRow = new StubHTMLElement();
    U.projectSettingsAutostart = new StubHTMLElement();
    U.projectSettingsLock = new StubHTMLElement();
    U.projectSettingsExit = new StubHTMLElement();
    U.configBundleBackdrop = new StubHTMLElement();
    U.configBundleBackdrop.hidden = true;
    U.configBundleDialog = new StubHTMLElement();
    U.configBundleClose = new StubHTMLElement();
    U.configBundleBack = new StubHTMLElement();
    U.configBundleMenu = new StubHTMLElement();
    U.configBundleMenuImport = new StubHTMLElement();
    U.configBundleMenuExport = new StubHTMLElement();
    U.configBundleExportPanel = new StubHTMLElement();
    U.configBundleImportPanel = new StubHTMLElement();
    U.configBundleImportRest = new StubHTMLElement();
    U.configBundleImportRest.hidden = true;
    U.configBundleUseProjectPassword = new StubHTMLElement();
    U.configBundleUseProjectPassword.checked = true;
    U.configBundleExportConfig = new StubHTMLElement();
    U.configBundleExportConfig.checked = true;
    U.configBundleExportMemory = new StubHTMLElement();
    U.configBundleExportMemory.checked = false;
    U.configBundleExportPersona = new StubHTMLElement();
    U.configBundleExportPersona.checked = false;
    U.configBundleExportStickers = new StubHTMLElement();
    U.configBundleExportStickers.checked = false;
    U.configBundleExportPasswordField = new StubHTMLElement();
    U.configBundleExportPasswordField.hidden = true;
    U.configBundleExportConfirmField = new StubHTMLElement();
    U.configBundleExportConfirmField.hidden = true;
    U.configBundleExportPassword = new StubHTMLElement();
    U.configBundleExportConfirm = new StubHTMLElement();
    U.configBundleExport = new StubHTMLElement();
    U.configBundleImportFile = new StubHTMLElement();
    // 浏览器里清空 file input 的 value 会连带清空 files，桩件要按同一语义走。
    Object.defineProperty(U.configBundleImportFile, "value", {
        get() {
            return this._value || "";
        },
        set(next) {
            this._value = next;
            if (!next) this.files = [];
        },
    });
    U.configBundleImportPick = new StubHTMLElement();
    U.configBundleImportName = new StubHTMLElement();
    U.configBundleImportName.textContent = "未选择文件";
    U.configBundleImportConfig = new StubHTMLElement();
    U.configBundleImportConfig.checked = true;
    U.configBundleImportMemory = new StubHTMLElement();
    U.configBundleImportMemory.checked = false;
    U.configBundleImportPersona = new StubHTMLElement();
    U.configBundleImportPersona.checked = false;
    U.configBundleImportStickers = new StubHTMLElement();
    U.configBundleImportStickers.checked = false;
    U.configBundleExportResources = new StubHTMLElement();
    U.configBundleExportResources.checked = false;
    U.configBundleExportOutput = new StubHTMLElement();
    U.configBundleExportOutput.checked = false;
    U.configBundleImportResources = new StubHTMLElement();
    U.configBundleImportResources.checked = false;
    U.configBundleImportOutput = new StubHTMLElement();
    U.configBundleImportOutput.checked = false;
    U.configBundleExportResourcesCount = new StubHTMLElement();
    U.configBundleImportPassword = new StubHTMLElement();
    U.configBundleImport = new StubHTMLElement();
}

const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
// vm 内构造的载荷跨 realm，先序列化回宿主对象再做严格比较。
const plain = (value) => JSON.parse(JSON.stringify(value));

test("配置包子窗口开关会收掉口令输入", () => {
    const app = loadApp();
    app.openConfigBundleDialog();
    assert.equal(app.isConfigBundleOpen(), true);

    app.U.configBundleExportPassword.value = "secret-pass-123";
    app.closeConfigBundleDialog();

    assert.equal(app.isConfigBundleOpen(), false);
    assert.equal(app.U.configBundleExportPassword.value, "");
});

test("关闭设置窗口一并收掉配置包子窗口", () => {
    const app = loadApp();
    app.openProjectSettingsDialog();
    app.openConfigBundleDialog();

    app.closeProjectSettingsDialog();

    assert.equal(app.isConfigBundleOpen(), false);
    assert.equal(app.U.projectSettingsBackdrop.hidden, true);
});

test("选中的配置包文件名回显，关窗后复位", () => {
    const app = loadApp();
    assert.equal(app.U.configBundleImportName.textContent, "未选择文件");

    app.U.configBundleImportFile.files = [{ name: "g3ku-config-bundle-20260924-010203.g3kucb" }];
    app.syncConfigBundleFileName();
    assert.equal(app.U.configBundleImportName.textContent, "g3ku-config-bundle-20260924-010203.g3kucb");

    app.closeConfigBundleDialog();
    assert.equal(app.U.configBundleImportFile.files.length, 0);
    assert.equal(app.U.configBundleImportName.textContent, "未选择文件");
});

test("默认勾选时导出口令两栏保持收起", () => {
    const app = loadApp();
    app.openConfigBundleDialog();

    assert.equal(app.usesProjectBundlePassword(), true);
    assert.equal(app.U.configBundleExportPasswordField.hidden, true);
    assert.equal(app.U.configBundleExportConfirmField.hidden, true);
});

test("取消勾选才展开导出口令两栏，关窗后回到默认勾选", () => {
    const app = loadApp();
    app.openConfigBundleDialog();
    app.U.configBundleUseProjectPassword.checked = false;
    app.syncConfigBundlePasswordField();

    assert.equal(app.U.configBundleExportPasswordField.hidden, false);
    assert.equal(app.U.configBundleExportConfirmField.hidden, false);

    app.closeConfigBundleDialog();
    assert.equal(app.U.configBundleUseProjectPassword.checked, true);
    assert.equal(app.U.configBundleExportPasswordField.hidden, true);
});

test("勾选态下不填任何口令就能导出，提交空口令", async () => {
    const app = loadApp();
    app.openConfigBundleDialog();

    await app.submitConfigBundleExport();

    assert.deepEqual(plain(app.calls), [
        ["export", { password: "", useProjectPassword: true, includeConfig: true, includeMemory: false, includePersona: false, includeStickers: false, includeResources: false, includeOutput: false, includeSessions: false, resourceSelection: null, sessionSelection: null, sessionWorkspaces: null }],
    ]);
    assert.equal(app.anchors.length, 1);
    assert.equal(app.toasts.at(-1).title, "配置包已生成");
    assert.equal(app.toasts.at(-1).text, "共 6 个文件。下载已发起，取消保存则不会落盘；导入时输项目解锁密码。");
});

test("自定义口令两次不一致时不发请求", async () => {
    const app = loadApp();
    app.U.configBundleUseProjectPassword.checked = false;
    app.U.configBundleExportPassword.value = "secret-pass-123";
    app.U.configBundleExportConfirm.value = "secret-pass-999";

    await app.submitConfigBundleExport();

    assert.deepEqual(app.calls, []);
    assert.equal(app.toasts.at(-1).title, "两次输入的口令不一致");
});

test("自定义口令导出成功后按服务端返回的文件名触发下载并清空口令", async () => {
    const app = loadApp();
    app.U.configBundleUseProjectPassword.checked = false;
    app.U.configBundleExportPassword.value = "secret-pass-123";
    app.U.configBundleExportConfirm.value = "secret-pass-123";

    await app.submitConfigBundleExport();

    assert.deepEqual(plain(app.calls), [
        ["export", { password: "secret-pass-123", useProjectPassword: false, includeConfig: true, includeMemory: false, includePersona: false, includeStickers: false, includeResources: false, includeOutput: false, includeSessions: false, resourceSelection: null, sessionSelection: null, sessionWorkspaces: null }],
    ]);
    assert.equal(app.anchors.length, 1);
    assert.deepEqual(app.anchors[0].clicks, [
        "http://localhost/api/bootstrap/config-bundle/download?filename=g3ku-config-bundle-20260924-010203.g3kucb",
    ]);
    assert.equal(app.U.configBundleExportPassword.value, "");
    assert.equal(app.toasts.at(-1).text, "共 6 个文件。下载已发起，取消保存则不会落盘；口令不会随文件另存，丢了无法导入。");
    assert.equal(app.U.configBundleExport.disabled, false);
});

test("导出失败时按钮恢复可用并提示错误", async () => {
    const app = loadApp({
        exportConfigBundle: async () => {
            throw new Error("这个项目没有设置解锁密码（只用环境变量主密钥解锁），请改用自定义导出口令。");
        },
    });

    await app.submitConfigBundleExport();

    assert.equal(app.toasts.at(-1).title, "导出失败");
    assert.match(app.toasts.at(-1).text, /请改用自定义导出口令/);
    assert.equal(app.U.configBundleExport.disabled, false);
});

test("未选文件或未填包口令时不进入确认弹窗", async () => {
    const noFile = loadApp();
    await noFile.submitConfigBundleImport();
    assert.equal(noFile.toasts.at(-1).title, "请选择配置包文件");
    assert.deepEqual(noFile.confirmCalls, []);

    const app = loadApp();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    await app.submitConfigBundleImport();
    assert.equal(app.toasts.at(-1).title, "请输入包口令");
    assert.deepEqual(app.confirmCalls, []);
});

test("导入确认弹窗叠在配置包与设置之上，不预关窗口", async () => {
    const app = loadApp();
    app.openProjectSettingsDialog();
    app.openConfigBundleDialog();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";

    await app.submitConfigBundleImport();

    const confirm = app.confirmCalls.at(-1);
    // 口令错误等失败要留在窗里重试：两层对话框保持打开。
    assert.equal(app.isConfigBundleOpen(), true);
    assert.equal(app.U.projectSettingsBackdrop.hidden, false);
    assert.equal(confirm.title, "确认导入配置包？");
    assert.equal(confirm.checkbox, null);
    assert.equal(confirm.inlineErrors, true);
    assert.ok(!app.toasts.some((toast) => toast.kind === "error"));
});

test("包口令错误时窗口与已填内容原样保留", async () => {
    const app = loadApp({
        previewConfigBundle: async () => {
            throw new Error("bundle_password_invalid");
        },
    });
    app.openProjectSettingsDialog();
    app.openConfigBundleDialog();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "wrong-pass";

    await app.submitConfigBundleImport();

    assert.equal(app.confirmCalls.length, 0);
    assert.equal(app.toasts.at(-1).title, "配置包解锁失败");
    assert.equal(app.isConfigBundleOpen(), true);
    assert.equal(app.U.projectSettingsBackdrop.hidden, false);
    assert.equal(app.U.configBundleImportFile.files.length, 1);
    assert.equal(app.U.configBundleImportPassword.value, "wrong-pass");
});

test("无在跑工作时确认后按原样导入并刷新页面", async () => {
    const app = loadApp();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";

    await app.submitConfigBundleImport();
    await app.confirmCalls.at(-1).onConfirm({ checked: false, value: "local-pass-1" });
    await flush();

    assert.deepEqual(plain(app.calls), [
        ["exit-check"],
        ["import", "bundle.g3kucb", "secret-pass-123", {
            confirmRunningWork: false,
            currentPassword: "local-pass-1",
            includeConfig: true,
            includeMemory: false,
            includePersona: false,
            includeStickers: false,
            includeResources: false,
            includeOutput: false,
            includeSessions: false,
            resourceSelection: null,
        }],
        ["reload"],
    ]);
    assert.equal(app.toasts.at(-1).title, "配置包已导入");
    assert.match(app.toasts.at(-1).text, /重启后 worker 才用新配置/);
});

test("导入确认要求本机口令，空值不提交", async () => {
    const app = loadApp();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";

    await app.submitConfigBundleImport();

    const confirm = app.confirmCalls.at(-1);
    assert.deepEqual(plain(confirm.input), {
        label: "当前项目解锁口令",
        placeholder: "导入后继续用它解锁",
        required: true,
    });
    await assert.rejects(() => confirm.onConfirm({ checked: false, value: "   " }), /当前项目解锁口令/);
    assert.deepEqual(app.calls.filter((call) => call[0] === "import"), []);
});

test("保住本机口令时提示文案说口令不变，没口令可保时说改成包口令", async () => {
    const kept = loadApp({
        importConfigBundle: async (file, password, options) => ({ entry_count: 6, password_kept: true, ...options }),
    });
    kept.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    kept.U.configBundleImportPassword.value = "secret-pass-123";
    await kept.submitConfigBundleImport();
    await kept.confirmCalls.at(-1).onConfirm({ checked: false, value: "local-pass-1" });
    await flush();
    assert.match(kept.toasts.at(-1).text, /解锁口令保持不变/);
    assert.doesNotMatch(kept.toasts.at(-1).text, /改成包口令/);

    const adopted = loadApp({
        importConfigBundle: async () => ({ entry_count: 6, password_kept: false }),
    });
    adopted.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    adopted.U.configBundleImportPassword.value = "secret-pass-123";
    await adopted.submitConfigBundleImport();
    await adopted.confirmCalls.at(-1).onConfirm({ checked: false, value: "local-pass-1" });
    await flush();
    assert.match(adopted.toasts.at(-1).text, /解锁口令改成包口令/);
});

test("有在跑工作时必须勾选暂停才提交", async () => {
    const app = loadApp({
        getBootstrapExitCheck: async () => ({ has_running_work: true, summary_text: "1 个进行中的对话" }),
    });
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";

    await app.submitConfigBundleImport();

    const confirm = app.confirmCalls.at(-1);
    assert.deepEqual(plain(confirm.checkbox), {
        checked: false,
        label: "暂停正在进行的所有对话和任务",
        hint: "1 个进行中的对话",
    });
    assert.match(confirm.text, /检测到1 个进行中的对话/);

    await assert.rejects(() => confirm.onConfirm({ checked: false, value: "local-pass-1" }), /请先勾选/);
    assert.deepEqual(app.calls, []);

    await confirm.onConfirm({ checked: true, value: "local-pass-1" });
    assert.deepEqual(plain(app.calls.at(0)), [
        "import",
        "bundle.g3kucb",
        "secret-pass-123",
        { confirmRunningWork: true, currentPassword: "local-pass-1", includeConfig: true, includeMemory: false, includePersona: false, includeStickers: false, includeResources: false, includeOutput: false, includeSessions: false, resourceSelection: null },
    ]);
});

test("勾上记忆才提交 includeMemory，提示按面报数", async () => {
    const sent = [];
    const app = loadApp({
        exportConfigBundle: async (options) => {
            sent.push(plain(options));
            return {
                filename: "g3ku-config-bundle-20260924-010203.g3kucb",
                entry_count: 9,
                config_entry_count: 4,
                memory_entry_count: 5,
            };
        },
    });
    app.U.configBundleExportMemory.checked = true;

    await app.submitConfigBundleExport();

    assert.deepEqual(sent, [{
        password: "",
        useProjectPassword: true,
        includeConfig: true,
        includeMemory: true,
        includePersona: false,
        includeStickers: false,
        includeResources: false,
        includeOutput: false,
        includeSessions: false,
        resourceSelection: null,
        sessionSelection: null,
        sessionWorkspaces: null,
    }]);
    assert.equal(app.toasts.at(-1).text, "共 9 个文件（配置 4、记忆 5、人设 0、表情包 0、技能与工具 0、产出 0、会话 0）。下载已发起，取消保存则不会落盘；导入时输项目解锁密码。");
});

test("范围四颗都不勾时导出与导入都不提交", async () => {
    const app = loadApp();
    app.U.configBundleExportConfig.checked = false;
    await app.submitConfigBundleExport();
    assert.deepEqual(app.calls, []);
    assert.equal(app.toasts.at(-1).title, "请先勾选要导出的范围");

    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";
    app.U.configBundleImportConfig.checked = false;
    await app.submitConfigBundleImport();
    assert.equal(app.toasts.at(-1).title, "请先勾选要导入的范围");
    assert.equal(app.confirmCalls.length, 0);
});

test("只勾记忆时确认文案与载荷都按记忆面走", async () => {
    const app = loadApp();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";
    app.U.configBundleImportConfig.checked = false;
    app.U.configBundleImportMemory.checked = true;

    await app.submitConfigBundleImport();
    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.text, /整体替换当前记忆/);
    assert.match(confirm.text, /同域的记忆库，其他域保持不变/);
    assert.match(confirm.text, /隔离设置.*全局记忆读写权限/);

    await confirm.onConfirm({ checked: false, value: "local-pass-1" });
    await flush();
    assert.deepEqual(plain(app.calls.find((call) => call[0] === "import")), [
        "import",
        "bundle.g3kucb",
        "secret-pass-123",
        { confirmRunningWork: false, currentPassword: "local-pass-1", includeConfig: false, includeMemory: true, includePersona: false, includeStickers: false, includeResources: false, includeOutput: false, includeSessions: false, resourceSelection: null },
    ]);
});

test("勾上人设才提交 includePersona，提示按六面报数", async () => {
    const sent = [];
    const app = loadApp({
        exportConfigBundle: async (options) => {
            sent.push(plain(options));
            return {
                filename: "g3ku-config-bundle-20260924-010203.g3kucb",
                entry_count: 8,
                config_entry_count: 4,
                memory_entry_count: 0,
                persona_entry_count: 4,
            };
        },
    });
    app.U.configBundleExportPersona.checked = true;

    await app.submitConfigBundleExport();

    assert.deepEqual(sent, [{
        password: "",
        useProjectPassword: true,
        includeConfig: true,
        includeMemory: false,
        includePersona: true,
        includeStickers: false,
        includeResources: false,
        includeOutput: false,
        includeSessions: false,
        resourceSelection: null,
        sessionSelection: null,
        sessionWorkspaces: null,
    }]);
    assert.equal(app.toasts.at(-1).text, "共 8 个文件（配置 4、记忆 0、人设 4、表情包 0、技能与工具 0、产出 0、会话 0）。下载已发起，取消保存则不会落盘；导入时输项目解锁密码。");
});

test("只勾人设时确认文案与载荷都按人设面走", async () => {
    const app = loadApp();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";
    app.U.configBundleImportConfig.checked = false;
    app.U.configBundleImportPersona.checked = true;

    await app.submitConfigBundleImport();
    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.text, /整体替换当前人设/);

    await confirm.onConfirm({ checked: false, value: "local-pass-1" });
    await flush();
    assert.deepEqual(plain(app.calls.find((call) => call[0] === "import")), [
        "import",
        "bundle.g3kucb",
        "secret-pass-123",
        { confirmRunningWork: false, currentPassword: "local-pass-1", includeConfig: false, includeMemory: false, includePersona: true, includeStickers: false, includeResources: false, includeOutput: false, includeSessions: false, resourceSelection: null },
    ]);
});

test("关窗把六颗范围复位成配置开、其余面关", () => {
    const app = loadApp();
    app.U.configBundleExportConfig.checked = false;
    app.U.configBundleExportMemory.checked = true;
    app.U.configBundleExportPersona.checked = true;
    app.U.configBundleExportStickers.checked = true;
    app.U.configBundleExportResources.checked = true;
    app.U.configBundleExportOutput.checked = true;
    app.U.configBundleImportMemory.checked = true;
    app.U.configBundleImportPersona.checked = true;
    app.U.configBundleImportStickers.checked = true;
    app.U.configBundleImportResources.checked = true;
    app.U.configBundleImportOutput.checked = true;

    app.closeConfigBundleDialog();

    assert.equal(app.U.configBundleExportConfig.checked, true);
    assert.equal(app.U.configBundleExportMemory.checked, false);
    assert.equal(app.U.configBundleExportPersona.checked, false);
    assert.equal(app.U.configBundleExportStickers.checked, false);
    assert.equal(app.U.configBundleExportResources.checked, false);
    assert.equal(app.U.configBundleExportOutput.checked, false);
    assert.equal(app.U.configBundleImportConfig.checked, true);
    assert.equal(app.U.configBundleImportMemory.checked, false);
    assert.equal(app.U.configBundleImportPersona.checked, false);
    assert.equal(app.U.configBundleImportStickers.checked, false);
    assert.equal(app.U.configBundleImportResources.checked, false);
    assert.equal(app.U.configBundleImportOutput.checked, false);
});

test("配置包对话框的风险文案不被 max-height 裁剪", () => {
    const rule = (selector) => {
        const match = BASE_CSS_CODE.match(
            new RegExp(`${selector.replace(/[.#]/g, "\\$&")} \\{([^}]*)\\}`)
        );
        return match ? match[1] : null;
    };

    const text = rule("#config-bundle-dialog .confirm-text");
    assert.ok(text, "缺少 #config-bundle-dialog .confirm-text 覆盖，风险文案会退回 24vh 内滚");
    assert.match(text, /max-height:\s*none/);
    assert.match(text, /overflow-y:\s*visible/);

    const body = rule("#config-bundle-dialog .project-settings-body");
    assert.ok(body, "缺少 #config-bundle-dialog .project-settings-body 高度覆盖");
    const cap = body.match(/max-height:\s*min\((\d+)vh,\s*(\d+)px\)/);
    assert.ok(cap, "上限必须是 vh+px 双限：只给 px 会在矮窗口溢出，只给 vh 会在大屏过长");
    assert.ok(Number(cap[1]) >= 80, "vh 上限过低，正常窗口仍要滚动");
    assert.ok(Number(cap[2]) >= 700, "px 上限过低，装不下完整正文");
});

test("锁定态读不到在跑工作时按无在跑工作处理", async () => {
    const app = loadApp({
        getBootstrapExitCheck: async () => {
            throw new Error("locked");
        },
    });
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";

    await app.submitConfigBundleImport();

    assert.equal(app.confirmCalls.at(-1).checkbox, null);
});

test("配置弹窗先只给导入/导出两个入口", () => {
    const app = loadApp();
    app.openConfigBundleDialog();

    assert.equal(app.U.configBundleMenu.hidden, false);
    assert.equal(app.U.configBundleExportPanel.hidden, true);
    assert.equal(app.U.configBundleImportPanel.hidden, true);
    assert.equal(app.U.configBundleBack.hidden, true);
});

test("进入导出面板后返回键出现，返回菜单收起面板", () => {
    const app = loadApp();
    app.openConfigBundleDialog();

    app.setConfigBundleView("export");
    assert.equal(app.U.configBundleMenu.hidden, true);
    assert.equal(app.U.configBundleExportPanel.hidden, false);
    assert.equal(app.U.configBundleImportPanel.hidden, true);
    assert.equal(app.U.configBundleBack.hidden, false);

    app.setConfigBundleView("menu");
    assert.equal(app.U.configBundleMenu.hidden, false);
    assert.equal(app.U.configBundleExportPanel.hidden, true);
    assert.equal(app.U.configBundleBack.hidden, true);
});

test("导入面板选包之前不显示范围、口令与导入按钮", () => {
    const app = loadApp();
    app.openConfigBundleDialog();
    app.setConfigBundleView("import");

    assert.equal(app.U.configBundleImportPanel.hidden, false);
    assert.equal(app.U.configBundleImportRest.hidden, true);

    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.syncConfigBundleFileName();
    assert.equal(app.U.configBundleImportRest.hidden, false);

    app.closeConfigBundleDialog();
    assert.equal(app.U.configBundleImportRest.hidden, true);
});

test("勾上表情包才提交 includeStickers，提示按六面报数", async () => {
    const sent = [];
    const app = loadApp({
        exportConfigBundle: async (options) => {
            sent.push(plain(options));
            return {
                filename: "g3ku-config-bundle-20260924-010203.g3kucb",
                entry_count: 12,
                config_entry_count: 4,
                memory_entry_count: 0,
                persona_entry_count: 0,
                sticker_entry_count: 8,
            };
        },
    });
    app.U.configBundleExportStickers.checked = true;

    await app.submitConfigBundleExport();

    // 配置与表情包同选：先给「建议先暂停任务/会话」提示，确认后才真正导出。
    const hint = app.confirmCalls.at(-1);
    assert.match(hint.title, /建议先暂停/);
    assert.match(hint.text, /文件可能正在变化/);
    assert.deepEqual(sent, []);

    await hint.onConfirm({});

    assert.deepEqual(sent, [{
        password: "",
        useProjectPassword: true,
        includeConfig: true,
        includeMemory: false,
        includePersona: false,
        includeStickers: true,
        includeResources: false,
        includeOutput: false,
        includeSessions: false,
        resourceSelection: null,
        sessionSelection: null,
        sessionWorkspaces: null,
    }]);
    assert.equal(app.toasts.at(-1).text, "共 12 个文件（配置 4、记忆 0、人设 0、表情包 8、技能与工具 0、产出 0、会话 0）。下载已发起，取消保存则不会落盘；导入时输项目解锁密码。");
});

test("只勾表情包不勾配置时不给任务暂停提示，直接导出", async () => {
    const sent = [];
    const app = loadApp({
        exportConfigBundle: async (options) => {
            sent.push(plain(options));
            return { filename: "g3ku-config-bundle-20260924-010203.g3kucb", entry_count: 8 };
        },
    });
    app.U.configBundleExportConfig.checked = false;
    app.U.configBundleExportStickers.checked = true;

    await app.submitConfigBundleExport();

    assert.equal(app.confirmCalls.length, 0);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].includeConfig, false);
    assert.equal(sent[0].includeStickers, true);
});

test("导出结果报告跳过的无法读取文件", async () => {
    const app = loadApp({
        exportConfigBundle: async () => ({
            filename: "g3ku-config-bundle-20260924-010203.g3kucb",
            entry_count: 5,
            skipped_entry_count: 2,
        }),
    });

    await app.submitConfigBundleExport();

    assert.match(app.toasts.at(-1).text, /已跳过 2 个无法读取的文件/);
});

test("勾上表情包先确认导出成本，取消则回退勾选", () => {
    const app = loadApp();
    app.U.configBundleExportStickers.checked = true;

    app.confirmConfigBundleStickerExport();
    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.title, /大幅增加导出时间/);
    assert.match(confirm.text, /几分钟/);
    assert.equal(confirm.confirmLabel, "包含表情包");

    // 取消（onClose 只在未确认时触发）→ 回退勾选，不能让下一次导出悄悄带上大包。
    confirm.onClose();
    assert.equal(app.U.configBundleExportStickers.checked, false);

    app.U.configBundleExportStickers.checked = true;
    app.confirmConfigBundleStickerExport();
    app.confirmCalls.at(-1).onConfirm();
    assert.equal(app.U.configBundleExportStickers.checked, true);
});

test("导出与导入都先亮进度 toast，结束后被结果覆盖", async () => {
    const app = loadApp();
    app.openConfigBundleDialog();

    await app.submitConfigBundleExport();
    const exportProgress = app.toasts.find((toast) => toast.title === "正在导出配置包");
    assert.ok(exportProgress);
    assert.match(exportProgress.text, /已等 0 秒/);
    assert.equal(app.toasts.at(-1).title, "配置包已生成");

    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";
    app.syncConfigBundleFileName();
    await app.submitConfigBundleImport();
    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.text, /整体替换当前配置/);
    await confirm.onConfirm({ checked: false, value: "local-pass-1" });
    await flush();

    const importProgress = app.toasts.find((toast) => toast.title === "正在导入配置包");
    assert.ok(importProgress);
    assert.match(importProgress.text, /已等 0 秒/);
    assert.equal(app.toasts.at(-1).title, "配置包已导入");
});

test("只勾表情包时确认文案与载荷都按表情包面走", async () => {
    const app = loadApp();
    app.U.configBundleImportFile.files = [{ name: "bundle.g3kucb" }];
    app.U.configBundleImportPassword.value = "secret-pass-123";
    app.U.configBundleImportConfig.checked = false;
    app.U.configBundleImportStickers.checked = true;

    await app.submitConfigBundleImport();
    const confirm = app.confirmCalls.at(-1);
    assert.match(confirm.text, /整体替换当前表情包/);
    assert.match(confirm.text, /显著增加导入时间/);

    await confirm.onConfirm({ checked: false, value: "local-pass-1" });
    await flush();
    assert.deepEqual(plain(app.calls.find((call) => call[0] === "import")), [
        "import",
        "bundle.g3kucb",
        "secret-pass-123",
        { confirmRunningWork: false, currentPassword: "local-pass-1", includeConfig: false, includeMemory: false, includePersona: false, includeStickers: true, includeResources: false, includeOutput: false, includeSessions: false, resourceSelection: null },
    ]);
});

test("关窗回到入口菜单", () => {
    const app = loadApp();
    app.openConfigBundleDialog();
    app.setConfigBundleView("export");
    app.closeConfigBundleDialog();

    assert.equal(app.U.configBundleMenu.hidden, false);
    assert.equal(app.U.configBundleExportPanel.hidden, true);
    assert.equal(app.U.configBundleBack.hidden, true);
});

test("会话按渠道与本地分组，勾选后实时统计体积并随导出提交", async () => {
    const sessionInputs = [];
    const workspaceInputs = [];
    const app = loadApp({
        getConfigBundleSessions: async () => [
            { session_key: "web:ceo-a", title: "本地会话", family: "local", has_transcript: true, files: 3, bytes: 2048 },
            { session_key: "ext:qq-official-1:abc", title: "群会话", family: "channel", has_transcript: true, files: 5, bytes: 1048576 },
        ],
    });
    app.U.configBundleExportSessions = new StubHTMLElement();
    app.U.configBundleExportSessions.checked = true;
    app.U.configBundleExportSessionsCount = new StubHTMLElement();
    app.U.bundleSessionPickerBackdrop = new StubHTMLElement();
    app.U.bundleSessionPickerDialog = new StubHTMLElement();
    app.U.bundleSessionPickerCount = new StubHTMLElement();
    app.U.bundleSessionPickerStatus = new StubHTMLElement();
    app.U.bundleSessionPickerConfirm = new StubHTMLElement();
    app.U.bundleSessionPickerList = {
        innerHTML: "",
        querySelectorAll: (selector) => (String(selector).includes("workspace") ? workspaceInputs : sessionInputs),
    };

    await app.openBundleSessionPicker();
    assert.equal(app.U.bundleSessionPickerBackdrop.hidden, false);
    // 渠道按桥分组在前，本地会话一组在后。
    assert.match(app.U.bundleSessionPickerList.innerHTML, /bundle-session-group-title">渠道 · qq-official-1</);
    assert.match(app.U.bundleSessionPickerList.innerHTML, /bundle-session-group-title">本地会话</);
    assert.equal(app.U.bundleSessionPickerCount.textContent, "已选 0 个会话 · 增加 0 B");

    app.setAllBundleSessions(true);
    assert.equal(app.U.bundleSessionPickerCount.textContent, "已选 2 个会话 · 增加 1.0 MB");

    sessionInputs.length = 0;
    sessionInputs.push(
        { checked: true, dataset: { bundleSessionKey: "web:ceo-a" } },
        { checked: true, dataset: { bundleSessionKey: "ext:qq-official-1:abc" } },
    );
    app.confirmBundleSessionPicker();
    assert.equal(app.U.bundleSessionPickerBackdrop.hidden, true);
    assert.equal(app.U.configBundleExportSessionsCount.textContent, "已选 2 个 · +1.0 MB");

    await app.submitConfigBundleExport();
    const exportCall = app.calls.find((call) => call[0] === "export");
    assert.equal(exportCall[1].includeSessions, true);
    assert.deepEqual(plain(exportCall[1].sessionSelection), ["web:ceo-a", "ext:qq-official-1:abc"]);
    assert.deepEqual(plain(exportCall[1].sessionWorkspaces), []);
});

test("会话工作目录按会话单独勾选，并计入增量体积", async () => {
    const sessionInputs = [];
    const workspaceInputs = [];
    const app = loadApp({
        getConfigBundleSessions: async () => [
            {
                session_key: "ext:qq-official-1:abc",
                title: "群会话",
                family: "channel",
                has_transcript: true,
                files: 5,
                bytes: 1048576,
                workspace_files: 12,
                workspace_bytes: 5242880,
            },
        ],
    });
    app.U.configBundleExportSessions = new StubHTMLElement();
    app.U.configBundleExportSessions.checked = true;
    app.U.configBundleExportSessionsCount = new StubHTMLElement();
    app.U.bundleSessionPickerBackdrop = new StubHTMLElement();
    app.U.bundleSessionPickerDialog = new StubHTMLElement();
    app.U.bundleSessionPickerCount = new StubHTMLElement();
    app.U.bundleSessionPickerStatus = new StubHTMLElement();
    app.U.bundleSessionPickerConfirm = new StubHTMLElement();
    app.U.bundleSessionPickerList = {
        innerHTML: "",
        querySelectorAll: (selector) => (String(selector).includes("workspace") ? workspaceInputs : sessionInputs),
    };

    await app.openBundleSessionPicker();
    // 工作目录是行内独立勾选，体积单独标出。
    assert.match(app.U.bundleSessionPickerList.innerHTML, /data-bundle-session-workspace="ext:qq-official-1:abc"/);
    assert.match(app.U.bundleSessionPickerList.innerHTML, /\+5\.0 MB/);

    sessionInputs.push({ checked: true, dataset: { bundleSessionKey: "ext:qq-official-1:abc" } });
    workspaceInputs.push({ checked: true, dataset: { bundleSessionWorkspace: "ext:qq-official-1:abc" } });
    app.confirmBundleSessionPicker();
    assert.equal(app.U.configBundleExportSessionsCount.textContent, "已选 1 个 · +6.0 MB");

    await app.submitConfigBundleExport();
    const exportCall = app.calls.find((call) => call[0] === "export");
    assert.deepEqual(plain(exportCall[1].sessionWorkspaces), ["ext:qq-official-1:abc"]);
});

test("一个会话都不勾时不允许导出会话面", async () => {
    const app = loadApp({ getConfigBundleSessions: async () => [] });
    app.U.configBundleExportSessions = new StubHTMLElement();
    app.U.configBundleExportSessions.checked = true;
    app.U.configBundleExportSessionsCount = new StubHTMLElement();
    app.U.bundleSessionPickerBackdrop = new StubHTMLElement();
    app.U.bundleSessionPickerDialog = new StubHTMLElement();
    app.U.bundleSessionPickerCount = new StubHTMLElement();
    app.U.bundleSessionPickerStatus = new StubHTMLElement();
    app.U.bundleSessionPickerConfirm = new StubHTMLElement();
    app.U.bundleSessionPickerList = { innerHTML: "", querySelectorAll: () => [] };

    await app.openBundleSessionPicker();
    app.confirmBundleSessionPicker();

    assert.equal(app.toasts.at(-1).title, "请至少勾选一个会话");
    assert.equal(app.U.bundleSessionPickerBackdrop.hidden, false);

    await app.submitConfigBundleExport();
    assert.equal(app.toasts.at(-1).title, "请先选择要导出的会话");
    assert.equal(app.calls.find((call) => call[0] === "export"), undefined);
});

test("刷新后补发的导出回执留一颗真点击的下载入口", async () => {
    const app = loadApp({
        getConfigBundleProgress: async () => ({
            active: false,
            last_result: {
                ok: true,
                op: "export",
                filename: "g3ku-config-bundle-20260924-010203.g3kucb",
                entry_count: 6,
                finished_at: 1797779430.31,
            },
        }),
    });

    await app.resumeBundleJobOnLoad();

    const toast = app.toasts.at(-1);
    assert.equal(toast.title, "配置包已生成");
    assert.equal(toast.persistent, true);
    assert.equal(typeof toast.action?.onClick, "function");
    assert.equal(app.anchors.length, 1);

    // 自动补发那一次被浏览器拦掉时，这颗入口是操作员唯一的落点。
    toast.action.onClick();
    assert.equal(app.anchors.length, 2);
    assert.deepEqual(app.anchors.at(-1).clicks, [
        "http://localhost/api/bootstrap/config-bundle/download?filename=g3ku-config-bundle-20260924-010203.g3kucb",
    ]);
});

test("导出面板列出最近生成的包及其内容面", async () => {
    const app = loadApp({
        getRecentConfigBundles: async () => [
            {
                filename: "g3ku-config-bundle-20260924-010203.g3kucb",
                finished_at: 1797779430.31,
                bytes: 8388608,
                recorded: true,
                entry_count: 6,
                config_entry_count: 4,
                memory_entry_count: 2,
            },
            {
                filename: "g3ku-config-bundle-20260101-000000.g3kucb",
                finished_at: 1767225600,
                bytes: 1024,
                recorded: false,
            },
        ],
    });
    app.U.configBundleRecentList = { innerHTML: "" };

    app.setConfigBundleView("export");
    await flush();

    const html = app.U.configBundleRecentList.innerHTML;
    assert.match(html, /g3ku-config-bundle-20260924-010203\.g3kucb/);
    assert.match(html, /共 6 个文件（配置 4、记忆 2）/);
    assert.match(html, /8\.0 MB/);
    assert.match(html, /内容无记录/);
});

test("最近生成的包里点下载会真的发起一次下载", async () => {
    const app = loadApp({
        getRecentConfigBundles: async () => [
            { filename: "g3ku-config-bundle-20260924-010203.g3kucb", finished_at: 1797779430.31, bytes: 1024, recorded: false },
        ],
    });
    app.U.configBundleRecentList = { innerHTML: "" };

    app.setConfigBundleView("export");
    await flush();

    assert.match(
        app.U.configBundleRecentList.innerHTML,
        /data-bundle-download="g3ku-config-bundle-20260924-010203\.g3kucb"/,
    );
    // 渲染本身不发起下载：只有真点了那颗键才走一次。
    assert.equal(app.anchors.length, 0);

    const button = { dataset: { bundleDownload: "g3ku-config-bundle-20260924-010203.g3kucb" } };
    app.onRecentBundleDownloadClick({ target: { closest: (selector) => (selector === "[data-bundle-download]" ? button : null) } });

    assert.equal(app.anchors.length, 1);
    assert.deepEqual(app.anchors[0].clicks, [
        "http://localhost/api/bootstrap/config-bundle/download?filename=g3ku-config-bundle-20260924-010203.g3kucb",
    ]);
});

test("删除键先过确认，确认后才删并重读列表", async () => {
    const deleted = [];
    let reads = 0;
    const app = loadApp({
        getRecentConfigBundles: async () => {
            reads += 1;
            return [{ filename: "g3ku-config-bundle-20260924-010203.g3kucb", finished_at: 1797779430.31, bytes: 1024, recorded: false }];
        },
        deleteConfigBundle: async (filename) => {
            deleted.push(filename);
            return { filename };
        },
    });
    app.U.configBundleRecentList = { innerHTML: "" };

    app.setConfigBundleView("export");
    await flush();
    assert.match(
        app.U.configBundleRecentList.innerHTML,
        /data-bundle-delete="g3ku-config-bundle-20260924-010203\.g3kucb"/,
    );
    assert.equal(app.confirmCalls.length, 0);

    const button = { dataset: { bundleDelete: "g3ku-config-bundle-20260924-010203.g3kucb" } };
    app.onRecentBundleDeleteClick({ target: { closest: (selector) => (selector === "[data-bundle-delete]" ? button : null) } });

    // 删除不可逆：点一下只弹确认，什么都还没删。
    assert.equal(deleted.length, 0);
    const confirm = app.confirmCalls.at(-1);
    assert.equal(confirm.title, "删除这个配置包？");

    await confirm.onConfirm();

    assert.deepEqual(deleted, ["g3ku-config-bundle-20260924-010203.g3kucb"]);
    assert.equal(reads, 2);
    assert.equal(app.toasts.at(-1).title, "已删除配置包");
});
