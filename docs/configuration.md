# ⚙️ Configuration

Two files and a table, and every default is local. Nothing here needs to be set to run the harness on
the files tracker.

**`<root>/shantytown.toml` — what to bring up, and when the admin may sleep.** The one thing that is
*not* an environment variable, because a mode is a named set of crew plus a policy and that does not
flatten into `KEY=value` without inventing a syntax nobody can read. Absent → the built-in defaults
(`lite`, hibernate off). A copy-pasteable, fully commented example is
[`docs/shantytown.toml.example`](shantytown.toml.example).

```toml
[startup]
mode = "lite"                  # lite = the administrator ALONE. heavy = every card.

[modes.night]                  # your own modes MERGE over the built-ins
crew = ["administrator", "lead"]

[hibernate]                    # when may the admin's stop STAY stopped?
enabled = false                # it can only go quiet when there is nothing to
max_quiet_minutes = 60         # dispatch; Rule Zero overrides it, and says so

[tmux]
socket = "default"             # the fleet's tmux server, DECLARED, never inferred from $TMUX

[host]                         # only on a multi-host fleet
name = "rig-a"                 # which rig this is, as the graph spells it
admission_owner = "rig-a"      # optional: same always-on lock host on EVERY peer

[host.peers.laptop]            # how to reach the OTHER host's st
ssh  = "me@laptop.example"     # `st inbox <agent>` relays here when the agent lives there
root = "/opt/st/.shanty"
```

Remote admission holds expire after 120 seconds, or earlier when the launcher's
stdin closes. Set `[host] admission_hold_seconds` to a positive integer number of
seconds to change this census-to-launch budget. SSH keepalives detect broken
connections; the caller checks the helper and its deadline before creating a
session and before starting the runtime, refusing with “admission lost” if the
hold has ended. The owner's local governor census reports an active lock past
its recorded bound (or an unknown hold age). Local admission locking is unchanged.

An escalation poller can declare `[escalation_poller] carrier_enabled = true`
to opt into carrier records. This field defaults to `false`, accepts only a TOML
boolean, and has no environment override. The producer must read this root's
configuration; schema support alone does not activate a producer.

Those are the tables most deployments touch. The parser accepts these others, and each is
explained in the place named here:

