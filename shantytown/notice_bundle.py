"""Durable recipient queues shared by prompt hooks, job endings and the reaper."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import re
import sys
import time
import uuid


@dataclass(frozen=True)
class Policy:
    agents: tuple[str, ...] = ()
    minutes: int = 30
    count: int = 10


def parse(path, table):
    from .config import ConfigError
    agents = table.get("agents", [])
    minutes, count = table.get("minutes", 30), table.get("count", 10)
    if (set(table) - {"agents", "minutes", "count"}
            or not isinstance(agents, list)
            or any(not isinstance(a, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,63}", a)
                   for a in agents)
            or any(type(n) is not int or n <= 0 for n in (minutes, count))):
        raise ConfigError(f"{path}: notice_bundle expects agents and positive integer minutes and count")
    return Policy(tuple(agents), minutes, count)


TRACKER_TIMEOUT = 5


def read_item(root, item):
    from contextvars import copy_context
    from queue import Queue
    from threading import Thread
    from types import SimpleNamespace
    from .cli import _raw_tracker
    from .br import BrTracker, show
    from .files import FilesTracker
    from .work_item import opaque_id

    opaque_id(item)
    # Store verification and multi-store lookups can take several subprocesses.
    # Bound the hook's total wait even when an individual read hangs.
    answer = Queue()

    def lookup():
        try:
            tracker = _raw_tracker(SimpleNamespace(root=root, backend=None))
            if isinstance(tracker, BrTracker):
                tracker.timeout = min(tracker.timeout, TRACKER_TIMEOUT)
                answer.put(show(tracker, item))
            elif isinstance(tracker, FilesTracker):
                answer.put(json.loads(tracker._path(item).read_text()))
            else:
                answer.put(None)
        except (Exception, SystemExit):
            answer.put(None)

    Thread(target=copy_context().run, args=(lookup,), daemon=True).start()
    return answer.get(timeout=TRACKER_TIMEOUT)


def routine(root, item, now, *, record=None, recorded=True, lost=False):
    """Read raw fields because display defaults can hide an unknown priority."""
    try:
        row = read_item(root, item)
        if not row:
            return False
        priority = row["priority"]
        if row["id"] != item or type(priority) is not int or not 0 <= priority <= 4:
            return False
        # An explicit empty field is a known absence. A missing field is unreadable.
        if row["due_at"] not in (None, ""):
            due = datetime.fromisoformat(row["due_at"])
            if due.tzinfo is None or (priority != 0 and now <= due.timestamp() <= now + 7200):
                return False
        if priority == 0:
            # Deadline alerts run separately. Only a clean result can wait.
            from .job_evidence import requires_alert_evidence
            return (record is not None and recorded is True and not lost
                    and record["result"]["verdict"] in ("done", "approve")
                    and not needs_decision(record, recorded)
                    and not requires_alert_evidence(record)
                    and ("landing" not in record or record["landing"]["state"] in
                         ("merged", "enqueued", "auto-merge")))
        if record is not None:
            from .job_evidence import authorship_failure, requires_alert_evidence
            if (not recorded or authorship_failure(record) or requires_alert_evidence(record)
                    or record.get("review_capped")):
                return False
            if priority == 1 and record["result"]["verdict"] in ("blocked", "failed"):
                return replaced(root, record)
        return not (priority == 1 and lost)
    except (Exception, SystemExit):
        return False


def replaced(root, record):
    from . import ephemeral as eph
    try:
        if record.get("pr") and not record.get("repo"):
            return False
        target = ("item", "job", "forge", "repo", "pr", "head")
        return any(not other.get("result")
                   and all(other.get(k) == record.get(k) for k in target)
                   and (other.get("name") or other.get("id")) != (record.get("name") or record.get("id"))
                   for other in eph.live(root) + eph.tickets(root, strict=True))
    except Exception:
        return False


def database(root):
    return Path(root) / "notice-bundles.sqlite3"


def connect(root, *, timeout=2):
    import sqlite3
    db = sqlite3.connect(database(root), timeout=timeout)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS notices (
            id TEXT PRIMARY KEY, recipient TEXT, kind TEXT, heading TEXT, line TEXT,
            created REAL, urgent INTEGER, state TEXT DEFAULT 'pending',
            destination TEXT, batch TEXT, channel TEXT, attempted REAL, late INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS waiting ON notices(state, recipient, created);
        CREATE TABLE IF NOT EXISTS refill (
            recipient TEXT PRIMARY KEY, notice TEXT, level INTEGER DEFAULT 1, prior INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS refill_inflight (
            notice TEXT PRIMARY KEY, recipient TEXT, level INTEGER, prior INTEGER
        );
        CREATE TABLE IF NOT EXISTS reminders (batch TEXT PRIMARY KEY, reported_in TEXT);
        CREATE TABLE IF NOT EXISTS pane_recovery (
            batch TEXT PRIMARY KEY, claim TEXT, attempted REAL, confirmed INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS pane_receipts (
            batch TEXT PRIMARY KEY, destination TEXT, fingerprint TEXT UNIQUE,
            session TEXT, received REAL
        );
        CREATE INDEX IF NOT EXISTS delivery ON notices(batch, state);
        CREATE INDEX IF NOT EXISTS uncertain ON notices(recipient, batch) WHERE state='UNKNOWN';
        CREATE VIEW IF NOT EXISTS counters AS
            SELECT recipient, kind, count(distinct CASE WHEN channel='pane' AND state='sent'
                THEN batch END) AS wakes, sum(1-urgent) AS bundled, sum(urgent) AS immediate,
                sum(state='UNKNOWN') AS unknown, sum(state='pending') AS pending
            FROM notices GROUP BY recipient, kind;
    """)
    return db


