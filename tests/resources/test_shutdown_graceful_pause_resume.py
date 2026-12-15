from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import main.api.bootstrap_rest as bootstrap_rest
from g3ku.heartbeat.session_service import WebSessionHeartbeatService
from g3ku.shells import web as web_shell
from main.models import NodeFinalResult, NodeRecord, TaskRecord, TokenUsageSummary
from main.protocol import now_iso
from main.service.runtime_service import MainRuntimeService
from main.storage.sqlite_store import SQLiteTaskStore


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f"chat backend should not be called in this test: {kwargs!r}")


def _task_record(task_id: str, root_node_id: str, *, is_paused: bool = False, pause_requested: bool = False) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        session_id="web:shared",
        title="demo",
        user_request="demo",
        status="in_progress",
        root_node_id=root_node_id,
        max_depth=1,
        created_at="2026-03-29T00:00:00+08:00",
        updated_at="2026-03-29T00:00:00+08:00",
        is_paused=is_paused,
        pause_requested=pause_requested,
        token_usage=TokenUsageSummary(tracked=True),
        metadata={},
    )


def _node_record(task_id: str, node_id: str) -> NodeRecord:
    return NodeRecord(
        node_id=node_id,
        task_id=task_id,
        parent_node_id=None,
        root_node_id=node_id,
        depth=0,
        node_kind="execution",
        status="in_progress",
        goal="demo",
        prompt="demo",
        input="demo",
        output=[],
        check_result="",
        final_output="",
        can_spawn_children=False,
        created_at="2026-03-29T00:00:00+08:00",
        updated_at="2026-03-29T00:00:00+08:00",
        token_usage=TokenUsageSummary(tracked=True),
        token_usage_by_model=[],
        metadata={},
    )


class _FakeScheduler:
    def __init__(self) -> None:
        self.enqueued: list[str] = []
        self.cancelled: list[str] = []

    async def enqueue_task(self, task_id: str) -> None:
        self.enqueued.append(str(task_id))

    async def cancel_task(self, task_id: str) -> None:
        self.cancelled.append(str(task_id))

    def is_active(self, task_id: str) -> bool:
        return False

    def is_queued(self, task_id: str) -> bool:
        return str(task_id) in self.enqueued

    async def close(self) -> None:
        pass


def _make_worker_service(tmp_path: Path) -> MainRuntimeService:
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="worker",
    )
    service._start_worker_loops = lambda: None
    service.global_scheduler = _FakeScheduler()
    return service


def _seed_task(service: MainRuntimeService, task_id: str, root_node_id: str, *, is_paused: bool = False) -> None:
    task_record = _task_record(task_id, root_node_id, is_paused=is_paused, pause_requested=is_paused)
    service.store.upsert_task(task_record)
    service.store.upsert_node(_node_record(task_id, root_node_id))


# ---------------------------------------------------------------------------
# shutdown_pause_registry ledger
# ---------------------------------------------------------------------------

def test_shutdown_pause_registry_roundtrip(tmp_path: Path) -> None:
    store = SQLiteTaskStore(tmp_path / "runtime.sqlite3")
    try:
        assert store.list_shutdown_pause_entries() == []

        key = store.record_shutdown_pause_entry(kind="task", ref_id="task:1")
        assert key == "task:task:1"
        store.record_shutdown_pause_entry(kind="session", ref_id="web:shared", channel="web", chat_id="shared")
        # Upsert must not duplicate rows.
        store.record_shutdown_pause_entry(kind="session", ref_id="web:shared", channel="web", chat_id="shared")

        tasks = store.list_shutdown_pause_entries(kind="task")
        sessions = store.list_shutdown_pause_entries(kind="session")
        assert len(tasks) == 1
        assert tasks[0]["entry_key"] == "task:task:1"
        assert len(sessions) == 1
        assert sessions[0]["channel"] == "web"
        assert sessions[0]["chat_id"] == "shared"
        assert len(store.list_shutdown_pause_entries()) == 2

        assert store.mark_shutdown_pause_entry_consumed(kind="session", ref_id="web:shared") is True
        assert store.list_shutdown_pause_entries() == tasks
        assert store.mark_shutdown_pause_entry_consumed(kind="session", ref_id="web:shared") is False
    finally:
        store.close()


