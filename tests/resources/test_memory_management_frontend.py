from __future__ import annotations

import html as html_module
import json
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _memory_view_fragment(source: str) -> str:
    start = source.index('<section id="view-memory"')
    end = source.index('<section id="view-models"', start)
    return source[start:end]


def _fragment(source: str, start_marker: str, end_marker: str) -> str:
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def _admin_route_fragment(source: str, route: str) -> str:
    start = source.index(route)
    end = source.find("\n\n@router", start + 1)
    if end == -1:
        end = len(source)
    return source[start:end]


def _memory_frontend_source() -> str:
    return "\n".join(
        (REPO_ROOT / name).read_text(encoding="utf-8")
        for name in (
            "g3ku/web/frontend/resources/store.js",
            "g3ku/web/frontend/org_graph_app.js",
            "g3ku/web/frontend/memory/store.js",
            "g3ku/web/frontend/memory/actions.js",
            "g3ku/web/frontend/memory/view.js",
        )
    )


def _run_node_script(script: str) -> dict[str, object]:
    if not shutil.which("node"):
        pytest.skip("node is required to run this frontend harness")
    completed = subprocess.run(
        ["node", "-"],
        input=textwrap.dedent(script),
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        cwd=REPO_ROOT,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr.strip() or completed.stdout.strip())
    return json.loads(completed.stdout.strip())


_APP_SANDBOX = """
const fs = require("fs");
const vm = require("vm");

const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/tasks/node-detail.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

class StubElement {}
class StubHTMLElement extends StubElement {}
class StubHTMLButtonElement extends StubHTMLElement {}
class StubHTMLInputElement extends StubHTMLElement {}
class StubHTMLTextAreaElement extends StubHTMLElement {}
class StubHTMLSelectElement extends StubHTMLElement {}

class StubDocument {
  getElementById() { return null; }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  addEventListener() {}
  createElement() { return {}; }
}

const context = {
  console,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  queueMicrotask,
  navigator: { clipboard: { writeText: async () => {} } },
  location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  document: new StubDocument(),
  window: {},
  Element: StubElement,
  HTMLElement: StubHTMLElement,
  HTMLButtonElement: StubHTMLButtonElement,
  HTMLInputElement: StubHTMLInputElement,
  HTMLTextAreaElement: StubHTMLTextAreaElement,
  HTMLSelectElement: StubHTMLSelectElement,
  URLSearchParams,
  URL,
  AbortController,
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  lucide: { createIcons() {} },
  marked: { parse: (value) => String(value) },
  DOMPurify: { sanitize: (value) => String(value) },
  structuredClone: global.structuredClone,
  performance: { now: () => 0 },
  requestAnimationFrame: (callback) => { callback(); return 1; },
  cancelAnimationFrame: () => {},
  WebSocket: function WebSocket() {},
  addEventListener() {},
  removeEventListener() {},
};
context.window = context;

vm.createContext(context);
vm.runInContext(
  `${appCode}\\nthis.__testExports = { @@EXPORTS@@ };`,
  context,
);

const __out = {};
@@BODY@@
console.log(JSON.stringify(__out));
"""


def _run_app_script(body: str, exports: list[str]) -> dict[str, object]:
    """Load the app in a minimal DOM stub and return the script's __out object."""
    script = _APP_SANDBOX.replace("@@EXPORTS@@", ", ".join(exports)).replace(
        "@@BODY@@", textwrap.indent(textwrap.dedent(body).strip(), "  ")
    )
    return _run_node_script(script)


def test_memory_local_sync_settings_surface_and_row_states() -> None:
    html_source = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")
    memory_html = _memory_view_fragment(html_source)
    app_js = _memory_frontend_source()
    api_js = (REPO_ROOT / "g3ku/web/frontend/client_api/memory.js").read_text(encoding="utf-8")

    assert 'id="memory-local-sync-btn"' in memory_html
    assert "外部渠道记忆隔离设置" not in memory_html
    assert ">记忆隔离设置</button>" in memory_html
    assert "本地记忆同步设置" not in memory_html
    assert 'id="memory-local-sync-dialog"' in memory_html
    assert 'id="memory-local-sync-body"' in memory_html
    assert 'id="memory-local-sync-save-btn"' in memory_html
    assert "function openMemoryLocalSyncSettings()" in app_js
    assert "function closeMemoryLocalSyncSettings()" in app_js
    assert "function renderMemoryLocalSyncSettings()" in app_js
    assert "function renderMemoryLocalSyncBody()" in app_js
    assert "function setMemoryLocalSyncSession(" in app_js
    assert "function runMemoryLocalSyncSave()" in app_js
    assert "getMemoryLocalSyncSessions(sessionKey" in api_js
    assert "updateMemoryLocalSyncSessions(items, password)" in api_js
    assert "会话与同步记忆的任务只能使用该会话的私有记忆" in app_js
    assert '选择会话或任务' not in memory_html
    assert '{ kind: "task", title: "任务" }' not in app_js

    result = _run_app_script(
        """
        context.__testExports.S.memoryLocalSync = {
          open: true,
          loading: false,
          busy: false,
          error: "",
          items: [
            { session_key: "ext:a", title: "操作员私聊标题", preview_text: "操作员最新回复", updated_at: "2026-12-02T13:00:00+08:00", session_kind: "dm", identity_label: "操作员私聊", default_enabled: true, override_enabled: null, effective_enabled: true, hidden: false },
            { session_key: "ext:b", title: "第三方私聊标题", preview_text: "私聊最新回复", updated_at: "2026-12-02T12:00:00+08:00", session_kind: "dm", identity_label: "第三方私聊", default_enabled: false, override_enabled: null, effective_enabled: false, hidden: false },
            { session_key: "ext:c", title: "群标题", preview_text: "群最新回复", updated_at: "2026-12-02T11:00:00+08:00", session_kind: "group", identity_label: "群会话", default_enabled: false, override_enabled: null, effective_enabled: false, hidden: true },
            { session_key: "web:test", title: "本地标题", session_kind: "local", default_enabled: true, effective_enabled: true },
          ],
          draft: {},
          tab: "dm",
        };
        __out.rows = context.__testExports.S.memoryLocalSync.items.map(context.__testExports.renderMemoryLocalSyncRow).join("");
        __out.body = context.__testExports.renderMemoryLocalSyncBody();
        // 勾选语义是「隔离」：默认同步的行勾上 → 写入 disabled；默认隔离的行取消勾选 → 写入 enabled。
        context.__testExports.setMemoryLocalSyncSession("ext:a", true);
        __out.ownerDraft = context.__testExports.S.memoryLocalSync.draft["ext:a"];
        __out.ownerChecked = context.__testExports.memoryLocalSyncChecked(context.__testExports.S.memoryLocalSync.items[0]);
        context.__testExports.setMemoryLocalSyncSession("ext:b", false);
        __out.thirdDraft = context.__testExports.S.memoryLocalSync.draft["ext:b"];
        __out.thirdChecked = context.__testExports.memoryLocalSyncChecked(context.__testExports.S.memoryLocalSync.items[1]);
        __out.groupCheckedDefault = context.__testExports.memoryLocalSyncChecked(context.__testExports.S.memoryLocalSync.items[2]);
        """,
        ["renderMemoryLocalSyncRow", "renderMemoryLocalSyncBody", "setMemoryLocalSyncSession", "memoryLocalSyncChecked", "S"],
    )
    rows = str(result["rows"])
    body = str(result["body"])
    assert "操作员最新回复" in rows
    assert "私聊最新回复" in rows
    assert "群最新回复" in rows
    # 勾选框文案从「同步」换成「隔离」
    assert ">隔离</span>" in rows
    assert ">同步</span>" not in rows
    # 操作员私聊默认同步 → 不勾隔离；第三方私聊/群默认隔离 → 勾选
    assert "checked" not in rows.split('data-memory-local-sync-session="ext:a"')[1].split(">")[0]
    assert "checked" in rows.split('data-memory-local-sync-session="ext:b"')[1].split(">")[0]
    assert "checked" in rows.split('data-memory-local-sync-session="ext:c"')[1].split(">")[0]
    assert result["ownerDraft"] == "disabled"
    assert result["ownerChecked"] is True
    assert result["thirdDraft"] == "enabled"
    assert result["thirdChecked"] is False
    assert result["groupCheckedDefault"] is True
    assert "默认同步" not in rows
    assert "跟随默认" not in rows
    assert "手动设置" not in rows
    assert 'data-memory-local-sync-tab="dm"' in body
    assert 'data-memory-local-sync-tab="group"' in body
    assert 'data-memory-local-sync-tab="local"' in body
    assert "is-active" in body
    assert "操作员私聊标题" in body
    assert "群标题" not in body
    assert "外部私聊" in body and "群会话" in body
    assert "默认隔离" in body and "本地会话" in body


def test_memory_management_view_uses_detail_modal_and_toasts_instead_of_page_banners() -> None:
    html_source = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")
    memory_html = _memory_view_fragment(html_source)
    rendered_memory_html = html_module.unescape(memory_html)
    app_js = _memory_frontend_source()
    store_js = (REPO_ROOT / "g3ku/web/frontend/memory/store.js").read_text(encoding="utf-8")

    assert 'id="view-memory"' in memory_html
    assert 'id="memory-refresh-btn"' in memory_html
    assert 'id="memory-queue-list"' in memory_html
    assert 'id="memory-processed-list"' in memory_html
    assert 'id="memory-page-error-banner"' not in memory_html
    assert 'id="memory-queue-blocked-banner"' not in memory_html
    assert "oldest-first" not in rendered_memory_html
    assert "newest-first" not in rendered_memory_html
    assert "function ensureMemoryDetailPreviewUi()" in app_js
    assert "function renderMemoryDetailPreview()" in app_js
    assert "function openMemoryDetailPreview(" in app_js
    assert "function closeMemoryDetailPreview()" in app_js
    assert 'data-memory-detail-open' in app_js
    assert 'role="button"' in app_js
    assert "renderMemoryView();" in store_js
    assert "showToast({" in app_js
    assert "memory-detail-preview-drawer" not in rendered_memory_html


