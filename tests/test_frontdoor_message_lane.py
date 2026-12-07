"""Frontdoor inbox lane: any execution node may post, only execution nodes receive, scanner wakes the session."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from g3ku.heartbeat.frontdoor_message_scanner import FrontdoorMessageScanner
from main.models import NodeRecord, TaskRecord
from main.service.runtime_service import MainRuntimeService

TASK = 'task:frontdoor'
ROOT = 'node:root'
CHILD = 'node:child'
VERIFIER = 'node:verifier'
SESSION = 'web:frontdoor'
STAMP = '2026-10-25T00:00:00+08:00'


def _service(tmp_path: Path, *, execution_mode: str = 'web') -> MainRuntimeService:
    return MainRuntimeService(
        chat_backend=SimpleNamespace(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode=execution_mode,
    )


def _node(node_id, *, parent=None, depth=0, kind='execution', metadata=None):
    return NodeRecord(
        node_id=node_id,
        task_id=TASK,
        parent_node_id=parent,
        root_node_id=ROOT,
        depth=depth,
        node_kind=kind,
        goal=f'goal-{node_id}',
        prompt='p',
        created_at=STAMP,
        updated_at=STAMP,
        metadata=dict(metadata or {}),
    )


def _seed(service: MainRuntimeService, *, verifier_accepted=ROOT):
    service.store.upsert_task(
        TaskRecord(
            task_id=TASK,
            title='t',
            user_request='u',
            root_node_id=ROOT,
            session_id=SESSION,
            created_at=STAMP,
            updated_at=STAMP,
        )
    )
    service.store.upsert_node(_node(ROOT))
    service.store.upsert_node(_node(CHILD, parent=ROOT, depth=1))
    service.store.upsert_node(
        _node(
            VERIFIER,
            parent=ROOT,
            depth=1,
            kind='acceptance',
            metadata={'accepted_node_id': verifier_accepted},
        )
    )


@pytest.mark.asyncio
async def test_root_can_write_frontdoor_inbox(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    delivered = await service.deliver_frontdoor_message(
        task_id=TASK,
        source_node_id=ROOT,
        content='需要你确认一下',
        ref='artifact:1',
    )

    assert delivered['status'] == 'delivered'
    rows = service.list_frontdoor_node_messages(SESSION)
    assert len(rows) == 1
    assert rows[0].source_node_id == ROOT
    assert rows[0].content == '需要你确认一下'
    assert rows[0].status == 'pending'


@pytest.mark.asyncio
async def test_non_root_writes_frontdoor_inbox_under_its_own_id(tmp_path):
    """前门直接问子节点，子节点自己就能答，不必经父节点交到根节点转一道。"""
    service = _service(tmp_path)
    _seed(service)

    delivered = await service.deliver_frontdoor_message(
        task_id=TASK,
        source_node_id=CHILD,
        content='播放地址已拿到，只差渲染',
    )

    assert delivered['status'] == 'delivered'
    rows = service.list_frontdoor_node_messages(SESSION)
    assert [item.source_node_id for item in rows] == [CHILD]
    assert rows[0].content == '播放地址已拿到，只差渲染'


@pytest.mark.asyncio
async def test_acceptance_node_cannot_write_frontdoor_inbox(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    delivered = await service.deliver_frontdoor_message(
        task_id=TASK,
        source_node_id=VERIFIER,
        content='x',
    )
    assert delivered['status'] == 'rejected'
    assert delivered['reason'] == 'acceptance_node_not_messageable'


@pytest.mark.asyncio
async def test_frontdoor_question_carries_the_reply_lane_tail(tmp_path):
    from main.runtime.node_runner import _notification_rendered_text

    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    await service.deliver_frontdoor_node_message(session_id=SESSION, to=CHILD, content='现在卡在哪一步')
    row = service.store.list_task_node_notifications(TASK, CHILD)[-1]

    assert row.kind == 'frontdoor_notice'
    assert row.payload.get('expects_reply') is True
    text = _notification_rendered_text(row)
    assert 'send_message(to="frontdoor", content=...)' in text
    assert 'does not reach the front door' in text
    # 台账正文一个字不动：尾句只在注入渲染时补，fingerprint 与显示读的仍是原文。
    assert row.message == '现在卡在哪一步'
    # 来信盖上发信会话；同会话来信仍回 frontdoor，不挂跨会话那句。
    assert row.payload.get('source_session_key') == SESSION
    assert text.startswith(f'来自会话，ID是{service.session_short_id(SESSION)}，内容为：\n现在卡在哪一步')
    assert 'do not answer with to="frontdoor"' not in text


@pytest.mark.asyncio
async def test_runtime_frontdoor_lane_without_a_question_carries_no_tail(tmp_path):
    """waiter-gone 这类运行时模板走同一个 origin，但不要求回投，就不挂这句。"""
    from main.runtime.node_runner import _notification_rendered_text

    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    await service.deliver_node_message(
        task_id=TASK,
        target_node_id=CHILD,
        message='你上次停靠时在等：等素材齐\n节点已结束。',
        origin='frontdoor',
    )
    row = service.store.list_task_node_notifications(TASK, CHILD)[-1]

    assert row.payload == {}
    assert 'send_message(to="frontdoor"' not in _notification_rendered_text(row)


@pytest.mark.asyncio
async def test_frontdoor_can_message_execution_node_only(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    result = await service.deliver_frontdoor_node_message(
        session_id=SESSION,
        to=[CHILD, VERIFIER],
        content='请继续',
    )
    assert result['results'][0]['status'] == 'delivered'
    assert result['results'][1]['reason'] == 'acceptance_node_not_messageable'
    rows = service.store.list_task_node_notifications(TASK, CHILD)
    assert rows[-1].kind == 'frontdoor_notice'
    assert rows[-1].priority == 'high'


@pytest.mark.asyncio
async def test_frontdoor_accepts_bare_and_prefixed_node_ids_with_spacing(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    for index, target in enumerate(('child', 'node:child', ' node : child ', 'node：child')):
        result = await service.deliver_frontdoor_node_message(
            session_id=SESSION, to=target, content=f'keep going {index}'
        )
        receipt = result['results'][0]
        assert receipt['status'] == 'delivered'
        assert receipt['target_kind'] == 'node'
        assert receipt['resolved_node_id'] == CHILD


@pytest.mark.asyncio
async def test_task_id_target_delivers_to_root_with_relay_notice(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    result = await service.deliver_frontdoor_node_message(
        session_id=SESSION, to=' task： frontdoor ', content='new constraint'
    )
    receipt = result['results'][0]
    assert receipt['status'] == 'delivered'
    assert receipt['target_kind'] == 'task'
    assert receipt['resolved_node_id'] == ROOT
    assert 'root' in receipt['notice'].lower()
    assert service.store.list_task_node_notifications(TASK, ROOT)[-1].message == 'new constraint'


@pytest.mark.asyncio
async def test_bare_task_id_is_tried_after_nodes(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    result = await service.deliver_frontdoor_node_message(
        session_id=SESSION, to='frontdoor', content='bare task id'
    )
    receipt = result['results'][0]
    assert receipt['status'] == 'delivered'
    assert receipt['target_kind'] == 'task'
    assert receipt['resolved_node_id'] == ROOT


@pytest.mark.asyncio
async def test_task_target_is_not_blocked_by_session(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    result = await service.deliver_frontdoor_node_message(
        session_id='web:other', to='task:frontdoor', content='cross-session task mail'
    )
    receipt = result['results'][0]
    assert receipt['status'] == 'delivered'
    assert receipt['target_kind'] == 'task'
    assert receipt['resolved_node_id'] == ROOT


@pytest.mark.asyncio
async def test_unknown_target_returns_reason_and_bounded_legal_targets(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    result = await service.deliver_frontdoor_node_message(
        session_id=SESSION, to='node:missing', content='x'
    )
    receipt = result['results'][0]
    assert receipt['reason'] == 'target_not_in_task'
    assert ROOT in result['legal_targets']
    assert CHILD in result['legal_targets']
    assert VERIFIER not in result['legal_targets']
    assert result['legal_targets_truncated'] is False


@pytest.mark.asyncio
async def test_unparsed_list_shape_keeps_the_shape_arm(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)

    result = await service.deliver_frontdoor_node_message(
        session_id=SESSION, to='["node:root"', content='x'
    )
    receipt = result['results'][0]
    assert receipt['reason'] == 'target_list_unparsed'
    assert 'JSON list of node ids' in receipt['hint']
    assert ROOT in result['legal_targets']


@pytest.mark.asyncio
async def test_frontdoor_delivers_under_acceptance_but_rejects_wrong_session(tmp_path):
    service = _service(tmp_path, execution_mode='worker')
    _seed(service)
    wrong = await service.deliver_frontdoor_node_message(
        session_id='web:other', to=CHILD, content='x'
    )
    assert wrong['results'][0]['reason'] == 'not_session_task'

    child = service.store.get_node(CHILD)
    service.store.upsert_node(
        child.model_copy(
            update={
                'metadata': {
                    **dict(child.metadata or {}),
                    'acceptance_handshake': {'state': 'waiting_acceptance'},
                }
            }
        )
    )
    result = await service.deliver_frontdoor_node_message(
        session_id=SESSION, to=CHILD, content='x'
    )
    receipt = result['results'][0]
    assert receipt['status'] == 'delivered'
    assert receipt['target_state'] == 'waiting_acceptance'
    assert 'awaiting acceptance' in receipt['notice']
    rows = service.store.list_task_node_notifications(TASK, CHILD)
    assert rows[-1].message == 'x'


@pytest.mark.asyncio
async def test_scanner_enqueues_and_keeps_row_pending_until_injection(tmp_path):
    service = _service(tmp_path)
    _seed(service)
    await service.deliver_frontdoor_message(task_id=TASK, source_node_id=ROOT, content='hello')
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
    assert captured[0][0] == SESSION
    assert captured[0][1]['source_node_id'] == ROOT
    # 消费点是 heartbeat 的事件束注入，不是扫描器 enqueue；注入前消息保持 pending。
    rows = service.list_frontdoor_node_messages(SESSION)
    assert rows[0].status == 'pending'
