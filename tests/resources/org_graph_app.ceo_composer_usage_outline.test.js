const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { readFrontendSources } = require("./support/frontend_sources.js");

const APP_PATH = "g3ku/web/frontend/org_graph_app.js";
// Windows 上经 autocrlf 检出为 CRLF；断言按 LF 匹配，读入后统一归一化行尾。
const APP_CODE = readFrontendSources(["app"]).join("\n").replace(/\r\n/g, "\n");
const APP_CSS = fs.readFileSync("g3ku/web/frontend/org_graph.css", "utf8").replace(/\r\n/g, "\n");
const APP_HTML = fs.readFileSync("g3ku/web/frontend/org_graph.html", "utf8").replace(/\r\n/g, "\n");

class StubElement {}
class StubHTMLElement extends StubElement {
    constructor() {
        super();
        this.hidden = false;
        this.disabled = false;
        this.value = "";
        this.textContent = "";
        this.className = "";
        this.dataset = {};
        this.style = {
            setProperty(name, value) {
                this[name] = String(value);
            },
            removeProperty(name) {
                delete this[name];
            },
        };
        this.attributes = {};
        this.classList = {
            add: (...tokens) => {
                const classes = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                tokens.forEach((token) => classes.add(token));
                this.className = [...classes].join(" ");
            },
            remove: (...tokens) => {
                const classes = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                tokens.forEach((token) => classes.delete(token));
                this.className = [...classes].join(" ");
            },
            contains: (token) => String(this.className || "").split(/\s+/).includes(token),
            toggle: (token, force) => {
                const classes = new Set(String(this.className || "").split(/\s+/).filter(Boolean));
                const shouldAdd = force == null ? !classes.has(token) : !!force;
                if (shouldAdd) classes.add(token);
                else classes.delete(token);
                this.className = [...classes].join(" ");
                return shouldAdd;
            },
        };
    }
    addEventListener() {}
    setAttribute(name, value) {
        this.attributes[name] = String(value);
    }
    getBoundingClientRect() {
        return { width: 420, height: 84 };
    }
}
class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubSVGElement extends StubHTMLElement {}
class StubSVGPathElement extends StubHTMLElement {
    constructor() {
        super();
        this.totalLength = 400;
    }
    getTotalLength() {
        return this.totalLength;
    }
}

class StubDocument {
    getElementById() {
        return null;
    }
    querySelector() {
        return null;
    }
    querySelectorAll() {
        return [];
    }
    addEventListener() {}
}

