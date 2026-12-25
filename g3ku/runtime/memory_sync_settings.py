"""Per-session local long-term memory sync overrides.

The memory scope router owns which manager is read and written. This module
owns the global-memory read/write decision: ``inherit`` follows the
current session identity, while ``enabled`` / ``disabled`` are explicit operator
overrides that survive identity changes.

Overrides live under the data root. A memory or session bundle restores
the modes of the sessions it carries by key.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from loguru import logger

MODE_INHERIT = "inherit"
MODE_ENABLED = "enabled"
MODE_DISABLED = "disabled"
MODES: frozenset[str] = frozenset({MODE_INHERIT, MODE_ENABLED, MODE_DISABLED})

KIND_LOCAL = "local"
KIND_GROUP = "group"
KIND_DM = "dm"

_LOCK = threading.RLock()
_OVERRIDES: dict[str, str] | None = None
_OVERRIDES_PATH: Path | None = None
_OVERRIDES_VERSION: tuple[int, int, int] | None = None


def _file_version(path: Path) -> tuple[int, int, int] | None:
    # Web 和任务 worker 各有一份进程缓存。原子替换后，下一次取视图就重读。
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def settings_version() -> tuple[int, int, int] | None:
    """Cheap invalidation signal for workers, including changes from another process."""
    return _file_version(_store_path())


def _store_path() -> Path:
    from g3ku.deployment.data_root import data_work_path

    return data_work_path("memory") / "local-sync.json"


def normalize_mode(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return raw if raw in MODES else ""


def read_session_modes(path: Path, *, strict: bool = True) -> dict[str, str]:
    """Read a deployment's overrides without binding the live process to that root."""
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(sessions, dict):
        raise ValueError("invalid memory local-sync settings")
    overrides = {}
    for key, value in sessions.items():
        key = key.strip()
        mode = normalize_mode(value)
        if not key or not mode:
            if strict:
                raise ValueError("invalid memory local-sync mode")
            continue
        if mode != MODE_INHERIT:
            overrides[key] = mode
    return overrides


def _load_locked() -> dict[str, str]:
    global _OVERRIDES, _OVERRIDES_PATH, _OVERRIDES_VERSION
    path = _store_path()
    version = _file_version(path)
    if _OVERRIDES is not None and _OVERRIDES_PATH == path and _OVERRIDES_VERSION == version:
        return _OVERRIDES
    _OVERRIDES_PATH = path
    _OVERRIDES_VERSION = version
    try:
        _OVERRIDES = read_session_modes(path, strict=False)
    except Exception as exc:  # noqa: BLE001 - fail closed to identity defaults
        logger.warning("memory local-sync settings unreadable, using defaults: {}", exc)
        _OVERRIDES = {}
    return _OVERRIDES


def _write_locked(overrides: dict[str, str]) -> None:
    global _OVERRIDES_VERSION
    path = _OVERRIDES_PATH or _store_path()
    _write_modes(path, overrides)
    _OVERRIDES_VERSION = _file_version(path)


