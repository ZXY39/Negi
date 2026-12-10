"""会话目录补丁的发布单例：写盘即发布。

`ceo.sessions.patch` 原先只在 websocket relay（`message_end` / `state_snapshot`）
里发布。浏览器切走即 unsubscribe，后台回合（渠道 / 心跳 / cron / 审批续跑）跑完
没有任何订阅者，事件被 `_emit` 丢掉：目录停在旧值，未读角标也就永远不亮。

唯一的事实源是转录落盘，所以发布点跟着落盘走：`_persist_turn_transcript` 与心跳
`_persist_assistant_reply` 在 `sessions.save()` 成功后调用这里，有没有浏览器都照常
广播。重复帧无害——前端按 `reply_seq` 单调记账。

本模块被 `session_agent`（回合落盘）与 `heartbeat.session_service`（心跳落盘）
导入，因此不能反向依赖 `websocket_ceo`，也不在导入期拉起 `main` 包
（`build_envelope` 与运行时管理器都在函数内延迟导入）。
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from g3ku.runtime import web_ceo_sessions

_publisher: dict[str, Any] | None = None


def register_ceo_catalog_publisher(agent: Any) -> None:
    """注册进程级发布器；由 `ensure_web_runtime_services` 在启动体里调一次。"""
    global _publisher
    if agent is None:
        return
    _publisher = {"agent": agent}


def reset_ceo_catalog_publisher() -> None:
    """清掉注册（测试与进程收尾用）。"""
    global _publisher
    _publisher = None


def _runtime_manager_for(agent: Any) -> Any:
    from g3ku.shells.web import get_runtime_manager

    return get_runtime_manager(agent)


def _registry(agent: Any) -> Any:
    service = getattr(agent, "main_task_service", None)
    return getattr(service, "registry", None) if service is not None else None


def _runtime_session(runtime_manager: Any, session_id: str) -> Any:
    getter = getattr(runtime_manager, "get", None)
    return getter(session_id) if callable(getter) else None


def _session_is_running(runtime_manager: Any, session_id: str) -> bool:
    session = _runtime_session(runtime_manager, session_id)
    if session is None:
        return False
    state = getattr(session, "state", None)
    status = str(getattr(state, "status", "") or "").strip().lower()
    return bool(getattr(state, "is_running", False)) or status == "running"


def _session_status(runtime_manager: Any, session_id: str) -> str:
    session = _runtime_session(runtime_manager, session_id)
    state = getattr(session, "state", None) if session is not None else None
    return str(getattr(state, "status", "") or "").strip().lower()


def build_ceo_session_patch_data(
    *,
    agent: Any,
    transcript_store: Any,
    runtime_manager: Any,
    state_store: Any,
    session_id: str,
    preview_text: str | None = None,
    message_count: int | None = None,
    is_running: bool | None = None,
) -> dict[str, Any] | None:
    """构建 `ceo.sessions.patch` 的 data（含最新 `reply_seq`）；拿不到条目返回 None。"""
    registry = _registry(agent)
    if registry is None or transcript_store is None:
        return None
    key = str(session_id or "").strip()
    if not key:
        return None
    active_session_id = web_ceo_sessions.resolve_active_ceo_session_id(transcript_store, state_store)
    resolved_is_running = (
        _session_is_running(runtime_manager, key) if is_running is None else bool(is_running)
    )
    resolved_status = _session_status(runtime_manager, key)
    if web_ceo_sessions.is_channel_session_key(key):
        # 渠道会话必须走渠道形状构建器：本地构建器返回 None 后会回退到
        # `build_session_summary`，把渠道会话标成普通 web 会话推进全局补丁，
        # 前端会把它短暂插进本地会话列表。
        item = web_ceo_sessions.build_channel_ceo_session_item(
            transcript_store,
            key,
            active_session_id=active_session_id,
            is_running=resolved_is_running,
        )
        if item is None:
            return None
    else:
        item = web_ceo_sessions.build_local_ceo_session_item(
            transcript_store,
            key,
            active_session_id=active_session_id,
            is_running=resolved_is_running,
            status=resolved_status,
        )
        if item is None:
            session = transcript_store.get_or_create(key)
            item = web_ceo_sessions.build_session_summary(
                session,
                is_active=key == active_session_id,
                is_running=resolved_is_running,
                status=resolved_status,
            )
    if preview_text is not None:
        item["preview_text"] = str(preview_text or "").strip()
    if message_count is not None:
        item["message_count"] = max(0, int(message_count))
    data: dict[str, Any] = {
        "item": item,
        "active_session_id": active_session_id,
        "active_session_family": web_ceo_sessions.ceo_session_family(active_session_id),
    }
    if web_ceo_sessions.is_channel_session_key(key):
        channel_id = str(item.get("channel_id") or "").strip()
        if channel_id:
            # 分组标题由后端按备注解析（账号备注 / 桥接 token 备注优先）。补丁带上它，
            # 前端在未知分组首次出现时才能直接用备注建组，而不是让退化名留到下一次快照。
            data["channel_label"] = web_ceo_sessions.channel_group_label(channel_id)
    return data


def publish_ceo_session_patch_frame(
    *,
    agent: Any,
    transcript_store: Any,
    runtime_manager: Any,
    state_store: Any,
    session_id: str,
    preview_text: str | None = None,
    message_count: int | None = None,
    is_running: bool | None = None,
) -> None:
    """构建并广播一帧 `ceo.sessions.patch`（websocket relay 与落盘车道共用）。"""
    data = build_ceo_session_patch_data(
        agent=agent,
        transcript_store=transcript_store,
        runtime_manager=runtime_manager,
        state_store=state_store,
        session_id=session_id,
        preview_text=preview_text,
        message_count=message_count,
        is_running=is_running,
    )
    if data is None:
        return
    registry = _registry(agent)
    if registry is None:
        return
    key = str(session_id or "").strip()

    from main.protocol import build_envelope

    registry.publish_global_ceo(
        build_envelope(
            channel="ceo",
            session_id=key,
            seq=registry.next_ceo_seq(key),
            type="ceo.sessions.patch",
            data=data,
        )
    )


def publish_ceo_session_patch(
    session_id: str,
    *,
    preview_text: str | None = None,
    message_count: int | None = None,
    is_running: bool | None = None,
) -> None:
    """落盘后的发布入口；未注册发布器时静默 no-op，异常一律吞掉。"""
    state = _publisher
    if not state:
        return
    agent = state.get("agent")
    if agent is None:
        return
    try:
        transcript_store = getattr(agent, "sessions", None)
        if transcript_store is None:
            return
        runtime_manager = state.get("runtime_manager")
        if runtime_manager is None:
            runtime_manager = _runtime_manager_for(agent)
            state["runtime_manager"] = runtime_manager
        state_store = state.get("state_store")
        if state_store is None:
            state_store = web_ceo_sessions.WebCeoStateStore(web_ceo_sessions.workspace_path())
            state["state_store"] = state_store
        publish_ceo_session_patch_frame(
            agent=agent,
            transcript_store=transcript_store,
            runtime_manager=runtime_manager,
            state_store=state_store,
            session_id=session_id,
            preview_text=preview_text,
            message_count=message_count,
            is_running=is_running,
        )
    except Exception:
        # 发布是目录的补强，不是回合的一部分：失败只留调试日志，绝不打断落盘。
        logger.debug("ceo catalog publish failed for %s", session_id, exc_info=True)
