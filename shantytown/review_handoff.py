"""One independent review for a held draft that a finished task job published.

# arming: library; a task job's ending records the handoff, the queue drain that
# the same ending starts admits it. Off unless [ephemeral] review_handoff = true.

The PR lifecycle producer skips drafts, and st opens every pull request that has
to wait for a review as a held draft. So each side waited for the other: held
drafts piled up, and no review was ever asked for.

The request comes from the job's own ledger record, never from the pull request:
the ending proves item, repository, number, branch and full head. What the forge
shows can only stop a review (closed, moved, no hold, a verdict, a WIP mark).
A forge, board or ledger that cannot be read is UNKNOWN: the handoff waits, with a
growing delay and an end, and nothing is queued on a guess.

It queues one ordinary review ticket and launches nothing. Pool, budget, harness
and duplicate checks are those of every ticket. It never changes a label, a draft
or a merge, and the approve of such a review leaves draft and hold in place too
(see landing_held): a person decides about both.
"""
from __future__ import annotations

import json
import re

from . import ephemeral as eph, hold_comment, pr_events as pe, publication_providers as providers

FIELD = "review_handoff"
#: On the ticket and the job record. It grants nothing; it names who asked.
RECRUIT = {"requester": "shantytown", "source": "st:held-draft-published"}
PENDING, ADMITTED, COVERED = "pending", "admitted", "covered"
SUPERSEDED, DECLINED, CAPPED, EXPIRED = "superseded", "declined", "capped", "expired"

HOLDS = {"hold", "do-not-merge"}
#: Labels, on the item or the pull request, that say nobody should review it now.
NO_REVIEW = {"no-review", "wip"}
#: Holds that wait for something a review cannot give: another change or a time.
#: The review comes when that is settled and the head is final. "decision" was one
#: of them, but most such holds say "release after an independent review", so the
#: rule kept away the very review they waited for.
OTHER_GATES = {"order", "window"}
_WIP = re.compile(r"\s*(?:\[WIP\]|WIP\b)", re.IGNORECASE)

MAX_ATTEMPTS = 8
TTL_S = 24 * 3600
_FIRST_WAIT_S, _LONGEST_WAIT_S = 5 * 60, 4 * 3600


class Unread(Exception):
    """A fact this decision needs could not be read. Never a yes or a no."""


def enabled(root) -> bool:
    from . import config
    cfg, error = config.load_or_default(root)
    return not error and cfg.ephemeral.review_handoff is True


def dispatched(rec) -> bool:
    """Whether this ticket or job record is a review that a handoff queued."""
    return isinstance(rec, dict) and rec.get("job") == "review" and rec.get("recruit") == RECRUIT


def attributed(req) -> bool:
    """Whether a launch request names a handoff as its origin, for this exact head."""
    return (dispatched(vars(req)) and bool(req.repo and req.pr) and bool(eph._SHA.fullmatch(req.head or ""))
            and req.request_id == pe.event_id(req.repo, req.pr, req.head, "review"))


def _proof(rec) -> tuple[dict | None, str]:
    """(item, repository, number, branch and head of a completed publication, "")
    or (None, why the record does not prove one).

    Only a DONE ending whose own final publication was verified counts, and only
    when every record the ending wrote names the same pull request and head.

    What the job said about its ITEM does not matter here. "part" once got no review
    and no message, although it says only that the item has more to do. A job that
    says nothing is treated like "part", and "completes" beside an open pull request
    like "waits-for-merge" (job_item_status.stated), so neither says anything against
    a review. The review itself never settles the item."""
    result, end = rec.get("result"), rec.get("end_publication")
    receipt, lease = rec.get("publication"), rec.get("publication_binding")
    unproved = "its record does not prove the published pull request and head"
    if (rec.get("job") != "task" or rec.get("read_only") or rec.get("no_pr")
            or not all(isinstance(row, dict) for row in (result, end, receipt, lease))):
        return None, unproved
    if result.get("verdict") != "done" or result.get("cause") != "report":
        return None, "the job did not report done itself"
    if result.get("delivered_with_residuals"):
        return None, "the job was blocked and left open points"
    if end.get("state") != "published" or end.get("final") is not True or end.get("draft"):
        return None, "its last publication is not a finished one"
    out = {key: lease.get(key) for key in ("repo", "pr", "branch", "head")}
    provider = providers.lookup(rec.get("forge") or providers.DEFAULT)
    if provider is not None and not provider.queue:
        return None, "drafts on this forge are not covered"
    if (provider is None or receipt.get("verified") is not True or rec.get("publication_receipt_error")
            or type(out["pr"]) is not int or out["pr"] < 1
            or not isinstance(out["head"], str) or not eph._SHA.fullmatch(out["head"])
            or not isinstance(out["branch"], str) or not out["branch"]
            or not isinstance(out["repo"], str) or not eph._REPO.fullmatch(out["repo"])
            or rec.get("repo") != out["repo"] or rec.get("pr") != out["pr"]
            or (end.get("pr"), end.get("head")) != (out["pr"], out["head"])
            or any(receipt.get(key) != value for key, value in out.items())
            or not isinstance(rec.get("item"), str) or not pe._ITEM.fullmatch(rec["item"])):
        return None, unproved
    return {**out, "item": rec["item"]}, ""


