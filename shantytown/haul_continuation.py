"""Resume one named, unstarted member of a haul that yielded, exactly once.

# arming: library; the queue drain decides it. Off without [ephemeral.haul_continuation].

A haul that yields to more urgent work checkpoints its remaining members and ends.
Nothing asked for them again: the recruiter takes only what its own filters admit,
so a low-priority member without the ready label stayed behind for good.

An operator names one haul, the job that yielded and one member. That entry is the
whole authority: it starts no other member and waives no check. Every other fact
comes from a receipt st wrote itself or from a fresh board read. What a receipt does
not prove is UNKNOWN, and then nothing is queued.

The result is one ordinary queue ticket, launched or refused like any other. Its id
follows from haul, job, member and checkpoint. It is written to a side file first and
then moved into the queue, so after a crash the side file answers the one question
that matters: while it is there nothing was queued, and once it is gone nothing may
be queued again.
"""
from __future__ import annotations

import hashlib
import json
import time

from . import ephemeral as eph

#: On the haul's job record (the state) and on the ticket (the authority it used).
FIELD = "haul_continuation"
SUBMITTING, SUBMITTED, STOPPED = "submitting", "submitted", "stopped"
_NAMES = ("haul", "job", "member")


class Unproved(Exception):
    """A fact that the continuation needs is missing or unreadable. Nothing is queued."""


class Claimed(Unproved):
    """Somebody else has the member now."""


class Over(Exception):
    """The continuation can never be right any more. It ends for good."""


def configuration(raw) -> dict:
    if (not isinstance(raw, dict) or set(raw) != {"authorized", *_NAMES} or raw["authorized"] is not True
            or not all(isinstance(raw[k], str) and eph._ITEM.fullmatch(raw[k]) for k in _NAMES)
            or not eph.name_fits(raw["job"], "task") or raw["haul"] == raw["member"]):
        raise ValueError("needs exactly authorized = true, haul, job and member")
    return dict(raw)


def authority(root) -> dict | None:
    from . import config
    cfg, error = config.load_or_default(root)
    if error:
        raise Unproved("configuration unreadable")
    return cfg.ephemeral.haul_continuation


def _need(fact, why):
    if not fact:
        raise Unproved(why)


def receipts(rec, granted) -> dict:
    """The unstarted member's row, when the ended haul's own record proves all of it."""
    group, end, receipt, lease, result = (
        rec.get(key) if isinstance(rec.get(key), dict) else {}
        for key in ("bound_haul", "end_publication", "publication", "publication_binding", "result"))
    _need(rec.get("name") == granted["job"] and rec.get("job") == "task"
          and rec.get("item") == granted["haul"], "the job record is not that haul's")
    _need(result.get("verdict") == "yielded" and result.get("cause") == "report"
          and group.get("handoff") == group.get("reason") == "yield", "the haul did not end in a yield")
    _need(group.get("finished") is True, "the board did not acknowledge the haul's finish")
    _need(rec.get("state") == eph.DONE and type(rec.get("torn_down_at")) in (int, float),
          "the haul's job has not released its slot")
    _need(not group.get("undelivered") and not group.get("partial")
          and not rec.get("publication_refusal") and not rec.get("publication_receipt_error"),
          "the haul's finished work is not proved delivered")
    head, pr = lease.get("head"), lease.get("pr")
    _need(receipt.get("verified") is True and end.get("state") == "published"
          and isinstance(head, str) and eph._SHA.fullmatch(head) and type(pr) is int and pr > 0
          and lease.get("branch") and lease.get("repo") == rec.get("repo")
          and all(receipt.get(key) == lease[key] for key in ("repo", "pr", "branch", "head"))
          and (end.get("pr"), end.get("head")) == (pr, head), "no exact verified publication")
    _need((end.get("hold") or {}).get("set") is True, "the publication's hold was not read back")
    rows = [m for m in group.get("members") or () if m.get("id") == granted["member"]]
    actuals = [m for m in (group.get("actuals") or {}).get("members") or ()
               if m.get("id") == granted["member"]]
    _need(len(rows) == len(actuals) == 1, "the haul has no such member")
    _need("base" not in rows[0] and "outcome" not in rows[0]
          and actuals[0].get("outcome") == "not-started", "the member was already started")
    from .bound_haul import CHECKPOINT_PREFIX
    _need(str(rows[0].get("checkpoint_comment") or "").startswith(CHECKPOINT_PREFIX),
          "the haul recorded no checkpoint for the member")
    return rows[0]


def _history(root, since):
    """(jobs, tickets on disk by place), or Unproved when any record is unreadable.

    Archived jobs only from `since` on: an older one cannot be about this yield."""
    unreadable = []
    jobs = eph.records(root, include_archive=True, unreadable=unreadable,
                       where=lambda row: (row.get("spawned_at") or 0) >= since)
    kept = eph.kept_tickets(root, unreadable=unreadable)
    _need(not unreadable, "a job record or ticket is unreadable")
    return jobs, list(kept.values())


