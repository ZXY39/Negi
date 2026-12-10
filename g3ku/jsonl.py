"""One-JSON-object-per-line helpers.

``str.splitlines()`` breaks on every Unicode line boundary it knows about
(U+0085 NEL, U+2028 LINE SEPARATOR, U+2029 PARAGRAPH SEPARATOR included).
Those characters are legal inside a JSON string and
``json.dumps(..., ensure_ascii=False)`` leaves them untouched, so splitting a
JSONL document with ``splitlines()`` tears one row into several and every
later ``json.loads()`` fails on an unterminated string. The queue side hit
exactly that: one review payload containing U+0085 froze ``memory_update``
and the memory worker for hours.

These helpers keep the format honest on both sides: rows split on the real
``\n`` byte only, and the three separators that line-oriented *readers* still
honour are escaped on write so the file stays one physical line per row even
for tools outside this process (jq, editors, another language's runtime).
"""

from __future__ import annotations

import json
from typing import Any

# Characters ``str.splitlines()`` treats as line breaks but JSON strings may
# contain verbatim. Escaping them on write keeps every consumer's line model
# identical to ours.
_LINE_SEPARATORS = ("\u0085", "\u2028", "\u2029")
_REAL_NEWLINE = "\n"
_CARRIAGE_RETURN = "\r"


def jsonl_lines(text: str) -> list[str]:
    """Split *text* into JSONL rows on real newlines only.

    ``\r\n`` files are accepted by dropping a trailing carriage return from
    each row. Blank rows are skipped.
    """
    rows: list[str] = []
    for raw in str(text or "").split(_REAL_NEWLINE):
        line = raw.rstrip(_CARRIAGE_RETURN)
        if line.strip():
            rows.append(line)
    return rows


def dumps_jsonl_line(payload: Any, **json_kwargs: Any) -> str:
    """Serialize one JSONL row that no line-oriented reader can split."""
    options: dict[str, Any] = {"ensure_ascii": False, **json_kwargs}
    line = json.dumps(payload, **options)
    for separator in _LINE_SEPARATORS:
        line = line.replace(separator, f"\\u{ord(separator):04x}")
    return line
