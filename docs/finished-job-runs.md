# Recording finished jobs

Publishing is off by default. Set `SHANTY_RECORD_JOB_RUNS=1` in the finishing
controller's environment only after installing a Camayoc CLI that supports
`cy record workflow-run` and the jobs pack's `st:` AgentTypes. The controller
must be able to read the same Shuttle state directory as the signer. Leave the
flag unset to disable publication. No historical replay or scheduler is added.

After the job reaches a terminal Shuttle state, the controller sends the recorded
verdict, job kind, AgentType, item, repository, commit, turns and elapsed seconds
through Camayoc. The commit comes from the end publication, leased head or
worktree base, in that order. Turns use the terminal count when available,
otherwise the job's stop counter. The elapsed time spans spawn to first result.
The start timestamp comes from Shuttle and selects the monthly graph. The
evidence digest is SHA-256 of the exact signed start and transition JSONL lines
for this run, including line endings in append order. A pinned definition digest
is a separate field. The reader checks the recorded path and state against the
ledger. Cryptographic verification remains Shuttle's responsibility.

Camayoc represents the verdict as the run's outcome. It owns the subject, types,
graph and write policy. For pinned runs, the
controller checks `cy record workflow-run --help` before writing. If the CLI
advertises `--pinned-start`, the controller passes the original signed start
JSON alongside the definition digest. Older versions receive only the digest
for the pin. A signed start longer than 131072 characters skips pinned
publication with a warning. The controller never logs the signed start or
child diagnostics.
Missing evidence logs a warning and skips publication. A per-run lock and a
durable `shuttle_run.workflow_record` marker prevent the report and teardown
paths from submitting twice. A confirmed record reads `recorded` or `unchanged`.
An interrupted, refused or timed-out write leaves `unconfirmed`. Inspect that
exact run in the start-month graph before considering recovery. Job notification
and teardown continue regardless of the writer result.
