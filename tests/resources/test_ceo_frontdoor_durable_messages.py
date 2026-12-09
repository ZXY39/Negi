"""S2: 写入侧与恢复侧共用同一条 durable 剥离实现。

这一组是 A2 的 characterization 测试：改动前后行为必须逐字一致，所以它先绿；
但它把两侧现有的**全部**差异显式钉住（恢复侧不 fold 内部提示、不丢图片附录、
保留长期记忆快照；写入侧 fold + 丢附录 + 剥记忆快照），任何一侧被静默改口径都会红。
"""

from __future__ import annotations

import unittest

from g3ku.runtime import web_ceo_sessions
from g3ku.runtime.frontdoor._ceo_runtime_ops import CeoFrontDoorRuntimeOps
from g3ku.runtime.image_retention import RETAINED_IMAGES_MARKER


def _injected(kind: str, injection_id: str) -> dict:
    return {"mid_insert": {"id": injection_id, "kind": kind}}


def _message(role: str, content: str, **extra) -> dict:
    record = {"role": role, "content": content}
    record.update(extra)
    return record


def _heartbeat() -> dict:
    return _message("user", "heartbeat rule v1", metadata={"internal_prompt_kind": "heartbeat_rule"})


def _fixture() -> list[dict]:
    return [
        _message("system", "stable-system"),
        _message(
            "user",
            "turn-only note body",
            metadata=_injected("turn_only_note", "turn-only-1"),
        ),
        _message(
            "assistant",
            "## 长期记忆\nmemory snapshot body",
            metadata=_injected("retrieval_memory_snapshot", "memory-1"),
        ),
        _heartbeat(),
        _heartbeat(),
        _message("user", "image appendix", metadata={RETAINED_IMAGES_MARKER: True}),
        _message("assistant", "answer"),
    ]


class DurableStrippingParityTests(unittest.TestCase):
    def test_write_side_drops_appendix_folds_internal_and_strips_memory_snapshot(self) -> None:
        durable = CeoFrontDoorRuntimeOps._durable_frontdoor_request_body_messages(_fixture())
        self.assertEqual(
            durable,
            [
                _message("system", "stable-system"),
                _heartbeat(),
                _message("assistant", "answer"),
            ],
        )

    def test_restore_side_keeps_appendix_and_internal_duplicates_but_strips_turn_only(self) -> None:
        restorable = web_ceo_sessions.restorable_frontdoor_request_body_messages(_fixture())
        self.assertEqual(
            restorable,
            [
                _message("system", "stable-system"),
                _message(
                    "assistant",
                    "## 长期记忆\nmemory snapshot body",
                    metadata=_injected("retrieval_memory_snapshot", "memory-1"),
                ),
                _heartbeat(),
                _heartbeat(),
                _message("user", "image appendix", metadata={RETAINED_IMAGES_MARKER: True}),
                _message("assistant", "answer"),
            ],
        )

    def test_restoring_a_durable_baseline_is_idempotent(self) -> None:
        durable = CeoFrontDoorRuntimeOps._durable_frontdoor_request_body_messages(_fixture())
        self.assertEqual(
            web_ceo_sessions.restorable_frontdoor_request_body_messages(durable),
            durable,
        )


if __name__ == "__main__":
    unittest.main()
