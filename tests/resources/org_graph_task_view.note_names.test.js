"use strict";

// 「读取记忆」列表把常驻块句柄换回 note 实名：面板展开时补全一次，同引用走缓存。

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FRONTEND = path.join(__dirname, "..", "..", "g3ku", "web", "frontend", "tasks");
const DETAIL_CODE = fs.readFileSync(path.join(FRONTEND, "node-detail.js"), "utf8");

class StubHTMLElement {
    constructor(label = "") {
        this.textContent = label;
        this.title = "";
        this.dataset = {};
    }
}

function buildRoot(spans, { sessionKey = "", onClosest = null } = {}) {
    const root = new StubHTMLElement();
    root.querySelectorAll = () => spans;
    root.closest = (selector) => {
        if (typeof onClosest === "function") return onClosest(selector);
        return sessionKey ? { dataset: { noteSessionKey: sessionKey } } : null;
    };
    return root;
}

function buildSpan(ref, title, label) {
    const span = new StubHTMLElement(label || `${ref}：${title}`);
    span.dataset.noteRef = ref;
    span.dataset.noteTitle = title;
    return span;
}

function load({ names = {}, onRequest = null } = {}) {
    const calls = [];
    const context = {
        console,
        document: { querySelector: () => null, querySelectorAll: () => [] },
        HTMLElement: StubHTMLElement,
        ApiClient: {
            resolveMemoryNoteNames(refs, options) {
                calls.push({ refs: [...refs], options });
                if (typeof onRequest === "function") return onRequest(refs, options);
                const resolved = {};
                refs.forEach((ref) => {
                    resolved[ref] = names[ref] || ref;
                });
                return Promise.resolve(resolved);
            },
        },
        window: {},
    };
    vm.createContext(context);
    vm.runInContext(`${DETAIL_CODE}\nthis.__exports = { hydrateNoteReadNames };`, context);
    return { hydrateNoteReadNames: context.__exports.hydrateNoteReadNames, calls };
}

function nextTick() {
    return new Promise((resolve) => setTimeout(resolve, 0));
}

test("handle-shaped refs resolve to the real note name once", async () => {
    const { hydrateNoteReadNames, calls } = load({ names: { nb3ca2: "note_play_dialogue_script" } });
    const span = buildSpan("nb3ca2", "角色间长时间模拟对话剧本生成");
    const root = buildRoot([span], { sessionKey: "web:ceo-4fe51d2cec54" });

    hydrateNoteReadNames(root);
    await nextTick();

    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0].refs, ["nb3ca2"]);
    assert.equal(calls[0].options.sessionKey, "web:ceo-4fe51d2cec54");
    assert.equal(span.textContent, "note_play_dialogue_script：角色间长时间模拟对话剧本生成");
    assert.equal(span.title, span.textContent);

    // 同一引用再展开一次：命中缓存，不再发请求。
    hydrateNoteReadNames(buildRoot([span], { sessionKey: "web:ceo-4fe51d2cec54" }));
    await nextTick();
    assert.equal(calls.length, 1);
});

test("real note names skip resolution and unresolved handles keep the token", async () => {
    const { hydrateNoteReadNames, calls } = load({ names: {} });
    const named = buildSpan("note_play_a", "标题一");
    const unresolved = buildSpan("n00000", "另一份");
    hydrateNoteReadNames(buildRoot([named, unresolved]));

    await nextTick();

    assert.equal(calls.length, 1);
    assert.deepEqual(calls[0].refs, ["n00000"]);
    // 已经是实名的行原样保留，不再请求。
    assert.equal(named.textContent, "note_play_a：标题一");
    // 解析不出的句柄保留令牌，不编造名字。
    assert.equal(unresolved.textContent, "n00000：另一份");
});

test("nodes without a session anchor resolve in the default memory scope", async () => {
    const { hydrateNoteReadNames, calls } = load({ names: { nb3ca2: "note_play_dialogue_script" } });
    const span = buildSpan("nb3ca2", "角色间长时间模拟对话剧本生成");

    hydrateNoteReadNames(buildRoot([span], { sessionKey: "" }));
    await nextTick();

    assert.equal(calls.length, 1);
    assert.equal(calls[0].options.sessionKey, "");
    assert.equal(span.textContent, "note_play_dialogue_script：角色间长时间模拟对话剧本生成");
});