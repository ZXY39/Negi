"""控制回执里的暂停清单，以及失速侧对暂停的抑制。

锁定三条契约：
- 任务仍 in_progress 且存在非终态暂停节点时，回执附带按原因分组的暂停清单；
  pause / keep_paused 那一次不附（自己停的立刻被告知"卡住"是自相矛盾的噪声）。
- 暂停全是 agent / manual 时不算失速：不投递、不重新计时。
- 其余暂停（含 error）仍按失速走，但同一静默窗口里暂停集合不变只提醒一次。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import main.service.task_stall_notifier as stall_notifier_module
from main.models import NodeRecord, TaskRecord
from main.service.runtime_service import MainRuntimeService
from main.service.task_stall_callback import (
    TASK_STALL_REASON_NODES_PAUSED,
    TASK_STALL_REASON_SUSPECTED_STALL,
    TASK_STALL_REASON_USER_PAUSED,
)
from main.service.task_stall_notifier import (
    STALL_PAUSE_FINGERPRINT_META_KEY,
    TaskStallNotifier,
    pause_set_fingerprint,
)

TASK = 'task:paused-nodes'
ROOT = 'node:root'
CHILD = 'node:child'
ACCEPTANCE = 'node:acceptance'
STAMP = '2026-12-20T00:00:00+08:00'


def _service(tmp_path: Path, *, mode: str = 'worker') -> MainRuntimeService:
    return MainRuntimeService(
        chat_backend=SimpleNamespace(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode=mode,
    )


def _node(node_id: str, *, parent: str | None, kind: str = 'execution', depth: int = 0, status: str = 'in_progress') -> NodeRecord:
    return NodeRecord(
        node_id=node_id,
        task_id=TASK,
        parent_node_id=parent,
        root_node_id=ROOT,
        depth=depth,
        node_kind=kind,
        status=status,
        goal=node_id,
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
            status='in_progress',
            created_at=STAMP,
            updated_at=STAMP,
        )
    )
    service.store.upsert_node(_node(ROOT, parent=None))
    service.store.upsert_node(_node(CHILD, parent=ROOT, depth=1))
    service.store.upsert_node(_node(ACCEPTANCE, parent=ROOT, depth=1, kind='acceptance'))


def _pause(service: MainRuntimeService, node_id: str, *, reason: str = 'agent', remark: str = '') -> None:
    service.log_service.set_node_pause_state(
        TASK,
        node_id,
        pause_requested=True,
        is_paused=True,
        pause_reason=reason,
        remark=remark,
    )


def test_list_paused_nodes_skips_terminal_and_unpaused(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        _seed(service)
        _pause(service, CHILD, reason='error', remark='provider unavailable')
        service.store.upsert_node(_node(ACCEPTANCE, parent=ROOT, depth=1, kind='acceptance', status='success'))
        _pause(service, ACCEPTANCE, reason='agent')
        rows = service.list_paused_nodes(TASK)
        assert [row['node_id'] for row in rows] == [CHILD]
        assert rows[0]['pause_reason'] == 'error'
        assert rows[0]['remark'] == 'provider unavailable'
        assert rows[0]['node_kind'] == 'execution'
    finally:
        service.store.close()


def test_receipt_groups_by_reason_and_caps_ids(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        _seed(service)
        for index in range(7):
            node_id = f'node:agent-{index}'
            service.store.upsert_node(_node(node_id, parent=ROOT, depth=1))
            _pause(service, node_id, reason='agent', remark='x' * 200)
        _pause(service, CHILD, reason='error', remark='provider unavailable')
        _pause(service, ACCEPTANCE, reason='manual', remark='等用户确认')

        payload = service._annotate_paused_nodes_receipt(TASK, {'ok': True, 'items': []}, actions={'resume'})

        block = payload['paused_nodes']
        assert block['count'] == 9
        assert set(block['by_reason']) == {'agent', 'error', 'manual'}
        assert block['by_reason']['agent']['count'] == 7
        assert len(block['by_reason']['agent']['node_ids']) == 5
        # agent 档不带备注：那是会话自己写的说明，回执里重复只会撑大读数。
        assert block['by_reason']['agent']['remarks'] == []
        assert block['by_reason']['error']['remarks'] == ['provider unavailable']
        assert block['by_reason']['manual']['acceptance'] == 1
        notice = block['notice']
        assert '另有 2 颗未列出' in notice
        assert '未经用户明确同意不要恢复' in notice
        assert '验收节点' in notice
    finally:
        service.store.close()


def test_receipt_block_absent_for_pause_actions_and_terminal_tasks(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        _seed(service)
        _pause(service, CHILD, reason='agent')
        base = {'ok': True, 'items': []}
        assert 'paused_nodes' not in service._annotate_paused_nodes_receipt(TASK, dict(base), actions={'pause'})
        assert 'paused_nodes' not in service._annotate_paused_nodes_receipt(TASK, dict(base), actions={'keep_paused'})
        assert 'paused_nodes' not in service._annotate_paused_nodes_receipt(
            TASK, {'ok': False, 'error': 'task_not_found'}, actions={'resume'}
        )
        # 任务收口后不再附加：暂停位已经不挡任何东西（暂停写入会重写任务行，所以先停再改状态）。
        service.store.upsert_task(
            TaskRecord(
                task_id=TASK,
                title='t',
                user_request='u',
                root_node_id=ROOT,
                status='success',
                created_at=STAMP,
                updated_at=STAMP,
            )
        )
        assert service.list_paused_nodes(TASK)
        assert 'paused_nodes' not in service._annotate_paused_nodes_receipt(TASK, dict(base), actions={'resume'})
    finally:
        service.store.close()


@pytest.mark.asyncio
async def test_control_nodes_receipt_carries_paused_nodes(tmp_path: Path) -> None:
    service = _service(tmp_path, mode='web')
    service._assert_worker_available = lambda: None
    try:
        _seed(service)
        _pause(service, ROOT, reason='agent')
        _pause(service, ACCEPTANCE, reason='agent')

        # resume 只点名了一颗：回执必须把仍然挂着的暂停节点说清楚。
        resumed = await service.control_nodes(TASK, [CHILD], 'resume')
        assert resumed['items'][0]['result'] == 'conflict'
        assert resumed['paused_nodes']['count'] == 2
        assert '验收节点' in resumed['paused_nodes']['notice']

        paused = await service.control_nodes(TASK, [CHILD], 'pause', cascade=False)
        assert paused['items'][0]['result'] == 'paused'
        assert 'paused_nodes' not in paused

        task_level = await service.control_nodes(TASK, [], 'pause')
        assert task_level['scope'] == 'task'
        assert 'paused_nodes' not in task_level
    finally:
        await service.close()


def test_intentional_pauses_are_not_actionable_stalls(tmp_path: Path) -> None:
    service = _service(tmp_path)
    try:
        _seed(service)
        _pause(service, ROOT, reason='agent')
        _pause(service, CHILD, reason='manual')
        assert service.classify_task_stall_reason(TASK) == TASK_STALL_REASON_NODES_PAUSED
        assert service.is_task_stall_actionable(TASK) is False

        _pause(service, ACCEPTANCE, reason='error', remark='boom')
        assert service.classify_task_stall_reason(TASK) == TASK_STALL_REASON_SUSPECTED_STALL
        assert service.is_task_stall_actionable(TASK) is True

        service.log_service.set_pause_state(TASK, pause_requested=True, is_paused=True)
        assert service.classify_task_stall_reason(TASK) == TASK_STALL_REASON_USER_PAUSED
    finally:
        service.store.close()


def test_pause_fingerprint_survives_runtime_meta_round_trip(tmp_path: Path) -> None:
    """指纹必须真的落进运行元数据。

    通知侧的抑制读的是 `read_task_runtime_meta`；写口按枚举键搬运，漏一行就会让
    指纹永远写不进库，抑制整条失效（每档照发）。假 service 的通知用例拦不住这一层。
    """
    service = _service(tmp_path)
    try:
        _seed(service)
        service.log_service.update_task_runtime_meta(TASK, last_stall_pause_fingerprint='abc123')
        meta = service.log_service.read_task_runtime_meta(TASK) or {}
        assert meta.get('last_stall_pause_fingerprint') == 'abc123'
        service.log_service.update_task_runtime_meta(TASK, last_stall_notice_bucket_minutes=20)
        meta = service.log_service.read_task_runtime_meta(TASK) or {}
        assert meta.get('last_stall_pause_fingerprint') == 'abc123'
    finally:
        service.store.close()


class _FakeLogService:
    def __init__(self, *, anchor: str) -> None:
        self._runtime_state = {'last_visible_output_at': anchor}
        self.meta: dict[str, object] = {}
        self.updates: list[dict[str, object]] = []

    def read_runtime_state(self, task_id: str, *, frame_mode: str = 'full') -> dict[str, object]:
        _ = (task_id, frame_mode)
        return {**self._runtime_state, **self.meta}

    def read_task_runtime_meta(self, task_id: str) -> dict[str, object]:
        _ = task_id
        return dict(self.meta)

    def update_task_runtime_meta(self, task_id: str, **values: object) -> None:
        _ = task_id
        self.updates.append(dict(values))
        self.meta.update(values)


class _FakeStallService:
    def __init__(self, *, paused_nodes: list[dict[str, str]], anchor: str) -> None:
        self.log_service = _FakeLogService(anchor=anchor)
        self.paused = list(paused_nodes)
        self.emitted: list[dict[str, object]] = []

    def get_task(self, task_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            task_id=task_id,
            session_id='web:shared',
            status='in_progress',
            created_at=STAMP,
        )

    def is_task_stall_actionable(self, task_id: str, *, runtime_state: dict[str, object] | None = None) -> bool:
        _ = (task_id, runtime_state)
        return True

    def list_paused_nodes(self, task_id: str) -> list[dict[str, str]]:
        _ = task_id
        return list(self.paused)

    def build_task_stall_payload(
        self,
        task_id: str,
        *,
        bucket_minutes: int,
        last_visible_output_at: str | None = None,
    ) -> dict[str, object]:
        return {'task_id': task_id, 'bucket_minutes': bucket_minutes, 'anchor': last_visible_output_at}

    def emit_task_stall(self, payload: dict[str, object]) -> None:
        self.emitted.append(dict(payload))


@pytest.mark.asyncio
async def test_repeat_pause_notice_is_suppressed_until_the_set_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc))
    monkeypatch.setattr(stall_notifier_module, '_now_utc', lambda: clock.now)
    anchor = (clock.now - timedelta(minutes=25)).isoformat()
    paused = [{'node_id': 'node:a', 'pause_reason': 'error', 'remark': ''}]
    service = _FakeStallService(paused_nodes=paused, anchor=anchor)
    notifier = TaskStallNotifier(service=service)
    notifier._schedule = lambda key: None

    await notifier._emit_if_still_due(TASK)
    assert len(service.emitted) == 1
    assert service.log_service.meta[STALL_PAUSE_FINGERPRINT_META_KEY] == pause_set_fingerprint(paused, anchor)

    # 同一静默窗口、同一暂停集合：下一档不再重复提醒。
    clock.now += timedelta(minutes=10)
    await notifier._emit_if_still_due(TASK)
    assert len(service.emitted) == 1

    # 集合变了：立刻提醒。
    service.paused = paused + [{'node_id': 'node:b', 'pause_reason': 'error', 'remark': ''}]
    await notifier._emit_if_still_due(TASK)
    assert len(service.emitted) == 2

    # 集合不变但静默跨到长档：兜底再提醒一次。
    clock.now += timedelta(minutes=40)
    await notifier._emit_if_still_due(TASK)
    assert len(service.emitted) == 3


def test_prompt_lane_headline_points_at_paused_nodes() -> None:
    from g3ku.heartbeat.prompt_lane import _task_stall_lines

    event = {
        'task_id': TASK,
        'title': 't',
        'reason': TASK_STALL_REASON_SUSPECTED_STALL,
        'stalled_minutes': 20,
        'bucket_minutes': 20,
        'last_visible_output_at': STAMP,
        'paused_nodes': [{'node_id': 'node:a', 'pause_reason': 'error'}],
    }
    lines = _task_stall_lines(event, [])
    assert lines[0].endswith('is not progressing: 1 node(s) are paused')
    assert any(line.strip().startswith('Paused nodes:') for line in lines)

    plain = _task_stall_lines({**event, 'paused_nodes': []}, [])
    assert plain[0].endswith('may be stalled')
