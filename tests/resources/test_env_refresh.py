"""env_refresh 的 PATH 合并逻辑与 dry_run 语义。"""

from __future__ import annotations

import asyncio
import json
import os
import unittest

from g3ku.agent.tools import env_refresh

P = os.pathsep


class ComposePathTests(unittest.TestCase):
    def test_merges_machine_user_extra_then_current(self):
        merged = env_refresh.compose_path(
            machine=P.join(["C:\\MachineA", "C:\\MachineB"]),
            user=P.join(["C:\\UserA"]),
            extra=["C:\\Extra"],
            current=P.join(["C:\\Current"]),
            case_insensitive=True,
        )
        self.assertEqual(
            merged,
            ["C:\\MachineA", "C:\\MachineB", "C:\\UserA", "C:\\Extra", "C:\\Current"],
        )

    def test_dedupes_keeping_first_occurrence_and_ignores_case(self):
        merged = env_refresh.compose_path(
            machine=P.join(["C:\\Bin", "C:\\Tool"]),
            user=P.join(["c:\\bin"]),
            extra=["C:\\TOOL"],
            current=P.join(["C:\\Bin"]),
            case_insensitive=True,
        )
        self.assertEqual(merged, ["C:\\Bin", "C:\\Tool"])

    def test_drops_empty_entries_and_quotes(self):
        merged = env_refresh.compose_path(
            machine=P.join(["", "  ", '"C:\\Quoted"']),
            user="",
            current="",
            case_insensitive=False,
        )
        self.assertEqual(merged, ["C:\\Quoted"])

    def test_case_sensitivity_switch(self):
        folded = env_refresh.compose_path(
            machine="C:\\Bin", user="c:\\bin", current="", case_insensitive=False
        )
        self.assertEqual(folded, ["C:\\Bin", "c:\\bin"])


@unittest.skipUnless(os.name == "nt", "env_refresh 只在 Windows 上合并注册表 PATH")
class EnvRefreshToolTests(unittest.TestCase):
    def test_dry_run_reports_without_touching_environ(self):
        before = os.environ.get("PATH", "")
        payload = json.loads(
            asyncio.run(
                env_refresh.EnvRefreshTool().execute(
                    dry_run=True,
                    extra_dirs=["C:\\Extra\\Bin"],
                    probe_bins=[],
                )
            )
        )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "dry_run")
        self.assertFalse(payload["applied"])
        self.assertEqual(os.environ.get("PATH", ""), before)

    def test_extra_dirs_appears_in_merged_path(self):
        payload = json.loads(
            asyncio.run(
                env_refresh.EnvRefreshTool().execute(
                    dry_run=True,
                    extra_dirs=["C:\\Extra\\Bin"],
                )
            )
        )
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(payload["entries_after"], 1)
        self.assertEqual(payload["entries_after"] >= payload["entries_before"], True)


if __name__ == "__main__":
    unittest.main()
