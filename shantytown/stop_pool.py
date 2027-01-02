"""The job pool as one administrator stop reads it.

# arming: library; stop_policy is the caller.

Where a deployment runs a job pool, ready work is started by the pool and its
queue, so a free crew agent is no reason to block a stop. What is left to ask is
whether a slot is free that nothing queued will take. Both halves were read too
simply: every queued ticket counted as taking a slot, also one that waits for an
account or for another job to end, and the gate let the administrator stop
beside a slot that stayed empty.

Local reads only: a Stop hook fires every turn. A pool that cannot be read is
UNKNOWN, which is said and never blocks.
"""
from __future__ import annotations

import time
from collections import Counter
from dataclasses import dataclass, field
from enum import IntEnum

from . import ephemeral as eph

NO_SLOT = "without a free slot"
NOT_DUE = "not due yet"
NO_ACCOUNT = "waiting for an account"
AT_LIMIT = "over a harness or job limit"
LOST = "launch UNKNOWN"
ALERT = "waiting for its alert check"


@dataclass(frozen=True)
class Pool:
    size: int = 0
    used: int = 0
    ordinary: int = 0
    p0: int = 0
    queued: int = 0             # tickets that have no job yet
    planned: int = 0            # launches already charged to ordinary and P0 room
    waiting: dict = field(default_factory=dict)     # why the others cannot -> count
    hold: str = ""              # why no job can start here, whatever the slots
    recruits: bool = False
    unknown: str = ""

    @property
    def free(self) -> int:
        return 0 if self.unknown or self.hold else max(0, self.size - self.used)

    @property
    def launchable(self) -> int:
        """Tickets still competing for the openings handed to rank 2a.

        Capacity discounts pending launches itself. A ticket in the drain
        plan already occupies its slot and must not be charged twice.
        """
        return self.queued - self.planned - sum(self.waiting.values())

    @property
    def startable(self) -> int:
        """Task openings including those only a P0 may use."""
        return self.p0 if self.free else 0

    def stuck(self) -> str:
        """The queued tickets that leave a free slot empty, and why, or ''."""
        if not self.waiting:
            return ""
        why = ", ".join(f"{n} {reason}" for reason, n in sorted(self.waiting.items()))
        return f"{sum(self.waiting.values())} queued ticket(s) cannot launch now ({why})"

    def note(self) -> str:
        """The one line an allowed stop says about the pool, or ''."""
        if self.unknown:
            return (f"Job pool UNKNOWN ({self.unknown}): not blocking over slots that "
                    "were not read.")
        if self.hold:
            return f"Job pool takes no new job now ({self.hold}); {self.queued} ticket(s) queued."
        if not self.free:
            return (f"Job pool full: {self.used} of {self.size} slot(s) in use, "
                    f"{self.queued} ticket(s) queued.")
        if self.planned:
            return (f"Job pool has {self.free} free slot(s) and {self.queued} ticket(s) queued, "
                    f"{self.planned} can launch now. {self.startable} task opening(s) remain, "
                    f"{self.ordinary} ordinary.")
        if self.recruits:
            return f"Job pool has {self.free} free slot(s) and recruits its own work."
        if not self.p0:
            return f"Job pool has {self.free} free slot(s) but no task capacity."
        if self.p0 > self.ordinary:
            return (f"Job pool has {self.ordinary} ordinary task opening(s), "
                    f"{self.p0 - self.ordinary} more only for P0. {self.stuck()}").strip()
        return f"Job pool has {self.free} free slot(s); {self.stuck()}." if self.waiting else ""


def launch_gate(root, cfg, *, owner=None) -> str:
    """Why spawn would refuse every job on this host, or ''. Spawn's own two
    gates: a slot that no job may launch into must not block a stop."""
    from .cli import _spawn_administrator
    from .files import FilesRegistry
    if owner is None:
        administrator, dangerous = _spawn_administrator(FilesRegistry(root / "crew"), cfg)
    else:
        administrator, dangerous = owner.name, owner.dangerous
    if not administrator:
        return "this host has no administrator card"
    policy = cfg.ephemeral
    unattended = dangerous if policy.unattended is None else policy.unattended
    if unattended and not policy.unattended_uid_ready:
        return "unattended jobs have no ready account"
    return ""


