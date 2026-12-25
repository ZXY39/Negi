from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

from fastapi import APIRouter, BackgroundTasks, Body, HTTPException
from loguru import logger

from g3ku.runtime import ceo_overview, owned_processes, session_link_policy
from g3ku.runtime import skill_roster_notice as _skill_roster_notice
from g3ku.runtime.ceo_catalog_offload import (
    build_ceo_session_catalog_async,
    run_off_event_loop,
    store_ceo_catalog_cache,
)
from g3ku.runtime.external_events import drop_session_event_hub
from g3ku.runtime.external_outbox import load_pending_outbound
from g3ku.runtime.external_sessions import get_external_session_registry
from g3ku.runtime.frontdoor.message_builder import (
    MEMORY_SNAPSHOT_ADOPTION_MANUAL_COMPRESSION,
    _memory_view_for_session,
    adopt_memory_snapshot,
    adopt_persona,
)
from g3ku.runtime.frontdoor.turns import find_frontdoor_turn_tool
from g3ku.runtime.session_agent import (
    MANUAL_COMPRESSION_FAILED,
    MANUAL_COMPRESSION_RUNNING,
    MANUAL_COMPRESSION_STATE_ATTR,
    PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR,
)
from g3ku.runtime.session_keys import is_channel_session_key
from g3ku.runtime.tool_jobs import (
    TOOL_JOB_STATUS_STOPPED_BY_USER,
    TOOL_JOB_TERMINAL_STATUSES,
    ToolJobFinishedError,
    ToolJobNotFoundError,
    build_owned_process_event_payload,
    owned_process_items,
    parse_owned_process_job_id,
)
from g3ku.runtime.web_ceo_sessions import (
    SESSION_MODEL_SELECTION_KEY,
    SESSION_MODEL_SELECTION_MODE_CHAIN,
    SESSION_MODEL_SELECTION_MODE_MODEL,
    SESSION_TASK_DEFAULTS_SCOPE_KEY,
    SESSION_TASK_DEFAULTS_SCOPE_SESSION,
    WebCeoStateStore,
    actual_request_dir_for_session,
    build_ceo_session_catalog,
    ceo_session_family,
    ceo_session_model_selection,
    ceo_session_task_defaults_scope,
    channel_session_hides_on_delete,
    create_web_ceo_session,
    delete_web_ceo_session_artifacts,
    ensure_ceo_session_metadata,
    find_ceo_session_catalog_item,
    list_web_ceo_sessions,
    main_runtime_depth_limits,
    new_web_ceo_session_id,
    normalize_ceo_metadata,
    normalize_model_selection,
    normalize_task_defaults,
    read_completed_continuity_snapshot,
    read_inflight_turn_snapshot,
    read_paused_execution_context,
    resolve_active_ceo_session_id,
    workspace_path,
)
from g3ku.session.manager import SessionManager
from g3ku.shells.web import (
    get_agent,
    get_runtime_manager,
    get_web_heartbeat_service,
    is_no_ceo_model_configured_error,
)
from main.governance.operator_actions import AUDIENCE_FRONTDOOR, session_scope
from main.protocol import build_envelope, now_iso

router = APIRouter()


_STANDALONE_RUNTIME_MANAGER = SimpleNamespace(
    get=lambda _session_id: None,
    remove=lambda _session_id: None,
)


def _sessions():
    state_store = WebCeoStateStore(workspace_path())
    try:
        agent = get_agent()
    except Exception as exc:
        if not is_no_ceo_model_configured_error(exc):
            raise
        return None, SessionManager(workspace_path()), _STANDALONE_RUNTIME_MANAGER, state_store
    session_manager = getattr(agent, "sessions", None)
    if session_manager is None:
        raise HTTPException(status_code=503, detail="session_manager_unavailable")
    runtime_manager = get_runtime_manager(agent)
    return agent, session_manager, runtime_manager, state_store


def _runtime_session(runtime_manager, session_id: str):
    getter = getattr(runtime_manager, "get", None)
    return getter(session_id) if callable(getter) else None


def _ensure_runtime_session(runtime_manager, session) -> object | None:
    existing = _runtime_session(runtime_manager, session.key)
    if existing is not None:
        return existing
    creator = getattr(runtime_manager, "get_or_create", None)
    if not callable(creator):
        return None
    normalized_metadata = normalize_ceo_metadata(getattr(session, "metadata", None), session_key=session.key)
    memory_scope = dict(normalized_metadata.get("memory_scope") or {})
    session_key = str(getattr(session, "key", "") or "").strip()
    chat_id = session_key.split(":", 1)[1] if ":" in session_key else session_key
    runtime_session = creator(
        session_key=session_key,
        channel="web",
        chat_id=chat_id or "shared",
        memory_channel=str(memory_scope.get("channel") or "").strip() or None,
        memory_chat_id=str(memory_scope.get("chat_id") or "").strip() or None,
    )
    restore_frontdoor_state = getattr(runtime_session, "_restore_frontdoor_persistent_state", None)
    if callable(restore_frontdoor_state):
        restore_frontdoor_state()
    paused_snapshot = read_paused_execution_context(session.key) or {}
    if not isinstance(paused_snapshot, dict) or not paused_snapshot:
        return runtime_session
    state = getattr(runtime_session, "state", None)
    if state is not None:
        if not getattr(state, "pending_interrupts", None):
            setattr(state, "pending_interrupts", list(paused_snapshot.get("interrupts") or []))
        if not bool(getattr(state, "is_running", False)):
            setattr(state, "status", str(paused_snapshot.get("status") or "paused"))
        if hasattr(state, "paused"):
            setattr(state, "paused", str(paused_snapshot.get("status") or "paused").strip().lower() == "paused")
    return runtime_session


def _recreate_runtime_session(runtime_manager, session) -> object | None:
    paused_snapshot = read_paused_execution_context(session.key) or {}
    inflight_snapshot = read_inflight_turn_snapshot(session.key) or {}
    continuity_snapshot = read_completed_continuity_snapshot(session.key) or {}
    request_dir = actual_request_dir_for_session(session.key, create=False)
    has_request_artifact = request_dir.exists() and any(request_dir.glob("*.json"))
    if not any(
        isinstance(snapshot, dict) and snapshot
        for snapshot in (paused_snapshot, inflight_snapshot, continuity_snapshot)
    ) and not has_request_artifact:
        return None
    return _ensure_runtime_session(runtime_manager, session)


def _session_is_running(runtime_manager, session_id: str) -> bool:
    session = _runtime_session(runtime_manager, session_id)
    if session is None:
        return False
    state = getattr(session, "state", None)
    status = str(getattr(state, "status", "") or "").strip().lower()
    return bool(getattr(state, "is_running", False)) or status == "running"


def _session_status(runtime_manager, session_id: str) -> str:
    """会话的运行档位原值；没建过运行会话（渠道归档、已回收）返回空串。"""
    session = _runtime_session(runtime_manager, session_id)
    state = getattr(session, "state", None) if session is not None else None
    return str(getattr(state, "status", "") or "").strip().lower()


def _assert_known_session(session_manager, session_id: str):
    key = str(session_id or "").strip()
    if not key.startswith("web:"):
        raise HTTPException(status_code=404, detail="session_not_found")
    path = session_manager.get_path(key)
    has_restorable_artifact = (
        read_inflight_turn_snapshot(key) is not None
        or read_paused_execution_context(key) is not None
        or read_completed_continuity_snapshot(key) is not None
    )
    if not path.exists() and not has_restorable_artifact:
        raise HTTPException(status_code=404, detail="session_not_found")
    session = session_manager.get_or_create(key)
    if path.exists() and ensure_ceo_session_metadata(session):
        session_manager.save(session)
    return session


def _list_session_items(session_manager, runtime_manager, *, active_session_id: str) -> list[dict]:
    return list_web_ceo_sessions(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=lambda session_id: _session_is_running(runtime_manager, session_id),
        status_resolver=lambda session_id: _session_status(runtime_manager, session_id),
    )


def _is_channel_session_id(session_id: str) -> bool:
    return is_channel_session_key(session_id)


def _raise_channel_session_readonly() -> None:
    raise HTTPException(status_code=409, detail="channel_session_readonly")


def _channel_runtime_session(runtime_manager, session_key: str):
    """按 WS 会话同款形状取渠道会话的运行时会话。

    渠道转录可达数十 MB，这里不碰转录存储：只取/建运行时会话，并照常从
    continuity 快照或最新实际请求工件恢复 frontdoor 基线。
    """
    existing = _runtime_session(runtime_manager, session_key)
    if existing is not None:
        return existing
    creator = getattr(runtime_manager, "get_or_create", None)
    if not callable(creator):
        return None
    channel, _, chat_id = str(session_key).partition(":")
    runtime_session = creator(
        session_key=session_key,
        channel=channel or "web",
        chat_id=chat_id or "shared",
        memory_channel=None,
        memory_chat_id=None,
    )
    restore_frontdoor_state = getattr(runtime_session, "_restore_frontdoor_persistent_state", None)
    if callable(restore_frontdoor_state):
        restore_frontdoor_state()
    return runtime_session


def _resolve_frontdoor_session(session_manager, runtime_manager, session_id: str, *, create: bool):
    """定位一个有 frontdoor 基线的会话，返回 ``(session_key, runtime_session)``。

    回合外压缩与 composer 预估都只读/改写该会话自己的基线，跟发起方是谁无关，所以
    两者共用这条解析：基线恢复本来就覆盖 ``china:`` / ``ext:``（`session_agent` 的
    ``_FRONTDOOR_CONTINUITY_SESSION_KEY_PREFIXES``）。``create=False`` 只读已驻留的
    运行时会话，供轮询与取消用，不在每次请求上重建会话。渠道会话不碰转录存储——
    那份 JSONL 可达数十 MB，读它属于会话 IO 线程的活。
    """
    key = str(session_id or "").strip()
    if _is_channel_session_id(key):
        if not session_manager.get_path(key).exists():
            raise HTTPException(status_code=404, detail="session_not_found")
        if not create:
            return key, _runtime_session(runtime_manager, key)
        return key, _channel_runtime_session(runtime_manager, key)
    session = _assert_known_session(session_manager, key)
    if not create:
        return session.key, _runtime_session(runtime_manager, session.key)
    return session.key, _ensure_runtime_session(runtime_manager, session)


