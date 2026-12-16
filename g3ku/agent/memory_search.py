"""Keyword search over the caller's readable long-term memory.

Three surfaces answer a keyword list: retired memory rows, matched first on the retrieval
keyword the consolidation lane wrote for them and then on the body; rows that came back to
the resident block and kept their keyword, which answer on the keyword alone and carry no
id; and ordinary note files. Ordinary resident rows are deliberately not searched - those
rows are already in context, and returning them again would only cost tokens.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from g3ku.session.transcript_search import _snippet

MAX_KEYWORDS = 8
# Each of the three sections returns at most this many hits per page. It is a constant on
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


def _exact_keyword_hit(terms: Sequence[str], keyword: str) -> bool:
    """Whether the caller passed this row's own keyword outright, case-insensitively.

    A term that merely appears inside the keyword is a partial hit: it still answers, but
    it is not the precise recall that counts as using the memory.
    """

    folded = str(keyword or "").strip().casefold()
    if not folded:
        return False
    return any(str(term or "").strip().casefold() == folded for term in list(terms or []))


def search_memory_surfaces(
    *,
    rows: Sequence[dict[str, Any]],
    notes_dir: Path,
    keywords: Sequence[str],
) -> dict[str, Any]:
    """Raw hits for one memory domain: no ordering, no paging, no cross-domain merging."""

    patterns = _patterns(keywords)
    retired_total = 0
    resident_total = 0
    retired_hits: list[dict[str, Any]] = []
    resident_hits: list[dict[str, Any]] = []
    for row in list(rows or []):
        retired = bool(str(row.get("consolidated_into") or "").strip())
        if retired:
            retired_total += 1
        retrieval_keyword = str(row.get("retrieval_keyword") or "").strip()
        if not retrieval_keyword:
            continue
        if not retired:
            resident_total += 1
        body = str(row.get("memory_body") or "").strip()
        matched = [term for term, pattern in patterns.items() if pattern.search(retrieval_keyword)]
        via = "keyword" if matched else ""
        if not matched and not retired:
            # A row that is back in the block answers on its keyword alone: its body is in
            # context already, and a body match here would only repeat what the caller has.
            continue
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
        if retired:
            hit["retired_memory_id"] = hit["_memory_id"]
            hit["_exact"] = bool(via) and _exact_keyword_hit(keywords, retrieval_keyword)
            retired_hits.append(hit)
        else:
            hit["resident"] = True
            resident_hits.append(hit)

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
        "retired_memories": retired_hits,
        "resident_memories": resident_hits,
        "notes": note_hits,
        "retired_total": retired_total,
        "resident_total": resident_total,
        "notes_total": notes_total,
    }


def strip_private_fields(hits: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the model may see: ids, ranking keys and manager handles stay internal."""

    return [
        {key: value for key, value in hit.items() if not key.startswith("_")}
        for hit in list(hits or [])
    ]


def merge_and_page(
    sections: Sequence[dict[str, Any]],
    *,
    offset: int,
    keep_private: bool = False,
) -> dict[str, Any]:
    """Merge every domain's raw hits into one ordered, paged answer.

    Ordering is fully deterministic - paging over an unstable order would repeat or skip
    hits - so each section sorts by its ranking key and then by a name that never changes.
    A note already named by a returned memory row is dropped from the note section: the
    caller has that memory and the note's name, and a second prompt to open it is noise.
    `keep_private` hands the caller the internal keys too, which is how the tool knows
    which exact hits this page actually returned.
    """

    start = max(int(offset or 0), 0)
    retired: list[dict[str, Any]] = []
    resident: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    seen_notes: set[str] = set()
    retired_scanned = 0
    resident_scanned = 0
    notes_scanned = 0
    for section in list(sections or []):
        retired_scanned += int(section.get("retired_total") or 0)
        resident_scanned += int(section.get("resident_total") or 0)
        notes_scanned += int(section.get("notes_total") or 0)
        retired.extend(list(section.get("retired_memories") or []))
        resident.extend(list(section.get("resident_memories") or []))
        for hit in list(section.get("notes") or []):
            name = str(hit.get("note") or "")
            # Same name in two domains resolves to the first one in read order, exactly as
            # `memory_note` would open it.
            if name in seen_notes:
                continue
            seen_notes.add(name)
            notes.append(hit)

    for hits in (retired, resident):
        hits.sort(key=lambda item: str(item.get("_memory_id") or ""))
        hits.sort(key=lambda item: str(item.get("_updated_at") or ""), reverse=True)
        hits.sort(key=lambda item: int(item.get("matched") or 0), reverse=True)
    retired.sort(key=lambda item: int(item.get("_via_rank") or 0))

    covered_notes = {
        str(hit.get("note") or "") for hit in [*retired, *resident] if hit.get("note")
    }
    notes = [hit for hit in notes if str(hit.get("note") or "") not in covered_notes]
    notes.sort(key=lambda item: str(item.get("note") or ""))
    notes.sort(key=lambda item: int(item.get("hits") or 0), reverse=True)
    notes.sort(key=lambda item: int(item.get("matched") or 0), reverse=True)

    retired_page = retired[start : start + SECTION_LIMIT]
    resident_page = resident[start : start + SECTION_LIMIT]
    note_page = notes[start : start + SECTION_LIMIT]
    has_more = (
        len(retired) > start + SECTION_LIMIT
        or len(resident) > start + SECTION_LIMIT
        or len(notes) > start + SECTION_LIMIT
    )
    return {
        "retired_memories": retired_page if keep_private else strip_private_fields(retired_page),
        "resident_memories": resident_page if keep_private else strip_private_fields(resident_page),
        "notes": note_page,
        "retired_total": len(retired),
        "resident_total": len(resident),
        "notes_total": len(notes),
        "has_more": has_more,
        "next_offset": start + SECTION_LIMIT if has_more else None,
        "searched": {
            "retired_memories": retired_scanned,
            "resident_keyword_rows": resident_scanned,
            "notes": notes_scanned,
        },
    }