def _account_waits(tickets, jobs) -> set:
    """Harnesses whose account had no room when the drain last tried a ticket.

    A drain skips the rest of that harness, so one ticket speaks for them all.
    A job started there since proves that there is room again."""
    waits: dict = {}
    for t in tickets:
        if isinstance(wait := t.get("account_wait"), dict):
            waits[wait["harness"]] = max(wait["at"], waits.get(wait["harness"], 0))
    return {h for h, at in waits.items()
            if not any(j.get("harness") == h and (j.get("spawned_at") or 0) > at for j in jobs)}


def queue(root, jobs, policy, now) -> tuple[int, int, dict, set]:
    """(tickets without a job, launchable count, wait counts, account-blocked harnesses).

    A claimed ticket whose job record is not written yet takes a slot; one with a
    record is already among the jobs. What only the launch itself finds out, such
    as a closed item, is not known here and counts as launchable. Raises when a
    ticket cannot be read."""
    queued, starting, ready, waiting, no_account = _queue(root, jobs, policy, now)
    return queued, len(starting) + len(ready), dict(waiting), no_account


def _queue(root, jobs, policy, now, *, successors=False):
    from .investigate_alert import alert_ticket
    tickets = eph.tickets(root, strict=True)
    waiting: Counter = Counter()
    starting, candidates = [], []
    queued = 0
    for t in tickets:
        if successors and t.get("state") not in (eph.QUEUED, eph.CLAIMED):
            raise ValueError("unknown ticket state")
        claimed = t.get("state") == eph.CLAIMED
        if claimed and eph.claim_record(t, jobs) is not None:
            continue
        queued += 1
        if claimed and t.get("unknown"):
            waiting[LOST] += 1
            continue
        if claimed and eph.claim_active(t, now, eph._pid_alive):
            starting.append(t)
            continue
        if alert_ticket(t):
            waiting[ALERT] += 1
            continue
        if claimed:
            if eph.recovery_exhausted(t):
                waiting["claim retries exhausted"] += 1
                continue
            t = eph.released_ticket(t, recovered=True)
        if eph.queue_expired(t, now, policy.queue_age_limit_hours * 3600):
            waiting["queue age limit reached"] += 1
            continue
        candidates.append(t)

    eph.release_usage_holds(candidates, jobs, now)  # only the drain writes these changes
    no_account = _account_waits(candidates, jobs)
    routes = eph.queue_routing(root, policy)
    routes["harness_caps"].update(dict.fromkeys(no_account, 0))
    # A successor must fit once holders turn over, even at a full pool.
    running = [] if successors else eph.live_jobs(jobs)
    reserved = [] if successors else starting
    full = len(eph.slot_holders([*running, *reserved])) >= policy.max_agents
    ready = []
    for t in candidates:
        if max(t.get("not_before") or 0, (t.get("waits_on") or {}).get("until") or 0) > now:
            waiting[NOT_DUE] += 1
        elif (t.get("account_wait") or {}).get("harness") in no_account:
            # Tried itself. One that may use either harness was refused the other
            # one too, by its priority, which the caps below do not show.
            waiting[NO_ACCOUNT] += 1
        elif eph.claimable([dict(t, state=eph.QUEUED)], running, reserved, now, **routes):
            ready.append(dict(t, state=eph.QUEUED))
        elif full:
            waiting[NO_SLOT] += 1
        else:
            waiting[NO_ACCOUNT if t.get("harness") in no_account else AT_LIMIT] += 1
    return queued, starting, ready, waiting, no_account


def _task_room(policy, running, priority, no_account):
    """A hand start needs room under all three caps, just like a routed ticket."""
    job = {"priority": priority}
    reserve = policy.priority_slots
    lanes = eph.harness_rooms(policy, running, [], job)
    room = min(eph.room(running, policy.max_agents, reserve, job),
               sum(max(0, n) for h, n in lanes.items() if h not in no_account))
    if (limit := eph.job_cap(policy, "task")) is not None:
        tasks = [r for r in running if r.get("job") == "task"]
        room = min(room, eph.room(tasks, limit, reserve, job))
    return max(0, room)