def _assert_known_catalog_session(
    session_manager,
    runtime_manager,
    state_store,
    session_id: str,
) -> tuple[str, dict[str, object]]:
    requested_session_id = str(session_id or "").strip()
    if not requested_session_id:
        raise HTTPException(status_code=404, detail="session_not_found")
    catalog = _build_catalog(session_manager, runtime_manager, active_session_id=requested_session_id)
    item = find_ceo_session_catalog_item(catalog, requested_session_id)
    if item is None:
        for group in list(catalog.get("channel_groups") or []):
            for candidate in list((group or {}).get("items") or []):
                if str(candidate.get("session_id") or "").strip() == requested_session_id:
                    item = candidate
                    break
            if item is not None:
                break
    if item is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    resolved_session_id = str(item.get("session_id") or "").strip() or requested_session_id
    return resolved_session_id, catalog


def _build_catalog(session_manager, runtime_manager, *, active_session_id: str) -> dict[str, object]:
    return build_ceo_session_catalog(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=lambda session_id: _session_is_running(runtime_manager, session_id),
        status_resolver=lambda session_id: _session_status(runtime_manager, session_id),
    )


def _publish_ceo_sessions_snapshot(
    agent,
    session_manager,
    runtime_manager,
    state_store,
    *,
    catalog: dict[str, object] | None = None,
    active_session_id: str | None = None,
) -> None:
    service = getattr(agent, 'main_task_service', None)
    registry = getattr(service, 'registry', None) if service is not None else None
    if registry is None or not hasattr(registry, 'publish_global_ceo'):
        return
    resolved_active_session_id = str(active_session_id or '').strip()
    if not resolved_active_session_id:
        resolved_active_session_id = resolve_active_ceo_session_id(session_manager, state_store)
    snapshot_catalog = catalog if isinstance(catalog, dict) else _build_catalog(
        session_manager,
        runtime_manager,
        active_session_id=resolved_active_session_id,
    )
    seq_session_id = resolved_active_session_id or 'web:shared'
    registry.publish_global_ceo(
        build_envelope(
            channel='ceo',
            session_id=seq_session_id,
            seq=registry.next_ceo_seq(seq_session_id),
            type='ceo.sessions.snapshot',
            data={
                'items': snapshot_catalog.get('items') or [],
                'channel_groups': snapshot_catalog.get('channel_groups') or [],
                'active_session_id': resolved_active_session_id,
                'active_session_family': snapshot_catalog.get('active_session_family') or ceo_session_family(resolved_active_session_id),
            },
        )
    )


async def _task_service(agent):
    if agent is None:
        raise HTTPException(status_code=503, detail='no_model_configured')
    service = getattr(agent, 'main_task_service', None)
    if service is None:
        raise HTTPException(status_code=503, detail='main_task_service_unavailable')
    await service.startup()
    return service


def _session_task_delete_payload(service, session_id: str) -> dict:
    tasks = service.list_tasks_for_session(session_id)
    completed: list[dict] = []
    paused: list[dict] = []
    in_progress: list[dict] = []
    for task in tasks:
        item = {
            'task_id': str(getattr(task, 'task_id', '') or '').strip(),
            'title': str(getattr(task, 'title', '') or '').strip(),
            'status': str(getattr(task, 'status', '') or '').strip(),
            'is_paused': bool(getattr(task, 'is_paused', False)),
        }
        status = str(item.get('status') or '').strip().lower()
        if status == 'in_progress':
            if item['is_paused']:
                paused.append(item)
            else:
                in_progress.append(item)
        else:
            completed.append(item)
    counts = service.get_session_task_counts(session_id)
    return {
        'ok': True,
        'session_id': session_id,
        'can_delete': True,
        'related_tasks': counts,
        'usage': {
            'tasks': in_progress,
            'completed_tasks': completed,
            'paused_tasks': paused,
            'in_progress_tasks': in_progress,
        },
        'message': '',
    }


def _normalize_bulk_session_ids(raw_session_ids) -> list[str]:
    if not isinstance(raw_session_ids, list):
        raise HTTPException(status_code=400, detail='session_ids must be an array')
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_session_id in list(raw_session_ids or []):
        session_id = str(raw_session_id or '').strip()
        if not session_id or session_id in seen:
            continue
        seen.add(session_id)
        normalized.append(session_id)
    if not normalized:
        raise HTTPException(status_code=400, detail='session_ids must not be empty')
    return normalized


def _resolve_bulk_session_key(session_manager, runtime_manager, state_store, session_id: str) -> tuple[str, bool]:
    if _is_channel_session_id(session_id):
        resolved_session_id, _catalog = _assert_known_catalog_session(
            session_manager,
            runtime_manager,
            state_store,
            session_id,
        )
        return resolved_session_id, True
    session = _assert_known_session(session_manager, session_id)
    return session.key, False


def _aggregate_session_delete_payloads(items: list[dict]) -> dict:
    completed_by_id: dict[str, dict] = {}
    paused_by_id: dict[str, dict] = {}
    in_progress_by_id: dict[str, dict] = {}

    def _merge(target: dict[str, dict], values) -> None:
        for item in list(values or []):
            if not isinstance(item, dict):
                continue
            task_id = str(item.get('task_id') or '').strip()
            if not task_id or task_id in target:
                continue
            target[task_id] = dict(item)

    for item in list(items or []):
        usage = item.get('usage') if isinstance(item, dict) else {}
        if not isinstance(usage, dict):
            usage = {}
        _merge(completed_by_id, usage.get('completed_tasks'))
        _merge(paused_by_id, usage.get('paused_tasks'))
        _merge(in_progress_by_id, usage.get('in_progress_tasks') or usage.get('tasks'))

    total_task_ids = set(completed_by_id) | set(paused_by_id) | set(in_progress_by_id)
    deletable_task_ids = set(completed_by_id) | set(paused_by_id)
    return {
        'session_ids': [str(item.get('session_id') or '').strip() for item in list(items or []) if str(item.get('session_id') or '').strip()],
        'items': items,
        'related_tasks': {
            'total': len(total_task_ids),
            'unfinished': len(in_progress_by_id),
            'in_progress': len(in_progress_by_id),
            'paused': len(paused_by_id),
            'terminal': len(deletable_task_ids),
            'deletable': len(deletable_task_ids),
        },
        'usage': {
            'tasks': list(in_progress_by_id.values()),
            'completed_tasks': list(completed_by_id.values()),
            'paused_tasks': list(paused_by_id.values()),
            'in_progress_tasks': list(in_progress_by_id.values()),
        },
    }


def _identity_forget_blocker(agent, *, session_key: str, external_key: str, check_outbox: bool = True) -> str:
    """摘除外部身份前的两道闸门，返回拒绝码（空串=可以摘）。

    清历史不需要闸门——那是「保留身份、只把上下文清空」的既定契约。摘身份不一样：
    `external_key → session_key` 一旦没了，同一个键下次进来会新建会话，而还指着旧键的
    东西会静默改道——`find_by_any_key` 只 WARNING 后取最新，不报错。所以先看两类真实
    引用者：还没被桥取走的回复（账本里未 ack 的行）、以及投递目标就是这个会话的定时任务。

    `check_outbox=False` 用于「该桥 token 已不存在」那条自动注销道：没有 token 就没有
    任何桥能再 ack 这些行，闸门会把会话永久钉死在删不掉的状态。摘掉身份后
    `web._pending_record_reachable` 会把它们判成不可达并销账（留 WARNING），所以这里放行
    不是丢弃，是换到那条已有的终态出口。
    """
    pending = [
        record
        for record in load_pending_outbound()
        if str(record.get("session_key") or "").strip() == session_key
    ]
    if pending and check_outbox:
        return f"outbox_pending:{len(pending)}"

    cron_service = getattr(agent, "cron_service", None)
    list_jobs = getattr(cron_service, "list_jobs", None)
    if not callable(list_jobs):
        return ""
    for job in list(list_jobs(include_disabled=False) or []):
        payload = getattr(job, "payload", None)
        if payload is None:
            continue
        if str(getattr(payload, "session_key", "") or "").strip() == session_key:
            return f"scheduled_target:{getattr(job, 'id', '') or 'unknown'}"
        if external_key and str(getattr(payload, "to", "") or "").strip() == external_key:
            return f"scheduled_target:{getattr(job, 'id', '') or 'unknown'}"
    return ""