def test_shutdown_pause_registry_rejects_unknown_kind(tmp_path: Path) -> None:
    store = SQLiteTaskStore(tmp_path / "runtime.sqlite3")
    try:
        with pytest.raises(ValueError, match="invalid_shutdown_pause_entry"):
            store.record_shutdown_pause_entry(kind="node", ref_id="node:1")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# worker startup auto-resume
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_worker_startup_auto_resumes_shutdown_paused_task(tmp_path: Path) -> None:
    service = _make_worker_service(tmp_path)
    _seed_task(service, "task:graceful", "node:graceful", is_paused=True)
    service.store.record_shutdown_pause_entry(kind="task", ref_id="task:graceful")
    # A ledger row whose task disappeared must be retired, not crash startup.
    service.store.record_shutdown_pause_entry(kind="task", ref_id="task:gone")

    await service.startup()

    task = service.store.get_task("task:graceful")
    assert task is not None
    assert bool(task.is_paused) is False
    assert bool(task.pause_requested) is False
    assert "task:graceful" in service.global_scheduler.enqueued
    assert (task.metadata or {}).get("recovery_notice", "") == ""
    assert service.store.list_shutdown_pause_entries(kind="task") == []
    await service.close()


@pytest.mark.asyncio
async def test_shutdown_pause_on_enter_wait_park_resumes_silently_on_startup(tmp_path: Path) -> None:
    """停机暂停压在 `enter_wait` 停靠回合上时，重启必须能按台账静默恢复。

    实盘 task:93f215c1db72 的形状：优雅停机写暂停旗标 → 在飞回合以 enter_wait 停靠收口 →
    根节点被落成 success ⇒ 任务 success ⇒ 终态不变量清掉暂停旗标 ⇒ 16:15:56 新 worker
    取到那条 pause_task 只剩 `{"skipped":"pause_intent_cleared"}`，常驻产线死亡。
    """
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="embedded",
    )
    park_summary = "本回合已按 enter_wait 停靠，等待消息唤醒。"

    async def _pause_then_park(**kwargs):
        task = kwargs["task"]
        service.log_service.set_pause_state(task.task_id, pause_requested=True, is_paused=True)
        return NodeFinalResult(
            status="success",
            delivery_status="partial",
            summary=park_summary,
            answer="",
            evidence=[],
            remaining_work=[],
            blocking_reason="",
        )

    service.node_runner._react_loop.run = _pause_then_park

    record = await service.create_task("shutdown pause during park", session_id="web:shared")
    for _ in range(200):
        current = service.get_task(record.task_id)
        if (
            current is not None
            and current.is_paused
            and not service.global_scheduler.is_active(record.task_id)
        ):
            break
        await asyncio.sleep(0.01)
    paused = service.get_task(record.task_id)
    assert paused is not None
    assert paused.status == "in_progress"
    assert paused.is_paused is True
    service.store.record_shutdown_pause_entry(kind="task", ref_id=record.task_id)
    await service.close()

    worker = _make_worker_service(tmp_path)
    try:
        await worker.startup()

        resumed = worker.store.get_task(record.task_id)
        assert resumed is not None
        assert resumed.status == "in_progress"
        assert bool(resumed.is_paused) is False and bool(resumed.pause_requested) is False
        # 静默恢复：不产生异常停机通知
        assert str((resumed.metadata or {}).get("recovery_notice") or "").strip() == ""
        root = worker.store.get_node(record.root_node_id)
        assert root is not None
        assert root.status == "in_progress"
        assert park_summary not in str(root.final_output or "")
        assert record.task_id in worker.global_scheduler.enqueued
        assert worker.store.list_shutdown_pause_entries(kind="task") == []
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_worker_startup_resumes_shutdown_paused_task_but_keeps_root_pause(tmp_path: Path) -> None:
    service = _make_worker_service(tmp_path)
    _seed_task(service, "task:root-pause", "node:root-pause", is_paused=True)
    service.log_service.set_node_pause_state(
        "task:root-pause",
        "node:root-pause",
        pause_requested=True,
        is_paused=True,
        pause_reason="error",
    )
    service.store.record_shutdown_pause_entry(kind="task", ref_id="task:root-pause")

    await service.startup()

    task = service.store.get_task("task:root-pause")
    assert task is not None
    assert bool(task.is_paused) is False and bool(task.pause_requested) is False
    root = service.store.get_node("node:root-pause")
    assert root is not None and root.is_paused is True and root.pause_requested is True
    assert root.pause_reason == "error"
    assert "task:root-pause" in service.global_scheduler.enqueued
    await service.close()


