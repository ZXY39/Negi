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

- There is no domain argument. Say what should be remembered, revised or forgotten; the memory agent reads the same memory this session sees and picks the memory domain itself.
- Say the scope in words when it matters: a rule the operator wants every session to follow is shared; a fact that only makes sense inside this conversation, this group or this task belongs to that conversation only. The agent decides from the request and the memory it can read.

## Important Rules

- Do not send temporary runtime state, processing markers, pause/resume control text, or speculative guesses.
- In a group session, any member's message can justify an update to that group's memory block; it never updates the operator's local long-term memory. Decide by content, not by sender.
- Do not edit `memory/` files yourself; all memory changes go through this tool.
- In the node lane this tool is available on task root nodes only: child nodes never see it, so anything they need must be written into their task description or referenced by note name.
- One call can describe any number of memory changes; do not fan out into batch calls.
- Ids are only for retired memories, copied from `memory_search`'s `retired_memory_id`. Never invent one, and never pass an id for a resident row - the search does not hand one out. An id whose memory already came back to the resident block is queued as an ordinary resident change.
- The memory agent will decide the final compact `MEMORY.md` wording and whether a detailed note file is needed.
