"""内部（cron）回合的可见尾巴 + 唤醒回合不再走内部车道。

心跳事件束已改由 `[RUNTIME_NOTICE]` 的一节随请求体注入，唤醒侧只在会话空闲时起一个
**空正文的普通回合**。因此：

- 内部车道只剩 cron：它的三个中断出口必须仍然留下可重建的转录行（`source=cron`）。
  内部轮的用户行 `ui_visible=false`，界面上能看到的是助手侧的正文与工具轨道，所以它
  只要已经跑过东西，任何"没有最终正文"的出口都不能把整行丢掉。
- 唤醒回合是普通可见回合：不写任何隐藏规则行 / 事件束行，`message_end` 不带心跳标记，
  本轮没有可见用户行 ⇒ 不写回合边界快照（它没有可点击的用户消息，却按同一个窗口修剪，
  会把用户轮的快照挤掉）。

前门把静默判据经 `_apply_silent_signal_to_session` 回填到 session 的
`_last_silent_reply/_last_follow_up_interrupt`；测试用假 runner 复现同一契约。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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


def _cron_input(text: str = "到点提醒：把日报发出去") -> UserInputMessage:
    return UserInputMessage(
        content=text,
        metadata={
            "cron_internal": True,
            "cron_job_id": "job-42",
            "cron_reminder_text": text,
        },
    )


def _wake_input(metadata: dict[str, Any] | None = None) -> UserInputMessage:
    """唤醒侧起的空正文普通回合：正文为空、心跳事件由通知节带进来。"""
    return UserInputMessage(content="", metadata=dict(metadata or {}))


def _rows(tmp_path: Path, key: str) -> list[dict]:
    return list(SessionManager(tmp_path).get_or_create(key).messages or [])


def _assistant_rows(tmp_path: Path, key: str, turn_id: str) -> list[dict]:
    return [
        row
        for row in _rows(tmp_path, key)
        if str(row.get("role") or "") == "assistant"
        and str(row.get("turn_id") or "") == turn_id
    ]


def _internal_prompt_rows(tmp_path: Path, key: str) -> list[dict]:
    return [
        row
        for row in _rows(tmp_path, key)
        if str((row.get("metadata") or {}).get("internal_prompt_kind") or "").strip()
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


class _PlainReplyRunner:
    """普通回复：给一句可见正文就收尾。"""

    def __init__(self, text: str = "后台任务已完成，无需你处理。") -> None:
        self.text = text

    async def run_turn(self, *, user_input, session, on_progress):
        _ = user_input, on_progress
        return self.text


class _CancelledMidStreamRunner:
    """模拟取消落在"正文已经流出去、回合还没落盘"的收尾窗口。"""

    async def run_turn(self, *, user_input, session, on_progress):
        _ = user_input, on_progress
        session._assistant_segment_open = True
        session._state.latest_message = "正在改第二族的前缀识别"
        raise asyncio.CancelledError()


# -- cron 出口 1：排队补充接管 -----------------------------------------------


@pytest.mark.asyncio
async def test_cron_turn_taken_over_by_queued_message_leaves_visible_row(
    tmp_path: Path,
) -> None:
    key = "web:ceo-internal-tail-takeover"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(), key=key)

    await session.prompt(_cron_input())

    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id
    rows = _assistant_rows(tmp_path, key, turn_id)
    assert len(rows) == 1
    metadata = dict(rows[0].get("metadata") or {})
    assert metadata.get("follow_up_interrupt") is True
    assert metadata.get("silent_reply") is True
    assert metadata.get("source") == "cron"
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


# -- cron 守卫：没有接管标记的空内部轮仍然不写行 ---------------------------


@pytest.mark.asyncio
async def test_cron_silent_empty_turn_without_follow_up_writes_no_row(
    tmp_path: Path,
) -> None:
    key = "web:ceo-internal-tail-silent-ack"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(queued_text=None), key=key)

    await session.prompt(_cron_input())

    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id
    assert _assistant_rows(tmp_path, key, turn_id) == []


# -- cron 出口 2：手动暂停 ---------------------------------------------------


@pytest.mark.asyncio
async def test_manual_pause_archives_running_cron_turn(tmp_path: Path) -> None:
    key = "web:ceo-internal-tail-pause"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(), key=key)
    cron = _cron_input()
    cron.metadata["_transcript_turn_id"] = "cronturn01"
    session._last_prompt = cron
    session._active_turn_id = "cronturn01"
    session._state.is_running = True
    session._state.status = "running"
    session._state.latest_message = "正在改第二族的前缀识别"

    await session.pause(manual=True)

    rows = _assistant_rows(tmp_path, key, "cronturn01")
    assert len(rows) == 1
    assert rows[0].get("status") == "paused"
    metadata = dict(rows[0].get("metadata") or {})
    assert metadata.get("source") == "manual_pause_archive"
    assert metadata.get("archived_paused_turn") is True
    assert rows[0].get("content") == "正在改第二族的前缀识别"


# -- cron 出口 3：取消落在收尾窗口 ------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_cron_turn_archives_visible_body(tmp_path: Path) -> None:
    key = "web:ceo-internal-tail-cancel"
    session = _session(tmp_path, runner=_CancelledMidStreamRunner(), key=key)

    with pytest.raises(asyncio.CancelledError):
        await session.prompt(_cron_input())

    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id
    rows = _assistant_rows(tmp_path, key, turn_id)
    assert len(rows) == 1
    assert rows[0].get("status") == "paused"
    assert dict(rows[0].get("metadata") or {}).get("source") == "manual_pause_archive"
    assert rows[0].get("content") == "正在改第二族的前缀识别"


# -- cron 守卫：没有可见工作的内部暂停仍然不写行 -----------------------------


@pytest.mark.asyncio
async def test_manual_pause_of_quiet_cron_writes_no_row(tmp_path: Path) -> None:
    key = "web:ceo-internal-tail-quiet-pause"
    session = _session(tmp_path, runner=_FollowUpInterruptRunner(), key=key)
    cron = _cron_input()
    cron.metadata["_transcript_turn_id"] = "quietcron01"
    session._last_prompt = cron
    session._active_turn_id = "quietcron01"
    session._state.is_running = True
    session._state.status = "running"

    await session.pause(manual=True)

    assert _assistant_rows(tmp_path, key, "quietcron01") == []


# -- 唤醒回合：普通回合，不再是内部车道 -------------------------------------


@pytest.mark.asyncio
async def test_wake_turn_is_an_ordinary_turn_without_hidden_internal_rows(
    tmp_path: Path,
) -> None:
    """心跳事件走通知节：唤醒回合自己不落任何隐藏规则行 / 事件束行。"""
    key = "web:ceo-wake-no-hidden-rows"
    session = _session(tmp_path, runner=_PlainReplyRunner(), key=key)

    await session.prompt(_wake_input())

    assert _internal_prompt_rows(tmp_path, key) == []
    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id
    rows = _assistant_rows(tmp_path, key, turn_id)
    assert len(rows) == 1
    metadata = dict(rows[0].get("metadata") or {})
    # 普通回合不盖内部来源标记：心跳不再是一条可辨认的车道。
    assert metadata.get("source") != "heartbeat"
    assert "heartbeat_internal" not in metadata


@pytest.mark.asyncio
async def test_wake_turn_message_end_carries_no_heartbeat_markers(tmp_path: Path) -> None:
    """`message_end` 只有 `silent_reply` 与 `source`；心跳标记两个字段已整体删除。"""
    key = "web:ceo-wake-message-end"
    session = _session(tmp_path, runner=_PlainReplyRunner(), key=key)
    seen: list[dict] = []

    def _on_event(event) -> None:
        if getattr(event, "type", "") == "message_end":
            seen.append(dict(event.payload or {}))

    session.subscribe(_on_event)
    await session.prompt(_wake_input())

    assert len(seen) == 1
    payload = seen[0]
    assert "heartbeat_internal" not in payload
    assert "heartbeat_reason" not in payload
    assert payload.get("source") == "user"


@pytest.mark.asyncio
async def test_wake_turn_without_a_visible_user_row_writes_no_turn_boundary_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有可见用户行的回合不写回合边界快照：它没有可点击的用户消息。"""
    key = "web:ceo-wake-no-boundary"
    session = _session(tmp_path, runner=_PlainReplyRunner(), key=key)
    boundary_writes: list[str] = []

    monkeypatch.setattr(
        web_ceo_sessions,
        "write_completed_continuity_snapshot",
        lambda session_id, snapshot: None,
    )
    monkeypatch.setattr(
        web_ceo_sessions,
        "write_turn_boundary_snapshot",
        lambda session_id, turn_id, snapshot: boundary_writes.append(str(turn_id or "")),
    )

    await session.prompt(_wake_input())
    assert session._active_turn_has_user_row is False
    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id

    session._active_turn_id = turn_id
    session._sync_completed_continuity_snapshot(source_reason="finalize")
    assert boundary_writes == []


