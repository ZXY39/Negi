# memory_update

Queue a durable long-term memory request in natural language.

## Must Use

- The user explicitly asks the system to remember, revise, or forget a stable rule, preference, default, identity detail, or project fact.
- The current turn establishes a durable memory the user expects to persist across later sessions.

## Input

- `content`: the raw memory request about the resident block, for example: `以后回复先给结论` or `忘掉我喜欢简洁回答这条偏好`.
- `retired_content` + `retired_memory_ids`: a request about memories that already left the resident block. The ids come from `retired_memory_id` in a `memory_search` answer; say in `retired_content` what to revise in them or why one of them goes.
- `scope`: `global` or `private`. Required on every call.
- Fill at least one side. When the resident block and retired memories both need a change, make two calls.

## Choosing `scope`

- `global` — content any session or task can reuse; this is the shared default.
- `private` — content only the current session or task can use: once shared, or once the task ends, it means nothing. Typical cases: a temporary id or address, or a workaround that only helps the current task.
- Judge by the memory itself, not by who said it: a rule the operator wants every session to follow is `global`; a fact that only makes sense inside this conversation, this group or this task is `private`.
- In a session that is isolated from global memory, this argument has no effect: whatever you pass, the change lands in that session's private memory. The tool result says so when it happens.

## Important Rules

- Do not send temporary runtime state, processing markers, pause/resume control text, or speculative guesses.
- In a group session, any member's message can justify an update to that group's memory block; it never updates the operator's local long-term memory. Decide by content, not by sender.
- Do not edit `memory/` files yourself; all memory changes go through this tool.
- In the node lane this tool is available on task root nodes only: child nodes never see it, so anything they need must be written into their task description or referenced by note name.
- One call can describe any number of memory changes; do not fan out into batch calls.
- Ids are only for retired memories, copied from `memory_search`'s `retired_memory_id`. Never invent one, and never pass an id for a resident row - the search does not hand one out. An id whose memory already came back to the resident block is queued as an ordinary resident change.
- The memory agent will decide the final compact `MEMORY.md` wording and whether a detailed note file is needed.
