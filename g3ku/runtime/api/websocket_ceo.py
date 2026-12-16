from __future__ import annotations

import asyncio
import copy
import re
import shutil
import uuid
from datetime import datetime
from inspect import isawaitable
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import (
    APIRouter,
    File,
    HTTPException,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse
from loguru import logger

from g3ku.core.events import AgentEvent
from g3ku.core.messages import UserInputMessage
from g3ku.deployment.data_root import data_root
from g3ku.runtime.api.external_turns import get_external_turn_service
from g3ku.runtime.attachments import (
    channel_attachment_descriptors,
    guess_upload_mime_type,
    strip_channel_attachment_note,
    upload_kind,
)
from g3ku.runtime.ceo_catalog_offload import (
    build_ceo_session_catalog_async,
    build_ceo_session_catalog_cached,
    run_off_event_loop,
)
from g3ku.runtime.ceo_catalog_publish import publish_ceo_session_patch_frame
from g3ku.runtime.external_sessions import ExternalSessionEntry, get_external_session_registry
from g3ku.runtime.frontdoor.turns import (
    TOOL_INTERRUPTED_FINISH_REASON,
    TOOL_OPEN_STATUSES,
    coerce_turn_seq,
    frontdoor_turns_for_turn,
)
from g3ku.runtime.sender_stamp import (
    WEB_COMPOSER_SOURCE,
    resolve_sender_number,
    sender_display_label,
    sender_identity,
    sender_number_map,
)
from g3ku.runtime.session_agent import QUEUED_FOLLOW_UP_MANUAL_PAUSE_SOURCE
from g3ku.runtime.session_keys import (
    EXTERNAL_SESSION_KEY_PREFIX,
    is_channel_session_key,
)
from g3ku.runtime.session_trust import qq_owner_openids
from g3ku.runtime.web_ceo_sessions import (
    EXTERNAL_UPLOAD_ROOT,
    WEB_CEO_IMAGE_UPLOAD_MAX_BYTES,
    WEB_CEO_VOICE_UPLOAD_MAX_BYTES,
    WebCeoStateStore,
    ceo_session_family,
    create_web_ceo_session,
    ensure_ceo_session_metadata,
    find_ceo_session_catalog_item,
    is_internal_ceo_user_message,
    read_inflight_turn_snapshot,
    read_session_turn_token_usage,
    resolve_active_ceo_session_id,
    resolve_execution_snapshot,
    transcript_messages,
    upload_dir_for_session,
    workspace_path,
)
from g3ku.security import get_bootstrap_security_service
from g3ku.shells.web import (
    ensure_web_runtime_services,
    get_agent,
    get_runtime_manager,
    is_no_ceo_model_configured_error,
    no_ceo_model_configured_payload,
)
from g3ku.utils.helpers import safe_filename
from main.api.websocket_utils import (
    WebSocketChannelClosed,
    websocket_close,
    websocket_receive_json,
    websocket_send_json,
)
from main.protocol import build_envelope

router = APIRouter()
# 连续几帧都写不出去才认定这条 socket 已废（单帧失败通常是载荷问题，下一帧还能发）。
_SENDER_CONSECUTIVE_FAILURE_LIMIT = 3
# live 轨道补丁的合并窗口：一次工具事件就重建整份工作集（实测 100-270ms 事件循环
# CPU），一回合几十次会把帧挤到回合末尾才出得去。窗口末按当前状态重建一帧即可，
# 补丁里的 delta 始终相对最后落库的 assistant 行，丢掉中间帧不丢阶段；回合结束帧
# （final / 静默回执 / 错误）前强制冲一帧，快回合也不会丢轨道。
_CEO_TURN_PATCH_MIN_INTERVAL_S = 0.25
# 握手首帧只下发完整快照的尾部可见行；完整历史紧随其后，二者同源同序。
_CEO_SNAPSHOT_TAIL_VISIBLE_LIMIT = 80


def _resolve_sticker_markers(text: str) -> tuple[str, tuple[Path, ...]]:
    """Drop sticker markers and return the chosen images for the web lane.

    The web snapshot renders images as markdown, so the caller re-appends them
    as ``![](path)`` and lets ``rewrite_assistant_media_content`` stage them.
    """
    from g3ku.stickers import resolve_markers

    cleaned, paths = resolve_markers(text)
    return (cleaned if isinstance(cleaned, str) else text), tuple(paths or ())


def _strip_sticker_markers_for_stream(text: str) -> str:
    from g3ku.stickers import strip_markers_for_stream

    cleaned = strip_markers_for_stream(text)
    return cleaned if isinstance(cleaned, str) else text


def _render_assistant_media(session_id: str, text: Any) -> Any:
    """Resolve sticker markers and stage local media for any user-visible render.

    The live final frame, the in-flight snapshot and a replayed transcript row
    all need the same result: markers gone, images inlined through the media
    layer. Selection is deterministic in the reply text, so resolving twice (for
    the plain-text preview and again here) cannot pick two different images.
    """
    from g3ku.runtime.api.ceo_media import render_assistant_reply_media

    return render_assistant_reply_media(session_id, text)


def _reply_delta_frame(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """``ceo.reply.delta`` frame with sticker markers (complete or partial) removed.

    Split out of the socket handler so the streaming decision is testable
    without a live connection: the frame is what the platform UI renders while
    the reply is still being generated.
    """
    source = dict(payload or {})
    stream_text = _strip_sticker_markers_for_stream(str(source.get('text') or ''))
    if not stream_text:
        return None
    return {
        'turn_id': str(source.get('turn_id') or '').strip(),
        'source': str(source.get('source') or 'user').strip().lower() or 'user',
        'text': stream_text,
        'seq': int(source.get('seq') or 0),
    }
# 静默回合的历史占位文案：存量转录里仍带这一行，快照层按静默归一化后不显示到会话框。
_LEGACY_SILENT_REPLY_TEXT = "信息已静默"
# 插话归档行的占位正文：它在落入转录时代表「接管那一刻还没有正文」，不是内容本身。
# 快照读到这里必须换成空正文，否则刷新后会被当成一条正常消息，永远停在「处理中」。
_FOLLOW_UP_ARCHIVE_PLACEHOLDER_TEXTS = frozenset({"处理中...", "处理中…"})

_APPROVAL_INTERRUPT_KINDS = {
    "frontdoor_tool_approval",
    "frontdoor_tool_approval_batch",
}


def _registry(agent):
    service = getattr(agent, 'main_task_service', None)
    return getattr(service, 'registry', None) if service is not None else None


def _runtime_session(runtime_manager, session_id: str):
    getter = getattr(runtime_manager, 'get', None)
    return getter(session_id) if callable(getter) else None


def _session_can_resume_manual_pause(session) -> bool:
    if session is None or not hasattr(session, 'resume'):
        return False
    state = getattr(session, 'state', None)
    status = str(getattr(state, 'status', '') or '').strip().lower()
    pending_interrupts = list(getattr(state, 'pending_interrupts', []) or [])
    if pending_interrupts:
        return False
    if bool(getattr(state, 'paused', False)) or status == 'paused':
        return True
    snapshot_supplier = getattr(session, 'paused_execution_context_snapshot', None)
    if callable(snapshot_supplier):
        try:
            snapshot = snapshot_supplier()
        except Exception:
            snapshot = None
        return isinstance(snapshot, dict) and str(snapshot.get('status') or '').strip().lower() == 'paused'
    return False


def _session_is_running(runtime_manager, session_id: str) -> bool:
    session = _runtime_session(runtime_manager, session_id)
    if session is None:
        return False
    state = getattr(session, 'state', None)
    status = str(getattr(state, 'status', '') or '').strip().lower()
    return bool(getattr(state, 'is_running', False)) or status == 'running'


def _session_status(runtime_manager, session_id: str) -> str:
    """会话的运行档位原值；没建过运行会话（渠道归档、已回收）返回空串。"""
    session = _runtime_session(runtime_manager, session_id)
    state = getattr(session, 'state', None) if session is not None else None
    return str(getattr(state, 'status', '') or '').strip().lower()


def _approval_interrupts(items: Any) -> list[dict[str, Any]]:
    approvals: list[dict[str, Any]] = []
    for raw in list(items or []):
        if not isinstance(raw, dict):
            continue
        value = raw.get("value") if isinstance(raw.get("value"), dict) else {}
        kind = str(value.get("kind") or "").strip()
        if kind in _APPROVAL_INTERRUPT_KINDS:
            approvals.append(dict(raw))
    return approvals


def _pending_tool_approval_interrupts(
    session: Any,
    session_id: str,
    persisted_session: Any | None = None,
) -> list[dict[str, Any]]:
    _ = session_id
    state = getattr(session, "state", None)
    from_state = _approval_interrupts(getattr(state, "pending_interrupts", None))
    if from_state:
        return from_state
    status = str(getattr(state, "status", "") or "").strip().lower()
    is_running = bool(getattr(state, "is_running", False)) or status == "running"
    if is_running:
        return []
    try:
        snapshot, _snapshot_source = resolve_execution_snapshot(session, persisted_session)
    except Exception:
        snapshot = None
    if isinstance(snapshot, dict):
        from_snapshot = _approval_interrupts(snapshot.get("interrupts"))
        if from_snapshot:
            return from_snapshot
    return []


def _is_channel_session_id(session_id: str) -> bool:
    return is_channel_session_key(session_id)


def _external_entry_for_channel_input(session_id: str) -> ExternalSessionEntry | None:
    """网页可往这个渠道会话里投消息所需的注册表条目，拿不到就保持只读。

    判定不是新策略而是依赖：提交走 ``ExternalTurnService.submit``，它的必填参数就是
    这条 ``ExternalSessionEntry``（``bridge_id`` + ``external_key`` 是回复出站的路由）。
    所以 ``china:*`` 归档与未注册的 ``ext:`` 天然拿不到条目，无需额外的开关位。
    """
    if not str(session_id or "").startswith(EXTERNAL_SESSION_KEY_PREFIX):
        return None
    try:
        return get_external_session_registry().get_by_session_key(session_id)
    except Exception:
        logger.debug("external registry lookup failed for {}", session_id)
        return None


def _publish_ceo_sessions_snapshot(*, agent, transcript_store, runtime_manager, state_store) -> None:
    registry = _registry(agent)
    if registry is None or transcript_store is None:
        return
    active_session_id = resolve_active_ceo_session_id(transcript_store, state_store)
    # 同步发布路径用带缓存的构建：TTL 命中免重建，未命中才就地构建一次。
    catalog = build_ceo_session_catalog_cached(
        transcript_store,
        active_session_id=active_session_id,
        is_running_resolver=lambda session_id: _session_is_running(runtime_manager, session_id),
        status_resolver=lambda session_id: _session_status(runtime_manager, session_id),
    )
    registry.publish_global_ceo(
        build_envelope(
            channel='ceo',
            session_id=active_session_id or 'web:shared',
            seq=registry.next_ceo_seq(active_session_id or 'web:shared'),
            type='ceo.sessions.snapshot',
            data={
                'items': catalog.get('items') or [],
                'channel_groups': catalog.get('channel_groups') or [],
                'active_session_id': active_session_id,
                'active_session_family': catalog.get('active_session_family') or ceo_session_family(active_session_id),
            },
        )
    )


def _publish_ceo_session_patch(
    *,
    agent,
    transcript_store,
    runtime_manager,
    state_store,
    session_id: str,
    preview_text: str | None = None,
    message_count: int | None = None,
    is_running: bool | None = None,
) -> None:
    # 构建与广播在 `ceo_catalog_publish`：落盘车道（回合 / 心跳）也要复用同一份，
    # 否则目录补丁就又回到「只有 websocket relay 会发」的老样子。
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


_catalog_watchers: set[str] = set()
_catalog_last_running: dict[str, bool] = {}
# message_end 之后必须再补一帧：事件投递与转录落盘的先后不保证，那一帧的
# message_count / reply_seq 可能还差最后一条；收尾快照与上次同为 running=true
# 时旧去重会整帧 skip，目录就停在「差一条」上。
_catalog_dirty: dict[str, bool] = {}


def _ensure_ceo_catalog_watcher(
    *,
    agent,
    transcript_store,
    runtime_manager,
    state_store,
    session,
    session_id: str,
) -> None:
    """Keep the session catalog in sync even when no browser is attached.

    `ceo.sessions.patch` used to be published only from the websocket relay
    (`message_end` / `state_snapshot`). A browser that switches away closes its
    socket, so a background turn finishing after the switch had no relay
    subscriber and the catalog kept `is_running=true` forever; only a later
    reconnect/handshake rebuilt the row. The same gap left `message_count`
    stale, which is why the unread badge never appeared until the user clicked
    the session (and then it was already active, so the badge was zeroed).

    This watcher is attached once per session and never unsubscribed with the
    socket, so turn end always publishes the catalog patch.
    """
    key = str(session_id or '').strip()
    if not key or key in _catalog_watchers:
        return
    _catalog_watchers.add(key)

    async def _watch(event) -> None:
        try:
            event_type = str(getattr(event, 'type', '') or '')
            if event_type not in {'message_end', 'state_snapshot'}:
                return
            running = _session_is_running(runtime_manager, key)
            if event_type == 'state_snapshot':
                state = dict((getattr(event, 'payload', None) or {}).get('state') or {})
                if state:
                    running = (
                        bool(state.get('is_running'))
                        or str(state.get('status') or '').strip().lower() == 'running'
                    )
                # state snapshot 很频繁：running 位没变、且自上次发布后也没有新的
                # message_end（dirty）时整帧 skip；dirty 那一次必须放行，否则落盘
                # 后的计数/序号补不出去。
                running_flipped = _catalog_last_running.get(key) != running
                dirty = bool(_catalog_dirty.pop(key, False))
                if not running_flipped and not dirty:
                    return
                _catalog_last_running[key] = running
            else:
                # message_end：转录落盘与事件投递的先后不保证，这一帧的
                # message_count / reply_seq 可能还差最后一条。dirty 留给紧随其后
                # 的 state_snapshot，让它无条件再补一帧；这里故意不更新
                # _catalog_last_running，running 位翻转仍能按旧语义发布。
                _catalog_dirty[key] = True
            _publish_ceo_session_patch(
                agent=agent,
                transcript_store=transcript_store,
                runtime_manager=runtime_manager,
                state_store=state_store,
                session_id=key,
                is_running=running,
            )
        except Exception:
            logger.debug('ceo catalog watcher failed for %s', key, exc_info=True)

    session.subscribe(_watch)


def _session_upload_dir(session_id: str) -> Path:
    return upload_dir_for_session(session_id)


def external_upload_dir_for_session(session_id: str) -> Path:
    """The directory ``/api/v1`` writes channel attachments into.

    Containment for the read route has to mirror the writer exactly, including
    its ``workspace_path()`` root and its ``safe_filename`` session slug, or a
    legitimately stored clip would be refused.
    """
    return workspace_path() / EXTERNAL_UPLOAD_ROOT / safe_filename(str(session_id or ''))


def _serialize_upload_descriptor(path: Path, *, name: str, mime_type: str) -> dict[str, Any]:
    resolved = path.resolve()
    resolved_mime = guess_upload_mime_type(name, mime_type)
    return {
        'name': name,
        'path': str(resolved),
        'relative_path': resolved.relative_to(data_root()).as_posix(),
        'mime_type': resolved_mime,
        'size': resolved.stat().st_size,
        'kind': upload_kind(mime_type=resolved_mime, name=name),
    }


def _image_upload_too_large_error(*, name: str, size: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail={
            'code': 'image_upload_too_large',
            'name': str(name or '').strip() or 'image',
            'size_bytes': int(size or 0),
            'limit_bytes': WEB_CEO_IMAGE_UPLOAD_MAX_BYTES,
            'message': f'Image upload exceeds the 5 MiB limit: {name}',
        },
    )


def _validate_uploaded_descriptor_limits(item: dict[str, Any]) -> None:
    if str(item.get('kind') or '').strip().lower() != 'image':
        return
    size = int(item.get('size') or 0)
    if size > WEB_CEO_IMAGE_UPLOAD_MAX_BYTES:
        raise _image_upload_too_large_error(name=str(item.get('name') or 'image'), size=size)


async def _maybe_await(value: Any) -> Any:
    if isawaitable(value):
        return await value
    return value


async def _store_uploaded_file(session_id: str, upload: UploadFile) -> dict[str, Any]:
    from g3ku.stt import audio as stt_audio

    original_name = safe_filename(str(upload.filename or '').strip()) or 'upload.bin'
    mime_type = guess_upload_mime_type(original_name, getattr(upload, 'content_type', None))
    stored_name = original_name
    clip_bytes: bytes | None = None
    if upload_kind(mime_type=mime_type, name=original_name) == 'audio':
        # 语音条是给人回放的素材，PCM 没有理由留在盘上：压成 MP3（实测 8×，0.2 秒）。
        # 只读这一格：超过录音上限的音频不是语音条（是有人拿附件口丢了个大文件），
        # 不转码、按原样流式落盘，免得为一个转码决定把整文件吸进内存。
        raw = upload.file.read(WEB_CEO_VOICE_UPLOAD_MAX_BYTES + 1)
        if len(raw) <= WEB_CEO_VOICE_UPLOAD_MAX_BYTES:
            encoded = await asyncio.to_thread(stt_audio.encode_to_mp3, raw)
            if encoded:
                clip_bytes = encoded
                stored_name = f"{Path(original_name).stem or 'voice'}.mp3"
                mime_type = 'audio/mpeg'
    target_dir = _session_upload_dir(session_id)
    target_path = target_dir / f"{uuid.uuid4().hex[:12]}_{stored_name}"
    if clip_bytes is None:
        upload.file.seek(0)
        with target_path.open('wb') as handle:
            shutil.copyfileobj(upload.file, handle)
    else:
        target_path.write_bytes(clip_bytes)
    item = _serialize_upload_descriptor(target_path, name=stored_name, mime_type=mime_type)
    try:
        _validate_uploaded_descriptor_limits(item)
    except HTTPException:
        target_path.unlink(missing_ok=True)
        raise
    return item


def _resolve_uploaded_file(session_id: str, raw_path: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise HTTPException(status_code=400, detail='invalid_upload_path')
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        candidate = (workspace_path() / candidate).resolve()
    else:
        candidate = candidate.resolve()
    upload_dir = _session_upload_dir(session_id).resolve()
    output_dir = (workspace_path() / "output").resolve()
    try:
        candidate.relative_to(upload_dir)
    except ValueError:
        try:
            candidate.relative_to(output_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='upload_path_outside_session_dir') from exc
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail='uploaded_file_not_found')
    return candidate


def _normalize_uploaded_files(session_id: str, uploads_payload: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for raw in list(uploads_payload or []):
        if not isinstance(raw, dict):
            continue
        path = _resolve_uploaded_file(session_id, str(raw.get('path') or ''))
        path_key = str(path)
        if path_key in seen_paths:
            continue
        seen_paths.add(path_key)
        name = safe_filename(str(raw.get('name') or path.name).strip()) or path.name
        mime_type = guess_upload_mime_type(
            name,
            str(raw.get('mime_type') or raw.get('mimeType') or '').strip() or None,
        )
        normalized.append(_serialize_upload_descriptor(path, name=name, mime_type=mime_type))
    return normalized


def _uploaded_files_note(uploads: list[dict[str, Any]]) -> str:
    if not uploads:
        return ''
    lines = ['Uploaded attachments:']
    for item in uploads:
        kind = str(item.get('kind') or '')
        if kind == 'audio':
            # 语音条的"内容"已经是正文里的转写文本；再给一行本地路径只会让模型
            # 以为还需要去打开一个文件。
            continue
        if kind == 'image':
            lines.append(f"- image: {item['name']} (local path: {item['path']})")
        else:
            lines.append(f"- file: {item['name']} (local path: {item['path']})")
    if len(lines) == 1:
        return ''
    lines.append('You may inspect the local file paths above when helpful.')
    return "\n".join(lines)


def _model_visible_uploads(uploads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Everything except the voice clip: the clip is playback material for the
    human, and its transcription already travels in the message text."""
    return [item for item in uploads or [] if str(item.get('kind') or '') != 'audio']


def _build_user_message(text: str, uploads: list[dict[str, Any]]) -> str | UserInputMessage:
    if not uploads:
        return text

    text_value = str(text or '')
    model_uploads = _model_visible_uploads(uploads)
    note = _uploaded_files_note(model_uploads)
    merged_text = f"{text_value}\n\n{note}" if (note and text_value) else (note or text_value)
    return UserInputMessage(
        content=merged_text or note or text_value,
        attachments=[str(item['path']) for item in model_uploads],
        metadata={'web_ceo_uploads': uploads, 'web_ceo_raw_text': text_value},
    )


def _normalize_client_user_messages(session_id: str, payload: dict[str, Any]) -> list[UserInputMessage]:
    batch_payload = payload.get('messages')
    raw_entries = list(batch_payload or []) if isinstance(batch_payload, list) else [payload]
    # 渠道会话里的网页输入框恒为操作员本人：投影层据此盖 `[来源] 输入框 Master`。
    # 本地会话（web:）不写这个标记，也永远没有来源行。
    channel_session = _is_channel_session_id(session_id)
    messages: list[UserInputMessage] = []
    for raw in raw_entries:
        if not isinstance(raw, dict):
            continue
        text = str(raw.get('text') or '')
        uploads = _normalize_uploaded_files(session_id, raw.get('uploads'))
        if not text.strip() and not uploads:
            continue
        built = _build_user_message(text, uploads)
        message = built if isinstance(built, UserInputMessage) else UserInputMessage(content=str(built))
        if channel_session:
            message.metadata = {**dict(message.metadata or {}), 'external_source': WEB_COMPOSER_SOURCE}
        # 在飞快照的提问行要带上送达时刻：刷新重连后前端头部秒数才能从真正的
        # 提问时刻起算，而不是落到 `--`。转录行的时间戳仍由落盘路径自己盖
        # （`session/manager.add_message`），这里只负责快照车道。
        if not message.timestamp:
            message.timestamp = datetime.now().isoformat()
        messages.append(message)
    return messages


def _build_inflight_turn_snapshot(
    session: Any,
    session_id: str,
    persisted_session: Any | None = None,
) -> dict[str, Any] | None:
    snapshot: dict[str, Any] | None = None
    try:
        resolved_snapshot, _resolved_source = resolve_execution_snapshot(session, persisted_session)
        if isinstance(resolved_snapshot, dict):
            snapshot = resolved_snapshot
    except Exception:
        snapshot = None
    if not isinstance(snapshot, dict):
        getter = getattr(session, 'inflight_turn_snapshot', None)
        if not callable(getter):
            snapshot = read_inflight_turn_snapshot(session_id)
        else:
            snapshot = getter()
            if not isinstance(snapshot, dict):
                snapshot = read_inflight_turn_snapshot(session_id)
    if not isinstance(snapshot, dict):
        return None
    return snapshot


def _build_preserved_turn_snapshot(
    session: Any,
    session_id: str,
    persisted_session: Any | None = None,
) -> dict[str, Any] | None:
    snapshot: dict[str, Any] | None = None
    getter = getattr(session, "preserved_inflight_turn_snapshot", None)
    if callable(getter):
        try:
            snapshot = getter()
        except Exception:
            snapshot = None
    if not isinstance(snapshot, dict):
        return None
    preserved_turn_id = str(snapshot.get("turn_id") or "").strip()
    if preserved_turn_id and _assistant_turn_already_persisted(persisted_session, turn_id=preserved_turn_id):
        return None
    current_snapshot = _build_inflight_turn_snapshot(session, session_id)
    current_turn_id = str((current_snapshot or {}).get("turn_id") or "").strip()
    current_source = str((current_snapshot or {}).get("source") or "").strip().lower()
    preserved_source = str(snapshot.get("source") or "").strip().lower()
    if preserved_turn_id and current_turn_id and preserved_turn_id == current_turn_id:
        if not preserved_source or not current_source or preserved_source == current_source:
            return None
    return snapshot


def _append_tools_turn(
    turns: list[dict[str, Any]] | None,
    turn_id: str,
    tools: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """把还没进账本的工具挂成一条尾部 turn，浏览器按既有账本车道渲染。

    账本只在工具周期收尾才写 `tools[]`，在飞（以及被暂停掐掉）的工具在账本里不存在；
    另起一条空叙述的 turn 挂上去，前端既不用新增字段，也不会和收尾后落下来的那条重复
    ——那时 `inflight_tools` 已经空了。
    """
    existing = [dict(item) for item in list(turns or []) if isinstance(item, dict)]
    if not tools:
        return existing
    next_seq = 0
    for item in existing:
        try:
            next_seq = max(next_seq, int(item.get("seq") or 0))
        except (TypeError, ValueError):
            continue
    existing.append(
        {
            "seq": next_seq + 1,
            "turn_id": str(turn_id or ""),
            "text": "",
            "status": "running",
            "tools": [dict(tool) for tool in tools if isinstance(tool, dict)],
        }
    )
    return existing


def _turn_snapshot_is_live(session: Any, snapshot: dict[str, Any] | None) -> bool:
    """这份在飞快照背后还有没有活着的回合。

    只看 `status == "running"` 不够：回合结束那一刻这个字段可能留在原地，于是"没有活跃
    请求"的会话照样下发一条 `running` 的在飞快照，前端每轮都照它重画一组永不收尾的
    转圈行。判据改用会话自己的 `is_running`，再用回合号对齐——两条都不成立就是残留。
    """
    if not isinstance(snapshot, dict):
        return False
    for key in ("finished_at", "ended_at", "completed_at"):
        if str(snapshot.get(key) or "").strip():
            return False
    state = getattr(session, "_state", None)
    if state is None:
        # 拿不到会话状态（纯快照投影的场景）时按在飞处理，宁可多画一行也不误删真活的行。
        return True
    if not bool(getattr(state, "is_running", False)):
        return False
    active_turn_id = str(getattr(session, "_active_turn_id", "") or "").strip()
    snapshot_turn_id = str(snapshot.get("turn_id") or "").strip()
    if active_turn_id and snapshot_turn_id and active_turn_id != snapshot_turn_id:
        return False
    return True


def _settle_stale_inflight_turn(session: Any, snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    """残留在飞快照的出站闸门：回合已结束就把在飞工具收成终态，不留 `running` 尾巴。

    账本行在收尾时已经被落成终态（见 `session_agent` 的收尾兜底），所以在飞尾巴到了这
    一步要改成 `interrupted` 的 settled 轨迹：原样留着只会让同一批工具在每轮末尾重画成
    `running`，而连工具一起整条丢掉，会把「只有工具在飞」的那一轮（手动暂停、错误收尾）
    连同用户行从热态里抹掉。
    """
    if not isinstance(snapshot, dict):
        return None
    if _turn_snapshot_is_live(session, snapshot):
        return snapshot
    stale_tools = [
        dict(item)
        for item in list(snapshot.get("inflight_tools") or [])
        if isinstance(item, dict)
    ]
    settled = {
        **dict(snapshot),
        "status": "completed",
        "inflight_tools": [],
        "settled_inflight_tools": [
            {
                **tool,
                "status": "interrupted",
                "finish_reason": str(tool.get("finish_reason") or TOOL_INTERRUPTED_FINISH_REASON),
            }
            for tool in stale_tools
            if str(tool.get("status") or "").strip().lower() in TOOL_OPEN_STATUSES
        ]
        if stale_tools
        else [],
    }
    snapshot_turns = list(settled.get("turns") or [])
    settled_tools = list(settled.get("settled_inflight_tools") or [])
    if not snapshot_turns and not str(settled.get("assistant_text") or "").strip() and not settled_tools:
        # 连账本、正文和这批残留工具都没有：整条不下发，否则前端照样会铺出一组空壳。
        # 残留工具本身就是展示物（收进 settled 之后画成 interrupted，不是转圈行）：只按
        # 「工具都没了」判空会把「暂停/收尾时只有工具在飞」的一轮整条丢掉，前端随即清掉
        # 缓存 inflight，本轮的用户行、暂停气泡与工具轨道一起从热态消失。
        return None
    if str(snapshot.get("status") or "").strip().lower() == "paused":
        # 被暂停掐掉的那一轮还没真正收尾：状态跟着快照走，别被抹成「正常完成」。
        settled["status"] = "paused"
    return settled


def _build_live_turn_payload(
    session: Any,
    session_id: str,
    persisted_session: Any | None = None,
) -> dict[str, Any]:
    inflight_turn = _build_inflight_turn_snapshot(session, session_id, persisted_session)
    preserved_turn = _build_preserved_turn_snapshot(session, session_id, persisted_session)
    inflight_turn = _rewrite_turn_snapshot_media(session_id, inflight_turn)
    preserved_turn = _rewrite_turn_snapshot_media(session_id, preserved_turn)
    session_turns = list(getattr(session, "_frontdoor_turns", []) or [])
    for turn_snapshot in (inflight_turn, preserved_turn):
        if not isinstance(turn_snapshot, dict):
            continue
        selected = frontdoor_turns_for_turn(session_turns, turn_snapshot.get("turn_id"))
        if selected:
            turn_snapshot["turns"] = copy.deepcopy(selected)
    # 闸门夹在两步之间：账本已经挂上，工具尾巴还没拼。回合已结束就只留账本，
    # 残留在飞工具不许再被拼成一条 `running` 尾巴。
    inflight_turn = _settle_stale_inflight_turn(session, inflight_turn)
    if isinstance(inflight_turn, dict):
        settled_turn_id = str(inflight_turn.get("turn_id") or "").strip()
        settled_status = str(inflight_turn.get("status") or "").strip().lower()
        # 账本行已经落了这个回合：在飞快照再下发一遍，前端会按同一 turn_id 画第二条轨道
        # （实盘：刷新后同一轮工具画两遍，头部秒数各走各的）。暂停那一轮还没真正收尾
        # （status=paused），留着它把仍在飞的工具画完。
        if (
            settled_turn_id
            and settled_status != "paused"
            and not _turn_snapshot_is_live(session, inflight_turn)
            and _assistant_turn_already_persisted(persisted_session, turn_id=settled_turn_id)
        ):
            inflight_turn = None
    for turn_snapshot in (inflight_turn, preserved_turn):
        if not isinstance(turn_snapshot, dict):
            continue
        inflight_tools = turn_snapshot.get("inflight_tools")
        if isinstance(inflight_tools, list) and inflight_tools:
            turn_snapshot["turns"] = _append_tools_turn(
                turn_snapshot.get("turns"),
                str(turn_snapshot.get("turn_id") or ""),
                inflight_tools,
            )
    payload: dict[str, Any] = {"inflight_turn": inflight_turn}
    if preserved_turn is not None:
        payload["preserved_turn"] = preserved_turn
    # 回合外的手动压缩没有 inflight turn 可挂进度，进行中状态只存在于会话级
    # `_compression_state`。这里随快照一并下发，前端才能在「刷新后重连」这一刻就恢复区分线：
    # 快照连接里 ceo.state 与 snapshot.ceo 的到达顺序不该决定界面画不画得出来。
    compression_snapshot = getattr(session, "_compression_snapshot", None)
    if callable(compression_snapshot):
        try:
            compression = compression_snapshot()
        except Exception:
            compression = None
        if isinstance(compression, dict) and compression:
            payload["compression"] = dict(compression)
    return payload


@router.post('/ceo/uploads')
async def upload_ceo_files(
    session_id: str = Query('web:shared'),
    files: list[UploadFile] = File(...),
):
    items: list[dict[str, Any]] = []
    for upload in list(files or []):
        try:
            items.append(await _store_uploaded_file(session_id, upload))
        finally:
            await upload.close()
    if not items:
        raise HTTPException(status_code=400, detail='no_files_uploaded')
    return {'ok': True, 'session_id': session_id, 'items': items}


@router.post('/ceo/transcribe')
async def transcribe_ceo_voice(file: UploadFile = File(...)):
    """Transcribe one composer voice recording and hand the text back.

    Bytes are never stored: unlike ``/ceo/uploads`` this request leaves nothing
    on disk, because a voice note is personal data the user has not chosen to
    attach to a session. Failures come back as ``200 + error_code`` rather than
    an HTTP error -- "no speech detected" is a valid outcome the composer has
    to render, not a transport fault.
    """
    from g3ku.stt import engine as stt_engine

    data = await file.read(WEB_CEO_VOICE_UPLOAD_MAX_BYTES + 1)
    if len(data) > WEB_CEO_VOICE_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail={
                'code': 'voice_too_large',
                'size_bytes': len(data),
                'limit_bytes': WEB_CEO_VOICE_UPLOAD_MAX_BYTES,
                'message': '录音超过 2 MiB 上限，请缩短后再试。',
            },
        )
    result = await stt_engine.transcribe_bytes(
        data,
        filename=str(file.filename or 'voice'),
        mime_type=str(getattr(file, 'content_type', '') or ''),
        source='web-composer',
    )
    return result.as_dict()


# 按需下载的台账与单飞任务住在 `g3ku/stt/engine.py`：渠道语音与网页首点共用那一份状态，
# 同一台机器上并行开两个 whisper.cpp 下载只会互相抢那条 ~20 KB/s 的 GitHub 通道。


@router.get('/ceo/voice/status')
async def get_ceo_voice_status():
    """就绪矩阵 + 下载进度，一个轮询点。

    只报布尔与字节数，绝对路径留给 CLI：网页不需要知道模型装在哪儿。
    """
    from g3ku.stt import engine as stt_engine

    snap = stt_engine.status()
    return {
        'ok': True,
        'enabled': bool(snap['enabled']),
        'ready': bool(snap['ready']),
        'binary_present': bool(snap['binary_present']),
        'model_present': bool(snap['model_present']),
        'model': str(snap['model'] or ''),
        'download': stt_engine.download_plan(),
        'prepare': stt_engine.provisioning_snapshot(),
    }


@router.post('/ceo/voice/prepare')
async def start_ceo_voice_prepare():
    """把缺的 whisper.cpp 与模型下下来（单飞）。

    已经就绪或正在下都直接回当前台账，不重开第二个任务。操作员在网页上点这一次是明确
    动作，所以带 ``force``：刚失败过也立刻重试，不等渠道语音那条冷却窗。
    """
    from g3ku.stt import engine as stt_engine

    prepare = await stt_engine.request_provisioning(source='web-composer', force=True)
    return {'ok': True, **prepare}


@router.get('/ceo/external-upload-file')
async def get_ceo_external_upload_file(
    session_id: str = Query(...),
    path: str = Query(...),
    info: int = 0,
    reveal: int = 0,
):
    """Serve a file the External Agent API stored for this session.

    Channel voice clips live under ``external-uploads`` (the bridge pushes them
    through ``/api/v1`` like every other channel attachment), so a browser that
    has to *play* one needs this read lane — ``/ceo/uploads/file`` is rooted at
    the web upload directory and will not resolve it. ``info`` / ``reveal`` are
    the media viewer's header reading and open-containing-folder actions; they
    reuse this route's containment check instead of resolving paths again.
    """
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = (workspace_path() / candidate).resolve()
    else:
        candidate = candidate.resolve()
    if not str(session_id or "").strip():
        # 空 session 会让下面的 allowed 退化成 external-uploads 根目录，
        # 那等于任何会话的文件都能被任何请求读到。
        raise HTTPException(status_code=400, detail='invalid_session_id')
    allowed = external_upload_dir_for_session(session_id).resolve()
    try:
        candidate.relative_to(allowed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail='upload_path_outside_session_dir') from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail='upload_file_not_found')
    if info or reveal:
        from g3ku.runtime.api.ceo_media import media_file_info_payload, reveal_media_file

        return media_file_info_payload(candidate) if info else reveal_media_file(candidate)
    name = safe_filename(candidate.name) or candidate.name or 'attachment'
    return FileResponse(
        str(candidate),
        media_type=guess_upload_mime_type(name),
        filename=name,
        content_disposition_type='inline',
    )


@router.get('/ceo/uploads/file')
async def get_ceo_uploaded_file(
    session_id: str = Query('web:shared'),
    path: str = Query(...),
    info: int = 0,
    reveal: int = 0,
):
    candidate = _resolve_uploaded_file(session_id, path)
    if info or reveal:
        from g3ku.runtime.api.ceo_media import media_file_info_payload, reveal_media_file

        return media_file_info_payload(candidate) if info else reveal_media_file(candidate)
    name = safe_filename(candidate.name) or candidate.name or 'attachment'
    return FileResponse(
        str(candidate),
        media_type=guess_upload_mime_type(name),
        filename=name,
        content_disposition_type='inline',
    )


@router.get('/ceo/local-file')
async def get_ceo_local_file(path: str = Query(...)):
    """Inline-read a local file the user pointed at in a message.

    This is the "click a local path in chat to preview it" lane: read-only,
    regular files only, no directory listing. The path comes from the user's
    own message on a local single-user instance, so it is not treated as a
    privilege boundary; it still refuses directories and missing files so the
    front end can fall back to copying the path.
    """
    raw = str(path or '').strip()
    if not raw:
        raise HTTPException(status_code=400, detail='invalid_local_path')
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = (workspace_path() / candidate).resolve()
    else:
        candidate = candidate.resolve()
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail='local_file_not_found')
    name = safe_filename(candidate.name) or candidate.name or 'file'
    return FileResponse(
        str(candidate),
        media_type=guess_upload_mime_type(name),
        filename=name,
        content_disposition_type='inline',
    )


def _coerce_event_data(payload: dict[str, Any]) -> dict[str, Any]:
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


def _history_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    parts.append(text)
                continue
            if not isinstance(item, dict):
                continue
            text = item.get('text', item.get('content', ''))
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        return "\n".join(parts).strip()
    return str(content or '').strip()


# QQ 小表情/表情包在正文里是协议占位符（`<faceType=6,faceId="0",ext="…">`，表情包的真图
# 在同一条消息的附件里）。入站归一化归桥：`g3ku/qq_official/bridge.py::_normalize_face_markup`。
# 这里只处理**已经落盘的历史行**——转录不改写，气泡这一层把占位符隐掉。
_CHANNEL_FACE_PLACEHOLDER_RE = re.compile(r'<faceType=\d+,faceId="[^"]*"(?:,ext="[^"]*")?>')


def _strip_channel_bubble_noise(content: str, metadata: dict[str, Any]) -> str:
    """渠道用户行只显示用户原文：剥掉模型说明行与平台占位符。"""
    if not isinstance(metadata, dict):
        return content
    if not (
        metadata.get('external_attachments')
        or metadata.get('chat_type')
        or metadata.get('external_trust')
    ):
        return content
    content = strip_channel_attachment_note(content, metadata)
    if '<faceType=' not in content:
        return content
    attachments = metadata.get('external_attachments')
    has_image = isinstance(attachments, list) and any(
        isinstance(item, dict) and str(item.get('kind') or '') == 'image'
        for item in attachments
    )
    return _CHANNEL_FACE_PLACEHOLDER_RE.sub('' if has_image else '[表情]', content).strip()


def _normalize_snapshot_attachments(message: dict[str, Any], session_id: str = "") -> list[dict[str, Any]]:
    metadata = message.get('metadata') if isinstance(message.get('metadata'), dict) else {}
    uploads = metadata.get('web_ceo_uploads') if isinstance(metadata, dict) else None
    items: list[dict[str, Any]] = []
    for raw in list(uploads or []):
        if not isinstance(raw, dict):
            continue
        path = str(raw.get('path') or '').strip()
        if not path:
            continue
        name = str(raw.get('name') or Path(path).name).strip() or Path(path).name or path
        mime_type = str(raw.get('mime_type') or raw.get('mimeType') or '').strip()
        kind = str(raw.get('kind') or '').strip() or upload_kind(mime_type=mime_type, name=name)
        item = {
            'path': path,
            'name': name,
            'mime_type': mime_type,
            'kind': kind,
        }
        size = raw.get('size')
        if isinstance(size, (int, float)):
            item['size'] = int(size)
        items.append(item)
    # 渠道附件（桥经 /api/v1 推上来的）与 web 上传同形：图片画缩略图、文件画文件卡、
    # 音频走语音条。描述符与实时帧共用同一个作者，回合进行中与刷新后才是同一张脸。
    items.extend(channel_attachment_descriptors(metadata, str(session_id or '').strip()))
    if items:
        return items
    for raw in list(message.get('attachments') or []):
        path = str(raw or '').strip()
        if not path:
            continue
        name = Path(path).name or path
        mime_type = guess_upload_mime_type(name)
        items.append(
            {
                'path': path,
                'name': name,
                'mime_type': mime_type,
                'kind': upload_kind(mime_type=mime_type, name=name),
            }
        )
    return items


def _snapshot_message_transcript_state(message: dict[str, Any] | None) -> str:
    if not isinstance(message, dict):
        return ""
    metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    return str(metadata.get("_transcript_state") or "").strip().lower()


def _queued_follow_up_turn_ids(session: Any) -> set[str]:
    """当前仍在 runtime 队列里的补充消息所对应的转录 turn_id。

    快照层用它把「排队中」的 pending 用户行从历史气泡里摘掉：同一个条目已经由
    输入框上方的候选条承载，再在转录里画一遍就是同一句话两份。
    """
    state = getattr(session, "state", None)
    turn_ids: set[str] = set()
    for item in list(getattr(state, "queued_follow_up_messages", []) or []):
        metadata = getattr(item, "metadata", None)
        if not isinstance(metadata, dict):
            continue
        turn_id = str(metadata.get("_transcript_turn_id") or "").strip()
        if turn_id:
            turn_ids.add(turn_id)
    return turn_ids


def _ceo_error_event_ends_turn(event_payload: dict[str, Any] | None) -> bool:
    """这条 session ``error`` 事件是否代表「这一轮已经停了」。

    ``code == "tool_error"`` 不是：它是单次工具调用的状态回执
    （`session_agent._handle_progress` 发完就 return，回合照旧跑下一跳），而
    ``ceo.error`` 的语义是回合终结帧 —— 前端收到就 `finalizeCeoTurn`，把当前实时回合
    收尾并印一颗「运行出错」气泡。混发的形状是：工具结果里带 `ok:false`（例如
    web_fetch 抓两个 URL 有一个失败）⇒ 整段外部化信封被印成回合错误，而服务端那一轮
    还在继续，后续帧又把它重开成第二行。其余 error 事件都出自 `_run_turn` 的 catch，
    回合确实终结了，必须继续转发（否则渠道会话的实时回合等不到收尾帧）。
    """
    payload = dict(event_payload or {})
    return str(payload.get("code") or "").strip() != "tool_error"


def _ceo_error_frame_from_event(
    event_payload: dict[str, Any] | None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把 session 的 ``error`` 事件折成 ``ceo.error`` 帧的载荷。

    渠道回合没有 `_run_user_turn` 的 catch，错误只能从 session 事件转发；turn 身份
    优先取事件自带的（`turn_source` / `turn_id`），旧事件缺字段时回退到在飞快照。
    """
    payload = dict(event_payload or {})
    live_turn = snapshot if isinstance(snapshot, dict) else {}
    source = str(
        payload.get("turn_source")
        or live_turn.get("source")
        or "user"
    ).strip().lower() or "user"
    turn_id = str(
        payload.get("turn_id")
        or live_turn.get("turn_id")
        or ""
    ).strip()
    frame = {
        "code": str(payload.get("code") or "legacy_session_error"),
        "message": str(payload.get("message") or "").strip() or "unknown error",
        "source": source,
        "turn_id": turn_id,
    }
    user_messages = payload.get("user_messages")
    if not isinstance(user_messages, list):
        user_messages = live_turn.get("user_messages")
    if isinstance(user_messages, list) and user_messages:
        # 失败回合本批用户消息：前端据此退役本地在飞副本，避免服务端队列清空后
        # 「本轮结束后发送」的幽灵条目一直挂着。
        frame["user_messages"] = user_messages
    return frame


def _transcript_message_token_usage(value: Any) -> dict[str, int] | None:
    """校验 transcript 消息级持久化的轮次 token 用量（收尾时随 transcript 写入）。"""
    if not isinstance(value, dict):
        return None
    try:
        usage = {
            "input_tokens": int(value.get("input_tokens") or 0),
            "output_tokens": int(value.get("output_tokens") or 0),
            "cache_hit_tokens": int(value.get("cache_hit_tokens") or 0),
            "call_count": int(value.get("call_count") or 0),
        }
    except (TypeError, ValueError):
        return None
    if not any(usage[field] for field in ("input_tokens", "output_tokens", "cache_hit_tokens")):
        return None
    return usage


def _rewrite_turn_snapshot_media(
    session_id: str, snapshot: dict[str, Any] | None
) -> dict[str, Any] | None:
    if isinstance(snapshot, dict):
        snapshot = dict(snapshot)
        text = snapshot.get('assistant_text')
        if isinstance(text, str):
            snapshot['assistant_text'] = _render_assistant_media(session_id, text)
    return snapshot


def _session_fully_stable_for_history_edit(session: Any, turn_payload: dict[str, Any] | None) -> bool:
    """编辑重发/Fork 按钮的防御型显示总开关。

    判据是「源会话当前没有活的执行体」，而不是「状态字段长得像空闲」：暂停、出错、
    空闲、已完成都是稳定态（`is_running=False` 且没有在途中断/排队/在飞快照），
    只有真的在跑、等审批、压缩在途或还有待发补充时才整体隐藏按钮。

    这里曾把 `status == "running"` 与 `paused` 一并当成不稳定，于是暂停/出错之后
    `is_running` 早就是 False，按钮却整批消失，只能靠刷新后另一次快照才回来。
    """
    state = getattr(session, "state", None)
    if bool(getattr(state, "is_running", False)):
        return False
    if list(getattr(state, "pending_interrupts", []) or []):
        return False
    if list(getattr(state, "queued_follow_up_messages", []) or []):
        return False
    # 手动压缩跑在回合外：`is_running` 是 False，但它正在改转录，编辑重发会让它的
    # 摘要基线落在被截断的历史上。压缩在途同样不是稳定态。
    compression = getattr(session, "_compression_state", None)
    if isinstance(compression, dict) and str(compression.get("status") or "").strip().lower() == "running":
        return False
    payload = turn_payload if isinstance(turn_payload, dict) else {}
    for lane in ("inflight_turn", "preserved_turn"):
        lane_payload = payload.get(lane)
        if isinstance(lane_payload, dict) and lane_payload:
            return False
    return True


def _session_edit_fork_gates(
    session: Any,
    session_id: str,
    messages: Any,
    *,
    turn_payload: dict[str, Any] | None,
    is_channel_session: bool,
    agent: Any,
) -> tuple[dict[int, bool] | None, dict[int, bool] | None]:
    """计算快照消息级门槛，返回 ``(编辑重发门槛, Fork 门槛)``（键 = 原始转录下标）。

    两者共用同一套内容判据（任务派发 / run 首条 / 边界快照可用），差别只在运行态：
    编辑重发要改源会话转录，必须等会话没有活的执行体；Fork 是只读前缀复制、源会话
    零变更（``fork_ceo_session`` 端点本来就不查运行态），所以回合在跑、等审批、压缩在途
    都照样给资格。
    某一项为 None 表示不下发该类 flag：渠道会话两项都 None，非稳定态只 None 掉编辑项。
    """
    key = str(session_id or "").strip()
    if is_channel_session or not key.startswith("web:"):
        return None, None
    from g3ku.runtime.web_ceo_history_edit import (
        compute_edit_fork_gates,
        legacy_task_created_ats,
        session_unfinished_task_ids,
    )
    from g3ku.runtime.web_ceo_sessions import list_turn_boundary_snapshot_turn_ids

    raw_messages = list(messages or [])
    fork_gates = compute_edit_fork_gates(
        raw_messages,
        enabled=True,
        task_created_ats=legacy_task_created_ats(agent, key, raw_messages),
        available_boundary_turn_ids=list_turn_boundary_snapshot_turn_ids(key),
        unfinished_task_ids=session_unfinished_task_ids(agent, key),
    )
    if not _session_fully_stable_for_history_edit(session, turn_payload):
        return None, fork_gates
    return fork_gates, fork_gates


def _reply_fork_turn_id_set(
    raw_messages: list[Any],
    fork_gates: dict[int, bool] | None,
) -> set[str]:
    """回复行 Fork 的合格轮次集合（渠道会话等不下发时返回空集）。"""
    if not fork_gates and not raw_messages:
        return set()
    from g3ku.runtime.web_ceo_history_edit import compute_reply_fork_turn_ids

    return compute_reply_fork_turn_ids(list(raw_messages or []), fork_gates)


def _edit_fork_eligible_turn_ids(
    raw_messages: list[Any],
    gates: dict[int, bool] | None,
) -> list[str]:
    """把按转录下标编码的门槛翻成前端可匹配的 turn_id 列表。

    门槛只落在 run 首条用户消息上，因此一个合格下标对应一个 turn_id；
    旧转录里没有 turn_id 的行无法作为按钮键使用（前端按 turn_id 定位），直接跳过。
    """
    turn_ids: list[str] = []
    for index in sorted(gates or {}):
        if not gates.get(index):
            continue
        raw = raw_messages[index] if 0 <= index < len(raw_messages) else None
        turn_id = _snapshot_message_turn_id(raw if isinstance(raw, dict) else None)
        if turn_id and turn_id not in turn_ids:
            turn_ids.append(turn_id)
    return turn_ids


def _snapshot_compression_marker(metadata: Any) -> dict[str, Any]:
    """把转录里的上下文压缩区分线行翻成 UI 载荷。

    键名/取值与 session_agent.CONTEXT_COMPRESSION_MARKER_* 一致；这里用字面量是
    为避免与 session_agent 形成循环导入（同 web_ceo_sessions 里 discarded 的做法）。
    """
    if str(metadata.get("kind") or "").strip().lower() != "context_compression":
        return {}
    state = str(metadata.get("compression_state") or "").strip().lower()
    if state not in {"completed", "paused", "failed"}:
        return {}
    marker: dict[str, Any] = {
        "state": state,
        "source": str(metadata.get("source") or "").strip().lower(),
    }
    stats = metadata.get("stats")
    if isinstance(stats, dict) and stats:
        marker["stats"] = dict(stats)
    return marker


def _artifact_usage_can_cover_row(raw: Any) -> bool:
    """Whether aggregating request artifacts can supply usage for one row.

    Artifacts are keyed by the plain ``turn_id`` written when a model call
    runs. Follow-up archive rows carry a composite ``{orig}:followup:{new}``
    id and runtime-error rows never made a model call, so the scan can never
    cover either class. The predicate must stay aligned with the reading side
    (``read_session_turn_token_usage`` keys on the row's own turn_id).
    """
    if not isinstance(raw, dict):
        return False
    if str(raw.get('role') or '').strip().lower() != 'assistant':
        return False
    if isinstance(raw.get('usage'), dict):
        return False
    metadata = raw.get('metadata') if isinstance(raw.get('metadata'), dict) else {}
    turn_id = (
        str(raw.get('turn_id') or '').strip()
        or str(metadata.get('_transcript_turn_id') or '').strip()
    )
    if not turn_id:
        return False
    if turn_id.startswith('followup:') or ':followup:' in turn_id:
        return False
    if str(metadata.get('source') or '').strip().lower() == 'runtime_error':
        return False
    return True


def _build_ceo_snapshot(
    messages: list[dict[str, Any]] | None,
    *,
    inflight_turn: dict[str, Any] | None = None,
    session_id: str | None = None,
    edit_fork_gates: dict[int, bool] | None = None,
    reply_fork_turn_ids: set[str] | None = None,
    frontdoor_turns: list[dict[str, Any]] | None = None,
    queued_follow_up_turn_ids: set[str] | None = None,
    defer_artifact_usage: bool = False,
) -> list[dict[str, Any]]:
    turns_by_turn_id: dict[str, list[dict[str, Any]]] = {}
    for turn in list(frontdoor_turns or []):
        if not isinstance(turn, dict):
            continue
        turn_id_value = str(turn.get("turn_id") or "").strip()
        if turn_id_value:
            turns_by_turn_id.setdefault(turn_id_value, []).append(turn)
    inflight_payload = inflight_turn if isinstance(inflight_turn, dict) else {}
    inflight_status = str(inflight_payload.get("status") or "").strip().lower()
    hide_pending_users = inflight_status in {"running", "in_progress", "active"}
    queued_pending_turn_ids = {
        str(item or "").strip()
        for item in (queued_follow_up_turn_ids or set())
        if str(item or "").strip()
    }
    # 气泡标签只在渠道会话下发；编号与投影层同源（整份转录、首次出现顺序）。
    channel_session = bool(str(session_id or "").strip()) and is_channel_session_key(session_id)
    master_ids = qq_owner_openids() if channel_session else frozenset()
    sender_numbers = (
        sender_number_map(list(messages or []), master_ids=master_ids)
        if channel_session
        else {}
    )
    items: list[dict[str, Any]] = []
    # 按 turn_id 聚合的请求工件扫描要 glob 整个 artifact 目录并逐文件解析
    # （大会话实测 300+ 文件 / 70MB ≈ 1s+）。transcript 级 usage 自收尾起随每轮
    # 持久化：只有当存在"带 turn_id 却无 usage"的 assistant 行（旧转录）时才付
    # 这笔扫描。复合 follow-up id 与 runtime_error 行永远匹配不到工件，不触发。
    # 握手期一律传 defer_artifact_usage=True：这笔扫描只为补历史行的展示读数，
    # 却挡在第一帧之前（实测 3–17s）。缺的那部分由 _deliver_snapshot_artifact_usage
    # 在后台算完后按 turn_id 补发。
    needs_artifact_usage = not defer_artifact_usage and any(
        _artifact_usage_can_cover_row(raw) for raw in list(messages or [])
    )
    usage_by_turn = (
        read_session_turn_token_usage(session_id)
        if session_id and needs_artifact_usage
        else {}
    )
    for index, raw in enumerate(list(messages or [])):
        if not isinstance(raw, dict):
            continue
        metadata = raw.get('metadata') if isinstance(raw.get('metadata'), dict) else {}
        role = str(raw.get('role') or '').strip().lower()
        if role not in {'user', 'assistant', 'system'}:
            continue
        row_turn_id = (
            str(raw.get('turn_id') or '').strip()
            or str((metadata.get('_transcript_turn_id')) or '').strip()
        )
        # 归档行的复合 turn_id（`{原轮}:followup:{随机}`）只是转录侧身份；它承载的
        # 工具轨道仍按被归档的原轮次记账，`archived_from_turn_id` 是唯一的回查入口。
        # 不换 id 会让归档行永远挂不到 turns，刷新后连一条工具都画不出来。
        track_turn_id = row_turn_id
        if role == 'assistant' and ':followup:' in track_turn_id:
            archived_turn_id = str(metadata.get('archived_from_turn_id') or '').strip()
            if archived_turn_id:
                track_turn_id = archived_turn_id
        row_turns = copy.deepcopy(turns_by_turn_id.get(track_turn_id) or []) if track_turn_id else []
        paused_tools = [
            dict(item)
            for item in list(metadata.get('paused_tools') or [])
            if isinstance(item, dict) and str(item.get('tool_call_id') or '').strip()
        ]
        if metadata.get('ui_visible') is False:
            continue
        if is_internal_ceo_user_message(raw):
            continue
        if role == "user" and _snapshot_message_transcript_state(raw) == "pending":
            # 运行中的在飞轮由 inflight 帧承载本轮用户行；排队中的补充由输入区
            # 上方的候选条承载。两种情况下都不能再从平铺转录里画一颗历史气泡。
            if hide_pending_users or (row_turn_id and row_turn_id in queued_pending_turn_ids):
                continue
        content = _history_text(raw.get('content'))
        if role == 'user':
            content = _strip_channel_bubble_noise(content, metadata)
            raw_text = metadata.get('web_ceo_raw_text')
            if isinstance(raw_text, str) and isinstance(metadata.get('web_ceo_uploads'), list):
                content = raw_text
        if role == 'assistant' and session_id:
            content = _render_assistant_media(session_id, content)
        is_follow_up_archive_row = (
            role == 'assistant'
            and str(metadata.get('source') or '').strip().lower() == 'follow_up_archive'
        )
        archive_placeholder_restored = bool(
            is_follow_up_archive_row and content.strip() in _FOLLOW_UP_ARCHIVE_PLACEHOLDER_TEXTS
        )
        if archive_placeholder_restored:
            # 占位文案不是内容：读时还原成空正文，再由 follow_up_interrupt 交给前端
            # 画成「正常结束、无最终正文」。存量转录里的同款行也一并按这条修好。
            content = ''
        attachments = _normalize_snapshot_attachments(raw, session_id) if role == 'user' else []
        compression = (
            dict(raw.get('compression'))
            if role == 'assistant' and isinstance(raw.get('compression'), dict)
            else {}
        )
        # 只有思考读数、正文为空的行也要出帧：那一行本身就是要显示的进度。
        thinking = (
            dict(raw.get('thinking'))
            if role == 'assistant' and isinstance(raw.get('thinking'), dict)
            else {}
        )
        if (
            not content
            and not attachments
            and not row_turns
            and not paused_tools
            and not compression
            and not thinking
            and not archive_placeholder_restored
        ):
            continue
        item = {'role': role, 'content': content}
        if role == 'assistant':
            status = str(raw.get('status') or '').strip().lower()
            if status:
                item['status'] = status
            # 静默回合的空 assistant 行只为承载 turns；没有 turns 就没有可展示的内容，
            # 整行跳过，避免前端渲染出一个空气泡。旧转录里的占位文案同样按静默处理。
            if metadata.get('follow_up_interrupt') is True:
                # 被补充消息接管的一轮走静默投递闸门，但呈现是"正常结束、无最终正文"：
                # 前端据此跳过静默折叠行，把工具轨道与中途文本照常留下。
                item['follow_up_interrupt'] = True
            elif is_follow_up_archive_row and not content.strip():
                # 占位正文被还原成空正文的归档行：同一呈现契约，避免画出空气泡。
                item['follow_up_interrupt'] = True
            if metadata.get('silent_reply') is True or content == _LEGACY_SILENT_REPLY_TEXT:
                # 保留正文：它是折叠行「展开」要显示的内容，也是模型下一轮的痕迹。
                # 空正文且无 turns 的行由上方的空行过滤统一跳过。
                item['silent_reply'] = True
                silent_reason = str(metadata.get('silent_reason') or '').strip()
                if silent_reason:
                    item['silent_reason'] = silent_reason
                if content == _LEGACY_SILENT_REPLY_TEXT:
                    item['content'] = ''
        turn_id = row_turn_id
        if turn_id:
            item['turn_id'] = turn_id
            if role == 'assistant' and (row_turns or paused_tools):
                # 手动暂停掐掉的工具停在归档行的 metadata 上：它们永远不会走完工具周期，
                # 也就永远不会进账本，这一行是它们唯一的落点。
                item['turns'] = (
                    _append_tools_turn(row_turns, track_turn_id or turn_id, paused_tools)
                    if paused_tools
                    else row_turns
                )
        if role == 'user':
            if edit_fork_gates and edit_fork_gates.get(index):
                item['can_edit_fork'] = True
            if channel_session:
                sender_id, _sender_name = sender_identity(metadata)
                sender_label = sender_display_label(
                    metadata,
                    number=resolve_sender_number(sender_id, sender_numbers) if sender_id else None,
                    master_ids=master_ids,
                )
                if sender_label:
                    item['sender_label'] = sender_label
                    if sender_id:
                        item['sender_id'] = sender_id
        elif role == 'assistant' and turn_id and reply_fork_turn_ids and turn_id in reply_fork_turn_ids:
            # Fork 只在回复行下发这一颗：turn_id 在提问行与它的回复行上是同一个值，
            # 所以资格必须落在 assistant 侧（判据见 compute_reply_fork_turn_ids），
            # 提问行的 fork 内容门槛只作为反推这份集合的输入，不单独成一个 flag。
            item['can_fork_reply'] = True
        if role == 'assistant' and any(
            str(task_id or '').startswith('task:')
            for task_id in list(metadata.get('task_ids') or [])
        ):
            item['task_dispatched'] = True
        timestamp = raw.get('timestamp')
        if isinstance(timestamp, str) and timestamp.strip():
            item['timestamp'] = timestamp.strip()
        if attachments:
            item['attachments'] = attachments
        if compression:
            item['compression'] = compression
        if role == 'assistant':
            # transcript 级 usage 优先（收尾时持久化，不随请求工件修剪丢失），
            # 旧 transcript 无该字段时回退按 turn_id 聚合的工件用量。
            transcript_usage = _transcript_message_token_usage(raw.get('usage'))
            turn_usage = transcript_usage or (usage_by_turn.get(track_turn_id) if track_turn_id else None)
            if turn_usage:
                item['usage'] = turn_usage
            # 历史行的「思考 Ns · ~N tok」就地从转录读数出，不依赖任何请求工件；
            # 只读行不带展开能力（思考全文从不落盘）。
            if thinking:
                item['thinking'] = thinking
        marker = _snapshot_compression_marker(metadata)
        if marker:
            item['compression_marker'] = marker
        items.append(item)
    return _order_follow_up_interrupt_rows(items)


async def _deliver_snapshot_artifact_usage(
    session_id: str,
    messages: list[dict[str, Any]] | None,
    push: Callable[[dict[str, Any]], Awaitable[None]],
) -> dict[str, dict[str, Any]]:
    """把请求工件聚合出的历史用量补成一帧独立载荷，不挡首帧。

    握手期不再为历史行的 token 用量扫整个请求工件目录：那笔扫描在大会话上实测
    3–17 秒，而它只为给缺 transcript 级 usage 的旧行补一个展示读数。首帧先不带这份
    读数，扫描放后台线程（不进 CEO 单线程 IO 执行器，否则会把下一次切换的目录/转录
    工作一起排队）完成后按 turn_id 补发。只带本次快照里真正缺 usage 的 assistant 行
    用到的 turn_id，全空则不发帧。
    """
    pending_turn_ids = {
        str(item.get("turn_id") or "").strip()
        for item in list(messages or [])
        if isinstance(item, dict)
        and str(item.get("role") or "").strip().lower() == "assistant"
        and str(item.get("turn_id") or "").strip()
        and not isinstance(item.get("usage"), dict)
    }
    if not pending_turn_ids:
        return {}
    try:
        usage_by_turn = await asyncio.to_thread(read_session_turn_token_usage, session_id)
    except Exception:
        logger.exception("CEO snapshot artifact usage aggregation failed for {}", session_id)
        return {}
    payload = {
        turn_id: usage_by_turn[turn_id]
        for turn_id in sorted(pending_turn_ids)
        if isinstance((usage_by_turn or {}).get(turn_id), dict)
    }
    if not payload:
        return {}
    await push({"usage": payload})
    return payload


def _snapshot_item_timestamp(item: dict[str, Any]) -> datetime | None:
    text = str(item.get("timestamp") or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _repair_displaced_anchorless_assistant_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把被后续回合收尾竖插挤到回复之后的 assistant 行挪回打断它的用户行之前。

    没有自身用户行的回合（唤醒/心跳/cron 注入）在快照里只有助手行。它被打断或收尾时
    排在排队补充的用户行之前（写侧落位），但存量转录里可能被后续回合的收尾归位越过，
    界面就会把上一轮的打断块画到新回合的最终回复后面。判据同时要求：该行没有同
    turn_id 的其它可见行、紧邻前面的用户行之后已有该回合的助手行、且那些助手行的
    时间晚于这一行的完成时间。任一不成立就保持原位，避免把旧行顶到最新位置。
    """
    if len(items) < 3:
        return items
    turn_id_counts: dict[str, int] = {}
    for item in items:
        turn_id = str(item.get("turn_id") or "").strip()
        if turn_id:
            turn_id_counts[turn_id] = turn_id_counts.get(turn_id, 0) + 1
    displaced_ids: set[int] = set()
    moved_before_ids: dict[int, list[dict[str, Any]]] = {}
    for index, item in enumerate(items):
        if item.get("role") != "assistant":
            continue
        turn_id = str(item.get("turn_id") or "").strip()
        if not turn_id or turn_id_counts.get(turn_id, 0) != 1:
            continue
        item_time = _snapshot_item_timestamp(item)
        if item_time is None:
            continue
        anchor_index = -1
        for cursor in range(index - 1, -1, -1):
            candidate = items[cursor]
            if candidate.get("role") == "user" and str(candidate.get("turn_id") or "").strip():
                anchor_index = cursor
                break
        if anchor_index < 0:
            continue
        anchor_turn_id = str(items[anchor_index].get("turn_id") or "").strip()
        reply_times: list[datetime] = []
        for between in items[anchor_index + 1:index]:
            if between.get("role") != "assistant":
                continue
            if str(between.get("turn_id") or "").strip() != anchor_turn_id:
                continue
            parsed = _snapshot_item_timestamp(between)
            if parsed is not None:
                reply_times.append(parsed)
        if not reply_times or not any(item_time < reply_time for reply_time in reply_times):
            continue
        displaced_ids.add(id(item))
        moved_before_ids.setdefault(id(items[anchor_index]), []).append(item)
    if not displaced_ids:
        return items
    rebuilt: list[dict[str, Any]] = []
    for item in items:
        if id(item) in displaced_ids:
            continue
        for moved in moved_before_ids.get(id(item), []):
            rebuilt.append(moved)
        rebuilt.append(item)
    return rebuilt


def _order_follow_up_interrupt_rows(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把"被补充消息打断"的 assistant 行放回它所属回合的末尾。

    补充消息入队时就落 pending 用户行，而被打断的那一轮要到工具批次跑完才收尾落
    assistant 行，转录的写入顺序因此是 [提问, 补充, 被打断的回复]。界面按行序重放
    会把中途消息顶到上一轮上面，逻辑顺序应按回合归属算：这条回复紧跟在它自己回合
    的最后一行之后、在补充消息之前。没有打断行的快照原样返回。

    回合的提问行不可见时（唤醒/心跳/cron 注入的 ui_visible=false 用户行）快照里没有
    可用的锚点：这一行保持转录原位，不能追加到 feed 尾部——那会把几天前的旧回合顶到
    最新位置，且每条快照都重放一次。存量转录里被后续回合收尾归位越过的无锚行，投影
    按完成时间与后续回复的相对顺序挪回打断它的可见用户行之前。
    """
    items = _repair_displaced_anchorless_assistant_rows(items)
    interrupt_ids = {
        id(item)
        for item in items
        if item.get("role") == "assistant"
        and item.get("follow_up_interrupt") is True
        and str(item.get("turn_id") or "").strip()
    }
    if not interrupt_ids:
        return items
    anchor_turn_ids = {
        str(item.get("turn_id") or "").strip()
        for item in items
        if id(item) not in interrupt_ids and str(item.get("turn_id") or "").strip()
    }
    rebuilt: list[dict[str, Any]] = []
    anchored: list[dict[str, Any]] = []
    for item in items:
        if id(item) not in interrupt_ids:
            rebuilt.append(item)
            continue
        if str(item.get("turn_id") or "").strip() in anchor_turn_ids:
            anchored.append(item)
        else:
            rebuilt.append(item)
    # 锚点必然在 rebuilt 里；搜索含已插入的锚定行，同一回合多条时按转录先后接在彼此后面。
    for item in anchored:
        turn_id = str(item.get("turn_id") or "").strip()
        anchor = -1
        for index, other in enumerate(rebuilt):
            if str(other.get("turn_id") or "").strip() == turn_id:
                anchor = index
        rebuilt.insert(anchor + 1, item)
    return rebuilt


def _snapshot_message_turn_id(message: dict[str, Any] | None) -> str:
    if not isinstance(message, dict):
        return ""
    direct = str(message.get("turn_id") or "").strip()
    if direct:
        return direct
    metadata = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
    return str(metadata.get("_transcript_turn_id") or "").strip()


def _assistant_turn_already_persisted(persisted_session: Any | None, *, turn_id: str) -> bool:
    normalized_turn_id = str(turn_id or "").strip()
    if not normalized_turn_id:
        return False
    persisted_messages = getattr(persisted_session, "messages", None)
    for raw in reversed(list(persisted_messages or [])):
        if not isinstance(raw, dict):
            continue
        if str(raw.get("role") or "").strip().lower() != "assistant":
            continue
        if _snapshot_message_turn_id(raw) != normalized_turn_id:
            continue
        return True
    return False


def _should_forward_tool_event(*, session_id: str, event: AgentEvent) -> bool:
    _ = session_id
    if event.type not in {'tool_execution_start', 'tool_execution_update', 'tool_execution_end'}:
        return False
    payload = event.payload if isinstance(event.payload, dict) else {}
    data = _coerce_event_data(payload)
    parent_session_id = str(data.get('parent_session_id') or '').strip()
    current_session_id = str(data.get('current_session_id') or '').strip()
    return not parent_session_id and not current_session_id


def _serialize_tool_event(event: AgentEvent) -> dict[str, Any] | None:
    payload = event.payload if isinstance(event.payload, dict) else {}
    data = _coerce_event_data(payload)
    tool_name = str(payload.get('tool_name') or 'tool').strip() or 'tool'
    text = str(
        payload.get('text')
        or data.get('text')
        or data.get('output_text')
        or data.get('output_preview_text')
        or ''
    ).strip()
    is_error = bool(payload.get('is_error'))
    source = str(payload.get('source') or data.get('source') or '').strip().lower() or 'user'
    if event.type == 'tool_execution_start':
        status = 'running'
        is_update = False
    elif event.type == 'tool_execution_update':
        status = 'running'
        is_update = True
    elif event.type == 'tool_execution_end':
        # 交棒成后台作业的那一跳不是成功也不是失败：前端要画时钟 + 「后台运行」，
        # 真终态由作业收尾时的 `ceo.tool_jobs` 帧另行送到。
        if bool(payload.get('background_handoff')):
            status = 'background'
        else:
            status = 'error' if is_error else 'success'
        is_update = False
    else:
        return None
    # 模型轮号：前端按它把同一次模型轮的 chip 收进同一条条带。判据与发帧侧同一个
    # `coerce_turn_seq`（只有正整数才算号），漏掉这一格前端读到的就是 undefined。
    turn_seq = coerce_turn_seq(data.get('turn_seq', payload.get('turn_seq')))
    return {
        'status': status,
        'tool_name': tool_name or str(data.get('tool_name') or 'tool').strip() or 'tool',
        'text': text,
        'output_text': str(data.get('output_text') or '').strip(),
        'output_preview_text': str(data.get('output_preview_text') or '').strip(),
        'arguments_text': str(data.get('arguments_text') or '').strip(),
        'arguments_path': str(data.get('arguments_path') or '').strip(),
        'timestamp': event.timestamp,
        'tool_call_id': str(payload.get('tool_call_id') or data.get('tool_call_id') or ''),
        'is_error': is_error,
        'is_update': is_update,
        'kind': str(payload.get('kind') or '').strip(),
        'source': source,
        **({'turn_seq': turn_seq} if turn_seq else {}),
        # exec 的一句话动机：实时工具行带 purpose 时标题只画这一句。只有开跑帧带它，
        # 收尾帧不带，前端把它记在行上，别在收尾时把标题擦回光工具名。
        **(
            {'tool_purpose': str(data.get('tool_purpose') or '').strip()}
            if str(data.get('tool_purpose') or '').strip()
            else {}
        ),
        # 冲动投递那一跳没有执行工具：前端据此弹"已加载工具"并跳过工具行。
        **(
            {'contract_delivery': str(data.get('contract_delivery') or '').strip()}
            if str(data.get('contract_delivery') or '').strip()
            else {}
        ),
    }


def _should_forward_message_end(payload: dict[str, Any] | None) -> bool:
    data = payload if isinstance(payload, dict) else {}
    if str(data.get("role") or "").strip().lower() != "assistant":
        return False
    if bool(data.get("silent_reply")):
        return False
    return bool(str(data.get("text") or "").strip())


@router.websocket('/ws/ceo')
async def ceo_websocket(websocket: WebSocket):
    await websocket.accept()
    if not get_bootstrap_security_service().is_unlocked():
        await websocket_send_json(
            websocket,
            build_envelope(channel='ceo', session_id='web:shared', type='error', data={'code': 'project_locked'}),
        )
        await websocket_close(websocket, code=4423)
        return
    try:
        agent = get_agent()
    except Exception as exc:
        if not is_no_ceo_model_configured_error(exc):
            raise
        await websocket_send_json(
            websocket,
            build_envelope(
                channel='ceo',
                session_id='web:shared',
                type='error',
                data=no_ceo_model_configured_payload(),
            ),
        )
        await websocket_close(websocket, code=4503)
        return
    runtime_manager = get_runtime_manager(agent)
    transcript_store = getattr(agent, 'sessions', None)
    if transcript_store is None:
        try:
            await websocket_send_json(
                websocket,
                build_envelope(channel='ceo', session_id='web:shared', type='error', data={'code': 'session_manager_unavailable'}),
            )
            await websocket_close(websocket, code=4503)
        except WebSocketChannelClosed:
            return
        return
    state_store = WebCeoStateStore(workspace_path())
    requested_session_id = str(websocket.query_params.get('session_id') or '').strip()
    # 目录构建要遍历全部会话转录（冷缓存时可达数十秒），必须卸载出事件
    # 循环，否则一次 /ws/ceo 重连就会把任务大厅的列表/心跳请求全部挂起。
    initial_catalog = await build_ceo_session_catalog_async(
        transcript_store,
        active_session_id=requested_session_id,
        is_running_resolver=lambda key: _session_is_running(runtime_manager, key),
        status_resolver=lambda key: _session_status(runtime_manager, key),
    )
    requested_item = find_ceo_session_catalog_item(initial_catalog, requested_session_id) if requested_session_id else None
    fallback_session_id = ''
    if requested_item is not None:
        session_id = str(requested_item.get('session_id') or requested_session_id).strip()
    elif requested_session_id:
        if str(requested_session_id or '').strip().startswith('web:'):
            if list(initial_catalog.get('items') or []):
                fallback_session_id = resolve_active_ceo_session_id(transcript_store, state_store)
                session_id = fallback_session_id
            else:
                create_web_ceo_session(transcript_store, session_id=requested_session_id)
                session_id = requested_session_id
        else:
            try:
                await websocket_send_json(
                    websocket,
                    build_envelope(channel='ceo', session_id=requested_session_id, type='error', data={'code': 'session_not_found'}),
                )
                await websocket_close(websocket, code=4404)
            except WebSocketChannelClosed:
                return
            return
    else:
        fallback_session_id = resolve_active_ceo_session_id(transcript_store, state_store)
        session_id = fallback_session_id
    session_path = transcript_store.get_path(session_id)
    is_channel_session = _is_channel_session_id(session_id)
    # 在连接期解析一次：注册表条目决定了本 socket 能否输入，socket 生命周期内不必再查。
    external_entry = _external_entry_for_channel_input(session_id) if is_channel_session else None

    def _load_persisted_session():
        # get_or_create 冷缓存时逐行解析整份转录（渠道会话可达数十 MB），
        # 与目录构建一样必须在工作线程执行。
        if is_channel_session:
            return transcript_store.get_or_create(session_id) if session_path.exists() else None
        persisted = (
            create_web_ceo_session(transcript_store, session_id=session_id)
            if not session_path.exists()
            else transcript_store.get_or_create(session_id)
        )
        if ensure_ceo_session_metadata(persisted):
            transcript_store.save(persisted)
        return persisted

    persisted_session = await run_off_event_loop(_load_persisted_session)
    state_store.set_active_session_id(session_id)
    memory_scope = dict(((getattr(persisted_session, 'metadata', None) or {}).get('memory_scope') or {}))
    service = getattr(agent, 'main_task_service', None)
    if service is None:
        try:
            await websocket_send_json(
                websocket,
                build_envelope(channel='ceo', session_id=session_id, type='error', data={'code': 'task_service_unavailable'}),
            )
            await websocket_close(websocket, code=4503)
        except WebSocketChannelClosed:
            return
        return
    ensure_result = ensure_web_runtime_services(agent)
    if isawaitable(ensure_result):
        await ensure_result
    await _maybe_await(service.startup())
    queue = await _maybe_await(service.registry.subscribe_ceo(session_id))
    global_queue = await _maybe_await(service.registry.subscribe_global_ceo())
    stream_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    if ':' in session_id:
        default_channel, default_chat_id = session_id.split(':', 1)
    else:
        default_channel, default_chat_id = 'web', session_id
    session = runtime_manager.get_or_create(
        session_key=session_id,
        channel=default_channel or 'web',
        chat_id=default_chat_id or 'shared',
        memory_channel=(str(memory_scope.get('channel') or 'web') if not is_channel_session else None),
        memory_chat_id=(str(memory_scope.get('chat_id') or 'shared') if not is_channel_session else None),
        restore=False,
    )
    # 冷会话的恢复要读 continuity + 请求工件（实测数秒），不能压在事件循环上；
    # 构造只做内存初始化，读盘部分在 CEO 会话 IO 执行器里跑，回到循环后再绑定
    # watcher / 订阅。方法幂等，并发握手对同一会话只真正执行一次。
    restore_state = getattr(session, 'restore_persistent_state', None)
    if callable(restore_state):
        await run_off_event_loop(restore_state)
    # 目录补丁不再只依赖这条 socket 的 relay：挂一次常驻 watcher，切走/关页面后
    # 后台回合收尾仍会把 is_running、message_count、preview 广播给所有连接。
    _ensure_ceo_catalog_watcher(
        agent=agent,
        transcript_store=transcript_store,
        runtime_manager=runtime_manager,
        state_store=state_store,
        session=session,
        session_id=session_id,
    )
    turn_payload = _build_live_turn_payload(session, session_id, persisted_session)
    queued_follow_up_turn_ids = _queued_follow_up_turn_ids(session)
    closed = asyncio.Event()
    _send_lock = asyncio.Lock()
    turn_patch_gate: dict[str, Any] = {"last_sent_at": 0.0, "pending": None}

    async def _safe_send(payload: dict[str, Any]) -> None:
        # websockets legacy 协议只允许一个写者：三条 sender 任务加握手期的直发并发
        # send() 会在 _drain_helper 里踩 `assert waiter is None or waiter.cancelled()`，
        # 帧被吞掉而 socket 还开着（实盘 09-24 一天 418 次），界面就只能等重连补快照。
        async with _send_lock:
            try:
                await websocket_send_json(websocket, payload)
            except WebSocketChannelClosed:
                closed.set()
                raise

    # 侧栏与运行态不等快照：hello / 目录 / state 在重投影之前先发出去。目录必须先于
    # 快照（快照载荷可达数 MB，列表不能排在它后面），前端对信封顺序不敏感。
    try:
        await _safe_send(build_envelope(channel='ceo', session_id=session_id, type='hello', data={'session_id': session_id}))
        resolved_active_id = resolve_active_ceo_session_id(transcript_store, state_store)
        if resolved_active_id == requested_session_id and initial_catalog:
            handshake_catalog = initial_catalog
        else:
            handshake_catalog = await build_ceo_session_catalog_async(
                transcript_store,
                active_session_id=resolved_active_id,
                is_running_resolver=lambda key: _session_is_running(runtime_manager, key),
                status_resolver=lambda key: _session_status(runtime_manager, key),
            )
        await _safe_send(
            build_envelope(
                channel='ceo',
                session_id=session_id,
                type='ceo.sessions.snapshot',
                data={
                    'items': handshake_catalog.get('items', []),
                    'channel_groups': handshake_catalog.get('channel_groups', []),
                    'active_session_id': handshake_catalog.get('active_session_id') or session_id,
                    'active_session_family': handshake_catalog.get('active_session_family') or ceo_session_family(handshake_catalog.get('active_session_id') or session_id),
                },
            )
        )
        await _safe_send(build_envelope(channel='ceo', session_id=session_id, type='ceo.state', data={'state': session.state_dict()}))
    except WebSocketChannelClosed:
        # 此时还没有订阅会话事件，但注册表的两条队列已经建好：断开就自己收掉。
        await _maybe_await(service.registry.unsubscribe_ceo(session_id, queue))
        await _maybe_await(service.registry.unsubscribe_global_ceo(global_queue))
        return
    # 快照构建遍历整份转录消息做投影/重写，同样卸载出事件循环。
    # 编辑/Fork 门槛在同一次卸载内计算（转录行走 + 边界快照目录列举 + 可选任务表兜底）。
    # 尾窗直接从这份完整快照切出，保证 partial 与 full 同源同序，避免两份投影漂移。
    def _compose_ceo_snapshot() -> list[dict[str, Any]]:
        raw_messages = getattr(persisted_session, 'messages', [])
        edit_gates, fork_gates = _session_edit_fork_gates(
            session,
            session_id,
            raw_messages,
            turn_payload=turn_payload,
            is_channel_session=is_channel_session,
            agent=agent,
        )
        return _build_ceo_snapshot(
            raw_messages,
            inflight_turn=turn_payload.get("inflight_turn") if isinstance(turn_payload, dict) else None,
            session_id=session_id,
            edit_fork_gates=edit_gates,
            reply_fork_turn_ids=_reply_fork_turn_id_set(raw_messages, fork_gates),
            frontdoor_turns=list(getattr(session, "_frontdoor_turns", []) or []),
            queued_follow_up_turn_ids=queued_follow_up_turn_ids,
            defer_artifact_usage=True,
        )

    persisted_messages = await run_off_event_loop(_compose_ceo_snapshot)
    tail_messages = persisted_messages[-_CEO_SNAPSHOT_TAIL_VISIBLE_LIMIT:]
    current_turn_task: asyncio.Task[Any] | None = None
    artifact_usage_task: asyncio.Task[Any] | None = None

    async def _push_stream_event(event_type: str, data: dict[str, Any] | None = None) -> None:
        try:
            await stream_queue.put(build_envelope(channel='ceo', session_id=session_id, type=event_type, data=data or {}))
        except RuntimeError:
            return

    async def _send_turn_patch_now() -> None:
        turn_patch_gate["last_sent_at"] = asyncio.get_running_loop().time()
        try:
            persisted_session = transcript_store.get_or_create(session_id)
        except Exception:
            persisted_session = None
        await _push_stream_event('ceo.turn.patch', _build_live_turn_payload(session, session_id, persisted_session))

    async def _flush_pending_turn_patch() -> None:
        # 回合结束前先把挂起的补丁补出去：补丁必须排在 final 之前，既不能让快回合
        # 整帧丢掉轨道，也不能在 final 之后再来一帧 running|paused 把前端顶成新回合。
        pending = turn_patch_gate.get("pending")
        turn_patch_gate["pending"] = None
        if pending is None or pending.done():
            return
        pending.cancel()
        await _send_turn_patch_now()

    def _drop_pending_turn_patch() -> None:
        pending = turn_patch_gate.get("pending")
        if pending is not None and not pending.done():
            pending.cancel()
        turn_patch_gate["pending"] = None

    async def _flush_turn_patch_after(delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        finally:
            turn_patch_gate["pending"] = None
        if closed.is_set():
            return
        try:
            await _send_turn_patch_now()
        except Exception:
            logger.exception('CEO websocket deferred turn patch failed for {}', session_id)

    async def _push_turn_patch() -> None:
        now = asyncio.get_running_loop().time()
        elapsed = now - float(turn_patch_gate.get("last_sent_at") or 0.0)
        if elapsed >= _CEO_TURN_PATCH_MIN_INTERVAL_S:
            await _send_turn_patch_now()
            return
        pending = turn_patch_gate.get("pending")
        if pending is not None and not pending.done():
            return
        turn_patch_gate["pending"] = asyncio.create_task(
            _flush_turn_patch_after(_CEO_TURN_PATCH_MIN_INTERVAL_S - elapsed)
        )

    async def _push_edit_fork_gates() -> None:
        # 编辑/Fork 门槛原本只随连接时的 snapshot.ceo 下发一次：回合收尾后转录里
        # 才既有本轮 assistant 行（任务派发要收回资格）又已清掉 inflight sidecar（稳定态
        # 判定要放行），但没有任何通道再算一遍，按钮只能等用户手动刷新。这里每个
        # state_snapshot 都按同一套门槛补发一次，前端据此给缓存行打/收 flag。
        if is_channel_session:
            return
        try:
            persisted_session = transcript_store.get_or_create(session_id)
        except Exception:
            persisted_session = None
        turn_payload = _build_live_turn_payload(session, session_id, persisted_session)
        raw_messages = list(getattr(persisted_session, 'messages', []) or [])
        edit_gates, fork_gates = await run_off_event_loop(
            lambda: _session_edit_fork_gates(
                session,
                session_id,
                raw_messages,
                turn_payload=turn_payload,
                is_channel_session=is_channel_session,
                agent=agent,
            )
        )
        await _push_stream_event(
            'ceo.edit_fork.gates',
            {
                'turn_ids': _edit_fork_eligible_turn_ids(raw_messages, edit_gates),
                # 回复行的资格单独一份：turn_id 在提问行和它的回复行上是同一个值，
                # 混用会让"这条提问可 Fork"冒充"上面那条回复之后可 Fork"。提问轴自己
                # 不再成列表——网页上那颗按钮就在回复行上。
                'fork_reply_turn_ids': sorted(_reply_fork_turn_id_set(raw_messages, fork_gates)),
            },
        )

    def _current_session_is_running() -> bool:
        status = str(getattr(session.state, 'status', '') or '').strip().lower()
        return bool(getattr(session.state, 'is_running', False)) or status == 'running'

    def _inbound_hold() -> str:
        """running 的超集：还包含跑在回合外的手动压缩。压缩在途时 is_running 是假的
        false，此时新消息会起一个真回合并用压缩前的种子覆盖刚落地的摘要基线。
        判定本体在 RuntimeAgentSession.frontdoor_inbound_hold，与渠道车道同一个问题。"""
        hold = getattr(session, 'frontdoor_inbound_hold', None)
        return str(hold() or '').strip() if callable(hold) else ''

    def _register_turn_task(task: asyncio.Task[Any]) -> None:
        register_task = getattr(agent, '_register_active_task', None)
        if callable(register_task):
            register_task(session_id, task)

    def _clear_turn_task(task: asyncio.Task[Any]) -> None:
        nonlocal current_turn_task
        if current_turn_task is task:
            current_turn_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def _invoke_user_turn(user_message: str | UserInputMessage | list[UserInputMessage]) -> None:
        if isinstance(user_message, list):
            if len(user_message) == 1:
                await session.prompt(user_message[0])
            else:
                prompt_batch = getattr(session, 'prompt_batch', None)
                if callable(prompt_batch):
                    await prompt_batch(user_message)
                else:
                    await session.prompt(user_message[-1])
        else:
            await session.prompt(user_message)

    async def _drain_queued_follow_ups() -> list[UserInputMessage]:
        drain_follow_ups = getattr(session, 'drain_queued_follow_up_messages', None)
        if not callable(drain_follow_ups):
            return []
        drained = await _maybe_await(drain_follow_ups())
        return [
            item
            for item in list(drained or [])
            if isinstance(item, UserInputMessage)
        ]

    async def _run_user_turn(user_message: str | UserInputMessage | list[UserInputMessage]) -> None:
        current_payload = user_message
        try:
            while True:
                await _invoke_user_turn(current_payload)
                queued_follow_ups = await _drain_queued_follow_ups()
                if not queued_follow_ups:
                    break
                # 队列被接走这一刻必须自己广播一次。浏览器画在输入框上方的候选条来自
                # state 帧的整表替换，而它的退场判据是 `ceo.reply.final.user_messages`——
                # 一个还在跑的续跑轮不会发 final，于是条目会一直挂着，而服务端早就不持有它，
                # 此时点「编辑/删除」只会拿到 409 follow_up_not_queued。
                emit_state_snapshot = getattr(session, '_emit_state_snapshot', None)
                if callable(emit_state_snapshot):
                    await _maybe_await(emit_state_snapshot())
                archive_follow_up_chain_transition = getattr(session, 'archive_follow_up_chain_transition', None)
                if callable(archive_follow_up_chain_transition):
                    follow_up_turn_ids = {
                        str((getattr(item, 'metadata', None) or {}).get('_transcript_turn_id') or '').strip()
                        for item in list(queued_follow_ups or [])
                        if isinstance(item, UserInputMessage)
                    }
                    await _maybe_await(
                        archive_follow_up_chain_transition(
                            pending_follow_up_turn_ids=follow_up_turn_ids,
                        )
                    )
                current_payload = list(queued_follow_ups)
        except asyncio.CancelledError:
            # 取消落在"模型已答完、转录还没落"这段尾窗时，回合会既无助手行也无错误行地
            # 消失（实盘出现过一次）。留一条带会话键的痕迹，否则事后无法归因。
            logger.warning("CEO turn task cancelled for session={}", session_id)
            return
        except Exception as exc:
            logger.exception("CEO turn failed for session={}", session_id)
            snapshot = _build_inflight_turn_snapshot(session, session_id)
            error_message = str(exc).strip()
            if not error_message and isinstance(snapshot, dict):
                last_error = snapshot.get("last_error")
                if isinstance(last_error, dict):
                    error_message = str(last_error.get("message") or "").strip()
            if not error_message and isinstance(exc, MemoryError):
                error_message = "运行时内存不足，未能完成当前轮次"
            await _flush_pending_turn_patch()
            await _push_stream_event(
                'ceo.error',
                {
                    'code': 'turn_failed',
                    'message': error_message or 'unknown error',
                    'source': str((snapshot or {}).get('source') or 'user').strip().lower() or 'user',
                    'turn_id': str((snapshot or {}).get('turn_id') or '').strip(),
                    'user_messages': list((snapshot or {}).get('user_messages') or []),
                },
            )
            return

    async def _handle_channel_user_input(
        user_messages: list[UserInputMessage],
        *,
        after_turn: bool = False,
    ) -> None:
        """渠道会话的网页输入：提交转投外部车道，本 socket 只负责回执与侧栏状态。

        为什么不能就地用 `_invoke_user_turn`：对外事件 relay 只挂在
        `external_turns._execute_turn` 上，WS 原生 prompt 路径不挂。走原生路会造出
        「网页 feed 有回复、会话 hub 上没有 reply.final、渠道 pump 无事可投」的形状
        （合同见 docs/architecture/external-agent-api.md「回合契约」）。

        排队与起回合的裁决权一并交给 `submit`（它的 hold 判定覆盖「有回合在跑或手动压缩
        在途」），本分支不重复排队；也不登记 current_turn_task —— 回合 task 归外部车道
        所有（注册在 None 键），暂停走既有的 `session.pause` 通道。
        渠道转录可达数十 MB，这里一次都不碰转录存储：message_count 不填。
        ``after_turn`` 只来自网页输入框的显式选择；渠道入站消息不走这里，保持缺省的插话语义。
        """
        if _pending_tool_approval_interrupts(session, session_id, None):
            await _safe_send(
                build_envelope(
                    channel='ceo',
                    session_id=session_id,
                    type='error',
                    data={
                        'code': 'ceo_approval_pending',
                        'message': 'A CEO tool approval batch is pending. Complete approval before sending a new message.',
                    },
                )
            )
            return
        try:
            service = get_external_turn_service()
        except Exception:
            await _safe_send(
                build_envelope(
                    channel='ceo',
                    session_id=session_id,
                    type='error',
                    data={'code': 'task_service_unavailable'},
                )
            )
            return

        any_queued = False
        for item in list(user_messages or []):
            try:
                result = await service.submit(
                    entry=external_entry,
                    user_message=item,
                    after_turn=after_turn,
                )
            except Exception as exc:
                await _safe_send(
                    build_envelope(
                        channel='ceo',
                        session_id=session_id,
                        type='error',
                        data={'code': 'task_service_unavailable', 'message': str(exc)},
                    )
                )
                return
            any_queued = any_queued or str(result.get('status') or '') == 'queued'

        _publish_ceo_session_patch(
            agent=agent,
            transcript_store=transcript_store,
            runtime_manager=runtime_manager,
            state_store=state_store,
            session_id=session_id,
            preview_text=_history_text(user_messages[-1].content),
            is_running=True,
        )
        if any_queued:
            # queue_follow_up_batch 不发会话事件，网页自己排队时是后续回合事件顺带把
            # ceo.state 带来的；本车道排队意味着本地没有回合在跑，不补这一帧，操作者
            # 投出去的那条要等渠道侧下一次事件才出现在候选发送条里。
            await _push_stream_event('ceo.state', {'state': session.state_dict()})

    async def sender(source_queue: asyncio.Queue[dict[str, Any]]) -> None:
        # 单帧写失败（载荷不可序列化、连接半开）绝不能让这个任务死掉：三条 sender 都是
        # 静默退出，socket 还开着、客户端收不到 close，也就不会自动重连，界面会永久停在
        # 半截的回合上。所以逐帧兜住并计数，连续失败才认定链路已废——主动关掉 socket，
        # 让前端的 onclose 走重连重取快照。
        failures = 0
        while True:
            payload = await source_queue.get()
            try:
                await _safe_send(payload)
            except WebSocketChannelClosed:
                raise
            except Exception:
                failures += 1
                logger.exception(
                    'CEO websocket failed to send frame {} to {} ({}/{} consecutive)',
                    str((payload or {}).get('type') or ''),
                    session_id,
                    failures,
                    _SENDER_CONSECUTIVE_FAILURE_LIMIT,
                )
                if failures >= _SENDER_CONSECUTIVE_FAILURE_LIMIT:
                    closed.set()
                    await websocket_close(websocket, code=1011)
                    return
                continue
            failures = 0

    async def relay_session_event(event: AgentEvent) -> None:
        # RuntimeAgentSession._emit 逐个 await 订阅者且不做捕获：转发层里漏一个异常，
        # 就会顺着 message_end/state_snapshot 把正在收尾的回合打断，前端只留下一个永不
        # 结束的回合。所以本层任何失败都只记日志，绝不再往上抛。
        try:
            await _relay_session_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception('CEO websocket relay failed for {} event {}', session_id, event.type)

    async def _relay_session_event(event: AgentEvent) -> None:
        if event.type == 'error':
            # 本地会话的可见轮由 `_run_user_turn` 的 catch 单独发 ceo.error；渠道会话
            # 的回合由 ExternalTurnService 驱动，没有那条 catch，错误只能从这里转发。
            # 不转的话，供应商报错后网页的实时回合永远等不到收尾帧：气泡停在加载态、
            # 主按钮按「会话未停稳」一直显示暂停，而服务端其实已经没有可暂停的回合。
            # 转的是回合级错误；单次工具调用的状态回执不在这条道上（见
            # `_ceo_error_event_ends_turn`）。
            if not is_channel_session:
                return
            payload = dict(event.payload or {})
            if not _ceo_error_event_ends_turn(payload):
                return
            snapshot = _build_inflight_turn_snapshot(session, session_id, persisted_session)
            await _push_stream_event(
                'ceo.error',
                _ceo_error_frame_from_event(payload, snapshot),
            )
            return
        if event.type == 'frontdoor_interrupt':
            payload = dict(event.payload or {})
            await _push_stream_event(
                'ceo.turn.interrupt',
                {'interrupts': list(payload.get('interrupts') or [])},
            )
            await _push_turn_patch()
            return
        if event.type == 'assistant_stream_delta':
            payload = dict(event.payload or {})
            # 累计全文：标记（含写了一半的）在到达前端前就扣住。
            frame = _reply_delta_frame(payload)
            if frame is None:
                return
            await _push_stream_event('ceo.reply.delta', frame)
            return
        if event.type == 'assistant_reasoning_delta':
            # 思维链帧与正文帧同一条 writer、同一条 stream_queue，不另开 sender；
            # 载荷是 append-only 增量（正文那套是整段权威覆盖），照抄会把一个回合推成 MB 级。
            payload = dict(event.payload or {})
            await _push_stream_event(
                'ceo.reasoning.delta',
                {
                    'turn_id': str(payload.get('turn_id') or '').strip(),
                    'source': str(payload.get('source') or 'user').strip().lower() or 'user',
                    'attempt': int(payload.get('attempt') or 0),
                    'seq': int(payload.get('seq') or 0),
                    'delta': str(payload.get('delta') or ''),
                    'chars': int(payload.get('chars') or 0),
                    'est_tokens': int(payload.get('est_tokens') or 0),
                    'seconds': float(payload.get('seconds') or 0.0),
                },
            )
            return
        if event.type == 'control_ack':
            payload = dict(event.payload or {})
            await _push_stream_event('ceo.control_ack', payload)
            action = str(payload.get('action') or '').strip().lower()
            accepted = payload.get('accepted')
            should_push_patch = not (action == 'pause' and accepted is not False)
            if should_push_patch:
                await _push_turn_patch()
            _publish_ceo_session_patch(
                agent=agent,
                transcript_store=transcript_store,
                runtime_manager=runtime_manager,
                state_store=state_store,
                session_id=session_id,
                is_running=_current_session_is_running(),
            )
            return
        if event.type == 'state_snapshot':
            state = dict((event.payload or {}).get('state') or {})
            inflight_turn = _build_inflight_turn_snapshot(session, session_id)
            state_payload = {'state': state}
            if isinstance(inflight_turn, dict):
                source = str(inflight_turn.get('source') or '').strip().lower()
                turn_id = str(inflight_turn.get('turn_id') or '').strip()
                if source:
                    state_payload['source'] = source
                if turn_id:
                    state_payload['turn_id'] = turn_id
            await _push_stream_event('ceo.state', state_payload)
            status = str(state.get('status') or '').strip().lower()
            if status != 'paused':
                await _push_turn_patch()
            # 门槛帧不跟着 paused 一起跳过：Fork 资格不看运行态，而暂停/等审批恰恰是
            # 输入被闸门挡住、只剩 Fork 可用的时刻。
            await _push_edit_fork_gates()
            _publish_ceo_session_patch(
                agent=agent,
                transcript_store=transcript_store,
                runtime_manager=runtime_manager,
                state_store=state_store,
                session_id=session_id,
                is_running=bool(state.get('is_running')) or str(state.get('status') or '').strip().lower() == 'running',
            )
            return
        if event.type == 'message_end':
            payload = dict(event.payload or {})
            # 静默回合（模型调用 silent 工具）走同一条 final 通道，只是回复文本置空：
            # 早退会让 final 丢掉 user_messages / usage，前端就没有折叠行可收尾，
            # 本回合的工具调用会被整段吞掉。外部渠道仍由 external
            # relay 依据 silent_reply 跳过，不会投递到 QQ。
            silent_reply = bool(payload.get('silent_reply'))
            follow_up_interrupt = bool(payload.get('follow_up_interrupt'))
            # 预览与用量按"不含标记的纯文本"算；图片由 _render_assistant_media 在渲染处补。
            raw_text = str(payload.get('text') or '').strip()
            text, _sticker_paths = _resolve_sticker_markers(raw_text)
            # 目录刷新放在 final 早退之前：纯工具轮 / 纯思考轮没有正文，
            # `_should_forward_message_end` 会直接 return，但这一轮确实已经结束，
            # 目录的 is_running / reply_seq / preview 仍要推给所有连接。
            _publish_ceo_session_patch(
                agent=agent,
                transcript_store=transcript_store,
                runtime_manager=runtime_manager,
                state_store=state_store,
                session_id=session_id,
                preview_text=None if silent_reply else text,
                is_running=False,
            )
            if not silent_reply and not _should_forward_message_end(payload):
                return
            silent_reason = str(payload.get('silent_reason') or '').strip()
            source = str(payload.get('source') or 'user').strip().lower() or 'user'
            turn_id = str(payload.get('turn_id') or '').strip()
            snapshot = _build_inflight_turn_snapshot(session, session_id)
            user_messages = [
                dict(item)
                for item in list((snapshot or {}).get('user_messages') or [])
                if isinstance(item, dict)
            ]
            if not turn_id:
                if isinstance(snapshot, dict):
                    turn_id = str(snapshot.get('turn_id') or '').strip()
            turn_usage = None
            turn_usage_map = getattr(session, "_frontdoor_turn_usage", None)
            if isinstance(turn_usage_map, dict) and turn_id:
                turn_usage = turn_usage_map.get(turn_id) or None
            if not turn_usage and isinstance(snapshot, dict):
                turn_usage = snapshot.get("usage") or None
            # 静默回合照样发最终回复帧（带 silent_reply）：早退会让这一轮在实时视图里没有
            # 折叠行也没有 turns，刷新后才从转录行冒出来——同一事实两种画法。渠道侧由
            # silent_reply 闸门。
            await _flush_pending_turn_patch()
            await _push_stream_event(
                'ceo.reply.final',
                {
                    'text': _render_assistant_media(session_id, raw_text),
                    'source': source,
                    'turn_id': turn_id,
                    **({'silent_reply': True} if silent_reply else {}),
                    **({'silent_reason': silent_reason} if silent_reply and silent_reason else {}),
                    **({'follow_up_interrupt': True} if follow_up_interrupt else {}),
                    **({'user_messages': user_messages} if user_messages else {}),
                    **({'usage': turn_usage} if turn_usage else {}),
                },
            )
            # 目录补丁已在早退之前发布（见上方），这里不再重复发第二帧。
            return
        if event.type == 'context_compression_marker':
            # 终态区分线的本体是刚落盘的那条转录行，只有整页重建才画得出来；实时车道上
            # 进行中的线一收，操作者看到的就是空白。这一帧只把"刚落了一条什么状态的线"
            # 带过去，正文仍由转录提供，所以不做第二份事实源。
            payload = dict(event.payload or {})
            stats = payload.get('stats')
            await _push_stream_event(
                'ceo.compression.marker',
                {
                    'state': str(payload.get('compression_state') or '').strip().lower(),
                    'source': str(payload.get('source') or '').strip().lower(),
                    # turn_id 决定这条线插在哪个回合后面；缺它前端只能追到 feed 尾部，
                    # 而回合内的压缩是在收尾时才落线的，那时后面早就有新内容了。
                    'stats': dict(stats) if isinstance(stats, dict) else {},
                },
            )
            return
        if event.type == 'tool_jobs_changed':
            payload = dict(event.payload or {})
            items = payload.get('items') if isinstance(payload.get('items'), list) else []
            finished = payload.get('finished') if isinstance(payload.get('finished'), dict) else None
            frame = {'count': len(items), 'items': items}
            if finished:
                frame['finished'] = finished
            await _push_stream_event('ceo.tool_jobs', frame)
            return
        if event.type == 'frontdoor_turns_synced':
            # 图节点边界同步后主动推送一次 live turn patch：turns 刚刷新，
            # 若等到下一工具事件才推，新一轮会在前端晚一拍出现。
            await _push_turn_patch()
            return
        if not _should_forward_tool_event(session_id=session_id, event=event):
            return
        serialized = _serialize_tool_event(event)
        await _push_turn_patch()
        if serialized is not None:
            await _push_stream_event('ceo.agent.tool', serialized)

    unsubscribe = session.subscribe(relay_session_event)
    sender_task = asyncio.create_task(sender(queue))
    global_sender_task = asyncio.create_task(sender(global_queue))
    stream_task = asyncio.create_task(sender(stream_queue))
    try:
        # hello / 目录 / state 已经在重投影之前发出去了；这里只剩快照两段。
        # 尾窗先画最新内容；完整历史与门槛随后由同一 snapshot.ceo 类型补齐。
        # 尾窗就是全量时第二帧与第一帧逐字节重复（短会话实测 647KB ×2），只发一帧。
        if len(tail_messages) < len(persisted_messages):
            await _safe_send(
                build_envelope(
                    channel='ceo',
                    session_id=session_id,
                    type='snapshot.ceo',
                    data={'messages': tail_messages, 'partial': True, **turn_payload},
                )
            )
        await _safe_send(
            build_envelope(
                channel='ceo',
                session_id=session_id,
                type='snapshot.ceo',
                data={'messages': persisted_messages, **turn_payload},
            )
        )
        # 历史行的 token 用量不占首帧：扫描放后台线程，算完按 turn_id 补一帧
        # `ceo.snapshot.usage`。首帧因此不再等那笔 3–17 秒的工件解析。
        artifact_usage_task = asyncio.create_task(
            _deliver_snapshot_artifact_usage(
                session_id,
                persisted_messages,
                lambda data: _push_stream_event('ceo.snapshot.usage', data),
            )
        )
        # 建连时主动推一次后台作业摘要：作业可能在页面初始化/重连的窗口里已提升，
        # 只靠变化帧会漏掉那一次。之后的变化仍由 `tool_jobs_changed` 推送。
        list_tool_jobs = getattr(session, 'list_tool_jobs', None)
        if callable(list_tool_jobs):
            initial_tool_jobs = list(list_tool_jobs() or [])
            await _push_stream_event(
                'ceo.tool_jobs',
                {'count': len(initial_tool_jobs), 'items': initial_tool_jobs},
            )
        # 重连也是"会话回到空闲"的时刻之一（进程重启后第一次连上来就走这里，构造期已把
        # 转录里仍是 pending 的条目接回队列）。起任务而不是 await：这条回合会把握手后的
        # 第一个 read 挡到回合结束。
        # 接棒任务归会话持有：重连也是空闲边界之一，但它不该和同时到达的心跳/cron
        # 各起一个回合；已有任务就并进那一次检查，也不在握手路径里裸养后台任务。
        request_dispatch = getattr(session, 'request_queued_follow_up_dispatch', None)
        if callable(request_dispatch):
            request_dispatch(source='ws_reconnect')
        else:
            dispatch_queued = getattr(session, 'dispatch_queued_follow_ups_if_idle', None)
            if callable(dispatch_queued):
                asyncio.create_task(dispatch_queued(source='ws_reconnect'))
        while True:
            if closed.is_set():
                break
            data = await websocket_receive_json(websocket)
            message_type = str(data.get('type') or '')
            if message_type == 'client.resume_interrupt':
                if _current_session_is_running() or _inbound_hold() or (current_turn_task is not None and not current_turn_task.done()):
                    await _safe_send(
                        build_envelope(
                            channel='ceo',
                            session_id=session_id,
                            type='error',
                            data={'code': 'ceo_turn_in_progress'},
                        )
                    )
                    continue
                current_turn_task = asyncio.create_task(
                    session.resume_frontdoor_interrupt(resume_value=data.get('resume'))
                )
                _register_turn_task(current_turn_task)
                current_turn_task.add_done_callback(_clear_turn_task)
                continue
            if message_type == 'client.pause_turn':
                if _current_session_is_running():
                    await session.pause(manual=True)
                    # 暂停就是排队条目一直在等的"本轮结束"：pause 里的 cancel_session_tasks
                    # 已经掐掉了这条回合链，链尾那次 drain 不会再跑，所以这里自己请一次接棒。
                    # 只有这条车道用 manual_pause 这个来源名（它是绕过手动暂停闸门的唯一
                    # 凭据）；关机的 pause 直接调 session.pause，闸门照旧不自动起回合。
                    # after_turn 条目也在等这一刻，所以判据用「队列非空」而不是跳界判据。
                    has_queued = getattr(session, 'has_any_queued_follow_up_messages', None)
                    if not callable(has_queued):
                        has_queued = getattr(session, 'has_queued_follow_up_messages', None)
                    request_pause_handoff = getattr(session, 'request_queued_follow_up_dispatch', None)
                    if callable(has_queued) and has_queued() and callable(request_pause_handoff):
                        request_pause_handoff(source=QUEUED_FOLLOW_UP_MANUAL_PAUSE_SOURCE)
                else:
                    await _push_stream_event('ceo.control_ack', {'action': 'pause', 'accepted': False, 'reason': 'no_active_turn'})
                continue
            if message_type != 'client.user_message':
                continue
            if is_channel_session and external_entry is None:
                await _safe_send(
                    build_envelope(
                        channel='ceo',
                        session_id=session_id,
                        type='error',
                        data={
                            'code': 'channel_session_readonly',
                            'message': '渠道会话为只读，仅供查看渠道历史消息。',
                        },
                    )
                )
                continue
            try:
                user_messages = _normalize_client_user_messages(session_id, data)
            except HTTPException as exc:
                await _safe_send(
                    build_envelope(
                        channel='ceo',
                        session_id=session_id,
                        type='error',
                        data={'code': str(exc.detail or 'invalid_upload'), 'status_code': exc.status_code},
                    )
                )
                continue
            if not user_messages:
                continue
            if is_channel_session:
                await _handle_channel_user_input(user_messages, after_turn=bool(data.get('after_turn')))
                continue
            persisted = transcript_store.get_or_create(session_id)
            if _pending_tool_approval_interrupts(session, session_id, persisted):
                await _safe_send(
                    build_envelope(
                        channel='ceo',
                        session_id=session_id,
                        type='error',
                        data={
                            'code': 'ceo_approval_pending',
                            'message': 'A CEO tool approval batch is pending. Complete approval before sending a new message.',
                        },
                    )
                )
                continue
            if _current_session_is_running() or _inbound_hold() or (current_turn_task is not None and not current_turn_task.done()):
                queue_follow_up_batch = getattr(session, 'queue_follow_up_batch', None)
                if not callable(queue_follow_up_batch):
                    await _safe_send(
                        build_envelope(
                            channel='ceo',
                            session_id=session_id,
                            type='error',
                            data={'code': 'ceo_turn_in_progress'},
                        )
                    )
                    continue
                try:
                    await _maybe_await(
                        queue_follow_up_batch(
                            user_messages,
                            persist_transcript=True,
                            after_turn=bool(data.get('after_turn')),
                        )
                    )
                except Exception as exc:
                    await _safe_send(
                        build_envelope(
                            channel='ceo',
                            session_id=session_id,
                            type='error',
                            data={
                                'code': 'ceo_follow_up_enqueue_failed',
                                'message': str(exc),
                            },
                        )
                    )
                    continue
                # 受理成功后立刻广播一次队列读数：浏览器靠 state 帧里的 turn_id 才能在
                # “本轮结束后发送”期间撤回这一条，等到下一轮接走就会让编辑/删除没有对象。
                # 广播失败不影响已经落队的输入。
                try:
                    emit_state_snapshot = getattr(session, '_emit_state_snapshot', None)
                    if callable(emit_state_snapshot):
                        await _maybe_await(emit_state_snapshot())
                except Exception:
                    logger.debug('state snapshot after follow-up enqueue skipped', exc_info=True)
                # 浏览器按本地帧判「还在跑」，服务端可能刚收尾：这一刻真空闲就立刻请一次
                # 接棒，否则 after_turn 条目要等下一次重连/唤醒才有人接走。
                if (
                    not _current_session_is_running()
                    and not _inbound_hold()
                    and (current_turn_task is None or current_turn_task.done())
                ):
                    request_dispatch = getattr(session, 'request_queued_follow_up_dispatch', None)
                    if callable(request_dispatch):
                        request_dispatch(source='ws_follow_up_enqueue')
                preview_text = _history_text(user_messages[-1].content)
                _publish_ceo_session_patch(
                    agent=agent,
                    transcript_store=transcript_store,
                    runtime_manager=runtime_manager,
                    state_store=state_store,
                    session_id=session_id,
                    preview_text=preview_text,
                    message_count=len(transcript_messages(persisted)),
                    is_running=True,
                )
                continue
            preview_text = _history_text(user_messages[-1].content)
            _publish_ceo_session_patch(
                agent=agent,
                transcript_store=transcript_store,
                runtime_manager=runtime_manager,
                state_store=state_store,
                session_id=session_id,
                preview_text=preview_text,
                message_count=len(transcript_messages(persisted)) + len(user_messages),
                is_running=True,
            )
            current_turn_task = asyncio.create_task(_run_user_turn(user_messages))
            _register_turn_task(current_turn_task)
            current_turn_task.add_done_callback(_clear_turn_task)
    except (WebSocketDisconnect, WebSocketChannelClosed):
        pass
    finally:
        unsubscribe()
        _drop_pending_turn_patch()
        if artifact_usage_task is not None and not artifact_usage_task.done():
            artifact_usage_task.cancel()
        sender_task.cancel()
        global_sender_task.cancel()
        stream_task.cancel()
        await asyncio.gather(sender_task, global_sender_task, stream_task, return_exceptions=True)
        await _maybe_await(service.registry.unsubscribe_ceo(session_id, queue))
        await _maybe_await(service.registry.unsubscribe_global_ceo(global_queue))
