"""`nodes.output` 前缀外置：行内只留尾部条目，旧条目折进 (task, node) 单例 artifact。

契约：
1) 追加只读写行内尾部；尾部超阈值时把旧条目折进前缀 artifact，行内留 `output_ref` 与
   `output_prefix_count`。要全量条目的读点走 `resolve_node_output_entries`，逐条相等。
2) 旧轮思考全文跟着条目一起留在 artifact 里（不删数据），`resolve_node_output_reasoning`
   能把已折叠条目的思考取回来。
3) 历史行与短行（ref 为空）按行内读，不引入第二次读盘；尾部扫不到时读点回落到解析口。
4) 终态清理必须保留 `node_output_entries`：行内已不再存全量条目，删了就等于删掉历史轮。
"""

from __future__ import annotations

from pathlib import Path

from g3ku.content import ContentNavigationService
from main.models import NodeRecord, TaskRecord, TokenUsageSummary
from main.monitoring.file_store import TaskFileStore
from main.monitoring.log_service import TaskLogService
from main.service.runtime_service import MainRuntimeService
from main.storage.artifact_store import TaskArtifactStore
from main.storage.sqlite_store import SQLiteTaskStore

TASK_ID = 'task:nodeoutput'
NODE_ID = 'node:1'


def _services(tmp_path: Path) -> tuple[SQLiteTaskStore, TaskLogService, TaskArtifactStore]:
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(TaskRecord(
        task_id=TASK_ID, session_id='web:shared', title='demo', user_request='demo',
        status='in_progress', root_node_id=NODE_ID, max_depth=1,
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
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
        created_at='2026-10-02T10:00:00+08:00', updated_at='2026-10-02T10:00:00+08:00',
        token_usage=TokenUsageSummary(tracked=True),
    ))
    return store, log_service, artifact_store


def _append(log_service: TaskLogService, index: int, *, content: str | None = None, reasoning: str | None = None) -> None:
    log_service.append_node_output(
        TASK_ID,
        NODE_ID,
        content=f'第{index}拍' if content is None else content,
        tool_calls=[{'id': f'call:{index}', 'name': 'exec', 'arguments': {'command': f'echo {index}'}}],
        reasoning_content=f'思考{index}' if reasoning is None else reasoning,
    )


class _Artifact:
    def __init__(self, kind: str, title: str) -> None:
        self.kind = kind
        self.title = title


def test_long_output_folds_the_prefix_and_resolves_entry_by_entry(tmp_path: Path) -> None:
    store, log_service, artifact_store = _services(tmp_path)

    for index in range(1, 142):
        _append(log_service, index)
    log_service.flush_node_output_fold()

    node = store.get_node(NODE_ID)
    assert str(node.output_ref or '').strip(), '前缀应折进单例 artifact'
    assert int(node.output_prefix_count or 0) > 0
    assert len(list(node.output or [])) <= log_service._OUTPUT_TAIL_MAX_ENTRIES  # noqa: SLF001

    entries = log_service.resolve_node_output_entries(node)
    assert [int(entry.seq) for entry in entries] == list(range(1, 142))
    assert [str(entry.content) for entry in entries] == [f'第{index}拍' for index in range(1, 142)]

    prefixes = [record for record in artifact_store.list_artifacts(TASK_ID) if str(record.kind) == 'node_output_entries']
    assert len(prefixes) == 1, '前缀必须单例，不按折叠次数堆积'


def test_folded_entries_keep_their_reasoning_for_read_back(tmp_path: Path) -> None:
    store, log_service, _artifacts = _services(tmp_path)

    for index in range(1, 142):
        _append(log_service, index)
    log_service.flush_node_output_fold()

    node = store.get_node(NODE_ID)
    folded_seq = 1
    assert int(getattr(node.output[0], 'seq', 0)) > folded_seq, '最早的条目应已折进前缀'
    assert log_service.resolve_node_output_reasoning(node, folded_seq) == '思考1'
    assert log_service.resolve_node_output_reasoning(node, 141) == '思考141'
    assert log_service.resolve_node_output_reasoning(node, 999) == ''


def test_folded_entries_lose_inline_arguments_but_keep_headers(tmp_path: Path) -> None:
    store, log_service, _artifacts = _services(tmp_path)

    for index in range(1, 142):
        _append(log_service, index)
    log_service.flush_node_output_fold()

    entries = log_service.resolve_node_output_entries(store.get_node(NODE_ID))
    assert entries[0].tool_calls[0].get('name') == 'exec'
    assert 'arguments' not in entries[0].tool_calls[0], '折进前缀的旧条目只留抬头'
    assert entries[-1].tool_calls[0].get('arguments'), '在飞这一拍的入参必须留在行内'


