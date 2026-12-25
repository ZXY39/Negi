from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from loguru import logger

from g3ku.config.config_bundle import (
    BUNDLE_EXTENSION,
    BUNDLE_OUTPUT_DIR,
    SCOPE_CONFIG,
    SCOPE_MEMORY,
    SCOPE_OUTPUT,
    SCOPE_PERSONA,
    SCOPE_RESOURCES,
    SCOPE_SESSIONS,
    SCOPE_STICKERS,
    BundleCancelledError,
    export_bundle,
    import_bundle,
    preview_bundle,
    session_inventory,
)
from g3ku.config.loader import load_config
from g3ku.deployment.autostart import apply_enabled as apply_autostart
from g3ku.deployment.autostart import describe as describe_autostart
from g3ku.deployment.data_root import (
    DataRootError,
    data_root,
    data_root_source,
    describe_data_root,
    pin_resolved_root,
    write_data_root_pointer,
)
from g3ku.security import get_bootstrap_security_service
from g3ku.shells.web import (
    describe_web_runtime_services,
    ensure_web_runtime_services,
    get_agent,
    get_runtime_manager,
    shutdown_web_runtime,
    wait_shutdown_pause_commands_drained,
)
from g3ku.web.server_control import can_request_server_shutdown, request_server_shutdown
from main.api.admin_rest import _memory_processing_count, _refresh_runtime_after_save

router = APIRouter()

_BUNDLE_FILENAME_RE = re.compile(r"^g3ku-config-bundle-\d{8}-\d{6}\.g3kucb$")


def _service():
    return get_bootstrap_security_service()


def _status_payload(*, include_preview: bool = True) -> dict[str, Any]:
    service = _service()
    payload = dict(service.status())
    runtime = describe_web_runtime_services() if payload.get("mode") == "unlocked" else {
        "agent_ready": False,
        "main_runtime_ready": False,
        "heartbeat_ready": False,
        "bootstrapping": False,
        "ready": False,
    }
    payload["runtime"] = runtime
    payload["runtime_ready"] = bool(runtime.get("ready"))
    payload["runtime_bootstrapping"] = bool(runtime.get("bootstrapping"))
    payload["data_root"] = describe_data_root()
    try:
        from g3ku.web.launcher import runtime_identity

        payload["runtime_identity"] = runtime_identity()
    except Exception:
        payload["runtime_identity"] = {}
    payload["dir_picker"] = {"available": dir_picker_available()}
    if include_preview and payload.get("legacy_detected"):
        try:
            payload["legacy_preview"] = service.export_legacy_state()
        except Exception:
            payload["legacy_preview"] = None
    return payload


def _assert_unlocked() -> None:
    if not _service().is_unlocked():
        raise HTTPException(status_code=423, detail="project_locked")


def _apply_data_root_choice(raw: object) -> None:
    """首次初始化时记录数据目录；已建好口令的安装不走这个入口改锚。"""
    text = str(raw or "").strip()
    if not text:
        return
    mode = str((_service().status() or {}).get("mode") or "").strip().lower()
    if mode != "setup":
        raise HTTPException(
            status_code=409,
            detail={"code": "data_root_requires_setup", "message": "数据目录只能在首次初始化时指定。"},
        )
    try:
        write_data_root_pointer(text)
    except DataRootError as exc:
        raise HTTPException(status_code=400, detail={"code": exc.code, "message": exc.message}) from exc


_DIR_PICKER_LOCK = threading.Lock()


def dir_picker_available() -> bool:
    """本机目录选择框只在 Windows + 可导入 tkinter 时提供；其余环境回手填。"""
    if os.name != "nt":
        return False
    try:
        import tkinter  # noqa: F401
    except Exception:
        return False
    return True


def _ask_directory() -> str:
    import tkinter
    from tkinter import filedialog

    root = tkinter.Tk()
    try:
        root.withdraw()
        root.attributes("-topmost", True)
        root.update_idletasks()
        return str(filedialog.askdirectory(title="选择项目数据地址") or "").strip()
    finally:
        root.destroy()


@router.post("/bootstrap/pick-data-dir")
async def bootstrap_pick_data_dir():
    if not dir_picker_available():
        raise HTTPException(
            status_code=503,
            detail={
                "code": "dir_picker_unavailable",
                "message": "当前环境不提供本机目录选择框，请手动填写绝对路径。",
            },
        )
    mode = str((_service().status() or {}).get("mode") or "").strip().lower()
    if mode not in {"setup", "unlocked"}:
        raise HTTPException(
            status_code=409,
            detail={"code": "data_root_requires_unlock", "message": "请先解锁项目，再选择数据目录。"},
        )
    if not _DIR_PICKER_LOCK.acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail={"code": "dir_picker_busy", "message": "已有一个目录选择框在等待操作。"},
        )
    try:
        path = await asyncio.to_thread(_ask_directory)
    except Exception as exc:
        logger.warning("bootstrap data dir picker failed: {}", exc)
        raise HTTPException(
            status_code=503,
            detail={"code": "dir_picker_failed", "message": f"目录选择框启动失败：{exc}"},
        ) from exc
    finally:
        _DIR_PICKER_LOCK.release()
    return {"ok": True, "item": {"path": path, "cancelled": not path}}


