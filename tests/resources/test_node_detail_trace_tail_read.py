"""节点详情 full 档 / 分页口的尾部直取车道：只为窗口那几轮造轨迹，不整表读工具结果。

实盘 `task:93f215c1db72` 根节点 6,956 轮、7,233 行工具结果（25 MB）：整表读 0.19–0.74 s，
而 `ORDER BY order_index LIMIT ? OFFSET ?` 取尾 300 行只要 4–6 ms（OFFSET 跳过的那一段
只走 `idx_task_node_tool_results_task_node_order`，不碰 `payload_json`）。行序与调用顺序
在实盘上零逆序，`order_index` 连续且单调，所以按「切片之前的调用数」减余量取一页再按
call id 校验覆盖是安全的；覆盖不全就翻倍余量重取，到上限回落整表读。
"""

from types import SimpleNamespace

from main.monitoring.models import TaskProjectionToolResultRecord
from main.monitoring.query_service import (
    NODE_DETAIL_TRACE_TURN_WINDOW,
    TaskQueryService,
)

TASK_ID = 'task:tail-read'
NODE_ID = 'node:root'
TURN_COUNT = 600


def _entry(seq: int) -> SimpleNamespace:
    return SimpleNamespace(
        seq=seq,
        content=f'进展 {seq}',
        content_ref='',
        created_at=f'2026-12-07T10:{seq // 60:02d}:{seq % 60:02d}',
        thinking=None,
        reasoning_content='',
        tool_calls=[
            {'id': f'call-{seq}-0', 'name': 'exec', 'arguments': {'command': 'ls'}},
            {'id': f'call-{seq}-1', 'name': 'read', 'arguments': {'path': '/tmp'}},
        ],
    )


def _tool_result(seq: int, index: int, order_index: int) -> TaskProjectionToolResultRecord:
    return TaskProjectionToolResultRecord(
        tool_call_id=f'call-{seq}-{index}',
        task_id=TASK_ID,
        node_id=NODE_ID,
        order_index=order_index,
        tool_name='exec' if index == 0 else 'read',
        status='success',
        arguments_text='{"command":"ls"}',
        output_preview_text=f'preview-{seq}-{index}',
        output_ref=f'artifact:out-{seq}-{index}',
        payload={'parsed_payload': {}},
    )


class _Node:
    node_id = NODE_ID
    task_id = TASK_ID
    status = 'in_progress'
    prompt = 'prompt'
    goal = 'goal'
    final_output = ''
    final_output_ref = ''
    check_result = ''
    check_result_ref = ''
    input_ref = ''
    input = ''
    updated_at = '2026-12-07T10:00:00+08:00'
    is_paused = False
    pause_reason = ''
    metadata: dict = {}

    def __init__(self, entries: list[SimpleNamespace]) -> None:
        self.output = entries

    def model_copy(self, *, update: dict):
        clone = _Node(list(update.get('output', self.output)))
        return clone


class _DetailRecord:
    node_id = NODE_ID
    task_id = TASK_ID
    execution_trace_ref = ''
    updated_at = '2026-12-07T10:00:00+08:00'

    def __init__(self) -> None:
        self.payload = {
            'node_id': NODE_ID,
            'task_id': TASK_ID,
            'execution_trace_summary': {},
            'execution_trace_ref': '',
            'token_usage_by_model': [],
        }

    def __getattr__(self, name: str) -> str:
        return ''


