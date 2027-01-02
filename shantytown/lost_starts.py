"""Starts that ended before an agent worked, and that nothing replaced.

# arming: library; the tend reap and metrics, `st agent spawn --list` and the Stop hooks.

A queued job for a top-priority item was refused at its launch. st sent the requester
one message and kept one line in `--list` for a day; both were missed, and the item
stood still for hours. A refusal is an event, but a lost start is a STATE: it lasts
until the work starts again, or somebody closes or parks the item. So it is derived
here from st's own files each time it is asked for, and shown until it is over.

The tend sweep saves its open listing in board.json. Only lost candidates missing
from a fresh listing need an exact tracker read. Absence alone cannot prove closure.
Dropped tickets are kept, so that list only grows: unbounded, each evaluation read every
old item again, also in the Stop hooks. So only a caller that passes `reads` reads the
tracker, a limited number at a time, and everybody else uses what it saved.

A lost REVIEW is different: merging the pull request closes the item, and that is how a
queued review came to be dropped with nobody told that the change went in unread. So a
closed item settles a lost task but never a lost review. A verdict does, in st's own
records or on the pull request itself (`lost_review_evidence`).

A start is LOST when its item was read and is open, or when its item closed without the
review. With no usable answer about the item nobody can say that. It was counted as lost
all the same, and a tracker that did not answer made old, finished work an urgent alert.
So each start is in exactly one list: `lost`, or `unreadable` with the reason.

Only what st recorded can be found. A spawn refused at the prompt of whoever typed it
leaves no ticket and no job, and that caller has the refusal in hand.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import ephemeral as eph, lost_review_evidence as evidence
from .job_evidence import NEVER_RAN

#: The class of a review that never ran although its item is closed.
UNREVIEWED = "merged-without-review"
#: Metric label values: a small fixed set, never text from a refusal.
CLASSES = ("approved-head", "done-head", "red-base", "limit", "crash", "expired", "other",
           UNREVIEWED)
PRIORITIES = ("0", "1", "2", "3", "4", "unknown")
#: Why nothing usable is known about the item of a start, and the words for a person.
READ_FAILED, NOT_REACHED, BOARD_OLD = "read-failed", "not-reached", "board-old"
UNREAD = {READ_FAILED: "the last read failed",
          NOT_REACHED: "the board copy does not show it and no pass has read it yet",
          BOARD_OLD: "the board copy is missing or too old and no pass has read it yet"}
#: Job endings that mean the agent never got to work or its process went away.
_CRASHED = ("launch failed", "launch stalled", "died")
#: Endings that hand the work on: the ticket or the replacing job carries it.
_HANDED_ON = ("launch requeued", "retried")
#: A job that ended this recently still counts as work on a priority item.
QUIET_AFTER_JOB_S = 4 * 3600
#: Past this age the board copy no longer proves that priority work is silent.
BOARD_STALE_S = 3600
# A missed reopening must never silence a ticket indefinitely.
CLOSURE_TTL_S = 6 * 3600
#: How long before that a pass with reads renews a closure. Only the reap reads, and the
#: metrics are pushed later in the same pass: a closure that ran out in between turned
#: finished work into an urgent lost start until the next pass. Three passes of 5 minutes.
CLOSURE_RENEW_S = 15 * 60
#: Exact item reads of one run, and the seconds all of them may take together.
ITEM_READS_PER_PASS = 20
ITEM_READS_SECONDS = 10.0
#: Lost starts one stop notice names; its first line counts them all.
NOTICE_NEWEST = 5
#: How long a shown notice excuses the stop that answers it.
ANSWER_S = 1800
#: What a holder writes at the start of a comment line to end a lost start. A crew
#: signature, a name and a time, may stand before it. The reason needs a word in it.
_SOLVED = re.compile(
    r"(?:[A-Za-z][\w-]*,? (?=\d)(?:\d{4}-\d\d-\d\d)?[T ]?(?:\d\d:\d\d(?::\d\d)?)? ?(?:Z|UTC)?[.:,] +)?"
    r"(parked|done by hand)[ \t]*:[ \t]*(.*\w.*)", re.IGNORECASE)
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_BOARD_KEYS = ("status", "priority", "labels", "defer_until", "issue_type", "title",
               "parent", "dependency_count", "open_blockers", "blocked_by")


def ended_with_outcome(rec: dict) -> bool:
    """An ended job that worked: neither a start that never ran nor one handed on."""
    result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
    return not rec.get("startup_incident") and result.get("cause") not in (
        *NEVER_RAN, *_CRASHED, *_HANDED_ON)


def directory(root) -> Path:
    return eph.ledger_dir(root) / "lost-starts"


def _write(root, path: Path, data) -> None:
    from .files import write_json_atomic
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, data)


def _number(value) -> float | None:
    return float(value) if type(value) in (int, float) else None


# --- why a start ended --------------------------------------------------------

def classify(reason: str, *, crashed: bool = False) -> str:
    """The class of st's own wording. Wording not listed here is `other`, never a guess."""
    text = (reason or "").lower()
    if crashed or "launch crashed" in text or "claimer died" in text:
        return "crash"
    if "queue age limit" in text or text.startswith("expired") or "deadline expired" in text:
        return "expired"
    if "has an approved head" in text:
        return "approved-head"
    if "reported done" in text or "already merged" in text or "refused: merged " in text:
        return "done-head"
    if re.search(r"\bis red at\b", text):
        return "red-base"
    if any(word in text for word in (
            "governor", "tier is engaged", "at its cap", "merge lane", "admission busy",
            "host ", "disk ", "weekly limit", "usage limit")):
        return "limit"
    return "other"


def _start_command(row: dict) -> str:
    """The one command that starts this ticket's work again.

    It carries what the queue drain carries, except the harness, which is chosen by
    today's room, and root access, which nobody should grant by copying a line."""
    parts = ["st", "agent", "spawn", "--ephemeral", "--job", str(row.get("job")),
             "--item", str(row.get("item"))]
    for flag, key in (("--repo", "repo"), ("--pr", "pr"), ("--checkout", "checkout"),
                      ("--ref" if row.get("job") == "apply" else "--head", "head"),
                      ("--limit", "limit"), ("--tags", "tags"), ("--track", "track"),
                      ("--max-context-k", "max_context_k"), ("--memory-max", "memory_max"),
                      ("--memory-swap-max", "memory_swap_max"), ("--despite-live", "despite_live"),
                      ("--despite-blocker", "despite_blocker")):
        if row.get(key) is not None:
            parts += [flag, str(row[key])]
    parts += [flag for flag, key in (("--no-pr", "no_pr"), ("--hold", "hold"),
                                     ("--read-only", "read_only")) if row.get(key)]
    return shlex.join(parts)


