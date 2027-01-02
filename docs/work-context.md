# Exact work-item context

Before searching for related history, read a known work-item ID:

```sh
st-context example-123
```

Use `--root /path/to/crew` to select an existing deployment explicitly. The
command otherwise uses the same root discovery, deployment configuration,
tracker selection and store proof as `st`. It does not select an alternate
store when the configured reader fails.

The output includes item state, blockers, resume notes, recent comments,
linked rulings and recent evidence. Evidence retains its record link and
source attribution. Missing attribution and failed reads are UNKNOWN. An
empty exact section names the subject it checked; it does not establish that
the graph contains no relevant history.

## Signed answers

Where the deployment turns it on, an Ask also gets a `signed answer` line here
and a `signed_answer` object in `st work item show`. Neither changes the item's
status, and an answer does not say that the item is closed or carried out.

- **answered**: exactly one verified choice, signed at the Ask's current
  revision.
- **unanswered**: a complete read found no such choice. The reason is `later`
  when the reply at the current revision was "later".
- **unknown**: the read failed or was incomplete, the Ask changed between reads,
  or a decision is unproven or conflicting. This is not an unanswered Ask.

Every other verified reply is listed as history with the Ask revision that was
signed. Closing or editing an Ask gives it a new revision, so its earlier
answer then shows as history.

It is off until `[env] SHANTY_SIGNED_ANSWERS` in `shantytown.toml` names a
settings file. The ambient environment is ignored, so a stray shell variable
cannot name another signer. The file holds what st trusts:

```toml
endpoint = "https://graph.example"
definition = "ask_signed_answers_v1.json"   # the stored query, beside this file
project = "https://seeds.example/project/demo"
requests = "https://seeds.example/decision-requests/demo"
answers = "https://graph.example/answers"
open_status = "https://schema.org/PotentialActionStatus"
answers_g = 42                              # both pins come from
answers_creation = { actor = "https://graph.example/admin", timestamp = "2026-01-01T00:00:00Z" }
# One Ask that already has a signed choice, preferably closed: it must be in every reply.
control = { ask = "https://seeds.local/item/demo-1", option = "Yes", signed_revision = 12, attestation = "urn:quipu:attest:<64 hex>" }
# Where the operator recorded the two proofs that st cannot make itself.
evidence = { attested_only = "https://graph.example/proof/1", reader_scope = "https://graph.example/proof/2" }

[[admitted]]                                # keep a retired key: its history stays readable
signer = "credential-id"
actor = "https://graph.example/operator"
```

The pins are the answers graph's `g` and `creation` from `GET /graphs`.
`evidence` names two records: `attested_only`, the proof that this graph accepts
attested writes alone, and `reader_scope`, the proof that st may read all three
graphs. st cannot see either one itself, and without both every Ask is unknown.
The graph store gives no error for a graph that a reader may not see, so the
decisions in it would look absent. That is what the control is for: when its
choice is not in the reply, every Ask in that reply is unknown. The control
takes one of the 50 places in a read. `SHANTY_ONTO_NS` must be the namespace
that the stored query uses for attestations. The requests carry no bearer
token, so a server that needs one for reads shows as unknown.

A record that points at the Ask must be a complete signed decision, or the Ask
is unknown. Only an ordinary comment is left out. The tests change each fact
that the query reads: missing, twice, of the wrong type, with the value from
elsewhere, and with an IRI and a text exchanged. Each reads as unknown except
the changes in this table, which the tests read:

| Fact | Change | Reads as | Why |
| --- | --- | --- | --- |
| seed | missing | unanswered | The record no longer points at any Ask, and the query finds records by this fact only. |
| seed | wrong type | unanswered | The same. |
| seed | IRI as text | unanswered | The same. |
| seed | from elsewhere | unanswered | The record now points at the other Ask, and that one reads as unknown. |
| option | from elsewhere | answered | Another option of the same request is a valid choice. A single-item view refuses it, because the receipt names the option. |
| recorded_at | from elsewhere | answered | Any time is valid. It matters only for the order of "later" and a choice. |
| signer | from elsewhere | answered | Another admitted pair is valid as well. A single-item view refuses it, because the receipt names the signer. |
| decision_type, request, attestation_type | IRI as text | answered | A reply shows an IRI and a text with the same characters alike. |
| actor, attest_graph | text as IRI | answered | The same. |

A single-item view also reads the receipt of a current choice. The receipt must
verify and name the same signer, actor and graph. The facts it holds about the
decision must be those of the reply: its type, Ask, request, request revision,
action and option. Otherwise the Ask is unknown.

None of the changes in the table can come from the ordinary writer, which
stores all facts of one signed answer together. The attested-only graph is the
protection against them, which is why its proof is required.

## Related history

Then use `quipu_search` for related history. A semantic NO CONTEXT result does
not erase the exact evidence. This command does not change search admission
or the similarity floor.

For a source checkout, run `python -m shantytown.work_context_command` with
the same arguments. The query-first session directive names `st-context`;
the command does not run automatically inside metadata capture or task-order
recording. Installing the new console entry point requires the normal package
update. Source tests alone do not establish installed hook behavior.
