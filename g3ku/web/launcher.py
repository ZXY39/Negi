from __future__ import annotations

import asyncio
import atexit
import json
import os
import secrets
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import typer

from g3ku.config.loader import ensure_startup_config_ready, load_config
from g3ku.deployment.data_root import data_root
from g3ku.deployment.runtime_startup import (
    auto_unlock_from_env,
    ensure_persistent_workspace_dirs,
    seed_workspace_resources,
)
from g3ku.runtime.bootstrap_factory import make_agent_loop as _make_agent_loop
from g3ku.runtime.bootstrap_factory import make_provider as _make_provider
from g3ku.security import BOOTSTRAP_MASTER_KEY_ENV, get_bootstrap_security_service
from g3ku.utils.helpers import sync_workspace_templates
from g3ku.utils.sdk_logging import configure_openai_sdk_logging
from g3ku.web import workspace_lease
from g3ku.web.worker_control import WEB_AUTO_WORKER_ENV
from main.service.task_terminal_callback import (
    TASK_TERMINAL_CALLBACK_PATH,
    TASK_TERMINAL_CALLBACK_TOKEN_ENV,
    TASK_TERMINAL_CALLBACK_URL_ENV,
    resolve_task_terminal_callback_url,
    save_task_terminal_callback_config,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_ENTRY = PROJECT_ROOT / "g3ku" / "web" / "frontend" / "org_graph.html"


def _resolve_project_root() -> Path:
    os.chdir(PROJECT_ROOT)
    return PROJECT_ROOT


def _ensure_frontend_ready() -> None:
    if not FRONTEND_ENTRY.exists():
        raise typer.BadParameter(f"Missing frontend entry file: {FRONTEND_ENTRY}")


_LOOPBACK_BIND_HOST = "127.0.0.1"
# 管理面没有鉴权，所以通配地址不能靠配置自动生效：只有命令行显式 `--host` 才外露。
_WILDCARD_BIND_HOSTS = frozenset({"0.0.0.0", "::", "[::]", "*"})

# 本进程实际绑定的端口。托盘、回调地址这类"指向自己"的派生件必须用它，不能用
# `config.web.port`：命令行 `--port` 与配置不一致时（同机并存两个 checkout 很常见），
# 读配置会把托盘指到另一个实例的页面上。
_ACTIVE_WEB_PORT = 0


def active_web_port() -> int:
    """``run_web_server_entrypoint`` 解析出的绑定端口；0 表示还没解析。"""
    return int(_ACTIVE_WEB_PORT or 0)


def _remember_active_web_port(port: int) -> None:
    global _ACTIVE_WEB_PORT
    _ACTIVE_WEB_PORT = int(port or 0)


def _loopback_callback_port(url: str) -> int:
    """回环回调地址里的端口；非 http、非回环主机、解析不出端口都返回 0。"""
    try:
        parsed = urlparse(str(url or "").strip())
    except ValueError:
        return 0
    if str(parsed.scheme or "").lower() != "http":
        return 0
    if str(parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        return 0
    try:
        return int(parsed.port or 0)
    except ValueError:
        return 0


def loopback_web_port(*, fallback: int = 0) -> int:
    """派生件（托盘、QQ 桥、桌面窗口）要打的那个回环端口。

    依次取：本进程实际绑定的端口 → 磁盘上记的回调地址端口（跨进程唯一可信来源，
    `start.lock` 被实例独占锁着读不了）→ 调用方给的配置值 → 配置里的 web.port →
    默认端口。命令行 `--port` 与 `config.web.port` 分叉时（同机并存两个 checkout
    是常态），只读配置会把派生件指到另一台实例上。
    """
    bound = active_web_port()
    if bound:
        return int(bound)
    try:
        recorded = _loopback_callback_port(
            resolve_task_terminal_callback_url(workspace=PROJECT_ROOT)
        )
    except Exception:
        recorded = 0
    if recorded:
        return int(recorded)
    if fallback:
        return int(fallback)
    try:
        return int(load_config().web.port or 0) or 18790
    except Exception:
        return 18790


def _resolve_callback_url(existing: str, resolved_port: int) -> str:
    """本次启动要用的任务终态回调地址。

    进程树里残留的 `G3KU_INTERNAL_CALLBACK_URL` 会一直生效（env 被子进程继承）：
    端口变了仍按旧端口写回调地址，任务终态就会回传到另一台实例上。残留地址是
    回环且端口与本次不同就重算；外部显式地址（https / 非回环主机）原样保留。
    """
    text = str(existing or "").strip()
    target = f"http://127.0.0.1:{int(resolved_port)}{TASK_TERMINAL_CALLBACK_PATH}"
    stale_port = _loopback_callback_port(text)
    if stale_port and stale_port != int(resolved_port):
        typer.echo(f"[negi] internal callback url re-pointed: :{stale_port} -> :{int(resolved_port)}")
        return target
    return text or target


def _resolve_web_bind(host: str | None, port: int | None) -> tuple[str, int]:
    cfg = load_config()
    explicit = str(host or "").strip()
    configured = str(getattr(cfg.web, "host", "") or "").strip()
    if explicit:
        resolved_host = explicit
    elif configured and configured not in _WILDCARD_BIND_HOSTS:
        resolved_host = configured
    else:
        resolved_host = _LOOPBACK_BIND_HOST
        if configured:
            typer.echo(
                f"[negi] web.host={configured} would expose the unauthenticated admin surface; "
                f"binding {_LOOPBACK_BIND_HOST} instead. Pass --host {configured} to expose it on purpose."
            )
    resolved_port = int(port if port is not None else getattr(cfg.web, "port", 18790) or 18790)
    return resolved_host, resolved_port


def _web_runtime_cmdline_matches(cmdline: list[str]) -> bool:
    args = [str(item) for item in list(cmdline or [])]
    for index, part in enumerate(args):
        if part == "-m" and index + 2 < len(args) and args[index + 1] == "g3ku" and args[index + 2] == "web":
            return True
        if part == "-c" and index + 1 < len(args) and "run_web_server_entrypoint" in args[index + 1]:
            return True
    return False


def _request_runtime_exit(port: int, *, timeout: float = 20.0) -> bool:
    """Ask a live instance to pause its work and stop before we force-kill it."""
    body = json.dumps({"pause_running_work": True}).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}/api/bootstrap/exit",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200) or 200) < 400
    except Exception:
        return False


def _terminate_stale_web_runtime_processes(*, port: int | None = None) -> list[int]:
    """Stop leftover `python -m g3ku web` servers of this workspace.

    The graceful path is tried first: `/api/bootstrap/exit` pauses running work
    and writes the shutdown-pause ledger, so the next start resumes silently
    instead of treating the task as an abnormal interruption. Only processes
    still alive after the wait are force-killed (the old behavior).
    """
    try:
        import psutil
    except Exception:
        return []
    root = _resolve_project_root()
    root_key = str(root).replace("/", "\\").casefold() if os.name == "nt" else str(root)
    venv_python = root / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    venv_key = str(venv_python).replace("/", "\\").casefold() if os.name == "nt" else str(venv_python)
    own_pid = os.getpid()
    ancestor_pids: set[int] = set()
    try:
        ancestor = psutil.Process(own_pid)
        while ancestor is not None:
            ancestor_pids.add(int(ancestor.pid))
            ancestor = ancestor.parent()
    except Exception:
        ancestor_pids.add(own_pid)
    victims: list[object] = []
    for proc in psutil.process_iter(attrs=["pid", "exe", "cmdline"]):
        try:
            pid = int(proc.info.get("pid") or 0)
            if not pid or pid in ancestor_pids:
                continue
            if not _web_runtime_cmdline_matches(list(proc.info.get("cmdline") or [])):
                continue
            exe = str(proc.info.get("exe") or "")
            exe_key = exe.replace("/", "\\").casefold() if os.name == "nt" else exe
            same_venv = bool(exe_key) and exe_key == venv_key
            same_workspace = False
            try:
                cwd = str(proc.cwd() or "")
                cwd_key = cwd.replace("/", "\\").casefold() if os.name == "nt" else cwd
                same_workspace = bool(cwd_key) and cwd_key == root_key
            except Exception:
                same_workspace = False
            if not same_venv and not same_workspace:
                continue
            victims.append(proc)
        except Exception:
            continue
    if victims and port:
        if _request_runtime_exit(int(port)):
            typer.echo("[negi] graceful exit requested; waiting for the old runtime to pause its work and stop...")
            deadline = time.monotonic() + 40.0
            while victims and time.monotonic() < deadline:
                try:
                    _gone, alive = psutil.wait_procs(list(victims), timeout=0.5)
                except Exception:
                    break
                victims = list(alive)
                if not victims:
                    break
    killed: list[int] = []
    for proc in victims:
        try:
            proc.kill()
            killed.append(int(proc.pid))
        except Exception:
            continue
    if killed:
        try:
            psutil.wait_procs(victims, timeout=3)
        except Exception:
            pass
    return killed


def holds_web_start_lock() -> bool:
    """本进程是否就是"这个工作区的 web 服务"。

    锁句柄只在 ``workspace_lease`` 成功拿到工作区锁之后存在，所以它是进程内的
    一个事实，不需要问操作系统：worker、脚本、测试里直接构造运行时的进程恒为
    False。web cron 与启动闸门用它判"该不该由我起"。
    """
    return workspace_lease.holds()


def web_runtime_owns_workspace() -> bool:
    """本进程是否有权跑这个工作区的副作用启动车道。"""
    return workspace_lease.owns_workspace()


def ensure_web_runtime_owned(*, port: int = 0) -> dict[str, object]:
    """启动闸门：拿到所有权，或按旧行为放行，或抛错拒绝启动。"""
    return workspace_lease.ensure_owned(port=port)


def release_web_start_lock() -> None:
    workspace_lease.release()


def _argv_port() -> int:
    """``python -m uvicorn ... --port N`` 直起时，横幅要显示的端口。

    程序内 ``uvicorn.run`` 不走这条路；启动器路径优先用 ``active_web_port()``。
    """
    try:
        args = [str(item) for item in sys.argv]
        for index, part in enumerate(args):
            if part == "--port" and index + 1 < len(args):
                return int(args[index + 1])
            if part.startswith("--port="):
                return int(part.split("=", 1)[1])
    except Exception:
        return 0
    return 0


def runtime_identity() -> dict[str, object]:
    """启动横幅与 /api/bootstrap/status 共用的身份信息。"""
    metadata = workspace_lease.read_metadata()
    if workspace_lease.holds():
        owner = "self"
        owner_pid = int(metadata.get("pid") or 0)
    elif workspace_lease.owner_from_env():
        owner = "reload-child"
        owner_pid = int(metadata.get("pid") or 0)
    elif workspace_lease.allow_secondary():
        owner = "secondary"
        owner_pid = 0
    else:
        owner = "none"
        owner_pid = 0
    return {
        "workspace": str(workspace_lease.workspace_dir()),
        "data_root": str(data_root()),
        "port": int(active_web_port() or _argv_port() or metadata.get("port") or 0),
        "owner": owner,
        "owner_pid": owner_pid,
        "lock": str(workspace_lease.lock_path()),
    }


def _acquire_web_start_lock(*, port: int) -> dict[str, object]:
    release_web_start_lock()
    try:
        metadata = workspace_lease.ensure_owned(port=port)
    except RuntimeError as exc:
        raise typer.BadParameter(
            "Another `negi web` process is already running for this workspace "
            f"({exc})."
        ) from exc
    atexit.register(release_web_start_lock)
    return metadata


def prepare_web_server_start(
    *,
    host: str | None,
    port: int | None,
    reload: bool,
    with_worker: bool,
) -> tuple[Path, str, int]:
    root = _resolve_project_root()
    configure_openai_sdk_logging()
    ensure_startup_config_ready()
    ensure_persistent_workspace_dirs(root)
    seed_workspace_resources(data_root(), seed_root=root)
    auto_unlock_from_env(workspace=root)
    _ensure_frontend_ready()
    resolved_host, resolved_port = _resolve_web_bind(host, port)
    stale_pids = _terminate_stale_web_runtime_processes(port=resolved_port)
    if stale_pids:
        typer.echo(
            "[negi] terminated stale `negi web` runtime process(es): "
            + ", ".join(f"pid={pid}" for pid in stale_pids)
        )
    lock_metadata = _acquire_web_start_lock(port=resolved_port)
    if workspace_lease.holds():
        # uvicorn --reload 的子进程不继承模块里的锁句柄，用环境变量把
        # "我是持锁者的 reload 子进程" 这条事实传下去；子进程还要校验
        # token 与端口，二者都对得上才算 owner。
        os.environ[workspace_lease.OWNER_TOKEN_ENV] = str(lock_metadata.get("token") or "")
        os.environ[workspace_lease.OWNER_PORT_ENV] = str(resolved_port)

    callback_url = _resolve_callback_url(
        str(os.getenv(TASK_TERMINAL_CALLBACK_URL_ENV, "") or ""), resolved_port
    )
    callback_token = str(os.getenv(TASK_TERMINAL_CALLBACK_TOKEN_ENV, "") or "").strip()
    if not callback_token:
        callback_token = secrets.token_urlsafe(24)
    os.environ[TASK_TERMINAL_CALLBACK_URL_ENV] = callback_url
    os.environ[TASK_TERMINAL_CALLBACK_TOKEN_ENV] = callback_token
    save_task_terminal_callback_config(workspace=root, url=callback_url, token=callback_token)
    if with_worker and not reload:
        os.environ[WEB_AUTO_WORKER_ENV] = "1"
    else:
        os.environ.pop(WEB_AUTO_WORKER_ENV, None)
    return root, resolved_host, resolved_port


def _print_update_reminder() -> None:
    """启动时把已查到的新版本说出来，但绝不为此联网：只读台账。

    没查过（首次安装、离线设备）就保持安静 —— 把"没查过"渲染成"已是最新"或
    在启动路径上塞一次外网往返，都是这条横幅要避免的。
    """
    try:
        from g3ku import __version__
        from g3ku.update_check import ledger_newer_now, read_update_ledger

        ledger = read_update_ledger()
        if not ledger_newer_now(ledger):
            return
        latest = str(ledger.get("latest_tag") or "").strip()
        typer.echo(
            f"[negi] 发现新版本 {latest}（当前 v{__version__}）："
            "在网页「设置」里点「重启并更新」，或在项目目录给安装脚本加 -Upgrade"
        )
    except Exception:
        pass


def run_web_server_entrypoint(
    *,
    host: str | None = None,
    port: int | None = None,
    reload: bool = False,
    log_level: str = "info",
    with_worker: bool = True,
) -> None:
    _root, resolved_host, resolved_port = prepare_web_server_start(
        host=host,
        port=port,
        reload=reload,
        with_worker=with_worker,
    )
    _remember_active_web_port(resolved_port)
    _print_update_reminder()
    try:
        from g3ku.deployment.entry_repair import repair_entries

        report = repair_entries()
        if report.get("autostart") != "untouched" or report.get("shortcuts"):
            typer.echo(f"[negi] entry-surface repair: {report}")
    except Exception as exc:  # noqa: BLE001 - 入口面修复绝不挡启动
        typer.echo(f"[negi] entry-surface repair skipped: {exc}")
    try:
        if with_worker and reload:
            typer.echo(
                "[negi] worker auto-start is disabled when --reload is enabled; "
                "run `python -m g3ku worker` separately."
            )
        from g3ku.web.main import run_server

        run_server(
            host=resolved_host,
            port=resolved_port,
            reload=reload,
            log_level=log_level,
        )
    finally:
        release_web_start_lock()


def run_default_web_entrypoint() -> None:
    run_web_server_entrypoint()


async def run_worker_runtime() -> None:
    from g3ku.bus.queue import MessageBus

    root = _resolve_project_root()
    configure_openai_sdk_logging()
    ensure_persistent_workspace_dirs(root)
    seed_workspace_resources(data_root(), seed_root=root)
    auto_unlock_from_env(workspace=root)
    os.environ["G3KU_TASK_RUNTIME_ROLE"] = "worker"
    master_key = str(os.environ.pop(BOOTSTRAP_MASTER_KEY_ENV, "")).strip()
    if master_key:
        get_bootstrap_security_service(Path.cwd()).activate_with_master_key(master_key=master_key)
    ensure_startup_config_ready()
    config = load_config()
    sync_workspace_templates(config.workspace_path)
    bus = MessageBus()
    provider = _make_provider(config)
    agent = _make_agent_loop(config, bus, provider, debug_mode=False)
    service = getattr(agent, "main_task_service", None)
    if service is None:
        raise RuntimeError("main_task_service_unavailable")
    try:
        await service.startup()
        while True:
            await asyncio.sleep(1.0)
    finally:
        await agent.close_mcp()
