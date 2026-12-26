"""One daily board read per host, outside the governor's publication path."""
from __future__ import annotations

import fcntl
import json
from pathlib import Path
import time

from . import operator_policy, seeds_plate, vocabulary_doctor as doctor
from .files import write_json_atomic

DAY = 86400
METRIC = "st_unread_stored_spellings"


def _count(root, proof):
    patterns = {
        "blocker": ("STR(?p)", "?s ?p ?o", 'STRENDS(STR(?p), "blockedOn")'),
        **doctor._operator_patterns(),
    }
    # Bound each leg separately so a full leg cannot hide another's overflow.
    parts = []
    limits = {}
    for kind, (value, pattern, keep) in patterns.items():
        limits[kind] = doctor.MAX_PREDICATES if kind == "blocker" else doctor.MAX_HANDLES
        parts.append(
            f'{{ SELECT DISTINCT ("{kind}" AS ?kind) ({value} AS ?value) WHERE {{ '
            f'{{ {doctor._branches(proof, pattern)} }} FILTER({keep}) '
            f'}} LIMIT {limits[kind] + 1} }}')
    query = "SELECT ?kind ?value WHERE { " + " UNION ".join(parts) + " }"
    result = seeds_plate._query(proof, query, 30)
    found = {kind: set() for kind in patterns}
    for row in seeds_plate._validate_query(result, query)["rows"]:
        kind, value = row["kind"], row["value"]
        if not isinstance(value, str) or not value:
            raise ValueError("invalid vocabulary spelling")
        found[kind].add(value)
        if len(found[kind]) > limits[kind]:
            raise ValueError("vocabulary budget reached")
    missing = doctor.unconfigured(found["blocker"], root)
    stale = doctor.stale_naming(found, operator_policy.current(root))
    return len(missing) + len(stale)


def _path(root):
    return Path(root) / "governor" / "stored-vocabulary.json"


def _recent(path, now):
    try:
        data = json.loads(path.read_text())
        if 0 <= now - data["attempt"] < DAY:
            return data
    except (FileNotFoundError, KeyError, ValueError, TypeError):
        pass
    return None


def refresh(root, *, now=None):
    """The tend sweep isolates errors. Claim the day even if the store fails."""
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        now = time.time() if now is None else now
        if _recent(path, now) is not None:
            return
        write_json_atomic(path, {"attempt": now})
        proof = doctor.tracker_proof(root)
        if proof is not None:
            count = _count(root, proof)
            write_json_atomic(path, {"attempt": now, "count": count})


def metrics(root, now):
    try:
        data = _recent(_path(root), now)
    except OSError:
        return ""
    count = data and data.get("count")
    if type(count) is not int or count < 0:
        return ""
    return (f"# HELP {METRIC} Stored blocker and operator spellings unread by this host. "
            "Check for a missing or incomplete [operator] table.\n"
            f"# TYPE {METRIC} gauge\n{METRIC} {count}\n")