def _override(reason: str) -> str:
    """The flag the refusal itself names. Without it the same refusal comes back.

    Not for a limit: it lifts by itself, and the command must not teach anyone to
    push work past the usage governor."""
    if classify(reason) == "limit":
        return ""
    if found := re.search(r"--after-report (eph-[\w-]+)", reason):
        return f" --after-report {found[1]}"
    if found := re.search(r"(--despite-[a-z-]+) REASON", reason):
        return f" {found[1]} 'WHY'"
    return ""


def _review(rec: dict) -> dict:
    """What a lost start must remember to be known as a lost review later."""
    if rec.get("job") != "review":
        return {}
    return {"pull": f"{rec['repo']}#{rec['pr']}" if rec.get("repo") and rec.get("pr") else None,
            "head": rec.get("head"), "forge": rec.get("forge") or "github"}


def _place(rec: dict) -> tuple:
    """The forge and pull request of a review. The same name on two forges is two."""
    found = _review(rec)
    return found.get("forge"), found.get("pull")


def _about(rec: dict) -> set:
    """The names a review is found by: its pull request, and its item for a lost review
    whose pull request is not known."""
    return {_review(rec).get("pull"), rec.get("item")} - {None}


def _from_ticket(ticket: dict, path: Path) -> dict:
    at = _number(ticket.get("dropped_at"))
    if at is None or not ticket.get("item"):
        raise ValueError("dropped ticket without its time or item")
    reason = str(ticket.get("reason") or "")
    start = _start_command(ticket)
    if (override := _override(reason)) and override.split()[0] not in start.split():
        start += override
    if ticket.get("task_brief"):
        start += "" if ticket.get("read_only") else " --no-read-only"
        start += f' --summary "$(jq -r .task_brief {shlex.quote(str(path))})"'
    return {"item": str(ticket["item"]), "at": at, "job": ticket.get("job"),
            "startup_incident": ticket.get("startup_incident", False),
            "class": classify(reason, crashed=bool(ticket.get("lost"))), "reason": reason,
            "requester": ticket.get("requester"), "priority": ticket.get("priority"),
            "priority_at": (_number(ticket.get("item_priority_at"))
                            or _number(ticket.get("enqueued_at")) or 0.0),
            "source": ticket.get("id"), "start": start, **_review(ticket)}


def _from_job(rec: dict, at: float) -> dict:
    result = rec["result"]
    reason = str(result.get("summary") or result.get("cause") or "").split("\n", 1)[0]
    again = int(rec.get("attempt") or 1) < eph.MAX_ATTEMPTS
    return {"item": str(rec["item"]), "at": at, "job": rec.get("job"),
            "startup_incident": rec.get("startup_incident", False),
            "class": classify(reason, crashed=result.get("cause") in (*_CRASHED, "launcher died", "timeout")),
            "reason": reason, "requester": rec.get("spawned_by"), "priority": None,
            "source": rec["name"], "start": (f"st agent spawn --retry {rec['name']}" if again
                                             else _start_command(rec) + _override(reason)),
            **_review(rec)}


def _from_grant(found: dict) -> dict:
    """A launch that left only its grant. The grant does not hold the request, so there
    is no command to copy, and the line says that instead of guessing one."""
    kind = next((k for k in ("task", "review", "triage", "merge", "apply")
                 if eph.is_job_name(found["name"], k)), None)
    return {"item": found["item"], "at": found["at"], "job": kind, "class": "crash",
            "grant_only": True,
            "reason": f"{found['name']} left only a grant, no job record or ticket",
            "requester": None, "priority": None, "source": found["name"],
            "start": "UNKNOWN, the request was not kept; spawn the job again by hand",
            **_review({"job": kind})}


# --- the item facts, copied from a read st makes anyway ------------------------

@contextmanager
def _item_cache_lock(root):
    """Serialize local updates only. Tracker calls can take the whole read budget."""
    with eph._lock_file(root, ".lost-start-items.lock") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _resolve_blockers(root, items, now, tracker):
    from .item_status import ITEM_STATUSES

    read = getattr(tracker, "board_dependencies", None)
    if read is None:
        return
    _, unread = _silent(root, items, set(), now, [])
    ids = [r["item"] for r in unread if eph._ITEM.fullmatch(r["item"])][:125]
    if not ids:
        return
    try:
        details = read(ids)
    except Exception:  # A failed detail read must not cost the complete listing.
        return
    if not isinstance(details, list):
        return
    seen = set()
    for row in details:
        if not isinstance(row, dict) or (item := row.get("id")) not in ids:
            continue
        facts = items[item]
        if item in seen:
            facts.pop("has_open_blocker", None)
            continue
        seen.add(item)
        deps = row.get("dependencies")
        if (row.get("status") != "open" or not isinstance(deps, list)
                or row.get("dependency_count") != len(deps)
                or facts.get("dependency_count") != len(deps)):
            continue
        if any(not isinstance(d, dict) or not d.get("dependency_type")
               or (d["dependency_type"] == "blocks" and
                   (d.get("status") not in ITEM_STATUSES or not d.get("id")
                    or str(d["id"]).startswith("external:"))) for d in deps):
            continue
        # Keep this evidence separate from the fields used for job admission.
        facts["has_open_blocker"] = any(
            d["dependency_type"] == "blocks" and d["status"] != "closed" for d in deps)


def save_board(root, rows, *, now=None, tracker=None) -> None:
    """Keep the open listing a tend sweep just read. Only a COMPLETE listing may be
    passed so the silent priority count covers the whole board."""
    items = {str(row["id"]): {key: row[key] for key in _BOARD_KEYS if row.get(key) is not None}
             for row in rows if isinstance(row, dict) and row.get("id")}
    at = time.time() if now is None else now
    _resolve_blockers(root, items, at, tracker)
    # A listing can disappear before the next evaluation. Forget superseded
    # closures when we see the reopening, even if no exact reads are due.
    path = directory(root) / "item-reads.json"
    with _item_cache_lock(root):
        # Concurrent tend sweeps can finish in reverse order. A late copy
        # would regress the fallback priority used by a new spawn.
        previous, _ = _board(root, [])
        if previous is not None and at < previous:
            return
        seen = turns(path, [])
        reopened = {item for item, was in seen.items()
                    if item in items and at >= was["at"]
                    and was["facts"].get("status") in eph.CLOSED_STATUSES
                    and items[item].get("status") not in eph.CLOSED_STATUSES}
        if reopened:
            save_turns(root, path, seen, seen.keys() - reopened)
        _write(root, directory(root) / "board.json", {"at": at, "items": items})


