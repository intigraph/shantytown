# Design: skills hosted from pendants

Status: proposal. Nothing on this page is enabled. Sections marked **today**
describe code that exists; everything else is a change to make.

A skill is a directory with a `SKILL.md`. Today `st` links skills out of a
checkout on each host, so what an agent loads is whatever that checkout holds.
This page designs a second source: a skill published as a Quipu pendant, pinned
by content, admitted once per host, and linked read-only for the standing crew
and for ephemeral jobs alike.

The first skill to use it is `sprint-pages`, which drafts sprint plans,
retrospectives and design notices.

## Decision in short

1. **Do not invent a package format.** Tambo already publishes a skill as a
   native pendant and renders a pinned selection into an owned directory.
   Quipu already verifies and attests pendants. `st` only consumes the result.
2. **One immutable directory per release.** Its name is the pendant's share ID.
   A new version is a new directory, never an edit to one in use.
3. **The tooling manifest stays the only selector.** It names the pinned
   directory. A job's `skills` list still narrows it.
4. **Admission is separate from mounting.** Admission needs the producer's
   registered key and happens once. Mounting is local, repeatable and offline.
5. **Anything unproven is refused by name.** There is no fallback to another
   version, to a checkout or to "latest".

## What exists today

### The pendant

A pendant (a Quipu share) is a directory or `.pendant.tar.gz` holding
`export.nt`, `shapes.ttl`, `manifest.json` and `manifest.ttl`. The manifest
carries hashes of the payload, the producer version, the destination
(`internal` or outward) and a `share_id` of the form `sha256:<64 hex>`.

Import verifies the hashes and reports what it knows about the producer:

| Tier | Meaning |
|---|---|
| `transport` | The bytes are intact. Nothing says who made them. |
| `claimed` | A signature matches a key that the pendant itself carried. |
| `attested` | A signature matches a session key registered on this store beforehand. |

Importing never registers a producer and never promotes content by itself.

### The skill inside it

| Contract | Owner | What it fixes |
|---|---|---|
| `render:RenderSpec` | Quipu | The skill as graph data: query, layout, path, template, and includes with a relative path, `sha256:` address, base64 bytes and mode `0644` or `0755` |
| `tambo skills publish` | Tambo | One source directory and release metadata in; `bundle.pendant.tar.gz`, `catalogue.ttl`, `metadata.json` and `release.json` out |
| Pin | Tambo | `skill` IRI, `share_id`, `version`. All three must match |
| `tambo skills sync` | Tambo | Pinned profile, catalogue, local archives and a shape authority in; `claude/<name>/`, `codex/<name>/` and `profile.json` out |
| `.quipu-render.json` | Quipu | The render receipt: every managed file with its hash and mode |

The source compiler accepts regular files only. It refuses symlinks, hidden
paths, other modes, more than 512 files or 8 MiB, and a `SKILL.md` over 256 KiB.
Rendering refuses a destination with an edited, missing or unknown file.

`profile.json` says `harness_registration: false`. Tambo stops at the staged
tree on purpose. The part from that tree to a running agent belongs to `st`.

### The file-declaration proposal

A separate proposal lets a pendant recipe declare files with `root`, `path`,
`harness`, `own`, `render` and `writeback`. Nothing in this repository reads such
a declaration. This design is written so that a skill is already a valid
instance of it, and no second writer is needed when it arrives:

| Field | Value for a hosted skill |
|---|---|
| `root` | `workspace` |
| `path` | `.claude/skills/<name>` and `.agents/skills/<name>` |
| `harness` | Chosen by the `st` adapter, not by the pendant |
| `own` | `whole`: the projection owns the entry, and a hand edit is refused |
| `render` | The `RenderSpec` in the pendant |
| `writeback` | None. A change to a skill is a new release |

Four of its rules apply unchanged: one owner for each path, a receipt for every
file, drift shown as in sync, edited or missing, and no secrets in a pendant.
Its rule that a pendant from outside never installs itself is the admission step
below. Quipu's *pending configuration* is not that step: it carries observable
registrations, not files.

### The `st` side

