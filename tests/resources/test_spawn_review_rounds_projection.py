from __future__ import annotations

from main.models import NodeRecord
from main.monitoring.log_service import TaskLogService


def _node_with_round(*, entries: list[dict], review: dict) -> NodeRecord:
    return NodeRecord(
        node_id='node:parent',
        task_id='task:spawn-review',
        root_node_id='node:parent',
        depth=0,
        goal='root',
        prompt='root prompt',
        created_at='2026-12-06T12:00:00+08:00',
        updated_at='2026-12-06T12:01:00+08:00',
        metadata={
            'spawn_operations': {
                'call:1': {
                    'specs': [],
                    'entries': entries,
                    'spawn_review': review,
                }
            }
        },
    )


def test_spawn_review_rounds_keep_rejection_reason_fields() -> None:
    node = _node_with_round(
        entries=[
            {
                'index': 0,
                'goal': 'blocked goal',
                'review_decision': 'blocked',
                'blocked_reason': '属于对父级执行产出做验收裁决',
                'blocked_suggestion': '给被验的执行节点写 acceptance_prompt',
            },
            {
                'index': 1,
                'goal': 'gated goal',
                'review_decision': 'allowed',
                'creation_gate': 'max_nodes',
                'creation_reject_reason': '任务节点总数上限 200 已不足以容纳本批',
            },
            {
                'index': 2,
                'goal': 'errored goal',
                'review_decision': 'allowed',
                'child_node_id': 'node:child',
                'runtime_error_text': 'RuntimeError: child pipeline crashed',
            },
        ],
        review={
            'round_id': 'call:1',
            'allowed_indexes': [1, 2],
            'blocked_specs': [
                {
                    'index': 0,
                    'reason': '属于对父级执行产出做验收裁决',
                    'suggestion': '给被验的执行节点写 acceptance_prompt',
                }
            ],
        },
    )

    rounds = TaskLogService._spawn_review_rounds_payload(node)

    assert len(rounds) == 1
    entries = rounds[0]['entries']
    assert entries[0]['blocked_reason'] == '属于对父级执行产出做验收裁决'
    assert entries[0]['child_node_id'] == ''
    assert entries[1]['creation_gate'] == 'max_nodes'
    assert entries[1]['creation_reject_reason'] == '任务节点总数上限 200 已不足以容纳本批'
    assert entries[2]['runtime_error_text'] == 'RuntimeError: child pipeline crashed'
