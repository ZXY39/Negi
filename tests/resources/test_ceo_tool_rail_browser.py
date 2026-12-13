from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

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


def test_keyed_rail_keeps_nodes_selection_focus_and_scroll(browser_page):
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
                output_text: Array.from({ length: 80 }, (_, index) => `${purpose} output ${index}`).join('\\n'),
            });
            const firstTurns = [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('call-a|fc-a', 'A')] }];
            renderCeoTurnsIntoTurn(turn, firstTurns);
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start',
                tool_name: 'exec',
                status: 'running',
                tool_call_id: 'call-live',
                turn_seq: 1,
                arguments_text: 'exec (purpose=live)',
                timestamp: '2026-12-11T09:00:02Z',
                source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-live"]');
            const firstGroup = turn.listEl.querySelector('.task-trace-step');
            const firstRound = turn.listEl.querySelector('.task-trace-round-group');
            const firstChip = turn.listEl.querySelector('.task-trace-round-chip');
            const firstPanel = turn.listEl.querySelector('.task-trace-round-panel');
            firstChip.click();
            turn.flowEl.open = true;
            const argsCode = firstPanel.querySelector('.task-trace-field .task-trace-code');
            const outputCode = firstPanel.querySelector('.task-trace-output-value');
            outputCode.style.maxHeight = '40px';
            outputCode.style.overflow = 'auto';
            outputCode.scrollTop = 60;
            const walker = document.createTreeWalker(argsCode, NodeFilter.SHOW_TEXT);
            const textNode = walker.nextNode();
            const range = document.createRange();
            range.selectNodeContents(textNode);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            firstChip.focus();
            const selectedText = selection.toString();
            renderCeoTurnsIntoTurn(turn, [
                ...firstTurns,
                { seq: 2, turn_id: 'turn-2', text: '', status: 'completed', tools: [tool('call-b|fc-b', 'B')] },
            ], { mode: 'keyed' });
            await whenTraceHydrationSettled();
            return {
                sameGroup: turn.listEl.querySelector('.task-trace-step') === firstGroup,
                sameRound: turn.listEl.querySelector('.task-trace-round-group') === firstRound,
                sameChip: turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === firstChip,
                samePanel: turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:call-a|fc-a"]') === firstPanel,
                sameTextNode: argsCode.firstChild === textNode,
                selectionPreserved: selection.anchorNode === textNode && selection.toString() === selectedText,
                focusPreserved: document.activeElement === firstChip,
                scrollPreserved: outputCode.scrollTop === 60,
                panelExpanded: firstPanel.hidden === false,
                sameLiveChip: turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-live"]') === liveChip,
                liveConnected: liveChip.isConnected,
                groups: turn.listEl.querySelectorAll('.task-trace-step').length,
                rounds: turn.listEl.querySelectorAll('.task-trace-round-group').length,
                chips: turn.listEl.querySelectorAll('.task-trace-round-chip').length,
                panels: turn.listEl.querySelectorAll('.task-trace-round-panel').length,
                callIds: Array.from(turn.listEl.querySelectorAll('.task-trace-round-chip')).map((chip) => chip.dataset.toolCallId),
            };
        }"""
    )

    assert result == {
        "sameGroup": True,
        "sameRound": True,
        "sameChip": True,
        "samePanel": True,
        "sameTextNode": True,
        "selectionPreserved": True,
        "focusPreserved": True,
        "scrollPreserved": True,
        "panelExpanded": True,
        "sameLiveChip": True,
        "liveConnected": True,
        "groups": 1,
        "rounds": 2,
        "chips": 3,
        "panels": 3,
        "callIds": ["call-a|fc-a", "call-b|fc-b", "call-live"],
    }


def test_keyed_rail_keeps_explicit_group_and_panel_choices(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-rail';
            S.ceoFeedRenderSessionId = 'browser-rail';
            S.ceoFeedFollowLatest = false;
            const tool = (callId) => ({
                tool_call_id: callId,
                tool_name: 'exec',
                status: 'success',
                arguments_text: JSON.stringify({ command: `echo ${callId}` }),
                output_text: `${callId} output`,
            });
            const makeTurn = () => {
                const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
                renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '检查', status: 'completed', tools: [tool('call-a')] }]);
                return turn;
            };
            const first = makeTurn();
            const firstGroup = first.listEl.querySelector('.task-trace-step');
            const firstChip = first.listEl.querySelector('[data-tool-call-id="call-a"]');
            const firstPanel = first.listEl.querySelector('.task-trace-round-panel');
            firstGroup.open = true;
            recordStepExpansion(first, 'turn:1', true);
            firstChip.click();
            firstChip.click();
            firstGroup.open = false;
            recordStepExpansion(first, 'turn:1', false);
            renderCeoTurnsIntoTurn(first, [
                { seq: 1, turn_id: 'turn-1', text: '检查', status: 'completed', tools: [tool('call-a')] },
                { seq: 2, turn_id: 'turn-2', text: '', status: 'completed', tools: [tool('call-b')] },
            ], { mode: 'keyed' });
            const closed = {
                sameGroup: first.listEl.querySelector('.task-trace-step') === firstGroup,
                groupOpen: firstGroup.open,
                panelHidden: firstPanel.hidden,
                activeToolKey: firstGroup.querySelector('.task-trace-round-tools').dataset.activeToolKey,
                secondPanelHidden: first.listEl.querySelector('[data-tool-call-id="call-b"]').closest('.task-trace-round-tools').querySelector('.task-trace-round-panel').hidden,
            };
            const second = makeTurn();
            const secondGroup = second.listEl.querySelector('.task-trace-step');
            const secondChip = second.listEl.querySelector('[data-tool-call-id="call-a"]');
            const secondPanel = second.listEl.querySelector('.task-trace-round-panel');
            secondGroup.open = true;
            recordStepExpansion(second, 'turn:1', true);
            secondChip.click();
            secondGroup.open = false;
            recordStepExpansion(second, 'turn:1', false);
            renderCeoTurnsIntoTurn(second, [
                { seq: 1, turn_id: 'turn-1', text: '检查', status: 'completed', tools: [tool('call-a')] },
                { seq: 2, turn_id: 'turn-2', text: '', status: 'completed', tools: [tool('call-b')] },
            ], { mode: 'keyed' });
            const folded = {
                groupOpen: secondGroup.open,
                panelHidden: secondPanel.hidden,
                activeToolKey: secondGroup.querySelector('.task-trace-round-tools').dataset.activeToolKey,
            };
            secondGroup.open = true;
            recordStepExpansion(second, 'turn:1', true);
            folded.reopenedPanelHidden = secondPanel.hidden;
            await whenTraceHydrationSettled();
            return { closed, folded };
        }"""
    )

    assert result == {
        "closed": {
            "sameGroup": True,
            "groupOpen": False,
            "panelHidden": True,
            "activeToolKey": "",
            "secondPanelHidden": True,
        },
        "folded": {
            "groupOpen": False,
            "panelHidden": False,
            "activeToolKey": "turn:1:tool:call-a",
            "reopenedPanelHidden": False,
        },
    }


