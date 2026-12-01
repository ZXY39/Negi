from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_verify_environment_runs_every_gate(monkeypatch, tmp_path: Path) -> None:
    from g3ku.deployment import environment_smoke as smoke

    calls = []

    def fake_run(name, argv, *, root, timeout):
        calls.append((name, argv, root, timeout))
        return {"name": name, "ok": True, "exit_code": 0, "output": ""}

    monkeypatch.setattr(smoke, "_run", fake_run)
    report = smoke.verify_environment(tmp_path, uv="uv")

    assert report["ok"] is True
    assert [item["name"] for item in report["gates"]] == [
        "interpreter",
        "uv-pip-check",
        "imports",
        "cli",
        "web-import",
    ]
    assert all(call[2] == tmp_path.resolve() for call in calls)


def test_verify_environment_reports_failing_gate(monkeypatch, tmp_path: Path) -> None:
    from g3ku.deployment import environment_smoke as smoke

    def fake_run(name, argv, *, root, timeout):
        ok = name != "imports"
        return {
            "name": name,
            "ok": ok,
            "exit_code": 0 if ok else 1,
            "output": "" if ok else "ModuleNotFoundError: click",
        }

    monkeypatch.setattr(smoke, "_run", fake_run)
    report = smoke.verify_environment(tmp_path, uv=None)

    assert report["ok"] is False
    assert [item["name"] for item in report["gates"] if not item["ok"]] == ["imports"]


def test_required_imports_cover_cli_and_web_dependencies() -> None:
    from g3ku.deployment import environment_smoke as smoke

    assert {"click", "typer", "fastapi", "uvicorn", "aiosqlite", "pydantic"} <= set(smoke.REQUIRED_IMPORTS)


def test_run_reports_timeout_without_raising(monkeypatch, tmp_path: Path) -> None:
    import subprocess

    from g3ku.deployment import environment_smoke as smoke

    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], 0.5)

    monkeypatch.setattr(smoke.subprocess, "run", fake_run)
    report = smoke._run("interpreter", ["python"], root=tmp_path, timeout=0.5)

    assert report["ok"] is False
    assert report["exit_code"] is None
    assert report["output"] == "timeout after 0.5s"


def test_cli_help_survives_a_redirected_locale_encoded_stream() -> None:
    # A redirected stdout keeps the console's ANSI code page (cp1252 on an English
    # Windows). Rich renders the help with box-drawing characters, so the stream
    # raised UnicodeEncodeError instead of printing (measured on the 1.12.1 build:
    # the release gate saw exit 1 with a cp1252 traceback).
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONPATH": str(REPO_ROOT)}
    completed = subprocess.run(
        [sys.executable, "-m", "g3ku", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
        env=env,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "Negi - Personal AI Assistant" in completed.stdout


def test_cli_gate_does_not_depend_on_the_caller_codepage(monkeypatch) -> None:
    from g3ku.deployment import environment_smoke as smoke

    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    report = smoke._run(
        "cli",
        [sys.executable, "-m", "g3ku", "--help"],
        root=REPO_ROOT,
        timeout=120,
    )

    assert report["ok"] is True, report["output"]


def test_smoke_report_survives_a_locale_encoded_stream() -> None:
    # The report echoes gate output, and installers hand it a stream in the console
    # code page; a single box-drawing glyph from `--help` used to abort the smoke
    # before it could report its verdict.
    env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
    completed = subprocess.run(
        [sys.executable, "-m", "g3ku.deployment.environment_smoke", "--root", str(REPO_ROOT)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
        env=env,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert '"ok": true' in completed.stdout
