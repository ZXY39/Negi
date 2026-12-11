"""「提交输出 / 验收结果」两区的倒序历史：只读聚合台账行 + 节点既有字段。

这三类事件（提交、打回、最终提交）原先作为普通来信混在消息列表里；现在改由节点详情
的两块输出区按时间倒序陈列，每条带类型标记与去向药丸。数据一律取自既有台账行
（`acceptance_handoff` / `acceptance_verdict`）与节点字段，不新建表、不改写入路径。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from main.models import NodeRecord, TaskNodeNotification, TaskRecord
from main.monitoring.models import TaskProjectionNodeDetailRecord, TaskProjectionNodeRecord
from main.runtime.acceptance_handshake import ACCEPTANCE_HANDSHAKE_KEY, ACCEPTANCE_STATE_ACCEPTED
from main.service.runtime_service import MainRuntimeService

TASK = 'task:acceptance-history'
ROOT = 'node:root'
CHILD = 'node:child'
ACCEPTANCE_CHILD = 'node:acceptance-child'
ACCEPTANCE_ROOT = 'node:acceptance-root'
SESSION = 'web:acceptance-history'
STAMP = '2026-12-08T00:00:00+08:00'


def _at(minute: int) -> str:
    return f'2026-12-08T00:{minute:02d}:00+08:00'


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
    final_output: str = '',
    metadata: dict | None = None,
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
        final_output=final_output,
        created_at=STAMP,
        updated_at=STAMP,
        finished_at=STAMP if final_output else '',
        metadata=dict(metadata or {}),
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
    nodes = [
        _node(ROOT),
        _node(CHILD, parent=ROOT, depth=1),
        _node(ACCEPTANCE_CHILD, parent=CHILD, depth=2, node_kind='acceptance', final_output='通过：读数齐全。'),
        _node(ACCEPTANCE_ROOT, parent=ROOT, depth=1, node_kind='acceptance', final_output='通过：整份交付可用。'),
    ]
    for node in nodes:
        service.store.upsert_node(node)
        service.store.upsert_task_node(
            TaskProjectionNodeRecord(
                node_id=node.node_id,
                task_id=TASK,
                parent_node_id=node.parent_node_id,
                root_node_id=ROOT,
                depth=node.depth,
                node_kind=node.node_kind,
                title=node.goal,
                payload={'node_kind': node.node_kind},
            )
        )
        service.store.upsert_task_node_detail(
            TaskProjectionNodeDetailRecord(node_id=node.node_id, task_id=TASK, updated_at=STAMP)
        )


def _notice(
    service: MainRuntimeService,
    *,
    notification_id: str,
    kind: str,
    source_node_id: str,
    target_node_id: str,
    message: str,
    minute: int,
    payload: dict | None = None,
    verdict: str = '',
    submission_id: str = '',
):
    return service.store.upsert_task_node_notification(
        TaskNodeNotification(
            notification_id=notification_id,
            task_id=TASK,
            node_id=target_node_id,
            epoch_id='',
            source_node_id=source_node_id,
            message=message,
            status='delivered',
            created_at=_at(minute),
            delivered_at=_at(minute),
            kind=kind,
            verdict=verdict,
            submission_id=submission_id,
            payload=dict(payload or {}),
        )
    )


def _handoff_message(summary: str, ref: str = '') -> str:
    return '\n'.join([
        '执行节点提交了新的待验交付。',
        f'被检验节点：{CHILD}',
        f'待验提交结果载荷 ref：{ref or "(none)"}',
        f'提交摘要：{summary}',
        '只判该 ref 指向的当前提交；上下文里更早的交付正文一律不再是核验对象。',
    ])


def test_execution_node_lists_submissions_and_verdicts_newest_first(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    # 两次提交 + 中间一次打回；最后一次提交被通过（握手 accepted）。
    _notice(
        service,
        notification_id='notif:handoff-1',
        kind='parent_notice',
        source_node_id=CHILD,
        target_node_id=ACCEPTANCE_CHILD,
        message=_handoff_message('第一版交付摘要', ref='artifact:submission-1'),
        minute=10,
        payload={'acceptance_handoff': True},
    )
    _notice(
        service,
        notification_id='notif:verdict-1',
        kind='acceptance_verdict',
        source_node_id=ACCEPTANCE_CHILD,
        target_node_id=CHILD,
        message='读数缺三处，继续。',
        minute=20,
        verdict='reject',
        submission_id='submission-1',
    )
    _notice(
        service,
        notification_id='notif:handoff-2',
        kind='parent_notice',
        source_node_id=CHILD,
        target_node_id=ACCEPTANCE_CHILD,
        message=_handoff_message('第二版交付摘要', ref='artifact:submission-2'),
        minute=30,
        payload={'acceptance_handoff': True},
    )
    service.store.update_node(
        CHILD,
        lambda record: record.model_copy(
            update={
                'metadata': {
                    **dict(record.metadata or {}),
                    ACCEPTANCE_HANDSHAKE_KEY: {
                        'state': ACCEPTANCE_STATE_ACCEPTED,
                        'acceptance_node_id': ACCEPTANCE_CHILD,
                        'latest_execution_submission_id': 'submission-2',
                        'updated_at': _at(40),
                    },
                }
            }
        ),
    )

    detail = service.query_service.get_node_detail(TASK, CHILD)
    assert detail is not None
    submissions = detail.submission_history
    assert [entry['label'] for entry in submissions] == ['submit', 'submit']
    # 倒序：最新的提交在前。
    assert [entry['at'] for entry in submissions] == [_at(30), _at(10)]
    assert submissions[0]['text'] == '第二版交付摘要'
    assert submissions[0]['text_ref'] == 'artifact:submission-2'
    assert submissions[0]['label_text'] == '提交'
    # 去向药丸：提交交给验收节点。
    assert submissions[0]['target_kind'] == 'node'
    assert submissions[0]['target_node_id'] == ACCEPTANCE_CHILD
    assert submissions[0]['target_title'] == f'goal-{ACCEPTANCE_CHILD}'
    # 每一次提交带上它自己那一轮的裁决（第一份被打了回）。
    assert submissions[0]['verdict'] == ''
    assert submissions[1]['text'] == '第一版交付摘要'
    assert submissions[1]['verdict'] == 'reject'

    verdicts = detail.verdict_history
    assert [entry['label'] for entry in verdicts] == ['pass', 'reject']
    assert verdicts[0]['label_text'] == '最终通过'
    assert verdicts[0]['text'] == '通过：读数齐全。'
    assert verdicts[1]['label_text'] == '打回'
    assert verdicts[1]['text'] == '读数缺三处，继续。'
    assert verdicts[1]['verdict'] == 'reject'
    # 打回是投给本节点的：不再挂一颗指向自己的去向药丸。
    assert verdicts[1]['target_kind'] == ''
    assert verdicts[1]['target_node_id'] == ''


def test_acceptance_node_lists_final_submit_and_its_rejections(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    _notice(
        service,
        notification_id='notif:verdict-1',
        kind='acceptance_verdict',
        source_node_id=ACCEPTANCE_CHILD,
        target_node_id=CHILD,
        message='打回：还差一段读数。',
        minute=20,
        verdict='reject',
        submission_id='submission-1',
    )

    detail = service.query_service.get_node_detail(TASK, ACCEPTANCE_CHILD)
    assert detail is not None
    assert [entry['label'] for entry in detail.submission_history] == ['final_submit']
    final_entry = detail.submission_history[0]
    assert final_entry['label_text'] == '最终提交'
    assert final_entry['text'] == '通过：读数齐全。'
    # 去向：被校验节点（CHILD）的父节点，不是被校验节点本身。
    assert final_entry['target_kind'] == 'node'
    assert final_entry['target_node_id'] == ROOT

    assert [entry['label'] for entry in detail.verdict_history] == ['reject']
    rejection = detail.verdict_history[0]
    # 验收节点发出的打回：去向是被校验节点。
    assert rejection['target_kind'] == 'node'
    assert rejection['target_node_id'] == CHILD
    assert rejection['text'] == '打回：还差一段读数。'


def test_acceptance_of_root_points_at_the_task_session(tmp_path):
    service = _service(tmp_path)
    _seed(service)

    detail = service.query_service.get_node_detail(TASK, ACCEPTANCE_ROOT)
    assert detail is not None
    final_entry = detail.submission_history[0]
    # 被校验节点是根节点：这一层的上级就是任务会话。
    assert final_entry['target_kind'] == 'session'
    assert final_entry['target_session_id'] == SESSION
    assert final_entry['target_node_id'] == ''


def test_verdict_and_handoff_rows_stay_in_the_ledger(tmp_path):
    """两区是只读聚合：台账行一条不少，模型上下文与唤醒语义都不受影响。"""
    service = _service(tmp_path)
    _seed(service)

    asyncio.run(
        service.deliver_node_message(
            task_id=TASK,
            target_node_id=ACCEPTANCE_CHILD,
            message=_handoff_message('投递口写进去的摘要'),
            origin='node',
            relation='parent',
            source_node_id=CHILD,
            wake=False,
            acceptance_handoff=True,
        )
    )
    asyncio.run(
        service.deliver_node_message(
            task_id=TASK,
            target_node_id=CHILD,
            message='打回：请补齐读数。',
            origin='node',
            relation='child',
            source_node_id=ACCEPTANCE_CHILD,
            system_kind='acceptance_verdict',
            verdict='reject',
            submission_id='submission-1',
            wake=False,
        )
    )

    assert len(service.store.list_task_notifications(TASK)) == 2
    detail = service.query_service.get_node_detail(TASK, CHILD)
    assert detail is not None
    # 打回那一行进了「验收结果」，同时不再出现在消息列表里。
    assert [entry['label'] for entry in detail.verdict_history] == ['reject']
    assert detail.message_list == []


def test_submission_rows_carry_the_full_body_of_their_own_submission(tmp_path):
    """折叠行标题是摘要，展开正文必须是该次提交自己的完整交付正文。

    正文来源：最新一次提交取节点终态 final_output；更早的提交取打回重审前
    stash 进 metadata.rejection_history 的上一轮正文。两处都是既有写入路径，
    这里不改写入、只按提交时间窗口配对。
    """
    service = _service(tmp_path)
    _seed(service)

    first_body = '## 第一版交付\n\n三条提交已推送。'
    second_body = '## 第二版交付\n\n补齐可见时机与哈希口径。'
    _notice(
        service,
        notification_id='notif:handoff-1',
        kind='parent_notice',
        source_node_id=CHILD,
        target_node_id=ACCEPTANCE_CHILD,
        message=_handoff_message('第一版交付摘要', ref='artifact:submission-1'),
        minute=10,
        payload={'acceptance_handoff': True},
    )
    _notice(
        service,
        notification_id='notif:verdict-1',
        kind='acceptance_verdict',
        source_node_id=ACCEPTANCE_CHILD,
        target_node_id=CHILD,
        message='读出口径不对，继续。',
        minute=20,
        verdict='reject',
        submission_id='submission-1',
    )
    _notice(
        service,
        notification_id='notif:handoff-2',
        kind='parent_notice',
        source_node_id=CHILD,
        target_node_id=ACCEPTANCE_CHILD,
        message=_handoff_message('第二版交付摘要', ref='artifact:submission-2'),
        minute=30,
        payload={'acceptance_handoff': True},
    )
    service.store.update_node(
        CHILD,
        lambda record: record.model_copy(
            update={
                'final_output': second_body,
                'metadata': {
                    **dict(record.metadata or {}),
                    'rejection_history': [
                        {
                            'at': _at(25),
                            'status': 'in_progress',
                            'final_output': first_body,
                            'failure_reason': '',
                        },
                    ],
                },
            }
        ),
    )

    detail = service.query_service.get_node_detail(TASK, CHILD)
    assert detail is not None
    submissions = detail.submission_history
    assert submissions[0]['text'] == '第二版交付摘要'
    assert submissions[0]['body'] == second_body
    assert submissions[1]['text'] == '第一版交付摘要'
    assert submissions[1]['body'] == first_body
    assert not submissions[0].get('body_truncated')


def test_submission_body_stays_empty_without_a_source_and_truncates_when_huge(tmp_path):
    """拿不到正文的行不许把摘要冒充正文；超长正文截断并打标。"""
    empty_path = tmp_path / 'empty'
    empty_path.mkdir()
    service = _service(empty_path)
    _seed(service)
    _notice(
        service,
        notification_id='notif:handoff-1',
        kind='parent_notice',
        source_node_id=CHILD,
        target_node_id=ACCEPTANCE_CHILD,
        message=_handoff_message('只有摘要', ref=''),
        minute=10,
        payload={'acceptance_handoff': True},
    )
    detail = service.query_service.get_node_detail(TASK, CHILD)
    assert detail is not None
    assert detail.submission_history[0]['text'] == '只有摘要'
    # 节点还没有终态正文、也没有打回 stash：不凭空编造，body 留空。
    assert detail.submission_history[0]['body'] == ''

    huge_path = tmp_path / 'huge'
    huge_path.mkdir()
    service = _service(huge_path)
    _seed(service)
    _notice(
        service,
        notification_id='notif:handoff-1',
        kind='parent_notice',
        source_node_id=CHILD,
        target_node_id=ACCEPTANCE_CHILD,
        message=_handoff_message('超长正文', ref=''),
        minute=10,
        payload={'acceptance_handoff': True},
    )
    service.store.update_node(
        CHILD,
        lambda record: record.model_copy(update={'final_output': 'X' * 25000}),
    )
    detail = service.query_service.get_node_detail(TASK, CHILD)
    assert detail is not None
    row = detail.submission_history[0]
    assert len(row['body']) == 20000
    assert row['body_truncated'] is True
