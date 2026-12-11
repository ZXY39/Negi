from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest
from playwright.sync_api import Route, sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = (REPO_ROOT / "g3ku" / "web" / "frontend").resolve()


def _api_response(route: Route) -> None:
    path = urlparse(route.request.url).path
    if path == "/api/bootstrap/status":
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": True, "item": {"mode": "locked", "auto_unlock": False}}),
        )
        return
    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "item": {}}))


def _asset_response(route: Route) -> None:
    path = urlparse(route.request.url).path
    if path.startswith("/api/"):
        _api_response(route)
        return
    if path == "/favicon.ico":
        route.fulfill(status=204)
        return
    relative = unquote(path).lstrip("/") or "org_graph.html"
    candidate = (FRONTEND_DIR / relative).resolve()
    if candidate != FRONTEND_DIR and FRONTEND_DIR not in candidate.parents:
        route.fulfill(status=404, body="not found")
        return
    if not candidate.is_file():
        route.fulfill(status=404, body="not found")
        return
    content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
    route.fulfill(
        status=200,
        content_type=content_type,
        body=candidate.read_bytes(),
        headers={"Cache-Control": "no-store"},
    )


@pytest.fixture()
def browser_page():
    errors: list[str] = []
    with sync_playwright() as playwright:
        channel = os.environ.get("NEGI_BROWSER_CHANNEL", "msedge")
        try:
            browser = playwright.chromium.launch(channel=channel, headless=True)
        except Exception as error:
            pytest.skip(f"browser channel {channel!r} is unavailable: {error}")
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.route("**/*", _asset_response)
        page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
        page.on(
            "console",
            lambda message: errors.append(f"console: {message.text} @ {message.location.get('url', '')}")
            if message.type == "error"
            else None,
        )
        page.goto("http://negi.test/org_graph.html", wait_until="load")
        page.wait_for_load_state("networkidle")
        page.wait_for_function("window.G3kuBoot?.getStatus()?.mode === 'locked'")
        try:
            yield page
        finally:
            page.wait_for_load_state("networkidle")
            assert errors == [], errors
            context.close()
            browser.close()


def test_scrolling_the_pinned_thinking_pane_disengages_feed_follow(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-thinking-scroll';
            S.ceoFeedRenderSessionId = 'browser-thinking-scroll';
            const longText = Array.from({ length: 80 }, (_, index) => `历史消息第 ${index} 行`).join('\\n');
            addCeoUserMessage(longText, { scrollMode: 'bottom' });
            scrollCeoFeedToBottom();
            const feedDelta = (seq) => applyCeoReasoningDelta({
                turn_id: '', attempt: 1, seq,
                delta: `${seq === 1 ? '' : '\\n'}思考片段 ${seq} ${'x'.repeat(140)}`,
                chars: seq * 140, est_tokens: seq * 35, seconds: seq, source: 'user',
            }, { sessionId: activeSessionId() });
            for (let seq = 1; seq <= 8; seq += 1) feedDelta(seq);
            const line = document.querySelector('.ceo-thinking-line');
            const head = line.querySelector('.ceo-thinking-line-head');
            head.click();
            const pane = line.querySelector('.ceo-thinking-line-pane');
            // 渲染层把思考窗钉在尾巴上：这一下派发的 scroll 不算用户手势。
            pane.scrollTop = pane.scrollHeight;
            pane.dispatchEvent(new Event('scroll'));
            const pinned = {
                follow: S.ceoFeedFollowLatest !== false,
                paneOverflow: pane.scrollHeight - pane.clientHeight,
                paneTop: Math.round(pane.scrollTop),
            };
            const feedTopBefore = Math.round(U.ceoFeed.scrollTop);
            // 用户把思考窗从尾巴上滚开。
            pane.scrollTop = Math.max(0, pane.scrollTop - 60);
            pane.dispatchEvent(new Event('scroll'));
            const afterUserScroll = {
                follow: S.ceoFeedFollowLatest !== false,
                paneTop: Math.round(pane.scrollTop),
            };
            // 后续思考帧不得再把会话面拽回底部，也不得把窗重新钉回尾巴。
            feedDelta(9);
            feedDelta(10);
            const afterMoreFrames = {
                follow: S.ceoFeedFollowLatest !== false,
                feedTop: Math.round(U.ceoFeed.scrollTop),
                feedTopBefore,
                paneTop: Math.round(pane.scrollTop),
                paneTail: Math.round(pane.scrollHeight - pane.clientHeight),
            };
            await whenTraceHydrationSettled();
            return { pinned, afterUserScroll, afterMoreFrames };
        }"""
    )

    assert result["pinned"]["follow"] is True
    assert result["pinned"]["paneOverflow"] > 0
    assert result["pinned"]["paneTop"] > 0
    assert result["afterUserScroll"]["follow"] is False
    assert result["afterUserScroll"]["paneTop"] < result["pinned"]["paneTop"]
    assert result["afterMoreFrames"]["follow"] is False
    assert result["afterMoreFrames"]["feedTop"] == result["afterMoreFrames"]["feedTopBefore"]
    assert result["afterMoreFrames"]["paneTop"] == result["afterUserScroll"]["paneTop"]
