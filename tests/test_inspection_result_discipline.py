"""结果须经检验：中途汇报的临时提示 + 有检验节点的执行节点提交强调。

两条措施各自覆盖三处：
* 投递侧把「发送方自带检验节点」写成运行时标记（模型传不了）；
* 渲染侧按标记给收件人补一句临时提示，正文与 fingerprint 一字不动；
* 提示词侧给有检验节点的执行节点加常驻强调：结果必须走 `submit_final_result`。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.heartbeat.frontdoor_message_scanner import FrontdoorMessageScanner
from g3ku.heartbeat.prompt_lane import _frontdoor_node_message_lines
from main.models import ExecutionPolicyState, NodeRecord, SpawnChildSpec, TaskRecord
from main.runtime.node_message_text import (
    SOURCE_AWAITS_INSPECTION_TAIL,
    notification_source_awaits_inspection,
    render_node_message_text,
)
from main.service.runtime_service import MainRuntimeService

STAMP = '2026-12-04T00:00:00+08:00'


class _DummyChatBackend:
    async def chat(self, **kwargs):
        raise AssertionError(f'chat backend must not run in these tests: {kwargs!r}')


async def _noop_enqueue_task(_task_id: str) -> None:
    return None


def _service(tmp_path: Path) -> MainRuntimeService:
    service = MainRuntimeService(
        chat_backend=_DummyChatBackend(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode='embedded',
    )
    service.global_scheduler.enqueue_task = _noop_enqueue_task
    return service


def _spec(**overrides) -> SpawnChildSpec:
    payload = {
        'goal': 'g',
        'prompt': 'p',
        'execution_policy': ExecutionPolicyState(mode='focus'),
    }
    payload.update(overrides)
    return SpawnChildSpec(**payload)


def _seed_task(service: MainRuntimeService, *, with_final_acceptance: bool = True) -> TaskRecord:
    task = TaskRecord(
        task_id='task:inspection',
        title='t',
        user_request='u',
        root_node_id='node:root',
        created_at=STAMP,
        updated_at=STAMP,
        metadata={
            'execution_policy': {'mode': 'focus'},
            **(
                {
                    'final_acceptance': {
                        'required': True,
                        'prompt': 'criteria',
                        'node_id': 'node:accept',
                        'status': 'pending',
                    }
                }
                if with_final_acceptance
                else {}
            ),
        },
    )
    root = NodeRecord(
        node_id='node:root',
        task_id=task.task_id,
        parent_node_id=None,
        root_node_id='node:root',
        depth=0,
        node_kind='execution',
        goal='root',
        prompt='p',
        created_at=STAMP,
        updated_at=STAMP,
        metadata={'execution_policy': {'mode': 'focus'}},
    )
    service.store.upsert_task(task)
    service.store.upsert_node(root)
    if with_final_acceptance:
        acceptance = NodeRecord(
            node_id='node:accept',
            task_id=task.task_id,
            parent_node_id=root.node_id,
            root_node_id=root.node_id,
            depth=1,
            node_kind='acceptance',
            goal='accept:root',
            prompt='criteria',
            created_at=STAMP,
            updated_at=STAMP,
            metadata={'accepted_node_id': root.node_id, 'final_acceptance': True},
        )
        service.store.upsert_node(acceptance)
    return service.store.get_task(task.task_id) or task


def _child(service: MainRuntimeService, task: TaskRecord, *, acceptance: bool):
    root = service.store.get_node('node:root')
    child = service.node_runner._create_execution_child(task=task, parent=root, spec=_spec())
    if acceptance:
        service.node_runner.create_acceptance_node(
            task=task,
            accepted_node=child,
            goal=f'accept:{child.goal}',
            acceptance_prompt='criteria',
            parent_node_id=child.node_id,
        )
    return service.store.get_node(child.node_id)


# --------------------------------------------------------------------------
# 渲染侧：未检验汇报的临时提示
# --------------------------------------------------------------------------


def test_render_appends_unverified_tail_only_when_marked() -> None:
    plain = render_node_message_text(kind='child_progress', source_node_id='node:c', message='done')
    marked = render_node_message_text(
        kind='child_progress',
        source_node_id='node:c',
        message='done',
        source_awaits_inspection=True,
    )

    assert SOURCE_AWAITS_INSPECTION_TAIL not in plain
    assert marked == f'{plain}\n{SOURCE_AWAITS_INSPECTION_TAIL}'


def test_unverified_tail_coexists_with_reply_lane_tail() -> None:
    rendered = render_node_message_text(
        kind='frontdoor_notice',
        source_node_id='node:c',
        message='progress?',
        expects_reply=True,
        source_awaits_inspection=True,
    )

    assert 'expects an answer on the message lane' in rendered
    assert SOURCE_AWAITS_INSPECTION_TAIL in rendered


def test_notification_marker_reads_payload_only() -> None:
    assert notification_source_awaits_inspection({'payload': {'source_awaits_inspection': True}}) is True
    assert notification_source_awaits_inspection({'payload': {}}) is False
    assert notification_source_awaits_inspection({'payload': None}) is False
    assert notification_source_awaits_inspection(SimpleNamespace(payload={'source_awaits_inspection': True})) is True
    assert notification_source_awaits_inspection(SimpleNamespace()) is False
    # 正文里出现同样的字样不算——判定只读 payload，不做散文匹配。
    assert notification_source_awaits_inspection(
        {'payload': {}, 'message': SOURCE_AWAITS_INSPECTION_TAIL}
    ) is False


def test_frontdoor_event_line_carries_interim_warning() -> None:
    event = {
        'task_id': 'task:9c0662788b7f',
        'task_title': '横向实测',
        'source_node_id': 'node:7d73f3fb3307',
        'source_goal': '横向实测',
        'content': '一页结论',
        'source_awaits_inspection': True,
    }
    lines = _frontdoor_node_message_lines(
        event,
        [],
        output_inline_limit=4000,
        externalizer=None,
    )

    joined = '\n'.join(lines)
    assert 'Not verified yet' in joined
    assert 'only the task terminal event means the task is done' in joined

    event.pop('source_awaits_inspection')
    without = '\n'.join(
        _frontdoor_node_message_lines(event, [], output_inline_limit=4000, externalizer=None)
    )
    assert 'Not verified yet' not in without


# --------------------------------------------------------------------------
# 投递侧：运行时标记
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_frontdoor_delivery_stamps_marker_for_node_with_acceptance(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = _seed_task(service)

    receipt = await service.deliver_frontdoor_message(
        task_id=task.task_id,
        source_node_id='node:root',
        content='一页结论',
    )

    assert receipt['status'] == 'delivered'
    row = service.store.list_frontdoor_node_messages(task.session_id, status='pending')[0]
    assert row.payload.get('source_awaits_inspection') is True
    assert row.content == '一页结论'


@pytest.mark.asyncio
async def test_frontdoor_delivery_has_no_marker_without_acceptance(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = _seed_task(service, with_final_acceptance=False)

    await service.deliver_frontdoor_message(
        task_id=task.task_id,
        source_node_id='node:root',
        content='进度',
    )

    row = service.store.list_frontdoor_node_messages(task.session_id, status='pending')[0]
    assert 'source_awaits_inspection' not in row.payload


@pytest.mark.asyncio
async def test_node_delivery_stamps_marker_for_unverified_child_report(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = _seed_task(service)
    inspected = _child(service, task, acceptance=True)
    bare = _child(service, task, acceptance=False)

    receipt = await service.deliver_node_message(
        task_id=task.task_id,
        target_node_id='node:root',
        message='阶段结论',
        origin='node',
        relation='child',
        source_node_id=inspected.node_id,
    )
    assert receipt['status'] == 'delivered'
    notified = service.store.list_task_node_notifications(task.task_id, 'node:root')
    assert [item.payload.get('source_awaits_inspection') for item in notified] == [True]

    await service.deliver_node_message(
        task_id=task.task_id,
        target_node_id='node:root',
        message='阶段结论二',
        origin='node',
        relation='child',
        source_node_id=bare.node_id,
    )
    # 信箱按新到旧返回，按正文取标记，不依赖顺序。
    markers = {
        item.message: bool(item.payload.get('source_awaits_inspection'))
        for item in service.store.list_task_node_notifications(task.task_id, 'node:root')
    }
    assert markers == {'阶段结论': True, '阶段结论二': False}


@pytest.mark.asyncio
async def test_system_generated_message_is_never_marked(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = _seed_task(service)

    await service.deliver_node_message(
        task_id=task.task_id,
        target_node_id='node:root',
        message='pass',
        origin='node',
        relation='child',
        system_kind='acceptance_verdict',
        source_node_id='node:accept',
        verdict='pass',
        wake=False,
    )

    notified = service.store.list_task_node_notifications(task.task_id, 'node:root')
    assert 'source_awaits_inspection' not in notified[-1].payload


@pytest.mark.asyncio
async def test_marker_survives_the_scanner_into_the_session_bundle(tmp_path: Path) -> None:
    """投递 → 扫描器 → 事件 payload → 会话事件束这一整条链上的标记不丢、不失真。"""
    service = _service(tmp_path)
    task = _seed_task(service)
    await service.deliver_frontdoor_message(
        task_id=task.task_id,
        source_node_id='node:root',
        content='一页结论',
    )
    captured: list[tuple[str, dict]] = []

    class _Heartbeat:
        def enqueue_frontdoor_node_message_payload(self, session_id, payload):
            captured.append((session_id, payload))
            return True

    scanner = FrontdoorMessageScanner(
        main_task_service=service,
        heartbeat=_Heartbeat(),
        interval_seconds=60,
    )
    assert await scanner.scan_once() == 1

    _, event = captured[0]
    assert event['source_awaits_inspection'] is True
    lines = _frontdoor_node_message_lines(
        {**event, 'task_title': '横向实测', 'source_goal': '横向实测'},
        [],
        output_inline_limit=4000,
        externalizer=None,
    )
    assert 'Not verified yet' in '\n'.join(lines)


# --------------------------------------------------------------------------
# 提示词侧：提交强调
# --------------------------------------------------------------------------


def test_execution_node_with_acceptance_gets_submit_emphasis(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _seed_task(service)

    prompt = service.node_runner._build_system_prompt(node=service.store.get_node('node:root'))

    assert '结果须经检验' in prompt
    assert 'submit_final_result' in prompt
    assert '不得用中途消息提前宣告' in prompt


def test_execution_node_without_acceptance_gets_no_emphasis(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = _seed_task(service)
    bare = _child(service, task, acceptance=False)

    prompt = service.node_runner._build_system_prompt(node=bare)

    assert '结果须经检验' not in prompt


def test_inspected_execution_child_gets_submit_emphasis(tmp_path: Path) -> None:
    service = _service(tmp_path)
    task = _seed_task(service, with_final_acceptance=False)
    inspected = _child(service, task, acceptance=True)

    prompt = service.node_runner._build_system_prompt(node=inspected)

    assert '结果须经检验' in prompt


def test_acceptance_node_itself_gets_no_emphasis(tmp_path: Path) -> None:
    service = _service(tmp_path)
    _seed_task(service)

    prompt = service.node_runner._build_system_prompt(node=service.store.get_node('node:accept'))

    assert '结果须经检验' not in prompt
