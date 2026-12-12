"""P-A：整份轨迹 artifact 只在"会被读"或"不再变"时存在，追加不再抢跑。

不变量：`task_execution_trace` 是 (task,node) 单例，旧写法每次可见输出都把整份重写一遍
（实盘 1,012 份里 702 份 >256 KB、均值 721.7 KB；墙钟里 gzip 的 `_write_raw` 是最大叶帧 1.84 s），
而读方用的是行内 `execution_trace_summary`。读侧本来就有按需重建那条路
（`query_service.py:726-737` 与 `_resolve_execution_trace` 的 fallback）。

关键不是"少写一次盘"，而是**外置与 ref 必须一起处理**：只关外置、留着旧 ref，
`full` 详情会照旧 ref 读到过期轨迹。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from main.models import NodeRecord
from main.protocol import now_iso
from main.service.runtime_service import MainRuntimeService

_FAT = 'y' * 40_000


class _StubChatBackend:
    async def complete(self, *args, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError('chat backend must not be called in this test')


def _service(tmp_path: Path) -> MainRuntimeService:
    return MainRuntimeService(
        chat_backend=_StubChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode='web',
    )


async def _boot(tmp_path: Path):
    service = _service(tmp_path)
    service.store.upsert_worker_status(
        worker_id='worker:test',
        role='task_worker',
        status='running',
        updated_at=now_iso(),
        payload={'execution_mode': 'worker', 'active_task_count': 0},
    )
    record = await service.create_task('轨迹外置', session_id='web:shared')
    _drain(service)
    return service, record


def _drain(service: MainRuntimeService) -> None:
    assert service.log_service.flush_execution_trace_externalize(30.0), '后台轨迹作业没有排空'


def _trace_rows(service: MainRuntimeService, node_id: str) -> list[tuple]:
    return list(
        service.store._fetchall(  # noqa: SLF001 - 只读账本
            "SELECT artifact_id, json_extract(payload_json,'$.kind') kind "
            "FROM artifacts WHERE node_id = ? AND json_extract(payload_json,'$.kind')='task_execution_trace'",
            (node_id,),
        )
    )


def _detail_ref(service: MainRuntimeService, task_id: str, node_id: str) -> str:
    record = service.store.get_task_node_detail(node_id)
    assert record is not None
    return str(record.execution_trace_ref or '').strip()


def _trace_artifact(service: MainRuntimeService, task_id: str, node_id: str):
    for artifact in service.store.list_artifacts_for_node(task_id, node_id):
        if str(getattr(artifact, 'kind', '') or '').strip() == 'task_execution_trace':
            return artifact
    return None


@pytest.mark.asyncio
async def test_append_invalidates_ref_and_writes_no_trace_artifact(tmp_path: Path):
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    # 建任务时那份照旧存在（今天连空轨迹都会落一份，最小 577 B），本刀管的是"追加不再重写它"。
    before = len(_trace_rows(service, node_id))

    for index in range(3):
        service.log_service.append_node_output(
            record.task_id,
            node_id,
            content=f'第{index}拍输出 ' + _FAT,
            tool_calls=[{'id': f'call:{index}', 'name': 'exec', 'arguments': {'command': f'echo {index}'}}],
        )

    assert _detail_ref(service, record.task_id, node_id) == ''
    assert len(_trace_rows(service, node_id)) == before


@pytest.mark.asyncio
async def test_status_transition_defers_the_trace_and_then_produces_one_artifact(tmp_path: Path):
    """状态转换这一刀不再在调用线程上落盘：行内 ref 先作废，后台作业写回。"""
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    service.log_service.append_node_output(record.task_id, node_id, content='一拍', tool_calls=[])

    service.log_service.update_node_status(record.task_id, node_id, status='success', final_output='干完了')
    assert _detail_ref(service, record.task_id, node_id) == '', '外置落盘不得占住调用线程'

    _drain(service)
    ref = _detail_ref(service, record.task_id, node_id)
    assert ref.startswith('artifact:'), '后台落盘完成后必须回写真快照'
    assert len(_trace_rows(service, node_id)) == 1


@pytest.mark.asyncio
async def test_background_failure_leaves_the_ref_empty_and_full_detail_rebuilds(tmp_path: Path):
    """后台落盘失败时 ref 保持空：`full` 详情按需重建，读到的仍是当前内容。"""
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    service.log_service.append_node_output(
        record.task_id,
        node_id,
        content='一拍',
        tool_calls=[{'id': 'call:fail', 'name': 'exec', 'arguments': {'command': 'echo fail'}}],
    )
    service.log_service._externalize_execution_trace_locked = lambda node, trace: ''  # noqa: SLF001

    service.log_service.update_node_status(record.task_id, node_id, status='success', final_output='干完了')
    _drain(service)

    assert _detail_ref(service, record.task_id, node_id) == ''
    payload = service.get_node_detail_payload(record.task_id, node_id, detail_level='full')
    assert payload is not None
    steps = list((payload['item'].get('execution_trace') or {}).get('tool_steps') or [])
    assert [item.get('tool_call_id') for item in steps] == ['call:fail']


@pytest.mark.asyncio
async def test_input_change_during_the_job_never_lands_a_stale_ref(tmp_path: Path):
    """作业在途时输入又变了：那一版轨迹必须被丢弃，回写的只能是最新输入的那一份。"""
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    service.log_service.append_node_output(record.task_id, node_id, content='第一拍', tool_calls=[])

    original = service.log_service._externalize_execution_trace  # noqa: SLF001
    calls = {'count': 0}

    def _hooked(node, execution_trace):
        calls['count'] += 1
        if calls['count'] == 1:
            service.log_service.append_node_output(record.task_id, node_id, content='作业在途新增的一拍', tool_calls=[])
        return original(node, execution_trace)

    service.log_service._externalize_execution_trace = _hooked  # noqa: SLF001
    service.log_service.update_node_status(record.task_id, node_id, status='in_progress')
    _drain(service)

    ref = _detail_ref(service, record.task_id, node_id)
    assert ref.startswith('artifact:')
    assert '作业在途新增的一拍' in service.log_service.resolve_content_ref(ref)


@pytest.mark.asyncio
async def test_full_detail_still_returns_trace_without_a_ref(tmp_path: Path):
    """ref 作废不等于读不到：`full` 必须走按需重建，读到的是当前内容。"""
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    service.log_service.append_node_output(
        record.task_id,
        node_id,
        content='在飞的一拍',
        tool_calls=[{'id': 'call:live', 'name': 'exec', 'arguments': {'command': 'echo live'}}],
    )
    assert _detail_ref(service, record.task_id, node_id) == ''

    payload = service.get_node_detail_payload(record.task_id, node_id, detail_level='full')
    assert payload is not None
    trace = payload['item'].get('execution_trace') or {}
    steps = list(trace.get('tool_steps') or [])
    assert [item.get('tool_call_id') for item in steps] == ['call:live']
    assert 'echo live' in str(steps[0].get('arguments_text') or '')


@pytest.mark.asyncio
async def test_later_in_flight_round_invalidates_a_ref_written_by_a_state_change(tmp_path: Path):
    """反"说谎"那条：状态转换写过真快照之后，节点又跑了一拍 ⇒ 那份 artifact 已经过期，
    行内 ref 必须再次作废，否则 `full` 详情会永远读到旧轨迹。
    """
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    service.log_service.append_node_output(record.task_id, node_id, content='第一拍', tool_calls=[])
    service.log_service.update_node_status(record.task_id, node_id, status='in_progress')
    _drain(service)
    assert _detail_ref(service, record.task_id, node_id).startswith('artifact:')

    service.log_service.append_node_output(record.task_id, node_id, content='第二拍', tool_calls=[])
    assert _detail_ref(service, record.task_id, node_id) == ''

    # 工具结果批量那条在飞车道同理（实盘就是它先把作废覆盖掉的）。
    service.log_service.update_node_status(record.task_id, node_id, status='in_progress')
    _drain(service)
    assert _detail_ref(service, record.task_id, node_id).startswith('artifact:')
    service.log_service.record_tool_result_batch(
        task_id=record.task_id,
        node_id=node_id,
        response_tool_calls=[SimpleNamespace(id='call:batch', name='exec', arguments={'command': 'pwd'})],
        results=[{'live_state': {'tool_call_id': 'call:batch', 'status': 'success'},
                  'tool_message': {'tool_call_id': 'call:batch', 'name': 'exec', 'content': '/tmp'}}],
    )
    assert _detail_ref(service, record.task_id, node_id) == ''


@pytest.mark.asyncio
async def test_pause_state_keeps_the_existing_trace_ref(tmp_path: Path):
    """暂停位不在轨迹输入里：暂停不得重算、也不得重写整份轨迹。"""
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    service.log_service.append_node_output(record.task_id, node_id, content='一拍', tool_calls=[])
    service.log_service.update_node_status(record.task_id, node_id, status='in_progress')
    _drain(service)
    ref = _detail_ref(service, record.task_id, node_id)
    assert ref.startswith('artifact:')
    before = _trace_artifact(service, record.task_id, node_id)
    assert before is not None

    service.log_service.set_node_pause_state(record.task_id, node_id, is_paused=True, pause_reason='manual')
    _drain(service)

    after = _trace_artifact(service, record.task_id, node_id)
    assert _detail_ref(service, record.task_id, node_id) == ref
    assert str(after.path) == str(before.path)
    assert str(after.created_at) == str(before.created_at)


@pytest.mark.asyncio
async def test_child_creation_keeps_the_parent_trace_ref(tmp_path: Path):
    """父节点新增子节点不改它的轨迹输入：父的 ref 与已落盘轨迹都不动。"""
    service, record = await _boot(tmp_path)
    parent_id = record.root_node_id
    service.log_service.append_node_output(record.task_id, parent_id, content='一拍', tool_calls=[])
    service.log_service.update_node_status(record.task_id, parent_id, status='in_progress')
    _drain(service)
    ref = _detail_ref(service, record.task_id, parent_id)
    assert ref.startswith('artifact:')
    before = _trace_artifact(service, record.task_id, parent_id)
    assert before is not None

    service.log_service.create_node(
        record.task_id,
        NodeRecord(
            node_id='node:child',
            task_id=record.task_id,
            parent_node_id=parent_id,
            root_node_id=parent_id,
            depth=1,
            goal='child',
            prompt='p',
            created_at=now_iso(),
            updated_at=now_iso(),
        ),
    )

    after = _trace_artifact(service, record.task_id, parent_id)
    assert _detail_ref(service, record.task_id, parent_id) == ref
    assert str(after.path) == str(before.path)
    assert str(after.created_at) == str(before.created_at)


@pytest.mark.asyncio
async def test_summary_detail_keeps_inline_summary_after_append(tmp_path: Path):
    """界面读的是行内摘要：作废 ref 不能把它一起弄没。"""
    service, record = await _boot(tmp_path)
    node_id = record.root_node_id
    service.log_service.append_node_output(
        record.task_id,
        node_id,
        content='带工具的一拍',
        tool_calls=[{'id': 'call:sum', 'name': 'exec', 'arguments': {'command': 'ls'}}],
    )
    payload = service.get_node_detail_payload(record.task_id, node_id, detail_level='summary')
    assert payload is not None
    assert 'execution_trace_summary' in payload['item']
    assert 'execution_trace' not in payload['item']
