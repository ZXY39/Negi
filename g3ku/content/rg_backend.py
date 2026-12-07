"""ripgrep 后端：大文本目标的流式搜索。

只有目标体积超过阈值、且预检确认与整读口径同形（严格 UTF-8、无 BOM、无 splitlines
异形分隔符、无超长单行）时才启用。任何"不适用 / 不可用"都以异常或 None 交回
`ContentNavigationService.search`，由它回退整读实现——rg 缺失从来不是错误路径。

对齐口径（与 `re` + `splitlines` 实现逐字节一致的前提）：
- `read_text` 的 universal newlines：`\r\n` / 裸 `\r` 都归一成 `\n`，因此行号、行数、
  char_count 都按归一后文本算；裸 `\r` 会与 rg 行号错位，预检直接判不适用。
- `$` / `.` 只看行内容：固定 `--crlf`，让 `\r\n` 成为行终止符而不是行内字符。
- 含 NUL 的合法 UTF-8 在 Python 里可搜，固定 `--text` 阻止 rg 按二进制跳过。
- 用户配置（`RIPGREP_CONFIG_PATH`）不得改变行为：固定 `--no-config`。
"""

from __future__ import annotations

import base64
import codecs
import json
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from g3ku.utils.process_tree import kill_process_tree

RG_DEFAULT_THRESHOLD_BYTES = 1 * 1024 * 1024
RG_DEFAULT_MAX_BYTES = 256 * 1024 * 1024
RG_SEARCH_TIMEOUT_SECONDS = 30.0
# rg 按行缓冲；超过这个长度的单行，流式搜索的内存峰值不再可控，交回整读口径。
RG_MAX_LINE_CHARS = 4 * 1024 * 1024
# 预检分块：解码与计数都在固定窗口上做，内存与目标体积无关。
_PREFLIGHT_CHUNK_BYTES = 1024 * 1024
# `str.splitlines` 认、rg 不认的额外分隔符（`\r` 单独判定：裸 CR 走不适用，CRLF 可对齐）。
_EXOTIC_SEPARATORS = ("\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
# Python `re` 认、ripgrep simple folding 不认的大小写等价：İ(0130)/ı(0131) 与 i/I 的
# 互相匹配只在 CPython 侧成立（UnicodeData 简单映射 vs CaseFolding 的经典差集）。
# 任一字符出现在目标或查询里即回退整读实现，保证大小写语义不分叉。
_CASE_FOLD_RISK_RE = re.compile("[İı]")
_UTF8_BOM = b"\xef\xbb\xbf"


class RgUnavailableError(Exception):
    """rg 缺失、超时或异常退出——调用方应回退整读实现。"""


class RgNotApplicableError(Exception):
    """正则在 rg 与 pcre2 下都编不过——调用方应回退整读实现。"""


@dataclass
class TextProfile:
    """预检读数：与 `read_text` + `splitlines` 口径完全一致的元数据。"""

    line_count: int
    char_count: int
    # 归一化后文本的 UTF-8 字节数（artifact 的 size_bytes 口径）。
    content_size_bytes: int
    max_line_chars: int


@dataclass
class RgSearchResult:
    hit_lines: list[int] = field(default_factory=list)
    line_text: dict[int, str] = field(default_factory=dict)


def resolve_rg_binary(*, rg_path: str = "") -> str | None:
    """解析顺序：显式配置 → PATH → 安装器落点（PATH 未刷新时的兜底）。"""
    configured = str(rg_path or "").strip()
    if configured:
        found = shutil.which(configured)
        if found:
            return found
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate)
        return None
    found = shutil.which("rg")
    if found:
        return found
    for name in ("rg.exe", "rg"):
        candidate = Path.home() / ".local" / "bin" / name
        if candidate.is_file():
            return str(candidate)
    return None


