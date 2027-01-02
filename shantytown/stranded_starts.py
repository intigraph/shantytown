"""Ended job start tickets that nothing replaced: STRANDED, or UNKNOWN when st cannot tell.

# arming: library; the tend reap pass, `st agent spawn --list --stranded` and the governor push.

`st agent spawn --list` showed every failed ticket with its refusal line, and nobody was
told about any of them. Of 13 failed tickets checked by hand, 8 needed nothing (the item
was closed, the pull request the refusal named had merged, or a later job held the item)
and 5 needed a next step nobody had been asked for: one was an approved, green pull
request whose auto-merge was never armed. The list mixed the two, so both were skipped.

This module does not find lost starts again. `lost_starts.evaluate` does that, from st's
own files and the peer censuses. Here each of its rows is judged once more, with what it
cannot know from files: whether the pull request a refusal names has since merged, closed
or been armed at that head, and whether a withdrawn ticket is still waiting for the
condition its reason names. A read that fails, here or on another host, makes the ticket
UNKNOWN. It is never counted as resolved.

A stranded ticket is told once to the lead who queued it, through the durable inbox. Its
state stays visible in `--list --stranded` and in the gauge until it is resolved.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path

from . import ephemeral as eph
from . import lost_starts

STRANDED = "stranded"
UNKNOWN = "unknown"
#: The grace period when the deployment states none, in minutes.
GRACE_DEFAULT_MINUTES = 30
#: Pull requests read in one pass, those read longest ago first. The tend pass has other
#: work, so the rest are UNKNOWN until a later pass reads them, never resolved.
PR_READS_PER_PASS = 20
PR_READ_TIMEOUT_S = 20

_PULL = re.compile(r"\b([A-Za-z0-9][\w.-]*/[\w.-]+)#(\d+)\b")
_HEAD = re.compile(r"\bhead ([0-9a-f]{7,40})\b")
_WITHDRAWN = re.compile(r"withdrawn by ", re.IGNORECASE)
_REQUEUE = re.compile(r"\brequeue\b(.*)", re.IGNORECASE)
_AFTER_REPORT = re.compile(r"\b(?:after|when) ([A-Za-z0-9][\w.-]*?)[.,;:]? reports?\b",
                           re.IGNORECASE)
_METRIC_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")

#: What to do next, by the class of the ending. `{pull}` and `{head}` come from the refusal.
NEXT = {
    "approved-head": "arm auto-merge or merge {pull} at exact head {head}",
    "done-head": "review or merge {pull}",
    "red-base": "fix the base, or requeue with --despite-red-base REASON",
    "limit": "requeue after the limit resets",
    "expired": "requeue",
    "crash": "requeue; the launch failed",
    "live-elsewhere": "the job it waited on ended without an outcome; requeue",
    "withdrawn": "requeue, or settle the item with a PARKED: line",
    "withdrawn-met": "requeue: the condition it was withdrawn for is met",
    "other": "read the refusal, then requeue or settle the item",
}


def directory(root) -> Path:
    return lost_starts.directory(root) / "stranded"


def grace_seconds(root) -> float:
    from . import config
    try:
        cfg, _err = config.load_or_default(Path(root))
        return 60.0 * cfg.ephemeral.stranded_grace_minutes
    except Exception:  # noqa: BLE001 — an unreadable config keeps the default, it lists more
        return 60.0 * GRACE_DEFAULT_MINUTES


# --- what a refusal names ------------------------------------------------------------

def named_pull(reason: str) -> tuple[str, int, str | None] | None:
    """(repo, number, head or None) of the pull request a refusal names, if it names one."""
    found = _PULL.search(reason or "")
    if not found:
        return None
    head = _HEAD.search(reason[found.end():]) or _HEAD.search(reason)
    return found[1], int(found[2]), head[1] if head else None


def requeue_condition(reason: str, item: str) -> tuple[str, str | None] | None:
    """What a withdrawn ticket waits for: None when its reason names no requeue
    condition, ("report", item) for one st can read, ("unreadable", None) otherwise.

    Short item names are written as the tail of the full name ("after q.6 reports"
    for a ticket on demo-q.5), so a name without a dash takes the ticket's prefix."""
    wants = _REQUEUE.search(reason or "")
    if not wants or not wants[1].strip(" .;:"):
        return None
    found = _AFTER_REPORT.search(wants[1])
    if not found:
        return ("unreadable", None)
    other = found[1]
    if "-" not in other and "-" in item:
        other = item.split("-", 1)[0] + "-" + other
    return ("report", other)