| Step | Code | Behaviour |
|---|---|---|
| Select | `tooling.load`, `tooling.parse` | One graph entity holds a version 1 JSON document with exactly `version`, `mcpServers`, `skills` and `instructions`. `skills` maps a name to a directory. Only named source roots expand |
| Narrow | `job_tools.filter_manifest` | A job profile keeps only the names in its `skills` list. A name the manifest lacks refuses. With no profile a job gets the crew's skills |
| Project | `provision.provision` | Links each name into `.claude/skills` and `.agents/skills`, and refuses to replace a real directory or a repository's own skill |
| Private Codex home | `provision._codex_job_skills` | For a profiled Codex job, links the selected names into the job's `CODEX_HOME/skills` |
| Remove | `tooling.retired_links` | Unlinks names in `.shantytown-tooling.json` that the manifest no longer has |
| Check | `provision.missing_kit`, `st ops doctor` | Compares each link with the manifest's directory and requires a `SKILL.md` |

Discovery by harness, as this repository provisions it:

| Harness | Crew | Job |
|---|---|---|
| Claude Code | `.claude/skills` | `.claude/skills`; an empty `skills` list adds `--disable-slash-commands` |
| Codex | `.agents/skills` | `.agents/skills`, and with a profile also `CODEX_HOME/skills` |
| OpenCode | `.agents/skills` | The default task profile selects no skills |
| `agy` | `.agents/skills`, loading not measured | Headless review refuses any selected skill |

A link on disk is not proof that a session loaded the skill. Only a fresh
session that lists or uses it proves that.

## What was measured

An offline run on 2026-12-30 used Tambo 0.19.25, Quipu 0.19.28, a synthetic
skill and this repository's provisioning code in a temporary store. A trace of
`tambo skills sync` and its children showed no internet connection attempt.

| Case | Result |
|---|---|
| Publish, then sync one pin for both harnesses | Both trees identical to the source |
| Sync again | No change |
| Altered archive, archive of another release, wrong version, internal release in a public profile, empty profile | Each refused, and no destination was created |
| Edited or added file in the staged tree, then sync | Refused |
| Source containing a symlink, or a file with mode `0664` | Refused |
| Publish the same source twice | **Two different share IDs** |
| Sync an attested pendant | **Reports `claimed`**: it composes in a temporary store with no registered keys |
| Import into a store with the key registered and render shapes loaded | `staged`, `attested` |
| Import the same pendant there again | **Refused as a nonce replay** |
| Import after the session is revoked | Refused |
| `st` mounts a staged tree for a crew card, moves to version 2, rolls back, removes | All work |
| `st` mounts a staged tree whose `SKILL.md` was edited | **Accepted, and no gap reported** |
| `st` moves a live job's worktree to version 2 | **Refused**: `skill destination leaves workspace` |
| `st` removes the skill from a live job's worktree | **Refused**: `retired skill link leaves workspace` |
| `skills_linked` for a skill with no copy under the workspace's `skills/` | **Not listed**, so the launch line omits it |

The rows in bold shape the design:

- A pin comes from a published `release.json`. Rebuilding from source does not
  reproduce it.
- Sync alone cannot establish who produced a skill.
- An attested import can be done once, so its result has to be kept.
- `st` must check content itself. Today it checks that a `SKILL.md` exists.
- A job has to keep the version it started with.

## Design

```text
author repo ──publish──▶ pendant + release.json
                              │ review: pin the share ID
                              ▼
            ┌──── admit, once per host ────┐
            │ import: attested, pin match  │
            │ sync: one release, one dir   │
            │ write admission receipt      │
            └──────────────┬───────────────┘
                           ▼
     <pendant root>/<share hex>/{claude,codex}/<name>/
                           │ manifest names this directory
              ┌────────────┴────────────┐
              ▼                         ▼
        crew workspace            job worktree
        (all manifest names)      (names in its profile,
                                   version fixed at spawn)
```

### Host layout

A new deployment setting, `SHANTY_PENDANT_SKILL_ROOT`, names an absolute local
directory. Each admitted release has its own directory in it, made by a sync
with a single pin:

