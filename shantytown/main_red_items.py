"""Drain-owned triage mint ledger. Caller holds pr_events.lock throughout."""
from copy import copy
from datetime import datetime, timezone
import hashlib
import json
import os
import subprocess

from .files import FilesTracker, write_json_atomic
from .pr_events import ledger_path
from .sd import SdTracker

CAP = 3
# A shipped default naming one deployment's epic filed every stranger's main-red
# items under a parent that does not exist on their board. The parent is now the
# deployment's choice; unset, the item is created without one.
PARENT_KEY = "SHANTY_MAIN_RED_PARENT"
# The parent the last mint resolved, which the dry-run line reports.
PARENT = ""


def parent(root):
    from .deployment import deployment_default
    return deployment_default(root or os.environ.get("SHANTY_ROOT"), PARENT_KEY) or ""


def _find(tracker, key, item=None):
    marker = "idempotency-key: " + key
    if isinstance(tracker, SdTracker):
        # A lost create acknowledgement has no safe title-based recovery path.
        # Keep the reservation until an exact ID can be reconciled locally.
        if not item:
            raise RuntimeError("main-red mint outcome UNKNOWN; reconcile reserved key " + key)
        reader = copy(tracker)
        reader.timeout = min(tracker.timeout, 5)
        try:
            result = reader._bd("show", item, "--json")
            if result.returncode:
                raise RuntimeError("main-red exact-ID recovery read UNKNOWN")
            page = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise RuntimeError("main-red exact-ID recovery read UNKNOWN") from error
        if isinstance(page, dict) and "issues" in page:
            if page.get("has_more") or page.get("truncated"):
                raise RuntimeError("main-red exact-ID recovery completeness UNKNOWN")
            page = page["issues"]
        rows = page if isinstance(page, list) else [page]
        if (len(rows) != 1 or not isinstance(rows[0], dict)
                or rows[0].get("id") != item):
            raise RuntimeError("main-red exact-ID recovery completeness UNKNOWN")
    elif isinstance(tracker, FilesTracker):
        rows = [json.loads(p.read_text()) | {"id": p.stem}
                for p in tracker.root.glob("*.json")]
    else:
        raise RuntimeError("main-red mint recovery unsupported by selected tracker")
    matches = [r["id"] for r in rows if marker in (r.get("description") or "").splitlines()]
    if len(matches) > 1:
        raise RuntimeError("multiple main-red items share the mint key")
    if item and matches != [item]:
        raise RuntimeError("main-red cached item marker UNKNOWN")
    return matches[0] if matches else None


def mint(root, ev, tracker, now, *, dry_run=False):
    """Return (item, disposition). Reservations count even after an uncertain write.

    Write intent BEFORE calling the board: a crash cannot free a daily slot or
    silently duplicate a seed. A submitting intent is recovered by its board
    marker where bounded recovery is available; an empty read cannot prove a
    timed-out write will never land.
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
    if existing:
        cached = existing.get("item")
        if cached and any(k != key and row.get("item") == cached for k, row in state.items()):
            raise RuntimeError("main-red cached item collision UNKNOWN")
        item = _find(tracker, key, cached)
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
    global PARENT
    PARENT = parent(root)
    if dry_run:
        return None, title
    if not isinstance(tracker, (SdTracker, FilesTracker)):
        raise RuntimeError("main-red mint recovery unsupported by selected tracker")
    state[key] = {"repo": ev["repo"], "head": ev["head"], "day": day, "item": None}
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, state)
    body = json.dumps({k: ev[k] for k in ("repo", "branch", "head", "failing", "red_at", "observed_at", "event_id")},
                      indent=2) + "\nidempotency-key: " + key
    item = tracker.create(title, description=body, parent=PARENT or None).id
    state[key]["item"] = item
    write_json_atomic(path, state)
    return item, "minted"