# --- the forge ---------------------------------------------------------------------

def read_pull(repo: str, number: int, *, run=subprocess.run) -> dict:
    """The pull request's state, head and auto-merge, or ValueError when unread."""
    r = run(["gh", "pr", "view", str(number), "--repo", repo, "--json",
             "state,headRefOid,autoMergeRequest"],
            capture_output=True, text=True, timeout=PR_READ_TIMEOUT_S)
    if r.returncode:
        raise ValueError(f"gh exited {r.returncode}")
    data = json.loads(r.stdout)
    if data.get("state") not in ("OPEN", "MERGED", "CLOSED") or not isinstance(
            data.get("headRefOid"), str):
        raise ValueError("pull request read incomplete")
    return {"state": data["state"], "head": data["headRefOid"],
            "armed": data.get("autoMergeRequest") is not None}


# --- the judgement ----------------------------------------------------------------------

def judge(rows, *, now: float, grace_s: float, pulls: dict, ended: dict,
          hosts_unread: list, starts_since: float = 0.0) -> list[dict]:
    """Each row from `lost_starts`, judged: STRANDED, UNKNOWN, or left out.

    `pulls` maps (repo, number) to a read_pull answer, or to the reason it was not read.
    `ended` maps an item to the newest end of a job that worked on it, on any host.
    A row inside its grace period is left out: its replacement may still be queued."""
    out = []
    for row in rows:
        if row.get("class") == lost_starts.UNREVIEWED or row.get("review_only"):
            continue          # the item is closed, or may be: only a review can be owed
        if now - row["at"] < grace_s:
            continue
        why, kind = [], row["class"]
        if row.get("state") == "unknown":
            why.append("item cannot be read: " + lost_starts.UNREAD[row["unread"]])
        if hosts_unread:
            why.append("later starts on " + ", ".join(hosts_unread) + " UNKNOWN")
        if row["at"] < starts_since:
            why.append("peer start history incomplete before the census window")
        named = named_pull(row["reason"])
        pull = head = None
        if named:
            repo, number, head = named
            pull = f"{repo}#{number}"
            seen = pulls.get((repo, number))
            if isinstance(seen, dict):
                if seen["state"] != "OPEN":
                    continue                              # merged or closed: resolved
                if seen["armed"] and (head is None or seen["head"].startswith(head)):
                    continue                              # armed at the named head
            else:
                why.append(f"{pull} {seen or 'not read'}")
        if _WITHDRAWN.match(row["reason"]):
            kind = "withdrawn"
            wait = requeue_condition(row["reason"], row["item"])
            if wait and wait[0] == "unreadable":
                why.append("its requeue condition cannot be read")
            elif wait:
                if ended.get(wait[1], 0.0) > row["at"]:
                    kind = "withdrawn-met"
                elif not hosts_unread and row["at"] >= starts_since:
                    continue                  # all hosts confirm it is still waiting
                else:
                    why.append(f"report for {wait[1]} UNKNOWN")
        step = NEXT.get(kind, NEXT["other"]).format(pull=pull or "the pull request",
                                                    head=head or "UNKNOWN")
        out.append({"ticket": row.get("source"), "item": row["item"], "at": row["at"],
                    "age_s": round(now - row["at"]), "class": kind, "job": row.get("job"),
                    "requester": row.get("requester"), "priority": row.get("priority"),
                    "state": UNKNOWN if why else STRANDED, "why": why, "next": step,
                    "start": row.get("start"), "reason": row["reason"]})
    out.sort(key=lambda r: (r["state"] != STRANDED, -r["age_s"], r["item"]))
    return out