```text
<pendant root>/<64 hex of share_id>/
  .quipu-render.json
  profile.json
  claude/sprint-pages/SKILL.md
  codex/sprint-pages/SKILL.md
```

One directory per release, rather than one profile directory updated in place,
because a workspace link points straight at the files. Updating in place would
change the instructions of a session that is already running.

### Selection and version pinning

The manifest format stays at version 1. The pin is in the path:

```json
"skills": {
  "sprint-pages": "${SHANTY_PENDANT_SKILL_ROOT}/<64 hex>/claude/sprint-pages"
}
```

`tooling.SKILL_ROOTS` gains the new name, and a reference to it must match
`<64 lowercase hex>/claude/<name>` with `<name>` equal to the manifest key. The
`claude` and `codex` trees hold the same bytes, so one source serves both links,
as now. A later release that differs by harness needs a manifest change.

This choice has three useful effects:

- The existing receipt, which is checked for its exact keys in more than one
  place, records the pin without a format change.
- An `st` that does not know the new root refuses the manifest instead of
  linking something else. So every host's `st` is upgraded before the shared
  manifest changes, which is already the rule for source roots.
- Checkout-sourced skills keep working beside pendant-sourced ones.

The same manifest entry serves the crew and jobs, so both load the same pin. A
job sees the skill only if its profile allows it.

**Jobs keep their pin.** At spawn the job record stores `{name: share ID}` for
the selected skills, beside the profile hash. Today's hash covers names only, so
the record cannot say which text a job followed. Reprovisioning a live job uses
the recorded pins, not the current manifest. That removes both refusals measured
above and keeps a job's instructions stable. A retry is a new spawn and takes the
current pin.

### Admission

`st ops skills admit <archive> --pin <share_id>` (proposed) runs on the host, by
the operator, on a file already present. It never fetches.

1. Refuse unless the archive is a regular file and its manifest's `share_id` is
   the pin, and the pin is not denied.
2. Import it into the host's admission store, a private Quipu database that
   holds the render shapes and the registered producer sessions. Require
   outcome `staged` and tier `attested`. `claimed` and `transport` refuse.
3. Record the verified result. The nonce is now spent, so a retry after a later
   failure resumes from this record and does not import again.
4. Run `tambo skills sync` for this one pin into `<pendant root>/<hex>`.
5. Check the tree as mounting does, then write the admission receipt last.

The receipt lives in the `st` state root, not in the release directory, where the
renderer would refuse it as an unknown file:

```json
{
  "schema": "st-skill-admission/v1",
  "share_id": "sha256:<64 hex>",
  "skill": "urn:example:skill:sprint-pages",
  "name": "sprint-pages",
  "version": "1.0.0",
  "tier": "attested",
  "agent": "publisher",
  "session": "release-2030",
  "destination": "internal",
  "tree_sha256": "<64 hex>",
  "admitted_by": "operator",
  "admitted_at": "2030-01-01T00:00:00Z"
}
```

`tree_sha256` covers the sorted relative paths, content hashes and modes under
`claude/<name>/`. It leaves out `.quipu-render.json` and `profile.json`, which
hold a render time and a catalogue transaction, so two hosts that admit one
release agree on it.

Registering a producer's session is a separate operator act with a key obtained
another way. A deployment that wants two people involved gives the pin change and
the key registration to different people.

### Mounting: deny by default

`provision` makes these checks before it writes anything, for each skill under
the pendant root. The first failure refuses the launch and names the skill.

| Check | Refuses |
|---|---|
| Pin is not in the deployment's deny list | A withdrawn release |
| Admission receipt exists, parses, and matches pin and name | A tree placed by hand, or an interrupted admission |
| `profile.json` holds exactly this pin | A tree under the wrong directory name |
| Tree matches `tree_sha256`, with no extra entry | An edited, missing or added file |

`missing_kit` and `st ops doctor` make the same checks and report one of
`missing`, `edited`, `not admitted` or `denied`. A failure to read is `UNKNOWN`,
not a pass.

Refusing the launch is deliberate. A crew that starts without a skill its work
assumes looks healthy and is not.