@router.post("/bootstrap/data-root")
async def bootstrap_data_root(payload: dict = Body(...)):
    """解锁后改数据目录指针：只换锚，不迁移存量数据；重启后新根才生效。"""
    _assert_unlocked()
    text = str(payload.get("data_dir") or payload.get("dataDir") or "").strip()
    if data_root_source() == "env":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "data_root_env_override",
                "message": "数据目录由环境变量 G3KU_DATA_DIR 指定，指针不生效；请先移除该环境变量再改。",
            },
        )
    previous_root = data_root()
    previous_source = data_root_source()
    try:
        item = write_data_root_pointer(text)
    except DataRootError as exc:
        raise HTTPException(status_code=400, detail={"code": exc.code, "message": exc.message}) from exc
    # 活进程的运行态还挂在旧根上：缓存钉回旧根，避免重启前新写入落进新根造成混居。
    pin_resolved_root(previous_root, previous_source)
    return {"ok": True, "item": {**item, "active_root": str(previous_root), "restart_required": True}}


@router.post("/bootstrap/open-data-dir")
async def bootstrap_open_data_dir():
    """在本机文件管理器里打开当前数据根；只打开解析出的目录，不收任意路径。"""
    _assert_unlocked()
    root = data_root()
    try:
        if os.name == "nt":
            os.startfile(str(root))  # noqa: S606 - 打开的是本机解析出的数据根，无外部输入
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen(
                [opener, str(root)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "open_data_dir_failed", "message": f"打开文件夹失败：{exc}"},
        ) from exc
    return {"ok": True, "item": {"path": str(root)}}


_RESTART_SPAWN_LOCK = threading.Lock()
_restart_spawned_at = 0.0
RESTART_SINGLE_FLIGHT_SECONDS = 60.0


def _restart_gate() -> None:
    if not can_request_server_shutdown():
        raise HTTPException(
            status_code=409,
            detail={
                "code": "exit_unavailable_in_reload",
                "message": "这套服务是 uvicorn 重载车道起的，接口无法让它优雅退出；请在终端按 Ctrl+C 结束进程。",
            },
        )
    from g3ku.update_apply import apply_in_flight

    if apply_in_flight():
        raise HTTPException(
            status_code=409,
            detail={"code": "apply_in_flight", "message": "上一次重启并更新还在执行中，请等它结束再点。"},
        )
    if time.monotonic() - _restart_spawned_at < RESTART_SINGLE_FLIGHT_SECONDS:
        raise HTTPException(
            status_code=409,
            detail={"code": "restart_in_flight", "message": "刚刚已经发起过一次重启，请等它完成。"},
        )


def _spawn_restart_runner(request: Request) -> int:
    """踢起 negi_bootstrap 监督进程：它先 POST bootstrap/exit 优雅停车，再拉起 web。

    host/port 取本次请求真正到达的地址：配置值只是兜底，照配置重启可能绑错网卡
    或关错实例（升级车道实测过同款坑）。
    """
    global _restart_spawned_at
    from g3ku.update_apply import PROJECT_ROOT, _spawn_detached

    with _RESTART_SPAWN_LOCK:
        _restart_gate()
        port = request.url.port or request.base_url.port
        if not port:
            try:
                port = int(load_config().web.port or 0) or None
            except Exception:
                port = None
        if not port:
            raise HTTPException(
                status_code=409,
                detail={"code": "restart_port_unknown", "message": "读不出服务端口，无法重启。"},
            )
        host = str(request.url.hostname or "")
        args = [str(PROJECT_ROOT / "negi_bootstrap.py"), "web", "--supervise", "--port", str(int(port))]
        if host and host not in {"0.0.0.0", "::"}:
            args += ["--host", host]
        try:
            _spawn_detached(*args, sink_path=PROJECT_ROOT / ".g3ku" / "logs" / "restart.log")
        except OSError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        _restart_spawned_at = time.monotonic()
    logger.info("restart scheduled: port={} host={}", port, host)
    return int(port)


@router.post("/bootstrap/restart")
async def bootstrap_restart(request: Request):
    port = _spawn_restart_runner(request)
    return {"ok": True, "item": {"restarting": True, "port": port}}


async def _start_runtime_after_unlock() -> None:
    try:
        config = load_config()
    except Exception as exc:
        logger.warning("bootstrap runtime preflight skipped while reading config: {}", exc)
        config = None
    if config is not None and not config.get_role_model_keys("ceo"):
        logger.info("Skipping runtime startup after unlock because no CEO model is configured yet.")
        return
    agent = get_agent()
    await ensure_web_runtime_services(agent)


def _runtime_session_is_running(runtime_manager, session_id: str) -> bool:
    session = runtime_manager.get(session_id) if hasattr(runtime_manager, "get") else None
    if session is None:
        return False
    state = getattr(session, "state", None)
    status = str(getattr(state, "status", "") or "").strip().lower()
    return bool(getattr(state, "is_running", False)) or status == "running"