def preflight_text(path: Path) -> TextProfile | None:
    """流式预检；None = 与整读口径不同形，必须走整读实现。"""
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size <= 0:
        return TextProfile(0, 0, 0, 0)
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    total_bytes = 0
    chars = 0
    cr_count = 0
    breaks = 0
    bare_cr = 0
    exotic = 0
    max_line = 0
    partial_line = 0
    pending_cr = False
    last_char = ""
    try:
        with path.open("rb") as handle:
            if handle.read(len(_UTF8_BOM)) == _UTF8_BOM:
                # read_text 会把 BOM 解成正文首字符，rg 会剥掉它：行首匹配会分叉。
                return None
            handle.seek(0)
            while True:
                raw = handle.read(_PREFLIGHT_CHUNK_BYTES)
                if not raw:
                    break
                total_bytes += len(raw)
                try:
                    chunk = decoder.decode(raw, final=False)
                except UnicodeDecodeError:
                    return None
                if not chunk:
                    continue
                chunk_cr = chunk.count("\r")
                chunk_crlf = chunk.count("\r\n")
                boundary_crlf = 1 if pending_cr and chunk.startswith("\n") else 0
                if pending_cr and not boundary_crlf:
                    bare_cr += 1
                # 块尾的 \r 先不判裸 CR：它可能和下一块开头的 \n 组成 CRLF。
                trailing_cr = 1 if chunk.endswith("\r") else 0
                bare_cr += chunk_cr - chunk_crlf - boundary_crlf - trailing_cr
                breaks += chunk_cr + chunk.count("\n") - chunk_crlf - boundary_crlf
                cr_count += chunk_cr
                chars += len(chunk)
                exotic += sum(chunk.count(separator) for separator in _EXOTIC_SEPARATORS)
                if _CASE_FOLD_RISK_RE.search(chunk):
                    return None
                pending_cr = chunk.endswith("\r")
                last_char = chunk[-1]
                parts = chunk.split("\n")
                for index, part in enumerate(parts):
                    segment = len(part) - 1 if part.endswith("\r") else len(part)
                    if index < len(parts) - 1:
                        max_line = max(max_line, partial_line + segment)
                        partial_line = 0
                    else:
                        partial_line += segment
            chunk = decoder.decode(b"", final=True)
    except (OSError, UnicodeDecodeError):
        return None
    if chunk:
        chars += len(chunk)
        last_char = chunk[-1]
    if total_bytes != size:
        return None
    if pending_cr:
        # 文件以裸 \r 结尾：最后一处是裸 CR，行号口径与 rg 不一致。
        bare_cr += 1
    if bare_cr or exotic:
        return None
    max_line = max(max_line, partial_line)
    if max_line > RG_MAX_LINE_CHARS:
        return None
    line_count = breaks + (1 if chars > 0 and last_char not in ("\n", "\r") else 0)
    return TextProfile(
        line_count=line_count,
        char_count=chars - cr_count,
        content_size_bytes=size - cr_count,
        max_line_chars=max_line,
    )


def search_file(
    *,
    path: Path,
    query: str,
    limit: int,
    before: int,
    after: int,
    rg_binary: str,
    timeout: float = RG_SEARCH_TIMEOUT_SECONDS,
) -> RgSearchResult:
    """流式搜索单个文件；命中行号与行文本按 rg 事件流收集。

    正则方言降级顺序对齐 Python 实现：默认引擎 → `--pcre2` → `-F` 字面量
    （`re` 编译失败时就是这么退的）。三次都编不过才判 `RgNotApplicableError`。
    """
    if "\x00" in query:
        # argv 塞不进 NUL：交给整读实现（Python 的 re 能搜 NUL）。
        raise RgNotApplicableError("query contains NUL")
    if _CASE_FOLD_RISK_RE.search(query):
        raise RgNotApplicableError("query uses case-fold-equivalent characters rg cannot match")
    max_hits = max(1, int(limit)) + 1
    attempts: tuple[tuple[list[str], str], ...] = (
        ([], query),
        (["--pcre2"], query),
        (["-F"], query),
    )
    for extra, pattern in attempts:
        argv = _build_argv(
            rg_binary,
            query=pattern,
            max_hits=max_hits,
            before=before,
            after=after,
            extra=extra,
            path=path,
        )
        returncode, result = _run_rg_json(argv, timeout=timeout)
        if returncode in (0, 1):
            return result
        if returncode != 2:
            raise RgUnavailableError(f"rg exited with {returncode}")
    raise RgNotApplicableError("pattern is not supported by the ripgrep engines")


