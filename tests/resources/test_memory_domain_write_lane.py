"""记忆 agent 多域写入：拿到来源侧读得到的全部域，自己决定落到哪个域。

不变量：
- 写车道的域清单与来源侧顺序一致（全局 → 会话私有），读侧不建域。
- 每个域一份独立暂存会话，校验与提交都在那个域自己的 manager 上跑。
- 已处理台账按实际落写的域记，不按请求排进的那个队列记。
"""

from __future__ import annotations

import asyncio
import importlib
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import g3ku.runtime.external_sessions as external_sessions
import g3ku.runtime.memory_scope_router as memory_scope_router
from g3ku.config.schema import MemoryToolsConfig
from g3ku.runtime.memory_scope_router import MemoryScopeRouter


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _manager(workspace: Path):
    return _module().MemoryManager(workspace, MemoryToolsConfig())


class _FakeRegistry:
    def list_entries(self):
        return []

    def get_by_session_key(self, session_key):
        return None


@pytest.fixture()
def router(tmp_path, monkeypatch):
    monkeypatch.setattr(external_sessions, "get_external_session_registry", lambda: _FakeRegistry())
    local = _manager(tmp_path)
    router = MemoryScopeRouter(workspace=tmp_path, local_manager=local, config=MemoryToolsConfig())
    monkeypatch.setattr(memory_scope_router, "active_memory_scope_router", lambda: router)
    try:
        yield router, local
    finally:
        router.close()
        local.close()


def _batch(manager, session_key: str):
    module = _module()
    item = module.MemoryQueueRequest(
        op="write",
        decision_source="user",
        payload_text="把评论监听线 tools 的缺件清单更正掉",
        created_at=manager._now_iso(),
        request_id="write_domain_test",
        trigger_source="memory_update_tool",
        session_key=session_key,
        memory_domain="global",
        domain_key="global",
    )
    return module.MemoryBatch(op="write", items=[item])


def _tool(tools, name):
    return next(tool for tool in tools if tool.name == name)


def _add(content: str, minimal: str) -> dict:
    return {"content": content, "minimal_memory": minimal, "decision_source": "user"}


def test_batch_domains_follow_the_source_side_read_set(router) -> None:
    scope_router, local = router
    view = scope_router.view_for_session("web:test")
    assert view.session_domain_manager(create=True) is not None

    entries = local._memory_batch_domains(_batch(local, "web:test"))

    assert [entry["id"] for entry in entries] == ["d1", "d2"]
    assert entries[0]["kind"] == "global"
    assert entries[0]["manager"] is local
    assert entries[1]["kind"] == "session"
    assert entries[1]["manager"] is not None
    assert entries[1]["domain_key"].startswith("session:")


def test_a_domain_without_memory_is_listed_but_not_created_by_reading(router) -> None:
    scope_router, local = router

    entries = local._memory_batch_domains(_batch(local, "web:test"))

    session_entry = next(entry for entry in entries if entry["kind"] == "session")
    assert session_entry["manager"] is None
    assert not (Path(local.workspace) / "memory" / "sessions").exists() or not any(
        (Path(local.workspace) / "memory" / "sessions").iterdir()
    )


def test_agent_stages_one_batch_per_domain_and_both_land(router) -> None:
    scope_router, local = router
    session_key = "web:test"
    view = scope_router.view_for_session(session_key)
    private = view.session_domain_manager(create=True)
    batch = _batch(local, session_key)

    entries = local._memory_batch_domains(batch)
    sessions: dict[str, object] = {}
    tools = local._memory_agent_domain_tools(batch=batch, domains=entries, sessions=sessions)

    staged_global = _tool(tools, "memory_apply_batch").invoke(
        {
            "domain": "d1",
            "adds": [_add("当要重建评论监听线 tools 时，先读 note_play_longpath_dir_move", "重建评论监听线->读 note_play_longpath_dir_move")],
        }
    )
    staged_private = _tool(tools, "memory_apply_batch").invoke(
        {
            "domain": "d2",
            "adds": [_add("这个会话里 dm watcher 的断档区间是 12:49:14 到 14:10:04", "dm watcher 断档区间->12:49:14 至 14:10:04")],
        }
    )

    assert staged_global["ok"] and staged_global["domain"] == "d1"
    assert staged_private["ok"] and staged_private["domain"] == "d2"

    validated_writes, domain_writes = local._validate_domain_writes(
        batch=batch, entries=entries, sessions=sessions
    )
    assert len(validated_writes) == 2
    for item in domain_writes:
        item["manager"]._commit_validated_write(item["validated"])

    assert "重建评论监听线" in local.snapshot_text()
    assert "dm watcher" in private.snapshot_text()