def test_seq_stays_continuous_after_a_fold(tmp_path: Path) -> None:
    store, log_service, _artifacts = _services(tmp_path)

    for index in range(1, 142):
        _append(log_service, index)
    log_service.flush_node_output_fold()
    _append(log_service, 142)
    log_service.flush_node_output_fold()

    entries = log_service.resolve_node_output_entries(store.get_node(NODE_ID))
    assert [int(entry.seq) for entry in entries] == list(range(1, 143))


def test_legacy_row_without_a_ref_reads_inline(tmp_path: Path) -> None:
    """历史行（ref 为空、条目全在行内）原样读出——这是「不批量迁移」的前提。"""
    store, log_service, _artifacts = _services(tmp_path)
    for index in range(1, 4):
        _append(log_service, index)

    node = store.get_node(NODE_ID)
    assert not str(node.output_ref or '').strip()
    assert [str(entry.content) for entry in log_service.resolve_node_output_entries(node)] == ['第1拍', '第2拍', '第3拍']


def test_tail_scan_falls_back_to_the_prefix(tmp_path: Path) -> None:
    """尾部条目正文全空时，进展文案与 output 正文必须回落到前缀，不能读成空。"""
    store, log_service, _artifacts = _services(tmp_path)
    for index in range(1, 61):
        _append(log_service, index, content=f'第{index}拍')
    for index in range(61, 142):
        _append(log_service, index, content='')
    log_service.flush_node_output_fold()

    node = store.get_node(NODE_ID)
    assert str(node.output_ref or '').strip()
    assert all(not str(entry.content or '').strip() for entry in list(node.output or []))
    assert log_service._node_latest_progress_text(node) == '第60拍'  # noqa: SLF001
    assert log_service.node_output_text(node) == '第60拍'


def test_progress_text_fallback_is_reused_until_the_prefix_is_rewritten(tmp_path: Path) -> None:
    """回落要读整份前缀 artifact，而这一行每拍投影同步都要算：前缀不变只读一次。

    前缀是 (task, node) 的单例 artifact，重写不换 ref 只换内容，所以作废必须挂在
    重写上，不能拿 ref 当键——否则重写后会一直读旧文案。
    """
    store, log_service, _artifacts = _services(tmp_path)
    for index in range(1, 61):
        _append(log_service, index, content=f'第{index}拍')
    for index in range(61, 142):
        _append(log_service, index, content='')
    log_service.flush_node_output_fold()

    node = store.get_node(NODE_ID)
    assert str(node.output_ref or '').strip()
    log_service._prefix_progress_text_cache.clear()  # noqa: SLF001
    assert log_service._node_latest_progress_text(node) == '第60拍'  # noqa: SLF001

    reads: list[str] = []
    original = log_service.resolve_node_output_entries

    def _counting(target):
        reads.append(str(getattr(target, 'output_ref', '') or '').strip())
        return original(target)

    log_service.resolve_node_output_entries = _counting  # type: ignore[method-assign]
    for _ in range(3):
        assert log_service._node_latest_progress_text(node) == '第60拍'  # noqa: SLF001
    assert reads == [], '前缀没变就不该重读整份前缀'

    first_entry = log_service.resolve_node_output_entries(node)[:1]
    assert log_service._externalize_output_prefix(TASK_ID, NODE_ID, first_entry)  # noqa: SLF001
    reads.clear()
    assert log_service._node_latest_progress_text(node) == '第1拍'  # noqa: SLF001
    assert len(reads) == 1, '前缀重写过就必须重算'
    reads.clear()
    assert log_service._node_latest_progress_text(node) == '第1拍'  # noqa: SLF001
    assert reads == [], '重算过之后又不该再读'


def test_projection_trace_still_sees_every_turn(tmp_path: Path) -> None:
    store, log_service, _artifacts = _services(tmp_path)
    for index in range(1, 142):
        _append(log_service, index)
    log_service.flush_node_output_fold()

    trace = log_service._projection_execution_trace(store.get_node(NODE_ID))  # noqa: SLF001
    assert [int(turn.get('seq') or 0) for turn in list(trace.get('turns') or [])] == list(range(1, 142))


