"""Per-session memory scopes: local memory plus isolated group and DM stores.

Owner/local sessions use the workspace manager. Group sessions get a manager
under ``<workspace>/memory/groups/<scope>``; third-party DMs get one under
``<workspace>/memory/dms/<scope>``. Both isolated scopes read and write only
their own store and never the owner's local long-term memory.

The router is deliberately a thin routing layer: the memory runtime itself
(sqlite, mirror, notes, queue, worker) is unchanged. Each isolated manager is a
normal ``MemoryManager`` rooted at its own mini-workspace.
"""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from g3ku.runtime.memory_sync_settings import effective_local_sync
from g3ku.runtime.session_keys import is_channel_session_key
from g3ku.runtime.session_trust import (
    TRUST_OWNER,
    is_multi_party_chat,
    session_trust,
)
from g3ku.utils.helpers import safe_filename

GROUP_MEMORY_DIRNAME = "groups"
DM_MEMORY_DIRNAME = "dms"
_ISOLATED_SCOPE_MAX = 32
# 作用域目录名最多 80 字符可读段 + 类型/摘要段。不要复用表情包目录校验
# （那里按包名限 64 字符）：长 external_key 的群会被静默挡在盘外/包外。
GROUP_SCOPE_NAME_MAX = 128

# 进程内唯一活动路由：工具调用点（`memory_update` / `memory_note`）拿不到 loop 引用，
# 节点道也不携带前门视图；没有视图时按会话键问这里，写入才不会掉回本地域。
_ACTIVE_ROUTER: "MemoryScopeRouter | None" = None


def set_active_memory_scope_router(router: "MemoryScopeRouter | None") -> None:
    global _ACTIVE_ROUTER
    _ACTIVE_ROUTER = router


def active_memory_scope_router() -> "MemoryScopeRouter | None":
    return _ACTIVE_ROUTER


@dataclass(frozen=True)
class MemoryScopeView:
    session_key: str
    kind: str  # local / group / dm
    local_manager: Any
    isolated_manager: Any | None = None
    scope_key: str = ""
    include_local_memory: bool = True

    @property
    def context_signature(self) -> str:
        return (
            f"{self.kind}:{self.scope_key or '-'}:"
            f"local={int(bool(self.include_local_memory))}"
        )

    @property
    def review_manager(self) -> Any | None:
        if self.kind in {"group", "dm"}:
            return self.isolated_manager
        if self.kind == "local":
            return self.local_manager
        return None

    @property
    def writable_manager(self) -> Any | None:
        return self.review_manager

    @property
    def reads_local_memory(self) -> bool:
        return bool(self.include_local_memory)

    def snapshot_text(self) -> str:
        parts: list[str] = []
        if self.include_local_memory:
            local_text = str(self.local_manager.snapshot_text() or "").strip()
            if local_text:
                parts.append(local_text)
        if self.kind in {"group", "dm"}:
            isolated_text = (
                str(self.isolated_manager.snapshot_text() or "").strip()
                if self.isolated_manager is not None
                else ""
            )
            if isolated_text:
                heading = "## 群聊长期记忆" if self.kind == "group" else "## 私聊长期记忆"
                parts.append(f"{heading}\n{isolated_text}")
        return "\n".join(parts)

    def persona_text(self) -> str:
        return str(self.local_manager.persona_text() or "")

    def read_note(self, ref: str) -> str:
        normalized = str(ref or "").strip()
        if self.kind in {"group", "dm"} and self.isolated_manager is not None:
            try:
                return self.isolated_manager.load_note(normalized)
            except FileNotFoundError:
                if not self.include_local_memory:
                    raise
        if not self.include_local_memory:
            raise FileNotFoundError(normalized)
        return self.local_manager.load_note(normalized)

    def resolve_note_ref(self, ref: str) -> str:
        """把句柄换算成实名，解析顺序与 read_note 相同：隔离域先、本地兜后。

        界面按会话展示 note 名时用这一份，句柄才不会因为域不同落到别的 note 上。
        """
        normalized = str(ref or "").strip()
        if not normalized:
            return ""
        if self.kind in {"group", "dm"} and self.isolated_manager is not None:
            resolver = getattr(self.isolated_manager, "resolve_note_ref", None)
            if callable(resolver):
                resolved = str(resolver(normalized) or "").strip()
                if resolved and resolved != normalized:
                    return resolved
        if not self.include_local_memory:
            return normalized
        resolver = getattr(self.local_manager, "resolve_note_ref", None)
        if not callable(resolver):
            return normalized
        return str(resolver(normalized) or "").strip() or normalized


