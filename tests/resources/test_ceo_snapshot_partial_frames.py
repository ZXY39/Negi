"""S3/D1: 短会话的尾窗就是全量时，不再重复发一帧 partial snapshot。

观察 WS 帧序列：
- 短会话（消息数 <= 尾窗 80）握手只收到 1 帧 `snapshot.ceo`，且 partial 不为 true；
- 超窗口会话收到 2 帧：第一帧 partial=true（80 条），第二帧 partial=false（全量）。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from g3ku.core.events import AgentEvent
from g3ku.deployment import data_root as data_root_module
from g3ku.runtime.api import websocket_ceo
from g3ku.session.manager import SessionManager


class _Registry:
    async def subscribe_ceo(self, session_id: str):
        _ = session_id
        return asyncio.Queue()

    async def subscribe_global_ceo(self):
        return asyncio.Queue()

    async def unsubscribe_ceo(self, session_id: str, queue) -> None:
        _ = session_id, queue

    async def unsubscribe_global_ceo(self, queue) -> None:
        _ = queue

    def next_ceo_seq(self, session_id: str) -> int:
        return 1

    def publish_ceo(self, session_id: str, envelope: dict) -> None:
        _ = session_id, envelope

    def publish_global_ceo(self, envelope: dict) -> None:
        _ = envelope


class _TaskService:
    def __init__(self) -> None:
        self.registry = _Registry()

    async def startup(self) -> None:
        return None


class _FakeSession:
    def __init__(self) -> None:
        self.state = SimpleNamespace(status="idle", is_running=False)
        self._listeners = set()

    def subscribe(self, listener):
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def state_dict(self) -> dict:
        return {"status": self.state.status, "is_running": self.state.is_running}

    def inflight_turn_snapshot(self):
        return None

    def restore_persistent_state(self) -> str:
        return "none"

    def _frontdoor_execution_trace_summary_snapshot(self):
        return {}


class _RuntimeManager:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def get_or_create(self, **kwargs):
        _ = kwargs
        return self._session

    def get(self, session_id: str):
        _ = session_id
        return self._session


class SnapshotPartialFrameTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._old_env = os.environ.get(data_root_module.DATA_DIR_ENV)
        os.environ[data_root_module.DATA_DIR_ENV] = str(self.root)
        data_root_module.reset_cache()
        self.addCleanup(self._restore_env)
        self.addCleanup(data_root_module.reset_cache)
        websocket_ceo._catalog_watchers.clear()
        websocket_ceo._catalog_last_running.clear()
        self.addCleanup(websocket_ceo._catalog_watchers.clear)
        self.addCleanup(websocket_ceo._catalog_last_running.clear)

    def _restore_env(self) -> None:
        if self._old_env is None:
            os.environ.pop(data_root_module.DATA_DIR_ENV, None)
        else:
            os.environ[data_root_module.DATA_DIR_ENV] = self._old_env

    def _seed(self, key: str, count: int) -> SessionManager:
        manager = SessionManager(self.root / "workspace")
        session = manager.get_or_create(key)
        for index in range(count):
            session.add_message("user" if index % 2 == 0 else "assistant", f"message-{index}")
        manager.save(session)
        return manager

    def _handshake_frames(self, key: str, manager: SessionManager) -> list[dict]:
        app = FastAPI()
        app.include_router(websocket_ceo.router, prefix="/api")
        agent = SimpleNamespace(sessions=manager, main_task_service=_TaskService())
        runtime = _RuntimeManager(_FakeSession())

        async def _ensure_services(_agent) -> None:
            return None

        with mock.patch.object(websocket_ceo, "workspace_path", lambda: self.root / "workspace"), \
             mock.patch.object(websocket_ceo, "get_agent", lambda: agent), \
             mock.patch.object(websocket_ceo, "get_runtime_manager", lambda _agent=None: runtime), \
             mock.patch.object(websocket_ceo, "ensure_web_runtime_services", _ensure_services), \
             mock.patch.object(
                 websocket_ceo,
                 "get_bootstrap_security_service",
                 lambda: SimpleNamespace(is_unlocked=lambda: True),
             ), \
             mock.patch.object(websocket_ceo, "_ensure_ceo_catalog_watcher", lambda **kwargs: None):
            client = TestClient(app)
            frames: list[dict] = []
            with client.websocket_connect(f"/api/ws/ceo?session_id={key}") as ws:
                for _ in range(12):
                    payload = ws.receive_json()
                    frames.append(payload)
                    if payload.get("type") == "snapshot.ceo" and not (payload.get("data") or {}).get("partial"):
                        break
            return frames

    def test_short_session_sends_a_single_full_snapshot(self) -> None:
        key = "web:ceo-short-snapshot"
        manager = self._seed(key, 5)
        frames = self._handshake_frames(key, manager)
        snapshots = [frame for frame in frames if frame.get("type") == "snapshot.ceo"]
        self.assertEqual(len(snapshots), 1, f"短会话发了 {len(snapshots)} 帧 snapshot.ceo")
        self.assertFalse((snapshots[0].get("data") or {}).get("partial"))
        self.assertEqual(len((snapshots[0].get("data") or {}).get("messages") or []), 5)

    def test_over_window_session_sends_partial_then_full(self) -> None:
        key = "web:ceo-long-snapshot"
        manager = self._seed(key, 100)
        frames = self._handshake_frames(key, manager)
        snapshots = [frame for frame in frames if frame.get("type") == "snapshot.ceo"]
        self.assertEqual(len(snapshots), 2, f"超窗口会话发了 {len(snapshots)} 帧 snapshot.ceo")
        self.assertTrue((snapshots[0].get("data") or {}).get("partial"))
        self.assertEqual(len((snapshots[0].get("data") or {}).get("messages") or []), 80)
        self.assertFalse((snapshots[1].get("data") or {}).get("partial"))
        self.assertEqual(len((snapshots[1].get("data") or {}).get("messages") or []), 100)


class _UnusedAgentEvent:
    """保留 AgentEvent import 以确认事件类型可用（与握手无直接关系）。"""

    event = AgentEvent


if __name__ == "__main__":
    unittest.main()
