"""Drain-owned triage mint ledger. Caller holds pr_events.lock throughout."""
from datetime import datetime, timezone
import hashlib
import json

from .files import FilesTracker, write_json_atomic
from .pr_events import ledger_path
from .sd import SdTracker

CAP = 3
PARENT = "aegis-dja"


def _find(tracker, key):
    marker = "idempotency-key: " + key
    if isinstance(tracker, FilesTracker):
        rows = [json.loads(p.read_text()) | {"id": p.stem}
                for p in tracker.root.glob("*.json")]
    elif isinstance(tracker, SdTracker):
        # Exact marker scope, including closed/deferred seeds: no whole-board scan.
        result = tracker._bd("search", "main red:", "--desc-contains=" + marker,
                             "--all", "--deferred", "--limit=2", "--json")
        if result.returncode:
            raise RuntimeError("main-red keyed recovery read UNKNOWN")
        page = json.loads(result.stdout)
        # sd search --json answers {"issues": [...], "has_more": bool, ...}.
        rows = page.get("issues") if isinstance(page, dict) else None
        if (not isinstance(rows, list) or page.get("has_more") is not False
                or page.get("truncated") or len(rows) >= 2):
            raise RuntimeError("main-red keyed recovery completeness UNKNOWN")
    else:
        raise RuntimeError("main-red mint recovery unsupported by selected tracker")
    matches = [r["id"] for r in rows if marker in (r.get("description") or "").splitlines()]
    if len(matches) > 1:
        raise RuntimeError("multiple main-red items share the mint key")
    return matches[0] if matches else None


def mint(root, ev, tracker, now, *, dry_run=False):
    """Return (item, disposition). Reservations count even after an uncertain write.

    Write intent BEFORE calling the board: a crash cannot free a daily slot or
    silently duplicate a seed. A submitting intent is recovered by its board
    marker; an empty read cannot prove a timed-out write will never land.
    """
    path = ledger_path(root).with_name("main-red-mints.json")
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        state = {}
    if not isinstance(state, dict):
        raise ValueError("main-red mint ledger UNKNOWN")
    key = hashlib.sha256(json.dumps([ev["repo"], ev["head"]]).encode()).hexdigest()
    existing = state.get(key)
    if existing and existing.get("item"):
        return existing["item"], "reused"
    if existing:
        item = _find(tracker, key)
        if item:
            if not dry_run:
                existing["item"] = item
                write_json_atomic(path, state)
            return item, "reused"
        raise RuntimeError("main-red mint outcome UNKNOWN; reconcile reserved key " + key)
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    if sum(r["repo"] == ev["repo"] and r["day"] == day for r in state.values()) >= CAP:
        return None, "capped"
    title = f"main red: {ev['repo']}@{ev['head'][:7]} failing " + ",".join(ev["failing"])[:160]
    title = title[:240]
    if dry_run:
        return None, title
    if not isinstance(tracker, (SdTracker, FilesTracker)):
        raise RuntimeError("main-red mint recovery unsupported by selected tracker")
    state[key] = {"repo": ev["repo"], "head": ev["head"], "day": day, "item": None}
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, state)
    body = json.dumps({k: ev[k] for k in ("repo", "branch", "head", "failing", "red_at", "observed_at", "event_id")},
                      indent=2) + "\nidempotency-key: " + key
    item = tracker.create(title, description=body, parent=PARENT).id
    state[key]["item"] = item
    write_json_atomic(path, state)
    return item, "minted"