class MemoryScopeRouter:
    def __init__(
        self,
        *,
        workspace: Path | str,
        local_manager: Any,
        config: Any,
        max_isolated_managers: int = _ISOLATED_SCOPE_MAX,
    ) -> None:
        self.workspace = Path(workspace)
        self.local_manager = local_manager
        self._config = config
        self._max_isolated_managers = max(1, int(max_isolated_managers or 1))
        self._isolated: "OrderedDict[str, Any]" = OrderedDict()
        self._lock = threading.RLock()

    @property
    def group_root(self) -> Path:
        return self.scope_root("group")

    @property
    def dm_root(self) -> Path:
        return self.scope_root("dm")

    def scope_root(self, kind: str) -> Path:
        dirname = GROUP_MEMORY_DIRNAME if kind == "group" else DM_MEMORY_DIRNAME
        return self.workspace / "memory" / dirname

    def view_for_session(self, session_key: Any) -> MemoryScopeView:
        key = str(session_key or "").strip()
        if not key:
            return MemoryScopeView(
                session_key="",
                kind="local",
                local_manager=self.local_manager,
            )
        if not is_channel_session_key(key):
            return MemoryScopeView(
                session_key=key,
                kind="local",
                local_manager=self.local_manager,
                include_local_memory=effective_local_sync(key),
            )
        entry = self._entry_for_session(key)
        include_local = effective_local_sync(key, entry=entry)
        if _is_group_entry(entry):
            scope_key = _group_key_for_entry(entry, fallback=key)
            manager = self._isolated_manager(
                "group",
                scope_key,
                label=_entry_label(entry, fallback=key),
            )
            return MemoryScopeView(
                session_key=key,
                kind="group",
                local_manager=self.local_manager,
                isolated_manager=manager,
                scope_key=scope_key,
                include_local_memory=include_local,
            )
        if session_trust(key) == TRUST_OWNER:
            return MemoryScopeView(
                session_key=key,
                kind="local",
                local_manager=self.local_manager,
                include_local_memory=include_local,
            )
        scope_key = _dm_key_for_entry(entry, fallback=key)
        manager = self._isolated_manager(
            "dm",
            scope_key,
            label=_entry_label(entry, fallback=key),
        )
        return MemoryScopeView(
            session_key=key,
            kind="dm",
            local_manager=self.local_manager,
            isolated_manager=manager,
            scope_key=scope_key,
            include_local_memory=include_local,
        )

    def review_manager_for_session(self, session_key: Any) -> Any | None:
        """会话边界的冲刷目标：本地 → 本地；群/DM → 各自隔离域。

        只有隔离域目录已经存在时才载入 manager，避免删掉一个从未写过记忆的
        会话时凭空建出一个空域。
        """
        key = str(session_key or "").strip()
        if not key or not is_channel_session_key(key):
            return self.local_manager
        entry = self._entry_for_session(key)
        if _is_group_entry(entry):
            return self._existing_isolated_manager(
                "group", _group_key_for_entry(entry, fallback=key), label=_entry_label(entry, fallback=key)
            )
        if session_trust(key) == TRUST_OWNER:
            return self.local_manager
        return self._existing_isolated_manager(
            "dm", _dm_key_for_entry(entry, fallback=key), label=_entry_label(entry, fallback=key)
        )

    def list_scopes(self) -> list[dict[str, Any]]:
        """已知记忆作用域：本地、注册表群/DM，以及磁盘上已有的隔离根。

        只读：这里不创建管理器，避免管理页一打开就为每个作用域起一个 worker。
        """
        scopes: list[dict[str, Any]] = [
            {"scope": "", "kind": "local", "title": "本地记忆", "session_key": ""},
        ]
        seen: set[str] = set()
        try:
            from g3ku.runtime.external_sessions import get_external_session_registry

            entries = list(get_external_session_registry().list_entries() or [])
        except Exception:
            entries = []
        for entry in entries:
            kind = _entry_scope_kind(entry)
            if kind == "group":
                scope_key = _group_key_for_entry(entry, fallback=str(getattr(entry, "session_key", "") or ""))
            elif kind == "dm":
                if session_trust(str(getattr(entry, "session_key", "") or "")) == TRUST_OWNER:
                    scope_key = _dm_key_for_entry(entry, fallback=str(getattr(entry, "session_key", "") or ""))
                    if not self._disk_scope_exists("dm", scope_key):
                        continue
                else:
                    scope_key = _dm_key_for_entry(entry, fallback=str(getattr(entry, "session_key", "") or ""))
            else:
                continue
            if not scope_key or scope_key in seen:
                continue
            seen.add(scope_key)
            scopes.append(
                {
                    "scope": scope_key,
                    "kind": kind,
                    "title": _entry_label(entry, fallback=scope_key),
                    "session_key": str(getattr(entry, "session_key", "") or ""),
                    "bridge_id": str(getattr(entry, "bridge_id", "") or ""),
                }
            )
        # 磁盘发现：配置包导入的隔离记忆在注册表里还没有会话（新设备尚未见到该群/联系人），
        # 管理页仍要能查看与整理它。只列目录，不创建 manager/worker。
        for kind in ("group", "dm"):
            for scope_key in self._disk_scope_keys(kind):
                if scope_key in seen:
                    continue
                seen.add(scope_key)
                scopes.append(
                    {
                        "scope": scope_key,
                        "kind": kind,
                        "title": scope_key,
                        "session_key": "",
                        "bridge_id": "",
                    }
                )
        return scopes

    def _disk_scope_keys(self, kind: str) -> list[str]:
        try:
            children = sorted(self.scope_root(kind).iterdir(), key=lambda item: item.name)
        except OSError:
            return []
        return [
            child.name
            for child in children
            if child.is_dir() and not child.is_symlink() and group_scope_name_ok(child.name)
        ]

    def _disk_scope_exists(self, kind: str, scope_key: str) -> bool:
        if not group_scope_name_ok(scope_key):
            return False
        root = self.scope_root(kind) / scope_key
        return root.is_dir() and not root.is_symlink()

    def manager_for_scope(self, scope_key: Any) -> Any | None:
        """管理面按作用域取管理器；未知隔离作用域返回 None（不回落到本地）。"""
        key = str(scope_key or "").strip()
        if not key or key.lower() == "local":
            return self.local_manager
        kind = self._scope_kind_for_key(key)
        if kind is not None:
            return self._isolated_manager(kind, key, label=self._scope_label(key, kind))
        return None

    def _scope_kind_for_key(self, scope_key: str) -> str | None:
        for kind in ("group", "dm"):
            if self._entry_for_scope(kind, scope_key) is not None:
                return kind
        for kind in ("group", "dm"):
            if self._disk_scope_exists(kind, scope_key):
                return kind
        return None

    def _scope_label(self, scope_key: str, kind: str) -> str:
        entry = self._entry_for_scope(kind, scope_key)
        if entry is None:
            return scope_key
        return _entry_label(entry, fallback=scope_key)

    def _entry_for_scope(self, kind: str, scope_key: str) -> Any:
        try:
            from g3ku.runtime.external_sessions import get_external_session_registry

            entries = list(get_external_session_registry().list_entries() or [])
        except Exception:
            return None
        for entry in entries:
            if _entry_scope_kind(entry) != kind:
                continue
            if kind == "group":
                candidate = _group_key_for_entry(
                    entry, fallback=str(getattr(entry, "session_key", "") or "")
                )
            else:
                candidate = _dm_key_for_entry(
                    entry, fallback=str(getattr(entry, "session_key", "") or "")
                )
            if candidate == scope_key:
                return entry
        return None

    def _entry_for_session(self, session_key: str) -> Any:
        try:
            from g3ku.runtime.external_sessions import get_external_session_registry

            return get_external_session_registry().get_by_session_key(session_key)
        except Exception:
            return None

    def _existing_isolated_manager(self, kind: str, scope_key: str, *, label: str) -> Any | None:
        cache_key = f"{kind}:{scope_key}"
        with self._lock:
            existing = self._isolated.get(cache_key)
            if existing is not None:
                self._isolated.move_to_end(cache_key)
                return existing
        if not self._disk_scope_exists(kind, scope_key):
            return None
        return self._isolated_manager(kind, scope_key, label=label)

    def _isolated_manager(self, kind: str, scope_key: str, *, label: str) -> Any:
        cache_key = f"{kind}:{scope_key}"
        with self._lock:
            existing = self._isolated.get(cache_key)
            if existing is not None:
                self._isolated.move_to_end(cache_key)
                return existing
            root = self.scope_root(kind) / scope_key
            cfg = _clone_config(self._config)
            from g3ku.agent.memory_agent_runtime import MemoryManager

            manager = MemoryManager(
                root,
                cfg,
                scope_label=label,
                scope_kind=kind,
                persona_enabled=False,
            )
            start = getattr(manager, "start", None)
            if callable(start):
                start()
            self._isolated[cache_key] = manager
            while len(self._isolated) > self._max_isolated_managers:
                _evicted_key, evicted = self._isolated.popitem(last=False)
                try:
                    evicted.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory isolated manager close failed for {}: {}", _evicted_key, exc)
            return manager

    def scoped_managers(self) -> list[Any]:
        with self._lock:
            return list(self._isolated.values())

    def close(self) -> None:
        with self._lock:
            managers = list(self._isolated.values())
            self._isolated.clear()
        for manager in managers:
            try:
                manager.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("memory isolated manager close failed: {}", exc)


