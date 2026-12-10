from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from g3ku.config.live_runtime import get_runtime_config
from g3ku.config.loader import get_config_path, load_config
from g3ku.deployment.data_root import data_root
from g3ku.deployment.workspace_dir import env_workspace_dir
from g3ku.runtime.external_sessions import ExternalSessionEntry, ExternalSessionRegistry
from g3ku.runtime.frontdoor.turns import normalize_frontdoor_turns
from g3ku.runtime.memory_scope import DEFAULT_WEB_MEMORY_SCOPE, normalize_memory_scope
from g3ku.runtime.session_keys import (
    build_session_key,
    is_channel_session_key,
    parse_china_session_key,
)
from g3ku.runtime.skill_roster_notice import normalize_skill_roster_notice_context
from g3ku.runtime.tool_arg_stash import normalize_tool_arg_stash
from g3ku.utils.helpers import ensure_dir, safe_filename

DEFAULT_CEO_SESSION_TITLE = "新会话"
WEB_CEO_STATE_FILE = Path(".g3ku") / "web-ceo-state.json"
WEB_CEO_UPLOAD_ROOT = Path(".g3ku") / "web-ceo-uploads"
# 渠道附件的落点。写入侧挂在 ``workspace_path()`` 而不是数据根（见
# ``external_v1._store_base64_attachment``），所以清理侧也必须用同一个根，
# 自定义数据目录的安装里两者是分叉的。
EXTERNAL_UPLOAD_ROOT = Path(".g3ku") / "external-uploads"
WEB_CEO_INFLIGHT_ROOT = Path(".g3ku") / "web-ceo-inflight"
WEB_CEO_PAUSED_ROOT = Path(".g3ku") / "web-ceo-paused"
WEB_CEO_CONTINUITY_ROOT = Path(".g3ku") / "web-ceo-continuity"
WEB_CEO_REQUEST_ROOT = Path(".g3ku") / "web-ceo-requests"
WEB_CEO_TURN_BOUNDARY_ROOT = Path(".g3ku") / "web-ceo-turn-boundaries"
FRONTDOOR_REQUEST_ARTIFACT_KEEP = 300
# Per-turn continuity boundary snapshots are the authoritative truncation source
# for user message edit-resend / session fork. They carry the full request-body
# baseline, so the retained window is bounded (gzip-compressed). Heartbeat/cron
# internal turns never write one, so every slot belongs to a user turn; a
# heartbeat-heavy session used to evict its own last user turns within a day.
TURN_BOUNDARY_SNAPSHOT_KEEP = 12
# Pruning has to read the restorable sidecars, so it runs once per this many
# persisted requests instead of on every model round. The on-disk bound stays
# keep + interval.
FRONTDOOR_REQUEST_ARTIFACT_PRUNE_INTERVAL = 25
# Per-session counter used only to throttle how often pruning runs.
_frontdoor_artifact_persist_count: dict[str, int] = {}
# 请求工件按 turn_id 聚合的进程内索引。`read_session_turn_token_usage` 要扫的是
# 大会话的请求目录（300+ 个 ~1MB 工件，实测逐文件 json.loads 约 2s）。索引记目录
# 文件集（name → size/mtime_ns）与每个文件自己的那份贡献（name → (turn_id, entry)
# 或 None），读取时现求和：首次全量解析，之后每次只 scandir 对账——只有新增与同名
# 改写的文件才读盘，被剪掉的文件直接丢贡献。工件剪枝每 25 次落盘就删一批，按"删一个
# 就全量重算"处理会把几秒到十几秒的解析反复压回下一次会话打开；换目录仍然整份重建。
_USAGE_INDEX_CAP = 64
_USAGE_INDEX_LOCK = threading.Lock()
# session_id -> {"dir": str, "files": {name: (size, mtime_ns)}, "records": {name: (turn_id, entry) | None}}
_USAGE_INDEX: dict[str, dict[str, Any]] = {}
_USAGE_SESSION_LOCKS: dict[str, threading.Lock] = {}
_USAGE_ACCUM_FIELDS = ("input_tokens", "output_tokens", "cache_hit_tokens")
WEB_CEO_IMAGE_UPLOAD_MAX_BYTES = 5 * 1024 * 1024
# 语音条只走转写、不落盘，所以这里限的是"能让人烧多少 CPU"：16k/单声道/16bit
# 约 32KB/s，2MiB 正好覆盖 60 秒，与 stt.max_audio_seconds 同一量级。
WEB_CEO_VOICE_UPLOAD_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_TASK_MAX_DEPTH = 10
DEFAULT_TASK_HARD_MAX_DEPTH = 4
SESSION_TASK_DEFAULTS_SCOPE_KEY = "task_defaults_scope"
SESSION_TASK_DEFAULTS_SCOPE_SESSION = "session"
SESSION_MODEL_SELECTION_KEY = "model_selection"
SESSION_MODEL_SELECTION_MODE_CHAIN = "chain"
SESSION_MODEL_SELECTION_MODE_MODEL = "model"
# 可见回复序号：每落盘一条可见 assistant 行就 +1（覆盖写也算一条），用户消息 /
# 编辑 / 删除 / 压缩 / 暂停归档都不动。未读判据用它做差，而不是 message_count。
SESSION_REPLY_SEQ_KEY = "reply_seq"
DEFAULT_LIVE_RAW_TAIL_TURNS = 4
_TASK_MEMORY_MAX_IDS = 3
_TASK_ID_PATTERN = re.compile(r'task:[A-Za-z0-9][\w:-]*')
_RECENT_HISTORY_TOOL_TRACE_LIMIT = 2
_RECENT_HISTORY_TOOL_TEXT_MAX_CHARS = 96
_TASK_RESULT_OUTPUT_MAX_CHARS = 480
_TASK_RESULT_REASON_MAX_CHARS = 180
# `stage_compaction` 只服务存量：182 份续跑快照里 23 份仍带这个值，而写入侧已经不再产出它。
# 删掉这一项不会改变发送侧判据——发送侧 `_ALLOWED_FRONTDOOR_SHRINK_REASONS` 早已不含该值——
# 只会把存量快照里的收缩理由静默写成空串，让下一个读者以为这段历史从没收缩过。
_CONTINUITY_ALLOWED_SHRINK_REASONS = {"", "token_compression", "stage_compaction", "user_edit_truncation"}
_CONTINUITY_ALLOWED_SOURCE_REASONS = {"actual_request_sync", "finalize", "manual_stop", "user_edit_truncation"}
_CONTINUITY_ALLOWED_RESTORE_SOURCES = {
    "paused_snapshot",
    "inflight_snapshot",
    "completed_continuity",
    "actual_request_artifact",
    "none",
}
_CONTINUITY_ALLOWED_BASELINE_SYNC_DECISIONS = {"", "allowed", "blocked_internal_only_regression"}
_CEO_CONFIG_CACHE_LOCK = threading.RLock()
_CEO_CONFIG_CACHE: dict[str, Any] = {
    'token': None,
    'workspace_path': None,
    'depth_limits': None,
}


def _ceo_config_snapshot() -> dict[str, Any]:
    config_path = get_config_path()
    try:
        token = (str(config_path.resolve()), config_path.stat().st_mtime_ns, id(load_config))
    except FileNotFoundError:
        token = (str(config_path.resolve()), None, id(load_config))
    with _CEO_CONFIG_CACHE_LOCK:
        cached_token = _CEO_CONFIG_CACHE.get('token')
        if cached_token == token:
            return {
                'workspace_path': _CEO_CONFIG_CACHE.get('workspace_path'),
                'depth_limits': dict(_CEO_CONFIG_CACHE.get('depth_limits') or {}),
            }
    try:
        cfg = load_config()
        workspace = Path(getattr(cfg, 'workspace_path', Path.cwd())).resolve()
        default_max_depth = int(getattr(getattr(cfg, "main_runtime", None), "default_max_depth", DEFAULT_TASK_MAX_DEPTH) or DEFAULT_TASK_MAX_DEPTH)
        hard_max_depth = int(getattr(getattr(cfg, "main_runtime", None), "hard_max_depth", DEFAULT_TASK_HARD_MAX_DEPTH) or DEFAULT_TASK_HARD_MAX_DEPTH)
    except Exception:
        workspace = Path.cwd().resolve()
        default_max_depth = DEFAULT_TASK_MAX_DEPTH
        hard_max_depth = DEFAULT_TASK_HARD_MAX_DEPTH
    snapshot = {
        'workspace_path': workspace,
        'depth_limits': {
            'default_max_depth': max(0, default_max_depth),
            'hard_max_depth': max(max(0, default_max_depth), hard_max_depth),
        },
    }
    with _CEO_CONFIG_CACHE_LOCK:
        _CEO_CONFIG_CACHE['token'] = token
        _CEO_CONFIG_CACHE['workspace_path'] = snapshot['workspace_path']
        _CEO_CONFIG_CACHE['depth_limits'] = dict(snapshot['depth_limits'])
    return {
        'workspace_path': snapshot['workspace_path'],
        'depth_limits': dict(snapshot['depth_limits']),
    }


def _normalize_task_ids(values: Any, *, limit: int = _TASK_MEMORY_MAX_IDS) -> list[str]:
    items = list(values) if isinstance(values, (list, tuple, set)) else [values]
    normalized: list[str] = []
    for raw in items:
        task_id = str(raw or '').strip()
        if not task_id or not task_id.startswith('task:'):
            continue
        if task_id in normalized:
            continue
        normalized.append(task_id)
        if len(normalized) >= max(1, int(limit or _TASK_MEMORY_MAX_IDS)):
            break
    return normalized


def _extract_task_ids_from_text(text: Any, *, limit: int = _TASK_MEMORY_MAX_IDS) -> list[str]:
    return _normalize_task_ids(_TASK_ID_PATTERN.findall(str(text or '')), limit=limit)


def message_role(value: Any) -> str:
    if isinstance(value, dict):
        role = str(value.get("role") or "").strip().lower()
    else:
        role = str(getattr(value, "type", "") or getattr(value, "role", "")).strip().lower()
    if role == "human":
        return "user"
    if role == "ai":
        return "assistant"
    return role


def message_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        metadata = value.get("metadata")
        return dict(metadata) if isinstance(metadata, dict) else {}
    metadata = getattr(value, "metadata", None)
    if isinstance(metadata, dict):
        return dict(metadata)
    additional_kwargs = getattr(value, "additional_kwargs", None)
    if isinstance(additional_kwargs, dict):
        nested_metadata = additional_kwargs.get("metadata")
        if isinstance(nested_metadata, dict):
            return dict(nested_metadata)
    return {}


def _normalize_task_results(values: Any, *, limit: int = _TASK_MEMORY_MAX_IDS) -> list[dict[str, str]]:
    items = list(values) if isinstance(values, (list, tuple, set)) else [values]
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in items:
        if not isinstance(raw, dict):
            continue
        task_id = _normalize_task_ids(raw.get('task_id') or raw.get('taskId'), limit=1)
        task_id_text = task_id[0] if task_id else ''
        node_id = str(raw.get('node_id') or raw.get('nodeId') or '').strip()
        if not task_id_text:
            continue
        dedupe_key = (task_id_text, node_id)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        item = {
            'task_id': task_id_text,
            'node_id': node_id,
            'node_kind': str(raw.get('node_kind') or raw.get('nodeKind') or '').strip(),
            'node_reason': str(raw.get('node_reason') or raw.get('nodeReason') or '').strip(),
            'output_excerpt': summarize_preview_text(
                raw.get('output_excerpt') or raw.get('output') or '',
                max_chars=_TASK_RESULT_OUTPUT_MAX_CHARS,
            ),
            'output_ref': str(raw.get('output_ref') or raw.get('outputRef') or '').strip(),
            'check_result': summarize_preview_text(raw.get('check_result') or raw.get('checkResult') or '', max_chars=_TASK_RESULT_REASON_MAX_CHARS),
            'failure_reason': summarize_preview_text(raw.get('failure_reason') or raw.get('failureReason') or '', max_chars=_TASK_RESULT_REASON_MAX_CHARS),
        }
        normalized.append({key: value for key, value in item.items() if value})
        if len(normalized) >= max(1, int(limit or _TASK_MEMORY_MAX_IDS)):
            break
    return normalized


def is_internal_ceo_user_message(message: Any) -> bool:
    role = message_role(message)
    if role != 'user':
        return False
    metadata = message_metadata(message)
    return bool(metadata.get('heartbeat_internal')) or bool(metadata.get('cron_internal'))


def is_prompt_visible_message(message: Any) -> bool:
    role = message_role(message)
    if role not in {'system', 'user', 'assistant', 'tool'}:
        return False
    metadata = message_metadata(message)
    if metadata.get('history_visible') is False:
        return False
    # 失败回合的内部提示词被翻成 discarded（见 session_agent._TRANSCRIPT_STATE_DISCARDED
    # 与 _discard_internal_prompt_messages），不再进入可重放上下文。此处用字面量避免与
    # session_agent 形成循环导入；键名/取值与之保持一致。
    if str(metadata.get('_transcript_state') or '').strip().lower() == 'discarded':
        return False
    return metadata.get('prompt_visible') is not False


def injected_heartbeat_event_keys(session: Any) -> set[str]:
    """事件束已经进入会话上下文的 dedupe key 集合。

    心跳事件的消费点是"成功注入上下文"，不是回合成功；判据必须只有一份，否则
    session_agent 的注入查重与 session_service 的重投过滤会各自漂移。
    """
    keys: set[str] = set()
    for message in list(getattr(session, 'messages', []) or []):
        if not isinstance(message, dict):
            continue
        metadata = message_metadata(message)
        if str(metadata.get('internal_prompt_kind') or '').strip() != 'heartbeat_event_bundle':
            continue
        if not is_prompt_visible_message(message):
            continue
        raw = metadata.get('heartbeat_event_dedupe_keys')
        if isinstance(raw, (list, tuple, set)):
            for item in raw:
                key = str(item or '').strip()
                if key:
                    keys.add(key)
        elif isinstance(raw, str) and raw.strip():
            keys.add(raw.strip())
    return keys


def is_ui_visible_message(message: Any) -> bool:
    role = message_role(message)
    if role not in {'user', 'assistant', 'tool'}:
        return False
    metadata = message_metadata(message)
    if metadata.get('ui_visible') is False:
        return False
    if metadata.get('history_visible') is False:
        return False
    return not is_internal_ceo_user_message(message)


def is_history_visible_message(message: Any) -> bool:
    return is_ui_visible_message(message)


def _normalize_execution_snapshot(snapshot: Any) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict) or not snapshot:
        return None
    return dict(snapshot)


