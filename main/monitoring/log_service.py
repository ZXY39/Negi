from __future__ import annotations

import copy
import hashlib
import json
import queue
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from loguru import logger

from g3ku.content import (
    ContentNavigationService,
    artifact_ref_from_id,
    content_summary_and_ref,
    parse_content_envelope,
)
from g3ku.content.navigation import INLINE_CHAR_LIMIT
from g3ku.deployment.data_root import data_work_path
from g3ku.providers.base import provider_body_output_cap, provider_body_reasoning_effort
from g3ku.providers.fallback import MODEL_RETRY_LIVE_STATES, MODEL_RETRY_STATE_WAITING_UPSTREAM
from g3ku.runtime.context.summarizer import estimate_tokens
from g3ku.runtime.tool_impulse import (
    ARGUMENT_COERCION_FIELD,
    CONTRACT_DELIVERY_FIELD,
    REUSE_FLAG_IGNORED_FIELD,
    STAGED_REPLAY_FIELD,
)
from main.models import (
    FAILURE_CLASS_BUSINESS_UNPASSED,
    FAILURE_CLASS_ENGINE,
    FAILURE_CLASS_NON_RETRYABLE_BLOCKED,
    TASK_MODEL_CONFIG_EXECUTION_ENTRIES_KEY,
    TASK_MODEL_CONFIG_INSPECTION_ENTRIES_KEY,
    TASK_MODEL_CONFIG_KEY,
    NodeOutputEntry,
    NodeRecord,
    NodeToolFileChange,
    TaskErrorLogRecord,
    TaskNodePauseRecord,
    TaskRecord,
    normalize_failure_class,
    normalize_final_acceptance_metadata,
    normalize_task_model_config,
    normalize_task_model_route_entries,
    normalize_tool_file_changes,
)
from main.monitoring.execution_trace import build_execution_trace
from main.monitoring.file_store import TaskFileStore
from main.monitoring.frame_liveness import frame_is_stale
from main.monitoring.models import (
    TaskProjectionNodeDetailRecord,
    TaskProjectionNodeRecord,
    TaskProjectionRuntimeFrameRecord,
    TaskProjectionToolResultRecord,
)
from main.monitoring.task_event_writer import TaskEventWriter
from main.monitoring.task_projector import TaskProjector
from main.protocol import build_envelope, now_iso
from main.runtime.acceptance_handshake import (
    ACCEPTANCE_HANDSHAKE_KEY,
    derive_final_acceptance_status,
    normalize_acceptance_handshake,
)
from main.runtime.append_notice_context import (
    APPEND_NOTICE_CONTEXT_KEY,
    PENDING_APPEND_NOTICE_RECORDS_KEY,
    is_system_relay_notice,
    normalize_append_notice_context,
    normalize_pending_append_notice_records,
)
from main.runtime.chat_backend import build_actual_request_diagnostics
from main.runtime.continuous_node import CONTINUOUS_METADATA_KEY
from main.runtime.designed_idle import task_has_active_node_tool_jobs, task_is_designed_idle
from main.runtime.node_message_kind import NON_MESSAGE_KINDS
from main.runtime.node_message_text import (
    notification_is_acceptance_handoff,
    notification_is_acceptance_verdict,
    notification_is_wait_graph_notice,
    notification_mirrored_from,
)
from main.runtime.send_token_preflight import (
    build_runtime_estimated_input_truth,
    build_runtime_observed_input_truth,
)
from main.runtime.wait_graph import NODE_WAIT_EXTERNAL_KEY
from main.storage.disk_guard import has_emergency_disk_budget
from main.token_usage import (
    build_token_usage_from_attempts,
    merge_token_usage_by_model,
    merge_token_usage_records,
)


def _single_line_text(value: Any, *, max_chars: int = 120) -> str:
    text = ' '.join(str(value or '').split())
    if len(text) <= max_chars:
        return text
    return f'{text[: max_chars - 3].rstrip()}...'


def _precise_now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='microseconds')


def _latest_entry_text(entries: Any, field: str) -> str:
    """从后往前找第一条该字段非空的条目（进展文案与 output 正文/ref 共用这趟扫描）。"""
    for entry in reversed(list(entries or [])):
        text = str(getattr(entry, field, '') or '').strip()
        if text:
            return text
    return ''


# 运行时帧摘要的复用上限（按任务）。一个 180 帧任务的公开帧合计约 4.3 MB，
# 只留最近几个任务的账，超出按插入序淘汰。
_SUMMARY_FRAME_CACHE_MAX_TASKS = 4

# 树上进展文案回落结果的复用上限（按节点）。一条只存一行正文，超出按插入序淘汰。
_PREFIX_PROGRESS_TEXT_CACHE_MAX_NODES = 512


def _default_governance_state(*, node_count_baseline: int = 1) -> dict[str, Any]:
    return {
        'enabled': True,
        'frozen': False,
        'review_inflight': False,
        'depth_baseline': 1,
        'node_count_baseline': max(1, int(node_count_baseline or 1)),
        'hard_limited_depth': None,
        'latest_limit_reason': '',
        'supervision_disabled_after_limit': False,
        'history': [],
    }

# 事件写失败告警限流间隔（秒）：失败计数不受限，WARNING 至多每 300s 一条。
_EVENT_WRITE_FAILURE_WARN_INTERVAL_SECONDS = 300.0

# 空正文写帧「保留原指针」这条告警的去重键上限。一条键 = 一个节点的一份 `messages_ref`。
# 实盘账（2026-10-25，task:e877422583cd 的 2.5 小时）：这句 WARNING 打了 23,089 行，
# 而不同的键只有 18 个（一节点一份 ref），其中 70.9% 还是同秒同计数的整次 no-op 重写。
# "这条车道的写不带正文"是按节点成立的事实，同一份指针被重写多少次都不改变它，
# 所以每个键只报第一次；ref 轮换（新键）或新节点才会再报。
_FRAME_BODYLESS_WRITE_KEYS_MAX = 4096


def _emit_audit_task_node_error(*, task_id: str, node_id: str, node_title: str, error_text: str) -> None:
    """尽力而为：任务节点错误写一条日志审计事件（失败绝不阻塞宿主流程）。"""
    try:
        from g3ku.audit_events import emit_audit_event

        emit_audit_event(
            'task',
            'error',
            'task_node_error',
            '任务节点错误：' + str(node_title or node_id or '')[:120],
            detail={
                'task_id': str(task_id or ''),
                'node_id': str(node_id or ''),
                'node_title': str(node_title or '')[:120],
                'error_text': str(error_text or '')[:500],
            },
        )
    except Exception:
        pass


def _emit_audit_task_terminal_failed(task: TaskRecord) -> None:
    """尽力而为：任务失败终态写一条日志审计事件（失败绝不阻塞宿主流程）。"""
    try:
        from g3ku.audit_events import emit_audit_event

        task_id = str(getattr(task, 'task_id', '') or '')
        title = str(getattr(task, 'title', '') or '') or task_id
        metadata = getattr(task, 'metadata', None) or {}
        failure_class = normalize_failure_class(metadata.get('failure_class'))
        emit_audit_event(
            'task',
            'error',
            'task_terminal_failed',
            '任务失败：' + str(title or '')[:120],
            detail={
                'task_id': task_id,
                'session_id': str(getattr(task, 'session_id', '') or ''),
                'failure_reason': str(getattr(task, 'failure_reason', '') or '')[:500],
                'failure_class': failure_class,
            },
        )
    except Exception:
        pass