def evaluate(root, *, now=None, run=subprocess.run, reads=PR_READS_PER_PASS,
             keep=False) -> dict:
    """Judge every lost start, and every start whose item cannot be read, now. Reads each
    named pull request once, `reads` at most, and the items no listing shows, within the
    limits of `lost_starts`.

    `keep`: the tend pass also saves the lost-start evaluation it judged, so the pass
    evaluates once."""
    now = time.time() if now is None else now
    extras: dict = {}
    found = (lost_starts.refresh if keep else lost_starts.evaluate)(
        root, now=now, extras=extras, reads=lost_starts.ITEM_READS_PER_PASS)
    grace = grace_seconds(root)
    rows = [*found["lost"], *found["unreadable"], *extras["waited"]]
    named = {f"{pull[0]}#{pull[1]}": pull[:2] for row in rows if now - row["at"] >= grace
             and (pull := named_pull(row["reason"]))}
    unknown = list(found["unknown"])
    turns_path = directory(root) / "pull-reads.json"
    seen = lost_starts.turns(turns_path, unknown)
    pulls: dict = dict.fromkeys(named.values(), "not read this pass")
    for name in lost_starts.longest_ago(named, seen)[:reads]:
        seen[name] = {"at": now, "facts": {}}
        try:
            pulls[named[name]] = seen[name]["facts"] = read_pull(*named[name], run=run)
        except Exception as error:  # noqa: BLE001 — an unread pull request is UNKNOWN
            pulls[named[name]] = f"read failed ({type(error).__name__})"
    lost_starts.save_turns(root, turns_path, seen, named)
    judged = judge(rows, now=now, grace_s=grace, pulls=pulls, ended=extras["ended"],
                   starts_since=extras["starts_since"],
                   hosts_unread=[*found["hosts_unread"], *extras["starts_unread"]])
    return {"at": now, "grace_s": grace, "tickets": judged,
            "unreadable_records": sorted(set(unknown)), "items_unread": found["items_unread"],
            "lost": len(found["lost"]), "unreadable_starts": len(found["unreadable"])}


def cannot_tell(result: dict) -> bool:
    """Something here is UNKNOWN. An unreadable record may be a stranded ticket, so a list
    that is empty but for such records is not a clean answer either."""
    return bool(result["unreadable_records"] or result["items_unread"]
                or any(row["state"] == UNKNOWN for row in result["tickets"]))


# --- what people see ----------------------------------------------------------------------

