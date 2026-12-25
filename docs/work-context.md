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

[[admitted]]                                # keep a retired key: its history stays readable
signer = "credential-id"
actor = "https://graph.example/operator"
```

The pins are the answers graph's `g` and `creation` from `GET /graphs`. Record
them only after proving that the graph accepts attested writes alone, because
st cannot see that itself. The requests carry no bearer token, so a server that
needs one for reads shows as unknown.

## Related history

Then use `quipu_search` for related history. A semantic NO CONTEXT result does
not erase the exact evidence. This command does not change search admission
or the similarity floor.

For a source checkout, run `python -m shantytown.work_context_command` with
the same arguments. The query-first session directive names `st-context`;
the command does not run automatically inside metadata capture or task-order
recording. Installing the new console entry point requires the normal package
update. Source tests alone do not establish installed hook behavior.
