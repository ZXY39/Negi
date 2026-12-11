"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE_PATH = path.join(
    __dirname,
    "..",
    "..",
    "g3ku",
    "web",
    "frontend",
    "ceo",
    "tool-rail-view.js",
);
const SOURCE = fs.readFileSync(SOURCE_PATH, "utf8");

function loadModel() {
    const context = { console };
    context.window = context;
    vm.createContext(context);
    vm.runInContext(
        `
        function traceTurnRoundKey(round) { return \`turn:\${String(round?.seq ?? "").trim()}\`; }
        function buildExecutionRoundToolKey(round, step, toolIndex) {
            const roundKey = String(round?.round_id || "round");
            const stepKey = String(step?.tool_call_id || toolIndex);
            return \`\${roundKey}:tool:\${stepKey}\`;
        }
        ${SOURCE}
        this.__testExports = { ceoToolRailBuildModel, ceoToolRailCallKey, ceoToolRailToolIdentity };
        `,
        context,
    );
    return context.__testExports;
}

test("keyed 模型按规范化 call id 复用工具并拒绝重复身份", () => {
    const { ceoToolRailBuildModel, ceoToolRailCallKey } = loadModel();
    const model = ceoToolRailBuildModel([
        {
            traceKey: "turn:1",
            turnText: "",
            rounds: [
                {
                    seq: 1,
                    tools: [
                        { tool_call_id: "call-a", tool_name: "exec" },
                        { tool_call_id: "call-b|fc-b", tool_name: "filesystem" },
                    ],
                },
            ],
        },
    ]);

    assert.equal(ceoToolRailCallKey("call-b|fc-b"), "call-b");
    assert.equal(model.length, 1);
    assert.equal(model[0].open, true);
    assert.equal(JSON.stringify(model[0].rounds[0].tools.map((tool) => tool.identity)), JSON.stringify(["call:call-a", "call:call-b"]));

    const duplicate = ceoToolRailBuildModel([
        {
            traceKey: "turn:1",
            rounds: [{ seq: 1, tools: [{ tool_call_id: "call-a", tool_name: "exec" }, { tool_call_id: "call-a|fc-a", tool_name: "exec" }] }],
        },
    ]);
    assert.equal(duplicate, null, "同一规范化 call id 不得静默复用错节点");
});

test("缺 call id 的工具身份按轮次、工具名和同名 occurrence 分域", () => {
    const { ceoToolRailBuildModel } = loadModel();
    const model = ceoToolRailBuildModel([
        {
            traceKey: "turn:preamble",
            bare: true,
            rounds: [
                { seq: 1, tools: [{ tool_call_id: "", tool_name: "exec" }, { tool_call_id: "", tool_name: "exec" }] },
                { seq: 2, tools: [{ tool_call_id: "", tool_name: "exec" }] },
            ],
        },
    ]);

    assert.equal(JSON.stringify(model[0].rounds.map((round) => round.roundKey)), JSON.stringify(["turn:1", "turn:2"]));
    assert.equal(
        JSON.stringify(model[0].rounds.flatMap((round) => round.tools.map((tool) => tool.identity))),
        JSON.stringify([
            "fallback:turn:1:exec:0",
            "fallback:turn:1:exec:1",
            "fallback:turn:2:exec:0",
        ]),
    );
});

test("重复组身份与缺轮次身份走显式回退", () => {
    const { ceoToolRailBuildModel } = loadModel();

    assert.equal(ceoToolRailBuildModel([
        { traceKey: "turn:1", rounds: [] },
        { traceKey: "turn:1", rounds: [] },
    ]), null);
    assert.equal(ceoToolRailBuildModel([
        {
            traceKey: "turn:1",
            rounds: [
                { seq: "", tools: [] },
                { seq: "", tools: [] },
            ],
        },
    ]), null);
});

test("中断标记只落在最后一组且不改变默认开合", () => {
    const { ceoToolRailBuildModel } = loadModel();
    const model = ceoToolRailBuildModel([
        { traceKey: "turn:1", turnText: "说明", rounds: [{ seq: 1, tools: [{ tool_call_id: "call-a", tool_name: "exec" }] }] },
        { traceKey: "turn:2", turnText: "", rounds: [{ seq: 2, tools: [{ tool_call_id: "call-b", tool_name: "exec" }] }] },
    ], { interruptedMarker: true });

    assert.equal(model[0].extraClass, "");
    assert.equal(model[0].open, false);
    assert.equal(model[1].extraClass, "ceo-turn-interrupted");
    assert.equal(model[1].open, true);
});
