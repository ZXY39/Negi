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

SETUP = """
() => {
    document.getElementById('boot-shell').hidden = true;
    document.getElementById('app-layout').classList.remove('boot-hidden');
    U.ceoFeed.replaceChildren();
    S.activeSessionId = 'browser-feed-follow';
    S.ceoFeedRenderSessionId = 'browser-feed-follow';
    const longText = Array.from({ length: 80 }, (_, index) => `历史消息第 ${index} 行`).join('\\n');
    addCeoUserMessage(longText, { scrollMode: 'bottom' });
    scrollCeoFeedToBottom();
    bindCeoFeedAndNav();
    window.__feedState = () => ({
        follow: S.ceoFeedFollowLatest !== false,
        top: Math.round(U.ceoFeed.scrollTop),
        maxTop: Math.round(ceoFeedMaxScrollTop(U.ceoFeed)),
    });
    window.__startReasoning = () => {
        let seq = 0;
        window.__deltaTimer = setInterval(() => {
            seq += 1;
            applyCeoReasoningDelta({
                turn_id: '', attempt: 1, seq,
                delta: `${seq % 3 === 0 ? '\\n' : ''}思考片段 ${seq} ${'x'.repeat((seq % 5) * 30)}`,
                chars: seq * 10, est_tokens: seq * 3, seconds: seq * 0.2, source: 'user',
            }, { sessionId: activeSessionId() });
        }, 120);
    };
    window.__stopReasoning = () => clearInterval(window.__deltaTimer);
    return { state: window.__feedState(), rect: U.ceoFeed.getBoundingClientRect().toJSON() };
}
"""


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


@pytest.fixture()
def touch_page():
    errors: list[str] = []
    with sync_playwright() as playwright:
        channel = os.environ.get("NEGI_BROWSER_CHANNEL", "msedge")
        try:
            browser = playwright.chromium.launch(channel=channel, headless=True)
        except Exception as error:
            pytest.skip(f"browser channel {channel!r} is unavailable: {error}")
        context = browser.new_context(viewport={"width": 1280, "height": 900}, has_touch=True)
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


def _setup(browser_page):
    setup = browser_page.evaluate(SETUP)
    browser_page.wait_for_timeout(300)
    rect = setup["rect"]
    browser_page.mouse.move(rect["x"] + 200, rect["y"] + 300)
    browser_page.wait_for_timeout(150)
    return setup


def test_small_upward_wheel_from_the_bottom_is_not_undone(browser_page):
    _setup(browser_page)
    browser_page.evaluate("window.__startReasoning()")
    browser_page.wait_for_timeout(1200)
    before = browser_page.evaluate("window.__feedState()")
    browser_page.mouse.wheel(0, -30)
    browser_page.wait_for_timeout(900)
    after = browser_page.evaluate("window.__feedState()")
    browser_page.evaluate("window.__stopReasoning()")

    assert before["follow"] is True
    assert after["follow"] is False
    assert before["maxTop"] - after["top"] >= 20


def test_trackpad_burst_from_the_bottom_keeps_scrolling_up(browser_page):
    _setup(browser_page)
    browser_page.evaluate("window.__startReasoning()")
    browser_page.wait_for_timeout(1200)
    for _ in range(8):
        browser_page.mouse.wheel(0, -12)
        browser_page.wait_for_timeout(30)
    browser_page.wait_for_timeout(900)
    after = browser_page.evaluate("window.__feedState()")
    browser_page.evaluate("window.__stopReasoning()")

    assert after["follow"] is False
    assert after["maxTop"] - after["top"] >= 60


def test_returning_to_the_bottom_rearms_follow(browser_page):
    _setup(browser_page)
    browser_page.evaluate("window.__startReasoning()")
    browser_page.wait_for_timeout(1200)
    browser_page.mouse.wheel(0, -300)
    browser_page.wait_for_timeout(600)
    after_up = browser_page.evaluate("window.__feedState()")
    browser_page.mouse.wheel(0, 900)
    browser_page.wait_for_timeout(900)
    after_back = browser_page.evaluate("window.__feedState()")
    browser_page.evaluate("window.__stopReasoning()")

    assert after_up["follow"] is False
    assert after_back["follow"] is True
    assert after_back["maxTop"] - after_back["top"] <= 2


