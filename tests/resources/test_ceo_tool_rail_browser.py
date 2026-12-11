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


def test_keyed_rail_transfers_live_panel_choice_to_existing_ledger_chip(browser_page):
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
                tools: [{ tool_call_id: 'call-a|fc-a', tool_name: 'exec', status: 'success', arguments_text: '{}', output_text: 'ok' }],
            }];
            renderCeoTurnsIntoTurn(turn, turns);
            const ledgerChip = turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]');
            const ledgerPanel = turn.listEl.querySelector('.task-trace-round-panel');
            applyCeoToolEventToTurn(turn, {
                kind: 'tool_start',
                tool_name: 'exec',
                status: 'running',
                tool_call_id: 'call-a',
                turn_seq: 1,
                arguments_text: 'exec (purpose=A)',
                timestamp: '2026-12-11T09:00:02Z',
                source: 'user',
            });
            const liveChip = turn.liveToolStepsEl.querySelector('[data-tool-call-id="call-a"]');
            liveChip.click();
            turn.liveToolBatchOpen = false;
            turn.liveToolBatchGroupIndex = null;
            renderCeoTurnsIntoTurn(turn, turns, { mode: 'keyed' });
            await whenTraceHydrationSettled();
            return {
                liveRemoved: !liveChip.isConnected,
                ledgerSame: turn.listEl.querySelector('[data-tool-call-id="call-a|fc-a"]') === ledgerChip,
                ledgerVisible: ledgerChip.hidden === false,
                panelExpanded: ledgerPanel.hidden === false,
                activeToolKey: ledgerChip.closest('.task-trace-round-tools').dataset.activeToolKey,
            };
        }"""
    )

    assert result == {
        "liveRemoved": True,
        "ledgerSame": True,
        "ledgerVisible": True,
        "panelExpanded": True,
        "activeToolKey": "turn:1:tool:call-a|fc-a",
    }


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
