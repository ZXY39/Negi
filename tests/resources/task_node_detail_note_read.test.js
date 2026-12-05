"use strict";

// 「读取记忆」面板必须印 note 正文：`reuse_args` 批量执行的结果是一层聚合信封，
// 不拆这一层时面板印的是信封本身（实盘 task:ca9156caec6a / node:0dff1c16ce11）。

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const FRONTEND = path.join(__dirname, "..", "..", "g3ku", "web", "frontend", "tasks");
const DETAIL_CODE = fs.readFileSync(path.join(FRONTEND, "node-detail.js"), "utf8");

function load() {
    const context = {
        console,
        document: { querySelector: () => null, querySelectorAll: () => [] },
        HTMLElement: class {},
        Element: class {},
        window: {},
    };
    vm.createContext(context);
    vm.runInContext(`${DETAIL_CODE}\nthis.__exports = { noteReadEntriesFromStep };`, context);
    return context.__exports;
}

const { noteReadEntriesFromStep } = load();

// vm 里造出来的数组与宿主原型不同源，deepEqual 会报"同结构但非同一引用"。
function refsOf(entries) {
    return JSON.parse(JSON.stringify(entries.map((entry) => entry.ref)));
}

function aggregate(items) {
    return JSON.stringify({
        ok: true,
        tool: "memory_note",
        executed: items.length,
        failed: items.filter((item) => item.ok === false).length,
        items,
    });
}

test("reuse batch envelope is unwrapped into one row per note", () => {
    const inner = JSON.stringify({
        notes: {
            note_play_code_animation_pipeline: "# AI 代码动画产线\n\n打开时机：要做代码动画。",
            n2d5e5: "TTS 配音多音字核验",
        },
        errors: { ndead1: "note not found" },
    });
    const entries = noteReadEntriesFromStep({
        tool_name: "memory_note",
        status: "success",
        arguments_text: '{"reuse_args": true}',
        output_text: aggregate([
            { index: 0, args_digest: "arg:f40f268f3718fb97", ok: true, result: inner },
        ]),
    });

    assert.equal(entries.length, 3);
    assert.deepEqual(refsOf(entries), [
        "note_play_code_animation_pipeline",
        "n2d5e5",
        "ndead1",
    ]);
    assert.equal(entries[0].title, "AI 代码动画产线");
    assert.equal(entries[0].body, "# AI 代码动画产线\n\n打开时机：要做代码动画。");
    assert.equal(entries[2].failed, true);
    assert.equal(entries[2].body, "note not found");
    // 信封自身的字段不许漏进任何一行正文。
    entries.forEach((entry) => {
        assert.equal(entry.body.includes("args_digest"), false);
        assert.equal(entry.body.includes('"executed"'), false);
    });
});

test("reuse batch items that carry a bare note body still become rows", () => {
    const entries = noteReadEntriesFromStep({
        tool_name: "memory_note",
        status: "success",
        arguments_text: '{"reuse_args": true}',
        output_text: aggregate([
            { index: 0, args_digest: "arg:a", ok: true, result: "# 单条 note\n\n正文。" },
            { index: 1, args_digest: "arg:b", ok: false, error: "Error: note read failed" },
        ]),
    });

    assert.equal(entries.length, 2);
    assert.equal(entries[0].body, "# 单条 note\n\n正文。");
    assert.equal(entries[0].title, "单条 note");
    assert.equal(entries[1].failed, true);
    assert.equal(entries[1].body, "Error: note read failed");
});

test("plain and {notes, errors} shapes are unchanged", () => {
    const single = noteReadEntriesFromStep({
        tool_name: "memory_note",
        status: "success",
        arguments_text: '{"ref": "note_play_wake_chain_heartbeat"}',
        output_text: "# 触发条件\n\n要把某条定时产线接上心跳。",
    });
    assert.equal(single.length, 1);
    assert.equal(single[0].ref, "note_play_wake_chain_heartbeat");
    assert.equal(single[0].title, "触发条件");

    const batch = noteReadEntriesFromStep({
        tool_name: "memory_note",
        status: "success",
        arguments_text: '{"refs": ["n2d5e5", "nfc4f2"]}',
        output_text: JSON.stringify({ notes: { n2d5e5: "甲", nfc4f2: "乙" }, errors: {} }),
    });
    assert.equal(batch.length, 2);
    assert.deepEqual(refsOf(batch), ["n2d5e5", "nfc4f2"]);
});

test("unparsable and truncated payloads still fall back to the output lane", () => {
    assert.equal(noteReadEntriesFromStep({
        tool_name: "memory_note",
        status: "success",
        output_text: '{"notes": {"n1": "正文"',
    }).length, 0);
    assert.equal(noteReadEntriesFromStep({ tool_name: "memory_note", output_text: "" }).length, 0);
});