def bundle_entries(rows):
    # The stop line identifies the lead and item. Keep the original rows for
    # the age threshold, delivery receipts and per-notice counters.
    groups = {}
    for row in rows:
        key = row["line"] if row["kind"] == "stop" else row["id"]
        groups.setdefault((row["kind"], key), []).append(row)
    for group in groups.values():
        line = group[0]["line"]
        if len(group) > 1:
            last = datetime.fromtimestamp(group[-1]["created"], timezone.utc).isoformat()
            line += f" ({len(group)}x, last {last})"
        yield group[0]["heading"], line


def render(bundle, late):
    lines = ["Overdue notice bundle" if late else "Crew notices"]
    for heading in ("Needs a decision", "Approved", "Done"):
        entries = [line for section, line in bundle if section == heading]
        if entries:
            lines.append(heading)
            lines.extend(entries)
    return "\n".join(lines)


def reminders(db, recipient, now, *, turn):
    # A claim can outlive its sender. Only a confirmed carrier retires a reminder.
    earlier = db.execute("""
        SELECT n.* FROM notices AS n
        WHERE recipient=? AND state='UNKNOWN' AND attempted<=?
          AND (channel!='pane' OR (? AND NOT EXISTS (
              SELECT 1 FROM pane_recovery AS p WHERE p.batch=n.batch
              AND (p.confirmed OR p.attempted>?))))
          AND NOT EXISTS (
              SELECT 1 FROM pane_receipts AS receipt WHERE receipt.batch=n.batch
              AND receipt.destination=n.destination AND receipt.session IS NOT NULL)
          AND NOT EXISTS (
              SELECT 1 FROM reminders AS r JOIN notices AS carrier ON carrier.batch=r.reported_in
              WHERE r.batch=n.batch AND carrier.state='sent')
        ORDER BY attempted, rowid""", (recipient, now - 120, turn, now - 120))
    items = {}
    for row in earlier:
        items.setdefault((row["batch"], row["attempted"]), []).append(row)
    summaries = {}
    panes = {}
    for (previous, attempted), rows in items.items():
        when = datetime.fromtimestamp(attempted, timezone.utc).isoformat()
        prefix = f"earlier bundle of {len(rows)} entries not confirmed at {when}:"
        if rows[0]["channel"] == "pane":
            panes[previous] = prefix + "\n" + render(list(bundle_entries(rows)), False)
        else:
            summaries[previous] = prefix + " " + ", ".join(row["line"].split()[0] for row in rows)
    return summaries, panes


