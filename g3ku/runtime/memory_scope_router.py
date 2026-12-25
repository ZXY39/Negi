"""Memory domains: one global store plus a private store per session and per task.

The global store is the workspace manager. Every session and every task also has its
own private store: local sessions under ``<workspace>/memory/sessions/<key>``, groups
under ``<workspace>/memory/groups/<scope>``, third-party DMs under
``<workspace>/memory/dms/<scope>`` and tasks under ``<workspace>/memory/tasks/<key>``.

A session that is isolated from global memory (``effective_local_sync`` says no) can
neither read nor write the global store: its ``global`` domain resolves to ``None`` and
the caller has to fall back to the private domain.

The router is deliberately a thin routing layer: the memory runtime itself
(sqlite, mirror, notes, queue, worker) is unchanged. Each domain manager is a
normal ``MemoryManager`` rooted at its own mini-workspace. Session and task domains
are created lazily — reading a view never puts a new domain on disk.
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
SESSION_MEMORY_DIRNAME = "sessions"
TASK_MEMORY_DIRNAME = "tasks"
DOMAIN_GLOBAL = "global"
DOMAIN_PRIVATE = "private"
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
    # 会话私有域：群/DM 是既有隔离域，本地会话新建一个自己的。空串表示没有会话私有域。
    private_kind: str = ""  # session / group / dm
    private_key: str = ""
    private_label: str = ""
    # 任务私有域：节点道才带；它与发起会话的私有域并存，写入时 `private` 落任务域。
    task_id: str = ""
    task_domain_key: str = ""
    router: Any = None

    @property
    def context_signature(self) -> str:
        return (
            f"{self.kind}:{self.scope_key or '-'}:"
            f"local={int(bool(self.include_local_memory))}:"
            f"private={self.private_kind or '-'}:{self.private_key or '-'}:"
            f"task={self.task_domain_key or '-'}"
        )

    @property
    def review_manager(self) -> Any | None:
        if self.kind in {"group", "dm"}:
            return self.isolated_manager
        if self.kind == "local":
            if self.isolated_from_global:
                return self.session_domain_manager(create=True)
            return self.local_manager
        return None

    @property
    def writable_manager(self) -> Any | None:
        return self.review_manager

    @property
    def global_manager(self) -> Any | None:
        return self.manager_for_domain(DOMAIN_GLOBAL)

    @property
    def reads_local_memory(self) -> bool:
        return bool(self.include_local_memory)

    @property
    def isolated_from_global(self) -> bool:
        """读写双封：True 表示这个会话既读不到也写不进全局记忆。"""
        return not bool(self.include_local_memory)

    @property
    def private_manager(self) -> Any | None:
        """写入侧的私有域管理器；域还没落盘时返回 None，读侧不凭空建域。"""
        return self.manager_for_domain(DOMAIN_PRIVATE)

    @property
    def private_domain_key(self) -> str:
        """写入侧私有域的域键，与 `MemoryScopeRouter.manager_for_domain` 同一套写法。"""
        if self.task_domain_key:
            return f"task:{self.task_id}"
        if self.private_kind == "session":
            return f"session:{self.session_key}"
        if self.private_kind and self.private_key:
            return f"{self.private_kind}:{self.private_key}"
        return ""

    def session_domain_manager(self, *, create: bool = False) -> Any | None:
        if self.router is None or not self.private_kind or not self.private_key:
            return self.isolated_manager
        return self.router.private_manager(
            self.private_kind,
            self.private_key,
            label=self.private_label,
            create=create,
        )

    def task_domain_manager(self, *, create: bool = False) -> Any | None:
        if self.router is None or not self.task_domain_key:
            return None
        return self.router.private_manager(
            "task",
            self.task_domain_key,
            label=self.task_id,
            create=create,
        )

    def manager_for_domain(self, domain: Any, *, create: bool = False) -> Any | None:
        """按域取管理器：global 受隔离门约束，private 走任务域或会话域。

        `create=True` 才会为会话域/任务域落盘并起 worker；读侧一律不带它。
        """
        normalized = str(domain or "").strip().lower()
        if normalized == DOMAIN_GLOBAL:
            return None if self.isolated_from_global else self.local_manager
        if normalized != DOMAIN_PRIVATE:
            return None
        if self.task_domain_key:
            return self.task_domain_manager(create=create)
        return self.session_domain_manager(create=create)

    def snapshot_text(self) -> str:
        parts: list[str] = []
        if self.include_local_memory:
            local_text = str(self.local_manager.snapshot_text() or "").strip()
            if local_text:
                parts.append(local_text)
        for manager, kind in (
            (self.session_domain_manager(), self.private_kind),
            (self.task_domain_manager(), "task"),
        ):
            if manager is None:
                continue
            domain_text = str(manager.snapshot_text() or "").strip()
            if domain_text:
                parts.append(f"{_private_heading(kind)}\n{domain_text}")
        return "\n".join(parts)

    def persona_text(self) -> str:
        return str(self.local_manager.persona_text() or "")

    def _domain_chain(self) -> list[Any]:
        return [
            manager
            for manager in (self.task_domain_manager(), self.session_domain_manager())
            if manager is not None
        ]

    def readable_managers(self) -> list[Any]:
        """Every manager this caller may read, private domains first and global last.

        Same resolution order as `read_note`: a name that exists in two domains resolves to
        the private one, so a search hit has to be ordered the same way. An empty list means
        this caller syncs no memory at all, and a search over it could only return nothing.
        """

        managers = list(self._domain_chain())
        if self.include_local_memory:
            managers.append(self.local_manager)
        return managers

    def read_note(self, ref: str) -> str:
        normalized = str(ref or "").strip()
        for manager in self._domain_chain():
            try:
                return manager.load_note(normalized)
            except FileNotFoundError:
                continue
        if not self.include_local_memory:
            raise FileNotFoundError(normalized)
        return self.local_manager.load_note(normalized)

    def resolve_note_ref(self, ref: str) -> str:
        """把句柄换算成实名，解析顺序与 read_note 相同：私有域先、全局兜后。

        界面按会话展示 note 名时用这一份，句柄才不会因为域不同落到别的 note 上。
        """
        normalized = str(ref or "").strip()
        if not normalized:
            return ""
        for manager in self._domain_chain():
            resolver = getattr(manager, "resolve_note_ref", None)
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


def resolve_memory_view(
    router: Any, session_key: str, *, task_id: str = "", local_manager: Any = None
) -> MemoryScopeView | None:
    """An isolated caller never falls back to the global store if routing is unavailable."""
    if router is not None:
        try:
            if task_id:
                return router.view_for_session(session_key, task_id=task_id)
            return router.view_for_session(session_key)
        except Exception:
            logger.warning("Memory routing unavailable for session {}", session_key)
    if effective_local_sync(session_key):
        return None
    # Keep shared persona access, but provide no readable/writable memory domains.
    return MemoryScopeView(
        session_key=session_key, kind="local", local_manager=local_manager,
        task_id=task_id, include_local_memory=False,
    )


def tool_memory_view(runtime: dict[str, Any]) -> MemoryScopeView | None:
    """Resolve the caller at execution time, even for a tool staged before a switch."""
    view = runtime.get("memory_view")
    key = str(runtime.get("session_key") or getattr(view, "session_key", "") or "").strip()
    task = str(runtime.get("task_id") or getattr(view, "task_id", "") or "").strip()
    if not key and not task:
        return view
    if view is not None and getattr(view, "router", None) is None:
        return view
    router = getattr(view, "router", None) or active_memory_scope_router()
    return resolve_memory_view(router, key, task_id=task)


def _private_heading(kind: Any) -> str:
    normalized = str(kind or "").strip()
    if normalized == "group":
        return "## 群聊长期记忆"
    if normalized == "dm":
        return "## 私聊长期记忆"
    if normalized == "task":
        return "## 任务私有记忆"
    return "## 会话私有记忆"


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

    def private_root(self, kind: Any) -> Path:
        dirname = {
            "group": GROUP_MEMORY_DIRNAME,
            "dm": DM_MEMORY_DIRNAME,
            "session": SESSION_MEMORY_DIRNAME,
            "task": TASK_MEMORY_DIRNAME,
        }.get(str(kind or "").strip(), "")
        if not dirname:
            raise ValueError(f"unknown memory domain kind: {kind!r}")
        return self.workspace / "memory" / dirname

    def private_manager(
        self,
        kind: Any,
        key: Any,
        *,
        label: str = "",
        create: bool = False,
    ) -> Any | None:
        """取某个私有域的管理器；`create=False` 时域没落盘就返回 None。

        会话域与任务域只在写侧（`create=True`）才落盘并起 worker，读侧拿到 None 就等于
        "这个会话/任务还没有私有记忆"，不会凭空造一个空域出来。
        """
        normalized_kind = str(kind or "").strip()
        normalized_key = str(key or "").strip()
        if not normalized_kind or not normalized_key or not group_scope_name_ok(normalized_key):
            return None
        cache_key = f"{normalized_kind}:{normalized_key}"
        always_live = normalized_kind in {"group", "dm"}
        with self._lock:
            existing = self._isolated.get(cache_key)
            if existing is not None:
                self._isolated.move_to_end(cache_key)
                if create or always_live:
                    self._ensure_started(existing)
                return existing
        root = self.private_root(normalized_kind) / normalized_key
        if not create and not (root.is_dir() and not root.is_symlink()):
            return None
        manager = self._build_domain_manager(
            normalized_kind,
            normalized_key,
            root,
            label=label,
        )
        if create or always_live:
            self._ensure_started(manager)
        with self._lock:
            self._isolated[cache_key] = manager
            self._isolated.move_to_end(cache_key)
            while len(self._isolated) > self._max_isolated_managers:
                _evicted_key, evicted = self._isolated.popitem(last=False)
                try:
                    evicted.close()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory domain manager close failed for {}: {}", _evicted_key, exc)
        return manager

    def _build_domain_manager(
        self,
        kind: str,
        key: str,
        root: Path,
        *,
        label: str = "",
        read_only: bool = False,
    ) -> Any:
        cfg = _clone_config(self._config)
        from g3ku.agent.memory_agent_runtime import MemoryManager

        return MemoryManager(
            root,
            cfg,
            scope_label=label or key,
            scope_kind=kind,
            persona_enabled=False,
            read_only_init=read_only,
        )

    @staticmethod
    def _ensure_started(manager: Any) -> None:
        start = getattr(manager, "start", None)
        if callable(start):
            start()

    def view_for_session(self, session_key: Any, task_id: Any = "") -> MemoryScopeView:
        key = str(session_key or "").strip()
        task = str(task_id or "").strip()
        if not key and not task:
            return MemoryScopeView(
                session_key="",
                kind="local",
                local_manager=self.local_manager,
                router=self,
            )
        entry = self._entry_for_session(key) if key and is_channel_session_key(key) else None
        include_local = effective_local_sync(key, entry=entry) if key else True
        kind = "local"
        scope_key = ""
        isolated_manager: Any | None = None
        private_kind = "session"
        private_key = _session_domain_key(key) if key else ""
        private_label = key
        if key and is_channel_session_key(key):
            label = _entry_label(entry, fallback=key)
            if _is_group_entry(entry):
                kind = "group"
                scope_key = _group_key_for_entry(entry, fallback=key)
                isolated_manager = self._isolated_manager("group", scope_key, label=label)
                private_kind = "group"
                private_key = scope_key
                private_label = label
            elif session_trust(key) == TRUST_OWNER:
                kind = "local"
                private_label = label
            else:
                kind = "dm"
                scope_key = _dm_key_for_entry(entry, fallback=key)
                isolated_manager = self._isolated_manager("dm", scope_key, label=label)
                private_kind = "dm"
                private_key = scope_key
                private_label = label
        if task:
            # 任务道：任务自己的私有域与发起会话的私有域并存；写入时 `private` 落任务域。
            task_domain_key = _task_domain_key(task)
        else:
            task_domain_key = ""
        return MemoryScopeView(
            session_key=key,
            kind=kind,
            local_manager=self.local_manager,
            isolated_manager=isolated_manager,
            scope_key=scope_key,
            include_local_memory=include_local,
            private_kind=private_kind,
            private_key=private_key,
            private_label=private_label,
            task_id=task,
            task_domain_key=task_domain_key,
            router=self,
        )

    def review_manager_for_session(self, session_key: Any) -> Any | None:
        """会话边界冲刷跟随复核域，隔离的本地会话与操作员私聊只查会话私有域。

        只有隔离域目录已经存在时才载入 manager，避免删掉一个从未写过记忆的
        会话时凭空建出一个空域。
        """
        key = str(session_key or "").strip()
        channel = is_channel_session_key(key)
        entry = self._entry_for_session(key) if channel else None
        if _is_group_entry(entry):
            return self._existing_isolated_manager(
                "group", _group_key_for_entry(entry, fallback=key), label=_entry_label(entry, fallback=key)
            )
        if not channel or session_trust(key) == TRUST_OWNER:
            if not effective_local_sync(key, entry=entry):
                return self.private_manager("session", _session_domain_key(key), label=key, create=False)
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
            children = sorted(self.private_root(kind).iterdir(), key=lambda item: item.name)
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
        try:
            root = self.private_root(kind) / scope_key
        except ValueError:
            return False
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
        return self.private_manager(kind, scope_key, label=label, create=False)

    def _isolated_manager(self, kind: str, scope_key: str, *, label: str) -> Any:
        manager = self.private_manager(kind, scope_key, label=label, create=True)
        if manager is None:  # pragma: no cover - 目录名非法才会走到
            raise ValueError(f"invalid memory domain: {kind}:{scope_key}")
        return manager

    def manager_for_domain(
        self,
        domain_key: Any,
        *,
        create: bool = False,
        read_only: bool = False,
    ) -> Any | None:
        """管理面按域键取管理器。

        域键：`global`（或空 / `local`）、`session:<session_key>`、`group:<scope>`、
        `dm:<scope>`、`task:<task_id>`。`read_only=True` 只用于列举与读投影：打开库但
        不建布局、不起 worker。
        """
        key = str(domain_key or "").strip()
        if not key or key.lower() in {"global", "local", "default"}:
            return self.local_manager
        kind, _, raw = key.partition(":")
        kind = str(kind or "").strip().lower()
        raw = str(raw or "").strip()
        if kind == "session":
            scope_key = _session_domain_key(raw)
        elif kind == "task":
            scope_key = _task_domain_key(raw)
        elif kind in {"group", "dm"}:
            scope_key = raw
        else:
            return None
        if kind in {"session", "task"} and raw != scope_key:
            # 域目录的磁盘发现产出的域键带的是目录名本身（`session:<scope_key>` /
            # `task:<scope_key>`），而这里按会话键/任务 id 重新派生一次目录名。派生名
            # 没落盘、raw 自己就是已存在的域目录时按目录名解析，否则这一域在聚合读面
            # 会被整列丢掉（读侧拿不到 manager 就跳过），写侧还会凭空建一个双重编码的空域。
            if not self._disk_scope_exists(kind, scope_key) and self._disk_scope_exists(kind, raw):
                scope_key = raw
        if not scope_key or not group_scope_name_ok(scope_key):
            return None
        if read_only:
            root = self.private_root(kind) / scope_key
            if not (root.is_dir() and not root.is_symlink()):
                return None
            return self._build_domain_manager(
                kind,
                scope_key,
                root,
                label=self._domain_label(kind, raw, scope_key),
                read_only=True,
            )
        return self.private_manager(
            kind,
            scope_key,
            label=self._domain_label(kind, raw, scope_key),
            create=create,
        )

    def _domain_label(self, kind: str, raw: str, scope_key: str) -> str:
        if kind in {"group", "dm"}:
            return self._scope_label(scope_key, kind)
        return raw or scope_key

    def list_domains(
        self,
        *,
        session_keys: list[str] | None = None,
        task_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """全部记忆域：全局 + 会话私有（本地会话/群/DM）+ 任务私有。

        只读：这里不创建管理器，避免管理页一打开就为每个域起一个 worker。`session_keys` /
        `task_ids` 用来把"还没有私有域"的会话/任务也列出来（它们的 `exists` 为假）。
        """
        domains: list[dict[str, Any]] = [
            {
                "domain": DOMAIN_GLOBAL,
                "domain_key": DOMAIN_GLOBAL,
                "kind": "global",
                "scope": "",
                "session_key": "",
                "task_id": "",
                "title": "全局记忆",
                "exists": True,
            }
        ]
        seen: set[str] = {DOMAIN_GLOBAL}
        try:
            from g3ku.runtime.external_sessions import get_external_session_registry

            entries = list(get_external_session_registry().list_entries() or [])
        except Exception:
            entries = []
        for entry in entries:
            kind = _entry_scope_kind(entry)
            session_key = str(getattr(entry, "session_key", "") or "").strip()
            if kind == "group":
                scope_key = _group_key_for_entry(entry, fallback=session_key)
            else:
                scope_key = _dm_key_for_entry(entry, fallback=session_key)
            if not scope_key:
                continue
            domain_key = f"{kind}:{scope_key}"
            if domain_key in seen:
                continue
            seen.add(domain_key)
            domains.append(
                {
                    "domain": DOMAIN_PRIVATE,
                    "domain_key": domain_key,
                    "kind": kind,
                    "scope": scope_key,
                    "session_key": session_key,
                    "task_id": "",
                    "title": _entry_label(entry, fallback=scope_key),
                    "exists": self._disk_scope_exists(kind, scope_key),
                }
            )
        for raw_session in list(session_keys or []):
            session_key = str(raw_session or "").strip()
            if not session_key or is_channel_session_key(session_key):
                continue
            domain_key = f"session:{session_key}"
            if domain_key in seen:
                continue
            seen.add(domain_key)
            scope_key = _session_domain_key(session_key)
            domains.append(
                {
                    "domain": DOMAIN_PRIVATE,
                    "domain_key": domain_key,
                    "kind": "session",
                    "scope": scope_key,
                    "session_key": session_key,
                    "task_id": "",
                    "title": session_key,
                    "exists": self._disk_scope_exists("session", scope_key),
                }
            )
        for raw_task in list(task_ids or []):
            task_id = str(raw_task or "").strip()
            if not task_id:
                continue
            domain_key = f"task:{task_id}"
            if domain_key in seen:
                continue
            seen.add(domain_key)
            scope_key = _task_domain_key(task_id)
            domains.append(
                {
                    "domain": DOMAIN_PRIVATE,
                    "domain_key": domain_key,
                    "kind": "task",
                    "scope": scope_key,
                    "session_key": "",
                    "task_id": task_id,
                    "title": task_id,
                    "exists": self._disk_scope_exists("task", scope_key),
                }
            )
        # 磁盘发现：配置包导入的域在注册表/会话目录里还没有条目，管理页仍要能查看与整理。
        # 目录名本身读不出出处，所以按已知会话键与任务 id 反查，把会话名与任务标题接回来。
        session_by_scope: dict[str, tuple[str, str]] = {}
        for entry in entries:
            known_session = str(getattr(entry, "session_key", "") or "").strip()
            if known_session:
                session_by_scope.setdefault(
                    _session_domain_key(known_session),
                    (known_session, _entry_label(entry, fallback=known_session)),
                )
        for raw_session in list(session_keys or []):
            known_session = str(raw_session or "").strip()
            if known_session:
                session_by_scope.setdefault(_session_domain_key(known_session), (known_session, known_session))
        task_id_by_scope = {
            _task_domain_key(str(raw_task or "").strip()): str(raw_task or "").strip()
            for raw_task in list(task_ids or [])
            if str(raw_task or "").strip()
        }
        for kind in ("group", "dm", "session", "task"):
            for scope_key in self._disk_scope_keys(kind):
                domain_key = f"{kind}:{scope_key}"
                if domain_key in seen:
                    continue
                session_key, session_title = session_by_scope.get(scope_key, ("", scope_key))
                task_id = task_id_by_scope.get(scope_key, "") if kind == "task" else ""
                # 同一个域可能已经按会话键 / 任务 id 那一形列过；再按目录名列一次只会在
                # 选择器里多出一条同名的行。
                if kind == "session" and session_key and f"session:{session_key}" in seen:
                    continue
                if kind == "task" and task_id and f"task:{task_id}" in seen:
                    continue
                seen.add(domain_key)
                domains.append(
                    {
                        "domain": DOMAIN_PRIVATE,
                        "domain_key": domain_key,
                        "kind": kind,
                        "scope": scope_key,
                        "session_key": session_key if kind == "session" else "",
                        "task_id": task_id,
                        "title": session_title if kind == "session" else scope_key,
                        "exists": True,
                    }
                )
        return domains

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


def _session_domain_key(session_key: Any) -> str:
    raw = str(session_key or "").strip() or "unknown"
    readable = safe_filename(raw.replace(":", "_")).strip("._")[:72] or "session"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"session-{readable}-{digest}"


def _task_domain_key(task_id: Any) -> str:
    raw = str(task_id or "").strip() or "unknown"
    readable = safe_filename(raw.replace(":", "_")).strip("._")[:72] or "task"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"task-{readable}-{digest}"


def _clone_config(config: Any) -> Any:
    clone = getattr(config, "model_copy", None)
    if callable(clone):
        return clone(deep=True)
    import copy

    return copy.deepcopy(config)


__all__ = [
    "DM_MEMORY_DIRNAME",
    "DOMAIN_GLOBAL",
    "DOMAIN_PRIVATE",
    "GROUP_MEMORY_DIRNAME",
    "GROUP_SCOPE_NAME_MAX",
    "MemoryScopeRouter",
    "MemoryScopeView",
    "SESSION_MEMORY_DIRNAME",
    "TASK_MEMORY_DIRNAME",
    "active_memory_scope_router",
    "group_scope_name_ok",
    "resolve_memory_view",
    "set_active_memory_scope_router",
    "tool_memory_view",
    "view_reads_local_memory",
]
