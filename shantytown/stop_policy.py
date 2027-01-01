"""stop_policy — ONE stop decision. `python -m shantytown.stop_policy --root <dir>`.

Built to docs/stop-policy-spec.md. An agent's Stop hook was a CHAIN of independent
commands, each able to return {"decision":"block"} on its own and none of them
aware of the others. Measured consequences: a documented config knob (hibernate)
that was inert because a second hook blocked the same stop; the same panes scraped
up to three times in one turn boundary; and two policies whose overlap nobody had
had to reconcile because nothing forced them into one answer.

THE RANKS. Ordered, first match wins. This list IS the specification — a reader
must be able to answer "why did my coordinator not stop?" from it alone.

  0  route + persist MY OWN stop event upward      (side effect, never blocks)
  1  a pending event is URGENT (governance / rose)  -> BLOCK: deliver
     (a NOTICE, tier.is_notice, is never urgent: it rides the next block)
  1a explicit admin routine-wake budget (opt-in) -> ALLOW: batch ordinary wakes
  2  RULE ZERO: free feedable AND dispatchable      -> BLOCK once per state
     (the state is the first items by priority and rank, and the free workers;
     with a job pool, "free" is a free slot that nothing queued will take)
  2a P0 PLATE: ready P0 nobody works AND capacity    -> BLOCK once per state
     (or a ready P0 whose job holdings are UNKNOWN)
  2b DIRECTIVE NOT FOLLOWED (tend's evaluation)       -> BLOCK once per evidence
  3  hibernate declines                             -> ALLOW, loudly
  4  a DELIVERABLE pending event                    -> BLOCK: deliver
     (not a notice, not a QUIET turn end: see quiet_stops)
  5  idle because a GOVERNOR TIER holds the queue   -> ALLOW, loudly
  6  otherwise                                      -> ALLOW

  LOST STARTS are added to whatever the ranks decided: a job start that ended before
  an agent worked and that nothing replaced turns an ALLOW into a BLOCK, at EVERY
  stop until it is solved. Once per state is wrong here: one message about a refused
  start was missed, and a top-priority item stood still for hours. The stop that
  answers the notice is let through, so the agent can rest between two of them.

RANK 5 IS AN ALLOW THAT REFUSES TO BE SILENT (aegis-diasw). Under an engaged
usage tier, an idle fleet with a full ready queue is the CORRECT state — and it
is observationally identical to a feeder that has broken. A coordinator that
cannot tell them apart assumes the second, because that is the one it can act on;
and the action available to it is to re-grade a P2 to P1 until the queue clears
the floor. That is priority inflation manufactured by two mechanisms disagreeing,
and it defeats the throttle at exactly the moment the throttle is working.

The fix is to remove the PUSH, not the escape hatch: `st go`'s refusal still
offers the bump, because bd history records priority per revision so an inflation
is auditable after the fact (ruled by the operator, who withdrew the decision that would
have reworded it). What this rank removes is the blocking hook demanding an action
the governor forbids — nobody is herded toward the hatch, so a bump becomes a
judgement someone made rather than one the mechanism extracted.

RANK 2 ABOVE RANK 3 IS THE WHOLE FIX. Hibernate can now only fire in a state where
quiet is correct — nothing urgent, nothing to hand out — and when Rule Zero
overrides it, the output says so by name instead of the knob appearing broken.

WITH A JOB POOL, A FREE CREW AGENT DOES NOT BLOCK. Ready work there is started
by the pool and its queue, and crew agents work on their own lane, so an idle one
is not a stall. Ranks 2 and 2a ask about the slots instead (stop_pool): a free
slot that nothing queued can take blocks. A full pool, a ticket that will take the
slot, or a pool that cannot be read allows, and the final allow says which.

RANK 2a IS RULE ZERO FOR THE ADMINISTRATOR'S OWN PLATE (aegis-c01c.1). Rule
Zero only saw (free crew) x (unassigned ready work). With the one crew member
busy, ten unstarted P0s — on the administrator's own plate or unassigned — were
invisible, and the administrator stopped with "much work to do". Rank 2a blocks
when a READY P0 nobody is working on meets CAPACITY to start it: a free crew
member or a free ephemeral slot for unassigned work, a free self slot
(`[fleet] admin_self_slots` minus the administrator's own in_progress items) for
its own. It yields to stood-down and over-capacity exactly as rank 2 does, and
it blocks ONCE per unchanged (plate, capacity) state: a second stop over the
same state ALLOWS, loudly, so a deliberate "not now" cannot become a loop.
A ready P0 whose job holdings are UNKNOWN (the other host's census missing,
old, unreadable or job-less) blocks once per unchanged (items, reason) state
too, in words that claim no more than was read. Allowing it outright left a
hole: that census is unreadable exactly while that host is overloaded, so for
hours no unowned ready P0 would have prompted the administrator.

RANK 2b IS THE OPERATOR'S STANDING INSTRUCTIONS, CHECKED. Directives were
recorded and nothing checked them: "full speed ahead" was in force while one
ephemeral job ran against 303 ready items and 23 free slots, and nobody was
prompted until the operator noticed. The tend pass evaluates every directive's
compliance predicate (`directive_compliance`) and records the result; this rank
only READS that record, because a Stop hook fires every turn and must not
re-measure the fleet. A FAIL or an UNKNOWN blocks once per changed evidence,
exactly like rank 2a; unchanged evidence is named on the final allow. It yields
to stood-down and over-capacity: a declared quiet outranks "full speed".

RANK 3 ABOVE RANK 4 IS THE FEATURE, not a gap. A hibernating administrator sleeps
through ORDINARY worker reports: with nothing dispatchable, a "kelly stopped" is
informational and there is no decision to make. It is safe for exactly one reason —
rank 3 ALLOWS without consuming anything, so the next wake sees the whole batch.

FAIL OPEN, ranks 1-5. Any error — tmux, bd, registry, a config typo — allows the
stop. A hook that wedges an agent on a transient hiccup is worse than the stall it
prevents. Rank 0 is the exception: persisting my own stop event is survival, not a
decision, so a failure there is reported rather than swallowed into a clean-looking
allow.

NOT AN `st` SUBCOMMAND, for the same reason stop_event is not: this is hook
plumbing, and the command surface is pinned.
"""
from __future__ import annotations

from .query_identity import declared_command

import json
import os
import re
import sys
from dataclasses import dataclass, field

from . import config
from . import feed_check as feed_mod
from . import job_first
from . import stop_event
from . import stop_pool
from . import triage
from .events import FilesEvents
from .files import FilesRegistry
from .hibernate import WakeLog
from .runtime import ClaudeRuntime
from .tier import is_governance, is_notice
from .tmux import Tmux

# Which rank decided. Emitted on stderr, so "went quiet" and "is wedged" are
# distinguishable without reading this file.
BY_STOOD_DOWN = "stood-down"
BY_URGENT = "urgent"
BY_RULE_ZERO = "rule-zero"
BY_ZERO_UNCHANGED = "rule-zero-unchanged"
BY_P0_PLATE = "p0-plate"
BY_P0_UNCHANGED = "p0-plate-unchanged"
BY_P0_UNKNOWN = "p0-jobs-unknown"
BY_DIRECTIVE = "directive-not-followed"
BY_DIRECTIVE_UNCHANGED = "directive-unchanged"
BY_HIBERNATE = "hibernating"
BY_EVENTS = "events"
BY_THROTTLED = "governor-throttled"
BY_ADMIN_BUDGET = "admin-wake-budget"
BY_LOST_START = "lost-start"
BY_POOL = "job-pool"
BY_NOTHING = "nothing-to-do"
BY_QUIET = "quiet-turn-end"
BY_ERROR = "fail-open"


@dataclass(frozen=True)
class P0Item:
    """One READY P0 nobody is working on: open, unblocked, not deferred, not an
    epic/message/decision/parked item, and either unassigned or on the
    administrator's own plate. `owner` is "" for unassigned."""
    id: str
    title: str = ""
    owner: str = ""


@dataclass(frozen=True)
class Capacity:
    """What could START a P0 right now. Three sources, one shape, so the
    ephemeral agents of aegis-c01c.2 plug in as a number rather than a new rank.

    free_crew       — Rule Zero's free feedable workers (idle, unhauled)
    ephemeral_slots — free `st agent spawn --ephemeral` slots (0 until that lands)
    self_slots      — the administrator's own free slots: `[fleet]
                      admin_self_slots` minus its in_progress items. In-flight
                      in-process subagent work is counted HERE, as occupancy.

    Unassigned work needs a crew member or an ephemeral slot; the
    administrator's own items need a self slot. A coordinator is not told to
    execute unassigned work itself — it is told to hand it out.

    pool_recruits — `[ephemeral] recruit` is on: the pool fills its own free
                    slots from ranked ready work. Those slots are then not the
                    administrator's to fill, so they make no item startable
                    here. Counting them told the administrator to hand-spawn
                    P0s the pool had already declined for a stated reason
                    (claimed, reported done or blocked, review-capped).
    """
    free_crew: tuple = ()
    ephemeral_slots: int = 0
    self_slots: int = 0
    pool_recruits: bool = False
    # Tickets queued on this host that will take a free slot before a hand
    # start could: None when the queue could not be read. Measured: a 5-slot
    # pool at 5/5 with 4 tickets queued showed "1 free ephemeral slot" for the
    # seconds the first ticket took to launch, and the administrator was told
    # to start 23 items by hand.
    queued: int | None = 0
    # The slots are a declared pool's: any ticket that can launch now settles
    # the question, because the queue is how that pool starts its work.
    pool: bool = False

    @property
    def spawnable_slots(self) -> int:
        """Ephemeral slots the administrator is asked to fill by hand: the free
        slots the local queue will not take first. An unreadable queue keeps
        the free count, as before the queue was read; describe() says UNKNOWN."""
        if self.pool_recruits or self.pool and self.queued:
            return 0
        return max(0, self.ephemeral_slots - (self.queued or 0))

    def can_start(self, item: "P0Item") -> bool:
        if item.owner:
            return self.self_slots > 0
        return bool(self.free_crew) or self.spawnable_slots > 0

    def describe(self) -> str:
        parts = []
        if self.free_crew:
            parts.append(f"free crew: {', '.join(sorted(self.free_crew))}")
        if self.spawnable_slots:
            queue = ("queue UNKNOWN" if self.queued is None
                     else f"after {self.queued} queued ticket(s)")
            parts.append(f"{self.spawnable_slots} free ephemeral slot(s), {queue}")
        if self.self_slots:
            parts.append(f"{self.self_slots} free slot(s) of your own")
        return "; ".join(parts) or "none"