def binding(rec) -> dict | None:
    """Item, repository, number, branch and head of a completed publication, or None."""
    return _proof(rec)[0]


def _left_held(rec) -> bool:
    """Whether a done ending says that it published to a pull request that stays held."""
    result, end = rec.get("result"), rec.get("end_publication")
    return (isinstance(result, dict) and result.get("verdict") == "done"
            and isinstance(end, dict) and end.get("state") == "published"
            and (bool(end.get("draft_kept")) or (end.get("hold") or {}).get("set") is True))


def capture(root, rec, now) -> None:
    """Record the handoff in the same write as the result that causes it.

    A held draft that gets none says so on the record: one without a word waited
    until a person happened to look at it.
    Caller holds the ledger lock and writes `rec`. Never raises: a job must end."""
    try:
        if rec.get("job") != "task" or FIELD in rec or not enabled(root):
            return
        bound, why = _proof(rec)
        if bound:
            rec[FIELD] = {"state": PENDING, "since": now, "attempts": 0}
        elif _left_held(rec):
            rec[FIELD] = {"state": DECLINED, "reason": why, "at": now}
    except Exception as error:  # noqa: BLE001 - the result matters more than its review
        rec[FIELD] = {"state": DECLINED, "reason": f"not recorded ({type(error).__name__})", "at": now}


def open_(rec) -> bool:
    state = rec.get(FIELD)
    return isinstance(state, dict) and state.get("state") == PENDING


def line(rec, now) -> str:
    """The one `--list` line for a handoff that still waits or was declined, else ''.

    A declined one is shown for a day. Its record stays hot for longer, and a list
    that only grows is not read."""
    state = rec.get(FIELD)
    if open_(rec):
        return (f"{rec['name']:<20} review of its held draft not queued yet: "
                f"{state.get('reason', 'waits for the next drain')}; {state.get('attempts', 0)} attempt(s)")
    if (isinstance(state, dict) and state.get("state") == DECLINED
            and type(state.get("at")) in (int, float) and now - state["at"] < TTL_S):
        return f"{rec['name']:<20} its held draft gets no automatic review: {state.get('reason')}"
    return ""


def _expired(state, now) -> bool:
    return state["attempts"] >= MAX_ATTEMPTS or now - state["since"] >= TTL_S


def _working(b, name, jobs):
    """A live or queued source job on this pull request or item. It will move the head."""
    for row in jobs:
        if (row.get("name") == name or row.get("job") not in pe.HOLDING_JOBS):
            continue
        if (row.get("item") == b["item"] or b["item"] in (row.get("bound_members") or ())
                or (row.get("repo"), row.get("pr")) == (b["repo"], b["pr"])):
            return row.get("name") or row.get("id") or "?"
    return None


def due(root, now) -> list[dict]:
    """Handoffs that can be decided now. Reads only this host's hot records.

    One that waits for other work is left out, so it starts no drain of its own;
    the end of that work starts one."""
    rows = eph.records(root, only=open_)
    if not rows or not enabled(root):
        return []
    jobs = [*eph.live(root), *eph.tickets(root)]
    out = []
    for rec in rows:
        state = rec[FIELD]
        if _expired(state, now):
            out.append(rec)
        elif now >= state.get("not_before", 0):
            b = binding(rec)
            if b is None or not _working(b, rec["name"], jobs):
                out.append(rec)
    return out


def waiting(root, now) -> bool:
    try:
        return bool(due(root, now))
    except (OSError, ValueError, KeyError, TypeError, eph.Refused):
        return False


def _published(job):
    """The head that this job's own records say it published, or None."""
    end, receipt = job.get("end_publication") or {}, job.get("publication") or {}
    if end.get("state") == "published":
        return end.get("head")
    return receipt.get("head") if receipt.get("verified") is True else None