def view_reads_local_memory(view: Any) -> bool:
    """该会话视图是否读本地长期记忆；隔离域视图不读。"""
    if view is None:
        return True
    value = getattr(view, "reads_local_memory", None)
    if isinstance(value, bool):
        return value
    return str(getattr(view, "kind", "") or "").strip() == "local"


def _entry_scope_kind(entry: Any) -> str:
    if entry is None:
        return ""
    if is_multi_party_chat(
        chat_type=getattr(entry, "chat_type", ""),
        external_key=getattr(entry, "external_key", ""),
    ):
        return "group"
    return "dm"


def _is_group_entry(entry: Any) -> bool:
    return _entry_scope_kind(entry) == "group"


def _entry_label(entry: Any, *, fallback: str) -> str:
    if entry is None:
        return str(fallback or "").strip()
    return (
        str(getattr(entry, "title", "") or "").strip()
        or str(getattr(entry, "external_key", "") or "").strip()
        or str(fallback or "").strip()
    )


def _group_key_for_entry(entry: Any, *, fallback: str) -> str:
    external_key = str(getattr(entry, "external_key", "") or "").strip() or str(fallback or "").strip()
    bridge_id = str(getattr(entry, "bridge_id", "") or "").strip()
    return _group_key(f"{bridge_id}:{external_key}" if bridge_id else external_key)