def _board(root, unknown: list) -> tuple[float | None, dict]:
    try:
        data = json.loads((directory(root) / "board.json").read_text())
        at, items = _number(data["at"]), data["items"]
        if at is None or not isinstance(items, dict) or not all(
                isinstance(row, dict) for row in items.values()):
            raise ValueError("malformed board copy")
        return at, items
    except FileNotFoundError:
        return None, {}
    except (OSError, ValueError, KeyError, TypeError):
        unknown.append("board copy")
        return None, {}


def deferred(row: dict, now: float) -> bool:
    """Whether the item is put off to a later date, or without one."""
    if row.get("status") == "deferred":
        return True
    until = row.get("defer_until")
    if isinstance(until, str) and until:
        try:
            when = datetime.fromisoformat(until.replace("Z", "+00:00"))
        except ValueError:
            return False      # a date nobody can read parks nothing
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return when.timestamp() > now
    return False


def _parked(row: dict, now: float) -> bool:
    """The item itself says that no job should start on it now."""
    from .recruit import State, skip_reason
    return deferred(row, now) or skip_reason(dict(row, assignee=None), State()) in (
        "held", "blocked", "parked", "decision-needed")


# --- the exact reads, a limited number at a time ---------------------------------

def turns(path: Path, unknown: list) -> dict[str, dict]:
    """name -> {"at": when it was last read, "facts": what that found}. Kept on disk, because a turn
    counted in memory starts at the front of the list again after every restart.
    "tried" is there when a later read failed and the facts of "at" still hold. After a
    failed read that left no facts, "priority" is the last one read, at "priority_at"."""
    try:
        rows = json.loads(path.read_text())
        if not all(_number(row["at"]) is not None and isinstance(row["facts"], dict)
                   and _number(row.get("tried", row["at"])) is not None
                   and _number(row.get("priority_at", row["at"])) is not None
                   for row in rows.values()):
            raise ValueError("malformed")
        return rows
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        unknown.append(path.stem)
        return {}


def longest_ago(names, seen: dict) -> list:
    """The names in the order to read them. A fixed order gave the first ones every read
    of every pass, and the rest were never read at all."""
    def turn(name):
        was = seen.get(name, {"at": 0.0})
        return was.get("tried", was["at"])
    return sorted(names, key=turn)


def save_turns(root, path: Path, seen: dict, keep) -> None:
    """Keep only names that still matter. Two runs at once can lose each other's turn;
    that costs one more read and nothing else."""
    if eph.ledger_dir(root).is_dir():
        _write(root, path, {name: row for name, row in seen.items() if name in keep})


def _read_priority(was: dict | None) -> tuple[float, object]:
    """(when, the priority) a read last found. A failed read keeps it: the item of an
    urgent start must not look like one without a priority because nobody can read it."""
    if not was:
        return 0.0, None
    return (was.get("priority_at", was["at"]),
            was["facts"].get("priority", was.get("priority")))


def _merge_item_reads(root, path, before, answers, now, unknown, renewing=frozenset()):
    """A concurrent listing may have cleared a closure while another item was read.

    `renewing` names the closures read before they expire. A failed read of one leaves it
    as it was, with its old time: it must neither end the closure early nor extend it.
    The same holds for an open answer, which is used for an hour. One failed read would
    otherwise turn a start known to be lost into one that cannot be judged."""
    with _item_cache_lock(root):
        current = turns(path, unknown)
        listed_at, listing = _board(root, unknown)
        for item, facts in answers.items():
            previous = current.get(item)
            if previous and previous["at"] > now:
                continue
            if not facts and previous:
                status = previous["facts"].get("status")
                if item in renewing if status in eph.CLOSED_STATUSES else status:
                    current[item] = dict(previous, tried=now)
                    continue
                at, priority = _read_priority(previous)
                current[item] = {"at": now, "facts": {}, "priority": priority, "priority_at": at}
                continue
            if facts.get("status") in eph.CLOSED_STATUSES:
                if previous is None and item in before:
                    continue  # A listing removed this closure during the read.
                if (listed_at is not None and listed_at >= now and item in listing
                        and listing[item].get("status") not in eph.CLOSED_STATUSES):
                    continue
            current[item] = {"at": now, "facts": facts}
        _write(root, path, current)
        return current


def _read_items(root, items: list) -> dict[str, dict]:
    """item -> its facts now, or {} when its read failed or did not end in time.

    An item without an answer here was not reached. One read can start several child
    processes, each with the tracker's own timeout, so the limit is kept by a thread
    that is left behind, not by adding timeouts up."""
    from contextvars import copy_context
    from threading import Thread
    from types import SimpleNamespace
    from . import cli, work_item
    from .item_status import KNOWN_STATUSES
    deadline = time.monotonic() + ITEM_READS_SECONDS
    answers: dict[str, dict] = {}

    def read():
        try:
            tracker = cli._raw_tracker(SimpleNamespace(root=Path(root)))
        except (Exception, SystemExit):  # backend selection can refuse with SystemExit
            answers.update((item, {}) for item in items)      # a failed read of each
            return
        for item in items:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            answers[item] = {}           # it had its turn, also when it never answers
            try:
                if hasattr(tracker, "timeout"):
                    tracker.timeout = min(tracker.timeout, left)
                found = work_item.exact(tracker, item)
                if found.status not in KNOWN_STATUSES:
                    raise ValueError("unreadable item status")
                answers[item] = {k: getattr(found, k) for k in _BOARD_KEYS
                                 if getattr(found, k, None) is not None}
            except (Exception, SystemExit):
                pass
    worker = Thread(target=copy_context().run, args=(read,), daemon=True)
    worker.start()
    worker.join(ITEM_READS_SECONDS)
    return answers.copy()


# --- a holder says it is settled ------------------------------------------------

def _settling_line(body: str) -> re.Match | None:
    """The first line that settles. A line in a code block or a quote is somebody showing
    the words, not saying them; an indented line can be either, so it does not count."""
    fence = ""
    for text in body.splitlines():
        mark = _FENCE.fullmatch(text)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = ""
        elif mark and not (mark[1][0] == "`" and "`" in mark[2]):    # that is inline code
            fence = mark[1]
        elif found := _SOLVED.fullmatch(text):
            return found
    return None