def _gate(root, b) -> str:
    """Why st's own records say that this draft does not wait for a review, or ''.

    The hold of the job that published this very head decides. Any older job on the
    pull request used to count as well, so the hold of an earlier round kept the
    review away from every later repair."""
    def same(row):
        return row.get("repo") == b["repo"] and row.get("pr") == b["pr"]

    held, kinds, undated, unread = False, set(), False, []
    for job in eph.records(root, include_archive=True, where=same, unreadable=unread):
        if not same(job) or job.get("job") != "task":
            continue
        for row in (job.get("publication"), job.get("end_publication")):
            held = held or ((row or {}).get("hold") or {}).get("set") is True
        # A job without a result still runs and is left to _working. One with a result
        # counts before its teardown too: the publishing job itself is often still ENDING
        # when another ending drains, and its own order hold was once overlooked then.
        if _published(job) == b["head"] and not (eph._is_live(job) and job.get("result") is None):
            kinds.add((job.get("hold_details") or hold_comment.DEFAULT).get("kind")
                      if job.get("hold") is True else "")
            undated = undated or type(job.get("ended_at")) not in (int, float)
    unknown = "the newest job for this head is not known: "
    if any(eph.name_fits(name, "task") for name in unread):
        return unknown + "a job record could not be read"
    if undated:
        return unknown + "a job record has no end time"
    # "" is a job without a hold of its own.
    if kinds - hold_comment.KINDS - {""}:
        return "the kind of its hold is unreadable"
    if gates := kinds & OTHER_GATES:
        if len(kinds) > 1:
            return unknown + "jobs with different holds published it"
        return f"its hold waits for something else ({gates.pop()})"
    return "" if held else "no record here says that st held this pull request"


def _explained(gh, repo, pr) -> str:
    """Why the newest hold comment on the pull request keeps a review away, or ''.

    A repair without a hold of its own adds no comment, so the order hold of the job
    that opened the draft still stands there. A lead can also write a new one."""
    # No login: on a forge with associations, an insider's comment counts anyway.
    row = hold_comment.newest(gh, f"repos/{repo}/issues/{pr}/comments", "", providers.DEFAULT)
    if row is None:
        return ""
    try:
        kind = json.loads(row["body"].splitlines()[0].removeprefix("hold-v1"))["kind"]
        known = kind in hold_comment.KINDS
    except (ValueError, KeyError, TypeError):
        known = False
    if not known:
        raise Unread("hold comment unreadable")
    return f"its newest hold comment waits for something else ({kind})" if kind in OTHER_GATES else ""


def _names(rows) -> set:
    if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("name"), str) for row in rows):
        raise Unread("labels unreadable")
    return {row["name"].casefold() for row in rows}


def _over(info, pr, head_sha) -> str:
    """Why the forge shows that this head no longer waits for a review, or ''.

    Raises Unread for a row that does not prove it either way."""
    head, base = (info.get(key) if isinstance(info, dict) else None for key in ("head", "base"))
    if (not isinstance(head, dict) or not isinstance(base, dict) or info.get("number") != pr
            or info.get("state") not in ("open", "closed") or type(info.get("draft")) is not bool
            or not isinstance(head.get("sha"), str) or not eph._SHA.fullmatch(head["sha"])):
        raise Unread("pull request state unreadable")
    if info["state"] != "open" or info.get("merged") is True:
        return "the pull request is closed or merged"
    return f"the head moved to {head['sha'][:12]}" if head["sha"] != head_sha else ""


def _marked(info) -> str:
    """Why the pull request itself says that nobody should review it now, or ''."""
    if not isinstance(info.get("title"), str):
        raise Unread("title unreadable")
    marked = _names(info.get("labels")) & NO_REVIEW or _WIP.match(info["title"])
    return "it is marked as unfinished or as needing no review" if marked else ""


def _item_says_no(item) -> str:
    """Why the work item says that nobody should review it now, or ''."""
    status, labels = getattr(item, "status", None), getattr(item, "labels", None)
    if (not isinstance(status, str) or not status or not isinstance(labels, (list, tuple))
            or not all(isinstance(label, str) for label in labels)):
        raise Unread("work item status or labels unreadable")
    if status.lower() in eph.CLOSED_STATUSES:
        return "the work item is closed"
    marks = {label.casefold() for label in labels}
    if marks & NO_REVIEW:
        return "the work item says that it needs no review now"
    if marks & HOLDS:
        return "the work item is on hold"
    return ""


