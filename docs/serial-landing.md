# Serial landing after approval

For `intigraph/quipu`, the shared phase-one gate refuses to arm unless the native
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
same serving origin, bracketed by `/version`. This prevents a mature witness
from accepting an old cached scrape after a same-SHA restart. Missing or
mismatched direct evidence waits; a witness alone is insufficient. A changed
SHA or start resets the witness. Initial
or missing witness remains waiting; this conservatively covers the five-minute
settle plus thirty-minute watch. Preview reads never persist a witness. Metrics credentials use the existing private
`ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE` setting. No new credential or trust root is
created. The existing hold is selected by `SHANTY_SERIAL_HOLD_FILE`.
`QUIPU_SERVER` and `SHANTY_SERIAL_METRICS_URL` supply service coordinates; missing
coordinates hold admission. Deployment configuration stays in the private repo.

Ordinary approval, veto, head, classifier and repository checks still run first.
Both arming paths call the same installed function. A deployment-local lock and
exact PR/head/base reservation precede the remote effect, so concurrent callers
and lost replies cannot arm a second head. An exact subsequent merged-PR and
served observation releases that reservation. A closed-unmerged reservation
without a terminal reader observation remains held for operator reconciliation.

Waiting heads are retained but **never automatically retried or enqueued** in
phase one. The event is settled as waiting, and later approval/publisher retries
cannot release that exact head. Dearing's manual go remains the enqueue path.
There is no time-of-day CD window. Structured watch receipts and ranked automatic
drain belong to a separate phase-two item. Other repositories are unchanged.

The periodic publisher delegates Quipu arming to the installed shared gate and
requires its versioned, exact-head receipt. A missing or older counterpart never
falls back to a direct writer. Both source changes require normal reviewed
installation before acceptance; source tests alone do not prove live behavior.
