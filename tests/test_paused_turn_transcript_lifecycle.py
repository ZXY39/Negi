from __future__ import annotations

from types import SimpleNamespace

from g3ku.core.messages import UserInputMessage
from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps
from g3ku.runtime.session_agent import (
    _TRANSCRIPT_STATE_COMPLETED,
    _TRANSCRIPT_STATE_PAUSED,
    _TRANSCRIPT_STATE_PENDING,
    RuntimeAgentSession,
)


class _FakeSessionStore:
    def __init__(self, session):
        self._session = session
        self.save_calls = 0

    def get_or_create(self, session_key):
        return self._session

    def save(self, session):
        self.save_calls += 1


class _FakePersistedSession:
    def __init__(self, messages=None):
        self.messages = list(messages or [])

    def add_message(self, role, content, **kwargs):
        record = {"role": role, "content": content}
        record.update(kwargs)
        self.messages.append(record)
        return record


def _user_record(text, *, turn_id, state, **metadata_extra):
    metadata = {
        "_transcript_turn_id": turn_id,
        "_transcript_state": state,
    }
    metadata.update(metadata_extra)
    return {"role": "user", "content": text, "metadata": metadata}


def _build_agent(persisted_session):
    loop = SimpleNamespace(
        sessions=_FakeSessionStore(persisted_session),
        model="test-model",
        reasoning_effort=None,
        multi_agent_runner=None,
        prompt_trace=False,
    )
    agent = RuntimeAgentSession(
        loop,
        session_key="china:qqbot:default:dm",
        channel="qqbot",
        chat_id="dm",
    )
    return agent


def test_complete_lingering_paused_user_messages_flips_only_paused_user_entries():
    paused = _user_record("告诉我图片内容", turn_id="turn-a", state=_TRANSCRIPT_STATE_PAUSED)
    completed = _user_record("新问题", turn_id="turn-b", state=_TRANSCRIPT_STATE_COMPLETED)
    assistant = {
        "role": "assistant",
        "content": "回答",
        "metadata": {"_transcript_state": _TRANSCRIPT_STATE_PAUSED},
    }
    session = _FakePersistedSession([paused, assistant, completed])
    agent = _build_agent(session)

    flipped = agent._complete_lingering_paused_user_messages(session)

    assert flipped == 1
    assert session.messages[0]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_COMPLETED
    # 助手条目与非 paused 用户条目不受影响
    assert session.messages[1]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_PAUSED
    assert session.messages[2]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_COMPLETED


def test_persist_turn_transcript_success_path_completes_lingering_paused():
    paused = _user_record("告诉我图片内容", turn_id="turn-a", state=_TRANSCRIPT_STATE_PAUSED)
    session = _FakePersistedSession([paused])
    agent = _build_agent(session)
    user_input = UserInputMessage(content="glm-5.3-flash性能怎么样", metadata={})
    agent._active_user_batch_inputs = [user_input]
    agent._active_batch_id = None
    agent._active_turn_id = None
    agent._last_verified_task_ids = []

    import asyncio

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="glm-5.3-flash性能怎么样",
            assistant_text="回答内容",
            interaction_flow=[],
            internal_source=None,
            route_kind="dm",
            retire_lingering_transcript_rows=True,
        )
    )

    assert session.messages[0]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_COMPLETED


def test_persist_turn_transcript_error_path_keeps_paused_entries():
    paused = _user_record("告诉我图片内容", turn_id="turn-a", state=_TRANSCRIPT_STATE_PAUSED)
    session = _FakePersistedSession([paused])
    agent = _build_agent(session)
    user_input = UserInputMessage(content="glm-5.3-flash性能怎么样", metadata={})
    agent._active_user_batch_inputs = [user_input]
    agent._active_batch_id = None
    agent._active_turn_id = None
    agent._last_verified_task_ids = []

    import asyncio

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="glm-5.3-flash性能怎么样",
            assistant_text="这一轮处理没有完成",
            interaction_flow=[],
            internal_source=None,
            route_kind="dm",
        )
    )

    # 错误路径不得提前退役 paused 条目，否则基线未回写时用户消息会永久消失
    assert session.messages[0]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_PAUSED


