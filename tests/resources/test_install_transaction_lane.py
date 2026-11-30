from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
POWERSHELL = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def _run_install(root: Path, *arguments: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    child_env = os.environ.copy()
    child_env.pop("NEGI_UPDATE_RUNNER_PID", None)
    if env:
        child_env.update(env)
    return subprocess.run(
        [
            str(POWERSHELL),
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(REPO_ROOT / "install.ps1"),
            "-Dir",
            str(root),
            *arguments,
        ],
        env=child_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=180,
    )


def _read_json(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_project_config(root: Path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = root / ".g3ku" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"web": {"port": port}}), encoding="utf-8")


def test_rollback_restores_code_and_environment(tmp_path: Path) -> None:
    root = tmp_path / "root"
    backup = root / ".g3ku" / "update-backups" / "20261130T000000Z-test"
    (root / "g3ku").mkdir(parents=True)
    (root / "g3ku" / "new.py").write_text("new", encoding="utf-8")
    (root / ".venv").mkdir()
    (root / ".venv" / "new.txt").write_text("new", encoding="utf-8")
    (backup / "code" / "g3ku").mkdir(parents=True)
    (backup / "code" / "g3ku" / "old.py").write_text("old", encoding="utf-8")
    (backup / ".venv").mkdir()
    (backup / ".venv" / "old.txt").write_text("old", encoding="utf-8")
    manifest = {
        "id": backup.name,
        "root": str(root),
        "status": "prepared",
        "snapshot_complete": True,
        "code_entries": [{"name": "g3ku", "existed": True}],
        "environment_entries": [
            {"name": ".venv", "existed": True},
            {"name": ".runtime", "existed": False},
        ],
    }
    (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    completed = _run_install(root, "-RollbackTransaction", backup.name, "-NoStart")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (root / "g3ku" / "old.py").read_text(encoding="utf-8") == "old"
    assert not (root / "g3ku" / "new.py").exists()
    assert (root / ".venv" / "old.txt").read_text(encoding="utf-8") == "old"
    assert not (root / ".venv" / "new.txt").exists()
    record = _read_json(root / ".g3ku" / "update-transaction.json")
    assert record["status"] == "rolled_back"


def _write_fake_kit(tmp_path: Path) -> Path:
    kit = tmp_path / "kit"
    source = kit / "source"
    (source / "g3ku").mkdir(parents=True)
    (source / "g3ku" / "__init__.py").write_text('__version__ = "1.11.31"\n', encoding="utf-8")
    (source / "pyproject.toml").write_text(
        "[project]\nname='g3ku-ai'\nversion='1.11.31'\nrequires-python='>=3.12'\n",
        encoding="utf-8",
    )
    (kit / "runtime").mkdir()
    (kit / "runtime" / "python.exe").write_bytes(b"fake interpreter")
    (kit / "uv.exe").write_bytes(b"fake uv")
    (kit / "wheels").mkdir()
    wheel = kit / "wheels" / "example-1.0-py3-none-any.whl"
    wheel.write_bytes(b"fake wheel")
    (kit / "requirements.kit.txt").write_text("example==1.0\n", encoding="utf-8")
    manifest = {
        "schema": 1,
        "version": "1.11.31",
        "ref": "v1.11.31",
        "platform": "win-x64",
        "python_version": "3.12",
        "python_executable": "runtime/python.exe",
        "uv_binary": "uv.exe",
        "requirements": "requirements.kit.txt",
        "wheels": [{
            "filename": wheel.name,
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            "size": wheel.stat().st_size,
        }],
    }
    (kit / "kit.json").write_text(json.dumps(manifest), encoding="utf-8")
    return kit


def test_failed_upgrade_restores_previous_tree_and_venv(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    _write_project_config(root)
    subprocess.run([sys.executable, "-m", "venv", str(root / ".venv")], check=True)
    (root / ".venv" / "old.txt").write_text("old", encoding="utf-8")
    (root / "g3ku").mkdir()
    (root / "g3ku" / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname='g3ku-ai'\nversion='1.0.0'\n", encoding="utf-8")
    kit = _write_fake_kit(tmp_path)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "uv.cmd").write_text(
        "@echo off\n"
        "if exist \"%NEGI_TEST_ROOT%\\.g3ku\\update-transaction.json\" copy /Y "
        "\"%NEGI_TEST_ROOT%\\.g3ku\\update-transaction.json\" "
        "\"%NEGI_TEST_ROOT%\\seen-status.json\" >nul\n"
        "exit /b 2\n",
        encoding="ascii",
    )
    env = os.environ.copy()
    env["PATH"] = str(fake_bin) + os.pathsep + env["PATH"]
    env["NEGI_TEST_ROOT"] = str(root)

    completed = _run_install(root, "-Upgrade", "-NoStart", "-Kit", str(kit), env=env)

    assert completed.returncode != 0, completed.stdout + completed.stderr
    assert (root / ".venv" / "old.txt").read_text(encoding="utf-8") == "old"
    assert (root / "g3ku" / "__init__.py").read_text(encoding="utf-8") == '__version__ = "1.0.0"\n'
    assert not (root / ".runtime").exists()
    seen = _read_json(root / "seen-status.json")
    assert seen["status"] == "rebuilding"
    record = _read_json(root / ".g3ku" / "update-transaction.json")
    assert record["status"] == "rolled_back", completed.stdout + completed.stderr


def test_latest_rollback_ignores_an_already_verified_transaction(tmp_path: Path) -> None:
    root = tmp_path / "root"
    backup = root / ".g3ku" / "update-backups" / "20261130T000000Z-verified"
    (root / "g3ku").mkdir(parents=True)
    (root / "g3ku" / "current.py").write_text("current", encoding="utf-8")
    (backup / "code" / "g3ku").mkdir(parents=True)
    (backup / "code" / "g3ku" / "old.py").write_text("old", encoding="utf-8")
    manifest = {
        "id": backup.name,
        "root": str(root),
        "status": "verified",
        "snapshot_complete": True,
        "code_entries": [{"name": "g3ku", "existed": True}],
        "environment_entries": [],
    }
    (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / ".g3ku" / "update-transaction.json").write_text(json.dumps(manifest), encoding="utf-8")

    completed = _run_install(root, "-RollbackTransaction", "latest", "-NoStart")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (root / "g3ku" / "current.py").read_text(encoding="utf-8") == "current"
    assert not (root / "g3ku" / "old.py").exists()


def test_incomplete_snapshot_marks_transaction_aborted_without_touching_tree(tmp_path: Path) -> None:
    root = tmp_path / "root"
    backup = root / ".g3ku" / "update-backups" / "20261130T000000Z-incomplete"
    backup.mkdir(parents=True)
    (root / "g3ku").mkdir()
    (root / "g3ku" / "current.py").write_text("current", encoding="utf-8")
    manifest = {
        "id": backup.name,
        "root": str(root),
        "status": "snapshotting",
        "snapshot_complete": False,
        "code_entries": [],
        "environment_entries": [],
    }
    (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    completed = _run_install(root, "-RollbackTransaction", backup.name, "-NoStart")

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert (root / "g3ku" / "current.py").read_text(encoding="utf-8") == "current"
    record = _read_json(root / ".g3ku" / "update-transaction.json")
    assert record["status"] == "aborted"
