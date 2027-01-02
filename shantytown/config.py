"""config — shantytown's own TOML: WHO comes up, and when the admin may sleep.

    <root>/shantytown.toml    (optional; absent means the built-in defaults)

THE FILENAME IS `shantytown.toml`, NOT `shanty.toml`, for the same reason the
binary is `st` and not `shanty` (cli.py's docstring): `shanty` is the operator's tmux
command — a DIFFERENT program on the same operator's PATH and in the same
workspaces. `shanty.toml` in a repo root is a file that program has every right
to claim, and a config file two tools each believe they own is a config file that
gets edited for the wrong reader. Full name, no ambiguity.

WHY TOML. Deployment plumbing is env-shaped, but the rest is not:

  [env]             WHERE this deployment's plumbing lives — a tracker path, a
                    guard script, a server URL. Flat string values, every one of
                    which is also settable as an environment variable.
  other tables      WHAT the operator wants running, and how much of it. A mode
                    is a NAMED SET of crew plus a policy — nested, list-valued,
                    and edited by a human deciding how many tokens tonight costs.
                    That does not flatten into KEY=value without inventing a
                    syntax (SHANTY_MODE_LITE_CREW="administrator,lead"), and a
                    config syntax nobody can read is a config nobody audits.

tomllib is stdlib on 3.11+, which this package already requires — so the TOML
costs no dependency, and `dependencies = []` in pyproject stays true.

ONE READER, same discipline deployment.py is built on: every surface that needs a
mode, a roster or the hibernate policy calls in here. The comment in deployment.py
about three copies of a six-line resolver is the whole reason this module is not
just `tomllib.load` at each call site.

TWO LOADERS, because the two callers have opposite failure needs, and rounding
them to one answer is a bug in whichever direction you round:

  load()            RAISES ConfigError on malformed TOML or an unknown key. For
                    `st fleet start` — an operator ran a command that launches agents,
                    and silently starting the WRONG SET because a comma was
                    misplaced is worse than not starting. Refuse and say where.
  load_or_default() Never raises. For the STOP-HOOK path, which runs inside a
                    blocking hook in every agent's process: a config typo must
                    not wedge the fleet. It returns the defaults and hands back
                    the error string so the caller can be LOUD about running on
                    defaults — silence there is how a hibernate policy nobody
                    noticed was ignored becomes "the admin never sleeps".

The defaults are deliberately the CHEAP ones: mode `lite` (the administrator
alone) and hibernate `off`. A missing config file must never bring up nineteen
agents, and it must never put an agent to sleep that the operator did not ask to
sleep — the surprising direction of each knob is the one that costs money or
loses work, so the default is the other one.
"""
from __future__ import annotations

from . import publication_providers as providers
from .operator_policy import QUIPU_REPO, normalize_label
from .notice_bundle import Policy as NoticeBundle, parse as parse_notice_bundle
from .admin_wake_budget import Policy as AdminWakeBudget, parse as parse_admin_wake_budget

import math
import tomllib
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
import os

from .answer import Answer
from .hygiene import Policy as HygienePolicy, configuration as hygiene_configuration

from . import governor as governor_mod
from . import hostcpu as hostcpu_mod
from . import hostmem as hostmem_mod
from . import job_names
from . import quiet_detectors
from . import halt as halt_mod
from . import session_budget as session_budget_mod
from .governor import Policy as GovernorPolicy, GovernorError
from .hostcpu import Limits as HostCpuLimits
from .hostmem import Limits as HostMemLimits
from .session_budget import Limits as SessionLimits
from .protocols import Agent
from .capture_router import Policy as CapturePolicy
from .dream import Policy as DreamPolicy
from .cycle_advice import Policy as CycleAdvicePolicy

CONFIG_NAME = "shantytown.toml"

# A mode selects crew by ROLE or by NAME; `*` is every card. Roles are the tier's
# own words (tier.VALID_ROLES) so a mode never invents a vocabulary.
ALL = "*"
ROLE_SELECTORS = ("administrator", "lead", "worker")

# The built-in modes. `lite` is the token-conservation floor: the administrator
# and nobody else, because the admin is the one agent that can decide who else is
# needed. `heavy` is every card that is not retired.
BUILTIN_MODES: dict[str, list[str]] = {
    "lite": ["administrator"],
    "heavy": [ALL],
}
DEFAULT_MODE = "lite"

# hibernate — ONE boolean and one safety valve. It was four trigger values and a
# percentage; docs/stop-policy-spec.md 8.2 argues the collapse. Short version:
# once Rule Zero is rank 2 of one ordered decision, an idle THRESHOLD can never
# change an outcome — crew idle with work ready is already a block, and crew idle
# with nothing dispatchable is not a reason to wake.


class ConfigError(ValueError):
    """The config file exists and is wrong. Always names the file and the key —
    a config error that does not say WHERE is a config error you edit by guessing.
    """


class ConfigSourceError(ConfigError):
    """A selected graph bootstrap is invalid; never guess another tracker."""

    def __init__(self, message, local):
        super().__init__(message)
        self.local = local


@dataclass(frozen=True)
class Hibernate:
    """When may the administrator's stop hook decline to wake it up?

    THE THING BEING GATED, stated precisely, because "hibernate" invites a wrong
    picture: nothing is suspended and no process sleeps. The administrator's Stop
    hook currently DRAINS — it blocks at the end of every turn and re-injects
    whatever arrived, which is what keeps a coordinator awake (and billing) all
    night. Hibernating means that block is SKIPPED while the fleet has nothing
    for the coordinator to decide, so the admin's turn actually ends. It is woken
    the way it is already woken today: `st fleet tend`'s pushes, an `st inbox`, a
    dispatch. Hibernate removes a self-wake; it never removes a wake.

    WHY THE UNDELIVERED EVENTS ARE SAFE. Declining to drain does NOT consume
    anything: stop_event's deferral discipline already distinguishes "not
    delivered" from "delivered" and only marks the latter. A skipped drain leaves
    every event exactly where it was, so the next wake sees the full backlog. If
    that were not already true, this feature would be a work-loss bug.
    """
    enabled: bool = False
    # NOT a schedule to wake ON — a BOUND on how long a pending batch may sit
    # unread while nothing pushes. 0 disables it, which is legitimate: `st fleet tend`
    # pushes, and a push is a wake with a REASON, which beats a timer.
    #
    # There was an `idle_percent` here, and it is gone (spec 8.2): once Rule Zero
    # is rank 2 of one ordered decision, an idle THRESHOLD cannot change an
    # outcome. Crew idle with work ready is already a block; crew idle with
    # nothing dispatchable is not a reason to wake. No third state exists.
    max_quiet_minutes: int = 60


@dataclass(frozen=True)
class Ephemeral:
    """[ephemeral] — bounds on `st agent spawn --ephemeral` (aegis-c01c.2).

    Every number here is a SUPERVISION bound, not a tuning knob: Gas Town's
    polecats were retired partly because a spawned worker could outlive its
    job, spend without limit and fan out unseen. Defaults are deliberately
    small; `max_agents = 0` turns spawning off. docs/ephemeral-agents.md.
    """
    forge_by_repo: dict = field(default_factory=dict)
    forge_token_ref: str | None = None
    forgejo_token_ref: str | None = field(default=None, repr=False)
    # The controller's own Forgejo credential for a review job's verdict
    # comment. The job token may hold read:issue only, because write:issue
    # also opens the issue label routes and a job could take a hold off a PR.
    # Unset keeps the old behaviour: the job posts with its own token.
    forge_review_token_ref: str | None = None
    forge_hold_labels: dict = field(default_factory=dict, kw_only=True)
    max_agents: int = 2
    # True only when the file sets something in [ephemeral]. The defaults above
    # allow a spawn anywhere, so they cannot say whether a deployment runs a pool.
    declared: bool = field(default=False, kw_only=True)
    foreground_signal: str | None = field(default=None, kw_only=True)
    names: tuple = ()
    # `<word>-<6 hex>` for every kind of job. Off until every reader of job names,
    # also outside st, knows that shape. Off again is the way back.
    plain_names: bool = field(default=False, kw_only=True)
    legacy_job_wakes: bool = field(default=False, kw_only=True)
    paused_agents: tuple[str, ...] = field(default=(), kw_only=True)
    # An explicitly configured class-default value must still beat a pack default.
    declared_bounds: tuple = field(default=(), kw_only=True)
    lifetime_minutes: int = 60
    max_lifetime_minutes: int = field(default=360, kw_only=True)
    terminal_verifiers: dict = field(default_factory=dict, kw_only=True, repr=False)
    max_turns: int = 40
    max_context_k: int = 300
    max_context_k_override: dict[str, int] = field(default_factory=dict, kw_only=True)
    queue_jump_label: str | None = "critical-path"
    queue_jump_priority: int | None = 0
    merge_spacing_minutes: int = 10
    release_bots: tuple = ("github-actions[bot]", "release-please[bot]", "release-plz[bot]")
    # None = inherit the administrator card's `dangerous` posture.
    unattended: bool | None = None
    require_verified_identity: bool = False
    task_publish_first: bool = True
    # Off by default: a supervisor older than the reader refuses a receipt that
    # carries title_kept and records nothing at all for that publication.
    receipt_title_kept: bool = False
    board_binding: bool = False
    publication_items: dict = field(default_factory=dict)
    # The pool drain recruiting task jobs from ranked ready work when a slot
    # frees (shantytown/recruit.py). Off by default: on by default it was a
    # second recruiter beside Chaski's ready-work condition and launched jobs
    # nobody's condition had fired for. `recruit = true` opts back in.
    recruit: bool = False
    # A finished task job asking for the review of the held draft it published
    # (shantytown/review_handoff.py). Off by default: it spends budget by itself.
    review_handoff: bool = field(default=False, kw_only=True)
    ready_capacity: dict | None = field(default=None, kw_only=True)
    ready_hauls: bool = field(default=False, kw_only=True)
    require_ready_label: str | None = field(default=None, kw_only=True)
    recruit_max_priority: int | None = None
    recruit_reserve: int = 0
    mini: dict = field(default_factory=dict)
    unattended_uid_ready: bool = False
    # [ephemeral.apply]: whether apply jobs may run under the ordinary job
    # account, and the groups and tags no apply job may ever take, attended or
    # protected. Empty = attended off, nothing listed.
    apply: dict = field(default_factory=dict, kw_only=True)
    # Independent activation gate for the signed controller launch bridge.
    recruitment_launch_ready: bool = False
    review_enqueue_enabled: bool = False
    review_enqueue_command: tuple = ()
    review_enqueue_attended_uid: int | None = None
    review_enqueue_attended_dir: str = ""
    harness_by_job: dict = field(default_factory=dict)
    # aegis-jsp0: the model a job runs, {harness: model}. Spawn copies it onto
    # the job card, so the launch passes --model AND exports SHANTY_MODEL from
    # that one value (X-Quipu-Model). Keyed by harness so a claude slug never
    # reaches a codex job. No entry = no model: the harness default runs and
    # nothing is declared, so provenance stays visibly partial.
    model_by_harness: dict = field(default_factory=dict)
    # aegis-fye: per-harness slot caps, {harness: n}. A harness with no entry is
    # capped by max_agents alone, so an unset table routes exactly as before; 0
    # turns that harness off. The host-wide max_agents still bounds the total.
    max_agents_by_harness: dict = field(default_factory=dict)
    # aegis-fye: queue drain shares per work track, {track: weight}. Empty = OFF
    # (priority-then-age). The quarter plan's split is ops 20, short-term 15,
    # roadmap 50, backlog 15 (ephemeral.SUGGESTED_TRACK_SHARES), opt-in only.
    track_shares: dict = field(default_factory=dict)
    jobs: dict = field(default_factory=dict)
    # aegis-za4f D5: per-job-type bounds, {job: {"lifetime_minutes": n,
    # "max_turns": n}}. A job type with no entry keeps the global bounds above,
    # so a review keeps its short timebox while a task job can get enough turns
    # to read, edit, test and open a PR. aegis-za4f.3 adds "max_concurrent":
    # live jobs of that type at once; over it a spawn queues like any over-cap.
    limits: dict = field(default_factory=dict)
    # [ephemeral.spawn_roles]: which crew roles besides the administrator may
    # queue a job, {"jobs": (...), "apply": (...)}. "jobs" is task, review and
    # triage. A key left out keeps leads only (ephemeral.spawn_admit).
    spawn_roles: dict = field(default_factory=dict, kw_only=True)
    # [ephemeral.ssh_gates]: read gates a job may reach with `ssh-gate NAME`.
    ssh_gates: dict = field(default_factory=dict, kw_only=True)
    # aegis-js1 cause 4: per-repository overrides of the per-job bounds,
    # {"owner/name": {job: {"lifetime_minutes": n, "max_turns": n}}}. quipu's
    # full `just check` outlasts a 40-turn task bound, so four quipu task jobs
    # stopped before publishing. A repo or job with no entry keeps `limits`.
    # Each repo may also opt in to committed skill files with writable_tracked.
    repo_limits: dict = field(default_factory=dict)
    # aegis-za4f.3: a ticket queued longer than this is reported to the
    # administrator and on its item, once, by the tend reap sweep. It stays
    # queued: the TTL makes a stuck queue visible, it never discards work. 0 = off.
    queue_ttl_minutes: int = 240
    # A ticket that waited this long, pauses and drains not counted, is dropped as
    # lost work. 0 = never.
    queue_age_limit_hours: int = 168
    # A queued job whose work item cannot be read (shantytown/unread_waits.py): when its
    # requester hears, when and from how many jobs on one joint notice replaces that, how
    # long the item must answer before the closing notice, and how long before the age
    # limit the requester is warned. 0 = that notice is off; the settle time has no "off".
    unread_tell_minutes: int = 60
    unread_joint_minutes: int = 30
    unread_joint_count: int = 3
    unread_settle_minutes: int = 10
    queue_drop_warning_hours: int = 24
    # The last slots of the pool take only P0 jobs. Without them a P0 stood first in the
    # queue and still waited until some ordinary job ended. Inside max_agents, so the
    # host never runs more jobs for it (ephemeral.reserved_slots). 0 = off.
    priority_slots: int = 0
    # An ended start ticket that nothing replaced is STRANDED only after this long, so
    # a replacement still on its way is not reported (shantytown/stranded_starts.py).
    stranded_grace_minutes: int = 30
    runtime_warn_percent: int = 80
    # Accepted for compatibility only. A renamed child remains writable by fd.
    runtime_grace_minutes: int = 0
    # aegis-xa6w: free-space floor, in GB, on the filesystem worktrees land on
    # (shantytown/disk.py). Below it a spawn queues and the drain holds; tend
    # drains once space returns. 0 = off. disk_path overrides the watched path
    # (default: the worktree storage root, else the st root).
    disk_floor_gb: int = 0
    disk_path: str = ""
    # Below disk_floor_gb + this margin, the job end and the reap sweep clear shared
    # tool caches that rebuild themselves (shantytown/tool_caches.py). 0 = off.
    tool_cache_margin_gb: int = 0
    cache_before_spawn: bool = False
    cache_target_gb: int = 30
    # Test workers one job may run, below its share of max(1, cores // max_agents)
    # (shantytown/test_share.py). 0 = only the share; a larger value never raises it.
    test_workers: int = 0
    # Temp-root globs (e.g. "mytool-test-*") of folders the cache pass may also remove.
    # Empty: st knows no other tool's data paths, so a deployment names its own.
    tool_cache_temp_globs: tuple = ()
    # When set, a cache path that resolves outside every root is refused, not removed.
    # Empty = no limit (the paths each tool reports).
    tool_cache_allowed_roots: tuple = ()
    # Claude Code's scratch folder of an ended job (shantytown/job_scratch.py):
    # off, list (report only) or remove.
    scratch_reap: str = "off"
    scratch_parent: str = ""
    scratch_jobs: int | str = 0
    scratch_min_free_gb: int = 0
    # Added to an item when its task job ends with `part`, so that a merge does not
    # close it (shantytown/job_item_status.py). Empty = st changes no label.
    part_label: str = ""
    # CPUWeight on each job's pane scope (systemd default 100), so crew and desktop
    # sessions win when the host is busy. 0 = leave the scope alone.
    cpu_weight: int = 0
    cpu_quota_percent: int = 0
    build_root: str = ""
    build_idle_minutes: int = 30
    build_stuck_minutes: int = 30
    build_headroom_gb: int = 1
    # aegis-c01c.7: signed review verdicts in Quipu (shantytown/gate_verdict.py).
    # Empty = off: no record is written and the merge gate reads none.
    verdict_graph: str = ""         # registered committed graph IRI for the records
    verdict_signer: str = ""        # verifier key id; default st-review.<host>
    verdict_key: str = ""           # signer key file; default $XDG_STATE_HOME/shantytown/verdict-signer.pk8
    # A host that reviews but never lands: no verdict graph, no writer token, and
    # an approve report says landing is done elsewhere. Declared, because an
    # unset verdict_graph alone may be a misconfiguration and must still say so.
    review_only: bool = False
    # chaski-github-work prefix for `lane release` when a merge job ends unmerged;
    # empty = leave it to chaski's lease.
    lane_release: tuple = ()

    def __post_init__(self):
        if self.forgejo_token_ref is not None and self.forge_token_ref is None:
            from .deployment_values import deprecated
            deprecated('ephemeral.forgejo_token_ref', 'ephemeral.forge_token_ref')
            object.__setattr__(self, 'forge_token_ref', self.forgejo_token_ref)