def test_reconcile_stops_reinjecting_paused_message_after_completion():
    """回归：卡在 paused 的历史用户消息会被 _reconcile_paused_user_turns_into_seed
    反复补到每轮请求种子尾部（紧邻当前用户消息、无助手回复），造成模型重复处理
    已回答的问题；正常完成一轮后该条目退役，不再被补发。"""
    phantom_text = "告诉我图片内容"
    seed_template = [
        {"role": "system", "content": "# 定位"},
        {"role": "assistant", "content": "[TOKEN_COMPACT_V2] ..."},
        {"role": "assistant", "content": "好的，立刻停下。"},
    ]

    paused = _user_record(phantom_text, turn_id="turn-a", state=_TRANSCRIPT_STATE_PAUSED)
    session = _FakePersistedSession([paused])

    injected = CeoFrontDoorRuntimeOps._reconcile_paused_user_turns_into_seed(
        list(seed_template),
        session,
        current_turn_user_content="glm-5.3-flash性能怎么样",
    )
    assert [m for m in injected if m.get("content") == phantom_text], (
        "复现前提：卡死的 paused 条目会被补进种子尾部"
    )
    assert injected[-1]["content"] == phantom_text

    agent = _build_agent(session)
    flipped = agent._complete_lingering_paused_user_messages(session)
    assert flipped == 1

    healed = CeoFrontDoorRuntimeOps._reconcile_paused_user_turns_into_seed(
        list(seed_template),
        session,
        current_turn_user_content="glm-5.3-flash性能怎么样",
    )
    assert healed == seed_template, "修复后 paused 条目退役，种子不再被追加幻影消息"


def test_persist_turn_transcript_silent_reply_persists_empty_carrier_row():
    import asyncio

    session = _FakePersistedSession([])
    agent = _build_agent(session)
    user_input = UserInputMessage(content="静默测试", metadata={})
    agent._active_user_batch_inputs = [user_input]
    agent._active_batch_id = None
    agent._active_turn_id = None
    agent._last_verified_task_ids = []

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="静默测试",
            assistant_text="",
            interaction_flow=[],
            internal_source=None,
            route_kind="dm",
            assistant_metadata={"silent_reply": True, "prompt_visible": False, "ui_visible": True},
            retire_lingering_transcript_rows=True,
        )
    )

    assistant_records = [m for m in session.messages if m.get("role") == "assistant"]
    assert assistant_records, "静默回合仍要落一条 assistant 行承载阶段轨道"
    last = assistant_records[-1]
    assert last["content"] == "", "静默回合不得再写可见占位文案"
    assert last["metadata"]["silent_reply"] is True
    assert last["metadata"]["prompt_visible"] is False, "被吞掉的回复不得经转录重放回到模型上下文"


def test_persist_turn_transcript_attaches_frontdoor_turn_usage():
    """轮次 token 用量随 transcript 持久化：请求工件被修剪/重启后，
    历史气泡悬停的 usage 仍有稳定数据源。"""
    session = _FakePersistedSession([])
    agent = _build_agent(session)
    user_input = UserInputMessage(content="问题", metadata={"_transcript_turn_id": "turn-usage"})
    agent._active_user_batch_inputs = [user_input]
    agent._active_batch_id = None
    agent._active_turn_id = "turn-usage"
    agent._last_verified_task_ids = []
    agent._frontdoor_turn_usage = {
        "turn-usage": {
            "input_tokens": 1200,
            "output_tokens": 340,
            "cache_hit_tokens": 800,
            "call_count": 2,
        },
        "other-turn": {
            "input_tokens": 999,
            "output_tokens": 999,
            "cache_hit_tokens": 999,
            "call_count": 9,
        },
    }

    import asyncio

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="问题",
            assistant_text="回答",
            interaction_flow=[],
            internal_source=None,
            route_kind="dm",
        )
    )

    assistant = [m for m in session.messages if m["role"] == "assistant"][-1]
    assert assistant["turn_id"] == "turn-usage"
    assert assistant["usage"] == {
        "input_tokens": 1200,
        "output_tokens": 340,
        "cache_hit_tokens": 800,
        "call_count": 2,
    }


def test_persist_turn_transcript_skips_empty_turn_usage():
    session = _FakePersistedSession([])
    agent = _build_agent(session)
    user_input = UserInputMessage(content="问题", metadata={"_transcript_turn_id": "turn-zero"})
    agent._active_user_batch_inputs = [user_input]
    agent._active_batch_id = None
    agent._active_turn_id = "turn-zero"
    agent._last_verified_task_ids = []
    agent._frontdoor_turn_usage = {
        "turn-zero": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_hit_tokens": 0,
            "call_count": 0,
        },
    }

    import asyncio

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="问题",
            assistant_text="回答",
            interaction_flow=[],
            internal_source=None,
            route_kind="dm",
        )
    )

    assistant = [m for m in session.messages if m["role"] == "assistant"][-1]
    assert "usage" not in assistant


def _pending_record(text, *, turn_id):
    return _user_record(text, turn_id=turn_id, state=_TRANSCRIPT_STATE_PENDING)


def _build_drained_agent(session):
    """构造期 `_rehydrate_queued_follow_ups` 已经把 pending 行接回内存队列；这些测试从
    "回合已消费掉队列"的状态开始，否则退役判据会把每一行都当成仍在排队。"""
    agent = _build_agent(session)
    agent._state.queued_follow_up_messages.clear()
    return agent