@pytest.mark.asyncio
async def test_worker_startup_keeps_user_paused_task_paused(tmp_path: Path) -> None:
    service = _make_worker_service(tmp_path)
    _seed_task(service, "task:user-pause", "node:user-pause", is_paused=True)

    await service.startup()

    task = service.store.get_task("task:user-pause")
    assert task is not None
    assert bool(task.is_paused) is True
    assert "task:user-pause" not in service.global_scheduler.enqueued
    await service.close()


@pytest.mark.asyncio
async def test_worker_startup_abnormal_interruption_still_sets_recovery_notice(tmp_path: Path) -> None:
    service = _make_worker_service(tmp_path)
    _seed_task(service, "task:abnormal", "node:abnormal", is_paused=False)

    await service.startup()

    task = service.store.get_task("task:abnormal")
    assert task is not None
    assert str((task.metadata or {}).get("recovery_notice") or "").strip() == "本任务遇到异常停止，已回退到稳定步骤继续。"
    assert "task:abnormal" in service.global_scheduler.enqueued
    await service.close()


# ---------------------------------------------------------------------------
# leftover pause commands vs startup auto-resume
# ---------------------------------------------------------------------------

def _enqueue_pause_command_for(service: MainRuntimeService, task_id: str, command_id: str) -> None:
    service.store.enqueue_task_command(
        command_id=command_id,
        task_id=task_id,
        session_id="web:shared",
        command_type="pause_task",
        created_at=now_iso(),
        payload={"task_id": task_id},
    )


async def _drain_commands(service: MainRuntimeService) -> None:
    commands = service.store.claim_pending_task_commands(
        worker_id=service.worker_id or "worker",
        claimed_at=now_iso(),
    )
    for command in commands:
        await service._process_worker_command(command)


@pytest.mark.asyncio
async def test_startup_resume_supersedes_pause_command_left_by_previous_process(tmp_path: Path) -> None:
    """优雅停机没等到 drain 就把 pause 命令留给了下一个 worker：恢复之后它不得再落暂停。"""
    service = _make_worker_service(tmp_path)
    _seed_task(service, "task:graceful", "node:graceful", is_paused=True)
    service.store.record_shutdown_pause_entry(kind="task", ref_id="task:graceful")
    _enqueue_pause_command_for(service, "task:graceful", "cmd:stale-pause")

    await service.startup()
    await _drain_commands(service)

    task = service.store.get_task("task:graceful")
    assert task is not None
    assert bool(task.is_paused) is False
    assert bool(task.pause_requested) is False
    assert service.global_scheduler.cancelled == []
    settled = service.store.get_task_command("cmd:stale-pause")
    assert settled is not None
    assert settled["status"] == "completed"
    assert settled["result"].get("skipped") == "pause_intent_cleared"
    await service.close()


@pytest.mark.asyncio
async def test_pause_command_applies_while_pause_intent_is_still_set(tmp_path: Path) -> None:
    service = _make_worker_service(tmp_path)
    _seed_task(service, "task:queued-pause", "node:queued-pause", is_paused=True)
    _enqueue_pause_command_for(service, "task:queued-pause", "cmd:queued-pause")

    await _drain_commands(service)

    assert "task:queued-pause" in service.global_scheduler.cancelled
    settled = service.store.get_task_command("cmd:queued-pause")
    assert settled is not None
    assert settled["result"] == {}
    await service.close()


@pytest.mark.asyncio
async def test_force_pause_task_durably_works_without_live_worker(tmp_path: Path) -> None:
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="web",
    )
    _seed_task(service, "task:web-pause", "node:web-pause", is_paused=False)
    service.worker_state = lambda: "offline"

    result = await service.force_pause_task_durably("task:web-pause")

    assert result is not None
    assert bool(result.is_paused) is True
    assert bool(result.pause_requested) is True
    await service.close()


