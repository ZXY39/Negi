from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import g3ku.cli.commands as commands
import g3ku.web.launcher as launcher
import g3ku.web.main as web_main
from g3ku.deployment.data_root import DATA_DIR_ENV
from g3ku.deployment.data_root import reset_cache as reset_data_root_cache
from g3ku.deployment.runtime_startup import (
    BOOTSTRAP_PASSWORD_ENV,
    auto_unlock_from_env,
    ensure_persistent_workspace_dirs,
    seed_workspace_resources,
)
from main.service.task_terminal_callback import (
    TASK_TERMINAL_CALLBACK_TOKEN_ENV,
    TASK_TERMINAL_CALLBACK_URL_ENV,
)


class _SecurityStub:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self._unlocked = False

    def is_unlocked(self) -> bool:
        return self._unlocked

    def status(self) -> dict[str, str]:
        return {"mode": "locked"}

    def auto_unlock_master_key(self) -> str:
        return ""

    def activate_with_master_key(self, *, master_key: str) -> dict[str, str]:
        self.calls.append(("master_key", master_key))
        self._unlocked = True
        return {"mode": "unlocked"}

    def unlock(self, *, password: str) -> dict[str, str]:
        self.calls.append(("password", password))
        self._unlocked = True
        return {"mode": "unlocked"}


def test_ensure_persistent_workspace_dirs_creates_runtime_and_resource_roots(tmp_path: Path) -> None:
    ensure_persistent_workspace_dirs(tmp_path)

    for relative in (".g3ku", "memory", "sessions", "externaltools", "skills", "tools"):
        assert (tmp_path / relative).is_dir()


def test_startup_creates_temp_on_data_root_not_workspace(monkeypatch, tmp_path: Path) -> None:
    """启动建目录时 temp 挂数据根：在安装根 mkdir 一个空 temp 会让"临时文件已搬走"
    看上去没实现，也让清理面多一个永远存在的空壳。"""
    data_dir = tmp_path / "D-data"
    workspace = tmp_path / "install"
    workspace.mkdir()
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    reset_data_root_cache()
    try:
        created = ensure_persistent_workspace_dirs(workspace)
    finally:
        reset_data_root_cache()

    assert (data_dir / "temp").is_dir()
    assert not (workspace / "temp").exists()
    assert Path(created["temp"]) == data_dir / "temp"


def test_seed_workspace_resources_copies_missing_files_without_overwriting(tmp_path: Path) -> None:
    seed_root = tmp_path / "seed"
    (seed_root / "skills" / "demo").mkdir(parents=True)
    (seed_root / "tools" / "demo").mkdir(parents=True)
    (seed_root / "skills" / "demo" / "SKILL.md").write_text("seed-skill\n", encoding="utf-8")
    (seed_root / "tools" / "demo" / "resource.yaml").write_text("name: demo\n", encoding="utf-8")

    (tmp_path / "skills" / "demo").mkdir(parents=True)
    (tmp_path / "skills" / "demo" / "SKILL.md").write_text("local-skill\n", encoding="utf-8")

    copied = seed_workspace_resources(tmp_path, seed_root=seed_root)

    assert copied["tools"] == ["demo/resource.yaml"]
    assert (tmp_path / "tools" / "demo" / "resource.yaml").exists()
    assert (tmp_path / "skills" / "demo" / "SKILL.md").read_text(encoding="utf-8") == "local-skill\n"


