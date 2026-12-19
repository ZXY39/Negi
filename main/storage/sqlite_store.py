from __future__ import annotations

import gzip
import hashlib
import json
import os
import queue
import re
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from loguru import logger
from pydantic import BaseModel

from main.models import (
    ChatboxMessage,
    FrontdoorNodeMessage,
    FrontdoorSessionMessage,
    NodeRecord,
    TaskArtifactRecord,
    TaskErrorLogRecord,
    TaskMessageDistributionEpoch,
    TaskNodeNotification,
    TaskNodePauseRecord,
    TaskNodeResumeIntentRecord,
    TaskNodeTimerRecord,
    TaskRecord,
)
from main.monitoring.models import (
    TaskProjectionMetaRecord,
    TaskProjectionNodeDetailRecord,
    TaskProjectionNodeRecord,
    TaskProjectionRoundRecord,
    TaskProjectionRuntimeFrameRecord,
    TaskProjectionToolResultRecord,
)
from main.storage.disk_guard import (
    classify_write_error,
    has_emergency_disk_budget,
    is_disk_full_error,
)
from main.storage.fs_utils import remove_tree

T = TypeVar('T', bound=BaseModel)
R = TypeVar('R')

# 每个 worker 角色在 worker_status 里保留的最近行数（写入时顺带裁剪）。
WORKER_STATUS_KEEP_PER_ROLE = 50