@dataclass(frozen=True)
class Fleet:
    """Fleet-wide state that Rule Zero must respect (GitHub #29, #23).

    stood_down — THE QUIET STATE Rule Zero did not have. The gate could only ever
    demand MORE dispatch: there was no state in which standing the fleet down was
    the right answer, so a deliberate quiet period was indistinguishable from
    neglect and the gate could not be satisfied by RESTRAINT. Measured: an operator
    out of usage credits stopped nine of eleven crew on instruction, and the hook
    then blocked every stop demanding they be re-dispatched.

    It is CONFIG, not a runtime flag, for the same reason retirement lives on a
    card: a deliberate shutdown must survive the session that decided it.

    max_load — the capacity ceiling. Rule Zero compared nothing against the host:
    it forced dispatch to 9 agents on an 8-core box at load 33. 0 disables the
    check; the default is expressed per-core, so it travels between hosts.
    """
    stood_down: bool = False
    max_load_per_core: float = 4.0
    # admin_self_slots — how many P0 items the ADMINISTRATOR may have in flight
    # itself (in_progress on its own plate, typically run as in-process
    # subagents) before its own ready P0s stop counting as startable. Feeds the
    # stop policy's P0-plate rank (aegis-c01c.1). 0 = the administrator never
    # starts work itself; only crew and ephemeral slots count as capacity.
    admin_self_slots: int = 1
    focus_epics: tuple[str, ...] = ()
    critical_path_label: str = "critical-path"
    ops_lane_label: str = "lane:ops"


@dataclass(frozen=True)
class HostPeer:
    """One reachable peer host: the ssh target and the .shanty root there."""
    name: str
    ssh: str
    root: str


_OPERATOR_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
_NOTES_PREFIX = re.compile(r"[a-z][a-z0-9_]{0,31}")
_REPO_SLUG = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class OperatorPolicy:
    """[operator]: how this deployment names its human operator.

    Shantytown is open source, so no person's name is built into it. Every
    operator-facing label, title prefix, directive marker and ruling matcher is
    derived from ``name`` (default "operator"); a deployment that already uses
    other spellings declares them here instead of in source.

        name                the operator's handle in labels and titles:
                            needs-<name>, decision-<name>, "ASK <name>:",
                            <name>-directive, "[from <name>] <Name> ruling: ..."
        notes_prefix        item-note fields <prefix>_source / <prefix>_quote and
                            the backstop notice "<PREFIX> ASK ..." (default: name)
        repository_aliases  {"old/slug" = "owner/repo"}: renamed repositories
        vocabulary_aliases  earlier namespace IRIs that stored Quechua facts may
                            still use; read as the canonical namespace, never
                            written (stored facts are not rewritten)
        ignore_handles      handles in stored labels, ASK titles or note fields
                            that are not the operator (a crew name, a generic
                            word); `st ops doctor` does not report them
        handle_aliases      further handles of the SAME operator (one person,
                            two names). Readers accept name or any alias in
                            labels, ASK titles and note fields; every write and
                            generated label still uses `name`

    The singular properties below are what writers emit; the plural ones are
    what readers match. Before handle_aliases, a person known by two handles had
    items titled "ASK <other>" that haul and the Rule Zero feed read as ordinary
    work, and the only config fix was to rename the operator.
    """
    name: str = "operator"
    notes_prefix: str = ""
    repository_aliases: tuple[tuple[str, str], ...] = ()
    vocabulary_aliases: tuple[str, ...] = ()
    ignore_handles: tuple[str, ...] = ()
    handle_aliases: tuple[str, ...] = ()

    @property
    def notes(self) -> str:
        return self.notes_prefix or self.name.replace("-", "_")

    @property
    def handles(self) -> tuple[str, ...]:
        """name first, then each alias: every handle that means the operator."""
        return (self.name, *self.handle_aliases)

    @property
    def notes_prefixes(self) -> tuple[str, ...]:
        """notes first, then the note-field prefix each alias would derive."""
        return tuple(dict.fromkeys(
            (self.notes, *(a.replace("-", "_") for a in self.handle_aliases))))

    @property
    def ask_title_prefixes(self) -> tuple[str, ...]:
        return tuple(f"ask {h}" for h in self.handles)

    @property
    def needs_labels(self) -> frozenset:
        return frozenset(normalize_label(f"needs-{h}") for h in self.handles)

    @property
    def decision_labels(self) -> frozenset:
        return frozenset(normalize_label(f"decision-{h}") for h in self.handles)

    @property
    def blocked_labels(self) -> frozenset:
        return frozenset(normalize_label(f"blocked:needs-{h}") for h in self.handles)

    @property
    def needs_decision_labels(self) -> frozenset:
        return frozenset(normalize_label(f"needs-{h}-decision") for h in self.handles)

    @property
    def directive_labels(self) -> tuple[str, ...]:
        return tuple(f"{h}-directive" for h in self.handles)

    @property
    def ask_title_prefix(self) -> str:
        return f"ask {self.name}"

    @property
    def needs_label(self) -> str:
        return f"needs-{self.name}"

    @property
    def decision_label(self) -> str:
        return f"decision-{self.name}"

    @property
    def blocked_label(self) -> str:
        return f"blocked:needs-{self.name}"

    @property
    def needs_decision_label(self) -> str:
        return f"needs-{self.name}-decision"

    @property
    def directive_label(self) -> str:
        return f"{self.name}-directive"

    @property
    def person_id(self) -> str:
        return f"person-{self.name}"

    @property
    def ask_labels(self) -> frozenset:
        """Labels that make an item an ASK for the operator (ask_visibility)."""
        return (self.needs_labels | self.decision_labels
                | {"blocked:human", "desk", "decision-needed"})

    def canonical_repo(self, repo: str) -> str:
        folded = repo.casefold()
        if folded == QUIPU_REPO:
            return repo
        for old, new in self.repository_aliases:
            if old.casefold() == folded:
                return new
        return repo


@dataclass(frozen=True)
class Config:
    """The whole file, resolved. `path` is None when no file was found — callers
    render that differently from a file that said the same thing by hand, because
    "you are on the defaults" and "your config chose this" need different fixes.
    """
    # Cycle preflight fetch budget; local Git probes keep their shorter bound.
    keep_current_fetch_timeout_seconds: float = 180
    overdue_spec_changes: bool = False
    overdue_external_unlocks: bool = False
    overdue_enabled: bool = False
    # Crew velocity census (off when empty): where the tend pass writes it, the
    # textfile writer it hands the file to, and the full crew repository
    # inventory. Quiet repositories must be listed too: an omitted repository
    # cannot report a lull.
    velocity_census: str = ""
    velocity_writer: str = ""
    velocity_repos: tuple = ()
    # Stale-ready closure (off by default). Even when set, a close is sent only
    # through a backend fence that also covers the item's children.
    velocity_close_stale: bool = False
    velocity_accepted_scope: dict = field(default_factory=dict)
    # Explicit per-host scheduler cutover; omission preserves local TOML jobs.
    jobs_scheduler: str = "local"
    # The Quipu graph holding this deployment's job declarations. File job
    # config is deprecated (directive crew/scheduled-jobs), so `st work jobs`
    # reads here by default once it is set, with no TOML fallback.
    jobs_graph: str = ""
    # "refuse" (default) or "migrate": a host with live cron/every job files
    # keeps them firing through the migration window instead of losing them
    # silently on deploy. Directive crew/scheduled-jobs: no new timed files.
    jobs_timed_files: str = "refuse"
    # Activation belongs to the producer's declared config, never ambient env.
    escalation_poller_carrier_enabled: bool = False
    # [escalation] human_proxy: the agent a gate-backstop ask goes to after the
    # administrator's delivery (aegis-oo2). None = the deployment never said.
    escalation_human_proxy: str | None = None
    publication_denylist: dict[str, str] = field(default_factory=dict)
    publication_release_pins: dict = field(default_factory=dict)
    publication_item_prefix: str = ""
    publication_public_forgejo_repos: tuple[str, ...] = ()
    haul_frozen_items: tuple[str, ...] = ()
    haul_frozen_labels: tuple[str, ...] = ("hold", "ceremony", "revision-pinned")
    haul_frozen_label_prefixes: tuple[str, ...] = ("hold:", "ceremony:", "revision-pinned:")
    # Labels an unattended producer puts on its own receipts. Empty by default:
    # the names belong to a deployment, never to this source.
    haul_receipt_labels: tuple[str, ...] = ()
    mode: str = DEFAULT_MODE
    modes: dict[str, list[str]] = field(default_factory=lambda: dict(BUILTIN_MODES))
    hibernate: Hibernate = field(default_factory=Hibernate)
    triage_recipient_role: str = "administrator"
    notice_bundle: NoticeBundle = field(default_factory=NoticeBundle)
    admin_wake_budget: AdminWakeBudget = field(default_factory=AdminWakeBudget)
    # [directives.<key>] — operator directives bound to a compliance check. A
    # directive declared without `check` reports UNCHECKED, never PASS.
    directives: tuple = ()
    # [[doctor.local_checks]] — host-declared status commands that `st ops
    # doctor` and `st anchor` run and report when they fail. Empty = none,
    # which runs nothing and prints nothing (shantytown/local_checks.py).
    local_checks: tuple = ()
    fleet: Fleet = field(default_factory=Fleet)
    # [crew.<name>] — identity declared IN THIS FILE (GitHub #11). Empty means the
    # file declares no crew, which is the normal case: cards or the graph own it.
    crew: dict[str, Agent] = field(default_factory=dict)
    launch_forbidden_env_prefixes: tuple[str, ...] = ("SUDO_", "SSH_", "QUIPU_", "SEEDS_", "AWS_")
    accounts: dict = field(default_factory=dict)
    memory: dict = field(default_factory=dict)
    hygiene: HygienePolicy = field(default_factory=HygienePolicy)
    # [checkouts] roots: the directories that hold this host's shared checkouts,
    # searched in order for a bare repository name. Empty means $GT_ROOT (~/gt),
    # the only place a bare name could resolve before this key existed: a host
    # that kept its checkouts elsewhere had every queued or recruited job
    # without --checkout dropped for "resolved no local checkout".
    checkout_roots: tuple[str, ...] = ()
    # [env] — this deployment's plumbing, folded in from env.json (aegis-8calr).
    # KEYS ARE NOT VALIDATED, deliberately, and it is the one table here that
    # isn't: the set is open by construction (a deployment's own guard path, a
    # server URL, a backend name), and refusing an unrecognised one would make
    # this table useless for the thing it exists to hold. Values are strings
    # because every one of them is also settable as an environment variable —
    # that is what a launcher can carry into a pane.
    env: dict[str, str] = field(default_factory=dict)
    credentials: tuple[dict, ...] = field(default_factory=tuple, repr=False)
    # [tmux] socket — folded in from settings/tmux-socket (aegis-8calr).
    tmux_socket: str | None = None
    # [host] — WHICH RIG HOST this deployment is, and how to reach its peers
    # (aegis-5du1bz). `name` is the deployment's own host name as the graph and
    # the cards spell it (the worker host, another host); DECLARED, never hostname(1),
    # for the same reason as the tmux socket: an inferred identity changes
    # meaning with the machine you happen to run on, and this one decides which
    # cards `roles sync` is allowed to write. None = single-host deployment,
    # which is every deployment written before this existed.
    host_name: str | None = None
    host_admission_owner: str | None = None
    host_admission_hold_seconds: int = 120
    # [host] peer_census_max_age (seconds): a peer's remembered census older
    # than this is advisory only and never holds local launches (aegis-lfeg).
    host_peer_census_max_age: int = 6 * 60 * 60
    host_min_sync_version: int = 1
    # [host.peers.<name>] ssh = "user@addr", root = "/path/to/.shanty" — how the
    # ephemeral inbox reaches an agent whose card says it lives elsewhere.
    host_peers: dict[str, "HostPeer"] = field(default_factory=dict)
    # [roles.<name>] + [precedence.<axis>] — the deployment's own role vocabulary,
    # as traits (GitHub #37). Empty means "the built-in three", which is what every
    # deployment had before there was anywhere to say otherwise.
    roles: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    precedence: dict[tuple[str, str], int] = field(default_factory=dict)
    # [governor] + [[governor.tier]] — spin the crew down by Claude usage
    # (aegis-hdqej). The DEFAULT IS OFF and it is off by having no tiers, not by a
    # boolean: declaring a tier is the enabling act. Same rule as every other
    # default in this file — the surprising direction is the one that costs
    # something, so a deployment that has never heard of the governor is
    # untouched, and one that writes four tiers does not have to discover a fifth
    # line was required to make them do anything.
    governor: GovernorPolicy = field(default_factory=GovernorPolicy)
    # [session_budget] — the ceiling on ONE session's own run (aegis-xxae9). A
    # different axis from [governor] above, which reads fleet-wide Claude usage:
    # eleven cheap agents and one agent doing eleven deploys look identical on a
    # usage gauge, and it was the second that went unbounded for six hours. Same
    # default-off-by-omission rule as the governor.
    session_budget: SessionLimits = field(default_factory=SessionLimits)
    quiet_time: quiet_detectors.Policy = field(default_factory=quiet_detectors.Policy)
    # [halt] — the automatic fleet halt (aegis-c3wr). Absent means manual only.
    halt: halt_mod.Policy = field(default_factory=halt_mod.Policy)
    # [hostmem] — the PHYSICAL brake (aegis-do672). A third axis beside the usage
    # governor and the per-session ceiling: tokens are refilled by waiting, RAM is
    # refilled by something finishing, and a governor that can only see the first
    # will admit an agent onto a box that cannot hold it.
    hostmem: HostMemLimits = field(default_factory=HostMemLimits)
    # [hostcpu]: the same brake for CPU pressure (shantytown/hostcpu.py). Off by
    # omission. host_admission combines them for every start path.
    hostcpu: HostCpuLimits = field(default_factory=HostCpuLimits)
    # [hostio]: the same rule over disk IO pressure, with its own numbers. A host can
    # be blocked on its disk while its CPU pressure is low.
    hostio: HostCpuLimits = field(default_factory=HostCpuLimits)
    # [dream] — bounded background reflection on measured spare provider budget.
    # Default OFF: silence must never start spending tokens.
    dream: DreamPolicy = field(default_factory=DreamPolicy)
    # [cycle_advice] — keep-or-cycle tunables. Inert with no signal posted: the
    # table only prices a signal something outside st chose to send.
    cycle_advice: CycleAdvicePolicy = field(default_factory=CycleAdvicePolicy)
    ephemeral: Ephemeral = field(default_factory=Ephemeral)
    # [inbox] store: where NEW durable messages go. "seed" keeps
    # today's inbox seeds; "message-graph" sends through `sd msg` into the
    # per-week message windows, and readers union the legacy seeds with them.
    # Rollback is setting it back to "seed"; window messages stay readable.
    inbox_store: str = "seed"
    # Disable only after the open legacy inbox cohort has drained.
    inbox_legacy_read: bool = True
    # [inbox] operators: the human operator names (aegis-vpy). A crew or job
    # process can never SIGN as one of these: `[from <operator>]` carries an
    # authority no agent has, so the name is attributable only through the
    # operator's own channel or a protected-UID identity bound to it.
    inbox_operators: tuple[str, ...] = ()
    # [operator] — see OperatorPolicy.
    operator: OperatorPolicy = field(default_factory=OperatorPolicy)
    # [harness] — WHICH AGENT PROGRAM, for cards that do not say (harness.py).
    # Two levels, and a card still beats both:
    #
    #     harness.default          the fleet's program
    #     harness.by_role.<role>   that role's program
    #
    # MOST SPECIFIC WINS — card, then role, then fleet, then "claude" — the same
    # rule the trait model uses, because it is the same question ("who decided
    # this, and how narrowly?"). Empty means every card answers for itself, which
    # is every deployment that predates this table.
    capture: CapturePolicy | None = None
    operator_capture_by_agent: dict[str, bool] = field(default_factory=dict)
    harness_default: str | None = None
    harness_by_role: dict[str, str] = field(default_factory=dict)
    harness_required_by_role: dict[str, str] = field(default_factory=dict)
    # [model] — WHICH MODEL, for cards that do not say. Same two levels and the
    # same precedence as [harness], because it is the same question one axis
    # over: harness picks the PROGRAM, model picks what that program runs.
    #
    #     model.default            the fleet's model
    #     model.by_role.<role>     that role's model
    #
    # NOT validated against a known-names list, unlike harness: model slugs are
    # the PROVIDER's vocabulary and they rotate without a shantytown release, so
    # a build-time allowlist here would refuse tomorrow's model and be wrong in
    # the direction that blocks work. The ROLE half is still validated — that is
    # the silently-dropped key, and it fails the other way (applies to nobody,
    # reads as applied).
    model_default: str | None = None
    model_by_role: dict[str, str] = field(default_factory=dict)
    # WHERE AN AGENT GOES WHEN ITS MODEL IS OUT OF BUDGET (the operator 2026-09-21:
    # "we hit fable limits. we need to support this in st"). A usage limit is
    # not an outage and not an expired login: the account is fine, the agent is
    # fine, and ONE model is unavailable for a while. Nothing in st could say
    # that, so a limited agent read `idle`, sat on the free list, and every
    # dispatch into it failed with a banner st could not see — the aegis-arma
    # shape exactly, one axis over.
    model_fallback: str | None = None
    model_fallback_by_role: dict[str, str] = field(default_factory=dict)
    path: Path | None = None
    source_origins: dict[str, str] = field(default_factory=dict)
    source_document: dict | None = None
    source_warning: str | None = None

    def catalog(self):
        """The role catalog this file declares, over the built-in three."""
        from .traits import Catalog
        return Catalog(self.roles, self.precedence)

    def selectors(self, mode: str | None = None) -> list[str]:
        """The crew selectors for `mode` (default: the configured mode).

        Raises ConfigError naming the modes that DO exist — an unknown mode is
        the one config mistake an operator makes at the command line, where the
        fix is a list of valid words and nothing else.
        """
        name = mode or self.mode
        if name not in self.modes:
            known = ", ".join(sorted(self.modes)) or "(none)"
            where = f" in {self.path}" if self.path else " (no config file)"
            raise ConfigError(f"unknown mode {name!r}{where}; defined modes: {known}")
        return list(self.modes[name])


