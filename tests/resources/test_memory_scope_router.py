"""记忆分域：本地 / 群聊 / 第三方私聊。

不变量：
- 本地会话读写本地 manager；群与第三方私聊各写自己的隔离 manager。
- 群/DM 模型可见块只含自己的域；本地长期记忆与本地笔记都不可见。
- 隔离 manager 不碰人设 note；写入不落本地 manager。
- 群/DM 记忆增量走独立游标与独立小节，压缩跳同时归零。
"""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import g3ku.runtime.external_sessions as external_sessions
from g3ku.config.schema import MemoryToolsConfig
from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import memory_sync_settings
from g3ku.runtime.memory_scope_router import (
    DM_MEMORY_DIRNAME,
    GROUP_MEMORY_DIRNAME,
    SESSION_MEMORY_DIRNAME,
    TASK_MEMORY_DIRNAME,
    MemoryScopeRouter,
    _dm_key_for_entry,
    _group_key_for_entry,
    _session_domain_key,
    _task_domain_key,
)
from g3ku.runtime.skill_roster_notice import (
    GROUP_MEMORY_NOTICE_HEADING,
    clear_skill_roster_notice_stores,
    deliver_for_scope,
    notice_context_for,
    reset_memory_cursor,
)


@pytest.fixture(autouse=True)
def _isolated_local_sync_store(tmp_path, monkeypatch):
    monkeypatch.setenv(data_root_module.DATA_DIR_ENV, str(tmp_path / "data-root"))
    data_root_module.reset_cache()
    memory_sync_settings.reset_memory_sync_settings()
    try:
        yield
    finally:
        memory_sync_settings.reset_memory_sync_settings()
        data_root_module.reset_cache()


def _module():
    return importlib.import_module("g3ku.agent.memory_agent_runtime")


def _manager(workspace):
    return _module().MemoryManager(workspace, MemoryToolsConfig())


class _FakeRegistry:
    def __init__(self, entries):
        self._entries = {entry.session_key: entry for entry in entries}

    def get_by_session_key(self, session_key):
        return self._entries.get(str(session_key or "").strip())

    def list_entries(self):
        return list(self._entries.values())


def _group_entry(session_key="ext:qq-official-1:group-a", external_key="group-a", title="测试群"):
    return SimpleNamespace(
        bridge_id="qq-official-1",
        external_key=external_key,
        session_key=session_key,
        title=title,
        chat_type="group",
        trust="third_party_group",
    )


def _dm_entry(session_key="ext:qq-official-1:dm-a"):
    return SimpleNamespace(
        bridge_id="qq-official-1",
        external_key="dm-a",
        session_key=session_key,
        title="私聊",
        chat_type="dm",
        trust="third_party_dm",
    )


def _router(tmp_path, monkeypatch, entries=()):
    fake = _FakeRegistry(entries)
    monkeypatch.setattr(external_sessions, "get_external_session_registry", lambda: fake)
    local = _manager(tmp_path)
    router = MemoryScopeRouter(workspace=tmp_path, local_manager=local, config=MemoryToolsConfig())
    return router, local


def test_router_routes_local_group_and_isolated_dm(tmp_path, monkeypatch) -> None:
    router, local = _router(
        tmp_path,
        monkeypatch,
        entries=[_group_entry(), _dm_entry()],
    )
    try:
        assert router.view_for_session("web:ceo-1").kind == "local"
        group_view = router.view_for_session("ext:qq-official-1:group-a")
        assert group_view.kind == "group"
        assert group_view.review_manager is group_view.isolated_manager
        assert group_view.scope_key
        dm_view = router.view_for_session("ext:qq-official-1:dm-a")
        assert dm_view.kind == "dm"
        assert dm_view.review_manager is dm_view.isolated_manager
        assert dm_view.writable_manager is dm_view.isolated_manager
        assert dm_view.scope_key.startswith("dm-")
    finally:
        router.close()
        local.close()


def test_review_manager_for_session_routes_scope_without_creating_empty_store(tmp_path, monkeypatch) -> None:
    entry = _group_entry()
    dm = _dm_entry()
    router, local = _router(tmp_path, monkeypatch, entries=[entry, dm])
    try:
        assert router.review_manager_for_session("web:ceo-1") is local
        # 从未写过记忆的群/DM：删除会话不该凭空建出一个空作用域。
        assert router.review_manager_for_session(dm.session_key) is None
        assert router.review_manager_for_session(entry.session_key) is None
        group_scope = router.group_root / _group_key_for_entry(entry, fallback=entry.session_key)
        group_scope.mkdir(parents=True)
        group_manager = router.review_manager_for_session(entry.session_key)
        assert group_manager is not None and group_manager is not local
        assert str(group_manager.workspace) == str(group_scope)

        dm_scope = router.dm_root / _dm_key_for_entry(dm, fallback=dm.session_key)
        dm_scope.mkdir(parents=True)
        dm_manager = router.review_manager_for_session(dm.session_key)
        assert dm_manager is not None and dm_manager is not local and dm_manager is not group_manager
        assert str(dm_manager.workspace) == str(dm_scope)
    finally:
        router.close()
        local.close()