def test_confirm_covers_every_staged_domain(router) -> None:
    scope_router, local = router
    session_key = "web:test"
    view = scope_router.view_for_session(session_key)
    view.session_domain_manager(create=True)
    batch = _batch(local, session_key)

    entries = local._memory_batch_domains(batch)
    sessions: dict[str, object] = {}
    tools = local._memory_agent_domain_tools(batch=batch, domains=entries, sessions=sessions)
    apply_tool = _tool(tools, "memory_apply_batch")
    apply_tool.invoke(
        {
            "domain": "d1",
            "adds": [
                {
                    "content": "当要重建评论监听线 tools 时，先读 note_play_tools",
                    "minimal_memory": "重建评论监听线->读 note_play_tools",
                    "decision_source": "user",
                    "note_ref": "note_play_tools",
                }
            ],
            "note_upserts": {"note_play_tools": "# tools\n\n内容\n"},
        }
    )
    apply_tool.invoke(
        {
            "domain": "d2",
            "adds": [
                {
                    "content": "这个会话里 dm watcher 的断档要读 note_play_dm",
                    "minimal_memory": "dm watcher 断档->读 note_play_dm",
                    "decision_source": "user",
                    "note_ref": "note_play_dm",
                }
            ],
            "note_upserts": {"note_play_dm": "# dm\n\n内容\n"},
        }
    )

    confirmed = _tool(tools, "memory_apply_confirm").invoke({})

    assert confirmed["ok"] is True
    assert confirmed["domains"] == ["d1", "d2"]


@pytest.mark.parametrize("task_id", ["", "task:shared-writer"])
def test_settle_commits_every_domain_and_records_the_written_domains(router, monkeypatch, task_id) -> None:
    module = _module()
    scope_router, local = router
    session_key = "web:test"
    view = scope_router.view_for_session(session_key)
    private = view.session_domain_manager(create=True)

    asyncio.run(
        local.enqueue_write_request(
            session_key=session_key,
            task_id=task_id,
            decision_source="user",
            payload_text="把评论监听线 tools 的缺件清单更正掉",
            trigger_source="memory_update_tool",
            memory_domain="global",
            domain_key="global",
        )
    )

    async def fake_run(*, batch, runtime_config, runtime_revision, model_chain):
        entries = local._memory_batch_domains(batch)
        assert [entry["domain_key"] for entry in entries] == ["global", f"session:{session_key}"]
        sessions: dict[str, object] = {}
        tools = local._memory_agent_domain_tools(batch=batch, domains=entries, sessions=sessions)
        apply_tool = _tool(tools, "memory_apply_batch")
        apply_tool.invoke({"domain": "d1", "adds": [_add("全局可复用的一条", "全局->一条")]})
        apply_tool.invoke({"domain": "d2", "adds": [_add("只对这个会话有意义的一条", "会话->一条")]})
        validated_writes, domain_writes = local._validate_domain_writes(
            batch=batch, entries=entries, sessions=sessions
        )
        return {
            "validated": None,
            "validated_writes": validated_writes,
            "domain_writes": domain_writes,
            "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0},
            "attempt_count": 1,
            "assessed_text": None,
            "model_chain": list(model_chain or []),
            "attempted_model_chain": [],
            "provider_request_ids": [],
            "request_artifact_paths": [],
            "usage_counted_requests": 0,
        }

    monkeypatch.setattr(module, "get_runtime_config", lambda force=False: (SimpleNamespace(), 1, False), raising=False)
    monkeypatch.setattr(local, "_memory_model_chain", lambda _config: ["m_test"])
    monkeypatch.setattr(local, "_run_memory_agent_batch", fake_run)

    future = (datetime.fromisoformat(local._now_iso()) + timedelta(seconds=60)).isoformat()
    report = asyncio.run(local.run_due_batch_once(now_iso=future))

    assert report["status"] == "applied"
    assert "全局可复用的一条" in local.snapshot_text()
    assert "只对这个会话有意义的一条" in private.snapshot_text()
    assert "只对这个会话有意义的一条" in scope_router.view_for_session(session_key, task_id="sibling").snapshot_text()
    assert "只对这个会话有意义的一条" not in scope_router.view_for_session("web:unrelated").snapshot_text()
    rows = local._read_processed_batches(prune_expired=False)
    assert rows and rows[-1]["memory_domains"] == ["global", "private"]
    assert [item["id"] for item in rows[-1]["written_domains"]] == ["d1", "d2"]
