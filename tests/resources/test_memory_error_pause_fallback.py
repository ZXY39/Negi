"""MemoryError 兜底：异常必须转成可恢复的 error 暂停，不得直接判任务失败。

锁定的四条行为：
1. 节点回合内 MemoryError，诊断落账自身再失败，仍抛 NodePausedError。
2. 节点回合入口读库 MemoryError，仍抛 NodePausedError。
3. 任务级旁路 MemoryError，任务保持 in_progress + 根节点 error 暂停。
4. error_log/pause 都写失败时，仍有内存缓冲留痕且照抛 NodePausedError。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from main.errors import NodePausedError
from main.service.runtime_service import MainRuntimeService


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f"chat backend should not be called: {kwargs!r}")


def _make_service(tmp_path: Path) -> MainRuntimeService:
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="web",
    )
    service._assert_worker_available = lambda: None
    return service


@pytest.mark.asyncio
async def test_memory_error_survives_diagnostics_store_failure(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("memory diagnostics", session_id="web:shared")

        async def fail_context(**kwargs):
            raise MemoryError("heap exhausted")

        service.node_runner._context_preparer = fail_context

        def broken_diagnostics(**kwargs):
            raise MemoryError("diagnostics read failed")

        service.node_runner._capture_memory_error_diagnostics = broken_diagnostics

        with pytest.raises(NodePausedError):
            await service.node_runner.run_node(record.task_id, record.root_node_id)

        node = service.get_node(record.root_node_id)
        assert node is not None
        assert node.status == "in_progress"
        assert node.pause_reason == "error"
        assert service.store.get_task_node_pause(record.root_node_id) is not None
        assert "MemoryError" in service.log_service.list_task_error_logs(record.task_id)[0].error_text
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_memory_error_at_turn_entry_becomes_paused(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    original_get_task = service.store.get_task
    try:
        record = await service.create_task("entry memory", session_id="web:shared")

        def broken_get_task(task_id):
            raise MemoryError("store read failed")

        service.store.get_task = broken_get_task

        with pytest.raises(NodePausedError):
            await service.node_runner.run_node(record.task_id, record.root_node_id)
    finally:
        service.store.get_task = original_get_task
        await service.close()


@pytest.mark.asyncio
async def test_task_level_resource_exhaustion_pauses_task(tmp_path: Path, monkeypatch) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("task memory", session_id="web:shared")
        actor = service.task_actor_service

        async def noop(*args, **kwargs):
            return None

        monkeypatch.setattr(actor, "_resume_task_paused_nodes", noop)
        monkeypatch.setattr(actor, "_consume_resume_intents", noop)
        monkeypatch.setattr(actor, "_reconcile_orphan_in_progress_nodes", noop)
        monkeypatch.setattr(actor, "_dispatch_runnable_nodes", noop)
        monkeypatch.setattr(actor, "_resume_pending_notice_nodes", noop)
        monkeypatch.setattr(actor, "_resume_inflight_final_acceptance", noop)

        async def boom(*args, **kwargs):
            raise MemoryError("scheduler path failed")

        monkeypatch.setattr(actor, "_execute_root_with_settlement_beats", boom)

        await actor.run_task(record.task_id)

        task = service.get_task(record.task_id)
        assert task is not None
        assert task.status == "in_progress"
        node = service.get_node(record.root_node_id)
        assert node is not None
        assert node.pause_reason == "error"
        assert service.store.get_task_node_pause(record.root_node_id) is not None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_error_ledger_failure_still_raises_node_paused(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    original_append = service.log_service.append_task_error_log
    original_pause = service.log_service.set_node_pause_state
    try:
        record = await service.create_task("ledger failure", session_id="web:shared")

        async def fail_context(**kwargs):
            raise RuntimeError("provider unavailable")

        service.node_runner._context_preparer = fail_context

        def broken_append(*args, **kwargs):
            raise OSError("disk full")

        def broken_pause(*args, **kwargs):
            raise OSError("disk full")

        service.log_service.append_task_error_log = broken_append
        service.log_service.set_node_pause_state = broken_pause

        with pytest.raises(NodePausedError):
            await service.node_runner.run_node(record.task_id, record.root_node_id)

        assert list(service.node_runner._unpersisted_error_logs)
    finally:
        service.log_service.append_task_error_log = original_append
        service.log_service.set_node_pause_state = original_pause
        await service.close()
