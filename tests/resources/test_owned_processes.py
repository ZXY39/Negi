from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from g3ku.agent.tools.process_control import ProcessKillTool
from g3ku.agent.tools.shell import ExecTool
from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import owned_processes
from g3ku.runtime.tool_jobs import ToolJobRunner, build_owned_process_event_payload

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def isolated_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("G3KU_DATA_DIR", str(tmp_path))
    data_root_module.reset_cache()
    try:
        yield tmp_path
    finally:
        data_root_module.reset_cache()


def _spawn_sleeper(seconds: int = 60) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"])


def _wait_gone(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not owned_processes.is_alive(pid):
            return True
        time.sleep(0.1)
    return False


def test_scope_key_separates_session_and_task() -> None:
    assert owned_processes.scope_key(session_key="web:ceo-1") == "session:web:ceo-1"
    assert owned_processes.scope_key(session_key="web:ceo-1", task_id="t-1") == "task:t-1"
    assert owned_processes.scope_key(session_key="") == "session:web:shared"


def test_process_kill_manifest_is_a_candidate_granted_to_ceo_and_execution() -> None:
    manifest = yaml.safe_load(
        (REPO_ROOT / "tools" / "process_kill" / "resource.yaml").read_text(encoding="utf-8")
    )

    assert manifest["name"] == "process_kill"
    # 走水合：作为候选工具暴露，不进常驻 tools[]。
    assert manifest["exposure"] == {"agent": True, "main_runtime": True}
    assert manifest["governance"]["allowed_roles"] == ["ceo", "execution"]
    assert manifest["parameters"]["required"] == []
    properties = manifest["parameters"]["properties"]
    assert properties["pid"]["type"] == "integer"
    assert properties["pids"]["type"] == "array"
    assert properties["pids"]["items"]["type"] == "integer"
    assert (REPO_ROOT / "tools" / "process_kill" / "toolskills" / "SKILL.md").exists()


def test_exec_manifest_exposes_background() -> None:
    manifest = yaml.safe_load(
        (REPO_ROOT / "tools" / "exec" / "resource.yaml").read_text(encoding="utf-8")
    )

    assert "background" in manifest["parameters"]["properties"]
    assert "purpose" in manifest["parameters"]["properties"]
    assert manifest["parameters"]["required"] == ["command"]


def test_register_find_drop_roundtrip(isolated_root: Path) -> None:
    scope = owned_processes.scope_key(session_key="web:ceo-1")
    process = _spawn_sleeper()
    try:
        entry = owned_processes.register(
            scope=scope,
            pid=process.pid,
            cmd="sleep",
            log_path=str(isolated_root / "x.log"),
            session_key="web:ceo-1",
        )
        assert entry["pid"] == process.pid
        assert entry["create_time"] > 0
        assert entry["node_id"] == ""
        assert entry["owner_create_time"] > 0

        found = owned_processes.find(scope, process.pid)
        assert found is not None
        assert found["cmd"] == "sleep"

        listed = owned_processes.list_owned(scope)
        assert [item["pid"] for item in listed] == [process.pid]

        owned_processes.drop(scope, process.pid)
        assert owned_processes.find(scope, process.pid) is None
        assert owned_processes.list_owned(scope) == []
    finally:
        process.kill()
        process.wait(timeout=10)


def test_scope_isolation_rejects_foreign_pid(isolated_root: Path) -> None:
    owner_scope = owned_processes.scope_key(session_key="web:ceo-1")
    other_scope = owned_processes.scope_key(session_key="web:ceo-2")
    process = _spawn_sleeper()
    try:
        owned_processes.register(
            scope=owner_scope,
            pid=process.pid,
            cmd="sleep",
            log_path="",
            session_key="web:ceo-1",
        )
        result = owned_processes.kill_owned(other_scope, process.pid)
        assert result["ok"] is False
        assert result["reason"] == "not_owned"
        assert owned_processes.is_alive(process.pid)
    finally:
        owned_processes.drop(owner_scope, process.pid)
        process.kill()
        process.wait(timeout=10)


def test_kill_owned_terminates_tree_and_drops_entry(isolated_root: Path) -> None:
    scope = owned_processes.scope_key(session_key="web:ceo-1")
    process = _spawn_sleeper()
    owned_processes.register(
        scope=scope,
        pid=process.pid,
        cmd="sleep",
        log_path="",
        session_key="web:ceo-1",
    )

    result = owned_processes.kill_owned(scope, process.pid)

    assert result["ok"] is True
    assert result["reason"] == "terminated"
    assert _wait_gone(process.pid)
    assert owned_processes.find(scope, process.pid) is None


def test_kill_owned_refuses_entry_without_identity(
    isolated_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = owned_processes.scope_key(session_key="web:ceo-1")
    process = _spawn_sleeper()
    try:
        with monkeypatch.context() as patcher:
            patcher.setattr(owned_processes, "process_create_time", lambda pid: None)
            owned_processes.register(
                scope=scope,
                pid=process.pid,
                cmd="sleep",
                log_path="",
                session_key="web:ceo-1",
            )

        result = owned_processes.kill_owned(scope, process.pid)

        assert result["ok"] is False
        assert result["reason"] == "identity_mismatch"
        assert owned_processes.is_alive(process.pid)
    finally:
        process.kill()
        process.wait(timeout=10)


def test_reap_scope_kills_every_owned_process(isolated_root: Path) -> None:
    scope = owned_processes.scope_key(session_key="web:ceo-1")
    first = _spawn_sleeper()
    second = _spawn_sleeper()
    for process in (first, second):
        owned_processes.register(
            scope=scope,
            pid=process.pid,
            cmd="sleep",
            log_path="",
            session_key="web:ceo-1",
        )

    result = owned_processes.reap_scope(scope)

    # 返回逐项裁决：killed 是确认终止的 PID，失败保留对象与原因（逐项合同）。
    assert sorted(result["killed"]) == sorted([first.pid, second.pid])
    assert result["failed"] == []
    assert sorted(item["pid"] for item in result["items"]) == sorted([first.pid, second.pid])
    assert _wait_gone(first.pid)
    assert _wait_gone(second.pid)
    assert owned_processes.list_owned(scope) == []


def test_reap_scope_filters_by_node_and_keeps_failures(isolated_root: Path) -> None:
    """节点集合过滤：只回收归属节点；kill 未完成时保留条目并如实上报失败。"""
    scope = owned_processes.scope_key(session_key="", task_id="task:reap-filter")
    first = _spawn_sleeper()
    second = _spawn_sleeper()
    owned_processes.register(
        scope=scope, pid=first.pid, cmd="sleep", log_path="",
        session_key="", task_id="task:reap-filter", node_id="node:a",
    )
    owned_processes.register(
        scope=scope, pid=second.pid, cmd="sleep", log_path="",
        session_key="", task_id="task:reap-filter", node_id="node:b",
    )
    try:
        result = owned_processes.reap_scope(scope, node_ids=["node:a"])
        assert sorted(result["killed"]) == [first.pid]
        assert second.pid not in [item["pid"] for item in result["items"]]
        assert _wait_gone(first.pid)
        assert owned_processes.is_alive(second.pid)
    finally:
        second.kill()
        second.wait(timeout=10)


def test_kill_owned_keeps_entry_when_termination_not_confirmed(isolated_root: Path, monkeypatch) -> None:
    """kill_failed 不得 drop：登记保留在盘上，结果带诊断（§4.4）。"""
    from g3ku.utils import process_tree

    scope = owned_processes.scope_key(session_key="web:ceo-1")
    process = _spawn_sleeper()
    try:
        owned_processes.register(
            scope=scope,
            pid=process.pid,
            cmd="sleep",
            log_path="",
            session_key="web:ceo-1",
        )
        monkeypatch.setattr(
            owned_processes,
            "kill_process_tree_pid_checked",
            lambda pid: process_tree.ProcessTreeKillResult(
                initiated=True,
                terminated=False,
                reason="process_still_alive",
                detail="taskkill exit=0 but verification failed",
            ),
        )
        result = owned_processes.kill_owned(scope, process.pid)
        assert result["ok"] is False
        assert result["reason"] == "kill_failed"
        assert result["detail"]
        # 条目保留：追踪对象没有被停止失败抹掉。
        assert owned_processes.find(scope, process.pid) is not None
    finally:
        process.kill()
        process.wait(timeout=10)


def test_exec_background_requires_purpose() -> None:
    tool = ExecTool()

    missing = tool.validate_params({"command": "sleep 1", "background": True})
    assert any("purpose is required" in error for error in missing)

    too_long = tool.validate_params(
        {"command": "sleep 1", "background": True, "purpose": "x" * 121}
    )
    assert any("<=120" in error for error in too_long)

    assert tool.validate_params(
        {"command": "sleep 1", "background": True, "purpose": "dev server"}
    ) == []
    assert tool.validate_params({"command": "sleep 1"}) == []


@pytest.mark.asyncio
async def test_process_kill_is_scoped_to_the_calling_node(isolated_root: Path) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key, task_id="task:abc")
    process = _spawn_sleeper()
    try:
        owned_processes.register(
            scope=scope,
            pid=process.pid,
            cmd="sleep",
            log_path="",
            session_key=session_key,
            task_id="task:abc",
            node_id="node:a",
            label="node a service",
        )

        foreign = json.loads(
            await ProcessKillTool().execute(
                pid=process.pid,
                __g3ku_runtime={
                    "session_key": session_key,
                    "task_id": "task:abc",
                    "node_id": "node:b",
                    "actor_role": "execution",
                },
            )
        )
        assert foreign["ok"] is False
        assert foreign["status"] == "not_owned"
        assert foreign["owned_processes"] == []
        assert owned_processes.is_alive(process.pid)

        own = json.loads(
            await ProcessKillTool().execute(
                pid=process.pid,
                __g3ku_runtime={
                    "session_key": session_key,
                    "task_id": "task:abc",
                    "node_id": "node:a",
                    "actor_role": "execution",
                },
            )
        )
        assert own["ok"] is True
        assert own["purpose"] == "node a service"
        assert _wait_gone(process.pid)
    finally:
        owned_processes.drop(scope, process.pid)
        process.kill()
        process.wait(timeout=10)


def test_readopt_orphans_takes_over_live_processes_of_dead_owners(isolated_root: Path) -> None:
    orphan_scope = owned_processes.scope_key(session_key="web:old")
    live_scope = owned_processes.scope_key(session_key="web:live")
    orphan = _spawn_sleeper()
    live = _spawn_sleeper()
    try:
        owned_processes.register(
            scope=orphan_scope,
            pid=orphan.pid,
            cmd="sleep",
            log_path="",
            session_key="web:old",
            owner_pid=999_999_999,
        )
        owned_processes.register(
            scope=live_scope,
            pid=live.pid,
            cmd="sleep",
            log_path="",
            session_key="web:live",
        )

        readopted = owned_processes.readopt_orphans(os.getpid())

        assert [entry["pid"] for entry in readopted] == [orphan.pid]
        assert owned_processes.is_alive(orphan.pid)
        assert owned_processes.is_alive(live.pid)
        # 活进程不杀：条目保留，owner 改写成新运行时；不产生退出凭证。
        entry = owned_processes.find(orphan_scope, orphan.pid)
        assert entry is not None
        assert entry["owner_pid"] == os.getpid()
        assert owned_processes.list_notices() == []
        live_entry = owned_processes.find(live_scope, live.pid)
        assert live_entry is not None
        assert live_entry["owner_pid"] == os.getpid()
    finally:
        owned_processes.drop(orphan_scope, orphan.pid)
        owned_processes.drop(live_scope, live.pid)
        orphan.kill()
        orphan.wait(timeout=10)
        live.kill()
        live.wait(timeout=10)


def test_readopt_orphans_marks_already_exited_processes(isolated_root: Path) -> None:
    scope = owned_processes.scope_key(session_key="", task_id="task:gone")
    process = subprocess.Popen([sys.executable, "-c", "print('done')"])
    process.wait(timeout=30)
    owned_processes.register(
        scope=scope,
        pid=process.pid,
        cmd="python probe.py",
        log_path="",
        session_key="web:old",
        task_id="task:gone",
        node_id="node:a",
        owner_pid=999_999_999,
        label="already gone",
    )

    readopted = owned_processes.readopt_orphans(os.getpid())

    assert readopted == []
    notices = owned_processes.list_notices()
    assert [(n["pid"], n["exit_reason"]) for n in notices] == [(process.pid, "process_gone")]
    for notice in notices:
        owned_processes.drop_notice(notice["_notice_path"])


def test_mark_notice_keep_entry_preserves_a_live_process(isolated_root: Path) -> None:
    scope = owned_processes.scope_key(session_key="web:survivor")
    process = _spawn_sleeper()
    try:
        owned_processes.register(
            scope=scope,
            pid=process.pid,
            cmd="sleep",
            log_path="",
            session_key="web:survivor",
            owner_pid=999_999_999,
        )

        assert owned_processes.mark_notice(
            scope, process.pid, exit_reason="survived_restart", keep_entry=True
        )

        assert owned_processes.find(scope, process.pid) is not None
        notices = owned_processes.list_notices()
        assert [(n["pid"], n["exit_reason"]) for n in notices] == [
            (process.pid, "survived_restart")
        ]
        for notice in notices:
            owned_processes.drop_notice(notice["_notice_path"])
    finally:
        owned_processes.drop(scope, process.pid)
        process.kill()
        process.wait(timeout=10)


def test_list_survived_notices_returns_live_entries_and_clears_stale(
    isolated_root: Path,
) -> None:
    scope = owned_processes.scope_key(session_key="", task_id="task:survive")
    live = _spawn_sleeper()
    dead = subprocess.Popen([sys.executable, "-c", "print('done')"])
    dead.wait(timeout=30)
    other_node = _spawn_sleeper()
    try:
        for pid, node_id in (
            (live.pid, "node:a"),
            (dead.pid, "node:a"),
            (other_node.pid, "node:b"),
        ):
            owned_processes.register(
                scope=scope,
                pid=pid,
                cmd="sleep",
                log_path="",
                session_key="web:survive",
                task_id="task:survive",
                node_id=node_id,
                owner_pid=999_999_999,
            )
            assert owned_processes.mark_notice(
                scope, pid, exit_reason="survived_restart", keep_entry=True
            )

        notices = owned_processes.list_survived_notices(scope, node_id="node:a")

        # 只回本节点的活凭证；已退出进程的凭证在读面清掉，别节点的凭证留着。
        assert [int(item["pid"]) for item in notices] == [live.pid]
        assert owned_processes.list_survived_notices(scope, node_id="node:b")
        remaining = owned_processes.list_notices()
        assert sorted(int(item["pid"]) for item in remaining) == sorted(
            [live.pid, other_node.pid]
        )
    finally:
        owned_processes.drop(scope, live.pid)
        owned_processes.drop(scope, dead.pid)
        owned_processes.drop(scope, other_node.pid)
        for notice in owned_processes.list_notices():
            owned_processes.drop_notice(notice["_notice_path"])
        live.kill()
        live.wait(timeout=10)
        other_node.kill()
        other_node.wait(timeout=10)


@pytest.mark.asyncio
async def test_process_kill_tool_stops_owned_pid(isolated_root: Path) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    process = _spawn_sleeper()
    owned_processes.register(
        scope=scope,
        pid=process.pid,
        cmd="sleep",
        log_path="",
        session_key=session_key,
    )

    payload = json.loads(
        await ProcessKillTool().execute(
            pid=process.pid,
            __g3ku_runtime={"session_key": session_key, "actor_role": "ceo"},
        )
    )

    assert payload["ok"] is True
    assert payload["status"] == "terminated"
    assert _wait_gone(process.pid)


@pytest.mark.asyncio
async def test_process_kill_tool_rejects_foreign_pid_and_lists_owned(isolated_root: Path) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    process = _spawn_sleeper()
    try:
        owned_processes.register(
            scope=scope,
            pid=process.pid,
            cmd="sleep",
            log_path="",
            session_key=session_key,
        )

        payload = json.loads(
            await ProcessKillTool().execute(
                pid=process.pid,
                __g3ku_runtime={"session_key": "web:ceo-2", "actor_role": "ceo"},
            )
        )

        assert payload["ok"] is False
        assert payload["status"] == "not_owned"
        assert payload["owned_processes"] == []
        assert owned_processes.is_alive(process.pid)
    finally:
        owned_processes.drop(scope, process.pid)
        process.kill()
        process.wait(timeout=10)


@pytest.mark.asyncio
async def test_process_kill_tool_stops_a_batch_of_owned_pids(isolated_root: Path) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    first = _spawn_sleeper()
    second = _spawn_sleeper()
    try:
        for index, process in enumerate((first, second), start=1):
            owned_processes.register(
                scope=scope,
                pid=process.pid,
                cmd="sleep",
                log_path="",
                session_key=session_key,
                label=f"batch service {index}",
            )

        payload = json.loads(
            await ProcessKillTool().execute(
                pids=[first.pid, second.pid, first.pid],
                __g3ku_runtime={"session_key": session_key, "actor_role": "ceo"},
            )
        )

        assert payload["ok"] is True
        assert payload["status"] == "terminated"
        assert payload["pids"] == [first.pid, second.pid]
        assert [(item["pid"], item["status"]) for item in payload["results"]] == [
            (first.pid, "terminated"),
            (second.pid, "terminated"),
        ]
        assert [item["purpose"] for item in payload["results"]] == [
            "batch service 1",
            "batch service 2",
        ]
        assert _wait_gone(first.pid)
        assert _wait_gone(second.pid)
    finally:
        owned_processes.drop(scope, first.pid)
        owned_processes.drop(scope, second.pid)
        first.kill()
        first.wait(timeout=10)
        second.kill()
        second.wait(timeout=10)


@pytest.mark.asyncio
async def test_process_kill_tool_batch_does_not_short_circuit_on_a_foreign_pid(
    isolated_root: Path,
) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    foreign_scope = owned_processes.scope_key(session_key="web:ceo-2")
    owned = _spawn_sleeper()
    foreign = _spawn_sleeper()
    try:
        owned_processes.register(
            scope=scope,
            pid=owned.pid,
            cmd="sleep",
            log_path="",
            session_key=session_key,
        )
        owned_processes.register(
            scope=foreign_scope,
            pid=foreign.pid,
            cmd="sleep",
            log_path="",
            session_key="web:ceo-2",
        )

        payload = json.loads(
            await ProcessKillTool().execute(
                pids=[foreign.pid, owned.pid],
                __g3ku_runtime={"session_key": session_key, "actor_role": "ceo"},
            )
        )

        assert payload["ok"] is False
        assert payload["status"] == "partial"
        assert [(item["pid"], item["status"]) for item in payload["results"]] == [
            (foreign.pid, "not_owned"),
            (owned.pid, "terminated"),
        ]
        assert "owned_processes" in payload
        assert _wait_gone(owned.pid)
        assert owned_processes.is_alive(foreign.pid)
    finally:
        owned_processes.drop(scope, owned.pid)
        owned_processes.drop(foreign_scope, foreign.pid)
        owned.kill()
        owned.wait(timeout=10)
        foreign.kill()
        foreign.wait(timeout=10)


@pytest.mark.asyncio
async def test_process_kill_resource_wrapper_accepts_pids(isolated_root: Path) -> None:
    from g3ku.resources.loader import ResourceLoader
    from g3ku.resources.registry import ResourceRegistry

    session_key = "web:ceo-wrapper"
    scope = owned_processes.scope_key(session_key=session_key)
    first = _spawn_sleeper()
    second = _spawn_sleeper()
    try:
        for index, process in enumerate((first, second), start=1):
            owned_processes.register(
                scope=scope,
                pid=process.pid,
                cmd="sleep",
                log_path="",
                session_key=session_key,
                label=f"wrapper service {index}",
            )
        registry = ResourceRegistry(
            REPO_ROOT,
            skills_dir=REPO_ROOT / "skills",
            tools_dir=REPO_ROOT / "tools",
        )
        descriptor = registry.build_tool_descriptor(REPO_ROOT / "tools" / "process_kill")
        assert descriptor is not None
        tool = ResourceLoader(REPO_ROOT).load_tool(descriptor)
        assert tool is not None

        assert tool.validate_params({"pids": [first.pid, second.pid]}) == []
        raw = await tool.execute(
            pids=[first.pid, second.pid],
            __g3ku_runtime={"session_key": session_key, "actor_role": "ceo"},
        )
        payload = json.loads(raw)

        assert payload["ok"] is True
        assert payload["status"] == "terminated"
        assert [item["pid"] for item in payload["results"]] == [first.pid, second.pid]
        assert _wait_gone(first.pid)
        assert _wait_gone(second.pid)
    finally:
        owned_processes.drop(scope, first.pid)
        owned_processes.drop(scope, second.pid)
        first.kill()
        first.wait(timeout=10)
        second.kill()
        second.wait(timeout=10)


def test_process_kill_accepts_pid_or_pids() -> None:
    tool = ProcessKillTool()

    assert tool.validate_params({"pid": 1}) == []
    assert tool.validate_params({"pids": [1, 2]}) == []
    assert tool.validate_params({}) == ["pid or pids is required"]
    assert tool.validate_params({"pids": ["1"]}) != []


@pytest.mark.asyncio
async def test_process_kill_rejects_empty_or_non_positive_pids(isolated_root: Path) -> None:
    tool = ProcessKillTool()

    empty = json.loads(await tool.execute(pids=[], __g3ku_runtime={}))
    assert empty["ok"] is False
    assert empty["status"] == "invalid_pid"
    assert "at least one" in empty["message"]

    non_positive = json.loads(await tool.execute(pids=[0], __g3ku_runtime={}))
    assert non_positive["ok"] is False
    assert non_positive["status"] == "invalid_pid"
    assert "pids[0]" in non_positive["message"]

    missing = json.loads(await tool.execute(__g3ku_runtime={}))
    assert missing["ok"] is False
    assert missing["status"] == "invalid_pid"
    assert "pid or pids" in missing["message"]


@pytest.mark.asyncio
async def test_exec_background_registers_pid_and_log(isolated_root: Path) -> None:
    session_key = "web:ceo-1"
    workspace = isolated_root / "workspace"
    workspace.mkdir()
    tool = ExecTool(
        working_dir=None,
        workspace_root=str(workspace),
        temp_root=str(workspace / "temp"),
        externaltools_root=str(workspace / "externaltools"),
        execution_mode_default="full_access",
    )

    raw = await tool.execute(
        command=f'& "{sys.executable}" -c "import time; time.sleep(60)"',
        working_dir=str(workspace),
        background=True,
        purpose="probe sleeper for the owned-process test",
        __g3ku_runtime={"session_key": session_key, "actor_role": "ceo", "node_id": "node:a"},
    )
    payload = json.loads(raw)

    assert payload["status"] == "success"
    assert payload["background"] is True
    assert payload["purpose"] == "probe sleeper for the owned-process test"
    pid = int(payload["pid"])
    log_path = Path(payload["log_path"])
    assert log_path.exists()
    assert log_path.parent.parent == isolated_root / "owned-processes"

    entry = owned_processes.find(owned_processes.scope_key(session_key=session_key), pid)
    assert entry is not None
    assert entry["pid"] == pid
    assert entry["node_id"] == "node:a"
    assert entry["label"] == "probe sleeper for the owned-process test"
    assert owned_processes.is_alive(pid)

    kill_payload = json.loads(
        await ProcessKillTool().execute(
            pid=pid,
            __g3ku_runtime={"session_key": session_key, "actor_role": "ceo"},
        )
    )
    assert kill_payload["ok"] is True
    assert _wait_gone(pid)


class _RecordingHeartbeat:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def enqueue_tool_job(self, payload: dict | None) -> bool:
        self.payloads.append(dict(payload or {}))
        return True


def _runner(heartbeat: _RecordingHeartbeat, session_key: str = "web:ceo-1") -> ToolJobRunner:
    return ToolJobRunner(
        session_key=session_key,
        store_getter=lambda: None,
        heartbeat_getter=lambda: heartbeat,
    )


def _spawn_finished(log_path: Path, code: str) -> subprocess.Popen:
    with open(log_path, "ab", buffering=0) as handle:
        process = subprocess.Popen(
            [sys.executable, "-c", code], stdout=handle, stderr=subprocess.STDOUT
        )
    process.wait(timeout=30)
    return process


async def _wait_for_watchers(runner: ToolJobRunner, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while runner._owned_process_tasks and time.time() < deadline:
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_owned_process_that_exits_on_its_own_reports_its_output(
    isolated_root: Path,
) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    log_path = owned_processes.new_log_path(scope)
    process = _spawn_finished(log_path, "print('captured probe output')")
    entry = owned_processes.register(
        scope=scope,
        pid=int(process.pid),
        cmd="python probe.py",
        log_path=str(log_path),
        session_key=session_key,
        actor_role="ceo",
    )
    heartbeat = _RecordingHeartbeat()
    runner = _runner(heartbeat)

    runner.adopt_owned_process(entry=entry, process=process)
    await _wait_for_watchers(runner)

    assert [payload["status"] for payload in heartbeat.payloads] == ["success"]
    payload = heartbeat.payloads[0]
    assert payload["kind"] == "process"
    assert payload["job_id"] == f"proc:{process.pid}"
    assert payload["exit_code"] == 0
    assert "captured probe output" in payload["result_preview"]
    assert payload["log_path"] == str(log_path)
    assert payload["session_id"] == session_key
    # 报过之后条目摘掉：后台气泡里的行与事件只能各出现一次。
    assert owned_processes.find(scope, int(process.pid)) is None


@pytest.mark.asyncio
async def test_owned_process_nonzero_exit_reports_an_error(isolated_root: Path) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    log_path = owned_processes.new_log_path(scope)
    process = _spawn_finished(log_path, "import sys; sys.exit(3)")
    entry = owned_processes.register(
        scope=scope,
        pid=int(process.pid),
        cmd="python probe.py",
        log_path=str(log_path),
        session_key=session_key,
        actor_role="ceo",
    )
    heartbeat = _RecordingHeartbeat()
    runner = _runner(heartbeat)

    runner.adopt_owned_process(entry=entry, process=process)
    await _wait_for_watchers(runner)

    assert heartbeat.payloads[0]["status"] == "error"
    assert heartbeat.payloads[0]["exit_code"] == 3


@pytest.mark.asyncio
async def test_owned_process_exit_stays_silent_once_another_lane_collected_it(
    isolated_root: Path,
) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    log_path = owned_processes.new_log_path(scope)
    process = _spawn_finished(log_path, "print('already handed over')")
    entry = owned_processes.register(
        scope=scope,
        pid=int(process.pid),
        cmd="python probe.py",
        log_path=str(log_path),
        session_key=session_key,
        actor_role="ceo",
    )
    # 后台气泡的停止、process_kill、scope 回收都会先摘走条目并各自交代结果。
    owned_processes.drop(scope, int(process.pid))
    heartbeat = _RecordingHeartbeat()
    runner = _runner(heartbeat)

    runner.adopt_owned_process(entry=entry, process=process)
    await _wait_for_watchers(runner)

    assert heartbeat.payloads == []


def _spawn_running(log_path: Path, code: str) -> subprocess.Popen:
    with open(log_path, "ab", buffering=0) as handle:
        return subprocess.Popen(
            [sys.executable, "-c", code], stdout=handle, stderr=subprocess.STDOUT
        )


@pytest.mark.asyncio
async def test_handleless_owned_process_death_reports_interrupted(
    isolated_root: Path,
) -> None:
    """Windows broker 道没有可 poll 的句柄：死亡也要投终态事件，只是没有退出码。"""
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    log_path = owned_processes.new_log_path(scope)
    process = _spawn_running(log_path, "import time; time.sleep(0.4)")
    try:
        entry = owned_processes.register(
            scope=scope,
            pid=int(process.pid),
            cmd="python probe.py",
            log_path=str(log_path),
            session_key=session_key,
            actor_role="ceo",
        )
        heartbeat = _RecordingHeartbeat()
        runner = _runner(heartbeat)

        runner.adopt_owned_process(entry=entry, process=None)
        await _wait_for_watchers(runner)

        assert [payload["status"] for payload in heartbeat.payloads] == ["interrupted"]
        payload = heartbeat.payloads[0]
        assert payload["kind"] == "process"
        assert payload["pid"] == int(process.pid)
        assert payload["exit_code"] is None
        assert "no longer running" in payload["result_preview"]
        assert owned_processes.find(scope, int(process.pid)) is None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=20)


@pytest.mark.asyncio
async def test_handleless_owned_process_watch_stays_silent_after_entry_collected(
    isolated_root: Path,
) -> None:
    session_key = "web:ceo-1"
    scope = owned_processes.scope_key(session_key=session_key)
    log_path = owned_processes.new_log_path(scope)
    process = _spawn_running(log_path, "import time; time.sleep(30)")
    try:
        entry = owned_processes.register(
            scope=scope,
            pid=int(process.pid),
            cmd="python probe.py",
            log_path=str(log_path),
            session_key=session_key,
            actor_role="ceo",
        )
        owned_processes.drop(scope, int(process.pid))
        heartbeat = _RecordingHeartbeat()
        runner = _runner(heartbeat)

        runner.adopt_owned_process(entry=entry, process=None)
        await asyncio.sleep(0.3)
        await _wait_for_watchers(runner)

        assert heartbeat.payloads == []
    finally:
        process.kill()
        process.wait(timeout=20)


def test_owned_process_event_identity_survives_pid_reuse() -> None:
    base = {
        "pid": 4242,
        "cmd": "python probe.py",
        "log_path": "probe.log",
        "session_key": "web:ceo-1",
        "started_at": "2026-11-05T20:00:13",
    }
    first = build_owned_process_event_payload(
        {**base, "create_time": 1000.0},
        session_id="web:ceo-1",
        finished_at="2026-11-05T20:02:00",
        status="success",
        exit_code=0,
    )
    second = build_owned_process_event_payload(
        {**base, "create_time": 2000.0},
        session_id="web:ceo-1",
        finished_at="2026-11-05T20:05:00",
        status="success",
        exit_code=0,
    )

    assert first["job_id"] == "proc:4242"
    assert first["dedupe_key"] != second["dedupe_key"]
    assert first["stopped_by"] == ""
    assert first["exit_code"] == 0


@pytest.mark.asyncio
async def test_exec_background_hands_the_process_to_the_adopting_lane(
    isolated_root: Path,
) -> None:
    session_key = "web:ceo-2"
    workspace = isolated_root / "workspace"
    workspace.mkdir()
    captured: dict = {}

    def adopt(*, entry: dict, process: object) -> None:
        captured["entry"] = entry
        captured["process"] = process

    tool = ExecTool(
        working_dir=None,
        workspace_root=str(workspace),
        temp_root=str(workspace / "temp"),
        externaltools_root=str(workspace / "externaltools"),
        execution_mode_default="full_access",
    )

    raw = await tool.execute(
        command=f'& "{sys.executable}" -c "import time; time.sleep(60)"',
        working_dir=str(workspace),
        background=True,
        purpose="adoption probe",
        __g3ku_runtime={
            "session_key": session_key,
            "actor_role": "ceo",
            "_adopt_background_process": adopt,
        },
    )
    payload = json.loads(raw)
    pid = int(payload["pid"])
    process = captured.get("process")

    if os.name == "nt":
        # broker 中转后目标已脱离父树/job，运行时手里没有句柄，观察走存活轮询。
        assert process is None
    else:
        assert callable(getattr(process, "poll", None))
    assert captured["entry"]["pid"] == pid
    assert captured["entry"]["log_path"] == payload["log_path"]
    assert captured["entry"]["scope"] == owned_processes.scope_key(session_key=session_key)
    assert owned_processes.is_alive(pid)

    if process is not None:
        process.kill()
        process.wait(timeout=20)
    else:
        result = owned_processes.kill_owned(
            owned_processes.scope_key(session_key=session_key), pid
        )
        assert result["ok"] is True
