"""根节点「停在执行相位却没有执行器」的悬空回归（task:d82fca788a41，2026-10-25）。

实盘现场：根节点第 12 跳发出 `manage_child_nodes` + `exec` 后，回合协程消失，
但帧停在 `waiting_tool_results`、工具行停在 running。调度循环看到「根非终态 + 无活
entry + 信箱无未读」就把任务当停靠交回，`run_task` 收尾关闭 dispatcher——之后没有
任何东西会再唤醒根，任务静默悬空 12 分钟（只有 worker 重启的启动恢复能救）。

本文件锁定契约：
- 根停在执行相位（`before_model` / `after_model` / `waiting_tool_results`）、
  没有执行器、也没有未读时，调度循环必须先重派根，而不是直接返回 control_only；
- 停靠相位（`waiting_explicit` / `waiting_acceptance`）保持原语义：不点火，等投递；
- 重派拿不到活执行器时，根被可见地 park（错误行 + `pause_reason='error'`），
  绝不留静默幽灵。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from g3ku.providers.base import LLMResponse, ToolCallRequest
from main.models import NodeFinalResult, TaskNodeNotification
from main.service.runtime_service import MainRuntimeService


@pytest.fixture(autouse=True)
def _default_node_send_preflight_context_window(monkeypatch: pytest.MonkeyPatch) -> None:
    import main.runtime.react_loop as react_loop_module
    from main.runtime.chat_backend import SendModelContextWindowInfo

    def _resolve(**kwargs) -> SendModelContextWindowInfo:
        refs = list(kwargs.get("model_refs") or [])
        model_key = str(refs[0] or "").strip() if refs else ""
        return SendModelContextWindowInfo(
            model_key=model_key,
            provider_id="test",
            provider_model=f"test:{model_key}" if model_key else "test",
            resolved_model=model_key,
            context_window_tokens=32000,
            resolution_error="",
        )

    monkeypatch.setattr(
        react_loop_module,
        "get_runtime_config",
        lambda **_: (SimpleNamespace(), 0, False),
        raising=False,
    )
    monkeypatch.setattr(
        react_loop_module.runtime_chat_backend,
        "resolve_send_model_context_window_info",
        _resolve,
        raising=False,
    )


class _QueuedChatBackend:
    def __init__(self, responses: list[object]) -> None:
        self.calls: list[dict[str, object]] = []
        self._responses = list(responses)

    async def chat(self, **kwargs):
        self.calls.append(dict(kwargs))
        if not self._responses:
            raise AssertionError("queued chat backend exhausted")
        return self._responses.pop(0)


def _build_service(tmp_path: Path, *, chat_backend) -> MainRuntimeService:
    service = MainRuntimeService(
        chat_backend=chat_backend,
        workspace_root=tmp_path,
        store_path=tmp_path / "runtime.sqlite3",
        files_base_dir=tmp_path / "tasks",
        artifact_dir=tmp_path / "artifacts",
        governance_store_path=tmp_path / "governance.sqlite3",
        execution_mode="embedded",
        execution_model_refs=["fake"],
        acceptance_model_refs=["fake"],
    )

    async def _noop_enqueue_task(_task_id: str) -> None:
        return None

    service.global_scheduler.enqueue_task = _noop_enqueue_task
    return service


def _final_response(*, call_id: str, text: str) -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=[
            ToolCallRequest(
                id=call_id,
                name="submit_final_result",
                arguments={
                    "status": "success",
                    "delivery_status": "final",
                    "summary": text,
                    "answer": text,
                    "evidence": [],
                    "remaining_work": [],
                    "blocking_reason": "",
                },
            )
        ]
    )


def _control_only_result() -> NodeFinalResult:
    return NodeFinalResult(
        status="success",
        delivery_status="partial",
        summary="root is parked; waiting for a wake source",
        answer="",
        evidence=[],
        remaining_work=[],
        blocking_reason="",
    )


def _write_inflight_frame(service: MainRuntimeService, task_id: str, node_id: str, phase: str) -> None:
    """在飞现场：工具已经发出、结果没回，执行器却不见了。"""
    call_id = "call_00_stranded"
    service.log_service.update_frame(
        task_id,
        node_id,
        lambda frame: {
            **frame,
            "phase": phase,
            "pending_tool_calls": [
                {"id": call_id, "name": "exec", "arguments": {"command": "echo hi"}}
            ],
            "active_round_id": f"round:{node_id}:{phase}",
            "active_round_tool_call_ids": [call_id],
            "tool_calls": [
                {
                    "tool_call_id": call_id,
                    "tool_name": "exec",
                    "status": "running",
                    "started_at": "2026-10-25T14:37:46+08:00",
                    "finished_at": "",
                    "elapsed_seconds": None,
                }
            ],
        },
    )


@pytest.mark.asyncio
async def test_stranded_root_is_revived_before_control_only_return(tmp_path: Path) -> None:
    backend = _QueuedChatBackend([_final_response(call_id="call:revive", text="根节点恢复后收口")])
    service = _build_service(tmp_path, chat_backend=backend)
    try:
        record = await service.create_task("stranded root", session_id="web:shared")
        task_id, root_id = record.task_id, record.root_node_id
        _write_inflight_frame(service, task_id, root_id, "waiting_tool_results")
        dispatcher = service.task_actor_service._create_dispatcher(task_id)
        service.task_actor_service._dispatchers[task_id] = dispatcher

        _result, control_only = await service.task_actor_service._drive_scheduler_loop(
            task_id=task_id,
            dispatcher=dispatcher,
            root_node_id=root_id,
            current_result=_control_only_result(),
        )

        assert backend.calls, "停在执行相位且没有执行器的根必须被重派"
        root = service.store.get_node(root_id)
        assert root is not None and root.status == "success"
        assert control_only is False
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_parked_root_is_not_revived(tmp_path: Path) -> None:
    backend = _QueuedChatBackend([_final_response(call_id="call:should-not-run", text="不该被点火")])
    service = _build_service(tmp_path, chat_backend=backend)
    try:
        record = await service.create_task("parked root", session_id="web:shared")
        task_id, root_id = record.task_id, record.root_node_id
        _write_inflight_frame(service, task_id, root_id, "waiting_explicit")
        dispatcher = service.task_actor_service._create_dispatcher(task_id)
        service.task_actor_service._dispatchers[task_id] = dispatcher

        _result, control_only = await service.task_actor_service._drive_scheduler_loop(
            task_id=task_id,
            dispatcher=dispatcher,
            root_node_id=root_id,
            current_result=_control_only_result(),
        )

        assert backend.calls == [], "停靠中的根不得被点火"
        assert control_only is True
    finally:
        await service.close()


def _write_parked_frame(service: MainRuntimeService, task_id: str, node_id: str) -> None:
    """干净的停靠现场：没有在飞工具，只等消息。"""
    service.log_service.update_frame(
        task_id,
        node_id,
        lambda frame: {**frame, "phase": "waiting_explicit"},
    )


@pytest.mark.asyncio
async def test_parked_root_with_unread_is_not_forced_awake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """信箱里有可注入未读时，停靠根不是「没人会来唤醒」的死锁。"""
    service = _build_service(tmp_path, chat_backend=_QueuedChatBackend([]))
    forced: list[str] = []

    async def _force(**_kwargs) -> bool:
        forced.append(str(_kwargs.get("task_id") or ""))
        return True

    monkeypatch.setattr(service.task_actor_service, "_force_wake_parked", _force)
    try:
        record = await service.create_task("parked with mail", session_id="web:shared")
        task_id, root_id = record.task_id, record.root_node_id
        _write_parked_frame(service, task_id, root_id)
        service.store.upsert_task_node_notification(
            TaskNodeNotification(
                notification_id="notif:wait-graph-unread",
                task_id=task_id,
                node_id=root_id,
                epoch_id="",
                message="子节点完成",
                status="delivered",
                created_at="2026-11-01T05:35:44+08:00",
                delivered_at="2026-11-01T05:35:44+08:00",
            )
        )

        broke = await service.task_actor_service._break_wait_cycles(task_id)

        assert broke is False
        assert forced == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_live_entry_is_waited_before_the_wait_graph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """先让活执行器跑，再判等待图。

    把「刚派发、尚未被事件循环调度」读成死锁，会让强制唤醒沿着一条没有
    让出点的路径每拍重试一次，事件循环因此永远轮不到那个 entry。
    """
    service = _build_service(tmp_path, chat_backend=_QueuedChatBackend([]))
    entry_task = asyncio.create_task(asyncio.sleep(3600))
    events: list[str] = []
    try:
        record = await service.create_task("live entry", session_id="web:shared")
        task_id, root_id = record.task_id, record.root_node_id
        _write_parked_frame(service, task_id, root_id)
        dispatcher = service.task_actor_service._create_dispatcher(task_id)
        dispatcher._entries[root_id] = SimpleNamespace(
            node_id=root_id,
            task=entry_task,
            future=asyncio.get_running_loop().create_future(),
        )

        async def _fake_break(_task_id: str) -> bool:
            events.append("break")
            return False

        async def _fake_wait(timeout: float = 0.5) -> None:
            events.append("wait")
            dispatcher._entries.pop(root_id, None)

        monkeypatch.setattr(service.task_actor_service, "_break_wait_cycles", _fake_break)
        monkeypatch.setattr(dispatcher, "wait_activity", _fake_wait)

        _result, control_only = await service.task_actor_service._drive_scheduler_loop(
            task_id=task_id,
            dispatcher=dispatcher,
            root_node_id=root_id,
            current_result=_control_only_result(),
        )

        assert events[0] == "wait", events
        assert control_only is True
    finally:
        entry_task.cancel()
        await asyncio.gather(entry_task, return_exceptions=True)
        await service.close()


@pytest.mark.asyncio
async def test_stranded_root_is_revived_while_a_sibling_is_still_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """兄弟节点还在跑，不等于根有执行器。

    旧写法在 `has_live_entries()` 为真时直接去等现场变化，悬空根只能陪等到最后一个
    兄弟收尾（实盘 task:93f215c1db72 node:3820faa6df41：13:44:26 的工具被退出中断，
    14:10 兄弟跑完才复活，26 分钟）。这里锁定：根自己没人驱动时，先复活它，再等别人。
    """
    service = _build_service(tmp_path, chat_backend=_QueuedChatBackend([]))
    sibling_task = asyncio.create_task(asyncio.sleep(3600))
    events: list[str] = []
    try:
        record = await service.create_task("stranded with live sibling", session_id="web:shared")
        task_id, root_id = record.task_id, record.root_node_id
        _write_inflight_frame(service, task_id, root_id, "waiting_tool_results")
        dispatcher = service.task_actor_service._create_dispatcher(task_id)
        service.task_actor_service._dispatchers[task_id] = dispatcher
        dispatcher._entries["node:sibling"] = SimpleNamespace(
            node_id="node:sibling",
            task=sibling_task,
            future=asyncio.get_running_loop().create_future(),
        )

        async def _resume(_task_id: str, node_id: str, **_kwargs) -> str:
            events.append("revive")
            return "resumed"

        async def _fake_wait(timeout: float = 0.5) -> None:
            events.append("wait")
            dispatcher._entries.pop("node:sibling", None)

        monkeypatch.setattr(service.task_actor_service, "resume_node_entry", _resume)
        monkeypatch.setattr(dispatcher, "wait_activity", _fake_wait)

        _result, _control_only = await service.task_actor_service._drive_scheduler_loop(
            task_id=task_id,
            dispatcher=dispatcher,
            root_node_id=root_id,
            current_result=_control_only_result(),
        )

        assert events[:1] == ["revive"], f"悬空根必须在自己没人驱动时先复活，而不是先等兄弟：{events}"
    finally:
        sibling_task.cancel()
        await asyncio.gather(sibling_task, return_exceptions=True)
        await service.close()


@pytest.mark.asyncio
async def test_root_with_live_executor_is_not_revived(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """根自己在跑（有活 entry）时不得重派：那会起第二个回合。"""
    service = _build_service(tmp_path, chat_backend=_QueuedChatBackend([]))
    root_task = asyncio.create_task(asyncio.sleep(3600))
    events: list[str] = []
    try:
        record = await service.create_task("root driven", session_id="web:shared")
        task_id, root_id = record.task_id, record.root_node_id
        _write_inflight_frame(service, task_id, root_id, "waiting_tool_results")
        dispatcher = service.task_actor_service._create_dispatcher(task_id)
        service.task_actor_service._dispatchers[task_id] = dispatcher
        dispatcher._entries[root_id] = SimpleNamespace(
            node_id=root_id,
            task=root_task,
            future=asyncio.get_running_loop().create_future(),
        )

        async def _resume(_task_id: str, node_id: str, **_kwargs) -> str:
            events.append("revive")
            return "resumed"

        async def _fake_wait(timeout: float = 0.5) -> None:
            events.append("wait")
            dispatcher._entries.pop(root_id, None)

        monkeypatch.setattr(service.task_actor_service, "resume_node_entry", _resume)
        monkeypatch.setattr(dispatcher, "wait_activity", _fake_wait)

        await service.task_actor_service._drive_scheduler_loop(
            task_id=task_id,
            dispatcher=dispatcher,
            root_node_id=root_id,
            current_result=_control_only_result(),
        )

        assert events[:1] == ["wait"], f"根自己有执行器时必须先等它跑，而不是重派：{events}"
    finally:
        root_task.cancel()
        await asyncio.gather(root_task, return_exceptions=True)
        await service.close()


@pytest.mark.asyncio
async def test_stranded_root_is_parked_when_revival_cannot_start_executor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _QueuedChatBackend([_final_response(call_id="call:parked", text="不该跑")])
    service = _build_service(tmp_path, chat_backend=backend)
    fake_logger = MagicMock()
    monkeypatch.setattr("main.runtime.task_actor_service.logger", fake_logger)
    try:
        record = await service.create_task("unrevivable root", session_id="web:shared")
        task_id, root_id = record.task_id, record.root_node_id
        _write_inflight_frame(service, task_id, root_id, "before_model")
        dispatcher = service.task_actor_service._create_dispatcher(task_id)

        async def _never_resumed(*_args, **_kwargs) -> str:
            return "skipped:node_terminal"

        monkeypatch.setattr(service.task_actor_service, "resume_node_entry", _never_resumed)

        _result, control_only = await service.task_actor_service._drive_scheduler_loop(
            task_id=task_id,
            dispatcher=dispatcher,
            root_node_id=root_id,
            current_result=_control_only_result(),
        )

        assert backend.calls == []
        assert control_only is True
        root = service.store.get_node(root_id)
        assert root is not None and bool(getattr(root, "is_paused", False))
        errors = list(service.store.list_task_error_logs(task_id))
        assert any("stranded_root" in str(getattr(item, "error_text", "")) for item in errors)
    finally:
        await service.close()