def _age(seconds: float) -> str:
    minutes = int(max(0, seconds) // 60)
    return f"{minutes}m" if minutes < 120 else f"{minutes // 60}h"


def render(result: dict) -> list[str]:
    lines = []
    for row in result["tickets"]:
        state = "STRANDED" if row["state"] == STRANDED else "UNKNOWN (" + "; ".join(row["why"]) + ")"
        lines.append(f"{row['ticket']}  {row['item']}  {_age(row['age_s'])}  {row['class']}  "
                     f"{state}  next: {row['next']}")
    if result["items_unread"]:
        lines.append(lost_starts.unread_line(result["items_unread"]))
    if result["unreadable_records"]:
        lines.append(lost_starts.unknown_line(result["unreadable_records"]))
    return lines or [f"no stranded or UNKNOWN job start tickets "
                     f"(grace {int(result['grace_s'] // 60)} min)"]


# --- the alert, once per ticket -------------------------------------------------------------

def alert_text(row: dict) -> str:
    return (f"STRANDED job start: ticket {row['ticket']} for {row['item']} ({row['class']}) "
            f"ended {_age(row['age_s'])} ago and nothing replaced it. Next step: {row['next']}."
            + (f" Start again: {row['start']}" if row.get("start") else "")
            + " Shown in `st agent spawn --list --stranded` until resolved.")


def _alerted(root, ticket: str) -> Path:
    return directory(root) / "alerted" / f"{ticket}.json"


def alert(root, result: dict, *, recipient, persist_event, now=None) -> list[str]:
    """Tell each newly stranded ticket's lead, once. A ticket is marked only when its
    message is on the store, so a failed write is tried again on the next pass; the
    event key keeps a retried write from arriving twice."""
    from .files import write_json_atomic
    now = time.time() if now is None else now
    lines = []
    for row in result["tickets"]:
        if row["state"] != STRANDED or not row["ticket"] or not eph._ITEM.fullmatch(row["ticket"]):
            continue
        marker = _alerted(root, row["ticket"])
        if marker.exists():
            continue
        try:
            to = recipient(row.get("requester"))
        except Exception as error:  # noqa: BLE001 — tried again on the next pass
            lines.append(f"{row['ticket']} stranded: recipient UNKNOWN ({type(error).__name__})")
            continue
        if not to:
            lines.append(f"{row['ticket']} stranded: nobody to tell (no lead card)")
            continue
        try:
            persist_event(to=to, frm=row["ticket"], reason="ephemeral-stranded-start", rose=True,
                          item=row["item"], item_status=None, detail=alert_text(row)[:600],
                          key=f"ephemeral:{row['ticket']}:stranded")
        except Exception as error:  # noqa: BLE001 — tried again on the next pass
            lines.append(f"{row['ticket']} stranded: message to {to} NOT written "
                         f"({type(error).__name__})")
            continue
        marker.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(marker, {"at": now, "to": to, "item": row["item"]})
        lines.append(f"{row['ticket']} stranded: told {to}")
    return lines


def save(root, result: dict) -> None:
    from .files import write_json_atomic
    directory(root).mkdir(parents=True, exist_ok=True)
    write_json_atomic(directory(root) / "latest.json", result)


# --- the gauge ------------------------------------------------------------------------------

def metrics_prefix(root) -> str:
    """The deployment's SHANTY_METRICS_PREFIX, else `st`, the prefix of the series this
    gauge is pushed beside. An alert rule is keyed on the name, so a bad value falls back."""
    from .deployment import deployment_default
    try:
        value = (deployment_default(root, "SHANTY_METRICS_PREFIX") or "").strip()
    except Exception:  # noqa: BLE001
        value = ""
    return value if _METRIC_NAME.fullmatch(value) else "st"


def metrics(root, host: str, *, now=None) -> str:
    """The count and the oldest age of stranded tickets, from the last tend judgement.

    Read from the saved result: the push must not wait on the forge. With no result, or
    one that does not read, no count is published, because a zero would claim one."""
    now = time.time() if now is None else now
    prefix = metrics_prefix(root)
    host = re.sub(r'[\\"\n]', "_", host or "unknown")
    try:
        result = json.loads((directory(root) / "latest.json").read_text())
        rows = result["tickets"]
        at = float(result["at"])
    except FileNotFoundError:
        return ""
    except (OSError, ValueError, KeyError, TypeError):
        return f"# {prefix}_eph_stranded_tickets UNKNOWN (unreadable judgement)\n"
    stranded = [r for r in rows if r.get("state") == STRANDED]
    oldest = max((now - float(r["at"]) for r in stranded), default=0.0)
    return "".join((
        f"# TYPE {prefix}_eph_stranded_tickets gauge\n",
        f'{prefix}_eph_stranded_tickets{{host="{host}"}} {len(stranded)}\n',
        f'{prefix}_eph_stranded_oldest_age_seconds{{host="{host}"}} {oldest:.0f}\n',
        f'{prefix}_eph_stranded_unknown_tickets{{host="{host}"}} '
        f"{sum(r.get('state') == UNKNOWN for r in rows)}\n",
        f'{prefix}_eph_stranded_evaluated_timestamp_seconds{{host="{host}"}} {at:.0f}\n'))
