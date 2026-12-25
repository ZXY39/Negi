# memory_update

Queue a durable long-term memory request in natural language.

## Must Use

- The user explicitly asks the system to remember, revise, or forget a stable rule, preference, default, identity detail, or project fact.
- The current turn establishes a durable memory the user expects to persist across later sessions.

## Input

- `content`: the raw memory request about the resident block, for example: `以后回复先给结论` or `忘掉我喜欢简洁回答这条偏好`.
- `retired_content` + `retired_memory_ids`: a request about memories that already left the resident block. The ids come from `retired_memory_id` in a `memory_search` answer; say in `retired_content` what to revise in them or why one of them goes.
- Fill at least one side. When the resident block and retired memories both need a change, make two calls.

## Where the change lands

- Omit the optional `scope` to let the memory agent choose among the caller's accessible domains.
- Use `scope="global"` for shared memory and `scope="private"` for the originating session. Tasks share that session’s private memory. Isolation forces private writes and the tool warns when it redirects a global request. A retired id must belong to an accessible domain within the selected scope.

## Important Rules

- Do not send temporary runtime state, processing markers, pause/resume control text, or speculative guesses.
- In a group session, any member's message can justify an update to that group's memory block. Decide by content, not by sender.
- Do not edit `memory/` files yourself; all memory changes go through this tool.
- In the node lane this tool is available on task root nodes only: child nodes never see it, so anything they need must be written into their task description or referenced by note name.
- One call can describe any number of memory changes; do not fan out into batch calls.
- Ids are only for retired memories, copied from `memory_search`'s `retired_memory_id`. Never invent one, and never pass an id for a resident row - the search does not hand one out. An id whose memory already came back to the resident block is queued as an ordinary resident change.
- The memory agent will decide the final compact `MEMORY.md` wording and whether a detailed note file is needed.