def test_group_snapshot_is_the_group_block_only(tmp_path, monkeypatch) -> None:
    router, local = _router(tmp_path, monkeypatch, entries=[_group_entry(), _dm_entry()])
    try:
        local.memory_file.write_text("本地规则：回答先给结论。\n", encoding="utf-8")
        view = router.view_for_session("ext:qq-official-1:group-a")
        view.isolated_manager.memory_file.write_text("群规则：这个群只看周报。\n", encoding="utf-8")
        text = view.snapshot_text()
        assert "本地规则" not in text
        assert text == "## 群聊长期记忆\n群规则：这个群只看周报。"
        # 群块为空时也不回落到本地：本地记忆对群会话不可见。
        view.isolated_manager.memory_file.write_text("", encoding="utf-8")
        assert view.snapshot_text() == ""
        # 第三方私聊也只读自己的域，不回落本地。
        dm = router.view_for_session("ext:qq-official-1:dm-a")
        assert dm.snapshot_text() == ""
        dm.isolated_manager.memory_file.write_text("私聊规则：先确认再动手。\n", encoding="utf-8")
        assert dm.snapshot_text() == "## 私聊长期记忆\n私聊规则：先确认再动手。"
        assert "本地规则" not in dm.snapshot_text()
    finally:
        router.close()
        local.close()


def test_isolated_local_session_routes_reads_and_review_to_private_memory(tmp_path, monkeypatch) -> None:
    router, local = _router(tmp_path, monkeypatch, entries=[_group_entry(), _dm_entry()])
    try:
        local.memory_file.write_text("本地规则\n", encoding="utf-8")
        local.notes_dir.mkdir(parents=True, exist_ok=True)
        (local.notes_dir / "note_local1.md").write_text("本地笔记\n", encoding="utf-8")

        local_key = "web:ceo-1"
        memory_sync_settings.set_session_mode(local_key, memory_sync_settings.MODE_DISABLED)
        local_view = router.view_for_session(local_key)
        assert local_view.snapshot_text() == ""
        with pytest.raises(FileNotFoundError):
            local_view.read_note("note_local1")
        assert local_view.global_manager is None
        assert router.review_manager_for_session(local_key) is None
        private = local_view.review_manager
        assert private is not None and private is not local
        assert private is local_view.session_domain_manager()
        assert router.review_manager_for_session(local_key) is private

        group_key = "ext:qq-official-1:group-a"
        memory_sync_settings.set_session_mode(group_key, memory_sync_settings.MODE_ENABLED)
        group_view = router.view_for_session(group_key)
        group_view.isolated_manager.memory_file.write_text("群规则\n", encoding="utf-8")
        assert "本地规则" in group_view.snapshot_text()
        assert "群规则" in group_view.snapshot_text()
        assert "本地笔记" in group_view.read_note("note_local1")
        assert group_view.review_manager is group_view.isolated_manager

        dm_key = "ext:qq-official-1:dm-a"
        memory_sync_settings.set_session_mode(dm_key, memory_sync_settings.MODE_ENABLED)
        dm_view = router.view_for_session(dm_key)
        dm_view.isolated_manager.memory_file.write_text("私聊规则\n", encoding="utf-8")
        assert "本地规则" in dm_view.snapshot_text()
        assert "私聊规则" in dm_view.snapshot_text()
        assert dm_view.review_manager is dm_view.isolated_manager
    finally:
        router.close()
        local.close()


def test_context_signature_tracks_scope_and_local_sync(tmp_path, monkeypatch) -> None:
    router, local = _router(tmp_path, monkeypatch, entries=[_group_entry(), _dm_entry()])
    try:
        local_key = "web:ceo-1"
        before = router.view_for_session(local_key).context_signature
        memory_sync_settings.set_session_mode(local_key, memory_sync_settings.MODE_DISABLED)
        after = router.view_for_session(local_key).context_signature
        assert before != after

        group_key = "ext:qq-official-1:group-a"
        group_default = router.view_for_session(group_key).context_signature
        memory_sync_settings.set_session_mode(group_key, memory_sync_settings.MODE_ENABLED)
        group_enabled = router.view_for_session(group_key).context_signature
        assert group_default != group_enabled
        assert ":local=0" in group_default
        assert ":local=1" in group_enabled
    finally:
        router.close()
        local.close()


