"""Move uncommitted work when a session loses access to shared memory.

The caller holds the global worker lease. Only replay the original request,
never model-generated edits, domain-local identifiers or a committed memory.
"""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger

from g3ku.agent.file_locks import _release_file_lock
from g3ku.runtime import memory_scope_router, memory_sync_settings

if TYPE_CHECKING:
    from g3ku.agent.memory_agent_runtime import MemoryManager, MemoryQueueRequest

# v1.12.9 filed scope changes alongside genuine validation failures. Match only
# that specific failure so other operator decisions and errors stay untouched.
_LEGACY_ERROR = "Global memory access revoked. Request parked without applying changes."


def portable(row: MemoryQueueRequest) -> bool:
    return bool(
        row.session_key
        and row.request_id
        and row.op in {"write", "assess"}
        and not row.cancel_requested
        and not row.retired_memory_ids
        and not row.consolidation_memory_ids
        and row.trigger_source not in {"admin_ui_edit", "admin_ui_delete", "persona_settings"}
    )


def private_review_target(source: MemoryManager, key: str) -> tuple[MemoryManager, str] | None:
    """Route a simultaneous flush before the next worker tick can see the switch."""
    if source.scope_kind != "local" or not memory_sync_settings.is_global_memory_isolated(key):
        return None
    router = memory_scope_router.active_memory_scope_router()
    if getattr(router, "local_manager", None) is source:
        try:
            view = router.view_for_session(key)
            target = view.manager_for_domain("private", create=True)
            if target is not None:
                return target, view.private_domain_key
        except Exception:
            logger.exception("Could not open private memory for {} during review flush", key)
    # The caller already drained this window. Persist it with a private-only
    # constraint until the router can materialize its destination.
    return source, ""


def _legacy_requests(source: MemoryManager, record: dict) -> list[MemoryQueueRequest]:
    if (
        record.get("status") != "parked"
        or record.get("category") != "agent_fault"
        or record.get("last_error_text") != _LEGACY_ERROR
    ):
        return []
    rows = []
    for payload in record.get("items") or []:
        if not isinstance(payload, dict) or not payload.get("request_id"):
            return []
        row = source._failed_queue_row_from_payload(payload)
        if not row or not portable(row):
            return []
        rows.append(row)
    if {row.request_id for row in rows} != set(record.get("request_ids") or []):
        return []
    if len({(row.session_key, row.task_id) for row in rows}) != 1:
        return []
    return rows


def _transfer_reviews(source: MemoryManager, target: MemoryManager, key: str) -> None:
    incoming = source._read_review_state()["sessions"].get(key, {})
    if not incoming.get("pending_turns"):
        return
    current = target._read_review_state()["sessions"].get(key, {})
    fingerprint = source._review_turn_fingerprint
    turns = {fingerprint(turn): turn for turn in incoming["pending_turns"]}
    moved = set(turns)
    turns.update({fingerprint(turn): turn for turn in current.get("pending_turns", [])})
    keys = [*incoming.get("reported_tool_keys", []), *current.get("reported_tool_keys", [])]
    target._merge_review_session_state(
        session_key=key,
        session_state={
            "pending_turns": sorted(
                turns.values(), key=lambda turn: str(turn.get("created_at") or "")
            ),
            "reported_tool_keys": list(dict.fromkeys(keys)),
        },
    )
    source._clear_review_turns(session_key=key, flushed_fingerprints=moved)


def _transfer_requests(
    source: MemoryManager,
    target: MemoryManager,
    domain_key: str,
    rows: list[MemoryQueueRequest],
) -> set[str]:
    # Write destination first. A restart between the two writes must not
    # duplicate a request even if the private worker has already handled it.
    # Opening the target can take time. A pending cancellation records a
    # terminal ID, while an in-flight cancellation sets the queue flag.
    cancelled = source._processed_request_ids()
    cancelled.update(row.request_id for row in source._read_queue_requests() if row.cancel_requested)
    rows = [row for row in rows if row.request_id not in cancelled]
    if not rows:
        return set()
    queue = target._read_queue_requests()
    known = {row.request_id for row in queue} | target._processed_request_ids()
    for record in target._read_failed_records():
        known.update(record.get("request_ids") or [])
    moved = set()
    initial_size = len(queue)
    for row in rows:
        moved.add(row.request_id)
        if row.request_id in known:
            continue
        known.add(row.request_id)
        pending = replace(
            row,
            memory_domain="private",
            write_scope="private",
            domain_key=domain_key,
            status="pending",
            processing_started_at="",
            last_error_text="",
            last_error_at="",
            retry_after="",
            capacity_replay_count=0,
        )
        if pending.trigger_source == "memory_update_tool":
            target._insert_active_row(queue, pending)
        else:
            queue.append(pending)
    if len(queue) != initial_size:
        target._write_queue_requests(queue)
    source._purge_failed_records_for_request_ids(moved)
    source._drop_request_ids(moved)
    source._clear_live_progress(list(moved))
    return moved


def _file_stamp(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def reconcile(source: MemoryManager, *, force: bool = False) -> set[str]:
    """Recheck after a switch, on startup, and when work arrives from another process."""
    if source._read_only_init or source.scope_kind != "local":
        return set()
    router = memory_scope_router.active_memory_scope_router()
    if getattr(router, "local_manager", None) is not source:
        return set()
    # Avoid deserializing large review buffers and failed batches every second.
    version = (
        memory_sync_settings.settings_version(),
        int(time.monotonic() // 60),
        *(
            _file_stamp(path)
            for path in (source.queue_file, source.failed_file, source.review_state_file)
        ),
    )
    if not force and getattr(source, "_relocation_version", None) == version:
        return set()
    groups: dict[tuple[str, str], list[MemoryQueueRequest]] = {}
    review_keys: set[str] = set()
    for key, state in source._read_review_state()["sessions"].items():
        if state.get("pending_turns") and memory_sync_settings.is_global_memory_isolated(key):
            review_keys.add(key)
            groups[key, ""] = []
    candidates = source._read_queue_requests()
    for record in source._read_failed_records():
        candidates.extend(_legacy_requests(source, record))
    for row in candidates:
        if portable(row) and (
            row.write_scope == "private"
            or memory_sync_settings.is_global_memory_isolated(row.session_key)
        ):
            groups.setdefault((row.session_key, row.task_id), []).append(row)

    moved: set[str] = set()
    retry = False
    for (key, task_id), rows in groups.items():
        try:
            view = router.view_for_session(key, task_id=task_id)
            target = view.manager_for_domain("private", create=True)
            if target is None or target is source:
                retry = True
                continue
            lease = target._try_acquire_memory_worker_lease()
            if lease is None:
                # A busy private worker may outlast this isolation period.
                ids = {row.request_id for row in rows if row.write_scope != "private"}
                if ids:
                    with source._io_lock:
                        pending = source._read_queue_requests()
                        if any(row.request_id in ids for row in pending):
                            source._write_queue_requests(
                                [
                                    replace(row, write_scope="private")
                                    if row.request_id in ids
                                    else row
                                    for row in pending
                                ]
                            )
                retry = True
                continue
            try:
                with source._io_lock, target._io_lock:
                    if not task_id and key in review_keys:
                        _transfer_reviews(source, target, key)
                    if rows:
                        moved.update(
                            _transfer_requests(source, target, view.private_domain_key, rows)
                        )
            finally:
                _release_file_lock(lease)
        except Exception:
            retry = True
            logger.exception("Could not transfer pending memory for {} to its private domain", key)
    source._relocation_version = None if retry else version
    return moved
