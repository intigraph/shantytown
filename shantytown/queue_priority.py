"""A waiting ticket stands where its item stands NOW.

# arming: library; the queue drain, the tend listing and the spawn call it.

A ticket used to keep the number it was queued with. The item changed, the ticket did
not, and P0 items waited for hours behind P2 work. So the item's priority is the one
truth, and the ticket holds a copy that is corrected here, up and down, without losing
its age.

The board is short of capacity, so nothing here reads on a timer. The numbers come from
the open listing a tend pass reads anyway and from one read of only the waiting
items just before a drain fills a free slot, at most once a minute. A full pool reads nothing.

A failed read changes nothing: the last known number counts, and `--list` says it is old.
"""
from __future__ import annotations

import json
import time

from . import ephemeral as eph

#: The least time between two reads of the waiting items.
READ_EVERY_S = 60
#: How long a start condition holds a ticket before its item is read again. One exact
#: read per held ticket in this time, and only while a slot is free for it.
HOLD_S = 300
#: Only the exact read of one item sees its dependencies; a listing cannot clear this.
BLOCKER = "gated by open blocker(s) "


def _state_path(root):
    return eph.ledger_dir(root) / "queue-priority.json"


def _state(root) -> dict:
    try:
        data = json.loads(_state_path(root).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(root, state: dict) -> None:
    from .files import write_json_atomic
    write_json_atomic(_state_path(root), state)


def _level(row: dict) -> int | None:
    from .priority_advisory import priority
    level = priority(row)
    return level if level is not None and level >= 0 else None


def _source(ticket: dict) -> str:
    """The item whose priority counts: a bound haul stands where its first member does."""
    members = ticket.get("bound_members")
    return members[0] if members else ticket["item"]


def place(ticket: dict, level: int | None, at: float) -> dict:
    """The ticket with its item at `level`. A recorded raise keeps it above its item,
    never below; without one the item's number is the ticket's."""
    from .investigate_alert import alert_ticket
    # A relaunch can fall back to a listing older than the claimed ticket.
    if level is None or at < (ticket.get("item_priority_at") or 0) or alert_ticket(ticket):
        return ticket
    out = dict(ticket, priority=level, item_priority=level, item_priority_at=at)
    out.pop("item_unread", None)
    out.pop("priority_missing", None)
    if raised := ticket.get("raised"):
        # A raise from before `to` existed: the ticket's own number is what was asked for.
        to = raised.get("to", ticket.get("priority"))
        if type(to) is int:
            out.update(raised=dict(raised, to=to), priority=min(level, to))
    return out


def yields_slot(root, ticket, policy, skip, now, *, host_hold=False, disk_hold=False):
    """Re-run routing after a demotion, treating our claim as still waiting."""
    from . import host_admission
    from .investigate_alert import alert_ticket
    jobs = eph.records(root)
    others = [t for t in eph.drain_candidates(root) if t["id"] not in skip
              and t["id"] != ticket["id"] and not alert_ticket(t)
              and (not host_hold or host_admission.overridden(t))
              and (not disk_hold or eph.reclaims(t))]
    reserved = [t for t in eph.starting(root, jobs, now) if t["id"] != ticket["id"]]
    ready = eph.claimable([dict(ticket, state=eph.QUEUED), *others],
                          eph.live_jobs(jobs), reserved, now, **eph.queue_routing(root, policy))
    return not ready or ready[0]["id"] != ticket["id"]


def last_known(root, item: str) -> tuple[int | None, float]:
    """The item's priority in the last open listing, for an item that cannot be read."""
    from .lost_starts import _board
    at, items = _board(root, [])
    return _level(items.get(item) or {}), at or 0.0


def hold_label(labels) -> str:
    """The first label that keeps an item from starting, or "". The one rule for it: an
    ended deferral used its own list and reopened items that the queue passes over."""
    from .recruit import _HOLD, _PARKED
    for label in labels or ():
        text = str(label).lower()
        if _HOLD.search(text) or text in _PARKED or text.startswith(("parked:", "blocked")):
            return str(label)
    return ""


def start_condition(row: dict, now: float) -> str:
    """What keeps the item from starting, however urgent it is, or "". Labels, status
    and dates only: a title that mentions waiting must not strand a queued job."""
    from .lost_starts import deferred
    status = str(row.get("status") or "").lower()
    if status == "blocked":
        return "status blocked"
    if deferred(row, now):
        return "deferred" + (f" until {row['defer_until']}" if row.get("defer_until") else "")
    if label := hold_label(row.get("labels")):
        return f"label {label}"
    if blockers := tuple(row.get("open_blockers") or ()):
        return (BLOCKER + ", ".join(map(str, blockers[:5]))
                + (f" (+{len(blockers) - 5} more)" if len(blockers) > 5 else ""))
    return ""


def follow(root, rows: dict, at: float, now: float, *, wanted=()) -> list[dict]:
    """Move every waiting ticket to where its item stood at `at`. Caller holds lock().

    `rows` maps item IDs to listing rows; an item that is not in it keeps its last known
    number. Returns the tickets that may start now and could not before: they became P0,
    or their item stopped waiting."""
    freed = []
    for t in eph.drain_candidates(root):
        if t.get("state") != eph.QUEUED or at < (t.get("item_priority_at") or 0):
            continue            # launching already, or this listing is older than what it knows
        source = _source(t)
        level = _level(rows.get(source) or {})
        new = place(t, level, at)
        # A later open listing may omit the same item. Only a usable number
        # for this ticket's source clears the warning, even on a bound haul.
        if level is None and source in wanted:
            new = dict(new, priority_missing=True)
        if (row := rows.get(t["item"])) is not None and eph.holds_back(t):
            held = t.get("waits_on") or {}
            if why := start_condition(row, now):
                # The drain may add what else holds a deferred item after "; ".
                if why != held.get("why") and not (held.get("why") or "").startswith(why + "; "):
                    new = dict(new, waits_on={"why": why, "until": now + HOLD_S})
            elif held and not held["why"].startswith(BLOCKER):
                new = {k: v for k, v in new.items() if k != "waits_on"}
        if not _changed(t, new):
            continue            # a pass that changes nothing writes nothing
        eph.update_ticket_without_grant(root, new)
        if _freed(t, new):
            freed.append(new)
    return freed


def _changed(before: dict, after: dict) -> bool:
    return {**before, "item_priority_at": None} != {**after, "item_priority_at": None}


def _freed(before: dict, after: dict) -> bool:
    return not after.get("waits_on") and bool(
        before.get("waits_on") or eph.urgent(after) and not eph.urgent(before))


def _superseded(state, at):
    # An unchanged ticket keeps its old timestamp, so it cannot settle this race.
    return at < (state.get("read_at") or 0)


def _accept(root, state, rows, at, now, *, wanted=None):
    """Apply a current answer under the lock without losing a later attempt."""
    freed = follow(root, rows, at, now, wanted=set(wanted or ()))
    state.update(read_at=at, tried_at=max(at, state.get("tried_at") or 0))
    if at > (state.get("failed_at") or 0):
        state.pop("failed_at", None)
        state.pop("error", None)
    _save(root, state)
    return freed


def listed(root, rows, at: float, *, now: float | None = None) -> list[dict]:
    """Follow a complete open listing that was asked for at `at`. Also returns the
    tickets whose item is due to be asked again: with an idle pool no job end comes to
    start them after their blocker closed."""
    if not eph.tickets(root):
        return []
    now = time.time() if now is None else now
    with eph.lock(root):
        state = _state(root)
        if _superseded(state, at):
            return []
        items = {str(r["id"]): r for r in rows if isinstance(r, dict) and r.get("id")}
        freed = _accept(root, state, items, at, now)
        return freed + [t for t in eph.drain_candidates(root) if t.get("state") == eph.QUEUED
                        and t.get("waits_on") and t["waits_on"]["until"] <= now]


def start_now(root, freed: list[dict]) -> bool:
    """Kick the drain for tickets that may start now, if a slot is free for one."""
    from . import queue_wake
    return bool(freed) and queue_wake.state(root) == queue_wake.CLEAR and eph.kick_drain(root)


def _slot_free(root, policy, waiting: list[dict], now: float) -> bool:
    """Whether some waiting ticket could start if its item were P0 now. The stored
    numbers cannot answer: the item that became P0 is the one they are wrong about."""
    jobs = eph.records(root)
    asked = [{**t, "priority": 0, "waits_on": None} for t in waiting
             if (t.get("not_before") or 0) <= now]
    return bool(eph.route(asked, [*eph.live_jobs(jobs), *eph.starting(root, jobs, now)],
                          **eph.queue_routing(root, policy)))


def refresh(root, policy, read, *, now: float | None = None) -> bool:
    """One read of the waiting items, if a slot is free and none was made for a minute.

    `read(ids)` returns {id: row}. It runs without the ledger lock, which every spawn and
    report takes. True when it was asked."""
    from .investigate_alert import alert_ticket
    now = time.time() if now is None else now
    with eph.lock(root):
        state = _state(root)
        last = max(state.get("tried_at") or 0, state.get("read_at") or 0)
        if last and now - last < READ_EVERY_S:
            return False
        waiting = [t for t in eph.drain_candidates(root)
                   if t.get("state") == eph.QUEUED and not alert_ticket(t)]
        if not waiting or not _slot_free(root, policy, waiting, now):
            return False
        # Written before the read: a second drain, or a read that hangs, asks no more.
        _save(root, dict(state, tried_at=now))
    wanted = list(dict.fromkeys(i for t in waiting for i in (_source(t), t["item"])))
    try:
        rows, error = read(wanted), None
    except Exception as failure:  # noqa: BLE001 — the last known numbers still order the queue
        rows, error = {}, type(failure).__name__
    with eph.lock(root):
        state = _state(root)
        if _superseded(state, now):
            return True
        if error:
            if now > (state.get("failed_at") or 0):
                _save(root, dict(state, failed_at=now, error=error))
        else:
            _accept(root, state, rows, now, now, wanted=wanted)
    return True


def read_items(tracker, identifiers: list[str]) -> dict[str, dict]:
    """Exactly these items, in any state, from one listing."""
    from .br import BrTracker, _union_listing
    from .files import FilesTracker
    if isinstance(tracker, FilesTracker):
        out = {}
        for item in identifiers:
            try:
                out[item] = vars(tracker.get(item))
            except LookupError:
                continue
        return out
    if not isinstance(tracker, BrTracker):
        raise TypeError("this tracker cannot list items by ID")
    rows = _union_listing(tracker, "list", *(part for item in identifiers for part in ("--id", item)),
                          "--all", "--deferred", "--json", "--limit", "0", what="waiting items")
    return {row["id"]: row for row in rows if row.get("id") in set(identifiers)}


def lines(root, now: float) -> list[str]:
    """How many tickets run on P0 and how fresh the numbers are, for --list."""
    from .investigate_alert import alert_ticket
    queued = [t for t in eph.tickets(root) if not alert_ticket(t)]
    if not queued:
        return []
    first = [t["item"] for t in queued if eph.urgent(t)]
    line = f"queue: {len(first)} of {len(queued)} ticket(s) run on P0"
    if first:
        line += " (" + ", ".join(first[:10]) + (", ..." if len(first) > 10 else "") + ")"
    state = _state(root)
    def ago(when):
        return f"{int(max(0, now - when) // 60)}m ago"
    read = f"read {ago(state['read_at'])}" if state.get("read_at") else "not read since they were queued"
    if state.get("error"):
        line += (f"; item priorities are OLD: the read {ago(state['failed_at'])} failed "
                 f"({state['error']}), the numbers were {read}")
    else:
        line += f"; item priorities {read}"
    missing = list(dict.fromkeys(_source(t) for t in queued if t.get("priority_missing")))
    if missing:
        line += "; OLD: not found, so their last number counts: " + ", ".join(missing[:5])
    return [line]
