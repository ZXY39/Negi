"""Event hub, SSE stream, and AgentEvent relay tests for the External Agent API.

The SSE endpoint is exercised by invoking the endpoint coroutine directly and
iterating the returned ``StreamingResponse.body_iterator``: neither this
Starlette TestClient build (waits for full response completion) nor httpx
ASGITransport (same) can stream incremental chunks. Real over-the-wire SSE is
covered by the mock-bridge E2E script (rebuild Step 3).
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from g3ku.core.events import AgentEvent
from g3ku.runtime.api import external_v1
from g3ku.runtime.api.external_auth import ExternalApiPrincipal
from g3ku.runtime.external_events import (
    SessionEventHub,
    get_session_event_hub,
    make_session_event_relay,
    reset_session_event_hubs,
)
from g3ku.runtime.external_sessions import (
    ExternalSessionRegistry,
    reset_external_session_registry,
)

_PRINCIPAL = ExternalApiPrincipal(bridge_id="test-bridge", label="test")


@pytest.fixture(autouse=True)
def clean_hubs():
    reset_session_event_hubs()
    yield
    reset_session_event_hubs()


def test_hub_assigns_monotonic_seq_and_replays():
    hub = SessionEventHub("ext:b:1", buffer_size=64)
    hub.publish("turn.started", turn_id="t1")
    hub.publish("reply.delta", turn_id="t1", text="hello")
    hub.publish("turn.completed", turn_id="t1")

    events = hub.replay(0)
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert [e["type"] for e in events] == ["turn.started", "reply.delta", "turn.completed"]
    assert hub.replay(2) == [events[2]]
    assert hub.replay(3) == []


def test_hub_buffer_evicts_oldest_when_full():
    hub = SessionEventHub("ext:b:2", buffer_size=16)
    for index in range(20):
        hub.publish("progress", text=str(index))
    events = hub.replay(0)
    assert len(events) == 16
    assert events[0]["seq"] == 5  # oldest 4 evicted
    assert events[-1]["seq"] == 20


def test_relay_maps_session_events():
    reset_session_event_hubs()
    session_key = "ext:test-bridge:relay"
    relay = make_session_event_relay(session_key, turn_id="t9")

    import asyncio

    async def dispatch(events):
        for event in events:
            await relay(event)

    asyncio.run(
        dispatch(
            [
                AgentEvent(type="assistant_stream_delta", payload={"turn_id": "t9", "text": "流式文本", "source": "user"}),
                AgentEvent(type="message_delta", payload={"kind": "progress", "text": "阶段推进"}),
                AgentEvent(type="tool_execution_start", payload={"tool_name": "shell"}),
                AgentEvent(type="tool_execution_end", payload={"is_error": True, "text": "工具失败"}),
                AgentEvent(
                    type="message_end",
                    payload={"turn_id": "t9", "text": "最终答复 [SESSION EVENTS]\ninternal", "source": "user"},
                ),
            ]
        )
    )

    hub = get_session_event_hub(session_key)
    events = hub.replay(0)
    types = [e["type"] for e in events]
    assert types == ["reply.delta", "progress", "progress", "progress", "reply.final"]

    delta = events[0]
    assert delta["text"] == "流式文本" and delta["turn_id"] == "t9"

    progress_kinds = [e["kind"] for e in events[1:4]]
    assert progress_kinds == ["milestone", "tool", "tool_error"]
    assert events[2]["text"].startswith("🔧 ")
    assert events[3]["text"].startswith("⚠️ ")

    final = events[4]
    assert final["text"] == "最终答复"  # sanitized internal tail removed
    assert final["turn_id"] == "t9"


def test_relay_maps_message_end_usage_from_payload():
    """reply.final 的 usage 来自发出侧随事件带出的那一份，不再按 turn id 猜查哪个会话的字典。"""
    reset_session_event_hubs()
    session_key = "ext:test-bridge:usage"
    relay = make_session_event_relay(session_key, turn_id="t9")

    import asyncio

    usage = {"input_tokens": 1921, "output_tokens": 18, "cache_hit_tokens": 16384, "call_count": 1}
    asyncio.run(
        relay(
            AgentEvent(
                type="message_end",
                payload={
                    "turn_id": "9870a15bac5540fe",
                    "text": "答复正文",
                    "source": "user",
                    "usage": dict(usage),
                },
            )
        )
    )

    events = get_session_event_hub(session_key).replay(0)
    final = events[-1]
    assert final["type"] == "reply.final"
    assert final["usage"] == usage


def test_relay_omits_usage_when_event_carries_none():
    reset_session_event_hubs()
    session_key = "ext:test-bridge:usage-none"
    relay = make_session_event_relay(session_key, turn_id="t9")

    import asyncio

    asyncio.run(
        relay(AgentEvent(type="message_end", payload={"turn_id": "aaaa1111bbbb2222", "text": "答复", "source": "user"}))
    )

    final = get_session_event_hub(session_key).replay(0)[-1]
    assert final["type"] == "reply.final"
    assert "usage" not in final


def test_relay_logs_reply_skip_with_attributable_reading():
    """两条"不投递"的早退各留一行读数，且按有没有人在等分档。

    这两条 return 在账本登记与 hub 发布之前，所以账本里连行都没有，调用方只能看到
    `no_final_written`——事后分不清"模型静默"与"正文被整段判成内部回声"。
    `reason` / `raw_chars` / `waiting` 三项就是那两种情况的区分；没人等时留 DEBUG，
    有人正等这句时抬到 INFO（静默轮大量存在，全按 INFO 就淹了）。

    心跳内部轮那一档已删：唤醒回合是普通回合，`message_end` 不再带内部轮标记。
    """
    import re

    from loguru import logger

    records: list[dict] = []
    sink_id = logger.add(lambda message: records.append(message.record), level="TRACE")
    session_key = "ext:test-bridge:skip-log"
    relay = make_session_event_relay(session_key, turn_id="t4")

    def skipped() -> list[dict]:
        return [item for item in records if "external reply skipped" in str(item["message"])]

    try:
        silent_raw = "这句不该投递"
        asyncio.run(relay(AgentEvent(type="message_end", payload={"silent_reply": True, "text": silent_raw})))
        assert skipped()[-1]["level"].name == "DEBUG"
        assert f"reason=silent_reply raw_chars={len(silent_raw)} waiting=0" in str(skipped()[-1]["message"])

        # 整段都是内部回声：正文非空、洗完全空——这一档必须与"模型静默"分开，否则只能靠猜。
        echo_raw = "[SESSION EVENTS]\n内部事件若干"
        asyncio.run(relay(AgentEvent(type="message_end", payload={"text": echo_raw})))
        tail = str(skipped()[-1]["message"])
        assert re.search(r"reason=sanitized_empty raw_chars=\d+ waiting=0", tail)
        assert f"raw_chars={len(echo_raw)}" in tail
        assert get_session_event_hub(session_key).replay(0) == []

        hub = get_session_event_hub(session_key)
        queue = hub.subscribe()
        try:
            assert hub.subscriber_count() == 1
            before = len(skipped())
            asyncio.run(relay(AgentEvent(type="message_end", payload={"silent_reply": True, "text": silent_raw})))
            assert len(skipped()) == before + 1
            assert skipped()[-1]["level"].name == "INFO"
            assert f"reason=silent_reply raw_chars={len(silent_raw)} waiting=1" in str(skipped()[-1]["message"])
        finally:
            hub.unsubscribe(queue)
    finally:
        logger.remove(sink_id)


def test_relay_delivers_a_wake_turn_reply_like_any_other_turn():
    """唤醒回合是普通回合：有可见正文就照常投递，不存在内部轮早退或机器 ACK。"""
    session_key = "ext:test-bridge:wake"
    relay = make_session_event_relay(session_key, turn_id="t5")

    asyncio.run(
        relay(
            AgentEvent(
                type="message_end",
                payload={"turn_id": "t5", "text": "续跑完成：视频已重新派发", "source": "user"},
            )
        )
    )

    events = get_session_event_hub(session_key).replay(0)
    assert [event["type"] for event in events] == ["reply.final"]
    assert events[0]["text"] == "续跑完成：视频已重新派发"
    assert events[0]["source"] == "user"


def test_relay_message_end_extracts_local_file_attachments(tmp_path, monkeypatch):
    """回复正文里的 markdown 本地文件链接被提取为结构化附件：引用整段从正文摘掉，
    事件携带签名 URL，桥据此发真实文件消息。

    渠道白名单只放行 workspace，所以这里把 workspace 一并指到 tmp_path。
    """
    monkeypatch.setattr(
        "g3ku.runtime.api.ceo_media.workspace_path", lambda: tmp_path
    )
    session_key = "ext:test-bridge:files"
    relay = make_session_event_relay(session_key, turn_id="t2")
    doc = tmp_path / "日报.docx"
    doc.write_bytes(b"doc")

    import asyncio

    asyncio.run(
        relay(
            AgentEvent(
                type="message_end",
                payload={"turn_id": "t2", "text": f"已完成：[日报文件]({doc})", "source": "user"},
            )
        )
    )

    events = get_session_event_hub(session_key).replay(0)
    assert len(events) == 1
    final = events[0]
    assert final["type"] == "reply.final"
    assert final["text"] == "已完成："
    assert str(doc) not in final["text"]
    assert len(final["attachments"]) == 1
    attachment = final["attachments"][0]
    assert attachment["name"] == "日报.docx"
    assert attachment["size"] == 3
    assert attachment["url"].startswith("/api/ceo/media/original?token=")


def test_relay_message_end_without_file_links_has_no_attachments():
    session_key = "ext:test-bridge:nofiles"
    relay = make_session_event_relay(session_key, turn_id="t3")

    import asyncio

    asyncio.run(
        relay(
            AgentEvent(
                type="message_end",
                payload={"turn_id": "t3", "text": "纯文本，外链 [x](https://example.com/a.png)", "source": "user"},
            )
        )
    )

    events = get_session_event_hub(session_key).replay(0)
    assert len(events) == 1
    assert "attachments" not in events[0]
    assert events[0]["text"] == "纯文本，外链 [x](https://example.com/a.png)"


@pytest.fixture
def sse_env(monkeypatch, tmp_path):
    reset_external_session_registry()
    registry = ExternalSessionRegistry(tmp_path)
    monkeypatch.setattr(external_v1, "get_external_session_registry", lambda: registry)
    return registry


class _FakeRequest:
    async def is_disconnected(self) -> bool:
        return False


async def _open_stream(session_key: str, *, last_event_id: str | None = None):
    response = await external_v1.stream_external_events(
        session_key,
        _FakeRequest(),
        principal=_PRINCIPAL,
        last_event_id=last_event_id,
    )
    assert response.media_type == "text/event-stream"
    return response.body_iterator


async def _collect_lines(iterator, *, want_data_lines: int, timeout: float = 5.0) -> list[str]:
    lines: list[str] = []
    data_count = 0

    async def pump() -> None:
        nonlocal data_count
        async for chunk in iterator:
            text = chunk if isinstance(chunk, str) else chunk.decode("utf-8")
            for line in text.splitlines():
                lines.append(line)
                if line.startswith("data:"):
                    data_count += 1
            if data_count >= want_data_lines:
                return

    await asyncio.wait_for(pump(), timeout=timeout)
    return lines


@pytest.mark.asyncio
async def test_sse_replays_backlog_with_last_event_id(sse_env):
    registry = sse_env
    entry, _ = registry.resolve_or_create(bridge_id="test-bridge", external_key="qq:dm:sse")
    hub = get_session_event_hub(entry.session_key)
    hub.publish("turn.started", turn_id="t1")
    hub.publish("reply.delta", turn_id="t1", text="abc")
    hub.publish("turn.completed", turn_id="t1")

    iterator = await _open_stream(entry.session_key)
    lines = await _collect_lines(iterator, want_data_lines=3)
    await iterator.aclose()

    data_lines = [line for line in lines if line.startswith("data:")]
    assert len(data_lines) == 3
    assert '"turn.started"' in data_lines[0]
    assert '"turn.completed"' in data_lines[2]
    id_lines = [line for line in lines if line.startswith("id:")]
    assert id_lines[:3] == ["id: 1", "id: 2", "id: 3"]

    # Replay honors Last-Event-ID: only events after seq 2 arrive.
    iterator2 = await _open_stream(entry.session_key, last_event_id="2")
    lines2 = await _collect_lines(iterator2, want_data_lines=1)
    await iterator2.aclose()

    data_lines2 = [line for line in lines2 if line.startswith("data:")]
    assert len(data_lines2) == 1
    assert '"turn.completed"' in data_lines2[0]


@pytest.mark.asyncio
async def test_sse_stale_last_event_id_after_restart_replays_backlog(sse_env):
    """服务端重启后 hub.seq 清零，桥重连携带的是旧进程的大序号；该序号
    越过本进程已发布序号时必须回退为全量重放，而不是静默丢弃积压。"""
    registry = sse_env
    entry, _ = registry.resolve_or_create(bridge_id="test-bridge", external_key="qq:dm:restart")
    hub = get_session_event_hub(entry.session_key)
    hub.publish("turn.started", turn_id="t1")
    hub.publish("reply.delta", turn_id="t1", text="abc")
    hub.publish("turn.completed", turn_id="t1")

    iterator = await _open_stream(entry.session_key, last_event_id="7")
    lines = await _collect_lines(iterator, want_data_lines=3)
    await iterator.aclose()

    data_lines = [line for line in lines if line.startswith("data:")]
    assert len(data_lines) == 3
    assert '"turn.started"' in data_lines[0]
    assert '"turn.completed"' in data_lines[2]
    id_lines = [line for line in lines if line.startswith("id:")]
    assert id_lines[:3] == ["id: 1", "id: 2", "id: 3"]


@pytest.mark.asyncio
async def test_sse_unknown_session_404(sse_env):
    with pytest.raises(HTTPException) as exc:
        await external_v1.stream_external_events(
            "ext:test-bridge:nope", _FakeRequest(), principal=_PRINCIPAL, last_event_id=None
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_sse_foreign_bridge_session_404(sse_env):
    registry = sse_env
    registry.resolve_or_create(bridge_id="other-bridge", external_key="qq:dm:x")
    foreign = registry.get_session_key(bridge_id="other-bridge", external_key="qq:dm:x")
    with pytest.raises(HTTPException) as exc:
        await external_v1.stream_external_events(
            foreign, _FakeRequest(), principal=_PRINCIPAL, last_event_id=None
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_sse_emits_an_event_published_at_the_subscribe_boundary_only_once(sse_env):
    """订阅发生在重放之前：夹在这两者之间发布的那条事件既进了队列也留在缓冲区，
    不去重就会投两遍——对外是"同一条 reply.final 收到两次"，桥那边就是两条相同回复。"""
    registry = sse_env
    entry, _ = registry.resolve_or_create(bridge_id="test-bridge", external_key="qq:dm:dup-boundary")

    iterator = await _open_stream(entry.session_key)
    get_session_event_hub(entry.session_key).publish("reply.final", turn_id="t1", text="只应出现一次")

    data_lines: list[str] = []

    async def pump() -> None:
        async for chunk in iterator:
            text = chunk if isinstance(chunk, str) else chunk.decode("utf-8")
            data_lines.extend(line for line in text.splitlines() if line.startswith("data:"))

    try:
        await asyncio.wait_for(pump(), timeout=0.4)
    except asyncio.TimeoutError:
        pass
    await iterator.aclose()

    assert len(data_lines) == 1, data_lines
    assert '"reply.final"' in data_lines[0]


@pytest.mark.asyncio
async def test_relay_logs_an_event_it_cannot_map_and_still_returns(clean_hubs, monkeypatch) -> None:
    """中继不许抛，但"不抛"不等于"没发生过"。

    这一趟吞掉的正是"渠道始终没收到那句回答"的唯一现场（reply.final 与它的账本登记
    一起没了），所以降级必须带可查的落点。
    """
    from loguru import logger

    from g3ku.runtime import external_events

    def _boom(_text: str) -> str:
        raise RuntimeError("media rewrite exploded")

    monkeypatch.setattr(external_events, "sanitize_channel_outbound_text", _boom)
    session_key = "ext:test-bridge:relay-raises"
    relay = make_session_event_relay(session_key, turn_id="t-raise")

    records: list[str] = []
    sink_id = logger.add(lambda message: records.append(str(message)), level="WARNING")
    try:
        await relay(AgentEvent(type="message_end", payload={"text": "正文", "source": "user"}))
    finally:
        logger.remove(sink_id)

    assert get_session_event_hub(session_key).replay(0) == []
    joined = " ".join(records)
    assert "external relay dropped event" in joined
    assert "message_end" in joined and session_key in joined and "t-raise" in joined


@pytest.mark.asyncio
async def test_outbox_registration_failure_still_publishes_and_says_so(clean_hubs, monkeypatch) -> None:
    """账本登记失败要让回复照发，但要把降级说出来。"""
    from loguru import logger

    from g3ku.runtime import external_events

    session_key = "ext:test-bridge:relay-outbox-fails"
    monkeypatch.setattr(external_events, "record_outbound_message", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("store down")))
    relay = make_session_event_relay(session_key, turn_id="t-outbox", external_key="qq:dm:1")

    records: list[str] = []
    sink_id = logger.add(lambda message: records.append(str(message)), level="WARNING")
    try:
        await relay(AgentEvent(type="message_end", payload={"text": "这是回答", "source": "user"}))
    finally:
        logger.remove(sink_id)

    events = get_session_event_hub(session_key).replay(0)
    assert [event["type"] for event in events] == ["reply.final"]
    assert "outbox_id" not in events[0]
    assert any("external outbox registration failed" in line for line in records)


async def test_relay_message_end_resolves_sticker_marker_into_trailing_attachment(
    tmp_path, monkeypatch
):
    """表情包标记：正文不留标记，图片以 after_text 附件在正文之后发。"""
    category = tmp_path / "stickers" / "atri" / "happy"
    category.mkdir(parents=True)
    (category / "happy_01.gif").write_bytes(b"GIF89a-fake")
    monkeypatch.setattr("g3ku.stickers.catalog.stickers_root", lambda: tmp_path / "stickers")
    monkeypatch.setattr("g3ku.runtime.api.ceo_media.workspace_path", lambda: tmp_path)

    session_key = "ext:test-bridge:sticker"
    relay = make_session_event_relay(session_key, turn_id="t-sticker", external_key="qq:dm:1")

    await relay(
        AgentEvent(
            type="message_end",
            payload={
                "turn_id": "t-sticker",
                "text": "好耶\n[[sticker:atri/happy]]\n",
                "source": "user",
            },
        )
    )

    final = get_session_event_hub(session_key).replay(0)[0]
    assert final["type"] == "reply.final"
    assert final["text"] == "好耶"
    assert "sticker" not in final["text"]
    attachment = final["attachments"][0]
    # 注册表引导会把未编号的文件改名成 001.gif（编号是可见性真相）。
    assert attachment["name"] == "001.gif"
    assert attachment["kind"] == "image"
    assert attachment["after_text"] is True


async def test_relay_message_end_sticker_only_reply_still_delivers(tmp_path, monkeypatch):
    """纯表情回合：正文被标记清空，事件仍要发出去并进账本。"""
    category = tmp_path / "stickers" / "panda" / "smug"
    category.mkdir(parents=True)
    (category / "smug_01.png").write_bytes(b"\x89PNG-fake")
    monkeypatch.setattr("g3ku.stickers.catalog.stickers_root", lambda: tmp_path / "stickers")
    monkeypatch.setattr("g3ku.runtime.api.ceo_media.workspace_path", lambda: tmp_path)

    session_key = "ext:test-bridge:sticker-only"
    relay = make_session_event_relay(session_key, turn_id="t-only", external_key="qq:dm:1")

    await relay(
        AgentEvent(
            type="message_end",
            payload={"turn_id": "t-only", "text": "[[sticker:panda/smug]]", "source": "user"},
        )
    )

    final = get_session_event_hub(session_key).replay(0)[0]
    assert final["text"] == ""
    assert final.get("outbox_id")
    assert len(final["attachments"]) == 1


async def test_relay_stream_delta_hides_partial_sticker_marker():
    """流式推的是累计全文：半截标记不落前端。"""
    session_key = "ext:test-bridge:sticker-stream"
    relay = make_session_event_relay(session_key, turn_id="t-stream")

    await relay(
        AgentEvent(type="assistant_stream_delta", payload={"text": "好耶\n[[sticker:atri/ha"})
    )
    await relay(
        AgentEvent(type="assistant_stream_delta", payload={"text": "好耶\n[[sticker:atri/happy]]\n"})
    )

    deltas = [
        event["text"]
        for event in get_session_event_hub(session_key).replay(0)
        if event["type"] == "reply.delta"
    ]
    assert deltas == ["好耶\n", "好耶\n"]