def _settle(db, recipient, batch, sent):
    """Record a known pane outcome inside the caller's transaction."""
    for attempt in db.execute("""SELECT * FROM refill_inflight WHERE notice IN
                                 (SELECT id FROM notices WHERE batch=?)""", (batch,)).fetchall():
        if not sent:
            # A second escalation may itself still be awaiting a receipt.
            args = (attempt["prior"], recipient, attempt["level"])
            db.execute("UPDATE refill_inflight SET prior=? WHERE recipient=? AND prior=?", args)
            db.execute("UPDATE refill SET prior=? WHERE recipient=? AND prior=?", args)
            db.execute("""UPDATE refill SET level=? WHERE recipient=? AND level=?
                          AND notice IS NULL""", args)
        db.execute("DELETE FROM refill_inflight WHERE notice=?", (attempt["notice"],))
    if not sent:
        db.execute("DELETE FROM pane_receipts WHERE batch=? AND session IS NULL", (batch,))
        # Recovery cannot withdraw an in-flight UNKNOWN. On definite
        # failure discard it if another low period now owns the latch.
        db.execute("""DELETE FROM notices WHERE batch=? AND kind IN ('refill','planner_refill')
                      AND NOT EXISTS (SELECT 1 FROM refill
                          WHERE recipient=notices.recipient AND notice=notices.id)""", (batch,))
    db.execute("UPDATE notices SET state=? WHERE batch=?", ("sent" if sent else "pending", batch))


def deliver(db, policy, recipient, destination, send, now, *, turn=False, urgent_id=None, startup=False, root=None):
    # Commit the ambiguous state BEFORE crossing the pane boundary. A kill
    # after typing and before receipt must never turn into an automatic replay.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if startup:
            # Wake immediately on the leading edge. Concurrent endings join
            # the next turn or sweep, including after a confirmed non-send.
            if db.execute("""SELECT 1 FROM notices WHERE recipient=? AND kind='startup'
                             AND attempted>? LIMIT 1""", (recipient, now - 60)).fetchone():
                return
            rows = db.execute("""SELECT * FROM notices WHERE recipient=? AND kind='startup'
                                 AND state='pending' ORDER BY created, rowid""", (recipient,)).fetchall()
        else:
            rows = db.execute("""SELECT * FROM notices WHERE recipient=? AND state='pending'
                                 AND (? OR (urgent=1 AND id=?) OR (urgent=0 AND ? IS NULL))
                                 ORDER BY urgent DESC, created, rowid""",
                              (recipient, turn, urgent_id, urgent_id)).fetchall()
        if startup or turn:
            from .events import FilesEvents
            events = FilesEvents(Path(root) / "events")
            consumed = {r["id"] for r in rows if r["kind"] == "startup"
                        and not events.pending_key(recipient, r["id"])}
            db.executemany("UPDATE notices SET state='consumed' WHERE id=?",
                           [(key,) for key in consumed])
            rows = [r for r in rows if r["id"] not in consumed]
        if not rows and not turn:
            return
        # A down planner may report to the administrator, who already
        # receives a separate escalation. Keep the planning request local.
        if destination != recipient:
            rows = [row for row in rows if row["kind"] != "planner_refill"]
            if not rows:
                return
        bundle = list(bundle_entries(rows))
        if (not startup and not turn and urgent_id is None and recipient in policy.agents
                and len(bundle) < policy.count and now - rows[0]["created"] < policy.minutes * 60):
            return
        late = bool(rows) and not rows[0]["late"] and now - rows[0]["created"] > policy.minutes * 120
        batch = uuid.uuid4().hex
        summaries, panes = reminders(db, recipient, now, turn=turn)
        if not rows and not panes:
            return
        # A turn can carry evidence without any new notices. Claim it separately
        # so concurrent hooks cannot both emit it, even without a carrier row.
        db.executemany("INSERT OR REPLACE INTO pane_recovery (batch,claim,attempted) VALUES (?,?,?)",
                       [(previous, batch, now) for previous in panes])
        parts = [render(bundle, late), *summaries.values()] if rows else []
        body = "\n".join([*parts, *panes.values()])
        if not turn:
            # Two events can render identically. Bind the complete prompt to
            # this attempt before the hook can race the pane return.
            from .attribution import ST_JOB_RESULT, attribute
            body = body.replace("\n", f"\n[notice {batch}]\n", 1)
            fingerprint = hashlib.sha256(attribute(body, ST_JOB_RESULT).encode()).hexdigest()
            db.execute("""INSERT INTO pane_receipts (batch,destination,fingerprint)
                          VALUES (?,?,?)""", (batch, destination, fingerprint))
        db.executemany("""UPDATE notices SET state='UNKNOWN', destination=?, batch=?,
                          channel=?, attempted=?, late=max(late,?) WHERE id=?""",
                       [(destination, batch, "turn" if turn else "pane", now, late, r["id"])
                        for r in rows])
    if late:
        print(f"notice_bundle: overdue for {recipient} ({batch})", file=sys.stderr)
    try:
        result = send(destination, body)
    except Exception:
        result = None
    if result is None:
        print(f"notice_bundle: delivery UNKNOWN for {recipient} ({batch})", file=sys.stderr)
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if panes:
            if result:
                db.executemany("UPDATE pane_recovery SET confirmed=1 WHERE batch=?",
                               [(previous,) for previous in panes])
            else:
                db.execute("DELETE FROM pane_recovery WHERE claim=? AND NOT confirmed", (batch,))
        if result and rows:
            db.executemany("INSERT OR REPLACE INTO reminders VALUES (?,?)",
                           [(previous, batch) for previous in summaries])
        _settle(db, recipient, batch, result)
    return result


