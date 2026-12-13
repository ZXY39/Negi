"""节点详情消息列表只列真正的消息：节点、会话/前门、操作员输入。

定时唤醒（`wake_timer`）、后台进程退出（`process_exit`）与后台工具作业终态
（`tool_job_finished`）是运行时的机械通知，正文里没有发送方要说的话。它们既不
出行，也不计入 `message_list_total`——徽标与「加载更多（还剩 N 条）」都从同一份
列表算，只过滤渲染会让数字永远比行数大。树上未读徽标同口径。

账本行、模型上下文与 `append_notice_messages` 仍照常带这三档，唤醒与落账语义不动。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from main.models import NodeRecord, TaskNodeNotification, TaskRecord
from main.runtime.node_message_kind import (
    KIND_ACCEPTANCE_VERDICT,
    KIND_CHATBOX_DIRECT,
    KIND_CHILD_FINAL,
    KIND_FRONTDOOR_NOTICE,
    KIND_PARENT_NOTICE,
    KIND_USER_DIRECT,
    KIND_WAKE_TIMER,
    NON_MESSAGE_KINDS,
)
from main.service.runtime_service import MainRuntimeService

TASK = 'task:real-messages'
ROOT = 'node:root'
CHILD = 'node:child'
GRANDCHILD = 'node:grandchild'
ACCEPTANCE = 'node:acceptance'
SESSION = 'web:real-messages'
STAMP = '2026-12-08T00:00:00+08:00'


def _service(tmp_path: Path) -> MainRuntimeService:
    return MainRuntimeService(
        chat_backend=SimpleNamespace(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode='worker',
    )


def _node(
    node_id: str,
    *,
    parent: str | None = None,
    depth: int = 0,
    node_kind: str = 'execution',
) -> NodeRecord:
    return NodeRecord(
        node_id=node_id,
        task_id=TASK,
        parent_node_id=parent,
        root_node_id=ROOT,
        depth=depth,
        node_kind=node_kind,
        goal=f'goal-{node_id}',
        prompt='p',
        created_at=STAMP,
        updated_at=STAMP,
    )


def _seed(service: MainRuntimeService) -> None:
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
    service.store.upsert_node(_node(GRANDCHILD, parent=CHILD, depth=2))
    service.store.upsert_node(_node(ACCEPTANCE, parent=ROOT, depth=1, node_kind='acceptance'))


def _notice(
    service: MainRuntimeService,
    *,
    notification_id: str,
    kind: str,
    source_node_id: str = '',
    target_node_id: str = CHILD,
    message: str = '正文',
    status: str = 'delivered',
    minute: int = 0,
    payload: dict | None = None,
):
    return service.store.upsert_task_node_notification(
        TaskNodeNotification(
            notification_id=notification_id,
            task_id=TASK,
            node_id=target_node_id,
            epoch_id='',
            source_node_id=source_node_id,
            message=message,
            status=status,
            created_at=f'2026-12-08T00:{minute:02d}:00+08:00',
            delivered_at=f'2026-12-08T00:{minute:02d}:00+08:00',
            kind=kind,
            payload=dict(payload or {}),
        )
    )


def test_message_list_lists_only_real_messages_and_does_not_count_the_rest(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    _notice(
        service,
        notification_id='notif:operator',
        kind=KIND_CHATBOX_DIRECT,
        message='请先停一下',
        minute=1,
    )
    _notice(
        service,
        notification_id='notif:parent',
        kind=KIND_PARENT_NOTICE,
        source_node_id=ROOT,
        message='父亲交代的话',
        minute=2,
    )
    _notice(
        service,
        notification_id='notif:child-final',
        kind=KIND_CHILD_FINAL,
        source_node_id=GRANDCHILD,
        message='子节点交回的结果',
        minute=3,
    )
    _notice(
        service,
        notification_id='notif:frontdoor',
        kind=KIND_FRONTDOOR_NOTICE,
        message='会话来信',
        minute=4,
    )
    _notice(
        service,
        notification_id='notif:verdict',
        kind=KIND_ACCEPTANCE_VERDICT,
        source_node_id=GRANDCHILD,
        message='验收裁决',
        minute=5,
    )
    for index, kind in enumerate(sorted(NON_MESSAGE_KINDS), start=6):
        _notice(
            service,
            notification_id=f'notif:runtime-{kind}',
            kind=kind,
            source_node_id=CHILD,
            message=f'运行时机械通知 {kind}',
            minute=index,
        )

    payload = service.query_service.get_node_messages(TASK, CHILD)
    assert payload is not None
    kinds = {str(entry.get('kind') or '') for entry in payload['message_list']}
    assert not (kinds & NON_MESSAGE_KINDS), '运行时机械通知不得出现在消息列表'
    # 打回裁决（acceptance_verdict）也不列行：它进「验收结果」区按裁决历史陈列。
    assert KIND_ACCEPTANCE_VERDICT not in kinds, '验收打回裁决不该出现在消息列表'
    assert kinds == {
        KIND_CHATBOX_DIRECT,
        KIND_PARENT_NOTICE,
        KIND_CHILD_FINAL,
        KIND_FRONTDOOR_NOTICE,
    }
    # 全量条数是同一份列表的长度：徽标与「还剩 N 条」不会比行数多。
    assert payload['message_list_total'] == len(payload['message_list']) == 4
    # 台账行本身一条不少：过滤只发生在展示读数上。
    assert len(service.store.list_task_node_notifications(TASK, CHILD)) == 8


def test_message_page_skips_non_message_kinds(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    _notice(
        service,
        notification_id='notif:parent',
        kind=KIND_PARENT_NOTICE,
        source_node_id=ROOT,
        message='父亲交代的话',
        minute=1,
    )
    _notice(
        service,
        notification_id='notif:runtime',
        kind=KIND_WAKE_TIMER,
        source_node_id=CHILD,
        message='Scheduled wake',
        minute=2,
    )

    page = service.query_service.get_node_message_page(TASK, CHILD, direction='inbox')
    assert page is not None
    assert [entry['notification_id'] for entry in page['entries']] == ['notif:parent']
    assert page['total'] == 1
    assert page['has_more'] is False


def test_tree_unread_badge_ignores_non_message_kinds(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    for index, kind in enumerate(sorted(NON_MESSAGE_KINDS), start=1):
        _notice(
            service,
            notification_id=f'notif:runtime-{kind}',
            kind=kind,
            source_node_id=CHILD,
            message=f'运行时机械通知 {kind}',
            minute=index,
        )

    # 整任务聚合读数（树快照那条车道）。
    assert service.query_service._delivered_notice_counts_by_node(TASK) == {}

    # 单节点读数（task.node.patch 那条车道）。
    runtime_node = service.store.get_node(CHILD)
    assert runtime_node is not None
    assert service.log_service._node_pending_notice_badge_count(
        task_id=TASK,
        node=runtime_node,
    ) == 0

    # 真正的消息照常抬徽标。
    _notice(
        service,
        notification_id='notif:parent',
        kind=KIND_PARENT_NOTICE,
        source_node_id=ROOT,
        message='父亲交代的话',
        minute=9,
    )
    assert service.query_service._delivered_notice_counts_by_node(TASK) == {CHILD: 1}
    assert service.log_service._node_pending_notice_badge_count(
        task_id=TASK,
        node=runtime_node,
    ) == 1


def test_acceptance_node_inbox_hides_mirrored_messages_from_list_and_badge(tmp_path):
    """验收节点收到的「执行节点接收的消息」镜像行只服务验收判定。

    它不在节点详情消息列表列行、不计 `message_list_total`、「加载更多」翻不到，
    树上两种节点未读角标也都不加。
    """
    service = _service(tmp_path)
    _seed(service)

    _notice(
        service,
        notification_id='notif:mirror',
        kind=KIND_USER_DIRECT,
        message='请先停一下',
        target_node_id=ACCEPTANCE,
        payload={'mirrored_from': 'notif:origin'},
        minute=1,
    )

    payload = service.query_service.get_node_messages(TASK, ACCEPTANCE)
    assert payload is not None
    assert payload['message_list'] == []
    assert payload['message_list_total'] == 0

    page = service.query_service.get_node_message_page(TASK, ACCEPTANCE, direction='inbox')
    assert page is not None
    assert page['entries'] == []
    assert page['total'] == 0

    assert service.query_service._delivered_notice_counts_by_node(TASK) == {}
    runtime_node = service.store.get_node(ACCEPTANCE)
    assert runtime_node is not None
    assert service.log_service._node_pending_notice_badge_count(
        task_id=TASK,
        node=runtime_node,
    ) == 0


def test_acceptance_handoff_hidden_from_execution_outbox_and_acceptance_inbox(tmp_path):
    """执行节点提交的待验交付只在验收上下文里用，两侧消息列表都不列行。

    投递口打 `acceptance_handoff` 标记；执行节点「发出」与验收节点「接收」都不显示、
    不计条数，验收节点未读角标也不抬。
    """
    service = _service(tmp_path)
    _seed(service)

    receipt = asyncio.run(
        service.deliver_node_message(
            task_id=TASK,
            target_node_id=ACCEPTANCE,
            message='执行节点提交了新的待验交付。',
            origin='node',
            relation='parent',
            source_node_id=CHILD,
            wake=False,
            acceptance_handoff=True,
        )
    )
    assert receipt['status'] == 'delivered'

    execution_payload = service.query_service.get_node_messages(TASK, CHILD)
    assert execution_payload is not None
    assert execution_payload['sent_message_list'] == []
    assert execution_payload['sent_message_list_total'] == 0

    acceptance_payload = service.query_service.get_node_messages(TASK, ACCEPTANCE)
    assert acceptance_payload is not None
    assert acceptance_payload['message_list'] == []
    assert acceptance_payload['message_list_total'] == 0

    assert service.query_service._delivered_notice_counts_by_node(TASK) == {}
    runtime_node = service.store.get_node(ACCEPTANCE)
    assert runtime_node is not None
    assert service.log_service._node_pending_notice_badge_count(
        task_id=TASK,
        node=runtime_node,
    ) == 0


def test_acceptance_verdict_hidden_from_both_sides_and_badges(tmp_path):
    """打回裁决（`acceptance_verdict`）两侧都不在消息列表里出现。

    它现在改由「提交输出 / 验收结果」两区陈列（带类型标记与去向药丸），消息列表
    不再当普通来信列行：被验节点「接收」、验收节点「发出」两侧都不列、不计条数，
    `/message-page` 翻不到，树上两种未读角标也不抬。台账行与模型上下文照常保留。
    """
    service = _service(tmp_path)
    _seed(service)

    _notice(
        service,
        notification_id='notif:verdict',
        kind=KIND_ACCEPTANCE_VERDICT,
        source_node_id=ACCEPTANCE,
        target_node_id=CHILD,
        message='还差一段读数，继续。',
        minute=1,
    )
    # 普通来信照常列行计数（防过滤写宽）。
    _notice(
        service,
        notification_id='notif:parent',
        kind=KIND_PARENT_NOTICE,
        source_node_id=ROOT,
        message='父亲交代的话',
        minute=2,
    )

    execution_payload = service.query_service.get_node_messages(TASK, CHILD)
    assert execution_payload is not None
    assert [entry['notification_id'] for entry in execution_payload['message_list']] == ['notif:parent']
    assert execution_payload['message_list_total'] == 1

    inbox_page = service.query_service.get_node_message_page(TASK, CHILD, direction='inbox')
    assert inbox_page is not None
    assert [entry['notification_id'] for entry in inbox_page['entries']] == ['notif:parent']
    assert inbox_page['total'] == 1

    acceptance_payload = service.query_service.get_node_messages(TASK, ACCEPTANCE)
    assert acceptance_payload is not None
    assert acceptance_payload['sent_message_list'] == []
    assert acceptance_payload['sent_message_list_total'] == 0

    outbox_page = service.query_service.get_node_message_page(TASK, ACCEPTANCE, direction='outbox')
    assert outbox_page is not None
    assert outbox_page['entries'] == []
    assert outbox_page['total'] == 0

    # 树快照角标：裁决行不抬高被验节点，普通父通知照常抬。
    assert service.query_service._delivered_notice_counts_by_node(TASK) == {CHILD: 1}
    runtime_child = service.store.get_node(CHILD)
    assert runtime_child is not None
    assert service.log_service._node_pending_notice_badge_count(
        task_id=TASK,
        node=runtime_child,
    ) == 1

    # 台账一行不少：只过滤展示读数。
    assert len(service.store.list_task_node_notifications(TASK, CHILD)) == 2


def test_wait_graph_notice_hidden_from_the_node_detail_list(tmp_path):
    """等待图兜底通知只解释"你为什么被叫醒"，节点详情不列行、不计条数、不抬角标。

    台账行、模型上下文与唤醒语义照常保留：过滤只发生在展示读数上。
    """
    service = _service(tmp_path)
    _seed(service)

    receipt = asyncio.run(
        service._notify_wait_cycle(
            task_id=TASK,
            node_id=CHILD,
            reason='【运行时等待图检测】任务里所有执行节点都已停靠……已强制唤醒本节点。',
        )
    )
    assert receipt['status'] == 'delivered'

    # 普通前门来信照常列行计数（防过滤写宽）。
    _notice(
        service,
        notification_id='notif:frontdoor',
        kind=KIND_FRONTDOOR_NOTICE,
        target_node_id=CHILD,
        message='前门交代的话',
        minute=2,
    )

    payload = service.query_service.get_node_messages(TASK, CHILD)
    assert payload is not None
    assert [entry['notification_id'] for entry in payload['message_list']] == ['notif:frontdoor']
    assert payload['message_list_total'] == 1

    inbox_page = service.query_service.get_node_message_page(TASK, CHILD, direction='inbox')
    assert inbox_page is not None
    assert [entry['notification_id'] for entry in inbox_page['entries']] == ['notif:frontdoor']
    assert inbox_page['total'] == 1

    assert service.query_service._delivered_notice_counts_by_node(TASK) == {CHILD: 1}
    runtime_child = service.store.get_node(CHILD)
    assert runtime_child is not None
    assert service.log_service._node_pending_notice_badge_count(
        task_id=TASK,
        node=runtime_child,
    ) == 1

    # 台账一行不少：只过滤展示读数。
    ledger = service.store.list_task_node_notifications(TASK, CHILD)
    assert len(ledger) == 2
    assert any(bool((item.payload or {}).get('wait_graph_notice')) for item in ledger)


def test_acceptance_node_keeps_real_messages_and_plain_parent_notice(tmp_path):
    """过滤只针对镜像行与交接单：验收节点自己的真实来信与普通父通知照常列行计数。"""
    service = _service(tmp_path)
    _seed(service)

    _notice(
        service,
        notification_id='notif:direct',
        kind=KIND_CHATBOX_DIRECT,
        target_node_id=ACCEPTANCE,
        message='验收节点页面直接发的',
        minute=1,
    )
    _notice(
        service,
        notification_id='notif:parent',
        kind=KIND_PARENT_NOTICE,
        source_node_id=ROOT,
        target_node_id=ACCEPTANCE,
        message='父节点普通通知',
        minute=2,
    )

    payload = service.query_service.get_node_messages(TASK, ACCEPTANCE)
    assert payload is not None
    assert [entry['notification_id'] for entry in payload['message_list']] == [
        'notif:parent',
        'notif:direct',
    ]
    assert payload['message_list_total'] == 2

    _notice(
        service,
        notification_id='notif:child-sent',
        kind=KIND_PARENT_NOTICE,
        source_node_id=CHILD,
        target_node_id=ROOT,
        message='执行节点给父节点的汇报',
        minute=3,
    )
    execution_payload = service.query_service.get_node_messages(TASK, CHILD)
    assert execution_payload is not None
    assert [entry['notification_id'] for entry in execution_payload['sent_message_list']] == [
        'notif:child-sent'
    ]
    assert execution_payload['sent_message_list_total'] == 1

    assert service.query_service._delivered_notice_counts_by_node(TASK).get(ACCEPTANCE) == 2
    runtime_node = service.store.get_node(ACCEPTANCE)
    assert runtime_node is not None
    assert service.log_service._node_pending_notice_badge_count(
        task_id=TASK,
        node=runtime_node,
    ) == 2
