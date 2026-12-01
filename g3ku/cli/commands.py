"""CLI commands for Negi."""

import asyncio
import os
import select
import sys
import warnings
from pathlib import Path

import typer
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import HTML
from prompt_toolkit.history import FileHistory
from prompt_toolkit.patch_stdout import patch_stdout
from rich.console import Console
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text

from g3ku import __logo__, __version__
from g3ku.config.schema import Config
from g3ku.resources.tool_settings import MemoryRuntimeSettings, load_tool_settings_from_manifest
from g3ku.runtime.bootstrap_factory import make_agent_loop as _runtime_make_agent_loop
from g3ku.runtime.bootstrap_factory import make_provider as _runtime_make_provider
from g3ku.utils.helpers import resolve_path_in_workspace, sync_workspace_templates
from g3ku.utils.net_env import normalize_no_proxy_env
from g3ku.web.launcher import run_worker_runtime

app = typer.Typer(
    name="negi",
    help="Negi - Personal AI Assistant",
    no_args_is_help=True,
)

# Redirected streams keep the locale's ANSI code page (e.g. cp1252 on an
# English Windows). Rich renders help with box-drawing characters, so an
# unencodable stream turns `negi --help > file` into a UnicodeEncodeError;
# degrading the glyphs keeps the command usable.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

console = Console()
EXIT_COMMANDS = {"exit", "quit", "/exit", "/quit", ":q"}

# ---------------------------------------------------------------------------
# CLI input: prompt_toolkit for editing, paste, history, and display
# ---------------------------------------------------------------------------

_PROMPT_SESSION: PromptSession | None = None
_SAVED_TERM_ATTRS = None  # original termios settings, restored on exit


def _safe_text_for_console(text: str) -> str:
    """Best-effort conversion for legacy Windows consoles (e.g., GBK)."""
    encoding = getattr(getattr(sys, "stdout", None), "encoding", None) or "utf-8"
    try:
        text.encode(encoding)
        return text
    except Exception:
        return text.encode(encoding, errors="replace").decode(encoding, errors="replace")


def _logo() -> str:
    return _safe_text_for_console(__logo__)


def _suppress_noisy_dependency_warnings() -> None:
    """Suppress known third-party dependency noise in CLI output."""
    warnings.filterwarnings(
        "ignore",
        message=r".*doesn't match a supported version.*",
    )
    try:
        from requests import RequestsDependencyWarning
    except Exception:
        return
    warnings.filterwarnings("ignore", category=RequestsDependencyWarning)


_suppress_noisy_dependency_warnings()


def _set_debug_mode(enabled: bool) -> None:
    """Enable runtime debug trace toggles for the current process."""
    if not enabled:
        return
    from loguru import logger

    os.environ["G3KU_DEBUG_TRACE"] = "1"
    logger.enable("g3ku")
    logger.info("Debug mode enabled (G3KU_DEBUG_TRACE=1)")


def _flush_pending_tty_input() -> None:
    """Drop unread keypresses typed while the model was generating output."""
    try:
        fd = sys.stdin.fileno()
        if not os.isatty(fd):
            return
    except Exception:
        return

    try:
        import termios
        termios.tcflush(fd, termios.TCIFLUSH)
        return
    except Exception:
        pass

    try:
        while True:
            ready, _, _ = select.select([fd], [], [], 0)
            if not ready:
                break
            if not os.read(fd, 4096):
                break
    except Exception:
        return


def _restore_terminal() -> None:
    """Restore terminal to its original state (echo, line buffering, etc.)."""
    if _SAVED_TERM_ATTRS is None:
        return
    try:
        import termios
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _SAVED_TERM_ATTRS)
    except Exception:
        pass


def _init_prompt_session(workspace: Path | None = None) -> None:
    """Create the prompt_toolkit session with persistent file history."""
    global _PROMPT_SESSION, _SAVED_TERM_ATTRS

    # Save terminal state so we can restore it on exit
    try:
        import termios
        _SAVED_TERM_ATTRS = termios.tcgetattr(sys.stdin.fileno())
    except Exception:
        pass

    history_root = workspace if workspace is not None else Path.cwd()
    history_file = history_root / ".g3ku" / "history" / "cli_history"
    history_file.parent.mkdir(parents=True, exist_ok=True)

    _PROMPT_SESSION = PromptSession(
        history=FileHistory(str(history_file)),
        enable_open_in_editor=False,
        multiline=False,   # Enter submits (single line mode)
    )