def note_comment(root, item: str, body: str, *, actor: str | None, now=None) -> bool:
    """A holder's `PARKED: why` or `DONE BY HAND: why` line ends the lost start.

    Called by st's own comment verb after the comment is on the item, so the reason is
    there to read and st needs no tracker read to learn of it. A job cannot say this:
    its text is a report, and a report that quotes the line must settle nothing."""
    found = _settling_line(body or "")
    if (not found or not eph._ITEM.fullmatch(item) or eph.is_ephemeral_name(actor)
            or not eph.ledger_dir(root).is_dir()):
        return False
    _write(root, directory(root) / "solved" / f"{item}.json",
           {"at": time.time() if now is None else now, "by": actor or "operator",
            "how": found[1].lower(), "why": found[2].strip()[:300]})
    return True


def _solved_at(root, item: str, unknown: list) -> float:
    if not eph._ITEM.fullmatch(item):
        return 0.0
    try:
        data = json.loads((directory(root) / "solved" / f"{item}.json").read_text())
        return float(data["at"])
    except FileNotFoundError:
        return 0.0
    except (OSError, ValueError, KeyError, TypeError):
        unknown.append(f"settled note of {item}")
        return 0.0


# --- the evaluation --------------------------------------------------------------

def _items(row: dict) -> set:
    return {str(i) for i in (row.get("item"), *(row.get("bound_members") or ())) if i}


def _previous(root, unknown: list) -> list[dict]:
    """Failed job starts found earlier. Their records are archived after a day, and the
    archive index does not say why a job ended, so they are carried from pass to pass."""
    try:
        rows = json.loads((directory(root) / "latest.json").read_text())["carried"]
        if not all(isinstance(r, dict) and isinstance(r["item"], str)
                   and _number(r["at"]) is not None for r in rows):
            raise ValueError("malformed")
        return rows
    except FileNotFoundError:
        return []
    except (OSError, ValueError, KeyError, TypeError):
        unknown.append("last evaluation")
        return []


