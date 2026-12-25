"""Exercise a live isolation switch across the browser session, task and memory worker."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from g3ku.agent import memory_agent_runtime as memory
from g3ku.agent.tools.memory_note import MemoryNoteTool
from g3ku.agent.tools.memory_search import MemorySearchTool
from g3ku.agent.tools.memory_update import MemoryUpdateTool
from g3ku.config.schema import MemoryToolsConfig
from g3ku.runtime import memory_scope_router, memory_sync_settings
from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner
from g3ku.runtime.skill_roster_notice import (
    MEMORY_NOTICE_HEADING,
    SESSION_MEMORY_NOTICE_HEADING,
    TASK_MEMORY_NOTICE_HEADING,
    filter_memory_notices_for_scope,
)
from main.runtime.react_loop import ReActToolLoop
from main.service.runtime_service import MainRuntimeService

KEY = "web:isolation"


@pytest.fixture
def router(tmp_path, monkeypatch):
    config = MemoryToolsConfig()
    local = memory.MemoryManager(tmp_path, config)
    router = memory_scope_router.MemoryScopeRouter(workspace=tmp_path, local_manager=local, config=config)
    monkeypatch.setattr(memory_scope_router, "active_memory_scope_router", lambda: router)
    monkeypatch.setattr(memory.MemoryManager, "start", lambda self: None)
    try:
        yield router
    finally:
        router.close()
        local.close()


def test_existing_task_sees_other_process_switch_without_restart(router):
    task = SimpleNamespace(session_id=KEY, task_id="already-running")
    node = SimpleNamespace(parent_node_id="", node_kind="execution")
    service = object.__new__(MainRuntimeService)
    loop = object.__new__(ReActToolLoop)
    view = router.view_for_session(KEY, task_id=task.task_id)
    router.local_manager.memory_file.write_text("GLOBAL", encoding="utf8")
    view.session_domain_manager(create=True).memory_file.write_text("SESSION", encoding="utf8")
    view.task_domain_manager(create=True).memory_file.write_text("TASK", encoding="utf8")

    def head():
        return loop._node_memory_head_text(
            scope_key="node:already-running:root",
            supplier=lambda: service._node_memory_snapshot_supplier(task=task, node=node),
            scope_supplier=lambda: service._node_memory_scope_supplier(task=task, node=node),
            epoch=1,
            refresh_scope=True,
        )

    assert "GLOBAL" in head()
    for mode, visible in (("disabled", False), ("inherit", True)):
        subprocess.run(
            [sys.executable, "-c", "from g3ku.runtime.memory_sync_settings import set_session_mode; "
             f"set_session_mode({KEY!r}, {mode!r})"],
            check=True,
        )
        text = head()
        assert ("GLOBAL" in text) is visible
        assert ("## 记忆域" in text) is not visible
        assert "SESSION" in text and "TASK" in text
        assert router.view_for_session("web:other").snapshot_text() == "GLOBAL"
        if not visible:
            assert service._node_memory_notice_provider(task=task, node=node) is None


def test_same_turn_frontdoor_preflight_replaces_stale_live_and_stable_memory(router, monkeypatch):
    local = router.local_manager
    local.memory_file.write_text("GLOBAL", encoding="utf8")
    private = router.view_for_session(KEY).session_domain_manager(create=True)
    private.memory_file.write_text("PRIVATE", encoding="utf8")
    runner = CreateAgentCeoFrontDoorRunner(loop=SimpleNamespace(memory_manager=local, memory_scope_router=router))
    session = SimpleNamespace(state=SimpleNamespace(session_key=KEY))
    runtime = SimpleNamespace(context=SimpleNamespace(session=session))
    monkeypatch.setattr(runner, "_resolve_frontdoor_send_model_context_window",
                        lambda **_: {"context_window_tokens": 32000, "provider_model": "test"})
    monkeypatch.setattr(runner, "_estimate_frontdoor_send_total_tokens", lambda **_: 1000)
    notice = f"[RUNTIME_NOTICE]\n\n{MEMORY_NOTICE_HEADING}\nGLOBAL DELTA\n### Other\nkeep"
    seed = [
        {"role": "system", "content": "system\n\n## Runtime Contract (pinned)\npinned"},
        {"role": "assistant", "content": "## 长期记忆\nGLOBAL"},
        {"role": "user", "content": notice},
        {"role": "user", "content": "question"},
    ]
    state = {
        "session_key": KEY, "messages": seed, "stable_messages": seed, "frontdoor_live_request_messages": seed,
        "model_refs": ["test"], "iteration": 3, "tool_names": [], "candidate_tool_names": [],
        "visible_skill_ids": [], "candidate_skill_ids": [], "rbac_visible_tool_names": [],
        "rbac_visible_skill_ids": [], "provider_tool_names": [],
    }

    def send():
        result = runner._frontdoor_send_preflight_snapshot(
            state=state, runtime=runtime, tool_schemas=[], deliver_runtime_notices=False
        )
        return result["request_messages"]

    assert "GLOBAL" in str(send())
    memory_sync_settings.set_session_mode(KEY, "disabled")
    isolated = send()
    assert "GLOBAL" not in str(isolated) and "PRIVATE" in str(isolated)
    assert "## 记忆域" in isolated[0]["content"] and "keep" in str(isolated)
    assert "GLOBAL" in str(seed)
    local.memory_file.write_text("GLOBAL2", encoding="utf8")
    state["messages"] = state["frontdoor_live_request_messages"] = isolated
    memory_sync_settings.set_session_mode(KEY, "inherit")
    restored = send()
    assert "GLOBAL2" in str(restored) and "PRIVATE" in str(restored)
    assert "## 记忆域" not in str(restored)


def test_task_history_keeps_both_private_delta_sections():
    notice = {"role": "user", "content": (
        f"[RUNTIME_NOTICE]\n\n{MEMORY_NOTICE_HEADING}\nshared\n"
        f"{SESSION_MEMORY_NOTICE_HEADING}\nsession-private\n{TASK_MEMORY_NOTICE_HEADING}\ntask-private"
    )}
    projected = filter_memory_notices_for_scope(
        [notice], include_local=False, isolated_kind="local", private_kind="session", include_task=True
    )
    assert "shared" not in str(projected)
    assert "session-private" in str(projected) and "task-private" in str(projected)


@pytest.mark.parametrize("task_id", ["", "task-1"])
@pytest.mark.parametrize("scope", ["global", "private", ""])
async def test_stale_tool_view_cannot_read_or_change_global_memory(router, task_id, scope, monkeypatch):
    local = router.local_manager
    old = router.view_for_session(KEY, task_id=task_id)
    runtime = {"session_key": KEY, "task_id": task_id, "memory_view": old}
    monkeypatch.setattr(local, "search_retired_and_notes", lambda _: pytest.fail("global search"))
    monkeypatch.setattr(local, "memory_row", lambda _: pytest.fail("global id lookup"))
    (local.notes_dir / "note_shared.md").write_text("secret", encoding="utf8")
    memory_sync_settings.set_session_mode(KEY, "disabled")
    with pytest.raises(FileNotFoundError):
        await MemoryNoteTool(manager=local).execute(ref="note_shared", __g3ku_runtime=runtime)
    await MemorySearchTool(manager=local).execute(keywords=["secret"], __g3ku_runtime=runtime)
    tool = MemoryUpdateTool(manager=local)
    bad = json.loads(await tool.execute(
        retired_content="delete", retired_memory_ids=["forbidden"], scope=scope, __g3ku_runtime=runtime
    ))
    assert bad["reason"] == "retired_memory_not_found"
    assert ("warning" in bad) is (scope == "global")
    receipt = json.loads(await tool.execute(content="remember me", scope=scope, __g3ku_runtime=runtime))
    assert receipt["ok"] and receipt["memory_domain"] == "private"
    assert ("warning" in receipt) is (scope == "global")
    assert receipt["domain_key"] == (f"task:{task_id}" if task_id else f"session:{KEY}")
    assert not local._read_queue_requests()
    private = router.view_for_session(KEY, task_id=task_id).private_manager
    queued = private._read_queue_requests()
    assert len(queued) == 1 and queued[0].write_scope == "private"
    memory_sync_settings.set_session_mode(KEY, "inherit")
    batch = memory.MemoryBatch(op="write", items=queued)
    entries = private._memory_batch_domains(batch)
    assert [entry["manager"] for entry in entries] == [private]
    tools = private._memory_agent_domain_tools(batch=batch, domains=entries, sessions={})
    apply = next(tool for tool in tools if tool.name == "memory_apply_batch")
    result = apply.invoke({"domain": "global", "noop_reason": "no change"})
    assert result["domain"] == "d1" and "private" in str(result["warnings"])


@pytest.mark.parametrize("switch_in_flight", [True, False])
async def test_pending_and_in_flight_global_writes_are_parked_on_isolation(router, monkeypatch, switch_in_flight):
    local = router.local_manager
    monkeypatch.setattr(memory, "get_runtime_config", lambda: (SimpleNamespace(), 1, False))
    monkeypatch.setattr(local, "_memory_model_chain", lambda config: ["test"])
    monkeypatch.setattr(local, "_commit_validated_write", lambda _: pytest.fail("global commit"))
    for key in (KEY, "web:other"):
        await local.enqueue_write_request(
            session_key=key, payload_text="remember", decision_source="user", trigger_source="memory_update_tool",
        )

    async def pending_model(**kwargs):
        assert switch_in_flight
        assert len(kwargs["batch"].items) == 1
        memory_sync_settings.set_session_mode(KEY, "disabled")
        return {"validated": object()}

    monkeypatch.setattr(local, "_run_memory_agent_batch", pending_model)
    if not switch_in_flight:
        memory_sync_settings.set_session_mode(KEY, "disabled")
    future = (datetime.fromisoformat(local._now_iso()) + timedelta(seconds=60)).isoformat()
    result = await local.run_due_batch_once(now_iso=future)
    assert "park" in result["status"]
    assert [row.session_key for row in local._read_queue_requests()] == ["web:other"]


async def test_task_waiting_for_model_rebuilds_request_when_isolation_changes(router, monkeypatch):
    from unittest.mock import Mock

    from g3ku.providers.base import LLMResponse, ToolCallRequest
    from main.runtime import chat_backend
    from main.runtime.internal_tools import SubmitFinalResultTool

    window = chat_backend.SendModelContextWindowInfo(
        model_key="fake", provider_id="test", provider_model="test:fake", resolved_model="fake",
        context_window_tokens=32000, resolution_error="",
    )
    monkeypatch.setattr(chat_backend, "resolve_send_model_context_window_info", lambda **_: window)
    task = SimpleNamespace(session_id=KEY, task_id="task-admission", cancel_requested=False, pause_requested=False)
    node = SimpleNamespace(node_id="root-admission", depth=0, parent_node_id="", node_kind="execution", goal="demo")
    service = object.__new__(MainRuntimeService)
    router.local_manager.memory_file.write_text("GLOBAL-ONLY", encoding="utf8")
    view = router.view_for_session(KEY, task_id=task.task_id)
    view.task_domain_manager(create=True).memory_file.write_text("TASK-ONLY", encoding="utf8")
    sent = []
    admissions = []

    async def acquire(**kwargs):
        admissions.append(kwargs)
        if len(admissions) == 1:
            memory_sync_settings.set_session_mode(KEY, "disabled")
        return SimpleNamespace(selected_model_ref="fake")

    async def chat(**kwargs):
        sent.append(kwargs["messages"])
        return LLMResponse(
            content="", finish_reason="tool_calls", usage={"input_tokens": 8, "output_tokens": 3},
            tool_calls=[ToolCallRequest(
                id="call:final", name="submit_final_result",
                arguments={
                    "status": "success", "delivery_status": "final", "answer": "done", "summary": "done",
                    "evidence": [], "remaining_work": [], "blocking_reason": "",
                },
            )],
        )

    async def submit(payload):
        return payload

    log = Mock(_content_store=None)
    log._store.get_task.return_value = task
    log._store.get_node_pause_flags.return_value = None
    log._store.get_node.return_value = None
    log.read_runtime_frame.return_value = {}
    loop = ReActToolLoop(chat_backend=SimpleNamespace(chat=chat), log_service=log, max_iterations=1)
    loop._node_turn_controller = SimpleNamespace(acquire_turn=acquire, release_turn=Mock())
    await loop.run(
        task=task, node=node, model_refs=["fake"], max_iterations=1,
        tools={"submit_final_result": SubmitFinalResultTool(submit, node_kind="execution")},
        messages=[{"role": "system", "content": "system"}, {"role": "user", "content": "demo"}],
        runtime_context={
            "task_id": task.task_id, "node_id": node.node_id, "session_key": KEY,
            "memory_scope_supplier": lambda: service._node_memory_scope_supplier(task=task, node=node),
            "memory_snapshot_supplier": lambda: service._node_memory_snapshot_supplier(task=task, node=node),
            "memory_sync_allowed_supplier": lambda: True,
        },
    )
    assert len(admissions) == 2 and loop._node_turn_controller.release_turn.call_count == 2
    assert len(sent) == 1
    assert "GLOBAL-ONLY" not in str(sent) and "TASK-ONLY" in str(sent)
    assert "## 记忆域" in sent[0][0]["content"]
