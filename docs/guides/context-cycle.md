# Context handoff

Target: first context hint to the new session's first working tool in under
three minutes. A request, clear, or submitted prompt alone is not that result.
Leave an active operation safe and stop or await your own background tasks.
Keep lifecycle, loss, governor, identity and operator holds intact.

Fill this short checkpoint in a private file. Use pointers rather than copying
logs or session history; write `none` or `UNKNOWN` when appropriate.

```text
<item>: <current state and exact next action>
Landed: <commit/PR and verified state; distinguish installed/running>
Local: <worktree, branch, dirty/unpublished work and evidence paths>
Decisions: <decided constraints and holds; no invented authority>
Next: <one exact command/action and its success check>
Rollback: <reversal or recovery; owned background tasks; pending outcomes>
```

Request the handoff in one call; `--checkpoint-file` posts the file to the item.
Do not also run a separate item-comment command for the same checkpoint.

```sh
st agent cycle --self --checkpoint-file <notes> --checkpoint-bead <id> --quipu-node <existing-node>
```

Use an existing graph node you verified, or the documented
`--no-graph-context '<why unavailable>'` option when no graph context applies.
End the turn once the request is accepted. Do not replace a pending request
merely because it has not run yet; read its refusal and preserve it. Do not use
`/clear` or discard local work to bypass a refusal.

Measure each leg separately: first hint, checkpoint tool start/completion,
request acceptance, cycle execution, fresh session startup, and first working
tool. Retried requests belong to the same episode, not separate successful
cycles. Unknown endpoints stay unknown. Keep host and session identity with
measurements so samples from different machines cannot be conflated.

A refused attempt ends its active request. The checkpoint and refusal move to
`notify/cycle-retries.json`, one record per agent, so a refusal never holds that
agent's ready-work feed. Tend retries the retained checkpoint; a newer request
replaces it, and `st agent cycle <agent> --cancel` cancels both active and retry
state. Each refusal is delivered to the agent, repeating no more than every
30 minutes while unchanged. Git fetch timeouts are recorded as refusals too.

An idle background-shell hold gets one pass of grace (two when Codex shell
ownership is unknown). After that, only a **soft** context cycle may proceed:
it preserves the process and records the previous refusal in the resume brief.
A replacement cycle still requires the shell to finish. Busy panes, nonempty
input, stop intent and the unsaved-work loss guard still block a cycle. Bundle
custody receipt errors are warnings in the checkpoint, not a separate cycle
gate; they never authorize loss of unpushed work.

Tend also wakes live, idle crew on their admitted ranked plate each tick,
including a continuation of an unblocked active item. An unchanged idle pane
is retried next tick and escalated after three wake attempts. Only the exact
feedback-draft panel (`1 to review`, `2 to send`, `0 to dismiss`) is dismissed;
permission prompts and arbitrary pickers are left alone. Ephemeral jobs,
operator stops, holds and governor exclusions are not wake targets.

The retained ready-crew census exports
`shantytown_crew_idle_ready_over_15m` and a freshness/coverage gauge
`shantytown_crew_idle_ready_census_complete` through the existing configured
metrics gateway. No per-item metric labels are added. A sustained idle episode
pages the administrator, with a 30-minute reminder bound. Unknown or stale
census data does not report zero idle crew. Production acceptance still needs
a natural post-install tick and the 24-hour idle/refusal-age observation.