@dataclass(frozen=True)
class Verdict:
    block: bool
    reason: str          # reaches the MODEL when blocking (the block protocol)
    by: str              # which rank decided; stderr only


@dataclass
class Inputs:
    """Everything the ranks read, gathered ONCE.

    The single sweep is both properties at once: the ranks cannot disagree about
    who is busy (they are looking at the same instant), and one turn boundary
    costs one scrape instead of three.
    """
    me: str
    role: str
    pending: list = field(default_factory=list)      # NOT consumed — a read
    free_feedable: list = field(default_factory=list)
    dispatchable: int = 0
    # Rule Zero's dispatchable items as (id, title), by priority and rank, for
    # naming the first NAMED_ITEMS. The count used to be this list itself, so
    # the block message printed the whole ready board (64.5 KB in one measured
    # stop). `dispatchable_rest` is the command that lists the others.
    dispatchable_items: list = field(default_factory=list)
    dispatchable_rest: str = ""
    # The state Rule Zero last blocked on, from its ledger.
    zero_last: str | None = None
    zero_reopened: dict[str, tuple[str, str, float]] = field(default_factory=dict)
    # The declared job pool, or None. With one, its slots and queue take the
    # place of the free workers in ranks 2 and 2a.
    pool: stop_pool.Pool | None = None
    # Ready, unassigned, claimable — and REFUSED BY THE GOVERNOR's priority floor
    # (aegis-diasw). Not folded into `dispatchable`: the whole defect was that
    # "throttle holding" and "feeder broken" were the same observation, and one
    # number cannot carry both. `throttled_why` is the governor's own sentence.
    throttled: int = 0
    throttled_why: str = ""
    hibernate: "config.Hibernate | None" = None
    minutes_quiet: float | None = None
    fleet: "config.Fleet | None" = None
    load_per_core: float | None = None      # None = could not measure
    # Senders observed mid-flight at THIS sweep. Empty = nothing known busy, so
    # everything is deliverable — the same fail-open `_drain` uses when it has no
    # pane backend: refusing to act on a check we did not run would be worse than
    # the bug. See `deliverable`.
    busy_senders: set = field(default_factory=set)
    # Ordinary stop events that are no reason to block, by event id -> why
    # (quiet_stops). Kept pending: a later block still delivers them.
    quiet: dict = field(default_factory=dict)
    # Event id -> (holder, "item|status") for an item lacking a repository
    # label, shown in this state for the first time; recorded once it blocks.
    unlabelled: dict = field(default_factory=dict)
    # RANK 2a (aegis-c01c.1). `p0_plate` is ORDERED (seeds priority, then rank),
    # so the block reason names the top items. `p0_last` is the state rank 2a
    # last blocked or declined on, from the ledger; `p0_held` counts unassigned
    # P0s the governor's floor refused (rank 5 names them).
    p0_plate: list = field(default_factory=list)
    capacity: Capacity = field(default_factory=Capacity)
    p0_last: str | None = None
    p0_held: int = 0
    throttled_ids: set[str] = field(default_factory=set)
    p0_held_ids: set[str] = field(default_factory=set)
    # P0 plate items whose job holdings could not be read (this host's ledger,
    # or another host's census missing or old), and why. They are left out of
    # `p0_plate`: claiming "nobody is working on" an item a job on another
    # host may hold blocked the administrator over work already running.
    p0_unknown: list = field(default_factory=list)
    p0_unknown_why: str = ""
    # Why the items still on the plate count as unworked: what was read and
    # found holding nothing, and what could not be read. One sentence for the
    # whole plate, because every listed item passed the same reads.
    p0_unworked_why: str = ""
    # RANK 2b: the last tend evaluation of every directive, and the state this
    # rank last blocked on (from its ledger).
    directives: list = field(default_factory=list)
    directive_last: str | None = None
    admin_wake_mode: str = "off"
    admin_usage_pct: float | None = None
    admin_wake_elapsed: float | None = None

    @property
    def deliverable(self) -> list:
        """Pending events that would ACTUALLY be handed over on this stop.

        Ordinary stops from a busy sender are obsolete at any age. Urgent
        governance and risen events still deliver immediately. gather consumes
        the obsolete snapshot before deciding, so an ALLOW does not leave
        old events queued to wake an administrator later.
        """
        out = []
        for e in self.pending:
            if is_notice(e.reason) or getattr(e, "id", None) in self.quiet:
                continue
            if (is_governance(e.reason) or e.rose
                    or getattr(e, "frm", None) not in self.busy_senders):
                out.append(e)
        return out

    @property
    def p0_startable(self) -> list:
        """The P0 plate items some free capacity could start, in plate order,
        without those an unchanged Rule Zero already offered: naming them again
        here made a second block out of the same ready work."""
        if self.role != "administrator":
            return []
        offered = self.zero_offered
        return [i for i in self.p0_plate
                if i.id not in offered and self.capacity.can_start(i)]

    @property
    def p0_unknown_startable(self) -> list:
        """Plate items capacity could start but whose jobs are UNKNOWN."""
        if self.role != "administrator":
            return []
        offered = self.zero_offered
        return [i for i in self.p0_unknown
                if i.id not in offered and self.capacity.can_start(i)]

    @property
    def zero_ready(self) -> bool:
        """Rule Zero's preconditions: ready work, and something idle to do it."""
        idle = self.free_feedable if self.pool is None else self.pool.startable
        return bool(idle and self.dispatchable)

    @property
    def zero_unchanged(self) -> bool:
        """Rule Zero's preconditions hold, over the state it last blocked on."""
        return bool(self.zero_ready
                    and self.zero_last is not None
                    and zero_state(self) == self.zero_last)

    @property
    def zero_offered(self) -> set:
        """The items an unchanged Rule Zero already told the administrator of."""
        return ({str(i[0]) for i in self.dispatchable_items}
                if self.zero_unchanged else set())

    @property
    def directive_bad(self) -> list:
        """Directives not followed, or whose compliance is UNKNOWN."""
        if self.role != "administrator":
            return []
        from .directive_compliance import FAIL, UNKNOWN
        return [r for r in self.directives if r.status in (FAIL, UNKNOWN)]

    @property
    def urgent(self) -> list:
        """Events that must never be slept on. A governance alert's content is
        'an agent is working RIGHT NOW outside the tracker'; a risen event means
        the tier already failed once by the time the admin sees it."""
        return [e for e in self.pending if not is_notice(e.reason)
                and (is_governance(e.reason) or e.rose)]


