# Design: reports name the Quipu entities the work used

A job's tool log shows which Quipu entities its session **read**. It does not
show which ones the work **used**. An entity-suggestion model trained only on
reads learns "was shown", not "helped". This page specifies how a job's end
report, and later a work item's close, carry a short list of the entities the
work relied on, and where st stores that list so the entity-use exporter can
emit `how = used` rows.

## Why the job writes it

The Desire Path investigation looked at whether dp could supply this label from
what it already records. It cannot. The report is the input of the report
command, and dp drops tool inputs. dp can **check** a list: over 116 job
reports it found that about 20% of the entities a report named appeared in none
of the session's stored tool responses. dp cannot **produce** the list, because
reading is not using. So there is no second capture next to dp. The job writes
the list, st stores it, and dp can check it later by exact match.

## The block

The report summary ends with one fenced block:

````text
```entities-used
http://example.org/ontology/SomeRuling decided-by
<https://example.org/ontology/Constraint#x> constrained-by
SomeLocalName reused
```
````

- **One line per entity**: `<entity> <role>`, separated by whitespace.
- **Entity**: an exact IRI (`http://` or `https://`, with or without angle
  brackets) or an exact local name, with no spaces. dp and the exporter match
  either one by exact string, so prose ("the ruling about X") is rejected.
- **Role**: exactly one of the following.
  - `decided-by`: the entity settled a choice in the work.
  - `constrained-by`: the entity limited what the work could do.
  - `reused`: the work reused the entity's content or result.
  - `corrected`: the work found the entity wrong or stale.
- **At most ten entries.** Past ten, st keeps the first ten and records the
  excess as a problem. The list names what shaped the work, not everything the
  job read. The block counts within the 1,500-character limit on a summary,
  which a protected job account's mailbox enforces by refusing a longer
  report, so a block counted apart would cost the job its ending. Ten full
  IRIs take about 800 characters; ten exact local names take about 400. The
  briefing therefore tells the job to keep the whole summary, block included,
  under 1,500 characters, to prefer exact local names or short IRIs, and to
  shorten its prose before it drops an entry.
- **An explicit empty list** is the single line `none`. A missing block is
  never taken to mean "none": it is recorded as missing.

The briefing of every task and review job (including the slim OpenCode task
prompt) asks for this block. Other job kinds (triage, merge, apply, dream) are
not asked for it, and st does not warn about them.

A review with a review scope has its own summary format, in which every line
after the follow-ups heading is a finding. The block may stand anywhere in such
a summary: st removes it before it reads the scope format, so the block never
counts as a malformed finding and never refuses the verdict.

## Where st stores it

When a job reports (`st agent spawn --report`), st parses the summary and
stores the result on the job record, next to the summary it came from:

```json
"result": {
  "verdict": "done",
  "summary": "...",
  "entities_used": {
    "state": "listed",
    "entities": [
      {"entity": "http://example.org/ontology/SomeRuling", "form": "iri", "role": "decided-by"}
    ],
    "problems": []
  }
}
```

`state` takes one of four values:

- `listed`: at least one valid entry.
- `none`: the explicit empty list.
- `missing`: the summary has no block.
- `invalid`: the block has no valid entry.

Malformed lines are dropped and named in `problems`, so a partly valid block
still yields its valid rows. Only a report ending is parsed. A timeout,
teardown or launch failure has no words from the job, so it stores no
`entities_used`, and the exporter can tell "not reported" from "reported
missing".

The exporter reads `result.entities_used.entities` from the job record and
writes one `entity_use` row per entry. The row carries `how = used`,
`source = report`, and the entry's role. The seed, job and attempt come from
the job record. The verbatim summary is kept as well, so a parser change can be
replayed over past records.

## The seed-close counterpart

A crew member who closes a work item writes the same fenced block in the close
reason (`st work item close --reason-file`, or the tracker's own close). The
tracker stores the close reason verbatim, so the exporter runs the same parser
(`shantytown.entities_used.parse`) over it. `st work item close` runs that
parser over the close reason after the close is verified and prints the same
kind of warning line when the block is missing or malformed. It never refuses
the close, and a dry run prints nothing. A close made with the tracker's own
command bypasses st and gets no warning; the exporter still parses its stored
reason.

## Enforcement

st **warns and never refuses**. A report with a missing, invalid or partly
malformed block is accepted. st prints one warning line to the reporting job,
and the parsed state is recorded. A protected job account's report is queued through
its mailbox and stored by the controller; st prints the same warning to the job
once the report is queued. The chosen defaults:

1. **Warn for two weeks** from the release that ships this.
2. **Measure the share** of task and review reports whose `entities_used.state`
   is `listed` or `none`, and separately the share that is `listed`. The job
   records hold every value the measurement needs.
3. **Then decide** whether to refuse a report without the block. Refusing
   costs a job its ending if the job forgets, so it waits on a measured
   compliance rate, not on a guess.

All three are two-way doors. Each can change without migrating stored records,
because the summary is kept verbatim.