class _Store:
    def __init__(self, entries: list[SimpleNamespace], rows: list[TaskProjectionToolResultRecord]) -> None:
        self._entries = entries
        self._rows = rows
        self.record = _DetailRecord()
        self.range_calls: list[tuple[int, int]] = []
        self.full_reads = 0

    def get_task(self, task_id):
        return SimpleNamespace(task_id=task_id, root_node_id=NODE_ID)

    def get_task_node_detail(self, node_id):
        return self.record

    def get_task_node(self, node_id):
        return SimpleNamespace(node_id=node_id, task_id=TASK_ID, payload={})

    def get_node(self, node_id):
        return _Node(self._entries)

    def get_task_node_pause(self, node_id):
        return None

    def list_task_node_tool_results(self, task_id, node_id):
        self.full_reads += 1
        return list(self._rows)

    def count_task_node_tool_results(self, task_id, node_id):
        return len(self._rows)

    def get_task_node_tool_result_order_index(self, task_id, node_id, tool_call_id):
        for row in self._rows:
            if str(row.tool_call_id or '') == str(tool_call_id or ''):
                return int(row.order_index)
        return None

    def count_task_node_tool_results_before(self, task_id, node_id, order_index):
        return sum(1 for row in self._rows if int(row.order_index) < int(order_index))

    def list_task_node_tool_results_range(self, task_id, node_id, *, offset: int, limit: int):
        self.range_calls.append((int(offset), int(limit)))
        return list(self._rows[offset: offset + limit])


class _LogService:
    def resolve_node_input_text(self, runtime_node):
        return ''

    def resolve_node_output_entries(self, node):
        return list(getattr(node, 'output', None) or [])

    def resolve_content_ref(self, ref):
        return f'full:{ref}'

    def read_runtime_frame(self, task_id, node_id):
        return {}

    def read_runtime_frame_payload(self, task_id, node_id):
        return {}

    def sync_node_read_model(self, task_id, node_id, *, externalize_execution_trace: bool = True):
        return None


def _service(*, turn_count: int = TURN_COUNT, missing: set[str] | None = None) -> tuple[TaskQueryService, _Store]:
    entries = [_entry(seq) for seq in range(1, turn_count + 1)]
    rows: list[TaskProjectionToolResultRecord] = []
    order = 0
    for seq in range(1, turn_count + 1):
        for index in (0, 1):
            order += 1
            if missing and f'call-{seq}-{index}' in missing:
                continue
            rows.append(_tool_result(seq, index, order))
    store = _Store(entries, rows)
    service = TaskQueryService(store=store, file_store=None, log_service=_LogService())
    service._node_message_list = lambda **kwargs: []  # type: ignore[assignment]
    service._node_sent_message_list = lambda **kwargs: []  # type: ignore[assignment]
    # 「提交输出 / 验收结果」两区的倒序历史同样读台账，这一档不测它。
    service._node_acceptance_history = lambda **kwargs: ([], [])  # type: ignore[assignment]
    return service, store


def test_full_detail_window_reads_only_the_tail_rows() -> None:
    service, store = _service()

    detail = service.get_node_detail(TASK_ID, NODE_ID, detail_level='full')

    assert store.full_reads == 0, '多轮节点不该为窗口付整表读'
    assert store.range_calls, '走的是按 order_index 的范围读'
    window = NODE_DETAIL_TRACE_TURN_WINDOW
    assert detail.execution_trace_window == {
        'total_turns': TURN_COUNT,
        'window_turns': window,
        'truncated': True,
        'first_seq': TURN_COUNT - window + 1,
        'last_seq': TURN_COUNT,
    }
    assert detail.execution_trace_total_turns == TURN_COUNT
    assert [int(turn['seq']) for turn in detail.execution_trace['turns']] == list(
        range(TURN_COUNT - window + 1, TURN_COUNT + 1)
    )
    assert len(detail.execution_trace['turns'][-1]['tools']) == 2
    assert store.range_calls[0][0] < TURN_COUNT * 2 - window * 2, '偏移落在窗口起点之前（减了余量）'