def config_path(root) -> Path:
    return Path(root) / CONFIG_NAME


def _velocity(path, table) -> dict:
    _refuse_unknown(path, "velocity", table, {"census", "writer", "repos", "close_stale",
                                              "accepted_scope"})
    out = {}
    for key in ("census", "writer"):
        value = table.get(key, "")
        if not isinstance(value, str) or (value and not value.startswith("/")):
            raise ConfigError(f"{path}: velocity.{key} must be an absolute path")
        out["velocity_" + key] = value
    repos = table.get("repos", [])
    if (not isinstance(repos, list)
            or any(not isinstance(r, str) or not re.fullmatch(
                r"(?:[A-Za-z0-9.-]+/)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", r) for r in repos)):
        raise ConfigError(f"{path}: velocity.repos must be a list of host/owner/name repositories")
    # A bare owner/name still loads, so an older file cannot stop every command.
    # It names no source host, so the census it feeds is partial and says why.
    if out["velocity_writer"] and not out["velocity_census"]:
        raise ConfigError(f"{path}: velocity.writer requires velocity.census")
    out["velocity_repos"] = tuple(dict.fromkeys(repos))
    close_stale = table.get("close_stale", False)
    if type(close_stale) is not bool:
        raise ConfigError(f"{path}: velocity.close_stale must be boolean")
    if close_stale and not out["velocity_census"]:
        raise ConfigError(f"{path}: velocity.close_stale requires velocity.census")
    accepted = table.get("accepted_scope", {})
    if not isinstance(accepted, dict):
        raise ConfigError(f"{path}: velocity.accepted_scope must be a table")
    for item, entry in accepted.items():
        if (not isinstance(entry, dict) or set(entry) != {"revision", "proof", "children"}
                or type(entry["revision"]) is not int or entry["revision"] < 1
                or not isinstance(entry["proof"], str) or not entry["proof"]
                or not isinstance(entry["children"], list)
                or not all(isinstance(child, str) for child in entry["children"])):
            raise ConfigError(f"{path}: invalid velocity.accepted_scope entry for {item}")
    out["velocity_accepted_scope"] = accepted
    out["velocity_close_stale"] = close_stale
    return out


def _release_pins(entries):
    pins = {}
    if not isinstance(entries, list):
        raise ConfigError("publication.release_pins must be an array of tables")
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
                "forge", "repo", "path", "file_sha256", "checksums"}:
            raise ConfigError("invalid publication.release_pins fields")
        forge, repo, path = entry["forge"], entry["repo"], entry["path"]
        checksums = entry["checksums"]
        key = forge, repo, path
        if (providers.lookup(forge) is None
                or not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
                or not isinstance(path, str) or not re.fullmatch(r"[\w./-]+", path)
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or not isinstance(checksums, list) or not checksums
                or any(not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value)
                       for value in [entry["file_sha256"], *checksums])
                or len(set(checksums)) != len(checksums) or key in pins):
            raise ConfigError("invalid or duplicate publication.release_pins proof")
        pins[key] = entry["file_sha256"], frozenset(checksums)
    return pins


def load(root, *, refresh_source=False) -> Config:
    """Read <root>/shantytown.toml. Absent -> the built-in defaults. Malformed or
    unrecognised or unreadable -> ConfigError.

    UNKNOWN KEYS ARE REFUSED, not ignored. A silently-dropped key is the config
    failure mode this repo has already paid for elsewhere (a hook file that was
    written, deployed, and never read): the operator edits a file, sees no error,
    and believes a policy is in force. `hibernate_percent` instead of
    `idle_percent` must be a refusal at the top of `st fleet start`, not a coordinator
    that mysteriously never sleeps.
    """
    path = config_path(root)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        # Preserve the historical no-file behavior for deployments that did not
        # opt into graph configuration; in particular, do not newly read env.json.
        if not os.environ.get("SHANTY_CONFIG_ENTITY"):
            return Config()
        raw = b""
    except OSError as exc:
        # An unreadable declaration is UNKNOWN, never an absent declaration.
        # Defaulting here can reactivate local jobs after a Chaski cutover;
        # execution boundaries rely on this strict read even when supervision
        # uses load_or_default to keep its other sweeps alive.
        raise ConfigError(f"{path}: could not read config ({exc})") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path}: not valid TOML — {e}") from e
    from . import config_source
    try:
        projection = config_source.project(
            Path(root) if root is not None else path.parent, data,
            lambda value: _resolve(value, path), refresh=refresh_source)
    except config_source.SourceError as exc:
        raise ConfigSourceError(str(exc), _resolve(data, path)) from None
    result = _resolve(projection.data, path)
    return replace(result, source_origins=projection.origins,
                   source_document=projection.document,
                   source_warning=projection.warning,
                   path=None if not raw and projection.document is None else path)


def load_or_default(root) -> tuple[Config, str | None]:
    """(config, error). Never raises — the stop-hook path. The error string is
    returned rather than swallowed so the caller can say out loud that it is
    running on defaults; see the module docstring."""
    try:
        return load(root), None
    except ConfigSourceError as e:
        return replace(e.local, source_warning=str(e)), str(e)
    except ConfigError as e:
        return Config(), str(e)
    except Exception as e:                    # noqa: BLE001 — a hook must not die here
        return Config(), f"{config_path(root)}: could not read config ({e!r})"


# --- parsing ----------------------------------------------------------------

_TOP_KEYS = {"capture", "triage", "agents", "startup", "modes", "hibernate", "notice_bundle", "admin_wake_budget", "fleet", "crew", "env", "tmux", "dream", "jobs",
             "roles", "precedence", "governor", "session_budget", "hostmem", "hostcpu", "hostio", "quiet_time", "halt",
             "harness",
             "model", "host", "keep_current", "cycle_advice", "accounts", "overdue", "velocity", "memory",
             "ephemeral", "inbox", "escalation", "escalation_poller", "publication", "launch", "haul", "credentials", "hygiene", "operator",
             "directives", "checkouts", "doctor"}
_HARNESS_KEYS = {"default", "by_role", "required_by_role"}
_MODEL_KEYS = {"default", "by_role", "fallback", "fallback_by_role"}
_STARTUP_KEYS = {"mode"}
_HIB_KEYS = {"enabled", "max_quiet_minutes"}
_TMUX_KEYS = {"socket"}
_HOST_KEYS = {"name", "peers", "min_sync_version", "admission_owner",
              "peer_census_max_age", "admission_hold_seconds"}
_HOST_PEER_KEYS = {"ssh", "root"}
_DREAM_KEYS = {"lead_stop", "priority", "lanes", "class_label", "enabled", "interval_minutes", "min_headroom_pct", "domains", "sprint"}
_SPRINT_KEYS = {"enabled", "provider", "window", "pct", "length_hours", "lanes", "administrator",
                "weekly", "codex_pct", "claude_pct", "podcast_to", "drain_pct",
                "keep", "retro", "priority_max", "retro_wait_minutes", "drain_notice_hours"}
_CYCLE_ADVICE_KEYS = set(CycleAdvicePolicy.__dataclass_fields__)


def _refuse_unknown(path: Path, where: str, got, allowed: set[str]) -> None:
    unknown = sorted(set(got) - allowed)
    if unknown:
        raise ConfigError(
            f"{path}: unknown key(s) in [{where}]: {', '.join(unknown)}; "
            f"expected one of: {', '.join(sorted(allowed))}")


def _table(path: Path, data: dict, key: str) -> dict:
    val = data.get(key, {})
    if not isinstance(val, dict):
        raise ConfigError(f"{path}: [{key}] must be a table, got {type(val).__name__}")
    return val


def _capture_policy(path, data, by_agent):
    if "capture" not in data and not by_agent:
        return None
    table = _table(path, data, "capture")
    _refuse_unknown(path, "capture", table, {"default_level", "order", "levels"})
    order = table.get("order")
    if (not isinstance(order, list) or not order
            or not all(isinstance(name, str) and name and name == name.strip() for name in order)
            or len(set(order)) != len(order)):
        raise ConfigError(f"{path}: capture.order requires a nonempty list of distinct levels")
    destinations = {}
    pointers = set()
    levels = _table(path, table, "levels")
    for name in levels:
        spec = _table(path, levels, name)
        _refuse_unknown(path, f"capture.levels.{name}", spec, {"destination", "remote_view"})
        view = spec.get("remote_view", "none")
        if view not in ("pointer", "none"):
            raise ConfigError(f"{path}: capture.levels.{name}.remote_view must be pointer or none")
        if view == "pointer":
            pointers.add(name)
        destination = spec.get("destination")
        if destination not in ("quipu", "spool"):
            raise ConfigError(f"{path}: capture.levels.{name}.destination must be quipu or spool")
        if destination == "quipu" and (name != "shared" or order[0] != name):
            raise ConfigError(f"{path}: only shared at the start of capture.order may use quipu")
        destinations[name] = destination
    if set(order) != set(destinations):
        raise ConfigError(f"{path}: capture.order must list every declared capture level exactly once")
    default = table.get("default_level", "shared")
    for key, name in [("capture.default_level", default), *(
            (f"agents.{agent}.capture_level", level) for agent, level in by_agent.items())]:
        if not isinstance(name, str) or name not in destinations:
            raise ConfigError(f"{path}: {key}: unknown capture level {name!r}")
    return CapturePolicy(default, tuple(order), destinations, by_agent, frozenset(pointers))