def _touch_swipe_up(page, distance: float) -> None:
    rect = page.evaluate("U.ceoFeed.getBoundingClientRect().toJSON()")
    x = rect["x"] + 300
    y = rect["y"] + 200
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y, "id": 1}]})
    steps = 8
    for step in range(1, steps + 1):
        # 手指往下滑 = 会话面往上翻。
        cdp.send("Input.dispatchTouchEvent", {
            "type": "touchMove",
            "touchPoints": [{"x": x, "y": y + distance * step / steps, "id": 1}],
        })
        page.wait_for_timeout(60)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def test_touch_swipe_scrolls_up_from_the_bottom(touch_page):
    _setup(touch_page)
    touch_page.evaluate("window.__startReasoning()")
    touch_page.wait_for_timeout(1200)
    _touch_swipe_up(touch_page, 200)
    touch_page.wait_for_timeout(900)
    after = touch_page.evaluate("window.__feedState()")
    touch_page.evaluate("window.__stopReasoning()")

    assert after["follow"] is False
    assert after["maxTop"] - after["top"] >= 100


def test_small_touch_swipe_is_not_erased_by_the_bottom_band(touch_page):
    _setup(touch_page)
    touch_page.evaluate("window.__startReasoning()")
    touch_page.wait_for_timeout(1200)
    _touch_swipe_up(touch_page, 40)
    touch_page.wait_for_timeout(900)
    after = touch_page.evaluate("window.__feedState()")
    touch_page.evaluate("window.__stopReasoning()")

    assert after["follow"] is False
    assert after["maxTop"] - after["top"] >= 10


def test_native_scrollbar_scrolling_without_gesture_events_escapes_follow(browser_page):
    _setup(browser_page)
    browser_page.evaluate("window.__startReasoning()")
    browser_page.wait_for_timeout(1200)
    # 原生滚动条拖拽在页面上只表现为「没有 wheel/pointerdown 的 scroll 事件」。
    for _ in range(6):
        browser_page.evaluate("() => { const feed = U.ceoFeed; feed.scrollTop = Math.max(0, feed.scrollTop - 100); }")
        browser_page.wait_for_timeout(70)
    browser_page.wait_for_timeout(900)
    after = browser_page.evaluate("window.__feedState()")
    browser_page.evaluate("window.__stopReasoning()")

    assert after["follow"] is False
    assert after["maxTop"] - after["top"] >= 400


def test_pending_viewport_hold_yields_to_native_scrolling(browser_page):
    _setup(browser_page)
    browser_page.evaluate("window.__startReasoning()")
    browser_page.wait_for_timeout(1200)
    browser_page.mouse.wheel(0, -300)
    browser_page.wait_for_timeout(500)
    before = browser_page.evaluate("window.__feedState()")
    browser_page.evaluate("() => { const feed = U.ceoFeed; feed.scrollTop = Math.max(0, feed.scrollTop - 200); }")
    browser_page.wait_for_timeout(900)
    after = browser_page.evaluate("window.__feedState()")
    browser_page.evaluate("window.__stopReasoning()")

    assert before["follow"] is False
    assert after["follow"] is False
    assert after["top"] <= before["top"] - 150


def test_dragging_up_from_the_bottom_disengages_and_is_not_rearmed(browser_page):
    _setup(browser_page)
    browser_page.evaluate("window.__startReasoning()")
    browser_page.wait_for_timeout(1200)
    result = browser_page.evaluate(
        """() => {
            const feed = U.ceoFeed;
            handleCeoFeedUserGesture({ type: 'pointerdown', target: feed });
            feed.scrollTop = Math.max(0, ceoFeedMaxScrollTop(feed) - 300);
            feed.dispatchEvent(new Event('scroll'));
            return window.__feedState();
        }"""
    )
    browser_page.wait_for_timeout(900)
    after = browser_page.evaluate("window.__feedState()")
    browser_page.evaluate("window.__stopReasoning()")

    assert result["follow"] is False
    assert after["follow"] is False
    assert after["maxTop"] - after["top"] >= 200


# --- 路线 A + 三条配套的回归车道 ---------------------------------------------
# 这三条现在必须是红的：它们各自钉住一个已经实测复现的误判车道
# （浏览器滚动锚定 / 点击被当成滚动手势 / 无 key 元素让锚点退化成像素）。