### Path safety

- The archive is unpacked only by Quipu and Tambo, which enforce relative paths,
  size limits and regular files. `st` never unpacks one.
- The manifest path is matched against a fixed pattern. No other variable, `..`,
  or absolute remainder is accepted.
- Every component from the pendant root down is opened without following
  symlinks. The root must belong to the user running `st` and must not be
  writable by group or others. No entry in a release may be a symlink.
- The workspace side keeps its present checks: a tracked skill, a real directory
  and a redirected parent all still refuse.
- The launch trust check now accepts any skill link that resolves outside the
  worktree. For job worktrees it should also require the target `st` recorded.

**Limit.** These checks detect change. They do not stop a process running as the
same user, which can edit the tree, the receipt and `st`. Files are also read
after they are checked. Making the tree read-only guards against accidents only.
Real separation needs another account, and the protected job account refuses
tool profiles today, so it is out of scope.

**A verified skill is still instructions.** Admission proves the author and the
bytes, not that the text is wise. Someone reads the skill before pinning it.
Mounting adds no tool, server, credential or permission to anyone.

### Removal, revocation and rollback

| Need | Action | Effect |
|---|---|---|
| Upgrade | Admit the new release on every host, then change the manifest pin | Crew: at next provision. Jobs: at next spawn |
| Roll back | Restore the previous pin | The old directory is still there, so no download or admission |
| Remove | Delete the manifest entry | The links in the receipt are removed; other entries are untouched |
| Withdraw one release | Add its share ID to the deny list | New launches and reprovisions refuse, offline too, whatever the manifest says |
| Distrust a producer | Revoke its session in the admission store, and deny its admitted releases | Later admissions refuse. Revocation alone does not reach releases already admitted |

The deny list is local configuration, `[pendant_skills] denied`, because a host
that cannot reach the graph must still honour it. Denying a release does not
remove text from a session that already read it. Stop or cycle those sessions;
`doctor` lists the workspaces and live jobs that hold the pin.

`st ops skills prune` (proposed) deletes a release directory only when no
manifest entry, live job record or workspace receipt names it. It keeps the
previous pin by default and prints the list first.

### Offline operation

| Step | Needs a network |
|---|---|
| Publish, admit, sync, mount, verify, roll back | No |
| Copy an archive to a host | Yes, done by the operator or an existing release channel |
| Read the manifest from the graph | Yes, unless the validated configuration source permits its last-good copy, which warns that freshness is unproven |

A host that is offline can keep running an older pin. That is stale, not
untrusted, and `doctor` should say so: the content is proven, the choice of
version is not. Other hosts' deny lists reach it only when its own configuration
is updated.

## Use case: `sprint-pages`

The skill drafts dated HTML pages and a stable index, checks them offline, and
hands a verified report to the podcast step. It fits this design because the same
text serves a lead writing a plan and a job writing a retrospective.

| In the pendant | Supplied by the deployment |
|---|---|
| Page structure, evidence rules, offline and mobile checks | Destination, index location and archive |
| The synthetic example page | Brand, audience and routing |
| The rule to verify served bytes before one notice | The publisher, credentials and send-once route |

With no destination supplied, the skill ends with local files. Publishing rights
come from the agent's own tools and authority, exactly as without the skill.

A crew card gets it from the manifest. A job gets it by name:

```toml
[ephemeral.jobs.task]
mcp_servers = ["search"]
skills = ["sprint-pages"]
```

Adding this table narrows every task job to the listed servers and skills, so
start from the kit those jobs have now.

A draft of the skill was published and synced offline during this design and came
back byte for byte. Two things to settle in the skill before its first release:

- Links that climb out of the skill directory, such as `../../docs/`, do not
  resolve once it is mounted alone. Use absolute public links or put the text in
  the skill.
- File modes must be `0644` or `0755`. A checkout made under umask `002` gives
  `0664`, which is refused. Normalize a copy, not the working tree.

A public release also needs Quipu's outward identifier policy, which was not run
here.

## Tests

