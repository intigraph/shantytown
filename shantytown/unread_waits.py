"""Tell people about queued jobs that wait because their work item cannot be read.

# arming: library; the queue drain records each failed read, the tend reap pass does the rest.

Such a job rightly stays queued: a launch without its item lost holds and pull request
links. But nobody heard of it. The one notice came after hours, to the administrator
only, and after the queue age limit the job was dropped.

What people hear, each once:
  one job     its requester, after an hour
  many jobs   the administrator and every requester, in ONE joint notice
  moving      everybody who was told, when the jobs start or their items can be read again
  age limit   the requester, a day before the drop and at the drop

THE NOTICE MUST NOT NEED THE BOARD: the board is what does not answer. So every notice is
kept in a file here, in the same write that decides it, and leaves through the two local
ways st already has: the live line to the session and the durable event queue that a Stop
hook drains. A notice uses one of them, never both. It leaves the file only on a proof,
either a confirmed submission or the event's own delivered mark. A line that was typed
without a confirmation is looked up in every later pass and never typed again.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
from pathlib import Path
import sys
import time

from . import ephemeral as eph
from .tier import Reason

ITEM, COMMENTS = "item", "comments"
_WHAT = {ITEM: ("its work item", "their work items"),
         COMMENTS: ("the comments of its work item", "the comments of their work items")}

#: Item reads in one pass, and failures in a row after which it asks nothing more. The
#: board is short of capacity exactly when this runs.
READS_PER_PASS = 20
SILENT = 3
READ_BUDGET_S = 60
#: A drain tries a waiting job again this often. A failure younger than this is an answer.
FRESH_S = eph.HOLD_RETRY_S
#: When only a few jobs still wait, the closing notice for the others waits this long.
STRAGGLER_S = 3600
#: A tend pass can be late, and "at least a day before" must still be true.
SLACK_S = 3600
#: One warning also names the requester's jobs that are due this much later.
AHEAD_S = 12 * 3600
DELIVERY_BUDGET_S = 30
GIVE_UP_S = 7 * 86400
NAMED = 10
#: How claim_next begins the reason of a ticket that it drops for its age.
AGE_DROP = "queue age limit"
#: Refusals after which certainly nothing was typed (notify.deferral_reason).
NOT_TYPED = ("no-card", "pane-gone", "not-typed", "pane-in-mode", "task-list", "pane-not-agent")

STARTED, READABLE, DROPPED, WITHDRAWN = "started", "readable", "dropped", "withdrawn"
MOVED = (STARTED, READABLE)


@dataclass(frozen=True)
class Limits:
    """Seconds, and a count. Zero turns that notice off."""
    tell: float = 3600
    joint: float = 1800
    many: int = 3
    settle: float = 600
    warn: float = 86400
    age: float = eph.QUEUE_TTL_S

    @classmethod
    def of(cls, policy):
        return cls(policy.unread_tell_minutes * 60, policy.unread_joint_minutes * 60,
                   policy.unread_joint_count, policy.unread_settle_minutes * 60,
                   policy.queue_drop_warning_hours * 3600, policy.queue_age_limit_hours * 3600)


# --- the file --------------------------------------------------------------------------

def path(root) -> Path:
    return eph.ledger_dir(root) / "unread-waits.json"


def _load(root) -> dict:
    """A damaged file raises: reading it as empty would lose every notice in it."""
    try:
        state = json.loads(path(root).read_text())
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        raise ValueError("invalid unread-waits file")
    for key in ("waits", "told", "joint", "owed"):
        if not isinstance(state.setdefault(key, {}), dict):
            raise ValueError("invalid unread-waits file")
    return state


@contextmanager
def _state(root):
    """One change of the file. Held for file work only: the drain comes here under the
    ledger lock, so nothing in here may wait for the board or for a pane."""
    from .files import write_json_atomic
    with eph._lock_file(root, ".unread-waits.lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = _load(root)
        before = json.dumps(state, sort_keys=True)
        yield state
        if json.dumps(state, sort_keys=True) != before:
            write_json_atomic(path(root), state)


# --- what the drain saw ----------------------------------------------------------------

def failed(root, ticket: dict, reason: str, now: float) -> None:
    """This queued job could not start because `reason` could not be read. Never raises:
    a notice must not stop the queue."""
    from .investigate_alert import alert_ticket
    if alert_ticket(ticket):
        return              # it has its own recheck and nobody ordered it
    try:
        with _state(root) as state:
            wait = state["waits"].get(ticket["id"])
            if wait is None or wait.get("closed"):
                state["waits"][ticket["id"]] = wait = {
                    "item": ticket["item"], "job": ticket["job"], "by": ticket.get("requester"),
                    "reason": reason, "since": now, "covered": bool(wait and wait.get("covered"))}
            elif wait.get("done"):
                # It could be read, or had started, and waits once more.
                wait["since"] = now
                wait.pop("done")
                wait.pop("done_at", None)
            wait["failed"] = max(now, wait.get("failed") or 0)
            wait.pop("ok", None)
    except Exception as error:  # noqa: BLE001
        print(f"  queue: wait of {ticket.get('id')} not recorded ({type(error).__name__})",
              file=sys.stderr)


def covered(root) -> set[str]:
    """Tickets a joint notice spoke for. The queue TTL does not report them again."""
    try:
        return {tid for tid, wait in _load(root)["waits"].items() if wait.get("covered")}
    except (OSError, ValueError, AttributeError):
        return set()        # telling twice is better than not at all


def tells_drop(root, ticket: dict) -> bool:
    """Whether this module tells the requester of this drop, so the drain must not."""
    if not str(ticket.get("reason") or "").startswith(AGE_DROP):
        return False
    try:
        wait = _load(root)["waits"].get(ticket["id"]) or {}
    except (OSError, ValueError):
        return False
    return wait.get("done") == DROPPED or bool(wait) and not wait.get("done")


# --- one pass --------------------------------------------------------------------------

def look(root, read, now: float, *, clock=time.monotonic) -> dict:
    """Ask the board for the items of waiting jobs, those asked longest ago first.

    The drain reads only jobs that a free slot could take, so with a full pool nothing
    else would notice that the board is back. `read(item, reason)` returns what still
    cannot be read, or None. Runs without any lock."""
    state = _load(root)
    queued = {t["id"]: t for t in eph.tickets(root)}
    due = [(wait.get("looked") or 0, tid) for tid, wait in state["waits"].items()
           if not wait.get("closed") and not wait.get("done") and now - wait["failed"] >= FRESH_S
           and (queued.get(tid) or {}).get("state") == eph.QUEUED]
    seen, answers, silent, end = {}, {}, 0, clock() + READ_BUDGET_S
    for _, tid in sorted(due):
        wait = state["waits"][tid]
        ask = wait["item"], wait["reason"]
        if ask not in answers:
            if len(answers) >= READS_PER_PASS or silent >= SILENT or clock() >= end:
                break
            answers[ask] = read(*ask)
            silent = silent + 1 if answers[ask] else 0
        seen[tid] = answers[ask]
    return seen


def step(root, now: float, limits: Limits, *, seen: dict, recipient, administrator) -> None:
    """Follow every wait and decide every notice, in one write of the file.

    `recipient(requester)` names who hears for that requester, or None."""
    with _state(root) as state:
        waits = state["waits"]
        if not waits:
            return
        queued = {t["id"]: t for t in eph.tickets(root)}
        _follow(root, waits, queued, seen, now, limits)

        def to(wait):
            return recipient(wait["by"]) or administrator

        for reason in sorted({w["reason"] for w in waits.values() if not w.get("closed")}):
            _tell(state, reason, now, limits, to, administrator)
        _age(root, state, queued, now, limits, to, administrator)
        for reason in sorted({w["reason"] for w in waits.values() if not w.get("closed")}):
            _close(state, reason, now, limits, to)
        for tid in [t for t, w in waits.items() if w.get("closed") and t not in queued]:
            # The drain asks tells_drop() after the drop, so that answer stays a while.
            if (waits[tid].get("done") != DROPPED
                    or now - waits[tid]["done_at"] > eph.DROPPED_VISIBLE_S):
                del waits[tid]


def _ending(root, tid: str) -> str | None:
    """How a ticket left the queue, or None while that is not known."""
    if eph._ticket_path(root, tid).exists():
        return None                 # still queued, and not readable just now
    kept = eph.kept_path(root, tid)
    if kept is not None:
        return DROPPED if kept.parent.name == "dropped" else WITHDRAWN
    ours = eph.records(root, include_archive=True, where=lambda row: row.get("ticket") == tid,
                       only=lambda row: row.get("ticket") == tid)
    return STARTED if ours else None


def _follow(root, waits, queued, seen, now, limits) -> None:
    for tid, wait in waits.items():
        if wait.get("closed") or wait.get("done"):
            continue
        ticket = queued.get(tid)
        if ticket is None:
            ending = _ending(root, tid)
            if ending is None and now - wait["failed"] > 86400:
                ending = WITHDRAWN  # no trace of it for a day: nothing left to speak of
            if ending:
                wait.update(done=ending, done_at=now)
        elif tid in seen and now >= wait["failed"]:
            wait["looked"] = now
            if seen[tid]:
                wait["failed"] = now
                wait.pop("ok", None)
            # One good answer proves little on a board that refuses every other read.
            elif now - wait.setdefault("ok", now) >= limits.settle:
                wait.update(done=READABLE, done_at=now)


def _open(state, reason) -> dict:
    return {tid: w for tid, w in state["waits"].items()
            if w["reason"] == reason and not w.get("closed")}


def _settled(wait) -> bool:
    """Nothing is left to say of it. A drop is, until its requester was told."""
    return bool(wait.get("done")) and (wait["done"] != DROPPED or bool(wait.get("told_drop")))


def _owe(state, key, to, now, text, *, source, item) -> None:
    state["owed"][f"queue-wait:{key}:{to}"] = {"to": to, "text": text, "at": now,
                                               "from": source, "item": item}


def _tell(state, reason, now, limits, to, administrator) -> None:
    """The joint notice for many, else one notice for one job."""
    waiting = {tid: w for tid, w in _open(state, reason).items() if not w.get("done")}
    told = state["told"].setdefault(reason, {})
    late = {tid: w for tid, w in waiting.items() if now - w["since"] > limits.joint}

    def joint(name):
        told[name] = "joint"
        _owe(state, f"joint:{reason}:{state['joint'][reason]}", name, now,
             _joint_text(reason, waiting), source="spawn-queue", item=None)

    if limits.many and len(late) >= limits.many and administrator and reason not in state["joint"]:
        state["joint"][reason] = now
        for name in sorted({administrator, *map(to, late.values())}):
            joint(name)
    together = reason in state["joint"]
    for tid, wait in waiting.items():
        if together:
            wait["covered"] = True
        if not limits.tell or now - wait["since"] < limits.tell or wait.get("told"):
            continue
        name = to(wait)
        if not name:
            continue                # nobody to tell yet; asked again in the next pass
        if not together:
            told.setdefault(name, "single")
            _owe(state, f"one:{tid}:{wait['since']}", name, now, _one_text(tid, wait),
                 source=tid, item=wait["item"])
        elif told.get(name) != "joint":
            # Ordered after the joint notice by someone it did not reach.
            joint(name)
        wait["told"] = name


def _age(root, state, queued, now, limits, to, administrator) -> None:
    """Before the drop and at the drop, one notice per person and pass."""
    near, gone = {}, {}
    margin = min(limits.warn + SLACK_S, limits.age / 2)
    for tid, wait in state["waits"].items():
        if wait.get("closed"):
            continue
        if wait.get("done") == DROPPED and not wait.get("told_drop"):
            try:
                ticket = json.loads(eph.kept_path(root, tid).read_text())
            except (OSError, ValueError, AttributeError):
                continue            # read again in the next pass
            wait["told_drop"] = True
            name = to(wait)
            # The startup incident of a lost ticket already goes to the administrator.
            if (str(ticket.get("reason") or "").startswith(AGE_DROP) and name
                    and not (name == administrator and ticket.get("startup_incident"))):
                gone.setdefault(name, {})[tid] = wait
        elif not wait.get("done") and limits.age and limits.warn and tid in queued:
            ticket = queued[tid]
            left = limits.age - (now - eph._waits_since(ticket) - ticket.get("held_s", 0))
            if not wait.get("warned") and left <= margin + AHEAD_S and (name := to(wait)):
                near.setdefault(name, {})[tid] = (left, wait)
    for name, rows in near.items():
        first = min(left for left, _ in rows.values())
        if first > margin:
            continue
        for _, wait in rows.values():
            wait["warned"] = True
        _owe(state, f"warn:{now}", name, now,
             _warn_text({tid: w for tid, (_, w) in rows.items()}, now + max(0, first), limits.age),
             source="spawn-queue", item=None)
    for name, rows in gone.items():
        _owe(state, f"dropped:{now}", name, now, _drop_text(rows, limits.age),
             source="spawn-queue", item=None)


def _close(state, reason, now, limits, to) -> None:
    """One closing notice to each person who was told, with the number."""
    rows = _open(state, reason)
    told = state["told"].setdefault(reason, {})

    def finish(group) -> dict | None:
        """The jobs that still wait, or None while it is too early to close."""
        still = {tid: w for tid, w in group.items() if not w.get("done")}
        moved = [w["done_at"] for w in group.values() if w.get("done") in MOVED]
        if still and not (moved and min(moved) <= now - STRAGGLER_S
                          and len(still) < max(limits.many, 1)):
            return None
        for wait in group.values():
            if _settled(wait):
                wait["closed"] = True
        return still

    def closing(name, group, still):
        if any(w.get("done") in MOVED for w in group.values()):
            _owe(state, f"moving:{reason}:{now}", name, now, _moving_text(reason, group, still),
                 source="spawn-queue", item=None)

    if reason in state["joint"]:
        still = finish(rows)
        if still is None:
            return
        for name in sorted(told):
            closing(name, rows, still)
        del state["joint"][reason]
        told.clear()
        for wait in still.values():     # known to its requester, who hears when it moves
            wait["told"] = wait.get("told") or to(wait)
            if wait["told"]:
                told[wait["told"]] = "single"
        return
    for name in sorted(told):
        mine = {tid: w for tid, w in rows.items() if w.get("told") == name}
        still = finish(mine)
        if still is not None:
            closing(name, mine, still)
            if not still:
                del told[name]
    for wait in rows.values():
        if _settled(wait) and (not wait.get("told") or wait["told"] not in told):
            wait["closed"] = True       # it moved before anybody heard of it


# --- the words -------------------------------------------------------------------------

def _when(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(at))


def _names(rows) -> str:
    out = ", ".join(f"{tid} ({rows[tid]['item']})" for tid in sorted(rows)[:NAMED])
    return out + (f" and {len(rows) - NAMED} more, see `st agent spawn --list`"
                  if len(rows) > NAMED else "")


def _jobs(count: int) -> str:
    return f"{count} queued job" + ("" if count == 1 else "s")


def _one_text(tid, wait) -> str:
    return (f"Queued {wait['job']} job {tid} for {wait['item']} waits: st cannot read "
            f"{_WHAT[wait['reason']][0]}. It waits for that since {_when(wait['since'])}. It stays "
            "queued and starts by itself when that can be read again. You will hear when it moves.")


def _joint_text(reason, rows) -> str:
    return (f"{_jobs(len(rows))} wait for one reason: st cannot read {_WHAT[reason][1]}. The first "
            f"waits since {_when(min(w['since'] for w in rows.values()))}. They stay queued and start "
            f"by themselves when that can be read again: {_names(rows)}. Jobs that join them bring no "
            "new notice. You will hear once when they move.")


def _moving_text(reason, rows, still) -> str:
    def count(*kinds):
        return sum(w.get("done") in kinds for w in rows.values())
    moved, started, ended = count(*MOVED), count(STARTED), count(DROPPED, WITHDRAWN)
    return (f"{_jobs(moved)} that waited because st could not read {_WHAT[reason][moved != 1]} "
            f"{'moves' if moved == 1 else 'move'} again: {started} started, {moved - started} can be "
            "read again and need only a free slot."
            + (f" {ended} left the queue without a start." if ended else "")
            + (f" {len(still)} still wait: {_names(still)}." if still else ""))


def _again(rows) -> str:
    return "`st agent spawn --requeue " + (next(iter(rows)) if len(rows) == 1 else "TICKET") + "`"


def _warn_text(rows, first, age) -> str:
    return (f"{_jobs(len(rows))} will be dropped after {age / 3600:g}h in the queue, the first at "
            f"about {_when(first)}, if the board cannot be read before that: {_names(rows)}. "
            f"After the drop, {_again(rows)} orders it again.")


def _drop_text(rows, age) -> str:
    return (f"{_jobs(len(rows))} dropped after {age / 3600:g}h in the queue, because the work item "
            f"could not be read: {_names(rows)}. Nothing starts this work by itself. "
            f"{_again(rows)} orders it again.")


# --- delivery --------------------------------------------------------------------------

def deliver(root, reg, panes, *, drains, now: float, clock=time.monotonic) -> list[str]:
    """Send what is owed. Returns a line for each notice that is not proven yet.

    `drains(name)`: this person has a Stop hook that empties the event queue."""
    from . import halt
    if not _load(root)["owed"]:
        return []
    lines, end = [], clock() + DELIVERY_BUDGET_S
    with eph._lock_file(root, ".unread-notices.lock") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []               # another pass is sending them
        halted = halt.active(root) is not None
        # Loaded under the lock: a pass that just ended has proven some of them.
        for key, notice in sorted(_load(root)["owed"].items(), key=lambda row: (row[1]["at"], row[0])):
            if clock() >= end:
                lines.append("queue wait notices: the pass used its time; the rest are kept")
                break
            try:
                result = _send(root, reg, panes, key, notice, drains, halted, now)
            except Exception as error:  # noqa: BLE001 — one notice must not hold up the others
                result = f"kept ({type(error).__name__})"
            if result and now - notice["at"] > GIVE_UP_S:
                lines.append(f"queue wait notice to {notice['to']} NOT proven in 7 days, given up")
                result = ""
            if not result:
                with _state(root) as state:
                    state["owed"].pop(key, None)
            elif result != "queued":
                lines.append(f"queue wait notice to {notice['to']}: {result}")
    return lines


def _mark(root, key, **fields) -> None:
    with _state(root) as state:
        notice = state["owed"][key]
        for name, value in fields.items():
            if value is None:
                notice.pop(name, None)
            else:
                notice[name] = value


def _send(root, reg, panes, key, notice, drains, halted, now) -> str:
    """"" when it is proven to have arrived, else what is known."""
    from .notify import push_to_own_pane
    from .quiet_notice import _submission_proven, _submission_target
    to, text = notice["to"], "[st spawn queue] " + notice["text"]
    if notice.get("queued"):
        return _queue(root, key, notice)
    if "typed" in notice:
        if _submission_proven(panes, to, text, notice["typed"]):
            return ""
        return "typed, arrival UNKNOWN; not typed again"
    if halted:
        return "kept, the fleet is halted"
    # Before the keys: a process that dies while typing must not type it again.
    _mark(root, key, typed=_submission_target(reg, panes, to, now) or {})
    why = []
    if push_to_own_pane(reg, panes, to, text, deferred=why):
        return ""
    if not why or why[-1] not in NOT_TYPED:
        return "typed, arrival UNKNOWN; not typed again"
    if not drains(to):
        _mark(root, key, typed=None)
        return f"kept ({why[-1]})"
    # From here on the event queue owns it, so the live line is not tried again.
    _mark(root, key, typed=None, queued=True)
    return _queue(root, key, notice)


def _queue(root, key, notice) -> str:
    from .events import FilesEvents
    event = FilesEvents(Path(root) / "events").persist(
        to=notice["to"], frm=notice["from"], reason=Reason.QUEUE_WAIT.value, rose=True,
        item=notice["item"], item_status=None, detail=notice["text"], key=key)
    return "" if event.delivered else "queued"
