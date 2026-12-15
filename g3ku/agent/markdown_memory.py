from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_ENTRY_LINE_RE = re.compile(
    r"^(?P<date>\d{6}):(?P<body>.+?)(?:\s\(note:\s(?P<handle>[A-Za-z0-9_-]{1,80})\))?$"
)


ORDINARY_HANDLE_PREFIX = "n"
CATEGORY_HANDLE_PREFIX = "c"


def note_handle(note_ref: str, *, category: bool = False) -> str:
    """The one token a reader has to pass back to open a note.

    Derived from the file name, so it is stable across renders (the memory block sits at
    message index 1; a changing token would break the prompt cache on every commit) and it
    carries no topic of its own - the description beside it is the only navigation text.
    Ownership stays in the `note_ref` column: nothing may parse this line to decide whether
    a note is still in use.

    The first character names the directory the note lives in: `n` for `memory/notes/`,
    `c` for the category notes in `memory/index/`. Without it two files sharing a stem
    across the two directories would collapse onto one token and every reader would
    silently get whichever one the lookup tried first.
    """
    normalized = str(note_ref or "").strip()
    if not normalized:
        return ""
    prefix = CATEGORY_HANDLE_PREFIX if category else ORDINARY_HANDLE_PREFIX
    return f"{prefix}{hashlib.sha1(normalized.encode('utf-8')).hexdigest()[:5]}"


@dataclass(slots=True)
class MemoryEntry:
    memory_id: str = ""
    date_text: str = ""
    source: str = ""
    summary: str = ""
    note_ref: str = ""


def compact_date(date_text: str) -> str:
    """`2026-10-15` / `2026/10/15` -> `261015`, the only date shape the block prints."""

    parts = [part for part in re.split(r"\D+", str(date_text or "").strip()) if part]
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError("memory date must be a full year/month/day")
    year, month, day = (int(part) for part in parts)
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        raise ValueError("memory date must be a full year/month/day")
    return f"{year % 100:02d}{month:02d}{day:02d}"


def _expand_date(compact: str) -> str:
    digits = str(compact or "")
    return f"20{digits[:2]}/{int(digits[2:4])}/{int(digits[4:6])}"


def format_memory_entry(entry: MemoryEntry) -> str:
    """Render one memory as exactly one line: `YYMMDD:text (note: handle)`."""

    date_text = str(entry.date_text or "").strip()
    summary = str(entry.summary or "").strip()
    if not summary or "\n" in summary or "\r" in summary:
        raise ValueError("memory summary must be one non-empty line")
    compact = compact_date(date_text)
    note_ref = str(entry.note_ref or "").strip()
    note_tail = f" (note: {note_ref})" if note_ref else ""
    return f"{compact}:{summary}{note_tail}\n"


def parse_memory_document(text: str) -> list[MemoryEntry]:
    """Read the block back line by line.

    A parsed entry carries no memory id on purpose: the block does not print ids, so
    anything that has to name a row addresses it by line number against the row list the
    renderer was built from (`memory_agent_runtime`), never by reconstructing an id here.
    `source` is likewise only a column now.
    """

    normalized = str(text or "").strip()
    if not normalized:
        return []
    entries: list[MemoryEntry] = []
    for line in normalized.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _ENTRY_LINE_RE.fullmatch(stripped)
        if not match:
            continue
        body = str(match.group("body") or "").strip()
        if not body:
            continue
        entries.append(
            MemoryEntry(
                date_text=_expand_date(str(match.group("date") or "")),
                summary=body,
                note_ref=str(match.group("handle") or "").strip(),
            )
        )
    return entries


def validate_memory_document(
    text: str,
    *,
    summary_max_chars: int,
    document_max_chars: int,
    enforce_line_cap: bool = True,
) -> None:
    normalized = str(text or "")
    if len(normalized) > int(document_max_chars):
        raise ValueError(f"memory document exceeds {int(document_max_chars)} chars")
    parsed = parse_memory_document(normalized)
    if normalized.strip() and not parsed:
        raise ValueError("memory document contains invalid blocks")
    reconstructed = "".join(format_memory_entry(item) for item in parsed).strip()
    if normalized.strip() != reconstructed:
        raise ValueError("memory document contains invalid blocks")
    if not enforce_line_cap:
        # The line cap prices a write, not the store's history. Re-rendering what the
        # library already holds must succeed even when older rows predate a lowered cap,
        # or every batch dies on a line nobody submitted. Over-cap rows are surfaced as
        # their own finding (doctor's `over_cap_lines`), which is a work list, not a fault.
        return
    for item in parsed:
        summary = str(item.summary or "").strip()
        if len(summary) > int(summary_max_chars):
            raise ValueError(f"summary line exceeds {int(summary_max_chars)} chars")