async def _running_work_snapshot() -> dict[str, Any]:
    _assert_unlocked()
    try:
        agent = get_agent()
    except Exception as exc:
        # 一个模型都没配的设备构造不出 agent（resolve_role_model_key 直接抛），
        # 但那正意味着不可能有在跑的会话或任务。按空快照回答，否则退出、优雅重启
        # 与「重启并更新」在这类设备上全部 500 —— 它们共用这一个端点。
        logger.warning("running-work snapshot treated as empty: runtime unavailable ({})", exc)
        return {
            "has_running_work": False,
            "running_sessions": [],
            "running_tasks": [],
            "running_memory_count": 0,
            "summary_text": "当前没有进行中的对话或任务。",
            "runtime_unavailable": str(exc),
        }
    runtime_manager = get_runtime_manager(agent)
    session_manager = getattr(agent, "sessions", None)
    service = getattr(agent, "main_task_service", None)
    if service is not None:
        await service.startup()

    running_sessions: list[dict[str, Any]] = []
    for session_id in runtime_manager.list_sessions():
        if not _runtime_session_is_running(runtime_manager, session_id):
            continue
        title = str(session_id)
        if session_manager is not None:
            try:
                session = session_manager.get_or_create(session_id)
                metadata = getattr(session, "metadata", None) or {}
                title = str(metadata.get("title") or session_id)
            except Exception:
                title = str(session_id)
        running_sessions.append({"session_id": session_id, "title": title})

    running_tasks: list[dict[str, Any]] = []
    if service is not None:
        for task in service.store.list_tasks():
            status = str(getattr(task, "status", "") or "").strip().lower()
            if status != "in_progress" or bool(getattr(task, "is_paused", False)):
                continue
            running_tasks.append(
                {
                    "task_id": str(getattr(task, "task_id", "") or ""),
                    "title": str(getattr(task, "title", "") or ""),
                    "session_id": str(getattr(task, "session_id", "") or ""),
                }
            )

    running_memory_count = 0
    try:
        running_memory_count = await _memory_processing_count()
    except Exception as exc:
        # 记忆读面坏掉不能拖垮退出：按 0 报，其余在跑的工作照常显示。
        logger.debug("running-work snapshot: memory queue unavailable ({})", exc)

    has_running_work = bool(running_sessions or running_tasks or running_memory_count)
    parts: list[str] = []
    if running_sessions:
        parts.append(f"{len(running_sessions)} 个进行中的对话")
    if running_tasks:
        parts.append(f"{len(running_tasks)} 个进行中的任务")
    if running_memory_count:
        parts.append(f"{running_memory_count} 个正在处理的记忆")
    return {
        "has_running_work": has_running_work,
        "running_sessions": running_sessions,
        "running_tasks": running_tasks,
        "running_memory_count": running_memory_count,
        "summary_text": "，".join(parts) if parts else "当前没有进行中的对话或任务。",
    }


async def _pause_running_work() -> dict[str, int]:
    agent = get_agent()
    runtime_manager = get_runtime_manager(agent)
    service = getattr(agent, "main_task_service", None)
    if service is not None:
        await service.startup()
    store = getattr(service, "store", None)
    record_entry = getattr(store, "record_shutdown_pause_entry", None)

    def _record(kind: str, ref_id: str, *, channel: str = "", chat_id: str = "") -> None:
        if not callable(record_entry):
            return
        try:
            record_entry(kind=kind, ref_id=ref_id, channel=channel, chat_id=chat_id)
        except Exception:
            logger.debug("shutdown pause ledger write skipped for {} {}", kind, ref_id)

    paused_sessions = 0
    for session_id in list(runtime_manager.list_sessions()):
        if not _runtime_session_is_running(runtime_manager, session_id):
            continue
        pause = getattr(runtime_manager, "pause", None)
        if callable(pause):
            await pause(session_id, manual=True)
        else:
            session = runtime_manager.get(session_id) if hasattr(runtime_manager, "get") else None
            if session is not None and hasattr(session, "pause"):
                await session.pause(manual=True)
        session_meta = getattr(runtime_manager, "session_meta", None)
        channel, chat_id = "", ""
        if callable(session_meta):
            try:
                resolved = session_meta(session_id)
                if isinstance(resolved, tuple) and len(resolved) == 2:
                    channel, chat_id = str(resolved[0] or ""), str(resolved[1] or "")
            except Exception:
                channel, chat_id = "", ""
        _record("session", session_id, channel=channel, chat_id=chat_id)
        paused_sessions += 1

    paused_tasks = 0
    paused_task_ids: set[str] = set()
    if service is not None:
        for task in list(service.store.list_tasks()):
            status = str(getattr(task, "status", "") or "").strip().lower()
            if status != "in_progress" or bool(getattr(task, "is_paused", False)):
                continue
            pause_impl = getattr(service, "force_pause_task_durably", None)
            if callable(pause_impl):
                await pause_impl(str(getattr(task, "task_id", "") or ""))
            else:
                await service.pause_task(task.task_id)
            paused_task_ids.add(str(getattr(task, "task_id", "") or ""))
            _record("task", str(getattr(task, "task_id", "") or ""))
            paused_tasks += 1

    for _ in range(20):
        await asyncio.sleep(0.1)
        snapshot = await _running_work_snapshot()
        if not snapshot["has_running_work"]:
            break
    else:
        raise TimeoutError("running work did not pause before exit")

    if service is not None and paused_task_ids:
        # Durable pause flags are set; wait for the worker to actually stop
        # the running task actors (pause commands finished) before exiting,
        # so "paused" never hides work still executing in the background.
        await wait_shutdown_pause_commands_drained(service, task_ids=paused_task_ids)

    return {"paused_sessions": paused_sessions, "paused_tasks": paused_tasks}


_BUNDLE_ERROR_CODES: tuple[tuple[str, str, int], ...] = (
    ("project is locked", "project_locked", 423),
    ("invalid password", "bundle_password_invalid", 400),
    ("password is required", "bundle_password_required", 400),
    ("bundle_current_password_required", "bundle_current_password_required", 400),
    ("bundle_current_password_invalid", "bundle_current_password_invalid", 400),
    ("unlock password is not configured", "bundle_project_password_unavailable", 400),
    ("bundle_scope_not_in_package", "bundle_scope_not_in_package", 400),
    ("bundle_scope_empty", "bundle_scope_empty", 400),
    ("bundle_memory_store_missing", "bundle_memory_store_missing", 400),
    ("bundle_memory_unreadable", "bundle_memory_unreadable", 400),
    ("bundle_persona_empty", "bundle_persona_empty", 400),
    ("bundle_stickers_empty", "bundle_stickers_empty", 400),
    ("bundle_stickers_only_builtin", "bundle_stickers_only_builtin", 400),
    ("bundle_resources_empty", "bundle_resources_empty", 400),
    ("bundle_output_empty", "bundle_output_empty", 400),
    ("bundle_cancelled", "bundle_cancelled", 400),
    ("rejected", "bundle_path_rejected", 400),
    ("unsupported config bundle version", "bundle_version_unsupported", 400),
    ("config bundle", "bundle_file_invalid", 400),
    ("master key", "bundle_file_invalid", 400),
)


