"""Round-trip private memory across workspaces with separate data roots."""

from __future__ import annotations

import base64
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from g3ku.config import config_bundle as bundle
from g3ku.deployment import data_root
from g3ku.runtime import memory_sync_settings as settings
from g3ku.runtime.memory_scope_router import (
    _dm_key,
    _group_key,
    _session_domain_key,
    _task_domain_key,
)
from g3ku.security import get_bootstrap_security_service

LOCAL = "web:ceo-test"
OTHER = "web:ceo-other"
OWNER = "ext:bridge:owner"
GROUP = "ext:bridge:group"
DM = "ext:bridge:dm"
PASSWORD = "temp-bundle-pass"


@pytest.fixture(autouse=True)
def roots(monkeypatch):
    monkeypatch.delenv(data_root.DATA_DIR_ENV, raising=False)


def workspace(path):
    (path / ".g3ku").mkdir(parents=True)
    (path / ".g3ku/config.json").write_text(
        json.dumps({"agents": {"defaults": {"workspace": "work"}}}), encoding="utf-8"
    )
    (path / ".g3ku/data-root.json").write_text(
        json.dumps({"data_dir": str(path / "data")}), encoding="utf-8"
    )
    return path


def seed_store(folder, label):
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "memory_state.sqlite3")) as db, db:
        db.execute("CREATE TABLE memories (body TEXT)")
        db.execute("INSERT INTO memories VALUES (?)", (label,))
    (folder / "MEMORY.md").write_text(label, encoding="utf-8")
    (folder / "dream_state.json").write_text('{"last_seen_revision": 7}', encoding="utf-8")
    for name in ("index", "notes"):
        (folder / name).mkdir()
        (folder / name / "note_test.md").write_text(label, encoding="utf-8")
    for name in ("queue.jsonl", "failed.jsonl", "ops.jsonl", "review_state.json"):
        (folder / name).write_text("runtime only", encoding="utf-8")


DOMAINS = {
    LOCAL: f"sessions/{_session_domain_key(LOCAL)}",
    OTHER: f"sessions/{_session_domain_key(OTHER)}",
    OWNER: f"sessions/{_session_domain_key(OWNER)}",
    DM: f"dms/{_dm_key('bridge:qq:c2c:third')}",
    GROUP: f"groups/{_group_key('bridge:qq:group:room')}",
    "task-a": f"tasks/{_task_domain_key('task-a')}",
    "task-b": f"tasks/{_task_domain_key('task-b')}",
    "orphan": f"tasks/{_task_domain_key('orphan')}",
}


def export(source, scopes, selection=(LOCAL, OWNER)):
    get_bootstrap_security_service(source).setup_initial_realm(password=PASSWORD)
    return Path(
        bundle.export_bundle(
            source,
            password=PASSWORD,
            use_project_password=False,
            scopes=scopes,
            session_selection=selection if "sessions" in scopes else [],
        )["path"]
    )


@pytest.fixture
def source(tmp_path):
    path = workspace(tmp_path / "source")
    memory = path / "work/memory"
    seed_store(memory, "global")
    for label, name in DOMAINS.items():
        seed_store(memory / name / "memory", label)
    registry = path / "work" / bundle.EXTERNAL_SESSION_REGISTRY_REL
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                "sessions": {
                    OWNER: {
                        "bridge_id": "bridge",
                        "external_key": "qq:c2c:operator",
                        "chat_type": "dm",
                        "trust": "owner",
                    },
                    DM: {
                        "bridge_id": "bridge",
                        "external_key": "qq:c2c:third",
                        "chat_type": "dm",
                        "trust": "third_party_dm",
                    },
                    GROUP: {
                        "bridge_id": "bridge",
                        "external_key": "qq:group:room",
                        "chat_type": "group",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    for key in (LOCAL, OTHER):
        transcript = bundle._session_transcript_path(path, key)
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(
            json.dumps({"_type": "metadata", "key": key}) + "\n", encoding="utf-8"
        )
    store = bundle._runtime_store_path(path)
    store.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store)) as db, db:
        db.execute("CREATE TABLE tasks(task_id TEXT, session_id TEXT)")
        db.executemany("INSERT INTO tasks VALUES (?, ?)", [("task-a", LOCAL), ("task-b", OTHER)])
    settings.restore_session_modes(
        path / "data/memory/local-sync.json",
        {
            LOCAL: "disabled",
            OWNER: "disabled",
            DM: "enabled",
        },
    )
    return path


