"""内部（心跳/cron）回合的可见尾巴：中断出口必须留下可重建的转录行。

内部轮的用户行 `ui_visible=false`，界面上能看到的是助手侧的正文与工具轨道。
因此它只要已经跑过东西，任何“没有最终正文”的出口都不能把整行丢掉：

- 排队补充在工具边界接管（`follow_up_interrupt`）：落空正文助手行，快照按
  `follow_up_interrupt + turns` 画成“正常结束、无最终正文”。
- 手动暂停 / 取消落在收尾窗口：落 `status=paused + manual_pause_archive` 行。
- 没有接管、也没有可见正文的内部静默轮：维持不写行，避免给每轮空 ACK 加噪。

前门把静默判据经 `_apply_silent_signal_to_session` 回填到 session 的
`_last_silent_reply/_last_follow_up_interrupt`；测试用假 runner 复现同一契约。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage
from g3ku.runtime import web_ceo_sessions
from g3ku.runtime.api import websocket_ceo
from g3ku.runtime.session_agent import RuntimeAgentSession
from g3ku.session.manager import SessionManager


class _CancelToken:
    def cancel(self, *, reason: str = "") -> None:
        _ = reason


class _HeartbeatController:
    def clear_session(self, session_id: str) -> None:
        _ = session_id


@pytest.fixture(autouse=True)
def _patch_web_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _noop_refresh(*, force: bool = False, reason: str = "") -> None:
        _ = force, reason

    monkeypatch.setattr("g3ku.shells.web.refresh_web_agent_runtime", _noop_refresh)
    monkeypatch.setattr(web_ceo_sessions, "workspace_path", lambda: tmp_path)


def _build_loop(tmp_path: Path, *, runner: object) -> SimpleNamespace:
    registered: dict[str, set[asyncio.Task]] = {}

    def _register_active_task(session_key: str, task: asyncio.Task) -> None:
        registered.setdefault(str(session_key or "").strip(), set()).add(task)

        def _cleanup(done: asyncio.Task) -> None:
            bucket = registered.get(str(session_key or "").strip())
            if bucket is None:
                return
            bucket.discard(done)
            if not bucket:
                registered.pop(str(session_key or "").strip(), None)

        task.add_done_callback(_cleanup)

    async def _cancel_session_tasks(session_key: str) -> int:
        tasks = list(registered.pop(str(session_key or "").strip(), set()))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    return SimpleNamespace(
        model="gpt-test",
        reasoning_effort=None,
        sessions=SessionManager(tmp_path),
        multi_agent_runner=runner,
        memory_manager=None,
        commit_service=None,
        prompt_trace=False,
        web_session_heartbeat=_HeartbeatController(),
        create_session_cancellation_token=lambda _key: _CancelToken(),
        release_session_cancellation_token=lambda _key, _token: None,
        cancel_session_tasks=_cancel_session_tasks,
        _register_active_task=_register_active_task,
        _use_rag_memory=lambda: False,
    )


def _session(tmp_path: Path, *, runner: object, key: str = "web:ceo-internal-tail") -> RuntimeAgentSession:
    return RuntimeAgentSession(
        _build_loop(tmp_path, runner=runner),
        session_key=key,
        channel="web",
        chat_id=key.rsplit(":", 1)[-1],
    )


def _heartbeat_input(text: str = "[SESSION EVENTS]\n后台任务已完成。") -> UserInputMessage:
    return UserInputMessage(
        content=text,
        metadata={
            "heartbeat_internal": True,
            "heartbeat_stable_rules_text": "rules",
            "heartbeat_event_bundle_text": text,
            "heartbeat_event_dedupe_keys": ["test:event"],
        },
    )


def _rows(tmp_path: Path, key: str) -> list[dict]:
    return list(SessionManager(tmp_path).get_or_create(key).messages or [])


def _assistant_rows(tmp_path: Path, key: str, turn_id: str) -> list[dict]:
    return [
        row
        for row in _rows(tmp_path, key)
        if str(row.get("role") or "") == "assistant"
        and str(row.get("turn_id") or "") == turn_id
    ]


class _FollowUpInterruptRunner:
    """模拟前门在工具批次边界被待发送补充接管的那一跳。"""

    def __init__(self, *, queued_text: str | None = "把还没做的做了", mid_text: str = "") -> None:
        self.queued_text = queued_text
        self.mid_text = mid_text

    async def run_turn(self, *, user_input, session, on_progress):
        _ = user_input, on_progress
        if self.queued_text is not None:
            await session.queue_follow_up_batch([self.queued_text], persist_transcript=True)
        if self.mid_text:
            session._state.latest_message = self.mid_text
        session._last_silent_reply = True
        session._last_silent_reason = "本轮在工具批次结束后由待发送补充接管，收尾交给下一轮"
        session._last_follow_up_interrupt = self.queued_text is not None
        return ""


class _CancelledMidStreamRunner:
    """模拟取消落在“正文已经流出去、回合还没落盘”的收尾窗口。"""

    async def run_turn(self, *, user_input, session, on_progress):
        _ = user_input, on_progress
        session._assistant_segment_open = True
        session._state.latest_message = "正在改第二族的前缀识别"
        raise asyncio.CancelledError()


# -- 出口 1：排队补充接管 ---------------------------------------------------


@pytest.mark.asyncio
async def test_heartbeat_turn_taken_over_by_queued_message_leaves_visible_row(
    tmp_path: Path,
) -> None:
    key = "web:ceo-internal-tail-takeover"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(), key=key)

    await session.prompt_heartbeat(_heartbeat_input(), already_injected=True)

    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id
    rows = _assistant_rows(tmp_path, key, turn_id)
    assert len(rows) == 1
    metadata = dict(rows[0].get("metadata") or {})
    assert metadata.get("follow_up_interrupt") is True
    assert metadata.get("silent_reply") is True
    assert metadata.get("source") == "heartbeat"
    assert rows[0].get("content") == ""

    snapshot = websocket_ceo._build_ceo_snapshot(
        _rows(tmp_path, key),
        session_id=key,
        frontdoor_turns=[
            {
                "seq": 1,
                "turn_id": turn_id,
                "text": "",
                "created_at": "2026-12-09T11:33:57+08:00",
                "status": "completed",
                "tools": [{"tool_call_id": "call_1", "tool_name": "exec", "status": "success"}],
            }
        ],
    )
    assistant_items = [item for item in snapshot if item.get("role") == "assistant"]
    assert len(assistant_items) == 1
    assert assistant_items[0].get("follow_up_interrupt") is True
    assert assistant_items[0].get("turns")


# -- 守卫：没有接管标记的空内部轮仍然不写行 ---------------------------------


@pytest.mark.asyncio
async def test_heartbeat_silent_empty_turn_without_follow_up_writes_no_row(
    tmp_path: Path,
) -> None:
    key = "web:ceo-internal-tail-silent-ack"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(queued_text=None), key=key)

    await session.prompt_heartbeat(_heartbeat_input(), already_injected=True)

    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id
    assert _assistant_rows(tmp_path, key, turn_id) == []


# -- 出口 2：手动暂停 -------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_pause_archives_running_heartbeat_turn(tmp_path: Path) -> None:
    key = "web:ceo-internal-tail-pause"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(), key=key)
    heartbeat = _heartbeat_input()
    heartbeat.metadata["_transcript_turn_id"] = "heartbeatturn01"
    session._last_prompt = heartbeat
    session._active_turn_id = "heartbeatturn01"
    session._state.is_running = True
    session._state.status = "running"
    session._state.latest_message = "正在改第二族的前缀识别"

    await session.pause(manual=True)

    rows = _assistant_rows(tmp_path, key, "heartbeatturn01")
    assert len(rows) == 1
    assert rows[0].get("status") == "paused"
    metadata = dict(rows[0].get("metadata") or {})
    assert metadata.get("source") == "manual_pause_archive"
    assert metadata.get("archived_paused_turn") is True
    assert rows[0].get("content") == "正在改第二族的前缀识别"


# -- 出口 3：取消落在收尾窗口 ----------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_heartbeat_turn_archives_visible_body(tmp_path: Path) -> None:
    key = "web:ceo-internal-tail-cancel"
    session = _session(tmp_path, runner=_CancelledMidStreamRunner(), key=key)

    with pytest.raises(asyncio.CancelledError):
        await session.prompt_heartbeat(_heartbeat_input(), already_injected=True)

    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id
    rows = _assistant_rows(tmp_path, key, turn_id)
    assert len(rows) == 1
    assert rows[0].get("status") == "paused"
    assert dict(rows[0].get("metadata") or {}).get("source") == "manual_pause_archive"
    assert rows[0].get("content") == "正在改第二族的前缀识别"


# -- 守卫：没有可见工作的内部暂停仍然不写行 ---------------------------------


@pytest.mark.asyncio
async def test_manual_pause_of_quiet_heartbeat_writes_no_row(tmp_path: Path) -> None:
    key = "web:ceo-internal-tail-quiet-pause"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(), key=key)
    heartbeat = _heartbeat_input()
    heartbeat.metadata["_transcript_turn_id"] = "quietheartbeat01"
    session._last_prompt = heartbeat
    session._active_turn_id = "quietheartbeat01"
    session._state.is_running = True
    session._state.status = "running"

    await session.pause(manual=True)

    assert _assistant_rows(tmp_path, key, "quietheartbeat01") == []