def test_group_manager_is_isolated_from_local_memory_and_persona(tmp_path, monkeypatch) -> None:
    router, local = _router(tmp_path, monkeypatch, entries=[_group_entry()])
    try:
        view = router.view_for_session("ext:qq-official-1:group-a")
        group_manager = view.isolated_manager
        assert group_manager.workspace != local.workspace
        assert group_manager.persona_enabled is False
        assert group_manager.persona_text() == ""
        with pytest.raises(ValueError):
            group_manager.set_persona("群聊专属人设")

        result = asyncio.run(
            group_manager.enqueue_write_request(
                session_key="ext:qq-official-1:group-a",
                decision_source="user",
                payload_text="记住这个群只讨论发布计划。",
                trigger_source="memory_update_tool",
            )
        )
        assert result["status"] == "queued"
        group_queue = (group_manager.workspace / "memory" / "queue.jsonl").read_text(encoding="utf-8")
        assert "发布计划" in group_queue
        local_queue = (local.workspace / "memory" / "queue.jsonl").read_text(encoding="utf-8")
        assert "发布计划" not in local_queue
    finally:
        router.close()
        local.close()


def test_isolated_note_reads_stay_in_their_scope(tmp_path, monkeypatch) -> None:
    router, local = _router(tmp_path, monkeypatch, entries=[_group_entry(), _dm_entry()])
    try:
        local.notes_dir.mkdir(parents=True, exist_ok=True)
        (local.notes_dir / "note_local1.md").write_text("本地笔记正文", encoding="utf-8")
        view = router.view_for_session("ext:qq-official-1:group-a")
        view.isolated_manager.notes_dir.mkdir(parents=True, exist_ok=True)
        (view.isolated_manager.notes_dir / "note_group1.md").write_text("群笔记正文", encoding="utf-8")

        assert "群笔记正文" in view.read_note("note_group1")
        with pytest.raises(FileNotFoundError):
            view.read_note("note_local1")

        dm = router.view_for_session("ext:qq-official-1:dm-a")
        dm.isolated_manager.notes_dir.mkdir(parents=True, exist_ok=True)
        (dm.isolated_manager.notes_dir / "note_dm1.md").write_text("私聊笔记正文", encoding="utf-8")
        assert "私聊笔记正文" in dm.read_note("note_dm1")
        with pytest.raises(FileNotFoundError):
            dm.read_note("note_local1")
    finally:
        router.close()
        local.close()


def test_dm_manager_is_isolated_and_uses_dm_prompt(tmp_path, monkeypatch) -> None:
    router, local = _router(tmp_path, monkeypatch, entries=[_dm_entry()])
    try:
        local.memory_file.write_text("本地规则：回答先给结论。\n", encoding="utf-8")
        view = router.view_for_session("ext:qq-official-1:dm-a")
        dm_manager = view.isolated_manager
        assert dm_manager is not None
        assert dm_manager.workspace == tmp_path / "memory" / DM_MEMORY_DIRNAME / view.scope_key
        assert dm_manager.workspace != local.workspace
        assert dm_manager.persona_enabled is False
        assert dm_manager.scope_kind == "dm"
        assert dm_manager.persona_text() == ""

        result = asyncio.run(
            dm_manager.enqueue_write_request(
                session_key="ext:qq-official-1:dm-a",
                decision_source="user",
                payload_text="记住这段私聊只看周报。",
                trigger_source="memory_update_tool",
            )
        )
        assert result["status"] == "queued"
        dm_queue = (dm_manager.workspace / "memory" / "queue.jsonl").read_text(encoding="utf-8")
        assert "只看周报" in dm_queue
        local_queue = (local.workspace / "memory" / "queue.jsonl").read_text(encoding="utf-8")
        assert "只看周报" not in local_queue

        from g3ku.agent.memory_agent_runtime import MemoryBatch

        prompt = dm_manager._memory_agent_user_prompt(
            batch=MemoryBatch(op="write"),
            snapshot_text="",
            repair_reason="",
        )
        assert "第三方私聊记忆" in prompt
        assert "群聊记忆" not in prompt
    finally:
        router.close()
        local.close()


def test_group_entry_without_chat_type_is_still_a_group_scope(tmp_path, monkeypatch) -> None:
    entry = SimpleNamespace(
        bridge_id="qq-official-1",
        external_key="qq:group:missing-shape",
        session_key="ext:qq-official-1:group-x",
        title="",
        chat_type="",
        trust="",
    )
    router, local = _router(tmp_path, monkeypatch, entries=[entry])
    try:
        local.memory_file.write_text("本地规则\n", encoding="utf-8")
        view = router.view_for_session(entry.session_key)
        assert view.kind == "group"
        assert view.snapshot_text() == ""
    finally:
        router.close()
        local.close()


