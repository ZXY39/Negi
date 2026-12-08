"""节点详情消息列表只列真正的消息：节点、会话/前门、操作员输入。

定时唤醒（`wake_timer`）、后台进程退出（`process_exit`）与后台工具作业终态
（`tool_job_finished`）是运行时的机械通知，正文里没有发送方要说的话。它们既不
出行，也不计入 `message_list_total`——徽标与「加载更多（还剩 N 条）」都从同一份
列表算，只过滤渲染会让数字永远比行数大。树上未读徽标同口径。

账本行、模型上下文与 `append_notice_messages` 仍照常带这三档，唤醒与落账语义不动。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from main.models import NodeRecord, TaskNodeNotification, TaskRecord
from main.runtime.node_message_kind import (
    KIND_ACCEPTANCE_VERDICT,
    KIND_CHATBOX_DIRECT,
    KIND_CHILD_FINAL,
    KIND_FRONTDOOR_NOTICE,
    KIND_PARENT_NOTICE,
    KIND_WAKE_TIMER,
    NON_MESSAGE_KINDS,
)
from main.service.runtime_service import MainRuntimeService

TASK = 'task:real-messages'
ROOT = 'node:root'
CHILD = 'node:child'
GRANDCHILD = 'node:grandchild'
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


def _node(node_id: str, *, parent: str | None = None, depth: int = 0) -> NodeRecord:
    return NodeRecord(
        node_id=node_id,
        task_id=TASK,
        parent_node_id=parent,
        root_node_id=ROOT,
        depth=depth,
        node_kind='execution',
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
    assert kinds == {
        KIND_CHATBOX_DIRECT,
        KIND_PARENT_NOTICE,
        KIND_CHILD_FINAL,
        KIND_FRONTDOOR_NOTICE,
        KIND_ACCEPTANCE_VERDICT,
    }
    # 全量条数是同一份列表的长度：徽标与「还剩 N 条」不会比行数多。
    assert payload['message_list_total'] == len(payload['message_list']) == 5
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
