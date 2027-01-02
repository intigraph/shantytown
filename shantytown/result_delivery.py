"""Bring an ended job's recorded result to its item after the board was away.

# arming: library; the existing tend reap and two `st agent spawn` commands.

A job reports once. When the board did not answer at that moment, the result
stayed in the job ledger on one host and nothing tried again, so an item could
be closed with neither the result nor a link to it.

Every delivery here looks first. It takes over an evidence child that is there,
and creates one only when a complete read proves that there is none. A write
that was never answered can still land for a while, so its absence proves
nothing until WRITE_GRACE_S has passed since it was sent. job_evidence.waited
counts that time, so a wall clock that steps does not shorten it.

The tick delivers only jobs that carry job_evidence.request_delivery, which are
those that ended under this version. An older job is delivered by name alone.
There is no option for all of them: some were posted by hand in words that no
program can recognize.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
import time

from . import ephemeral as eph, job_evidence as evidence

WRITE_GRACE_S = 300
#: How long after its claim a write can have been sent: one read (30 s) and the write
#: command itself (60 s), with room. Only a process that died in the write leaves no
#: later time than the claim.
CLAIM_LAG_S = 120
RETRY_LIMIT = 10
RETRY_BUDGET_S = 60
#: After this the tick stops and the list keeps the job: its item may be gone.
GIVE_UP_S = 7 * 86400
#: Items in a row that could not be read, after which a list asks the board nothing more.
SILENT = 3

CHILD, COMMENT, MISSING, UNKNOWN = "child", "comment", "missing", "UNKNOWN"
POSTED, REFUSED, WAIT, WOULD = "posted", "nothing written", "wait", "dry run"
CUT = "cut off"
GOOD = (POSTED, WOULD)
PLANNED = (WAIT, CUT)
UNREAD = "the board could not be read ({})"
#: st's own closing comment quotes the start of a summary. It is not the result.
_CLOSING = re.compile(r"Written by st when task job \S+ ended \([a-z-]+\)\.\Z")
_LEAD = 80
_DISTINCT = 40


@dataclass(frozen=True)
class Seen:
    """One complete look at an item: its status, comments and evidence children."""
    status: str
    comments: tuple
    children: tuple


def observe(tracker, rec, rows=None) -> Seen:
    """Raises unless the item, all its comments and its children were read.

    `rows` keeps the item rows of one list: many ended jobs share an item."""
    from . import files
    from .job_context import complete_comments
    from .job_item_status import read_row
    from .work_item import _comment_body
    if not getattr(tracker, "_supports_closed_children", False):
        raise ValueError("this tracker cannot hold closed evidence children")
    item, title = rec["item"], evidence.title(rec)
    row = (rows or {}).get(item) or read_row(tracker, item)
    if rows is not None:
        rows[item] = row
    stored = isinstance(tracker, files.FilesTracker)
    comments = row.get("comments") or [] if stored else complete_comments(row)
    bodies = None if comments is None else [_comment_body(c) for c in comments]
    if bodies is None or None in bodies or not isinstance(row.get("status"), str):
        raise ValueError("item read incomplete")
    found = files.run_results(tracker, title) if stored else tracker.run_results(item, title)
    return Seen(row["status"], tuple(bodies), tuple(found.exact()))


@dataclass(frozen=True)
class Finding:
    answer: str
    why: str
    child: str | None = None
    linked: bool = False


def _words(text):
    return " ".join(str(text or "").split())


def _told(rec, comments):
    """(number of the comment that carries the result's text, whether all of it)."""
    result = rec["result"]
    words = _words(result.get("summary"))
    if not words:
        return None
    # Endings that st words itself read the same for every job of an item.
    own = result.get("cause") == "report" and len(words) >= _DISTINCT
    for number, body in enumerate(comments, 1):
        text = _words(body)
        if words[:_LEAD] in text and not _CLOSING.search(text) and (own or rec["name"] in text):
            return number, words in text
    return None


def judge(rec, seen) -> Finding:
    """What the item shows of this job's result. Anything odd is UNKNOWN."""
    mine = [c for c in seen.children if c["parent"] == rec["item"]]
    strays = [c["id"] for c in seen.children if c["parent"] != rec["item"]]
    receipt = rec.get("report_evidence") or {}
    # Older receipts can name a comment range, which is no item.
    known = receipt.get("item") if receipt.get("kind") == "child" else None
    if len(mine) > 1:
        return Finding(UNKNOWN, "several evidence items: " + ", ".join(c["id"] for c in mine))
    if mine:
        [child] = mine
        if child["status"] != "closed" or not child["text"]:
            return Finding(UNKNOWN, f"evidence item {child['id']} is open or empty")
        if known and known != child["id"]:
            return Finding(UNKNOWN, f"the ledger names {known}, but the evidence item is {child['id']}")
        name = re.compile(r"(?<![\w.-])" + re.escape(child["id"]) + r"(?![\w-]|\.\w)")
        linked = any(name.search(body) for body in seen.comments)
        return Finding(CHILD, f"evidence item {child['id']}" + ("" if linked else ", no comment links it"),
                       child["id"], linked)
    if strays and not rec.get("bound_haul"):       # a haul's members have children of this title
        return Finding(UNKNOWN, "evidence item under another parent: " + ", ".join(strays))
    if known:
        return Finding(UNKNOWN, f"the ledger names evidence item {known}, which was not found")
    if told := _told(rec, seen.comments):
        number, whole = told
        return Finding(COMMENT, f"{'the text' if whole else 'the start of the text'} is in comment {number}")
    return Finding(MISSING, "no evidence item and no comment")


def _refuse(name, rec):
    if rec is None:
        raise eph.Refused(f"no ephemeral job named {name}")
    if not isinstance(rec.get("result"), dict):
        raise eph.Refused(f"{name} has no recorded result")
    if eph.launch_requeued(rec["result"]):
        raise eph.Refused(f"{name} was queued again; the job that replaced it reports the result")
    if not rec.get("item"):
        raise eph.Refused(f"{name} has no work item")
    if evidence.requires_alert_evidence(rec):
        raise eph.Refused(f"{name} is an alert job; its evidence is never written a second time")


def _cause(error):
    """A tracker's own message can hold a whole command, so it is redacted and cut."""
    from .br import redact_cause
    name = evidence.failure_class(error)
    if name.startswith("TimeoutExpired"):
        return name
    return f"{name}: {redact_cause(_words(error)[:2000])[:160]}"


def settle(root, name, *, writer, comment, by_hand=False, dry_run=False,
           over=lambda: False, first=True) -> tuple[str, str]:
    """Look, then make at most the writes that are missing. Returns (state, why).

    `by_hand` is the command: it writes nothing to a closed item. The tick does,
    as the report itself does, since the job's own ending may have closed it.

    No write starts once `over()` says that the pass has used its time, except one
    write of the `first` job: a board whose look alone takes that long would
    otherwise never get a result."""
    with eph.run_lock(root, name):
        try:
            return _settle(root, name, writer, comment, by_hand, dry_run, over, first)
        finally:
            if (eph.read(root, name) or {}).get("state") in (None, eph.DONE):
                # Teardown removed this lock file; do not leave a new one behind.
                (eph.ledger_dir(root) / f".run-{name}.lock").unlink(missing_ok=True)


def _wait(state):
    """How long after its receipt the absence of a write begins to prove that it never landed."""
    return WRITE_GRACE_S + (CLAIM_LAG_S if state in ("creating", "posting") else 0)


def _settle(root, name, writer, comment, by_hand, dry_run, over, first):
    rec = eph.read(root, name)
    _refuse(name, rec)
    stored = rec.get("report_evidence")
    receipt = dict(stored or {})
    state = receipt.get("state")
    if state == "posted":
        return POSTED, "already proven on the item; nothing written"
    began = evidence.moment()       # before the look: what it did not see was absent by then
    try:
        seen = writer.look(rec)
    except Exception as error:  # noqa: BLE001 - an unread board is UNKNOWN, never "missing"
        return UNKNOWN, UNREAD.format(_cause(error))
    found = judge(rec, seen)
    if found.answer in (UNKNOWN, COMMENT):
        return REFUSED, found.why
    if not found.linked and by_hand and seen.status in eph.CLOSED_STATUSES:
        return REFUSED, f"item {rec['item']} is {seen.status}; {found.why}"
    sent = state in ("creating", "posting", "unknown")
    # Once the child is known, only the comment can still be on its way.
    passed = evidence.waited(receipt, began)
    left = _wait(state) - (passed or 0)
    if not found.linked and sent and (not found.child or receipt.get("item")) and left > 0:
        if passed is None and not dry_run:
            # An older receipt. Its age by the wall clock alone proves nothing, so
            # the whole wait starts now.
            evidence.claim(root, name, stored, dict(receipt, **began))
        return WAIT, f"an unanswered write can still land; try again in {math.ceil(left)} s"
    if dry_run:
        return WOULD, found.why + ("; would only record it" if found.linked else
                                   "; would add the link" if found.child else
                                   "; would create the evidence item and the link")
    if not found.linked and not first and over():
        return CUT, "the time of this pass is used up; the next pass goes on"
    try:
        if found.child:
            receipt = dict(receipt, state="posted" if found.linked else "created", kind="child", item=found.child)
            receipt.pop("error", None)
            evidence.claim(root, name, stored, dict(receipt))
            if found.linked:
                return POSTED, found.why + "; nothing written"
        else:
            receipt = evidence.write_child(root, name, rec, writer, was=stored)
            if over():
                return CUT, f"evidence item {receipt['item']} is there; the next pass adds its link"
        evidence.write_link(root, name, rec, receipt, lambda body: comment(rec["item"], body))
    except eph.Refused:
        raise
    except Exception as error:  # noqa: BLE001 - the receipt says what may have landed
        return UNKNOWN, f"delivery stopped ({_cause(error)}); the receipt is {_state(root, name)}"
    return POSTED, f"evidence item {receipt['item']} and its link are on item {rec['item']}"


def _state(root, name):
    return ((eph.read(root, name) or {}).get("report_evidence") or {}).get("state")


# --- the tick -----------------------------------------------------------------

def _due(rec, now):
    if not evidence.delivery_pending(rec):
        return False
    receipt = rec.get("report_evidence") or {}
    state = receipt.get("state")
    # A new ending still runs in its own process; an unsent write belongs to nobody,
    # and neither does the child of a job that an earlier pass had to cut off.
    if state == "not-written" or state == "created" and rec["evidence_delivery"].get("attempts"):
        return True
    passed = evidence.waited(receipt if state else rec["evidence_delivery"], now)
    # Without both clocks it is an older receipt: the look starts its wait.
    return passed is None or passed >= _wait(state)


def _note(root, name, **values):
    with eph.lock(root):
        rec = eph.read(root, name)
        rec["evidence_delivery"] = dict(rec["evidence_delivery"], **values)
        eph.write(root, rec)


def _unproven(rec, why):
    return f"{rec['name']}: result not proven on item {rec['item']}: {why}"


def retry(root, writer, comment_of, *, clock=time.monotonic) -> tuple[list[str], list[str]]:
    """Try the results that are still due, the longest waiting first.

    Returns (planned, problems). A result that could not be proven is a problem, and
    the pass then ends with "cannot tell". A wait, or a pass that used up its time, is
    planned: it is named, but a slow board made every pass end as if its cleanup had
    failed."""
    now, moment = time.time(), evidence.moment()
    rows, planned, problems = [], [], []
    for rec in eph.records(root):
        if _due(rec, moment):
            rows.append(rec)
        elif evidence.delivery_pending(rec) and (rec.get("report_evidence") or {}).get("state") == "unknown":
            # Only this state is surely unanswered; a claim can belong to a running report.
            planned.append(_unproven(rec, "an unanswered write can still land; a later pass looks again"))
    rows.sort(key=lambda rec: rec["evidence_delivery"].get("attempted_at") or 0)
    begun, tried = clock(), 0
    for number, rec in enumerate(rows[:RETRY_LIMIT]):
        used = clock() - begun
        if number and used + used / number > RETRY_BUDGET_S:
            break       # a job like those before it would not fit
        name, tried = rec["name"], number + 1
        # Before the try: one that kills the pass must not be first again next time.
        _note(root, name, attempted_at=time.time(), attempts=rec["evidence_delivery"].get("attempts", 0) + 1)
        try:
            state, why = settle(root, name, writer=writer, comment=comment_of(name),
                                over=lambda: clock() - begun >= RETRY_BUDGET_S, first=number == 0)
        except Exception as error:  # noqa: BLE001 - one job must not stop the others
            state, why = UNKNOWN, _cause(error)
        if state == CUT:       # it keeps its place, so a later pass takes it first
            _note(root, name, attempted_at=rec["evidence_delivery"].get("attempted_at"))
        elif state == REFUSED or state not in (POSTED, WAIT) and now - (rec.get("ended_at") or now) > GIVE_UP_S:
            _note(root, name, state="left", reason=why)
            why += "; left to a person, see `st agent spawn --undelivered-results`"
        if state != POSTED:
            (planned if state in PLANNED else problems).append(_unproven(rec, why))
    if left := len(rows) - tried:
        planned.append(f"results not tried in this pass: {left}; the next pass goes on")
    return planned, problems


# --- the old cases --------------------------------------------------------------

def listing(root, look):
    """One row per ended job whose receipt is not `posted`; reads only.

    A generator: each row needs board reads, and a caller shows it at once."""
    unreadable, rows, failed, silent = [], {}, {}, 0
    ended = [rec for rec in eph.records(root, include_archive=True, unreadable=unreadable)
             if isinstance(rec.get("result"), dict) and not eph.launch_requeued(rec["result"])
             and (rec.get("report_evidence") or {}).get("state") != "posted"]
    ended.sort(key=lambda rec: rec["result"].get("at") or 0)
    for rec in ended:
        row = dict(job=rec["name"], item=rec.get("item"), item_state=UNKNOWN,
                   verdict=rec["result"].get("verdict"), answer=UNKNOWN)
        if not rec.get("item"):
            yield dict(row, why="the job has no work item")
            continue
        if rec["item"] in failed or silent >= SILENT:
            yield dict(row, why=failed.get(rec["item"],
                                           "not read; the board did not answer the reads before this one"))
            continue
        try:
            seen = look(rec, rows)
            found = judge(rec, seen)
        except Exception as error:  # noqa: BLE001 - UNKNOWN is never "missing"
            silent += 1
            failed[rec["item"]] = UNREAD.format(_cause(error))
            yield dict(row, why=failed[rec["item"]])
            continue
        silent = 0
        yield dict(row, item_state="closed" if seen.status in eph.CLOSED_STATUSES else "open",
                   answer=found.answer, why=found.why)
    for name in sorted(unreadable):
        yield dict(job=name, item=None, item_state=UNKNOWN, verdict=None, answer=UNKNOWN,
                   why="its ledger record could not be read")


def line(row) -> str:
    return (f"{row['job']:<22} {row['item'] or '-'} ({row['item_state']}) "
            f"{row['verdict'] or UNKNOWN}: {row['answer']}: {row['why']}")
