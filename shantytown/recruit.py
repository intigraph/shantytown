"""The ephemeral pool recruits from ranked ready work.

A freed slot with an empty queue stayed idle until a human spawned into it:
the job end paths kicked a drain, and the drain had no tickets to launch. Here
those same events fill the pool from the ready list instead. Nothing polls;
`fill()` runs only when a slot frees, a drain pass ends with room, or a
ready-work event arrives (`st agent spawn --recruit`).

Recruits become ordinary queue tickets, so the existing drain launches them
through claim_next, containment, the worktree, the disk floor and the
per-harness caps unchanged. The governor and the disk floor stay the only
brakes; there is no override.

# arming: library; `st agent spawn --recruit` and the queue drain are the callers.
"""
from __future__ import annotations

from . import publication_providers as providers
import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from types import SimpleNamespace

from . import ephemeral as eph, queue_priority, queue_startup
from .answer import PartialAnswer

#: Cap eligible candidates only after ranking the complete ready snapshot.
PICK_LIMIT = 50
REQUESTER = "pool"
#: Tier order. Directive-linked work first, then the focus epics, then lanes.
#: Unlaned work sits after Next and before Later, as the crew refill serves it.
TIERS = ("directive", "focus", "now", "next", "unlaned", "later")

_HOLD = re.compile(r"(?:^|[:/])(?:hold|held)(?:$|[:/])")
# Some ready rows carry the outstanding prerequisite only as a status
# marker. Match explicit states, so work on the installer or alert can run.
_WAITING = re.compile(
    r"\b(?:human blocked|blocked (?:by|on) human|unmerged dependency|dependency (?:still )?unmerged"
    r"|open acceptance window|acceptance window (?:is )?(?:still )?open"
    r"|pending install(?:ation)?|install(?:ation)? (?:is )?(?:still )?pending"
    r"|(?:awaiting|waiting (?:on|for)) (?:merge|install(?:ation)?|human approval|acceptance))\b",
    re.IGNORECASE,
)
_PARKED = ("parked", "#parked")
_CLOSED = ("closed", "done", "tombstone")
#: A finished task job with one of these verdicts did the item's work.
DONE_VERDICTS = ("done", "merged")


@dataclass
class State:
    """What the pure pick needs to know beyond the rows themselves."""
    focus: frozenset = frozenset()
    #: Items a live job or a queued ticket already references.
    claimed: frozenset = frozenset()
    #: repo -> open PR head branch names; a missing repo or None is UNKNOWN.
    pr_heads: dict = field(default_factory=dict)
    forgejo: frozenset = frozenset()
    forge_token: bool = False
    #: Items whose last recruit failed recently; a refill would repeat it.
    cooling: frozenset = frozenset()
    #: Items whose newest finished task job reported done (or merged).
    done: frozenset = frozenset()
    max_priority: int | None = None
    review_capped: frozenset = frozenset()
    blocked_reports: dict[str, tuple[float, str | None]] = field(default_factory=dict)
    haul_requests: frozenset = frozenset()
    require_ready_label: str | None = None
    attempted: frozenset = frozenset()


def repo_of(row) -> str | None:
    """The one owner/name this item names, or None. Several is ambiguous."""
    labels = [v for v in (row.get("labels") or []) if isinstance(v, str)]
    found = {v.split(":", 1)[1].strip() for v in labels if v.startswith(("repo:", "project:"))}
    for key in ("repo", "repository"):
        if isinstance(row.get(key), str) and row[key].strip():
            found.add(row[key].strip())
    found = {v for v in found if eph._REPO.fullmatch(v)
             and not any(part in (".", "..") for part in v.split("/"))}
    return found.pop() if len(found) == 1 else None


def tier(row, focus, by_id) -> str:
    from .epic_focus import belongs
    from .refill import lane
    if row.get("directive_links"):
        return "directive"
    if focus and belongs(row, focus, by_id):
        return "focus"
    return lane(row) or "unlaned"


def wait_reason(row) -> str | None:
    """Explicit waits apply even when a person already holds the work."""
    labels = [v.lower() for v in (row.get("labels") or []) if isinstance(v, str)]
    title = str(row.get("title") or "")
    if str(row.get("status") or "").lower() in _CLOSED:
        return "closed"
    if any(_HOLD.search(v) for v in labels):
        return "held"
    if (row.get("status") == "blocked" or row.get("blocked_by") or row.get("blocked_count")
            or any(v.startswith("blocked") for v in labels)):
        return "blocked"
    if any(v in _PARKED or v.startswith("parked:") for v in labels) or "#parked" in title.lower():
        return "parked"
    if any("decision" in v for v in labels):
        return "decision-needed"
    if row.get("unreadable_deps"):
        return "dependencies-unknown"
    if row.get("blocker_kind") or row.get("open_blockers"):
        return "blocked"
    if any(_WAITING.fullmatch(re.sub(r"[-_:]+", " ", label)) for label in labels):
        return "blocked"
    if _WAITING.search(title.replace("-", " ")):
        return "blocked"
    return None


