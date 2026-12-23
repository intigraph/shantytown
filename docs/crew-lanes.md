# Crew lane vocabulary and delivery

`CrewLane` describes a crew execution lane owning workstreams. It is separate
from the Seeds `now/next/later` field, governor harness lanes and agent trait
axes. It does not register a live stored query or claim that live lane records exist.

The persistent vocabulary and `CrewLaneShape` are in
`knowledge/crew-lane.shapes.ttl`. The stored query source is
`../queries/crew-lanes-v1.ttl`, named `crew_lanes`. It returns lane IRI, name,
lead, selector label, epic, priority band, minimum capacity share, executor,
unattended threshold and directive source. Optional patterns deliberately keep
incomplete typed records visible. Consumers must treat failed, empty, incomplete
or truncated reads as UNKNOWN, and refuse action. They must also reject multiple
values for singleton fields and conflicting selectors.

Before registering the query, export `SHANTY_ONTO_NS` with the graph's existing
ontology base and render the template from the repository root.

```bash
python3 scripts/publish_repository_share.py --render-query queries/crew-lanes-v1.ttl
```

The same command renders `queries/repo-review-mode.rq`. The share builder
renders its own query automatically.

Every field is required exactly once in persisted records. Writers materialize
the executor default `ephemeral-codex` and unattended threshold default `8` hours;
SHACL defaults are annotations, not automatic insertion. Shares are decimals
between zero and one. Bands are `milestone`, `normal` or `never-starved`;
executors are `ephemeral-codex` or `crew`. Lead, epic and directive source are
IRIs; leads must resolve to `CrewMember` and epics to `WorkItem` in the
validation graph. Epic IRIs use the deployment's configured ontology namespace,
`SHANTY_ONTO_NS` (for example `http://shantytown.example/ontology/`). Names and selector labels are nonempty
strings; selectors start `lane:`.

The R5-ruled dataset in `knowledge/crew-lanes-proposed.ttl` records:

| Name | Lead | Selector | Epic | Ruled R5 band | Ruled R5 floor |
| --- | --- | --- | --- | --- | --- |
| ops | harding | lane:ops | aegis-g68w | normal | 0.20 |
| product | dearing | lane:product | aegis-a3v | milestone | 0.30 |
| command-center | owen | lane:command-center | aegis-edu | milestone | 0.15 |
| extras | ellie | lane:extras | aegis-1agh | never-starved | 0.10 |

The leads, labels and epics follow the parent specification. Shares and bands
follow sattler ruling R5. Shares are floors, not caps: idle
capacity flows to ready work. The floors sum to 0.75, leaving 0.25 unallocated.
All records link through `prov:wasDerivedFrom` to operator message
`om-20261202T052808Z-d7db7a99ff9659e9`. This source reference does not substitute
for the governed episode's session, work-item link and transaction provenance.

## Enforcement: Core shape, one writer, consumer re-check

Quipu refuses SHACL-SPARQL at registry load ("unsupported SHACL-SPARQL"), so a
shape carrying `sh:sparql` can never be installed. Ruling (dearing, sattler
concurring, 2026-12-13, aegis-if9v.1 option A): the invariants are enforced by
three parts together, none of them sufficient alone.

1. **Core shape.** `CrewLaneShape` uses only Core constraints. It requires each
   field exactly once, the selector `^lane:[a-z0-9][a-z0-9-]*$`, and the lane IRI
   form `a:crew-lane-<slug>`.
2. **Selector uniqueness by identity.** `shantytown.crew_lanes` mints the lane
   IRI from the normalized selector (`lane:ops` -> `a:crew-lane-ops`), so two
   records with one selector are the same node. An identical restatement writes
   nothing; a conflicting one is refused.
3. **One serialized writer.** `python -m shantytown.crew_lanes write <spec.json>
   --task <id>` is the only sanctioned write path. Under one host lock it reads
   every existing lane, merges the proposal, validates the WHOLE prospective
   set (per-lane fields, one lane per selector, floors summing to at most 1.0),
   and writes only the new lanes through the governed graph-extract Turtle
   adapter (`--turtle - --task`). `--dry-run` prints the Turtle instead,
   alone on stdout so it can be piped to a SHACL validator; its
   `would write:` summary goes to stderr. The lock is the DEPLOYMENT's
   (`<root>/crew-lanes/writer.lock`, root resolved as st resolves it:
   `--root`, `SHANTY_ROOT`, walk-up, pointer), so writers in
   different directories serialize; with no deployment found it refuses and
   creates nothing.
4. **Consumer re-check.** Readers use `crew_lanes.read_lanes` (or
   `python -m shantytown.crew_lanes check`). A failed, truncated or empty read,
   a missing or repeated singleton, an IRI that does not match its selector, a
   shared selector or floors above 1.0 is UNKNOWN, never an allocation. A
   non-finite share is refused. Both verbs read through the registry's
   truncation-aware answer, and `--graph G` reads the same graph it writes, so a
   capped or out-of-graph read can never admit a lane over the cap. Read failures
   exit 3 (UNKNOWN); refusals exit 2.

The initial lane spec is `knowledge/crew-lanes-initial.json`.

## Review and installation gates

Persist the Core shape in the reviewed server shape set and register
`crew_lanes` through the existing `ansible/roles/quipu_server/files/*-query.md`
pattern. Write the four records only through the writer, after searching before
minting. Verify the response, transaction and reader work-item link, then read
back through `crew_lanes` (exactly four complete rows) and `crew_lanes check`.
Record the transaction on aegis-if9v.1. Local pySHACL and writer tests do not
prove live server enforcement; live registration, the governed write and
read-back remain installation acceptance.