def decide(inp: Inputs) -> Verdict:
    """THE decision. Pure: it takes measurements, never makes them.

    Separated from the gathering so the ordering — the part that has to be
    argued — is testable without a tmux, a clock, a registry or a bd.
    """
    if inp.urgent:
        kinds = ", ".join(sorted({e.reason or "escalation" for e in inp.urgent}))
        return Verdict(True, f"{len(inp.urgent)} event(s) that must not wait "
                             f"({kinds}).", BY_URGENT)

    # Explicit admin cadence outranks ordinary dispatch, unlike idle hibernate.
    # Urgent events above always bypass it. ALLOW consumes no pending events.
    from .admin_wake_budget import remaining
    wait = remaining(inp.admin_usage_pct, inp.admin_wake_elapsed)
    if inp.role == "administrator" and inp.admin_wake_mode == "enforce" and wait:
        return Verdict(False, f"routine admin wake deferred for {wait:.0f}s; "
                       f"{len(inp.pending)} event(s) remain PENDING. "
                       "Urgent/operator work bypasses this cadence; ongoing "
                       "turn spend is not bounded.", BY_ADMIN_BUDGET)

    # RULE ZERO'S TWO PRECONDITIONS (GitHub #29, #23). Both make the gate
    # satisfiable by RESTRAINT, which it was not: it could only ever demand more
    # dispatch, so a deliberate quiet period was indistinguishable from neglect.
    stood_down = bool(inp.fleet and inp.fleet.stood_down)
    over_capacity = False
    cap = inp.fleet.max_load_per_core if inp.fleet else 0.0
    if cap and inp.load_per_core is not None:
        over_capacity = inp.load_per_core > cap

    if inp.zero_ready and stood_down:
        # The operator has DECLARED quiet. Rule Zero yields, and says so — a gate
        # that goes silent is indistinguishable from a gate that is broken.
        return Verdict(False,
                       f"the fleet is STOOD DOWN ({_idle(inp)} "
                       f"and {inp.dispatchable} ready item(s) left "
                       f"alone). Clear `[fleet] stood_down` to resume dispatch.",
                       BY_STOOD_DOWN)

    if inp.zero_ready and over_capacity:
        return Verdict(False,
                       f"host load {inp.load_per_core:.1f}/core is over the "
                       f"{cap:.1f} ceiling — NOT demanding more dispatch onto a "
                       f"saturated box. {inp.dispatchable} item(s) wait.",
                       BY_STOOD_DOWN)

    if inp.zero_ready and not inp.zero_unchanged:
        # RULE ZERO (aegis-hfta), and it OVERRIDES hibernate — but says so, which
        # is the difference between a policy and a knob that looks broken. Once
        # per state: with hundreds of ready items it blocked every stop.
        note = ""
        if inp.hibernate is not None and inp.hibernate.enabled:
            note = (" Hibernate is enabled and was OVERRIDDEN: there is work to "
                    "hand out.")
        if inp.pool is not None:
            stuck = inp.pool.stuck()
            return Verdict(True,
                           f"The job pool has {_idle(inp)} that nothing queued will take"
                           f"{f'; {stuck}' if stuck else ''}. {inp.dispatchable} "
                           f"dispatchable item(s){_dispatch_names(inp)}. Start ephemeral "
                           f"jobs, independent items at the same time "
                           f"({job_first.command()}); give a worker only lane work or what "
                           f"no job can do. Or say why not. Blocks once per unchanged "
                           f"first items.{note}", BY_RULE_ZERO)
        return Verdict(True,
                       f"{len(inp.free_feedable)} free feedable worker(s) "
                       f"({', '.join(sorted(inp.free_feedable))}) and "
                       f"{inp.dispatchable} dispatchable item(s){_dispatch_names(inp)}. "
                       f"Dispatch, or say why not. Blocks once per unchanged first items "
                       f"and free workers.{note}", BY_RULE_ZERO)

    startable = inp.p0_startable
    unknown_p0 = inp.p0_unknown_startable
    if startable or unknown_p0:
        # RANK 2a. Same two restraint preconditions as Rule Zero, same words.
        if stood_down:
            return Verdict(False,
                           f"the fleet is STOOD DOWN "
                           f"({len(startable) + len(unknown_p0)} ready P0 "
                           f"item(s) with capacity left alone). Clear `[fleet] "
                           f"stood_down` to resume.", BY_STOOD_DOWN)
        if over_capacity:
            return Verdict(False,
                           f"host load {inp.load_per_core:.1f}/core is over the "
                           f"{cap:.1f} ceiling — NOT demanding P0 starts on a "
                           f"saturated box. "
                           f"{len(startable) + len(unknown_p0)} P0 item(s) wait.",
                           BY_STOOD_DOWN)
    if (startable or unknown_p0) and not _p0_unchanged(inp):
        note = ""
        if inp.hibernate is not None and inp.hibernate.enabled:
            note = (" Hibernate is enabled and was OVERRIDDEN: there is P0 work "
                    "to start.")
        if not startable:
            # UNKNOWN only: nothing was read that says nobody works these, so
            # the words say what was not read and ask for a check.
            return Verdict(True, f"{_unknown_note(inp)} Blocks once per "
                           f"unchanged items and reason.{note}", BY_P0_PLATE)
        top, more = _top(startable)
        return Verdict(True,
                       f"{len(startable)} ready P0 item(s) nobody is working on "
                       f"and capacity to start them ({inp.capacity.describe()}). "
                       f"Top by priority+rank: {top}{more}.{_unworked_note(inp)} Start them — "
                       + (f"a job for each, at the same time ({job_first.command()}); by "
                          f"hand only what no job can do" if inp.pool is not None else
                          "hand out, spawn, or take your own")
                       + f" — or re-rank/defer and "
                       f"say why. Blocks once per unchanged plate.{note}"
                       f"{_unknown_note(inp, lead=' ')}",
                       BY_P0_PLATE)

    bad = inp.directive_bad
    if bad and not (stood_down or over_capacity) and not _directive_unchanged(inp):
        lines = "\n".join(r.line() for r in bad)
        return Verdict(True,
                       f"{lines}\nAct on each, or record on the directive why "
                       f"not. Blocks once per changed evidence; `st fleet tend "
                       f"--directives` shows every directive.", BY_DIRECTIVE)

    pool_note = inp.pool.note() if inp.pool is not None else ""

    # NOTHING PENDING IS NOT A HIBERNATION. It is the ordinary idle stop (rank 5),
    # which allows anyway. Claiming rank 3 here would report holding a backlog back
    # when there was no backlog, and an operator reading that goes looking for
    # events that do not exist.
    if inp.pending and inp.hibernate is not None and inp.hibernate.enabled:
        if not _batch_is_stale(inp):
            left = ""
            if inp.hibernate.max_quiet_minutes and inp.minutes_quiet is not None:
                remaining = inp.hibernate.max_quiet_minutes - inp.minutes_quiet
                left = f", or {remaining:.0f} min of quiet remaining"
            # "nothing dispatchable" is TRUE but incomplete when a tier is the
            # reason (aegis-diasw): an operator reading it goes looking for an
            # empty queue and finds a full one. Name the throttle here too.
            why = ""
            if inp.zero_unchanged:
                why = " that was not already offered"
            elif inp.throttled:
                why = (f" ({inp.throttled} ready item(s) held by the usage "
                       f"governor's priority floor — idle is correct)")
            elif pool_note:
                why = f" ({pool_note.rstrip('.')})"
            return Verdict(False,
                           f"nothing dispatchable{why}, nothing urgent. "
                           f"{len(inp.pending)} event(s) left PENDING, unconsumed. "
                           f"Next wake: a tend push, an inbox, a dispatch{left}.",
                           BY_HIBERNATE)

    if inp.deliverable:
        held = len(inp.pending) - len(inp.deliverable)
        # Name the held-back remainder IN the block line. Its absence is what
        # sent a coordinator to the events directory hunting a stuck-delivery bug
        # that was disclosed design all along (aegis-d1qko).
        note = (f" ({held} more held back)"
                if held else "")
        return Verdict(True,
                       f"{len(inp.deliverable)} pending event(s) to deliver."
                       f"{note}",
                       BY_EVENTS)

    # RANK 2a, SECOND HALF: an UNCHANGED plate. NO LOOP — the administrator was
    # already told about exactly this plate and capacity and stopped anyway;
    # that is a decision, and repeating the block would only make it again at a
    # token cost. It falls THROUGH rather than allowing at rank 2a, so hibernate
    # and event delivery below still behave exactly as without a plate; only
    # the final allows name what waits.
    unchanged = ""
    if inp.zero_unchanged:
        idle = (f"for {', '.join(sorted(inp.free_feedable))}" if inp.pool is None
                else f"beside {_idle(inp)}")
        also = " or the free workers" if inp.pool is None else ""
        unchanged = (f"Ready work UNCHANGED since the last Rule Zero block: "
                     f"{inp.dispatchable} dispatchable item(s)"
                     f"{_dispatch_names(inp)} {idle} — not blocking "
                     f"twice; a change in the first items{also} "
                     f"re-arms it.")
    if startable:
        top, more = _top(startable)
        unchanged = (f"{unchanged} P0 plate UNCHANGED since the last block "
                     f"({len(startable)} ready P0 item(s): {top}{more}) — not "
                     f"blocking twice for the same state; a change to its "
                     f"first items or the capacity re-arms it.").strip()

    if unknown := _unknown_note(inp):
        if not startable:
            unknown = (f"{unknown} UNCHANGED since the last block — not "
                       f"blocking twice; a changed item set or reason re-arms "
                       f"it.")
        unchanged = f"{unchanged} {unknown}".strip()

    if bad:
        keys = ", ".join(r.key for r in bad)
        unchanged = (f"{unchanged} Directive(s) still not followed, evidence "
                     f"unchanged since the last block: {keys}.").strip()

    # RANK 5. Nothing to dispatch — and the governor is WHY. Said out loud, on an
    # ALLOW, because silence here is what trains a coordinator to go hunting for
    # a way to make work dispatchable. Deliberately AFTER the event ranks: a
    # throttled queue is no reason to sit on someone's undelivered report.
    idle = len(inp.free_feedable) + inp.capacity.ephemeral_slots
    held = inp.throttled + inp.p0_held - len(inp.throttled_ids & inp.p0_held_ids)
    if idle and held and not inp.dispatchable:
        return Verdict(False,
                       f"the usage governor is holding the queue: "
                       f"{idle} idle worker(s)/slot(s) and "
                       f"{held} ready item(s), 0 clearing the priority "
                       f"floor. IDLE IS CORRECT — the throttle is holding, not "
                       f"the feeder. Nothing here needs doing. "
                       f"{inp.throttled_why} {unchanged} {pool_note}".strip(),
                       BY_THROTTLED)
    if unchanged:
        by = (BY_P0_UNCHANGED if startable else
              BY_DIRECTIVE_UNCHANGED if bad else
              BY_P0_UNKNOWN if unknown else BY_ZERO_UNCHANGED)
        return Verdict(False, f"{unchanged} {pool_note}".strip(), by)
    if inp.quiet:
        return Verdict(False, (f"{len(inp.quiet)} turn end(s) not worth a block: "
                               + "; ".join(sorted(set(inp.quiet.values())))
                               + f". Left pending; a later block delivers them. {pool_note}").strip(),
                       BY_QUIET)
    # Full, about to be filled by its queue, or not read: said on the allow, so
    # a stop beside ready work is not taken for a gate that looked at nothing.
    return Verdict(False, pool_note, BY_POOL if pool_note else BY_NOTHING)


def _idle(inp: Inputs) -> str:
    """What stands idle beside ready work: the workers, or a pool's slots."""
    if inp.pool is None:
        return f"{len(inp.free_feedable)} free worker(s)"
    reserved = inp.pool.startable - inp.pool.ordinary
    suffix = f" ({reserved} only for P0)" if reserved > 0 else ""
    return f"{inp.pool.startable} free slot(s){suffix}"


def _directive_unchanged(inp: Inputs) -> bool:
    from .directive_compliance import state
    return (inp.directive_last is not None
            and state(inp.directives) == inp.directive_last)


