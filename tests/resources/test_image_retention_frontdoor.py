"""前门保留接线：压缩/历史重写边界全退、当轮上传不重复附、durable 无附录。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from g3ku.runtime.frontdoor import _ceo_create_agent_impl as create_agent_impl

CreateAgentCeoFrontDoorRunner = create_agent_impl.CreateAgentCeoFrontDoorRunner


@pytest.fixture()
def runner() -> CreateAgentCeoFrontDoorRunner:
    loop = SimpleNamespace(
        app_config=SimpleNamespace(
            get_managed_model=lambda key: SimpleNamespace(image_multimodal_enabled=True)
        ),
        sessions=SimpleNamespace(get_or_create=lambda key: SimpleNamespace(session_key=key)),
    )
    instance = CreateAgentCeoFrontDoorRunner(loop=loop)
    instance._ceo_image_multimodal_for_request = lambda refs: (True, "vision")
    instance._resolve_frontdoor_send_model_context_window = lambda **_: {"context_window_tokens": 128000}
    return instance


def _png(tmp_path: Path, name: str = "a.png") -> Path:
    path = tmp_path / name
    Image.new("RGB", (40, 40), (10, 120, 200)).save(path, format="PNG")
    return path


def test_shrink_reason_change_retires_ledger_and_resets_anchor(
    runner: CreateAgentCeoFrontDoorRunner, tmp_path: Path
) -> None:
    path = _png(tmp_path)
    session = SimpleNamespace(
        _frontdoor_image_ledger=[
            {
                "path": str(path),
                "display_name": "a.png",
                "mime_type": "image/png",
                "sha256": "",
                "source": "upload",
                "added_turn": "old-turn",
                "retired_reason": "",
            }
        ],
        _frontdoor_image_anchor=3,
        _frontdoor_image_last_shrink_reason="",
        _frontdoor_token_compression_applied_turn=False,
    )
    state = {
        "user_input": {"metadata": {"_transcript_turn_id": "new-turn"}},
        "frontdoor_history_shrink_reason": "manual_compression",
    }
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "u"},
        {"role": "assistant", "content": "a"},
    ]
    live, durable, debug = runner._apply_image_retention_to_live_request(
        request_messages=messages,
        payloads=[],
        state=state,
        session=session,
        model_refs=["vision"],
    )
    assert session._frontdoor_image_ledger[0]["retired_reason"] == "compaction"
    # 锚点在新历史上重算（旧值 3 失效）；附录只剩退休占位，没有像素。
    assert session._frontdoor_image_anchor == 2
    assert debug["retired"][0]["reason"] == "compaction"
    text = "\n".join(
        str(block.get("text") or "")
        for item in live
        if isinstance(item.get("content"), list)
        for block in item["content"]
        if isinstance(block, dict)
    )
    assert "[图片已退休]" in text
    assert not any(
        isinstance(block, dict) and block.get("type") == "image_url"
        for item in live
        if isinstance(item.get("content"), list)
        for block in item["content"]
    )


def test_current_turn_upload_is_not_duplicated_into_appendix(
    runner: CreateAgentCeoFrontDoorRunner, tmp_path: Path
) -> None:
    path = _png(tmp_path)
    session = SimpleNamespace(
        _frontdoor_image_ledger=[],
        _frontdoor_image_anchor=None,
        _frontdoor_image_last_shrink_reason="",
        _frontdoor_token_compression_applied_turn=False,
    )
    state = {
        "user_input": {
            "metadata": {
                "_transcript_turn_id": "t1",
                "web_ceo_uploads": [
                    {"kind": "image", "name": "a.png", "path": str(path), "mime_type": "image/png"}
                ],
            }
        },
        "frontdoor_history_shrink_reason": "",
    }
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": [{"type": "text", "text": "看图"}]},
    ]
    live, durable, debug = runner._apply_image_retention_to_live_request(
        request_messages=messages,
        payloads=[],
        state=state,
        session=session,
        model_refs=["vision"],
    )
    assert debug["added_uploads"] == 1
    # 当轮上传由 user 消息承载：附录这一跳不出现，像素只有一份。
    assert not any(
        isinstance(item.get("metadata"), dict) and item["metadata"].get("_negi_retained_images")
        for item in live
    )
    assert session._frontdoor_image_ledger[0]["added_turn"] == "t1"


def test_sticker_sheet_stays_single_hop_and_out_of_ledger(
    runner: CreateAgentCeoFrontDoorRunner, tmp_path: Path
) -> None:
    path = _png(tmp_path, "sheet.png")
    session = SimpleNamespace(
        _frontdoor_image_ledger=[],
        _frontdoor_image_anchor=None,
        _frontdoor_image_last_shrink_reason="",
        _frontdoor_token_compression_applied_turn=False,
    )
    state = {
        "user_input": {"metadata": {"_transcript_turn_id": "t1"}},
        "frontdoor_history_shrink_reason": "",
    }
    live, durable, debug = runner._apply_image_retention_to_live_request(
        request_messages=[{"role": "system", "content": "S"}, {"role": "user", "content": "选表情"}],
        payloads=[
            {
                "ok": True,
                "content_kind": "image",
                "multimodal_open_pending": True,
                "runtime_image_target": {
                    "path": str(path),
                    "mime_type": "image/png",
                    "source_ref": "sticker-sheet:abc",
                    "display_name": "sheet.png",
                },
            }
        ],
        state=state,
        session=session,
        model_refs=["vision"],
    )
    assert debug.get("added_opens", 0) == 0
    assert session._frontdoor_image_ledger == []
    # 单跳语义：拼图折进本次请求末条，不生成跨轮附录。
    tail = live[-1]["content"]
    assert isinstance(tail, list)
    assert any(isinstance(block, dict) and block.get("type") == "image_url" for block in tail)
    assert not any(
        isinstance(item.get("metadata"), dict) and item["metadata"].get("_negi_retained_images")
        for item in live
    )
    assert "image_url" not in str(durable)


def test_estimate_lane_does_not_mutate_ledger_or_anchor(
    runner: CreateAgentCeoFrontDoorRunner, tmp_path: Path
) -> None:
    path = _png(tmp_path)
    ledger = [
        {
            "path": str(path),
            "display_name": "a.png",
            "mime_type": "image/png",
            "sha256": "",
            "source": "upload",
            "added_turn": "t1",
            "retired_reason": "",
        }
    ]
    session = SimpleNamespace(
        _frontdoor_image_ledger=list(ledger),
        _frontdoor_image_anchor=5,
        _frontdoor_image_last_shrink_reason="",
        _frontdoor_token_compression_applied_turn=False,
    )
    state = {
        "user_input": {"metadata": {"_transcript_turn_id": "t2"}},
        "frontdoor_history_shrink_reason": "manual_compression",
    }
    runner._apply_image_retention_to_live_request(
        request_messages=[{"role": "system", "content": "S"}, {"role": "user", "content": "u"}],
        payloads=[],
        state=state,
        session=session,
        model_refs=["vision"],
        commit=False,
    )
    assert session._frontdoor_image_anchor == 5
    assert session._frontdoor_image_last_shrink_reason == ""
    assert session._frontdoor_image_ledger[0]["retired_reason"] == ""


def test_disabled_flag_falls_back_to_single_hop_overlay(
    runner: CreateAgentCeoFrontDoorRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _png(tmp_path)
    monkeypatch.setattr(
        "g3ku.config.live_runtime.get_runtime_config",
        # 真实签名是 (Config, revision, changed) 三元组。
        lambda: (SimpleNamespace(image_retention=SimpleNamespace(enabled=False)), 0, False),
    )
    runner._frontdoor_prompt_contract = lambda **kwargs: SimpleNamespace(
        request_messages=list(kwargs["state"].get("messages") or []),
        prompt_cache_key="cache-key",
        diagnostics={},
    )
    state = {
        "messages": [
            {"role": "system", "content": "S"},
            {"role": "user", "content": "看图"},
        ],
        "model_refs": ["vision"],
        "user_input": {"metadata": {"_transcript_turn_id": "t1"}},
        "pending_content_open_image_payloads": [
            {
                "ok": True,
                "content_kind": "image",
                "mime_type": "image/png",
                "multimodal_open_pending": True,
                "runtime_image_target": {"path": str(path), "mime_type": "image/png"},
            }
        ],
    }
    snapshot = runner._frontdoor_send_preflight_snapshot(
        state=state,
        runtime=SimpleNamespace(context=SimpleNamespace(session=None, session_key="web:shared")),
        tool_schemas=[],
    )
    live_tail = snapshot["request_messages"][-1]["content"]
    assert any(
        isinstance(block, dict) and block.get("type") == "image_url"
        for block in live_tail
    )
    assert "图片已通过 content_open 打开" in str(live_tail[0].get("text"))
    assert "image_url" not in str(snapshot["durable_request_messages"])


def test_second_turn_appendix_carries_pixels_and_durable_stays_text(
    runner: CreateAgentCeoFrontDoorRunner, tmp_path: Path
) -> None:
    path = _png(tmp_path)
    session = SimpleNamespace(
        _frontdoor_image_ledger=[
            {
                "path": str(path),
                "display_name": "a.png",
                "mime_type": "image/png",
                "sha256": "",
                "source": "upload",
                "added_turn": "t1",
                "retired_reason": "",
            }
        ],
        _frontdoor_image_anchor=None,
        _frontdoor_image_last_shrink_reason="",
        _frontdoor_token_compression_applied_turn=False,
    )
    state = {
        "user_input": {"metadata": {"_transcript_turn_id": "t2"}},
        "frontdoor_history_shrink_reason": "",
    }
    messages = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "第一轮"},
        {"role": "assistant", "content": "答"},
        {"role": "user", "content": "第二轮"},
    ]
    live, durable, debug = runner._apply_image_retention_to_live_request(
        request_messages=messages,
        payloads=[],
        state=state,
        session=session,
        model_refs=["vision"],
    )
    assert debug["live_images"] == 1
    assert any(
        isinstance(block, dict) and block.get("type") == "image_url"
        for item in live
        if isinstance(item.get("content"), list)
        for block in item["content"]
    )
    assert "image_url" not in str(durable)
    assert live[0]["role"] == "system"
    assert live[-1]["content"] == "第二轮"
