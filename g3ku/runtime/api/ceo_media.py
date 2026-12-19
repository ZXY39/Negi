"""CEO web media middle layer.

Rewrites assistant markdown content at the snapshot egress so local file
references become servable: raster images get a compressed thumbnail staged
inside the session upload dir (an already-allowed serving root) plus a signed
"original view" URL in the title slot; other local files get their link href
replaced with the signed viewer URL. The viewer endpoint serves originals via
unguessable HMAC tokens so external callers cannot pick arbitrary paths.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import io
import json
import mimetypes
import re
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from loguru import logger

from g3ku.deployment.data_root import data_work_path
from g3ku.runtime.web_ceo_sessions import upload_dir_for_session, workspace_path
from g3ku.utils.helpers import safe_filename

router = APIRouter()

THUMBNAIL_MAX_BYTES = 100 * 1024
ORIGINAL_TOKEN_TTL_SECONDS = 24 * 60 * 60
VIEWER_ROUTE = "/api/ceo/media/original"

_TOKEN_SECRET = secrets.token_bytes(32)
_RASTER_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
# 动图不走缩略图：`_build_thumbnail` 只取首帧并把透明通道铺白，GIF/WebP 会被压成
# 一张静态 JPEG，网页端表情包就不动了。这两类直接引用签名原图。
_ANIMATED_RASTER_SUFFIXES = {".gif", ".webp"}
# `/ceo/media/original` 的 inline 判定原本只看 `text/*`，可 `.json` / `.yaml` / 代码这些
# Python 认成 application/* 的其实也是纯文本，进 iframe 只会变成一次下载。这一组在**这条
# 路由上**按 text/plain 供；`guess_media_mime` 本身不动——渠道文件消息的 MIME 另有用途。
_INLINE_TEXT_SUFFIXES = {
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".log",
    ".xml", ".rst", ".srt", ".vtt",
    ".py", ".sh", ".bash", ".bat", ".ps1", ".sql",
    ".c", ".h", ".cpp", ".hpp", ".rs", ".go", ".rb", ".php", ".lua", ".kt", ".swift",
}
_THUMB_LADDER = ((1280, 85), (1280, 70), (960, 70), (720, 60), (512, 50), (384, 45), (256, 40))
# 部分 Python 环境的 mimetypes 不含常见办公文档映射（如 .docx），渠道文件消息
# 的 mime 会影响平台侧展示，这里保底。
_KNOWN_DOCUMENT_MIME = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".zip": "application/zip",
    ".7z": "application/x-7z-compressed",
    ".rar": "application/vnd.rar",
    ".csv": "text/csv",
    ".md": "text/markdown",
}
# 音视频的 MIME 决定网页端能不能直接播：mimetypes 在 Windows 上读注册表，
# 同一后缀在不同机器上给出的值并不稳定（.m4a 可能落到 application/octet-stream，
# 媒体元素随后拒绝播放）。这一族以本表为准；`.opus` 按 audio/ogg 供（Chromium 认）。
_KNOWN_MEDIA_MIME = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".opus": "audio/ogg",
    ".weba": "audio/webm",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".m4v": "video/mp4",
    ".ogv": "video/ogg",
    ".mov": "video/quicktime",
}

# 目标里允许空格：Windows 路径几乎都带（实盘 `E:\Projects\Negi Data\...`），
# 旧写法把空格当目标结束符，整条引用连附件都提取不到，QQ 端只剩文件名。
# 标题仍在 `_TITLE_RE` 里按结尾的 ` "..."` 剥离，括号内不支持再嵌 `)`。
# 标签允许成对嵌套方括号（CommonMark link text 的写法）：模型常写成
# `![[分类] 文件名.md](路径)`，旧的 `[^\]]*` 在第一个 `]` 就截断、整条漏成裸文本。
# 这里按括号深度扫描，目标仍不支持再嵌 `)`。
class _MarkdownRefMatch:
    """``re.Match`` 的最小替身：``group(0/1/2)`` 对应整条、标签、目标。"""

    __slots__ = ("_whole", "_label", "_target", "start", "end")

    def __init__(self, whole: str, label: str, target: str, start: int, end: int) -> None:
        self._whole = whole
        self._label = label
        self._target = target
        self.start = start
        self.end = end

    def group(self, index: int = 0) -> str:
        if index == 0:
            return self._whole
        if index == 1:
            return self._label
        if index == 2:
            return self._target
        raise IndexError(index)


def _balanced_bracket_end(text: str, open_index: int) -> int | None:
    depth = 0
    index = open_index
    size = len(text)
    while index < size:
        char = text[index]
        if char == "\\" and index + 1 < size:
            index += 2
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


class _MarkdownRefPattern:
    """``re.Pattern.sub`` 形状的匹配器：``![alt](target)`` 或 ``[label](target)``。"""

    def __init__(self, *, image: bool, leading_space: bool = False) -> None:
        self._image = image
        self._leading_space = leading_space

    def iter_matches(self, text: str) -> Iterator[_MarkdownRefMatch]:
        source = str(text or "")
        if not source:
            return
        size = len(source)
        index = 0
        while index < size:
            if self._image:
                if source[index] != "!" or index + 1 >= size or source[index + 1] != "[":
                    index += 1
                    continue
                open_index = index + 1
            else:
                if source[index] != "[":
                    index += 1
                    continue
                open_index = index
            close_index = _balanced_bracket_end(source, open_index)
            if close_index is None:
                index += 1
                continue
            label = source[open_index + 1 : close_index]
            if not self._image and not label:
                index += 1
                continue
            if close_index + 1 >= size or source[close_index + 1] != "(":
                index += 1
                continue
            target_start = close_index + 2
            target_end = target_start
            while target_end < size and source[target_end] != ")":
                target_end += 1
            if target_end >= size or target_end == target_start:
                index += 1
                continue
            start = index
            if self._leading_space and start > 0 and source[start - 1] in " \t":
                start -= 1
            yield _MarkdownRefMatch(
                source[start : target_end + 1],
                label,
                source[target_start:target_end],
                start,
                target_end + 1,
            )
            index = target_end + 1

    def sub(self, repl: Callable[[_MarkdownRefMatch], str], text: str) -> str:
        source = str(text or "")
        if not source:
            return source
        pieces: list[str] = []
        cursor = 0
        for match in self.iter_matches(source):
            pieces.append(source[cursor:match.start])
            pieces.append(str(repl(match)))
            cursor = match.end
        pieces.append(source[cursor:])
        return "".join(pieces)


_MD_IMAGE_RE = _MarkdownRefPattern(image=True)
_MD_LINK_RE = _MarkdownRefPattern(image=False)
# 被提取成附件的引用要从正文里整段消失，左边那一枚水平空白跟着一起吞：模型常把引用
# 写在句中（"看图 ![](x.png)"），只摘标记会留下一枚孤空格。
_MD_IMAGE_REF_RESIDUE_RE = _MarkdownRefPattern(image=True, leading_space=True)
_MD_LINK_REF_RESIDUE_RE = _MarkdownRefPattern(image=False, leading_space=True)
_TRAILING_SPACES_RE = re.compile(r"[ \t]+\n")
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")
_TITLE_RE = re.compile(r'\s+"([^"]*)"$')
_PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00")

# 正文里原样写出来的产物引用：模型常直接写 `output/x.md`（行内代码）或
# output/x.md（裸文本），而不是 `[x](output/x.md)`。这类裸路径以前原样留在气泡里，
# 用户看得到名字却点不开。识别只认「至少带一级目录或盘符 + 带扩展名」的形状，
# 且只在解析出来的目标确实存在时改写：不存在的路径保持原文，普通词组与网页
# URL（`https://host/a/b.md` 的左侧被 `:`/`/` 挡住）都不会被误变成坏链接。
_BARE_FILE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_/.:\\-])"
    r"("
    r"(?:[A-Za-z]:[\\/])(?:[\w@~.%+\\-]+[\\/])*[\w@~.%+\\-]+\.[A-Za-z0-9]{1,10}"
    r"|(?:[\w@~.%+\\-]+[\\/])+[\w@~.%+\\-]+\.[A-Za-z0-9]{1,10}"
    r")"
    r"(?![A-Za-z0-9_/\\-])"
)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
# 围栏代码块里的路径是示例，不是引用：整块先收进占位符，避免被当成可点文件。
_FENCED_CODE_RE = re.compile(r"```.*?```", re.S)
_FENCE_OPEN_RE = re.compile(r"^```([\w-]+)?\s*$")


def _backtick_run_end(text: str, index: int) -> int:
    size = len(text)
    while index < size and text[index] == "`":
        index += 1
    return index


def commonmark_code_spans(text: str) -> list[tuple[int, int]]:
    """Code-span ranges (delimiters included) paired the way CommonMark pairs them.

    A run of N backticks closes at the next run of exactly N; runs of any other
    length in between stay literal, and a run without a partner is literal text.
    Spans never cross a newline: the frontend renders every code span on one
    line, so a pair that would swallow a line break stays plain backticks.
    """
    source = str(text or "")
    size = len(source)
    spans: list[tuple[int, int]] = []
    index = 0
    while index < size:
        if source[index] != "`":
            index += 1
            continue
        open_end = _backtick_run_end(source, index)
        width = open_end - index
        cursor = open_end
        close_start = -1
        while cursor < size and source[cursor] != "\n":
            if source[cursor] != "`":
                cursor += 1
                continue
            run_end = _backtick_run_end(source, cursor)
            if run_end - cursor == width:
                close_start = cursor
                break
            cursor = run_end
        if close_start < 0:
            index = open_end
            continue
        close_end = _backtick_run_end(source, close_start)
        spans.append((index, close_end))
        index = close_end
    return spans


def _fenced_block_ranges(text: str) -> list[tuple[int, int]]:
    """Fence ranges the way the frontend splits blocks, unclosed fences included."""
    source = str(text or "")
    lines = source.split("\n")
    offsets: list[int] = []
    offset = 0
    for line in lines:
        offsets.append(offset)
        offset += len(line) + 1
    ranges: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        if not _FENCE_OPEN_RE.match(lines[index]):
            index += 1
            continue
        start = offsets[index]
        cursor = index + 1
        while cursor < len(lines) and not lines[cursor].startswith("```"):
            cursor += 1
        end_line = cursor + 1 if cursor < len(lines) else len(lines)
        end = offsets[end_line] - 1 if end_line < len(lines) else len(source)
        ranges.append((start, end))
        index = end_line
    return ranges


def code_region_ranges(text: str) -> list[tuple[int, int]]:
    """Every region the frontend can render as code, merged and ordered.

    The union is deliberate: the frontend escapes a code region wholesale, so
    anything injected inside one is never parsed as markdown and shows up as
    literal text. Both pairings are covered because a browser may still be
    running the older single-backtick scanner.
    """
    source = str(text or "")
    ranges: list[tuple[int, int]] = []
    ranges.extend((match.start(), match.end()) for match in _FENCED_CODE_RE.finditer(source))
    ranges.extend(_fenced_block_ranges(source))
    ranges.extend((match.start(), match.end()) for match in _INLINE_CODE_RE.finditer(source))
    ranges.extend(commonmark_code_spans(source))
    ranges.sort()
    merged: list[tuple[int, int]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
            continue
        merged.append((start, end))
    return merged


def _minted_viewer_url_inside_code(original: str, rewritten: str) -> bool:
    """Whether a viewer URL this call minted ended up inside a code region.

    Tokens are minted per call, so a URL absent from ``original`` is ours. One
    landing in a code region would print the signed link — and the absolute path
    inside it — as text in the bubble.
    """
    for start, end in code_region_ranges(rewritten):
        segment = rewritten[start:end]
        for match in re.finditer(re.escape(VIEWER_ROUTE) + r"\?token=[A-Za-z0-9._-]+", segment):
            if match.group(0) not in original:
                return True
    return False


def _markdown_label(value: str) -> str:
    # 反引号会让前端先切出代码段，把整条链接连同签名 URL 一起转义成文本。
    return str(value or "").replace("`", "")


def _markdown_target_is_safe(value: str) -> bool:
    # 目标里出现 `)` / 换行 / 引号 / 反引号时，前端解析会断在中间，剩下的半截
    # 连同签名 URL 会以字面文本漏出来。
    return not any(char in str(value or "") for char in '`)\n"')

# 渠道车道把「语法像本地引用、这一发却没出去」的原因带回给模型：下一轮由
# `[RUNTIME_NOTICE]` 点名（台账见 `g3ku/runtime/skill_roster_notice.py`）。
MEDIA_REF_MISSING = "file not found"
MEDIA_REF_UNRESOLVED = "path could not be resolved"
MEDIA_REF_OUTSIDE_ROOTS = "outside the allowed directories"
MEDIA_REF_MALFORMED = "markdown reference could not be parsed"
# 残余引用扫描只认本地路径形状（盘符、file:// 或带目录和扩展名的相对路径），
# 普通方括号文字与网页链接不算"看起来像文件引用"。
_LOCAL_REF_HINT_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|file://|(?:[\w@~.%+-]+[\\/])+[\w@~.%+-]+\.[A-Za-z0-9]{1,10})"
)


def _valid_ref_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pattern in (_MD_IMAGE_RE, _MD_LINK_RE):
        spans.extend((match.start, match.end) for match in pattern.iter_matches(text))
    return spans


def _position_covered(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in spans)


def _malformed_media_refs(text: str) -> list[dict[str, str]]:
    """找出"像本地文件 markdown 引用、却没被解析器认领"的残余片段。

    只报带本地路径提示、且路径不在任何合法引用 span 里的候选：合法引用即使
    文件不存在或越界也有各自的原因，不能被重复记成语法错误。语法不成立时
    没有引用被提取，正文里剩余的那行原文就是回给模型的 key。
    """
    source = str(text or "")
    if not source:
        return []
    spans = _valid_ref_spans(source)
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    line_start = 0
    for line in source.split("\n"):
        hints = [
            match.start() + line_start for match in _LOCAL_REF_HINT_RE.finditer(line)
        ]
        if hints:

            def has_uncovered_hint(offset: int) -> bool:
                return any(
                    hint >= line_start + offset and not _position_covered(hint, spans)
                    for hint in hints
                )

            def note(snippet: str) -> None:
                key = " ".join(snippet.split())
                if key and key not in seen:
                    seen.add(key)
                    rows.append({"key": key, "reason": MEDIA_REF_MALFORMED})

            cursor = 0
            while True:
                bang = line.find("![", cursor)
                if bang < 0:
                    break
                if not _position_covered(line_start + bang, spans) and has_uncovered_hint(bang):
                    note(line[bang:])
                cursor = bang + 2

            cursor = 0
            while True:
                close_paren = line.find("](", cursor)
                if close_paren < 0:
                    break
                if not _position_covered(line_start + close_paren, spans) and has_uncovered_hint(
                    close_paren
                ):
                    bang_before = line.rfind("![", 0, close_paren)
                    if bang_before >= 0 and not _position_covered(line_start + bang_before, spans):
                        # 同一行里 `![` 规则已经把这条残缺图片引用记过一遍了。
                        cursor = close_paren + 2
                        continue
                    bracket = line.rfind("[", 0, close_paren)
                    start = bracket if bracket >= 0 else close_paren
                    if start > 0 and line[start - 1] == "!":
                        start -= 1
                    note(line[start:])
                cursor = close_paren + 2
        line_start += len(line) + 1
    return rows


def guess_media_mime(name: str) -> str:
    suffix = Path(str(name or "")).suffix.lower()
    if suffix in _KNOWN_DOCUMENT_MIME:
        return _KNOWN_DOCUMENT_MIME[suffix]
    if suffix in _KNOWN_MEDIA_MIME:
        return _KNOWN_MEDIA_MIME[suffix]
    # 部分 Windows 的 mimetypes 没有 `.webp` 映射（实测 guess_type → (None, None)），
    # 落到 application/octet-stream 会让渠道桥把表情包当文件发出去。栅格后缀以本表为准。
    if suffix in _RASTER_SUFFIXES:
        return "image/jpeg" if suffix in {".jpg", ".jpeg"} else f"image/{suffix.lstrip('.')}"
    return str(mimetypes.guess_type(str(name or ""))[0] or "application/octet-stream")


def is_raster_image(name: str) -> bool:
    return Path(str(name or "")).suffix.lower() in _RASTER_SUFFIXES


def channel_attachment_roots(session_key: str = "") -> tuple[Path, ...]:
    """Roots a channel-bound reply is allowed to reference.

    Channel replies leave the machine (QQ / OneBot), so a model-injected
    ``![](C:\\...)`` must not be able to hand out arbitrary local files. The
    workspace covers both agent output and ``<workspace>/.g3ku/external-uploads``
    (where inbound channel attachments land).

    Channel sessions also write into their own session workspace
    (``<data-root>/session-workspaces/<session>``, where stickers and copied
    media live). Without that root a reply referencing its own workspace file
    degraded to raw markdown: QQ rendered only the alt text, i.e. the file name.

    ``<data-root>/output/`` is where the model-facing path anchoring rule puts
    formal deliverables (``g3ku.utils.helpers.PATH_ANCHOR_RULE_TEXT``), and
    ``<data-root>/temp/`` is the default ``exec`` working directory plus the
    bare-filename anchor (``{data}/temp/ceo/<session>`` and
    ``{data}/temp/tasks/<task>``). A split data root therefore puts both outside
    the install workspace, and rejecting them costs the whole reference: the
    channel receives markdown text instead of the file. Only those two runtime
    work directories join the set — the task DB, logs and config bundles under
    the same data root stay closed. When the data root and the install directory
    coincide the workspace root already covers them.

    Web snapshots pass ``None`` instead: the operator is looking at their own
    machine, so restricting there would only break legitimate previews.
    """
    roots: list[Path] = [workspace_path()]
    for work_dir in (data_work_path("output"), data_work_path("temp")):
        candidate = Path(work_dir).resolve()
        if not candidate.is_relative_to(roots[0]):
            roots.append(candidate)
    normalized = str(session_key or "").strip()
    if normalized:
        try:
            # Lazy import: `g3ku.runtime.frontdoor` imports this package at load time.
            from g3ku.runtime.frontdoor.session_workspace import ceo_session_workspace_dir

            roots.append(Path(ceo_session_workspace_dir(normalized)).resolve())
        except Exception:  # noqa: BLE001 - a missing workspace must not drop the global root
            pass
    return tuple(dict.fromkeys(roots))


def _file_url_to_path(src: str) -> str:
    """``file:///C:/x/y.mp3`` → ``C:/x/y.mp3``; anything else comes back unchanged.

    Markdown authors emit ``file://`` for local files (it is what a browser gives
    you when you copy a local link), and that shape used to die in the scheme
    guard below, so the channel reply left with raw markdown text in it instead of
    a file message. Percent-escapes are undone because a path with spaces arrives
    as ``%20``. The allowed-roots gate still decides what may be sent.
    """
    if not src.lower().startswith("file://"):
        return src
    rest = src[len("file://"):]
    if rest.lower().startswith("localhost/"):
        rest = rest[len("localhost"):]
    rest = unquote(rest)
    if re.match(r"^/[A-Za-z]:[\\/]", rest):
        # Windows 的三斜杠形态：file:///C:/x 去掉前缀后是 /C:/x
        rest = rest[1:]
    if re.match(r"^[A-Za-z]:[\\/]", rest) or rest.startswith("/"):
        return rest
    return src


_RESOLVE_CACHE_MAX = 8192


@functools.lru_cache(maxsize=_RESOLVE_CACHE_MAX)
def _resolve_absolute_path(absolute_src: str) -> str:
    """``Path.resolve()`` 的进程内记忆：只省解析，不省存在性判断。

    投影对每一行助手正文都要把媒体引用解析成绝对路径。本仓库实测：3123 行的
    渠道会话里一次快照要跑 1621 次 ``resolve()``（Windows 上是 4338 次
    ``nt._getfinalpathname`` + 5359 次 ``stat``，合计占整份投影的 46%），而同一份
    内容每次切会话都得到同一个结果。按「绝对路径字符串」缓存解析结果后，这笔
    系统调用只在每个不同路径的首次出现时付一次。

    三条边界都是刻意留的：

    - **只缓存成功**：``lru_cache`` 不记忆异常，超长路径/网络盘那类 ``OSError``
      下次照样重试。把失败钉死会让一张图因为一次瞬时故障永久不显示。
    - **不缓存存在性**：``replace_image`` 每次都 ``is_file()``，所以「图被删掉」
      与「图刚生成」仍然即时可见 —— 这里只回答「这个路径的规范形态是什么」。
    - **不缓存内容**：缩略图/动图 staging 的 digest 取 ``st_size``+``st_mtime_ns``
      并逐次比较，同路径被重写成新图时会重新 stage。

    唯一放宽的语义是符号链接/junction 改指向：同一路径字符串在进程存活期内会一直
    解析到首次那个目标。媒体目录由本进程自己写入，不接受外部改指向，这个代价可以收。
    """
    return str(Path(absolute_src).resolve())


def _resolve_local_source_detail(
    raw_src: str, allowed_roots: tuple[Path, ...] | None = None
) -> tuple[Path | None, str]:
    """``(path, "")`` when the target resolves, otherwise ``(None, reason)``.

    ``reason`` is empty when the target is not a local file reference at all
    (http/data/viewer URL, bare text), so the channel lane can tell "not ours"
    from "a local reference was refused" and report only the latter.
    """
    src = str(raw_src or "").strip()
    if src.startswith("<") and src.endswith(">"):
        # Markdown 对带空格目标的合法写法：![alt](<C:\path with space.png>)
        src = src[1:-1].strip()
    src = _file_url_to_path(src)
    if not src or src.startswith(("#", "data:")):
        return None, ""
    if src.startswith("/api/ceo/media/original") or src.startswith("/api/ceo/uploads/file"):
        return None, ""
    if not re.match(r"^[A-Za-z]:[\\/]", src) and re.match(r"^[a-z][a-z0-9+.-]*:", src, re.I):
        return None, ""
    candidate = Path(src).expanduser()
    if not candidate.is_absolute():
        candidate = workspace_path() / candidate
    try:
        resolved = Path(_resolve_absolute_path(str(candidate)))
    except OSError:
        return None, MEDIA_REF_UNRESOLVED
    if allowed_roots is not None:
        roots = tuple(Path(root).expanduser().resolve() for root in allowed_roots)
        if not any(resolved.is_relative_to(root) for root in roots):
            # 渠道车道对这一发的唯一信号是「正文原样留着、桥侧 attachments=0」：
            # 把路径落一行，排障时不必从产物反推是哪一支根没放行。
            logger.debug("channel media ref outside allowed roots: {}", resolved)
            return None, MEDIA_REF_OUTSIDE_ROOTS
    return resolved, ""


def _resolve_local_source(raw_src: str, allowed_roots: tuple[Path, ...] | None = None) -> Path | None:
    return _resolve_local_source_detail(raw_src, allowed_roots)[0]


def mint_original_token(path: Path) -> str:
    body = (
        base64.urlsafe_b64encode(
            json.dumps(
                {"p": str(path), "exp": int(time.time()) + ORIGINAL_TOKEN_TTL_SECONDS},
                separators=(",", ":"),
            ).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    sig = hmac.new(_TOKEN_SECRET, body.encode("ascii"), hashlib.sha256).hexdigest()[:43]
    return f"{body}.{sig}"


def verify_original_token(token: str) -> Path | None:
    try:
        body, sig = str(token or "").rsplit(".", 1)
        expected = hmac.new(_TOKEN_SECRET, body.encode("ascii"), hashlib.sha256).hexdigest()[:43]
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        raw_path = str(payload.get("p") or "").strip()
        if not raw_path or int(payload.get("exp") or 0) < int(time.time()):
            return None
        return Path(raw_path)
    except Exception:
        return None


def original_view_url(path: Path) -> str:
    return f"{VIEWER_ROUTE}?token={mint_original_token(path)}"


def build_attachment_descriptor(
    source: Path, *, after_text: bool = False, inline_media: bool = False
) -> dict[str, Any]:
    """Channel attachment descriptor for one local file.

    ``kind`` is what the OneBot bridge keys on to send ``[CQ:image]`` instead of
    a file upload. ``after_text`` keeps the bridge from sending the attachment
    before the reply body at all (stickers read as punctuation, not as a
    lead-in). ``inline_media`` records the reference the user-facing text used
    to carry this file: ``![...]`` (an inline media embed) or ``[...](path)`` (a
    link). The QQ official lane needs it because audio and video have no
    container hint of their own to tell "play it as a voice bubble" apart from
    "hand me the file", and the syntax form is the only place that intent is
    written down.
    """
    try:
        size = source.stat().st_size
    except OSError:
        size = 0
    mime = guess_media_mime(source.name)
    descriptor: dict[str, Any] = {
        "name": source.name,
        "mime_type": mime,
        "kind": "image" if mime.startswith("image/") else "file",
        "size": int(size),
        "url": original_view_url(source),
    }
    if inline_media:
        descriptor["inline_media"] = True
    if after_text:
        descriptor["after_text"] = True
    return descriptor


def _thumbnail_path_for(session_id: str, source: Path) -> Path:
    stat = source.stat()
    digest = hashlib.sha1(
        f"{source}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")
    ).hexdigest()[:12]
    name = safe_filename(source.stem) or "image"
    return upload_dir_for_session(session_id, create=False) / "inline_media" / f"thumb_{digest}_{name}.jpg"


def _build_thumbnail(source: Path, dest: Path) -> None:
    from PIL import Image

    with Image.open(source) as img:
        img.load()
        if img.mode != "RGB":
            base = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            base.paste(rgba, mask=rgba.getchannel("A"))
            img = base
        best: bytes = b""
        for size, quality in _THUMB_LADDER:
            trial = img.copy()
            trial.thumbnail((size, size))
            buf = io.BytesIO()
            trial.save(buf, format="JPEG", quality=quality)
            best = buf.getvalue()
            if len(best) <= THUMBNAIL_MAX_BYTES:
                break
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(best)


def _stage_thumbnail(session_id: str, source: Path) -> Path | None:
    thumb = _thumbnail_path_for(session_id, source)
    if thumb.exists():
        return thumb
    try:
        _build_thumbnail(source, thumb)
    except Exception:
        return None
    return thumb if thumb.exists() else None


def _stage_animated_original(session_id: str, source: Path) -> Path | None:
    """Copy an animated image byte-for-byte into the session upload dir.

    The frontend only renders an inline ``<img>`` when the markdown src is a
    local file it can serve itself; pointing src at the signed viewer route
    degrades the image to a clickable "image" label. So animation is preserved
    by staging the original bytes (no re-encode) and keeping the signed URL in
    the title slot, which is the same shape the thumbnail path uses.
    """
    suffix = source.suffix.lower()
    try:
        stat = source.stat()
    except OSError:
        return None
    digest = hashlib.sha1(
        f"{source}|{stat.st_size}|{stat.st_mtime_ns}".encode("utf-8")
    ).hexdigest()[:12]
    name = safe_filename(source.stem) or "image"
    dest = upload_dir_for_session(session_id, create=False) / "inline_media" / f"anim_{digest}_{name}{suffix}"
    if dest.exists():
        return dest
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    except Exception:
        return None
    return dest if dest.exists() else None


def rewrite_assistant_media_content(session_id: str, content: Any) -> Any:
    if not isinstance(content, str) or not content.strip():
        return content
    placeholders: list[str] = []

    def stash(markdown: str) -> str:
        placeholders.append(markdown)
        return f"\x00{len(placeholders) - 1}\x00"

    def signed_file_link(raw: str) -> str:
        # 门槛先按形状挡一次：行内代码里大量是命令/标识符，没必要为它们碰磁盘。
        candidate = str(raw or "").strip()
        if not candidate or not _BARE_FILE_PATH_RE.fullmatch(candidate):
            return ""
        source = _resolve_local_source(candidate, None)
        if source is None or not source.is_file():
            return ""
        return f"[{candidate}]({original_view_url(source)})"

    # 代码区整段先收进占位符：图片 / 链接 / 裸路径三遍都不许往里注入语法，否则前端
    # 把代码段整体转义，签名 URL 连同里面的绝对路径一起以字面文本摊在气泡里
    # （会话 web:ceo-0907d7122739 实案）。只有「整段恰好是一个代码段」的那几段才把
    # 反引号连同内容换成 chip：删掉整段定界符不会改变别处的配对，只删一半反而会把
    # 链接留在代码区里。
    code_spans = set(commonmark_code_spans(content))
    pieces: list[str] = []
    cursor = 0
    for start, end in code_region_ranges(content):
        pieces.append(content[cursor:start])
        if (start, end) in code_spans:
            width = _backtick_run_end(content, start) - start
            link = signed_file_link(content[start + width : end - width])
            if link:
                pieces.append(stash(link))
                cursor = end
                continue
        pieces.append(stash(content[start:end]))
        cursor = end
    pieces.append(content[cursor:])
    text = "".join(pieces)

    def replace_image(match: _MarkdownRefMatch) -> str:
        alt, target = _markdown_label(match.group(1)), match.group(2)
        raw_src = _TITLE_RE.sub("", target).strip()
        source = _resolve_local_source(raw_src, None)
        if source is None or not source.is_file():
            return match.group(0)
        if is_raster_image(source.name):
            url = original_view_url(source)
            if source.suffix.lower() in _ANIMATED_RASTER_SUFFIXES:
                staged = _stage_animated_original(session_id, source)
                if staged is None or not _markdown_target_is_safe(str(staged)):
                    return match.group(0)
                return stash(f'![{alt}]({staged} "{url}")')
            thumb = _stage_thumbnail(session_id, source)
            if thumb is None or not _markdown_target_is_safe(str(thumb)):
                return match.group(0)
            return stash(f'![{alt}]({thumb} "{url}")')
        # 非图片保留 `![]` 形状：前端靠 src 位的文件名判类型（预览 or 保存），
        # 改成普通链接会把扩展名一起丢掉，点开就只能下载。
        if not _markdown_target_is_safe(source.name):
            return match.group(0)
        return stash(f'![{alt or source.name}]({source.name} "{original_view_url(source)}")')

    def replace_link(match: _MarkdownRefMatch) -> str:
        label, target = _markdown_label(match.group(1)), match.group(2)
        raw_src = _TITLE_RE.sub("", target).strip()
        source = _resolve_local_source(raw_src, None)
        if source is None or not source.is_file():
            return match.group(0)
        # 和图片一样收进占位符：裸路径那一遍不该再看见链接里的 URL。
        return stash(f"[{label}]({original_view_url(source)})")

    def replace_bare_path(match: re.Match[str]) -> str:
        return signed_file_link(match.group(1)) or match.group(0)

    text = _MD_IMAGE_RE.sub(replace_image, text)
    text = _MD_LINK_RE.sub(replace_link, text)
    text = _BARE_FILE_PATH_RE.sub(replace_bare_path, text)
    rewritten = _PLACEHOLDER_RE.sub(lambda m: placeholders[int(m.group(1))], text)
    if _minted_viewer_url_inside_code(content, rewritten):
        # 兜底：注入点漏进了前端会转义的区间，宁可不改写也不能把签名 URL 印出来。
        logger.warning("ceo media rewrite skipped: a minted viewer url landed in a code region")
        return content
    return rewritten


def render_assistant_reply_media(session_id: str, content: Any) -> Any:
    """Resolve sticker markers and stage local media for one user-visible reply.

    Both web render points use this: the socket lane applies it to
    ``message_end`` text and to replayed transcript rows, and the heartbeat
    service applies it before publishing ``ceo.reply.final`` (that frame never
    reaches the socket's ``message_end`` branch). Selection is deterministic in
    the reply text, so the image staged here is the same one the channel lane
    sends.
    """
    if not isinstance(content, str) or not content.strip():
        return content
    from g3ku.stickers import resolve_markers

    cleaned, paths = resolve_markers(content)
    text = cleaned if isinstance(cleaned, str) else content
    if paths:
        text = text + "".join(f"\n\n![]({path})" for path in paths)
    return rewrite_assistant_media_content(session_id, text)


def rewrite_media_links_signed(
    content: Any, *, allowed_roots: tuple[Path, ...] | None
) -> Any:
    """Rewrite local file references into signed viewer URLs only.

    External-facing variant of ``rewrite_assistant_media_content``: no
    thumbnail staging, no local paths left behind — every resolvable local
    image/link href becomes the HMAC-signed original viewer URL, which the
    caller can fetch without extra authentication.

    ``allowed_roots`` is required on purpose (pass ``channel_attachment_roots()``
    for channel-bound text): a signed URL is still a working download link, so
    leaving this unrestricted would re-open the same leak the attachment
    whitelist closes.
    """
    if not isinstance(content, str) or not content.strip():
        return content

    def replace_image(match: _MarkdownRefMatch) -> str:
        alt, target = match.group(1), match.group(2)
        raw_src = _TITLE_RE.sub("", target).strip()
        source = _resolve_local_source(raw_src, allowed_roots)
        if source is None or not source.is_file():
            return match.group(0)
        return f"![{alt}]({original_view_url(source)})"

    def replace_link(match: _MarkdownRefMatch) -> str:
        label, target = match.group(1), match.group(2)
        raw_src = _TITLE_RE.sub("", target).strip()
        source = _resolve_local_source(raw_src, allowed_roots)
        if source is None or not source.is_file():
            return match.group(0)
        return f"[{label}]({original_view_url(source)})"

    text = _MD_IMAGE_RE.sub(replace_image, content)
    return _MD_LINK_RE.sub(replace_link, text)


def extract_local_media_attachments(
    content: Any,
    *,
    allowed_roots: tuple[Path, ...] | None,
    failures: list[dict[str, str]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Turn markdown references to existing local files into channel attachments.

    Channel-facing variant of the signed rewrite: every markdown image/link
    whose target resolves to an existing local file is REMOVED from the body and
    collected as an attachment descriptor with a signed viewer URL
    (root-relative; bridges join it with their /api base URL). Nothing of it
    stays in the text: the file itself arrives as a media message and its card
    already carries the name, so a leftover label reads as a stray filename
    printed under a voice bubble. Bare paths are never matched — only explicit
    markdown references are sent as file messages. There is no per-reply count
    cap: every reference that resolves to an existing file inside
    ``allowed_roots`` becomes an attachment, and the bridge sends each one as
    its own media message. A duplicate path is left untouched so the caller's
    signed-URL rewrite can still turn it into a clickable fallback link, and an
    attachment a bridge fails to deliver comes back as the ``📎 <name>: <link>``
    line the bridge appends to the body.

    The syntax form is kept in the descriptor (``inline_media``) because it is
    the only record of what the reference asked for: ``![...]`` embeds the file
    as media, ``[...](path)`` hands it over as a file.

    ``allowed_roots`` is required on purpose (pass ``channel_attachment_roots()``
    for channel-bound text): it is the only thing standing between a
    model-echoed path and a file the recipient should never receive.

    ``failures`` is an optional sink for references that asked for a local file
    but did not go out (nothing there, or outside every allowed root). Callers
    hand the rows to the notice ledger so the next turn tells the model what
    was not sent and why; references that are not local file references at all
    (http links, bare text) are never recorded.
    """
    if not isinstance(content, str) or not content.strip():
        return (content if isinstance(content, str) else ""), []

    attachments: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 图片语法随后还会被链接正则再扫一遍（`![..](..)` 的外层就是 `[..](..)`）：
    # 失败的引用按「引用 + 原因」去重，别把同一条没发出去的文件报两次。
    reported: set[tuple[str, str]] = set()

    def note_failure(raw_src: str, reason: str) -> None:
        if failures is None or not reason:
            return
        key = " ".join(str(raw_src or "").split())
        if not key or (key, reason) in reported:
            return
        reported.add((key, reason))
        failures.append({"key": key, "reason": reason})

    if failures is not None:
        for item in _malformed_media_refs(content):
            note_failure(item["key"], item["reason"])

    def stash(source: Path, *, inline_media: bool) -> bool:
        key = str(source)
        if key in seen:
            return False
        seen.add(key)
        attachments.append(build_attachment_descriptor(source, inline_media=inline_media))
        return True

    def replace_image(match: _MarkdownRefMatch) -> str:
        raw_src = _TITLE_RE.sub("", match.group(2)).strip()
        source, reason = _resolve_local_source_detail(raw_src, allowed_roots)
        if source is None:
            note_failure(raw_src, reason)
            return match.group(0)
        if not source.is_file():
            note_failure(raw_src, MEDIA_REF_MISSING)
            return match.group(0)
        return "" if stash(source, inline_media=True) else match.group(0)

    def replace_link(match: _MarkdownRefMatch) -> str:
        raw_src = _TITLE_RE.sub("", match.group(2)).strip()
        source, reason = _resolve_local_source_detail(raw_src, allowed_roots)
        if source is None:
            note_failure(raw_src, reason)
            return match.group(0)
        if not source.is_file():
            note_failure(raw_src, MEDIA_REF_MISSING)
            return match.group(0)
        return "" if stash(source, inline_media=False) else match.group(0)

    text = _MD_IMAGE_REF_RESIDUE_RE.sub(replace_image, content)
    text = _MD_LINK_REF_RESIDUE_RE.sub(replace_link, text)
    if attachments:
        text = _TRAILING_SPACES_RE.sub("\n", text)
        text = _EXCESS_BLANK_LINES_RE.sub("\n\n", text).strip()
    return text, attachments


def media_file_response(path: Path) -> FileResponse:
    """Serve a validated local file with the viewer's inline/attachment contract.

    One home for the MIME + disposition decision: images (svg excepted), audio,
    video, pdf and text/* render inline; the ``_INLINE_TEXT_SUFFIXES`` family is
    forced to text/plain so code/json/yaml display in an iframe instead of
    downloading. Callers must resolve and root-validate ``path`` before handing
    it here.
    """
    mime = guess_media_mime(path.name)
    suffix = path.suffix.lower()
    if suffix in _INLINE_TEXT_SUFFIXES and not mime.startswith("text/"):
        mime = "text/plain; charset=utf-8"
    inline = (
        (mime.startswith("image/") and mime != "image/svg+xml")
        or mime.startswith("audio/")
        or mime.startswith("video/")
        or mime == "application/pdf"
        or mime.startswith("text/")
    )
    return FileResponse(
        str(path),
        media_type=mime,
        filename=path.name,
        content_disposition_type="inline" if inline else "attachment",
    )


def reveal_supported() -> bool:
    """Whether this host has a desktop file manager to reveal files in."""
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    return bool(shutil.which("xdg-open"))


def media_file_info_payload(path: Path) -> dict[str, Any]:
    """Viewer header reading for one already-validated file: real name, size, created at.

    The browser anchors carry display labels (markdown alt text, thumb file
    names), so the viewer asks the serving route for the file's own identity
    instead of trusting the label. Callers keep their own path validation; this
    helper only reads ``stat``.
    """
    try:
        stat = path.stat()
    except OSError as exc:
        raise HTTPException(status_code=404, detail="media_file_not_found") from exc
    created = getattr(stat, "st_birthtime", None)
    if created is None:
        # Windows 的 st_ctime 就是创建时间；POSIX 上它是 inode 变更时间，
        # 没有出生时间可读时退回 mtime。
        created = stat.st_ctime if sys.platform.startswith("win") else stat.st_mtime
    return {
        "ok": True,
        "name": path.name,
        "size": int(stat.st_size),
        "created_at": datetime.fromtimestamp(created).astimezone().isoformat(timespec="seconds"),
        "reveal": reveal_supported(),
    }


def reveal_media_file(path: Path) -> dict[str, Any]:
    """Open the containing folder with ``path`` selected (local desktop app).

    Only ever receives a path a serving route already validated, so the
    operator can reveal exactly the file the viewer is showing, never an
    arbitrary directory named by a caller.
    """
    try:
        if sys.platform.startswith("win"):
            subprocess.Popen(f'explorer /select,"{path}"')
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except OSError as exc:
        logger.debug("media reveal failed: {}", exc)
        return {"ok": False}
    return {"ok": True}


@router.get("/ceo/media/original")
async def get_ceo_media_original(token: str = Query(...), info: int = 0, reveal: int = 0):
    path = verify_original_token(token)
    if path is None:
        raise HTTPException(status_code=403, detail="invalid_media_token")
    if not path.is_file():
        raise HTTPException(status_code=404, detail="media_file_not_found")
    # info / reveal 是查看器的两个旁路动作，与取字节共用同一条 token 闸门。
    if info:
        return media_file_info_payload(path)
    if reveal:
        return reveal_media_file(path)
    return media_file_response(path)
