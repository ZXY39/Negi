from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from g3ku.web import workspace_lease

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clean_lease(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(workspace_lease.WORKSPACE_DIR_ENV, raising=False)
    monkeypatch.delenv(workspace_lease.ALLOW_SECONDARY_ENV, raising=False)
    monkeypatch.delenv(workspace_lease.OWNER_TOKEN_ENV, raising=False)
    monkeypatch.delenv(workspace_lease.OWNER_PORT_ENV, raising=False)
    workspace_lease.release()
    try:
        yield
    finally:
        workspace_lease.release()


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "ws"
    target.mkdir()
    monkeypatch.setenv(workspace_lease.WORKSPACE_DIR_ENV, str(target))
    return target


def _holder(workspace: Path, port: int = 12345) -> subprocess.Popen:
    script = (
        "import time\n"
        "from g3ku.web.workspace_lease import try_acquire\n"
        "ok, meta = try_acquire(port=%d)\n"
        "print('ok' if ok else 'busy', flush=True)\n"
        "time.sleep(30)\n" % port
    )
    env = dict(os.environ)
    env[workspace_lease.WORKSPACE_DIR_ENV] = str(workspace)
    env.pop(workspace_lease.ALLOW_SECONDARY_ENV, None)
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    line = proc.stdout.readline().strip() if proc.stdout else ""
    assert line == "ok", f"holder failed to acquire: {line!r}"
    return proc


def _stop(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def test_workspace_dir_follows_env_override(workspace: Path) -> None:
    assert workspace_lease.workspace_dir() == workspace.resolve()


def test_lock_lives_under_workspace(workspace: Path) -> None:
    assert workspace_lease.lock_path() == workspace.resolve() / ".g3ku" / "start.lock"


def test_acquire_release_round_trip(workspace: Path) -> None:
    ok, metadata = workspace_lease.try_acquire(port=18790)

    assert ok is True
    assert workspace_lease.holds() is True
    assert metadata["pid"] == os.getpid()
    assert metadata["port"] == 18790
    assert metadata["token"]
    assert workspace_lease.lock_path().exists()

    workspace_lease.release()

    assert workspace_lease.holds() is False
    ok_again, _ = workspace_lease.try_acquire(port=18790)
    assert ok_again is True


def test_second_acquire_reports_holder_pid(workspace: Path) -> None:
    holder = _holder(workspace)
    try:
        ok, metadata = workspace_lease.try_acquire(port=18791)
    finally:
        _stop(holder)

    assert ok is False
    assert int(metadata.get("pid") or 0) > 0
    assert metadata.get("port") == 12345


def test_ensure_owned_acquires_free_workspace(workspace: Path) -> None:
    metadata = workspace_lease.ensure_owned(port=18792)

    assert workspace_lease.holds() is True
    assert metadata.get("port") == 18792


def test_ensure_owned_refuses_busy_workspace(workspace: Path) -> None:
    holder = _holder(workspace)
    try:
        with pytest.raises(RuntimeError) as excinfo:
            workspace_lease.ensure_owned(port=18793)
    finally:
        _stop(holder)

    message = str(excinfo.value)
    assert "already owns this workspace" in message
    assert "pid=" in message
    assert str(workspace.resolve() / ".g3ku" / "start.lock") in message


def test_ensure_owned_honours_allow_secondary(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(workspace_lease.ALLOW_SECONDARY_ENV, "1")
    holder = _holder(workspace)
    try:
        metadata = workspace_lease.ensure_owned(port=18794)
    finally:
        _stop(holder)

    assert metadata == {}
    assert workspace_lease.holds() is False
    assert workspace_lease.owns_workspace() is True


def test_reload_child_credentials_match_token_and_port(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = workspace_lease.lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("", encoding="utf-8")
    workspace_lease.owner_path().write_text(
        json.dumps({"pid": os.getppid(), "port": 18795, "root": "x", "token": "abc"}),
        encoding="utf-8",
    )

    monkeypatch.setenv(workspace_lease.OWNER_TOKEN_ENV, "abc")
    monkeypatch.setenv(workspace_lease.OWNER_PORT_ENV, "18795")
    assert workspace_lease.owner_from_env() is True
    assert workspace_lease.owns_workspace() is True

    monkeypatch.setenv(workspace_lease.OWNER_PORT_ENV, "18796")
    assert workspace_lease.owner_from_env() is False
    assert workspace_lease.owns_workspace() is False


def test_launcher_exposes_lease_bridge(workspace: Path) -> None:
    from g3ku.web import launcher

    assert launcher.holds_web_start_lock() is False
    assert launcher.web_runtime_owns_workspace() is False

    launcher.ensure_web_runtime_owned(port=18797)

    assert launcher.holds_web_start_lock() is True
    assert launcher.web_runtime_owns_workspace() is True
    identity = launcher.runtime_identity()
    assert identity["workspace"] == str(workspace.resolve())
    assert identity["owner"] == "self"
    assert identity["owner_pid"] == os.getpid()
    launcher.release_web_start_lock()


def test_workspace_path_env_override(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from g3ku.runtime.web_ceo_sessions import workspace_path

    assert workspace_path() == workspace.resolve()


def test_external_outbox_root_env_override(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from g3ku.runtime.external_outbox import _workspace_root

    assert _workspace_root() == workspace.resolve()


def test_external_registry_workspace_env_override(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from g3ku.runtime.external_sessions import _registry_workspace

    assert _registry_workspace() == workspace.resolve()


def test_boot_body_is_not_entered_without_ownership(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from g3ku.shells import web as shell_web

    def _boom():
        raise AssertionError("boot body must not run for a non-owner process")

    monkeypatch.setattr(shell_web, "_get_runtime_services_lock", _boom)
    monkeypatch.setattr(shell_web, "_global_agent", None, raising=False)

    asyncio.run(shell_web.ensure_web_runtime_services())


def test_lifespan_refuses_start_when_workspace_is_taken(workspace: Path) -> None:
    import asyncio

    import g3ku.web.main as web_main

    holder = _holder(workspace)
    try:
        with pytest.raises(RuntimeError) as excinfo:
            async def _run() -> None:
                async with web_main.lifespan(web_main.app):
                    pass

            asyncio.run(_run())
    finally:
        _stop(holder)

    assert "already owns this workspace" in str(excinfo.value)

