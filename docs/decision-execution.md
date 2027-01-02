# Executing signed decisions

An operator can sign a choice on a decision card. The signature proves what
was chosen. It does not prove that anything was done. The decision executor
applies one signed choice to its item and records the result, so a reader can
show execution without guessing.

**Status: built, switched off.** Without an enabled policy file the command
refuses. This source installs no policy, key, writer, schedule or schema.

```bash
python -m shantytown.decision_execution urn:quipu:attest:<nonce>            # verify only
python -m shantytown.decision_execution urn:quipu:attest:<nonce> --execute  # apply and record
```

## Who may execute

`--execute` requires the host's protected identity policy to prove, from a key,
that this process is the policy's `writer`. The check runs before the receipt
is read, a lock is taken or anything is written. It refuses (exit 1) when:

- the host has no protected identity policy, even if `SHANTY_AGENT` names the
  writer: a declared name is not proof;
- the identity cannot be verified, or a declared name differs from it;
- the proven identity is not the `writer`.

Without `--execute` the command only verifies the receipt, and needs no writer
identity.

## What it does

1. Reads the exact receipt from Quipu's `/attest/receipt`.
2. Checks the passkey signature itself, against the key pinned in the policy.
   Quipu's own `verified` answer is also required, but is not enough.
3. Requires the complete signed preconditions: request revision, empty
   decision slot, item revision and open status.
4. Adds the policy's label and one ruling comment to the item, in a single
   write guarded by the signed item revision.
5. Writes one `DecisionExecution` record and reads it back.

| Outcome | Meaning | Exit |
|---|---|---|
| `succeeded` | The ruling is on the item, one revision after the signed one | 0 |
| `refused-stale-revision` | The item changed after the card was signed; nothing was applied | 1 |
| `failed` | The tracker refused the write with its own coded refusal | 1 |
| no record | Unverified receipt (exit 1), or the result is unknown (exit 2) | 1 or 2 |

A closed item, a signature or a delivered message never produces a record.
Readers must show a missing record as unknown.

Only a choice on an item is executed. "Later" and "comment" change nothing. A
choice that settles linked work is refused here, because Seeds applies that as
its own atomic transition (`sd ask-settle`).

## Running it again

A recorded outcome is final. A repeat returns the same record, and a refusal
never becomes a success. After a crash or lost reply, run the command again:
it looks for the ruling comment before it writes, so the choice is applied at
most once. Use one host for one executor, because the lock is local.

## Policy

`/etc/shantytown/decision-executor.json` must be a root-owned regular file that
group and others cannot write.

| Field | Value |
|---|---|
| `schema`, `enabled` | `shantytown.decision-executor/v1`, `true` |
| `server` | The Quipu URL; it must equal the tracker's |
| `audience`, `origin`, `rp_id`, `actor`, `signer` | The enrolled signing identity |
| `cose_key` | The enrolled public key, as hex |
| `label` | The label the disposition adds |
| `writer` | The only authenticated principal allowed to execute |
| `administrator` | Optional: the crew name of the administrator, when `cose_key` is theirs alone. Only then can a signed choice [end a decision hold](ephemeral-agents.md#reviewed-is-not-released) on a pull request. An older st refuses a policy with this field |
| `request_graph`, `answer_graph`, `item_graph`, `execution_graph` | Four different graphs |
| `item_prefix`, `revision_predicate`, `status_predicate`, `open_status` | The item vocabulary the card signs |

## Record

The vocabulary and shape are in
[`knowledge/decision-execution.shapes.ttl`](https://github.com/intigraph/shantytown/blob/main/docs/knowledge/decision-execution.shapes.ttl).
A record binds the receipt, item, signed revision, changed predicate, outcome,
resulting revision and time. All of its facts are written in one transaction,
which Quipu's bounded receipt lookup requires.

## Not proven yet

Keep the policy absent or disabled until each of these is settled:

- **Who wrote the record.** The executor proves its own identity before it
  writes. It does not check which principal Quipu put on the transaction that
  holds the record, and `read_record` does not either. The record is sent with
  the host's Quipu write credential, which nothing here ties to the `writer`.
  A reader must check the authenticated principal on the transaction, and must
  show a record without that proof as unknown.
- **Who wrote the ruling comment.** The executor compares the comment's author
  name with `writer`. That name is not transaction proof.
- **Writer isolation.** The execution graph needs one dedicated principal that
  alone can write there. No such grant exists in this source.
- **The shape.** It accepts any subject with a matching suffix and any IRI as
  the target predicate. `read_record` requires the exact subject, item and
  predicate, but the store would not. The vocabulary owner must also accept it.
- **Review and live controls.** The root-owned policy needs an independent
  review, the read that shows the result needs authorization, and one live
  success and one live stale refusal must be observed.
