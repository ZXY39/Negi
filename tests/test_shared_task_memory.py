"""Task nodes share their origin's private store, including during upgrades."""

from __future__ import annotations

import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from g3ku.agent.legacy_task_memory import migrate_task_memory
from g3ku.agent.memory_agent_runtime import MemoryBatch, MemoryManager, MemoryQueueRequest
from g3ku.agent.tools.memory_update import MemoryUpdateTool
from g3ku.config import config_bundle as bundle
from g3ku.config.schema import MemoryToolsConfig
from g3ku.runtime import memory_scope_router, memory_sync_settings
from g3ku.runtime.bootstrap_bridge import RuntimeBootstrapBridge
from g3ku.runtime.memory_scope_router import MemoryScopeRouter, _task_domain_key
from g3ku.security import get_bootstrap_security_service

KEY = "web:origin"


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("G3KU_DATA_DIR", raising=False)
    monkeypatch.setattr(MemoryManager, "start", lambda self: None)
    monkeypatch.setattr(memory_scope_router, "_ACTIVE_ROUTER", None)
    monkeypatch.setattr(
        memory_sync_settings, "_store_path", lambda: tmp_path / "data/memory/local-sync.json"
    )
    cfg = MemoryToolsConfig()
    local = MemoryManager(tmp_path, cfg)
    router = MemoryScopeRouter(workspace=tmp_path, local_manager=local, config=cfg)
    memory_scope_router.set_active_memory_scope_router(router)
    yield tmp_path, router, cfg
    router.close()
    local.close()


def remember(manager, text, note=""):
    if note:
        path = manager.notes_dir / f"{note}.md"
        path.write_text(f"# Heading\n{text}", encoding="utf-8")
        manager._initialize_note_meta()
        manager._initialize_note_sections()
    row = manager._memory_repo.create_memory(
        memory_body=text,
        minimal_memory=text,
        source="user",
        from_user=True,
        now_iso=manager._now_iso(),
        note_ref=note,
    )
    manager._rebuild_memory_snapshot_from_sqlite()
    return row["memory_id"]


def seed_task(root, cfg, task_id="job", key=KEY):
    db = bundle._runtime_store_path(root)
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS tasks(task_id TEXT PRIMARY KEY, session_id TEXT)")
        conn.execute("INSERT INTO tasks VALUES (?,?)", (task_id, key))
    return MemoryManager(
        root / "memory/tasks" / _task_domain_key(task_id),
        cfg,
        scope_kind="task",
        persona_enabled=False,
    )