def read(root, cfg, error, *, now=None, owner=None) -> Pool | None:
    """The pool of this deployment, or None where it declares none."""
    from . import disk, host_admission, job_first
    if error:
        return Pool(unknown="the configuration is unreadable")
    if not job_first.pool(root):
        return None
    now = time.time() if now is None else now
    try:
        for directory in (eph.ledger_dir(root), eph.queue_dir(root)):
            eph._listed(directory, lambda name: False)      # a refused listing raises
        jobs = eph.records(root, strict=True)
        state = eph.pool_state(root, strict=True)
        policy = eph.pooled(cfg.ephemeral, state)
        running = eph.slot_holders(eph.live_jobs(jobs))
        used = len(running)
        queued, starting, ready, waiting, no_account = _queue(root, jobs, policy, now)
        # Individually eligible tickets can compete for the same harness or
        # job limit. Replay the drain so each launch uses its actual lane.
        running.extend(starting)
        routes = eph.queue_routing(root, policy)
        routes["harness_caps"].update(dict.fromkeys(no_account, 0))
        plan = eph.drain_plan(ready, running, now=now, **routes)
        running.extend(plan)
        if len(plan) < len(ready):
            reason = NO_SLOT if len(running) >= policy.max_agents else AT_LIMIT
            waiting[reason] += len(ready) - len(plan)
        ordinary = _task_room(policy, running, 2, no_account)
        p0 = _task_room(policy, running, 0, no_account)
        hold = launch_gate(root, cfg, owner=owner) or eph.pool_refusal(state)
        if not hold and used < policy.max_agents:
            hold = disk.read(policy, root).refusal() or host_admission.read(cfg).refusal
    except Exception as exc:  # noqa: BLE001 - UNKNOWN is the answer, and it is said
        return Pool(unknown=type(exc).__name__)
    return Pool(size=policy.max_agents, used=used, queued=queued, planned=len(starting) + len(plan),
                ordinary=ordinary, p0=p0, waiting=dict(waiting), hold=hold,
                recruits=bool(policy.recruit))


class RefillLevel(IntEnum):
    HEALTHY = 0
    LOW_BUFFER = 1
    OPEN = 2
    IDLE = 3


@dataclass(frozen=True)
class Refill:
    level: RefillLevel
    line: str = ""
    short: int = 0


def refill_line(root, cfg, now) -> Refill | None:
    """None for a held pool, otherwise the level and its local advisory."""
    state = eph.pool_state(root, strict=True)
    policy = eph.pooled(cfg.ephemeral, state)
    if policy.max_agents <= 0 or eph.pool_refusal(state) or launch_gate(root, cfg):
        return None
    for directory in (eph.ledger_dir(root), eph.queue_dir(root)):
        eph._listed(directory, lambda name: False)
    jobs = eph.records(root, strict=True)
    _, starting, eligible, _, blocked = _queue(root, jobs, policy, now, successors=True)
    routes = eph.queue_routing(root, policy)
    routes["harness_caps"].update(dict.fromkeys(blocked, 0))
    running = [*eph.slot_holders(eph.live_jobs(jobs)), *starting]
    # Charge immediate starts only once. The rest are successive launches,
    # so they need not all fit under the same concurrent harness cap at once.
    plan = eph.drain_plan(eligible, running, now=now, **routes)
    running.extend(plan)
    general = _task_room(policy, running, 2, blocked)
    reserve = _task_room(policy, running, 0, blocked) - general
    remaining = len(eligible) - len(plan)
    short = max(0, 3 - remaining)
    if not (general or reserve or short):
        return Refill(RefillLevel.HEALTHY)
    level = RefillLevel.LOW_BUFFER
    if general or reserve:
        level = RefillLevel.OPEN if running else RefillLevel.IDLE
    return Refill(
        level,
        f"Refill job pool: {len(running)}/{policy.max_agents} slots used or planned, "
        f"open after harness and task limits: {general} general, {reserve} P0-only. "
        f"{remaining} locally eligible successors, short by {short} for a buffer of 3.",
        short,
    )