def directive_ledger_update(inp: Inputs, verdict: Verdict) -> str | None:
    """What the rank-2b ledger should hold after this verdict, or None to leave
    it alone. Same rules as `p0_ledger_update`: a rank above 2b that decided
    first leaves it untouched; unchanged evidence is kept; nothing wrong clears
    it, so a violation that clears and returns blocks again."""
    from .directive_compliance import state
    if inp.role != "administrator":
        return None
    if verdict.by == BY_DIRECTIVE:
        return state(inp.directives)
    if verdict.by in (BY_URGENT, BY_ADMIN_BUDGET, BY_RULE_ZERO, BY_STOOD_DOWN,
                      BY_ERROR, BY_P0_PLATE):
        return None
    if inp.directive_bad:
        return inp.directive_last if _directive_unchanged(inp) else None
    return ""


# How many items a block names, and how many of them make its state. The same
# number on purpose: a state over items the reader was never shown re-armed the
# block whenever any of 464 ready items came or went.
NAMED_ITEMS = 5


def _dispatch_names(inp: Inputs) -> str:
    """The first dispatchable item ids and how to list the rest, never the board."""
    ids = [str(item[0]) for item in inp.dispatchable_items[:NAMED_ITEMS]]
    if not ids:
        return ""
    more = inp.dispatchable - len(ids)
    rest = f": `{inp.dispatchable_rest}`" if inp.dispatchable_rest else ""
    return f" ({', '.join(ids)}{f' +{more} more{rest}' if more > 0 else ''})"


def zero_state(inp: Inputs) -> str:
    """The fingerprint Rule Zero refuses to block on twice: the first items and
    the free workers. The count is in it only when no item is named. The number
    of a pool's free slots is not: jobs end all day. A full pool skips the
    board, so a job can start and its item reopen between two idle stops."""
    ids = sorted(str(item[0]) for item in inp.dispatchable_items[:NAMED_ITEMS])
    idle = (f"crew={','.join(sorted(inp.free_feedable))}" if inp.pool is None else "pool")
    state = f"{','.join(ids) or inp.dispatchable}|{idle}"
    reopened = {i: inp.zero_reopened[i] for i in ids if i in inp.zero_reopened}
    return f"{state}|{json.dumps(reopened)}" if reopened else state


def zero_ledger_update(inp: Inputs, verdict: Verdict) -> str | None:
    """What the Rule Zero ledger should hold after this verdict, or None to
    leave it alone. Same rules as `p0_ledger_update`: ready work that goes away
    and comes back is a new state and blocks again."""
    if inp.role != "administrator":
        return None
    if verdict.by == BY_RULE_ZERO:
        return zero_state(inp)
    if verdict.by in (BY_URGENT, BY_ADMIN_BUDGET, BY_STOOD_DOWN, BY_ERROR):
        return None
    if inp.pool is not None and not (inp.pool.startable and inp.pool.ordinary):
        # The board was not read, or only its P0 rows because just the reserve
        # is open: nothing is known to be gone.
        return None
    return None if inp.zero_ready else ""


def _rest_command(root) -> str:
    """The command that lists ready unassigned work on this deployment's
    tracker, or '' for a backend that has none."""
    from .deployment import deployment_default
    tool = {None: "bd", "": "bd", "beads": "br", "br": "br", "seeds": "sd"}.get(
        deployment_default(root, "SHANTY_BACKEND"))
    return f"{tool} ready --unassigned" if tool else ""


def _unworked_note(inp: Inputs) -> str:
    return f" Why unworked: {inp.p0_unworked_why}." if inp.p0_unworked_why else ""


def _unknown_note(inp: Inputs, lead: str = "") -> str:
    """The UNKNOWN line for P0s whose jobs could not be checked, or ''.

    It names what was not read (host, reason, census age) and asks for a
    check: it must never say "nobody is working on" these items."""
    items = inp.p0_unknown_startable
    if not items:
        return ""
    top, more = _top(items)
    return (f"{lead}{len(items)} ready P0 item(s), job holdings UNKNOWN "
            f"({inp.p0_unknown_why}): check or start: {top}{more}.")


@dataclass
class Holdings:
    """What the job ledger and the peer censuses say holds an item, read once
    per stop for rank 2 and rank 2a alike.

    `held` maps an item to why it is worked: a live, launching or ending task
    job or a queued or claimed task ticket on any host; a finished task job on
    any host whose report still holds it (done or merged: in review or
    awaiting acceptance, unless the item was reopened since; blocked: within
    the spawn guard's window, by the clock of this stop); or a child
    item that one of these holds. `unknown` is why the job half could not be
    read (rank 2a then says UNKNOWN). `unread` lists what was not read but
    leaves today's behaviour: finished jobs of a host whose census predates
    them, this host's unreadable finished-job record, pull requests (no
    network read at Stop time)."""
    held: dict = field(default_factory=dict)
    unknown: str = ""
    unread: list = field(default_factory=list)
    peers: tuple = ()
    reopened: dict[str, tuple[str, str, float]] = field(default_factory=dict)

    def why_unworked(self) -> str:
        where = "this host" + (f" or {', '.join(self.peers)}" if self.peers else "")
        text = (f"no live or queued task job or ticket, no done or recently blocked "
                f"job report, and no child holding one, on {where}")
        notes = [*self.unread, "pull requests are not read at Stop time"]
        return f"{text} ({'; '.join(notes)})"


def _report_why(host: str, row: dict) -> str:
    pr = (f" on {row['repo']}#{row['pr']}" if row.get("repo") and row.get("pr") else
          " with no pull request")
    state = ("in review or awaiting acceptance" if row.get("verdict") != "blocked"
             else "held after a blocked report")
    return f"{row['name']}{f' on {host}' if host else ''} reported {row['verdict']}{pr}: {state}"


@dataclass
class JobRecords:
    """The job half of the holdings, as read: (host, row) lists and what was not
    read. Kept apart from the board, because ranks 2 and 2a read one ledger but
    may see different board rows: holdings kept from the first board never knew
    the parents that only the second one names."""
    jobs: list
    reports: list
    unknown: str
    unread: list
    peers: tuple


def job_records(root, *, peers=None, now=None, max_age=None) -> JobRecords:
    """This host's ledger and queue and the peer census cache. A Stop hook fires
    every turn, so the other hosts are read from the census cache that admission
    and tend keep, never over ssh."""
    from . import peer_items
    local = peer_items.census_rows(root)
    rows = [("", r) for r in local or ()]
    unknown = "this host's job ledger is unreadable" if local is None else ""
    mine = peer_items.census_reports(root, now=now)
    reports = [("", r) for r in mine or ()]
    unread = [] if mine is not None else ["this host's finished-job record is unreadable"]
    names: tuple = ()
    if peers:
        names = tuple(sorted(p.name for p in peers.values()))
        remote, theirs, missing, unreported = peer_items.cached_census(
            root, peers, now=now,
            max_age=peer_items.JOBS_MAX_AGE if max_age is None else max_age)
        rows += remote
        reports += theirs
        if missing:
            unknown = "; ".join(filter(None, (
                unknown, f"jobs on other host(s) UNKNOWN: {', '.join(missing)}")))
        if unreported:
            unread.append(f"finished jobs on {', '.join(unreported)} UNKNOWN: "
                          "its census predates them")
    return JobRecords(jobs=rows, reports=reports, unknown=unknown, unread=unread, peers=names)


def job_holdings(records: JobRecords, board=(), *, now=None) -> Holdings:
    """What `records` say holds an item, over the board rows already read.

    A parent (a row's `parent`) is held while a child is, because the child
    carries its work. Nothing is inferred from the spelling of an id."""
    import time
    from .peer_items import report_holds
    now = time.time() if now is None else now
    board = {str(r["id"]): r for r in board if isinstance(r, dict) and r.get("id")}
    parents = {ident: str(r["parent"]) for ident, r in board.items() if r.get("parent")}
    held: dict = {}
    for host, r in records.jobs:
        why = f"{r['name']}{f' on {host}' if host else ''} ({r['state']})"
        for key in (r["item"], *(r.get("members") or ())):
            held.setdefault(key, why)
    newest: dict = {}
    for host, r in records.reports:
        if r["item"] not in newest or r["ended_at"] > newest[r["item"]][1]["ended_at"]:
            newest[r["item"]] = (host, r)
    reopened = {}
    for item, (host, r) in newest.items():
        if report_holds(r, board.get(item), now):
            held.setdefault(item, _report_why(host, r))
        elif r["verdict"] != "blocked":
            reopened[item] = (host, r["name"], r["settled"][1])
    for child, why in list(held.items()):
        seen, up = {child}, parents.get(child)
        while up and up not in seen:
            held.setdefault(up, f"child {child}: {why}")
            seen.add(up)
            up = parents.get(up)
    return Holdings(held=held, reopened=reopened, unknown=records.unknown, unread=records.unread,
                    peers=records.peers)


def p0_job_holdings(plate, h: Holdings):
    """(plate without held items, UNKNOWN items, why) for rank 2a.

    The gate counted unowned P0s as unworked while a job on the other host ran
    them, and while a finished job's pull request waited in review: of 8 P0s
    one stop listed as unworked that a dry-run spawn would have queued, all 8
    had a job that ended today with a pull request or a result. A missing or
    old census makes every unheld unassigned item UNKNOWN, never "nobody is
    working"."""
    free = [i for i in plate if i.id not in h.held]
    if not h.unknown:
        return free, [], ""
    # The administrator's own items stay countable: it holds them, so another
    # host's unread census cannot turn them into somebody else's work.
    return ([i for i in free if i.owner], [i for i in free if not i.owner], h.unknown)


def _top(items) -> tuple[str, str]:
    top = ", ".join(_name(i) for i in items[:3])
    return top, (f" (+{len(items) - 3} more)" if len(items) > 3 else "")


def _p0_unchanged(inp: Inputs) -> bool:
    return inp.p0_last is not None and p0_state(inp) == inp.p0_last


def _name(item: P0Item) -> str:
    title = item.title if len(item.title) <= 60 else item.title[:57] + "..."
    return f"{item.id} ({title})" if title else item.id