def test_shared_store_on_concurrent_first_writes(setup):
    root, router, _ = setup

    def writer(number):
        return router.view_for_session(KEY, task_id=str(number)).manager_for_domain(
            "private", create=True
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        writers = list(pool.map(writer, range(16)))
    assert all(manager is router.view_for_session(KEY).private_manager for manager in writers)
    assert not (root / "memory/tasks").exists()


@pytest.mark.parametrize("isolated", [True, False])
async def test_task_writes_are_readable_by_session_and_sibling_only(setup, isolated):
    root, router, _ = setup
    memory_sync_settings.set_session_mode(KEY, "disabled" if isolated else "enabled")
    local = router.local_manager
    view = router.view_for_session(KEY, task_id="t1")
    runtime = {"session_key": KEY, "task_id": "t1", "node_id": "root", "memory_view": view}
    tool = MemoryUpdateTool(manager=local)
    result = json.loads(
        await tool.execute(content="remember this", scope="private", __g3ku_runtime=runtime)
    )
    assert result["domain_key"] == f"session:{KEY}"
    manager = router.view_for_session(KEY).private_manager
    (item,) = manager._read_queue_requests()
    assert item.task_id == "t1" and item.node_id == "root"
    remember(manager, "task-specific fact", "note_shared")
    for task in ("", "t1", "t2"):
        reader = router.view_for_session(KEY, task_id=task)
        assert reader.snapshot_text().count("task-specific fact") == 1
        assert "task-specific fact" in reader.read_note("note_shared")
        assert reader.readable_managers() == ([manager] if isolated else [manager, local])
    assert (
        "task-specific fact"
        not in router.view_for_session("web:other", task_id="t3").snapshot_text()
    )
    if not isolated:
        await tool.execute(content="choose a store", __g3ku_runtime=runtime)
        choices = local._memory_batch_domains(
            MemoryBatch(op="write", items=local._read_queue_requests())
        )
        assert [row["domain_key"] for row in choices] == ["global", f"session:{KEY}"]
    assert not (root / "memory/tasks").exists()


def test_boot_merges_row_and_note_conflicts_queue_and_parked_requests_once(setup):
    root, router, cfg = setup
    target = router.view_for_session(KEY).session_domain_manager(create=True)
    collision = remember(target, "existing fact", "note_common")
    legacy = seed_task(root, cfg)
    remember(legacy, "from task", "note_common")
    with closing(legacy._memory_repo._connect()) as conn, conn:
        conn.execute("UPDATE memories SET memory_id = ?", (collision,))
    retired = remember(legacy, "retired fact")
    legacy._memory_repo.retire_memories(
        [retired], retired_at=legacy._now_iso(), keywords={retired: "tag"}
    )
    row = MemoryQueueRequest(
        op="write",
        decision_source="user",
        payload_text="pending",
        created_at=legacy._now_iso(),
        request_id="queued",
        session_key=KEY,
        task_id="job",
        node_id="n",
        domain_key="task:job",
        consolidation_memory_ids=[collision],
        status="processing",
    )
    legacy._write_queue_requests([row])
    legacy._write_failed_records(
        [
            {
                "failed_id": "f",
                "status": "parked",
                "request_ids": ["parked"],
                "items": [dict(asdict(row), request_id="parked")],
            }
        ]
    )
    original = legacy.workspace
    loop = SimpleNamespace(workspace=root, _memory_manager_cls=MemoryManager)
    RuntimeBootstrapBridge(loop).init_memory_runtime(cfg)
    try:
        shared = loop.memory_scope_router.view_for_session(KEY, task_id="other").private_manager
        rows = shared._memory_repo.list_memories()
        assert len(rows) == 3
        assert shared.memory_row(retired)["retrieval_keyword"] == "tag"
        new = next(item for item in rows if item["memory_body"] == "from task")
        assert new["memory_id"] != collision and new["note_ref"] != "note_common"
        assert "from task" in shared.load_note(new["note_ref"])
        assert "existing fact" in shared.load_note("note_common")
        assert shared._memory_repo.list_note_sections("ordinary:" + new["note_ref"])
        assert "from task" in shared.snapshot_text() and "existing fact" in shared.snapshot_text()
        (pending,) = shared._read_queue_requests()
        assert pending.domain_key == f"session:{KEY}" and pending.task_id == "job"
        assert pending.status == "pending" and pending.consolidation_memory_ids == [
            new["memory_id"]
        ]
        (parked,) = shared._read_failed_records()
        assert parked["items"][0]["write_scope"] == "private"
        assert parked["items"][0]["domain_key"] == f"session:{KEY}"
        assert not original.exists()
        backup = next((root / "memory/legacy-tasks").iterdir())
        assert (backup / "memory/memory_state.sqlite3").is_file()
        assert migrate_task_memory(router, cfg) == 0
        shutil.copytree(backup, original)
        assert migrate_task_memory(router, cfg) == 1
        assert len(shared._memory_repo.list_memories()) == 3
        assert len(shared._read_queue_requests()) == len(shared._read_failed_records()) == 1
    finally:
        loop.memory_scope_router.close()
        loop.memory_manager.close()


@pytest.mark.parametrize("scopes", [("memory",), ("sessions",), ("sessions", "memory")])
def test_legacy_bundle_restores_task_memory_into_its_session_after_restart(setup, scopes):
    root, _, cfg = setup
    legacy = seed_task(root, cfg)
    remember(legacy, "restored task")
    key = "temporary-password"
    get_bootstrap_security_service(root).setup_initial_realm(password=key)
    archive = bundle.export_bundle(
        root,
        scopes=scopes,
        session_selection=[KEY] if "sessions" in scopes else [],
        use_project_password=False,
        password=key,
    )
    dest = root / "restore"
    dest.mkdir()
    bundle.import_bundle(dest, archive_path=archive["path"], password=key, scopes=scopes)
    assert not bundle._runtime_store_path(dest).exists()
    router = MemoryScopeRouter(workspace=dest, local_manager=MemoryManager(dest, cfg), config=cfg)
    try:
        assert migrate_task_memory(router, cfg, project_root=dest) == 1
        assert "restored task" in router.view_for_session(KEY).snapshot_text()
        assert not any((dest / "memory/tasks").iterdir())
        assert not any(row["kind"] == "task" for row in router.list_domains())
    finally:
        router.close()
        router.local_manager.close()


def test_unknown_owner_remains_offline_and_intact(setup):
    root, router, cfg = setup
    legacy = MemoryManager(
        root / "memory/tasks/unknown", cfg, scope_kind="task", persona_enabled=False
    )
    remember(legacy, "do not share")
    assert migrate_task_memory(router, cfg) == 0
    assert legacy.memory_file.is_file()
    assert not (root / "memory/sessions").exists()
    assert "do not share" not in router.view_for_session(KEY).snapshot_text()


@pytest.mark.parametrize(
    ("chat_type", "trust", "expected"),
    [
        ("group", "third_party_group", "group"),
        ("dm", "third_party_dm", "dm"),
        ("dm", "owner", "session"),
    ],
)
def test_channel_tasks_use_live_session_identity_and_migrate_from_memory_only_bundle(
    setup, monkeypatch, chat_type, trust, expected
):
    from g3ku.runtime import external_sessions

    root, router, cfg = setup
    key = "ext:channel:peer"
    entry = dict(
        bridge_id="channel", session_key=key, external_key="peer", chat_type=chat_type, trust=trust
    )
    registry = root / bundle.EXTERNAL_SESSION_REGISTRY_REL
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(json.dumps({"sessions": {key: entry}}), encoding="utf8")
    fake = SimpleNamespace(get_by_session_key=lambda _: SimpleNamespace(**entry))
    monkeypatch.setattr(external_sessions, "get_external_session_registry", lambda: fake)
    legacy = seed_task(root, cfg, key=key)
    remember(legacy, "old channel task")
    writer = router.view_for_session(key, task_id="task")
    assert writer.private_kind == expected
    assert (
        writer.manager_for_domain("private", create=True)
        is router.view_for_session(key).private_manager
    )
    password = "temporary-password"
    get_bootstrap_security_service(root).setup_initial_realm(password=password)
    archive = bundle.export_bundle(
        root, scopes=("memory",), use_project_password=False, password=password
    )
    dest = root / "dest"
    dest.mkdir()
    bundle.import_bundle(dest, archive_path=archive["path"], password=password, scopes=("memory",))
    assert not (dest / bundle.EXTERNAL_SESSION_REGISTRY_REL).exists()
    restored = MemoryScopeRouter(workspace=dest, local_manager=MemoryManager(dest, cfg), config=cfg)
    try:
        assert migrate_task_memory(restored, cfg, project_root=dest) == 1
        session = restored.view_for_session(key)
        assert session.private_domain_key == writer.private_domain_key
        assert "old channel task" in session.snapshot_text()
        assert "old channel task" not in restored.view_for_session("web:another").snapshot_text()
    finally:
        restored.close()
        restored.local_manager.close()


def test_task_without_session_has_no_global_fallback(setup):
    _, router, _ = setup
    remember(router.local_manager, "private operator fact")
    view = router.view_for_session("", task_id="missing")
    assert view.readable_managers() == []
    assert view.manager_for_domain("private", create=True) is None
    assert view.manager_for_domain("global", create=True) is None
    assert view.snapshot_text() == ""


def test_busy_legacy_store_is_preserved_until_retry(setup):
    from g3ku.agent.file_locks import _release_file_lock

    root, router, cfg = setup
    legacy = seed_task(root, cfg)
    remember(legacy, "deferred")
    lock = legacy._try_acquire_memory_worker_lease()
    try:
        assert migrate_task_memory(router, cfg) == 0
        assert legacy.memory_file.exists()
        assert "deferred" not in router.view_for_session(KEY).snapshot_text()
    finally:
        _release_file_lock(lock)
    assert migrate_task_memory(router, cfg) == 1
    assert "deferred" in router.view_for_session(KEY).snapshot_text()


def test_conflicting_origin_marker_never_exposes_task_facts(setup):
    root, router, cfg = setup
    legacy = seed_task(root, cfg)
    remember(legacy, "ambiguous owner")
    (legacy.mem_dir / bundle.TASK_ORIGIN_NAME).write_text(
        json.dumps({"session_key": "web:different"}), encoding="utf8"
    )
    assert migrate_task_memory(router, cfg) == 0
    with pytest.raises(ValueError, match="bundle_memory_unreadable"):
        bundle._task_memory_owners(root)
    for key in (KEY, "web:different"):
        assert "ambiguous owner" not in router.view_for_session(key).snapshot_text()
    assert legacy.memory_file.exists()
