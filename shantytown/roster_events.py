"""Opt-in local roster journal. Only committed lifecycle edges wake the producer."""
from __future__ import annotations

from contextlib import closing, contextmanager
from contextvars import ContextVar
import fcntl
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

from .files import FilesRegistry
from .tmux import Tmux, declared_socket

EVENT = "shantytown.roster.v1"
MAX_BYTES = 64 * 1024
MAX_PENDING = 256
MAX_CARDS = 256
_wakeup = ContextVar("roster_wakeup", default=None)


@contextmanager
def delivery_wakeups(root, schedule):
    """Bind a trusted one-shot scheduler to this writer, scoped to one root."""
    token = _wakeup.set((Path(root).resolve(), schedule))
    try:
        yield
    finally:
        _wakeup.reset(token)


def _wake(root):
    binding = _wakeup.get()
    if binding and binding[0] == Path(root).resolve():
        due = status(root)["next_due"]
        if due is not None:
            binding[1](due)



def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", value):
        raise ValueError("invalid roster identifier")
    return value


def _local(root, host):
    # Missing or unreadable sources must never synthesize a mass exit.
    registry = FilesRegistry(root / "crew")
    cards = []
    for path in registry.root.iterdir():
        if path.suffix == ".json":
            card = registry.get(_identifier(path.stem))
            if card.host is None or _identifier(card.host) == host:
                cards.append(card)
                if len(cards) > MAX_CARDS:
                    raise ValueError("roster overflow")
    try:
        cycles = json.loads((root / "notify/cycle-requests.json").read_text())
    except FileNotFoundError:
        cycles = {}
    if not isinstance(cycles, dict):
        raise ValueError("unknown cycle state")
    sessions = Tmux(socket=declared_socket(root), root=root).roster_sessions()
    rows = {}
    for card in cards:
        if card.retired is True:
            continue
        if card.retired is not None and type(card.retired) is not bool:
            raise ValueError("unknown retirement")
        name = card.name
        pane = None if card.pane is None else _identifier(card.pane)
        session = sessions.get(pane)
        try:
            (root / "agent-holds" / f"{name}.json").lstat()
            held = True
        except FileNotFoundError:
            held = False
        state = "unknown" if not pane else "up" if session and session[1] else "down"
        rows[name] = dict(role=_identifier(card.role), pane=pane, held=held,
                          reports_to=None if card.reports_to is None else _identifier(card.reports_to),
                          state=state, cycling=name in cycles,
                          birth=session[0] if session else None)
    return rows


def _path(root):
    return Path(root) / "roster-events.sqlite3"


def _connect(root):
    db = sqlite3.connect(_path(root).resolve().as_uri() + "?mode=rw", uri=True)
    db.execute("PRAGMA synchronous=FULL")
    db.row_factory = sqlite3.Row
    return db


