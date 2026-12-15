"""Keyword search over the caller's readable long-term memory.

Two surfaces answer a keyword list: retired memory rows, matched first on the retrieval
keyword the consolidation lane wrote for them and then on the body, and ordinary note
files. The resident block is deliberately not searched - those rows are already in
context, and returning them again would only cost tokens.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from g3ku.session.transcript_search import _snippet

MAX_KEYWORDS = 8
# Each of the two sections returns at most this many hits per page. It is a constant on
# purpose: a model that could raise it would turn one call into a whole library dump.
SECTION_LIMIT = 20
SNIPPET_CHARS = 200


def normalize_keywords(raw: Any) -> list[str]:
    """The literal terms one call searches for, deduplicated and capped."""

    if not isinstance(raw, list):
        return []
    terms: list[str] = []
    for item in raw:
        term = str(item or "").strip()
        if term and term not in terms:
            terms.append(term)
        if len(terms) >= MAX_KEYWORDS:
            break
    return terms


def _patterns(terms: Iterable[str]) -> dict[str, re.Pattern[str]]:
    # Literal terms only: escaping here is what keeps a keyword from becoming a regex.
    return {term: re.compile(re.escape(term), re.IGNORECASE) for term in terms}


def _date_text(value: Any) -> str:
    text = str(value or "").strip()
    return text[:10] if len(text) >= 10 and text[4] == "-" else ""


def search_memory_surfaces(
    *,
    rows: Sequence[dict[str, Any]],
    notes_dir: Path,
    keywords: Sequence[str],
) -> dict[str, Any]:
    """Raw hits for one memory domain: no ordering, no paging, no cross-domain merging."""

    patterns = _patterns(keywords)
    retired_total = 0
    memory_hits: list[dict[str, Any]] = []
    for row in list(rows or []):
        if not str(row.get("consolidated_into") or "").strip():
            continue
        retired_total += 1
        retrieval_keyword = str(row.get("retrieval_keyword") or "").strip()
        body = str(row.get("memory_body") or "").strip()
        matched = [term for term, pattern in patterns.items() if pattern.search(retrieval_keyword)]
        via = "keyword" if matched else ""
        if not matched:
            # The keyword already answered for this row; the body is only a fallback for a
            # row whose keyword does not cover the word the caller thought of.
            matched = [term for term, pattern in patterns.items() if pattern.search(body)]
        if not matched:
            continue
        hit: dict[str, Any] = {
            "body": body,
            "matched": len(matched),
            "_memory_id": str(row.get("memory_id") or ""),
            "_updated_at": str(row.get("updated_at") or ""),
            "_via_rank": 0 if via else 1,
        }
        at = _date_text(row.get("updated_at"))
        if at:
            hit["at"] = at
        note_ref = str(row.get("note_ref") or "").strip()
        if note_ref:
            hit["note"] = note_ref
        if via:
            hit["via"] = via
        memory_hits.append(hit)

    note_hits: list[dict[str, Any]] = []
    notes_total = 0
    for path in sorted(Path(notes_dir).glob("*.md")):
        notes_total += 1
        try:
            body = path.read_text(encoding="utf-8")
        except OSError:
            continue
        matched = [term for term, pattern in patterns.items() if pattern.search(body)]
        if not matched:
            continue
        occurrences = sum(len(pattern.findall(body)) for pattern in patterns.values())
        note_hits.append(
            {
                "note": path.stem,
                "snippet": _snippet(body, matched, patterns, SNIPPET_CHARS),
                "matched": len(matched),
                "hits": occurrences,
            }
        )

    return {
        "memories": memory_hits,
        "notes": note_hits,
        "retired_total": retired_total,
        "notes_total": notes_total,
    }


def merge_and_page(sections: Sequence[dict[str, Any]], *, offset: int) -> dict[str, Any]:
    """Merge every domain's raw hits into one ordered, paged answer.

    Ordering is fully deterministic - paging over an unstable order would repeat or skip
    hits - so each section sorts by its ranking key and then by a name that never changes.
    A note already named by a returned memory row is dropped from the note section: the
    caller has that memory and the note's name, and a second prompt to open it is noise.
    """

    start = max(int(offset or 0), 0)
    memories: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    seen_notes: set[str] = set()
    retired_total = 0
    notes_total = 0
    for section in list(sections or []):
        retired_total += int(section.get("retired_total") or 0)
        notes_total += int(section.get("notes_total") or 0)
        for hit in list(section.get("memories") or []):
            memories.append(hit)
        for hit in list(section.get("notes") or []):
            name = str(hit.get("note") or "")
            # Same name in two domains resolves to the first one in read order, exactly as
            # `memory_note` would open it.
            if name in seen_notes:
                continue
            seen_notes.add(name)
            notes.append(hit)

    memories.sort(key=lambda item: str(item.get("_memory_id") or ""))
    memories.sort(key=lambda item: str(item.get("_updated_at") or ""), reverse=True)
    memories.sort(key=lambda item: int(item.get("matched") or 0), reverse=True)
    memories.sort(key=lambda item: int(item.get("_via_rank") or 0))

    covered_notes = {str(hit.get("note") or "") for hit in memories if hit.get("note")}
    notes = [hit for hit in notes if str(hit.get("note") or "") not in covered_notes]
    notes.sort(key=lambda item: str(item.get("note") or ""))
    notes.sort(key=lambda item: int(item.get("hits") or 0), reverse=True)
    notes.sort(key=lambda item: int(item.get("matched") or 0), reverse=True)

    memory_page = memories[start : start + SECTION_LIMIT]
    note_page = notes[start : start + SECTION_LIMIT]
    has_more = len(memories) > start + SECTION_LIMIT or len(notes) > start + SECTION_LIMIT
    return {
        "memories": [
            {key: value for key, value in hit.items() if not key.startswith("_")}
            for hit in memory_page
        ],
        "notes": note_page,
        "memories_total": len(memories),
        "notes_total": len(notes),
        "has_more": has_more,
        "next_offset": start + SECTION_LIMIT if has_more else None,
        "searched": {"retired_memories": retired_total, "notes": notes_total},
    }