def test_frontdoor_local_memory_delta_is_not_delivered_to_isolated_scopes() -> None:
    from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps

    local_manager = SimpleNamespace(
        latest_memory_revision=lambda: 3,
        memory_notice_delta=lambda since_rev: {"rev": 3, "text": "本地增量", "rebase": False},
    )
    group_view = SimpleNamespace(kind="group", local_manager=local_manager, isolated_manager=None)
    dm_view = SimpleNamespace(kind="dm", local_manager=local_manager, isolated_manager=None)

    def _view_for(key: str):
        return group_view if "group" in str(key) else dm_view

    ops = object.__new__(CeoFrontDoorRuntimeOps)
    ops._loop = SimpleNamespace(
        memory_scope_router=SimpleNamespace(view_for_session=_view_for),
        memory_manager=local_manager,
    )
    for session_key in ("ext:qq-official-1:group-a", "ext:qq-official-1:dm-a"):
        assert (
            ops._frontdoor_memory_notice_provider(
                since_rev=2,
                base_rev=2,
                initialized=True,
                session_key=session_key,
            )
            is None
        )


def test_router_lists_scopes_and_resolves_admin_scope(tmp_path, monkeypatch) -> None:
    router, local = _router(tmp_path, monkeypatch, entries=[_group_entry(), _dm_entry()])
    try:
        scopes = router.list_scopes()
        assert scopes[0]["kind"] == "local"
        group_scope = [item for item in scopes if item["kind"] == "group"]
        assert len(group_scope) == 1
        assert group_scope[0]["title"] == "测试群"
        key = group_scope[0]["scope"]
        assert router.manager_for_scope(key) is not None
        dm_scope = [item for item in scopes if item["kind"] == "dm"]
        assert len(dm_scope) == 1
        assert dm_scope[0]["title"] == "私聊"
        dm_key = dm_scope[0]["scope"]
        assert dm_key.startswith("dm-")
        assert router.manager_for_scope(dm_key) is not None
        assert router.manager_for_scope("missing-scope") is None
        assert (tmp_path / "memory" / GROUP_MEMORY_DIRNAME / key).is_dir()
        assert (tmp_path / "memory" / DM_MEMORY_DIRNAME / dm_key).is_dir()
    finally:
        router.close()
        local.close()


def test_group_memory_notice_uses_its_own_heading_and_cursor() -> None:
    clear_skill_roster_notice_stores()
    try:
        message, _ = deliver_for_scope(
            "session:ext:qq-official-1:group-a",
            [],
            now="2026-10-30T10:00:00+08:00",
            group_memory_provider=lambda **_: {
                "rev": 1,
                "from_rev": 0,
                "text": "- 群规则：只看周报",
                "rebase": False,
            },
        )
        assert message is not None
        assert GROUP_MEMORY_NOTICE_HEADING in message["content"]
        assert "只看周报" in message["content"]
        assert notice_context_for("session:ext:qq-official-1:group-a")["group_memory_cursor"]["rev"] == 1

        reset_memory_cursor("session:ext:qq-official-1:group-a")
        cursor = notice_context_for("session:ext:qq-official-1:group-a")["group_memory_cursor"]
        assert cursor == {"rev": 0, "base_rev": 0, "initialized": False}
    finally:
        clear_skill_roster_notice_stores()


class _FakeWritableManager:
    def __init__(self):
        self.calls = []

    async def enqueue_write_request(self, **kwargs):
        self.calls.append(dict(kwargs))
        return {"ok": True, "status": "queued", "request_id": "req-1"}


def _domain_view(*, private, kind: str, isolated: bool = False, domain_key: str = "", local=None):
    return SimpleNamespace(
        kind=kind,
        private_domain_key=domain_key or f"{kind}:scope",
        isolated_from_global=isolated,
        global_manager=local,
        manager_for_domain=lambda domain, create=False: private if domain == "private" else None,
    )


def test_memory_update_tool_queues_into_global_when_the_session_reads_global() -> None:
    from g3ku.agent.tools.memory_update import MemoryUpdateTool

    local = _FakeWritableManager()
    private = _FakeWritableManager()
    view = _domain_view(private=private, kind="session", local=local)
    tool = MemoryUpdateTool(manager=local)
    payload = asyncio.run(
        tool.execute(
            content="以后所有会话回复先给结论",
            __g3ku_runtime={"session_key": "web:test", "memory_view": view},
        )
    )
    result = json.loads(payload)
    assert result["status"] == "queued"
    assert result["memory_domain"] == "global"
    assert local.calls and not private.calls
    assert local.calls[0]["domain_key"] == "global"