def _print_agent_response(response: str, render_markdown: bool) -> None:
    """Render assistant response with consistent terminal styling."""
    content = response or ""
    body = Markdown(content) if render_markdown else Text(content)
    console.print()
    console.print(f"[cyan]{_logo()} Negi[/cyan]")
    console.print(body)
    console.print()


def _is_exit_command(command: str) -> bool:
    """Return True when input should end interactive chat."""
    return command.lower() in EXIT_COMMANDS


async def _read_interactive_input_async() -> str:
    """Read user input using prompt_toolkit (handles paste, history, display).

    prompt_toolkit natively handles:
    - Multiline paste (bracketed paste mode)
    - History navigation (up/down arrows)
    - Clean display (no ghost characters or artifacts)
    """
    if _PROMPT_SESSION is None:
        raise RuntimeError("Call _init_prompt_session() first")
    try:
        with patch_stdout():
            return await _PROMPT_SESSION.prompt_async(
                HTML("<b fg='ansiblue'>You:</b> "),
            )
    except EOFError as exc:
        raise KeyboardInterrupt from exc



def version_callback(value: bool):
    if value:
        console.print(f"{_logo()} Negi v{__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        None, "--version", "-v", callback=version_callback, is_eager=True
    ),
):
    """Negi - Personal AI Assistant."""
    normalize_no_proxy_env()
    _suppress_noisy_dependency_warnings()


# ============================================================================
# Onboard / Setup
# ============================================================================


@app.command()
def onboard(
    project: bool = typer.Option(
        False,
        "--project",
        help="Use project-local ./.g3ku/config.json and workspace at current directory.",
    ),
):
    """Initialize Negi configuration and workspace."""
    from g3ku.config.loader import (
        build_project_config_from_example,
        get_config_path,
        load_config,
        save_config,
    )
    from g3ku.utils.helpers import get_workspace_path

    config_path = (Path.cwd() / ".g3ku" / "config.json") if project else get_config_path()

    if config_path.exists():
        console.print(f"[yellow]Config already exists at {config_path}[/yellow]")
        console.print("  [bold]y[/bold] = overwrite from project example config")
        console.print("  [bold]N[/bold] = re-save current config in compact format")
        if typer.confirm("Overwrite?"):
            config = build_project_config_from_example()
            if project:
                save_config(config, config_path)
            else:
                save_config(config)
            console.print(f"[green]OK[/green] Config rebuilt from example at {config_path}")
        else:
            config = load_config(config_path if project else None)
            if project:
                save_config(config, config_path)
            else:
                save_config(config)
            console.print(f"[green]OK[/green] Config refreshed at {config_path} (existing values preserved)")
    else:
        config = build_project_config_from_example()
        if project:
            save_config(config, config_path)
        else:
            save_config(config)
        console.print(f"[green]OK[/green] Created config from example at {config_path}")

    # Create workspace
    workspace = get_workspace_path(config.agents.defaults.workspace if "config" in locals() else None)

    if not workspace.exists():
        workspace.mkdir(parents=True, exist_ok=True)
        console.print(f"[green]OK[/green] Created workspace at {workspace}")

    sync_workspace_templates(workspace)

    console.print(f"\n{_logo()} Negi is ready!")
    console.print("\nNext steps:")
    console.print(f"  1. Add your API key to [cyan]{config_path}[/cyan]")
    console.print("     Bind an OpenAI Chat (/v1/chat/completions) or Responses (/v1/responses) endpoint")
    console.print("  2. Chat: [cyan]negi agent -m \"Hello!\"[/cyan]")
    if project:
        console.print("  3. Keep [cyan].g3ku/[/cyan], [cyan]memory/[/cyan], and [cyan]sessions/[/cyan] local; they contain private runtime state")
    console.print("\n[dim]需要接入 IM 渠道？参考 External Agent API（docs/architecture/external-agent-api.md）与 bridges/qq-onebot 示例桥。[/dim]")

def _make_provider(config: Config, *, scope: str = "ceo"):
    """Create the configured chat backend for a runtime scope."""
    try:
        return _runtime_make_provider(config, scope=scope)
    except (ValueError, RuntimeError) as exc:
        console.print("[red]Configuration error:[/red]")
        console.print(str(exc))
        raise typer.Exit(1) from exc


def _load_memory_runtime_settings(config: Config) -> MemoryRuntimeSettings | None:
    try:
        return load_tool_settings_from_manifest(config.workspace_path, "memory_runtime", MemoryRuntimeSettings)
    except Exception:
        return None