@pytest.mark.asyncio
async def test_visible_turn_still_writes_its_turn_boundary_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对照臂：有可见用户行的回合照旧写快照，判据只摘掉"没有用户行"的那一类。"""
    key = "web:ceo-visible-boundary"
    session = _session(tmp_path, runner=_PlainReplyRunner(), key=key)
    boundary_writes: list[str] = []

    monkeypatch.setattr(
        web_ceo_sessions,
        "write_completed_continuity_snapshot",
        lambda session_id, snapshot: None,
    )
    monkeypatch.setattr(
        web_ceo_sessions,
        "write_turn_boundary_snapshot",
        lambda session_id, turn_id, snapshot: boundary_writes.append(str(turn_id or "")),
    )

    await session.prompt(UserInputMessage(content="今天有什么待办？", metadata={}))
    assert session._active_turn_has_user_row is True
    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id

    session._active_turn_id = turn_id
    session._sync_completed_continuity_snapshot(source_reason="finalize")
    assert boundary_writes == [turn_id]


@pytest.mark.asyncio
async def test_wake_turn_adopts_the_interrupted_turn_id_from_input_metadata(
    tmp_path: Path,
) -> None:
    """续跑认领改由唤醒侧写进输入 metadata：`_transcript_turn_id` 直接生效。"""
    key = "web:ceo-wake-resume"
    session = _session(tmp_path, runner=_PlainReplyRunner(), key=key)

    await session.prompt(
        _wake_input({"_transcript_turn_id": "interrupted01", "turn_interrupted_turn_id": "interrupted01"})
    )

    turn_id = str((session._last_prompt.metadata or {}).get("_transcript_turn_id") or "").strip()
    assert turn_id == "interrupted01"
    rows = _assistant_rows(tmp_path, key, "interrupted01")
    assert len(rows) == 1
    metadata = dict(rows[0].get("metadata") or {})
    assert metadata.get("turn_interrupted_turn_id") == "interrupted01"
