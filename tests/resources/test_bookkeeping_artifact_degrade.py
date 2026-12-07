"""记账用单例 artifact 写失败不许废掉回合。

2026-12-07 实盘：`node_input` / `task_runtime_messages` 覆盖写撞上网页读端，整回合被作废成
error-pause，根节点还要前门会话手动 resume。这两份正文只是给界面与取证看的副本，正文在内存里、
下一回合自然会重写——写失败要降级成告警，不是节点故障。

用例从车道进口喂：一律走 `update_node_input` / `update_frame`（react_loop 每回合的真实入口），
只把单例写换成抛争用错误的桩。
"""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from g3ku.content import ContentNavigationService
from main.models import NodeRecord, TaskRecord, TokenUsageSummary
from main.monitoring.file_store import TaskFileStore
from main.monitoring.log_service import TaskLogService
from main.storage.artifact_store import TaskArtifactStore
from main.storage.sqlite_store import SQLiteTaskStore

TASK_ID = 'task:bookkeeping'
NODE_ID = 'node:1'


def _services(tmp_path: Path) -> tuple[SQLiteTaskStore, TaskLogService, TaskArtifactStore]:
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(TaskRecord(
        task_id=TASK_ID, session_id='web:shared', title='demo', user_request='demo',
        status='in_progress', root_node_id=NODE_ID, max_depth=1,
        created_at='2026-12-07T13:00:00+08:00', updated_at='2026-12-07T13:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True), metadata={},
    ))
    artifact_store = TaskArtifactStore(artifact_dir=tmp_path / 'artifacts', store=store)
    content_store = ContentNavigationService(
        workspace=tmp_path,
        artifact_store=artifact_store,
        artifact_lookup=artifact_store,
    )
    log_service = TaskLogService(
        store=store,
        file_store=TaskFileStore(tmp_path / 'files'),
        registry=None,
        event_history_enabled=False,
        content_store=content_store,
    )
    log_service.create_node(TASK_ID, NodeRecord(
        node_id=NODE_ID, task_id=TASK_ID, parent_node_id=None, root_node_id=NODE_ID,
        depth=0, node_kind='execution', status='in_progress', goal='demo', prompt='demo',
        input='', output=[], check_result='', final_output='', can_spawn_children=False,
        created_at='2026-12-07T13:00:00+08:00', updated_at='2026-12-07T13:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True),
    ))
    return store, log_service, artifact_store


def _messages(count: int, size: int) -> str:
    return json.dumps(
        [{'role': 'user' if i % 2 == 0 else 'assistant', 'content': ('m%d' % i) + ('x' * size)} for i in range(count)],
        ensure_ascii=False,
    )


def _contention() -> PermissionError:
    exc = PermissionError(errno.EACCES, 'another process is using the file')
    exc.winerror = 5
    return exc


@pytest.fixture()
def failing_singleton(monkeypatch):
    """单例写整笔失败（实盘形态：改名撞上没带 FILE_SHARE_DELETE 的读句柄）。"""

    def _boom(**_kwargs):
        raise _contention()

    def _install(artifact_store: TaskArtifactStore) -> None:
        monkeypatch.setattr(artifact_store, 'create_or_replace_singleton_text_artifact', _boom)

    return _install


def test_node_input_write_failure_keeps_previous_ref(tmp_path: Path, failing_singleton) -> None:
    store, log_service, artifact_store = _services(tmp_path)
    first = _messages(40, 400)
    log_service.update_node_input(TASK_ID, NODE_ID, first)
    row = store.get_node(NODE_ID)
    assert str(row.input_ref or '').strip()

    failing_singleton(artifact_store)
    log_service.update_node_input(TASK_ID, NODE_ID, _messages(40, 400) + 'next')

    row = store.get_node(NODE_ID)
    assert log_service.resolve_node_input_text(row) == first


def test_frame_messages_write_failure_keeps_previous_pointer(tmp_path: Path, failing_singleton) -> None:
    store, log_service, artifact_store = _services(tmp_path)
    first_messages = [{'role': 'user', 'content': 'first'}]
    log_service.update_frame(
        TASK_ID,
        NODE_ID,
        lambda frame: {**frame, 'phase': 'before_model', 'messages': first_messages},
    )
    frame = store.get_task_runtime_frame(TASK_ID, NODE_ID)
    first_ref = str((frame.payload or {}).get('messages_ref') or '')
    assert first_ref

    failing_singleton(artifact_store)
    log_service.update_frame(
        TASK_ID,
        NODE_ID,
        lambda frame: {**frame, 'phase': 'after_model', 'messages': [{'role': 'user', 'content': 'second'}]},
    )

    frame = store.get_task_runtime_frame(TASK_ID, NODE_ID)
    payload = dict(frame.payload or {})
    assert str(payload.get('messages_ref') or '') == first_ref
    assert int(payload.get('messages_count') or 0) == len(first_messages)
    # 帧本身照旧落库：只有正文指针没换成新的，别的字段不许跟着丢。
    assert str(payload.get('phase') or '') == 'after_model'
