"""派生件（QQ 桥 / 桌面窗口 / 任务终态回调地址）的端口取本进程实际绑定的那个。

起因（2026-12-08 实测）：`C:\\Negi` 用 `--port 18791` 起，而配置包带来的
`config.web.port` 还是 18790。QQ 官方桥按配置把入站消息提交到 `127.0.0.1:18790`
（主实例），被 401 拒掉，QQ 侧表现为「发了没反应」。

托盘已在 `e898299c` 修过，本文件守住剩下三处同源点：QQ 桥的 loopback base URL、
桌面窗口的界面地址、进程树里残留的回调地址。它们的共同判据是「指向自己就不能读配置
里的端口，要读本进程实际绑定/落盘的那个」。
"""

from __future__ import annotations

from types import SimpleNamespace

import g3ku.qq_official.service as qq_service
import g3ku.shells.desktop as desktop
import g3ku.web.launcher as launcher

MAIN_PORT = 18790
SECOND_PORT = 18791


def _patch_sources(monkeypatch, *, bound: int, recorded_url: str, config_port: int) -> None:
    """把三级来源都钉住：进程内绑定端口、磁盘回调地址、配置端口。"""
    monkeypatch.setattr(launcher, "_ACTIVE_WEB_PORT", bound, raising=False)
    monkeypatch.setattr(
        launcher, "resolve_task_terminal_callback_url", lambda **kwargs: recorded_url
    )
    monkeypatch.setattr(
        launcher, "load_config", lambda: SimpleNamespace(web=SimpleNamespace(port=config_port))
    )


def _cfg(port: int) -> SimpleNamespace:
    return SimpleNamespace(web=SimpleNamespace(port=port))


def test_qq_bridge_submits_to_the_bound_port(monkeypatch) -> None:
    """主故障回归：绑定 18791、配置 18790 时，入站消息必须打 18791。"""
    _patch_sources(
        monkeypatch,
        bound=SECOND_PORT,
        recorded_url=f"http://127.0.0.1:{MAIN_PORT}/api/internal/task-terminal",
        config_port=MAIN_PORT,
    )
    bridge = qq_service.QqOfficialService(app_id="1906651653")
    assert bridge._effective_base_url(_cfg(MAIN_PORT)) == f"http://127.0.0.1:{SECOND_PORT}/api/v1"


def test_qq_bridge_uses_the_recorded_port_when_this_process_did_not_bind(
    monkeypatch,
    tmp_path,
) -> None:
    """桥跑在没有绑定端口的进程里时，靠磁盘回调地址认本机实例，仍不读配置。"""
    _patch_sources(
        monkeypatch,
        bound=0,
        recorded_url=f"http://127.0.0.1:{SECOND_PORT}/api/internal/task-terminal",
        config_port=MAIN_PORT,
    )
    bridge = qq_service.QqOfficialService(app_id="1906651653")
    assert bridge._effective_base_url(_cfg(MAIN_PORT)) == f"http://127.0.0.1:{SECOND_PORT}/api/v1"


def test_qq_bridge_falls_back_to_config_port(monkeypatch) -> None:
    """两级实际来源都没有时才回落配置值（全新启动、回调文件还没写）。"""
    _patch_sources(monkeypatch, bound=0, recorded_url="", config_port=MAIN_PORT)
    bridge = qq_service.QqOfficialService(app_id="1906651653")
    assert bridge._effective_base_url(_cfg(MAIN_PORT)) == f"http://127.0.0.1:{MAIN_PORT}/api/v1"


def test_desktop_window_opens_the_recorded_port(monkeypatch) -> None:
    """`negi window` 是独立进程：没有绑定端口，读落盘的实际端口，别开另一台实例。"""
    _patch_sources(
        monkeypatch,
        bound=0,
        recorded_url=f"http://127.0.0.1:{SECOND_PORT}/api/internal/task-terminal",
        config_port=MAIN_PORT,
    )
    assert desktop.shell_url() == f"http://127.0.0.1:{SECOND_PORT}/"


def test_desktop_window_keeps_an_explicit_port(monkeypatch) -> None:
    _patch_sources(monkeypatch, bound=SECOND_PORT, recorded_url="", config_port=MAIN_PORT)
    assert desktop.shell_url(9999) == "http://127.0.0.1:9999/"


def test_callback_url_is_repointed_when_the_port_changed(monkeypatch) -> None:
    """env 里残留的旧端口地址必须按本次端口重算，否则任务终态打到另一台实例。"""
    _patch_sources(monkeypatch, bound=SECOND_PORT, recorded_url="", config_port=MAIN_PORT)
    stale = f"http://127.0.0.1:{MAIN_PORT}/api/internal/task-terminal"
    assert launcher._resolve_callback_url(stale, SECOND_PORT) == (
        f"http://127.0.0.1:{SECOND_PORT}/api/internal/task-terminal"
    )


def test_callback_url_keeps_an_external_endpoint(monkeypatch) -> None:
    """显式配置的外部回调地址不动：只在「回环且端口变了」时重算。"""
    _patch_sources(monkeypatch, bound=SECOND_PORT, recorded_url="", config_port=MAIN_PORT)
    external = "https://callback.example.com:9000/api/internal/task-terminal"
    assert launcher._resolve_callback_url(external, SECOND_PORT) == external


def test_callback_url_is_generated_when_absent(monkeypatch) -> None:
    _patch_sources(monkeypatch, bound=SECOND_PORT, recorded_url="", config_port=MAIN_PORT)
    assert launcher._resolve_callback_url("", SECOND_PORT) == (
        f"http://127.0.0.1:{SECOND_PORT}/api/internal/task-terminal"
    )


def test_loopback_callback_port_reads_only_loopback_http() -> None:
    assert launcher._loopback_callback_port("http://127.0.0.1:18791/api/x") == 18791
    assert launcher._loopback_callback_port("http://localhost:1234/") == 1234
    assert launcher._loopback_callback_port("https://example.com:18791/") == 0
    assert launcher._loopback_callback_port("http://10.0.0.5:18791/") == 0
    assert launcher._loopback_callback_port("") == 0