@pytest.mark.parametrize(
    ("packed", "selected"),
    [
        (("memory",), ("memory",)),
        (("sessions",), ("sessions",)),
        (("memory", "sessions"), ("memory",)),
        (("memory", "sessions"), ("sessions",)),
        (("memory", "sessions"), ("memory", "sessions")),
    ],
)
def test_private_domains_round_trip(source, tmp_path, packed, selected):
    archive = export(source, packed)
    target = workspace(tmp_path / "target")
    sync = target / "data/memory/local-sync.json"
    settings.restore_session_modes(
        sync, {"web:target": "disabled", OTHER: "disabled", LOCAL: "enabled"}
    )
    result = bundle.import_bundle(target, archive_path=archive, password=PASSWORD, scopes=selected)
    assert "sessions_error" not in result
    memory = target / "work/memory"
    everything = "memory" in selected
    with_sessions = "sessions" in selected
    assert (memory / "memory_state.sqlite3").exists() == everything
    assert bundle._session_transcript_path(target, LOCAL).is_file() == with_sessions
    assert not bundle._session_transcript_path(target, OTHER).exists()
    assert not bundle._runtime_store_path(target).exists()
    assert not (memory / "local-sync.json").exists()
    assert settings.read_session_modes(sync) == {
        "web:target": "disabled",
        LOCAL: "disabled",
        OWNER: "disabled",
        **({DM: "enabled"} if everything else {OTHER: "disabled"}),
    }
    for label, name in DOMAINS.items():
        folder = memory / name / "memory"
        if not everything and label not in (LOCAL, OWNER, "task-a"):
            assert not folder.exists()
            continue
        assert (folder / "MEMORY.md").read_text(encoding="utf-8") == label
        for dirname in ("notes", "index"):
            assert (folder / dirname / "note_test.md").read_text(encoding="utf-8") == label
        assert (folder / "dream_state.json").is_file()
        assert not (folder / "review_state.json").exists()
        assert not list(folder.glob("*.jsonl"))
        with closing(sqlite3.connect(folder / "memory_state.sqlite3")) as db:
            assert db.execute("SELECT body FROM memories").fetchall() == [(label,)]
    if len(packed) == 2:
        payload = bundle._decrypt_payload(bundle._read_envelope(archive), PASSWORD)
        assert payload["shared_memory_entries"]
        assert len(result["entries"]) == len(set(result["entries"]))


def test_session_reexport_keeps_related_task_without_task_history(source, tmp_path):
    first = export(source, ("sessions",))
    middle = workspace(tmp_path / "middle")
    bundle.import_bundle(middle, archive_path=first, password=PASSWORD, scopes=("sessions",))
    inventory = bundle.session_inventory(middle, [LOCAL, OWNER])
    assert inventory[0]["files"] == 12  # 1 transcript, 5 session files, 5 task files, task owner
    assert inventory[1]["domain_key"] == "session:" + _session_domain_key(OWNER)
    second = export(middle, ("sessions",), (LOCAL,))
    target = workspace(tmp_path / "target")
    bundle.import_bundle(target, archive_path=second, password=PASSWORD, scopes=("sessions",))
    assert (target / "work/memory" / DOMAINS["task-a"] / "memory/MEMORY.md").is_file()
    assert not (target / "work/memory" / DOMAINS[OWNER]).exists()
    assert settings.read_session_modes(target / "data/memory/local-sync.json") == {
        LOCAL: "disabled"
    }


def test_legacy_session_manifest_leaves_target_switch_alone(source, tmp_path, monkeypatch):
    archive = export(source, ("sessions",), (LOCAL,))
    payload = bundle._decrypt_payload(bundle._read_envelope(archive), PASSWORD)
    entries = payload["entries"]
    key = next(key for key in entries if key.endswith("/session.json"))
    manifest = json.loads(base64.b64decode(entries[key]))
    del manifest["memory_sync_mode"]
    entries[key] = bundle._encode_json(manifest)
    monkeypatch.setattr(bundle, "_decrypt_payload", lambda *args, **kwargs: payload)
    with pytest.raises(ValueError, match="missing session memory mode"):
        bundle.import_bundle(
            tmp_path / "incomplete", archive_path=archive, password=PASSWORD, scopes=("sessions",)
        )
    monkeypatch.setattr(
        bundle, "_read_envelope", lambda path: {"version": 8, "scopes": ["sessions"]}
    )
    target = workspace(tmp_path / "target")
    sync = target / "data/memory/local-sync.json"
    settings.restore_session_modes(sync, {LOCAL: "enabled"})
    bundle.import_bundle(target, archive_path=archive, password=PASSWORD, scopes=("sessions",))
    assert settings.read_session_modes(sync) == {LOCAL: "enabled"}


