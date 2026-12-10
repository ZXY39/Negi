"""受保护进程台账：护栏按身份认人，不按命令行猜。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import protected_processes


@pytest.fixture()
def isolated_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("G3KU_DATA_DIR", str(tmp_path))
    data_root_module.reset_cache()
    protected_processes.reset_cache()
    try:
        yield tmp_path
    finally:
        data_root_module.reset_cache()
        protected_processes.reset_cache()


def _spawn_sleeper(seconds: int = 30) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"])


def _stop(process: subprocess.Popen) -> None:
    try:
        process.kill()
        process.wait(timeout=10)
    except Exception:
        pass


def test_register_protects_a_live_process(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    try:
        entry = protected_processes.register("test", sleeper.pid, source="spawn")
        assert entry is not None
        assert entry["pid"] == sleeper.pid
        assert entry["role"] == "test"
        assert protected_processes.is_protected(sleeper.pid) is True
        assert sleeper.pid in protected_processes.live_pids()
    finally:
        _stop(sleeper)


def test_register_refuses_a_dead_pid(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    _stop(sleeper)

    assert protected_processes.register("test", sleeper.pid, source="spawn") is None
    assert protected_processes.is_protected(sleeper.pid) is False


def test_unregister_removes_the_entry(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    try:
        protected_processes.register("test", sleeper.pid, source="spawn")
        protected_processes.unregister("test", sleeper.pid)

        assert protected_processes.is_protected(sleeper.pid) is False
    finally:
        _stop(sleeper)


def test_live_pids_drops_entries_whose_create_time_does_not_match(isolated_root: Path) -> None:
    """PID 被复用时，旧条目指向的已经不是当初那个进程，不能继续算保护。"""
    sleeper = _spawn_sleeper()
    try:
        protected_processes.register("test", sleeper.pid, source="spawn")
        entry_path = next(protected_processes._root().glob(f"test-{sleeper.pid}-*.json"))
        payload = entry_path.read_text(encoding="utf-8")
        entry_path.write_text(payload.replace('"create_time": ', '"create_time": 1.0, "old": '), encoding="utf-8")
        protected_processes.reset_cache()

        assert sleeper.pid not in protected_processes.live_pids()
        assert protected_processes.is_protected(sleeper.pid) is False
    finally:
        _stop(sleeper)


def test_refresh_ancestors_protects_the_parent_chain(isolated_root: Path) -> None:
    entries = protected_processes.refresh_ancestors()

    assert entries, "测试进程一定有父进程，祖先链不该为空"
    parent_pid = os.getppid() if hasattr(os, "getppid") else entries[0]["pid"]
    assert parent_pid in protected_processes.live_pids()


def test_protected_root_lives_under_the_data_root(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    try:
        protected_processes.register("test", sleeper.pid, source="spawn")

        assert protected_processes._root() == isolated_root / "protected-processes"
        assert any(protected_processes._root().glob(f"test-{sleeper.pid}-*.json"))
    finally:
        _stop(sleeper)