def p0_state(inp: Inputs) -> str:
    """The (startable plate, capacity) fingerprint rank 2a refuses to block on
    twice. Only the first NAMED_ITEMS of the plate count, in any order: over
    the whole plate, any P0 that came or went blocked again. Capacity is by its
    three numbers and the free crew's names only when unassigned work can use
    them. Unrelated capacity churn must not re-arm a block over the
    administrator's own P0s.

    UNKNOWN items add their ids and reason, with the census age taken out:
    the age grows on every stop, and a key that changes on every stop would
    block on every stop. With nothing UNKNOWN the key is what it always was."""
    startable = inp.p0_startable + inp.p0_unknown_startable
    ids = ",".join(sorted(i.id for i in inp.p0_startable[:NAMED_ITEMS]))
    c = inp.capacity
    unassigned = any(not item.owner for item in startable)
    own = any(item.owner for item in startable)
    crew = c.free_crew if unassigned else ()
    key = (f"{ids}|crew={','.join(sorted(crew))}"
           f"|eph={c.spawnable_slots if unassigned else 0}"
           f"|self={c.self_slots if own else 0}")
    if unknown := inp.p0_unknown_startable:
        why = re.sub(r"\d+(?:s| min| h) old", "old", inp.p0_unknown_why)
        key += (f"|unknown={','.join(sorted(i.id for i in unknown[:NAMED_ITEMS]))}"
                f"|why={why}")
    return key


def p0_ledger_update(inp: Inputs, verdict: Verdict) -> str | None:
    """What the rank-2a ledger should hold after this verdict, or None to leave
    it alone. Pure, so the no-loop property is testable without a disk.

    - rank 2a blocked: the state it judged.
    - a rank ABOVE 2a decided first (urgent, wake budget, Rule Zero, stood-down,
      fail-open): untouched — 2a never looked, so it must not be marked seen.
    - the plate is startable and UNCHANGED (whatever lower rank then decided):
      kept — this is the no-loop property.
    - otherwise 2a found nothing startable, so clear ("") — a plate that
      empties and refills is a new state and blocks again.
    """
    if inp.role != "administrator":
        return None
    if verdict.by == BY_P0_PLATE:
        return p0_state(inp)
    if verdict.by in (BY_URGENT, BY_ADMIN_BUDGET, BY_RULE_ZERO, BY_STOOD_DOWN,
                      BY_ERROR):
        return None
    if (inp.p0_startable or inp.p0_unknown_startable) and _p0_unchanged(inp):
        return inp.p0_last
    if inp.zero_unchanged:
        return None          # Rule Zero offered the plate; 2a did not judge it
    return ""


class P0Ledger:
    """`<root>/stop-policy/<agent>.p0.json`: the state rank 2a last judged. A
    missing or unreadable ledger reads as None, i.e. "never judged", so the
    worst case of a lost ledger is one extra block, never a silent one."""

    kind = "p0"

    def __init__(self, root):
        from pathlib import Path
        self._dir = Path(root) / "stop-policy"

    def _path(self, me: str):
        return self._dir / f"{me}.{self.kind}.json"

    def last(self, me: str) -> str | None:
        try:
            value = json.loads(self._path(me).read_text()).get("state")
        except (OSError, ValueError, AttributeError):
            return None
        return value if isinstance(value, str) else None

    def record(self, me: str, state: str) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        tmp = self._path(me).with_suffix(".tmp")
        tmp.write_text(json.dumps({"state": state}))
        os.replace(tmp, self._path(me))


class ZeroLedger(P0Ledger):
    """`<root>/stop-policy/<agent>.rule-zero.json`: the state rank 2 last blocked on."""

    kind = "rule-zero"


def _batch_is_stale(inp: Inputs) -> bool:
    """Has the pending batch gone unread longer than the operator allows?

    max_quiet_minutes is NOT a schedule to wake on — it is a bound on how long a
    pending batch may sit while nothing pushes. 0 disables it, which is a
    legitimate choice: `st fleet tend` pushes, and a push is a wake with a REASON, which
    beats a timer every time.
    """
    cap = inp.hibernate.max_quiet_minutes if inp.hibernate else 0
    if not cap or not inp.pending:
        return False
    if inp.minutes_quiet is None:
        return True          # never woken -> read the batch once, start the clock
    return inp.minutes_quiet >= cap


# --- gathering --------------------------------------------------------------

def gather(root, me: str, *, reg=None, panes=None, runtime=None,
           events=None, wake_log=None, now=None, p0_reader=None,
           p0_ledger=None, directive_ledger=None, zero_ledger=None) -> Inputs:
    """One sweep. Every dependency injectable so a test drives the ranks without
    tmux or bd."""
    import time
    reg = reg if reg is not None else FilesRegistry(root / "crew")
    panes = panes if panes is not None else Tmux()
    runtime = runtime if runtime is not None else ClaudeRuntime(
        panes, lambda card: None, root=root)
    events = events if events is not None else FilesEvents(root / "events")

    role = "worker"
    try:
        role = reg.get(me).role
    except Exception as e:  # noqa: BLE001 — unknown identity: the safe role
        # LOUD. Degrading to `worker` disables BOTH Rule Zero and hibernate, so a
        # silent fall-through here makes a coordinator quietly stop coordinating —
        # the same shape as the failures this whole module is consolidating. Fail
        # open, but never fail open quietly.
        print(f"stop_policy: could not read my own card ({e!r}) — treating "
              f"{me!r} as a worker, so Rule Zero and hibernate are OFF this stop",
              file=sys.stderr)

    pending = stop_event.pending_for_stop(root, events, me, role)
    # WHO IS MID-FLIGHT — measured once, here, in the same sweep as every other
    # rank, so the block decision and the drain that follows it cannot disagree
    # about who is busy. A failure to measure leaves the sender OUT of the set,
    # i.e. treated as deliverable: same fail-open as `_drain` without a pane
    # backend. `_liveness` is imported rather than reimplemented on purpose —
    # two copies of this predicate is how rank 4 and the drain drifted apart.
    busy: set = set()
    # Senders whose pane waits on a question, or could not be read: their stop
    # is shown at once, never quieted (quiet_stops). Measured: a pane WAITING on
    # a question was consumed as an idle turn end on a standing item.
    waiting: set = set()
    for name in {e.frm for e in pending}:
        try:
            verdict = stop_event._liveness(reg, panes, runtime.shows_ready_ui, name)
            if verdict == triage.BUSY:
                busy.add(name)
            elif verdict == triage.WAITING:
                waiting.add(name)
        except Exception as e:  # noqa: BLE001 — unreadable pane is not busy
            waiting.add(name)
            print(f"stop_policy: could not read liveness for {name!r} ({e!r}) "
                  f"— treating as deliverable", file=sys.stderr)
    # Consume before deciding: an ALLOW must not leave obsolete events to
    # wake the administrator later when the sender becomes idle again.
    discarded = {e.id for e in stop_event.discard_busy(events, me, busy, pending)}
    pending = [e for e in pending if e.id not in discarded]
    inp = Inputs(me=me, role=role, pending=pending, busy_senders=busy)
    try:
        standing, inp.quiet, inp.unlabelled = quiet_stops(root, reg, pending, busy,
                                                          now=now, waiting=waiting)
    except Exception as exc:  # noqa: BLE001 — unread: every stop stays deliverable
        print(f"stop_policy: turn-end read FAILED ({exc!r}) — every stop is "
              "deliverable", file=sys.stderr)
        standing = set()
    if standing:
        # Not delivered at all: no job can do the item and the event carries
        # nothing else (quiet_stops checked depth, stop intent and pane). Consumed, not left to pile up one per turn of the lead.
        dropped = events.drain(me, lambda e: e.id in standing)
        if dropped:
            print(f"stop_policy: consumed {len(dropped)} turn end(s) on a standing "
                  "item no job can do: " + ", ".join(sorted({e.frm for e in dropped})),
                  file=sys.stderr)
        inp.pending = [e for e in pending if e.id not in standing]

    if role != "administrator":
        # Rule Zero and hibernate are the coordinator's. A lead's drain is how it
        # ABSORBS its reports; sleeping it would hold back the absorbing half of
        # the tier while the delegating half kept running.
        return inp

    # Rule Zero and rank 2a must judge the same board snapshot. Include my
    # plate in Rule Zero's scoped read so rank 2a never needs a second query.
    queue = None

    def queue_reader(*, owners):
        nonlocal queue
        if queue is None:
            queue = feed_mod.queue_state(root, reg, owners=sorted(set(owners) | {me}))
        return queue

    cfg, err = config.load_or_default(root)
    inp.pool = pool = stop_pool.read(root, cfg, err, now=now)
    if pool is None:
        slots = ephemeral_free_slots(root)
        queued = ephemeral_queued(root) if slots else 0
    else:
        slots, queued = pool.startable, pool.launchable
    records, board = None, {}

    def read_holdings(rows):
        """One read of the jobs per stop, over every board row seen so far."""
        nonlocal records
        if records is None:
            records = job_records(root, peers=cfg.host_peers, now=now)
        for r in rows:
            if isinstance(r, dict) and r.get("id"):
                board[r["id"]] = {**r, **board.get(r["id"], {})}
        return job_holdings(records, board.values(), now=now)

    recruiting = pool is not None and pool.recruits
    inp.zero_last = (zero_ledger or ZeroLedger(root)).last(me)
    try:
        if pool is None:
            free, ready, held = feed_mod.gate_inputs(
                root, reg, panes, runtime, me, queue_reader=queue_reader)
            idle = bool(free)
        else:
            # No slot to fill, no board read: the rank could not fire.
            free, idle = [], bool(pool.startable)
            ready, held = [], []
            if idle:
                rows = queue_reader(owners=[me])[0]
                if not pool.ordinary:
                    rows = [row for row in rows if _plate_order(row)[0] == 0]
                if recruiting:
                    # The recruiter skips finished items even after reopening.
                    # Only those exceptions need a hand start.
                    h = read_holdings([*queue[0], *queue[1]])
                    inp.zero_reopened = h.reopened
                    rows = [r for r in rows if r.get("id") in h.reopened
                            and r["id"] not in h.held]
                ready, held = feed_mod.pool_inputs(root, reg, rows)
        count = ready if isinstance(ready, int) else None  # a bare count names nothing
        ready = [] if count is not None else list(ready)
        if queue is not None:
            # A scoped board read is in no order, and only the first are named.
            place = {str(r.get("id")): _plate_order(r) for r in queue[0]}
            ready.sort(key=lambda item: place.get(str(item[0]), (UNRANKED,)))
        if idle and ready and not recruiting:
            # The same holdings rank 2a reads: an item a job, ticket or
            # finished job's report holds is not dispatchable work. Measured:
            # of six items this rank offered, none could start (merged pull
            # requests, one approved and on hold, one gated).
            try:
                # The board gate_inputs already read, for parents; never a
                # second read.
                seen = queue or ((), ())
                h = read_holdings([*seen[0], *seen[1]])
                if pool is not None:
                    inp.zero_reopened = h.reopened
                ready = [item for item in ready if item[0] not in h.held]
            except Exception as exc:  # noqa: BLE001 — keep the unfiltered list
                print(f"stop_policy: Rule Zero holdings read FAILED ({exc!r}) — "
                      "judging the unfiltered ready list", file=sys.stderr)
        inp.free_feedable = free
        inp.dispatchable_items = ready if idle else []
        inp.dispatchable = (count if count is not None else len(ready)) if idle else 0
        if inp.dispatchable:
            inp.dispatchable_rest = _rest_command(root)
        inp.throttled = len(held)
        inp.throttled_ids = {item[0] for item in held}
        inp.throttled_why = held[0][2] if held else ""
    except Exception as exc:      # noqa: BLE001 — fail open: no gate, no block
        print(f"stop_policy: Rule Zero feed-path read FAILED ({exc!r}) — "
              "ALLOWING this stop because the gate cannot prove work is dispatchable",
              file=sys.stderr)
        inp.free_feedable, inp.dispatchable, inp.dispatchable_items = [], 0, []

    try:
        # No possible capacity, no board read: the rank could not fire.
        if inp.free_feedable or slots or cfg.fleet.admin_self_slots:
            rows: list = []
            plate, in_flight, inp.p0_held = gather_p0(
                root, reg, me,
                p0_reader=p0_reader or (lambda: queue_reader(owners=[me])),
                held_ids=inp.p0_held_ids, rows_out=rows)
            h = read_holdings(rows)
            inp.p0_plate, inp.p0_unknown, inp.p0_unknown_why = p0_job_holdings(
                plate, h)
            inp.p0_unworked_why = h.why_unworked()
            inp.capacity = Capacity(
                free_crew=tuple(inp.free_feedable), ephemeral_slots=slots,
                self_slots=max(0, cfg.fleet.admin_self_slots - in_flight),
                pool_recruits=bool(cfg.ephemeral.recruit), queued=queued,
                pool=pool is not None)
            inp.p0_last = (p0_ledger or P0Ledger(root)).last(me)
    except Exception as exc:      # noqa: BLE001 — fail open: no plate, no block
        print(f"stop_policy: P0-plate read FAILED ({exc!r}) — rank 2a is OFF "
              "this stop", file=sys.stderr)
        inp.p0_plate, inp.capacity, inp.p0_held = [], Capacity(), 0
    try:
        from . import directive_compliance as dc
        inp.directives, _age = dc.latest(root, now=now)
        inp.directive_last = (directive_ledger or dc.Ledger(root)).last(me)
    except Exception as exc:      # noqa: BLE001 — fail open: no record, no block
        print(f"stop_policy: directive compliance read FAILED ({exc!r}) — rank "
              "2b is OFF this stop", file=sys.stderr)
        inp.directives = []
    if err:
        print(f"stop_policy: {err} — running with hibernate OFF", file=sys.stderr)
    policy = cfg.admin_wake_budget
    if policy.mode != "off" and me in policy.agents:
        inp.admin_wake_mode = policy.mode
        try:
            card = reg.get(me)
            # Read the SAME lane/account governor as dispatch; no inferred
            # Claude membership and no cross-provider quota borrowing.
            from .harness import for_card
            if for_card(card, root=root).name == "claude":
                verdict = feed_mod.haul_governor_verdict(root, card)
                if verdict is not None and not verdict.signal_lost:
                    inp.admin_usage_pct = verdict.by_window.get("seven_day")
                last = (wake_log or WakeLog(root)).last(me)
                if last is not None:
                    inp.admin_wake_elapsed = (now if now is not None else time.time()) - last
            else:
                inp.admin_wake_mode = "off"
        except Exception as exc:  # fail open, explicitly UNKNOWN
            print(f"admin_wake_budget: evidence UNKNOWN ({type(exc).__name__})",
                  file=sys.stderr)
    inp.fleet = cfg.fleet
    if cfg.fleet.max_load_per_core:
        inp.load_per_core = _load_per_core()
    if cfg.hibernate.enabled:
        inp.hibernate = cfg.hibernate
        log = wake_log if wake_log is not None else WakeLog(root)
        inp.minutes_quiet = log.minutes_since(me, now or time.time())
    return inp