def adopt(root, producer, host):
    """Explicit first snapshot. Reopening the same stream cannot reset its cursor."""
    _identifier(producer)
    _identifier(host)
    path = _path(root)
    path.touch(mode=0o600, exist_ok=True)
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS stream (
            id INTEGER PRIMARY KEY CHECK(id=1), producer TEXT, host TEXT, epoch TEXT,
            seq INTEGER, roster TEXT, unknown INTEGER)""")
        db.execute("""CREATE TABLE IF NOT EXISTS pending (
            seq INTEGER PRIMARY KEY, body TEXT, failures INTEGER DEFAULT 0,
            due REAL DEFAULT 0)""")
        db.execute("INSERT OR IGNORE INTO stream VALUES(1,?,?,?,0,'{}',1)",
                   (producer, host, uuid.uuid4().hex))
        row = db.execute("SELECT * FROM stream").fetchone()
        if (row["producer"], row["host"]) != (producer, host):
            raise ValueError("stream identity mismatch")
        if row["seq"]:
            return
    return capture(root, "bootstrap")


_writers = threading.local()
_INTERRUPTED = 2


@contextmanager
def _writer(root):
    # SQLite must release its transaction to make the intent durable. Keep a
    # separate process lock across that commit so repair cannot race a live edge.
    path = _path(root).resolve().with_suffix(".lock")
    active = getattr(_writers, "active", set())
    if path in active:
        raise RuntimeError("nested roster mutation")
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _writers.active = active | {path}
        try:
            yield
        finally:
            _writers.active = active


@contextmanager
def mutation(root, *, launched=None, replaced_pane=None):
    """Fence an external write. An exceptional exit has ambiguous effects."""
    if root is None:
        yield
        return
    try:
        _path(root).lstat()
    except FileNotFoundError:
        if _path(root).with_suffix(".lock").exists():
            raise ValueError("adopted roster journal missing") from None
        yield
        return
    with _writer(root):
        with closing(_connect(root)) as db, db:
            changed = db.execute("UPDATE stream SET unknown=? WHERE unknown=0",
                                 (_INTERRUPTED,))
            if changed.rowcount != 1:
                raise ValueError("roster needs recovery")
        yield
        # A downstream failure cannot safely invite a second launch.
        try:
            event_id = _capture(root, "change", launched, replaced_pane, completing=True)
        except Exception as error:
            print(f"roster events UNKNOWN ({type(error).__name__})", file=sys.stderr)
            return
    if event_id:
        try:
            _wake(root)
        except Exception as error:
            print(f"roster wake UNKNOWN ({type(error).__name__})", file=sys.stderr)


def capture(root, reason, *, launched=None):
    """Only explicit gap reconciliation may retire an interrupted intent."""
    _path(root).lstat()
    with _writer(root):
        event_id = _capture(root, reason, launched)
    if event_id:
        _wake(root)
    return event_id


def _capture(root, reason, launched, replaced_pane=None, *, completing=False):
    if reason not in {"bootstrap", "change", "restart", "gap"}:
        raise ValueError("unsupported roster trigger")
    with closing(_connect(root)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        stream = db.execute("SELECT * FROM stream").fetchone()
        seq = stream["seq"] + 1
        if reason == "bootstrap" and seq != 1:
            return
        interrupted = stream["unknown"] == _INTERRUPTED
        if completing and not interrupted:
            raise ValueError("missing roster intent")
        if interrupted and not completing and reason != "gap":
            raise ValueError("interrupted roster mutation requires gap reconciliation")
        if stream["unknown"] and reason == "change" and not completing:
            raise ValueError("roster needs recovery")
        db.execute("SAVEPOINT observation")
        try:
            old = json.loads(stream["roster"])
            current = _local(Path(root), stream["host"])
            for name, row in current.items():
                previous = old.get(name, {})
                # The same tmux session and birth can hide a replacement.
                reset = (reason == "gap" or name == launched
                         or (replaced_pane is not None and row["pane"] == replaced_pane)
                         or previous.get("pane") != row["pane"]
                         or previous.get("birth") != row["birth"])
                row["instance"] = seq if reset else previous.get("instance", seq)
            snapshot = reason != "change"
            if not snapshot and old == current:
                db.execute("UPDATE stream SET unknown=0")
                return
            if db.execute("SELECT count(*) FROM pending").fetchone()[0] >= MAX_PENDING:
                raise ValueError("roster backlog full")
            changed = {name: {k: v for k, v in row.items() if k != "birth"}
                       for name, row in current.items() if snapshot or old.get(name) != row}
            producer, epoch = stream["producer"], stream["epoch"]
            payload = dict(producer=producer, host=stream["host"], epoch=epoch,
                           sequence=seq, snapshot=snapshot, upsert=changed,
                           removed=sorted(old.keys() - current.keys()))
            event_id = f"{EVENT}:{producer}:{epoch}:{seq}"
            body = _encode(dict(event_id=event_id, type=EVENT, payload=payload))
            if len(body.encode()) > MAX_BYTES:
                raise ValueError("roster event too large")
            db.execute("INSERT INTO pending(seq, body) VALUES(?,?)", (seq, body))
            db.execute("UPDATE stream SET seq=?, roster=?, unknown=0", (seq, _encode(current)))
        except Exception:
            # Keep the writer lock until unknown is durable. A concurrent gap
            # repair must never be overwritten by an older failed observation.
            db.execute("ROLLBACK TO observation")
            db.execute("UPDATE stream SET unknown=1 WHERE unknown=0")
            db.commit()
            raise
    return event_id


def committed(root, *, launched=None):
    # A launch or stop has already succeeded. Never invite a second launch
    # because its downstream notification failed.
    if root is None:
        return
    try:
        if not _path(root).is_file():
            return
        capture(root, "change", launched=launched)
    except Exception as error:
        print(f"roster events UNKNOWN ({type(error).__name__})", file=sys.stderr)


def status(root):
    with closing(_connect(root)) as db:
        return dict(db.execute("""SELECT seq, unknown != 0 AS unknown, unknown = 2 AS interrupted,
            (SELECT count(*) FROM pending) AS backlog,
            (SELECT due FROM pending ORDER BY seq LIMIT 1) AS next_due FROM stream""").fetchone())


def deliver_one(root, send, *, now=time.time):
    """One bounded attempt. Concurrent senders may replay only the same head."""
    with closing(_connect(root)) as db:
        row = db.execute("SELECT * FROM pending ORDER BY seq LIMIT 1").fetchone()
        if row is None or row["due"] > now():
            return False
        try:
            if send(row["body"]) is not True:
                raise ValueError("missing durable receipt")
        except Exception:
            delay = min(300, 2 ** min(row["failures"], 9))
            with db:
                db.execute("UPDATE pending SET failures=failures+1, due=? WHERE seq=?",
                           (now() + delay, row["seq"]))
            raise
        with db:
            db.execute("DELETE FROM pending WHERE seq=?", (row["seq"],))
        return True


def drain(root, send, *, now=time.time, limit=8):
    """Run on a delivery wake. Leave a continuation only for nonempty backlog."""
    if not 1 <= limit <= MAX_PENDING:
        raise ValueError("invalid delivery budget")
    try:
        for _ in range(limit):
            if not deliver_one(root, send, now=now):
                break
    finally:
        _wake(root)


def chaski_sender(executable, emitters, label, state):
    """Build only from trusted local configuration, never from a card or event."""
    if not all(Path(p).is_absolute() for p in (executable, emitters, state)):
        raise ValueError("absolute local paths required")
    argv = [str(executable), "--emitters", str(emitters), "--label", _identifier(label),
            "--state", str(state)]

    def send(body):
        source = json.loads(body)["event_id"]
        key = _encode([label, source])
        expected = "chaski-external-" + hashlib.sha256(key.encode()).hexdigest()
        result = subprocess.run(argv, input=body, text=True, capture_output=True,
                                check=True, timeout=5)
        receipt = json.loads(result.stdout)
        if (not isinstance(receipt, dict) or receipt.get("received") is not True
                or receipt.get("event_id") != source or receipt.get("chaski_event_id") != expected):
            raise ValueError("unconfirmed roster event")
        return True
    return send
