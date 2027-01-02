"""Private, optional Seeds intake after a review has ended.

# arming: library; the reap pass, for isolated and attended reviews.

An isolated review ends in the controller's mailbox pass. An attended review ends
through its own report command, and for a while only the mailbox pass called
`consume`: every follow-up of an attended review was counted and none was filed.
The ending now leaves a request on the job's record (`followup_filing`) and the
reap pass files it, so a count without an outcome stays visible there. A review
that ended before such requests existed has none and is never filed;
`python -m shantytown.review_followups STATE_ROOT` lists those for a person.
"""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time

from . import ephemeral, publication_providers as providers, review_scope
from .jobs import mask_secrets
from .sd import SdTracker
from .work_item import exact, opaque_id

#: How long one reap pass may start new filings. The rest wait for the next pass.
BUDGET_S = 30


def public_summary(summary):
    """Withhold filing requests even if no tracker is available."""
    lines = summary.splitlines(keepends=True)
    outside = False
    public = []
    for line in lines:
        if line.strip() == review_scope.OUT:
            outside = True
        if not outside or not review_scope.TAGGED_FOLLOWUP.fullmatch(line.strip()):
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
        match = review_scope.TAGGED_FOLLOWUP.fullmatch(line)
        if not match:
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
    """Called only for an ended or signature-confirmed review. Never raises.

    Returns the outcome for the job's record, or None without a tagged follow-up."""
    try:
        if public_summary(result["summary"]) == result["summary"]:
            return None
        requests = {}
        for key, fields in _requests(root, rec, spec, result):
            requests.setdefault(key, fields)
        if not requests:
            return dict(state="refused",
                        reason="the report does not match the review bound at launch")
        filed = 0
        path = Path(root) / "review-followups.sqlite3"
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=2)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS filings (key TEXT PRIMARY KEY, "
                       "fields TEXT NOT NULL, item TEXT, state TEXT NOT NULL)")
            for key, fields in requests.items():
                try:
                    if _deliver(db, key, fields, tracker_of, rec["item"]):
                        filed += 1
                        continue
                except Exception:
                    pass
                print(f"Review follow-up {key[:16]} pending. Check the private ledger "
                      "before any manual action.", file=sys.stderr)
        outcome = dict(state="filed", requested=len(requests), filed=filed)
        if filed < len(requests):
            outcome.update(state="unproved", reason="see the private ledger before any manual action")
        return outcome
    except Exception as error:
        print("Review follow-up intake unknown. Reconcile the private review report.",
              file=sys.stderr)
        return dict(state="unproved", reason=f"intake failed ({type(error).__name__})")


def _pending(rec):
    return (rec.get("job") == "review" and not rec.get("uid_binding")
            and (rec.get("followup_filing") or {}).get("state") == "pending"
            and (rec.get("result") or {}).get("cause") == "report")


def _settle(root, name, outcome):
    """Two passes can overlap. The one that only read back must not hide a filing."""
    with ephemeral.lock(root):
        current = ephemeral.read(root, name)
        if current and (current.get("followup_filing") or {}).get("state") != "filed":
            current["followup_filing"] = outcome
            ephemeral.write(root, current)


def file_pending(root, tracker_of, *, clock=time.monotonic):
    """File what ended attended reviews asked for. Returns lines for the pass.

    Such a job has no protected launch spec. Its launch request is its ledger
    record, which also authorizes its landing. _requests still compares the
    reported head, and the separately bound target where the forge has one."""
    rows = ephemeral.records(root, only=_pending)
    if not rows:
        return []
    # Before any ledger row exists, an unavailable board costs only a delay.
    try:
        tracker = tracker_of()
        if isinstance(tracker, SdTracker):
            tracker.prove_store()
    except Exception as error:
        return [f"{len(rows)} review follow-up filing(s) wait: tracker unproved ({type(error).__name__})"]
    lines, until = [], clock() + BUDGET_S
    for rec in sorted(rows, key=lambda rec: rec.get("ended_at") or 0):
        if clock() >= until:
            break
        name, result = rec["name"], rec["result"]
        outcome = (consume(root, rec, dict(principal=name, request=rec, review=rec),
                           dict(verdict=result["verdict"], summary=result["summary"],
                                review=dict(head=rec.get("reviewed_head"))), lambda: tracker)
                   if isinstance(tracker, SdTracker)
                   else dict(state="refused", reason="only the Seeds tracker can file follow-ups"))
        outcome = outcome or dict(state="unproved", reason="no tagged follow-up in the recorded report")
        try:
            _settle(root, name, outcome)
        except Exception as error:
            lines.append(f"{name}: review follow-up outcome not recorded ({type(error).__name__})")
        if outcome["state"] != "filed":
            lines.append(f"{name}: review follow-ups {outcome['state']}: {outcome['reason']}")
    return lines


def unfiled(root):
    """Ended reviews with tagged follow-ups and no proved filing. Reads only."""
    for rec in sorted(ephemeral.records(root, include_archive=True),
                      key=lambda rec: rec.get("ended_at") or 0):
        result = rec.get("result") or {}
        state = rec.get("followup_filing") or {}
        if rec.get("job") != "review" or state.get("state") == "filed" or not (
                state or result.get("optional_followups")):
            continue
        lines = [line.strip() for line in (result.get("summary") or "").splitlines()]
        outside = lines[lines.index(review_scope.OUT):] if review_scope.OUT in lines else []
        yield (rec, state.get("state", "never requested"),
               [mask_secrets(line) for line in outside if review_scope.TAGGED_FOLLOWUP.fullmatch(line)])


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m shantytown.review_followups",
        description="List tagged review follow-ups without a proved filing. Files and changes nothing.")
    parser.add_argument("root", type=Path, help="the st state root")
    args = parser.parse_args(argv)
    if not args.root.is_dir():
        print(f"no state root at {args.root}", file=sys.stderr)
        return 2
    for rec, state, lines in unfiled(args.root):
        print(f"{rec['name']}  {rec.get('repo')}#{rec.get('pr')}  {rec.get('item')}  {state}")
        for line in lines:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