def test_seed_migrates_user_added_resources_and_propagates_builtin_updates(tmp_path: Path) -> None:
    """首迁把用户自建资源一起带到数据根；之后内置资源更新能传播，用户改过的绝不覆盖。"""
    seed_root = tmp_path / "seed"
    live = tmp_path / "live"
    (seed_root / "skills" / "builtin").mkdir(parents=True)
    (seed_root / "skills" / "user-made").mkdir(parents=True)
    (seed_root / "skills" / "builtin" / "SKILL.md").write_text("builtin-v1\n", encoding="utf-8")
    (seed_root / "skills" / "user-made" / "SKILL.md").write_text("mine\n", encoding="utf-8")

    # 首迁：活目录空，内置与自建都拷过去。
    copied = seed_workspace_resources(live, seed_root=seed_root)
    assert "builtin/SKILL.md" in copied["skills"]
    assert "user-made/SKILL.md" in copied["skills"]
    assert (live / "skills" / "user-made" / "SKILL.md").read_text(encoding="utf-8") == "mine\n"

    # 用户改了内置；种子升级到 v2。
    (live / "skills" / "builtin" / "SKILL.md").write_text("user-edited\n", encoding="utf-8")
    (seed_root / "skills" / "builtin" / "SKILL.md").write_text("builtin-v2\n", encoding="utf-8")
    seed_workspace_resources(live, seed_root=seed_root)
    # 用户改过的保留，不被 v2 覆盖。
    assert (live / "skills" / "builtin" / "SKILL.md").read_text(encoding="utf-8") == "user-edited\n"

    # 另一个未改的内置资源：种子升级后应传播到活目录。
    (seed_root / "skills" / "clean").mkdir(parents=True)
    (seed_root / "skills" / "clean" / "SKILL.md").write_text("clean-v1\n", encoding="utf-8")
    seed_workspace_resources(live, seed_root=seed_root)
    (seed_root / "skills" / "clean" / "SKILL.md").write_text("clean-v2\n", encoding="utf-8")
    seed_workspace_resources(live, seed_root=seed_root)
    assert (live / "skills" / "clean" / "SKILL.md").read_text(encoding="utf-8") == "clean-v2\n"


def test_resource_workspace_is_the_data_root(monkeypatch, tmp_path: Path) -> None:
    from g3ku.deployment.data_root import resource_workspace

    data_dir = tmp_path / "D-data"
    monkeypatch.setenv(DATA_DIR_ENV, str(data_dir))
    reset_data_root_cache()
    try:
        assert resource_workspace() == data_dir
    finally:
        reset_data_root_cache()


def test_auto_unlock_from_env_uses_password_when_master_key_is_absent(monkeypatch) -> None:
    security = _SecurityStub()
    monkeypatch.setenv(BOOTSTRAP_PASSWORD_ENV, "demo-password")

    assert auto_unlock_from_env(security_service=security) == "password"
    assert security.calls == [("password", "demo-password")]


def test_web_command_forwards_no_worker(monkeypatch) -> None:
    captured: dict[str, object] = {}
    anchored: list[str] = []

    monkeypatch.setattr("g3ku.shells.web.run_web_shell", lambda **kwargs: captured.update(kwargs))
    # 入口锚定改的是真进程环境（TMP/TEMP/TMPDIR 与 tempfile.tempdir），CliRunner 不还原，
    # 让它会污染同会话里后面那些按临时目录判读写用例。这里换成记录桩：既钉住"入口锚定过"，
    # 又不把环境留给后面。锚定本身的行为由 test_runtime_temp_anchor.py 钉。
    monkeypatch.setattr(
        "g3ku.deployment.runtime_startup.anchor_process_temp_dir",
        lambda: anchored.append("entry") or "",
    )

    runner = CliRunner()
    result = runner.invoke(commands.app, ["web", "--no-worker"])

    assert result.exit_code == 0
    assert captured["with_worker"] is False
    assert anchored == ["entry"]


