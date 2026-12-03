"""任务详情页头部初始提示词的展开态契约：固定视口 + 滚轮滚动，不随提示词长度变化。"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _rule(css: str, selector: str) -> str:
    match = re.search(re.escape(selector) + r"\s*\{(?P<body>.*?)\n\}", css, re.S)
    assert match is not None, f"missing rule: {selector}"
    return match.group("body")


def test_expanded_prompt_text_is_a_fixed_height_scroll_viewport() -> None:
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    body = _rule(css, ".task-prompt-disclosure[open] .task-prompt-text")

    assert "height: 120px;" in body
    assert "max-height" not in body
    assert "overflow-y: auto;" in body
    # 封顶内层滚动框不写 overscroll-behavior: contain：没有溢出、没滚动条时
    # Chromium 也会把它当到达边界，滚轮被截住、详情页滚不动。
    assert "overscroll-behavior" not in body
    # 展开后必须换行，否则固定高度只会把超出部分裁掉。
    assert "white-space: normal;" in body
    # 折叠态仍是单行省略号，不受固定高度影响。
    collapsed = _rule(css, ".task-prompt-text")
    assert "white-space: nowrap;" in collapsed
    assert "text-overflow: ellipsis;" in collapsed


def test_prompt_disclosure_markup_stays_a_single_details_summary() -> None:
    html = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")

    assert 'id="td-prompt-disclosure"' in html
    assert 'id="td-prompt-text"' in html
    assert html.index('id="td-prompt-disclosure"') < html.index('id="td-prompt-text"')


def test_prompt_disclosure_chevron_is_a_symmetric_svg() -> None:
    """展开钮必须是墨迹居中的对称 SVG 折线。

    边框折角画的箭头墨迹在盒子右下角，旋转 45° / -135° 后墨迹整体离开行中线
    （折叠偏下、展开偏上），所以只能用盒心即墨心的对称折线，并靠 180° 翻转。
    """
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    html = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")

    assert 'class="task-prompt-chevron"' in html
    assert "task-prompt-summary::after" not in css
    chevron = _rule(css, ".task-prompt-chevron")
    assert "margin-left: auto;" in chevron
    assert "rotate(180deg);" in _rule(css, ".task-prompt-disclosure[open] .task-prompt-chevron")
    # 展开态摘要行顶对齐：箭头钉在首行，需要补首行行框（20.8px）与 12px 盒子的半差。
    assert "margin-top: 4.4px;" in _rule(
        css, ".task-prompt-disclosure[open] .task-prompt-summary .task-prompt-chevron"
    )
