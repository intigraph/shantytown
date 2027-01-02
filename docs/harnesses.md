# Harnesses — running more than one agent program

> Claude Code is **a** harness, not the shape of the world. Four adapters ship: `claude` (the default), `codex`, `opencode` and
> experimental `agy`. This is the setup and reference doc for all four — what to put on a card, what to put in
> config, what lands on disk, and what does **not** work yet.
>
> For *why* the interface looks like this, see [`adapters.md`](adapters.md). This doc is the
> operator's half.

## The one-minute version

```toml
# <root>/shantytown.toml
[harness]
default = "codex"            # every card that does not say otherwise

[harness.by_role]
lead = "claude"              # …except these roles
administrator = "claude"

# Optional hard admission rule. Explicit card fields cannot override it.
[harness.required_by_role]
worker = "codex"
lead = "claude"
```

```json
// or per card — <root>/crew/<agent>.json
{ "role": "worker", "harness": "codex", "pane": "st-dearing" }
```

**Most specific wins: card → role → fleet → `claude`.** A card that names its program is never
moved by a config written afterwards; the table answers for the silent. A resolved default is
never written back onto the card — that would be a claim nobody made, and it would outlive the
config being changed back.

When `required_by_role` is present, every launch path refuses a mismatch before
creating a session. `scripts/check-card-harness-consistency.py --root <root>`
audits the whole card registry for the same policy.

### …and which MODEL that program runs

The card can retain launch preferences separately for each program:

```json
{
  "harness": "claude",
  "harness_options": {
    "claude": {"chrome": true, "model": "claude-model"},
    "codex": {"model": "codex-model"}
  }
}
```

`st agent harness <agent> codex --model <target-model>` saves the outgoing
model and Claude browser preference, then selects only Codex's options. Switching
back with `st agent harness <agent> claude` restores its saved model and Chrome
setting. Report mode (`st agent harness <agent>`) lists the preferences carried
for every harness. A dry run writes neither a migration nor a backup.

Legacy flat `model` and `chrome` cards still work. The flat model is the active
selection alias; a model or account switch keeps its existing precedence. A saved
model fills an absent active override. The first real harness conversion archives
legacy values; reads never rewrite a card. A saved JSON `model: null` selects the
normal deployment/harness default and clears the outgoing active model. With no
remembered target selection, converting a card with an explicit model still
requires a nonempty `--model`; the converter never guesses provider compatibility.

Claude alone applies `chrome`. Codex and OpenCode retain unsupported options and
print a notice, without passing them as launch flags or refusing the launch.
Other unimplemented option names are retained and reported; they are not arbitrary
command-line arguments. Shared permission and credential fields remain governed
by their existing launch checks. Named-account cards continue to use
`st agent account` rather than the harness conversion command.

The same nested tables are accepted under `[crew.<name>.harness_options.<program>]`
in `shantytown.toml`. `chrome` must be boolean; `model` must be a nonempty string
(or JSON null). Malformed tables refuse before a card write.

`[model]` is the same table one axis over — harness picks the **program**, model picks what that
program runs — with the same two levels, the same precedence, and a card still beating both:

```toml
[model]
default = "gpt-5.6-luna"       # the fleet's model

[model.by_role]
administrator = "gpt-5.6-terra"   # …except these roles
```

Before this table, `model` was a **card field only**: a deployment that wanted its administrator on
the top model and its workers on a cheap one had to stamp the slug onto every card by hand, and
every card added afterwards silently reverted to whatever the harness defaults to. That is the same
"reads as configured, isn't" failure the card field itself was added to fix.

**Two differences from `[harness]`, both deliberate:**

- **The fallback is `None`, not a name.** `claude` is a sane fallback program; there is no sane
  fallback *model*. Saying nothing omits `--model` and lets the harness apply its own default —
  which is exactly what every deployment that never writes this table already gets.
- **The slug is not validated against a list.** Model names are the *provider's* vocabulary and
  rotate without a shantytown release, so a build-time allowlist would refuse a model newer than
  your installed version — wrong in the direction that blocks work. A bad slug still fails loudly,
  at launch, from the harness itself. The **role** half *is* validated, because an unknown role
  there fails the other way: it applies to nobody and reads as applied.

`st anchor <agent> --harness` prints the **resolved** answer, which is what the agent will
actually run.

---

## Setting up codex on a host

### Canonical tooling from Quipu

Deployments can select a Quipu entity as the authority for MCP definitions,
skill sources, and tooling instructions:

```toml
# <root>/shantytown.toml
[env]
QUIPU_SERVER = "https://knowledge.example.com"
SHANTY_TOOLING_MANIFEST = "urn:example:crew-tooling"
```

Skill sources may bind to local source roots through the deployment's `[env]`:

```toml
SHANTY_SKILL_SOURCE_ROOT = "/srv/toolkit"
CAMAYOC_SRC = "/srv/camayoc"
```

The governed manifest can then use `${SHANTY_SKILL_SOURCE_ROOT}/skills/search`
or `${CAMAYOC_SRC}/camayoc/skills/camayoc`. Only these two source-root references
are accepted; arbitrary environment expansion, missing/relative roots, and
parent traversal refuse provisioning. The deployment file takes precedence over
ambient environment values. Existing absolute, home-relative and workspace-relative
sources keep their behavior. Source availability and personal-skill replacement
checks still run before projection writes. Last-good snapshots retain the raw
references and bind them again to the current host configuration.

Install compatible source readers on every selected host before changing a shared
manifest. Change the authoritative graph through its governed write path, then
provision normally; do not edit generated skill links or host paths by hand.

The selected entity must have exactly one `rdf:value` literal containing this
versioned JSON document. Use an existing governed configuration entity type in
your graph. Keep shared credentials in `provision/secrets.env` or the environment;
the graph stores variable references, never bearer values.

For a named agent, optionally place raw `KEY=value` lines in
`provision/agents/<agent-name>/secrets.env`. The file must belong to the user
running `st`, have no group/other permissions (use mode `0600` or `0400`), and
must not be a symlink. These values override shared file/environment values
only for that agent; unspecified keys keep the shared defaults. Comments and
blank lines are allowed; quoting and shell expansion are not performed.
An absent file preserves shared provisioning. An invalid or unreadable file
refuses provisioning before rewriting the kit, rather than silently using a
different identity. Explicit `secrets=` passed by library callers remains an
authoritative override.