async def _delete_single_ceo_session(
    agent,
    session_manager,
    runtime_manager,
    service,
    *,
    session_key: str,
    is_channel_session: bool,
    delete_task_records: bool,
    forget_identity: bool = False,
    background_tasks: BackgroundTasks | None = None,
) -> dict:
    registry = (
        get_external_session_registry(session_manager.workspace)
        if (forget_identity or is_channel_session)
        else None
    )
    # 破坏动作之前先问"这一会话是不是还在跑"：转录/侧车/产物都在下面几步里被删，
    # 而 `cancel_session_tasks` 排在它们之后，在飞的回合收尾时会把刚删掉的那一份写回来
    # （表现为删掉的会话带着新转录重新出现）。批量车道把这条 409 收成逐项 failed。
    if _session_is_running(runtime_manager, session_key):
        raise HTTPException(status_code=409, detail="ceo_turn_in_progress")
    entry = registry.get_by_session_key(session_key) if registry is not None else None
    # 渠道会话的「删除」按该桥的 token 条目分流：条目还在＝身份留着、卡片隐身（入站即回来）；
    # 条目没了＝再无人认领，连注册表一起注销。显式 `forget_identity` 的请求优先，按注销走。
    hides_identity = bool(
        is_channel_session and not forget_identity and channel_session_hides_on_delete(entry)
    )
    forgets_identity = bool(forget_identity or (is_channel_session and not hides_identity and entry is not None))
    identity_forgotten = False
    identity_hidden = False
    if forgets_identity:
        blocker = _identity_forget_blocker(
            agent,
            session_key=session_key,
            external_key=str(getattr(entry, "external_key", "") or ""),
            check_outbox=forget_identity,
        )
        if blocker:
            raise HTTPException(status_code=400, detail=blocker)
    heartbeat = get_web_heartbeat_service(agent)
    if heartbeat is not None:
        heartbeat.clear_session(session_key)
    # 会话真删（本地删除 / 渠道注销）清关系边与点对点信箱；渠道「清历史留身份」
    # 保留关系（同一 peer 入站即回来）。别名行永不删除，注销后同键回归拿回原别名。
    if not is_channel_session or forgets_identity:
        try:
            service.purge_session_link_data(session_key)
        except Exception:
            logger.exception('failed to purge session link data for {}', session_key)
    deleted_task_count = 0
    if delete_task_records:
        deleted_task_count = await service.delete_task_records_for_session(session_key)
    memory_manager = getattr(agent, 'memory_manager', None) if agent is not None else None
    # 复核窗口记在会话所属的作用域上：群聊缓冲在本群 manager，冲本地是空操作。
    review_manager = memory_manager
    if memory_manager is not None:
        router = getattr(agent, 'memory_scope_router', None)
        if router is not None:
            try:
                review_manager = router.review_manager_for_session(session_key)
            except Exception:
                review_manager = None
        else:
            from g3ku.runtime.memory_sync_settings import is_global_memory_isolated

            if is_global_memory_isolated(session_key):
                review_manager = None
    if review_manager is not None:
        try:
            await review_manager.enqueue_session_boundary_flush(session_key=session_key)
        except Exception:
            pass
    runtime_session = _runtime_session(runtime_manager, session_key)
    cancel_jobs = getattr(runtime_session, "cancel_tool_jobs", None) if runtime_session is not None else None
    if callable(cancel_jobs):
        try:
            await cancel_jobs(reason="session_deleted", suppress_event=True)
        except Exception:
            logger.exception("failed to cancel tool jobs for deleted session {}", session_key)
    delete_web_ceo_session_artifacts(
        session_manager=session_manager,
        session_id=session_key,
        task_service=service,
    )
    remover = getattr(runtime_manager, "remove", None)
    if callable(remover):
        remover(session_key)
    cancel = getattr(agent, "cancel_session_tasks", None)
    if callable(cancel):
        await cancel(session_key)
    if registry is not None:
        if hides_identity:
            identity_hidden = registry.set_hidden(session_key, True) is not None
        elif forgets_identity:
            identity_forgotten = registry.forget(session_key) is not None
        if identity_forgotten:
            # 会话键是 external_key 的确定性散列，注销后同键再注册会落回同一个路径，
            # 进程内的事件缓冲必须跟着退役，否则新身份能重放出上一世的回复。
            drop_session_event_hub(session_key)
    return {
        "session_id": session_key,
        "deleted": not is_channel_session,
        "cleared": is_channel_session,
        "identity_forgotten": identity_forgotten,
        "identity_hidden": identity_hidden,
        "deleted_task_count": deleted_task_count,
    }


def _task_defaults_response(session) -> dict:
    depth_limits = main_runtime_depth_limits()
    metadata = getattr(session, "metadata", None) or {}
    scope = ceo_session_task_defaults_scope(metadata) or "global"
    task_defaults = normalize_task_defaults(
        metadata.get("task_defaults") if scope == SESSION_TASK_DEFAULTS_SCOPE_SESSION else None,
        default_max_depth=depth_limits["default_max_depth"],
        hard_max_depth=depth_limits["hard_max_depth"],
    )
    return {
        "session_id": str(getattr(session, "key", "") or ""),
        "task_defaults": task_defaults,
        "main_runtime": depth_limits,
        "scope": scope,
    }


@router.get("/ceo/sessions/{session_id}/pending-interrupts")
async def get_ceo_session_pending_interrupts(session_id: str):
    if _is_channel_session_id(session_id):
        # Channel sessions are read-only archive views: no composer and no tool
        # approval ever run there, so the interrupt set is empty by construction.
        return {"ok": True, "session_id": session_id, "items": []}
    _agent, session_manager, runtime_manager, _state_store = _sessions()
    session = _assert_known_session(session_manager, session_id)
    runtime_session = _runtime_session(runtime_manager, session.key)
    runtime_state = getattr(runtime_session, "state", None)
    items = list(getattr(runtime_state, "pending_interrupts", []) or [])
    status = str(getattr(runtime_state, "status", "") or "").strip().lower()
    is_running = bool(getattr(runtime_state, "is_running", False)) or status == "running"
    if not items:
        if is_running:
            return {"ok": True, "session_id": session.key, "items": []}
        snapshot = read_paused_execution_context(session.key) or {}
        items = list(snapshot.get("interrupts") or [])
    return {"ok": True, "session_id": session.key, "items": items}


def _load_ceo_session_tool_jobs(session_id: str) -> dict[str, object]:
    _agent, session_manager, runtime_manager, state_store = _sessions()
    session_key, _is_channel = _resolve_bulk_session_key(
        session_manager,
        runtime_manager,
        state_store,
        session_id,
    )
    runtime_session = _runtime_session(runtime_manager, session_key)
    lister = getattr(runtime_session, "list_tool_jobs", None) if runtime_session is not None else None
    if callable(lister):
        items = list(lister() or [])
    else:
        # 会话不驻留时 tool job 无从取（纯内存），但 exec 后台进程在盘上，必须照常列出。
        items = owned_process_items(session_key)
    finished: list[dict[str, object]] = []
    store_getter = getattr(runtime_session, "_tool_job_store", None) if runtime_session is not None else None
    store = store_getter() if callable(store_getter) else None
    if store is not None:
        try:
            rows = store.list_tool_jobs(
                session_id=session_key,
                statuses=tuple(TOOL_JOB_TERMINAL_STATUSES),
                limit=100,
            )
        except Exception:
            logger.debug("tool job history lookup failed for {}", session_key, exc_info=True)
            rows = []
        finished = [
            {
                "job_id": str(row.get("job_id") or ""),
                "tool_name": str(row.get("tool_name") or "tool"),
                "status": str(row.get("status") or ""),
                "started_at": str(row.get("started_at") or ""),
                "finished_at": str(row.get("finished_at") or ""),
                "tool_call_id": str(row.get("tool_call_id") or ""),
            }
            for row in list(rows or [])
            if isinstance(row, dict)
        ]
    return {
        "ok": True,
        "session_id": session_key,
        "count": len(items),
        "items": items,
        "finished": finished,
    }


@router.get("/ceo/sessions/{session_id}/tool-jobs")
async def get_ceo_session_tool_jobs(session_id: str):
    # 整段读放线程池：会话目录构建、进程扫描与 tool job 行三样都是同步重活
    # （实盘并发下 5 秒级）。任何一样留在事件循环上，worker 投过来的摘要补丁就会
    # 排在接受队列里，任务胶囊跟着迟滞。
    return await asyncio.to_thread(_load_ceo_session_tool_jobs, session_id)


@router.post("/ceo/sessions/{session_id}/tool-jobs/{job_id}/stop")
async def stop_ceo_session_tool_job(session_id: str, job_id: str):
    agent, session_manager, runtime_manager, state_store = _sessions()
    session_key, _is_channel = _resolve_bulk_session_key(
        session_manager,
        runtime_manager,
        state_store,
        session_id,
    )
    normalized_job_id = str(job_id or "").strip()
    pid = parse_owned_process_job_id(normalized_job_id)
    if pid is not None:
        return await _stop_owned_process(session_key, pid, normalized_job_id, agent=agent, runtime_manager=runtime_manager)
    runtime_session = _runtime_session(runtime_manager, session_key)
    stopper = getattr(runtime_session, "stop_tool_job", None) if runtime_session is not None else None
    if not callable(stopper):
        raise HTTPException(status_code=404, detail="tool_job_not_found")
    try:
        result = await stopper(normalized_job_id)
    except ToolJobFinishedError as exc:
        raise HTTPException(status_code=409, detail="tool_job_finished") from exc
    except ToolJobNotFoundError as exc:
        raise HTTPException(status_code=404, detail="tool_job_not_found") from exc
    return {"ok": True, **dict(result or {})}


async def _stop_owned_process(
    session_key: str,
    pid: int,
    job_id: str,
    *,
    agent,
    runtime_manager,
) -> dict[str, object]:
    """停掉 exec background=true 的进程；不依赖会话是否驻留。

    进程在盘上登记（`owned_processes`），所以会话被回收后仍能停。停成功后投一条
    `tool_job` 心跳事件（`kind=process`），让模型知道服务已经不在了。
    """
    result = owned_processes.kill_owned(
        owned_processes.scope_key(session_key=session_key),
        pid,
    )
    reason = str(result.get("reason") or "")
    if reason == "not_owned":
        raise HTTPException(status_code=404, detail="tool_job_not_found")
    if reason in {"already_exited", "identity_mismatch"}:
        raise HTTPException(status_code=409, detail="tool_job_finished")
    if not result.get("ok"):
        raise HTTPException(status_code=500, detail="process_stop_failed")
    entry = result.get("entry")
    entry = dict(entry) if isinstance(entry, dict) else {}
    heartbeat = get_web_heartbeat_service(agent) if agent is not None else None
    if heartbeat is not None:
        try:
            heartbeat.enqueue_tool_job(
                build_owned_process_event_payload(
                    entry,
                    session_id=session_key,
                    finished_at=now_iso(),
                    status=TOOL_JOB_STATUS_STOPPED_BY_USER,
                    result_preview=str(result.get("log_tail") or ""),
                    stopped_by="user",
                )
            )
        except Exception:
            logger.debug("owned process stop event enqueue failed", exc_info=True)
    runtime_session = _runtime_session(runtime_manager, session_key)
    notify = getattr(runtime_session, "notify_background_items_changed", None)
    if callable(notify):
        try:
            notify()
        except Exception:
            logger.debug("owned process change notification failed", exc_info=True)
    return {"ok": True, "job_id": job_id, "status": "stopped"}


@router.post("/ceo/sessions/{session_id}/resume-interrupt")
async def resume_ceo_session_interrupt(session_id: str, payload: dict | None = Body(default=None)):
    agent, session_manager, runtime_manager, _state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    session = _assert_known_session(session_manager, session_id)
    runtime_session = _runtime_session(runtime_manager, session.key)
    if runtime_session is None:
        runtime_session = _recreate_runtime_session(runtime_manager, session)
    if runtime_session is None or not hasattr(runtime_session, "resume_frontdoor_interrupt"):
        raise HTTPException(status_code=409, detail="interrupt_resume_unavailable")
    result = await runtime_session.resume_frontdoor_interrupt(resume_value=(payload or {}).get("resume"))
    return {"ok": True, "session_id": session.key, "output": result.output, "state": runtime_session.state_dict()}