def skip_reason(row, state: State) -> str | None:
    """Why the pool must not recruit this row, or None. Order matters only for
    the counts: the first reason that applies is the one recorded."""
    from .ask_visibility import is_ask
    from .priority_advisory import priority
    if state.require_ready_label is not None:
        labels = row.get("labels")
        if (row.get("issue_type") != "task" or "bound_members" in row
                or not isinstance(labels, list) or state.require_ready_label not in labels):
            return "ineligible"
        if row.get("id") in state.attempted:
            return "attempted"
    if state.max_priority is not None:
        level = priority(row)
        if level is None or not 0 <= level <= state.max_priority:
            return "priority"
    if reason := wait_reason(row):
        return reason
    if is_ask(row):
        return "blocked"
    labels = [v.lower() for v in (row.get("labels") or []) if isinstance(v, str)]
    assignee = row.get("assignee")
    if (assignee is not None and not isinstance(assignee, str)) or (assignee or "").strip():
        # A crew plate is that member's own queue; the pool never takes it. An
        # unreadable owner (not null or a string) is treated as owned.
        return "assigned"
    item = row.get("id")
    if item in state.claimed:
        return "claimed"
    if item in state.review_capped:
        return "review-capped"
    if item in state.cooling:
        return "cooling"
    if item in state.blocked_reports:
        # A job name is known before the report. A pre-existing label
        # must not authorize a retry when a later typo fix advances updated_at.
        ended, name = state.blocked_reports[item]
        if not eph.name_fits(name, "task") or f"retry-after:{name}:{ended}" not in labels:
            return "blocked-reported"
        try:
            updated = datetime.fromisoformat(row.get("updated_at"))
            if updated.tzinfo is None or updated.timestamp() <= ended:
                return "blocked-reported"
        except (TypeError, ValueError, OverflowError, OSError):
            return "blocked-reported"
    if item in state.done:
        # The last job finished it; the item is open only until someone closes
        # it. Recruiting again relaunched aegis-boa4 an hour after its PR merged.
        return "done-reported"
    repo = repo_of(row)
    if repo is None:
        return "repo-unknown"
    if repo in state.forgejo and not state.forge_token:
        return "forge-token"
    heads = state.pr_heads.get(repo)
    if heads is None:
        return "pr-unknown"
    if any(item.lower() in str(head).lower() for head in heads):
        return "open-pr"
    return None


def label_refusal(ticket: dict, required: str | None, item) -> str:
    """Why a ranked pick must not launch now that its item was read again, or "".

    The fill checks the label once, then the ticket waits for its launch. An
    item whose label was removed in that gap still launched. `item` is the
    drain's own claim read; None (nothing read) refuses nothing. Chaski events
    and manual launches never had this rule, so they do not gain it here."""
    source = ticket.get("recruit")
    if (required is None or item is None or ticket.get("requester") != REQUESTER
            or not isinstance(source, dict) or source.get("requester") is not None
            or required in item.labels):
        return ""
    return f"item {ticket['item']} no longer has the required label {required}"


def grouped(row) -> bool:
    """A haul or its projection. Only a grouped event may recruit one."""
    return row.get("issue_type") == "haul" or "bound_members" in row


def rank(items, state: State) -> list[dict]:
    """The recruit order: one pick per eligible row, best first.

    Candidates come through the crew refill's own selection (refill.ordered:
    unassigned, workable, a real priority, not deferred) so the pool and the
    crew cannot disagree about what is ready. Within a tier the seeds rank
    order that selection already applied is kept (the sort is stable)."""
    from .refill import ordered
    from .priority_advisory import priority
    by_id = {r.get("id"): r for r in items if r.get("id")}
    picks = []
    for row in ordered([r for r in items if r.get("id")]):
        if grouped(row) or skip_reason(row, state) is not None:
            continue
        picks.append({"item": row["id"], "repo": repo_of(row), "priority": priority(row),
                      "rank": row.get("rank"), "tier": tier(row, state.focus, by_id)})
    return sorted(picks, key=lambda p: TIERS.index(p["tier"]))


def refusals(items, state: State):
    """(row, reason) for every row; None means no rule refuses it."""
    from .refill import ordered
    kept = {r["id"] for r in ordered([r for r in items if r.get("id")])}
    for row in items:
        if row.get("id") in kept:
            why = skip_reason(row, state)
        elif row.get("open_blockers"):
            # workable() drops native-blocked rows before ranking; the log
            # line must still name the blocker rather than a bare not-ready.
            why = "blocked"
        else:
            why = "not-ready"
        yield row, why


def skipped(items, state: State) -> dict:
    """Counts by reason for the rows rank() left out, for the fill's log line."""
    counts: dict = {}
    for _, why in refusals(items, state):
        if why:
            counts[why] = counts.get(why, 0) + 1
    return counts


def admitted_harnesses(admits, item=None):
    """A lane probe can return a blanket decision or an item predicate."""
    admitted = set()
    for harness in eph.BALANCE_HARNESSES:
        try:
            check = admits(harness)
            if (check(item) if callable(check) else check):
                admitted.add(harness)
        except Exception:  # UNKNOWN admission closes this lane for the fill.
            continue
    return admitted


def harness_for(policy, room, admitted, balance, default):
    eligible = {h for h in admitted if room[h] > 0}
    if not eligible:
        return None
    return eph.balanced_harness(policy, default, room, eligible, balance)


_READY_FAILURES = ("proof_budget", "partial", "malformed", "unavailable")


def _ready_failure(error: Exception) -> str:
    if isinstance(error, PartialAnswer):
        return "partial"
    if isinstance(error, ValueError):
        return "malformed"
    # Tracker errors can include item text. Inspect only the diagnostic header
    # and never copy the message or an adapter-defined class name into status.
    if isinstance(error, RuntimeError) and error.args and isinstance(error.args[0], str):
        diagnostic = error.args[0][:256].removeprefix("br ready failed: ").removeprefix("sd: ")
        header = diagnostic.partition("\n")[0].partition(":")[0]
        if header in ("push read UNKNOWN [reason=proof_budget]", "[reason=proof_budget]"):
            return "proof_budget"
    return "unavailable"


@dataclass
class Fill:
    free: int = 0
    queued: list = field(default_factory=list)
    reason: str = ""
    skipped: dict = field(default_factory=dict)
    unknown_reason: str | None = None

    def line(self) -> str:
        if self.reason:
            return f"recruit: {self.reason}"
        skips = ", ".join(f"{k} {v}" for k, v in sorted(self.skipped.items()))
        names = ", ".join(f"{t['item']} ({t['harness']})" for t in self.queued) or "none"
        return (f"recruit: {len(self.queued)} of {self.free} free slot(s) filled: {names}"
                + (f"; skipped {skips}" if skips else ""))


def _observations(root):
    try:
        return json.loads((eph.ledger_dir(root) / "recruit.json").read_text())
    except FileNotFoundError:
        return {}