class SQLiteTaskStore:
    def __init__(
        self,
        path: Path | str,
        debug_recorder=None,
        *,
        event_history_dir: Path | str | None = None,
        event_history_enabled: bool = True,
        event_history_archive_encoding: str = 'gzip',
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._event_history_dir = Path(event_history_dir or (self.path.parent / 'event-history'))
        self._event_history_enabled = bool(event_history_enabled)
        self._event_history_archive_encoding = str(event_history_archive_encoding or 'gzip').strip().lower() or 'gzip'
        if self._event_history_archive_encoding not in {'gzip', 'plain'}:
            self._event_history_archive_encoding = 'gzip'
        if self._event_history_enabled:
            self._event_history_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._read_lock = threading.RLock()
        # 轻量读专用连接：高频小查询（worker-status / 任务列表）走独立连接，
        # 避免与大负载读取（任务详情/树快照的 MB 级 payload）串行在同一条
        # 读连接上互相阻塞（WAL 天然支持多读并发）。
        self._light_read_lock = threading.RLock()
        self._closed = False
        self._debug_recorder = debug_recorder
        self._writer_queue: queue.Queue[tuple[Callable[[sqlite3.Connection], Any] | None, threading.Event | None, dict[str, Any] | None]] = queue.Queue()
        self._writer_thread: threading.Thread | None = None
        self._writer_failure_counts: dict[str, int] = {'disk_full': 0, 'error': 0}
        self._metrics_lock = threading.RLock()
        self._runtime_metrics: dict[str, float] = {
            'sqlite_write_wait_ms': 0.0,
            'sqlite_write_exec_ms': 0.0,
            'sqlite_query_latency_ms': 0.0,
            'runtime_metrics_updated_mono': 0.0,
        }
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # 磁盘治理（P3）：新库启用增量页回收。必须在任何事务写入之前设置
        # （库文件一旦初始化，改 auto_vacuum 需要 VACUUM 才生效；存量库为 no-op，
        # 迁移由 scripts/compact_task_database.py 在停机窗口执行）。
        try:
            self._conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
        except sqlite3.Error:
            pass
        with self._conn:
            self._conn.execute('PRAGMA journal_mode=WAL')
        self._setup()
        self._read_conn = self._open_read_conn()
        self._light_read_conn = self._open_read_conn()
        # 读车道现场（纯观测，不参与任何判据）：CANTOPEN 只在**某一条**连接上发生时，
        # 光靠异常文本分不清"库打不开"还是"这条连接的句柄没了"。这里记下每条读车道的
        # 建立时刻与建立者 pid，失败时连同"另一条车道同一时刻跑同一条 SQL 的结果"一起打出来。
        self._read_lane_stamps: dict[str, dict[str, Any]] = {
            'read': self._lane_stamp('read'),
            'light': self._lane_stamp('light'),
        }
        self._read_lane_cantopen_counts: dict[str, int] = {}
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name=f'sqlite-task-store-writer:{self.path.name}',
            daemon=True,
        )
        self._writer_thread.start()

    def close(self) -> None:
        writer_thread: threading.Thread | None = None
        with self._lock:
            if self._closed:
                return
            self._closed = True
            writer_thread = self._writer_thread
            self._writer_queue.put((None, None, None))
        if writer_thread is not None:
            writer_thread.join(timeout=5.0)
        with self._read_lock:
            self._read_conn.close()
        with self._light_read_lock:
            self._light_read_conn.close()
        with self._lock:
            self._conn.close()

    def _open_read_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        with conn:
            conn.execute('PRAGMA query_only=ON')
        return conn

    def refresh_read_snapshot(self) -> None:
        with self._read_lock:
            try:
                self._read_conn.rollback()
            except sqlite3.Error:
                pass
        with self._light_read_lock:
            try:
                self._light_read_conn.rollback()
            except sqlite3.Error:
                pass

    def _setup(self) -> None:
        statements = [
            '''
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS nodes (
                node_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                parent_node_id TEXT,
                root_node_id TEXT NOT NULL,
                depth INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS node_notice_ledgers (
                node_id TEXT PRIMARY KEY,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS artifacts (
                artifact_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                node_id TEXT,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_disk_usage (
                task_id TEXT PRIMARY KEY,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT '',
                db_anchor TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS maintenance_runs (
                maintenance_key TEXT PRIMARY KEY,
                last_run_at TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_delete_ledger (
                task_id TEXT PRIMARY KEY,
                reason TEXT NOT NULL DEFAULT '',
                deleted_at TEXT NOT NULL,
                deliverables_exported INTEGER NOT NULL DEFAULT 0,
                wiped INTEGER NOT NULL DEFAULT 0
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_node_pauses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL UNIQUE,
                pause_reason TEXT NOT NULL DEFAULT '',
                remark TEXT NOT NULL DEFAULT '',
                delivered INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_node_resume_intents (
                node_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                command_id TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'pending',
                outcome TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                requested_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT '',
                consumed_at TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_node_timers (
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                wake_at_ms INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                armed_at TEXT NOT NULL,
                claimed_by TEXT NOT NULL DEFAULT '',
                claimed_at_ms INTEGER NOT NULL DEFAULT 0,
                kind TEXT NOT NULL DEFAULT 'once',
                schedule_kind TEXT NOT NULL DEFAULT '',
                every_ms INTEGER NOT NULL DEFAULT 0,
                cron_expr TEXT NOT NULL DEFAULT '',
                tz TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (task_id, node_id, kind)
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS heartbeat_node_retry_state (
                node_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                first_failure_at TEXT NOT NULL DEFAULT '',
                last_attempt_at TEXT NOT NULL DEFAULT '',
                next_eligible_at TEXT NOT NULL DEFAULT '',
                escalated INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_error_logs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                node_title TEXT NOT NULL DEFAULT '',
                error_text TEXT NOT NULL,
                text_ref TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'failure',
                created_at TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_runtime_meta (
                task_id TEXT PRIMARY KEY,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT,
                session_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_is_external INTEGER NOT NULL DEFAULT 0,
                payload_archive_path TEXT NOT NULL DEFAULT '',
                payload_archive_encoding TEXT NOT NULL DEFAULT '',
                payload_hash TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_commands (
                command_id TEXT PRIMARY KEY,
                task_id TEXT,
                session_id TEXT NOT NULL,
                command_type TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                claimed_at TEXT,
                finished_at TEXT,
                worker_id TEXT,
                error_text TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_message_distribution_epochs (
                epoch_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (task_id, epoch_id)
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_node_notifications (
                notification_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                epoch_id TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS frontdoor_node_messages (
                message_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                source_node_id TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                consumed_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_chatbox_messages (
                message_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS worker_leases (
                role TEXT PRIMARY KEY,
                worker_id TEXT NOT NULL,
                holder_pid INTEGER NOT NULL,
                acquired_at TEXT NOT NULL,
                heartbeat_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS worker_status (
                worker_id TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_projection_meta (
                task_id TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_nodes (
                node_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                parent_node_id TEXT,
                root_node_id TEXT NOT NULL,
                depth INTEGER NOT NULL,
                node_kind TEXT NOT NULL,
                status TEXT NOT NULL,
                title TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                default_round_id TEXT NOT NULL,
                selected_round_id TEXT NOT NULL,
                round_options_count INTEGER NOT NULL,
                sort_key TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_node_details (
                node_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_runtime_frames (
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                depth INTEGER NOT NULL,
                node_kind TEXT NOT NULL,
                phase TEXT NOT NULL,
                active INTEGER NOT NULL,
                runnable INTEGER NOT NULL,
                waiting INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_digest TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (task_id, node_id)
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_node_tool_results (
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                tool_call_id TEXT NOT NULL,
                order_index INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (task_id, node_id, tool_call_id)
            )
            ''',
            '''
            -- 停写：轮次分组已下线（前端平铺 + query_service 不再读该表）。
            -- 表保留只为旧库升级时不破坏数据；新代码不得写入。
            CREATE TABLE IF NOT EXISTS task_node_rounds (
                task_id TEXT NOT NULL,
                parent_node_id TEXT NOT NULL,
                round_id TEXT NOT NULL,
                round_index INTEGER NOT NULL,
                label TEXT NOT NULL,
                is_latest INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL,
                total_children INTEGER NOT NULL,
                completed_children INTEGER NOT NULL,
                running_children INTEGER NOT NULL,
                failed_children INTEGER NOT NULL,
                child_node_ids_json TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                PRIMARY KEY (task_id, parent_node_id, round_id)
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_model_calls (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                node_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_terminal_outbox (
                dedupe_key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                last_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL,
                accepted INTEGER,
                rejected_reason TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_stall_outbox (
                dedupe_key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                last_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_distribution_error_outbox (
                dedupe_key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                last_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_worker_status_outbox (
                worker_id TEXT PRIMARY KEY,
                delivery_state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                last_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS task_summary_outbox (
                task_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                last_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL,
                version INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS shutdown_pause_registry (
                entry_key TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                ref_id TEXT NOT NULL,
                channel TEXT NOT NULL DEFAULT '',
                chat_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS event_subscriptions (
                subscription_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 0,
                target_kind TEXT NOT NULL,
                session_key TEXT NOT NULL,
                task_id TEXT NOT NULL DEFAULT '',
                node_id TEXT NOT NULL DEFAULT '',
                instruction TEXT NOT NULL,
                condition_note TEXT NOT NULL DEFAULT '',
                secret_hash TEXT NOT NULL,
                credential_path TEXT NOT NULL DEFAULT '',
                owner_session_key TEXT NOT NULL,
                owner_task_id TEXT NOT NULL DEFAULT '',
                owner_node_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                removed_at TEXT NOT NULL DEFAULT '',
                last_event_at TEXT NOT NULL DEFAULT '',
                last_delivery_error TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS external_event_inbox (
                event_id TEXT PRIMARY KEY,
                subscription_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                event_type TEXT NOT NULL DEFAULT '',
                occurred_at TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                delivery_detail_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(subscription_id, idempotency_key)
            )
            ''',
            '''
            CREATE INDEX IF NOT EXISTS idx_external_event_inbox_status
            ON external_event_inbox (status, updated_at)
            ''',
            '''
            CREATE INDEX IF NOT EXISTS idx_external_event_inbox_subscription
            ON external_event_inbox (subscription_id, created_at)
            ''',
            '''
            -- 前门后台工具作业：只有真正越过前台等待窗口的调用才落行。
            -- running/stopping 由进程内 runner 接管；进程重启后统一收成 interrupted。
            -- owner_kind 分流会话作业与节点作业；节点行保存真实 task_id/node_id。
            CREATE TABLE IF NOT EXISTS tool_jobs (
                job_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                turn_id TEXT NOT NULL,
                tool_call_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                args_hash TEXT NOT NULL DEFAULT '',
                hint TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                timeout_seconds REAL NOT NULL DEFAULT 0,
                owner_pid INTEGER NOT NULL,
                recovery_policy TEXT NOT NULL DEFAULT 'model_decide',
                stop_requested_by_user INTEGER NOT NULL DEFAULT 0,
                result_preview TEXT NOT NULL DEFAULT '',
                result_ref TEXT NOT NULL DEFAULT '',
                log_path TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}',
                owner_kind TEXT NOT NULL DEFAULT 'session',
                task_id TEXT NOT NULL DEFAULT '',
                node_id TEXT NOT NULL DEFAULT '',
                purpose TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS tool_job_outbox (
                dedupe_key TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                delivery_state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                last_attempt_at TEXT NOT NULL,
                last_error TEXT NOT NULL,
                accepted INTEGER,
                rejected_reason TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                owner_kind TEXT NOT NULL DEFAULT 'session'
            )
            ''',
            '''
            CREATE TABLE IF NOT EXISTS perf_samples (
                sampled_at TEXT PRIMARY KEY,
                worker_id TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            '''
            -- 会话关联：对称无向边，写入前规范化 a<b。操作员在会话菜单维护，
            -- 模型面只读名册；关联变化走不唤醒的 [RUNTIME_NOTICE] delta。
            CREATE TABLE IF NOT EXISTS session_links (
                a TEXT NOT NULL,
                b TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (a, b)
            )
            ''',
            '''
            -- 会话短标识：模型面寻址用 short_id（规范 key 尾段前 8 字符，撞号延长），
            -- 规范 session key 不动。标识行永不删除（ext 同 key 回归拿回原标识），
            -- short_id 一旦分配永不改、永不复用。seq 与 s{seq} 只服务存量数据的读解析。
            CREATE TABLE IF NOT EXISTS session_aliases (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                session_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                short_id TEXT NOT NULL DEFAULT ''
            )
            ''',
            '''
            -- 会话间点对点信箱：每收件人一行，消费态各自独立；
            -- 心跳注入后才销账（同 frontdoor_node_messages 三件套）。
            CREATE TABLE IF NOT EXISTS frontdoor_session_messages (
                message_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                source_session_key TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                consumed_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            ''',
            'CREATE INDEX IF NOT EXISTS idx_nodes_task_id ON nodes(task_id)',
            'CREATE INDEX IF NOT EXISTS idx_nodes_parent_node_id ON nodes(parent_node_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_pauses_task_id ON task_node_pauses(task_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_pauses_error_pending ON task_node_pauses(pause_reason, delivered)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_resume_intents_task_state ON task_node_resume_intents(task_id, state)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_timers_wake_at ON task_node_timers(wake_at_ms)',
            'CREATE INDEX IF NOT EXISTS idx_task_error_logs_task_id_seq ON task_error_logs(task_id, seq)',
            'CREATE INDEX IF NOT EXISTS idx_artifacts_task_id ON artifacts(task_id)',
            'CREATE INDEX IF NOT EXISTS idx_artifacts_node_id ON artifacts(node_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_events_task_id_seq ON task_events(task_id, seq)',
            'CREATE INDEX IF NOT EXISTS idx_task_events_session_id_seq ON task_events(session_id, seq)',
            'CREATE INDEX IF NOT EXISTS idx_task_commands_status_created_at ON task_commands(status, created_at)',
            'CREATE INDEX IF NOT EXISTS idx_task_commands_task_id ON task_commands(task_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_nodes_task_id_sort_key ON task_nodes(task_id, sort_key)',
            'CREATE INDEX IF NOT EXISTS idx_task_nodes_parent_node_id ON task_nodes(parent_node_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_notifications_task_id ON task_node_notifications(task_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_notifications_task_node ON task_node_notifications(task_id, node_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_chatbox_messages_task_node ON task_chatbox_messages(task_id, node_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_chatbox_messages_status ON task_chatbox_messages(task_id, node_id, status)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_details_task_id ON task_node_details(task_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_runtime_frames_task_id ON task_runtime_frames(task_id)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_tool_results_task_node_order ON task_node_tool_results(task_id, node_id, order_index)',
            'CREATE INDEX IF NOT EXISTS idx_task_runtime_meta_updated_at ON task_runtime_meta(updated_at)',
            'CREATE INDEX IF NOT EXISTS idx_task_node_rounds_task_parent ON task_node_rounds(task_id, parent_node_id, round_index)',
            'CREATE INDEX IF NOT EXISTS idx_task_model_calls_task_id_seq ON task_model_calls(task_id, seq)',
            'CREATE INDEX IF NOT EXISTS idx_task_terminal_outbox_state_created_at ON task_terminal_outbox(delivery_state, created_at)',
            'CREATE INDEX IF NOT EXISTS idx_tool_jobs_session_status ON tool_jobs(session_id, status)',
            'CREATE INDEX IF NOT EXISTS idx_tool_jobs_status_updated_at ON tool_jobs(status, updated_at)',
            'CREATE INDEX IF NOT EXISTS idx_tool_jobs_owner_task_status ON tool_jobs(owner_kind, task_id, status)',
            'CREATE INDEX IF NOT EXISTS idx_tool_job_outbox_state_created_at ON tool_job_outbox(delivery_state, created_at)',
            'CREATE INDEX IF NOT EXISTS idx_task_stall_outbox_state_created_at ON task_stall_outbox(delivery_state, created_at)',
            'CREATE INDEX IF NOT EXISTS idx_task_distribution_error_outbox_state_created_at ON task_distribution_error_outbox(delivery_state, created_at)',
            'CREATE INDEX IF NOT EXISTS idx_task_worker_status_outbox_state_updated_at ON task_worker_status_outbox(delivery_state, updated_at)',
            'CREATE INDEX IF NOT EXISTS idx_task_summary_outbox_state_updated_at ON task_summary_outbox(delivery_state, updated_at)',
            'CREATE INDEX IF NOT EXISTS idx_session_links_b ON session_links(b)',
            # 存量行补列后 short_id 先是空串，唯一性只约束已分配的那些。
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_session_aliases_short_id "
            "ON session_aliases(short_id) WHERE short_id <> ''",
            'CREATE INDEX IF NOT EXISTS idx_frontdoor_session_messages_session_status ON frontdoor_session_messages(session_id, status)',
            'CREATE INDEX IF NOT EXISTS idx_frontdoor_session_messages_pending ON frontdoor_session_messages(status, created_at)',
            'CREATE INDEX IF NOT EXISTS idx_frontdoor_session_messages_source ON frontdoor_session_messages(source_session_key)',
        ]
        with self._conn:
            index_statements = [item for item in statements if self._is_index_statement(item)]
            for statement in statements:
                if self._is_index_statement(statement):
                    continue
                self._conn.execute(statement)
            # 旧表瘦身必须在建索引之前：重建会连索引一起丢弃，随后索引段负责再建。
            for table, legacy in self._LEGACY_BODY_COLUMNS:
                self._drop_legacy_columns(self._conn, table, legacy)
            # 补列也必须在建索引之前：存量库缺列时，引用新列的索引先建会直接抛
            # no such column，整个 _setup 失败、ensure 永远跑不到（实盘事故：
            # idx_tool_jobs_owner_task_status 引用 owner_kind，补列提交之前的
            # 存量库一重启就主运行时初始化失败、任务加载不出来）。
            self._ensure_column(self._conn, 'task_events', 'payload_is_external', "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(self._conn, 'task_events', 'payload_archive_path', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_events', 'payload_archive_encoding', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_events', 'payload_hash', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_commands', 'result_json', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_terminal_outbox', 'accepted', "INTEGER")
            self._ensure_column(self._conn, 'task_terminal_outbox', 'rejected_reason', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_runtime_frames', 'payload_digest', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_disk_usage', 'db_anchor', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_error_logs', 'text_ref', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'task_error_logs', 'kind', "TEXT NOT NULL DEFAULT 'failure'")
            self._ensure_column(self._conn, 'tool_jobs', 'owner_kind', "TEXT NOT NULL DEFAULT 'session'")
            self._ensure_column(self._conn, 'tool_jobs', 'task_id', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'tool_jobs', 'node_id', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'tool_jobs', 'purpose', "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(self._conn, 'tool_job_outbox', 'owner_kind', "TEXT NOT NULL DEFAULT 'session'")
            self._ensure_column(self._conn, 'session_aliases', 'short_id', "TEXT NOT NULL DEFAULT ''")
            # 周期唤醒重建（PK 加 kind）必须在建索引之前：重建连索引一起丢，索引段随后再建。
            self._migrate_task_node_timers_recurrence(self._conn)
            self._retire_inline_execution_trace_summaries(self._conn)
            for statement in index_statements:
                self._conn.execute(statement)
            self._mark_legacy_diagnostic_error_rows(self._conn)
            self._node_detail_columns = self._live_columns(self._conn, 'task_node_details')
            self._tool_result_columns = self._live_columns(self._conn, 'task_node_tool_results')

    @staticmethod
    def _is_index_statement(statement: str) -> bool:
        return statement.lstrip().upper().startswith(('CREATE INDEX', 'CREATE UNIQUE INDEX'))

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        columns = {str(row[1]) for row in conn.execute(f'PRAGMA table_info({table})').fetchall()}
        if str(column or '') in columns:
            return
        conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {definition}')

    @staticmethod
    def _migrate_task_node_timers_recurrence(conn: sqlite3.Connection) -> None:
        """把存量一次性唤醒表重建成"一次性 + 周期"两档共存的形状。

        SQLite 不能 ALTER 主键，所以整表重建：新 PK `(task_id, node_id, kind)`，存量行
        全部落 `kind='once'`（语义不变）。按 `kind` 列是否在場判要不要跑——幂等、与启动
        顺序无关，不占 `user_version`（那一格归明细表瘦身迁移）。失败只告警不阻断启动：
        写侧按实际列集取值，该表维持旧形状（一次性档仍可用，周期档 arm 会在写侧失败）。
        """
        columns = {str(row[1]) for row in conn.execute('PRAGMA table_info(task_node_timers)').fetchall()}
        if 'kind' in columns:
            return
        staging = 'task_node_timers__rec'
        try:
            conn.execute(f'DROP TABLE IF EXISTS {staging}')
            conn.execute(
                f'CREATE TABLE {staging} ('
                'task_id TEXT NOT NULL, node_id TEXT NOT NULL, wake_at_ms INTEGER NOT NULL, '
                "note TEXT NOT NULL DEFAULT '', armed_at TEXT NOT NULL, "
                "claimed_by TEXT NOT NULL DEFAULT '', claimed_at_ms INTEGER NOT NULL DEFAULT 0, "
                "kind TEXT NOT NULL DEFAULT 'once', schedule_kind TEXT NOT NULL DEFAULT '', "
                "every_ms INTEGER NOT NULL DEFAULT 0, cron_expr TEXT NOT NULL DEFAULT '', "
                "tz TEXT NOT NULL DEFAULT '', PRIMARY KEY (task_id, node_id, kind))"
            )
            conn.execute(
                f'INSERT INTO {staging} '
                '(task_id, node_id, wake_at_ms, note, armed_at, claimed_by, claimed_at_ms, kind) '
                "SELECT task_id, node_id, wake_at_ms, note, armed_at, claimed_by, claimed_at_ms, 'once' "
                'FROM task_node_timers'
            )
            conn.execute('DROP TABLE task_node_timers')
            conn.execute(f'ALTER TABLE {staging} RENAME TO task_node_timers')
        except sqlite3.Error:
            logger.warning('task_node_timers recurrence migration skipped', exc_info=True)
            try:
                conn.execute(f'DROP TABLE IF EXISTS {staging}')
            except sqlite3.Error:
                pass

    # 一次性迁移的版本号写在 SQLite 头里（PRAGMA user_version）：判"要不要跑"必须
    # 是 O(1)，不能靠扫明细表——要迁的正是那些大字节的行。
    _DETAIL_TRACE_SUMMARY_RETIREMENT_VERSION = 1

    @classmethod
    def _retire_inline_execution_trace_summaries(cls, conn: sqlite3.Connection) -> None:
        """存量明细行删掉内联轨迹摘要。

        `payload.execution_trace_summary` 是外置轨迹的可重算副本（读侧按 ref 现算出的
        与存进去的逐字节相同），实盘一个在跑任务 989 行 / 71.0 MB 里它占 60.4 MB，其中
        65 MB 落在永不再改写的终态行上，于是任何整任务详情读都得连它一起扫。写侧已经不再
        存它，这里只处理存量那一份。全程走 SQL 的 json 函数，不把 71 MB 建成 Python 对象。

        json1 不可用或磁盘吃紧时只告警并跳过：读侧本来就按 ref 现算，跳过不影响
        正确性，只影响体积。
        """
        try:
            version = int(conn.execute('PRAGMA user_version').fetchone()[0] or 0)
        except sqlite3.Error:
            return
        if version >= cls._DETAIL_TRACE_SUMMARY_RETIREMENT_VERSION:
            return
        started = time.perf_counter()
        try:
            slimmed = conn.execute(
                """
                UPDATE task_node_details
                   SET payload_json = json_remove(payload_json, '$.payload.execution_trace_summary')
                 WHERE json_extract(payload_json, '$.payload.execution_trace_summary') IS NOT NULL
                """
            ).rowcount
            conn.execute(f'PRAGMA user_version = {cls._DETAIL_TRACE_SUMMARY_RETIREMENT_VERSION}')
            logger.info(
                'detail trace summary retired: rows={} elapsed_ms={:.0f}',
                slimmed,
                (time.perf_counter() - started) * 1000,
            )
        except sqlite3.Error as exc:
            logger.warning('detail trace summary retirement skipped: {}', exc)

    # 旧诊断锚点 `model_size_span:` 从未是节点失败：它们只是体积读数，却占着
    # `task_error_logs`，会把「最后一条错误」和错误计数一起抬高。一次性把它们标成
    # diagnostic，之后写侧不再产生这类行。幂等执行，不占 `user_version`（那一格归
    # 明细表瘦身迁移，失败后还要能重试）。
    @staticmethod
    def _mark_legacy_diagnostic_error_rows(conn: sqlite3.Connection) -> None:
        try:
            rows = conn.execute(
                "UPDATE task_error_logs SET kind = 'diagnostic' "
                "WHERE kind = 'failure' AND error_text LIKE 'model_size_span:%'"
            ).rowcount
            if rows:
                logger.info('legacy diagnostic error rows marked: rows={}', rows)
        except sqlite3.Error as exc:
            logger.warning('legacy diagnostic error row marking skipped: {}', exc)

    @staticmethod
    def _drop_legacy_columns(conn: sqlite3.Connection, table: str, legacy: tuple[str, ...]) -> None:
        """一趟把带零读者平铺正文列的旧表重建成目标形状。

        不能逐列 `ALTER TABLE DROP COLUMN`：SQLite 每删一列都整表重写一次，实测
        11 列的 task_node_details 把启动阻塞近 3 分钟（端口无人监听）、WAL 冲到
        2.7 GB。表定义从 PRAGMA table_info 反向合成，避免与建表语句两处漂移。

        失败（磁盘紧张等）只告警不阻断启动：写侧按实际列集取值，该表维持旧形状。
        """
        info = conn.execute(f'PRAGMA table_info({table})').fetchall()
        doomed = {str(column) for column in legacy}
        kept = [row for row in info if str(row[1]) not in doomed]
        if len(kept) == len(info):
            return
        staging = f'{table}__slim'
        definitions = ['{} {}{}'.format(
            str(row[1]),
            str(row[2] or 'TEXT'),
            ' NOT NULL' if int(row[3] or 0) else '',
        ) for row in kept]
        pk_rows = sorted((row for row in kept if int(row[5] or 0)), key=lambda row: int(row[5]))
        if pk_rows:
            definitions.append('PRIMARY KEY ({})'.format(', '.join(str(row[1]) for row in pk_rows)))
        names = [str(row[1]) for row in kept]
        try:
            conn.execute(f'DROP TABLE IF EXISTS {staging}')
            conn.execute(f'CREATE TABLE {staging} ({", ".join(definitions)})')
            conn.execute(
                f'INSERT INTO {staging} ({", ".join(names)}) SELECT {", ".join(names)} FROM {table}'
            )
            conn.execute(f'DROP TABLE {table}')
            conn.execute(f'ALTER TABLE {staging} RENAME TO {table}')
        except sqlite3.Error:
            logger.warning('failed to slim legacy columns on {}', table, exc_info=True)
            try:
                conn.execute(f'DROP TABLE IF EXISTS {staging}')
            except sqlite3.Error:
                pass

    @staticmethod
    def _live_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
        return tuple(str(row[1]) for row in conn.execute(f'PRAGMA table_info({table})').fetchall())

    def _writer_loop(self) -> None:
        while True:
            operation, done, outcome = self._writer_queue.get()
            started_mono = 0.0
            finished_mono = 0.0
            try:
                if operation is None:
                    break
                started_mono = time.perf_counter()
                with self._conn:
                    value = operation(self._conn)
                finished_mono = time.perf_counter()
                if outcome is not None:
                    outcome['value'] = value
            except Exception as exc:
                finished_mono = time.perf_counter()
                with self._metrics_lock:
                    key = 'disk_full' if is_disk_full_error(exc) else 'error'
                    self._writer_failure_counts[key] = self._writer_failure_counts.get(key, 0) + 1
                if outcome is not None:
                    outcome['error'] = exc
            finally:
                if outcome is not None:
                    if started_mono > 0.0:
                        outcome['started_mono'] = started_mono
                    if finished_mono > 0.0:
                        outcome['finished_mono'] = finished_mono
                if done is not None:
                    done.set()
                self._writer_queue.task_done()

    def _run_write(self, operation: Callable[[sqlite3.Connection], R]) -> R:
        with self._lock:
            if self._closed:
                raise RuntimeError('sqlite_task_store_closed')
        outcome: dict[str, Any] = {}
        done = threading.Event()
        started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        queued_mono = time.perf_counter()
        self._writer_queue.put((operation, done, outcome))
        done.wait()
        completed_mono = time.perf_counter()
        started_mono = float(outcome.get('started_mono') or completed_mono)
        finished_mono = float(outcome.get('finished_mono') or completed_mono)
        total_wait_ms = max(0.0, (finished_mono - queued_mono) * 1000.0)
        self._update_runtime_metrics(
            sqlite_write_wait_ms=total_wait_ms,
            sqlite_write_exec_ms=max(0.0, (finished_mono - started_mono) * 1000.0),
        )
        recorder = self._debug_recorder
        if recorder is not None and hasattr(recorder, 'record'):
            try:
                recorder.record(section='sqlite.write', elapsed_ms=total_wait_ms, started_at=started_at)
            except Exception:
                pass
        error = outcome.get('error')
        if error is not None:
            # 磁盘治理（P0）：SQLITE_FULL/ENOSPC 统一分类为 DiskFullError 后上抛，
            # 由调用点决定降级；write_guard 关闭时 classify 原样返回（回滚开关）。
            raise classify_write_error(error)
        return outcome.get('value')  # type: ignore[return-value]

    def _execute_write(self, sql: str, params: tuple[object, ...] = ()) -> None:
        self._run_write(lambda conn: conn.execute(sql, params))

    def writer_queue_depth(self) -> int:
        try:
            return max(0, int(self._writer_queue.qsize()))
        except Exception:
            return 0

    def runtime_metrics_snapshot(self) -> dict[str, float]:
        with self._metrics_lock:
            snapshot = dict(self._runtime_metrics)
            failure_counts = dict(self._writer_failure_counts)
        snapshot['writer_queue_depth'] = float(self.writer_queue_depth())
        snapshot['write_failure_disk_full'] = float(failure_counts.get('disk_full', 0))
        snapshot['write_failure_other'] = float(failure_counts.get('error', 0))
        return snapshot

    def write_failure_counts(self) -> dict[str, int]:
        """写者线程失败计数（disk_full=SQLITE_FULL/ENOSPC，error=其它）。P1 水位监控复用。"""
        with self._metrics_lock:
            return dict(self._writer_failure_counts)

    def upsert_task(self, record: TaskRecord) -> TaskRecord:
        self._upsert(
            'tasks',
            ['task_id', 'session_id', 'status', 'updated_at', 'payload_json'],
            [record.task_id, record.session_id, record.status, record.updated_at, record.model_dump_json()],
            'task_id',
        )
        return record

    def get_task(self, task_id: str) -> TaskRecord | None:
        row = self._fetchone('SELECT payload_json FROM tasks WHERE task_id = ?', (task_id,))
        return self._parse(row['payload_json'], TaskRecord) if row else None

    def list_tasks(self, session_id: str | None = None) -> list[TaskRecord]:
        if session_id:
            rows = self._fetchall('SELECT payload_json FROM tasks WHERE session_id = ? ORDER BY updated_at DESC', (session_id,))
        else:
            rows = self._fetchall('SELECT payload_json FROM tasks ORDER BY updated_at DESC')
        return [self._parse(row['payload_json'], TaskRecord) for row in rows]

    def list_finished_tasks_for_session_since(
        self, session_id: str, since_iso: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        """某会话在 `since_iso` 之后落定终态的任务，只读三个平铺列。

        唤醒读口的正身：终态行落库后就不再变，所以调用方断开半小时再问也拿得到——
        不需要谁替它"记住"。`paused` 不在这个集合里（暂停的任务归任务命令，不是结束）。
        边界取 `>=` 而不是 `>`：游标是墙钟到秒的串，而 `tasks.updated_at` 只存到秒，
        严格大于会把"同一秒里晚一点落库的那条"永久漏掉。宁可边界那一秒重复报一次
        （唤醒是幂等信息：某任务已终态），也不许丢。
        """
        rows = self._fetchall(
            'SELECT task_id, status, updated_at FROM tasks '
            "WHERE session_id = ? AND status IN ('success', 'failed', 'canceled', 'cancelled') "
            'AND updated_at >= ? ORDER BY updated_at DESC LIMIT ?',
            (str(session_id or '').strip(), str(since_iso or '').strip(), max(1, int(limit))),
        )
        return [dict(row) for row in rows]

    def list_task_summaries(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """任务大厅列表窄读路径：json_extract 直取摘要字段，避免整包读取并
        pydantic 全量解析 payload_json（TaskRecord 含 user_request/final_output
        等大字段，逐任务全解析会把 /api/tasks 拖成秒级并独占事件循环）。
        json1 不可用或行解析异常时抛出，由调用方回退到 list_tasks 全量路径。"""
        sql = (
            'SELECT task_id, session_id, status, updated_at, '
            "json_extract(payload_json, '$.title') AS title, "
            "json_extract(payload_json, '$.brief_text') AS brief_text, "
            "json_extract(payload_json, '$.is_unread') AS is_unread, "
            "json_extract(payload_json, '$.is_paused') AS is_paused, "
            "json_extract(payload_json, '$.pause_requested') AS pause_requested, "
            "json_extract(payload_json, '$.created_at') AS created_at, "
            "json_extract(payload_json, '$.finished_at') AS finished_at, "
            "json_extract(payload_json, '$.max_depth') AS max_depth, "
            "json_extract(payload_json, '$.token_usage') AS token_usage_json, "
            "json_extract(payload_json, '$.metadata') AS metadata_json "
            'FROM tasks'
        )
        params: tuple[Any, ...] = ()
        if session_id:
            sql += ' WHERE session_id = ?'
            params = (session_id,)
        sql += ' ORDER BY updated_at DESC'
        rows = self._fetchall_light(sql, params)
        summaries: list[dict[str, Any]] = []
        for row in rows:
            raw_unread = row['is_unread']
            summaries.append({
                'task_id': str(row['task_id'] or ''),
                'session_id': str(row['session_id'] or ''),
                'status': str(row['status'] or ''),
                'updated_at': str(row['updated_at'] or ''),
                'title': str(row['title'] or ''),
                'brief_text': str(row['brief_text'] or ''),
                # 字段缺失（NULL）对齐 TaskRecord 默认值：is_unread=True。
                'is_unread': True if raw_unread is None else bool(raw_unread),
                'is_paused': bool(row['is_paused']),
                'pause_requested': bool(row['pause_requested']),
                'created_at': str(row['created_at'] or ''),
                'finished_at': str(row['finished_at'] or ''),
                'max_depth': int(row['max_depth'] or 0),
                'token_usage': json.loads(row['token_usage_json']) if row['token_usage_json'] else {},
                'metadata': json.loads(row['metadata_json']) if row['metadata_json'] else {},
            })
        return summaries

    def search_task_ids(
        self,
        query: str,
        session_id: str | None = None,
        *,
        limit: int = 200,
    ) -> list[str]:
        """任务大厅搜索窄读：任务 ID / 标题 / 初始提示词（user_request）的
        大小写不敏感子串匹配，只回 task_id——前端用这个集合过滤已加载列表，
        不搬 user_request（报告类任务可达数 MB）。

        整表 payload 扫描是用户触发的一次性批量读：走独立只读连接，不占
        light/read 两条共享读锁（大 payload 冷页扫描会把 worker-status 这类
        高频小读堵在后面）。json1 不可用时由调用方回退整包解析路径。"""
        text = str(query or '').strip()
        if not text:
            return []
        sql = (
            'SELECT task_id FROM tasks WHERE ('
            'instr(lower(task_id), lower(?)) > 0'
            " OR instr(lower(COALESCE(json_extract(payload_json, '$.title'), '')), lower(?)) > 0"
            " OR instr(lower(COALESCE(json_extract(payload_json, '$.user_request'), '')), lower(?)) > 0"
            ')'
        )
        params: list[Any] = [text, text, text]
        if session_id:
            sql += ' AND session_id = ?'
            params.append(session_id)
        sql += ' ORDER BY updated_at DESC LIMIT ?'
        params.append(max(1, int(limit)))
        conn = self._open_read_conn()
        try:
            try:
                conn.execute('PRAGMA busy_timeout=5000')
            except sqlite3.Error:
                pass
            started_at = datetime.now().astimezone().isoformat(timespec='seconds')
            started = time.perf_counter()
            rows = conn.execute(sql, tuple(params)).fetchall()
            elapsed_ms = (time.perf_counter() - started) * 1000
            self._record_query_latency(
                self._with_reader_lane(self._query_section('sqlite.query.fetchall', sql), elapsed_ms),
                elapsed_ms,
                started_at,
            )
        finally:
            conn.close()
        return [str(row['task_id'] or '') for row in rows if str(row['task_id'] or '').strip()]

    def update_task(self, task_id: str, mutator) -> TaskRecord | None:
        def operation(conn: sqlite3.Connection) -> TaskRecord | None:
            row = conn.execute('SELECT payload_json FROM tasks WHERE task_id = ?', (task_id,)).fetchone()
            if row is None:
                return None
            record = self._parse(row['payload_json'], TaskRecord)
            updated = mutator(record)
            self._upsert_conn(
                conn,
                'tasks',
                ['task_id', 'session_id', 'status', 'updated_at', 'payload_json'],
                [updated.task_id, updated.session_id, updated.status, updated.updated_at, updated.model_dump_json()],
                'task_id',
            )
            return updated
        return self._run_write(operation)

    def upsert_node(self, record: NodeRecord) -> NodeRecord:
        self._upsert(
            'nodes',
            ['node_id', 'task_id', 'parent_node_id', 'root_node_id', 'depth', 'status', 'created_at', 'updated_at', 'payload_json'],
            [
                record.node_id,
                record.task_id,
                record.parent_node_id,
                record.root_node_id,
                record.depth,
                record.status,
                record.created_at,
                record.updated_at,
                record.model_dump_json(),
            ],
            'node_id',
        )
        return record

    def get_node(self, node_id: str) -> NodeRecord | None:
        row = self._fetchone('SELECT payload_json FROM nodes WHERE node_id = ?', (node_id,))
        return self._parse(row['payload_json'], NodeRecord) if row else None

    def get_node_pause_flags(self, node_id: str) -> dict[str, object] | None:
        """只问这个节点有没有被人工暂停——三个键，不搬整行正文。

        `nodes.payload_json` 平均 254 KB（实盘单任务 888 行 220 MB，大头是 input/output
        正文），而 ReAct 的每个安全检查点和每次工具看门狗轮询都要问一次"该停吗"。
        走主读连接而不是轻读连接：这三个键决定节点要不要停摆，轻读连接可能落后于写者
        （同一类不一致在 #24 上已经咬过一口）。
        """
        row = self._fetchone(
            "SELECT json_extract(payload_json, '$.pause_requested') AS pause_requested, "
            "json_extract(payload_json, '$.is_paused') AS is_paused, "
            "json_extract(payload_json, '$.pause_reason') AS pause_reason "
            "FROM nodes WHERE node_id = ?",
            (str(node_id or '').strip(),),
        )
        if row is None:
            return None
        return {
            'pause_requested': bool(row['pause_requested']),
            'is_paused': bool(row['is_paused']),
            'pause_reason': str(row['pause_reason'] or ''),
        }

    _STALE_TASK_NODE_PROJECTION_WHERE = (
        'WHERE n.task_id = ? AND (d.updated_at IS NULL OR tn.updated_at IS NULL '
        'OR d.updated_at <> n.updated_at OR tn.updated_at <> n.updated_at)'
    )

    def list_stale_task_node_ids(self, task_id: str) -> list[str]:
        """需要重做投影的节点 id（与 `count_stale_task_node_projections` 同一判据）。

        恢复/启动的读模型重建靠它把"整任务读回 payload_json 再逐行派生"缩到只差的那几行：
        实盘一条 11.2 s 的 `sqlite.query.fetchall:nodes` 就是在跑的任务上 986 行 / 229 MB
        被整批读回，而那些行的投影戳已经等于节点戳。
        """
        rows = self._fetchall(
            'SELECT n.node_id AS node_id FROM nodes n '
            'LEFT JOIN task_node_details AS d ON d.node_id = n.node_id '
            'LEFT JOIN task_nodes AS tn ON tn.node_id = n.node_id '
            + self._STALE_TASK_NODE_PROJECTION_WHERE
            + ' ORDER BY n.created_at ASC, n.node_id ASC',
            (str(task_id or '').strip(),),
        )
        return [str(row['node_id'] or '').strip() for row in rows if str(row['node_id'] or '').strip()]

    def count_stale_task_node_projections(self, task_id: str) -> int:
        """投影需要重做的节点条数：缺行，或投影戳与节点戳不一致。

        启动对每个任务都要问一次「派生投影要不要重建」。终态任务的节点行不会再被写，
        所以戳一致即已派生过——实盘 1,912/1,912 行都一致、0 行缺投影，而旧写法为此
        整任务读回 payload_json 并重写全部投影行（该表 486 MB，单任务详情行 61 MB）。
        判定走主读连接与三张表的 `updated_at` 平铺列，不搬正文。
        """
        row = self._fetchone(
            'SELECT COUNT(*) AS stale FROM nodes n '
            'LEFT JOIN task_node_details AS d ON d.node_id = n.node_id '
            'LEFT JOIN task_nodes AS tn ON tn.node_id = n.node_id '
            + self._STALE_TASK_NODE_PROJECTION_WHERE,
            (str(task_id or '').strip(),),
        )
        if row is None:
            return 0
        return int(row['stale'] or 0)

    def count_unsettled_task_nodes(self, task_id: str) -> int:
        """终态任务下还没结算（非 success/failed）的节点条数，判定用，不搬正文。

        `_sweep_residual_nodes_locked` 在 worker 启动时对**每个**终态任务都要问一次
        "有没有残余"。旧写法为此把整任务的 payload_json 读回并逐行建模：实盘 63 个终态
        任务合计 234.8 MB，而实盘命中的残余节点是 **0** 条。status 走 SQL 侧
        `lower(trim(...))`，与 `TaskLogService._is_terminal_status` 同一口径。
        """
        row = self._fetchone(
            "SELECT COUNT(*) AS unsettled FROM nodes WHERE task_id = ? "
            "AND lower(trim(status)) NOT IN ('success', 'failed')",
            (str(task_id or '').strip(),),
        )
        if row is None:
            return 0
        return int(row['unsettled'] or 0)

    _SELF_FILE = os.path.abspath(__file__)
    _slow_read_lanes: set[str] = set()
    _SLOW_READ_MS = 200.0
    _SLOW_READ_EVENT_MS = 800.0

    @classmethod
    def _outer_caller(cls) -> str:
        """第一个不在本文件里的栈帧的函数名。

        `sqlite.query.fetchall:nodes` 这种块只说得出"读了哪张表"，说不出"谁读的"；
        判一次整任务 bulk 读该不该存在，必须先知道调用方。
        """
        frame = sys._getframe(1)
        while frame is not None:
            if os.path.abspath(frame.f_code.co_filename or '') != cls._SELF_FILE:
                return str(frame.f_code.co_name or 'unknown')
            frame = frame.f_back
        return 'unknown'

    def list_nodes(self, task_id: str) -> list[NodeRecord]:
        rows = self._fetchall('SELECT payload_json FROM nodes WHERE task_id = ? ORDER BY created_at ASC, node_id ASC', (task_id,))
        return [self._parse(row['payload_json'], NodeRecord) for row in rows]

    def list_node_idle_projections(self, task_id: str) -> list[dict[str, Any]]:
        """待命判定专用的窄读：只取判据要的那几个键，不搬整行正文。

        `list_nodes` 会把整任务的 NodeRecord 建出来（实盘单任务 270 行 / 46 MB，
        取数 ~480 ms + 解析 ~650 ms），而待命判定只看 node_kind / status / 两个暂停位
        与两个等待声明键。json_extract 让 SQLite 侧不再回传 46 MB 文本，Python 侧
        也不再整行解析（实测 123 ms）。`status` 走平铺列：它与 payload 里的同名键
        由 `upsert_node` 同一次写入，不存在分叉。
        """
        rows = self._fetchall(
            'SELECT node_id, status, '
            "json_extract(payload_json, '$.node_kind') AS node_kind, "
            "json_extract(payload_json, '$.is_paused') AS is_paused, "
            "json_extract(payload_json, '$.pause_requested') AS pause_requested, "
            "json_extract(payload_json, '$.metadata.node_wait_external') AS wait_external, "
            "json_extract(payload_json, '$.metadata.node_wait_tool') AS wait_tool "
            'FROM nodes WHERE task_id = ? ORDER BY created_at ASC, node_id ASC',
            (str(task_id or '').strip(),),
        )
        return [dict(row) for row in rows]

    def list_node_reconcile_projections(self, task_id: str) -> list[dict[str, Any]]:
        """启动/对账车道的窄读：只取判据要用的标量，不把整任务节点行建成 NodeRecord。

        四条启动恢复车道共用（`_resume_task_paused_nodes` / `_reconcile_orphan_in_progress_nodes` /
        `_subtree_node_ids` / `resend_lost_abnormal_pause_escalations`），外加 `_enter_wait` 的关系判定、
        `_notify_node_waiters` 的点名反查与等待图的节点建模：它们只看父子关系、节点类型、状态、两个暂停位、
        `pause_reason` / `failure_reason`、派生归属键与停靠声明键（`node_wait_targets` /
        `node_wait_note` / `node_wait_external` / `node_wait_tool` / `accepted_node_id` /
        `acceptance_handshake`，与 `wait_graph.NODE_WAIT_TARGETS_KEY`、
        `NodeRunner.NODE_WAIT_NOTE_KEY` 同值）。json1 不可用时回落整行读，形状保持一致。
        """
        normalized = str(task_id or '').strip()
        try:
            rows = self._fetchall(
                'SELECT node_id, parent_node_id, depth, status, '
                "json_extract(payload_json, '$.node_kind') AS node_kind, "
                "json_extract(payload_json, '$.is_paused') AS is_paused, "
                "json_extract(payload_json, '$.pause_requested') AS pause_requested, "
                "json_extract(payload_json, '$.pause_reason') AS pause_reason, "
                "json_extract(payload_json, '$.failure_reason') AS failure_reason, "
                "json_extract(payload_json, '$.metadata.spawn_owner_kind') AS spawn_owner_kind, "
                "json_extract(payload_json, '$.metadata.spawn_owner_round_id') AS spawn_owner_round_id, "
                "json_extract(payload_json, '$.metadata.node_wait_targets') AS wait_targets, "
                "json_extract(payload_json, '$.metadata.node_wait_note') AS wait_note, "
                "json_extract(payload_json, '$.metadata.node_wait_external') AS wait_external, "
                "json_extract(payload_json, '$.metadata.node_wait_tool') AS wait_tool, "
                "json_extract(payload_json, '$.metadata.accepted_node_id') AS accepted_node_id, "
                "json_extract(payload_json, '$.metadata.acceptance_handshake') AS acceptance_handshake "
                'FROM nodes WHERE task_id = ? ORDER BY created_at ASC, node_id ASC',
                (normalized,),
            )
            rows = [dict(row) for row in rows]
            for row in rows:
                # json_extract 对数组/对象返回 JSON 文本，不是 Python list/dict。
                value = row.get('wait_targets')
                if isinstance(value, str):
                    try:
                        row['wait_targets'] = json.loads(value)
                    except Exception:
                        row['wait_targets'] = []
                handshake = row.get('acceptance_handshake')
                if isinstance(handshake, str):
                    try:
                        row['acceptance_handshake'] = json.loads(handshake)
                    except Exception:
                        row['acceptance_handshake'] = {}
            return rows
        except sqlite3.OperationalError:
            return [
                {
                    'node_id': node.node_id,
                    'parent_node_id': node.parent_node_id,
                    'depth': int(node.depth or 0),
                    'status': node.status,
                    'node_kind': node.node_kind,
                    'is_paused': bool(node.is_paused),
                    'pause_requested': bool(node.pause_requested),
                    'pause_reason': node.pause_reason,
                    'failure_reason': node.failure_reason,
                    'spawn_owner_kind': (node.metadata or {}).get('spawn_owner_kind'),
                    'spawn_owner_round_id': (node.metadata or {}).get('spawn_owner_round_id'),
                    'wait_targets': (node.metadata or {}).get('node_wait_targets'),
                    'wait_note': (node.metadata or {}).get('node_wait_note'),
                    'wait_external': (node.metadata or {}).get('node_wait_external'),
                    'wait_tool': (node.metadata or {}).get('node_wait_tool'),
                    'accepted_node_id': (node.metadata or {}).get('accepted_node_id'),
                    'acceptance_handshake': (node.metadata or {}).get('acceptance_handshake'),
                }
                for node in list(self.list_nodes(normalized) or [])
            ]

    def list_node_dispatch_projections(self, task_id: str) -> list[dict[str, Any]]:
        """派发扫描专用的窄读：只取过滤要的那几个键，不搬整行正文。

        `list_nodes` 会把整任务的 NodeRecord 建出来（实盘 task:93f215c1db72 273 行 /
        46.8 MB：取数 379 ms + 解析 575 ms；task:1d9cddf9858e 1227 行 / 276 MB：取数
        2133 ms + 解析 2886 ms，冷读更慢），而派发扫描自己只先判 status 与两个暂停位，
        活下来的候选才回表取整行。`status` 走平铺列，与 `list_node_idle_projections`
        同一口径。
        """
        rows = self._fetchall(
            'SELECT node_id, status, '
            "json_extract(payload_json, '$.is_paused') AS is_paused, "
            "json_extract(payload_json, '$.pause_requested') AS pause_requested "
            'FROM nodes WHERE task_id = ? ORDER BY created_at ASC, node_id ASC',
            (str(task_id or '').strip(),),
        )
        return [dict(row) for row in rows]

    def list_acceptance_node_projections(self, task_id: str) -> list[dict[str, Any]]:
        """验收裁决结算专用的窄读：只回验收节点，且只带判据要的那几个键。

        `list_nodes` 会把整任务的 NodeRecord 建出来（实盘单任务 273 行 / 46.8 MB），
        而裁决结算只关心验收节点的终态与是否已落裁决；两者都不是验收节点时整行都不必读。
        `result_payload` 是 JSON 文本，由调用方解析回 dict 再过 `normalize_result_payload`。
        """
        rows = self._fetchall(
            'SELECT node_id, status, '
            "json_extract(payload_json, '$.metadata.result_payload') AS result_payload "
            'FROM nodes WHERE task_id = ? '
            "AND lower(trim(json_extract(payload_json, '$.node_kind'))) = 'acceptance' "
            'ORDER BY created_at ASC, node_id ASC',
            (str(task_id or '').strip(),),
        )
        return [dict(row) for row in rows]

    def list_node_spawn_operation_projections(self, task_id: str) -> list[dict[str, Any]]:
        """spawn 轮完成度对账专用的窄读：只回带 `spawn_operations` 的节点。

        对账只看这一份 metadata 键，改写时才回表取整行；`spawn_operations` 是 JSON 文本，
        由调用方解析回 dict。
        """
        rows = self._fetchall(
            'SELECT node_id, spawn_operations FROM ('
            "SELECT node_id, json_extract(payload_json, '$.metadata.spawn_operations') AS spawn_operations "
            'FROM nodes WHERE task_id = ?'
            ') WHERE spawn_operations IS NOT NULL ORDER BY node_id ASC',
            (str(task_id or '').strip(),),
        )
        return [dict(row) for row in rows]

    def list_node_scan_projections(self, task_id: str) -> list[dict[str, Any]]:
        """看门狗扫描专用的窄读：只取过滤与判停要的那几个标量。

        判停还要读运行帧与工具结果，但过滤阶段只需要 node_kind / status / 两个暂停位与
        `updated_at`；活下来的候选才回表取整行。
        """
        rows = self._fetchall(
            'SELECT node_id, status, updated_at, '
            "json_extract(payload_json, '$.node_kind') AS node_kind, "
            "json_extract(payload_json, '$.is_paused') AS is_paused, "
            "json_extract(payload_json, '$.pause_requested') AS pause_requested "
            'FROM nodes WHERE task_id = ? ORDER BY created_at ASC, node_id ASC',
            (str(task_id or '').strip(),),
        )
        return [dict(row) for row in rows]

    def iter_nodes(self, task_id: str) -> Iterator[NodeRecord]:
        """逐条解析任务节点：`list_nodes` 会把整任务的 NodeRecord 一次性建出来。

        恢复路径（`sync_task_read_models`）每个节点只用一次就丢，实盘 deep dump 里
        `startup → _recover_interrupted_task → sync_task_read_models → list_nodes` 这条链
        是 Python 侧驻留的头两名之一。行文本仍一次取回（同一条读连接上不能跨锁开游标）。
        """
        rows = self._fetchall('SELECT payload_json FROM nodes WHERE task_id = ? ORDER BY created_at ASC, node_id ASC', (task_id,))
        for row in rows:
            yield self._parse(row['payload_json'], NodeRecord)

    def list_children(self, parent_node_id: str) -> list[NodeRecord]:
        rows = self._fetchall('SELECT payload_json FROM nodes WHERE parent_node_id = ? ORDER BY created_at ASC, node_id ASC', (parent_node_id,))
        return [self._parse(row['payload_json'], NodeRecord) for row in rows]

    def list_child_ids(self, parent_node_id: str) -> list[str]:
        """直接子节点 id，顺序与 `list_children` 逐字一致；不搬整行正文。

        读模型同步每次都要重算子节点指纹，实盘一个父节点 228 个子节点整行读回 + 解析
        256 ms，窄读只要 2.1 ms。
        """
        rows = self._fetchall(
            'SELECT node_id FROM nodes WHERE parent_node_id = ? ORDER BY created_at ASC, node_id ASC',
            (parent_node_id,),
        )
        return [str(row['node_id'] or '').strip() for row in rows]

    def get_node_notice_ledger(self, node_id: str) -> dict[str, Any] | None:
        """节点通知台账（`append_notice_context`）的侧表读口；没有行返回 None。"""
        row = self._fetchone(
            'SELECT payload_json FROM node_notice_ledgers WHERE node_id = ?',
            (str(node_id or '').strip(),),
        )
        if row is None:
            return None
        try:
            parsed = json.loads(row['payload_json'])
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None

    def upsert_node_notice_ledger(self, node_id: str, payload: dict[str, Any], updated_at: str) -> None:
        self._upsert(
            'node_notice_ledgers',
            ['node_id', 'updated_at', 'payload_json'],
            [
                str(node_id or '').strip(),
                str(updated_at or ''),
                json.dumps(payload, ensure_ascii=False),
            ],
            'node_id',
        )

    def node_has_inline_notice_ledger(self, node_id: str) -> bool:
        """节点行里是否还留着没迁走的通知台账；窄读，不解析整行。"""
        row = self._fetchone(
            "SELECT 1 AS hit FROM nodes WHERE node_id = ? "
            "AND json_extract(payload_json, '$.metadata.append_notice_context') IS NOT NULL",
            (str(node_id or '').strip(),),
        )
        return row is not None

    def delete_nodes(self, node_ids: list[str]) -> None:
        normalized_ids = [str(node_id or '').strip() for node_id in list(node_ids or []) if str(node_id or '').strip()]
        if not normalized_ids:
            return
        placeholders = ', '.join('?' for _ in normalized_ids)
        def operation(conn: sqlite3.Connection) -> None:
            conn.execute(f'DELETE FROM task_runtime_frames WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_model_calls WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_node_tool_results WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_node_details WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_node_pauses WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_node_resume_intents WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_error_logs WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_node_rounds WHERE parent_node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM task_nodes WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM node_notice_ledgers WHERE node_id IN ({placeholders})', tuple(normalized_ids))
            conn.execute(f'DELETE FROM nodes WHERE node_id IN ({placeholders})', tuple(normalized_ids))

        self._run_write(operation)

    def update_node(self, node_id: str, mutator) -> NodeRecord | None:
        def operation(conn: sqlite3.Connection) -> NodeRecord | None:
            row = conn.execute('SELECT payload_json FROM nodes WHERE node_id = ?', (node_id,)).fetchone()
            if row is None:
                return None
            record = self._parse(row['payload_json'], NodeRecord)
            updated = mutator(record)
            self._upsert_conn(
                conn,
                'nodes',
                ['node_id', 'task_id', 'parent_node_id', 'root_node_id', 'depth', 'status', 'created_at', 'updated_at', 'payload_json'],
                [
                    updated.node_id,
                    updated.task_id,
                    updated.parent_node_id,
                    updated.root_node_id,
                    updated.depth,
                    updated.status,
                    updated.created_at,
                    updated.updated_at,
                    updated.model_dump_json(),
                ],
                'node_id',
            )
            return updated
        return self._run_write(operation)

    def upsert_artifact(self, record: TaskArtifactRecord) -> TaskArtifactRecord:
        self._upsert(
            'artifacts',
            ['artifact_id', 'task_id', 'node_id', 'created_at', 'payload_json'],
            [record.artifact_id, record.task_id, record.node_id, record.created_at, record.model_dump_json()],
            'artifact_id',
        )
        return record

    def get_artifact(self, artifact_id: str) -> TaskArtifactRecord | None:
        row = self._fetchone('SELECT payload_json FROM artifacts WHERE artifact_id = ?', (artifact_id,))
        return self._parse(row['payload_json'], TaskArtifactRecord) if row else None

    def list_artifacts(self, task_id: str) -> list[TaskArtifactRecord]:
        rows = self._fetchall('SELECT payload_json FROM artifacts WHERE task_id = ? ORDER BY created_at ASC, artifact_id ASC', (task_id,))
        return [self._parse(row['payload_json'], TaskArtifactRecord) for row in rows]

    def find_artifact_dedupe_candidates(self, task_id: str, content_hash: str) -> list[sqlite3.Row]:
        """正文查重的候选集：把哈希比较下推到 SQL，不在 Python 里遍历整任务 artifact。

        旧写法 `list_artifact_dedupe_rows(task_id)` 每写一份正文就把该任务**全部**行取回
        （实盘 8,563 行 / 8.10 MB：SQL 66 ms，但 Python 循环里遇到 `content_hash` 为空的存量行
        会 `_legacy_content_hash` 把那份文件整个读回来算哈希——984 行实测外推 ≈ 2.2 s，
        正是长块榜上 `fetchall:artifacts[from=_find_existing_text_artifact]` 2,246.9 / 2,326.4 ms
        的来源，也对应 09:36:42 那拍 2,519 ms 的事件循环滞后）。

        仍然把"没有哈希的行"带进候选集（`content_hash=''`）：那类行由回填任务
        （`backfill_missing_content_hashes`）补上哈希，补上之前判等必须照旧保守——
        宁可多读一次文件，不能把同一份正文存成两件。走主读连接：这个结果决定要不要落新文件，
        属写侧判定（轻读连接不能用于判定，见 `memory` 任务 #24）。
        """
        return list(
            self._fetchall(
                "SELECT artifact_id, "
                "json_extract(payload_json, '$.path') AS path, "
                "json_extract(payload_json, '$.content_hash') AS content_hash, "
                "json_extract(payload_json, '$.size_bytes') AS size_bytes, "
                "json_extract(payload_json, '$.content_encoding') AS content_encoding "
                "FROM artifacts "
                "WHERE task_id = ? AND (coalesce(json_extract(payload_json, '$.content_hash'), '') = ? "
                "OR coalesce(json_extract(payload_json, '$.content_hash'), '') = '') "
                "ORDER BY created_at ASC, artifact_id ASC",
                (str(task_id or '').strip(), str(content_hash or '').strip()),
            )
        )

    def list_artifacts_missing_content_hash(self, limit: int = 200) -> list[sqlite3.Row]:
        """全库找没有 content_hash 的 artifact 行（回填用），带 path/size/encoding。"""
        return list(
            self._fetchall(
                "SELECT artifact_id, task_id, "
                "json_extract(payload_json, '$.path') AS path, "
                "json_extract(payload_json, '$.size_bytes') AS size_bytes, "
                "json_extract(payload_json, '$.content_encoding') AS content_encoding "
                "FROM artifacts "
                "WHERE coalesce(json_extract(payload_json, '$.content_hash'), '') = '' "
                "ORDER BY artifact_id ASC LIMIT ?",
                (max(1, int(limit or 200)),),
            )
        )

    def count_artifacts_missing_content_hash(self) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) AS c FROM artifacts "
            "WHERE coalesce(json_extract(payload_json, '$.content_hash'), '') = ''"
        )
        return int(row["c"]) if row is not None else 0

    def set_artifact_content_hash(self, artifact_id: str, content_hash: str) -> bool:
        """把算好的哈希写回 artifact 行：`content_hash` 的家在 payload 里，这里只补空不新增键。"""
        normalized_id = str(artifact_id or '').strip()
        normalized_hash = str(content_hash or '').strip()
        if not normalized_id or not normalized_hash:
            return False

        def operation(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "UPDATE artifacts SET payload_json = json_set(payload_json, '$.content_hash', ?) "
                "WHERE artifact_id = ? AND coalesce(json_extract(payload_json, '$.content_hash'), '') = ''",
                (normalized_hash, normalized_id),
            )
            return int(cursor.rowcount or 0) > 0

        return self._run_write(operation)

    def list_artifacts_for_node(self, task_id: str, node_id: str | None) -> list[TaskArtifactRecord]:
        """按 (task, node) 取 artifact 行；node_id 为空即任务级（NULL）。

        单例正文 artifact 的查重要走这条：`list_artifacts(task_id)` 会把整任务
        几百行读出来逐行 pydantic 解析，而它在每次帧写里都会被调用一次。
        """
        normalized_node_id = str(node_id or '').strip() or None
        rows = self._fetchall(
            'SELECT payload_json FROM artifacts WHERE task_id = ? AND node_id IS ? '
            'ORDER BY created_at ASC, artifact_id ASC',
            (task_id, normalized_node_id),
        )
        return [self._parse(row['payload_json'], TaskArtifactRecord) for row in rows]

    def delete_artifacts_by_ids(self, artifact_ids: list[str]) -> int:
        """按 id 批量删除 artifact 行（文件删除由调用方完成）。幂等；500/批防 SQL 变量上限。"""
        ids = sorted({str(item or '').strip() for item in (artifact_ids or []) if str(item or '').strip()})
        if not ids:
            return 0

        def operation(conn: sqlite3.Connection) -> int:
            deleted = 0
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                marks = ','.join('?' * len(batch))
                cursor = conn.execute(f'DELETE FROM artifacts WHERE artifact_id IN ({marks})', tuple(batch))
                deleted += int(cursor.rowcount or 0)
            return deleted

        return int(self._run_write(operation) or 0)

    def bump_task_disk_usage(self, task_id: str, delta_bytes: int) -> None:
        """磁盘治理（P1）增量记账：artifact/事件归档落盘时累加字节数（下限 0）。"""
        normalized_task_id = str(task_id or '').strip()
        delta = int(delta_bytes or 0)
        if not normalized_task_id or delta == 0:
            return
        updated_at = datetime.now().astimezone().isoformat(timespec='seconds')

        def operation(conn: sqlite3.Connection) -> None:
            conn.execute(
                'INSERT INTO task_disk_usage (task_id, total_bytes, updated_at) VALUES (?, MAX(0, ?), ?) '
                'ON CONFLICT(task_id) DO UPDATE SET total_bytes = MAX(0, total_bytes + ?), updated_at = ?',
                (normalized_task_id, delta, updated_at, delta, updated_at),
            )

        self._run_write(operation)

    def upsert_task_disk_usage(self, task_id: str, total_bytes: int, *, anchor: dict[str, Any] | None = None) -> None:
        """磁盘治理（P1）对账：以目录实测绝对值覆盖增量记账（每小时 + 终态各一次）。

        `anchor` 是这次对账用的字节锚点（见 `reconcile_task_detail_bytes`）；只在传进来时写，
        不传就保留原值——目录 bump 那条车道不带锚点。
        """
        normalized_task_id = str(task_id or '').strip()
        if not normalized_task_id:
            return
        updated_at = datetime.now().astimezone().isoformat(timespec='seconds')
        anchor_json = json.dumps(anchor, ensure_ascii=False, sort_keys=True) if anchor else ''

        def operation(conn: sqlite3.Connection) -> None:
            if anchor_json:
                conn.execute(
                    'INSERT INTO task_disk_usage (task_id, total_bytes, updated_at, db_anchor) '
                    'VALUES (?, MAX(0, ?), ?, ?) '
                    'ON CONFLICT(task_id) DO UPDATE SET total_bytes = MAX(0, excluded.total_bytes), '
                    'updated_at = excluded.updated_at, db_anchor = excluded.db_anchor',
                    (normalized_task_id, int(total_bytes or 0), updated_at, anchor_json),
                )
                return
            conn.execute(
                'INSERT INTO task_disk_usage (task_id, total_bytes, updated_at) VALUES (?, MAX(0, ?), ?) '
                'ON CONFLICT(task_id) DO UPDATE SET total_bytes = MAX(0, excluded.total_bytes), updated_at = excluded.updated_at',
                (normalized_task_id, int(total_bytes or 0), updated_at),
            )
        self._run_write(operation)

    def get_task_disk_usages(self, task_ids: list[str] | None = None) -> dict[str, int]:
        rows = self._fetchall_light('SELECT task_id, total_bytes FROM task_disk_usage')
        usage = {str(row['task_id']): int(row['total_bytes'] or 0) for row in rows}
        if task_ids is None:
            return usage
        wanted = {str(item or '').strip() for item in task_ids if str(item or '').strip()}
        return {key: value for key, value in usage.items() if key in wanted}

    def get_task_disk_usage(self, task_id: str) -> int:
        """单任务点查（索引命中，供 WS summary payload 等高频路径；无记账返回 0）。"""
        normalized_task_id = str(task_id or '').strip()
        if not normalized_task_id:
            return 0
        row = self._fetchone_light('SELECT total_bytes FROM task_disk_usage WHERE task_id = ?', (normalized_task_id,))
        return int(row['total_bytes'] or 0) if row is not None else 0

    # ------------------------------------------------------------------
    # 磁盘治理（P3）：终态任务大行裁剪与维护窗口记账。
    # 裁剪口径按任务（终态且 finished_at/updated_at 早于 cutoff），一次裁掉该任务
    # 在五张大行表里的全部行；error_logs、tasks/nodes 结构、task_events 行永久保留。
    # event-history 只存 live.patch 单份最新快照（write_task_live_snapshot），
    # 无保留期清理链路；孤儿目录由 _sweep_orphan_event_history_dirs 清扫。
    # ------------------------------------------------------------------

    _DETAIL_PRUNE_TABLES = (
        'task_model_calls',
        'task_runtime_frames',
        'task_node_tool_results',
        'task_node_rounds',
        'task_node_details',
    )

    # 平铺正文列在 payload_json 里已有同名键，读侧一律只 SELECT payload_json，
    # 这些列零读者；存量库打开时删掉。列一律不在任何索引/约束里。
    _LEGACY_BODY_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
        ('task_node_details', (
            'input_text',
            'input_ref',
            'output_text',
            'output_ref',
            'check_result',
            'check_result_ref',
            'final_output',
            'final_output_ref',
            'failure_reason',
            'prompt_summary',
            'execution_trace_ref',
        )),
        ('task_node_tool_results', (
            'tool_name',
            'arguments_text',
            'status',
            'started_at',
            'finished_at',
            'elapsed_seconds',
            'output_preview_text',
            'output_ref',
            'ephemeral',
        )),
    )

    _PRUNABLE_TASK_SUBQUERY = (
        "SELECT task_id FROM tasks WHERE status IN ('success','failed') "
        "AND COALESCE(NULLIF(json_extract(payload_json, '$.finished_at'), ''), updated_at) < ?"
    )

    def count_prunable_rows(self, before_iso: str) -> dict[str, int]:
        cutoff = str(before_iso or '')
        counts: dict[str, int] = {}
        for table in self._DETAIL_PRUNE_TABLES:
            try:
                row = self._fetchone(
                    f'SELECT COUNT(*) AS n FROM {table} WHERE task_id IN ({self._PRUNABLE_TASK_SUBQUERY})',
                    (cutoff,),
                )
                counts[table] = int(row['n'] or 0) if row else 0
            except sqlite3.Error:
                counts[table] = 0
        return counts

    def prune_task_detail_rows(self, before_iso: str, *, batch: int = 200) -> dict[str, Any]:
        """裁掉早于 cutoff 的终态任务在五张大行表里的行；返回 {task_count, deleted}。"""
        cutoff = str(before_iso or '')
        limit = max(1, int(batch or 200))

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            rows = conn.execute(
                f'{self._PRUNABLE_TASK_SUBQUERY} ORDER BY updated_at ASC LIMIT ?',
                (cutoff, limit),
            ).fetchall()
            ids = [str(row['task_id']) for row in rows if str(row['task_id'] or '').strip()]
            if not ids:
                return {'task_count': 0, 'deleted': {}}
            marks = ','.join('?' * len(ids))
            deleted: dict[str, int] = {}
            for table in self._DETAIL_PRUNE_TABLES:
                cursor = conn.execute(
                    f'DELETE FROM {table} WHERE task_id IN ({marks})',
                    tuple(ids),
                )
                deleted[table] = int(cursor.rowcount or 0)
            return {'task_count': len(ids), 'deleted': deleted}

        result = self._run_write(operation)
        # 事务外做被动 checkpoint（事务内不允许），把 WAL 页尽量还给主库。
        try:
            self._conn.execute('PRAGMA wal_checkpoint(PASSIVE)')
        except sqlite3.Error:
            pass
        return dict(result or {'task_count': 0, 'deleted': {}})

    def _sweep_orphan_event_history_dirs(self, *, grace_seconds: float) -> int:
        """清扫 tasks 表已无对应行的 event-history 目录（删除链路失败残留）。

        mtime 早于宽限期才删，保护刚创建尚未落库的新任务目录；global 桶不删。
        """
        if not self._event_history_dir.exists():
            return 0
        known = {self._safe_path_component(str(row['task_id'] or '')) for row in (self._fetchall('SELECT task_id FROM tasks') or [])}
        known.add('global')
        now = time.time()
        removed = 0
        try:
            entries = list(self._event_history_dir.iterdir())
        except OSError:
            return 0
        for entry in entries:
            if not entry.is_dir() or entry.name in known:
                continue
            try:
                if now - entry.stat().st_mtime < max(0.0, float(grace_seconds)):
                    continue
            except OSError:
                continue
            if remove_tree(entry):
                removed += 1
        return removed

    def claim_maintenance_run(self, key: str, *, min_interval_seconds: float, detail: str = '') -> bool:
        """维护窗口跨进程防重：距上次不足 min_interval_seconds 返回 False。"""
        normalized_key = str(key or '').strip()
        if not normalized_key:
            return False
        now_text = datetime.now().astimezone().isoformat(timespec='seconds')
        interval = max(0.0, float(min_interval_seconds or 0.0))

        def operation(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                'SELECT last_run_at FROM maintenance_runs WHERE maintenance_key = ?',
                (normalized_key,),
            ).fetchone()
            if row is None:
                conn.execute(
                    'INSERT INTO maintenance_runs (maintenance_key, last_run_at, detail) VALUES (?, ?, ?)',
                    (normalized_key, now_text, str(detail or '')),
                )
                return True
            last_text = str(row['last_run_at'] or '').strip()
            if last_text and interval > 0.0:
                try:
                    last_dt = datetime.fromisoformat(last_text)
                    now_dt = datetime.fromisoformat(now_text)
                    if (now_dt - last_dt).total_seconds() < interval:
                        return False
                except ValueError:
                    pass
            conn.execute(
                'UPDATE maintenance_runs SET last_run_at = ?, detail = ? WHERE maintenance_key = ?',
                (now_text, str(detail or ''), normalized_key),
            )
            return True

        return bool(self._run_write(operation))

    # ------------------------------------------------------------------
    # 删除台账：先记账后删除。守卫迟到写复活（事件/摘要 outbox/快照覆盖写），
    # 崩溃后凭 wiped=0 由 sweep 幂等补偿；台账行自身按保留期过期删除，
    # 不允许成为新的"无条件永久保留"。
    # ------------------------------------------------------------------

    def record_task_delete(self, task_id: str, *, reason: str, deliverables_exported: int = 0) -> None:
        normalized = str(task_id or '').strip()
        if not normalized:
            return
        now_text = datetime.now().astimezone().isoformat(timespec='seconds')

        def operation(conn: sqlite3.Connection) -> None:
            # 冲突时保留原 deleted_at：过期时钟不被补偿重放重置。
            conn.execute(
                'INSERT INTO task_delete_ledger (task_id, reason, deleted_at, deliverables_exported, wiped) '
                'VALUES (?, ?, ?, ?, 0) '
                'ON CONFLICT(task_id) DO UPDATE SET reason=excluded.reason, '
                'deliverables_exported=MAX(task_delete_ledger.deliverables_exported, excluded.deliverables_exported), '
                'wiped=0',
                (normalized, str(reason or ''), now_text, max(0, int(deliverables_exported or 0))),
            )
        self._run_write(operation)

    def mark_task_delete_wiped(self, task_id: str) -> None:
        normalized = str(task_id or '').strip()
        if not normalized:
            return

        def operation(conn: sqlite3.Connection) -> None:
            conn.execute(
                'UPDATE task_delete_ledger SET wiped = 1 WHERE task_id = ?',
                (normalized,),
            )
        self._run_write(operation)

    def is_task_deleted(self, task_id: str) -> bool:
        normalized = str(task_id or '').strip()
        if not normalized:
            return False
        return self._fetchone(
            'SELECT 1 AS hit FROM task_delete_ledger WHERE task_id = ?', (normalized,),
        ) is not None

    def list_task_delete_ledger_rows(
        self,
        *,
        wiped: int | None = None,
        older_than_iso: str = '',
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        predicates = ['1 = 1']
        params: list[object] = []
        if wiped is not None:
            predicates.append('wiped = ?')
            params.append(1 if wiped else 0)
        if str(older_than_iso or '').strip():
            predicates.append("deleted_at <> '' AND deleted_at < ?")
            params.append(str(older_than_iso).strip())
        params.append(max(1, int(limit or 200)))
        rows = self._fetchall(
            'SELECT task_id, reason, deleted_at, deliverables_exported, wiped FROM task_delete_ledger '
            f'WHERE {" AND ".join(predicates)} ORDER BY deleted_at ASC LIMIT ?',
            tuple(params),
        )
        return [
            {
                'task_id': str(row['task_id'] or ''),
                'reason': str(row['reason'] or ''),
                'deleted_at': str(row['deleted_at'] or ''),
                'deliverables_exported': int(row['deliverables_exported'] or 0),
                'wiped': int(row['wiped'] or 0),
            }
            for row in rows or []
        ]

    def delete_task_delete_ledger_row(self, task_id: str) -> None:
        normalized = str(task_id or '').strip()
        if not normalized:
            return

        def operation(conn: sqlite3.Connection) -> None:
            conn.execute('DELETE FROM task_delete_ledger WHERE task_id = ?', (normalized,))
        self._run_write(operation)

    def sum_task_detail_bytes(self, task_ids: list[str]) -> dict[str, int]:
        """按任务汇总五张明细大行表的 payload 字节数。

        精确重扫口径，只在锚点建立/过期/少行时走；小时级常态走 `reconcile_task_detail_bytes`
        的水位增量。这值是任务大小展示与人工删除判断的输入，不是任何裁剪的判据
        （`prune_task_detail_rows` 按 age cutoff，且默认停用）。
        详情表去重前同一正文按列与 payload 重复计数，所以本值（以及 `task_disk_usage` 里的
        DB 分量）在去重后低于磁盘上的历史占用，不能用来推断收缩量。

        **"五表都有 task_id 索引 ⇒ 代价可控"是错的**（原来这句话在这个 docstring 里）。
        `SUM(LENGTH(payload_json))` 必须把每个 payload 的页真读一遍，索引帮不上。实盘在跑任务
        `task:1d9cddf9858e` 的 DB 份额 **467.01 MB**（tool_results 353.76 MB / 64,945 行、
        model_calls 101.50 MB / 39,536 行、details 迁移后 11.14 MB / 1,011 行、frames 3.58 MB）：
        页热时整任务重扫 782 ms + 163 ms，冷页实测 **55,602 ms / 12,956 ms**。
        """
        ids = [str(item or '').strip() for item in task_ids or [] if str(item or '').strip()]
        if not ids:
            return {}
        totals: dict[str, int] = {item: 0 for item in ids}
        marks = ','.join('?' * len(ids))
        conn = self._open_read_conn()
        try:
            try:
                conn.execute('PRAGMA busy_timeout=5000')
            except sqlite3.Error:
                pass
            for table in self._DETAIL_PRUNE_TABLES:
                sql = (
                    f'SELECT task_id, SUM(LENGTH(payload_json)) AS total FROM {table} '
                    f'WHERE task_id IN ({marks}) GROUP BY task_id'
                )
                started_at = datetime.now().astimezone().isoformat(timespec='seconds')
                started = time.perf_counter()
                try:
                    rows = conn.execute(sql, tuple(ids)).fetchall()
                except sqlite3.Error:
                    continue
                elapsed_ms = (time.perf_counter() - started) * 1000
                self._record_query_latency(
                    self._with_reader_lane(self._query_section('sqlite.query.fetchall', sql), elapsed_ms),
                    elapsed_ms,
                    started_at,
                )
                for row in rows or []:
                    key = str(row['task_id'] or '')
                    if key in totals:
                        totals[key] += int(row['total'] or 0)
        finally:
            conn.close()
        return totals

    # 字节锚点：只有这两张表真的大到必须增量（实盘在跑任务 tool_results 353.76 MB /
    # model_calls 98.46 MB），其余三张整任务重扫实测 45 ms 量级（details 11.14 MB /
    # frames 3.58 MB / rounds 0.07 MB），不值得为它们维护锚点。
    _BYTE_ANCHOR_TABLES = ('task_node_tool_results', 'task_model_calls')
    _BYTE_INLINE_TABLES = ('task_runtime_frames', 'task_node_rounds', 'task_node_details')
    # 锚点最长存活时间：同一条 (task,node,tool_call) 的行会被 ON CONFLICT 原地改写
    # （`upsert_task_node_tool_result`，log_service 两处调用），改写不改 rowid 也不改行数，
    # 水位增量看不见它。这个窗口就是那条盲区的全部长度。
    _BYTE_ANCHOR_MAX_AGE_SECONDS = 24 * 3600

    def read_task_disk_anchor(self, task_id: str) -> dict[str, Any]:
        normalized_task_id = str(task_id or '').strip()
        if not normalized_task_id:
            return {}
        row = self._fetchone(
            'SELECT db_anchor FROM task_disk_usage WHERE task_id = ?',
            (normalized_task_id,),
        )
        if row is None:
            return {}
        raw = str(row['db_anchor'] or '').strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}

    def reconcile_task_detail_bytes(self, task_id: str, anchor: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
        """返回 (这条任务的 DB 份额字节, 新锚点, 模式)。

        锚点可用（两张大表都没少行、锚点没过期）⇒ 大表只读 `rowid > 水位` 的新行，小表整任务重扫；
        否则 ⇒ 走 `sum_task_detail_bytes` 精确重锚。增量口径的实测形状：最近 2,000 行只触
        13.45 MB / 35.7 ms，而整任务重扫是 367.24 MB / 782 ms（冷页 55,602 ms）。

        模式串是给自己看的：`mode=delta|exact` 加每小时一行的日志，就是这条车道在实盘的取证。
        """
        normalized_task_id = str(task_id or '').strip()
        if not normalized_task_id:
            return 0, {}, 'empty'
        started = time.perf_counter()
        started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        conn = self._open_read_conn()
        try:
            try:
                conn.execute('PRAGMA busy_timeout=5000')
            except sqlite3.Error:
                pass
            counts: dict[str, int] = {}
            for table in self._BYTE_ANCHOR_TABLES:
                counts[table] = int(
                    conn.execute(
                        f'SELECT COUNT(*) AS c FROM {table} WHERE task_id = ?',
                        (normalized_task_id,),
                    ).fetchone()[0] or 0
                )
            small_bytes = 0
            for table in self._BYTE_INLINE_TABLES:
                row = conn.execute(
                    f'SELECT COALESCE(SUM(LENGTH(payload_json)), 0) AS total FROM {table} WHERE task_id = ?',
                    (normalized_task_id,),
                ).fetchone()
                small_bytes += int(row['total'] or 0)

            anchor_rows = dict(anchor.get('rows') or {})
            anchor_marks = dict(anchor.get('marks') or {})
            anchored_at = str(anchor.get('anchored_at') or '').strip()
            big_bytes = anchor.get('big_bytes')
            expired = True
            if anchored_at:
                try:
                    age = (datetime.now().astimezone() - datetime.fromisoformat(anchored_at)).total_seconds()
                    expired = age > self._BYTE_ANCHOR_MAX_AGE_SECONDS
                except ValueError:
                    expired = True
            usable = (
                isinstance(big_bytes, (int, float))
                and bool(anchor_marks)
                and not expired
                and all(int(anchor_rows.get(table, -1)) <= counts[table] for table in self._BYTE_ANCHOR_TABLES)
            )
            if not usable:
                totals = self.sum_task_detail_bytes([normalized_task_id])
                db_bytes = int(totals.get(normalized_task_id) or 0)
                marks = {}
                for table in self._BYTE_ANCHOR_TABLES:
                    row = conn.execute(
                        f'SELECT COALESCE(MAX(rowid), 0) AS m FROM {table} WHERE task_id = ?',
                        (normalized_task_id,),
                    ).fetchone()
                    marks[table] = int(row['m'] or 0)
                new_anchor = {
                    'big_bytes': db_bytes - small_bytes,
                    'rows': dict(counts),
                    'marks': marks,
                    'anchored_at': datetime.now().astimezone().isoformat(timespec='seconds'),
                }
                mode = 'exact'
                scanned_rows = -1
            else:
                big_total = int(big_bytes or 0)
                marks_new: dict[str, int] = {}
                scanned_rows = 0
                for table in self._BYTE_ANCHOR_TABLES:
                    mark = int(anchor_marks.get(table) or 0)
                    row = conn.execute(
                        f'SELECT COALESCE(SUM(LENGTH(payload_json)), 0) AS total, '
                        f'COALESCE(MAX(rowid), ?) AS max_rowid, COUNT(*) AS c '
                        f'FROM {table} WHERE task_id = ? AND rowid > ?',
                        (mark, normalized_task_id, mark),
                    ).fetchone()
                    big_total += int(row['total'] or 0)
                    scanned_rows += int(row['c'] or 0)
                    marks_new[table] = max(mark, int(row['max_rowid'] or 0))
                db_bytes = big_total + small_bytes
                new_anchor = {
                    'big_bytes': big_total,
                    'rows': dict(counts),
                    'marks': marks_new,
                    'anchored_at': anchored_at,
                }
                mode = 'delta'
        finally:
            conn.close()
        elapsed_ms = (time.perf_counter() - started) * 1000
        self._record_query_latency(
            self._with_reader_lane(f'sqlite.query.task_detail_bytes[{mode}]', elapsed_ms),
            elapsed_ms,
            started_at,
        )
        new_anchor['last'] = {'mode': mode, 'db_bytes': db_bytes, 'scanned_rows': scanned_rows, 'elapsed_ms': round(elapsed_ms, 1)}
        return db_bytes, new_anchor, mode

    def delete_task(self, task_id: str) -> None:
        def operation(conn: sqlite3.Connection) -> None:
            conn.execute('DELETE FROM task_projection_meta WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_node_rounds WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_runtime_frames WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_node_tool_results WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_node_details WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_nodes WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_model_calls WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_runtime_meta WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_node_pauses WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_node_resume_intents WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_node_timers WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_error_logs WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_commands WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_terminal_outbox WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_stall_outbox WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_distribution_error_outbox WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_summary_outbox WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_node_notifications WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_message_distribution_epochs WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_events WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM artifacts WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM task_disk_usage WHERE task_id = ?', (task_id,))
            conn.execute("DELETE FROM heartbeat_node_retry_state WHERE task_id = ?", (task_id,))
            conn.execute('DELETE FROM nodes WHERE task_id = ?', (task_id,))
            conn.execute('DELETE FROM tasks WHERE task_id = ?', (task_id,))
        self._run_write(operation)


    def upsert_task_node_pause(
        self,
        *,
        task_id: str,
        node_id: str,
        pause_reason: str,
        remark: str = '',
        delivered: bool = False,
        created_at: str,
        updated_at: str,
    ) -> TaskNodePauseRecord:
        task_id = str(task_id or '').strip()
        node_id = str(node_id or '').strip()
        pause_reason = str(pause_reason or '').strip().lower()
        remark = str(remark or '')
        def operation(conn: sqlite3.Connection) -> TaskNodePauseRecord:
            conn.execute(
                'INSERT INTO task_node_pauses (task_id, node_id, pause_reason, remark, delivered, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(node_id) DO UPDATE SET task_id=excluded.task_id, pause_reason=excluded.pause_reason, '
                'remark=excluded.remark, delivered=excluded.delivered, updated_at=excluded.updated_at',
                (task_id, node_id, pause_reason, remark, 1 if delivered else 0, str(created_at or ''), str(updated_at or '')),
            )
            row = conn.execute('SELECT id, task_id, node_id, pause_reason, remark, delivered, created_at, updated_at FROM task_node_pauses WHERE node_id = ?', (node_id,)).fetchone()
            return TaskNodePauseRecord(
                id=int(row['id'] or 0), task_id=str(row['task_id'] or ''), node_id=str(row['node_id'] or ''),
                pause_reason=str(row['pause_reason'] or ''), remark=str(row['remark'] or ''), delivered=bool(row['delivered']),
                created_at=str(row['created_at'] or ''), updated_at=str(row['updated_at'] or ''),
            )
        return self._run_write(operation)

    def get_task_node_pause(self, node_id: str) -> TaskNodePauseRecord | None:
        row = self._fetchone(
            'SELECT id, task_id, node_id, pause_reason, remark, delivered, created_at, updated_at FROM task_node_pauses WHERE node_id = ?',
            (str(node_id or '').strip(),),
        )
        if row is None:
            return None
        return TaskNodePauseRecord(
            id=int(row['id'] or 0), task_id=str(row['task_id'] or ''), node_id=str(row['node_id'] or ''),
            pause_reason=str(row['pause_reason'] or ''), remark=str(row['remark'] or ''), delivered=bool(row['delivered']),
            created_at=str(row['created_at'] or ''), updated_at=str(row['updated_at'] or ''),
        )

    def list_task_node_pauses(self, task_id: str) -> list[TaskNodePauseRecord]:
        rows = self._fetchall(
            'SELECT id, task_id, node_id, pause_reason, remark, delivered, created_at, updated_at FROM task_node_pauses WHERE task_id = ? ORDER BY created_at ASC, id ASC',
            (str(task_id or '').strip(),),
        )
        return [TaskNodePauseRecord(
            id=int(row['id'] or 0), task_id=str(row['task_id'] or ''), node_id=str(row['node_id'] or ''),
            pause_reason=str(row['pause_reason'] or ''), remark=str(row['remark'] or ''), delivered=bool(row['delivered']),
            created_at=str(row['created_at'] or ''), updated_at=str(row['updated_at'] or ''),
        ) for row in rows]

    def count_task_node_pauses(self, *, undelivered_only: bool = False) -> int:
        """全库暂停台账条数（概览的"等人处置"读数）。

        `list_task_node_pauses` 是按任务读的；概览只要一个全局数，走 COUNT 不建行。
        """
        sql = 'SELECT COUNT(*) AS total FROM task_node_pauses'
        if undelivered_only:
            sql += ' WHERE delivered = 0'
        row = self._fetchone_light(sql)
        return int(row['total']) if row is not None else 0

    def delete_task_node_pause(self, node_id: str) -> None:
        self._execute_write('DELETE FROM task_node_pauses WHERE node_id = ?', (str(node_id or '').strip(),))

    def delete_task_node_pauses_for_task(self, task_id: str) -> None:
        """任务结案时整批退休暂停台账。

        暂停行是"这颗节点现在还停着、等人处置"的活状态：投递判据要求节点
        `status='in_progress'`，异常暂停补发也要求节点仍带暂停位。节点或任务一旦终态，
        这些行既不会被任何车道读成待办，又会让节点详情挂着一句过期备注。失败原因与
        错误原文另有 `task_error_logs` 承载，不靠这张表留史。
        """
        self._execute_write('DELETE FROM task_node_pauses WHERE task_id = ?', (str(task_id or '').strip(),))

    def mark_task_node_pause_delivered(self, pause_id: int) -> None:
        self._execute_write('UPDATE task_node_pauses SET delivered = 1, updated_at = ? WHERE id = ?', (datetime.now().astimezone().isoformat(timespec='microseconds'), int(pause_id or 0)))

    def mark_pause_delivered(self, pause_id: int) -> None:
        self.mark_task_node_pause_delivered(pause_id)

    # --- 节点 resume 持久意图 -------------------------------------------------------
    # 意图是"下一次任务拾取必须消费"的持久请求，不是时间 TTL：worker 离线时保留，
    # 任务终态/取消/节点终态时由清理点删除。`claimed` 只是消费中的领取凭证，
    # 超过 stale 窗口未落定说明消费进程死了，下一个拾取可以重新领取。
    _RESUME_CLAIM_STALE_SECONDS = 120

    @staticmethod
    def _parse_task_node_resume_intent(row: Any) -> TaskNodeResumeIntentRecord:
        return TaskNodeResumeIntentRecord(
            node_id=str(row['node_id'] or ''),
            task_id=str(row['task_id'] or ''),
            command_id=str(row['command_id'] or ''),
            state=str(row['state'] or 'pending'),
            outcome=str(row['outcome'] or ''),
            reason=str(row['reason'] or ''),
            requested_at=str(row['requested_at'] or ''),
            updated_at=str(row['updated_at'] or ''),
            consumed_at=str(row['consumed_at'] or ''),
        )

    def upsert_task_node_resume_intent(
        self,
        *,
        task_id: str,
        node_id: str,
        command_id: str = '',
        requested_at: str,
        updated_at: str,
    ) -> TaskNodeResumeIntentRecord:
        """写入/刷新一次点名 resume；任何既有状态都被新请求重置为 `pending`。"""

        def operation(conn: sqlite3.Connection) -> TaskNodeResumeIntentRecord:
            conn.execute(
                'INSERT INTO task_node_resume_intents '
                '(node_id, task_id, command_id, state, outcome, reason, requested_at, updated_at, consumed_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(node_id) DO UPDATE SET task_id=excluded.task_id, command_id=excluded.command_id, '
                "state='pending', outcome='', reason='', requested_at=excluded.requested_at, "
                "updated_at=excluded.updated_at, consumed_at=''",
                (
                    str(node_id or '').strip(),
                    str(task_id or '').strip(),
                    str(command_id or ''),
                    'pending',
                    '',
                    '',
                    str(requested_at or ''),
                    str(updated_at or ''),
                    '',
                ),
            )
            row = conn.execute(
                'SELECT node_id, task_id, command_id, state, outcome, reason, requested_at, updated_at, consumed_at '
                'FROM task_node_resume_intents WHERE node_id = ?',
                (str(node_id or '').strip(),),
            ).fetchone()
            return self._parse_task_node_resume_intent(row)
        return self._run_write(operation)

    def get_task_node_resume_intent(self, node_id: str) -> TaskNodeResumeIntentRecord | None:
        row = self._fetchone(
            'SELECT node_id, task_id, command_id, state, outcome, reason, requested_at, updated_at, consumed_at '
            'FROM task_node_resume_intents WHERE node_id = ?',
            (str(node_id or '').strip(),),
        )
        return self._parse_task_node_resume_intent(row) if row is not None else None

    def list_due_task_node_resume_intents(self, task_id: str, *, now: str) -> list[TaskNodeResumeIntentRecord]:
        """待消费意图：`pending`，加上超过领取窗口仍未落定的 `claimed`。"""
        stale_floor = str(now or '')
        try:
            stale_floor = (
                datetime.fromisoformat(str(now))
                - timedelta(seconds=self._RESUME_CLAIM_STALE_SECONDS)
            ).isoformat(timespec='microseconds')
        except (TypeError, ValueError):
            pass
        rows = self._fetchall(
            'SELECT node_id, task_id, command_id, state, outcome, reason, requested_at, updated_at, consumed_at '
            "FROM task_node_resume_intents WHERE task_id = ? AND (state = 'pending' "
            "OR (state = 'claimed' AND (consumed_at = '' OR consumed_at <= ?))) "
            'ORDER BY requested_at ASC, node_id ASC',
            (str(task_id or '').strip(), stale_floor),
        )
        return [self._parse_task_node_resume_intent(row) for row in rows]

    def claim_task_node_resume_intent(
        self,
        node_id: str,
        *,
        claimed_at: str,
    ) -> TaskNodeResumeIntentRecord | None:
        """条件领取：只有真正把 `pending`（或过期 `claimed`）翻成 `claimed` 的那一方拿到。"""
        normalized_node_id = str(node_id or '').strip()
        current = str(claimed_at or '')
        stale_floor = current
        try:
            stale_floor = (
                datetime.fromisoformat(current)
                - timedelta(seconds=self._RESUME_CLAIM_STALE_SECONDS)
            ).isoformat(timespec='microseconds')
        except (TypeError, ValueError):
            pass

        def operation(conn: sqlite3.Connection) -> TaskNodeResumeIntentRecord | None:
            row = conn.execute(
                'UPDATE task_node_resume_intents SET state = ?, consumed_at = ?, updated_at = ? '
                "WHERE node_id = ? AND (state = 'pending' "
                "OR (state = 'claimed' AND (consumed_at = '' OR consumed_at <= ?))) "
                'RETURNING node_id, task_id, command_id, state, outcome, reason, requested_at, updated_at, consumed_at',
                ('claimed', current, current, normalized_node_id, stale_floor),
            ).fetchone()
            return self._parse_task_node_resume_intent(row) if row is not None else None
        return self._run_write(operation)

    def finish_task_node_resume_intent(
        self,
        *,
        node_id: str,
        command_id: str,
        state: str,
        outcome: str,
        reason: str = '',
        finished_at: str,
    ) -> bool:
        """落定本次领取；期间若已有更新的 resume 请求（command_id 变了）则不覆盖。"""
        normalized_state = str(state or 'applied').strip().lower()
        if normalized_state not in {'applied', 'failed'}:
            normalized_state = 'applied'
        row = self._fetchone(
            'SELECT command_id FROM task_node_resume_intents WHERE node_id = ?',
            (str(node_id or '').strip(),),
        )
        if row is None:
            return False
        if str(row['command_id'] or '') != str(command_id or ''):
            return False
        self._execute_write(
            "UPDATE task_node_resume_intents SET state = ?, outcome = ?, reason = ?, updated_at = ? "
            "WHERE node_id = ? AND state IN ('claimed', 'pending') AND command_id = ?",
            (
                normalized_state,
                str(outcome or ''),
                str(reason or ''),
                str(finished_at or ''),
                str(node_id or '').strip(),
                str(command_id or ''),
            ),
        )
        return True

    def delete_task_node_resume_intent(self, node_id: str) -> None:
        self._execute_write(
            'DELETE FROM task_node_resume_intents WHERE node_id = ?',
            (str(node_id or '').strip(),),
        )

    def delete_task_node_resume_intents_for_task(self, task_id: str) -> None:
        self._execute_write(
            'DELETE FROM task_node_resume_intents WHERE task_id = ?',
            (str(task_id or '').strip(),),
        )

    # --- 节点自设的一次性唤醒（`schedule_wake`）-------------------------------------
    # 领取凭证的有效期：投递一条唤醒要读节点行、写通知行、可能再拉一次 task actor，正常都在
    # 秒级完成。留 2 分钟是因为真正的窗口是"领了之后进程死了"——那时这条唤醒必须还能被下一个
    # 扫描领走，否则重启就把它吞了，而"重启也认"正是这张表存在的理由。
    _WAKE_CLAIM_STALE_MS = 120_000

    _NODE_TIMER_SELECT_COLUMNS = (
        'task_id, node_id, wake_at_ms, note, armed_at, claimed_by, claimed_at_ms, '
        'kind, schedule_kind, every_ms, cron_expr, tz'
    )

    def upsert_task_node_timer(
        self,
        *,
        task_id: str,
        node_id: str,
        wake_at_ms: int,
        note: str,
        armed_at: str,
        kind: str = 'once',
        schedule_kind: str = '',
        every_ms: int = 0,
        cron_expr: str = '',
        tz: str = '',
    ) -> TaskNodeTimerRecord:
        """设一份唤醒：同档（`kind`）每个节点只留最新一份，重新设连领取凭证一起清掉。

        一次性（`once`）与周期（`recurring`）是两档，PK 含 `kind`，互不覆盖。
        """
        normalized_kind = str(kind or 'once').strip() or 'once'

        def operation(conn: sqlite3.Connection) -> TaskNodeTimerRecord:
            conn.execute(
                'INSERT INTO task_node_timers '
                '(task_id, node_id, wake_at_ms, note, armed_at, claimed_by, claimed_at_ms, '
                'kind, schedule_kind, every_ms, cron_expr, tz) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(task_id, node_id, kind) DO UPDATE SET wake_at_ms=excluded.wake_at_ms, '
                'note=excluded.note, armed_at=excluded.armed_at, claimed_by=excluded.claimed_by, '
                'claimed_at_ms=excluded.claimed_at_ms, schedule_kind=excluded.schedule_kind, '
                'every_ms=excluded.every_ms, cron_expr=excluded.cron_expr, tz=excluded.tz',
                (
                    str(task_id or '').strip(),
                    str(node_id or '').strip(),
                    int(wake_at_ms or 0),
                    str(note or ''),
                    str(armed_at or ''),
                    '',
                    0,
                    normalized_kind,
                    str(schedule_kind or ''),
                    int(every_ms or 0),
                    str(cron_expr or ''),
                    str(tz or ''),
                ),
            )
            row = conn.execute(
                f'SELECT {self._NODE_TIMER_SELECT_COLUMNS} '
                'FROM task_node_timers WHERE task_id = ? AND node_id = ? AND kind = ?',
                (str(task_id or '').strip(), str(node_id or '').strip(), normalized_kind),
            ).fetchone()
            return self._parse_task_node_timer(row)
        return self._run_write(operation)

    def get_task_node_timer(
        self, task_id: str, node_id: str, kind: str = 'once',
    ) -> TaskNodeTimerRecord | None:
        row = self._fetchone(
            f'SELECT {self._NODE_TIMER_SELECT_COLUMNS} '
            'FROM task_node_timers WHERE task_id = ? AND node_id = ? AND kind = ?',
            (str(task_id or '').strip(), str(node_id or '').strip(), str(kind or 'once').strip() or 'once'),
        )
        return self._parse_task_node_timer(row) if row is not None else None

    def list_task_node_timers(self, task_id: str) -> list[TaskNodeTimerRecord]:
        rows = self._fetchall(
            f'SELECT {self._NODE_TIMER_SELECT_COLUMNS} '
            'FROM task_node_timers WHERE task_id = ? ORDER BY wake_at_ms ASC',
            (str(task_id or '').strip(),),
        )
        return [self._parse_task_node_timer(row) for row in rows]

    def claim_due_task_node_timers(
        self,
        *,
        now_ms: int,
        claimed_by: str,
        limit: int = 50,
    ) -> list[TaskNodeTimerRecord]:
        """领走到期的唤醒，只返回**这一条语句**翻成已领取的行。

        用 `RETURNING` 而不是"UPDATE 之后再 SELECT 我的凭证"：后者按
        `(claimed_by, claimed_at_ms)` 认行，同一毫秒内的两次扫描会把上一拍已经处理过的
        行再领一次——一条唤醒被投两次比丢一条更难查。过期凭证（`claimed_at_ms <= stale`）
        与未领取的行一起可领，覆盖"领了但进程死了"。
        """
        token = str(claimed_by or '').strip()
        if not token:
            return []
        current = int(now_ms or 0)
        stale_floor = current - self._WAKE_CLAIM_STALE_MS
        bound = max(1, int(limit or 50))
        claimable = '(claimed_by = ? OR claimed_at_ms <= ?)'

        def operation(conn: sqlite3.Connection) -> list[TaskNodeTimerRecord]:
            rows = conn.execute(
                'UPDATE task_node_timers SET claimed_by = ?, claimed_at_ms = ? '
                'WHERE rowid IN ('
                '  SELECT rowid FROM task_node_timers'
                f'   WHERE wake_at_ms <= ? AND {claimable}'
                '   ORDER BY wake_at_ms ASC LIMIT ?'
                f') AND {claimable} '
                f'RETURNING {self._NODE_TIMER_SELECT_COLUMNS}',
                (
                    token, current,
                    current, '', stale_floor, bound,
                    '', stale_floor,
                ),
            ).fetchall()
            return [self._parse_task_node_timer(row) for row in rows]
        return self._run_write(operation)

    def delete_task_node_timer(self, *, task_id: str, node_id: str, kind: str = 'once') -> None:
        self._execute_write(
            'DELETE FROM task_node_timers WHERE task_id = ? AND node_id = ? AND kind = ?',
            (str(task_id or '').strip(), str(node_id or '').strip(), str(kind or 'once').strip() or 'once'),
        )

    def rearm_task_node_timer(
        self, *, task_id: str, node_id: str, kind: str, wake_at_ms: int,
    ) -> TaskNodeTimerRecord | None:
        """周期档投递成功后重臂到下一跳：更新时刻、清领取凭证，递推参数不动。

        与 upsert 分开是为了不误清 `schedule_kind` / `every_ms` / `cron_expr` / `tz`——
        重臂只换"下一次什么时候响"，不换"按什么节奏响"。
        """
        normalized_kind = str(kind or 'once').strip() or 'once'

        def operation(conn: sqlite3.Connection) -> TaskNodeTimerRecord | None:
            conn.execute(
                'UPDATE task_node_timers SET wake_at_ms = ?, claimed_by = ?, claimed_at_ms = ? '
                'WHERE task_id = ? AND node_id = ? AND kind = ?',
                (
                    int(wake_at_ms or 0), '', 0,
                    str(task_id or '').strip(), str(node_id or '').strip(), normalized_kind,
                ),
            )
            row = conn.execute(
                f'SELECT {self._NODE_TIMER_SELECT_COLUMNS} '
                'FROM task_node_timers WHERE task_id = ? AND node_id = ? AND kind = ?',
                (str(task_id or '').strip(), str(node_id or '').strip(), normalized_kind),
            ).fetchone()
            return self._parse_task_node_timer(row) if row is not None else None
        return self._run_write(operation)

    @staticmethod
    def _parse_task_node_timer(row: Any) -> TaskNodeTimerRecord:
        return TaskNodeTimerRecord(
            task_id=str(row['task_id'] or ''),
            node_id=str(row['node_id'] or ''),
            wake_at_ms=int(row['wake_at_ms'] or 0),
            note=str(row['note'] or ''),
            armed_at=str(row['armed_at'] or ''),
            claimed_by=str(row['claimed_by'] or ''),
            claimed_at_ms=int(row['claimed_at_ms'] or 0),
            kind=str(row['kind'] or 'once'),
            schedule_kind=str(row['schedule_kind'] or ''),
            every_ms=int(row['every_ms'] or 0),
            cron_expr=str(row['cron_expr'] or ''),
            tz=str(row['tz'] or ''),
        )

    def list_new_error_pauses(self) -> list[dict[str, Any]]:
        rows = self._fetchall(
            "SELECT p.id, p.task_id, p.node_id, p.pause_reason, p.remark, p.delivered, p.created_at, p.updated_at, "
            "COALESCE((SELECT e.error_text FROM task_error_logs e WHERE e.task_id = p.task_id AND e.node_id = p.node_id AND e.kind = 'failure' ORDER BY e.seq DESC LIMIT 1), '') AS error_text, "
            "COALESCE((SELECT e.node_title FROM task_error_logs e WHERE e.task_id = p.task_id AND e.node_id = p.node_id AND e.kind = 'failure' ORDER BY e.seq DESC LIMIT 1), '') AS node_title "
            "FROM task_node_pauses p JOIN nodes n ON n.node_id = p.node_id "
            "WHERE p.pause_reason = 'error' AND p.delivered = 0 AND n.status = 'in_progress' "
            "AND COALESCE(json_extract(n.payload_json, '$.is_paused'), 0) = 1 "
            # P6：非根执行节点的异常暂停走父节点信箱（child_abnormal_pause）。验收节点是
            # 例外：它的父节点在 waiting_acceptance 时不会被非裁决消息唤醒，只有直达会话
            # 才有人能把"验收器自身故障"与"被验节点被拒"分开处理。
            "AND (n.node_id = (SELECT json_extract(t.payload_json, '$.root_node_id') FROM tasks t WHERE t.task_id = p.task_id) "
            "OR json_extract(n.payload_json, '$.node_kind') = 'acceptance') "
            "ORDER BY p.created_at ASC, p.id ASC"
        )
        return [dict(row) for row in rows]

    def append_task_error_log(
        self,
        *,
        task_id: str,
        node_id: str,
        node_title: str,
        error_text: str,
        created_at: str,
        kind: str = 'failure',
        text_ref: str = '',
    ) -> TaskErrorLogRecord:
        normalized_kind = str(kind or '').strip().lower() or 'failure'
        normalized_ref = str(text_ref or '').strip()

        def operation(conn: sqlite3.Connection) -> TaskErrorLogRecord:
            cursor = conn.execute(
                'INSERT INTO task_error_logs (task_id, node_id, node_title, error_text, text_ref, kind, created_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (
                    str(task_id or '').strip(),
                    str(node_id or '').strip(),
                    str(node_title or ''),
                    str(error_text or ''),
                    normalized_ref,
                    normalized_kind,
                    str(created_at or ''),
                ),
            )
            return TaskErrorLogRecord(
                seq=int(cursor.lastrowid or 0),
                task_id=str(task_id or '').strip(),
                node_id=str(node_id or '').strip(),
                node_title=str(node_title or ''),
                error_text=str(error_text or ''),
                text_ref=normalized_ref,
                kind=normalized_kind,
                created_at=str(created_at or ''),
            )
        return self._run_write(operation)

    def list_task_error_logs(self, task_id: str) -> list[TaskErrorLogRecord]:
        rows = self._fetchall(
            'SELECT seq, task_id, node_id, node_title, error_text, text_ref, kind, created_at '
            'FROM task_error_logs WHERE task_id = ? ORDER BY seq ASC',
            (str(task_id or '').strip(),),
        )
        return [self._task_error_log_record(row) for row in rows]

    def list_task_node_error_logs(self, task_id: str, node_id: str) -> list[TaskErrorLogRecord]:
        rows = self._fetchall(
            'SELECT seq, task_id, node_id, node_title, error_text, text_ref, kind, created_at '
            'FROM task_error_logs WHERE task_id = ? AND node_id = ? ORDER BY seq ASC',
            (str(task_id or '').strip(), str(node_id or '').strip()),
        )
        return [self._task_error_log_record(row) for row in rows]

    @staticmethod
    def _task_error_log_record(row: Any) -> TaskErrorLogRecord:
        return TaskErrorLogRecord(
            seq=int(row['seq'] or 0),
            task_id=str(row['task_id'] or ''),
            node_id=str(row['node_id'] or ''),
            node_title=str(row['node_title'] or ''),
            error_text=str(row['error_text'] or ''),
            text_ref=str(row['text_ref'] or ''),
            kind=str(row['kind'] or 'failure'),
            created_at=str(row['created_at'] or ''),
        )

    def count_task_error_logs_by_task(self, task_ids: list[str]) -> dict[str, dict[str, int]]:
        """每任务的失败错误数与被命中节点数（只算 kind='failure'）。"""
        normalized = sorted({str(item or '').strip() for item in list(task_ids or []) if str(item or '').strip()})
        if not normalized:
            return {}
        placeholders = ','.join('?' for _ in normalized)
        rows = self._fetchall(
            f"SELECT task_id, COUNT(*) AS error_count, COUNT(DISTINCT node_id) AS node_count "
            f"FROM task_error_logs WHERE kind = 'failure' AND task_id IN ({placeholders}) "
            f"GROUP BY task_id",
            tuple(normalized),
        )
        return {
            str(row['task_id'] or ''): {
                'error_count': int(row['error_count'] or 0),
                'node_count': int(row['node_count'] or 0),
            }
            for row in rows
        }

    def count_task_error_logs_by_node(self, task_id: str) -> dict[str, int]:
        """某任务内每个节点的失败错误数（只算 kind='failure'）。"""
        rows = self._fetchall(
            "SELECT node_id, COUNT(*) AS error_count FROM task_error_logs "
            "WHERE kind = 'failure' AND task_id = ? GROUP BY node_id",
            (str(task_id or '').strip(),),
        )
        return {str(row['node_id'] or ''): int(row['error_count'] or 0) for row in rows}

    def latest_task_error_log(self, task_id: str) -> TaskErrorLogRecord | None:
        row = self._fetchone(
            "SELECT seq, task_id, node_id, node_title, error_text, text_ref, kind, created_at "
            "FROM task_error_logs WHERE task_id = ? AND kind = 'failure' ORDER BY seq DESC LIMIT 1",
            (str(task_id or '').strip(),),
        )
        return self._task_error_log_record(row) if row is not None else None

    def get_heartbeat_node_retry_state(self, node_id: str) -> dict[str, Any] | None:
        """读取某节点的心跳重试状态（连续失败计数 / 退避 / 升级标记）。"""
        clean_node = str(node_id or '').strip()
        if not clean_node:
            return None
        row = self._fetchone(
            'SELECT node_id, task_id, session_id, consecutive_failures, first_failure_at, '
            'last_attempt_at, next_eligible_at, escalated, updated_at '
            'FROM heartbeat_node_retry_state WHERE node_id = ?',
            (clean_node,),
        )
        return dict(row) if row is not None else None

    def record_heartbeat_node_failure(
        self,
        node_id: str,
        *,
        task_id: str = '',
        session_id: str = '',
        next_eligible_at: str = '',
        escalated: bool = False,
    ) -> int:
        """递增节点连续失败计数并写入下次可重试时间；返回递增后的计数。

        与旧的内存 streak 不同：**give-up 不清零**——计数按 node 持久累积，只有
        `reset_heartbeat_node_retry_state`（模型成功响应）才清零。这样节点重新暂停
        （同 node_id，pause 行 upsert）不会重开预算。
        """
        clean_node = str(node_id or '').strip()
        if not clean_node:
            return 0
        now = datetime.now().astimezone().isoformat(timespec='microseconds')
        existing = self.get_heartbeat_node_retry_state(clean_node) or {}
        count = int(existing.get('consecutive_failures') or 0) + 1
        first_failure_at = str(existing.get('first_failure_at') or '').strip() or now
        self._upsert(
            'heartbeat_node_retry_state',
            [
                'node_id', 'task_id', 'session_id', 'consecutive_failures',
                'first_failure_at', 'last_attempt_at', 'next_eligible_at', 'escalated', 'updated_at',
            ],
            [
                clean_node,
                str(task_id or '').strip() or str(existing.get('task_id') or '').strip(),
                str(session_id or '').strip() or str(existing.get('session_id') or '').strip(),
                count,
                first_failure_at,
                now,
                str(next_eligible_at or '').strip() or str(existing.get('next_eligible_at') or '').strip(),
                1 if (escalated or int(existing.get('escalated') or 0)) else 0,
                now,
            ],
            'node_id',
        )
        return count

    def reset_heartbeat_node_retry_state(self, node_id: str) -> None:
        """模型成功响应该节点事件后清零计数（删除状态行，下次从 0 起算）。"""
        clean_node = str(node_id or '').strip()
        if not clean_node:
            return
        self._execute_write('DELETE FROM heartbeat_node_retry_state WHERE node_id = ?', (clean_node,))

    def upsert_task_runtime_meta(self, *, task_id: str, updated_at: str, payload: dict[str, object]) -> None:
        payload_json = json.dumps(payload)
        self._upsert(
            'task_runtime_meta',
            ['task_id', 'updated_at', 'payload_json'],
            [task_id, updated_at, payload_json],
            'task_id',
        )

    def get_task_runtime_meta(self, task_id: str) -> dict[str, object] | None:
        row = self._fetchone('SELECT payload_json FROM task_runtime_meta WHERE task_id = ?', (task_id,))
        if row is None:
            return None
        payload = json.loads(row['payload_json'])
        return payload if isinstance(payload, dict) else None

    def append_task_event(
        self,
        *,
        task_id: str | None,
        session_id: str,
        event_type: str,
        created_at: str,
        payload: dict[str, object],
    ) -> int:
        # 单份快照瘦身：task.live.patch 不再走本方法（由 write_task_live_snapshot
        # 覆盖写单文件，且不写 DB 行）；本方法只承载离散事件（node.patch/
        # model.call/terminal 等），payload 全量入行。
        # payload_is_external/payload_archive_path/payload_archive_encoding/
        # payload_hash 为废弃列（保留 schema 规避删列风险），恒写默认值。
        payload_json = json.dumps(payload, ensure_ascii=False)
        normalized_task_id = str(task_id or '').strip()

        def operation(conn: sqlite3.Connection) -> int:
            # 删除台账守卫：已删任务的迟到事件写直接拦下，防 task_events 行复活。
            if normalized_task_id:
                deleted = conn.execute(
                    'SELECT 1 FROM task_delete_ledger WHERE task_id = ?', (normalized_task_id,),
                ).fetchone()
                if deleted is not None:
                    return 0
            cursor = conn.execute(
                'INSERT INTO task_events (task_id, session_id, event_type, created_at, payload_json, payload_is_external, payload_archive_path, payload_archive_encoding, payload_hash) '
                'VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)',
                (
                    task_id,
                    session_id,
                    event_type,
                    created_at,
                    payload_json,
                    '',
                    '',
                    '',
                ),
            )
            return int(cursor.lastrowid or 0)
        return self._run_write(operation)

    def list_task_events(
        self,
        *,
        after_seq: int = 0,
        task_id: str | None = None,
        session_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, object]]:
        predicates = ['seq > ?']
        params: list[object] = [max(0, int(after_seq or 0))]
        if task_id is not None:
            predicates.append('task_id = ?')
            params.append(str(task_id or ''))
        if session_id is not None:
            predicates.append('session_id = ?')
            params.append(str(session_id or ''))
        params.append(max(1, int(limit or 200)))
        sql = (
            'SELECT seq, task_id, session_id, event_type, created_at, payload_json '
            f'FROM task_events WHERE {" AND ".join(predicates)} ORDER BY seq ASC LIMIT ?'
        )
        rows = self._fetchall(sql, tuple(params))
        events: list[dict[str, object]] = []
        for row in rows:
            payload = json.loads(row['payload_json'])
            events.append(
                {
                    'seq': int(row['seq']),
                    'task_id': row['task_id'],
                    'session_id': row['session_id'],
                    'event_type': row['event_type'],
                    'created_at': row['created_at'],
                    'payload': payload if isinstance(payload, dict) else {},
                }
            )
        return events

    def write_task_live_snapshot(self, task_id: str, payload_json: str) -> bool:
        """live.patch 单份最新快照：覆盖写 event-history/<task>/latest.json.gz。

        取代旧的"逐事件外置归档 + slim DB 行"双存储（历史全量快照序列无生产
        读者，单任务曾实测堆积 4.1 GiB / 3.8 万文件）。契约：
        - 覆盖写自愈：本次失败不重试，等下一个补丁覆盖即可（窗口聚合在
          log_service 侧）；
        - tmp + replace 原子写，读者永远看到完整快照；
        - 磁盘记账按新旧文件字节差增量修正；
        - 应急写预算不足（低于紧急线）时跳过，与 P0 降级口径一致。
        """
        normalized_task_id = str(task_id or '').strip()
        payload = str(payload_json or '')
        if not normalized_task_id or not payload or not self._event_history_enabled:
            return False
        # 删除台账守卫：已删任务的迟到快照 flush 不复活 event-history 目录。
        if self.is_task_deleted(normalized_task_id):
            return False
        if not has_emergency_disk_budget((self._event_history_dir, self.path)):
            return False
        suffix = '.json.gz' if self._event_history_archive_encoding == 'gzip' else '.json'
        target_path = self._event_history_dir / self._safe_path_component(normalized_task_id) / f'latest{suffix}'
        temp_path = target_path.with_name(f'latest{suffix}.tmp')
        try:
            previous_bytes = int(target_path.stat().st_size) if target_path.exists() else 0
        except OSError:
            previous_bytes = 0
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            if self._event_history_archive_encoding == 'gzip':
                with gzip.open(temp_path, 'wt', encoding='utf-8') as handle:
                    handle.write(payload)
            else:
                temp_path.write_text(payload, encoding='utf-8')
            temp_path.replace(target_path)
        except OSError:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        try:
            current_bytes = int(target_path.stat().st_size)
        except OSError:
            current_bytes = 0
        delta = current_bytes - previous_bytes
        if delta:
            try:
                self.bump_task_disk_usage(normalized_task_id, delta)
            except Exception:
                pass
        return True

    @staticmethod
    def _safe_path_component(value: str) -> str:
        text = str(value or '').strip() or 'global'
        safe = ''.join(ch if ch.isalnum() or ch in {'-', '_', '.'} else '_' for ch in text)
        return safe or 'global'

    def latest_task_event_seq(
        self,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
    ) -> int:
        predicates = ['1 = 1']
        params: list[object] = []
        if task_id is not None:
            predicates.append('task_id = ?')
            params.append(str(task_id or ''))
        if session_id is not None:
            predicates.append('session_id = ?')
            params.append(str(session_id or ''))
        row = self._fetchone(
            f'SELECT COALESCE(MAX(seq), 0) AS seq FROM task_events WHERE {" AND ".join(predicates)}',
            tuple(params),
        )
        return int((row['seq'] if row is not None else 0) or 0)

    def enqueue_task_command(
        self,
        *,
        command_id: str,
        task_id: str | None,
        session_id: str,
        command_type: str,
        created_at: str,
        payload: dict[str, object],
    ) -> None:
        payload_json = json.dumps(payload)
        self._execute_write(
            'INSERT INTO task_commands (command_id, task_id, session_id, command_type, status, created_at, payload_json, result_json) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
            (command_id, task_id, session_id, command_type, 'pending', created_at, payload_json, ''),
        )

    def claim_pending_task_commands(
        self,
        *,
        worker_id: str,
        claimed_at: str,
        limit: int = 20,
    ) -> list[dict[str, object]]:
        def operation(conn: sqlite3.Connection) -> list[dict[str, object]]:
            rows = list(
                conn.execute(
                    'SELECT command_id, task_id, session_id, command_type, created_at, payload_json '
                    'FROM task_commands WHERE status = ? ORDER BY created_at ASC LIMIT ?',
                    ('pending', max(1, int(limit or 20))),
                ).fetchall()
            )
            if not rows:
                return []
            command_ids = [str(row['command_id']) for row in rows]
            for command_id in command_ids:
                conn.execute(
                    'UPDATE task_commands SET status = ?, worker_id = ?, claimed_at = ?, result_json = ? WHERE command_id = ?',
                    ('claimed', worker_id, claimed_at, '', command_id),
                )
            commands: list[dict[str, object]] = []
            for row in rows:
                payload = json.loads(row['payload_json'])
                commands.append(
                    {
                        'command_id': row['command_id'],
                        'task_id': row['task_id'],
                        'session_id': row['session_id'],
                        'command_type': row['command_type'],
                        'created_at': row['created_at'],
                        'payload': payload if isinstance(payload, dict) else {},
                    }
                )
            return commands
        return self._run_write(operation)

    def get_task_command(self, command_id: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT command_id, task_id, session_id, command_type, status, created_at, claimed_at, finished_at, worker_id, error_text, payload_json, result_json '
            'FROM task_commands WHERE command_id = ?',
            (str(command_id or '').strip(),),
        )
        return self._task_command_row(row) if row else None

    def list_unfinished_task_commands(
        self,
        *,
        command_type: str | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, object]]:
        """Commands the worker has not applied yet (pending or claimed).

        Graceful-shutdown pause paths poll this so the web process can prove
        the worker actually stopped each task actor (the pause command is
        only finished after the actor unwinds) before killing the worker.
        """
        conditions = ["status IN ('pending', 'claimed')"]
        params: list[str] = []
        normalized_type = str(command_type or '').strip()
        if normalized_type:
            conditions.append('command_type = ?')
            params.append(normalized_type)
        normalized_task_id = str(task_id or '').strip()
        if normalized_task_id:
            conditions.append('task_id = ?')
            params.append(normalized_task_id)
        rows = self._fetchall(
            f"SELECT command_id, task_id, session_id, command_type, status, claimed_at, worker_id "
            f"FROM task_commands WHERE {' AND '.join(conditions)} ORDER BY created_at ASC",
            tuple(params),
        )
        return [dict(row) for row in rows]

    def finish_task_command(
        self,
        command_id: str,
        *,
        finished_at: str,
        success: bool,
        error_text: str = '',
        result: dict[str, object] | None = None,
    ) -> None:
        self._execute_write(
            'UPDATE task_commands SET status = ?, finished_at = ?, error_text = ?, result_json = ? WHERE command_id = ?',
            (
                'completed' if success else 'failed',
                finished_at,
                str(error_text or ''),
                json.dumps(result or {}, ensure_ascii=False) if result is not None else '',
                command_id,
            ),
        )

    def settle_orphaned_task_commands(
        self,
        *,
        worker_id: str,
        finished_at: str,
        error_text: str = 'orphaned_claim_previous_worker',
    ) -> int:
        """Settle claims held by previous worker generations as failed.

        `claim_pending_task_commands` only picks `pending` rows, and a hard-killed
        worker never runs the `finally` that finishes its claim, so those rows
        would stay `claimed` forever. Acquiring the lease proves the previous
        generation is gone; a row it claimed can never be processed by the
        current process. Returns the number of settled rows.
        """
        normalized_worker_id = str(worker_id or '').strip()
        if not normalized_worker_id:
            raise ValueError('worker_id_required')

        def operation(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                "UPDATE task_commands SET status = 'failed', finished_at = ?, error_text = ?, result_json = '' "
                "WHERE status = 'claimed' AND TRIM(COALESCE(worker_id, '')) <> ?",
                (str(finished_at or ''), str(error_text or ''), normalized_worker_id),
            )
            return int(cursor.rowcount or 0)

        return self._run_write(operation)

    def upsert_task_message_distribution_epoch(
        self,
        payload: TaskMessageDistributionEpoch | dict[str, Any],
    ) -> TaskMessageDistributionEpoch:
        record = payload if isinstance(payload, TaskMessageDistributionEpoch) else TaskMessageDistributionEpoch.model_validate(payload)
        payload_json = record.model_dump_json()

        def operation(conn: sqlite3.Connection) -> TaskMessageDistributionEpoch:
            conn.execute(
                'INSERT INTO task_message_distribution_epochs (epoch_id, task_id, state, created_at, payload_json) '
                'VALUES (?, ?, ?, ?, ?) '
                'ON CONFLICT(task_id, epoch_id) DO UPDATE SET '
                'state = excluded.state, '
                'created_at = excluded.created_at, '
                'payload_json = excluded.payload_json',
                (
                    record.epoch_id,
                    record.task_id,
                    record.state,
                    record.created_at,
                    payload_json,
                ),
            )
            row = conn.execute(
                'SELECT payload_json FROM task_message_distribution_epochs WHERE task_id = ? AND epoch_id = ?',
                (record.task_id, record.epoch_id),
            ).fetchone()
            if row is None:
                raise RuntimeError('task_message_distribution_epoch_persist_failed')
            return self._parse(row['payload_json'], TaskMessageDistributionEpoch)

        return self._run_write(operation)

    def get_task_message_distribution_epoch(
        self,
        task_id: str,
        epoch_id: str,
    ) -> TaskMessageDistributionEpoch | None:
        row = self._fetchone(
            'SELECT payload_json FROM task_message_distribution_epochs WHERE task_id = ? AND epoch_id = ?',
            (str(task_id or '').strip(), str(epoch_id or '').strip()),
        )
        return self._parse(row['payload_json'], TaskMessageDistributionEpoch) if row else None

    def list_active_task_message_distribution_epochs(self, task_id: str) -> list[TaskMessageDistributionEpoch]:
        rows = self._fetchall(
            'SELECT payload_json FROM task_message_distribution_epochs '
            'WHERE task_id = ? '
            'ORDER BY created_at ASC, epoch_id ASC',
            (str(task_id or '').strip(),),
        )
        return [self._parse(row['payload_json'], TaskMessageDistributionEpoch) for row in rows]

    def upsert_task_node_notification(
        self,
        payload: TaskNodeNotification | dict[str, Any],
    ) -> TaskNodeNotification:
        record = payload if isinstance(payload, TaskNodeNotification) else TaskNodeNotification.model_validate(payload)
        payload_json = record.model_dump_json()

        def operation(conn: sqlite3.Connection) -> TaskNodeNotification:
            conn.execute(
                'INSERT INTO task_node_notifications (notification_id, task_id, node_id, epoch_id, status, created_at, payload_json) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(notification_id) DO UPDATE SET '
                'task_id = excluded.task_id, '
                'node_id = excluded.node_id, '
                'epoch_id = excluded.epoch_id, '
                'status = excluded.status, '
                'created_at = excluded.created_at, '
                'payload_json = excluded.payload_json',
                (
                    record.notification_id,
                    record.task_id,
                    record.node_id,
                    record.epoch_id,
                    record.status,
                    record.created_at,
                    payload_json,
                ),
            )
            row = conn.execute(
                'SELECT payload_json FROM task_node_notifications WHERE notification_id = ?',
                (record.notification_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError('task_node_notification_persist_failed')
            return self._parse(row['payload_json'], TaskNodeNotification)

        return self._run_write(operation)

    # 消息三态里「还没真正并入模型上下文」的那两格，与
    # `node_runner._notification_awaits_injection` 同口径（delivered 待处理；
    # consumed 而 merged_at 为空 = 已处理待并入）。`merged_at` 在 payload_json 里，
    # 所以整任务只解一次，不逐节点回表。held 位只压制唤醒，不参与这里的判定。
    _NOTIFICATION_AWAITS_INJECTION_SQL = (
        "(TRIM(status) = 'delivered' OR (TRIM(status) = 'consumed' "
        "AND TRIM(COALESCE(json_extract(payload_json, '$.merged_at'), '')) = ''))"
    )

    def upsert_frontdoor_node_message(
        self,
        payload: FrontdoorNodeMessage | dict[str, Any],
    ) -> FrontdoorNodeMessage:
        record = (
            payload
            if isinstance(payload, FrontdoorNodeMessage)
            else FrontdoorNodeMessage.model_validate(payload)
        )
        payload_json = record.model_dump_json()

        def operation(conn: sqlite3.Connection) -> FrontdoorNodeMessage:
            conn.execute(
                'INSERT INTO frontdoor_node_messages '
                '(message_id, session_id, task_id, source_node_id, status, created_at, consumed_at, payload_json) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(message_id) DO UPDATE SET '
                'session_id = excluded.session_id, task_id = excluded.task_id, '
                'source_node_id = excluded.source_node_id, status = excluded.status, '
                'created_at = excluded.created_at, consumed_at = excluded.consumed_at, '
                'payload_json = excluded.payload_json',
                (
                    record.message_id,
                    record.session_id,
                    record.task_id,
                    record.source_node_id,
                    record.status,
                    record.created_at,
                    record.consumed_at,
                    payload_json,
                ),
            )
            return record

        return self._run_write(operation)

    def list_frontdoor_node_messages(
        self,
        session_id: str,
        *,
        status: str = '',
    ) -> list[FrontdoorNodeMessage]:
        normalized_session = str(session_id or '').strip()
        normalized_status = str(status or '').strip()
        if normalized_status:
            rows = self._fetchall(
                'SELECT payload_json FROM frontdoor_node_messages '
                'WHERE session_id = ? AND status = ? ORDER BY created_at ASC, message_id ASC',
                (normalized_session, normalized_status),
            )
        else:
            rows = self._fetchall(
                'SELECT payload_json FROM frontdoor_node_messages '
                'WHERE session_id = ? ORDER BY created_at ASC, message_id ASC',
                (normalized_session,),
            )
        return [self._parse(row['payload_json'], FrontdoorNodeMessage) for row in rows]

    def list_frontdoor_node_messages_by_task(self, task_id: str) -> list[FrontdoorNodeMessage]:
        """一台任务里所有「节点发往前门」的投递，节点详情发出列表的第二个来源。"""
        rows = self._fetchall(
            'SELECT payload_json FROM frontdoor_node_messages '
            'WHERE task_id = ? ORDER BY created_at ASC, message_id ASC',
            (str(task_id or '').strip(),),
        )
        return [self._parse(row['payload_json'], FrontdoorNodeMessage) for row in rows]

    def list_pending_frontdoor_node_messages(self, *, limit: int = 500) -> list[FrontdoorNodeMessage]:
        rows = self._fetchall(
            "SELECT payload_json FROM frontdoor_node_messages WHERE status = 'pending' "
            'ORDER BY created_at ASC, message_id ASC LIMIT ?',
            (max(1, int(limit or 500)),),
        )
        return [self._parse(row['payload_json'], FrontdoorNodeMessage) for row in rows]

    def mark_frontdoor_node_message_consumed(
        self,
        message_id: str,
        *,
        consumed_at: str,
    ) -> None:
        record = None
        rows = self._fetchall(
            'SELECT payload_json FROM frontdoor_node_messages WHERE message_id = ?',
            (str(message_id or '').strip(),),
        )
        if rows:
            record = self._parse(rows[0]['payload_json'], FrontdoorNodeMessage)
        if record is None:
            return
        self.upsert_frontdoor_node_message(
            record.model_copy(
                update={'status': 'consumed', 'consumed_at': str(consumed_at or '').strip()}
            )
        )

    # ---- 会话关联（session links）：对称无向边 + 短标识 + 点对点信箱 ----

    @staticmethod
    def _normalized_link_pair(a: str, b: str) -> tuple[str, str]:
        left = str(a or '').strip()
        right = str(b or '').strip()
        if not left or not right or left == right:
            return '', ''
        return (left, right) if left < right else (right, left)

    def add_session_link(self, a: str, b: str, *, created_at: str) -> bool:
        """True when the edge was newly created; False for self/duplicate/empty."""
        left, right = self._normalized_link_pair(a, b)
        if not left:
            return False

        def operation(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                'INSERT OR IGNORE INTO session_links (a, b, created_at) VALUES (?, ?, ?)',
                (left, right, str(created_at or '').strip()),
            )
            return cursor.rowcount > 0

        return self._run_write(operation)

    def remove_session_link(self, a: str, b: str) -> bool:
        left, right = self._normalized_link_pair(a, b)
        if not left:
            return False

        def operation(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                'DELETE FROM session_links WHERE a = ? AND b = ?', (left, right)
            )
            return cursor.rowcount > 0

        return self._run_write(operation)

    def has_session_link(self, a: str, b: str) -> bool:
        left, right = self._normalized_link_pair(a, b)
        if not left:
            return False
        rows = self._fetchall(
            'SELECT 1 FROM session_links WHERE a = ? AND b = ? LIMIT 1', (left, right)
        )
        return bool(rows)

    def list_session_links(self, session_key: str) -> list[str]:
        """Neighbor session keys of one session (both edge directions)."""
        normalized = str(session_key or '').strip()
        if not normalized:
            return []
        rows = self._fetchall(
            'SELECT b AS peer FROM session_links WHERE a = ? '
            'UNION SELECT a AS peer FROM session_links WHERE b = ? '
            'ORDER BY peer ASC',
            (normalized, normalized),
        )
        return [str(row['peer']) for row in rows]

    def delete_session_links_for(self, session_key: str) -> int:
        normalized = str(session_key or '').strip()
        if not normalized:
            return 0

        def operation(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                'DELETE FROM session_links WHERE a = ? OR b = ?', (normalized, normalized)
            )
            return cursor.rowcount

        return self._run_write(operation)

    _SHORT_ID_LENGTHS = (8, 12)

    @staticmethod
    def _session_short_id_tail(session_key: str) -> str:
        """规范 key 的标识尾段：剥掉命名空间前缀，只留小写字母数字。"""
        text = str(session_key or '').strip()
        if text.startswith('web:ceo-'):
            text = text[len('web:ceo-'):]
        elif text.startswith('web:'):
            text = text[len('web:'):]
        elif text.startswith('ext:'):
            text = text[len('ext:'):].split(':', 1)[-1]
        tail = re.sub(r'[^a-z0-9]', '', text.lower())
        return tail or hashlib.sha256(text.encode('utf-8')).hexdigest()

    @classmethod
    def _session_short_id_candidates(cls, session_key: str) -> list[str]:
        """短号候选，从短到长：撞号时延长而不是改已分配的号。"""
        tail = cls._session_short_id_tail(session_key)
        ordered: list[str] = []
        for length in cls._SHORT_ID_LENGTHS:
            candidate = tail[:length]
            if candidate and candidate not in ordered:
                ordered.append(candidate)
        if tail not in ordered:
            ordered.append(tail)
        return ordered

    @staticmethod
    def _short_id_taken(conn: sqlite3.Connection, candidate: str) -> bool:
        row = conn.execute(
            'SELECT 1 FROM session_aliases WHERE short_id = ? LIMIT 1', (candidate,)
        ).fetchone()
        return row is not None

    @classmethod
    def _allocate_session_short_id(cls, conn: sqlite3.Connection, session_key: str) -> str:
        candidates = cls._session_short_id_candidates(session_key)
        for candidate in candidates:
            if not cls._short_id_taken(conn, candidate):
                return candidate
        suffix = 2
        while True:
            candidate = f'{candidates[-1]}-{suffix}'
            if not cls._short_id_taken(conn, candidate):
                return candidate
            suffix += 1

    def get_or_create_session_short_id(self, session_key: str, *, created_at: str) -> str:
        """Stable model-facing short id; allocated once, never changed or reused."""
        normalized = str(session_key or '').strip()
        if not normalized:
            return ''

        def operation(conn: sqlite3.Connection) -> str:
            row = conn.execute(
                'SELECT seq, short_id FROM session_aliases WHERE session_key = ?', (normalized,)
            ).fetchone()
            if row is not None:
                existing = str(row['short_id'] or '').strip()
                if existing:
                    return existing
                short_id = self._allocate_session_short_id(conn, normalized)
                conn.execute(
                    'UPDATE session_aliases SET short_id = ? WHERE seq = ?',
                    (short_id, int(row['seq'])),
                )
                return short_id
            short_id = self._allocate_session_short_id(conn, normalized)
            conn.execute(
                'INSERT INTO session_aliases (session_key, created_at, short_id) VALUES (?, ?, ?)',
                (normalized, str(created_at or '').strip(), short_id),
            )
            return short_id

        return self._run_write(operation)

    def get_session_short_id(self, session_key: str) -> str:
        rows = self._fetchall(
            'SELECT short_id FROM session_aliases WHERE session_key = ?',
            (str(session_key or '').strip(),),
        )
        return str(rows[0]['short_id'] or '') if rows else ''

    def resolve_session_short_id(self, short_id: str) -> str:
        """Short id -> canonical session key; empty when it names nothing."""
        text = str(short_id or '').strip().lower()
        if not text:
            return ''
        rows = self._fetchall(
            'SELECT session_key FROM session_aliases WHERE short_id = ?', (text,)
        )
        return str(rows[0]['session_key']) if rows else ''

    # 存量数据（旧信箱行的 source_alias、旧钉住头部、旧记忆条目）带的是 s{seq}。
    # 这两个读口只服务那批数据，不再有新分配。
    def get_session_alias(self, session_key: str) -> str:
        rows = self._fetchall(
            'SELECT seq FROM session_aliases WHERE session_key = ?',
            (str(session_key or '').strip(),),
        )
        return f"s{int(rows[0]['seq'])}" if rows else ''

    def resolve_session_alias(self, alias: str) -> str:
        """Legacy alias -> canonical session key; empty when it names nothing."""
        text = str(alias or '').strip().lower()
        if not text.startswith('s') or not text[1:].isdigit():
            return ''
        rows = self._fetchall(
            'SELECT session_key FROM session_aliases WHERE seq = ?', (int(text[1:]),)
        )
        return str(rows[0]['session_key']) if rows else ''

    def upsert_frontdoor_session_message(
        self,
        payload: FrontdoorSessionMessage | dict[str, Any],
    ) -> FrontdoorSessionMessage:
        record = (
            payload
            if isinstance(payload, FrontdoorSessionMessage)
            else FrontdoorSessionMessage.model_validate(payload)
        )
        payload_json = record.model_dump_json()

        def operation(conn: sqlite3.Connection) -> FrontdoorSessionMessage:
            conn.execute(
                'INSERT INTO frontdoor_session_messages '
                '(message_id, session_id, source_session_key, status, created_at, consumed_at, payload_json) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(message_id) DO UPDATE SET '
                'session_id = excluded.session_id, source_session_key = excluded.source_session_key, '
                'status = excluded.status, created_at = excluded.created_at, '
                'consumed_at = excluded.consumed_at, payload_json = excluded.payload_json',
                (
                    record.message_id,
                    record.session_id,
                    record.source_session_key,
                    record.status,
                    record.created_at,
                    record.consumed_at,
                    payload_json,
                ),
            )
            return record

        return self._run_write(operation)

    def get_frontdoor_session_message(self, message_id: str) -> FrontdoorSessionMessage | None:
        rows = self._fetchall(
            'SELECT payload_json FROM frontdoor_session_messages WHERE message_id = ?',
            (str(message_id or '').strip(),),
        )
        return self._parse(rows[0]['payload_json'], FrontdoorSessionMessage) if rows else None

    def list_frontdoor_session_messages(
        self,
        session_id: str,
        *,
        status: str = '',
    ) -> list[FrontdoorSessionMessage]:
        normalized_session = str(session_id or '').strip()
        normalized_status = str(status or '').strip()
        if normalized_status:
            rows = self._fetchall(
                'SELECT payload_json FROM frontdoor_session_messages '
                'WHERE session_id = ? AND status = ? ORDER BY created_at ASC, message_id ASC',
                (normalized_session, normalized_status),
            )
        else:
            rows = self._fetchall(
                'SELECT payload_json FROM frontdoor_session_messages '
                'WHERE session_id = ? ORDER BY created_at ASC, message_id ASC',
                (normalized_session,),
            )
        return [self._parse(row['payload_json'], FrontdoorSessionMessage) for row in rows]

    def list_pending_frontdoor_session_messages(self, *, limit: int = 500) -> list[FrontdoorSessionMessage]:
        rows = self._fetchall(
            "SELECT payload_json FROM frontdoor_session_messages WHERE status = 'pending' "
            'ORDER BY created_at ASC, message_id ASC LIMIT ?',
            (max(1, int(limit or 500)),),
        )
        return [self._parse(row['payload_json'], FrontdoorSessionMessage) for row in rows]

    def find_unconsumed_session_message_by_fingerprint(
        self,
        session_id: str,
        source_session_key: str,
        fingerprint: str,
    ) -> FrontdoorSessionMessage | None:
        """Same-shape dedupe arm: only an unconsumed row absorbs a repeat send."""
        rows = self._fetchall(
            "SELECT payload_json FROM frontdoor_session_messages "
            "WHERE session_id = ? AND source_session_key = ? AND status = 'pending' "
            "AND json_extract(payload_json, '$.payload.fingerprint') = ? "
            'ORDER BY created_at ASC, message_id ASC LIMIT 1',
            (
                str(session_id or '').strip(),
                str(source_session_key or '').strip(),
                str(fingerprint or '').strip(),
            ),
        )
        return self._parse(rows[0]['payload_json'], FrontdoorSessionMessage) if rows else None

    def mark_frontdoor_session_message_consumed(
        self,
        message_id: str,
        *,
        consumed_at: str,
    ) -> None:
        record = self.get_frontdoor_session_message(message_id)
        if record is None:
            return
        self.upsert_frontdoor_session_message(
            record.model_copy(
                update={'status': 'consumed', 'consumed_at': str(consumed_at or '').strip()}
            )
        )

    def delete_frontdoor_session_messages_for(self, session_key: str) -> int:
        """Drop both inbox rows and sent rows of a deleted session."""
        normalized = str(session_key or '').strip()
        if not normalized:
            return 0

        def operation(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                'DELETE FROM frontdoor_session_messages WHERE session_id = ? OR source_session_key = ?',
                (normalized, normalized),
            )
            return cursor.rowcount

        return self._run_write(operation)

    def upsert_chatbox_message(
        self,
        payload: ChatboxMessage | dict[str, Any],
    ) -> ChatboxMessage:
        record = (
            payload
            if isinstance(payload, ChatboxMessage)
            else ChatboxMessage.model_validate(payload)
        )
        payload_json = record.model_dump_json()

        def operation(conn: sqlite3.Connection) -> ChatboxMessage:
            conn.execute(
                'INSERT INTO task_chatbox_messages '
                '(message_id, task_id, node_id, status, created_at, read_at, payload_json) '
                'VALUES (?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(message_id) DO UPDATE SET '
                'task_id = excluded.task_id, node_id = excluded.node_id, '
                'status = excluded.status, created_at = excluded.created_at, '
                'read_at = excluded.read_at, payload_json = excluded.payload_json',
                (
                    record.message_id,
                    record.task_id,
                    record.node_id,
                    record.status,
                    record.created_at,
                    record.read_at,
                    payload_json,
                ),
            )
            return record

        return self._run_write(operation)

    def list_chatbox_messages_by_node(
        self,
        task_id: str,
        node_id: str,
        *,
        reply_to: str = '',
    ) -> list[ChatboxMessage]:
        # 同秒落库（now_iso 秒级精度）时 message_id 是随机决胜键，读不出真实先后；
        # rowid 才是插入序——同一秒的多条回投按发送顺序返回。
        rows = self._fetchall(
            'SELECT payload_json FROM task_chatbox_messages '
            'WHERE task_id = ? AND node_id = ? ORDER BY created_at ASC, rowid ASC',
            (str(task_id or '').strip(), str(node_id or '').strip()),
        )
        records = [self._parse(row['payload_json'], ChatboxMessage) for row in rows]
        normalized_reply_to = str(reply_to or '').strip()
        if not normalized_reply_to:
            return records
        return [item for item in records if str(item.reply_to or '').strip() == normalized_reply_to]

    def list_chatbox_messages_by_task(self, task_id: str) -> list[ChatboxMessage]:
        """一台任务里所有「节点回投 chatbox」的行，节点详情发出列表的第三个来源。"""
        rows = self._fetchall(
            'SELECT payload_json FROM task_chatbox_messages '
            'WHERE task_id = ? ORDER BY created_at ASC, rowid ASC',
            (str(task_id or '').strip(),),
        )
        return [self._parse(row['payload_json'], ChatboxMessage) for row in rows]

    def mark_chatbox_messages_read(
        self,
        task_id: str,
        node_id: str,
        *,
        read_at: str,
        reply_to: str = '',
    ) -> int:
        """销账该节点未读回投，返回本次销账条数。幂等：无未读时返回 0。

        `reply_to` 非空时只销账挂在那条来信下的回投（查看窗口按消息行打开），
        为空销账全部。
        """
        normalized_task_id = str(task_id or '').strip()
        normalized_node_id = str(node_id or '').strip()
        normalized_reply_to = str(reply_to or '').strip()
        normalized_read_at = str(read_at or '').strip()
        rows = self._fetchall(
            'SELECT payload_json FROM task_chatbox_messages '
            "WHERE task_id = ? AND node_id = ? AND status = 'unread' "
            'ORDER BY created_at ASC, message_id ASC',
            (normalized_task_id, normalized_node_id),
        )
        marked = 0
        for row in rows:
            record = self._parse(row['payload_json'], ChatboxMessage)
            if record is None:
                continue
            if normalized_reply_to and str(record.reply_to or '').strip() != normalized_reply_to:
                continue
            self.upsert_chatbox_message(
                record.model_copy(update={'status': 'read', 'read_at': normalized_read_at})
            )
            marked += 1
        return marked

    def count_task_notifications_awaiting_injection(self, task_id: str) -> int:
        """整任务「还等在飞信箱里的通知」条数，一条 SQL 一个整数。

        旧口径是 `list_task_nodes` 后逐节点 `list_task_node_notifications(task_id, node_id)`：
        实盘在跑任务 938 个节点 ⇒ 每次判定 938 条查询，wall 采样里累计 4.06 s / 180 s。
        """
        row = self._fetchone(
            'SELECT COUNT(*) AS awaiting FROM task_node_notifications WHERE task_id = ? AND '
            + self._NOTIFICATION_AWAITS_INJECTION_SQL,
            (str(task_id or '').strip(),),
        )
        return int(row['awaiting'] or 0) if row is not None else 0

    def map_task_notifications_awaiting_injection(self, task_id: str) -> dict[str, int]:
        """同上按节点分组：一次查询拿全任务的 `node_id → 条数`。"""
        rows = self._fetchall(
            'SELECT node_id, COUNT(*) AS awaiting FROM task_node_notifications WHERE task_id = ? AND '
            + self._NOTIFICATION_AWAITS_INJECTION_SQL
            + ' GROUP BY node_id',
            (str(task_id or '').strip(),),
        )
        return {
            str(row['node_id'] or '').strip(): int(row['awaiting'] or 0)
            for row in rows
            if str(row['node_id'] or '').strip()
        }

    def list_task_delivered_notifications(self, task_id: str) -> list[TaskNodeNotification]:
        """整任务 delivered 通知行，一次查询。

        树快照原先按节点逐条 `list_task_node_notifications(task_id, node_id)` 取待处理数，
        而 `task_node_notifications` 没有 (task_id, node_id) 索引 ⇒ 每节点一次全表扫。
        实盘 1227 节点的任务测得 4.64 s，换成这里的一次读是 17 ms。
        """
        rows = self._fetchall(
            "SELECT payload_json FROM task_node_notifications WHERE task_id = ? AND TRIM(status) = 'delivered'",
            (str(task_id or '').strip(),),
        )
        return [self._parse(row['payload_json'], TaskNodeNotification) for row in rows]

    def list_task_notifications(self, task_id: str) -> list[TaskNodeNotification]:
        """整任务通知台账（发出侧按 payload.source_node_id 过滤用）。"""
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_notifications WHERE task_id = ? ORDER BY created_at ASC, notification_id ASC',
            (str(task_id or '').strip(),),
        )
        return [self._parse(row['payload_json'], TaskNodeNotification) for row in rows]

    def list_task_notifications_from_source(self, task_id: str, source_node_id: str) -> list[TaskNodeNotification]:
        """整任务通知台账里**由某节点发出**的那部分（发出侧读口）。

        `node_id` 列是收信人，发送方只在 payload 里，所以过去是整任务读一遍再在 Python 里
        过滤：实盘一个任务 2,401 行、其中 836 行属于该节点，等于每开一次节点详情都为别人的
        通知付一次解析钱。发送方按 `json_extract` 下推到 SQL，语义不变（空发送方不匹配任何行）。
        """
        normalized_source = str(source_node_id or '').strip()
        if not normalized_source:
            return []
        rows = self._fetchall(
            "SELECT payload_json FROM task_node_notifications WHERE task_id = ? "
            "AND COALESCE(json_extract(payload_json, '$.source_node_id'), '') = ? "
            'ORDER BY created_at ASC, notification_id ASC',
            (str(task_id or '').strip(), normalized_source),
        )
        return [self._parse(row['payload_json'], TaskNodeNotification) for row in rows]

    def list_held_task_node_notifications(self) -> list[TaskNodeNotification]:
        """All currently held child_final rows (wait_all_children batches)."""
        rows = self._fetchall(
            "SELECT payload_json FROM task_node_notifications WHERE "
            "COALESCE(json_extract(payload_json, '$.held_at'), '') != '' AND "
            "COALESCE(json_extract(payload_json, '$.released_at'), '') = ''"
        )
        return [self._parse(row['payload_json'], TaskNodeNotification) for row in rows]

    def list_task_node_notifications(
        self,
        task_id: str,
        node_id: str,
    ) -> list[TaskNodeNotification]:
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_notifications WHERE task_id = ? AND node_id = ? ORDER BY created_at ASC, notification_id ASC',
            (str(task_id or '').strip(), str(node_id or '').strip()),
        )
        return [self._parse(row['payload_json'], TaskNodeNotification) for row in rows]

    def list_task_source_session_keys(self, task_id: str, *, limit: int = 500) -> list[str]:
        """该任务收到过的前门来信盖的发信会话（去重，按最近优先）。

        节点回投会话的白名单取数口：只有问过这个任务的会话才收得到回信。读不到或
        行解析失败一律跳过——白名单退化成只剩归属会话是安全的一侧。
        """
        normalized = str(task_id or '').strip()
        if not normalized:
            return []
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_notifications WHERE task_id = ? '
            'ORDER BY created_at DESC, notification_id DESC LIMIT ?',
            (normalized, max(1, int(limit or 500))),
        )
        keys: list[str] = []
        seen: set[str] = set()
        for row in rows:
            try:
                record = self._parse(row['payload_json'], TaskNodeNotification)
            except Exception:
                continue
            payload = record.payload if isinstance(record.payload, dict) else {}
            source = str(payload.get('source_session_key') or '').strip()
            if not source or source in seen:
                continue
            seen.add(source)
            keys.append(source)
        return keys

    def list_task_epoch_notifications(
        self,
        task_id: str,
        epoch_id: str,
    ) -> list[TaskNodeNotification]:
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_notifications WHERE task_id = ? AND epoch_id = ? ORDER BY created_at ASC, notification_id ASC',
            (str(task_id or '').strip(), str(epoch_id or '').strip()),
        )
        return [self._parse(row['payload_json'], TaskNodeNotification) for row in rows]

    @staticmethod
    def _parse_iso_datetime(value: Any) -> datetime | None:
        text = str(value or '').strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError:
            return None

    def acquire_worker_lease(
        self,
        *,
        role: str,
        worker_id: str,
        holder_pid: int,
        acquired_at: str,
        heartbeat_at: str,
        expires_at: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        normalized_role = str(role or '').strip()
        if not normalized_role:
            raise ValueError('worker_lease_role_required')
        normalized_worker_id = str(worker_id or '').strip()
        if not normalized_worker_id:
            raise ValueError('worker_lease_worker_id_required')
        normalized_payload = dict(payload or {})
        normalized_pid = max(0, int(holder_pid or 0))

        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            row = conn.execute(
                'SELECT role, worker_id, holder_pid, acquired_at, heartbeat_at, expires_at, payload_json FROM worker_leases WHERE role = ?',
                (normalized_role,),
            ).fetchone()
            if row is None:
                conn.execute(
                    'INSERT INTO worker_leases (role, worker_id, holder_pid, acquired_at, heartbeat_at, expires_at, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (
                        normalized_role,
                        normalized_worker_id,
                        normalized_pid,
                        acquired_at,
                        heartbeat_at,
                        expires_at,
                        json.dumps(normalized_payload, ensure_ascii=False),
                    ),
                )
                return {
                    'acquired': True,
                    'takeover': False,
                    'role': normalized_role,
                    'worker_id': normalized_worker_id,
                    'holder_pid': normalized_pid,
                    'acquired_at': acquired_at,
                    'heartbeat_at': heartbeat_at,
                    'expires_at': expires_at,
                    'payload': normalized_payload,
                }

            current = self._worker_lease_row(row)
            current_expires_at = self._parse_iso_datetime(current.get('expires_at'))
            requested_at = self._parse_iso_datetime(acquired_at)
            current_worker_id = str(current.get('worker_id') or '').strip()
            can_take = current_worker_id == normalized_worker_id
            if not can_take and current_expires_at is not None and requested_at is not None:
                can_take = current_expires_at <= requested_at
            if not can_take:
                return {
                    'acquired': False,
                    'takeover': False,
                    **current,
                }

            conn.execute(
                'UPDATE worker_leases SET worker_id = ?, holder_pid = ?, acquired_at = ?, heartbeat_at = ?, expires_at = ?, payload_json = ? '
                'WHERE role = ?',
                (
                    normalized_worker_id,
                    normalized_pid,
                    acquired_at,
                    heartbeat_at,
                    expires_at,
                    json.dumps(normalized_payload, ensure_ascii=False),
                    normalized_role,
                ),
            )
            return {
                'acquired': True,
                'takeover': current_worker_id not in {'', normalized_worker_id},
                'previous_worker_id': current_worker_id,
                'role': normalized_role,
                'worker_id': normalized_worker_id,
                'holder_pid': normalized_pid,
                'acquired_at': acquired_at,
                'heartbeat_at': heartbeat_at,
                'expires_at': expires_at,
                'payload': normalized_payload,
            }

        return self._run_write(operation)

    def renew_worker_lease(
        self,
        *,
        role: str,
        worker_id: str,
        heartbeat_at: str,
        expires_at: str,
        payload: dict[str, object],
    ) -> bool:
        normalized_role = str(role or '').strip()
        normalized_worker_id = str(worker_id or '').strip()
        if not normalized_role or not normalized_worker_id:
            return False

        def operation(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                'SELECT worker_id FROM worker_leases WHERE role = ?',
                (normalized_role,),
            ).fetchone()
            if row is None or str(row['worker_id'] or '').strip() != normalized_worker_id:
                return False
            conn.execute(
                'UPDATE worker_leases SET heartbeat_at = ?, expires_at = ?, payload_json = ? WHERE role = ? AND worker_id = ?',
                (
                    heartbeat_at,
                    expires_at,
                    json.dumps(dict(payload or {}), ensure_ascii=False),
                    normalized_role,
                    normalized_worker_id,
                ),
            )
            return True

        return bool(self._run_write(operation))

    def get_worker_lease(self, role: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT role, worker_id, holder_pid, acquired_at, heartbeat_at, expires_at, payload_json FROM worker_leases WHERE role = ?',
            (str(role or '').strip(),),
        )
        return self._worker_lease_row(row) if row else None

    def release_worker_lease(self, *, role: str, worker_id: str) -> None:
        normalized_role = str(role or '').strip()
        normalized_worker_id = str(worker_id or '').strip()
        if not normalized_role or not normalized_worker_id:
            return
        self._execute_write(
            'DELETE FROM worker_leases WHERE role = ? AND worker_id = ?',
            (normalized_role, normalized_worker_id),
        )

    def record_shutdown_pause_entry(
        self,
        *,
        kind: str,
        ref_id: str,
        channel: str = '',
        chat_id: str = '',
        created_at: str | None = None,
    ) -> str:
        """Upsert a graceful-shutdown pause ledger row (kind=task|session).

        The row tells the next startup which paused work was frozen by a clean
        process exit (as opposed to a user action or a crash), so it can be
        resumed automatically instead of being left paused or treated as an
        abnormal interruption.
        """
        normalized_kind = str(kind or '').strip().lower()
        normalized_ref = str(ref_id or '').strip()
        if normalized_kind not in {'task', 'session'} or not normalized_ref:
            raise ValueError('invalid_shutdown_pause_entry')
        entry_key = f'{normalized_kind}:{normalized_ref}'
        stamped_at = str(created_at or '').strip() or datetime.now().astimezone().isoformat(timespec='seconds')
        self._upsert(
            'shutdown_pause_registry',
            ['entry_key', 'kind', 'ref_id', 'channel', 'chat_id', 'created_at'],
            [
                entry_key,
                normalized_kind,
                normalized_ref,
                str(channel or '').strip(),
                str(chat_id or '').strip(),
                stamped_at,
            ],
            'entry_key',
        )
        return entry_key

    def list_shutdown_pause_entries(self, kind: str | None = None) -> list[dict[str, Any]]:
        normalized_kind = str(kind or '').strip().lower()
        if normalized_kind:
            rows = self._fetchall(
                'SELECT entry_key, kind, ref_id, channel, chat_id, created_at '
                'FROM shutdown_pause_registry WHERE kind = ? ORDER BY created_at ASC, entry_key ASC',
                (normalized_kind,),
            )
        else:
            rows = self._fetchall(
                'SELECT entry_key, kind, ref_id, channel, chat_id, created_at '
                'FROM shutdown_pause_registry ORDER BY created_at ASC, entry_key ASC'
            )
        return [dict(row) for row in rows]

    @staticmethod
    def _shutdown_pause_entry_key(kind: str, ref_id: str) -> str:
        return f"{str(kind or '').strip().lower()}:{str(ref_id or '').strip()}"

    def mark_shutdown_pause_entry_consumed(self, *, kind: str, ref_id: str) -> bool:
        entry_key = self._shutdown_pause_entry_key(kind, ref_id)

        def operation(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                'DELETE FROM shutdown_pause_registry WHERE entry_key = ?',
                (entry_key,),
            )
            return bool(cursor.rowcount)

        return bool(self._run_write(operation))

    _EVENT_SUBSCRIPTION_COLUMNS = (
        'subscription_id, name, enabled, target_kind, session_key, task_id, node_id, '
        'instruction, condition_note, secret_hash, credential_path, owner_session_key, '
        'owner_task_id, owner_node_id, created_at, updated_at, removed_at, last_event_at, '
        'last_delivery_error'
    )
    _EXTERNAL_EVENT_COLUMNS = (
        'event_id, subscription_id, idempotency_key, event_type, occurred_at, payload_json, '
        'status, delivery_detail_json, created_at, updated_at'
    )

    @staticmethod
    def _event_subscription_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        record = dict(row)
        record['enabled'] = bool(record.get('enabled'))
        record['removed'] = bool(str(record.get('removed_at') or '').strip())
        return record

    @staticmethod
    def _external_event_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        record = dict(row)
        payload_json = str(record.pop('payload_json', '') or '')
        detail_json = str(record.pop('delivery_detail_json', '') or '{}')
        try:
            record['payload'] = json.loads(payload_json) if payload_json else {}
        except (TypeError, json.JSONDecodeError):
            record['payload'] = {}
        try:
            record['delivery_detail'] = json.loads(detail_json) if detail_json else {}
        except (TypeError, json.JSONDecodeError):
            record['delivery_detail'] = {}
        return record

    def create_event_subscription(self, record: dict[str, Any]) -> dict[str, Any]:
        payload = dict(record or {})
        subscription_id = str(payload.get('subscription_id') or '').strip()
        if not subscription_id:
            raise ValueError('subscription_id_required')

        def operation(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.execute(
                'INSERT INTO event_subscriptions ('
                + self._EVENT_SUBSCRIPTION_COLUMNS
                + ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    subscription_id,
                    str(payload.get('name') or ''),
                    1 if payload.get('enabled') else 0,
                    str(payload.get('target_kind') or ''),
                    str(payload.get('session_key') or ''),
                    str(payload.get('task_id') or ''),
                    str(payload.get('node_id') or ''),
                    str(payload.get('instruction') or ''),
                    str(payload.get('condition_note') or ''),
                    str(payload.get('secret_hash') or ''),
                    str(payload.get('credential_path') or ''),
                    str(payload.get('owner_session_key') or ''),
                    str(payload.get('owner_task_id') or ''),
                    str(payload.get('owner_node_id') or ''),
                    str(payload.get('created_at') or ''),
                    str(payload.get('updated_at') or ''),
                    str(payload.get('removed_at') or ''),
                    str(payload.get('last_event_at') or ''),
                    str(payload.get('last_delivery_error') or ''),
                ),
            )
            row = conn.execute(
                'SELECT ' + self._EVENT_SUBSCRIPTION_COLUMNS
                + ' FROM event_subscriptions WHERE subscription_id = ?',
                (subscription_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError('event_subscription_persist_failed')
            return self._event_subscription_row(row)

        return self._run_write(operation)

    def get_event_subscription(self, subscription_id: str) -> dict[str, Any] | None:
        row = self._fetchone(
            'SELECT ' + self._EVENT_SUBSCRIPTION_COLUMNS
            + ' FROM event_subscriptions WHERE subscription_id = ?',
            (str(subscription_id or '').strip(),),
        )
        return self._event_subscription_row(row)

    def list_event_subscriptions(
        self,
        *,
        owner_session_key: str = '',
        owner_task_id: str = '',
        include_removed: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[object] = []
        session_key = str(owner_session_key or '').strip()
        task_id = str(owner_task_id or '').strip()
        if session_key:
            clauses.append('owner_session_key = ?')
            params.append(session_key)
        if task_id:
            clauses.append('owner_task_id = ?')
            params.append(task_id)
        if not include_removed:
            clauses.append("removed_at = ''")
        where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = self._fetchall(
            'SELECT ' + self._EVENT_SUBSCRIPTION_COLUMNS
            + ' FROM event_subscriptions'
            + where
            + ' ORDER BY created_at ASC, subscription_id ASC',
            tuple(params),
        )
        return [self._event_subscription_row(row) for row in rows]

    def set_event_subscription_enabled(
        self,
        subscription_id: str,
        *,
        enabled: bool,
        updated_at: str,
    ) -> dict[str, Any] | None:
        key = str(subscription_id or '').strip()

        def operation(conn: sqlite3.Connection) -> dict[str, Any] | None:
            conn.execute(
                "UPDATE event_subscriptions SET enabled = ?, updated_at = ? "
                "WHERE subscription_id = ? AND removed_at = ''",
                (1 if enabled else 0, str(updated_at or ''), key),
            )
            row = conn.execute(
                'SELECT ' + self._EVENT_SUBSCRIPTION_COLUMNS
                + ' FROM event_subscriptions WHERE subscription_id = ?',
                (key,),
            ).fetchone()
            return self._event_subscription_row(row)

        return self._run_write(operation)

    def update_event_subscription_secret(
        self,
        subscription_id: str,
        *,
        secret_hash: str,
        credential_path: str,
        updated_at: str,
    ) -> dict[str, Any] | None:
        key = str(subscription_id or '').strip()

        def operation(conn: sqlite3.Connection) -> dict[str, Any] | None:
            conn.execute(
                "UPDATE event_subscriptions SET secret_hash = ?, credential_path = ?, updated_at = ? "
                "WHERE subscription_id = ? AND removed_at = ''",
                (str(secret_hash or ''), str(credential_path or ''), str(updated_at or ''), key),
            )
            row = conn.execute(
                'SELECT ' + self._EVENT_SUBSCRIPTION_COLUMNS
                + ' FROM event_subscriptions WHERE subscription_id = ?',
                (key,),
            ).fetchone()
            return self._event_subscription_row(row)

        return self._run_write(operation)

    def remove_event_subscription(self, subscription_id: str, *, updated_at: str) -> dict[str, Any] | None:
        key = str(subscription_id or '').strip()

        def operation(conn: sqlite3.Connection) -> dict[str, Any] | None:
            conn.execute(
                "UPDATE event_subscriptions SET enabled = 0, removed_at = ?, updated_at = ?, "
                "last_delivery_error = ? WHERE subscription_id = ? AND removed_at = ''",
                (str(updated_at or ''), str(updated_at or ''), 'subscription_removed', key),
            )
            row = conn.execute(
                'SELECT ' + self._EVENT_SUBSCRIPTION_COLUMNS
                + ' FROM event_subscriptions WHERE subscription_id = ?',
                (key,),
            ).fetchone()
            return self._event_subscription_row(row)

        return self._run_write(operation)

    def touch_event_subscription(
        self,
        subscription_id: str,
        *,
        updated_at: str,
        last_event_at: str | None = None,
        last_delivery_error: str | None = None,
    ) -> None:
        key = str(subscription_id or '').strip()
        if not key:
            return
        assignments = ['updated_at = ?']
        params: list[object] = [str(updated_at or '')]
        if last_event_at is not None:
            assignments.append('last_event_at = ?')
            params.append(str(last_event_at or ''))
        if last_delivery_error is not None:
            assignments.append('last_delivery_error = ?')
            params.append(str(last_delivery_error or ''))
        params.append(key)
        self._execute_write(
            'UPDATE event_subscriptions SET ' + ', '.join(assignments) + ' WHERE subscription_id = ?',
            tuple(params),
        )

    def insert_external_event(self, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        payload = dict(record or {})
        event_id = str(payload.get('event_id') or '').strip()
        subscription_id = str(payload.get('subscription_id') or '').strip()
        idempotency_key = str(payload.get('idempotency_key') or '').strip()
        if not event_id or not subscription_id or not idempotency_key:
            raise ValueError('external_event_identity_required')
        created_at = str(payload.get('created_at') or '')
        payload_json = json.dumps(payload.get('payload') or {}, ensure_ascii=False)
        detail_json = json.dumps(payload.get('delivery_detail') or {}, ensure_ascii=False)

        def operation(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            try:
                conn.execute(
                    'INSERT INTO external_event_inbox ('
                    + self._EXTERNAL_EVENT_COLUMNS
                    + ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        event_id,
                        subscription_id,
                        idempotency_key,
                        str(payload.get('event_type') or ''),
                        str(payload.get('occurred_at') or ''),
                        payload_json,
                        str(payload.get('status') or 'pending'),
                        detail_json,
                        created_at,
                        str(payload.get('updated_at') or created_at),
                    ),
                )
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    'SELECT ' + self._EXTERNAL_EVENT_COLUMNS
                    + ' FROM external_event_inbox WHERE subscription_id = ? AND idempotency_key = ?',
                    (subscription_id, idempotency_key),
                ).fetchone()
                if existing is None:
                    raise
                return self._external_event_row(existing), False
            row = conn.execute(
                'SELECT ' + self._EXTERNAL_EVENT_COLUMNS
                + ' FROM external_event_inbox WHERE event_id = ?',
                (event_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError('external_event_persist_failed')
            conn.execute(
                'UPDATE event_subscriptions SET last_event_at = ?, updated_at = ? '
                'WHERE subscription_id = ?',
                (created_at, created_at, subscription_id),
            )
            return self._external_event_row(row), True

        return self._run_write(operation)

    def get_external_event(self, event_id: str) -> dict[str, Any] | None:
        row = self._fetchone(
            'SELECT ' + self._EXTERNAL_EVENT_COLUMNS
            + ' FROM external_event_inbox WHERE event_id = ?',
            (str(event_id or '').strip(),),
        )
        return self._external_event_row(row)

    def list_pending_external_events(self, *, limit: int = 200) -> list[dict[str, Any]]:
        rows = self._fetchall(
            'SELECT ' + self._EXTERNAL_EVENT_COLUMNS
            + " FROM external_event_inbox WHERE status = 'pending' "
            'ORDER BY created_at ASC, event_id ASC LIMIT ?',
            (max(1, int(limit or 200)),),
        )
        return [self._external_event_row(row) for row in rows]

    def list_external_events_for_subscription(
        self,
        subscription_id: str,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        rows = self._fetchall(
            'SELECT ' + self._EXTERNAL_EVENT_COLUMNS
            + ' FROM external_event_inbox WHERE subscription_id = ? '
            'ORDER BY created_at DESC, event_id DESC LIMIT ?',
            (str(subscription_id or '').strip(), max(1, int(limit or 20))),
        )
        return [self._external_event_row(row) for row in rows]

    def mark_external_event_status(
        self,
        event_id: str,
        *,
        status: str,
        detail: dict[str, Any] | None = None,
        updated_at: str,
    ) -> dict[str, Any] | None:
        key = str(event_id or '').strip()
        normalized_status = str(status or '').strip().lower() or 'pending'
        detail_json = json.dumps(dict(detail or {}), ensure_ascii=False)

        def operation(conn: sqlite3.Connection) -> dict[str, Any] | None:
            if normalized_status == 'pending':
                conn.execute(
                    "UPDATE external_event_inbox SET delivery_detail_json = ?, updated_at = ? "
                    "WHERE event_id = ? AND status = 'pending'",
                    (detail_json, str(updated_at or ''), key),
                )
            else:
                conn.execute(
                    "UPDATE external_event_inbox SET status = ?, delivery_detail_json = ?, updated_at = ? "
                    "WHERE event_id = ? AND status = 'pending'",
                    (normalized_status, detail_json, str(updated_at or ''), key),
                )
            row = conn.execute(
                'SELECT ' + self._EXTERNAL_EVENT_COLUMNS
                + ' FROM external_event_inbox WHERE event_id = ?',
                (key,),
            ).fetchone()
            return self._external_event_row(row)

        return self._run_write(operation)

    def put_task_terminal_outbox(
        self,
        *,
        dedupe_key: str,
        task_id: str,
        session_id: str,
        created_at: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        key = str(dedupe_key or '').strip()
        if not key:
            raise ValueError('dedupe_key_required')
        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            row = conn.execute(
                'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json '
                'FROM task_terminal_outbox WHERE dedupe_key = ?',
                (key,),
            ).fetchone()
            if row is None:
                payload_json = json.dumps(payload, ensure_ascii=False)
                conn.execute(
                    'INSERT INTO task_terminal_outbox (dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (key, task_id, session_id, 'pending', created_at, created_at, '', 0, '', '', None, '', payload_json),
                )
                row = conn.execute(
                    'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json '
                    'FROM task_terminal_outbox WHERE dedupe_key = ?',
                    (key,),
                ).fetchone()
            return self._task_terminal_outbox_row(row)
        return self._run_write(operation)

    def get_task_terminal_outbox(self, dedupe_key: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json '
            'FROM task_terminal_outbox WHERE dedupe_key = ?',
            (str(dedupe_key or '').strip(),),
        )
        return self._task_terminal_outbox_row(row) if row else None

    def list_pending_task_terminal_outbox(self, *, limit: int = 200) -> list[dict[str, object]]:
        # 只取 'pending'：'abandoned' 是投递上限耗尽后的留痕终态，不得被常驻补投
        # 循环无限撞（2026-09-23 task:543e0f15d798 滞留 1h39m 的形状）。
        rows = self._fetchall(
            'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json '
            "FROM task_terminal_outbox WHERE delivery_state = ? ORDER BY created_at ASC LIMIT ?",
            ('pending', max(1, int(limit or 200))),
        )
        return [self._task_terminal_outbox_row(row) for row in rows]

    def mark_task_terminal_outbox_enqueue_result(
        self,
        dedupe_key: str,
        *,
        accepted: bool | None,
        rejected_reason: str,
        updated_at: str,
    ) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return

        def operation(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                'SELECT accepted FROM task_terminal_outbox WHERE dedupe_key = ?',
                (key,),
            ).fetchone()
            if row is None:
                return
            current_accepted_raw = row['accepted']
            current_accepted = None if current_accepted_raw is None else bool(int(current_accepted_raw))
            next_accepted = None if accepted is None else bool(accepted)
            if current_accepted is True and next_accepted is False:
                return
            conn.execute(
                'UPDATE task_terminal_outbox SET updated_at = ?, accepted = ?, rejected_reason = ? WHERE dedupe_key = ?',
                (
                    str(updated_at or ''),
                    None if next_accepted is None else (1 if next_accepted else 0),
                    '' if next_accepted is True else str(rejected_reason or ''),
                    key,
                ),
            )

        self._run_write(operation)

    def mark_task_terminal_outbox_attempt(
        self,
        dedupe_key: str,
        *,
        attempted_at: str,
        error_text: str,
        attempt_limit: int = 0,
    ) -> None:
        """记一次失败投递；``attempt_limit>0`` 且累计次数达上限时落 'abandoned'。

        'abandoned' 是留痕终态而非删除：attempts / last_error 全部保留，供
        「重启后才自动回复旧结果」这类事故反查是哪一行、卡了多久、错在哪。
        """
        key = str(dedupe_key or '').strip()
        if not key:
            return
        limit = max(0, int(attempt_limit or 0))
        def operation(conn: sqlite3.Connection) -> None:
            row = conn.execute('SELECT attempts, delivery_state FROM task_terminal_outbox WHERE dedupe_key = ?', (key,)).fetchone()
            if row is None:
                return
            delivery_state = str(row['delivery_state'] or '').strip() or 'pending'
            if delivery_state in {'delivered', 'abandoned'}:
                return
            attempts = int(row['attempts'] or 0) + 1
            next_state = 'abandoned' if limit and attempts >= limit else 'pending'
            conn.execute(
                'UPDATE task_terminal_outbox SET delivery_state = ?, updated_at = ?, attempts = ?, last_attempt_at = ?, last_error = ? WHERE dedupe_key = ?',
                (next_state, attempted_at, attempts, attempted_at, str(error_text or ''), key),
            )
        self._run_write(operation)

    def mark_task_terminal_outbox_delivered(self, dedupe_key: str, *, delivered_at: str) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return
        # last_error 不再清空：投递最终成功但曾反复失败，正是需要留下的形状
        # （2026-09-23 取证时 last_error 已被清成空串，拿不到原始错误）。
        self._execute_write(
            'UPDATE task_terminal_outbox SET delivery_state = ?, updated_at = ?, delivered_at = ?, accepted = ?, rejected_reason = ? WHERE dedupe_key = ?',
            ('delivered', delivered_at, delivered_at, 1, '', key),
        )

    def put_tool_job(
        self,
        *,
        job_id: str,
        session_id: str,
        turn_id: str,
        tool_call_id: str,
        tool_name: str,
        args_hash: str,
        hint: str,
        status: str,
        started_at: str,
        updated_at: str,
        timeout_seconds: float,
        owner_pid: int,
        recovery_policy: str,
        payload: dict[str, object] | None = None,
        owner_kind: str = 'session',
        task_id: str = '',
        node_id: str = '',
        purpose: str = '',
    ) -> dict[str, object]:
        normalized_job_id = str(job_id or '').strip()
        if not normalized_job_id:
            raise ValueError('job_id_required')

        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            row = conn.execute(
                'SELECT job_id, session_id, turn_id, tool_call_id, tool_name, args_hash, hint, status, started_at, finished_at, updated_at, timeout_seconds, owner_pid, recovery_policy, stop_requested_by_user, result_preview, result_ref, log_path, payload_json, owner_kind, task_id, node_id, purpose '
                'FROM tool_jobs WHERE job_id = ?',
                (normalized_job_id,),
            ).fetchone()
            if row is None:
                payload_json = json.dumps(payload or {}, ensure_ascii=False)
                conn.execute(
                    'INSERT INTO tool_jobs (job_id, session_id, turn_id, tool_call_id, tool_name, args_hash, hint, status, started_at, finished_at, updated_at, timeout_seconds, owner_pid, recovery_policy, stop_requested_by_user, result_preview, result_ref, log_path, payload_json, owner_kind, task_id, node_id, purpose) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        normalized_job_id,
                        str(session_id or ''),
                        str(turn_id or ''),
                        str(tool_call_id or ''),
                        str(tool_name or 'tool'),
                        str(args_hash or ''),
                        str(hint or ''),
                        str(status or 'running'),
                        str(started_at or ''),
                        '',
                        str(updated_at or started_at or ''),
                        float(timeout_seconds or 0),
                        int(owner_pid or 0),
                        str(recovery_policy or 'model_decide'),
                        0,
                        '',
                        '',
                        '',
                        payload_json,
                        str(owner_kind or 'session'),
                        str(task_id or ''),
                        str(node_id or ''),
                        str(purpose or ''),
                    ),
                )
                row = conn.execute(
                    'SELECT job_id, session_id, turn_id, tool_call_id, tool_name, args_hash, hint, status, started_at, finished_at, updated_at, timeout_seconds, owner_pid, recovery_policy, stop_requested_by_user, result_preview, result_ref, log_path, payload_json, owner_kind, task_id, node_id, purpose '
                    'FROM tool_jobs WHERE job_id = ?',
                    (normalized_job_id,),
                ).fetchone()
            return self._tool_job_row(row)

        return self._run_write(operation)

    def get_tool_job(self, job_id: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT job_id, session_id, turn_id, tool_call_id, tool_name, args_hash, hint, status, started_at, finished_at, updated_at, timeout_seconds, owner_pid, recovery_policy, stop_requested_by_user, result_preview, result_ref, log_path, payload_json, owner_kind, task_id, node_id, purpose '
            'FROM tool_jobs WHERE job_id = ?',
            (str(job_id or '').strip(),),
        )
        return self._tool_job_row(row) if row else None

    def update_tool_job(
        self,
        job_id: str,
        *,
        updated_at: str,
        status: str | None = None,
        finished_at: str | None = None,
        stop_requested_by_user: bool | None = None,
        result_preview: str | None = None,
        result_ref: str | None = None,
        log_path: str | None = None,
        payload: dict[str, object] | None = None,
    ) -> None:
        normalized_job_id = str(job_id or '').strip()
        if not normalized_job_id:
            return
        assignments: list[str] = ['updated_at = ?']
        values: list[object] = [str(updated_at or '')]
        for column, value in (
            ('status', status),
            ('finished_at', finished_at),
            ('result_preview', result_preview),
            ('result_ref', result_ref),
            ('log_path', log_path),
        ):
            if value is None:
                continue
            assignments.append(f'{column} = ?')
            values.append(str(value))
        if stop_requested_by_user is not None:
            assignments.append('stop_requested_by_user = ?')
            values.append(1 if stop_requested_by_user else 0)
        if payload is not None:
            assignments.append('payload_json = ?')
            values.append(json.dumps(payload, ensure_ascii=False))
        values.append(normalized_job_id)
        self._execute_write(
            f'UPDATE tool_jobs SET {", ".join(assignments)} WHERE job_id = ?',
            tuple(values),
        )

    def list_tool_jobs(
        self,
        *,
        session_id: str | None = None,
        statuses: tuple[str, ...] | None = None,
        limit: int = 200,
        owner_kind: str | None = None,
        task_id: str | None = None,
        node_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> list[dict[str, object]]:
        clauses: list[str] = []
        params: list[object] = []
        normalized_session_id = str(session_id or '').strip()
        if normalized_session_id:
            clauses.append('session_id = ?')
            params.append(normalized_session_id)
        normalized_owner_kind = str(owner_kind or '').strip()
        if normalized_owner_kind:
            clauses.append('owner_kind = ?')
            params.append(normalized_owner_kind)
        normalized_task_id = str(task_id or '').strip()
        if normalized_task_id:
            clauses.append('task_id = ?')
            params.append(normalized_task_id)
        normalized_node_id = str(node_id or '').strip()
        if normalized_node_id:
            clauses.append('node_id = ?')
            params.append(normalized_node_id)
        normalized_tool_call_id = str(tool_call_id or '').strip()
        if normalized_tool_call_id:
            clauses.append('tool_call_id = ?')
            params.append(normalized_tool_call_id)
        normalized_statuses = tuple(str(item or '').strip() for item in (statuses or ()) if str(item or '').strip())
        if normalized_statuses:
            clauses.append(f'status IN ({", ".join("?" for _ in normalized_statuses)})')
            params.extend(normalized_statuses)
        where = f'WHERE {" AND ".join(clauses)} ' if clauses else ''
        params.append(max(1, int(limit or 200)))
        rows = self._fetchall(
            'SELECT job_id, session_id, turn_id, tool_call_id, tool_name, args_hash, hint, status, started_at, finished_at, updated_at, timeout_seconds, owner_pid, recovery_policy, stop_requested_by_user, result_preview, result_ref, log_path, payload_json, owner_kind, task_id, node_id, purpose '
            f'FROM tool_jobs {where}ORDER BY updated_at DESC LIMIT ?',
            tuple(params),
        )
        return [self._tool_job_row(row) for row in rows]

    def count_tool_jobs(self, *, statuses: tuple[str, ...] | None = None) -> int:
        """按状态数后台工具作业；概览只要一个数，不把整行读回来。"""
        normalized = tuple(str(item or '').strip() for item in (statuses or ()) if str(item or '').strip())
        if normalized:
            row = self._fetchone_light(
                f'SELECT COUNT(*) AS total FROM tool_jobs WHERE status IN ({", ".join("?" for _ in normalized)})',
                normalized,
            )
        else:
            row = self._fetchone_light('SELECT COUNT(*) AS total FROM tool_jobs')
        return int(row['total']) if row is not None else 0

    def delete_tool_jobs_for_task(self, task_id: str) -> int:
        """任务删除时按 task_id 清掉节点后台作业行与对应 outbox 行。"""
        normalized_task_id = str(task_id or '').strip()
        if not normalized_task_id:
            return 0

        def operation(conn: sqlite3.Connection) -> int:
            job_ids = [
                str(row[0] or '')
                for row in conn.execute(
                    'SELECT job_id FROM tool_jobs WHERE owner_kind = ? AND task_id = ?',
                    ('node', normalized_task_id),
                ).fetchall()
            ]
            deleted = 0
            if job_ids:
                placeholders = ', '.join('?' for _ in job_ids)
                cursor = conn.execute(
                    f'DELETE FROM tool_jobs WHERE job_id IN ({placeholders})',
                    tuple(job_ids),
                )
                deleted += max(0, int(cursor.rowcount or 0))
            cursor = conn.execute(
                "DELETE FROM tool_job_outbox WHERE owner_kind = 'node' AND session_id = ?",
                (normalized_task_id,),
            )
            deleted += max(0, int(cursor.rowcount or 0))
            return deleted

        return int(self._run_write(operation) or 0)

    def prune_tool_jobs(self, *, before_iso: str) -> int:
        cutoff = str(before_iso or '').strip()
        if not cutoff:
            return 0

        def operation(conn: sqlite3.Connection) -> int:
            deleted = 0
            cursor = conn.execute(
                "DELETE FROM tool_jobs WHERE status NOT IN ('running', 'stopping') AND updated_at < ?",
                (cutoff,),
            )
            deleted += max(0, int(cursor.rowcount or 0))
            cursor = conn.execute(
                "DELETE FROM tool_job_outbox WHERE delivery_state IN ('delivered', 'abandoned') AND updated_at < ?",
                (cutoff,),
            )
            deleted += max(0, int(cursor.rowcount or 0))
            return deleted

        return int(self._run_write(operation) or 0)

    def put_tool_job_outbox(
        self,
        *,
        dedupe_key: str,
        job_id: str,
        session_id: str,
        created_at: str,
        payload: dict[str, object],
        owner_kind: str = 'session',
    ) -> dict[str, object]:
        key = str(dedupe_key or '').strip()
        if not key:
            raise ValueError('dedupe_key_required')

        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            row = conn.execute(
                'SELECT dedupe_key, job_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json, owner_kind '
                'FROM tool_job_outbox WHERE dedupe_key = ?',
                (key,),
            ).fetchone()
            if row is None:
                payload_json = json.dumps(payload, ensure_ascii=False)
                conn.execute(
                    'INSERT INTO tool_job_outbox (dedupe_key, job_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json, owner_kind) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (key, str(job_id or ''), str(session_id or ''), 'pending', created_at, created_at, '', 0, '', '', None, '', payload_json, str(owner_kind or 'session')),
                )
                row = conn.execute(
                    'SELECT dedupe_key, job_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json, owner_kind '
                    'FROM tool_job_outbox WHERE dedupe_key = ?',
                    (key,),
                ).fetchone()
            return self._tool_job_outbox_row(row)

        return self._run_write(operation)

    def get_tool_job_outbox(self, dedupe_key: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT dedupe_key, job_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json, owner_kind '
            'FROM tool_job_outbox WHERE dedupe_key = ?',
            (str(dedupe_key or '').strip(),),
        )
        return self._tool_job_outbox_row(row) if row else None

    def list_pending_tool_job_outbox(
        self, *, limit: int = 200, owner_kind: str | None = None
    ) -> list[dict[str, object]]:
        clauses = ['delivery_state = ?']
        params: list[object] = ['pending']
        normalized_owner_kind = str(owner_kind or '').strip()
        if normalized_owner_kind:
            clauses.append('owner_kind = ?')
            params.append(normalized_owner_kind)
        params.append(max(1, int(limit or 200)))
        rows = self._fetchall(
            'SELECT dedupe_key, job_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, accepted, rejected_reason, payload_json, owner_kind '
            f'FROM tool_job_outbox WHERE {" AND ".join(clauses)} ORDER BY created_at ASC LIMIT ?',
            tuple(params),
        )
        return [self._tool_job_outbox_row(row) for row in rows]

    def mark_tool_job_outbox_enqueue_result(
        self,
        dedupe_key: str,
        *,
        accepted: bool | None,
        rejected_reason: str,
        updated_at: str,
    ) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return

        def operation(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                'SELECT accepted FROM tool_job_outbox WHERE dedupe_key = ?',
                (key,),
            ).fetchone()
            if row is None:
                return
            current_accepted_raw = row['accepted']
            current_accepted = None if current_accepted_raw is None else bool(int(current_accepted_raw))
            next_accepted = None if accepted is None else bool(accepted)
            if current_accepted is True and next_accepted is False:
                return
            conn.execute(
                'UPDATE tool_job_outbox SET updated_at = ?, accepted = ?, rejected_reason = ? WHERE dedupe_key = ?',
                (
                    str(updated_at or ''),
                    None if next_accepted is None else (1 if next_accepted else 0),
                    '' if next_accepted is True else str(rejected_reason or ''),
                    key,
                ),
            )

        self._run_write(operation)

    def mark_tool_job_outbox_attempt(
        self,
        dedupe_key: str,
        *,
        attempted_at: str,
        error_text: str,
        attempt_limit: int = 0,
    ) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return
        limit = max(0, int(attempt_limit or 0))

        def operation(conn: sqlite3.Connection) -> None:
            row = conn.execute('SELECT attempts, delivery_state FROM tool_job_outbox WHERE dedupe_key = ?', (key,)).fetchone()
            if row is None:
                return
            delivery_state = str(row['delivery_state'] or '').strip() or 'pending'
            if delivery_state in {'delivered', 'abandoned'}:
                return
            attempts = int(row['attempts'] or 0) + 1
            next_state = 'abandoned' if limit and attempts >= limit else 'pending'
            conn.execute(
                'UPDATE tool_job_outbox SET delivery_state = ?, updated_at = ?, attempts = ?, last_attempt_at = ?, last_error = ? WHERE dedupe_key = ?',
                (next_state, attempted_at, attempts, attempted_at, str(error_text or ''), key),
            )

        self._run_write(operation)

    def mark_tool_job_outbox_delivered(self, dedupe_key: str, *, delivered_at: str) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return
        self._execute_write(
            'UPDATE tool_job_outbox SET delivery_state = ?, updated_at = ?, delivered_at = ?, accepted = ?, rejected_reason = ? WHERE dedupe_key = ?',
            ('delivered', delivered_at, delivered_at, 1, '', key),
        )

    def put_task_stall_outbox(
        self,
        *,
        dedupe_key: str,
        task_id: str,
        session_id: str,
        created_at: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        key = str(dedupe_key or '').strip()
        if not key:
            raise ValueError('dedupe_key_required')
        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            row = conn.execute(
                'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
                'FROM task_stall_outbox WHERE dedupe_key = ?',
                (key,),
            ).fetchone()
            if row is None:
                payload_json = json.dumps(payload, ensure_ascii=False)
                conn.execute(
                    'INSERT INTO task_stall_outbox (dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (key, task_id, session_id, 'pending', created_at, created_at, '', 0, '', '', payload_json),
                )
                row = conn.execute(
                    'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
                    'FROM task_stall_outbox WHERE dedupe_key = ?',
                    (key,),
                ).fetchone()
            return self._task_stall_outbox_row(row)
        return self._run_write(operation)

    def get_task_stall_outbox(self, dedupe_key: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
            'FROM task_stall_outbox WHERE dedupe_key = ?',
            (str(dedupe_key or '').strip(),),
        )
        return self._task_stall_outbox_row(row) if row else None

    def list_pending_task_stall_outbox(self, *, limit: int = 200) -> list[dict[str, object]]:
        rows = self._fetchall(
            'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
            'FROM task_stall_outbox WHERE delivery_state != ? ORDER BY created_at ASC LIMIT ?',
            ('delivered', max(1, int(limit or 200))),
        )
        return [self._task_stall_outbox_row(row) for row in rows]

    def count_pending_task_stall_outbox(self) -> int:
        """还没送达的失速告警条数（`delivered` / `abandoned` 之外的都算在途）。"""
        row = self._fetchone_light(
            'SELECT COUNT(*) AS total FROM task_stall_outbox WHERE delivery_state NOT IN (?, ?)',
            ('delivered', 'abandoned'),
        )
        return int(row['total']) if row is not None else 0

    def mark_task_stall_outbox_attempt(self, dedupe_key: str, *, attempted_at: str, error_text: str) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return
        def operation(conn: sqlite3.Connection) -> None:
            row = conn.execute('SELECT attempts, delivery_state FROM task_stall_outbox WHERE dedupe_key = ?', (key,)).fetchone()
            if row is None:
                return
            delivery_state = str(row['delivery_state'] or '').strip() or 'pending'
            if delivery_state == 'delivered':
                return
            attempts = int(row['attempts'] or 0) + 1
            conn.execute(
                'UPDATE task_stall_outbox SET delivery_state = ?, updated_at = ?, attempts = ?, last_attempt_at = ?, last_error = ? WHERE dedupe_key = ?',
                ('pending', attempted_at, attempts, attempted_at, str(error_text or ''), key),
            )
        self._run_write(operation)

    def mark_task_stall_outbox_delivered(self, dedupe_key: str, *, delivered_at: str) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return
        self._execute_write(
            'UPDATE task_stall_outbox SET delivery_state = ?, updated_at = ?, delivered_at = ?, last_error = ? WHERE dedupe_key = ?',
            ('delivered', delivered_at, delivered_at, '', key),
        )

    def put_task_distribution_error_outbox(
        self,
        *,
        dedupe_key: str,
        task_id: str,
        session_id: str,
        created_at: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        key = str(dedupe_key or '').strip()
        if not key:
            raise ValueError('dedupe_key_required')
        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            row = conn.execute(
                'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
                'FROM task_distribution_error_outbox WHERE dedupe_key = ?',
                (key,),
            ).fetchone()
            if row is None:
                payload_json = json.dumps(payload, ensure_ascii=False)
                conn.execute(
                    'INSERT INTO task_distribution_error_outbox (dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (key, task_id, session_id, 'pending', created_at, created_at, '', 0, '', '', payload_json),
                )
                row = conn.execute(
                    'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
                    'FROM task_distribution_error_outbox WHERE dedupe_key = ?',
                    (key,),
                ).fetchone()
            return self._task_distribution_error_outbox_row(row)
        return self._run_write(operation)

    def get_task_distribution_error_outbox(self, dedupe_key: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
            'FROM task_distribution_error_outbox WHERE dedupe_key = ?',
            (str(dedupe_key or '').strip(),),
        )
        return self._task_distribution_error_outbox_row(row) if row else None

    def list_pending_task_distribution_error_outbox(self, *, limit: int = 200) -> list[dict[str, object]]:
        rows = self._fetchall(
            'SELECT dedupe_key, task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
            'FROM task_distribution_error_outbox WHERE delivery_state != ? ORDER BY created_at ASC LIMIT ?',
            ('delivered', max(1, int(limit or 200))),
        )
        return [self._task_distribution_error_outbox_row(row) for row in rows]

    def mark_task_distribution_error_outbox_attempt(self, dedupe_key: str, *, attempted_at: str, error_text: str) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return
        def operation(conn: sqlite3.Connection) -> None:
            row = conn.execute('SELECT attempts, delivery_state FROM task_distribution_error_outbox WHERE dedupe_key = ?', (key,)).fetchone()
            if row is None:
                return
            delivery_state = str(row['delivery_state'] or '').strip() or 'pending'
            if delivery_state == 'delivered':
                return
            attempts = int(row['attempts'] or 0) + 1
            conn.execute(
                'UPDATE task_distribution_error_outbox SET delivery_state = ?, updated_at = ?, attempts = ?, last_attempt_at = ?, last_error = ? WHERE dedupe_key = ?',
                ('pending', attempted_at, attempts, attempted_at, str(error_text or ''), key),
            )
        self._run_write(operation)

    def mark_task_distribution_error_outbox_delivered(self, dedupe_key: str, *, delivered_at: str) -> None:
        key = str(dedupe_key or '').strip()
        if not key:
            return
        self._execute_write(
            'UPDATE task_distribution_error_outbox SET delivery_state = ?, updated_at = ?, delivered_at = ?, last_error = ? WHERE dedupe_key = ?',
            ('delivered', delivered_at, delivered_at, '', key),
        )

    def put_task_worker_status_outbox(
        self,
        *,
        worker_id: str,
        created_at: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        key = str(worker_id or '').strip()
        if not key:
            raise ValueError('worker_id_required')
        payload_json = json.dumps(payload, ensure_ascii=False)
        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            row = conn.execute(
                'SELECT worker_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
                'FROM task_worker_status_outbox WHERE worker_id = ?',
                (key,),
            ).fetchone()
            if row is None:
                conn.execute(
                    'INSERT INTO task_worker_status_outbox (worker_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (key, 'pending', created_at, created_at, '', 0, '', '', payload_json),
                )
            else:
                existing_created_at = str(row['created_at'] or created_at).strip() or created_at
                conn.execute(
                    'UPDATE task_worker_status_outbox SET delivery_state = ?, created_at = ?, updated_at = ?, delivered_at = ?, attempts = ?, last_attempt_at = ?, last_error = ?, payload_json = ? '
                    'WHERE worker_id = ?',
                    ('pending', existing_created_at, created_at, '', 0, '', '', payload_json, key),
                )
            row = conn.execute(
                'SELECT worker_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
                'FROM task_worker_status_outbox WHERE worker_id = ?',
                (key,),
            ).fetchone()
            return self._task_worker_status_outbox_row(row)
        return self._run_write(operation)

    def get_task_worker_status_outbox(self, worker_id: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT worker_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
            'FROM task_worker_status_outbox WHERE worker_id = ?',
            (str(worker_id or '').strip(),),
        )
        return self._task_worker_status_outbox_row(row) if row else None

    def list_pending_task_worker_status_outbox(self, *, limit: int = 200) -> list[dict[str, object]]:
        rows = self._fetchall(
            'SELECT worker_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, payload_json '
            'FROM task_worker_status_outbox WHERE delivery_state != ? ORDER BY updated_at ASC LIMIT ?',
            ('delivered', max(1, int(limit or 200))),
        )
        return [self._task_worker_status_outbox_row(row) for row in rows]

    def mark_task_worker_status_outbox_attempt(self, worker_id: str, *, attempted_at: str, error_text: str) -> None:
        key = str(worker_id or '').strip()
        if not key:
            return
        def operation(conn: sqlite3.Connection) -> None:
            row = conn.execute('SELECT attempts, delivery_state FROM task_worker_status_outbox WHERE worker_id = ?', (key,)).fetchone()
            if row is None:
                return
            delivery_state = str(row['delivery_state'] or '').strip() or 'pending'
            if delivery_state == 'delivered':
                return
            attempts = int(row['attempts'] or 0) + 1
            conn.execute(
                'UPDATE task_worker_status_outbox SET delivery_state = ?, attempts = ?, last_attempt_at = ?, last_error = ? WHERE worker_id = ?',
                ('pending', attempts, attempted_at, str(error_text or ''), key),
            )
        self._run_write(operation)

    def mark_task_worker_status_outbox_delivered(self, worker_id: str, *, delivered_at: str) -> None:
        key = str(worker_id or '').strip()
        if not key:
            return
        self._execute_write(
            'UPDATE task_worker_status_outbox SET delivery_state = ?, delivered_at = ?, last_error = ? WHERE worker_id = ?',
            ('delivered', delivered_at, '', key),
        )

    def put_task_summary_outbox(
        self,
        *,
        task_id: str,
        session_id: str,
        created_at: str,
        payload: dict[str, object],
    ) -> dict[str, object]:
        key = str(task_id or '').strip()
        if not key:
            raise ValueError('task_id_required')
        normalized_session_id = str(session_id or 'web:shared').strip() or 'web:shared'
        payload_json = json.dumps(payload, ensure_ascii=False)

        def operation(conn: sqlite3.Connection) -> dict[str, object]:
            # 删除台账守卫：已删任务的迟到摘要 flush 不复活 outbox 行。
            deleted = conn.execute(
                'SELECT 1 FROM task_delete_ledger WHERE task_id = ?', (key,),
            ).fetchone()
            if deleted is not None:
                return {'task_id': key, 'skipped': 'task_deleted'}
            row = conn.execute(
                'SELECT task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, version, payload_json '
                'FROM task_summary_outbox WHERE task_id = ?',
                (key,),
            ).fetchone()
            if row is None:
                conn.execute(
                    'INSERT INTO task_summary_outbox (task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, version, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (key, normalized_session_id, 'pending', created_at, created_at, '', 0, '', '', 1, payload_json),
                )
            else:
                existing_created_at = str(row['created_at'] or created_at).strip() or created_at
                next_version = max(1, int(row['version'] or 0) + 1)
                conn.execute(
                    'UPDATE task_summary_outbox SET session_id = ?, delivery_state = ?, created_at = ?, updated_at = ?, delivered_at = ?, attempts = ?, last_attempt_at = ?, last_error = ?, version = ?, payload_json = ? '
                    'WHERE task_id = ?',
                    (normalized_session_id, 'pending', existing_created_at, created_at, '', 0, '', '', next_version, payload_json, key),
                )
            row = conn.execute(
                'SELECT task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, version, payload_json '
                'FROM task_summary_outbox WHERE task_id = ?',
                (key,),
            ).fetchone()
            return self._task_summary_outbox_row(row)

        return self._run_write(operation)

    def get_task_summary_outbox(self, task_id: str) -> dict[str, object] | None:
        row = self._fetchone(
            'SELECT task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, version, payload_json '
            'FROM task_summary_outbox WHERE task_id = ?',
            (str(task_id or '').strip(),),
        )
        return self._task_summary_outbox_row(row) if row else None

    def list_pending_task_summary_outbox(self, *, limit: int = 200) -> list[dict[str, object]]:
        rows = self._fetchall(
            'SELECT task_id, session_id, delivery_state, created_at, updated_at, delivered_at, attempts, last_attempt_at, last_error, version, payload_json '
            'FROM task_summary_outbox WHERE delivery_state != ? ORDER BY updated_at ASC LIMIT ?',
            ('delivered', max(1, int(limit or 200))),
        )
        return [self._task_summary_outbox_row(row) for row in rows]

    def mark_task_summary_outbox_attempt(
        self,
        task_id: str,
        *,
        attempted_at: str,
        error_text: str,
        expected_version: int | None = None,
    ) -> bool:
        key = str(task_id or '').strip()
        if not key:
            return False

        def operation(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                'SELECT attempts, delivery_state, version FROM task_summary_outbox WHERE task_id = ?',
                (key,),
            ).fetchone()
            if row is None:
                return False
            delivery_state = str(row['delivery_state'] or '').strip() or 'pending'
            if delivery_state == 'delivered':
                return False
            current_version = max(1, int(row['version'] or 0))
            if expected_version is not None and current_version != int(expected_version):
                return False
            attempts = int(row['attempts'] or 0) + 1
            conn.execute(
                'UPDATE task_summary_outbox SET delivery_state = ?, updated_at = ?, attempts = ?, last_attempt_at = ?, last_error = ? WHERE task_id = ? AND version = ?',
                ('pending', attempted_at, attempts, attempted_at, str(error_text or ''), key, current_version),
            )
            return True

        return bool(self._run_write(operation))

    def mark_task_summary_outbox_delivered(
        self,
        task_id: str,
        *,
        delivered_at: str,
        expected_version: int | None = None,
    ) -> bool:
        key = str(task_id or '').strip()
        if not key:
            return False

        def operation(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                'SELECT delivery_state, version FROM task_summary_outbox WHERE task_id = ?',
                (key,),
            ).fetchone()
            if row is None:
                return False
            current_version = max(1, int(row['version'] or 0))
            if expected_version is not None and current_version != int(expected_version):
                return False
            conn.execute(
                'UPDATE task_summary_outbox SET delivery_state = ?, updated_at = ?, delivered_at = ?, last_error = ? WHERE task_id = ? AND version = ?',
                ('delivered', delivered_at, delivered_at, '', key, current_version),
            )
            return True

        return bool(self._run_write(operation))

    def upsert_worker_status(
        self,
        *,
        worker_id: str,
        role: str,
        status: str,
        updated_at: str,
        payload: dict[str, object],
    ) -> None:
        def _write(conn: sqlite3.Connection) -> None:
            self._upsert_conn(
                conn,
                'worker_status',
                ['worker_id', 'role', 'status', 'updated_at', 'payload_json'],
                [worker_id, role, status, updated_at, json.dumps(payload)],
                'worker_id',
            )
            # 心跳每拍写一行，死掉的 worker 永远不会再被覆盖：表里会一直留着几个月前
            # 的 status=running 行（实盘 596/606 行超过 1 小时，最老 08-15）。按角色
            # 只保留最近 N 台，排序以 updated_at 为准；同一台 worker 的旧行本来就被
            # 主键覆盖，不占额外名额。保留窗口取 50 是给"最近换过多台"的排查留余量。
            conn.execute(
                'DELETE FROM worker_status WHERE role = ? AND worker_id NOT IN ('
                'SELECT worker_id FROM worker_status WHERE role = ? ORDER BY updated_at DESC LIMIT ?'
                ')',
                (str(role or ''), str(role or ''), WORKER_STATUS_KEEP_PER_ROLE),
            )

        self._run_write(_write)

    def list_worker_status(self, *, role: str | None = None) -> list[dict[str, object]]:
        if role:
            rows = self._fetchall_light(
                'SELECT worker_id, role, status, updated_at, payload_json FROM worker_status WHERE role = ? ORDER BY updated_at DESC',
                (str(role or ''),),
            )
        else:
            rows = self._fetchall_light(
                'SELECT worker_id, role, status, updated_at, payload_json FROM worker_status ORDER BY updated_at DESC'
            )
        items: list[dict[str, object]] = []
        for row in rows:
            payload = json.loads(row['payload_json'])
            items.append(
                {
                    'worker_id': row['worker_id'],
                    'role': row['role'],
                    'status': row['status'],
                    'updated_at': row['updated_at'],
                    'payload': payload if isinstance(payload, dict) else {},
                }
            )
        return items

    def record_perf_sample(self, *, sampled_at: str, worker_id: str, payload: dict[str, object]) -> None:
        self._execute_write(
            'INSERT OR REPLACE INTO perf_samples(sampled_at, worker_id, payload_json) VALUES (?, ?, ?)',
            (str(sampled_at or ''), str(worker_id or ''), json.dumps(payload)),
        )

    def list_perf_samples(self, *, since_iso: str, until_iso: str = '', limit: int = 2000) -> list[dict[str, object]]:
        sql = 'SELECT sampled_at, worker_id, payload_json FROM perf_samples WHERE sampled_at >= ?'
        params: list[object] = [str(since_iso or '')]
        normalized_until = str(until_iso or '').strip()
        if normalized_until:
            sql += ' AND sampled_at <= ?'
            params.append(normalized_until)
        sql += ' ORDER BY sampled_at ASC LIMIT ?'
        params.append(max(1, int(limit or 1)))
        rows = self._fetchall_light(sql, tuple(params))
        items: list[dict[str, object]] = []
        for row in rows:
            payload = json.loads(row['payload_json'])
            items.append(
                {
                    'sampled_at': row['sampled_at'],
                    'worker_id': row['worker_id'],
                    'payload': payload if isinstance(payload, dict) else {},
                }
            )
        return items

    def count_perf_samples(self) -> int:
        row = self._fetchone_light('SELECT COUNT(*) AS total FROM perf_samples')
        return int(row['total'] if row is not None else 0)

    def newest_perf_sample(self) -> dict[str, object] | None:
        row = self._fetchone_light('SELECT sampled_at, worker_id, payload_json FROM perf_samples ORDER BY sampled_at DESC LIMIT 1')
        if row is None:
            return None
        payload = json.loads(row['payload_json'])
        return {
            'sampled_at': row['sampled_at'],
            'worker_id': row['worker_id'],
            'payload': payload if isinstance(payload, dict) else {},
        }

    def prune_perf_samples(self, *, before_iso: str) -> int:
        def operation(conn: sqlite3.Connection) -> int:
            cursor = conn.execute('DELETE FROM perf_samples WHERE sampled_at < ?', (str(before_iso or ''),))
            return int(cursor.rowcount or 0)

        return int(self._run_write(operation) or 0)

    def upsert_task_projection_meta(self, record: TaskProjectionMetaRecord) -> TaskProjectionMetaRecord:
        self._upsert(
            'task_projection_meta',
            ['task_id', 'version', 'updated_at', 'payload_json'],
            [record.task_id, int(record.version or 1), record.updated_at, record.model_dump_json()],
            'task_id',
        )
        return record

    def get_task_projection_meta(self, task_id: str) -> TaskProjectionMetaRecord | None:
        row = self._fetchone('SELECT payload_json FROM task_projection_meta WHERE task_id = ?', (task_id,))
        return self._parse(row['payload_json'], TaskProjectionMetaRecord) if row else None

    def replace_task_nodes(self, task_id: str, records: list[TaskProjectionNodeRecord]) -> None:
        def operation(conn: sqlite3.Connection) -> None:
            conn.execute('DELETE FROM task_nodes WHERE task_id = ?', (task_id,))
            for record in records:
                conn.execute(
                    'INSERT INTO task_nodes (node_id, task_id, parent_node_id, root_node_id, depth, node_kind, status, title, updated_at, default_round_id, selected_round_id, round_options_count, sort_key, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        record.node_id,
                        record.task_id,
                        record.parent_node_id,
                        record.root_node_id,
                        int(record.depth or 0),
                        record.node_kind,
                        record.status,
                        record.title,
                        record.updated_at,
                        record.default_round_id,
                        record.selected_round_id,
                        int(record.round_options_count or 0),
                        record.sort_key,
                        record.model_dump_json(),
                    ),
                )
        self._run_write(operation)

    def upsert_task_node(self, record: TaskProjectionNodeRecord) -> TaskProjectionNodeRecord:
        self._upsert(
            'task_nodes',
            [
                'node_id',
                'task_id',
                'parent_node_id',
                'root_node_id',
                'depth',
                'node_kind',
                'status',
                'title',
                'updated_at',
                'default_round_id',
                'selected_round_id',
                'round_options_count',
                'sort_key',
                'payload_json',
            ],
            [
                record.node_id,
                record.task_id,
                record.parent_node_id,
                record.root_node_id,
                int(record.depth or 0),
                record.node_kind,
                record.status,
                record.title,
                record.updated_at,
                record.default_round_id,
                record.selected_round_id,
                int(record.round_options_count or 0),
                record.sort_key,
                record.model_dump_json(),
            ],
            'node_id',
        )
        return record

    def list_task_nodes(self, task_id: str) -> list[TaskProjectionNodeRecord]:
        rows = self._fetchall('SELECT payload_json FROM task_nodes WHERE task_id = ? ORDER BY sort_key ASC, node_id ASC', (task_id,))
        return [self._parse(row['payload_json'], TaskProjectionNodeRecord) for row in rows]

    def list_messageable_node_ids(self, task_id: str, *, limit: int = 50) -> list[str]:
        """Non-acceptance node ids in tree order, for a bounded address book."""
        rows = self._fetchall(
            "SELECT node_id FROM nodes WHERE task_id = ? "
            "AND lower(trim(coalesce(json_extract(payload_json, '$.node_kind'), ''))) <> 'acceptance' "
            'ORDER BY depth ASC, created_at ASC, node_id ASC LIMIT ?',
            (str(task_id or '').strip(), max(1, int(limit))),
        )
        return [
            str(row['node_id'] or '').strip()
            for row in rows
            if str(row['node_id'] or '').strip()
        ]

    def list_task_node_activity(self, task_id: str, *, limit: int = 6) -> list[dict[str, Any]]:
        """节点活性摘要：平铺列、`updated_at` 倒序、只取前 limit 行。

        状态读数要的是"卡在哪一格"，不是整棵树的模型。`list_task_nodes` 会把每行
        `payload_json` 建成 `TaskProjectionNodeRecord`（实盘单任务最多 1227 个节点，
        p90 才 3 个），拿它当轮询读口就是 `count_task_nodes` 注释里那条纪律要防的事。
        """
        rows = self._fetchall(
            'SELECT node_id, node_kind, status, depth, updated_at FROM task_nodes '
            'WHERE task_id = ? ORDER BY updated_at DESC, node_id ASC LIMIT ?',
            (str(task_id or '').strip(), max(1, int(limit))),
        )
        return [dict(row) for row in rows]

    def read_task_node_write_fingerprint(self, task_id: str) -> tuple[str, int]:
        """节点行的写戳指纹：`(最新 updated_at, 行数)`，只读两个平铺列。

        给"按节点派生、但要反复读"的聚合当失效键——任何一次 `update_node` 都会推进
        `updated_at`（三处 token 合并各自都带 `'updated_at': now_iso()`），所以它变了
        就是派生输入变了。走主读连接：这是展示读数的键，不许用轻读连接（任务 #24）。
        """
        row = self._fetchone(
            'SELECT MAX(updated_at) AS last_updated, COUNT(*) AS total FROM nodes WHERE task_id = ?',
            (str(task_id or '').strip(),),
        )
        if row is None:
            return '', 0
        return str(row['last_updated'] or ''), int(row['total'] or 0)

    def count_task_nodes(self, task_id: str) -> int:
        """只问"这个任务有多少节点"时用这个，别用 `list_task_nodes` 再 `len()`。

        后者要把每行的 `payload_json` 建成 `TaskProjectionNodeRecord`（实盘一个任务 195 个
        节点），而计数只要一个整数。走主读连接：读模型条数会被控制流与展示读数共用，
        轻读连接的快照差异见 `memory`/任务 #24，不许用在那类判定上。
        """
        row = self._fetchone(
            'SELECT COUNT(*) AS total FROM task_nodes WHERE task_id = ?',
            (str(task_id or '').strip(),),
        )
        return int(row['total']) if row is not None else 0

    def count_task_nodes_by_task(self, task_ids: list[str] | None = None) -> dict[str, int]:
        """任务大厅卡片上的「节点数」：一次分组计数，不逐任务回表。"""
        wanted = [str(item or '').strip() for item in list(task_ids or []) if str(item or '').strip()]
        if not wanted:
            return {}
        counts: dict[str, int] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            placeholders = ','.join('?' for _ in chunk)
            rows = self._fetchall_light(
                f'SELECT task_id, COUNT(*) AS total FROM task_nodes WHERE task_id IN ({placeholders}) GROUP BY task_id',
                tuple(chunk),
            )
            for row in rows:
                counts[str(row['task_id'])] = int(row['total'] or 0)
        return counts

    def map_task_root_continuous(self, task_ids: list[str] | None = None) -> dict[str, bool]:
        """任务 → 根节点 continuous 位的批量读（任务列表「长期」过滤与标记用）。

        单一真值仍是根节点 metadata 的 continuous 位（main/runtime/continuous_node.py），
        这里只读不写；根节点按 `node_id = root_node_id` 识别，不依赖 depth 语义。
        """
        wanted = [str(item or '').strip() for item in list(task_ids or []) if str(item or '').strip()]
        if not wanted:
            return {}
        flags: dict[str, bool] = {}
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            placeholders = ','.join('?' for _ in chunk)
            rows = self._fetchall_light(
                f"SELECT task_id, json_extract(payload_json, '$.metadata.continuous') AS flag "
                f'FROM nodes WHERE task_id IN ({placeholders}) AND node_id = root_node_id',
                tuple(chunk),
            )
            for row in rows:
                flags[str(row['task_id'])] = bool(row['flag'])
        return flags

    def count_task_node_rounds(self, task_id: str) -> int:
        """同上：轮次条数不靠整表建模。"""
        row = self._fetchone(
            'SELECT COUNT(*) AS total FROM task_node_rounds WHERE task_id = ?',
            (str(task_id or '').strip(),),
        )
        return int(row['total']) if row is not None else 0

    def list_task_model_call_usage(self, *, after_seq: int = 0, limit: int = 5000) -> list[dict[str, Any]]:
        """按 seq 游标取模型调用用量行（跨任务增量聚合用）。

        概览的"任务消耗"按日分桶只能靠 `task_model_calls.created_at`——任务行上的
        `token_usage` 汇总没有消耗时间。整表扫 payload 实测 15 万行 1.5 s 起，所以给
        游标：调用方记下已吃到的 seq，之后只读新增行。
        """
        rows = self._fetchall_light(
            'SELECT seq, created_at, payload_json FROM task_model_calls WHERE seq > ? ORDER BY seq ASC LIMIT ?',
            (max(0, int(after_seq or 0)), max(1, int(limit or 1))),
        )
        return [
            {'seq': int(row['seq'] or 0), 'created_at': str(row['created_at'] or ''), 'payload': row['payload_json']}
            for row in rows
        ]

    def count_task_model_calls(self, task_id: str, *, max_seq: int | None = None) -> int:
        """逐次调用条数走计数口。

        `list_task_model_calls(limit=None)` 会把整任务账本读回（实盘单任务 31686 行 /
        75 MB，冷页一次 18.4 s），而界面只需要"任务开始以来共 N 次调用"这一个数。
        COUNT 走覆盖索引 `idx_task_model_calls_task_id_seq`，实测热 1.4–4 ms。

        `max_seq` 给翻页态用：按锚点封顶计数，页数才不会随新到达的调用往后漂。
        """
        normalized = str(task_id or '').strip()
        if max_seq is None:
            row = self._fetchone(
                'SELECT COUNT(*) AS total FROM task_model_calls WHERE task_id = ?',
                (normalized,),
            )
        else:
            row = self._fetchone(
                'SELECT COUNT(*) AS total FROM task_model_calls WHERE task_id = ? AND seq <= ?',
                (normalized, int(max_seq)),
            )
        return int(row['total']) if row is not None else 0

    def latest_model_call_timing(self, task_id: str, node_id: str) -> dict[str, object] | None:
        """某节点最后一跳的请求起点读数（seq / created_at / duration_ms）。

        验收 pass 落账要判断"这条通知是不是在裁决那一跳开始之后才到的"。
        `list_task_model_calls` 会把整任务 payload 读回并建模（实盘单任务可到数万
        行），这里只取三格；走 `idx_task_model_calls_task_id_seq` 的 task 前缀。
        """
        row = self._fetchone(
            "SELECT seq, created_at, "
            "COALESCE(json_extract(payload_json, '$.duration_ms'), 0) AS duration_ms "
            "FROM task_model_calls WHERE task_id = ? AND node_id = ? "
            "ORDER BY seq DESC LIMIT 1",
            (str(task_id or '').strip(), str(node_id or '').strip()),
        )
        if row is None:
            return None
        return {
            'seq': int(row['seq'] or 0),
            'created_at': str(row['created_at'] or ''),
            'duration_ms': int(row['duration_ms'] or 0),
        }

    def get_task_model_call_max_seq(self, task_id: str) -> int:
        row = self._fetchone(
            'SELECT MAX(seq) AS max_seq FROM task_model_calls WHERE task_id = ?',
            (str(task_id or '').strip(),),
        )
        if row is None or row['max_seq'] is None:
            return 0
        return int(row['max_seq'])

    def max_observed_request_span_tokens(self, task_id: str, node_id: str) -> int:
        """本节点台账里"有效输入 + 输出"的最大实测和，当作窗口口径的观测下界。

        provider 超窗不报错、只把输出静默裁小（实盘 245792 输入时只给 16352），所以
        真值取不到，能给的只有"这一跳曾经装下过多少"。走 `idx_task_model_calls_task_id_seq`
        的 task_id 前缀，避免在那张 GB 级表上全扫。
        """
        row = self._fetchone(
            "SELECT MAX("
            "json_extract(payload_json, '$.observed_input_truth.effective_input_tokens')"
            " + json_extract(payload_json, '$.delta_usage.output_tokens')"
            ") AS span FROM task_model_calls WHERE task_id = ? AND node_id = ?",
            (str(task_id or '').strip(), str(node_id or '').strip()),
        )
        if row is None or row['span'] is None:
            return 0
        return int(row['span'])

    def get_task_node(self, node_id: str) -> TaskProjectionNodeRecord | None:
        row = self._fetchone('SELECT payload_json FROM task_nodes WHERE node_id = ?', (node_id,))
        return self._parse(row['payload_json'], TaskProjectionNodeRecord) if row else None

    def _task_node_detail_fields(self, record: TaskProjectionNodeDetailRecord) -> dict[str, object]:
        return {
            'node_id': record.node_id,
            'task_id': record.task_id,
            'updated_at': record.updated_at,
            'input_text': record.input_text,
            'input_ref': record.input_ref,
            'output_text': record.output_text,
            'output_ref': record.output_ref,
            'check_result': record.check_result,
            'check_result_ref': record.check_result_ref,
            'final_output': record.final_output,
            'final_output_ref': record.final_output_ref,
            'failure_reason': record.failure_reason,
            'prompt_summary': record.prompt_summary,
            'execution_trace_ref': record.execution_trace_ref,
            'payload_json': record.model_dump_json(),
        }

    def _task_node_detail_row(self, record: TaskProjectionNodeDetailRecord) -> tuple[list[str], list[object]]:
        """按建表后的实际列集取值：平铺正文列已删，未删成功时旧形状照写。"""
        fields = self._task_node_detail_fields(record)
        columns = [column for column in self._node_detail_columns if column in fields]
        return columns, [fields[column] for column in columns]

    def replace_task_node_details(self, task_id: str, records: list[TaskProjectionNodeDetailRecord]) -> None:
        def operation(conn: sqlite3.Connection) -> None:
            conn.execute('DELETE FROM task_node_details WHERE task_id = ?', (task_id,))
            for record in records:
                columns, values = self._task_node_detail_row(record)
                placeholders = ', '.join('?' for _ in columns)
                conn.execute(
                    f'INSERT INTO task_node_details ({", ".join(columns)}) VALUES ({placeholders})',
                    values,
                )
        self._run_write(operation)

    def upsert_task_node_detail(self, record: TaskProjectionNodeDetailRecord) -> TaskProjectionNodeDetailRecord:
        columns, values = self._task_node_detail_row(record)
        self._upsert('task_node_details', columns, values, 'node_id')
        return record

    def get_task_node_detail(self, node_id: str) -> TaskProjectionNodeDetailRecord | None:
        row = self._fetchone('SELECT payload_json FROM task_node_details WHERE node_id = ?', (node_id,))
        return self._parse(row['payload_json'], TaskProjectionNodeDetailRecord) if row else None

    def set_task_node_detail_execution_trace_ref(self, node_id: str, ref: str) -> bool:
        """只换明细行的 `execution_trace_ref`（后台轨迹落盘完成后的回写口）。

        明细行的正文只在 payload_json 里，整行读回再 upsert 等于把那一行再写一遍；
        这里用 json_set 原地换那一个键，json1 不可用时才退回读改写。返回是否命中了行。
        """
        normalized_node_id = str(node_id or '').strip()
        if not normalized_node_id:
            return False
        normalized_ref = str(ref or '').strip()
        assignments = ["payload_json = json_set(payload_json, '$.execution_trace_ref', ?)"]
        params: list[object] = [normalized_ref]
        if 'execution_trace_ref' in tuple(getattr(self, '_node_detail_columns', ()) or ()):
            assignments.append('execution_trace_ref = ?')
            params.append(normalized_ref)
        params.append(normalized_node_id)
        sql = f'UPDATE task_node_details SET {", ".join(assignments)} WHERE node_id = ?'
        try:
            return int(self._run_write(lambda conn: conn.execute(sql, tuple(params)).rowcount) or 0) > 0
        except sqlite3.OperationalError:
            record = self.get_task_node_detail(normalized_node_id)
            if record is None:
                return False
            self.upsert_task_node_detail(record.model_copy(update={'execution_trace_ref': normalized_ref}))
            return True

    def list_task_node_details(self, task_id: str) -> list[TaskProjectionNodeDetailRecord]:
        rows = self._fetchall('SELECT payload_json FROM task_node_details WHERE task_id = ? ORDER BY node_id ASC', (task_id,))
        return [self._parse(row['payload_json'], TaskProjectionNodeDetailRecord) for row in rows]

    def list_task_node_token_usage_payloads(self, task_id: str) -> list[list[dict[str, Any]]]:
        """按节点取 token_usage_by_model 列表（token 聚合专用窄读路径）。

        task_node_details 单行可达数 MB（节点正文只在 payload_json 里存一份），
        整行读是大任务 getTask 冷缓存变慢的根因之一；json_extract 只读目标数组。
        json1 不可用时回退到只读 payload_json 列。

        token 明细嵌在详情记录自身的 payload 字段内（TaskProjectionNodeDetailRecord.payload），
        即磁盘路径为 payload_json.payload.token_usage_by_model，不要直接取顶层同名字段。
        """
        normalized_task_id = str(task_id or '').strip()
        usage_lists: list[list[dict[str, Any]]] = []

        def _append(raw: Any) -> None:
            parsed = raw
            if isinstance(raw, str):
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    return
            if isinstance(parsed, list):
                usage_lists.append([item for item in parsed if isinstance(item, dict)])

        try:
            rows = self._fetchall(
                "SELECT json_extract(payload_json, '$.payload.token_usage_by_model') AS token_usage_by_model "
                'FROM task_node_details WHERE task_id = ?',
                (normalized_task_id,),
            )
            for row in rows:
                _append(row['token_usage_by_model'])
        except sqlite3.OperationalError:
            rows = self._fetchall(
                'SELECT payload_json FROM task_node_details WHERE task_id = ?',
                (normalized_task_id,),
            )
            for row in rows:
                try:
                    payload = json.loads(str(row['payload_json'] or '{}'))
                except json.JSONDecodeError:
                    continue
                _append((payload.get('payload') or {}).get('token_usage_by_model'))
        return usage_lists

    @staticmethod
    def _frame_payload_digest(payload_json: str) -> str:
        """帧正文的短摘要，给摘要组装的复用缓存当变更判据。

        不能用 `updated_at` 顶替：它是秒级粒度，同一秒内的两次写入读回同一个值。
        """
        return hashlib.blake2b(str(payload_json or '').encode('utf-8'), digest_size=8).hexdigest()

    def replace_task_runtime_frames(self, task_id: str, records: list[TaskProjectionRuntimeFrameRecord]) -> None:
        def operation(conn: sqlite3.Connection) -> None:
            conn.execute('DELETE FROM task_runtime_frames WHERE task_id = ?', (task_id,))
            for record in records:
                payload_json = record.model_dump_json()
                conn.execute(
                    'INSERT INTO task_runtime_frames (task_id, node_id, depth, node_kind, phase, active, runnable, waiting, updated_at, payload_json, payload_digest) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        record.task_id,
                        record.node_id,
                        int(record.depth or 0),
                        record.node_kind,
                        record.phase,
                        1 if record.active else 0,
                        1 if record.runnable else 0,
                        1 if record.waiting else 0,
                        record.updated_at,
                        payload_json,
                        self._frame_payload_digest(payload_json),
                    ),
                )
        self._run_write(operation)

    def upsert_task_runtime_frame(self, record: TaskProjectionRuntimeFrameRecord) -> TaskProjectionRuntimeFrameRecord:
        def operation(conn: sqlite3.Connection) -> None:
            payload_json = record.model_dump_json()
            conn.execute(
                'INSERT INTO task_runtime_frames (task_id, node_id, depth, node_kind, phase, active, runnable, waiting, updated_at, payload_json, payload_digest) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(task_id, node_id) DO UPDATE SET '
                'depth=excluded.depth, '
                'node_kind=excluded.node_kind, '
                'phase=excluded.phase, '
                'active=excluded.active, '
                'runnable=excluded.runnable, '
                'waiting=excluded.waiting, '
                'updated_at=excluded.updated_at, '
                'payload_json=excluded.payload_json, '
                'payload_digest=excluded.payload_digest',
                (
                    record.task_id,
                    record.node_id,
                    int(record.depth or 0),
                    record.node_kind,
                    record.phase,
                    1 if record.active else 0,
                    1 if record.runnable else 0,
                    1 if record.waiting else 0,
                    record.updated_at,
                    payload_json,
                    self._frame_payload_digest(payload_json),
                ),
            )
        self._run_write(operation)
        return record

    def list_task_runtime_frame_heads(self, task_id: str) -> list[sqlite3.Row]:
        """帧台账的「抬头」：只取列与正文摘要，不取 payload_json 本体。

        单帧正文实测几十 KB（实盘一个任务 180 帧合计 7.45 MB），把正文搬回 Python 一次
        71 ms，而只读抬头是 0.42 ms。正文换没换由 payload_digest 判，命中才回表单帧。
        """
        return list(
            self._fetchall_light(
                'SELECT node_id, depth, node_kind, phase, active, runnable, waiting, updated_at, payload_digest '
                'FROM task_runtime_frames WHERE task_id = ? ORDER BY depth ASC, node_id ASC',
                (str(task_id or '').strip(),),
            )
        )

    def list_task_runtime_frame_columns(self, task_id: str) -> list[sqlite3.Row]:
        """帧台账的列，一帧正文都不搬。

        和 `list_task_runtime_frame_heads` 的区别是连接：这三列决定要不要给用户发失速
        通知，所以走主读连接，不拿轻读连接可能落后的快照去做判定。
        """
        return list(
            self._fetchall(
                'SELECT node_id, phase, active, runnable, waiting, updated_at '
                'FROM task_runtime_frames WHERE task_id = ? ORDER BY depth ASC, node_id ASC',
                (str(task_id or '').strip(),),
            )
        )

    def list_running_tool_frame_calls(self, task_id: str) -> list[sqlite3.Row]:
        """只回「带截止时间的 running 工具调用」那几帧，并且只回 `tool_calls` 那一段。

        失速判定读的帧内字段就只有这一个，而整帧正文里 99% 是候选/可见性诊断那类数组：
        实盘 161 帧 / 6.39 MB 的台账里 `tool_calls` 合计 52 KB。在 SQLite 侧按
        `$.payload.tool_calls` 取，实测 23 ms 对 Python 全量解析 121 ms，且这 23 ms 花在
        sqlite 步骤里（放掉 GIL）。
        """
        return list(
            self._fetchall(
                "SELECT node_id, json_extract(payload_json, '$.payload.tool_calls') AS tool_calls "
                'FROM task_runtime_frames AS t '
                'WHERE t.task_id = ? '
                "AND EXISTS (SELECT 1 FROM json_each(json_extract(t.payload_json, '$.payload.tool_calls')) AS j "
                "WHERE lower(trim(json_extract(j.value, '$.status'))) = 'running' "
                "AND CAST(json_extract(j.value, '$.timeout_seconds') AS REAL) > 0)",
                (str(task_id or '').strip(),),
            )
        )

    def _task_node_tool_result_fields(self, record: TaskProjectionToolResultRecord) -> dict[str, object]:
        return {
            'task_id': record.task_id,
            'node_id': record.node_id,
            'tool_call_id': record.tool_call_id,
            'order_index': int(record.order_index or 0),
            'tool_name': record.tool_name,
            'arguments_text': record.arguments_text,
            'status': record.status,
            'started_at': record.started_at,
            'finished_at': record.finished_at,
            'elapsed_seconds': record.elapsed_seconds,
            'output_preview_text': record.output_preview_text,
            'output_ref': record.output_ref,
            'ephemeral': 1 if record.ephemeral else 0,
            'payload_json': record.model_dump_json(),
        }

    def upsert_task_node_tool_result(self, record: TaskProjectionToolResultRecord) -> TaskProjectionToolResultRecord:
        fields = self._task_node_tool_result_fields(record)
        columns = [column for column in self._tool_result_columns if column in fields]
        self._upsert(
            'task_node_tool_results',
            columns,
            [fields[column] for column in columns],
            ('task_id', 'node_id', 'tool_call_id'),
        )
        return record

    def list_task_node_tool_results(self, task_id: str, node_id: str) -> list[TaskProjectionToolResultRecord]:
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_tool_results WHERE task_id = ? AND node_id = ? ORDER BY order_index ASC, tool_call_id ASC',
            (task_id, node_id),
        )
        return [self._parse(row['payload_json'], TaskProjectionToolResultRecord) for row in rows]

    def count_task_node_tool_results(self, task_id: str, node_id: str) -> int:
        """节点工具结果行数——只走 `idx_task_node_tool_results_task_node_order`，不碰正文。"""
        row = self._fetchone(
            'SELECT COUNT(*) AS n FROM task_node_tool_results WHERE task_id = ? AND node_id = ?',
            (task_id, node_id),
        )
        return int(row['n'] or 0) if row else 0

    def get_task_node_tool_result(
        self,
        task_id: str,
        node_id: str,
        tool_call_id: str,
    ) -> TaskProjectionToolResultRecord | None:
        """一次工具调用的结果行——表主键就是这三列，查一次就是一次主键查找。

        窄口「按 tool_call_id 回取完整入参」用它：在飞调用还没落账时查不到行，
        由调用方回落节点 output 里的模型调用行。
        """
        normalized_call_id = str(tool_call_id or '').strip()
        if not normalized_call_id:
            return None
        row = self._fetchone(
            'SELECT payload_json FROM task_node_tool_results WHERE task_id = ? AND node_id = ? AND tool_call_id = ?',
            (str(task_id or '').strip(), str(node_id or '').strip(), normalized_call_id),
        )
        return self._parse(row['payload_json'], TaskProjectionToolResultRecord) if row else None

    def get_task_node_tool_result_order_index(self, task_id: str, node_id: str, tool_call_id: str) -> int | None:
        """某次调用在整表里的行位置——尾部直取车道的锚点。

        尾部直取过去按「窗口之前那些 output 条目的工具调用数」估偏移，而 output 历史有缺口
        （折叠丢段、压缩裁剪）的节点上，条目数与行数不再对齐，估算会落在离真实位置上万行的
        地方。表主键就是 `(task_id, node_id, tool_call_id)`，查一次就是一次主键查找。
        """
        normalized_call_id = str(tool_call_id or '').strip()
        if not normalized_call_id:
            return None
        row = self._fetchone(
            'SELECT order_index FROM task_node_tool_results WHERE task_id = ? AND node_id = ? AND tool_call_id = ?',
            (str(task_id or '').strip(), str(node_id or '').strip(), normalized_call_id),
        )
        if row is None or row['order_index'] is None:
            return None
        return int(row['order_index'])

    def count_task_node_tool_results_before(self, task_id: str, node_id: str, order_index: int) -> int:
        """`order_index` 之前的行数——把锚点行位置换算成整表读的行偏移。

        只走 `idx_task_node_tool_results_task_node_order`，不碰正文；`order_index` 连续时它就是
        `order_index - 1`，有缺行时也仍然精确。
        """
        row = self._fetchone(
            'SELECT COUNT(*) AS n FROM task_node_tool_results WHERE task_id = ? AND node_id = ? AND order_index < ?',
            (str(task_id or '').strip(), str(node_id or '').strip(), int(order_index)),
        )
        return int(row['n'] or 0) if row else 0

    def list_task_node_tool_results_range(
        self,
        task_id: str,
        node_id: str,
        *,
        offset: int,
        limit: int,
    ) -> list[TaskProjectionToolResultRecord]:
        """整表读的一段：`ORDER BY order_index` 上的 `LIMIT ? OFFSET ?`。

        尾部直取车道用：多轮节点整表读是 0.19–0.74 s（实盘 7,233 行 / 25 MB），而
        `idx_task_node_tool_results_task_node_order` 让 OFFSET 跳过的那一段只走索引、
        不碰 `payload_json`，取尾 300 行实测 4–6 ms。行序与 `list_task_node_tool_results`
        逐字相同，调用方按 call id 校验覆盖，不全就自行加余量重取或回落整表读。
        """
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_tool_results WHERE task_id = ? AND node_id = ? '
            'ORDER BY order_index ASC, tool_call_id ASC LIMIT ? OFFSET ?',
            (task_id, node_id, max(0, int(limit)), max(0, int(offset))),
        )
        return [self._parse(row['payload_json'], TaskProjectionToolResultRecord) for row in rows]

    def list_task_node_tool_results_tail(
        self,
        task_id: str,
        node_id: str,
        *,
        limit: int,
    ) -> list[TaskProjectionToolResultRecord]:
        """整表读的最后 `limit` 行，行序与 `list_task_node_tool_results` 逐字相同。

        只看尾部几条终态调用的判停车道用：`ORDER BY order_index DESC LIMIT ?` 走
        `idx_task_node_tool_results_task_node_order`，实盘 15,629 行 / 57.6 MB 的节点
        整表读 839 ms，取尾 200 行 10 ms。尾部不够用时由调用方加余量重取。
        """
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_tool_results WHERE task_id = ? AND node_id = ? '
            'ORDER BY order_index DESC, tool_call_id DESC LIMIT ?',
            (task_id, node_id, max(0, int(limit))),
        )
        return [self._parse(row['payload_json'], TaskProjectionToolResultRecord) for row in reversed(rows)]

    def get_task_runtime_frame(self, task_id: str, node_id: str) -> TaskProjectionRuntimeFrameRecord | None:
        row = self._fetchone(
            'SELECT payload_json FROM task_runtime_frames WHERE task_id = ? AND node_id = ?',
            (task_id, node_id),
        )
        return self._parse(row['payload_json'], TaskProjectionRuntimeFrameRecord) if row else None

    def delete_task_runtime_frame(self, task_id: str, node_id: str) -> None:
        self._execute_write(
            'DELETE FROM task_runtime_frames WHERE task_id = ? AND node_id = ?',
            (str(task_id or '').strip(), str(node_id or '').strip()),
        )

    def list_task_runtime_frames(self, task_id: str) -> list[TaskProjectionRuntimeFrameRecord]:
        rows = self._fetchall('SELECT payload_json FROM task_runtime_frames WHERE task_id = ? ORDER BY depth ASC, node_id ASC', (task_id,))
        return [self._parse(row['payload_json'], TaskProjectionRuntimeFrameRecord) for row in rows]

    def has_task_runtime_frame(self, task_id: str, node_id: str) -> bool:
        """这个节点有没有运行时帧——**判定类读取，走主读连接**。

        省的部分是 `SELECT 1`（帧 payload 平均几十 KB，实盘一任务 180 行合计 7.8 MB，
        不取正文就够了），不是换连接：它的唯一调用方 `node_runner._select_bound_spawn_child`
        拿这个布尔给候选打分，决定一次派生结果绑到哪个子节点——light 连接的快照滞后
        会把结果绑错节点，那是控制流不是显示（同 `get_node_pause_flags` 的口径）。
        """
        row = self._fetchone(
            'SELECT 1 FROM task_runtime_frames WHERE task_id = ? AND node_id = ?',
            (str(task_id or '').strip(), str(node_id or '').strip()),
        )
        return row is not None

    def replace_task_node_rounds(self, task_id: str, records: list[TaskProjectionRoundRecord]) -> None:
        def operation(conn: sqlite3.Connection) -> None:
            conn.execute('DELETE FROM task_node_rounds WHERE task_id = ?', (task_id,))
            for record in records:
                conn.execute(
                    'INSERT INTO task_node_rounds (task_id, parent_node_id, round_id, round_index, label, is_latest, created_at, source, total_children, completed_children, running_children, failed_children, child_node_ids_json, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        record.task_id,
                        record.parent_node_id,
                        record.round_id,
                        int(record.round_index or 0),
                        record.label,
                        1 if record.is_latest else 0,
                        record.created_at,
                        record.source,
                        int(record.total_children or 0),
                        int(record.completed_children or 0),
                        int(record.running_children or 0),
                        int(record.failed_children or 0),
                        json.dumps(list(record.child_node_ids or []), ensure_ascii=False),
                        record.model_dump_json(),
                    ),
                )
        self._run_write(operation)

    def replace_task_node_rounds_for_parent(
        self,
        task_id: str,
        parent_node_id: str,
        records: list[TaskProjectionRoundRecord],
    ) -> None:
        def operation(conn: sqlite3.Connection) -> None:
            conn.execute(
                'DELETE FROM task_node_rounds WHERE task_id = ? AND parent_node_id = ?',
                (task_id, parent_node_id),
            )
            for record in records:
                conn.execute(
                    'INSERT INTO task_node_rounds (task_id, parent_node_id, round_id, round_index, label, is_latest, created_at, source, total_children, completed_children, running_children, failed_children, child_node_ids_json, payload_json) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (
                        record.task_id,
                        record.parent_node_id,
                        record.round_id,
                        int(record.round_index or 0),
                        record.label,
                        1 if record.is_latest else 0,
                        record.created_at,
                        record.source,
                        int(record.total_children or 0),
                        int(record.completed_children or 0),
                        int(record.running_children or 0),
                        int(record.failed_children or 0),
                        json.dumps(list(record.child_node_ids or []), ensure_ascii=False),
                        record.model_dump_json(),
                    ),
                )
        self._run_write(operation)

    def list_task_node_rounds(self, task_id: str) -> list[TaskProjectionRoundRecord]:
        rows = self._fetchall(
            'SELECT payload_json FROM task_node_rounds WHERE task_id = ? ORDER BY parent_node_id ASC, round_index ASC, round_id ASC',
            (task_id,),
        )
        return [self._parse(row['payload_json'], TaskProjectionRoundRecord) for row in rows]

    def append_task_model_call(
        self,
        *,
        task_id: str,
        node_id: str,
        created_at: str,
        payload: dict[str, object],
    ) -> int:
        payload_json = json.dumps(payload)
        def operation(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                'INSERT INTO task_model_calls (task_id, node_id, created_at, payload_json) VALUES (?, ?, ?, ?)',
                (task_id, node_id, created_at, payload_json),
            )
            return int(cursor.lastrowid or 0)
        return self._run_write(operation)

    def list_task_model_calls(
        self,
        task_id: str,
        *,
        limit: int | None = 50,
        offset: int = 0,
        max_seq: int | None = None,
    ) -> list[dict[str, object]]:
        # `max_seq` 把读窗封顶在一个 seq 上（翻页锚点），`offset` 只在该窗内偏移。
        # 深页实测：49,458 偏移取 100 行 3.5 ms（走 idx_task_model_calls_task_id_seq）。
        if limit is None:
            rows = self._fetchall(
                'SELECT seq, task_id, node_id, created_at, payload_json FROM task_model_calls WHERE task_id = ? ORDER BY seq DESC',
                (task_id,),
            )
        elif max_seq is None and int(offset or 0) <= 0:
            rows = self._fetchall(
                'SELECT seq, task_id, node_id, created_at, payload_json FROM task_model_calls WHERE task_id = ? ORDER BY seq DESC LIMIT ?',
                (task_id, max(1, int(limit or 50))),
            )
        else:
            sql = (
                'SELECT seq, task_id, node_id, created_at, payload_json FROM task_model_calls '
                'WHERE task_id = ?'
            )
            params: list[object] = [task_id]
            if max_seq is not None:
                sql += ' AND seq <= ?'
                params.append(int(max_seq))
            sql += ' ORDER BY seq DESC LIMIT ?'
            params.append(max(1, int(limit or 50)))
            if int(offset or 0) > 0:
                sql += ' OFFSET ?'
                params.append(int(offset))
            rows = self._fetchall(sql, tuple(params))
        items: list[dict[str, object]] = []
        for row in rows:
            payload = json.loads(row['payload_json'])
            items.append(
                {
                    'seq': int(row['seq']),
                    'task_id': row['task_id'],
                    'node_id': row['node_id'],
                    'created_at': row['created_at'],
                    'payload': payload if isinstance(payload, dict) else {},
                }
            )
        items.reverse()
        return items

    def _upsert(self, table: str, columns: list[str], values: list[object], primary_key: str | tuple[str, ...]) -> None:
        self._run_write(lambda conn: self._upsert_conn(conn, table, columns, values, primary_key))

    @staticmethod
    def _upsert_conn(
        conn: sqlite3.Connection,
        table: str,
        columns: list[str],
        values: list[object],
        primary_key: str | tuple[str, ...] | list[str],
    ) -> None:
        pk_columns = [primary_key] if isinstance(primary_key, str) else list(primary_key)
        placeholders = ', '.join('?' for _ in columns)
        updates = ', '.join(f"{column}=excluded.{column}" for column in columns if column not in pk_columns)
        conflict_target = ', '.join(pk_columns)
        sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) ON CONFLICT({conflict_target}) DO UPDATE SET {updates}"
        conn.execute(sql, values)

    @staticmethod
    def _query_section(prefix: str, sql: str) -> str:
        """长块榜上的查询名字必须带表名。

        只写 `sqlite.query.fetchall` 时，一块 1,872 ms 的段在榜上是没有主人的——
        实测它占满最近 8 格里 6 格。取第一个 FROM 的表名作标签，认不出就退回原名。
        """
        match = re.search(r'\bfrom\s+([A-Za-z_][A-Za-z0-9_]*)', str(sql or ''), re.IGNORECASE)
        if match is None:
            return prefix
        return f'{prefix}:{match.group(1)}'

    def _fetchone(self, sql: str, params: tuple[object, ...] = ()) -> sqlite3.Row | None:
        row, _elapsed = self._fetch_one_on(
            self._read_conn,
            self._read_lock,
            sql,
            params,
            self._query_section('sqlite.query.fetchone', sql),
            lane='read',
        )
        return row

    def _fetchone_light(self, sql: str, params: tuple[object, ...] = ()) -> sqlite3.Row | None:
        row, _elapsed = self._fetch_one_on(
            self._light_read_conn,
            self._light_read_lock,
            sql,
            params,
            self._query_section('sqlite.query.fetchone.light', sql),
            lane='light',
        )
        return row

    def _fetchall(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        rows, _elapsed = self._fetch_many_on(
            self._read_conn,
            self._read_lock,
            sql,
            params,
            self._query_section('sqlite.query.fetchall', sql),
            lane='read',
        )
        return rows

    def _fetchall_light(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        rows, _elapsed = self._fetch_many_on(
            self._light_read_conn,
            self._light_read_lock,
            sql,
            params,
            self._query_section('sqlite.query.fetchall.light', sql),
            lane='light',
        )
        return rows

    def _fetch_one_on(
        self,
        conn: sqlite3.Connection,
        lock: threading.RLock,
        sql: str,
        params: tuple[object, ...],
        section: str,
        lane: str = '',
    ) -> tuple[sqlite3.Row | None, float]:
        started_mono = time.perf_counter()
        started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        with lock:
            try:
                row = conn.execute(sql, params).fetchone()
            except sqlite3.Error as exc:
                self._log_sqlite_query_error(
                    scope='read',
                    sql=sql,
                    exc=exc,
                    detail=self._read_lane_failure_detail(lane, exc, sql, params),
                )
                raise
        elapsed_ms = max(0.0, (time.perf_counter() - started_mono) * 1000.0)
        self._update_runtime_metrics(sqlite_query_latency_ms=elapsed_ms)
        self._record_query_latency(self._with_reader_lane(section, elapsed_ms), elapsed_ms, started_at)
        return row, elapsed_ms

    def _fetch_many_on(
        self,
        conn: sqlite3.Connection,
        lock: threading.RLock,
        sql: str,
        params: tuple[object, ...],
        section: str,
        lane: str = '',
    ) -> tuple[list[sqlite3.Row], float]:
        started_mono = time.perf_counter()
        started_at = datetime.now().astimezone().isoformat(timespec='seconds')
        with lock:
            try:
                rows = list(conn.execute(sql, params).fetchall())
            except sqlite3.Error as exc:
                self._log_sqlite_query_error(
                    scope='read',
                    sql=sql,
                    exc=exc,
                    detail=self._read_lane_failure_detail(lane, exc, sql, params),
                )
                raise
        elapsed_ms = max(0.0, (time.perf_counter() - started_mono) * 1000.0)
        self._update_runtime_metrics(sqlite_query_latency_ms=elapsed_ms)
        self._record_query_latency(self._with_reader_lane(section, elapsed_ms), elapsed_ms, started_at)
        return rows, elapsed_ms

    def _with_reader_lane(self, section: str, elapsed_ms: float) -> str:
        """慢读分两档：>=200 ms 报一次"这对组合首次慢过"，>=800 ms 每次都报并带上毫秒。

        `fetchone:tasks` 这种单行小查都能花到 4 秒时，"哪张表"已经答不了问题——
        要么是大读在共享 `_read_lock` 上把它排住了，要么是进程在缺页。两者修法不同，
        先要调用方名字。快读不付这个开销。

        新读者车道那行是**去重后的首见记录**，时间戳只代表"这一 (表, 调用方) 第一次
        越过阈值"，不是事件时刻——拿它给一次卡顿归因会读错。要按时刻归因的是
        `_SLOW_READ_EVENT_MS` 那一行：它每次都写，并带查询自身的毫秒数。
        """
        if elapsed_ms < self._SLOW_READ_MS:
            return section
        lane = self._outer_caller()
        key = f'{section}:{lane}'
        if key not in self._slow_read_lanes:
            # 登记与"首见"日志绑在一起：事件档不能绕过它，否则这块账本会漏掉
            # 恰好是最慢的那些组合（不变量测试就是盯这个的）。
            self._slow_read_lanes.add(key)
            logger.info(f'slow read: new reader lane section={section} from={lane}')
        if elapsed_ms >= self._SLOW_READ_EVENT_MS:
            logger.info(f'slow read: {section} took {elapsed_ms:.0f} ms from={lane}')
        return f'{section}[from={lane}]'

    def _record_query_latency(self, section: str, elapsed_ms: float, started_at: str) -> None:
        recorder = self._debug_recorder
        if recorder is not None and hasattr(recorder, 'record'):
            try:
                recorder.record(section=section, elapsed_ms=elapsed_ms, started_at=started_at)
            except Exception:
                pass

    @staticmethod
    def _sqlite_operation_name(sql: str) -> str:
        token = str(sql or '').strip().split(None, 1)
        if not token:
            return 'UNKNOWN'
        return str(token[0] or 'UNKNOWN').upper()

    def _lane_stamp(self, lane: str) -> dict[str, Any]:
        return {
            'lane': lane,
            'created_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'created_mono': time.perf_counter(),
            'created_pid': os.getpid(),
        }

    def _other_read_lane(self, lane: str) -> tuple[str, sqlite3.Connection, threading.RLock]:
        if lane == 'light':
            return 'read', self._read_conn, self._read_lock
        return 'light', self._light_read_conn, self._light_read_lock

    def _read_lane_failure_detail(self, lane: str, exc: BaseException, sql: str, params: tuple[object, ...]) -> str:
        """读车道 CANTOPEN 的现场。只在 CANTOPEN 时构造，别的错误返回空串。

        三个判据按区分力排序，全部只读、锁非阻塞：
        1. `cross_check[另一条读车道]` —— 另一条也坏 ⇒ 不是单条连接被弄坏。
        2. `cross_check[write]` —— 写车道能答 ⇒ 文件在本进程里开着，坏的只是新开的读连接。
        3. `fresh_open` —— 本进程此刻新开连接能读 ⇒ "这个进程打不开这个文件"作废，方向
           改去查那两条已存在的连接；不能 ⇒ 才是进程级的打开问题。
        取锁一律非阻塞：`refresh_read_snapshot` 按 read→light 的顺序拿，写线程持 `self._lock`，
        阻塞拿会把诊断变成一次停顿，反向还可能咬成死锁。
        """
        if not lane:
            return ''
        errorname = str(getattr(exc, 'sqlite_errorname', '') or '')
        if not errorname.startswith('SQLITE_CANTOPEN') and int(getattr(exc, 'sqlite_errorcode', 0) or 0) != 14:
            return ''
        parts: list[str] = [f'lane={lane}', f'pid={os.getpid()}', f'thread={threading.current_thread().name}']
        stamp = dict(self._read_lane_stamps.get(lane) or {})
        created_mono = stamp.get('created_mono')
        if created_mono is not None:
            parts.append(f'conn_age_s={time.perf_counter() - float(created_mono):.1f}')
            parts.append(f'conn_created_pid={stamp.get("created_pid")}')
            same_pid = 'yes' if stamp.get('created_pid') == os.getpid() else 'NO'
            parts.append(f'same_pid_as_now={same_pid}')
        try:
            parts.append(f'db_bytes={os.path.getsize(str(self.path))}')
        except OSError as side_exc:
            parts.append(f'db_bytes=ERR:{type(side_exc).__name__}')
        for suffix in ('-wal', '-shm'):
            side_path = f'{self.path}{suffix}'
            try:
                parts.append(f'{suffix}_bytes={os.path.getsize(side_path)}')
            except OSError:
                parts.append(f'{suffix}=missing')
        other_lane, other_conn, other_lock = self._other_read_lane(lane)
        parts.append(self._cross_check_label(other_lane, other_conn, other_lock, sql, params))
        # 两条读车道同时坏 ⇒ 问题不再是"某条连接被弄坏"。这一项把范围切成两种：
        # 写车道能答 ⇒ 文件在这个进程里是开着的，坏的只是"新开的读连接"；
        # 写车道也答不上 ⇒ 这个进程对这个库的 I/O 整体已经不可用。
        parts.append(self._cross_check_label('write', self._conn, self._lock, sql, params))
        parts.append(self._fresh_open_check(sql, params))
        parts.append(self._fd_budget_probe())
        parts.append(self._open_path_probe())
        parts.append(self._mapping_probe())
        parts.append(self._environment_probe())
        parts.append(self._scratch_db_check())
        parts.append(self._live_header_check())
        parts.append(self._db_handle_count())
        count = int(self._read_lane_cantopen_counts.get(lane, 0)) + 1
        self._read_lane_cantopen_counts[lane] = count
        parts.append(f'lane_cantopen_occurrences={count}')
        return ' '.join(str(item) for item in parts)

    def _cross_check_label(
        self,
        label: str,
        conn: sqlite3.Connection,
        lock: threading.RLock,
        sql: str,
        params: tuple[object, ...],
    ) -> str:
        """在另一条车道上跑同一条 SQL。锁一律非阻塞拿：`refresh_read_snapshot` 与写线程都
        可能正持着它们，阻塞拿会把诊断本身变成一次停顿，反向还会咬成死锁。"""
        if not lock.acquire(blocking=False):
            return f'cross_check[{label}]=busy'
        try:
            rows = conn.execute(sql, params).fetchall()
            return f'cross_check[{label}]=ok:{len(rows)}'
        except sqlite3.Error as exc:
            return f'cross_check[{label}]=failed:{getattr(exc, "sqlite_errorname", type(exc).__name__)}'
        finally:
            lock.release()

    def _open_path_probe(self) -> str:
        """直接用 `os.open` 试库文件与它的 wal/shm，各两种权限。

        SQLite 打开一个 WAL 库需要把 `-shm` 以读写方式打开；`os.open` 只做普通打开。
        两者结果不一致就能把范围切开：普通打开也失败 ⇒ 是路径/共享/锁的问题（与 SQLite
        无关）；普通打开全成功而 SQLite 失败 ⇒ 是它自己那套打开标志或 wal-index 状态。
        """
        probes: list[str] = []
        for label, target in (
            ('db', str(self.path)),
            ('wal', f'{self.path}-wal'),
            ('shm', f'{self.path}-shm'),
        ):
            flags: list[str] = []
            for mode_name, flag in (('R', os.O_RDONLY), ('RW', getattr(os, 'O_RDWR', 2))):
                try:
                    handle = os.open(target, flag)
                except FileNotFoundError:
                    flags.append(f'{mode_name}:missing')
                    continue
                except OSError as exc:
                    flags.append(f'{mode_name}:{type(exc).__name__}:{getattr(exc, "errno", "")}')
                    continue
                os.close(handle)
                flags.append(mode_name)
            joined_flags = '+'.join(flags)
            probes.append(f'{label}={joined_flags}')
        return 'open_probe=' + ' '.join(probes)

    def _environment_probe(self) -> str:
        """工作目录、临时目录、相对路径打开这三件事。

        绝对路径的普通打开与 shm 映射都已经证明成功，还剩下的可能是：进程的工作目录被
        删了（相对打开与建临时文件都会失败，而绝对路径没事），或临时目录不可写。SQLite 在
        首条语句上会建自己的临时文件，这两类都表现为 SQLITE_CANTOPEN。
        """
        parts: list[str] = []
        try:
            cwd = os.getcwd()
            parts.append(f'cwd_exists={"yes" if os.path.isdir(cwd) else "NO"}')
        except OSError as exc:
            parts.append(f'cwd_exists=NO:{type(exc).__name__}')
        tmp_dir = tempfile.gettempdir()
        tmp_ok = 'yes' if os.path.isdir(tmp_dir) else 'NO'
        write_state = ''
        try:
            handle, probe_path = tempfile.mkstemp(prefix='store-probe-', dir=tmp_dir)
            os.close(handle)
            os.unlink(probe_path)
            write_state = 'ok'
        except OSError as exc:
            write_state = f'{type(exc).__name__}:{getattr(exc, "errno", "")}'
        parts.append(f'tmpdir={tmp_dir}(dir={tmp_ok},write={write_state})')
        # SQLite 在 Windows 上按这两个变量找临时目录，而 tempfile 不可用时会静默回落到
        # 工作目录：只印 gettempdir() 会把"被拦的那条路"显示成一个可写的目录。
        parts.append(f'env_tmp={os.environ.get("TMP", "")!r} env_temp={os.environ.get("TEMP", "")!r}')
        try:
            relative = os.path.relpath(str(self.path))
        except ValueError:
            # Windows 上 cwd 与数据根不同盘时 `relpath` 直接抛 ValueError（CI 上就是这样：
            # 仓库在 D:、临时目录在 C:）。这条诊断是给 CANTOPEN 读因用的，不能因为算不出
            # 相对路径就把调用方打死。
            parts.append('rel_open=n/a(cross-drive)')
        else:
            if relative.startswith('..'):
                parts.append('rel_open=n/a(outside cwd)')
            else:
                try:
                    handle = os.open(relative, os.O_RDONLY)
                except OSError as exc:
                    parts.append(f'rel_open={type(exc).__name__}:{getattr(exc, "errno", "")}')
                else:
                    os.close(handle)
                    parts.append('rel_open=ok')
        return ' '.join(parts)

    # 排序输入 ~4.9 MB：实测 1.4 MB 还在内存里排，3.4 MB 起才落盘，留一倍余量。
    _SPILL_PROBE_ROWS = 12000
    _SPILL_PROBE_WIDTH = 400

    def _scratch_db_check(self) -> str:
        """真做一次"必须落盘的排序"，把 SQLite 自己的临时目录这条路验一遍。

        排序超过内存里的合并缓冲就建临时文件，建不出来报的是 `SQLITE_CANTOPEN` —— 消息里
        印的却是**库文件的绝对路径**，长得像"库打不开"。所以这条探针必须同时给两个读数：
        spill（需要临时文件）与 point（不需要）。只 spill 失败 ⇒ 临时目录这条路坏了，库没事。

        不能用 `tempfile.gettempdir()` 判：那些目录不可写时它静默回落到工作目录，于是探针
        自己"可写"而 SQLite 仍然失败。也不能用 `PRAGMA temp_directory`：本 build 取不到行。
        """
        try:
            with tempfile.TemporaryDirectory(prefix='store-probe-') as probe_dir:
                scratch = os.path.join(probe_dir, 'scratch.sqlite3')
                con = sqlite3.connect(scratch, timeout=3)
                try:
                    con.execute('create table t(a integer primary key, v text)')
                    tail = 'x' * self._SPILL_PROBE_WIDTH
                    con.executemany(
                        'insert into t(a, v) values(?, ?)',
                        ((index, f'{index:06d}{tail}') for index in range(self._SPILL_PROBE_ROWS)),
                    )
                    try:
                        rows = con.execute('select count(*) from (select v from t order by v)').fetchone()[0]
                        spill_state = f'ok:{rows}'
                    except sqlite3.Error as spill_exc:
                        spill_state = f'failed:{getattr(spill_exc, "sqlite_errorname", type(spill_exc).__name__)}'
                    try:
                        con.execute('select v from t where a=1').fetchone()
                        point_state = 'ok'
                    except sqlite3.Error as point_exc:
                        point_state = f'failed:{getattr(point_exc, "sqlite_errorname", type(point_exc).__name__)}'
                finally:
                    con.close()
                return f'spill={spill_state} point={point_state}'
        except Exception as exc:
            return f'spill=probe_error:{type(exc).__name__}:{str(exc)[:60]}'

    def _live_header_check(self) -> str:
        """新开一条连接只读库头（不碰任何表）——能答说明文件头与 VFS 是通的。"""
        try:
            con = sqlite3.connect(f'file:{self.path}?mode=ro', uri=True, timeout=3)
        except Exception as exc:
            return f'live_header=connect_failed:{type(exc).__name__}'
        try:
            journal = con.execute('pragma journal_mode').fetchone()
            page = con.execute('pragma page_size').fetchone()
            return f'live_header=journal={journal!r} page_size={page!r}'
        except sqlite3.Error as exc:
            return f'live_header=failed:{getattr(exc, "sqlite_errorname", type(exc).__name__)}'
        finally:
            try:
                con.close()
            except Exception:
                pass

    def _mapping_probe(self) -> str:
        """能不能把 `-shm` 映射进本进程。

        普通 `os.open` 已经证明路径/共享/权限都没问题，而 SQLite 打开 WAL 库比那多一步：
        它要把 shm 建立 section 并映射视图。Windows 上这一步失败（页文件配额、section
        数上限等）在 SQLite 里就表现成 SQLITE_CANTOPEN，所以必须单独测并把 winerror 带出来。
        """
        import mmap as mmap_module

        shm_path = f'{self.path}-shm'
        try:
            handle = os.open(shm_path, os.O_RDWR)
        except OSError as exc:
            return f'shm_map=open_failed:{type(exc).__name__}:{getattr(exc, "winerror", "")}'
        try:
            with mmap_module.mmap(handle, 0) as view:
                _ = view[:4]
            return 'shm_map=ok'
        except OSError as exc:
            return f'shm_map={type(exc).__name__}:winerror={getattr(exc, "winerror", "")}'
        finally:
            try:
                os.close(handle)
            except OSError:
                pass

    def _db_handle_count(self) -> str:
        """本进程现在持有几个指向这个库（含 wal/shm）的文件句柄——泄漏会直接显形。"""
        try:
            import psutil
        except Exception:
            return 'db_handles=n/a'
        try:
            target = os.path.normcase(os.path.abspath(str(self.path)))
            hits = 0
            for entry in psutil.Process().open_files():
                path = os.path.normcase(str(entry.path))
                if path.startswith(target):
                    hits += 1
            return f'db_handles={hits}'
        except Exception as exc:
            return f'db_handles=ERR:{type(exc).__name__}'

    def _fd_budget_probe(self, limit: int = 512) -> str:
        """这个进程还开得出多少个文件 —— 直接回答"CRT fd 表满没满"。

        靶子用本模块自己的源码文件：它与那个库无关、必然可读，所以开不出来只说明进程
        资源见底，而不是这个路径有问题。数完全部关掉，不留占用。
        """
        target = os.path.abspath(__file__)
        opened: list[int] = []
        tail = ''
        try:
            for _ in range(int(limit)):
                try:
                    opened.append(os.open(target, os.O_RDONLY))
                except OSError as exc:
                    tail = f',{type(exc).__name__}:{getattr(exc, "errno", "")}'
                    break
        finally:
            for fd in opened:
                try:
                    os.close(fd)
                except OSError:
                    pass
        return f'fd_budget={len(opened)}{tail}'

    def _fresh_open_check(self, sql: str, params: tuple[object, ...]) -> str:
        """这个进程此刻新开一条连接能不能读。ok ⇒ "新开被挡"整类解释作废。"""
        try:
            probe = sqlite3.connect(str(self.path), timeout=1.0)
        except Exception as open_exc:
            return f'fresh_open=connect_failed:{type(open_exc).__name__}'
        try:
            rows = probe.execute(sql, params).fetchall()
            return f'fresh_open=ok:{len(rows)}'
        except sqlite3.Error as exc:
            return f'fresh_open=failed:{getattr(exc, "sqlite_errorname", type(exc).__name__)}'
        finally:
            try:
                probe.close()
            except Exception:
                pass

    def _log_sqlite_query_error(self, *, scope: str, sql: str, exc: sqlite3.Error, detail: str = '') -> None:
        logger.opt(exception=exc).error(
            f'sqlite {scope} query failed: operation={{}} sqlite_errorcode={{}} sqlite_errorname={{}} path={{}} {{}}',
            self._sqlite_operation_name(sql),
            getattr(exc, 'sqlite_errorcode', None),
            getattr(exc, 'sqlite_errorname', None),
            str(self.path),
            detail,
        )

    def _update_runtime_metrics(self, **values: float) -> None:
        updated_mono = time.perf_counter()
        with self._metrics_lock:
            for key, value in values.items():
                self._runtime_metrics[str(key)] = max(0.0, float(value or 0.0))
            self._runtime_metrics['runtime_metrics_updated_mono'] = updated_mono

    @staticmethod
    def _task_terminal_outbox_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        payload = json.loads(row['payload_json'])
        accepted_raw = row['accepted']
        return {
            'dedupe_key': row['dedupe_key'],
            'task_id': row['task_id'],
            'session_id': row['session_id'],
            'delivery_state': row['delivery_state'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'delivered_at': row['delivered_at'],
            'attempts': int(row['attempts'] or 0),
            'last_attempt_at': row['last_attempt_at'],
            'last_error': row['last_error'],
            'accepted': None if accepted_raw is None else bool(int(accepted_raw)),
            'rejected_reason': row['rejected_reason'],
            'payload': payload if isinstance(payload, dict) else {},
        }

    @staticmethod
    def _tool_job_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        keys = set(row.keys())
        payload = json.loads(row['payload_json'])
        item: dict[str, object] = {
            'job_id': row['job_id'],
            'session_id': row['session_id'],
            'turn_id': row['turn_id'],
            'tool_call_id': row['tool_call_id'],
            'tool_name': row['tool_name'],
            'args_hash': row['args_hash'],
            'hint': row['hint'],
            'status': row['status'],
            'started_at': row['started_at'],
            'finished_at': row['finished_at'],
            'updated_at': row['updated_at'],
            'timeout_seconds': float(row['timeout_seconds'] or 0),
            'owner_pid': int(row['owner_pid'] or 0),
            'recovery_policy': row['recovery_policy'],
            'stop_requested_by_user': bool(int(row['stop_requested_by_user'] or 0)),
            'result_preview': row['result_preview'],
            'result_ref': row['result_ref'],
            'log_path': row['log_path'],
            'payload': payload if isinstance(payload, dict) else {},
        }
        if 'owner_kind' in keys:
            item['owner_kind'] = str(row['owner_kind'] or 'session')
        if 'task_id' in keys:
            item['task_id'] = str(row['task_id'] or '')
        if 'node_id' in keys:
            item['node_id'] = str(row['node_id'] or '')
        if 'purpose' in keys:
            item['purpose'] = str(row['purpose'] or '')
        return item

    @staticmethod
    def _tool_job_outbox_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        keys = set(row.keys())
        payload = json.loads(row['payload_json'])
        accepted_raw = row['accepted']
        item: dict[str, object] = {
            'dedupe_key': row['dedupe_key'],
            'job_id': row['job_id'],
            'session_id': row['session_id'],
            'delivery_state': row['delivery_state'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'delivered_at': row['delivered_at'],
            'attempts': int(row['attempts'] or 0),
            'last_attempt_at': row['last_attempt_at'],
            'last_error': row['last_error'],
            'accepted': None if accepted_raw is None else bool(int(accepted_raw)),
            'rejected_reason': row['rejected_reason'],
            'payload': payload if isinstance(payload, dict) else {},
        }
        if 'owner_kind' in keys:
            item['owner_kind'] = str(row['owner_kind'] or 'session')
        return item

    @staticmethod
    def _task_stall_outbox_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        payload = json.loads(row['payload_json'])
        return {
            'dedupe_key': row['dedupe_key'],
            'task_id': row['task_id'],
            'session_id': row['session_id'],
            'delivery_state': row['delivery_state'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'delivered_at': row['delivered_at'],
            'attempts': int(row['attempts'] or 0),
            'last_attempt_at': row['last_attempt_at'],
            'last_error': row['last_error'],
            'payload': payload if isinstance(payload, dict) else {},
        }

    @staticmethod
    def _task_distribution_error_outbox_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        payload = json.loads(row['payload_json'])
        return {
            'dedupe_key': row['dedupe_key'],
            'task_id': row['task_id'],
            'session_id': row['session_id'],
            'delivery_state': row['delivery_state'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'delivered_at': row['delivered_at'],
            'attempts': int(row['attempts'] or 0),
            'last_attempt_at': row['last_attempt_at'],
            'last_error': row['last_error'],
            'payload': payload if isinstance(payload, dict) else {},
        }

    @staticmethod
    def _task_worker_status_outbox_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        payload = json.loads(row['payload_json'])
        return {
            'worker_id': row['worker_id'],
            'delivery_state': row['delivery_state'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'delivered_at': row['delivered_at'],
            'attempts': int(row['attempts'] or 0),
            'last_attempt_at': row['last_attempt_at'],
            'last_error': row['last_error'],
            'payload': payload if isinstance(payload, dict) else {},
        }

    @staticmethod
    def _task_command_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        payload = json.loads(row['payload_json'])
        raw_result = str(row['result_json'] or '').strip()
        result = json.loads(raw_result) if raw_result else {}
        return {
            'command_id': row['command_id'],
            'task_id': row['task_id'],
            'session_id': row['session_id'],
            'command_type': row['command_type'],
            'status': row['status'],
            'created_at': row['created_at'],
            'claimed_at': row['claimed_at'],
            'finished_at': row['finished_at'],
            'worker_id': row['worker_id'],
            'error_text': row['error_text'],
            'payload': payload if isinstance(payload, dict) else {},
            'result': result if isinstance(result, dict) else {},
        }

    @staticmethod
    def _worker_lease_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        payload = json.loads(row['payload_json'])
        return {
            'role': row['role'],
            'worker_id': row['worker_id'],
            'holder_pid': int(row['holder_pid'] or 0),
            'acquired_at': row['acquired_at'],
            'heartbeat_at': row['heartbeat_at'],
            'expires_at': row['expires_at'],
            'payload': payload if isinstance(payload, dict) else {},
        }

    @staticmethod
    def _task_summary_outbox_row(row: sqlite3.Row | None) -> dict[str, object]:
        if row is None:
            return {}
        payload = json.loads(row['payload_json'])
        return {
            'task_id': row['task_id'],
            'session_id': row['session_id'],
            'delivery_state': row['delivery_state'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at'],
            'delivered_at': row['delivered_at'],
            'attempts': int(row['attempts'] or 0),
            'last_attempt_at': row['last_attempt_at'],
            'last_error': row['last_error'],
            'version': max(1, int(row['version'] or 0)),
            'payload': payload if isinstance(payload, dict) else {},
        }

    @staticmethod
    def _parse(payload_json: str, model_cls: type[T]) -> T:
        return model_cls.model_validate(json.loads(payload_json))
