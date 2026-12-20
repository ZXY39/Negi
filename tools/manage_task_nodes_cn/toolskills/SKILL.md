# manage_task_nodes

Use this CEO-only task runtime tool to control task nodes: resume, fail, succeed,
or keep paused nodes, and pause running ones. It is the entry point for acting
on `task_node_error` (error-pause) decisions.

Actions:

- `resume`: continue an actually paused node from its persisted runtime frame.
  Read the per-node result instead of assuming success (see the result contract
  below). `queued` is not a failure: the durable intent is recorded and the next
  task pickup must consume it; confirm with `task_progress`.
- `keep_paused`: keep the node paused and include a concrete reason in `remark`.
- `fail`: mark an actually paused node failed so its parent pipeline can continue.
  Failing an **acceptance** node is rejected with
  `acceptance_fail_does_not_settle_task`: a verifier failure is not a verdict and
  does not settle the task. The refusal carries the exits for that node in its
  `hint`: resume the verifier, and if that is impossible,
  fail the inspected execution node — on a root final acceptance the same hint
  reads fail the inspected execution node, or cancel the task.
- `success`: close actually paused nodes as successful — use it when the work is
  really finished but the task cannot finish on its own. On an execution node it
  is a normal successful terminal (the parent receives `child_final` and the task
  finishes; the last valid output is kept). On an **acceptance** node it is a
  **manual pass**: the verifier verdict is recorded as accepted, the inspected
  execution node is finalized successful, and a root final acceptance is recorded
  as passed — the task therefore ends as success even though the verifier itself
  never ran. That bypasses real verification, so the decision is written to the
  node's `metadata.manual_success` (remark included). Successing a verifier whose
  inspected execution node already failed is rejected with
  `inspected_node_failed`.
- `pause`: **stop that branch**. This is the important one: `pause` stops the
  whole subtree rooted at the node — the target and every descendant get the
  pause request in the same call, which is exactly what the operator's UI does
  when "also pause all child nodes" is ticked. Do not reason about a pause as
  "one node got a flag": its children stop too, at their next safe boundary,
  and their queued tool jobs are cancelled. Pausing a parent and letting its
  children run is the exception — it requires `cascade=false` and is reported
  back as `descendants_still_running`; in that shape the children's results pile
  up unread in the paused parent's mailbox until someone resumes it. The receipt
  of the default (cascading) pause carries `paused_subtree_count` and
  `paused_subtree_node_ids`, so state the covered size instead of guessing.

## Resume result contract

`resume` returns `items[]` with one result per node. Do not read `resumed` as
"the pause flag was cleared" — it means an executor is alive (or was just
created) for that node.

| result | meaning |
| --- | --- |
| `resumed` | A live executor exists; the node should make progress. |
| `queued` | A durable resume intent was recorded. The next task pickup consumes it; this is not a failure and needs no re-click. Verify with `task_progress` (fresh active frame or new model calls) before telling the user it is running. |
| `deferred` | The pause flag is cleared, but the node sits at a designed stop (`waiting_acceptance`, `waiting_explicit`). Its existing wake source continues it; do not keep clicking resume. |
| `entry_settled` | The parent already read this spawn round as failed; reviving it would not be adopted. Let the parent re-spawn or control the parent instead. |
| `task_paused` / `task_terminal` / `cancel_requested` | The task-level gate refuses to start work. |
| `not_found` / `conflict (node_terminal, node_not_paused)` | Existing validation conflicts. |

In web mode the call waits for the worker command result (bounded); when the
worker does not report back in time every node comes back as `queued` with a
`command_id`. When `resumed` is absent, say "已排队/已记录，等待执行器确认",
not "已恢复".

`remark` is one batch-wide annotation shared by all entries of the call: the
failure reason for `fail`, the manual-pass note for `success` (also its terminal
summary when the node has no output), the registration remark for `keep_paused`
(required there), the annotation for `pause`. Per-entry remarks are not
supported — split into separate calls if different reasons matter.

## Paused-node reminder in the receipt

Every successful receipt carries a `paused_nodes` block while the task is still
`in_progress` and at least one non-terminal node is paused — except right after a
`pause` / `keep_paused` call. It groups the paused nodes by `pause_reason` (at
most 5 ids per group, remarks only for `error` / `manual`, clipped) plus a
`notice` string.

Paused nodes never resume themselves: notice re-dispatch, wait-graph wakes and the
acceptance handshake all skip them, so a paused verifier means the task cannot
settle. The block states facts and the exit for each reason — it is not an
instruction to resume. `manual` pauses belong to the operator and `error` pauses
may re-hit the same failure: confirm with the user before resuming those. `task`
means the task itself is paused — node-level resume is refused with `task_paused`,
resume the task instead. When the block lists nodes you did not expect, read
`task_progress` before acting.

## Call shapes (mutually exclusive)

1. Single-action batch: `node_ids` + one `action` for all of them, optional
   `cascade`. Without cascade, nodes are checked independently — a conflict on
   one node does not block valid actions for the rest. With `cascade=true` the
   call becomes an atomic validated batch (see below). **`pause` defaults to
   cascade**, so a plain `pause` batch is atomic too; say `cascade=false` only
   when you really want single-node pauses.
2. `targets`: a list of `{node_id, action, cascade?}` entries — one atomic call
   that can mix actions (e.g. pause subtree a while failing subtree b). Entries
   omitting `cascade` inherit the top-level `cascade` flag; if that is omitted
   too, the action decides (`pause` cascades, the rest do not).
