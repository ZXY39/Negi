# content_search

Search one content target for a string or pattern. Resident built-in: call directly, no `load_tool_context` hop.

Provide:
- `query`: required search string
- `ref`: an `artifact:` content ref when you already have one. Refs are system-assigned — reuse one exactly as given by a task event, task/node detail, or a prior content result; never guess or reformat an artifact id.
- `path`: an absolute file path when you need path mode
- `view`: optional `canonical` or `raw`; prefer `canonical`
- `limit`, `before`, `after`: optional search window controls

Search first, then open only the relevant excerpt with `content_open` instead of requesting the full body.

If both `ref` and `path` are provided, each target is attempted separately and reported under `targets.ref` / `targets.path`. The overall result can stay `ok: true` while one target failed, so read the per-target `error` instead of only the top-level flag.

## Path mode targets one file

`path` must be an absolute path to a **single existing file**. A directory is rejected with `path is not a file: <dir>` — path mode never walks a tree.
- What a directory holds (names, sizes, mtime, aggregates) -> `filesystem_stat(paths=["<dir>"])`.
- Text across many files under a directory -> `exec` (`Get-ChildItem -Recurse`, `Select-String`).

## Binary targets (PDF, images, xlsx, archives)

For a binary target the search runs over **raw bytes** (its text view is only a placeholder, so a text search would always miss). The result then carries `byte_level: true`, `binary: true`, `size_bytes` (real on-disk size), `line_count` / `char_count` = 0, and hits with `byte_offset` (0-based byte position) + `preview` (context bytes, non-printables shown as `.`). Byte-level search is how you verify binary structure cheaply — e.g. `query: "%PDF"` returns a hit at `byte_offset: 0` for a real PDF. Absence of a hit is meaningful only with `byte_level: true`.