@router.get("/ceo/sessions")
async def list_ceo_sessions():
    _agent, session_manager, runtime_manager, state_store = _sessions()
    active_session_id = resolve_active_ceo_session_id(session_manager, state_store)
    # 页面加载必打本接口：目录构建卸载出事件循环（专用线程 + 短 TTL 缓存），
    # 避免冷缓存转录解析把任务大厅请求一起挂起。
    catalog = await build_ceo_session_catalog_async(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=lambda session_id: _session_is_running(runtime_manager, session_id),
    )
    return {
        "ok": True,
        "items": catalog.get("items") or [],
        "channel_groups": catalog.get("channel_groups") or [],
        "active_session_id": active_session_id,
        "active_session_family": catalog.get("active_session_family") or "local",
    }


@router.get("/ceo/overview")
async def get_ceo_overview():
    """新会话空态概览：三条互斥 token 车道 + 运行态计数。

    用量走后台增量快照（首次调用即起刷新，本请求不等待），状态计数现算。
    """
    agent, session_manager, runtime_manager, state_store = _sessions()
    active_session_id = resolve_active_ceo_session_id(session_manager, state_store)
    catalog = await build_ceo_session_catalog_async(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=lambda session_id: _session_is_running(runtime_manager, session_id),
    )
    service = getattr(agent, "main_task_service", None) if agent is not None else None
    if service is not None:
        await service.startup()
    workspace = workspace_path()
    usage = ceo_overview.request_usage_snapshot(
        workspace=workspace,
        store=getattr(service, "store", None) if service is not None else None,
    )
    status = await asyncio.to_thread(
        ceo_overview.build_overview_status,
        agent=agent,
        catalog=catalog,
        workspace=workspace,
    )
    usage["top_sessions"] = ceo_overview.attach_top_session_meta(
        usage.get("top_sessions"),
        catalog=catalog,
        session_manager=session_manager,
    )
    return {"ok": True, **usage, **status}


@router.post("/ceo/sessions")
async def create_ceo_session(payload: dict | None = Body(default=None)):
    agent, session_manager, runtime_manager, state_store = _sessions()
    body = payload or {}
    title = str(body.get("title") or "").strip() or None
    if body.get("isolate_memory") is True:
        from g3ku.runtime import memory_sync_settings
        from g3ku.runtime.api.memory_isolation import require_memory_isolation_password

        await require_memory_isolation_password(body)
        # 草稿没有会话键。先为新键落盘，再让会话目录、预检或任务看到它。
        session_id = new_web_ceo_session_id()
        memory_sync_settings.set_session_mode(session_id, memory_sync_settings.MODE_DISABLED)
        session = create_web_ceo_session(session_manager, session_id=session_id, title=title)
    else:
        session = create_web_ceo_session(session_manager, title=title)
    state_store.set_active_session_id(session.key)
    catalog = _build_catalog(session_manager, runtime_manager, active_session_id=session.key)
    # 写侧新目录写入缓存并提升代际：在途异步构建的过期结果不会覆盖它。
    store_ceo_catalog_cache(session.key, catalog)
    item = next((entry for entry in list(catalog.get("items") or []) if entry["session_id"] == session.key), None)
    _publish_ceo_sessions_snapshot(
        agent,
        session_manager,
        runtime_manager,
        state_store,
        catalog=catalog,
        active_session_id=session.key,
    )
    return {
        "ok": True,
        "item": item,
        "items": catalog.get("items") or [],
        "channel_groups": catalog.get("channel_groups") or [],
        "active_session_id": session.key,
        "active_session_family": catalog.get("active_session_family") or "local",
    }


def _link_session_exists(session_manager, registry, key: str) -> bool:
    if key.startswith('web:'):
        return bool(session_manager.has_transcript(key))
    if key.startswith('ext:'):
        return registry is not None and registry.get_by_session_key(key) is not None
    return False


def _require_link_session(session_manager, session_id: str) -> str:
    key = str(session_id or '').strip()
    registry = get_external_session_registry(session_manager.workspace)
    if not _link_session_exists(session_manager, registry, key):
        raise HTTPException(status_code=404, detail='session_missing')
    return key


def _record_link_operator_action(service, session_key: str, result: dict) -> None:
    try:
        added = [service.session_short_id(k) or k for k in result.get('added') or []]
        removed = [service.session_short_id(k) or k for k in result.get('removed') or []]
        parts = []
        if added:
            parts.append('linked session(s) ' + ', '.join(added) + ' to this session')
        if removed:
            parts.append('unlinked session(s) ' + ', '.join(removed) + ' from this session')
        if not parts:
            return
        service.record_operator_action(
            category='session_links',
            audience=AUDIENCE_FRONTDOOR,
            scope=session_scope(session_key),
            action=' and '.join(parts),
        )
    except Exception as exc:  # noqa: BLE001 - 通知不是写操作的前置条件
        logger.warning('session link operator action record failed: {}', exc)


@router.get("/ceo/sessions/{session_id}/links")
async def get_ceo_session_links(session_id: str):
    agent, session_manager, _runtime_manager, _state_store = _sessions()
    key = _require_link_session(session_manager, session_id)
    service = await _task_service(agent)
    # 弹窗每行要显示模型面用的短标识，操作员才能把记忆里的号对回具体会话。
    candidates, _truncated = session_link_policy.linkable_session_candidates(key, limit=1000)
    short_ids = {
        str(item['session_key']): service.session_short_id(str(item['session_key']))
        for item in candidates
    }
    return {
        "ok": True,
        "session_id": key,
        "linked": service.list_session_links(key),
        "short_ids": short_ids,
    }


@router.put("/ceo/sessions/{session_id}/links")
async def put_ceo_session_links(session_id: str, payload: dict = Body(...)):
    agent, session_manager, runtime_manager, state_store = _sessions()
    key = _require_link_session(session_manager, session_id)
    raw_links = (payload or {}).get('links')
    if not isinstance(raw_links, list):
        raise HTTPException(status_code=400, detail='links_list_required')
    targets: list[str] = []
    for item in raw_links:
        target = str(item or '').strip()
        if not target:
            continue
        problem = session_link_policy.session_link_problem(target, self_key=key)
        if problem:
            raise HTTPException(status_code=400, detail={'reason': problem, 'target': target})
        if target not in targets:
            targets.append(target)
    service = await _task_service(agent)
    result = service.replace_session_links(key, targets)
    if result['added'] or result['removed']:
        _record_link_operator_action(service, key, result)
        _publish_ceo_sessions_snapshot(agent, session_manager, runtime_manager, state_store)
    return {
        "ok": True,
        "session_id": key,
        "linked": service.list_session_links(key),
        "added": result['added'],
        "removed": result['removed'],
    }


def _assert_edit_fork_runtime_idle(runtime_session) -> None:
    """编辑重发/Fork 的运行态复验：有活的执行体一律 409。

    与快照侧防御型显示总开关（websocket_ceo._session_fully_stable_for_history_edit）
    同一语义；truncate 在拿锁前与锁内各调用一次（心跳可能先抢到锁）。

    判据是「有没有活的执行体」，不是「状态字段像不像空闲」：暂停、出错、空闲、已完成
    都已经停下，截断源转录是安全的；只有真在跑、等审批、压缩在途、还有待发补充时才拦。
    这里曾把 `status == "running"` 与 `paused` 一并拦掉，于是暂停/出错之后按钮虽然
    看得见，点下去仍然 409——与快照侧一起构成「暂停了却改不了刚才那句」。
    """
    if runtime_session is None:
        return
    state = getattr(runtime_session, "state", None)
    if bool(getattr(state, "is_running", False)):
        raise HTTPException(status_code=409, detail="ceo_turn_in_progress")
    if list(getattr(state, "queued_follow_up_messages", []) or []):
        raise HTTPException(status_code=409, detail="ceo_turn_in_progress")
    if list(getattr(state, "pending_interrupts", []) or []):
        raise HTTPException(status_code=409, detail="ceo_turn_in_progress")
    # 回合外的手动压缩：is_running 为假，但它正在改转录，截断会让摘要基线错位。
    compression = getattr(runtime_session, "_compression_state", None)
    if isinstance(compression, dict) and str(compression.get("status") or "").strip().lower() == "running":
        raise HTTPException(status_code=409, detail="ceo_turn_in_progress")


@router.post("/ceo/sessions/{session_id}/truncate")
async def truncate_ceo_session_history(session_id: str, payload: dict = Body(...)):
    """编辑重发第一步：把会话截断到被点击用户消息（run 首条）之前并重建连续性状态。

    只截断、不发送：前端在成功后关闭旧 WS 并重连，编辑后的消息经既有
    ``client.user_message`` 通道发送（保持单一发送管道）。任务门槛、run 资格
    与边界快照可用性由 ``web_ceo_history_edit`` 在锁内复验。
    """
    agent, session_manager, runtime_manager, state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    turn_id = str((payload or {}).get("turn_id") or "").strip()
    if not turn_id:
        raise HTTPException(status_code=400, detail="turn_id_required")
    if _is_channel_session_id(session_id):
        _raise_channel_session_readonly()
    session = _assert_known_session(session_manager, session_id)
    runtime_session = _runtime_session(runtime_manager, session.key)
    if runtime_session is None:
        # 有可恢复 sidecar 时先实例化 live 对象：拿到 turn 锁再截断，
        # 闭合"心跳在截断期间 get_or_create 并从旧 sidecar 恢复"的竞态窗口。
        runtime_session = _recreate_runtime_session(runtime_manager, session)
    _assert_edit_fork_runtime_idle(runtime_session)

    from g3ku.runtime.web_ceo_history_edit import HistoryEditError, truncate_web_ceo_session_history

    def _run_truncation() -> dict:
        try:
            return truncate_web_ceo_session_history(
                session_manager=session_manager,
                runtime_manager=runtime_manager,
                agent=agent,
                session_id=session.key,
                turn_id=turn_id,
            )
        except HistoryEditError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc

    turn_lock = getattr(runtime_session, "_turn_lock", None) if runtime_session is not None else None
    if turn_lock is not None:
        try:
            await asyncio.wait_for(turn_lock.acquire(), timeout=5.0)
        except TimeoutError as exc:
            raise HTTPException(status_code=409, detail="ceo_turn_in_progress") from exc
        try:
            _assert_edit_fork_runtime_idle(runtime_session)
            result = await asyncio.to_thread(_run_truncation)
        finally:
            turn_lock.release()
    else:
        result = await asyncio.to_thread(_run_truncation)

    active_session_id = resolve_active_ceo_session_id(session_manager, state_store)
    catalog = _build_catalog(session_manager, runtime_manager, active_session_id=active_session_id)
    store_ceo_catalog_cache(active_session_id, catalog)
    _publish_ceo_sessions_snapshot(
        agent,
        session_manager,
        runtime_manager,
        state_store,
        catalog=catalog,
        active_session_id=active_session_id,
    )
    return {
        "ok": True,
        "session_id": session.key,
        "boundary_turn_id": result.get("boundary_turn_id"),
        "removed_message_count": result.get("removed_message_count"),
        "continuity_source": result.get("continuity_source"),
        "items": catalog.get("items") or [],
        "channel_groups": catalog.get("channel_groups") or [],
        "active_session_id": active_session_id,
        "active_session_family": catalog.get("active_session_family") or "local",
    }


