// 提交输出 / 验收结果右上角那颗复制按钮的契约：
// - 框里没有正文（空态占位串）时不画按钮，摘掉的是 hidden 而不是"点了报错"；
// - 有正文时按钮回来，复制的是**该区全部行的正文**（新→旧、行间空一行），
//   与 taskOutputCopyPlainText 同一份口径；判空与复制同源；
// - 换节点从有正文回到空态要把按钮摘回去，不能只加不减；
// - 宿主被别的车道改回纯文本（org_graph_tasks 的重置路径）时那份记录失效；
// - CSS 侧不画边框也不画底，只留图标。
//
// 两区现在是与消息列表同构的折叠行列表，渲染要一个能建 .task-trace-list 的宿主，
// 所以这里带一个最小的 DOM 桩（元素 / appendChild / querySelector / 文本聚合）。

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FRONTEND = path.join(__dirname, "..", "..", "g3ku", "web", "frontend");
const DETAIL_CODE = fs.readFileSync(path.join(FRONTEND, "tasks", "node-detail.js"), "utf8")
    .replace(/\r\n/g, "\n");
const APP_CODE = fs.readFileSync(path.join(FRONTEND, "org_graph_app.js"), "utf8")
    .replace(/\r\n/g, "\n");
const CSS_CODE = fs.readFileSync(path.join(FRONTEND, "org_graph.css"), "utf8")
    .replace(/\r\n/g, "\n");

// 取数车道那一支：countMatches → readableText 连续一段，判空规则用生产那份，
// 测试自己抄一份 emptyText 映射就证不了"空态"到底由谁定义。
function sliceReadableTextLane() {
    const start = APP_CODE.indexOf("function countMatches(");
    assert.ok(start >= 0, "app bundle 里找不到 countMatches");
    const readableStart = APP_CODE.indexOf("function readableText(");
    assert.ok(readableStart > start, "app bundle 里找不到 readableText");
    const end = APP_CODE.indexOf("\n}\n", readableStart);
    assert.ok(end > readableStart, "readableText 的结尾无法定位");
    return APP_CODE.slice(start, end + 2);
}

function htmlToText(html) {
    return String(html)
        .replace(/<[^>]*>/g, "")
        .replace(/&lt;/g, "<")
        .replace(/&gt;/g, ">")
        .replace(/&quot;/g, '"')
        .replace(/&#39;/g, "'")
        .replace(/&amp;/g, "&");
}

// 最小 DOM 桩：只实现两区渲染与复制用到的那几件事。
class StubElement {
    constructor(tag = "div", id = "") {
        this.tagName = String(tag || "div").toUpperCase();
        this.id = id;
        this.hidden = false;
        this.dataset = {};
        this.children = [];
        this._innerHTML = "";
        this._text = null;
        this._listeners = {};
        this.classList = {
            add: (...names) => {
                const set = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                names.forEach((name) => set.add(name));
                this.className = Array.from(set).join(" ");
            },
            remove: (...names) => {
                const drop = new Set(names);
                this.className = String(this.className || "")
                    .split(/\s+/)
                    .filter((name) => name && !drop.has(name))
                    .join(" ");
            },
            contains: (name) => String(this.className || "").split(/\s+/).includes(name),
            toggle: () => {},
        };
        this.className = "";
    }

    get innerHTML() {
        return this._innerHTML;
    }

    // 真实 DOM 写 innerHTML 后，textContent 就是去掉标签、还原实体后的文本；
    // 子元素拼在后面（这里只有「宿主 → 列表」一层）。
    set innerHTML(value) {
        this._innerHTML = String(value);
        this.children = [];
        this._text = null;
    }

    get textContent() {
        if (this._text !== null) return this._text;
        return [
            htmlToText(this._innerHTML).trim(),
            ...this.children.map((child) => child.textContent),
        ].filter(Boolean).join("");
    }

    set textContent(value) {
        this._text = String(value);
        this.children = [];
        this._innerHTML = "";
    }

    appendChild(child) {
        this.children.push(child);
        this._text = null;
        return child;
    }

    replaceChildren() {
        this.children = [];
        this._innerHTML = "";
        this._text = null;
    }

    querySelector(selector) {
        const token = String(selector || "").trim().replace(/^\./, "");
        const walk = (node) => {
            for (const child of node.children) {
                if (String(child.className || "").split(/\s+/).includes(token)) return child;
                const found = walk(child);
                if (found) return found;
            }
            return null;
        };
        return walk(this);
    }

    querySelectorAll() {
        return [];
    }

    addEventListener(type, handler) {
        (this._listeners[type] = this._listeners[type] || []).push(handler);
    }
}

class StubButton extends StubElement {
    constructor(id) {
        super("button", id);
        this._listeners = {};
    }

    async click() {
        const event = { preventDefault: () => {}, stopPropagation: () => {} };
        await Promise.all((this._listeners.click || []).map((handler) => handler(event)));
    }
}

function load({ copiedTexts = [], toasts = [] } = {}) {
    const fields = {
        "ad-output": new StubElement("div", "ad-output"),
        "ad-check": new StubElement("div", "ad-check"),
    };
    const buttons = {
        "ad-output-copy": new StubButton("ad-output-copy"),
        "ad-check-copy": new StubButton("ad-check-copy"),
    };
    const elements = { ...fields, ...buttons };
    const context = {
        console,
        esc: (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
            "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
        }[char])),
        HTMLButtonElement: StubButton,
        HTMLElement: StubElement,
        S: {},
        window: {
            setTimeout: () => 1,
            clearTimeout: () => {},
            requestAnimationFrame: () => 1,
        },
        document: {
            getElementById: (id) => elements[id] || null,
            createElement: (tag) => new StubElement(tag),
            querySelector: () => null,
            querySelectorAll: () => [],
        },
        // 详情视图状态与滚动还原住在 app bundle，这套桩只关心复制按钮：
        // 两区照消息列表那样入视图状态，这里给最小实现让渲染车道跑完。
        normalizeTaskDetailViewState: (value) => (value && typeof value === "object" ? value : null),
        captureTaskDetailViewState: () => null,
        setElementScrollTop: () => {},
        U: { adOutput: fields["ad-output"], adAcceptance: fields["ad-check"] },
        copyTextToClipboard: async (text) => {
            copiedTexts.push(text);
            return true;
        },
        showToast: (toast) => toasts.push(toast),
    };
    vm.createContext(context);
    vm.runInContext(`${sliceReadableTextLane()}\n${DETAIL_CODE}`, context);
    vm.runInContext("bindTaskOutputCopyActions();", context);
    return { context, fields, buttons };
}