def test_terminal_cleanup_keeps_node_output_entries_artifacts() -> None:
    service = object.__new__(MainRuntimeService)
    keep = MainRuntimeService._terminal_artifact_keep_policy

    assert keep(service, None, _Artifact('node_output_entries', 'node-output-entries:node:1')) is True
    assert keep(service, None, _Artifact('node_result_payload', 'payload')) is False


def test_fold_keeps_history_when_the_prefix_cannot_be_read(tmp_path: Path) -> None:
    """前缀 ref 在场却读不出来时，这一拍不折——重写会把已折走的历史整段丢掉。"""
    store, log_service, _artifacts = _services(tmp_path)
    for index in range(1, 142):
        _append(log_service, index)
    log_service.flush_node_output_fold()

    node = store.get_node(NODE_ID)
    ref_before = str(node.output_ref or '').strip()
    count_before = int(node.output_prefix_count or 0)
    assert ref_before and count_before

    content_store = log_service._content_store  # noqa: SLF001
    original_resolve = content_store._resolve

    def _broken_resolve(*, ref=None, path=None, **kwargs):
        if str(ref or '') == ref_before:
            raise FileNotFoundError('prefix artifact gone')
        return original_resolve(ref=ref, path=path, **kwargs)

    content_store._resolve = _broken_resolve
    try:
        for index in range(142, 300):
            _append(log_service, index)
        log_service.flush_node_output_fold()
    finally:
        content_store._resolve = original_resolve

    node = store.get_node(NODE_ID)
    assert str(node.output_ref or '').strip() == ref_before, '前缀读不出来时不得重写'
    assert int(node.output_prefix_count or 0) == count_before
    assert len(list(node.output or [])) > log_service._OUTPUT_TAIL_KEEP_ENTRIES  # noqa: SLF001

    # 恢复可读后再折：全量条目一条不少。
    for index in range(300, 340):
        _append(log_service, index)
    log_service.flush_node_output_fold()
    entries = log_service.resolve_node_output_entries(store.get_node(NODE_ID))
    assert [int(entry.seq) for entry in entries] == list(range(1, 340))


def test_fold_refuses_when_the_count_claims_folded_entries_but_no_ref(tmp_path: Path) -> None:
    """计数声称折过却没有 ref：已折走的那段无处可读，同样不得开折。"""
    store, log_service, _artifacts = _services(tmp_path)
    for index in range(1, 101):
        _append(log_service, index)
    assert not str(store.get_node(NODE_ID).output_ref or '').strip()

    store.update_node(NODE_ID, lambda record: record.model_copy(update={'output_prefix_count': 5000}))
    for index in range(101, 260):
        _append(log_service, index)
    log_service.flush_node_output_fold()

    node = store.get_node(NODE_ID)
    assert not str(node.output_ref or '').strip()
    assert int(node.output_prefix_count or 0) == 5000
    assert len(list(node.output or [])) == 259


def test_appends_landing_during_a_background_fold_are_neither_lost_nor_duplicated(tmp_path: Path) -> None:
    """折叠在后台跑：作业写前缀 artifact 的窗口里又追加了几拍，全量仍逐条对齐。"""
    store, log_service, _artifacts = _services(tmp_path)
    for index in range(1, 142):
        _append(log_service, index)
    log_service.flush_node_output_fold()  # 第一折先落定，下面这一折才由桩件接住

    content_store = log_service._content_store  # noqa: SLF001
    original = content_store.maybe_externalize_text
    appended = False

    def _slow(value, **kwargs):
        nonlocal appended
        if not appended:
            appended = True
            for index in range(242, 250):
                _append(log_service, index)
        return original(value, **kwargs)

    content_store.maybe_externalize_text = _slow
    try:
        for index in range(142, 242):
            _append(log_service, index)
        log_service.flush_node_output_fold()
    finally:
        content_store.maybe_externalize_text = original
    log_service.flush_node_output_fold()

    node = store.get_node(NODE_ID)
    assert str(node.output_ref or '').strip()
    entries = log_service.resolve_node_output_entries(node)
    # 后台作业与主循环并发，追加落在哪一拍的 seq 上不固定；但一条都不能少、不能重。
    assert [int(entry.seq) for entry in entries] == list(range(1, 250))
    assert sorted(str(entry.content) for entry in entries) == sorted(f'第{index}拍' for index in range(1, 250))