@router.post("/ceo/sessions/{session_id}/fork")
async def fork_ceo_session(session_id: str, payload: dict | None = Body(default=None)):
    """Fork 会话：把那条模型回复之前的前缀（含截断态连续性）复制成新会话。

    源会话零变更（只读前缀 + 不可变边界快照），源轮运行中也可执行；
    切点之后那条提问的原文与复制后的附件作为 ``fork.composer`` 返回，由前端
    预填到新会话输入框（不自动发送），并把激活会话切到新会话。
    """
    agent, session_manager, runtime_manager, state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    turn_id = str((payload or {}).get("turn_id") or "").strip()
    if not turn_id:
        raise HTTPException(status_code=400, detail="turn_id_required")
    # turn_id 指模型回复所在轮次：切点翻译成"该回复之后第一条提问之前"，
    # 该回复已是转录尾部时复制整份转录、composer 留空（判据见 reply_fork_target）。
    title = str((payload or {}).get("title") or "").strip() or None
    if _is_channel_session_id(session_id):
        _raise_channel_session_readonly()
    session = _assert_known_session(session_manager, session_id)

    from g3ku.runtime.web_ceo_history_edit import HistoryEditError, fork_web_ceo_session

    def _run_fork() -> dict:
        try:
            return fork_web_ceo_session(
                session_manager=session_manager,
                agent=agent,
                session_id=session.key,
                turn_id=turn_id,
                title=title,
            )
        except HistoryEditError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.code) from exc

    result = await asyncio.to_thread(_run_fork)
    new_session_id = str(result.get("session_id") or "").strip()
    state_store.set_active_session_id(new_session_id)
    catalog = _build_catalog(session_manager, runtime_manager, active_session_id=new_session_id)
    store_ceo_catalog_cache(new_session_id, catalog)
    item = next((entry for entry in list(catalog.get("items") or []) if entry["session_id"] == new_session_id), None)
    _publish_ceo_sessions_snapshot(
        agent,
        session_manager,
        runtime_manager,
        state_store,
        catalog=catalog,
        active_session_id=new_session_id,
    )
    return {
        "ok": True,
        "item": item,
        "items": catalog.get("items") or [],
        "channel_groups": catalog.get("channel_groups") or [],
        "active_session_id": new_session_id,
        "active_session_family": catalog.get("active_session_family") or "local",
        "fork": {
            "session_id": new_session_id,
            "source_session_id": result.get("source_session_id"),
            "copied_message_count": result.get("copied_message_count"),
            "continuity_source": result.get("continuity_source"),
            "composer": result.get("composer") or {"text": "", "uploads": []},
        },
    }


@router.post("/ceo/sessions/{session_id}/queued-follow-ups/withdraw")
async def withdraw_ceo_queued_follow_up(session_id: str, payload: dict = Body(...)):
    """撤回一条待发送补充消息：runtime 内存队列与转录 pending 行一起删。

    只处理还没被回合接走的条目。接走后的条目属转录历史，撤回它会删掉一条已回答的
    用户消息，因此返回 409 让前端给出可读提示。
    """
    agent, session_manager, runtime_manager, state_store = _sessions()
    turn_id = str((payload or {}).get("turn_id") or "").strip()
    if not turn_id:
        raise HTTPException(status_code=400, detail="turn_id_required")
    # 队列是所有会话族共有的：web 本地会话与 ext/china 渠道会话都可能在
    # queued_follow_up_messages 里挂过条目，撤回入口必须走同一套会话解析。
    session_key, runtime_session = _resolve_frontdoor_session(
        session_manager, runtime_manager, session_id, create=True
    )
    if runtime_session is None:
        # 没有 live 对象时，web 的 durable 那一半在盘上，创建后走同一个删除口；
        # 渠道会话没有可重建的运行时就不存在可撤的队列。
        raise HTTPException(status_code=409, detail="follow_up_not_queued")
    withdraw = getattr(runtime_session, "withdraw_queued_follow_up", None)
    if not callable(withdraw) or not bool(withdraw(turn_id)):
        raise HTTPException(status_code=409, detail="follow_up_not_queued")
    await _emit_runtime_state_snapshot(runtime_session)
    return {"ok": True, "session_id": session_key, "turn_id": turn_id}


def _tool_arguments_text_from_turns(turns: object, tool_call_id: str) -> str | None:
    """账本里这一次调用的入参原文；这一行不在账本里返回 None。

    行在场但入参为空是「这次调用本来就没带参数」，不是「原文没了」——回 `{}`，
    面板才不会印「已不在账本里」。
    """
    tool = find_frontdoor_turn_tool(turns, tool_call_id)
    if not tool:
        return None
    return str(tool.get("arguments_text") or "").strip() or "{}"


@router.get("/ceo/sessions/{session_id}/tool-arguments")
async def get_ceo_session_tool_arguments(session_id: str, tool_call_id: str = ""):
    """取一次工具调用的全量入参：Web 轨道上被投影裁掉的入参按这条车道回补。"""
    target = str(tool_call_id or "").strip()
    if not target:
        raise HTTPException(status_code=400, detail="tool_call_id_required")
    agent, session_manager, runtime_manager, _state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    session_key, runtime_session = _resolve_frontdoor_session(
        session_manager,
        runtime_manager,
        session_id,
        create=False,
    )
    # 落账后的原文在 turns 账本里：会话没驻留（进程重启后还没人连过）时读完成态 sidecar。
    turns = getattr(runtime_session, "_frontdoor_turns", None)
    if not turns:
        continuity = read_completed_continuity_snapshot(session_key)
        if isinstance(continuity, dict):
            turns = continuity.get("frontdoor_turns")
    arguments_text = _tool_arguments_text_from_turns(turns, target)
    if arguments_text is None:
        # 这一批工具周期还没跑完，账本里没有这一行：读会话上的在飞入参。
        live_arguments = getattr(runtime_session, "frontdoor_live_tool_arguments", None)
        arguments_text = live_arguments(target) if callable(live_arguments) else None
        if arguments_text is not None:
            arguments_text = str(arguments_text).strip() or "{}"
    if arguments_text is None:
        raise HTTPException(status_code=404, detail="tool_arguments_not_found")
    return {
        "ok": True,
        "session_id": session_key,
        "tool_call_id": target,
        "arguments_text": arguments_text,
    }


def _rename_channel_ceo_session(session_manager, session_id: str, title: str) -> str:
    """渠道会话命名：注册表存一份（记忆作用域下拉读它），转录 metadata 存一份（会话卡片读它）。"""
    key = str(session_id or "").strip()
    if not key:
        raise HTTPException(status_code=404, detail="session_not_found")
    registry = get_external_session_registry(getattr(session_manager, "workspace", None))
    entry = registry.get_by_session_key(key) if key.startswith("ext:") else None
    transcript_exists = False
    get_path = getattr(session_manager, "get_path", None)
    if callable(get_path):
        try:
            transcript_exists = bool(get_path(key).exists())
        except Exception:
            transcript_exists = False
    if entry is None and not transcript_exists:
        raise HTTPException(status_code=404, detail="session_not_found")
    if entry is not None:
        registry.update_title(key, title)
    if transcript_exists:
        session = session_manager.get_or_create(key)
        session.metadata = dict(session.metadata or {})
        session.metadata["title"] = title
        session_manager.save(session)
    return key


@router.patch("/ceo/sessions/{session_id}")
async def rename_ceo_session(session_id: str, payload: dict = Body(...)):
    agent, session_manager, runtime_manager, state_store = _sessions()
    title = str(payload.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="title_required")
    if _is_channel_session_id(session_id):
        session_key = _rename_channel_ceo_session(session_manager, session_id, title)
    else:
        session = _assert_known_session(session_manager, session_id)
        session.metadata = dict(session.metadata or {})
        session.metadata["title"] = title
        session.updated_at = datetime.now()
        session_manager.save(session)
        session_key = session.key
    active_session_id = resolve_active_ceo_session_id(session_manager, state_store)
    catalog = _build_catalog(session_manager, runtime_manager, active_session_id=active_session_id)
    store_ceo_catalog_cache(active_session_id, catalog)
    item = find_ceo_session_catalog_item(catalog, session_key)
    _publish_ceo_sessions_snapshot(
        agent,
        session_manager,
        runtime_manager,
        state_store,
        catalog=catalog,
        active_session_id=active_session_id,
    )
    return {
        "ok": True,
        "item": item,
        "items": catalog.get("items") or [],
        "channel_groups": catalog.get("channel_groups") or [],
        "active_session_id": active_session_id,
        "active_session_family": catalog.get("active_session_family") or "local",
    }


