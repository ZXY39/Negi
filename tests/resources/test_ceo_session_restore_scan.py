"""S2: 会话恢复扫描限窗——大量请求工件下恢复结果不变、耗时受控。

夹具按生产写入口形状造：continuity 记录一份 durable 基线 + 一个不可用的
`frontdoor_actual_request_path`，请求目录里有 40 份约 1MB 的工件且全部与基线
不匹配（真实语料里匹配判据恒失败，见 note g3ku_session_load_perf）。

公开结果断言：恢复来源仍是 completed_continuity、trace 仍被清空、bridge 仍为
false；耗时 < 0.2s。对照：把限窗常量改回全扫（-1）时同一夹具耗时 > 1s，证明
限窗真的省掉了扫描，而不是夹具太小。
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
from g3ku.runtime.manager import SessionRuntimeManager
from g3ku.runtime import session_agent as session_agent_module
from g3ku.runtime import web_ceo_sessions

SESSION_KEY = "web:ceo-scan-cap"
ARTIFACT_COUNT = 40
MESSAGES_PER_ARTIFACT = 3000


class _StubSessions:
    def get_or_create(self, key: str):
        return SimpleNamespace(messages=[])

    def save(self, session) -> None:
        return None


def _baseline_messages() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index in range(12):
        role = "user" if index % 2 == 0 else "assistant"
        rows.append({"role": role, "content": f"baseline-{index}"})
    return rows


def _artifact_payload(index: int) -> dict[str, object]:
    rows = [
        {
            "role": "user" if offset % 2 == 0 else "assistant",
            "content": f"artifact-{index}-{offset}-" + ("x" * 220),
        }
        for offset in range(MESSAGES_PER_ARTIFACT)
    ]
    return {
        "type": "frontdoor_actual_request",
        "request_id": f"req-{index:04d}",
        "created_at": f"2026-12-01T00:00:{index % 60:02d}",
        "turn_id": f"turn-{index:04d}",
        "actual_request_hash": f"hash-{index}",
        "actual_request_message_count": len(rows),
        "request_messages": rows,
    }


class SessionRestoreScanCapTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._old_env = os.environ.get(data_root_module.DATA_DIR_ENV)
        os.environ[data_root_module.DATA_DIR_ENV] = str(self.root)
        data_root_module.reset_cache()
        self.addCleanup(self._restore_env)
        self.addCleanup(data_root_module.reset_cache)
        self._write_fixture()

    def _restore_env(self) -> None:
        if self._old_env is None:
            os.environ.pop(data_root_module.DATA_DIR_ENV, None)
        else:
            os.environ[data_root_module.DATA_DIR_ENV] = self._old_env

    def _write_fixture(self) -> None:
        continuity_dir = self.root / ".g3ku" / "web-ceo-continuity"
        continuity_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "frontdoor_request_body_messages": _baseline_messages(),
            "frontdoor_actual_request_path": str(
                self.root / "web-ceo-requests" / "web_ceo-missing" / "missing.json"
            ),
            "frontdoor_actual_request_history": [],
            "frontdoor_turns": [],
            "updated_at": "2026-12-01T00:00:00",
            "source_reason": "message_end",
        }
        (continuity_dir / "web_ceo-scan-cap.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        request_dir = web_ceo_sessions.actual_request_dir_for_session(SESSION_KEY, create=True)
        for index in range(ARTIFACT_COUNT):
            path = request_dir / f"20261201T0000{index:02d}-req-{index:04d}.json"
            path.write_text(json.dumps(_artifact_payload(index), ensure_ascii=False), encoding="utf-8")

    def _restore(self):
        loop = SimpleNamespace(
            model="demo-model",
            reasoning_effort=None,
            multi_agent_runner=None,
            sessions=_StubSessions(),
        )
        manager = SessionRuntimeManager(loop)
        started = time.perf_counter()
        session = manager.get_or_create(
            session_key=SESSION_KEY,
            channel="web",
            chat_id="scan-cap",
        )
        elapsed = time.perf_counter() - started
        return session, elapsed

    def test_capped_scan_keeps_restore_result_and_is_fast(self) -> None:
        session, elapsed = self._restore()
        self.assertEqual(session._frontdoor_restore_source, "completed_continuity")
        self.assertEqual(session._frontdoor_actual_request_path, "")
        self.assertFalse(session._frontdoor_completed_continuity_bridge_pending)
        self.assertLess(elapsed, 0.2, f"限窗恢复耗时 {elapsed * 1000:.0f}ms 超出 200ms")

    def test_full_scan_control_is_slow_on_the_same_fixture(self) -> None:
        with mock.patch.object(
            session_agent_module,
            "_FRONTDOOR_RESTORE_ARTIFACT_SCAN_LIMIT",
            -1,
            create=True,
        ):
            session, elapsed = self._restore()
        self.assertEqual(session._frontdoor_restore_source, "completed_continuity")
        self.assertEqual(session._frontdoor_actual_request_path, "")
        self.assertGreater(elapsed, 1.0, f"全扫对照仅 {elapsed * 1000:.0f}ms，夹具不足以证明限窗收益")


if __name__ == "__main__":
    unittest.main()
