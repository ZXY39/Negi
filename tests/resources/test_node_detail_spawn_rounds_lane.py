"""派生记录走自己的窄车道：HTTP 详情响应不带它，`/spawn-rounds` 才给。

契约：
1) HTTP 边界裁掉 `spawn_review_rounds`——它实盘占详情响应 864 KB（183 轮，其中 696 KB
   是展开某一条才用到的子节点提示词），而屏上只是一串折叠行。
2) `runtime_service.node_detail` 的返回形状不变：裁剪只发生在 HTTP 边界，agent 面工具
   与单测读到的仍是全量。
3) 窄车道按节点归属校验给出全量轮次与总条数；节点不属于该任务时给 None（路由回 404）。
"""

from __future__ import annotations

from pathlib import Path

from main.api.rest import _slim_node_detail_http_payload
from main.models import NodeRecord, TaskRecord, TokenUsageSummary
from main.monitoring.file_store import TaskFileStore
from main.monitoring.log_service import TaskLogService
from main.monitoring.models import TaskProjectionNodeDetailRecord
from main.monitoring.query_service import TaskQueryService
from main.storage.sqlite_store import SQLiteTaskStore

TASK_ID = 'task:spawnlane'
OTHER_TASK_ID = 'task:elsewhere'
NODE_ID = 'node:root'


def _round(round_id: str, prompt: str) -> dict:
    return {
        'round_id': round_id,
        'round_index': 1,
        'reviewed_at': '2026-10-02T10:00:00+08:00',
        'requested_specs': [{'index': 0, 'goal': '子目标', 'prompt': prompt, 'execution_policy': {'mode': 'focus'}}],
        'allowed_indexes': [0],
        'blocked_specs': [],
        'entries': [{'index': 0, 'child_node_id': 'node:child', 'goal': '子目标'}],
        'error_text': '',
        'review_outcome': 'verdict',
        'review_attempts': [],
    }


def _query_service(tmp_path: Path) -> TaskQueryService:
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(TaskRecord(
        task_id=TASK_ID, session_id='web:shared', title='demo', user_request='demo',
        status='in_progress', root_node_id=NODE_ID, max_depth=1,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True), metadata={},
    ))
    store.upsert_task(TaskRecord(
        task_id=OTHER_TASK_ID, session_id='web:shared', title='other', user_request='other',
        status='in_progress', root_node_id='node:other', max_depth=1,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True), metadata={},
    ))
    store.upsert_node(NodeRecord(
        node_id=NODE_ID, task_id=TASK_ID, parent_node_id=None, root_node_id=NODE_ID,
        depth=0, node_kind='execution', status='in_progress', goal='demo', prompt='demo',
        input='', output=[], check_result='', final_output='', can_spawn_children=True,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True),
    ))
    log_service = TaskLogService(
        store=store,
        file_store=TaskFileStore(tmp_path / 'files'),
        registry=None,
        event_history_enabled=False,
        content_store=None,
    )
    query_service = TaskQueryService(store=store, file_store=log_service._file_store, log_service=log_service)
    store.upsert_task_node_detail(TaskProjectionNodeDetailRecord(
        node_id=NODE_ID,
        task_id=TASK_ID,
        updated_at='2026-10-02T10:00:00+08:00',
        prompt_summary='p',
        payload={'spawn_review_rounds': [
            _round('round:1', '提示词' * 2000),
            _round('round:2', '提示词' * 2000),
        ]},
    ))
    return query_service


def test_http_detail_payload_drops_the_spawn_rounds() -> None:
    payload = {'item': {
        'spawn_review_rounds': [_round('round:1', '提示词')],
        'input_preview': 'same text twice',
        'input': 'x' * 1000,
    }}
    _slim_node_detail_http_payload(payload)
    item = payload['item']
    assert 'spawn_review_rounds' not in item
    assert 'input_preview' not in item
    assert len(str(item['input'])) < 1000


def test_spawn_rounds_lane_returns_every_round_for_the_node(tmp_path: Path) -> None:
    query_service = _query_service(tmp_path)
    payload = query_service.get_node_spawn_review_rounds(TASK_ID, NODE_ID)
    assert payload is not None
    assert payload['spawn_review_rounds_total'] == 2
    assert [round_item['round_id'] for round_item in payload['spawn_review_rounds']] == ['round:1', 'round:2']
    assert payload['spawn_review_rounds'][0]['requested_specs'][0]['prompt']


def test_spawn_rounds_lane_rejects_a_node_from_another_task(tmp_path: Path) -> None:
    query_service = _query_service(tmp_path)
    assert query_service.get_node_spawn_review_rounds(OTHER_TASK_ID, NODE_ID) is None
