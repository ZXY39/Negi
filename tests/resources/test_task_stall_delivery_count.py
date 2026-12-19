"""停滞通知的送达计数：同一静默窗口里这是第几次送达，由服务端读数给出。

实盘里模型唯一能数出"第 5 次"的办法是数上下文里的副本；把旧副本折掉之后那条路不成立，
所以序号必须由注入侧从任务运行元数据算出来并印进束里。锚点一变就是新一次静默窗口，
计数从 1 重起——锚点与计数成对存放，不需要单独的清零通路。

新契约下"注入"发生在前门装配那一处：渲染（`heartbeat_notice_payload`）只读数，落账发生在
通知真正进请求体之后的销账（`heartbeat_notice_consumed`）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.core.messages import UserInputMessage
from g3ku.heartbeat import notice_bridge
from g3ku.heartbeat.prompt_lane import _task_stall_lines
from g3ku.heartbeat.session_events import SessionHeartbeatEventQueue
from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.runtime import skill_roster_notice
from g3ku.session.manager import SessionManager
from main.protocol import now_iso
from main.service.runtime_service import MainRuntimeService


@pytest.fixture(autouse=True)
def _isolated_notice_ledgers():
    """通知台账与桥接回调都是进程级单例，用例之间必须从空开始。"""
    skill_roster_notice.clear_skill_roster_notice_stores()
    notice_bridge.clear()
    yield
    notice_bridge.clear()
    skill_roster_notice.clear_skill_roster_notice_stores()


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f"chat backend should not be called here: {kwargs!r}")


class _FakeHeartbeatSession:
    """普通回合替身：`prompt` 里照前门那处唯一装配点做通知节装配 + 销账。"""

    def __init__(self, *, output: str = "", session_key: str = "") -> None:
        self.state = SimpleNamespace(status="idle", is_running=False)
        self.prompts: list[UserInputMessage] = []
        self.notice_messages: list[dict] = []
        self._output = output
        self._session_key = str(session_key or "")

    def subscribe(self, listener):
        _ = listener

        def _unsubscribe() -> None:
            return None

        return _unsubscribe

    async def prompt(self, user_message, persist_transcript: bool = False) -> SimpleNamespace:
        _ = persist_transcript
        self.prompts.append(user_message)
        payload = notice_bridge.pending_events(self._session_key)
        if payload is not None:
            notice_message, _delivered, bundle_message = (
                skill_roster_notice.deliver_notice_and_bundle(
                    skill_roster_notice.session_scope_key(self._session_key),
                    [],
                    now=now_iso(),
                    heartbeat_events=payload,
                )
            )
            for message in (notice_message, bundle_message):
                if message is not None:
                    self.notice_messages.append(dict(message))
            if bundle_message is not None:
                notice_bridge.mark_consumed(self._session_key, payload)
        return SimpleNamespace(output=self._output, is_silent_reply=bool(self._output == ""))


class _RuntimeManager:
    def __init__(self, session) -> None:
        self._session = session

    def get_or_create(self, **kwargs):
        _ = kwargs
        return self._session


async def _noop_enqueue_task(_task_id: str) -> None:
    return None


def _service(tmp_path: Path) -> MainRuntimeService:
    return MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="embedded",
    )


def _anchor(minutes_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


def _stall_event(task_id: str, anchor: str, bucket: int, session_id: str):
    return SessionHeartbeatEventQueue().enqueue(
        session_id=session_id,
        source="main_runtime",
        reason="task_stall",
        dedupe_key=f"task-stall:{task_id}:{bucket}:{anchor}",
        payload={
            "task_id": task_id,
            "session_id": session_id,
            "title": "stall counting",
            "reason": "suspected_stall",
            "stalled_minutes": bucket,
            "bucket_minutes": bucket,
            "last_visible_output_at": anchor,
        },
        delay_seconds=0.0,
    )


@pytest.mark.asyncio
async def test_delivery_index_rises_in_the_same_window_and_restarts_with_a_new_anchor(
    tmp_path: Path,
) -> None:
    """同锚点两次注入 → 1、2；锚点换了 → 回到 1；没注入成功不落账，序号不跳号。"""
    service = _service(tmp_path)
    try:
        record = await service.create_task("stall counting", session_id="web:ceo-count")
        task_id = record.task_id
        heartbeat = WebSessionHeartbeatService(
            workspace=tmp_path,
            agent=SimpleNamespace(tool_execution_manager=None),
            runtime_manager=_RuntimeManager(_FakeHeartbeatSession()),
            main_task_service=service,
            session_manager=SessionManager(tmp_path),
        )
        anchor = _anchor(45)

        first = _stall_event(task_id, anchor, 40, "web:ceo-count")
        assert heartbeat._enrich_event_payload_for_lane(first)["delivery_index"] == 1
        # 渲染不等于送达：只有注入成功那趟才落账
        assert heartbeat._enrich_event_payload_for_lane(first)["delivery_index"] == 1
        heartbeat._record_task_stall_deliveries([first])
        meta = service.log_service.read_task_runtime_meta(task_id) or {}
        assert int(meta.get("stall_delivery_count") or 0) == 1
        assert str(meta.get("stall_notice_anchor") or "") == anchor

        second = _stall_event(task_id, anchor, 50, "web:ceo-count")
        assert heartbeat._enrich_event_payload_for_lane(second)["delivery_index"] == 2
        heartbeat._record_task_stall_deliveries([second])
        meta = service.log_service.read_task_runtime_meta(task_id) or {}
        assert int(meta.get("stall_delivery_count") or 0) == 2

        # 节点重新产出可见输出 ⇒ 新的静默窗口，序号从 1 起
        new_anchor = _anchor(25)
        service.log_service.update_task_runtime_meta(task_id, last_visible_output_at=new_anchor)
        third = _stall_event(task_id, new_anchor, 20, "web:ceo-count")
        assert heartbeat._enrich_event_payload_for_lane(third)["delivery_index"] == 1
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_injected_stall_bundle_prints_the_delivery_reading(tmp_path: Path) -> None:
    """通知节里的束体必须带 `Delivery:` 那行，落账发生在注入之后。"""
    session_id = "web:ceo-print"
    session_manager = SessionManager(tmp_path)
    persisted = session_manager.get_or_create(session_id)
    session_manager.save(persisted)
    live_session = _FakeHeartbeatSession(session_key=session_id)
    service = _service(tmp_path)
    service.global_scheduler.enqueue_task = _noop_enqueue_task
    try:
        record = await service.create_task("stall print", session_id=session_id)
        anchor = _anchor(45)
        service.log_service.update_task_runtime_meta(
            record.task_id,
            last_visible_output_at=anchor,
            last_stall_notice_bucket_minutes=0,
        )
        heartbeat = WebSessionHeartbeatService(
            workspace=tmp_path,
            agent=SimpleNamespace(tool_execution_manager=None),
            runtime_manager=_RuntimeManager(live_session),
            main_task_service=service,
            session_manager=session_manager,
        )
        heartbeat._started = True
        notice_bridge.register(
            pending_reader=heartbeat.heartbeat_notice_payload,
            consumed_sink=heartbeat.heartbeat_notice_consumed,
        )
        heartbeat.enqueue_task_stall_payload(
            service.build_task_stall_payload(
                record.task_id,
                bucket_minutes=40,
                last_visible_output_at=anchor,
            )
        )

        # 渲染阶段只读数：台账此刻还是空的。
        rendered = heartbeat.heartbeat_notice_payload(session_id)
        assert rendered is not None
        assert "Delivery: 1 notice(s) for this silent window" in str(rendered.get("text") or "")
        meta = service.log_service.read_task_runtime_meta(record.task_id) or {}
        assert int(meta.get("stall_delivery_count") or 0) == 0

        await heartbeat._run_session(session_id)

        # 唤醒起的是空正文普通回合；束体随通知节进请求体，销账在那里发生。
        assert str(live_session.prompts[0].content) == ""
        assert len(live_session.notice_messages) == 1
        notice_text = str(live_session.notice_messages[0].get("content") or "")
        assert notice_text.startswith(skill_roster_notice.RUNTIME_NOTICE_MARKER)
        assert "Delivery: 1 notice(s) for this silent window" in notice_text
        meta = service.log_service.read_task_runtime_meta(record.task_id) or {}
        assert int(meta.get("stall_delivery_count") or 0) == 1
        assert str(meta.get("stall_notice_anchor") or "") == anchor
    finally:
        await service.close()


def test_no_delivery_reading_means_no_line() -> None:
    """读数缺失就不印这行，不填 0（0 会被读成"第一次"，而真实形态是"没读数"）。"""
    payload = {
        "task_id": "task:count",
        "title": "t",
        "reason": "suspected_stall",
        "stalled_minutes": 40,
        "bucket_minutes": 40,
        "last_visible_output_at": "2026-11-02T09:33:36+00:00",
        "brief_text": "b",
        "latest_node_summary": "n",
        "runtime_summary_excerpt": "r",
    }
    without = "\n".join(_task_stall_lines(dict(payload), []))
    assert "Delivery:" not in without
    with_reading = "\n".join(_task_stall_lines({**payload, "delivery_index": 3}, []))
    assert "Delivery: 3 notice(s) for this silent window" in with_reading
