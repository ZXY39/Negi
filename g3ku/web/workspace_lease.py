"""Workspace-level runtime lease.

One workspace has at most one web runtime that is allowed to run
side-effectful boot lanes: queued follow-up replay, interrupted-turn
recovery, shutdown-paused resume, outbox replay, QQ bridges and the tray
icon. Ownership is an exclusive lock on ``<workspace>/.g3ky/start.lock``;
the lock holder's pid, port and a random token are written into the file.

Workspace resolution order (kept intentionally small):

1. ``G3KU_WORKSPACE_DIR`` — explicit override for isolated instances
2. ``workspace_path`` from the loaded runtime config
3. process cwd

A second process that cannot take the lock refuses to start unless
``G3KU_ALLOW_SECONDARY=1`` (emergency rollback: behave like the old code
and run every lane, side effects included).
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any

from g3ku.deployment.workspace_dir import WORKSPACE_DIR_ENV, env_workspace_dir

ALLOW_SECONDARY_ENV = "G3KU_ALLOW_SECONDARY"
OWNER_TOKEN_ENV = "G3KU_WEB_OWNER_TOKEN"
OWNER_PORT_ENV = "G3KU_WEB_OWNER_PORT"
LOCK_RELATIVE = Path(".g3ku") / "start.lock"
OWNER_FILENAME = "start.owner.json"

_TRUE = frozenset({"1", "true", "yes", "on"})

_handle = None
_lock_path: Path | None = None


def workspace_dir() -> Path:
    override = env_workspace_dir()
    if override is not None:
        return override
    try:
        from g3ku.config.live_runtime import get_runtime_config

        config = get_runtime_config(force=False)[0]
        configured = getattr(config, "workspace_path", None)
        if configured:
            return Path(configured).expanduser().resolve()
    except Exception:
        pass
    return Path.cwd().resolve()


def lock_path(workspace: Path | None = None) -> Path:
    return (workspace or workspace_dir()) / LOCK_RELATIVE


def owner_path(workspace: Path | None = None) -> Path:
    """Readable sidecar with the current holder's pid/port/token.

    The lock file itself cannot be read by a second process on Windows while
    byte 0 is locked, so the holder publishes its identity in this file.
    """
    return lock_path(workspace).parent / OWNER_FILENAME


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except Exception:
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def read_metadata(path: Path | None = None) -> dict[str, Any]:
    if path is not None:
        return _read_json(path)
    data = _read_json(owner_path())
    if data:
        return data
    # 旧版本把元数据写在锁文件本身；读得到就用它，读不到（字节区间被锁）
    # 就返回空，调用方仍能按"已被占用"拒绝启动。
    return _read_json(lock_path())


def allow_secondary() -> bool:
    return str(os.getenv(ALLOW_SECONDARY_ENV, "") or "").strip().lower() in _TRUE


def holds() -> bool:
    return _handle is not None


def current_lock_path() -> Path | None:
    return _lock_path


def try_acquire(*, port: int = 0) -> tuple[bool, dict[str, Any]]:
    """Try to become the workspace owner.

    Returns ``(acquired, metadata)``. On failure ``metadata`` describes the
    current holder when it could be read (``{}`` otherwise).
    """
    global _handle, _lock_path
    if _handle is not None:
        return True, read_metadata()

    path = lock_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        return False, {}
    handle = path.open("a+", encoding="utf-8")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            handle.close()
        except Exception:
            pass
        return False, read_metadata()

    metadata = {
        "pid": os.getpid(),
        "port": int(port or 0),
        "root": str(path.parent.parent),
        "token": secrets.token_urlsafe(16),
    }
    try:
        owner = owner_path()
        temp = owner.with_suffix(".tmp")
        temp.write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, owner)
    except Exception:
        pass

    _handle = handle
    _lock_path = path
    return True, metadata


def release() -> None:
    global _handle, _lock_path
    handle = _handle
    _handle = None
    _lock_path = None
    if handle is None:
        return
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass
    try:
        owner_path().unlink()
    except Exception:
        pass


def owner_from_env() -> bool:
    """True when this process is a ``--reload`` child of the lock holder."""
    token = str(os.getenv(OWNER_TOKEN_ENV, "") or "").strip()
    port = str(os.getenv(OWNER_PORT_ENV, "") or "").strip()
    if not token or not port:
        return False
    metadata = read_metadata()
    if str(metadata.get("token") or "") != token:
        return False
    if str(metadata.get("port") or "") != port:
        return False
    # 环境变量会被工具派生的子孙进程继承，光看 token 不够：只有直接父进程
    # 就是持锁者时才认（uvicorn --reload 的子进程正是这种关系）。
    try:
        if os.getppid() != int(metadata.get("pid") or 0):
            return False
    except Exception:
        return False
    return True


def owns_workspace() -> bool:
    return holds() or owner_from_env() or allow_secondary()


def ensure_owned(*, port: int = 0) -> dict[str, Any]:
    """Guarantee this process may run the workspace's side-effect lanes.

    Acquisition order: already holding the lock, valid reload-child
    credentials, then a fresh lock attempt. When the workspace is taken and
    ``G3KU_ALLOW_SECONDARY=1`` is set the call returns ``{}`` so the caller
    keeps the old behaviour; otherwise it raises ``RuntimeError``.
    """
    if holds():
        return read_metadata()
    if owner_from_env():
        return read_metadata()
    acquired, metadata = try_acquire(port=port)
    if acquired:
        return metadata
    if allow_secondary():
        return {}
    target = lock_path()
    pid = metadata.get("pid", "unknown")
    holder_port = metadata.get("port", "unknown")
    raise RuntimeError(
        "another web runtime already owns this workspace "
        f"(pid={pid}, port={holder_port}, lock={target}); "
        f"set {WORKSPACE_DIR_ENV} to run a separate workspace, "
        f"or {ALLOW_SECONDARY_ENV}=1 to start anyway"
    )
