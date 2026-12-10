"""「重启并更新」的脱离执行体。

由 web 进程以脱离子进程方式启动后独立运行：请求优雅退出 → 等端口与启动锁释放
→ 用仓库里的安装脚本升级代码 → 重新拉起 Web。任何一步失败都必须把旧版本重新
拉起，绝不把设备留在"没有服务"的状态。

顺序不能反过来：运行中的解释器会在源码被替换的窗口里 import 到半截文件（项目里
出过控制工具连续 `NameError`、节点死锁的事故），所以升级只在服务
确认已经退出之后才开始。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from g3ku.utils.subprocess_text import enrich_subprocess_env_for_text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOG_FILE = PROJECT_ROOT / ".g3ku" / "logs" / "update-apply.log"
# 重拉起的 web 进程的输出落点：与 negi_bootstrap 给 web 自身日志选的文件一致，
# 运维找服务日志只去这里，升级锚点只去 LOG_FILE，两边不互相淹没。
WEB_LOG_FILE = PROJECT_ROOT / ".g3ku" / "logs" / "console.log"
EXIT_WAIT_SECONDS = 90.0
EXIT_POLL_SECONDS = 1.0
# 升级子进程的看门狗：每 30 秒没结束就在日志里落一行"仍在跑"，累计超过
# UPGRADE_TIMEOUT_SECONDS 则杀掉，避免慢网络下无限等。
UPGRADE_HEARTBEAT_SECONDS = 30.0
UPGRADE_TIMEOUT_SECONDS = 1200.0
# 让发起 apply 的那次 HTTP 响应先回到浏览器，再动手关停服务。
STARTUP_GRACE_SECONDS = 3.0
# apply 单飞闸门：`started` 记录在这么多秒内视为上一次还在跑，拒掉第二个执行体。
# 上限取"最慢一次升级"的量级（下载 + uv sync 实测到 2 分钟级），留足余量。
APPLY_IN_FLIGHT_SECONDS = 600.0
# 重拉后的探活验证预算：bootstrap 要等端口静默、可能还要 uv sync，之后才轮到服务监听。
RELAUNCH_VERIFY_SECONDS = 90.0

# 执行体自己的起点，用于把"已等多少秒"写进阶段记录；0 = 还没进 run()。
_RUN_STARTED_MONOTONIC = 0.0


def _log(message: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


def _record(
    outcome: str,
    ref: str,
    detail: str = "",
    stage: str = "",
    extra: dict[str, Any] | None = None,
) -> None:
    """把这一跳的结局写给 web 侧读，界面才有"没升级成"可说。

    `apply` 端点在踢起执行体那一刻只能回 `restarting: true`；之后执行体无论停在
    哪一步，前端都看不见（实盘两次都是"正在重启"挂在那里，真相在日志里 2 秒就
    结束了）。终态码：started / ok / upgrade_failed / preflight_failed / exit_refused /
    port_busy / port_unknown / not_this_service / interpreter_unhealthy / relaunch_failed。`preflight_failed`
    是停机前预检（冲突 / uv 可得性）不过，`interpreter_unhealthy` 是 sys.executable
    生不出子解释器，两者服务都从未退出。

    中间阶段一律带 `outcome="started"` 再配一个 `stage`：单飞闸门判的就是
    `outcome == "started"`，把阶段写成新终态会让用户在升级途中再踢一次执行体。

    `extra` 只往同一份 payload 里并字段（换码没能保住的本地改动），不新增终态码，
    所以单飞闸门的判据不受影响。
    """
    from datetime import datetime

    from g3ku.update_check import write_apply_result

    payload = {
        "at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ref": ref,
        "outcome": outcome,
        "detail": detail,
    }
    if extra:
        payload.update(extra)
    if stage:
        payload["stage"] = stage
        payload["stage_at"] = payload["at"]
        if _RUN_STARTED_MONOTONIC:
            payload["elapsed_seconds"] = round(time.monotonic() - _RUN_STARTED_MONOTONIC, 1)
    write_apply_result(payload)


def _stage(ref: str, stage: str, detail: str = "") -> None:
    _record("started", ref, detail, stage=stage)


def _conflict_extra(since_utc: str) -> dict[str, Any] | None:
    """把安装脚本这一轮落下的"本地改动没能保住"批次并进台账，没有就返回 None。

    清单由安装脚本写（它才知道撞了哪些行），这里只读、只顺带把超出保留批数的旧批次清掉。
    读不到不能当成错误：没有这一份对象，界面照常报升级成功，只是不列文件。
    """
    from pathlib import Path

    from g3ku.update_local_edits import prune, read_latest

    try:
        record = read_latest(since=since_utc)
    except OSError:
        return None
    if record is None:
        return None
    prune()
    paths = [str(item) for item in record.get("paths") or []]
    _log(f"local edits not kept by this upgrade: lane={record.get('lane')} count={len(paths)}")
    return {
        "conflict_count": len(paths),
        "conflict_paths": paths,
        "conflict_lane": str(record.get("lane") or ""),
        "conflict_stash": str(record.get("stash_label") or ""),
        "conflict_dir": str(Path(str(record.get("batch_dir") or ""))),
        "conflict_at": str(record.get("at") or ""),
    }


def _read_config_port() -> int | None:
    """Read the bind port straight from the project config.

    Deliberately not using ``load_config``: the runner may run while the project
    is locked, and the port is the only field it needs. No fallback value — a
    wrong guess here would shut down a *different* G3KU instance on the same
    machine, so an unknown port aborts the run instead.
    """
    try:
        payload = json.loads((PROJECT_ROOT / ".g3ku" / "config.json").read_text(encoding="utf-8"))
        port = int((payload.get("web") or {}).get("port") or 0)
    except Exception:
        return None
    return port if 0 < port < 65536 else None


def _resolve_port(explicit: int | None) -> int | None:
    if explicit is not None:
        return explicit if 0 < explicit < 65536 else None
    return _read_config_port()


def _probe_self(port: int) -> bool:
    """确认这个端口上确实是本服务的 bootstrap 面，再谈关停。

    端口取错的两种后果都很糟：关掉同机另一个实例，或在别人的端口上空等到超时后
    放弃（用户那边就是"点了没反应"）。所以探不到就中止，不做任何猜测。
    """
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/bootstrap/status", timeout=5.0) as response:
            payload = json.loads(response.read().decode() or "{}")
    except Exception:
        return False
    return isinstance(payload, dict) and payload.get("ok") is True and isinstance(payload.get("item"), dict)


def _interpreter_healthy() -> bool:
    # runner 与重拉起的 web 都骑 sys.executable；先证明它生得出孩子，
    # 再请求活服务退出（实盘：基解释器损坏时 runner 派生即死，服务被白白停掉）。
    try:
        completed = subprocess.run(
            [sys.executable, "-c", "import encodings, sys; print(sys.prefix)"],
            capture_output=True,
            timeout=30,
            **_no_window_flags(),
        )
        return completed.returncode == 0
    except Exception:
        return False


def _port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _request_exit(port: int, pause_running_work: bool) -> str:
    """Ask the live server to shut down. Returns a status label for the log."""
    body = json.dumps({"pause_running_work": bool(pause_running_work)}).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/bootstrap/exit",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60.0) as response:
            return f"exit_accepted_{getattr(response, 'status', 200)}"
    except urllib.error.HTTPError as exc:
        # 409 = 有在跑的活且没被确认暂停；这里绝不继续升级。
        return f"exit_refused_{exc.code}"
    except (urllib.error.URLError, OSError):
        return "exit_unreachable"


def _wait_for_release(port: int) -> bool:
    deadline = time.monotonic() + EXIT_WAIT_SECONDS
    while time.monotonic() < deadline:
        if not _port_busy(port):
            # 端口空了再稳一拍，让锁句柄与 worker 收割真正落定。
            time.sleep(2.0)
            return True
        time.sleep(EXIT_POLL_SECONDS)
    return False


# uv 预检的钉住版本与下载源，与 install.ps1 的 $UvVersion / $UvZipMirrors 同源；
# 改一处要同步另一处。预检只在本机无 uv 时探下载源可达性（B 车道会自愈 uv）。
_UV_VERSION = "0.13.8"
_UV_ZIP_BASES = (
    "https://releases.astral.sh/github/uv/releases/download",
    "https://github.com/astral-sh/uv/releases/download",
)
_PREFLIGHT_FETCH_TIMEOUT = 120.0


def _run_git(git: str, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        [git, "-C", str(PROJECT_ROOT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **_no_window_flags(),
    )


def _merge_tree_conflict_paths(git: str, stash_sha: str) -> list[str] | None:
    """精确预判本地改动与目标 ref 是否撞行。[] = 干净；路径列表 = 撞行；None = 预判工具出错。

    `git stash create` 只造一个 commit 对象、不动工作树也不进 stash 列表；merge-tree 拿它
    与 FETCH_HEAD 做虚拟合并，退出码 1 即冲突。冲突文件信息行形如
    `<mode> <object> <stage>\\t<path>`，每个文件按 stage 1/2/3 出现三次，按路径去重。
    """
    try:
        mt = _run_git(git, "merge-tree", "--write-tree", "FETCH_HEAD", stash_sha)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if mt.returncode == 0:
        return []
    if mt.returncode != 1:
        return None
    paths: list[str] = []
    for line in (mt.stdout or "").splitlines():
        if "\t" not in line:
            continue
        head, _, path = line.partition("\t")
        parts = head.split()
        if len(parts) == 3 and parts[2] in ("1", "2", "3") and path and path not in paths:
            paths.append(path)
    return paths


def _intersect_conflict_paths(git: str) -> list[str]:
    """merge-tree 不可用时的保守回退：本地改过的文件 ∩ 新版改过的文件（可能误报，宁拦勿覆盖）。"""
    try:
        local = _run_git(git, "diff", "--name-only", "HEAD")
        incoming = _run_git(git, "diff", "--name-only", "HEAD", "FETCH_HEAD")
    except (subprocess.TimeoutExpired, OSError):
        return []
    local_set = {p.strip() for p in (local.stdout or "").splitlines() if p.strip()}
    incoming_set = {p.strip() for p in (incoming.stdout or "").splitlines() if p.strip()}
    return sorted(local_set & incoming_set)


def _preflight_conflicts(git: str, ref: str) -> tuple[bool, str, list[str]]:
    """停机前证本地改动不会与新版撞行。服务还活着，失败就不停机。"""
    try:
        fetch = _run_git(git, "fetch", "origin", ref, timeout=_PREFLIGHT_FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"停机前取 {ref} 超时（{_PREFLIGHT_FETCH_TIMEOUT:g}s），网络恢复后再点（服务未停）", []
    except OSError as exc:
        return False, f"停机前 git fetch 失败：{exc}（服务未停）", []
    if fetch.returncode != 0:
        return False, f"停机前取 {ref} 失败：{(fetch.stderr or '').strip()[:200]}（服务未停）", []
    # tracked 改动判据与 Update-GitCheckout 同源：含 --cached、忽略行尾差。
    try:
        dirty = _run_git(git, "diff", "--quiet", "--ignore-cr-at-eol", "HEAD")
        dirty_cached = _run_git(git, "diff", "--quiet", "--ignore-cr-at-eol", "--cached")
    except (subprocess.TimeoutExpired, OSError):
        return True, "", []
    if dirty.returncode == 0 and dirty_cached.returncode == 0:
        return True, "", []
    stash_sha = (_run_git(git, "stash", "create").stdout or "").strip()
    if not stash_sha:
        return True, "", []
    paths = _merge_tree_conflict_paths(git, stash_sha)
    if paths is None:
        paths = _intersect_conflict_paths(git)
    if paths:
        return False, f"本地改动与 {ref} 撞行，先处理这些文件再更新（服务未停）", paths
    return True, "", []


def _local_uv_present() -> bool:
    if shutil.which("uv"):
        return True
    home = Path(os.environ.get("USERPROFILE") or str(Path.home()))
    return any((home / rel).exists() for rel in (".local/bin/uv.exe", ".cargo/bin/uv.exe"))


def _preflight_uv() -> tuple[bool, str]:
    if os.name != "nt" or _local_uv_present():
        return True, ""
    arch = "aarch64" if os.environ.get("PROCESSOR_ARCHITECTURE") == "ARM64" else "x86_64"
    asset = f"uv-{arch}-pc-windows-msvc.zip"
    for base in _UV_ZIP_BASES:
        url = f"{base}/{_UV_VERSION}/{asset}"
        try:
            request = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(request, timeout=10.0) as response:
                if response.status < 400:
                    return True, ""
        except Exception:
            continue
    return False, (
        "本机没有 uv 且取不到官方下载源（离线？）；先放 uv.exe 到 %USERPROFILE%\\.local\\bin "
        "或恢复网络再点（服务未停）"
    )


def _preflight(ref: str) -> tuple[bool, str, list[str]]:
    """所有可预检的失败都移到停机之前：冲突、uv 可得性。任何一项不过就不动服务。"""
    if (PROJECT_ROOT / ".git").exists():
        git = shutil.which("git")
        if git:
            ok, detail, paths = _preflight_conflicts(git, ref)
            if not ok:
                return ok, detail, paths
    ok, detail = _preflight_uv()
    if not ok:
        return False, detail, []
    return True, "", []


def _bootstrap_installer(ref: str) -> Path | None:
    """自举：用目标 ref 的安装脚本，而不是树上这份旧的。

    安装器逻辑随当次升级一起更新——未来的安装器修复不必等设备先升上来才生效，破了
    "旧安装器坏了→升不上去→拿不到新安装器"的鸡生蛋。脚本不依赖 $PSScriptRoot（一切按
    -Dir 参数定位），所以从 .g3ku 下的临时副本跑与从树根跑等价。取不到（非 git 检出、
    没有 git、FETCH_HEAD 缺文件）就回退本地脚本，绝不因此拦下升级。
    """
    if not (PROJECT_ROOT / ".git").exists():
        return None
    git = shutil.which("git")
    if not git:
        return None
    script_name = "install.ps1" if os.name == "nt" else "install.sh"
    try:
        show = subprocess.run(
            [git, "-C", str(PROJECT_ROOT), "show", f"FETCH_HEAD:{script_name}"],
            capture_output=True,
            timeout=30.0,
            **_no_window_flags(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if show.returncode != 0 or not show.stdout:
        return None
    target = PROJECT_ROOT / ".g3ku" / f"upgrade-installer-{ref}{Path(script_name).suffix}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(show.stdout)
    except OSError:
        return None
    _log(f"bootstrapped installer from {ref}: {target}")
    return target


def _upgrade_command(ref: str, installer: Path | None = None) -> list[str] | None:
    """Upgrade *this* project root.

    `-Dir` must be passed explicitly: the installer's own default is
    `%USERPROFILE%/Negi`, so omitting it would download and upgrade a
    different directory while this one restarts unchanged.
    """
    if os.name == "nt":
        script = installer or (PROJECT_ROOT / "install.ps1")
        if not script.exists():
            return None
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Dir",
            str(PROJECT_ROOT),
            "-Upgrade",
            "-NoStart",
            "-Ref",
            ref,
        ]
    script = installer or (PROJECT_ROOT / "install.sh")
    if not script.exists():
        return None
    return ["bash", str(script), "--dir", str(PROJECT_ROOT), "--upgrade", "--no-start", "--ref", ref]


def _no_window_flags() -> dict[str, int]:
    """Windows 下别给子进程分配控制台。

    安装脚本是控制台程序：从无人值守的执行体启动它会弹一个什么都不写的黑窗，
    用户只能盯着它，误以为程序死了。
    """
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _run_upgrade(ref: str) -> bool:
    command = _upgrade_command(ref, _bootstrap_installer(ref))
    if command is None:
        _log("upgrade skipped: no installer script in project root")
        return False
    _log(f"upgrade start: {' '.join(command)}")
    # 输出直接续写进同一个日志文件：捕获到子进程结束才落盘的话，慢网络下的整段
    # 进度在日志与屏幕上都不存在，用户报上来的就只有"窗口空着不动"。
    try:
        sink = LOG_FILE.open("a", encoding="utf-8", errors="replace")
    except OSError:
        sink = subprocess.DEVNULL
    started = time.monotonic()
    env = os.environ.copy()
    env["NEGI_UPDATE_RUNNER_PID"] = str(os.getpid())
    try:
        proc = subprocess.Popen(
            command,
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=sink,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            **_no_window_flags(),
        )
        while True:
            try:
                returncode = proc.wait(timeout=UPGRADE_HEARTBEAT_SECONDS)
                break
            except subprocess.TimeoutExpired:
                elapsed = int(time.monotonic() - started)
                if elapsed >= UPGRADE_TIMEOUT_SECONDS:
                    proc.kill()
                    proc.wait(timeout=30)
                    _log(f"upgrade timed out after {elapsed}s; killed")
                    return False
                _log(f"upgrade still running at {elapsed}s (无新输出多半卡在下载/网络)")
                # 心跳同时刷新阶段记录：这一段正是服务停着的时段，页面只能靠它说话。
                _stage(ref, "upgrading", f"已 {elapsed}s")
    except OSError as exc:
        _log(f"upgrade errored: {exc}")
        return False
    finally:
        if sink is not subprocess.DEVNULL:
            try:
                sink.close()
            except OSError:
                pass
    _log(f"upgrade exit={returncode}")
    return returncode == 0


def _spawn_detached(*args: str, sink_path: Path | None = None) -> None:
    """Start a child that outlives this process (and the server it came from).

    The log handle is closed right after spawn; the child keeps its own dup of
    the OS handle, and an unwritable log dir must not block the relaunch.

    ``sink_path`` defaults to this runner's own log because the runner prints
    nothing but progress. The relaunched web server must NOT use it: its access
    log buries the runner's anchor lines (real case: the whole apply timeline
    had to be filtered out of tens of thousands of INFO lines to be readable).
    """
    target = sink_path or LOG_FILE
    kwargs: dict[str, object] = {
        "cwd": str(PROJECT_ROOT),
        "stdin": subprocess.DEVNULL,
        # 子进程继承 sink 的 fd 写字节，父进程 open(..., encoding="utf-8") 不解码它；
        # 不钉住 stdio 编码，中文会按 locale(cp936) 混进 UTF-8 日志。
        "env": enrich_subprocess_env_for_text(os.environ),
    }
    if os.name == "nt":
        # CREATE_NO_WINDOW rather than DETACHED_PROCESS: the venv python.exe is a
        # redirector that spawns the real interpreter as its child, and a child with
        # no console at all gets a fresh visible one - which is the relaunched server
        # itself, so the "leftover" window closing it would stop the service.
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        sink = target.open("a", encoding="utf-8", errors="replace")
    except OSError:
        sink = subprocess.DEVNULL
    kwargs["stdout"] = sink
    kwargs["stderr"] = subprocess.STDOUT
    try:
        subprocess.Popen([sys.executable, *args], **kwargs)
    finally:
        if sink is not subprocess.DEVNULL:
            try:
                sink.close()
            except OSError:
                pass


def _transaction_status() -> str | None:
    path = PROJECT_ROOT / ".g3ku" / "update-transaction.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    status = record.get("status")
    return str(status) if status else None


def _pending_transaction() -> bool:
    return _transaction_status() in ("prepared", "rebuilding", "rollback_pending")


def _schedule_rollback(ref: str, port: int) -> bool:
    if os.name != "nt" or (PROJECT_ROOT / ".git").exists():
        return False
    try:
        record = json.loads(
            (PROJECT_ROOT / ".g3ku" / "update-transaction.json").read_text(encoding="utf-8-sig")
        )
    except (OSError, ValueError):
        record = {}
    if isinstance(record, dict) and record.get("rollback_helper_started"):
        _log("rollback helper was already started by the installer")
        return True
    script = PROJECT_ROOT / "packaging" / "complete-update-rollback.ps1"
    if not script.is_file():
        _log("rollback helper missing: " + str(script))
        return False
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script),
        "-Root",
        str(PROJECT_ROOT),
        "-WaitPid",
        str(os.getpid()),
        "-Port",
        str(int(port)),
        "-Ref",
        ref,
    ]
    _log("scheduling detached rollback: " + " ".join(command))
    kwargs: dict[str, object] = {
        "cwd": str(PROJECT_ROOT),
        "stdin": subprocess.DEVNULL,
        "creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    }
    try:
        sink = LOG_FILE.open("a", encoding="utf-8", errors="replace")
    except OSError:
        sink = subprocess.DEVNULL
    kwargs["stdout"] = sink
    kwargs["stderr"] = subprocess.STDOUT
    try:
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        _log(f"rollback scheduling failed: {exc}")
        return False
    finally:
        if sink is not subprocess.DEVNULL:
            sink.close()
    return True


def _relaunch_web(port: int) -> bool:
    """Bring the service back under supervision and report whether it answers."""
    args = [str(PROJECT_ROOT / "negi_bootstrap.py"), "web", "--supervise", "--port", str(int(port))]
    _log(f"relaunch web via bootstrap: {' '.join(args)}")
    try:
        _spawn_detached(*args, sink_path=WEB_LOG_FILE)
    except OSError as exc:
        _log(f"relaunch spawn failed on port {port}: {exc}")
        return False
    deadline = time.monotonic() + RELAUNCH_VERIFY_SECONDS
    while time.monotonic() < deadline:
        if _probe_self(port):
            _log("relaunch verified: bootstrap endpoint answering")
            return True
        time.sleep(2.0)
    _log(
        f"relaunch unverified: no bootstrap answer on port {port} within "
        f"{RELAUNCH_VERIFY_SECONDS:g}s; check {WEB_LOG_FILE}"
    )
    return False


def apply_in_flight(window_seconds: float = APPLY_IN_FLIGHT_SECONDS) -> dict[str, Any] | None:
    """上一次 apply 还挂着吗：结果文件是 ``started`` 且落在闸门内。

    闸门不是锦上添花：实盘 13:36 两次点击起了两个执行体，第二个 10 秒后升级完
    重拉起服务，第一个跑了自己的 ``uv sync`` 到 13:39 又重拉起一次并顶掉前者，
    中间服务空窗约 2 分钟；两个进程还各自持有 ``update-apply.log`` 的缓冲写句柄，
    行会互相覆盖（那次 13:36:07 的执行体连自己的 ``apply start`` 都没留下）。
    """
    from datetime import datetime, timedelta

    from g3ku.update_check import read_apply_result

    record = read_apply_result()
    if not isinstance(record, dict) or str(record.get("outcome") or "") != "started":
        return None
    try:
        last = datetime.fromisoformat(str(record.get("at") or "").strip())
    except ValueError:
        return None
    if last.tzinfo is None:
        last = last.astimezone()
    if datetime.now().astimezone() - last <= timedelta(seconds=window_seconds):
        return record
    return None


def spawn_runner(ref: str, *, port: int | None = None, pause_running_work: bool = True) -> None:
    """Launch this module as a detached process (called from the web process).

    The caller's live port is handed over explicitly: the runner must never
    guess it, because a wrong guess stops an unrelated instance.
    """
    args = ["-m", __name__, "--ref", ref]
    if port:
        args += ["--port", str(int(port))]
    if not pause_running_work:
        args.append("--no-pause")
    _spawn_detached(*args)
    _record("started", ref, f"port={port} pause_running_work={pause_running_work}", stage="requested")


def run(ref: str, *, port: int | None = None, pause_running_work: bool = True) -> int:
    global _RUN_STARTED_MONOTONIC
    from datetime import datetime, timezone

    _RUN_STARTED_MONOTONIC = time.monotonic()
    # 安装脚本给冲突批次起的目录名与 `at` 都是 UTC 串，比较走同一格式。
    run_started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _log(f"apply start ref={ref} pause_running_work={pause_running_work}")
    resolved = _resolve_port(port)
    if resolved is None:
        _log("apply aborted: web port unknown (no --port and no readable .g3ku/config.json)")
        _record("port_unknown", ref, "no --port and no readable config port")
        return 4
    if not _probe_self(resolved):
        _log(f"apply aborted: no Negi bootstrap endpoint answering on port {resolved}")
        _record("not_this_service", ref, f"port {resolved}")
        return 5
    # 解释器预检放在预检与停机之前：它坏了连 preflight 的子进程都跑不动，
    # 更不该让活服务退出（服务从未停止是本档位的合同）。
    if not _interpreter_healthy():
        _log("apply aborted: sys.executable cannot start a child interpreter; leaving the running service alone")
        _record("interpreter_unhealthy", ref, f"port={resolved}", stage="interpreter_unhealthy")
        return 6
    time.sleep(STARTUP_GRACE_SECONDS)
    _stage(ref, "preflight", "停机前检查本地改动冲突与 uv")
    ok, detail, paths = _preflight(ref)
    if not ok:
        _log(f"preflight failed; leaving the running service alone: {detail}")
        extra = {"conflict_paths": paths, "conflict_count": len(paths)} if paths else None
        _record("preflight_failed", ref, detail, stage="preflight_failed", extra=extra)
        return 7
    _stage(ref, "requesting_exit", f"port={resolved}")
    label = _request_exit(resolved, pause_running_work)
    _log(f"exit request: {label}")
    if label.startswith("exit_refused"):
        # 服务仍在跑（未确认暂停）：不动代码，用户侧保持原状。
        _record("exit_refused", ref, label)
        return 2
    _stage(ref, "waiting_exit", label)
    if not _wait_for_release(resolved):
        _log(f"abort: port {resolved} still busy after {EXIT_WAIT_SECONDS}s; leaving the running service alone")
        _record("port_busy", ref, f"{label}; port {resolved} still busy")
        return 3
    _stage(ref, "upgrading", "取新代码并同步环境")
    upgraded = _run_upgrade(ref)
    conflicts = _conflict_extra(run_started)
    transaction_status = _transaction_status()
    transaction_pending = _pending_transaction() or transaction_status in (
        "prepared",
        "rebuilding",
        "rollback_pending",
    )
    if transaction_pending:
        detail = (
            "install left a pending transaction; detached rollback scheduled"
            if not upgraded
            else "transaction is not verified; detached rollback scheduled"
        )
        _log(detail)
        _record("started", ref, detail, stage="rolling_back", extra=conflicts)
        if _schedule_rollback(ref, resolved):
            return 1
        _record(
            "relaunch_failed",
            ref,
            f"port={resolved}；事务待回滚且回滚助手未能启动；日志={WEB_LOG_FILE}",
            stage="relaunch_failed",
            extra=conflicts,
        )
        return 1
    if not upgraded:
        _log("upgrade failed; relaunching the previous version")
    _stage(ref, "relaunching", f"port={resolved}")
    relaunch_verified = _relaunch_web(resolved)
    final_status = _transaction_status()
    if upgraded and relaunch_verified and final_status in (None, "verified"):
        _record("ok", ref, f"relaunched on port {resolved}", stage="ok", extra=conflicts)
        return 0
    if upgraded and relaunch_verified and final_status not in (None, "verified"):
        _record(
            "started",
            ref,
            "transaction is not verified; detached rollback scheduled",
            stage="rolling_back",
            extra=conflicts,
        )
        if _schedule_rollback(ref, resolved):
            return 1
        _record(
            "relaunch_failed",
            ref,
            f"port={resolved}；事务未验证且回滚助手未能启动；日志={WEB_LOG_FILE}",
            stage="relaunch_failed",
            extra=conflicts,
        )
        return 1
    if not relaunch_verified:
        if upgraded:
            _record(
                "started",
                ref,
                "runtime failed; detached rollback scheduled",
                stage="rolling_back",
                extra=conflicts,
            )
            if _schedule_rollback(ref, resolved):
                _log("rollback helper will finish after this runner exits")
                return 1
            _record(
                "relaunch_failed",
                ref,
                f"port={resolved}；运行时探活失败且回滚助手未能启动；日志={WEB_LOG_FILE}",
                stage="relaunch_failed",
                extra=conflicts,
            )
            return 1
        _record(
            "relaunch_failed",
            ref,
            f"port={resolved}；安装在事务开始前失败且旧版未恢复；日志={WEB_LOG_FILE}",
            stage="relaunch_failed",
            extra=conflicts,
        )
        return 1
    _record(
        "upgrade_failed",
        ref,
        f"{label}; install -Upgrade 非零退出，旧版本已重新拉起",
        stage="upgrade_failed",
        extra=conflicts,
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    ref = ""
    port: int | None = None
    pause = True
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--ref" and index + 1 < len(args):
            ref = args[index + 1].strip()
            index += 2
            continue
        if token == "--port" and index + 1 < len(args):
            try:
                port = int(args[index + 1])
            except ValueError:
                port = None
            index += 2
            continue
        if token == "--no-pause":
            pause = False
            index += 1
            continue
        index += 1
    if not ref:
        _log("apply aborted: missing --ref")
        return 64
    return run(ref, port=port, pause_running_work=pause)


if __name__ == "__main__":
    raise SystemExit(main())