def test_live_host_becomes_the_first_bare_group_without_moving_selected_nodes(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-live-first';
            S.ceoFeedRenderSessionId = 'browser-live-first';
            S.ceoFeedFollowLatest = false;
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-a', turn_seq: 1,
                arguments_text: 'exec (purpose=live)', timestamp: '2026-12-11T09:00:02Z', source: 'user',
            });
            const liveHost = turn.liveToolStepsEl;
            const liveChip = liveHost.querySelector('[data-tool-call-id="call-a"]');
            const livePanel = liveChip.livePanelEl;
            liveChip.click();
            turn.flowEl.open = true;
            const code = livePanel.querySelector('.live-tool-field-arguments .task-trace-code');
            const textNode = code.firstChild;
            const range = document.createRange();
            range.selectNodeContents(textNode);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            liveChip.focus();
            const selectedText = selection.toString();
            const turns = [{
                seq: 1, turn_id: 'turn-1', text: '', status: 'running',
                tools: [{ tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'running', arguments_text: '{}', output_text: '' }],
            }];
            renderCeoTurnsIntoTurn(turn, turns, { mode: 'keyed' });
            await whenTraceHydrationSettled();
            return {
                hostSame: turn.liveToolStepsEl === liveHost,
                hostIsGroup: liveHost.classList.contains('task-trace-step') && liveHost.classList.contains('task-trace-step--bare'),
                hostStayedInList: liveHost.parentElement === turn.listEl,
                chipSame: liveHost.querySelector('[data-tool-call-id="call-a"]') === liveChip,
                ledgerChipCreated: liveHost.querySelector('[data-tool-call-id="call-a|fc-a"]') !== null,
                selectionPreserved: selection.anchorNode === textNode && selection.toString() === selectedText,
                focusPreserved: document.activeElement === liveChip,
                panelExpanded: livePanel.hidden === false,
            };
        }"""
    )

    assert result == {
        "hostSame": True,
        "hostIsGroup": True,
        "hostStayedInList": True,
        "chipSame": True,
        "ledgerChipCreated": True,
        "selectionPreserved": True,
        "focusPreserved": True,
        "panelExpanded": True,
    }


def test_keyed_rail_adopts_the_same_live_chip_and_panel(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-rail';
            S.ceoFeedRenderSessionId = 'browser-rail';
            S.ceoFeedFollowLatest = false;
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const turns = [{
                seq: 1,
                turn_id: 'turn-1',
                text: '',
                status: 'completed',
                tools: [{
                    tool_call_id: 'call-a|fc-a',
                    tool_name: 'exec',
                    status: 'success',
                    arguments_text: JSON.stringify({ command: 'echo ledger', purpose: 'ledger' }),
                    output_text: Array.from({ length: 80 }, (_, index) => `ledger output ${index}`).join('\\n'),
                }],
            }];
            renderCeoTurnsIntoTurn(turn, turns);
            const placeholderChip = turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]');
            const placeholderPanel = turn.listEl.querySelector('.task-trace-round-panel');
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start',
                tool_name: 'exec',
                status: 'running',
                tool_call_id: 'call-a',
                turn_seq: 1,
                arguments_text: 'exec (purpose=live)',
                timestamp: '2026-12-11T09:00:02Z',
                source: 'user',
            });
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_end',
                tool_name: 'exec',
                status: 'success',
                tool_call_id: 'call-a',
                turn_seq: 1,
                text: Array.from({ length: 80 }, (_, index) => `live output ${index}`).join('\\n'),
                timestamp: '2026-12-11T09:00:03Z',
                source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-a"]');
            const livePanel = liveChip.livePanelEl;
            liveChip.click();
            turn.flowEl.open = true;
            const argsCode = livePanel.querySelector('.live-tool-field-arguments .task-trace-code');
            const outputCode = livePanel.querySelector('.live-tool-field-output .task-trace-code');
            outputCode.style.maxHeight = '40px';
            outputCode.style.overflow = 'auto';
            outputCode.scrollTop = 60;
            const textNode = argsCode.firstChild;
            const range = document.createRange();
            range.selectNodeContents(textNode);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            liveChip.focus();
            const selectedText = selection.toString();
            turn.liveToolBatchOpen = false;
            turn.liveToolBatchGroupIndex = null;
            renderCeoTurnsIntoTurn(turn, turns, { mode: 'keyed' });
            await whenTraceHydrationSettled();
            const host = liveChip.closest('.task-trace-round-tools');
            const adopted = {
                chipSame: turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === liveChip,
                panelSame: turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:call-a|fc-a"]') === livePanel,
                placeholderRemoved: !placeholderChip.isConnected && !placeholderPanel.isConnected,
                owner: liveChip.dataset.ceoOwner,
                selectionPreserved: selection.anchorNode === textNode && selection.toString() === selectedText,
                focusPreserved: document.activeElement === liveChip,
                scrollPreserved: outputCode.scrollTop === 60,
                panelExpanded: livePanel.hidden === false,
                activeToolKey: host.dataset.activeToolKey,
                liveHostReleased: turn.liveToolStepsEl === null,
            };
            liveChip.click();
            adopted.singleToggleClosed = host.dataset.activeToolKey === '' && livePanel.hidden === true;
            adopted.collapseIntentCleared = Object.keys(getTurnExpansion(turn)?.tools || {}).length === 0;
            return adopted;
        }"""
    )

    assert result == {
        "chipSame": True,
        "panelSame": True,
        "placeholderRemoved": True,
        "owner": "ledger",
        "selectionPreserved": True,
        "focusPreserved": True,
        "scrollPreserved": True,
        "panelExpanded": True,
        "activeToolKey": "turn:1:tool:call-a|fc-a",
        "liveHostReleased": True,
        "singleToggleClosed": True,
        "collapseIntentCleared": True,
    }


