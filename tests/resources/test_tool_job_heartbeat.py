from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.heartbeat import notice_bridge
from g3ku.heartbeat.prompt_lane import build_heartbeat_prompt_lane
from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.runtime import skill_roster_notice
from g3ku.runtime.tool_jobs import tool_job_dedupe_key
from main.protocol import now_iso
from main.storage.sqlite_store import SQLiteTaskStore


@pytest.fixture(autouse=True)
def _isolated_notice_ledgers():
    """通知台账与桥接回调都是进程级单例，用例之间必须从空开始。"""
    skill_roster_notice.clear_skill_roster_notice_stores()
    notice_bridge.clear()
    yield
    notice_bridge.clear()
    skill_roster_notice.clear_skill_roster_notice_stores()


@pytest.fixture()
def store(tmp_path) -> SQLiteTaskStore:
    return SQLiteTaskStore(tmp_path / "runtime.sqlite3")


def _payload(status: str = "success", **overrides):
    payload = {
        "event_reason": "tool_job",
        "session_id": "web:demo",
        "job_id": "tooljob:demo",
        "tool_name": "exec",
        "status": status,
        "started_at": now_iso(),
        "finished_at": now_iso(),
        "elapsed_seconds": 125.0,
        "timeout_seconds": 1800.0,
        "turn_id": "turn-1",
        "tool_call_id": "call-1",
        "result_preview": "partial output",
        "result_ref": "artifact:demo",
        "recovery_policy": "model_decide",
        "stopped_by": "user" if status == "stopped_by_user" else "",
    }
    payload.update(overrides)
    return payload


def _service(store: SQLiteTaskStore) -> WebSessionHeartbeatService:
    return WebSessionHeartbeatService(
        workspace=".",
        agent=SimpleNamespace(),
        runtime_manager=SimpleNamespace(),
        main_task_service=SimpleNamespace(store=store),
        session_manager=SimpleNamespace(),
    )


def test_enqueue_tool_job_dedupes_by_job_and_status(store):
    service = _service(store)
    payload = _payload("success")

    assert service.enqueue_tool_job(payload) is True
    assert service.enqueue_tool_job(payload) is False
    events = service._events.peek("web:demo")
    assert len(events) == 1
    assert events[0].reason == "tool_job"
    assert events[0].source == "frontdoor"

    assert service.enqueue_tool_job(_payload("interrupted")) is True
    assert service.enqueue_tool_job({"session_id": "web:demo"}) is False


def test_tool_job_prompt_renders_each_terminal_status(store):
    service = _service(store)
    for status in ("success", "error", "timeout", "interrupted", "stopped_by_user"):
        service._events.clear_all()
        assert service.enqueue_tool_job(_payload(status))
        events = service._events.peek("web:demo")
        # 事件正文的唯一载体是 prompt_lane，按模型真正收到的那份束体验证。
        prompt = build_heartbeat_prompt_lane(
            provider_model="test",
            stable_rules_text="",
            events=[dict(event.payload or {}) for event in events],
        ).event_bundle_text
        assert "Background tool job tooljob:demo (exec)" in prompt
        if status == "success":
            assert "finished after 125s." in prompt
        if status == "error":
            assert "finished with an error after 125s." in prompt
        if status == "timeout":
            assert "timed out after 1800s." in prompt
        if status == "stopped_by_user":
            assert "用户手动停止" in prompt
        if status == "interrupted":
            assert "interrupted by the project process restart" in prompt
        # 处置指引已从 prompt_lane 清空：束里只留事实行，由模型自己决定要不要重跑。
        assert "Do not call the tool again" not in prompt

    bundle = build_heartbeat_prompt_lane(
        provider_model="test",
        stable_rules_text="",
        events=[_payload("stopped_by_user")],
    ).event_bundle_text
    assert "用户手动停止" in bundle


def test_stopped_owned_process_renders_as_process_not_tool_job(store):
    service = _service(store)
    payload = _payload(
        "stopped_by_user",
        kind="process",
        job_id="proc:4242",
        pid=4242,
        cmd="node server.js",
        result_preview="listening on :3000",
    )
    assert service.enqueue_tool_job(payload)
    events = service._events.peek("web:demo")
    prompt = build_heartbeat_prompt_lane(
        provider_model="test",
        stable_rules_text="",
        events=[dict(event.payload or {}) for event in events],
    ).event_bundle_text
    assert "Background process pid 4242 (node server.js)" in prompt
    assert "用户手动停止" in prompt
    assert "Background tool job" not in prompt