def startup(root, db, policy, recipient, wake, now):
    from . import halt
    if wake is not None and halt.active(root) is None:
        deliver(db, policy, recipient, recipient, wake, now, startup=True, root=root)


def dispatch(root, db, policy, recipient, routes, now):
    from . import halt
    from .stopped import FilesStops
    cards, up, wake = routes
    destination = recipient
    if cards and up:
        card = cards(recipient)
        if card and (FilesStops(Path(root) / "stopped").get(recipient) or not up(card)):
            destination = card.reports_to or recipient
    if halt.active(root) is not None or wake is None:
        return
    # Snapshot IDs so a confirmed non-send cannot starve another urgent row
    # or an aged routine bundle. Each claim still rechecks pending under lock.
    urgent = db.execute("""SELECT id FROM notices WHERE recipient=? AND state='pending'
                           AND urgent=1 AND kind!='startup' ORDER BY created, rowid""", (recipient,)).fetchall()
    for row in urgent:
        deliver(db, policy, recipient, destination, wake, now, urgent_id=row["id"])
    deliver(db, policy, recipient, destination, wake, now)


def submit(root, policy, routes, recipient, key, kind, heading, line, item, *,
           record=None, recorded=True, lost=False):
    now = time.time()
    urgent = kind != "stop" and not routine(
        root, item, now, record=record, recorded=recorded, lost=lost)
    with closing(connect(root)) as db:
        with db:
            db.execute("""INSERT OR IGNORE INTO notices
                          (id,recipient,kind,heading,line,created,urgent) VALUES(?,?,?,?,?,?,?)""",
                       (key, recipient, kind, heading, " ".join(line.split()), now, urgent))
        try:
            dispatch(root, db, policy, recipient, routes, now)
        except Exception as exc:
            # The queue owns this key now. Falling back to a second transport
            # could repeat a submission whose final receipt failed.
            print(f"notice_bundle: {key} UNKNOWN ({type(exc).__name__})", file=sys.stderr)


def _refill_planner(root, cfg, files, admin):
    from .stopped import FilesStops
    from .tier import find_role_recipient

    if cfg.triage_recipient_role == "administrator":
        return None
    try:
        name = find_role_recipient(files, cfg.triage_recipient_role)
        if name == admin or name not in cfg.notice_bundle.agents:
            return None
        card = files.get(name)
        if (card.host in (None, cfg.host_name) and not card.retired
                and name not in cfg.ephemeral.paused_agents
                and not FilesStops(root / "stopped").get(name)):
            return name
    except Exception as exc:
        print(f"notice_bundle: refill planner UNKNOWN ({type(exc).__name__})", file=sys.stderr)
    return None