function loadApp() {
    const context = {
        console,
        setTimeout,
        clearTimeout,
        setInterval,
        clearInterval,
        queueMicrotask,
        navigator: { clipboard: { writeText: async () => {} } },
        location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
        localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
        document: new StubDocument(),
        window: {},
        Element: StubElement,
        HTMLElement: StubHTMLElement,
        HTMLButtonElement: StubHTMLButtonElement,
        HTMLInputElement: StubHTMLInputElement,
        HTMLTextAreaElement: StubHTMLTextAreaElement,
        SVGElement: StubSVGElement,
        SVGPathElement: StubSVGPathElement,
        URLSearchParams,
        URL,
        AbortController,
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
            S,
            U,
            refreshCeoComposerUsageEstimate,
            activeCeoRuntimeUsageEstimate,
            buildCeoComposerPreflightEntries,
            syncCeoComposerUsageOutline,
            applyCeoState,
            setCeoSessionSnapshotCache,
            setCeoComposerUsageEstimate,
            restoreCeoComposerUsageForSession,
            scheduleCeoComposerUsageAutoRefresh,
        };`,
        context
    );
    context.__testExports.__context = context;
    return context.__testExports;
}

test("composer preflight entries include queued follow-ups plus current draft", () => {
    const { buildCeoComposerPreflightEntries, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoQueuedFollowUps = {
        "web:test": [
            { id: "q1", text: "queued-1", uploads: [] },
            { id: "q2", text: "queued-2", uploads: [{ name: "a.txt", path: "/tmp/a.txt", kind: "file", size: 12 }] },
        ],
    };
    S.ceoUploads = [{ name: "draft.txt", path: "/tmp/draft.txt", kind: "file", size: 18 }];
    U.ceoInput = new StubHTMLTextAreaElement();
    U.ceoInput.value = "draft-now";

    const entries = buildCeoComposerPreflightEntries("web:test");

    assert.deepEqual(
        entries.map((item) => [item.text, (item.uploads || []).length]),
        [["queued-1", 0], ["queued-2", 1], ["draft-now", 1]]
    );
});

test("idle session renders the brain neutral grey while keeping the reading", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.52,
        estimated_total_tokens: 16640,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"], "var(--text-muted)");
    // 灰的是颜色，不是仪表：填充高度与无障碍读数都还在。
    assert.equal(U.ceoComposerUsageBrainFill.style.height, "52%");
    assert.match(String(U.ceoComposerUsageBrain.attributes["aria-label"]), /16640\/32000/);

    // 回合起跑即恢复占用色。
    S.ceoTurnActive = true;
    syncCeoComposerUsageOutline();
    assert.match(String(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"] || ""), /^hsl\(/);
    S.ceoTurnActive = false;

    // 回合外的手动压缩也算「正在进行」。
    S.ceoContextCompression["web:test"] = { status: "running", pollId: null, pollFails: 0 };
    syncCeoComposerUsageOutline();
    assert.match(String(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"] || ""), /^hsl\(/);
});

test("idle session renders the brain neutral grey while keeping the reading", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.52,
        estimated_total_tokens: 16640,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"], "var(--text-muted)");
    // 灰的是颜色，不是仪表：填充高度与无障碍读数都还在。
    assert.equal(U.ceoComposerUsageBrainFill.style.height, "52%");
    assert.match(String(U.ceoComposerUsageBrain.attributes["aria-label"]), /16640\/32000/);

    // 回合起跑即恢复占用色。
    S.ceoTurnActive = true;
    syncCeoComposerUsageOutline();
    assert.match(String(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"] || ""), /^hsl\(/);
});

test("composer usage brain maps ratio into progressive icon fill", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.25,
        estimated_total_tokens: 8000,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-active"), true);
    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-pending"), false);
    assert.equal(U.ceoComposerUsageBrain.dataset.usageState, "active");
    assert.equal(U.ceoComposerUsageBrain.attributes["aria-label"], "openai:gpt-5.2 · 8000/32000 TOKEN");
    assert.match(String(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"] || ""), /^hsl\(/);
    assert.equal(U.ceoComposerUsageBrainFill.style.height, "25%");
});

test("composer usage brain clamps overflow state to a full fill", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 1.42,
        estimated_total_tokens: 45500,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
        would_exceed_context_window: true,
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoComposerUsageBrain.dataset.usageState, "overflow");
    assert.equal(U.ceoComposerUsageBrainFill.style.height, "100%");
});

test("tiny ratio still renders a visible minimum token fill", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.002,
        estimated_total_tokens: 64,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    const visibleHeight = Number.parseFloat(String(U.ceoComposerUsageBrainFill.style.height || "0"));
    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-pending"), false);
    assert.ok(visibleHeight >= 6);
    assert.ok(visibleHeight < 100);
});

test("brain stays empty when no exact next-request estimate is available", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    S.ceoComposerUsageEstimate = null;
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-active"), false);
    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-pending"), false);
    assert.equal(U.ceoComposerUsageBrain.attributes["aria-label"], "等待 Leader 上下文预估");
});

test("active turn stays empty before runtime next-request snapshot arrives", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = null;
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-active"), false);
    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-pending"), false);
    assert.equal(U.ceoComposerUsageBrain.attributes["aria-label"], "等待 Leader 上下文预估");
    assert.equal(U.ceoComposerUsageBrainFill.style.height, "0%");
});

test("running state transition does not show fallback outline before runtime estimate arrives", () => {
    const { applyCeoState, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    S.ceoComposerUsageEstimate = null;
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();

    applyCeoState({ status: "running", is_running: true }, { source: "user", turn_id: "turn-1" });

    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-active"), false);
    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-pending"), false);
    assert.equal(U.ceoComposerUsageBrain.attributes["aria-label"], "等待 Leader 上下文预估");
});

test("turn leaving the runtime lane re-reads the idle estimate even when a retained reading exists", async () => {
    const { S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    S.ceoUploads = [];
    S.ceoSessions = [{ session_id: "web:test", message_count: 8 }];
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.75,
        estimated_total_tokens: 150000,
        context_window_tokens: 200000,
        provider_model: "alpha",
    };
    U.ceoInput = new StubHTMLTextAreaElement();
    U.ceoInput.value = "";
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    let calls = 0;
    __context.ApiClient = {
        estimateCeoComposerPreflight: async () => {
            calls += 1;
            return {
                estimated_total_tokens: 42000,
                context_window_tokens: 200000,
                ratio: 0.21,
                provider_model: "alpha",
            };
        },
    };

    __context.setCeoSessionSnapshotCache("web:test", {
        messages: [{ role: "user", content: "hello" }],
        inflight_turn: {
            status: "running",
            frontdoor_token_preflight_diagnostics: {
                final_request_tokens: 42000,
                max_context_tokens: 200000,
                provider_model: "alpha",
            },
        },
    });
    __context.setCeoSessionSnapshotCache("web:test", { inflight_turn: null });

    // 回合落回空闲：runtime 读数随 inflight 离场，空闲车道必须按新基线重估，
    // 否则图标退回回合前的旧水位，只有刷新页面才纠正。
    await new Promise((resolve) => setTimeout(resolve, 800));

    assert.equal(calls, 1);
    assert.equal(S.ceoComposerUsageEstimate?.estimated_total_tokens, 42000);
    assert.equal(U.ceoComposerUsageBrainFill.style.height, "21%");
});

test("estimate mode renders a dedicated brain control instead of textarea outline css", () => {
    assert.equal(
        APP_CSS.includes(".ceo-composer-outline-shell"),
        false
    );
    assert.equal(
        APP_CSS.includes(".ceo-context-usage-brain"),
        true
    );
});

test("brain icon renders before attach button in composer html", () => {
    const brainIndex = APP_HTML.indexOf('id="ceo-context-usage-brain"');
    const attachIndex = APP_HTML.indexOf('id="ceo-attach-btn"');
    assert.ok(brainIndex >= 0);
    assert.ok(attachIndex >= 0);
    assert.ok(brainIndex < attachIndex);
});

test("brain icon uses actual lucide brain markup in composer html", () => {
    const brainStart = APP_HTML.indexOf('id="ceo-context-usage-brain"');
    const attachStart = APP_HTML.indexOf('id="ceo-attach-btn"');
    const section = brainStart >= 0 && attachStart > brainStart
        ? APP_HTML.slice(brainStart, attachStart)
        : "";
    assert.ok(section.includes('data-lucide="brain"'));
    assert.equal(section.includes("ceo-context-usage-brain-svg"), false);
    assert.ok(section.includes('id="ceo-context-usage-brain-base"'));
    assert.ok(section.includes('ceo-context-usage-brain-iconbox'));
    // 用量层不再复制一份字形：它是被轮廓裁出的实心水体，脑只画一次
    assert.equal((section.match(/data-lucide="brain"/g) || []).length, 1);
    assert.ok(section.includes('<span class="ceo-context-usage-brain-fill-inner"></span>'));
});

test("brain icon no longer uses framed button shell styling", () => {
    assert.equal(
        APP_CSS.includes(".ceo-attach-btn,\n.ceo-context-usage-brain {"),
        false
    );
    assert.equal(
        APP_CSS.includes("background: color-mix(in srgb, var(--bg-app) 82%, var(--bg-panel) 18%);"),
        true
    );
});

test("leading group vertically centers brain with attach button", () => {
    assert.equal(
        APP_CSS.includes(".ceo-input-leading-group {\n    display: inline-flex;\n    align-items: center;"),
        true
    );
});

test("brain icon uses same alignment slot size as attach button", () => {
    const brainBlock = /\.ceo-context-usage-brain \{([\s\S]*?)\n\}/.exec(APP_CSS)?.[1] || "";
    assert.equal(
        brainBlock.includes("\n    width: var(--ceo-input-leading-size);"),
        true
    );
    assert.equal(
        brainBlock.includes("\n    height: var(--ceo-input-leading-size);"),
        true
    );
    assert.equal(
        brainBlock.includes("\n    top: 2px;"),
        false
    );
});

test("brain icon uses crisp native lucide sizing", () => {
    assert.equal(
        APP_CSS.includes(".ceo-context-usage-brain-iconbox {\n    position: relative;\n    width: 24px;\n    height: 24px;"),
        true
    );
    assert.equal(
        APP_CSS.includes(".ceo-context-usage-brain-layer > svg {\n    width: 24px;\n    height: 24px;"),
        true
    );
});

test("usage layer paints a solid water level masked by the brain outline", () => {
    const innerBlock = /\.ceo-context-usage-brain-fill-inner \{([\s\S]*?)\n\}/.exec(APP_CSS)?.[1] || "";
    assert.ok(innerBlock.length > 0, "fill-inner rule is gone");
    // 水体是实心色块，不是第二份描边字形
    assert.ok(innerBlock.includes("background: currentColor;"));
    assert.equal(innerBlock.includes("data-lucide"), false);
    // 容器是脑的闭合轮廓：路径以 Z 收尾，且贴底对齐，液面才是平的
    for (const prop of ["-webkit-mask", "mask"]) {
        const line = new RegExp(`${prop}: ([^;]+);`).exec(innerBlock)?.[1] || "";
        assert.ok(line.includes("data:image/svg+xml"), `${prop} lost the silhouette mask`);
        assert.ok(/Z'%20/.test(line) || line.includes("Z'"), `${prop} mask is not a closed path`);
        assert.ok(line.includes("center bottom / 24px 24px no-repeat"), `${prop} mask is not bottom-anchored`);
    }
});

test("brain icon avoids blur-inducing svg drop shadows", () => {
    assert.equal(
        APP_CSS.includes(".ceo-context-usage-brain-base > svg {\n    filter: drop-shadow"),
        false
    );
    assert.equal(
        APP_CSS.includes("filter: drop-shadow(0 0 10px"),
        false
    );
});

test("brain outline stays whole and paints above the water", () => {
    const layerBlock = /\.ceo-context-usage-brain-layer \{([\s\S]*?)\n\}/.exec(APP_CSS)?.[1] || "";
    const baseBlock = /\.ceo-context-usage-brain-base \{([\s\S]*?)\n\}/.exec(APP_CSS)?.[1] || "";
    assert.equal(
        APP_CSS.includes(".ceo-context-usage-brain-base {\n    position: absolute;\n    top: 0;\n    align-items: flex-start;"),
        true
    );
    assert.equal(
        APP_CSS.includes(".ceo-context-usage-brain-fill {\n    position: absolute;\n    left: 0;\n    bottom: 0;\n    display: flex;\n    align-items: flex-end;"),
        true
    );
    assert.equal(
        APP_CSS.includes(".ceo-context-usage-brain-layer {\n    position: absolute;\n    left: 0;\n    width: 100%;"),
        true
    );
    assert.equal(
        layerBlock.includes("inset: 0;"),
        false
    );
    // 描边整圈常驻：基准层不再被液面裁短，且必须盖在水体（默认 z-index 1）之上
    assert.ok(baseBlock.includes("z-index: 2;"), "brain outline is no longer above the water layer");
    assert.equal(/\.ceo-context-usage-brain-base \{[^}]*\n\s*height:/.test(APP_CSS), false);
    assert.equal(APP_CODE.includes("base.style.height"), false);
    assert.equal(APP_CODE.includes("ceoComposerUsageBrainBase"), false);
});

test("brain icon color transitions continuously from green to red", () => {
    const { syncCeoComposerUsageOutline, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();

    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0,
        estimated_total_tokens: 0,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    syncCeoComposerUsageOutline();
    const lowColor = String(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"] || "");

    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.55,
        estimated_total_tokens: 17600,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    syncCeoComposerUsageOutline();
    const midColor = String(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"] || "");

    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 1,
        estimated_total_tokens: 32000,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    syncCeoComposerUsageOutline();
    const highColor = String(U.ceoComposerUsageBrain.style["--ceo-context-usage-color"] || "");

    assert.notEqual(lowColor, midColor);
    assert.notEqual(midColor, highColor);
    assert.match(lowColor, /^hsl\(/);
    assert.match(midColor, /^hsl\(/);
    assert.match(highColor, /^hsl\(/);
});

test("brain icon no longer hardcodes warning and overflow colors in css", () => {
    assert.equal(
        APP_CSS.includes('.ceo-context-usage-brain[data-usage-state="warning"]'),
        false
    );
    assert.equal(
        APP_CSS.includes('.ceo-context-usage-brain[data-usage-state="overflow"]'),
        false
    );
});

test("active turn keeps the last token reading until runtime usage refreshes it", async () => {
    const { refreshCeoComposerUsageEstimate, S, U } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.52,
        estimated_total_tokens: 16640,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    S.ceoUploads = [];
    U.ceoInput = new StubHTMLTextAreaElement();
    U.ceoInput.value = "";

    const result = await refreshCeoComposerUsageEstimate();

    // 回合刚起跑、runtime usage 还没到货：读数必须原地保持，不能归零成「等待 Leader 上下文预估」。
    assert.equal(result?.estimated_total_tokens, 16640);
    assert.equal(S.ceoComposerUsageEstimate?.estimated_total_tokens, 16640);

    // runtime usage 一到，立刻压过这份旧读数。
    S.ceoSnapshotCache = {
        "web:test": {
            session_id: "web:test",
            messages: [],
            inflight_turn: {
                status: "running",
                frontdoor_token_preflight_diagnostics: {
                    final_request_tokens: 24000,
                    max_context_tokens: 32000,
                    provider_model: "openai:gpt-5.2",
                },
            },
        },
    };
    const refreshed = await refreshCeoComposerUsageEstimate();
    assert.equal(refreshed?.estimated_total_tokens, 24000);
});

test("active turn never falls back to pinned sent entries for context usage", async () => {
    const { refreshCeoComposerUsageEstimate, S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = null;
    S.ceoComposerUsagePinnedEntries = {
        session_id: "web:test",
        entries: [{ text: "already-sent", uploads: [] }],
    };
    S.ceoUploads = [];
    U.ceoInput = new StubHTMLTextAreaElement();
    U.ceoInput.value = "";
    let callCount = 0;
    __context.ApiClient = {
        estimateCeoComposerPreflight: async () => {
            callCount += 1;
            return {
            estimated_total_tokens: 12000,
            context_window_tokens: 32000,
            ratio: 0.375,
            provider_model: "openai:gpt-5.2",
            trigger_tokens: 25600,
            would_trigger_token_compression: false,
            would_exceed_context_window: false,
            missing_context_window: false,
            };
        },
    };

    const result = await refreshCeoComposerUsageEstimate();

    assert.equal(result, null);
    assert.equal(callCount, 0);
    assert.equal(S.ceoComposerUsageEstimate, null);
});

test("active turn never guesses from inflight user message without runtime request diagnostics", async () => {
    const { refreshCeoComposerUsageEstimate, S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = null;
    S.ceoComposerUsagePinnedEntries = null;
    S.ceoSnapshotCache = {
        "web:test": {
            session_id: "web:test",
            inflight_turn: {
                status: "running",
                user_message: {
                    content: "snapshot-user",
                    attachments: [{ name: "note.txt", path: "/tmp/note.txt", kind: "file", size: 22 }],
                },
            },
        },
    };
    S.ceoUploads = [];
    U.ceoInput = new StubHTMLTextAreaElement();
    U.ceoInput.value = "";
    let callCount = 0;
    __context.ApiClient = {
        estimateCeoComposerPreflight: async () => {
            callCount += 1;
            return {
            estimated_total_tokens: 15000,
            context_window_tokens: 32000,
            ratio: 0.46875,
            provider_model: "openai:gpt-5.2",
            trigger_tokens: 25600,
            would_trigger_token_compression: false,
            would_exceed_context_window: false,
            missing_context_window: false,
            };
        },
    };

    const result = await refreshCeoComposerUsageEstimate();

    assert.equal(result, null);
    assert.equal(callCount, 0);
    assert.equal(S.ceoComposerUsageEstimate, null);
});

test("snapshot refresh does not force another composer estimate once token mode is active", () => {
    const { S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.4,
        estimated_total_tokens: 12800,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    U.ceoCompressionActions = new StubHTMLElement();
    U.ceoCompressionPause = new StubHTMLButtonElement();
    let scheduled = 0;
    __context.scheduleCeoComposerUsageRefresh = () => {
        scheduled += 1;
    };

    __context.setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            user_message: { content: "hello" },
        },
    });

    assert.equal(scheduled, 0);
});

test("snapshot cache writes for another session never enqueue a composer preflight", () => {
    const { S, __context } = loadApp();
    S.activeSessionId = "web:here";
    let scheduled = 0;
    __context.scheduleCeoComposerUsageRefresh = () => {
        scheduled += 1;
    };

    __context.setCeoSessionSnapshotCache("web:elsewhere", {
        messages: [{ role: "assistant", content: "hi", turn_id: "t1" }],
    });

    // 别处的帧算出来的不是这块屏上的读数，排了就是白付一发 2–4 秒的预检。
    assert.equal(scheduled, 0);
});

test("a readingless preflight backs off instead of refiring on every frame", async () => {
    const { S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    S.ceoComposerUsageEstimate = null;
    S.ceoSessions = [{ session_id: "web:test", message_count: 5 }];
    U.ceoInput = new StubHTMLTextAreaElement();
    U.ceoInput.value = "";
    let callCount = 0;
    __context.ApiClient = {
        estimateCeoComposerPreflight: async () => {
            callCount += 1;
            // 模型没配上下文窗口：归一化会丢掉这份读数，"有读数吗"因此永远为假。
            return {
                estimated_total_tokens: 12000,
                context_window_tokens: 0,
                provider_model: "openai:gpt-5.2",
                missing_context_window: true,
            };
        },
    };

    __context.scheduleCeoComposerUsageAutoRefresh("web:test", { immediate: true });
    await new Promise((resolve) => setTimeout(resolve, 30));
    assert.equal(callCount, 1);
    assert.equal(S.ceoComposerUsageEstimate, null);

    for (let index = 0; index < 4; index += 1) {
        __context.setCeoSessionSnapshotCache("web:test", {
            messages: [{ role: "user", content: `m${index}` }],
        });
        __context.scheduleCeoComposerUsageAutoRefresh("web:test", { immediate: true });
        await new Promise((resolve) => setTimeout(resolve, 10));
    }

    // 帧不是刷新理由：同一个会话 30 秒内只付一发。
    assert.equal(callCount, 1);
});

test("switching sessions repaints the remembered reading before the refresh lands", () => {
    const { S, U, __context } = loadApp();
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    S.ceoTurnActive = false;

    S.activeSessionId = "web:a";
    __context.setCeoComposerUsageEstimate("web:a", {
        estimated_total_tokens: 21000,
        context_window_tokens: 64000,
        provider_model: "openai:gpt-5.2",
    });
    assert.equal(U.ceoComposerUsageBrain.dataset.usageState, "active");

    S.activeSessionId = "web:b";
    __context.restoreCeoComposerUsageForSession("web:b");
    assert.equal(S.ceoComposerUsageEstimate, null);
    assert.equal(U.ceoComposerUsageBrain.dataset.usageState, "idle");

    S.activeSessionId = "web:a";
    __context.restoreCeoComposerUsageForSession("web:a");
    assert.equal(S.ceoComposerUsageEstimate.session_id, "web:a");
    assert.equal(U.ceoComposerUsageBrain.dataset.usageState, "active");
});

test("active turn does not enqueue composer-preflight refreshes while runtime request size is unavailable", async () => {
    const { S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = null;
    S.ceoComposerUsagePinnedEntries = {
        session_id: "web:test",
        entries: [{ text: "already-sent", uploads: [] }],
    };
    U.ceoInput = new StubHTMLTextAreaElement();
    U.ceoInput.value = "";
    let callCount = 0;
    __context.ApiClient = {
        estimateCeoComposerPreflight: async () => {
            callCount += 1;
            await new Promise((resolve) => setTimeout(resolve, 20));
            return {
                estimated_total_tokens: 11000,
                context_window_tokens: 32000,
                ratio: 0.34375,
                provider_model: "openai:gpt-5.2",
                trigger_tokens: 25600,
                would_trigger_token_compression: false,
                would_exceed_context_window: false,
                missing_context_window: false,
            };
        },
    };

    __context.scheduleCeoComposerUsageRefresh({ immediate: true });
    await new Promise((resolve) => setTimeout(resolve, 5));
    __context.scheduleCeoComposerUsageRefresh({ immediate: true });
    await new Promise((resolve) => setTimeout(resolve, 5));
    __context.scheduleCeoComposerUsageRefresh({ immediate: true });
    await new Promise((resolve) => setTimeout(resolve, 80));

    assert.equal(callCount, 0);
    assert.equal(S.ceoComposerUsageEstimate, null);
});

test("send button model badge shows the served config and model as soon as a running hop reports it", () => {
    const { S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.modelCatalog = {
        catalog: [{ key: "glm-fast", name: "智谱快线", provider_model: "zhipu:glm-5.2-2", enabled: true }],
        roles: { ceo: ["glm-fast"] },
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    U.ceoModelLiveBadge = new StubHTMLElement();

    __context.setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            frontdoor_token_preflight_diagnostics: {
                final_request_tokens: 21000,
                max_context_tokens: 240000,
                provider_model: "deepseek:flash-3",
                observed_input_truth: { provider_model: "glm-5.2-2" },
            },
        },
    });

    assert.equal(U.ceoModelLiveBadge.hidden, false);
    assert.equal(U.ceoModelLiveBadge.textContent, "智谱快线:glm-5.2-2");
    assert.match(String(U.ceoModelLiveBadge.attributes.title || ""), /当前运行配置.*智谱快线:glm-5\.2-2/);
});

test("send button model badge drops the protocol prefix and keeps the resolved binding's config name", () => {
    const { S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.modelCatalog = {
        catalog: [
            { key: "glm-a", name: "智谱 A", provider_model: "zhipu:glm-5.2-2", enabled: true },
            { key: "glm-b", name: "智谱 B", provider_model: "zhipu:glm-5.2-2", enabled: true },
        ],
        roles: { ceo: ["glm-a", "glm-b"] },
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    U.ceoModelLiveBadge = new StubHTMLElement();

    __context.setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            frontdoor_token_preflight_diagnostics: {
                final_request_tokens: 21000,
                max_context_tokens: 240000,
                provider_model: "deepseek:flash-3",
                resolved_model_key: "glm-b",
                observed_input_truth: { provider_model: "zhipu:glm-5.2-2" },
            },
        },
    });

    assert.equal(U.ceoModelLiveBadge.textContent, "智谱 B:glm-5.2-2");
});

test("send button model badge follows the serving config after a chain downgrade", () => {
    const { S, U, __context } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.modelCatalog = {
        catalog: [
            { key: "alpha", name: "Alpha 配置", provider_model: "openai:a", enabled: true },
            { key: "beta", name: "Beta 配置", provider_model: "zhipu:b", enabled: true },
        ],
        roles: { ceo: ["alpha", "beta"] },
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    U.ceoModelLiveBadge = new StubHTMLElement();

    __context.setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            frontdoor_token_preflight_diagnostics: {
                final_request_tokens: 21000,
                max_context_tokens: 240000,
                provider_model: "openai:a",
                resolved_model_key: "alpha",
                // 429 降档：预检选的是 alpha，实际服务的是链上的 beta。
                observed_input_truth: { provider_model: "zhipu:b" },
            },
        },
    });

    assert.equal(U.ceoModelLiveBadge.textContent, "Beta 配置:b");
});

test("send button model badge shows the next-send config and model while idle", () => {
    const { S, U, syncCeoComposerUsageOutline } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    S.ceoSnapshotCache = {};
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.4,
        estimated_total_tokens: 12800,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    S.modelCatalog = {
        catalog: [{ key: "openai-main", name: "OpenAI 配置", provider_model: "openai:gpt-5.2", enabled: true }],
        roles: { ceo: ["openai-main"] },
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    U.ceoModelLiveBadge = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoModelLiveBadge.hidden, false);
    assert.equal(U.ceoModelLiveBadge.textContent, "OpenAI 配置:gpt-5.2");
    assert.match(String(U.ceoModelLiveBadge.attributes.title || ""), /下次发送将使用.*OpenAI 配置:gpt-5\.2/);
});

test("send button model badge falls back to the chain head before any estimate exists", () => {
    const { S, U, syncCeoComposerUsageOutline } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    S.ceoSnapshotCache = {};
    S.ceoComposerUsageEstimate = null;
    S.modelCatalog = {
        catalog: [{ key: "alpha", name: "Alpha 配置", provider_model: "openai:a", enabled: true }],
        roles: { ceo: ["alpha"] },
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    U.ceoModelLiveBadge = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoModelLiveBadge.hidden, false);
    assert.equal(U.ceoModelLiveBadge.textContent, "Alpha 配置:a");
});

test("send button model badge hides when neither a running nor a next-send model is known", () => {
    const { S, U, syncCeoComposerUsageOutline } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = false;
    S.ceoSnapshotCache = {};
    S.ceoComposerUsageEstimate = null;
    S.modelCatalog = { catalog: [], roles: { ceo: [] } };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    U.ceoModelLiveBadge = new StubHTMLElement();

    syncCeoComposerUsageOutline();

    assert.equal(U.ceoModelLiveBadge.hidden, true);
    assert.equal(U.ceoModelLiveBadge.textContent, "");
});

test("send cluster places the model badge left of the send button", () => {
    const clusterIndex = APP_HTML.indexOf('class="ceo-send-cluster"');
    const badgeIndex = APP_HTML.indexOf('id="ceo-model-live-badge"');
    const sendIndex = APP_HTML.indexOf('id="ceo-send-btn"');
    assert.ok(clusterIndex >= 0);
    assert.ok(badgeIndex > clusterIndex);
    assert.ok(sendIndex > badgeIndex);
    assert.ok(APP_CSS.includes(".ceo-send-cluster {"));
    assert.equal(/#ceo-send-btn \{\n    position: absolute;/.test(APP_CSS), false);
});

test("model badge is bare text with no pill frame", () => {
    const badgeCss = APP_CSS.match(/\.ceo-model-live-badge \{[^}]*\}/)?.[0] || "";
    assert.ok(badgeCss);
    for (const pillPart of ["border:", "border-radius:", "background:", "padding:"]) {
        assert.equal(badgeCss.includes(pillPart), false, pillPart);
    }
});

test("model panel puts the model badge on the token line, right aligned", () => {
    const usageTextIndex = APP_HTML.indexOf('id="ceo-model-mode-usage-text"');
    const badgeIndex = APP_HTML.indexOf('id="ceo-model-mode-badge"');
    const optionsIndex = APP_HTML.indexOf('id="ceo-model-mode-chain"');
    assert.ok(usageTextIndex >= 0);
    assert.ok(badgeIndex > usageTextIndex);
    assert.ok(optionsIndex > badgeIndex);
    assert.equal(APP_HTML.includes("ceo-model-mode-headline"), false);
    assert.ok(APP_CSS.includes(".ceo-model-mode-meter-row {"));
    assert.ok(APP_CSS.includes(".ceo-model-mode-meter-row > .ceo-model-mode-badge {\n    margin-left: auto;"));
});

test("active turn prefers runtime next-request snapshot over stale composer estimate and refreshes immediately", () => {
    const { S, U, __context, activeCeoRuntimeUsageEstimate } = loadApp();
    S.activeSessionId = "web:test";
    S.ceoTurnActive = true;
    S.ceoComposerUsageEstimate = {
        session_id: "web:test",
        ratio: 0.25,
        estimated_total_tokens: 8000,
        context_window_tokens: 32000,
        provider_model: "openai:gpt-5.2",
    };
    U.ceoComposerUsageBrain = new StubHTMLElement();
    U.ceoComposerUsageBrainFill = new StubHTMLElement();
    U.ceoCompressionActions = new StubHTMLElement();
    U.ceoCompressionPause = new StubHTMLButtonElement();

    __context.setCeoSessionSnapshotCache("web:test", {
        inflight_turn: {
            status: "running",
            user_message: { content: "hello" },
            frontdoor_token_preflight_diagnostics: {
                final_request_tokens: 21000,
                max_context_tokens: 64000,
                trigger_tokens: 48640,
                effective_trigger_tokens: 48640,
                provider_model: "openai:gpt-5.4",
                estimate_source: "usage_plus_delta",
                effective_input_tokens: 20313,
            },
            actual_request_message_count: 12,
        },
    });

    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-active"), true);
    assert.equal(U.ceoComposerUsageBrain.classList.contains("is-pending"), false);
    assert.match(U.ceoComposerUsageBrain.attributes["aria-label"], /openai:gpt-5\.4/);
    assert.match(U.ceoComposerUsageBrain.attributes["aria-label"], /21000\/64000 TOKEN/);
    assert.equal(U.ceoComposerUsageBrain.dataset.usageState, "active");
    const runtimeEstimate = activeCeoRuntimeUsageEstimate("web:test");
    assert.equal(runtimeEstimate.estimate_source, "usage_plus_delta");
    assert.equal(runtimeEstimate.effective_input_tokens, 20313);
});