def _memory_startup_self_check(config: Config) -> None:
    """Print startup diagnostics for the memory agent runtime."""
    mem_cfg = _load_memory_runtime_settings(config)
    if mem_cfg is None:
        console.print("[yellow]Memory self-check:[/yellow] tools/memory_runtime/resource.yaml is missing or invalid.")
        return
    if not mem_cfg.enabled:
        console.print("[yellow]Memory self-check:[/yellow] tools/memory_runtime settings.enabled=false (disabled).")
        return

    console.print("[green]Memory self-check:[/green] queued markdown runtime enabled")


def _make_agent_loop(
    config: Config,
    bus,
    provider,
    *,
    debug_mode: bool = False,
    cron_service=None,
    session_manager=None,
):
    """Create the configured agent runtime."""
    _memory_startup_self_check(config)
    try:
        return _runtime_make_agent_loop(
            config,
            bus,
            provider,
            debug_mode=debug_mode,
            cron_service=cron_service,
            session_manager=session_manager,
        )
    except (ValueError, RuntimeError) as exc:
        console.print("[red]Configuration error:[/red]")
        console.print(str(exc))
        raise typer.Exit(1) from exc


# ============================================================================
# Web / Server
# ============================================================================


@app.command()
def web(
    host: str | None = typer.Option(None, "--host", help="Web bind host. Defaults to web.host from project config."),
    port: int | None = typer.Option(None, "--port", "-p", help="Web bind port. Defaults to web.port from project config."),
    reload: bool = typer.Option(False, "--reload/--no-reload", help="Enable auto-reload"),
    debug: bool = typer.Option(False, "--debug/--no-debug", help="Enable full backend debug trace logs."),
    with_worker: bool = typer.Option(True, "--with-worker/--no-worker", help="Allow the web process to manage a local task worker."),
):
    """Start Negi Web UI."""
    from g3ku.deployment.runtime_startup import anchor_process_temp_dir

    anchor_process_temp_dir()

    from g3ku.utils.iocp_guard import install_iocp_hardening

    install_iocp_hardening()

    from g3ku.shells.web import run_web_shell

    run_web_shell(
        host=host,
        port=port,
        reload=reload,
        debug=debug,
        set_debug_mode=_set_debug_mode,
        with_worker=with_worker,
    )


@app.command()
def window(
    port: int | None = typer.Option(None, "--port", "-p", help="Web port to attach the window to. Defaults to web.port from project config."),
):
    """Open the Negi desktop window (WebView2) against a running server."""
    from g3ku.shells.desktop import run_desktop_shell, server_reachable, shell_url

    target = shell_url(port)
    if not server_reachable(target):
        console.print(f"[yellow]Negi 没有在 {target} 上运行[/yellow]")
        console.print("  先运行 [bold]negi[/bold] 起服务（它会在浏览器打开界面），再运行 [bold]negi window[/bold]")
        raise typer.Exit(code=1)
    raise typer.Exit(code=run_desktop_shell(url=target))


@app.command()
def tray(
    port: int = typer.Option(18790, "--port", "-p", help="Web port the tray icon opens and exits."),
):
    """Show the Windows tray icon (open Negi / confirmed exit) for a running web service."""
    from g3ku.shells.tray import run_tray

    raise typer.Exit(code=run_tray(port))


@app.command()
def worker():
    """Start the background task worker."""
    from g3ku.deployment.runtime_startup import anchor_process_temp_dir

    anchor_process_temp_dir()

    from g3ku.utils.iocp_guard import install_iocp_hardening

    install_iocp_hardening()

    asyncio.run(run_worker_runtime())




# ============================================================================
# Agent Commands
# ============================================================================


@app.command()
def agent(
    message: str = typer.Option(None, "--message", "-m", help="Message to send to the agent"),
    session_id: str = typer.Option("cli:direct", "--session", "-s", help="Session ID"),
    markdown: bool = typer.Option(True, "--markdown/--no-markdown", help="Render assistant output as Markdown"),
    logs: bool = typer.Option(False, "--logs/--no-logs", help="Show Negi runtime logs during chat"),
    debug: bool = typer.Option(False, "--debug/--no-debug", help="Enable full backend debug trace logs."),
):
    """Interact with the agent directly."""
    from g3ku.config.loader import get_data_dir, load_config
    from g3ku.shells.cli import run_agent_shell

    run_agent_shell(
        message=message,
        session_id=session_id,
        markdown=markdown,
        logs=logs,
        debug=debug,
        console=console,
        logo_text=_logo(),
        load_config=load_config,
        get_data_dir=get_data_dir,
        make_provider=_make_provider,
        make_agent_loop=_make_agent_loop,
        set_debug_mode=_set_debug_mode,
        sync_workspace_templates=sync_workspace_templates,
        init_prompt_session=_init_prompt_session,
        flush_pending_tty_input=_flush_pending_tty_input,
        restore_terminal=_restore_terminal,
        read_interactive_input_async=_read_interactive_input_async,
        is_exit_command=_is_exit_command,
        print_agent_response=_print_agent_response,
    )