def test_memory_update_tool_queues_into_the_private_domain_for_an_isolated_group() -> None:
    from g3ku.agent.tools.memory_update import MemoryUpdateTool

    local = _FakeWritableManager()
    group = _FakeWritableManager()
    view = _domain_view(private=group, kind="group", isolated=True)
    tool = MemoryUpdateTool(manager=local)
    payload = asyncio.run(
        tool.execute(
            content="记住这个群只讨论发布计划",
            __g3ku_runtime={"session_key": "ext:qq-official-1:group-a", "memory_view": view},
        )
    )
    result = json.loads(payload)
    assert result["status"] == "queued"
    assert result["memory_domain"] == "private"
    assert group.calls and not local.calls
    assert group.calls[0]["session_key"] == "ext:qq-official-1:group-a"
    assert group.calls[0]["domain_key"] == "group:scope"


def test_memory_update_tool_queues_into_the_private_domain_for_an_isolated_dm() -> None:
    from g3ku.agent.tools.memory_update import MemoryUpdateTool

    local = _FakeWritableManager()
    dm = _FakeWritableManager()
    view = _domain_view(private=dm, kind="dm", isolated=True)
    tool = MemoryUpdateTool(manager=local)
    payload = asyncio.run(
        tool.execute(
            content="记住这段私聊约定",
            __g3ku_runtime={"session_key": "ext:qq-official-1:dm-a", "memory_view": view},
        )
    )
    assert json.loads(payload)["status"] == "queued"
    assert dm.calls and not local.calls
    assert dm.calls[0]["session_key"] == "ext:qq-official-1:dm-a"


def test_memory_update_tool_falls_back_to_its_own_manager_without_a_view() -> None:
    from g3ku.agent.tools.memory_update import MemoryUpdateTool

    local = _FakeWritableManager()
    tool = MemoryUpdateTool(manager=local)
    payload = asyncio.run(tool.execute(content="记住甲", __g3ku_runtime={"session_key": "web:test"}))
    result = json.loads(payload)
    assert result["status"] == "queued"
    assert result["memory_domain"] == "global"
    assert local.calls[0]["memory_domain"] == "global"


def test_memory_update_tool_takes_optional_scope() -> None:
    from g3ku.agent.tools.memory_update import MemoryUpdateTool

    tool = MemoryUpdateTool(manager=_FakeWritableManager())
    assert tool.parameters["properties"]["scope"]["enum"] == ["global", "private"]
    assert tool.validate_params({"content": "记住甲"}) == []


def test_memory_note_tool_reads_through_the_scope_view() -> None:
    from g3ku.agent.tools.memory_note import MemoryNoteTool

    class _Local:
        def load_note(self, ref):
            return "本地"

    class _View:
        def read_note(self, ref):
            return f"域内:{ref}"

    tool = MemoryNoteTool(manager=_Local())
    assert tool._manager.load_note("x") == "本地"
    assert asyncio.run(tool.execute(ref="note_a", __g3ku_runtime={"memory_view": _View()})) == "域内:note_a"


def test_admin_memory_scopes_endpoint_lists_local_and_groups(monkeypatch) -> None:
    from main.api import admin_rest

    fake_router = SimpleNamespace(
        list_scopes=lambda: [
            {"scope": "", "kind": "local", "title": "本地记忆", "session_key": ""},
            {"scope": "grp-1", "kind": "group", "title": "测试群", "session_key": "ext:x:1"},
        ]
    )
    monkeypatch.setattr(admin_rest, "get_agent", lambda: SimpleNamespace(memory_scope_router=fake_router))
    payload = asyncio.run(admin_rest.get_memory_scopes())
    assert [item["kind"] for item in payload["items"]] == ["local", "group"]
    assert payload["items"][1]["scope"] == "grp-1"


