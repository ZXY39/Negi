"""根节点发往前门的消息必须出现在节点详情「发出」里。

实盘 `task:b2e5554bfb04` / `node:a70ac9fac293`：`send_message(to="frontdoor")` 成功、
`fdmsg:771a100d674c` 已被会话消费，而这台任务在 `task_node_notifications` 里只有前门→节点
的那一条入站行——根节点→前门走 `deliver_frontdoor_message`，只落 `frontdoor_node_messages`。
发出列表原来只扫通知台账，所以这条发言在界面上没有任何落点。
"""

from main.models import FrontdoorNodeMessage, NodeRecord, TaskNodeNotification, TaskRecord
from main.monitoring.query_service import TaskQueryService
from main.runtime.node_message_kind import (
    KIND_CHILD_FINAL,
    KIND_FRONTDOOR_NOTICE,
    KIND_PROCESS_EXIT,
    KIND_TOOL_JOB_FINISHED,
    KIND_WAKE_TIMER,
)
from main.storage.sqlite_store import SQLiteTaskStore

TASK_ID = 'task:fd-lane'
ROOT_NODE = 'node:root-1'
CHILD_NODE = 'node:child-1'
SESSION_ID = 'ext:qq-official-1903529517:f8a8001865631301'


def _frontdoor(
    message_id: str,
    *,
    source_node_id: str = ROOT_NODE,
    content: str = '进度汇报',
    status: str = 'pending',
    consumed_at: str = '',
    created_at: str = '2026-11-05T23:48:59+08:00',
    task_id: str = TASK_ID,
    session_id: str = SESSION_ID,
) -> FrontdoorNodeMessage:
    return FrontdoorNodeMessage(
        message_id=message_id,
        session_id=session_id,
        task_id=task_id,
        source_node_id=source_node_id,
        content=content,
        status=status,
        created_at=created_at,
        consumed_at=consumed_at,
    )


def _notification(
    notification_id: str,
    *,
    source_node_id: str,
    node_id: str,
    message: str = '给子节点的要求',
    status: str = 'delivered',
    created_at: str = '2026-11-05T23:00:00+08:00',
    kind: str = '',
) -> TaskNodeNotification:
    return TaskNodeNotification(
        notification_id=notification_id,
        task_id=TASK_ID,
        node_id=node_id,
        epoch_id='',
        source_node_id=source_node_id,
        message=message,
        status=status,
        created_at=created_at,
        kind=kind,
    )


class _NodeRow:
    def __init__(self, node_id: str, title: str = '') -> None:
        self.node_id = node_id
        self.title = title


class _Store:
    def __init__(self, *, notifications, frontdoor) -> None:
        self._notifications = notifications
        self._frontdoor = frontdoor

    def list_task_nodes(self, task_id):
        return [_NodeRow(ROOT_NODE, '根节点'), _NodeRow('node:child-1', '子节点')]

    def list_task_notifications(self, task_id):
        return self._notifications

    def list_chatbox_messages_by_task(self, task_id):
        return []

    def list_frontdoor_node_messages_by_task(self, task_id):
        return self._frontdoor


def _sent_list(*, notifications=None, frontdoor=None) -> list[dict]:
    service = TaskQueryService(
        store=_Store(
            notifications=list(notifications or []),
            frontdoor=list(frontdoor or []),
        ),
        file_store=None,
        log_service=None,
    )
    return service._node_sent_message_list(task_id=TASK_ID, node_id=ROOT_NODE)


def test_store_lists_frontdoor_messages_by_task(tmp_path) -> None:
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_frontdoor_node_message(_frontdoor('fdmsg:1'))
    store.upsert_frontdoor_node_message(
        _frontdoor('fdmsg:2', created_at='2026-11-05T23:50:00+08:00')
    )
    store.upsert_frontdoor_node_message(
        _frontdoor('fdmsg:other-task', task_id='task:other', source_node_id='node:other')
    )

    rows = store.list_frontdoor_node_messages_by_task(TASK_ID)

    assert [item.message_id for item in rows] == ['fdmsg:1', 'fdmsg:2']
    assert [item.source_node_id for item in rows] == [ROOT_NODE, ROOT_NODE]


def test_frontdoor_send_lands_in_sent_list_with_session_target() -> None:
    entries = _sent_list(frontdoor=[_frontdoor('fdmsg:1')])

    assert len(entries) == 1
    entry = entries[0]
    assert entry['notification_id'] == 'fdmsg:1'
    assert entry['target_kind'] == 'session'
    assert entry['target_session_id'] == SESSION_ID
    assert entry['target_node_id'] == ''
    assert entry['message'] == '进度汇报'
    assert entry['received_at'] == '2026-11-05T23:48:59+08:00'
    assert entry['status'] == 'pending'


def test_consumed_frontdoor_send_shows_consumed() -> None:
    consumed = _sent_list(
        frontdoor=[_frontdoor('fdmsg:1', status='consumed', consumed_at='2026-11-05T23:49:12+08:00')]
    )
    assert consumed[0]['status'] == 'consumed'
    assert consumed[0]['consumed_at'] == '2026-11-05T23:49:12+08:00'
    # 前门台账没有「并入上下文」这一档，别把会话取走渲染成 merged。
    assert consumed[0]['merged_at'] == ''


