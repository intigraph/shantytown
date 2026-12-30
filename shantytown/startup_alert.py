"""Terminal startup incidents survive requester delivery and controller restarts.

# arming: library; job endings, queue drops and the existing reap pass.
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import re
import sys
import time

from . import ephemeral as eph, launch_failures, lost_starts, notice_bundle
from .events import FilesEvents
from .tier import Reason


def directory(root):
    return lost_starts.directory(root) / "pending"


def _identity(value):
    return value if isinstance(value, str) and eph._ITEM.fullmatch(value) else "unknown"


def stage(root, rec, reason, now, *, crashed=False, grant=False):
    """Return False for exclusions, None for a retryable storage failure."""
    if re.search("already has a (task job|review)", reason):
        return False
    try:
        source = _identity(rec.get("name") or rec.get("id"))
        item = _identity(rec.get("item"))
        job = _identity(rec.get("job"))
        stage, _ = launch_failures.classify(reason)
        category = stage if stage != "unknown" else lost_starts.classify(reason, crashed=crashed)
        # Names return to the pool. A ticket, in contrast, drops only once.
        attempt = f"{source}.{rec.get('spawned_at') or now}" if rec.get("name") else source
        path = directory(root) / (_identity(attempt) + ".json")
        if grant:
            category = "grant only, outcome UNKNOWN"
        line = (f"{item} {job} {source} startup failed ({category}). "
                "Check st agent spawn --list for recovery before requeueing.")
        eph._write_record(root, path, dict(source=source, item=item, line=line,
                                          administrator=rec.get("administrator"), created=now, grant=grant))
        return True
    except Exception as exc:
        print(f"startup incident NOT saved ({type(exc).__name__})", file=sys.stderr)
        return None


def stage_job(root, rec):
    """Use the recorded attempt even when another ending supplies a new story."""
    result = rec["result"]
    staged = stage(root, rec, result["summary"].split("\n", 1)[0], result["at"],
                   crashed=result["cause"] != "launch refused")
    if staged is not False:
        # Administrator delivery belongs to the incident even during an outage.
        rec["startup_incident"] = True
    if staged is None:
        rec["startup_retry"] = True
    else:
        rec.pop("startup_retry", None)


def retry_jobs(root):
    """Teardown can finish before the pending directory becomes writable."""
    for job in eph.records(root, only=lambda rec: rec.get("startup_retry")):
        try:
            with eph.lock(root):
                rec = eph.read(root, job["name"])
                if rec and rec.get("startup_retry"):
                    stage_job(root, rec)
                    if not rec.get("startup_retry"):
                        eph.write(root, rec)
        except Exception as exc:
            print(f"startup incident retry pending ({type(exc).__name__})", file=sys.stderr)


def retry_drop(root, ticket):
    """The dropped ticket owns the incident until staging succeeds."""
    try:
        with eph.lock(root):
            path = eph.queue_dir(root) / "dropped" / eph._ticket_path(root, ticket["id"]).name
            saved = eph._read_record(root, path, trusted=True)
            if saved.get("startup_retry") and stage(root, saved, saved["reason"], saved["dropped_at"]):
                del saved["startup_retry"]
                eph._write_record(root, path, saved)
    except Exception as exc:
        print(f"startup incident retry pending ({type(exc).__name__})", file=sys.stderr)


def _publish(root, db, path, cfg):
    from .cli import _spawn_administrator
    from .files import FilesRegistry

    try:
        row = eph._read_record(root, path, trusted=True)
    except FileNotFoundError:
        return  # Another drain already transferred custody.
    admin = row["administrator"]
    if not admin:
        admin, _ = _spawn_administrator(FilesRegistry(Path(root) / "crew"), cfg)
    if not admin:
        raise LookupError("administrator unknown")
    key = "startup:" + path.stem
    reason = Reason.LAUNCH_LOST if row.get("grant") else Reason.STARTUP_FAILED
    event = FilesEvents(Path(root) / "events").persist(
        to=admin, frm=row["source"], reason=reason.value, rose=True,
        item=row["item"], item_status=None, detail=row["line"], key=key)
    # Both stores accept a stable key, even after consumption. A crash between
    # writes can complete the transfer without reopening a delivered incident.
    with db:
        db.execute("""INSERT OR IGNORE INTO notices
                      (id,recipient,kind,heading,line,created,urgent)
                      VALUES(?,?,'startup','Needs a decision',?,?,1)""",
                   (key, event.to, row["line"], row["created"]))
    path.unlink(missing_ok=True)


def flush(root, wake):
    """Outside the ledger lock, transfer a burst before claiming its first wake."""
    from . import config
    try:
        paths = list(directory(root).glob("*.json"))
        if not paths:
            return
        cfg, error = config.load_or_default(Path(root))
        if error:
            raise ValueError("configuration unknown")
        with closing(notice_bundle.connect(root)) as db:
            for path in paths:
                try:
                    _publish(root, db, path, cfg)
                except Exception as exc:
                    print(f"startup incident pending ({type(exc).__name__})", file=sys.stderr)
            for row in db.execute("""SELECT DISTINCT recipient FROM notices
                                     WHERE state='pending' AND kind='startup'""").fetchall():
                notice_bundle.startup(root, db, cfg.notice_bundle, row[0], wake, time.time())
    except Exception as exc:
        print(f"startup incident delivery UNKNOWN ({type(exc).__name__})", file=sys.stderr)


def unresolved(root, recipient):
    """Startup wakes bypass inbox custody. A consumed event ends the incident
    even if a killed sender left its pane receipt permanently ambiguous.
    """
    path = notice_bundle.database(root)
    if not path.exists():
        return False
    events = FilesEvents(Path(root) / "events")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        rows = db.execute("""SELECT id FROM notices WHERE recipient=? AND kind='startup'
                             AND state IN ('pending','UNKNOWN')
                             AND NOT EXISTS (SELECT 1 FROM pane_recovery
                                             WHERE batch=notices.batch AND confirmed)""",
                          (recipient,))
        return any(events.pending_key(recipient, key) for key, in rows)
