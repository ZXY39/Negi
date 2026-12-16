from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from g3ku.agent.tools.memory_update import MemoryUpdateTool


class _FakeManager:
    def __init__(self, rows: dict | None = None):
        self.rows = dict(rows or {})
        self.write_calls: list[dict] = []
        self.retired_calls: list[dict] = []

    def memory_row(self, memory_id: str):
        return self.rows.get(str(memory_id or "").strip())

    async def enqueue_write_request(self, **kwargs):
        self.write_calls.append(kwargs)
        return {"ok": True, "request_id": "write_1", "status": "queued"}

    async def enqueue_retired_edit_request(self, **kwargs):
        self.retired_calls.append(kwargs)
        return {"ok": True, "request_id": "retired_1", "status": "queued"}


def _retired_row(memory_id: str) -> dict:
    return {"memory_id": memory_id, "consolidated_into": "retired"}


def _resident_row(memory_id: str) -> dict:
    return {"memory_id": memory_id, "consolidated_into": ""}


def _view(*managers):
    return SimpleNamespace(
        readable_managers=lambda: list(managers),
        local_manager=managers[-1],
        task_domain_key="",
        task_id="",
        private_kind="",
        private_key="",
        session_key="cli:demo",
        task_domain_manager=lambda: None,
        session_domain_manager=lambda: None,
        private_domain_key=lambda: "",
    )


def _run(tool, **kwargs) -> dict:
    return json.loads(asyncio.run(tool.execute(**kwargs)))


def test_a_retired_id_is_queued_into_the_retired_lane() -> None:
    manager = _FakeManager({"abc": _retired_row("abc")})
    tool = MemoryUpdateTool(manager=manager)

    payload = _run(
        tool,
        retired_content="把这条记忆里的端口改成 8799",
        retired_memory_ids=["abc"],
        scope="global",
        __g3ku_runtime={"session_key": "cli:demo"},
    )

    assert payload["ok"] is True and payload["status"] == "queued"
    assert manager.write_calls == []
    assert len(manager.retired_calls) == 1
    call = manager.retired_calls[0]
    assert call["retired_memory_ids"] == ["abc"]
    assert call["payload_text"] == "把这条记忆里的端口改成 8799"
    assert call["trigger_source"] == "memory_update_tool"
    assert payload["retired_requests"][0]["area"] == "retired"


def test_both_sides_are_queued_as_two_separate_rows() -> None:
    manager = _FakeManager({"abc": _retired_row("abc")})
    tool = MemoryUpdateTool(manager=manager)

    payload = _run(
        tool,
        content="记住回复先给结论",
        retired_content="把这条记忆里的端口改成 8799",
        retired_memory_ids=["abc"],
        scope="global",
        __g3ku_runtime={"session_key": "cli:demo"},
    )

    assert payload["ok"] is True
    assert len(manager.write_calls) == 1
    assert len(manager.retired_calls) == 1
    assert manager.write_calls[0]["payload_text"] == "记住回复先给结论"
    assert manager.retired_calls[0]["payload_text"] == "把这条记忆里的端口改成 8799"
    assert payload["retired_requests"][0]["area"] == "retired"


def test_an_unknown_id_rejects_the_whole_call() -> None:
    manager = _FakeManager({})
    tool = MemoryUpdateTool(manager=manager)

    payload = _run(
        tool,
        content="记住回复先给结论",
        retired_content="把这条记忆里的端口改成 8799",
        retired_memory_ids=["nope"],
        scope="global",
        __g3ku_runtime={"session_key": "cli:demo"},
    )

    assert payload["ok"] is False
    assert payload["reason"] == "retired_memory_not_found"
    assert manager.write_calls == [] and manager.retired_calls == []


def test_an_id_the_caller_cannot_read_rejects_the_whole_call() -> None:
    readable = _FakeManager({})
    tool = MemoryUpdateTool(manager=readable)

    payload = _run(
        tool,
        retired_content="把这条记忆里的端口改成 8799",
        retired_memory_ids=["abc"],
        scope="global",
        __g3ku_runtime={"session_key": "cli:demo", "memory_view": _view(readable)},
    )

    assert payload["ok"] is False
    assert payload["reason"] == "retired_memory_not_found"
    assert readable.retired_calls == [] and readable.write_calls == []


def test_an_id_that_came_back_is_queued_as_a_resident_request() -> None:
    manager = _FakeManager({"abc": _resident_row("abc")})
    tool = MemoryUpdateTool(manager=manager)

    payload = _run(
        tool,
        retired_content="把这条记忆里的端口改成 8799",
        retired_memory_ids=["abc"],
        scope="global",
        __g3ku_runtime={"session_key": "cli:demo"},
    )

    assert payload["ok"] is True
    assert manager.retired_calls == []
    assert len(manager.write_calls) == 1
    queued = manager.write_calls[0]["payload_text"]
    assert "把这条记忆里的端口改成 8799" in queued
    assert "abc" in queued
    assert payload["retired_requests"][0]["area"] == "resident"
    assert payload["retired_requests"][0]["auto_resident_memory_ids"] == ["abc"]


def test_an_id_is_routed_to_the_domain_that_owns_it() -> None:
    private = _FakeManager({})
    global_manager = _FakeManager({"abc": _retired_row("abc")})
    tool = MemoryUpdateTool(manager=global_manager)

    payload = _run(
        tool,
        retired_content="把这条记忆里的端口改成 8799",
        retired_memory_ids=["abc"],
        scope="private",
        __g3ku_runtime={"session_key": "cli:demo", "memory_view": _view(private, global_manager)},
    )

    assert payload["ok"] is True
    assert private.retired_calls == []
    assert len(global_manager.retired_calls) == 1
    assert global_manager.retired_calls[0]["memory_domain"] == "global"
    assert "scope_note" in payload["retired_requests"][0]
