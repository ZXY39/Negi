"""启动期 warm helper 的边界：只预热，不读写数据根、不携带迁移。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path


class WarmSessionLoadPathsTest(unittest.TestCase):
    def test_warm_returns_durable_messages(self) -> None:
        from g3ku.runtime.session_load_warmup import warm_session_load_paths

        result = warm_session_load_paths()
        self.assertGreaterEqual(int(result.get("durable_messages") or 0), 1)

    def test_warm_does_not_touch_data_root(self) -> None:
        from g3ku.deployment.data_root import DATA_DIR_ENV, reset_cache

        with tempfile.TemporaryDirectory() as tmp:
            os.environ[DATA_DIR_ENV] = tmp
            reset_cache()
            try:
                before = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
                from g3ku.runtime.session_load_warmup import warm_session_load_paths

                warm_session_load_paths()
                after = sorted(str(p.relative_to(tmp)) for p in Path(tmp).rglob("*"))
                self.assertEqual(before, after, "warm helper 不得写数据根")
            finally:
                os.environ.pop(DATA_DIR_ENV, None)
                reset_cache()

    def test_warm_module_has_no_migration_helper(self) -> None:
        import g3ku.runtime.session_load_warmup as module

        self.assertFalse(
            hasattr(module, "migrate_continuity_fingerprints"),
            "continuity 迁移不得回到 warm helper；它是独立步骤",
        )


if __name__ == "__main__":
    unittest.main()
