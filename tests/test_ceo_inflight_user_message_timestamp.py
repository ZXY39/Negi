"""在飞快照提问行的送达时刻：web 作家入站盖 timestamp，快照行要带得出去。

前端刷新重连后头部秒数从真正的提问时刻起算，靠的就是 ``inflight_turn.user_messages``
行上的 timestamp；行里没带时起点缺失，头部秒数会落成 ``--``（2026-11-13 实盘事故，
会话 ``web:ceo-4a6a04a00fad``）。转录行的时间戳仍由落盘路径自己盖（
``session/manager.add_message``），这里只钉快照车道。
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from g3ku.runtime.api import websocket_ceo
from g3ku.runtime.session_agent import RuntimeAgentSession


def _parseable(value) -> bool:
    try:
        datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return False
    return True


def test_web_composer_inputs_carry_delivery_timestamp() -> None:
    messages = websocket_ceo._normalize_client_user_messages("web:ceo-1", {"text": "hi"})
    assert len(messages) == 1
    assert _parseable(messages[0].timestamp)


def test_composer_batch_inputs_all_get_the_batch_moment() -> None:
    messages = websocket_ceo._normalize_client_user_messages(
        "web:ceo-1", {"messages": [{"text": "a"}, {"text": "b"}]}
    )
    assert [message.content for message in messages] == ["a", "b"]
    assert all(_parseable(message.timestamp) for message in messages)


def test_uploaded_composer_input_carries_the_timestamp_too(monkeypatch) -> None:
    # 带附件的输入走 `_build_user_message` 的 UserInputMessage 分支，同样要盖时刻；
    # 路径校验不是本测的重点，桩掉即可。
    uploads = [{"name": "a.png", "path": "C:/tmp/web-ceo-uploads/web_ceo-1/aa_a.png", "kind": "image", "mime_type": "image/png"}]
    monkeypatch.setattr(websocket_ceo, "_normalize_uploaded_files", lambda session_id, payload: [dict(uploads[0])])
    messages = websocket_ceo._normalize_client_user_messages(
        "web:ceo-1", {"text": "看这张图", "uploads": uploads}
    )
    assert len(messages) == 1
    assert _parseable(messages[0].timestamp)


def test_inflight_snapshot_user_messages_expose_the_timestamp() -> None:
    session = RuntimeAgentSession(
        SimpleNamespace(model="demo", reasoning_effort=None, multi_agent_runner=None),
        session_key="web:ceo-1",
        channel="web",
        chat_id="ceo-1",
    )
    message = websocket_ceo._normalize_client_user_messages("web:ceo-1", {"text": "继续"})[0]
    session._last_prompt = message

    row = session._pending_user_messages_snapshot()[-1]
    assert row["content"] == "继续"
    assert _parseable(row.get("timestamp"))