def evaluate(root, *, now=None, extras: dict | None = None, reads: int = 0) -> dict:
    """Every lost start, every start that cannot be judged and every silent priority item.

    `reads`: how many items no fresh listing shows may be read from the tracker now. At 0,
    the default, their state is the one saved by the last run that was allowed to read.

    The queue is read before the ledger: a launch moves its ticket into the ledger in
    one locked step, so work in flight is seen in at least one of the two.

    `extras`, when given, receives what the stranded-ticket judge needs and the saved
    evaluation does not keep: `ended` (item -> newest end of a job that worked, on any
    host), `waited` (starts refused because a job already held the item, which nobody
    replaced and whose holder ended without an outcome) and `starts_unread` (hosts
    whose later starts are UNKNOWN)."""
    from .ephemeral_archive import archived_records
    from .investigate_alert import alert_ticket
    from .item_status import KNOWN_STATUSES
    now = time.time() if now is None else now
    unknown: list[str] = []
    kept = list(eph.kept_tickets(root, unreadable=unknown).values())
    held = {i for where, ticket in kept if where == "queued" for i in _items(ticket)}
    reviewing: set[str] = set()             # pull requests a review waits for or works on
    named: set[tuple] = set()               # forge and pull request of every review
    unreadable: list[str] = []
    jobs = eph.records(root, unreadable=unreadable)
    unknown += unreadable

    failed: dict[str, dict] = {}
    waited: dict[str, dict] = {}            # item -> newest start refused for a holder
    reviews: dict[str, dict] = {}           # pull request, or item -> newest lost review
    def failure(row):
        # Only legacy records lack the incident decision made at admission.
        if not row.get("startup_incident") and re.search("already has a (task job|review)", row["reason"]):
            # Refused because the work was running: nothing was lost while it runs. If
            # that holder then ended without an outcome, the item stood still anyway.
            if not row.get("closed") and row["at"] > waited.get(row["item"], {"at": -1})["at"]:
                waited[row["item"]] = dict(row, **{"class": "live-elsewhere"})
            return
        if row["job"] == "review" and row["at"] > reviews.get(_key(row), {"at": -1})["at"]:
            reviews[_key(row)] = row
        if row.get("closed"):
            return                       # the item is over; only its review is not
        if row["item"] not in failed or row["at"] > failed[row["item"]]["at"]:
            failed[row["item"]] = row
    settled: dict[str, float] = {}          # item -> when somebody last decided about it
    for where, ticket in kept:
        if where == "queued" and ticket.get("job") == "review":
            reviewing.update(_about(ticket))
            named.add(_place(ticket))
        if where == "cancelled":                              # taken out on purpose
            at = _number(ticket.get("cancelled_at"))
            for item in _items(ticket) if at is not None else ():
                settled[item] = max(settled.get(item, 0), at)
        if where != "dropped":
            continue
        try:
            # An alert is replayed by its own episode, and its item is a standing owner.
            if alert_ticket(ticket):
                continue
            row = _from_ticket(ticket, eph.queue_dir(root) / "dropped" / f"{ticket['id']}.json")
        except (ValueError, TypeError):
            unknown.append(str(ticket["id"]))
            continue
        if re.match(r"item \S+ is closed", row["reason"]):
            settled[row["item"]] = max(settled.get(row["item"], 0), row["at"])
            row["closed"] = True
        failure(row)

    ran: dict[str, tuple[float, float]] = {}                  # item -> last start, last end
    verdicts: dict[str, list] = {}      # pull request, or item -> (reviewed head, start)
    from_jobs = []
    def verdict(rec):
        result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        if (rec.get("job") == "review" and result.get("cause") == "report"
                and result.get("verdict") in ("approve", "request-changes")):
            named.add(_place(rec))
            for key in _about(rec):
                verdicts.setdefault(key, []).append(
                    (_read_head(rec), _number(rec.get("spawned_at")) or 0.0))
    def job(rec):
        result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        cause = result.get("cause")
        if rec.get("state") != eph.DONE:
            held.update(_items(rec))
            if rec.get("job") == "review":
                reviewing.update(_about(rec))
                named.add(_place(rec))
        elif rec.get("startup_incident") or cause in (*NEVER_RAN, *_CRASHED):
            at = _number(rec.get("ended_at")) or _number(rec.get("spawned_at"))
            if at is None or not rec.get("item"):
                unknown.append(str(rec.get("name")))
            elif not alert_ticket(rec):
                from_jobs.append(_from_job(rec, at))
                failure(from_jobs[-1])
        elif cause not in _HANDED_ON:
            for item in _items(rec):
                began = _number(rec.get("spawned_at")) or 0.0
                ended = _number(rec.get("ended_at")) or began
                was = ran.get(item, (0.0, 0.0))
                ran[item] = (max(was[0], began), max(was[1], ended))
    for rec in jobs:
        job(rec)
        verdict(rec)
    for found in eph.lost_launches(root, now, jobs=jobs):
        if isinstance(found["item"], str) and found["item"]:
            from_jobs.append(_from_grant(found))
            failure(from_jobs[-1])
        else:
            unknown.append(found["name"])
    seen = {row["source"]: row for row in from_jobs}
    for row in _previous(root, unknown):
        if row["source"] not in seen:
            from_jobs.append(row)
            failure(row)
        elif seen[row["source"]]["priority"] is None:
            seen[row["source"]]["priority"] = row["priority"]     # its item may be closed now
    remote, reports, unread_hosts = _peers(root, now)
    for _host, row in remote:
        held.update({row["item"], *(row.get("members") or ())})
    for _host, row in reports:
        was = ran.get(row["item"], (0.0, 0.0))
        ran[row["item"]] = (max(was[0], row["ended_at"]), max(was[1], row["ended_at"]))
    # Archived jobs can only matter as a LATER run of an item that has a failed start,
    # or as the verdict on a pull request whose review was lost.
    first = {item: row["at"] for item, row in failed.items()}
    for item, row in waited.items():
        first[item] = min(first.get(item, row["at"]), row["at"])
    def later(rec):
        return rec.get("item") in first and (rec.get("spawned_at") or 0) > first[rec["item"]]
    evidence_path = directory(root) / "review-reads.json"
    known = evidence_was = turns(evidence_path, unknown)
    def reviewed(rec):
        if rec.get("job") != "review":
            return False
        if not reviews.keys().isdisjoint(_about(rec)):
            return True
        # A repository can have been renamed between the two reviews. Its identity is not
        # known at first: name it here, the pass that may read asks, the next one matches.
        forge, pull = _place(rec)
        numbered = [row["pull"] for row in reviews.values() if pull and row.get("pull")
                    and row.get("forge") == forge
                    and row["pull"].rpartition("#")[2] == pull.rpartition("#")[2]]
        if numbered:
            named.add((forge, pull))
        return any(evidence.same_pull(known, forge, pull, one) for one in numbered)
    for rec in archived_records(root, lambda r: later(r) or reviewed(r)):
        for row in reviews.values():
            if row["source"] == rec.get("name") and "forge" not in row:
                row["forge"] = _place(rec)[0]        # carried by an st that did not keep it
        if later(rec):
            job(rec)
        verdict(rec)

    # Any start on another host, whatever its kind or ending, is a later start there.
    starts, starts_unread, since = _peer_starts(root, now)
    # Local failures outlive the rolling peer census. Keep positive evidence
    # only for those items, so a newer failure can still outrun the replacement.
    path = directory(root) / "peer-starts.json"
    remembered = turns(path, unknown)
    latest = {item: row for item, row in remembered.items()
              if item in first and row["at"] > first[item]}
    done_at = {item: ended for item, (_began, ended) in ran.items()}
    for _host, row in starts:
        item = row["item"]
        if item in first and row["started_at"] > latest.get(item, {"at": first[item]})["at"]:
            latest[item] = {"at": row["started_at"], "facts": {}}
        if row.get("done_at") is not None:
            done_at[item] = max(done_at.get(item, 0.0), row["done_at"])
    if latest != remembered:
        save_turns(root, path, latest, first)
    for item, row in latest.items():
        began, ended = ran.get(item, (0.0, 0.0))
        ran[item] = (max(began, row["at"]), ended)
    board_at, board = _board(root, unknown)
    fresh = board_at is not None and now - board_at <= BOARD_STALE_S
    # A row without a readable status says nothing about the item, so it needs a read.
    listed = {item for item, facts in board.items()
              if fresh and facts.get("status") in KNOWN_STATUSES}

    seen_path = directory(root) / "item-reads.json"
    seen = turns(seen_path, unknown)

    def over(row):
        """Only a recent closure observed since this start can save a read."""
        was = seen.get(row["item"])
        return bool(was and was["facts"].get("status") in eph.CLOSED_STATUSES
                    and was["at"] >= row["at"] and 0 <= now - was["at"] < CLOSURE_TTL_S
                    and not (row["item"] in listed and board_at > was["at"]))

    def facts_for(row):
        """What st knows of the item, {} when that is nothing recent."""
        item, was = row["item"], seen.get(row["item"])
        if over(row):
            facts = was["facts"]
        elif item in listed:
            facts = board[item]
        elif (was and was["facts"].get("status") and now - was["at"] <= BOARD_STALE_S
              and was["facts"]["status"] not in eph.CLOSED_STATUSES):
            facts = was["facts"]
        else:
            facts = {}
        row["priority"] = facts.get("priority", row["priority"])
        return facts

    def is_closed(row):
        return facts_for(row).get("status") in eph.CLOSED_STATUSES

    def read_failed(item):
        was = seen.get(item)
        return bool(was and (not was["facts"] or "tried" in was)
                    and now - was.get("tried", was["at"]) <= BOARD_STALE_S)

    def candidate(row):
        facts = facts_for(row)
        if is_closed(row) or (facts and _parked(facts, now)):
            return None
        if facts:
            return dict(row, state="open")
        return dict(row, state="unknown", unread=(
            READ_FAILED if read_failed(row["item"]) else NOT_REACHED if fresh else BOARD_OLD))

    def decided(row):
        """Somebody settled this start, or took a later ticket out on purpose."""
        item = row["item"]
        return max(settled.get(item, 0), _solved_at(root, item, unknown)) >= row["at"]

    def replaced(row):
        return row["item"] in held or ran.get(row["item"], (0.0, 0.0))[0] > row["at"]

    for row in (*failed.values(), *reviews.values()):
        # The last one known, also when the item cannot be read now.
        known_at = [(row.get("priority_at") or 0.0, row["priority"]),
                    (board_at or 0.0, board.get(row["item"], {}).get("priority")),
                    _read_priority(seen.get(row["item"]))]
        row["priority"] = max((one for one in known_at if one[1] is not None),
                              key=lambda one: one[0], default=(0.0, None))[1]
    tasks = [row for row in failed.values() if not replaced(row) and not decided(row)]
    # While its item is open, a lost review is one more failed start of that item. Once
    # the item is closed nothing starts it again, so only a verdict or a holder ends it.
    def still_unread():
        def covered(key, row):
            names = {key} | {pull for forge, pull in named if forge == row.get("forge")
                             and evidence.same_pull(known, row.get("forge"), row.get("pull"), pull)}
            return any(name in reviewing or _has_verdict(row, verdicts.get(name, ()))
                       for name in names)
        return {key: row for key, row in reviews.items() if not covered(key, row)
                and _solved_at(root, row["item"], unknown) < row["at"]}
    unread = still_unread()
    waiting = [row for item, row in waited.items() if extras is not None
               and item not in failed and not replaced(row) and not decided(row)
               and done_at.get(item, 0.0) <= row["at"]]
    # Each item once, though a review can also be the latest failed task.
    asked = [*tasks, *(r for r in unread.values() if not r.get("closed")), *waiting]
    uncovered = [row for row in asked
                 if row["item"] not in listed and not over(row)]
    if reads > 0:
        due = [row for row in asked if over(row)
               and now - seen[row["item"]]["at"] >= CLOSURE_TTL_S - CLOSURE_RENEW_S]
        # An item can have a newer start that its closure does not cover. Then a failed
        # read leaves it UNKNOWN, as for every other uncovered item.
        renewing = {row["item"] for row in due} - {row["item"] for row in uncovered}
        # Closures that are due take turns with the rest, inside the same limit.
        wanted = uncovered + due
        # longest_ago is stable. Break equal read times by the oldest start,
        # then by item, so directory order cannot decide who gets the last read.
        wanted.sort(key=lambda r: (r["at"], r["item"]))
        order = longest_ago(dict.fromkeys(row["item"] for row in wanted), seen)[:reads]
        if order:
            answers = _read_items(root, order)
            seen = _merge_item_reads(root, seen_path, seen, answers, now, unknown, renewing)
    # Not reached yet, which is not the same as a read that failed. Both are UNKNOWN.
    unreached = {row["item"] for row in uncovered
                 if not facts_for(row) and not read_failed(row["item"])}

    owed = [row for row in unread.values() if row.get("closed") or is_closed(row)]
    if reads > 0 and owed:
        known = evidence.refresh(root, evidence_path, owed, named,
                                 [(row.get("forge"), row.get("pull")) for row in reviews.values()],
                                 now=now)
        if known != evidence_was:
            unread = still_unread()

    judged = [found for row in tasks if (found := candidate(row))]
    said = {row["item"] for row in tasks}
    for row in unread.values():
        if row.get("closed") or is_closed(row):
            approval = evidence.review(known, row)
            if approval == evidence.APPROVED:
                continue       # kept in `carried`: an approval can still be dismissed
            start = row["start"]
            if "--ephemeral" in start and "--despite-blocker" not in start:
                start += " --despite-blocker 'WHY'"     # a closed item refuses without it
            judged.append(dict(row, state="closed", start=start, approval=approval,
                               **{"class": UNREVIEWED}))
        elif row["item"] not in said and not facts_for(row):
            # Other work replaced this start, so the review is lost only if the item is
            # closed, and that is what cannot be read.
            judged.append(dict(candidate(row), review_only=True))
    judged.sort(key=lambda r: (_priority(r["priority"]), r["at"], r["item"]))
    lost = [row for row in judged if row["state"] != "unknown"]
    unjudged = [row for row in judged if row["state"] == "unknown"]
    if extras is not None:
        extras.update(ended=done_at, starts_unread=starts_unread, starts_since=since,
                      waited=[found for row in waiting if (found := candidate(row))])
    silent, unseen = (None, None)
    if fresh:
        skip = held | {r["item"] for r in judged} | {
            i for i, (_, ended) in ran.items() if now - ended < QUIET_AFTER_JOB_S}
        silent, unseen = _silent(root, board, skip, now, unknown)
    return {"at": now, "board_at": board_at, "lost": lost, "unreadable": unjudged, "silent": silent,
            "silent_unread": unseen, "unknown": sorted(set(unknown)), "hosts_unread": unread_hosts,
            "items_unread": len(unreached),
            "carried": [r for r in from_jobs
                        if (r["job"] == "review" and unread.get(_key(r)) is r)
                        or (failed.get(r["item"]) is r
                            and ran.get(r["item"], (0.0, 0.0))[0] <= r["at"]
                            # A settled start is never judged again, so nothing would
                            # ever notice that its item closed and let it go.
                            and not decided(r) and not is_closed(r))]}


