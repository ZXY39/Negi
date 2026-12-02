"""图片保留台账、退休策略与附录注入的契约测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from g3ku.runtime import image_admission, image_retention


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    image_admission.clear_admission_cache()


def _png(path: Path, size: tuple[int, int] = (40, 40)) -> Path:
    Image.new("RGB", size, (10, 120, 200)).save(path, format="PNG")
    return path


def _entry(path: str, *, source: str = "content_open", turn: str = "t1", sha: str = "") -> dict[str, Any]:
    return {
        "path": path,
        "display_name": Path(path).name,
        "mime_type": "image/png",
        "sha256": sha,
        "source": source,
        "added_turn": turn,
        "retired_reason": "",
    }


def _ok_admit(path: str, **kwargs: Any) -> image_admission.ImageAdmissionResult:
    return image_admission.ImageAdmissionResult(
        ok=True,
        path=path,
        display_name=Path(path).name,
        mime_type="image/png",
        width=40,
        height=40,
        size_bytes=1000,
        sha256="a" * 64,
    )


def test_record_dedupes_by_digest_and_path() -> None:
    ledger, added, dupes = image_retention.record_occurrences(
        [],
        [{"path": "D:/a.png", "sha256": "x" * 64}, {"path": "D:/a.png", "sha256": "x" * 64}],
        turn_id="t1",
        source="content_open",
    )
    assert added == 1
    assert len(ledger) == 1
    ledger2, added2, dupes2 = image_retention.record_occurrences(
        ledger, [{"path": "D:/a.png", "sha256": "x" * 64}], turn_id="t2", source="content_open"
    )
    assert added2 == 0
    assert len(dupes2) == 1
    assert len(ledger2) == 1


def test_reopen_after_retirement_is_a_new_occurrence_at_the_end() -> None:
    ledger = [_entry("D:/a.png"), _entry("D:/b.png")]
    ledger[0]["retired_reason"] = "budget"
    updated, added, dupes = image_retention.record_occurrences(
        ledger, [{"path": "D:/a.png"}], turn_id="t9", source="content_open"
    )
    assert added == 1
    assert not dupes
    assert updated[-1]["path"] == "D:/a.png"
    assert updated[-1]["retired_reason"] == ""
    assert updated[-1]["added_turn"] == "t9"


def test_compaction_retires_every_live_entry() -> None:
    ledger = [_entry("D:/a.png"), _entry("D:/b.png", source="upload")]
    updated, decisions = image_retention.retire(ledger, compaction=True, admit=_ok_admit)
    assert all(entry["retired_reason"] == "compaction" for entry in updated)
    assert len(decisions) == 2


def test_invalid_image_retires_with_reason_code() -> None:
    def _bad(path: str, **kwargs: Any) -> image_admission.ImageAdmissionResult:
        return image_admission.ImageAdmissionResult(
            ok=False, path=path, display_name="a.png", reason_code="decode_failed"
        )

    updated, decisions = image_retention.retire([_entry("D:/a.png")], admit=_bad)
    assert updated[0]["retired_reason"] == "decode_failed"
    assert decisions[0].reason == "decode_failed"


def test_hard_count_limit_retires_tool_images_before_user_images() -> None:
    ledger = [
        _entry("D:/user.png", source="upload", turn="t1"),
        _entry("D:/tool1.png", turn="t2"),
        _entry("D:/tool2.png", turn="t3"),
    ]
    updated, decisions = image_retention.retire(ledger, max_count=2, admit=_ok_admit)
    retired = [entry["path"] for entry in updated if entry["retired_reason"]]
    assert retired == ["D:/tool1.png"]
    assert decisions[0].reason == "hard_limit"


def test_soft_budget_retires_to_target_and_spares_current_turn() -> None:
    ledger = [
        _entry("D:/old.png", turn="t1"),
        _entry("D:/current.png", turn="t9"),
    ]
    updated, decisions = image_retention.retire(
        ledger,
        current_turn="t9",
        context_window_tokens=1000,
        token_ratio=0.05,
        target_ratio=0.025,
        admit=_ok_admit,
    )
    retired = {entry["path"]: entry["retired_reason"] for entry in updated if entry["retired_reason"]}
    assert retired == {"D:/old.png": "budget"}


def test_appendix_carries_handle_and_image_for_live_entries(tmp_path: Path) -> None:
    path = _png(tmp_path / "a.png")
    ledger, _, _ = image_retention.record_occurrences(
        [], [{"path": str(path), "mime_type": "image/png"}], turn_id="t1", source="content_open"
    )
    blocks = image_retention.build_appendix_blocks(ledger)
    assert blocks[0]["text"] == image_retention.CARRIER_TEXT
    assert any(block.get("type") == "image_url" for block in blocks)
    assert any(str(path) in str(block.get("text") or "") for block in blocks)


def test_appendix_renders_retired_placeholder_three_parts(tmp_path: Path) -> None:
    path = _png(tmp_path / "a.png")
    ledger = [_entry(str(path))]
    ledger[0]["retired_reason"] = "budget"
    blocks = image_retention.build_appendix_blocks(ledger)
    text = "\n".join(str(block.get("text") or "") for block in blocks)
    assert "[图片已退休]" in text
    assert str(path) in text
    assert "不要凭记忆断言其内容" in text
    assert "content_open" in text
    assert not any(block.get("type") == "image_url" for block in blocks)


def test_inject_keeps_anchor_and_replaces_in_place() -> None:
    messages = [{"role": "user", "content": "u1"}, {"role": "assistant", "content": "a1"}]
    blocks = [{"type": "text", "text": "x"}]
    injected, anchor = image_retention.inject_appendix(messages, blocks, anchor=None)
    assert anchor == 1
    assert image_retention.is_appendix_message(injected[1])
    assert injected[-1]["content"] == "a1"
    grown = [*injected, {"role": "user", "content": "u2"}]
    again, anchor2 = image_retention.inject_appendix(grown, blocks, anchor=anchor)
    assert anchor2 == anchor
    assert image_retention.is_appendix_message(again[anchor])
    assert again[-1]["content"] == "u2"
    cleared, cleared_anchor = image_retention.inject_appendix(again, [], anchor=anchor)
    assert not any(image_retention.is_appendix_message(item) for item in cleared)
    assert cleared_anchor is None


def test_appendix_never_displaces_leading_system() -> None:
    messages = [{"role": "system", "content": "S"}]
    injected, anchor = image_retention.inject_appendix(
        messages, [{"type": "text", "text": "x"}], anchor=0
    )
    assert injected[0]["role"] == "system"
    assert anchor == 1


def test_retired_entries_never_revive_on_their_own() -> None:
    ledger = [_entry("D:/a.png")]
    updated, _ = image_retention.retire(ledger, compaction=True, admit=_ok_admit)
    again, decisions = image_retention.retire(updated, admit=_ok_admit)
    assert again[0]["retired_reason"] == "compaction"
    assert decisions == []
