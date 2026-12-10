"""宿主进程终止护栏：保护集来自台账，不靠命令行猜。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from g3ku.agent.tools import host_process_guard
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


def test_registered_process_cannot_be_stopped_by_literal_pid(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    try:
        protected_processes.register("test", sleeper.pid, source="spawn")

        assert host_process_guard.should_block(f"Stop-Process -Id {sleeper.pid} -Force") is True
    finally:
        _stop(sleeper)


def test_unregistered_process_keeps_the_old_allow_verdict(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    try:
        assert host_process_guard.should_block(f"Stop-Process -Id {sleeper.pid} -Force") is False
    finally:
        _stop(sleeper)


def test_unregistering_restores_the_allow_verdict(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    try:
        protected_processes.register("test", sleeper.pid, source="spawn")
        protected_processes.unregister("test", sleeper.pid)

        assert host_process_guard.should_block(f"Stop-Process -Id {sleeper.pid} -Force") is False
    finally:
        _stop(sleeper)


def test_identity_mismatch_entry_does_not_protect(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    try:
        protected_processes.register("test", sleeper.pid, source="spawn")
        entry_path = next(protected_processes._root().glob(f"test-{sleeper.pid}-*.json"))
        payload = entry_path.read_text(encoding="utf-8")
        entry_path.write_text(payload.replace('"create_time": ', '"create_time": 1.0, "old": '), encoding="utf-8")
        protected_processes.reset_cache()

        assert host_process_guard.should_block(f"Stop-Process -Id {sleeper.pid} -Force") is False
    finally:
        _stop(sleeper)


def test_runtime_itself_stays_protected(isolated_root: Path) -> None:
    assert host_process_guard.should_block(f"Stop-Process -Id {os.getpid()} -Force") is True
    assert host_process_guard.should_block("Stop-Process -Name python") is True
    assert host_process_guard.should_block("Get-Process python | Stop-Process") is True
