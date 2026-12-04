from __future__ import annotations

import asyncio
import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger

from g3ku.heartbeat.node_error_scanner import NodeErrorScanner
from main.errors import NodePausedError
from main.models import NodeFinalResult, NodeRecord, SpawnChildSpec, TaskRecord, TokenUsageSummary
from main.monitoring.models import TaskProjectionNodeRecord
from main.monitoring.query_service import TaskQueryService
from main.runtime.react_loop import ReActToolLoop
from main.runtime.task_actor_service import TaskNodeDispatcher
from main.service.runtime_service import MainRuntimeService
from main.storage.sqlite_store import SQLiteTaskStore


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f"chat backend should not be called in node pause tests: {kwargs!r}")


def _task_record(task_id: str, root_node_id: str) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        session_id="web:shared",
        title="pause test",
        user_request="pause test",
        status="in_progress",
        root_node_id=root_node_id,
        max_depth=2,
        created_at="2026-03-29T00:00:00+08:00",
        updated_at="2026-03-29T00:00:00+08:00",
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
        goal="pause test",
        prompt="pause test",
        input="pause test",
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


def _success_result(node_id: str) -> NodeFinalResult:
    text = f"{node_id} complete"
    return NodeFinalResult(
        status="success",
        delivery_status="final",
        summary=text,
        answer=text,
        evidence=[],
        remaining_work=[],
        blocking_reason="",
    )


def _execution_child(service: MainRuntimeService, *, task, parent, name: str):
    return service.node_runner._create_execution_child(
        task=task,
        parent=parent,
        spec=SpawnChildSpec(
            goal=f"{name} goal",
            prompt=f"{name} prompt",
            execution_policy={"mode": "focus"},
        ),
    )


async def _apply_resume_as_worker(service: MainRuntimeService, task_id: str, node_ids: list[str]):
    """模拟 worker 侧应用 resume（web leader 只写意图、入队、等结果）。"""
    previous = service.execution_mode
    service.execution_mode = "embedded"
    try:
        return await service._apply_resume_node_command(
            task_id,
            node_ids=list(node_ids),
            schedule_if_inactive=False,
        )
    finally:
        service.execution_mode = previous