def _prepare_agent_for_turn(agent, *, turn_id, batch_inputs):
    agent._active_user_batch_inputs = list(batch_inputs)
    agent._active_batch_id = None
    agent._active_turn_id = turn_id
    agent._last_verified_task_ids = []


def _drained_into_this_turn(record):
    """把一条 durable pending 行表示成"本回合真的接走过它"。

    排队车道（`_run_user_turn` 的 drain 循环）把 `drain_queued_follow_up_messages` 取到的行
    作为下一轮的批次输入，而 `c9426d056`（2026-10-23）之后退役判据只认这份批次：孤儿 pending
    行的终态只能由真正回答它的那一轮授予（实盘 `web:ceo-f2fa04192251`：一次心跳回合把与本批
    无关的行退役成 completed，那条提问就此同时失去回答与重投资格）。
    """
    return UserInputMessage(
        content=record["content"],
        metadata={"_transcript_turn_id": record["metadata"]["_transcript_turn_id"]},
    )


async def _persist(agent, *, user_input, user_text, assistant_text, internal_source):
    return await agent._persist_turn_transcript(
        user_input=user_input,
        user_text=user_text,
        assistant_text=assistant_text,
        interaction_flow=[],
        internal_source=internal_source,
        route_kind="dm",
        retire_lingering_transcript_rows=True,
    )


