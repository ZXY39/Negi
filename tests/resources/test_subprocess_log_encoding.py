"""所有把子进程 stdout 续写进日志的 spawn 点都必须钉住 UTF-8 stdio。

Windows 上子进程继承的是文件句柄，不是父进程的 TextIOWrapper：
父进程 ``open(..., encoding="utf-8")`` 不解码子进程写进来的字节流，子进程自己的
``sys.stdout`` 编码由 locale（cp936）决定，中文就以 GBK 落进本应是 UTF-8 的日志。
这里逐个钉住 spawn 入参。
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    os.name != "nt", reason="Windows locale is the only place stdio defaults away from UTF-8"
)


def _capture_popen(monkeypatch, module) -> dict:
    captured: dict = {}

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)
    return captured


def _assert_utf8_stdio(env) -> None:
    assert env is not None, "spawn 必须显式传 env，否则子进程退回 locale 编码"
    assert env.get("PYTHONIOENCODING") == "utf-8"


@pytest.mark.parametrize("hidden", [False, True])
def test_web_spawn_pins_utf8_stdio(monkeypatch, tmp_path, hidden) -> None:
    import negi_bootstrap

    captured = _capture_popen(monkeypatch, negi_bootstrap)
    monkeypatch.setattr(negi_bootstrap, "VENV_PYTHON", tmp_path / "python.exe")
    # 干净环境：本机开发 shell 可能已带 PYTHONIOENCODING，那会让继承分支假绿。
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    stream = (tmp_path / "console.log").open("a", encoding="utf-8")
    try:
        negi_bootstrap._spawn_web_runtime(["web"], hidden=hidden, console_log_stream=stream)
    finally:
        stream.close()

    _assert_utf8_stdio(captured["kwargs"].get("env"))


def test_managed_worker_spawn_pins_utf8_stdio(monkeypatch, tmp_path) -> None:
    from g3ku.web import worker_control

    captured = _capture_popen(monkeypatch, worker_control)
    monkeypatch.setattr(worker_control, "auto_worker_enabled", lambda: True)
    monkeypatch.setattr(worker_control, "_active_process_locked", lambda: None)
    monkeypatch.setattr(
        worker_control,
        "get_bootstrap_security_service",
        lambda root: SimpleNamespace(active_master_key=lambda: "test-key"),
    )
    monkeypatch.setattr(worker_control, "_managed_worker_log_path", lambda: tmp_path / "managed-worker.log")
    monkeypatch.setattr(worker_control, "assign_process_to_kill_on_close_job", lambda process: True)
    monkeypatch.setattr(worker_control.protected_processes, "register", lambda *args, **kwargs: None)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)

    assert worker_control.start_managed_task_worker() is True

    _assert_utf8_stdio(captured["kwargs"].get("env"))


def _load_recovery_module():
    spec = importlib.util.spec_from_file_location("negi_recovery", ROOT / "packaging" / "recovery.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_recovery_relaunch_pins_utf8_stdio(monkeypatch, tmp_path) -> None:
    recovery = _load_recovery_module()
    captured = _capture_popen(monkeypatch, recovery)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"")

    recovery._relaunch(tmp_path, 18790)

    _assert_utf8_stdio(captured["kwargs"].get("env"))


def test_update_apply_spawn_pins_utf8_stdio(monkeypatch, tmp_path) -> None:
    from g3ku import update_apply

    captured = _capture_popen(monkeypatch, update_apply)
    monkeypatch.setattr(update_apply, "LOG_FILE", tmp_path / "update-apply.log")
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    monkeypatch.delenv("PYTHONUTF8", raising=False)

    update_apply._spawn_detached("negi_bootstrap.py", "web")

    _assert_utf8_stdio(captured["kwargs"].get("env"))