def _key(row: dict) -> str:
    """What a lost review is about: its pull request, or its item when that is not known."""
    return row.get("pull") or row["item"]


def _read_head(rec: dict) -> str | None:
    """The head a review job REPORTED, or None when its record does not say.

    Never the head it was launched on: a pull request moves while its review waits, and
    the reviewer reads the current head. Older records kept it only for an approval."""
    landing = rec.get("landing")
    return rec.get("reviewed_head") or (landing.get("head") if isinstance(landing, dict) else None)


def _has_verdict(row: dict, verdicts) -> bool:
    """Somebody reviewed what this lost review was to read.

    A verdict on the same head counts whenever it was given. When the item was already
    closed, the head it was closed at is the merged one, so a verdict on another head
    says nothing about the merge. Otherwise the head was still moving, and a review that
    started later read the newer one."""
    head = row.get("head")
    return any((bool(head) and seen == head)
               or (began > row["at"] and not (row.get("closed") and head))
               for seen, began in verdicts)


def _peers(root, now) -> tuple[list, list, list]:
    """(live rows, ended rows, hosts whose jobs are not known) from the saved censuses."""
    from . import config, peer_items
    try:
        peers = config.load_or_default(root)[0].host_peers
        if not peers:
            return [], [], []
        rows, reports, missing, unreported = peer_items.cached_census(root, peers, now=now)
    except Exception as error:  # noqa: BLE001 — this host's own starts are still known
        return [], [], [f"every peer ({type(error).__name__})"]
    return rows, reports, missing + unreported


