"""节点详情「参数」面板按 tool_call_id 回取完整入参的窄口。

摘要档工具步只带 160 字预览（`arguments_truncated`），面板点开时走这条道：落账的调用读
工具结果行；在飞调用还没落账，入参原文在节点 output 的模型调用行里。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from main.monitoring.query_service import TaskQueryService

TASK_ID = 'task:args-lane'
NODE_ID = 'node:root'


class _Store:
    def __init__(self, *, tool_results=None, node=None, node_record=None) -> None:
        self._tool_results = dict(tool_results or {})
        self._node = node
        self._node_record = node_record

    def get_task(self, task_id):
        return SimpleNamespace(task_id=TASK_ID) if str(task_id) == TASK_ID else None

    def get_node(self, node_id):
        return self._node

    def get_task_node(self, node_id):
        return self._node_record

    def get_task_node_tool_result(self, task_id, node_id, tool_call_id):
        return self._tool_results.get(str(tool_call_id or '').strip())


class _LogService:
    def __init__(self, entries=()) -> None:
        self._entries = list(entries)

    def resolve_node_output_entries(self, node):
        return list(self._entries)


def _service(store, entries=()) -> TaskQueryService:
    return TaskQueryService(store=store, file_store=None, log_service=_LogService(entries))


def _store_with_node(**kwargs) -> _Store:
    return _Store(
        node=SimpleNamespace(task_id=TASK_ID, node_id=NODE_ID),
        node_record=SimpleNamespace(task_id=TASK_ID),
        **kwargs,
    )


def test_settled_call_reads_the_stored_arguments() -> None:
    full = json.dumps({'command': 'git status'}, ensure_ascii=False, indent=2)
    store = _store_with_node(tool_results={'call:1': SimpleNamespace(arguments_text=full)})

    payload = _service(store).get_node_tool_arguments(TASK_ID, NODE_ID, 'call:1')

    assert payload['found'] is True
    assert payload['arguments_text'] == full


def test_in_flight_call_falls_back_to_the_model_tool_call_row() -> None:
    entry = SimpleNamespace(
        tool_calls=[{'id': 'call:2', 'name': 'exec', 'arguments': {'command': 'sleep 1'}}]
    )

    payload = _service(_store_with_node(), [entry]).get_node_tool_arguments(TASK_ID, NODE_ID, 'call:2')

    assert payload['found'] is True
    assert json.loads(payload['arguments_text']) == {'command': 'sleep 1'}


def test_empty_arguments_row_is_reported_as_no_arguments() -> None:
    store = _store_with_node(tool_results={'call:3': SimpleNamespace(arguments_text='')})

    payload = _service(store).get_node_tool_arguments(TASK_ID, NODE_ID, 'call:3')

    assert payload['found'] is True
    assert payload['arguments_text'] == '{}'


def test_unknown_call_is_reported_as_not_found() -> None:
    payload = _service(_store_with_node()).get_node_tool_arguments(TASK_ID, NODE_ID, 'call:missing')

    assert payload['found'] is False
    assert payload['arguments_text'] == ''


def test_unknown_node_returns_none() -> None:
    assert _service(_Store()).get_node_tool_arguments(TASK_ID, NODE_ID, 'call:1') is None