def test_finalize_branches_adopt_live_nodes(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            S.activeSessionId = 'browser-finalize';
            S.ceoFeedRenderSessionId = 'browser-finalize';
            S.ceoFeedFollowLatest = false;
            const ledgerTurns = [{
                seq: 1,
                turn_id: 'turn-1',
                text: '',
                status: 'completed',
                tools: [{ tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'ledger output' }],
            }];
            const prepare = (turnId, withMessages) => {
                U.ceoFeed.replaceChildren();
                S.ceoPendingTurns = [];
                S.ceoExpansion = {};
                S.ceoSnapshotCache['browser-finalize'] = {
                    session_id: 'browser-finalize',
                    messages: withMessages
                        ? [{ role: 'user', content: 'q1' }, { role: 'assistant', content: 'a1', turn_id: 't0' }]
                        : [],
                    inflight_turn: { source: 'user', status: 'running', turn_id: turnId },
                };
                S.ceoFeedRenderedMessageKeys = withMessages ? ['m:-:user:0', 'm:t0:assistant:0'] : [];
                if (withMessages) {
                    ['m:-:user:0', 'm:t0:assistant:0'].forEach((key) => {
                        const message = document.createElement('div');
                        message.dataset.ceoKey = key;
                        U.ceoFeed.appendChild(message);
                    });
                }
                const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
                turn.turnId = turnId;
                turn.el.dataset.ceoKey = `turn:${turnId}`;
                S.ceoPendingTurns.push(turn);
                renderCeoTurnsIntoTurn(turn, ledgerTurns);
                applyCeoToolEventToTurn(turn, {
                    kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-a', turn_seq: 1,
                    arguments_text: 'exec (purpose=live)', timestamp: '2026-12-11T09:00:02Z', source: 'user',
                });
                const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-a"]');
                const livePanel = liveChip.livePanelEl;
                liveChip.click();
                turn.flowEl.open = true;
                const argsCode = livePanel.querySelector('.live-tool-field-arguments .task-trace-code');
                const textNode = argsCode.firstChild;
                const range = document.createRange();
                range.selectNodeContents(textNode);
                const selection = window.getSelection();
                selection.removeAllRanges();
                selection.addRange(range);
                liveChip.focus();
                return { turn, liveChip, livePanel, textNode, selection, selectedText: selection.toString() };
            };
            const report = (probe) => ({
                chipSame: probe.turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === probe.liveChip,
                panelSame: probe.turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:call-a|fc-a"]') === probe.livePanel,
                selectionPreserved: probe.selection.anchorNode === probe.textNode && probe.selection.toString() === probe.selectedText,
                focusPreserved: document.activeElement === probe.liveChip,
                finalized: probe.turn.finalized,
                liveHostReleased: probe.turn.liveToolStepsEl === null,
            });
            const direct = prepare('t-direct', false);
            finalizeCeoTurn('done', { source: 'user', turn_id: 't-direct', turns: ledgerTurns, timestamp: '2026-12-11T09:01:00Z' });
            const directResult = report(direct);
            window.getSelection().removeAllRanges();
            const incremental = prepare('t-incremental', true);
            finalizeCeoTurn('done', {
                source: 'user',
                turn_id: 't-incremental',
                turns: ledgerTurns,
                user_messages: [{ role: 'user', content: 'q2' }],
                timestamp: '2026-12-11T09:02:00Z',
            });
            const incrementalResult = report(incremental);
            await whenTraceHydrationSettled();
            return { direct: directResult, incremental: incrementalResult };
        }"""
    )

    expected = {
        "chipSame": True,
        "panelSame": True,
        "selectionPreserved": True,
        "focusPreserved": True,
        "finalized": True,
        "liveHostReleased": True,
    }
    assert result == {"direct": expected, "incremental": expected}


def test_adopted_hydration_ignores_the_stale_live_ref(browser_page):
    pending: dict[str, list[Route]] = {}

    def hold(route: Route) -> None:
        ref = parse_qs(urlparse(route.request.url).query).get("ref", [""])[0]
        pending.setdefault(ref, []).append(route)

    browser_page.route("**/api/content/open*", hold)
    browser_page.evaluate(
        """() => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-hydration';
            S.ceoFeedRenderSessionId = 'browser-hydration';
            S.ceoFeedFollowLatest = false;
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const oldTurns = [{
                seq: 1, turn_id: 'turn-1', text: '', status: 'completed',
                tools: [{ tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'old preview', output_ref: 'artifact:old' }],
            }];
            renderCeoTurnsIntoTurn(turn, oldTurns);
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-a', turn_seq: 1,
                arguments_text: 'exec (purpose=live)', output_ref: 'artifact:old', timestamp: '2026-12-11T09:00:02Z', source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-a"]');
            liveChip.click();
            window.__hydrationProbe = {
                turn,
                liveChip,
                livePanel: liveChip.livePanelEl,
                outputCode: liveChip.livePanelEl.querySelector('.live-tool-field-output .task-trace-code'),
                newTurns: [{
                    seq: 1, turn_id: 'turn-1', text: '', status: 'completed',
                    tools: [{ tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'new preview', output_ref: 'artifact:new' }],
                }],
            };
        }"""
    )

    def wait_for_ref(ref: str) -> None:
        for _ in range(200):
            if pending.get(ref):
                return
            browser_page.wait_for_timeout(10)
        pytest.fail(f"hydration request for {ref!r} was not observed")

    wait_for_ref("artifact:old")
    browser_page.evaluate(
        """() => {
            const probe = window.__hydrationProbe;
            probe.turn.liveToolBatchOpen = false;
            probe.turn.liveToolBatchGroupIndex = null;
            renderCeoTurnsIntoTurn(probe.turn, probe.newTurns, { mode: 'keyed' });
        }"""
    )
    wait_for_ref("artifact:new")
    pending["artifact:old"][0].fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps({"ok": True, "content": "OLD FULL OUTPUT", "start_line": 1, "end_line": 1, "line_count": 1}),
    )
    pending["artifact:new"][0].fulfill(
        status=200,
        content_type="application/json",
        body=json.dumps({"ok": True, "content": "NEW FULL OUTPUT", "start_line": 1, "end_line": 1, "line_count": 1}),
    )
    browser_page.wait_for_function("window.__hydrationProbe.outputCode.dataset.outputHydrated === 'true'")
    result = browser_page.evaluate(
        """() => ({
            text: window.__hydrationProbe.outputCode.textContent,
            owner: window.__hydrationProbe.liveChip.dataset.ceoOwner,
            ref: window.__hydrationProbe.outputCode.dataset.outputRef,
        })"""
    )

    assert result == {"text": "NEW FULL OUTPUT", "owner": "ledger", "ref": "artifact:new"}
    assert sorted(pending) == ["artifact:new", "artifact:old"]
    assert len(pending["artifact:old"]) == 1
    assert len(pending["artifact:new"]) == 1


def test_pause_closeout_adopts_live_nodes(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-pause';
            S.ceoFeedRenderSessionId = 'browser-pause';
            S.ceoFeedFollowLatest = false;
            S.ceoPendingTurns = [];
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            turn.turnId = 't-pause';
            turn.turns = [{
                seq: 1, turn_id: 'turn-1', text: '', status: 'completed',
                tools: [{ tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'ledger output' }],
            }];
            S.ceoPendingTurns.push(turn);
            renderCeoTurnsIntoTurn(turn, turn.turns);
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-a', turn_seq: 1,
                arguments_text: 'exec (purpose=live)', timestamp: '2026-12-11T09:00:02Z', source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-a"]');
            const livePanel = liveChip.livePanelEl;
            liveChip.click();
            finalizePausedCeoTurn('已暂停', { source: 'user', turnId: 't-pause', pausedTools: [] });
            await whenTraceHydrationSettled();
            return {
                chipSame: turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === liveChip,
                panelSame: turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:call-a|fc-a"]') === livePanel,
                owner: liveChip.dataset.ceoOwner,
                panelExpanded: livePanel.hidden === false,
                finalized: turn.finalized,
                liveHostReleased: turn.liveToolStepsEl === null,
            };
        }"""
    )

    assert result == {
        "chipSame": True,
        "panelSame": True,
        "owner": "ledger",
        "panelExpanded": True,
        "finalized": True,
        "liveHostReleased": True,
    }


