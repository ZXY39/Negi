"""C1: 会话 IO 执行器扩容 + SessionManager 按 key 加锁。

行为断言（公开入口）：
- 四个不同会话并发 get_or_create 时，底层加载可以并行（global 锁下 max_active=1）；
- 同一 key 并发 get_or_create 仍返回同一对象、只加载一次（double-check 语义保留）；
- `run_off_event_loop` 至少能同时跑 4 个会话 IO 任务（max_workers=1 时线性排队）。
"""

from __future__ import annotations

import asyncio
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from g3ku.runtime.ceo_catalog_offload import run_off_event_loop
from g3ku.session.manager import SessionManager


class SessionLoadConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.manager = SessionManager(self.root)
        for key in ("web:ceo-a", "web:ceo-b", "web:ceo-c", "web:ceo-d"):
            path = self.manager.get_path(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"role": "user", "content": "hi"}\n', encoding="utf-8")

    def _slow_load(self):
        original = self.manager._load
        state = {"active": 0, "max": 0, "calls": 0}
        lock = threading.Lock()

        def slow(key: str):
            with lock:
                state["calls"] += 1
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            try:
                time.sleep(0.25)
                return original(key)
            finally:
                with lock:
                    state["active"] -= 1

        return slow, state

    def test_different_keys_load_in_parallel(self) -> None:
        slow, state = self._slow_load()
        keys = ["web:ceo-a", "web:ceo-b", "web:ceo-c", "web:ceo-d"]
        results: dict[str, object] = {}

        def worker(key: str) -> None:
            results[key] = self.manager.get_or_create(key)

        with mock.patch.object(self.manager, "_load", side_effect=slow):
            threads = [threading.Thread(target=worker, args=(key,)) for key in keys]
            started = time.perf_counter()
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            elapsed = time.perf_counter() - started

        self.assertEqual(len(results), 4)
        self.assertGreaterEqual(state["max"], 3, "不同会话的加载仍被同一把锁串行化")
        self.assertLess(elapsed, 0.7, f"四个会话并发加载耗时 {elapsed:.2f}s，仍是串行")

    def test_same_key_loads_once_and_returns_the_same_object(self) -> None:
        slow, state = self._slow_load()
        results: list[object] = []
        lock = threading.Lock()

        def worker() -> None:
            session = self.manager.get_or_create("web:ceo-a")
            with lock:
                results.append(session)

        with mock.patch.object(self.manager, "_load", side_effect=slow):
            threads = [threading.Thread(target=worker) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(len(results), 8)
        self.assertTrue(all(item is results[0] for item in results), "同一 key 被并发加载成分叉对象")
        self.assertEqual(state["calls"], 1, f"同一 key 加载了 {state['calls']} 次")

    def test_session_io_executor_runs_four_tasks_concurrently(self) -> None:
        async def main() -> float:
            async def one() -> None:
                await run_off_event_loop(lambda: time.sleep(0.2))

            started = time.perf_counter()
            await asyncio.gather(*(one() for _ in range(4)))
            return time.perf_counter() - started

        elapsed = asyncio.run(main())
        self.assertLess(elapsed, 0.6, f"四个会话 IO 任务耗时 {elapsed:.2f}s，执行器仍在单线程排队")


if __name__ == "__main__":
    unittest.main()
