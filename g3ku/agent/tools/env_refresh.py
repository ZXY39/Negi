"""Refresh the running process PATH from the operating system environment.

长驻进程在启动那一刻就拿到一份环境快照，之后注册表（或 `setx`）里改过的 PATH
不会自动进来。这个工具把 Windows 注册表里的 Machine / User PATH 重新读出来，
与当前进程 PATH 合并去重后写回 `os.environ`，让随后的 `shutil.which` 探测和
`exec` 起的子进程立刻看到新目录，不必重启宿主进程。
"""

from __future__ import annotations

import json
import os
import shutil
from typing import Any, Iterable

from g3ku.agent.tools.base import Tool

_DESCRIPTION = (
    "Re-read the OS PATH into this running process so newly installed CLIs resolve "
    "without a restart; supports dry_run, extra_dirs and probe_bins."
)

_MAX_REPORTED_ENTRIES = 20

_MACHINE_ENVIRONMENT_KEY = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
_USER_ENVIRONMENT_KEY = "Environment"


def _split_path(value: str) -> list[str]:
    """按当前平台的路径分隔符切分，去掉空项与引用时带上的引号。"""
    if not value:
        return []
    parts = str(value).split(os.pathsep)
    return [part.strip().strip('"') for part in parts if part.strip()]


def _dedupe(entries: Iterable[str], *, case_insensitive: bool) -> list[str]:
    """保留首次出现的顺序去重；Windows 路径大小写不敏感。"""
    seen: set[str] = set()
    result: list[str] = []
    for entry in entries:
        text = str(entry or "").strip().strip('"')
        if not text:
            continue
        key = os.path.normcase(text) if case_insensitive else text
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def compose_path(
    *,
    machine: str,
    user: str,
    current: str,
    extra: Iterable[str] = (),
    case_insensitive: bool = os.name == "nt",
) -> list[str]:
    """拼出刷新后的 PATH 条目序列，顺序为 Machine → User → extra → 当前进程。

    当前进程里的条目排在最后：它已经包含运行时注入的 Python / 项目目录，
    追加式合并不覆盖这些条目的顺序语义。
    """
    entries: list[str] = []
    entries.extend(_split_path(machine))
    entries.extend(_split_path(user))
    entries.extend(str(item or "") for item in extra)
    entries.extend(_split_path(current))
    return _dedupe(entries, case_insensitive=case_insensitive)


def _read_registry_path(root: Any, subkey: str) -> str:
    """读一条注册表 PATH；不存在或无权读取时返回空串。"""
    import winreg

    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ) as key:
            raw, _kind = winreg.QueryValueEx(key, "Path")
    except OSError:
        return ""
    return os.path.expandvars(str(raw or ""))


def read_windows_paths() -> tuple[str, str]:
    """返回 (machine_path, user_path)；非 Windows 平台返回两个空串。"""
    if os.name != "nt":
        return "", ""
    import winreg

    machine = _read_registry_path(winreg.HKEY_LOCAL_MACHINE, _MACHINE_ENVIRONMENT_KEY)
    user = _read_registry_path(winreg.HKEY_CURRENT_USER, _USER_ENVIRONMENT_KEY)
    return machine, user


def _normalize_strings(values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        return [values]
    if not isinstance(values, (list, tuple)):
        return []
    return [str(item) for item in values if str(item or "").strip()]


def _probe(bin_names: Iterable[str]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for name in bin_names:
        text = str(name or "").strip()
        if not text or text in resolved:
            continue
        resolved[text] = shutil.which(text) or ""
    return resolved


class EnvRefreshTool(Tool):
    # 纯内存合并动作，瞬时完成，不向模型暴露统一 timeout_seconds 参数。
    hide_universal_timeout_parameter = True

    @property
    def name(self) -> str:
        return "env_refresh"

    @property
    def description(self) -> str:
        return _DESCRIPTION

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "dry_run": {
                    "type": "boolean",
                    "description": (
                        "When true, only report what the refreshed PATH would look like; "
                        "os.environ is left untouched."
                    ),
                },
                "extra_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Additional directories appended after the registry entries, "
                        "e.g. an externaltools node_modules/.bin folder."
                    ),
                },
                "probe_bins": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Command names to resolve with shutil.which after the refresh, "
                        "such as agent-browser; results come back in probes."
                    ),
                },
            },
            "required": [],
        }

    async def execute(
        self,
        dry_run: bool = False,
        extra_dirs: Any = None,
        probe_bins: Any = None,
        **kwargs: Any,
    ) -> str:
        requested_extra = _normalize_strings(extra_dirs)
        requested_probes = _normalize_strings(probe_bins)

        if os.name != "nt":
            return json.dumps(
                {
                    "ok": False,
                    "status": "unsupported_platform",
                    "message": (
                        "env_refresh only re-reads the Windows registry PATH; run it on "
                        "Windows, or export PATH in the launcher on other platforms."
                    ),
                    "probes": _probe(requested_probes),
                },
                ensure_ascii=False,
            )

        machine, user = read_windows_paths()
        current = os.environ.get("PATH", "")
        before = _split_path(current)
        before_keys = {os.path.normcase(entry) for entry in before}
        merged = compose_path(machine=machine, user=user, current=current, extra=requested_extra)
        new_path = os.pathsep.join(merged)

        applied = False
        if not dry_run and new_path and new_path != current:
            os.environ["PATH"] = new_path
            applied = True

        added = [entry for entry in merged if os.path.normcase(entry) not in before_keys]
        payload: dict[str, Any] = {
            "ok": True,
            "status": "refreshed" if applied else ("dry_run" if dry_run else "unchanged"),
            "applied": applied,
            "dry_run": bool(dry_run),
            "entries_before": len(before),
            "entries_after": len(merged),
            "added_count": len(added),
            "added": added[:_MAX_REPORTED_ENTRIES],
            "probes": _probe(requested_probes),
        }
        if len(added) > _MAX_REPORTED_ENTRIES:
            payload["added_truncated"] = True
        return json.dumps(payload, ensure_ascii=False)