def test_compression_split_moves_the_live_host_to_the_continuation(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-compression';
            S.ceoFeedRenderSessionId = 'browser-compression';
            S.ceoFeedFollowLatest = false;
            S.ceoPendingTurns = [];
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            turn.turnId = 't-compression';
            turn.turns = [
                { seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [{ tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'a' }] },
                { seq: 2, turn_id: 'turn-2', text: '', status: 'completed', tools: [{ tool_call_id: 'call-b|fc-b', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'b' }] },
            ];
            S.ceoPendingTurns.push(turn);
            renderCeoTurnsIntoTurn(turn, turn.turns);
            const headChip = turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]');
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-b', turn_seq: 2,
                arguments_text: 'exec (purpose=live)', timestamp: '2026-12-11T09:00:02Z', source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-b"]');
            const split = splitCeoTurnAtCompression(turn, 1, 'completed');
            const continuation = S.ceoPendingTurns.find((candidate) => candidate !== turn && candidate.turnId === turn.turnId);
            await whenTraceHydrationSettled();
            return {
                split,
                headChipSame: turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === headChip,
                headHasSecond: turn.listEl.querySelector('[data-tool-call-id="call-b|fc-b"]') !== null,
                continuationHasSecond: continuation.listEl.querySelector('[data-tool-call-id="call-b|fc-b"]') !== null,
                liveChipSame: continuation.liveToolStepsEl.querySelector('[data-tool-call-id="call-b"]') === liveChip,
                liveInContinuation: liveChip.closest('.ceo-turn-message') === continuation.el,
                headReleased: turn.liveToolStepsEl === null,
            };
        }"""
    )

    assert result == {
        "split": True,
        "headChipSame": True,
        "headHasSecond": False,
        "continuationHasSecond": True,
        "liveChipSame": True,
        "liveInContinuation": True,
        "headReleased": True,
    }


def test_multi_tool_live_round_is_adopted_as_one_unit(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-multi';
            S.ceoFeedRenderSessionId = 'browser-multi';
            S.ceoFeedFollowLatest = false;
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const turns = [{
                seq: 1, turn_id: 'turn-1', text: '', status: 'completed',
                tools: [
                    { tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'a' },
                    { tool_call_id: 'call-b|fc-b', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'b' },
                ],
            }];
            renderCeoTurnsIntoTurn(turn, turns);
            for (const callId of ['call-a', 'call-b']) {
                applyCeoToolEventToTurn(turn, {
                    kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: callId, turn_seq: 1,
                    arguments_text: `exec (purpose=${callId})`, timestamp: '2026-12-11T09:00:02Z', source: 'user',
                });
            }
            const liveA = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-a"]');
            const liveB = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-b"]');
            const panelA = liveA.livePanelEl;
            const panelB = liveB.livePanelEl;
            liveB.click();
            turn.liveToolBatchOpen = false;
            turn.liveToolBatchGroupIndex = null;
            renderCeoTurnsIntoTurn(turn, turns, { mode: 'keyed' });
            await whenTraceHydrationSettled();
            return {
                chipA: turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === liveA,
                chipB: turn.listEl.querySelector('[data-tool-call-id="call-b|fc-b"]') === liveB,
                panelA: turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:call-a|fc-a"]') === panelA,
                panelB: turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:call-b|fc-b"]') === panelB,
                panelAHidden: panelA.hidden,
                panelBExpanded: panelB.hidden === false,
                activeToolKey: liveB.closest('.task-trace-round-tools').dataset.activeToolKey,
                liveHostReleased: turn.liveToolStepsEl === null,
            };
        }"""
    )

    assert result == {
        "chipA": True,
        "chipB": True,
        "panelA": True,
        "panelB": True,
        "panelAHidden": True,
        "panelBExpanded": True,
        "activeToolKey": "turn:1:tool:call-b|fc-b",
        "liveHostReleased": True,
    }