class UnlabelledLedger(P0Ledger):
    """`<root>/stop-policy/<holder>.unlabelled.json`: the item and status of
    an item lacking a repository label that the administrator was last shown
    for that holder. Lost or unreadable, it reads as "never shown": the worst
    case is one extra block, never a stop that is never shown."""

    kind = "unlabelled"


def record_unlabelled(root, inp: Inputs, verdict: Verdict) -> None:
    """Mark each item lacking a repository label as shown, holder by holder,
    once a stop BLOCKED and so delivered it. An ALLOW records nothing: that
    stop showed nothing, and the next one must still show it."""
    if not (verdict.block and inp.unlabelled):
        return
    try:
        ledger = UnlabelledLedger(root)
        for holder, state in inp.unlabelled.values():
            ledger.record(holder, state)
    except Exception as exc:  # noqa: BLE001 — unrecorded: shown again
        print(f"stop_policy: unlabelled-item ledger write FAILED ({exc!r})",
              file=sys.stderr)


# How long a lead's turn end with an unchanged plate waits before it blocks the
# administrator: the minutes the "idle-with-ready" directive check counts as
# idle. A deployment binds that check in `[directives.<key>] check =
# "idle-with-ready:idle_minutes=N"`; the built-in value is only the default.
# Below it, a lead is between two turns and takes its next message itself.
def quiet_turn_minutes(root=None) -> float:
    from .directive_compliance import BUILTIN_DEFAULTS, parse_check
    default = float(BUILTIN_DEFAULTS["idle-with-ready"]["idle_minutes"])
    if root is None:
        return default
    cfg, error = config.load_or_default(root)
    if error:
        print(f"stop_policy: config unreadable ({error}) — quiet turn ends use the "
              f"built-in {default:g} min", file=sys.stderr)
        return default
    bound = []
    for directive in getattr(cfg, "directives", ()) or ():
        try:
            name, values = parse_check(directive.check or "")
        except ValueError:
            continue
        if name == "idle-with-ready":
            bound.append(float(values["idle_minutes"]))
    # Two bindings disagree: the shorter wait, so neither one is outwaited.
    return min(bound) if bound else default


def _spawnable_now(root) -> int:
    queued = ephemeral_queued(root)
    if queued is None:
        raise RuntimeError("ephemeral queue unreadable")
    return max(0, ephemeral_free_slots(root) - queued)


def carries_more(e, waiting=()) -> str:
    """Why event `e` says more than "this agent ended a turn", or "".

    Measured in review: a lead past the cycle threshold, a stop whose Jev
    intent was "blocked", and a pane waiting on a question were each consumed
    as an idle turn end on a standing item, so the administrator never saw
    them. Each is something the administrator must act on, so none is quiet."""
    if e.context_k is not None and e.context_k >= triage.CYCLE_THRESHOLD_K:
        return f"past the cycle threshold at {int(e.context_k)}k"
    if e.detail and "Stop intent (Jev inferred" in e.detail:
        return "carries a stop intent"
    if e.frm in waiting:
        return "its pane waits on a question, or could not be read"
    return ""