def test_memory_management_view_preserves_memory_only_auto_refresh() -> None:
    app_js = _memory_frontend_source()
    # 轮询与三列加载住在 memory/store.js；视图切换仍在 app.js。
    store_js = (REPO_ROOT / "g3ku/web/frontend/memory/store.js").read_text(encoding="utf-8")

    assert 'viewMemory: document.getElementById("view-memory")' in app_js
    assert "MEMORY_VIEW_POLL_MS = 15000" in app_js
    assert "function startMemoryViewAutoRefresh()" in store_js
    assert "function stopMemoryViewAutoRefresh()" in store_js
    assert 'if (S.view !== "memory") return;' in store_js
    assert 'void loadMemoryView({ quiet: true });' in store_js
    assert 'if (view === "memory") startMemoryViewAutoRefresh();' in app_js
    assert 'else stopMemoryViewAutoRefresh();' in app_js
    assert "function maybeToastMemoryAlerts(" in store_js
    assert "openMemoryDetailPreview(detailTrigger.dataset.memoryDetailOpen" in app_js
    assert "closeMemoryDetailPreview();" in app_js


def test_memory_cards_show_only_status_and_time_then_open_full_detail_modal() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nthis.__testExports = { renderMemoryQueueCard, renderMemoryProcessedCard };`,
          context,
        );

        const longText = "A".repeat(600);
        const queueHtml = context.__testExports.renderMemoryQueueCard({
          request_id: "queue_demo",
          status: "processing",
          created_at: "2026-04-20T03:26:45+08:00",
          payload_text: longText,
        });
        const processedHtml = context.__testExports.renderMemoryProcessedCard({
          batch_id: "processed_demo",
          op: "write",
          status: "applied",
          processed_at: "2026-04-20T03:26:45+08:00",
          request_count: 1,
          payload_texts: [longText],
          model_chain: ["agpt-5.2"],
          usage: { input_tokens: 1, output_tokens: 2, cache_read_tokens: 0 },
        });

        console.log(JSON.stringify({ queueHtml, processedHtml }));
        """
    )

    queue_html = str(result["queueHtml"])
    processed_html = str(result["processedHtml"])
    assert 'data-memory-detail-open="queue"' in queue_html
    assert 'data-memory-detail-open="processed"' in processed_html
    assert 'role="button"' in queue_html
    assert 'role="button"' in processed_html
    assert "memory-card-preview" not in queue_html
    assert "memory-card-preview" not in processed_html
    assert "memory-card-meta" not in queue_html
    assert "memory-card-meta" not in processed_html
    assert "policy-chip" not in queue_html
    assert "policy-chip" not in processed_html
    assert "input_tokens" not in processed_html
    assert "output_tokens" not in processed_html
    assert "cache_read_tokens" not in processed_html
    assert "memory-card-time" in queue_html
    assert "memory-card-time" in processed_html
    assert "memory-card-arrow" in queue_html
    assert "memory-card-arrow" in processed_html


def test_memory_card_css_uses_full_width_and_compact_centered_content() -> None:
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    assert ".memory-list {\n    display: flex;\n    flex-direction: column;\n    align-items: stretch;" in css
    assert ".memory-card.memory-card-compact {\n    display: block;\n    min-height: 0;\n    padding: 0;\n    width: 100%;" in css
    assert "flex: 0 0 auto;" in _fragment(css, ".memory-card.memory-card-compact {", ".memory-card.memory-card-compact:hover,")
    assert "overflow: visible;" in _fragment(css, ".memory-card.memory-card-compact {", ".memory-card.memory-card-compact:hover,")
    assert ".memory-card-compact .memory-card-summary {\n    padding: 0;\n}" in css
    assert ".memory-card-minimal-row {\n    display: flex;\n    align-items: center;\n    justify-content: space-between;" in css
    assert "padding: 0.5rem 0.875rem;" in css
    assert ".memory-card-minimal-status {\n    display: flex;\n    align-items: center;\n    gap: var(--space-2);\n    min-width: 0;" in css
    assert ".memory-card-minimal-status .status-badge {\n    display: inline-flex;\n    align-items: center;\n    justify-content: center;" in css
    assert ".memory-card-time {\n    color: var(--text-primary);\n    display: inline-flex;\n    align-items: center;" in css
    assert "font-size: 1rem;" in css
    assert "line-height: 1.25;" in css
    assert "line-height: 1;" not in _fragment(css, ".memory-card-minimal-status .status-badge {", ".memory-card-minimal-trailing {")
    assert ".memory-card-arrow {\n    width: 28px;\n    height: 28px;" in css
    assert "font-size: 0;" in _fragment(css, ".memory-card-arrow {", "@media (max-width: 960px) {")
    assert ".memory-card-arrow::before {" in css


def test_memory_queue_card_keeps_natural_height_and_two_line_body() -> None:
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    card = _fragment(
        css,
        ".memory-card-queue {",
        ".memory-card-queue .memory-card-head {",
    )
    body = _fragment(
        css,
        ".memory-card-queue .memory-card-body {",
        ".memory-card-minimal-status .status-badge {",
    )
    # .memory-list 是定高滚动容器：卡片允许收缩就会连正文一起被截成半行，
    # 撑不下只能交给列表出滚动条。
    assert "flex: 0 0 auto;" in card
    assert "gap: var(--ui-space-2);" in card
    assert "-webkit-line-clamp: 2;" in body
    # 单行预览按实际行数排高，不为第二行留空；取消按钮与正文保持紧凑间距。
    assert "height: auto;" in body
    assert "height: 44px;" not in body
    # 正文与首行徽标共用卡片内边距这条左边界，v1 的下内边距和分隔线要摘掉。
    assert "padding: 0;" in body
    assert "border-top: 0;" in body


def test_memory_layout_gives_the_stacked_queue_column_a_real_row() -> None:
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    layout = _fragment(css, ".memory-layout {", ".memory-layout > .memory-banner {")
    # 窄屏折成单列时左列栈自己撑不出行高（子列 min-height: 0 ⇒ auto 行量成 0px），
    # 整块未出队队列因此不可见；行高必须由容器按 1fr 分。
    assert "grid-auto-rows: minmax(0, 1fr);" in layout


def test_memory_management_view_uses_read_only_queue_endpoints_with_safe_error_messages() -> None:
    api_client_js = "\n".join(
        (REPO_ROOT / name).read_text(encoding="utf-8")
        for name in ("g3ku/web/frontend/client_api/memory.js", "g3ku/web/frontend/client_api/core.js")
    )
    admin_rest_py = (REPO_ROOT / "main/api/admin_rest.py").read_text(encoding="utf-8")
    queue_route = _admin_route_fragment(admin_rest_py, "@router.get('/memory/queue')")
    processed_route = _admin_route_fragment(admin_rest_py, "@router.get('/memory/processed')")
    failed_route = _admin_route_fragment(admin_rest_py, "@router.get('/memory/failed')")

    assert "getMemoryQueue" in api_client_js
    assert '"/api/memory/queue"' in api_client_js
    assert "getMemoryProcessed" in api_client_js
    assert '"/api/memory/processed"' in api_client_js
    assert "getMemoryFailed" in api_client_js
    assert '"/api/memory/failed"' in api_client_js
    assert "memory_queue_read_failed" in api_client_js
    assert "memory_processed_read_failed" in api_client_js
    assert "memory_failed_read_failed" in api_client_js
    assert "memory_manager_unavailable" in api_client_js
    assert "memory_queue_unavailable" in api_client_js
    assert "memory_processed_unavailable" in api_client_js
    assert "memory_failed_unavailable" in api_client_js

    assert "@router.get('/memory/queue')" in admin_rest_py
    assert "@router.get('/memory/processed')" in admin_rest_py
    assert "@router.get('/memory/failed')" in admin_rest_py
    assert "memory_queue_read_failed" in queue_route
    assert "memory_processed_read_failed" in processed_route
    assert "memory_failed_read_failed" in failed_route
    assert "detail=str(exc)" not in queue_route
    assert "detail=str(exc)" not in processed_route
    assert "detail=str(exc)" not in failed_route


def test_memory_management_view_keeps_admin_mutations_hidden_by_default() -> None:
    html_source = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")
    memory_html = _memory_view_fragment(html_source)
    app_js = _memory_frontend_source()

    assert 'id="memory-admin-actions"' in memory_html
    assert 'id="memory-admin-actions" hidden aria-hidden="true"' in memory_html
    assert "data-memory-admin-action" not in memory_html

    assert 'memoryAdminActions: document.getElementById("memory-admin-actions")' in app_js
    assert "function renderMemoryAdminActions()" in app_js
    assert "U.memoryAdminActions.hidden = true;" in app_js
    assert 'U.memoryAdminActions.setAttribute("aria-hidden", "true");' in app_js
    assert "U.memoryAdminActions.replaceChildren();" in app_js
    assert "renderMemoryAdminActions();" in app_js
    assert "data-memory-admin-action" not in app_js
    assert '"/api/memory/admin/retry-head"' not in app_js
    assert "/api/memory/admin/retry-head" not in html_source


def test_memory_failed_panel_is_hidden_by_default_and_gated_by_mutations_flag() -> None:
    html_source = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")
    memory_html = _memory_view_fragment(html_source)
    app_js = _memory_frontend_source()
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    admin_rest_py = (REPO_ROOT / "main/api/admin_rest.py").read_text(encoding="utf-8")

    # 失败记忆板块默认隐藏，仅当存在停车记录时显示
    assert 'id="memory-failed-panel"' in memory_html
    assert 'class="resource-detail-panel memory-column memory-failed-panel" hidden' in memory_html
    assert "处理失败的记忆列表如下，等待手动入队或下一次自动入队" in memory_html
    assert "const hasFailedMemories = S.memoryFailedTotal > 0 || S.memoryFailedItems.length > 0;" in app_js
    assert "U.memoryFailedPanel.hidden = !hasFailedMemories;" in app_js

    # 失败卡片：整体红色 + 右侧重试图标 + 点击查看详情（含错误历史）
    assert "function renderMemoryFailedCard(item)" in app_js
    assert "memory-card-failed" in app_js
    assert 'data-status="failed"' in app_js
    assert "data-memory-failed-retry=" in app_js
    assert 'data-lucide="rotate-ccw"' in app_js
    assert "function memoryFailedErrorHistoryText(item)" in app_js
    assert '"错误历史"' in app_js
    assert ".memory-card.memory-card-failed {" in css
    assert ".memory-failed-retry-btn {" in css

    # 手动重试/放弃按钮受 mutationsEnabled 门控；放弃有二次确认弹窗
    assert "S.memoryFailedMutationsEnabled" in app_js
    actions_js = (REPO_ROOT / "g3ku/web/frontend/memory/actions.js").read_text(encoding="utf-8")
    assert "function requestMemoryFailedDiscard(failedId)" in app_js
    assert 'title: "放弃失败记忆"' in app_js
    assert "function runMemoryFailedAction(action, failedId)" in actions_js
    assert "retryMemoryFailed" in actions_js
    assert "discardMemoryFailed" in actions_js

    # 失败重试/放弃面不受 env 门控（审计 + 前端二次确认即防护），仅遗留 retry-head 保留门控
    assert "@router.post('/memory/failed/{failed_id}/retry')" in admin_rest_py
    assert "@router.post('/memory/failed/{failed_id}/discard')" in admin_rest_py
    retry_route = _admin_route_fragment(admin_rest_py, "@router.post('/memory/failed/{failed_id}/retry')")
    discard_route = _admin_route_fragment(admin_rest_py, "@router.post('/memory/failed/{failed_id}/discard')")
    assert "_memory_admin_mutations_enabled()" not in retry_route
    assert "_memory_admin_mutations_enabled()" not in discard_route
    assert "_mutate_memory_failed_record(" in retry_route
    assert "_mutate_memory_failed_record(" in discard_route
    failed_helper = _fragment(admin_rest_py, "async def _mutate_memory_failed_record(", "@router.post('/memory/failed/{failed_id}/retry')")
    assert "_append_memory_admin_audit_event(" in failed_helper
    retry_head_route = _admin_route_fragment(admin_rest_py, "@router.post('/memory/admin/retry-head')")
    assert "_memory_admin_mutations_enabled()" in retry_head_route


def test_memory_failed_action_reports_progress_with_a_spinning_toast() -> None:
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    api_js = (REPO_ROOT / "g3ku/web/frontend/client_api/memory.js").read_text(encoding="utf-8")

    # 写路径住在 memory/actions.js；它是该文件最后一个函数，切到文件末尾即可。
    actions_js = (REPO_ROOT / "g3ku/web/frontend/memory/actions.js").read_text(encoding="utf-8")
    action_body = actions_js[actions_js.index("async function runMemoryFailedAction(action, failedId)"):]
    # 进行中 toast 必须排在 await 之前发出去，否则这段时间界面就是没有反馈的冻结。
    assert action_body.index("正在删除待处理记忆") < action_body.index("await ApiClient.discardMemoryFailed(")
    assert action_body.index("正在删除待处理记忆") < action_body.index("await ApiClient.retryMemoryFailed(")
    assert "spin: true" in action_body
    assert 'title: "删除成功"' in action_body
    assert 'title: isRetry ? "重试失败" : "放弃失败"' in action_body

    # 旋转弧要真的转：这台机器开着 prefers-reduced-motion，全局规则会把 animation 打成 none，
    # 冻住的弧读起来就是一个静止的圆，等于没有进度反馈。
    assert ".app-toast-icon {" in css
    assert re.search(
        r"@media \(prefers-reduced-motion: reduce\) \{[^}]*\.app-toast-icon[^}]*!important",
        css,
    )

    # 这两次变更会把整本台账全量重写，客户端不能比服务端先放弃再报「失败」。
    discard_call = _fragment(api_js, "async discardMemoryFailed(", "\n    }")
    retry_call = _fragment(api_js, "async retryMemoryFailed(", "\n    }")
    assert "timeoutMs: 30000" in discard_call
    assert "timeoutMs: 30000" in retry_call


def test_memory_browser_edit_mode_adds_guarded_bulk_operations_with_confirm_dialogs() -> None:
    html_source = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")
    app_js = _memory_frontend_source()
    # 方法体住在 client_api/memory.js，api_client.js 只做 domain 拼装——读后者会钉住错误的载体
    memory_api_js = (REPO_ROOT / "g3ku/web/frontend/client_api/memory.js").read_text(encoding="utf-8")
    core_api_js = (REPO_ROOT / "g3ku/web/frontend/client_api/core.js").read_text(encoding="utf-8")
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    admin_rest_py = (REPO_ROOT / "main/api/admin_rest.py").read_text(encoding="utf-8")
    _ = html_source

    # 「编辑」按钮位于关闭按钮旁；点击进入编辑模式后出现 操作 列与批量条
    assert 'id="memory-browser-edit-toggle"' in app_js
    assert 'id="memory-browser-th-actions"' in app_js
    assert "操作</th>" in app_js
    assert 'id="memory-browser-bulk-bar"' in app_js
    assert 'id="memory-browser-select-all"' in app_js
    # 批量条不再常驻提示文案；删除选中按钮为小尺寸
    assert "删除与保存均会弹窗二次确认。" not in app_js
    assert "memory-browser-edit-hint" not in app_js
    assert "memory-browser-bulk-delete" in app_js
    assert ".memory-browser-bulk-delete {" in css
    assert "function toggleMemoryBrowserEditMode()" in app_js
    assert "function memoryBrowserToggleSelectAll(checked)" in app_js
    assert "data-memory-row-select=" in app_js
    assert "data-memory-row-edit=" in app_js
    assert "data-memory-row-delete=" in app_js
    assert "删除选中" in app_js

    # 删除走专用确认对话框。关联笔记是只读列表：归属读 `note_ref` 列，回收由所有权决定，
    # 对话框不提供任何删除笔记的动作。
    delete_fragment = _fragment(app_js, "function requestMemoryBrowserDelete(", "function openMemoryDeleteDialog(")
    assert "openMemoryDeleteDialog(ids)" in delete_fragment
    assert 'id="memory-delete-dialog"' in app_js
    dialog_fragment = _fragment(app_js, "function openMemoryDeleteDialog(memoryIds)", "function closeMemoryDeleteDialog()")
    assert 'String(item?.note_ref || "")' in dialog_fragment
    assert "data-delete-note-expand=" in app_js
    assert "memory-delete-hint" in app_js
    assert ".memory-delete-hint {" in css
    # 不持有 note 的选中项：说明行与空占位整段不出现
    assert "U.memoryBrowserDeleteHint.hidden = !hasNotes" in app_js
    assert "这批记忆没有关联笔记" not in app_js
    assert ".memory-delete-notes-empty" not in css
    # 扫正文判关联笔记那条道已经不成立（记号被写闸禁止、启动时也会被剥掉），整面摘掉
    assert "memoryNoteRefsInText" not in app_js
    assert "data-delete-notes-master" not in app_js
    assert 'data-delete-note-ref="' not in app_js
    assert "同步删除" not in app_js
    assert "仍被其他记忆引用" not in app_js
    assert ".memory-delete-master" not in css
    assert ".memory-delete-note-shared" not in css
    assert "function confirmMemoryDeleteDialog()" in app_js
    assert "function toggleDeleteNoteExpand(ref)" in app_js
    save_fragment = _fragment(app_js, "function requestMemoryBrowserEditSave()", "function toggleMemoryBrowserSort(")
    assert "openConfirm({" in save_fragment
    assert 'title: "保存记忆修改"' in save_fragment

    # 编辑入口受 mutationsEnabled 门控（服务端该标志对新记忆运维面恒为 true）
    assert "S.memoryBrowser.mutationsEnabled" in app_js
    assert "!!S.memoryBrowser.editMode && !!S.memoryBrowser.mutationsEnabled" in app_js

    # API 客户端与后端端点（新记忆运维面不受 env 门控，仅遗留 retry-head 保留）
    assert "updateCurrentMemory" in memory_api_js
    assert "deleteCurrentMemories" in memory_api_js
    assert '"/api/memory/current/update"' in memory_api_js
    assert '"/api/memory/current/delete"' in memory_api_js
    assert "mutationsEnabled: Boolean(data.mutations_enabled" in memory_api_js
    assert "@router.post('/memory/current/update')" in admin_rest_py
    assert "@router.post('/memory/current/delete')" in admin_rest_py
    update_route = _admin_route_fragment(admin_rest_py, "@router.post('/memory/current/update')")
    delete_route = _admin_route_fragment(admin_rest_py, "@router.post('/memory/current/delete')")
    assert "_memory_admin_mutations_enabled()" not in update_route
    assert "_memory_admin_mutations_enabled()" not in delete_route
    assert "_append_memory_admin_audit_event(" in update_route
    assert "_append_memory_admin_audit_event(" in delete_route
    # 删除请求不再携带笔记：界面没有这个动作，端点也不接受这个字段
    assert "note_refs" not in memory_api_js
    assert "note_refs" not in delete_route
    assert "memory_current_update_failed" in core_api_js
    assert "memory_current_delete_failed" in core_api_js

    # 编辑对话框样式
    assert ".memory-browser-edit-dialog {" in css
    assert ".memory-browser-bulk-bar {" in css
    assert ".memory-browser-cell-actions {" in css


def test_memory_processed_card_renders_discarded_rows_as_no_change_status_only() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nthis.__testExports = { renderMemoryProcessedCard };`,
          context,
        );

        const html = context.__testExports.renderMemoryProcessedCard({
          batch_id: "assess_demo",
          op: "assess",
          source_op: "assess",
          status: "discarded",
          discard_reason: "assessed_null",
          processed_at: "2026-04-20T03:26:45+08:00",
          request_count: 1,
          payload_texts: ["window payload"],
          model_chain: ["agpt-5.2"],
          usage: { input_tokens: 1, output_tokens: 2, cache_read_tokens: 0 },
        });

        console.log(JSON.stringify({ html }));
        """
    )

    rendered = str(result["html"])
    # 已废弃/未落地的批次不额外挂状态徽章，只在操作槽给出「保持」胶囊
    assert 'data-status="success"' not in rendered
    assert 'data-op="nochange"' in rendered
    assert 'data-memory-detail-open="processed"' in rendered
    assert "policy-chip" not in rendered
    assert "memory-card-time" in rendered
    assert "memory-card-arrow" in rendered
    assert "保持" in rendered
    assert "已废弃" not in rendered


def test_memory_processed_applied_row_renders_operation_chip_and_time_only() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nthis.__testExports = { renderMemoryProcessedCard };`,
          context,
        );

        const html = context.__testExports.renderMemoryProcessedCard({
          batch_id: "write_demo",
          op: "write",
          source_op: "write",
          status: "applied",
          processed_at: "2026-04-20T03:26:45+08:00",
          request_count: 1,
          payload_texts: ["User prefers concise answers"],
          model_chain: ["agpt-5.2"],
          usage: { input_tokens: 10, output_tokens: 20, cache_read_tokens: 30 },
        });

        console.log(JSON.stringify({ html }));
        """
    )

    rendered = str(result["html"])
    assert 'data-op="add"' in rendered
    assert "增加" in rendered
    assert 'class="status-badge"' not in rendered
    assert "policy-chip" not in rendered
    assert "memory-card-time" in rendered
    assert "memory-card-arrow" in rendered
    assert "input_tokens" not in rendered
    assert "output_tokens" not in rendered