def test_wake_turn_completion_retires_consumed_pending_rows():
    """回归：唤醒回合（心跳改成的空正文普通回合）在 prepare 阶段消费排队的 follow-up，
    完成路径必须把接走过的那几条 pending 行退役；留在 pending 的行会被下一次会话重建按
    `_rehydrate_queued_follow_ups` 当作从未回答的提问重新投喂。实盘一条渠道会话因此把
    9 条跨 10 天的旧消息并成一个批次重答了一遍，并且顶掉了当轮真正要回答的那条。

    同一轮里那条**没被接走**的 pending 行必须留在 pending——它才是 10-23 收紧判据要保的
    对象，两条放在一起互为对照臂。
    """
    import asyncio

    consumed = _pending_record("日报任务立即停止", turn_id="turn-queued")
    untouched = _pending_record("与本批无关的一条提问", turn_id="turn-orphan")
    session = _FakePersistedSession([consumed, untouched])
    agent = _build_drained_agent(session)
    wake_input = UserInputMessage(content="", metadata={"_transcript_turn_id": "turn-wake"})
    _prepare_agent_for_turn(
        agent,
        turn_id="turn-wake",
        batch_inputs=[wake_input, _drained_into_this_turn(consumed)],
    )

    asyncio.run(
        _persist(
            agent,
            user_input=wake_input,
            user_text="",
            assistant_text="",
            internal_source=None,
        )
    )

    def _row_by_turn(turn_id: str) -> dict:
        return next(
            message
            for message in session.messages
            if isinstance(message, dict)
            and str((message.get("metadata") or {}).get("_transcript_turn_id") or "").strip() == turn_id
        )

    assert _row_by_turn("turn-queued")["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_COMPLETED
    assert _row_by_turn("turn-orphan")["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_PENDING
    # 唤醒回合是空正文普通回合：它自己没有可见用户行可落。
    assert not any(
        isinstance(message, dict)
        and message.get("role") == "user"
        and str((message.get("metadata") or {}).get("_transcript_turn_id") or "").strip() == "turn-wake"
        for message in session.messages
    )


def test_pending_rows_still_held_by_live_queue_survive_completion():
    """内存队列仍是排队真相的那一半不能被退役：回合跑到尾部才排进来的消息要由
    排空通道继续派发，提前翻成 completed 会让它在重启后彻底消失。同一回合接走过的
    那条（在批次里）照旧退役，两条正好把判据的两端钉住。"""
    import asyncio

    stale = _pending_record("密码是三个字母:qaz", turn_id="turn-stale")
    live = _pending_record("清理也派发任务完成", turn_id="turn-live")
    session = _FakePersistedSession([stale, live])
    agent = _build_drained_agent(session)
    agent._state.queued_follow_up_messages.append(
        UserInputMessage(content="清理也派发任务完成", metadata={"_transcript_turn_id": "turn-live"})
    )
    user_input = UserInputMessage(content="继续", metadata={"_transcript_turn_id": "turn-now"})
    _prepare_agent_for_turn(
        agent,
        turn_id="turn-now",
        batch_inputs=[user_input, _drained_into_this_turn(stale)],
    )

    asyncio.run(
        _persist(
            agent,
            user_input=user_input,
            user_text="继续",
            assistant_text="好的",
            internal_source=None,
        )
    )

    assert session.messages[0]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_COMPLETED
    assert session.messages[1]["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_PENDING


def test_error_path_keeps_unconsumed_pending_rows():
    import asyncio

    driving = _pending_record("现在重点是让系统恢复", turn_id="turn-a")
    other = _pending_record("我现在无法操控电脑", turn_id="turn-b")
    session = _FakePersistedSession([driving, other])
    agent = _build_drained_agent(session)
    user_input = UserInputMessage(content="现在重点是让系统恢复", metadata={"_transcript_turn_id": "turn-a"})
    _prepare_agent_for_turn(agent, turn_id="turn-a", batch_inputs=[user_input])

    asyncio.run(
        agent._persist_turn_transcript(
            user_input=user_input,
            user_text="现在重点是让系统恢复",
            assistant_text="这一轮处理没有完成",
            interaction_flow=[],
            internal_source=None,
            route_kind="dm",
        )
    )

    # 本轮驱动行按既有行为回写；与本轮无关的 pending 行在错误路径不得退役，否则基线
    # 未回写时它会从模型上下文里永久消失。
    # 收尾行按回合归属落在本轮提问行之后（不再 append 到转录末尾），所以按 turn_id
    # 定位，不按位置断言。
    def _row_by_turn(turn_id: str) -> dict:
        return next(
            message
            for message in session.messages
            if isinstance(message, dict)
            and str((message.get("metadata") or {}).get("_transcript_turn_id") or "").strip() == turn_id
        )

    assert _row_by_turn("turn-a")["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_COMPLETED
    assert _row_by_turn("turn-b")["metadata"]["_transcript_state"] == _TRANSCRIPT_STATE_PENDING


def test_internal_turn_completion_stops_the_rehydrate_resurrection_loop():
    """端到端：完成路径退役之后，重建会话时不再接回，重投循环就此断掉。"""
    import asyncio

    rows = [_pending_record("是什么原因导致你把内容都写进去了", turn_id="turn-a")]
    rows[0]["timestamp"] = "2026-09-21T03:20:57.001651"
    session = _FakePersistedSession(rows)
    first = _build_agent(session)
    assert len(first._state.queued_follow_up_messages) == 1, "复现前提：构造期 pending 行被接回队列"
    # 接回的是 durable 行：inflight 快照必须报出原始送达时间，前端才可能按时间落位气泡。
    assert first._state.queued_follow_up_messages[0].timestamp == "2026-09-21T03:20:57.001651"

    cron_input = UserInputMessage(
        content="[CRON INTERNAL EVENT]",
        metadata={"cron_internal": True, "_transcript_turn_id": "turn-cron"},
    )
    first._state.queued_follow_up_messages.clear()
    _prepare_agent_for_turn(
        first,
        turn_id="turn-cron",
        batch_inputs=[cron_input, _drained_into_this_turn(rows[0])],
    )
    asyncio.run(
        _persist(
            first,
            user_input=cron_input,
            user_text="[CRON INTERNAL EVENT]",
            assistant_text="已处理",
            internal_source="cron",
        )
    )

    reopened = _build_agent(_FakePersistedSession(session.messages))
    assert reopened._state.queued_follow_up_messages == [], "退役后不再被当作未回答消息重投"


def test_pending_user_persistence_failure_leaves_a_visible_log(monkeypatch) -> None:
    """用户行没写进转录是一次可见的降级，不是 debug 噪声。

    这一趟吞掉的是"用户说过的那句话在转录里不存在"，事后按 session_key 查日志要能查到
    原因；同级车道（暂停归档）本来就发 `persistence_warning`。
    """
    import asyncio

    from loguru import logger

    import g3ku.runtime.session_agent as session_agent_module
    from g3ku.runtime.session_agent import RuntimeAgentSession

    # 合跑时同片里有用例把模块的 `logger` 换成过捕获桩，这条用例读的是"真实日志面有没有
    # 这一行"，所以先把那个口钉回真 logger，否则它会安静地收到空串。
    monkeypatch.setattr(session_agent_module, "logger", logger)

    def _boom(_key):
        raise RuntimeError("session store down")

    agent = SimpleNamespace(
        _state=SimpleNamespace(session_key="web:ceo-log"),
        _history_text=lambda content: str(content or ""),
        _loop=SimpleNamespace(sessions=SimpleNamespace(get_or_create=_boom, save=lambda _s: None)),
    )
    records: list[str] = []
    sink_id = logger.add(lambda message: records.append(str(message)), level="WARNING")
    try:
        asyncio.run(
            RuntimeAgentSession._persist_pending_user_messages(
                agent, user_inputs=[UserInputMessage(content="这句要留在转录里")]
            )
        )
    finally:
        logger.remove(sink_id)

    joined = " ".join(records)
    assert "Pending transcript persistence skipped for web:ceo-log" in joined
    assert "session store down" in joined
