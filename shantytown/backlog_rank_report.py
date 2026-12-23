"""Bounded graph-order observations, never admission or administrator pages.

# arming: library; the fleet-owner ranking sweep calls this behind the pickup flag.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path

from . import seeds_reader
from .ask_visibility import is_ask
from .backlog_rank import MAX_CANDIDATES, QUERY, deferral_observation, ordinary, rank_proof
from .crew_rules import ask
from .deployment import deployment_default
from .deferrals import parse_stamp
from .files import write_json_atomic
from .priority_advisory import priority, workable
from .protocols import rank_order
from .quipu import resolve_server
from .sd import StoreProof

INTERVAL = 300
LEDGER = "backlog_rank_attempt.json"
# aegis-nwh: the validated query order refill consumes. Written only by a
# successful observation and removed by every other attempt outcome, so an
# UNKNOWN/timeout read leaves refill on today's order instead of a stale one.
ORDER = "backlog_rank_order.json"
# Attempts run at most every INTERVAL; an order older than three of them means
# the sweep stopped running, and order evidence that old is not consumed.
ORDER_MAX_AGE = 3 * INTERVAL


def scope(ready, *, now=None):
    """Select a deterministic window; never claim its order covers omitted IDs."""
    now = now or datetime.now(timezone.utc)
    candidates = {}
    for row in ready:
        if (row.get("status") != "open" or row.get("assignee")
                or is_ask(row) or not workable(row) or not ordinary(row)):
            continue
        if row.get("defer_until"):
            until = parse_stamp(row["defer_until"])
            if until is None:
                raise ValueError("rank observation defer clock UNKNOWN")
            if until > now:
                continue
        ident = row.get("id")
        if (not isinstance(ident, str) or not ident
                or ident in candidates or type(row.get("priority")) is not int
                or not 0 <= row["priority"] <= 4
                or not isinstance(row.get("created_at"), str)):
            raise ValueError("rank observation candidate UNKNOWN")
        candidates[ident] = row
    ordered = sorted(candidates.values(), key=lambda r: (
        priority(r), *rank_order(r.get("rank"), r.get("due_at"), r.get("created_at")),
        r["id"]))
    return ordered[:MAX_CANDIDATES], len(ordered)


def observation(root, selected, total, proof, *, now, reader=None):
    """A lean snapshot plus query witnesses is read-only evidence, not a CAS.

    Returns the log line and the validated query order (IDs). The order is
    order only: refill re-previews and dispatch re-reads every item it picks.
    """
    if not selected:
        return ("graph rank observation: 0 eligible ordinary unowned READY; "
                "no query or admission"), []
    if (not isinstance(proof, StoreProof) or not proof.graph or not proof.quipu_url
            or proof.quipu_url.rstrip("/") != resolve_server(root=root).rstrip("/")):
        raise ValueError("rank observation store identity UNKNOWN")
    params = {"board": proof.graph, "owner": "",
              "now": now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    by_id = {row["id"]: row for row in selected}
    params.update({f"id{i:02}": ident for i, ident in enumerate(sorted(by_id))})
    rows = rank_proof(root, params, reader, timeout=2, legacy=ask)
    if not isinstance(rows, list) or len(rows) != len(by_id):
        raise ValueError("rank observation coverage UNKNOWN")
    seen, names, order = set(), [], []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("rank observation row UNKNOWN")
        ident = row.get("id")
        if (ident not in by_id or ident in seen
                or type(row.get("revision")) is not int or row["revision"] < 1
                or type(row.get("priority")) is not int
                or row.get("sampled_at") != params["now"]):
            raise ValueError("rank observation witness UNKNOWN")
        if any(row.get(field) != by_id[ident].get(field) for field in (
                "priority", "status", "assignee", "created_at", "due_at")):
            raise ValueError("rank observation snapshot changed")
        deferral_observation(row, now=now)
        seen.add(ident)
        order.append(ident)
        if len(names) < 5:
            names.append(f"{ident} P{row['priority']}")
    coverage = ("complete supplied READY scope" if len(selected) == total
                else "bounded window; remaining IDs not ranked")
    return (f"graph rank observation: {len(selected)}/{total} eligible ordinary unowned READY "
            f"({coverage}); query order: {', '.join(names)}; "
            "consumed as refill in-lane order (unranked tail keeps priority order); "
            "no dispatch/admission or global-order claim"), order


def sweep(root, ready, store, *, log=print, reader=None, now=None):
    """At most one attempt per five minutes, including failed/UNKNOWN reads.

    The ledger is an attempt clock, not a successful-proof receipt. The caller
    isolates every error here from independently established P0 notifications.
    """
    if deployment_default(root, "SHANTY_BACKLOG_PICKUP") != "1":
        return
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("rank observation clock UNKNOWN")
    stamp = now.timestamp()
    path = Path(root) / "notify" / LEDGER
    try:
        previous = json.loads(path.read_text())
    except FileNotFoundError:
        previous = {}
    if not isinstance(previous, dict):
        raise ValueError("rank observation attempt clock UNKNOWN")
    if previous:
        at = previous.get("at")
        if type(at) not in (int, float) or not math.isfinite(at) or at > stamp:
            raise ValueError("rank observation attempt clock UNKNOWN")
        if stamp - at < INTERVAL:
            return
    selected, total = scope(ready, now=now)
    # Reserve the attempt BEFORE I/O; a crash or refusal never creates a poll loop.
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {"at": stamp})
    target = path.parent / ORDER
    try:
        proof = store() if selected else None
        line, order = observation(root, selected, total, proof, now=now, reader=reader)
        if order:
            record = {"at": stamp, "order": order, "window": len(selected), "total": total}
            if seeds_reader.split():
                record["routed"] = True
            write_json_atomic(target, record)
        else:
            target.unlink(missing_ok=True)
    except BaseException:
        # UNKNOWN is not an order: refill must fall back to today's order.
        target.unlink(missing_ok=True)
        raise
    log(line)


def consumed_order(root, *, now=None):
    """The last validated query order, or None (fallback) with the reason.

    Never raises: a missing, stale, future or malformed record is UNKNOWN and
    the caller keeps today's order. It is never an empty candidate list.
    """
    stamp = (now or datetime.now(timezone.utc)).timestamp()
    try:
        record = json.loads((Path(root) / "notify" / ORDER).read_text())
    except FileNotFoundError:
        return None, "no current graph rank"
    except (OSError, ValueError) as exc:
        return None, f"graph rank UNKNOWN ({type(exc).__name__})"
    at = record.get("at") if isinstance(record, dict) else None
    order = record.get("order") if isinstance(record, dict) else None
    if (type(at) not in (int, float) or not math.isfinite(at) or at > stamp
            or record.get("routed", False) is not seeds_reader.split()
            or not isinstance(order, list) or not order
            or not all(isinstance(i, str) and i for i in order)
            or len(set(order)) != len(order) or len(order) > MAX_CANDIDATES):
        return None, "graph rank UNKNOWN (malformed record)"
    if stamp - at > ORDER_MAX_AGE:
        return None, f"graph rank stale ({stamp - at:.0f}s)"
    return order, f"graph rank {QUERY} {len(order)} ranked, {stamp - at:.0f}s old"
