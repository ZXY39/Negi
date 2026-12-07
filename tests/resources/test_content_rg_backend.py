"""content_search 的 ripgrep 流式后端：口径对齐、回退矩阵与安装器依赖无关性。

契约（见 docs/FIX_PLAN_content-search-ripgrep.md）：
- 不超过阈值的文本目标走整读实现，行为逐字节不变；
- 超过阈值的文本目标在 rg 可用且预检同形时走流式搜索，payload 与整读实现一致；
- rg 缺失 / 预检不适用 / 超时 / 正则方言不支持 → 回退整读实现（>8 MiB 仍报原错误）；
- 超过流式上限（默认 256 MiB）报新的定向错误。

本文件里所有 rg 依赖用例都在缺失 rg 的机器上跳过；回退用例不依赖 rg。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from g3ku.content import ContentNavigationService, rg_backend
from g3ku.content.navigation import (
    CONTENT_READ_SIZE_LIMIT_BYTES,
    RG_STREAM_SIZE_LIMIT_HINT,
    ResolvedTarget,
)

RG_BINARY = rg_backend.resolve_rg_binary()
requires_rg = pytest.mark.skipif(not RG_BINARY, reason="ripgrep is not installed on this host")

PAD_LINE = ("x" * 90 + "\n") * 15000  # ~1.3 MiB：单个目标即超过默认 1 MiB 阈值


@dataclass
class _FakeArtifact:
    artifact_id: str
    path: str
    kind: str = "tool_result:test"
    title: str = "test artifact"
    mime_type: str = "text/plain"
    size_bytes: int = 0
    content_encoding: str = ""


def _lookup(*artifacts: _FakeArtifact):
    table = {item.artifact_id: item for item in artifacts}
    return lambda artifact_id: table.get(artifact_id)


def _service(tmp_path: Path, *, threshold: int = 0, max_bytes: int | None = None, lookup=None):
    kwargs: dict[str, object] = {
        "workspace": tmp_path,
        "allowed_dir": tmp_path,
        "rg_threshold_bytes": threshold,
    }
    if max_bytes is not None:
        kwargs["rg_max_bytes"] = max_bytes
    if lookup is not None:
        kwargs["artifact_lookup"] = lookup
    return ContentNavigationService(**kwargs)


def _python_service(tmp_path: Path, *, lookup=None):
    return _service(tmp_path, threshold=10**9, lookup=lookup)


def _write(tmp_path: Path, name: str, body: str, *, newline: str = "\n") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8", newline=newline)
    return path


def _assert_parity(tmp_path: Path, path: Path, query: str, *, limit: int = 5, before: int = 2, after: int = 2) -> dict:
    python_result = _python_service(tmp_path).search(
        path=str(path), query=query, limit=limit, before=before, after=after
    )
    rg_result = _service(tmp_path).search(
        path=str(path), query=query, limit=limit, before=before, after=after
    )
    assert rg_result == python_result
    return rg_result


# ---------------------------------------------------------------------------
# 口径对齐（需要 rg）
# ---------------------------------------------------------------------------


@requires_rg
def test_streaming_parity_plain_text_and_missing_trailing_newline(tmp_path: Path) -> None:
    path = _write(tmp_path, "plain.txt", "alpha\nneedle one\nomega needle two")

    result = _assert_parity(tmp_path, path, "needle")

    assert result["count"] == 2
    assert result["hits"][0]["line"] == 2
    assert result["line_count"] == 3


@requires_rg
def test_streaming_parity_crlf_and_window(tmp_path: Path) -> None:
    body = "one\r\ntwo needle\r\nthree\r\nfour needle\r\nfive\r\n" + PAD_LINE
    path = _write(tmp_path, "crlf.txt", body, newline="")

    result = _assert_parity(tmp_path, path, "needle", before=1, after=1)

    assert result["count"] == 2
    assert "1: one" in result["hits"][0]["preview"]
    assert "3: three" in result["hits"][0]["preview"]


@requires_rg
def test_streaming_parity_lookahead_uses_pcre2(tmp_path: Path) -> None:
    path = _write(tmp_path, "look.txt", "foo1\nfoobar\nneedle\n" + PAD_LINE)

    result = _assert_parity(tmp_path, path, r"foo(?=\d)")

    assert result["count"] == 1


@requires_rg
def test_streaming_parity_invalid_regex_literalizes(tmp_path: Path) -> None:
    path = _write(tmp_path, "invalid.txt", "a[b needle\nplain\n" + PAD_LINE)

    result = _assert_parity(tmp_path, path, "a[")

    assert result["count"] == 1


@requires_rg
def test_streaming_parity_nul_and_case_fold_risk_fall_back(tmp_path: Path) -> None:
    nul = chr(0)
    dotless = chr(0x131)

    nul_path = _write(tmp_path, "nul.txt", "a" + nul + "b needle\nplain\n" + PAD_LINE)
    assert _assert_parity(tmp_path, nul_path, "a" + nul + "b")["count"] == 1

    turkish_path = _write(tmp_path, "tr.txt", dotless + "stanbul needle\n" + PAD_LINE)
    assert _assert_parity(tmp_path, turkish_path, "I")["count"] == 1


@requires_rg
def test_streaming_parity_refine_and_empty_hits(tmp_path: Path) -> None:
    path = _write(tmp_path, "many.txt", ("needle line\n") * 30 + PAD_LINE)

    refined = _assert_parity(tmp_path, path, "needle", limit=5)
    assert refined["requires_refine"] is True
    assert refined["hits"] == []

    missing = _assert_parity(tmp_path, path, "zzz_absent_token")
    assert missing["count"] == 0
    assert missing["requires_refine"] is False


@requires_rg
def test_streaming_parity_preview_truncation(tmp_path: Path) -> None:
    long_line = "needle " + "y" * 3000
    path = _write(tmp_path, "long.txt", long_line + "\n" + PAD_LINE)

    result = _assert_parity(tmp_path, path, "needle", limit=1)

    assert result["hits"][0]["preview"].endswith("…")


@requires_rg
def test_target_beyond_read_limit_is_searchable(tmp_path: Path) -> None:
    path = tmp_path / "huge.txt"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for _ in range(600_000):
            handle.write("0123456789 abcdefghij\n")
        handle.write("the MAGIC_NEEDLE line\n")
    assert path.stat().st_size > CONTENT_READ_SIZE_LIMIT_BYTES

    streamed = _service(tmp_path).search(path=str(path), query="MAGIC_NEEDLE", limit=5)

    assert streamed["ok"] is True
    assert streamed["count"] == 1
    assert streamed["hits"][0]["line"] == 600_001
    assert streamed["line_count"] == 600_001
    with pytest.raises(ValueError, match="navigation read limit"):
        _python_service(tmp_path).search(path=str(path), query="MAGIC_NEEDLE", limit=5)


@requires_rg
def test_open_still_enforces_whole_read_limit(tmp_path: Path) -> None:
    path = tmp_path / "huge_open.txt"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("line\n" * 2_000_000)

    with pytest.raises(ValueError, match="navigation read limit"):
        _service(tmp_path).open(path=str(path))


@requires_rg
def test_artifact_ref_streams_and_matches_python(tmp_path: Path) -> None:
    target = _write(tmp_path, "artifact-body.txt", "one\nneedle artifact\n" + PAD_LINE)
    artifact = _FakeArtifact("artifact:cafe01", str(target), size_bytes=target.stat().st_size)
    lookup = _lookup(artifact)

    streamed = _service(tmp_path, lookup=lookup).search(ref="artifact:cafe01", query="needle", limit=5)
    expected = _python_service(tmp_path, lookup=lookup).search(ref="artifact:cafe01", query="needle", limit=5)

    assert streamed == expected
    assert streamed["source_kind"] == "tool_result:test"
    assert streamed["display_name"] == "test artifact"


@requires_rg
def test_large_binary_target_keeps_byte_level_search(tmp_path: Path) -> None:
    payload = b"%PDF-1.4\n" + bytes(range(256)) * 6000  # ~1.5 MiB：超过阈值但不可作文本
    path = tmp_path / "big.pdf"
    path.write_bytes(payload)

    streamed = _service(tmp_path).search(path=str(path), query="%PDF", limit=5)
    expected = _python_service(tmp_path).search(path=str(path), query="%PDF", limit=5)

    assert streamed == expected
    assert streamed["binary"] is True
    assert streamed["byte_level"] is True
    assert streamed["hits"][0]["byte_offset"] == 0


@requires_rg
def test_canonical_wrapper_streams_the_resolved_target(tmp_path: Path) -> None:
    target = _write(tmp_path, "wrapped-body.txt", "needle in body\n" + PAD_LINE)
    wrapper_body = '{"type": "content_ref", "ref": "artifact:beef02"}'
    wrapper_path = _write(tmp_path, "wrapper.json", wrapper_body)
    lookup = _lookup(
        _FakeArtifact("artifact:beef02", str(wrapper_path), size_bytes=wrapper_path.stat().st_size),
        _FakeArtifact("artifact:beef03", str(target), kind="tool_result:exec", size_bytes=target.stat().st_size),
    )
    # wrapper 指向的是 03；用 ref 文本里的 id 打成真实指向
    wrapper_path.write_text('{"type": "content_ref", "ref": "artifact:beef03"}', encoding="utf-8")

    streamed = _service(tmp_path, lookup=lookup).search(ref="artifact:beef02", query="needle", limit=5)
    expected = _python_service(tmp_path, lookup=lookup).search(ref="artifact:beef02", query="needle", limit=5)

    assert streamed == expected
    assert streamed["ref"] == "artifact:beef03"
    assert streamed["wrapper_ref"] == "artifact:beef02"
    assert streamed["wrapper_depth"] == 1


# ---------------------------------------------------------------------------
# 回退矩阵（不依赖 rg）
# ---------------------------------------------------------------------------


def test_threshold_gate_never_spawns_rg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _explode(**_: object) -> str | None:
        raise AssertionError("rg must not be resolved under the threshold")

    monkeypatch.setattr(rg_backend, "resolve_rg_binary", _explode)
    path = _write(tmp_path, "small.txt", "needle\n" + PAD_LINE)

    result = _service(tmp_path, threshold=len(PAD_LINE.encode("utf-8")) + 1024).search(
        path=str(path), query="needle", limit=5
    )

    assert result["count"] == 1


def test_missing_rg_falls_back_to_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rg_backend, "resolve_rg_binary", lambda **_: None)
    path = _write(tmp_path, "big.txt", "needle\n" + PAD_LINE)

    fallback = _service(tmp_path).search(path=str(path), query="needle", limit=5)
    expected = _python_service(tmp_path).search(path=str(path), query="needle", limit=5)

    assert fallback == expected


def test_missing_rg_keeps_original_size_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rg_backend, "resolve_rg_binary", lambda **_: None)
    path = tmp_path / "oversized.txt"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("line\n" * 2_000_000)

    with pytest.raises(ValueError, match="navigation read limit"):
        _service(tmp_path).search(path=str(path), query="needle", limit=5)


def test_rg_failure_falls_back_to_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _unavailable(**kwargs: object) -> rg_backend.RgSearchResult:
        raise rg_backend.RgUnavailableError("boom")

    monkeypatch.setattr(rg_backend, "resolve_rg_binary", lambda **_: "rg")
    monkeypatch.setattr(rg_backend, "search_file", _unavailable)
    path = _write(tmp_path, "fallback.txt", "needle\n" + PAD_LINE)

    fallback = _service(tmp_path).search(path=str(path), query="needle", limit=5)
    expected = _python_service(tmp_path).search(path=str(path), query="needle", limit=5)

    assert fallback == expected


def test_stream_size_ceiling_raises_targeted_hint(tmp_path: Path) -> None:
    path = _write(tmp_path, "ceiling.txt", "needle\n" + PAD_LINE)

    with pytest.raises(ValueError) as excinfo:
        _service(tmp_path, max_bytes=1024).search(path=str(path), query="needle", limit=5)

    message = str(excinfo.value)
    assert RG_STREAM_SIZE_LIMIT_HINT.split("{")[0].strip() in message
    assert "streaming search limit" in message


def test_gzip_and_image_and_small_targets_are_not_streamed(tmp_path: Path) -> None:
    big = _write(tmp_path, "target.txt", "needle\n" + PAD_LINE)
    service = _service(tmp_path)

    def target(**overrides: object) -> ResolvedTarget:
        payload = dict(
            ref="path:target.txt",
            artifact_id="",
            uri=str(big),
            source_kind="file_path",
            display_name="target.txt",
            mime_type="text/plain",
            origin_ref="",
            invocation_text="",
            requested_ref="path:target.txt",
            resolved_ref="path:target.txt",
            wrapper_ref="",
            wrapper_depth=0,
            file_size_bytes=big.stat().st_size,
        )
        payload.update(overrides)
        return ResolvedTarget(**payload)

    assert service._streamable_target_size(target()) is not None
    assert service._streamable_target_size(target(is_gzip=True)) is None
    assert service._streamable_target_size(target(mime_type="image/png")) is None
    assert _service(tmp_path, threshold=10**9)._streamable_target_size(target()) is None


# ---------------------------------------------------------------------------
# 预检读数
# ---------------------------------------------------------------------------


def test_preflight_matches_read_text_accounting(tmp_path: Path) -> None:
    body = "a\r\nb\nc"  # 6 bytes；universal newlines 后 5 字符、3 行
    path = _write(tmp_path, "counts.txt", body, newline="")
    text = path.read_text(encoding="utf-8")

    profile = rg_backend.preflight_text(path)

    assert profile is not None
    assert profile.line_count == len(text.splitlines()) == 3
    assert profile.char_count == len(text) == 5
    assert profile.content_size_bytes == len(text.encode("utf-8")) == 5


def test_preflight_empty_file(tmp_path: Path) -> None:
    path = _write(tmp_path, "empty.txt", "")

    profile = rg_backend.preflight_text(path)

    assert profile is not None
    assert (profile.line_count, profile.char_count, profile.content_size_bytes) == (0, 0, 0)


def test_preflight_rejects_non_uniform_targets(tmp_path: Path) -> None:
    bare_cr = _write(tmp_path, "bare-cr.txt", "a\rb\n", newline="")
    bom = tmp_path / "bom.txt"
    bom.write_bytes(b"\xef\xbb\xbfhello\n")
    exotic = _write(tmp_path, "exotic.txt", "a\u2028b\n")
    binary = tmp_path / "binary.txt"
    binary.write_bytes(b"ok\n\xff\xfe\n")

    assert rg_backend.preflight_text(bare_cr) is None
    assert rg_backend.preflight_text(bom) is None
    assert rg_backend.preflight_text(exotic) is None
    assert rg_backend.preflight_text(binary) is None


# ---------------------------------------------------------------------------
# 定位口径：轻量解析与整读解析错误一致
# ---------------------------------------------------------------------------


def test_resolve_target_error_parity(tmp_path: Path) -> None:
    service = _python_service(tmp_path)
    missing_dir = tmp_path / "dir"
    missing_dir.mkdir()

    cases = [
        {"path": str(tmp_path / "nope.txt")},
        {"path": str(missing_dir)},
        {"ref": "artifact:dead01"},
        {"ref": "not-a-ref"},
    ]
    for kwargs in cases:
        with pytest.raises(Exception) as lightweight:
            service._resolve_target(**kwargs)
        with pytest.raises(Exception) as whole:
            service._resolve(**kwargs)
        assert str(lightweight.value) == str(whole.value)
        assert type(lightweight.value) is type(whole.value)


def test_resolve_target_cycle_and_depth_parity(tmp_path: Path) -> None:
    body = _write(tmp_path, "body.txt", "needle\n" + PAD_LINE)
    cycle_path = _write(tmp_path, "cycle.json", '{"type": "content_ref", "ref": "artifact:cycle01"}')
    depth_paths = []
    for index in range(12):
        pointer = f"artifact:depth{index + 1:02d}" if index < 11 else "artifact:body"
        depth_paths.append(
            _write(tmp_path, f"depth{index}.json", f'{{"type": "content_ref", "ref": "{pointer}"}}')
        )
    lookup = _lookup(
        _FakeArtifact("artifact:cycle01", str(cycle_path), size_bytes=cycle_path.stat().st_size),
        _FakeArtifact("artifact:body", str(body), size_bytes=body.stat().st_size),
        *[
            _FakeArtifact(f"artifact:depth{index:02d}", str(path), size_bytes=path.stat().st_size)
            for index, path in enumerate(depth_paths)
        ],
    )
    service = _python_service(tmp_path, lookup=lookup)

    for ref in ("artifact:cycle01", "artifact:depth00"):
        with pytest.raises(ValueError) as lightweight:
            service._resolve_target(ref=ref)
        with pytest.raises(ValueError) as whole:
            service._resolve(ref=ref)
        assert str(lightweight.value) == str(whole.value)


# ---------------------------------------------------------------------------
# 超时与方言边界
# ---------------------------------------------------------------------------


def test_hung_rg_times_out_as_unavailable(tmp_path: Path) -> None:
    target = _write(tmp_path, "timeout.txt", "needle\n")
    if sys.platform == "win32":
        fake = tmp_path / "fake_rg.bat"
        fake.write_text("@ping -n 10 127.0.0.1 >nul\r\n@exit /b 0\r\n", encoding="utf-8")
    else:
        fake = tmp_path / "fake_rg.sh"
        fake.write_text("#!/bin/sh\nsleep 10\n", encoding="utf-8")
        fake.chmod(0o755)

    with pytest.raises(rg_backend.RgUnavailableError):
        rg_backend.search_file(
            path=target,
            query="needle",
            limit=5,
            before=2,
            after=2,
            rg_binary=str(fake),
            timeout=0.3,
        )


def test_case_fold_risk_query_is_not_applicable(tmp_path: Path) -> None:
    target = _write(tmp_path, "risk.txt", "needle\n")

    with pytest.raises(rg_backend.RgNotApplicableError):
        rg_backend.search_file(
            path=target,
            query="I" + chr(0x131),
            limit=5,
            before=2,
            after=2,
            rg_binary=RG_BINARY or "rg",
        )