def _resolve(data: dict, path: Path) -> Config:
    if not isinstance(data, dict):            # tomllib cannot produce this; be explicit
        raise ConfigError(f"{path}: top level must be a table")
    _refuse_unknown(path, "top level", data, _TOP_KEYS)

    capture_agents = {}
    capture_levels = {}
    for name, spec in _table(path, data, "agents").items():
        if not re.fullmatch(r"[a-z][a-z0-9-]*", name) or not isinstance(spec, dict):
            raise ConfigError(f"{path}: [agents.<name>] requires a valid agent name and table")
        _refuse_unknown(path, f"agents.{name}", spec, {"operator_capture", "capture_level"})
        if "capture_level" in spec:
            capture_levels[name] = spec["capture_level"]
        if "operator_capture" in spec:
            if type(spec["operator_capture"]) is not bool:
                raise ConfigError(f"{path}: agents.{name}.operator_capture must be boolean")
            capture_agents[name] = spec["operator_capture"]

    startup = _table(path, data, "startup")
    _refuse_unknown(path, "startup", startup, _STARTUP_KEYS)

    # Operator modes are MERGED OVER the built-ins, never a replacement: a config
    # that defines only `[modes.night]` still has lite and heavy, so `st fleet start
    # --mode lite` cannot stop working because somebody added a third mode. A
    # config MAY redefine lite/heavy — that is a deliberate override of a default,
    # which is what a config file is for.
    modes = dict(BUILTIN_MODES)
    for name, spec in _table(path, data, "modes").items():
        modes[name] = _crew_list(path, name, spec)

    mode = startup.get("mode", DEFAULT_MODE)
    if not isinstance(mode, str):
        raise ConfigError(f"{path}: startup.mode must be a string, got {type(mode).__name__}")
    if mode not in modes:
        known = ", ".join(sorted(modes))
        raise ConfigError(f"{path}: startup.mode = {mode!r} is not a defined mode; "
                          f"defined: {known}")

    # Parsed BEFORE the crew table, because `[crew.<name>] role` is validated
    # against what `[roles.*]` declares (GitHub #37). No ordering hazard: both
    # tables come out of the same already-parsed `data`.
    declared_roles = _roles(path, _table(path, data, "roles"))
    from .tier import VALID_ROLES
    triage = _table(path, data, "triage")
    _refuse_unknown(path, "triage", triage, {"recipient_role"})
    recipient = triage.get("recipient_role", "administrator")
    if (not isinstance(recipient, str) or not recipient.strip()
            or recipient not in set(VALID_ROLES) | set(declared_roles)):
        raise ConfigError(f"{path}: [triage] recipient_role must be a built-in or declared role")
    harness_default, harness_by_role, harness_required_by_role = _harness(
        path, _table(path, data, "harness"), declared=set(declared_roles))
    (model_default, model_by_role,
     model_fallback, model_fallback_by_role) = _model(
        path, _table(path, data, "model"), declared=set(declared_roles))
    keep_current = _table(path, data, "keep_current")
    _refuse_unknown(path, "keep_current", keep_current, {"fetch_timeout_seconds"})
    fetch_timeout = keep_current.get("fetch_timeout_seconds", 180)
    if (isinstance(fetch_timeout, bool) or not isinstance(fetch_timeout, (int, float))
            or not math.isfinite(fetch_timeout) or fetch_timeout <= 0):
        raise ConfigError(f"{path}: keep_current.fetch_timeout_seconds must be a finite positive number")
    overdue = _table(path, data, "overdue")
    _refuse_unknown(path, "overdue", overdue, {"enabled", "external_unlocks", "spec_changes"})
    overdue_enabled = overdue.get("enabled", False)
    if type(overdue_enabled) is not bool:
        raise ConfigError(f"{path}: overdue.enabled must be boolean")
    external_unlocks = overdue.get("external_unlocks",False)
    if type(external_unlocks) is not bool:
        raise ConfigError(f"{path}: overdue.external_unlocks must be boolean")
    spec_changes = overdue.get("spec_changes",False)
    if type(spec_changes) is not bool:
        raise ConfigError(f"{path}: overdue.spec_changes must be boolean")
    velocity = _velocity(path, _table(path, data, "velocity"))
    publication = _table(path, data, "publication")
    _refuse_unknown(path, "publication", publication, {"denylist", "item_prefix", "public_forgejo_repos", "release_pins"})
    denylist = _table(path, publication, "denylist")
    for kind, pattern in denylist.items():
        if not re.fullmatch(r"[a-z][a-z0-9-]*", kind) or not isinstance(pattern, str) or not pattern:
            raise ConfigError("publication.denylist requires safe class names and nonempty regex strings")
        try:
            re.compile(pattern)
        except re.error:
            raise ConfigError("publication.denylist contains an invalid regex") from None
    prefix = publication.get("item_prefix", "")
    if not isinstance(prefix, str) or (prefix and not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9-]*-", prefix)):
        raise ConfigError("publication.item_prefix must be empty or an identifier prefix ending in a hyphen")
    public_forgejo = publication.get("public_forgejo_repos", [])
    if (not isinstance(public_forgejo, list)
            or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value)
                   for value in public_forgejo)):
        raise ConfigError("publication.public_forgejo_repos must be a list of owner/name repositories")
    launch = _table(path, data, "launch")
    _refuse_unknown(path, "launch", launch, {"forbidden_env_prefixes"})
    prefixes = launch.get("forbidden_env_prefixes", list(Config().launch_forbidden_env_prefixes))
    if (not isinstance(prefixes, list)
            or any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value)
                   for value in prefixes)):
        raise ConfigError(f"{path}: launch.forbidden_env_prefixes must be a list of nonempty environment prefixes")
    haul = _table(path, data, "haul")
    _refuse_unknown(path, "haul", haul, {"frozen_items", "frozen_labels", "frozen_label_prefixes", "receipt_labels"})
    items = haul.get("frozen_items", [])
    if (not isinstance(items, list)
            or any(not isinstance(value, str)
                   or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value)
                   for value in items)):
        raise ConfigError(f"{path}: haul.frozen_items must be a list of item identifiers")
    frozen = {"haul_frozen_items": tuple(items)}
    for key in ("frozen_labels", "frozen_label_prefixes", "receipt_labels"):
        values = haul.get(key, list(getattr(Config(), "haul_" + key)))
        if (not isinstance(values, list)
                or any(not isinstance(value, str) or not value.strip() or value != value.strip()
                       for value in values)):
            raise ConfigError(f"{path}: haul.{key} must be a list of nonempty labels")
        frozen["haul_" + key] = tuple(values)
    try:
        hygiene = hygiene_configuration(_table(path, data, "hygiene"))
    except ValueError as error:
        raise ConfigError(f"{path}: {error}") from error
    return Config(capture=_capture_policy(path, data, capture_levels),
                  checkout_roots=_checkout_roots(path, _table(path, data, "checkouts")),
                  hygiene=hygiene, **frozen, operator_capture_by_agent=capture_agents, launch_forbidden_env_prefixes=tuple(prefixes), publication_denylist=denylist, publication_item_prefix=prefix,
                  publication_release_pins=_release_pins(publication.get("release_pins", [])),
                  publication_public_forgejo_repos=tuple(value.lower() for value in public_forgejo),
                  mode=mode, modes=modes, overdue_spec_changes=spec_changes, overdue_enabled=overdue_enabled,
                  **velocity,
                  jobs_scheduler=_jobs_scheduler(path, _table(path, data, "jobs")),
                  jobs_graph=_jobs_graph(path, _table(path, data, "jobs")),
                  jobs_timed_files=_jobs_timed_files(path, _table(path, data, "jobs")),
                  escalation_poller_carrier_enabled=_escalation_poller(
                      path, _table(path, data, "escalation_poller")),
                  escalation_human_proxy=_escalation(path, _table(path, data, "escalation")),
                  overdue_external_unlocks=external_unlocks,
                  accounts=_accounts(path, _table(path, data, "accounts")),
                  memory=_memory(path, _table(path, data, "memory")),
                  keep_current_fetch_timeout_seconds=fetch_timeout,
                  harness_default=harness_default,
                  harness_by_role=harness_by_role,
                  harness_required_by_role=harness_required_by_role,
                  model_default=model_default,
                  model_by_role=model_by_role,
                  model_fallback=model_fallback,
                  model_fallback_by_role=model_fallback_by_role,
                  hibernate=_hibernate(path, _table(path, data, "hibernate")),
                  triage_recipient_role=recipient,
                  notice_bundle=parse_notice_bundle(path, _table(path, data, "notice_bundle")),
                  admin_wake_budget=_admin_wake_budget(path, _table(path, data, "admin_wake_budget")),
                  directives=_directives(path, _table(path, data, "directives")),
                  local_checks=_local_checks(path, data.get("doctor", {})),
                  fleet=_fleet(path, _table(path, data, "fleet")),
                  crew=_crew(path, _table(path, data, "crew"),
                             declared=set(declared_roles)),
                  env=_env(path, _table(path, data, "env")),
                  credentials=_credentials(path, data.get("credentials", [])),
                  tmux_socket=_tmux_socket(path, _table(path, data, "tmux")),
                  host_name=_host_name(path, _table(path, data, "host")),
                  host_admission_hold_seconds=_host_admission_hold_seconds(path, _table(path, data, "host")),
                  host_admission_owner=_host_admission_owner(path, _table(path, data, "host")),
                  host_peer_census_max_age=_host_census_max_age(path, _table(path, data, "host")),
                  host_min_sync_version=_host_sync_version(path, _table(path, data, "host")),
                  host_peers=_host_peers(path, _table(path, data, "host")),
                  roles=declared_roles,
                  precedence=_precedence(path, _table(path, data, "precedence")),
                  governor=_governor(path, _table(path, data, "governor")),
                  quiet_time=_quiet_time(path, _table(path, data, "quiet_time")),
                  halt=_halt(path, _table(path, data, "halt")),
                  session_budget=_session_budget(
                      path, _table(path, data, "session_budget")),
                  hostmem=_hostmem(path, _table(path, data, "hostmem")),
                  hostcpu=_pressure(path, data, "hostcpu"),
                  hostio=_pressure(path, data, "hostio"),
                  dream=_dream(path, _table(path, data, "dream")),
                  cycle_advice=_cycle_advice(path, _table(path, data, "cycle_advice")),
                  ephemeral=_ephemeral(path, _table(path, data, "ephemeral")),
                  inbox_store=_inbox_store(path, _table(path, data, "inbox")),
                  inbox_legacy_read=_inbox_legacy_read(path, _table(path, data, "inbox")),
                  inbox_operators=_inbox_operators(path, _table(path, data, "inbox")),
                  operator=_operator(path, _table(path, data, "operator"), data),
                  path=path)


INBOX_STORES = ("seed", "message-graph")


def _checkout_roots(path: Path, tbl: dict) -> tuple[str, ...]:
    _refuse_unknown(path, "checkouts", tbl, {"roots"})
    roots = tbl.get("roots", [])
    # A relative root would resolve against whatever directory the command
    # runs from, which is the cwd-relative bare name this resolver refuses.
    if (not isinstance(roots, list)
            or any(not isinstance(r, str) or not r.strip()
                   or not Path(r).expanduser().is_absolute() for r in roots)):
        raise ConfigError(f"{path}: checkouts.roots must be a list of absolute paths "
                          "(~ is expanded)")
    return tuple(dict.fromkeys(roots))


def _escalation(path: Path, tbl: dict) -> str | None:
    _refuse_unknown(path, "escalation", tbl, {"human_proxy"})
    proxy = tbl.get("human_proxy")
    if proxy is None:
        return None
    if type(proxy) is not str or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", proxy):
        raise ConfigError(f"{path}: escalation.human_proxy must be one agent name")
    return proxy


def _escalation_poller(path: Path, tbl: dict) -> bool:
    _refuse_unknown(path, "escalation_poller", tbl, {"carrier_enabled"})
    enabled = tbl.get("carrier_enabled", False)
    if type(enabled) is not bool:
        raise ConfigError(f"{path}: escalation_poller.carrier_enabled must be boolean")
    return enabled


def _inbox_store(path: Path, tbl: dict) -> str:
    _refuse_unknown(path, "inbox", tbl, {"store", "operators", "legacy_read"})
    store = tbl.get("store", "seed")
    if store not in INBOX_STORES:
        raise ConfigError(f"{path}: inbox.store must be one of {', '.join(INBOX_STORES)}, "
                          f"not {store!r}")
    return store


def _inbox_legacy_read(path: Path, tbl: dict) -> bool:
    enabled = tbl.get("legacy_read", True)
    if type(enabled) is not bool:
        raise ConfigError(f"{path}: inbox.legacy_read must be boolean")
    if not enabled and tbl.get("store", "seed") != "message-graph":
        raise ConfigError(f"{path}: inbox.legacy_read=false requires message-graph")
    return enabled


def _crew_names(path: Path, data: dict) -> set[str]:
    """Crew names an operator alias could collide with: [crew.<name>] and
    [agents.<name>] in this file, and the local card files beside it."""
    names = set()
    for key in ("crew", "agents"):
        table = data.get(key)
        if isinstance(table, dict):
            names.update(n for n in table if isinstance(n, str))
    cards = path.parent / "crew"
    try:
        names.update(p.stem for p in cards.glob("*.json"))
    except OSError as exc:
        raise ConfigError(f"{path}: operator.handle_aliases cannot be checked against "
                          f"crew cards in {cards} ({exc})") from exc
    return names


def _operator(path: Path, tbl: dict, data: dict | None = None) -> OperatorPolicy:
    """`data` is the whole file, read only to check handle_aliases against the
    crew; a caller holding the table alone passes None and gets the same check
    against the card directory."""
    _refuse_unknown(path, "operator", tbl,
                    {"name", "notes_prefix", "repository_aliases", "vocabulary_aliases",
                     "ignore_handles", "handle_aliases"})
    name = tbl.get("name", "operator")
    if type(name) is not str or not _OPERATOR_NAME.fullmatch(name):
        raise ConfigError(f"{path}: operator.name must be a lowercase handle like 'operator'")
    notes = tbl.get("notes_prefix", "")
    if type(notes) is not str or (notes and not _NOTES_PREFIX.fullmatch(notes)):
        raise ConfigError(f"{path}: operator.notes_prefix must be a lowercase identifier")
    aliases = tbl.get("repository_aliases", {})
    if (not isinstance(aliases, dict) or not all(
            type(k) is str and type(v) is str and _REPO_SLUG.fullmatch(k) and _REPO_SLUG.fullmatch(v)
            for k, v in aliases.items())):
        raise ConfigError(f"{path}: operator.repository_aliases must map owner/repo to owner/repo")
    for key in aliases:
        if key.casefold() == QUIPU_REPO:
            raise ConfigError(f"{path}: operator.repository_aliases cannot redirect protected repository {key!r}")
    vocab = tbl.get("vocabulary_aliases", [])
    if (not isinstance(vocab, list) or not all(
            type(iri) is str and re.fullmatch(r"https?://[^\s<>\"{}|^`\\]+[#/]", iri) for iri in vocab)):
        raise ConfigError(f"{path}: operator.vocabulary_aliases must be namespace IRIs ending in # or /")
    ignore = tbl.get("ignore_handles", [])
    if not isinstance(ignore, list) or not all(
            type(h) is str and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", h) for h in ignore):
        raise ConfigError(f"{path}: operator.ignore_handles must be lowercase handles")
    handles = tbl.get("handle_aliases", [])
    if not isinstance(handles, list) or not all(
            type(h) is str and _OPERATOR_NAME.fullmatch(h) for h in handles):
        raise ConfigError(f"{path}: operator.handle_aliases must be lowercase handles like 'operator'")
    # An alias makes every reader treat that handle's asks as the operator's,
    # so a name that also means "not the operator" or a crew member would hand
    # one person's work to the other. Refuse rather than pick a winner.
    if name in handles or len(set(handles)) != len(handles):
        raise ConfigError(f"{path}: operator.handle_aliases must not repeat operator.name or each other")
    both = sorted(set(handles) & set(ignore))
    if both:
        raise ConfigError(f"{path}: operator.handle_aliases {both} also listed in "
                          "operator.ignore_handles; a handle cannot be the operator and not")
    if handles:
        crew = sorted(set(handles) & _crew_names(path, data or {}))
        if crew:
            raise ConfigError(f"{path}: operator.handle_aliases {crew} name a crew member; "
                              "an alias must be the operator's own handle")
    return OperatorPolicy(name=name, notes_prefix=notes,
                          repository_aliases=tuple(sorted(aliases.items())),
                          vocabulary_aliases=tuple(vocab), ignore_handles=tuple(ignore),
                          handle_aliases=tuple(handles))


def _inbox_operators(path: Path, tbl: dict) -> tuple[str, ...]:
    names = tbl.get("operators", [])
    if (not isinstance(names, list)
            or not all(isinstance(n, str) and n.strip() for n in names)):
        raise ConfigError(f"{path}: inbox.operators must be a list of names")
    return tuple(n.strip() for n in names)


def _jobs_scheduler(path: Path, tbl: dict) -> str:
    _refuse_unknown(path, "jobs", tbl, {"scheduler", "graph", "timed_files"})
    scheduler = tbl.get("scheduler", "local")
    if not isinstance(scheduler, str) or scheduler not in {"local", "chaski"}:
        raise ConfigError(f"{path}: jobs.scheduler must be 'local' or 'chaski'")
    return scheduler


def _jobs_graph(path: Path, tbl: dict) -> str:
    graph = tbl.get("graph", "")
    if not isinstance(graph, str) or (graph and not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9+.-]*:[^\s<>\"{}|^`\\]+", graph)):
        raise ConfigError(f"{path}: jobs.graph must be an absolute IRI (e.g. urn:example:jobs)")
    return graph


def _jobs_timed_files(path: Path, tbl: dict) -> str:
    mode = tbl.get("timed_files", "refuse")
    if mode not in ("refuse", "migrate"):
        raise ConfigError(f"{path}: jobs.timed_files must be 'refuse' or 'migrate'")
    return mode