PROBE_FEED_SETUP = """
() => {
    U.ceoFeed.replaceChildren();
    for (let index = 0; index < 6; index += 1) {
        addMsg(`历史消息 ${index}\n` + '内容'.repeat(400), 'user', {
            key: `probe:${index}`,
            scrollMode: 'preserve',
        });
    }
    scrollCeoFeedToBottom();
    window.__head = () => {
        const feed = U.ceoFeed;
        const rect = feed.getBoundingClientRect();
        const child = Array.from(feed.children).find((el) => {
            const box = el.getBoundingClientRect();
            return box.height > 0 && box.bottom > rect.top + 4;
        });
        if (!child) return null;
        return {
            key: child.dataset?.ceoKey || '',
            offset: Math.round(child.getBoundingClientRect().top - rect.top),
        };
    };
    window.__aboveChild = () => {
        const feed = U.ceoFeed;
        const rect = feed.getBoundingClientRect();
        return Array.from(feed.children).find((child) => {
            const box = child.getBoundingClientRect();
            return box.height > 0 && box.bottom <= rect.top + 1;
        }) || null;
    };
    return window.__feedState();
}
"""


def test_scroll_anchoring_collapse_above_does_not_drop_follow(browser_page):
    _setup(browser_page)
    browser_page.evaluate(PROBE_FEED_SETUP)
    browser_page.wait_for_timeout(400)
    before = browser_page.evaluate("window.__feedState()")
    # 上方内容塌陷 + 下方长高：浏览器滚动锚定会把 scrollTop 压低，
    # 读数车道必须认得出这不是用户上翻。
    browser_page.evaluate(
        """() => {
            const above = window.__aboveChild();
            const collapsed = Math.round(above.getBoundingClientRect().height);
            above.style.display = 'none';
            const grown = document.createElement('div');
            grown.className = 'message system';
            grown.style.height = `${collapsed + 300}px`;
            grown.style.flex = '0 0 auto';
            grown.textContent = '新增内容';
            U.ceoFeed.appendChild(grown);
        }"""
    )
    browser_page.wait_for_timeout(700)
    after = browser_page.evaluate("window.__feedState()")

    assert before["follow"] is True
    assert after["follow"] is True, "上方塌陷 + 下方长高不得摘掉跟随"
    assert after["maxTop"] - after["top"] <= 2, "跟随最新时仍应贴底"


def test_click_inside_feed_does_not_drop_follow(browser_page):
    _setup(browser_page)
    browser_page.evaluate(PROBE_FEED_SETUP)
    browser_page.wait_for_timeout(400)
    # 贴底之后内容又长高（懒水合 / 图片）：视口离开底部，但用户仍在跟随最新。
    browser_page.evaluate(
        """() => {
            const grown = document.createElement('div');
            grown.className = 'message system';
            grown.style.height = '600px';
            grown.style.flex = '0 0 auto';
            grown.textContent = '懒水合撑高';
            U.ceoFeed.appendChild(grown);
        }"""
    )
    browser_page.wait_for_timeout(300)
    rect = browser_page.evaluate("U.ceoFeed.getBoundingClientRect().toJSON()")
    browser_page.mouse.click(rect["x"] + 200, rect["y"] + 300)
    browser_page.wait_for_timeout(200)
    browser_page.evaluate("addMsg('点击之后的新内容', 'system', { markdown: true, scrollMode: 'preserve' })")
    browser_page.wait_for_timeout(500)
    after = browser_page.evaluate("window.__feedState()")

    assert after["follow"] is True, "会话面里的一次点击不得摘掉跟随"


def test_live_turn_head_keeps_the_viewport_anchored(browser_page):
    _setup(browser_page)
    browser_page.evaluate(PROBE_FEED_SETUP)
    browser_page.wait_for_timeout(300)
    browser_page.evaluate(
        """() => {
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            turn.el.style.height = '2400px';
            turn.el.style.flex = '0 0 auto';
            scrollCeoFeedToBottom();
        }"""
    )
    browser_page.wait_for_timeout(500)
    # 用户在读历史：跟随位已脱离，视口位置交给锚点还原。
    browser_page.evaluate("setCeoFeedFollowLatest(false)")
    browser_page.wait_for_timeout(200)
    before = browser_page.evaluate("window.__head()")
    result = browser_page.evaluate(
        """() => {
            const viewState = captureCeoFeedViewState(activeSessionId());
            const above = window.__aboveChild();
            if (above) above.style.minHeight = '1500px';   // 重建后展开/水合把上方撑高
            applyCeoFeedViewState(viewState);
            return { anchor: viewState?.anchor || null, prevTop: viewState?.prevTop };
        }"""
    )
    browser_page.wait_for_timeout(1200)
    after = browser_page.evaluate("window.__head()")

    assert result["anchor"] is not None, "无 key 的实时回合让锚点退化成 null"
    assert before is not None and after is not None
    assert abs(after["offset"] - before["offset"]) <= 2, "上方内容长高后视口不得漂到更早的消息上"
