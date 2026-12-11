from __future__ import annotations

import json
import os
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlparse

import pytest
from playwright.sync_api import Route, sync_playwright

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_DIR = REPO_ROOT / "g3ku" / "web" / "frontend"


class FrontendHandler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


@contextmanager
def frontend_server():
    handler = partial(FrontendHandler, directory=str(FRONTEND_DIR))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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


@pytest.fixture()
def browser_page():
    errors: list[str] = []
    with frontend_server() as base_url, sync_playwright() as playwright:
        channel = os.environ.get("NEGI_BROWSER_CHANNEL", "msedge")
        try:
            browser = playwright.chromium.launch(channel=channel, headless=True)
        except Exception as error:
            pytest.skip(f"browser channel {channel!r} is unavailable: {error}")
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.route("**/api/**", _api_response)
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204))
        page.on("pageerror", lambda error: errors.append(f"pageerror: {error}"))
        page.on(
            "console",
            lambda message: errors.append(f"console: {message.text}") if message.type == "error" else None,
        )
        page.goto(f"{base_url}/org_graph.html", wait_until="load")
        page.wait_for_function("window.G3kuBoot?.getStatus()?.mode === 'locked'")
        try:
            yield page
        finally:
            assert errors == []
            context.close()
            browser.close()


def test_drag_to_bottom_rearms_follow_inside_programmatic_window(browser_page):
    result = browser_page.evaluate(
        """() => {
            const originalFeed = U.ceoFeed;
            const originalButton = U.ceoScrollToLatestBtn;
            const originalFollow = S.ceoFeedFollowLatest;
            const makeFeed = (height) => {
                const feed = document.createElement('div');
                feed.style.cssText = 'position:fixed;left:0;top:0;width:320px;height:200px;overflow:auto;z-index:2147483647;background:#fff;';
                const content = document.createElement('div');
                content.style.height = `${height}px`;
                feed.appendChild(content);
                document.body.appendChild(feed);
                feed.addEventListener('scroll', handleCeoFeedScrollEvent, { passive: true });
                return { feed, content };
            };
            const gap = (feed) => feed.scrollHeight - feed.scrollTop - feed.clientHeight;
            const out = {};
            try {
                const { feed, content } = makeFeed(1000);
                U.ceoFeed = feed;
                U.ceoScrollToLatestBtn = { hidden: true, classList: { toggle() {} } };
                S.ceoFeedFollowLatest = false;
                feed.scrollTop = 300;
                markCeoFeedProgrammaticScroll();
                handleCeoFeedUserGesture({ type: 'pointerdown', target: feed });
                feed.scrollTop = feed.scrollHeight - feed.clientHeight - 10;
                feed.dispatchEvent(new Event('scroll'));
                out.returnFollow = S.ceoFeedFollowLatest;
                out.returnGap = gap(feed);
                mutateCeoFeed(() => { content.style.height = '800px'; }, { scrollMode: 'preserve' });
                out.shrinkFollow = S.ceoFeedFollowLatest;
                out.shrinkGap = gap(feed);
                feed.remove();
            } finally {
                U.ceoFeed = originalFeed;
                U.ceoScrollToLatestBtn = originalButton;
                S.ceoFeedFollowLatest = originalFollow;
            }
            return out;
        }"""
    )

    assert result == {
        "returnFollow": True,
        "returnGap": 0,
        "shrinkFollow": True,
        "shrinkGap": 0,
    }


def test_real_page_renders_tool_rail_from_ledger(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-rail';
            S.ceoFeedRenderSessionId = 'browser-rail';
            S.ceoFeedFollowLatest = false;
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const tool = (callId, purpose) => ({
                tool_call_id: callId,
                tool_name: 'exec',
                status: 'success',
                started_at: '2026-12-11T09:00:00Z',
                finished_at: '2026-12-11T09:00:01Z',
                arguments_text: JSON.stringify({ command: `echo ${purpose}`, purpose }),
                output_text: `${purpose} output`,
            });
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('call-a|fc-a', 'A')] }]);
            renderCeoTurnsIntoTurn(turn, [
                { seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('call-a|fc-a', 'A')] },
                { seq: 2, turn_id: 'turn-2', text: '', status: 'completed', tools: [tool('call-b|fc-b', 'B')] },
            ]);
            await whenTraceHydrationSettled();
            return {
                groups: turn.listEl.querySelectorAll('.task-trace-step').length,
                rounds: turn.listEl.querySelectorAll('.task-trace-round-group').length,
                chips: turn.listEl.querySelectorAll('.task-trace-round-chip').length,
                panels: turn.listEl.querySelectorAll('.task-trace-round-panel').length,
                callIds: Array.from(turn.listEl.querySelectorAll('.task-trace-round-chip')).map((chip) => chip.dataset.toolCallId),
            };
        }"""
    )

    assert result == {
        "groups": 1,
        "rounds": 2,
        "chips": 2,
        "panels": 2,
        "callIds": ["call-a|fc-a", "call-b|fc-b"],
    }