def test_config_bundle_round_trips_isolated_memory(tmp_path) -> None:
    from g3ku.config import config_bundle
    from g3ku.security import get_bootstrap_security_service

    source = tmp_path / "source"
    (source / ".g3ku").mkdir(parents=True)
    (source / ".g3ku" / "config.json").write_text(
        json.dumps({"resources": {"statePath": ".g3ku/resources.state.json"}}),
        encoding="utf-8",
    )
    local = _manager(source)
    group = _manager(source / "memory" / "groups" / "grp-1")
    dm = _manager(source / "memory" / "dms" / "dm-1")
    try:
        local.memory_file.write_text("本地记忆\n", encoding="utf-8")
        group.memory_file.write_text("群记忆\n", encoding="utf-8")
        group.notes_dir.mkdir(parents=True, exist_ok=True)
        (group.notes_dir / "note_group1.md").write_text("群笔记\n", encoding="utf-8")
        dm.memory_file.write_text("私聊记忆\n", encoding="utf-8")
        dm.notes_dir.mkdir(parents=True, exist_ok=True)
        (dm.notes_dir / "note_dm1.md").write_text("私聊笔记\n", encoding="utf-8")
        service = get_bootstrap_security_service(source)
        service.setup_initial_realm(password="owner-password")
        archive = Path(
            config_bundle.export_bundle(
                source,
                password="bundle-password",
                use_project_password=False,
                scopes=("memory",),
            )["path"]
        )
    finally:
        dm.close()
        group.close()
        local.close()

    target = tmp_path / "target"
    (target / ".g3ku").mkdir(parents=True)
    (target / ".g3ku" / "config.json").write_text("{}", encoding="utf-8")
    result = config_bundle.import_bundle(
        target,
        archive_path=archive,
        password="bundle-password",
        scopes=("memory",),
    )
    assert result["memory_entry_count"] >= 5
    group_root = target / "memory" / "groups" / "grp-1" / "memory"
    assert (group_root / "MEMORY.md").read_text(encoding="utf-8").strip() == "群记忆"
    assert (group_root / "notes" / "note_group1.md").read_text(encoding="utf-8").strip() == "群笔记"
    dm_root = target / "memory" / "dms" / "dm-1" / "memory"
    assert (dm_root / "MEMORY.md").read_text(encoding="utf-8").strip() == "私聊记忆"
    assert (dm_root / "notes" / "note_dm1.md").read_text(encoding="utf-8").strip() == "私聊笔记"


LONG_GROUP_SCOPE = (
    "qq-official-1903529517_qq_group_E373126E86944E0642F5508C39AFEF9F-3a35c4f7"
)


def test_group_scope_name_accepts_generated_long_keys_and_rejects_unsafe() -> None:
    from g3ku.runtime.memory_scope_router import _group_key, group_scope_name_ok

    # 真实 QQ 群的作用域键 73 字符，远超表情包目录的 64 字符上限。
    assert len(LONG_GROUP_SCOPE) > 64
    assert group_scope_name_ok(LONG_GROUP_SCOPE)
    assert group_scope_name_ok(_group_key("qoder:p5-acceptance-group"))
    assert not group_scope_name_ok("")
    assert not group_scope_name_ok("..")
    assert not group_scope_name_ok(".hidden")
    assert not group_scope_name_ok("trailing.")
    assert not group_scope_name_ok(" padded")
    assert not group_scope_name_ok("bad:name")
    assert not group_scope_name_ok("x" * 129)
    assert not group_scope_name_ok("CON")


def test_group_scope_key_is_stable_across_devices_for_the_same_account_and_group() -> None:
    from g3ku.runtime.memory_scope_router import _group_key_for_entry

    same_account = SimpleNamespace(
        bridge_id="qq-official-1903529517",
        external_key="qq:group:48A6F16E277B61B66694A8C756371201",
        session_key="ext:other-device:local-transcript-hash",
    )
    original = SimpleNamespace(
        bridge_id="qq-official-1903529517",
        external_key="qq:group:48A6F16E277B61B66694A8C756371201",
        session_key="ext:qq-official-1903529517:first",
    )
    other_account = SimpleNamespace(
        bridge_id="qq-official-2000000000",
        external_key="qq:group:48A6F16E277B61B66694A8C756371201",
        session_key="ext:another-bot:first",
    )
    # 键只由 bridge_id + external_key 决定：同一账号同一群在任何设备上落到同一个目录。
    assert _group_key_for_entry(original, fallback="x") == _group_key_for_entry(same_account, fallback="y")
    # 不同桥账号是不同作用域，不因为群名相同就串记忆。
    assert _group_key_for_entry(original, fallback="x") != _group_key_for_entry(other_account, fallback="y")

    dm_original = SimpleNamespace(
        bridge_id="qq-official-1903529517",
        external_key="qq:c2c:peer",
        session_key="ext:device-a:dm",
    )
    dm_same_account = SimpleNamespace(
        bridge_id="qq-official-1903529517",
        external_key="qq:c2c:peer",
        session_key="ext:device-b:dm",
    )
    dm_other_account = SimpleNamespace(
        bridge_id="qq-official-2000000000",
        external_key="qq:c2c:peer",
        session_key="ext:device-c:dm",
    )
    assert _dm_key_for_entry(dm_original, fallback="x") == _dm_key_for_entry(dm_same_account, fallback="y")
    assert _dm_key_for_entry(dm_original, fallback="x") != _dm_key_for_entry(dm_other_account, fallback="y")
    assert _dm_key_for_entry(dm_original, fallback="x").startswith("dm-")


