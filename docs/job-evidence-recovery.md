# Recover job evidence

A sprint lead might receive this [ephemeral job](ephemeral-agents.md) notice
(all identifiers here are fictitious).

```text
demo-42 example/widgets#17 eph-task-sample-101 done (item record UNKNOWN, inspect ledger)
```

Keep the `done` verdict. The notice says the controller could not confirm
recording the result on the tracker. A write can land even if its reply times
out. **Do not redispatch the job, replay its report, create another child,
repeat a comment or close the parent.** First establish which records exist.

## Read the job and parent

Use the same installation and board that handled the job. Keep ledger data
private. This read selects the exact job name and parent from live and recent
jobs and queued tickets. It fails unless one matching result is available.

```bash
set -o pipefail
st agent spawn --list --json |
  jq -e '[.[] | select(.name == "eph-task-sample-101" and .item == "demo-42")]
    | if length == 1 and .[0].result.verdict != null then
        .[0] | {name, job, item, repo, pr, head, result, end_publication,
                publication, publication_binding, report_evidence, item_statement}
      else error("job result UNKNOWN") end'
```

For this example, check that `job` is `task`, the verdict is `done` and the
published ending names PR 17 in `example/widgets` at commit
`0123456789abcdef0123456789abcdef01234567`. Compare the full head with the
report. For older jobs check the verified publication, then the launch binding.
A launch head alone cannot prove a new push. A local commit or a later PR tip
cannot substitute for the reported commit.

```bash
st work item show demo-42 --result-json
```

Check the returned ID, status and PR reference. Look for a child ID in
`report_evidence.item`, an `Evidence:` pointer or the board's read-only
parent history and child list. Include **closed** children. Some item views
omit relationships or comments. Use an authorized exact board read for
missing details. Never infer a child ID from numbering.

## Interpret the receipt

The controller saves `creating` before writing the full report as a closed
child. After reading it back, it saves `created` with the child ID. It saves
`posting` before commenting on the parent and `posted` after acknowledgement.
An exception can leave `unknown` at either write. A retained child ID helps
locate the report even when the summary is uncertain. A missing ID cannot
rule out a successful create. The notice can omit the ID when recording is
unconfirmed.

### A closed child already exists

Suppose the receipt says `{"state":"unknown","kind":"child","item":"demo-73"}`,
or the parent lists `Ephemeral run result: eph-task-sample-101` as `demo-73`.
Read that exact candidate.

```bash
st work item show demo-73 --result-json
```

Verify a distinct, closed `demo-73` linked to parent `demo-42`. Match its
description against the ledger's job name, verdict, report text and publication
details, including the repository, PR and full commit above. A title alone
is insufficient. Reuse the verified child as evidence. Check the parent for
the matching summary and pointer separately. If unconfirmed, leave summary
delivery UNKNOWN even though the report is safe.

### Only the parent PR link is visible

Suppose `demo-42` is `in_review` with a link to `example/widgets#17` and
the receipt is `{"state":"unknown","kind":"child"}`. Item settlement can
record a PR independently of report delivery. Even a settlement comment with
a pointer needs child verification. If a complete read finds no matching
child, report **no matching evidence found** with the scope of that read.
This does not establish job failure or authorize another write.

For either outcome, leave failed, partial, conflicting or ambiguous reads
UNKNOWN. Hand unresolved cases to the controller owner with the job name,
parent, repository, PR, full head, receipt state and exactly which reads
succeeded or remain unproven. Keep existing holds and ownership intact.
The normal settlement and merge checks decide closure. A closed report
records a finished run, and a PR link alone cannot prove a merge.

## Alert investigations require stronger proof

The alert owner stays open. For alert jobs and bound triage, the controller
must verify the original job, request and episode binding and prove the same
board used at admission. It must read the exact parent and a distinct,
closed, unassigned child with a verified parent edge and the exact description
(`Investigate alert episode <request_id>`, a newline and the full report).
Recovery from `created` requires fresh verification before the summary can
go through the proven board writer. If any proof is missing, keep delivery
UNKNOWN. Do not substitute a generic comment, forward the report or advertise
an unverified child.
