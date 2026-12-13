"""`enter_wait.waiting_for`: declaration resolution, wait edges and waiver notices."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from main.runtime.node_relationships import resolve_wait_targets, wants_tool_wait
from main.runtime.wait_graph import (
    NODE_WAIT_EXTERNAL_KEY,
    NODE_WAIT_TARGETS_KEY,
    NODE_WAIT_TOOL_KEY,
    build_wait_nodes,
    find_all_parked_waits,
    find_wait_cycles,
)
from main.service.runtime_service import MainRuntimeService


def _node(
    node_id: str,
    *,
    parent: str = '',
    status: str = 'in_progress',
    kind: str = 'execution',
    accepted: str = '',
) -> SimpleNamespace:
    metadata = {'accepted_node_id': accepted} if accepted else {}
    return SimpleNamespace(
        node_id=node_id,
        parent_node_id=parent,
        node_kind=kind,
        status=status,
        depth=1,
        metadata=metadata,
    )


# --- declaration resolution -------------------------------------------------


def test_no_declaration_keeps_the_old_behaviour():
    nodes = {'node:1': _node('node:1', parent='root')}
    assert resolve_wait_targets(waiter=nodes['node:1'], waiting_for=None, node_map=nodes) == (
        [],
        False,
        [],
    )
    assert resolve_wait_targets(waiter=nodes['node:1'], waiting_for=[], node_map=nodes) == (
        [],
        False,
        [],
    )


def test_frontdoor_is_external_and_never_an_edge():
    nodes = {'node:1': _node('node:1', parent='root')}
    targets, external, problems = resolve_wait_targets(
        waiter=nodes['node:1'], waiting_for='frontdoor', node_map=nodes
    )
    assert (targets, external, problems) == ([], True, [])


def test_session_address_is_external_and_never_an_edge():
    nodes = {'node:1': _node('node:1', parent='root')}
    def resolver(token):
        return 'web:peer' if token == 'a1b2c3d4' else ''

    targets, external, problems = resolve_wait_targets(
        waiter=nodes['node:1'],
        waiting_for='session:a1b2c3d4',
        node_map=nodes,
        resolve_session=resolver,
    )
    assert (targets, external, problems) == ([], True, [])


def test_session_address_without_resolver_is_accepted():
    nodes = {'node:1': _node('node:1', parent='root')}
    targets, external, problems = resolve_wait_targets(
        waiter=nodes['node:1'], waiting_for='session:web:peer', node_map=nodes
    )
    assert (targets, external, problems) == ([], True, [])


def test_unknown_session_is_a_problem():
    nodes = {'node:1': _node('node:1', parent='root')}
    def resolver(_token):
        return ''

    targets, external, problems = resolve_wait_targets(
        waiter=nodes['node:1'],
        waiting_for='session:deadbeef',
        node_map=nodes,
        resolve_session=resolver,
    )
    assert targets == []
    assert problems == [
        {'target': 'session:deadbeef', 'reason': 'wait_target_session_missing'}
    ]


def test_parent_resolves_to_the_parent_id():
    nodes = {
        'root': _node('root'),
        'node:1': _node('node:1', parent='root'),
    }
    targets, external, problems = resolve_wait_targets(
        waiter=nodes['node:1'], waiting_for='parent', node_map=nodes
    )
    assert (targets, external, problems) == (['root'], False, [])


def test_parent_on_a_root_means_waiting_on_a_human():
    nodes = {'root': _node('root')}
    targets, external, problems = resolve_wait_targets(
        waiter=nodes['root'], waiting_for='parent', node_map=nodes
    )
    assert (targets, external, problems) == ([], True, [])


def test_sibling_is_a_legal_target():
    nodes = {
        'root': _node('root'),
        'node:a': _node('node:a', parent='root'),
        'node:b': _node('node:b', parent='root'),
    }
    targets, external, problems = resolve_wait_targets(
        waiter=nodes['node:a'], waiting_for='node:b', node_map=nodes
    )
    assert (targets, external, problems) == (['node:b'], False, [])


def test_missing_target_is_a_problem():
    nodes = {'node:a': _node('node:a', parent='root')}
    targets, _, problems = resolve_wait_targets(
        waiter=nodes['node:a'], waiting_for='node:ghost', node_map=nodes
    )
    assert targets == []
    assert problems == [{'target': 'node:ghost', 'reason': 'wait_target_not_in_task'}]


def test_terminal_target_is_refused_instead_of_parked():
    nodes = {
        'root': _node('root'),
        'node:a': _node('node:a', parent='root'),
        'node:b': _node('node:b', parent='root', status='success'),
    }
    targets, _, problems = resolve_wait_targets(
        waiter=nodes['node:a'], waiting_for='node:b', node_map=nodes
    )
    assert targets == []
    assert problems == [{'target': 'node:b', 'reason': 'wait_target_terminal'}]


def test_a_target_that_cannot_address_the_waiter_is_refused():
    nodes = {
        'root': _node('root'),
        'node:mid': _node('node:mid', parent='root'),
        'node:a': _node('node:a', parent='root'),
        'node:cousin': _node('node:cousin', parent='node:mid'),
    }
    targets, _, problems = resolve_wait_targets(
        waiter=nodes['node:a'], waiting_for='node:cousin', node_map=nodes
    )
    assert targets == []
    assert problems == [
        {'target': 'node:cousin', 'reason': 'wait_target_not_messageable:not_messageable'}
    ]


def test_duplicate_targets_are_collapsed():
    nodes = {
        'root': _node('root'),
        'node:a': _node('node:a', parent='root'),
        'node:b': _node('node:b', parent='root'),
    }
    targets, _, problems = resolve_wait_targets(
        waiter=nodes['node:a'], waiting_for=['node:b', 'node:b'], node_map=nodes
    )
    assert (targets, problems) == (['node:b'], [])


# --- wait edges -------------------------------------------------------------


def _frames(*node_ids: str, phase: str = 'waiting_explicit') -> dict[str, dict]:
    return {node_id: {'phase': phase} for node_id in node_ids}


def _with_targets(node: SimpleNamespace, *targets: str) -> SimpleNamespace:
    node.metadata[NODE_WAIT_TARGETS_KEY] = list(targets)
    return node


def test_mutual_declaration_is_a_cycle():
    a = _with_targets(_node('node:a', parent='root'), 'node:b')
    b = _with_targets(_node('node:b', parent='root'), 'node:a')
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    cycles = find_wait_cycles(nodes)
    assert len(cycles) == 1
    assert set(cycles[0]) == {'node:a', 'node:b'}


def test_one_sided_wait_is_not_a_cycle():
    a = _with_targets(_node('node:a', parent='root'), 'node:b')
    b = _node('node:b', parent='root')
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_wait_cycles(nodes) == []


def test_a_running_target_does_not_form_an_edge():
    a = _with_targets(_node('node:a', parent='root'), 'node:b')
    b = _with_targets(_node('node:b', parent='root'), 'node:a')
    frames = {'node:a': {'phase': 'waiting_explicit'}, 'node:b': {'phase': 'waiting_tool_results'}}
    nodes = build_wait_nodes(records=[a, b], frames=frames)
    assert find_wait_cycles(nodes) == []


def test_a_terminal_target_does_not_form_an_edge():
    a = _with_targets(_node('node:a', parent='root'), 'node:b')
    b = _with_targets(_node('node:b', parent='root', status='failed'), 'node:a')
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_wait_cycles(nodes) == []


def test_waiting_on_a_human_never_forms_an_edge():
    a = _node('node:a', parent='root')
    b = _with_targets(_node('node:b', parent='root'), 'node:a')
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_wait_cycles(nodes) == []


def test_paused_node_forms_no_wait_edge():
    a = _with_targets(_node('node:a', parent='root'), 'node:b')
    b = _with_targets(_node('node:b', parent='root'), 'node:a')
    b.is_paused = True
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    # 暂停只由显式恢复动作清位：它既不是唤醒源，也不会被消息叫醒。
    assert find_wait_cycles(nodes) == []


# --- wake notice ------------------------------------------------------------


def test_gone_message_carries_the_note_and_the_reason():
    body = MainRuntimeService._waiter_gone_message(
        note='等兄弟汇总',
        goal='汇总分支',
        gone_node_id='node:b',
        event='terminal',
        detail='已产出三条结论',
    )
    assert '你上次停靠时在等：等兄弟汇总' in body
    assert 'node:b' in body
    assert '已结束' in body
    assert '已产出三条结论' in body


def test_paused_message_reads_as_paused():
    body = MainRuntimeService._waiter_gone_message(
        note='',
        goal='汇总分支',
        gone_node_id='node:b',
        event='paused',
        detail='看门狗判停',
    )
    assert '已暂停' in body
    assert '看门狗判停' in body


# --- all-parked invariant ---------------------------------------------------


def _parked(node: SimpleNamespace, *, external: bool = False) -> SimpleNamespace:
    if external:
        node.metadata[NODE_WAIT_EXTERNAL_KEY] = True
    return node


def test_all_parked_without_an_external_waker_is_a_deadlock():
    a = _parked(_node('node:a', parent='root'))
    b = _parked(_node('node:b', parent='root'))
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_all_parked_waits(nodes) == ['node:a', 'node:b']


def test_an_external_declaration_legitimises_the_all_parked_state():
    a = _parked(_node('node:a', parent='root'), external=True)
    b = _parked(_node('node:b', parent='root'))
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_all_parked_waits(nodes) is None


def test_a_running_execution_node_is_a_reachable_waker():
    a = _parked(_node('node:a', parent='root'))
    b = _node('node:b', parent='root')
    frames = {'node:a': {'phase': 'waiting_explicit'}, 'node:b': {'phase': 'before_model'}}
    nodes = build_wait_nodes(records=[a, b], frames=frames)
    assert find_all_parked_waits(nodes) is None


def test_waiting_children_counts_as_idle():
    # 等子节点的父节点不持有回合，也不是唤醒候选（它在等结果，叫醒它没用）；
    # 真正该叫醒的是停在信箱上的那个节点。
    a = _parked(_node('node:a', parent='root'))
    b = _node('node:b', parent='root')
    frames = {'node:a': {'phase': 'waiting_explicit'}, 'node:b': {'phase': 'waiting_children'}}
    nodes = build_wait_nodes(records=[a, b], frames=frames)
    assert find_all_parked_waits(nodes) == ['node:a']


def test_terminal_nodes_are_ignored():
    a = _parked(_node('node:a', parent='root'))
    done = _node('node:b', parent='root', status='success')
    nodes = build_wait_nodes(records=[a, done], frames=_frames('node:a', 'node:b'))
    assert find_all_parked_waits(nodes) == ['node:a']


def test_an_idle_acceptance_node_does_not_mask_the_deadlock():
    a = _parked(_node('node:a', parent='root'))
    verifier = _node('node:v', parent='node:a', kind='acceptance')
    nodes = build_wait_nodes(records=[a, verifier], frames=_frames('node:a'))
    assert find_all_parked_waits(nodes) == ['node:a']


def test_no_explicit_park_means_nothing_to_break():
    a = _node('node:a', parent='root')
    nodes = build_wait_nodes(records=[a], frames={'node:a': {'phase': 'before_model'}})
    assert find_all_parked_waits(nodes) is None


def test_shallowest_parked_node_is_listed_first():
    deep = _parked(_node('node:deep', parent='node:mid'))
    deep.depth = 5
    shallow = _parked(_node('node:shallow', parent='root'))
    shallow.depth = 1
    nodes = build_wait_nodes(records=[deep, shallow], frames=_frames('node:deep', 'node:shallow'))
    assert find_all_parked_waits(nodes) == ['node:shallow', 'node:deep']


def test_a_node_with_injectable_unread_is_not_forced_awake():
    # 信箱里的可注入未读就是唤醒源；派发路径会为它开回合，不需要死锁兜底点火。
    a = _parked(_node('node:a', parent='root'))
    b = _parked(_node('node:b', parent='root'))
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_all_parked_waits(nodes, wakeable_node_ids={'node:a'}) == ['node:b']


def test_all_parked_but_wakeable_means_no_deadlock():
    a = _parked(_node('node:a', parent='root'))
    nodes = build_wait_nodes(records=[a], frames=_frames('node:a'))
    assert find_all_parked_waits(nodes, wakeable_node_ids={'node:a'}) is None


def test_paused_nodes_do_not_make_an_all_parked_deadlock():
    a = _parked(_node('node:a', parent='root'))
    b = _parked(_node('node:b', parent='root'))
    a.is_paused = True
    b.is_paused = True
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    # 显式暂停等的是恢复动作，不是唤醒源：不能当成死锁反复点火。
    assert find_all_parked_waits(nodes) is None


def test_a_node_still_running_tools_is_not_a_silent_park():
    # 相位写着停靠、帧里却还有在飞工具调用：这是 stranded 形态，交给重派与看门狗，
    # 等待图不能抢在它们前面把节点叫醒。
    a = _parked(_node('node:a', parent='root'))
    b = _parked(_node('node:b', parent='root'))
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_all_parked_waits(nodes, busy_node_ids={'node:b'}) is None


def test_an_armed_wake_is_not_a_deadlock():
    # 自设闹钟或节点事件订阅在臂：唤醒源在场，等待图不该点火（实盘
    # task:93f215c1db72 每日档根节点被提前 3～9.5 小时叫醒）。
    a = _parked(_node('node:a', parent='root'))
    nodes = build_wait_nodes(records=[a], frames=_frames('node:a'))
    assert find_all_parked_waits(nodes, armed_wake_node_ids={'node:a'}) is None


def test_an_armed_wake_only_exempts_its_own_node():
    # 豁免按节点算：兄弟节点没有任何唤醒源，照旧是死锁候选。
    a = _parked(_node('node:a', parent='root'))
    b = _parked(_node('node:b', parent='root'))
    nodes = build_wait_nodes(records=[a, b], frames=_frames('node:a', 'node:b'))
    assert find_all_parked_waits(nodes, armed_wake_node_ids={'node:a'}) == ['node:b']


# --- targeted wake ----------------------------------------------------------


def _service(records: list[SimpleNamespace], delivered: list[dict]) -> MainRuntimeService:
    service = object.__new__(MainRuntimeService)
    service.store = SimpleNamespace(list_nodes=lambda task_id: records)
    service.node_runner = SimpleNamespace(NODE_WAIT_NOTE_KEY='node_wait_note')
    service.normalize_task_id = lambda value: str(value)

    async def _deliver(**payload):
        delivered.append(payload)
        return {'status': 'delivered'}

    service.deliver_node_message = _deliver
    return service


@pytest.mark.asyncio
async def test_only_nodes_that_declared_the_target_are_woken():
    waiter = _with_targets(_node('node:a', parent='root'), 'node:b')
    waiter.metadata['node_wait_note'] = '等 b 的结论'
    bystander = _with_targets(_node('node:c', parent='root'), 'node:d')
    gone = _node('node:b', parent='root', status='success')
    delivered: list[dict] = []
    service = _service([waiter, bystander, gone], delivered)

    await service._notify_node_waiters(
        task_id='task:1',
        gone_node_id='node:b',
        event='terminal',
        detail='三条结论',
        goal='汇总分支',
    )

    assert len(delivered) == 1
    assert delivered[0]['target_node_id'] == 'node:a'
    assert delivered[0]['origin'] == 'frontdoor'
    assert '等 b 的结论' in delivered[0]['message']
    assert '三条结论' in delivered[0]['message']


@pytest.mark.asyncio
async def test_terminal_nodes_are_not_woken():
    waiter = _with_targets(_node('node:a', parent='root', status='failed'), 'node:b')
    delivered: list[dict] = []
    service = _service([waiter], delivered)

    await service._notify_node_waiters(
        task_id='task:1', gone_node_id='node:b', event='paused', detail='x'
    )

    assert delivered == []


@pytest.mark.asyncio
async def test_held_batch_parent_is_skipped():
    parent = _with_targets(_node('node:p', parent='root'), 'node:b')
    sibling = _with_targets(_node('node:a', parent='root'), 'node:b')
    delivered: list[dict] = []
    service = _service([parent, sibling], delivered)

    await service._notify_node_waiters(
        task_id='task:1',
        gone_node_id='node:b',
        event='terminal',
        skip_node_ids={'node:p'},
    )

    assert [item['target_node_id'] for item in delivered] == ['node:a']


# --- the park itself --------------------------------------------------------


class _Record:
    def __init__(self, node_id: str, *, parent: str = '', status: str = 'in_progress') -> None:
        self.node_id = node_id
        self.parent_node_id = parent
        self.status = status
        self.node_kind = 'execution'
        self.depth = 1
        self.metadata: dict = {}

    def model_copy(self, *, update: dict | None = None) -> _Record:
        clone = _Record(self.node_id, parent=self.parent_node_id, status=self.status)
        clone.metadata = dict((update or {}).get('metadata') or self.metadata)
        return clone


class _ParkStore:
    def __init__(self, records: list[_Record], *, tool_jobs: list[dict] | None = None) -> None:
        self._records = {record.node_id: record for record in records}
        self._tool_jobs = list(tool_jobs or [])

    def list_nodes(self, task_id: str) -> list[_Record]:
        _ = task_id
        return list(self._records.values())

    def update_node(self, node_id: str, mutate) -> None:
        self._records[node_id] = mutate(self._records[node_id])

    def list_tool_jobs(self, **_kwargs) -> list[dict]:
        return list(self._tool_jobs)


class _ParkLog:
    def __init__(self) -> None:
        self.frames: dict[str, dict] = {}

    def update_frame(self, task_id: str, node_id: str, mutate) -> None:
        _ = task_id
        self.frames[node_id] = mutate(self.frames.get(node_id) or {})


def _park_runner(records: list[_Record], *, tool_jobs: list[dict] | None = None):
    from main.runtime.node_runner import NodeRunner

    runner = object.__new__(NodeRunner)
    runner._store = _ParkStore(records, tool_jobs=tool_jobs)
    runner._log_service = _ParkLog()
    runner._pending_node_notifications = lambda task_id, node_id: []
    runner._node_background_job_manager = None
    return runner


@pytest.mark.asyncio
async def test_undeclared_park_keeps_the_old_shape():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    runner = _park_runner([root, node])

    result = await runner._enter_wait(task_id='task:1', node=node, note='等消息')

    assert result['status'] == 'parked'
    assert result['waiting_for'] == {'targets': [], 'external': False, 'tool': False}
    assert runner._store.list_nodes('task:1')[1].metadata[NODE_WAIT_TARGETS_KEY] == []
    assert runner._log_service.frames['node:a']['phase'] == 'waiting_explicit'


@pytest.mark.asyncio
async def test_declared_sibling_is_persisted_for_the_reverse_lookup():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    sibling = _Record('node:b', parent='root')
    runner = _park_runner([root, node, sibling])

    result = await runner._enter_wait(
        task_id='task:1', node=node, note='等兄弟', waiting_for='node:b'
    )

    assert result['status'] == 'parked'
    assert result['waiting_for'] == {'targets': ['node:b'], 'external': False, 'tool': False}
    assert runner._store.list_nodes('task:1')[1].metadata[NODE_WAIT_TARGETS_KEY] == ['node:b']


@pytest.mark.asyncio
async def test_session_target_parks_as_external():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    runner = _park_runner([root, node])
    runner._store.resolve_session_short_id = lambda token: 'web:peer' if token == 'a1b2c3d4' else ''

    result = await runner._enter_wait(
        task_id='task:1', node=node, note='等会话', waiting_for='session:a1b2c3d4'
    )

    assert result['status'] == 'parked'
    assert result['waiting_for'] == {'targets': [], 'external': True, 'tool': False}
    assert runner._store.list_nodes('task:1')[1].metadata[NODE_WAIT_EXTERNAL_KEY] is True


@pytest.mark.asyncio
async def test_invalid_target_hint_points_to_relocation_tools():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    runner = _park_runner([root, node])

    result = await runner._enter_wait(
        task_id='task:1', node=node, waiting_for='node:ghost'
    )

    assert result['status'] == 'not_parked_invalid_targets'
    assert 'view_node_tree' in result['hint']
    assert 'view_message_history' in result['hint']


@pytest.mark.asyncio
async def test_terminal_target_refuses_the_park():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    done = _Record('node:b', parent='root', status='success')
    runner = _park_runner([root, node, done])

    result = await runner._enter_wait(
        task_id='task:1', node=node, note='等兄弟', waiting_for='node:b'
    )

    assert result['status'] == 'not_parked_invalid_targets'
    assert result['problems'] == [{'target': 'node:b', 'reason': 'wait_target_terminal'}]
    assert NODE_WAIT_TARGETS_KEY not in runner._store.list_nodes('task:1')[1].metadata
    assert runner._log_service.frames == {}


# --- `tool`: the falsifiable declaration ------------------------------------


def test_tool_is_a_declaration_not_a_node_address():
    nodes = {'node:a': _node('node:a', parent='root')}
    assert resolve_wait_targets(waiter=nodes['node:a'], waiting_for='tool', node_map=nodes) == (
        [],
        False,
        [],
    )
    assert wants_tool_wait('tool') is True
    assert wants_tool_wait(['tool', 'node:b']) is True
    assert wants_tool_wait('frontdoor') is False
    assert wants_tool_wait(None) is False


def _live_job(node_id: str) -> dict:
    return {'job_id': 'tooljob:abc', 'node_id': node_id, 'status': 'running'}


def test_background_work_lookup_only_counts_this_node():
    from main.runtime.designed_idle import node_has_live_background_work

    store = _ParkStore([_Record('node:a')], tool_jobs=[_live_job('node:b')])
    assert node_has_live_background_work(store=store, task_id='task:1', node_id='node:a') is False
    assert node_has_live_background_work(store=store, task_id='task:1', node_id='node:b') is True


def test_background_work_lookup_sees_owned_processes(monkeypatch):
    from g3ku.runtime import tool_jobs as tool_jobs_module
    from main.runtime.designed_idle import node_has_live_background_work

    monkeypatch.setattr(
        tool_jobs_module,
        'owned_process_task_items',
        lambda task_id: [{'job_id': 'proc:4321', 'node_id': 'node:a', 'status': 'running'}],
    )
    store = _ParkStore([_Record('node:a')])
    assert node_has_live_background_work(store=store, task_id='task:1', node_id='node:a') is True


@pytest.mark.asyncio
async def test_tool_wait_is_refused_when_nothing_is_running():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    runner = _park_runner([root, node])

    result = await runner._enter_wait(
        task_id='task:1', node=node, note='等工具', waiting_for=['tool']
    )

    assert result['status'] == 'not_parked_no_background_tool'
    assert 'frontdoor' in result['hint']
    assert NODE_WAIT_TOOL_KEY not in runner._store.list_nodes('task:1')[1].metadata
    assert runner._log_service.frames == {}


@pytest.mark.asyncio
async def test_tool_wait_parks_when_the_job_is_alive():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    runner = _park_runner([root, node], tool_jobs=[_live_job('node:a')])

    result = await runner._enter_wait(
        task_id='task:1', node=node, note='等工具', waiting_for=['tool']
    )

    assert result['status'] == 'parked'
    assert result['waiting_for'] == {'targets': [], 'external': False, 'tool': True}
    assert runner._store.list_nodes('task:1')[1].metadata[NODE_WAIT_TOOL_KEY] is True
    assert runner._log_service.frames['node:a']['phase'] == 'waiting_explicit'


@pytest.mark.asyncio
async def test_tool_wait_does_not_grant_the_frontdoor_exemption():
    root = _Record('root')
    node = _Record('node:a', parent='root')
    runner = _park_runner([root, node], tool_jobs=[_live_job('node:a')])

    await runner._enter_wait(task_id='task:1', node=node, note='等工具', waiting_for=['tool'])

    metadata = runner._store.list_nodes('task:1')[1].metadata
    assert metadata[NODE_WAIT_EXTERNAL_KEY] is False


@pytest.mark.asyncio
async def test_unread_wins_over_the_missing_tool_check():
    # 作业刚终态、结果已落箱：应该注入未读让回合继续，而不是报"没有在跑的工具"。
    root = _Record('root')
    node = _Record('node:a', parent='root')
    runner = _park_runner([root, node])
    runner._pending_node_notifications = lambda task_id, node_id: [
        SimpleNamespace(status='delivered', payload={})
    ]

    result = await runner._enter_wait(
        task_id='task:1', node=node, note='等工具', waiting_for=['tool']
    )

    assert result['status'] == 'not_parked_unread_present'
    assert result['unread_injected'] == 1


def test_a_tool_declaration_with_a_live_job_is_not_a_deadlock():
    node = _node('node:a', parent='root')
    node.metadata[NODE_WAIT_TOOL_KEY] = True
    nodes = build_wait_nodes(records=[node], frames=_frames('node:a'))
    assert find_all_parked_waits(nodes, tool_live_node_ids={'node:a'}) is None


def test_a_tool_declaration_with_an_empty_ledger_is_force_woken():
    node = _node('node:a', parent='root')
    node.metadata[NODE_WAIT_TOOL_KEY] = True
    nodes = build_wait_nodes(records=[node], frames=_frames('node:a'))
    # 台账空了：那条 always-waking 消息不会来，必须落回强制唤醒。
    assert find_all_parked_waits(nodes) == ['node:a']


# --- the reverse lookup against the child's own outcome lane -----------------

from main.models import NodeRecord, TaskRecord  # noqa: E402

STAMP = '2026-11-06T09:00:00+08:00'
TASK = 'task:waiter-lane'
ROOT = 'node:root'
PARENT = 'node:parent'
CHILD = 'node:child'
SIBLING = 'node:sibling'


def _store_service(tmp_path):
    return MainRuntimeService(
        chat_backend=SimpleNamespace(),
        workspace_root=tmp_path,
        store_path=tmp_path / 'runtime.sqlite3',
        files_base_dir=tmp_path / 'tasks',
        artifact_dir=tmp_path / 'artifacts',
        governance_store_path=tmp_path / 'governance.sqlite3',
        execution_mode='web',
    )


def _record(node_id: str, *, parent: str, depth: int, status='in_progress', metadata=None):
    return NodeRecord(
        node_id=node_id,
        task_id=TASK,
        parent_node_id=parent,
        root_node_id=ROOT,
        depth=depth,
        status=status,
        node_kind='execution',
        goal=f'goal of {node_id}',
        prompt='p',
        final_output='done' if status == 'success' else '',
        created_at=STAMP,
        updated_at=STAMP,
        metadata=dict(metadata or {}),
    )


def _seed(service, *, wait_all: bool) -> None:
    service.store.upsert_task(
        TaskRecord(
            task_id=TASK,
            title='t',
            user_request='u',
            root_node_id=ROOT,
            session_id='web:test',
            created_at=STAMP,
            updated_at=STAMP,
        )
    )
    declaring = {
        NODE_WAIT_TARGETS_KEY: [CHILD],
        'node_wait_note': '等 child 的结论',
    }
    service.store.upsert_node(_record(ROOT, parent='', depth=0))
    service.store.upsert_node(
        _record(
            PARENT,
            parent=ROOT,
            depth=1,
            metadata={
                **declaring,
                'spawn_operations': {
                    'call:batch': {
                        'entries': [{'child_node_id': CHILD}],
                        'completed': False,
                        'wait_all_children': wait_all,
                    }
                },
            },
        )
    )
    service.store.upsert_node(
        _record(CHILD, parent=PARENT, depth=2, status='success',
                metadata={'spawn_owner_round_id': 'call:batch'})
    )
    service.store.upsert_node(_record(SIBLING, parent=PARENT, depth=2, metadata=declaring))


def _kinds(service, node_id: str) -> list[str]:
    return [
        str(item.kind or '')
        for item in (service.store.list_task_node_notifications(TASK, node_id) or [])
    ]


def _stub_wake(service, monkeypatch) -> None:
    async def wake(*, task_id: str, node_id: str, allow_pause_clear: bool = False) -> str:
        return 'resumed'

    monkeypatch.setattr(service, 'wake_node_on_message', wake)


@pytest.mark.asyncio
async def test_parent_is_not_told_the_result_is_gone_when_child_final_lands(tmp_path, monkeypatch):
    service = _store_service(tmp_path)
    _seed(service, wait_all=False)
    _stub_wake(service, monkeypatch)

    await service._deliver_child_final_message(task_id=TASK, node_id=CHILD)

    assert _kinds(service, PARENT) == ['child_final']
    assert _kinds(service, SIBLING) == ['frontdoor_notice']


@pytest.mark.asyncio
async def test_held_batch_parent_is_also_exempt_from_the_gone_notice(tmp_path, monkeypatch):
    service = _store_service(tmp_path)
    _seed(service, wait_all=True)
    _stub_wake(service, monkeypatch)

    await service._deliver_child_final_message(task_id=TASK, node_id=CHILD)

    assert _kinds(service, PARENT) == ['child_final']
    assert _kinds(service, SIBLING) == ['frontdoor_notice']


@pytest.mark.asyncio
async def test_parent_falls_back_to_the_gone_notice_when_child_final_raises(tmp_path, monkeypatch):
    service = _store_service(tmp_path)
    _seed(service, wait_all=False)
    _stub_wake(service, monkeypatch)
    real_deliver = service.deliver_node_message

    async def deliver(*, system_kind: str = '', **kwargs):
        if str(system_kind or '') == 'child_final':
            raise RuntimeError('mailbox down')
        return await real_deliver(system_kind=system_kind, **kwargs)

    monkeypatch.setattr(service, 'deliver_node_message', deliver)

    with pytest.raises(RuntimeError):
        await service._deliver_child_final_message(task_id=TASK, node_id=CHILD)

    assert _kinds(service, PARENT) == ['frontdoor_notice']
    assert _kinds(service, SIBLING) == ['frontdoor_notice']


@pytest.mark.asyncio
async def test_paused_parent_is_not_told_twice(tmp_path, monkeypatch):
    service = _store_service(tmp_path)
    _seed(service, wait_all=False)
    _stub_wake(service, monkeypatch)
    child = service.store.get_node(CHILD)
    service.store.upsert_node(
        child.model_copy(update={'status': 'in_progress', 'is_paused': True})
    )

    await service._deliver_child_abnormal_pause(task_id=TASK, node_id=CHILD, reason='无进展')

    assert _kinds(service, PARENT) == ['child_abnormal_pause']
    assert _kinds(service, SIBLING) == ['frontdoor_notice']