def _peer_starts(root, now) -> tuple[list, list, float]:
    """(start rows as (host, row), unread hosts, earliest covered time)."""
    from . import config, peer_items
    try:
        peers = config.load_or_default(root)[0].host_peers
        if not peers:
            return [], [], 0.0
        rows, missing = peer_items.cached_starts(root, peers, now=now)
        return rows, missing, peer_items.starts_since(now)
    except Exception as error:  # noqa: BLE001 — this host's own starts are still known
        return [], [f"every peer ({type(error).__name__})"], 0.0


def _silent(root, board, skip, now, unknown) -> tuple[list, list]:
    """(P0 and P1 directive items nobody works on, those whose blockers st cannot see).

    A parent link alone needs no detail read. Other links need evidence
    from the same board refresh before we can call the item silent."""
    from .feed_check import dispatchable
    from . import operator_policy
    labels = {"directive", *operator_policy.current(root).directive_labels}
    silent, unread = [], []
    for item, facts in sorted(board.items()):
        if (facts.get("status") != "open" or facts.get("priority") not in (0, 1)
                or item in skip or not labels & {str(v).lower() for v in facts.get("labels") or ()}
                or _parked(facts, now) or not dispatchable(set(), [dict(facts, id=item)])
                or _solved_at(root, item, unknown)):
            continue
        links = facts.get("dependency_count")
        row = {"item": item, "priority": facts["priority"]}
        if facts.get("has_open_blocker") is True:
            continue
        known = (facts.get("has_open_blocker") is False
                 or type(links) is int and 0 <= links <= (1 if facts.get("parent") else 0))
        (silent if known else unread).append(row)
    return silent, unread


def refresh(root, *, now=None, extras: dict | None = None, reads: int = 0) -> dict:
    """Evaluate and keep the result, for the Stop hooks and the next pass."""
    result = evaluate(root, now=now, extras=extras, reads=reads)
    _write(root, directory(root) / "latest.json", result)
    return result


# --- what people and Prometheus see -----------------------------------------------

def _priority(value) -> str:
    return str(value) if type(value) is int and 0 <= value <= 4 else "unknown"


def _p(value) -> str:
    return "P" + _priority(value).replace("unknown", "?")


