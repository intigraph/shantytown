# Offline review outcomes

Run `python -m shantytown.review_outcomes SNAPSHOT` on a local copy of a
state root containing `ephemeral/`. It prints JSON with one anonymous row per
forge, repository and PR seen in jobs or admitted review and merge evidence.
It reads hot and archived job files and `pr-events.jsonl` once. It sends
nothing and uses no message text. Rows have no stable identifiers.

The drain's `review_rounds` counts distinct admitted heads and
`change_rounds` counts requested-change rounds. Churn notices use comment
and change thresholds. Crew velocity aggregates comments and merges across
a repository. The offline report puts these observations alongside outcomes
at PR scope using the following definitions.

* `admitted_review_rounds` counts distinct review heads admitted by the drain.
  `review_rounds` counts distinct heads with approve or request-changes job
  verdicts, including manual jobs. Each further verdict on a head adds one
  to `repeated_same_head_verdicts`, even if the decision changed.
* `repeated_same_head_comments` counts additional distinct posted comment
  IDs for the same head and verdict. A replay of one receipt counts once
  toward the distinct total. A changed verdict starts a new group. Two
  requests for changes may describe different blockers, so this measures
  repeated posting without comparing text. The count stays unknown unless
  every review verdict has a matching posted controller receipt with an ID
  and at least one verdict exists.
* `optional_followups` sums nonnegative integer `result.optional_followups`
  counts if supplied for every verdict in the snapshot. New scoped reports
  count numbered optional findings, including repeats across reports. Notes
  and filing results do not affect this count. Older reports without counts
  leave it unknown. `blocker_repairs` counts completed
  task jobs recruited for requested changes. It cannot establish that a
  particular finding was fixed.
* `merged` requires a merged verdict, merged landing or execution state, or
  verified terminal merge proof. Queue admission alone is insufficient.
  `post_merge_ci_red` requires an admitted failing branch task on the exact
  verified merge commit, base branch, repository and forge. This is a
  regression signal only. No match cannot establish green CI or causality.

Counts describe the supplied records only. Zero means no matching occurrences
in the observed history. JSON `null` means unknown. Check `sources` for
empty or unreadable inputs. A damaged stream can leave the PR list partial.