def _dream(path: Path, tbl: dict) -> DreamPolicy:
    _refuse_unknown(path, "dream", tbl, _DREAM_KEYS)
    enabled = tbl.get("enabled", False)
    interval = tbl.get("interval_minutes", DreamPolicy.interval_minutes)
    headroom = tbl.get("min_headroom_pct", DreamPolicy.min_headroom_pct)
    domains = tbl.get("domains", list(DreamPolicy.domains))
    if not isinstance(enabled, bool):
        raise ConfigError(f"{path}: dream.enabled must be a boolean")
    for key, value in (("interval_minutes", interval),
                       ("min_headroom_pct", headroom)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError(f"{path}: dream.{key} must be a positive integer")
    if headroom > 100:
        raise ConfigError(f"{path}: dream.min_headroom_pct must be 1-100")
    if (not isinstance(domains, list) or not domains
            or any(not isinstance(x, str) or not x.strip() for x in domains)):
        raise ConfigError(f"{path}: dream.domains must be a non-empty string array")
    lead_stop = tbl.get("lead_stop", False)
    priority = tbl.get("priority", 1)
    lanes = tbl.get("lanes", {})
    if type(lead_stop) is not bool:
        raise ConfigError(f"{path}: dream.lead_stop must be a boolean")
    if type(priority) is not int or not 0 <= priority <= 4:
        raise ConfigError(f"{path}: dream.priority must be 0-4")
    if not isinstance(lanes, dict):
        raise ConfigError(f"{path}: dream.lanes must be a table")
    rotations = {}
    for name, lane in lanes.items():
        if not isinstance(lane, dict) or set(lane) != {"domains"}:
            raise ConfigError(f"{path}: dream.lanes.{name} requires only domains")
        rotation = lane["domains"]
        if (not isinstance(rotation, list) or not rotation
                or any(not isinstance(x, str) or not x.strip() for x in rotation)):
            raise ConfigError(f"{path}: dream.lanes.{name}.domains must be a non-empty string array")
        rotations[name] = tuple(x.strip() for x in rotation)
    label = tbl.get("class_label", DreamPolicy.class_label)
    if not isinstance(label, str) or not label.strip() or "," in label:
        raise ConfigError(f"{path}: dream.class_label must be a non-empty single label")
    return DreamPolicy(lead_stop=lead_stop, priority=priority, lanes=rotations,
                       class_label=label.strip(), enabled=enabled, interval_minutes=interval,
                       min_headroom_pct=headroom,
                       domains=tuple(x.strip() for x in domains),
                       sprint=_dream_sprint(path, tbl.get("sprint", {})))


def _dream_sprint(path: Path, tbl) -> "SprintPolicy":
    from .dream import SprintPolicy
    if not isinstance(tbl, dict):
        raise ConfigError(f"{path}: dream.sprint must be a table")
    _refuse_unknown(path, "dream.sprint", tbl, _SPRINT_KEYS)
    d = SprintPolicy()
    enabled = tbl.get("enabled", d.enabled)
    pct = tbl.get("pct", d.pct)
    length = tbl.get("length_hours", d.length_hours)
    lanes = tbl.get("lanes", list(d.lanes))
    if type(enabled) is not bool:
        raise ConfigError(f"{path}: dream.sprint.enabled must be a boolean")
    for key in ("provider", "window"):
        value = tbl.get(key, getattr(d, key))
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path}: dream.sprint.{key} must be a non-empty string")
    admin = tbl.get("administrator", d.administrator)
    if not isinstance(admin, str):
        raise ConfigError(f"{path}: dream.sprint.administrator must be a string")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not 0 < pct <= 100:
        raise ConfigError(f"{path}: dream.sprint.pct must be a number in (0, 100]")
    if type(length) is not int or length < 1:
        raise ConfigError(f"{path}: dream.sprint.length_hours must be a positive integer")
    if (not isinstance(lanes, list)
            or any(not isinstance(x, str) or not x.strip() for x in lanes)):
        raise ConfigError(f"{path}: dream.sprint.lanes must be a string array")
    weekly = tbl.get("weekly", False)
    podcast = tbl.get("podcast_to", "")
    if type(weekly) is not bool or not isinstance(podcast, str):
        raise ConfigError(f"{path}: dream.sprint requires boolean weekly and string podcast_to")
    if weekly and (not podcast.strip() or length != 168 or tbl.get("window", d.window) != "seven_day"
                   or "provider" in tbl or "pct" in tbl):
        raise ConfigError(f"{path}: weekly sprint needs podcast_to and a seven_day window "
                          "of 168 hours. Use codex_pct and claude_pct instead of provider/pct")
    thresholds = {}
    for key in ("codex_pct", "claude_pct"):
        value = tbl.get(key, getattr(d, key))
        if type(value) not in (int, float) or not 0 < value <= 100:
            raise ConfigError(f"{path}: dream.sprint.{key} must be a number in (0, 100]")
        thresholds[key] = float(value)
    drain = tbl.get("drain_pct", {})
    if (not isinstance(drain, dict) or drain.keys() - {"codex", "claude"}
            or any(type(v) not in (int, float) or not 0 < v <= 100 for v in drain.values())
            or (drain and not weekly)):
        raise ConfigError(f"{path}: dream.sprint.drain_pct needs weekly and harness percentages in (0, 100]")
    for key in ("keep", "retro"):
        names = tbl.get(key, [])
        if (not isinstance(names, list) or any(not isinstance(n, str) or not n.strip()
                or "/" in n or n != n.strip() for n in names)):
            raise ConfigError(f"{path}: dream.sprint.{key} must be an array of names")
        thresholds[key] = tuple(dict.fromkeys(names))
    hours = tbl.get("drain_notice_hours", d.drain_notice_hours)
    if type(hours) is not int or hours < 1:
        raise ConfigError(f"{path}: dream.sprint.drain_notice_hours must be a positive integer")
    maximum = tbl.get("priority_max", d.priority_max)
    wait = tbl.get("retro_wait_minutes", d.retro_wait_minutes)
    if type(maximum) is not int or maximum not in range(5) or type(wait) is not int or wait < 1:
        raise ConfigError(f"{path}: dream.sprint needs priority_max 0..4 and positive retro_wait_minutes")
    return SprintPolicy(drain_notice_hours=hours, drain_pct=drain, priority_max=maximum, retro_wait_minutes=wait,
                        weekly=weekly, podcast_to=podcast.strip(), **thresholds,
                        enabled=enabled, provider=tbl.get("provider", d.provider).strip(),
                        window=tbl.get("window", d.window).strip(), pct=float(pct),
                        length_hours=length, lanes=tuple(x.strip() for x in lanes),
                        administrator=admin.strip())


def _cycle_advice(path: Path, tbl: dict) -> CycleAdvicePolicy:
    _refuse_unknown(path, "cycle_advice", tbl, _CYCLE_ADVICE_KEYS)
    out = {}
    for key, default in vars(CycleAdvicePolicy()).items():
        value = tbl.get(key, default)
        if key == 'model_cache_ttl_seconds':
            if (not isinstance(value, dict) or any(
                    not isinstance(pattern, str) or not pattern.strip()
                    or type(seconds) is not int or seconds <= 0
                    for pattern, seconds in value.items())):
                raise ConfigError(f"{path}: cycle_advice.{key} needs model-pattern = positive integer seconds")
            out[key] = dict(value)
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(f"{path}: cycle_advice.{key} must be a non-negative number")
        if isinstance(default, int) and not isinstance(value, int):
            raise ConfigError(f"{path}: cycle_advice.{key} must be an integer")
        if key in ("keep_at", "cycle_below") and value > 1:
            raise ConfigError(f"{path}: cycle_advice.{key} must be 0-1")
        out[key] = value
    return CycleAdvicePolicy(**out)


def _harness(path: Path, tbl: dict,
             declared: set[str] | None = None
             ) -> tuple[str | None, dict[str, str], dict[str, str]]:
    """[harness] — which agent PROGRAM, for cards that do not say.

        [harness]
        default = "codex"

        [harness.by_role]
        lead = "claude"
        administrator = "claude"

    WHY NOT `[roles.<name>] harness = …`, which is where a reader looks first:
    that table is the deployment's TRAIT VOCABULARY, its axis names are validated
    against the ontology, and a seventh key there is a typo rather than an
    extension (_roles). Launch config is not a trait — it does not compose, does
    not stack, and has nothing to rank — so mixing it in would mean either
    loosening that validation for everything or special-casing one key. A
    separate table costs one heading and keeps both meanings intact.

    BOTH HALVES ARE VALIDATED, and each catches a different silent failure:

      the harness NAME, against what this build implements. A typo in
      `default` moves EVERY card in the fleet onto a program that does not
      exist, and without this the first symptom is `st agent new` refusing agent by
      agent with UnknownHarness — a fleet-wide config error reported as a
      per-agent launch failure.

      the ROLE NAME, against the built-in three plus whatever [roles.*]
      declares. `[harness.by_role] leed = "codex"` would otherwise be accepted,
      apply to nobody, and read as done — the silently-dropped key this whole
      file refuses to have.
    """
    from . import harness as harness_mod
    from .tier import VALID_ROLES
    _refuse_unknown(path, "harness", tbl, _HARNESS_KEYS)
    known = sorted(h.name for h in harness_mod.all_harnesses())

    def _named(where: str, value) -> str:
        if not isinstance(value, str):
            raise ConfigError(f"{path}: [{where}] must be a harness name (a string), "
                              f"got {type(value).__name__}")
        if value not in known:
            raise ConfigError(
                f"{path}: [{where}] = {value!r} is not a harness this build "
                f"implements; known: {', '.join(known)}. Refusing to default the "
                f"fleet onto a program that cannot be launched.")
        return value

    default = tbl.get("default")
    default = _named("harness] default", default) if default is not None else None

    allowed = set(VALID_ROLES) | set(declared or ())

    def _role_map(key: str) -> dict[str, str]:
        raw = tbl.get(key, {})
        if not isinstance(raw, dict):
            raise ConfigError(f"{path}: [harness.{key}] must be a table, got "
                              f"{type(raw).__name__}")
        out: dict[str, str] = {}
        for role, value in raw.items():
            if role not in allowed:
                raise ConfigError(
                    f"{path}: [harness.{key}] {role!r} is not a role this deployment "
                    f"has; roles: {', '.join(sorted(allowed))}. Declare it as "
                    f"[roles.{role}] to use it here — a rule for a role nobody has "
                    f"applies to nobody and reads as applied.")
            out[role] = _named(f"harness.{key}] {role}", value)
        return out

    return default, _role_map("by_role"), _role_map("required_by_role")


def _memory(path: Path, table: dict) -> dict:
    from .memory_lifecycle import parse
    try:
        return parse(table)
    except ValueError as exc:
        raise ConfigError(f'{path}: {exc}') from None


def _accounts(path: Path, table: dict) -> dict:
    from . import accounts
    try:
        return accounts.parse(table)
    except (accounts.AccountError, GovernorError) as exc:
        raise ConfigError(f'{path}: {exc}') from None


def _model(path: Path, tbl: dict, declared: set[str] | None = None) -> tuple:
    """[model] — which MODEL, for cards that do not say.

        [model]
        default = "gpt-5.6-terra"

        [model.by_role]
        administrator = "gpt-5.6-terra"
        worker = "gpt-5.6-luna"

    Deliberately the same shape, the same precedence and the same table position
    as [harness], because it is the same question one axis over — harness picks
    the PROGRAM, model picks what that program runs. A reader who has learned one
    has learned the other, and `[roles.<name>] model = …` is refused here for the
    reason spelled out in _harness: that table is the trait vocabulary.

    ONE HALF IS VALIDATED, AND THE ASYMMETRY IS THE POINT:

      the ROLE name, exactly as _harness does. `[model.by_role] wrker = "…"` must
      not be accepted, apply to nobody and read as applied.

      the MODEL name is NOT checked against a list, and must not be. Slugs are
      the PROVIDER's vocabulary — `gpt-5.6-terra` and `claude-opus-5` are minted
      and retired on their schedule, not on shantytown's. A build-time allowlist
      would refuse a model released after the installed version and be wrong in
      the direction that BLOCKS WORK, which is the worse direction for a knob
      whose failure is otherwise loud: a bad slug is rejected by the harness
      itself, at launch, naming the model. Compare harness, where the name space
      IS this build's (all_harnesses()) and an unknown one is unlaunchable — so
      validating there is checkable and refusing here would be guessing.
    """
    from .tier import VALID_ROLES
    _refuse_unknown(path, "model", tbl, _MODEL_KEYS)

    def _slug(where: str, value) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path}: [{where}] must be a model name (a "
                              f"non-empty string), got {value!r}")
        return value

    default = tbl.get("default")
    default = _slug("model] default", default) if default is not None else None

    raw = tbl.get("by_role", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: [model.by_role] must be a table, got "
                          f"{type(raw).__name__}")
    allowed = set(VALID_ROLES) | set(declared or ())
    by_role: dict[str, str] = {}
    for role, value in raw.items():
        if role not in allowed:
            raise ConfigError(
                f"{path}: [model.by_role] {role!r} is not a role this deployment "
                f"has; roles: {', '.join(sorted(allowed))}. Declare it as "
                f"[roles.{role}] to use it here — a rule for a role nobody has "
                f"applies to nobody and reads as applied.")
        by_role[role] = _slug(f"model.by_role] {role}", value)

    # THE FALLBACK HALF. Same shape, same precedence, same validation asymmetry —
    # the role name is checked against this deployment's roles, the model slug is
    # not checked against anything, for the reason spelled out above.
    #
    # It is a SEPARATE key rather than a list under `default` because the two
    # answer different questions and are read at different moments: `default` is
    # what a card runs, `fallback` is where it goes when that model says no. A
    # list would make "which one am I on right now" a matter of position, and the
    # thing reading it is a supervisor acting unattended on a limited agent.
    fallback = tbl.get("fallback")
    fallback = _slug("model] fallback", fallback) if fallback is not None else None
    raw_fb = tbl.get("fallback_by_role", {})
    if not isinstance(raw_fb, dict):
        raise ConfigError(f"{path}: [model.fallback_by_role] must be a table, "
                          f"got {type(raw_fb).__name__}")
    fallback_by_role: dict[str, str] = {}
    for role, value in raw_fb.items():
        if role not in allowed:
            raise ConfigError(
                f"{path}: [model.fallback_by_role] {role!r} is not a role this "
                f"deployment has; roles: {', '.join(sorted(allowed))}. Declare "
                f"it as [roles.{role}] to use it here — a rule for a role "
                f"nobody has applies to nobody and reads as applied.")
        fallback_by_role[role] = _slug(f"model.fallback_by_role] {role}", value)
    return default, by_role, fallback, fallback_by_role


def _session_budget(path: Path, tbl: dict) -> SessionLimits:
    """[session_budget] — the per-session ceiling (aegis-xxae9).

    Same split as _governor for the same reason: session_budget.py owns what a
    valid limit IS, this function owns putting the file name on the complaint.
    """
    try:
        return session_budget_mod.parse(tbl)
    except session_budget_mod.BudgetError as e:
        raise ConfigError(f"{path}: {e}") from e


def _hostmem(path: Path, tbl: dict) -> HostMemLimits:
    """[hostmem] — the physical admission floor (aegis-do672).

    Same split as _governor and _session_budget: hostmem.py owns what a valid floor
    IS, this function owns putting the file name on the complaint.
    """
    try:
        return hostmem_mod.parse(tbl)
    except hostmem_mod.HostMemError as e:
        raise ConfigError(f"{path}: {e}") from e


def _pressure(path: Path, data: dict, table: str) -> HostCpuLimits:
    """[hostcpu] and [hostio]: hostcpu.py owns what a valid limit is, as for [hostmem]."""
    try:
        return hostcpu_mod.parse(_table(path, data, table), table)
    except hostcpu_mod.HostCpuError as e:
        raise ConfigError(f"{path}: {e}") from e


def _governor(path: Path, tbl: dict) -> GovernorPolicy:
    """[governor] — the usage tiers (aegis-hdqej).

    The VALIDATION lives in governor.py, next to the thing it describes; this
    function's whole job is to put the FILE NAME on the error. That split is
    deliberate: `ConfigError` promises to name where to edit, and a
    `GovernorError` escaping raw would tell an operator their tier is wrong
    without telling them which of several possible files it is in.
    """
    try:
        return governor_mod.parse(tbl)
    except governor_mod.GovernorError as e:
        raise ConfigError(f"{path}: {e}") from e