def _bundle_http_exception(exc: Exception) -> HTTPException:
    message = str(exc or "").strip()
    for needle, code, status in _BUNDLE_ERROR_CODES:
        if needle in message:
            return HTTPException(status_code=status, detail=code)
    return HTTPException(status_code=400, detail="config_bundle_failed")


async def _pause_running_work_for_bundle_import(confirmed: bool) -> None:
    # 锁定态没有 web 侧运行时可被打断，此时唯一的代价是 worker 要重启才换钥匙。
    if not _service().is_unlocked():
        return
    snapshot = await _running_work_snapshot()
    if not snapshot["has_running_work"]:
        return
    if not confirmed:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "running_work_requires_confirmation",
                "message": "导入会整体替换勾上的那一面，请先确认暂停正在进行的所有对话和任务。",
                **snapshot,
            },
        )
    await _pause_running_work()


@router.get("/bootstrap/status")
async def bootstrap_status():
    return {"ok": True, "item": _status_payload()}


@router.post("/bootstrap/setup")
async def bootstrap_setup(payload: dict = Body(...)):
    password = str(payload.get("password") or "")
    password_confirm = str(payload.get("password_confirm") or payload.get("passwordConfirm") or "")
    confirm_legacy_reset = bool(payload.get("confirm_legacy_reset") or payload.get("confirmLegacyReset"))
    if password != password_confirm:
        raise HTTPException(status_code=400, detail="password_confirmation_mismatch")
    service = _service()
    _apply_data_root_choice(payload.get("data_dir") or payload.get("dataDir"))
    try:
        service.setup_initial_realm(
            password=password,
            confirm_legacy_reset=confirm_legacy_reset,
        )
    except Exception as exc:
        service.lock()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        await _start_runtime_after_unlock()
    except Exception as exc:
        logger.warning("bootstrap setup completed but runtime startup is deferred: {}", exc)
    return {"ok": True, "item": _status_payload(include_preview=False)}


@router.post("/bootstrap/unlock")
async def bootstrap_unlock(payload: dict = Body(...)):
    password = str(payload.get("password") or "")
    remember = bool(
        payload.get("remember")
        or payload.get("save_auto_unlock")
        or payload.get("saveAutoUnlock")
    )
    service = _service()
    try:
        service.unlock(password=password)
        # 这颗勾选是双向的：取消勾选要真的把已存凭据摘掉。设置窗口不再挂自动解锁的开关，
        # 解锁页就是这个开关唯一的家，只有"开"没有"关"等于关不掉。
        service.set_auto_unlock(enabled=remember)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        await _start_runtime_after_unlock()
    except Exception as exc:
        logger.warning("bootstrap unlock succeeded but runtime startup is deferred: {}", exc)
    return {"ok": True, "item": _status_payload(include_preview=False)}


@router.post("/bootstrap/change-password")
async def bootstrap_change_password(payload: dict = Body(...)):
    current_password = str(payload.get("current_password") or payload.get("currentPassword") or "")
    new_password = str(payload.get("new_password") or payload.get("newPassword") or "")
    password_confirm = str(payload.get("password_confirm") or payload.get("passwordConfirm") or "")
    if new_password != password_confirm:
        raise HTTPException(status_code=400, detail="password_confirmation_mismatch")
    try:
        item = _service().change_password(current_password=current_password, new_password=new_password)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "item": item}


@router.post("/bootstrap/auto-unlock")
async def bootstrap_auto_unlock(payload: dict | None = Body(default=None)):
    body = payload if isinstance(payload, dict) else {}
    if "enabled" not in body:
        raise HTTPException(status_code=400, detail="enabled_required")
    try:
        item = _service().set_auto_unlock(enabled=bool(body.get("enabled")))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "item": item}


@router.get("/bootstrap/autostart")
async def bootstrap_autostart_status():
    """这台机器的自启登记读数（登记面、在不在、不在的原因）。

    单独一个口而不是塞进 /bootstrap/status：status 被启动轮询每秒打一次，而这里读的是
    操作系统登记，systemd 那条还要跑一次 `systemctl`。设置窗口打开时才需要它。
    """
    _assert_unlocked()
    return {"ok": True, "item": await asyncio.to_thread(describe_autostart)}


@router.post("/bootstrap/autostart")
async def bootstrap_autostart(payload: dict = Body(...)):
    """Install or remove this user's logon registration for Negi.

    返回的永远是重读一遍的登记事实，不是请求的那个值：容器或没有可用登记面的机器上，
    答案是"不支持，原因是这个"，界面要把它说出来，而不是画一颗什么都没发生的勾选框。
    """
    _assert_unlocked()
    enabled = bool(payload.get("enabled"))
    state = await asyncio.to_thread(apply_autostart, enabled)
    if not state.get("ok"):
        raise HTTPException(status_code=400, detail=str(state.get("reason") or "autostart_unavailable"))
    return {"ok": True, "item": state}


@router.post("/bootstrap/lock")
async def bootstrap_lock():
    # 只清掉本进程的内存主密钥：后台任务、会话与 worker 继续跑。
    _assert_unlocked()
    return {"ok": True, "item": _service().lock()}