Named Codex credentials additionally require an independent
`settings/codex/agent-<agent-name>/config.toml`. A shared role config, or a
symlink to another agent/role config, is refused before any kit is changed.
Use the per-agent settings path when launching the agent.

Provisioning writes these values directly into private Claude and Codex
configuration files; it does not export them into the agent environment.
Activate and verify the server-side credential and all downstream mappings
before adding an agent override. This file selects an existing identity; it
does not issue or revoke credentials. The shared Unix account can read each
agent's files, so this provides attribution, not isolation from sibling agents.

```json
{
  "version": 1,
  "mcpServers": {
    "search": {
      "type": "http",
      "url": "https://search.example.com/mcp",
      "headers": {"Authorization": "Bearer ${SEARCH_TOKEN}"}
    }
  },
  "skills": {"search": "skills/search"},
  "instructions": "Use the search skill before investigating unfamiliar code."
}
```

Skill values are source directories, relative to each workspace or absolute
paths to a shared, maintained source. Each must contain `SKILL.md`. Provision
links the declared names into both `.claude/skills` and `.agents/skills`. It
records its links in `.shantytown-tooling.json` so a later manifest can retire
them without removing personal skills. Existing real directories under a
declared runtime name are preserved with a refusal; reconcile them before
launching. The receipt is bookkeeping, never the source of expected content.

Instructions are projected verbatim into a marked `shantytown:tooling` block in
both `CLAUDE.md` and `AGENTS.md`. Text outside that block survives. Either
symlink orientation is supported; separate rulebooks can retain their own
general instructions while sharing the canonical tooling block.
`AGENTS.override.md` shadows the projected Codex rulebook and is refused.
These files may be tracked in a workspace, so provisioning can create a
visible working-tree change. Commit projections through the workspace's normal
review process; correct the canonical instructions in Quipu before regenerating.

Provision reads the source on every launch. It renders `.mcp.json` privately
with resolved credentials, projects Codex `mcp_servers` with bearer environment
references, and removes MCP definitions retired from the manifest. Native Codex
approval policy remains controlled by the existing deployment approval setting.
The unrelated settings and hook trust ledger survive.

Ephemeral source jobs check repository trust files before provisioning, then
verify the complete kit before creating a runtime session. When a repository
tracks `.mcp.json`, provisioning preserves it and writes the job kit to
`.shantytown-mcp.json`. Only the initial check permits that shadow file to be
absent; the final check requires its recorded digest and selected servers.
MCP refusals name the full selected path and distinguish filesystem errors (with
errno), invalid JSON, and invalid document or server-map types. Content refusals
include the SHA256 of the exact bytes parsed. Provisioning attests consent settings
for task, review, merge and triage jobs across harnesses; allowlist reapplication
verifies that attestation before replacing permissions and recording its own bytes.
A refused launch settles its ledger record and tears down its owned workspace.

`st ops doctor` reads one fresh source snapshot per report and compares actual
configuration values, skill destinations, and instruction content against it.
Matching server names alone cannot pass a changed endpoint. Missing, rejected,
malformed, ambiguous, or truncated source data reports **UNKNOWN** and refuses
provisioning; it never falls back to an old local template. This is configuration
verification, not proof that a server is reachable or that an already-running
harness has reloaded its configuration.

To migrate, create and read back the canonical entity from an approved existing
kit, including its tooling guidance. Then select its IRI, provision a disposable
workspace for each harness, and verify doctor before converging the crew. To
change the kit, replace the entity's single `rdf:value`, then provision again.
Quipu reads use its existing server/auth resolver and the stable
`X-Quipu-Client: shantytown-tooling` attribution label.

Without `SHANTY_TOOLING_MANIFEST`, existing installations continue using
`provision/mcp.template.json`, workspace skills, and the local rulebook. Keep a
protected snapshot of those artifacts for rollback before migrating; removing
the source setting explicitly restores that legacy mode. An outage never
performs that rollback automatically.

### 1. Log in **before** you emit

```bash
codex login          # or: printenv OPENAI_API_KEY | codex login --with-api-key
```

Order matters, and this is the step that bites. `CODEX_HOME` is not just where `config.toml`
lives — it is also where codex keeps `auth.json`. shantytown points each role at a home *inside
the store*, so `st fleet roles set` **symlinks** your real `auth.json` into it. Emit before you log in
and there is nothing to link; you get an agent that starts, looks live, and cannot call a model.

`st fleet roles set` says so at the time rather than leaving you to find out:

```
⚠ no codex auth.json found — agents using <root>/settings/codex/worker will launch
  UNAUTHENTICATED. Run `codex login` (or set CODEX_HOME to a logged-in home before
  emitting) and re-run `st fleet roles set`.
```

A **symlink, never a copy**: the token stays in the one place you already manage, one
`codex login` refreshes every agent at once, and the store — a git repo in every deployment we
know of — never holds a credential.

Emission may run inside a managed Codex home whose auth link passes through the
role home. Provisioning resolves that chain and links the role directly to the
independent login file, so rewriting the role link cannot create a daemon/role
cycle. A regular credential already in the role home is preserved when there
is no independent login. An existing symlink cycle or resolution error is
reported without changing credential links; repair the cycle and emit again.

### 2. Declare it

Either the config table above, or `harness = "codex"` on the cards you want.

### 3. Emit

```bash
st fleet roles set <agent> worker
```

On a mixed crew this writes one artifact per **(harness, role)** pair — `worker` on Claude Code
and `worker` on codex are two different files, because which one a card reads is decided by the
program it runs:

```
<root>/settings/worker.settings.json            claude, all claude workers
<root>/settings/administrator.settings.json     claude
<root>/settings/codex/worker/config.toml        codex, all codex workers
<root>/settings/codex/worker/auth.json          → symlink to your ~/.codex/auth.json
```

The per-agent override still works and is harness-aware: `codex/agent-<name>/config.toml` beats
the role's file when it exists.

### 4. Launch

```bash
st agent new <agent> --dry-run     # look at the composed line first
st agent new <agent>
```

```
cd /w && SHANTY_ROOT=<root> CODEX_HOME=<root>/settings/codex/worker \
SHANTY_AGENT=dearing BOBBIN_ROLE=worker BEADS_ACTOR=dearing SEEDS_ACTOR=dearing ST_ROLES=worker \
codex --dangerously-bypass-hook-trust
```

