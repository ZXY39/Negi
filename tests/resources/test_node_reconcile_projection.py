"""启动/对账窄读口 `list_node_reconcile_projections` 与整行读的等价性。

四条启动恢复车道（`_resume_task_paused_nodes` / `_reconcile_orphan_in_progress_nodes` /
`_subtree_node_ids` / `resend_lost_abnormal_pause_escalations`）改走这个窄读口；判据必须与
整行读逐字段相同，漏一个字段就是静默改行为。
"""

from __future__ import annotations

from pathlib import Path

from main.models import NodeRecord, TaskRecord, TokenUsageSummary
from main.storage.sqlite_store import SQLiteTaskStore

TASK_ID = 'task:reconcile'


def _store(tmp_path: Path) -> SQLiteTaskStore:
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(TaskRecord(
        task_id=TASK_ID, session_id='web:shared', title='demo', user_request='demo',
        status='in_progress', root_node_id='node:root', max_depth=2,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True), metadata={},
    ))
    return store


def _node(node_id: str, *, parent: str | None, depth: int, status: str, **fields) -> NodeRecord:
    return NodeRecord(
        node_id=node_id,
        task_id=TASK_ID,
        parent_node_id=parent,
        root_node_id='node:root',
        depth=depth,
        node_kind=fields.pop('node_kind', 'execution'),
        status=status,
        goal=node_id,
        prompt='p',
        created_at='2026-10-02T10:00:00+08:00',
        updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True),
        **fields,
    )


def test_projection_matches_every_field_the_lanes_read(tmp_path: Path) -> None:
    store = _store(tmp_path)
    nodes = [
        _node('node:root', parent=None, depth=0, status='in_progress'),
        _node(
            'node:child', parent='node:root', depth=1, status='in_progress',
            is_paused=True, pause_requested=False, pause_reason='task',
            metadata={
                'spawn_owner_kind': 'child',
                'spawn_owner_round_id': 'round:1',
                'node_wait_targets': ['node:other'],
                'node_wait_note': '等它',
                'accepted_node_id': 'node:accepted',
            },
        ),
        _node(
            'node:errored', parent='node:root', depth=1, status='in_progress',
            pause_requested=True, pause_reason='error', failure_reason='boom',
            metadata={'spawn_owner_kind': 'child'},
        ),
        _node('node:done', parent='node:root', depth=1, status='success', node_kind='acceptance'),
    ]
    for node in nodes:
        store.upsert_node(node)

    projections = {row['node_id']: row for row in store.list_node_reconcile_projections(TASK_ID)}
    rows = {node.node_id: node for node in store.list_nodes(TASK_ID)}

    assert set(projections) == set(rows)
    for node_id, row in projections.items():
        node = rows[node_id]
        assert str(row['status'] or '') == str(node.status or '')
        assert str(row['node_kind'] or '') == str(node.node_kind or '')
        assert int(row['depth'] or 0) == int(node.depth or 0)
        assert str(row['parent_node_id'] or '') == str(node.parent_node_id or '')
        assert bool(row['is_paused']) == bool(node.is_paused)
        assert bool(row['pause_requested']) == bool(node.pause_requested)
        assert str(row['pause_reason'] or '') == str(node.pause_reason or '')
        assert str(row['failure_reason'] or '') == str(node.failure_reason or '')
        assert str(row['spawn_owner_kind'] or '') == str((node.metadata or {}).get('spawn_owner_kind') or '')
        assert str(row['spawn_owner_round_id'] or '') == str((node.metadata or {}).get('spawn_owner_round_id') or '')
        assert str(row['wait_note'] or '') == str((node.metadata or {}).get('node_wait_note') or '')
        assert str(row['accepted_node_id'] or '') == str((node.metadata or {}).get('accepted_node_id') or '')
        assert [str(item or '') for item in list(row['wait_targets'] or [])] == [
            str(item or '') for item in list((node.metadata or {}).get('node_wait_targets') or [])
        ]