# ============================================================================
# Cron Commands
# ============================================================================

cron_app = typer.Typer(help="Manage scheduled tasks")
app.add_typer(cron_app, name="cron")


@cron_app.command("list")
def cron_list(
    all: bool = typer.Option(False, "--all", "-a", help="Include disabled jobs"),
):
    """List scheduled jobs."""
    from g3ku.config.loader import get_data_dir
    from g3ku.cron.service import CronService

    store_path = get_data_dir() / "cron" / "jobs.json"
    service = CronService(store_path)

    jobs = service.list_jobs(include_disabled=all)

    if not jobs:
        console.print("No scheduled jobs.")
        return

    table = Table(title="Scheduled Jobs")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Schedule")
    table.add_column("Status")
    table.add_column("Next Run")

    import time
    from datetime import datetime as _dt

    from g3ku.cron.timezones import resolve_timezone
    for job in jobs:
        # Format schedule
        if job.schedule.kind == "every":
            sched = f"every {(job.schedule.every_ms or 0) // 1000}s"
        elif job.schedule.kind == "cron":
            sched = f"{job.schedule.expr or ''} ({job.schedule.tz})" if job.schedule.tz else (job.schedule.expr or "")
        else:
            sched = "one-time"

        # Format next run
        next_run = ""
        if job.state.next_run_at_ms:
            ts = job.state.next_run_at_ms / 1000
            try:
                tz = resolve_timezone(job.schedule.tz) if job.schedule.tz else None
                next_run = _dt.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")
            except Exception:
                next_run = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))

        status = "[green]enabled[/green]" if job.enabled else "[dim]disabled[/dim]"

        table.add_row(job.id, job.name, sched, status, next_run)

    console.print(table)


@cron_app.command("add")
def cron_add(
    name: str = typer.Option(..., "--name", "-n", help="Job name"),
    message: str = typer.Option(..., "--message", "-m", help="Internal reminder for the future agent"),
    stop_condition: str | None = typer.Option(
        None,
        "--stop-condition",
        help="Deprecated compatibility field. Reminder stopping is controlled by --max-runs.",
    ),
    max_runs: int | None = typer.Option(
        None,
        "--max-runs",
        help="Maximum successful reminder deliveries before auto-delete. Omit to default to one-shot.",
    ),
    every: int = typer.Option(None, "--every", "-e", help="Run every N seconds"),
    cron_expr: str = typer.Option(None, "--cron", "-c", help="Cron expression (e.g. '0 9 * * *')"),
    tz: str | None = typer.Option(None, "--tz", help="IANA timezone for cron (e.g. 'America/Vancouver')"),
    at: str = typer.Option(None, "--at", help="Run once at time (ISO format)"),
    deliver: bool = typer.Option(False, "--deliver", "-d", help="Deliver response to channel"),
    to: str = typer.Option(None, "--to", help="Recipient for delivery"),
    channel: str = typer.Option(None, "--channel", help="Channel for delivery (e.g. 'telegram', 'whatsapp')"),
):
    """Add a scheduled job."""
    from g3ku.config.loader import get_data_dir
    from g3ku.cron.service import CronService
    from g3ku.cron.types import CronSchedule

    if tz and not cron_expr:
        console.print("[red]Error: --tz can only be used with --cron[/red]")
        raise typer.Exit(1)

    # Determine schedule type
    if every:
        schedule = CronSchedule(kind="every", every_ms=every * 1000)
    elif cron_expr:
        schedule = CronSchedule(kind="cron", expr=cron_expr, tz=tz)
    elif at:
        import datetime
        dt = datetime.datetime.fromisoformat(at)
        schedule = CronSchedule(kind="at", at_ms=int(dt.timestamp() * 1000))
    else:
        console.print("[red]Error: Must specify --every, --cron, or --at[/red]")
        raise typer.Exit(1)

    store_path = get_data_dir() / "cron" / "jobs.json"
    service = CronService(store_path)

    try:
        job = service.add_job(
            name=name,
            schedule=schedule,
            message=message,
            stop_condition=stop_condition,
            max_runs=max_runs,
            deliver=deliver,
            to=to,
            channel=channel,
        )
    except ValueError as e:
        console.print(f"[red]Error: {e}[/red]")
        raise typer.Exit(1) from e

    console.print(f"[green]OK[/green] Added job '{job.name}' ({job.id})")