def test_exited_owned_process_renders_its_exit_code_and_log(store):
    service = _service(store)
    payload = _payload(
        "error",
        kind="process",
        job_id="proc:4242",
        dedupe_key="tool-job:proc:4242@1762000000.000:error",
        pid=4242,
        cmd="python probe.py",
        exit_code=3,
        log_path="C:/owned/probe.log",
        result_preview="Traceback: boom",
    )
    assert service.enqueue_tool_job(payload)
    events = service._events.peek("web:demo")
    prompt = build_heartbeat_prompt_lane(
        provider_model="test",
        stable_rules_text="",
        events=[dict(event.payload or {}) for event in events],
    ).event_bundle_text

    assert "Background process pid 4242 (python probe.py) finished with exit code 3" in prompt
    assert "Traceback: boom" in prompt
    assert "Log: C:/owned/probe.log" in prompt
    assert "用户手动停止" not in prompt
    assert "Background tool job" not in prompt


def test_finished_tool_job_line_keeps_its_shape_without_an_exit_code(store):
    service = _service(store)
    assert service.enqueue_tool_job(_payload("success"))
    prompt = build_heartbeat_prompt_lane(
        provider_model="test",
        stable_rules_text="",
        events=[dict(event.payload or {}) for event in service._events.peek("web:demo")],
    ).event_bundle_text

    assert "- Background tool job tooljob:demo (exec) finished after 125s." in prompt
    assert "exit code" not in prompt
    assert "Log:" not in prompt


def test_replay_and_ack_mark_the_outbox_delivered(store):
    service = _service(store)
    payload = _payload("success")
    dedupe_key = tool_job_dedupe_key("tooljob:demo", "success")
    store.put_tool_job_outbox(
        dedupe_key=dedupe_key,
        job_id="tooljob:demo",
        session_id="web:demo",
        created_at=now_iso(),
        payload=payload,
    )

    counts = service.replay_pending_outbox()
    assert counts["tool_job"] == 1
    events = service._events.peek("web:demo")
    assert len(events) == 1
    entry = store.get_tool_job_outbox(dedupe_key)
    assert entry is not None and entry["accepted"] is True

    service._ack_tool_job_events(events)
    entry = store.get_tool_job_outbox(dedupe_key)
    assert entry is not None and entry["delivery_state"] == "delivered"
    assert store.list_pending_tool_job_outbox() == []


def test_tool_job_bundle_is_injected_as_a_notice_section_and_consumed_once(store, tmp_path: Path):
    """工具作业终态经通知节注入，销账发生在通知真正进请求体之后。"""
    session_key = "web:demo"
    session_path = tmp_path / "session.jsonl"
    session_path.write_text("", encoding="utf-8")
    persisted = SimpleNamespace(metadata={}, messages=[], updated_at="")
    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=SimpleNamespace(),
        runtime_manager=SimpleNamespace(),
        main_task_service=SimpleNamespace(store=store),
        session_manager=SimpleNamespace(
            get_path=lambda _key: session_path,
            get_or_create=lambda _key: persisted,
            save=lambda _session: None,
        ),
    )
    dedupe_key = tool_job_dedupe_key("tooljob:demo", "success")
    store.put_tool_job_outbox(
        dedupe_key=dedupe_key,
        job_id="tooljob:demo",
        session_id=session_key,
        created_at=now_iso(),
        payload=_payload("success"),
    )
    assert service.replay_pending_outbox()["tool_job"] == 1

    service._started = True
    notice_bridge.register(
        pending_reader=service.heartbeat_notice_payload,
        consumed_sink=service.heartbeat_notice_consumed,
    )

    payload = notice_bridge.pending_events(session_key)
    assert payload is not None
    assert payload["keys"] == [dedupe_key]
    assert "Background tool job tooljob:demo (exec)" in str(payload.get("text") or "")
    # 渲染不等于注入：此刻队列、outbox、台账都还没销账。
    assert service._events.peek_ready(session_key) != []
    entry = store.get_tool_job_outbox(dedupe_key)
    assert entry is not None and entry["delivery_state"] != "delivered"

    _notice_message, _delivered, bundle_message = skill_roster_notice.deliver_notice_and_bundle(
        skill_roster_notice.session_scope_key(session_key),
        [],
        now=now_iso(),
        heartbeat_events=payload,
    )
    assert bundle_message is not None
    assert str(bundle_message.get("content") or "").startswith(skill_roster_notice.RUNTIME_NOTICE_MARKER)
    notice_bridge.mark_consumed(session_key, payload)

    assert service._events.peek_ready(session_key) == []
    entry = store.get_tool_job_outbox(dedupe_key)
    assert entry is not None and entry["delivery_state"] == "delivered"
    assert store.list_pending_tool_job_outbox() == []
    delivered = skill_roster_notice.notice_context_for(
        skill_roster_notice.session_scope_key(session_key)
    ).get("heartbeat_event_keys_delivered")
    assert list(delivered or []) == [dedupe_key]
    # 同一去重键不再入队，源表重放也进不了上下文第二次。
    assert service.enqueue_tool_job(_payload("success")) is False
    assert notice_bridge.pending_events(session_key) is None
