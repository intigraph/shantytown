# shantytown — first-class defaults, pluggable everything

> Stiwi has now said the same thing three times about three different layers: *"bring your own panes"*,
> *"bring your own tracker"*, and *"first class support for claude code but make it plugable so
> opencode and codex and stuff can be swapped"*. That is **one design stance, stated three times.**
> This doc states it once.

## The stance

**First-class means: it ships, it's the default, it's the one we test against, and it's allowed to be
good.** Pluggable means: it sits behind an interface narrow enough that a second implementation is a
weekend, not a fork.

These are not in tension. The tension people expect — "if you make one first-class, the abstraction
rots" — is real, and it has exactly one cause: **the abstraction was designed from one implementation
and never run against a second.** So the rule below is not about taste. It's a test.

## The rule: two implementations or it isn't an interface

Every adapter layer ships **two** implementations from day one. The second one exists to prove the
first didn't leak.

| layer | first-class (default) | the second implementation, which is the *proof* |
|---|---|---|
| **registry** *(identity)* | **quipu** | `files` — a flat registry of generated cards, and the CLI's default. `toml` — hand-written `[crew.<name>]` tables, read-only. **Required layer; still needs two impls.** |
| **runtime** | **Claude Code** | **codex** — shipped. `shantytown/codex.py`. `opencode` and experimental `agy` also ship, as workers only. |
| **tracker** | **beads** | `files` — a directory of JSON files. Zero dependencies. `br`, `seeds` and the self-hosted forge adapter also ship. |
| **panes** | bare `tmux` | `shanty` / `herdr` adapters, later |
| **context** | **bobbin** | none-adapter (returns nothing, harness still works) |
| **knowledge** *(planned — not built)* | quipu | none-adapter |
| **shuttle runs** | quipu windowed graphs (`shuttle_runs.py`) | `NoShuttleRuns` — the negative control |

**shuttle runs** is the events layer extended, not the knowledge layer built: `st ops subscribe`
polls shuttle's workflow runs out of quipu's windowed operational graphs (scope named explicitly —
the `urn:shuttle:dataset:open` dataset — because a default-graph read returns silent zero rows) and
routes new run states to the administrator. The reserved knowledge layer (aegis-ks9b) stays
reserved; nothing here reads or writes `Knowledge`/`Fact`/`Episode`.

The **registry** row is the one that breaks the pattern and it's worth staring at: it is the only
layer with **no `none` option** — you cannot start an agent whose identity you can't read. It still
gets a second implementation, because the two-implementations rule isn't about optionality, it's about
**leak detection**: if a flat-file registry is hard to write, quipu has leaked into the core. That
second impl is also the honest answer to "does shantytown now require a graph database?" — no, it
requires a *registry*, and quipu is the good one.

The `files` tracker and the `none` adapters aren't charity. They are the **negative control**: if the
harness can't run with a markdown directory and no bobbin, the interface is a lie and beads/bobbin
have leaked into the core. That's checkable, in CI, on every commit — not a principle we intend to
honour.

**If a second implementation is hard, the interface is wrong.** That's the signal, and it's the whole
reason to keep the second one around when nobody uses it.

## Runtime — Claude Code first-class, swappable

An agent runtime does two things. That's the interface. Sending text into a pane is not one of
them: that is `Panes.send`, the pane adapter's job.

```python
class Runtime(Protocol):
    def start(self, card: Agent, pane: str) -> None: ...   # compose the launch and send it
    def hooks(self, card: Agent) -> HookSpec: ...          # what stop/start hooks this runtime supports
```

`hooks()` is where runtimes actually differ, and it's the one that will hurt. Claude Code has a
specific and *load-bearing* stop-hook contract we've measured the hard way:

- a **non-blocking** stop hook's stdout is **discarded** — the agent never sees it
- `reason` (with `decision: block`) reaches the **model**; `systemMessage` reaches the **user's
  terminal only**
- so "notify the agent at stop" is **blocking or nothing**, not blocking-vs-gentle

We lost a day to that in Gas Town. **A runtime that cannot deliver a message to its agent at stop
cannot host any role that RECEIVES stop events** — the whole job of such a role is "receive stop
events from below". So `hooks()` is not metadata; it's a **capability declaration**, and the harness
must refuse a card whose role needs a capability its runtime doesn't have:

```
$ st fleet roles set malcolm lead
  refused: harness 'opencode' does not declare blocking stop hooks;
           role 'lead' requires stop-event delivery to the model.
           malcolm stays worker. Nothing written.
```

> **This example used to say `codex`, and that claim has been withdrawn.** It was true of the codex
> it was written against — a `notify` program, non-blocking, stdout discarded. Current codex ships a
> full hooks system whose `Stop` hook parses `{"decision":"block","reason":"…"}` (or exit 2 with the
> reason on stderr) and feeds the reason back to the model as a continuation prompt — which is
> exactly the capability this section defines. So **`CodexHarness` declares `blocking_stop = True`
> and a codex lead/administrator is hostable.** Read out of `openai/codex` `main` on 2026-08-06
> (`codex-rs/hooks/src/events/stop.rs`); every codex fact and its source file is listed in
> `shantytown/codex.py`'s header.
>
> **The cost of that reversal, stated plainly:** while this said False the failure mode was a
> refusal — a lead you could not create. Saying True means a lead on a codex *older* than the hooks
> system is accepted and absorbs nothing, silently. That is a version floor `st` cannot check from
> inside the gate (`codex --version` at role-set time measures a binary the agent may not even
> launch with); it belongs in `st ops doctor` as a tool row. That row now exists: a capability
> probe that fails when the installed Codex has no hooks.
>
> The gate itself did not change, and that is the point of keying it on the capability: the reversal
> was one method on one class. The refusal path is still exercised — by `StoplessRuntime` and the
> `_NonBlockingHarness` doubles, which now say what they *are* rather than naming a program we were
> wrong about.

The gate fires at **role-set time**, before the card or its settings are written
(`tier.role_set`, aegis-w5l9) — so "Nothing written." is literally true, and a
tier card the fleet could never start never lands in the registry. The same gate
also guards the `st agent new` launch path as a backstop; there its message ends
"Nothing launched." instead, because by then the card may already be on disk.