Every check ships with a test that shows it refusing. Fixtures are synthetic,
with test keys made in the temporary directory. Tests that need the real `qp` and
`tambo` skip visibly when these are absent, and one CI lane must have them, or the
skip hides the contract.

| Area | Must pass | Must refuse |
|---|---|---|
| Parse | Pinned path, name equal to key | Short, uppercase or missing hex; other name; `..`; unset root |
| Admit | Attested archive matching the pin | `transport`, `claimed`, revoked, expired, altered, other release, denied, symlinked input |
| Admit, interrupted | Resumes after import without a second import | Mounting before the receipt exists |
| Mount | Same tree digest for a crew card and a job, in every link location | Edited, added, missing or symlinked file; wrong directory name; no receipt; writable root |
| Select | Job with the name; job without it does not see it | A profile naming a skill the manifest lacks |
| Change | Crew moves to version 2 and back; live job keeps version 1 | Live job whose pin is denied |
| Remove | Only recorded links go | Changed personal link is kept |
| Offline | Mount and roll back with the graph unreachable and a last-good manifest | The same with no last-good copy |
| Report | `doctor` names each state | An unreadable tree reported as healthy |
| Prune | Unreferenced release removed | Release held by a live job |

## Delivery

Each phase is useful alone and can be reverted alone.

| Phase | Change | Done when |
|---|---|---|
| 0. Contracts | This page. Tests that pin today's behaviour with one synthetic source for crew and jobs | The measured gaps are recorded as tests |
| 1. Verify and mount | New root, path pattern, receipt reader, tree check, deny list, `doctor` states, launch line that lists linked skills from the receipt | A hand-placed or edited tree refuses, and a receipted fixture mounts for both audiences |
| 2. Fix job pins | Pins in the job record, used on reprovision; stricter trust check | A live job survives a manifest upgrade with its text unchanged |
| 3. Admit | `admit`, admission store, resume record, `prune` | An attested fixture goes from archive to mounted skill offline |
| 4. First release | `sprint-pages` published and pinned on one host, for one crew card and one job | A fresh session of each harness lists the skill, and rollback is exercised |
| 5. Wider use | More hosts, then more skills | `doctor` agrees on every host |

Phases 1 to 3 change nothing until a deployment sets the root and pins a skill.
Phase 4 is an operator decision.

One change is needed upstream before phase 4: `tambo skills publish` has no option
to attest its pendant, so its output is `transport` and phase 3 refuses it.
Re-sharing the exported graph with `qp share --attest` worked in the offline run,
but gives a new share ID that `release.json` does not carry. That is good enough
for fixtures, not for releases.

To revert completely, point the manifest at checkout sources, provision, then
unset the root. The release directories can be deleted afterwards.

## Alternatives

- **Unpack skills in `st`.** Rejected. It would be a second verifier and a second
  file writer to keep correct.
- **Render from the graph at every launch.** Rejected. A launch would depend on
  the network and could pick up new text without a review.
- **Accept a reviewed pin without attestation.** The pin already fixes the bytes,
  so this is defensible. It loses the record of who produced them and makes the
  exception the habit. It is the fallback if the Tambo change stalls, as an
  explicit setting recorded in the receipt.
- **Version 2 of the manifest with a pin field.** Cleaner to read, but it changes
  every reader and the receipt for no added check. Revisit when a skill needs
  different files per harness.
- **Copy the skill into each workspace.** Rejected. Copies drift, and `st` moved
  to links for that reason.

## Open questions

1. Should an expired attestation session matter after admission? This page says
   no: the signature was valid when checked, and withdrawal has its own control.
2. Who may edit the deny list on a shared host: any operator, or only the
   administrator?
3. Can every supported harness read a linked directory outside its sandbox?
   Checkout-sourced skills already rely on it, but only a fresh session for each
   harness settles it. Phase 4 requires that proof.

## Related pages

- [Canonical tooling from Quipu](../harnesses.md#canonical-tooling-from-quipu)
- [Job-owned tool profiles](../ephemeral-agents.md#job-owned-tool-profiles-and-graph-context)
- [Configuration](../configuration.md)