@cron_app.command("remove")
def cron_remove(
    job_id: str = typer.Argument(..., help="Job ID to remove"),
):
    """Remove a scheduled job."""
    from g3ku.config.loader import get_data_dir
    from g3ku.cron.service import CronService

    store_path = get_data_dir() / "cron" / "jobs.json"
    service = CronService(store_path)

    if service.remove_job(job_id):
        console.print(f"[green]OK[/green] Removed job {job_id}")
    else:
        console.print(f"[red]Job {job_id} not found[/red]")


@cron_app.command("enable")
def cron_enable(
    job_id: str = typer.Argument(..., help="Job ID"),
    disable: bool = typer.Option(False, "--disable", help="Disable instead of enable"),
):
    """Enable or disable a job."""
    from g3ku.config.loader import get_data_dir
    from g3ku.cron.service import CronService

    store_path = get_data_dir() / "cron" / "jobs.json"
    service = CronService(store_path)

    job = service.enable_job(job_id, enabled=not disable)
    if job:
        status = "disabled" if disable else "enabled"
        console.print(f"[green]OK[/green] Job '{job.name}' {status}")
    else:
        console.print(f"[red]Job {job_id} not found[/red]")


@cron_app.command("run")
def cron_run(
    job_id: str = typer.Argument(..., help="Job ID to run"),
    force: bool = typer.Option(False, "--force", "-f", help="Run even if disabled"),
):
    """Manually run a job."""
    from loguru import logger

    from g3ku.bus.queue import MessageBus
    from g3ku.config.loader import get_data_dir, load_config
    from g3ku.cron.runtime_dispatch import dispatch_cron_job
    from g3ku.cron.service import CronService
    from g3ku.cron.types import CronJob
    from g3ku.runtime import SessionRuntimeBridge, SessionRuntimeManager
    logger.disable("g3ku")
    try:
        config = load_config()
        provider = _make_provider(config)
        bus = MessageBus()
        agent_loop = _make_agent_loop(config, bus, provider)

        store_path = get_data_dir() / "cron" / "jobs.json"
        service = CronService(store_path)

        result_holder = []
        runtime_manager = SessionRuntimeManager(agent_loop)
        runtime_bridge = SessionRuntimeBridge(runtime_manager)
        task_registrar = getattr(agent_loop, "_register_active_task", None)

        async def on_job(job: CronJob) -> str | None:
            response = await dispatch_cron_job(
                job,
                runtime_bridge=runtime_bridge,
                session_manager=getattr(agent_loop, "sessions", None),
                register_task=task_registrar if callable(task_registrar) else None,
            )
            result_holder.append(str(response or ""))
            return response

        service.on_job = on_job

        async def run():
            try:
                return await service.run_job(job_id, force=force)
            finally:
                await agent_loop.close_mcp()

        if asyncio.run(run()):
            console.print("[green]OK[/green] Job executed")
            if result_holder:
                _print_agent_response(result_holder[0], render_markdown=True)
        else:
            console.print(f"[red]Failed to run job {job_id}[/red]")
    finally:
        # 关库日志只是这条命令自己的显示需要；不还原就会把同进程后面所有
        # `logger.warning` 一起吞掉——跑过 `cron run` 的那一片里，凡是数日志行数的用例
        # 都会读到 0 行，红在哪个文件上只取决于分片怎么切。
        logger.enable("g3ku")


# ============================================================================
# Status Commands
# ============================================================================


def _describe_model_route(config, scope: str) -> str:
    """按 route 语义打印一条链：组显示成平级候选，不把链首说成实际执行模型。"""
    entries = list(config.get_role_model_routes(scope) or [])
    if not entries:
        return "(未配置)"
    parts: list[str] = []
    for entry in entries:
        if str(getattr(entry, "type", "model")) == "load_balance":
            group = config.get_load_balance_group(getattr(entry, "group_key", ""))
            members = "|".join(str(key) for key in list(getattr(group, "model_keys", []) or [])) if group else ""
            rounds = int(getattr(group, "max_retry_rounds", 1) or 1) if group else 1
            disabled = "" if (group is not None and group.enabled) else " disabled"
            parts.append(f"lb:{getattr(entry, 'group_key', '')}({members})[rounds={rounds}{disabled}]")
            continue
        parts.append(f"model:{getattr(entry, 'model_key', '')}")
    return " → ".join(parts)


