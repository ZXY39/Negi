"""节点窗口观测下界（`max_observed_request_span_tokens`）的写侧维护。

契约：
1) 每落一条模型调用，就把这一跳的「有效输入 + 输出」实测和并进节点 metadata 的最大值里；
   读侧因此不必再对该节点的 `task_model_calls` 行做 JSON 全扫（实盘单次 13.7 s）。
2) 存量节点没有这一格时，读侧回落到那条 SQL 并把结果回写一次；写侧第一次写同样取回历史
   最大值当基线——低估会让压缩规划按更小的窗口划容量，那不是省时是改行为。
3) 缺 `effective_input_tokens` 或缺输出用量的一跳不计入（与台账 SQL 的 NULL 语义一致）。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from g3ku.content import ContentNavigationService
from main.models import NodeRecord, TaskRecord, TokenUsageSummary
from main.monitoring.file_store import TaskFileStore
from main.monitoring.log_service import TaskLogService
from main.storage.artifact_store import TaskArtifactStore
from main.storage.sqlite_store import SQLiteTaskStore

TASK_ID = 'task:span'
NODE_ID = 'node:span'
KEY = TaskLogService._MAX_OBSERVED_SPAN_KEY  # noqa: SLF001


def _services(tmp_path: Path) -> tuple[SQLiteTaskStore, TaskLogService]:
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(TaskRecord(
        task_id=TASK_ID, session_id='web:shared', title='demo', user_request='demo',
        status='in_progress', root_node_id=NODE_ID, max_depth=1,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True), metadata={},
    ))
    artifact_store = TaskArtifactStore(artifact_dir=tmp_path / 'artifacts', store=store)
    log_service = TaskLogService(
        store=store,
        file_store=TaskFileStore(tmp_path / 'files'),
        registry=None,
        event_history_enabled=False,
        content_store=ContentNavigationService(
            workspace=tmp_path,
            artifact_store=artifact_store,
            artifact_lookup=artifact_store,
        ),
    )
    log_service.create_node(TASK_ID, NodeRecord(
        node_id=NODE_ID, task_id=TASK_ID, parent_node_id=None, root_node_id=NODE_ID,
        depth=0, node_kind='execution', status='in_progress', goal='demo', prompt='demo',
        input='', output=[], check_result='', final_output='', can_spawn_children=False,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True),
    ))
    return store, log_service


def _attempt(*, input_tokens: int, output_tokens: int, cache_hit_tokens: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        usage={
            'input_tokens': input_tokens,
            'output_tokens': output_tokens,
            'cache_hit_tokens': cache_hit_tokens,
        },
        provider_model='model:test',
    )


def _append(log_service: TaskLogService, attempt: SimpleNamespace | None) -> None:
    log_service.append_node_output(
        TASK_ID,
        NODE_ID,
        content='一拍',
        tool_calls=[],
        usage_attempts=[attempt] if attempt is not None else None,
    )


def test_write_side_keeps_the_running_max_and_reads_skip_the_scan(tmp_path: Path) -> None:
    store, log_service = _services(tmp_path)

    _append(log_service, _attempt(input_tokens=1000, output_tokens=200))
    expected_first = log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID)
    assert expected_first == 1200

    def _forbidden(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError('读侧不该再打台账全扫')

    store.max_observed_request_span_tokens = _forbidden  # type: ignore[method-assign]
    assert log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID) == 1200

    _append(log_service, _attempt(input_tokens=5000, output_tokens=800))
    assert log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID) == 5800

    _append(log_service, _attempt(input_tokens=100, output_tokens=10))
    assert log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID) == 5800, '更小的一跳不得把最大值拉低'


def test_a_hop_without_observed_input_does_not_count(tmp_path: Path) -> None:
    store, log_service = _services(tmp_path)

    _append(log_service, None)

    assert KEY not in dict(store.get_node(NODE_ID).metadata or {})
    assert log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID) == 0


def test_legacy_node_seeds_from_the_ledger_once(tmp_path: Path) -> None:
    """存量节点没有这一格：第一次写要把台账里的历史最大值取回来当基线。"""
    store, log_service = _services(tmp_path)
    store.max_observed_request_span_tokens = lambda task_id, node_id: 900_000  # type: ignore[method-assign]

    _append(log_service, _attempt(input_tokens=1000, output_tokens=200))

    assert log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID) == 900_000


def test_read_seeds_a_legacy_node_without_any_write(tmp_path: Path) -> None:
    store, log_service = _services(tmp_path)
    calls = {'count': 0}

    def _counting(task_id, node_id):
        calls['count'] += 1
        return 700_000

    store.max_observed_request_span_tokens = _counting  # type: ignore[method-assign]

    assert log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID) == 700_000
    assert log_service.max_observed_request_span_tokens(TASK_ID, NODE_ID) == 700_000
    assert calls['count'] == 1, '第一次读回写之后不该再扫台账'
    assert int(dict(store.get_node(NODE_ID).metadata or {}).get(KEY) or 0) == 700_000