@router.get("/ceo/sessions/{session_id}/task-defaults")
async def get_ceo_session_task_defaults(session_id: str):
    if _is_channel_session_id(session_id):
        _raise_channel_session_readonly()
    _agent, session_manager, _runtime_manager, _state_store = _sessions()
    session = _assert_known_session(session_manager, session_id)
    if normalize_ceo_metadata(getattr(session, "metadata", None), session_key=session.key) != getattr(session, "metadata", None):
        session.metadata = normalize_ceo_metadata(getattr(session, "metadata", None), session_key=session.key)
        session_manager.save(session)
    return {"ok": True, **_task_defaults_response(session)}


@router.patch("/ceo/sessions/{session_id}/task-defaults")
async def update_ceo_session_task_defaults(session_id: str, payload: dict = Body(...)):
    if _is_channel_session_id(session_id):
        _raise_channel_session_readonly()
    _agent, session_manager, _runtime_manager, _state_store = _sessions()
    session = _assert_known_session(session_manager, session_id)
    depth_limits = main_runtime_depth_limits()
    normalized_metadata = normalize_ceo_metadata(getattr(session, "metadata", None), session_key=session.key)
    merged_defaults = dict(normalized_metadata.get("task_defaults") or {})
    if isinstance(payload, dict):
        merged_defaults.update({key: value for key, value in payload.items() if key in {"max_depth", "maxDepth"}})
    session.metadata = {
        **normalized_metadata,
        "task_defaults": normalize_task_defaults(
            merged_defaults,
            default_max_depth=depth_limits["default_max_depth"],
            hard_max_depth=depth_limits["hard_max_depth"],
        ),
        SESSION_TASK_DEFAULTS_SCOPE_KEY: SESSION_TASK_DEFAULTS_SCOPE_SESSION,
    }
    session.updated_at = datetime.now()
    session_manager.save(session)
    return {"ok": True, **_task_defaults_response(session)}


def _model_key_available(config, model_key: str) -> bool:
    managed = config.get_managed_model(model_key)
    return bool(managed is not None and getattr(managed, "enabled", True))


def _model_selection_response(config, session) -> dict:
    selection = ceo_session_model_selection(getattr(session, "metadata", None))
    model_key = selection["model_key"]
    chain_keys = list(selection.get("model_keys") or [])
    route_entries = list(selection.get("route_entries") or [])
    # 模型链模式没有可失效的固定项。
    pinned_available = True if not model_key else _model_key_available(config, model_key)
    # 链上已被删除或禁用的成员（组引用展开到成员逐个点名）。运行时按剩余成员继续。
    unavailable: list[str] = []
    for entry in route_entries:
        if str(entry.get("type") or "") == "load_balance":
            group_key = str(entry.get("group_key") or "").strip()
            group = config.get_load_balance_group(group_key)
            if group is None or not getattr(group, "enabled", True):
                unavailable.append(f"group:{group_key}")
                continue
            for member in getattr(group, "model_keys", []) or []:
                if not _model_key_available(config, member):
                    unavailable.append(str(member))
        else:
            member = str(entry.get("model_key") or "").strip()
            if member and not _model_key_available(config, member):
                unavailable.append(member)
    return {
        "ok": True,
        "session_id": str(getattr(session, "key", "") or ""),
        "mode": selection["mode"],
        "model_key": model_key,
        # 固定模型被删除/禁用时为 False：运行时已自动回退模型链，前端据此提示。
        "pinned_available": pinned_available,
        # 会话链：空数组表示跟随全局 CEO 角色链，非空表示这条链只作用于本会话。
        "model_keys": chain_keys,
        # 有序 route entries（含组槽位）：前端编辑/保存与运行时路由的权威形状。
        "route_entries": route_entries,
        "is_session_chain": bool(chain_keys),
        "chain_unavailable_keys": unavailable,
    }


def _live_config():
    from g3ku.config.live_runtime import get_runtime_config

    config, _revision, _changed = get_runtime_config()
    return config


def _resolve_model_selection_session(session_manager, runtime_manager, state_store, session_id: str):
    """模型模式对本地会话与渠道会话同样可设。

    渠道会话键是规范会话键（``ext:`` / ``china:``），先按会话文件直接定位；
    文件尚未落盘时回退目录解析，避免依赖目录缓存的新鲜度。
    """
    key = str(session_id or "").strip()
    if not key:
        raise HTTPException(status_code=404, detail="session_not_found")
    if key.startswith("web:"):
        return _assert_known_session(session_manager, key)
    if not _is_channel_session_id(key):
        raise HTTPException(status_code=404, detail="session_not_found")
    if session_manager.get_path(key).exists():
        return session_manager.get_or_create(key)
    resolved_session_id, _catalog = _assert_known_catalog_session(
        session_manager,
        runtime_manager,
        state_store,
        key,
    )
    return session_manager.get_or_create(resolved_session_id)


def _write_session_model_selection(session_manager, session, selection) -> None:
    if str(getattr(session, "key", "") or "").startswith("web:"):
        metadata = normalize_ceo_metadata(getattr(session, "metadata", None), session_key=session.key)
    else:
        # 渠道会话元数据由渠道侧管理：只增删本键，不做 web CEO 元数据归一化。
        metadata = dict(getattr(session, "metadata", None) or {})
    if selection["mode"] == SESSION_MODEL_SELECTION_MODE_MODEL or selection.get("model_keys"):
        metadata[SESSION_MODEL_SELECTION_KEY] = selection
    else:
        metadata.pop(SESSION_MODEL_SELECTION_KEY, None)
    session.metadata = metadata
    session.updated_at = datetime.now()
    session_manager.save(session)


@router.get("/ceo/sessions/{session_id}/model-selection")
async def get_ceo_session_model_selection(session_id: str):
    _agent, session_manager, runtime_manager, state_store = _sessions()
    session = _resolve_model_selection_session(session_manager, runtime_manager, state_store, session_id)
    return _model_selection_response(_live_config(), session)


@router.patch("/ceo/sessions/{session_id}/model-selection")
async def update_ceo_session_model_selection(session_id: str, payload: dict = Body(...)):
    _agent, session_manager, runtime_manager, state_store = _sessions()
    session = _resolve_model_selection_session(session_manager, runtime_manager, state_store, session_id)
    body = payload if isinstance(payload, dict) else {}
    requested_mode = str(body.get("mode", body.get("modelSelectionMode", "")) or "").strip().lower()
    requested_model_key = str(body.get("model_key", body.get("modelKey", "")) or "").strip()
    if requested_mode not in ("", SESSION_MODEL_SELECTION_MODE_MODEL, SESSION_MODEL_SELECTION_MODE_CHAIN):
        raise HTTPException(status_code=400, detail="invalid_model_selection_mode")
    if requested_mode == SESSION_MODEL_SELECTION_MODE_MODEL and not requested_model_key:
        raise HTTPException(status_code=400, detail="model_key_required")
    if requested_model_key and requested_mode != SESSION_MODEL_SELECTION_MODE_MODEL:
        raise HTTPException(status_code=400, detail="model_key_requires_model_mode")
    selection = normalize_model_selection(body)
    config = _live_config()
    if selection["mode"] == SESSION_MODEL_SELECTION_MODE_MODEL:
        managed = config.get_managed_model(selection["model_key"])
        if managed is None:
            raise HTTPException(status_code=404, detail="model_key_not_found")
        if not getattr(managed, "enabled", True):
            raise HTTPException(status_code=409, detail="model_key_disabled")
    else:
        # 会话链逐 entry 点名校验：静默过滤会让面板显示一条比保存时短的链。组引用展开到成员。
        for entry in selection["route_entries"]:
            if str(entry.get("type") or "") == "load_balance":
                group_key = str(entry.get("group_key") or "").strip()
                group = config.get_load_balance_group(group_key)
                if group is None:
                    raise HTTPException(
                        status_code=404,
                        detail={"code": "group_key_not_found", "group_key": group_key,
                                "message": f"负载均衡组 {group_key} 不存在，请从链里移除后再保存。"},
                    )
                members = list(getattr(group, "model_keys", []) or [])
            else:
                members = [str(entry.get("model_key") or "").strip()]
            for chain_key in members:
                if not chain_key:
                    continue
                managed = config.get_managed_model(chain_key)
                if managed is None:
                    raise HTTPException(
                        status_code=404,
                        detail={"code": "model_key_not_found", "model_key": chain_key,
                                "message": f"模型 {chain_key} 不存在，请从链里移除后再保存。"},
                    )
                if not getattr(managed, "enabled", True):
                    raise HTTPException(
                        status_code=409,
                        detail={"code": "model_key_disabled", "model_key": chain_key,
                                "message": f"模型 {chain_key} 已禁用，请从链里移除后再保存。"},
                    )
    _write_session_model_selection(session_manager, session, selection)
    return _model_selection_response(config, session)


@router.post("/ceo/sessions/{session_id}/composer-preflight")
async def estimate_ceo_session_composer_preflight(session_id: str, payload: dict | None = Body(default=None)):
    agent, session_manager, runtime_manager, _state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    # 只读预估不改写渠道侧任何东西，渠道会话同样需要常驻的上下文读数：它的输入就是
    # 该会话自己的 frontdoor 基线。
    session_key, runtime_session = _resolve_frontdoor_session(
        session_manager,
        runtime_manager,
        session_id,
        create=True,
    )
    if runtime_session is None:
        raise HTTPException(status_code=503, detail="session_runtime_unavailable")
    runner = getattr(agent, "multi_agent_runner", None)
    estimator = getattr(runner, "estimate_turn_preflight", None)
    if not callable(estimator):
        raise HTTPException(status_code=503, detail="frontdoor_preflight_unavailable")
    from g3ku.runtime.api.websocket_ceo import _normalize_client_user_messages

    user_messages = _normalize_client_user_messages(session_key, payload or {})
    item = await estimator(user_inputs=user_messages, session=runtime_session)
    return {"ok": True, "session_id": session_key, "item": item}


# ---- 手动上下文压缩 -------------------------------------------------------
#
# 与发送时的自动压缩共用同一个摘要器（见 frontdoor `_run_frontdoor_llm_token_compression`），
# 区别只在于它由浏览器长按上下文脑图标发起、跑在回合之外。因此进度不走 inflight turn
# 快照，而是 `state.compression` + 本模块的任务状态字典两条道：前者驱动会话流里的
# 实时区分线，后者供 GET 轮询取终局（completed / paused / not_needed）。

