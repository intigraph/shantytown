# Serial landing after approval

For `intigraph/quipu`, the shared gate refuses to arm unless the native
merge queue is empty, the latest main merge is serving, and that serving process
has been stable for at least 35 minutes. An existing operator merge hold also
refuses admission. Missing credentials, incomplete queue coverage, stale metrics,
identity drift and other UNKNOWN results become `approved-waiting`.

The reader uses GitHub main/associated-PR and mergeQueue reads, the service's
`/version` git SHA, and Prometheus `process_start_time_seconds{job="quipu"}`.
It brackets the reads with main and served SHA checks. A fresh scrape may still
belong to the previous process, so age alone never admits. The gate persists its
first observed SHA/start pair under the existing lock, requires that pair to
remain witnessed for 35 minutes, and requires the actual scrape timestamp to be
later than that observation. The process-start value must also equal fresh direct `/metrics` reads from the
same serving origin, bracketed by `/version`. The direct read streams the
exposition line by line and stops at the unlabelled `process_start_time_seconds`
series, so a large body (live Quipu serves well over 1 MiB) is not refused. It
stops at a hard 8 MiB bound; a body that exceeds it, an unparseable value or a
duplicate sample is UNKNOWN. This prevents a mature witness
from accepting an old cached scrape after a same-SHA restart. Missing or
mismatched direct evidence waits; a witness alone is insufficient. A changed
SHA or start resets the witness. Initial
or missing witness remains waiting; this conservatively covers the five-minute
settle plus thirty-minute watch. Preview reads never persist a witness. Metrics credentials use the existing private
`ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE` setting with the Basic user name in
`ST_GOVERNOR_PUSHGATEWAY_USER`; either unset holds admission. No new credential or trust root is
created. The existing hold is selected by `SHANTY_SERIAL_HOLD_FILE`.
`QUIPU_SERVER` and `SHANTY_SERIAL_METRICS_URL` supply service coordinates; missing
coordinates hold admission. Deployment configuration stays in the private repo.

Ordinary approval, veto, head, classifier and repository checks still run first.
Both arming paths call the same installed function. A deployment-local lock and
exact PR/head/base reservation precede the remote effect, so concurrent callers
and lost replies cannot arm a second head. An exact subsequent merged-PR and
served observation releases that reservation. A closed-unmerged reservation
without a terminal reader observation remains held for operator reconciliation.

By default, waiting heads require manual admission. Set
`SHANTY_SERIAL_AUTO_ENQUEUE=1` for the arming callers and the PR event drain
to enable ranked admission. Unset it to return to manual admission. Existing
reservations and holds remain in force.

With this setting, new approvals join the waiting list even when the gate is
open. Each non-preview event drain considers the retained heads, including on
an empty event stream. It orders eligible heads by item priority (lowest number
first), then oldest latest approval, then lowest PR number. The latest ephemeral
verdict must approve the current head, with no outstanding change request.
When Quipu's `repo_review_mode` for the repository is `none`, no approval is
required: the drain applies the same `none` rule the arming gate uses. The
outside-author, change-request and hold refusals, and every check below, still
apply. Any other or unreadable mode requires the approval.
The PR must be clean with green required checks. Holds, release branches,
changes under `.github/` and dequeued heads require separate handling.
An unknown read stops selection. Skip messages identify the failed stage.
A machine failure affects all waiting heads. Check any named missing settings
in the drain environment. If no merged PR matches main, verify that GitHub
associates the exact main commit with a merged PR targeting this repository's
main branch. An inspection failure names the PR that interrupted ranking.
The drain retains the waiting heads for a later retry. The drain logs decisions with PR and head,
rechecks the winner under the serial lock and requests at most one admission
with `--match-head-commit`. Other repositories are unchanged.

The periodic publisher delegates Quipu arming to the installed shared gate and
requires its versioned, exact-head receipt. A missing or older counterpart never
falls back to a direct writer. Both source changes require normal reviewed
installation before acceptance; source tests alone do not prove live behavior.
