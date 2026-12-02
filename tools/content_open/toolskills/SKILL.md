# content_open

Read one excerpt from a content target. Resident built-in: call directly, no `load_tool_context` hop.

Provide:
- `ref`: an `artifact:` content ref when you already have one. Refs are system-assigned — reuse one exactly as given by a task event, task/node detail, or a prior content result; never guess or reformat an artifact id.
- `path`: an absolute file path when you need path mode
- `view`: optional `canonical` or `raw`; prefer `canonical`
- Line addressing: `start_line` / `end_line` (1-based) for ordinary multi-line text; `grep -n` gives line numbers directly
- Character addressing: `start_char` / `end_char` (1-based Unicode code points, not bytes) for single-line or oversized content; mutually exclusive with line selectors, which win when both are given (`selector_conflict` reports the discarded char selectors)

If both `ref` and `path` are provided, each target is attempted separately and reported under `targets.ref` / `targets.path`. The overall result can stay `ok: true` while one target failed, so read the per-target `error` instead of only the top-level flag.

## How much each call returns

- **No range params** → from line 1, whole lines up to the line-mode cap of **16000 chars**; never cuts a line in half, so a small file may come back in full.
- **Line range** → same 16000-char line-aligned cap within the range, span capped at 200 lines.
- **Character range** → raw offsets with a higher cap of **128000 chars** (~32K tokens Latin, up to ~64K–85K for Chinese — request only what you need).

On cap the result sets `truncated: true` and appends a notice saying how much was shown vs. remains and how to continue (`start_line=…`, `start_char=…`, or exec). Follow that notice. For MB-scale single-line files prefer `exec` targeted extraction (`jq`/`grep`/python) over paginating.

If you do not know where to look yet, use `content_describe` (sizes/previews) or `content_search` (find the line) first.

## Path mode targets one file

`path` must be an absolute path to a **single existing file**. A directory is rejected with `path is not a file: <dir>` — path mode never walks a tree.
- What a directory holds (names, sizes, mtime, aggregates) -> `filesystem_stat(paths=["<dir>"])`.
- Text across many files under a directory -> `exec` (`Get-ChildItem -Recurse`, `Select-String`).

## Binary targets (PDF, images, xlsx, archives)

Opening a binary target does not return its bytes: the result sets `binary: true` / `content_display_replaced: true`, and `excerpt` is a placeholder (`[二进制文件：name]` / `[图片文件：name]`), not file content. Trust `size_bytes` (real on-disk size) and `mime_type`; `line_count` / `char_count` describe the placeholder only. To check structure (e.g. a `%PDF` header), use `content_search`, which searches raw bytes for binary targets.

To visually inspect a historical image path or image ref, call `content_open`: on multimodal routes the image is attached to the next model request only; on non-multimodal routes the open fails with `非多模态模型无法打开图片`.
