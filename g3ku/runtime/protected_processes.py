"""运行时的受保护进程台账。

宿主进程护栏判「能不能终止一个进程」时，应该查身份，不该猜命令行。web 运行时、
托管 worker、托盘在启动或派生的那一刻把自己的 pid + create_time 写进这份台账，
终止判定只认台账上的身份（外加运行时自身与祖先链）。

三条边界：

- 只保护登记在案的进程**本身**，不按「受保护者的后代」扩散：否则 exec 子进程
  （运行时的子进程）也会被保护，模型连自己命令起的进程都杀不掉。
- create_time 不符 = 不是当初那个进程（PID 被复用），条目按失效处理，不保护。
- 台账读失败 / 目录不存在时，调用方退回旧的命令行启发式，并维持 fail-closed。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

_SUFFIX = ".json"
_CACHE_TTL_SECONDS = 2.0

_cache: tuple[float, frozenset[int]] | None = None


def _root() -> Path:
    from g3ku.deployment.data_root import data_root

    return Path(data_root()) / "protected-processes"


def _psutil() -> Any | None:
    try:
        import psutil  # noqa: PLC0415 - optional at import time

        return psutil
    except Exception:
        return None


def reset_cache() -> None:
    """测试与注册/注销后清缓存；生产调用无需手动调用。"""
    global _cache
    _cache = None


def _safe_role(role: str) -> str:
    text = re.sub(r"[^a-z0-9_-]+", "-", str(role or "").strip().lower()).strip("-")
    return text or "process"


def _process_create_time(pid: int) -> float | None:
    psutil = _psutil()
    if psutil is None:
        return None
    try:
        return float(psutil.Process(int(pid)).create_time())
    except Exception:
        return None


def _is_alive(pid: int) -> bool:
    psutil = _psutil()
    if psutil is None:
        return False
    try:
        return bool(psutil.pid_exists(int(pid)))
    except Exception:
        return False


def _identity_ok(pid: int, create_time: float) -> bool:
    if pid <= 0 or create_time <= 0:
        return False
    if not _is_alive(pid):
        return False
    actual = _process_create_time(pid)
    if actual is None:
        return False
    return abs(actual - create_time) < 1.0


def _entry_path(role: str, pid: int, create_time: float) -> Path:
    stamp = f"{float(create_time):.3f}".replace(".", "_")
    return _root() / f"{_safe_role(role)}-{int(pid)}-{stamp}{_SUFFIX}"


def register(
    role: str,
    pid: int | None = None,
    *,
    source: str = "startup",
    cmd: str = "",
) -> dict[str, Any] | None:
    """登记一个受保护进程；取不到创建时间（进程刚死/无权限）时返回 None。"""
    try:
        target = int(pid if pid is not None else os.getpid())
    except (TypeError, ValueError):
        return None
    create_time = _process_create_time(target)
    if not create_time:
        return None
    entry = {
        "role": _safe_role(role),
        "pid": target,
        "create_time": create_time,
        "cmd": str(cmd or "")[:200],
        "owner_pid": os.getpid(),
        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": str(source or "startup"),
    }
    try:
        path = _entry_path(role, target, create_time)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return None
    reset_cache()
    return entry


def unregister(role: str, pid: int) -> None:
    try:
        pattern = f"{_safe_role(role)}-{int(pid)}-*{_SUFFIX}"
    except (TypeError, ValueError):
        return
    for path in _root().glob(pattern):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
    reset_cache()


def live_pids() -> set[int]:
    """仍有效的受保护 pid；身份不符或已退出的条目顺手清掉。"""
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < _CACHE_TTL_SECONDS:
        return set(_cache[1])
    pids: set[int] = set()
    try:
        paths = sorted(_root().glob(f"*{_SUFFIX}"))
    except OSError:
        paths = []
    for path in paths:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            entry = None
        pid = 0
        create_time = 0.0
        if isinstance(entry, dict):
            try:
                pid = int(entry.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            try:
                create_time = float(entry.get("create_time") or 0.0)
            except (TypeError, ValueError):
                create_time = 0.0
        if pid <= 0 or not _identity_ok(pid, create_time):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        pids.add(pid)
    _cache = (now, frozenset(pids))
    return pids


def is_protected(pid: int) -> bool:
    try:
        return int(pid) in live_pids()
    except (TypeError, ValueError):
        return False


def refresh_ancestors(role: str = "ancestor") -> list[dict[str, Any]]:
    """把当前进程的父链逐级登记：launcher / supervisor / 启动器 shell 都在里面。"""
    psutil = _psutil()
    if psutil is None:
        return []
    try:
        parents = list(psutil.Process(os.getpid()).parents())
    except Exception:
        return []
    entries: list[dict[str, Any]] = []
    for parent in parents:
        try:
            pid = int(parent.pid)
        except Exception:
            continue
        if is_protected(pid):
            continue
        try:
            cmd = " ".join(parent.cmdline())[:200]
        except Exception:
            cmd = ""
        entry = register(role, pid, source="ancestor-refresh", cmd=cmd)
        if entry:
            entries.append(entry)
    return entries