def test_release_task_worker_lease_durably_removes_stale_lease_row(tmp_path: Path) -> None:
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="web",
    )
    service.store.acquire_worker_lease(
        role="task_worker",
        worker_id="worker:old",
        holder_pid=99999,
        acquired_at="2026-09-06T10:00:00+08:00",
        heartbeat_at="2026-09-06T10:00:00+08:00",
        expires_at="2026-09-06T10:00:20+08:00",
        payload={},
    )

    assert service.release_task_worker_lease_durably() is True
    assert service.store.get_worker_lease("task_worker") is None
    assert service.release_task_worker_lease_durably() is False
    service.close()


# ---------------------------------------------------------------------------
# synchronous UI pause: pause-state drain payload
# ---------------------------------------------------------------------------

def _make_web_service_with_paused_task(tmp_path: Path) -> MainRuntimeService:
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="web",
    )
    _seed_task(service, "task:ui-pause", "node:ui-root", is_paused=True)
    frames = [
        service.log_service._default_frame(node_id="node:ui-root", depth=0, node_kind="execution", phase="before_model"),
        service.log_service._default_frame(node_id="node:ui-child", depth=1, node_kind="execution", phase="waiting_tool_results"),
    ]
    service.log_service.replace_runtime_frames(
        "task:ui-pause",
        frames=frames,
        active_node_ids=["node:ui-root"],
        runnable_node_ids=["node:ui-child"],
        waiting_node_ids=[],
        publish_snapshot=False,
    )
    return service


def _mark_worker_online(service: MainRuntimeService) -> None:
    service.store.upsert_worker_status(
        worker_id="worker:live",
        role="task_worker",
        status="running",
        updated_at=now_iso(),
        payload={"execution_mode": "worker"},
    )


def _enqueue_pause_command(service: MainRuntimeService, *, command_id: str = "cmd:pause-1") -> None:
    service.store.enqueue_task_command(
        command_id=command_id,
        task_id="task:ui-pause",
        session_id="web:shared",
        command_type="pause_task",
        created_at=now_iso(),
        payload={"task_id": "task:ui-pause"},
    )


def test_pause_state_reports_draining_while_worker_command_unfinished(tmp_path: Path) -> None:
    service = _make_web_service_with_paused_task(tmp_path)
    _mark_worker_online(service)
    _enqueue_pause_command(service)

    payload = service.get_task_pause_state_payload("task:ui-pause")

    assert payload is not None
    assert payload["draining"] is True
    assert payload["is_paused"] is True
    assert payload["internal_total"] == 2
    assert payload["internal_stopped"] == 0
    service.close()


def test_pause_state_flips_to_stopped_when_command_finishes(tmp_path: Path) -> None:
    service = _make_web_service_with_paused_task(tmp_path)
    _mark_worker_online(service)
    _enqueue_pause_command(service)
    service.store.finish_task_command("cmd:pause-1", finished_at=now_iso(), success=True)

    payload = service.get_task_pause_state_payload("task:ui-pause")

    assert payload is not None
    assert payload["draining"] is False
    assert payload["internal_total"] == 2
    assert payload["internal_stopped"] == 2
    service.close()


def test_pause_state_not_draining_when_worker_offline(tmp_path: Path) -> None:
    service = _make_web_service_with_paused_task(tmp_path)
    _enqueue_pause_command(service)

    payload = service.get_task_pause_state_payload("task:ui-pause")

    assert payload is not None
    assert payload["worker_state"] == "offline"
    assert payload["draining"] is False
    assert payload["internal_stopped"] == payload["internal_total"]
    service.close()


def test_pause_state_requires_paused_flags(tmp_path: Path) -> None:
    service = _make_web_service_with_paused_task(tmp_path)
    _mark_worker_online(service)
    _enqueue_pause_command(service)
    # Resume clears the flags: the pending command must no longer render as draining.
    service.log_service.set_pause_state("task:ui-pause", pause_requested=False, is_paused=False)

    payload = service.get_task_pause_state_payload("task:ui-pause")

    assert payload is not None
    assert payload["draining"] is False
    service.close()


def test_pause_state_unknown_task_returns_none(tmp_path: Path) -> None:
    service = _make_web_service_with_paused_task(tmp_path)
    assert service.get_task_pause_state_payload("task:missing") is None
    service.close()


