# Worked example for the [weekly checklist](SKILL.md)

All records below are synthetic. The current sprint runs May 6–12, 2030.
On May 10 we draft May 13–19 (inclusive, UTC). Repeat on May 17 for May 20–26.

## Reject

“Current jobs: retry export, tune search.” Even with owners and dates this
misses a roadmap outcome, hides a hold and gives no evidence of capacity.

## Review draft

The May 10 09:00 UTC snapshot of the approved May roadmap ranks reliable
exports before faster search and requires keyboard access for both. The
same cutoff's backlog has three open epics. The May 9 release log confirms
the retry fix shipped. The replay log covers only 8 of 10 failure cases.
Search has no baseline because its sample is awaiting clearance. The
keyboard audit found one unreachable control and no corresponding task.
Propose a focus fix for owner approval. It is outside the existing counts.

| Rank | Epic | Priority | Lane | Owner | May dates | Dependencies | Done/total children | Decision | Days |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | Export | P0 | Data | Release lead | 13–14 | Shipped retry fix | 2/3 | Commit proof | 2 |
| 2 | Keyboard | P1 | Web | UI lead | 13–15 | Fix approval by May 12 | 0/1 | Stretch delivery and proof | 3 |
| 3 | Search | P1 | Data | Query lead | Review 16 | Cleared sample | 1/4 | Omit on hold | 0 |

- Export exits with 10/10 passing replays in the archived run. No repeat shipment.
- Keyboard exits with the fix released and zero unreachable controls in a
  repeat audit. Omit if approval slips.
- Search exits with p95 below 200 ms on the cleared sample and a saved
  comparison. The data owner must lift the hold before benchmarking.

Data reports five person-days less three for support, leaving two for
Export. Web reports four less one for maintenance, leaving three including
stretch. No spare Data time can cover Search even if clearance arrives.

The sprint owner reviewed the draft May 11 and retained the approval
condition. Local Pages handoff for May 12 to the page editor includes
`2030-05-13-plan.html`, its proposed index entry, review notes and the
open decision. Publication remains pending.

## Private review exercise

Keep this synthetic worksheet separate from the page. At the May 10
cutoff the private snapshot supplies these records for the Export proof
packet (Release lead, 10/10 replays by May 14).

- `https://example.invalid/plan/export` assigns the remaining replays to proof-a.
- `https://example.invalid/orders/replay` is an active Directive naming proof-a.
- `https://example.invalid/runs/baseline` records 8/10 for proof-a.

Suppose proof-b could fill the same two-day Data slot at the same P0,
deadline and roadmap milestone. Its verified plan lists routine coverage.
With no directive link it scores 0, so proof-a (+1) wins. If both have
verified directives, both score +1 and proof-a wins by ID. A second
directive for proof-b adds nothing. Even a directive for Search cannot
lift the sample hold.

For proof-a, inspect these launch arguments offline. The item takes the
fourth slot automatically.

```text
--item proof-a
--quipu-node https://example.invalid/plan/export
--quipu-node https://example.invalid/orders/replay
--quipu-node https://example.invalid/runs/baseline
```

For Keyboard, the audit title alone gives no verified source IRI.
Mark the packet UNKNOWN and ask the UI lead for the exact audit record
and its link to the approved task. Reserve conditional stretch capacity
only. No selection or launch until both approval and evidence arrive.