class TaskLogService:
    def __init__(
        self,
        *,
        store,
        file_store: TaskFileStore,
        registry=None,
        content_store: ContentNavigationService | None = None,
        debug_recorder=None,
        event_history_enabled: bool = True,
        live_patch_persist_window_ms: int = 1000,
    ):
        self._store = store
        self._file_store = file_store
        self._registry = registry
        self._content_store = content_store
        self._debug_recorder = debug_recorder
        self._trace_writer_lanes_seen: set[str] = set()
        self._event_writer = TaskEventWriter(store=store)
        self._projector = TaskProjector(store=store)
        self._live_snapshot_publishers: list[Callable[[TaskRecord, dict[str, Any], bool], None]] = []
        self._task_terminal_listeners: list[Callable[[TaskRecord], None]] = []
        self._task_visible_output_listeners: list[Callable[[str, str], None]] = []
        self._summary_metric_reporters: list[Callable[[str, float], None]] = []
        # 节点/任务生命周期语义层通知：携带已提交的 node/task 身份与动作，
        # 节点后台管理器据此关闭准入并发起范围停止。listener 必须是快速同步钩子
        # （只记录停止意图/关准入/安排异步收尾），不得在任务锁内等待 OS 退出。
        self._node_lifecycle_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._task_locks: dict[str, threading.RLock] = {}
        self._task_locks_guard = threading.Lock()
        self._event_history_enabled = bool(event_history_enabled)
        self._live_patch_persist_window_ms = max(0, int(live_patch_persist_window_ms or 0))
        self._live_patch_history_guard = threading.Lock()
        self._pending_live_patch_history: dict[str, dict[str, Any]] = {}
        self._live_patch_history_timers: dict[str, threading.Timer] = {}
        self._summary_frame_cache: dict[str, dict[str, tuple[str, dict[str, Any]]]] = {}
        # 树上进展文案的回落结果按节点记忆，见 `_cached_prefix_progress_text`：
        # 投影同步每拍都要算这一行，不能每拍读整份前缀。
        self._prefix_progress_text_cache: dict[str, str] = {}
        # 磁盘治理（P0）：事件写失败计数与限流告警（计数随心跳 debug 块入库，
        # 告警每 _EVENT_WRITE_FAILURE_WARN_INTERVAL_SECONDS 至多一条，防磁盘满刷屏）。
        self._event_write_failures = 0
        self._last_event_failure_warn_mono: float | None = None
        # 不带正文的写帧（读-改-写轻读）累计次数，以及已报过的 (task|node|ref) 键。
        self._frame_bodyless_partial_writes = 0
        self._frame_bodyless_write_keys: dict[str, None] = {}
        # 整份执行轨迹的构建与外置落盘不在调用线程上做（实盘单次 3.9 s / 84.7 MB gzip）：
        # 同步段只把行内 ref 作废，串行后台作业重算、落盘并回写 ref。
        self._trace_externalize_guard = threading.Lock()
        self._trace_externalize_queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._trace_externalize_pending: set[tuple[str, str]] = set()
        self._trace_externalize_idle = threading.Event()
        self._trace_externalize_idle.set()
        self._trace_externalize_thread: threading.Thread | None = None
        # 轨迹输入的版本号：同步段每作废一次 ref 就 +1，后台回写前比对，不匹配就丢弃。
        self._trace_input_generations: dict[tuple[str, str], int] = {}
        # 节点 output 前缀折叠同理不在调用线程上做：一次折叠是前缀 artifact 的整体重写
        # （实盘 6,825 条 ≈ 400 ms，随历史线性变贵），追加只管入队。
        self._output_fold_guard = threading.Lock()
        self._output_fold_queue: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._output_fold_pending: set[tuple[str, str]] = set()
        self._output_fold_idle = threading.Event()
        self._output_fold_idle.set()
        self._output_fold_thread: threading.Thread | None = None

    def add_live_snapshot_publisher(self, publisher: Callable[[TaskRecord, dict[str, Any], bool], None]) -> None:
        if callable(publisher):
            self._live_snapshot_publishers.append(publisher)

    def add_task_terminal_listener(self, listener: Callable[[TaskRecord], None]) -> None:
        if callable(listener):
            self._task_terminal_listeners.append(listener)

    def add_task_visible_output_listener(self, listener: Callable[[str, str], None]) -> None:
        if callable(listener):
            self._task_visible_output_listeners.append(listener)

    def add_summary_metric_reporter(self, reporter: Callable[[str, float], None]) -> None:
        if callable(reporter):
            self._summary_metric_reporters.append(reporter)

    def add_node_lifecycle_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        """订阅节点/任务生命周期语义事件（暂停/恢复/终态/取消请求）。

        事件形状：``{'action': node_pause|node_resume|node_terminal|task_pause|
        task_cancel|task_resume|task_terminal, 'task_id': ..., 'node_id': ...,
        'reason': ...}``。listener 在状态写入的任务锁内同步执行，必须快速返回。
        """
        if callable(listener):
            self._node_lifecycle_listeners.append(listener)

    def _notify_node_lifecycle(
        self,
        *,
        action: str,
        task_id: str,
        node_id: str = '',
        reason: str = '',
    ) -> None:
        event = {
            'action': str(action or ''),
            'task_id': str(task_id or ''),
            'node_id': str(node_id or ''),
            'reason': str(reason or ''),
        }
        for listener in list(self._node_lifecycle_listeners):
            try:
                listener(event)
            except Exception:
                continue

    def close(self) -> None:
        pending_task_ids: list[str] = []
        with self._live_patch_history_guard:
            timers = list(self._live_patch_history_timers.items())
            self._live_patch_history_timers = {}
            pending_task_ids = list(self._pending_live_patch_history.keys())
        for _task_id, timer in timers:
            try:
                timer.cancel()
            except Exception:
                continue
        for task_id in pending_task_ids:
            self.flush_live_patch_history(task_id)
        self._stop_trace_externalize_worker()
        self._stop_output_fold_worker()

    def _stop_trace_externalize_worker(self) -> None:
        thread = self._trace_externalize_thread
        if thread is None:
            return
        self._trace_externalize_queue.put(None)
        thread.join(timeout=5.0)

    def _stop_output_fold_worker(self) -> None:
        thread = self._output_fold_thread
        if thread is None:
            return
        self._output_fold_queue.put(None)
        thread.join(timeout=5.0)

    def discard_task_caches(self, task_id: str) -> None:
        """任务全量清除（wipe S7）：清掉以 task_id 为键的进程内缓存，防陈旧命中/泄漏。"""
        normalized = str(task_id or '').strip()
        if not normalized:
            return
        with self._live_patch_history_guard:
            self._pending_live_patch_history.pop(normalized, None)
            timer = self._live_patch_history_timers.pop(normalized, None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        with self._task_locks_guard:
            self._task_locks.pop(normalized, None)
        # 在飞的后台轨迹作业不得把 ref 写回已清除的任务：版本号 +1 让它的回写校验落空。
        with self._trace_externalize_guard:
            for key in [key for key in self._trace_input_generations if key[0] == normalized]:
                self._trace_input_generations[key] = int(self._trace_input_generations.get(key) or 0) + 1

    def _note_event_write_failure(self, exc: BaseException) -> None:
        """事件写失败：计数随心跳 debug 块入库，告警限流（默认 300s 一条）。

        静默吞异常是事件通道的既定契约（可降级写），但失败必须可观测——
        计数对外可读，告警防止磁盘满等场景下逐条打爆日志。
        """
        self._event_write_failures += 1
        now_mono = time.monotonic()
        if (
            self._last_event_failure_warn_mono is None
            or now_mono - self._last_event_failure_warn_mono >= _EVENT_WRITE_FAILURE_WARN_INTERVAL_SECONDS
        ):
            self._last_event_failure_warn_mono = now_mono
            logger.warning(
                'task_events write failure (rate-limited): total={} latest={!r}',
                self._event_write_failures,
                exc,
            )

    def event_write_failure_count(self) -> int:
        """进程内事件写失败累计（供心跳 debug 块与运维排障读取）。"""
        return int(self._event_write_failures or 0)

    def append_task_event(
        self,
        *,
        task_id: str | None,
        session_id: str,
        event_type: str,
        data: dict[str, Any],
    ) -> int:
        # 磁盘治理（P0）：历史事件属可降级写，磁盘满等失败不外抛（返回 0），
        # 调用方（artifact 事件、清理事件等）不因簿记写失败被阻断。
        try:
            return int(self._event_writer.append_task_event(
                task_id=task_id,
                session_id=session_id,
                event_type=event_type,
                data=data,
            ) or 0)
        except Exception as exc:
            self._note_event_write_failure(exc)
            return 0

    def flush_live_patch_history(self, task_id: str) -> None:
        """把缓冲的最新 live.patch payload 覆盖写为单份快照（latest.json.gz）。

        单份快照契约：覆盖写自愈——失败不重试、不重入队，等下一个补丁覆盖即可；
        不再写 task_events DB 行（历史全量快照序列无生产读者，曾实测单任务
        堆积 4.1 GiB / 3.8 万文件）。任何写失败不得穿透进状态更新路径。
        """
        normalized_task_id = str(task_id or '').strip()
        if not normalized_task_id:
            return
        with self._live_patch_history_guard:
            entry = self._pending_live_patch_history.pop(normalized_task_id, None)
            timer = self._live_patch_history_timers.pop(normalized_task_id, None)
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        if not isinstance(entry, dict):
            return
        payload = entry.get('payload')
        if not isinstance(payload, dict):
            return
        try:
            self._store.write_task_live_snapshot(
                normalized_task_id,
                json.dumps(payload, ensure_ascii=False),
            )
        except Exception as exc:
            self._note_event_write_failure(exc)

    def _task_lock(self, task_id: str) -> threading.RLock:
        key = str(task_id or '').strip()
        with self._task_locks_guard:
            lock = self._task_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._task_locks[key] = lock
            return lock

    def _buffer_task_live_patch_locked(self, *, task: TaskRecord, payload: dict[str, Any]) -> None:
        # 单份快照契约：event_history 关闭时 live.patch 完全不落盘（SSE 推送不受影响）。
        # 窗口聚合只缓冲最新 payload（覆盖式），不再深拷贝 TaskRecord。
        if not self._event_history_enabled:
            return
        task_id = str(task.task_id or '').strip()
        if not task_id:
            return
        immediate = (
            self._live_patch_persist_window_ms <= 0
            or bool(task.is_paused)
            or bool(task.pause_requested)
            or self._is_terminal_status(task.status)
        )
        with self._live_patch_history_guard:
            # payload 由 _publish_task_live_patch_locked 每次现装，两个消费者（flush 的
            # json.dumps、dispatch 的 dict(data) 信封）都只读；整包深拷贝在 135 帧任务上
            # 实测每次 ~120ms / ~18MB，是热路径最大单项。
            self._pending_live_patch_history[task_id] = {'payload': payload}
            if not immediate:
                timer = self._live_patch_history_timers.get(task_id)
                if timer is not None:
                    return
                timer = threading.Timer(
                    max(0.001, float(self._live_patch_persist_window_ms) / 1000.0),
                    lambda target_task_id=task_id: self.flush_live_patch_history(target_task_id),
                )
                timer.daemon = True
                self._live_patch_history_timers[task_id] = timer
        if immediate:
            # 终态/暂停必须落盘最终状态：立即冲刷（flush 内部自行取消 timer）。
            self.flush_live_patch_history(task_id)
            return
        timer.start()

    @staticmethod
    def _default_frame(*, node_id: str = '', depth: int = 0, node_kind: str = 'execution', phase: str = '') -> dict[str, Any]:
        return {
            'node_id': str(node_id or '').strip(),
            'depth': int(depth or 0),
            'node_kind': str(node_kind or 'execution').strip() or 'execution',
            'phase': str(phase or '').strip(),
            'await_marker': '',
            'await_started_at': '',
            'active_round_id': '',
            'active_round_tool_call_ids': [],
            'active_round_started_at': '',
            'messages': [],
            'pending_tool_calls': [],
            'pending_child_specs': [],
            'partial_child_results': [],
            'tool_calls': [],
            'child_pipelines': [],
            'callable_tool_snapshots': [],
            'callable_tool_names': [],
            'candidate_tool_names': [],
            'candidate_tool_items': [],
            'selected_skill_ids': [],
            'candidate_skill_ids': [],
            'candidate_skill_items': [],
            'contract_visible_skill_ids': [],
            'skill_visibility_diagnostics': {},
            'rbac_visible_tool_names': [],
            'rbac_visible_skill_ids': [],
            'model_visible_tool_names': [],
            'provider_tool_names': [],
            'lightweight_tool_ids': [],
            'model_visible_tool_selection_trace': {},
            'exec_runtime_policy': {},
            'actual_request_ref': '',
            'prompt_cache_key_hash': '',
            'actual_request_hash': '',
            'actual_request_message_count': 0,
            'actual_tool_schema_hash': '',
            'token_preflight_diagnostics': {},
            'history_shrink_reason': '',
            'last_error': '',
        }

    @staticmethod
    def _normalized_name_list(items: Any) -> list[str]:
        ordered: list[str] = []
        seen: set[str] = set()
        for item in list(items or []):
            normalized = str(item or '').strip()
            if not normalized or normalized in seen:
                continue
            seen.add(normalized)
            ordered.append(normalized)
        return ordered

    @classmethod
    def _sanitize_skill_visibility_diagnostics(cls, payload: Any) -> dict[str, Any]:
        diagnostics = dict(payload or {}) if isinstance(payload, dict) else {}
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in list(diagnostics.get('entries') or []):
            if not isinstance(item, dict):
                continue
            skill_id = str(item.get('skill_id') or '').strip()
            if not skill_id or skill_id in seen:
                continue
            seen.add(skill_id)
            entries.append(
                {
                    'skill_id': skill_id,
                    'enabled': bool(item.get('enabled')),
                    'available': bool(item.get('available')),
                    'allowed_for_actor_role': bool(item.get('allowed_for_actor_role')),
                    'policy_effect': str(item.get('policy_effect') or '').strip().lower(),
                    'included_in_contract_visible': bool(item.get('included_in_contract_visible')),
                }
            )
        return {
            'registry_skill_ids': cls._normalized_name_list(diagnostics.get('registry_skill_ids') or []),
            'entries': entries,
        }

    @classmethod
    def _runtime_message_payload(cls, messages: list[dict[str, Any]]) -> dict[str, Any] | None:
        for message in list(messages or []):
            if str(message.get('role') or '').strip().lower() != 'user':
                continue
            raw_content = message.get('content')
            if not isinstance(raw_content, str):
                continue
            try:
                payload = json.loads(raw_content)
            except Exception:
                continue
            if isinstance(payload, dict):
                return payload
        return None

    @classmethod
    def _sanitize_callable_tool_snapshot(cls, snapshot: Any, *, default_index: int = 0) -> dict[str, Any] | None:
        if not isinstance(snapshot, dict):
            return None
        return {
            'snapshot_index': max(1, int(snapshot.get('snapshot_index') or default_index or 1)),
            'captured_at': str(snapshot.get('captured_at') or ''),
            'phase': str(snapshot.get('phase') or ''),
            'active_round_id': str(snapshot.get('active_round_id') or ''),
            'active_round_tool_call_ids': cls._normalized_name_list(snapshot.get('active_round_tool_call_ids') or []),
            'messages_count': max(0, int(snapshot.get('messages_count') or 0)),
            'callable_tool_names': cls._normalized_name_list(snapshot.get('callable_tool_names') or []),
            'candidate_tool_names': cls._normalized_name_list(
                snapshot.get('candidate_tool_names')
                or snapshot.get('candidate_tools')
                or []
            ),
            'model_visible_tool_names': cls._normalized_name_list(snapshot.get('model_visible_tool_names') or []),
            'provider_tool_names': cls._normalized_name_list(
                snapshot.get('provider_tool_names') or []
            ),
            'lightweight_tool_ids': cls._normalized_name_list(snapshot.get('lightweight_tool_ids') or []),
            'provider_tool_bundle_seeded': bool(snapshot.get('provider_tool_bundle_seeded')),
            'model_visible_tool_selection_trace': dict(snapshot.get('model_visible_tool_selection_trace') or {}),
        }

    @classmethod
    def _sanitize_callable_tool_snapshots(cls, snapshots: Any) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for index, item in enumerate(list(snapshots or []), start=1):
            snapshot = cls._sanitize_callable_tool_snapshot(item, default_index=index)
            if snapshot is None:
                continue
            normalized.append(snapshot)
        return normalized

    @staticmethod
    def _callable_tool_snapshot_fingerprint(snapshot: dict[str, Any]) -> str:
        comparable = dict(snapshot or {})
        comparable.pop('snapshot_index', None)
        comparable.pop('captured_at', None)
        return json.dumps(comparable, ensure_ascii=False, sort_keys=True)

    @classmethod
    def _build_callable_tool_snapshot(
        cls,
        *,
        frame: dict[str, Any],
        messages: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        if str(frame.get('phase') or '').strip() != 'before_model':
            return None
        message_payload = cls._runtime_message_payload(messages) or {}
        snapshot = cls._sanitize_callable_tool_snapshot(
            {
                'phase': str(frame.get('phase') or ''),
                'active_round_id': str(frame.get('active_round_id') or ''),
                'active_round_tool_call_ids': list(frame.get('active_round_tool_call_ids') or []),
                'messages_count': len(list(messages or [])),
                'callable_tool_names': list(frame.get('callable_tool_names') or message_payload.get('callable_tool_names') or []),
                'candidate_tool_names': list(
                    frame.get('candidate_tool_names')
                    or message_payload.get('candidate_tool_names')
                    or message_payload.get('candidate_tools')
                    or []
                ),
                'model_visible_tool_names': list(frame.get('model_visible_tool_names') or []),
                'provider_tool_names': list(frame.get('provider_tool_names') or []),
                'lightweight_tool_ids': list(frame.get('lightweight_tool_ids') or []),
                'provider_tool_bundle_seeded': bool(
                    dict(frame.get('model_visible_tool_selection_trace') or {}).get('provider_tool_bundle_seeded')
                ),
                'model_visible_tool_selection_trace': dict(frame.get('model_visible_tool_selection_trace') or {}),
            }
        )
        if snapshot is None:
            return None
        if not any(
            [
                snapshot['callable_tool_names'],
                snapshot['candidate_tool_names'],
                snapshot['model_visible_tool_names'],
                snapshot['provider_tool_names'],
                snapshot['lightweight_tool_ids'],
            ]
        ):
            return None
        return snapshot

    @classmethod
    def _append_callable_tool_snapshot(
        cls,
        *,
        existing_snapshots: Any,
        frame: dict[str, Any],
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        normalized = cls._sanitize_callable_tool_snapshots(existing_snapshots)
        current = cls._build_callable_tool_snapshot(frame=frame, messages=messages)
        if current is None:
            return normalized
        if normalized:
            previous = normalized[-1]
            if cls._callable_tool_snapshot_fingerprint(previous) == cls._callable_tool_snapshot_fingerprint(current):
                return normalized
        return [
            *normalized,
            {
                **current,
                'snapshot_index': len(normalized) + 1,
                'captured_at': _precise_now_iso(),
            },
        ]

    @classmethod
    def _frame_has_active_children(cls, frame: dict[str, Any]) -> bool:
        for item in list(frame.get('child_pipelines') or []):
            status = str((item or {}).get('status') or '').strip().lower()
            if status in {'queued', 'running'}:
                return True
        return False

    @classmethod
    def _frame_has_active_tools(cls, frame: dict[str, Any]) -> bool:
        for item in list(frame.get('tool_calls') or []):
            status = str((item or {}).get('status') or '').strip().lower()
            if status in {'queued', 'running'}:
                return True
        return False

    @classmethod
    def _frame_index_payload(cls, frames: list[dict[str, Any]]) -> tuple[list[str], list[str], list[str]]:
        active_ids = sorted({str(item.get('node_id') or '') for item in frames if str(item.get('node_id') or '').strip()})
        runnable_ids = sorted(
            {
                str(item.get('node_id') or '')
                for item in frames
                if (
                    str(item.get('phase') or '') in {'before_model', 'waiting_tool_results', 'after_model', 'message_distribution'}
                    or cls._frame_has_active_tools(item)
                )
                and str(item.get('node_id') or '').strip()
            }
        )
        waiting_ids = sorted(
            {
                str(item.get('node_id') or '')
                for item in frames
                if (
                    str(item.get('phase') or '') in {'waiting_children', 'waiting_acceptance'}
                    or cls._frame_has_active_children(item)
                )
                and str(item.get('node_id') or '').strip()
            }
        )
        return active_ids, runnable_ids, waiting_ids

    @staticmethod
    def _is_terminal_status(status: Any) -> bool:
        return str(status or '').strip().lower() in {'success', 'failed'}

    @classmethod
    def _coerce_terminal_runtime_state(cls, payload: dict[str, Any]) -> dict[str, Any]:
        state = dict(payload or {})
        state['active_node_ids'] = []
        state['runnable_node_ids'] = []
        state['waiting_node_ids'] = []
        state['frames'] = []
        return cls._sanitize_runtime_state(state)

    def _fallback_task_temp_dir(self) -> str:
        # 与 MainRuntimeService._temp_root() 同一个根：`_effective_task_temp_dir` 靠
        # 比对这两个值识别"meta 里只是兜底、并非每任务目录"，两边不同根会让它把
        # 整个 temp 根当成某任务的目录去做对账/删除。
        return str(data_work_path('temp').resolve(strict=False))

    def _normalize_task_temp_dir(self, value: Any) -> str:
        raw = str(value or '').strip()
        if not raw:
            return self._fallback_task_temp_dir()
        try:
            return str(Path(raw).expanduser().resolve(strict=False))
        except Exception:
            return self._fallback_task_temp_dir()

    def _default_runtime_meta(self, *, last_visible_output_at: str = '') -> dict[str, Any]:
        return {
            'updated_at': now_iso(),
            'last_visible_output_at': str(last_visible_output_at or '').strip(),
            # 展示锚点：只随真实可见输出前进；重启恢复、恢复暂停、待命重锚只移动
            # 上面的静默锚点，不得改写它。
            'last_run_at': '',
            'last_stall_notice_bucket_minutes': 0,
            'stall_notice_anchor': '',
            'stall_delivery_count': 0,
            'stall_standby_disarmed_at': '',
            'task_temp_dir': self._fallback_task_temp_dir(),
            'dispatch_limits': {'execution': 0, 'inspection': 0, 'pool': 0},
            'dispatch_running': {'execution': 0, 'inspection': 0},
            'dispatch_queued': {'execution': 0, 'inspection': 0},
            'summary_fingerprint': '',
            'summary_last_published_at': '',
            'governance': _default_governance_state(),
        }

    @classmethod
    def _sanitize_governance_state(cls, payload: Any) -> dict[str, Any]:
        current = dict(payload or {}) if isinstance(payload, dict) else {}
        history_payload: list[dict[str, Any]] = []
        for item in list(current.get('history') or []):
            if not isinstance(item, dict):
                continue
            snapshot = dict(item.get('trigger_snapshot') or {}) if isinstance(item.get('trigger_snapshot'), dict) else {}
            history_payload.append(
                {
                    'triggered_at': str(item.get('triggered_at') or '').strip(),
                    'trigger_reason': str(item.get('trigger_reason') or '').strip(),
                    'trigger_snapshot': {
                        'max_depth': max(0, int(snapshot.get('max_depth') or 0)),
                        'total_nodes': max(0, int(snapshot.get('total_nodes') or 0)),
                    },
                    'decision': str(item.get('decision') or '').strip(),
                    'decision_reason': str(item.get('decision_reason') or '').strip(),
                    'decision_evidence': [
                        str(line).strip()
                        for line in list(item.get('decision_evidence') or [])
                        if str(line).strip()
                    ],
                    'review_artifact_ref': str(item.get('review_artifact_ref') or '').strip(),
                    'limited_depth': (
                        None if item.get('limited_depth') in {None, ''} else max(0, int(item.get('limited_depth') or 0))
                    ),
                    'error_text': str(item.get('error_text') or '').strip(),
                }
            )
        hard_limited_depth = current.get('hard_limited_depth')
        return {
            'enabled': bool(current.get('enabled', True)),
            'frozen': bool(current.get('frozen')),
            'review_inflight': bool(current.get('review_inflight')),
            'depth_baseline': max(1, int(current.get('depth_baseline') or 1)),
            'node_count_baseline': max(1, int(current.get('node_count_baseline') or 1)),
            'hard_limited_depth': None if hard_limited_depth in {None, ''} else max(0, int(hard_limited_depth or 0)),
            'latest_limit_reason': str(current.get('latest_limit_reason') or '').strip(),
            'supervision_disabled_after_limit': bool(current.get('supervision_disabled_after_limit')),
            'history': history_payload,
        }

    def initialize_task(self, task: TaskRecord, root: NodeRecord) -> tuple[TaskRecord, NodeRecord]:
        with self._task_lock(task.task_id):
            task = task.model_copy(
                update={
                    'is_unread': True,
                    'brief_text': _single_line_text(task.user_request),
                    'updated_at': now_iso(),
                }
            )
            root = root.model_copy(update={'updated_at': now_iso()})
            self._store.upsert_task(task)
            self._store.upsert_node(root)
            self._sync_node_read_models_locked(root)
            created_anchor = _precise_now_iso()
            self.update_task_runtime_meta(
                task.task_id,
                last_visible_output_at=created_anchor,
                last_run_at=created_anchor,
                last_stall_notice_bucket_minutes=0,
            )
            self.upsert_frame(
                task.task_id,
                self._default_frame(node_id=root.node_id, depth=root.depth, node_kind=root.node_kind, phase='before_model'),
                publish_snapshot=False,
            )
            self.refresh_task_view(task.task_id, mark_unread=True)
            return task, root

    def create_node(self, task_id: str, node: NodeRecord) -> NodeRecord:
        with self._task_lock(task_id):
            self._store.upsert_node(node)
            self._sync_node_read_models_locked(node)
            task = self._store.get_task(task_id)
            if task is not None:
                self._publish_task_node_patch_locked(task=task, node=node)
                parent_node_id = str(node.parent_node_id or '').strip()
                if parent_node_id:
                    parent = self._store.get_node(parent_node_id)
                    if parent is not None and str(parent.task_id or '').strip() == str(task.task_id or '').strip():
                        self._sync_node_read_models_preserving_trace(parent)
                        self._publish_task_node_patch_locked(task=task, node=parent)
            self.refresh_task_view(task_id, mark_unread=True)
            return node

    def create_child_and_bind_spawn_entry(
        self,
        *,
        task_id: str,
        parent_node_id: str,
        cache_key: str,
        entry_index: int,
        child: NodeRecord,
    ) -> NodeRecord:
        normalized_task_id = str(task_id or '').strip()
        normalized_parent_node_id = str(parent_node_id or '').strip()
        normalized_cache_key = str(cache_key or '').strip()
        normalized_entry_index = int(entry_index)
        with self._task_lock(normalized_task_id):
            task = self._store.get_task(normalized_task_id)
            parent = self._store.get_node(normalized_parent_node_id)
            if task is None or parent is None or str(parent.task_id or '').strip() != normalized_task_id:
                raise ValueError('parent node missing during child bind')

            child_metadata = dict(child.metadata or {})
            child_metadata['spawn_owner_parent_node_id'] = normalized_parent_node_id
            child_metadata['spawn_owner_round_id'] = normalized_cache_key
            child_metadata['spawn_owner_entry_index'] = normalized_entry_index
            child_metadata['spawn_owner_kind'] = 'child'
            persisted_child = child.model_copy(
                update={
                    'task_id': normalized_task_id,
                    'parent_node_id': normalized_parent_node_id,
                    'updated_at': now_iso(),
                    'metadata': child_metadata,
                }
            )
            self._store.upsert_node(persisted_child)

            operations = dict((parent.metadata or {}).get('spawn_operations') or {})
            payload = dict(operations.get(normalized_cache_key) or {})
            entries = list(payload.get('entries') or [])
            if normalized_entry_index < 0 or normalized_entry_index >= len(entries) or not isinstance(entries[normalized_entry_index], dict):
                raise ValueError('spawn entry missing during child bind')
            def _bind_entry(record: NodeRecord) -> NodeRecord:
                # 必须在写锁内重读 metadata：用进入函数时的 parent 快照整块覆盖，
                # 会把这两次读写之间写入的其它键（例如 enter_wait 的
                # node_wait_wake_on）静默抹掉，唤醒策略随即退化成「任意消息都醒」。
                metadata = dict(record.metadata or {})
                current_operations = dict(metadata.get('spawn_operations') or {})
                current_payload = dict(current_operations.get(normalized_cache_key) or {})
                current_entries = list(current_payload.get('entries') or [])
                if (
                    0 <= normalized_entry_index < len(current_entries)
                    and isinstance(current_entries[normalized_entry_index], dict)
                ):
                    current_entry = dict(current_entries[normalized_entry_index] or {})
                    current_entry['child_node_id'] = persisted_child.node_id
                    current_entries[normalized_entry_index] = current_entry
                    current_payload['entries'] = current_entries
                    current_operations[normalized_cache_key] = current_payload
                    metadata['spawn_operations'] = current_operations
                return record.model_copy(update={'metadata': metadata, 'updated_at': now_iso()})

            persisted_parent = self._store.update_node(normalized_parent_node_id, _bind_entry)

            self._sync_node_read_models_locked(persisted_child)
            if persisted_parent is not None:
                self._sync_node_read_models_preserving_trace(persisted_parent)
            self._publish_task_node_patch_locked(task=task, node=persisted_child)
            if persisted_parent is not None:
                self._publish_task_node_patch_locked(task=task, node=persisted_parent)
            self.refresh_task_view(normalized_task_id, mark_unread=True)
            return persisted_child

    def update_node_input(self, task_id: str, node_id: str, content: str) -> NodeRecord | None:
        with self._task_lock(task_id):
            summarized = self._guard_bookkeeping_write(
                lambda: self._summarize_node_input(task_id=task_id, node_id=node_id, content=content),
                task_id=task_id,
                node_id=node_id,
                source_kind='node_input',
            )
            if summarized is None:
                return None
            text, ref = summarized
            updated = self._store.update_node(
                node_id,
                lambda record: record.model_copy(update={'input': text, 'input_ref': ref, 'updated_at': now_iso()}),
            )
            task = self._store.get_task(task_id)
            if updated is not None and task is not None:
                self._sync_node_read_models_locked(updated, invalidate_execution_trace_ref=True)
                self._publish_task_node_patch_locked(task=task, node=updated)
            return updated

    def record_tool_result_batch(
        self,
        *,
        task_id: str,
        node_id: str,
        response_tool_calls: list[Any],
        results: list[dict[str, Any]],
    ) -> list[TaskProjectionToolResultRecord]:
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            node = self._store.get_node(node_id)
            if task is None or node is None:
                return []
            if str(node.task_id or '').strip() != str(task_id or '').strip():
                return []

            existing_records = list(self._store.list_task_node_tool_results(task_id, node_id) or [])
            order_by_call_id = {
                str(item.tool_call_id or '').strip(): int(item.order_index or 0)
                for item in existing_records
                if str(item.tool_call_id or '').strip()
            }
            next_order_index = max([int(item.order_index or 0) for item in existing_records], default=0) + 1
            persisted: list[TaskProjectionToolResultRecord] = []

            for index, call in enumerate(list(response_tool_calls or [])):
                tool_message = dict((results[index] or {}).get('tool_message') or {}) if index < len(results) else {}
                live_state = dict((results[index] or {}).get('live_state') or {}) if index < len(results) else {}
                tool_call_id = str(
                    tool_message.get('tool_call_id')
                    or getattr(call, 'id', '')
                    or live_state.get('tool_call_id')
                    or ''
                ).strip()
                if not tool_call_id:
                    continue
                order_index = order_by_call_id.get(tool_call_id)
                if not order_index:
                    order_index = next_order_index
                    next_order_index += 1
                    order_by_call_id[tool_call_id] = order_index

                arguments = self._normalize_tool_call_arguments(getattr(call, 'arguments', {}))
                arguments_text = json.dumps(arguments, ensure_ascii=False, indent=2) if arguments else ''
                # 剥回容器的只是参数名；`arguments_text` 保留模型那条原文，两者不互相覆盖。
                coerced_names = [
                    str(item)
                    for item in list(live_state.get(ARGUMENT_COERCION_FIELD) or [])
                    if str(item or '').strip()
                ]
                content = tool_message.get('content')
                preview_text, output_ref = self._tool_result_summary_and_ref(content)
                record = TaskProjectionToolResultRecord(
                    task_id=task_id,
                    node_id=node_id,
                    tool_call_id=tool_call_id,
                    order_index=order_index,
                    tool_name=str(
                        tool_message.get('name')
                        or getattr(call, 'name', '')
                        or live_state.get('tool_name')
                        or 'tool'
                    ),
                    arguments_text=arguments_text,
                    status=str(live_state.get('status') or tool_message.get('status') or 'success'),
                    started_at=str(tool_message.get('started_at') or live_state.get('started_at') or ''),
                    finished_at=str(tool_message.get('finished_at') or live_state.get('finished_at') or ''),
                    elapsed_seconds=self._coerce_elapsed_seconds(
                        live_state.get('elapsed_seconds', tool_message.get('elapsed_seconds'))
                    ),
                    output_preview_text=str(preview_text or ''),
                    output_ref=str(output_ref or ''),
                    ephemeral=bool(tool_message.get('ephemeral') or live_state.get('ephemeral')),
                    payload={
                        'parsed_payload': self._parse_tool_result_payload(content),
                        # 这次调用实际走的道（D15）：normal / reused / corrected / illegal_reuse。
                        # 由执行侧按 call 交接，不在这里用回执文本反推。
                        'execution_path': str(live_state.get('execution_path') or 'normal'),
                        # 补格（`corrected` 的第二读法：同一份入参重发 / 换了参数再调）。
                        # 没记过就不写这个键，省得读者以为空串是一档状态。
                        **(
                            {STAGED_REPLAY_FIELD: str(live_state.get(STAGED_REPLAY_FIELD) or '').strip()}
                            if str(live_state.get(STAGED_REPLAY_FIELD) or '').strip()
                            else {}
                        ),
                        # 打了标记却被显式参数顶掉（形状不允许），与"根本没打标记"分开数。
                        **(
                            {REUSE_FLAG_IGNORED_FIELD: True}
                            if bool(live_state.get(REUSE_FLAG_IGNORED_FIELD))
                            else {}
                        ),
                        # 只交契约、没执行：节点详情据此把该行画成"加载 tool"卡片。
                        **(
                            {CONTRACT_DELIVERY_FIELD: str(live_state.get(CONTRACT_DELIVERY_FIELD) or '').strip()}
                            if str(live_state.get(CONTRACT_DELIVERY_FIELD) or '').strip()
                            else {}
                        ),
                        # 入参被剥回容器的那些参数名（上游把数组/对象发成了它自己的 JSON 文本）。
                        # 没剥过就不写这个键，和上面几格同一口径：空串不是一档状态。
                        **({ARGUMENT_COERCION_FIELD: coerced_names} if coerced_names else {}),
                    },
                )
                self._store.upsert_task_node_tool_result(record)
                persisted.append(record)

            if persisted:
                self._sync_node_read_models_locked(node, invalidate_execution_trace_ref=True)
                self._publish_task_node_patch_locked(task=task, node=node)
                self.refresh_task_view(task_id, mark_unread=True)
            return persisted

    def record_node_tool_job_terminal(
        self,
        task_id: str,
        node_id: str,
        tool_call_id: str,
        *,
        status: str,
        output_preview: str = '',
        output_ref: str = '',
        payload_patch: dict[str, Any] | None = None,
        finished_at: str = '',
        elapsed_seconds: float | None = None,
    ) -> bool:
        """节点后台工具作业终态回写：定位同一 tool_call 的既有行就地覆盖。

        交接回执行的身份是 (task_id, node_id, tool_call_id)；终态覆盖不新增
        第二条调用记录，原始回执保存在 payload.background_terminal.receipt 里。
        没有既有行（交接回执还没落盘就终态）时按 order_index 追加一行。
        """
        normalized_call = str(tool_call_id or '').strip()
        if not normalized_call:
            return False
        with self._task_lock(task_id):
            node = self._store.get_node(node_id)
            if node is None or str(node.task_id or '').strip() != str(task_id or '').strip():
                return False
            existing_records = list(self._store.list_task_node_tool_results(task_id, node_id) or [])
            target = next(
                (item for item in existing_records if str(item.tool_call_id or '').strip() == normalized_call),
                None,
            )
            merged_payload: dict[str, Any] = dict(target.payload or {}) if target is not None else {}
            receipt = merged_payload.get('background_terminal') if isinstance(merged_payload.get('background_terminal'), dict) else {}
            if target is not None and not receipt:
                # 保留原始交接回执文本，终态覆盖后仍可追溯。
                merged_payload['background_terminal'] = {
                    'receipt_status': str(target.status or ''),
                    'receipt_preview': str(target.output_preview_text or ''),
                }
            if isinstance(payload_patch, dict) and payload_patch:
                merged_payload.update(payload_patch)
            record = TaskProjectionToolResultRecord(
                task_id=task_id,
                node_id=node_id,
                tool_call_id=normalized_call,
                order_index=int(target.order_index or 0) if target is not None else (
                    max([int(item.order_index or 0) for item in existing_records], default=0) + 1
                ),
                tool_name=str(target.tool_name or 'tool') if target is not None else 'tool',
                arguments_text=str(target.arguments_text or '') if target is not None else '',
                status=str(status or 'success'),
                started_at=str(target.started_at or '') if target is not None else '',
                finished_at=str(finished_at or now_iso()),
                elapsed_seconds=(
                    float(elapsed_seconds)
                    if elapsed_seconds is not None
                    else (float(target.elapsed_seconds or 0) if target is not None else 0.0)
                ),
                output_preview_text=str(output_preview or ''),
                output_ref=str(output_ref or ''),
                ephemeral=bool(target.ephemeral) if target is not None else False,
                payload=merged_payload,
            )
            self._store.upsert_task_node_tool_result(record)
            self._sync_node_read_models_locked(node, invalidate_execution_trace_ref=True)
            task = self._store.get_task(task_id)
            if task is not None:
                self._publish_task_node_patch_locked(task=task, node=node)
                self.refresh_task_view(task_id, mark_unread=True)
            return True

    @staticmethod
    def _tool_result_payload_ref(payload: dict[str, Any]) -> str:
        output_ref = str(
            payload.get('output_ref')
            or payload.get('resolved_ref')
            or payload.get('wrapper_ref')
            or payload.get('requested_ref')
            or payload.get('ref')
            or ''
        ).strip()
        if output_ref:
            return output_ref
        nested = parse_content_envelope(payload.get('content_ref'))
        if nested is not None:
            return str(nested.ref or nested.wrapper_ref or nested.resolved_ref or '').strip()
        return ''

    @classmethod
    def _tool_result_summary_and_ref(cls, value: Any) -> tuple[str, str]:
        summary, output_ref = content_summary_and_ref(value)
        envelope = parse_content_envelope(value)
        if envelope is not None:
            resolved_ref = str(envelope.resolved_ref or envelope.ref or envelope.wrapper_ref or '').strip()
            if resolved_ref:
                output_ref = resolved_ref
            if str(envelope.summary or '').strip():
                summary = str(envelope.summary or '').strip()
            return summary, output_ref
        parsed_payload = cls._parse_tool_result_payload(value)
        if isinstance(parsed_payload, dict):
            payload_ref = cls._tool_result_payload_ref(parsed_payload)
            if payload_ref:
                output_ref = payload_ref
            payload_summary = str(parsed_payload.get('summary') or '').strip()
            if payload_summary:
                summary = payload_summary
        return summary, output_ref

    def upsert_synthetic_tool_result(
        self,
        *,
        task_id: str,
        node_id: str,
        tool_call_id: str,
        tool_name: str,
        status: str,
        output_text: str = '',
        output_ref: str = '',
        arguments_text: str = '',
        started_at: str = '',
        finished_at: str = '',
        elapsed_seconds: float | None = None,
        payload: dict[str, Any] | None = None,
    ) -> TaskProjectionToolResultRecord | None:
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            node = self._store.get_node(node_id)
            if task is None or node is None:
                return None
            if str(node.task_id or '').strip() != str(task_id or '').strip():
                return None
            existing_records = list(self._store.list_task_node_tool_results(task_id, node_id) or [])
            order_by_call_id = {
                str(item.tool_call_id or '').strip(): int(item.order_index or 0)
                for item in existing_records
                if str(item.tool_call_id or '').strip()
            }
            order_index = order_by_call_id.get(str(tool_call_id or '').strip())
            if not order_index:
                order_index = max([int(item.order_index or 0) for item in existing_records], default=0) + 1
            record = TaskProjectionToolResultRecord(
                task_id=task_id,
                node_id=node_id,
                tool_call_id=str(tool_call_id or '').strip(),
                order_index=int(order_index or 0),
                tool_name=str(tool_name or '').strip() or 'tool',
                arguments_text=str(arguments_text or ''),
                status=str(status or '').strip(),
                started_at=str(started_at or ''),
                finished_at=str(finished_at or ''),
                elapsed_seconds=self._coerce_elapsed_seconds(elapsed_seconds),
                output_preview_text=str(output_text or ''),
                output_ref=str(output_ref or ''),
                ephemeral=False,
                payload={'parsed_payload': dict(payload or {})},
            )
            self._store.upsert_task_node_tool_result(record)
            return record

    @staticmethod
    def _normalize_tool_call_arguments(arguments: Any) -> dict[str, Any]:
        if isinstance(arguments, dict):
            source = arguments
        elif isinstance(arguments, str):
            text = str(arguments or '').strip()
            if not text:
                return {}
            try:
                parsed = json.loads(text)
            except Exception:
                return {}
            if not isinstance(parsed, dict):
                return {}
            source = parsed
        elif arguments is None:
            return {}
        else:
            try:
                parsed = dict(arguments)
            except Exception:
                return {}
            if not isinstance(parsed, dict):
                return {}
            source = parsed
        normalized: dict[str, Any] = {}
        for key, value in source.items():
            key_text = str(key or '').strip()
            if key_text:
                normalized[key_text] = value
        return normalized

    @staticmethod
    def _tool_call_headers(tool_calls: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        return [
            {key: value for key, value in item.items() if key != 'arguments'}
            for item in list(tool_calls or [])
            if isinstance(item, dict)
        ]

    @classmethod
    def _entry_without_arguments(cls, entry: NodeOutputEntry) -> NodeOutputEntry:
        if not any('arguments' in item for item in list(entry.tool_calls or []) if isinstance(item, dict)):
            return entry
        return entry.model_copy(update={'tool_calls': cls._tool_call_headers(entry.tool_calls)})

    def append_node_output(
        self,
        task_id: str,
        node_id: str,
        *,
        content: str,
        tool_calls: list[dict[str, Any]] | None = None,
        reasoning_content: str = '',
        reasoning_items: list[dict[str, Any]] | None = None,
        reasoning_seconds: float | None = None,
        usage_attempts: list[Any] | None = None,
        model_messages: list[dict[str, Any]] | None = None,
        request_messages: list[dict[str, Any]] | None = None,
        prompt_cache_key: str | None = None,
        request_message_count: int | None = None,
        request_message_chars: int | None = None,
        actual_tool_schemas: list[dict[str, Any]] | None = None,
        callable_tool_names: list[str] | None = None,
        provider_tool_names: list[str] | None = None,
        provider_tool_bundle_seeded: bool = False,
        provider_tool_bundle_mode: str = '',
        provider_tool_exposure_revision: str = '',
        provider_tool_exposure_commit_reason: str = '',
        route_admission_group: str = '',
        route_admission_index: int = -1,
        route_served_group: str = '',
        route_served_index: int = -1,
        route_escalation_count: int = 0,
        route_escalation_reason: str = '',
        route_throttle_dimensions: str = '',
        request_seed_source: str = '',
        request_seed_source_before_compaction: str = '',
        request_seed_message_count: int = 0,
        provider_request_meta: dict[str, Any] | None = None,
        provider_request_body: dict[str, Any] | None = None,
        token_preflight_diagnostics: dict[str, Any] | None = None,
        send_diagnostics: dict[str, Any] | None = None,
        stream_incomplete: bool = False,
    ) -> NodeRecord | None:
        with self._task_lock(task_id):
            current = self._store.get_node(node_id)
            call_index = (
                int(getattr(current, 'output_prefix_count', 0) or 0)
                + len(list(getattr(current, 'output', []) or []))
                + 1
                if current is not None
                else 1
            )
            changed_at = now_iso()
            tracked_usage = bool(getattr(getattr(current, 'token_usage', None), 'tracked', False))
            delta_usage = None
            delta_usage_by_model: list[Any] = []
            if usage_attempts is not None and tracked_usage:
                delta_usage, delta_usage_by_model = build_token_usage_from_attempts(usage_attempts, tracked=True)
            current_frame = self._store.get_task_runtime_frame(task_id, node_id)
            current_frame_payload = dict(current_frame.payload or {}) if current_frame is not None else {}
            active_preflight_diagnostics = dict(
                token_preflight_diagnostics
                or current_frame_payload.get('token_preflight_diagnostics')
                or {}
            )
            fallback_estimated_input_tokens = int(
                active_preflight_diagnostics.get('final_request_tokens')
                or active_preflight_diagnostics.get('estimated_total_tokens')
                or 0
            )
            fallback_provider_model = str(active_preflight_diagnostics.get('provider_model') or '').strip()

            text, ref = self._summarize_content(
                content,
                task_id=task_id,
                node_id=node_id,
                display_name=f'node-output:{node_id}:{call_index}',
                source_kind='node_output',
            )
            actual_request_payload = self._actual_request_artifact_payload(
                task_id=task_id,
                node_id=node_id,
                call_index=call_index,
                created_at=changed_at,
                model_messages=model_messages,
                request_messages=request_messages,
                prompt_cache_key=prompt_cache_key,
                request_message_count=request_message_count,
                request_message_chars=request_message_chars,
                actual_tool_schemas=actual_tool_schemas,
                callable_tool_names=callable_tool_names,
                provider_tool_names=provider_tool_names,
                provider_tool_bundle_seeded=provider_tool_bundle_seeded,
                provider_tool_bundle_mode=provider_tool_bundle_mode,
                provider_tool_exposure_revision=provider_tool_exposure_revision,
                provider_tool_exposure_commit_reason=provider_tool_exposure_commit_reason,
                route_admission_group=route_admission_group,
                route_admission_index=route_admission_index,
                route_served_group=route_served_group,
                route_served_index=route_served_index,
                route_escalation_count=route_escalation_count,
                route_escalation_reason=route_escalation_reason,
                route_throttle_dimensions=route_throttle_dimensions,
                request_seed_source=request_seed_source,
                request_seed_source_before_compaction=request_seed_source_before_compaction,
                request_seed_message_count=request_seed_message_count,
                provider_request_meta=provider_request_meta,
                provider_request_body=provider_request_body,
                send_diagnostics=send_diagnostics,
            )
            if actual_request_payload is not None:
                observed_input_truth = self._build_observed_input_truth_from_attempts(
                    usage_attempts=usage_attempts,
                    actual_request_hash=str(actual_request_payload.get('actual_request_hash') or '').strip(),
                    fallback_estimated_input_tokens=fallback_estimated_input_tokens,
                    fallback_provider_model=fallback_provider_model,
                )
                if observed_input_truth:
                    actual_request_payload['observed_input_truth'] = dict(observed_input_truth)
            else:
                observed_input_truth = self._build_observed_input_truth_from_attempts(
                    usage_attempts=usage_attempts,
                    actual_request_hash='',
                    fallback_estimated_input_tokens=fallback_estimated_input_tokens,
                    fallback_provider_model=fallback_provider_model,
                )
            actual_request_ref = self._persist_actual_request_artifact(
                task_id=task_id,
                node_id=node_id,
                call_index=call_index,
                payload=actual_request_payload,
            )
            resolved_prompt_cache_key_hash = str(
                current_frame_payload.get('prompt_cache_key_hash')
                or ((actual_request_payload or {}).get('prompt_cache_key_hash') if actual_request_payload is not None else '')
                or ''
            ).strip()
            resolved_actual_request_hash = str(
                ((actual_request_payload or {}).get('actual_request_hash') if actual_request_payload is not None else '')
                or current_frame_payload.get('actual_request_hash')
                or ''
            ).strip()
            resolved_actual_request_message_count = int(
                ((actual_request_payload or {}).get('actual_request_message_count') if actual_request_payload is not None else 0)
                or current_frame_payload.get('actual_request_message_count')
                or 0
            )
            resolved_actual_tool_schema_hash = str(
                ((actual_request_payload or {}).get('actual_tool_schema_hash') if actual_request_payload is not None else '')
                or current_frame_payload.get('actual_tool_schema_hash')
                or ''
            ).strip()

            def _mutate(record: NodeRecord) -> NodeRecord:
                # 行内最多留「最新一拍」的入参：这一拍的投影行要等工具执行回来才写
                # （record_tool_result_batch），界面要在飞回合显示入参；下一拍追加时旧条目
                # 一律摘掉。不摘就是每拍把全部历史入参重读重抄一遍——实盘在跑的任务
                # task:1d9cddf9858e 在 output 里内联 52,449 条调用的入参共 54.0 MB，
                # 而这批条目自己的正文只有 2.25 MB。
                output = [self._entry_without_arguments(entry) for entry in record.output]
                output.append(
                    NodeOutputEntry(
                        seq=int(getattr(record, 'output_prefix_count', 0) or 0) + len(output) + 1,
                        content=text,
                        content_ref=ref,
                        tool_calls=list(tool_calls or []),
                        reasoning_content=str(reasoning_content or ''),
                        reasoning_items=[
                            dict(item)
                            for item in list(reasoning_items or [])
                            if isinstance(item, dict)
                        ],
                        thinking=self._node_output_thinking_summary(
                            reasoning_content=reasoning_content,
                            reasoning_seconds=reasoning_seconds,
                            usage_attempts=usage_attempts,
                        ),
                        created_at=changed_at,
                    )
                )
                update: dict[str, Any] = {'output': output, 'updated_at': changed_at}
                if actual_request_payload is not None:
                    metadata_update = {
                        **dict(record.metadata or {}),
                        'latest_runtime_actual_request_ref': actual_request_ref,
                        'latest_runtime_prompt_cache_key_hash': resolved_prompt_cache_key_hash,
                        'latest_runtime_actual_request_hash': resolved_actual_request_hash,
                        'latest_runtime_actual_request_message_count': resolved_actual_request_message_count,
                        'latest_runtime_actual_tool_schema_hash': resolved_actual_tool_schema_hash,
                    }
                    if observed_input_truth:
                        metadata_update['latest_runtime_observed_input_truth'] = dict(observed_input_truth)
                    update['metadata'] = metadata_update
                elif observed_input_truth:
                    update['metadata'] = {
                        **dict(record.metadata or {}),
                        'latest_runtime_observed_input_truth': dict(observed_input_truth),
                    }
                span = self._observed_request_span_tokens(observed_input_truth, delta_usage)
                if span is not None:
                    metadata = dict(update.get('metadata') or record.metadata or {})
                    # 只在已有这一格时并最大值：存量节点的基线由读侧播种，写侧不替它扫台账。
                    if self._MAX_OBSERVED_SPAN_KEY in metadata:
                        metadata[self._MAX_OBSERVED_SPAN_KEY] = max(
                            int(metadata.get(self._MAX_OBSERVED_SPAN_KEY) or 0), span
                        )
                        update['metadata'] = metadata
                if delta_usage is not None and bool(getattr(record.token_usage, 'tracked', False)):
                    update['token_usage'] = merge_token_usage_records([record.token_usage, delta_usage], tracked=True)
                    update['token_usage_by_model'] = merge_token_usage_by_model(
                        [*list(record.token_usage_by_model or []), *delta_usage_by_model],
                        tracked=True,
                    )
                return record.model_copy(update=update)

            updated = self._store.update_node(node_id, _mutate)
            task = self._store.get_task(task_id)
            if updated is not None and task is not None:
                if actual_request_payload is not None and current_frame is not None:
                    self.update_frame(
                        task_id,
                        node_id,
                        lambda frame: {
                            **frame,
                            'actual_request_ref': actual_request_ref,
                            'prompt_cache_key_hash': (
                                str(frame.get('prompt_cache_key_hash') or '').strip() or resolved_prompt_cache_key_hash
                            ),
                            'actual_request_hash': resolved_actual_request_hash,
                            'actual_request_message_count': resolved_actual_request_message_count,
                            'actual_tool_schema_hash': resolved_actual_tool_schema_hash,
                            **(
                                {'observed_input_truth': dict(observed_input_truth)}
                                if observed_input_truth
                                else {}
                            ),
                        },
                        publish_snapshot=False,
                    )
                if delta_usage is not None and bool(getattr(task.token_usage, 'tracked', False)):
                    task = self._store.update_task(
                        task_id,
                        lambda current: current.model_copy(
                            update={
                                'token_usage': merge_token_usage_records([current.token_usage, delta_usage], tracked=True),
                                'updated_at': changed_at,
                            }
                        ),
                    ) or task
                self._sync_node_read_models_locked(updated, invalidate_execution_trace_ref=True)
                self._publish_task_node_patch_locked(task=task, node=updated)
                if delta_usage is not None:
                    self._publish_task_token_patch_locked(task=task)
                    model_call_payload = self._model_call_payload(
                        task_id=task_id,
                        node_id=node_id,
                        call_index=call_index,
                        model_messages=model_messages,
                        request_messages=request_messages,
                        prompt_cache_key=prompt_cache_key,
                        tool_calls=tool_calls,
                        delta_usage=delta_usage,
                        delta_usage_by_model=delta_usage_by_model,
                        actual_request_ref=actual_request_ref,
                        request_message_count=request_message_count,
                        request_message_chars=request_message_chars,
                        actual_tool_schemas=actual_tool_schemas,
                        callable_tool_names=callable_tool_names,
                        provider_tool_names=provider_tool_names,
                        provider_tool_bundle_seeded=provider_tool_bundle_seeded,
                        provider_tool_bundle_mode=provider_tool_bundle_mode,
                        provider_tool_exposure_revision=provider_tool_exposure_revision,
                        provider_tool_exposure_commit_reason=provider_tool_exposure_commit_reason,
                route_admission_group=route_admission_group,
                route_admission_index=route_admission_index,
                route_served_group=route_served_group,
                route_served_index=route_served_index,
                route_escalation_count=route_escalation_count,
                route_escalation_reason=route_escalation_reason,
                route_throttle_dimensions=route_throttle_dimensions,
                        request_seed_source=request_seed_source,
                        request_seed_source_before_compaction=request_seed_source_before_compaction,
                        request_seed_message_count=request_seed_message_count,
                        observed_input_truth=observed_input_truth,
                        usage_attempts=usage_attempts,
                        stream_incomplete=stream_incomplete,
                        send_diagnostics=send_diagnostics,
                        **self._sent_request_param_evidence(provider_request_body),
                    )
                    self._event_writer.append_task_model_call(
                        task_id=task_id,
                        node_id=node_id,
                        created_at=changed_at,
                        payload=model_call_payload,
                    )
                    self._dispatch_live_event_locked(task=task, event_type='task.model.call', data=model_call_payload)
                self._notify_task_visible_output(task_id, occurred_at=_precise_now_iso())
            root_node_id = str(getattr(task, 'root_node_id', '') or '').strip() if task is not None else ''
            if updated is not None and task is not None and delta_usage is not None and root_node_id and node_id != root_node_id:
                self._touch_task_summary_locked(task=task, mark_unread=True, updated_at=changed_at)
            else:
                self.refresh_task_view(task_id, mark_unread=True)
            if updated is not None:
                self._enqueue_node_output_fold(task_id, node_id, updated)
            return updated

    def record_distribution_model_call(
        self,
        task_id: str,
        node_id: str,
        *,
        call_index: int,
        usage_attempts: list[Any] | None,
        request_messages: list[dict[str, Any]] | None = None,
        tool_calls: list[dict[str, Any]] | None = None,
        actual_tool_schemas: list[dict[str, Any]] | None = None,
        callable_tool_names: list[str] | None = None,
        provider_tool_names: list[str] | None = None,
        request_message_count: int | None = None,
        request_message_chars: int | None = None,
    ) -> NodeRecord | None:
        """分发控制回合的模型调用入账：只写逐次调用账本与 token 用量，不产出节点输出。

        控制回合不经过 react_loop.run()，因此不会走 append_node_output；少了这一步，分发期
        的模型调用在 Token统计里完全隐形，节点与任务的用量也不含它。不带 prompt cache 键、
        不写 actual-request 工件、不标未读：这三项都是常规回合的副作用。
        """
        with self._task_lock(task_id):
            current = self._store.get_node(node_id)
            if current is None or not bool(getattr(current.token_usage, 'tracked', False)):
                return None
            changed_at = now_iso()
            delta_usage, delta_usage_by_model = build_token_usage_from_attempts(
                list(usage_attempts or []), tracked=True
            )
            current_frame = self._store.get_task_runtime_frame(task_id, node_id)
            current_frame_payload = dict(current_frame.payload or {}) if current_frame is not None else {}
            active_preflight_diagnostics = dict(current_frame_payload.get('token_preflight_diagnostics') or {})
            request_list = list(request_messages or [])
            observed_input_truth = self._build_observed_input_truth_from_attempts(
                usage_attempts=usage_attempts,
                actual_request_hash='',
                fallback_estimated_input_tokens=int(
                    active_preflight_diagnostics.get('final_request_tokens')
                    or active_preflight_diagnostics.get('estimated_total_tokens')
                    or 0
                ),
                fallback_provider_model=str(active_preflight_diagnostics.get('provider_model') or '').strip(),
            )
            payload = self._model_call_payload(
                task_id=task_id,
                node_id=node_id,
                call_index=call_index,
                call_kind='message_distribution',
                model_messages=request_list,
                request_messages=request_list,
                prompt_cache_key='',
                tool_calls=tool_calls,
                delta_usage=delta_usage,
                delta_usage_by_model=delta_usage_by_model,
                request_message_count=request_message_count,
                request_message_chars=request_message_chars,
                actual_tool_schemas=actual_tool_schemas,
                callable_tool_names=callable_tool_names,
                provider_tool_names=provider_tool_names,
                observed_input_truth=observed_input_truth,
                usage_attempts=usage_attempts,
            )

            span = self._observed_request_span_tokens(observed_input_truth, delta_usage)

            def _mutate(record: NodeRecord) -> NodeRecord:
                update: dict[str, Any] = {
                    'token_usage': merge_token_usage_records([record.token_usage, delta_usage], tracked=True),
                    'token_usage_by_model': merge_token_usage_by_model(
                        [*list(record.token_usage_by_model or []), *delta_usage_by_model],
                        tracked=True,
                    ),
                    'updated_at': changed_at,
                }
                if span is not None and self._MAX_OBSERVED_SPAN_KEY in dict(record.metadata or {}):
                    metadata = dict(record.metadata or {})
                    metadata[self._MAX_OBSERVED_SPAN_KEY] = max(
                        int(metadata.get(self._MAX_OBSERVED_SPAN_KEY) or 0), span
                    )
                    update['metadata'] = metadata
                return record.model_copy(update=update)

            updated = self._store.update_node(node_id, _mutate)
            self._event_writer.append_task_model_call(
                task_id=task_id,
                node_id=node_id,
                created_at=changed_at,
                payload=payload,
            )
            task = self._store.update_task(
                task_id,
                lambda current_task: current_task.model_copy(
                    update={
                        'token_usage': merge_token_usage_records(
                            [current_task.token_usage, delta_usage], tracked=True
                        ),
                        'updated_at': changed_at,
                    }
                ),
            )
            if task is not None:
                if updated is not None:
                    self._sync_node_read_models_locked(updated, invalidate_execution_trace_ref=True)
                    self._publish_task_node_patch_locked(task=task, node=updated)
                self._publish_task_token_patch_locked(task=task)
            return updated

    def update_node_check_result(self, task_id: str, node_id: str, check_result: str) -> NodeRecord | None:
        with self._task_lock(task_id):
            changed_at = now_iso()
            text, ref = self._summarize_content(
                check_result,
                task_id=task_id,
                node_id=node_id,
                display_name=f'check-result:{node_id}',
                source_kind='node_check_result',
            )
            updated = self._store.update_node(
                node_id,
                lambda record: record.model_copy(update={'check_result': text, 'check_result_ref': ref, 'updated_at': changed_at}),
            )
            task = self._store.get_task(task_id)
            if updated is not None and task is not None:
                self._sync_node_read_models_locked(updated)
                self._publish_task_node_patch_locked(task=task, node=updated)
                self._notify_task_visible_output(task_id, occurred_at=_precise_now_iso())
            self.refresh_task_view(task_id, mark_unread=True)
            return updated

    def update_node_output(self, task_id: str, node_id: str, final_output: str) -> NodeRecord | None:
        """提交输出落账（submit_final_result）：只写输出，不动状态与结束时间。

        执行节点等验收时状态仍是 in_progress，但用户此刻就该看到本次提交内容；
        终态由后续裁决/收尾照旧写。
        """
        with self._task_lock(task_id):
            changed_at = now_iso()
            final_text, final_ref = self._summarize_content(
                final_output,
                task_id=task_id,
                node_id=node_id,
                display_name=f'final-output:{node_id}',
                source_kind='node_final_output',
            )
            if not final_text:
                return self._store.get_node(node_id)
            updated = self._store.update_node(
                node_id,
                lambda record: record.model_copy(
                    update={
                        'final_output': final_text,
                        'final_output_ref': final_ref,
                        'updated_at': changed_at,
                    }
                ),
            )
            task = self._store.get_task(task_id)
            if updated is not None and task is not None:
                self._sync_node_read_models_locked(updated)
                self._publish_task_node_patch_locked(task=task, node=updated)
                self._notify_task_visible_output(task_id, occurred_at=_precise_now_iso())
            self.refresh_task_view(task_id, mark_unread=True)
            return updated

    def update_node_status(
        self,
        task_id: str,
        node_id: str,
        *,
        status: str,
        final_output: str = '',
        failure_reason: str = '',
    ) -> NodeRecord | None:
        with self._task_lock(task_id):
            changed_at = now_iso()
            final_text, final_ref = self._summarize_content(
                final_output,
                task_id=task_id,
                node_id=node_id,
                display_name=f'final-output:{node_id}',
                source_kind='node_final_output',
            )
            failure_text, _failure_ref = self._summarize_content(
                failure_reason,
                task_id=task_id,
                node_id=node_id,
                display_name=f'failure-output:{node_id}',
                source_kind='node_failure_output',
            )
            updated = self._store.update_node(
                node_id,
                lambda record: record.model_copy(
                    update={
                        'status': str(status or record.status),
                        'final_output': final_text or record.final_output,
                        'final_output_ref': final_ref or record.final_output_ref,
                        'failure_reason': failure_text or record.failure_reason,
                        'finished_at': changed_at if status in {'success', 'failed'} else record.finished_at,
                        'pause_requested': False if status in {'success', 'failed'} else record.pause_requested,
                        'is_paused': False if status in {'success', 'failed'} else record.is_paused,
                        'pause_reason': '' if status in {'success', 'failed'} else record.pause_reason,
                        'updated_at': changed_at,
                    }
                ),
            )
            propagated_node_ids: list[str] = []
            if updated is not None and str(status or '').strip().lower() in {'success', 'failed'}:
                self._store.delete_task_node_pause(node_id)
            if updated is not None:
                propagated_node_ids = self._sync_acceptance_terminal_status(
                    task_id=task_id,
                    acceptance_node=updated,
                )
            task = self._store.get_task(task_id)
            if updated is not None and task is not None:
                self._sync_node_read_models_locked(updated)
                self._publish_task_node_patch_locked(task=task, node=updated)
                for propagated_node_id in propagated_node_ids:
                    if not str(propagated_node_id or '').strip() or propagated_node_id == node_id:
                        continue
                    propagated = self._store.get_node(propagated_node_id)
                    if propagated is not None:
                        self._sync_node_read_models_locked(propagated)
                        self._publish_task_node_patch_locked(task=task, node=propagated)
                self._notify_task_visible_output(task_id, occurred_at=_precise_now_iso())
            if updated is not None and str(status or '').strip().lower() in {'success', 'failed'}:
                # 节点终态已提交：同步通知生命周期层关掉该节点的后台域（快速钩子，
                # 只关准入并发起异步收尾，不在这里等待 OS 退出）。
                self._notify_node_lifecycle(
                    action='node_terminal',
                    task_id=task_id,
                    node_id=node_id,
                    reason=str(failure_reason or final_output or '')[:200],
                )
            self.refresh_task_view(task_id, mark_unread=True)
            return updated

    def record_node_file_change(
        self,
        task_id: str,
        node_id: str,
        *,
        path: str,
        change_type: str,
    ) -> NodeRecord | None:
        normalized_path = str(path or '').strip()
        normalized_change_type = str(change_type or 'modified').strip().lower()
        if not normalized_path:
            return None
        if normalized_change_type not in {'created', 'modified', 'deleted'}:
            normalized_change_type = 'modified'
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            if task is None:
                return None

            def _mutate(record: NodeRecord) -> NodeRecord:
                metadata = dict(record.metadata or {})
                current_changes = normalize_tool_file_changes(metadata.get('tool_file_changes'))
                next_changes = self._merge_tool_file_changes(
                    current_changes,
                    path=normalized_path,
                    change_type=normalized_change_type,
                )
                current_payload = [item.model_dump(mode='json') for item in current_changes]
                next_payload = [item.model_dump(mode='json') for item in next_changes]
                if current_payload == next_payload:
                    return record
                metadata['tool_file_changes'] = next_payload
                return record.model_copy(update={'metadata': metadata, 'updated_at': now_iso()})

            updated = self._store.update_node(node_id, _mutate)
            if updated is not None:
                self._sync_node_read_models_locked(updated, invalidate_execution_trace_ref=True)
                self._publish_task_node_patch_locked(task=task, node=updated)
                self.refresh_task_view(task_id, mark_unread=True)
            return updated

    @staticmethod
    def _acceptance_failure_text(node: NodeRecord) -> str:
        for candidate in (node.failure_reason, node.final_output, node.check_result):
            text = str(candidate or '').strip()
            if text:
                return text
        return 'acceptance failed'

    def _sync_acceptance_terminal_status(self, *, task_id: str, acceptance_node: NodeRecord) -> list[str]:
        normalized_kind = str(getattr(acceptance_node, 'node_kind', '') or '').strip().lower()
        normalized_status = str(getattr(acceptance_node, 'status', '') or '').strip().lower()
        if normalized_kind != 'acceptance' or normalized_status not in {'success', 'failed'}:
            return []

        propagated_node_ids: list[str] = []
        accepted_node_id = str(
            ((acceptance_node.metadata or {}).get('accepted_node_id') if isinstance(acceptance_node.metadata, dict) else '')
            or acceptance_node.parent_node_id
            or ''
        ).strip()
        accepted_node = self._store.get_node(accepted_node_id) if accepted_node_id else None

        if accepted_node is not None:
            acceptance_text = self._acceptance_failure_text(acceptance_node)
            check_text, check_ref = self._summarize_content(
                acceptance_text,
                task_id=task_id,
                node_id=accepted_node.node_id,
                display_name=f'check-result:{accepted_node.node_id}',
                source_kind='node_check_result',
            )

            def _mutate(record: NodeRecord) -> NodeRecord:
                update: dict[str, Any] = {
                    'updated_at': now_iso(),
                }
                if check_text:
                    update['check_result'] = check_text
                    update['check_result_ref'] = check_ref or record.check_result_ref
                return record.model_copy(update=update)

            normalized_parent_kind = str(getattr(accepted_node, 'node_kind', '') or '').strip().lower()
            if normalized_parent_kind == 'execution':
                updated_parent = self._store.update_node(accepted_node.node_id, _mutate)
                if updated_parent is not None:
                    accepted_node = updated_parent
                    propagated_node_ids.append(updated_parent.node_id)

        self._sync_final_acceptance_state(
            task_id=task_id,
            acceptance_node=acceptance_node,
            accepted_node=accepted_node,
            status='passed' if normalized_status == 'success' else 'failed',
        )
        return propagated_node_ids

    def _sync_final_acceptance_state(
        self,
        *,
        task_id: str,
        acceptance_node: NodeRecord,
        accepted_node: NodeRecord | None,
        status: str,
    ) -> None:
        normalized_status = str(status or '').strip().lower()
        if normalized_status == 'failed':
            # 任务级「验收失败」只由阻塞核验放行路径写入（_allow_blocked_failure
            # → _set_task_final_acceptance_state）。普通验收拒绝没有次数上限、
            # 一律打回执行节点重跑，故节点级 failed 在此只同步展示层
            # （check_result）；否则抢跑/未经打回循环路由的验收失败会借
            # _terminal_result_after_notice_resume 把任务捷径终态，跳过打回
            # （事故复盘：task:eb6dda95055b）。
            return
        task = self._store.get_task(task_id)
        if task is None:
            return

        metadata = dict(task.metadata or {})
        acceptance_metadata = dict(acceptance_node.metadata or {}) if isinstance(acceptance_node.metadata, dict) else {}
        current = normalize_final_acceptance_metadata(metadata.get('final_acceptance'))
        is_final_acceptance = bool(acceptance_metadata.get('final_acceptance')) or (
            str(current.node_id or '').strip() == str(acceptance_node.node_id or '').strip()
        )
        if not is_final_acceptance:
            return

        next_final_acceptance = current.model_dump(mode='json')
        next_final_acceptance['required'] = bool(current.required or acceptance_metadata.get('final_acceptance'))
        next_final_acceptance['node_id'] = str(acceptance_node.node_id or '').strip()
        handshake = normalize_acceptance_handshake(
            (getattr(accepted_node, 'metadata', None) or {}).get(ACCEPTANCE_HANDSHAKE_KEY)
            if accepted_node is not None
            else {}
        )
        next_final_acceptance['status'] = derive_final_acceptance_status(str(handshake.get('state') or ''))
        metadata['final_acceptance'] = next_final_acceptance

        execution_output = str(getattr(accepted_node, 'final_output', '') or '').strip() if accepted_node is not None else ''
        if next_final_acceptance['status'] == 'failed' and execution_output:
            metadata['final_execution_output'] = execution_output
        else:
            metadata.pop('final_execution_output', None)

        self._store.update_task(
            task_id,
            lambda record: record.model_copy(
                update={
                    'metadata': metadata,
                    'updated_at': now_iso(),
                }
            ),
        )

    @staticmethod
    def _merge_tool_file_changes(
        current_changes: list[NodeToolFileChange],
        *,
        path: str,
        change_type: str,
    ) -> list[NodeToolFileChange]:
        normalized_path = str(path or '').strip()
        raw_change_type = str(change_type or '').strip().lower()
        if raw_change_type == 'created':
            normalized_change_type = 'created'
        elif raw_change_type == 'deleted':
            normalized_change_type = 'deleted'
        else:
            normalized_change_type = 'modified'
        merged: list[NodeToolFileChange] = []
        found = False
        for item in list(current_changes or []):
            if str(item.path or '').strip() != normalized_path:
                merged.append(item)
                continue
            found = True
            current_type = str(item.change_type or '').strip().lower()
            if normalized_change_type == 'deleted' or current_type == 'deleted':
                next_type = 'deleted'
            elif current_type == 'created' or normalized_change_type == 'created':
                next_type = 'created'
            else:
                next_type = 'modified'
            merged.append(
                item.model_copy(
                    update={
                        'path': normalized_path,
                        'change_type': next_type,
                    }
                )
            )
        if not found:
            merged.append(NodeToolFileChange(path=normalized_path, change_type=normalized_change_type))
        return merged

    def mark_task_read(self, task_id: str) -> TaskRecord | None:
        with self._task_lock(task_id):
            previous = self._store.get_task(task_id)
            if previous is not None and not bool(previous.is_unread):
                # 已读任务再点开不写行、不重算待命发补丁：摘要指纹不含 updated_at，
                # 这次写只会白付一遍待命判定（整任务节点读 + 摘要构建）与一次行写。
                return previous
            updated = self._store.update_task(
                task_id,
                lambda task: task.model_copy(update={'is_unread': False, 'updated_at': now_iso()}),
            )
            if updated is not None:
                self._publish_task_summary_patch_locked(task=updated, previous_task=previous)
            return updated

    def request_cancel(self, task_id: str) -> TaskRecord | None:
        return self.update_task_control(task_id, cancel_requested=True)

    def update_task_control(
        self,
        task_id: str,
        *,
        cancel_requested: bool | None = None,
        pause_requested: bool | None = None,
        is_paused: bool | None = None,
    ) -> TaskRecord | None:
        with self._task_lock(task_id):
            previous = self._store.get_task(task_id)

            def _mutate(task: TaskRecord) -> TaskRecord:
                update: dict[str, Any] = {'updated_at': now_iso()}
                if cancel_requested is not None:
                    update['cancel_requested'] = bool(cancel_requested)
                if pause_requested is not None:
                    update['pause_requested'] = bool(pause_requested)
                if is_paused is not None:
                    update['is_paused'] = bool(is_paused)
                return task.model_copy(update=update)

            updated = self._store.update_task(task_id, _mutate)
            if updated is None:
                return None
            control_flags_changed = previous is not None and (
                bool(previous.is_paused) != bool(updated.is_paused)
                or bool(previous.pause_requested) != bool(updated.pause_requested)
                or bool(previous.cancel_requested) != bool(updated.cancel_requested)
            )
            if bool(updated.is_paused) or bool(updated.pause_requested) or bool(updated.cancel_requested):
                self.flush_live_patch_history(task_id)
            refreshed = self.refresh_task_view(task_id, mark_unread=False) or updated
            if control_flags_changed:
                # 暂停旗标翻面必须发布一次任务摘要：refresh_task_view 的无变化早退
                # 会在"只有旗标变了"的恢复/暂停瞬间跳过发布，而连续（待命）任务
                # 恢复后没有任何后续活动，卡片会一直停在旧状态直到下一次 touch。
                # 指纹去重保证与 refresh_task_view 自身的发布重复时无害。
                self._publish_task_summary_patch_locked(task=refreshed, previous_task=previous)
                self._notify_task_control_lifecycle_locked(task_id, previous, refreshed)
            return refreshed

    def update_task_model_config(
        self,
        task_id: str,
        *,
        execution_route_entries: list[dict[str, str]] | None = None,
        inspection_route_entries: list[dict[str, str]] | None = None,
    ) -> TaskRecord | None:
        """任务级模型链覆盖：只写 task.metadata 的 model_config 键，绝不触碰全局配置。

        None＝该车道不动；空列表＝恢复跟随全局（摘键）。与暂停旗标同一写车道
        （_task_lock + store mutator + 摘要 patch），worker 在下一个链轮边界活读生效。
        """
        with self._task_lock(task_id):
            previous = self._store.get_task(task_id)
            if previous is None:
                return None

            def _mutate(task: TaskRecord) -> TaskRecord:
                metadata = dict(task.metadata or {})
                config = normalize_task_model_config(metadata.get(TASK_MODEL_CONFIG_KEY))
                if execution_route_entries is not None:
                    config[TASK_MODEL_CONFIG_EXECUTION_ENTRIES_KEY] = normalize_task_model_route_entries(execution_route_entries)
                if inspection_route_entries is not None:
                    config[TASK_MODEL_CONFIG_INSPECTION_ENTRIES_KEY] = normalize_task_model_route_entries(inspection_route_entries)
                next_config = {key: entries for key, entries in config.items() if entries}
                if next_config:
                    metadata[TASK_MODEL_CONFIG_KEY] = next_config
                else:
                    metadata.pop(TASK_MODEL_CONFIG_KEY, None)
                return task.model_copy(update={'metadata': metadata, 'updated_at': now_iso()})

            updated = self._store.update_task(task_id, _mutate)
            if updated is None:
                return None
            refreshed = self.refresh_task_view(task_id, mark_unread=False) or updated
            # metadata-only 改动不动摘要指纹，refresh_task_view 的无变化早退会跳过发布，
            # 这里显式发布一次（指纹去重保证与 refresh 自身发布重复时无害）。
            self._publish_task_summary_patch_locked(task=refreshed, previous_task=previous)
            return refreshed

    def _notify_task_control_lifecycle_locked(
        self,
        task_id: str,
        previous: TaskRecord | None,
        updated: TaskRecord,
    ) -> None:
        """任务控制旗标翻面：任务暂停/取消请求立即通知后台收尾；恢复重开准入。

        任务暂停/取消不等最后转终态才开始停止后台；恢复只开新准入，不重跑旧后台。
        """
        if previous is None:
            return
        now_cancel = bool(updated.cancel_requested)
        now_pause = bool(updated.pause_requested) or bool(updated.is_paused)
        was_pause = bool(previous.pause_requested) or bool(previous.is_paused)
        if now_cancel and not bool(previous.cancel_requested):
            self._notify_node_lifecycle(
                action='task_cancel',
                task_id=task_id,
                reason='task cancel requested',
            )
            return
        if now_pause and not was_pause:
            self._notify_node_lifecycle(
                action='task_pause',
                task_id=task_id,
                reason='task pause requested',
            )
            return
        if not now_pause and not now_cancel and was_pause:
            self._notify_node_lifecycle(
                action='task_resume',
                task_id=task_id,
                reason='task resumed',
            )

    def update_task_metadata(self, task_id: str, metadata_mutator: Callable[[dict[str, Any]], dict[str, Any]], *, mark_unread: bool = True) -> TaskRecord | None:
        with self._task_lock(task_id):
            def _mutate(task: TaskRecord) -> TaskRecord:
                metadata = metadata_mutator(dict(task.metadata or {}))
                if not isinstance(metadata, dict):
                    raise TypeError('task metadata mutator must return a dict')
                return task.model_copy(update={'metadata': metadata, 'updated_at': now_iso()})

            updated = self._store.update_task(task_id, _mutate)
            if updated is None:
                return None
            return self.refresh_task_view(task_id, mark_unread=mark_unread) or updated

    def _summarize_content(
        self,
        value: Any,
        *,
        task_id: str,
        node_id: str | None,
        display_name: str,
        source_kind: str,
        force: bool = False,
    ) -> tuple[str, str]:
        store = self._content_store
        if store is None:
            return str(value or ''), ''
        return store.summarize_for_storage(
            value,
            runtime={'task_id': task_id, 'node_id': node_id},
            display_name=display_name,
            source_kind=source_kind,
            force=force,
        )

    def _guard_bookkeeping_write(
        self,
        summarize: Callable[[], tuple[str, str]],
        *,
        task_id: str,
        node_id: str | None,
        source_kind: str,
    ) -> tuple[str, str] | None:
        """记账用正文外置（node_input / 帧正文）：写失败返回 None，不把整回合作废。

        这两份正文只给界面与取证读，模型面另有原件；2026-12-07 实盘里一次改名撞读端
        就把已成功返回的回合废成 error-pause。失败时调用方保留旧指针，下一跳会重写。
        """
        try:
            return summarize()
        except OSError as exc:
            logger.warning(
                'bookkeeping content externalization failed; keeping previous pointer: '
                'task={} node={} kind={} error={}',
                task_id,
                node_id,
                source_kind,
                f'{type(exc).__name__}: {exc}',
            )
            return None

    def externalize_node_artifact(
        self,
        *,
        task_id: str,
        node_id: str,
        content: str,
        display_name: str,
        source_kind: str,
    ) -> tuple[str, str]:
        """Write a node-readable artifact and return `(summary, artifact_ref)`.

        The ref is empty when the content store is unavailable; callers must
        report that honestly rather than pretending the artifact exists.
        """
        return self._summarize_content(
            str(content or ''),
            task_id=str(task_id or '').strip(),
            node_id=str(node_id or '').strip(),
            display_name=str(display_name or 'node-artifact').strip(),
            source_kind=str(source_kind or 'node_artifact').strip(),
            force=True,
        )

    def _summarize_node_input(self, *, task_id: str, node_id: str, content: str) -> tuple[str, str]:
        """节点 input 的存储形态：超过内联阈值就外置成 `input_ref`，消息列表也不例外。

        这里曾是 `nodes` 表体积的唯一来源：六个写入点送进来的全是
        `json.dumps(prepared_messages)`，而旧写法见到"能解析成 list"就原样内联并把
        ref 留空，实盘 input>2 KB 的 1750 行合计 262.9 MB。要正文的读点走
        `resolve_node_input_text`（行内只剩 envelope 摘要）。
        """
        return self._summarize_content(
            str(content or ''),
            task_id=task_id,
            node_id=node_id,
            display_name=f'node-input:{node_id}',
            source_kind='node_input',
        )

    @staticmethod
    def _parse_tool_result_payload(content: Any) -> dict[str, Any]:
        if not isinstance(content, str):
            return {}
        text = content.strip()
        if not text or text[:1] not in {'{', '['}:
            return {}
        try:
            parsed = json.loads(text)
        except Exception:
            return {}
        if not isinstance(parsed, dict):
            return {}
        payload = dict(parsed)
        wrapper_ref = str(payload.get('wrapper_ref') or payload.get('ref') or '').strip()
        if wrapper_ref and not str(payload.get('wrapper_ref') or '').strip():
            payload['wrapper_ref'] = wrapper_ref
        return payload

    @staticmethod
    def _coerce_elapsed_seconds(value: Any) -> float | None:
        try:
            if value is None or value == '':
                return None
            return round(max(0.0, float(value)), 1)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _json_safe_value(value: Any) -> Any:
        try:
            return json.loads(json.dumps(value, ensure_ascii=False, default=str))
        except Exception:
            return str(value)

    @staticmethod
    def _artifact_safe_text(value: Any, *, max_chars: int = 512) -> str:
        text = str(value or '')
        if text.strip().lower().startswith('data:image/'):
            return '[inline image omitted]'
        if len(text) <= max_chars:
            return text
        return text[: max_chars - 3].rstrip() + '...'

    @classmethod
    def _artifact_safe_value(cls, value: Any, *, max_chars: int = 512) -> Any:
        if isinstance(value, str):
            return cls._artifact_safe_text(value, max_chars=max_chars)
        if isinstance(value, dict):
            return {
                str(key): cls._artifact_safe_value(item, max_chars=max_chars)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [cls._artifact_safe_value(item, max_chars=max_chars) for item in value]
        return value

    @classmethod
    def _contains_inline_multimodal_payload(cls, value: Any) -> bool:
        if isinstance(value, str):
            return value.strip().lower().startswith('data:image/')
        if isinstance(value, list):
            return any(cls._contains_inline_multimodal_payload(item) for item in value)
        if not isinstance(value, dict):
            return False
        block_type = str(value.get('type') or '').strip().lower()
        if block_type in {'image_url', 'input_image', 'file', 'input_file'}:
            return True
        return any(cls._contains_inline_multimodal_payload(item) for item in value.values())

    @staticmethod
    def _payload_item_count(value: Any) -> int:
        if isinstance(value, list):
            return len(value)
        if value in (None, '', [], {}):
            return 0
        return 1

    @classmethod
    def _summarize_actual_request_message_records(cls, values: Any) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for raw in list(values or []):
            if not isinstance(raw, dict):
                continue
            item: dict[str, Any] = {}
            for key in ('role', 'name', 'tool_call_id'):
                text = str(raw.get(key) or '').strip()
                if text:
                    item[key] = text
            content = raw.get('content')
            if content not in (None, '', [], {}):
                item['content'] = cls._artifact_safe_value(content)
            tool_calls = raw.get('tool_calls')
            if tool_calls not in (None, '', [], {}):
                item['tool_calls'] = cls._artifact_safe_value(tool_calls)
            summaries.append(item)
        return summaries

    @classmethod
    def _summarize_provider_request_body_for_actual_request_artifact(
        cls,
        value: Any,
    ) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}
        payload = dict(value or {})
        summary: dict[str, Any] = {
            'input_count': cls._payload_item_count(payload.get('input')),
            'tools_count': cls._payload_item_count(payload.get('tools')),
            'contains_multimodal': cls._contains_inline_multimodal_payload(payload),
        }
        for key in ('model', 'prompt_cache_key', 'tool_choice', 'parallel_tool_calls', 'store'):
            raw = payload.get(key)
            if raw in (None, '', [], {}):
                continue
            summary[str(key)] = cls._artifact_safe_value(raw, max_chars=160)
        return summary

    @classmethod
    def _degraded_actual_request_artifact_payload(
        cls,
        payload: dict[str, Any],
        *,
        reason: str,
    ) -> dict[str, Any]:
        degraded = dict(payload or {})
        degraded['artifact_persistence_mode'] = 'memory_guard_degraded'
        degraded['artifact_persistence_reason'] = str(reason or 'memory_error').strip() or 'memory_error'
        degraded['model_messages_summary'] = cls._summarize_actual_request_message_records(
            degraded.get('model_messages')
        )
        degraded['request_messages_summary'] = cls._summarize_actual_request_message_records(
            degraded.get('request_messages')
        )
        degraded['provider_request_body_summary'] = cls._summarize_provider_request_body_for_actual_request_artifact(
            degraded.get('provider_request_body')
        )
        degraded['model_messages'] = []
        degraded['request_messages'] = []
        degraded['provider_request_body'] = {}
        return degraded

    @classmethod
    def _minimal_actual_request_artifact_payload(
        cls,
        payload: dict[str, Any],
        *,
        reason: str,
    ) -> dict[str, Any]:
        return {
            'task_id': str(payload.get('task_id') or '').strip(),
            'node_id': str(payload.get('node_id') or '').strip(),
            'call_index': int(payload.get('call_index') or 0),
            'created_at': str(payload.get('created_at') or '').strip(),
            'prompt_cache_key_hash': str(payload.get('prompt_cache_key_hash') or '').strip(),
            'actual_request_hash': str(payload.get('actual_request_hash') or '').strip(),
            'actual_request_message_count': int(payload.get('actual_request_message_count') or 0),
            'actual_tool_schema_hash': str(payload.get('actual_tool_schema_hash') or '').strip(),
            'tool_signature_hash': str(payload.get('tool_signature_hash') or '').strip(),
            'callable_tool_names': cls._artifact_safe_value(payload.get('callable_tool_names') or []),
            'provider_tool_names': cls._artifact_safe_value(payload.get('provider_tool_names') or []),
            'request_seed_source': str(payload.get('request_seed_source') or '').strip(),
            'request_seed_message_count': int(payload.get('request_seed_message_count') or 0),
            'provider_request_meta': cls._artifact_safe_value(payload.get('provider_request_meta') or {}),
            'provider_request_body_summary': cls._summarize_provider_request_body_for_actual_request_artifact(
                payload.get('provider_request_body')
            ),
            'request_messages_summary': cls._summarize_actual_request_message_records(
                payload.get('request_messages')
            ),
            'artifact_persistence_mode': 'memory_guard_minimal',
            'artifact_persistence_reason': str(reason or 'memory_error_minimal').strip()
            or 'memory_error_minimal',
        }

    @classmethod
    def _build_observed_input_truth_from_attempts(
        cls,
        *,
        usage_attempts: list[Any] | None,
        actual_request_hash: str,
        fallback_estimated_input_tokens: int = 0,
        fallback_provider_model: str = '',
    ) -> dict[str, Any]:
        attempts = list(usage_attempts or [])
        selected_attempt = None
        for attempt in reversed(attempts):
            usage = getattr(attempt, 'usage', None)
            if dict(usage or {}):
                selected_attempt = attempt
                break
        truth = None
        if selected_attempt is not None:
            candidate_truth = build_runtime_observed_input_truth(
                usage=getattr(selected_attempt, 'usage', None),
                provider_model=str(getattr(selected_attempt, 'provider_model', '') or '').strip(),
                actual_request_hash=str(actual_request_hash or '').strip(),
                source='provider_usage',
            )
            if int(candidate_truth.input_tokens or 0) > 0 or int(candidate_truth.cache_hit_tokens or 0) > 0:
                truth = candidate_truth
        if truth is None and int(fallback_estimated_input_tokens or 0) > 0:
            truth = build_runtime_estimated_input_truth(
                estimated_input_tokens=int(fallback_estimated_input_tokens or 0),
                provider_model=str(fallback_provider_model or '').strip(),
                actual_request_hash=str(actual_request_hash or '').strip(),
                source='preflight_estimate',
            )
        if truth is None:
            return {}
        return {
            'effective_input_tokens': int(truth.effective_input_tokens or 0),
            'input_tokens': int(truth.input_tokens or 0),
            'cache_hit_tokens': int(truth.cache_hit_tokens or 0),
            'provider_model': str(truth.provider_model or '').strip(),
            'actual_request_hash': str(truth.actual_request_hash or '').strip(),
            'source': str(truth.source or '').strip(),
        }

    @staticmethod
    def _send_diagnostics_fields(send_diagnostics: dict[str, Any] | None) -> dict[str, Any]:
        """节点发送面诊断的固定白名单：压缩跳是否被重写、投影形态、摘要 helper 用量。

        这些值原本只存在于 `token_preflight_diagnostics`（写进帧，且下一跳被覆盖），
        逐跳明细行里没有任何压缩标记 ⇒ "这一跳压没压"只能靠 prepared 条数反推。
        """
        payload = dict(send_diagnostics or {})
        helper_usage = payload.get('helper_usage')
        notice_preservation = payload.get('notice_preservation')
        return {
            'compaction_applied': bool(payload.get('compaction_applied')),
            'compaction_mode': str(payload.get('compaction_mode') or '').strip(),
            'compression_mode': str(payload.get('compression_mode') or '').strip(),
            'chunk_count': int(payload.get('chunk_count') or 0),
            'merge_pass_applied': bool(payload.get('merge_pass_applied')),
            'chunk_failed_count': int(payload.get('chunk_failed_count') or 0),
            'chunk_failed_indexes': [
                int(item or 0) for item in list(payload.get('chunk_failed_indexes') or [])
            ],
            'projection_kind': str(payload.get('projection_kind') or '').strip(),
            'helper_usage': dict(helper_usage) if isinstance(helper_usage, dict) else {},
            'estimate_source': str(payload.get('estimate_source') or '').strip(),
            # 尺子来源（预测到的组 / 链级回落）：帧里的值下一跳就被覆盖，逐跳明细才是
            # "这一跳按哪把尺子压缩"的取证面。
            'ruler_source': str(payload.get('ruler_source') or '').strip(),
            'comparable_to_previous_request': bool(payload.get('comparable_to_previous_request')),
            # 发送前自算体积 + 尺子刻度：白名单是串联的第二道，这里漏了上面就只剩空值。
            'final_request_tokens': int(payload.get('final_request_tokens') or 0),
            'effective_trigger_tokens': int(payload.get('effective_trigger_tokens') or 0),
            'context_window_tokens': int(payload.get('context_window_tokens') or 0),
            'would_trigger_token_compression': bool(payload.get('would_trigger_token_compression')),
            'notice_preservation': dict(notice_preservation) if isinstance(notice_preservation, dict) else {},
            # 预检之后的链尾补压：单独一格，不和 `compaction_applied` 混成一次压缩。
            'window_shortfall_compaction': (
                dict(payload.get('window_shortfall_compaction') or {})
                if isinstance(payload.get('window_shortfall_compaction'), dict)
                else {}
            ),
        }

    @classmethod
    def _actual_request_artifact_payload(
        cls,
        *,
        task_id: str,
        node_id: str,
        call_index: int,
        created_at: str,
        model_messages: list[dict[str, Any]] | None,
        request_messages: list[dict[str, Any]] | None,
        prompt_cache_key: str | None,
        request_message_count: int | None,
        request_message_chars: int | None,
        actual_tool_schemas: list[dict[str, Any]] | None = None,
        callable_tool_names: list[str] | None = None,
        provider_tool_names: list[str] | None = None,
        provider_tool_bundle_seeded: bool = False,
        provider_tool_bundle_mode: str = '',
        provider_tool_exposure_revision: str = '',
        provider_tool_exposure_commit_reason: str = '',
        route_admission_group: str = '',
        route_admission_index: int = -1,
        route_served_group: str = '',
        route_served_index: int = -1,
        route_escalation_count: int = 0,
        route_escalation_reason: str = '',
        route_throttle_dimensions: str = '',
        request_seed_source: str = '',
        request_seed_source_before_compaction: str = '',
        request_seed_message_count: int = 0,
        provider_request_meta: dict[str, Any] | None = None,
        provider_request_body: dict[str, Any] | None = None,
        send_diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not any(
            (
                model_messages is not None,
                request_messages is not None,
                actual_tool_schemas is not None,
                bool(str(prompt_cache_key or '').strip()),
                bool(provider_request_meta),
                bool(provider_request_body),
            )
        ):
            return None
        message_list = list(model_messages or [])
        request_list = list(request_messages or message_list)
        tool_schemas = list(actual_tool_schemas or [])
        try:
            prepared_payload = json.dumps(request_list, ensure_ascii=False, default=str)
        except Exception:
            prepared_payload = str(request_list)
        if request_message_count is None or request_message_chars is None:
            prepared_message_count = len(request_list)
            prepared_message_chars = len(prepared_payload)
        else:
            prepared_message_count = max(0, int(request_message_count or 0))
            prepared_message_chars = max(0, int(request_message_chars or 0))
        try:
            model_payload = json.dumps(message_list, ensure_ascii=False, default=str)
        except Exception:
            model_payload = str(message_list)
        actual_request_diagnostics = build_actual_request_diagnostics(
            request_messages=request_list,
            tool_schemas=tool_schemas,
        )
        normalized_provider_request_meta = cls._json_safe_value(dict(provider_request_meta or {}))
        if not isinstance(normalized_provider_request_meta, dict):
            normalized_provider_request_meta = {'value': normalized_provider_request_meta}
        normalized_provider_request_body = cls._json_safe_value(dict(provider_request_body or {}))
        if not isinstance(normalized_provider_request_body, dict):
            normalized_provider_request_body = {'value': normalized_provider_request_body}
        normalized_model_messages = cls._json_safe_value(message_list)
        if not isinstance(normalized_model_messages, list):
            normalized_model_messages = []
        normalized_request_messages = cls._json_safe_value(request_list)
        if not isinstance(normalized_request_messages, list):
            normalized_request_messages = []
        normalized_tool_schemas = cls._json_safe_value(tool_schemas)
        if not isinstance(normalized_tool_schemas, list):
            normalized_tool_schemas = []
        normalized_callable_tool_names = cls._normalized_name_list(callable_tool_names or [])
        normalized_provider_tool_names = cls._normalized_name_list(
            provider_tool_names or normalized_callable_tool_names
        )
        return {
            'task_id': task_id,
            'node_id': node_id,
            'call_index': int(call_index or 0),
            'created_at': str(created_at or ''),
            'model_messages': normalized_model_messages,
            'request_messages': normalized_request_messages,
            'prompt_cache_key': str(prompt_cache_key or ''),
            'prompt_cache_key_hash': cls._short_hash(prompt_cache_key),
            'request_overlay_applied': request_list != message_list,
            'model_message_count': len(message_list),
            'model_message_chars': len(model_payload),
            'prepared_message_count': prepared_message_count,
            'prepared_message_chars': prepared_message_chars,
            'model_message_hash': cls._short_hash(model_payload),
            'prepared_message_hash': cls._short_hash(prepared_payload),
            'model_prefix_hash': cls._message_prefix_hash(message_list),
            'prepared_prefix_hash': cls._message_prefix_hash(request_list),
            'tool_signature_hash': str(actual_request_diagnostics.get('actual_tool_schema_hash') or ''),
            'actual_request_hash': str(actual_request_diagnostics.get('actual_request_hash') or ''),
            'actual_request_message_count': int(actual_request_diagnostics.get('actual_request_message_count') or 0),
            'actual_tool_schema_hash': str(actual_request_diagnostics.get('actual_tool_schema_hash') or ''),
            'actual_tool_schemas': normalized_tool_schemas,
            'callable_tool_names': normalized_callable_tool_names,
            'provider_tool_names': normalized_provider_tool_names,
            'provider_tool_bundle_seeded': bool(provider_tool_bundle_seeded),
            'provider_tool_bundle_mode': str(provider_tool_bundle_mode or '').strip(),
            'provider_tool_exposure_revision': str(provider_tool_exposure_revision or '').strip(),
            'provider_tool_exposure_commit_reason': str(provider_tool_exposure_commit_reason or '').strip(),
            # 逐跳路由归属（哨兵：'' / -1 = 这一跳没有租约，前门与辅助车道结构上恒为哨兵）。
            # 档位归因从"翻日志考古"变成台账可读，靠的就是这几格。
            'route_admission_group': str(route_admission_group or '').strip(),
            'route_admission_index': int(route_admission_index),
            'route_served_group': str(route_served_group or '').strip(),
            'route_served_index': int(route_served_index),
            'route_escalation_count': int(route_escalation_count),
            'route_escalation_reason': str(route_escalation_reason or '').strip(),
            'route_throttle_dimensions': str(route_throttle_dimensions or '').strip(),
            'request_seed_source': str(request_seed_source or '').strip(),
            'request_seed_source_before_compaction': str(
                request_seed_source_before_compaction or ''
            ).strip(),
            'request_seed_message_count': int(request_seed_message_count or 0),
            'provider_request_meta': normalized_provider_request_meta,
            'provider_request_body': normalized_provider_request_body,
            **cls._send_diagnostics_fields(send_diagnostics),
        }

    def _persist_actual_request_artifact(
        self,
        *,
        task_id: str,
        node_id: str,
        call_index: int,
        payload: dict[str, Any] | None,
    ) -> str:
        if not isinstance(payload, dict) or not payload:
            return ''
        payload_with_mode = {
            **dict(payload or {}),
            'artifact_persistence_mode': 'full',
        }
        content_store = self._content_store
        artifact_store = getattr(content_store, '_artifact_store', None) if content_store is not None else None
        create_json_artifact = getattr(artifact_store, 'create_json_artifact', None) if artifact_store is not None else None
        display_name = f'node-actual-request:{node_id}:{call_index}'
        # 磁盘治理（P0）应急写预算：剩余空间低于紧急线时跳过 full/degraded 大 payload，
        # 只尝试 minimal（数百字节）；minimal 也失败则返回 ''。
        has_budget = has_emergency_disk_budget(
            (getattr(artifact_store, '_artifact_dir', None) or Path('.'),),
        )
        if callable(create_json_artifact) and has_budget:
            try:
                artifact = create_json_artifact(
                    task_id=task_id,
                    node_id=node_id,
                    kind='task_actual_request',
                    title=display_name,
                    payload=payload_with_mode,
                    extension='.json',
                    mime_type='application/json',
                    preview_text=display_name,
                )
                return self._actual_request_artifact_ref(task_id=task_id, node_id=node_id, artifact=artifact)
            except (MemoryError, OSError):
                degraded_payload = self._degraded_actual_request_artifact_payload(
                    payload_with_mode,
                    reason='memory_error',
                )
                try:
                    artifact = create_json_artifact(
                        task_id=task_id,
                        node_id=node_id,
                        kind='task_actual_request',
                        title=display_name,
                        payload=degraded_payload,
                        extension='.json',
                        mime_type='application/json',
                        preview_text=f'{display_name} (degraded)',
                    )
                    return self._actual_request_artifact_ref(task_id=task_id, node_id=node_id, artifact=artifact)
                except (MemoryError, OSError):
                    minimal_payload = self._minimal_actual_request_artifact_payload(
                        payload_with_mode,
                        reason='memory_error_minimal',
                    )
                    try:
                        artifact = create_json_artifact(
                            task_id=task_id,
                            node_id=node_id,
                            kind='task_actual_request',
                            title=display_name,
                            payload=minimal_payload,
                            extension='.json',
                            mime_type='application/json',
                            preview_text=f'{display_name} (minimal)',
                        )
                        return self._actual_request_artifact_ref(task_id=task_id, node_id=node_id, artifact=artifact)
                    except (MemoryError, OSError):
                        return ''
        if callable(create_json_artifact) and not has_budget:
            minimal_payload = self._minimal_actual_request_artifact_payload(
                payload_with_mode,
                reason='disk_emergency_minimal',
            )
            try:
                artifact = create_json_artifact(
                    task_id=task_id,
                    node_id=node_id,
                    kind='task_actual_request',
                    title=display_name,
                    payload=minimal_payload,
                    extension='.json',
                    mime_type='application/json',
                    preview_text=f'{display_name} (disk-emergency minimal)',
                )
                return self._actual_request_artifact_ref(task_id=task_id, node_id=node_id, artifact=artifact)
            except (MemoryError, OSError):
                return ''
        try:
            serialized = json.dumps(payload_with_mode, ensure_ascii=False, indent=2, default=str)
            _summary, ref = self._summarize_content(
                serialized,
                task_id=task_id,
                node_id=node_id,
                display_name=display_name,
                source_kind='task_actual_request',
                force=True,
            )
            resolved_ref = str(ref or '').strip()
            keep_id = resolved_ref.split(':', 1)[1] if ':' in resolved_ref else resolved_ref
            self._prune_stale_actual_request_artifacts(task_id=task_id, node_id=node_id, keep_artifact_id=keep_id)
            return resolved_ref
        except (MemoryError, OSError):
            return ''

    def _actual_request_artifact_ref(self, *, task_id: str, node_id: str, artifact: Any) -> str:
        """创建成功后收敛引用：同 (task, node) 只保留最新一份 actual-request。"""
        if artifact is None:
            return ''
        artifact_id = str(getattr(artifact, 'artifact_id', '') or '').strip()
        if not artifact_id:
            return ''
        self._prune_stale_actual_request_artifacts(task_id=task_id, node_id=node_id, keep_artifact_id=artifact_id)
        return artifact_ref_from_id(artifact_id)

    def _prune_stale_actual_request_artifacts(self, *, task_id: str, node_id: str, keep_artifact_id: str) -> None:
        """actual-request 每节点只留最新一份：删除同 (task, node) 更旧的请求快照
        （文件 + DB 行 + artifact_store 内存索引，模式对齐 _run_terminal_intermediate_cleanup）。

        历史请求序列无回放价值（排障只看最新一轮）；逐调用累积会让大任务运行中
        膨胀到数千份。任何失败静默跳过，不阻断模型调用主链路。
        """
        content_store = self._content_store
        artifact_store = getattr(content_store, '_artifact_store', None) if content_store is not None else None
        if artifact_store is None:
            return
        keep_id = str(keep_artifact_id or '').strip()
        normalized_node_id = str(node_id or '').strip()
        try:
            # 按 (task, node) 取，别用整任务清单：这条剪枝每次模型调用都要走一遍，
            # `list_artifacts(task_id)` 会把任务几百行 artifact 逐行建模（负载窗口
            # py-spy 实测 5.4%），而判据只看这一节点的 kind 与 keep 指针。
            stale = [
                item for item in artifact_store.list_artifacts_for_node(task_id, normalized_node_id)
                if str(getattr(item, 'kind', '') or '').strip() == 'task_actual_request'
                and str(getattr(item, 'artifact_id', '') or '').strip() != keep_id
            ]
        except Exception:
            return
        if not stale:
            return
        delete_ids: list[str] = []
        for item in stale:
            artifact_id = str(getattr(item, 'artifact_id', '') or '').strip()
            if artifact_id:
                delete_ids.append(artifact_id)
            raw_path = str(getattr(item, 'path', '') or '').strip()
            if not raw_path:
                continue
            try:
                path = Path(raw_path)
                if path.is_file():
                    path.unlink()
            except OSError:
                pass
        if not delete_ids:
            return
        try:
            self._store.delete_artifacts_by_ids(delete_ids)
        except Exception:
            pass
        try:
            content_index = getattr(artifact_store, '_content_index', None)
            if isinstance(content_index, dict):
                deleted = set(delete_ids)
                for key in [
                    key for key, value in list(content_index.items())
                    if str(getattr(value, 'artifact_id', '') or '').strip() in deleted
                ]:
                    content_index.pop(key, None)
        except Exception:
            pass

    @staticmethod
    def _node_output_thinking_summary(
        *,
        reasoning_content: str,
        reasoning_seconds: float | None,
        usage_attempts: list[Any] | None,
    ) -> dict[str, Any]:
        '''节点这一轮的思考读数，形状与前门转录行的 `thinking` 相同（节点详情按轮显示它）。

        只留标量：思考全文本来就在 `reasoning_content` 上，读数不是它的副本。三口径各自
        缺了就缺，不伪造 —— `seconds` 只在秒表真走过该段时写（思维分片不吐的协议恒为 0），
        `tokens` 沿用明细表那一份聚合，provider 没上报就不建键（缺键与 0 在前端是两种显示）。
        '''
        summary: dict[str, Any] = {}
        text = str(reasoning_content or '')
        if text:
            summary['chars'] = len(text)
            summary['est_tokens'] = int(estimate_tokens(text) or 0)
        if (
            isinstance(reasoning_seconds, (int, float))
            and not isinstance(reasoning_seconds, bool)
            and float(reasoning_seconds) > 0.0
        ):
            summary['seconds'] = round(float(reasoning_seconds), 1)
        reported_tokens = TaskLogService._model_call_attempt_metrics(usage_attempts)['thinking_tokens']
        if reported_tokens is not None:
            summary['tokens'] = int(reported_tokens)
        return summary

    @staticmethod
    def _model_call_attempt_metrics(usage_attempts: list[Any] | None) -> dict[str, Any]:
        '''把本次调用（一个 turn 内可能含多次 provider 请求/重试）的 attempt 折算成
        明细表的三列口径。

        总耗时/思考 token 取各次求和；首 token 耗时取**最后一次**上报值而非最小值 ——
        重试链上先失败的请求可能瞬间返回，取最小会把失败尝试的首 token 耗时记成这一行
        的值。任一口径没有任何 provider 上报时返回 None，让前端显示 "--"，不伪造 0。
        '''
        attempts = list(usage_attempts or [])

        def _numeric(value: Any) -> float | None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            numeric = float(value)
            return numeric if numeric >= 0 else None

        durations = [value for value in (_numeric(getattr(item, 'duration_ms', None)) for item in attempts) if value is not None]
        first_token_values = [
            value for value in (_numeric(getattr(item, 'first_token_ms', None)) for item in attempts) if value is not None
        ]
        thinking_tokens = 0
        thinking_reported = False
        for attempt in attempts:
            usage = dict(getattr(attempt, 'usage', {}) or {})
            if 'thinking_tokens' not in usage:
                continue
            reported = _numeric(usage.get('thinking_tokens'))
            if reported is None:
                continue
            thinking_reported = True
            thinking_tokens += int(reported)
        return {
            'duration_ms': int(round(sum(durations))) if durations else None,
            'first_token_ms': int(round(first_token_values[-1])) if first_token_values else None,
            'thinking_tokens': thinking_tokens if thinking_reported else None,
        }

    @staticmethod
    def _sent_request_param_evidence(provider_request_body: dict[str, Any] | None) -> dict[str, Any]:
        """从回包带回来的发送参数里取出台账要留的两个标量（缺发送面时保持 None/空）。"""
        body = dict(provider_request_body or {})
        return {
            'sent_max_tokens': provider_body_output_cap(body),
            'sent_reasoning_effort': provider_body_reasoning_effort(body),
        }

    @staticmethod
    def _model_call_payload(
        *,
        task_id: str,
        node_id: str,
        call_index: int,
        call_kind: str = '',
        model_messages: list[dict[str, Any]] | None,
        request_messages: list[dict[str, Any]] | None,
        prompt_cache_key: str | None,
        tool_calls: list[dict[str, Any]] | None,
        delta_usage,
        delta_usage_by_model: list[Any],
        request_message_count: int | None,
        request_message_chars: int | None,
        actual_tool_schemas: list[dict[str, Any]] | None = None,
        callable_tool_names: list[str] | None = None,
        provider_tool_names: list[str] | None = None,
        provider_tool_bundle_seeded: bool = False,
        provider_tool_bundle_mode: str = '',
        provider_tool_exposure_revision: str = '',
        provider_tool_exposure_commit_reason: str = '',
        route_admission_group: str = '',
        route_admission_index: int = -1,
        route_served_group: str = '',
        route_served_index: int = -1,
        route_escalation_count: int = 0,
        route_escalation_reason: str = '',
        route_throttle_dimensions: str = '',
        request_seed_source: str = '',
        request_seed_source_before_compaction: str = '',
        request_seed_message_count: int = 0,
        actual_request_ref: str = '',
        observed_input_truth: dict[str, Any] | None = None,
        usage_attempts: list[Any] | None = None,
        stream_incomplete: bool = False,
        send_diagnostics: dict[str, Any] | None = None,
        sent_max_tokens: int | None = None,
        sent_reasoning_effort: str = '',
    ) -> dict[str, Any]:
        message_list = list(model_messages or [])
        request_list = list(request_messages or message_list)
        try:
            prepared_payload = json.dumps(request_list, ensure_ascii=False, default=str)
        except Exception:
            prepared_payload = str(request_list)
        if request_message_count is None or request_message_chars is None:
            prepared_message_count = len(request_list)
            prepared_message_chars = len(prepared_payload)
        else:
            prepared_message_count = max(0, int(request_message_count or 0))
            prepared_message_chars = max(0, int(request_message_chars or 0))
        try:
            model_payload = json.dumps(message_list, ensure_ascii=False, default=str)
        except Exception:
            model_payload = str(message_list)
        actual_request_diagnostics = build_actual_request_diagnostics(
            request_messages=request_list,
            tool_schemas=actual_tool_schemas,
        )
        return {
            'task_id': task_id,
            'node_id': node_id,
            'call_index': int(call_index or 0),
            'call_kind': str(call_kind or '').strip(),
            'model_message_count': len(message_list),
            'model_message_chars': len(model_payload),
            'prepared_message_count': prepared_message_count,
            'prepared_message_chars': prepared_message_chars,
            'response_tool_call_count': len(list(tool_calls or [])),
            'actual_request_ref': str(actual_request_ref or '').strip(),
            'prompt_cache_key_present': bool(str(prompt_cache_key or '').strip()),
            'prompt_cache_key_hash': TaskLogService._short_hash(prompt_cache_key),
            'request_overlay_applied': request_list != message_list,
            'model_message_hash': TaskLogService._short_hash(model_payload),
            'prepared_message_hash': TaskLogService._short_hash(prepared_payload),
            'model_prefix_hash': TaskLogService._message_prefix_hash(message_list),
            'prepared_prefix_hash': TaskLogService._message_prefix_hash(request_list),
            'callable_tool_names': TaskLogService._normalized_name_list(callable_tool_names or []),
            'provider_tool_names': TaskLogService._normalized_name_list(
                provider_tool_names or callable_tool_names or []
            ),
            'provider_tool_bundle_seeded': bool(provider_tool_bundle_seeded),
            'provider_tool_bundle_mode': str(provider_tool_bundle_mode or '').strip(),
            'provider_tool_exposure_revision': str(provider_tool_exposure_revision or '').strip(),
            'provider_tool_exposure_commit_reason': str(provider_tool_exposure_commit_reason or '').strip(),
            # 逐跳路由归属（哨兵：'' / -1 = 这一跳没有租约，前门与辅助车道结构上恒为哨兵）。
            # 档位归因从"翻日志考古"变成台账可读，靠的就是这几格。
            'route_admission_group': str(route_admission_group or '').strip(),
            'route_admission_index': int(route_admission_index),
            'route_served_group': str(route_served_group or '').strip(),
            'route_served_index': int(route_served_index),
            'route_escalation_count': int(route_escalation_count),
            'route_escalation_reason': str(route_escalation_reason or '').strip(),
            'route_throttle_dimensions': str(route_throttle_dimensions or '').strip(),
            'request_seed_source': str(request_seed_source or '').strip(),
            'request_seed_source_before_compaction': str(
                request_seed_source_before_compaction or ''
            ).strip(),
            'request_seed_message_count': int(request_seed_message_count or 0),
            'tool_signature_hash': str(actual_request_diagnostics.get('actual_tool_schema_hash') or ''),
            **actual_request_diagnostics,
            'observed_input_truth': (
                TaskLogService._json_safe_value(dict(observed_input_truth or {}))
                if dict(observed_input_truth or {})
                else {}
            ),
            'delta_usage': delta_usage.model_dump(mode='json'),
            'delta_usage_by_model': [item.model_dump(mode='json') for item in list(delta_usage_by_model or [])],
            'stream_incomplete': bool(stream_incomplete),
            # 发送面标量：None 是"这一跳没落到 max_tokens"（模型没配 / 走的是别的 provider），
            # 与 0 或空串分开，否则"不下发"和"下发 0"在读数上同形。
            'sent_max_tokens': (
                int(sent_max_tokens)
                if isinstance(sent_max_tokens, int) and not isinstance(sent_max_tokens, bool)
                else None
            ),
            'sent_reasoning_effort': str(sent_reasoning_effort or '').strip(),
            **TaskLogService._send_diagnostics_fields(send_diagnostics),
            **TaskLogService._model_call_attempt_metrics(usage_attempts),
        }

    @staticmethod
    def _short_hash(value: Any) -> str:
        text = str(value or '').strip()
        if not text:
            return ''
        return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]

    @classmethod
    def _message_prefix_hash(cls, messages: list[dict[str, Any]] | None, *, prefix_count: int = 2) -> str:
        prefix = list(messages or [])[: max(0, int(prefix_count or 0))]
        try:
            payload = json.dumps(prefix, ensure_ascii=False, default=str)
        except Exception:
            payload = str(prefix)
        return cls._short_hash(payload)

    def register_node_pause(
        self,
        task_id: str,
        node_id: str,
        *,
        pause_reason: str,
        remark: str = '',
        delivered: bool = False,
    ) -> TaskNodePauseRecord:
        timestamp = now_iso()
        existing = self._store.get_task_node_pause(node_id)
        if existing is not None and delivered is False and bool(existing.delivered) and str(existing.pause_reason or '').strip().lower() == str(pause_reason or '').strip().lower():
            delivered = True
        return self._store.upsert_task_node_pause(
            task_id=task_id,
            node_id=node_id,
            pause_reason=str(pause_reason or '').strip().lower(),
            remark=str(remark or ''),
            delivered=bool(delivered),
            created_at=str(existing.created_at or timestamp) if existing is not None else timestamp,
            updated_at=timestamp,
        )

    def clear_node_pause(self, task_id: str, node_id: str) -> None:
        _ = task_id
        self._store.delete_task_node_pause(node_id)

    def list_node_pauses(self, task_id: str) -> list[TaskNodePauseRecord]:
        return self._store.list_task_node_pauses(task_id)

    # 错误正文超过这个字节数才外置：普通 provider 400 远小于它，行内直接读原文最省事。
    _ERROR_LOG_INLINE_TEXT_LIMIT = 8192

    def append_task_error_log(
        self,
        task_id: str,
        node_id: str,
        *,
        error_text: str,
        node_title: str = '',
        kind: str = 'failure',
    ) -> TaskErrorLogRecord:
        node = self._store.get_node(node_id)
        title = str(node_title or (node.goal if node is not None else node_id) or node_id).strip()
        raw_text = str(error_text or '').strip()
        stored_text = raw_text
        text_ref = ''
        if len(raw_text) > self._ERROR_LOG_INLINE_TEXT_LIMIT:
            try:
                stored_text, text_ref = self._summarize_content(
                    raw_text,
                    task_id=task_id,
                    node_id=node_id,
                    display_name=f'task-error-log:{node_id}',
                    source_kind='task_error_log',
                    force=True,
                )
            except Exception:
                # 外置失败退回整段原文：错误记录本身不能被存储层抖动吃掉。
                stored_text = raw_text
                text_ref = ''
        record = self._store.append_task_error_log(
            task_id=task_id,
            node_id=node_id,
            node_title=title,
            error_text=stored_text,
            text_ref=text_ref,
            kind=kind,
            created_at=now_iso(),
        )
        _emit_audit_task_node_error(
            task_id=task_id,
            node_id=node_id,
            node_title=title,
            error_text=raw_text,
        )
        return record

    def list_task_error_logs(self, task_id: str) -> list[TaskErrorLogRecord]:
        return self._store.list_task_error_logs(task_id)

    def list_task_node_error_logs(self, task_id: str, node_id: str) -> list[TaskErrorLogRecord]:
        return self._store.list_task_node_error_logs(task_id, node_id)

    def count_task_error_logs_by_task(self, task_ids: list[str]) -> dict[str, dict[str, int]]:
        return self._store.count_task_error_logs_by_task(task_ids)

    def count_task_error_logs_by_node(self, task_id: str) -> dict[str, int]:
        return self._store.count_task_error_logs_by_node(task_id)

    def latest_task_error_log(self, task_id: str) -> TaskErrorLogRecord | None:
        return self._store.latest_task_error_log(task_id)

    _MAX_OBSERVED_SPAN_KEY = 'max_observed_request_span_tokens'

    @staticmethod
    def _observed_request_span_tokens(observed_input_truth: dict[str, Any] | None, delta_usage: Any) -> int | None:
        """这一跳的实测「有效输入 + 输出」和；缺任一格返回 None（与台账 SQL 的 NULL 语义一致）。"""
        truth = dict(observed_input_truth or {})
        if 'effective_input_tokens' not in truth:
            return None
        if delta_usage is None:
            return None
        output_tokens = getattr(delta_usage, 'output_tokens', None)
        if output_tokens is None and isinstance(delta_usage, dict):
            output_tokens = delta_usage.get('output_tokens')
        if output_tokens is None:
            return None
        try:
            return int(truth.get('effective_input_tokens') or 0) + int(output_tokens or 0)
        except (TypeError, ValueError):
            return None

    def max_observed_request_span_tokens(self, task_id: str, node_id: str) -> int:
        """窗口观测下界：provider 超窗不报错，只能从台账的实测和里取这个数。

        写侧每落一条模型调用就把这一跳的实测和并进节点 metadata 的最大值里，读侧因此不必
        再对该节点的 `task_model_calls` 行做 JSON 全扫（实盘单次 13.7 s）。没有这一格的节点
        （存量行，或还没被读过的行）由**读侧**播种一次：回落那条 SQL 并把结果回写，之后读写
        都走快路——写侧不替它扫台账，那会把全扫搬进每一条追加里。
        """
        node = self._store.get_node(node_id)
        if node is not None:
            recorded = dict(node.metadata or {}).get(self._MAX_OBSERVED_SPAN_KEY)
            if recorded is not None:
                try:
                    return max(0, int(recorded))
                except (TypeError, ValueError):
                    pass
        value = int(self._store.max_observed_request_span_tokens(task_id, node_id) or 0)
        if node is not None:
            key = self._MAX_OBSERVED_SPAN_KEY
            self._store.update_node(
                node_id,
                lambda record: record.model_copy(
                    update={'metadata': {**dict(record.metadata or {}), key: value}}
                ),
            )
        return value

    def set_node_pause_state(
        self,
        task_id: str,
        node_id: str,
        *,
        pause_requested: bool | None = None,
        is_paused: bool | None = None,
        pause_reason: str | None = None,
        remark: str = '',
        delivered: bool = False,
    ) -> NodeRecord | None:
        with self._task_lock(task_id):
            changed_at = now_iso()
            current = self._store.get_node(node_id)
            if current is None or str(current.task_id or '').strip() != str(task_id or '').strip():
                return None
            next_requested = bool(current.pause_requested) if pause_requested is None else bool(pause_requested)
            next_paused = bool(current.is_paused) if is_paused is None else bool(is_paused)
            next_reason = str(current.pause_reason or '').strip().lower() if pause_reason is None else str(pause_reason or '').strip().lower()
            if next_requested or next_paused:
                next_reason = next_reason or 'manual'
            else:
                next_reason = ''
            updated = self._store.update_node(
                node_id,
                lambda record: record.model_copy(update={
                    'pause_requested': next_requested,
                    'is_paused': next_paused,
                    'pause_reason': next_reason,
                    'updated_at': changed_at,
                }),
            )
            if updated is None:
                return None
            if next_requested or next_paused:
                self.register_node_pause(
                    task_id,
                    node_id,
                    pause_reason=next_reason,
                    remark=remark,
                    delivered=delivered,
                )
            else:
                self.clear_node_pause(task_id, node_id)
            self._sync_node_read_models_preserving_trace(updated)
            task = self._store.get_task(task_id)
            if task is not None:
                self._publish_task_node_patch_locked(task=task, node=updated)
            was_paused = bool(current.pause_requested) or bool(current.is_paused)
            now_paused = bool(next_requested) or bool(next_paused)
            if now_paused and not was_paused:
                # 节点暂停落地（人工/模型/错误/任务派生一致）：关该节点的后台域。
                self._notify_node_lifecycle(
                    action='node_pause',
                    task_id=task_id,
                    node_id=node_id,
                    reason=next_reason or remark or 'node paused',
                )
            elif not now_paused and was_paused:
                # 恢复清位：只开启新调用准入，旧后台不复活。
                self._notify_node_lifecycle(
                    action='node_resume',
                    task_id=task_id,
                    node_id=node_id,
                    reason='node resumed',
                )
            self.refresh_task_view(task_id, mark_unread=True)
            return updated

    def set_pause_state(self, task_id: str, *, pause_requested: bool | None = None, is_paused: bool | None = None) -> TaskRecord | None:
        return self.update_task_control(task_id, pause_requested=pause_requested, is_paused=is_paused)

    def update_node_metadata(self, node_id: str, metadata_mutator: Callable[[dict[str, Any]], dict[str, Any]]) -> NodeRecord | None:
        record = self._store.get_node(node_id)
        if record is None:
            return None
        with self._task_lock(record.task_id):
            previous_metadata = dict(record.metadata or {})

            def _mutate(current: NodeRecord) -> NodeRecord:
                metadata = metadata_mutator(dict(current.metadata or {}))
                if not isinstance(metadata, dict):
                    raise TypeError('node metadata mutator must return a dict')
                return current.model_copy(update={'metadata': metadata, 'updated_at': now_iso()})

            updated = self._store.update_node(node_id, _mutate)
            task = self._store.get_task(record.task_id)
            if updated is not None and task is not None:
                next_metadata = dict(updated.metadata or {})
                spawn_changed = previous_metadata.get('spawn_operations') != next_metadata.get('spawn_operations')
                result_payload_only_keys = {'result_schema_version', 'result_payload', 'result_payload_ref', 'result_payload_summary'}
                changed_keys = {
                    key
                    for key in set(previous_metadata) | set(next_metadata)
                    if previous_metadata.get(key) != next_metadata.get(key)
                }
                if spawn_changed or any(key not in result_payload_only_keys for key in changed_keys):
                    self._sync_node_read_models_locked(updated, invalidate_execution_trace_ref=True)
                if spawn_changed:
                    self._publish_task_node_patch_locked(task=task, node=updated)
            return updated

    def read_node_notice_context(self, node_id: str) -> dict[str, Any]:
        """节点通知台账（`notice_records` 全量存档 + 压缩代持段）。

        台账的家是 `node_notice_ledgers` 侧表，不在节点行里：实盘一个在跑任务的根节点
        行内这份台账 2.81 MB（1902 条），每次读/写该节点都要连它一起解析与序列化。
        侧表没有行时回落节点行（存量行还没迁走，下一次台账写入时顺手迁）。
        """
        normalized_node_id = str(node_id or '').strip()
        if not normalized_node_id:
            return normalize_append_notice_context(None)
        reader = getattr(self._store, 'get_node_notice_ledger', None)
        if callable(reader):
            payload = reader(normalized_node_id)
            if payload is not None:
                return normalize_append_notice_context(payload)
        node = self._store.get_node(normalized_node_id)
        metadata = dict(getattr(node, 'metadata', None) or {}) if node is not None else {}
        return normalize_append_notice_context(metadata.get(APPEND_NOTICE_CONTEXT_KEY))

    def update_node_notice_context(self, node_id: str, context_mutator: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        """改写节点通知台账：只写侧表，不动节点行，也就不触发读模型同步。

        台账不进任何读模型（树快照与详情只读 pending 计数），所以这条道不必像
        `update_node_metadata` 那样把整行重写并同步投影。
        """
        normalized_node_id = str(node_id or '').strip()
        current = self.read_node_notice_context(normalized_node_id)
        updated = context_mutator(current)
        if not isinstance(updated, dict):
            raise TypeError('node notice context mutator must return a dict')
        normalized = normalize_append_notice_context(updated)
        writer = getattr(self._store, 'upsert_node_notice_ledger', None)
        if callable(writer):
            writer(normalized_node_id, normalized, now_iso())
        self._drop_inline_notice_ledger(normalized_node_id)
        return normalized

    def _drop_inline_notice_ledger(self, node_id: str) -> None:
        """存量行迁走：节点行里那份台账删掉（不动 `updated_at`，不制造投影陈旧）。"""
        checker = getattr(self._store, 'node_has_inline_notice_ledger', None)
        if callable(checker) and not checker(node_id):
            return
        node = self._store.get_node(node_id)
        if node is None or APPEND_NOTICE_CONTEXT_KEY not in dict(node.metadata or {}):
            return

        def _mutate(record: NodeRecord) -> NodeRecord:
            metadata = dict(record.metadata or {})
            metadata.pop(APPEND_NOTICE_CONTEXT_KEY, None)
            return record.model_copy(update={'metadata': metadata})

        self._store.update_node(node_id, _mutate)

    def invalidate_acceptance_node(self, task_id: str, node_id: str, *, epoch_id: str, reason: str) -> NodeRecord | None:
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            acceptance = self._store.get_node(node_id)
            if task is None or acceptance is None or str(acceptance.task_id or '').strip() != str(task_id or '').strip():
                return None
            if str(acceptance.node_kind or '').strip().lower() != 'acceptance':
                return None

            invalidated_at = now_iso()

            def _mutate_acceptance(record: NodeRecord) -> NodeRecord:
                metadata = dict(record.metadata or {})
                metadata['invalidated'] = True
                metadata['invalidated_by_epoch_id'] = str(epoch_id or '').strip()
                metadata['invalidated_reason'] = str(reason or '').strip()
                metadata['invalidated_at'] = invalidated_at
                return record.model_copy(
                    update={
                        'status': 'in_progress',
                        'updated_at': invalidated_at,
                        'final_output': '',
                        'final_output_ref': '',
                        'failure_reason': '',
                        'check_result': '',
                        'check_result_ref': '',
                        'metadata': metadata,
                    }
                )

            updated_acceptance = self._store.update_node(node_id, _mutate_acceptance)
            if updated_acceptance is None:
                return None

            metadata = dict(updated_acceptance.metadata or {})
            owner_parent_node_id = str(metadata.get('spawn_owner_parent_node_id') or '').strip()
            owner_round_id = str(metadata.get('spawn_owner_round_id') or '').strip()
            owner_entry_index = int(metadata.get('spawn_owner_entry_index') or 0)
            if owner_parent_node_id and owner_round_id:
                parent = self._store.get_node(owner_parent_node_id)
                if parent is not None and str(parent.task_id or '').strip() == str(task_id or '').strip():
                    def _mutate_parent(parent_metadata: dict[str, Any]) -> dict[str, Any]:
                        operations = dict(parent_metadata.get('spawn_operations') or {})
                        payload = dict(operations.get(owner_round_id) or {})
                        entries = list(payload.get('entries') or [])
                        if 0 <= owner_entry_index < len(entries) and isinstance(entries[owner_entry_index], dict):
                            entry = dict(entries[owner_entry_index] or {})
                            if str(entry.get('acceptance_node_id') or '').strip() == str(node_id or '').strip():
                                entry['check_status'] = 'pending'
                                entries[owner_entry_index] = entry
                                payload['entries'] = entries
                                operations[owner_round_id] = payload
                                parent_metadata['spawn_operations'] = operations
                        return parent_metadata

                    self.update_node_metadata(owner_parent_node_id, _mutate_parent)

            accepted_node_id = str(metadata.get('accepted_node_id') or updated_acceptance.parent_node_id or '').strip()
            if accepted_node_id:
                cleared_child = self._store.update_node(
                    accepted_node_id,
                    lambda record: record.model_copy(
                        update={
                            'updated_at': invalidated_at,
                            'check_result': '',
                            'check_result_ref': '',
                        }
                    ),
                )
                if cleared_child is not None:
                    self._sync_node_read_models_locked(cleared_child)

            self._sync_node_read_models_locked(updated_acceptance)
            self._publish_task_node_patch_locked(task=task, node=updated_acceptance)
            self.refresh_task_view(task_id, mark_unread=True)
            return updated_acceptance

    def ensure_node_output_externalized(self, task_id: str, node_id: str) -> NodeRecord | None:
        with self._task_lock(task_id):
            record = self._store.get_node(node_id)
            if record is None:
                return None
            final_output = str(record.final_output or '')
            if not final_output or str(record.final_output_ref or '').strip():
                return record
            if len(final_output) <= INLINE_CHAR_LIMIT:
                return record
            text, ref = self._summarize_content(
                final_output,
                task_id=task_id,
                node_id=node_id,
                display_name=f'final-output:{node_id}',
                source_kind='node_final_output',
                force=True,
            )
            if not ref:
                return record
            updated = self._store.update_node(
                node_id,
                lambda current: current.model_copy(
                    update={
                        'final_output': text or current.final_output,
                        'final_output_ref': ref or current.final_output_ref,
                        'updated_at': now_iso(),
                    }
                ),
            )
            if updated is not None:
                task = self._store.get_task(task_id)
                self._sync_node_read_models_locked(updated)
                if task is not None:
                    self._publish_task_node_patch_locked(task=task, node=updated)
                self.refresh_task_view(task_id, mark_unread=True)
            return updated or record

    def ensure_node_result_payload_externalized(self, task_id: str, node_id: str) -> NodeRecord | None:
        with self._task_lock(task_id):
            record = self._store.get_node(node_id)
            if record is None:
                return None
            metadata = dict(record.metadata or {})
            payload = metadata.get('result_payload')
            if not isinstance(payload, dict):
                return record
            if str(metadata.get('result_payload_ref') or '').strip():
                return record
            text, ref = self._summarize_content(
                json.dumps(payload, ensure_ascii=False, indent=2),
                task_id=task_id,
                node_id=node_id,
                display_name=f'result-payload:{node_id}',
                source_kind='node_result_payload',
                force=True,
            )
            if not ref:
                return record

            def _mutate(current: NodeRecord) -> NodeRecord:
                next_metadata = dict(current.metadata or {})
                next_metadata['result_payload'] = payload
                next_metadata['result_payload_ref'] = ref
                next_metadata['result_payload_summary'] = text
                return current.model_copy(update={'metadata': next_metadata, 'updated_at': now_iso()})

            updated = self._store.update_node(node_id, _mutate)
            if updated is not None:
                task = self._store.get_task(task_id)
                self._sync_node_read_models_locked(updated)
                if task is not None:
                    self._publish_task_node_patch_locked(task=task, node=updated)
                self.refresh_task_view(task_id, mark_unread=True)
            return updated or record

    def externalize_acceptance_external_event_list(
        self,
        *,
        task_id: str,
        node_id: str,
        text: str,
    ) -> str:
        """把验收按需读取的外部订阅事件清单写成 artifact，返回可复开的 ref。

        验收尾块只留一行计数与 event id；事件正文不搬进去。清单落盘后由
        `content_open(ref=...)` 按需读取，避免高频订阅把验收上下文撑大。
        """
        body = str(text or '').strip()
        if not body:
            return ''
        _summary, ref = self._summarize_content(
            body,
            task_id=task_id,
            node_id=node_id,
            display_name=f'acceptance-external-events:{node_id}',
            source_kind='acceptance_external_events',
            force=True,
        )
        return str(ref or '').strip()

    def mark_task_failed(self, task_id: str, *, reason: str) -> TaskRecord | None:
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            if task is None:
                return None
            root_node = self._store.get_node(task.root_node_id)
            text = str(reason or 'task failed').strip() or 'task failed'
            if root_node is not None:
                self.update_node_status(task_id, root_node.node_id, status='failed', final_output=text, failure_reason=text)
                return self._store.get_task(task_id)

            updated = self._store.update_task(
                task_id,
                lambda record: record.model_copy(
                    update={
                        'status': 'failed',
                        'is_unread': True,
                        'final_output': text,
                        'failure_reason': text,
                        'updated_at': now_iso(),
                        'finished_at': now_iso(),
                        'pause_requested': False,
                        'is_paused': False,
                    }
                ),
            )
            if updated is None:
                return None
            self.replace_runtime_frames(task_id, frames=[], active_node_ids=[], runnable_node_ids=[], waiting_node_ids=[])
            self._notify_task_terminal(updated, previous_status=str(task.status or ''))
            return updated

    def sweep_residual_nodes(self, task_id: str) -> list[NodeRecord]:
        """Force residual non-terminal nodes of an already-terminal task to a terminal state.

        Public entrypoint used by worker startup self-healing. Does nothing when the
        task is not yet terminal. See ``_sweep_residual_nodes_locked`` for the contract.
        """
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            if task is None or not self._is_terminal_status(task.status):
                return []
            return self._sweep_residual_nodes_locked(task=task)

    def _sweep_residual_nodes_locked(self, *, task: TaskRecord) -> list[NodeRecord]:
        """Sweep orphaned ``in_progress`` nodes under a terminal task to ``failed``.

        A task reaches terminal state from its root node plus final acceptance alone;
        any node still non-terminal at that point is orphaned and its result can no
        longer be consumed. This only changes bookkeeping status — the node's transcript
        and artifacts remain intact, and their locator is appended to ``failure_reason``
        so the partial work stays traceable. Must be called with the task lock held.
        """
        swept: list[NodeRecord] = []
        # 任务终态后没有任何节点还能被复活：resume 意图按任务整批退休。
        try:
            self._store.delete_task_node_resume_intents_for_task(task.task_id)
        except Exception:
            logger.exception('resume intent cleanup failed for terminal task {}', task.task_id)
        # 暂停台账同批退休：任务已结案，任何"还停着"的行都是过期状态；失败与错误原文
        # 另有 task_error_logs 承载，这里不清历史表。
        try:
            self._store.delete_task_node_pauses_for_task(task.task_id)
        except Exception:
            logger.exception('node pause ledger cleanup failed for terminal task {}', task.task_id)
        if not self._store.count_unsettled_task_nodes(task.task_id):
            return swept
        for node in self._store.iter_nodes(task.task_id):
            if str(node.status or '').strip().lower() in {'success', 'failed'}:
                continue
            preserved_refs = [
                str(value or '').strip()
                for value in (
                    (node.metadata or {}).get('execution_trace_ref'),
                    (node.metadata or {}).get('result_payload_ref'),
                    (node.metadata or {}).get('latest_runtime_messages_ref'),
                )
                if str(value or '').strip()
            ]
            reason = f'task_terminal_cleanup: task already {task.status}'
            if preserved_refs:
                reason += '; preserved at ' + ', '.join(preserved_refs)
            updated = self._store.update_node(
                node.node_id,
                lambda record: record.model_copy(
                    update={
                        'status': 'failed',
                        'failure_reason': reason,
                        'finished_at': record.finished_at or now_iso(),
                        'pause_requested': False,
                        'is_paused': False,
                        'pause_reason': '',
                        'updated_at': now_iso(),
                    }
                ),
            )
            if updated is None:
                continue
            self._sync_node_read_models_locked(
                updated,
                externalize_execution_trace=False,
                preserved_execution_trace_ref=str((node.metadata or {}).get('execution_trace_ref') or '').strip(),
            )
            self._publish_task_node_patch_locked(task=task, node=updated)
            # 残留节点清扫是直接存储更新，不经 update_node_status：
            # 节点后台域在这里单独通知收尾。
            self._notify_node_lifecycle(
                action='node_terminal',
                task_id=task.task_id,
                node_id=node.node_id,
                reason=reason,
            )
            swept.append(updated)
        return swept

    def update_task_runtime_meta(self, task_id: str, **payload: Any) -> dict[str, Any]:
        with self._task_lock(task_id):
            task = self._require_task(task_id)
            current = dict(self._store.get_task_runtime_meta(task.task_id) or self._default_runtime_meta())
            previous_visible_anchor = str(current.get('last_visible_output_at') or '').strip()
            if 'last_visible_output_at' in payload:
                current['last_visible_output_at'] = str(payload.get('last_visible_output_at') or '').strip()
            if 'last_run_at' in payload:
                current['last_run_at'] = str(payload.get('last_run_at') or '').strip()
            elif (
                'last_visible_output_at' in payload
                and previous_visible_anchor
                and not str(current.get('last_run_at') or '').strip()
            ):
                # 升级前的行只有静默锚点：在它第一次被恢复/重锚改写前，把旧值
                # 抄给展示锚点，卡片「最近」才不会从空掉回创建时间。
                current['last_run_at'] = previous_visible_anchor
            if 'last_stall_notice_bucket_minutes' in payload:
                try:
                    current['last_stall_notice_bucket_minutes'] = max(0, int(payload.get('last_stall_notice_bucket_minutes') or 0))
                except (TypeError, ValueError):
                    current['last_stall_notice_bucket_minutes'] = 0
            # 停滞送达计数与它所属的静默锚点成对存放：锚点变了就是新一次静默，
            # 计数从 1 重起，不需要单独的清理通路（meta 行随任务终态/删除一起走）。
            if 'stall_notice_anchor' in payload:
                current['stall_notice_anchor'] = str(payload.get('stall_notice_anchor') or '').strip()
            if 'stall_delivery_count' in payload:
                try:
                    current['stall_delivery_count'] = max(0, int(payload.get('stall_delivery_count') or 0))
                except (TypeError, ValueError):
                    current['stall_delivery_count'] = 0
            # 设计内待命熄表标记：非空表示上次 _schedule 因 designed_idle 退出，下一次
            # 唤醒的 start_task 据此把静默锚点重算到唤醒时刻（消费后清空）。
            if 'stall_standby_disarmed_at' in payload:
                current['stall_standby_disarmed_at'] = str(payload.get('stall_standby_disarmed_at') or '').strip()
            # 暂停集合指纹：失速通知侧据此判断"这一档还要不要再提醒一次"。漏搬这一行
            # 会让指纹永远写不进库，抑制整条失效（通知按每档重复发）。
            if 'last_stall_pause_fingerprint' in payload:
                current['last_stall_pause_fingerprint'] = str(payload.get('last_stall_pause_fingerprint') or '').strip()
            if 'task_temp_dir' in payload:
                current['task_temp_dir'] = self._normalize_task_temp_dir(payload.get('task_temp_dir'))
            if 'dispatch_limits' in payload:
                current['dispatch_limits'] = self._sanitize_dispatch_counters(payload.get('dispatch_limits'))
            if 'dispatch_running' in payload:
                current['dispatch_running'] = self._sanitize_dispatch_counters(payload.get('dispatch_running'))
            if 'dispatch_queued' in payload:
                current['dispatch_queued'] = self._sanitize_dispatch_counters(payload.get('dispatch_queued'))
            if 'governance' in payload:
                current['governance'] = self._sanitize_governance_state(payload.get('governance'))
            current['updated_at'] = now_iso()
            self._store.upsert_task_runtime_meta(
                task_id=task.task_id,
                updated_at=str(current.get('updated_at') or now_iso()),
                payload=current,
            )
            return self.read_task_runtime_meta(task.task_id) or current

    def resolve_node_input_text(self, node: NodeRecord) -> str:
        """节点 input 的全文。

        `input_ref` 为空时行内就是正文（旧行与短正文）；非空时行内是 envelope 摘要，
        正文在 artifact 里。所有需要 verbatim 的读点都必须走这里，别直接读 `node.input`。
        """
        text = str(getattr(node, 'input', '') or '')
        ref = str(getattr(node, 'input_ref', '') or '').strip()
        if not ref:
            return text
        return self._resolve_content_ref(ref) or text

    def _read_output_prefix_text(self, ref: str) -> tuple[str, str]:
        """前缀正文与失败原因；读不出来必须让调用方看得见，不能悄悄当成空。"""
        store = self._content_store
        resolver = getattr(store, '_resolve', None) if store is not None else None
        if not callable(resolver):
            return '', 'content store unavailable'
        try:
            text, _handle = resolver(ref=ref, path=None)
        except Exception as exc:
            return '', f'{type(exc).__name__}: {exc}'
        return str(text or ''), ''

    def _node_output_prefix_entries(self, node: NodeRecord) -> tuple[list[NodeOutputEntry], bool]:
        """折进单例 artifact 的那部分条目，以及它是否完整可读。

        `output_ref` 为空即旧行/短行，没有前缀。ref 在场却读不出来、解析不了、有条目
        建不出模型、或计数声称折过却没有 ref，都算不可读：调用方必须区别对待——把它
        当成"没有前缀"会把已折走的历史整段丢掉（2026-12-13 实盘一个节点因此丢了
        11,898 条已折叠条目）。
        """
        ref = str(getattr(node, 'output_ref', '') or '').strip()
        if not ref:
            return [], int(getattr(node, 'output_prefix_count', 0) or 0) <= 0
        text, error = self._read_output_prefix_text(ref)
        if not text:
            logger.warning(
                'node output prefix unreadable; history truncated to the inline tail: node={} ref={} error={}',
                node.node_id, ref, error or 'empty content',
            )
            return [], False
        try:
            parsed = json.loads(text)
        except Exception as exc:
            logger.warning(
                'node output prefix unparsable; history truncated to the inline tail: node={} ref={} error={}',
                node.node_id, ref, f'{type(exc).__name__}: {exc}',
            )
            return [], False
        if not isinstance(parsed, list):
            return [], False
        prefix: list[NodeOutputEntry] = []
        dropped = 0
        for item in parsed:
            if not isinstance(item, dict):
                dropped += 1
                continue
            try:
                prefix.append(NodeOutputEntry.model_validate(item))
            except Exception:
                dropped += 1
        return prefix, dropped == 0

    def resolve_node_output_entries(self, node: NodeRecord) -> list[NodeOutputEntry]:
        """节点 output 的全量条目：artifact 里的前缀 + 行内尾部，按序拼回。

        `output_ref` 为空时行内就是全量（旧行与短行）。所有要全量条目的读点都必须走这里，
        别直接读 `node.output`——行内只留尾部若干条。返回的是真 `NodeOutputEntry` 对象，
        读点里的 `model_copy` 与切片靠这个。
        """
        prefix, _readable = self._node_output_prefix_entries(node)
        return [*prefix, *list(getattr(node, 'output', None) or [])]

    def resolve_node_output_reasoning(self, node: NodeRecord, seq: int) -> str:
        """某一轮思考全文的回读口（折过的条目在 artifact 里）。

        本刀不接界面：留这个口是为了将来「参考当时的思考内容」的功能有数据可取。
        """
        wanted = int(seq or 0)
        for entry in self.resolve_node_output_entries(node):
            if int(getattr(entry, 'seq', 0) or 0) == wanted:
                return str(getattr(entry, 'reasoning_content', '') or '')
        return ''

    _OUTPUT_TAIL_MAX_ENTRIES = 128
    _OUTPUT_TAIL_MAX_CHARS = 512_000
    _OUTPUT_TAIL_KEEP_ENTRIES = 32

    def _node_output_fold_due(self, node: NodeRecord) -> bool:
        tail = list(getattr(node, 'output', None) or [])
        if len(tail) > self._OUTPUT_TAIL_MAX_ENTRIES:
            return True
        return sum(len(str(getattr(entry, 'content', '') or '')) for entry in tail) > self._OUTPUT_TAIL_MAX_CHARS

    def _enqueue_node_output_fold(self, task_id: str, node_id: str, node: NodeRecord | None) -> None:
        """尾部超阈值才排队；队里同一个节点最多出现一次。

        折叠是一次前缀 artifact 的整体重写（实盘 6,825 条 ≈ 400 ms，随历史线性变贵），
        不占调用线程：追加只管入队，后台作业按当时的节点行现读现算。
        """
        if node is None or not self._node_output_fold_due(node):
            return
        key = (str(task_id or '').strip(), str(node_id or '').strip())
        if not key[0] or not key[1]:
            return
        with self._output_fold_guard:
            if key in self._output_fold_pending:
                return
            self._output_fold_pending.add(key)
            self._output_fold_idle.clear()
        thread = self._output_fold_thread
        if thread is None or not thread.is_alive():
            thread = threading.Thread(
                target=self._node_output_fold_loop,
                name='node-output-fold',
                daemon=True,
            )
            self._output_fold_thread = thread
            thread.start()
        self._output_fold_queue.put(key)

    def _node_output_fold_loop(self) -> None:
        while True:
            key = self._output_fold_queue.get()
            if key is None:
                return
            try:
                with self._debug_track('log_service.node_output_fold_job'):
                    self._run_node_output_fold_job(key[0], key[1])
            except Exception:
                logger.warning('node output fold job failed: task={} node={}', key[0], key[1], exc_info=True)
            finally:
                with self._output_fold_guard:
                    self._output_fold_pending.discard(key)
                    if not self._output_fold_pending:
                        self._output_fold_idle.set()

    def _externalize_output_prefix(self, task_id: str, node_id: str, prefix: list[NodeOutputEntry]) -> str:
        store = self._content_store
        if store is None:
            return ''
        try:
            envelope = store.maybe_externalize_text(
                [entry.model_dump(mode='json') for entry in prefix],
                runtime={'task_id': task_id, 'node_id': node_id},
                display_name=f'node-output-entries:{node_id}',
                source_kind='node_output_entries',
                mime_type='application/json',
                force=True,
            )
        except Exception:
            logger.warning('node output prefix externalization failed; keeping entries inline: task={} node={}', task_id, node_id, exc_info=True)
            return ''
        # 前缀是 (task, node) 的单例 artifact：重写不换 ref，只换内容。进展文案的回落
        # 结果跟着前缀走，所以每次重写都要把这一格的记忆作废——ref 不能当键用。
        self._prefix_progress_text_cache.pop(str(node_id or '').strip(), None)
        return str(getattr(envelope, 'ref', '') or '').strip() if envelope is not None else ''

    def _run_node_output_fold_job(self, task_id: str, node_id: str) -> None:
        """把行内尾部的旧条目折进前缀单例 artifact。

        写 artifact 必须在 `update_node` 的 mutator 之外：mutator 跑在 store 写线程里，
        在里面再进写路径会自己等自己。写失败就保持全量行内，下一次追加再排队。
        """
        if self._content_store is None:
            return
        node = self._store.get_node(node_id)
        if node is None or str(node.task_id or '').strip() != str(task_id or '').strip():
            return
        if not self._node_output_fold_due(node):
            return
        tail = list(getattr(node, 'output', None) or [])
        keep = min(len(tail), self._OUTPUT_TAIL_KEEP_ENTRIES)
        folded = [self._entry_without_arguments(entry) for entry in tail[: len(tail) - keep]]
        if not folded:
            return
        existing_prefix, readable = self._node_output_prefix_entries(node)
        if not readable:
            # 前缀在场却读不出来：这一拍不折。把它当成"没有前缀"会把已折走的历史
            # 整段丢掉，代价是行内继续变胖——下一次追加再试。
            logger.warning(
                'node output fold skipped; prefix unreadable, keeping entries inline: task={} node={}',
                task_id, node_id,
            )
            return
        ref = self._externalize_output_prefix(task_id, node_id, [*existing_prefix, *folded])
        if not ref:
            return
        folded_count = len(folded)
        folded_seqs = [int(getattr(entry, 'seq', 0) or 0) for entry in tail[:folded_count]]
        applied = False

        def _apply(record: NodeRecord) -> NodeRecord:
            nonlocal applied
            current = list(record.output or [])
            # 后台作业期间行内只会在尾部变长：只要要折的那一段还在开头就能折。
            current_seqs = [int(getattr(entry, 'seq', 0) or 0) for entry in current[:folded_count]]
            if current_seqs != folded_seqs:
                return record
            applied = True
            return record.model_copy(
                update={
                    'output': current[folded_count:],
                    'output_ref': ref,
                    'output_prefix_count': int(getattr(record, 'output_prefix_count', 0) or 0) + folded_count,
                }
            )

        self._store.update_node(node_id, _apply)
        if not applied:
            # 行内那一段变了：单例 artifact 已经换成新前缀，把它恢复成折叠前的样子，
            # 否则读口会把同一批条目读两遍。
            self._externalize_output_prefix(task_id, node_id, existing_prefix)
            logger.warning('node output fold rejected by the row guard; prefix restored: task={} node={}', task_id, node_id)

    def flush_node_output_fold(self, timeout: float = 30.0) -> bool:
        """等后台折叠作业排空（关停与测试用）。返回是否在超时前排空。"""
        return bool(self._output_fold_idle.wait(timeout=max(0.0, float(timeout or 0.0))))

    def capture_retry_resume_snapshot(self, task_id: str, node_id: str, *, failure_reason: str = '') -> dict[str, Any] | None:
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            node = self._store.get_node(node_id)
            if task is None or node is None:
                return None
            frame = self.read_runtime_frame(task_id, node_id) or {}
            node_input_text = self.resolve_node_input_text(node)
            messages = [dict(item) for item in list(frame.get('messages') or []) if isinstance(item, dict)]
            if not messages:
                try:
                    parsed_input = json.loads(node_input_text)
                except Exception:
                    parsed_input = []
                if isinstance(parsed_input, list):
                    messages = [dict(item) for item in parsed_input if isinstance(item, dict)]
            snapshot = {
                'captured_at': now_iso(),
                'task_id': str(task.task_id or '').strip(),
                'node_id': str(node.node_id or '').strip(),
                'failure_reason': str(failure_reason or '').strip(),
                'task_metadata': copy.deepcopy(dict(task.metadata or {})),
                'node_metadata': copy.deepcopy(dict(node.metadata or {})),
                'node_input_text': node_input_text,
                'frame': self._sanitize_runtime_frame({**dict(frame or {}), 'messages': messages}),
            }
            current = dict(self._store.get_task_runtime_meta(task.task_id) or self._default_runtime_meta())
            current['retry_resume_snapshot'] = snapshot
            current['updated_at'] = now_iso()
            self._store.upsert_task_runtime_meta(
                task_id=task.task_id,
                updated_at=str(current.get('updated_at') or now_iso()),
                payload=current,
            )
            return copy.deepcopy(snapshot)

    def read_retry_resume_snapshot(self, task_id: str) -> dict[str, Any] | None:
        current = self.read_task_runtime_meta(task_id) or {}
        snapshot = current.get('retry_resume_snapshot')
        return copy.deepcopy(snapshot) if isinstance(snapshot, dict) else None

    def clear_retry_resume_snapshot(self, task_id: str) -> dict[str, Any] | None:
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            if task is None:
                return None
            current = dict(self._store.get_task_runtime_meta(task.task_id) or self._default_runtime_meta())
            if 'retry_resume_snapshot' not in current:
                return self.read_task_runtime_meta(task.task_id) or current
            current.pop('retry_resume_snapshot', None)
            current['updated_at'] = now_iso()
            self._store.upsert_task_runtime_meta(
                task_id=task.task_id,
                updated_at=str(current.get('updated_at') or now_iso()),
                payload=current,
            )
            return self.read_task_runtime_meta(task.task_id) or current

    def read_task_runtime_meta(self, task_id: str) -> dict[str, Any] | None:
        task = self._store.get_task(task_id)
        if task is None:
            return None
        current = dict(self._store.get_task_runtime_meta(task_id) or self._default_runtime_meta())
        current['task_id'] = task.task_id
        current.setdefault('updated_at', now_iso())
        current.setdefault('last_visible_output_at', '')
        current.setdefault('last_run_at', '')
        current.setdefault('dispatch_limits', {'execution': 0, 'inspection': 0})
        current.setdefault('dispatch_running', {'execution': 0, 'inspection': 0})
        current.setdefault('dispatch_queued', {'execution': 0, 'inspection': 0})
        current.setdefault('summary_fingerprint', '')
        current.setdefault('summary_last_published_at', '')
        current['governance'] = self._sanitize_governance_state(current.get('governance'))
        current['task_temp_dir'] = self._normalize_task_temp_dir(current.get('task_temp_dir'))
        try:
            current['last_stall_notice_bucket_minutes'] = max(0, int(current.get('last_stall_notice_bucket_minutes') or 0))
        except (TypeError, ValueError):
            current['last_stall_notice_bucket_minutes'] = 0
        return self._sanitize_runtime_state(current)

    def replace_runtime_frames(
        self,
        task_id: str,
        *,
        frames: list[dict[str, Any]],
        active_node_ids: list[str] | set[str] | tuple[str, ...] | None = None,
        runnable_node_ids: list[str] | set[str] | tuple[str, ...] | None = None,
        waiting_node_ids: list[str] | set[str] | tuple[str, ...] | None = None,
        publish_snapshot: bool = False,
    ) -> None:
        with self._task_lock(task_id):
            task = self._require_task(task_id)
            if self._is_terminal_status(task.status):
                self._store.replace_task_runtime_frames(task.task_id, [])
                return
            provided_frames = {
                str(item.get('node_id') or '').strip(): self._sanitize_runtime_frame(item)
                for item in list(frames or [])
                if isinstance(item, dict) and str(item.get('node_id') or '').strip()
            }
            active_ids = {
                str(item or '').strip()
                for item in list(active_node_ids or [])
                if str(item or '').strip()
            }
            runnable_ids = {
                str(item or '').strip()
                for item in list(runnable_node_ids or [])
                if str(item or '').strip()
            }
            waiting_ids = {
                str(item or '').strip()
                for item in list(waiting_node_ids or [])
                if str(item or '').strip()
            }
            frame_records: list[TaskProjectionRuntimeFrameRecord] = []
            for node_id in sorted(set(provided_frames) | active_ids | runnable_ids | waiting_ids):
                frame_payload = provided_frames.get(node_id) or self._default_frame(node_id=node_id)
                record = self._runtime_frame_record(task=task, frame=frame_payload)
                frame_records.append(
                    record.model_copy(
                        update={
                            'active': node_id in active_ids,
                            'runnable': node_id in runnable_ids,
                            'waiting': node_id in waiting_ids,
                            'updated_at': now_iso(),
                        }
                    )
                )
            self._projector.replace_runtime_frames(task.task_id, frame_records)
            if publish_snapshot:
                self._publish_task_live_patch_locked(task=task)

    def read_runtime_state(self, task_id: str, *, frame_mode: str = 'full') -> dict[str, Any] | None:
        """整任务运行时状态。`frame_mode='stall'` 是失速判定档。

        默认档把帧台账逐帧建模（含会话历史），给"恢复节点上下文"那一类读点用。判定档
        只读两样：帧的 `active/runnable/waiting` 三张节点表（列，一帧正文都不搬）与
        "带截止时间的 running 工具调用"那几帧的 `tool_calls`——失速静默锚点
        （`effective_silence_start` → `running_tool_deadline`）要用的帧内字段就只有它。
        实盘 161 帧 / 6.39 MB 的台账：默认档 121 ms，判定档 0.2 ms + 23 ms，且后者花在
        sqlite 步骤里（放掉 GIL）。判定档的 `frames` 因此只含命中帧，字段也只有
        `node_id` 与 `tool_calls`；要整帧请走默认档。
        """
        task = self._store.get_task(task_id)
        if task is None:
            return None
        meta = self.read_task_runtime_meta(task_id) or self._default_runtime_meta()
        if str(frame_mode or 'full') == 'stall':
            frame_rows = list(self._store.list_task_runtime_frame_columns(task_id) or [])
            frames = [
                {
                    'node_id': str(row['node_id'] or '').strip(),
                    'tool_calls': [
                        item for item in json.loads(str(row['tool_calls'] or '[]'))
                        if isinstance(item, dict)
                    ],
                }
                for row in list(self._store.list_running_tool_frame_calls(task_id) or [])
                if row['tool_calls']
            ]
            return {
                'task_id': task.task_id,
                'root_node_id': task.root_node_id,
                'updated_at': str(meta.get('updated_at') or now_iso()),
                'paused': bool(task.is_paused),
                'pause_requested': bool(task.pause_requested),
                'cancel_requested': bool(task.cancel_requested),
                'last_visible_output_at': str(meta.get('last_visible_output_at') or '').strip(),
                'last_stall_notice_bucket_minutes': max(0, int(meta.get('last_stall_notice_bucket_minutes') or 0)),
                'governance': self._sanitize_governance_state(meta.get('governance')),
                'frames': frames,
                'active_node_ids': [str(row['node_id']) for row in frame_rows if bool(row['active'])],
                'runnable_node_ids': [str(row['node_id']) for row in frame_rows if bool(row['runnable'])],
                'waiting_node_ids': [str(row['node_id']) for row in frame_rows if bool(row['waiting'])],
                # 相位也是列，不搬帧正文：设计内待命判定要区分 waiting_explicit 与在飞相位。
                'node_phases': {
                    str(row['node_id']): str(row['phase'] or '') for row in frame_rows
                },
            }
        frame_records = list(self._store.list_task_runtime_frames(task_id) or [])
        frames = [
            self._hydrate_runtime_frame_record(record, include_messages=True)
            for record in frame_records
        ]
        return {
            'task_id': task.task_id,
            'root_node_id': task.root_node_id,
            'updated_at': str(meta.get('updated_at') or now_iso()),
            'paused': bool(task.is_paused),
            'pause_requested': bool(task.pause_requested),
            'cancel_requested': bool(task.cancel_requested),
            'last_visible_output_at': str(meta.get('last_visible_output_at') or '').strip(),
            'last_stall_notice_bucket_minutes': max(0, int(meta.get('last_stall_notice_bucket_minutes') or 0)),
            'governance': self._sanitize_governance_state(meta.get('governance')),
            'frames': frames,
            'active_node_ids': [record.node_id for record in frame_records if bool(record.active)],
            'runnable_node_ids': [record.node_id for record in frame_records if bool(record.runnable)],
            'waiting_node_ids': [record.node_id for record in frame_records if bool(record.waiting)],
        }

    def read_runtime_frame(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        record = self._store.get_task_runtime_frame(task_id, node_id)
        return self._hydrate_runtime_frame_record(record) if record is not None else None

    def read_runtime_frame_payload(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        """只要帧正文里本来就有的字段时用这个，别用 `read_runtime_frame`。

        `read_runtime_frame` 会顺带把 `messages_ref` 指向的整份会话历史读盘、解码、
        解析，再逐字段 sanitize：负载窗口 py-spy（20 s / 1252 样本）里
        `_hydrate_runtime_frame_record` inclusive 32.9%，其中光 `_resolve_content_ref`
        一层就占 18.4%。而投影车道要的 `tool_calls` 与几个 ref 标量，写帧时就在
        payload 里，指针能不能解析、历史有多少条都改不了它们。

        改之前一次节点变更要水合**两遍**同一帧（detail 记录一次、执行轨迹一次），
        两遍都在读同一份会话历史。
        """
        record = self._store.get_task_runtime_frame(task_id, node_id)
        if record is None:
            return None
        return dict(record.payload or {})

    def upsert_frame(self, task_id: str, frame: dict[str, Any], *, publish_snapshot: bool = False) -> None:
        started_at = _precise_now_iso()
        started_mono = time.perf_counter()
        with self._task_lock(task_id):
            task = self._require_task(task_id)
            if self._is_terminal_status(task.status):
                self._store.replace_task_runtime_frames(task.task_id, [])
                self._record_debug('log_service.upsert_frame', started_at=started_at, started_mono=started_mono)
                return
            sanitized = self._sanitize_runtime_frame(frame)
            record = self._runtime_frame_record(task=task, frame=sanitized)
            self._store.upsert_task_runtime_frame(record)
            if publish_snapshot:
                self._publish_task_live_patch_locked(task=task, frame=record)
            self._record_debug('log_service.upsert_frame', started_at=started_at, started_mono=started_mono)

    def update_frame(
        self,
        task_id: str,
        node_id: str,
        frame_mutator: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        publish_snapshot: bool = False,
    ) -> None:
        started_at = _precise_now_iso()
        started_mono = time.perf_counter()
        with self._task_lock(task_id):
            task = self._require_task(task_id)
            if self._is_terminal_status(task.status):
                self._store.replace_task_runtime_frames(task.task_id, [])
                self._record_debug('log_service.update_frame', started_at=started_at, started_mono=started_mono)
                return
            current = self._store.get_task_runtime_frame(task_id, node_id)
            # 读-改-写只需要正文里那几十个字段：会话历史的家在 `messages_ref` 指向的
            # 内容存储里，不在这一行。mutator 没带 `messages` 时 `_runtime_frame_record`
            # 会保留原指针（并有 WARNING 兜底），所以轻读不会把历史写没。
            target = self._hydrate_runtime_frame_record(current, include_messages=False) if current is not None else self._default_frame(node_id=node_id)
            mutated = frame_mutator(copy.deepcopy(target))
            if not isinstance(mutated, dict):
                raise TypeError('frame mutator must return a dict')
            record = self._runtime_frame_record(task=task, frame=self._sanitize_runtime_frame(mutated))
            changed = current is None or self._runtime_frame_record_fingerprint(current) != self._runtime_frame_record_fingerprint(record)
            if changed:
                self._store.upsert_task_runtime_frame(record)
            if publish_snapshot and changed:
                # 内容没变的一整次 no-op 写（重复 await 标记、同值回填）不再推 live.patch：
                # 一次推送要组装全任务摘要，成本按节点数走。
                # 已存在的节点走增量档（读者自己按 stale 名单刷新帧表）；首帧仍发全量，
                # 因为节点集合变了——少一份全量就会让读者永远缺那一行。
                self._publish_task_live_patch_locked(
                    task=task,
                    frame=record,
                    counts_only=current is not None,
                )
            self._record_debug('log_service.update_frame', started_at=started_at, started_mono=started_mono)

    def remove_frame(self, task_id: str, node_id: str, *, publish_snapshot: bool = False) -> None:
        with self._task_lock(task_id):
            task = self._require_task(task_id)
            current = self._store.get_task_runtime_frame(task_id, node_id)
            latest_messages_ref = ''
            latest_actual_request_ref = ''
            if current is not None:
                payload = dict(current.payload or {})
                latest_messages_ref = str(payload.get('messages_ref') or '').strip()
                latest_actual_request_ref = str(payload.get('actual_request_ref') or '').strip()
                latest_prompt_cache_key_hash = str(payload.get('prompt_cache_key_hash') or '').strip()
                latest_actual_request_hash = str(payload.get('actual_request_hash') or '').strip()
                latest_actual_request_message_count = int(payload.get('actual_request_message_count') or 0)
                latest_actual_tool_schema_hash = str(payload.get('actual_tool_schema_hash') or '').strip()
            else:
                latest_actual_request_ref = ''
                latest_prompt_cache_key_hash = ''
                latest_actual_request_hash = ''
                latest_actual_request_message_count = 0
                latest_actual_tool_schema_hash = ''
            if (
                latest_messages_ref
                or latest_actual_request_ref
                or latest_prompt_cache_key_hash
                or latest_actual_request_hash
                or latest_actual_request_message_count
                or latest_actual_tool_schema_hash
            ):
                node = self._store.get_node(node_id)
                if node is not None and str(node.task_id or '').strip() == str(task.task_id or '').strip():
                    updated_node = self._store.update_node(
                        node_id,
                        lambda record: record.model_copy(
                            update={
                                'metadata': {
                                    **dict(record.metadata or {}),
                                    'latest_runtime_messages_ref': latest_messages_ref,
                                    'latest_runtime_actual_request_ref': latest_actual_request_ref,
                                    'latest_runtime_prompt_cache_key_hash': latest_prompt_cache_key_hash,
                                    'latest_runtime_actual_request_hash': latest_actual_request_hash,
                                    'latest_runtime_actual_request_message_count': latest_actual_request_message_count,
                                    'latest_runtime_actual_tool_schema_hash': latest_actual_tool_schema_hash,
                                },
                                'updated_at': now_iso(),
                            }
                        ),
                    )
                    if updated_node is not None:
                        self._sync_node_read_models_locked(updated_node, invalidate_execution_trace_ref=True)
                        self._publish_task_node_patch_locked(task=task, node=updated_node)
            self._store.delete_task_runtime_frame(task_id, node_id)
            if publish_snapshot:
                self._publish_task_live_patch_locked(task=task, removed_node_id=node_id)

    def refresh_task_view(self, task_id: str, *, mark_unread: bool) -> TaskRecord | None:
        started_at = _precise_now_iso()
        started_mono = time.perf_counter()
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            if task is None:
                return None
            previous_status = str(task.status or '').strip().lower()
            root_node = self._store.get_node(task.root_node_id)
            final_acceptance = normalize_final_acceptance_metadata((task.metadata or {}).get('final_acceptance'))
            next_status = self._derive_task_status(root_node=root_node, task_status=task.status, final_acceptance=final_acceptance)
            output_fields = self._task_output_fields(
                task=task,
                root_node=root_node,
                next_status=next_status,
                final_acceptance=final_acceptance,
            )
            brief_text = self._brief_text(
                task=task,
                root_node=root_node,
                next_status=next_status,
                final_acceptance=final_acceptance,
                output_fields=output_fields,
            )
            terminal_transition = self._is_terminal_status(next_status) and not self._is_terminal_status(previous_status)
            next_is_unread = True if mark_unread else task.is_unread
            next_final_output = str(output_fields.get('final_output') or '')
            next_final_output_ref = str(output_fields.get('final_output_ref') or '')
            next_failure_reason = str(output_fields.get('failure_reason') or '')
            next_failure_class = self._next_failure_class(task_status=next_status, final_acceptance=final_acceptance)
            current_failure_class = normalize_failure_class((task.metadata or {}).get('failure_class'))
            if next_status == 'failed' and current_failure_class == FAILURE_CLASS_NON_RETRYABLE_BLOCKED:
                next_failure_class = FAILURE_CLASS_NON_RETRYABLE_BLOCKED
            next_metadata = self._task_metadata_with_failure_class(dict(task.metadata or {}), failure_class=next_failure_class)
            next_finished_at = now_iso() if next_status in {'success', 'failed'} and not task.finished_at else task.finished_at
            # 任务级终态不变量：终态任务不得携带暂停旗标（任务大厅先看 is_paused 再看
            # status，不清旗会把已成功/失败的任务显示成 Paused）。
            next_terminal = self._is_terminal_status(next_status)
            next_pause_requested = False if next_terminal else bool(task.pause_requested)
            next_is_paused = False if next_terminal else bool(task.is_paused)
            if (
                str(task.status or '').strip() == str(next_status or '').strip()
                and str(task.brief_text or '') == str(brief_text or '')
                and bool(task.is_unread) == bool(next_is_unread)
                and str(task.final_output or '') == next_final_output
                and str(task.final_output_ref or '') == next_final_output_ref
                and str(task.failure_reason or '') == next_failure_reason
                and str(task.finished_at or '') == str(next_finished_at or '')
                and bool(task.pause_requested) == next_pause_requested
                and bool(task.is_paused) == next_is_paused
                and dict(task.metadata or {}) == next_metadata
            ):
                self._record_debug('log_service.refresh_task_view', started_at=started_at, started_mono=started_mono)
                return task
            updated = task.model_copy(
                update={
                    'status': next_status,
                    'brief_text': brief_text,
                    'is_unread': next_is_unread,
                    'updated_at': now_iso(),
                    'final_output': next_final_output,
                    'final_output_ref': next_final_output_ref,
                    'failure_reason': next_failure_reason,
                    'finished_at': next_finished_at,
                    'pause_requested': next_pause_requested,
                    'is_paused': next_is_paused,
                    'metadata': next_metadata,
                }
            )
            self._store.upsert_task(updated)
            if self._is_terminal_status(next_status):
                self.flush_live_patch_history(updated.task_id)
                self._store.replace_task_runtime_frames(updated.task_id, [])
                self._projector.replace_runtime_frames(updated.task_id, [])
                self.update_task_runtime_meta(updated.task_id)
            self._publish_task_summary_patch_locked(task=updated, previous_task=task)
            if terminal_transition:
                self._publish_task_terminal_locked(task=updated)
            self._notify_task_terminal(updated, previous_status=previous_status)
            self._record_debug('log_service.refresh_task_view', started_at=started_at, started_mono=started_mono)
            return updated

    def _record_debug(self, section: str, *, started_at: str, started_mono: float) -> None:
        recorder = self._debug_recorder
        if recorder is None or not hasattr(recorder, 'record'):
            return
        try:
            recorder.record(
                section=section,
                elapsed_ms=(time.perf_counter() - started_mono) * 1000.0,
                started_at=started_at,
            )
        except Exception:
            return

    @contextmanager
    def _debug_track(self, section: str) -> Iterator[None]:
        """把一条车道整体挂上长块榜（`RuntimeDebugRecorder` 的 worst 榜按耗时留位）。"""
        started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        started_mono = time.perf_counter()
        try:
            yield
        finally:
            self._record_debug(section, started_at=started_at, started_mono=started_mono)

    def _report_summary_metric(self, key: str, amount: float = 1.0) -> None:
        for reporter in list(self._summary_metric_reporters):
            try:
                reporter(str(key or '').strip(), float(amount or 0.0))
            except Exception:
                continue

    def sync_task_read_models(
        self, task_id: str, *, externalize_execution_trace: bool = True, force: bool = False
    ) -> TaskRecord | None:
        with self._debug_track('log_service.sync_task_read_models'):
            return self._sync_task_read_models(task_id, externalize_execution_trace=externalize_execution_trace, force=force)

    def _sync_task_read_models(
        self, task_id: str, *, externalize_execution_trace: bool = True, force: bool = False
    ) -> TaskRecord | None:
        """重建任务的读模型投影。

        默认只重做"投影落后于节点行"的那几行（`list_stale_task_node_ids`）：投影是从
        节点行派生的，节点行没被写过就没有新的可派生输入。实盘在跑的任务上，旧写法把
        986 行 / 229 MB 整批读回逐行重建，量出 11.2 s 的 `sqlite.query.fetchall:nodes`，
        而那些行的投影戳 1,912/1,912 已经等于节点戳。
        `force=True` 是无条件全量重建——派生口径变了要重刷存量投影时用那一次，
        而不是把它当每次启动的默认。
        """
        with self._task_lock(task_id):
            task = self._store.get_task(task_id)
            if task is None:
                return None
            node_ids: list[str] | None = None
            if not force:
                node_ids = self._store.list_stale_task_node_ids(task_id)
                if not node_ids:
                    self.refresh_task_view(task_id, mark_unread=False)
                    if self._store.get_task_runtime_meta(task.task_id) is None:
                        self.update_task_runtime_meta(task.task_id, last_stall_notice_bucket_minutes=0)
                    return self._store.get_task(task_id)
            for node in self._iter_nodes_for_projection_rebuild(task_id, node_ids):
                if node is None:
                    continue
                preserved_execution_trace_ref = ''
                if not externalize_execution_trace:
                    detail_record = self._store.get_task_node_detail(node.node_id)
                    if detail_record is not None:
                        preserved_execution_trace_ref = str(detail_record.execution_trace_ref or '').strip()
                self._sync_node_read_models_locked(
                    node,
                    externalize_execution_trace=externalize_execution_trace,
                    preserved_execution_trace_ref=preserved_execution_trace_ref,
                )
            self.refresh_task_view(task_id, mark_unread=False)
            if self._store.get_task_runtime_meta(task.task_id) is None:
                self.update_task_runtime_meta(task.task_id, last_stall_notice_bucket_minutes=0)
            return self._store.get_task(task_id)

    def _iter_nodes_for_projection_rebuild(self, task_id: str, node_ids: list[str] | None) -> Iterator[NodeRecord | None]:
        if node_ids is None:
            yield from self._store.iter_nodes(task_id)
            return
        for node_id in node_ids:
            yield self._store.get_node(node_id)

    def sync_node_read_model(
        self,
        task_id: str,
        node_id: str,
        *,
        externalize_execution_trace: bool = True,
    ) -> TaskProjectionNodeDetailRecord | None:
        with self._task_lock(task_id):
            node = self._store.get_node(node_id)
            if node is None or str(node.task_id or '').strip() != str(task_id or '').strip():
                return None
            preserved_execution_trace_ref = ''
            if not externalize_execution_trace:
                current = self._store.get_task_node_detail(node_id)
                preserved_execution_trace_ref = str(getattr(current, 'execution_trace_ref', '') or '').strip()
            self._sync_node_read_models_locked(
                node,
                externalize_execution_trace=externalize_execution_trace,
                preserved_execution_trace_ref=preserved_execution_trace_ref,
            )
            return self._store.get_task_node_detail(node_id)

    def publish_node_state(self, task_id: str, node_id: str) -> NodeRecord | None:
        """给绕过 `update_node_status` 的状态改写补上两份读数：树快照读的投影行，与
        浏览器树缓存靠的 `task.node.patch`。只同步投影会让节点在整树重拉之前一直挂着
        上一次的状态（验收打回后的 `failed`、执行失败取消后的非终态都是这个形状）。"""
        with self._task_lock(task_id):
            node = self._store.get_node(node_id)
            if node is None or str(node.task_id or '').strip() != str(task_id or '').strip():
                return None
            self._sync_node_read_models_locked(node)
            task = self._store.get_task(task_id)
            if task is not None:
                self._publish_task_node_patch_locked(task=task, node=node)
            return node

    def _sync_node_read_models_locked(
        self,
        node: NodeRecord,
        *,
        externalize_execution_trace: bool = True,
        preserved_execution_trace_ref: str = '',
        invalidate_execution_trace_ref: bool = False,
    ) -> None:
        # `invalidate_execution_trace_ref` 是给"每拍都会再来一次"的在飞车道用的：不抢跑外置，
        # 而且**必须同时把行内 ref 作废**。只关外置、留着旧 ref（`externalize_execution_trace=False`
        # 的现有语义，见上面 `preserved_execution_trace_ref`）会让 `full` 详情照旧 ref 读到一份
        # 过期轨迹——空 ref 才会让读方走 `query_service` 的按需重建那条路。
        externalize = False if invalidate_execution_trace_ref else externalize_execution_trace
        preserved_ref = '' if invalidate_execution_trace_ref else preserved_execution_trace_ref
        if externalize or invalidate_execution_trace_ref:
            # 这一拍行内 ref 被作废：外置道先置空等后台回写，在飞道直接作废。版本号 +1
            # 让任何在飞的后台作业回写落空，否则过期轨迹会被写回成一份"说谎"的 ref。
            preserved_ref = ''
            self._bump_trace_input_generation(node.task_id, node.node_id)
        if externalize:
            # 这条道是"轨迹输入变了，要一份新快照"。构建整份轨迹再外置落盘是秒级的
            # （实盘 3.9 s / 84.7 MB gzip），不再占调用线程：后台串行作业重算、落盘并回写。
            self._enqueue_execution_trace_externalize(node.task_id, node.node_id)
        with self._debug_track('log_service.sync_node_read_models'):
            with self._debug_track('log_service.sync_node_read_models.node_record'):
                node_record = self._task_projection_node_record(node)
            with self._debug_track('log_service.sync_node_read_models.detail_record'):
                detail_record = self._task_projection_node_detail_record(
                    node,
                    preserved_execution_trace_ref=preserved_ref,
                )
            with self._debug_track('log_service.sync_node_read_models.projector_write'):
                self._projector.sync_node(node_record, detail_record)

    def _sync_node_read_models_preserving_trace(self, node: NodeRecord) -> None:
        """轨迹输入没变的同步：沿用现有 `execution_trace_ref`，不重算也不重写整份轨迹。

        轨迹只依赖 `node.output` / `node.status` / `final_output` / `check_result` /
        tool_results / live_tool_calls（`build_execution_trace`）；暂停位与父节点新增
        子节点都不在其中，整份重算 + 外置落盘在事件循环上是秒级的。
        """
        current = self._store.get_task_node_detail(node.node_id)
        self._sync_node_read_models_locked(
            node,
            externalize_execution_trace=False,
            preserved_execution_trace_ref=str(getattr(current, 'execution_trace_ref', '') or '').strip(),
        )

    def _task_projection_node_children_fingerprint(self, node: NodeRecord) -> str:
        # 轮次投影已停写：指纹只由直接子节点集合构成（顺序按 sort_key 稳定），
        # 用来判定树缓存是否需要刷新。`rounds` 恒为空，保留键只为兼容旧读端。
        # 只问 id：整行读回再解析在多子节点父节点上是读模型同步里最贵的一段。
        direct_child_ids = [
            child_id
            for child_id in self._store.list_child_ids(node.node_id)
            if child_id
        ]
        payload = {
            'default_round_id': '',
            'auxiliary_child_ids': direct_child_ids,
            'rounds': [],
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    def _task_projection_node_record(self, node: NodeRecord) -> TaskProjectionNodeRecord:
        # 轮次投影已停止写入（前端不再按轮次分组）。三个 round_* 字段保留空值，
        # 只为旧读端反序列化不炸；真正的子节点关系由 parent_node_id 直接表达。
        default_round_id = ''
        children_fingerprint = self._task_projection_node_children_fingerprint(node)
        acceptance_handshake = normalize_acceptance_handshake((node.metadata or {}).get(ACCEPTANCE_HANDSHAKE_KEY))
        acceptance_handshake_state = str(acceptance_handshake.get('state') or '').strip()
        pending_records = normalize_pending_append_notice_records((node.metadata or {}).get(PENDING_APPEND_NOTICE_RECORDS_KEY))
        return TaskProjectionNodeRecord(
            node_id=node.node_id,
            task_id=node.task_id,
            parent_node_id=node.parent_node_id,
            root_node_id=node.root_node_id,
            depth=int(node.depth or 0),
            node_kind=str(node.node_kind or 'execution'),
            status=node.status,
            is_paused=bool(node.is_paused),
            pause_reason=str(node.pause_reason or ''),
            title=node.goal or node.node_id,
            updated_at=str(node.updated_at or ''),
            default_round_id=default_round_id,
            selected_round_id='',
            round_options_count=0,
            children_fingerprint=children_fingerprint,
            sort_key=f'{str(node.created_at or "")}:{str(node.node_id or "")}',
            payload={
                'node_id': node.node_id,
                'parent_node_id': node.parent_node_id,
                'depth': int(node.depth or 0),
                'node_kind': str(node.node_kind or 'execution'),
                'status': node.status,
                'title': node.goal or node.node_id,
                'updated_at': str(node.updated_at or ''),
                'pause_requested': bool(node.pause_requested),
                'is_paused': bool(node.is_paused),
                'pause_reason': str(node.pause_reason or ''),
                'default_round_id': default_round_id,
                'selected_round_id': '',
                'round_options_count': 0,
                'children_fingerprint': children_fingerprint,
                'acceptance_handshake_state': acceptance_handshake_state,
                # 连续/待命标记进投影：树快照窄读不逐节点读 nodes.payload，
                # 前端据此把「停靠 + 外部唤醒源」渲染成待命而不是普通等待。
                'continuous': bool((node.metadata or {}).get(CONTINUOUS_METADATA_KEY)),
                'wait_external': bool((node.metadata or {}).get(NODE_WAIT_EXTERNAL_KEY)),
                # 树快照窄读路径：pending_notice_count 的元数据部分直接落在投影里，
                # 快照构建不必为每个节点全量读 nodes.payload（大 payload IO 是大树
                # tree-snapshot 超时的根因之一）。
                'pending_append_notice_count': len(pending_records),
                # 树上那一行进展文案的家也在投影：明细行不再内联整份轨迹摘要之后，
                # 树文本按节点取进展只剩这一条字符串可读（实盘整任务投影 1.26 MB / 8.3 ms，
                # 对比整任务明细 71.0 MB / 447–725 ms）。
                'latest_progress_text': self._node_latest_progress_text(node),
            },
        )

    def _task_projection_node_detail_record(
        self,
        node: NodeRecord,
        *,
        preserved_execution_trace_ref: str = '',
    ) -> TaskProjectionNodeDetailRecord:
        prompt_summary = _single_line_text(node.prompt or node.goal or '', max_chars=400)
        tool_file_changes = normalize_tool_file_changes((node.metadata or {}).get('tool_file_changes'))
        # 整份轨迹不在这里构建：它的家是后台作业落盘的外置 artifact，行内只留 ref。
        # ref 为空就是在飞车道作废过、或后台还没写回的痕迹，读方按需现算。
        latest_spawn_round_id, direct_child_results = self._latest_direct_child_results_payload(node)
        spawn_review_rounds = self._spawn_review_rounds_payload(node)
        execution_trace_ref = str(preserved_execution_trace_ref or '').strip()
        runtime_frame = self.read_runtime_frame_payload(node.task_id, node.node_id) or {}
        node_metadata = dict(node.metadata or {})
        actual_request_ref = str(
            runtime_frame.get('actual_request_ref')
            or node_metadata.get('latest_runtime_actual_request_ref')
            or runtime_frame.get('messages_ref')
            or node_metadata.get('latest_runtime_messages_ref')
            or ''
        ).strip()
        prompt_cache_key_hash = str(
            runtime_frame.get('prompt_cache_key_hash')
            or node_metadata.get('latest_runtime_prompt_cache_key_hash')
            or ''
        ).strip()
        actual_request_hash = str(
            runtime_frame.get('actual_request_hash')
            or node_metadata.get('latest_runtime_actual_request_hash')
            or ''
        ).strip()
        actual_request_message_count = int(
            runtime_frame.get('actual_request_message_count')
            or node_metadata.get('latest_runtime_actual_request_message_count')
            or 0
        )
        actual_tool_schema_hash = str(
            runtime_frame.get('actual_tool_schema_hash')
            or node_metadata.get('latest_runtime_actual_tool_schema_hash')
            or ''
        ).strip()
        return TaskProjectionNodeDetailRecord(
            node_id=node.node_id,
            task_id=node.task_id,
            updated_at=str(node.updated_at or ''),
            # 不抄 node.input/input_ref：正文的家在 nodes 行，读侧由
            # query_service 直接取 runtime_node.input。抄一份等于把最大字段存两遍。
            output_text=self.node_output_text(node),
            output_ref=self.node_output_ref(node),
            check_result=str(node.check_result or ''),
            check_result_ref=str(node.check_result_ref or ''),
            final_output=str(node.final_output or ''),
            final_output_ref=str(node.final_output_ref or ''),
            failure_reason=str(node.failure_reason or ''),
            prompt_summary=prompt_summary,
            execution_trace_ref=execution_trace_ref,
            payload={
                # 只放没有平铺字段承载的键。与上面构造参数同名的键一律不得再写进
                # payload：读侧按 payload[k] or record.k 取值，重复一份就等于把正文
                # 多存一遍（node input 曾因此在库内出现 4 份）。
                #
                # 整份轨迹摘要也不在这里：**它的家是外置 artifact**，读侧按 ref 现算
                # （构造函数与存进去的那份逐字节相同，见 runtime-overview「轨迹摘要只有一个
                # 构造函数」）。实盘一个在跑任务 989 行 / 71.0 MB 里 60.4 MB（85%）是这份
                # 可重算的摘要，而其中 65 MB 落在永不再改写的终态行上——任何整任务详情读
                # （token 汇总 793.8 ms）都得连它一起扫。
                'parent_node_id': node.parent_node_id,
                'depth': int(node.depth or 0),
                'node_kind': str(node.node_kind or 'execution'),
                'status': node.status,
                'goal': str(node.goal or ''),
                'actual_request_ref': actual_request_ref,
                'prompt_cache_key_hash': prompt_cache_key_hash,
                'actual_request_hash': actual_request_hash,
                'actual_request_message_count': actual_request_message_count,
                'actual_tool_schema_hash': actual_tool_schema_hash,
                'latest_spawn_round_id': latest_spawn_round_id,
                'direct_child_results': direct_child_results,
                'spawn_review_rounds': spawn_review_rounds,
                'tool_file_changes': [item.model_dump(mode='json') for item in list(tool_file_changes or [])],
                'token_usage': node.token_usage.model_dump(mode='json'),
                'token_usage_by_model': [item.model_dump(mode='json') for item in list(node.token_usage_by_model or [])],
            },
        )

    def _projection_execution_trace(self, node: NodeRecord) -> dict[str, Any]:
        frame = self.read_runtime_frame_payload(node.task_id, node.node_id)
        live_tool_calls = [dict(item) for item in list((frame or {}).get('tool_calls') or []) if isinstance(item, dict)]
        tool_results = list(self._store.list_task_node_tool_results(node.task_id, node.node_id) or [])
        # 行内只留尾部条目：轨迹要全量轮次，走解析口把前缀拼回来再构造。
        return build_execution_trace(
            node.model_copy(update={'output': self.resolve_node_output_entries(node)}),
            tool_results=tool_results,
            live_tool_calls=live_tool_calls,
        )

    _TRACE_WRAPPING_HELPERS = frozenset({
        '_externalize_execution_trace',
        '_externalize_execution_trace_locked',
        '_task_projection_node_detail_record',
        '_sync_node_read_models_locked',
        '_sync_node_read_models',
    })

    @classmethod
    def _execution_trace_writer_lane(cls) -> str:
        """谁把整份轨迹落盘的——外置只该由状态转换与读时发起，越界的那几条要靠这个名字抓出来。"""
        frame = sys._getframe(1)
        while frame is not None and frame.f_code.co_name in cls._TRACE_WRAPPING_HELPERS:
            frame = frame.f_back
        return str(frame.f_code.co_name if frame is not None else 'unknown')

    def _externalize_execution_trace(self, node: NodeRecord, execution_trace: dict[str, Any]) -> str:
        lane = self._execution_trace_writer_lane()
        if lane not in self._trace_writer_lanes_seen:
            self._trace_writer_lanes_seen.add(lane)
            logger.info(f'execution trace externalized: new writer lane={lane}')
        with self._debug_track(f'log_service.externalize_execution_trace[from={lane}]'):
            return self._externalize_execution_trace_locked(node, execution_trace)

    def _externalize_execution_trace_locked(self, node: NodeRecord, execution_trace: dict[str, Any]) -> str:
        store = self._content_store
        if store is None:
            return ''
        # 磁盘治理（P0）应急写预算：低于紧急线时跳过 trace 全量落盘，
        # 返回 '' 让调用方回退摘要（slim）路径。
        artifact_store = getattr(store, '_artifact_store', None)
        if not has_emergency_disk_budget((getattr(artifact_store, '_artifact_dir', None) or Path('.'),)):
            return ''
        runtime = {'task_id': node.task_id, 'node_id': node.node_id}
        try:
            envelope = store.maybe_externalize_text(
                execution_trace,
                runtime=runtime,
                display_name=f'execution-trace:{node.node_id}',
                source_kind='task_execution_trace',
                mime_type='application/json',
                force=True,
            )
        except Exception:
            return ''
        if envelope is None:
            return ''
        return str(envelope.ref or '')

    _TRACE_EXTERNALIZE_MAX_ATTEMPTS = 3

    def _bump_trace_input_generation(self, task_id: str, node_id: str) -> None:
        key = (str(task_id or '').strip(), str(node_id or '').strip())
        with self._trace_externalize_guard:
            self._trace_input_generations[key] = int(self._trace_input_generations.get(key) or 0) + 1

    def _trace_input_generation(self, task_id: str, node_id: str) -> int:
        key = (str(task_id or '').strip(), str(node_id or '').strip())
        with self._trace_externalize_guard:
            return int(self._trace_input_generations.get(key) or 0)

    def _enqueue_execution_trace_externalize(self, task_id: str, node_id: str) -> None:
        """排一个 (task, node) 的轨迹落盘作业；队里同一个节点最多出现一次。

        后到的状态转换不重排队：作业开跑时按当时的节点行现读现算，回写前再比一次输入
        版本号，中间又变了就丢掉重算。
        """
        key = (str(task_id or '').strip(), str(node_id or '').strip())
        if not key[0] or not key[1]:
            return
        with self._trace_externalize_guard:
            if key in self._trace_externalize_pending:
                return
            self._trace_externalize_pending.add(key)
            self._trace_externalize_idle.clear()
        thread = self._trace_externalize_thread
        if thread is None or not thread.is_alive():
            thread = threading.Thread(
                target=self._execution_trace_externalize_loop,
                name='execution-trace-externalize',
                daemon=True,
            )
            self._trace_externalize_thread = thread
            thread.start()
        self._trace_externalize_queue.put(key)

    def _execution_trace_externalize_loop(self) -> None:
        while True:
            key = self._trace_externalize_queue.get()
            if key is None:
                return
            try:
                with self._debug_track('log_service.execution_trace_externalize_job'):
                    self._run_execution_trace_externalize_job(key[0], key[1])
            except Exception:
                logger.warning('execution trace externalize job failed: task={} node={}', key[0], key[1], exc_info=True)
            finally:
                with self._trace_externalize_guard:
                    self._trace_externalize_pending.discard(key)
                    if not self._trace_externalize_pending:
                        self._trace_externalize_idle.set()

    def _run_execution_trace_externalize_job(self, task_id: str, node_id: str) -> None:
        """重算整份轨迹、外置落盘，再把 ref 回写进明细行。

        回写前必须在任务锁内比一次输入版本号：作业读节点到落盘之间状态又变过，那份
        artifact 就已经过期，留着旧 ref 等于让 `full` 详情读到过期轨迹。
        """
        for _attempt in range(self._TRACE_EXTERNALIZE_MAX_ATTEMPTS):
            generation = self._trace_input_generation(task_id, node_id)
            node = self._store.get_node(node_id)
            if node is None or str(node.task_id or '').strip() != task_id:
                return
            execution_trace = self._projection_execution_trace(node)
            ref = self._externalize_execution_trace(node, execution_trace)
            if not ref:
                # 落盘失败或磁盘低于应急线：ref 保持空，读方按需重建（既有契约）。
                return
            with self._task_lock(task_id):
                if self._trace_input_generation(task_id, node_id) != generation:
                    continue
                self._store.set_task_node_detail_execution_trace_ref(node_id, ref)
                return
        logger.warning(
            'execution trace externalize kept a stale ref off the row: task={} node={} attempts={}',
            task_id,
            node_id,
            self._TRACE_EXTERNALIZE_MAX_ATTEMPTS,
        )

    def flush_execution_trace_externalize(self, timeout: float = 30.0) -> bool:
        """等后台轨迹作业排空（关停与测试用）。返回是否在超时前排空。"""
        return bool(self._trace_externalize_idle.wait(timeout=max(0.0, float(timeout or 0.0))))

    @staticmethod
    def _spawn_review_rounds_payload(node: NodeRecord) -> list[dict[str, Any]]:
        operations = (node.metadata or {}).get('spawn_operations') if isinstance(node.metadata, dict) else {}
        if not isinstance(operations, dict):
            return []
        rounds: list[dict[str, Any]] = []
        for index, (round_id, operation) in enumerate(operations.items(), start=1):
            if not isinstance(operation, dict):
                continue
            review = dict(operation.get('spawn_review') or {}) if isinstance(operation.get('spawn_review'), dict) else {}
            entries = [dict(item) for item in list(operation.get('entries') or []) if isinstance(item, dict)]
            # 评审车道已删：轮次不再靠评审字段入选，只要这一轮物化过候选就投影。
            # 存量轮次里的 spawn_review 与 entry 评审字段照旧读出来，历史记录不丢。
            if not entries and not review:
                continue
            rounds.append(
                {
                    'round_id': str(round_id or '').strip() or f'round:{index}',
                    'round_index': index,
                    'reviewed_at': str(
                        review.get('reviewed_at')
                        or operation.get('created_at')
                        or next((item.get('started_at') for item in entries if str(item.get('started_at') or '').strip()), '')
                        or str(node.updated_at or '')
                    ),
                    'requested_specs': [
                        dict(item)
                        for item in list(review.get('requested_specs') or operation.get('specs') or [])
                        if isinstance(item, dict)
                    ],
                    'allowed_indexes': [
                        int(item)
                        for item in list(review.get('allowed_indexes') or [])
                        if isinstance(item, int) or (isinstance(item, str) and str(item).strip().isdigit())
                    ],
                    'blocked_specs': [
                        {
                            'index': int(item.get('index') or 0),
                            'reason': str(item.get('reason') or ''),
                            'suggestion': str(item.get('suggestion') or ''),
                        }
                        for item in list(review.get('blocked_specs') or [])
                        if isinstance(item, dict)
                    ],
                    'error_text': str(review.get('error_text') or ''),
                    'review_outcome': str(review.get('review_outcome') or 'verdict'),
                    'review_attempts': int(review.get('review_attempts') or 0),
                    'review_request_chars': int(review.get('review_request_chars') or 0),
                    'entries': [
                        {
                            'index': int(item.get('index') or 0),
                            'goal': str(item.get('goal') or ''),
                            'review_decision': str(item.get('review_decision') or ''),
                            'blocked_reason': str(item.get('blocked_reason') or ''),
                            'blocked_suggestion': str(item.get('blocked_suggestion') or ''),
                            'synthetic_result_summary': str(item.get('synthetic_result_summary') or ''),
                            # 没有子节点的候选只能靠这三档之一说清"为什么没派生"：评审否决在
                            # blocked_reason，创建闸门在 creation_reject_reason，物化/运行失败在
                            # runtime_error_text。少传一档，轮次里就只剩一句"无派生节点"。
                            'runtime_error_text': str(item.get('runtime_error_text') or ''),
                            'creation_gate': str(item.get('creation_gate') or ''),
                            'creation_reject_reason': str(item.get('creation_reject_reason') or ''),
                            'child_node_id': str(item.get('child_node_id') or ''),
                            'acceptance_node_id': str(item.get('acceptance_node_id') or ''),
                        }
                        for item in entries
                    ],
                }
            )
        return rounds

    def _latest_direct_child_results_payload(self, node: NodeRecord) -> tuple[str, list[dict[str, Any]]]:
        operations = (node.metadata or {}).get('spawn_operations') if isinstance(node.metadata, dict) else {}
        if not isinstance(operations, dict):
            return '', []
        latest_round_id = ''
        latest_entries: list[dict[str, Any]] = []
        for index, (round_id, operation) in enumerate(operations.items(), start=1):
            if not isinstance(operation, dict):
                continue
            latest_round_id = str(round_id or '').strip() or f'round:{index}'
            latest_entries = [dict(item) for item in list(operation.get('entries') or []) if isinstance(item, dict)]
        if not latest_entries:
            return '', []
        results: list[dict[str, Any]] = []
        for item in latest_entries:
            child_node_id = str(item.get('child_node_id') or '').strip()
            acceptance_node_id = str(item.get('acceptance_node_id') or '').strip()
            child = self.ensure_node_output_externalized(node.task_id, child_node_id) if child_node_id else None
            if child is not None:
                child = self.ensure_node_result_payload_externalized(node.task_id, child.node_id) or child
            acceptance = self.ensure_node_output_externalized(node.task_id, acceptance_node_id) if acceptance_node_id else None
            if acceptance is not None:
                acceptance = self.ensure_node_result_payload_externalized(node.task_id, acceptance.node_id) or acceptance
            review_decision = str(item.get('review_decision') or '')
            runtime_error_text = str(item.get('runtime_error_text') or '').strip()
            failure_info: dict[str, Any] = {}
            check_result = ''
            node_output_summary = str(item.get('synthetic_result_summary') or '')
            node_output_ref = ''

            if review_decision == 'blocked':
                check_result = '派生已被拦截'
            elif runtime_error_text:
                check_result = runtime_error_text
                failure_info = {
                    'source': 'runtime',
                    'summary': runtime_error_text,
                    'delivery_status': 'blocked',
                    'blocking_reason': runtime_error_text,
                    'remaining_work': [],
                }
            elif acceptance is not None:
                check_result = str(acceptance.final_output or acceptance.failure_reason or '').strip()
                if child is not None:
                    node_output_summary = str(child.final_output or child.failure_reason or '').strip()
                    node_output_ref = str(child.final_output_ref or '').strip()
                if str(acceptance.status or '').strip().lower() != 'success':
                    failure_info = {
                        'source': 'acceptance',
                        'summary': str(acceptance.final_output or acceptance.failure_reason or '').strip(),
                        'delivery_status': 'blocked' if str(acceptance.failure_reason or '').strip() else 'final',
                        'blocking_reason': str(acceptance.failure_reason or '').strip(),
                        'remaining_work': [],
                    }
            elif child is not None:
                check_result = str(child.check_result or '未检验')
                node_output_summary = str(child.final_output or child.failure_reason or '').strip()
                node_output_ref = str(child.final_output_ref or ((child.metadata or {}).get('result_payload_ref') or '')).strip()
                if str(child.status or '').strip().lower() != 'success':
                    failure_info = {
                        'source': 'execution',
                        'summary': str(child.final_output or child.failure_reason or '').strip(),
                        'delivery_status': 'blocked' if str(child.failure_reason or '').strip() else 'final',
                        'blocking_reason': str(child.failure_reason or '').strip(),
                        'remaining_work': [],
                    }
            results.append(
                {
                    'index': int(item.get('index') or 0),
                    'goal': str(item.get('goal') or ''),
                    'status': str(item.get('status') or ''),
                    'started_at': str(item.get('started_at') or ''),
                    'finished_at': str(item.get('finished_at') or ''),
                    'requires_acceptance': bool(item.get('requires_acceptance')),
                    'child_node_id': str(item.get('child_node_id') or ''),
                    'acceptance_node_id': str(item.get('acceptance_node_id') or ''),
                    'check_status': str(item.get('check_status') or ''),
                    'review_decision': review_decision,
                    'blocked_reason': str(item.get('blocked_reason') or ''),
                    'blocked_suggestion': str(item.get('blocked_suggestion') or ''),
                    'check_result': check_result,
                    'node_output_summary': node_output_summary,
                    'node_output_ref': node_output_ref,
                    'failure_info': failure_info,
                }
            )
        return latest_round_id, results

    def _note_frame_bodyless_write(
        self,
        *,
        task_id: str,
        node_id: str,
        messages_ref: str,
        messages_count: int,
    ) -> None:
        """不带正文的写帧：行为按设计（保留原指针），读数按 (task, node, ref) 只报第一次。

        轻读改写是 `update_frame` 的既定形状（正文在 ref 指向的 artifact 里），逐次提警会把
        一次正常回合刷成上万行，反而把同一段里真正的故障行埋掉。
        """
        self._frame_bodyless_partial_writes += 1
        key = f'{task_id}|{node_id}|{messages_ref}'
        if key in self._frame_bodyless_write_keys:
            return
        if len(self._frame_bodyless_write_keys) >= _FRAME_BODYLESS_WRITE_KEYS_MAX:
            self._frame_bodyless_write_keys.pop(next(iter(self._frame_bodyless_write_keys)), None)
        self._frame_bodyless_write_keys[key] = None
        logger.warning(
            'runtime frame write carries no messages; keeping existing messages_ref: '
            'task={} node={} ref={} messages_count={} bodyless_writes_total={}',
            task_id,
            node_id,
            messages_ref,
            messages_count,
            self._frame_bodyless_partial_writes,
        )

    def _runtime_frame_record(self, *, task: TaskRecord, frame: dict[str, Any]) -> TaskProjectionRuntimeFrameRecord:
        payload = dict(frame or {})
        node_id = str(payload.get('node_id') or '').strip()
        messages = [dict(item) for item in list(payload.get('messages') or []) if isinstance(item, dict)]
        carried_messages_ref = str(payload.get('messages_ref') or '').strip()
        callable_tool_snapshots = self._append_callable_tool_snapshot(
            existing_snapshots=payload.get('callable_tool_snapshots') or [],
            frame=payload,
            messages=messages,
        )
        payload['callable_tool_snapshots'] = callable_tool_snapshots
        contract_visible_skill_ids = [
            str(item or '').strip()
            for item in list(payload.get('contract_visible_skill_ids') or [])
            if str(item or '').strip()
        ]
        payload['contract_visible_skill_ids'] = contract_visible_skill_ids
        skill_visibility_diagnostics = self._sanitize_skill_visibility_diagnostics(
            payload.get('skill_visibility_diagnostics') or {}
        )
        payload['skill_visibility_diagnostics'] = skill_visibility_diagnostics
        has_skill_visibility_diagnostics = bool(
            list(skill_visibility_diagnostics.get('registry_skill_ids') or [])
            or list(skill_visibility_diagnostics.get('entries') or [])
        )
        # 帧正文外置在 messages_ref 指向的 artifact 里。读-改-写回路（启动恢复、
        # update_frame、replace_runtime_frames）在 ref 解析失败时拿到的是空 messages，
        # 无条件重写会把指针换成一份空正文、旧历史永久丢失且不留任何痕迹。
        # 只有真正携带正文的写才允许换指针：空写入保留原 ref。
        if not messages and carried_messages_ref:
            self._note_frame_bodyless_write(
                task_id=task.task_id,
                node_id=node_id,
                messages_ref=carried_messages_ref,
                messages_count=int(payload.get('messages_count') or 0),
            )
        elif messages or callable_tool_snapshots or contract_visible_skill_ids or has_skill_visibility_diagnostics:
            serialized = json.dumps(
                {
                    'messages': messages,
                    'callable_tool_snapshots': callable_tool_snapshots,
                    'contract_visible_skill_ids': contract_visible_skill_ids,
                    'skill_visibility_diagnostics': skill_visibility_diagnostics,
                },
                ensure_ascii=False,
                indent=2,
            )
            summarized = self._guard_bookkeeping_write(
                lambda: self._summarize_content(
                    serialized,
                    task_id=task.task_id,
                    node_id=node_id,
                    display_name=f'runtime-frame-messages:{node_id}',
                    source_kind='task_runtime_messages',
                    force=True,
                ),
                task_id=task.task_id,
                node_id=node_id,
                source_kind='task_runtime_messages',
            )
            if summarized is not None and summarized[1]:
                payload['messages_ref'] = summarized[1]
                payload['messages_count'] = len(messages)
        payload.pop('messages', None)
        next_frame = {
            **self._default_frame(node_id=node_id, depth=int(payload.get('depth') or 0), node_kind=str(payload.get('node_kind') or 'execution'), phase=str(payload.get('phase') or '')),
            **payload,
        }
        # 预置契约读数是「节点建出来时定一次」的量：写帧的那些跳（react_loop 每次 upsert_frame）
        # 根本不带它，而本函数按枚举键清洗会把没带的补成空列表，于是首跳之后帧里就把它抹平了。
        # 库里对 `messages_ref` 用的是同一条意规则——写方没带就不换。这里按「空 ⇒ 继承存量」处理：
        # 一个节点要么全程同一份读数，要么一直是空，不存在需要把非空清回空的写。
        if not next_frame.get('seeded_contracts') and not next_frame.get('seeded_dropped'):
            try:
                existing = self._store.get_task_runtime_frame(task.task_id, node_id)
            except Exception:
                existing = None
            existing_payload = dict((getattr(existing, 'payload', None) or {}) if existing is not None else {})
            for carried_key in ('seeded_contracts', 'seeded_dropped'):
                carried = [
                    dict(item)
                    for item in list(existing_payload.get(carried_key) or [])
                    if isinstance(item, dict)
                ]
                if carried:
                    next_frame[carried_key] = carried
        runnable = bool(
            str(next_frame.get('phase') or '') in {'before_model', 'waiting_tool_results', 'after_model', 'message_distribution'}
            or self._frame_has_active_tools(next_frame)
        )
        waiting = bool(
            str(next_frame.get('phase') or '') in {'waiting_children', 'waiting_acceptance'}
            or self._frame_has_active_children(next_frame)
        )
        return TaskProjectionRuntimeFrameRecord(
            task_id=task.task_id,
            node_id=node_id,
            depth=int(next_frame.get('depth') or 0),
            node_kind=str(next_frame.get('node_kind') or 'execution'),
            phase=str(next_frame.get('phase') or ''),
            active=bool(node_id),
            runnable=runnable,
            waiting=waiting,
            updated_at=now_iso(),
            payload={
                'node_id': node_id,
                'depth': int(next_frame.get('depth') or 0),
                'node_kind': str(next_frame.get('node_kind') or 'execution'),
                'phase': str(next_frame.get('phase') or ''),
                'await_marker': str(next_frame.get('await_marker') or ''),
                'await_started_at': str(next_frame.get('await_started_at') or ''),
                'model_retry_status': self._sanitize_model_retry_status(
                    next_frame.get('model_retry_status')
                ),
                'active_round_id': str(next_frame.get('active_round_id') or ''),
                'active_round_tool_call_ids': [
                    str(item or '').strip()
                    for item in list(next_frame.get('active_round_tool_call_ids') or [])
                    if str(item or '').strip()
                ],
                'active_round_started_at': str(next_frame.get('active_round_started_at') or ''),
                'acceptance_tail_built_at': str(next_frame.get('acceptance_tail_built_at') or ''),
                'pending_tool_calls': [dict(item) for item in list(next_frame.get('pending_tool_calls') or []) if isinstance(item, dict)],
                'pending_child_specs': [dict(item) for item in list(next_frame.get('pending_child_specs') or []) if isinstance(item, dict)],
                'partial_child_results': [dict(item) for item in list(next_frame.get('partial_child_results') or []) if isinstance(item, dict)],
                'tool_calls': [dict(item) for item in list(next_frame.get('tool_calls') or []) if isinstance(item, dict)],
                'child_pipelines': [dict(item) for item in list(next_frame.get('child_pipelines') or []) if isinstance(item, dict)],
                'seeded_contracts': [
                    dict(item) for item in list(next_frame.get('seeded_contracts') or []) if isinstance(item, dict)
                ],
                'seeded_dropped': [
                    dict(item) for item in list(next_frame.get('seeded_dropped') or []) if isinstance(item, dict)
                ],
                'callable_tool_snapshots': self._sanitize_callable_tool_snapshots(next_frame.get('callable_tool_snapshots') or []),
                'visible_skills': [
                    {
                        'skill_id': str(item.get('skill_id') or '').strip(),
                        'display_name': str(item.get('display_name') or '').strip(),
                        'description': str(item.get('description') or '').strip(),
                    }
                    for item in list(next_frame.get('visible_skills') or [])
                    if isinstance(item, dict) and str(item.get('skill_id') or '').strip()
                ],
                'callable_tool_names': [
                    str(item or '').strip()
                    for item in list(next_frame.get('callable_tool_names') or [])
                    if str(item or '').strip()
                ],
                'candidate_tool_names': [
                    str(item or '').strip()
                    for item in list(next_frame.get('candidate_tool_names') or [])
                    if str(item or '').strip()
                ],
                'candidate_tool_items': [
                    {
                        'tool_id': str(item.get('tool_id') or '').strip(),
                        'description': str(item.get('description') or '').strip(),
                    }
                    for item in list(next_frame.get('candidate_tool_items') or [])
                    if isinstance(item, dict) and str(item.get('tool_id') or '').strip()
                ],
                'selected_skill_ids': [
                    str(item or '').strip()
                    for item in list(next_frame.get('selected_skill_ids') or [])
                    if str(item or '').strip()
                ],
                'candidate_skill_ids': [
                    str(item or '').strip()
                    for item in list(next_frame.get('candidate_skill_ids') or [])
                    if str(item or '').strip()
                ],
                'candidate_skill_items': [
                    {
                        'skill_id': str(item.get('skill_id') or '').strip(),
                        'description': str(item.get('description') or '').strip(),
                    }
                    for item in list(next_frame.get('candidate_skill_items') or [])
                    if isinstance(item, dict) and str(item.get('skill_id') or '').strip()
                ],
                'contract_visible_skill_ids': [
                    str(item or '').strip()
                    for item in list(next_frame.get('contract_visible_skill_ids') or [])
                    if str(item or '').strip()
                ],
                'skill_visibility_diagnostics': self._sanitize_skill_visibility_diagnostics(
                    next_frame.get('skill_visibility_diagnostics') or {}
                ),
                'rbac_visible_tool_names': [
                    str(item or '').strip()
                    for item in list(next_frame.get('rbac_visible_tool_names') or [])
                    if str(item or '').strip()
                ],
                'rbac_visible_skill_ids': [
                    str(item or '').strip()
                    for item in list(next_frame.get('rbac_visible_skill_ids') or [])
                    if str(item or '').strip()
                ],
                'model_visible_tool_names': [
                    str(item or '').strip()
                    for item in list(next_frame.get('model_visible_tool_names') or [])
                    if str(item or '').strip()
                ],
                'provider_tool_names': [
                    str(item or '').strip()
                    for item in list(next_frame.get('provider_tool_names') or [])
                    if str(item or '').strip()
                ],
                'lightweight_tool_ids': [
                    str(item or '').strip()
                    for item in list(next_frame.get('lightweight_tool_ids') or [])
                    if str(item or '').strip()
                ],
                'model_visible_tool_selection_trace': dict(next_frame.get('model_visible_tool_selection_trace') or {}),
                'exec_runtime_policy': (
                    dict(next_frame.get('exec_runtime_policy') or {})
                    if isinstance(next_frame.get('exec_runtime_policy'), dict)
                    else {}
                ),
                'actual_request_ref': str(next_frame.get('actual_request_ref') or '').strip(),
                'prompt_cache_key_hash': str(next_frame.get('prompt_cache_key_hash') or '').strip(),
                'actual_request_hash': str(next_frame.get('actual_request_hash') or '').strip(),
                'actual_request_message_count': int(next_frame.get('actual_request_message_count') or 0),
                'actual_tool_schema_hash': str(next_frame.get('actual_tool_schema_hash') or '').strip(),
                'token_preflight_diagnostics': (
                    dict(next_frame.get('token_preflight_diagnostics') or {})
                    if isinstance(next_frame.get('token_preflight_diagnostics'), dict)
                    else {}
                ),
                'history_shrink_reason': str(next_frame.get('history_shrink_reason') or '').strip(),
                'last_error': str(next_frame.get('last_error') or ''),
                'messages_ref': str(next_frame.get('messages_ref') or ''),
                'messages_count': int(next_frame.get('messages_count') or 0),
            },
        )

    @staticmethod
    def _runtime_frame_record_fingerprint(record: TaskProjectionRuntimeFrameRecord) -> str:
        payload = dict(record.payload or {})
        normalized = {
            'task_id': str(record.task_id or '').strip(),
            'node_id': str(record.node_id or '').strip(),
            'depth': int(record.depth or 0),
            'node_kind': str(record.node_kind or '').strip(),
            'phase': str(record.phase or '').strip(),
            'active': bool(record.active),
            'runnable': bool(record.runnable),
            'waiting': bool(record.waiting),
            'payload': payload,
        }
        return json.dumps(normalized, ensure_ascii=False, sort_keys=True)

    def _hydrate_runtime_frame_record(
        self,
        record: TaskProjectionRuntimeFrameRecord,
        *,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        """`include_messages=False` 时不碰 `messages_ref` 指向的会话历史。

        正文解析（读盘 + 解码 + `json.loads` + 建导航索引）是这条链最贵的一段：负载窗口
        py-spy 里 `_resolve_content_ref` 一层就占 hydration 总开销的四分之三。只读帧内
        状态（工具调用、指针本身）的读点都该传 False——指针与计数是写帧时就在
        payload 里的字段，解析正文不会改变它们。
        """
        payload = dict(record.payload or {})
        messages: list[dict[str, Any]] = []
        callable_tool_snapshots: list[dict[str, Any]] = self._sanitize_callable_tool_snapshots(payload.get('callable_tool_snapshots') or [])
        contract_visible_skill_ids = [
            str(item or '').strip()
            for item in list(payload.get('contract_visible_skill_ids') or [])
            if str(item or '').strip()
        ]
        skill_visibility_diagnostics = self._sanitize_skill_visibility_diagnostics(
            payload.get('skill_visibility_diagnostics') or {}
        )
        ref = str(payload.get('messages_ref') or '').strip()
        stored_messages_count = int(payload.get('messages_count') or 0)
        if ref and include_messages:
            text = self._resolve_content_ref(ref)
            if text:
                try:
                    parsed = json.loads(text)
                except Exception:
                    parsed = []
                if isinstance(parsed, list):
                    messages = [item for item in parsed if isinstance(item, dict)]
                elif isinstance(parsed, dict):
                    messages = [dict(item) for item in list(parsed.get('messages') or []) if isinstance(item, dict)]
                    callable_tool_snapshots = self._sanitize_callable_tool_snapshots(
                        parsed.get('callable_tool_snapshots') or callable_tool_snapshots
                    )
                    if not contract_visible_skill_ids:
                        contract_visible_skill_ids = [
                            str(item or '').strip()
                            for item in list(parsed.get('contract_visible_skill_ids') or [])
                            if str(item or '').strip()
                        ]
                    if not skill_visibility_diagnostics:
                        skill_visibility_diagnostics = self._sanitize_skill_visibility_diagnostics(
                            parsed.get('skill_visibility_diagnostics') or {}
                        )
            if not messages:
                # 指针在、正文取不到：区分"确实没有历史"与"历史读不出来"。前者 ref 为空，
                # 后者走到这里——后续写帧时必须保留原 ref，见 _runtime_frame_record。
                logger.warning(
                    'runtime frame messages_ref resolved to no messages: task={} node={} ref={}',
                    record.task_id,
                    record.node_id,
                    ref,
                )
        return {
            'node_id': record.node_id,
            'depth': int(record.depth or 0),
            'node_kind': str(record.node_kind or 'execution'),
            'phase': str(record.phase or ''),
            'stale': frame_is_stale(record.updated_at),
            'await_marker': str(payload.get('await_marker') or ''),
            'await_started_at': str(payload.get('await_started_at') or ''),
            'model_retry_status': self._sanitize_model_retry_status(
                payload.get('model_retry_status')
            ),
            'active_round_id': str(payload.get('active_round_id') or ''),
            'active_round_tool_call_ids': [
                str(item or '').strip()
                for item in list(payload.get('active_round_tool_call_ids') or [])
                if str(item or '').strip()
            ],
            'active_round_started_at': str(payload.get('active_round_started_at') or ''),
            'messages': messages,
            # ref/count 必须随帧一起带回：读-改-写回路只有拿到原指针才不会把历史写没。
            'messages_ref': ref,
            'messages_count': len(messages) if messages else stored_messages_count,
            'acceptance_tail_built_at': str(payload.get('acceptance_tail_built_at') or ''),
            'pending_tool_calls': [dict(item) for item in list(payload.get('pending_tool_calls') or []) if isinstance(item, dict)],
            'pending_child_specs': [dict(item) for item in list(payload.get('pending_child_specs') or []) if isinstance(item, dict)],
            'partial_child_results': [dict(item) for item in list(payload.get('partial_child_results') or []) if isinstance(item, dict)],
            'tool_calls': [dict(item) for item in list(payload.get('tool_calls') or []) if isinstance(item, dict)],
            'child_pipelines': [dict(item) for item in list(payload.get('child_pipelines') or []) if isinstance(item, dict)],
            # 帧字段按枚举过沙，四处读点各建一份字典：漏一处就等于把这两份读数删掉。
            'seeded_contracts': [
                dict(item) for item in list(payload.get('seeded_contracts') or []) if isinstance(item, dict)
            ],
            'seeded_dropped': [
                dict(item) for item in list(payload.get('seeded_dropped') or []) if isinstance(item, dict)
            ],
            'callable_tool_snapshots': callable_tool_snapshots,
            'visible_skills': [
                {
                    'skill_id': str(item.get('skill_id') or '').strip(),
                    'display_name': str(item.get('display_name') or '').strip(),
                    'description': str(item.get('description') or '').strip(),
                }
                for item in list(payload.get('visible_skills') or [])
                if isinstance(item, dict) and str(item.get('skill_id') or '').strip()
            ],
            'callable_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('callable_tool_names') or [])
                if str(item or '').strip()
            ],
            'candidate_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('candidate_tool_names') or [])
                if str(item or '').strip()
            ],
            'candidate_tool_items': [
                {
                    'tool_id': str(item.get('tool_id') or '').strip(),
                    'description': str(item.get('description') or '').strip(),
                }
                for item in list(payload.get('candidate_tool_items') or [])
                if isinstance(item, dict) and str(item.get('tool_id') or '').strip()
            ],
            'selected_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('selected_skill_ids') or [])
                if str(item or '').strip()
            ],
            'candidate_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('candidate_skill_ids') or [])
                if str(item or '').strip()
            ],
            'candidate_skill_items': [
                {
                    'skill_id': str(item.get('skill_id') or '').strip(),
                    'description': str(item.get('description') or '').strip(),
                }
                for item in list(payload.get('candidate_skill_items') or [])
                if isinstance(item, dict) and str(item.get('skill_id') or '').strip()
            ],
            'contract_visible_skill_ids': list(contract_visible_skill_ids),
            'skill_visibility_diagnostics': skill_visibility_diagnostics,
            'rbac_visible_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('rbac_visible_tool_names') or [])
                if str(item or '').strip()
            ],
            'rbac_visible_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('rbac_visible_skill_ids') or [])
                if str(item or '').strip()
            ],
            'model_visible_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('model_visible_tool_names') or [])
                if str(item or '').strip()
            ],
            'provider_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('provider_tool_names') or [])
                if str(item or '').strip()
            ],
            'lightweight_tool_ids': [
                str(item or '').strip()
                for item in list(payload.get('lightweight_tool_ids') or [])
                if str(item or '').strip()
            ],
            'model_visible_tool_selection_trace': dict(payload.get('model_visible_tool_selection_trace') or {}),
            'exec_runtime_policy': (
                dict(payload.get('exec_runtime_policy') or {})
                if isinstance(payload.get('exec_runtime_policy'), dict)
                else {}
            ),
            'actual_request_ref': str(payload.get('actual_request_ref') or '').strip(),
            'prompt_cache_key_hash': str(payload.get('prompt_cache_key_hash') or '').strip(),
            'actual_request_hash': str(payload.get('actual_request_hash') or '').strip(),
            'actual_request_message_count': int(payload.get('actual_request_message_count') or 0),
            'actual_tool_schema_hash': str(payload.get('actual_tool_schema_hash') or '').strip(),
            'request_seed_source': str(payload.get('request_seed_source') or '').strip(),
            'request_seed_message_count': int(payload.get('request_seed_message_count') or 0),
            'token_preflight_diagnostics': (
                dict(payload.get('token_preflight_diagnostics') or {})
                if isinstance(payload.get('token_preflight_diagnostics'), dict)
                else {}
            ),
            'history_shrink_reason': str(payload.get('history_shrink_reason') or '').strip(),
            'last_error': str(payload.get('last_error') or ''),
        }

    def _resolve_content_ref(self, ref: str) -> str:
        store = self._content_store
        resolver = getattr(store, '_resolve', None) if store is not None else None
        if not callable(resolver):
            return ''
        try:
            text, _handle = resolver(ref=ref, path=None)
        except Exception:
            return ''
        return str(text or '')

    def resolve_content_ref(self, ref: str) -> str:
        return self._resolve_content_ref(ref)

    def _task_summary_fingerprint(self, task: TaskRecord, *, standby: bool = False, last_run_at: str = '') -> str:
        payload = self._task_summary_payload(task, standby=standby, last_run_at=last_run_at)
        visible = {
            'title': str(payload.get('title') or ''),
            'brief': str(payload.get('brief') or ''),
            'status': str(payload.get('status') or ''),
            'is_unread': bool(payload.get('is_unread')),
            'is_paused': bool(payload.get('is_paused')),
            'standby': bool(payload.get('standby')),
            # 载荷里印出去的读数必须进指纹，否则"无变化"早退会把新的最近运行时间吞掉。
            'last_run_at': str(payload.get('last_run_at') or ''),
            'max_depth': int(payload.get('max_depth') or 0),
            'token_usage': {
                'input_tokens': int(((payload.get('token_usage') or {}).get('input_tokens') or 0)),
                'output_tokens': int(((payload.get('token_usage') or {}).get('output_tokens') or 0)),
                'cache_hit_tokens': int(((payload.get('token_usage') or {}).get('cache_hit_tokens') or 0)),
            },
        }
        return json.dumps(visible, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _summary_dispatch_immediate(*, task: TaskRecord, previous_task: TaskRecord | None = None) -> bool:
        if previous_task is None:
            return True
        for key in ('status', 'is_unread', 'is_paused'):
            if getattr(previous_task, key, None) != getattr(task, key, None):
                return True
        return False

    def _touch_task_summary_locked(
        self,
        *,
        task: TaskRecord,
        mark_unread: bool,
        updated_at: str,
    ) -> TaskRecord:
        next_task = task.model_copy(
            update={
                'is_unread': True if mark_unread else task.is_unread,
                'updated_at': str(updated_at or now_iso()),
            }
        )
        self._store.upsert_task(next_task)
        self._publish_task_summary_patch_locked(task=next_task, previous_task=task)
        return next_task

    def _publish_task_summary_patch_locked(self, *, task: TaskRecord, previous_task: TaskRecord | None = None) -> bool:
        standby = self._task_standby_for_summary(task)
        runtime_meta = dict(self._store.get_task_runtime_meta(task.task_id) or self._default_runtime_meta())
        last_run_at = (
            self.task_last_run_for_display(task.task_id, fallback_at=task.created_at, runtime_meta=runtime_meta)
            if standby else ''
        )
        payload_task = self._task_summary_payload(
            task,
            disk_usage_bytes=self._safe_task_disk_usage(task.task_id),
            node_count=self._safe_task_node_count(task.task_id),
            standby=standby,
            last_run_at=last_run_at,
        )
        fingerprint = self._task_summary_fingerprint(task, standby=standby, last_run_at=last_run_at)
        previous_fingerprint = str(runtime_meta.get('summary_fingerprint') or '').strip()
        if previous_fingerprint and previous_fingerprint == fingerprint:
            self._report_summary_metric('task_summary_skip_unchanged_count')
            return False
        runtime_meta['summary_fingerprint'] = fingerprint
        runtime_meta['summary_last_published_at'] = now_iso()
        runtime_meta['updated_at'] = now_iso()
        self._store.upsert_task_runtime_meta(
            task_id=task.task_id,
            updated_at=str(runtime_meta.get('updated_at') or now_iso()),
            payload=runtime_meta,
        )
        payload = {'task': payload_task}
        self._dispatch_live_event_locked(
            task=task,
            event_type='task.summary.patch',
            data=payload,
            dispatch_immediate=self._summary_dispatch_immediate(task=task, previous_task=previous_task),
        )
        return True

    def _node_pending_notice_badge_count(self, *, task_id: str, node: NodeRecord) -> int:
        """树上未读徽标：待处理根通知 + 子节点转上来的 delivered 行。

        与 tree-snapshot 的 pending_notice_count 同口径（转述族与非消息档不抬
        徽标：定时唤醒、后台进程退出、后台工具作业终态在节点详情的消息列表里
        既不列行也不计数，徽标必须同口径，否则会出现点开看不见的读数）。
        `(task_id, node_id)` 索引下每条 node.patch 只读本节点自己的少量通知行。
        """
        pending_root = len(
            normalize_pending_append_notice_records(
                (node.metadata or {}).get(PENDING_APPEND_NOTICE_RECORDS_KEY)
            )
        )
        delivered = 0
        for item in list(self._store.list_task_node_notifications(task_id, node.node_id) or []):
            if str(item.status or '').strip() != 'delivered':
                continue
            if is_system_relay_notice(item):
                continue
            if notification_mirrored_from(item) or notification_is_acceptance_handoff(item):
                continue
            # 打回裁决（acceptance_verdict）改由「验收结果」区陈列，消息列表与角标同口径不算。
            if notification_is_acceptance_verdict(item):
                continue
            # 等待图兜底通知只解释"为什么被叫醒"，节点详情不列行，角标同口径不算。
            if notification_is_wait_graph_notice(item):
                continue
            if str(getattr(item, 'kind', '') or '').strip() in NON_MESSAGE_KINDS:
                continue
            delivered += 1
        return pending_root + delivered

    def _publish_task_node_patch_locked(self, *, task: TaskRecord, node: NodeRecord) -> None:
        projected = self._store.get_task_node(node.node_id)
        payload = {
            'node': {
                'node_id': node.node_id,
                'parent_node_id': node.parent_node_id,
                'depth': int(node.depth or 0),
                'node_kind': str(node.node_kind or 'execution'),
                'status': str(node.status or 'in_progress'),
                'title': str(node.goal or node.node_id),
                'updated_at': str(node.updated_at or ''),
                'final_output': str(node.final_output or ''),
                'final_output_ref': str(node.final_output_ref or ''),
                'failure_reason': str(node.failure_reason or ''),
                'check_result': str(node.check_result or ''),
                'is_paused': bool(node.is_paused),
                'pause_requested': bool(node.pause_requested),
                'pause_reason': str(node.pause_reason or ''),
                'pause_remark': str((self._store.get_task_node_pause(node.node_id).remark if self._store.get_task_node_pause(node.node_id) is not None else '') or ''),
                'continuous': bool((node.metadata or {}).get(CONTINUOUS_METADATA_KEY)),
                'wait_external': bool((node.metadata or {}).get(NODE_WAIT_EXTERNAL_KEY)),
                'children_fingerprint': str(
                    getattr(projected, 'children_fingerprint', '')
                    or ((getattr(projected, 'payload', None) or {}).get('children_fingerprint') if projected is not None else '')
                    or ''
                ),
                # 徽标数字随状态帧一起下发：消息投递/消费/并入后，树上的未读数
                # 不必等下一次整树快照。
                'pending_notice_count': self._node_pending_notice_badge_count(
                    task_id=task.task_id,
                    node=node,
                ),
            }
        }
        self._dispatch_live_event_locked(task=task, event_type='task.node.patch', data=payload)

    def _publish_task_token_patch_locked(self, *, task: TaskRecord) -> None:
        payload = {
            'task_id': task.task_id,
            'updated_at': str(task.updated_at or ''),
            'token_usage': task.token_usage.model_dump(mode='json'),
        }
        self._dispatch_live_event_locked(task=task, event_type='task.token.patch', data=payload)

    def _publish_task_live_patch_locked(
        self,
        *,
        task: TaskRecord,
        frame: TaskProjectionRuntimeFrameRecord | None = None,
        removed_node_id: str = '',
        counts_only: bool = False,
    ) -> None:
        payload = {
            'task_id': task.task_id,
            # counts_only＝增量档：摘要里不带 frames 数组，只带变化的那一帧（`frame`）
            # 与角色/计数/stale 名单。实盘一份全量摘要 4.3 MB，而单帧只有几十 KB。
            'runtime_summary': self._runtime_summary_payload(task.task_id, include_frames=not counts_only),
            # 单帧走公开投影：`_public_runtime_frame` 是字段白名单，不含 `messages`，
            # 所以这里解析会话历史纯属白活——每条 live.patch 都要付一次。
            'frame': self._public_runtime_frame(self._hydrate_runtime_frame_record(frame, include_messages=False)) if frame is not None else None,
            'removed_node_id': str(removed_node_id or '').strip(),
        }
        self._buffer_task_live_patch_locked(task=task, payload=payload)
        self._dispatch_live_event_locked(task=task, event_type='task.live.patch', data=payload)

    def _publish_task_terminal_locked(self, *, task: TaskRecord) -> None:
        payload = {
            'task': self._task_summary_payload(
                task,
                disk_usage_bytes=self._safe_task_disk_usage(task.task_id),
                node_count=self._safe_task_node_count(task.task_id),
            )
        }
        self._append_task_event(task=task, event_type='task.terminal', data=payload)
        self._dispatch_live_event_locked(task=task, event_type='task.terminal', data=payload)
        status = str(getattr(task, 'status', '') or '').strip().lower()
        if status == 'failed':
            _emit_audit_task_terminal_failed(task)

    def _dispatch_live_event_locked(
        self,
        *,
        task: TaskRecord,
        event_type: str,
        data: dict[str, Any],
        dispatch_immediate: bool = False,
    ) -> None:
        if self._live_snapshot_publishers:
            for publisher in list(self._live_snapshot_publishers):
                try:
                    publisher(
                        task,
                        {
                            'event_type': str(event_type or '').strip(),
                            'session_id': str(task.session_id or 'web:shared').strip() or 'web:shared',
                            'task_id': task.task_id,
                            'data': dict(data or {}),
                            'dispatch_immediate': bool(dispatch_immediate),
                        },
                        False,
                    )
                except Exception:
                    continue
            return
        if self._registry is None:
            return
        session_id = str(task.session_id or 'web:shared').strip() or 'web:shared'
        if event_type == 'task.summary.patch':
            for target_session_id in {session_id, 'all'}:
                self._registry.publish_task_list(
                    target_session_id,
                    build_envelope(
                        channel='task',
                        session_id=session_id,
                        task_id=task.task_id,
                        seq=self._registry.next_task_list_seq(target_session_id),
                        type=event_type,
                        data=dict(data or {}),
                    ),
                )
        if event_type == 'task.token.patch':
            for target_session_id in {session_id, 'all'}:
                self._registry.publish_task_list(
                    target_session_id,
                    build_envelope(
                        channel='task',
                        session_id=session_id,
                        task_id=task.task_id,
                        seq=self._registry.next_task_list_seq(target_session_id),
                        type=event_type,
                        data=dict(data or {}),
                    ),
                )
            return
        if event_type == 'task.model.call':
            self._registry.publish_global_task(
                task.task_id,
                build_envelope(
                    channel='task',
                    session_id=session_id,
                    task_id=task.task_id,
                    seq=self._registry.next_global_task_seq(task.task_id),
                    type=event_type,
                    data=dict(data or {}),
                ),
            )
            return
        self._registry.publish_global_task(
            task.task_id,
            build_envelope(
                channel='task',
                session_id=session_id,
                task_id=task.task_id,
                seq=self._registry.next_global_task_seq(task.task_id),
                type=event_type,
                data=dict(data or {}),
            ),
        )

    def _node_latest_progress_text(self, node: NodeRecord) -> str:
        """节点树上那一行进展文案：最近一条非空 assistant 正文，final_output 兜底。

        行内只留尾部条目，尾部扫不到才回落解析口——这一行每拍都要算，不能每次都读 artifact。
        """
        text = _latest_entry_text(getattr(node, 'output', None), 'content')
        if not text and str(getattr(node, 'output_ref', '') or '').strip():
            text = self._cached_prefix_progress_text(node)
        return text or str(node.final_output or '').strip()

    def _cached_prefix_progress_text(self, node: NodeRecord) -> str:
        """折走前缀里最近一条非空正文，按节点记忆，前缀每次重写时作废。

        回落要读整份前缀 artifact（实盘 1.31 MB gz / 3.7 MB / 2910 条，离线 50 ms），
        而投影同步每拍都要算这一行。行内尾部在这条道上贡献不了正文（否则行内那一扫
        就命中了），所以结果只由前缀决定；前缀一改就由 `_externalize_output_prefix` 作废。
        """
        node_id = str(getattr(node, 'node_id', '') or '').strip()
        cached = self._prefix_progress_text_cache.get(node_id)
        if cached is not None:
            return cached
        text = _latest_entry_text(self.resolve_node_output_entries(node), 'content')
        while len(self._prefix_progress_text_cache) >= _PREFIX_PROGRESS_TEXT_CACHE_MAX_NODES:
            self._prefix_progress_text_cache.pop(next(iter(self._prefix_progress_text_cache)), None)
        self._prefix_progress_text_cache[node_id] = text
        return text

    def node_output_text(self, node: NodeRecord) -> str:
        final_output = str(node.final_output or '').strip()
        if final_output:
            return final_output
        text = _latest_entry_text(getattr(node, 'output', None), 'content')
        if not text and str(getattr(node, 'output_ref', '') or '').strip():
            text = _latest_entry_text(self.resolve_node_output_entries(node), 'content')
        if text:
            return text
        return str(node.failure_reason or '').strip()

    def node_output_ref(self, node: NodeRecord) -> str:
        final_ref = str(getattr(node, 'final_output_ref', '') or '').strip()
        if final_ref:
            return final_ref
        ref = _latest_entry_text(getattr(node, 'output', None), 'content_ref')
        if not ref and str(getattr(node, 'output_ref', '') or '').strip():
            ref = _latest_entry_text(self.resolve_node_output_entries(node), 'content_ref')
        return ref

    def _brief_text(
        self,
        *,
        task: TaskRecord,
        root_node: NodeRecord | None,
        next_status: str,
        final_acceptance,
        output_fields: dict[str, str],
    ) -> str:
        acceptance_failed = bool(
            getattr(final_acceptance, 'required', False)
            and str(getattr(final_acceptance, 'status', '') or '').strip().lower() == 'failed'
        )
        if acceptance_failed:
            failure_reason = str(output_fields.get('failure_reason') or '').strip()
            execution_output = str(((task.metadata or {}).get('final_execution_output') if isinstance(task.metadata, dict) else '') or '').strip()
            if execution_output:
                return _single_line_text(f'Acceptance failed: {failure_reason} | Execution deliverable: {execution_output}')
            if failure_reason:
                return _single_line_text(failure_reason)
        if root_node is not None:
            if str(root_node.check_result or '').strip():
                return _single_line_text(root_node.check_result)
            if str(root_node.final_output or '').strip():
                return _single_line_text(root_node.final_output)
            if str(root_node.failure_reason or '').strip():
                return _single_line_text(root_node.failure_reason)
            if root_node.output:
                last = str(root_node.output[-1].content or '').strip()
                if last:
                    return _single_line_text(last)
        if str(output_fields.get('final_output') or '').strip():
            return _single_line_text(output_fields['final_output'])
        if str(output_fields.get('failure_reason') or '').strip():
            return _single_line_text(output_fields['failure_reason'])
        if next_status == 'failed' and str(task.failure_reason or '').strip():
            return _single_line_text(task.failure_reason)
        return _single_line_text(task.user_request)

    @staticmethod
    def _task_output_fields(*, task: TaskRecord, root_node: NodeRecord | None, next_status: str, final_acceptance) -> dict[str, str]:
        if root_node is None:
            return {
                'final_output': str(task.final_output or ''),
                'final_output_ref': str(task.final_output_ref or ''),
                'failure_reason': str(task.failure_reason or ''),
            }

        metadata = dict(task.metadata or {})
        acceptance_failed = bool(
            getattr(final_acceptance, 'required', False)
            and str(getattr(final_acceptance, 'status', '') or '').strip().lower() == 'failed'
        )
        root_final_output = str(root_node.final_output or '').strip()
        root_final_output_ref = str(root_node.final_output_ref or '').strip()
        root_failure_reason = str(root_node.failure_reason or '').strip()
        root_check_result = str(root_node.check_result or '').strip()
        execution_output = str(metadata.get('final_execution_output') or '').strip()

        if acceptance_failed:
            failure_reason = root_failure_reason or root_check_result or str(task.failure_reason or '').strip()
            deliverable = execution_output or root_final_output
            return {
                'final_output': TaskLogService._dual_channel_output(deliverable, failure_reason) if deliverable else failure_reason,
                'final_output_ref': '',
                'failure_reason': failure_reason,
            }

        if str(root_node.status or '').strip().lower() == 'success':
            return {
                'final_output': root_final_output,
                'final_output_ref': root_final_output_ref,
                'failure_reason': '',
            }

        if next_status == 'failed':
            return {
                'final_output': root_final_output or str(task.final_output or ''),
                'final_output_ref': root_final_output_ref if root_final_output else str(task.final_output_ref or ''),
                'failure_reason': root_failure_reason or root_check_result or str(task.failure_reason or '').strip(),
            }

        return {
            'final_output': str(task.final_output or ''),
            'final_output_ref': str(task.final_output_ref or ''),
            'failure_reason': str(task.failure_reason or ''),
        }

    @staticmethod
    def _next_failure_class(*, task_status: str, final_acceptance) -> str:
        normalized_status = str(task_status or '').strip().lower()
        acceptance_failed = bool(
            getattr(final_acceptance, 'required', False)
            and str(getattr(final_acceptance, 'status', '') or '').strip().lower() == 'failed'
        )
        if acceptance_failed:
            return FAILURE_CLASS_BUSINESS_UNPASSED
        if normalized_status == 'failed':
            return FAILURE_CLASS_ENGINE
        return ''

    @staticmethod
    def _task_metadata_with_failure_class(metadata: dict[str, Any], *, failure_class: str) -> dict[str, Any]:
        next_metadata = dict(metadata or {})
        normalized_failure_class = normalize_failure_class(failure_class)
        if normalized_failure_class:
            next_metadata['failure_class'] = normalized_failure_class
        else:
            next_metadata.pop('failure_class', None)
        return next_metadata

    @staticmethod
    def _dual_channel_output(execution_output: str, failure_reason: str) -> str:
        execution_text = str(execution_output or '').strip()
        failure_text = str(failure_reason or '').strip()
        return (
            f'Execution Deliverable:\n{execution_text or "(empty)"}\n\n'
            f'Acceptance Failure:\n{failure_text or "(empty)"}'
        )

    @staticmethod
    def _derive_task_status(*, root_node: NodeRecord | None, task_status: str, final_acceptance) -> str:
        if root_node is None:
            return task_status
        root_status = str(root_node.status or task_status)
        if root_status != 'success':
            return root_status
        if not bool(getattr(final_acceptance, 'required', False)):
            return root_status
        acceptance_status = str(getattr(final_acceptance, 'status', 'pending') or 'pending').strip().lower()
        if acceptance_status == 'passed':
            return 'success'
        if acceptance_status == 'failed':
            return 'success'
        return 'in_progress'

    def _require_task(self, task_id: str) -> TaskRecord:
        task = self._store.get_task(task_id)
        if task is None:
            raise ValueError(f'task not found: {task_id}')
        return task

    def _append_task_event(self, *, task: TaskRecord, event_type: str, data: dict[str, Any]) -> bool:
        # 磁盘治理（P0）：历史事件最坏可丢弃——写失败（磁盘满 Errno 28/SQLITE_FULL）
        # 不得穿透进状态更新路径（先例：_notify_task_terminal 的 except Exception: continue）。
        # 返回是否落库成功，供调用方降级处理。
        try:
            self._event_writer.append_task_event(
                task_id=task.task_id,
                session_id=task.session_id,
                event_type=event_type,
                data=data,
            )
            return True
        except Exception as exc:
            self._note_event_write_failure(exc)
            return False

    @staticmethod
    def _task_summary_payload(
        task: TaskRecord,
        *,
        disk_usage_bytes: int | None = None,
        node_count: int | None = None,
        standby: bool = False,
        last_run_at: str = '',
    ) -> dict[str, Any]:
        metadata = dict(task.metadata or {})
        payload: dict[str, Any] = {
            'task_id': task.task_id,
            'session_id': task.session_id,
            'title': task.title,
            'brief': task.brief_text,
            'status': task.status,
            'failure_class': normalize_failure_class(metadata.get('failure_class')),
            'final_acceptance': normalize_final_acceptance_metadata(metadata.get('final_acceptance')).model_dump(mode='json'),
            'retry_count': len(list(metadata.get('retry_history') or [])),
            'recovery_notice': str(metadata.get('recovery_notice') or '').strip(),
            'is_unread': bool(task.is_unread),
            'is_paused': bool(task.is_paused),
            # 待命是派生态，不是新状态：任务仍 in_progress，只是所有执行节点都停在
            # 带外部唤醒源的停靠相位上。
            'standby': bool(standby),
            'created_at': task.created_at,
            'updated_at': task.updated_at,
            'max_depth': int(task.max_depth or 0),
            'token_usage': task.token_usage.model_dump(mode='json'),
        }
        # 待命卡片「最近」占「结束」那一格：只在待命档有值，非待命省略字段
        # （前端合并语义下缺字段不清空旧值，离开待命后该格也不渲染）。
        if str(last_run_at or '').strip():
            payload['last_run_at'] = str(last_run_at).strip()
        # 任务卡片的「节点数」随增量 patch 下发；取不到时省略字段
        # （前端合并语义下缺字段不清空旧值）。
        if node_count is not None:
            payload['node_count'] = int(max(0, int(node_count or 0)))
        # 磁盘治理：任务总占用（目录+DB 明细，对账口径，延迟 ≤1h）随增量 patch
        # 下发；取不到时省略字段（前端合并语义下缺字段不清空旧值）。
        if disk_usage_bytes is not None:
            payload['disk_usage_bytes'] = int(max(0, int(disk_usage_bytes or 0)))
        return payload

    def _safe_task_disk_usage(self, task_id: str) -> int | None:
        try:
            return int(self._store.get_task_disk_usage(task_id) or 0)
        except Exception:
            return None

    def _safe_task_node_count(self, task_id: str) -> int | None:
        try:
            return int(self._store.count_task_nodes(task_id) or 0)
        except Exception:
            return None

    def task_standby_for_display(
        self,
        task_id: str,
        *,
        status: str,
        is_paused: bool,
        pause_requested: bool,
    ) -> bool:
        """任务大厅 REST 列表用的待命判定：与 `_task_standby_for_summary` 同一
        口径（WS 摘要载荷与列表 item 的 standby 必须同源，否则刷新后会闪）。
        查询道只有摘要行没有 TaskRecord，用同一组判据入参构造最小判定；
        读失败按 False 处理（宁可显示运行，不把未知读成待命）。

        展示道比失速判定的 designed_idle 多一条排除：任务下还有活跃的节点后台
        工具作业时不显示待命。作业在跑意味着工作尚未做完；`tool_jobs` 的
        running/stopping 行是跨进程真值，不能只看节点相位与外部唤醒声明。
        """
        if str(status or '').strip().lower() != 'in_progress':
            return False
        if bool(is_paused) or bool(pause_requested):
            return False
        try:
            if not task_is_designed_idle(
                store=self._store,
                log_service=self,
                task_id=task_id,
                # 展示用口径：未读由派发车道负责，卡片不因一条未读在待命/等待之间闪。
                check_unread=False,
            ):
                return False
            return not task_has_active_node_tool_jobs(store=self._store, task_id=task_id)
        except Exception:
            return False

    def _task_standby_for_summary(self, task: TaskRecord) -> bool:
        return self.task_standby_for_display(
            task.task_id,
            status=str(getattr(task, 'status', '') or ''),
            is_paused=bool(getattr(task, 'is_paused', False)),
            pause_requested=bool(getattr(task, 'pause_requested', False)),
        )

    def task_last_run_for_display(
        self,
        task_id: str,
        *,
        fallback_at: str = '',
        runtime_meta: dict[str, Any] | None = None,
    ) -> str:
        """待命卡片「最近」格的取值口径：REST 列表与 WS 摘要必须同源，否则整页
        刷新会换掉读数。主取 `last_run_at`——只随真实可见输出前进的展示锚点；
        重启恢复、恢复暂停、待命重锚都会改写 `last_visible_output_at`（静默锚点），
        把它当展示值会让所有卡片在重启后变成启动时刻，所以只作旧数据回退。
        可见输出锚点也缺失时退创建时间；不用 task.updated_at——mark_task_read
        等账本动作也刷新它，会把「刚查看过」印成「刚运行过」。
        调用方已持有 meta 时传进来，避免摘要发布车道多付一次读。"""
        meta = runtime_meta if isinstance(runtime_meta, dict) else (self.read_task_runtime_meta(task_id) or {})
        display_anchor = str(meta.get('last_run_at') or '').strip()
        if not display_anchor:
            display_anchor = str(meta.get('last_visible_output_at') or '').strip()
        return display_anchor or str(fallback_at or '').strip()

    def _summary_cache_for_task(self, task_id: str) -> dict[str, tuple[str, dict[str, Any]]]:
        cache = self._summary_frame_cache.get(task_id)
        if cache is not None:
            return cache
        while len(self._summary_frame_cache) >= _SUMMARY_FRAME_CACHE_MAX_TASKS:
            self._summary_frame_cache.pop(next(iter(self._summary_frame_cache)), None)
        cache = {}
        self._summary_frame_cache[task_id] = cache
        return cache

    def _runtime_summary_from_frame_heads(self, task_id: str, *, include_frames: bool = True) -> dict[str, Any]:
        """按帧头拼运行时状态：正文没换过的帧直接复用上一次装配好的公开帧。

        旧路径每次 live.patch 都要把全任务帧正文读回 Python（实盘 180 帧 / 7.45 MB：读
        71 ms、装配 189–333 ms），而一次推送通常只有一个节点的正文变了（回表单帧
        0.07 ms）。变更判据取 `payload_digest` 而不是 `updated_at`——后者是秒级粒度，
        同一秒内的两次写入读回同一个值，会把新内容当旧内容。

        `include_frames=False` 是增量档：只给三个角色列表、计数块与 `stale_node_ids`，
        一帧正文都不读、也不碰摘要缓存（那次 SELECT 就是全部成本）。
        """
        heads = list(self._store.list_task_runtime_frame_heads(task_id) or [])
        cache = self._summary_cache_for_task(task_id) if include_frames else None
        frames: list[dict[str, Any]] = []
        active_node_ids: list[str] = []
        runnable_node_ids: list[str] = []
        waiting_node_ids: list[str] = []
        stale_node_ids: list[str] = []
        live_node_ids: set[str] = set()
        for head in heads:
            node_id = str(head['node_id'] or '').strip()
            if not node_id:
                continue
            live_node_ids.add(node_id)
            # stale 每帧按帧头现算：增量档没有帧体，就单独把过期名单交给读者刷新自己那份帧表。
            is_stale = frame_is_stale(str(head['updated_at'] or ''))
            if is_stale:
                stale_node_ids.append(node_id)
            if bool(head['active']):
                active_node_ids.append(node_id)
            if bool(head['runnable']):
                runnable_node_ids.append(node_id)
            if bool(head['waiting']):
                waiting_node_ids.append(node_id)
            if cache is None:
                continue
            digest = str(head['payload_digest'] or '')
            cached = cache.get(node_id)
            if cached is not None and digest and cached[0] == digest:
                public = dict(cached[1])
            else:
                record = self._store.get_task_runtime_frame(task_id, node_id)
                if record is None:
                    continue
                public = self._public_runtime_frame(dict(record.payload or {}))
                # stale 不进缓存，否则一帧会永远读成"不 stale"。
                public.pop('stale', None)
                if digest:
                    cache[node_id] = (digest, public)
                public = dict(public)
            public['stale'] = is_stale
            frames.append(public)
        if not heads:
            self._summary_frame_cache.pop(task_id, None)
        elif cache is not None:
            for gone_node_id in [key for key in cache if key not in live_node_ids]:
                cache.pop(gone_node_id, None)
        runtime_meta = self.read_task_runtime_meta(task_id) or self._default_runtime_meta()
        return self._runtime_summary_from_state({
            'active_node_ids': active_node_ids,
            'runnable_node_ids': runnable_node_ids,
            'waiting_node_ids': waiting_node_ids,
            'dispatch_limits': dict(runtime_meta.get('dispatch_limits') or {}),
            'dispatch_running': dict(runtime_meta.get('dispatch_running') or {}),
            'dispatch_queued': dict(runtime_meta.get('dispatch_queued') or {}),
            'governance': dict(runtime_meta.get('governance') or {}),
            'distribution': dict(runtime_meta.get('distribution') or {}),
            # 这里的 frames 已经是公开形状，再投影一次是白活一遍（实测每次 15 ms）。
            'frames_already_public': True,
            'frames_partial': cache is None,
            # 全量档每帧自带 stale，不必再报名单；只有不带帧体时才需要。
            'stale_node_ids': stale_node_ids if cache is None else None,
            'frames': frames,
        })

    def _runtime_summary_from_state(self, state: dict[str, Any]) -> dict[str, Any]:
        raw_frames = [item for item in list(state.get('frames') or []) if isinstance(item, dict)]
        frames = raw_frames if state.get('frames_already_public') else [self._public_runtime_frame(item) for item in raw_frames]
        dispatch_limits = self._sanitize_dispatch_counters(state.get('dispatch_limits'))
        dispatch_pool = int(dispatch_limits.pop('pool', 0) or 0)
        summary: dict[str, Any] = {
            'active_node_ids': [str(item) for item in list(state.get('active_node_ids') or []) if str(item or '').strip()],
            'runnable_node_ids': [str(item) for item in list(state.get('runnable_node_ids') or []) if str(item or '').strip()],
            'waiting_node_ids': [str(item) for item in list(state.get('waiting_node_ids') or []) if str(item or '').strip()],
            'dispatch_limits': dispatch_limits,
            # 共享池的活闸位：角色那三份不再各自封顶，"闸开到第几格"只有这一个数说得清。
            'dispatch_pool': dispatch_pool,
            'dispatch_running': self._sanitize_dispatch_counters(state.get('dispatch_running')),
            'dispatch_queued': self._sanitize_dispatch_counters(state.get('dispatch_queued')),
            'governance': self._sanitize_governance_state(state.get('governance')),
            'distribution': dict(state.get('distribution') or {}),
            'frames': frames,
        }
        # 只有增量档自带过期名单；全量档每帧自己有 stale 字段，别的生产者（read_runtime_state）
        # 更没有时不许凭空报"无人过期"。
        if state.get('stale_node_ids') is not None:
            summary['stale_node_ids'] = [
                str(item) for item in list(state.get('stale_node_ids') or []) if str(item or '').strip()
            ]
        if state.get('frames_partial'):
            summary['frames_partial'] = True
            # 增量档不给空 frames 数组：那会被读成"这任务一帧都没有"，而不是"没带帧"。
            summary.pop('frames', None)
        return summary

    def _runtime_summary_payload(
        self,
        task_id: str,
        *,
        runtime_state: dict[str, Any] | None = None,
        include_frames: bool = True,
    ) -> dict[str, Any]:
        if isinstance(runtime_state, dict):
            return self._runtime_summary_from_state(runtime_state)
        return self._runtime_summary_from_frame_heads(task_id, include_frames=include_frames)

    @classmethod
    def _sanitize_runtime_state(cls, payload: dict[str, Any]) -> dict[str, Any]:
        state = dict(payload or {})
        state['last_visible_output_at'] = str(state.get('last_visible_output_at') or '').strip()
        state['last_run_at'] = str(state.get('last_run_at') or '').strip()
        try:
            state['last_stall_notice_bucket_minutes'] = max(0, int(state.get('last_stall_notice_bucket_minutes') or 0))
        except (TypeError, ValueError):
            state['last_stall_notice_bucket_minutes'] = 0
        state['dispatch_limits'] = cls._sanitize_dispatch_counters(state.get('dispatch_limits'))
        state['dispatch_running'] = cls._sanitize_dispatch_counters(state.get('dispatch_running'))
        state['dispatch_queued'] = cls._sanitize_dispatch_counters(state.get('dispatch_queued'))
        state['governance'] = cls._sanitize_governance_state(state.get('governance'))
        state['frames'] = [cls._sanitize_runtime_frame(frame) for frame in list(state.get('frames') or []) if isinstance(frame, dict)]
        return state

    @staticmethod
    def _sanitize_dispatch_counters(payload: Any) -> dict[str, int]:
        counters = dict(payload or {}) if isinstance(payload, dict) else {}
        sanitized = {
            'execution': max(0, int(counters.get('execution') or 0)),
            'inspection': max(0, int(counters.get('inspection') or 0)),
        }
        # 容量现在是共享池：池位数必须活着穿过这道清洗，否则界面读回的还是拆开的两份。
        if 'pool' in counters:
            sanitized['pool'] = max(0, int(counters.get('pool') or 0))
        return sanitized

    @staticmethod
    def _sanitize_model_retry_status(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        state = str(payload.get('state') or '').strip()
        if state not in MODEL_RETRY_LIVE_STATES:
            return None
        retry_count_raw = payload.get('retry_count')
        try:
            retry_count = max(0, int(retry_count_raw or 0))
        except (TypeError, ValueError):
            retry_count = 0
        normalized = {
            'state': state,
            'retry_count': retry_count,
        }
        chain_round_raw = payload.get('chain_round')
        try:
            chain_round = max(0, int(chain_round_raw or 0))
        except (TypeError, ValueError):
            chain_round = 0
        if chain_round:
            normalized['chain_round'] = chain_round
        # 不能比 chat_backend._MODEL_RETRY_STATUS_ERROR_CHAR_LIMIT 截得更短，否则前端展开拿到残文。
        error_message = _single_line_text(
            payload.get('error_message'),
            max_chars=4096,
        )
        if error_message:
            normalized['error_message'] = error_message
        model_refs = [
            str(item or '').strip()[:80]
            for item in list(payload.get('model_refs') or [])
            if str(item or '').strip()
        ][:8]
        if model_refs:
            normalized['model_refs'] = model_refs
        try:
            delay_seconds = max(0.0, float(payload.get('delay_seconds') or 0.0))
        except (TypeError, ValueError):
            delay_seconds = 0.0
        if delay_seconds > 0:
            normalized['delay_seconds'] = delay_seconds
        # 绝对重试时刻（本地带偏移 ISO），供前端 toast 显示"最新/下次重试时间"。
        for time_key in ('last_retry_at', 'next_retry_at'):
            time_text = _single_line_text(payload.get(time_key), max_chars=40)
            if time_text:
                normalized[time_key] = time_text
        # waiting_upstream 这一档带的是「等了多久 + 收了多少分片」：这两个整数就是
        # 空转流的全部读数和取证锚点，别的字段没有。
        if state == MODEL_RETRY_STATE_WAITING_UPSTREAM:
            for count_key in ('waiting_seconds', 'chunk_count'):
                try:
                    count_value = max(0, int(payload.get(count_key) or 0))
                except (TypeError, ValueError):
                    count_value = 0
                if count_value:
                    normalized[count_key] = count_value
            chunk_kinds = _single_line_text(payload.get('chunk_kinds'), max_chars=160)
            if chunk_kinds:
                normalized['chunk_kinds'] = chunk_kinds
        return normalized

    @staticmethod
    def _sanitize_runtime_frame(frame: dict[str, Any]) -> dict[str, Any]:
        payload = dict(frame or {})
        return {
            'node_id': str(payload.get('node_id') or '').strip(),
            'depth': int(payload.get('depth') or 0),
            'node_kind': str(payload.get('node_kind') or 'execution'),
            'phase': str(payload.get('phase') or ''),
            'await_marker': str(payload.get('await_marker') or ''),
            'await_started_at': str(payload.get('await_started_at') or ''),
            'model_retry_status': TaskLogService._sanitize_model_retry_status(
                payload.get('model_retry_status')
            ),
            'active_round_id': str(payload.get('active_round_id') or ''),
            'active_round_tool_call_ids': [
                str(item or '').strip()
                for item in list(payload.get('active_round_tool_call_ids') or [])
                if str(item or '').strip()
            ],
            'active_round_started_at': str(payload.get('active_round_started_at') or ''),
            'messages': [dict(item) for item in list(payload.get('messages') or []) if isinstance(item, dict)],
            # 本函数按枚举键清洗，漏一个键等于删一个键：节点预置契约的两份读数要过沙，
            # 否则界面与排障读到的永远是空——而「没预置」与「预置了但没生效」正是靠它区分。
            'seeded_contracts': [
                dict(item) for item in list(payload.get('seeded_contracts') or []) if isinstance(item, dict)
            ],
            'seeded_dropped': [
                dict(item) for item in list(payload.get('seeded_dropped') or []) if isinstance(item, dict)
            ],
            # 本函数按枚举键清洗，漏一个键等于删一个键：messages 指针必须过沙。
            'messages_ref': str(payload.get('messages_ref') or ''),
            'messages_count': int(payload.get('messages_count') or 0),
            # 验收尾块的装配时刻：随帧一起存活，续跑时据此把锚同步回真正用于
            # 本轮请求的那份尾块（P4 的未见通知复核读它）。
            'acceptance_tail_built_at': str(payload.get('acceptance_tail_built_at') or ''),
            'pending_tool_calls': [dict(item) for item in list(payload.get('pending_tool_calls') or []) if isinstance(item, dict)],
            'pending_child_specs': [dict(item) for item in list(payload.get('pending_child_specs') or []) if isinstance(item, dict)],
            'partial_child_results': [dict(item) for item in list(payload.get('partial_child_results') or []) if isinstance(item, dict)],
            'tool_calls': [dict(item) for item in list(payload.get('tool_calls') or []) if isinstance(item, dict)],
            'child_pipelines': [dict(item) for item in list(payload.get('child_pipelines') or []) if isinstance(item, dict)],
            'callable_tool_snapshots': TaskLogService._sanitize_callable_tool_snapshots(
                payload.get('callable_tool_snapshots') or []
            ),
            'callable_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('callable_tool_names') or [])
                if str(item or '').strip()
            ],
            'candidate_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('candidate_tool_names') or [])
                if str(item or '').strip()
            ],
            'candidate_tool_items': [
                {
                    'tool_id': str(item.get('tool_id') or '').strip(),
                    'description': str(item.get('description') or '').strip(),
                }
                for item in list(payload.get('candidate_tool_items') or [])
                if isinstance(item, dict) and str(item.get('tool_id') or '').strip()
            ],
            'selected_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('selected_skill_ids') or [])
                if str(item or '').strip()
            ],
            'candidate_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('candidate_skill_ids') or [])
                if str(item or '').strip()
            ],
            'candidate_skill_items': [
                {
                    'skill_id': str(item.get('skill_id') or '').strip(),
                    'description': str(item.get('description') or '').strip(),
                }
                for item in list(payload.get('candidate_skill_items') or [])
                if isinstance(item, dict) and str(item.get('skill_id') or '').strip()
            ],
            'contract_visible_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('contract_visible_skill_ids') or [])
                if str(item or '').strip()
            ],
            'skill_visibility_diagnostics': TaskLogService._sanitize_skill_visibility_diagnostics(
                payload.get('skill_visibility_diagnostics') or {}
            ),
            'rbac_visible_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('rbac_visible_tool_names') or [])
                if str(item or '').strip()
            ],
            'rbac_visible_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('rbac_visible_skill_ids') or [])
                if str(item or '').strip()
            ],
            'model_visible_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('model_visible_tool_names') or [])
                if str(item or '').strip()
            ],
            'provider_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('provider_tool_names') or [])
                if str(item or '').strip()
            ],
            'lightweight_tool_ids': [
                str(item or '').strip()
                for item in list(payload.get('lightweight_tool_ids') or [])
                if str(item or '').strip()
            ],
            'model_visible_tool_selection_trace': dict(payload.get('model_visible_tool_selection_trace') or {}),
            'exec_runtime_policy': (
                dict(payload.get('exec_runtime_policy') or {})
                if isinstance(payload.get('exec_runtime_policy'), dict)
                else {}
            ),
            'actual_request_ref': str(payload.get('actual_request_ref') or '').strip(),
            'prompt_cache_key_hash': str(payload.get('prompt_cache_key_hash') or '').strip(),
            'actual_request_hash': str(payload.get('actual_request_hash') or '').strip(),
            'actual_request_message_count': int(payload.get('actual_request_message_count') or 0),
            'actual_tool_schema_hash': str(payload.get('actual_tool_schema_hash') or '').strip(),
            'request_seed_source': str(payload.get('request_seed_source') or '').strip(),
            'request_seed_message_count': int(payload.get('request_seed_message_count') or 0),
            'token_preflight_diagnostics': (
                dict(payload.get('token_preflight_diagnostics') or {})
                if isinstance(payload.get('token_preflight_diagnostics'), dict)
                else {}
            ),
            'history_shrink_reason': str(payload.get('history_shrink_reason') or '').strip(),
            'last_error': str(payload.get('last_error') or ''),
        }

    @staticmethod
    def _public_runtime_frame(frame: dict[str, Any]) -> dict[str, Any]:
        payload = dict(frame or {})
        return {
            'node_id': str(payload.get('node_id') or '').strip(),
            'depth': int(payload.get('depth') or 0),
            'node_kind': str(payload.get('node_kind') or 'execution'),
            'phase': str(payload.get('phase') or ''),
            'stale': bool(payload.get('stale')),
            'await_marker': str(payload.get('await_marker') or ''),
            'await_started_at': str(payload.get('await_started_at') or ''),
            'model_retry_status': TaskLogService._sanitize_model_retry_status(
                payload.get('model_retry_status')
            ),
            'tool_calls': [dict(item) for item in list(payload.get('tool_calls') or []) if isinstance(item, dict)],
            'child_pipelines': [dict(item) for item in list(payload.get('child_pipelines') or []) if isinstance(item, dict)],
            # 公开投影也要带这两份读数：界面读的就是这一层，漏一处就等于面板永远空。
            'seeded_contracts': [
                dict(item) for item in list(payload.get('seeded_contracts') or []) if isinstance(item, dict)
            ],
            'seeded_dropped': [
                dict(item) for item in list(payload.get('seeded_dropped') or []) if isinstance(item, dict)
            ],
            'callable_tool_snapshots': TaskLogService._sanitize_callable_tool_snapshots(
                payload.get('callable_tool_snapshots') or []
            ),
            'callable_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('callable_tool_names') or [])
                if str(item or '').strip()
            ],
            'candidate_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('candidate_tool_names') or [])
                if str(item or '').strip()
            ],
            'selected_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('selected_skill_ids') or [])
                if str(item or '').strip()
            ],
            'candidate_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('candidate_skill_ids') or [])
                if str(item or '').strip()
            ],
            'contract_visible_skill_ids': [
                str(item or '').strip()
                for item in list(payload.get('contract_visible_skill_ids') or [])
                if str(item or '').strip()
            ],
            'skill_visibility_diagnostics': TaskLogService._sanitize_skill_visibility_diagnostics(
                payload.get('skill_visibility_diagnostics') or {}
            ),
            'model_visible_tool_names': [
                str(item or '').strip()
                for item in list(payload.get('model_visible_tool_names') or [])
                if str(item or '').strip()
            ],
            'lightweight_tool_ids': [
                str(item or '').strip()
                for item in list(payload.get('lightweight_tool_ids') or [])
                if str(item or '').strip()
            ],
            'model_visible_tool_selection_trace': dict(payload.get('model_visible_tool_selection_trace') or {}),
            'actual_request_ref': str(payload.get('actual_request_ref') or '').strip(),
            'prompt_cache_key_hash': str(payload.get('prompt_cache_key_hash') or '').strip(),
            'actual_request_hash': str(payload.get('actual_request_hash') or '').strip(),
            'actual_request_message_count': int(payload.get('actual_request_message_count') or 0),
            'actual_tool_schema_hash': str(payload.get('actual_tool_schema_hash') or '').strip(),
        }

    def _notify_task_terminal(self, task: TaskRecord, *, previous_status: str) -> None:
        next_status = str(getattr(task, 'status', '') or '').strip().lower()
        prev_status = str(previous_status or '').strip().lower()
        if next_status not in {'success', 'failed'} or prev_status in {'success', 'failed'}:
            return
        for listener in list(self._task_terminal_listeners):
            try:
                listener(task)
            except Exception:
                continue

    def _notify_task_visible_output(self, task_id: str, *, occurred_at: str) -> None:
        task_key = str(task_id or '').strip()
        timestamp = str(occurred_at or '').strip() or _precise_now_iso()
        if not task_key:
            return
        for listener in list(self._task_visible_output_listeners):
            try:
                listener(task_key, occurred_at=timestamp)
            except Exception:
                continue
