"""Starts that ended before an agent worked, and that nothing replaced.

# arming: library; the tend reap and metrics, `st agent spawn --list` and the Stop hooks.

A queued job for a top-priority item was refused at its launch. st sent the requester
one message and kept one line in `--list` for a day; both were missed, and the item
stood still for hours. A refusal is an event, but a lost start is a STATE: it lasts
until the work starts again, or somebody closes or parks the item. So it is derived
here from st's own files each time it is asked for, and shown until it is over.

Nothing here reads a tracker. The item facts come from `board.json`, a copy of the
complete open listing that the new-seeds sweep reads on every tend pass anyway. An
item missing from a listing taken after the failed start is closed. An item no
listing has covered yet is shown with its state UNKNOWN, never dropped.

Only what st recorded can be found. A spawn refused at the prompt of whoever typed it
leaves no ticket and no job, and that caller has the refusal in hand.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import time
from datetime import datetime, timezone
from pathlib import Path

from . import ephemeral as eph
from .job_evidence import NEVER_RAN

#: Metric label values: a small fixed set, never text from a refusal.
CLASSES = ("approved-head", "done-head", "red-base", "limit", "crash", "expired", "other")
PRIORITIES = ("0", "1", "2", "3", "4", "unknown")
#: Job endings that mean the agent never got to work or its process went away.
_CRASHED = ("launch failed", "launch stalled", "died")
#: Endings that hand the work on: the ticket or the replacing job carries it.
_HANDED_ON = ("launch requeued", "retried")
#: A job that ended this recently still counts as work on a priority item.
QUIET_AFTER_JOB_S = 4 * 3600
#: Past this age the board copy no longer proves that priority work is silent.
BOARD_STALE_S = 3600
#: Lines one stop notice may carry; the rest are counted.
NOTICE_LINES = 10
#: How long a shown notice excuses the stop that answers it.
ANSWER_S = 1800
#: What a holder writes at the start of a comment line to end a lost start.
_SOLVED = re.compile(r"^\s*(parked|done by hand)\s*:\s*(\S.*)$", re.IGNORECASE | re.MULTILINE)
_BOARD_KEYS = ("status", "priority", "labels", "defer_until", "issue_type", "title",
               "parent", "dependency_count", "open_blockers", "blocked_by")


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
    if "queue age limit" in text or text.startswith("expired"):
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


def _from_ticket(ticket: dict, path: Path) -> dict | None:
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
            "class": classify(reason, crashed=bool(ticket.get("lost"))), "reason": reason,
            "requester": ticket.get("requester"), "priority": ticket.get("priority"),
            "source": ticket.get("id"), "start": start}


def _from_job(rec: dict, at: float) -> dict:
    result = rec["result"]
    reason = str(result.get("summary") or result.get("cause") or "").split("\n", 1)[0]
    again = int(rec.get("attempt") or 1) < eph.MAX_ATTEMPTS
    return {"item": str(rec["item"]), "at": at, "job": rec.get("job"),
            "class": classify(reason, crashed=result.get("cause") in _CRASHED),
            "reason": reason, "requester": rec.get("spawned_by"), "priority": None,
            "source": rec["name"], "start": (f"st agent spawn --retry {rec['name']}" if again
                                             else _start_command(rec) + _override(reason))}


# --- the item facts, copied from a read st makes anyway ------------------------

def save_board(root, rows, *, now=None) -> None:
    """Keep the open listing a tend sweep just read. Only a COMPLETE listing may be
    passed: an item missing from it is taken as closed."""
    items = {str(row["id"]): {key: row[key] for key in _BOARD_KEYS if row.get(key) is not None}
             for row in rows if isinstance(row, dict) and row.get("id")}
    _write(root, directory(root) / "board.json",
           {"at": time.time() if now is None else now, "items": items})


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


def _parked(row: dict, now: float) -> bool:
    """The item itself says that no job should start on it now."""
    from .recruit import State, skip_reason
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
        if when.timestamp() > now:
            return True
    return skip_reason(dict(row, assignee=None), State()) in (
        "held", "blocked", "parked", "decision-needed")


# --- a holder says it is settled ------------------------------------------------

def note_comment(root, item: str, body: str, *, actor: str | None, now=None) -> bool:
    """A holder's `PARKED: why` or `DONE BY HAND: why` line ends the lost start.

    Called by st's own comment verb after the comment is on the item, so the reason is
    there to read and st needs no tracker read to learn of it. A job cannot say this:
    its text is a report, and a report that quotes the line must settle nothing."""
    found = _SOLVED.search(body or "")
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


def evaluate(root, *, now=None) -> dict:
    """Every lost start and every silent priority item, from local files only.

    The queue is read before the ledger: a launch moves its ticket into the ledger in
    one locked step, so work in flight is seen in at least one of the two."""
    from .ephemeral_archive import archived_records
    from .investigate_alert import alert_ticket
    now = time.time() if now is None else now
    unknown: list[str] = []
    kept = list(eph.kept_tickets(root, unreadable=unknown).values())
    held = {i for where, ticket in kept if where == "queued" for i in _items(ticket)}
    unreadable: list[str] = []
    jobs = eph.records(root, unreadable=unreadable)
    unknown += unreadable

    failed: dict[str, dict] = {}
    def failure(row):
        if "already has a task job" in row["reason"]:
            return             # refused because the work was running: nothing was lost
        if row["item"] not in failed or row["at"] > failed[row["item"]]["at"]:
            failed[row["item"]] = row
    settled: dict[str, float] = {}          # item -> when somebody last decided about it
    for where, ticket in kept:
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
        else:
            failure(row)

    ran: dict[str, tuple[float, float]] = {}                  # item -> last start, last end
    from_jobs = []
    def job(rec):
        result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        cause = result.get("cause")
        if rec.get("state") != eph.DONE:
            held.update(_items(rec))
        elif cause in (*NEVER_RAN, *_CRASHED):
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
    seen = {row["source"] for row in from_jobs}
    for row in _previous(root, unknown):
        if row["source"] not in seen:
            from_jobs.append(row)
            failure(row)
    remote, reports, unread_hosts = _peers(root, now)
    for _host, row in remote:
        held.update({row["item"], *(row.get("members") or ())})
    for _host, row in reports:
        was = ran.get(row["item"], (0.0, 0.0))
        ran[row["item"]] = (max(was[0], row["ended_at"]), max(was[1], row["ended_at"]))
    # Archived jobs can only matter as a LATER run of an item that has a failed start.
    first = {item: row["at"] for item, row in failed.items()}
    for rec in archived_records(root, lambda r: r.get("item") in first
                                and (r.get("spawned_at") or 0) > first[r["item"]]):
        job(rec)

    board_at, board = _board(root, unknown)
    lost = []
    for item, row in failed.items():
        if (item in held or ran.get(item, (0.0, 0.0))[0] > row["at"]
                or max(settled.get(item, 0), _solved_at(root, item, unknown)) >= row["at"]):
            continue
        facts = board.get(item)
        if facts is None and board_at is not None and board_at > row["at"]:
            continue                                          # closed
        if facts is not None and (facts.get("status") in eph.CLOSED_STATUSES
                                  or _parked(facts, now)):
            continue
        lost.append(dict(row, priority=(facts or {}).get("priority", row["priority"]),
                         state="open" if facts is not None else "unknown"))
    lost.sort(key=lambda r: (_priority(r["priority"]), r["at"], r["item"]))
    silent, unread = (None, None)
    if board_at is not None and now - board_at <= BOARD_STALE_S:
        skip = held | {r["item"] for r in lost} | {
            i for i, (_, ended) in ran.items() if now - ended < QUIET_AFTER_JOB_S}
        silent, unread = _silent(root, board, skip, now, unknown)
    return {"at": now, "board_at": board_at, "lost": lost, "silent": silent,
            "silent_unread": unread, "unknown": sorted(set(unknown)), "hosts_unread": unread_hosts,
            "carried": [r for r in from_jobs if failed.get(r["item"]) is r
                        and ran.get(r["item"], (0.0, 0.0))[0] <= r["at"]
                        and not (board_at is not None and board_at > r["at"]
                                 and r["item"] not in board)]}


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


def _silent(root, board, skip, now, unknown) -> tuple[list, list]:
    """(P0 and P1 directive items nobody works on, those whose blockers st cannot see).

    The listing counts an item's links and does not name them, and the link to its
    parent is one of them. More links than that may be an open blocker, so such an
    item is counted as unread and not called silent."""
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
        known = type(links) is int and links <= (1 if facts.get("parent") else 0)
        (silent if known else unread).append(row)
    return silent, unread


def refresh(root, *, now=None) -> dict:
    """Evaluate and keep the result, for the Stop hooks and the next pass."""
    result = evaluate(root, now=now)
    _write(root, directory(root) / "latest.json", result)
    return result


# --- what people and Prometheus see -----------------------------------------------

def _priority(value) -> str:
    return str(value) if type(value) is int and 0 <= value <= 4 else "unknown"


def _age(seconds: float) -> str:
    minutes = int(max(0, seconds) // 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"


def line(row: dict, now: float) -> str:
    """One line per lost start, with the one command that starts it again."""
    priority = _priority(row["priority"])
    reason = " ".join(row["reason"].split()).removeprefix("launch refused: ")
    return (f"{row['item']}  LOST START  P{'?' if priority == 'unknown' else priority}  "
            f"{row.get('job') or '?'}  {_age(now - row['at'])} ago  {row['class']}: "
            f"{reason[:140]}{'...' if len(reason) > 140 else ''}"
            + ("  [item state UNKNOWN]" if row["state"] == "unknown" else "")
            + f"  start again: {row['start']}")


def render(result: dict) -> list[str]:
    """The lines `st agent spawn --list` puts first."""
    now = result["at"]
    lines = [line(row, now) for row in result["lost"]]
    if lines:
        lines.append(SETTLE)
    lines += [f"{row['item']}  SILENT  P{row['priority']}  directive item, open, with no job, "
              "ticket or stated blocker" for row in result["silent"] or ()]
    if result["silent_unread"]:
        lines.append(f"{len(result['silent_unread'])} more P0/P1 directive item(s) have no job; "
                     "st cannot see here whether their dependencies are open")
    if lines and result["hosts_unread"]:
        lines.append("jobs on other host(s) UNKNOWN: " + ", ".join(result["hosts_unread"]))
    if result["unknown"]:
        shown = ", ".join(result["unknown"][:5])
        more = len(result["unknown"]) - 5
        lines.append(f"lost starts UNKNOWN: {len(result['unknown'])} record(s) did not read: "
                     f"{shown}{f' +{more} more' if more > 0 else ''}")
    return lines


SETTLE = ("A lost start stays until its item has a later job or is closed or parked. Settled "
          "without a job: `st work item comment ITEM --file F` with a line `PARKED: why` or "
          "`DONE BY HAND: why`.")


def metrics(root, *, now=None) -> str:
    """Evaluated when published, so a start that ran again is gone from the next sample."""
    if not eph.ledger_dir(root).is_dir():
        return ""
    now = time.time() if now is None else now
    try:
        result = refresh(root, now=now)
        counts = dict.fromkeys(((p, c) for p in PRIORITIES for c in CLASSES), 0)
        oldest = dict.fromkeys(PRIORITIES, 0.0)
        for row in result["lost"]:
            priority = _priority(row["priority"])
            counts[priority, row["class"]] += 1
            oldest[priority] = max(oldest[priority], now - row["at"])
        lines = ["# TYPE st_eph_lost_starts gauge"]
        lines += [f'st_eph_lost_starts{{priority="{p}",reason="{c}"}} {n}'
                  for (p, c), n in counts.items()]
        lines += [f'st_eph_lost_start_oldest_age_seconds{{priority="{p}"}} {age:.0f}'
                  for p, age in oldest.items()]
        lines += [f"st_eph_lost_start_unknown_records {len(result['unknown'])}",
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

def notice(root, me: str, *, administrator: bool, now=None) -> str:
    """What `me` is told at this stop, or "".

    The administrator, who schedules the jobs, sees every lost start; anyone else sees
    those they asked for. The last tend evaluation only says whether to look: the
    lines come from a new one, so work started since then is not reported as lost."""
    if eph.is_ephemeral_name(me):
        return ""
    try:
        last = json.loads((directory(root) / "latest.json").read_text())
        mine = [r for r in last["lost"] if administrator or r.get("requester") == me]
        if not mine and not (administrator and last["unknown"]):
            return ""
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError, TypeError):
        if not administrator:
            return ""
    result = evaluate(root, now=now)
    rows = [r for r in result["lost"] if administrator or r.get("requester") == me]
    unknown = result["unknown"] if administrator else []
    if not rows and not unknown:
        return ""
    lines = [line(row, result["at"]) for row in rows[:NOTICE_LINES]]
    if len(rows) > NOTICE_LINES:
        lines.append(f"+{len(rows) - NOTICE_LINES} more: `st agent spawn --list`")
    if rows:
        lines.append(SETTLE)
    if unknown:
        lines.append(f"lost starts UNKNOWN: {len(unknown)} record(s) did not read; "
                     "`st agent spawn --list` names them")
    if administrator and result["silent"]:
        lines.append(f"{len(result['silent'])} P0/P1 directive item(s) are silent: "
                     "`st agent spawn --list`")
    return "LOST STARTS, shown at every stop until solved:\n" + "\n".join(lines)


def at_stop(root, me: str, *, administrator: bool, now=None) -> str:
    """notice(), except at the stop that only answers the last one.

    A blocked stop makes the agent take a turn and stop again. Blocking that stop too
    would never let it rest. The harness's own marker for this cannot be used: one
    harness always reports it as false. So a notice excuses exactly the next stop."""
    now = time.time() if now is None else now
    if eph.is_ephemeral_name(me) or not eph._ITEM.fullmatch(me):
        return ""
    marker = directory(root) / "told" / me
    try:
        told = marker.stat().st_mtime
        marker.unlink()
        if 0 <= now - told <= ANSWER_S:
            return ""
    except FileNotFoundError:
        pass
    text = notice(root, me, administrator=administrator, now=now)
    if text:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        os.utime(marker, (now, now))
    return text