def pool_refill(root, cfg):
    """Observe only real drains. Never wait for another drain or dispatch a wake."""
    import fcntl
    from . import ephemeral as eph, stop_pool
    from .cli import _spawn_administrator
    from .files import FilesRegistry

    try:
        if not cfg.notice_bundle.agents or not cfg.ephemeral.declared or cfg.ephemeral.max_agents <= 0:
            return
        files = FilesRegistry(root / "crew")
        admin, _ = _spawn_administrator(files, cfg)
        # Set a shared dirty bit before competing for the lock. Clear it
        # before sampling and check it AFTER unlock so even a drain racing
        # the handoff either becomes the reader or signals a fresh pass.
        with eph._lock_file(root, ".refill.lock") as lock:
            fd = lock.fileno()
            os.pwrite(fd, b"1", 0)
            while os.fstat(fd).st_size:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                os.ftruncate(fd, 0)
                try:
                    now = time.time()
                    reading = stop_pool.refill_line(root, cfg, now)
                    if reading is not None:
                        planner = _refill_planner(root, cfg, files, admin) if reading.short else None
                        requests = {}
                        if reading.line and admin in cfg.notice_bundle.agents:
                            requests[admin] = ("refill", reading.line)
                        if planner:
                            requests[planner] = ("planner_refill", reading.line + (
                                " Prioritize and rank ready work. Check existing tickets, then create"
                                " and submit independent ready Seeds hauls to maintain 3 eligible"
                                " successors. Respect P0-only slots and holds."))
                        if requests or database(root).exists():
                            with closing(connect(root, timeout=0)) as db:
                                _refill_transition(db, requests, reading.level, now)
                except Exception as exc:
                    print(f"notice_bundle: pool refill UNKNOWN ({type(exc).__name__})", file=sys.stderr)
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
    except Exception as exc:
        print(f"notice_bundle: pool refill UNKNOWN ({type(exc).__name__})", file=sys.stderr)


def _refill_transition(db, requests, admin_level, now, *, withdraw=True):
    from .stop_pool import RefillLevel

    # One snapshot governs both recipients. Withdraw obsolete pending work
    # on recovery or role change without disturbing an in-flight receipt.
    with db:
        db.execute("BEGIN IMMEDIATE")
        for recipient, notice in db.execute("SELECT recipient, notice FROM refill").fetchall():
            if withdraw and recipient not in requests:
                db.execute("DELETE FROM notices WHERE state='pending' AND id=?", (notice,))
                db.execute("DELETE FROM refill_inflight WHERE recipient=?", (recipient,))
                db.execute("DELETE FROM refill WHERE recipient=?", (recipient,))

        # Upgrade old latches under the writer lock. Only the minimum warning
        # is known for a legacy delivery, so it must not mask idle capacity.
        if "level" not in {r["name"] for r in db.execute("PRAGMA table_info(refill)")}:
            db.execute("ALTER TABLE refill ADD COLUMN level INTEGER DEFAULT 1")
            db.execute("ALTER TABLE refill ADD COLUMN prior INTEGER DEFAULT 0")

        for recipient, (kind, line) in requests.items():
            # Only the administrator escalates as slots open during a shortage.
            level = admin_level if kind == "refill" else RefillLevel.LOW_BUFFER
            latch = db.execute("""SELECT notice, level, prior, state FROM refill
                                  LEFT JOIN notices ON notices.id=refill.notice
                                  WHERE refill.recipient=?""", (recipient,)).fetchone()
            # A pending escalation can recede before its turn. Remember the level
            # already attempted so we never send the earlier warning again.
            prior = latch["level"] if latch else RefillLevel.HEALTHY
            if latch and latch["state"] == "pending":
                prior = latch["prior"]
                if level > prior:
                    db.execute("UPDATE notices SET kind=?, line=? WHERE id=?", (kind, line, latch["notice"]))
                    db.execute("UPDATE refill SET level=? WHERE recipient=?", (level, recipient))
                else:
                    db.execute("DELETE FROM notices WHERE id=?", (latch["notice"],))
                    db.execute("UPDATE refill SET notice=NULL, level=prior WHERE recipient=?", (recipient,))
                continue
            if level <= prior:
                continue

            # An escalation can overtake a sender before its receipt arrives.
            # Keep its identity so only that period can roll back a definite miss.
            if latch and latch["state"] == "UNKNOWN":
                db.execute("INSERT OR IGNORE INTO refill_inflight VALUES (?,?,?,?)",
                           (latch["notice"], recipient, latch["level"], latch["prior"]))

            # Sent and UNKNOWN batches retain their original line and receipt.
            key = "refill:" + uuid.uuid4().hex
            db.execute("""INSERT OR REPLACE INTO refill (recipient,notice,level,prior)
                          VALUES(?,?,?,?)""", (recipient, key, level, prior))
            db.execute("""INSERT INTO notices (id,recipient,kind,heading,line,created,urgent)
                          VALUES(?,?,?,'Needs a decision',?,?,0)""",
                       (key, recipient, kind, line, now))


