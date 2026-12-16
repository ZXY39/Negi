const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");

const CSS_PATH = "g3ku/web/frontend/org_graph.css";
// Windows 上经 autocrlf 检出为 CRLF；断言按 LF 匹配，读入后统一归一化行尾。
const CSS = fs.readFileSync(CSS_PATH, "utf8").replace(/\r\n/g, "\n");

// 按「选择器列表里恰好有这一项」取规则体：合并写法（`.a,\n.b { ... }`）也认。
// 不能用 `\.a\s*\{` 那种写法——合并选择器里 .a 后面跟的是逗号，会一条都匹配不到。
function cssBlock(selector) {
    const withoutComments = CSS.replace(/\/\*[\s\S]*?\*\//g, "");
    const ruleRe = /([^{}]*)\{([^{}]*)\}/g;
    let bodies = [];
    let match;
    while ((match = ruleRe.exec(withoutComments))) {
        const selectors = String(match[1])
            .split(/[,\n]/)
            .map((item) => item.trim())
            .filter(Boolean);
        if (selectors.includes(selector)) bodies.push(match[2]);
    }
    return bodies.length ? bodies.join("\n") : "";
}

// 2026-12-11 起在飞工具按「模型轮次」分条带：一轮一条横排条带，轮与轮纵排。
// 留白复用账本的两处同值间距（组间 0.375rem、轮内 var(--space-2)），交接不跳。
test("在飞工具轨道是纵向容器，轮与轮的间距与账本组间距同值", () => {
    const block = cssBlock(".task-trace-live-steps");
    assert.ok(block, "live steps css block not found");
    assert.match(block, /display:\s*grid;/);
    assert.match(block, /gap:\s*0\.375rem;/);
    // 容器自己不再是一条横条带：横排 + 横向滚是 .task-trace-live-strip 的事。
    assert.doesNotMatch(block, /overflow-x:/);
    assert.doesNotMatch(block, /flex-wrap:/);

    const ledgerGroup = cssBlock(".task-trace-round-group");
    assert.ok(ledgerGroup, "ledger round group block not found");
    const groupGap = /gap:\s*([^;]+);/.exec(ledgerGroup)?.[1]?.trim();
    assert.equal(groupGap, "0.375rem", "账本组间距");
    assert.match(block, new RegExp(`gap:\\s*${groupGap};`), "在飞轨道与账本组同间距");
});

test("每一轮的容器与账本一轮的间距同值", () => {
    const liveRound = cssBlock(".task-trace-live-round");
    assert.ok(liveRound, "live round block not found");
    assert.match(liveRound, /display:\s*grid;/);

    const ledgerTools = cssBlock(".task-trace-round-tools");
    assert.ok(ledgerTools, "ledger round tools block not found");
    const toolsGap = /gap:\s*([^;]+);/.exec(ledgerTools)?.[1]?.trim();
    assert.equal(toolsGap, "var(--space-2)", "账本一轮的条带/面板间距");
    assert.match(liveRound, new RegExp(`gap:\\s*${toolsGap.replace(/[()]/g, "\\$&")};`));
});

test("在飞条带还能右滚时画右缘渐隐，条带本身不换行", () => {
    const block = cssBlock(".task-trace-live-strip.is-scrollable-right");
    assert.ok(block, "live strip edge-fade rule not found");
    assert.match(block, /mask-image:\s*linear-gradient/);
    assert.match(block, /calc\(100% - 28px\)/);
});

// 三处同形（计划 6.5）：在飞条带、账本条带、节点详情条带（后两处是同一条
// .task-trace-round-strip）必须逐项同值，否则交接那一刻会跳位、换页面就换一套排法。
test("在飞条带与账本/节点详情条带逐项同值：nowrap、6px、恒定横向轨道、同左移与滚动条槽", () => {
    const live = cssBlock(".task-trace-live-strip");
    const ledger = cssBlock(".task-trace-round-strip");
    assert.ok(live, "live strip block not found");
    assert.ok(ledger, "ledger strip block not found");
    [
        ["flex", /display:\s*flex;/],
        ["不换行", /flex-wrap:\s*nowrap;/],
        ["间距", /gap:\s*6px;/],
        // scroll 而非 auto：轨道恒定占位，溢出与不溢出的行同高。
        ["恒定横向轨道", /overflow-x:\s*scroll;/],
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

// 在飞面板容器与账本面板容器同排法：一轮一个，收起时不占位。交接后账本的同一轮
// 面板在原位展开，行高不该跳一下。
test("在飞面板容器与账本面板容器同排法", () => {
    const live = cssBlock(".task-trace-live-panels");
    const ledger = cssBlock(".task-trace-round-panels");
    assert.ok(live, "live panels block not found");
    assert.ok(ledger, "ledger panels block not found");
    [[/display:\s*grid;/, "grid"], [/gap:\s*var\(--space-3\);/, "var(--space-3)"]].forEach(([pattern, label]) => {
        assert.match(live, pattern, `在飞面板容器缺「${label}」`);
        assert.match(ledger, pattern, `账本面板容器缺「${label}」`);
    });
    // 全收起时整层不占位（同一条 `:has` 规则同时覆盖两个类名）。
    [".task-trace-round-panels", ".task-trace-live-panels"].forEach((selector) => {
        const collapsed = cssBlock(`${selector}:not(:has(> .task-trace-round-panel:not([hidden])))`);
        assert.ok(collapsed, `${selector} 收起规则没找到`);
        assert.match(collapsed, /display:\s*none;/, `${selector} 收起时不占位`);
    });
});

// 面板搬到条带下方（与账本 .task-trace-round-panels 同构）：展开只改下方高度，
// 不再把 chip 撑成整条宽，也不再有第二套行内面板样式。
test("展开的面板挂在条带下方，chip 自己不铺面板样式", () => {
    [".task-trace-live-steps", ".task-trace-live-strip"].forEach((scope) => {
        assert.doesNotMatch(CSS, new RegExp(`\\.${scope.replace(/\./g, "\\.")} \\.interaction-step\\s*\\{`));
        assert.doesNotMatch(CSS, new RegExp(`\\.${scope.replace(/\./g, "\\.")} \\.interaction-step-header\\s*\\{`));
        assert.doesNotMatch(CSS, new RegExp(`\\.${scope.replace(/\./g, "\\.")} \\.interaction-step-detail\\s*\\{`));
    });
});

// 列表层直接承载轮次的容器都要补回组卡那段正文列缩进（条目 4 + 正文列 22），补偿按结构给、
// 不按标记给：交接时 pruneCeoLiveToolSteps / clearCeoLiveToolSteps 会摘掉 task-trace-live-steps
// 类只留 data-ceo-rail-round-host，挂在类名上的补偿跟着掉，这一批轮次整条左移 26px。
test("列表层承载轮次的容器按结构补回正文列缩进", () => {
    const withoutComments = CSS.replace(/\/\*[\s\S]*?\*\//g, "");
    const structural = /\.interaction-flow-list\s*>\s*:has\(\s*>\s*\.task-trace-live-round\s*,\s*>\s*\.task-trace-round-group\s*\)\s*\{([^}]*)\}/.exec(withoutComments);
    assert.ok(structural, "结构选择器的补偿规则没找到");
    assert.match(structural[1], /padding-left:\s*calc\(4px \+ 16px \+ 6px\);/);

    // 类名那条留着：空的在飞宿主还没有轮子元素，结构选择器够不着它。
    const classRule = cssBlock(".interaction-flow-list > .task-trace-live-steps");
    assert.ok(classRule, "在飞宿主的类名补偿规则没找到");
    assert.match(classRule, /padding-left:\s*calc\(4px \+ 16px \+ 6px\);/);
});