Claude, Codex, OpenCode and AGY carry `SEEDS_ACTOR` from the crew card alongside `BEADS_ACTOR`,
so direct `sd` calls and child tools declare the same actor as `st` writes.
This declaration does not authenticate the agent or change signing policy.
Existing sessions receive it on their next normal launch.

[Ephemeral jobs](ephemeral-agents.md#the-session-process) ignore
`SHANTY_REMOTE_CONTROL` for Claude, Codex and AGY. Codex jobs skip the managed
package check and apply the job sandbox directly to the local process.

For crew with `[env] SHANTY_REMOTE_CONTROL = "true"`, Codex first starts the
managed standalone app-server daemon idempotently, then attaches the TUI only
when `remote-control start --json` reports `status: connected`, `timedOut: false`,
and exits successfully. Startup checks retry every half second for at most 20
seconds, with each CLI attempt capped at 5 seconds. Transient `errored` or
`connecting` states do not launch the TUI. A timeout prints the last safe status
and refuses attachment; raw provider output is not echoed. The daemon is not
stopped between attempts, and every attempt keeps the card's identity and policy.
After the old daemon stops, the readiness helper rechecks the named card's
startup lock before each start attempt. It uses the same ownership-checked
repair as an ordinary launch, so a lock left during pane replacement or a
failed start does not require a second manual launch. Fresh locks with uncertain
process ownership remain untouched; an unconfirmed connection still refuses
TUI attachment.

The launcher gives Codex the full readiness bound plus the normal five-second
UI observation window before reporting could-not-tell. This also protects a
cold cycle from falling back to a second launch while readiness is still running.
The longer observation budget applies to local Codex launches too; a ready UI
returns immediately, while a failed launch remains bounded.
Each card
gets its own identity-bearing daemon and socket under
`$XDG_RUNTIME_DIR/shantytown/codex/<agent>/` (falling back to the user's cache
directory); sharing one role daemon would make
tool shells and hooks inherit whichever agent started it. The per-card daemon home
links back to the governed config, login, and managed package payload; it is kept
separate from the existing `codex/agent-<name>` override namespace. The harness also
passes `--cd <workspace>`: a remote TUI inherits the daemon's directory otherwise,
regardless of the shell's preceding `cd`. Codex requires the official standalone
install at `<CODEX_HOME>/packages/standalone/current/codex`; an npm-only install can
run the TUI but cannot start Remote Control. If that managed payload is missing,
`st` warns with its expected path and launches local Codex without Remote Control.
This lets a new host start workers even when it inherits an enabled relay setting.
The warning also appears during `st agent new <agent> --dry-run`.

Launch leaves an identical standalone `current` symlink untouched, preserving
its inode and timestamps. A changed pointer is replaced atomically using a
temporary symlink beside it, for both the role and per-card daemon homes.

For discovery and phone enrollment of an **existing** crew server, use the
[phone access runbook](android-crew-sessions.md). It distinguishes explicit card
selection from the ordinary computer host, explains non-issuing inspection,
and records Android and lifecycle acceptance that remains unavailable. A
connected daemon or a manual code is not proof of phone access.

Install the standalone package under the `CODEX_HOME` named in the warning to
enable Remote Control on the next launch, or set `SHANTY_REMOTE_CONTROL = "false"`
under `[env]` in `shantytown.toml` to keep Remote Control off. The fallback does not
change that file, install packages, or remove the worker's governed settings.
An installed payload still uses the daemon path; invalid boolean settings and
daemon startup failures still refuse rather than silently switching modes.

Before starting a pane, the launcher checks known model compatibility floors
against the selected executable's `codex --version`, with a five-second timeout.
`gpt-6.1-sol` requires Codex 0.160.0 or newer. Remote Control checks the managed
payload in the selected role or agent home. Local standing launches check
`codex` on PATH.

Bound jobs keep their own `CODEX_HOME` and run the resolved executable under
`settings/codex/worker/packages/standalone/current/codex`. A missing or
non-executable payload, or a link outside the worker package, refuses launch.
The shared PATH shim can change between role launches without redirecting a job.
For these jobs, `gpt-6.3-astra` requires Codex 0.177.3 or newer. An older version,
failed probe, or unrecognizable version refuses the launch and names the model,
minimum version, selected executable, and home to update. The launcher does not
change the model or update packages itself. Other models retain their existing
launch behavior; passing this check does not prove account access to a model.

Unlike Claude's compatibility default, an absent `SHANTY_REMOTE_CONTROL` does not
opt Codex into this new binary prerequisite. Set the deployment value explicitly to
enable or disable Remote Control for Claude, Codex and AGY.

`--dangerously-bypass-hook-trust` is a **default** here, and it is the only `dangerously-` flag in
this repo that is not opt-in per card. It does not widen what the model may do — that is
`--dangerously-bypass-approvals-and-sandbox`, which stays per card via `dangerous: true`. It says
*"run the hooks in the home I wrote myself"*. Without it codex declines to run any hook it has no
persisted trust record for, and the role's whole stop routing would be present, wired, and inert.

### 5. Check it landed

```bash
st fleet roles --check          # reads the routing back OFF DISK, in whichever format
st anchor <agent> --events
```

`hooks: ok` here means the artifact that card will actually read carries the stop directions its
position in the tier requires. It is a readback, not a claim by the emitter.

---

## What works across a mixed fleet

**The tier is program-blind.** A codex worker sends its stop event with
`python -m shantytown.stop_event send` and a Claude Code lead drains it — those hook commands are
shantytown's own CLI, not either program's. So a codex worker under a claude lead under a claude
administrator routes exactly like an all-Claude-Code crew, and the reverse works too.

**A codex card can hold any role, including lead and administrator.** codex's Stop hook parses
`{"decision":"block","reason":"…"}` (or exit 2 with the reason on stderr) and feeds the reason back
to the model as a continuation prompt — the capability the tier gates on. This reverses what this
repo said before; the evidence, and the cost of the reversal, are in
[`adapters.md`](adapters.md#what-the-second-implementation-actually-cost--the-seam-codex-moved).

**Card fields honoured on codex:** `role`, `reports_to`, `workspace`, `model` (→ `--model`),
`dangerous` (→ `--dangerously-bypass-approvals-and-sandbox`), `roles`/`domain` (carried as
`ST_ROLES` / `ST_ROLE_DOMAIN`, opaquely).

Spec-notice emission and accepted harness input are separate evidence states.
See [Stop spec-notice evidence](spec-observation.md) for the conservative native
archive adapter, exact identity reader, UNKNOWN states and live qualification gates.

A legacy `chrome: true` preference, or `harness_options.codex.chrome`, is
retained with an explicit unsupported-option notice. Codex receives neither
`--chrome` nor `--no-chrome`; returning to Claude restores its own preference.

---

## What does NOT work yet

Codex workers project the Bash guard, a patch adapter for `apply_patch` and
the MCP matcher when `SHANTY_MCP_GUARD` is configured. See
[worker hook contracts](hook-parity.md) for the difference between projection
and verified native enforcement. Other tool spellings need independent proof.

### What CLOSED, and how

`st ops doctor` now reports Codex's installed version and independently probes the
hooks floor by requiring `--dangerously-bypass-hook-trust` in `codex --help`.
The capability probe—not a version comparison—decides the verdict: missing
Codex and a present CLI without hooks both fail loudly, while a failed help
probe is unknown rather than clean.

Codex liveness now uses the measured persistent status line
`<model> <effort> · <workspace>`, matched only in the pane tail. It is present in
both idle and busy captures and absent from the directory-trust picker, so
`st agent new` can observe a healthy launch without rubber-stamping a blocked process.
The same signal drives `st crew`; unclassified live panes are named and counted
as UNKNOWN instead of disappearing between the free and busy totals. Codex
approval bypass is read from the live process flag because its status line does
not render that posture.

The workspace-delivered hooks closed in aegis-jlmqn. Provisioning now merges metrics capture,
the non-admin untracked-work nudge, and the stale-tree advisory into the Codex role or agent
`config.toml` on every launch, preserving the existing stop routes and operator keys. A live Codex
0.146.1 run measured all three mechanisms: metrics wrote `apply_patch` and `stop` events, the
untracked ledger refreshed its hooked verdict, and an edit in a one-commit-unpushed clone wrote the
stale finding. The same edit in a current clone produced no stale finding (the negative control).
Codex supplies apply-patch input as a patch string rather than Claude's `file_path`; the stale guard
adapts that payload explicitly.

The Bash guard used to be in that table. It came out by **measurement**, and the shape of the fix is
worth more than the fix:

| question | how it was answered |
|---|---|
| what does codex call its shell tool? | `scripts/probe-codex-pretooluse.sh` — a matcher-less `PreToolUse` hook dumped every payload it was handed. **`tool_name` is `Bash`; `tool_input` is `{"command": …}`** — byte-identical to Claude Code. |
| does a matcher on it actually fire? | the same run carried **seven** candidate matchers, six of them expected to fail. `"Bash"` fired; `"shell"`, `"exec_command"`, `"unified_exec"`, `"local_shell"`, `"bash"` and `"apply_patch"` were silent. The failures are the result: they show the matcher **discriminates**, so the one hit is not a match-all. |
| does the guard st SHIPS refuse a real command? | `scripts/probe-codex-bash-guard.sh` — config generated by `codex.settings_for_role`, guard taken from the live `SHANTY_BASH_GUARD`, run against codex-cli 0.146.1. Asserted from **codex's own accounting** (`hook: PreToolUse Blocked`, and the absence of an `exec` record) rather than from the agent narrating a refusal — the first draft passed on that narration and would have certified a guard that never ran. |
| was the block the *guard's* decision? | `--control` swaps in an allow-everything guard and asserts the same command **runs**. Without it, "codex refused" has three candidate causes and the probe attributes none of them. |

Because the vocabulary turned out to be identical, the guards themselves needed **no translation** —
`bd-store-guard` and `crew-only-guard` were run unmodified against a real codex payload and refused
exactly what they refuse on Claude Code, while benign commands passed.

`st fleet roles --check` now reads the guard **back off disk** for a codex role, as a fourth leg beside the
stop routing. It has three states, not two: a command, `""` for *read it, there is none*, and
cannot-tell for *could not read*. Collapsing the last two is what makes an unguarded agent look
healthy, which is how this gap survived — every other leg was green and printed `hooks: ok`.

---

## Reference

### Precedence

| what says it | where | beats |
|---|---|---|
| the card | `harness` on `<root>/crew/<agent>.json`, or `[crew.<name>] harness` | everything |
| the role | `[harness.by_role] <role> = "…"` | the fleet default |
| the fleet | `[harness] default = "…"` | the built-in default |
| the built-in | — | `claude` |

Same ladder for the model, one axis over:

| what says it | where | beats |
|---|---|---|
| the card | active `model`, then `harness_options.<selected>.model` | role/fleet defaults |
| the role | `[model.by_role] <role> = "…"` | the fleet default |
| the fleet | `[model] default = "…"` | saying nothing |
| nothing | — | no `--model` flag; the harness picks |

The launcher exports `SHANTY_MODEL` with the exact resolved selection sent to
`--model`. Claude and the Codex client inherit it; the Codex remote daemon receives
it before starting, so its tool shells inherit the same value. With no declared
selection, the launcher clears an inherited `SHANTY_MODEL` and omits `--model`; it
does not guess the harness default. Existing sessions keep their launch environment.

Both config halves are validated **at load**, and each catches a different silent failure. An
unimplemented harness name is refused, because a typo in `default` moves every card in the fleet
and would otherwise surface as `st agent new` failing agent by agent — a fleet-wide config error reported
as a per-agent launch failure. A role nobody has is refused for the reason every table in that file
refuses unknown keys: a rule that applies to nobody reads as applied.

A card naming a harness this build does not implement is **refused**, never quietly replaced with
the default — a card that asks for a program this build lacks and silently gets `claude` is a launch
that succeeded at being the wrong thing.

### `claude` and `codex`, side by side

These two can hold any role. `opencode` and `agy` cannot hold a stop for delivery, so they run as
workers only; [Local models and OpenCode](local-models.md) and the
[Antigravity section](#antigravity-cli-agy-experimental) below cover them.

| | `claude` | `codex` |
|---|---|---|
| artifact | `<role>.settings.json` | `codex/<role>/config.toml` |
| format | JSON, Claude Code's hooks schema | TOML, `[hooks]` (same matcher-group shape) |
| how the launch points at it | `--settings <path>` | `CODEX_HOME=<dir>` (absolute, always) |
| blocking stop hooks | yes | yes |
| per-card permission bypass | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` |
| model flag | `--model` | `--model` |
| browser | `--chrome` / `--no-chrome` | none — preference retained with a notice |
| pane-reading (is it live?) | measured | measured on a live pane: the persistent status line |
| compaction hook (`PreCompact`) | **yes** — `shantytown.precompact` writes a checkpoint at the boundary | **none exists** |
| so: handoff-before-compaction | automatic backstop + the st lines | the st lines ONLY, plus the `st agent cycle` durable gate |

### Handoff before compaction (aegis-902vnu)

Stiwi, 2026-09-03: *"you should be handing off before compaction same with all st agents"*.

st's existing handoff lines (400k idle, 600k mid-haul) are "before compaction" only if the harness
compacts LATER than they fire — and st reads no harness's compaction threshold. The asymmetry in
the table above is the whole design constraint:

* **Claude Code** fires `PreCompact` at the true boundary. `shantytown.precompact` runs there,
  MEASURES the depth into `<root>/compaction.jsonl`, and writes a checkpoint onto the held bead if
  the agent has not written one since the last boundary. Its stdout becomes the compaction's
  `newCustomInstructions` (read out of the 2.1.260 binary's `executePreCompactHooks`), so it also
  tells the summariser to keep landed-vs-local, the next step and the rollback. **It never blocks**:
  a blocked compaction leaves the session `continuing uncompacted`, walking into the hard context
  wall, so a refusal removes the relief valve rather than buying time.
* **Codex** has no such event, so it gets the two things that do not need one — a nudge at the
  pre-handoff line (`triage.PRE_CYCLE_THRESHOLD_K`, one step before the cycle prompt) and a gate in
  `st agent cycle` that refuses a relaunch when the held bead carries no comment from the agent since its
  last launch. The gate has THREE states: a tracker it cannot read is *could not tell*, which warns
  and proceeds — an agent that cannot cycle keeps filling, which is the failure being fixed.

Why the thresholds are not constants in one place: Claude's auto-compact fires at
`window - min(maxOutputTokens, 20000) - 13000`, so ~967k on a 1M-window model (far above both st
lines) and ~167k on a 200k-window one (**below both** — that agent compacts before st says
anything). The line moves with the MODEL, not the harness. `compaction.jsonl` is what will answer it
per agent; codex has produced no points yet.

The codex column was first read out of `openai/codex` `main` on 2026-08-06, with the source file
named beside each fact in [`shantytown/codex.py`](https://github.com/intigraph/shantytown/blob/main/shantytown/codex.py). There was no codex
binary on the machine that wrote that first version, and a guess about another CLI's flags is
exactly the kind of code that looks shipped and has never run. The pane-reading patterns were
measured later, on live Codex panes.

### Editing an emitted artifact by hand

You may. `st` owns the hook **events** it emits and replaces those wholesale on the next
`roles set` — a stale stop direction must never survive a rewrite — and everything else in the file
is yours and is preserved. That includes codex's `[hooks.state]` trust ledger, and anything you add
alongside (`model`, `shell_environment_policy`, an MCP server).

One cost specific to TOML: the merge is a parse-and-re-emit, so **comments and key order do not
survive** a re-emission. The alternative — surgically editing your TOML as text — is a parser we
would have to be right about every time, and being wrong there corrupts the file that decides how
the agent runs.

### Writing another harness

Start with `shantytown/harness.py` and one card. Use the
[harness qualification checklist](harness-qualification.md) before enabling any role. The interface is in
[`adapters.md`](adapters.md#what-the-second-implementation-actually-cost--the-seam-codex-moved);
`ClaudeHarness` and `CodexHarness` are the full worked examples (`opencode.py` and `agy.py` are
smaller ones), and `tests/test_codex_harness.py`
separates *claims about the program* from *claims about the seam*, which is the split to copy.

Nothing in the tier, the emitter, the resolver or the capability gate should need to change. If it
does, that is the leak, and it is the signal the two-implementations rule exists to produce.

### Claude metrics on a fresh host

Emitted Claude role settings include metrics capture for `PreToolUse`,
`PostToolUse`, `PostToolUseFailure`, and `Stop`. No MCP provisioning template is
required. The command carries the installed Python interpreter and the selected
store root, including paths containing spaces.

On launch, provisioning reads the selected role or per-agent settings file and
supplies workspace capture only for events that file does not already provide.
This keeps older settings collecting and removes legacy workspace registrations
when a role is regenerated, without double-counting. Other workspace hooks and
permissions survive. The launcher performs this before the agent starts; the
agent never needs to edit its own settings. Already-running sessions pick up the
change on their next launch. `st agent stats <agent>` verifies recorded events;
an emitted hook alone is not proof that a running session has fired it.

### Plain prompt retrieval on AGY and OpenCode

A configured `UserPromptSubmit` command can return JSON
`hookSpecificOutput.additionalContext` or a plain retrieval result. For a
nonblank prompt, the command must succeed. Its plain stdout must fit in
64 KiB of UTF-8 (including all line-ending bytes) and start with a header like the following followed by a nonempty body.

```text
Search found 2 relevant files (2 direct) [injection_id: example-1]:

=== Source Files ===
```

The parenthesized counts are optional. Keep diagnostics on stderr. AGY delivers
the note on the first invocation. OpenCode delivers it on the next system
transform for that session and discards pending notes on replacement or idle.
OpenCode rejects invalid UTF-8 in plain retrievals. Truncated output could hide
a refusal. When hook stdout exceeds 1 MiB, OpenCode rejects the prompt for
UserPromptSubmit, denies the tool for PreToolUse, and requests continuation
for Stop.

### Incident recall on the first task message

Both harnesses emit `UserPromptSubmit` beside the existing session-start
query-first guidance. It queries the provisioned Bobbin HTTP MCP archive tools
once per session or explicit task dispatch, with a two-second retrieval budget.
Historical excerpts are bounded and labelled untrusted; unavailable archives do
not block the prompt. No HTTP Bobbin adapter means no archive request. See
[incident-recall.md](incident-recall.md) for configuration, duplicate suppression,
the measured hook contract, and the 30-item inferred benchmark seed set.

Claude and Codex launches carry the configured non-secret graph settings
(`QUIPU_SERVER`, `SHANTY_ONTO_NS`, `SHANTY_CANONICAL_SOURCE`, and
`QUIPU_HOOK_GROUP`) from deployment `[env]`, with ambient values as fallback.
Claude also receives them in its settings `env`. Codex carries them into both
the local client and the Remote Control daemon so Stop-hook children inherit
the configured capture group. Values are shell quoted; credentials are not
part of this allowlist. Already-running sessions need a normal relaunch to
receive a changed group.

### Daemon package storage

On Linux, Remote Control keeps each card's socket and transient control state in its short
runtime home. Its app-server daemon package directory points to one user-owned,
mode 0700 directory under `XDG_DATA_HOME/shantytown/codex/packages/`
(defaulting to `~/.local/share`). The package, current pointer and native
installer lock are shared; socket, daemon control and session state remain
separate per card. This keeps downloaded releases off the runtime filesystem
and avoids duplicate payloads. Standalone CLI release sharing is unchanged.

Provisioning retains `current` as a relative link to its selected persistent
release under the native installer lock. The normal readiness command is wrapped
so a native updater's absolute per-card runtime link is normalized after either
success or failure. Removing the runtime home then leaves the shared release
resolvable. A missing, external or RAM-backed selected release refuses; no
fallback release is selected and no payload is deleted.

The TUI and the daemon run different packages. The pane's TUI runs the role's
`<CODEX_HOME>/packages/standalone/current`. The daemon, which talks to OpenAI
and owns the model list, runs the shared daemon package's `current`. Upgrading
only the standalone package therefore upgrades only the client. Before
`remote-control start`, the readiness wrapper therefore carries the shared
daemon package forward to the role's standalone release. It refuses a standalone
release that is not a user-owned directory or that sits on tmpfs or ramfs. It
copies that release into a private staging directory beside the package and
verifies the copy by manifest without holding the native installer lock, because
copying and hashing a release can take seconds. It takes the lock only to
recheck the selected release, rename the verified copy into the shared
`releases/` and repoint `current`. Provisioning and upgrades that find the lock
held wait up to 60 seconds for it before refusing, so a card launched during
another card's upgrade waits for it to finish.
The upgrade only moves forward. A
role whose standalone is older never downgrades the package shared with other
roles. An existing release of the same name with different bytes is refused and
preserved. A refused or busy upgrade keeps the old release, prints
`codex release: daemon package upgrade refused: ...` and still starts the card.
A running daemon keeps the release it was started from until its next start.
`st crew` reads each live daemon's release from `/proc/<pid>/exe`. It warns about
any daemon whose release differs from its role's standalone `current`, and it
reports UNKNOWN if the process scan fails or either release is unreadable.
If the daemon is older, use `st agent cycle <agent>` to restart it. If the
TUI is older, upgrade the role's standalone package. Cycling the daemon
cannot downgrade the shared package.

On Linux, provisioning refuses a destination on tmpfs or ramfs, an unknown
mount, an unexpected package link, or a destination with foreign ownership or
nonprivate permissions. Existing real package directories migrate only after the normal sanctioned
Remote Control stop, before readiness starts a replacement. Linux process
custody checks every readable same-user executable, mapping and descriptor.
Protected processes require readable cmdline, comm and start identity; plausible
Codex/payload consumers or unknown identity refuse. Identified non-payload
processes are reported as BOUNDED, never established deletion custody. Copy manifests bind bytes, modes and internal
links; a conflicting shared version preserves the old directory. A late
reference preserves the moved backup. Every successful migration also retains
its original tree in same-filesystem quarantine and reports its path and coverage.
No automatic deletion is provided. Keep quarantine for at least one full natural
cycle of every live Codex card, recording failures and per-card evidence. At a
sanctioned stopped boundary rollback by removing only the expected disk package
symlink and renaming the retained tree back; preserve the shared disk payload.

An empty shared directory prepared by a fresh card is seeded from the stopped
card under both provisioning and native installer locks. The existing native
lock inode is preserved; a nonempty mismatched package still refuses and keeps
the original. Copy or partial-publication failures leave the original card
package in place.

The migration shares the native installer
lock inode and serializes provisioning; it never forces a cycle, deletes live
releases or falls back to downloading into RAM. The harness leaves other platforms' existing package launch path unchanged;
calling the Linux migration helper there directly refuses.

## Work-class admission

When `[governor] admit_class = true`, Claude and Codex may author any work,
including unlabelled and routine items. Prefer Claude for designs and important
Quipu code; that preference does not exclude either authoring harness.
`work:review` requires Codex, even alongside `work:claude-authorized` or important
class labels. Missing or unreadable exact labels cannot establish that a Claude
assignment is authoring rather than review, so remain refused for Claude.
Explicit targets keep their configured harness, and an ineligible target is
refused before dispatch writes. See [work-class routing](work-class-routing.md).

A name in `class_exempt` receives an exemption only when the actual crew
card has the `administrator` role and the exact item is readable authoring; it never authorizes non-Codex review. A lead,
keeper or worker cannot obtain an exemption from the name alone. This filter never waives usage floors, freezes,
drains, holds, plate limits or busy-pane checks. Review identity and review
eligibility retain their separate normal admission checks.

The generic default remains `admit_class = false`; disabling the optional
filter does not change any other governor or dispatch safeguard.

## Antigravity CLI (`agy`, experimental)

`harness = "agy"` selects Antigravity CLI 1.4.12 or later. A workspace is
required. The normal harness-switch command preserves other harness profiles;
`harness_options.agy.model` and `harness_options.agy.effort` select its model and
reasoning effort. The browser option remains a Claude preference. Agy launches
with its sandbox and `useG1Credits = false`; st never enables paid credit fallback.

Remote Control is off by default for AGY. If your deployment already sets
`SHANTY_REMOTE_CONTROL = "true"` under `[env]`, the next interactive AGY crew
launch or resume opts in without any configuration change. `st` adds only
`--remote-control` to that session. It never passes `--remote-agent`, adds
credentials or starts a global daemon. AGY uses the same boolean parser as
Codex. An invalid value refuses interactive crew launch. Bound jobs and
headless reviews ignore the setting and stay local.

The session settings pointer is `settings/agy/<role>/settings.json` (or an
independent `agent-<name>` override). Those settings carry st's canonical hook
commands. A separate sibling `launch-settings.json` contains only agy-native
settings and is passed to `--settings`; canonical st keys are not valid provider
settings. Agy does **not** execute hooks from `--settings`. Provisioning
projects the native definitions into `<workspace>/.agents/hooks.json`, preserving
personal named hooks, and MCP entries into `.agents/mcp_config.json`. Existing
`.agents/skills` links and the shared `AGENTS.md` instructions are reused. The
operator's global configuration is never rewritten. Dynamic HTTP header helpers
and named account profiles are currently refused rather than translated silently.

A native SessionStart receipt binds the session, running process/start time,
workspace, canonical and native settings hashes, and projected hook hash. A settings pointer alone is
not evidence that agy loaded the hooks. `st ops doctor` reports projected hooks
and native receipt separately. Missing, changed or stale proof stays UNKNOWN.
For an idle Stop with `terminationReason` equal to `NO_TOOL_CALL`, hooks can
request one continuation per conversation turn. Later Stop observers still
run with `stop_hook_active=true`. A private marker in `.agy-stop` beside the
settings file survives process restarts and SessionStart. PreInvocation zero
with nonblank user input replaces it with a fresh turn token, even for repeated
text. A delayed Stop cannot claim a successfully rotated token. If replacement
fails, the adapter tries to remove the old token under the lock or mark it
claimed. After removal, the next Stop can create a fresh token. After a lock
or invalidation failure, the adapter retries once before running prompt hooks.

If both attempts fail, stderr reports `Stop turn boundary unrecorded`. Prompt
and Stop observers still run, but turn isolation is lost. Once access returns,
a delayed Stop may continue the wrong turn or a prior claim may suppress its
retry. Pause the conversation, let outstanding callbacks drain, restore access
to the private marker directory, then submit a fresh nonblank prompt. Resume
only after PreInvocation zero succeeds without that warning.

The conversation owner must retire the marker when permanently discarding
a conversation, after its callbacks have drained. Use the original canonical
settings path and exact native conversation ID, even if no hook blocked.

```sh
python -m shantytown.agy_stop --settings "$settings" --retire "$conversation_id"
```

Repeating this command is safe for a discarded ID. Never retire a conversation
that can resume. Neither idle Stop, process exit nor marker age proves completion.
The adapter keeps all other markers and the shared lock directory intact.

Agy remains worker-only until a normal installed blocking drain is qualified.
Unmeasured tool identities are refused; readiness/paste auto-clear markers remain
empty until a qualified TUI session establishes them. Fresh isolated TUI profiles
can require interactive Terms/Data Use setup; st never accepts it automatically.

AGY task jobs refuse `--read-only` at spawn and when composing a saved task.
For profiled tasks the projected PreToolUse guard also rechecks the recorded
mode on every translated action. A read-only record denies even reads through
that guard. A server profile alone cannot constrain shell commands or file
edits. Before enabling this mode, an installed AGY session must demonstrate
that every native tool path runs a mandatory guard before any effect, including
when the guard is missing or fails, and that only scoped reads and the bound
report can pass. SessionStart proof and synthetic hook tests cannot establish
that guarantee.

A provider can register one matching completion hook through a hook bundle.
Use this entry in the bundle's `hooks` array, replacing the example command
with the provider's executable.

```json
{"event":"PostToolUse","harnesses":["agy"],"payload":"agy-completion-v1","command":"example-provider record"}
```

The provider receives JSON on stdin with `session_id`, `tool_use_id`, `cwd`,
`tool_name`, `tool_input`, `tool_response.error` and `hook_event_name`.
AGY trims the error before running post-tool hooks. Stats and the provider
treat missing, empty or whitespace-only errors as success. A nonblank error
selects `PostToolUseFailure` for the provider. A non-string error stops
dispatch before any post-tool hook runs.
Raw results, prompts and transcript paths are excluded. The provider must
verify native support before writing, redact sensitive input and errors,
and exit nonzero if it cannot confirm storage. After recording, exit zero
and write one JSON receipt to stdout with exactly these fields.

```json
{"payload":"agy-completion-v1","source":"agy","session_id":"s1","tool_use_id":"c1","outcome":"success","recorded":true}
```

Echo both identifiers and use `failure` for a failed call. The bridge checks
the receipt against the completion. Missing or conflicting identity, duplicate
matching providers, unsupported payloads and invalid receipts fail without
retry or disclosure of provider output. Hooks without a `payload` retain the
ordinary hook input. The bridge does not inspect shell commands, so remove
any legacy forwarding hooks when registering a provider. No provider is
enabled by default.

If a completion is delivered again after a lost receipt, local AGY stats
count the same `session_id` and `tool_use_id` once, including failed calls.
This count does not confirm provider storage. Each delivery still requires
a valid receipt when a provider is configured.

The opt-in governor source is `agy_usage`. It invokes the zero-model-turn
`agy -p /usage --output-format json` command and requires an exact group name.
Only the successful zero-turn `usage` envelope is supported. The separate
`agy usage --json` command has no verified response contract here.

For weekly telemetry in a fleet with an active base governor, keep the
existing harness cap (shown as 2) and add the source and group to that
same table. Leave the harness without tiers to keep admission unchanged.

```toml
[governor.by_harness.agy]
max_agents = 2
source = "agy_usage"
limit_id = "Gemini Models"
```

Use `Gemini Models` for the qualified Gemini 3.x Flash and Pro models.
For Gemini 4 Argon set `limit_id = "Gemini 4 Argon"` instead. Confirm the
model and exact group before enabling the reader. There is no default.
On the `agy ok` line from `st crew --governor`, the second triplet is
`seven_day`. A weekly `remaining_fraction` of 0.75 gives `25/-/…` and
1 gives `0/-/…`. A failed sign-in, missing or duplicate weekly bucket,
expired reset or malformed response leaves weekly usage unknown (`?/?/?`).

To also enforce a weekly drain and freeze on signal loss, use this policy:

```toml
[governor.by_harness.agy]
source = "agy_usage"
limit_id = "Gemini Models"  # choose the group of the selected model
on_signal_lost = "freeze"

[[governor.by_harness.agy.tier]]
at = 100
window = "seven_day"
action = "drain"
```

`Gemini 4 Argon` has a separate quota. General Gemini availability must never
stand in for Argon availability. Missing groups, malformed fractions, absent
windows and failed quota commands are UNKNOWN. Reset times schedule another
read; they do not establish refilled quota. Token counts are available from
headless results; native pane transcript usage and API-equivalent dollar costs
remain UNKNOWN until qualified/configured.

### Offline headless review adapter

For offline qualification, call `shantytown.agy_headless.run(root, name, binary=path)`
from the live review workspace with an absolute path to a trusted fake agy.
The adapter requires an existing agy ledger entry with an explicit model and
PR head, a verified JobSpec and both provisioned workspace files. Protected
UID jobs remain unsupported. No dispatcher selects this adapter automatically.

The child receives a fresh HOME without credentials and a stream-json user
message containing the response contract followed by the full startup brief.
Only anonymous Quipu reads explicitly approved by the job and enabled on the
server are supported. Between init and result, the offline fixture accepts only
tool call steps. Each must match one PreToolUse and one PostToolUse in order,
with the same call ID, server, tool and arguments. The post hook requires
nonblank MCP text and explicit `isError: false`. Any supplied hook status must
be `SUCCESS`. A standalone result, denied attempt, missing or duplicate terminal
event, or changed binding stops the review before reporting.
A successful response must echo the job name, forge, repository, PR number and
head. The adapter invokes the ordinary spawn report once and checks the stored
receipt. Tests isolate signing, forge actions and delivery. Live authentication
and native stream compatibility remain unqualified.

### Attended advisory review jobs

The existing `st work jobs run <name>` surface supports a manual `agy_review`
action. It requires `retry.max = 0`, a timeout of at least 900 seconds, an exact
open PR head, and an explicit qualified Gemini model. It runs without a pane.
Automatic/unattended launch and the protected-UID admission rules are unchanged.
Deployment delegation to Chaski still refuses local job execution.

```toml
# <root>/jobs/review-example.toml
name = "review-example"
timeout = "16m"
[trigger]
manual = true
[retry]
max = 0
[action.agy_review]
repo = "example/project"
pr = 42
head = "0123456789abcdef0123456789abcdef01234567"
model = "gemini-3.8-flash-low"
result_dir = "reviews/example-42"
```

Each attempt uses an empty workspace and a temporary private HOME containing
only a real 0600 copy of `antigravity-oauth-token`. The copy and temporary
conversation state are removed on every exit. Native hooks deny all tools;
PR descriptions and diffs are untrusted data. Jobs serialize under one local
subscription lock, check the selected quota before dispatch, disable credit
fallback and never retry. A model mismatch, tool attempt, timeout, nonzero exit,
workspace mutation, empty response or invalid verdict schema yields no verdict.
Raw events, stderr and metadata remain private in the result directory.

Posting is separate: `python -m shantytown.agy_job ... --post` explicitly posts
an advisory only after rechecking the bound PR head and open state and rejecting
internal identifiers. This is not a native review approval or an author identity
change; a non-author crew reviewer must validate and record the native review.
Review-fix execution, named account switching, and unattended review authority
are not enabled by this initial adapter.

Codex crew launches wait up to 60 seconds for an idle, empty composer.
The dim welcome suggestion and warning count can remain visible. Launch
success requires an observed submission. Durable local inbox sends keep
the pointer unread unless the observed submission matches the pane and body.

A wrapped, nonempty Codex prompt just outside the eight-row tail can still
report queued input when the styled model and path form the final row.
This observation blocks typing. Automated submission, retries and recovery
still require independent evidence of the composer. Both readers check the
full 80-row composer range above the eight-row footer search area. Competing
prompts without a clear frame boundary or a Codex prompt in a clipped search
window give an unknown result. Automation must withhold typing, submission
and clearing until the composer can be identified.

For direct and queued Codex jobs, `startup_composer` summarizes the last
pre-send capture. It records the gate (ready, refused, waiting or signed-out),
one-based look, styling, busy and absent flags, captured rows and longest
attribute-stripped row in characters. These describe the capture including
history, not the pane size. After trimming blank padding, the conflict check
scans rows from `window_start` (zero-based) up to `trimmed_rows` (exclusive).
`clipped` means rows exceeded that 88-row window. Counts saturate at 65535.
A ready gate alone does not prove submission. Startup delivery failures
report the exception type and omit the message, which can quote pane text.

When Codex refuses input before typing, the ephemeral job record can retain
`startup_composer_refusal`. Its values are `prompt-style-absent` (even when
other rows have styling), `conflicting-cues`, `clipped-view`, `queued` or
`unknown`. The field contains no terminal text. A busy timeout alone leaves
it absent. The failure summary stays unchanged for existing counters.

Codex live delivery uses Tab to queue during a turn, including when a tall
composer hides `Working` but the current model footer still advertises
`tab to queue message`. Idle composers use Enter. A quoted hint in message
text does not authorize Tab. Queue observation preserves pending custody;
it is not a delivered-message receipt.

Claude and Codex launch commands replace the launch shell with the agent after
workspace, account and daemon preparation. This keeps the agent visible as the
pane foreground process through credential and identity-isolation wrappers;
resolved forge credentials still travel only in the execution environment.

Crew launches export the card role in `SHANTY_TASK` and `QUIPU_TASK`, and
the card name in `QUIPU_AGENT`. Ephemeral launches use their job kind and item
as the task label. Child tools inherit these request attribution labels.

The transcript Stop worker drains diagnostics into private `history/worker.log`
segments. The current segment and `worker.log.1` each hold at most 2 MiB;
concurrent workers share that budget. Rotation bounds diagnostics during a
noisy capture, rather than waiting for another stop. An oversized existing
segment retains only its newest 2 MiB when the next diagnostic arrives.
Transcript JSONL, manifests and `hook.log` are outside this diagnostic limit.

## Concurrent harness changes

A harness switch locks the agent before preparing account settings. It checks
the original card again under that lock and keeps the lock through save and,
for an immediate switch, delivery or rollback. A second switch for that agent
must wait before it can regenerate the account home.

After a deferred switch, the next ordinary launch prepares the account home
once. It provisions the MCP kit into that home and sends the command composed
for it. Rebuilding the home from role settings at send time would discard the kit.

Codex configuration writers share a directory lock. A deferred switch holds it
while rechecking hooks and saving the card. Launch holds it from provisioning
through command delivery, including the final checks and card save for an
immediate switch. If the save fails, rollback finishes under the same lock.

When the destination was absent, publication creates it without replacing a
file that appeared during
rendering. If the filesystem cannot do this, publication fails. For an existing
file, the writer checks the previous contents before replacement. An external
writer that ignores the lock can still change an existing file between the
check and replacement, or after validation and before launch. Keep such writers
out of the settings directory during conversion and launch.

Codex itself and text editors are such writers. So is an older `st` that is
still running from before this lock existed. Claude, agy and OpenCode settings
have no directory lock: `st` replaces those role files atomically, but a role
emission can land between the last hook check and the moment the program reads
its file.
