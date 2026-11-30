from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_windows_entries_recover_transaction_before_python() -> None:
    for name in ("negi.cmd", "start-negi.cmd"):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert "update-transaction.json" in text
        assert "rollback_script" in text
        assert "rollback_helper_started" in text
        assert "prepared" in text and "rebuilding" in text and "rollback_pending" in text
        assert text.index("update-transaction.json") < text.index(":run_venv_python")