def _roles(path: Path, tbl: dict) -> dict[str, dict[str, list[str]]]:
    """[roles.<name>] — a role as its TRAIT VALUES (GitHub #37).

        [roles.advisor]
        attachment = "unattached"
        workIntake = ["consulted"]

    AXIS NAMES ARE VALIDATED, unlike [env]'s keys: this table's vocabulary is the
    ontology's six axes and a seventh is a typo, not an extension. A dropped
    `attachement` would leave an advisor silently inside the reporting tree — the
    exact failure the trait model exists to remove — so it refuses and names the
    axes. VALUES are not validated against a fixed list, because the value sets are
    the deployment's to extend; an unknown value simply never matches a rule.
    """
    from .traits import AXES, canonical_axis
    out: dict[str, dict[str, list[str]]] = {}
    for role, axes in tbl.items():
        if not isinstance(axes, dict):
            raise ConfigError(f"{path}: [roles.{role}] must be a table of axes, got "
                              f"{type(axes).__name__}")
        got: dict[str, list[str]] = {}
        for axis, val in axes.items():
            canon = canonical_axis(axis)
            if canon not in AXES:
                raise ConfigError(
                    f"{path}: [roles.{role}] unknown trait axis {axis!r}; the axes "
                    f"are: {', '.join(sorted(AXES))}")
            if isinstance(val, str):
                got[canon] = [val]
            elif isinstance(val, list) and all(isinstance(v, str) for v in val):
                got[canon] = list(val)
            else:
                raise ConfigError(
                    f"{path}: [roles.{role}] {axis} must be a string or a list of "
                    f"strings, got {type(val).__name__}")
        out[role] = got
    return out


def _precedence(path: Path, tbl: dict) -> dict[tuple[str, str], int]:
    """[precedence.<axis>] — which value wins when stacked roles conflict.

        [precedence.scope]
        fleet-wide = 3
        domain-scoped = 2
        single-task = 1

    Per AXIS VALUE, not per role: a role that is specific on one axis and generic on
    another gets misranked by a single per-role number, and this is the form that
    matches what "most-specific wins" actually means. Declaring it at all is
    OPTIONAL — with no ranks, a conflicting stack refuses (traits.AmbiguousTrait)
    rather than st picking a winner, which is the whole point.
    """
    from .traits import AXES
    out: dict[tuple[str, str], int] = {}
    for axis, values in tbl.items():
        if axis not in AXES:
            raise ConfigError(f"{path}: [precedence.{axis}] is not a trait axis; "
                              f"the axes are: {', '.join(sorted(AXES))}")
        if not isinstance(values, dict):
            raise ConfigError(f"{path}: [precedence.{axis}] must be a table of "
                              f"value = rank, got {type(values).__name__}")
        for value, rank in values.items():
            if isinstance(rank, bool) or not isinstance(rank, int):
                raise ConfigError(
                    f"{path}: [precedence.{axis}] {value} must be an integer rank "
                    f"(higher wins), got {type(rank).__name__}")
            out[(axis, value)] = rank
    return out


def _env(path: Path, tbl: dict) -> dict[str, str]:
    """[env] — the plumbing values env.json used to hold (aegis-8calr).

    NO KEY VALIDATION (see Config.env): the set is open. What IS validated is the
    SHAPE of each value, because the one mistake this table invites is writing a
    table or a list where a string belongs —

        [env]
        QUIPU_SERVER = { host = "graph.example", port = 8000 }   # refused

    — and the consumer of that value is `os.environ`-shaped, so it would either
    stringify into nonsense or blow up far from the file that caused it. Booleans
    and numbers ARE accepted and stringified: `true` and `1` are what an operator
    will write, and refusing them would be pedantry about a value that has exactly
    one honest rendering.
    """
    out: dict[str, str] = {}
    for k, v in tbl.items():
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, (str, int, float)):
            out[k] = str(v)
        else:
            raise ConfigError(
                f"{path}: [env] {k} must be a string (or a number/bool), got "
                f"{type(v).__name__}. Every value here is also settable as an "
                f"environment variable, so it has to be one string.")
    return out


def _host_sync_version(path: Path, tbl: dict) -> int:
    value = tbl.get("min_sync_version", 1)
    if type(value) is not int or value < 1:
        raise ConfigError(f"{path}: [host] min_sync_version must be a positive integer")
    return value


def _host_name(path: Path, tbl: dict) -> str | None:
    """[host] name — this deployment's own rig host (aegis-5du1bz).

    DECLARED, like the tmux socket, and for the same reason. The value is an
    identity the graph and the cards are keyed on, so it must not depend on which
    machine or container happens to evaluate it. An empty string reads as unset.
    """
    _refuse_unknown(path, "host", tbl, _HOST_KEYS)
    v = tbl.get("name")
    if v is None:
        return None
    if not isinstance(v, str):
        raise ConfigError(f"{path}: [host] name must be a string, got "
                          f"{type(v).__name__}")
    return v.strip() or None


def _host_admission_owner(path: Path, tbl: dict) -> str | None:
    value = tbl.get("admission_owner")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: [host] admission_owner must be a non-empty string")
    owner = value.strip()
    if owner not in {_host_name(path, tbl), *_host_peers(path, tbl)}:
        raise ConfigError(f"{path}: [host] admission_owner must name this host or a declared peer")
    return owner


def _host_admission_hold_seconds(path: Path, tbl: dict) -> int:
    value = tbl.get("admission_hold_seconds", 120)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{path}: [host] admission_hold_seconds must be a positive integer number of seconds")
    return value


def _host_census_max_age(path: Path, tbl: dict) -> int:
    value = tbl.get("peer_census_max_age", 6 * 60 * 60)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{path}: [host] peer_census_max_age must be a positive "
                          "integer number of seconds")
    return value


def _host_peers(path: Path, tbl: dict) -> dict:
    """[host.peers.<name>] — how to reach each OTHER host's st (aegis-5du1bz).

        [host.peers.example]
        ssh  = "operator@host.example"
        root = "/opt/st/.shanty"

    Both keys are required: the relay is `ssh <ssh> st --root <root> inbox …`,
    and a peer missing either half is a peer that cannot be reached, which is
    worse than one that is not declared because it looks configured.
    """
    peers = tbl.get("peers")
    if peers is None:
        return {}
    if not isinstance(peers, dict):
        raise ConfigError(f"{path}: [host.peers] must be a table of tables")
    out = {}
    for name, spec in peers.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"{path}: [host.peers.{name}] must be a table")
        _refuse_unknown(path, f"host.peers.{name}", spec, _HOST_PEER_KEYS)
        ssh, root = spec.get("ssh"), spec.get("root")
        for k, v in (("ssh", ssh), ("root", root)):
            if not isinstance(v, str) or not v.strip():
                raise ConfigError(f"{path}: [host.peers.{name}] {k} must be a "
                                  f"non-empty string")
        out[name] = HostPeer(name=name, ssh=ssh.strip(), root=root.strip())
    return out


def _tmux_socket(path: Path, tbl: dict) -> str | None:
    """[tmux] socket — folded in from `settings/tmux-socket` (aegis-8calr).

    Still DECLARED rather than inferred from the ambient $TMUX, which is the whole
    argument in tmux.py: an env var is what an operator's shell happens to hold,
    and a fleet whose identity changes depending on which pane you ran a command
    from is the bug that made every agent report DOWN. Folding the one-line file
    into the config changes WHERE it is declared, not that it is.
    """
    _refuse_unknown(path, "tmux", tbl, _TMUX_KEYS)
    v = tbl.get("socket")
    if v is None:
        return None
    if not isinstance(v, str):
        raise ConfigError(f"{path}: [tmux] socket must be a string, got "
                          f"{type(v).__name__}")
    return v.strip() or None


def _crew_list(path: Path, mode: str, spec) -> list[str]:
    """`[modes.<name>] crew = [...]` -> the selector list.

    Selectors are VALIDATED here as shapes (`*`, a role, or a bare name), not
    against the live registry: a mode may legitimately name an agent whose card
    does not exist yet (a config is written before a crew is hired). Whether a
    named agent EXISTS is resolve_crew's question, and it answers it against the
    roster it was handed rather than guessing here.
    """
    if not isinstance(spec, dict):
        raise ConfigError(f"{path}: [modes.{mode}] must be a table with a `crew` "
                          f"list, got {type(spec).__name__}")
    _refuse_unknown(path, f"modes.{mode}", spec, {"crew"})
    crew = spec.get("crew")
    if crew is None:
        raise ConfigError(f"{path}: [modes.{mode}] has no `crew` list — a mode that "
                          f"selects nobody would start nothing and report success")
    if isinstance(crew, str) or not isinstance(crew, list):
        raise ConfigError(f"{path}: [modes.{mode}] crew must be a LIST of strings "
                          f"(e.g. crew = [\"administrator\", \"lead\"]), got "
                          f"{type(crew).__name__}")
    out: list[str] = []
    for item in crew:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{path}: [modes.{mode}] crew entries must be non-empty "
                              f"strings; got {item!r}")
        out.append(item.strip())
    if not out:
        raise ConfigError(f"{path}: [modes.{mode}] crew is EMPTY — a mode that selects "
                          f"nobody would start nothing and report success")
    return out


# The card fields a human may DECLARE. `pane` is included but optional — omitted,
# it is generated (tier.pane_for), which is the whole point of that change.
_CREW_KEYS = {"role", "reports_to", "pane", "workspace", "workspace_source",
              "model", "harness", "account", "auto_failover", "dangerous", "retired", "chrome", "harness_options"}


def _crew(path: Path, tbl: dict, declared: set[str] | None = None) -> dict:
    """[crew.<name>] -> Agent, a HUMAN-AUTHORED registry (GitHub #11).

    A legitimate source of truth, not a cache: a deployment with no ontology and
    no interest in one declares its crew here and is done. That is why the keys
    are the card's own fields rather than a reduced subset — a source of truth you
    cannot express your whole fleet in is a projection wearing a different hat.

    Validated the same way everything else in this file is: an unknown key is
    REFUSED, because a silently-dropped `workspace` is an agent launched in the
    wrong directory with no error anywhere.

    `declared` is the set of role names `[roles.*]` declares in the SAME FILE
    (GitHub #37). Without it this gate read `role not in VALID_ROLES`, and that
    was the last place the closed enum still decided what may exist: a deployment
    could declare `[roles.advisor]` and then be REFUSED for assigning it to a crew
    member three lines further down, while `st fleet roles set <agent> advisor` — which
    goes through the catalog — succeeded. Two paths to one fact, disagreeing, and
    the file-authored one lost.

    `None` means "nobody passed the roles table" and falls back to the built-in
    three, which is what a caller constructing a crew with no config gets. That is
    a degradation to the previous behaviour, never to a wider one.
    """
    from .tier import VALID_ROLES, pane_for
    allowed = set(VALID_ROLES) | set(declared or ())
    out: dict[str, Agent] = {}
    for name, spec in tbl.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"{path}: [crew.{name}] must be a table, got "
                              f"{type(spec).__name__}")
        if job_names.is_plain(name):
            raise ConfigError(f"{path}: [crew.{name}] has the shape of a job name "
                              "(<word>-<6 hex>); give the crew member another name")
        _refuse_unknown(path, f"crew.{name}", spec, _CREW_KEYS)
        role = spec.get("role", "worker")
        if role not in allowed:
            raise ConfigError(
                f"{path}: [crew.{name}] role = {role!r} is not one of "
                f"{', '.join(sorted(allowed))}. Declare it as [roles.{role}] in "
                f"this file to use it here.")
        for flag in ("dangerous", "retired", "chrome", "auto_failover"):
            if flag in spec and not isinstance(spec[flag], bool):
                raise ConfigError(f"{path}: [crew.{name}] {flag} must be true or "
                                  f"false, got {spec[flag]!r}")
        from .harness_options import validate
        try:
            options = validate(spec.get("harness_options"))
        except ValueError as error:
            raise ConfigError(f"{path}: [crew.{name}] {error}") from error
        out[name] = Agent(
            name=name, role=role, reports_to=spec.get("reports_to"),
            harness_options=options,
            pane=spec.get("pane") or pane_for(name),
            workspace=spec.get("workspace"),
            workspace_source=spec.get("workspace_source"),
            model=spec.get("model"), harness=spec.get("harness"),
            account=spec.get("account"), auto_failover=spec.get("auto_failover"),
            dangerous=bool(spec.get("dangerous", False)),
            chrome=bool(spec.get("chrome", False)),
            # None when the TOML does not mention it (aegis-6hfmi) — a registry
            # entry that is silent about retirement must not clear one that the
            # card records. `retired = false` in the TOML still un-retires.
            retired=None if spec.get("retired") is None
            else bool(spec.get("retired")))
    return out


class TomlRegistry:
    """The Registry protocol over [crew.<name>] in shantytown.toml.

    THE THIRD IMPLEMENTATION, and the first one a human writes by hand. files is a
    projection (generated cards), quipu is a graph (needs a server); this is the
    deployment that wants neither — identity in the same file as the modes, in a
    format an operator can read and diff.

    READ-ONLY on purpose. `set` would mean rewriting a hand-authored, commented
    TOML from a dataclass, which loses every comment and reorders every table —
    so `roles set` against this registry refuses rather than quietly mangling the
    file it was pointed at. Edit the file; it is the source of truth.
    """

    def __init__(self, root):
        self._root = root

    def _crew(self) -> dict:
        return load(self._root).crew

    def get(self, name: str) -> Agent:
        crew = self._crew()
        if name not in crew:
            raise LookupError(
                f"no such agent: {name} (looked in [crew.{name}] of "
                f"{config_path(self._root)})")
        return crew[name]

    def all(self) -> Answer[list[Agent]]:
        crew = self._crew()
        if not crew:
            # EMPTY IS NOT NOBODY. A config with no [crew] table declares no crew
            # at all, which almost certainly means this registry was selected by
            # mistake — and returning [] would render an empty roster at exit 0,
            # the blank-answer failure this repo keeps paying for.
            raise LookupError(
                f"{config_path(self._root)} declares no [crew.<name>] tables, so "
                f"the toml registry has nothing to read. Declare the crew there, "
                f"or use --registry files/quipu.")
        return Answer.complete_read(
            sorted(crew.values(), key=lambda a: a.name),
            how=f"TomlRegistry: every [crew.<name>] in {config_path(self._root)}",
        )

    def empty_note(self) -> str | None:
        """None — and this registry earns it the same way FilesRegistry does, by
        making the ambiguous case impossible: `all()` RAISES when no [crew] table
        is declared, so an empty list can never be returned at all. There is no
        state in which "nobody exists" and "I looked in the wrong place" could
        arrive here as the same value."""
        return None

    def set(self, agent: Agent) -> None:
        raise LookupError(
            f"the toml registry is READ-ONLY: {config_path(self._root)} is "
            f"hand-authored, and rewriting it from a dataclass would drop every "
            f"comment and reorder every table. Edit it directly — it is the "
            f"source of truth.")


_FLEET_KEYS = {"stood_down", "max_load_per_core", "admin_self_slots", "focus_epics",
               "critical_path_label", "ops_lane_label"}


_EPHEMERAL_KEYS = {"apply", "max_lifetime_minutes", "terminal_verifiers", "pool", "foreground_signal", "mini", "forge_by_repo", "forge_hold_labels", "publication_items", "board_binding", "task_publish_first", "receipt_title_kept", "recruit", "review_handoff", "forge_token_ref", "forgejo_token_ref", "forge_review_token_ref", "max_agents", "lifetime_minutes", "max_turns", "max_context_k",
                   "max_context_k_override",
                   "merge_spacing_minutes", "unattended", "require_verified_identity", "unattended_uid_ready", "recruitment_launch_ready", "harness_by_job", "model_by_harness",
                   "verdict_graph", "verdict_signer", "verdict_key", "review_only", "lane_release", "jobs", "limits", "repo_limits",
                   "job_servers", "review_enqueue_enabled", "review_enqueue_command",
                   "review_enqueue_attended_uid", "review_enqueue_attended_dir",
                   "max_agents_by_harness", "track_shares", "queue_ttl_minutes", "queue_age_limit_hours", "priority_slots", "stranded_grace_minutes",
                   "unread_tell_minutes", "unread_joint_minutes", "unread_joint_count",
                   "unread_settle_minutes", "queue_drop_warning_hours",
                   "runtime_warn_percent", "runtime_grace_minutes",
                   "disk_floor_gb", "disk_path", "cache_before_spawn", "cache_target_gb", "tool_cache_margin_gb", "test_workers",
                   "tool_cache_temp_globs", "tool_cache_allowed_roots", "scratch_reap",
                   "scratch_parent", "scratch_jobs", "scratch_min_free_gb", "part_label", "cpu_weight", "cpu_quota_percent", "build_root", "build_idle_minutes",
                   "build_stuck_minutes", "build_headroom_gb", "release_bots", "queue_jump_label", "queue_jump_priority", "names", "plain_names", "legacy_job_wakes", "paused_agents", "spawn_roles", "ssh_gates"}
