# Crew memory across harnesses

The shared `CLAUDE.md` / `AGENTS.md` rulebook is separate from an agent's private
workspace memory. Codex does not discover Claude's project `memory/MEMORY.md`
through that rulebook link.

The existing SessionStart anchor bridges that memory into Codex context. It
resolves the runtime card's absolute workspace and effective harness, then reads
only the corresponding project index. For the legacy unnamed lane the source is
`~/.claude/projects/<encoded-workspace>/memory/MEMORY.md`. The workspace key uses
Claude's non-alphanumeric-to-hyphen spelling. A selected named account uses only
its existing account profile's `projects` directory; it never falls back to the
legacy profile or searches sibling accounts. Credential files are not read or
copied. Claude's own loading is unchanged.

This is a read-only bridge to the original file, not a second memory store or a
copy in `AGENTS.md`. It does not import sessions, enumerate unrelated projects,
or change the runtime card. The source path and loaded-text hash accompany the
notes. Historical notes require current verification and confer no new authority.

Startup output is bounded to 200 lines and 32 KiB of source text. A truncated
index explicitly warns that later directives may be omitted and points to the
original full index, which must be read before relying on the partial notes.
Unsafe, changing, invalid or unreadable memory reports UNKNOWN. A missing index
does not select another project's memory. The anchor still includes memory if a
tracker read fails; unknown tracker state remains unknown.

The existing emitted Codex SessionStart command exercises this path. Tests run
that command against isolated cards, memory and a file-backed fixture tracker;
they do not start or cycle a pane. A source test is not proof that an already
running session has loaded the change. Normal source review, CI and managed
arrival remain required before claiming installation.

## File transport for synchronization

The `shantytown.memory_files` library can snapshot a bounded, explicitly selected
memory directory and stage its exact UTF-8 bytes into a fresh generation. It
preserves the complete index and topic files; startup display limits do not
truncate stored source. It rejects links, non-regular entries, traversal, invalid
UTF-8 and exceeded limits. Secure descriptor operations are required; unsupported
filesystems refuse rather than use a weaker path-based fallback.

Staging never replaces an existing file, memory root, settings file or pointer.
An external edit after snapshot remains in the original root. Interrupted
generations remain unselected for inspection; rollback does not overwrite later
edits. A successful staged readback proves the new generation's bytes at that
point, not that a native harness has selected or read it. A verified harness
handoff and durable version synchronization are separate capabilities.

This library does not authenticate owners, ingest into Quipu, activate a memory
feature, or add memory CLI commands. Existing startup behavior and the original
memory files remain unchanged. Native generated stores must not be treated as
editable files without their own supported contract.

The versioned transport is a **Shantytown client feature** over ordinary Quipu
`POST /query` and `POST /update`. It adds no Quipu memory endpoint, credential
audience, listener or storage primitive. The existing administrator-owned named
CLI credential mapping selects the crew principal. The same normal Quipu bearer,
writer-scope policy, configured ontology and loaded shapes govern its writes.
Ambient/shared credentials cannot substitute for that selection. Public
cross-crew queries remain intentional reads, separate from own native staging.

Each exact deployment/project/crew tuple selects a deterministic named graph.
Ordinary `Artifact` records hold immutable JSON manifests and full canonical file
intents; labels, references and provenance remain ordinary RDF. `dcterms:hasPart`
links manifests to revisions; `rdfs:seeAlso` carries the collection head and
idempotency markers. A single conditional SPARQL update compares the expected
head, appends records and advances only the head pointer atomically in that graph.
It never deletes an old revision. The configured ontology must admit `Artifact`
and its required `reference`; unknown namespaces, loaded-shape refusals and writer
policy refusals remain failures. No shape set is installed by this feature.