@router.get("/bootstrap/exit-check")
async def bootstrap_exit_check():
    try:
        snapshot = await _running_work_snapshot()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "item": snapshot}


@router.post("/bootstrap/exit")
async def bootstrap_exit(payload: dict | None = Body(default=None)):
    pause_running_work = bool(
        (payload or {}).get("pause_running_work")
        or (payload or {}).get("pauseRunningWork")
        or (payload or {}).get("stop_running_work")
        or (payload or {}).get("stopRunningWork")
    )
    # 先问"这条道能不能退"，再决定要不要动任何东西：`--reload` 的服务进程由 uvicorn
    # 的重载监督器自己起，本进程没有可关停的 server 实例。旧顺序是先关 runtime 再发现
    # 退不掉并回 503，留下的就是"端口还占着、runtime 已经没了"的半死进程。
    if not can_request_server_shutdown():
        raise HTTPException(
            status_code=409,
            detail={
                "code": "exit_unavailable_in_reload",
                "message": "这套服务是 uvicorn 重载车道起的，接口无法让它优雅退出；"
                "请在终端按 Ctrl+C 结束进程。",
            },
        )
    snapshot = await _running_work_snapshot()
    if snapshot["has_running_work"] and not pause_running_work:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "running_work_requires_confirmation",
                "message": "请先确认暂停正在进行的所有对话和任务。",
                **snapshot,
            },
        )
    paused = {"paused_sessions": 0, "paused_tasks": 0}
    if snapshot["has_running_work"]:
        try:
            paused = await _pause_running_work()
        except TimeoutError:
            latest_snapshot = await _running_work_snapshot()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "running_work_pause_incomplete",
                    "message": "仍有对话或任务未暂停完成，项目不会退出。",
                    **latest_snapshot,
                },
            ) from None
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    await shutdown_web_runtime()
    if not request_server_shutdown():
        raise HTTPException(status_code=503, detail="server_shutdown_unavailable")
    return {
        "ok": True,
        "item": {
            "shutting_down": True,
            **snapshot,
            **paused,
        },
    }


def _bundle_flag(payload: dict, snake: str, camel: str, *, default: bool) -> bool:
    raw = payload.get(snake)
    if raw is None:
        raw = payload.get(camel)
    return default if raw is None else bool(raw)


# 配置包长任务的进度账本：同一时刻只跑一个包任务（单飞），前端在请求在飞期间
# 每秒轮询 progress 端点，把阶段与完成数画进常驻 toast。
_BUNDLE_STATE_LOCK = threading.Lock()
_bundle_job_busy = False
_bundle_cancel = threading.Event()
_bundle_progress: dict[str, Any] = {"active": False}


def _bundle_cancel_check() -> None:
    if _bundle_cancel.is_set():
        raise BundleCancelledError("bundle_cancelled")


def _bundle_progress_report(phase: str, done: int, total: int) -> None:
    with _BUNDLE_STATE_LOCK:
        _bundle_progress.update(
            {"phase": str(phase), "done": int(done), "total": int(total), "updated_at": time.time()}
        )


def _begin_bundle_job(op: str) -> None:
    global _bundle_job_busy
    with _BUNDLE_STATE_LOCK:
        if _bundle_job_busy:
            raise HTTPException(status_code=409, detail="bundle_busy")
        _bundle_job_busy = True
        _bundle_cancel.clear()
        _bundle_progress.clear()
        _bundle_progress.update(
            {"active": True, "op": op, "phase": "start", "done": 0, "total": 0, "started_at": time.time()}
        )


def _end_bundle_job() -> None:
    global _bundle_job_busy
    with _BUNDLE_STATE_LOCK:
        _bundle_job_busy = False
        _bundle_cancel.clear()
        _bundle_progress["active"] = False


@router.get("/bootstrap/config-bundle/progress")
async def bootstrap_config_bundle_progress():
    with _BUNDLE_STATE_LOCK:
        return {"ok": True, "item": dict(_bundle_progress)}


def _record_bundle_result(op: str, **result: Any) -> float:
    """把任务终态留给进度账本：刷新掉页面的操作员靠它补发回执（导出补下载、导入进重启守望）。"""
    finished_at = time.time()
    with _BUNDLE_STATE_LOCK:
        _bundle_progress["last_result"] = {**result, "op": op, "finished_at": finished_at}
    return finished_at


# 包本身要口令才读得开，所以"这个包里有什么"只有导出那一刻记得：落一份侧车在包旁边，
# 「最近生成的包」才答得出内容面，而不是只报文件名与体积。
def _bundle_sidecar_path(output_dir: Path, filename: str) -> Path:
    return output_dir / f"{filename}.json"


def _write_bundle_sidecar(output_dir: Path, item: dict[str, Any], finished_at: float) -> None:
    payload = {
        "filename": str(item.get("filename") or ""),
        "finished_at": float(finished_at),
        "entry_count": int(item.get("entry_count") or 0),
        "config_entry_count": int(item.get("config_entry_count") or 0),
        "memory_entry_count": int(item.get("memory_entry_count") or 0),
        "persona_entry_count": int(item.get("persona_entry_count") or 0),
        "sticker_entry_count": int(item.get("sticker_entry_count") or 0),
        "resource_entry_count": int(item.get("resource_entry_count") or 0),
        "output_entry_count": int(item.get("output_entry_count") or 0),
        "session_entry_count": int(item.get("session_entry_count") or 0),
        "skipped_entry_count": int(item.get("skipped_entry_count") or 0),
    }
    try:
        _bundle_sidecar_path(output_dir, payload["filename"]).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    except OSError as exc:
        # 侧车只是回执的补充：写不进去也不能把一次已经落盘的导出变成失败。
        logger.warning("config bundle export: sidecar write failed: {}", exc)