def _build_argv(
    rg_binary: str,
    *,
    query: str,
    max_hits: int,
    before: int,
    after: int,
    extra: Iterable[str],
    path: Path,
) -> list[str]:
    argv = [
        rg_binary,
        "--json",
        "--no-config",
        "--no-ignore",
        "--text",
        "--crlf",
        "--no-messages",
        "-j",
        "1",
        "-i",
        "-B",
        str(max(0, int(before))),
        "-A",
        str(max(0, int(after))),
        "--max-count",
        str(max_hits),
        *extra,
        "-e",
        query,
        "--",
        str(path),
    ]
    return argv


def _run_rg_json(argv: list[str], *, timeout: float) -> tuple[int, RgSearchResult]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            creationflags=creationflags,
        )
    except OSError as exc:
        raise RgUnavailableError(f"could not spawn rg: {exc}") from exc
    deadline = time.monotonic() + max(0.1, float(timeout))
    result = RgSearchResult()
    seen: set[int] = set()
    timed_out = False
    lines: queue.Queue[bytes | None] = queue.Queue()
    reader = threading.Thread(target=_pump_lines, args=(proc.stdout, lines), daemon=True)
    reader.start()
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                raw_line = lines.get(timeout=remaining)
            except queue.Empty:
                timed_out = True
                break
            if raw_line is None:
                break
            event = _parse_event(raw_line)
            if event is None:
                continue
            is_match, line_number, text = event
            result.line_text.setdefault(line_number, text)
            if not is_match:
                continue
            if line_number in seen:
                continue
            seen.add(line_number)
            result.hit_lines.append(line_number)
    except BaseException:
        kill_process_tree(proc)
        _close_quietly(proc.stdout)
        raise
    if timed_out:
        # 先杀进程再关管道：读线程阻塞在 readline 时，提前 close 会等它读到 EOF。
        kill_process_tree(proc)
        _close_quietly(proc.stdout)
        raise RgUnavailableError("rg search timed out")
    try:
        returncode = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        kill_process_tree(proc)
        _close_quietly(proc.stdout)
        raise RgUnavailableError("rg did not exit after stdout closed") from None
    _close_quietly(proc.stdout)
    return int(returncode), result


def _close_quietly(stream: object | None) -> None:
    try:
        if stream is not None:
            stream.close()
    except Exception:
        pass


def _pump_lines(stream: object, sink: "queue.Queue[bytes | None]") -> None:
    """读线程：进程卡死且无输出时主线程仍能按 deadline 退出。"""
    try:
        iterator = iter(getattr(stream, "readline", lambda: b""), b"")
        for line in iterator:
            sink.put(line)
    except Exception:
        pass
    finally:
        sink.put(None)


def _parse_event(raw_line: bytes) -> tuple[bool, int, str] | None:
    try:
        event = json.loads(raw_line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(event, dict):
        return None
    event_type = event.get("type")
    if event_type not in {"match", "context"}:
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    line_number = data.get("line_number")
    if not isinstance(line_number, int) or line_number <= 0:
        return None
    lines = data.get("lines")
    if not isinstance(lines, dict):
        return None
    text = lines.get("text")
    if not isinstance(text, str):
        encoded = lines.get("bytes")
        if not isinstance(encoded, str):
            return None
        try:
            text = base64.b64decode(encoded).decode("utf-8", errors="replace")
        except Exception:
            return None
    return event_type == "match", line_number, _strip_line_terminator(text)


def _strip_line_terminator(text: str) -> str:
    if text.endswith("\r\n"):
        return text[:-2]
    if text.endswith("\n") or text.endswith("\r"):
        return text[:-1]
    return text