def _ran(row) -> bool:
    return bool((row.get("turns") or (row.get("delivery") or {}).get("state") == "verified")
                and not eph.launch_requeued(row.get("result") or {}))


def _yielded_to(rec) -> dict:
    """The work the haul made room for. A yield from before st kept it proves nothing."""
    named = rec["bound_haul"].get("yielded_to")
    _need(isinstance(named, dict) and isinstance(named.get("item"), str)
          and type(named.get("at")) in (int, float), "the haul's record does not name the work it yielded to")
    return named


def _turn(named, jobs) -> None:
    """The named work took its turn: its own job received its prompt after the yield."""
    if tid := named.get("ticket"):
        taken = [row for row in jobs if row.get("ticket") == tid and row.get("item") == named["item"]]
    else:
        taken = [row for row in jobs if row.get("job") == "task" and row.get("item") == named["item"]]
    _need(any((row.get("spawned_at") or 0) >= named["at"] and _ran(row) for row in taken),
          f"{named['item']} has not taken its turn yet")


def identity(granted, row) -> tuple[str, str]:
    """(request id, ticket id): the same after every restart."""
    parts = [*(granted[key] for key in _NAMES), row["checkpoint_comment"]]
    key = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    return key, eph.TICKET_PREFIX + key[:12]


def _slot(root, tid):
    return eph.queue_dir(root) / "haul-continuation" / f"{tid}.json"


def _save(root, rec, **state):
    rec[FIELD] = state
    eph.write(root, rec)


def _state(rec) -> str | None:
    saved = rec.get(FIELD)
    if saved is None:
        return None
    _need(isinstance(saved, dict) and saved.get("state") in (SUBMITTING, SUBMITTED, STOPPED),
          "the recorded continuation state is malformed")
    return saved["state"]


def _reconcile(root, rec, granted, row) -> str:
    """Settle from durable evidence what an earlier pass did. Caller holds the lock."""
    key, tid = identity(granted, row)
    since = _yielded_to(rec)["at"]
    jobs, kept = _history(root, since)
    mine = [r for r in (*jobs, *(t for _, t in kept)) if r.get("request_id") == key or tid in (r.get("id"), r.get("ticket"))]
    if mine:
        _save(root, rec, state=SUBMITTED, ticket=tid, request_id=key, at=time.time(), granted=granted)
        return f"{tid} was already queued for {granted['member']}"
    if _state(rec) == SUBMITTING and not _slot(root, tid).exists():
        raise Over(f"delivery of {tid} is UNKNOWN; it is not queued again")
    # An attempt from before the haul is history. One that still runs or waits is not.
    others = [r for r in jobs if r["name"] != rec["name"]
              and (r.get("state") != eph.DONE or (r.get("spawned_at") or 0) >= since)]
    others += [t for where, t in kept if where == "queued" or (t.get("enqueued_at") or 0) >= since]
    other = [r for r in others if eph.source_job(r) and (r.get("item") == granted["member"] or granted["member"] in (r.get("bound_members") or ()))]
    if other:
        raise Over(f"{other[0].get('name') or other[0]['id']} already took {granted['member']}")
    _turn(_yielded_to(rec), jobs)
    return ""


def _checkpoint(rec, row, raw) -> None:
    """The newest checkpoint on the member is, word for word, the one this haul posted."""
    from .bound_haul import CHECKPOINT_PREFIX
    from .job_context import _newest, complete_comments
    rows = complete_comments(raw)
    _need(rows is not None, "the member's comments could not be read completely")
    newest = next((c for c in _newest(rows)
                   if str(c.get("text") or "").startswith(CHECKPOINT_PREFIX)), None)
    _need(newest, "the haul's checkpoint is not on the member")
    if (str(newest.get("author") or "").rsplit("/", 1)[-1] != rec["name"]
            or newest["text"].strip() != row["checkpoint_comment"]):
        raise Over("the member has a newer or changed checkpoint")


def _released(tracker, rec, granted) -> None:
    """The board shows the same haul yielded by the same job, with the member in it."""
    data = tracker.haul("show", granted["haul"])
    _need(isinstance(data, dict) and data.get("id") == granted["haul"] and data.get("job") == rec["name"]
          and data.get("state") == "handed-off" and data.get("reason") == "yield"
          and data.get("repository") == rec["repo"]
          and granted["member"] in [m.get("id") for m in data.get("members") or ()],
          "the board does not show that haul as yielded by that job")


def _unclaimed(item, granted, now) -> None:
    from .queue_priority import start_condition
    _need(item.id == granted["member"] and not item.unreadable_deps, "the member could not be read")
    if (item.status or "").lower() in eph.CLOSED_STATUSES:
        raise Over("the member is closed")
    if why := start_condition(vars(item), now):
        raise Unproved(f"the member may not start: {why}")
    if item.status != "open" or (item.assignee or "").strip():
        raise Claimed("somebody has the member")
    _need(type(item.priority) is int, "the member's priority is unknown")