The client first reads an exact idempotency receipt before checking a potentially
stale parent. A concurrent head change makes the atomic update match nothing;
a read-before-write check alone cannot authorize a write. A successful response
must include the expected one-graph transaction report, followed by exact intent
and receipt readback. Timeout or partial coverage preserves the outbox for later
readback and does not claim rollback. Export reads only the explicit owner graph
and the current manifest's bounded revision links, not an unbounded history scan.
Hashes, lengths, owner, paths, exact canonical request and revision IDs are
validated before staging. Startup display limits never truncate stored bytes.

`selected_owner` in the internal projection envelope records **local configured
routing**, not a server-authenticated memory identity or a per-owner server ACL.
The generic server's authenticated transaction provenance and writer permissions
remain the authority. A selected caller cannot request own operations for another
principal, and a changed mapping refuses before write/staging. Deployment must
qualify its normal graph writer/read boundary before enabling private uploads;
this client does not grant secrecy or a new identity capability.

Legacy Quipu memory records and their data are retained. The new graph format does
not silently import old primitive tables, rewrite old receipt IDs or adopt an
old remote head. Existing accepted-head journals therefore refuse a different
head; any migration needs an explicit reviewed mapping and content/count controls.
No runtime activation or private upload is implied by source installation.

The outbox library keeps immutable intents and verified receipts in an existing
private, user-owned directory. Each delivery reads the exact intent's receipt
before attempting at most one commit. Unknown outcomes preserve the intent;
there is no retry loop. A lost response can be reconciled on a later ordinary
trigger without another commit. A locally accepted delivery makes no network
request and does not rewrite the receipt or advance source-change freshness.
Corrupt, partial, linked or mismatched records refuse. The configured lifecycle and native adapter below use these libraries;
source support does not replace the installed startup bridge.

The explicit memory CLI can inspect source metadata, read manifests, query
attributed historical text or export a selected owner's bounded records.
Query scope is one explicitly selected owner/repository, not a global search
index. Own staging and writes retain their separate configured-owner requirement.
Frozen multi-file batches retain all exact intents before delivery, replay
accepted receipts before stale checks, stop on unknown/conflict and never
infer deletions from missing source files. A caller can bound delivery with
`max_new`: each pending intent consumes one allowance, including receipt-only
reconciliation after a lost reply; already accepted local receipts consume
none. An exhausted allowance returns `batch_partial` and a remaining count.
This bounds intent attempts, not elapsed time: each attempt may make one
receipt request and one commit, each subject to the client's timeout. These
transport primitives are not
yet an automatic lifecycle producer or native-root selector.

The synchronization library retains the accepted remote head and active frozen
batch in the same private outbox. A nonblocking lock serializes cooperating
triggers. An active batch resumes before source recapture; a new batch requires
the selected own remote head to equal the previously accepted head. Its
completion is accepted only after a fresh own projection proves the final
receipt head. Unknown outcomes and foreign heads retain the pending batch.
The small journal uses fsync and atomic replacement, and unchanged source does
not rewrite it. These guarantees assume cooperating processes on the same
secure filesystem; another writer with the same OS user can bypass the lock.
No automatic hook, native directory selection or remote-head adoption is
installed by this library.

The explicit `st agent memory <agent> sync` command now runs its synchronization
step in a disposable subprocess with a two-second elapsed budget, including
startup, followed by at most 250 ms of kill/reap cleanup. A timeout is UNKNOWN,
not success or evidence that a remote commit was rolled back. Source files,
frozen intents and the active batch remain for a later explicit invocation to
look up receipts before committing. The supervisor never retries. Its result
channel contains bounded metadata, with incidental worker diagnostics suppressed.
Other explicit transport commands retain their existing client timeouts.

The explicit `inspect` command uses a separate one-second disposable worker,
including startup, plus at most 250 ms of kill/reap cleanup. It returns metadata
for the complete bounded directory (up to 128 files); it never returns file
bodies or selects a native directory. A late, malformed or incomplete response
is UNKNOWN. The synchronization worker still uses its separate two-second
budget; these limits are not added to an unbounded in-process scan.

