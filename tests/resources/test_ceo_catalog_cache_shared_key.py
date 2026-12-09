"""C2: catalog 缓存只存一份，返回时按请求的 active_session_id 重算 is_active。

行为断言：
- 同一份目录在 TTL 内被不同 active 会话复用时，不再重建；
- 复用返回的每个 item 的 is_active 与请求的 active_session_id 一致；
- 原缓存条目不被调用方的 active 标记污染（同一对象可被后续不同 active 复用）。
"""

from __future__ import annotations

import asyncio
import time
import unittest
from unittest import mock

from g3ku.runtime import ceo_catalog_offload as offload


def _catalog(active: str) -> dict:
    items = [
        {"session_id": "web:a", "is_active": active == "web:a"},
        {"session_id": "web:b", "is_active": active == "web:b"},
    ]
    channel_items = [{"session_id": "china:group:1", "is_active": active == "china:group:1"}]
    return {
        "items": items,
        "channel_groups": [{"channel_id": "group", "label": "Group", "items": channel_items}],
        "active_session_id": active,
        "active_session_family": "channel" if active == "china:group:1" else "local",
        "_channel_items": list(channel_items),
    }


class CatalogCacheSingleEntryTests(unittest.TestCase):
    def setUp(self) -> None:
        offload.invalidate_ceo_catalog_cache()

    def tearDown(self) -> None:
        offload.invalidate_ceo_catalog_cache()

    def test_cache_is_reused_across_active_ids_and_flags_are_recomputed(self) -> None:
        offload.store_ceo_catalog_cache("web:a", _catalog("web:a"))
        cached_for_b = offload.peek_ceo_catalog_cache("web:b")
        self.assertIsNotNone(cached_for_b, "切到另一个 active 会话时缓存被当成 miss")
        self.assertEqual(cached_for_b["active_session_id"], "web:b")
        self.assertEqual(
            {item["session_id"]: item["is_active"] for item in cached_for_b["items"]},
            {"web:a": False, "web:b": True},
        )
        self.assertFalse(cached_for_b["channel_groups"][0]["items"][0]["is_active"])
        self.assertEqual(cached_for_b["active_session_family"], "local")
        # 原条目没有被上一次返回改写。
        cached_for_a = offload.peek_ceo_catalog_cache("web:a")
        self.assertTrue(cached_for_a["items"][0]["is_active"])
        self.assertFalse(cached_for_a["items"][1]["is_active"])

    def test_switch_to_channel_session_recomputes_family(self) -> None:
        offload.store_ceo_catalog_cache("web:a", _catalog("web:a"))
        cached = offload.peek_ceo_catalog_cache("china:group:1")
        self.assertEqual(cached["active_session_family"], "channel")
        self.assertTrue(cached["channel_groups"][0]["items"][0]["is_active"])
        self.assertFalse(cached["items"][0]["is_active"])

    def test_async_build_runs_once_then_serves_other_active_ids_from_cache(self) -> None:
        calls = 0

        def slow_build(store, *, active_session_id, **kwargs):
            nonlocal calls
            calls += 1
            time.sleep(0.1)
            return _catalog(active_session_id)

        with mock.patch.object(offload, "build_ceo_session_catalog", side_effect=slow_build):
            first = asyncio.run(
                offload.build_ceo_session_catalog_async(object(), active_session_id="web:a")
            )
            started = time.perf_counter()
            second = asyncio.run(
                offload.build_ceo_session_catalog_async(object(), active_session_id="web:b")
            )
            second_elapsed = time.perf_counter() - started

        self.assertEqual(calls, 1, "不同 active 会话在 TTL 内又重建了一次目录")
        self.assertTrue(first["items"][0]["is_active"])
        self.assertEqual(second["active_session_id"], "web:b")
        self.assertEqual(
            {item["session_id"]: item["is_active"] for item in second["items"]},
            {"web:a": False, "web:b": True},
        )
        self.assertLess(second_elapsed, 0.05, f"缓存命中耗时 {second_elapsed * 1000:.1f}ms")

    def test_marker_payloads_keep_legacy_identity(self) -> None:
        offload.store_ceo_catalog_cache("web:x", {"marker": 1})
        self.assertEqual(offload.peek_ceo_catalog_cache("web:x"), {"marker": 1})
        self.assertEqual(offload.peek_ceo_catalog_cache("web:y"), {"marker": 1})


if __name__ == "__main__":
    unittest.main()