def _age(seconds: float) -> str:
    minutes = int(max(0, seconds) // 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"


def _one_line(text: str) -> str:
    """Text a person wrote may hold a line break, and a break here is one more line at
    every stop. Only the breaks go: a copied command keeps its other spaces."""
    return " ".join(text.splitlines())


def _approval_note(row: dict) -> str:
    """What is not known about approvals on the pull request. A plain "none" needs no note."""
    if row["class"] != UNREVIEWED or row.get("approval") == evidence.NONE:
        return ""
    if row.get("approval") == evidence.UNPROVED:
        return "  [approved at the merged head by its author's own login, reviewer UNKNOWN]"
    return "  [approvals on the pull request UNKNOWN]"


def line(row: dict, now: float) -> str:
    """One line per lost start, or per start that cannot be judged, with the next step."""
    # The diagnostic can contain arbitrary launcher output. Keep it in the
    # evidence used for classification, out of the list and recurring Stop.
    reason = f"item {row['item']} is closed" if row.get("closed") else "startup failed"
    if row.get("grant_only"):
        reason = f"{row['source']} left only a grant, no job record or ticket"
    diagnostic = " ".join(row["reason"].split()).removeprefix("launch refused: ")
    # A fresh spawn cannot prove which members the dropped ticket bound.
    if diagnostic.partition(";")[0] in ("queued bound haul membership changed",
                                    "queued bound haul identity unproved"):
        recovery = f"inspect Haul {row['item']} and queue ticket {row['source']} to verify membership"
    else:
        recovery = f"start again: {row['start']}"
    unread = row["state"] == "unknown"
    if unread:
        # The item may be finished: a command to copy must not come first.
        recovery = "read the item first; if it still needs this, " + recovery
    what = row["class"]
    if what == UNREVIEWED:
        what = (f"merged without review, {row.get('pull') or 'pull request UNKNOWN'}"
                + (f" at {row['head'][:12]}" if row.get("head") else ""))
    return _one_line(
        f"{row['item']}  {'CANNOT BE READ' if unread else 'LOST START'}  {_p(row['priority'])}  "
        f"{row.get('job') or '?'}  {_age(now - row['at'])} ago  {what}: "
        f"{reason}"
        + (f"  [item state UNKNOWN: {UNREAD[row['unread']]}]" if unread else "")
        + _approval_note(row)
        + f"  {recovery}")


def render(result: dict) -> list[str]:
    """The lines `st agent spawn --list` puts first."""
    now = result["at"]
    lines = [line(row, now) for row in (*result["lost"], *result["unreadable"])]
    if lines:
        lines.append(SETTLE)
    lines += [f"{row['item']}  SILENT  P{row['priority']}  directive item, open, with no job, "
              "ticket or stated blocker" for row in result["silent"] or ()]
    if result["silent_unread"]:
        lines.append(f"{len(result['silent_unread'])} more P0/P1 directive item(s) have no job; "
                     "st cannot see here whether their dependencies are open")
    if lines and result["hosts_unread"]:
        lines.append(_one_line("jobs on other host(s) UNKNOWN: " + ", ".join(result["hosts_unread"])))
    if result["items_unread"]:
        lines.append(unread_line(result["items_unread"]))
    if result["unknown"]:
        lines.append(unknown_line(result["unknown"]))
    return lines


def unread_line(count: int) -> str:
    return (f"{count} item(s) not read yet, state UNKNOWN: a tend pass reads at most "
            f"{ITEM_READS_PER_PASS}, those read longest ago first")


def unknown_line(names: list) -> str:
    """One line for every record that did not read."""
    more = len(names) - 5
    return _one_line(
        f"lost starts UNKNOWN: {len(names)} record(s) did not read: "
        f"{', '.join(names[:5])}{f' +{more} more' if more > 0 else ''}")


SETTLE = ("A lost start stays until its item has a later job or is closed or parked; one that is "
          "merged without review, until a review verdict or an independent approval at the merged "
          "head. Settled without a job: `st work item comment ITEM --file F` with a line "
          "`PARKED: why` or `DONE BY HAND: why`.")


def metrics(root, *, now=None) -> str:
    """Evaluated when published, so a start that ran again is gone from the next sample.

    Without a tracker read of its own: the reap of the same tend pass has just made them."""
    if not eph.ledger_dir(root).is_dir():
        return ""
    now = time.time() if now is None else now
    try:
        result = refresh(root, now=now)
        # Every series is always there, also at zero: a reader that keeps the last sample
        # of a day would otherwise show a settled start until the next day.
        def count(rows, reasons, key):
            counts = dict.fromkeys(((p, c) for p in PRIORITIES for c in reasons), 0)
            oldest = dict.fromkeys(PRIORITIES, 0.0)
            for row in rows:
                priority = _priority(row["priority"])
                counts[priority, row[key]] += 1
                oldest[priority] = max(oldest[priority], now - row["at"])
            return counts, oldest
        counts, oldest = count(result["lost"], CLASSES, "class")
        unread, unread_oldest = count(result["unreadable"], UNREAD, "unread")
        lines = ["# TYPE st_eph_lost_starts gauge"]
        lines += [f'st_eph_lost_starts{{priority="{p}",reason="{c}"}} {n}'
                  for (p, c), n in counts.items()]
        lines += [f'st_eph_lost_start_oldest_age_seconds{{priority="{p}"}} {age:.0f}'
                  for p, age in oldest.items()]
        # The same name with one more label. A rule that takes the maximum by priority was
        # written when these starts counted as lost, and it must not go blind to them
        # before it names them itself.
        lines += [f'st_eph_lost_start_oldest_age_seconds{{priority="{p}",evidence="unreadable"}} '
                  f"{age:.0f}" for p, age in unread_oldest.items()]
        lines.append("# TYPE st_eph_unreadable_starts gauge")
        lines += [f'st_eph_unreadable_starts{{priority="{p}",reason="{c}"}} {n}'
                  for (p, c), n in unread.items()]
        lines += [f"st_eph_lost_start_unknown_records {len(result['unknown'])}",
                  f"st_eph_lost_start_unread_items {result['items_unread']}",
                  f"st_eph_lost_start_evaluated_timestamp_seconds {now:.0f}"]
        if result["board_at"] is not None:
            lines.append(f"st_eph_lost_start_board_timestamp_seconds {result['board_at']:.0f}")
        # Without a fresh board copy there is no count, and a zero would claim one.
        if result["silent"] is not None:
            lines += [f'st_eph_silent_priority_items{{priority="{p}"}} '
                      f"{sum(r['priority'] == p for r in result['silent'])}" for p in (0, 1)]
            lines.append(f"st_eph_silent_priority_unread {len(result['silent_unread'])}")
        return "\n".join(lines) + "\n"
    except Exception as error:  # noqa: BLE001 — one group must not cost the pass its others
        return f"# lost starts UNKNOWN ({type(error).__name__})\n"


# --- every stop, until it is solved --------------------------------------------------

def notice(root, me: str, *, administrator: bool, now=None) -> tuple[str, str]:
    """(what `me` is told at this stop, what st does not know), each "" when there is none.

    Only the first may hold a stop. Nobody can solve a record that does not read by
    taking a turn, so the second is a line and a metric, and never a reason to block.
    The same goes for starts whose item cannot be read, as it may be closed: a missing
    listing made every old refusal lost again and held each stop.

    The administrator, who schedules the jobs, sees every lost start; anyone else sees
    those they asked for. The last tend evaluation says whether to look. The lines come
    from a new one over st's own files, so work started since then is not reported as
    lost. It reads no tracker: a stop must not wait for one, so the item states are those
    the last tend pass saved, and the notice says how old they are."""
    if eph.is_ephemeral_name(me):
        return "", ""
    now = time.time() if now is None else now
    age = "UNKNOWN"
    def mine(result, which="lost"):
        return [r for r in result[which] if administrator or r.get("requester") == me]
    try:
        last = json.loads((directory(root) / "latest.json").read_text())
        none = not mine(last) and not mine(last, "unreadable")
        if none and not last["unknown"]:
            return "", ""
        if none and not administrator:
            return "", unknown_line(last["unknown"])
        age = f"{_age(now - last['at'])} ago"
    except FileNotFoundError:
        return "", ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass                              # the new evaluation names it as unknown
    result = evaluate(root, now=now)
    rows, unjudged = mine(result), mine(result, "unreadable")
    unread = unknown_line(result["unknown"]) if result["unknown"] else ""
    def counted(rows):
        counts = Counter(_p(row["priority"]) for row in rows)
        return f"{len(rows)} (" + ", ".join(f"{p} {n}" for p, n in sorted(counts.items())) + ")"
    if not rows:
        aside = [f"job starts whose item cannot be read: {counted(unjudged)}; last tend pass: "
                 f"{age}; see `st agent spawn --list`"] * bool(unjudged)
        return "", "\n".join(aside + [unread] * bool(unread))
    # One line with the counts, then the newest urgent ones. The first day found dozens
    # of old cases, and a wall of lines at every stop is what people learn to skip.
    head = f"LOST STARTS, shown at every stop until solved: {counted(rows)}"
    if unjudged:
        head += f"; and {counted(unjudged)} whose item cannot be read"
    if administrator and result["silent"]:
        head += f"; {len(result['silent'])} silent P0/P1 directive item(s)"
    urgent = sorted((r for r in rows if r["priority"] in (0, 1)), key=lambda r: -r["at"])
    lines = [head + f". Item states from the last tend pass, {age}. "
             "The full list and how to settle one: `st agent spawn --list`"]
    lines += [line(row, result["at"]) for row in urgent[:NOTICE_NEWEST]]
    return "\n".join(lines + [unread] * bool(unread)), unread


def at_stop(root, me: str, *, administrator: bool, now=None) -> tuple[str, str]:
    """notice(), without its first part at the stop that only answers the last one.

    A blocked stop makes the agent take a turn and stop again. Blocking that stop too
    would never let it rest. The harness's own marker for this cannot be used: one
    harness always reports it as false. So a notice excuses exactly the next stop. The
    caller says with told() that the agent was really shown it."""
    now = time.time() if now is None else now
    if eph.is_ephemeral_name(me) or not eph._ITEM.fullmatch(me):
        return "", ""
    marker = _marker(root, me)
    try:
        told_at = marker.stat().st_mtime
        marker.unlink()
        if 0 <= now - told_at <= ANSWER_S:
            return "", ""
    except FileNotFoundError:
        pass
    return notice(root, me, administrator=administrator, now=now)


def told(root, me: str, *, now=None) -> None:
    """`me` was shown the notice, so its next stop is the answer and may end the turn."""
    now = time.time() if now is None else now
    marker = _marker(root, me)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    os.utime(marker, (now, now))


def _marker(root, me: str) -> Path:
    return directory(root) / "told" / me
