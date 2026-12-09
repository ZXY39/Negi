"""B: 会话读盘恢复不再发生在构造函数里，改由握手路径 offload。

行为断言：
- 直接构造 RuntimeAgentSession 不得读 continuity（`_frontdoor_restore_source == "none"`），
  构造本身必须是毫秒级；
- 显式 `restore_persistent_state()` 才执行恢复，且幂等；
- 其它入口（SessionRuntimeManager.get_or_create 默认参数）仍会恢复，保持既有调用方语义；
- websocket_ceo 握手路径必须在事件循环线程之外 await 这次恢复。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from g3ku.deployment import data_root as data_root_module
from g3ku.runtime import session_agent as session_agent_module
from g3ku.runtime import web_ceo_sessions
from g3ku.runtime.api import websocket_ceo
from g3ku.runtime.manager import SessionRuntimeManager
from g3ku.runtime.session_agent import RuntimeAgentSession

SESSION_KEY = "web:ceo-restore-offload"


class _StubSessions:
    def get_or_create(self, key: str):
        return SimpleNamespace(messages=[])

    def save(self, session) -> None:
        return None


def _baseline() -> list[dict[str, object]]:
    return [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
    ]


class _RestoreOffloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._old_env = os.environ.get(data_root_module.DATA_DIR_ENV)
        os.environ[data_root_module.DATA_DIR_ENV] = str(self.root)
        data_root_module.reset_cache()
        self.addCleanup(self._restore_env)
        self.addCleanup(data_root_module.reset_cache)
        continuity_dir = self.root / ".g3ku" / "web-ceo-continuity"
        continuity_dir.mkdir(parents=True, exist_ok=True)
        (continuity_dir / "web_ceo-restore-offload.json").write_text(
            json.dumps(
                {
                    "frontdoor_request_body_messages": _baseline(),
                    "frontdoor_actual_request_path": "",
                    "frontdoor_actual_request_history": [],
                    "frontdoor_turns": [],
                    "updated_at": "2026-12-01T00:00:00",
                    "source_reason": "message_end",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def _restore_env(self) -> None:
        if self._old_env is None:
            os.environ.pop(data_root_module.DATA_DIR_ENV, None)
        else:
            os.environ[data_root_module.DATA_DIR_ENV] = self._old_env

    def _loop(self):
        return SimpleNamespace(
            model="demo-model",
            reasoning_effort=None,
            multi_agent_runner=None,
            sessions=_StubSessions(),
        )

    def test_deferred_constructor_does_not_read_continuity(self) -> None:
        started = time.perf_counter()
        session = RuntimeAgentSession(
            self._loop(),
            session_key=SESSION_KEY,
            channel="web",
            chat_id="restore-offload",
            defer_restore=True,
        )
        elapsed = time.perf_counter() - started
        self.assertEqual(session._frontdoor_restore_source, "none")
        self.assertEqual(session._frontdoor_request_body_messages, [])
        self.assertLess(elapsed, 0.05, f"构造耗时 {elapsed * 1000:.1f}ms，读盘仍在构造函数里")

    def test_direct_constructor_still_restores_for_existing_callers(self) -> None:
        session = RuntimeAgentSession(
            self._loop(),
            session_key=SESSION_KEY,
            channel="web",
            chat_id="restore-offload",
        )
        self.assertEqual(session._frontdoor_restore_source, "completed_continuity")

    def test_explicit_restore_runs_once_and_is_idempotent(self) -> None:
        session = RuntimeAgentSession(
            self._loop(),
            session_key=SESSION_KEY,
            channel="web",
            chat_id="restore-offload",
        )
        self.assertEqual(session.restore_persistent_state(), "completed_continuity")
        self.assertEqual(session._frontdoor_request_body_messages, _baseline())
        first_baseline = [dict(item) for item in session._frontdoor_request_body_messages]
        self.assertEqual(session.restore_persistent_state(), "completed_continuity")
        self.assertEqual(session._frontdoor_request_body_messages, first_baseline)

    def test_manager_default_still_restores_for_existing_callers(self) -> None:
        manager = SessionRuntimeManager(self._loop())
        session = manager.get_or_create(
            session_key=SESSION_KEY,
            channel="web",
            chat_id="restore-offload",
        )
        self.assertEqual(session._frontdoor_restore_source, "completed_continuity")

    def test_websocket_handshake_restores_off_the_loop(self) -> None:
        source = Path(websocket_ceo.__file__).read_text(encoding="utf-8")
        handshake = source[source.index("session = runtime_manager.get_or_create("):]
        handshake = handshake[: handshake.index("_ensure_ceo_catalog_watcher(")]
        self.assertIn("restore=False", handshake, "握手仍在事件循环上同步恢复")
        self.assertIn(
            "await run_off_event_loop(restore_state)",
            handshake,
            "握手没有把恢复 offload 到工作线程",
        )


if __name__ == "__main__":
    unittest.main()