def test_session_import_rolls_back_isolation_and_private_store(source, tmp_path, monkeypatch):
    archive = export(source, ("sessions",))
    target = workspace(tmp_path / "target")
    sync = target / "data/memory/local-sync.json"
    settings.restore_session_modes(sync, {LOCAL: "enabled"})
    restore = settings.restore_session_modes

    def fail_after_merge(path, modes):
        restore(path, modes)
        raise OSError("simulated failure")

    monkeypatch.setattr(settings, "restore_session_modes", fail_after_merge)
    with pytest.raises(OSError, match="simulated failure"):
        bundle.import_bundle(target, archive_path=archive, password=PASSWORD, scopes=("sessions",))
    assert settings.read_session_modes(sync) == {LOCAL: "enabled"}
    assert not (target / "work/memory" / DOMAINS[LOCAL] / "memory/memory_state.sqlite3").exists()


def test_private_only_store_with_custom_documents_and_inherited_mode(tmp_path):
    source = workspace(tmp_path / "source")
    target = workspace(tmp_path / "target")
    for root, name in ((source, "source"), (target, "target")):
        manifest = root / "work/tools/memory_runtime/resource.yaml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            "schema_version: 1\nkind: tool\nname: memory_runtime\nsettings:\n"
            f"  document:\n    memory_file: memory/{name}.md\n    notes_dir: memory/{name}-notes\n",
            encoding="utf-8",
        )
    folder = source / "work/memory" / DOMAINS[LOCAL] / "memory"
    seed_store(folder, LOCAL)
    (folder / "notes").rename(folder / "source-notes")
    (folder / "MEMORY.md").rename(folder / "source.md")
    transcript = bundle._session_transcript_path(source, LOCAL)
    transcript.parent.mkdir()
    transcript.write_text(json.dumps({"_type": "metadata", "key": LOCAL}) + "\n", encoding="utf-8")
    sync = target / "data/memory/local-sync.json"
    settings.restore_session_modes(sync, {LOCAL: "disabled", OTHER: "disabled"})
    archive = export(source, ("memory",))
    bundle.import_bundle(target, archive_path=archive, password=PASSWORD, scopes=("memory",))
    restored = target / "work/memory" / DOMAINS[LOCAL] / "memory"
    assert (restored / "target.md").read_text(encoding="utf-8") == LOCAL
    assert (restored / "target-notes/note_test.md").read_text(encoding="utf-8") == LOCAL
    assert settings.read_session_modes(sync) == {OTHER: "disabled"}


def test_inconsistent_scopes_rejected_before_import(source, tmp_path, monkeypatch):
    archive = export(source, ("memory", "sessions"))
    payload = bundle._decrypt_payload(bundle._read_envelope(archive), PASSWORD)
    entries = payload["entries"]
    key = bundle.MEMORY_SYNC_KEY
    modes = json.loads(base64.b64decode(entries[key]))
    modes["sessions"][LOCAL] = settings.MODE_ENABLED
    entries[key] = bundle._encode_json(modes)
    monkeypatch.setattr(bundle, "_decrypt_payload", lambda *args, **kwargs: payload)
    target = workspace(tmp_path / "target")
    with pytest.raises(ValueError, match="inconsistent memory local-sync"):
        bundle.import_bundle(
            target, archive_path=archive, password=PASSWORD, scopes=("memory", "sessions")
        )
    assert not (target / "work/memory").exists()
    assert not (target / "data/memory/local-sync.json").exists()


def test_memory_can_migrate_isolation_before_the_first_store(tmp_path):
    source = workspace(tmp_path / "source")
    target = workspace(tmp_path / "target")
    settings.restore_session_modes(source / "data/memory/local-sync.json", {LOCAL: "disabled"})
    archive = export(source, ("memory",))
    bundle.import_bundle(target, archive_path=archive, password=PASSWORD, scopes=("memory",))
    assert settings.read_session_modes(target / "data/memory/local-sync.json") == {
        LOCAL: "disabled"
    }
    assert not (target / "work/memory").exists()


@pytest.mark.parametrize("scopes", [("memory",), ("sessions",)])
def test_unreadable_task_memory_aborts_export(source, scopes):
    store = source / "work/memory" / DOMAINS["task-a"] / "memory/memory_state.sqlite3"
    store.write_bytes(b"unreadable snapshot")
    with pytest.raises(ValueError, match="bundle_memory_unreadable"):
        export(source, scopes)
    assert not (source / bundle.BUNDLE_OUTPUT_DIR).exists()