def _dm_key_for_entry(entry: Any, *, fallback: str) -> str:
    external_key = str(getattr(entry, "external_key", "") or "").strip() or str(fallback or "").strip()
    bridge_id = str(getattr(entry, "bridge_id", "") or "").strip()
    return _dm_key(f"{bridge_id}:{external_key}" if bridge_id else external_key)


def group_scope_name_ok(name: Any) -> bool:
    """An isolated scope directory name that is safe on disk and inside a bundle.

    Generated keys are ``safe_filename(...)[:80] + '-' + 8 hex``; this accepts
    them while rejecting path escapes, drive/stream colons, Windows device
    names and names the platform cannot create.
    """
    raw = str(name or "").strip()
    if not raw or raw != str(name) or raw in {".", ".."}:
        return False
    if len(raw) > GROUP_SCOPE_NAME_MAX or raw.startswith(".") or raw.endswith("."):
        return False
    if any(char in raw for char in '<>:"/\\|?*') or any(ord(char) < 32 for char in raw):
        return False
    stem = raw.split(".", 1)[0].upper()
    if stem in {"CON", "PRN", "AUX", "NUL", "CLOCK$"}:
        return False
    if len(stem) == 4 and stem[:3] in {"COM", "LPT"} and stem[3].isdigit():
        return False
    return True


def _group_key(external_key: str) -> str:
    raw = str(external_key or "").strip() or "unknown"
    readable = safe_filename(raw.replace(":", "_")).strip("._")[:80] or "group"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"{readable}-{digest}"


def _dm_key(external_key: str) -> str:
    raw = str(external_key or "").strip() or "unknown"
    readable = safe_filename(raw.replace(":", "_")).strip("._")[:76] or "dm"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"dm-{readable}-{digest}"


def _clone_config(config: Any) -> Any:
    clone = getattr(config, "model_copy", None)
    if callable(clone):
        return clone(deep=True)
    import copy

    return copy.deepcopy(config)


__all__ = [
    "DM_MEMORY_DIRNAME",
    "GROUP_MEMORY_DIRNAME",
    "GROUP_SCOPE_NAME_MAX",
    "MemoryScopeRouter",
    "MemoryScopeView",
    "active_memory_scope_router",
    "group_scope_name_ok",
    "set_active_memory_scope_router",
    "view_reads_local_memory",
]
