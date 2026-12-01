from __future__ import annotations

import json
import os
import subprocess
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


def _recovery_command(name: str) -> str:
    line = next(
        text for text in (REPO_ROOT / name).read_text(encoding="utf-8").splitlines()
        if text.startswith("powershell.exe")
    )
    marker = '-Command "'
    return line[line.index(marker) + len(marker):-1]


def _run_recovery(command: str, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        env={**os.environ, "NEGI_SCRIPT_DIR": str(root)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def test_entry_recovery_command_parses_and_runs_the_rollback(tmp_path: Path) -> None:
    # Each entry runs the hard-interrupt recovery as one inline `powershell -Command`.
    # An unbalanced brace is a parser error on *every* invocation, so the bootstrap
    # never ran and no terminal transaction state could be honoured.
    for name in ("negi.cmd", "start-negi.cmd"):
        command = _recovery_command(name)
        root = tmp_path / name.replace(".cmd", "")
        (root / ".g3ku").mkdir(parents=True)
        stub = root / "stub-rollback.ps1"
        stub.write_text(
            "param([string]$Dir, [string]$RollbackTransaction, [switch]$NoStart)\n"
            "Set-Content -LiteralPath (Join-Path $Dir 'stub-ran.txt') -Value $RollbackTransaction\n"
            "exit 0\n",
            encoding="utf-8",
        )
        record = {
            "id": "tx-open",
            "status": "prepared",
            "rollback_script": str(stub),
            "rollback_helper_started": False,
        }
        transaction = root / ".g3ku" / "update-transaction.json"
        transaction.write_text(json.dumps(record), encoding="utf-8")

        completed = _run_recovery(command, root)

        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert (root / "stub-ran.txt").read_text(encoding="utf-8").strip() == "tx-open"

        # A verified transaction is terminal: the entry must reach the bootstrap.
        record.update({"id": "tx-done", "status": "verified"})
        transaction.write_text(json.dumps(record), encoding="utf-8")
        completed = _run_recovery(command, root)

        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert (root / "stub-ran.txt").read_text(encoding="utf-8").strip() == "tx-open"