# ---------------------------------------------------------------------------
# web-side graceful pause helper
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_shutdown_blocks_runtime_rebootstrap_and_agent_rebuild(monkeypatch) -> None:
    """退出窗口内并发请求不得在垂死进程里重建 agent / 重跑启动体（含 auto-resume）。"""
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _slow_pause(agent, runtime_manager):
        _ = agent, runtime_manager
        entered.set()
        await release.wait()
        return {"paused_sessions": 0, "paused_tasks": 0}

    async def _noop_async(*args, **kwargs):
        _ = args, kwargs
        return None

    async def _cancel_sessions(_key: str) -> int:
        return 0

    agent = SimpleNamespace(
        cron_service=None,
        _active_tasks={},
        main_task_service=None,
        background_pool=None,
        cancel_session_tasks=_cancel_sessions,
        close_mcp=_noop_async,
    )
    monkeypatch.setattr(web_shell, "_global_agent", agent)
    monkeypatch.setattr(web_shell, "_global_bus", None)
    monkeypatch.setattr(web_shell, "_global_runtime_manager", None)
    monkeypatch.setattr(web_shell, "_global_web_heartbeat", None)
    monkeypatch.setattr(web_shell, "_global_outbound_drain_task", None)
    monkeypatch.setattr(web_shell, "_global_task_worker_watchdog_task", None)
    monkeypatch.setattr(web_shell, "_global_outbox_reconcile_task", None)
    monkeypatch.setattr(web_shell, "_global_queued_follow_up_replay_task", None)
    monkeypatch.setattr(web_shell, "_global_tray_process", None)
    monkeypatch.setattr(web_shell, "_global_qq_official_services", {})
    monkeypatch.setattr(web_shell, "pause_running_work_for_shutdown", _slow_pause)
    monkeypatch.setattr(web_shell, "shutdown_managed_task_worker", _noop_async)
    monkeypatch.setattr(
        web_shell,
        "get_bootstrap_security_service",
        lambda: SimpleNamespace(is_unlocked=lambda: True),
    )

    shutdown_task = asyncio.create_task(web_shell.shutdown_web_runtime())
    await entered.wait()
    assert web_shell.is_web_runtime_shutting_down() is True

    boot_calls: list[str] = []
    monkeypatch.setattr(
        web_shell,
        "_runtime_services_boot_done",
        lambda _agent=None: boot_calls.append("boot_done") or False,
    )
    await web_shell.ensure_web_runtime_services(SimpleNamespace())
    assert boot_calls == []
    with pytest.raises(RuntimeError, match="shutting down"):
        web_shell.get_agent()

    release.set()
    await shutdown_task
    assert web_shell.is_web_runtime_shutting_down() is False


@pytest.mark.asyncio
async def test_pause_running_work_for_shutdown_records_sessions_and_tasks() -> None:
    calls: list[str] = []
    ledger: list[dict[str, str]] = []

    class _Store:
        def __init__(self) -> None:
            self.tasks = [
                SimpleNamespace(task_id="task:running", status="in_progress", is_paused=False),
                SimpleNamespace(task_id="task:user-paused", status="in_progress", is_paused=True),
                SimpleNamespace(task_id="task:done", status="success", is_paused=False),
            ]

        def list_tasks(self):
            return list(self.tasks)

        def record_shutdown_pause_entry(self, **kwargs) -> None:
            ledger.append({str(key): str(value) for key, value in kwargs.items()})

    class _Service:
        def __init__(self) -> None:
            self.store = _Store()

        async def startup(self) -> None:
            calls.append("startup")

        async def pause_task(self, task_id: str) -> None:
            calls.append(f"pause_task:{task_id}")

    class _Session:
        def __init__(self, key: str, running: bool) -> None:
            self.key = key
            self.state = SimpleNamespace(is_running=running, status="running" if running else "idle")

        async def pause(self, *, manual: bool = False) -> None:
            calls.append(f"pause_session:{self.key}:{manual}")

    class _Manager:
        def __init__(self) -> None:
            self.sessions = {
                "web:shared": _Session("web:shared", running=True),
                "web:idle": _Session("web:idle", running=False),
            }

        def list_sessions(self) -> list[str]:
            return ["web:idle", "web:shared"]

        def get(self, session_key: str):
            return self.sessions.get(session_key)

        def session_meta(self, session_key: str):
            return ("web", "shared")

    agent = SimpleNamespace(main_task_service=_Service())
    result = await web_shell.pause_running_work_for_shutdown(agent=agent, runtime_manager=_Manager())

    assert result == {"paused_sessions": 1, "paused_tasks": 1}
    assert "startup" in calls
    assert "pause_session:web:shared:True" in calls
    assert "pause_task:task:running" in calls
    assert "pause_task:task:user-paused" not in calls
    assert {"kind": "session", "ref_id": "web:shared", "channel": "web", "chat_id": "shared"} in ledger
    assert {"kind": "task", "ref_id": "task:running"} in ledger