def _print_release_status() -> None:
    """Report the local version against the newest release tag. Silent when the
    remote cannot be read, so an offline device gets no false 'up to date'.

    读的是**本项目根**而不是当前工作目录：`negi status` 可以在任何目录下敲，按 cwd 判
    "是不是 git 检出"会让它读到别的仓库的标签。档位与网页红点读同一个解析结果，
    两边不会各说各话。
    """
    from g3ku.update_check import parse_version, resolve_latest_release

    git_path = ""
    try:
        from g3ku.config.loader import load_config

        section = getattr(load_config(), "update_check", None)
        git_path = str(getattr(section, "git_path", "") or "") if section is not None else ""
    except Exception:
        git_path = ""
    result = resolve_latest_release(git_path=git_path)
    latest_tag = str(result.get("tag") or "")
    if not latest_tag:
        return
    latest = parse_version(latest_tag)
    current = parse_version(__version__)
    if latest and current and latest > current:
        console.print(f"Release: v{__version__} [yellow]有新版 {latest_tag}[/yellow]（升级：重跑安装脚本加 -Upgrade）")
    else:
        console.print(f"Release: v{__version__} [green]已是最新标签 {latest_tag}[/green]")


@app.command()
def status():
    """Show Negi status."""
    from g3ku.config.loader import get_config_path, load_config

    config_path = get_config_path()
    config = load_config()
    workspace = config.workspace_path

    def _status_mark(ok: bool) -> str:
        return "[green]OK[/green]" if ok else "[red]X[/red]"

    console.print(f"{_logo()} Negi Status\n")

    console.print(f"Config: {config_path} {_status_mark(config_path.exists())}")
    console.print(f"Workspace: {workspace} {_status_mark(workspace.exists())}")
    _print_release_status()

    if config_path.exists():
        from g3ku.providers.registry import PROVIDERS

        console.print(f"主Agent Model: {config.resolve_role_model_key('ceo')}")
        console.print(f"Execution Route: {_describe_model_route(config, 'execution')}")
        console.print(f"Inspection Route: {_describe_model_route(config, 'inspection')}")

        mem_cfg = _load_memory_runtime_settings(config)
        if mem_cfg is None:
            console.print("Memory Runtime: [yellow]missing tools/memory_runtime/resource.yaml[/yellow]")
        else:
            memory_file = resolve_path_in_workspace(mem_cfg.document.memory_file, config.workspace_path)
            notes_dir = resolve_path_in_workspace(mem_cfg.document.notes_dir, config.workspace_path)
            queue_file = resolve_path_in_workspace(mem_cfg.queue.queue_file, config.workspace_path)
            ops_file = resolve_path_in_workspace(mem_cfg.queue.ops_file, config.workspace_path)
            console.print(f"Memory Runtime: {'enabled' if mem_cfg.enabled else 'disabled'}")
            console.print(f"Memory Notebook: {memory_file} {_status_mark(memory_file.exists())}")
            console.print(f"Memory Notes Dir: {notes_dir} {_status_mark(notes_dir.exists())}")
            console.print(f"Memory Queue: {queue_file} {_status_mark(queue_file.exists())}")
            console.print(f"Memory Ops Log: {ops_file} {_status_mark(ops_file.exists())}")

        # Check API keys from registry
        for spec in PROVIDERS:
            p = getattr(config.providers, spec.name, None)
            if p is None:
                continue
            has_key = bool(p.api_key)
            console.print(f"{spec.label}: {'[green]OK[/green]' if has_key else '[dim]not set[/dim]'}")

        # 沙箱体检：安装态、必需维度，以及"第三方会话被放到全权限"的残留风险清单。
        try:
            from g3ku.sandbox.probe import REQUIRED_DIMENSIONS
            from g3ku.sandbox.state import get_session_mode
            from g3ku.sandbox.state import install_state as sandbox_install_state

            reading = sandbox_install_state()
            enforcement = dict(reading.get("enforcement") or {})
            console.print(
                f"Sandbox: {reading.get('state') or 'not_installed'} "
                f"backend={reading.get('backend') or '-'}"
            )
            missing = [dim for dim in REQUIRED_DIMENSIONS if enforcement.get(dim) != "full"]
            if missing:
                console.print(f"Sandbox missing required dimensions: {', '.join(missing)}")
            from g3ku.runtime.external_sessions import get_external_session_registry

            risky = [
                entry.session_key
                for entry in get_external_session_registry().list_entries()
                if str(entry.trust or "") not in {"", "owner"}
                and get_session_mode(entry.session_key) == "unrestricted"
            ]
            if risky:
                console.print(
                    f"[yellow]Third-party sessions running with full host access: {len(risky)}[/yellow]"
                )
                for key in risky[:5]:
                    console.print(f"  {key}")
        except Exception as exc:  # noqa: BLE001 - 体检失败不阻塞 doctor
            console.print(f"Sandbox: [dim]check skipped ({exc})[/dim]")