def _observe(tracker, rec, row, granted):
    now = time.time()
    item, raw = tracker.show_with_comments(granted["member"])
    _unclaimed(item, granted, now)
    _checkpoint(rec, row, raw)
    return item, now


def _current(root):
    """(authority, record, member row), or None when there is nothing left to decide."""
    granted = authority(root)
    if granted is None:
        return None
    rec = eph.read(root, granted["job"])
    _need(rec, "no record of that job")
    if _state(rec) in (SUBMITTED, STOPPED):
        return None
    row = receipts(rec, granted)
    _yielded_to(rec)
    return granted, rec, row


def waiting(root) -> bool:
    """Whether the ledger alone says that a drain could submit now. Reads no board."""
    try:
        if (found := _current(root)) is None:
            return False
        _turn(_yielded_to(found[1]), _history(root, _yielded_to(found[1])["at"])[0])
        return True
    except (Unproved, OSError, ValueError, KeyError, TypeError, AttributeError, eph.Refused):
        return False


def advance(root, *, tracker, build, hold="") -> str:
    """One pass. Returns a line for the drain's log, or "" when nothing is due.

    `tracker()` gives the board, `build(rec, item, at)` the ordinary ticket for the
    member, `hold` is why the pool takes no work at all now."""
    try:
        with eph.lock(root):
            if (found := _current(root)) is None:
                return ""
            granted, rec, row = found
            try:
                if done := _reconcile(root, rec, granted, row):
                    return done
            except Over as over:
                return _stop(root, granted, over)
        if hold:
            return f"waits for {granted['member']}: {hold}"
        board = tracker()
        _released(board, rec, granted)
        item, at = _observe(board, rec, row, granted)
        key, tid = identity(granted, row)
        ticket = dict(build(rec, item, at), id=tid, request_id=key, **{FIELD: granted})
        with eph.lock(root):
            # The reads took time. The whole decision stands only on unchanged facts.
            if _current(root) != (granted, rec, row):
                raise Unproved("the authority or the haul's record changed")
            if done := _reconcile(root, rec, granted, row):
                return done
            _submit(root, rec, granted, ticket)
        return f"queued {tid} for {granted['member']}"
    except Over as over:
        with eph.lock(root):
            return _stop(root, granted, over)
    except Exception as error:  # noqa: BLE001 - an undecided continuation never stops the queue
        why = str(error) if isinstance(error, (Unproved, eph.Refused)) else type(error).__name__
        return f"UNKNOWN, nothing queued: {why[:200]}"


def _stop(root, granted, why) -> str:
    """End it for good. Caller holds the lock. A settled answer is never replaced."""
    rec = eph.read(root, granted["job"])
    if _state(rec) not in (SUBMITTED, STOPPED):
        _save(root, rec, state=STOPPED, reason=str(why), at=time.time(), granted=granted)
    return f"stopped for {granted['member']}: {why}"


def _submit(root, rec, granted, ticket) -> None:
    """Caller holds the lock. The move is the one moment at which the ticket is queued."""
    slot = _slot(root, ticket["id"])
    slot.parent.mkdir(parents=True, exist_ok=True)
    eph.write_kept(slot, ticket)
    state = dict(ticket=ticket["id"], request_id=ticket["request_id"], at=time.time(), granted=granted)
    _save(root, rec, state=SUBMITTING, **state)
    slot.replace(eph._ticket_path(root, ticket["id"]))
    _save(root, rec, state=SUBMITTED, **state)


def recheck(root, ticket, tracker) -> None:
    """Before the ticket launches: it can wait longer than the facts it rests on."""
    try:
        granted = authority(root)
        if granted != ticket[FIELD]:
            raise eph.Refused("the authority for this haul continuation was withdrawn or changed")
        rec = eph.read(root, granted["job"]) or {}
        row = receipts(rec, granted)
        if (rec.get(FIELD) or {}).get("ticket") != ticket["id"] or identity(granted, row)[1] != ticket["id"]:
            raise eph.Refused("the haul's record does not name this continuation ticket")
        _observe(tracker(), rec, row, granted)
    except eph.Refused:
        raise
    except (Claimed, Over) as gone:
        # A ticket that waited here would keep the member from whoever has it.
        raise eph.Refused(f"haul continuation is over: {gone}") from None
    except Exception as error:  # noqa: BLE001 - UNKNOWN keeps the ticket
        why = str(error) if isinstance(error, Unproved) else type(error).__name__
        raise eph.Passing(f"haul continuation UNKNOWN: {why[:160]}") from None


def line(rec) -> str:
    """One `--list` line for a continuation that ended without a ticket, else ''."""
    saved = rec.get(FIELD)
    if not isinstance(saved, dict) or saved.get("state") != STOPPED:
        return ""
    return f"{rec['name']:<20} haul continuation stopped: {saved.get('reason')}"