async def test_pause_running_work_for_shutdown_no_agent_is_noop() -> None:
    result = await web_shell.pause_running_work_for_shutdown(agent=None, runtime_manager=None)
    assert result == {"paused_sessions": 0, "paused_tasks": 0}


@pytest.mark.asyncio
async def test_wait_shutdown_pause_commands_drained_waits_until_worker_finishes() -> None:
    polls: list[list[dict[str, str]]] = [
        [{"command_type": "pause_task", "task_id": "task:1"}],
        [{"command_type": "pause_task", "task_id": "task:1"}],
        [],
    ]
    state = {"index": 0}

    class _Store:
        def list_unfinished_task_commands(self, **kwargs):
            item = polls[state["index"]]
            state["index"] += 1
            return list(item)

    class _Service:
        store = _Store()

        def worker_state(self) -> str:
            return "online"

    drained = await web_shell.wait_shutdown_pause_commands_drained(
        _Service(),
        task_ids={"task:1"},
        timeout_s=2.0,
    )
    assert drained is True
    assert state["index"] == 3


@pytest.mark.asyncio
async def test_wait_shutdown_pause_commands_drained_gives_up_when_worker_offline() -> None:
    state = {"polls": 0}

    class _Store:
        def list_unfinished_task_commands(self, **kwargs):
            state["polls"] += 1
            return [{"command_type": "pause_task", "task_id": "task:1"}]

    class _Service:
        store = _Store()

        def worker_state(self) -> str:
            return "offline"

    drained = await web_shell.wait_shutdown_pause_commands_drained(
        _Service(),
        task_ids={"task:1"},
        timeout_s=1.0,
    )
    assert drained is True
    assert state["polls"] == 1


@pytest.mark.asyncio
async def test_wait_shutdown_pause_commands_drained_times_out_on_stuck_worker() -> None:
    class _Store:
        def list_unfinished_task_commands(self, **kwargs):
            return [{"command_type": "pause_task", "task_id": "task:1"}]

    class _Service:
        store = _Store()

        def worker_state(self) -> str:
            return "online"

    drained = await web_shell.wait_shutdown_pause_commands_drained(
        _Service(),
        task_ids={"task:1"},
        timeout_s=0.3,
    )
    assert drained is False


@pytest.mark.asyncio
async def test_wait_shutdown_pause_commands_drained_ignores_other_command_types() -> None:
    class _Store:
        def list_unfinished_task_commands(self, **kwargs):
            return [{"command_type": "resume_task", "task_id": "task:1"}]

    class _Service:
        store = _Store()

        def worker_state(self) -> str:
            return "online"

    drained = await web_shell.wait_shutdown_pause_commands_drained(
        _Service(),
        task_ids={"task:1"},
        timeout_s=0.3,
    )
    assert drained is True


@pytest.mark.asyncio
async def test_shutdown_drain_ignores_previous_generation_claims(tmp_path: Path) -> None:
    """死代际的滞留领取不为关停空等：只剩它时不进轮询，立即返回。"""
    service = _make_web_service_with_paused_task(tmp_path)
    _mark_worker_online(service)
    _enqueue_pause_command(service)
    service.store.claim_pending_task_commands(worker_id="worker:dead", claimed_at=now_iso())

    started = time.monotonic()
    drained = await web_shell.wait_shutdown_pause_commands_drained(
        service,
        task_ids={"task:ui-pause"},
        timeout_s=0.5,
    )
    elapsed = time.monotonic() - started

    assert drained is True
    assert elapsed < 0.2
    await service.close()


