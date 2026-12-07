"""重启后仍存活的后台进程：被动通知（注入上下文、不激活目标）。

主动告知只在进程没存活时使用（死亡由常驻观察道投递）。存活凭证是盘上的
`survived_restart` `.notice`，随目标下一回合的 `[RUNTIME_NOTICE]` 并入后删除；
节点详情页的消息列表（信箱行）不再出现这条告知。
"""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import owned_processes
from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps
from g3ku.runtime.frontdoor.tool_contract import clear_pinned_contract_stores
from g3ku.runtime.skill_roster_notice import (
    RUNTIME_NOTICE_MARKER,
    SURVIVED_PROCESS_NOTICE_HEADING,
    clear_skill_roster_notice_stores,
    deliver_for_scope,
)
from main.runtime.react_loop import ReActToolLoop


class _FakeLogService:
    def __init__(self) -> None:
        self._frames: dict[tuple[str, str], dict] = {}


@pytest.fixture()
def isolated_root(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("G3KU_DATA_DIR", str(tmp_path))
    data_root_module.reset_cache()
    try:
        yield tmp_path
    finally:
        data_root_module.reset_cache()


@pytest.fixture(autouse=True)
def _isolate_notice_stores():
    clear_skill_roster_notice_stores()
    clear_pinned_contract_stores()
    yield
    clear_skill_roster_notice_stores()
    clear_pinned_contract_stores()


def _spawn_sleeper() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def _mark_survived(
    *, scope: str, session_key: str, task_id: str = "", node_id: str = ""
) -> tuple[int, subprocess.Popen]:
    process = _spawn_sleeper()
    owned_processes.register(
        scope=scope,
        pid=process.pid,
        cmd="node server.js",
        log_path="",
        session_key=session_key,
        task_id=task_id,
        node_id=node_id,
        owner_pid=999_999_999,
        label="dev server :3000",
    )
    assert owned_processes.mark_notice(
        scope, process.pid, exit_reason="survived_restart", keep_entry=True
    )
    return process.pid, process


def test_deliver_for_scope_renders_survived_process_section_once() -> None:
    scope = "session:web:survived"
    records = [
        {"pid": 4112, "label": "dev server :3000", "log_path": "C:/logs/a.log"},
        {"pid": 4112, "label": "dup-label", "log_path": ""},
    ]

    message, _ = deliver_for_scope(
        scope,
        [],
        now="2026-12-07T10:00:00+08:00",
        survived_process_notices=records,
    )

    assert message is not None
    content = str(message.get("content") or "")
    assert content.startswith(RUNTIME_NOTICE_MARKER)
    assert SURVIVED_PROCESS_NOTICE_HEADING in content
    assert "pid 4112" in content
    assert "dev server :3000" in content
    assert "dup-label" not in content
    assert "process_kill ownership" in content

    second, _ = deliver_for_scope(scope, [], now="2026-12-07T10:01:00+08:00")
    assert second is None


def test_frontdoor_notice_injects_survived_process_and_drops_voucher(
    isolated_root,
) -> None:
    session_key = "web:survived"
    scope = owned_processes.scope_key(session_key=session_key)
    pid, process = _mark_survived(scope=scope, session_key=session_key)
    try:
        ops = object.__new__(CeoFrontDoorRuntimeOps)
        ops._loop = object()
        ops._frontdoor_contract_notice_sections = lambda *_args, **_kwargs: {}
        messages = [{"role": "user", "content": "hello"}]

        injected = ops._apply_frontdoor_skill_roster_notice(
            messages,
            session_key=session_key,
            state={"session_key": session_key},
        )

        notices = [
            item
            for item in injected
            if str(item.get("content") or "").startswith(RUNTIME_NOTICE_MARKER)
        ]
        assert len(notices) == 1
        assert f"pid {pid}" in str(notices[0]["content"])
        # 凭证只在通知真正装配出来后删除，下一跳不再重投。
        assert owned_processes.list_notices() == []
        again = ops._apply_frontdoor_skill_roster_notice(
            injected,
            session_key=session_key,
            state={"session_key": session_key},
        )
        assert again == injected
    finally:
        owned_processes.drop(scope, pid)
        process.kill()
        process.wait(timeout=10)


def test_node_notice_injects_survived_process_and_drops_voucher(
    isolated_root,
) -> None:
    task_id, node_id = "task-survive", "node-survive"
    scope = owned_processes.scope_key(session_key="", task_id=task_id)
    pid, process = _mark_survived(
        scope=scope,
        session_key="",
        task_id=task_id,
        node_id=node_id,
    )
    try:
        loop = ReActToolLoop(
            chat_backend=SimpleNamespace(), log_service=_FakeLogService(), max_iterations=2
        )
        node = type(
            "Node",
            (),
            {"task_id": task_id, "node_id": node_id, "metadata": {}},
        )()
        messages = [{"role": "user", "content": "work"}]

        injected = loop._apply_node_skill_roster_notice(
            messages, node=node, skill_roster_items=[]
        )

        notices = [
            item
            for item in injected
            if str(item.get("content") or "").startswith(RUNTIME_NOTICE_MARKER)
        ]
        assert len(notices) == 1
        assert f"pid {pid}" in str(notices[0]["content"])
        assert owned_processes.list_notices() == []
    finally:
        owned_processes.drop(scope, pid)
        process.kill()
        process.wait(timeout=10)