EPHEMERAL_JOBS = ("review", "merge", "triage", "task", "apply")


def _ephemeral(path: Path, tbl: dict) -> Ephemeral:
    _refuse_unknown(path, "ephemeral", tbl, _EPHEMERAL_KEYS)
    values = {"declared_bounds": tuple(k for k in ("lifetime_minutes", "max_turns") if k in tbl),
              "declared": bool(tbl)}
    maximum = tbl.get("max_lifetime_minutes", 360)
    if type(maximum) is not int or not 1 <= maximum <= 360:
        raise ConfigError(f"{path}: ephemeral.max_lifetime_minutes must be an integer in 1..360")
    values["max_lifetime_minutes"] = maximum
    scopes = tbl.get("terminal_verifiers", {})
    if not isinstance(scopes, dict):
        raise ConfigError(f"{path}: ephemeral.terminal_verifiers must be a table")
    for item, scope in scopes.items():
        if (not item.strip() or not isinstance(scope, dict)
                or set(scope) != {"adapter", "spec", "end"}
                or type(scope["end"]) is not int or scope["end"] <= 0
                or any(not isinstance(scope[k], str)
                       or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", scope[k])
                       for k in ("adapter", "spec"))):
            raise ConfigError(f"{path}: invalid ephemeral.terminal_verifiers entry")
    values["terminal_verifiers"] = scopes
    from .mini_dispatch import configuration
    try:
        values['mini'] = configuration(tbl.get('mini', {}))
    except ValueError as error:
        raise ConfigError(f'{path}: ephemeral.{error}') from error
    from . import job_apply_attended
    try:
        values["apply"] = job_apply_attended.configuration(tbl["apply"]) if "apply" in tbl else {}
    except ValueError as error:
        raise ConfigError(f"{path}: ephemeral.{error}") from error
    publish_first = tbl.get('task_publish_first', True)
    if type(publish_first) is not bool:
        raise ConfigError(f'{path}: ephemeral.task_publish_first must be true or false')
    values['task_publish_first'] = publish_first
    title_kept = tbl.get('receipt_title_kept', False)
    if type(title_kept) is not bool:
        raise ConfigError(f'{path}: ephemeral.receipt_title_kept must be true or false')
    values['receipt_title_kept'] = title_kept
    if type(tbl.get('board_binding', False)) is not bool:
        raise ConfigError(f'{path}: ephemeral.board_binding must be true or false')
    values['board_binding'] = tbl.get('board_binding', False)
    if 'publication_items' in tbl:
        from . import publication_binding
        try:
            values['publication_items'] = publication_binding.configuration(tbl['publication_items'])
        except ValueError as error:
            raise ConfigError(f'{path}: ephemeral.publication_items: {error}') from error
    recruit = tbl.get('recruit', False)
    if type(recruit) is not bool:
        raise ConfigError(f'{path}: ephemeral.recruit must be true or false')
    values['recruit'] = recruit
    if type(tbl.get('review_handoff', False)) is not bool:
        raise ConfigError(f'{path}: ephemeral.review_handoff must be true or false')
    values['review_handoff'] = tbl.get('review_handoff', False)
    pool = _table(path, tbl, "pool")
    _refuse_unknown(path, "ephemeral.pool", pool, {
        "recruit_max_priority", "reserve", "ready_hauls", "ready_capacity", "require_ready_label",
    })
    if "require_ready_label" in pool:
        label = pool["require_ready_label"]
        if not isinstance(label, str) or not label.strip() or label != label.strip():
            raise ConfigError(f"{path}: ephemeral.pool.require_ready_label must be a nonempty, unpadded string")
        values["require_ready_label"] = label
    if "ready_capacity" in pool:
        from . import ready_capacity
        try:
            values["ready_capacity"] = ready_capacity.configuration(pool["ready_capacity"])
        except ValueError as error:
            raise ConfigError(f"{path}: ephemeral.pool.ready_capacity: {error}") from error
    values["ready_hauls"] = pool.get("ready_hauls", False)
    if type(values["ready_hauls"]) is not bool:
        raise ConfigError(f"{path}: ephemeral.pool.ready_hauls must be boolean")
    reserve = pool.get("reserve", 0)
    if type(reserve) is not int or reserve < 0:
        raise ConfigError(f"{path}: ephemeral.pool.reserve must be a nonnegative integer")
    values["recruit_reserve"] = reserve
    if "recruit_max_priority" in pool:
        ceiling = pool["recruit_max_priority"]
        if type(ceiling) is not int or not 0 <= ceiling <= 4:
            raise ConfigError(f"{path}: ephemeral.pool.recruit_max_priority must be 0..4")
        values["recruit_max_priority"] = ceiling
    if 'forgejo_token_ref' in tbl:
        from .deployment_values import deprecated
        deprecated('ephemeral.forgejo_token_ref', 'ephemeral.forge_token_ref')
    ref = tbl.get('forge_token_ref', tbl.get('forgejo_token_ref'))
    if ref is not None:
        from .accounts import validate_credential_ref, AccountError
        try:
            validate_credential_ref(ref, 'ephemeral.forge_token_ref')
        except AccountError as error:
            raise ConfigError(f'{path}: {error}') from None
    forges = tbl.get('forge_by_repo', {})
    if (not isinstance(forges, dict) or any(
            not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
            or kind not in providers.SUPPORTED for repo, kind in forges.items())):
        raise ConfigError(f"{path}: ephemeral.forge_by_repo requires owner/name = github or forgejo")
    values['forge_by_repo'] = dict(forges)
    holds = tbl.get('forge_hold_labels', {})
    if not isinstance(holds, dict):
        raise ConfigError(f"{path}: ephemeral.forge_hold_labels must be a repository table")
    for repo, labels in holds.items():
        if (not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo)
                or any(part in (".", "..") for part in repo.split("/"))
                or not isinstance(labels, list) or len(labels) not in (1, 2) or labels[0] != "hold"
                or not isinstance(labels[-1], str) or not labels[-1].strip()
                or labels[-1] != labels[-1].strip() or not labels[-1].isprintable()
                or len(labels) == 2 and labels[1].casefold() == "hold"):
            raise ConfigError(f"{path}: ephemeral.forge_hold_labels requires owner/name "
                              "and an array of hold and optionally one other label")
    values['forge_hold_labels'] = {repo: tuple(labels) for repo, labels in holds.items()}
    values['forge_token_ref'] = ref
    values['forgejo_token_ref'] = ref
    review_ref = tbl.get('forge_review_token_ref')
    if review_ref is not None:
        from .accounts import validate_credential_ref, AccountError
        try:
            validate_credential_ref(review_ref, 'ephemeral.forge_review_token_ref')
        except AccountError as error:
            raise ConfigError(f'{path}: {error}') from None
        # An env: reference lives in the controller's environment, which every
        # job it launches inherits unless something strips that one name.
        if review_ref.startswith('env:'):
            raise ConfigError(f'{path}: ephemeral.forge_review_token_ref must be a file: or '
                              'secret: reference, never env: (jobs inherit the environment)')
        if review_ref == ref:
            raise ConfigError(f'{path}: ephemeral.forge_review_token_ref must differ from '
                              'forge_token_ref (the job can read its own credential)')
        values['forge_review_token_ref'] = review_ref
    for key in ("runtime_warn_percent", "runtime_grace_minutes",
                "max_agents", "lifetime_minutes", "max_turns", "max_context_k",
                "merge_spacing_minutes", "queue_ttl_minutes", "queue_age_limit_hours",
                "unread_tell_minutes", "unread_joint_minutes", "unread_joint_count",
                "unread_settle_minutes", "queue_drop_warning_hours",
                "priority_slots", "stranded_grace_minutes", "disk_floor_gb", "scratch_min_free_gb", "tool_cache_margin_gb",
                "cache_target_gb", "test_workers", "cpu_weight", "cpu_quota_percent", "build_idle_minutes", "build_stuck_minutes", "build_headroom_gb"):
        value = tbl.get(key, getattr(Ephemeral, key))
        # Zero disables the selected lifetime or turn limit; context stays bounded.
        floor = 0 if key in ("runtime_grace_minutes", "max_agents", "merge_spacing_minutes", "queue_ttl_minutes",
                             "queue_age_limit_hours", "priority_slots", "stranded_grace_minutes",
                             "unread_tell_minutes", "unread_joint_minutes", "unread_joint_count",
                             "queue_drop_warning_hours",
                             "disk_floor_gb", "scratch_min_free_gb", "tool_cache_margin_gb", "test_workers", "cpu_weight", "cpu_quota_percent",
                             "lifetime_minutes",
                             "max_turns") else 1
        if isinstance(value, bool) or not isinstance(value, int) or value < floor:
            raise ConfigError(f"{path}: ephemeral.{key} must be an integer >= {floor}, "
                              f"got {value!r}")
        values[key] = value
    if values["runtime_warn_percent"] > 100:
        raise ConfigError(f"{path}: ephemeral.runtime_warn_percent must be <= 100")
    if values["priority_slots"] >= values["max_agents"] > 0:
        raise ConfigError(f"{path}: ephemeral.priority_slots must be below max_agents "
                          f"({values['max_agents']}), or ordinary work never runs; "
                          f"got {values['priority_slots']}")
    parent = tbl.get("scratch_parent", "")
    if not isinstance(parent, str):
        raise ConfigError(f"{path}: ephemeral.scratch_parent must be a string")
    values["scratch_parent"] = parent
    jobs = tbl.get("scratch_jobs", 0)
    if jobs not in ("", "all") and (type(jobs) is not int or jobs < 0):
        raise ConfigError(f"{path}: ephemeral.scratch_jobs must be empty, all or a nonnegative integer")
    values["scratch_jobs"] = jobs or 0
    values["scratch_reap"] = tbl.get("scratch_reap", Ephemeral.scratch_reap)
    if values["scratch_reap"] not in ("off", "list", "remove"):
        raise ConfigError(f"{path}: ephemeral.scratch_reap must be off, list or remove, "
                          f"got {values['scratch_reap']!r}")
    part_label = values["part_label"] = tbl.get("part_label", Ephemeral.part_label)
    # A comma would make two labels in the trackers that take a comma list.
    if (not isinstance(part_label, str) or len(part_label) > 100 or part_label != part_label.strip()
            or any(c in part_label for c in ",\r\n\0")):
        raise ConfigError(f"{path}: ephemeral.part_label must be one label or empty")
    if values["cpu_weight"] > 10000:
        raise ConfigError(f"{path}: ephemeral.cpu_weight must be at most 10000")
    if "foreground_signal" in tbl:
        signal = tbl["foreground_signal"]
        if not isinstance(signal, str) or not Path(signal).is_absolute():
            raise ConfigError(f"{path}: ephemeral.foreground_signal needs an absolute path")
        if values["max_agents"] > 1:
            raise ConfigError(f"{path}: foreground offload requires max_agents = 1 or 0")
        values["foreground_signal"] = signal
    names = tbl.get("names", [])
    if (not isinstance(names, list)
            or any(not isinstance(n, str) or not re.fullmatch(r"[a-z][a-z0-9]{1,15}", n)
                   for n in names)
            or len(set(names)) != len(names)):
        raise ConfigError(f"{path}: ephemeral.names must be a list of unique names "
                          "matching [a-z][a-z0-9]{1,15}")
    values["names"] = tuple(names)
    values["cache_before_spawn"] = tbl.get("cache_before_spawn", False)
    if not isinstance(values["cache_before_spawn"], bool):
        raise ConfigError(f"{path}: ephemeral.cache_before_spawn must be true or false")
    legacy = tbl.get("legacy_job_wakes", False)
    if not isinstance(legacy, bool):
        raise ConfigError(f"{path}: ephemeral.legacy_job_wakes must be true or false")
    values["legacy_job_wakes"] = legacy
    paused = tbl.get("paused_agents", [])
    if (not isinstance(paused, list)
            or any(not isinstance(n, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", n)
                   for n in paused)):
        raise ConfigError(f"{path}: ephemeral.paused_agents must be a list of agent names")
    values["paused_agents"] = tuple(paused)
    plain = tbl.get("plain_names", False)
    if not isinstance(plain, bool):
        raise ConfigError(f"{path}: ephemeral.plain_names must be true or false")
    if plain and (unknown := [n for n in names if n not in job_names.WORDS]):
        raise ConfigError(f"{path}: ephemeral.plain_names needs names from the built-in list, "
                          f"because a job is recognised by them: {', '.join(unknown)} is not in it")
    if plain and "names" in tbl and not names:
        raise ConfigError(f"{path}: ephemeral.plain_names needs a word, but names is empty; "
                          "remove names to use the whole built-in list")
    values["plain_names"] = plain
    bots = tbl.get("release_bots", list(Ephemeral.release_bots))
    if (not isinstance(bots, list) or len(bots) > 16
            or any(not isinstance(b, str) or not re.fullmatch(r"[\w-]+\[bot\]", b) for b in bots)):
        raise ConfigError(f"{path}: ephemeral.release_bots must be a bounded list of bot logins")
    values["release_bots"] = tuple(bots)
    disk_path = tbl.get("disk_path", "")
    if (not isinstance(disk_path, str) or any(c in disk_path for c in "\r\n\0")
            or disk_path and not Path(disk_path).is_absolute()):
        raise ConfigError(f"{path}: ephemeral.disk_path must be an absolute path, "
                          f"got {disk_path!r}")
    values["disk_path"] = disk_path
    globs = tbl.get("tool_cache_temp_globs", [])
    # A glob names direct children of the temp root: no "/" at all, since a glob that
    # walks a folder there follows a link someone planted in a shared /tmp.
    if (not isinstance(globs, list) or len(globs) > 32
            or any(not isinstance(g, str) or not g.strip() or g.startswith("~")
                   or g in (".", "..") or any(c in g for c in "/\r\n\0")
                   for g in globs)):
        raise ConfigError(f"{path}: ephemeral.tool_cache_temp_globs must be a list of "
                          "globs of names in the temp root, without '/'")
    values["tool_cache_temp_globs"] = tuple(globs)
    roots = tbl.get("tool_cache_allowed_roots", [])
    if (not isinstance(roots, list) or len(roots) > 32
            or any(not isinstance(r, str) or not Path(os.path.expanduser(r)).is_absolute()
                   or any(c in r for c in "\r\n\0") for r in roots)):
        raise ConfigError(f"{path}: ephemeral.tool_cache_allowed_roots must be a list of "
                          "absolute paths")
    values["tool_cache_allowed_roots"] = tuple(os.path.expanduser(r) for r in roots)
    build_root = tbl.get("build_root", "")
    if (not isinstance(build_root, str) or any(c in build_root for c in "\r\n\0")
            or build_root and not Path(build_root).is_absolute()):
        raise ConfigError(f"{path}: ephemeral.build_root must be an absolute path")
    values["build_root"] = build_root
    unattended = tbl.get("unattended")
    if unattended is not None and not isinstance(unattended, bool):
        raise ConfigError(f"{path}: ephemeral.unattended must be true or false")
    verified = tbl.get("require_verified_identity", False)
    if type(verified) is not bool:
        raise ConfigError(f"{path}: ephemeral.require_verified_identity must be true or false")
    uid_ready = tbl.get("unattended_uid_ready", False)
    if type(uid_ready) is not bool:
        raise ConfigError(f"{path}: ephemeral.unattended_uid_ready must be true or false")
    recruitment_ready = tbl.get("recruitment_launch_ready", False)
    if type(recruitment_ready) is not bool:
        raise ConfigError(f"{path}: ephemeral.recruitment_launch_ready must be true or false")
    jump_label = tbl.get('queue_jump_label', 'critical-path')
    jump_priority = tbl.get('queue_jump_priority', 0)
    if jump_priority == '':
        jump_priority = None
    if (jump_label is not None and (not isinstance(jump_label, str)
            or len(jump_label) > 100 or any(c in jump_label for c in '\r\n\0'))):
        raise ConfigError(f"{path}: ephemeral.queue_jump_label must be a label or empty")
    if jump_priority is not None and (type(jump_priority) is not int or not 0 <= jump_priority <= 4):
        raise ConfigError(f"{path}: ephemeral.queue_jump_priority must be 0..4 or empty")
    values['queue_jump_label'] = jump_label
    values['queue_jump_priority'] = jump_priority
    enqueue_enabled = tbl.get("review_enqueue_enabled", False)
    enqueue_command = tbl.get("review_enqueue_command", [])
    if type(enqueue_enabled) is not bool:
        raise ConfigError(f"{path}: ephemeral.review_enqueue_enabled must be true or false")
    if (not isinstance(enqueue_command, list) or len(enqueue_command) > 32
            or any(not isinstance(x, str) or not x or len(x) > 4096
                   or any(c in x for c in '\r\n\0') for x in enqueue_command)
            or enqueue_command and not Path(enqueue_command[0]).is_absolute()
            or enqueue_enabled and not enqueue_command):
        raise ConfigError(f"{path}: ephemeral.review_enqueue_command needs an absolute adapter argv")
    values['review_enqueue_enabled'] = enqueue_enabled
    values['review_enqueue_command'] = tuple(enqueue_command)
    attended_uid = tbl.get('review_enqueue_attended_uid')
    attended_dir = tbl.get('review_enqueue_attended_dir', '')
    if (attended_uid is not None and (type(attended_uid) is not int or attended_uid < 0)
            or not isinstance(attended_dir, str) or len(attended_dir) > 4096
            or any(c in attended_dir for c in '\r\n\0')
            or attended_dir and (not Path(attended_dir).is_absolute() or '..' in Path(attended_dir).parts)):
        raise ConfigError(f"{path}: attended enqueue needs an explicit UID and absolute private state path")
    values['review_enqueue_attended_uid'] = attended_uid
    values['review_enqueue_attended_dir'] = attended_dir
    by_job = tbl.get("harness_by_job", {})
    if not isinstance(by_job, dict):
        raise ConfigError(f"{path}: [ephemeral.harness_by_job] must be a table")
    _refuse_unknown(path, "ephemeral.harness_by_job", by_job, set(EPHEMERAL_JOBS))
    for job, harness in by_job.items():
        if not isinstance(harness, str) or not harness.strip():
            raise ConfigError(f"{path}: ephemeral.harness_by_job.{job} must be a harness name")
    by_harness_model = tbl.get("model_by_harness", {})
    if not isinstance(by_harness_model, dict):
        raise ConfigError(f"{path}: [ephemeral.model_by_harness] must be a table")
    for harness, model in by_harness_model.items():
        if (not isinstance(model, str) or not model.strip()
                or any(c in model for c in '\r\n\0')):
            raise ConfigError(f"{path}: ephemeral.model_by_harness.{harness} must be a "
                              f"model name (a non-empty string), got {model!r}")
    values["model_by_harness"] = dict(by_harness_model)
    for key in ("verdict_graph", "verdict_signer", "verdict_key"):
        value = tbl.get(key, "")
        if not isinstance(value, str) or any(c in value for c in '"<>\\\n '):
            raise ConfigError(f"{path}: ephemeral.{key} must be a plain string")
        values[key] = value
    review_only = tbl.get("review_only", False)
    if not isinstance(review_only, bool):
        raise ConfigError(f"{path}: ephemeral.review_only must be true or false")
    if review_only and values["verdict_graph"]:
        # A review-only host writing verdicts would be the token path the
        # declaration exists to rule out.
        raise ConfigError(f"{path}: ephemeral.review_only excludes ephemeral.verdict_graph")
    values["review_only"] = review_only
    release = tbl.get("lane_release", [])
    if not isinstance(release, list) or not all(isinstance(x, str) and x for x in release):
        raise ConfigError(f"{path}: ephemeral.lane_release must be a list of strings")
    values["lane_release"] = tuple(release)
    limits = tbl.get("limits", {})
    if not isinstance(limits, dict):
        raise ConfigError(f"{path}: [ephemeral.limits] must be a table")
    _refuse_unknown(path, "ephemeral.limits", limits, set(EPHEMERAL_JOBS))
    parsed_limits = {}
    for job, bounds in limits.items():
        if not isinstance(bounds, dict):
            raise ConfigError(f"{path}: [ephemeral.limits.{job}] must be a table")
        _refuse_unknown(path, f"ephemeral.limits.{job}", bounds,
                        {"lifetime_minutes", "max_turns", "max_concurrent"})
        for key, value in bounds.items():
            floor = 1 if key == "max_concurrent" else 0
            if isinstance(value, bool) or not isinstance(value, int) or value < floor:
                raise ConfigError(f"{path}: ephemeral.limits.{job}.{key} must be an "
                                  f"integer >= {floor}, got {value!r}")
        parsed_limits[job] = dict(bounds)
    values["limits"] = parsed_limits
    from .ephemeral import SPAWN_ROLE_KEYS, SPAWNER_ROLES
    spawn_roles = tbl.get("spawn_roles", {})
    if not isinstance(spawn_roles, dict):
        raise ConfigError(f"{path}: [ephemeral.spawn_roles] must be a table")
    _refuse_unknown(path, "ephemeral.spawn_roles", spawn_roles, set(SPAWN_ROLE_KEYS))
    known = ("administrator", *SPAWNER_ROLES)
    for key, roles in spawn_roles.items():
        # A misspelt role would admit nobody and read as done.
        if not isinstance(roles, list) or any(role not in known for role in roles):
            raise ConfigError(f"{path}: ephemeral.spawn_roles.{key} must be a list of crew roles "
                              f"({', '.join(known)}), got {roles!r}")
    values["spawn_roles"] = {key: tuple(roles) for key, roles in spawn_roles.items()}
    from .job_ssh import parse_gates
    try:
        values["ssh_gates"] = parse_gates(tbl.get("ssh_gates", {}))
    except ValueError as error:
        raise ConfigError(f"{path}: [ephemeral.ssh_gates] {error}") from None
    repo_limits = tbl.get("repo_limits", {})
    if not isinstance(repo_limits, dict):
        raise ConfigError(f"{path}: [ephemeral.repo_limits] must be a table")
    parsed_repo_limits = {}
    for repo, jobs in repo_limits.items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or not isinstance(jobs, dict):
            raise ConfigError(f"{path}: [ephemeral.repo_limits] keys are \"owner/name\" tables, got {repo!r}")
        _refuse_unknown(path, f"ephemeral.repo_limits.{repo}", jobs,
                        set(EPHEMERAL_JOBS) | {"writable_tracked"})
        parsed_repo_limits[repo] = {}
        if "writable_tracked" in jobs:
            from .job_writable_tracked import validate_prefixes
            try:
                parsed_repo_limits[repo]["writable_tracked"] = validate_prefixes(jobs["writable_tracked"])
            except ValueError as exc:
                raise ConfigError(f"{path}: ephemeral.repo_limits.{repo}.writable_tracked: {exc}") from exc
        for job, bounds in jobs.items():
            if job == "writable_tracked":
                continue
            if not isinstance(bounds, dict):
                raise ConfigError(f"{path}: [ephemeral.repo_limits.\"{repo}\".{job}] must be a table")
            _refuse_unknown(path, f"ephemeral.repo_limits.{repo}.{job}", bounds,
                            {"lifetime_minutes", "max_turns"})
            for key, value in bounds.items():
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ConfigError(f"{path}: ephemeral.repo_limits.{repo}.{job}.{key} must be an "
                                      f"integer >= 0, got {value!r}")
            parsed_repo_limits[repo][job] = dict(bounds)
    values["repo_limits"] = parsed_repo_limits
    ceilings = tbl.get("max_context_k_override", {})
    if not isinstance(ceilings, dict):
        raise ConfigError(f"{path}: [ephemeral.max_context_k_override] must be a table")
    for harness, ceiling in ceilings.items():
        if not harness.strip() or type(ceiling) is not int or ceiling < 1:
            raise ConfigError(f"{path}: ephemeral.max_context_k_override requires "
                              "harness names with positive integer ceilings")
    values["max_context_k_override"] = dict(ceilings)
    by_harness = tbl.get("max_agents_by_harness", {})
    if not isinstance(by_harness, dict):
        raise ConfigError(f"{path}: [ephemeral.max_agents_by_harness] must be a table")
    for harness, cap in by_harness.items():
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
            raise ConfigError(f"{path}: ephemeral.max_agents_by_harness.{harness} must be an "
                              f"integer >= 0, got {cap!r}")
    values["max_agents_by_harness"] = dict(by_harness)
    from .ephemeral import TRACKS
    shares = tbl.get("track_shares", {})
    if not isinstance(shares, dict):
        raise ConfigError(f"{path}: [ephemeral.track_shares] must be a table")
    # A misspelt track would silently get no share at all; refuse it.
    _refuse_unknown(path, "ephemeral.track_shares", shares, set(TRACKS))
    for track, share in shares.items():
        if isinstance(share, bool) or not isinstance(share, int) or share < 0:
            raise ConfigError(f"{path}: ephemeral.track_shares.{track} must be an "
                              f"integer >= 0, got {share!r}")
    if shares and sum(shares.values()) <= 0:
        raise ConfigError(f"{path}: ephemeral.track_shares needs at least one share > 0 "
                          "(remove the table to turn shares off)")
    values["track_shares"] = dict(shares)
    from .job_tools import validate_job_servers, validate_specs
    try:
        jobs = validate_specs(tbl.get("jobs", {}), EPHEMERAL_JOBS,
                              validate_job_servers(tbl.get("job_servers", {})))
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    return Ephemeral(unattended=unattended, require_verified_identity=verified,
                     unattended_uid_ready=uid_ready,
                     recruitment_launch_ready=recruitment_ready,
                     harness_by_job=dict(by_job), jobs=jobs, **values)


def _fleet(path: Path, tbl: dict) -> Fleet:
    _refuse_unknown(path, "fleet", tbl, _FLEET_KEYS)
    down = tbl.get("stood_down", Fleet.stood_down)
    if not isinstance(down, bool):
        raise ConfigError(f"{path}: fleet.stood_down must be true or false, "
                          f"got {down!r}")
    load = tbl.get("max_load_per_core", Fleet.max_load_per_core)
    if isinstance(load, bool) or not isinstance(load, (int, float)) or load < 0:
        raise ConfigError(f"{path}: fleet.max_load_per_core must be a "
                          f"non-negative number (0 disables the check), "
                          f"got {load!r}")
    slots = tbl.get("admin_self_slots", Fleet.admin_self_slots)
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 0:
        raise ConfigError(f"{path}: fleet.admin_self_slots must be a "
                          f"non-negative integer (0 = the administrator never "
                          f"starts work itself), got {slots!r}")
    focus = tbl.get("focus_epics", [])
    if not isinstance(focus, list) or any(not isinstance(x, str) or not x.strip() for x in focus):
        raise ConfigError(f"{path}: fleet.focus_epics must be an array of nonempty item IDs")
    labels = {}
    for key in ('critical_path_label', 'ops_lane_label'):
        value = tbl.get(key, getattr(Fleet, key))
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path}: fleet.{key} must be a nonempty label")
        labels[key] = value
    return Fleet(stood_down=down, max_load_per_core=float(load),
                 admin_self_slots=slots, focus_epics=tuple(dict.fromkeys(focus)), **labels)


