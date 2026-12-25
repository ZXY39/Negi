"""Fold old task stores into session stores before the memory workers start.

A source directory stays intact until the destination is usable. The source is
then archived outside the live domain tree. Replaying a partially copied source
must neither overwrite a note nor enqueue the same request twice.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import ExitStack, closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

from loguru import logger

from g3ku.agent.file_locks import _release_file_lock, _try_acquire_file_lock
from g3ku.agent.memory_agent_runtime import MemoryManager
from g3ku.runtime.memory_scope_router import (
    TASK_MEMORY_DIRNAME,
    MemoryScopeRouter,
    _session_domain_key,
    group_scope_name_ok,
)
from g3ku.runtime.session_keys import is_channel_session_key


def _checked(base: Path, child: Path) -> Path:
    if child.is_symlink() or not child.resolve().is_relative_to(base.resolve()):
        raise ValueError("legacy memory path outside its domain")
    return child


def _lock(stack: ExitStack, path: Path) -> None:
    lease = _try_acquire_file_lock(path)
    if lease is None:
        raise BlockingIOError("memory worker is busy")
    stack.callback(_release_file_lock, lease)


def _notes(source: MemoryManager, target: MemoryManager):
    refs = {}
    files = {}
    for kind, folder, dest in (
        ("ordinary", source.notes_dir, target.notes_dir),
        ("category", source.index_dir, target.index_dir),
    ):
        for path in sorted(folder.glob("*.md")):
            data = _checked(folder, path).read_bytes()
            name = path.stem
            for attempt in range(100):
                output = _checked(dest, dest / f"{name}.md")
                if not output.exists() and output not in files:
                    files[output] = data
                    break
                if (files[output] if output in files else output.read_bytes()) == data:
                    break
                # Stable even when the same old package is restored twice.
                seed = f"{source.workspace.name}/{kind}/{path.stem}/{attempt}"
                name = "note_import_" + hashlib.sha256(seed.encode()).hexdigest()[:16]
            else:
                raise ValueError("too many conflicting note names")
            refs[kind, path.stem] = name
    return refs, files


def _merge_store(source: MemoryManager, target: MemoryManager) -> dict[str, str]:
    old = getattr(source, "_memory_repo", None)
    if old is None and source.memory_file.exists() and source.snapshot_text().strip():
        raise ValueError("task mirror present without authoritative memory store")
    repo = target._memory_repo
    before = repo.list_memories()
    existing = {row["memory_id"]: row for row in before}
    refs, files = _notes(source, target)
    ids = {}
    additions = []
    for row in old.list_memories() if old else []:
        for field, kind in (("note_ref", "ordinary"), ("consolidated_into", "category")):
            ref = row.get(field) or ""
            if field == "consolidated_into" and ref == repo.RETIRED_MARKER:
                continue
            if ref and (kind, ref) not in refs:
                raise ValueError(f"missing task note for {field}")
            row[field] = refs.get((kind, ref), ref)
        original = row["memory_id"]
        candidate = original
        for attempt in range(100):
            previous = existing.get(candidate)
            if previous is None:
                row["memory_id"] = candidate
                additions.append(row)
                existing[candidate] = row
                break
            # Activity counters and compression can change between imports.
            if all(
                previous.get(key) == row.get(key)
                for key in (
                    "memory_body",
                    "minimal_memory",
                    "source",
                    "note_ref",
                    "consolidated_into",
                    "created_at",
                )
            ):
                break
            seed = f"{source.workspace.name}/{original}/{attempt}"
            candidate = hashlib.sha256(seed.encode()).hexdigest()[:8]
        else:
            raise ValueError("too many conflicting memory IDs")
        ids[original] = candidate

    now = target._now_iso()
    # Never truncate the resident block or replace a session's existing rows.
    if additions:
        combined = before + additions
        try:
            target._validate_memory_document_text(target._document_text_from_sqlite_rows(combined))
        except ValueError:
            for row in additions:
                if row.get("minimal_memory") and len(row["minimal_memory"]) < len(
                    row["memory_body"]
                ):
                    row["is_compressed"] = True
            target._validate_memory_document_text(target._document_text_from_sqlite_rows(combined))
    for path, data in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as handle:
            handle.write(data)
    with closing(repo._connect()) as db, db:
        db.executemany(
            """INSERT INTO memories (memory_id, memory_body, minimal_memory, source, from_user,
            refresh_count, passed_count, is_compressed, note_ref, consolidated_into, retired_at,
            retrieval_keyword, last_touched_at, created_at, updated_at)
            VALUES (:memory_id, :memory_body, :minimal_memory, :source, :from_user,
            :refresh_count, :passed_count, :is_compressed, :note_ref, :consolidated_into, :retired_at,
            :retrieval_keyword, :last_touched_at, :created_at, :updated_at)""",
            additions,
        )
        if old and refs:
            for meta in old.list_note_meta():
                name = refs.get((meta["kind"], meta["ref"]))
                if not name:
                    continue
                old_key = meta["note_key"]
                new_key = repo._note_meta_key(name, meta["kind"])
                db.execute(
                    """INSERT OR IGNORE INTO memory_note_meta
                    (note_key, ref, kind, updated_at, content_sha256) VALUES (?, ?, ?, ?, ?)""",
                    (new_key, name, meta["kind"], meta["updated_at"], meta["content_sha256"]),
                )
                for section in old.list_note_sections(old_key):
                    db.execute(
                        """INSERT OR IGNORE INTO note_section_meta
                        (note_key, section_id, section_key, heading_path, anchor, ordinal, scope_key,
                        status, superseded_by, decision_at, evidence, content_sha256)
                        VALUES (:note_key, :section_id, :section_key, :heading_path, :anchor, :ordinal,
                        :scope_key, :status, :superseded_by, :decision_at, :evidence, :content_sha256)""",
                        dict(section, note_key=new_key),
                    )
    target._initialize_note_meta()
    target._initialize_note_sections()
    if additions:
        target._rebuild_memory_snapshot_from_sqlite(now_iso=now)
        target._record_memory_revision_locked(
            now_iso=now,
            op="task_memory_import",
            rows_before=before,
            rows_after=repo.list_memories(),
            changed_note_refs=sorted(set(refs.values())),
        )
    return ids


def _check_origin(source, session_key):
    # Reject conflicting provenance before any task facts reach the destination.
    pending = source._read_queue_requests()
    failed = source._read_failed_records()
    origins = {row.session_key for row in pending if row.session_key}
    for record in failed:
        origins.update(
            item["session_key"] for item in record.get("items", []) if item.get("session_key")
        )
    if origins - {session_key}:
        raise ValueError("task queue belongs to a different session")
    return pending, failed


def _merge_requests(source, target, session_key, domain_key, ids, requests):
    def redirect(item):
        item.update(
            session_key=session_key,
            domain_key=domain_key,
            memory_domain="private",
            write_scope="private",
            status="pending",
            processing_started_at="",
        )
        for field in ("retired_memory_ids", "consolidation_memory_ids"):
            item[field] = [ids.get(mid, mid) for mid in item.get(field, [])]
        return item

    source_queue, source_failed = requests
    queue = target._read_queue_requests()
    failed = target._read_failed_records()
    done = target._processed_request_ids() | source._processed_request_ids()
    known = {row.request_id for row in queue} | done
    for record in failed:
        if record.get("status") == "parked":
            known.update(record["request_ids"])
    new_failed = []
    for record in source_failed:
        if record.get("status") != "parked":
            continue
        items = [redirect(item) for item in record["items"] if item["request_id"] not in known]
        if not items:
            continue
        record["items"] = items
        record["request_ids"] = [item["request_id"] for item in items]
        new_failed.append(record)
        known.update(record["request_ids"])
    pending = []
    for row in source_queue:
        if row.request_id in known or row.cancel_requested:
            continue
        pending.append(type(row)(**redirect(asdict(row))))
        known.add(row.request_id)
    if new_failed:
        target._write_failed_records(failed + new_failed)
    if pending:
        target._write_queue_requests(queue + pending)
    return bool(queue or pending)


def _destination(key: str, entry: Any, folder: Path):
    from g3ku.config.config_bundle import TASK_ORIGIN_NAME, _session_domain_target

    if entry or not is_channel_session_key(key):
        return _session_domain_target(key, entry)
    # A memory-only bundle can arrive before the channel registry does.
    marker = _checked(folder, folder / "memory" / TASK_ORIGIN_NAME)
    if marker.is_file():
        data = json.loads(marker.read_text(encoding="utf-8"))
        kind, scope = data.get("domain_kind"), data.get("domain_scope")
        if data.get("session_key") == key and group_scope_name_ok(scope):
            if kind in ("group", "dm") or (kind == "session" and scope == _session_domain_key(key)):
                return kind, scope
    return None


def _merge_one(router, config, source_root, session_key, kind, scope):
    workspace = router.workspace
    target_root = _checked(workspace / "memory", router.private_root(kind) / scope)
    key = f"session:{session_key}" if kind == "session" else f"{kind}:{scope}"
    with ExitStack() as locks:
        for root in (source_root, target_root):
            for name in (
                config.document.memory_file,
                config.document.notes_dir,
                config.queue.queue_file,
                config.queue.failed_file,
                config.queue.ops_file,
                "memory",
                "memory/index",
                "memory/memory_state.sqlite3",
                ".g3ku",
            ):
                _checked(root, root / name)
            _lock(locks, _checked(root, root / "memory/.worker.lock"))
        source = MemoryManager(source_root, config, read_only_init=True, persona_enabled=False)
        requests = _check_origin(source, session_key)
        target = MemoryManager(
            target_root, config, scope_kind=kind, scope_label=session_key, persona_enabled=False
        )
        ids = _merge_store(source, target)
        pending = _merge_requests(source, target, session_key, key, ids, requests)
    archive = _checked(workspace / "memory", workspace / "memory/legacy-tasks")
    archive.mkdir(parents=True, exist_ok=True)
    # Only move the verified child of memory/tasks, never overwrite a previous archive.
    destination = _checked(archive, archive / f"{source_root.name}-{uuid.uuid4().hex[:12]}")
    source_root.rename(destination)
    logger.info("Archived merged task memory {} under {}", source_root.name, destination.name)
    return pending


def migrate_task_memory(
    router: MemoryScopeRouter, config: Any, *, project_root: Path | None = None
) -> int:
    """Run on boot, including the restart following a bundle restore."""
    workspace = router.workspace
    base = workspace / "memory" / TASK_MEMORY_DIRNAME
    if (
        not base.is_dir()
        or base.is_symlink()
        or not base.resolve().is_relative_to(workspace.resolve())
    ):
        return 0
    from g3ku.config.config_bundle import _read_external_registry, _task_memory_owners

    migrated = 0
    wake = set()
    project = project_root or Path.cwd()
    with ExitStack() as locks:
        _lock(locks, _checked(workspace, workspace / "memory/.task-migration.lock"))
        owners = _task_memory_owners(project, workspace=workspace, strict=False)
        registry = _read_external_registry(project)
        for folder in sorted(base.iterdir()):
            if not folder.is_dir() or folder.is_symlink() or not group_scope_name_ok(folder.name):
                continue
            try:
                key = owners.get(folder.name)
                domain = _destination(key, registry.get(key), folder) if key else None
                if not domain:
                    logger.warning("Unresolved task memory owner, leaving {} offline", folder.name)
                    continue
                kind, scope = domain
                if _merge_one(router, config, _checked(base, folder), key, kind, scope):
                    wake.add((kind, scope, key))
                migrated += 1
            except Exception:
                logger.exception("Task memory migration deferred for {}", folder.name)
    for kind, scope, key in wake:
        router.private_manager(kind, scope, label=key, create=True)
    return migrated