def judge(info, b) -> tuple[str, str]:
    """("", "") while the forge still shows the held draft that the job published."""
    if why := _over(info, b["pr"], b["head"]):
        return SUPERSEDED, why
    head, base = info["head"], info["base"]
    if (any((side.get("repo") or {}).get("full_name") != b["repo"] for side in (head, base))
            or head.get("ref") != b["branch"] or info.get("author_association") not in eph.INSIDE):
        return DECLINED, "not proved to be an internal pull request on the published branch"
    labels = _names(info.get("labels"))
    if not info["draft"]:
        return DECLINED, "it is not a draft; the ordinary lifecycle reviews it"
    if not labels & HOLDS:
        return DECLINED, "the draft carries no hold"
    if why := _marked(info):
        return DECLINED, why
    return "", ""


def _reviewed(gh, b) -> str:
    """The verdict that the forge already shows at this exact head, or ''."""
    from .pr_preflight import pages
    # Anybody can approve a public pull request. Only an insider's verdict is one.
    reviews = [row for row in pages(gh, f"repos/{b['repo']}/pulls/{b['pr']}/reviews")
               if row.get("author_association") in eph.INSIDE]
    found = eph.review_verdicts(reviews, pages(gh, f"repos/{b['repo']}/issues/{b['pr']}/comments"))
    return next((f"{row['source']} at this head" for row in found if row["head"] == b["head"]), "")


def _held_by(root, b, eid) -> tuple[str, bool]:
    """(who already has the review of this head, whether this very handoff made it).

    Caller holds the ledger lock: the PR lifecycle, a person and a second drain all
    queue under it, so whoever comes second sees the first."""
    rows = eph.review_records(root, set(), {(b["repo"], b["pr"])})
    for row in [*rows, *eph.tickets(root)]:
        if row.get("request_id") == eid and dispatched(row):
            return row.get("name") or row["id"], True
    others = (eph.review_holders(root, b["repo"], b["pr"], b["head"])
              + eph.review_verdicts_at(root, b["repo"], b["pr"], b["head"]))
    return ", ".join(others), False


def _ended_ticket(root, eid) -> str:
    """This step's ticket that a person cancelled or the queue dropped, or ''.

    Both were already reported where they happened. A second ticket would undo the
    cancel, or repeat the refusal at every publication of the same head."""
    return next((f"its ticket {tid} was {where}" for tid, (where, row) in eph.kept_tickets(root).items()
                 if where != "queued" and row.get("request_id") == eid and dispatched(row)), "")


def _rounds(root, ev) -> int:
    """Review rounds of this pull request, when they have reached the cap, else 0."""
    target = pe.scope(ev)
    heads = pe.review_rounds(root).get(target, set())
    changes = pe.change_rounds(eph.review_history(root, {ev["item"]}, {target}), ev["item"], target)
    return max(len(heads), changes) if pe.capped(ev, heads) or changes >= pe.MAX_REVIEW_ROUNDS else 0


def _settle(root, name, since, **fields) -> None:
    with eph.lock(root):
        rec = eph.read(root, name)
        # A record somebody settled in the meantime keeps its first answer.
        if rec is not None and open_(rec) and rec[FIELD]["since"] == since:
            rec[FIELD].update(fields)
            eph.write(root, rec)


def drain(root, *, gh, item_of, enqueue, tell, hold="", now) -> list[str]:
    """Decide every due handoff. Returns one line for each.

    `item_of(id)` reads the work item, `enqueue(ev, rec)` queues the review and runs
    under the ledger lock, `tell(ev, outcome, text)` reaches the administrator and
    returns whether it did, `hold` is why the pool takes no work at all now."""
    return [_one(root, rec, gh=gh, item_of=item_of, enqueue=enqueue, tell=tell, hold=hold, now=now)
            for rec in due(root, now)]