def test_rebuild_fallback_and_cross_round_targets_never_adopt_detached_or_mixed_rounds(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            S.activeSessionId = 'browser-fallback';
            S.ceoFeedRenderSessionId = 'browser-fallback';
            S.ceoFeedFollowLatest = false;
            const tool = (callId, output) => ({ tool_call_id: callId, tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: output });
            const start = (turn, callId, turnSeq) => applyCeoToolEventToTurn(turn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: callId, turn_seq: turnSeq,
                arguments_text: `exec (purpose=${callId})`, timestamp: '2026-12-11T09:00:02Z', source: 'user',
            });
            U.ceoFeed.replaceChildren();
            const duplicateTurn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const duplicateTurns = [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('call-duplicate', 'a'), tool('call-duplicate', 'b')] }];
            renderCeoTurnsIntoTurn(duplicateTurn, duplicateTurns);
            const duplicateLive = start(duplicateTurn, 'call-duplicate', 1);
            duplicateTurn.liveToolBatchOpen = false;
            duplicateTurn.liveToolBatchGroupIndex = null;
            renderCeoTurnsIntoTurn(duplicateTurn, duplicateTurns, { mode: 'keyed' });
            const duplicate = {
                ledgerChips: duplicateTurn.listEl.querySelectorAll('[data-tool-call-id="call-duplicate"]').length,
                liveRemoved: !duplicateLive.isConnected,
                liveHostReleased: duplicateTurn.liveToolStepsEl === null,
            };
            U.ceoFeed.replaceChildren();
            const mixedTurn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const mixedTurns = [
                { seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('call-a|fc-a', 'a')] },
                { seq: 2, turn_id: 'turn-2', text: '', status: 'completed', tools: [tool('call-b|fc-b', 'b')] },
            ];
            renderCeoTurnsIntoTurn(mixedTurn, mixedTurns);
            const mixedA = start(mixedTurn, 'call-a', 1);
            const mixedB = start(mixedTurn, 'call-b', 1);
            mixedTurn.liveToolBatchOpen = false;
            mixedTurn.liveToolBatchGroupIndex = null;
            renderCeoTurnsIntoTurn(mixedTurn, mixedTurns, { mode: 'keyed' });
            await whenTraceHydrationSettled();
            return {
                duplicate,
                mixed: {
                    ledgerA: mixedTurn.listEl.querySelectorAll('[data-tool-call-id="call-a|fc-a"]').length,
                    ledgerB: mixedTurn.listEl.querySelectorAll('[data-tool-call-id="call-b|fc-b"]').length,
                    liveARemoved: !mixedA.isConnected,
                    liveBAdopted: mixedB.isConnected && mixedB.dataset.ceoOwner === 'ledger',
                    liveHostReleased: mixedTurn.liveToolStepsEl === null,
                },
            };
        }"""
    )

    assert result == {
        "duplicate": {"ledgerChips": 2, "liveRemoved": True, "liveHostReleased": True},
        "mixed": {
            "ledgerA": 1,
            "ledgerB": 1,
            "liveARemoved": True,
            "liveBAdopted": True,
            "liveHostReleased": True,
        },
    }


def test_late_tool_frame_updates_an_adopted_node_without_creating_a_second_live_row(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            S.activeSessionId = 'browser-late-frame';
            S.ceoFeedRenderSessionId = 'browser-late-frame';
            S.ceoFeedFollowLatest = false;
            const tool = (status) => ({
                tool_call_id: 'call-a|fc-a', tool_name: 'exec', status,
                arguments_text: JSON.stringify({ command: 'echo late', purpose: 'late' }),
                output_text: status === 'success' ? 'late output' : '',
            });
            U.ceoFeed.replaceChildren();
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const turns = [{ seq: 1, turn_id: 'turn-1', text: '', status: 'running', tools: [tool('running')] }];
            renderCeoTurnsIntoTurn(turn, turns);
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-a', turn_seq: 1,
                arguments_text: 'exec (purpose=late)', timestamp: '2026-12-11T09:00:02Z', source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-a"]');
            const livePanel = liveChip.livePanelEl;
            liveChip.click();
            turn.flowEl.open = true;
            const code = livePanel.querySelector('.live-tool-field-arguments .task-trace-code');
            const textNode = code.firstChild;
            const range = document.createRange();
            range.selectNodeContents(textNode);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            liveChip.focus();
            const selectedText = selection.toString();
            turn.liveToolBatchOpen = false;
            turn.liveToolBatchGroupIndex = null;
            renderCeoTurnsIntoTurn(turn, turns, { mode: 'keyed' });
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_end', tool_name: 'exec', status: 'success', tool_call_id: 'call-a', turn_seq: 1,
                text: 'late output', timestamp: '2026-12-11T09:00:03Z', source: 'user',
            });
            await whenTraceHydrationSettled();
            const sameCallChips = Array.from(turn.listEl.querySelectorAll('.task-trace-round-chip'))
                .filter((chip) => ceoToolCallKey(chip.dataset.toolCallId || '') === 'call-a');
            const adopted = {
                chipCount: sameCallChips.length,
                chipSame: sameCallChips[0] === liveChip,
                owner: liveChip.dataset.ceoOwner,
                status: liveChip.dataset.traceStatus,
                toolCallId: liveChip.dataset.toolCallId,
                selectionPreserved: selection.anchorNode === textNode && selection.toString() === selectedText,
                focusPreserved: document.activeElement === liveChip,
                panelExpanded: livePanel.hidden === false,
                liveHostReleased: turn.liveToolStepsEl === null,
            };
            U.ceoFeed.replaceChildren();
            const ledgerTurn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            renderCeoTurnsIntoTurn(ledgerTurn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('success')] }]);
            const ledgerChip = ledgerTurn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]');
            ledgerTurn.ceoAdoptedToolCallKeys = new Set(['call-a']);
            const late = applyCeoToolEventToTurn(ledgerTurn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-a', turn_seq: 1,
                arguments_text: 'exec (purpose=late)', timestamp: '2026-12-11T09:00:04Z', source: 'user',
            });
            return {
                adopted,
                regularLedger: {
                    ignored: late === null,
                    chipSame: ledgerTurn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === ledgerChip,
                    chipCount: ledgerTurn.listEl.querySelectorAll('[data-tool-call-id="call-a|fc-a"]').length,
                    liveHostReleased: ledgerTurn.liveToolStepsEl === null,
                },
            };
        }"""
    )

    assert result == {
        "adopted": {
            "chipCount": 1,
            "chipSame": True,
            "owner": "ledger",
            "status": "success",
            "toolCallId": "call-a|fc-a",
            "selectionPreserved": True,
            "focusPreserved": True,
            "panelExpanded": True,
            "liveHostReleased": True,
        },
        "regularLedger": {
            "ignored": True,
            "chipSame": True,
            "chipCount": 1,
            "liveHostReleased": True,
        },
    }