def test_sent_list_keeps_node_lane_and_sorts_both_lanes_together() -> None:
    entries = _sent_list(
        notifications=[
            _notification('notif:sent-1', source_node_id=ROOT_NODE, node_id='node:child-1'),
            # 别的节点发出的、以及本节点收到的，都不算「本节点发出」。
            _notification('notif:other-source', source_node_id='node:child-1', node_id=ROOT_NODE),
            _notification('notif:no-source', source_node_id='', node_id=ROOT_NODE),
        ],
        frontdoor=[
            _frontdoor('fdmsg:late', created_at='2026-11-05T23:59:00+08:00'),
            _frontdoor('fdmsg:other-node', source_node_id='node:child-1'),
            _frontdoor('fdmsg:empty', content='   '),
        ],
    )

    assert [item['notification_id'] for item in entries] == ['fdmsg:late', 'notif:sent-1']
    assert entries[0]['target_kind'] == 'session'
    assert entries[1]['target_node_id'] == 'node:child-1'
    assert entries[1]['target_title'] == '子节点'


def test_frontdoor_notice_in_inbox_carries_source_session_id(tmp_path) -> None:
    """收件列表的前门来信要带来源会话：界面据此挂「会话」药丸并跳会话页。

    判定源是任务归属会话——投递侧按 `task.session_id` 校验发送方，节点不可能
    收到别家会话的前门来信；其余 kind（节点消息 / 运行时自投）不带会话地址。
    """
    timestamp = '2026-11-05T23:00:00+08:00'
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(
        TaskRecord(
            task_id=TASK_ID,
            session_id=SESSION_ID,
            title='前门来信会话地址',
            user_request='验证消息列表',
            root_node_id=ROOT_NODE,
            created_at=timestamp,
            updated_at=timestamp,
        )
    )
    store.upsert_node(
        NodeRecord(
            node_id=ROOT_NODE,
            task_id=TASK_ID,
            root_node_id=ROOT_NODE,
            goal='验证消息列表',
            prompt='',
            created_at=timestamp,
            updated_at=timestamp,
        )
    )
    store.upsert_task_node_notification(
        _notification(
            'notif:frontdoor',
            source_node_id='',
            node_id=ROOT_NODE,
            message='前门来信',
            kind=KIND_FRONTDOOR_NOTICE,
            created_at='2026-11-05T23:30:00+08:00',
        )
    )
    store.upsert_task_node_notification(
        _notification(
            'notif:child-final',
            source_node_id=CHILD_NODE,
            node_id=ROOT_NODE,
            message='子节点交付',
            kind=KIND_CHILD_FINAL,
            created_at='2026-11-05T23:40:00+08:00',
        )
    )
    service = TaskQueryService(store=store, file_store=None, log_service=None)

    payload = service.get_node_messages(TASK_ID, ROOT_NODE)

    by_id = {item['notification_id']: item for item in payload['message_list']}
    assert by_id['notif:frontdoor']['source_session_id'] == SESSION_ID
    assert by_id['notif:child-final']['source_session_id'] == ''


def test_runtime_self_messages_only_land_in_inbox(tmp_path) -> None:
    timestamp = '2026-11-05T23:00:00+08:00'
    store = SQLiteTaskStore(tmp_path / 'runtime.sqlite3')
    store.upsert_task(
        TaskRecord(
            task_id=TASK_ID,
            title='运行时自投消息归属',
            user_request='验证消息列表',
            root_node_id=ROOT_NODE,
            created_at=timestamp,
            updated_at=timestamp,
        )
    )
    for node_id, title in ((ROOT_NODE, '根节点'), (CHILD_NODE, '子节点')):
        store.upsert_node(
            NodeRecord(
                node_id=node_id,
                task_id=TASK_ID,
                root_node_id=ROOT_NODE,
                goal='验证消息列表',
                prompt='',
                created_at=timestamp,
                updated_at=timestamp,
                metadata={'title': title},
            )
        )

    self_messages = [
        ('notif:self-wake', KIND_WAKE_TIMER, 'Scheduled wake-up'),
        (
            'notif:self-process-exit',
            KIND_PROCESS_EXIT,
            'Background process is no longer running: pid 4242.',
        ),
        ('notif:self-tool-job', KIND_TOOL_JOB_FINISHED, 'Background tool job finished.'),
    ]
    for notification_id, kind, message in self_messages:
        store.upsert_task_node_notification(
            _notification(
                notification_id,
                source_node_id=ROOT_NODE,
                node_id=ROOT_NODE,
                message=message,
                kind=kind,
            )
        )
    store.upsert_task_node_notification(
        _notification('notif:to-child', source_node_id=ROOT_NODE, node_id=CHILD_NODE)
    )
    store.upsert_task_node_notification(
        _notification(
            'notif:child-final',
            source_node_id=CHILD_NODE,
            node_id=ROOT_NODE,
            message='子节点交付',
            kind=KIND_CHILD_FINAL,
        )
    )
    service = TaskQueryService(store=store, file_store=None, log_service=None)

    root_payload = service.get_node_messages(TASK_ID, ROOT_NODE)
    child_payload = service.get_node_messages(TASK_ID, CHILD_NODE)

    assert root_payload is not None
    assert set(item['notification_id'] for item in root_payload['message_list']) == {
        *(notification_id for notification_id, _kind, _message in self_messages),
        'notif:child-final',
    }
    assert {item['notification_id']: item['kind'] for item in root_payload['message_list']} == {
        **{notification_id: kind for notification_id, kind, _message in self_messages},
        'notif:child-final': KIND_CHILD_FINAL,
    }
    assert [item['notification_id'] for item in root_payload['sent_message_list']] == [
        'notif:to-child'
    ]

    assert child_payload is not None
    assert [item['notification_id'] for item in child_payload['message_list']] == [
        'notif:to-child'
    ]
    assert [item['notification_id'] for item in child_payload['sent_message_list']] == [
        'notif:child-final'
    ]
