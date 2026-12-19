"""Tests for the CEO media middle layer (thumbnail staging + signed original viewer)."""

from __future__ import annotations

import hashlib
import random
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from g3ku.runtime.api import ceo_media


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(ceo_media.router, prefix="/api")
    return TestClient(app)


def _write_noisy_png(path: Path, *, size=(1600, 1200), seed=7) -> None:
    from PIL import Image

    rnd = random.Random(seed)
    width, height = size
    img = Image.new("RGB", (width, height))
    img.putdata(
        [(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(width * height)]
    )
    img.save(path)


def _viewer_token(url: str) -> str:
    return url.split("token=", 1)[1]


def test_rewrite_stages_thumbnail_and_viewer_url(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "media" / "big.png"
    source.parent.mkdir()
    _write_noisy_png(source)
    note = tmp_path / "note.txt"
    note.write_text("hello", encoding="utf-8")

    content = (
        f"![big pic]({source})\n\n"
        f"[report]({note})\n\n"
        "[ext](https://example.com/x.png)\n\n"
        f"![missing]({tmp_path / 'nope.png'})"
    )
    rewritten = ceo_media.rewrite_assistant_media_content("sess_a", content)

    image_match = re.search(r'!\[big pic\]\(([^")]+) "([^"]+)"\)', rewritten)
    assert image_match, rewritten
    thumb = Path(image_match.group(1))
    viewer = image_match.group(2)
    assert thumb.exists()
    assert "inline_media" in str(thumb)
    assert thumb.stat().st_size <= ceo_media.THUMBNAIL_MAX_BYTES
    assert viewer.startswith(ceo_media.VIEWER_ROUTE + "?token=")

    link_match = re.search(r"\[report\]\(([^)]+)\)", rewritten)
    assert link_match and link_match.group(1).startswith(ceo_media.VIEWER_ROUTE + "?token=")
    assert "[ext](https://example.com/x.png)" in rewritten
    assert f"![missing]({tmp_path / 'nope.png'})" in rewritten


def test_thumbnail_idempotent_and_invalidated_on_change(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "photo.png"
    _write_noisy_png(source, size=(800, 600), seed=3)
    content = f"![p]({source})"

    first = ceo_media.rewrite_assistant_media_content("sess_b", content)
    second = ceo_media.rewrite_assistant_media_content("sess_b", content)
    first_thumb = re.search(r'!\[p\]\(([^")]+)', first).group(1)
    assert first_thumb in second

    _write_noisy_png(source, size=(800, 600), seed=4)
    third = ceo_media.rewrite_assistant_media_content("sess_b", content)
    third_thumb = re.search(r'!\[p\]\(([^")]+)', third).group(1)
    assert third_thumb != first_thumb


def test_existing_thumbnail_render_does_not_mkdir(monkeypatch, tmp_path):
    """读路径只查缩略图是否存在：717 行快照行里 439 次 `ensure_dir` 全是多余系统调用。"""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "photo.png"
    _write_noisy_png(source, size=(320, 240), seed=11)
    content = f"![p]({source})"

    first = ceo_media.rewrite_assistant_media_content("sess_render", content)
    thumb = Path(re.search(r'!\[p\]\(([^")]+)', first).group(1))
    assert thumb.exists()
    digest_before = hashlib.sha256(thumb.read_bytes()).hexdigest()

    mkdir_calls: list[str] = []
    real_mkdir = Path.mkdir

    def counting_mkdir(self, *args, **kwargs):
        mkdir_calls.append(str(self))
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", counting_mkdir)
    second = ceo_media.rewrite_assistant_media_content("sess_render", content)

    assert mkdir_calls == []
    second_thumb = Path(re.search(r'!\[p\]\(([^")]+)', second).group(1))
    assert second_thumb == thumb
    assert hashlib.sha256(second_thumb.read_bytes()).hexdigest() == digest_before


def test_first_thumbnail_render_still_creates_the_directory(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "fresh.png"
    _write_noisy_png(source, size=(320, 240), seed=12)

    mkdir_calls: list[str] = []
    real_mkdir = Path.mkdir

    def counting_mkdir(self, *args, **kwargs):
        mkdir_calls.append(str(self))
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", counting_mkdir)
    rewritten = ceo_media.rewrite_assistant_media_content("sess_first", f"![p]({source})")

    thumb = Path(re.search(r'!\[p\]\(([^")]+)', rewritten).group(1))
    assert thumb.exists()
    assert any("inline_media" in call for call in mkdir_calls), mkdir_calls


def test_path_resolution_is_memoized_across_reprojections(monkeypatch, tmp_path):
    """同一路径只解析一次：整份投影每行都解析，重投影不该再付这笔系统调用。"""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "shared.png"
    _write_noisy_png(source, size=(320, 240), seed=21)
    content = f"![p]({source})\n\n![again]({source})"

    ceo_media._resolve_absolute_path.cache_clear()
    resolve_calls: list[str] = []
    real_resolve = Path.resolve

    def counting_resolve(self, *args, **kwargs):
        resolve_calls.append(str(self))
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counting_resolve)
    ceo_media.rewrite_assistant_media_content("sess_memo", content)
    first_pass = len(resolve_calls)
    assert first_pass >= 1
    # 同一行里两次引用同一份文件也只解析一次（缓存落在绝对路径字符串上）。
    assert resolve_calls.count(str(source)) == 1

    ceo_media.rewrite_assistant_media_content("sess_memo", content)
    assert len(resolve_calls) == first_pass


def test_path_resolution_failure_is_not_memoized(monkeypatch, tmp_path):
    """解析失败不落缓存：一次瞬时 I/O 故障不能让这张图永久消失。"""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "flaky.png"
    _write_noisy_png(source, size=(64, 64), seed=22)

    ceo_media._resolve_absolute_path.cache_clear()
    real_resolve = Path.resolve
    failures = {"left": 1}

    def flaky_resolve(self, *args, **kwargs):
        if failures["left"] > 0:
            failures["left"] -= 1
            raise OSError("transient")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)
    path, reason = ceo_media._resolve_local_source_detail(str(source))
    assert path is None
    assert reason == ceo_media.MEDIA_REF_UNRESOLVED

    path_after, reason_after = ceo_media._resolve_local_source_detail(str(source))
    assert reason_after == ""
    assert path_after == real_resolve(source)


def test_rewrite_still_drops_the_image_after_the_source_is_deleted(monkeypatch, tmp_path):
    """解析缓存不接管存在性判断：源文件删掉后重投影必须退化成原样文本。"""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "gone.png"
    _write_noisy_png(source, size=(64, 64), seed=23)
    content = f"![p]({source})"

    first = ceo_media.rewrite_assistant_media_content("sess_gone", content)
    assert first != content

    source.unlink()
    second = ceo_media.rewrite_assistant_media_content("sess_gone", content)
    assert second == content


def test_original_endpoint_inline_attachment_and_tamper(monkeypatch, tmp_path, client):
    monkeypatch.chdir(tmp_path)
    image = tmp_path / "pic.png"
    _write_noisy_png(image, size=(64, 64), seed=1)
    svg = tmp_path / "evil.svg"
    svg.write_text("<svg xmlns='http://www.w3.org/2000/svg'></svg>", encoding="utf-8")

    good = client.get(
        "/api/ceo/media/original",
        params={"token": _viewer_token(ceo_media.original_view_url(image))},
    )
    assert good.status_code == 200
    assert "inline" in good.headers.get("content-disposition", "")
    assert good.content == image.read_bytes()

    risky = client.get(
        "/api/ceo/media/original",
        params={"token": _viewer_token(ceo_media.original_view_url(svg))},
    )
    assert risky.status_code == 200
    assert "attachment" in risky.headers.get("content-disposition", "")

    token = _viewer_token(ceo_media.original_view_url(image))
    tampered = token[:-4] + ("0000" if not token.endswith("0000") else "1111")
    assert client.get("/api/ceo/media/original", params={"token": tampered}).status_code == 403


def test_original_endpoint_404_after_delete(monkeypatch, tmp_path, client):
    monkeypatch.chdir(tmp_path)
    image = tmp_path / "gone.png"
    _write_noisy_png(image, size=(64, 64), seed=2)
    token = _viewer_token(ceo_media.original_view_url(image))
    image.unlink()
    assert client.get("/api/ceo/media/original", params={"token": token}).status_code == 404


def test_original_endpoint_info_reading(monkeypatch, tmp_path, client):
    from datetime import datetime

    monkeypatch.chdir(tmp_path)
    image = tmp_path / "pic.png"
    _write_noisy_png(image, size=(32, 32), seed=3)
    token = _viewer_token(ceo_media.original_view_url(image))

    info = client.get("/api/ceo/media/original", params={"token": token, "info": 1})
    assert info.status_code == 200
    payload = info.json()
    assert payload["ok"] is True
    assert payload["name"] == "pic.png"
    assert payload["size"] == image.stat().st_size
    assert isinstance(payload["reveal"], bool)
    # 查看器标题行直接显示这个时间戳，必须是可解析的本地时间。
    datetime.fromisoformat(payload["created_at"])


def test_original_endpoint_reveal_uses_the_validated_path(monkeypatch, tmp_path, client):
    monkeypatch.chdir(tmp_path)
    image = tmp_path / "pic.png"
    _write_noisy_png(image, size=(32, 32), seed=4)
    token = _viewer_token(ceo_media.original_view_url(image))

    spawned = []

    class FakePopen:
        def __init__(self, args, **kwargs):
            spawned.append(args)

    monkeypatch.setattr(ceo_media.subprocess, "Popen", FakePopen)
    response = client.get("/api/ceo/media/original", params={"token": token, "reveal": 1})
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert spawned, "reveal 未调用系统文件管理器"
    assert str(image) in str(spawned[0])


def test_audio_files_are_served_inline_for_playback(monkeypatch, tmp_path, client):
    monkeypatch.chdir(tmp_path)
    clip = tmp_path / "voice.m4a"
    clip.write_bytes(b"\x00\x00\x00\x18ftypM4A ")
    token = _viewer_token(ceo_media.original_view_url(clip))

    response = client.get("/api/ceo/media/original", params={"token": token})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("audio/")
    assert "inline" in response.headers.get("content-disposition", "")

    # 视频同理按 inline 供，播放器才拿得到流。
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    video_token = _viewer_token(ceo_media.original_view_url(video))
    video_response = client.get("/api/ceo/media/original", params={"token": video_token})
    assert video_response.headers["content-type"].startswith("video/")
    assert "inline" in video_response.headers.get("content-disposition", "")


def test_extract_attachments_removes_local_references_from_the_body(monkeypatch, tmp_path):
    """被提取成附件的引用整段从正文消失：文件本体由附件送达，卡片上就带名字，
    正文再留一行标签等于在气泡底下印一串文件名。"""
    monkeypatch.chdir(tmp_path)
    doc = tmp_path / "report.docx"
    doc.write_bytes(b"doc-bytes")
    chart = tmp_path / "chart.png"
    chart.write_bytes(b"\x89PNG fake")

    content = f"已完成：[日报]({doc}) 和 ![]({chart}) 另见 [外部](https://example.com/a.png)"
    text, attachments = ceo_media.extract_local_media_attachments(
        content, allowed_roots=(tmp_path,)
    )

    assert "日报" not in text
    assert "chart.png" not in text and "report.docx" not in text
    assert f"({doc})" not in text and f"({chart})" not in text
    # 非本地的引用照旧原样留着（它不成为附件，由签名改写兜底）。
    assert "[外部](https://example.com/a.png)" in text
    assert text.startswith("已完成：") and text.endswith("另见 [外部](https://example.com/a.png)")
    by_name = {item["name"]: item for item in attachments}
    assert set(by_name) == {"report.docx", "chart.png"}
    assert by_name["report.docx"]["mime_type"].endswith("wordprocessingml.document")
    assert by_name["report.docx"]["size"] == len(b"doc-bytes")
    # kind 是渠道桥决定"发图片还是发文件"的唯一依据
    assert by_name["report.docx"]["kind"] == "file"
    assert by_name["chart.png"]["kind"] == "image"
    for item in attachments:
        assert item["url"].startswith(ceo_media.VIEWER_ROUTE + "?token=")


def test_extract_attachments_records_the_reference_form_on_the_descriptor(monkeypatch, tmp_path):
    """`![...]` 与 `[...](path)` 是模型唯一写下「放成媒体气泡」还是「把文件给我」的地方，
    提取时按形态打在描述符上：渠道桥据此分档，`kind` 只有 image/file 两值担不起这个区分。"""
    monkeypatch.chdir(tmp_path)
    voice = tmp_path / "晚安.mp3"
    voice.write_bytes(b"ID3\x04fake-mp3")

    inline_text, inline_atts = ceo_media.extract_local_media_attachments(
        f"![晚安]({voice})", allowed_roots=(tmp_path,)
    )
    file_text, file_atts = ceo_media.extract_local_media_attachments(
        f"[晚安]({voice})", allowed_roots=(tmp_path,)
    )

    assert inline_text == "" and file_text == ""
    assert inline_atts[0]["inline_media"] is True
    # 链接形态不带这个键（缺省即 False），同一份文件两次引用不会都成为附件。
    assert "inline_media" not in file_atts[0]
    assert file_atts[0]["name"] == "晚安.mp3"


def test_extract_attachments_leaves_no_blank_line_where_the_reference_stood(monkeypatch, tmp_path):
    """引用独占一行时摘掉不能留下空行；写在句中时左边那枚空格跟着一起吞。"""
    monkeypatch.chdir(tmp_path)
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG fake")

    own_line, atts = ceo_media.extract_local_media_attachments(
        f"好了，给你：\n\n![结果]({shot})", allowed_roots=(tmp_path,)
    )
    mid_line, _ = ceo_media.extract_local_media_attachments(
        f"看图 ![结果]({shot}) 清楚吗", allowed_roots=(tmp_path,)
    )

    assert own_line == "好了，给你："
    # 吞掉的是引用左边那枚空格，右边那枚留下，句中读起来仍是一个空格。
    assert mid_line == "看图 清楚吗"
    assert len(atts) == 1


def test_extract_attachments_skips_missing_and_dedupes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    doc = tmp_path / "a.txt"
    doc.write_text("x", encoding="utf-8")

    content = f"[一]({doc}) [二]({doc}) [缺]({tmp_path / 'nope.txt'})"
    text, attachments = ceo_media.extract_local_media_attachments(
        content, allowed_roots=(tmp_path,)
    )

    assert len(attachments) == 1
    # 重复引用与不存在的文件保留原样（由签名改写兜底）
    assert f"[二]({doc})" in text and f"[缺]({tmp_path / 'nope.txt'})" in text


def test_extract_attachments_has_no_per_reply_count_cap(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    parts = []
    for index in range(7):
        file = tmp_path / f"f{index}.txt"
        file.write_text(str(index), encoding="utf-8")
        parts.append(f"[f{index}]({file})")

    text, attachments = ceo_media.extract_local_media_attachments(
        " ".join(parts), allowed_roots=(tmp_path,)
    )

    assert len(attachments) == 7
    assert not any(f"[f{index}](" in text for index in range(7))


def test_extract_attachments_rejects_paths_outside_allowed_roots(monkeypatch, tmp_path):
    """渠道白名单：越界路径既不转附件，也不能在签名改写里变成可下载链接。"""
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    allowed = workspace / "ok.png"
    allowed.write_bytes(b"\x89PNG fake")
    outside = tmp_path / "secret.txt"
    outside.write_text("token", encoding="utf-8")

    content = f"![]({allowed}) [泄露]({outside})"
    text, attachments = ceo_media.extract_local_media_attachments(
        content, allowed_roots=(workspace,)
    )

    assert [item["name"] for item in attachments] == ["ok.png"]
    assert f"[泄露]({outside})" in text

    signed = ceo_media.rewrite_media_links_signed(text, allowed_roots=(workspace,))
    assert ceo_media.VIEWER_ROUTE not in signed
    assert str(outside) in signed


def test_extract_attachments_accepts_file_url_form_of_an_audio_target(monkeypatch, tmp_path):
    """`file:///` 形态的本地引用要能被抽成附件：模型抄一条本地文件链接时给的就是这个形状，
    以前它死在 scheme 守卫上，于是渠道收到的是原样的 markdown 文本而不是文件消息。
    带空格的路径以 %20 抵达，也要一起解开。"""
    monkeypatch.chdir(tmp_path)
    voice = tmp_path / "voice note.mp3"
    voice.write_bytes(b"ID3\x04fake-mp3")
    target = "file:///" + voice.as_posix().replace(" ", "%20")

    text, attachments = ceo_media.extract_local_media_attachments(
        f"![早间问候]({target})", allowed_roots=(tmp_path,)
    )

    assert len(attachments) == 1
    assert attachments[0]["name"] == "voice note.mp3"
    assert attachments[0]["mime_type"].startswith("audio/")
    # 标记整段从正文摘掉，投递由附件承担（正文一个字都不留）。
    assert text == ""
    assert "file:///" not in text and "早间问候" not in text


def test_extract_attachments_accepts_paths_with_spaces(tmp_path):
    """Windows 路径带空格是常态；空格不能把 markdown 目标截断，否则整条引用退化成文件名。"""
    workspace = tmp_path / "Negi Data"
    workspace.mkdir()
    gif = workspace / "from assistant.gif"
    gif.write_bytes(b"GIF89a-fake-animated")

    text, attachments = ceo_media.extract_local_media_attachments(
        f"![问候]({gif})", allowed_roots=(workspace,)
    )
    assert text == ""
    assert [item["name"] for item in attachments] == ["from assistant.gif"]

    # 合法写法里的尖括号包目标，以及签名标题槽，都不能被当成路径的一部分。
    text, attachments = ceo_media.extract_local_media_attachments(
        f'![问候](<{gif}> "{ceo_media.VIEWER_ROUTE}?token=x")',
        allowed_roots=(workspace,),
    )
    assert text == ""
    assert [item["name"] for item in attachments] == ["from assistant.gif"]


def test_extract_attachments_still_rejects_file_url_outside_allowed_roots(monkeypatch, tmp_path):
    """归一化只换形态，不放宽闸门：`file:///` 指到工作区外仍然既不转附件也不发链接。"""
    monkeypatch.chdir(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "secret.mp3"
    outside.write_bytes(b"ID3\x04fake-mp3")

    text, attachments = ceo_media.extract_local_media_attachments(
        f"![外](file:///{outside.as_posix()})", allowed_roots=(workspace,)
    )

    assert attachments == []
    assert "file:///" in text

    signed = ceo_media.rewrite_media_links_signed(text, allowed_roots=(workspace,))
    assert ceo_media.VIEWER_ROUTE not in signed
    # 越界的 file:// 引用原样留着：既不变成附件，也不变成可下载链接。
    assert "file:///" in signed


def test_channel_attachment_roots_cover_the_data_root_output():
    """`{data}/output/` 是模型侧正式交付物的默认落点：数据根与安装目录分叉时
    必须有一支根覆盖它，否则回复里引用自己的交付图会被整条判越界。"""
    from g3ku.deployment.data_root import data_work_path

    delivery_root = data_work_path("output").resolve()
    roots = ceo_media.channel_attachment_roots()
    assert any(delivery_root.is_relative_to(root) for root in roots)


def test_channel_attachment_roots_cover_the_data_root_temp():
    """`{data}/temp/` 是 exec 的默认 cwd 与裸文件名落点：截图/中间产物在那里
    同样要能发出去。"""
    from g3ku.deployment.data_root import data_work_path

    temp_root = data_work_path("temp").resolve()
    roots = ceo_media.channel_attachment_roots()
    assert any(temp_root.is_relative_to(root) for root in roots)


def test_data_root_temp_media_is_extracted_for_channels():
    from g3ku.deployment.data_root import data_work_path

    shot = data_work_path("temp") / "ceo" / "web_ceo-abc" / "shot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG fake")

    text, attachments = ceo_media.extract_local_media_attachments(
        f"![]({shot})", allowed_roots=ceo_media.channel_attachment_roots()
    )

    assert text == ""
    assert [item["name"] for item in attachments] == ["shot.png"]


def test_extract_attachments_reports_unsent_local_references(tmp_path):
    """发不出去的引用要带原因回执：文件不存在的、落在允许目录之外的各一行；
    http 链接不是本地引用，不算失败。"""
    from g3ku.deployment.data_root import data_work_path

    ok = data_work_path("output") / "ok.png"
    ok.parent.mkdir(parents=True, exist_ok=True)
    ok.write_bytes(b"\x89PNG fake")
    missing = data_work_path("output") / "gone.png"
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"\x89PNG fake")

    failures: list[dict[str, str]] = []
    text, attachments = ceo_media.extract_local_media_attachments(
        f"![ok]({ok})\n![gone]({missing})\n![secret]({outside})\n"
        "![web](https://example.com/x.png)",
        allowed_roots=ceo_media.channel_attachment_roots(),
        failures=failures,
    )

    assert [item["name"] for item in attachments] == ["ok.png"]
    assert failures == [
        {"key": str(missing), "reason": ceo_media.MEDIA_REF_MISSING},
        {"key": str(outside), "reason": ceo_media.MEDIA_REF_OUTSIDE_ROOTS},
    ]
    assert str(missing) in text and str(outside) in text


def test_data_root_output_media_is_extracted_for_channels():
    from g3ku.deployment.data_root import data_work_path

    shot = data_work_path("output") / "shot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG fake")

    text, attachments = ceo_media.extract_local_media_attachments(
        f"![]({shot})", allowed_roots=ceo_media.channel_attachment_roots()
    )

    assert text == ""
    assert [item["name"] for item in attachments] == ["shot.png"]
    assert attachments[0]["kind"] == "image"


def test_channel_attachment_roots_keep_the_rest_of_the_data_root_closed():
    from g3ku.deployment.data_root import data_root

    transcript = data_root() / "sessions" / "s.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("{}\n", encoding="utf-8")

    text, attachments = ceo_media.extract_local_media_attachments(
        f"[泄露]({transcript})", allowed_roots=ceo_media.channel_attachment_roots()
    )

    assert attachments == []
    assert str(transcript) in text


def test_channel_attachment_roots_include_the_session_workspace(monkeypatch, tmp_path):
    from g3ku.runtime.frontdoor import session_workspace as session_workspace_module

    session_dir = tmp_path / "session-workspace"
    monkeypatch.setattr(
        session_workspace_module,
        "ceo_session_workspace_dir",
        lambda session_key, create=False: str(session_dir),
    )
    roots = ceo_media.channel_attachment_roots("ext:qq-official:qq:group:g1")
    assert ceo_media.workspace_path() in roots
    assert session_dir.resolve() in roots


def test_session_workspace_media_is_extracted_for_its_own_channel(monkeypatch, tmp_path):
    """会话工作目录里的表情包必须能作为附件发出；QQ 只显示文件名就是丢在这一步。"""
    from g3ku.runtime.frontdoor import session_workspace as session_workspace_module

    session_dir = tmp_path / "session-workspace"
    session_dir.mkdir()
    gif = session_dir / "wave.gif"
    gif.write_bytes(b"GIF89a-fake-animated")
    monkeypatch.setattr(
        session_workspace_module,
        "ceo_session_workspace_dir",
        lambda session_key, create=False: str(session_dir),
    )
    text = f"![wave]({gif})"
    cleaned, attachments = ceo_media.extract_local_media_attachments(
        text, allowed_roots=ceo_media.channel_attachment_roots("ext:qq-official:qq:group:g1")
    )
    assert cleaned == ""
    assert len(attachments) == 1
    assert attachments[0]["name"] == "wave.gif"
    assert attachments[0]["kind"] == "image"
    assert attachments[0]["inline_media"] is True
    # 没有会话键时不带会话工作目录这一支，该目录里的文件仍不放行。
    _, denied = ceo_media.extract_local_media_attachments(
        text, allowed_roots=ceo_media.channel_attachment_roots()
    )
    assert denied == []


def test_animated_media_keeps_bytes_and_uses_a_local_src(monkeypatch, tmp_path):
    """gif/webp 不被压成静态 JPEG；src 必须是本地副本（前端只渲染本地 src）。"""
    monkeypatch.chdir(tmp_path)
    payload = b"GIF89a-fake-animated"
    gif = tmp_path / "wave.gif"
    gif.write_bytes(payload)

    rewritten = ceo_media.rewrite_assistant_media_content("sess_anim", f"![a]({gif})")

    match = re.search(r'!\[a\]\(([^)"]+)\s+"([^"]+)"\)', rewritten)
    assert match, rewritten
    staged, viewer = Path(match.group(1)), match.group(2)
    assert staged.exists() and staged.suffix == ".gif"
    # 原样副本：没有被 _build_thumbnail 转成首帧 JPEG
    assert staged.read_bytes() == payload
    assert viewer.startswith(ceo_media.VIEWER_ROUTE + "?token=")


def test_webp_is_classified_as_an_image_descriptor(tmp_path):
    """`.webp` 在部分 Windows 上没有 mimetypes 映射（实测 guess_type → (None, None)）；
    落到 application/octet-stream 会让渠道桥把它当文件发出去（实盘 005.webp 走了
    file_type=4）。栅格后缀必须由本模块的映射兜住。"""
    sticker = tmp_path / "005.webp"
    sticker.write_bytes(b"RIFF\x00\x00\x00\x00WEBPVP8 ")

    descriptor = ceo_media.build_attachment_descriptor(sticker)

    assert descriptor["mime_type"] == "image/webp"
    assert descriptor["kind"] == "image"


def test_bare_relative_path_in_body_becomes_a_viewer_link(monkeypatch, tmp_path):
    """正文里裸写的产物路径（`output/x.md` / output/x.md）要能点开。

    模型经常不写 markdown 链接，只把路径打在正文里；这些引用以前在气泡里只是
    一段灰字，用户看得到却打不开。行内代码那一份连反引号一起换成 chip。
    """
    monkeypatch.chdir(tmp_path)
    plan = tmp_path / "output" / "ceo_zombie_tool_fix_plan.md"
    plan.parent.mkdir()
    plan.write_text("# plan", encoding="utf-8")

    rewritten = ceo_media.rewrite_assistant_media_content(
        "sess_bare",
        "计划见 output/ceo_zombie_tool_fix_plan.md 与 `output/ceo_zombie_tool_fix_plan.md`。",
    )

    links = re.findall(r"\[([^\]]+)\]\(([^)]+)\)", rewritten)
    assert [label for label, _ in links] == [
        "output/ceo_zombie_tool_fix_plan.md",
        "output/ceo_zombie_tool_fix_plan.md",
    ]
    assert all(url.startswith(ceo_media.VIEWER_ROUTE + "?token=") for _, url in links)
    assert "`output/ceo_zombie_tool_fix_plan.md`" not in rewritten


def test_bare_path_rewrite_only_touches_existing_files(monkeypatch, tmp_path):
    """路径不存在就原样留着；围栏代码块里的路径是示例，网页 URL 也不是本地引用。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "real.md").write_text("ok", encoding="utf-8")

    content = (
        "看 output/real.md 与 output/missing.md。\n\n"
        "```\noutput/real.md\n```\n\n"
        "网页 https://example.com/a/output/real.md 不动。"
    )
    rewritten = ceo_media.rewrite_assistant_media_content("sess_bare2", content)

    assert rewritten.count("[output/real.md](") == 1
    assert "output/missing.md" in rewritten
    assert "```\noutput/real.md\n```" in rewritten
    assert "https://example.com/a/output/real.md" in rewritten


def test_bare_path_scan_does_not_eat_existing_links(monkeypatch, tmp_path):
    """已经改写成签名链接的那一条不该被裸路径那一遍再啃一口。"""
    monkeypatch.chdir(tmp_path)
    note = tmp_path / "output" / "note.md"
    note.parent.mkdir()
    note.write_text("hi", encoding="utf-8")

    rewritten = ceo_media.rewrite_assistant_media_content(
        "sess_bare3", "[报告](output/note.md)"
    )

    assert rewritten.count("](") == 1
    assert re.search(
        r"^\[报告\]\(/api/ceo/media/original\?token=[^)]+\)$", rewritten
    ), rewritten




def test_extract_attachments_accepts_balanced_brackets_in_the_label(tmp_path):
    """标签里嵌成对方括号（`![[分类] 文件名.md](路径)`）是合法 CommonMark link text，
    也要能提取成附件并从正文整段摘掉。"""
    doc = tmp_path / "interview_prep_python_八股_20261217.md"
    doc.write_text("# 八股", encoding="utf-8")
    content = f"答案集：\n\n![[Python 八股答案集] {doc.name}]({doc})\n\n22,320 B。"

    text, attachments = ceo_media.extract_local_media_attachments(
        content, allowed_roots=(tmp_path,)
    )

    assert [item["name"] for item in attachments] == [doc.name]
    assert attachments[0]["inline_media"] is True
    assert "Python 八股答案集" not in text and doc.name not in text
    assert text == "答案集：\n\n22,320 B。"

    rewritten = ceo_media.rewrite_media_links_signed(
        f"![[Python 八股答案集] {doc.name}]({doc})", allowed_roots=(tmp_path,)
    )
    assert rewritten.startswith("![[Python 八股答案集]")
    assert ceo_media.VIEWER_ROUTE in rewritten


def test_rewrite_assistant_media_content_accepts_balanced_brackets_in_the_label(tmp_path):
    doc = tmp_path / "report.md"
    doc.write_text("# report", encoding="utf-8")
    rewritten = ceo_media.rewrite_assistant_media_content(
        "sess_nested", f"![[周报] {doc.name}]({doc})"
    )

    assert rewritten.startswith(f'![[周报] {doc.name}]({doc.name} "')
    assert ceo_media.VIEWER_ROUTE in rewritten


def test_extract_attachments_reports_malformed_local_markdown_reference(tmp_path):
    """语法坏到解析器认不出时也要带原因回执，下一轮才能提醒模型改写；合法但
    不存在的引用仍按 file not found 记，不能被重复记成语毛病。"""
    doc = tmp_path / "report.md"
    doc.write_text("ok", encoding="utf-8")
    malformed = f"![报告]({doc}"
    failures: list[dict[str, str]] = []
    text, attachments = ceo_media.extract_local_media_attachments(
        malformed, allowed_roots=(tmp_path,), failures=failures
    )

    assert attachments == []
    assert text == malformed
    assert failures == [{"key": malformed, "reason": ceo_media.MEDIA_REF_MALFORMED}]

    failures = []
    ceo_media.extract_local_media_attachments(
        f"![缺]({tmp_path / 'gone.md'})", allowed_roots=(tmp_path,), failures=failures
    )
    assert failures == [
        {"key": str(tmp_path / "gone.md"), "reason": ceo_media.MEDIA_REF_MISSING}
    ]


def _make_code_region_tree(tmp_path: Path) -> None:
    for rel in (
        "g3ku/resources/description_limits.py",
        "g3ku/resources/registry.py",
        "skills/skill-creator/scripts/validate.py",
        "output/note.md",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")


def test_code_regions_never_receive_injected_viewer_urls(monkeypatch, tmp_path):
    """前端把代码段整体转义成 <code>：注入进去的签名 URL 会连同里面的绝对路径一起
    以字面文本摊在气泡里（会话 web:ceo-0907d7122739 实案）。行内代码里带行号或命令
    前缀的路径、双反引号段、以及写在反引号里的 markdown 引用都不得被改写。"""
    monkeypatch.chdir(tmp_path)
    _make_code_region_tree(tmp_path)

    content = (
        "上限见 `g3ku/resources/description_limits.py:28`；"
        "跑 `python skills/skill-creator/scripts/validate.py`；"
        "格式 `` `id` | name | description ``；"
        "引用 `![图](output/note.md)`。"
    )
    rewritten = ceo_media.rewrite_assistant_media_content("sess_code", content)

    assert ceo_media.VIEWER_ROUTE not in rewritten
    assert rewritten == content


def test_minted_viewer_urls_never_land_in_a_code_region(monkeypatch, tmp_path):
    """不变式：改写后，任何本次铸造的签名 URL 都不得落在前端会当代码渲染的区间里。"""
    monkeypatch.chdir(tmp_path)
    _make_code_region_tree(tmp_path)
    weird = tmp_path / "we`ird.md"
    weird.write_text("x", encoding="utf-8")

    cases = [
        "见 output/note.md 与 `output/note.md:12`。",
        "`` `id` | name `` 后接 output/note.md",
        "未闭合围栏 ```\noutput/note.md",
        "落单反引号 ` 与 output/note.md",
        "![al`t](output/note.md)",
        f"![怪名]({weird})",
        "见 g3ku/resources/registry.py 与 `g3ku/resources/registry.py:147`。",
    ]
    url_re = re.compile(re.escape(ceo_media.VIEWER_ROUTE) + r"\?token=[A-Za-z0-9._-]+")

    for index, case in enumerate(cases):
        rewritten = ceo_media.rewrite_assistant_media_content(f"sess_inv_{index}", case)
        for start, end in ceo_media.code_region_ranges(rewritten):
            for url in url_re.findall(rewritten[start:end]):
                assert url in case, (case, rewritten)


def test_guard_detects_a_minted_url_inside_a_code_region():
    minted = ceo_media.VIEWER_ROUTE + "?token=body.signature"

    assert ceo_media._minted_viewer_url_inside_code("原文", f"见 `{minted}`") is True
    # 原文里本来就有的 URL 不是这一发铸造的，不算注入。
    assert ceo_media._minted_viewer_url_inside_code(f"见 `{minted}`", f"见 `{minted}`") is False


def test_rewrite_falls_back_to_the_raw_text_when_the_guard_trips(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _make_code_region_tree(tmp_path)
    monkeypatch.setattr(ceo_media, "_minted_viewer_url_inside_code", lambda *_: True)

    content = "见 output/note.md。"
    assert ceo_media.rewrite_assistant_media_content("sess_guard", content) == content
