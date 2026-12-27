"""Single-task capacity waits. The event lock serializes offers and releases."""
from datetime import datetime
import json
from pathlib import Path
import re
import secrets
import subprocess
import time

from . import ephemeral as eph, pr_events as pe


SCHEMA = "chaski.ready-work-decision/v1"


def configuration(raw):
    keys = {"authorized", "executable", "config", "graph", "policy", "since",
            "rest_limit", "rest_reserve"}
    if (not isinstance(raw, dict) or set(raw) != keys or raw["authorized"] is not True
            or not all(isinstance(raw[k], str) and raw[k].strip() for k in
                       ("executable", "config", "graph", "policy", "since"))
            or not all(Path(raw[k]).is_absolute() for k in ("executable", "config"))
            or not re.fullmatch("[a-f0-9]{64}", raw["policy"])
            or not all(type(raw[k]) is int and raw[k] >= 0 for k in ("rest_limit", "rest_reserve"))):
        raise ValueError("incomplete or invalid ready capacity binding")
    utc(raw["since"])
    return raw


def utc(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", value):
        raise ValueError("expected UTC timestamp")
    return datetime.fromisoformat(value).timestamp()


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate field")
    return obj


def eligible(binding, ev):
    request = dict(schema=SCHEMA, nonce="check-" + secrets.token_hex(16),
                   graph=binding["graph"], item=ev["item"], revision=ev["revision"],
                   job="task", repo=ev["repo"])
    try:
        started = time.time()
        result = subprocess.run(
            [binding["executable"], "--config", binding["config"], "--decide", json.dumps(request)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=30, check=False)
        ended = time.time()
        if result.returncode or len(result.stdout) > 8192:
            return False
        answer = json.loads(result.stdout.decode("utf-8"), object_pairs_hook=unique)
        observed = utc(answer.pop("observed_at"))
        return (started <= observed <= ended <= started + 30
                and type(answer["revision"]) is int and type(answer["request"]["revision"]) is int
                and answer == dict(schema=SCHEMA, request=request, revision=ev["revision"],
                                   repo=ev["repo"], policy=binding["policy"],
                                   decision="eligible", reason="clear"))
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError,
            AttributeError, RecursionError, OverflowError):
        return False


def directory(root):
    return eph.queue_dir(root) / "ready-capacity"


def marker(root, ev):
    return directory(root) / (ev["event_id"] + ".json")


def waiting(root):
    return any(directory(root).glob("*.json"))


def scoped(binding, ev):
    return (binding and ev["reason"] == pe.READY_WORK and "bound_members" not in ev
            and ev["repo"] and ev["revision"] > 0
            and datetime.fromisoformat(ev["observed_at"]).timestamp() >= utc(binding["since"]))


def matches(ev, rows, repo):
    found = [row for row in rows if row.get("id") == ev["item"]]
    if len(found) != 1 or ev["repo"] != repo:
        return False
    row = found[0]
    return (datetime.fromisoformat(ev["observed_at"]).timestamp() <= time.time()
            and isinstance(row.get("status"), str) and bool(row["status"].strip())
            and "assignee" in row and isinstance(row.get("labels"), list)
            and all(isinstance(label, str) for label in row["labels"])
            and row.get("stale", False) is False)


def prior_offers(root):
    # The ordinary event reader tolerates torn lines. Extending the lifetime
    # of a refusal needs positive evidence that this key has no such history.
    try:
        stream = pe.ledger_path(root).open()
    except FileNotFoundError:
        return {}
    offers = {}
    with stream:
        for line in stream:
            record = json.loads(line, object_pairs_hook=unique)
            # Older refusals lack an observation time and cannot become waits.
            identity = ((record.get("repo"), record["observed_at"])
                        if "observed_at" in record else None)
            offers.setdefault(record.get("event_id"), identity)
    return offers


def save(root, ev, binding):
    """Caller holds the pool lock until a concurrent release can see the wait."""
    path = marker(root, ev)
    path.parent.mkdir(parents=True, exist_ok=True)
    eph.write_kept(path.with_suffix(".slot"), {})
    eph.write_kept(path, dict(kind="ready-capacity/v1", event=pe.ready_work_wire(ev), binding=binding))


def read(path, binding):
    data = json.loads(path.read_text(), object_pairs_hook=unique)
    ev = pe.parse(json.dumps(data["event"]))
    if (set(data) != {"kind", "event", "binding"} or data["event"] != pe.ready_work_wire(ev)
            or path.stem != ev["event_id"] or data["kind"] != "ready-capacity/v1"
            or configuration(data["binding"]) != binding
            or not scoped(binding, ev)):
        raise ValueError("wait identity or configuration changed")
    return ev


def consumed(root, ev):
    """Missing staging data alone cannot prove a successful admission."""
    with eph.lock(root):
        history = eph.records(root, strict=True, include_archive=True,
                              where=lambda row: row.get("item") == ev["item"])
        kept = eph.kept_tickets(root)
        evidence = history + [ticket for _, ticket in kept.values()]
        return any(row.get("request_id") == ev["event_id"] and row.get("job") == "task"
                   and row.get("item") == ev["item"] and row.get("repo") == ev["repo"]
                   for row in evidence)


def enqueue(root, ev, ticket):
    # Moving the only slot file into the queue consumes it atomically. Even
    # if settlement crashes and the ticket has since left the queue, a missing
    # slot can never authorize a second enqueue.
    slot = marker(root, ev).with_suffix(".slot")
    slot.stat()
    eph.write_kept(slot, ticket)
    slot.replace(eph._ticket_path(root, ticket["id"]))
