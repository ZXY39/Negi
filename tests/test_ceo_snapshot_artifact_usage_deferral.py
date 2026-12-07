"""握手首帧不得为历史行的 token 用量去扫请求工件目录。

`read_session_turn_token_usage` 要 glob 并逐个解析会话的请求工件目录（大会话实测
300+ 文件 / 3–17 秒），而它只为给缺 transcript 级 usage 的旧行补一个展示读数。
握手投影因此传 `defer_artifact_usage=True`，缺的那部分由
`_deliver_snapshot_artifact_usage` 在后台算完后按 turn_id 补一帧。
"""

from __future__ import annotations

from typing import Any

from g3ku.runtime.api import websocket_ceo

LEGACY_ROWS: list[dict[str, Any]] = [
    {"role": "user", "content": "question", "turn_id": "t1"},
    {"role": "assistant", "content": "reply", "turn_id": "t1"},
]


def test_snapshot_can_skip_the_artifact_usage_scan(monkeypatch) -> None:
    def _boom(session_id: str) -> dict[str, dict[str, int]]:
        raise AssertionError("首帧路径不得触发请求工件扫描")

    monkeypatch.setattr(websocket_ceo, "read_session_turn_token_usage", _boom)

    snapshot = websocket_ceo._build_ceo_snapshot(
        LEGACY_ROWS,
        session_id="web:test",
        defer_artifact_usage=True,
    )

    assert [item["role"] for item in snapshot] == ["user", "assistant"]
    assert "usage" not in snapshot[1]


def test_snapshot_still_aggregates_when_not_deferred(monkeypatch) -> None:
    monkeypatch.setattr(
        websocket_ceo,
        "read_session_turn_token_usage",
        lambda session_id: {
            "t1": {"input_tokens": 90, "output_tokens": 10, "cache_hit_tokens": 5, "call_count": 3},
        },
    )

    snapshot = websocket_ceo._build_ceo_snapshot(LEGACY_ROWS, session_id="web:test")

    assert snapshot[1]["usage"]["input_tokens"] == 90
    assert snapshot[1]["usage"]["call_count"] == 3


async def test_deferred_delivery_pushes_only_the_missing_turn_ids(monkeypatch) -> None:
    scanned: list[str] = []

    def _scan(session_id: str) -> dict[str, dict[str, int]]:
        scanned.append(session_id)
        return {
            "t1": {"input_tokens": 10, "output_tokens": 2, "cache_hit_tokens": 0, "call_count": 1},
            "t2": {"input_tokens": 20, "output_tokens": 4, "cache_hit_tokens": 0, "call_count": 1},
        }

    monkeypatch.setattr(websocket_ceo, "read_session_turn_token_usage", _scan)
    pushed: list[dict[str, Any]] = []

    async def _push(data: dict[str, Any]) -> None:
        pushed.append(data)

    delivered = await websocket_ceo._deliver_snapshot_artifact_usage(
        "web:test",
        [
            # 已有 transcript 级 usage 的行不参与补发，也不能被工件聚合盖掉。
            {"role": "assistant", "content": "a", "turn_id": "t1", "usage": {"input_tokens": 1}},
            {"role": "assistant", "content": "b", "turn_id": "t2"},
            {"role": "user", "content": "c", "turn_id": "t3"},
        ],
        _push,
    )

    assert scanned == ["web:test"]
    assert set(delivered) == {"t2"}
    assert pushed == [{"usage": {"t2": {"input_tokens": 20, "output_tokens": 4, "cache_hit_tokens": 0, "call_count": 1}}}]


async def test_deferred_delivery_skips_when_no_row_needs_usage(monkeypatch) -> None:
    def _boom(session_id: str) -> dict[str, dict[str, int]]:
        raise AssertionError("没有缺 usage 的行时不该扫工件目录")

    monkeypatch.setattr(websocket_ceo, "read_session_turn_token_usage", _boom)
    pushed: list[dict[str, Any]] = []

    async def _push(data: dict[str, Any]) -> None:
        pushed.append(data)

    delivered = await websocket_ceo._deliver_snapshot_artifact_usage(
        "web:test",
        [{"role": "assistant", "content": "a", "turn_id": "t1", "usage": {"input_tokens": 1}}],
        _push,
    )

    assert delivered == {}
    assert pushed == []


async def test_deferred_delivery_swallows_scan_failure(monkeypatch) -> None:
    def _boom(session_id: str) -> dict[str, dict[str, int]]:
        raise OSError("artifact directory unreadable")

    monkeypatch.setattr(websocket_ceo, "read_session_turn_token_usage", _boom)
    pushed: list[dict[str, Any]] = []

    async def _push(data: dict[str, Any]) -> None:
        pushed.append(data)

    delivered = await websocket_ceo._deliver_snapshot_artifact_usage("web:test", LEGACY_ROWS, _push)

    assert delivered == {}
    assert pushed == []
