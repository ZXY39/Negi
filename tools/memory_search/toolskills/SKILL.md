# memory_search

Find memories that already left the resident block, and notes that may hold the detail,
by keyword. It only searches what the caller can read.

## Must Use

- Before answering from general knowledge on something a past session may have recorded.
- When the resident block carries nothing on the topic but the keyword list in context
  looks close.

## Input

- `keywords`: one to eight literal terms, case-insensitive, no regex. A keyword from the
  context list that fits exactly goes in unchanged - that exact word is what brings its
  memory back. Otherwise pass divergent words: synonyms, Chinese and English spellings,
  broader and narrower terms.
- `offset`: skip hits in both sections; page with `next_offset`.

## Output

- `memories`: retired rows, whole body, `at` date, `note` when the row owns one, and
  `via: "keyword"` when the row's own keyword matched.
- `notes`: note name, one hit snippet, `matched` (keywords hit) and `hits` (occurrences).
  A note already named by a returned memory is not repeated here.
- `searched`: how many retired rows and notes were scanned, so an empty answer means the
  library was covered rather than skipped.

## Do Not Use

- Retrying with reworded keywords after an empty answer, or inspecting the machine
  instead: an empty answer means answer from general knowledge and say so.
- Reading a note whose name you already have - that is `memory_note`.
- Paging before narrowing: many hits mean the keywords are too wide.