def _hibernate(path: Path, tbl: dict) -> Hibernate:
    _refuse_unknown(path, "hibernate", tbl, _HIB_KEYS)
    enabled = tbl.get("enabled", Hibernate.enabled)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{path}: hibernate.enabled must be true or false, "
                          f"got {enabled!r}")
    mins = tbl.get("max_quiet_minutes", Hibernate.max_quiet_minutes)
    if not isinstance(mins, int) or isinstance(mins, bool) or mins < 0:
        raise ConfigError(f"{path}: hibernate.max_quiet_minutes must be a "
                          f"non-negative integer (0 disables the bound), "
                          f"got {mins!r}")
    return Hibernate(enabled=enabled, max_quiet_minutes=mins)


# --- selectors -> a roster --------------------------------------------------

@dataclass(frozen=True)
class Roster:
    """Who a mode resolves to, against a real registry.

    `skipped_retired` and `unknown` are carried rather than dropped because both
    are things the operator needs told: a mode that names a retired agent is not
    starting it (and must say so, or `st fleet start` looks like it silently ignored a
    line of config), and a mode that names an agent with no card is a typo the
    command should refuse on rather than start a smaller fleet than asked for.
    """
    names: list[str] = field(default_factory=list)
    skipped_retired: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)


# Start order: the coordinator FIRST, then leads, then workers. Not cosmetic — a
# worker that comes up while its lead is down has its stop events RISE to the
# administrator with `lead-unreachable` (tier.py Q3), so booting bottom-up
# manufactures exactly the escalation the tier exists to avoid. Alphabetical
# within a tier so a boot is reproducible.
#
# THE SAME TREE ORDER tend.py uses, and deliberately NOT the throttle's `survival`
# band — see the long note beside tend.py's copy for why an interim draft merged
# them and why that was reverted. Bring-up is a reporting-tree question; survival
# is a shed-order question.
_TIER_ORDER = {"administrator": 0, "keeper": 1, "lead": 1, "worker": 2}


def resolve_crew(selectors, agents: list[Agent]) -> Roster:
    """Selectors + the roster -> the ordered list of agents to bring up.

    A RETIRED CARD IS NEVER SELECTED, whatever the selector said — including `*`.
    Retirement is a durable, deliberate shutdown (tend.py: a watchdog that could
    not tell "died" from "was killed on purpose" reverted a considered shutdown of
    eight agents in about sixty seconds). `st fleet start --mode heavy` is the exact
    command that would resurrect a retiree, so the exclusion lives here, in the
    resolver both the command and the config path share, and it is REPORTED.
    """
    by_name = {a.name: a for a in agents}
    retired = {a.name for a in agents if bool(getattr(a, "retired", False))}
    picked: list[str] = []
    skipped: list[str] = []
    unknown: list[str] = []

    def take(name: str) -> None:
        if name in retired:
            if name not in skipped:
                skipped.append(name)
            return
        if name not in picked:
            picked.append(name)

    for sel in selectors:
        if sel == ALL:
            for a in agents:
                take(a.name)
        elif sel in ROLE_SELECTORS:
            for a in agents:
                if a.role == sel:
                    take(a.name)
        elif sel in by_name:
            take(sel)
        else:
            unknown.append(sel)

    picked.sort(key=lambda n: (_TIER_ORDER.get(by_name[n].role, 9), n))
    return Roster(names=picked, skipped_retired=skipped, unknown=unknown)


def _quiet_time(path: Path, tbl: dict) -> quiet_detectors.Policy:
    try:
        return quiet_detectors.parse(tbl)
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _halt(path: Path, tbl: dict) -> halt_mod.Policy:
    try:
        return halt_mod.parse(tbl)
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _admin_wake_budget(path, tbl):
    try:
        return parse_admin_wake_budget(tbl)
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _directives(path, tbl):
    from .directive_compliance import parse
    try:
        return parse(tbl)
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _local_checks(path, tbl):
    from .local_checks import parse
    try:
        return parse(tbl)
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _credentials(path, rows):
    from .credentials import validate
    try:
        return validate(rows)
    except ValueError:
        raise ConfigError(f"{path}: invalid [[credentials]] declaration; expected unique env names, "
                          "source=file:/absolute/path|env:NAME|command:argv, "
                          "deliver=env|file, to=[crew,jobs]") from None