def _snapshot_compression(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        return {}
    raw = snapshot.get("compression")
    return dict(raw) if isinstance(raw, dict) else {}


def _snapshot_turns(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(snapshot, dict):
        return []
    return normalize_frontdoor_turns(snapshot.get("frontdoor_turns"))


def _snapshot_turn_tool_items(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for turn in _snapshot_turns(snapshot):
        for tool in list(turn.get("tools") or []):
            if isinstance(tool, dict):
                items.append(tool)
    return items


def _session_key_for_execution_sources(runtime_session: Any | None, persisted_session: Any | None) -> str:
    session_key = str(
        getattr(getattr(runtime_session, 'state', None), 'session_key', '')
        or getattr(persisted_session, 'key', '')
        or ''
    ).strip()
    return session_key


def _runtime_execution_snapshot(runtime_session: Any | None) -> tuple[dict[str, Any] | None, str]:
    if runtime_session is None:
        return None, ''
    snapshot_supplier = getattr(runtime_session, 'inflight_turn_snapshot', None)
    snapshot = snapshot_supplier() if callable(snapshot_supplier) else None
    normalized_snapshot = _normalize_execution_snapshot(snapshot)
    if normalized_snapshot is not None:
        return normalized_snapshot, 'live_runtime'
    paused_supplier = getattr(runtime_session, 'paused_execution_context_snapshot', None)
    paused_snapshot = paused_supplier() if callable(paused_supplier) else None
    normalized_paused = _normalize_execution_snapshot(paused_snapshot)
    if normalized_paused is not None:
        return normalized_paused, 'paused_execution'
    return None, ''


def resolve_execution_snapshot(
    runtime_session: Any | None,
    persisted_session: Any | None = None,
) -> tuple[dict[str, Any] | None, str]:
    runtime_snapshot, runtime_source = _runtime_execution_snapshot(runtime_session)
    if runtime_snapshot is not None:
        return runtime_snapshot, runtime_source
    session_key = _session_key_for_execution_sources(runtime_session, persisted_session)
    if session_key:
        paused_snapshot = read_paused_execution_context(session_key)
        normalized_paused = _normalize_execution_snapshot(paused_snapshot)
        if normalized_paused is not None:
            return normalized_paused, 'paused_execution'
    return None, ''


def _execution_snapshot_history_messages(snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
    normalized_snapshot = _normalize_execution_snapshot(snapshot)
    if normalized_snapshot is None:
        return []
    messages: list[dict[str, Any]] = []
    user_message = normalized_snapshot.get('user_message')
    if isinstance(user_message, dict):
        user_content = str(user_message.get('content') or '').strip()
        if user_content:
            messages.append({'role': 'user', 'content': user_content})
    assistant_message: dict[str, Any] = {'role': 'assistant'}
    assistant_text = summarize_preview_text(normalized_snapshot.get('assistant_text') or '', max_chars=480)
    if assistant_text:
        assistant_message['content'] = assistant_text
    turns = _snapshot_turns(normalized_snapshot)
    if turns:
        assistant_message['turns'] = turns
    compression = _snapshot_compression(normalized_snapshot)
    if compression:
        assistant_message['compression'] = compression
    if (
        assistant_message.get('content')
        or assistant_message.get('turns')
        or assistant_message.get('compression')
    ):
        messages.append(_history_entry_from_message(assistant_message))
    return messages


def _snapshot_has_material_live_history(
    snapshot: dict[str, Any] | None,
    *,
    require_active_stage: bool,
) -> bool:
    normalized_snapshot = _normalize_execution_snapshot(snapshot)
    if normalized_snapshot is None:
        return False
    if require_active_stage:
        return False
    assistant_text = str(normalized_snapshot.get('assistant_text') or '').strip()
    has_turns = bool(_snapshot_turns(normalized_snapshot))
    compression = _snapshot_compression(normalized_snapshot)
    has_compression = bool(str(compression.get('text') or '').strip() or str(compression.get('status') or '').strip())
    if has_turns or assistant_text or has_compression:
        return True
    return False


def _compact_task_meta_payload(message: dict[str, Any]) -> dict[str, Any] | None:
    metadata = message.get('metadata') if isinstance(message.get('metadata'), dict) else {}
    payload: dict[str, Any] = {}
    task_ids = _normalize_task_ids(metadata.get('task_ids'))
    if task_ids:
        payload['task_ids'] = task_ids
    source = str(metadata.get('source') or '').strip()
    if source:
        payload['source'] = source
    reason = str(metadata.get('reason') or '').strip()
    if reason:
        payload['reason'] = reason
    task_results = _normalize_task_results(metadata.get('task_results'))
    if task_results:
        payload['task_results'] = task_results
    return payload or None


def _compact_tool_trace_payload(message: dict[str, Any]) -> list[dict[str, str]]:
    summaries: list[dict[str, str]] = []
    for turn in list(message.get('turns') or []):
        if not isinstance(turn, dict):
            continue
        for item in list(turn.get('tools') or []):
            if not isinstance(item, dict):
                continue
            tool_name = str(item.get('tool_name') or 'tool').strip() or 'tool'
            status = str(item.get('status') or '').strip().lower()
            if status not in {'success', 'error'}:
                continue
            text = summarize_preview_text(
                item.get('output_text') or '',
                max_chars=_RECENT_HISTORY_TOOL_TEXT_MAX_CHARS,
            )
            if not text:
                continue
            summaries.append({'tool': tool_name, 'status': status, 'text': text})
    return summaries[-_RECENT_HISTORY_TOOL_TRACE_LIMIT:]


def _history_content_from_message(
    message: dict[str, Any],
) -> str:
    blocks: list[str] = []
    content = str(message.get('content') or '').strip()
    if content:
        blocks.append(content)
    task_meta = _compact_task_meta_payload(message)
    if task_meta is not None:
        lines = ['Task metadata:']
        task_ids = list(task_meta.get('task_ids') or [])
        if task_ids:
            lines.append(f"- task_ids: {', '.join(task_ids)}")
        if task_meta.get('source'):
            lines.append(f"- source: {task_meta['source']}")
        if task_meta.get('reason'):
            lines.append(f"- reason: {task_meta['reason']}")
        for result in list(task_meta.get('task_results') or [])[:2]:
            task_id = str(result.get('task_id') or '').strip()
            excerpt = summarize_preview_text(
                result.get('output_excerpt') or result.get('failure_reason') or result.get('check_result') or '',
                max_chars=_TASK_RESULT_REASON_MAX_CHARS,
            )
            if task_id and excerpt:
                lines.append(f"- {task_id}: {excerpt}")
        blocks.append('\n'.join(lines))
    tool_trace = _compact_tool_trace_payload(message)
    if tool_trace:
        lines = ['Recent tool results:']
        for item in tool_trace:
            lines.append(
                f"- {item.get('tool', 'tool')} ({item.get('status', 'info')}): {item.get('text', '')}"
            )
        blocks.append('\n'.join(lines))
    return '\n'.join(block for block in blocks if block).strip()


def _history_entry_from_message(message: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "role": str(message.get("role") or ""),
        "content": _history_content_from_message(message),
    }
    for key in ("tool_calls", "tool_call_id", "name", "turns", "compression"):
        if key in message:
            entry[key] = message[key]
    return entry


def transcript_messages(session: Any) -> list[dict[str, Any]]:
    return [
        item
        for item in list(getattr(session, 'messages', []) or [])
        if (
            message_role(item) in {'user', 'assistant'}
            and is_ui_visible_message(item)
        )
    ]


def _message_content_text(value: Any) -> str:
    if isinstance(value, dict):
        content = value.get("content")
    else:
        content = getattr(value, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or ""))
            else:
                parts.append(str(block or ""))
        return "\n".join(parts)
    return str(content or "")


def _internal_prompt_kind(value: Any) -> str:
    kind = str(message_metadata(value).get("internal_prompt_kind") or "").strip()
    if kind:
        return kind
    # 续跑基线（frontdoor_request_body_messages）只存 {role, content}、剥掉了 metadata，
    # 故按内容前缀识别内部提示词，使折叠对 warm 基线路径也生效。heartbeat 与 cron
    # 的规则/事件束都走同一判据；用 startswith 精确匹配，普通用户消息几乎不可能
    # 以这些运行时前缀开头，误判风险极低。
    text = _message_content_text(value).lstrip()
    if text.startswith("This is a background heartbeat") or text.startswith("# Heartbeat Rules"):
        return "heartbeat_rule"
    if text.startswith("[SESSION EVENTS]"):
        return "heartbeat_event_bundle"
    if text.startswith("你接收到了之前你定时的任务，如下："):
        return "cron_rule"
    if text.startswith("[CRON INTERNAL EVENT]"):
        return "cron_event_bundle"
    return ""


def internal_prompt_kind(value: Any) -> str:
    """Read the internal prompt kind with the same warm-baseline prefix fallback."""
    return _internal_prompt_kind(value)


_INTERNAL_RULE_PROMPT_KINDS: frozenset[str] = frozenset({"heartbeat_rule", "cron_rule"})


def is_internal_rule_prompt_record(message: Any) -> bool:
    """运行时注入的内部规则行（心跳稳定规则 / cron 提醒正文）——它不是本轮用户内容。

    线体角色合同把这类块落在 user 上，所以任何"末位是不是本轮用户回合"的判据都必须
    先跳过它，否则当前用户消息被当成已在历史里、不再追加，心跳/cron 的事件束就进不了
    请求体。事件束行（heartbeat_/cron_event_bundle）确实代表本轮用户内容，不在此列——
    同回合重投仍靠它挡住重复追加。
    """
    kind = str(message_metadata(message).get("internal_prompt_kind") or "").strip()
    return kind in _INTERNAL_RULE_PROMPT_KINDS


def trailing_turn_record(messages: list[Any] | None) -> dict[str, Any] | None:
    """从尾部回退到第一条不是内部规则行的记录；没有可用记录时返回 None。"""
    for message in reversed(list(messages or [])):
        if not isinstance(message, dict):
            continue
        if is_internal_rule_prompt_record(message):
            continue
        return dict(message)
    return None


def fold_internal_prompt_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """折叠重复的内部提示词消息（心跳/cron 的规则 system + 事件束 user）。

    内部提示词每一轮都重新注入，历史副本对模型没有任何增量信息：同一事件的事件束
    逐字节相同、规则文本也相同。实测单个失败会话里这类残骸可占请求上下文 ~39%
    （10 份心跳规则 + 10 份事件束，去重后各只有 2~3 个不同版本）。

    规则：同 ``(internal_prompt_kind, content)`` 的副本只保留**最后一份**，其余丢弃；
    非内部提示词消息（普通 user/assistant/tool）原样保留、相对顺序不变。同一事件的
    事件束渲染结果一致 → content 一致 → 天然按事件折叠；不同事件（节点/错误文本不同）
    content 不同 → 各自保留最后一份。失败回合的内部提示词已在上游被翻成 discarded
    并经 ``is_prompt_visible_message`` 排除，本函数只处理仍可见的成功回合残骸。
    """
    items = list(messages or [])
    last_index: dict[tuple[str, str], int] = {}
    for index, message in enumerate(items):
        kind = _internal_prompt_kind(message)
        if not kind:
            continue
        last_index[(kind, _message_content_text(message))] = index
    if not last_index:
        return items
    drop: set[int] = set()
    for index, message in enumerate(items):
        kind = _internal_prompt_kind(message)
        if not kind:
            continue
        if last_index.get((kind, _message_content_text(message))) != index:
            drop.add(index)
    if not drop:
        return items
    return [message for index, message in enumerate(items) if index not in drop]


def durable_frontdoor_request_body_messages(
    request_messages: list[dict[str, Any]] | None,
    *,
    drop_appendix: bool = True,
    families: frozenset[str] | set[str] | None = None,
    fold_internal: bool = True,
) -> list[dict[str, Any]]:
    """前门 durable 基线的唯一剥离实现；写入侧与恢复侧都调它。

    两侧原本各有一份实现，口径分叉（写入侧 fold 内部提示、丢图片附录、剥长期
    记忆快照；恢复侧不 fold、不丢附录、保留记忆快照）会让恢复匹配永远失败。
    差异全部显式成参数，调用侧按原行为传值——这是零语义统一，不是改判定。
    """
    from g3ku.runtime import image_retention
    from main.runtime import mid_insert as _mid_insert

    items = [item for item in list(request_messages or []) if isinstance(item, dict)]
    if drop_appendix:
        items = [item for item in items if not image_retention.is_appendix_message(item)]
    durable = strip_multimodal_blocks_from_message_records(
        _mid_insert.strip_for_stage(
            items,
            stage=_mid_insert.STAGE_DURABLE,
            lane=_mid_insert.LANE_FRONTDOOR,
            families=families,
        )
    )
    if fold_internal:
        durable = fold_internal_prompt_history(durable)
    return durable


def restorable_frontdoor_request_body_messages(
    request_messages: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """恢复侧口径：不 fold 内部提示、不丢图片附录、保留记忆快照。"""
    from main.runtime import mid_insert as _mid_insert

    return durable_frontdoor_request_body_messages(
        request_messages,
        drop_appendix=False,
        families={
            _mid_insert.KIND_LEGACY_RUNTIME_CONTRACT,
            _mid_insert.KIND_TURN_ONLY_NOTE,
        },
        fold_internal=False,
    )


def prompt_history_messages(session: Any) -> list[dict[str, Any]]:
    visible = [
        item
        for item in list(getattr(session, 'messages', []) or [])
        if is_prompt_visible_message(item)
    ]
    return fold_internal_prompt_history(visible)


def extract_live_raw_tail_context(
    session: Any | None,
    *,
    turn_limit: int = DEFAULT_LIVE_RAW_TAIL_TURNS,
) -> tuple[list[dict[str, Any]], str]:
    if session is None:
        return [], ''
    messages = transcript_messages(session)
    normalized_turns = max(1, int(turn_limit or DEFAULT_LIVE_RAW_TAIL_TURNS))
    if not messages:
        return [], 'transcript'
    turn_groups: list[list[dict[str, Any]]] = []
    pending_users: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get('role') or '').strip().lower()
        if role == 'user':
            pending_users.append(message)
            continue
        if role == 'assistant':
            if pending_users:
                turn_groups.append([*pending_users, message])
                pending_users = []
                continue
            turn_groups.append([message])
    if pending_users:
        turn_groups.append(list(pending_users))
    if not turn_groups:
        return [
            _history_entry_from_message(message)
            for message in messages
        ], 'transcript'
    selected_groups = turn_groups[-normalized_turns:]
    flattened = [message for group in selected_groups for message in group]
    return [
        _history_entry_from_message(message)
        for message in flattened
    ], 'transcript'


def extract_live_raw_tail(
    session: Any,
    *,
    turn_limit: int = DEFAULT_LIVE_RAW_TAIL_TURNS,
) -> list[dict[str, Any]]:
    return extract_live_raw_tail_context(session, turn_limit=turn_limit)[0]


def extract_execution_live_raw_tail(
    runtime_session: Any | None,
    persisted_session: Any | None,
    *,
    turn_limit: int = DEFAULT_LIVE_RAW_TAIL_TURNS,
    require_active_stage: bool,
) -> tuple[list[dict[str, Any]], str]:
    snapshot, source = resolve_execution_snapshot(runtime_session, persisted_session)
    normalized_snapshot = _normalize_execution_snapshot(snapshot)
    if _snapshot_has_material_live_history(
        normalized_snapshot,
        require_active_stage=require_active_stage,
    ):
        messages = _execution_snapshot_history_messages(normalized_snapshot)
        if messages:
            return messages, source
    if persisted_session is None:
        return [], ''
    return extract_live_raw_tail_context(persisted_session, turn_limit=turn_limit)


def _complete_transcript_turns(session: Any) -> list[list[dict[str, Any]]]:
    turns: list[list[dict[str, Any]]] = []
    current_users: list[dict[str, Any]] = []
    for raw in transcript_messages(session):
        role = str(raw.get("role") or "").strip().lower()
        if role == "user":
            current_users.append(raw)
            continue
        if role == "assistant" and current_users:
            turns.append([*current_users, raw])
            current_users = []
    return turns


def count_frontdoor_turns(session: Any) -> int:
    return len(_complete_transcript_turns(session))


def workspace_path() -> Path:
    override = env_workspace_dir()
    if override is not None:
        return override
    return Path(_ceo_config_snapshot().get('workspace_path') or Path.cwd()).resolve()


def new_web_ceo_session_id() -> str:
    return f"web:ceo-{uuid.uuid4().hex[:12]}"


def summarize_session_title(text: str, *, max_chars: int = 24) -> str:
    compact = " ".join(str(text or "").split()).strip()
    if not compact:
        return DEFAULT_CEO_SESSION_TITLE
    if len(compact) <= max_chars:
        return compact
    return f"{compact[: max_chars - 1].rstrip()}…"


_PREVIEW_MEDIA_RE = re.compile(r"!?\[[^\]]*\]\([^)]*\)")


def summarize_preview_text(text: str, *, max_chars: int = 96) -> str:
    # 预览是一行纯文本：图片/链接的 markdown 目标在这里没有意义，只会把
    # `![](D:\...)` 这种本地路径摊到会话列表上。
    stripped = _PREVIEW_MEDIA_RE.sub(" ", str(text or ""))
    compact = " ".join(stripped.split()).strip()
    if not compact:
        return ""
    if len(compact) <= max_chars:
        return compact
    return f"{compact[: max_chars - 1].rstrip()}…"


def _has_visible_message_content(content: Any) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(_has_visible_message_content(item) for item in content)
    if isinstance(content, dict):
        return any(_has_visible_message_content(value) for value in content.values())
    return content is not None


def latest_llm_output_at(session: Any) -> str:
    for item in reversed(list(getattr(session, "messages", []) or [])):
        if not is_history_visible_message(item):
            continue
        if message_role(item) != "assistant":
            continue
        content = item.get("content") if isinstance(item, dict) else getattr(item, "content", "")
        if not _has_visible_message_content(content):
            continue
        timestamp = str(item.get("timestamp") or getattr(item, "timestamp", "") or "").strip()
        if timestamp:
            return timestamp
    return ""


def main_runtime_depth_limits() -> dict[str, int]:
    return dict(_ceo_config_snapshot().get('depth_limits') or {
        "default_max_depth": DEFAULT_TASK_MAX_DEPTH,
        "hard_max_depth": DEFAULT_TASK_HARD_MAX_DEPTH,
    })


def normalize_task_defaults(
    payload: Any,
    *,
    default_max_depth: int,
    hard_max_depth: int,
) -> dict[str, int]:
    source = payload if isinstance(payload, dict) else {}
    raw_depth = source.get("max_depth", source.get("maxDepth", default_max_depth))
    try:
        max_depth = int(raw_depth)
    except (TypeError, ValueError):
        max_depth = int(default_max_depth)
    max_depth = max(0, min(max_depth, int(hard_max_depth)))
    return {"max_depth": max_depth}


def ceo_session_task_defaults_scope(metadata: Any) -> str:
    payload = metadata if isinstance(metadata, dict) else {}
    raw_scope = payload.get(SESSION_TASK_DEFAULTS_SCOPE_KEY, payload.get("taskDefaultsScope"))
    normalized_scope = str(raw_scope or "").strip().lower()
    if normalized_scope == SESSION_TASK_DEFAULTS_SCOPE_SESSION:
        return SESSION_TASK_DEFAULTS_SCOPE_SESSION
    return ""


def _normalize_model_chain_keys(raw: Any) -> list[str]:
    """会话链只做去重保序，不校验 key 是否存在：校验发生在写入口，读侧必须容忍失效项。"""
    if not isinstance(raw, (list, tuple)):
        return []
    keys: list[str] = []
    seen: set[str] = set()
    for item in raw:
        key = str(item or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    return keys


_SESSION_GROUP_REF_PREFIX = "group:"


def _session_ref_to_entry(ref: Any) -> dict[str, str] | None:
    """链记号（模型 key 或 group:<key>）→ route entry。与任务面板/模型页同一形状。"""
    text = str(ref or "").strip()
    if not text:
        return None
    if text.startswith(_SESSION_GROUP_REF_PREFIX):
        group_key = text[len(_SESSION_GROUP_REF_PREFIX):].strip()
        return {"type": "load_balance", "group_key": group_key} if group_key else None
    return {"type": "model", "model_key": text}


def _session_entry_to_ref(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""
    if str(entry.get("type") or "").strip() == "load_balance":
        return f"{_SESSION_GROUP_REF_PREFIX}{str(entry.get('group_key') or '').strip()}"
    return str(entry.get("model_key") or "").strip()


def _normalize_session_route_entries(source: dict[str, Any]) -> list[dict[str, str]]:
    """会话链归一成有序 route entries（含组槽位）。

    优先吃显式 `route_entries`；缺省时从 `model_keys`（可含 group: 记号）派生，旧纯 direct
    会话链因此零迁移。只做形状归一与去重保序，存在性校验在写入口。
    """
    raw_entries = source.get("route_entries", source.get("routeEntries"))
    if isinstance(raw_entries, (list, tuple)):
        items: list[Any] = list(raw_entries)
    else:
        items = [_session_ref_to_entry(ref) for ref in _normalize_model_chain_keys(source.get("model_keys", source.get("modelKeys")))]
    entries: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        if isinstance(item, dict):
            entry_type = str(item.get("type") or "model").strip().lower().replace("-", "_")
            if entry_type == "load_balance":
                group_key = str(item.get("group_key", item.get("groupKey")) or "").strip()
                entry = {"type": "load_balance", "group_key": group_key} if group_key else None
            else:
                model_key = str(item.get("model_key", item.get("modelKey")) or "").strip()
                entry = {"type": "model", "model_key": model_key} if model_key else None
        else:
            entry = _session_ref_to_entry(item)
        if not entry:
            continue
        identity = (entry["type"], entry.get("group_key") or entry.get("model_key") or "")
        if identity in seen:
            continue
        seen.add(identity)
        entries.append(entry)
    return entries


def normalize_model_selection(payload: Any) -> dict[str, Any]:
    """会话模型模式：默认模型链；指定模式下必须带非空模型 key。

    会话链以 `route_entries` 为权威（可含组槽位），`model_keys` 是同一链的记号视图（模型 key
    或 group:<key>），供前端渲染与旧客户端兼容。空链跟随 `models.roles.ceo`。固定模型与
    会话链互斥，由这里保证，不依赖调用方自觉。
    """
    source = payload if isinstance(payload, dict) else {}
    mode = str(source.get("mode", source.get("modelSelectionMode", "")) or "").strip().lower()
    model_key = str(source.get("model_key", source.get("modelKey", "")) or "").strip()
    if mode == SESSION_MODEL_SELECTION_MODE_MODEL and model_key:
        return {"mode": SESSION_MODEL_SELECTION_MODE_MODEL, "model_key": model_key, "model_keys": [], "route_entries": []}
    entries = _normalize_session_route_entries(source)
    refs = [_session_entry_to_ref(entry) for entry in entries]
    return {"mode": SESSION_MODEL_SELECTION_MODE_CHAIN, "model_key": "", "model_keys": refs, "route_entries": entries}


def ceo_session_model_selection(metadata: Any) -> dict[str, Any]:
    source = metadata if isinstance(metadata, dict) else {}
    return normalize_model_selection(source.get(SESSION_MODEL_SELECTION_KEY))


def ceo_session_pinned_model_key(metadata: Any) -> str:
    selection = ceo_session_model_selection(metadata)
    if selection["mode"] != SESSION_MODEL_SELECTION_MODE_MODEL:
        return ""
    return selection["model_key"]


def ceo_session_model_chain_keys(metadata: Any) -> list[str]:
    """会话链的原始 key 列表；空列表表示该会话跟随全局角色链。"""
    selection = ceo_session_model_selection(metadata)
    if selection["mode"] != SESSION_MODEL_SELECTION_MODE_CHAIN:
        return []
    return list(selection.get("model_keys") or [])


def ceo_session_model_route_entries(metadata: Any) -> list[dict[str, str]]:
    """会话链的有序 route entries（含组槽位）；空表示跟随全局。前门据此建会话 route plan。"""
    selection = ceo_session_model_selection(metadata)
    if selection["mode"] != SESSION_MODEL_SELECTION_MODE_CHAIN:
        return []
    return [dict(entry) for entry in list(selection.get("route_entries") or []) if isinstance(entry, dict)]


def normalize_ceo_metadata(
    metadata: Any,
    *,
    session_key: str,
    depth_limits: dict[str, int] | None = None,
) -> dict[str, Any]:
    payload = dict(metadata or {}) if isinstance(metadata, dict) else {}
    payload.pop("frontdoor_context", None)
    payload.pop("last_task_memory", None)
    payload.pop("lastTaskMemory", None)
    raw_task_defaults = payload.pop("task_defaults", payload.pop("taskDefaults", None))
    task_defaults_scope = ceo_session_task_defaults_scope(payload)
    payload.pop(SESSION_TASK_DEFAULTS_SCOPE_KEY, None)
    payload.pop("taskDefaultsScope", None)
    title = str(payload.get("title") or "").strip() or DEFAULT_CEO_SESSION_TITLE
    preview_text = summarize_preview_text(payload.get("last_preview_text") or payload.get("preview_text") or "")
    resolved_depth_limits = dict(depth_limits or main_runtime_depth_limits())
    if str(session_key or "").startswith("web:"):
        memory_scope = normalize_memory_scope(
            payload.get("memory_scope"),
            fallback_channel=DEFAULT_WEB_MEMORY_SCOPE["channel"],
            fallback_chat_id=DEFAULT_WEB_MEMORY_SCOPE["chat_id"],
        )
    else:
        memory_scope = normalize_memory_scope(payload.get("memory_scope"), fallback_session_key=session_key)
    normalized = {
        **payload,
        "title": title,
        "last_preview_text": preview_text,
        "memory_scope": memory_scope,
    }
    if task_defaults_scope == SESSION_TASK_DEFAULTS_SCOPE_SESSION:
        normalized["task_defaults"] = normalize_task_defaults(
            raw_task_defaults,
            default_max_depth=int(resolved_depth_limits.get("default_max_depth", DEFAULT_TASK_MAX_DEPTH) or DEFAULT_TASK_MAX_DEPTH),
            hard_max_depth=int(resolved_depth_limits.get("hard_max_depth", DEFAULT_TASK_HARD_MAX_DEPTH) or DEFAULT_TASK_HARD_MAX_DEPTH),
        )
        normalized[SESSION_TASK_DEFAULTS_SCOPE_KEY] = SESSION_TASK_DEFAULTS_SCOPE_SESSION
    model_selection = normalize_model_selection(payload.get(SESSION_MODEL_SELECTION_KEY))
    # 只在确有指定模型或确有会话链时落键，避免给每个会话写入恒等的 chain 记录。
    if model_selection["mode"] == SESSION_MODEL_SELECTION_MODE_MODEL or model_selection["model_keys"]:
        normalized[SESSION_MODEL_SELECTION_KEY] = model_selection
    else:
        normalized.pop(SESSION_MODEL_SELECTION_KEY, None)
    return normalized


def ceo_session_reply_seq(session: Any) -> int:
    """会话的可见回复序号；缺省 0，落盘的字符串也归一成 int。

    只由「写入/覆盖一条可见 assistant 行」的落盘车道推进（见
    `bump_ceo_session_reply_seq`）；用户消息、编辑、删除、压缩、暂停归档都不动。
    """
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict):
        return 0
    try:
        return max(0, int(metadata.get(SESSION_REPLY_SEQ_KEY) or 0))
    except (TypeError, ValueError):
        return 0


def bump_ceo_session_reply_seq(session: Any) -> int:
    """把会话的可见回复序号 +1 并写回 metadata，返回新值。

    调用方必须保证这次 +1 与它要落盘的那条 assistant 行进同一次
    `sessions.save()`：序号是未读判据的唯一来源，先落行后 bump 会漏掉
    「行到了、序号没到」的那一次刷新。异常由调用方包住，不允许打断回合。
    """
    next_seq = ceo_session_reply_seq(session) + 1
    metadata = dict(getattr(session, "metadata", {}) or {})
    metadata[SESSION_REPLY_SEQ_KEY] = next_seq
    session.metadata = metadata
    return next_seq


def ensure_ceo_session_metadata(session: Any) -> bool:
    normalized = normalize_ceo_metadata(
        getattr(session, "metadata", None),
        session_key=str(getattr(session, "key", "") or ""),
    )
    current = getattr(session, "metadata", None)
    if current == normalized:
        return False
    session.metadata = normalized
    return True


def update_ceo_session_after_turn(
    session: Any,
    *,
    user_text: str,
    assistant_text: str,
    route_kind: str | None = None,
) -> bool:
    changed = ensure_ceo_session_metadata(session)
    metadata = dict(getattr(session, "metadata", {}) or {})
    if metadata.get("title") == DEFAULT_CEO_SESSION_TITLE and str(user_text or "").strip():
        next_title = summarize_session_title(user_text)
        if metadata.get("title") != next_title:
            metadata["title"] = next_title
            changed = True
    preview_source = str(assistant_text or "").strip() or str(user_text or "").strip()
    if preview_source:
        next_preview = summarize_preview_text(preview_source)
        if metadata.get("last_preview_text") != next_preview:
            metadata["last_preview_text"] = next_preview
            changed = True
    if 'frontdoor_context' in metadata:
        metadata.pop('frontdoor_context', None)
        changed = True
    if changed:
        session.metadata = metadata
    return changed


def upload_dir_for_session(session_id: str, *, create: bool = True) -> Path:
    safe_session = safe_filename(str(session_id or "web_shared").replace(":", "_")) or "web_shared"
    path = data_root() / WEB_CEO_UPLOAD_ROOT / safe_session
    return ensure_dir(path) if create else path


def _json_sidecar_path(root: Path, session_id: str, *, create: bool = True) -> Path:
    safe_session = safe_filename(str(session_id or "web_shared").replace(":", "_")) or "web_shared"
    directory = ensure_dir(root) if create else root
    return directory / f"{safe_session}.json"


def inflight_snapshot_path_for_session(session_id: str, *, create: bool = True) -> Path:
    root = data_root() / WEB_CEO_INFLIGHT_ROOT
    return _json_sidecar_path(root, session_id, create=create)


def paused_execution_context_path_for_session(session_id: str, *, create: bool = True) -> Path:
    root = data_root() / WEB_CEO_PAUSED_ROOT
    return _json_sidecar_path(root, session_id, create=create)


def completed_continuity_snapshot_path_for_session(session_id: str, *, create: bool = True) -> Path:
    root = data_root() / WEB_CEO_CONTINUITY_ROOT
    return _json_sidecar_path(root, session_id, create=create)


def actual_request_dir_for_session(session_id: str, *, create: bool = True) -> Path:
    safe_session = safe_filename(str(session_id or "web_shared").replace(":", "_")) or "web_shared"
    root = data_root() / WEB_CEO_REQUEST_ROOT
    directory = root / safe_session
    return ensure_dir(directory) if create else directory


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    directory = ensure_dir(path.parent)
    # Keep the temp suffix short: the full artifact name plus a 32-char uuid can
    # push the temp path past the 260-char Windows MAX_PATH limit (long paths
    # disabled), where open() fails with FileNotFoundError even though the
    # parent directory exists.
    temp_path = directory / f"{path.name}.{uuid.uuid4().hex[:12]}.tmp"
    try:
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        temp_path.replace(path)
    except BaseException:
        # Failed writes used to leak `.tmp` files next to every artifact they
        # retried; the manager's transcript rewrite path cleans up and re-raises.
        temp_path.unlink(missing_ok=True)
        raise


def _normalized_name_list(values: Any) -> list[str]:
    normalized: list[str] = []
    for raw in list(values or []):
        name = str(raw or "").strip()
        if not name or name in normalized:
            continue
        normalized.append(name)
    return normalized


def _normalized_skill_roster_epoch(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _normalized_message_records(values: Any) -> list[dict[str, Any]]:
    return [dict(item) for item in list(values or []) if isinstance(item, dict)]


def _normalized_image_ledger(values: Any) -> list[dict[str, Any]]:
    from g3ku.runtime.image_retention import normalize_ledger

    return normalize_ledger(values)


def _normalized_image_anchor(value: Any) -> int | None:
    return int(value) if isinstance(value, int) and value >= 0 else None


def strip_multimodal_blocks_from_message_records(values: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw in list(values or []):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        content = item.get("content")
        if isinstance(content, list):
            text_parts: list[str] = []
            has_multimodal_block = False
            for block in content:
                if isinstance(block, str):
                    text = block.strip()
                    if text:
                        text_parts.append(text)
                    continue
                if not isinstance(block, dict):
                    continue
                block_type = str(block.get("type") or "").strip().lower()
                if block_type in {"image_url", "input_image", "file", "input_file"}:
                    has_multimodal_block = True
                    continue
                text_value = block.get("text", block.get("content", ""))
                if isinstance(text_value, str) and text_value.strip():
                    text_parts.append(text_value.strip())
            if has_multimodal_block:
                item["content"] = "\n".join(text_parts).strip()
        normalized.append(item)
    return normalized


def _truncate_nested_strings(value: Any, *, max_chars: int = 512) -> Any:
    if isinstance(value, str):
        text = str(value or "")
        if len(text) <= max_chars:
            return text
        return summarize_preview_text(text, max_chars=max_chars)
    if isinstance(value, dict):
        return {
            str(key): _truncate_nested_strings(item, max_chars=max_chars)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_truncate_nested_strings(item, max_chars=max_chars) for item in value]
    return value


def _contains_inline_multimodal_payload(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower().startswith("data:image/")
    if isinstance(value, list):
        return any(_contains_inline_multimodal_payload(item) for item in value)
    if not isinstance(value, dict):
        return False
    block_type = str(value.get("type") or "").strip().lower()
    if block_type in {"image_url", "input_image", "file", "input_file"}:
        return True
    return any(_contains_inline_multimodal_payload(item) for item in value.values())


def _payload_item_count(value: Any) -> int:
    if isinstance(value, list):
        return len(value)
    if value in (None, "", [], {}):
        return 0
    return 1


def _summarize_provider_request_body_for_artifact(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    payload = dict(value or {})
    summary: dict[str, Any] = {
        "input_count": _payload_item_count(payload.get("input")),
        "tools_count": _payload_item_count(payload.get("tools")),
        "contains_multimodal": _contains_inline_multimodal_payload(payload),
    }
    for key in ("model", "prompt_cache_key", "tool_choice", "parallel_tool_calls", "store"):
        raw = payload.get(key)
        if raw in (None, "", [], {}):
            continue
        summary[str(key)] = _truncate_nested_strings(raw, max_chars=160)
    text_payload = payload.get("text")
    if isinstance(text_payload, dict) and text_payload:
        summary["text"] = _truncate_nested_strings(text_payload, max_chars=160)
    return summary


def _summarize_request_messages_for_artifact(values: Any) -> list[dict[str, Any]]:
    stripped = strip_multimodal_blocks_from_message_records(values)
    return [
        _truncate_nested_strings(dict(item), max_chars=512)
        for item in stripped
        if isinstance(item, dict)
    ]


def _degraded_frontdoor_actual_request_record(record: dict[str, Any], *, reason: str) -> dict[str, Any]:
    degraded = dict(record or {})
    degraded.pop("messages", None)
    degraded["artifact_persistence_mode"] = "memory_guard_degraded"
    degraded["artifact_persistence_reason"] = str(reason or "memory_error").strip() or "memory_error"
    degraded["request_messages"] = _summarize_request_messages_for_artifact(
        degraded.get("request_messages")
    )
    degraded["provider_request_body_summary"] = _summarize_provider_request_body_for_artifact(
        degraded.get("provider_request_body")
    )
    degraded["provider_request_body"] = {}
    return degraded


def _minimal_frontdoor_actual_request_record(record: dict[str, Any], *, reason: str) -> dict[str, Any]:
    return {
        "type": str(record.get("type") or "").strip(),
        "request_kind": str(record.get("request_kind") or "").strip(),
        "request_lane": str(record.get("request_lane") or "").strip(),
        "session_key": str(record.get("session_key") or "").strip(),
        "session_id": str(record.get("session_id") or "").strip(),
        "request_id": str(record.get("request_id") or "").strip(),
        "turn_id": str(record.get("turn_id") or "").strip(),
        "created_at": str(record.get("created_at") or "").strip(),
        "persisted_at": str(record.get("persisted_at") or "").strip(),
        "provider_model": str(record.get("provider_model") or "").strip(),
        "prompt_cache_key_hash": str(record.get("prompt_cache_key_hash") or "").strip(),
        "actual_request_hash": str(record.get("actual_request_hash") or "").strip(),
        "actual_request_message_count": int(record.get("actual_request_message_count") or 0),
        "actual_tool_schema_hash": str(record.get("actual_tool_schema_hash") or "").strip(),
        "frontdoor_history_shrink_reason": str(record.get("frontdoor_history_shrink_reason") or "").strip(),
        "frontdoor_token_preflight_diagnostics": dict(
            record.get("frontdoor_token_preflight_diagnostics") or {}
        ),
        "observed_input_truth": dict(record.get("observed_input_truth") or {}),
        "usage": dict(record.get("usage") or {}),
        "tool_schemas": [
            dict(item)
            for item in list(record.get("tool_schemas") or [])
            if isinstance(item, dict)
        ],
        "request_messages": _summarize_request_messages_for_artifact(record.get("request_messages")),
        "provider_request_body": {},
        "provider_request_body_summary": _summarize_provider_request_body_for_artifact(
            record.get("provider_request_body")
        ),
        "artifact_persistence_mode": "memory_guard_minimal",
        "artifact_persistence_reason": str(reason or "memory_error_minimal").strip()
        or "memory_error_minimal",
    }


def _normalized_completed_continuity_snapshot(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or not payload:
        return None
    updated_at = str(payload.get("updated_at") or "").strip() or datetime.now().isoformat()
    source_reason = str(payload.get("source_reason") or "").strip()
    if source_reason not in _CONTINUITY_ALLOWED_SOURCE_REASONS:
        source_reason = ""
    shrink_reason = str(payload.get("frontdoor_history_shrink_reason") or "").strip()
    if shrink_reason not in _CONTINUITY_ALLOWED_SHRINK_REASONS:
        shrink_reason = ""
    restore_source = str(payload.get("frontdoor_restore_source") or "none").strip() or "none"
    if restore_source not in _CONTINUITY_ALLOWED_RESTORE_SOURCES:
        restore_source = "none"
    baseline_sync_decision = str(payload.get("frontdoor_baseline_sync_decision") or "").strip()
    if baseline_sync_decision not in _CONTINUITY_ALLOWED_BASELINE_SYNC_DECISIONS:
        baseline_sync_decision = ""
    normalized = {
        "frontdoor_request_body_messages": strip_multimodal_blocks_from_message_records(
            payload.get("frontdoor_request_body_messages")
        ),
        "frontdoor_history_shrink_reason": shrink_reason,
        "frontdoor_token_preflight_diagnostics": dict(payload.get("frontdoor_token_preflight_diagnostics") or {}),
        "frontdoor_actual_request_path": str(payload.get("frontdoor_actual_request_path") or "").strip(),
        "frontdoor_actual_request_history": _normalized_message_records(payload.get("frontdoor_actual_request_history")),
        "frontdoor_turns": normalize_frontdoor_turns(payload.get("frontdoor_turns")),
        "compression_state": dict(payload.get("compression_state") or {}),
        "semantic_context_state": dict(payload.get("semantic_context_state") or {}),
        "capability_snapshot_exposure_revision": str(payload.get("capability_snapshot_exposure_revision") or "").strip(),
        "visible_tool_ids": _normalized_name_list(payload.get("visible_tool_ids")),
        "visible_skill_ids": _normalized_name_list(payload.get("visible_skill_ids")),
        # 一次性提示的台账：这份载荷是白名单装配的，不在这儿列出就永远落不了盘，
        # 于是每次重启都会把已经宣布过的技能再宣布一遍。
        "skill_roster_notice_context": normalize_skill_roster_notice_context(
            payload.get("skill_roster_notice_context")
        ),
        # 入参暂存（`reuse_args` 的可复用面）。这份载荷是白名单装配的：不在这儿列出来就
        # 永远落不了盘，重启后模型填 reuse_args 只会读到"没有可复用入参"。跳序必须与条目
        # 同刻存：少了跳序，重启后第一跳就把刚暂存的那份判成过期。
        "tool_arg_stash": normalize_tool_arg_stash(payload.get("tool_arg_stash")),
        "tool_arg_stash_hop": int(payload.get("tool_arg_stash_hop") or 0),
        # 每跳的观测读数（在场三档 / 清扫计数）。这份载荷是白名单装配的：不列出来就落不了盘，
        # 而 CEO-only 回合没有 task/node 帧、请求工件里也只有 request_messages。
        "frontdoor_selection_debug": dict(payload.get("frontdoor_selection_debug") or {}),
        "provider_tool_schema_names": _normalized_name_list(payload.get("provider_tool_schema_names")),
        # 图片保留台账与附录锚点：白名单装配，不列出来就落不了盘，重启后像素无法重展开。
        "frontdoor_image_ledger": _normalized_image_ledger(payload.get("frontdoor_image_ledger")),
        "frontdoor_image_anchor": _normalized_image_anchor(payload.get("frontdoor_image_anchor")),
        # 钉进头部的静态声明原文与重印代数。同样是白名单装配：不列出来就落不了盘，
        # 于是重启后第一跳按当轮可见集重渲头部，头部一改身后全部前缀重付。
        # 原文不 strip——那是上一跳真发出去的字节。
        "pinned_contract_text": str(payload.get("pinned_contract_text") or ""),
        "pinned_contract_revision": str(payload.get("pinned_contract_revision") or "").strip(),
        "pinned_contract_skill_ids": _normalized_name_list(payload.get("pinned_contract_skill_ids")),
        "skill_roster_epoch": _normalized_skill_roster_epoch(payload.get("skill_roster_epoch")),
        # 白名单装配：不在这儿列出来的键永远落不了盘（钉住头部那四个键就是这么补的）。
        "pinned_tool_bundle_path": str(payload.get("pinned_tool_bundle_path") or "").strip(),
        "pinned_tool_bundle_revision": str(payload.get("pinned_tool_bundle_revision") or "").strip(),
        "frontdoor_restore_source": restore_source,
        "frontdoor_baseline_sync_decision": baseline_sync_decision,
        "updated_at": updated_at,
        "source_reason": source_reason,
    }
    return normalized


def persist_frontdoor_actual_request(session_id: str, *, payload: dict[str, Any]) -> dict[str, Any]:
    key = str(session_id or "").strip()
    if not key:
        return {}
    directory = actual_request_dir_for_session(key, create=True)
    created_at = str(payload.get("created_at") or datetime.now().isoformat()).strip() or datetime.now().isoformat()
    persisted_at = datetime.now().isoformat()
    request_id = str(payload.get("request_id") or f"frontdoor-request-{uuid.uuid4().hex[:12]}").strip()
    timestamp_slug = datetime.now().strftime("%Y%m%dT%H%M%S_%f")
    path = directory / f"{timestamp_slug}_{safe_filename(request_id) or request_id}.json"
    record = {
        **dict(payload or {}),
        "session_id": key,
        "request_id": request_id,
        "created_at": created_at,
        "persisted_at": persisted_at,
    }
    record.pop("messages", None)
    record["artifact_persistence_mode"] = "full"
    try:
        _atomic_write_json(path, record)
    except MemoryError:
        degraded_record = _degraded_frontdoor_actual_request_record(record, reason="memory_error")
        try:
            _atomic_write_json(path, degraded_record)
            record = degraded_record
        except MemoryError:
            minimal_record = _minimal_frontdoor_actual_request_record(
                record,
                reason="memory_error_minimal",
            )
            _atomic_write_json(path, minimal_record)
            record = minimal_record
    try:
        _frontdoor_artifact_persist_count[key] = _frontdoor_artifact_persist_count.get(key, 0) + 1
        if _frontdoor_artifact_persist_count[key] % FRONTDOOR_REQUEST_ARTIFACT_PRUNE_INTERVAL == 1:
            pruned = prune_frontdoor_actual_request_artifacts(key)
            if pruned:
                logger.info(
                    "Pruned {} unreferenced frontdoor actual-request artifact(s) for session {}",
                    pruned,
                    key,
                )
    except Exception as exc:
        logger.warning(
            "Frontdoor artifact pruning failed for session {}: {}",
            key,
            exc,
        )
    return {
        "request_id": request_id,
        "created_at": created_at,
        "persisted_at": persisted_at,
        "path": str(path.resolve()),
        "turn_id": str(record.get("turn_id") or "").strip(),
        "prompt_cache_key_hash": str(record.get("prompt_cache_key_hash") or "").strip(),
        "actual_request_hash": str(record.get("actual_request_hash") or "").strip(),
        "actual_request_message_count": int(record.get("actual_request_message_count") or 0),
        "actual_tool_schema_hash": str(record.get("actual_tool_schema_hash") or "").strip(),
        "provider_model": str(record.get("provider_model") or "").strip(),
    }


def clear_actual_request_history(session_id: str) -> None:
    request_dir = actual_request_dir_for_session(session_id, create=False)
    if request_dir.exists():
        shutil.rmtree(request_dir, ignore_errors=True)
    _frontdoor_artifact_persist_count.pop(str(session_id or "").strip(), None)
    _usage_index_drop(str(session_id or "").strip())


def _referenced_request_artifact_paths(session_id: str) -> set[str]:
    """Collect artifact paths still referenced by restorable sidecars."""
    directory = actual_request_dir_for_session(session_id, create=False)
    if not directory.exists():
        return set()
    try:
        root = directory.resolve()
    except Exception:
        return set()
    referenced: set[str] = set()
    for reader in (
        read_inflight_turn_snapshot,
        read_paused_execution_context,
        read_completed_continuity_snapshot,
    ):
        try:
            payload = reader(session_id)
        except Exception:
            payload = None
        if not payload:
            continue

        def walk(value: Any) -> None:
            if isinstance(value, dict):
                for item in value.values():
                    walk(item)
                return
            if isinstance(value, list):
                for item in value:
                    walk(item)
                return
            if not isinstance(value, str):
                return
            text = value.strip()
            if not text.endswith(".json") or len(text) > 2048:
                return
            try:
                candidate = Path(text).resolve()
            except Exception:
                return
            if candidate.parent == root:
                referenced.add(str(candidate))

        walk(payload)
    return referenced


def prune_frontdoor_actual_request_artifacts(
    session_id: str,
    *,
    keep: int = FRONTDOOR_REQUEST_ARTIFACT_KEEP,
) -> int:
    """Delete old unreferenced per-request artifacts, newest `keep` stay on disk.

    Continuity restore only needs the artifacts the sidecars reference plus the
    recent send ladder, so pruning older unreferenced files bounds disk use
    without removing any restore or forensic source of truth.
    """
    key = str(session_id or "").strip()
    if not key or keep <= 0:
        return 0
    directory = actual_request_dir_for_session(key, create=False)
    if not directory.exists():
        return 0
    paths = sorted(directory.glob("*.json"), key=lambda item: item.name, reverse=True)
    if len(paths) <= keep:
        return 0
    referenced = _referenced_request_artifact_paths(key)
    deleted = 0
    for artifact_path in paths[keep:]:
        try:
            if str(artifact_path.resolve()) in referenced:
                continue
            artifact_path.unlink()
            deleted += 1
        except Exception:
            continue
    return deleted


def _usage_session_lock(session_id: str) -> threading.Lock:
    with _USAGE_INDEX_LOCK:
        lock = _USAGE_SESSION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _USAGE_SESSION_LOCKS[session_id] = lock
        return lock


def _usage_index_get(session_id: str) -> dict[str, Any] | None:
    """按最近使用顺序取出索引条目；LRU 顺序在读取时刷新。"""
    with _USAGE_INDEX_LOCK:
        entry = _USAGE_INDEX.pop(session_id, None)
        if entry is not None:
            _USAGE_INDEX[session_id] = entry
        return entry


def _usage_index_store(
    session_id: str,
    directory: str,
    files: dict[str, tuple[int, int]],
    records: dict[str, Any],
) -> None:
    with _USAGE_INDEX_LOCK:
        _USAGE_INDEX.pop(session_id, None)
        _USAGE_INDEX[session_id] = {"dir": directory, "files": files, "records": records}
        while len(_USAGE_INDEX) > _USAGE_INDEX_CAP:
            _USAGE_INDEX.pop(next(iter(_USAGE_INDEX)), None)


def _usage_index_drop(session_id: str) -> None:
    with _USAGE_INDEX_LOCK:
        _USAGE_INDEX.pop(session_id, None)


def reset_turn_usage_index() -> None:
    """测试用：清空进程内工件用量索引。"""
    with _USAGE_INDEX_LOCK:
        _USAGE_INDEX.clear()
        _USAGE_SESSION_LOCKS.clear()


def _scan_request_artifact_files(directory: Path) -> dict[str, tuple[int, int]] | None:
    """只 stat 目录项，不读文件内容；目录不可读时返回 None。"""
    files: dict[str, tuple[int, int]] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".json"):
                    continue
                try:
                    if not entry.is_file():
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                files[name] = (int(stat.st_size), int(stat.st_mtime_ns))
    except OSError:
        return None
    return files


def _load_request_artifact_usage(path: Path) -> tuple[str, dict[str, Any]] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(record, dict):
        return None
    turn_id = str(record.get("turn_id") or "").strip()
    usage = record.get("usage")
    if not turn_id or not isinstance(usage, dict):
        return None
    return turn_id, usage


def _merge_artifact_usage(
    turns: dict[str, dict[str, int]],
    turn_id: str,
    usage: dict[str, Any],
) -> bool:
    try:
        deltas = {field: int(usage.get(field) or 0) for field in _USAGE_ACCUM_FIELDS}
        has_thinking = "thinking_tokens" in usage
        thinking_delta = int(usage.get("thinking_tokens") or 0) if has_thinking else 0
    except (TypeError, ValueError):
        return False
    entry = turns.get(turn_id)
    if entry is None:
        entry = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_hit_tokens": 0,
            "call_count": 0,
        }
        turns[turn_id] = entry
    for field, delta in deltas.items():
        entry[field] += delta
    entry["call_count"] += 1
    if has_thinking:
        # 只在 provider 上报过的那几条请求上建键：续跑轮由这份聚合值认领累计器，
        # 缺键与 0 的区分不能在这里丢掉。
        entry["thinking_tokens"] = int(entry.get("thinking_tokens") or 0) + thinking_delta
    return True


def _artifact_usage_record(path: Path) -> tuple[str, dict[str, int]] | None:
    """单个工件自己的那份贡献；解析不出或并不进用量表时返回 None。"""
    record = _load_request_artifact_usage(path)
    if record is None:
        return None
    single: dict[str, dict[str, int]] = {}
    if not _merge_artifact_usage(single, *record):
        return None
    turn_id, entry = next(iter(single.items()))
    return turn_id, entry


def _sum_artifact_usage_records(records: dict[str, Any]) -> dict[str, dict[str, int]]:
    """按存活文件现求和；`thinking_tokens` 的缺键与 0 仍然由各文件自己带出来。"""
    turns: dict[str, dict[str, int]] = {}
    for record in records.values():
        if not record:
            continue
        turn_id, entry = record
        target = turns.get(turn_id)
        if target is None:
            turns[turn_id] = dict(entry)
            continue
        for field, value in entry.items():
            target[field] = int(target.get(field) or 0) + int(value or 0)
    return turns


def _visible_turn_usage(turns: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    # 逐条复制值对象：调用方（快照、续跑认领）可能把条目挂进自己的结构，
    # 不能让它和进程内索引共享同一个 dict。
    return {
        turn_id: dict(entry)
        for turn_id, entry in turns.items()
        if any(entry.get(field) for field in _USAGE_ACCUM_FIELDS)
    }


def read_session_turn_token_usage(session_id: str) -> dict[str, dict[str, int]]:
    """按 turn_id 聚合会话已持久化的 frontdoor 请求 token 用量（历史轮次，供会话重载展示）。

    每个可见 frontdoor 模型调用会落一条请求快照（含 ``usage``），同一轮次可能多次调用，
    这里按 ``turn_id`` 求和。结果按请求目录的文件集缓存在进程内：首次全量解析，之后
    每次只对账新增与同名改写的文件；被剪掉的文件只丢它自己那份贡献，不读盘。解析在
    会话锁外完成，回写前确认没有别的线程写入更新的索引。
    """
    key = str(session_id or "").strip()
    if not key:
        return {}
    request_dir = actual_request_dir_for_session(key, create=False)
    if not request_dir.exists():
        _usage_index_drop(key)
        return {}
    files = _scan_request_artifact_files(request_dir)
    if files is None:
        return {}
    directory = str(request_dir)
    session_lock = _usage_session_lock(key)

    with session_lock:
        cached = _usage_index_get(key)
        same_dir = cached is not None and str(cached.get("dir") or "") == directory
        cached_files = dict(cached.get("files") or {}) if same_dir else {}
        cached_records = dict(cached.get("records") or {}) if same_dir else {}
        base_records: dict[str, Any] = {}
        parse_names: list[str] = sorted(files)
        if same_dir:
            rewritten = {
                name
                for name, state in cached_files.items()
                if name in files and files[name] != state
            }
            kept_names = [
                name
                for name in cached_files
                if name in files and name not in rewritten
            ]
            # 记录与文件集必须一一对应；对不上（缓存是别的形状写的）就整份重建。
            if all(name in cached_records for name in kept_names):
                base_records = {name: cached_records[name] for name in kept_names}
                parse_names = sorted((set(files) - set(cached_files)) | rewritten)

    records = base_records
    parsed = 0
    started = time.monotonic()
    for name in parse_names:
        record = _artifact_usage_record(request_dir / name)
        records[name] = record
        if record is not None:
            parsed += 1

    with session_lock:
        current = _usage_index_get(key)
        current_same_dir = current is not None and str(current.get("dir") or "") == directory
        current_files = dict(current.get("files") or {}) if current_same_dir else {}
        # 别的线程在解析期间写入过不同文件集时放弃回写：它的索引更新，
        # 下一次调用会按各自文件集重新对账。
        if not current_same_dir or current_files == cached_files:
            _usage_index_store(key, directory, dict(files), records)
        if parsed:
            logger.debug(
                "turn usage index: session={} files={} parsed={} indexed={} ms={:.1f}",
                key,
                len(files),
                parsed,
                len(_sum_artifact_usage_records(records)),
                (time.monotonic() - started) * 1000.0,
            )
    return _visible_turn_usage(_sum_artifact_usage_records(records))



def is_restorable_inflight_turn_snapshot(snapshot: Any) -> bool:
    if not isinstance(snapshot, dict) or not snapshot:
        return False
    status = str(snapshot.get("status") or "").strip().lower()
    if not status:
        return True
    return status in {"running", "paused"}


def read_inflight_turn_snapshot(session_id: str) -> dict[str, Any] | None:
    path = inflight_snapshot_path_for_session(session_id, create=False)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if is_restorable_inflight_turn_snapshot(payload) else None


def write_inflight_turn_snapshot(session_id: str, snapshot: dict[str, Any] | None) -> None:
    key = str(session_id or "").strip()
    if not key:
        return
    path = inflight_snapshot_path_for_session(key)
    if not isinstance(snapshot, dict) or not snapshot:
        path.unlink(missing_ok=True)
        return
    payload = dict(snapshot)
    payload["session_id"] = key
    payload["persisted_at"] = datetime.now().isoformat()
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def clear_inflight_turn_snapshot(session_id: str) -> None:
    path = inflight_snapshot_path_for_session(session_id, create=False)
    path.unlink(missing_ok=True)


def read_paused_execution_context(session_id: str) -> dict[str, Any] | None:
    path = paused_execution_context_path_for_session(session_id, create=False)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return payload if is_restorable_inflight_turn_snapshot(payload) else None


def write_paused_execution_context(session_id: str, snapshot: dict[str, Any] | None) -> None:
    key = str(session_id or "").strip()
    if not key:
        return
    path = paused_execution_context_path_for_session(key)
    if not isinstance(snapshot, dict) or not snapshot:
        path.unlink(missing_ok=True)
        return
    payload = dict(snapshot)
    payload["session_id"] = key
    payload["persisted_at"] = datetime.now().isoformat()
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def clear_paused_execution_context(session_id: str) -> None:
    path = paused_execution_context_path_for_session(session_id, create=False)
    path.unlink(missing_ok=True)


def read_completed_continuity_snapshot(session_id: str) -> dict[str, Any] | None:
    path = completed_continuity_snapshot_path_for_session(session_id, create=False)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return _normalized_completed_continuity_snapshot(payload)


def write_completed_continuity_snapshot(session_id: str, snapshot: dict[str, Any] | None) -> None:
    key = str(session_id or "").strip()
    if not key:
        return
    path = completed_continuity_snapshot_path_for_session(key)
    normalized = _normalized_completed_continuity_snapshot(snapshot)
    if normalized is None:
        path.unlink(missing_ok=True)
        return
    payload = dict(normalized)
    payload["session_id"] = key
    _atomic_write_json(path, payload)


def turn_boundary_dir_for_session(session_id: str, *, create: bool = True) -> Path:
    safe_session = safe_filename(str(session_id or "web_shared").replace(":", "_")) or "web_shared"
    directory = data_root() / WEB_CEO_TURN_BOUNDARY_ROOT / safe_session
    return ensure_dir(directory) if create else directory


def _turn_boundary_snapshot_paths(directory: Path, turn_id: str) -> list[Path]:
    safe_turn = safe_filename(str(turn_id or "").strip()) or str(turn_id or "").strip()
    if not safe_turn:
        return []
    return [directory / f"{safe_turn}.json.gz", directory / f"{safe_turn}.json"]


def _atomic_write_json_gz(path: Path, payload: dict[str, Any]) -> None:
    directory = ensure_dir(path.parent)
    # Same short-temp-suffix contract as _atomic_write_json (Windows MAX_PATH).
    temp_path = directory / f"{path.name}.{uuid.uuid4().hex[:12]}.tmp"
    try:
        with gzip.open(temp_path, "wt", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        temp_path.replace(path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _prune_turn_boundary_snapshots(directory: Path, *, keep: int = TURN_BOUNDARY_SNAPSHOT_KEEP) -> None:
    try:
        paths = sorted(
            list(directory.glob("*.json.gz")) + list(directory.glob("*.json")),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
    except Exception:
        return
    for stale in paths[max(1, int(keep or TURN_BOUNDARY_SNAPSHOT_KEEP)):]:
        try:
            stale.unlink()
        except Exception:
            continue


def write_turn_boundary_snapshot(session_id: str, turn_id: str, snapshot: dict[str, Any] | None) -> None:
    """Upsert 每轮连续性边界快照（编辑重发/Fork 的唯一截断数据源）。

    同一 turn 多次写入互相覆盖，轮末 finalize 的写入自然成为该轮终态；
    gzip 压缩落盘，只保留最近 ``TURN_BOUNDARY_SNAPSHOT_KEEP`` 轮。
    """
    key = str(session_id or "").strip()
    normalized_turn = str(turn_id or "").strip()
    if not key or not normalized_turn:
        return
    directory = turn_boundary_dir_for_session(key)
    paths = _turn_boundary_snapshot_paths(directory, normalized_turn)
    normalized = _normalized_completed_continuity_snapshot(snapshot)
    if normalized is None:
        for path in paths:
            path.unlink(missing_ok=True)
        return
    payload = dict(normalized)
    payload["session_id"] = key
    payload["turn_id"] = normalized_turn
    _atomic_write_json_gz(paths[0], payload)
    # 收敛历史明文残留（如有），保证一个 turn 只有一份最新快照。
    for legacy in paths[1:]:
        legacy.unlink(missing_ok=True)
    _prune_turn_boundary_snapshots(directory)


def read_turn_boundary_snapshot(session_id: str, turn_id: str) -> dict[str, Any] | None:
    key = str(session_id or "").strip()
    normalized_turn = str(turn_id or "").strip()
    if not key or not normalized_turn:
        return None
    directory = turn_boundary_dir_for_session(key, create=False)
    if not directory.exists():
        return None
    payload: Any = None
    gz_path, plain_path = _turn_boundary_snapshot_paths(directory, normalized_turn)
    if gz_path.exists():
        try:
            with gzip.open(gz_path, "rt", encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception:
            payload = None
    if payload is None and plain_path.exists():
        try:
            payload = json.loads(plain_path.read_text(encoding="utf-8"))
        except Exception:
            payload = None
    if not isinstance(payload, dict):
        return None
    return _normalized_completed_continuity_snapshot(payload)


def list_turn_boundary_snapshot_turn_ids(session_id: str) -> set[str]:
    """返回当前保留边界快照的 turn_id 集合（≤ KEEP 份）。

    标识只取文件名：turn_id 是 ``uuid4().hex``，``safe_filename`` 不会改写它，而逐个
    解压载荷只为读一个字段，在最坏的会话上实测约 23ms/份（KEEP=12 ⇒ 门槛帧一次 1.3s）。
    老数据里名字被消毒过的文件（含 ``:followup:`` 复合 turn_id，那类轮次现在也不写快照）
    解不出可匹配的名字，按"快照不在"处理，不会误给资格。
    """
    key = str(session_id or "").strip()
    if not key:
        return set()
    directory = turn_boundary_dir_for_session(key, create=False)
    if not directory.exists():
        return set()
    turn_ids: set[str] = set()
    for path in list(directory.glob("*.json.gz")) + list(directory.glob("*.json")):
        turn_id = path.name.split(".json")[0].strip()
        if turn_id:
            turn_ids.add(turn_id)
    return turn_ids


def clear_turn_boundary_snapshots(session_id: str, turn_ids: list[str] | None = None) -> None:
    key = str(session_id or "").strip()
    if not key:
        return
    directory = turn_boundary_dir_for_session(key, create=False)
    if not directory.exists():
        return
    if turn_ids is None:
        shutil.rmtree(directory, ignore_errors=True)
        return
    for turn_id in list(turn_ids or []):
        for path in _turn_boundary_snapshot_paths(directory, str(turn_id or "").strip()):
            try:
                path.unlink(missing_ok=True)
            except Exception:
                continue


def clear_completed_continuity_snapshot(session_id: str) -> None:
    path = completed_continuity_snapshot_path_for_session(session_id, create=False)
    path.unlink(missing_ok=True)


def _decode_inflight_session_id(path: Path, snapshot: dict[str, Any] | None = None) -> str:
    payload = snapshot if isinstance(snapshot, dict) else {}
    raw = str(payload.get("session_id") or payload.get("session_key") or "").strip()
    if raw.startswith("web:"):
        return raw
    stem = str(path.stem or "").strip()
    if stem.startswith("web_"):
        return f"web:{stem[4:]}"
    return ""


def list_inflight_web_ceo_sessions() -> dict[str, dict[str, Any]]:
    root = data_root() / WEB_CEO_INFLIGHT_ROOT
    if not root.exists():
        return {}
    items: dict[str, dict[str, Any]] = {}
    for path in root.glob("*.json"):
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not is_restorable_inflight_turn_snapshot(snapshot):
            continue
        session_id = _decode_inflight_session_id(path, snapshot)
        if not session_id:
            continue
        items[session_id] = snapshot
    return items


def _inflight_user_message(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict):
        return None
    user_message = snapshot.get("user_message")
    return user_message if isinstance(user_message, dict) else None


def _inflight_preview_text(snapshot: dict[str, Any] | None) -> str:
    user_message = _inflight_user_message(snapshot)
    if user_message is not None:
        preview = summarize_preview_text(user_message.get("content") or "")
        if preview:
            return preview
    assistant_preview = summarize_preview_text((snapshot or {}).get("assistant_text") or "")
    if assistant_preview:
        return assistant_preview
    for item in reversed(_snapshot_turn_tool_items(snapshot)):
        preview = summarize_preview_text(item.get("output_text") or "")
        if preview:
            return preview
    return ""


def _inflight_updated_at(snapshot: dict[str, Any] | None) -> str:
    if not isinstance(snapshot, dict):
        return ""
    candidates: list[str] = []
    user_message = _inflight_user_message(snapshot)
    if user_message is not None:
        timestamp = str(user_message.get("timestamp") or "").strip()
        if timestamp:
            candidates.append(timestamp)
    for item in _snapshot_turn_tool_items(snapshot):
        timestamp = str(item.get("finished_at") or item.get("started_at") or "").strip()
        if timestamp:
            candidates.append(timestamp)
    persisted_at = str(snapshot.get("persisted_at") or "").strip()
    if persisted_at:
        candidates.append(persisted_at)
    return max(candidates) if candidates else ""


def build_session_summary(
    session: Any,
    *,
    is_active: bool,
    is_running: bool = False,
    status: str = "",
    inflight_turn: dict[str, Any] | None = None,
    normalized_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    session_key = str(getattr(session, "key", "") or "")
    metadata = (
        dict(normalized_metadata)
        if isinstance(normalized_metadata, dict)
        else normalize_ceo_metadata(getattr(session, "metadata", None), session_key=session_key)
    )
    messages = transcript_messages(session)
    preview_text = ""
    for item in reversed(messages):
        content = item.get("content")
        if isinstance(content, str) and content.strip():
            preview_text = summarize_preview_text(content)
            break
    inflight_preview = _inflight_preview_text(inflight_turn)
    if inflight_preview:
        preview_text = inflight_preview
    created_at = getattr(session, "created_at", None)
    inflight_updated_at = _inflight_updated_at(inflight_turn)
    updated_at_text = _session_updated_at(session)
    if inflight_updated_at and inflight_updated_at > updated_at_text:
        updated_at_text = inflight_updated_at
    title = str(metadata.get("title") or DEFAULT_CEO_SESSION_TITLE)
    if title == DEFAULT_CEO_SESSION_TITLE:
        user_message = _inflight_user_message(inflight_turn)
        if user_message is not None:
            candidate_title = summarize_session_title(user_message.get("content") or "")
            if candidate_title:
                title = candidate_title
    message_count = len(messages)
    if _inflight_user_message(inflight_turn) is not None:
        message_count += 1
    last_llm_output = latest_llm_output_at(session)
    try:
        reply_seq = max(0, int(metadata.get(SESSION_REPLY_SEQ_KEY) or 0))
    except (TypeError, ValueError):
        reply_seq = 0
    item = {
        "session_id": session_key,
        "title": title,
        "preview_text": preview_text,
        "message_count": message_count,
        "reply_seq": reply_seq,
        "created_at": created_at.isoformat() if isinstance(created_at, datetime) else str(created_at or ""),
        "updated_at": updated_at_text,
        "last_llm_output_at": last_llm_output,
        "is_active": bool(is_active),
        "is_running": bool(is_running),
        # 运行态的原始档位（idle/running/paused/completed/error）。is_running 是
        # "在飞标志 ∪ status==running" 的派生值，压不出"挂起"和"错误停止"的区别，
        # 所以两样一起带：侧栏据此决定绿环还是黄环。
        "status": str(status or "").strip().lower(),
        "task_defaults": dict(metadata.get("task_defaults") or {}),
        "session_family": "local",
        "session_origin": "web",
        "is_readonly": False,
        "can_message": True,
        "can_rename": True,
        "can_delete": True,
    }
    snapshot = resolve_execution_snapshot(None, session)[0] if inflight_turn is None else inflight_turn
    pending_interrupts = list((snapshot or {}).get("interrupts") or [])
    item["pending_interrupt_count"] = len(pending_interrupts)
    item["has_pending_interrupts"] = bool(pending_interrupts)
    return item


def ceo_session_family(session_id: str) -> str:
    return "channel" if is_channel_session_key(session_id) else "local"


def build_local_ceo_session_item(
    session_manager: Any,
    session_id: str,
    *,
    active_session_id: str,
    is_running: bool = False,
    status: str = "",
    inflight_turn: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    key = str(session_id or "").strip()
    if not key.startswith("web:") or not _local_session_exists(session_manager, key):
        return None
    try:
        session = session_manager.get_or_create(key)
    except Exception:
        return None
    resolved_inflight_turn = inflight_turn if isinstance(inflight_turn, dict) else read_inflight_turn_snapshot(key)
    normalized_metadata = normalize_ceo_metadata(
        getattr(session, "metadata", None),
        session_key=key,
        depth_limits=main_runtime_depth_limits(),
    )
    return build_session_summary(
        session,
        is_active=key == str(active_session_id or "").strip(),
        is_running=bool(is_running),
        status=status,
        inflight_turn=resolved_inflight_turn,
        normalized_metadata=normalized_metadata,
    )


CHINA_SESSION_CHANNEL_SPECS = (
    {"attr": "qqbot", "channel_id": "qqbot", "label": "QQ Bot"},
    {"attr": "dingtalk", "channel_id": "dingtalk", "label": "DingTalk"},
    {"attr": "wecom", "channel_id": "wecom", "label": "企业微信"},
    {"attr": "wecom_app", "channel_id": "wecom-app", "label": "企业微信应用"},
    {"attr": "feishu_china", "channel_id": "feishu-china", "label": "飞书"},
)

CHINA_CHANNEL_LABELS = {
    spec["channel_id"]: spec["label"]
    for spec in CHINA_SESSION_CHANNEL_SPECS
}


def _non_empty(value: Any) -> bool:
    return value not in (None, "", [], {}, False)


def _channel_session_kind(parsed) -> str:
    if parsed is None:
        return "dm"
    return "thread" if parsed.thread_id else parsed.chat_type


def _external_api_tokens() -> dict[str, Any] | None:
    """`externalApi.tokens` 快照；读不到返回 None，由调用方各自决定回退。

    渠道行每个工具事件都要重算一次标签：load_config() 走完整迁移+校验（实测 46ms），
    get_runtime_config() 按配置文件 mtime 缓存，标签新鲜度不变。
    """
    try:
        config, _revision, _changed = get_runtime_config()
    except Exception:
        return None
    return dict(getattr(getattr(config, "external_api", None), "tokens", None) or {})


QQ_OFFICIAL_BRIDGE_ID = "qq-official"
_QQ_AUTO_LABEL_PREFIX = "官方 QQ 机器人"


def _is_qq_official_bridge(bridge_id: str) -> bool:
    """多号并跑时桥接 id 是 `qq-official-<AppID>`（`bridge_id_for_app_id`），单号是裸名。"""
    normalized = str(bridge_id or "").strip().lower()
    return normalized == QQ_OFFICIAL_BRIDGE_ID or normalized.startswith(f"{QQ_OFFICIAL_BRIDGE_ID}-")


def _qq_bot_accounts() -> dict[str, Any]:
    try:
        config, _revision, _changed = get_runtime_config()
    except Exception:
        return {}
    accounts = getattr(getattr(config, "qq_bot", None), "accounts", None)
    if not isinstance(accounts, dict):
        return {}
    return {str(key): accounts[key] for key in sorted(accounts)}


def _qq_app_id_for_bridge(bridge_id: str) -> str:
    raw = str(bridge_id or "").strip()
    prefix = f"{QQ_OFFICIAL_BRIDGE_ID}-"
    return raw[len(prefix):] if raw.lower().startswith(prefix) else ""


def _qq_account_remark(bridge_id: str) -> str:
    """QQ 账号卡片上的备注，按桥身份定位到该号那一行。

    裸 `qq-official` 是单号时代的桥身份，键里没有 AppID，回退到第一个非空备注。
    """
    accounts = _qq_bot_accounts()
    app_id = _qq_app_id_for_bridge(bridge_id)
    if not app_id:
        for key in accounts:
            label = str(getattr(accounts[key], "label", "") or "").strip()
            if label:
                return label
        return ""
    account = accounts.get(app_id)
    if account is None:
        folded = {key.casefold(): value for key, value in accounts.items()}
        account = folded.get(app_id.casefold())
    return "" if account is None else str(getattr(account, "label", "") or "").strip()


def _external_bridge_remark(bridge_id: str) -> str:
    """桥接 token 的备注，空串表示"操作员没填过"。

    QQ 桥接那条 token 是建号时自动写的「官方 QQ 机器人 <AppID>」，不算备注——否则
    操作员什么都没填，分类标题也会跟着显示那串自动文案。
    """
    tokens = _external_api_tokens()
    label = "" if tokens is None else str(getattr(tokens.get(str(bridge_id or "").strip()), "label", "") or "").strip()
    if label.startswith(_QQ_AUTO_LABEL_PREFIX):
        return ""
    return label


def _external_chat_type(external_key: str) -> str:
    """`ext:` 行的会话形态只能从外部键前缀读——注册表不落 chat_type。"""
    key = str(external_key or "").strip()
    if key.startswith("qq:group:"):
        return "group"
    if key.startswith("qq:guild:"):
        return "thread"
    return "dm"


def _first_user_text(session: Any) -> str:
    """首条用户消息，截断口径与普通会话标题同一个函数（24 字），两边读起来一样长。"""
    for item in transcript_messages(session):
        if message_role(item) != "user":
            continue
        raw = str(item.get("content") or "")
        if not raw.strip():
            continue
        return summarize_session_title(raw)
    return ""


def external_bridge_token_present(bridge_id: str) -> bool:
    """该桥在 `externalApi.tokens` 里还有没有条目——渠道会话「删除」走隐藏还是注销的判据。

    读不到配置时按"还在"回退：判成"不在了"就会走注销身份那条不可逆的道，一次配置读失败
    摘掉操作员还在用的外部身份不可接受；判成"还在"只是从列表隐身，对方再发消息即回来。
    """
    tokens = _external_api_tokens()
    if tokens is None:
        logger.warning("channel delete lane: externalApi.tokens unreadable, bridge {} counted as present", bridge_id)
        return True
    return str(bridge_id or "").strip() in tokens


def channel_session_hides_on_delete(entry: ExternalSessionEntry | None) -> bool:
    """删这条渠道会话会不会是「隐藏」——目录文案与删除车道共用这一个判据。

    隐藏需要两样东西：注册表里有身份可打标记，以及该桥的 token 条目还在（否则永远不会
    有人再发消息把它带回来，隐身就成了永久的第三态）。两者任一不满足即按彻底删除处理。
    """
    if entry is None:
        return False
    return external_bridge_token_present(str(getattr(entry, "bridge_id", "") or ""))


def _channel_label(channel_id: str) -> str:
    """分类标题：有备注就只显示备注，没有才退化成渠道名。

    「外部桥接 · <桥接 id>」对操作员没有信息量——他认得的是自己填的那条备注。
    """
    raw = str(channel_id or "").strip()
    if raw.startswith("ext:"):
        bridge_id = raw[len("ext:"):].strip()
        if _is_qq_official_bridge(bridge_id):
            return _qq_account_remark(bridge_id) or _external_bridge_remark(bridge_id) or "QQ"
        return _external_bridge_remark(bridge_id) or "外部桥接"
    return CHINA_CHANNEL_LABELS.get(raw, raw or "渠道")


def channel_group_label(channel_id: str) -> str:
    """渠道分组标题的公共出口：目录快照与 `ceo.sessions.patch` 共用这一判据。

    备注优先（QQ 按账号备注、桥接按 token 备注），没有备注才退化成渠道名；
    两个推送路径读同一函数，同一渠道不会在一处显示备注、另一处显示类型名。
    """
    return _channel_label(channel_id)


def _channel_title(parsed) -> str:
    label = _channel_label(parsed.channel)
    if parsed.thread_id:
        return f"{label} · {parsed.account_id} · Thread · {str(parsed.thread_id).strip()[:24]}"
    if parsed.chat_type == "group":
        peer = str(parsed.peer_id or "group").strip()[:24]
        return f"{label} · {parsed.account_id} · Group · {peer}"
    return f"{label} · {parsed.account_id} · DM"


def _channel_preview_text(session: Any, *, fallback_text: str = "") -> str:
    messages = transcript_messages(session)
    for item in reversed(messages):
        content = item.get("content") if isinstance(item, dict) else ""
        preview = summarize_preview_text(content or "")
        if preview:
            return preview
    return str(fallback_text or "").strip()


def _session_time_value(value: Any) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "").strip()


def _session_created_at(session: Any) -> str:
    return _session_time_value(getattr(session, "created_at", None))


def _session_updated_at(session: Any) -> str:
    messages = transcript_messages(session)
    for item in reversed(messages):
        if isinstance(item, dict) and str(item.get("timestamp") or "").strip():
            return str(item.get("timestamp") or "").strip()
    return ""


def _session_last_assistant_at(session: Any) -> str:
    return latest_llm_output_at(session)


def channel_session_title_override(session: Any) -> str:
    """操作员给渠道会话起的名字存在转录 metadata 里；注册表标题另存一份给记忆作用域读。"""
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict):
        return ""
    return str(metadata.get("title") or "").strip()


def _canonical_china_session_id(parsed) -> str:
    if parsed.chat_type == "group":
        return build_session_key(
            channel=parsed.channel,
            account_id=parsed.account_id,
            peer_kind="group",
            peer_id=str(parsed.peer_id or ""),
            thread_id=parsed.thread_id,
        )
    return build_session_key(
        channel=parsed.channel,
        account_id=parsed.account_id,
        peer_kind="user",
        peer_id=str(parsed.peer_id or ""),
        thread_id=parsed.thread_id,
    )


def _channel_session_summary_from_entry(
    *,
    session_id: str,
    parsed,
    is_active: bool,
    is_running: bool,
    preview_text: str,
    message_count: int,
    created_at: str,
    updated_at: str,
    last_llm_output_at: str,
    is_virtual: bool,
    first_user_text: str = "",
    title_override: str = "",
) -> dict[str, Any]:
    kind = _channel_session_kind(parsed)
    # 非 QQ 渠道的标题口径与普通会话一致：第一条用户消息。QQ 保留「渠道 · 号 · 群/DM」，
    # 那里会话身份（哪个群、哪个号）比首句内容更能区分。操作员命名一律优先。
    channel_name = str(getattr(parsed, "channel", "") or "").strip().lower()
    title = title_override or (
        first_user_text if (channel_name != "qqbot" and first_user_text) else _channel_title(parsed)
    )
    return {
        "session_id": session_id,
        "title": title,
        "preview_text": preview_text,
        "message_count": message_count,
        "created_at": created_at,
        "updated_at": updated_at,
        "last_llm_output_at": last_llm_output_at,
        "is_active": bool(is_active),
        "is_running": bool(is_running),
        "session_family": "channel",
        "session_origin": "china",
        "is_readonly": True,
        "can_message": False,
        "can_rename": True,
        "rename_title": title_override,
        "can_delete": True,
        # `china:` 归档没有注册表身份，删除只能是彻底删除，没有隐藏这一档。
        "hides_on_delete": False,
        "channel_id": parsed.channel,
        "account_id": parsed.account_id,
        "chat_type": kind,
        "peer_id": parsed.peer_id,
        "thread_id": parsed.thread_id,
        "is_virtual": bool(is_virtual),
    }


def list_local_ceo_sessions(
    session_manager: Any,
    *,
    active_session_id: str,
    is_running_resolver: Callable[[str], bool] | None = None,
    status_resolver: Callable[[str], str] | None = None,
    listing: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    depth_limits = main_runtime_depth_limits()
    persisted_keys = {
        str(item.get("key") or "").strip()
        for item in (listing if listing is not None else session_manager.list_sessions())
        if str(item.get("key") or "").strip().startswith("web:")
    }
    inflight_by_session = list_inflight_web_ceo_sessions()
    session_keys = persisted_keys | set(inflight_by_session.keys())
    for key in sorted(session_keys):
        if not key.startswith("web:"):
            continue
        try:
            session = session_manager.get_or_create(key)
        except Exception:
            continue
        normalized_metadata = normalize_ceo_metadata(
            getattr(session, "metadata", None),
            session_key=key,
            depth_limits=depth_limits,
        )
        is_running = False
        if callable(is_running_resolver):
            try:
                is_running = bool(is_running_resolver(key))
            except Exception:
                is_running = False
        status = ""
        if callable(status_resolver):
            try:
                status = str(status_resolver(key) or "")
            except Exception:
                status = ""
        rows.append(
            build_session_summary(
                session,
                is_active=key == active_session_id,
                is_running=is_running,
                status=status,
                inflight_turn=inflight_by_session.get(key),
                normalized_metadata=normalized_metadata,
            )
        )
    rows.sort(key=lambda item: (str(item.get("updated_at") or ""), str(item.get("session_id") or "")), reverse=True)
    return rows


def list_channel_ceo_sessions(
    session_manager: Any,
    *,
    active_session_id: str,
    is_running_resolver: Callable[[str], bool] | None = None,
    listing: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    summaries: dict[str, dict[str, Any]] = {}
    listing = list(session_manager.list_sessions()) if listing is None else listing

    # The China channel subsystem has been removed; only pre-existing
    # ``china:*`` transcripts are listed (read-only archive), there are no
    # config-driven virtual placeholders anymore.
    for item in listing:
        key = str(item.get("key") or "").strip()
        if not key.startswith("china:"):
            continue
        parsed = parse_china_session_key(key)
        if parsed is None:
            continue
        session = session_manager.get_or_create(key)
        canonical_id = _canonical_china_session_id(parsed)
        canonical_parsed = parse_china_session_key(canonical_id) or parsed
        visible_messages = transcript_messages(session)
        summary = _channel_session_summary_from_entry(
            session_id=canonical_id,
            parsed=canonical_parsed,
            is_active=canonical_id == active_session_id,
            is_running=bool(callable(is_running_resolver) and is_running_resolver(canonical_id)),
            preview_text=_channel_preview_text(session),
            message_count=len(visible_messages),
            created_at=_session_created_at(session),
            updated_at=_session_updated_at(session),
            last_llm_output_at=_session_last_assistant_at(session),
            is_virtual=False,
            first_user_text=_first_user_text(session),
            title_override=channel_session_title_override(session),
        )
        existing = summaries.get(canonical_id)
        if existing is None:
            summaries[canonical_id] = summary
            continue
        existing_updated_at = str(existing.get("updated_at") or existing.get("last_llm_output_at") or "")
        summary_updated_at = str(summary.get("updated_at") or summary.get("last_llm_output_at") or "")
        merged = dict(existing)
        merged["message_count"] = int(existing.get("message_count") or 0) + int(summary.get("message_count") or 0)
        merged["is_virtual"] = bool(existing.get("is_virtual")) and bool(summary.get("is_virtual"))
        merged["is_running"] = bool(existing.get("is_running")) or bool(summary.get("is_running"))
        if summary_updated_at >= existing_updated_at:
            for key_name in ("title", "rename_title", "preview_text", "created_at", "updated_at", "last_llm_output_at"):
                merged[key_name] = summary.get(key_name) or merged.get(key_name)
        summaries[canonical_id] = merged

    rows = list(summaries.values())
    rows = [
        item
        for item in rows
        if item.get("chat_type") == "dm"
        or int(item.get("message_count") or 0) > 0
        or not bool(item.get("is_virtual"))
    ]
    rows.sort(
        key=lambda item: (
            0 if str(item.get("chat_type") or "") == "dm" else 1,
            str(item.get("last_llm_output_at") or item.get("updated_at") or item.get("created_at") or ""),
            str(item.get("session_id") or ""),
        ),
        reverse=True,
    )
    return rows + _list_external_channel_rows(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=is_running_resolver,
        listing=listing,
    )


def _external_entry_hidden(entry: ExternalSessionEntry | None) -> bool:
    """注册表条目上「操作员删过这条渠道会话」的标记。

    它是目录可见性的唯一减项：画行一侧（`_external_channel_row`，目录与补丁两条道共用）
    和 active 解析器（`_external_channel_session_exists`）都问这一个问题，两边不许各判一次。
    """
    return bool(getattr(entry, "hidden", False))


def _external_channel_row(
    session_manager: Any,
    key: str,
    *,
    entry: ExternalSessionEntry | None,
    active_session_id: str,
    is_running: bool,
) -> dict[str, Any] | None:
    """Single catalog/patch row for an ``ext:`` session key (see
    `_list_external_channel_rows` for the registry-driven listing)."""
    parts = key.split(":")
    if len(parts) != 3 or not parts[1].strip() or not parts[2].strip():
        return None
    bridge_id = parts[1].strip()
    if _external_entry_hidden(entry):
        # 操作员在网页删过这个渠道会话、而该桥 token 还在：身份保留、列表隐身，
        # 入站经 `resolve_or_create` 清掉标记后回来。
        return None
    external_key = str(getattr(entry, "external_key", "") or "").strip()
    entry_title = str(getattr(entry, "title", "") or "").strip()
    label = _channel_label(f"ext:{bridge_id}")
    is_qq_official = _is_qq_official_bridge(bridge_id)
    # 转录在不在是两个轴：桥一注册就有 registry 条目，第一回合才落文件。
    # 早先这里无条件 `get_or_create`，文件缺失时会当场造一个 `created_at=now` 的空会话
    # （Session.created_at 默认 datetime.now）并被 manager 缓存住——列表读数于是会
    # **改写它正在读的那个时间**，registry 里的真实创建时间被 `or` 短路掉。
    checker = getattr(session_manager, "has_transcript", None)
    has_transcript = bool(checker(key)) if callable(checker) else True
    session = session_manager.get_or_create(key) if has_transcript else None
    visible_messages = transcript_messages(session) if session is not None else []
    first_user_text = _first_user_text(session) if session is not None else ""
    operator_title = channel_session_title_override(session) if session is not None else ""
    if operator_title:
        title = operator_title
    elif not is_qq_official and first_user_text:
        # 非 QQ 渠道按普通会话的口径：第一条用户消息就是标题（与 `web:` 会话同源同形）。
        title = first_user_text
    elif entry_title:
        title = f"{label} · {entry_title}"
    elif external_key:
        title = f"{label} · {external_key}"
    else:
        title = f"{label} · {parts[2].strip()[:8]}"
    registry_created_at = str(getattr(entry, "created_at", "") or "").strip()
    return {
        "session_id": key,
        "title": title,
        "preview_text": _channel_preview_text(session) if session is not None else "",
        "message_count": len(visible_messages),
        "created_at": (_session_created_at(session) if session is not None else "") or registry_created_at,
        "updated_at": _session_updated_at(session) if session is not None else "",
        "last_llm_output_at": _session_last_assistant_at(session) if session is not None else "",
        "is_active": key == str(active_session_id or "").strip(),
        "is_running": bool(is_running),
        "session_family": "channel",
        "session_origin": "external",
        "is_readonly": True,
        # 可输入 = 注册表里有这条会话（`submit` 的必填 entry 就是它）。没有条目的
        # 孤儿 ext 转录（注册表丢失/手工文件）与 `china:` 归档同样落到 False。
        "can_message": entry is not None,
        "can_rename": entry is not None,
        # 命名的输入框要拿到存下来的原始标题：卡片标题可能是带渠道前缀/首句的派生串。
        "rename_title": operator_title or entry_title,
        "can_delete": True,
        # 「删除」这颗按钮点下去会不会只把卡片隐掉（该桥 token 还在、身份可回），
        # 还是连外部身份一起注销。与删除车道同一个判据，见 `channel_session_hides_on_delete`。
        "hides_on_delete": channel_session_hides_on_delete(entry),
        "channel_id": f"ext:{bridge_id}",
        "account_id": bridge_id,
        "chat_type": _external_chat_type(external_key),
        # 注册表里的信任级：会话卡片用它标「第三方私聊 / Master」。空值按未注册处理，
        # 由 chat_type 落到第三方；不要在 UI 另判一次"是否注册"。
        "trust": str(getattr(entry, "trust", "") or ""),
        "peer_id": external_key or None,
        "thread_id": None,
        "is_virtual": False,
    }


def build_channel_ceo_session_item(
    session_manager: Any,
    session_id: str,
    *,
    active_session_id: str,
    is_running: bool = False,
) -> dict[str, Any] | None:
    """Channel-shaped CEO session item for ``china:`` / ``ext:`` keys.

    `build_local_ceo_session_item` returns None for channel keys and the
    generic `build_session_summary` fallback labels the entry as a local web
    session, which pushes channel sessions into the web session list when a
    `ceo.sessions.patch` is published. Patch and snapshot publishers route
    channel keys through this builder so the entry keeps the catalog's
    channel shape (session_family / channel_id / readonly flags)."""
    key = str(session_id or "").strip()
    resolved_active = str(active_session_id or "").strip()
    if key.startswith("ext:"):
        entry = None
        manager_workspace = getattr(session_manager, "workspace", None)
        if manager_workspace is not None:
            try:
                registry = ExternalSessionRegistry(Path(manager_workspace))
            except Exception:
                registry = None
            if registry is not None:
                try:
                    for candidate in registry.list_entries():
                        if str(getattr(candidate, "session_key", "") or "").strip() == key:
                            entry = candidate
                            break
                except Exception:
                    entry = None
        return _external_channel_row(
            session_manager,
            key,
            entry=entry,
            active_session_id=resolved_active,
            is_running=bool(is_running),
        )
    if not key.startswith("china:"):
        return None
    try:
        parsed = parse_china_session_key(key)
    except Exception:
        parsed = None
    if parsed is None:
        return None
    try:
        session = session_manager.get_or_create(key)
    except Exception:
        return None
    return _channel_session_summary_from_entry(
        session_id=key,
        parsed=parsed,
        is_active=key == resolved_active,
        is_running=bool(is_running),
        preview_text=_channel_preview_text(session),
        message_count=len(transcript_messages(session)),
        created_at=_session_created_at(session),
        updated_at=_session_updated_at(session),
        last_llm_output_at=_session_last_assistant_at(session),
        is_virtual=False,
        title_override=channel_session_title_override(session),
    )


def _list_external_channel_rows(
    session_manager: Any,
    *,
    active_session_id: str,
    is_running_resolver: Callable[[str], bool] | None = None,
    listing: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Read-only catalog rows for live ``ext:*`` external bridge sessions.

    Registry-driven: the external session registry is the source of truth, so
    a session appears in the CEO catalog as soon as the bridge registers it —
    before the first turn persists a transcript file. The registry is resolved
    from the session manager's own workspace so catalog and transcripts stay
    on the same root; managers without a workspace (test doubles) fall back
    to a transcript-file scan. Orphan ``ext:*`` transcript files without a
    registry entry are still listed, with the key digest standing in for the
    external_key/title.
    """
    manager_workspace = getattr(session_manager, "workspace", None)
    registry: ExternalSessionRegistry | None = None
    if manager_workspace is not None:
        try:
            registry = ExternalSessionRegistry(Path(manager_workspace))
        except Exception:
            registry = None
    entries_by_key: dict[str, ExternalSessionEntry] = {}
    if registry is not None:
        for entry in registry.list_entries():
            session_key = str(getattr(entry, "session_key", "") or "").strip()
            if session_key:
                entries_by_key[session_key] = entry
    session_keys = list(entries_by_key.keys())
    known = set(session_keys)
    for item in (listing if listing is not None else session_manager.list_sessions()):
        key = str(item.get("key") or "").strip()
        if key.startswith("ext:") and key not in known:
            session_keys.append(key)
            known.add(key)
    rows: list[dict[str, Any]] = []
    for key in session_keys:
        entry = entries_by_key.get(key)
        row = _external_channel_row(
            session_manager,
            key,
            entry=entry,
            active_session_id=active_session_id,
            is_running=bool(callable(is_running_resolver) and is_running_resolver(key)),
        )
        if row is not None:
            rows.append(row)
    rows.sort(
        key=lambda item: str(item.get("last_llm_output_at") or item.get("updated_at") or item.get("created_at") or ""),
        reverse=True,
    )
    return rows


def build_ceo_session_catalog(
    session_manager: Any,
    *,
    active_session_id: str,
    is_running_resolver: Callable[[str], bool] | None = None,
    status_resolver: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    # 三个子列表原先各读一次转录清单（每份转录读 head + 尾窗两份），
    # 一次目录构建 = 三遍全量 stat/解码；同一份 listing 传到底。
    listing = session_manager.list_sessions()
    local_items = list_local_ceo_sessions(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=is_running_resolver,
        status_resolver=status_resolver,
        listing=listing,
    )
    channel_items = list_channel_ceo_sessions(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=is_running_resolver,
        listing=listing,
    )
    grouped: dict[str, dict[str, Any]] = {}
    for item in channel_items:
        channel_id = str(item.get("channel_id") or "").strip()
        if not channel_id:
            continue
        bucket = grouped.get(channel_id)
        if bucket is None:
            bucket = {
                "channel_id": channel_id,
                "label": channel_group_label(channel_id),
                "items": [],
            }
            grouped[channel_id] = bucket
        bucket["items"].append(item)
    ordered_channel_ids = [spec["channel_id"] for spec in CHINA_SESSION_CHANNEL_SPECS]
    channel_groups = [grouped[key] for key in ordered_channel_ids if key in grouped]
    channel_groups.extend(grouped[key] for key in sorted(grouped) if key not in ordered_channel_ids)
    channel_ids = {str(item.get("session_id") or "") for item in channel_items}
    active_family = "channel" if str(active_session_id or "") in channel_ids else "local"
    return {
        "items": local_items,
        "channel_groups": channel_groups,
        "active_session_id": str(active_session_id or "").strip(),
        "active_session_family": active_family,
        "_channel_items": channel_items,
    }


def find_ceo_session_catalog_item(catalog: dict[str, Any], session_id: str) -> dict[str, Any] | None:
    target = str(session_id or "").strip()
    if not target:
        return None
    for item in list(catalog.get("items") or []):
        if str(item.get("session_id") or "").strip() == target:
            return item
    for item in list(catalog.get("_channel_items") or []):
        if str(item.get("session_id") or "").strip() == target:
            return item
    return None


class WebCeoStateStore:
    def __init__(self, workspace: Path | None = None) -> None:
        self.workspace = Path(workspace or workspace_path()).resolve()
        self.path = ensure_dir(self.workspace / ".g3ku") / "web-ceo-state.json"

    def read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def write(self, *, active_session_id: str | None) -> dict[str, Any]:
        payload = {
            "active_session_id": str(active_session_id or "").strip(),
            "updated_at": datetime.now().isoformat(),
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

    def get_active_session_id(self) -> str:
        return str(self.read().get("active_session_id") or "").strip()

    def set_active_session_id(self, session_id: str | None) -> dict[str, Any]:
        return self.write(active_session_id=session_id)


def create_web_ceo_session(session_manager: Any, *, session_id: str | None = None, title: str | None = None) -> Any:
    key = str(session_id or "").strip() or new_web_ceo_session_id()
    session = session_manager.get_or_create(key)
    ensure_ceo_session_metadata(session)
    next_title = str(title or "").strip()
    if next_title:
        session.metadata["title"] = next_title
    session.updated_at = datetime.now()
    session_manager.save(session)
    return session


def clear_web_ceo_session_artifacts(*, session_id: str, task_service: Any | None = None) -> None:
    clear_inflight_turn_snapshot(session_id)
    clear_paused_execution_context(session_id)
    clear_completed_continuity_snapshot(session_id)
    clear_actual_request_history(session_id)
    clear_turn_boundary_snapshots(session_id)
    # 钉住整表的 singleton 文件与会话同寿命：会话删掉后还留着，同一个 key 再被复用时会把
    # 上一段对话的参数表当成这一段的兜底源。
    try:
        from g3ku.runtime.frontdoor import pinned_tool_bundle

        pinned_tool_bundle.forget_pinned_tool_bundle(str(session_id or ""))
    except Exception:
        logger.exception("failed to drop pinned tools[] bundle for session {}", session_id)
    # 会话清空/删除时一起收掉它起过的后台进程：条目按 session_key 分 scope，
    # 与上传目录同寿命。`session_id` 在这里就是 session_key（调用方口径）。
    try:
        from g3ku.runtime import owned_processes

        owned_processes.reap_scope(owned_processes.scope_key(session_key=str(session_id or "")))
    except Exception:
        logger.exception("failed to reap owned background processes for session {}", session_id)
    upload_dir = upload_dir_for_session(session_id, create=False)
    if upload_dir.exists():
        shutil.rmtree(upload_dir, ignore_errors=True)
    # 渠道附件（图片/文档/语音条）挂在另一个根上，但用的是同一个会话 slug，
    # 所以删除/清空会话时一起带走——否则网页里删掉了会话，用户的原话录音还
    # 留在盘上。slug 为空时什么都不删：那会指向 external-uploads 根本身。
    channel_slug = safe_filename(str(session_id or ""))
    if channel_slug:
        channel_dir = workspace_path() / EXTERNAL_UPLOAD_ROOT / channel_slug
        if channel_dir.exists():
            shutil.rmtree(channel_dir, ignore_errors=True)
    # 阶段机制拆除前写下的 `frontdoor-stage-archive:<session>` 归档还留在库里；写入方
    # 已不存在，删除会话时要把这些遗留行一起收掉，否则它们永远挂着已删除的会话。
    artifact_store = getattr(task_service, "artifact_store", None) if task_service is not None else None
    if artifact_store is not None:
        archive_task_id = f"frontdoor-stage-archive:{str(session_id or '').strip()}"
        try:
            artifacts = artifact_store.list_artifacts(archive_task_id)
            if artifacts:
                # `delete_artifacts_for_task` 只收文件与内容索引，行仍在 artifacts 表里；
                # 会话删除要连行一起收，否则列表接口还会列出已删会话的归档。
                store = getattr(task_service, "store", None) or getattr(artifact_store, "_store", None)
                if store is not None and hasattr(store, "delete_artifacts_by_ids"):
                    store.delete_artifacts_by_ids([item.artifact_id for item in artifacts])
                artifact_store.delete_artifacts_for_task(archive_task_id, artifacts=artifacts)
        except Exception:
            logger.exception(
                "failed to drop legacy frontdoor stage archives for session {}",
                session_id,
            )


def delete_web_ceo_session_artifacts(*, session_manager: Any, session_id: str, task_service: Any | None = None) -> None:
    path = session_manager.get_path(session_id)
    if path.exists():
        path.unlink()
    session_manager.invalidate(session_id)
    clear_web_ceo_session_artifacts(session_id=session_id, task_service=task_service)


def list_web_ceo_sessions(
    session_manager: Any,
    *,
    active_session_id: str,
    is_running_resolver: Callable[[str], bool] | None = None,
    status_resolver: Callable[[str], str] | None = None,
) -> list[dict[str, Any]]:
    return list_local_ceo_sessions(
        session_manager,
        active_session_id=active_session_id,
        is_running_resolver=is_running_resolver,
        status_resolver=status_resolver,
    )


def _local_session_exists(session_manager: Any, session_id: str) -> bool:
    key = str(session_id or "").strip()
    if not key.startswith("web:"):
        return False
    if hasattr(session_manager, '_cache') and isinstance(getattr(session_manager, '_cache', None), dict):
        if key in getattr(session_manager, '_cache'):
            return True
    path_getter = getattr(session_manager, 'get_path', None)
    if callable(path_getter):
        try:
            if path_getter(key).exists():
                return True
        except Exception:
            pass
    return (
        read_inflight_turn_snapshot(key) is not None
        or read_paused_execution_context(key) is not None
        or read_completed_continuity_snapshot(key) is not None
    )


def _recent_local_session_keys(session_manager: Any) -> list[str]:
    persisted_keys = [
        str(item.get("key") or "").strip()
        for item in session_manager.list_sessions()
        if str(item.get("key") or "").strip().startswith("web:")
    ]
    if persisted_keys:
        return persisted_keys
    inflight_by_session = list_inflight_web_ceo_sessions()
    if not inflight_by_session:
        return []
    return sorted(
        inflight_by_session.keys(),
        key=lambda key: (_inflight_updated_at(inflight_by_session.get(key)), key),
        reverse=True,
    )


def _external_channel_session_exists(session_manager: Any, session_id: str) -> bool:
    """``ext:`` 会话在目录里画不画得出一行——与 `_external_channel_row` 同一个判据。

    有条目按条目判（被标 `hidden` 的条目目录不画行，这里也必须判"不存在"），没有条目的
    孤儿转录才退回文件扫描。注册表优先于文件是必须的：删一条渠道会话会清转录但留着条目
    打隐身标记，反过来「条目隐身 + 转录恰好还在」这种中间态也照隐身处理，两边才不会分叉。

    这条道必须与画行一侧同源，否则 `resolve_active_ceo_session_id` 会把操作员刚删掉（隐身）
    的渠道会话留在 active 上，发布出去的 `active_session_id` 指向一行目录外的会话；网页照它
    接 WebSocket 拿到的是 `session_not_found`，落在错误帧上就是一个「连接失败」提示。"""
    target = str(session_id or "").strip()
    parts = target.split(":")
    if len(parts) != 3 or not parts[1].strip() or not parts[2].strip():
        return False
    manager_workspace = getattr(session_manager, "workspace", None)
    if manager_workspace is not None:
        try:
            registry = ExternalSessionRegistry(Path(manager_workspace))
        except Exception:
            registry = None
        if registry is not None:
            try:
                entry = registry.get_by_session_key(target)
            except Exception:
                entry = None
            if entry is not None:
                return not _external_entry_hidden(entry)
    try:
        for item in session_manager.list_sessions():
            if str(item.get("key") or "").strip() == target:
                return True
    except Exception:
        pass
    return False


def _channel_session_exists(session_manager: Any, session_id: str) -> bool:
    target = str(session_id or "").strip()
    if target.startswith("ext:"):
        return _external_channel_session_exists(session_manager, target)
    if not target.startswith("china:"):
        return False
    try:
        parsed = parse_china_session_key(target)
    except Exception:
        parsed = None
    if parsed is None:
        return False
    for item in session_manager.list_sessions():
        key = str(item.get("key") or "").strip()
        if not key.startswith("china:"):
            continue
        if key == target:
            return True
        candidate = parse_china_session_key(key)
        if candidate is None:
            continue
        if _canonical_china_session_id(candidate) == target:
            return True
    return False


def resolve_active_ceo_session_id(session_manager: Any, state_store: WebCeoStateStore) -> str:
    requested = state_store.get_active_session_id()
    if _local_session_exists(session_manager, requested) or _channel_session_exists(session_manager, requested):
        return requested
    local_session_keys = _recent_local_session_keys(session_manager)
    if local_session_keys:
        fallback = str(local_session_keys[0] or "").strip()
        state_store.set_active_session_id(fallback)
        return fallback
    created = create_web_ceo_session(session_manager)
    state_store.set_active_session_id(created.key)
    return str(created.key)


def ensure_active_web_ceo_session(session_manager: Any, state_store: WebCeoStateStore) -> str:
    active_session_id = state_store.get_active_session_id()
    if _local_session_exists(session_manager, active_session_id):
        return active_session_id
    local_session_keys = _recent_local_session_keys(session_manager)
    if local_session_keys:
        fallback = str(local_session_keys[0] or "").strip()
        state_store.set_active_session_id(fallback)
        return fallback
    created = create_web_ceo_session(session_manager)
    state_store.set_active_session_id(created.key)
    return str(created.key)
