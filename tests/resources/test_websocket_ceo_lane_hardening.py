"""CEO websocket 车道硬化：转发层不得把失败抛回回合，发送任务不得静默退出，暂停不得孤儿化排队条目。

三条都在 `ceo_websocket` 的闭包里，跑不起真 websocket，只能锁代码形状——但症状同属
"页面永久停在半截回合、刷新才同步"，值得钉住：

- `RuntimeAgentSession._emit` 逐个 await 订阅者且不捕获，所以转发层抛出的异常会打断
  正在收尾的回合（message_end 之后还有 state_snapshot/turn_end），前端就永远等不到收尾帧；
- `sender()` 若因单帧写失败而退出，socket 仍是开的，客户端收不到 close 也就不会自动重连；
- `client.pause_turn` 里的 `pause` 会经 `cancel_session_tasks` 掐掉本条回合链，链尾那次
  drain 因此不会再跑：暂停之后必须自己请一次接棒，否则点过插话的那条消息没人发。
"""

from __future__ import annotations

from pathlib import Path

from g3ku.runtime.api import websocket_ceo

SOURCE = Path(websocket_ceo.__file__).read_text(encoding="utf-8")


def _block(start_marker: str, end_marker: str) -> str:
    start = SOURCE.index(start_marker)
    return SOURCE[start:SOURCE.index(end_marker, start)]


def test_relay_guard_keeps_turn_emission_alive_on_forwarding_failure():
    guard = _block("async def relay_session_event(", "async def _relay_session_event(")
    assert "await _relay_session_event(event)" in guard, "转发主体未被包进守卫"
    assert "except Exception:" in guard and "logger.exception" in guard, "失败未记日志"
    assert "except asyncio.CancelledError" in guard, "取消必须继续上抛"
    # 订阅点必须挂守卫，而不是直接把裸转发函数交给 _emit。
    assert "session.subscribe(relay_session_event)" in SOURCE


def test_sender_drops_single_frame_failure_but_closes_a_dead_lane():
    body = _block("async def sender(", "async def relay_session_event(")
    assert "except WebSocketChannelClosed:\n                raise" in body, "客户端断开应照常终结该 sender"
    assert "failures >= _SENDER_CONSECUTIVE_FAILURE_LIMIT" in body, "缺少连续失败上限"
    assert "await websocket_close(websocket, code=1011)" in body, "放弃前必须关 socket 让前端重连"
    assert "closed.set()" in body
    assert "failures = 0" in body, "成功一帧后未清零"


def test_pause_hands_off_queued_follow_ups_instead_of_orphaning_them():
    branch = _block(
        "if message_type == 'client.pause_turn':",
        "if message_type != 'client.user_message':",
    )
    assert "await session.pause(manual=True)" in branch
    # manual_pause 是绕过手动暂停闸门的唯一凭据；换成别的来源名，那一条插话就留在队列里。
    assert "QUEUED_FOLLOW_UP_MANUAL_PAUSE_SOURCE" in branch, "暂停后必须按 manual_pause 来源请接棒"
    assert "request_queued_follow_up_dispatch" in branch, "暂停没有请求接棒"
    # after_turn 条目也在等暂停这一刻：判据看整个队列，不能只看跳界那一档。
    assert "has_any_queued_follow_up_messages" in branch, "暂停后只看插话队列会漏掉本轮结束后发送的条目"


def test_queue_branch_forwards_the_after_turn_mode_to_the_runtime():
    # 浏览器发 client.user_message 时带 after_turn：服务端只排队、不打断当前轮，
    # 用完还是按 after_turn 条目交给回合结束后接棒。
    branch = _block(
        "if _current_session_is_running() or _inbound_hold()",
        "preview_text = _history_text(user_messages[-1].content)",
    )
    assert "after_turn=bool(data.get('after_turn'))" in branch, "after_turn 没有传到排队车道"
    # 浏览器按本地帧判「还在跑」、服务端已收尾的竞态：受理后要立刻请一次接棒。
    assert "source='ws_follow_up_enqueue'" in branch, "空闲竞态下条目会留到下一次重连"


def test_handshake_first_frame_does_not_wait_for_artifact_usage():
    # 请求工件聚合（3–17s）只为补历史行的 token 读数，不能挡在第一帧之前。
    compose = _block(
        "def _compose_ceo_snapshot() -> list[dict[str, Any]]:",
        "persisted_messages = await run_off_event_loop(_compose_ceo_snapshot)",
    )
    assert "defer_artifact_usage=True" in compose, "握手投影仍在扫请求工件目录"
    handshake = SOURCE[SOURCE.index("async def ceo_websocket("):]
    assert "_deliver_snapshot_artifact_usage(" in handshake, "补发没有挂在握手车道上"
    assert "artifact_usage_task.cancel()" in handshake, "socket 关闭时必须取消补发任务"


def test_handshake_sends_sidebar_frames_before_the_projection():
    # 侧栏与运行态不等快照：hello / 目录 / state 必须在重投影之前发出去，且只发一次。
    handshake = SOURCE[SOURCE.index("async def ceo_websocket("):]
    compose_at = handshake.index("def _compose_ceo_snapshot() -> list[dict[str, Any]]:")
    before = handshake[:compose_at]
    after = handshake[compose_at:]
    for frame in ("type='hello'", "type='ceo.sessions.snapshot'", "type='ceo.state'"):
        assert frame in before, f"{frame} 没有在投影之前发出"
        assert frame not in after, f"{frame} 在投影之后又发了一次"
    assert "await run_off_event_loop(_compose_ceo_snapshot)" in after
