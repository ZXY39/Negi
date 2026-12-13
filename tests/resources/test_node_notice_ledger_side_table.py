"""通知台账（`append_notice_context`）的家是 `node_notice_ledgers` 侧表，不在节点行里。

契约：
1) 存量行（台账还在 metadata 里）照常读得到；下一次台账写入时顺手迁走，行内那份删掉。
2) 写台账只动侧表：节点行不重写、`updated_at` 不变（不制造投影陈旧，也不触发读模型同步）。
3) 迁走不碰 metadata 里的其它键。
4) `list_child_ids` 与 `list_children` 的顺序逐字相同（读模型指纹改走窄读）。
"""

from __future__ import annotations

from pathlib import Path

from main.models import NodeRecord, TaskRecord, TokenUsageSummary
from main.monitoring.file_store import TaskFileStore
from main.monitoring.log_service import TaskLogService
from main.runtime.append_notice_context import (
    APPEND_NOTICE_CONTEXT_KEY,
    record_consumed_notifications,
)
from main.storage.sqlite_store import SQLiteTaskStore

TASK_ID = 'task:ledger'
NODE_ID = 'node:root'


def _store(tmp_path: Path) -> SQLiteTaskStore:
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(TaskRecord(
        task_id=TASK_ID, session_id='web:shared', title='demo', user_request='demo',
        status='in_progress', root_node_id=NODE_ID, max_depth=2,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True), metadata={},
    ))
    return store


def _node(node_id: str, *, parent: str | None = None, metadata: dict | None = None) -> NodeRecord:
    return NodeRecord(
        node_id=node_id, task_id=TASK_ID, parent_node_id=parent, root_node_id=NODE_ID,
        depth=0 if parent is None else 1, node_kind='execution', status='in_progress',
        goal=node_id, prompt='p', created_at='2026-10-02T10:00:00+08:00',
        updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True), metadata=dict(metadata or {}),
    )


def _log_service(store: SQLiteTaskStore, tmp_path: Path) -> TaskLogService:
    return TaskLogService(
        store=store,
        file_store=TaskFileStore(tmp_path / 'files'),
        registry=None,
        event_history_enabled=False,
        content_store=None,
    )


def _notice(notification_id: str, message: str) -> dict[str, str]:
    return {'notification_id': notification_id, 'message': message, 'kind': 'frontdoor_notice'}


def test_legacy_inline_ledger_reads_then_migrates_on_write(tmp_path: Path) -> None:
    store = _store(tmp_path)
    log_service = _log_service(store, tmp_path)
    store.upsert_node(_node(NODE_ID, metadata={
        APPEND_NOTICE_CONTEXT_KEY: {'notice_records': [_notice('notif:1', '第一条')], 'compression_segments': []},
        'node_wait_note': '留着',
    }))

    context = log_service.read_node_notice_context(NODE_ID)
    assert [item['notification_id'] for item in context['notice_records']] == ['notif:1']

    log_service.update_node_notice_context(
        NODE_ID,
        lambda current: record_consumed_notifications(
            current,
            notifications=[_notice('notif:2', '第二条')],
            consumed_at='2026-10-02T11:00:00+08:00',
            merged_at='2026-10-02T11:00:00+08:00',
        ),
    )

    node = store.get_node(NODE_ID)
    assert APPEND_NOTICE_CONTEXT_KEY not in dict(node.metadata or {})
    assert dict(node.metadata or {}).get('node_wait_note') == '留着'
    assert [item['notification_id'] for item in log_service.read_node_notice_context(NODE_ID)['notice_records']] == [
        'notif:1', 'notif:2',
    ]


def test_writing_the_ledger_leaves_the_node_row_untouched(tmp_path: Path) -> None:
    store = _store(tmp_path)
    log_service = _log_service(store, tmp_path)
    store.upsert_node(_node(NODE_ID))
    before = store.get_node(NODE_ID)
    updated_at = str(before.updated_at or '')

    log_service.update_node_notice_context(
        NODE_ID,
        lambda current: record_consumed_notifications(
            current,
            notifications=[_notice('notif:1', '第一条')],
            consumed_at='2026-10-02T11:00:00+08:00',
            merged_at='2026-10-02T11:00:00+08:00',
        ),
    )

    after = store.get_node(NODE_ID)
    assert str(after.updated_at or '') == updated_at, '台账写入不得制造投影陈旧'
    assert not dict(after.metadata or {})
    side_row = store.get_node_notice_ledger(NODE_ID)
    assert side_row is not None
    assert [item['notification_id'] for item in list(side_row.get('notice_records') or [])] == ['notif:1']

    # 已迁走的节点再写一次台账：仍不碰节点行。
    log_service.update_node_notice_context(
        NODE_ID,
        lambda current: record_consumed_notifications(
            current,
            notifications=[_notice('notif:2', '第二条')],
            consumed_at='2026-10-02T12:00:00+08:00',
            merged_at='2026-10-02T12:00:00+08:00',
        ),
    )
    assert str(store.get_node(NODE_ID).updated_at or '') == updated_at
    assert store.node_has_inline_notice_ledger(NODE_ID) is False


def test_side_table_keeps_compression_segments(tmp_path: Path) -> None:
    store = _store(tmp_path)
    log_service = _log_service(store, tmp_path)
    store.upsert_node(_node(NODE_ID))

    def _mutate(current: dict) -> dict:
        return {
            'notice_records': list(current.get('notice_records') or []),
            'compression_segments': [{
                'compression_stage_id': 'stage:1',
                'created_at': '2026-10-02T11:00:00+08:00',
                'notice_ids': ['notif:1'],
                'notice_count': 1,
                'summary_text': '- 第一条',
            }],
        }

    log_service.update_node_notice_context(NODE_ID, _mutate)
    context = log_service.read_node_notice_context(NODE_ID)
    assert [item['compression_stage_id'] for item in context['compression_segments']] == ['stage:1']


def test_child_ids_match_list_children_order(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.upsert_node(_node(NODE_ID))
    for index, child_id in enumerate(['node:c', 'node:a', 'node:b']):
        store.upsert_node(_node(child_id, parent=NODE_ID).model_copy(
            update={'created_at': f'2026-10-02T10:0{index}:00+08:00'}
        ))

    assert store.list_child_ids(NODE_ID) == [child.node_id for child in store.list_children(NODE_ID)]


def test_no_reader_reaches_the_ledger_through_node_metadata() -> None:
    """台账已不在节点行里：任何绕过侧表读口的读点都会静默读到空台账。"""
    allowed = {
        'main/runtime/append_notice_context.py',  # 常量与纯函数
        'main/monitoring/log_service.py',         # 侧表读口与存量行回落
        'main/runtime/react_loop.py',             # 桩件没有读口时的回落
    }
    offenders = [
        path.as_posix()
        for path in Path('main').rglob('*.py')
        if 'APPEND_NOTICE_CONTEXT_KEY' in path.read_text(encoding='utf-8')
        and path.as_posix() not in allowed
    ]
    assert offenders == []