def _observe(root, result, now, outcome, log, candidates=None):
    """Keep counters across drains. Never strand an enqueued ticket on an exporter error."""
    from .files import write_json_atomic
    try:
        with eph.lock(root):
            state = _observations(root)
            totals = state.setdefault("totals", {})
            totals[outcome] = totals.get(outcome, 0) + 1
            # A slow tracker read can finish after a newer fill.
            # Full and held attempts count, but neither observed tracker readiness.
            if outcome not in ("full", "held") and now >= state.get("at", 0):
                state.update(at=now, candidates=candidates, skipped=result.skipped)
                if result.unknown_reason:
                    state["unknown_reason"] = result.unknown_reason
                else:
                    state.pop("unknown_reason", None)
            write_json_atomic(eph.ledger_dir(root) / "recruit.json", state)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        log(f"recruit: metrics UNKNOWN ({type(error).__name__})")
    return result


# Display threshold only. Event-driven recruitment has no heartbeat.
STALE_SECONDS = 3600


def _age(at, now):
    if type(at) not in (int, float) or not 0 < at <= now:
        raise ValueError("invalid recruitment time")
    minutes = int((now - at) // 60)
    return f"{minutes}m ago" + (" (stale)" if now - at >= STALE_SECONDS else "")


def _admission_times(root, jobs, queued):
    from . import pr_events

    def ready_event(record):
        recruit = record.get("recruit")
        return isinstance(recruit, dict) and recruit.get("source") == READY_WORK_SOURCE

    needs_receipt = [job for job in jobs if ready_event(job)]
    for record in queued:
        if not ready_event(record):
            continue
        # Capacity retries keep the event identity but reset both the enqueue
        # time and the wait clock. A launched job loses the capacity marker.
        if "capacity_ready_at" in record or "attempt" in record or record.get("retry_of"):
            needs_receipt.append(record)
        else:
            yield record.get("enqueued_at")
    requests = {r["request_id"] for r in needs_receipt if isinstance(r.get("request_id"), str)}
    if requests:
        receipts = pr_events.settled(root)
        for request in requests:
            receipt = receipts.get(request, {})
            # Recovery can settle an existing haul again without admitting work.
            if (receipt.get("outcome") == "admitted"
                    and str(receipt.get("detail", "")).startswith("ready-work queued ")):
                yield receipt.get("at")


def status_lines(root, policy, pool, jobs, queued, now, *, held=None):
    """Event admissions and ranked reads are independent evidence of recruitment."""
    total, ordinary = slot_room(root, policy, eph.live_jobs(jobs), queued, pool=pool, now=now,
                                held=held)
    free = max(0, total if policy.recruit else ordinary)
    split = f" ({max(0, ordinary)} ordinary, {free - max(0, ordinary)} P0-only)" if policy.recruit else ""
    source = "Chaski ready-work events" + (" + ranked drain" if policy.recruit else " (ranked drain off)")
    lines = [f"recruiter: {source}; {free} recruitable slot(s){split} after queue "
             f"and explicit reserve {policy.recruit_reserve}"]
    try:
        times = list(_admission_times(root, jobs, queued))
        latest = max(times) if times else None
        event = _age(latest, now) if times else "UNKNOWN (no local admission)"
        check_feed = latest is None or now - latest >= STALE_SECONDS
    except (OSError, ValueError, TypeError, OverflowError):
        event = "UNKNOWN (invalid admission time)"
        check_feed = True
    lines.append(f"last local ready-work admission: {event}"
                 + ("; check the event feed" if check_feed and free > 0 else ""))
    if policy.recruit:
        lines.append("last ranked ready read: " + _ranked_evidence(root, now, policy.require_ready_label))
    return lines


def _ranked_evidence(root, now, label=None):
    try:
        state = _observations(root)
        if not isinstance(state, dict):
            raise ValueError("invalid observation")
        if "at" not in state:
            return "UNKNOWN (no local read)"
        age = _age(state["at"], now)
        count = state["candidates"]
        if count is None:
            reason = state.get("unknown_reason")
            suffix = f" ({reason})" if reason in _READY_FAILURES else ""
            return f"{age}, candidates UNKNOWN{suffix}"
        if type(count) is not int or count < 0:
            raise ValueError("invalid candidate count")
        skips = [f"{reason} {n}" for reason, n in sorted(state.get("skipped", {}).items())
                 if re.fullmatch("[a-z-]{1,40}", reason) and type(n) is int and n > 0]
        # Hundreds of "ineligible" rows read as a fault in the pool, when the
        # sprint had simply run out of labelled tasks.
        gate = (f'; only tasks labelled "{label}" can be recruited'
                if label is not None and state.get("skipped", {}).get("ineligible") else "")
        return f"{age}, {count} candidate(s) then" + ("; skipped " + ", ".join(skips) if skips else "") + gate
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return "UNKNOWN (unreadable observation)"


def metrics(root):
    """Sample current occupancy separately from the last event-driven ready read."""
    from .config import load
    try:
        pool = eph.pool_state(root)
        policy = eph.pooled(load(root).ephemeral, pool)
        if policy.max_agents <= 0:
            return ""
        # Ready-work events can use an open pool even when ranked fills are off.
        enabled = not eph.pool_refusal(pool)
        lines = [f"st_eph_pool_live {len(eph.slot_holders(eph.live(root)))}",
                 f"st_eph_pool_target {target(policy)}",
                 f"st_eph_pool_enabled {int(enabled)}",
                 f"st_eph_pool_recruit_enabled {int(policy.recruit)}"]
        use = eph.priority_use(root, policy, time.time())
        lines += [f"st_eph_pool_priority_slots {use['slots']}",
                  f"st_eph_pool_priority_slots_free {use['free']}",
                  f"st_eph_pool_priority_wait_max_seconds {use['longest'][0] if use['longest'] else 0:.0f}",
                  f"st_eph_pool_priority_raised {sum(use['raised'].values())}"]
    except (OSError, ValueError, TypeError, AttributeError):
        return "# ephemeral pool UNKNOWN\n"
    try:
        state = _observations(root)
        observations = ["# TYPE st_eph_pool_recruit_total counter"]
        for outcome, count in state.get("totals", {}).items():
            if outcome in ("full", "held", "unknown", "queued", "refused", "empty"):
                observations.append(f'st_eph_pool_recruit_total{{outcome="{outcome}"}} {int(count)}')
        if state.get("candidates") is not None:
            observations.append(f'st_eph_pool_ready_candidates {int(state["candidates"])}')
            observations.append(f'st_eph_pool_ready_timestamp_seconds {float(state["at"])}')
            for reason, count in state["skipped"].items():
                if re.fullmatch("[a-z-]+", reason):
                    observations.append(f'st_eph_pool_skipped{{reason="{reason}"}} {int(count)}')
        lines.extend(observations)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        lines.append("# ephemeral recruitment UNKNOWN")
    return "\n".join(lines) + "\n"


def target(policy) -> int:
    """Ordinary recruitment leaves both review and priority slots available."""
    return max(0, policy.max_agents - policy.recruit_reserve
               - eph.reserved_slots(policy.max_agents, policy.priority_slots))


def _capacity_queue(queued, held):
    # Pending work still owns its item. A claim already made also owns a slot.
    return [t for t in queued if t.get("state") != eph.QUEUED or t.get("harness") not in held]


def harness_rooms(policy, live, queued, held):
    rooms = eph.harness_rooms(policy, live, _capacity_queue(queued, held))
    return {h: 0 if h in held else n for h, n in rooms.items()}


def free_slots(root, policy, live=None, queued=None, *, pool=None, now=None, held=None) -> int:
    """Signed ordinary room, including the backlog even when already over capacity."""
    usage = _slot_usage(root, policy, live, queued, pool, now, held)
    if usage is None:
        return 0
    holders, waiting = usage
    used = [*holders, *waiting]
    return min(max(0, policy.max_agents - policy.recruit_reserve) - len(used),
               target(policy) - sum(not eph.urgent(job) for job in used))


def slot_room(root, policy, live=None, queued=None, *, pool=None, now=None,
              held=None) -> tuple[int, int]:
    """Total and ordinary room after the review reserve. Recount under eph.lock before enqueue."""
    usage = _slot_usage(root, policy, live, queued, pool, now, held)
    if usage is None:
        return 0, 0
    return _remaining(*usage, policy.max_agents - policy.recruit_reserve, target(policy))


def _slot_usage(root, policy, live, queued, pool, now, held):
    pool = eph.pool_state(root) if pool is None else pool
    if pool["paused"] or pool["draining"] or policy.max_agents <= 0:
        return None
    live = eph.live(root) if live is None else live
    queued = eph.tickets(root) if queued is None else queued
    held = queue_startup.held(root) if held is None else held
    queued = _capacity_queue(queued, held)
    # A ticket kept for a passing reason wants no slot until it is due. Counting
    # it let one red repository stop recruitment for all the others.
    now = time.time() if now is None else now
    waiting = [t for t in eph.taking_slots(queued) if not eph.on_hold(t, now)]
    return eph.slot_holders(live), waiting


def _remaining(holders, tickets, cap, ordinary_cap):
    """Only waiting ordinary tickets are limited to the ordinary share.

    Live jobs and claims already own their slots, even if the cap was
    lowered. Every queued P0 also needs a slot before we recruit another.
    """
    fixed = [*holders, *(t for t in tickets if t.get("state") == eph.CLAIMED)]
    total = cap - len(fixed)
    ordinary = ordinary_cap - sum(not eph.urgent(job) for job in fixed)
    for ticket in tickets:
        if ticket.get("state") == eph.CLAIMED:
            continue
        if not eph.urgent(ticket):
            if ordinary <= 0:
                continue
            ordinary -= 1
        total -= 1
    return max(0, total), max(0, min(total, ordinary))


def _ranked_harness_rooms(policy, live, queued, now, held):
    holders = eph.slot_holders(live)
    waiting = [t for t in eph.taking_slots(_capacity_queue(queued, held)) if not eph.on_hold(t, now)]
    total, ordinary = {}, {}
    for harness in eph.BALANCE_HARNESSES:
        if harness in held:
            total[harness] = ordinary[harness] = 0
            continue
        cap = eph.harness_cap(policy, harness)
        total[harness], ordinary[harness] = _remaining(
            [job for job in holders if job.get("harness") == harness],
            [t for t in waiting if t.get("harness") == harness],
            cap, cap - eph.reserved_slots(cap, policy.priority_slots))
    return total, ordinary


def harness_room(root, policy, harness, live=None, queued=None) -> int:
    """Room for automatic recruitment on this harness. Caller holds lock()."""
    if harness in queue_startup.held(root):
        return 0
    live = eph.live(root) if live is None else live
    queued = eph.tickets(root) if queued is None else queued
    now = time.time()
    used = [r for r in [*eph.slot_holders(live), *(t for t in eph.taking_slots(queued) if not eph.on_hold(t, now))]
            if r.get("harness") == harness]
    return eph.room(used, eph.harness_cap(policy, harness), policy.priority_slots)


def _live(recs) -> list[dict]:
    return [r for r in recs if r.get("state") in (eph.LAUNCHING, eph.LIVE, eph.ENDING)]


def _archive_cursor(root):
    """An archive move appends to the index before removing the hot record."""
    from .ephemeral_archive import index_path
    try:
        stat = index_path(root).stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size


def occupancy(root, policy, *, attempted=None):
    if not policy.ready_hauls and attempted is None:
        return eph.live(root), eph.tickets(root)
    # A skipped ledger file could be the one holding the other members.
    try:
        jobs = eph.records(root, strict=True)
        if attempted is not None:
            attempted.update(job.get("item") for job in jobs)
        return eph.live_jobs(jobs), eph.tickets(root, strict=True)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise eph.Refused("pool occupancy UNKNOWN") from error


def claimed(root, recs=None, queued=None) -> set:
    """Items a live job or a queued or claimed ticket already references."""
    recs = eph.records(root) if recs is None else recs
    queued = eph.tickets(root) if queued is None else queued
    return {key for record in (*_live(recs), *queued)
            for key in (record.get("item"), *record.get("bound_members", ())) if key}


def finished_tasks(recs):
    for rec in recs:
        result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        # A read-only "done" would retire the item's own unfinished work for good.
        if eph.launch_requeued(result) or rec.get("read_only"):
            continue
        ended = rec.get("ended_at")
        if (rec.get("job") == "task" and rec.get("item") and rec.get("state") == eph.DONE
                and isinstance(ended, (int, float)) and not isinstance(ended, bool)):
            yield rec, result.get("verdict"), ended


# A task that ended blocked or failed (a refused launch ends failed) is not
# recruited again for this long. Its record keeps the cause.
BACKOFF_S = 6 * 3600
BACKOFF_VERDICTS = frozenset({"blocked", "failed"})


def cooling(root, now, recs=None, drops=None) -> set:
    """Items with a recently dropped pool ticket or a blocked or failed task.

    Without this a refused launch is recruited again by the very drain pass
    that dropped it, and a blocked item is re-attempted on every slot.

    One pass over the records (aegis-dj67): this used to ask
    eph.recent_blocked_end() per record, which re-read every record each time,
    and held the ephemeral lock 23+ min over 3657 records."""
    recs = eph.records(root) if recs is None else recs
    drops = eph.dropped(root, now) if drops is None else drops
    out = {t.get("item") for t in drops if t.get("requester") == REQUESTER}
    for rec, verdict, ended in finished_tasks(recs):
        if verdict in BACKOFF_VERDICTS and 0 <= now - ended <= BACKOFF_S:
            out.add(rec["item"])
    return out - {None}


def _latest_reports(recs):
    newest: dict = {}
    for rec, verdict, ended in finished_tasks(recs):
        if rec["item"] not in newest or ended > newest[rec["item"]][0]:
            newest[rec["item"]] = (ended, verdict, rec.get("name"))
    done = {item for item, (_, verdict, _) in newest.items() if verdict in DONE_VERDICTS}
    blocked = {item: (ended, name) for item, (ended, verdict, name) in newest.items()
               if verdict == "blocked"}
    return done, blocked


def done_reported(recs) -> set:
    return _latest_reports(recs)[0]


def snapshot(root, rows, *, pr_heads, focus=(), forgejo=frozenset(), forge_token=False,
             now=None, max_priority=None, forge_of=None, require_ready_label=None,
             unreadable: list | None = None) -> State:
    """The live State the pick needs, read once and OUTSIDE the ledger lock
    (aegis-dj67): one read of the ledger and the queue, one PR list per repo the
    rows name. An unreadable PR list leaves that repo UNKNOWN (pr-unknown).

    forge_of(repo) answers "github", "forgejo" or None (UNKNOWN) for a repo the
    configured `forgejo` set does not name. Without it every unmapped repo was
    read from GitHub: a self-hosted repo answered 404 there, so all of its
    ready work sat as pr-unknown while the launch path, which resolves the
    forge from the checkout origin, would have run it.

    A caller that reports the answer instead of acting on it passes
    `unreadable`. It receives the name of each job record that was left out, and
    an unreadable ticket raises: a lost record hides an earlier attempt."""
    strict = unreadable is not None
    now = time.time() if now is None else now
    forgejo = set(forgejo)
    # A done or merged report holds its item for good, not just while the
    # record is hot: archived task records for the candidate items are read too
    # (aegis-wye3.2; otherwise an item left open after its merge relaunches).
    # claimed() reads only live records and cooling() a 6 h window, so neither
    # changes by including them.
    items = {r.get("id") for r in rows} - {None}
    recs = eph.records(root, include_archive=True, where=lambda row: (
        row.get("item") in items and (require_ready_label is not None or row.get("job") in ("task", "review"))),
        unreadable=unreadable)
    # A labelled task gets one automatic attempt even if an earlier probe
    # was read-only or a failure has already cooled out of the retry window.
    attempted = frozenset(r.get("item") for r in recs) if require_ready_label is not None else frozenset()
    from . import pr_events as pe
    history = pe.change_requests(recs)
    capped = frozenset(i for i in items if pe.change_rounds(history, i) >= pe.MAX_REVIEW_ROUNDS)
    queued, drops = eph.tickets(root, strict=strict), eph.dropped(root, now, strict=strict)
    held, cool = claimed(root, recs, queued), cooling(root, now, recs, drops)
    done, blocked = _latest_reports(recs)
    repos = {repo_of(r) for r in rows} - {None}
    heads = {}
    for repo in sorted(repos):
        if repo not in forgejo and forge_of is not None:
            try:
                kind = forge_of(repo)
            except Exception:  # noqa: BLE001 — an unresolved forge is UNKNOWN
                kind = None
            if kind not in providers.SUPPORTED:
                heads[repo] = None
                continue
            if providers.provider_for(kind).job_token:
                forgejo.add(repo)
        if repo in forgejo and not forge_token:
            continue
        try:
            got = pr_heads(repo)
            heads[repo] = None if got is None else [str(h) for h in got]
        except Exception:  # noqa: BLE001 — an unreadable PR list skips that repo
            heads[repo] = None
    # A crash can lose the event settlement after persisting the ticket.
    # Even a partial handoff consumes that event after its claims are released.
    haul_requests = frozenset(r["request_id"] for r in (*recs, *queued)
                              if r.get("bound_members") and r.get("request_id"))
    return State(require_ready_label=require_ready_label, attempted=attempted,
                 haul_requests=haul_requests, max_priority=max_priority, focus=frozenset(focus), claimed=frozenset(held), pr_heads=heads,
                 forgejo=frozenset(forgejo),
                 forge_token=forge_token, cooling=frozenset(cool), done=frozenset(done),
                 blocked_reports=blocked, review_capped=capped)


def fill(root, policy, *, read_ready, admits, pr_heads, balance=None, focus=(), forgejo=frozenset(),
         forge_token=False, disk_hold=lambda: "",
         source="event", now=None, comment=None, log=print, forge_of=None) -> Fill:
    """Queue task tickets for ranked ready work into the pool's free slots.

    read_ready() returns the ready rows or raises; any failure, partial read
    or malformed answer recruits nothing (UNKNOWN is a refusal, not a guess).
    The ledger lock is held only to recount free slots and enqueue: one read of
    the live jobs and the queue. Every other ledger read (claimed, cooling,
    finished work) happens once, before it, outside the lock, as do the
    tracker and forge reads, so a spawn or a tend never waits on them. The
    recount under the lock is the one that decides, so concurrent triggers
    cannot recruit past the target (aegis-dj67)."""
    fixed_time = now is not None
    now = time.time() if now is None else now
    result = Fill()
    # An early exit only, read without the lock (ledger and ticket writes are
    # atomic renames): the recount under the enqueue lock below decides.
    result.free, _ = slot_room(root, policy, now=now)
    if result.free <= 0:
        result.reason = "pool full; nothing read"
        return _observe(root, result, now, "full", log)
    if hold := disk_hold():
        result.reason = f"held by the {'host' if hold.startswith('host') else 'disk floor'} ({hold}); nothing read"
        return _observe(root, result, now, "held", log)
    try:
        rows = read_ready()
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("malformed ready answer")
    except Exception as error:  # noqa: BLE001 — UNKNOWN recruits nothing
        result.unknown_reason = _ready_failure(error)
        result.reason = f"UNKNOWN ready read ({result.unknown_reason}); nothing recruited"
        return _observe(root, result, now, "unknown", log)
    labelled = policy.require_ready_label is not None
    cursor = _archive_cursor(root) if labelled else None
    state = snapshot(root, rows, pr_heads=pr_heads, focus=focus, forgejo=forgejo,
                     forge_token=forge_token, now=now, max_priority=policy.recruit_max_priority,
                     forge_of=forge_of, require_ready_label=policy.require_ready_label)
    forgejo = state.forgejo
    ranked = rank(rows, state)
    picks = ranked[:PICK_LIMIT]
    result.skipped = skipped(rows, state)
    # Governor probes inspect registry and panes; never hold up queue writers
    # while those external reads run. The drain rechecks admission at launch.
    probe = cache(admits)
    by_id = {r["id"]: r for r in rows if r.get("id")}
    admitted = {}
    for pick in picks:
        item = pick["item"]
        candidate = SimpleNamespace(**dict(by_id[item], priority=pick["priority"]))
        admitted[item] = admitted_harnesses(probe, candidate)
    # A job profile may require a remote read. Resolve it once per fill.
    default = eph.harness_for(eph.Request("task", picks[0]["item"]), policy) if any(admitted.values()) else None
    refused = set()
    with eph.lock(root):
        # Recount under the lock that enqueues: the read above took time. One
        # read of the live jobs and the queue; the loop counts its own adds.
        # A probe can finish during forge reads. Count even ended jobs in
        # the same hot pass. If any moved to cold storage, defer to a fresh
        # snapshot instead of scanning the archive under the lock.
        attempted = set() if labelled else None
        live_now, queued_now = occupancy(root, policy, attempted=attempted)
        if labelled and cursor != _archive_cursor(root):
            result.reason = "archive changed during ranking; refill deferred"
            picks = []
        # A hold may have expired while the tracker or forge was answering.
        checked_at = now if fixed_time else time.time()
        held = queue_startup.held(root)
        total, ordinary = slot_room(root, policy, live_now, queued_now, now=checked_at, held=held)
        taken = claimed(root, live_now, queued_now)
        if attempted:
            taken.update(attempted)
        all_rooms, ordinary_rooms = _ranked_harness_rooms(policy, live_now, queued_now, checked_at, held)
        for pick in picks:
            if total <= 0:
                break
            urgent = eph.urgent(pick)
            if (not urgent and ordinary <= 0) or pick["item"] in taken:
                continue
            # A P0 can use a harness reserve without consuming ordinary room.
            rooms = all_rooms if urgent else ordinary_rooms
            harness = harness_for(policy, rooms, admitted[pick["item"]], balance, default)
            if harness is None:
                refused.update(eph.BALANCE_HARNESSES)
                continue
            req = eph.Request(job="task", item=pick["item"], repo=pick["repo"], harness=harness,
                              forge=providers.for_repo(pick["repo"], forgejo).name)
            ticket = queue_priority.place(
                eph.ticket_for(req, harness=harness, priority=pick["priority"],
                               requester=REQUESTER, now=now), pick["priority"], now)
            ticket["auto_harness"] = True
            ticket["rank"] = pick.get("rank")
            ticket["recruit"] = {"source": source, "tier": pick["tier"]}
            eph.enqueue(root, ticket)
            taken.add(pick["item"])
            all_rooms[harness] -= 1
            if not urgent:
                ordinary_rooms[harness] -= 1
            ordinary_rooms[harness] = min(ordinary_rooms[harness], all_rooms[harness])
            result.queued.append(ticket)
            total -= 1
            if not urgent:
                ordinary -= 1
    if refused and not result.queued:
        result.reason = ("governor or harness cap refused " + ", ".join(sorted(refused))
                         + "; nothing recruited")
    for ticket in result.queued:
        if comment is None:
            break
        try:
            comment(ticket["item"], f"[pool] recruited as {ticket['id']} ({ticket['harness']}, "
                                    f"tier {ticket['recruit']['tier']}, trigger {source}); "
                                    "the queue drain launches it as a task job.")
        except Exception as error:  # noqa: BLE001 — a receipt never blocks a recruit
            log(f"recruit: {ticket['item']}: item comment NOT written ({type(error).__name__})")
    outcome = "queued" if result.queued else "refused" if refused else "empty"
    return _observe(root, result, now, outcome, log, len(ranked))


# --- Chaski ready-work events (aegis-fh6.1.2) -------------------------------------
#
# Chaski's ready_work adapter emits one event per ready item revision in a focus
# epic. The event is a hint; this re-check against LIVE state decides, the way
# unblocked_events re-checks br before acting. Two outcomes besides "spawn":
#   superseded  the event can never apply again (the item moved to a new
#               revision, left the ready set, closed, was finished, or carries a
#               hold); a later revision is a new event and re-arms it.
#   pending     it may apply later (a job holds it, it is cooling, an open PR,
#               a live crew member owns it); the drain offers
#               it again until pr_events.PENDING_TTL_S expires it.

#: skip_reason() answers that a new item revision is needed to clear.
_SUPERSEDING = frozenset({"closed", "done-reported", "held", "blocked", "parked",
                          "decision-needed", "repo-unknown"})


def grouped_ready(tracker):
    """Reject incomplete or overlapping projections before selecting any ordinary row."""
    from .protocols import rank_order
    rows = tracker.ready_hauls()
    if not isinstance(rows, list):
        raise ValueError("expected a grouped ready list")
    seen = set()
    for row in rows:
        members = row.get("bound_members", [])
        haul = row.get("issue_type") == "haul"
        if (haul != ("bound_members" in row) or not isinstance(members, list)
                or (haul and len(members) < 2)):
            raise ValueError("unproved grouped ready membership")
        for candidate in (row, *members):
            rank_order(candidate.get("rank"), candidate.get("due_at"), candidate.get("created_at"))
            key = candidate.get("id")
            if not isinstance(key, str) or not key or key in seen:
                raise ValueError("ambiguous grouped ready identity")
            seen.add(key)
    return rows


def _clear_earlier_blockers(member, earlier):
    """The member without blockers this same job finishes first, or None if UNKNOWN.

    A chained haul is valid work. Treating its internal edge as an ordinary
    blocker supersedes the event, so the haul would never be recruited. Any
    outside blocker leaves the row unchanged for the ordinary check to refuse.
    """
    named = set()
    for key in ("open_blockers", "blocked_by"):
        value = member.get(key) or []
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return None
        named.update(value)
    if not named or named - set(earlier):
        return member
    count = member.get("blocked_count")
    if count is not None and (type(count) is not int or count != len(named)):
        return None
    cleared = {k: v for k, v in member.items()
               if k not in ("open_blockers", "blocked_by", "blocked_count")}
    if cleared.get("status") == "blocked":
        cleared["status"] = "open"
    return cleared


def _haul_check(ev, row, state, stopped):
    from .priority_advisory import priority
    from .refill import ordered
    members = row.get("bound_members")
    if row.get("issue_type") != "haul" or not isinstance(members, list):
        return "pending", "bound haul identity UNKNOWN"
    if len(members) != len(ev["bound_members"]):
        return "superseded", "bound haul membership changed"
    for member, expected in zip(members, ev["bound_members"]):
        if (not isinstance(member, dict) or type(member.get("revision")) is not int
                or not member.get("issue_type") or member["issue_type"] == "haul"
                or "bound_members" in member):
            return "pending", "bound member UNKNOWN"
        if member.get("id") != expected["id"] or member["revision"] != expected["revision"]:
            return "superseded", "bound member identity or revision changed"
    if priority(row) != priority(members[0]) or row.get("rank") != members[0].get("rank"):
        return "pending", "first member order UNKNOWN"
    ids = [m["id"] for m in members]
    cleared = [_clear_earlier_blockers(m, ids[:i]) for i, m in enumerate(members)]
    if None in cleared:
        return "pending", "bound member blockers UNKNOWN"
    for candidate in (row, *cleared):
        labels = candidate.get("labels")
        if (not isinstance(labels, list) or not all(isinstance(v, str) for v in labels)
                or [v for v in labels if v.startswith(("repo:", "project:"))] != ["repo:" + ev["repo"]]
                or repo_of(candidate) != ev["repo"]):
            return "pending", "bound haul repository UNKNOWN"
        if (candidate.get("status") != "open" or "assignee" not in candidate
                or not isinstance(candidate.get("title", ""), str)
                or priority(candidate) not in range(5)):
            return "pending", "bound haul readiness UNKNOWN"
        if verdict := _ownership_check(candidate, state, stopped):
            return verdict
        # Ownership above allows a stopped local worker. Keep the ranked
        # pool's other exclusions, including deferrals and manual-only work.
        if not ordered([dict(candidate, assignee=None)]):
            return "pending", "bound haul contains non-dispatchable work"
    return None


def ready_work_check(ev: dict, rows, state: State, stopped_crew, *, ready_hauls=False) -> tuple[str, str] | None:
    """("superseded"|"pending", why) for a ready-work event, or None to recruit.

    `rows` is this drain's ready snapshot and `stopped_crew` the local crew
    names whose card has no live pane. An assignee is passed over only when
    they are in it; anyone else (live, on a peer host, unknown) owns the item."""
    if "bound_members" in ev and not ready_hauls:
        return "pending", "bound haul recruitment disabled"
    row = next((r for r in rows if r.get("id") == ev["item"]), None)
    if row is None:
        return "superseded", "item is not in the ready set now"
    revision = row.get("revision")
    if isinstance(revision, bool) or not isinstance(revision, int):
        return "pending", "item revision UNKNOWN in the ready read"
    if revision != ev["revision"]:
        return "superseded", f"item moved to revision {revision}"
    if "bound_members" in ev:
        return _haul_check(ev, row, state, stopped_crew)
    if row.get("issue_type") == "haul" or "bound_members" in row:
        return "pending", "haul requires grouped ready-work"
    return _ownership_check(row, state, stopped_crew)


def _ownership_check(row, state, stopped_crew):
    assignee = row.get("assignee")
    if assignee is not None and not isinstance(assignee, str):
        # Ownership the read cannot state is not "unassigned": it stays pending.
        return "pending", "assignee UNKNOWN in the ready read"
    assignee = (assignee or "").strip()
    if assignee:
        if assignee not in stopped_crew:
            return "pending", f"assigned to {assignee}, not a stopped local crew member"
        row = {**row, "assignee": None}
    why = skip_reason(row, state)
    if why is None:
        return None
    return ("superseded" if why in _SUPERSEDING else "pending"), why


READY_WORK_SOURCE = "chaski:ready-work"


def enqueue_ready_work(root, policy, ev: dict, row, *, admits, balance=None, forgejo=frozenset(),
                       now=None, bound=None, observed_at=0.0, capacity=False,
                       allow_wait=False, releasing=False) -> tuple[dict | None, str]:
    """Queue ONE task ticket for a ready-work event that passed ready_work_check.

    Returns (ticket, "") or (None, why). The ticket is the pool's own kind
    (requester REQUESTER, so it launches on the administrator's standing
    authority, exactly like a recruit). Chase tasks retain the triggering
    producer ID separately from the drain's settlement hash. The free
    slot, the item claim and the harness cap are recounted under the same lock
    that enqueues; the governor and the disk floor are re-checked at launch.
    Nothing here overrides a cap, a governor or a priority."""
    from .priority_advisory import priority
    repo = repo_of(row)
    if (("bound_members" in ev) != (bound is not None)
            or ("bound_members" in row or row.get("issue_type") == "haul") != (bound is not None)):
        return None, "unproved bound haul"
    if bound:
        req, first, group, _ = bound
        if not policy.ready_hauls or not policy.task_publish_first or policy.unattended:
            return None, "bound haul recruitment disabled"
        if (req.item != ev["item"] or req.repo != repo or repo != ev["repo"]
                or req.bound_members != tuple(m["id"] for m in ev["bound_members"])
                or first.priority != priority(row)):
            return None, "bound haul changed"
        level = first.priority
        admitted = admitted_harnesses(admits, first) & {req.harness}
        default = req.harness
    else:
        level = priority(row)
        admitted = admitted_harnesses(admits, SimpleNamespace(**dict(row, priority=level)))
        default = eph.harness_for(eph.Request("task", ev["item"]), policy) if admitted else None
    chase = ev.get("reason") == "stale-blocker"
    request_id = ev["producer_event_id"] if chase else ev["event_id"]
    with eph.lock(root):
        now = time.time() if now is None else now
        if capacity:
            from . import ready_capacity
            pool = eph.pool_state(root, strict=True)
            policy = eph.pooled(policy, pool)
            if eph.pool_refusal(pool) or target(policy) <= 0:
                return None, "pool unavailable"
            history = eph.records(root, strict=True, include_archive=True,
                                  where=lambda r: r.get("item") == ev["item"])
            unreadable = []
            kept = eph.kept_tickets(root, unreadable=unreadable)
            if unreadable or any(r.get("request_id") == request_id for r in history) or any(
                    t.get("request_id") == request_id for _, t in kept.values()):
                return None, "prior admission or occupancy UNKNOWN"
            # A job may have reported or been dropped during the producer call.
            done, blocked = _latest_reports(history)
            recent = [t for location, t in kept.values() if location == "dropped"
                      and now - t["dropped_at"] <= eph.DROPPED_VISIBLE_S]
            current = State(done=done, blocked_reports=blocked, pr_heads={repo: []},
                            cooling=cooling(root, now, history, recent))
            if why := skip_reason(dict(row, assignee=None), current):
                return None, why
            live_now, queued_now = eph.live_jobs(history), eph.tickets(root, strict=True)
        else:
            live_now, queued_now = occupancy(root, policy)
        if any(t.get("request_id") == request_id for t in [*live_now, *queued_now]):
            return None, "already queued or live for this event"
        keys = {ev["item"], *(req.bound_members if bound else ())}
        if keys & claimed(root, live_now, queued_now):
            return None, "claimed"
        held = queue_startup.held(root)
        capacity_queue = queued_now
        if capacity:
            for t in queued_now:
                if t.get("state") == eph.CLAIMED and (
                        not eph.claim_pid_known(t.get("claimed_by"))
                        or not eph.claim_time_known(t.get("claimed_at"))
                        or not t.get("job")):
                    return None, "claim occupancy UNKNOWN"
            # Until settlement the same launch appears in both ledgers. Only
            # discount its own claim, since a requeue keeps the ticket id.
            holders = eph.slot_holders(live_now)
            launches = [r for r in holders if r.get("ticket_claim")]
            capacity_queue = [t for t in queued_now if t.get("state") != eph.CLAIMED
                              or not t.get("claim_id") or eph.claim_record(t, launches) is None]
            full = free_slots(root, policy, live_now, capacity_queue, pool=pool, now=now, held=held) <= 0
        else:
            full = free_slots(root, policy, live_now, queued_now, held=held) <= 0
        if full and not (allow_wait or releasing):
            return None, "pool full"
        rooms = harness_rooms(policy, live_now, capacity_queue, held)
        harness = harness_for(policy, rooms, admitted, balance, default)
        if harness is None:
            return None, "governor or harness cap refused " + ", ".join(eph.BALANCE_HARNESSES)
        if not bound:
            req = eph.Request(job="task", item=ev["item"], repo=repo, harness=harness,
                              forge=providers.for_repo(repo, forgejo).name)
        ticket = queue_priority.place(
            eph.ticket_for(req, harness=harness, priority=level, requester=REQUESTER, now=now),
            level, observed_at)
        ticket["rank"] = row.get("rank")
        if capacity and (limit := eph.job_cap(policy, "task")) is not None:
            # Use the strict snapshot and the actual ticket (including rank and
            # tie-breaking id). A second, tolerant read could lose a reservation.
            jobs = [r for r in history if r.get("ticket_claim")]
            reserved = eph.starting(root, jobs, now, queue=capacity_queue)
            ahead = eph.claims_ahead(reserved, ticket, shares=policy.track_shares)
            tasks = [r for r in (*holders, *ahead) if r.get("job") == "task"]
            if eph.room(tasks, limit, policy.priority_slots, ticket) <= 0:
                return None, "task concurrency cap"
        if full:
            if allow_wait:
                ready_capacity.save(root, ev, policy.ready_capacity)
            return None, "waiting for pool capacity"
        if bound:
            from .pr_events import ready_work_wire
            ticket["ready_haul"] = ready_work_wire(ev)
            ticket["haul_plan"] = group["plan"]
        else:
            ticket["auto_harness"] = True
        ticket["request_id"] = request_id
        ticket["recruit"] = {"requester": "chaski", "source": READY_WORK_SOURCE,
                             "tier": "focus", "revision": ev["revision"]}
        if chase:
            from .stale_blocker import SOURCE
            ticket["source"] = SOURCE
            ticket["recruit"] = dict(source=SOURCE, requester="chaski", dependent=ev["dependent"],
                                     revision=ev["revision"])
        if releasing:
            ready_capacity.enqueue(root, ev, ticket)
        else:
            eph.enqueue(root, ticket)
    return ticket, ""