For repositories with committed skill generators,
`[ephemeral.repo_limits."owner/repository"] writable_tracked = [".agents/skills/"]`
opts attended Codex source jobs into writes to existing committed skill files.
The default is empty; new files and other agent configuration remain protected.
See [tracked skill generator output](ephemeral-agents.md#tracked-skill-generator-output)
for the restrictions.

| table | what it controls | explained in |
|---|---|---|
| `[triage]` | Set `recipient_role = "planner"` to send new-seed batches and unranked reminders to the first matching registry card. Use a built-in role or declare a custom role under `[roles.planner]`; a card in that tree position wins, otherwise the first card that stacks the role in its `roles` set (so a lead can take it without losing its lead position). Remove the key to restore `administrator`. Missing or unreachable recipients leave delivery pending without forwarding to the administrator. | [Ranking action lists](cli-supervision.md#ranking-action-lists) |
| `[fleet]`, `[modes.<name>]`, `[admin_wake_budget]` | stand-down, load limits, named crew sets, administrator wake limits | the [example file](shantytown.toml.example) |
| `[governor]` and its tiers, `[session_budget]` | holds on provider usage, per-session ceilings | the example file |
| `[harness]`, `[model]` | which agent program and model a card runs | the example file, [Harnesses](harnesses.md) |
| `[roles.<name>]`, `[precedence.<axis>]` | custom roles and how they rank | the example file, [Roles](roles.md) |
| `[crew.<name>]` | hand-written cards for `--registry toml` | [Harnesses](harnesses.md) |
| `[accounts.<name>]` | named provider accounts | [Named accounts](#named-accounts) below |
| `[jobs]` | where declared jobs live | [Scheduled jobs](#scheduled-jobs-jobs) below, [Jobs](jobs.md) |
| `[ephemeral]` | limits on one-job agents | the example file, [Ephemeral agents](ephemeral-agents.md) |
| `[inbox]` | durable message store, `legacy_read` drain selection, and operators | the example file, [Message graph](message-graph.md) |
| `[overdue]` | overdue, unlock and scope-change reminders | [Overdue reminders](overdue-reminders.md), [Rescope](rescope.md) |
| `[velocity]` | the crew velocity census: `census` (absolute path the tend pass atomically replaces with a private `crew-velocity/v1` JSON file), `writer` (absolute path of the textfile writer it then invokes with that path) and `repos` (every crew repository as `host/owner/name`, quiet ones included). Empty `census` is off. Any unreadable source publishes `complete: false`. `close_stale` (default false) lets tend close a proven stale-ready item through a backend's atomic fenced close; it requires a child-aware backend and an exact `accepted_scope` entry. A candidate it cannot prove (children, revision, merge refs, scope) is counted as `unverified` | [Velocity census](#velocity-census-velocity) below |
| `[[doctor.local_checks]]` | host-declared status commands (`name`, `command`, `timeout`, `hint`) that `st ops doctor` and `st anchor` report when they fail | [Local checks](#local-checks-doctorlocal_checks) below |
| `[checkouts]` | `roots`: the absolute directories that hold shared checkouts, searched in order for a bare repository name. Empty means `$GT_ROOT` (`~/gt`) | [Shared checkout roots](#shared-checkout-roots) below |
| `[quiet_time]` | detectors that hold launches while the host is in use | [The CLI](cli-supervision.md#configurable-quiet-time-detectors) |
| `[directives.<key>]` | operator directives bound to a compliance check (`excerpt`, `check`, `action`); one without `check` is reported UNCHECKED | [Directive compliance](cli-supervision.md#directive-compliance) |
| `[halt]` | `at` (usage %) auto-halts the fleet: no feeds, stop-hook wakes or ephemeral launches; lifts below `resume_below` (default `at` - 10), at a set time, or on `st fleet halt --clear` | [The CLI](cli.md) |
| `[keep_current]` | the fetch deadline `st agent cycle` allows for each work tree | [The CLI](cli.md) |
| `[cycle_advice]` | keep-or-cycle advice at a handoff | the example file, [Cycle advice](cycle-advice.md) |
| `[memory]` | crew file-memory sync | [Per-crew file memory](#per-crew-file-memory-default-off) below, [Crew memory](crew-memory.md) |
| `[dream]` | spare-capacity reflection | [Sleep / dream](dream.md) |
| `[hostmem]` | the host memory floor for admitting a launch | `SHANTY_HOSTMEM_FLOOR_GIB` in the table below |
| `[hostcpu]` | the CPU pressure at which new work is held (`pressure_pct`, `clear_pct`, `settle_seconds`) | [host CPU, disk IO and memory](ephemeral-agents.md) |
| `[hostio]` | the disk IO pressure at which new work is held: the same keys as `[hostcpu]`, set separately | [host CPU, disk IO and memory](ephemeral-agents.md) |
| `[escalation_poller]` | carrier records for an escalation poller | the paragraph above |

It is `shantytown.toml`, never `shanty.toml` — `shanty` is a different program on the same PATH, for
the same reason the binary here is `st`. An unknown key is **refused**, not ignored: a silently
dropped key is how an operator comes to believe a policy is in force when it is not.

**`<root>/shantytown.toml` `[env]` and the environment — where the plumbing lives.** Flat values,
read in that order, every one of them also settable as an env var:

Every CLI command loads `[env]` after resolving its root. These values also reach
child processes and readers that use the process environment directly. The CLI
restores the caller's environment on return when invoked as a Python function.

The governor's Pushgateway pushes, and the serial-landing metrics reader, authenticate as
`ST_GOVERNOR_PUSHGATEWAY_USER` with the password read at push time from the absolute path in
`ST_GOVERNOR_PUSHGATEWAY_PASSWORD_FILE`. Neither has a built-in value: without the user the
governor falls back to userinfo in the gateway URL, if any, and serial-landing admission is
UNKNOWN (missing reader coordinates) rather than borrowing another install's account.

Optional Desire Path metrics delivery uses the supported
`DESIRE_PATH_METRICS_PUSHGATEWAY` and `DESIRE_PATH_METRICS_PASSWORD_FILE`
pair in `[env]` (with the normal ambient fallback). Claude settings and both
harness launch commands carry the same pair. The gateway must be an HTTP(S) URL
without an inline password, query or fragment; the password-file path must be
absolute. Rendering never opens that file. An incomplete pair refuses explicitly.
No configured pair emits no placeholder and makes no successful-delivery claim.

DP values are deliberately excluded from removal-owned environment keys. Existing
manually configured values survive canonical absence, including a later render
with the pair removed. Conflicting existing Claude settings or inherited launch
values refuse with a migration error instead of being overwritten. Equal values
do not establish ownership. Reconciliation or removal needs an explicit operator
migration; changing canonical configuration alone does not clear old values.
Rendered configuration does not prove a natural hook ran or metrics arrived.

| variable | what it points at | default |
|---|---|---|
| `SHANTY_PHYSICAL_HOST` | Launcher-owned attribution pin, captured from the original physical hostname before a private display namespace. Preserves lifecycle and telemetry identity in child shells. Configure fleet aliases through `[host]`, not this carrier; an invalid pin refuses. Explicit `QUIPU_HOST` retains precedence for Quipu attribution. | original process hostname |
| `SHANTY_WORKTREE_ROOT` | optional storage root for NEW project worktrees; must be paired with `SHANTY_WORKTREE_MOUNT` on a separate mounted filesystem. Existing trees are reused; invalid explicit selection refuses. See [mounted worktree storage](worktree-storage.md). | adjacent `<repository>-wt/<agent>`; or `worktree-storage.json` |
| `SHANTY_WORKTREE_MOUNT` | required mount for `SHANTY_WORKTREE_ROOT`; both environment variables take precedence over the optional schema-1 config. Keep the configured root while external trees exist for enumeration. | unset |
| `SHANTY_ROOT` | **which store `st` reads and writes** — the single most consequential setting. Precedence: `--root` > `$SHANTY_ROOT` > a `.shanty` found walking UP from the cwd > this box's pointer (`~/.config/shantytown/root`, written by `st fleet init`) > `cwd/.shanty`. The CLI and the Stop hook resolve it identically. The walk-up cannot help from a directory that is a SIBLING of the store rather than under it — an agent workspace, typically — which is what the pointer is for; with neither, `st` says so before the command runs rather than reporting "no such agent: &lt;your own name&gt;". | discovered; else `./.shanty` |
| `SHANTY_CLAUDE_TRANSCRIPT_ROOTS` | the folders, shaped like `~/.claude/projects` and separated by `os.pathsep`, that `python -m shantytown.job_usage recount` reads Claude transcripts from, in order. Set it on a host that keeps hard links of older transcripts outside Claude Code's cleanup; it replaces the default, so list the projects folder too. Each session is counted once. `--transcript-root` wins. See [recounting earlier records](ephemeral-agents.md#recounting-earlier-records). | `~/.claude/projects` |
| `SHANTY_CREW_COUNT_TTL` | seconds `st crew --count` reuses its last successful `busy/total` answer (cached under the store's `.shanty/cache/crew-count`). Its only consumer is a status bar, and each fresh answer is a crew-wide plate read. `0` disables the cache; an UNKNOWN answer is never cached. | `300` |
| `SHANTY_MODEL` | Launch-generated provenance: exact resolved card/role/fleet model carried to client and tools; absent selection clears inherited metadata. Configure selection through cards or `[model]`, not this carrier. | resolved model; else unset |
| `SHANTY_AGENT` | who you are, so `st anchor` needs no argument | — |
| `QUIPU_AGENT_CLASS` | Launchers group Quipu request metrics by job kind (`eph-task`, `eph-review`, `eph-merge`, or `eph-triage`). Agent identity and provenance retain the individual name. | unset for crew and other kinds |
| `SHANTY_TASK` | Launch-generated request attribution, mirrored to `QUIPU_TASK` for stack clients. Ephemeral jobs use `eph-<kind>-<item>`; crew panes use their card role. | generated at launch |
| `SHANTY_TEND_SWEEP_BUDGET_S` | seconds a `st fleet tend` pass may spend on the BEST-EFFORT sweeps that follow respawn (aegis-qwadc). Spending it SKIPS the next sweep; it never interrupts one in flight, because a wall-clock kill lands mid-write. Respawn runs before any of them and is never shed. Raise it on a deployment with slow notifiers; a recurring deferral is a slow store, not failing supervision. | `120` |
| `SHANTY_CYCLE_REFUSED_RETRY_S` | legacy refusal backoff interval, retained for compatibility; tend now archives and withdraws refused requests within one tick instead of retrying them. A new request is required. | `1800` |
| `SHANTY_HOSTMEM_FLOOR_GIB` | a ONE-RUN override of `[hostmem] floor_gib`, the physical admission floor (aegis-do672). `0` disables the brake for this invocation. It exists because the alternative an operator reaches for under a brake they need to get past is commenting out the table — which disarms it for everyone and stays disarmed. | the `[hostmem]` table |
| `SHANTY_PANE_MEMORY` | set to `off`/`0`/`false` to launch panes with NO memory ceiling at all. The escape hatch has to exist: a wrong ceiling that cannot be switched off kills every pane, including the one you would fix it from. It is the only setting here that disables `panemem` outright — the two `_GIB` knobs only move the ceiling. | on |
| `SHANTY_PANE_MAX_GIB` | `MemoryMax` on each agent pane's own systemd scope — the KILL line. Sits above measured normal peak (an agent plus a Rust build runs 10-13 GiB) and below the runaway that caused this to exist (31.8 GiB in ten minutes, which tripped host-wide oomd and killed an unrelated agent). Lowering it toward normal peak does not make the host safer: a pane held near its limit reclaims continuously, and that reclaim is itself what raises slice pressure. | `20` |
| `SHANTY_PANE_HIGH_GIB` | `MemoryHigh` on the same scope — the THROTTLE line, where a pane is slowed rather than killed. Defaults to the same value as `SHANTY_PANE_MAX_GIB`, i.e. no throttle band, because a band is only useful when you have measured where the workload actually sits. A value above `MAX` is clamped to it rather than refused: a throttle that can never fire before the kill is meaningless, and a misconfigured pair should still get a working ceiling. | `SHANTY_PANE_MAX_GIB` |
| `SHANTY_PANE_SWAP_MAX` | `MemorySwapMax` on the scope. `0` — no swap — is deliberate and is a HYPOTHESIS, not a settled default: a capped scope with swap to thrash into grinds against its limit and raises pressure on the whole user slice, which is how a correctly-capped pane still got a bystander killed. With no swap it is killed promptly instead. On a host carrying resident swap use that trades a short hard failure for a long soft one, so raise it if panes start dying that used to survive. | `0` |
| `SHANTY_REGISTRY` | default identity registry: `files` (generated cards), `quipu` (graph), or `toml` (hand-authored crew configuration). Explicit `--registry` wins; otherwise `[env]` in `<root>/shantytown.toml` takes precedence over the ambient environment. Invalid declared values refuse instead of silently selecting files. This setting does not change the tracker backend. | `files` |
| `SHANTY_BACKEND` | the deployment's default tracker backend (`files`, `beads`, `br`, `seeds`, or the self-hosted forge adapter; see [adapter selectors](migration/provider-neutral-config.md#adapter-identifiers)) when `--backend` is not given. Set it ONCE (under `[env]` in `<root>/shantytown.toml`, or the env) on a fleet whose plates live in a shared tracker and every plain `st anchor`/`st crew` call — including the status-bar segment and the session picker, which by design pass no flags — resolves the real tracker instead of rendering an empty files plate. An unrecognized value refuses; it never silently means files. Explicit `--backend` always wins. | per-command (`files`; `inbox -d` → `beads`) |
| `SHANTY_BEADS_REPO` | the bead store directory for `--backend beads` when `--repo` is not given (bd's `-C`). Same one-time deployment setting as `SHANTY_BACKEND`; explicit `--repo` wins, and unset falls back to the `.beads` walk-up. | the `.beads` walk-up |
| `SHANTY_BR_REPO` | the SQLite+JSONL store directory for `--backend br` when `--repo` is not given. Explicit `--repo` wins; when unset, the beads repo setting and then the `.beads` walk-up remain compatible migration fallbacks. | migration fallback |
| `SHANTY_CREATE_JEV_COMMAND` | quoted argv for Camayoc's Jev MCP server, used by agent-only create duplicate advisories; missing configuration produces a visible skip | — |
| `SHANTY_CREATE_ADVISORY_LOG` | JSONL outcome/latency log for create advisories; contains hashes and candidate IDs, not proposed title/body text | `~/.local/state/shantytown/create-advisory.jsonl` |
| `SHANTY_ADVISORY_PRIOR` | internal hook-chain handoff: existing PreToolUse JSON envelope whose context and permission fields the advisory preserves; not a persistent setting | — |
| `SHANTY_BR_BIN` | the `br` executable used by the br tracker backend. May be an installed shared-board transport that preserves the `br` CLI contract (including exit status), or a local executable. Declare it with `SHANTY_BACKEND="br"` in `[env]` so every command uses the same board. | `br` |
| `SHANTY_SD_STORE` | the local seeds store file the `seeds` backend reads (`sd --store`). Name exactly one of this or `SHANTY_SD_QUIPU`; with neither, the backend REFUSES rather than let `sd` fall back to a default local store and report an empty board. | unset |
| `SHANTY_SD_QUIPU` | the quipu server URL holding the seeds board (`sd --quipu`). | unset |
| `SHANTY_SERIAL_AUTO_ENQUEUE` | Set to `1` to rank and enqueue one waiting Quipu approval per PR event drain. See [serial landing](serial-landing.md). | off |
| `SHANTY_SERIAL_METRICS_URL` | Existing metrics server for Quipu serial auto-arm admission. Missing coordinates hold admission; see [serial landing](serial-landing.md). | unset |
| `SHANTY_SERIAL_HOLD_FILE` | Existing operator hold file for Quipu serial admission. Missing declaration holds admission; an existing file refuses it. | unset |
| `SHANTY_FLEET_SCRIPTS` | Absolute path of the deployment's own script checkout, the folder that holds `scripts/`. st reads three helpers from it: `scripts/pr-risk.py` (self-hosted forge landing and the classifier currency check), `scripts/mask-secrets.py` (pane advice, unless `SHANTY_PANE_MASKER` is set) and `scripts/lib/stack_repos.py` (legacy origins in PR preflight). A set value that is relative or does not hold the helper refuses and names this setting; it never falls back. | the former built-in folder under the data home; one notice gives its path when it is used |
| `SHANTY_PREPUSH_LINT_TIMEOUT` | the deployment's pre-push hook budget in whole seconds, 1 to 3540. A push gets that value plus 60 seconds, and never less than 600. A malformed value refuses the push and never falls back. The former name `AEGIS_PREPUSH_LINT_TIMEOUT` is read, with one notice, only while this one is unset. | `120` |
| `SHANTY_TRACKER_ID_PREFIXES` | tracker ID prefixes a pull request title must not contain, separated by spaces or commas (for example `task,ops`). It replaces the built-in list. `scripts/check-pr-title.py` reads it in CI from the repository variable of the same name; the event drain reads it on its host, so declare the same value in both places. Unset, empty or with any malformed entry, the built-in list stays in force and the output says so. | built-in list |
| `SCRUB_PATTERNS_FILE` | the patterns file of the pre-push scrub guard and its installer. Unset, they read `~/.config/shantytown/scrub-patterns.conf` when it exists, else the former default `~/.config/aegis/scrub-patterns.conf` with a notice. A file at the new path that cannot be read or yields no `patterns=` refuses the push and arms nothing; the older file is not used in its place. With no file at all the guard warns loudly and does not scan. | `~/.config/shantytown/scrub-patterns.conf` |
| `SHANTY_NATIVE_SOURCE_REFRESH_FD` | **set by `st`, not by you**: the descriptor number of the exclusive source lease, passed to the command of `native_source_pin refresh`. The former name `AEGIS_NATIVE_SOURCE_REFRESH_FD` carries the same number. | set by `st` |
| `SERVICE_ADMISSION_GATE` | a GitHub repository variable, not an environment setting: the absolute path of the [service admission](service-admission.md) gate on its runner. The former name `AEGIS_SERVICE_ADMISSION_GATE` is read, with a notice in the run, only while this one is unset. | unset (the job fails) |
| `SHANTY_SD_PREFIX` | REQUIRED for the seeds backend: the id prefix the seeds store must report (`sd where`). Unset or a mismatch refuses. | none (required) |
| `SHANTY_SD_BIN` | the `sd` executable used by the `seeds` backend (`SHANTY_BACKEND="seeds"`, opt-in). | `sd` |
| `SHANTY_BEADS_REPOS_EXTRA` | ADDITIONAL bead stores to read plates and hauls from, beyond `SHANTY_BEADS_REPO`. A `,`/newline/`os.pathsep`-separated list (a JSON array is also accepted). **In `shantytown.toml` write a STRING, not a TOML array** — `deployment_default()` is `str | None`, so an array value is silently dropped and the setting appears to do nothing. Set this when an agent's work lives in a repo's own embedded store: without it that agent can never **self-feed**, because `hauls()` cannot see its queue, so it never advances at its own stop *and* reads as having no work — landing back on the coordinator for a hand dispatch every cycle. Reads are unioned and **raise** if any listed store is unreadable (a partial union is indistinguishable from "no work"). Writes and the inbox still go to the primary store only. A malformed value degrades to single-store rather than failing. | none (single store) |
| `SHANTY_JOB_TMUX_SIZE` | Initial detached size for new ephemeral jobs across harnesses. Use `WIDTHxHEIGHT` with 80–500 columns and 24–300 rows. Invalid values use the default. Each dimension keeps a larger `default-size` from the selected running tmux server. | `160x88` |
| `SHANTY_TMUX_SOCKET` | the named tmux server your agents live on. **A `socket` declared under `[tmux]` in `<root>/shantytown.toml` wins over this** — a socket declared in the store is read from there, not from your shell's ambient env, so the answer cannot change with which pane you ran `st` from. | bare tmux |
| `SHANTY_CODEX_ENTER_RETRY` | Experimental ephemeral Codex retry gate: off preserves the existing owned-composer Enter/Tab retry; exactly `1` restricts it to one Enter-only retry after a retained capture proves the complete owned body, idle pane and no queue. Never resends the body; see [launch observation](ephemeral-agents.md#codex-launch-observation). | off |
| `SHANTY_HOST` | WHICH RIG HOST this deployment is, as the graph and the cards spell it (for example `server-1`, `laptop`). **A `name` declared under `[host]` in `<root>/shantytown.toml` wins over this.** Never inferred from `hostname(1)`: the value decides which cards `roles sync` may write and where an ephemeral `st inbox` is relayed (`[host.peers.<name>] ssh/root`). Unset = single-host deployment. | unset |
| `SHANTY_CREEL_ADMISSION_PROBE` | path to Creel's headless `tools/creel-admission.js` reader. `st crew --governor` and `st fleet tend` pass their measured usage snapshot to this executable and display its canonical `controller_line`; they do not implement the controller. Missing Node/probe dependencies render an explicit `advisory unavailable`, never a zero recommendation. | unavailable |
| `SHANTY_PANE_MASKER` | Fleet `mask-secrets.py` library for pane advice; missing or failed masking refuses inference. | `scripts/mask-secrets.py` under `SHANTY_FLEET_SCRIPTS` |
| `SHANTY_JEV_CLIENT` | Canonical Camayoc `scripts/jev.py` file for the explicit `crew --pane-state` advisory. Missing client/key fails loudly; no inference is used by dispatch. | `$XDG_DATA_HOME/camayoc-src/camayoc/scripts/jev.py` (XDG defaults to `~/.local/share`) |
| `SHANTY_BASH_GUARD` | a command emitted as a PreToolUse Bash hook in every role's settings — the deployment's host-policy guard (e.g. blocking another orchestrator's start verbs on a shared host). Claude Code contract: exit 2 blocks, else allows. Unset = no hook emitted; shantytown ships no guard and hardcodes no path. | — |
| `SHANTY_ADMIN_ARTIFACT_GUARD` | Deployment publication guard for administrator Claude `Artifact` calls; exit 2 refuses publication. Unset emits no hook. | — |
| `SHANTY_BASH_GUARD_RUNS_YUPANA` | `1` declares that the configured Bash guard invokes Yupana pre-bash and propagates its policy envelope. Suppresses the separate Yupana hook only when a guard is configured; unset or any other value keeps it. Verify one invocation per action and policy refusals before enabling. The guard owns invocation timing: if it refuses before calling Yupana, that attempt has no Yupana action record. | — |
| `SHANTY_MCP_GUARD` | a command emitted as a PreToolUse hook on matcher `mcp__.*` in every role's settings — the deployment's policy guard for the MCP tool surface, which is otherwise entirely ungoverned (hook matchers match TOOL NAMES, and no edit/Bash matcher covers `mcp__*`). Matchers cannot see arguments, so the guard filters itself. Separate from `SHANTY_BASH_GUARD` because the payload shapes differ — a command string vs a tool name plus an arbitrary argument object. Claude Code contract: exit 2 blocks, else allows. Unset = no hook emitted; shantytown ships no guard and hardcodes no path. | — |
| `SHANTY_CODEX_MCP_APPROVE` | MCP server names (comma- or space-separated) whose tools a **codex** worker may call without approval — rendered as `mcp_servers.<name>.default_tools_approval_mode = "approve"` in that role's `config.toml`. codex judges an MCP tool from its ANNOTATIONS (`destructive_hint`/`open_world_hint`, both defaulting to TRUE when absent), so a server that ships none has EVERY tool — read or write — judged approval-requiring, which under `approval_policy = never` is a flat refusal. A server named here but absent from the config is skipped, never created, and the key is merged into the existing table so a server definition is never replaced. Unset = nothing emitted. `writes` is deliberately not offered: without annotations it narrows nothing while looking as though it does. | — |
| `SHANTY_PANEMEM_LOG` | file the launcher appends one line to for every pane memory-ceiling outcome, applied or refused (default `~/.local/log/panemem.log`). The stderr warning goes to whoever ran the launch, which for an interactive `st agent new <agent>` is a pane scrollback that is gone with the pane — so the reason a pane is unbounded was unrecoverable for most cases. This is the record that outlives the pane it describes. | `~/.local/log/panemem.log` |
| `SHANTY_REMOTE_CONTROL` | whether crew sessions use Remote Control. Bound jobs and headless reviews stay local. An existing `true` setting also opts AGY into Remote Control on the next interactive crew launch or resume. AGY adds only the session flag `--remote-control`. Claude adds `--remote-control <agent>` for access through Anthropic's relay. Codex starts its managed standalone app-server and attaches the TUI; if the role's standalone payload is missing, it warns and launches locally until installed. Accepts `true`/`false` (and common boolean spellings); an invalid value refuses launch. See [harnesses](harnesses.md) for the Codex prerequisite and recovery. | Claude: `true`; Codex and AGY: `false` |
| `SHANTY_CODEX_SESSIONS_ROOT` | Opt-in absolute base for managed Codex session logs only, expanded to `<base>/<agent>/sessions`. Set together with the three admission fields below. The mount is checked before stopping a daemon and checked again during setup; failure refuses launch with no local fallback. Existing session directories or links to another location are preserved and refuse setup: migrate them only through a separately verified stopped-owner cutover. Runtime sockets, config, credentials and other XDG state stay in their existing locations. Unset all four fields preserves legacy durability behavior. | unset |
| `SHANTY_CODEX_SESSIONS_MOUNT` | Required canonical mount point containing the session root (Linux only; configured use on other platforms refuses). It must be a mounted non-root, non-RAM filesystem. Setup writes relative to its pinned directory descriptor and rejects symlinked/nested-device destination components. | unset |
| `SHANTY_CODEX_SESSIONS_DEVICE` | Required expected decimal `major:minor` device identity for that mount. Read it from the actual deployment's mounted filesystem; do not copy another host's value. | unset |
| `SHANTY_CODEX_SESSIONS_MIN_FREE` | Required positive minimum available bytes on the session filesystem. Existing destination components must be owned by the launching user and mode0700; setup never changes their permissions. This is launch admission, not a retention or automatic cleanup policy. | unset |
| `SHANTY_STOP_CAPTURE` | a command appended LAST to every role's Stop hook list — the deployment's session-end knowledge-capture hook. Runs after the role's own stop machinery (send/drain/haul/feed-gate) settles. Solicitation etiquette (block-once, markers) is the command's own responsibility. Unset = nothing appended; shantytown ships no capture hook and hardcodes no path. | — |
| `SHANTY_STOP_RULING_MEMORY` | `1` enables the explicit-ruling Stop reminder once per unchanged session state, with a Camayoc record command. Uses the existing Stop policy; unknown transcript or ledger state allows Stop. See [stop policy](stop-policy-spec.md#optional-ruling-memory-reminder). | Off |
| `SHANTY_STOP_JEV_COMMAND` | Opt-in quoted argv for the canonical Jev MCP server. Classifies an open anchor using only bounded, masked last assistant message plus status; five-second total deadline. Unknown preserves stop routing. No command means disabled. | — |
| `SHANTY_STOP_SAMPLES` | Absolute private evidence directory for an opt-in, local-only 30-sample stop-hook collection. Requires a daily retention sweep before enabling; see [Private stop samples](stop-samples.md). Pane text is never attached to normal events. Unset = disabled. | — |
| `SHANTY_HIERARCHY_FILE` | the hierarchy file `st fleet roles sync` falls back to when the graph cannot be read (`.ttl`\|`.yaml`\|`.json` describing `CrewMember` + `reports_to`). Unset = look for `hierarchy.*` beside the crew root; if that is absent too, `sync` REFUSES rather than projecting an empty crew. Only the ontology-first *default* falls back — an explicit `--from quipu` that cannot reach the graph refuses instead of silently substituting this file. | `<root>/hierarchy.*` if present |
| `SHANTY_SHARED_CHECKOUT_OK` | set to `1` to allow ONE deliberate `git commit`/`rebase`/`merge` in a SHARED project checkout, past the guard `st repo worktree` installs there. Read by the hook, not by `st` — it is the maintenance escape hatch, not a mode. Everyday work belongs in `st repo worktree <repo>`, where index and HEAD are per-agent; the guard exists because a shared checkout's index is shared, so one session's commit can carry another's staged files and its reset can drop the other's commit, with git reporting success to both. Note the guard fires at COMMIT only — `git reset` has no hook and is not guarded, so this is a seatbelt, not a cage. | unset (guard active) |
| `SHANTY_STRANDED_WORK` | Stopped-owner sweep: `off` by default; `observe` records persistent attention after more than one measured hour; `release` additionally repools OPEN items with revision-fenced preservation comments. IN_PROGRESS stays assigned. No live rollout from source installation. See [stopped-owner work](stopped-owner-work.md). | off |
| `SHANTY_OWNED_WORK_PUBLISH` | Opt in to authenticated lifecycle observation publication from the existing stop, launch, capture and supervisor hooks. `1` enables it; otherwise local escalation stays active without graph writes. Facts use the configured host/root writer scope and expire to UNKNOWN for the held-work reader. See [lifecycle observations](stopped-owner-graph.md). | off |
| `SHANTY_GRAPH_CONTEXT` | how hard `st go` and `st agent cycle` insist on graph context: `advise` (default) warns and RECORDS the gap, `require` refuses a dispatch that names neither a `--quipu-node` nor a `--no-graph-context` reason. Advise is the default because this landed on a fleet whose scripts and crons already call `st go`, and a flag that refuses every existing caller the day it ships is a fleet-stopping change dressed as a measurement — so the ledger measures the habit first and the flip is one line once the callers carry it. Independent of the mode: a node the graph positively does NOT hold is refused either way (a wrong claim, not an absent one), while a graph that cannot be reached never refuses. Read the numbers with `st agent stats --graph`. | `advise` |
| `SHANTY_ENTITY_LINK` | the graph-node SUGGESTION for work that names none (aegis-4hhqoe.12): `write` (default) suggests and records the link as an inferred, quarantined `aegis:about`; `suggest` only prints it; `off` asks nothing. When `st go` names no `--quipu-node`, and when a resume brief carries no node, st runs camayoc `scripts/entity_link.py` (quipu `/search`, then one Jev choice with none-of-these) and SHOWS the result as a suggestion. It is never added to the dispatch's nodes: citing it with `--quipu-node` is the agent's act, and `st agent stats --graph` reads that act as accepted/rejected, the live precision. Any failure (no camayoc at `CAMAYOC_SOURCE`, default `~/.local/share/camayoc-src/camayoc`, no Jev key, a timeout) is "no suggestion" and never blocks a dispatch. | `write` |
| `SHANTY_JOB_BROKER_MAX_TTL` | Maximum lifetime in positive whole seconds for broker jobs, subject to the controller ceiling. Set on spawn and queue drain controllers at or below `shuttle-signer serve --max-ttl`. Other signing modes ignore it. | `21600` |
| `SHANTY_JOB_RUNS` | whether each ephemeral job is one Shuttle workflow run. With default settings, `shuttle` (default) starts a run at spawn, claims it on delivery and ends it on the report, signing with the administrator's EXISTING registered key (`--require-existing-keys`; no per-job key); `broker` uses a run-scoped capability via `SHUTTLE_SIGNER_SOCKET` and records locally verified transitions without administrator fallback; `none` records no run. A host with no `shuttle` on PATH records why on the ledger's `shuttle_run` and the job still runs. See docs/ephemeral-agents.md. | `shuttle` |
| `SHANTY_RECORD_JOB_RUNS` | Off by default. Set to `1` on the finishing controller to [publish finished Shuttle runs](finished-job-runs.md) through Camayoc. Requires access to the signed run ledger and a `cy record workflow-run` version that accepts the jobs pack’s `st:` AgentTypes. An unconfirmed write logs a warning and job teardown continues. | unset |
| `SHANTY_STALL_MIN` | minutes an idle worker may hold an in_progress item with zero pane/item/shell change before tend acts on the neglected anchor. At this threshold tend NUDGES the agent itself to close-or-release it (self-heal); the coordinator is only escalated to if that goes unanswered. Default 15 — ~30 consecutive unchanged 30s passes: far above prompt-render lag, far below the measured hours-long parked failure. The same threshold applies to LEADS: a lead idle on an in_progress item while holding ready work, unchanged for this long and not waiting on a live ephemeral job it spawned, raises one notice per stall episode to the administrator. Both checks exclude items with open blocking dependencies, including ready work counted for a lead. Unreadable dependencies are logged when a notice is due and do not suppress it. Ready items are counted after the same governor admission the haul applies, and asks and decision/blocked-labelled anchors are excluded, so a lead whose held work is all parked raises nothing; neither does a lead stall with no ready work. Separately, every stop-time haul wake (worker or lead) now leads with `you hold N ready item(s): <ids>`, where N includes the item that stop claims. | `15` |
| `SHANTY_STALL_ESCALATE_MIN` | minutes a still-frozen anchor waits AFTER the self-heal nudge before tend escalates it to the coordinator. Default = `SHANTY_STALL_MIN`: the agent gets the same grace to act on the nudge that it got to be noticed. Any progress in the window re-arms the episode, so an agent that acts is never escalated; an anchor that `st work defer` refuses as an ask (by label, title or type), or any decision/blocked-labelled anchor, is never nudged or escalated at all. | `SHANTY_STALL_MIN` |
| `SHANTY_GOVERNOR_WAKE` | **set by `st`, not by you** — the window name (`five_hour`\|`seven_day`) on the tend pass a governor reset-wake timer started. tend prints it when a tier is released, so the log says whether the crew came back via the one-shot wake or via the ordinary five-minute pass. Setting it by hand only mislabels a line; it changes no decision, because the timer never decides anything — it schedules a READING, and the reading releases the tier. Unset = an ordinary pass. | unset |
| `SHANTY_DARK_AGENTS` | names (space/comma-separated) Rule Zero and tend must never count feedable — panes another orchestrator keeps respawning with this deployment's worker settings, which carry the stop-event wiring but route nothing here. The launch-stamp ownership gate excludes unstamped agents structurally; this list is the explicit override/belt for named ghosts. | the gastown-dark crew |

What `st` puts INTO an agent's session at launch — read by the agent, not by `st`:

| variable | what it carries |
|---|---|
| `SHANTY_AGENT` | its own name |
| `SHANTY_CAPTURE_LEVEL` | resolved capture level at launch when configured, or `unknown` on lookup failure |
| `SHANTY_CAPTURE_DESTINATION` | `quipu` or `spool` at launch when configured, with failures routed to `spool` |
| `BOBBIN_ROLE` / `BEADS_ACTOR` | its tree position, and who its tracker writes are attributed to |
| `ST_ROLES` | its **stacked role set**, comma-separated — the trait-presets it holds, which a single tree position cannot express. Carried **opaquely**: `st` passes the set through and draws no conclusion from it. Emitted for every agent, including one whose set is just its tree position, so an agent's view of itself does not depend on whether its card has been migrated. |
| `ST_ROLE_DOMAIN` | which domain a domain-scoped role owns — a per-member parameter, so `keeper` stays reusable and the member supplies what it keeps. Omitted when absent, never emitted empty. |
| `ST_REPORTS_TO` | its lead, for an agent that wants it without re-reading its card. Omitted when absent. |
| `QUIPU_SERVER` | quipu, for `--registry quipu`, `st fleet roles sync`, or `st ops subscribe` | `http://localhost:3030` |
| `SHANTY_ONTO_NS` | the ontology IRI base your graph is keyed under | required for CLI graph access |
| `SHANTY_CONFIG_ENTITY` | Opt-in Quipu entity with a single versioned JSON configuration value. Local TOML wins per key; unavailable reads visibly retain source-bound last-good data. See [graph configuration](config-source.md). | unset |
| `SHANTY_CONFIG_FRAGMENT_CLASS` | Absolute governed fragment class IRI, selected locally. References are read through this class, never treated as untyped embedded policy. | unset |
| `SHANTY_CONFIG_SERVER` | Explicit server for the configuration source; the graph cannot redirect its own bootstrap reader. | unset |
| `SHANTY_INSTRUCTIONS_MODE` | `compare` reports byte-level migration differences; `apply` realizes the reviewed fragment body during provision. Local identity files stay untouched. | compare |
| `SHANTY_TOOLING_MANIFEST` | Absolute Quipu entity IRI whose single `rdf:value` is the canonical MCP, skills, and tooling-instructions JSON. Provision and doctor read it fresh; unavailable or ambiguous data refuses rather than falling back. See [harness tooling](harnesses.md#canonical-tooling-from-quipu). | unset (legacy local kit) |
| `SHANTY_SKILL_SOURCE_ROOT` | Absolute local toolkit source root used by `${SHANTY_SKILL_SOURCE_ROOT}/...` skill entries in the governed tooling manifest. Deployment `[env]` takes precedence over ambient environment; missing or relative roots refuse. | unset |
| `CAMAYOC_SRC` | Absolute local Camayoc source root used by `${CAMAYOC_SRC}/...` skill entries. Declare it per deployment before selecting a portable tooling manifest. | unset |
| `SHANTY_RULES_QUERY` | Name of the stored Quipu query that returns this deployment's crew process rules. When set, the session-start anchor tells every session to run it for its role and that a failed or empty read means the rules are UNKNOWN. Process rules then live in the graph, not in instruction files. | unset (no rules pointer) |
| `SHANTY_SIGNED_ANSWERS` | Path of the trust settings for [signed Ask answers](work-context.md#signed-answers). Read from `[env]` only, never from the ambient environment. | unset (off) |
| `SHANTY_ORPHAN_DIRECTIVES_QUERY` | Name of the stored Quipu query that returns operator directives no work item tracks (one row per directive, column `directive`). When set, the administrator's `st anchor` prints an ORPHAN DIRECTIVES section under DIRECTIVES with the exact count and the first names. A refused, truncated or overflowing read prints UNKNOWN, never zero. Other roles never read it. | unset (no section) |
| `SHANTY_DIRECTIVE_LIST_QUERY` | Name of the stored Quipu query that lists operator Directives for the compliance check (column `directive`, optional `label`, `text`, `check`, `action`). Each tend pass evaluates them with any `[directives.<key>]` bindings; a listed directive with no check reports UNCHECKED. An unreadable list is reported UNKNOWN. | unset (config bindings only) |
| `SHANTY_OPERATOR` | The operator's sender name in `st inbox`. A message sent by this name is captured verbatim as an `OperatorMessage` (see `st work directive` in cli.md) before it is delivered. Unset means no inbox capture: st never guesses who the operator is. The administrator's pane prompts are captured regardless. | unset |
| `SHANTY_DIRECTIVE_TRACK_MINUTES` | How long a confirmed operator Directive may go without a `trackedBy` seed before the administrator's `st anchor` shows it under UNTRACKED DIRECTIVES. | `30` |
| `SHANTY_TASK_DUE_REQUIRED` | `1` requires an explicit `st task --due` before tracker reads, duplicate advice or creation. Invalid policy values refuse. Dates and timezone-qualified instants normalize to UTC; no deadline is invented. | unset (off) |
| `SHANTY_QUEUE_POLICY` | `enforce` requires ranked Next intake and Now/head dispatch admission on Seeds. `observe` logs queue-order violations or unknown ordering without refusing dispatch or changing intake; other governors still apply. Audit failures warn without blocking observe dispatch. `off` disables queue observation/enforcement and is the rollback. Unknown values refuse. Existing unlaned plates require an explicit migration decision before enforce activation. | unset (off) |
| `SHANTY_QUEUE_REQUESTER` | The declared operator whose explicit "now" quote permits Now promotion. No name is embedded in the library. Absence refuses promotion; unreadable configuration refuses rather than falling back. | unset (UNKNOWN) |
| `SHANTY_BACKLOG_PICKUP` | `1` enables graph-ranked worker pickup after the current anchor ends. Requires the reviewed `seeds_work_rank_v2` stored query and the matching installed v2 consumer; there is no v1 fallback. Unknown query/revision/admission or active background custody prevents pickup. See [pickup gates](cli-dispatch.md#graph-ranked-pickup-after-an-anchor-ends). | unset (off) |
| `SHANTY_BOARD_METRICS_QUERY` | Named query used by the fleet-owner ranking advisory for reconciled P0 created/closed counts across seven UTC calendar dates. Failed or incomplete coverage is UNKNOWN. | `seeds_board_metrics_v1` |
| `SHANTY_METRICS_PREFIX` | the first word of every Prometheus series st writes (quiet-time, gaming and ephemeral storage textfiles). Alert rules and dashboards are keyed on series names, so a deployment that already alerts on them declares its existing prefix. A value that is not a valid metric-name start falls back to the default. Falling back, unset or invalid, is said once per process on stderr by the commands that write those textfiles, and as the `metrics prefix` row of `st ops doctor --deploy` (INCOMPLETE only when a declared value is unusable). | `shantytown` |
| `SHANTY_FOREIGN_UNITS` | systemd user units of another launcher that supervises the same crew, whitespace- or comma-separated. `st fleet tend --install` refuses while one is active or enabled (masked units are ignored), and `--status` warns about it. | unset (no known competitor) |
| `SHANTY_ONTO_CREW_CLASS` | the class local-name your graph uses for a crew member, resolved under `SHANTY_ONTO_NS`. Point st at your own vocabulary instead of adopting ours. | `CrewMember` |
| `SHANTY_ONTO_REPORTS_PRED` | the predicate local-name for the supervisor edge. | `reports_to` |
| `SHANTY_ONTO_STATUS_PRED` | the predicate local-name marking a non-live crew member (its ABSENCE means active, so a forgotten mark leaves a retiree visible rather than hiding a live agent). | `crewStatus` |
| `SHANTY_ONTO_ROLE_CLASS` | the class local-name for a declared ROLE — a trait preset your deployment defines rather than one st ships. | `CrewRole` |
| `SHANTY_ONTO_HAS_ROLE_PRED` | the predicate local-name for the member→role edge. Multi-valued: roles STACK on one agent. | `hasRole` |
| `SHANTY_ONTO_HOST_PRED` | the predicate local-name for the member→host edge (which rig host a member runs on). Its ABSENCE on a member reads as UNSCOPED, never as "this host"; once any member is placed, `roles sync` projects only the members placed on the declared local host (aegis-5du1bz). | `runsOn` |
| `SHANTY_ONTO_ROLE_NAME_PRED` | the predicate local-name holding a role's own name. | `crewRoleName` |
| `SHANTY_ONTO_TRAIT_PREFIX` | the shared prefix of the trait-axis predicates (`traitAttachment`, `traitScope`, …). One knob for the convention, not six for the axes. | `trait` |
| `SHANTY_ONTO_TRAIT_VALUE_CLASS` | the class local-name of the rows that RANK trait values, so a stacked role set with a conflicting single-valued axis resolves from declared data instead of a tie-break in code. | `TraitValue` |
| `BOBBIN_QUIPU_REMOTE` | Shantytown sets this to the selected `QUIPU_SERVER` for Claude and Codex. The SessionStart hook requests up to 15 lines of Bobbin memory evidence. Missing configuration, silent output or an unreadable response produces an UNKNOWN line. Set `BOBBIN_MEMORY_RECALL=0` to disable this read. | absent without `QUIPU_SERVER` |
| `BOBBIN_SERVER` | bobbin, for `st repo context` | `http://localhost:8080` |
| `SHANTY_CYCLE_STUCK_AFTER` | seconds a pending, un-refused cycle request may read as `cycling` in `st crew` (aegis-az0a40.1). After it, the request is not treated as in flight: the agent is judged by its pane (up/down), the JSON rows carry `cycle_request_stale: true` and `cycle_request_age`, and the table names it. A bad or non-positive value falls back to the default. | 1800 |
| `SHANTY_AUTO_CYCLE` | `0`/`off`/`false`/`no` turns OFF tend's auto-cycle (aegis-zl7jwm). When on, an agent idle past the 400k cycle line that has commented on its plate bead since tend's cycle prompt gets a cycle request, served at an idle turn; without that checkpoint it is nudged once to write one and is never cycled. | on |
| `SHANTY_SELF_CYCLE_SERVE` | `0`/`off`/`false`/`no` stops `st agent cycle --self` from starting its detached single-agent waiter (aegis-oj2z7m), leaving the request to `st fleet tend`. The waiter performs the request at the agent's next idle turn and gives up after 20 minutes. | on |
| `SHANTY_CHECKPOINT_JEV_COMMAND` | installed Jev MCP server command for checkpoint-only handoff quality advice before cycling. Five-second judge deadline; one rewrite opportunity per launch below measured cycle depth; unknown or saturated depth proceeds. Usually set in `[env]`. | `SHANTY_CREATE_JEV_COMMAND`, otherwise UNKNOWN advice |
| `SHANTY_ESCALATE_COMMAND` | the human-escalation command `st fleet watch` runs when a peer administrator stays down past `--escalate-after` or a repair fails (aegis-az0a40). Invoked as `<command> -s <severity> "<description>"`; its exit code is the verdict (0 paged, 1 fallback attempted, 2 nobody paged). Usually set in `[env]`. Unset = the watch alerts and repairs but says `escalation NOT CONFIGURED` and pages nobody. | — |
| `SHANTY_JOB_DEFINITIONS` | Job definition source: `local` retains compatibility lifecycles and recruitment defaults; `quipu` reads AgentType profiles and requires published digest-pinned Shuttle lifecycles. Failed reads refuse without fallback. Enable only after registry admission. | `local` |
| `SHANTY_RANKER` | `policy` to weight the admin workflow by Yupana blast radius; else rule-based | — |
| `SHANTY_FORGE_URL` | a self-hosted forge: `st ops doctor`'s release checks, and the base URL for `--backend <forge-backend>` (issues as work items; pair with `SHANTY_FORGE_TOKEN` and `--repo owner/name`) | `http://localhost:3000` |
| `SHANTY_LANDING_AUTHOR` | `st agent spawn --drain-events`: the st agent name a Forgejo `ci-green` merge event is classified and landed as through `pr-risk.py` | unset (ci-green landings stay pending) |
| `SHANTY_METRICS_PREFIX` | the first word of the stranded start ticket gauges (`PREFIX_eph_stranded_tickets{host}` and its companions, see [stranded start tickets](ephemeral-agents.md#stranded-start-tickets)). Alert rules are keyed on the series name, so a deployment that alerts under another prefix declares it in `[env]`. A value that is not a valid metric name falls back. | `st` |
| `SHANTY_FORGE_LOG_READER` | Controller executable for bound Forgejo CI task logs; absolute path, argv described below | undeclared (logs refused) |
| `SHANTY_CI_RED_NOTIFY` | Deliver durable CI-red notices after PR-event admission | off |
| `SHANTY_VERDICT_APPROVAL_SUPERSEDES` | Merge-gate verdicts: a trusted non-author APPROVE recorded after another reviewer's REQUEST CHANGES on the same head supersedes it (a tie keeps the veto). `0`/`off`/`false`/`no` restores "any reviewer's veto blocks" for rollback. | on |
| `SHANTY_REVIEW_CHURN` | JSON ownership and trust maps by forge for [PR review churn](ephemeral-agents.md#review-churn-notices) | unset (no lead delivery) |
| `SHANTY_STALE_DRAFT` | JSON trust and hold lists by forge for [stale draft finishers](ephemeral-agents.md#stale-draft-finishers) | unset (GitHub associations; Forgejo trusts no author) |
| `SHANTY_CI_RED_FALLBACKS` | JSON object mapping repository slugs to fallback crew leads | `{}` |
| `SHANTY_FORGE_HOST_ALIASES` | `st repo pr`: comma-separated exact origin hostnames allowed for the configured self-hosted forge API host, case-insensitive; no ports or wildcards; requests and credentials still use only `SHANTY_FORGE_URL` | empty (same host only) |
| `SHANTY_FORGE_TOKEN` | API token for `--backend <forge-backend>` (issue read/write on the repo) | — |
| `SHANTY_FORGE_TOKEN_FILE` | API token in a readable 0600 regular file. For Forgejo spawn reads, a jobs declaration with `deliver = "file"` supplies a private file for each request and uses the forge URL from deployment `[env]`. This also covers queue drains. Otherwise `SHANTY_FORGE_TOKEN` takes precedence. | unset |
| `SHANTY_SECRET_COMMAND` | Secret resolver command template containing `{reference}`; no shell is used. | unset |
| `SHANTY_FORGE_AUTH_ERROR` | Internal job-launch failure marker; self-hosted forge readers refuse the PR step when reference resolution failed. | unset |
| `SHANTY_REACTOR_URL` | reactor, if you use it as an event source | `http://localhost:8075` |
| `SHANTY_CANONICAL_SOURCE` | the checkout a fleet deploy must be built from, for `st ops doctor`'s self-check. Unset and not in a git checkout → the check is `CANNOT_TELL`, never OK. | the MAIN working tree of the running package's checkout (a linked worktree resolves to its primary, never itself) |

⚠️ **`SHANTY_ONTO_NS` is data identity, not cosmetics.** Every triple in a graph is keyed under it.
Pick one per graph, set it before the first write, and never change it — repointing it does not
error, it just stops new facts from joining the old ones.
CLI graph clients refuse before sending a request when the namespace is missing
or is the documentation example. Local commands still work without a namespace.
Library clients outside a CLI invocation retain the warned example fallback.

Operator prompt capture defaults to administrators. Set `operator_capture = true`
under `[agents.<name>]` to capture prompts typed into another agent’s pane, or
`false` to disable capture for an administrator. Explicit values override the role
default. Claude and Codex launches materialize per-agent settings from the local
store configuration, including on peer hosts; configure the receiving store and
relaunch the pane after changing this setting. Prompts spool locally before the
existing detached Quipu flush; attributed `[from x]` deliveries are excluded.

### Operator capture visibility

Omit `[capture]` to keep the existing shared Quipu writes without item lookups.
To keep selected messages and directive links local, declare levels from
least to most restrictive.

```toml
[capture]
default_level = "shared"
order = ["shared", "private"]

[capture.levels.shared]
destination = "quipu"

[capture.levels.private]
destination = "spool"
remote_view = "pointer"

[agents.example]
capture_level = "private"
```

List every level exactly once. Only `shared` in first position may use
`quipu`. The most restrictive of the workspace default, the recipient's
level and all `capture:<level>` labels on the current item wins. With no
current item, only the recipient and workspace apply. Tracking also checks
the target item. Unknown configured levels are load errors.

A spool decision, unknown label or unreadable routing context keeps the
record in the local 0600 spool. An attention line appears in
`st work directive list` and administrator notices. Flush rechecks the
original item before delivery. Removing a restriction does not release
previously held records.

Pre-compaction transcript tails, automatic runtime checkpoints and
`cycle --checkpoint-file` use the same policy. Restricted checkpoints stay
in 0600 JSON files under `<root>/checkpoints/<SHA-256 of item ID>/`.
Set `remote_view = "pointer"` on a spool level to post only the level,
host, UTC timestamp and SHA-256 of the checkpoint body to the item.
The default `"none"` posts nothing. Unknown routing context also suppresses
pointers. Ordinary item comments are unchanged. Launch variables reflect
the item at startup. Checkpoint writes resolve the policy again.

## The operator (`[operator]`)

Shantytown names no person in its source. Every label, title prefix and
matcher that refers to the human who runs a deployment is derived from one
handle, `name` (default `operator`):

```toml
[operator]
name = "operator"            # lowercase handle
notes_prefix = "operator"    # item-note fields; defaults to name
repository_aliases = { "old-owner/quipu" = "intigraph/quipu" }  # renamed repositories
vocabulary_aliases = ["https://old.example/quechua/ns#"]        # earlier namespace spellings
ignore_handles = ["review"]  # handles in stored labels/titles that are not the operator
handle_aliases = ["op"]      # further names of the SAME operator; read, never written
```

A protected repository cannot be a key in `repository_aliases`. Operator decision labels use Unicode case folding for comparisons.

`handle_aliases` gives one operator a second name without a second operator.
Every reader that matches the operator's handle accepts `name` or any alias:
`needs-<alias>`/`decision-<alias>`/`blocked:needs-<alias>`/`needs-<alias>-decision`
labels, titles starting with `ASK <alias>`, `<alias>-directive` labels and
directive IRIs, `<alias>_quote` note fields and `[from <alias>] <alias> ruling:`
lines. So haul, the Rule Zero feed, dispatch, stranded-work release, the gate
backstop, directive ranking and `st ops doctor` treat them as the operator's.
Writes and generated labels, titles and notices still use `name` (and
`notes_prefix`) only. The stored rank queries take a single `directive_label`
parameter, so their directive band still reads `<name>-directive` alone. An alias
must be a lowercase handle, may not repeat `name`, may not also be listed in
`ignore_handles`, and may not equal a crew member's name (a `[crew.<name>]` or
`[agents.<name>]` table, or a card in the deployment's `crew/` directory). Any of
those is refused at load, and the gate paths refuse with
`operator policy UNKNOWN`, like any other `[operator]` error.

`[operator]` is read on its own, not through the whole-file load, so a mistake
in another table never resets the operator to the defaults. When `[operator]`
itself cannot be read (the file is not valid TOML, or the table is invalid),
there is no safe default: haul, the Rule Zero feed, dispatch, stranded-work
release and the gate backstop refuse with `operator policy UNKNOWN` until it is
fixed, rather than classify asks under the name `operator`.
The Quipu CI classifier still protects its canonical repository. With unreadable
aliases, auto-merge for other repositories requires the forge's base repository
name to match the requested owner and repository.

`vocabulary_aliases` lists earlier namespace IRIs that this deployment's stored
Quechua facts may still use. Reads accept them as the canonical namespace
(`https://w3id.org/intigraph/quechua/ns#`); nothing is written under them and
stored facts are never rewritten. Without aliases, Quechua reads use the canonical namespace.
For episodes and rulings, `st-context` also checks the deployment ontology.
It lists the predicates checked and counts duplicate links only once before
applying each section's limit.

**Breaking upgrade: legacy vocabulary is no longer read by default.** Earlier
releases always read one hard-coded earlier namespace for `blockedOn`,
`Directive`/`aboutWorkItem`/`trackedBy` and the job catalogue's `sourceKind`,
`owner` and `enabled`. That namespace is now read only when it is listed in
`vocabulary_aliases`. A deployment whose stored facts still use it loses those
facts on upgrade: legacy blocker edges stop holding work back, so blocked work
reappears in ready lists and haul; directives linked only under it drop out of
ranking and `st-context`; and a job catalogue spelled in it is refused. Before
installing this release on such a deployment:

1. Add the earlier namespace to `[operator] vocabulary_aliases` in
   `shantytown.toml`. An older st refuses the unknown key, so install first and
   add the key immediately after, before the next tend or haul runs.
2. Reload the stored rank queries (see below).
3. Run `st ops doctor`. Its `STORED BLOCKER VOCABULARY` row reads which
   `blockedOn` spellings the tracker graphs actually hold and exits 1, naming
   each one, when a spelling is neither canonical nor listed in
   `vocabulary_aliases`; it exits 2 when the store cannot be read. A missing
   alias otherwise looks exactly like "no blockers".

The stop hook skips ready rows with nonempty `open_blockers`. Ranked pickup
also stops if a fresh candidate read reports an open blocker. These checks
depend on the tracker reporting the edges, so the alias still matters.

The same applies to the operator's handle. Earlier releases built one handle
into source; it is now `[operator] name` (default `operator`). A deployment
whose stored items use another handle loses them as asks on upgrade:
`needs-<old>`/`decision-<old>` labels and titles starting with `ASK <old>` (with or
without a colon) stop keeping items
off workers' hauls, `<old>-directive` items drop out of directive ranking, and
`<old>_quote` notes stop feeding the gate backstop. Set `name` and
`notes_prefix` to the handles those items use before the next tend or haul.
`st ops doctor`'s `STORED OPERATOR NAMING` row reads the labels, ASK titles and
`_quote` note fields the tracker graphs hold and exits 1, naming each spelling,
when its handle is neither the configured one, one of its `handle_aliases`, nor
listed in `ignore_handles`
(for a crew name or a generic word such as `needs-review`); it exits 2 when the
store or `[operator]` cannot be read.

On each host with governor publication enabled, a local `st fleet tend` sweep
checks both sets of spellings in one board query at most once every 24 hours.
The next governor push and subsequent pushes include
`st_unread_stored_spellings` for that instance. Zero means every stored spelling
was recognized. A positive value can indicate a missing or incomplete
`[operator]` table. Run `st ops doctor` for the individual spellings.
A failed, incomplete, expired or missing observation produces no sample.

The rank queries (`queries/seeds-work-rank-v*.ttl`) take the directive label as
the `directive_label` parameter. Reload the stored queries before installing a
shantytown that passes it.

Two release identities are repository settings, not source:
`SHANTY_SHARE_REPOSITORY` (environment, default the project's repository) names
where the repository share is published, and the repository variable
`HOMEBREW_TAP_REPO` names the tap that `release.yml` notifies (unset: no
notification; the tap reconciles on its own schedule).

| Derived from `name` | Default |
|---|---|
| ASK labels | `needs-operator`, `decision-operator` (plus `blocked:human`, `desk`, `decision-needed`) |
| Human-blocked labels | `blocked:needs-operator`, `needs-operator-decision` |
| ASK title prefix (case-insensitive) | `ASK operator` |
| Directive label and directive IRI prefix | `operator-directive`, `<ontology>operator-directive-` |
| Ruling line read by the Stop reminder | `[from operator] operator ruling: ...` |
| Person recorded by `cy record decision --by` | `person-operator` |

`notes_prefix` names the ask provenance fields the gate backstop reads
(`<prefix>_quote`, `<prefix>_source`, `<prefix>_ask_at`) and its notices
(`<PREFIX> ASK NOT STARTED ...`). A deployment that already uses other
spellings sets them here, never in source. Unknown keys are refused.

## Gate backstop recipients (`[escalation]`)

The gate backstop sends stalled-gate notices and an operator ask that has not been
started to the administrator. The administrator is the one crew card whose role
is `administrator`. On a host whose `[host] name` is set, only that host's cards
and cards with no host count. If two cards hold the role, the backstop refuses:
it delivers nothing, logs the error naming both, and keeps its ledger.
`st work defer` refuses its administrator-reason path the same way.

An ask still not started after the administrator's notice goes to a second
recipient, `[escalation] human_proxy`:

```toml
[escalation]
human_proxy = "agent-name"   # one agent name
```

- Key absent from a config that loads: there is no second hop. The ask stays with
  the administrator, and every use logs `[escalation] human_proxy is not configured;
  the second hop is skipped`. There is no built-in recipient name.
- Config that does not load (for example `human_proxy = 42`): the second hop is
  refused, nothing is delivered and the ledger does not advance.

**Upgrade order:** install the st release that knows this key first, then add the
key. An older st refuses unknown top-level keys, so adding the key earlier
breaks its config load.

## Scheduled jobs (`[jobs]`)

Job config lives in Quipu (see [scheduled jobs](jobs.md)). The `[jobs]`
table has three keys. Any other key is refused.

```toml
[jobs]
graph = "urn:aegis:scheduled:jobs"   # the Quipu graph jobs are declared in
timed_files = "refuse"               # or "migrate", for a migration window only
scheduler = "local"                  # or "chaski"
```

- **`graph`**: an absolute IRI, empty by default. When set, `st work jobs list`
  and `check` read only this graph and never fall back to `<root>/jobs/*.toml`.
  `st work jobs new` writes to it, and tend stops running file jobs. Leave it
  unset on a host whose event (`on`) file jobs are still live, until the Chaski
  consumer (aegis-6vf.11) exists. Graph mode would stop them. A value that is
  not an absolute IRI is refused.
- **`timed_files`**: `"refuse"` (default) or `"migrate"`. A job file with a
  `cron` or `every` trigger is refused, and the refusal names `st work jobs new`.
  `"migrate"` keeps such files firing on a host that still has them, and every
  tend pass and `st work jobs` read warns. Set it only before deploying to such
  a host, move the jobs, delete the files, then remove the setting.
- **`scheduler`**: `"local"` (default) or `"chaski"`. `"chaski"` skips tend's
  local job evaluator entirely, for a host whose jobs Chaski fires.

## Named accounts

A harness may have several independent subscriptions. Account names must differ
from legacy lane names (`base`, `claude`, `codex`, `opencode`). Existing deployments
with no accounts keep their current behavior. An optional `default = true` maps
unnamed cards of that harness onto one account; at most one default per harness
is allowed. Models are declared by the operator; switching does not guess a
provider model or carry the previous provider's explicit model across.

```toml
[accounts.primary]
harness = "claude"
model = "operator-selected-model"
credential_ref = "secret:PRIMARY_NATIVE_AUTH"
default = true
[accounts.primary.governor]
source = "textfile"
path = "/var/lib/agent-meters/primary.prom"
max_agents = 3
[[accounts.primary.governor.tier]]
at = 80
min_priority = 0
[[accounts.primary.governor.tier]]
at = 95
action = "drain"

[accounts.backup]
harness = "codex"
model = "operator-selected-codex-model"
credential_ref = "file:/secure/account-backup/auth.json"
[accounts.backup.governor]
source = "textfile"
path = "/var/lib/agent-meters/backup.prom"
max_agents = 2
[[accounts.backup.governor.tier]]
at = 80
min_priority = 0
[[accounts.backup.governor.tier]]
at = 95
action = "drain"
```

Each account requires independent tiers, a cap and independently identifiable
usage. Prometheus requires `usage_account`, which filters every sample by its
`account` label; textfiles can use it too. Distinct files or session paths may
supply independent readings. Duplicate usage coordinates and the unscoped Codex
app-server reader are refused. Named accounts participate in the existing balance
advisory across the whole fresh set; stale or unrated lanes cannot supply a preference.
Caps still gate every launch and automatic switch.

Account launch admission reserves capacity for each non-retired administrator
in the canonical registry on a configured host, within that account's existing
`max_agents`. Workers cannot consume an offline administrator's reserved slot.
A running administrator occupies its own reservation; an administrator launch
still counts against the same hard total cap. Harnesses sharing a legacy base
account share its reservations too. Peer process rows cannot grant the role.

At a cap of three, two workers leave one reserved slot for an administrator.
If three sessions already occupy the account, even administrator repair refuses:
stop an agent in that account before relaunching. `--despite-hold` overrides only
the gaming/quiet-time hold. It does not override account capacity, FULL STOP,
a frozen account or unknown fleet admission. No spend override is provided.

Credential references support `secret:KEY`, `env:VARIABLE`, and an absolute
`file:` path. Configure `[env] SHANTY_SECRET_COMMAND` as a command template,
for example `"example-secret get {reference}"`. It is split into arguments without
a shell; each `{reference}` is replaced by the reference key. An absent command
or missing placeholder refuses resolution. Output is captured and never logged.
Secret/environment values contain the
harness's native credential JSON object. They bootstrap a private profile once,
then preserve native refreshes. To rotate the reference, change its key or path;
the profile identity includes the reference. A file reference links to the
operator's credential file so its updates remain authoritative. Keep credential
files outside Git and restrict access. Inline credentials are refused.

Profiles live under `$XDG_STATE_HOME/shantytown/account-profiles` (otherwise the
user's standard state directory), mode 0700 with projected files mode 0600.
Claude uses its private `CLAUDE_CONFIG_DIR`; Codex gets per-account, per-agent
settings with an authentication link outside the deployment checkout. Ambient
provider API keys and inherited profile paths are cleared for a named-account
launch. Cards, requests, process markers and command lines carry only identity
and references, never credential values. No additional Python runtime dependency
is required.

Cards may set `account` and `auto_failover`; omitted values preserve an existing
projection and an explicit `false` disables failover. Role harness pins and browser
capabilities remain admission constraints. Live acceptance requires operator
provisioned accounts and an authorized observed launch; fixture tests do not
establish that a real subscription or its native refresh works.

### Context reminders

`[session_budget] context_threshold_pct` configures the context handoff target
(default 50% when context monitoring is declared);
`context_window` supplies capacity when the transcript does not report it. Role
and agent overrides use the existing `context_by_role` and `context_by_agent`
tables. `[session_budget.context_by_harness.<harness>]` declares only a
`context_window` for every agent whose card resolves to that harness (card, role,
fleet default, as launched), including agents named at launch. Capacity is
resolved apart from the thresholds: a window declared in the agent's own table
wins, then one declared in its role's table, then the harness window, then the
fleet `context_window`. An agent table that sets only thresholds therefore keeps
its role's window. Thresholds come from the agent's table when it has one, else
the role's; keys that table omits come from the fleet settings. To remove an
override, delete its key, and delete the table too when that was its only key: an
empty agent, role or harness table is refused.
A threshold crossing produces a visible hook instruction to checkpoint
and request `st agent cycle --self --checkpoint-file <notes-file>`.
`context_hard_pct` sets a separate handoff line (default 75%, configurable above
the target and at most 80%). At that line every Stop instructs handoff before
further work; no advisor can override it. These are turn-boundary instructions,
not asynchronous interruption or a scheduled cycle. Leave an in-progress
operation safe before handing off. A single long turn can cross either line
before its next Stop, so retain the harness's pre-compaction safety hook.

Between the target and hard line, the hook asks Jev through
`SHANTY_CONTEXT_JEV_COMMAND` (falling back to `SHANTY_CREATE_JEV_COMMAND`). The
request contains percentage, capacity, bounded active-work titles and a recent
call-in rebuild estimate when available. Missing work or cost remains UNKNOWN.
The existing `st agent advise` signal supplies the optional relatedness/next-need
estimate; its reason is bounded to 500 characters. No conversation is sent.
The judge has a five-second wall-time budget. A continue choice requires 0.75
confidence and lasts at most ten minutes or five additional percentage points,
then Jev is asked again. Missing, failed or uncertain advice asks for handoff.
`context-decisions.jsonl` retains the input, decision, chosen criterion and Jev
provenance; failed logging grants no exception. Without an exception, the soft
hint is once per crossing. Dropping below target or beginning a new session
re-arms it. Worker, lead and administrator Stop paths all use this policy.

For example, `context_threshold_pct = 50` and `context_hard_pct = 70` leave a
20-point exception range. Declare `context_window` for every Claude session:
its model name does not distinguish window variants. Codex uses native capacity
when no override is present. Check each host's effective configuration and hook
registration; a source change does not arm a deployment or establish live
handoff acceptance.

SessionStart binds the hook's exact session and transcript before the anchor is
rendered. Until the new transcript contains usage, occupancy is UNKNOWN, rather
than the previous session's percentage. After a cycle, a failed/empty plate read
submits a guarded anchor/resume prompt; it does not assign the checkpoint pointer
as work or modify an unreadable tracker.

A governor refusal is terminal for post-cycle redispatch. The fallback itself
requires the existing governor to admit a lowest-priority status prompt; it
cannot borrow a checkpoint's priority when the current plate is unreadable.
The recovery prompt asks for verification before work, and creates no work item.

## Per-crew file memory (default OFF)

`[memory.<crew>]` declares one opt-in Claude plan. `enabled` is boolean and
defaults to false; the remaining fields are `server`, `deployment`, `project`,
`account` (optional exact named-account/`legacy` pin; empty uses the selected account), `source` (the actual existing
native directory), `outbox` and `staging`. Enabled plans require all three
directories to exist, not overlap and satisfy the private-directory checks.
See [crew memory](crew-memory.md) for the identity, conflict and rollout contract.
No memory body, bearer or account credential belongs in this table.

`SHANTY_MEMORY_GENERATION` is an internal per-launch marker emitted into a
prepared Claude settings artifact. It identifies a pending/active retained
generation; it is not an operator override or authority to import arbitrary
paths. SessionStart must acknowledge the matching pending selection before
Stop can ingest it. Codex and OpenCode receive no generated-writeback adapter.

### Attended review enqueue custody

`[ephemeral] review_enqueue_attended_uid` and `review_enqueue_attended_dir`
select the controller UID and an existing private custody directory for attended
reviews. The directory and its `intents` and `bindings` children need mode 0700
and clean ancestry. `review_enqueue_enabled` defaults false and requires an
absolute `review_enqueue_command` when enabled. See [attended review reports
and enqueue](attended-review-enqueue.md) for enrollment, the ordinary native
adapter, refusal behavior and the separate protected-job policy contract.

### Deployment credential names

Credential launch helpers use the installed Python package even when the pane
starts in a checkout containing an older copy of shantytown. The target checkout
does not supply the credential introducer's modules.

Use `[ephemeral] forge_token_ref` and `[env] SHANTY_FORGE_URL`,
`SHANTY_FORGE_HOST_ALIASES`, `SHANTY_FORGE_TOKEN`, `SHANTY_FORGE_TOKEN_FILE`,
and `SHANTY_FORGE_AUTH_ERROR`. The previous provider-specific names and secret
reference scheme remain read aliases for one release and log a one-line
deprecation naming their replacement. Neutral names take precedence.
Self-hosted forge lifecycle reads use the same neutral URL setting and alias resolver.
Declare SSH/web host aliases explicitly in st configuration, for example:

```toml
[env]
SHANTY_FORGE_URL = "https://api.example"
SHANTY_FORGE_HOST_ALIASES = "git.example,ssh.example"
```

Declare `[env] SHANTY_FORGE_LOG_READER` as an absolute executable path to enable
Forgejo `ci-log` reads. The controller invokes `[reader, "owner/repo", "task_id"]`
without a shell, after binding the task and run to the fresh job PR head.
Exit 0 means the complete log is on stdout; nonzero means unavailable or not yet
flushed (UNKNOWN). Stderr is discarded. Execution is limited to 15 seconds and
1 MiB of stdout; exceeding either bound refuses with UNKNOWN. The reader runs
in the controller, never in the job. Forgejo `ci-run` returns bound run metadata
and task IDs for subsequent `ci-log` reads. Its `complete` flag is true only
when the task collection was exhausted without growth during the scan. Bounded
scans with matching tasks return `complete: false`; zero matches at the page
bound refuse as UNKNOWN. New dispatches may shift page offsets; repeated task
IDs are skipped, while decreasing totals and malformed pages refuse. Main-red Forgejo reads stay refused.

Task publication preflight accepts the configured API hostname and these exact
aliases as one Forgejo identity. Hostnames are case-insensitive; list no schemes,
ports or wildcards (a web remote may still include its port). Owner and repository
must still match exactly. Undeclared hosts refuse, and GitHub verification is
unchanged. API requests and credentials always stay on `SHANTY_FORGE_URL`.
`[ephemeral.forge_by_repo]` maps quoted `"owner/name"` keys to `"github"` or
`"forgejo"` for review, triage and task PR jobs. Unknown kinds and checkout
mismatches refuse before launch. Forgejo metadata, publication leases and
publication rechecks use the configured API URL and credentials. In-repository
Forgejo heads establish internal ownership; GitHub retains its author-association
check. Drafts and holds still refuse triage. Without a mapping, dispatch uses the
checkout origin, or probes the configured self-hosted API when no checkout exists;
only a confirmed repository 404 permits fallback to GitHub.

See the [provider-neutral configuration migration](migration/provider-neutral-config.md)
for the deprecated spellings and upgrade steps.

`[env] SHANTY_ONTO_NS` supplies the exact instance ontology base, including its
final slash or hash. Gate verdicts, recruitment and compatibility readers use
that same base. The default is `http://shantytown.example/ontology/` on these paths.
`[env] SHANTY_DARK_AGENTS` supplies excluded agent names separated by spaces or
commas; the default excludes nobody. Declare deployment exclusions explicitly.

### Foreground protection on an offload peer

Set `[ephemeral] foreground_signal` to an absolute local heartbeat path only
on a [shared offload host](multi-host.md#single-job-offload-peer). This requires
`max_agents = 1` (or `0` to disable launches). Runtime pool overrides cannot
raise this limit. Other peers retain normal pool sizing and launch behavior.

### Roles that may queue jobs

`[ephemeral.spawn_roles]` names the crew roles that may start or queue a new job:
`jobs` for task, review and triage, `apply` for apply jobs. Each is a list of
`lead`, `worker`, `keeper` or `administrator`; a key left out keeps the default,
the administrator and leads. A list replaces that default, so name `lead` in it to
keep leads. A role admitted only by this setting may not pass any `--despite-*`
override, `--after-report`, `--max-context-k` or the memory caps, and may not put a job
above the priority of its item. See [Who may queue a job](ephemeral-agents.md#who-may-queue-a-job).

### Read gates on other hosts

A job may not log in on another host. `[ephemeral.ssh_gates]` names the exceptions:
each entry has exactly `login` (`user@host`) and `key` (an absolute or `~/` path),
and a job reaches it as `ssh-gate NAME 'COMMAND'`. List only keys that the host pins
to a forced command which allows reads: `st` does not check the command. The default
is none. See [Other hosts](ephemeral-agents.md#other-hosts).

### Agent names

`[ephemeral] names` is an optional ordered list of unique names matching
`[a-z][a-z0-9]{1,15}` (2–16 lowercase letters or digits, starting with a letter).
An omitted or empty list keeps the default six-digit random hex token.
For example:

```toml
[ephemeral]
names = ["rex", "raptor", "trike", "brachio", "dilo", "galli", "compy",
         "para", "stego", "ptera", "spino", "pachy", "ankylo", "cory",
         "cerato", "mamen", "edmo", "apato"]
```

A task takes `eph-task-rex`, then `eph-task-raptor`, in list order. Once all
base names are taken, allocation tries the list with `-2`, then `-3`, and so on.
Each job kind allocates independently. Every existing ledger filename reserves
its identity, including completed and unreadable records, until retention removes
it. Allocation and the ledger write share the existing spawn admission lock.
The full `eph-<job>-<name>` identity remains in panes, inbox senders and comments.
Explicit controller-bound identities retain their assigned names.

#### Job notifications

Under `[ephemeral]`, `legacy_job_wakes = false` keeps successful queued starts
quiet and counts confirmed live result delivery at the next stop.
Set it to `true` to restore start messages and stop reminders after live delivery.
`paused_agents = []` lists agents whose job results should wait for their
next stop even when their pane is available. Failed jobs and dropped tickets
go to their supervisor. This list is independent of automatic feed holds.
See [job notifications](ephemeral-agents.md#the-spawn-queue).

#### Plain names

`[ephemeral] plain_names = true` names every new job `<word>-<6 hex>`, for example
`raptor-3f9a1c`, whatever its kind. The default is `false`.

- The word and the token are both random. Nothing counts and nothing reads older
  names, so hosts with separate records can launch at the same time. If this host
  already uses a name (a record, a runtime home, a held name, a mini or a branch
  `wt/<name>`), `st` draws again, at most 8 times, and then refuses the launch.
- `names` may choose some of the built-in words shown above; without it, all 18
  are used. Other words and an empty list are refused while the setting is on:
  without a prefix, the built-in list is what tells a job from another name.
- The name does not say the kind. The job's record does, and `st agent spawn
  --list`, result lines, the job's own messages and its tmux window name show it
  as a separate word (`UNKNOWN` when the record cannot be read). A check that
  needs the kind and has no record gets no proof from a plain name.
- A crew member cannot have a name of this shape, also while the setting is off:
  `[crew.<name>]`, card writes and launches refuse it.
- Older names stay valid, and jobs in flight keep theirs.

Turn it on only when every tool that reads job names or `wt/<name>` branches
knows this shape too. Each host sets it for itself, and setting it back to
`false` is the way back: new jobs then get the older names at once. An `st`
version from before this setting does not recognise a plain name as a job, so
let those jobs end before you install one.

### Release bot authors

`[ephemeral] forge_token_ref` optionally names a credential reference such as
`secret:EXAMPLE_TOKEN`, `env:EXAMPLE_TOKEN` or `file:/example/token`.
Literal credential values are rejected. Self-hosted forge jobs resolve the reference at
launch through the account credential resolver into that job's process environment.
Tmux launches resolve under the controller identity before isolation, then pass
the credential through `execve` environment only. The isolated job need not read
the controller's job record, configuration or credential helper.
GitHub jobs and ordinary crew launches receive no projected credential. Resolution
failure leaves the coding job running, but refuses self-hosted forge PR API operations with
a non-secret error. Missing or unreadable job records and credential-helper startup
failures also leave the coding command running; inherited job credentials are
removed before resolution. The interactive launch shell retains job control so
tmux sees the agent as the foreground program, including account preparation
commands. Protected UID launches resolve as the admitted controller,
using its private secret-manager configuration, never as root. Environment references
must be available to the resolver; protected launches use a minimal environment.
Codex ephemeral launches disable shell snapshots to prevent environment capture.
Any job token is readable by the job: pair it with branch protection so it can open
PRs without pushing the default branch. Configure and verify that protection before
enabling the reference.

To let the controller add labels to new Forgejo task drafts, set
`forge_review_token_ref` and list each allowed repository under
`[ephemeral.forge_hold_labels]`. The list defaults to empty. Each entry names
`hold` first and optionally one more required repository label.

```toml
[ephemeral.forge_hold_labels]
"example/project" = ["hold"]
"example/library" = ["hold", "do-not-merge"]
```

With the controller credential configured, task endings queue new holds for
the next reap pass. An unlisted repository gets no controller write. Without
the credential, the existing job-token path remains in use.

`[ephemeral] forge_review_token_ref` optionally names a second credential, the
controller's own, for Forgejo review verdicts and new draft holds. It is unset by
default, and then the review job posts the comment with its own token, as before.
When it is set, a Forgejo review job posts nothing. The controller posts the
comment with this credential and reads it back. For a verified verdict in the
job's mailbox, the reap pass (`st fleet tend`) posts it before any landing step,
using the summary as the job reported it, without the landing notes. A report
that runs in the job's own process leaves the verdict on the job's record for
the next reap pass instead. A verdict that is not posted first runs no landing
step. Once a later pass has posted an APPROVE and its job has ended, st tries the
landing once, through the ordinary gates, and notes the outcome on the item. A
REQUEST CHANGES says `veto UNKNOWN until posted` on the item, because on Forgejo
the comment is the veto. The body is the same as before:
`APPROVE|REQUEST CHANGES at head <sha>`, the findings, then `Independent review by
st.`. Its login must be one the verdict readers count as inside the repository.
The job token then needs only read access to issues. On Forgejo, issue write also
allows adding and removing labels, so a job holding it could take a hold label
off a pull request. The reference is resolved only in the controller and is never
put in a job's environment, files or argv. `env:` references are refused,
because jobs inherit the controller's environment, and so is the same reference
as `forge_token_ref`. A sent request that is not acknowledged is recorded as
`acknowledgement UNKNOWN` and is never sent again. A credential that cannot be
read sends nothing and leaves the comment queued. A post that a stopped pass
left half done is reported `acknowledgement UNKNOWN` on the item after 15
minutes and is never sent again; that note reaches the item even when the
credential cannot be read. The controller posts a queued entry only for a review
job on Forgejo with an `approve` or `request-changes` verdict, because the job's
user can write its own record; any other entry is marked `refused`, reported
once and never posted.

The comment goes only to the pull request the review was launched on. The launch
writes that repository, PR number and head to
`ephemeral/review-targets/<job>.json`, and no step of a job's normal run writes
there. An entry is `refused` when the record names another repository or PR, when
the verdict is for another head, or when no whole target was bound, which
includes every review launched before this file existed. A malformed entry is
marked once, `refused` or, when it may already have been sent, `acknowledgement
UNKNOWN`, and the other entries are still posted. When the record changes while
its comment is being built, nothing is sent: the entry stays queued, the pass
reports it, and the next pass posts it from the current record. A review whose
target cannot be written is refused at launch and frees its slot.

The target file is protected by its place and mode, not by a signature. A
finished record whose comment is still queued stays out of the ledger archive,
and each archive pass names it. On a host where jobs run as the controller's own
user, the job can still read the credential's file or secret command, and can
still change the target file, a queued launch ticket or another review's record:
there this stops mistakes, not a job that looks for it. Only a separate user for
the jobs closes that.

`[ephemeral] task_publish_first` defaults to `true`. Task jobs push their own
branch after their first committed focused validation passes, preserve unfinished
source as that pushed branch at every ending, and resume the most recent pushed
branch or published PR for the same item and repository. Unfinished work never
opens a pull request; the PR opens when the job reports done. Set it to `false` to disable these automatic checkpoints and resume
selection. Publication refusals retain their gates and local work is kept.

`[ephemeral] receipt_title_kept` defaults to `false`. When it is `true`, a job's
`--publish` on an existing PR writes the boolean `title_kept` in its publication
receipt (see [ephemeral agents](ephemeral-agents.md)). A supervisor that cannot
read the field refuses the whole receipt, and a version that does not know this
key refuses the configuration file, so enable it in this order:

1. Install a version that reads the field on every host that uses this root.
2. Restart every long-lived `st` process that started on the older version.
3. Set `receipt_title_kept = true`.

To go back to an older version, reverse the order. Remove the key, wait until
the jobs that published while it was set have ended, and then downgrade.

For a verified GitHub DONE publication on a task branch, the controller writes
`<root>/ephemeral/<branch-job>.binding-v1.json` beside the job records. The
directory is owner-only (0700) and new records and bindings use 0600. Repairs
keep the original branch owner's item, even when the repair has a different
item. The controller refuses unsafe records, including group-writable legacy
files. It does not backfill historical bindings.

Set `[ephemeral] board_binding = true` to share verified final GitHub
publications with merge workers on other hosts. This defaults to `false`.
The publisher's closed result child gets two lines in its otherwise empty
notes, a search key such as `binding-v1 github:owner/repo#245;` followed by
the same document as the local file in compact JSON. A bound haul uses one
existing result child of its first completed item. The controller checks the creator and
revision before updating notes. Failed writes appear in `st agent spawn --list`
and retry on the normal tick. Turning the switch off also stops pending retries.
Existing different notes are never replaced. After an interrupted checkpoint,
the controller recovers the pending document only if the local file still
matches it. If sharing was off when the first completed haul member reported,
the controller records the missing receipt and skips sharing for that haul.

To link additional items, set a private controller table before the DONE report.
Each quoted key combines the repository and original item. The ordered list
may contain up to four other distinct item IDs. The setting applies to every
matching publication until removed. Keep it in controller configuration and
keep these IDs out of public PR text.

```toml
[ephemeral.publication_items]
"owner/repo:demo-one" = ["demo-two.3"]
```

`[ephemeral] recruit` defaults to `false`. Chaski's ready-work condition is
the ready-item recruiter: its tickets launch whatever this key says. Set
`recruit = true` to also let the pool drain fill its own
free slots from ranked ready work: a job ending, a slot releasing, a queue drain
that ends with room, or `st agent spawn --recruit` queues one `task` ticket per
free slot, and the normal drain launches them. Picks follow directive-linked
work, then `[fleet] focus_epics`, then lanes Now, Next, unlaned and Later, in
rank order within each. Held, blocked, parked, decision-gated and assigned items,
items a job or ticket already holds, items with an open PR whose head names them,
and items with no single `repo:owner/name` label are skipped. Claude takes the
work while its governor admits; Codex takes P0 and P1 work when Claude is
refused. Left on by default, the drain was a second recruiter beside Chaski and
launched jobs no Chaski condition had fired for.

When a ranked read fails, pool status shows `candidates UNKNOWN` with a
category from the last read. A Seeds proof budget refusal shows `proof_budget`,
an incomplete answer shows `partial`, invalid data shows `malformed`, and other
read failures show `unavailable`. The pool stores only the category in
`recruit.json`, queues nothing and waits for the next trigger.

Set `ready_hauls = true` in `[ephemeral.pool]` to accept grouped Chaski
ready-work events for existing Seeds hauls. The default is false. This requires
`sd ready --hauls --json`, attended writable tasks and publish-first enabled.
The ranked pool and ordinary events use the same grouped view to avoid taking
members individually. Only a grouped event can recruit a haul. One ticket
reserves its members using the first member’s priority and the planned harness
and context window. Launch checks the current group again before starting.
Turning the option off prevents queued grouped events from starting. Running
hauls retain their usual handoff and yield rules.

`[ephemeral] review_handoff` defaults to `false`. When it is `true`, a task job that
finishes with a held draft pull request queues one independent review of that exact
head. Draft and hold stay until a person lifts them. It does not pick up drafts
published before the switch. Install a version that knows the key on every host that
reads the file first: an older one refuses a file with an unknown key. Before going
back to an older version, remove the key and cancel the tickets it queued. See
[A finished held draft asks for its own review](ephemeral-agents.md#a-finished-held-draft-asks-for-its-own-review).

With `[ephemeral]` recruiting enabled (`recruit = true`), set
`require_ready_label = "sprint-ready"` in `[ephemeral.pool]` to limit ranked
refill to explicit tasks carrying that exact, case-sensitive label. The value
must be a nonempty string without surrounding whitespace. Invalid values
prevent configuration loading. Any prior job for the same item ID, including
an archived failure or a completed read-only probe, prevents automatic
refill for that ID even after edits. A running haul applies the same rules
when deciding whether to yield to ranked work. If the archive changes during
ranking, refill waits for the next trigger. The drain checks the label again
before it launches a ranked pick. If the label is gone, the ticket is dropped,
that item is not picked again for 24 hours, and the next drain that starts
ranks the ready work afresh. Omit the key for the usual ranking
and retry rules. This option leaves Chaski events and manual launches unchanged
and does not turn on recruitment by itself.

In `[ephemeral.pool]`, `recruit_max_priority` accepts an integer from 0 to 4.
Set it to 0 for P0 recruits only or 1 for P0 and P1. Omit it for no ceiling.
The same table accepts `reserve`, a nonnegative number of slots withheld from
automatic task recruitment for reviews (default 0). At or above the effective
pool size it stops new automatic task recruitment.
Explicit launches and existing tickets are unaffected. See
[Ephemeral agents](ephemeral-agents.md#the-pool-recruits-from-ready-work).

An optional `[ephemeral.pool.ready_capacity]` table enables slot-release checks
for new single-task ready-work events. Omit the table to keep this off. Only
configure it after authorizing the installed read-only producer and its active
board configuration. All fields are required.

| Field | Value |
| --- | --- |
| `authorized` | Boolean true after operational approval |
| `executable`, `config` | Absolute paths to the trusted producer and its active configuration |
| `graph` | Exact producer board graph |
| `policy` | Approved effective configuration hash, 64 lowercase hexadecimal characters |
| `since` | Quoted UTC activation time, for example `"2030-01-01T00:00:00Z"` |
| `rest_limit`, `rest_reserve` | Nonnegative integers for the release drain's GitHub REST budget and core reserve |

The release limit must not exceed the event drain's GitHub REST limit, and
the reserve must be at least as high, when the event drain specifies them.
The pin identifies settings. Verify the executable separately. Changing the
binding leaves existing waits inactive. No event can select the executable,
configuration, board or pin.


`ephemeral.release_bots` (the `release_bots` key in `[ephemeral]`) defaults to
`["github-actions[bot]", "release-please[bot]", "release-plz[bot]"]`. It accepts
at most 16 entries, each matching the full pattern `[\w-]+\[bot\]` (a literal
`[bot]` suffix). A non-list, more than 16 entries, or a nonmatching entry refuses
configuration. An empty list disables the release-author exception. These
identities still require the same-repository release branch and version-only
content checks described in [Ephemeral agents](ephemeral-agents.md).


### Public publication text policy

Before publishing to a proven public GitHub or Forgejo target, job-authored PR titles, bodies and
branch commit messages and added hunks are checked from the unique merge base.
First-parent traversal excludes merge commits and imported history; inherited
content is not scanned. Git's binary file summaries are skipped; binary assets
are not forced through text decoding. An unreadable delta refuses with
`delta-unreadable`. Repairs to existing PRs check new commits
and report pre-existing title/body hits as `WARNING` entries in the publication
record, with class and field only. Existing metadata is not rewritten. Target visibility is read live; unreadable visibility
refuses publication before a first branch push or PR mutation. A repository read returning HTTP 401, 403 or 404 reports
the publication credential's forge and HTTP status. A 404 alone cannot
distinguish a missing repository from one hidden from that credential.
A mismatched forge client refuses before the repository read. Forgejo visibility
requires matching repository identity and explicit private/internal booleans;
conflicting visibility refuses. A Forgejo repository is internal unless
`publication.public_forgejo_repos` names it: a forge on a LAN host reports
`private = false` for repositories only the estate can reach, so that flag
alone does not prove world visibility. GitHub visibility is read as reported.
Private and internal repositories skip every configured denylist class, whatever
its name, because those classes name estate-internal detail, and they skip the
bare tracker-item proof and the opaque digest check: an operational digest is
private detail only when the world can read it. Generic private-key and token
checks still apply on every target. Public repositories enforce every class.

For a release checksum that needs repository-specific verification, the
owning project must independently verify the artifacts against authenticated
release evidence and review how the source uses each checksum. An operator
can then record that review in an external deployment's `shantytown.toml`.
Set `SHANTY_ROOT` to the absolute deployment directory outside the checkout.
A policy discovered by walking up the candidate tree cannot grant an exception.

Each `[[publication.release_pins]]` table names one exact `forge`, `repo`
(owner/name) and `path` (repository relative). Set `file_sha256` to the
SHA-256 of the complete reviewed UTF-8 file with LF endings and `checksums`
to a nonempty array of verified SHA-256 values, each appearing exactly once.
Use lowercase hexadecimal. The guard checks staged and committed contents
against the reviewed policy. A merge is checked against each parent. For
configured paths the guard also checks newly reachable side commits, even
when a later commit restores the file. History already published on the
destination or verified upstream base is excluded. The guard scans the complete
reviewed file even when Git marks it binary and omits the patch. Any change
to that file requires fresh review. At that destination
and path these proofs replace generic release heuristics. Other destinations
retain the usual checks. Configured denylist patterns still apply.

Added hunks admit 64-hex release checksums in `sha256`, `checksum` or
`*_sha256` fields when an `artifact`, `file`, `url`, `tag`, `ref` or `version`
field (or a release URL) occurs on the same or immediately adjacent line in
that hunk. In the source types listed below, a `file` field is no such evidence:
it counts only for a `sha256` field that the published tree proves. Fields ending
in `_sha256`, `_sha` or `_digest` need no nearby artifact evidence, unless the field name contains `token`, `secret`, `key`,
`password`, `credential` or `auth`. Content-addressed IRIs also admit a digest
immediately after `-`, `:` or `/`: angle-bracketed IRIs with a scheme, URNs
and HTTP(S) URLs must contain no whitespace. Bare digests and credential
fields remain refused. This exception applies only to the built-in digest class;
configured denylist patterns and PR metadata checks remain enforced.

Configure deployment-specific names in `.shanty/shantytown.toml`:

```toml
[publication]
# Optional: prove bare mixed letter/digit four-character tokens with exact tracker reads.
item_prefix = "example-"
# Optional: Forgejo repositories (owner/name) that are world-public.
public_forgejo_repos = ["example/project"]

[publication.denylist]
item-id = '\bexample-[a-z0-9]+(?:\.[a-z0-9]+)*\b'
internal-host = '\b[a-z0-9.-]+\.example\.test\b'
internal-path = '/example/private(?:/|\b)'
```

The denylist maps class names (lowercase letters, digits and hyphens, starting
with a letter) to Python regular expressions. Patterns are case sensitive unless
they include `(?i)`. Configure child identifier shapes as needed. An optional
`item_prefix` enables exact tracker proof for bare four-character candidates;
unreadable proof refuses publication and lookups are cached per attempt. On a
native Seeds board one presence query per 64 candidates settles every absent
candidate of a scan or commit range; a present candidate still takes the exact
read, and a failed presence query leaves every candidate to its exact read.
Hyphenated words and paths such as `fixtures/named-sprites.pxl` are not bare
item candidates. Full identifiers are matched by configured prefix patterns.

Without a denylist or item prefix, only the built-in generic 64-hex digest check
runs. Short commit SHAs remain allowed. Deployment names have no built-in defaults.
In added `.github/workflows/*.yml` and `*.yaml` content, a 64-hex value assigned
to a variable containing `SHA256`, or passed by `echo` to `sha256sum -c` or
`--check`, is treated as a public checksum. Other digests, including ones in
comments or PR metadata, still refuse. Configured denylist patterns still apply
to checksum lines. In added source content, standalone `--sha256 HEX` lines
(optionally ending in a continuation backslash) and
`printf '%s  %s\n' HEX "path" | sha256sum --check` (optionally with `--status`)
also admit the checksum. A standalone Rust `assert_eq!` comparing
`format!("{:x}", Sha256::digest(...))` with an expected checksum string admits
that literal when the complete assertion is in the same added hunk. A change
to only a quoted checksum line (optionally followed by a comma) is also admitted
when its exact position in the committed post-image is the expected argument
of that complete assertion. Unreadable post-images grant no exception. These
exceptions do not apply to commit messages or PR metadata; other assignments,
prose, comments and configured denylist matches still refuse.
The `sha256` value of an object that also names its `file` is admitted, whether
both lines are new or only the checksum changed, when the published tree proves
the pair: the index for a commit in
progress, and each commit's own tree for a range, never the working directory.
This covers `.js`, `.mjs`, `.cjs`, `.ts`, `.mts`, `.cts` and `.json` sources. The
object must have exactly one `file` and one `sha256` field, both plain string
literals, with no spread, computed or escaped key, and no enclosing object may
name either field. `file` is a plain relative path without `.` or `..` parts. It
is read in two places and no other: from the repository root, then from the folder
of the source file, as a vendored manifest counts. One of the two must be a regular
file of at most 1 MiB of UTF-8 text with LF endings whose exact bytes have that
SHA-256. A link, a missing or untracked file, another checksum, an unreadable tree
or source that cannot be read without doubt grants no exception. Only that one
digest position is admitted; every other finding on the line still refuses. A
merge in progress is judged by its merged index, and a renamed file by its new
path. In a range a later commit cannot prove an earlier one: change the fixture in
the same commit as its checksum, or before it.
This proof has limits. In these source types a checksum beside an `artifact`, `url`,
`tag`, `ref` or `version` field or a release URL, and a field ending in `_sha256`,
`_sha` or `_digest`, is still admitted without a check of any bytes, also when a
`file` field stands beside it: those can name things outside the repository, where
nothing can be proved. In every other file type a `file` field is still evidence
with any text in it. Review such values by hand.
Added lines in a file under a directory named `tests` (at any depth, such as
`tests/vectors.json` or `crates/core/tests/vectors.rs`) may carry 64-hex values,
so shared SHA-256 test vectors can publish. The same value in any other file, a
commit message or PR metadata still refuses, and credential, private-key and
configured denylist classes still apply under `tests`.
In an added file named `Cargo.lock` (in any directory), a line that is exactly
`checksum = "<64 lowercase hex>"` is admitted, so dependency changes can publish.
Any other line shape in `Cargo.lock`, the same line in any other file, a commit
message or PR metadata still refuses, and credential, private-key and configured
denylist classes still apply to `Cargo.lock`.
Added `docs/compatibility/legacy-name-contracts.json` entries can carry reproducible
SHA-256 line hashes. The committed document must have exactly `version: 1` and
`files`, whose relative paths contain `reason` and `lines` hash/count mappings.
Each hash and positive occurrence count is recomputed from that commit's source
lines. Duplicate keys, invalid schemas, missing source or mismatched counts grant
no exception. Only hash keys on standalone inventory entry lines are exempt;
other token classes and configured patterns still apply. Imported history and
previously refused jobs are not replayed.

Invalid or unreadable policy refuses publication. Refusals report token
classes and line/column positions without echoing matched values. Configured
classes appear with a `configured-` prefix; they cannot replace the digest check.


### Crew credential references and isolated launch environment

Each server entry in `provision/crew-credentials.json` may set `credential_ref`
to `secret:EXAMPLE_TOKEN` or `file:/example/token`. The existing
`token_sha256` pin is checked against the resolved token before materialization.
Secret references use `[env] SHANTY_SECRET_COMMAND` as described above; without
that command, resolution reports that `SHANTY_SECRET_COMMAND` is not configured.
Any login or token exchange belongs in the deployment's resolver command.
Resolver output is captured, and failed reads retain the existing shared fallback.

For one release, entries without `credential_ref` resolve their existing `key`
as `secret:KEY`, emitting one deprecation line naming `credential_ref` per read.
Migration: deployments using the former secret-manager bootstrap must move its login
and retrieval into their configured secret command; the home dotfile is no longer
read by the launcher.

```toml
[launch]
forbidden_env_prefixes = ["SUDO_", "SSH_", "QUIPU_", "SEEDS_", "AWS_"]
```

This list replaces the default prefixes shown above. Add deployment-specific
prefixes here. Isolated launches still apply their positive environment allowlist
after filtering prefixes; configuring an empty list does not forward extra variables.

`[fleet] focus_epics = ["project-one", "project-two"]` selects the epic focus
set for the administrator ranking digest and ready-P0 stop nudge. An empty or
omitted array selects open epics in the board's `now` and `next` lanes. Membership
follows parent links, including nested children; IDs are never inferred from names.
The digest shows open/closed child counts, the subset explicitly labelled
`critical-path` (configurable as `[fleet] critical_path_label`), and elapsed whole days since each epic's creation (UNKNOWN when
unreadable). Closed, blocked and deferred children are included by the bounded
native ranking projection; exceeding its budget remains UNKNOWN.
When no children carry the marker, the critical path is reported as
`not marked (UNKNOWN)` rather than zero. Mark direct or nested children using the
tracker's native label operation; prose comments do not define the critical path.
`hooked` work and `next` items outside every focus epic are counted as OFF-FOCUS,
except P0 incidents, directive-linked P0 items, and ops upkeep (the `ops` lane or
`[fleet] ops_lane_label`, default `lane:ops`). Outside-focus `in_progress` items
are instead counted as `in progress, finishing`, so finishing existing work does
not look like a new focus violation. Each category shows a total and owner counts
sorted by descending count, with up to five example IDs per owner. The focus section
shows at most ten focus epics and ten owners per category (35 lines maximum),
with omitted counts disclosed; totals include omitted owners. These are advisory
observations of current board state, not a historical dispatch audit or an admission
gate. Ready P0 items within focus precede other P0 items in the stop nudge while
retaining their existing order within each group.

`ST_EPH_WORKSPACE_KEEPER` sets the responsible keeper label on private
workspace preservation metrics (default: `administrator`). See lifecycle cleanup.

CI-red inbox notices are opt-in: set `[env] SHANTY_CI_RED_NOTIFY = "true"`.
After discovery and head selection, the PR-event drain processes CI-red events
first. It sends a notice as soon as each new red event has an admission outcome,
including a hold, refusal or cap. Discovery and that event's own launch can still
delay delivery. The durable inbox uses the same backend as `st inbox -d`.
The recipient is the item's crew assignee (an ephemeral assignee resolves to its
job's `reports_to`), then the crew or ephemeral owner of the PR head branch.
`[env] SHANTY_CI_RED_FALLBACKS` may contain a JSON object mapping repository
slugs to configured leads, for example `'{"example/project":"lead"}'`.
Without a proven recipient the event ledger records `owner UNKNOWN`.

The first successful notice covers both triage and task events for the same
PR head on the same forge. A new head can trigger another notice. Each notice
is keyed by event ID. A failed delivery is recorded and
retried once on the next drain. Notices include up to five failing check names,
the spawn outcome and a short event identifier. If admission succeeded but no job
record matches the event ID yet, the notice says `admitted (name UNKNOWN)`.
An unavailable status read says
`checks UNKNOWN`; an unproved or superseded PR head suppresses delivery. Disable
`SHANTY_CI_RED_NOTIFY` to roll back; inbox receipts and the event ledger remain.

To check notice latency from recorded evidence, offline, run
`python -m shantytown.ci_red_acceptance --probes probes.json --ledger <pr-event ledger>
--checks checks.jsonl --receipts receipts.jsonl`. The probes file lists the expected red
heads (`forge`, `repo`, `pr`, `head`, `item`). Check rows carry `forge`, `repo`, `head`,
`name`, `required`, `conclusion` and a timezone `completed_at`. Receipt rows carry the
inbox `key`, `recipient` and a timezone `received_at`. Each probe is measured from the
latest failing required-check completion on its head to the inbox receipt keyed
`ci-red:<event_id>` of the one `notify-sent` row for that head. Observation-based
latency is reported beside it, but it does not decide the result. Superseded or
duplicate rows never stand in for a delivery. A missing record makes a probe UNKNOWN,
and more than one notice or receipt for a head makes it FAIL. The verdict is PASS only
when every probe passes within 120 seconds (`--limit`) and at least 7 probes are listed
(`--required`). Exit codes: 0 PASS, 1 FAIL, 2 UNKNOWN. The check makes no forge or inbox
reads, so it cannot show that the live path meets the target.

### Ephemeral mini proposals

`[ephemeral.mini]` defaults to disabled. Its `enabled` boolean is the enrollment
switch. When enabled, `owner` names the protected Quipu owner-map key,
`directory` names that owner's absolute mini directory, `writable` is a nonempty
list of exact graph IRIs and `references` is an optional disjoint list of
same-owner reference graph IRIs. `merge` accepts `"atomic"` (the default bound
mini lifecycle) or `"held"` (standalone UNBOUND proposals, with empty references).
For Seeds proposal writes in held mode, include both the board graph and its
`#seeds-provenance` graph in `writable`. Seeds refuses a create if the
provenance graph is missing.
Held mode verifies and retains the final local head without merging or retiring;
a verified hold does not change the job verdict. Duplicate members and unsupported settings
refuse configuration. See [per-agent minis](per-agent-minis.md#default-off-controller-adapter)
for custody, receipt verification and rollout gates. Isolated UID jobs refuse
mini enrollment until protected projection is available.

### Repository hygiene

```toml
[hygiene]
roots = ["/srv/projects"]
forgejo_hosts = ["forge.example.org"]
exemptions = ["/srv/projects/scratch", "/srv/projects/*/generated/*"]
```

`st hygiene` uses these roots plus agent workspaces unless explicit paths are
provided. Paths in `roots` expand `~`; use absolute paths for predictable timer
invocations. `forgejo_hosts` lists trusted Forgejo hostnames, without scheme or
port; GitHub-only remotes do not meet the policy. No host is guessed from a URL's
name. With remotes present and no configured hosts, classification is UNKNOWN.
Exemptions are globs against absolute paths; they are not read from dotfiles.

### Shared checkout roots

```toml
[checkouts]
roots = ["~/src", "/srv/checkouts"]
```

A bare repository name (`--repo owner/name` on a queued or recruited job,
`st repo worktree name`) resolves to a shared checkout under these directories,
searched in order. In each root, `<name>` wins when it carries its own `.git`
marker, then `<name>-src`; the first root that has either is used. A name found in
no root resolves to the first root's `<name>`, which then refuses as "resolved no
local checkout" unless `--checkout` names one. Each root must be absolute (`~` is
expanded); a relative root is refused because a bare name never resolves against
the current directory. Job worktrees are cut beside the checkout, so the cleanup
sweeps also scan these roots.

Absent or empty, the only root is `$GT_ROOT` (default `~/gt`), as before. The
list replaces that default rather than adding to it: list `$GT_ROOT`'s directory
too if some checkouts stay there.

### Local checks (`[[doctor.local_checks]]`)

A host's own small scheduled jobs (a nightly publish, a backup) often report a
failed or stale run only through a status command that exits non-zero, and
nothing runs that command by itself. Declare each such command here, and `st ops
doctor` and `st anchor` run it and show it when it fails:

```toml
[[doctor.local_checks]]
name    = "nightly-publish"                         # shown in every row
command = ["/usr/local/bin/publish-status", "--quiet"]
timeout = 10                                        # seconds; default 10, at most 60
hint    = "read the publish log"                    # optional, shown beside a failure
```

A check passes when its command exits 0. A non-zero exit, a timeout, a command
that is not found or cannot be run is a failing check. `st ops doctor` (a full
run, no tool named) prints a `LOCAL CHECKS` section with one row per failing
check (its name, the exit status and the first line of its output) and one
`N of M passing` count line, and exits 1 when a check fails. `st anchor` prints
one `LOCAL CHECK FAILING: <name>: ...` line per failing check and nothing when
all pass. The anchor caches nothing, so it runs the checks itself within a
shared budget of 3 seconds; a check that the budget cuts short is shown as
`LOCAL CHECK UNKNOWN`, never as passing.

**Security.** The command comes only from this root's own `shantytown.toml`. It
runs as the same user as `st`, as an argument list and never through a shell,
with stdin closed; a timeout kills its whole process group. Its output is
treated as untrusted text: control and format characters are removed and the
shown line is capped at 120 characters. Do not declare a command you would not
run by hand on this host.

`name` (1-64 letters, digits, `.`, `_` or `-`, unique) and `command` (a
nonempty list of strings; a single string is refused because it would mean a
shell line) are required. An unknown key, a malformed row or a `timeout` outside
(0, 60] is refused at config load like any other table. With no table, nothing
runs and the doctor and the anchor print exactly what they printed before.

## Velocity census (`[velocity]`)

Off unless `census` is set. On the fleet owner host, every tend pass reads one
cutoff covering ordinary ephemeral slot holders and capacity, ready P0/P1 counts, each lead's continuous idle-with-ready seconds, merged
PRs over 169 hours and PR comments and reviews over six hours for every listed
repository, and the stale-ready counts. It writes them as one JSON file and
hands that file to `writer`. A blind governor, a truncated forge page or any
failed read writes `complete: false` instead, so the consumer drops the sample
rather than alerting on a number nobody could read. A harness whose cap is 0
has no capacity to govern, so it needs no governor reading. The idle clock only
advances on complete passes.

Sum `live_eph` and `allowed` across `lanes` for utilization. When the host
or a shared governor limits the total below the sum of the harness allowances,
one `shared` row replaces the harness rows. P0 jobs take reserved slots first
at both host and harness level. They consume governor room alongside persistent
agents and reduce ordinary capacity when they exceed a reservation. A pause or
drain sets capacity to zero without hiding live ordinary jobs.

The optional `repos[repo].work` and `lead_work[lead]` records share the census
timestamp. A missing record leaves the original rate or idle signal in force.
The pass reads the open GitHub inventory in one GraphQL request per repository
(up to 50 PRs, 50 labels, 50 latest reviews and 100 check contexts per PR).
Green or approved changes need a clean merge state. Each required check
listed by branch protection must have one successful result on the head
from the specified app, if any. A blocked merge or missing required result
leaves eligibility unknown.
Pending checks add one repository-wide read for the nearest-rank p95 duration
of successful pull request workflows created in the last seven days, including
queue time. More than 100 runs or any incomplete inventory leaves that
repository unknown. A timed-out base GitHub read can retry once across the
whole pass within the original 90 seconds.

A locked or archived GitHub repository, or an archived Forgejo repository
or one with pull requests disabled, reports a frozen queue. The counted
Forgejo pull listing proves holds and drafts, including the extra hold
label configured for that repository in `[ephemeral.forge_hold_labels]`. Other Forgejo changes leave
the record unknown because the listing lacks head checks and reviews.
The private `velocity/work.json` keeps continuous clocks by repository, PR,
head and phase, and by lead and ready item. The first observation after
release starts a fresh wait. A change from queued to running preserves it.
Feed expiry uses the recorded deadline. An early clear records its actual
release time beside the hold.
After a gap of 15 minutes or more or an incomplete saved clock map, the
first observation seeds wait clocks while raw alerting continues. Queue
tickets must pass the job ledger reader. A symlink or unreadable ticket
leaves raw idle in force across leads. An unreadable or conditional
feed hold leaves raw idle in force. The producer reads the local job queue once and reuses live jobs and
ready rows without further tracker requests.

### Refill demand beside the raw ready counts

`ready_p0` and `ready_p1` count every ready item at that priority, whoever owns
it and whether or not the pool may take it. `refill_demand` applies the filters
of [ranked refill](ephemeral-agents.md#the-pool-recruits-from-ready-work) to the
same ready rows. It changes neither count, and nothing dispatches from it.

```json
"refill_demand": {
  "complete": true, "timestamp": 1800000000,
  "recruit": true, "label_required": true,
  "room": {"total": 2, "ordinary": 0},
  "p0": {"eligible": 1, "attempted": 1, "ineligible": 3, "unknown": 0,
         "reasons": {"attempted": 1, "ineligible": 2, "open-pr": 1}},
  "p1": {"eligible": 0, "attempted": 0, "ineligible": 4, "unknown": 0,
         "reasons": {"ineligible": 4}}
}
```

Each distinct item is counted once, at its own priority:

| Field | Meaning |
| --- | --- |
| `eligible` | no recruiter filter refuses the item; `null` when `unknown` is above zero |
| `eligible_at_least` | present only beside a `null`, when some items were proven eligible |
| `attempted` | `require_ready_label` is set, the item passes it, and an earlier job named the item |
| `ineligible` | a filter gave a definite no; `reasons` says which |
| `unknown` | the inputs could not settle the item |
| `reasons` | the first matching reason per item, with the names pool status uses |

The reason `ineligible` means the label rule: no `task` type or no required
label. The field `ineligible` holds every definite refusal, so read the reason
to find missing sprint labels. `recruit` says whether ranked refill is switched
on. `room` is the recruiter's free slots after the queue, the review reserve
and the P0 reserve. P1 needs `ordinary` room. Room never changes the demand.

**Unknown is never zero.** `complete` is false when any P0 or P1 item is
unknown. A priority without unknown items still has an exact count. When a whole
input fails, the record holds only `complete: false`, the `timestamp` and a
`reason` from the fixed failure set. That covers an unreadable job record,
ticket or pool file, an archived job missing from its index, and an extra ready
store that could not be read. The raw counts are published as before. A partial
census, or one from an older release, has no `refill_demand` at all.

**Coverage.** The record adds no tracker or forge request. It reads the local
job ledger, its archive and the queue, and reuses the open pull requests the
pass already listed. Its limits are:

- An item in a repository outside `[velocity] repos` is `pr-unknown`. So is one
  whose repository had no complete listing in this pass: more than 50 open pull
  requests on GitHub, a Forgejo listing that stopped before its last page, or a
  frozen repository.
- The forge comes from `forge_by_repo` or else from `[velocity] repos`. The
  recruiter reads the checkout's origin instead.
- With `ready_hauls` on, an item that passes every filter is `haul-unknown`,
  because only the grouped listing shows which items a haul has bound.
- An item without a priority is in neither level, as in the raw counts.
- Governor admission, harness caps, disk space, jobs on peer hosts and the checks
  at launch are not applied. An eligible item can still be refused there.
- It describes ranked refill only. Ready-work events and manual launches do not
  use the label or the one-attempt rule.
- It describes one moment. An item can be eligible in one pass and launched
  before the next.

For an alert on unused slots, keep the raw backlog visible and add this record
as the explanation. Only a number in `eligible` is evidence:

| Reading, with the raw count above zero | Meaning |
| --- | --- |
| `eligible` is 0, mostly the reason `ineligible` | sprint supply is missing: ready work lacks the label |
| `eligible` is 0, mostly `attempted` | the labelled work has had its automatic attempt and needs a person |
| `eligible` stays above 0 with `recruit` on and room for that priority | eligible demand is stuck |
| `eligible` is above 0 without room | the pool is full, paused or reserved |
| `eligible` is `null`, or the record is absent or failed | unknown: alert on the raw count as before |

A lead's idle clock restarts on an empty ready queue, a live ephemeral job, a
new ephemeral spawn, a crew dispatch, or a turn running in the lead's own pane.
A turn that waits for a deploy or another long command is a running turn. A
command that outlives its turn reports zero for up to one hour and does not
restart the clock, so a forgotten watcher cannot hide an idle lead. A pane that
is down or cannot be read is not proof of work, and the clock keeps running.
Each pass reads the pane once, so a turn that starts and ends between two passes
is not seen. A lead who works only in such short turns can still be reported idle.

A crew dispatch is an `st go` whose
receipt in `dispatch-receipts/` reached `assigned`, with that lead as sender and
somebody else as recipient. It counts from the time the receipt was created, so
a replay or a late reconciliation does not move it. Messages, dry runs,
unverified sends, uncertain claims and sending an item again to its last
recipient do not count. Crew dispatches do not change the lane utilization rows.

A readable, empty receipt directory means nothing was dispatched. A missing
directory, a failed scan or an unreadable receipt makes the census incomplete.
An assigned receipt must record an observed submission and an assignment
proof naming that receipt with a newer integer revision. Invalid proof also
makes the census incomplete. The directory appears with
the first `st go` on a `files` or `seeds` board; other backends write no
receipts, so their census stays incomplete. Two kinds of handoff leave no
receipt here and are not counted: an assignee set without `st go`, and a
dispatch relayed to another host, whose receipt stays on that host.

Each repository names its source host, and is read only from there:

```toml
[velocity]
census = "/run/st/crew-velocity.json"
repos = ["github.com/owner/app", "git.example/owner/app", "git.example/owner/quiet"]
```

`github.com` is read through `gh`, pinned to that host. Any other host must be
the one in `SHANTY_FORGE_URL` or a `SHANTY_FORGE_HOST_ALIASES` entry, and is
read as Forgejo with the deployment's forge credential (the `jobs` delivery of
`SHANTY_FORGE_TOKEN_FILE` when declared, else the process environment). Every
response must name the same host and repository back. No provider answers for
another. A bare `owner/name`, an unknown host, a renamed repository or one
declared twice makes the census incomplete.

Each census row carries `forge` and `host`. Rows are keyed `owner/name`. When
two forges hold the same `owner/name`, both rows are keyed `host/owner.name`
instead, which fits the one-slash name the consumer accepts. Adding a namesake
therefore renames the existing series.

PR comments include conversation comments, review submissions and inline
review comments. Listings are read to their last page; a failed, malformed or
repeated page, or one past 60 pages, makes the census incomplete.

Forge and item reads share a 90-second budget per pass. With the writer's
30-second limit that fits between a 12-minute tend interval and the consumer's
15-minute expiry, leaving a minute for variation in the work before the census.
Spending the budget makes the census incomplete and marks no item unverified.

On a `br` or `seeds` board the pass asks the tracker for its ready items only,
in one exact read per store. It does not list in-progress items, because no
census field uses them. A ready-items read that the tracker refuses with
`reason=proof_budget` is read again after 5 seconds, at most twice, inside the
same budget. A third refusal, a refusal with no time left for the wait, and any
other error make the census incomplete.

A pass held by a busy launch admission still reads one velocity census, with
its own 90-second budget, after the held duty census has decided the pass's
result. Its reads start only after the launch was refused, so they cannot
delay or refuse a launch, and a failed or slow read never changes the pass's
exit status. It is read-only: it never sends the stale-ready close, whatever
`close_stale` says. A failure logs one line naming a fixed stage (`setup`,
`lanes`, `ready`, `leads`, `idle`, `repositories`, `stale`, `assembly`) and a
reason (`timeout`, `partial`, `unreadable`, `malformed`, `invalid`, `error`),
with no exception text. A urllib connect timeout counts as `timeout`.

A merge into `main` does not change, so each proven merge commit is kept in
`velocity/merged-prs.json` under the state root and read again after 7 to 13
days. Open, closed and unreadable PRs are read on every pass. Deleting the file
is safe: the next pass reads every linked PR again.

Seeds checks the full item’s child inventory against open-child counts in
the shared and ephemeral graphs, in batches of 25 exact parent IDs. A timeout,
partial response, 500-row cap, missing or shadowed parent, ambiguous child
status or other incomplete count leaves all candidates in that lookup unverified.
A count that disagrees with the full item read leaves that candidate unverified.

A stale-ready candidate is a ready item with a PR recorded by one of its jobs.
The PR is read from the forge the job recorded. An older record without one
requires an explicit `[ephemeral.forge_by_repo]` mapping. A missing mapping for
a legacy link or a conflict with the recorded forge leaves the item `unverified`.
Another job with the same repository and PR number cannot supply the forge.
A job that records no PR adds no link. A job that records a malformed PR number,
or a PR without its repository, leaves the item `unverified` even when another
job's PR merged.
Every linked PR must have merged into `main` with an exact merge commit.
A partial merge remains `unverified` and out of the merged count, as does an
item whose merged ref, whole scope or children are not proven. A design or
implementation PR alone cannot prove that pending decisions or operational acceptance are complete.
After reviewing the whole scope, record the exact item revision, all merged
refs (sorted by host/repository and PR number, separated by comma and space) and
sorted direct child IDs in the velocity table. For example,

```toml
[velocity.accepted_scope."work-1"]
revision = 7
proof = "github.com/owner/repo#5@0123456789abcdef0123456789abcdef01234567"
children = ["work-2"]
```

An acceptance written before refs named their host no longer matches and must
be reviewed again. Missing or mismatched acceptance leaves the item unverified and out of the
merged count. Live jobs prevent closure. The full item read supplies the
revision, blockers, comments and direct children. Missing, partial, malformed,
duplicate or oversized inventories (over 200 edges) are unknown. One item linked
by several edge types is a normal inventory; the same edge twice, or one item
with two statuses, is not. Open children,
post-merge acceptance labels, deferrals and blockers exclude an item.

Closure defaults off. With `close_stale = true`, shared Seeds receives one
`sd update` with `--status=closed`, `--if-revision`, `--if-closed-children`
and the merged refs in `--transition-comment`. Only a proven empty inventory
sends `[]`. The server must compare membership and closed status atomically
because child changes can leave the parent revision unchanged. Local stores
and older backends have no fallback. The checker records intent before sending,
then verifies the closed status, advanced revision, comment and child set.
A lost acknowledgement triggers read-back only. Refused or uncertain updates
stay unverified for manual review.


## Split Seeds reads

Leave both variables unset for the default single store. To read a board
through a composed Quipu endpoint, set both environment variables.

- `ST_SEEDS_READER_URL` must match the board's Quipu base URL.
- `ST_SEEDS_READER_TOKEN_FILE` names a file containing the dedicated named
  reader bearer. Use a protected transport and a credential restricted to reads.

Setting either variable enables split reads. A missing credential, mismatched
endpoint or incomplete reply fails the read. This does not configure CLI
credentials or writes. Board queries name their graphs, context and directive
queries select ROOT explicitly, and backlog rank sends the v2 query directly
to the composed endpoint. Split reads bypass the local projection, cache,
watermark and change feed. Multi-query owner projections repeat their queries
to detect changed results. This costs additional requests and does not provide
a pinned historical snapshot.

## Bundling crew notices

By default the usual stop events and live job wakes are unchanged. To opt in,
name the recipients in `shantytown.toml` and refresh their workspaces on launch.
Any role can opt in. Removing a name removes its hook on the next workspace refresh.

```toml
[notice_bundle]
agents = ["coordinator", "team_lead"]
minutes = 30
count = 10
```

Both thresholds are positive integers. Claude and Codex prompt hooks attach
pending notices to an existing turn. Otherwise the count threshold sends one
pane message, and the first non-dry-run job reap at or after the age threshold
does the same. A regular `st fleet tend` pass counts as a reap. With a pass every
12 minutes, delivery can run up to 12 minutes past the threshold (up to 42
minutes total at the default), assuming successful passes and an available
pane. Run the reaper regularly on each host. Stopped recipients route
to their supervisor. The existing remote stop relay remains in use across hosts.

Job records remain immediate. Routine results, lead stops and dropped starts
share a recipient queue. The first section, “Needs a decision”, includes change
requests and blocked or failed jobs. A passed deadline or a known empty due
date does not make a notice urgent.

Lead stops always wait without a tracker lookup, and repeated stops by the
same lead on the same item count once toward the threshold and appear on one
line with the count and latest stop time.

When the host administrator opts in, a successful queue drain can also
queue a routine refill request. It reports general and P0-only openings
after accounting for planned starts, harness limits and task limits. Even
a full pool requests work when two or fewer locally eligible tickets remain
for later starts. Delayed and expired tickets do not count. The estimate
does not check the tracker or authorize launches.

When fewer than three successors remain, the drain also queues a planning
request for the distinct local `[triage] recipient_role` holder if listed
in `[notice_bundle] agents`. Each recipient opts in independently. A missing,
retired, stopped or paused planner gets no request. If the planner's pane
is down, the request waits for that planner to avoid a second escalation
to the administrator. Three successors clear the planning request even
when a P0-only opening keeps the administrator's request active.

The drain never wakes a pane for this request. A turn or the usual bundle
dispatch delivers it. When the last job exits, its immediate inbox nudge
can claim the same idle notice. Only one path delivers that escalation per
low period. The inbox message stays unread, and an uncertain pane attempt
stays unconfirmed. A pending request updates in place. After delivery,
a low buffer can escalate once when general or P0-only capacity opens,
and again when no slots are used or planned and work can start. A P0-only
opening still requires P0 work. The alerts reset when all openings are
covered and at least three successors remain. Recovery also withdraws a
still-pending request and prevents a failed delivery from requeuing it.
If a warning fails to send during escalation, the next drain can still
request the earlier warning when the shortage recedes.
Overlapping drains trigger a fresh local check without waiting for each
other. A held or unreadable pool leaves the prior state alone.

Terminal startup failures also go directly to the administrator, even without
bundle configuration or a known priority. Each failed attempt leaves a durable
event before the first pane wake. The administrator receives one classified
incident per attempt. A confirmed duplicate task or review does not trigger
an incident. Quoted refusal text alone cannot suppress an alert. Item comments,
requester notices, lost-start lines and Stop reminders omit the original
diagnostic, which stays in the job or dropped ticket. Further failures within a minute join the
next turn or reaper batch. If staging fails, the job record or dropped ticket
retains the retry without sending the diagnostic to the administrator. Consuming the
event retires any pending wake. An unconfirmed wake is never typed again. A launch
handed back to the queue does not trigger an incident. Check
`st agent spawn --list` for current lost starts and replacement work before
requeueing. The incident records the failure even after recovery.

For P0, only recorded `done` and `approve` results that need no decision
join the routine bundle, even when due within two hours. This leaves deadline
alerts unchanged. Other P0 results and all P0 dropped starts bypass the wait,
including approvals with a refused lifecycle action or unproved landing.

For P1 through P4, deadlines in the next two hours bypass the wait.
At every priority, unreadable priority or deadline, missing records,
unproven authorship, review caps and first alerts bypass the wait.
A blocked job, failed job or lost start on P1 also bypasses it unless a live or
queued job covers the same target. Governance events and human questions retain
their usual path.
If a queue insert fails, the usual immediate path can deliver a notice twice
because suppressing it could lose the notice.

Inspect `notice-bundles.sqlite3` under the state root with
`SELECT * FROM counters` for cumulative recipient and kind counts. A mixed
wake counts once per represented kind. Count distinct sent pane batches in
`notices` for a combined total. Compare result IDs against the job ledger.
Result IDs distinguish recipients and outcomes even when a job name repeats.
A delivery interrupted after claim stays `UNKNOWN`. Each pane attempt carries
a unique notice marker. The prompt hook records the receiving session in
`pane_receipts` only when the destination and complete attributed prompt match
that attempt. It reads up to 65,536 characters plus one for overflow detection
and stores no prompt text. A matching receipt prevents a reminder across
restarts, including for P0 results, without changing the transport state.
Missing, oversized or partial evidence leaves recovery available.

After two minutes, an existing
turn for that recipient can show the full grouped entries from an unconfirmed
pane wake, even with no new notices. A confirmed turn retires that reminder.
No pane wake repeats those entries. For an interrupted turn, later bundles
list only the count, attempt time and items until confirmed. Check its destination and
attempt time against the pane transcript before intervening. A confirmed
non-send remains pending. The reaper warns once after twice the age threshold.
Remove the table to disable batching and reap to flush remaining notices.