def quiet_stops(root, reg, pending, busy=(), *, now=None, plate=None,
                spawnable=None, shown=None, limit=None,
                waiting=()) -> tuple[set, dict, dict]:
    """(standing, quiet, unlabelled): ordinary stop events that are no reason
    to block, and the ones shown now for an item lacking a repository label.

    Measured: six times in one day a lead ending a turn on its standing item
    (labelled no-repo, never closes) blocked the administrator with "start a
    job for ITEM", with the pool full each time.

    standing    event ids whose sender holds, now and at the stop, an item
                labelled no-repo (job_first.no_job_reason). Never delivered.
    quiet       event id -> why. Left pending, so a later block delivers it:
                - a LEAD's turn end younger than quiet_turn_minutes(root)
                  whose plate has not changed since, unless a free slot could
                  start its item now. Once older it blocks, but only at the
                  next stop the administrator's hook sees: nothing wakes for it.
                - a turn end on an item lacking a repository label, when the
                  administrator was already shown that holder, item and status.
    unlabelled  event id -> (holder, "item|status") for an item lacking a
                repository label in a state not shown yet: delivered, and
                recorded as shown once the stop blocks (run).

    A risen, governance or notice event is never any of them, nor one that
    carries more (carries_more: past the cycle threshold, a stop intent, or a
    sender in `waiting`, whose pane waits on a question or was unread). Every
    read that fails keeps the event deliverable: a failed read blocks, never
    quiets. `plate`, `spawnable`, `shown` (holder -> last shown state) and
    `limit` are injectable."""
    import time
    ordinary = [e for e in pending
                if not (is_governance(e.reason) or is_notice(e.reason) or e.rose)
                and e.frm not in busy and not carries_more(e, waiting)]
    if not ordinary:
        return set(), {}, {}
    if plate is None:
        plate = stop_event._plate_reader(root, require_complete=True,
                                         owners=sorted({e.frm for e in ordinary}))
    if shown is None:
        shown = UnlabelledLedger(root).last
    now = time.time() if now is None else now
    limit = quiet_turn_minutes(root) if limit is None else limit
    items: dict = {}
    standing, quiet, unlabelled = set(), {}, {}
    free = None
    for e in ordinary:
        if e.frm not in items:
            try:
                items[e.frm] = (True, plate(e.frm))
            except Exception:  # noqa: BLE001 — unread plate: keep the event
                items[e.frm] = (False, None)
        read, item = items[e.frm]
        if not read:
            continue
        now_held = (item.id, item.status) if item else (None, None)
        if item is not None and e.item == item.id and job_first.no_job_reason(item):
            standing.add(e.id)
            continue
        if item is not None and e.item == item.id and job_first.lacks_repo_label(item):
            state = f"{item.id}|{item.status}"
            try:
                seen = shown(e.frm)
            except Exception:  # noqa: BLE001 — unread ledger: show it again
                seen = None
            if seen == state:
                quiet[e.id] = (f"{e.frm} on {item.id}, which lacks a repository "
                               "label: already shown in this state")
            else:
                unlabelled[e.id] = (e.frm, state)
            continue
        try:
            role = reg.get(e.frm).role
        except Exception:  # noqa: BLE001 — unknown sender: deliver as before
            continue
        age = now - e.ts if e.ts else None
        if (role != "lead" or age is None or age >= limit * 60
                or now_held != (e.item, e.item_status)):
            continue
        if item is not None:
            if free is None:
                try:
                    free = (spawnable() if spawnable is not None
                            else _spawnable_now(root))
                except Exception:  # noqa: BLE001 — unread pool: deliver
                    free = 1
            if free > 0:
                continue      # a job could start its item now: deliver
        quiet[e.id] = (f"{e.frm} ended a turn {int(age // 60)}m ago, plate "
                       f"unchanged (under {limit:g} min)")
    return standing, quiet, unlabelled


def ephemeral_queued(root) -> int | None:
    """Tickets queued on this host that will take a free slot first, or None
    when the queue cannot be read.

    Only a ticket that can launch now counts (stop_pool.queue): one that waits
    for an account or for another job to end leaves the slot empty."""
    try:
        import time
        from . import ephemeral as eph
        cfg, _err = config.load_or_default(root)
        policy = eph.pooled(cfg.ephemeral, eph.pool_state(root))
        return stop_pool.queue(root, eph.records(root), policy, time.time())[1]
    except Exception as exc:  # noqa: BLE001 — UNKNOWN, named by describe()
        print(f"stop_policy: ephemeral queue read FAILED ({exc!r}) — queue UNKNOWN",
              file=sys.stderr)
        return None


def ephemeral_free_slots(root) -> int:
    """Free ephemeral-agent slots — THE PLUG for aegis-c01c.2.

    That bead ships `shantytown.ephemeral.free_slots(root) -> int` (cap minus
    running, governor-aware). Until it does, the import fails and the answer is
    0: no slots, so rank 2a counts only crew and the administrator's own slots.
    A failure inside a present module is also 0, loudly — claiming capacity we
    could not measure would demand starts that would then be refused.
    Match spawn's host administrator and unattended UID gate before counting:
    a nominal slot that cannot launch must not block the administrator's stop.
    """
    try:
        from . import ephemeral  # type: ignore[attr-defined]
    except ImportError:
        return 0
    try:
        cfg, error = config.load_or_default(root)
        if error:
            raise ValueError(error)
        if stop_pool.launch_gate(root, cfg):
            return 0
        return max(0, int(ephemeral.free_slots(root)))
    except Exception as exc:  # noqa: BLE001
        print(f"stop_policy: ephemeral slot read FAILED ({exc!r}) — counting 0",
              file=sys.stderr)
        return 0


def _owner(row: dict) -> str:
    return str(row.get("assignee") or "").split("/")[-1]


def _deferred_now(row: dict, now) -> bool:
    from datetime import datetime
    value = row.get("defer_until")
    if not isinstance(value, str) or not value:
        return False
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return True          # cannot show it is due: not startable
    if when.tzinfo is None:
        return True
    return when > now


UNRANKED = 99


def _plate_order(row: dict):
    from .protocols import rank_order
    try:
        priority = int(row.get("priority"))
    except (TypeError, ValueError):
        priority = UNRANKED
    try:
        return (priority, *rank_order(row.get("rank"), row.get("due_at"),
                                      row.get("created_at")), str(row.get("id")))
    except (TypeError, ValueError):
        # Malformed rank evidence sorts last within its priority, never drops.
        # A number, because a tuple here cannot be compared with rank_order's
        # leading bool and one bad row then failed the whole sort.
        return (priority, 2, str(row.get("id")))


def p0_plate(ready_rows, active_rows, me: str, *, admits=None, now=None, held_ids=None, focus_epics=(), focus_rows=None):
    """(ordered P0 plate, my in-flight count, governor-held count) from rows.

    Pure over tracker rows. A row is on the plate when it is READY (the reader
    already proved open + unblocked), priority 0, not deferred into the future,
    unassigned or mine, and passes `feed_check.dispatchable`'s exclusions (epic,
    parked, feed:manual, message, ask, decision, unfeedable) — the same predicate
    Rule Zero uses, applied with the owner stripped so my own items are judged
    by it too. Unassigned items the governor's floor refuses are HELD, not
    plate: rank 2a must not demand a start that `st go` would refuse.
    """
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    cands = []
    for row in ready_rows:
        try:
            prio = int(row.get("priority"))
        except (TypeError, ValueError):
            continue
        if prio != 0 or _owner(row) not in ("", me) or _deferred_now(row, now):
            continue
        cands.append(row)
    ok = {bid for bid, _ in feed_mod.dispatchable(
        set(), [{**row, "assignee": None} for row in cands])}
    plate, held = [], 0
    from .epic_focus import belongs, focus_ids
    context = list(focus_rows) if focus_rows is not None else list(ready_rows) + list(active_rows)
    focus = focus_ids(context, focus_epics)
    by_id = {r['id']: r for r in context}
    for row in sorted(cands, key=lambda r: (not belongs(r, focus, by_id), _plate_order(r))):
        if row.get("id") not in ok:
            continue
        owner = _owner(row)
        if not owner and admits is not None and admits(feed_mod._Item(row)):
            held += 1
            if held_ids is not None:
                held_ids.add(str(row.get("id")))
            continue
        plate.append(P0Item(id=str(row.get("id")), title=str(row.get("title") or ""),
                            owner=owner))
    in_flight = sum(1 for row in active_rows
                    if _owner(row) == me and row.get("status", "in_progress") == "in_progress")
    return plate, in_flight, held


def gather_p0(root, reg, me: str, *, p0_reader=None, held_ids=None, rows_out=None):
    """Read the board ONCE for rank 2a: ready rows scoped to me + unassigned,
    and my active rows. `rows_out`, when given, receives every row read, so
    the holdings can walk parents without a second read. Raises; the caller
    fails open."""
    if p0_reader is not None:
        ready_rows, active_rows = p0_reader()
    else:
        ready_rows, active_rows = feed_mod.queue_state(root, reg, owners=[me])
    from .epic_focus import configured
    focus, focus_rows = (), list(ready_rows) + list(active_rows)
    try:
        focus = configured(root)
        if p0_reader is None:
            tracker = feed_mod._br_tracker(root, reg)
            projection = getattr(tracker, 'ranking_rows', None)
            if callable(projection):
                packet = projection()
                if packet is not None:
                    focus_rows = packet[1]
    except Exception as exc:
        # Advisory ordering must not erase an independently proven P0 plate.
        print(f"focus epic ordering UNKNOWN ({type(exc).__name__})", file=sys.stderr)
    if rows_out is not None:
        rows_out.extend(focus_rows)
    return p0_plate(feed_mod.startable_here(root, reg, ready_rows), active_rows, me,
                    focus_epics=focus, focus_rows=focus_rows,
                    admits=feed_mod.governor_admits(root), held_ids=held_ids)


def _load_per_core() -> float | None:
    """1-minute load average per CPU. None when it cannot be read — and None means
    the capacity check does not fire, because refusing to dispatch on a number we
    could not measure would be the mirror of the bug (#23)."""
    try:
        import os as _os
        cores = _os.cpu_count() or 1
        return _os.getloadavg()[0] / cores
    except Exception:      # noqa: BLE001 — no /proc/loadavg, no answer
        return None


def read_hook_payload() -> dict:
    """Read this hook's stdin payload ONCE; {} for a terminal or unreadable input.

    Hook stdin is a single stream. A second reader in the same process gets an
    empty stream: on the worker host the spec-boundary read drained it before stop_advice,
    so every such Stop wrote a NULL session identity (aegis-zxor). Read here and
    pass the dict down instead of reading again.
    """
    try:
        payload = {} if sys.stdin.isatty() else json.load(sys.stdin)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def stop_advice(root, card, payload=None):
    """One payload consumer for optional memory advice and existing context hints."""
    from . import context_hint, ruling_memory, cycle
    # A self-cycle waiter needs this turn to become idle. Re-blocking for
    # context or self-feed wakes it again forever. Refused/stale requests need
    # the agent back; an automatic request must not preempt its current work.
    if root is not None:
        requests = cycle.Requests(root)
        request = requests.pending().get(card.name)
        if request and not request.get("auto") and not request.get("refused"):
            age = requests.age(request)
            if age is not None and age < cycle.stuck_after():
                print(f"  {card.name}: cycle pending; allowing the stop", file=sys.stderr)
                return True  # no model feedback: allow the idle edge
    if payload is None:
        payload = read_hook_payload()
    if ruling_memory.enabled(root):
        if reason := ruling_memory.check(root, card.name, payload):
            print(json.dumps(dict(decision='block', reason=reason)))
            return True
    if context_hint.emit(root, card, payload=payload):
        return True
    from . import runtime_update
    return runtime_update.emit(root, card, payload)