_MANUAL_COMPRESSION_TASK_ATTR = "_manual_context_compression_task"
_MANUAL_COMPRESSION_CANCELLED_REASON = "cancelled"
_MANUAL_COMPRESSION_KEYS = (
    "status",
    "source",
    "started_at",
    "finished_at",
    "reason",
    "cancel_requested",
    "pre_tokens",
    "post_tokens",
    "provider_model",
    "context_window_tokens",
    "compression_mode",
)


def _manual_compression_view(runtime_session) -> dict:
    value = getattr(runtime_session, MANUAL_COMPRESSION_STATE_ATTR, None)
    if not isinstance(value, dict):
        return {"status": "idle", "cancel_requested": False}
    return {key: value.get(key) for key in _MANUAL_COMPRESSION_KEYS if key in value}


def _set_manual_compression_state(runtime_session, **changes) -> dict:
    current = dict(getattr(runtime_session, MANUAL_COMPRESSION_STATE_ATTR, None) or {})
    current.update(changes)
    setattr(runtime_session, MANUAL_COMPRESSION_STATE_ATTR, current)
    return current


def _manual_compression_failure_text(exc: BaseException) -> str:
    """失败线上要给的那句话：原始正文优先，拿不到才退异常类型名。

    压缩失败的成因是外部报的那件事（上游拒绝、请求形状、超时），不是"操作员按了暂停"。
    这一串原样交给区分线与状态读数，运行时不替它换成任何与本因无关的判词。
    """
    text = " ".join(str(exc or "").split()).strip()
    return text or (type(exc).__name__ or "compression_failed")


async def _emit_runtime_state_snapshot(runtime_session) -> None:
    emit = getattr(runtime_session, "_emit_state_snapshot", None)
    if not callable(emit):
        return
    try:
        await emit()
    except Exception:
        pass


async def _finish_manual_compression(
    runtime_session,
    *,
    status: str,
    marker_state: str,
    stats: dict,
    reason: str,
) -> None:
    # 失败不是"会话回到空闲"：先立住队列派发保持，后面的状态快照会让浏览器重连
    # CEO WS，重连那条排水通道必须已经看到这一位，否则排队补充会在失败处自动开跑。
    if status == MANUAL_COMPRESSION_FAILED:
        hold = getattr(runtime_session, "hold_queued_follow_ups_after_compression_failure", None)
        if callable(hold):
            hold()
    if marker_state:
        # 区分线要重写整份转录，而渠道会话的 JSONL 可达数十 MB：按本仓库的会话 IO
        # 合同离开事件循环，否则一次收尾就把所有在跑的会话流一起卡住。
        await run_off_event_loop(
            lambda: runtime_session.append_context_compression_marker(
                state=marker_state,
                source="manual",
                stats=stats,
            )
        )
    setattr(
        runtime_session,
        "_compression_state",
        {"status": "", "text": "", "source": "", "needs_recheck": False},
    )
    _set_manual_compression_state(
        runtime_session,
        status=status,
        finished_at=datetime.now().isoformat(timespec="seconds"),
        reason=reason,
        **stats,
    )
    sync_continuity = getattr(runtime_session, "_sync_completed_continuity_snapshot", None)
    if callable(sync_continuity):
        try:
            sync_continuity(source_reason="finalize")
        except Exception:
            pass
    await _emit_runtime_state_snapshot(runtime_session)
    # 压缩收尾就是"会话回到空闲"的那个时刻，而队列的排水通道原本只长在请求处理里：
    # 压缩在途时受理的消息（web 候选 / 渠道排队）到这里才该发出去。谁让会话变空闲，
    # 谁在自己的收尾调用派发；它内部会再问一次 hold，重复调用与并发终局都安全。
    # 失败档例外：失败处不自动起回合，排队消息留给操作员的下一条消息或下一次压缩。
    if status != MANUAL_COMPRESSION_FAILED:
        # 接棒任务归会话持有：压缩收尾只请求一次，已有任务就合并，不在这里内联等
        # 用户补发回合跑完。
        request_dispatch = getattr(runtime_session, "request_queued_follow_up_dispatch", None)
        dispatch_queued = getattr(runtime_session, "dispatch_queued_follow_ups_if_idle", None)
        try:
            if callable(request_dispatch):
                request_dispatch(source="manual_compression_finished")
            elif callable(dispatch_queued):
                await dispatch_queued(source="manual_compression_finished")
        except Exception:
            pass


async def _execute_manual_context_compression(agent, runtime_session, *, pause_first: bool) -> None:
    runner = getattr(agent, "multi_agent_runner", None)
    if pause_first:
        # 先安全停手再压缩：pause(manual=True) 停后台工具执行、取消在途请求并 await 到
        # 落盘完成，之后基线才是稳定的。它要整份重写转录，大会话里是秒级的慢活，所以
        # 必须待在后台任务里——放在端点内就把浏览器端 10 秒的请求超时撑爆了。
        pause = getattr(runtime_session, "pause", None)
        if not callable(pause):
            await _finish_manual_compression(
                runtime_session,
                status=MANUAL_COMPRESSION_FAILED,
                marker_state="failed",
                stats={"error_text": "会话暂停入口不可用，压缩没有开始"},
                reason="session_pause_unavailable",
            )
            return
        try:
            await pause(manual=True)
        except asyncio.CancelledError:
            await _finish_manual_compression(
                runtime_session,
                status="paused",
                marker_state="",
                stats={},
                reason=_MANUAL_COMPRESSION_CANCELLED_REASON,
            )
            raise
        except Exception as exc:
            pause_failure_text = _manual_compression_failure_text(exc)
            await _finish_manual_compression(
                runtime_session,
                status=MANUAL_COMPRESSION_FAILED,
                marker_state="failed",
                stats={"error_text": pause_failure_text},
                reason=pause_failure_text,
            )
            return
    try:
        result = dict(await runner.compress_session_context(session=runtime_session))
    except asyncio.CancelledError:
        await _finish_manual_compression(
            runtime_session,
            status="paused",
            marker_state="paused",
            stats={},
            reason=_MANUAL_COMPRESSION_CANCELLED_REASON,
        )
        raise
    except Exception as exc:
        # 压缩自己失败 ≠ 操作员按了暂停。落 failed 档的区分线，正文就是外部报的那句话；
        # 页面上那句 toast 会自己消失，转录里必须留下这次真的失败过。
        failure_text = _manual_compression_failure_text(exc)
        logger.warning(
            f"Manual context compression failed "
            f"(session_key={str(getattr(getattr(runtime_session, 'state', None), 'session_key', '') or '')}): "
            f"{type(exc).__name__}: {failure_text}"
        )
        await _finish_manual_compression(
            runtime_session,
            status=MANUAL_COMPRESSION_FAILED,
            marker_state="failed",
            stats={"error_text": failure_text},
            reason=failure_text,
        )
        return
    if not result.get("applied"):
        await _finish_manual_compression(
            runtime_session,
            status="not_needed",
            marker_state="",
            stats={},
            reason=str(result.get("reason") or "not_applied"),
        )
        return
    stats = {
        key: result.get(key)
        for key in ("pre_tokens", "post_tokens", "provider_model", "context_window_tokens", "compression_mode")
    }
    # 区分线要按回合边界切分回合账本；手动压缩跑在回合外，边界就是当下的账本长度。
    stats["boundary_turn_seq"] = len(list(getattr(runtime_session, "_frontdoor_turns", []) or []))
    await _finish_manual_compression(
        runtime_session,
        status="completed",
        marker_state="completed",
        stats=stats,
        reason="",
    )
    # 手动车道产出的是 `[TOKEN_COMPACT_V2]` 全量正文重写，可复用前缀反正已经断在这里：
    # 挂一个待重印标记，让下一跳顺手把 tools[] 按当前 RBAC 重取一次（钉住期间只有压缩跳重印）。
    setattr(runtime_session, PENDING_PROVIDER_BUNDLE_RECOMMIT_ATTR, True)
    # 头部基座在这一跳更新；手动车道跑在回合外，够不到轮末那条，单独接一次。
    memory_manager = getattr(agent, "memory_manager", None)
    if memory_manager is not None:
        memory_view = _memory_view_for_session(
            agent,
            getattr(getattr(runtime_session, "state", None), "session_key", ""),
        )
        adopt_memory_snapshot(
            runtime_session,
            memory_manager=memory_manager,
            reason=MEMORY_SNAPSHOT_ADOPTION_MANUAL_COMPRESSION,
            memory_view=memory_view,
        )
        adopt_persona(
            runtime_session,
            memory_manager=memory_manager,
            reason=MEMORY_SNAPSHOT_ADOPTION_MANUAL_COMPRESSION,
            memory_view=memory_view,
        )
        notice_scope = _skill_roster_notice.session_scope_key(
            getattr(getattr(runtime_session, "state", None), "session_key", "")
        )
        if notice_scope:
            _skill_roster_notice.reset_memory_cursor(notice_scope)
            _skill_roster_notice.reset_persona_cursor(notice_scope)


@router.post("/ceo/sessions/{session_id}/compress-context")
async def compress_ceo_session_context(session_id: str):
    agent, session_manager, runtime_manager, _state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    session_key, runtime_session = _resolve_frontdoor_session(
        session_manager,
        runtime_manager,
        session_id,
        create=True,
    )
    if runtime_session is None:
        raise HTTPException(status_code=503, detail="session_runtime_unavailable")
    runner = getattr(agent, "multi_agent_runner", None)
    if not callable(getattr(runner, "compress_session_context", None)):
        raise HTTPException(status_code=503, detail="frontdoor_compression_unavailable")
    current = _manual_compression_view(runtime_session)
    if current.get("status") == MANUAL_COMPRESSION_RUNNING:
        return {"ok": True, "session_id": session_key, **current}
    # 重新发起压缩是操作员的明确动作：解除上一次失败留下的派发保持。新一轮压缩
    # 自己会占住入站闸门；成功收尾按既有规则排水，失败则重新立住保持。
    release_hold = getattr(runtime_session, "release_queued_follow_ups_after_compression_failure", None)
    if callable(release_hold):
        release_hold()
    # 会话是否正在跑要在起任务前问一次：这一步只是读内存状态，真正的停手交给任务，
    # 端点本身必须在浏览器请求超时之前返回（见 _execute_manual_context_compression）。
    pause_first = _session_is_running(runtime_manager, session_key)
    _set_manual_compression_state(
        runtime_session,
        status=MANUAL_COMPRESSION_RUNNING,
        source="manual",
        started_at=datetime.now().isoformat(timespec="seconds"),
        finished_at="",
        reason="",
        cancel_requested=False,
        pre_tokens=0,
        post_tokens=0,
    )
    setattr(
        runtime_session,
        "_compression_state",
        {"status": "running", "text": "上下文压缩中", "source": "manual_context_compression", "needs_recheck": False},
    )
    await _emit_runtime_state_snapshot(runtime_session)
    task = asyncio.create_task(
        _execute_manual_context_compression(agent, runtime_session, pause_first=pause_first)
    )
    setattr(runtime_session, _MANUAL_COMPRESSION_TASK_ATTR, task)
    return {"ok": True, "session_id": session_key, **_manual_compression_view(runtime_session)}


