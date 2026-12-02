"""图片本地准入判据与失败降级的契约测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from g3ku.content.tool import ContentTool
from g3ku.runtime import image_admission
from g3ku.runtime.frontdoor.message_builder import CeoMessageBuilder
from g3ku.runtime.image_capability import build_image_invalid_text


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    image_admission.clear_admission_cache()


def _write_png(path: Path, size: tuple[int, int], color: tuple[int, int, int] = (10, 120, 200)) -> Path:
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def test_valid_png_admits_without_normalization(tmp_path: Path) -> None:
    path = _write_png(tmp_path / "ok.png", (64, 48))
    result = image_admission.admit_image(path)
    assert result.ok is True
    assert result.reason_code == ""
    assert result.mime_type == "image/png"
    assert (result.width, result.height) == (64, 48)
    assert result.payload is None
    assert result.scaled is False
    assert len(result.sha256) == 64
    assert image_admission.image_data_url(result).startswith("data:image/png;base64,")


def test_missing_file_reports_missing(tmp_path: Path) -> None:
    result = image_admission.admit_image(tmp_path / "nope.png")
    assert result.ok is False
    assert result.reason_code == "missing"


def test_corrupt_image_reports_decode_failed(tmp_path: Path) -> None:
    path = tmp_path / "broken.jpg"
    path.write_bytes(b"\xff\xd8\xff\xe0this-is-not-a-jpeg")
    result = image_admission.admit_image(path, mime_type="image/jpeg")
    assert result.ok is False
    assert result.reason_code == "decode_failed"


def test_svg_is_rejected_even_though_mime_starts_with_image(tmp_path: Path) -> None:
    path = tmp_path / "vector.svg"
    path.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")
    result = image_admission.admit_image(path, mime_type="image/svg+xml")
    assert result.ok is False
    assert result.reason_code == "unsupported_format"


def test_tiny_image_reports_too_small(tmp_path: Path) -> None:
    path = _write_png(tmp_path / "tiny.png", (14, 10))
    result = image_admission.admit_image(path)
    assert result.ok is False
    assert result.reason_code == "too_small"


def test_tall_screenshot_is_scaled_instead_of_rejected(tmp_path: Path) -> None:
    path = _write_png(tmp_path / "tall.png", (390, 2475))
    result = image_admission.admit_image(path)
    assert result.ok is True
    assert result.scaled is True
    assert max(result.width, result.height) <= image_admission.DEFAULT_MAX_SIDE_PX
    assert result.width * result.height <= image_admission.DEFAULT_MAX_TOTAL_PIXELS
    assert result.payload is not None
    assert result.payload_mime_type == "image/jpeg"


def test_normalization_is_byte_identical_across_calls(tmp_path: Path) -> None:
    path = _write_png(tmp_path / "tall.png", (390, 2475))
    first = image_admission.admit_image(path)
    image_admission.clear_admission_cache()
    second = image_admission.admit_image(path)
    assert first.payload == second.payload
    assert image_admission.image_data_url(first) == image_admission.image_data_url(second)


def test_byte_limit_compresses_and_uncompressible_fails(tmp_path: Path) -> None:
    path = _write_png(tmp_path / "noise.png", (400, 400))
    noisy = Image.effect_noise((400, 400), 64).convert("RGB")
    noisy.save(path, format="PNG")
    fitted = image_admission.admit_image(path, max_bytes=20_000)
    assert fitted.ok is True
    assert fitted.payload is not None
    assert len(fitted.payload) <= 20_000
    impossible = image_admission.admit_image(path, max_bytes=16)
    assert impossible.ok is False
    assert impossible.reason_code == "bytes_too_large"


def test_digest_mismatch_is_rejected(tmp_path: Path) -> None:
    path = _write_png(tmp_path / "ok.png", (32, 32))
    result = image_admission.admit_image(path, expected_sha256="0" * 64)
    assert result.ok is False
    assert result.reason_code == "digest_mismatch"


def test_result_is_cached_per_file_state(tmp_path: Path) -> None:
    path = _write_png(tmp_path / "ok.png", (32, 32))
    first = image_admission.admit_image(path)
    second = image_admission.admit_image(path)
    assert first is second


def test_invalid_text_carries_path_and_reason(tmp_path: Path) -> None:
    path = tmp_path / "broken.png"
    path.write_bytes(b"nope")
    result = image_admission.admit_image(path)
    text = build_image_invalid_text(path=result.path, reason_text=result.reason_text)
    assert str(path) in text
    assert result.reason_text in text
    assert "请检查该文件是否存在" in text
    assert "重新提供" in text


def test_reopen_list_drops_invalid_image_targets(tmp_path: Path) -> None:
    good = _write_png(tmp_path / "good.png", (40, 40))
    bad = tmp_path / "bad.svg"
    bad.write_text("<svg/>", encoding="utf-8")
    items = [
        {"name": "good.png", "kind": "image", "path": str(good), "mime_type": "image/png"},
        {"name": "bad.svg", "kind": "image", "path": str(bad), "mime_type": "image/svg+xml"},
        {"name": "note.txt", "kind": "file", "path": str(tmp_path / "note.txt")},
    ]
    (tmp_path / "note.txt").write_text("hi", encoding="utf-8")
    kept = CeoMessageBuilder._drop_consumed_attachment_reopen_targets(items)
    assert [item["name"] for item in kept] == ["good.png", "note.txt"]


class _FakeContentStore:
    def __init__(self, descriptor: dict[str, str]) -> None:
        self._descriptor = descriptor

    def open_target_descriptor(self, *, ref: str | None, path: str | None, view: str) -> dict[str, str]:
        return dict(self._descriptor)

    @staticmethod
    def is_image_mime_type(mime_type: str | None) -> bool:
        return str(mime_type or "").startswith("image/")


def test_content_open_returns_path_and_reason_for_bad_image(tmp_path: Path) -> None:
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"\xff\xd8not-a-jpeg")
    tool = ContentTool(
        workspace=tmp_path,
        content_store=_FakeContentStore(
            {"path": str(bad), "mime_type": "image/jpeg", "display_name": "bad.jpg"}
        ),
    )
    payload = tool._open_image_target_payload(
        target=str(bad),
        runtime={"image_multimodal_enabled": True, "image_model_display_name": "vision"},
        path=str(bad),
    )
    assert payload is not None
    assert payload["ok"] is False
    assert payload["invalid_reason"] == "decode_failed"
    assert str(bad) in payload["error"]
    assert "文件损坏" in payload["error"]


def test_content_open_still_rejects_non_multimodal_before_admission(tmp_path: Path) -> None:
    good = _write_png(tmp_path / "good.png", (40, 40))
    tool = ContentTool(
        workspace=tmp_path,
        content_store=_FakeContentStore(
            {"path": str(good), "mime_type": "image/png", "display_name": "good.png"}
        ),
    )
    payload = tool._open_image_target_payload(
        target=str(good),
        runtime={"image_multimodal_enabled": False, "image_model_display_name": "text-only"},
        path=str(good),
    )
    assert payload is not None
    assert payload["ok"] is False
    assert "text-only" in payload["error"]
    assert "invalid_reason" not in payload