test("空态不画复制按钮，有正文才画回来", () => {
    const { context, fields, buttons } = load();

    vm.runInContext('renderFinalOutput(""); renderAcceptanceResult("");', context);
    assert.equal(fields["ad-output"].textContent, "暂无提交输出");
    assert.equal(fields["ad-check"].textContent, "暂无验收结果");
    assert.equal(buttons["ad-output-copy"].hidden, true, "提交输出为空时不该有复制按钮");
    assert.equal(buttons["ad-check-copy"].hidden, true, "验收结果为空时不该有复制按钮");

    vm.runInContext('renderFinalOutput("已交付 3 条链接"); renderAcceptanceResult("通过");', context);
    assert.equal(buttons["ad-output-copy"].hidden, false);
    assert.equal(buttons["ad-check-copy"].hidden, false);

    // 换节点：正文收回空态，按钮必须跟着摘回去。
    vm.runInContext('renderFinalOutput("");', context);
    assert.equal(buttons["ad-output-copy"].hidden, true);
    assert.equal(buttons["ad-check-copy"].hidden, false, "另一格仍有正文，不受影响");
});

test("复制按钮拿的是该区全部行的正文：判空与复制同一份读数", async () => {
    const copiedTexts = [];
    const toasts = [];
    const { context, fields, buttons } = load({ copiedTexts, toasts });

    vm.runInContext('renderFinalOutput("提交输出全文");', context);
    // 宿主文本里既有摘要行的预览也有展开正文（模板带换行缩进），这里只要求正文在里面；
    // 复制的精确口径由上一条 deepEqual 钉住。
    assert.match(fields["ad-output"].textContent, /提交输出全文/);
    await buttons["ad-output-copy"].click();
    assert.deepEqual(copiedTexts, ["提交输出全文"]);
    assert.deepEqual(toasts.map((toast) => toast.title), ["已复制"]);

    // 多条历史：复制口径是「全部行正文、新→旧、行间空一行」，不带时间与药丸。
    vm.runInContext(
        'renderFinalOutput("", [{ at: "2026-12-08T00:10:00+08:00", text: "第一版", submission_id: "a" },'
        + ' { at: "2026-12-08T00:30:00+08:00", text: "第二版", submission_id: "b" }]);',
        context,
    );
    copiedTexts.length = 0;
    await buttons["ad-output-copy"].click();
    assert.deepEqual(copiedTexts, ["第二版\n\n第一版"]);
});

test("别的车道把宿主改回纯文本时，那份复制记录失效并重新判空", () => {
    const { context, buttons } = load();
    vm.runInContext('renderFinalOutput("提交输出全文");', context);
    assert.equal(buttons["ad-output-copy"].hidden, false);

    // org_graph_tasks 的重置路径：直接写宿主 textContent，列表没了。
    vm.runInContext('U.adOutput.textContent = "暂无提交输出";', context);
    vm.runInContext("syncTaskOutputCopyButtons();", context);
    assert.equal(buttons["ad-output-copy"].hidden, true);
});

test("复制按钮只剩图标：CSS 不画边框也不画底，hidden 才真隐藏", () => {
    const rule = CSS_CODE.match(/\.task-output-copy\s*\{([^}]*)\}/);
    assert.ok(rule, "找不到 .task-output-copy 规则");
    const body = rule[1];
    assert.match(body, /border:\s*0/);
    assert.match(body, /background:\s*none/);
    assert.doesNotMatch(body, /1px solid/);
    assert.doesNotMatch(body, /border-color:/);

    const hover = CSS_CODE.match(/\.task-output-copy:hover\s*\{([^}]*)\}/);
    assert.ok(hover, "找不到 .task-output-copy:hover 规则");
    assert.match(hover[1], /background:\s*none/);
    assert.match(hover[1], /border:\s*0/);

    // .icon-btn 给的是 display:flex，会盖掉 UA 的 [hidden]{display:none}。
    const hidden = CSS_CODE.match(/\.task-output-copy\[hidden\]\s*\{([^}]*)\}/);
    assert.ok(hidden, "找不到 .task-output-copy[hidden] 规则");
    assert.match(hidden[1], /display:\s*none\s*!important/);
});
