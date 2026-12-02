"""图片本地准入的唯一判据：上传、content_open、外部附件与拼图道共用。

失败不抛错——返回原因码，由调用方降级成"绝对路径 + 原因 + 下一步"文本，
单张图的问题不中断整轮（契约见 docs/architecture/tool-and-skill-system.md）。
字节与像素超限先做确定性归一化（同一文件 + 同一参数 ⇒ 同一字节），
归一化只作用于请求投影，原文件不动；参数是固定常量，不随模型能力位漂移，
否则同一张图在不同跳产生不同字节会打断 prompt 缓存前缀。
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_SIDE_PX = 2000
DEFAULT_MAX_TOTAL_PIXELS = 4_194_304
DEFAULT_MIN_SIDE_PX = 16

_FORMAT_MIME = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "GIF": "image/gif",
    "WEBP": "image/webp",
}
_MIME_FORMAT = {mime: fmt for fmt, mime in _FORMAT_MIME.items()}
_JPEG_QUALITY_LADDER = (85, 70, 55, 40, 30)

REASON_TEXTS = {
    "missing": "文件不存在或不可读",
    "decode_failed": "文件损坏或不是有效图像",
    "unsupported_format": "格式不受支持（仅支持 png/jpeg/gif/webp）",
    "mime_mismatch": "文件实际格式与声明类型不一致且不受支持",
    "too_small": f"分辨率过低（单边低于 {DEFAULT_MIN_SIDE_PX}px）",
    "side_too_long": f"单边超过 {DEFAULT_MAX_SIDE_PX}px 上限且无法缩放",
    "pixels_too_many": "总像素超过 4MP 上限且无法缩放",
    "bytes_too_large": "超过 5 MiB 且无法压缩到上限以内",
    "digest_mismatch": "文件内容与记录不一致",
}


@dataclass(frozen=True)
class ImageAdmissionResult:
    ok: bool
    path: str
    display_name: str
    reason_code: str = ""
    mime_type: str = ""
    width: int = 0
    height: int = 0
    size_bytes: int = 0
    sha256: str = ""
    payload: bytes | None = None
    payload_mime_type: str = ""
    scaled: bool = False
    checks_degraded: bool = False

    @property
    def reason_text(self) -> str:
        return REASON_TEXTS.get(self.reason_code, self.reason_code or "未知原因")

    @property
    def effective_mime_type(self) -> str:
        return self.payload_mime_type or self.mime_type or "image/png"


_CACHE: dict[tuple[Any, ...], ImageAdmissionResult] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_LIMIT = 256


def _cache_key(path: Path, params: tuple[Any, ...]) -> tuple[Any, ...]:
    try:
        stat = path.stat()
        stamp = (int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        stamp = (0, 0)
    return (os.path.normcase(str(path)), *stamp, *params)


def _remember(key: tuple[Any, ...], result: ImageAdmissionResult) -> ImageAdmissionResult:
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_LIMIT:
            _CACHE.clear()
        _CACHE[key] = result
    return result


def clear_admission_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pillow() -> Any | None:
    try:
        from PIL import Image
    except Exception:
        return None
    return Image


def _flatten(image: Any, pil: Any) -> Any:
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        image = image.convert("RGBA")
        background = pil.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.split()[-1])
        return background
    return image.convert("RGB")


def _encode_jpeg(image: Any, *, quality: int) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality, optimize=True)
    return buffer.getvalue()


def _fit_pixels(image: Any, pil: Any, *, max_side_px: int, max_total_pixels: int) -> Any:
    width, height = image.size
    ratio = min(
        1.0,
        float(max_side_px) / float(max(width, 1)),
        float(max_side_px) / float(max(height, 1)),
        (float(max_total_pixels) / float(max(width * height, 1))) ** 0.5,
    )
    if ratio >= 1.0:
        return image
    return image.resize(
        (max(1, int(width * ratio)), max(1, int(height * ratio))),
        pil.LANCZOS,
    )


def compress_image_bytes_within_limit(path: Path, max_bytes: int) -> tuple[bytes, str] | None:
    """把图压到字节上限以内；压不进或 Pillow 不可用返回 None。"""
    pil = _pillow()
    if pil is None:
        return None
    try:
        with pil.open(path) as opened:
            opened.load()
            image = _flatten(opened, pil)
            for quality in _JPEG_QUALITY_LADDER:
                encoded = _encode_jpeg(image, quality=quality)
                if len(encoded) <= max_bytes:
                    return encoded, "image/jpeg"
            scaled = image
            for _ in range(8):
                width, height = scaled.size
                scaled = scaled.resize(
                    (max(1, int(width * 0.8)), max(1, int(height * 0.8))),
                    pil.LANCZOS,
                )
                encoded = _encode_jpeg(scaled, quality=60)
                if len(encoded) <= max_bytes:
                    return encoded, "image/jpeg"
    except Exception:
        return None
    return None


def _failure(
    path: Path,
    display_name: str,
    reason_code: str,
    *,
    mime_type: str = "",
    size_bytes: int = 0,
) -> ImageAdmissionResult:
    return ImageAdmissionResult(
        ok=False,
        path=str(path),
        display_name=display_name or path.name,
        reason_code=reason_code,
        mime_type=mime_type,
        size_bytes=size_bytes,
    )


def admit_image(
    path: str | Path,
    *,
    display_name: str = "",
    mime_type: str = "",
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_side_px: int = DEFAULT_MAX_SIDE_PX,
    max_total_pixels: int = DEFAULT_MAX_TOTAL_PIXELS,
    min_side_px: int = DEFAULT_MIN_SIDE_PX,
    expected_sha256: str = "",
) -> ImageAdmissionResult:
    """本地准入判据。结果按 (路径, mtime, size, 参数) 进程内缓存，避免每跳重复解码。"""
    resolved = Path(str(path or "")).expanduser()
    name = str(display_name or "").strip() or resolved.name
    declared_mime = str(mime_type or "").strip().lower()
    params = (
        int(max_bytes),
        int(max_side_px),
        int(max_total_pixels),
        int(min_side_px),
        str(expected_sha256 or "").strip().lower(),
        declared_mime,
        name,
    )
    key = _cache_key(resolved, params)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return cached

    if not resolved.is_file():
        return _remember(key, _failure(resolved, name, "missing", mime_type=declared_mime))
    try:
        size_bytes = int(resolved.stat().st_size)
    except OSError:
        return _remember(key, _failure(resolved, name, "missing", mime_type=declared_mime))

    if "svg" in declared_mime or resolved.suffix.lower() == ".svg":
        return _remember(
            key, _failure(resolved, name, "unsupported_format", mime_type=declared_mime, size_bytes=size_bytes)
        )

    pil = _pillow()
    if pil is None:
        # Pillow 缺失时无法解码/量像素：只保留存在性、格式名单与字节闸，其余判据跳过。
        fmt = _MIME_FORMAT.get(declared_mime)
        if declared_mime and fmt is None:
            return _remember(
                key,
                _failure(resolved, name, "unsupported_format", mime_type=declared_mime, size_bytes=size_bytes),
            )
        if size_bytes > max_bytes:
            return _remember(
                key, _failure(resolved, name, "bytes_too_large", mime_type=declared_mime, size_bytes=size_bytes)
            )
        return _remember(
            key,
            ImageAdmissionResult(
                ok=True,
                path=str(resolved),
                display_name=name,
                mime_type=declared_mime or "image/png",
                size_bytes=size_bytes,
                checks_degraded=True,
            ),
        )

    try:
        with pil.open(resolved) as opened:
            opened.load()
            actual_format = str(opened.format or "").upper()
            width, height = opened.size
            if actual_format not in _FORMAT_MIME:
                reason = "mime_mismatch" if declared_mime in _MIME_FORMAT else "unsupported_format"
                return _remember(
                    key, _failure(resolved, name, reason, mime_type=declared_mime, size_bytes=size_bytes)
                )
            if min(width, height) < min_side_px:
                return _remember(
                    key, _failure(resolved, name, "too_small", mime_type=declared_mime, size_bytes=size_bytes)
                )
            actual_mime = _FORMAT_MIME[actual_format]
            needs_pixel_fit = width > max_side_px or height > max_side_px or width * height > max_total_pixels
            needs_byte_fit = size_bytes > max_bytes
            if not needs_pixel_fit and not needs_byte_fit:
                sha = _sha256_of(resolved)
                if expected_sha256 and sha != str(expected_sha256).strip().lower():
                    return _remember(
                        key,
                        _failure(resolved, name, "digest_mismatch", mime_type=actual_mime, size_bytes=size_bytes),
                    )
                return _remember(
                    key,
                    ImageAdmissionResult(
                        ok=True,
                        path=str(resolved),
                        display_name=name,
                        mime_type=actual_mime,
                        width=width,
                        height=height,
                        size_bytes=size_bytes,
                        sha256=sha,
                    ),
                )
            image = _flatten(opened, pil)
            if needs_pixel_fit:
                image = _fit_pixels(
                    image, pil, max_side_px=max_side_px, max_total_pixels=max_total_pixels
                )
            fitted_width, fitted_height = image.size
            payload: bytes | None = None
            for quality in _JPEG_QUALITY_LADDER:
                encoded = _encode_jpeg(image, quality=quality)
                if len(encoded) <= max_bytes:
                    payload = encoded
                    break
            if payload is None:
                scaled = image
                for _ in range(8):
                    scaled = scaled.resize(
                        (max(1, int(scaled.size[0] * 0.8)), max(1, int(scaled.size[1] * 0.8))),
                        pil.LANCZOS,
                    )
                    encoded = _encode_jpeg(scaled, quality=60)
                    if len(encoded) <= max_bytes:
                        payload = encoded
                        fitted_width, fitted_height = scaled.size
                        break
            if payload is None:
                reason = "bytes_too_large"
                if needs_pixel_fit:
                    reason = "side_too_long" if max(fitted_width, fitted_height) > max_side_px else "pixels_too_many"
                return _remember(
                    key, _failure(resolved, name, reason, mime_type=actual_mime, size_bytes=size_bytes)
                )
            sha = _sha256_of(resolved)
            if expected_sha256 and sha != str(expected_sha256).strip().lower():
                return _remember(
                    key, _failure(resolved, name, "digest_mismatch", mime_type=actual_mime, size_bytes=size_bytes)
                )
            return _remember(
                key,
                ImageAdmissionResult(
                    ok=True,
                    path=str(resolved),
                    display_name=name,
                    mime_type=actual_mime,
                    width=fitted_width,
                    height=fitted_height,
                    size_bytes=size_bytes,
                    sha256=sha,
                    payload=payload,
                    payload_mime_type="image/jpeg",
                    scaled=True,
                ),
            )
    except Exception:
        return _remember(
            key, _failure(resolved, name, "decode_failed", mime_type=declared_mime, size_bytes=size_bytes)
        )


def image_data_url(result: ImageAdmissionResult) -> str:
    """准入通过后的 data URL；归一化过就用归一化字节，否则读原文件。"""
    if result.payload is not None:
        encoded = base64.b64encode(result.payload).decode("ascii")
        return f"data:{result.effective_mime_type};base64,{encoded}"
    data = Path(result.path).expanduser().read_bytes()
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{result.effective_mime_type};base64,{encoded}"


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_SIDE_PX",
    "DEFAULT_MAX_TOTAL_PIXELS",
    "DEFAULT_MIN_SIDE_PX",
    "REASON_TEXTS",
    "ImageAdmissionResult",
    "admit_image",
    "clear_admission_cache",
    "compress_image_bytes_within_limit",
    "image_data_url",
]
