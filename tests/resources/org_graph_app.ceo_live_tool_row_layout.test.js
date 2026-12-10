const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");

const CSS_PATH = "g3ku/web/frontend/org_graph.css";
// Windows 上经 autocrlf 检出为 CRLF；断言按 LF 匹配，读入后统一归一化行尾。
const CSS = fs.readFileSync(CSS_PATH, "utf8").replace(/\r\n/g, "\n");

function cssBlock(selector) {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const match = new RegExp(`${escaped}\\s*\\{([\\s\\S]*?)\\n\\}`).exec(CSS);
    return match ? match[1] : "";
}

// 2026-12-11 起在飞工具与账本同形：同一批一条横排条带（nowrap + 6px 间距 + 横向滚），
// 不再是「纵向逐行、一行一条」。竖排会让同一次并行调用在运行中与落定后换两套版式。
test("在飞工具条带横排，与账本同一个排法：nowrap + 6px 间距 + 横向滚", () => {
    const block = cssBlock(".task-trace-live-steps");
    assert.ok(block, "live steps css block not found");
    assert.match(block, /display:\s*flex;/);
    assert.match(block, /flex-wrap:\s*nowrap;/);
    assert.match(block, /gap:\s*6px;/);
    assert.match(block, /overflow-x:\s*auto;/);
    assert.match(block, /overflow-y:\s*hidden;/);
    // 竖向逐行那一版必须退场：column + gap:0 会让同批 N 个调用占 N 行。
    assert.doesNotMatch(block, /flex-direction:\s*column/);
    assert.doesNotMatch(block, /gap:\s*0;/);
    // 与 .task-trace-round-strip 同一个左移量与滚动条槽位，交接时不跳。
    assert.match(block, /margin-left:\s*-8px;/);
    assert.match(block, /scrollbar-gutter:\s*stable/);
});

test("在飞条带还能右滚时画右缘渐隐，条带本身不换行", () => {
    const block = cssBlock(".task-trace-live-steps.is-scrollable-right");
    assert.ok(block, "live strip edge-fade rule not found");
    assert.match(block, /mask-image:\s*linear-gradient/);
    assert.match(block, /calc\(100% - 28px\)/);
});

// 三处同形（计划 6.5）：在飞条带、账本条带、节点详情条带（后两处是同一条
// .task-trace-round-strip）必须逐项同值，否则交接那一刻会跳位、换页面就换一套排法。
test("在飞条带与账本/节点详情条带逐项同值：nowrap、6px、横向滚、同左移与滚动条槽", () => {
    const live = cssBlock(".task-trace-live-steps");
    const ledger = cssBlock(".task-trace-round-strip");
    assert.ok(live, "live strip block not found");
    assert.ok(ledger, "ledger strip block not found");
    [
        ["flex-wrap", /flex-wrap:\s*nowrap;/],
        ["gap", /gap:\s*6px;/],
        ["横向滚", /overflow-x:\s*auto;/],
        ["纵向裁掉", /overflow-y:\s*hidden;/],
        ["左移", /margin-left:\s*-8px;/],
        ["滚动条槽", /scrollbar-gutter:\s*stable/],
        ["对齐", /align-items:\s*stretch;/],
    ].forEach(([label, pattern]) => {
        assert.match(live, pattern, `在飞条带缺「${label}」`);
        assert.match(ledger, pattern, `账本/节点详情条带缺「${label}」`);
    });
    // 节点详情不换行、超宽横向滚：靠的就是这一条共用规则，别在别处再覆盖成 wrap。
    assert.doesNotMatch(CSS, /\.task-trace-round-strip\s*\{[^}]*flex-wrap:\s*wrap/);
});

// 面板搬到条带下方（与账本 .task-trace-round-panels 同构）：展开只改下方高度，
// 不再把 chip 撑成整条宽，也不再有第二套行内面板样式。
test("展开的面板挂在条带下方，chip 自己不铺面板样式", () => {
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step\s*\{/);
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step-header\s*\{/);
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step-detail\s*\{/);
    assert.doesNotMatch(CSS, /\.task-trace-live-steps \.interaction-step\.is-output-expanded\s*\{/);
});
