"""分块压缩的块数、失败前缀提交与原因分账（2026-10-13 统一规划器之后的合同）。

实盘读数（临时把执行链指向本机假模型、声明窗口 6 万→3 万）留下的两条旧处置都不对：

- 块数曾按"真实可压历史 / 3"这个目标次数放长，与装箱容量无关，放大轮会把块顶到超窗
  （估算≈99 万 ⇒ 每块 429,387 tok > 窗口 39 万）；
- 某一块没拿到摘要时，曾先在摘要里插一行"本块原文未被摘要替代"**却把原文一起吞掉**
  （谎报收口），也曾整次作废（下一跳把已压好的块重烧一遍）。

现在的合同（两条车道同一个规划器 `g3ku/runtime/chunk_compression_plan.py`）：
- C1：块数 = 贪心装箱(原子组) 的自然结果，容量 = 窗口 − 实测信封 − 输出余量；
- C2：任一块失败 ⇒ 整次作废，不提交已成功前缀；失败块号与 provider 原话带回调用方，
  由发送层按当前成员失败跳过并 fallback 下一个成员；
- C3：第一块就失败 ⇒ 同样空产物，原因写明 `chunk 1/N` 与 provider 原话。
"""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from g3ku.runtime.chunk_compression_plan import output_headroom_tokens
from main.runtime.react_loop import _NODE_TOKEN_COMPRESSION_SYSTEM_PROMPT, ReActToolLoop

_NODE_CHUNK_MARK_RE = re.compile(r'第 (\d+)/(\d+) 块')


def _is_node_chunk_request(messages: list[dict]) -> bool:
    """块请求按形状认：首位是节点压缩 system，块内是真实角色行，末位写明 `第 i/x 块`。

    单发的末位也带【上下文压缩指令】，但它首位是任务自己的 system 提示，正文写的是
    "完整历史"而不是块号——两者必须能分开判，估算桩才不会把块请求当单发读数。
    """
    items = list(messages or [])
    if not items:
        return False
    first = str((items[0] or {}).get('content') or '')
    last = str((items[-1] or {}).get('content') or '')
    return (
        first == _NODE_TOKEN_COMPRESSION_SYSTEM_PROMPT
        and last.startswith('【上下文压缩指令】')
        and bool(_NODE_CHUNK_MARK_RE.search(last))
    )


class _Resp:
    def __init__(self, content: str = '', error_text: str = '', usage: dict | None = None) -> None:
        self.content = content
        self.error_text = error_text
        self.usage = usage or {}
        self.attempts: list = []
        self.provider_request_meta: dict = {}
        self.provider_request_body: dict = {}


