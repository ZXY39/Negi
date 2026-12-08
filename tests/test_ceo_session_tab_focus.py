"""左栏页签的归属：后台帧不许把用户选好的板块拽回去。

回归的事故：用户点了渠道会话 A（A 在跑），随后只在左栏切到「本地」那一栏、没点任何会话，
A 一有更新，`ceo.sessions.patch` / `ceo.sessions.snapshot` 就把页签切回「渠道」，
用户在别的板块上的操作被打断。

判据分两层：
1. 行为层：`syncCeoSessionTabToActiveFamily()` 在用户没选过页签时跟随活跃会话，选过之后不动。
2. 接线层：两个后台帧入口（applyCeoSessionsPayload / applyCeoSessionPatch）都只调这个函数，
   不许自己写 `S.ceoSessionTab =`。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PANEL_JS = REPO_ROOT / "g3ku" / "web" / "frontend" / "ceo" / "sessions-panel.js"
APP_JS = REPO_ROOT / "g3ku" / "web" / "frontend" / "org_graph_app.js"

_BEHAVIOUR_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const [panelPath, stateJson] = process.argv.slice(1);
global.window = global;
global.S = Object.assign({
  ceoSessionTab: "local",
  ceoSessionTabPinnedByUser: false,
  activeSessionFamily: "local",
  ceoSessionPanelExpanded: true,
  ceoSessions: [],
  ceoChannelGroups: [],
  ceoLocalSessions: [],
  ceoBulkMode: false,
  ceoSelectedSessionIds: new Set(),
  ceoSessionUnread: {},
  ceoSessionMessageCounts: {},
}, JSON.parse(stateJson));
global.U = {};
global.setElementScrollTop = () => {};
global.icons = () => {};
global.closeCeoSessionMenus = () => {};
global.clearCeoBulkSelection = () => {};
global.syncCeoSessionActions = () => {};
global.syncCeoComposerReadonlyState = () => {};
global.syncCeoAttachButton = () => {};
global.syncCeoCompressionDivider = () => {};
vm.runInThisContext(fs.readFileSync(panelPath, "utf8"));
// panel 文件里这些函数都自带真实 DOM 实现（声明会被提升、覆盖先前的全局桩），
// 所以必须在本文件加载之后再换成空实现——本 harness 只量页签的归属判定。
renderCeoSessions = () => {};
syncCeoSessionActions = () => {};
closeCeoSessionMenus = () => {};
clearCeoBulkSelection = () => {};

const report = {};
report.followWhenUnpinned = syncCeoSessionTabToActiveFamily();
report.tabAfterUnpinned = S.ceoSessionTab;

// 用户切到「本地」：点页签＝用户操作，页签从此归用户。
setCeoSessionTab("local", { pin: true });
report.pinnedAfterUserTab = S.ceoSessionTabPinnedByUser;
report.tabAfterUserTab = S.ceoSessionTab;

// 渠道会话 A 又来更新：后台帧只许问「该不该跟随」，不许改。
report.followWhenPinned = syncCeoSessionTabToActiveFamily();
report.tabAfterChannelUpdate = S.ceoSessionTab;

// 用户在后台帧之后仍然停在本地页签，且 pin 没被清掉。
report.stillPinned = S.ceoSessionTabPinnedByUser;

// 对照：用户点渠道会话卡片时页签要跟过去（applyOptimisticCeoSessionSwitch 的语义由此函数承担）。
setCeoSessionTab("channel", { pin: true });
report.tabAfterUserCard = S.ceoSessionTab;
report.followAfterUserCard = syncCeoSessionTabToActiveFamily();

console.log(JSON.stringify(report));
"""


def _run_behaviour(state: dict) -> dict:
    if not shutil.which("node"):
        raise AssertionError("node is required to run the session-tab focus harness")
    script = _BEHAVIOUR_HARNESS
    result = subprocess.run(
        ["node", "-e", script, str(PANEL_JS), json.dumps(state)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(f"node harness failed: {result.stderr}\n{result.stdout}")
    return json.loads(result.stdout.strip().splitlines()[-1])


def _function_body(source: str, name: str) -> str:
    marker = f"function {name}("
    start = source.find(marker)
    if start < 0:
        raise AssertionError(f"{name} 不存在")
    end = source.find("\nfunction ", start + 1)
    return source[start:] if end < 0 else source[start:end]


def test_background_frames_keep_the_session_tab_the_user_picked() -> None:
    report = _run_behaviour({"ceoSessionTab": "local", "activeSessionFamily": "channel"})
    # 用户没选过页签：首屏允许跟随活跃会话（活跃的是渠道会话 A）。
    assert report["followWhenUnpinned"] is True
    assert report["tabAfterUnpinned"] == "channel"

    # 用户点「本地」页签之后：pin 成立，页签不动。
    assert report["pinnedAfterUserTab"] is True
    assert report["tabAfterUserTab"] == "local"

    # A 的更新帧到达（活跃会话仍是渠道会话）：不许把页签拽回渠道。
    assert report["followWhenPinned"] is False
    assert report["tabAfterChannelUpdate"] == "local"
    assert report["stillPinned"] is True

    # 用户亲手点渠道会话卡片时页签要能跟过去。
    assert report["tabAfterUserCard"] == "channel"
    assert report["followAfterUserCard"] is False


def test_background_frames_route_through_the_single_judgement() -> None:
    app_source = APP_JS.read_text(encoding="utf-8")
    panel_source = PANEL_JS.read_text(encoding="utf-8")

    for name in ("applyCeoSessionsPayload", "applyCeoSessionPatch"):
        body = _function_body(app_source, name)
        assert "syncCeoSessionTabToActiveFamily()" in body, f"{name} 没有走集中判定"
        assert "S.ceoSessionTab = " not in body, f"{name} 仍在直接改写页签"

    # 直接改写页签的地方只剩两处：用户点卡片的乐观切换，以及 panel 里的 setCeoSessionTab / 判定函数本身。
    assert app_source.count("S.ceoSessionTab = ") == 1
    assert panel_source.count("S.ceoSessionTab = ") == 2

    # 页签点击必须标成用户操作，否则 pin 永远立不起来。
    assert 'setCeoSessionTab("local", { pin: true })' in app_source
    assert 'setCeoSessionTab("channel", { pin: true })' in app_source
