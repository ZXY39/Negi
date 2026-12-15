# memory_note

Load the detailed body of a note whose token is already visible in the memory block.

## Must Use

- Before you state a long-term rule, workflow or spec that a memory row points at. A memory entry shows a `note:` line, and that topic is what the current turn needs. A note name that came back from `memory_search` is read the same way.
- The row is the entry only: steps, thresholds and interfaces live in the note body.

## Input

- `ref`: pass the handle printed after the `note:` label, not the label itself. A real note file name also resolves, with or without `.md`.
- `refs`: pass several handles or real note names to read them in one call. The result is `{notes, errors}`; one failed ref does not discard the others.

## Do Not Use

- Guessing a note token that is not visible in the current memory snapshot.
- Writing, revising, or forgetting memory (that is `memory_update`).
