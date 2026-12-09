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

test("实时工具行纵向逐行，不把不同批的工具挤进同一条横带", () => {
    const block = cssBlock(".task-trace-live-steps");
    assert.ok(block, "live steps css block not found");
    assert.match(block, /display:\s*flex;/);
    assert.match(block, /flex-direction:\s*column;/);
    assert.match(block, /gap:\s*0;/);
    // 横排 + 横向滚动是 2026-12-09 实盘里「三个工具一行、间距不统一」的成因。
    assert.doesNotMatch(block, /flex-wrap:\s*nowrap/);
    assert.doesNotMatch(block, /overflow-x:\s*auto/);
});

test("展开的实时工具行按列宽铺满，不再用横向 flex-basis", () => {
    const block = cssBlock(".task-trace-live-steps .interaction-step.is-output-expanded");
    assert.ok(block, "expanded live step css block not found");
    assert.match(block, /width:\s*100%;/);
    assert.doesNotMatch(block, /flex:\s*1 1 100%/);
});