def test_history_gap_does_not_turn_every_tool_into_running() -> None:
    """output 历史有缺口（折叠丢段）时，窗口仍按真实行位置取页。

    条目只剩最近这 250 轮，而工具结果行仍是从第 1 轮起的全部 1,000 行：按「窗口之前有多少条
    条目」估偏移会落在 36 行处，取回的那一页与窗口完全不相交，位置判据又分不出前后，于是返回
    空结果集——窗口里每个工具步都被画成在飞。锚点按 call id 主键查真实行位置，不受缺口影响。
    """
    turn_count = 500
    surviving = 250
    entries = [_entry(seq) for seq in range(turn_count - surviving + 1, turn_count + 1)]
    rows: list[TaskProjectionToolResultRecord] = []
    order = 0
    for seq in range(1, turn_count + 1):
        for index in (0, 1):
            order += 1
            rows.append(_tool_result(seq, index, order))
    store = _Store(entries, rows)
    service = TaskQueryService(store=store, file_store=None, log_service=_LogService())
    service._node_message_list = lambda **kwargs: []  # type: ignore[assignment]
    service._node_sent_message_list = lambda **kwargs: []  # type: ignore[assignment]
    service._node_acceptance_history = lambda **kwargs: ([], [])  # type: ignore[assignment]

    detail = service.get_node_detail(TASK_ID, NODE_ID, detail_level='full')

    statuses = [
        str(tool.get('status'))
        for turn in list(detail.execution_trace['turns'] or [])
        for tool in list(turn.get('tools') or [])
    ]
    assert statuses, '窗口里应当有工具步'
    assert set(statuses) == {'success'}, '缺口节点上的工具步不得全停在 running'
    assert store.full_reads == 0, '锚点取页仍不该付整表读'


def test_tail_lane_matches_the_full_resolve_lane() -> None:
    service, _store = _service()
    tail_detail = service.get_node_detail(TASK_ID, NODE_ID, detail_level='full')

    full_service, _full_store = _service()
    full_service._full_detail_execution_trace = (  # type: ignore[assignment]
        lambda **kwargs: full_service._window_full_execution_trace(
            full_service._resolve_execution_trace(
                detail_record=kwargs['detail_record'],
                runtime_node=kwargs['runtime_node'],
                payload=kwargs['payload'],
            ),
            window_turns=NODE_DETAIL_TRACE_TURN_WINDOW,
        )
    )
    full_detail = full_service.get_node_detail(TASK_ID, NODE_ID, detail_level='full')

    assert tail_detail.execution_trace_window == full_detail.execution_trace_window
    assert [
        (int(turn['seq']), [step['tool_call_id'] for step in turn['tools']])
        for turn in tail_detail.execution_trace['turns']
    ] == [
        (int(turn['seq']), [step['tool_call_id'] for step in turn['tools']])
        for turn in full_detail.execution_trace['turns']
    ]


def test_in_flight_call_without_a_row_stays_on_the_tail_lane() -> None:
    # 窗口内最后一轮缺一行（实盘 7,234 次调用 / 7,233 行就是这样）：那是**在飞调用还没
    # 落账**，不是没取够。覆盖判据按位置算（起点够靠前 + 终点够靠后），所以尾部直取
    # 照走，那一轮照旧出一条没有出参 ref 的工具行。
    service, store = _service(missing={'call-600-1'})

    detail = service.get_node_detail(TASK_ID, NODE_ID, detail_level='full')

    assert store.full_reads == 0, '缺行不该把尾部直取打回整表读'
    last_turn = detail.execution_trace['turns'][-1]
    assert [step['tool_call_id'] for step in last_turn['tools']] == ['call-600-0', 'call-600-1']
    assert last_turn['tools'][0]['output_ref'] == 'artifact:out-600-0'
    assert last_turn['tools'][1]['output_ref'] == '', '缺行的调用照旧出一条，只是没有出参 ref'


def test_trace_turns_page_uses_the_tail_lane() -> None:
    service, store = _service()

    page = service.get_node_trace_turns(TASK_ID, NODE_ID, before_seq=301, limit=100)

    assert page is not None
    assert store.full_reads == 0
    assert page['total_turns'] == TURN_COUNT
    assert page['returned_turns'] == 100
    assert page['has_more'] is True
    assert page['next_before_seq'] == 201
    assert [int(turn['seq']) for turn in page['turns']] == list(range(201, 301))


def test_small_node_keeps_the_full_resolve_lane() -> None:
    service, store = _service(turn_count=10)

    detail = service.get_node_detail(TASK_ID, NODE_ID, detail_level='full')

    assert store.range_calls == [], '轮数不超过窗口时不值得多一次校验往返'
    assert store.full_reads == 1
    assert detail.execution_trace_window['truncated'] is False
    assert len(detail.execution_trace['turns']) == 10
