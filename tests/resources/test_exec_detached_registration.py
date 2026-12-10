"""前台 exec 的脱离派生：扫描选择与登记。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from g3ku.agent.tools.shell import select_detached_pids
from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import owned_processes


@pytest.fixture()
def isolated_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("G3KU_DATA_DIR", str(tmp_path))
    data_root_module.reset_cache()
    try:
        yield tmp_path
    finally:
        data_root_module.reset_cache()


def _spawn_sleeper(seconds: int = 30) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"])


def _stop(process: subprocess.Popen) -> None:
    try:
        process.kill()
        process.wait(timeout=10)
    except Exception:
        pass


def test_select_detached_pids_keeps_only_new_survivors_from_the_shell_tree() -> None:
    rows = [
        {"pid": 100, "ppid": 1, "create_time": 1000.0},
        {"pid": 101, "ppid": 100, "create_time": 2000.0},
        {"pid": 102, "ppid": 100, "create_time": 10.0},      # 早于本次调用，不认
        {"pid": 103, "ppid": 101, "create_time": 2001.0},    # 孙进程仍要收
        {"pid": 104, "ppid": 101, "create_time": 2002.0},    # 受保护进程
    ]

    pids, dropped = select_detached_pids(
        rows,
        shell_pid=100,
        started_at=1990.0,
        is_protected=lambda pid: pid == 104,
    )

    assert pids == [101, 103]
    assert dropped == 0


def test_select_detached_pids_truncates_at_the_limit() -> None:
    rows = [{"pid": 100, "ppid": 1, "create_time": 1000.0}]
    for offset in range(5):
        rows.append({"pid": 200 + offset, "ppid": 100, "create_time": 2000.0 + offset})

    pids, dropped = select_detached_pids(rows, shell_pid=100, started_at=1990.0, limit=2)

    assert pids == [200, 201]
    assert dropped == 3


def test_register_detached_tree_marks_origin_and_truncates_the_command(isolated_root: Path) -> None:
    first = _spawn_sleeper()
    second = _spawn_sleeper()
    try:
        entries = owned_processes.register_detached_tree(
            scope="session:web:s1",
            session_key="web:s1",
            actor_role="ceo",
            pids=[first.pid, second.pid],
            cmd="x" * 400,
            limit=1,
        )

        assert len(entries) == 1
        entry = entries[0]
        assert entry["origin"] == "detached-scan"
        assert len(entry["cmd"]) == 200
        assert entry["label"].startswith("detached: ")
        assert owned_processes.find("session:web:s1", first.pid) is not None
    finally:
        _stop(first)
        _stop(second)


def test_register_detached_tree_skips_dead_pids(isolated_root: Path) -> None:
    sleeper = _spawn_sleeper()
    _stop(sleeper)

    entries = owned_processes.register_detached_tree(
        scope="session:web:s1",
        session_key="web:s1",
        pids=[sleeper.pid],
        cmd="python x.py",
    )

    assert entries == []


@pytest.mark.skipif(sys.platform != "win32", reason="Start-Process 是 Windows 语义")
def test_foreground_start_process_child_is_registered_and_killable(
    isolated_root: Path, tmp_path: Path
) -> None:
    """前台 exec 里用手工脱离写法起的进程：收尾时登记，之后 process_kill 能收。"""
    import asyncio
    import json

    from g3ku.agent.tools.shell import ExecTool

    script = tmp_path / "detached_sleeper.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    command = (
        f"Start-Process -FilePath '{sys.executable}' -ArgumentList '{script}' -WindowStyle Hidden; "
        "Write-Output started"
    )

    payload = json.loads(
        asyncio.run(ExecTool().execute(command=command, __g3ku_runtime={"session_key": "web:shared"}))
    )

    notes = " ".join(payload.get("notes") or [])
    entries = owned_processes.list_owned("session:web:shared")
    try:
        assert entries, notes
        entry = entries[0]
        assert entry["origin"] == "detached-scan"
        assert "已登记本次调用派生的" in notes

        result = owned_processes.kill_owned("session:web:shared", int(entry["pid"]))
        assert result["ok"] is True
    finally:
        for entry in entries:
            try:
                owned_processes.kill_owned("session:web:shared", int(entry["pid"]))
            except Exception:
                pass