# Each sub-CLI import sits beside the block that builds and registers its app,
# so they stay below the module header on purpose.
from g3ku.shells.memory_cli import build_memory_app  # noqa: E402

memory_app = build_memory_app(console)
app.add_typer(memory_app, name="memory")

from g3ku.shells.sandbox_cli import build_sandbox_app  # noqa: E402

sandbox_app = build_sandbox_app(console)
app.add_typer(sandbox_app, name="sandbox")

from g3ku.shells.security_cli import build_security_app  # noqa: E402

security_app = build_security_app(console)
app.add_typer(security_app, name="security")

# ============================================================================
# OAuth Login
# ============================================================================

from g3ku.shells.provider_cli import build_provider_app  # noqa: E402

provider_app = build_provider_app(console, _logo())
app.add_typer(provider_app, name="provider")

from g3ku.shells.resource_cli import build_resource_app  # noqa: E402

resource_app = build_resource_app(console)
app.add_typer(resource_app, name="resource")

# ============================================================================
# MCP gateway (stdio proxy to the External Agent API)
# ============================================================================

from g3ku.shells.mcp_cli import build_mcp_app  # noqa: E402

mcp_app = build_mcp_app(console)
app.add_typer(mcp_app, name="mcp")

# ============================================================================
# External Agent API diagnostics (read-only)
# ============================================================================

external_app = typer.Typer(help="External Agent API read-only diagnostics")
app.add_typer(external_app, name="external")


def _mask_token_for_cli(token: str) -> str:
    raw = str(token or "")
    if not raw:
        return ""
    if len(raw) < 12:
        return "•" * len(raw)
    return f"{raw[:4]}…{raw[-4:]}"


@external_app.command("status")
def external_status():
    """Show External Agent API switch and per-bridge token overview (masked)."""
    from g3ku.config.loader import load_config

    cfg = load_config()
    external_api = getattr(cfg, "external_api", None)
    enabled = bool(getattr(external_api, "enabled", False))
    tokens = dict(getattr(external_api, "tokens", None) or {})

    state = "[green]enabled[/green]" if enabled else "[red]disabled[/red]"
    console.print(f"External Agent API (/api/v1): {state}")
    if not tokens:
        console.print("No bridge tokens issued. Issue one from the web 外部接入 panel.")
        return

    table = Table(title="Bridge Tokens")
    table.add_column("bridge_id", style="cyan")
    table.add_column("label")
    table.add_column("status")
    table.add_column("token (masked)")
    for bridge_id in sorted(tokens):
        entry = tokens[bridge_id]
        masked = _mask_token_for_cli(str(getattr(entry, "token", "") or ""))
        table.add_row(
            str(bridge_id),
            str(getattr(entry, "label", "") or ""),
            "[green]enabled[/green]" if bool(getattr(entry, "enabled", True)) else "[dim]disabled[/dim]",
            masked or "（locked：仅覆盖层可见）",
        )
    console.print(table)
    console.print("[dim]token 明文在加密覆盖层；锁定时进程内只有占位值。签发/吊销请到 web 外部接入面板。[/dim]")


@external_app.command("sessions")
def external_sessions(
    bridge_id: str | None = typer.Option(None, "--bridge", "-b", help="Only show sessions of this bridge_id"),
):
    """List external bridge sessions from the registry (external_key ↔ session_key)."""
    from g3ku.runtime.external_sessions import ExternalSessionRegistry

    registry = ExternalSessionRegistry()
    entries = registry.list_entries()
    if bridge_id:
        entries = registry.list_bridge_sessions(bridge_id)
    if not entries:
        console.print("No external bridge sessions registered.")
        return

    table = Table(title="External Bridge Sessions")
    table.add_column("bridge_id", style="cyan")
    table.add_column("external_key")
    table.add_column("session_key")
    table.add_column("title")
    table.add_column("created_at")
    for entry in sorted(entries, key=lambda item: (item.bridge_id, item.created_at)):
        table.add_row(
            entry.bridge_id,
            entry.external_key,
            entry.session_key,
            entry.title or "",
            entry.created_at or "",
        )
    console.print(table)


# ============================================================================
# Local speech-to-text (whisper.cpp) status and provisioning
# ============================================================================

