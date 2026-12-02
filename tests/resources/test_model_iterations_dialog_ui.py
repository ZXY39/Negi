from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_model_header_global_iterations_dialog_markup() -> None:
    html = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")

    assert "全局最大轮数" in html
    assert 'id="model-iterations-toggle-btn"' in html
    assert 'aria-haspopup="dialog"' in html
    assert 'id="model-iterations-dialog"' in html
    assert 'id="model-iterations-dialog-body"' in html
    assert 'id="model-iterations-confirm-btn"' in html
    # 旧的页头内联输入退场：轮数改在弹窗里逐车道设置。
    assert 'id="model-iterations-value-input"' not in html


def test_llm_renderer_no_longer_carries_the_inline_iterations_input() -> None:
    llm_js = (REPO_ROOT / "g3ku/web/frontend/org_graph_llm.js").read_text(encoding="utf-8")

    assert "modelIterationsInput" not in llm_js
    assert "model-iterations-value-input" not in llm_js
    assert "roleIterationsOpen" not in llm_js


def test_model_page_header_and_column_controls_share_widths() -> None:
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")

    # 搜索框与「新建组」同宽：两列头共用一颗宽度变量。
    assert "--model-column-action-width: 88px" in css
    assert "#view-models .llm-groups-panel .model-shared-actions {" in css
    assert "#view-models .llm-groups-panel .model-shared-actions > .toolbar-btn {" in css
    # 页头动作钮保留按文字自适应的宽度：不得再给整行套统一宽度。
    assert "#view-models .model-page-actions > .toolbar-btn {" not in css
    # 弹窗输入框的焦点环画在内侧，避免被滚动容器裁切。
    assert "#model-iterations-dialog .resource-search:focus" in css
    # 新弹窗的确认键与其他弹窗共用同一套改动重点色。
    assert "#model-iterations-dialog .toolbar-btn.is-dirty:not(:disabled)" in css