def test_memory_processed_card_prefers_non_readonly_operation_labels_over_applied_status() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nthis.__testExports = { renderMemoryProcessedCard, memoryProcessedOpLabel };`,
          context,
        );

        const writeHtml = context.__testExports.renderMemoryProcessedCard({
          batch_id: "write_demo",
          op: "write",
          source_op: "assess",
          status: "applied",
          processed_at: "2026-04-20T03:26:45+08:00",
        });
        const deleteHtml = context.__testExports.renderMemoryProcessedCard({
          batch_id: "delete_demo",
          op: "delete",
          source_op: "delete",
          status: "applied",
          processed_at: "2026-04-20T03:26:45+08:00",
        });

        console.log(JSON.stringify({
          writeHtml,
          deleteHtml,
          writeLabel: context.__testExports.memoryProcessedOpLabel({ op: "write", source_op: "assess", status: "applied" }),
          deleteLabel: context.__testExports.memoryProcessedOpLabel({ op: "delete", source_op: "delete", status: "applied" }),
        }));
        """
    )

    assert str(result["writeLabel"]) == "增加"
    assert str(result["deleteLabel"]) == "删除"
    assert "已应用" not in str(result["writeHtml"])
    assert "增加" in str(result["writeHtml"])
    assert "删除" in str(result["deleteHtml"])


def test_memory_processed_noop_and_discarded_batches_render_as_no_change() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nthis.__testExports = { renderMemoryProcessedCard, memoryProcessedStatusLabel, memoryProcessedOpLabel };`,
          context,
        );

        const noopItem = {
          batch_id: "noop_demo",
          op: "write",
          source_op: "assess",
          status: "applied",
          noop_reason: "现有长期记忆无需改写或补充。",
          processed_at: "2026-04-23T23:23:37+08:00",
        };
        const discardedItem = {
          batch_id: "discard_demo",
          op: "write",
          source_op: "assess",
          status: "discarded",
          discard_reason: "assessed_null",
          processed_at: "2026-04-23T23:01:56+08:00",
        };
        const satisfiedItem = {
          batch_id: "satisfied_demo",
          op: "delete",
          source_op: "delete",
          status: "applied",
          already_satisfied: "id:F0t50q 已改写为新人设，鲸鱼设定不在当前正文里。",
          processed_at: "2026-04-23T23:01:56+08:00",
        };

        console.log(JSON.stringify({
          noopStatusLabel: context.__testExports.memoryProcessedStatusLabel(noopItem),
          noopOpLabel: context.__testExports.memoryProcessedOpLabel(noopItem),
          noopHtml: context.__testExports.renderMemoryProcessedCard(noopItem),
          discardedStatusLabel: context.__testExports.memoryProcessedStatusLabel(discardedItem),
          discardedOpLabel: context.__testExports.memoryProcessedOpLabel(discardedItem),
          discardedHtml: context.__testExports.renderMemoryProcessedCard(discardedItem),
          satisfiedStatusLabel: context.__testExports.memoryProcessedStatusLabel(satisfiedItem),
          satisfiedOpLabel: context.__testExports.memoryProcessedOpLabel(satisfiedItem),
          satisfiedHtml: context.__testExports.renderMemoryProcessedCard(satisfiedItem),
        }));
        """
    )

    # 详情面板说明批次性质用「无变更」，列表里的操作胶囊只留两字「保持」
    assert str(result["noopStatusLabel"]) == "无变更"
    assert str(result["noopOpLabel"]) == "保持"
    assert 'data-op="nochange"' in str(result["noopHtml"])
    assert "保持" in str(result["noopHtml"])
    assert "无变更" not in str(result["noopHtml"])
    assert "增加" not in str(result["noopHtml"])

    assert str(result["discardedStatusLabel"]) == "无变更"
    assert str(result["discardedOpLabel"]) == "保持"
    assert 'data-op="nochange"' in str(result["discardedHtml"])
    assert "保持" in str(result["discardedHtml"])
    assert "已废弃" not in str(result["discardedHtml"])

    # delete 批次以 already_satisfied 收尾时同样按无变更渲染，不能显示成一次删除
    assert str(result["satisfiedStatusLabel"]) == "无变更"
    assert str(result["satisfiedOpLabel"]) == "保持"
    assert 'data-op="nochange"' in str(result["satisfiedHtml"])
    assert "删除" not in str(result["satisfiedHtml"])


def test_memory_processed_detail_preview_uses_noop_reason_in_summary_slot() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nrenderMemoryDetailPreview = () => {}; this.__testExports = { openMemoryDetailPreview, S };`,
          context,
        );

        context.__testExports.S.memoryProcessedItems = [{
          batch_id: "noop_demo",
          op: "write",
          source_op: "assess",
          status: "applied",
          processed_at: "2026-04-23T23:23:37+08:00",
          payload_texts: ["原始请求内容"],
          document_preview: "---\\nid:demo\\n已有记忆预览",
          model_chain: ["mem"],
          request_count: 1,
          usage: { input_tokens: 1, output_tokens: 2, cache_read_tokens: 3 },
          noop_reason: "候选内容是一次性技术抓包/调用细节，现有长期记忆无需改写或补充。",
        }];

        context.__testExports.openMemoryDetailPreview("processed", "noop_demo");
        const preview = context.__testExports.S.memoryDetailPreview;
        console.log(JSON.stringify({
          fields: preview.fields,
          secondaryTitle: preview.secondaryTitle,
          secondaryText: preview.secondaryText,
        }));
        """
    )

    fields = list(result["fields"])
    assert not any(field["label"] == "无变更原因" for field in fields)
    assert str(result["secondaryTitle"]) == "无变更原因"
    assert "现有长期记忆无需改写或补充" in str(result["secondaryText"])
    assert "---\nid:demo\n已有记忆预览" not in str(result["secondaryText"])