def _write_modes(path: Path, overrides: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "sessions": dict(sorted(overrides.items())),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def restore_session_modes(path: Path, modes: dict[str, str]) -> None:
    """Merge imported keys into the latest settings. File replacement invalidates worker caches."""
    with _LOCK:
        overrides = read_session_modes(path)
        if _merge_modes(overrides, list(modes.items())):
            _write_modes(path, overrides)


def session_kind(session_key: Any, *, entry: Any = None) -> str:
    """Classify a session for local-sync defaults without touching managers."""
    key = str(session_key or "").strip()
    if not key:
        return KIND_LOCAL
    from g3ku.runtime.session_keys import is_channel_session_key
    from g3ku.runtime.session_trust import is_multi_party_chat

    resolved_entry = entry
    if resolved_entry is None and is_channel_session_key(key):
        try:
            from g3ku.runtime.external_sessions import get_external_session_registry

            resolved_entry = get_external_session_registry().get_by_session_key(key)
        except Exception:
            resolved_entry = None
    if resolved_entry is not None and is_multi_party_chat(
        chat_type=getattr(resolved_entry, "chat_type", ""),
        external_key=getattr(resolved_entry, "external_key", ""),
    ):
        return KIND_GROUP
    if not is_channel_session_key(key):
        return KIND_LOCAL
    return KIND_DM


def default_local_sync(session_key: Any, *, entry: Any = None) -> bool:
    """Identity-derived default: local and owner DMs share; group/third-party DM do not."""
    key = str(session_key or "").strip()
    if not key:
        return True
    kind = session_kind(key, entry=entry)
    if kind == KIND_LOCAL:
        return True
    if kind == KIND_GROUP:
        return False
    if entry is not None:
        from g3ku.runtime.session_trust import TRUST_OWNER, normalize_trust

        recorded = normalize_trust(getattr(entry, "trust", ""))
        return bool(recorded) and recorded == TRUST_OWNER
    from g3ku.runtime.session_trust import TRUST_OWNER, session_trust

    return session_trust(key) == TRUST_OWNER


def get_session_mode(session_key: Any) -> str:
    key = str(session_key or "").strip()
    if not key:
        return MODE_INHERIT
    with _LOCK:
        return _load_locked().get(key, MODE_INHERIT)


def set_session_mode(session_key: Any, mode: Any) -> str:
    key = str(session_key or "").strip()
    normalized = normalize_mode(mode)
    if not key:
        raise ValueError("session_key_required")
    if not normalized:
        raise ValueError("local_sync_mode_invalid")
    with _LOCK:
        overrides = dict(_load_locked())
        if normalized == MODE_INHERIT:
            if overrides.pop(key, None) is None:
                return MODE_INHERIT
        else:
            if overrides.get(key) == normalized:
                return normalized
            overrides[key] = normalized
        _write_locked(overrides)
        _OVERRIDES.clear()
        _OVERRIDES.update(overrides)
    return normalized


def set_session_modes(items: list[tuple[Any, Any]]) -> int:
    """Apply several overrides atomically; returns the number that changed."""
    normalized_items: list[tuple[str, str]] = []
    for raw_key, raw_mode in list(items or []):
        key = str(raw_key or "").strip()
        mode = normalize_mode(raw_mode)
        if not key:
            raise ValueError("session_key_required")
        if not mode:
            raise ValueError("local_sync_mode_invalid")
        normalized_items.append((key, mode))
    with _LOCK:
        overrides = dict(_load_locked())
        changed = _merge_modes(overrides, normalized_items)
        if changed:
            _write_locked(overrides)
            _OVERRIDES.clear()
            _OVERRIDES.update(overrides)
    return changed


def _merge_modes(overrides: dict[str, str], items: list[tuple[str, str]]) -> int:
    changed = 0
    for key, mode in items:
        if overrides.get(key, MODE_INHERIT) == mode:
            continue
        changed += 1
        if mode == MODE_INHERIT:
            overrides.pop(key, None)
        else:
            overrides[key] = mode
    return changed


def clear_session_mode(session_key: Any) -> None:
    set_session_mode(session_key, MODE_INHERIT)


def effective_local_sync(session_key: Any, *, entry: Any = None) -> bool:
    key = str(session_key or "").strip()
    mode = get_session_mode(key)
    if mode == MODE_ENABLED:
        return True
    if mode == MODE_DISABLED:
        return False
    return default_local_sync(key, entry=entry)


def is_global_memory_isolated(session_key: Any, *, entry: Any = None) -> bool:
    """True 表示该会话被隔离全局记忆：既读不到也写不进全局库。

    写侧与读侧共用这一份判据，工具的 `global` 入参在隔离会话上因此作废。
    """
    return not effective_local_sync(session_key, entry=entry)


def list_overrides() -> dict[str, str]:
    with _LOCK:
        return dict(_load_locked())


def reset_memory_sync_settings() -> None:
    """Test hook: drop process state so the next read reloads from disk."""
    global _OVERRIDES, _OVERRIDES_PATH
    with _LOCK:
        _OVERRIDES = None
        _OVERRIDES_PATH = None


__all__ = [
    "KIND_DM",
    "KIND_GROUP",
    "KIND_LOCAL",
    "MODE_DISABLED",
    "MODE_ENABLED",
    "MODE_INHERIT",
    "MODES",
    "clear_session_mode",
    "default_local_sync",
    "effective_local_sync",
    "get_session_mode",
    "is_global_memory_isolated",
    "list_overrides",
    "normalize_mode",
    "read_session_modes",
    "reset_memory_sync_settings",
    "restore_session_modes",
    "session_kind",
    "set_session_mode",
    "set_session_modes",
]
