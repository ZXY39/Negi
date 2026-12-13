"""内部车道只剩 cron：它必须自持 turn_id；心跳唤醒回合是普通回合。

frontdoor 的工具账本按 turn_id 切片（`frontdoor_turns_for_turn`），网页再按切片画回合
轨道。内部轮若继承可见轮的 active id，两轮的正文与工具就落在同一个 turn_id 下：静默
回合的轨道会把上一轮的中途输出与工具重画一遍。

心跳事件束已改由 `[RUNTIME_NOTICE]` 的一节随请求体注入，唤醒侧只起一个空正文普通回合，
所以**不再有"心跳内部轮"这条车道**：`heartbeat_internal` 元数据不再让输入变成内部轮，
续跑轮复用被截断回合 id 也改由唤醒侧把 id 写进输入 metadata（`_transcript_turn_id` /
`turn_interrupted_turn_id`）显式认领，不再由 session 侧扫描推导。
"""

from __future__ import annotations

from g3ku.core.messages import UserInputMessage
from g3ku.runtime.frontdoor.turns import append_frontdoor_turn, frontdoor_turns_for_turn
from g3ku.runtime.session_agent import RuntimeAgentSession


def _session(active_turn_id: str = "") -> RuntimeAgentSession:
    session = RuntimeAgentSession.__new__(RuntimeAgentSession)
    session._active_turn_id = active_turn_id
    return session


def test_cron_prompt_starts_its_own_turn_id() -> None:
    session = _session("visible-turn")
    cron = UserInputMessage(content="cron", metadata={"cron_internal": True})

    turn_id = session._ensure_user_turn_id(cron)

    assert turn_id and turn_id != "visible-turn"
    assert cron.metadata["_transcript_turn_id"] == turn_id
    # 同一输入重复取值不换号：事件束重投与修复轮认的是同一回合。
    assert session._ensure_user_turn_id(cron) == turn_id
    assert session._current_turn_id(cron) == turn_id


def test_each_cron_turn_gets_a_fresh_turn_id() -> None:
    session = _session("visible-turn")
    first = UserInputMessage(content="a", metadata={"cron_internal": True})
    second = UserInputMessage(content="b", metadata={"cron_internal": True})

    assert session._ensure_user_turn_id(first) != session._ensure_user_turn_id(second)


def test_heartbeat_metadata_no_longer_marks_an_internal_lane() -> None:
    """心跳输入是普通回合：内部来源判据只认 `cron_internal`。"""
    session = _session("visible-turn")
    wake = UserInputMessage(content="", metadata={"heartbeat_internal": True})

    assert session._internal_prompt_source(wake) is None
    assert not hasattr(RuntimeAgentSession, "_is_heartbeat_internal_prompt")
    assert not hasattr(RuntimeAgentSession, "prompt_heartbeat")
    assert not hasattr(RuntimeAgentSession, "_adopt_interrupted_turn_id_for_resume")


def test_wake_input_is_an_ordinary_turn() -> None:
    """普通回合照旧复用 active id：唤醒不再为了"不串轨道"而自持一个 id。"""
    session = _session("visible-turn")
    wake = UserInputMessage(content="", metadata={})

    turn_id = session._ensure_user_turn_id(wake)

    assert turn_id == "visible-turn"
    assert wake.metadata["_transcript_turn_id"] == "visible-turn"


def test_resume_turn_id_is_claimed_from_input_metadata() -> None:
    """续跑认领只来自输入 metadata：唤醒侧写什么，本轮就用什么。"""
    session = _session("visible-turn")
    wake = UserInputMessage(
        content="",
        metadata={
            "_transcript_turn_id": "interrupted01",
            "turn_interrupted_turn_id": "interrupted01",
        },
    )

    assert session._ensure_user_turn_id(wake) == "interrupted01"
    assert session._active_turn_id == "interrupted01"


def test_visible_prompt_ids_are_untouched_by_the_internal_lane() -> None:
    session = _session("visible-turn")
    prompt = UserInputMessage(content="hi", metadata={})

    assert session._ensure_user_turn_id(prompt, reuse_active=False) not in ("", "visible-turn")


def test_ledger_slices_stay_separate_between_visible_and_internal_turns() -> None:
    # 网页每轮轨道画的就是这一刀切片：上一轮的正文与工具不得落进内部轮那一片。
    session = _session("visible-turn")
    cron = UserInputMessage(content="cron", metadata={"cron_internal": True})
    cron_turn_id = session._ensure_user_turn_id(cron)

    turns: list = []
    turns = append_frontdoor_turn(turns, turn_id="visible-turn", text="用户轮中途输出")
    turns = append_frontdoor_turn(turns, turn_id=cron_turn_id, text="cron 轮中途输出")

    assert [turn["turn_id"] for turn in frontdoor_turns_for_turn(turns, "visible-turn")] == ["visible-turn"]
    assert [turn["turn_id"] for turn in frontdoor_turns_for_turn(turns, cron_turn_id)] == [cron_turn_id]
    assert frontdoor_turns_for_turn(turns, "") == []