3. Task-level: `task_id` + `action`, with no `node_ids` and no `targets`.

## Node actions vs the task

Node actions only do nodes; the task-level shape is the only way to move the
task itself:

```
manage_task_nodes(task_id="task:abc", action="pause")                    # pauses the task
manage_task_nodes(task_id="task:abc", node_ids=["node:root"], action="pause", cascade=True)
                                                                         # pauses nodes, task keeps running
```

- `pause` / `resume` with no `node_ids` and no `targets` go through the
  task-level implementation: the task shows as Paused in the task hall, stops
  being scheduled, and in-flight nodes are suspended. This is the **only** way
  to pause or resume a task; there is no root-node shortcut.
- Pausing the task root with `cascade=true` pauses the whole node tree but
  leaves the task running (the hall still shows 进行中; the tree shows the
  paused nodes). Resuming the root likewise only resumes nodes.
- While the task is paused, `resume` on any node (including the root) is refused
  with `task_paused`. Resume the task first, then resume nodes if needed.
- A whole-task `fail` terminates the entire task as failed (the two-step recipe
  below still applies: pause the nodes first, then fail).
- A whole-task `success` closes the entire tree as successful — the task ends as
  success. Same pause-first recipe; a broken verifier included in the tree is
  recorded as a manual pass. Use it only when the work is genuinely complete.
- A whole-task `keep_paused` still requires a non-empty `remark`.
- An explicit empty `targets` array is rejected rather than treated as
  task-level — omit `targets` entirely to mean the task itself.

Messages never lift a pause: delivering a message to a paused node just lands
mail; only the explicit `resume` actions above clear the pause flag.

## Cascade (propagate down)

With `cascade=true` the action applies to the whole subtree rooted at the node.
`pause` is the one action whose default is cascade — omitting `cascade` on a
`pause` means the subtree stops, not just the node. Passing the task root node
with `cascade=true` targets the entire node tree (it
does not move the task; see above). The
subtree membership is a snapshot taken at call time: nodes spawned afterwards are
not covered (a paused ancestor defers their dispatch anyway).

Same-action overlaps are auto-merged: in a tree, two subtrees are either disjoint
or nested, so a target whose node/subtree is contained in another target with the
**same action** is absorbed by the covering one and reported in the response
`merged` list (the absorbed target skips its own root validation; its nodes are
covered and reported inside the covering target's results). Only overlaps between
**different** actions reject the batch.

Cascade/targets calls validate the whole batch **before** applying anything.
If validation fails, the entire call is rejected and no node changes. Error codes
(returned as `{"ok": false, "error": ...}`):

| error | meaning | how to fix |
| --- | --- | --- |
| `subtree_overlap` | a node is covered by 2+ targets with **different** actions (e.g. pausing an ancestor while failing its descendant in one batch); `conflicts` lists each covered node id and the claiming targets | each node must belong to exactly one action: drop or restructure the inner entry, or split into two ordered calls |
| `node_not_found` | a target node id does not exist in the task | re-check the ids (e.g. via `task_progress`) |
| `node_terminal` | a target root is already success/failed | nothing to do — the node is finished |
| `node_already_paused` | a non-cascade `pause` target is already paused (cascade pause tolerates an already-paused root: the root is skipped and descendants still receive the pause request) | use cascade, or drop the entry |
| `node_not_paused` | a `resume`/`keep_paused`/`fail`/`success` target root is not paused | pause it first, or target the node that is actually paused |
| `subtree_not_fully_paused` | a cascade `fail`/`success` subtree contains non-terminal descendants that are not paused; `blocking_node_ids` lists them | run the two-step flow below |
| `inspected_node_failed` | a verifier `success` targets an acceptance node whose inspected execution node already failed; passing it would not settle the task | nothing to do — create a new task instead |
| `inspected_node_not_closed` | a verifier `success` targets a verifier whose inspected execution node is still working and has no successful submission | resume the verifier or wait for the delivery to close first |

Within an accepted batch, individual descendants whose state conflicts (terminal,
already paused, not paused) are skipped per node and reported in `items`; they do
not reject the batch.

Cascade `keep_paused` only re-annotates members that are **already paused** (root
plus paused descendants); it never pauses running descendants — use cascade
`pause` for that.

## Closing a whole subtree (fail or success)

Two-step flow, both calls with `cascade=true` on the subtree root:

1. `pause` — flags every non-terminal member immediately; running descendants
   drain at their next safe boundary.
2. `fail` (or `success`) — issue it right after step 1: the gate accepts
   pause-requested (still draining) nodes, so no waiting or polling is needed.

Never bind a terminal action to a subtree whose descendants carry no pause flag —
that batch is rejected with `subtree_not_fully_paused`.

Warnings:

- `fail` or `success` on the task **root** node (with or without cascade) lays
  down the whole task's terminal status: failed for `fail`, success for `success`.
- Cascade `resume` clears pause state for the entire subtree, including
  error-pause registrations and their heartbeat retry tracking for descendants.
  Cascade `pause` never overwrites an already-paused descendant (its original
  `pause_reason=error` registration is preserved).
- `success` on a verifier is a manual pass, not a verification run: it approves
  the delivery as-is. Prefer `resume` on the verifier when a real verdict is
  possible; use `success` only when the user/operator has decided the delivery is
  acceptable and the verifier cannot be revived.
