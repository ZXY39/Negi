"""注入消息来源标记：turn-only note 切片。

判据从「正文前缀」换成「metadata.mid_insert.kind」：
- 注入消息必须带 kind，剥离只认它；
- 用户消息即使正文以旧前缀开头，也不得被判成注入；
- 老数据没有 metadata，继续按旧前缀兜底。
"""

from g3ku.runtime.injection_meta import injection_id, injection_kind
from main.runtime.turn_overlay import (
    TURN_ONLY_SYSTEM_NOTE_PREFIX,
    build_turn_only_system_note_message,
    is_turn_only_system_note_message,
    strip_turn_only_system_note_messages,
)


def test_injected_turn_note_carries_source_marker() -> None:
    message = build_turn_only_system_note_message("参考相关记忆后继续。")

    assert message is not None
    assert message["role"] == "user"
    assert injection_kind(message) == "turn_only_note"
    assert injection_id(message)


def test_injected_turn_note_does_not_use_the_legacy_prefix_in_body() -> None:
    message = build_turn_only_system_note_message("参考相关记忆后继续。")

    assert message is not None
    assert not str(message["content"]).startswith(TURN_ONLY_SYSTEM_NOTE_PREFIX)


def test_user_message_using_the_legacy_prefix_is_not_treated_as_injection() -> None:
    user_message = {
        "role": "user",
        "content": f"{TURN_ONLY_SYSTEM_NOTE_PREFIX}原文是什么",
    }

    assert is_turn_only_system_note_message(user_message) is False
    assert strip_turn_only_system_note_messages([user_message]) == [user_message]


def test_legacy_injected_note_without_marker_still_strips() -> None:
    legacy_note = {
        "role": "user",
        "content": (
            f"{TURN_ONLY_SYSTEM_NOTE_PREFIX}\n"
            "参考与上方问题相关的一个或多个记忆后继续，如果记忆带有notes则**必须**读取相关note 正文，"
            "不得只看外部简要记忆说明，"
            "**注意如果note已经在之前读取过，正文已经出现在上下文中可直接读，则不允许重复读取**。"
        ),
    }

    assert is_turn_only_system_note_message(legacy_note) is True
    assert strip_turn_only_system_note_messages([legacy_note]) == []


def test_injected_note_is_stripped_by_marker() -> None:
    message = build_turn_only_system_note_message("参考相关记忆后继续。")

    assert message is not None
    assert strip_turn_only_system_note_messages([message]) == []