# ---------------------------------------------------------------------------
# web-side startup session resume
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_resume_shutdown_paused_sessions_enqueues_and_keeps_ledger_until_injection(tmp_path: Path) -> None:
    store = SQLiteTaskStore(tmp_path / "runtime.sqlite3")
    store.record_shutdown_pause_entry(kind="session", ref_id="web:resume", channel="web", chat_id="resume")
    store.record_shutdown_pause_entry(kind="session", ref_id="web:missing", channel="web", chat_id="missing")
    try:
        woken: list[str] = []
        cycles: list[str] = []

        class _Path:
            def __init__(self, exists: bool) -> None:
                self._exists = exists

            def exists(self) -> bool:
                return self._exists

        class _SessionManager:
            def get_path(self, session_key: str):
                return _Path(session_key == "web:resume")

        class _Manager:
            def __init__(self) -> None:
                self.created: list[str] = []

            def get_or_create(self, *, session_key: str, channel: str, chat_id: str):
                self.created.append(f"{session_key}|{channel}|{chat_id}")
                return SimpleNamespace()

        class _Heartbeat:
            def enqueue_shutdown_resume(self, session_id: str, *, cycle_id: str = "") -> bool:
                woken.append(str(session_id))
                cycles.append(str(cycle_id))
                return True

        agent = SimpleNamespace(main_task_service=SimpleNamespace(store=store), sessions=_SessionManager())
        manager = _Manager()
        resumed = await web_shell.resume_shutdown_paused_sessions(agent=agent, runtime_manager=manager, heartbeat=_Heartbeat())

        assert resumed == 1
        assert woken == ["web:resume"]
        # 唤醒的去重键按台账行分期，必须有台账 created_at 作为 cycle id。
        assert cycles and cycles[0].strip()
        assert manager.created == ["web:resume|web|resume"]
        # 缺失 session 的 retire 保留；成功 enqueue 的 ledger 行留到续跑回合收尾后消费。
        remaining = store.list_shutdown_pause_entries(kind="session")
        assert [item["ref_id"] for item in remaining] == ["web:resume"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# heartbeat shutdown_resume event lane
# ---------------------------------------------------------------------------

def _resume_event() -> object:
    from g3ku.heartbeat.session_events import SessionHeartbeatEventQueue

    return SessionHeartbeatEventQueue().enqueue(
        session_id="web:shared",
        source="main_runtime",
        reason="shutdown_resume",
        dedupe_key="shutdown-resume:web:shared",
        payload={"session_id": "web:shared", "event_reason": "shutdown_resume"},
        delay_seconds=0.0,
    )


def test_shutdown_resume_bundle_only_reminds_and_never_mandates_a_visible_reply(tmp_path: Path) -> None:
    """停机续跑的事件束只"描述发生了什么 + 提醒继续处理"。

    旧契约在这里强制模型给一条用户可见回复，答不上来就进修复轮；新契约把处置交回
    模型：束里只有事实行与一句提醒，机器不再规定回复形状。
    """
    from g3ku.heartbeat.prompt_lane import build_heartbeat_prompt_lane

    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=None,
        runtime_manager=None,
        main_task_service=None,
        session_manager=None,
        reply_notifier=None,
    )
    events = [_resume_event()]
    bundle = build_heartbeat_prompt_lane(
        provider_model="test",
        stable_rules_text="",
        events=[{"reason": "shutdown_resume", "session_id": "web:shared"}],
    ).event_bundle_text

    assert "Session resumed automatically after the project process restarted" in bundle
    assert "Complete the user's previously interrupted request now." in bundle
    # 没有"必须给可见回复"的机器强制，也不带任何稳定规则段。
    assert "user-visible reply" not in bundle
    # 束里那条事件仍然是 shutdown_resume，不是被当成终态渲染。
    assert events[0].reason == "shutdown_resume"

    # 内部回合那一族已删：这条车道上不再有稳定规则、强制可见回复与修复轮。
    for removed in (
        "_build_heartbeat_user_input",
        "_build_heartbeat_stable_rules",
        "_events_require_visible_reply",
        "_visible_reply_requires_repair",
        "_fixed_visible_reply_error_text",
        "_internal_ack_label",
    ):
        assert not hasattr(service, removed), removed