def test_selection_survives_in_place_field_rewrites(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-selection';
            S.ceoFeedRenderSessionId = 'browser-selection';
            S.ceoFeedFollowLatest = false;
            const selection = window.getSelection();
            const selectOffsets = (element, start, end) => {
                const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
                const node = walker.nextNode();
                const range = document.createRange();
                range.setStart(node, start);
                range.setEnd(node, end);
                selection.removeAllRanges();
                selection.addRange(range);
                return selection.toString();
            };
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start', tool_name: 'exec', status: 'running', tool_call_id: 'call-live', turn_seq: 1,
                arguments_text: 'exec (purpose=live)', timestamp: '2026-12-11T09:00:00Z', source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-live"]');
            const livePanel = liveChip.livePanelEl;
            liveChip.click();
            turn.flowEl.open = true;
            const liveOutput = livePanel.querySelector('.live-tool-field-output .task-trace-code');
            const liveSelected = selectOffsets(liveOutput, 0, 4);
            liveChip.focus();
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_end', tool_name: 'exec', status: 'success', tool_call_id: 'call-live', turn_seq: 1,
                text: 'first output line', timestamp: '2026-12-11T09:00:01Z', source: 'user',
            });
            const live = {
                selectedText: liveSelected,
                collapsed: selection.isCollapsed,
                anchorIsText: selection.anchorNode?.nodeType === 3,
                insideOutput: liveOutput.contains(selection.anchorNode),
                text: selection.toString(),
                focusPreserved: document.activeElement === liveChip,
            };
            const scratch = document.createElement('div');
            scratch.className = 'code-block task-trace-code';
            scratch.textContent = 'alpha beta gamma';
            document.body.appendChild(scratch);
            selectOffsets(scratch, 6, 10);
            setTextContentPreservingScroll(scratch, 'alpha beta gamma delta');
            const writerPreserved = selection.toString();
            selectOffsets(scratch, 0, 16);
            setTextContentPreservingScroll(scratch, 'alpha');
            const writerClamped = selection.toString();
            const outside = document.createElement('div');
            outside.textContent = 'outside selection';
            document.body.appendChild(outside);
            const outsideText = selectOffsets(outside, 0, 7);
            setTextContentPreservingScroll(scratch, 'alpha beta');
            const outsideUntouched = selection.anchorNode?.parentElement === outside && selection.toString() === outsideText;
            scratch.remove();
            outside.remove();
            const ledgerTurn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const ledgerTool = (argumentsText) => ({
                tool_call_id: 'call-k', tool_name: 'exec', status: 'success',
                arguments_text: argumentsText, output_text: 'k output',
            });
            renderCeoTurnsIntoTurn(ledgerTurn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [ledgerTool('exec (purpose=first)')] }]);
            const ledgerChip = ledgerTurn.listEl.querySelector('[data-tool-call-id="call-k"]');
            const ledgerPanel = ledgerTurn.listEl.querySelector('.task-trace-round-panel');
            ledgerTurn.flowEl.open = true;
            const ledgerStep = ledgerChip.closest('.task-trace-step');
            if (ledgerStep) ledgerStep.open = true;
            ledgerChip.click();
            const ledgerArgs = ledgerPanel.querySelector('.task-trace-field .task-trace-code');
            const ledgerSelected = selectOffsets(ledgerArgs, 0, 4);
            ledgerChip.focus();
            renderCeoTurnsIntoTurn(ledgerTurn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [ledgerTool('exec (purpose=second, rewritten)')] }], { mode: 'keyed' });
            await whenTraceHydrationSettled();
            const keyed = {
                selectedText: ledgerSelected,
                sameArgsCode: ledgerTurn.listEl.querySelector('.task-trace-field .task-trace-code') === ledgerArgs,
                collapsed: selection.isCollapsed,
                anchorIsText: selection.anchorNode?.nodeType === 3,
                insideArgs: ledgerArgs.contains(selection.anchorNode),
                focusPreserved: document.activeElement === ledgerChip,
            };
            return { live, writerPreserved, writerClamped, outsideUntouched, keyed };
        }"""
    )

    assert result["live"]["selectedText"] != ""
    assert result["live"]["collapsed"] is False
    assert result["live"]["anchorIsText"] is True
    assert result["live"]["insideOutput"] is True
    assert result["live"]["focusPreserved"] is True
    assert result["writerPreserved"] == "beta"
    assert result["writerClamped"] == "alpha"
    assert result["outsideUntouched"] is True
    assert result["keyed"]["selectedText"] != ""
    assert result["keyed"]["sameArgsCode"] is True
    assert result["keyed"]["collapsed"] is False
    assert result["keyed"]["anchorIsText"] is True
    assert result["keyed"]["insideArgs"] is True
    assert result["keyed"]["focusPreserved"] is True


def test_keyed_rail_reorders_removes_and_falls_back_on_duplicate_identity(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-rail';
            S.ceoFeedRenderSessionId = 'browser-rail';
            S.ceoFeedFollowLatest = false;
            const tool = (toolName, output) => ({
                tool_call_id: '',
                tool_name: toolName,
                status: 'success',
                arguments_text: JSON.stringify({ command: `echo ${toolName}` }),
                output_text: output,
            });
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('exec', 'exec-a'), tool('filesystem', 'fs-a')] }]);
            const execChip = turn.listEl.querySelector('[data-tool-name="exec"]');
            const fsChip = turn.listEl.querySelector('[data-tool-name="filesystem"]');
            const execPanel = turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:0"]');
            const fsPanel = turn.listEl.querySelector('.task-trace-round-panel[data-tool-key="turn:1:tool:1"]');
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('filesystem', 'fs-a'), tool('exec', 'exec-a')] }], { mode: 'keyed' });
            const reordered = {
                sameExecChip: turn.listEl.querySelector('[data-tool-name="exec"]') === execChip,
                sameFsChip: turn.listEl.querySelector('[data-tool-name="filesystem"]') === fsChip,
                sameExecPanel: turn.listEl.querySelector('.task-trace-round-panel').parentElement.children[1] === execPanel,
                sameFsPanel: turn.listEl.querySelector('.task-trace-round-panel').parentElement.children[0] === fsPanel,
                order: Array.from(turn.listEl.querySelectorAll('.task-trace-round-chip')).map((chip) => chip.dataset.toolName),
            };
            turn.listEl.querySelector('[data-tool-name="filesystem"]').click();
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [tool('exec', 'exec-a')] }], { mode: 'keyed' });
            const removed = {
                sameExecChip: turn.listEl.querySelector('[data-tool-name="exec"]') === execChip,
                fsRemoved: turn.listEl.querySelector('[data-tool-name="filesystem"]') === null,
                activeToolKey: turn.listEl.querySelector('.task-trace-round-tools').dataset.activeToolKey,
                chipCount: turn.listEl.querySelectorAll('.task-trace-round-chip').length,
                panelCount: turn.listEl.querySelectorAll('.task-trace-round-panel').length,
            };
            const duplicateTurn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            const duplicateTools = [
                { ...tool('exec', 'dup-a'), tool_call_id: 'call-duplicate' },
                { ...tool('exec', 'dup-b'), tool_call_id: 'call-duplicate' },
            ];
            renderCeoTurnsIntoTurn(duplicateTurn, [{ seq: 1, turn_id: 'turn-duplicate', text: '', status: 'completed', tools: duplicateTools }]);
            renderCeoTurnsIntoTurn(duplicateTurn, [{ seq: 1, turn_id: 'turn-duplicate', text: '', status: 'completed', tools: duplicateTools }], { mode: 'keyed' });
            await whenTraceHydrationSettled();
            return {
                reordered,
                removed,
                duplicateChips: duplicateTurn.listEl.querySelectorAll('[data-tool-call-id="call-duplicate"]').length,
            };
        }"""
    )

    assert result == {
        "reordered": {
            "sameExecChip": True,
            "sameFsChip": True,
            "sameExecPanel": True,
            "sameFsPanel": True,
            "order": ["filesystem", "exec"],
        },
        "removed": {
            "sameExecChip": True,
            "fsRemoved": True,
            "activeToolKey": "",
            "chipCount": 1,
            "panelCount": 1,
        },
        "duplicateChips": 2,
    }