def test_prepare_web_server_start_uses_explicit_callback_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(
        TASK_TERMINAL_CALLBACK_URL_ENV,
        "http://web:18790/api/internal/task-terminal",
    )
    monkeypatch.setenv(TASK_TERMINAL_CALLBACK_TOKEN_ENV, "shared-token")
    monkeypatch.setattr(launcher, "_resolve_project_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "ensure_startup_config_ready", lambda: False)
    monkeypatch.setattr(launcher, "_ensure_frontend_ready", lambda: None)
    monkeypatch.setattr(launcher, "_resolve_web_bind", lambda host, port: ("0.0.0.0", 18790))
    monkeypatch.setattr(launcher, "_acquire_web_start_lock", lambda *, port: None)

    launcher.prepare_web_server_start(host=None, port=None, reload=False, with_worker=False)

    payload = json.loads((tmp_path / ".g3ku" / "internal-callback.json").read_text(encoding="utf-8"))
    assert payload["url"] == "http://web:18790/api/internal/task-terminal"
    assert payload["token"] == "shared-token"


def test_prepare_web_server_start_primes_workspace_and_attempts_env_unlock(monkeypatch, tmp_path: Path) -> None:
    calls: list[str] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(launcher, "_resolve_project_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "ensure_startup_config_ready", lambda: False)
    monkeypatch.setattr(launcher, "_ensure_frontend_ready", lambda: None)
    monkeypatch.setattr(launcher, "_resolve_web_bind", lambda host, port: ("0.0.0.0", 18790))
    monkeypatch.setattr(launcher, "_acquire_web_start_lock", lambda *, port: None)
    monkeypatch.setattr(launcher, "ensure_persistent_workspace_dirs", lambda root: calls.append(f"dirs:{root}"))
    monkeypatch.setattr(launcher, "seed_workspace_resources", lambda root, **kwargs: calls.append(f"seed:{root}"))
    monkeypatch.setattr(launcher, "auto_unlock_from_env", lambda workspace=None: calls.append(f"unlock:{workspace}") or "password")

    launcher.prepare_web_server_start(host=None, port=None, reload=False, with_worker=False)

    assert calls == [
        f"dirs:{tmp_path}",
        f"seed:{tmp_path}",
        f"unlock:{tmp_path}",
    ]


def test_web_lifespan_attempts_env_auto_unlock_before_runtime_boot(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("G3KU_WORKSPACE_DIR", str(tmp_path / "ws"))
    calls: list[str] = []

    monkeypatch.setattr(web_main, "frontend_assets_available", lambda: True)
    monkeypatch.setattr(web_main, "ensure_frontend_vendor_assets", lambda: None)
    monkeypatch.setattr(web_main, "auto_unlock_from_env", lambda **_: calls.append("unlock") or "password")

    class _Security:
        def is_unlocked(self) -> bool:
            return False

    monkeypatch.setattr(web_main, "get_bootstrap_security_service", lambda: _Security())

    with TestClient(web_main.app):
        pass

    assert calls == ["unlock"]


def test_web_lifespan_yields_while_runtime_warmup_still_running(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("G3KU_WORKSPACE_DIR", str(tmp_path / "ws"))
    """预热链里的模型回合不许挡在 bind 之前。

    uvicorn 只有在 lifespan 走到 yield 后才创建监听套接字，所以启动探活实际测的是
    "预热链跑完了没有"。排队补充消息的 boot replay 会把消息派成完整模型回合，
    一轮几十秒、429 时更久，网页因此永远打不开。
    """
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _model_turn_warmup() -> None:
        entered.set()
        await release.wait()

    async def _noop() -> None:
        return None

    class _Unlocked:
        def is_unlocked(self) -> bool:
            return True

    monkeypatch.setattr(web_main, "frontend_assets_available", lambda: True)
    monkeypatch.setattr(web_main, "ensure_frontend_vendor_assets", lambda: None)
    monkeypatch.setattr(web_main, "auto_unlock_from_env", lambda **_: None)
    monkeypatch.setattr(web_main, "get_bootstrap_security_service", lambda: _Unlocked())
    monkeypatch.setattr(web_main, "ensure_web_runtime_services", lambda agent=None: _model_turn_warmup())
    monkeypatch.setattr(web_main, "shutdown_web_runtime", lambda: _noop())

    async def _drive() -> bool:
        cm = web_main.lifespan(web_main.app)
        entered_context = False
        try:
            await asyncio.wait_for(cm.__aenter__(), timeout=2)
            entered_context = True
            await asyncio.wait_for(entered.wait(), timeout=2)
            task = web_main._RUNTIME_WARMUP_TASK
            assert task is not None, "runtime warm-up must be scheduled, not awaited"
            assert not task.done(), "warm-up must still be in flight when lifespan yields"
            release.set()
            await asyncio.wait_for(task, timeout=2)
        finally:
            if entered_context:
                await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=2)
        return entered_context

    assert asyncio.run(_drive()) is True


def test_run_worker_runtime_uses_env_auto_unlock(monkeypatch, tmp_path: Path) -> None:
    calls: list[str] = []
    original_runtime_role = os.environ.get("G3KU_TASK_RUNTIME_ROLE")

    class _Service:
        async def startup(self) -> None:
            raise RuntimeError("stop_after_unlock")

    class _Agent:
        def __init__(self) -> None:
            self.main_task_service = _Service()

        async def close_mcp(self) -> None:
            calls.append("close_mcp")

    monkeypatch.setattr(launcher, "_resolve_project_root", lambda: tmp_path)
    monkeypatch.setattr(launcher, "configure_openai_sdk_logging", lambda: None)
    monkeypatch.setattr(launcher, "ensure_startup_config_ready", lambda: False)
    monkeypatch.setattr(launcher, "ensure_persistent_workspace_dirs", lambda root: calls.append(f"dirs:{root}"))
    monkeypatch.setattr(launcher, "seed_workspace_resources", lambda root, **kwargs: calls.append(f"seed:{root}"))
    monkeypatch.setattr(launcher, "auto_unlock_from_env", lambda workspace=None: calls.append(f"unlock:{workspace}") or "password")
    monkeypatch.setattr(
        launcher,
        "load_config",
        lambda: type("Config", (), {"workspace_path": tmp_path})(),
    )
    monkeypatch.setattr(launcher, "sync_workspace_templates", lambda workspace: calls.append(f"sync:{workspace}"))
    monkeypatch.setattr(launcher, "_make_provider", lambda config: ("provider", config))
    monkeypatch.setattr(launcher, "_make_agent_loop", lambda config, bus, provider, debug_mode=False: _Agent())

    try:
        with pytest.raises(RuntimeError, match="stop_after_unlock"):
            asyncio.run(launcher.run_worker_runtime())

        assert calls[:4] == [
            f"dirs:{tmp_path}",
            f"seed:{tmp_path}",
            f"unlock:{tmp_path}",
            f"sync:{tmp_path}",
        ]
    finally:
        if original_runtime_role is None:
            os.environ.pop("G3KU_TASK_RUNTIME_ROLE", None)
        else:
            os.environ["G3KU_TASK_RUNTIME_ROLE"] = original_runtime_role


def _bind_config(host: str, port: int = 18790):
    class _Web:
        def __init__(self) -> None:
            self.host = host
            self.port = port

    class _Config:
        def __init__(self) -> None:
            self.web = _Web()

    return _Config()


def test_wildcard_config_host_does_not_expose_without_the_flag(monkeypatch) -> None:
    monkeypatch.setattr(launcher, "load_config", lambda: _bind_config("0.0.0.0"))
    assert launcher._resolve_web_bind(None, None) == ("127.0.0.1", 18790)


def test_wildcard_config_host_is_honored_when_passed_explicitly(monkeypatch) -> None:
    monkeypatch.setattr(launcher, "load_config", lambda: _bind_config("0.0.0.0"))
    assert launcher._resolve_web_bind("0.0.0.0", None) == ("0.0.0.0", 18790)


def test_specific_config_host_still_wins_over_loopback(monkeypatch) -> None:
    monkeypatch.setattr(launcher, "load_config", lambda: _bind_config("192.168.1.5"))
    assert launcher._resolve_web_bind(None, None) == ("192.168.1.5", 18790)


def test_empty_config_host_falls_back_to_loopback(monkeypatch) -> None:
    monkeypatch.setattr(launcher, "load_config", lambda: _bind_config(""))
    assert launcher._resolve_web_bind(None, None) == ("127.0.0.1", 18790)


def test_explicit_host_beats_config(monkeypatch) -> None:
    monkeypatch.setattr(launcher, "load_config", lambda: _bind_config("192.168.1.5", 19999))
    assert launcher._resolve_web_bind("127.0.0.1", None) == ("127.0.0.1", 19999)