def test_resume_turn_id_is_claimed_only_for_a_pure_shutdown_resume_bundle(tmp_path: Path) -> None:
    """只有整束都是 shutdown_resume 时，唤醒才把被截断回合的 id 写进输入 metadata。"""
    from g3ku.heartbeat.session_events import SessionHeartbeatEventQueue

    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=None,
        runtime_manager=None,
        main_task_service=None,
        session_manager=None,
        reply_notifier=None,
    )
    resume = _resume_event()
    terminal = SessionHeartbeatEventQueue().enqueue(
        session_id="web:shared",
        source="main_runtime",
        reason="task_terminal",
        dedupe_key="task-terminal:task:x:success",
        payload={"task_id": "task:x", "status": "success"},
    )
    assert resume is not None and terminal is not None

    class _Session:
        @staticmethod
        def _find_resumable_paused_archive_turn_id(_persisted):
            return "T1"

    session = _Session()
    persisted = SimpleNamespace(messages=[])

    assert service._resume_turn_id_for_events(session, persisted, [resume]) == "T1"
    # 混束不认领：答的不是用户那条被截断的提问。
    assert service._resume_turn_id_for_events(session, persisted, [resume, terminal]) == ""
    assert service._resume_turn_id_for_events(session, persisted, [terminal]) == ""


def test_heartbeat_enqueue_shutdown_resume_requests_wake_when_started(monkeypatch, tmp_path: Path) -> None:
    service = WebSessionHeartbeatService(
        workspace=tmp_path,
        agent=None,
        runtime_manager=None,
        main_task_service=None,
        session_manager=None,
        reply_notifier=None,
    )
    requests: list[tuple[str, float]] = []
    monkeypatch.setattr(service._wake, "request", lambda session_id, *, delay_s: requests.append((str(session_id), float(delay_s))))
    service._started = True

    assert service.enqueue_shutdown_resume("web:shared") is True
    assert requests == [("web:shared", 0.25)]
    # Duplicate within the same queue lifetime is rejected.
    assert service.enqueue_shutdown_resume("web:shared") is False
    # 跨关机轮次：同一会话的下一次关机用新台账行 created_at，必须还能入队。
    assert service.enqueue_shutdown_resume("web:shared", cycle_id="2026-12-08T00:38:55+08:00") is True
    assert service.enqueue_shutdown_resume("web:shared", cycle_id="2026-12-08T00:38:55+08:00") is False


# ---------------------------------------------------------------------------
# bootstrap exit endpoint ledger recording
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bootstrap_exit_records_shutdown_pause_ledger(monkeypatch) -> None:
    calls: list[str] = []
    ledger: list[tuple[str, str]] = []

    class _Security:
        def is_unlocked(self) -> bool:
            return True

    class _RuntimeManager:
        def list_sessions(self) -> list[str]:
            return ["web:shared"]

        def get(self, session_id: str):
            if session_id != "web:shared":
                return None
            return SimpleNamespace(state=SimpleNamespace(is_running=True, status="running"))

        async def pause(self, session_id: str, *, manual: bool = False) -> int:
            calls.append(f"pause_session:{session_id}:{manual}")
            return 1

        def session_meta(self, session_id: str):
            return ("web", "shared")

    class _Store:
        def list_tasks(self):
            return [SimpleNamespace(task_id="task:1", status="in_progress", is_paused=False)]

        def record_shutdown_pause_entry(self, **kwargs) -> None:
            ledger.append((str(kwargs.get("kind") or ""), str(kwargs.get("ref_id") or "")))

    class _TaskService:
        def __init__(self) -> None:
            self.store = _Store()

        async def startup(self) -> None:
            calls.append("startup")

        async def pause_task(self, task_id: str):
            calls.append(f"pause_task:{task_id}")
            return None

    agent = SimpleNamespace(sessions=None, main_task_service=_TaskService())
    runtime_manager = _RuntimeManager()

    async def _snapshot() -> dict[str, object]:
        return {"has_running_work": False, "running_sessions": [], "running_tasks": [], "summary_text": "idle"}

    async def _snapshot_idle() -> dict[str, object]:
        return {"has_running_work": False, "running_sessions": [], "running_tasks": [], "summary_text": "idle"}

    monkeypatch.setattr(bootstrap_rest, "_service", lambda: _Security())
    monkeypatch.setattr(bootstrap_rest, "get_agent", lambda: agent)
    monkeypatch.setattr(bootstrap_rest, "get_runtime_manager", lambda _agent=None: runtime_manager)
    monkeypatch.setattr(bootstrap_rest, "_running_work_snapshot", _snapshot_idle)

    paused = await bootstrap_rest._pause_running_work()

    assert paused == {"paused_sessions": 1, "paused_tasks": 1}
    assert ledger == [("session", "web:shared"), ("task", "task:1")]