**Which roles need it is not a fixed list — it is exactly the set of `route_stop` DESTINATIONS**
(ruled against the tier in tier.py). A **worker** is only ever a stop *source*, so it
needs nothing. A **lead** receives its reports' stops. An **administrator** receives *risen* stops —
Q3 (a report's stop rises to the admin when its lead is down, LOUDLY, carrying `LEAD_UNREACHABLE`),
Q4 (a lead-less worker routes straight to the admin), and lead escalations. So **both lead AND
administrator require `blocking_stop`**, and the admin is the *more* critical case, not the marginal
one: it is the last backstop, with nobody above it to catch what it drops, so a non-blocking
administrator turns Q3's LOUD rise into a *silent* one — regressing the exact invariant that ruling
exists to hold. The gate is keyed on the `blocking_stop` capability, never a runtime name, so a third
capable runtime passes without editing it.

Refusing loudly is the point. A stop-receiver on a runtime that can't deliver stop events is a tier
that exists on paper and absorbs nothing — and that failure is *silent*, which is the one kind we've
agreed not to ship.

### What the second implementation actually cost — the seam codex moved

The `Runtime` block above is the *launcher* seam: compose-or-refuse, then deliver through Panes.
**Which program** an agent runs is a different seam, and it is the card's — a `Harness`
(`shantytown/harness.py`). Writing the second one is the only way to find out where the first leaked,
and it leaked in five places that all *looked* generic:

```python
class Harness(Protocol):
    name: str
    def launch(self, card: Agent, settings_path: str, root=None) -> str: ...
    def settings(self, role: str, root=None) -> dict: ...
    def settings_name(self, role: str) -> str: ...            # WHAT the artifact is called
    def agent_settings_name(self, agent: str) -> str: ...
    def render(self, settings: dict, existing: str = "") -> str: ...   # its BYTES, merged
    def read_stop_directions(self, text: str) -> set[str] | None: ...  # reading it back
    def settings_in_cmdline(self, cmdline: str) -> str | None: ...     # on a RUNNING process
    def carries_settings(self, launch: str, settings_path: str) -> bool: ...  # the invariant
    def provision(self, settings_path: str, root=None) -> list[str]: ...
    def hooks(self, card: Agent) -> HookSpec: ...             # the capability declaration
```

Each of the middle six was a literal somewhere in `cli.py` or `runtime.py`, and every one of them was
Claude Code's: the emitter wrote `<role>.settings.json` and JSON bytes; the compose invariant asserted
the string `--settings`; the live reader grepped a command line for that same flag; the readback
parsed Claude Code's hook schema. **codex has no settings flag at all** — it reads `config.toml` out
of `$CODEX_HOME` — so all four would have quietly answered for the wrong program, and the tests would
have stayed green, because nothing else in the suite ran a second program. That is the leak-detection
argument in this document, paid off exactly as advertised.

What is *shared* is as load-bearing as what differs. **Which** stop hooks a role gets and **what
command** they run is shantytown's (`runtime.role_stop_hooks`) and both harnesses call it — a second
copy of the routing table is how a lead comes to send on one program and drain on the other. Both
programs happen to take the same matcher-group hook shape, so only the container differs.

Two honest gaps, named rather than papered over:

- **The *edit* and *MCP* guards are not emitted for codex** — the Bash guard now is.
  A matcher is a claim about the host program's *tool names*, and a guard emitted with the wrong
  vocabulary is not a weaker guard, it is one that never fires while reading as wired — a bill
  this repo has already paid. What changed is that the SHELL vocabulary stopped being a guess: measured live against
  codex-cli 0.146.1, `tool_name` is `Bash` and `tool_input` is `{"command": …}` — Claude Code's
  exact shape — and matcher `"Bash"` fires while six other candidates do not. So `SHANTY_BASH_GUARD`
  is emitted from the same builder the Claude side uses, and `"Edit|Write|MultiEdit"` / `"mcp__.*"`
  stay out because that probe only ever made codex call a shell tool. Both omissions are pinned by
  a test, and `codex.MATCHERS_NOT_EMITTED` now names the two matchers rather than the whole event.

  The lesson is about the *constant*, not the guards. `MATCHERS_NOT_EMITTED = ("PreToolUse",)` was
  an honest record of something unmeasured, and it aged into a settled no that nobody re-opened
  while codex cards ran with no host policy at all. A not-yet-measured needs to name the experiment
  that would settle it — which is why the two probes are checked in and re-runnable rather than
  described.
- **The pane-reading predicates are still Claude Code's.** `is_live`, the trust and consent screens,
  the auth-dead banner — all matched against a captured pane, all `ClaudeRuntime`'s. They are the same
  *kind* of per-program fact as the argv, but a marker never observed passing is not a marker, and
  there is no codex on the build host to watch. The consequence is stated where it lands: `st agent new` on
  a codex card reports **could-not-tell (2)**, not a confident wrong answer.
- **The workspace-delivered hooks do not reach a codex agent at all.** The metrics capture, the
  untracked-work nudge and the stale guard are deliberately *not* in the emitted settings — they ride
  `provision.py`'s `<ws>/.claude/settings.local.json`, which is re-applied on every launch so it
  self-heals (aegis-rcyd). That file is Claude Code's by construction, and `provision` writes it for
  every card regardless of harness. So a codex agent gets its stop routing and its session-start
  directive and **none of those three**. Same rule as the matchers: the fix is a delivery channel
  measured against codex, not this one aimed at it and hoped for.
- **Both of the gaps above have since closed.** Codex liveness is read from its measured status
  line, and provisioning now delivers the three workspace hooks to a codex agent. The two bullets
  stay as the record of what the seam cost; the current state is in
  [`harnesses.md`](harnesses.md#what-closed-and-how).

## Context and knowledge — bobbin and quipu, first-class

Stiwi: *"i want first class support for bobbin and quipu as well."*

These are **not trackers** and shouldn't be forced through that interface. They're two different
things and conflating them is how a harness grows a town:

- **bobbin — context.** Given what an agent is doing, what code should it be looking at? Read-only,
  synchronous, best-effort. Already earns its place: it surfaced the files behind a failure repeatedly
  while we built this.
- **quipu — knowledge** *(PLANNED, not built — aegis-ks9b).* What do we know, and what did we just
  learn? Read on start (*"query before you act"*), write on stop (*"capture what you learned"*). The
  *capture-at-stop* behaviour this describes is real and shipped, but it lives in the crew's
  **graph-capture Stop hook + graph-extract skill** (POST to quipu's REST `/episode`), **not** behind
  a shantytown adapter. This layer — `Knowledge`, `Fact`, `Episode`, `TxId`, a `QuipuKnowledge` impl,
  a `none` impl — is a design sketch; none of it exists in `shantytown/`. If it is ever built, it must
  ship with its second implementation and the leak test must actually construct the `none` one (the
  drift-pin below fails the moment the `Knowledge` block below stops saying PLANNED without the code).

```python
class Context(Protocol):        # bobbin
    def relevant(self, query: str, budget: int) -> list[Snippet]: ...
    # raises ContextUnavailable when it could not look. See below — this is
    # not decoration, the signature is unsound without it.

# PLANNED — not built (aegis-ks9b). No Knowledge/Fact/Episode/TxId exists in
# shantytown/. Sketch only; see the note above.
class Knowledge(Protocol):      # quipu
    def search(self, query: str) -> list[Fact]: ...
    def record(self, episode: Episode) -> TxId: ...
```

**`-> list[Snippet]` cannot say "I could not look", and it must.** Built 2026-07-16; the hole was in
this signature, not in the implementation. An empty
list has to carry two opposite facts:

| | means | exit |
|---|---|---|
| `[]` from the **none-adapter** | nothing is configured; we never asked | `0` |
| `[]` from **bobbin, answering** | we asked; nothing matched | `0` |
| `[]` from **bobbin, DOWN** | we could not ask — **not a finding** | `2` |

The first two are answers. The third is a failure wearing their clothes: *the
none-adapter and a downed bobbin return the same bytes and mean opposite things.*
So implementations **raise `ContextUnavailable`** rather than return `[]` when the
backend is unreachable, unparseable, or absent — the exception is the only thing
in the type that can hold that distinction.

This is not hypothetical: a sweep here read a rate-limited **429 as "metric
absent"** and manufactured 32 fake findings. "I could not look" scored as "there
is nothing there". Measured, bobbin itself is honest about this and we just have
to not throw it away — `exit 0` + `{"count":0}` when it answers with nothing,
`exit 1` + *"Failed to connect"* when it cannot. The adapter's job is to carry
that out to the caller.

**bobbin is optional. quipu's *knowledge* job is optional. quipu's *registry* job is not** — see
[`agent-card.md`](agent-card.md): quipu holds identity (who exists, who reports to whom, what role),
and you cannot start an agent whose identity you can't read. Those are two jobs and they must not
share a switch:

| quipu's job | holds | optional? |
|---|---|---|
| **registry** | identity, hierarchy, role | **no — required** |
| **knowledge** *(planned)* | episodes, facts | **yes — `none` adapter valid** *(when built; not built yet — aegis-ks9b)* |

The `none` **knowledge** adapter *(once knowledge is built — aegis-ks9b)* is meant to be the test: an
agent with no bobbin and no episode-store starts, works, and stops. If it can't, we didn't build a
harness with knowledge — we built a knowledge system with a harness attached, and that's the thing
this repo exists to not be. There is no `none`
registry, and that is a real cost to "smaller than what it replaces" — argued honestly in
`agent-card.md`.

### The quipu integration has a known trap, and it's ours

We built the Gas Town version of "capture at stop" and measured every way it fails. Whatever
shantytown does here inherits these, and they're written down because they cost real days:

1. **Search before you mint.** The two agents most primed to be careful both fragmented the graph on
   first use — one caught it, one didn't. `record()` must make dedup the easy path, not a docstring.
2. **Every node needs a type.** One untyped node rejects the *entire* episode, silently, at stop —
   when the agent has already decided it's done.
3. **The session id must be in the episode**, or you cannot tell a capture from an interruption
   nobody acted on. We shipped without it and the resulting metric could only ever report the
   pessimistic answer.
4. **Skipping is a legitimate outcome.** If an agent has nothing durable, silence is correct. A
   capture rate that treats "nothing to say" as failure will get you noise.

## Trackers — beads first-class, `files` as the floor

Three methods. That's the whole tracker interface:

```python
class Tracker(Protocol):
    def get(self, item_id: str) -> WorkItem: ...
    def update(self, item_id: str, **fields) -> None: ...
    def create(self, title: str, **fields) -> WorkItem: ...
```

Anything more and the tracker is driving the harness. The `files` implementation — a directory of
JSON files — exists to keep that honest and must stay in CI. Five backends ship: `files`, `beads`,
`br`, `seeds` and the self-hosted forge adapter, chosen with `--backend` or `SHANTY_BACKEND`.

## Shared tool cache paths

The cache pass at a job end and in the reap sweep (`[ephemeral] tool_cache_margin_gb`,
see [ephemeral agents](ephemeral-agents.md)) knows the data paths of the tools
shantytown itself runs: GOCACHE through `go env`, uv's cache through `uv cache dir`,
and pytest's `pytest-of-<user>`. It does not know where any other tool keeps its
test temp, and must not: that would tie st to a tool it does not depend on. A
deployment that wants such folders cleared names them:

```toml
[ephemeral]
tool_cache_temp_globs = ["mytool-integration-*"]   # relative to the user's temp root
tool_cache_allowed_roots = ["/Users/me/workspace"] # optional bound on every step
```

Each glob names folders directly in the temp root: a glob with `/` is refused, since
walking a folder there would follow a link anyone can plant in a shared `/tmp`. A match is
removed under the same rules as pytest's folders: unchanged for an hour, not a
symlink, owned by the current user, and no test run live. The default list is
empty, so with nothing configured no other tool's folder is touched.

## What "first-class" does not license

It does not license reaching around the interface. The moment dispatch imports a beads type, or
triage calls quipu directly, the adapter is decorative and the second implementation is a fiction
we're maintaining for the README.

**The check is mechanical, not cultural:** the test suite runs the whole harness on
**`files` registry + `files` tracker + `none` context + bare tmux**. No quipu, no
beads, no bobbin, no multiplexer. If that goes red, we leaked. That test is the interface — everything
above is commentary. *(There is no `none` knowledge in that run: the knowledge layer is not built —
aegis-ks9b. When it is, this sentence and `tests/test_leak.py` gain `+ none knowledge`, and the test
must construct it.)*

Note what that run proves and what it doesn't: it proves *the core doesn't import quipu*. It does not
license shipping the flat registry — quipu is the default because identity wants provenance, history,
and one place to ask. The flat registry exists to keep the boundary honest, the same way the `files`
tracker does.

### Stop intent

An optional `SHANTY_STOP_JEV_COMMAND` classifies an open anchor at Stop send using only the hook payload’s `last_assistant_message` and tracker status. It does not read a transcript path or the pane. The message is credential-masked before its bounded tail reaches the canonical Jev MCP server. Calls have a five-second total deadline; absent input/configuration, low confidence, none-of-these and transport/log failures preserve existing routing.

The four inferred outcomes are finished-unclosed (one close reminder per session and item), blocked on a named dependency (evidence reaches the lead), gave-up/looping (needs-decision escalation through the existing administrator route), and mid-work (a turn boundary). It never closes a bead, assigns work, pages or restarts anything. Existing haul and session-budget gates still apply. The stop event carries explicitly dated inferred advice; the drain labels it historical if the current anchor differs. Private verdict metadata under the deployment root’s `stop_outcomes` includes input/question hashes, probabilities, model, usage and latency for evaluation, without storing the message. Disable by unsetting the command.

### Remote Seeds plate reads

`SdTracker` selects plate candidates and ready IDs by the requested owner,
including both full and short owner spellings. The schema.org remote path reads
only plate fields. Local stores and older revision ledgers check `hooked` and
then `in_progress` first; a complete held rank ends discovery. Complete empty
or unworkable ranks continue to the owner lookup. An incomplete rank stops
discovery and remains UNKNOWN. CLI owner and inbox prefix listings stop at the
first failed or incomplete response, preserving earlier rows as incomplete
evidence rather than expanding list fan-out against an overloaded backend. Held items do not need a readiness read.
Both paths use the same ranking and
blocker checks as `BrTracker`, and keeps failed candidate reads visible as an
incomplete plate. A roster caches each owner's candidates and readiness for
one render. Ordinary br trackers continue sharing their single board snapshot. Remote Seeds
inboxes also query the recipient and message-title prefix; receipt lookup includes
closed messages and refuses any incomplete response.

Remote schema.org Seeds plates use an owner-scoped projection of identity, title,
status, priority, labels and deferral dates. It covers the project's shared and
ephemeral graphs without hydrating descriptions, comments or import payloads.
Readiness remains the native `blockedOn` test on those candidate IDs. Fleet
priority advice reads only open/active fields, and the unassigned summary uses
aggregate counts. These are observations, never mutation or inbox lookup paths.

The graph comes from the verified `sd where` result. Local stores and a positively
identified legacy revision ledger retain the SDK adapter. A failed format probe,
malformed field, ambiguous graph membership, truncated response or exhausted
field/byte budget remains UNKNOWN; it does not authorize a hydration fallback.
For remote `st work item show`, the item query checks both graphs for a legacy
revision in the same request, avoiding a separate schema query and watermark.
The projection sends the SDK's caller-declared attribution headers when present.

Producer capacity admission supports an optional `capacity_read(id)` observation
of complete seed fields. The guard reads once before the owner lock and again
inside it, preserving the owner-change fence and slot checks. Remote Seeds uses
its existing bounded item-field reader for these observations; this avoids
loading historical comments and reverse dependencies for every update. Backends
without this method retain `get(id)`. Each observation must be fresh, and an
incomplete or failed field read propagates before any write. Render caches and
owner-wide plate projections do not satisfy this mutation-read contract.

Seeds reads that verify transition comments (stranded release reconciliation,
dispatch receipts and reviewer reservations) explicitly request
`sd show --all-comments`. Cost receipt reads also request all comments so an older
digest cannot be hidden by the default comment window and posted again. Routine
item field reads retain their bounded projection; exact comment receipt reads
retain their position lookup.

## Quipu request provenance

The Quipu adapters derive `X-Quipu-Agent`, `-Harness`, `-Model`, `-Session` and
`-Host` from the current environment on each request. Explicit `QUIPU_*` values
win; agent sessions otherwise use `SHANTY_AGENT`, `SHANTY_MODEL` and their own
harness session ID. Unavailable fields are omitted. A standalone invocation
identifies the `shantytown` producer with harness `cli`; it does not inherit an
agent merely because `SHANTY_AGENT` remains in its environment. Header values
are printable ASCII, trimmed and bounded to 128 characters.

The default client label is `shantytown`; adapter-specific labels remain in
place. These fields are declared diagnostic context. Bearer authentication,
credential refusal and graph authority retain their existing checks.

## Tmux server lifetime under user services

A detached tmux client can leave its server inside the launching oneshot service.
Normal service cleanup then kills the server, including its sessions, even when
individual panes have their own scopes. When `Tmux.new_session` runs inside a
Linux user service, it launches the client through a separate transient user
scope (`st-tmux-<unique-id>.scope`). This retains the sanitized launch environment
and keeps the server outside the launching service's cleanup boundary. A scope
failure refuses the launch; it never retries in the unsafe service cgroup.
Interactive scopes, the user manager itself and non-Linux platforms retain their
existing launch path. Existing servers are neither moved nor restarted.

The isolated Linux acceptance test uses fresh random sockets and temporary user
services: the raw control server dies at oneshot exit, while the protected server
survives. Set `SHANTY_TEST_SYSTEMD_TMUX=1` and run
`python -m pytest -s tests/test_tmux_scope_systemd.py` through the normal test guard on a host with a
working user manager. It never addresses the fleet socket. Remove any temporary
service-cleanup mitigation only after this control and the normal deployed source
have been verified by the incident owner.

### Seeds push projection reads

`ST_SEEDS_PUSH_READS=1` opts Seeds plate projections into the SDK's
`read-stream-query` transport. This requires a compatible `sd` and its admitted
user-level `quipu.read_stream_config`. The SDK owns the private socket, source
binding, signed freshness proof and query-scope validation. Shantytown does not
open another applier or replace the configured primary URL.

When enabled, every Seeds board read that goes through `seeds_plate._query`
(owner rows, unblocked IDs, inbox counts, windows and markers, schema checks)
uses the projection and skips the watermark cache. The inbox (list, stop) and
haul active-item snapshots also skip their two `/watermark` fences while the
projection serves that board, and read live through it instead; a latched
reader refusal or an explicit primary scope keeps the fence. Any refusal is reported on
stderr (`st: seeds push read refused (...)`) and that read falls back to the
existing direct read. A refusal of the reader itself (SDK missing, timed out or
exiting nonzero) is latched for that board binding for the rest of the
process, so later reads go direct without retrying it. A refusal of one query
(over the 60 KiB query budget, a truncated or partial result, a malformed reply
or a non-boolean ASK) is not latched: the next read tries the projection again,
and a repeated reason prints once. The refusal reason appears only on stderr;
if the direct read also fails, the plate caveat names that direct-read error.
Such a fallback stays UNKNOWN; neither path ever returns an empty answer for an
unreadable one. Explicit `seeds_read_cache.direct_reads()`
admission scopes keep their original query-only transport. Primary profiling is
refused on the projection path rather than presenting local timing as primary
performance. The default `0` retains existing reads. Invalid setting values
refuse. Live activation and measured acceptance require the upstream admission
packet and normal deployment; enabling this flag alone cannot establish either.

Item display and exact work context require expanded, typed wire cells. They
accept all native Seeds lanes: `now`, `next`, `later`, `triage` and `icebox`.
An unknown lane value or unsupported lane datatype emits one stderr warning
naming the item and value, and displays the lane as `null` (UNKNOWN). Other
fields retain their validation. Reading a lane does not add it to the live-lane
candidate query, which selects only `now` and `next`.
By default, item and comment reads declare a bounded verbose primary read
under `QUIPU_AGENT=st-typed-cells`. Episode and ruling context always use
the separate `st-context-root` primary route outside the board projection.

To opt in to strict RDF cells, first verify the installed primary advertises
`quipu.query/rdf-terms-v2` and the admitted SDK and reader accept an explicit
`rdf-terms-v2` projection query. Check the response contract on a known
board fixture through both routes. Missing proof leaves compatibility unknown.
With `ST_SEEDS_TYPED_CELLS=rdf-terms-v2`, item and comment reads select the
strict HTTP media type if push is off or strict SDK projection if push is on.
The SDK owns scope and freshness. Primary profiling on the projection refuses.
An unavailable peer, incomplete response or malformed cell leaves the read
unknown. Neither strict route retries through another representation.
Blank node labels are local to a response. Restore the default
`ST_SEEDS_TYPED_CELLS=0` before downgrading either peer.

### Optional Python read-dispatch budget

`ST_QUIPU_READS_PER_MINUTE` is off by default (`0`). A positive integer up to
10,000 admits that many initial Python HTTP read dispatches per rolling sixty
seconds, shared by processes using the same UID cache and configured HTTP origin.
Origin spelling is normalized across endpoint paths and default ports. Normal
and background reads share this allowance. Configure a value only with measured
host demand and installed-path parity; this source does not activate a runtime
setting or establish a fleet-wide limit.

Covered seams are native Seeds candidate/field queries, watermark/change-feed
reads, registry queries, event GETs and the bounded crew-rule HTTP worker's
parent dispatch. Cache hits spend no charge. Failed attempts keep their charge.
With a positive budget, covered transports refuse automatic redirects before a
second request is sent; the initial attempt retains its charge. With the budget
off, ordinary redirect behavior is preserved. SDK child/internal HTTP, other
adapters, other origins and alternate UID/cache namespaces remain outside this
counter.
This is a cooperative resource control, not authorization or a CPU-cost budget.

A private locked ledger records timestamps only. Admission releases its lock
before network work. Exhaustion, ledger contention, unsafe/corrupt state and
clock regression refuse before dispatch; none means empty data or server
unreachability. Limit changes retain existing charges. Quota refusals cannot
fall back to an unfenced fetch. Setting the knob to `0` disables this optional
admission tier; fresh/read-consistency requirements still apply.

### Owner-read cache consistency

Complete owner displays have a separate invalidation generation from generic
stale reads. A successful native `sd msg send`, `sd msg read` or `sd msg ack` invalidates
generic and mailbox observations while preserving the bounded board-owner
display: message windows are outside that board. Board writes, unknown commands,
failed commands and uncertain outcomes invalidate both generations. This does
not change display TTLs, owner/graph/flag keys or exact admission reads.

The optional Seeds read cache holds publication locks only while checking or
publishing local entries. HTTP requests run outside those locks. Exact,
projection, snapshot and direct reads retain their existing execution paths.
An ordinary exact query refuses a store replacement or moving watermark rather
than returning a mixed result.

Inside the explicitly bounded `stale_ok()` display tier, concurrent misses share
one per-host flight. A waiter rechecks both the cached answer and write generation
after acquiring the flight, and publishes only a successful complete result under
that generation. Failed fetches never become empty cached answers. A failed leader records only
a key hash and monotonic timestamp under the flight lock. Its waiting cohort
receives a refusal instead of repeating the request; later callers back off for
one second. Up to 64 recent failures per stripe are retained for 60 seconds;
a full stripe refuses rather than evicting a live cohort outcome. Flight locks
use 64 private stripes separate from publication locks; hash collisions may wait.
Waiting is bounded by the request timeout, capped at five seconds. An expired
wait or unavailable flight refuses without launching a duplicate fetch. Exact readers never wait on
these flights. `ST_SEEDS_STALE_TTL=0` or `ST_SEEDS_READ_CACHE=0` disables this tier
and its coalescing; this is also the rollback.

Ordinary anchor and crew plate presentation explicitly enter the owner-display
scope. Complete native owner projections in that scope share one host-local
bounded-staleness observation, including the fused roster shape guard. Keys
include the endpoint, graph, owner/roster, all projection options and `ST_`
configuration. Affecting board or uncertain writes invalidate the observation and prevent publication
of an overlapping fetch. Incomplete projections retain their caveat and never
become successful cached empty plates. Custom injected shape guards execute live.

This display scope is separate from the general `stale_ok()` scope: inheriting
that scope during a Stop or tend operation cannot opt a decision into cached
owner rows. Tend, capacity admission, startup completeness checks and ordinary
non-display plate reads retain their existing projection path. Explicit exact,
direct and snapshot scopes bypass the display cache. `ST_SEEDS_STALE_TTL=0`
or `ST_SEEDS_READ_CACHE=0` also disables it. The display's `Answer.how` names
bounded staleness; freshness-sensitive actions must use the non-display reader.

SDK `list`/`ready` display misses use the same flight primitive around the child
dispatch. Their existing key still includes argv, working directory, pinned
configuration and identity environment. A fresh child retains its exit status,
stdout and stderr; a cached successful answer retains the existing stdout-only
contract. Failed children and timeouts are not published. The leader retains
its actual failure status/stdout/stderr or timeout exception. Waiting readers
receive an explicit adapter refusal (return code 75, no child dispatched), and
later display calls observe the shared one-second backoff. That code describes
the adapter refusal rather than an observed SDK exit. Exact reads bypass this
shared display failure state. Store proof still runs
before this seam. Coalescing child dispatch does not establish a shared HTTP
request budget or prove the SDK's internal request count.

Owner projections additionally certify their queried graphs from the oldest
consumed query/cache observation to a fixed post-read watermark using the bounded
change feed. Query misses are published into the shared cache only after this
whole-projection proof succeeds. On older boards, an HTTP 400 naming the exact
unknown `#seeds-ephemeral` sibling on its first change page triggers a full
uncached read within the existing retry budget. Recovery requires a complete
JSON body matching a single valid `Content-Length` of at most 4,096 bytes.
Folded or malformed headers, any `Transfer-Encoding` (including valid chunked
framing) or any `Content-Encoding` prevent recovery. Owner and deferred projections
then require the same store and log epoch and an unchanged global watermark
across that fresh read. The reader never creates the graph.

Default roster status admission shares its
candidate query; explicitly shared render observations retain their scope.
Duplicate per-query watermark reads are not
needed inside that fence. Field requests bind at most 1,000 subjects while
retaining the aggregate 10,000-field ceiling. Unrelated writes do not invalidate an exact answer. A returned
entity's payload change re-reads only that entity's lean fields, then re-fences
**all** selected entities; a second change during repair must also be reconciled.
Priority, rank and defer fields are selected-row payload in this reader. Their
changes reload a selected subject, but do not restart selection when they belong
to an unselected subject: they cannot change the candidate or status-guard relation.
A membership-attribute change on a selected subject, including status or ownership,
restarts candidate selection. For at most 128 unselected changed subjects, the
reader first revalidates the same candidate and status-guard relation restricted
to those subjects. An empty result retains other rows, repairs changed selected
fields, and re-fences every selected subject within the same three-pass budget.
A new candidate or refusal counterexample still restarts the complete projection;
custom admission and larger changed sets also use the complete restart. A store replacement discards all retained rows and restarts the whole
projection, rechecks native-schema admission, and invalidates render-scoped
shape admission from the old store. A replacement using a legacy revision
ledger is UNKNOWN for this native projection.
A regressing watermark under the same store identity is UNKNOWN, not a restart.
Missing, malformed, truncated or changed-history proof remains
UNKNOWN, never permission to return retained rows.

The initial projection, entity repairs, whole restarts and recovery from short
watermark timeouts share three total attempts and one overall allowance of three
times the caller's per-request timeout. Recovery backs off by 100ms, then 200ms.
When the caller timeout and remaining deadline both allow four seconds and
at least two recovery tokens remain, a projection
can use one four-second watermark request in place of two two-second attempts.
A timeout then consumes both tokens, leaving one final request under the
default allowance (4 + 2 seconds). Shorter callers, single-attempt projections
and standalone inbox and haul fences retain the two-second cap or less. Non-timeout proof
failures and an exhausted budget remain UNKNOWN, without stale-row fallback. The
request cap remains per request, not an end-to-end latency promise. Query-only
admission keeps its existing direct transport and read budget. Cache hits retain
the bounded one-second watermark observation; this is not an immutable server
snapshot.

Exact-owner candidate selection uses fixed status leaves and a correlated type
check. Feed selection still includes the named workers' plates and unassigned
open work, and excludes other owners. Unsupported or absent owner statuses still
refuse the projection.


### Deferral candidate snapshots

The Seeds deferral reader selects candidates and reads their fields under one
projection fence. It uses the existing scoped change feed to certify unrelated
commits; changes to candidate membership or selected fields restart the entire
read, at most three attempts inside the original caller deadline. Both date
spellings, status, Action type and condition-note markers affect membership.
Missing or malformed proof remains UNKNOWN, with no partial release or SDK
hydration fallback. A successful scheduled sweep logs
`deferral-sweep: store read complete candidates=N`; this is the positive control
for the 24-hour failure-free acceptance window, not a claim that installation
alone completed that window.


## Deployment-configured name lint

Run `python scripts/lint-names.py` from a repository checkout to check every
Git-tracked file's path and contents for deployment-specific names. The script
has no built-in names and requires only Python and Git. It reads one
case-insensitive Python regular expression per line from `--denylist FILE`,
then `ST_NAME_DENYLIST_FILE`, or otherwise the multiline `ST_NAME_DENYLIST`
environment variable. Blank lines and lines starting with `#` are ignored.
An empty list prints `SKIP` and succeeds. An explicitly configured unreadable
file or invalid expression fails with exit 2; matches fail with exit 1 by default.
Escape dots when matching literal hostnames, for example `private\.example`.

For deliberate fixtures, supply `--allowlist FILE` or
`ST_NAME_ALLOWLIST_FILE`. Each non-comment line is a repository-relative,
case-sensitive path glob (Python `fnmatch` syntax; `*` also spans `/`). These
files are excluded in full, so keep entries narrow and review them as policy.
No allowlist is enabled by default. Keep private denylist files outside tracked
files; otherwise the list can match itself. Untracked files are never scanned.
Symlinks are checked by their target text without following them. Binary files
are also scanned, decoding invalid UTF-8 with replacement. Missing tracked files
and unreadable files are errors, rather than evidence of a clean scan. Run from
a complete checkout; sparse checkouts and submodule entries are not supported.
Diagnostics contain paths and line numbers, never matching content or patterns.

For an existing backlog, set `ST_NAME_LINT_BASELINE` to a nonnegative integer
match count. The scan fails with exit 1 above that count and passes at or below
it. An unset or empty baseline enforces zero; invalid values fail closed with
exit 2. When the count decreases, the summary prints `matches N, baseline B;
lower the baseline to N`. Lower the baseline in the same change that reduces
the count; never increase it to admit new matches. The baseline contains only a
count, so names and patterns stay outside the repository.

Public CI runs the script in each test job. The repository variable
`ST_NAME_LINT_BASELINE` supplies this optional count. Set the repository secret or variable
`ST_NAME_DENYLIST` to the multiline expressions (the secret takes precedence)
and optionally the repository variable `ST_NAME_ALLOWLIST_FILE` to a tracked
fixture allowlist. With neither denylist configured, CI explicitly reports the
skip. The repository supplies the mechanism; each deployment owns its list and
fixture exceptions. This check does not modify runtime configuration or replace
the pre-push guard.

### What a fresh install shows

`python scripts/check-fresh-install-names.py` measures what a stranger gets
rather than what the repository tracks. It creates a new virtual environment in
an empty temporary folder, installs the checkout with pip, and then searches the
installed package and its metadata, the console scripts, the shipped `skills/`,
`examples/`, `queries/` and `install.sh`, the files `st fleet init -y` writes
into an empty project, and the output of `st --help`, `st-context --help` and
that init. Its commands get a temporary `HOME` and an environment of only
locale, temporary-folder, certificate, proxy and pip index settings, so the
deployment running the check cannot leak into its result. The install needs pip to reach a package index, for the build
backend and the runtime dependencies.

It reads the same denylist as the lint (`--denylist FILE`, `ST_NAME_DENYLIST_FILE`
or `ST_NAME_DENYLIST`; an empty list prints `SKIP`). A line may start with a class,
one of `host:`, `domain:`, `org:`, `crew:` or `item:`. Its matches are reported
under that class, and an unclassed line reports as `name`. Comments in shipped
source do not count for `item`, because only an item ID that a stranger sees in
help, a message or a generated file matters. Each match prints as
`area<TAB>path:line<TAB>class`, where line 0 means the path itself. `--summary`
adds counts per area and class. The exit code is 1 when the count exceeds
`--baseline` or `ST_FRESH_INSTALL_BASELINE` (default 0) and 2 for invalid
configuration or a failed install. `--keep DIR` keeps the installed tree for
inspection, and `--installed DIR` searches an existing tree without installing.

## Local roster events (experimental, off by default)

The files registry and tmux can produce a local stream without tracker,
peer, or pane-content reads. No CLI command enables it. A trusted owner
can call `roster_events.adopt(root, producer, host)` once on a private
writable root with a complete local card projection. Use a unique stable
producer per deployment and host. Adoption creates `roster-events.sqlite3`
and queues one snapshot. Repeated adoption preserves the epoch and cursor.
Keep the database across restarts. A lost database requires explicit consumer
re-adoption under a new epoch.

Card writes and retirement, job card removal, launch, stop, confirmed process
transitions, session teardown, holds and cycle writes trigger local observation.
An unchanged projection emits nothing. A launch increments the instance even
if it reuses a pane. No periodic roster read, heartbeat or idle wake is required.
A generation is one distinct committed projection. Adopt with writers
quiescent and upgrade all writers together. Keep the adjacent
`roster-events.lock` file with the database on a local filesystem supporting
`flock`. Covered writers serialize through that lock. Same-thread nested
writes and repair are refused before the inner operation. One durable marker
in the stream row precedes each mutation. Completing the observation clears
it in the same transaction as the pending event, including a no-change
completion with no event. An unsuccessful operation may have partial effects,
so an exception leaves the marker set. A missing database with a surviving
lock file also blocks writes. Losing both files is indistinguishable from
never adopting the producer.

On restart inspect `status(root)`. An `interrupted` marker means continuity
is unknown, even if the current files and pane births look unchanged.
Ordinary writes, deltas and `capture(root, "restart")` cannot clear it.
Drain already committed receipts in order. After checking that cards, holds,
cycle state and tmux are authoritative and no external operation is still
running, call `capture(root, "gap")`. This queues one replacement snapshot
and assigns fresh instances to every row. A failed repair preserves the
marker. A clean restart can use `capture(root, "restart")` for a snapshot
without resetting unchanged instances. Resume pending delivery from
`next_due` even if a crash prevented the scheduling callback.

Files and tmux cannot commit atomically with SQLite. A snapshot establishes
current truth only. Consumers must reconcile outstanding actions across a
gap before resuming, since transient holds, exits or launches cannot be
reconstructed. External card edits and unsignalled pane changes need an
owned lifecycle signal before cutover.

Each event has exactly three fields. The type is `shantytown.roster.v1`,
the ID is `shantytown.roster.v1:<producer>:<epoch>:<sequence>`, and the payload
contains `producer`, `host`, `epoch`, a contiguous positive `sequence`,
`snapshot`, `upsert` keyed by name and sorted `removed` names. Replace the
whole local projection on a snapshot. Otherwise apply removals and upserts
together. Rows carry role, reports_to, pane address, instance, held, cycling
and state (up/down/unknown). Up means an observed non-shell, non-dead pane.
It does not establish readiness for input. Cycling records request presence.
Cycle refusal, expiry, work classification and alert routing require separate
consumer reconciliation before retirement. No command, checkpoint, note,
credential or screen text belongs in this stream.

The limits are 256 local cards, 64 KiB per encoded envelope and 256 pending
events. An unreadable source or overflow marks the journal unknown and
requires explicit repair after the fault clears. Treat a missing or unreadable
journal after adoption as unknown. Never infer an empty roster from silence.

### Receipt and delivery contract

A trusted local delivery owner supplies `chaski_sender(executable, emitters,
label, state)` with absolute paths to the local chaski-event CLI, its emitter
configuration and existing database. Authenticate the source through the
local process and file access boundary. The CLI trusts its caller. Configure
one external emitter with baseline emission and the exact event type.
Wrap each writer and delivery invocation in
`with delivery_wakeups(root, schedule)`. The injected scheduler must coalesce
one-shot requests per root, with zero meaning immediate. Queue the wake
without blocking the lifecycle writer. On wake or recovery call
`drain(root, send)` to attempt up to eight deliveries and schedule remaining
work. An empty queue schedules nothing. A sender must return true only after durable acceptance.
The adapter sends frozen JSON on stdin and requires successful exit,
`received: true`, the exact source ID and Chaski's label-bound event ID.
Failures raise and retain the same bytes. Use `status(root)` for seq,
unknown, backlog and next_due (Unix seconds). Schedule a one-shot retry only
for backlog, with persisted exponential delay from one to 300 seconds.
There is no installed drain, scheduler, listener or cross-host transport.

Chaski's command sink passes the outer event as JSON on stdin. Decode the
source envelope from its evidence string. Exit zero only after durable
acceptance. Fan-out must persist independent progress for both consumers.
Each commits cursor and state before ACK, accepts exact duplicates, rejects
conflicting reuse and never regresses on stale input. Bound gap buffering
and stay unknown until an authoritative snapshot. An idle stream does not
expire merely because its last change is old. Verify transport health
separately. Alert and ACK changes and pane input, submit and exit need their
own triggers and cancellable one-shot deadlines. Recheck at send time.

Keep the current delivery authority during shadow tests. Activation requires
verified local access and cross-host delivery, recovery and rollback rehearsal,
and natural events at both receivers with no missed or duplicate pages or
false clears. Roll back by stopping the shadow owner and reverting producer
hooks while retaining journal and cursors. Only owned configuration may
retire the prior readers after approval.

## GitHub publication with Yupana

When the publishing process finds `yupana` on its trusted executable search
path, it sends the final GitHub markdown to `yupana github-publication` on
standard input. Install a version that supports that command before enabling
the combined installation. Configure owned destinations in Yupana. Shantytown
has no owner list or consent switch. An outside or unknown destination needs
the operator's approval for that specific send. There is no manual approval
channel in this adapter, so those sends stop.

The request contains the canonical GitHub repository ID and name, operation,
target, verified agent and body. Foreground commands require an attested actor.
Job publications use the job ledger and review launch binding, including when
a controller sends the text. The adapter checks that the returned markdown
keeps the original content and ends with one author signature. Missing identity,
command errors, timeouts and invalid responses prevent the write.

A host without an identity policy has no attested actor, and `SHANTY_AGENT` is
only a claim. With Yupana installed, foreground sends from such a host are
refused and the message names the missing policy. A Yupana without the
`github-publication` command exits 2, and the refusal says that it is too old.

This applies to PR creation and description edits, review verdicts, change
requests, hold comments and their queued retries, predecessor and supersession
comments, workflow notices, lifecycle markers and advisory reviews. Existing
descriptions stay in place unless the publication already calls for an edit.
The controller's separate verdict comment queue remains Forgejo-only.
Standalone Shantytown and other forges keep their existing publication policy.
External clients and direct shell commands do not pass through this adapter.

### GitHub publication protocol

The combined installation uses the Yupana repository pendant as the single
source of publication rules. Configure whole owner names there using trusted
operator settings. Matching ignores case and applies to every repository of
each configured owner. Neither checkout origin nor account membership
establishes ownership. A branch push grants no permission to publish text.

The adapter passes one UTF-8 JSON object on stdin, at most 512 KiB. Its six
fields are `repository_id` (positive integer), `repository` (canonical
`Owner/repo`), `operation`, `target`, `agent` and `body` (strings). Keep the
body off the command line and out of logs. Supply no policy, owner list or
approval token. The sender checks the GitHub host and repository identity,
rejects a changed slug and verifies the author against the authenticated
session or the trusted job record. An unattended review speaks only for the pull
request and head bound at launch. An attended review keeps that pull request but
may also name a newer head, if GitHub returns it as the current one at the time
of the report. A missing target or launch head is bound by the same check. Any
other head is refused. A queued send uses the original job name even under another controller.

Only exit zero with a single JSON object containing just a string `body`
permits a send. Yupana returns the final Markdown. Shantytown checks the
original prose, including trailing spaces, and a blank line before exactly
one final paragraph with the verified name substituted for `AGENT_ID`.

```text
-- 🤖🏠 Sent by [Shantytown](https://github.com/intigraph/shantytown) agent `AGENT_ID`
```

Each retry requires a fresh decision and retains a matching terminal footer
once. Only trailing CR and LF are ignored when checking the paragraph
boundary. Refusals should exit nonzero without echoing content. Refer a
refusal to the operator. Never retry an uncertain write automatically.

### GitHub publication paths

| Path | Where the check runs |
| --- | --- |
| PR creation and updates | `pr_preflight.run` checks the complete description with trailers and overlap advice. `task_checkpoint.update_metadata` and `finalize` check description edits and retain readback. Title-only patches need no footer. |
| Holds and succession | `hold_comment.write` checks explanations, renewals and pending retries while preserving the first-line marker. `pr_lineage.retire` and `pr_triage.close_superseded` check the comment before closing. |
| Lifecycle and workflow | `pr_binding` checks lifecycle comments before it records the send attempt and retains marker readback. A refused comment leaves its pull request unchanged, does not stop the other bindings, and is reported at the end of the pass. `workflow_approval` checks the approval notice before arming auto-merge and both notices before recording a send attempt. A refused check leaves the notice retryable. |
| Reviews | The direct verdict sender checks the public comment. Native change requests include their review marker. `agy_job` writes approved text to the advisory comment file. |
| Issue creation | The dispatch and session retro skills require the Shantytown module in their Python environment for combined installations. They resolve an implicit repository before posting, use `issue.create` with target `issues` and send the checked body over stdin. A title-only request uses the title as its opening paragraph. |

The adapter accepts `issue.edit` for a specific `issues/N` target. There is
no built-in issue description editor, comment editor or inline reply sender.
With Yupana installed, GitHub reviews require a controller-posted verdict.
Shantytown refuses the legacy prompt that asks the job to post its own comment.
Each dismissal message goes through `review.dismiss` for
`pulls/{pr}/reviews/{id}/dismissals@{head}` using the approving job's bound head.
An invalid review ID or a refused message stops further dismissals.