_NOTE_REF_LABEL_RE = re.compile(r"^\(?\s*note\s*:\s*(?P<token>[^)\s]+)\s*\)?$", re.IGNORECASE)


def normalize_note_ref(ref: str) -> str:
    """Accept the shapes a reader copies straight out of the memory block.

    The block prints a handle behind a `note:` label (and inside `(note: ...)` in the
    consolidation index), and a note file is the stem plus `.md`. All of those spellings
    name one target. Only the model-facing reader normalises; the admin URL gate stays
    strict, because there a malformed ref must fail loudly instead of resolving.
    """

    text = str(ref or "").strip()
    match = _NOTE_REF_LABEL_RE.match(text)
    if match:
        text = str(match.group("token") or "").strip()
    if text.lower().endswith(".md"):
        text = text[: -len(".md")].strip()
    return text


def note_file_name(ref: str) -> str:
    normalized = str(ref or "").strip()
    if not normalized:
        raise ValueError("note ref is required")
    return f"{normalized}.md"


# 归并区：退场记忆的关键词表。字节由渲染层从库里派生，模型不写这一段的形状；它的存在只为让
# 退场的记忆还能被关键词找回来。措辞一次定稿就不再改：这段注入在 message index 1，改一个字节
# 等于顶掉身后整段历史的 prompt cache。
CONSOLIDATION_HEADING = "## 归并记忆"
CONSOLIDATION_REMINDER = (
    "下面每行是一条已从长期记忆退场的记忆的关键词，一行一条。"
    "要确认以前是否记过某件事，用 memory_search 按关键词定位；"
    "表里的词正好符合就直接用它，不要扩写。"
)
# 关键词表在常驻块里占的字节上限。超限时按整行截断、最老的退场先丢：退场行仍在库里，正文
# 匹配照样能召回它们，丢的只是提示。
CONSOLIDATION_KEYWORD_LIST_MAX_CHARS = 20000


def render_consolidation_block(rows: list[tuple[str, str]]) -> str:
    """Render the retired-memory keyword list: one line per retired memory.

    `rows` are `(retired_at, keyword)` pairs in oldest-first order. The list is capped at
    `CONSOLIDATION_KEYWORD_LIST_MAX_CHARS` and truncated at a whole line, so the oldest
    retirements drop out first and no line is ever cut in half. A row without a keyword
    contributes nothing: it stays reachable by body search, it just has no hint here.
    """

    lines: list[str] = []
    for retired_at, keyword in list(rows or []):
        text = str(keyword or "").strip()
        if not text:
            continue
        date_text = str(retired_at or "").strip()
        lines.append(f"- {date_text} {text}" if date_text else f"- {text}")
    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        cost = len(line) + 1
        if kept and used + cost > CONSOLIDATION_KEYWORD_LIST_MAX_CHARS:
            break
        kept.append(line)
        used += cost
    if not kept:
        return ""
    kept.reverse()
    return "\n".join([CONSOLIDATION_HEADING, CONSOLIDATION_REMINDER, *kept]) + "\n"


def split_consolidation_block(text: str) -> tuple[str, str]:
    """Split a managed document into its memory entries and the trailing block.

    The marker is written by the renderer at a known position, so this is a positional
    read of our own structure - nothing here parses model-authored text.
    """
    normalized = str(text or "")
    marker = f"\n{CONSOLIDATION_HEADING}\n"
    index = normalized.find(marker)
    if index < 0:
        if normalized.startswith(f"{CONSOLIDATION_HEADING}\n"):
            return "", normalized
        return normalized, ""
    return normalized[: index + 1], normalized[index + 1 :]