def test_memory_processed_detail_preview_prefers_change_preview_and_uses_change_title() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nrenderMemoryDetailPreview = () => {}; this.__testExports = { openMemoryDetailPreview, S };`,
          context,
        );

        context.__testExports.S.memoryProcessedItems = [{
          batch_id: "rewrite_demo",
          op: "write",
          source_op: "write",
          write_mode: "rewrite",
          status: "applied",
          processed_at: "2026-04-23T23:23:37+08:00",
          payload_texts: ["Original request content"],
          document_preview: "---\\nid:one\\nFirst old memory\\n\\n---\\nid:two\\nSecond old memory",
          change_preview: "修改 Ab12Z9：Use time-content naming for Markdown files.",
          model_chain: ["mem"],
          request_count: 1,
          usage: { input_tokens: 1, output_tokens: 2, cache_read_tokens: 3 },
        }];

        context.__testExports.openMemoryDetailPreview("processed", "rewrite_demo");
        const preview = context.__testExports.S.memoryDetailPreview;
        console.log(JSON.stringify({
          secondaryTitle: preview.secondaryTitle,
          secondaryText: preview.secondaryText,
        }));
        """
    )

    assert str(result["secondaryTitle"]) == "变更内容"
    assert "修改 Ab12Z9" in str(result["secondaryText"])
    assert "First old memory" not in str(result["secondaryText"])


def test_memory_management_view_no_longer_uses_result_summary_wording() -> None:
    app_js = _memory_frontend_source()
    legacy_label = "".join(["结", "果", "摘", "要"])

    assert legacy_label not in app_js
    assert "变更内容" in app_js


def test_memory_processed_card_uses_write_mode_to_render_rewrite_as_modify() -> None:
    result = _run_node_script(
        """
        const fs = require("fs");
        const vm = require("vm");

        const appCode = ["g3ku/web/frontend/resources/store.js", "g3ku/web/frontend/org_graph_app.js", "g3ku/web/frontend/memory/store.js", "g3ku/web/frontend/memory/actions.js", "g3ku/web/frontend/memory/view.js"].map((name) => fs.readFileSync(name, "utf8")).join("\\n");

        class StubElement {}
        class StubHTMLElement extends StubElement {}
        class StubHTMLButtonElement extends StubHTMLElement {}
        class StubHTMLInputElement extends StubHTMLElement {}
        class StubHTMLTextAreaElement extends StubHTMLElement {}
        class StubHTMLSelectElement extends StubHTMLElement {}

        class StubDocument {
          getElementById() { return null; }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          addEventListener() {}
          createElement() { return {}; }
        }

        const context = {
          console,
          setTimeout,
          clearTimeout,
          setInterval,
          clearInterval,
          queueMicrotask,
          navigator: { clipboard: { writeText: async () => {} } },
          location: { protocol: "http:", host: "localhost", pathname: "/org_graph.html" },
          localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
          document: new StubDocument(),
          window: {},
          Element: StubElement,
          HTMLElement: StubHTMLElement,
          HTMLButtonElement: StubHTMLButtonElement,
          HTMLInputElement: StubHTMLInputElement,
          HTMLTextAreaElement: StubHTMLTextAreaElement,
          HTMLSelectElement: StubHTMLSelectElement,
          URLSearchParams,
          URL,
          AbortController,
          fetch: async () => ({ ok: true, json: async () => ({}) }),
          lucide: { createIcons() {} },
          marked: { parse: (value) => String(value) },
          DOMPurify: { sanitize: (value) => String(value) },
          structuredClone: global.structuredClone,
          performance: { now: () => 0 },
          requestAnimationFrame: (callback) => { callback(); return 1; },
          cancelAnimationFrame: () => {},
          WebSocket: function WebSocket() {},
          addEventListener() {},
          removeEventListener() {},
        };
        context.window = context;

        vm.createContext(context);
        vm.runInContext(
          `${appCode}\\nthis.__testExports = { renderMemoryProcessedCard, memoryProcessedOpLabel };`,
          context,
        );

        const rewriteItem = {
          batch_id: "rewrite_demo",
          op: "write",
          source_op: "write",
          write_mode: "rewrite",
          status: "applied",
          processed_at: "2026-04-20T03:26:45+08:00",
        };
        const addItem = {
          batch_id: "add_demo",
          op: "write",
          source_op: "write",
          write_mode: "add",
          status: "applied",
          processed_at: "2026-04-20T03:26:45+08:00",
        };

        console.log(JSON.stringify({
          rewriteLabel: context.__testExports.memoryProcessedOpLabel(rewriteItem),
          addLabel: context.__testExports.memoryProcessedOpLabel(addItem),
          rewriteHtml: context.__testExports.renderMemoryProcessedCard(rewriteItem),
          addHtml: context.__testExports.renderMemoryProcessedCard(addItem),
        }));
        """
    )

    assert str(result["rewriteLabel"]) == "修改"
    assert str(result["addLabel"]) == "增加"
    assert "修改" in str(result["rewriteHtml"])
    assert "增加" in str(result["addHtml"])
    assert "已应用" not in str(result["rewriteHtml"])


def test_memory_processed_card_renders_actual_operations_in_change_order() -> None:
    result = _run_app_script(
        """
        const deleteItem = {
          batch_id: "delete_c4fa73858ba7",
          op: "delete",
          source_op: "delete",
          status: "applied",
          write_mode: "rewrite",
          processed_at: "2026-09-21T15:46:52+08:00",
          changes: [{ type: "delete", memory_id: "8Qc2OF", original_content: "被删掉的旧规则" }],
        };
        const mixedItem = {
          batch_id: "write_mixed_demo",
          op: "write",
          source_op: "write",
          status: "applied",
          write_mode: "mixed",
          processed_at: "2026-09-21T16:00:00+08:00",
          changes: [
            { type: "delete", memory_id: "aaa" },
            { type: "add", memory_id: "bbb", content: "新增规则" },
            { type: "add", memory_id: "ccc", content: "再一条新增" },
            { type: "rewrite", memory_id: "ddd", content: "改后", original_content: "改前" },
            { type: "note_upsert", note_ref: "note_keep", content: "note 正文" },
          ],
        };

        __out.deleteHtml = context.__testExports.renderMemoryProcessedCard(deleteItem);
        __out.mixedHtml = context.__testExports.renderMemoryProcessedCard(mixedItem);
        __out.deleteLabel = context.__testExports.memoryProcessedOpLabel(deleteItem);
        __out.mixedLabel = context.__testExports.memoryProcessedOpLabel(mixedItem);
        __out.mixedKinds = context.__testExports.memoryProcessedOpKinds(mixedItem);
        """,
        ["renderMemoryProcessedCard", "memoryProcessedOpLabel", "memoryProcessedOpKinds"],
    )

    # write_mode=rewrite 的纯删除批次不再显示「修改」
    delete_html = str(result["deleteHtml"])
    assert 'data-op="delete"' in delete_html
    assert "删除" in delete_html
    assert "修改" not in delete_html
    assert str(result["deleteLabel"]) == "删除"

    mixed_html = str(result["mixedHtml"])
    assert list(result["mixedKinds"]) == ["delete", "add", "rewrite", "note_upsert"]
    positions = [mixed_html.index(f'data-op="{kind}"') for kind in ("delete", "add", "rewrite", "note_upsert")]
    assert positions == sorted(positions)
    assert mixed_html.count('class="memory-op-chip"') == 4
    assert "混合变更" not in mixed_html
    assert str(result["mixedLabel"]) == "删除 / 增加 / 修改 / 更新 Note"


def test_delete_reason_renders_from_ops_json_and_stays_hidden_for_history(tmp_path: Path) -> None:
    import importlib

    module = importlib.import_module("g3ku.agent.memory_agent_runtime")
    schema = importlib.import_module("g3ku.config.schema")
    cfg = schema.MemoryToolsConfig()
    cfg.document.compress_trigger_chars = 1_000_000
    cfg.document.compress_target_chars = 900_000
    manager = module.MemoryManager(tmp_path, cfg)
    try:
        old = manager._memory_repo.create_memory(
            memory_body="被删除的旧规则", minimal_memory="旧->规则", source="user",
            from_user=True, now_iso="2026-11-19T10:00:00+08:00",
        )
        manager._memory_repo.create_memory(
            memory_body="保留的新规则", minimal_memory="新->规则", source="user",
            from_user=True, now_iso="2026-11-20T10:00:00+08:00",
        )
        manager._rebuild_memory_snapshot_from_sqlite(now_iso="2026-11-26T09:00:00+08:00")
        session = module._MemoryToolSession(
            snapshot_text=manager.snapshot_text(), notes_dir=manager.notes_dir,
            index_dir=manager.index_dir, batch_op="write",
        )
        staged = session.apply_batch(
            deletes=[1],
            delete_reasons=[{
                "line": 1, "reason": "新规则完整覆盖旧规则的作用域与例外",
                "replacement_line": 2, "authority_basis": "explicit_supersession",
                "scope_match": True, "evidence": "用户明确要求改用新规则",
            }],
        )
        assert staged["ok"] is True, staged
        session.confirm_batch()
        batch = module.MemoryBatch(
            op="write",
            items=[module.MemoryQueueRequest(
                op="write", decision_source="user", payload_text="删除旧规则",
                created_at="2026-11-26T09:00:00+08:00", request_id="delete_reason_ui",
            )],
        )
        validated = manager._build_validated_write_from_apply_batch(
            before_text=manager.snapshot_text(), session=session, batch=batch,
        )
        manager._commit_validated_write(validated)
        manager._append_terminal_history(
            batch=batch, status="applied", op="write",
            processed_at="2026-11-26T09:30:00+08:00", validated=validated,
        )
        ops = [json.loads(line) for line in manager.ops_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        delete_change = next(change for change in ops[-1]["changes"] if change["type"] == "delete")
        assert delete_change["memory_id"] == old["memory_id"]
        assert delete_change["delete_reason"] == "新规则完整覆盖旧规则的作用域与例外"
    finally:
        manager.close()

    result = _run_app_script(
        f"""
        const item = {{ changes: [{json.dumps(delete_change, ensure_ascii=False)}] }};
        const historical = {{ changes: [{{ type: "delete", memory_id: "old", original_content: "旧规则" }}] }};
        __out.html = context.__testExports.renderMemoryChangeList(item.changes);
        __out.historicalHtml = context.__testExports.renderMemoryChangeList(historical.changes);
        """,
        ["renderMemoryChangeList"],
    )
    rendered = str(result["html"])
    assert rendered.index("删除原因") < rendered.index("删除的内容")
    assert "新规则完整覆盖旧规则的作用域与例外" in rendered
    assert "删除原因" not in str(result["historicalHtml"])


def test_note_section_change_renders_status_scope_and_evidence() -> None:
    result = _run_app_script(
        """
        const change = {
          type: "note_section",
          note_ref: "note_reply_policy",
          section_id: "s12ab34cd56ef",
          section_key: "账号与回评硬约束",
          status: "superseded",
          scope_key: "realstory:douyin:reply",
          superseded_by: "s98ab76cd54ef",
          decision_at: "2026-11-20T20:09:00+08:00",
          evidence: "用户明确改为分级选择性回评",
        };
        __out.html = context.__testExports.renderMemoryChangeList([change]);
        """,
        ["renderMemoryChangeList"],
    )
    rendered = str(result["html"])
    assert "Note 段落" in rendered
    assert "账号与回评硬约束" in rendered
    assert "realstory:douyin:reply" in rendered
    assert "用户明确改为分级选择性回评" in rendered
    assert "s98ab76cd54ef" in rendered


def test_consolidation_records_survive_into_the_memory_surfaces() -> None:
    """A retired memory leaves the resident block; the ledger row saying where it went is
    the only place a maintainer can see it, so both must render."""
    result = _run_app_script(
        """
        const item = {
          batch_id: "write_consolidate_demo",
          op: "consolidate",
          source_op: "consolidate",
          status: "applied",
          processed_at: "2026-09-21T16:00:00+08:00",
          category_count: 1,
          changes: [
            { type: "category_note", note_ref: "note_local_env", content: "本机运行环境 / 端口 / 网页 18790。", edits: [] },
            { type: "consolidate", memory_id: "Ab12Z9", note_ref: "note_local_env", original_content: "网页端口是 18790" },
          ],
        };

        __out.cardHtml = context.__testExports.renderMemoryProcessedCard(item);
        __out.label = context.__testExports.memoryProcessedOpLabel(item);
        __out.blocks = context.__testExports.renderMemoryChangeList(item.changes);
        """,
        ["renderMemoryProcessedCard", "memoryProcessedOpLabel", "renderMemoryChangeList"],
    )

    card_html = str(result["cardHtml"])
    assert 'data-op="category_note"' in card_html
    assert 'data-op="consolidate"' in card_html
    assert str(result["label"]) == "归并记忆 / 记忆退场"

    blocks = str(result["blocks"])
    assert "新增内容" not in blocks, "consolidation records must not fall through to the add template"
    assert "本机运行环境" in blocks
    assert "网页端口是 18790" in blocks
    assert "ref:note_local_env" in blocks


def test_reflux_records_survive_into_the_memory_surfaces() -> None:
    """A reflux batch is a machine settlement with no payload; it must still read as one,
    not fall through to the add template or an empty 已应用 card."""
    result = _run_app_script(
        """
        const item = {
          batch_id: "reflux_d05454857b25",
          op: "reflux",
          source_op: "reflux",
          status: "applied",
          processed_at: "2026-12-16T13:17:37+08:00",
          payload_texts: [""],
          changes: [
            { type: "reflux", memory_id: "TfQ1DbIf", content: "退场记忆的正文", passed_count: 0, refresh_count: 0, last_touched_at: "2026-12-16T13:17:37+08:00", rendered_chars: 64 },
            { type: "reflux", memory_id: "Ppz9QoML", passed_count: 2, refresh_count: 1, last_touched_at: "2026-12-16T13:00:00+08:00", rendered_chars: 69 },
          ],
        };

        __out.cardHtml = context.__testExports.renderMemoryProcessedCard(item);
        __out.label = context.__testExports.memoryProcessedOpLabel(item);
        __out.blocks = context.__testExports.renderMemoryChangeList(item.changes);
        """,
        ["renderMemoryProcessedCard", "memoryProcessedOpLabel", "renderMemoryChangeList"],
    )

    card_html = str(result["cardHtml"])
    assert 'data-op="reflux"' in card_html
    assert "记忆回流" in card_html
    assert str(result["label"]) == "记忆回流"

    blocks = str(result["blocks"])
    assert "新增内容" not in blocks, "reflux records must not fall through to the add template"
    assert "记忆回流" in blocks
    assert "退场记忆的正文" in blocks
    assert "TfQ1DbIf" in blocks
    assert "占用 64 字" in blocks
    assert "回到常驻块" in blocks
    # 老台账没存正文时仍按读数说清这一笔，不留一个只有 ID 的空块
    assert "占用 69 字" in blocks


def test_memory_operation_chips_use_one_color_per_operation() -> None:
    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    colors = {}
    for match in re.finditer(r'\.memory-op-chip\[data-op="(\w+)"\]', css):
        brace = css.index("{", match.end())
        block = css[brace:css.index("}", brace)]
        color = re.search(r"color:\s*([^;]+);", block)
        if color:
            colors[match.group(1)] = color.group(1).strip()

    # 每个操作都有自己的着色，只有「摘除整节」与「删一条」按同一风险档共用 danger：
    # 两者都以「一行离开常驻块」结束，不同之处由文字说明。
    assert set(colors) == {
        "add",
        "rewrite",
        "delete",
        "note_upsert",
        "note_edit",
        "note_reaped",
        "category_note",
        "consolidate",
        "reflux",
        "category_purge",
        "compress_for_capacity",
        "nochange",
    }
    assert len(set(colors.values())) == 11
    assert colors["delete"] == colors["category_purge"] == "var(--ui-danger)"
    assert colors["rewrite"] == "var(--ui-warning)"
    assert colors["add"] == "var(--ui-success)"
    assert colors["note_upsert"] == "var(--ui-info)"
    # 记忆退场是黄：它既不是新增也不是删除，而是这条正文搬进了分类 note
    assert colors["consolidate"] == "var(--ui-retire)"
    # 容量降级是机器把渲染换成摘要，谁也没改内容；玫红是这套调色板唯一空着的色相，
    # 用灰色就会和"回收 Note"看起来像同一件事。
    assert colors["compress_for_capacity"] == "#be185d"
    # 记忆回流与记忆退场成对：同一条正文在常驻块与归并区之间来回，紫色对退场的黄。
    assert colors["reflux"] == "#7c3aed"
    # 无变化不与任何操作共用色：它什么也没发生
    assert colors["nochange"] == "var(--ui-text-secondary)"
    assert css.count("--ui-retire:") == 2


def test_note_edit_and_note_reap_records_survive_into_the_memory_surfaces() -> None:
    """The ledger keeps these records precisely so "was a note swept or edited by
    mistake" is answerable; a card that drops the type or a block that falls through to
    the add-template would leave the record unreadable."""
    result = _run_app_script(
        """
        const item = {
          batch_id: "write_note_edit_demo",
          op: "write",
          source_op: "write",
          status: "applied",
          write_mode: "mixed",
          processed_at: "2026-09-21T16:00:00+08:00",
          changes: [
            { type: "note_edit", note_ref: "note_ports", old_text: "127.0.0.1:8788",
              new_text: "127.0.0.1:8799", applied: true, error: "" },
            { type: "note_edit", note_ref: "note_ports", old_text: "这一行不存在",
              new_text: "x", applied: false, error: "old_text not found in note note_ports" },
            { type: "note_edit", note_ref: "note_steps", old_text: "第二步",
              new_text: "", applied: true, error: "" },
            { type: "note_reaped", note_ref: "note_old", reason: "ref_dropped" },
          ],
        };

        __out.cardHtml = context.__testExports.renderMemoryProcessedCard(item);
        __out.label = context.__testExports.memoryProcessedOpLabel(item);
        __out.blocks = context.__testExports.renderMemoryChangeList(item.changes);
        """,
        ["renderMemoryProcessedCard", "memoryProcessedOpLabel", "renderMemoryChangeList"],
    )

    card_html = str(result["cardHtml"])
    assert 'data-op="note_edit"' in card_html
    assert 'data-op="note_reaped"' in card_html
    assert str(result["label"]) == "编辑 Note / 回收 Note"

    blocks = str(result["blocks"])
    assert blocks.count('data-change-type="note_edit"') == 3
    assert "编辑 Note" in blocks and "回收 Note" in blocks
    assert "新增内容" not in blocks, "note changes must not fall through to the add template"
    assert "127.0.0.1:8788" in blocks and "127.0.0.1:8799" in blocks
    assert "old_text not found in note note_ports" in blocks
    assert "已删掉这段" in blocks
    assert "改写后不再指向它" in blocks
    assert "ref:note_old" in blocks


def test_memory_processed_detail_model_chain_shows_the_models_actually_traversed() -> None:
    result = _run_app_script(
        """
        vm.runInContext("renderMemoryDetailPreview = () => {};", context);
        context.__testExports.S.memoryProcessedItems = [
          { batch_id: "degraded_demo", op: "write", status: "applied",
            processed_at: "2026-10-16T18:18:29+08:00", request_count: 1,
            payload_texts: ["原始请求内容"],
            model_chain: ["mem-a", "mem-b", "mem-c"],
            attempted_model_chain: ["mem-a", "mem-b"] },
          { batch_id: "legacy_demo", op: "write", status: "applied",
            processed_at: "2026-10-16T18:18:29+08:00", request_count: 1,
            payload_texts: ["原始请求内容"],
            model_chain: ["mem-a", "mem-b", "mem-c"] },
        ];
        const chainField = (key) => {
          context.__testExports.openMemoryDetailPreview("processed", key);
          return context.__testExports.S.memoryDetailPreview.fields
            .find((field) => field.label === "模型链").value;
        };
        __out.degraded = chainField("degraded_demo");
        __out.legacy = chainField("legacy_demo");
        """,
        ["openMemoryDetailPreview", "S"],
    )

    assert str(result["degraded"]) == "mem-a -> mem-b"
    # 途经账落地之前的记录没有这份数据：宁可空着，也不拿配置整条链冒充"走到了这里"。
    assert str(result["legacy"]) == "-"


def test_memory_detail_request_count_reads_the_usage_counted_rounds_in_both_lanes() -> None:
    """请求数＝这一批把 token 交进 usage 账的发数，三面里都只认那一个读数。

    台账自带的 `request_count` 记的是并入的队列请求条数（实盘 126 行里 125 行是 1），
    退回读它就等于把"发了 3 轮模型"的批次显示成 1 次请求；工件条数也不能当替身，
    报错那一发同样落工件却没进 token 账。
    """
    result = _run_app_script(
        """
        vm.runInContext("renderMemoryDetailPreview = () => {};", context);
        context.__testExports.S.memoryProcessedItems = [
          { batch_id: "walked_demo", op: "write", status: "applied",
            processed_at: "2026-10-16T18:18:29+08:00", request_count: 1,
            payload_texts: ["原始请求内容"],
            usage_counted_requests: 3,
            request_artifact_paths: ["m_1.json", "m_2.json", "m_3.json", "m_4.json"] },
          { batch_id: "no_round_demo", op: "write", status: "discarded",
            processed_at: "2026-10-16T18:18:29+08:00", request_count: 1,
            payload_texts: ["原始请求内容"], usage_counted_requests: 0,
            request_artifact_paths: ["m_1.json"] },
          { batch_id: "legacy_demo", op: "write", status: "applied",
            processed_at: "2026-10-16T18:18:29+08:00", request_count: 1,
            payload_texts: ["原始请求内容"],
            request_artifact_paths: ["m_1.json", "m_2.json"] },
        ];
        context.__testExports.S.memoryFailedItems = [
          { failed_id: "parked_demo", op: "write", status: "parked",
            parked_at: "2026-10-16T18:18:29+08:00",
            request_ids: ["write_a", "write_b"],
            items: [{ request_id: "write_a", payload_text: "甲" },
                    { request_id: "write_b", payload_text: "乙" }],
            usage_counted_requests: 7,
            request_artifact_paths: ["m_9.json"] },
        ];
        const countField = (kind, key) => {
          context.__testExports.openMemoryDetailPreview(kind, key);
          return context.__testExports.S.memoryDetailPreview.fields
            .find((field) => field.label === "请求数").value;
        };
        __out.walked = countField("processed", "walked_demo");
        __out.noRound = countField("processed", "no_round_demo");
        __out.legacy = countField("processed", "legacy_demo");
        __out.parked = countField("failed", "parked_demo");
        """,
        ["openMemoryDetailPreview", "S"],
    )

    assert str(result["walked"]) == "3"
    assert str(result["noRound"]) == "0"
    # 判据落地之前的记录没有这份读数：宁可空着，也不拿工件条数或队列条数冒充请求次数。
    assert str(result["legacy"]) == "-"
    assert str(result["parked"]) == "7"


def test_memory_edit_send_clear_only_when_the_field_actually_changed() -> None:
    """清空最小记忆那一格必须真的发出去：留空＝清空，没动这一格才是不改。

    判据写在两处，任何一处退回旧读法都会把操作员的一次清空变成"保持不变"。
    """
    source = (REPO_ROOT / "g3ku/web/frontend/memory/actions.js").read_text(encoding="utf-8")
    app_js = _memory_frontend_source()

    assert "const minimalChanged = minimal.trim() !== originalMinimal;" in source
    assert 'minimalMemory: minimalChanged ? minimal.trim() : null' in source
    assert "最小记忆（minimal_memory，留空即清空）" in app_js


def test_memory_page_shows_every_source_without_a_scope_selector() -> None:
    """记忆页不再按会话切换：三列读全来源，域标记只出现在详情的基础信息里。"""
    html_source = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")
    memory_html = _memory_view_fragment(html_source)
    store_js = (REPO_ROOT / "g3ku/web/frontend/memory/store.js").read_text(encoding="utf-8")

    assert "memory-scope-select" not in memory_html
    assert '<span class="task-depth-label">会话</span>' not in memory_html
    assert "switchMemoryScope" not in store_js
    assert "memoryScopeKindLabel" not in store_js
    # 三列一律不带域键：带上就退化成单域视图。
    assert 'function memoryScopeQuery() {\n    return "";\n}' in store_js


def test_memory_detail_marks_the_domain_of_each_row() -> None:
    """全局/私有标记挂在详情主标题旁；来源字段只留会话/节点药丸，卡片上不再挂「本地」这类图标。"""
    result = _run_app_script(
        """
        vm.runInContext("renderMemoryDetailPreview = () => {};", context);
        const __ex = context.__testExports;
        __ex.S.memoryProcessedItems = [
          { batch_id: "b_global", op: "write", status: "applied", session_keys: ["web:s1"], domain: "global",
            processed_at: "2026-12-02T10:00:00+08:00", payload_texts: ["甲"] },
        ];
        __ex.S.memoryQueueItems = [
          { request_id: "r1", op: "write", status: "pending", session_key: "ext:qq:group-a", domain: "private", payload_text: "乙" },
        ];
        __ex.openMemoryDetailPreview("processed", "b_global");
        __out.globalDomain = __ex.S.memoryDetailPreview.domainText;
        __out.globalField = __ex.S.memoryDetailPreview.fields[0];
        __ex.openMemoryDetailPreview("queue", "r1");
        __out.privateDomain = __ex.S.memoryDetailPreview.domainText;
        __out.privateField = __ex.S.memoryDetailPreview.fields[0];
        __out.card = __ex.renderMemoryProcessedCard({ batch_id: "b1", status: "applied", source_op: "write", domain: "private" });
        __out.chip = __ex.renderMemoryDetailFieldValue(__out.privateField);
        """,
        ["openMemoryDetailPreview", "renderMemoryProcessedCard", "renderMemoryDetailFieldValue", "S"],
    )

    assert result["globalDomain"] == "全局"
    assert result["privateDomain"] == "私有"
    assert "domainText" not in result["globalField"]
    assert "domainText" not in result["privateField"]
    assert "memory-scope-chip" not in str(result["card"])
    assert "memory-detail-domain-chip" not in str(result["chip"])

    app_js = _memory_frontend_source()
    assert 'id="memory-detail-preview-domain" class="memory-detail-domain-chip" hidden' in app_js
    assert "U.memoryDetailDomain.dataset.memoryDomain" in app_js


def test_memory_processed_surfaces_mark_merged_batches_separately_from_round_count() -> None:
    """合并条数＝并入这一批的队列请求条数，请求数＝模型发数，两个读数不许互相冒充。

    单条批次不挂徽标：每条记录都挂一颗"合并 1 条"等于没有信息。
    """
    result = _run_app_script(
        """
        vm.runInContext("renderMemoryDetailPreview = () => {};", context);
        const __ex = context.__testExports;
        __ex.S.memoryProcessedItems = [
          { batch_id: "merged_demo", op: "write", status: "applied",
            processed_at: "2026-11-24T10:00:00+08:00", request_count: 8,
            payload_texts: ["甲"], usage_counted_requests: 2 },
          { batch_id: "single_demo", op: "write", status: "applied",
            processed_at: "2026-11-24T10:00:00+08:00", request_count: 1,
            payload_texts: ["乙"], usage_counted_requests: 2 },
        ];
        __out.mergedCard = __ex.renderMemoryProcessedCard(__ex.S.memoryProcessedItems[0]);
        __out.singleCard = __ex.renderMemoryProcessedCard(__ex.S.memoryProcessedItems[1]);
        const field = (key, label) => {
          __ex.openMemoryDetailPreview("processed", key);
          const found = __ex.S.memoryDetailPreview.fields.find((item) => item.label === label);
          return found ? found.value : null;
        };
        __out.mergedRounds = field("merged_demo", "请求数");
        __out.mergedCount = field("merged_demo", "合并条数");
        __out.singleCount = field("single_demo", "合并条数");
        """,
        ["renderMemoryProcessedCard", "openMemoryDetailPreview", "S"],
    )

    assert "memory-merged-chip" in str(result["mergedCard"])
    assert "合并 8 条" in str(result["mergedCard"])
    assert "memory-merged-chip" not in str(result["singleCard"])
    assert str(result["mergedRounds"]) == "2"
    assert str(result["mergedCount"]) == "8 条队列请求"
    assert result["singleCount"] is None

    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    assert ".memory-merged-chip {" in css


def test_dream_rows_render_readable_scope_not_raw_id_json() -> None:
    result = _run_app_script(
        """
        const scope = {
          cluster_key: "memory:abc",
          reason: "recent_revision_family",
          base_revision: 75,
          memories: [
            { memory_id: "abc", line: 1, body: "resident body", note_ref: "note_play_x", retired_into: "", missing: false },
            { memory_id: "def", line: null, body: "retired body", note_ref: "", retired_into: "note_cat_y", missing: false },
            { memory_id: "gone", line: null, body: "", note_ref: "", retired_into: "", missing: true },
          ],
          notes: [ { ref: "note_play_x", kind: "ordinary", exists: true } ],
        };
        const item = { op: "dream", trigger_sources: ["dream_cli"], dream_scope: scope, payload_text: JSON.stringify(scope) };
        __out.scopeHtml = context.__testExports.renderMemoryDreamScope(scope, context.__testExports.memoryDreamTriggerLabel(item));
        __out.reason = context.__testExports.memoryDreamReasonLabel(scope.reason);
        __out.trigger = context.__testExports.memoryDreamTriggerLabel(item);
        __out.queueHtml = context.__testExports.renderMemoryQueueCard(item);
        """,
        ["renderMemoryDreamScope", "memoryDreamReasonLabel", "memoryDreamTriggerLabel", "renderMemoryQueueCard"],
    )

    scope_html = str(result["scopeHtml"])
    assert "第 1 行" in scope_html
    assert "resident body" in scope_html
    assert "已退场→note_cat_y" in scope_html
    assert "已删除" in scope_html
    assert 'data-memory-note-ref="note_play_x"' in scope_html
    assert "最近修订族" in scope_html
    assert "手动整理" in scope_html
    assert str(result["reason"]) == "最近修订族"
    assert str(result["trigger"]) == "手动整理"

    queue_html = str(result["queueHtml"])
    assert "整理簇：3 条记忆 / 1 份笔记" in queue_html
    assert "cluster_key" not in queue_html

    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    assert ".memory-dream-scope {" in css
    assert ".memory-dream-raw" in css


def test_full_dream_rows_render_library_summary_and_trigger_reason() -> None:
    result = _run_app_script(
        """
        const scope = {
          mode: "full",
          scope_key: "full",
          reason: "change_threshold",
          base_revision: 42,
          memory_count: 338,
          note_count: 194,
        };
        const item = {
          op: "dream",
          trigger_sources: ["dream_scheduler"],
          dream_scope: scope,
          payload_text: JSON.stringify({ mode: "full", memory_ids: new Array(338).fill("mem_id"), note_refs: [] }),
        };
        __out.reason = context.__testExports.memoryDreamReasonLabel("change_threshold");
        __out.scopeHtml = context.__testExports.renderMemoryDreamScope(scope, context.__testExports.memoryDreamTriggerLabel(item));
        __out.queueHtml = context.__testExports.renderMemoryQueueCard(item);
        """,
        ["renderMemoryDreamScope", "memoryDreamReasonLabel", "memoryDreamTriggerLabel", "renderMemoryQueueCard"],
    )

    scope_html = str(result["scopeHtml"])
    assert "全量整理" in scope_html
    assert "触发原因：阈值触发" in scope_html
    assert "338 条常驻记忆 / 194 份笔记" in scope_html
    assert "自动调度" in scope_html
    assert str(result["reason"]) == "阈值触发"

    queue_html = str(result["queueHtml"])
    assert "全量整理：338 条记忆 / 194 份笔记 · 阈值触发" in queue_html
    assert "memory_id" not in queue_html
    assert '"mode"' not in queue_html


def test_dream_phase_progress_and_partial_plan_summary_are_visible() -> None:
    result = _run_app_script(
        """
        const __ex = context.__testExports;
        __ex.S.memoryQueueCancelBusy = "";
        __out.queue = __ex.renderMemoryQueueCard({
          request_id: "dream_live",
          op: "dream",
          status: "processing",
          created_at: "2026-11-27T19:00:00+08:00",
          live_progress: {
            rounds: 7,
            usage: { input_tokens: 100, output_tokens: 20, cache_read_tokens: 50 },
            phase: "apply",
            group_index: 2,
            group_total: 5,
            group_id: "g2",
          },
        });
        __out.processed = __ex.renderMemoryProcessedCard({
          batch_id: "dream_partial",
          op: "dream",
          status: "partially_applied",
          processed_at: "2026-11-27T19:10:00+08:00",
          changes: [{ type: "delete", memory_id: "m1", original_content: "old" }],
          dream_plan_summary: { groups_total: 2, groups_applied: 1, groups_failed: 1 },
          dream_group_results: [{ group_id: "g1", status: "applied" }],
        });
        """,
        ["renderMemoryQueueCard", "renderMemoryProcessedCard", "S"],
    )
    queue_html = str(result["queue"])
    processed_html = str(result["processed"])
    assert "落地 2/5" in queue_html
    assert "已提交的整理组会保留" in queue_html
    assert "部分应用" in processed_html
    assert "整理组 1/2" in processed_html


def test_memory_queue_cards_carry_cancel_cross_and_browser_owns_dream_button() -> None:
    html_source = (REPO_ROOT / "g3ku/web/frontend/org_graph.html").read_text(encoding="utf-8")
    memory_html = _memory_view_fragment(html_source)
    view_js = (REPO_ROOT / "g3ku/web/frontend/memory/view.js").read_text(encoding="utf-8")
    # 整理/归并入口搬进「查看记忆」窗口，作用范围跟随窗口里选中的域。
    assert 'id="memory-dream-btn"' not in memory_html
    assert 'id="memory-index-notes-btn"' not in memory_html
    assert 'id="memory-browser-dream"' in view_js
    # 归并不再产出分类 note，浏览面里没有「已归并记忆」这一档。
    assert 'id="memory-browser-index-notes"' not in view_js
    assert ">整理记忆</button>" in view_js
    assert ">已归并记忆</button>" not in view_js

    result = _run_app_script(
        """
        const __ex = context.__testExports;
        __ex.S.memoryQueueCancelBusy = "";
        __out.pending = __ex.renderMemoryQueueCard({ request_id: "write_1", op: "write", status: "pending", payload_text: "记住甲", created_at: "2026-11-27T09:00:00+08:00" });
        __out.processing = __ex.renderMemoryQueueCard({ request_id: "write_2", op: "write", status: "processing", payload_text: "记住乙", created_at: "2026-11-27T09:00:00+08:00", live_progress: { rounds: 4, usage: { input_tokens: 1200, output_tokens: 300, cache_read_tokens: 800 } } });
        __out.cancelling = __ex.renderMemoryQueueCard({ request_id: "write_3", op: "write", status: "processing", cancel_requested: true, payload_text: "记住丙", created_at: "2026-11-27T09:00:00+08:00", live_progress: { rounds: 2, usage: {} } });
        """,
        ["renderMemoryQueueCard", "S"],
    )
    pending = str(result["pending"])
    processing = str(result["processing"])
    cancelling = str(result["cancelling"])
    # 取消按钮在右下角 footer，不再是头部叉号
    assert "memory-card-footer" in pending
    assert 'data-memory-queue-cancel="write_1"' in pending
    assert ">取消请求</button>" in pending
    assert "data-lucide=\"x\"" not in pending
    pending_btn = pending.split('data-memory-queue-cancel="write_1"')[1].split("</button>")[0]
    assert " disabled" not in pending_btn
    # 处理中：按钮为「取消处理」且可点，头部显示实时轮次/token 而非来源文案
    assert 'data-memory-queue-cancel="write_2"' in processing
    assert ">取消处理</button>" in processing
    processing_btn = processing.split('data-memory-queue-cancel="write_2"')[1].split("</button>")[0]
    assert " disabled" not in processing_btn
    assert "第 4 轮 · 入 1200 / 出 300 / 缓存 800" in processing
    assert "工具调用" not in processing
    assert "memory-card-live" in processing
    # 已请求取消：状态徽标与按钮都显示「取消中」，按钮禁用
    assert "取消中" in cancelling
    assert 'data-status="processing"' in cancelling
    cancelling_btn = cancelling.split('data-memory-queue-cancel="write_3"')[1].split("</button>")[0]
    assert " disabled" in cancelling_btn
    assert ">取消中</button>" in cancelling

    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    assert ".memory-queue-cancel-btn {" in css
    assert ".memory-card-footer {" in css
    assert ".memory-card-live {" in css
    app_js = _memory_frontend_source()
    assert "function runMemoryDreamTrigger()" in app_js
    assert "function runMemoryQueueCancel(" in app_js
    assert "function requestMemoryQueueCancel(" in app_js
    assert "U.memoryBrowserDream?.addEventListener" in app_js
    assert "data-memory-queue-cancel" in app_js


def test_memory_detail_source_points_back_to_the_session_or_node() -> None:
    """基础信息不再重复标题下的请求/批次 ID；原位置给「来源」，值是与节点详情消息行同款的会话/节点药丸。

    节点道写入优先指回节点（节点比会话更精确），内部调度（整理/归并）没有可跳转目标，
    退回卡片同款来源文案。
    """
    result = _run_app_script(
        """
        vm.runInContext("renderMemoryDetailPreview = () => {};", context);
        const __ex = context.__testExports;
        __ex.S.memoryQueueItems = [
          { request_id: "q_session", op: "write", status: "pending", session_key: "web:s1",
            decision_source: "user", payload_text: "甲" },
          { request_id: "q_node", op: "write", status: "pending", session_key: "web:s1",
            node_id: "node123", task_id: "task9", decision_source: "user", payload_text: "乙" },
          { request_id: "q_dream", op: "dream", status: "pending", trigger_source: "dream_cli",
            payload_text: "{}" },
          { request_id: "q_admin", op: "write", status: "pending", session_key: "internal:memory_admin",
            decision_source: "user", payload_text: "丙" },
          { request_id: "q_ext", op: "write", status: "pending",
            session_key: "ext:qq-official-19035295f8a8001865631301",
            decision_source: "user", payload_text: "丁" },
        ];
        __ex.S.memoryProcessedItems = [
          { batch_id: "p_mixed", op: "write", status: "applied",
            processed_at: "2026-12-02T10:00:00+08:00",
            request_ids: ["a", "b", "c"],
            session_keys: ["web:s1", "", "web:s1"],
            node_ids: ["", "node123", ""],
            task_ids: ["", "task9", ""],
            decision_sources: ["user", "user", "self"] },
        ];
        const field = (kind, key) => {
          __ex.openMemoryDetailPreview(kind, key);
          return __ex.S.memoryDetailPreview.fields[0];
        };
        __out.queueSession = field("queue", "q_session");
        __out.queueNode = field("queue", "q_node");
        __out.queueDream = field("queue", "q_dream");
        __out.queueAdmin = field("queue", "q_admin");
        __out.processed = field("processed", "p_mixed");
        __ex.openMemoryDetailPreview("queue", "q_node");
        __out.queueLabels = __ex.S.memoryDetailPreview.fields.map((item) => item.label);
        __ex.openMemoryDetailPreview("processed", "p_mixed");
        __out.processedLabels = __ex.S.memoryDetailPreview.fields.map((item) => item.label);
        __out.nodeFieldHtml = __ex.renderMemoryDetailFieldValue(field("queue", "q_node"));
        __out.sessionFieldHtml = __ex.renderMemoryDetailFieldValue(field("queue", "q_session"));
        __out.extFieldHtml = __ex.renderMemoryDetailFieldValue(field("queue", "q_ext"));
        __out.plainFieldHtml = __ex.renderMemoryDetailFieldValue({ label: "来源", value: "内部调度", links: [] });
        """,
        ["openMemoryDetailPreview", "renderMemoryDetailFieldValue", "S"],
    )

    queue_session = result["queueSession"]
    assert queue_session["label"] == "来源"
    assert queue_session["links"] == [{"kind": "session", "id": "web:s1", "taskId": ""}]
    assert queue_session["value"] == "web:s1"

    queue_node = result["queueNode"]
    assert queue_node["links"] == [{"kind": "node", "id": "node123", "taskId": "task9"}]

    # 整理/归并没有会话/节点可跳，标注内部调度
    queue_dream = result["queueDream"]
    assert queue_dream["links"] == []
    assert queue_dream["value"] == "内部调度"

    # 内部管理会话不是可跳转的真实会话，按来源文案兜底
    queue_admin = result["queueAdmin"]
    assert queue_admin["links"] == []
    assert queue_admin["value"] == "用户指令"

    processed = result["processed"]
    assert processed["label"] == "来源"
    # 同一会话在多条请求里出现只挂一个按钮；顺序跟随 request_ids
    assert processed["links"] == [
        {"kind": "session", "id": "web:s1", "taskId": ""},
        {"kind": "node", "id": "node123", "taskId": "task9"},
    ]

    queue_labels = list(result["queueLabels"])
    assert "请求" not in queue_labels
    assert "状态" in queue_labels
    processed_labels = list(result["processedLabels"])
    assert "批次" not in processed_labels
    assert "状态" in processed_labels

    node_html = str(result["nodeFieldHtml"])
    assert 'class="task-node-ref"' in node_html
    assert 'data-memory-source-jump="node"' in node_html
    assert 'data-memory-source-id="node123"' in node_html
    assert 'data-memory-source-task="task9"' in node_html
    assert "打开节点 node123" in node_html
    assert '<span class="task-node-ref-type">节点</span>' in node_html
    assert '<span class="task-node-ref-id">node123</span>' in node_html
    session_html = str(result["sessionFieldHtml"])
    assert 'data-memory-source-jump="session"' in session_html
    assert 'data-memory-source-id="web:s1"' in session_html
    assert "打开会话 web:s1" in session_html
    assert '<span class="task-node-ref-type">会话</span>' in session_html
    assert '<span class="task-node-ref-id">s1</span>' in session_html
    # 长会话键只露短 id（与节点详情消息行的会话药丸同一取值），完整键留在 title
    ext_html = str(result["extFieldHtml"])
    assert 'data-memory-source-id="ext:qq-official-19035295f8a8001865631301"' in ext_html
    assert "打开会话 ext:qq-official-19035295f8a8001865631301" in ext_html
    assert '<span class="task-node-ref-id">qq-official-</span>' in ext_html
    assert "内部调度" in str(result["plainFieldHtml"])
    assert "task-node-ref" not in str(result["plainFieldHtml"])

    css = (REPO_ROOT / "g3ku/web/frontend/org_graph.css").read_text(encoding="utf-8")
    assert ".memory-source-link {" not in css
    assert ".memory-detail-preview-source-links {" in css
    assert ".memory-detail-preview-title-row {" in css


def test_processed_detail_shows_processing_duration_instead_of_start_time() -> None:
    result = _run_app_script(
        """
        vm.runInContext("renderMemoryDetailPreview = () => {};", context);
        const __ex = context.__testExports;
        __ex.S.memoryProcessedItems = [{
          batch_id: "b1", op: "write", status: "applied",
          processed_at: "2026-11-27T10:00:00+08:00",
          started_at: "2026-11-27T09:58:30+08:00",
          processing_duration_ms: 90000,
          payload_texts: ["甲"], usage_counted_requests: 1,
        }];
        __ex.openMemoryDetailPreview("processed", "b1");
        __out.fields = __ex.S.memoryDetailPreview.fields;
        __out.hour = __ex.memoryProcessedDurationText({ processing_duration_ms: 3723000 });
        __out.seconds = __ex.memoryProcessedDurationText({ processing_duration_ms: 45000 });
        __out.fallback = __ex.memoryProcessedDurationText({ started_at: "2026-11-27T09:00:00+08:00", processed_at: "2026-11-27T09:00:20+08:00" });
        """,
        ["openMemoryDetailPreview", "memoryProcessedDurationText", "S"],
    )
    fields = {item["label"]: item["value"] for item in result["fields"]}
    assert fields["处理时长"] == "1 分 30 秒"
    assert "处理时间" not in fields
    assert result["hour"] == "1 时 2 分"
    assert result["seconds"] == "45 秒"
    assert result["fallback"] == "20 秒"


def test_the_retired_memory_browser_is_wired_with_search_and_paging() -> None:
    view_js = (REPO_ROOT / "g3ku/web/frontend/memory/view.js").read_text(encoding="utf-8")
    api_js = (REPO_ROOT / "g3ku/web/frontend/client_api/memory.js").read_text(encoding="utf-8")

    assert 'id="memory-browser-retired"' in view_js
    assert "async function openMemoryRetiredBrowser()" in view_js
    assert "async function loadMemoryRetired()" in view_js
    assert 'id="memory-retired-search"' in view_js
    assert "data-memory-retired-prev" in view_js and "data-memory-retired-next" in view_js
    assert "async listRetiredMemories(" in api_js
    assert '"/api/memory/retired"' in api_js