def test_router_discovers_imported_isolated_scopes_without_a_registry_entry(tmp_path, monkeypatch) -> None:
    imported = tmp_path / "memory" / GROUP_MEMORY_DIRNAME / LONG_GROUP_SCOPE / "memory"
    imported.mkdir(parents=True)
    (imported / "MEMORY.md").write_text("导入的群记忆\n", encoding="utf-8")
    hidden = tmp_path / "memory" / GROUP_MEMORY_DIRNAME / ".hidden" / "memory"
    hidden.mkdir(parents=True)
    imported_dm = tmp_path / "memory" / DM_MEMORY_DIRNAME / "dm-imported" / "memory"
    imported_dm.mkdir(parents=True)
    (imported_dm / "MEMORY.md").write_text("导入的私聊记忆\n", encoding="utf-8")

    router, local = _router(tmp_path, monkeypatch, entries=[])
    try:
        scopes = router.list_scopes()
        discovered = [item for item in scopes if item["scope"] == LONG_GROUP_SCOPE]
        assert len(discovered) == 1
        assert discovered[0]["kind"] == "group"
        assert discovered[0]["session_key"] == ""
        discovered_dm = [item for item in scopes if item["scope"] == "dm-imported"]
        assert len(discovered_dm) == 1
        assert discovered_dm[0]["kind"] == "dm"
        assert all(item["scope"] != ".hidden" for item in scopes)
        manager = router.manager_for_scope(LONG_GROUP_SCOPE)
        assert manager is not None
        assert manager.snapshot_text().strip() == "导入的群记忆"
        dm_manager = router.manager_for_scope("dm-imported")
        assert dm_manager is not None
        assert dm_manager.snapshot_text().strip() == "导入的私聊记忆"
        assert router.manager_for_scope("../escape") is None
    finally:
        router.close()
        local.close()


def test_config_bundle_round_trips_a_long_group_scope_name(tmp_path) -> None:
    import sqlite3

    from g3ku.config import config_bundle
    from g3ku.security import get_bootstrap_security_service

    source = tmp_path / "source"
    (source / ".g3ku").mkdir(parents=True)
    (source / ".g3ku" / "config.json").write_text(
        json.dumps({"resources": {"statePath": ".g3ku/resources.state.json"}}),
        encoding="utf-8",
    )
    local_mem = source / "memory"
    local_mem.mkdir()
    (local_mem / "MEMORY.md").write_text("本地记忆\n", encoding="utf-8")
    with sqlite3.connect(local_mem / "memory_state.sqlite3") as conn:
        conn.execute("CREATE TABLE memories (memory_id TEXT PRIMARY KEY, memory_body TEXT)")
        conn.execute("INSERT INTO memories VALUES ('local-1', 'local body')")
    group_mem = local_mem / "groups" / LONG_GROUP_SCOPE / "memory"
    group_mem.mkdir(parents=True)
    (group_mem / "MEMORY.md").write_text("长名群记忆\n", encoding="utf-8")
    with sqlite3.connect(group_mem / "memory_state.sqlite3") as conn:
        conn.execute("CREATE TABLE memories (memory_id TEXT PRIMARY KEY, memory_body TEXT)")
        conn.execute("INSERT INTO memories VALUES ('group-1', 'long group body')")
    get_bootstrap_security_service(source).setup_initial_realm(password="owner-password")

    archive = Path(
        config_bundle.export_bundle(
            source,
            password="bundle-password",
            use_project_password=False,
            scopes=("memory",),
        )["path"]
    )

    target = tmp_path / "target"
    (target / ".g3ku").mkdir(parents=True)
    (target / ".g3ku" / "config.json").write_text("{}", encoding="utf-8")
    config_bundle.import_bundle(
        target,
        archive_path=archive,
        password="bundle-password",
        scopes=("memory",),
    )
    restored = target / "memory" / "groups" / LONG_GROUP_SCOPE / "memory"
    assert (restored / "MEMORY.md").read_text(encoding="utf-8").strip() == "长名群记忆"
    with sqlite3.connect(restored / "memory_state.sqlite3") as conn:
        assert conn.execute("SELECT memory_body FROM memories").fetchall() == [("long group body",)]


