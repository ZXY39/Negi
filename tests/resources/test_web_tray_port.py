"""托盘的端口取本进程实际绑定的那个，不读 config.web.port。

起因（2026-12-08 实测）：C:\\Negi 这台用 `--port 18791` 起，config 里是 `web.port=18790`，
托盘进程却是 `tray --port 18790` —— 点「打开 Negi」跳到另一个实例。
"""

from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest

import g3ku.shells.web as web_shell
import g3ku.web.launcher as launcher

pytestmark = pytest.mark.skipif(os.name != "nt", reason="托盘只在 Windows 上派生")


class _FakeTray:
    pid = 4321

    def poll(self):
        return None


def _prepare(monkeypatch, *, bound_port: int, config_port: int) -> dict:
    monkeypatch.setattr(launcher, "_ACTIVE_WEB_PORT", bound_port, raising=False)
    monkeypatch.setattr(web_shell, "_global_tray_process", None, raising=False)
    monkeypatch.setattr(
        web_shell,
        "get_runtime_config",
        lambda *args, **kwargs: (SimpleNamespace(web=SimpleNamespace(port=config_port)), 1, False),
    )
    captured: dict = {}

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return _FakeTray()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    import sys

    monkeypatch.setitem(sys.modules, "pystray", type(sys)("pystray"))
    return captured


def test_tray_uses_the_bound_port_not_the_config_port(monkeypatch) -> None:
    captured = _prepare(monkeypatch, bound_port=18791, config_port=18790)
    web_shell._ensure_tray_icon_running()
    argv = captured["argv"]
    assert argv[:5] == [os.sys.executable, "-m", "g3ku", "tray", "--port"]
    assert argv[5] == "18791"


def test_tray_falls_back_to_config_port_before_the_port_is_resolved(monkeypatch) -> None:
    captured = _prepare(monkeypatch, bound_port=0, config_port=18790)
    web_shell._ensure_tray_icon_running()
    assert captured["argv"][5] == "18790"
