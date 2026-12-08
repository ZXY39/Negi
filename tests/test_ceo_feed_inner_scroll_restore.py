"""会话流整页重建后，工具流程卡内部的滚动位置必须留在原处。

回归的现象：回合进行中，展开着的工具输出块（参数 / 工具输出 / 详情面板都是
`max-height + overflow:auto` 的封顶滚动容器）每隔一会儿自己滚回最上面，像被刷新了一下。

定位结论（不是定时器）：`renderCeoSnapshot()` 的整页重建才是清 DOM 的那一步——websocket
`snapshot` 帧一到、渲染签名一变就 `resetCeoFeed()` + 重渲染最近 80 条。回合进行中每个工具
步进都会改签名，所以频率看起来像"定期"。外层 `.ceo-turn-message` 级的滚动有锚点保护，
turn 内部重渲染（`captureCeoTurnTraceViewState` → `captureNestedScrollState`）也早已带上
套嵌套滚动框，唯独**整页重建**这一层没接：`captureCeoFeedViewState` 只记了
flow open / `<details>` open / 回合工具选中，嵌套滚动框的偏移没人带。

判据分三层：
1. 行为层：捕获 → 重建 → 还原后，内层 scrollTop 回到 120（不是 0）。
2. 负测：把两处 `applyCeoFeedNestedScrolls` 调用摘掉，同一 harness 必须读到 0。
3. 接线层：feed 层不许自造量法，必须复用 `captureNestedScrollState` /
   `applyNestedScrollState`；键要带回合身份（`traceKey` 跨回合会重复）。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FEED_VIEW_JS = REPO_ROOT / "g3ku" / "web" / "frontend" / "ceo" / "feed-view.js"
APP_JS = REPO_ROOT / "g3ku" / "web" / "frontend" / "org_graph_app.js"

_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const [feedViewPath] = process.argv.slice(2);

global.window = global;

function matches(el, selector) {
  return String(selector || "").split(",").map((s) => s.trim()).filter(Boolean).some((part) => {
    if (!part.startsWith(".")) return false;
    const cls = part.slice(1);
    return String(el.className || "").split(/\s+/).includes(cls);
  });
}

function allDescendants(root, out = []) {
  (root.children || []).forEach((child) => { out.push(child); allDescendants(child, out); });
  return out;
}

function makeEl(className, dataset = {}) {
  return {
    className,
    dataset,
    children: [],
    parentElement: null,
    scrollTop: 0,
    scrollLeft: 0,
    scrollHeight: 0,
    clientHeight: 0,
    scrollWidth: 0,
    clientWidth: 0,
    open: false,
    classList: { remove() {}, add() {}, toggle() {} },
    getAttribute() { return null; },
    setAttribute() {},
    appendChild(child) { this.children.push(child); child.parentElement = this; return child; },
    getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: Number(this.clientHeight || 0) }; },
    querySelector(selector) { return allDescendants(this).find((child) => matches(child, selector)) || null; },
    querySelectorAll(selector) { return allDescendants(this).filter((child) => matches(child, selector)); },
    closest(selector) {
      let node = this.parentElement;
      while (node) {
        if (matches(node, selector)) return node;
        node = node.parentElement;
      }
      return null;
    },
  };
}

// 与 org_graph_app.js 的 NESTED_SCROLL_SELECTOR 同覆盖：本例只用到 code/detail/body 三种，
// 语义（kind + 同类序号做键、只记非零偏移、两轴都带）与真实实现一致。
const NESTED_KINDS = [
  ["task-trace-code", "code"],
  ["interaction-step-detail", "detail"],
  ["task-trace-message-body", "body"],
];

function nestedTargets(stepEl) {
  return allDescendants(stepEl).filter((el) => NESTED_KINDS.some(([cls]) => matches(el, `.${cls}`)));
}

function nestedKind(el) {
  const hit = NESTED_KINDS.find(([cls]) => matches(el, `.${cls}`));
  return hit ? hit[1] : "other";
}

global.setElementScrollTop = (el, top) => { el.scrollTop = top; };
global.captureNestedScrollState = (stepEl, traceKey, sink) => {
  if (!sink || !traceKey) return;
  const counters = {};
  nestedTargets(stepEl).forEach((el) => {
    const kind = nestedKind(el);
    const index = counters[kind] || 0;
    counters[kind] = index + 1;
    const top = Number(el.scrollTop || 0);
    const left = Number(el.scrollLeft || 0);
    if (top > 0 || left > 0) sink[`${traceKey}::${kind}::${index}`] = { top, left };
  });
};
global.applyNestedScrollState = (stepEl, traceKey, source) => {
  if (!source || !traceKey) return;
  const counters = {};
  nestedTargets(stepEl).forEach((el) => {
    const kind = nestedKind(el);
    const index = counters[kind] || 0;
    counters[kind] = index + 1;
    const saved = source[`${traceKey}::${kind}::${index}`];
    if (!saved) return;
    if (Number(saved.top || 0) > 0) setElementScrollTop(el, Number(saved.top));
    if (Number(saved.left || 0) > 0) el.scrollLeft = Number(saved.left);
  });
};

function buildFeed() {
  const feed = makeEl("ceo-chat-feed");
  const turn = makeEl("message ceo-turn-message", { ceoKey: "k1" });
  const step = makeEl("task-trace-step", { traceKey: "t1" });
  const output = makeEl("code-block task-trace-code");
  output.scrollHeight = 800;
  output.clientHeight = 260;
  step.appendChild(output);
  turn.appendChild(step);
  feed.appendChild(turn);
  return { feed, turn, step, output };
}

global.document = { fonts: { ready: Promise.resolve() }, createElement: () => makeEl("") };
global.requestAnimationFrame = (fn) => { fn(); return 1; };
global.HTMLElement = function HTMLElement() {};
global.Element = function Element() {};
global.icons = () => {};
global.syncCeoSilentTurnGroups = () => {};
global.hydrateTraceOutputBlocks = () => {};
global.setTraceRoundActiveTool = () => {};
global.activeSessionId = () => "s1";
global.whenTraceHydrationSettled = () => Promise.resolve();

global.S = { ceoFeedFollowLatest: false, ceoFeedRenderSessionId: "s1" };
global.U = {};

vm.runInThisContext(fs.readFileSync(feedViewPath, "utf8"));

const first = buildFeed();
U.ceoFeed = first.feed;
first.output.scrollTop = 120;
const viewState = captureCeoFeedViewState("s1");
const capturedForTurn = (viewState && viewState.scrolls && viewState.scrolls["k:k1"]) || null;

// 整页重建：同结构的新 DOM，内层滚动归 0
const second = buildFeed();
U.ceoFeed = second.feed;
applyCeoFeedViewState(viewState);

// 水合落地后的补放是异步的：等一个宏任务再读最终位置。
setTimeout(() => {
  console.log(JSON.stringify({
    capturedEntries: capturedForTurn ? Object.keys(capturedForTurn).length : 0,
    capturedKey: capturedForTurn ? Object.keys(capturedForTurn)[0] : "",
    capturedTop: capturedForTurn ? Object.values(capturedForTurn)[0].top : null,
    restoredTop: second.output.scrollTop,
    atBottom: viewState ? viewState.atBottom : null,
  }));
}, 0);
"""