def test_keyed_rail_keeps_opened_memory_note_rows(browser_page):
    result = browser_page.evaluate(
        """async () => {
            document.getElementById('boot-shell').hidden = true;
            document.getElementById('app-layout').classList.remove('boot-hidden');
            U.ceoFeed.replaceChildren();
            S.activeSessionId = 'browser-rail-note';
            S.ceoFeedRenderSessionId = 'browser-rail-note';
            S.ceoFeedFollowLatest = false;
            const noteTool = (callId, notes) => ({
                tool_call_id: callId,
                tool_name: 'memory_note',
                status: 'success',
                arguments_text: JSON.stringify({ ref: Object.keys(notes)[0] }),
                output_text: JSON.stringify({ notes }),
            });
            const baseNotes = { n1a2b3: '# 第一份\\n正文一', n4c5d6: '# 第二份\\n正文二' };
            const turn = createPendingCeoTurn('user', { scrollMode: 'preserve' });
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [noteTool('call-n', baseNotes)] }]);
            turn.listEl.querySelector('[data-tool-call-id="call-n"]').click();
            const rowsBefore = Array.from(turn.listEl.querySelectorAll('.task-trace-note-details'));
            rowsBefore[1].open = true;

            // 第一次 keyed：面板还没记下渲染产物，整段重写照旧发生，但展开态要搬回去。
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [noteTool('call-n', baseNotes)] }], { mode: 'keyed' });
            await whenTraceHydrationSettled();
            const rowsAfterFirst = Array.from(turn.listEl.querySelectorAll('.task-trace-note-details'));

            // 第二次 keyed：内容没变就不该再碰 DOM。
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [noteTool('call-n', baseNotes)] }], { mode: 'keyed' });
            await whenTraceHydrationSettled();
            const rowsAfterSecond = Array.from(turn.listEl.querySelectorAll('.task-trace-note-details'));

            // 内容真变了：重写必须发生，展开态仍要按 note 身份搬回。
            const grownNotes = { ...baseNotes, n7e8f9: '# 第三份\\n正文三' };
            renderCeoTurnsIntoTurn(turn, [{ seq: 1, turn_id: 'turn-1', text: '', status: 'completed', tools: [noteTool('call-n', grownNotes)] }], { mode: 'keyed' });
            await whenTraceHydrationSettled();
            const rowsAfterChange = Array.from(turn.listEl.querySelectorAll('.task-trace-note-details'));

            return {
                rowsBefore: rowsBefore.length,
                panelOpen: turn.listEl.querySelector('.task-trace-round-panel').hidden === false,
                firstPassRewrote: rowsAfterFirst[1] !== rowsBefore[1],
                openAfterFirst: rowsAfterFirst.map((row) => row.open),
                secondPassKeptNodes: rowsAfterSecond[1] === rowsAfterFirst[1],
                openAfterSecond: rowsAfterSecond.map((row) => row.open),
                changeRewrote: rowsAfterChange[1] !== rowsAfterSecond[1],
                refsAfterChange: rowsAfterChange.map((row) => row.dataset.noteRef),
                openAfterChange: rowsAfterChange.map((row) => row.open),
            };
        }"""
    )

    assert result == {
        "rowsBefore": 2,
        "panelOpen": True,
        "firstPassRewrote": True,
        "openAfterFirst": [False, True],
        "secondPassKeptNodes": True,
        "openAfterSecond": [False, True],
        "changeRewrote": True,
        "refsAfterChange": ["n1a2b3", "n4c5d6", "n7e8f9"],
        "openAfterChange": [False, True, False],
    }