def wake_idle(root, cfg, recipient, body, send):
    """Compete with sweep and turn for just this recipient's idle escalation.

    The last job exit and the next drain describe the same empty pool. Without
    one shared claim the administrator is woken once by each of them.
    """
    from .attribution import ST_JOB_RESULT, attribute
    from .stop_pool import RefillLevel, refill_line

    now = time.time()
    reading = refill_line(root, cfg, now)
    if not reading or reading.level != RefillLevel.IDLE:
        return
    batch = uuid.uuid4().hex
    # Successive requests can read the same. The batch keeps each receipt apart.
    text = f"{body} [notice {batch}]"
    fingerprint = hashlib.sha256(attribute(text, ST_JOB_RESULT).encode()).hexdigest()
    with closing(connect(root)) as db:
        # Only the drain knows whether the planner still needs its own request.
        _refill_transition(db, {recipient: ("refill", reading.line)}, reading.level, now,
                           withdraw=False)
        with db:
            # A pending warning can recede, be replaced, or reach a pane
            # between observation and claim. Never take a lesser warning.
            if not db.execute("""UPDATE notices SET state='UNKNOWN', destination=?,
                                 batch=?, channel='pane', attempted=?, line=?
                                 WHERE state='pending' AND kind='refill' AND id=
                                     (SELECT notice FROM refill WHERE recipient=? AND level=?)""",
                              (recipient, batch, now, body, recipient, RefillLevel.IDLE)).rowcount:
                return
            db.execute("INSERT INTO pane_receipts (batch,destination,fingerprint) VALUES (?,?,?)",
                       (batch, recipient, fingerprint))
        sent = send(text)
        if sent is None:
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not sent:
                db.execute("UPDATE notices SET line=? WHERE batch=?", (reading.line, batch))
            _settle(db, recipient, batch, sent)


def needs_decision(rec, recorded):
    from .job_evidence import authorship_failure
    landing = rec.get("landing")
    return (rec["result"]["verdict"] == "request-changes"
            or rec.get("review_capped") or rec.get("lifecycle_refusal")
            or (landing is not None and (not isinstance(landing, dict)
                                         or landing.get("state") in ("unproved", "elsewhere", "held")))
            or not recorded or bool(authorship_failure(rec)))


def result(root, policy, routes, recipient, rec, recorded):
    from .ephemeral import held_changes, reported_pr_head
    from .job_evidence import authorship_failure
    verdict = rec["result"]["verdict"]
    repo, pr, head = reported_pr_head(rec)
    target = f"{repo}#{pr}" if pr else "PR —"
    failure = verdict in ("blocked", "failed")
    decision = needs_decision(rec, recorded)
    heading = "Needs a decision" if decision or failure else "Approved" if verdict == "approve" else "Done"
    line = f"{rec['item']} {target} {rec['name']} {verdict}"
    if authorship_failure(rec):
        line += " (authorship UNKNOWN)"
    if rec.get("review_capped"):
        line += " (review cap reached)"
    if held := held_changes(rec):
        line += f" ({held})"
    if evidence := (rec.get("report_evidence") or {}).get("item"):
        if recorded:
            line += f" evidence {evidence}"
    if not recorded:
        line += " (item record UNKNOWN, inspect ledger)"
    event = [recipient, rec["name"], rec["item"], repo, pr, head, rec["result"],
             rec.get("landing"), rec.get("lifecycle_refusal"), heading, line]
    identity = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
    submit(root, policy, routes, recipient, f"result:{rec['name']}:{identity}", "result", heading,
           line, rec["item"], record=rec, recorded=recorded)