async def _wait_until(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out waiting for condition")


def test_sqlite_pause_and_error_logs_are_crud_and_task_scoped(tmp_path: Path) -> None:
    store = SQLiteTaskStore(tmp_path / "runtime.sqlite3")
    try:
        task_id = "task:pause-crud"
        node_id = "node:pause-crud"
        store.upsert_task(_task_record(task_id, node_id))
        store.upsert_node(_node_record(task_id, node_id))
        store.update_node(node_id, lambda node: node.model_copy(update={"is_paused": True, "pause_requested": True, "pause_reason": "error"}))

        pause = store.upsert_task_node_pause(
            task_id=task_id,
            node_id=node_id,
            pause_reason="error",
            remark="provider unavailable",
            created_at="2026-03-29T00:00:01+08:00",
            updated_at="2026-03-29T00:00:01+08:00",
        )
        error = store.append_task_error_log(
            task_id=task_id,
            node_id=node_id,
            node_title="pause-crud",
            error_text="provider unavailable",
            created_at="2026-03-29T00:00:01+08:00",
        )

        assert store.get_task_node_pause(node_id) == pause
        assert store.list_task_node_pauses(task_id)[0].remark == "provider unavailable"
        assert store.list_task_error_logs(task_id)[0] == error
        pending = store.list_new_error_pauses()
        assert len(pending) == 1
        assert pending[0]["node_id"] == node_id

        store.mark_task_node_pause_delivered(pause.id)
        assert store.list_new_error_pauses() == []

        store.delete_task(task_id)
        assert store.get_task(task_id) is None
        assert store.list_task_node_pauses(task_id) == []
        assert store.list_task_error_logs(task_id) == []
    finally:
        store.close()


def test_sqlite_node_error_logs_filter_by_node(tmp_path: Path) -> None:
    store = SQLiteTaskStore(tmp_path / "runtime.sqlite3")
    try:
        task_id = "task:node-error-filter"
        node_a = "node:error-a"
        node_b = "node:error-b"
        store.upsert_task(_task_record(task_id, node_a))
        store.upsert_node(_node_record(task_id, node_a))
        store.upsert_node(_node_record(task_id, node_b))
        store.append_task_error_log(
            task_id=task_id,
            node_id=node_a,
            node_title="error-a",
            error_text="provider unavailable a",
            created_at="2026-03-29T00:00:01+08:00",
        )
        store.append_task_error_log(
            task_id=task_id,
            node_id=node_b,
            node_title="error-b",
            error_text="provider unavailable b",
            created_at="2026-03-29T00:00:02+08:00",
        )

        assert len(store.list_task_error_logs(task_id)) == 2
        node_logs = store.list_task_node_error_logs(task_id, node_a)
        assert len(node_logs) == 1
        assert node_logs[0].node_id == node_a
        assert node_logs[0].error_text == "provider unavailable a"
        assert store.list_task_node_error_logs(task_id, "node:missing") == []

        store.delete_task(task_id)
        assert store.list_task_node_error_logs(task_id, node_a) == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_node_error_becomes_error_pause_and_keeps_node_non_terminal(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("node error", session_id="web:shared")

        async def fail_context(**kwargs):
            raise RuntimeError("provider unavailable")

        service.node_runner._context_preparer = fail_context
        with pytest.raises(NodePausedError):
            await service.node_runner.run_node(record.task_id, record.root_node_id)

        node = service.get_node(record.root_node_id)
        assert node is not None
        assert node.status == "in_progress"
        assert node.pause_requested is True
        assert node.is_paused is True
        assert node.pause_reason == "error"
        assert service.log_service.list_task_error_logs(record.task_id)[0].error_text == "RuntimeError: provider unavailable"
        assert service.store.get_task_node_pause(record.root_node_id) is not None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_terminal_node_and_terminal_task_retire_the_pause_ledger(tmp_path: Path) -> None:
    """结案不留暂停台账：节点终态、任务终态各退休一次，错误历史仍留在 task_error_logs。

    实盘残骸是取消后留下的两条 `delivered=0` 暂停行——节点上的暂停标记已经被终态写清掉，
    台账行却还在，节点详情于是长期挂着一句"这节点还停着"的过期备注，而没有任何车道会把它
    读成待办（投递要求节点 in_progress，异常暂停补发要求节点仍带暂停位）。
    """
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("ledger retire", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="manual",
            remark="operator hold",
        )
        assert service.store.get_task_node_pause(record.root_node_id) is not None

        service.node_runner.fail_paused_node(record.task_id, record.root_node_id, "operator decided")
        assert service.store.get_task_node_pause(record.root_node_id) is None
        failed = service.get_node(record.root_node_id)
        assert failed is not None and failed.status == "failed"
        assert "operator decided" in str(failed.failure_reason or "")

        second = await service.create_task("ledger retire via sweep", session_id="web:shared")
        service.log_service.set_node_pause_state(
            second.task_id,
            second.root_node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="manual",
            remark="stale hold",
        )
        service.store.update_task(
            second.task_id,
            lambda item: item.model_copy(update={"status": "success"}),
        )
        assert service.store.get_task_node_pause(second.root_node_id) is not None
        service.log_service.sweep_residual_nodes(second.task_id)
        assert service.store.get_task_node_pause(second.root_node_id) is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_task_node_error_log_payload_is_scoped_to_node(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("node error payload", session_id="web:shared")
        task_id = record.task_id
        service.log_service.append_task_error_log(
            task_id,
            record.root_node_id,
            error_text="first boom",
            node_title="payload node",
        )
        service.log_service.append_task_error_log(
            task_id,
            "node:other",
            error_text="other boom",
            node_title="other node",
        )

        payload = service.get_task_node_error_log_payload(task_id, record.root_node_id)
        assert payload is not None
        assert payload["ok"] is True
        assert payload["node_id"] == record.root_node_id
        assert len(payload["items"]) == 1
        assert payload["items"][0]["error_text"] == "first boom"

        other_payload = service.get_task_node_error_log_payload(task_id, "node:other")
        assert other_payload is not None
        assert len(other_payload["items"]) == 1
        assert other_payload["items"][0]["error_text"] == "other boom"

        assert service.get_task_node_error_log_payload("task:missing", record.root_node_id) is None
    finally:
        await service.close()


def _paused_node_record(task_id: str, node_id: str) -> NodeRecord:
    node = _node_record(task_id, node_id)
    node.status = "in_progress"
    node.is_paused = True
    node.pause_requested = True
    node.pause_reason = "error"
    return node


def test_projection_record_carries_top_level_pause_fields(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    node = _paused_node_record("task:pause-render", "node:pause-render")
    projection = service.log_service._task_projection_node_record(node)
    assert projection.is_paused is True
    assert projection.pause_reason == "error"


def test_tree_text_label_renders_paused_status() -> None:
    node = _paused_node_record("task:pause-render", "node:pause-render")
    projection = TaskProjectionNodeRecord(
        node_id=node.node_id,
        task_id=node.task_id,
        status=node.status,
        is_paused=node.is_paused,
        pause_reason=node.pause_reason,
        payload={},
    )
    label = TaskQueryService._tree_text_label(projection, {})
    assert "paused(error)" in label
    assert "in_progress" not in label


def test_tree_text_label_falls_back_to_payload_pause_flag() -> None:
    # 历史投影未即时刷新时，顶层 is_paused 仍为 False，但 payload 已带暂停信息。
    projection = TaskProjectionNodeRecord(
        node_id="node:stale",
        task_id="task:stale",
        status="in_progress",
        is_paused=False,
        pause_reason="",
        payload={"is_paused": True, "pause_reason": "error"},
    )
    label = TaskQueryService._tree_text_label(projection, {})
    assert "paused(error)" in label


def test_tree_text_label_keeps_status_when_not_paused() -> None:
    projection = TaskProjectionNodeRecord(
        node_id="node:ok",
        task_id="task:ok",
        status="success",
        is_paused=False,
        pause_reason="",
        payload={},
    )
    label = TaskQueryService._tree_text_label(projection, {})
    assert ",success," in label
    assert "paused" not in label


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result_factory",
    [
        lambda: ReActToolLoop._invalid_final_submission_failure(reason="missing required status", count=1),
        lambda: ReActToolLoop._read_only_repeat_failure(signature="same-call", count=1, repair_text="change the query"),
        lambda: ReActToolLoop._xml_repair_failure(count=1, tool_names=["exec"], content_excerpt="<tool>"),
        lambda: ReActToolLoop._orphan_tool_result_failure(call_ids=["call:orphan"], strike_count=1),
    ],
)
async def test_react_circuit_breakers_become_resumable_error_pauses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result_factory,
) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("protocol circuit breaker", session_id="web:shared")
        guarded_result = result_factory()
        assert guarded_result.failure_disposition == "pause"
        assert "failure_disposition" not in guarded_result.payload_dict()

        async def return_guarded_result(**_kwargs) -> NodeFinalResult:
            return guarded_result

        monkeypatch.setattr(service.node_runner._react_loop, "run", return_guarded_result)
        with pytest.raises(NodePausedError):
            await service.node_runner.run_node(record.task_id, record.root_node_id)

        paused = service.get_node(record.root_node_id)
        assert paused is not None
        assert paused.status == "in_progress"
        assert paused.pause_requested is True
        assert paused.is_paused is True
        assert paused.pause_reason == "error"
        assert service.log_service.list_task_error_logs(record.task_id)[0].error_text == guarded_result.failure_text
        assert (paused.metadata or {}).get("result_payload") is None

        await _apply_resume_as_worker(service, record.task_id, [record.root_node_id])
        resumed = service.get_node(record.root_node_id)
        assert resumed is not None
        assert resumed.pause_requested is False
        assert resumed.is_paused is False

        async def return_success(**_kwargs) -> NodeFinalResult:
            return _success_result(record.root_node_id)

        monkeypatch.setattr(service.node_runner._react_loop, "run", return_success)
        completed = await service.node_runner.run_node(record.task_id, record.root_node_id)
        assert completed.status == "success"
        latest = service.get_node(record.root_node_id)
        assert latest is not None and latest.status == "success"
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_kind", ["canceled", "task_failed"])
async def test_circuit_breaker_result_respects_cancellation_and_task_terminal_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_kind: str,
) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task(f"terminal priority {terminal_kind}", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="priority child")
        guarded_result = ReActToolLoop._invalid_final_submission_failure(
            reason="missing required status",
            count=1,
        )

        async def return_guarded_result(**_kwargs) -> NodeFinalResult:
            if terminal_kind == "canceled":
                service.log_service.request_cancel(record.task_id)
            else:
                service.log_service.mark_task_failed(record.task_id, reason="task terminal")
            return guarded_result

        monkeypatch.setattr(service.node_runner._react_loop, "run", return_guarded_result)
        result = await service.node_runner.run_node(record.task_id, child.node_id)
        assert result.status == "failed"
        node = service.get_node(child.node_id)
        assert node is not None and node.status == "failed"
        assert node.is_paused is False
        assert service.log_service.list_task_error_logs(record.task_id) == []
        assert service.store.get_task_node_pause(child.node_id) is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_valid_failed_final_result_remains_terminal_not_error_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("business failure", session_id="web:shared")

        async def return_business_failure(**_kwargs) -> NodeFinalResult:
            return NodeFinalResult(
                status="failed",
                delivery_status="blocked",
                summary="business validation failed",
                answer="",
                evidence=[],
                remaining_work=[],
                blocking_reason="business validation failed",
            )

        monkeypatch.setattr(service.node_runner._react_loop, "run", return_business_failure)
        result = await service.node_runner.run_node(record.task_id, record.root_node_id)
        assert result.status == "failed"
        node = service.get_node(record.root_node_id)
        assert node is not None and node.status == "failed"
        assert node.is_paused is False
        assert service.log_service.list_task_error_logs(record.task_id) == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_dispatcher_keeps_paused_child_waiter_pending_and_resume_resolves_it(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("resume child", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        service.log_service.set_node_pause_state(
            record.task_id,
            child.node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="manual",
        )

        calls = 0

        async def fake_run_node(task_id: str, node_id: str) -> NodeFinalResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise NodePausedError(task_id, node_id)
            return _success_result(node_id)

        service.node_runner.run_node = fake_run_node  # type: ignore[method-assign]
        dispatcher = TaskNodeDispatcher(
            task_id=record.task_id,
            store=service.store,
            log_service=service.log_service,
            node_runner=service.node_runner,
        )
        service.task_actor_service._dispatchers[record.task_id] = dispatcher
        waiter = asyncio.create_task(dispatcher.execute_node(record.task_id, child.node_id))
        await _wait_until(lambda: calls == 1)
        assert not waiter.done()

        await _apply_resume_as_worker(service, record.task_id, [child.node_id])
        result = await asyncio.wait_for(waiter, timeout=2.0)
        assert result.status == "success"
        assert calls == 2
        resumed = service.get_node(child.node_id)
        assert resumed is not None and resumed.is_paused is False and resumed.pause_requested is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_failing_paused_child_resolves_parent_waiter_and_parent_continues(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("fail child", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        service.log_service.set_node_pause_state(
            record.task_id,
            child.node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="error",
            remark="provider unavailable",
        )

        dispatcher = TaskNodeDispatcher(
            task_id=record.task_id,
            store=service.store,
            log_service=service.log_service,
            node_runner=service.node_runner,
        )
        service.task_actor_service._dispatchers[record.task_id] = dispatcher

        async def fake_run_node(task_id: str, node_id: str) -> NodeFinalResult:
            if node_id == child.node_id:
                raise NodePausedError(task_id, node_id)
            child_result = await dispatcher.execute_node(task_id, child.node_id)
            assert child_result.status == "failed"
            return _success_result(node_id)

        service.node_runner.run_node = fake_run_node  # type: ignore[method-assign]
        parent_waiter = asyncio.create_task(dispatcher.execute_node(record.task_id, root.node_id))
        await _wait_until(lambda: child.node_id in dispatcher._entries and not dispatcher._entries[child.node_id].future.done())

        await service.fail_node(record.task_id, child.node_id, "operator rejected recovery")
        result = await asyncio.wait_for(parent_waiter, timeout=2.0)
        assert result.status == "success"
        failed_child = service.get_node(child.node_id)
        assert failed_child is not None and failed_child.status == "failed"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_support_cascade_actions_and_keep_paused_remark(tmp_path: Path) -> None:
    service = _make_embedded_service(tmp_path)
    service.global_scheduler._closed = True
    try:
        record = await service.create_task("control nodes", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")

        paused = await service.pause_node(record.task_id, root.node_id, cascade=True, reason="manual")
        assert paused is not None
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None
            assert node.pause_requested is True
            assert node.pause_reason == "manual"
        with pytest.raises(ValueError, match="remark_required_for_keep_paused"):
            await service.control_nodes(record.task_id, [root.node_id], "keep_paused")

        kept = await service.control_nodes(record.task_id, [root.node_id], "keep_paused", remark="等待人工确认")
        assert kept["items"][0]["result"] == "kept_paused"
        assert service.store.get_task_node_pause(root.node_id).remark == "等待人工确认"

        resumed = await service.control_nodes(record.task_id, [root.node_id], "resume")
        # 没有 dispatcher 的进程只能留下持久意图：结果必须是 queued，不是裸 resumed。
        assert resumed["items"][0]["result"] == "queued"
        assert service.store.get_task_node_pause(root.node_id) is None

        await service.control_nodes(record.task_id, [root.node_id], "pause")
        failed = await service.control_nodes(record.task_id, [root.node_id], "fail", remark="等待人工确认??")
        assert failed["items"][0]["result"] == "failed"
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and latest_root.status == "failed"
        assert service.store.get_task_node_pause(root.node_id) is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_keep_paused_in_web_mode_enqueues_no_fail_command(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("keep paused web", session_id="web:shared")
        root = service.get_node(record.root_node_id)
        assert root is not None
        await service.pause_node(record.task_id, root.node_id, reason="manual")

        before = service.store.list_unfinished_task_commands(task_id=record.task_id)
        kept = await service.control_nodes(record.task_id, [root.node_id], "keep_paused", remark="等待用户决策")
        after = service.store.list_unfinished_task_commands(task_id=record.task_id)
        assert kept["items"][0]["result"] == "kept_paused"
        assert len(after) == len(before)
        assert all(command["command_type"] != "fail_node" for command in after)
        latest = service.get_node(root.node_id)
        assert latest is not None and latest.status == "in_progress" and latest.pause_requested is True
        pause_row = service.store.get_task_node_pause(root.node_id)
        assert pause_row is not None and pause_row.remark == "等待用户决策"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_worker_fail_node_command_falls_back_to_remark_reason(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("worker fail fallback", session_id="web:shared")
        node = service.get_node(record.root_node_id)
        assert node is not None
        service.log_service.set_node_pause_state(
            record.task_id,
            node.node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="error",
            remark="provider unavailable",
        )
        # The web leader enqueues fail_node with remark but an empty reason; the
        # worker must fall back to the remark instead of stamping the generic
        # "failed by operator" default.
        await service._process_worker_command(
            {
                "command_id": "command:keep-paused-regression",
                "command_type": "fail_node",
                "task_id": record.task_id,
                "payload": {"node_ids": [node.node_id], "reason": "", "remark": "401 认证失败不可自动恢复"},
            }
        )
        latest = service.get_node(node.node_id)
        assert latest is not None and latest.status == "failed"
        assert latest.failure_reason == "401 认证失败不可自动恢复"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_fail_in_web_mode_enqueues_remark_as_reason(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("fail web payload", session_id="web:shared")
        root = service.get_node(record.root_node_id)
        assert root is not None
        await service.pause_node(record.task_id, root.node_id, reason="manual")
        await service.control_nodes(record.task_id, [root.node_id], "fail", remark="认证类错误不可自动恢复")
        commands = service.store.list_unfinished_task_commands(command_type="fail_node", task_id=record.task_id)
        assert len(commands) == 1
        row = service.store.get_task_command(commands[0]["command_id"])
        assert row is not None
        payload = row["payload"]
        assert payload.get("reason") == "认证类错误不可自动恢复"
        assert payload.get("remark") == "认证类错误不可自动恢复"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_node_error_scanner_enqueues_but_keeps_pause_until_injection(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("scanner", session_id="web:scanner")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="error",
            remark="provider unavailable",
        )
        service.log_service.append_task_error_log(
            record.task_id,
            record.root_node_id,
            error_text="provider unavailable",
            node_title="root",
        )

        events: list[tuple[str, list[dict]]] = []

        class _Heartbeat:
            def __init__(self) -> None:
                self.seen: set[str] = set()

            def enqueue_task_node_error_payload(self, session_id: str, items: list[dict]) -> bool:
                key = str(items[0]["dedupe_key"])
                if key in self.seen:
                    return False
                self.seen.add(key)
                events.append((session_id, items))
                return True

        scanner = NodeErrorScanner(main_task_service=service, heartbeat=_Heartbeat())
        assert await scanner.scan_once() == 1
        # 扫描器不再消费 pause 行；第二次扫描仍会尝试，由队列 dedupe 拒绝。
        assert await scanner.scan_once() == 0
        assert len(events) == 1
        session_id, items = events[0]
        assert session_id == "web:scanner"
        assert items[0]["dedupe_key"].startswith(f"node-error:{record.task_id}:{record.root_node_id}:")
        # 消费点是 heartbeat 的事件束注入，不是扫描器 enqueue；注入前 delivered 保持 False。
        assert service.store.get_task_node_pause(record.root_node_id).delivered is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_cancel_takes_priority_over_node_error_pause(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("cancel priority", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="manual",
        )
        service.log_service.request_cancel(record.task_id)

        async def fail_context(**kwargs):
            raise RuntimeError("provider unavailable")

        service.node_runner._context_preparer = fail_context
        result = await service.node_runner.run_node(record.task_id, record.root_node_id)
        node = service.get_node(record.root_node_id)
        assert result.status == "failed"
        assert node is not None and node.status == "failed"
        assert service.log_service.list_task_error_logs(record.task_id) == []
        assert service.store.get_task_node_pause(record.root_node_id) is None
    finally:
        await service.close()


def _load_manage_task_nodes_tool_module():
    tool_path = Path(__file__).resolve().parents[2] / "tools" / "manage_task_nodes_cn" / "main" / "tool.py"
    spec = importlib.util.spec_from_file_location("manage_task_nodes_tool_under_test", tool_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pause_node_state(service: MainRuntimeService, task_id: str, node, *, reason: str = "manual", remark: str = "") -> None:
    service.log_service.set_node_pause_state(
        task_id,
        node.node_id,
        pause_requested=True,
        is_paused=True,
        pause_reason=reason,
        remark=remark,
    )


@pytest.mark.asyncio
async def test_control_nodes_targets_mix_cascade_pause_and_fail_on_disjoint_subtrees(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("targets mixed", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child_a = _execution_child(service, task=task, parent=root, name="a")
        grandchild_a = _execution_child(service, task=task, parent=child_a, name="a1")
        child_b = _execution_child(service, task=task, parent=root, name="b")
        grandchild_b = _execution_child(service, task=task, parent=child_b, name="b1")
        for node in (child_b, grandchild_b):
            _pause_node_state(service, record.task_id, node)

        result = await service.control_nodes(
            record.task_id,
            [],
            "",
            targets=[
                {"node_id": child_a.node_id, "action": "pause", "cascade": True},
                {"node_id": child_b.node_id, "action": "fail", "cascade": True},
            ],
            remark="b branch invalidated",
        )
        assert result["ok"] is True
        for node_id in (child_a.node_id, grandchild_a.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is True
            assert node.pause_reason == "agent" and node.status == "in_progress"
        for node_id in (child_b.node_id, grandchild_b.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.status == "failed"
            assert node.failure_reason == "b branch invalidated"
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None
        assert latest_root.status == "in_progress" and not latest_root.pause_requested
        summaries = {item["node_id"]: item for item in result["targets"]}
        assert summaries[child_a.node_id]["applied"] == 2 and summaries[child_a.node_id]["skipped"] == 0
        assert summaries[child_b.node_id]["applied"] == 2 and summaries[child_b.node_id]["skipped"] == 0
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_targets_subtree_overlap_rejects_whole_batch(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("targets overlap", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")
        for node in (child, grandchild):
            _pause_node_state(service, record.task_id, node)
        before = service.store.list_unfinished_task_commands(task_id=record.task_id)

        result = await service.control_nodes(
            record.task_id,
            [],
            "",
            targets=[
                {"node_id": root.node_id, "action": "pause", "cascade": True},
                {"node_id": child.node_id, "action": "fail", "cascade": True},
            ],
            remark="overlap batch",
        )
        assert result["ok"] is False
        assert result["error"] == "subtree_overlap"
        assert result["items"] == []
        covered = {item["node_id"]: item["covered_by"] for item in result["conflicts"]}
        assert set(covered) == {child.node_id, grandchild.node_id}
        for owners in covered.values():
            assert sorted(owner["node_id"] for owner in owners) == sorted([root.node_id, child.node_id])
            assert sorted(owner["index"] for owner in owners) == [0, 1]
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and not latest_root.pause_requested and not latest_root.is_paused
        for node_id in (child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.status == "in_progress" and node.pause_requested is True
            row = service.store.get_task_node_pause(node_id)
            assert row is not None and row.pause_reason == "manual"
        after = service.store.list_unfinished_task_commands(task_id=record.task_id)
        assert len(after) == len(before)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_same_action_overlap_merges_into_covering_target(tmp_path: Path) -> None:
    service = _make_embedded_service(tmp_path)
    service.global_scheduler._closed = True
    try:
        record = await service.create_task("same action merge", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")

        result = await service.control_nodes(
            record.task_id,
            [],
            "",
            targets=[
                {"node_id": root.node_id, "action": "pause", "cascade": True},
                {"node_id": child.node_id, "action": "pause", "cascade": True},
            ],
        )
        assert result["ok"] is True
        assert result["merged"] == [{
            "index": 1,
            "node_id": child.node_id,
            "action": "pause",
            "into_index": 0,
            "into_node_id": root.node_id,
        }]
        assert [item["node_id"] for item in result["targets"]] == [root.node_id]
        assert result["targets"][0]["applied"] == 3
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is True and node.pause_reason == "agent"

        # 级联/非级联混合同样合并：非级联子条目被根的级联恢复条目吸收。
        resumed = await service.control_nodes(
            record.task_id,
            [],
            "",
            targets=[
                {"node_id": child.node_id, "action": "resume"},
                {"node_id": root.node_id, "action": "resume", "cascade": True},
            ],
        )
        assert resumed["ok"] is True
        assert resumed["merged"] == [{
            "index": 0,
            "node_id": child.node_id,
            "action": "resume",
            "into_index": 1,
            "into_node_id": root.node_id,
        }]
        assert [item["node_id"] for item in resumed["targets"]] == [root.node_id]
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and not node.pause_requested and not node.is_paused
            assert service.store.get_task_node_pause(node_id) is None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_cascade_fail_requires_fully_paused_subtree(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("cascade fail gate", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")
        _pause_node_state(service, record.task_id, root)

        blocked = await service.control_nodes(record.task_id, [root.node_id], "fail", remark="fail whole tree", cascade=True)
        assert blocked["ok"] is False
        assert blocked["error"] == "subtree_not_fully_paused"
        assert sorted(blocked["blocking_node_ids"]) == sorted([child.node_id, grandchild.node_id])
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and latest_root.status == "in_progress"

        paused = await service.control_nodes(record.task_id, [root.node_id], "pause", cascade=True)
        assert paused["ok"] is True
        root_item = next(item for item in paused["items"] if item["node_id"] == root.node_id)
        assert root_item["result"] == "conflict" and root_item["reason"] == "node_already_paused"
        for node_id in (child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is True and node.pause_reason == "agent"
        assert latest_root.pause_reason == "manual"

        failed = await service.control_nodes(record.task_id, [root.node_id], "fail", remark="fail whole tree", cascade=True)
        assert failed["ok"] is True
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.status == "failed"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_succeeding_paused_child_resolves_parent_waiter_with_success(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("succeed child", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        service.log_service.set_node_pause_state(
            record.task_id,
            child.node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="error",
            remark="work finished before the pause landed",
        )

        dispatcher = TaskNodeDispatcher(
            task_id=record.task_id,
            store=service.store,
            log_service=service.log_service,
            node_runner=service.node_runner,
        )
        service.task_actor_service._dispatchers[record.task_id] = dispatcher

        async def fake_run_node(task_id: str, node_id: str) -> NodeFinalResult:
            if node_id == child.node_id:
                raise NodePausedError(task_id, node_id)
            child_result = await dispatcher.execute_node(task_id, child.node_id)
            assert child_result.status == "success"
            return _success_result(node_id)

        service.node_runner.run_node = fake_run_node  # type: ignore[method-assign]
        parent_waiter = asyncio.create_task(dispatcher.execute_node(record.task_id, root.node_id))
        await _wait_until(lambda: child.node_id in dispatcher._entries and not dispatcher._entries[child.node_id].future.done())

        await service.control_nodes(record.task_id, [child.node_id], "success", remark="工作已完成")
        result = await asyncio.wait_for(parent_waiter, timeout=2.0)
        assert result.status == "success"
        succeeded_child = service.get_node(child.node_id)
        assert succeeded_child is not None and succeeded_child.status == "success"
        assert succeeded_child.final_output == "工作已完成"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_success_requires_paused_and_closes_task_as_success(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("success closure", session_id="web:shared")
        root = service.get_node(record.root_node_id)
        assert root is not None

        refused = await service.control_nodes(record.task_id, [root.node_id], "success", remark="提前收尾")
        assert refused["items"][0]["result"] == "conflict"
        assert refused["items"][0]["reason"] == "node_not_paused"
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and latest_root.status == "in_progress"

        _pause_node_state(service, record.task_id, root)

        applied = await service.control_nodes(record.task_id, [root.node_id], "success", remark="工作已完成")
        assert applied["items"][0]["result"] == "success"
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None
        assert latest_root.status == "success"
        assert latest_root.pause_requested is False and latest_root.is_paused is False
        assert latest_root.final_output == "工作已完成"
        assert latest_root.metadata["manual_success"]["remark"] == "工作已完成"
        assert service.store.get_task_node_pause(root.node_id) is None

        task = service.get_task(record.task_id)
        assert task is not None and task.status == "success"
        assert task.is_paused is False and task.pause_requested is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_task_level_success_closes_whole_tree(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("whole task success", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")
        await service.control_nodes(record.task_id, [root.node_id], "pause", cascade=True)

        applied = await service.control_nodes(record.task_id, [], "success", remark="整体完成")
        assert applied["ok"] is True
        assert applied.get("scope") == "task"
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.status == "success"
        latest_task = service.get_task(record.task_id)
        assert latest_task is not None and latest_task.status == "success"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_cascade_success_requires_fully_paused_subtree(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("cascade success gate", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")
        _pause_node_state(service, record.task_id, root)

        blocked = await service.control_nodes(record.task_id, [root.node_id], "success", remark="完成", cascade=True)
        assert blocked["ok"] is False
        assert blocked["error"] == "subtree_not_fully_paused"
        assert sorted(blocked["blocking_node_ids"]) == sorted([child.node_id, grandchild.node_id])
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and latest_root.status == "in_progress"

        await service.control_nodes(record.task_id, [root.node_id], "pause", cascade=True)
        applied = await service.control_nodes(record.task_id, [root.node_id], "success", remark="完成", cascade=True)
        assert applied["ok"] is True
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.status == "success"
        latest_task = service.get_task(record.task_id)
        assert latest_task is not None and latest_task.status == "success"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_success_on_verifier_records_manual_pass(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task(
            "manual pass",
            session_id="web:shared",
            metadata={"final_acceptance": {"required": True, "prompt": "核验交付"}},
        )
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        acceptance_id = str(task.metadata["final_acceptance"]["node_id"])
        acceptance = service.get_node(acceptance_id)
        assert acceptance is not None and acceptance.node_kind == "acceptance"
        _pause_node_state(service, record.task_id, root)
        _pause_node_state(service, record.task_id, acceptance)

        applied = await service.control_nodes(record.task_id, [acceptance.node_id], "success", remark="用户确认交付")
        assert applied["items"][0]["result"] == "success"
        latest_acceptance = service.get_node(acceptance.node_id)
        assert latest_acceptance is not None and latest_acceptance.status == "success"
        trace = latest_acceptance.metadata["manual_success"]
        assert trace["inspected_node_id"] == root.node_id
        assert trace["remark"] == "用户确认交付"

        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and latest_root.status == "success"
        assert latest_root.metadata["acceptance_handshake"]["state"] == "accepted"

        latest_task = service.get_task(record.task_id)
        assert latest_task is not None and latest_task.status == "success"
        assert latest_task.metadata["final_acceptance"]["status"] == "passed"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_success_on_verifier_rejects_failed_delivery(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task(
            "manual pass failed delivery",
            session_id="web:shared",
            metadata={"final_acceptance": {"required": True, "prompt": "核验交付"}},
        )
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        acceptance_id = str(task.metadata["final_acceptance"]["node_id"])
        acceptance = service.get_node(acceptance_id)
        assert acceptance is not None
        _pause_node_state(service, record.task_id, acceptance)
        service.node_runner._mark_failed(record.task_id, root.node_id, reason="delivery failed")

        refused = await service.control_nodes(record.task_id, [acceptance.node_id], "success", remark="强行通过")
        assert refused["items"][0]["result"] == "conflict"
        assert refused["items"][0]["reason"] == "inspected_node_failed"
        assert refused["items"][0]["inspected_node_id"] == root.node_id
        latest_acceptance = service.get_node(acceptance.node_id)
        assert latest_acceptance is not None and latest_acceptance.status == "in_progress"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_success_on_verifier_rejects_unclosed_delivery(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task(
            "manual pass unclosed delivery",
            session_id="web:shared",
            metadata={"final_acceptance": {"required": True, "prompt": "核验交付"}},
        )
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        acceptance_id = str(task.metadata["final_acceptance"]["node_id"])
        acceptance = service.get_node(acceptance_id)
        assert acceptance is not None
        _pause_node_state(service, record.task_id, acceptance)

        refused = await service.control_nodes(record.task_id, [acceptance.node_id], "success", remark="提前通过")
        assert refused["items"][0]["result"] == "conflict"
        assert refused["items"][0]["reason"] == "inspected_node_not_closed"
        assert refused["items"][0]["inspected_node_id"] == root.node_id
        latest_acceptance = service.get_node(acceptance.node_id)
        assert latest_acceptance is not None and latest_acceptance.status == "in_progress"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_success_in_web_mode_enqueues_success_command(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("success web payload", session_id="web:shared")
        root = service.get_node(record.root_node_id)
        assert root is not None
        await service.pause_node(record.task_id, root.node_id, reason="manual")
        await service.control_nodes(record.task_id, [root.node_id], "success", remark="已完成")

        commands = service.store.list_unfinished_task_commands(command_type="success_node", task_id=record.task_id)
        assert len(commands) == 1
        row = service.store.get_task_command(commands[0]["command_id"])
        assert row is not None
        payload = row["payload"]
        assert payload.get("reason") == "已完成"
        assert payload.get("remark") == "已完成"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_worker_success_node_command_falls_back_to_remark(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("worker success fallback", session_id="web:shared")
        node = service.get_node(record.root_node_id)
        assert node is not None
        service.log_service.set_node_pause_state(
            record.task_id,
            node.node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="error",
            remark="work finished before pausing",
        )
        await service._process_worker_command(
            {
                "command_id": "command:success-regression",
                "command_type": "success_node",
                "task_id": record.task_id,
                "payload": {"node_ids": [node.node_id], "reason": "", "remark": "工作已完成"},
            }
        )
        latest = service.get_node(node.node_id)
        assert latest is not None and latest.status == "success"
        assert latest.final_output == "工作已完成"
        assert latest.metadata["manual_success"]["remark"] == "工作已完成"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_cascade_pause_skips_error_paused_descendants(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("cascade pause skip", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")
        _pause_node_state(service, record.task_id, child, reason="error", remark="provider unavailable")

        result = await service.control_nodes(record.task_id, [root.node_id], "pause", remark="cascade pause", cascade=True)
        assert result["ok"] is True
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and latest_root.pause_requested is True and latest_root.pause_reason == "agent"
        latest_child = service.get_node(child.node_id)
        assert latest_child is not None and latest_child.pause_reason == "error"
        child_row = service.store.get_task_node_pause(child.node_id)
        assert child_row is not None and child_row.remark == "provider unavailable"
        latest_grandchild = service.get_node(grandchild.node_id)
        assert latest_grandchild is not None and latest_grandchild.pause_requested is True
        assert latest_grandchild.pause_reason == "agent"
        child_item = next(item for item in result["items"] if item["node_id"] == child.node_id)
        assert child_item["result"] == "conflict" and child_item["reason"] == "node_already_paused"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_cascade_resume_clears_subtree_and_skips_conflicts(tmp_path: Path) -> None:
    service = _make_embedded_service(tmp_path)
    service.global_scheduler._closed = True
    try:
        record = await service.create_task("cascade resume", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")
        finished = _execution_child(service, task=task, parent=child, name="finished")
        service.store.update_node(finished.node_id, lambda node: node.model_copy(update={"status": "success"}))
        _pause_node_state(service, record.task_id, root)
        _pause_node_state(service, record.task_id, child, reason="error", remark="provider unavailable")

        result = await service.control_nodes(record.task_id, [root.node_id], "resume", cascade=True)
        assert result["ok"] is True
        for node_id in (root.node_id, child.node_id):
            node = service.get_node(node_id)
            assert node is not None and not node.pause_requested and not node.is_paused
            assert service.store.get_task_node_pause(node_id) is None
        latest_grandchild = service.get_node(grandchild.node_id)
        assert latest_grandchild is not None and not latest_grandchild.pause_requested
        skipped = {(item["node_id"], item.get("reason")) for item in result["items"] if item["result"] == "conflict"}
        assert (grandchild.node_id, "node_not_paused") in skipped
        assert (finished.node_id, "node_terminal") in skipped
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_root_cascade_targets_whole_tree(tmp_path: Path) -> None:
    """节点动作只做节点：根 + cascade 只写节点暂停位，任务旗标保持不变。"""
    service = _make_embedded_service(tmp_path)
    service.global_scheduler._closed = True
    try:
        record = await service.create_task("root cascade", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")

        # legacy 形态重复 node_id 去重后不得误判为子树重叠。
        result = await service.control_nodes(record.task_id, [root.node_id, root.node_id], "pause", cascade=True)
        assert result["ok"] is True
        assert len(result["targets"]) == 1 and result["targets"][0]["applied"] == 3
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is True and node.pause_reason == "agent"
        # 节点暂停不移动任务：任务大厅仍显示进行中，只有节点树显示暂停。
        task = service.get_task(record.task_id)
        assert task is not None and task.pause_requested is False and task.is_paused is False

        resumed = await service.control_nodes(record.task_id, [root.node_id], "resume", cascade=True)
        assert resumed["ok"] is True
        task = service.get_task(record.task_id)
        assert task is not None and task.pause_requested is False and task.is_paused is False
        for node_id in (root.node_id, child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is False and node.is_paused is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_task_level_pause_does_not_touch_root_node(tmp_path: Path) -> None:
    """任务级暂停只写任务旗标；节点（含根）不被伪造暂停，刷新也不回填。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("round trip", session_id="web:shared")
        root_id = record.root_node_id

        await service.pause_task(record.task_id)
        task = service.get_task(record.task_id)
        root = service.get_node(root_id)
        assert task is not None and task.is_paused is True and task.pause_requested is True
        assert root is not None and root.pause_requested is False and root.is_paused is False

        await service.resume_task(record.task_id)
        task = service.get_task(record.task_id)
        root = service.get_node(root_id)
        assert task is not None and task.is_paused is False and task.pause_requested is False
        assert root is not None and root.pause_requested is False and root.is_paused is False

        # 回归护栏：刷新任务视图不得把暂停态回填回来（否则全局恢复表现为无效）。
        service.log_service.refresh_task_view(record.task_id, mark_unread=False)
        task = service.get_task(record.task_id)
        assert task is not None and task.is_paused is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_error_pause_on_root_keeps_task_running_then_node_resume_clears_root(tmp_path: Path) -> None:
    """根节点 error-pause 只停根：任务旗标保持原值；节点 resume 只清根。"""
    service = _make_embedded_service(tmp_path)
    service.global_scheduler._closed = True
    try:
        record = await service.create_task("root error pause", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")

        service.log_service.set_node_pause_state(
            record.task_id,
            root.node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="error",
            remark="provider unavailable",
        )
        task = service.get_task(record.task_id)
        assert task is not None and task.is_paused is False and task.pause_requested is False
        assert service.get_node(root.node_id).pause_requested is True

        await service.control_nodes(record.task_id, [root.node_id], "resume")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and task.is_paused is False and task.pause_requested is False
        assert root is not None and root.is_paused is False and root.pause_reason == ""
        assert service.store.get_task_node_pause(root.node_id) is None
        child_after = service.get_node(child.node_id)
        assert child_after is not None and child_after.pause_requested is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_root_pause_keeps_task_in_duplicate_precheck_pool(tmp_path: Path) -> None:
    """根暂停任务仍算运行中（拦重复创建）；任务级暂停才让它退出预检池。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("precheck", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            is_paused=True,
            pause_reason="error",
        )
        pool = service._async_task_precheck_pool("web:shared")
        assert any(item["task_id"] == record.task_id for item in pool)

        await service.pause_task(record.task_id)
        pool = service._async_task_precheck_pool("web:shared")
        assert not any(item["task_id"] == record.task_id for item in pool)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_subtree_pause_leaves_task_status_running(tmp_path: Path) -> None:
    """只暂停子树、根仍在跑时任务级不置暂停（根节点驱动口径，不是「任意节点暂停」）。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("subtree only", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")

        result = await service.control_nodes(record.task_id, [child.node_id], "pause", cascade=True)
        assert result["ok"] is True
        task = service.get_task(record.task_id)
        assert task is not None and task.is_paused is False and task.pause_requested is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_scoped_web_mode_enqueues_explicit_ids_per_entry(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("scoped web enqueue", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child_a = _execution_child(service, task=task, parent=root, name="a")
        grandchild_a = _execution_child(service, task=task, parent=child_a, name="a1")
        child_b = _execution_child(service, task=task, parent=root, name="b")
        child_c = _execution_child(service, task=task, parent=root, name="c")
        for node in (child_b, child_c):
            _pause_node_state(service, record.task_id, node)
        before = service.store.list_unfinished_task_commands(task_id=record.task_id)

        result = await service.control_nodes(
            record.task_id,
            [],
            "",
            targets=[
                {"node_id": child_a.node_id, "action": "pause", "cascade": True},
                {"node_id": child_b.node_id, "action": "fail"},
                {"node_id": child_c.node_id, "action": "keep_paused"},
            ],
            remark="waiting for user decision",
        )
        assert result["ok"] is True
        after = service.store.list_unfinished_task_commands(task_id=record.task_id)
        before_ids = {item["command_id"] for item in before}
        new_commands = [command for command in after if command["command_id"] not in before_ids]
        assert [command["command_type"] for command in new_commands] == ["pause_node", "fail_node"]
        payloads = {}
        for command in new_commands:
            row = service.store.get_task_command(command["command_id"])
            assert row is not None
            payloads[command["command_type"]] = row["payload"]
        pause_payload = payloads["pause_node"]
        assert sorted(pause_payload["node_ids"]) == sorted([child_a.node_id, grandchild_a.node_id])
        assert pause_payload["cascade"] is False and pause_payload["reason"] == "agent"
        fail_payload = payloads["fail_node"]
        assert fail_payload["node_ids"] == [child_b.node_id]
        assert fail_payload["cascade"] is False
        assert fail_payload["reason"] == "waiting for user decision"
        assert fail_payload["remark"] == "waiting for user decision"
        for payload in payloads.values():
            assert child_c.node_id not in list(payload.get("node_ids") or [])
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_worker_replay_of_scoped_commands_is_idempotent(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("scoped replay", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child_a = _execution_child(service, task=task, parent=root, name="a")
        child_b = _execution_child(service, task=task, parent=root, name="b")
        _pause_node_state(service, record.task_id, child_b)

        result = await service.control_nodes(
            record.task_id,
            [],
            "",
            targets=[
                {"node_id": child_a.node_id, "action": "pause", "cascade": True},
                {"node_id": child_b.node_id, "action": "fail"},
            ],
            remark="replay test",
        )
        assert result["ok"] is True
        commands = service.store.list_unfinished_task_commands(task_id=record.task_id)
        assert commands
        for command in commands:
            row = service.store.get_task_command(command["command_id"])
            assert row is not None
            await service._process_worker_command(
                {
                    "command_id": command["command_id"],
                    "command_type": row["command_type"],
                    "task_id": record.task_id,
                    "payload": row["payload"],
                }
            )
        latest_a = service.get_node(child_a.node_id)
        assert latest_a is not None and latest_a.pause_requested is True and latest_a.pause_reason == "agent"
        latest_b = service.get_node(child_b.node_id)
        assert latest_b is not None and latest_b.status == "failed"
        assert service.store.list_unfinished_task_commands(task_id=record.task_id) == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_manage_task_nodes_tool_param_shapes_and_targets_passthrough(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("tool shapes", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        module = _load_manage_task_nodes_tool_module()
        tool = module._ManageTaskNodesHandler(service)

        both = json.loads(await tool.execute(
            task_id=record.task_id,
            node_ids=[record.root_node_id],
            action="pause",
            targets=[{"node_id": record.root_node_id, "action": "pause"}],
        ))
        assert both["ok"] is False and both["error"] == "invalid_param"
        neither = json.loads(await tool.execute(task_id=record.task_id))
        assert neither["ok"] is False and neither["error"] == "invalid_param"
        missing_action = json.loads(await tool.execute(task_id=record.task_id, targets=[{"node_id": record.root_node_id}]))
        assert missing_action["ok"] is False and missing_action["error"] == "invalid_param"

        # 条目未声明 cascade 时继承顶层 cascade（显式参数不得被静默忽略）。
        paused = json.loads(await tool.execute(
            task_id=record.task_id,
            targets=[{"node_id": record.root_node_id, "action": "pause"}],
            cascade=True,
        ))
        assert paused["ok"] is True
        for node_id in (root.node_id, child.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is True

        # 显式空 targets 不静默升级为全局。
        empty_targets = json.loads(await tool.execute(task_id=record.task_id, targets=[], action="pause"))
        assert empty_targets["ok"] is False and empty_targets["error"] == "invalid_param"

        # 任务级形态：只给 action ⇒ 任务动作（pause/resume 走任务级实现），
        # 不伪造根节点暂停。
        await _apply_resume_as_worker(service, record.task_id, [record.root_node_id, child.node_id])
        global_pause = json.loads(await tool.execute(task_id=record.task_id, action="pause"))
        assert global_pause["ok"] is True and global_pause["scope"] == "task"
        assert "node_id" not in global_pause
        assert global_pause["result"] == "paused"
        for node_id in (root.node_id, child.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is False and node.is_paused is False
        task_after = service.get_task(record.task_id)
        assert task_after is not None and task_after.is_paused is True
        # 任务大厅载荷（`GET /api/tasks` 的数据源）必须同步可见——「节点已暂停但大厅
        # 仍显示处理中」正是这一层没同步导致的。
        hall = next(item for item in service.query_service.get_tasks(None, 'all') if item.task_id == record.task_id)
        assert hall.is_paused is True and hall.status == "in_progress"
        again = json.loads(await tool.execute(task_id=record.task_id, action="pause"))
        assert again["ok"] is True and again["result"] == "already_paused"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_control_nodes_task_id_only_drives_task_level_pause(tmp_path: Path) -> None:
    """只传 task_id + action ⇒ 任务动作：只写任务旗标，不写节点暂停位。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("task scope", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")

        paused = await service.control_nodes(record.task_id, [], "pause")
        assert paused["ok"] is True and paused["scope"] == "task" and paused["result"] == "paused"
        for node_id in (root.node_id, child.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is False and node.is_paused is False
        task = service.get_task(record.task_id)
        assert task is not None and task.is_paused is True and task.pause_requested is True
        # 任务级暂停下发 pause_task 命令（与 pause_task 同一实现），不是节点级 pause_node。
        armed = {
            str(item["command_type"])
            for item in service.store.list_unfinished_task_commands(task_id=record.task_id)
        }
        assert "pause_task" in armed
        assert "pause_node" not in armed

        again = await service.control_nodes(record.task_id, [], "pause")
        assert again["ok"] is True and again["result"] == "already_paused"

        resumed = await service.control_nodes(record.task_id, [], "resume")
        assert resumed["ok"] is True and resumed["result"] == "resumed"
        task = service.get_task(record.task_id)
        assert task is not None and task.is_paused is False
        # 恢复必须同样反映到大厅载荷，否则表现为「全局恢复无效」。
        hall = next(item for item in service.query_service.get_tasks(None, 'all') if item.task_id == record.task_id)
        assert hall.is_paused is False

        # 非法动作走同一条校验路径，不得被静默忽略。
        invalid = await service.control_nodes(record.task_id, [], "stop")
        assert invalid["ok"] is False and invalid["error"] == "invalid_node_action"

        no_remark = await service.control_nodes(record.task_id, [], "keep_paused")
        assert no_remark["ok"] is False and no_remark["error"] == "remark_required_for_keep_paused"

        # 任务级 fail 沿用根 + cascade 的两步配方：先逐节点暂停，再 fail 终结整任务。
        await service.control_nodes(record.task_id, [root.node_id], "pause", cascade=True)
        failed = await service.control_nodes(record.task_id, [], "fail", remark="global stop")
        assert failed["ok"] is True
        for node_id in (root.node_id, child.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.status == "failed"
        task = service.get_task(record.task_id)
        assert task is not None and task.status == "failed" and task.is_paused is False
    finally:
        await service.close()


def _make_embedded_service(tmp_path: Path) -> MainRuntimeService:
    """派发面（dispatcher）只在跑任务的进程里可见，web 模式看不到，故直落判定要 embedded。"""
    return MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="embedded",
    )


class _FakeDispatcher:
    def __init__(self, entries: dict[str, object]) -> None:
        self._entries = entries


@pytest.mark.asyncio
async def test_requested_pause_lands_past_a_finished_dispatch_entry(tmp_path: Path) -> None:
    """已结束的 entry 会留在 _entries 里；它不能把暂停请求永远挡在 is_paused 之外。"""
    service = _make_embedded_service(tmp_path)
    try:
        record = await service.create_task("stranded entry pause", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            pause_reason="manual",
        )
        done_task = SimpleNamespace(done=lambda: True)
        service.task_actor_service._dispatchers[record.task_id] = _FakeDispatcher(
            {record.root_node_id: SimpleNamespace(task=done_task)}
        )

        landed = service._land_pause_for_stranded_nodes(record.task_id)

        assert landed == [record.root_node_id]
        node = service.get_node(record.root_node_id)
        assert node is not None and node.is_paused is True and node.pause_requested is True
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_requested_pause_does_not_land_while_the_entry_is_alive(tmp_path: Path) -> None:
    service = _make_embedded_service(tmp_path)
    try:
        record = await service.create_task("live entry pause", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            pause_reason="manual",
        )
        live_task = SimpleNamespace(done=lambda: False)
        service.task_actor_service._dispatchers[record.task_id] = _FakeDispatcher(
            {record.root_node_id: SimpleNamespace(task=live_task)}
        )

        landed = service._land_pause_for_stranded_nodes(record.task_id)

        assert landed == []
        node = service.get_node(record.root_node_id)
        assert node is not None and node.is_paused is False and node.pause_requested is True
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_requested_pause_lands_directly_when_node_has_no_dispatch_entry(tmp_path: Path) -> None:
    """实盘形态：节点脱离派发面后，操作员点的暂停挂了 50 分钟没落地。"""
    service = _make_embedded_service(tmp_path)
    try:
        record = await service.create_task("stranded pause", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            pause_reason="manual",
        )
        node = service.get_node(record.root_node_id)
        assert node is not None and node.pause_requested is True and node.is_paused is False

        landed = service._land_pause_for_stranded_nodes(record.task_id)

        assert landed == [record.root_node_id]
        node = service.get_node(record.root_node_id)
        assert node is not None
        assert node.is_paused is True
        assert node.pause_requested is True
        assert node.pause_reason == "manual"
        assert service.store.get_task_node_pause(record.root_node_id) is not None
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_requested_pause_never_falsely_lands_while_node_is_dispatched(tmp_path: Path) -> None:
    service = _make_embedded_service(tmp_path)
    try:
        record = await service.create_task("running pause", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            pause_reason="manual",
        )
        service.task_actor_service._dispatchers[record.task_id] = _FakeDispatcher(
            {record.root_node_id: object()}
        )

        assert service._land_pause_for_stranded_nodes(record.task_id) == []
        node = service.get_node(record.root_node_id)
        assert node is not None and node.is_paused is False, "仍在派发面上的节点不得被谎标成已暂停"
    finally:
        service.task_actor_service._dispatchers.pop(record.task_id, None)
        await service.close()


@pytest.mark.asyncio
async def test_pause_sweep_skips_terminal_and_unrequested_nodes(tmp_path: Path) -> None:
    service = _make_embedded_service(tmp_path)
    try:
        record = await service.create_task("sweep scope", session_id="web:shared")
        # 没人要求暂停的节点，以及已终态的节点，都不该被这条道改动。
        service.log_service.update_node_status(record.task_id, record.root_node_id, status="failed")
        assert service._land_pause_for_stranded_nodes(record.task_id) == []
        node = service.get_node(record.root_node_id)
        assert node is not None and node.is_paused is False and node.status == "failed"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_web_mode_pause_writer_does_not_land_pause_it_cannot_observe(tmp_path: Path) -> None:
    """web 进程看不见 worker 的派发面，直落会把正在跑的节点谎标成已暂停。"""
    service = _make_service(tmp_path)  # execution_mode == "web"
    try:
        record = await service.create_task("web mode", session_id="web:shared")
        service.log_service.set_node_pause_state(
            record.task_id,
            record.root_node_id,
            pause_requested=True,
            pause_reason="manual",
        )
        assert service._land_pause_for_stranded_nodes(record.task_id) == []
        node = service.get_node(record.root_node_id)
        assert node is not None and node.is_paused is False
    finally:
        await service.close()

@pytest.mark.asyncio
async def test_resume_refuses_child_whose_spawn_entry_was_already_delivered(tmp_path: Path) -> None:
    """结果已交付父节点的子节点不该被复活：它的工作不会被采纳，只会被下一轮清扫。

    2026-09-24 task:3151d7fe1d99 里 `resume_node` 回的是 `resumed`，节点真跑了 3 分
    23 秒，然后父节点重派新轮把它连同绑定验收节点一起打成 superseded。
    """
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("settled spawn child", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None
        assert root is not None
        child = _execution_child(service, task=task, parent=root, name="settled")
        completed = {"value": True}

        def _write_round(metadata: dict) -> dict:
            operations = dict(metadata.get("spawn_operations") or {})
            operations["round-settled"] = {
                "specs": [],
                "entries": [
                    {
                        "index": 0,
                        "goal": child.goal,
                        "requires_acceptance": False,
                        "acceptance_prompt": "",
                        "status": "error",
                        "started_at": child.created_at,
                        "finished_at": child.created_at,
                        "child_node_id": child.node_id,
                        "acceptance_node_id": "",
                        "check_status": "failed",
                        "result": {},
                    }
                ],
                "completed": completed["value"],
            }
            metadata["spawn_operations"] = operations
            return metadata

        def _stamp_owner(metadata: dict) -> dict:
            return {
                **metadata,
                "spawn_owner_parent_node_id": root.node_id,
                "spawn_owner_round_id": "round-settled",
                "spawn_owner_entry_index": 0,
                "spawn_owner_kind": "child",
            }

        service.log_service.update_node_metadata(root.node_id, _write_round)
        service.log_service.update_node_metadata(child.node_id, _stamp_owner)
        await service.pause_node(record.task_id, child.node_id, reason="error", remark="provider 故障")

        refused = await service.control_nodes(record.task_id, [child.node_id], "resume", remark="让它继续")
        item = refused["items"][0]
        assert item["result"] == "conflict"
        assert item["reason"] == "entry_settled"
        assert "round-settled" in str(item.get("detail") or "")
        assert str(item.get("hint") or "").strip()
        # 否决过的节点不得入队：worker 按 force=True 应用，会绕过同一判据
        assert service.store.list_unfinished_task_commands(command_type="resume_node", task_id=record.task_id) == []
        latest_child = service.get_node(child.node_id)
        assert latest_child is not None and latest_child.is_paused is True

        # 正向对照：轮次结果尚未交付父节点时，复活照旧允许（无 dispatcher ⇒ queued）
        completed["value"] = False
        service.log_service.update_node_metadata(root.node_id, _write_round)
        allowed = await _apply_resume_as_worker(service, record.task_id, [child.node_id])
        assert allowed["items"][0]["result"] == "queued"
        latest_allowed = service.get_node(child.node_id)
        assert latest_allowed is not None and latest_allowed.is_paused is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_mark_finished_refuses_partial_result_terminal(tmp_path: Path) -> None:
    """`_mark_finished` 是不变量收口：停靠/等子/等验收这类 partial 结果一律不落终态。

    事故 task:93f215c1db72 的写入点就是这里——暂停分支把 enter_wait 的停靠结果交给了它，
    节点落 success ⇒ 任务 success。P0 修掉那条调用路径后，这道守卫是给未来新调用方的
    兜底：拒绝写入 + ERROR 诊断，而不是静默成功。
    """
    service = _make_service(tmp_path)
    records: list[str] = []
    sink_id = logger.add(lambda message: records.append(str(message)), level="ERROR")
    try:
        record = await service.create_task("partial terminal refusal", session_id="web:shared")
        root = service.get_node(record.root_node_id)
        assert root is not None

        partial = NodeFinalResult(
            status="success",
            delivery_status="partial",
            summary="本回合已按 enter_wait 停靠，等待消息唤醒。",
            answer="",
            evidence=[],
            remaining_work=[],
            blocking_reason="",
        )
        returned = service.node_runner._mark_finished(record.task_id, record.root_node_id, partial)
        assert returned.status == "success"

        latest_root = service.get_node(record.root_node_id)
        assert latest_root is not None
        assert latest_root.status == "in_progress"
        assert "本回合已按 enter_wait 停靠" not in str(latest_root.final_output or "")

        latest_task = service.get_task(record.task_id)
        assert latest_task is not None
        assert latest_task.status == "in_progress"
        assert [event for event in service.store.list_task_events(task_id=record.task_id, limit=200) if event.get("event_type") == "task.terminal"] == []

        assert any("partial_result_terminal_refused" in line for line in records), records
    finally:
        logger.remove(sink_id)
        await service.close()



@pytest.mark.asyncio
async def test_pause_defaults_to_cascade_and_reports_covered_subtree(tmp_path: Path) -> None:
    """暂停默认停整棵子树：不给 cascade 也要把后代一起挂上暂停位。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("pause default cascade", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")

        result = await service.control_nodes(record.task_id, [child.node_id], "pause")

        assert result["ok"] is True
        for node_id in (child.node_id, grandchild.node_id):
            node = service.get_node(node_id)
            assert node is not None, node_id
            assert node.pause_requested is True and node.pause_reason == "agent", node_id
        # 祖先不动：暂停只作用于以目标为根的那棵子树。
        latest_root = service.get_node(root.node_id)
        assert latest_root is not None and latest_root.pause_requested is False
        summary = result["targets"][0]
        assert summary["action"] == "pause"
        assert summary["cascade"] is True
        assert summary["cascade_defaulted"] is True
        assert summary["paused_subtree_count"] == 2
        assert set(summary["paused_subtree_node_ids"]) == {child.node_id, grandchild.node_id}
        assert {
            item["node_id"] for item in result["items"] if item["result"] == "paused"
        } == {child.node_id, grandchild.node_id}
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_explicit_single_node_pause_reports_still_running_descendants(tmp_path: Path) -> None:
    """显式 cascade=False 只停一颗节点，回执必须点出还在跑的存活后代。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("pause single node", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")

        result = await service.control_nodes(record.task_id, [child.node_id], "pause", cascade=False)

        assert result["ok"] is True
        paused_child = service.get_node(child.node_id)
        assert paused_child is not None and paused_child.pause_requested is True
        still_running = service.get_node(grandchild.node_id)
        assert still_running is not None
        assert still_running.pause_requested is False and still_running.is_paused is False
        item = next(item for item in result["items"] if item["node_id"] == child.node_id)
        assert item["result"] == "paused"
        assert item["descendants_still_running"] == 1
        assert item["descendants_still_running_node_ids"] == [grandchild.node_id]
        assert "cascade=true" in item["hint"]
        assert result["descendants_still_running"] == {child.node_id: [grandchild.node_id]}
        # 非级联走的是逐节点路径，不产出级联摘要。
        assert "targets" not in result
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_manage_task_nodes_pause_omitting_cascade_asks_for_the_subtree(tmp_path: Path) -> None:
    """工具层不能把"没表态"提前 bool 成 false：pause 没写 cascade 就是级联。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("tool pause cascade", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child_a = _execution_child(service, task=task, parent=root, name="a")
        grandchild_a = _execution_child(service, task=task, parent=child_a, name="a1")
        child_b = _execution_child(service, task=task, parent=root, name="b")
        grandchild_b = _execution_child(service, task=task, parent=child_b, name="b1")
        child_c = _execution_child(service, task=task, parent=root, name="c")
        grandchild_c = _execution_child(service, task=task, parent=child_c, name="c1")
        module = _load_manage_task_nodes_tool_module()
        tool = module._ManageTaskNodesHandler(service)

        # 单动作批量形态：省略 cascade。
        plain = json.loads(await tool.execute(
            task_id=record.task_id,
            node_ids=[child_a.node_id],
            action="pause",
        ))
        assert plain["ok"] is True
        assert plain["targets"][0]["cascade"] is True
        assert plain["targets"][0]["cascade_defaulted"] is True
        for node_id in (child_a.node_id, grandchild_a.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is True, node_id

        # targets 形态：条目与顶层都没写，同样按 pause 的默认值级联。
        via_targets = json.loads(await tool.execute(
            task_id=record.task_id,
            targets=[{"node_id": child_b.node_id, "action": "pause"}],
        ))
        assert via_targets["ok"] is True
        assert via_targets["targets"][0]["cascade"] is True
        for node_id in (child_b.node_id, grandchild_b.node_id):
            node = service.get_node(node_id)
            assert node is not None and node.pause_requested is True, node_id

        # 显式 false 才是"只停这一颗"，并且回执点出还在跑的孙辈。
        single = json.loads(await tool.execute(
            task_id=record.task_id,
            node_ids=[child_c.node_id],
            action="pause",
            cascade=False,
        ))
        assert single["ok"] is True
        assert "targets" not in single
        item = next(item for item in single["items"] if item["node_id"] == child_c.node_id)
        assert item["descendants_still_running"] == 1
        assert item["descendants_still_running_node_ids"] == [grandchild_c.node_id]
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_tree_snapshot_serves_cascaded_pause_to_the_browser(tmp_path: Path) -> None:
    """树快照是浏览器徽章的唯一数据源：级联暂停要能在快照里逐节点读到。"""
    service = _make_service(tmp_path)
    try:
        record = await service.create_task("snapshot pause", session_id="web:shared")
        task = service.get_task(record.task_id)
        root = service.get_node(record.root_node_id)
        assert task is not None and root is not None
        child = _execution_child(service, task=task, parent=root, name="child")
        grandchild = _execution_child(service, task=task, parent=child, name="grandchild")

        # 不给 cascade：默认停整棵子树。web leader 只落 pause_requested，落地等 worker
        # 的安全边界——这正是树要渲染「暂停中（待生效）」而不是「运行中」的那段窗口。
        await service.pause_node(record.task_id, child.node_id, reason="manual")
        snapshot = service.get_task_tree_snapshot_payload(record.task_id)
        assert snapshot is not None
        nodes = snapshot["nodes_by_id"]
        for node_id in (child.node_id, grandchild.node_id):
            assert nodes[node_id]["pause_requested"] is True, node_id
            assert nodes[node_id]["pause_reason"] == "manual", node_id
        assert nodes[root.node_id]["pause_requested"] is False
        assert nodes[root.node_id]["is_paused"] is False

        # 恢复后快照两个旗标都回 false：前端据此把徽章放回帧相位。
        await _apply_resume_as_worker(service, record.task_id, [child.node_id, grandchild.node_id])
        resumed = service.get_task_tree_snapshot_payload(record.task_id)
        assert resumed is not None
        for node_id in (child.node_id, grandchild.node_id):
            assert resumed["nodes_by_id"][node_id]["pause_requested"] is False, node_id
            assert resumed["nodes_by_id"][node_id]["is_paused"] is False, node_id
            assert resumed["nodes_by_id"][node_id]["pause_reason"] == "", node_id
    finally:
        await service.close()


def test_pause_rest_route_forwards_three_state_cascade(tmp_path: Path) -> None:
    """REST 三态：不带 cascade 交 None（由服务层按 pause 默认级联），显式 false 才是单节点。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import main.api.rest as rest_api

    calls: list[dict[str, object]] = []

    class _StubService:
        async def startup(self) -> None:
            return None

        def normalize_task_id(self, value: str) -> str:
            return value

        async def pause_node(self, task_id, node_id, *, cascade=None, reason='manual', remark=''):
            calls.append({'node_id': node_id, 'cascade': cascade})
            return NodeRecord(**_node_record(task_id, node_id).model_dump())

    app = FastAPI()
    # 生产挂在 /api 前缀下（g3ku/web/main.py），这里照同一形状挂，路径才与浏览器一致。
    app.include_router(rest_api.router, prefix='/api')
    original = rest_api._service
    rest_api._service = lambda: _StubService()
    try:
        client = TestClient(app)
        target = '/api/tasks/task:test/nodes/node:child/pause'
        assert client.post(target).status_code == 200
        assert client.post(target, json={}).status_code == 200
        assert client.post(target, json={'cascade': False}).status_code == 200
        assert client.post(target, json={'cascade': True}).status_code == 200
    finally:
        rest_api._service = original

    assert [call['cascade'] for call in calls] == [None, None, False, True]
