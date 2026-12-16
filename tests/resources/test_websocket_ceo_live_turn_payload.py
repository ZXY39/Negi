from __future__ import annotations

from types import SimpleNamespace

from g3ku.runtime.api import websocket_ceo


def test_build_live_turn_payload_omits_preserved_turn_when_assistant_turn_already_persisted() -> None:
    session = SimpleNamespace(
        inflight_turn_snapshot=lambda: {
            "source": "heartbeat",
            "turn_id": "turn-heartbeat-current",
            "status": "running",
            "assistant_text": "heartbeat processing",
        },
        preserved_inflight_turn_snapshot=lambda: {
            "source": "user",
            "turn_id": "turn-user-preserved",
            "status": "running",
            "user_message": {"content": "Install the skill"},
            "assistant_text": "Still working on it...",
        },
    )
    persisted_session = SimpleNamespace(
        messages=[
            {
                "role": "assistant",
                "turn_id": "turn-user-preserved",
                "content": "Already persisted final reply",
            }
        ]
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", persisted_session)

    assert payload["inflight_turn"]["turn_id"] == "turn-heartbeat-current"
    assert "preserved_turn" not in payload


def test_build_live_turn_payload_keeps_preserved_turn_when_assistant_turn_not_persisted() -> None:
    session = SimpleNamespace(
        inflight_turn_snapshot=lambda: {
            "source": "heartbeat",
            "turn_id": "turn-heartbeat-current",
            "status": "running",
            "assistant_text": "heartbeat processing",
        },
        preserved_inflight_turn_snapshot=lambda: {
            "source": "user",
            "turn_id": "turn-user-preserved",
            "status": "running",
            "user_message": {"content": "Install the skill"},
            "assistant_text": "Still working on it...",
        },
    )
    persisted_session = SimpleNamespace(messages=[])

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", persisted_session)

    assert payload["inflight_turn"]["turn_id"] == "turn-heartbeat-current"
    assert payload["preserved_turn"]["turn_id"] == "turn-user-preserved"


def test_build_live_turn_payload_preserves_streamed_assistant_text_for_reconnect_bootstrap() -> None:
    session = SimpleNamespace(
        inflight_turn_snapshot=lambda: {
            "source": "user",
            "turn_id": "turn-stream-current",
            "status": "running",
            "user_message": {"content": "Explain the change"},
            "assistant_text": "Partial streamed answer",
        },
        preserved_inflight_turn_snapshot=lambda: None,
    )
    persisted_session = SimpleNamespace(messages=[])

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", persisted_session)

    assert payload["inflight_turn"]["turn_id"] == "turn-stream-current"
    assert payload["inflight_turn"]["assistant_text"] == "Partial streamed answer"


def _settled_session(snapshot: dict) -> SimpleNamespace:
    return SimpleNamespace(
        _state=SimpleNamespace(is_running=False),
        _active_turn_id="",
        inflight_turn_snapshot=lambda: snapshot,
        preserved_inflight_turn_snapshot=lambda: None,
    )


def test_build_live_turn_payload_drops_inflight_turn_when_assistant_turn_already_persisted() -> None:
    session = _settled_session(
        {
            "source": "user",
            "turn_id": "turn-user-archived",
            "status": "running",
            "assistant_text": "这一轮处理失败",
            "turns": [{"seq": 1, "turn_id": "turn-user-archived", "tools": []}],
        }
    )
    persisted_session = SimpleNamespace(
        messages=[{"role": "assistant", "turn_id": "turn-user-archived", "content": "已归档"}]
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", persisted_session)

    # 账本行已经落了这个回合：再下发在飞快照，前端会按同一 turn_id 画第二条轨道。
    assert payload["inflight_turn"] is None


def test_build_live_turn_payload_keeps_settled_inflight_turn_when_not_persisted() -> None:
    session = _settled_session(
        {
            "source": "user",
            "turn_id": "turn-user-live",
            "status": "running",
            "assistant_text": "还在收尾",
            "turns": [{"seq": 1, "turn_id": "turn-user-live", "tools": []}],
        }
    )
    persisted_session = SimpleNamespace(messages=[])

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", persisted_session)

    assert payload["inflight_turn"] is not None
    assert payload["inflight_turn"]["turn_id"] == "turn-user-live"


def test_build_live_turn_payload_keeps_paused_inflight_turn_even_when_persisted() -> None:
    session = _settled_session(
        {
            "source": "user",
            "turn_id": "turn-user-paused",
            "status": "paused",
            "assistant_text": "已暂停",
            "turns": [{"seq": 1, "turn_id": "turn-user-paused", "tools": []}],
        }
    )
    persisted_session = SimpleNamespace(
        messages=[{"role": "assistant", "turn_id": "turn-user-paused", "content": "已归档的暂停行"}]
    )

    payload = websocket_ceo._build_live_turn_payload(session, "web:shared", persisted_session)

    # 暂停那一轮还没真正收尾：留着它把仍在飞的工具画完。
    assert payload["inflight_turn"] is not None
    assert payload["inflight_turn"]["status"] == "paused"
