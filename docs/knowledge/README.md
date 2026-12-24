# Reviewed knowledge witnesses

The registry preserves reviewed summaries on actual indexed source identities.
The renderer refuses absent or ambiguous pointers, source paths outside the
materialized release, invalid content and missing freshness metadata.

All current records use `source_hash_mode: release-bytes`. Source hashes identify
exact release bytes; they are generated rather than committed in the registry.
Export `SHANTY_ONTO_NS` with the exact base IRI used by the reviewed registry
before generating digests or building a share. A different base cannot identify
the indexed subjects. Hosted readback uses the reviewed registry directly.

Run this command to generate the disposable byte-digest manifest.

```bash
python3 scripts/build-repository-knowledge.py --generate-digests docs/knowledge/source-digests.json
```

The existing CI knowledge test script derives and checks these digests in memory
on pull requests, main and merge groups, using each checked-out tree. No prebuilt
manifest is required. The optional command output is ignored by Git. Release rendering independently computes the
same hashes from its committed source snapshot and publishes them as `sourceHash`.
No merge driver, write-back commit or hand-refreshed source digest is needed.

Curated summaries live in separate Markdown anchors, bound by the registry's
strict `summary_sha256`. Anchor paths are derived from source path and knowledge
kind, with the existing `cli-summary.md` name retained for the CLI. Missing,
changed, relocated or escaping summary sources refuse generation and publication.
The renderer still checks summary content and indexed identity; local digest
validation does not claim that an index pointer exists.

A source edit does not certify that its summary was reviewed again. Neither
hash generation nor a source edit renews `reviewed_at` or `source_revision`.
When behavior changes the knowledge surface, review the corresponding summary,
edit its anchor, and deliberately update its `summary_sha256` in the registry.
Competing semantic summary edits still need human reconciliation; never discard
or union them to avoid conflicts. Legacy strict records remain supported by
`--refresh-source`, but current release-byte records refuse that command.

Ordinary edits to different source files leave the registry and summary anchors
unchanged. Their branches merge without a generated-digest conflict, and generation
uses the resulting merged bytes. Older branches still editing removed source hashes
may need a one-time migration conflict resolution.

Run `python3 scripts/test-repository-knowledge.py` for real branch merging, both CLI
merge orders, the old committed-digest conflict and summary/path/content refusals.

## Publication completion and verification

The managed trusted-host publisher sends `repository-pendant-published` through
GitHub's `repository_dispatch` API only after uploading and reading back the
archive, checksum and provenance trio and retaining `delivery.json`. The event
contains the release tag, exact source commit and archive digest. It uses the
publisher's existing repository contents-write credential; the hosted verifier
has contents-read permission only. No policy credential is sent in the event.

`repository-pendant.yml` runs the default-branch verifier after this completion
signal. It checks the event repository/schema, resolves the local fetched tag to
the claimed commit, reads the public trio once and verifies its checksums,
provenance and archive members, including the digest in the event. The release
workflow no longer polls for a serial producer to finish. The legacy bounded
verifier CLI remains available for explicit diagnosis.

The first release containing this publisher change emits the event. Existing
tags keep their original publisher and do not gain a notification retroactively.
A dispatch acknowledgement means accepted for delivery, not verification success;
acceptance requires the `Repository pendant` workflow to pass for that tag/SHA.

If notification fails after publication, retain `delivery.json` and
`verification-event.started.json`: the publisher fails, and never retries or
replaces assets. After reconciling that exact delivery, an operator may resend
the retained event:

```bash
gh api --method POST repos/OWNER/REPO/dispatches --input verification-event.started.json
```

This triggers public readback only;
do not rerun the publisher. `verification-event.accepted.json` records a successful
dispatch, not hosted verification. Rollback restores the former release-workflow
verification and publisher source through the normal source path; published
assets and retained receipts remain untouched.