def _one(root, rec, *, gh, item_of, enqueue, tell, hold, now) -> str:
    name, state, b = rec["name"], rec[FIELD], binding(rec)
    if b is None:
        _settle(root, name, state["since"], state=DECLINED, at=now,
                reason="the job record no longer proves its publication")
        return f"{name}: declined, its record no longer proves the publication"
    ev = dict(event_id=pe.event_id(b["repo"], b["pr"], b["head"], "review"), repo=b["repo"],
              pr=b["pr"], head=b["head"], item=b["item"], job="review", reason="new-head-unreviewed")
    label = f"review {b['repo']}#{b['pr']}@{b['head'][:12]}"

    def settle(outcome, why):
        _settle(root, name, state["since"], state=outcome, reason=why, at=now)
        return f"{outcome} {label}: {why}"

    def wait(why):
        tries = state["attempts"] + 1
        pause = min(_FIRST_WAIT_S * 2 ** (tries - 1), _LONGEST_WAIT_S)
        _settle(root, name, state["since"], attempts=tries, not_before=now + pause, reason=why)
        return f"pending {label}: {why}; asked again after {pause // 60} min"

    def stop(outcome, why):
        # Nobody else would hear of it: a draft waits silently.
        if not tell(ev, outcome, f"{label} ({b['item']}) got no automatic review: {why}. "
                    "Draft and hold are unchanged. Start a review by hand if it is still wanted."):
            return f"pending {label}: {why}; the administrator could not be told"
        return settle(outcome, why)

    if _expired(state, now):
        # A head that is proved to be gone ends quietly, as it does before the limit.
        # The notice used to ask for a review of it by hand. Anything less than that
        # proof still reaches the administrator.
        try:
            over = _over(gh(f"repos/{b['repo']}/pulls/{b['pr']}"), b["pr"], b["head"])
        except Exception:  # noqa: BLE001 - UNKNOWN is no proof
            over = ""
        if over:
            return settle(SUPERSEDED, over)
        return stop(EXPIRED, state.get("reason") or "other work held the pull request or its item")
    if hold:
        return f"pending {label}: {hold}"
    try:
        with eph.lock(root):
            holder, mine = _held_by(root, b, ev["event_id"])
        if not holder and (gone := _ended_ticket(root, ev["event_id"])):
            return settle(COVERED, gone)
        if not holder:
            if why := _gate(root, b):
                return settle(DECLINED, why)
            if rounds := _rounds(root, ev):
                return stop(CAPPED, f"{rounds} review rounds are used up")
            outcome, why = judge(gh(f"repos/{b['repo']}/pulls/{b['pr']}"), b)
            if outcome:
                return settle(outcome, why)
            if verdict := _reviewed(gh, b):
                return settle(COVERED, verdict)
            if why := _explained(gh, b["repo"], b["pr"]):
                return settle(DECLINED, why)
            if why := _item_says_no(item_of(b["item"])):
                return settle(DECLINED, why)
            with eph.lock(root):
                # Again, in the lock that also covers the write: the reads took time.
                holder, mine = _held_by(root, b, ev["event_id"])
                if not holder:
                    if other := _working(b, name, [*eph.live(root), *eph.tickets(root)]):
                        return f"pending {label}: {other} works on it"
                    enqueue(ev, rec)
                    mine = True
        if not mine:
            return settle(COVERED, f"already has a review: {holder}")
    except Exception as error:  # noqa: BLE001 - one handoff never ends the drain
        return wait(f"UNKNOWN ({type(error).__name__}: {str(error)[:160]})")
    # The lifecycle's key for the same step: it counts this round, and does not
    # offer the head again when the draft becomes ready. Not under pe.lock, which
    # an event drain holds for minutes: this appends one line, and the ledger lock
    # above already decided who reviews the head.
    pe.settle(root, ev, "admitted", now, RECRUIT["source"])
    return settle(ADMITTED, holder or "queued")


def recheck(req, gh, item_of) -> None:
    """Before a queued handoff launches: the queue can outlast every fact it rests on.

    A no-review or WIP mark set while the ticket waited was once ignored here, and
    the review started against it. A new order or window hold counts the same. A draft
    that became ready, or a hold somebody lifted, stops nothing: the lifecycle counts
    this head as asked for."""
    try:
        info = gh(f"repos/{req.repo}/pulls/{req.pr}")
        why = (_over(info, req.pr, req.head) or _marked(info) or _item_says_no(item_of(req.item))
               or _names(info.get("labels")) & HOLDS and _explained(gh, req.repo, req.pr))
    except Exception as error:  # noqa: BLE001 - UNKNOWN keeps the ticket
        raise eph.Passing(f"review of a held draft UNKNOWN ({type(error).__name__}: "
                          f"{str(error)[:120]})") from None
    if why:
        raise eph.Refused(f"{req.repo}#{req.pr}@{req.head[:12]} gets no automatic review: {why}")


def landing_held(rec, gh) -> str:
    """Why the approve of a handed-off review lands nothing, or ''.

    Nobody asked for this review, so its approve must not lift a hold that somebody
    set. Once a person has lifted both, the ordinary landing applies again."""
    if not dispatched(rec):
        return ""
    info = gh(f"repos/{rec['repo']}/pulls/{rec['pr']}")
    if type(info.get("draft")) is not bool:
        raise eph.Refused("draft state unreadable; nothing was landed")
    if info["draft"] or _names(info.get("labels")) & HOLDS:
        return ("Approved at this head. Draft and hold stay as they are: st started this review "
                "by itself, so a person lifts them.")
    return ""