def test_memory_bundle_import_keeps_target_only_group_scopes(tmp_path) -> None:
    import sqlite3

    from g3ku.config import config_bundle
    from g3ku.security import get_bootstrap_security_service

    source = tmp_path / "source"
    (source / ".g3ku").mkdir(parents=True)
    (source / ".g3ku" / "config.json").write_text("{}", encoding="utf-8")
    local_mem = source / "memory"
    local_mem.mkdir()
    (local_mem / "MEMORY.md").write_text("本地记忆\n", encoding="utf-8")
    with sqlite3.connect(local_mem / "memory_state.sqlite3") as conn:
        conn.execute("CREATE TABLE memories (memory_id TEXT PRIMARY KEY)")
    get_bootstrap_security_service(source).setup_initial_realm(password="owner-password")

    target = tmp_path / "target"
    (target / ".g3ku").mkdir(parents=True)
    (target / ".g3ku" / "config.json").write_text("{}", encoding="utf-8")
    extra = target / "memory" / "groups" / "target-only-group" / "memory"
    extra.mkdir(parents=True)
    (extra / "MEMORY.md").write_text("目标机独有群记忆\n", encoding="utf-8")

    archive = Path(
        config_bundle.export_bundle(
            source,
            password="bundle-password",
            use_project_password=False,
            scopes=("memory",),
        )["path"]
    )
    config_bundle.import_bundle(
        target,
        archive_path=archive,
        password="bundle-password",
        scopes=("memory",),
    )
    # 导入只覆盖包内同名的群作用域；包外群目录保留（与本地记忆面同一语义）。
    assert (extra / "MEMORY.md").read_text(encoding="utf-8").strip() == "目标机独有群记忆"


def test_disk_discovered_session_and_task_domain_keys_resolve_to_their_own_directory(tmp_path, monkeypatch) -> None:
    """磁盘发现的域键带目录名本身；读道不得把它当会话键/任务 id 再派生一次。"""
    session_key = "ext:qq-official-1:dm-a"
    session_scope = _session_domain_key(session_key)
    task_id = "task-abc123"
    task_scope = _task_domain_key(task_id)
    session_root = tmp_path / "memory" / SESSION_MEMORY_DIRNAME / session_scope
    task_root = tmp_path / "memory" / TASK_MEMORY_DIRNAME / task_scope
    for root in (session_root, task_root):
        (root / "memory").mkdir(parents=True)

    router, local = _router(tmp_path, monkeypatch, entries=[])
    opened: list[object] = []
    try:
        domain_keys = {item["domain_key"] for item in router.list_domains()}
        assert f"session:{session_scope}" in domain_keys
        assert f"task:{task_scope}" in domain_keys

        for kind, scope, root in (
            ("session", session_scope, session_root),
            ("task", task_scope, task_root),
        ):
            manager = router.manager_for_domain(f"{kind}:{scope}", read_only=True)
            assert manager is not None, f"{kind}:{scope} 必须解析到磁盘上已有的域"
            opened.append(manager)
            assert Path(manager.workspace) == root
            assert manager.scope_kind == kind

        # 会话键 / 任务 id 写法仍解析到同一个目录，不受目录名写法影响。
        for domain_key, root in (
            (f"session:{session_key}", session_root),
            (f"task:{task_id}", task_root),
        ):
            manager = router.manager_for_domain(domain_key, read_only=True)
            assert manager is not None
            opened.append(manager)
            assert Path(manager.workspace) == root

        # 读侧不建域：没落盘的会话键依旧拿不到 manager。
        assert router.manager_for_domain("session:web:ceo-unknown", read_only=True) is None
        assert sorted(path.name for path in (tmp_path / "memory" / SESSION_MEMORY_DIRNAME).iterdir()) == [
            session_scope
        ]
    finally:
        for manager in opened:
            close = getattr(manager, "close", None)
            if callable(close):
                close()
        router.close()
        local.close()


def test_disk_discovered_session_domain_carries_its_session_name(tmp_path, monkeypatch) -> None:
    """目录名读不出出处：注册表里认得这个会话时，域行要带回会话键与会话名。"""
    session_key = "ext:qq-official-1:dm-a"
    entry = SimpleNamespace(
        bridge_id="qq-official-1",
        external_key="dm-a",
        session_key=session_key,
        title="小N",
        chat_type="dm",
        trust="owner",
    )
    session_scope = _session_domain_key(session_key)
    (tmp_path / "memory" / SESSION_MEMORY_DIRNAME / session_scope / "memory").mkdir(parents=True)

    router, local = _router(tmp_path, monkeypatch, entries=[entry])
    try:
        domains = {item["domain_key"]: item for item in router.list_domains()}
        row = domains[f"session:{session_scope}"]
        assert row["session_key"] == session_key
        assert row["title"] == "小N"
        assert row["exists"] is True
    finally:
        router.close()
        local.close()


def test_disk_discovered_task_domain_is_not_listed_twice(tmp_path, monkeypatch) -> None:
    task_id = "task-abc123"
    task_scope = _task_domain_key(task_id)
    (tmp_path / "memory" / TASK_MEMORY_DIRNAME / task_scope / "memory").mkdir(parents=True)

    router, local = _router(tmp_path, monkeypatch, entries=[])
    try:
        rows = [item for item in router.list_domains(task_ids=[task_id]) if item["kind"] == "task"]
        assert [item["domain_key"] for item in rows] == [f"task:{task_id}"]
        assert rows[0]["task_id"] == task_id
    finally:
        router.close()
        local.close()
