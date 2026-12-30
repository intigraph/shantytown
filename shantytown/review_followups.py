"""Private, optional Seeds intake after a controller-verified review."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

from . import ephemeral, publication_providers as providers, review_scope
from .jobs import mask_secrets
from .sd import SdTracker
from .work_item import exact, opaque_id


_TAG = re.compile(r"[0-9]+\.\s+\[P([23]) low-risk\]\s+([^|]+)\|\s*(\S.*)")


def public_summary(summary):
    """Withhold filing requests even if no tracker is available."""
    lines = summary.splitlines(keepends=True)
    outside = False
    public = []
    for line in lines:
        if line.strip() == review_scope.OUT:
            outside = True
        if not outside or not _TAG.fullmatch(line.strip()):
            public.append(line)
    return "".join(public)


def _requests(root, rec, spec, result):
    # The report supplies text only. Bind even a veto to the protected launch
    # request, since a veto can stop landing without proving a writable target.
    if (rec.get("job") != "review" or not isinstance(rec.get("review_scope"), str)
            or not rec["review_scope"].strip()
            or result["verdict"] not in ("approve", "request-changes")
            or spec["principal"] != rec["name"]):
        return
    request = spec["request"]
    target = spec["review"]
    provider = providers.for_record(rec)
    if (request["job"] != "review" or request["item"] != rec["item"]
            or type(rec["pr"]) is not int or rec["pr"] < 1
            or type(target["pr"]) is not int
            or not ephemeral._REPO.fullmatch(rec["repo"])
            or not ephemeral._SHA.fullmatch(rec["head"])
            or result["review"]["head"] != rec["head"]
            or any(target[k] != rec[k] for k in ("repo", "pr", "head"))):
        return
    if provider.bound_review:
        bound = ephemeral.review_target(root, rec["name"])
        if any(bound[k] != rec[k] for k in ("forge", "repo", "pr", "head")):
            return
    item = opaque_id(request["item"])
    repo = provider.event_repo(target["repo"].lower())
    pr = target["pr"]
    _, outside = review_scope.groups(result["summary"], verdict=result["verdict"])
    for line in outside:
        match = _TAG.fullmatch(line)
        if not match or not match[2].strip():
            continue
        finding = mask_secrets(match[2].strip())
        reason = mask_secrets(match[3])
        # Renumbering, a new head, or a revised explanation is the same task.
        identity = [repo, pr, " ".join(finding.casefold().split())]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        yield key, dict(title=f"Review follow-up {key[:16]}: {finding[:140]}",
                        description=f"Source: {repo}#{pr} at {target['head']} (item {item})\n"
                                    f"Finding: {finding}\nReason and verification: {reason}",
                        priority=int(match[1]), type="task", external_ref="review-" + key,
                        workflow_run="urn:shantytown:review:" + key, step="followup", visit=1)


def _lookup(tracker, fields):
    # A lost create reply leaves no ID. A title prefix only locates candidates,
    # never authorizes a write. Require exact content on the individual read.
    result = tracker._bd("list", "--json", "--all", "--title-contains",
                         fields["title"].split(":")[0], "--limit", "2")
    if result.returncode:
        return None
    page = json.loads(result.stdout)
    if page["has_more"] is False and page["total"] == len(page["issues"]) == 1:
        return opaque_id(page["issues"][0]["id"])


def _deliver(db, key, fields, tracker_of, source):
    # Commit before either remote mutation. Only the insert winner may write,
    # including when a concurrent reap sees an unanswered request.
    with db:
        fresh = db.execute("INSERT OR IGNORE INTO filings VALUES (?, ?, NULL, 'pending')",
                           (key, json.dumps(fields))).rowcount
    saved, ident, state = db.execute(
        "SELECT fields, item, state FROM filings WHERE key=?", (key,)).fetchone()
    if state == "filed":
        return True
    fields = json.loads(saved)
    tracker = tracker_of()
    if not isinstance(tracker, SdTracker):
        return False
    tracker.prove_store()
    exact(tracker, source)
    if fresh:
        try:
            # Creation cannot set a lane. A crash before the guarded update
            # must leave optional work unavailable for dispatch.
            ident = opaque_id(tracker.create(status="blocked", **fields).id)
        except Exception:
            fresh = False
    if not ident:
        ident = _lookup(tracker, fields)
    if not ident or ident == source:
        return False
    with db:
        db.execute("UPDATE filings SET item=? WHERE key=? AND item IS NULL", (ident, key))
    observed = exact(tracker, ident)
    if (observed.title != fields["title"] or observed.description != fields["description"]
            or observed.priority != fields["priority"] or observed.issue_type != "task"
            or observed.assignee):
        return False
    if (fresh and observed.status == "blocked" and not observed.lane
            and type(observed.revision) is int and observed.revision > 0):
        try:
            tracker.update(ident, status="open", lane="later", if_revision=observed.revision)
        except Exception:
            pass  # A lost reply can still have moved the item.
        observed = exact(tracker, ident)
    if (observed.lane != "later" or observed.description != fields["description"]
            or observed.title != fields["title"] or observed.priority != fields["priority"]
            or observed.issue_type != "task" or observed.assignee or observed.status != "open"):
        return False
    with db:
        db.execute("UPDATE filings SET state='filed' WHERE key=? AND item=?", (key, ident))
    return True


def consume(root, rec, spec, result, tracker_of):
    """Called only after signature confirmation and the normal landing decision."""
    try:
        requests = {}
        for key, fields in _requests(root, rec, spec, result):
            requests.setdefault(key, fields)
        if not requests:
            return
        path = Path(root) / "review-followups.sqlite3"
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=2)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS filings (key TEXT PRIMARY KEY, "
                       "fields TEXT NOT NULL, item TEXT, state TEXT NOT NULL)")
            for key, fields in requests.items():
                try:
                    if _deliver(db, key, fields, tracker_of, rec["item"]):
                        continue
                except Exception:
                    pass
                print(f"Review follow-up {key[:16]} pending. Check the private ledger "
                      "before any manual action.", file=sys.stderr)
    except Exception:
        print("Review follow-up intake unknown. Reconcile the private review report.",
              file=sys.stderr)
