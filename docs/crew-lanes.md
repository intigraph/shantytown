# Crew lane vocabulary and delivery

`CrewLane` describes a crew execution lane owning workstreams. It is separate
from the Seeds `now/next/later` field, governor harness lanes and agent trait
axes. This is the P1 source proposal for aegis-if9v.1; it does not install a CLI,
register a live stored query or claim that live lane records exist.

The persistent vocabulary and `CrewLaneShape` are in
`knowledge/crew-lane.shapes.ttl`. The stored query source is
`../queries/crew-lanes-v1.ttl`, named `crew_lanes`. It returns lane IRI, name,
lead, selector label, epic, priority band, minimum capacity share, executor,
unattended threshold and directive source. Optional patterns deliberately keep
incomplete typed records visible. Consumers must treat failed, empty, incomplete
or truncated reads as UNKNOWN, and refuse action. They must also reject multiple
values for singleton fields and conflicting selectors.

Every field is required exactly once in persisted records. Writers materialize
the executor default `ephemeral-codex` and unattended threshold default `8` hours;
SHACL defaults are annotations, not automatic insertion. Shares are decimals
between zero and one. Bands are `milestone`, `normal` or `never-starved`;
executors are `ephemeral-codex` or `crew`. Lead, epic and directive source are
IRIs; leads must resolve to `CrewMember` and epics to `WorkItem` in the
validation graph. Epic IRIs use the existing ontology namespace
`http://aegis.gastown.local/ontology/`. Names and selector labels are nonempty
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

## Review and installation gates

The placement ruling requires shape review before governed data writes. After
review, deliver the stored query through a follow-up Gold PR using the existing
`ansible/roles/quipu_server/files/*-query.md` pattern. Persist the shape in the
reviewed server shape set before writing records. Confirm the server supports
and enforces both SHACL-SPARQL constraints: selector uniqueness and the total
share cap. Core-only validation is insufficient. Validation must see the entire
prospective lane graph, including existing lanes, and serialize competing
writes; validating an isolated candidate cannot enforce these invariants.

Use the governed graph-extract path for the four records after review and policy
confirmation. Search before minting their IRIs. Verify the response, transaction
and reader work-item link, then read through `crew_lanes`: exactly four complete
rows with directive and episode provenance. Record the transaction on
aegis-if9v.1. Local pySHACL tests demonstrate both refusal cases against the
complete fixture; they do not prove enforcement by the live server. Live
registration, reviewed writes and read-back remain installation acceptance.