def _history(n_pairs: int, chars_per_msg: int) -> list[dict]:
    msgs = [
        {'role': 'system', 'content': '你是执行节点。' * 40},
        {'role': 'user', 'content': '任务目标：读完大文件后汇总。' + 'x' * 400},
    ]
    for index in range(n_pairs):
        blob = f'hop-{index}-' + '实测数值与路径记录。' * max(1, chars_per_msg // 10)
        msgs.append({
            'role': 'assistant',
            'content': '',
            'tool_calls': [{
                'id': f'call_{index}',
                'type': 'function',
                'function': {'name': 'exec', 'arguments': json.dumps({'command': f'echo {blob}'}, ensure_ascii=False)},
            }],
        })
        msgs.append({'role': 'tool', 'tool_call_id': f'call_{index}', 'name': 'exec', 'content': 'ok' + 'y' * 200})
    return msgs


def _make_loop(fake_chat):
    # 分块循环每块前查一次暂停/取消，`_check_pause_or_cancel` 要读 store.get_task。
    log_service = SimpleNamespace(_store=SimpleNamespace(get_task=lambda task_id: None))
    loop = ReActToolLoop(chat_backend=SimpleNamespace(), log_service=log_service)
    loop._chat_with_optional_extensions = fake_chat
    loop._resolved_model_response_timeout_seconds = lambda **_: 30.0
    loop._is_empty_model_response = lambda r: not str(getattr(r, 'content', '') or '').strip()
    loop._node_durable_stage_state = lambda node_id: {}
    loop._node_stage_archive_plan = lambda **_: {}
    loop._node_token_compression_task_goal = lambda **_: '探针任务目标：汇总大文件'
    loop._node_compression_must_preserve_records = lambda **_: []
    # 压缩 helper 的重试判据取自模型绑定（`retry_on` 决定要不要重烧、`retry_count` 决定
    # 几轮；读不到绑定就是 0 轮＝一发都不重烧）。测试里没有真配置：固定成"默认关键词表 +
    # 2 轮"，好让重烧这条通道真的被走到，同时不把用例拖长。绑定解析本身另有单独用例。
    loop._node_compression_retry_policy = lambda _refs: (['network', '429'], 2)
    # 尾部预算按发送窗口比例算（`2f53c276a` 起的合同，形状由 `test_compaction_tail_budget.py`
    # 单独钉住）：本文件测压缩请求的形状与失败分账，夹具历史相对窗口很小，按真实预算会整段
    # 落进"最近尾部"而没有可压缩内容。把预算钉成 0，让非 system 行全部成为可压缩历史。
    loop._node_compaction_tail_token_budget = lambda *a, **k: 0
    return loop


def _compress(loop, messages, window):
    return asyncio.run(loop._request_node_token_compression_summary(
        task_id='task:probe',
        node_id='node:probe',
        model_refs=['stub-compress-1'],
        provider_model='openai:stub-compress',
        request_messages=messages,
        context_window_tokens=window,
    ))


def _chunk_chat(estimator, calls, *, fail_indexes=(), always_fail=False):
    async def fake_chat(*args, messages=None, **kwargs):
        items = list(messages or [])
        last = str((items[-1] or {}).get('content') or '') if items else ''
        rendered = json.dumps(items, ensure_ascii=False, default=str)
        kind, index, total = 'single_shot', 0, 1
        if 'node_token_compression_merge' in rendered:
            kind = 'node_token_compression_merge'
        elif _is_node_chunk_request(items):
            match = _NODE_CHUNK_MARK_RE.search(last)
            kind, index, total = 'node_token_compression_chunk', int(match.group(1)), int(match.group(2))
        calls.append({
            'kind': kind,
            'index': index,
            'total': total,
            'tokens': int(estimator(items)),
        })
        if always_fail or (kind.endswith('_chunk') and index in fail_indexes):
            return _Resp(content='', error_text='HTTP 429: inference exceeds tpm/rpm limit')
        return _Resp(content=f'【摘要 {index}/{total}】保留结论与路径。')
    return fake_chat


# ---------------------------------------------------------------------------
# C1：块数由容量推导，与"目标次数"无关
# ---------------------------------------------------------------------------


def test_chunk_count_follows_capacity_and_executes_every_planned_chunk() -> None:
    probe = _make_loop(lambda *a, **k: _Resp(content='占位'))
    estimator = probe._estimate_node_compression_message_tokens
    messages = _history(60, 12000)
    assert estimator(messages) > 400_000, f'探针历史需要足够大才能验块数，实测 {estimator(messages)}'

    calls: list[dict] = []
    loop = _make_loop(_chunk_chat(estimator, calls))
    text, payload = _compress(loop, messages, window=390000)

    chunk_calls = [item for item in calls if item['kind'].endswith('_chunk')]
    assert payload.get('compression_mode') == 'llm_chunked'
    assert payload.get('capacity_source') == 'declared_window'
    assert int(payload.get('chunk_count') or 0) == len(chunk_calls), '计划块数就是实发块数'
    assert int(payload.get('chunk_committed_count') or 0) == len(chunk_calls), '全部成功 ⇒ 一块不落'
    assert int(payload.get('deferred_message_count') or 0) == 0
    capacity = int(payload.get('capacity_tokens') or 0)
    assert 0 < capacity < 390_000
    assert max(item['tokens'] for item in chunk_calls) <= capacity + 5_000, (
        f'块请求体量必须落在容量内（容量 {capacity}）'
    )
    assert text


def test_frontdoor_and_node_derive_the_same_chunk_count_from_the_same_capacity() -> None:
    """两条车道共用一个规划器：同一份组用量与窗口，块数必须一致。"""
    from g3ku.runtime.chunk_compression_plan import COMPRESSION_MODE_CHUNKED
    from g3ku.runtime.frontdoor._ceo_create_agent_impl import CreateAgentCeoFrontDoorRunner

    counts = [90_000, 90_000, 90_000, 90_000, 90_000]
    window = 390_000
    envelope = 6_000

    runner = object.__new__(CreateAgentCeoFrontDoorRunner)
    front_pass = runner._frontdoor_plan_token_compression_pass(
        grouped_history=[([{'role': 'user', 'content': 'x'}], tokens) for tokens in counts],
        single_shot_request_tokens=sum(counts) + envelope,
        context_window_tokens=window,
        observed_span_tokens=0,
    )

    loop = _make_loop(lambda *a, **k: _Resp(content='x'))
    node_pass = loop._node_plan_token_compression_pass(
        grouped_history=[([{'role': 'user', 'content': 'x'}], tokens) for tokens in counts],
        single_shot_request_tokens=sum(counts) + envelope,
        context_window_tokens=window,
        observed_span_tokens=0,
    )

    assert front_pass.mode == node_pass.mode == COMPRESSION_MODE_CHUNKED
    assert front_pass.spans == node_pass.spans
    assert front_pass.capacity_tokens == node_pass.capacity_tokens


# ---------------------------------------------------------------------------
# C2：任一块失败 ⇒ all-or-nothing，不提交已成功前缀
# ---------------------------------------------------------------------------


def test_partial_chunk_failure_discards_all_summaries() -> None:
    calls: list[dict] = []
    messages = _history(60, 12000)
    estimator = _make_loop(lambda *a, **k: _Resp(content='占位'))._estimate_node_compression_message_tokens
    loop = _make_loop(_chunk_chat(estimator, calls, fail_indexes={2}))

    text, payload = _compress(loop, messages, window=390000)

    assert payload.get('compression_mode') == 'llm_chunked'
    assert list(payload.get('chunk_failed_indexes') or []) == [2]
    assert int(payload.get('chunk_committed_count') or 0) == 0
    assert int(payload.get('deferred_message_count') or 0) == 0
    assert not payload.get('deferred_raw_messages'), '失败时不应把已成功摘要或原始历史按部分产物交回'
    assert payload.get('failure_kind') == 'provider'
    assert payload.get('chunk_error_text', '').startswith('chunk 2/')
    assert 'HTTP 429' in payload.get('chunk_error_text', '')
    assert text == '', '部分失败不能产出看起来成功的摘要'
    reason = ReActToolLoop._compression_failure_reason(payload)
    assert 'chunks committed' in reason
    assert 'chunk 2/' in reason
    assert 'HTTP 429: inference exceeds tpm/rpm limit' in reason


# ---------------------------------------------------------------------------
# C3：第一块就失败 ⇒ 一块都没收下 ⇒ 空产物，原因写明 0/N chunks committed
# ---------------------------------------------------------------------------


def test_all_chunks_failed_yields_empty_product_and_refusal_reason() -> None:
    calls: list[dict] = []
    messages = _history(60, 12000)
    estimator = _make_loop(lambda *a, **k: _Resp(content='占位'))._estimate_node_compression_message_tokens
    loop = _make_loop(_chunk_chat(estimator, calls, always_fail=True))

    text, payload = _compress(loop, messages, window=390000)

    assert payload.get('compression_mode') == 'llm_chunked'
    assert text == '', f'一块都没收下时不能产出看起来成功的摘要：{text[:80]!r}'
    assert int(payload.get('chunk_committed_count') or 0) == 0
    assert int(payload.get('chunk_count') or 0) >= 1

    reason = ReActToolLoop._compression_failure_reason(payload)
    assert 'chunks committed' in reason
    assert 'HTTP 429: inference exceeds tpm/rpm limit' in reason, '限流原话必须留在原因里'


def test_single_shot_failure_quotes_provider_error() -> None:
    calls: list[dict] = []
    messages = _history(20, 600)
    estimator = _make_loop(lambda *a, **k: _Resp(content='占位'))._estimate_node_compression_message_tokens
    loop = _make_loop(_chunk_chat(estimator, calls, always_fail=True))

    text, payload = _compress(loop, messages, window=300000)

    assert payload.get('compression_mode') == 'llm'
    assert int(payload.get('history_message_count') or 0) > 0
    assert text == ''
    assert payload.get('helper_error_text', '').startswith('HTTP 429')
    reason = ReActToolLoop._compression_failure_reason(payload)
    assert 'empty summary' in reason
    assert 'HTTP 429: inference exceeds tpm/rpm limit' in reason


@pytest.mark.parametrize(
    'payload,expected',
    [
        (
            {
                'compression_mode': 'llm_chunked',
                'chunk_count': 3,
                'chunk_committed_count': 0,
                'chunk_error_text': 'HTTP 429: rate',
            },
            'chunks committed',
        ),
        (
            {
                'compression_mode': 'llm_chunked',
                'chunk_count': 3,
                'chunk_committed_count': 2,
                'chunk_error_text': 'HTTP 429: rate',
            },
            'empty summary',
        ),
        ({'compression_mode': 'llm', 'chunk_count': 1, 'helper_error_text': 'HTTP 503: busy'}, 'empty summary'),
    ],
)
def test_compression_failure_reason_branches(payload: dict, expected: str) -> None:
    assert expected in ReActToolLoop._compression_failure_reason(payload)


def test_node_compression_request_declares_planner_output_headroom() -> None:
    """节点道的压缩请求把输出预算钉在规划器预留的那颗余量上，不再沿用绑定的 max_tokens。

    与前门道同一条规则：容量按"窗口−信封−输出余量"装箱，发出去的那一发就必须用同一个
    余量数字，否则请求体从来没被自己算出的余量约束过（实盘 2026-10-28 那颗带 65536）。
    """
    sent: list[dict] = []

    async def fake_chat(*args, messages=None, **kwargs):
        sent.append(dict(kwargs))
        return _Resp(content='【摘要】保留结论与路径。')

    loop = _make_loop(fake_chat)
    text, _payload = _compress(loop, _history(20, 600), window=300_000)

    assert text
    assert sent, '压缩请求没发出去'
    expected = output_headroom_tokens(300_000)
    assert all(int(item.get('max_tokens') or 0) == expected for item in sent), [
        item.get('max_tokens') for item in sent
    ]


def test_node_compression_stops_at_first_unclassified_rejection() -> None:
    """没命中 `retry_on` 的失败一次都不重烧，provider 原话直接进拒因。

    实盘 2026-10-28 会话 ext:qq-official-1903529517:f8a8001865631301：第二块被上游内容审核
    拒（流式表现为无声关流），旧行为按硬闸把同一批 82k 字节重烧三遍，再把整次压缩收口成
    与成因无关的判词。
    """
    sent: list[int] = []

    async def fake_chat(*args, messages=None, **kwargs):
        sent.append(1)
        return _Resp(content='', error_text='Inappropriate input/output rejected for security reasons')

    loop = _make_loop(fake_chat)
    text, payload = _compress(loop, _history(20, 600), window=300_000)

    assert text == ''
    assert len(sent) == 1, f'没命中 retry_on 的失败不许重烧：{len(sent)} 次'
    assert payload.get('helper_error_text') == 'Inappropriate input/output rejected for security reasons'
    reason = ReActToolLoop._compression_failure_reason(payload)
    assert 'Inappropriate input/output rejected for security reasons' in reason, reason


def test_node_compression_retry_policy_reads_the_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    """重试判据取操作员设的那颗：`retry_on` 决定要不要重烧，`retry_count` 决定几轮。"""
    from main.runtime import react_loop as react_loop_module

    loop = _make_loop(lambda *a, **k: _Resp(content=''))
    # 这条用例验的就是判据本身，得绕开 `_make_loop` 里那只固定 2 轮的桩。
    del loop._node_compression_retry_policy
    record = SimpleNamespace(retry_on=['429'], retry_count=5)
    never = SimpleNamespace(retry_on=[], retry_count=0)

    def _fake_config(ref: str) -> SimpleNamespace:
        return record if ref == 'ceo_primary' else (never if ref == 'ceo_never' else None)

    monkeypatch.setattr(
        react_loop_module,
        'get_runtime_config',
        lambda **_: (SimpleNamespace(get_managed_model=_fake_config), 1, False),
    )

    assert loop._node_compression_retry_policy(['ceo_primary']) == (['429'], 5)
    # 显式空列表＝操作员说了"永不重试"，原样交回 []，不悄悄换成默认关键词表；
    # retry_count=0 同样按字面值交回 0（一次都不重烧）。
    assert loop._node_compression_retry_policy(['ceo_never']) == ([], 0)
    # 查不到绑定才退默认关键词表、轮数退 0；不退"硬拦 3 次"，也不退内置轮数默认。
    assert loop._node_compression_retry_policy(['ceo_missing']) == (None, 0)