@router.get("/ceo/sessions/{session_id}/compress-context")
async def get_ceo_session_context_compression(session_id: str):
    agent, session_manager, runtime_manager, _state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    session_key, runtime_session = _resolve_frontdoor_session(
        session_manager,
        runtime_manager,
        session_id,
        create=False,
    )
    if runtime_session is None:
        return {"ok": True, "session_id": session_key, "status": "idle", "cancel_requested": False}
    return {"ok": True, "session_id": session_key, **_manual_compression_view(runtime_session)}


@router.post("/ceo/sessions/{session_id}/compress-context/cancel")
async def cancel_ceo_session_context_compression(session_id: str):
    agent, session_manager, runtime_manager, _state_store = _sessions()
    if agent is None:
        raise HTTPException(status_code=503, detail="no_model_configured")
    session_key, runtime_session = _resolve_frontdoor_session(
        session_manager,
        runtime_manager,
        session_id,
        create=False,
    )
    if runtime_session is None:
        raise HTTPException(status_code=409, detail="compression_not_running")
    if _manual_compression_view(runtime_session).get("status") != MANUAL_COMPRESSION_RUNNING:
        raise HTTPException(status_code=409, detail="compression_not_running")
    # 沿用自动压缩的软取消：摘要器在每个 provider 尝试后轮询该代际，命中即抛
    # CancelledError，由 _execute_manual_context_compression 落「压缩已暂停」。
    # 代际要等摘要器真正开跑才存在；在此之前请求取消只能直接掐掉任务，否则取消会静默丢失。
    generation = getattr(runtime_session, "_active_frontdoor_compression_generation", None)
    cancel = getattr(runtime_session, "_cancel_active_frontdoor_compression_generation", None)
    if generation is not None and callable(cancel):
        cancel()
    else:
        task = getattr(runtime_session, _MANUAL_COMPRESSION_TASK_ATTR, None)
        if task is None or not callable(getattr(task, "cancel", None)):
            raise HTTPException(status_code=503, detail="compression_cancel_unavailable")
        task.cancel()
    _set_manual_compression_state(runtime_session, cancel_requested=True)
    return {"ok": True, "session_id": session_key, "accepted": True, **_manual_compression_view(runtime_session)}


@router.post("/ceo/sessions/{session_id}/activate")
async def activate_ceo_session(session_id: str):
    agent, session_manager, runtime_manager, state_store = _sessions()
    requested_session_id = str(session_id or "").strip()
    if not requested_session_id:
        raise HTTPException(status_code=404, detail="session_not_found")
    # 目录构建是逐会话全量转录加载的 N+1；同步跑在事件循环上会把整个 web
    # 服务钉死数十秒（切会话卡顿的主因），统一走带 TTL 缓存的卸载路径。
    catalog = await build_ceo_session_catalog_async(
        session_manager,
        active_session_id=requested_session_id,
        is_running_resolver=lambda sid: _session_is_running(runtime_manager, sid),
        status_resolver=lambda sid: _session_status(runtime_manager, sid),
    )
    item = find_ceo_session_catalog_item(catalog, requested_session_id)
    if item is None:
        raise HTTPException(status_code=404, detail="session_not_found")
    target_id = str(item.get("session_id") or "").strip()
    if target_id and target_id != requested_session_id:
        catalog = await build_ceo_session_catalog_async(
            session_manager,
            active_session_id=target_id,
            is_running_resolver=lambda sid: _session_is_running(runtime_manager, sid),
            status_resolver=lambda sid: _session_status(runtime_manager, sid),
        )
        item = find_ceo_session_catalog_item(catalog, target_id)
    state_store.set_active_session_id(target_id)
    store_ceo_catalog_cache(target_id, catalog)
    _publish_ceo_sessions_snapshot(
        agent,
        session_manager,
        runtime_manager,
        state_store,
        catalog=catalog,
        active_session_id=target_id,
    )
    return {
        "ok": True,
        "item": item,
        "items": catalog.get("items") or [],
        "channel_groups": catalog.get("channel_groups") or [],
        "active_session_id": target_id,
        "active_session_family": catalog.get("active_session_family") or "local",
    }


@router.get('/ceo/sessions/{session_id}/delete-check')
async def get_ceo_session_delete_check(session_id: str):
    agent, session_manager, runtime_manager, state_store = _sessions()
    service = await _task_service(agent)
    if _is_channel_session_id(session_id):
        resolved_session_id, _catalog = _assert_known_catalog_session(
            session_manager,
            runtime_manager,
            state_store,
            session_id,
        )
        return _session_task_delete_payload(service, resolved_session_id)
    session = _assert_known_session(session_manager, session_id)
    return _session_task_delete_payload(service, session.key)


@router.post('/ceo/sessions/delete-check')
async def get_ceo_sessions_bulk_delete_check(payload: dict | None = Body(default=None)):
    agent, session_manager, runtime_manager, state_store = _sessions()
    service = await _task_service(agent)
    session_ids = _normalize_bulk_session_ids((payload or {}).get('session_ids'))
    items: list[dict] = []
    for session_id in session_ids:
        session_key, _is_channel_session = _resolve_bulk_session_key(
            session_manager,
            runtime_manager,
            state_store,
            session_id,
        )
        items.append(_session_task_delete_payload(service, session_key))
    return {'ok': True, **_aggregate_session_delete_payloads(items)}


@router.delete("/ceo/sessions/{session_id}")
async def delete_ceo_session(
    session_id: str,
    background_tasks: BackgroundTasks,
    payload: dict | None = Body(default=None),
):
    agent, session_manager, runtime_manager, state_store = _sessions()
    service = await _task_service(agent)
    session_key, is_channel_session = _resolve_bulk_session_key(
        session_manager,
        runtime_manager,
        state_store,
        session_id,
    )
    delete_task_records = bool((payload or {}).get('delete_task_records'))
    forget_identity = bool((payload or {}).get('forget_identity'))
    try:
        result = await _delete_single_ceo_session(
            agent,
            session_manager,
            runtime_manager,
            service,
            session_key=session_key,
            is_channel_session=is_channel_session,
            delete_task_records=delete_task_records,
            forget_identity=forget_identity,
            background_tasks=background_tasks,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    active_session_id = resolve_active_ceo_session_id(session_manager, state_store)
    state_store.set_active_session_id(active_session_id)
    catalog = _build_catalog(session_manager, runtime_manager, active_session_id=active_session_id)
    store_ceo_catalog_cache(active_session_id, catalog)
    _publish_ceo_sessions_snapshot(
        agent,
        session_manager,
        runtime_manager,
        state_store,
        catalog=catalog,
        active_session_id=active_session_id,
    )
    return {
        "ok": True,
        **result,
        "items": catalog.get("items") or [],
        "channel_groups": catalog.get("channel_groups") or [],
        "active_session_id": active_session_id,
        "active_session_family": catalog.get("active_session_family") or "local",
    }


@router.post("/ceo/sessions/bulk-delete")
async def bulk_delete_ceo_sessions(
    background_tasks: BackgroundTasks,
    payload: dict | None = Body(default=None),
):
    agent, session_manager, runtime_manager, state_store = _sessions()
    service = await _task_service(agent)
    session_ids = _normalize_bulk_session_ids((payload or {}).get('session_ids'))
    delete_task_records = bool((payload or {}).get('delete_task_records'))
    forget_identity = bool((payload or {}).get('forget_identity'))
    results: list[dict] = []
    deleted_count = 0
    failed_count = 0
    for session_id in session_ids:
        try:
            session_key, is_channel_session = _resolve_bulk_session_key(
                session_manager,
                runtime_manager,
                state_store,
                session_id,
            )
            result = await _delete_single_ceo_session(
                agent,
                session_manager,
                runtime_manager,
                service,
                session_key=session_key,
                is_channel_session=is_channel_session,
                delete_task_records=delete_task_records,
                forget_identity=forget_identity,
                background_tasks=background_tasks,
            )
            result['result'] = 'deleted' if result.get('deleted') else 'cleared'
            results.append(result)
            deleted_count += 1
        except HTTPException as exc:
            failed_count += 1
            results.append({
                'session_id': session_id,
                'result': 'failed',
                'error': str(exc.detail or 'session_delete_failed'),
                'deleted': False,
                'cleared': False,
                'deleted_task_count': 0,
            })
        except ValueError as exc:
            failed_count += 1
            results.append({
                'session_id': session_id,
                'result': 'failed',
                'error': str(exc or 'session_delete_failed').strip() or 'session_delete_failed',
                'deleted': False,
                'cleared': False,
                'deleted_task_count': 0,
            })
    active_session_id = resolve_active_ceo_session_id(session_manager, state_store)
    state_store.set_active_session_id(active_session_id)
    catalog = _build_catalog(session_manager, runtime_manager, active_session_id=active_session_id)
    store_ceo_catalog_cache(active_session_id, catalog)
    _publish_ceo_sessions_snapshot(
        agent,
        session_manager,
        runtime_manager,
        state_store,
        catalog=catalog,
        active_session_id=active_session_id,
    )
    return {
        'ok': True,
        'results': results,
        'deleted_count': deleted_count,
        'failed_count': failed_count,
        'items': catalog.get('items') or [],
        'channel_groups': catalog.get('channel_groups') or [],
        'active_session_id': active_session_id,
        'active_session_family': catalog.get('active_session_family') or 'local',
    }