def has_result(root, name) -> bool:
    """Whether any recipient's bundle holds this job's result, sent or waiting."""
    if not database(root).exists():
        return False
    prefix = f"result:{name}:"
    with closing(connect(root)) as db:
        return db.execute("SELECT 1 FROM notices WHERE substr(id,1,?)=? LIMIT 1",
                          (len(prefix), prefix)).fetchone() is not None


def sweep(root, policy, routes):
    try:
        with closing(connect(root)) as db:
            for row in db.execute("SELECT DISTINCT recipient FROM notices WHERE state='pending'").fetchall():
                try:
                    startup(root, db, policy, row[0], routes[2], time.time())
                    dispatch(root, db, policy, row[0], routes, time.time())
                except Exception as exc:
                    print(f"notice_bundle: {row[0]} UNKNOWN ({type(exc).__name__})", file=sys.stderr)
    except Exception as exc:
        print(f"notice_bundle: sweep UNKNOWN ({type(exc).__name__})", file=sys.stderr)


def prompt_receipt(stream):
    """Only an entire attributed wake can witness receipt. Never store prompt text."""
    try:
        raw = stream.read(65537)
        if len(raw) > 65536:
            return
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("hook_event_name") != "UserPromptSubmit":
            return
        session, prompt = payload.get("session_id"), payload.get("prompt")
        if (isinstance(session, str) and re.fullmatch(r"[\w.:-]{1,256}", session)
                and isinstance(prompt, str)):
            # The pane adapter substitutes line separators to avoid extra submits.
            return session, hashlib.sha256(prompt.replace("\u2028", "\n").encode()).hexdigest()
    except (ValueError, OSError, RecursionError):
        return


def on_turn(root, me, emit, *, receipt=None):
    if not root or not database(root).exists():
        return
    from .config import load_or_default
    try:
        cfg, error = load_or_default(root)
        if not error and me in cfg.notice_bundle.agents:
            with closing(connect(root)) as db:
                now = time.time()
                if receipt:
                    session, fingerprint = receipt
                    with db:
                        db.execute("""UPDATE pane_receipts SET session=?, received=?
                                      WHERE destination=? AND fingerprint=? AND session IS NULL""",
                                   (session, now, me, fingerprint))
                return deliver(db, cfg.notice_bundle, me, me, emit, now, turn=True, root=root)
    except Exception as exc:
        print(f"notice_bundle: turn UNKNOWN ({type(exc).__name__})", file=sys.stderr)


def main():
    import argparse
    import os
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()

    def emit(_, text):
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                "additionalContext": text}}), flush=True)
        return True

    on_turn(args.root, os.environ.get("SHANTY_AGENT"), emit, receipt=prompt_receipt(sys.stdin))


def lead_stop(root, reg, panes, me, to, item):
    from .config import load_or_default
    from .deployment import local_host
    from types import SimpleNamespace
    try:
        cfg, error = load_or_default(root)
        if error or to not in cfg.notice_bundle.agents or reg.get(me).role != "lead":
            return False
        host = getattr(reg.get(to), "host", None)
        if host and local_host(root) != host:
            return False  # Keep the remote inbox relay.
        from .cli import _spawn_result_route
        routes = _spawn_result_route(SimpleNamespace(root=root), panes)
        submit(root, cfg.notice_bundle, routes, to, "stop:" + uuid.uuid4().hex,
               "stop", "Done", f"{item or '?'} PR — {me} stopped", item)
        return True
    except (Exception, SystemExit) as exc:
        print(f"notice_bundle: stop UNKNOWN ({type(exc).__name__})", file=sys.stderr)
        return False

def stop_turn(root, me, run):
    """Append to a lead's existing block, never manufacture another turn."""
    import io
    from contextlib import redirect_stdout
    out = io.StringIO()
    with redirect_stdout(out):
        status = run()
    raw = out.getvalue()
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    emitted = False

    def emit(_, text):
        nonlocal emitted
        print(json.dumps({**payload, "reason": payload["reason"] + "\n\n" + text}), flush=True)
        emitted = True
        return True

    if (isinstance(payload, dict) and payload.get("decision") == "block"
            and isinstance(payload.get("reason"), str)):
        on_turn(root, me, emit)
    if not emitted:
        print(raw, end="", flush=True)
    return status


if __name__ == "__main__":
    main()