def _run_harness(js_path: Path, tmp_path: Path) -> dict:
    harness = tmp_path / "inner_scroll_harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    completed = subprocess.run(
        ["node", str(harness), str(js_path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def node_available() -> None:
    if subprocess.run(["node", "--version"], capture_output=True).returncode != 0:
        pytest.skip("node 不可用")


def test_inner_scroll_restored_after_full_rebuild(node_available, tmp_path):
    payload = _run_harness(FEED_VIEW_JS, tmp_path)
    assert payload["capturedEntries"] == 1, payload
    # 键 = 回合身份 + traceKey + kind + 同类序号（与既有 nested scroll 键同构）。
    assert payload["capturedKey"] == "k:k1::t1::code::0", payload
    assert payload["capturedTop"] == 120, payload
    assert payload["restoredTop"] == 120, payload


def test_negative_control_without_restore_wiring(node_available, tmp_path):
    """摘掉两处还原调用（立即一次 + 水合后补放）：同一 harness 必须读到 0。"""
    source = FEED_VIEW_JS.read_text(encoding="utf-8")
    stripped = source.replace(
        "            applyCeoFeedNestedScrolls(turnEl, identity, savedNestedScrolls);\n",
        "",
    ).replace(
        "            applyCeoFeedNestedScrolls(turnEl, identity, saved);\n",
        "",
    )
    assert stripped != source, "负测没改到源码：还原接线可能改名了"
    broken = tmp_path / "feed-view.no-restore.js"
    broken.write_text(stripped, encoding="utf-8")
    payload = _run_harness(broken, tmp_path)
    # 捕获还在，只是没人写回去——这正是改动前的行为。
    assert payload["capturedEntries"] == 1, payload
    assert payload["restoredTop"] == 0, payload


def test_capture_dropped_keeps_offset_lost(node_available, tmp_path):
    """第二道负测：去掉捕获一侧（另一种坏法），结果同样是丢位置。"""
    source = FEED_VIEW_JS.read_text(encoding="utf-8")
    stripped = source.replace(
        "        captureCeoFeedNestedScrolls(turnEl, identity, scrolls);\n",
        "",
    )
    assert stripped != source, "负测没改到源码：捕获接线可能改名了"
    broken = tmp_path / "feed-view.no-capture.js"
    broken.write_text(stripped, encoding="utf-8")
    payload = _run_harness(broken, tmp_path)
    assert payload["capturedEntries"] == 0, payload
    assert payload["restoredTop"] == 0, payload


def test_feed_layer_reuses_nested_scroll_pair():
    """接线层：feed 层不许自造量法，必须复用既有 capture/apply 对。"""
    source = FEED_VIEW_JS.read_text(encoding="utf-8")
    assert "captureNestedScrollState(stepEl, key, sink)" in source
    assert "applyNestedScrollState(stepEl, key, source)" in source
    assert "captureCeoFeedNestedScrolls(turnEl, identity, scrolls);" in source
    assert "applyCeoFeedNestedScrolls(turnEl, identity, savedNestedScrolls);" in source
    # 键必须带回合身份：traceKey 跨回合重复，直接用 traceKey 会串到上一轮的偏移。
    assert "return key ? `${identity}::${key}` : \"\";" in source
    app = APP_JS.read_text(encoding="utf-8")
    assert ".task-trace-code" in app
    assert ".interaction-step-detail" in app