def admin_stop_stale_ttl(card):
    """Explicit stale ttl for an administrator's stop hook, else None (default tier).

    ST_ADMIN_STOP_STALE_TTL (default 300; unreadable -> default tier).
    """
    if card is None or getattr(card, "role", "") != "administrator":
        return None
    raw = os.environ.get("ST_ADMIN_STOP_STALE_TTL", "300")
    try:
        return float(raw)
    except ValueError:
        return None


def run(root, me: str, **kw) -> int:
    """Gather, decide, emit. Returns the process exit code (always 0 — a stop hook
    that exits non-zero is a stop hook that breaks the agent)."""
    import time
    from . import halt
    if halt.active(root, now=kw.get("now")) is not None:
        return 0  # aegis-c3wr: no Rule Zero wakes while the fleet is halted
    try:
        reg = kw.get("reg") or FilesRegistry(root / "crew")
        try:
            card = reg.get(me)
        except Exception:
            card = None  # gather owns the existing unreadable-card diagnostic
        if card is not None and stop_advice(root, card):
            return 0
        # aegis-jve J3: a stop hook fires every turn; its board reads may be up
        # to stale_ttl() old (own writes invalidate) instead of one live
        # owner-row read per stop.
        from .seeds_read_cache import stale_ok
        # aegis-dnw lever B (Sattler ruling): the administrator stops every
        # 1.5-10 min, so a 60 s tier never hit; allow up to 300 s for that card.
        with stale_ok(admin_stop_stale_ttl(card)):
            inp = gather(root, me, **kw)
        verdict = decide(inp)
        state = p0_ledger_update(inp, verdict)
        if state is not None and state != inp.p0_last:
            try:
                (kw.get("p0_ledger") or P0Ledger(root)).record(me, state)
            except Exception as exc:  # noqa: BLE001 — never fails a stop
                print(f"stop_policy: P0 ledger write FAILED ({exc!r})",
                      file=sys.stderr)
        zstate = zero_ledger_update(inp, verdict)
        if zstate is not None and zstate != (inp.zero_last or ""):
            try:
                (kw.get("zero_ledger") or ZeroLedger(root)).record(me, zstate)
            except Exception as exc:  # noqa: BLE001 — never fails a stop
                print(f"stop_policy: Rule Zero ledger write FAILED ({exc!r})",
                      file=sys.stderr)
        dstate = directive_ledger_update(inp, verdict)
        if dstate is not None and dstate != inp.directive_last:
            try:
                from .directive_compliance import Ledger
                (kw.get("directive_ledger") or Ledger(root)).record(me, dstate)
            except Exception as exc:  # noqa: BLE001 — never fails a stop
                print(f"stop_policy: directive ledger write FAILED ({exc!r})",
                      file=sys.stderr)
        record_unlabelled(root, inp, verdict)
        if inp.admin_wake_mode != "off":
            from .admin_wake_budget import record
            record(root, inp, verdict, now=kw.get("now"))
    except Exception as e:  # noqa: BLE001 — FAIL OPEN, see the module docstring
        print(f"stop_policy: could not decide ({e!r}) — ALLOWING the stop",
              file=sys.stderr)
        return 0

    verdict = _with_lost_starts(root, me, inp, verdict, kw.get("now"))
    print(f"stop_policy: {'BLOCK' if verdict.block else 'ALLOW'} "
          f"({verdict.by}) — {verdict.reason}".rstrip(" —"), file=sys.stderr)

    if not verdict.block:
        return 0

    # DELIVERY. The events half runs through stop_event's existing drain, which
    # owns BLOCK-ONCE, the mid-flight deferral, and the admin workflow
    # enrichment — none of which is reimplemented here. A rank that blocks for a
    # non-event reason (Rule Zero) still drains first, because the coordinator
    # being woken should see everything waiting for it in the same turn.
    payload = _drain_payload(root, me, kw)
    reason = verdict.reason if not payload else f"{verdict.reason}\n\n{payload}"
    # THE ROOT ENFORCES THIS RULE ON THE CREW AND HAD NO CHANNEL FOR ITSELF
    # (aegis-902vnu item 3, the operator: "same with all st agents"). This block payload
    # is the one message a coordinator reads every turn, so it is where its own
    # depth belongs. Prepended, not appended — the drain below it is long, and a
    # handoff line at the bottom of a workflow digest is a line nobody reaches.
    if (own := _own_context_line(root, me, kw)):
        reason = f"{own}\n\n{reason}"
    from .notice_bundle import on_turn
    emitted = False

    def emit(_, text):
        nonlocal emitted
        print(json.dumps({"decision": "block", "reason": reason + "\n\n" + text}), flush=True)
        emitted = True
        return True

    on_turn(root, me, emit)
    if not emitted:
        print(json.dumps({"decision": "block", "reason": reason}))
    if (log := kw.get("wake_log")) is not None or True:
        try:
            (log or WakeLog(root)).record_wake(me, kw.get("now") or time.time())
        except Exception:  # noqa: BLE001 — a ledger must never fail a wake
            pass
    return 0


def _with_lost_starts(root, me: str, inp: Inputs, verdict: Verdict, now=None) -> Verdict:
    """The verdict with every job start that nothing replaced.

    Shown again at every stop, unlike the once-per-state ranks: one message about a
    refused start was missed, and the item stood still for hours. A stand-down and the
    routine-wake budget are decisions to be quiet, so they stay ALLOW and say it."""
    if inp.role != "administrator":
        return verdict
    try:
        from . import lost_starts
        quiet = not verdict.block and verdict.by in (BY_ADMIN_BUDGET, BY_STOOD_DOWN)
        # A quiet verdict shows the agent nothing, so it must not count as having told it.
        tell = lost_starts.notice if quiet else lost_starts.at_stop
        text, unread = tell(root, me, administrator=True, now=now)
        if text and not quiet:
            lost_starts.told(root, me, now=now)
    except Exception as exc:  # noqa: BLE001 — a report never fails a stop
        print(f"stop_policy: lost-start read FAILED ({exc!r})", file=sys.stderr)
        return verdict
    if not text:
        # A record st cannot read is shown, but no turn of the agent can repair it: when
        # it blocked, one torn file held every other stop with no start lost.
        return (Verdict(verdict.block, f"{verdict.reason}\n{unread}".strip(), verdict.by)
                if unread else verdict)
    if quiet:
        return Verdict(False, f"{verdict.reason}\n{text}", verdict.by)
    if verdict.block:
        return Verdict(True, f"{verdict.reason}\n\n{text}", verdict.by)
    return Verdict(True, text, BY_LOST_START)


def _own_context_line(root, me: str, kw) -> str:
    """The coordinator's own context-high line, or '' — ONLY past the line.

    SILENT BELOW THE THRESHOLD, deliberately. handoff_text's own rule is that a
    message re-pushed every few minutes is read once and skipped forever after,
    so a depth report on every stop would train the root to skip the block
    payload — the channel that also carries its wakes and its Rule Zero verdict.

    None (a stop taken mid-turn, no footer to read) is NOT over the line, exactly
    as _my_context_k documents: unknown is not a number.
    """
    from . import handoff_text
    from .triage import CYCLE_THRESHOLD_K
    try:
        reg = kw.get("reg") or FilesRegistry(root / "crew")
        panes = kw.get("panes") or Tmux()
        depth = stop_event._my_context_k(reg, panes, me)
    except Exception:      # noqa: BLE001 — a report must never fail a wake
        return ""
    if depth is None or depth < CYCLE_THRESHOLD_K:
        return ""
    return handoff_text.coordinator_self_handoff(depth, CYCLE_THRESHOLD_K)


def _drain_payload(root, me: str, kw) -> str:
    """The drained events, rendered — or '' if there was nothing (or it failed).

    Captured rather than printed: stop_event._drain emits its own block payload on
    stdout, and TWO payloads in one hook is not a protocol. So this calls it with
    stdout redirected and lifts the reason out.
    """
    import contextlib
    import io
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            stop_event.main(["drain", "--root", str(root)])
    except Exception:      # noqa: BLE001 — a failed drain must not lose the block
        return ""
    out = buf.getvalue().strip()
    if not out:
        return ""
    try:
        return json.loads(out).get("reason", "")
    except ValueError:
        return ""


@declared_command("stop_policy")
def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    me_env = os.environ.get("SHANTY_AGENT")
    if not me_env:
        print("stop_policy: $SHANTY_AGENT is unset — cannot resolve identity",
              file=sys.stderr)
        return 1
    root = stop_event._root(argv)
    reg = FilesRegistry(root / "crew")
    panes = Tmux(socket=stop_event.declared_socket(root))
    me = stop_event._stop_identity(reg, panes, me_env)
    if me is None:
        return 1
    # RANK 0, before any verdict: route and persist MY OWN stop event upward.
    # Survival, not a decision — a verdict must not be able to lose the event.
    try:
        if reg.get(me).role != "administrator":
            stop_event.main(["send", "--root", str(root)])
    except Exception as e:  # noqa: BLE001 — reported, never swallowed
        print(f"stop_policy: could not persist my own stop event ({e!r})",
              file=sys.stderr)
    from . import agent_hold
    if reg.get(me).role == "administrator":
        agent_hold.finish_turn(root, me)
    if agent_hold.reason(root, me):
        return 0
    return run(root, me)


if __name__ == "__main__":
    raise SystemExit(main())