Each supervised worker holds only the read end of an exclusive parent-liveness
pipe. The parent holds the write end, which the operating system closes on
caller death. EOF stops the worker's own isolated process group. This does not
signal a crew session, service or unrelated PID, retry a request, or retract a
remote commit. The exact intent and receipt protocol still resolves unknown
outcomes on a later invocation. Direct worker invocation without this channel
refuses before doing work.

These budgets do not guarantee scheduling latency, termination of an
uninterruptible OS operation, or a fixed orphan-reaping latency.
The explicit commands do not install a startup/stop hook or select a native
directory. Managed launches no longer select native memory generations.

## Provider auto-memory

Claude settings set `autoMemoryEnabled` to false and
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` in the settings environment. The launch
environment also sets the switch for existing settings and isolated jobs.
When a Claude settings file lacks either safeguard, launch uses a private
copy with both values pinned. Dry runs and restart previews leave
capture settings and their marker untouched. Provisioning repairs the
StopFailure hook on the launch copy. Claude uses that copy with the MCP
configuration selected after workspace refresh. Native isolated jobs use
their own settings and discard stale duplicate settings flags before the
prompt delimiter. If the controller cannot read the effective settings when
it records the launch, the settings verdict is unknown.

Legacy `[memory.<agent>]` plans do not install lifecycle hooks or select a
different settings file during launch. Existing generations, source files
and journals remain available for recovery. Regenerate old role settings
to replace previously installed hooks.

Codex settings set `features.memories`, `memories.generate_memories` and
`memories.use_memories` to false. Managed client and Remote Control start
commands repeat these settings with `-c` so a stale config cannot supply
the only value. Isolated jobs using the native Codex executable receive
the same overrides before any `--` prompt delimiter. Custom wrappers require
separate verification.

These controls leave session persistence, resume briefs, tracing and Quipu
hooks in place. They apply on a new launch, including one that resumes a
session. They do not change a running process or erase prior context.
AGY has no verified CLI memory control here. Its native settings remain
unchanged. Generated configuration tests do not establish provider behavior.

The controls use the existing launch paths. No daemon, timer or parallel hook
registry is created. Existing capture/stop hooks remain present. Codex's generated
memory writeback remains unsupported. OpenCode native writable memory remains unproven.
No alternate native path is fabricated for either harness.

The private liveness journal separates the last trigger/status, complete source
scan and observed content change, accepted ingest head/advance, and acknowledged
native generation/head/start. A trigger alone does not advance source-change or
ingest freshness. Resuming an active frozen batch explicitly reports that source
coverage was not rescanned. A killed worker may leave `running`, which is UNKNOWN,
never completed health. These are library/hook evidence fields; natural installed
trigger acceptance must still be observed.

No filesystem lock can exclude a noncooperating editor. A final source reread
refuses an observed edit during staging, but an edit **after** that check can
remain in an older retained root. No source file is overwritten or deleted; such
late edits require explicit reconciliation of the retained roots. The protocol
does not promise an atomic handoff against external editors, automatically merge
roots, infer tombstones, or silently adopt another writer's head. Deployment must
serialize managed launches and retain the prior native path and settings as the
rollback. Disabling the plan does not copy generated files back over that path.

Release, installed canary, authentic harness startup/read/write, cross-crew
queries, private archive migration and original-hook acceptance remain separate
reviewed deployment steps. Source support does not enable any live plan.

An older Quipu build may still reserve `urn:quipu:memory:*` subjects for its
private primitive. ST retains these existing revision/snapshot identifiers for
outbox continuity and does not route around that refusal by renaming them.
Ordinary-route qualification and activation therefore require the reviewed
primitive removal to arrive through the normal Quipu release/install path.
A source implementation or passing RDF-engine fixture does not discharge that
installed dependency or the separate private-upload hold.
