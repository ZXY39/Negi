"""Design-idle exemption counts armed wakes as external wake sources.

A daily recurring node parks for ~24h between fires; without this it would draw a
stall notice every bucket. The same holds for a pending one-shot alarm and for an
enabled node-targeted event subscription: both are wake sources the runtime can
read off a row. The unread gate stays: a wake that should have fired but left the
node parked with injectable unread is still reported as suspected stall.
"""

from __future__ import annotations

from types import SimpleNamespace

from main.runtime.designed_idle import task_is_designed_idle
from main.runtime.wait_graph import NODE_WAIT_EXTERNAL_KEY

TASK = 'task:idle'
NODE = 'node:root'


class _FakeStore:
    def __init__(self, nodes, timers=(), notifications=(), subscriptions=()):
        self._nodes = list(nodes)
        self._timers = list(timers)
        self._notifications = list(notifications)
        self._subscriptions = list(subscriptions)

    def list_nodes(self, task_id):
        return self._nodes

    def list_task_node_timers(self, task_id):
        return self._timers

    def list_task_node_notifications(self, task_id, node_id):
        return self._notifications

    def list_event_subscriptions(self, **kwargs):
        return self._subscriptions


def _node(*, status='in_progress', paused=False, phase='waiting_explicit', metadata=None):
    return SimpleNamespace(
        node_id=NODE,
        node_kind='execution',
        status=status,
        is_paused=paused,
        pause_requested=False,
        metadata=dict(metadata or {}),
    ), {NODE: phase}


def _recurring():
    return SimpleNamespace(node_id=NODE, kind='recurring')


def _subscription(*, enabled=True, target_kind='node', task_id=TASK, node_id=NODE):
    return {'enabled': enabled, 'target_kind': target_kind, 'task_id': task_id, 'node_id': node_id}


def _idle(store, phases):
    return task_is_designed_idle(
        store=store, log_service=None, task_id=TASK, runtime_state={'node_phases': phases},
    )


def test_recurring_timer_counts_as_external_wake_source():
    node, phases = _node()
    store = _FakeStore([node], timers=[_recurring()])
    assert _idle(store, phases) is True


def test_pending_once_timer_counts_as_external_wake_source():
    # 一次性闹钟的行在＝唤醒在臂（投递成功即删行），与周期档同口径。
    node, phases = _node()
    store = _FakeStore([node], timers=[SimpleNamespace(node_id=NODE, kind='once')])
    assert _idle(store, phases) is True


def test_enabled_node_subscription_counts_as_external_wake_source():
    node, phases = _node()
    store = _FakeStore([node], subscriptions=[_subscription()])
    assert _idle(store, phases) is True


def test_disabled_subscription_is_not_a_wake_source():
    node, phases = _node()
    store = _FakeStore([node], subscriptions=[_subscription(enabled=False)])
    assert _idle(store, phases) is False


def test_subscription_for_another_task_or_session_is_not_a_wake_source():
    node, phases = _node()
    store = _FakeStore(
        [node],
        subscriptions=[
            _subscription(task_id='task:other'),
            _subscription(target_kind='session'),
        ],
    )
    assert _idle(store, phases) is False


def test_recurring_with_injectable_unread_is_not_idle():
    node, phases = _node()
    unread = SimpleNamespace(status='delivered', held_at='')
    store = _FakeStore([node], timers=[_recurring()], notifications=[unread])
    assert _idle(store, phases) is False


def test_paused_node_is_not_idle_even_with_recurring():
    node, phases = _node(paused=True)
    store = _FakeStore([node], timers=[_recurring()])
    assert _idle(store, phases) is False


def test_running_phase_is_not_idle_even_with_recurring():
    node, phases = _node(phase='waiting_tool_results')
    store = _FakeStore([node], timers=[_recurring()])
    assert _idle(store, phases) is False


def test_wait_external_metadata_still_counts_without_timer():
    node, phases = _node(metadata={NODE_WAIT_EXTERNAL_KEY: True})
    store = _FakeStore([node])
    assert _idle(store, phases) is True


def test_terminal_node_alone_is_not_idle():
    node, phases = _node(status='success')
    store = _FakeStore([node], timers=[_recurring()])
    assert _idle(store, phases) is False


class _NarrowStore(_FakeStore):
    """窄读口：只回判据要的那几个键，形状与 SQL 侧 json_extract 投影一致。"""

    def list_node_idle_projections(self, task_id):
        return [
            {
                'node_id': node.node_id,
                'status': node.status,
                'node_kind': node.node_kind,
                'is_paused': node.is_paused,
                'pause_requested': node.pause_requested,
                'wait_external': bool((node.metadata or {}).get(NODE_WAIT_EXTERNAL_KEY)),
                'wait_tool': False,
            }
            for node in self._nodes
        ]


def test_narrow_projection_verdicts_match_full_node_read():
    """窄读与整行读必须给出同一判据：待命判定换读口不改口径。"""
    scenarios = [
        (_node(), [_recurring()], True),
        (_node(), [SimpleNamespace(node_id=NODE, kind='once')], True),
        (_node(phase='waiting_tool_results'), [_recurring()], False),
        (_node(paused=True), [_recurring()], False),
        (_node(status='success'), [_recurring()], False),
        (_node(metadata={NODE_WAIT_EXTERNAL_KEY: True}), [], True),
    ]
    for (node, phases), timers, expected in scenarios:
        full = _idle(_FakeStore([node], timers=timers), phases)
        narrow = _idle(_NarrowStore([node], timers=timers), phases)
        assert narrow == full == expected


def test_narrow_projection_falls_back_to_full_read_on_failure():
    """窄读口抛错（json1 不可用）时回落整行读，判据不许因此变。"""

    class _BrokenNarrowStore(_FakeStore):
        def list_node_idle_projections(self, task_id):
            raise RuntimeError('no such function: json_extract')

    node, phases = _node(metadata={NODE_WAIT_EXTERNAL_KEY: True})
    assert _idle(_BrokenNarrowStore([node]), phases) is True
