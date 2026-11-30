from __future__ import annotations

from pathlib import Path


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