stt_app = typer.Typer(help="本地语音识别（官方 whisper.cpp 二进制）")
app.add_typer(stt_app, name="stt")


@stt_app.command("status")
def stt_status():
    """Show the speech-to-text switch, resolved paths and readiness."""
    from g3ku.stt import engine as stt_engine

    snapshot = stt_engine.status()
    for label, key in (
        ("开关 stt.enabled", "enabled"),
        ("就绪 ready", "ready"),
        ("模型", "model"),
        ("语言", "language"),
        ("线程", "threads"),
        ("时长上限秒", "max_audio_seconds"),
        ("单次超时秒", "timeout_seconds"),
        ("二进制", "binary_path"),
        ("模型文件", "model_path"),
    ):
        console.print(f"{label:20s} {snapshot.get(key)}")
    console.print(f"{'二进制就位':20s} {snapshot.get('binary_present')}")
    console.print(
        f"{'模型就位':20s} {snapshot.get('model_present')} "
        f"({int(snapshot.get('model_bytes') or 0) // 1048576} MiB)"
    )
    console.print(f"{'繁简转换':20s} {snapshot.get('simplify_chinese')} (zhconv={snapshot.get('converter_available')})")
    if not snapshot.get("ready"):
        console.print("[yellow]未就绪：执行 negi stt prepare 下载二进制与模型。[/yellow]")
        raise typer.Exit(code=1)


@stt_app.command("prepare")
def stt_prepare(
    model: str = typer.Option("", "--model", "-m", help="tiny|base|small，默认取配置 stt.model"),
    enable: bool = typer.Option(False, "--enable", help="下载完成后把 stt.enabled 置为 true"),
):
    """Download the pinned whisper.cpp build and the ggml model.

    Nothing here runs on a request path, and nothing is saved unless --enable is
    passed: downloading is not the same decision as turning the feature on.
    """
    from g3ku.config.loader import load_config, save_config
    from g3ku.stt import engine as stt_engine
    from g3ku.stt.engine import SttProvisionError

    cfg = load_config()
    if str(model or "").strip():
        cfg.stt.model = model.strip().lower()

    try:
        with console.status("准备 whisper.cpp 二进制（本机到 GitHub 产物可能只有 ~20KB/s）..."):
            binary = stt_engine.prepare_binary(cfg)
        console.print(f"二进制：{binary['path']}")
        with console.status("下载 ggml 模型..."):
            downloaded = stt_engine.prepare_model(cfg)
        console.print(f"模型：{downloaded['path']} ({downloaded['bytes'] // 1048576} MiB)")
    except SttProvisionError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    except Exception as exc:  # noqa: BLE001 - CLI surfaces download failures as text
        console.print(f"[red]下载失败：{exc}[/red]")
        raise typer.Exit(code=1) from exc

    if enable:
        cfg.stt.enabled = True
        save_config(cfg)
        console.print("已启用 stt.enabled=true")
    snapshot = stt_engine.status(cfg)
    console.print(f"就绪：{snapshot['ready']}")


autostart_app = typer.Typer(help="开机自启（登录后拉起 Negi 的系统登记）")
app.add_typer(autostart_app, name="autostart")


@autostart_app.command("status")
def autostart_status():
    """Print which登记面 this machine offers and whether Negi is registered in it."""
    from g3ku.deployment.autostart import describe

    state = describe()
    console.print(f"登记面：{state['backend']}")
    console.print(f"可用：{state['supported']}")
    console.print(f"已开启：{state['installed']}")
    console.print(f"命令：{' '.join(state['command'])}")
    if state.get("reason"):
        console.print(f"说明：{state['reason']}")


@autostart_app.command("on")
def autostart_on():
    """Register Negi to start at this user's logon."""
    from g3ku.deployment.autostart import apply_enabled

    _print_autostart_result(apply_enabled(True))


@autostart_app.command("off")
def autostart_off():
    """Remove the logon registration, leaving the running server untouched."""
    from g3ku.deployment.autostart import apply_enabled

    _print_autostart_result(apply_enabled(False))


def _print_autostart_result(state: dict[str, object]) -> None:
    if not state.get("supported"):
        console.print(f"[red]这台机器无法登记自启：{state.get('reason')}[/red]")
        raise typer.Exit(code=1)
    if not state.get("ok") and state.get("reason"):
        console.print(f"[red]{state['reason']}[/red]")
        console.print(f"当前已开启：{state['installed']}")
        raise typer.Exit(code=1)
    console.print(f"已开启自启（{state['backend']}）" if state.get("installed") else f"已关闭自启（{state['backend']}）")


if __name__ == "__main__":
    app()