def _sidecar_count(meta: dict[str, Any], key: str) -> int:
    try:
        return int(meta.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _read_bundle_sidecar(path: Path) -> dict[str, Any]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _recent_bundles(output_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    if not output_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in output_dir.glob(f"*{BUNDLE_EXTENSION}"):
        try:
            stat = path.stat()
        except OSError:
            continue
        meta = _read_bundle_sidecar(_bundle_sidecar_path(output_dir, path.name))
        stamp = meta.get("finished_at")
        rows.append(
            {
                "filename": path.name,
                "bytes": int(stat.st_size),
                # 没有侧车的存量包：时间退回文件自己的落盘时间，内容面无记录。
                "finished_at": float(stamp) if isinstance(stamp, (int, float)) and stamp > 0 else float(stat.st_mtime),
                "recorded": bool(meta),
                "entry_count": _sidecar_count(meta, "entry_count"),
                "config_entry_count": _sidecar_count(meta, "config_entry_count"),
                "memory_entry_count": _sidecar_count(meta, "memory_entry_count"),
                "persona_entry_count": _sidecar_count(meta, "persona_entry_count"),
                "sticker_entry_count": _sidecar_count(meta, "sticker_entry_count"),
                "resource_entry_count": _sidecar_count(meta, "resource_entry_count"),
                "output_entry_count": _sidecar_count(meta, "output_entry_count"),
                "session_entry_count": _sidecar_count(meta, "session_entry_count"),
                "skipped_entry_count": _sidecar_count(meta, "skipped_entry_count"),
            }
        )
    rows.sort(key=lambda row: row["finished_at"], reverse=True)
    return rows[:limit]


@router.get("/bootstrap/config-bundle/recent")
async def bootstrap_config_bundle_recent():
    """导出面板的「最近生成的包」：文件、时间与各面文件数；内容面来自导出时落下的侧车。"""
    return {"ok": True, "items": _recent_bundles(Path.cwd() / BUNDLE_OUTPUT_DIR)}


@router.post("/bootstrap/config-bundle/delete")
async def bootstrap_config_bundle_delete(payload: dict = Body(...)):
    """删掉一个已经生成好的包连同它的侧车，把磁盘腾出来。文件名走与下载同一条白名单。"""
    filename = str(payload.get("filename") or "").strip()
    if not _BUNDLE_FILENAME_RE.match(filename):
        raise HTTPException(status_code=400, detail="bundle_filename_rejected")
    output_dir = Path.cwd() / BUNDLE_OUTPUT_DIR
    path = output_dir / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="bundle_not_found")
    with _BUNDLE_STATE_LOCK:
        # 在跑的包任务正在写自己的文件：这时删掉它等于把一次成功的导出变成"文件没了"。
        if _bundle_job_busy:
            raise HTTPException(status_code=409, detail="bundle_busy")
    try:
        path.unlink()
        _bundle_sidecar_path(output_dir, filename).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("config bundle delete failed: {}", exc)
        raise HTTPException(status_code=500, detail="bundle_delete_failed") from exc
    return {"ok": True, "item": {"filename": filename}}


@router.post("/bootstrap/config-bundle/cancel")
async def bootstrap_config_bundle_cancel():
    """请求取消当前包任务：安全点见 `BundleCancelledError`（导出落盘前、导入动目标前）。"""
    with _BUNDLE_STATE_LOCK:
        if not _bundle_job_busy:
            raise HTTPException(
                status_code=409,
                detail={"code": "bundle_no_job", "message": "当前没有正在执行的配置包任务。"},
            )
        _bundle_cancel.set()
        return {"ok": True, "item": {"requested": True, "op": _bundle_progress.get("op", "")}}


def _bundle_scopes(
    include_config: bool,
    include_memory: bool,
    include_persona: bool,
    include_stickers: bool,
    include_resources: bool = False,
    include_output: bool = False,
    include_sessions: bool = False,
) -> tuple[str, ...]:
    scopes = tuple(
        scope
        for scope, selected in (
            (SCOPE_CONFIG, include_config),
            (SCOPE_MEMORY, include_memory),
            (SCOPE_PERSONA, include_persona),
            (SCOPE_STICKERS, include_stickers),
            (SCOPE_RESOURCES, include_resources),
            (SCOPE_OUTPUT, include_output),
            (SCOPE_SESSIONS, include_sessions),
        )
        if selected
    )
    if not scopes:
        # 一颗都没勾：报错，而不是悄悄导出一份只有配置面的包。
        raise HTTPException(status_code=400, detail="bundle_scope_empty")
    return scopes


def _bundle_session_catalog() -> list[dict[str, Any]]:
    """本机会话清单：转录目录 + 渠道注册表，附每个会话会往包里加多少字节。"""
    from g3ku.runtime.external_sessions import get_external_session_registry
    from g3ku.runtime.session_keys import is_channel_session_key

    keys: list[str] = []
    titles: dict[str, str] = {}
    try:
        session_manager = getattr(get_agent(), "sessions", None)
    except Exception:
        session_manager = None
    if session_manager is not None:
        for item in list(session_manager.list_sessions() or []):
            key = str(item.get("key") or "").strip()
            if key and key not in titles:
                keys.append(key)
                titles[key] = str(item.get("title") or "")
    try:
        for entry in list(get_external_session_registry().list_entries() or []):
            key = str(getattr(entry, "session_key", "") or "").strip()
            if not key:
                continue
            if key not in titles:
                keys.append(key)
                titles[key] = str(getattr(entry, "title", "") or "")
    except Exception:
        pass
    inventory = {item["session_key"]: item for item in session_inventory(Path.cwd(), keys)}
    items: list[dict[str, Any]] = []
    for key in keys:
        info = inventory.get(key) or {}
        items.append(
            {
                "session_key": key,
                "title": str(titles.get(key) or ""),
                "family": "channel" if is_channel_session_key(key) else "local",
                "has_transcript": bool(info.get("has_transcript")),
                "has_registry": bool(info.get("has_registry")),
                "domain_key": str(info.get("domain_key") or ""),
                "files": int(info.get("files") or 0),
                "bytes": int(info.get("bytes") or 0),
                "workspace_files": int(info.get("workspace_files") or 0),
                "workspace_bytes": int(info.get("workspace_bytes") or 0),
            }
        )
    return items


@router.get("/bootstrap/config-bundle/sessions")
async def bootstrap_config_bundle_sessions():
    """导出面板的会话勾选清单：每个会话的身份、记忆域与增量体积。"""
    return {"ok": True, "items": _bundle_session_catalog()}


@router.post("/bootstrap/config-bundle/export")
async def bootstrap_config_bundle_export(payload: dict = Body(...)):
    raw = payload.get("use_project_password")
    if raw is None:
        raw = payload.get("useProjectPassword")
    use_project = True if raw is None else bool(raw)
    include_sessions = _bundle_flag(payload, "include_sessions", "includeSessions", default=False)
    scopes = _bundle_scopes(
        _bundle_flag(payload, "include_config", "includeConfig", default=True),
        _bundle_flag(payload, "include_memory", "includeMemory", default=False),
        _bundle_flag(payload, "include_persona", "includePersona", default=False),
        _bundle_flag(payload, "include_stickers", "includeStickers", default=False),
        _bundle_flag(payload, "include_resources", "includeResources", default=False),
        _bundle_flag(payload, "include_output", "includeOutput", default=False),
        include_sessions=include_sessions,
    )
    selection = payload.get("resource_selection")
    if selection is None:
        selection = payload.get("resourceSelection")
    session_keys: list[str] = []
    session_workspace_keys: list[str] = []
    if include_sessions:
        if _bundle_flag(payload, "session_all", "sessionAll", default=False):
            session_keys = [item["session_key"] for item in _bundle_session_catalog()]
        else:
            raw_selection = payload.get("session_selection")
            if raw_selection is None:
                raw_selection = payload.get("sessionSelection")
            if isinstance(raw_selection, list):
                session_keys = [
                    str(item or "").strip() for item in raw_selection if str(item or "").strip()
                ]
        # 工作目录按会话单独勾选：默认一颗不勾，勾了才带。
        raw_workspaces = payload.get("session_workspaces")
        if raw_workspaces is None:
            raw_workspaces = payload.get("sessionWorkspaces")
        if isinstance(raw_workspaces, list):
            session_workspace_keys = [
                str(item or "").strip() for item in raw_workspaces if str(item or "").strip()
            ]
    _begin_bundle_job("export")
    try:
        # 打包是纯 CPU/磁盘活，贴纸面能跑上百秒：放线程里，WebSocket、审计与
        # 其它接口照常服务，页面也能收到自己发起的进度。
        item = await asyncio.to_thread(
            export_bundle,
            Path.cwd(),
            password=str(payload.get("password") or ""),
            use_project_password=use_project,
            scopes=scopes,
            resource_selection=selection if isinstance(selection, dict) else None,
            session_selection=session_keys,
            session_workspace_selection=session_workspace_keys,
            progress=_bundle_progress_report,
            cancel_check=_bundle_cancel_check,
        )
    except Exception as exc:
        failed = _bundle_http_exception(exc)
        _record_bundle_result("export", ok=False, code=str(failed.detail))
        raise failed from exc
    finally:
        _end_bundle_job()
    item.pop("path", None)
    finished_at = _record_bundle_result(
        "export",
        ok=True,
        filename=str(item.get("filename") or ""),
        entry_count=int(item.get("entry_count") or 0),
        config_entry_count=int(item.get("config_entry_count") or 0),
        memory_entry_count=int(item.get("memory_entry_count") or 0),
        persona_entry_count=int(item.get("persona_entry_count") or 0),
        sticker_entry_count=int(item.get("sticker_entry_count") or 0),
        resource_entry_count=int(item.get("resource_entry_count") or 0),
        output_entry_count=int(item.get("output_entry_count") or 0),
        skipped_entry_count=int(item.get("skipped_entry_count") or 0),
    )
    item["finished_at"] = finished_at
    _write_bundle_sidecar(Path.cwd() / BUNDLE_OUTPUT_DIR, item, finished_at)
    return {"ok": True, "item": item}


@router.get("/bootstrap/config-bundle/download")
async def bootstrap_config_bundle_download(filename: str):
    if not _BUNDLE_FILENAME_RE.match(str(filename or "")):
        raise HTTPException(status_code=400, detail="bundle_filename_rejected")
    path = Path.cwd() / BUNDLE_OUTPUT_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="bundle_not_found")
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


