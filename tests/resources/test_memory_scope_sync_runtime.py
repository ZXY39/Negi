from __future__ import annotations

from types import SimpleNamespace

from g3ku.runtime.frontdoor.message_builder import (
    MEMORY_SCOPE_SIGNATURE_ATTR,
    MEMORY_SNAPSHOT_ADOPTION_REASON_ATTR,
    MEMORY_SNAPSHOT_ADOPTION_SCOPE_CHANGE,
    MEMORY_SNAPSHOT_TEXT_ATTR,
    adopted_memory_snapshot_text,
    memory_scope_provenance,
    refresh_memory_scope_for_fresh_turn,
)
from g3ku.runtime.skill_roster_notice import (
    DM_MEMORY_NOTICE_HEADING,
    GROUP_MEMORY_NOTICE_HEADING,
    MEMORY_NOTICE_HEADING,
    deliver_for_scope,
    filter_memory_notice_for_scope,
    filter_memory_notices_for_scope,
)


class _Manager:
    def __init__(self, text: str) -> None:
        self.text = text

    def snapshot_text(self) -> str:
        return self.text


def _view(*, kind: str, text: str, signature: str, include_local: bool, scope_key: str = ""):
    return SimpleNamespace(
        kind=kind,
        scope_key=scope_key,
        include_local_memory=include_local,
        context_signature=signature,
        snapshot_text=lambda: text,
        persona_text=lambda: "",
    )


def test_fresh_turn_scope_change_replaces_frozen_snapshot() -> None:
    local = _Manager("本地")
    session = SimpleNamespace()
    local_view = _view(
        kind="local",
        text="本地",
        signature="local:-:local=1",
        include_local=True,
    )

    assert refresh_memory_scope_for_fresh_turn(
        session, memory_manager=local, memory_view=local_view
    ) is False
    assert getattr(session, MEMORY_SNAPSHOT_TEXT_ATTR) == "本地"
    assert getattr(session, MEMORY_SCOPE_SIGNATURE_ATTR) == "local:-:local=1"

    # 同一回合内的普通装配只读冻结值。
    dm_view = _view(
        kind="dm",
        text="私聊",
        signature="dm:dm-a:local=0",
        include_local=False,
        scope_key="dm-a",
    )
    assert adopted_memory_snapshot_text(session, memory_manager=local, memory_view=dm_view) == "本地"

    # fresh turn 入口检测到签名变化后才换基座。
    assert refresh_memory_scope_for_fresh_turn(
        session, memory_manager=local, memory_view=dm_view
    ) is True
    assert getattr(session, MEMORY_SNAPSHOT_TEXT_ATTR) == "私聊"
    assert (
        getattr(session, MEMORY_SNAPSHOT_ADOPTION_REASON_ATTR)
        == MEMORY_SNAPSHOT_ADOPTION_SCOPE_CHANGE
    )
    provenance = memory_scope_provenance(session)
    assert provenance["signature"] == "dm:dm-a:local=0"
    assert provenance["kind"] == "dm"
    assert provenance["includes_local"] is False
    assert provenance["scope_key"] == "dm-a"


def test_session_fresh_turn_resets_memory_cursor_on_scope_change(monkeypatch) -> None:
    from g3ku.runtime import session_agent, skill_roster_notice

    resets: list[str] = []
    monkeypatch.setattr(
        skill_roster_notice,
        "reset_memory_cursor",
        lambda scope: resets.append(scope),
    )
    session = object.__new__(session_agent.RuntimeAgentSession)
    views = [
        _view(kind="local", text="本地", signature="local:-:local=1", include_local=True),
        _view(
            kind="dm",
            text="私聊",
            signature="dm:dm-a:local=0",
            include_local=False,
            scope_key="dm-a",
        ),
    ]
    session._state = SimpleNamespace(session_key="ext:qq-official-1:dm-a")
    session._loop = SimpleNamespace(
        memory_manager=_Manager("本地"),
        memory_scope_router=SimpleNamespace(view_for_session=lambda key: views.pop(0)),
    )
    session._refresh_memory_scope_for_fresh_turn()
    assert resets == []
    session._refresh_memory_scope_for_fresh_turn()
    assert resets == ["session:ext:qq-official-1:dm-a"]
    assert getattr(session, MEMORY_SNAPSHOT_TEXT_ATTR) == "私聊"


def test_notice_filter_removes_only_unread_memory_sections() -> None:
    content = "\n".join(
        [
            "[RUNTIME_NOTICE]",
            "Skills newly readable in this session:",
            "- skill-a",
            "",
            MEMORY_NOTICE_HEADING,
            "本地增量",
            "",
            GROUP_MEMORY_NOTICE_HEADING,
            "群增量",
            "",
            DM_MEMORY_NOTICE_HEADING,
            "私聊增量",
            "",
            "### Session mode",
            "- mode: limited",
        ]
    )
    message = {"role": "user", "content": content}

    filtered = filter_memory_notice_for_scope(
        message,
        include_local=False,
        isolated_kind="dm",
    )
    assert filtered is not None
    text = filtered["content"]
    assert "本地增量" not in text
    assert "群增量" not in text
    assert "私聊增量" in text
    assert "skill-a" in text
    assert "mode: limited" in text
    assert "本地增量" in message["content"]

    local_only = filter_memory_notice_for_scope(
        {"role": "user", "content": f"[RUNTIME_NOTICE]\n{MEMORY_NOTICE_HEADING}\n旧本地"},
        include_local=False,
        isolated_kind="dm",
    )
    assert local_only is None


def test_notice_filter_keeps_matching_local_and_isolated_sections() -> None:
    message = {
        "role": "user",
        "content": "\n".join(
            [
                "[RUNTIME_NOTICE]",
                MEMORY_NOTICE_HEADING,
                "本地",
                GROUP_MEMORY_NOTICE_HEADING,
                "群",
                DM_MEMORY_NOTICE_HEADING,
                "私聊",
            ]
        ),
    }
    filtered = filter_memory_notices_for_scope(
        [message],
        include_local=True,
        isolated_kind="dm",
    )
    assert filtered[0]["content"] == "\n".join(
        [
            "[RUNTIME_NOTICE]",
            MEMORY_NOTICE_HEADING,
            "本地",
            DM_MEMORY_NOTICE_HEADING,
            "私聊",
        ]
    )


def test_isolated_notice_renders_dm_heading() -> None:
    message, _ = deliver_for_scope(
        "session:ext:qq-official-1:dm-a",
        [],
        now="2026-12-02T12:00:00+08:00",
        group_memory_provider=lambda **_: {
            "rev": 1,
            "from_rev": 0,
            "text": "- 私聊约定",
            "rebase": False,
            "heading": DM_MEMORY_NOTICE_HEADING,
        },
    )
    assert message is not None
    assert DM_MEMORY_NOTICE_HEADING in message["content"]
    assert GROUP_MEMORY_NOTICE_HEADING not in message["content"]