def _stage_bundle_upload(file: UploadFile, staged: Path) -> None:
    with staged.open("wb") as handle:
        shutil.copyfileobj(file.file, handle)


@router.post("/bootstrap/config-bundle/preview")
async def bootstrap_config_bundle_preview(
    file: UploadFile = File(...),
    password: str = Form(...),
):
    """解密但不落盘：导入前的预览与资源勾选清单。"""
    staging_dir = Path.cwd() / BUNDLE_OUTPUT_DIR / "incoming"
    staged = staging_dir / f"{uuid4().hex}{BUNDLE_EXTENSION}"
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_stage_bundle_upload, file, staged)
    except Exception as exc:
        logger.warning("config bundle preview: staging failed: {}", exc)
        staged.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="bundle_staging_failed") from exc
    try:
        item = await asyncio.to_thread(
            preview_bundle,
            Path.cwd(),
            archive_path=staged,
            password=str(password or ""),
        )
    except Exception as exc:
        raise _bundle_http_exception(exc) from exc
    finally:
        staged.unlink(missing_ok=True)
    return {"ok": True, "item": item}


@router.post("/bootstrap/config-bundle/import")
async def bootstrap_config_bundle_import(
    request: Request,
    file: UploadFile = File(...),
    password: str = Form(...),
    confirm_running_work: bool = Form(False),
    current_password: str = Form(""),
    include_config: bool = Form(True),
    include_memory: bool = Form(False),
    include_persona: bool = Form(False),
    include_stickers: bool = Form(False),
    include_resources: bool = Form(False),
    include_output: bool = Form(False),
    include_sessions: bool = Form(False),
    resource_selection: str = Form(""),
):
    scopes = _bundle_scopes(
        include_config,
        include_memory,
        include_persona,
        include_stickers,
        include_resources,
        include_output,
        include_sessions=include_sessions,
    )
    selection_payload: dict[str, Any] | None = None
    raw_selection = str(resource_selection or "").strip()
    if raw_selection:
        try:
            parsed = json.loads(raw_selection)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="bundle_resource_selection_invalid") from exc
        if not isinstance(parsed, dict):
            raise HTTPException(status_code=400, detail="bundle_resource_selection_invalid")
        selection_payload = parsed
    try:
        await _pause_running_work_for_bundle_import(confirm_running_work)
    except HTTPException:
        raise
    except Exception as exc:
        # 读不出在跑的工作不代表不能导入：新装设备的运行时本来就没起来，这里
        # 拦下来只会让人无法导入。
        logger.warning("config bundle import: running-work check unavailable: {}", exc)
    staging_dir = Path.cwd() / BUNDLE_OUTPUT_DIR / "incoming"
    staged = staging_dir / f"{uuid4().hex}{BUNDLE_EXTENSION}"
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_stage_bundle_upload, file, staged)
    except Exception as exc:
        logger.warning("config bundle import: staging failed: {}", exc)
        staged.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail="bundle_staging_failed") from exc
    _begin_bundle_job("import")
    try:
        try:
            # 解密、解压、整面替换同样可能跑上分钟；在线程里跑，事件循环继续服务。
            # 本进程实际绑定的端口：导入不许把 web 段改成包里那台的值，否则下次启动会去抢
            # 另一台实例的端口（同机两套部署时就是「启动不了」）。
            try:
                from g3ku.web.launcher import active_web_port as _active_web_port

                bound_port = int(_active_web_port() or 0)
            except Exception:
                bound_port = 0
            item = await asyncio.to_thread(
                import_bundle,
                Path.cwd(),
                archive_path=staged,
                password=password,
                current_password=str(current_password or ""),
                scopes=scopes,
                progress=_bundle_progress_report,
                cancel_check=_bundle_cancel_check,
                resource_selection=selection_payload,
                bound_port=bound_port,
            )
        except Exception as exc:
            failed = _bundle_http_exception(exc)
            _record_bundle_result("import", ok=False, code=str(failed.detail))
            raise failed from exc
    finally:
        _end_bundle_job()
        staged.unlink(missing_ok=True)
    try:
        refresh = await _refresh_runtime_after_save('admin_config_bundle_import')
    except Exception as exc:
        # 配置已经落盘。让这一步把请求打成 500，界面会报"失败"而实际已经导入，
        # 是最坏的一类误报。
        logger.exception("config bundle imported but runtime refresh threw")
        refresh = {
            "saved": True,
            "web_refreshed": False,
            "code": "runtime_refresh_crashed",
            "error": str(exc),
        }
    logger.info(
        "Config bundle imported: {} entries restored (scopes={})",
        item["entry_count"],
        ",".join(item["scopes"]),
    )
    # 导入即重启：托管 worker 要换掉内存里的旧主密钥、记忆 worker 线程要对齐新库，
    # 资源与产出面也只有重启后才被运行时重新读到。重启走 negi_bootstrap 优雅车道
    # （先暂停在跑工作再拉起）；重载车道/测试环境没有可关停的 server，退回人工重启。
    restarting = False
    try:
        _spawn_restart_runner(request)
        restarting = True
    except HTTPException as exc:
        logger.info("config bundle imported; auto-restart skipped: {}", exc.detail)
    except Exception as exc:
        logger.warning("config bundle imported; auto-restart spawn failed: {}", exc)
    finished_at = _record_bundle_result(
        "import",
        ok=True,
        entry_count=int(item.get("entry_count") or 0),
        config_entry_count=int(item.get("config_entry_count") or 0),
        memory_entry_count=int(item.get("memory_entry_count") or 0),
        persona_entry_count=int(item.get("persona_entry_count") or 0),
        sticker_entry_count=int(item.get("sticker_entry_count") or 0),
        resource_entry_count=int(item.get("resource_entry_count") or 0),
        output_entry_count=int(item.get("output_entry_count") or 0),
        password_kept=bool(item.get("password_kept")),
        restarting=restarting,
    )
    return {
        "ok": True,
        "item": {
            **item,
            "refresh": refresh,
            "restart_required": True,
            "restarting": restarting,
            "finished_at": finished_at,
        },
    }


__all__ = ["router"]
