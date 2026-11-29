"""Review completion hands the CI wait to GitHub, without a merge agent."""
from __future__ import annotations

import json
import subprocess
from urllib.parse import quote

from . import ephemeral as eph

_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    state merged mergedAt headRefOid mergeCommit { oid }
    autoMergeRequest { enabledAt } isInMergeQueue
    mergeQueueEntry { position enqueuedAt state }
  } }
}"""


def observe(repo, pr, head, *, run):
    owner, name = repo.split("/", 1)
    r = run(["gh", "api", "graphql", "-f", f"query={_QUERY}",
             "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={pr}"],
            capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise eph.Refused("auto-merge read-back unavailable: " + (r.stderr or "")[:200])
    node = ((json.loads(r.stdout).get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(node, dict) or node.get("headRefOid") != head:
        raise eph.Refused("auto-merge read-back head moved or is unproved")
    if node.get("merged") is True:
        return "merged", eph.merge_outcome(node, repo, pr, head)[1]
    if node.get("isInMergeQueue") is True or isinstance(node.get("mergeQueueEntry"), dict):
        return "enqueued", eph.merge_outcome(node, repo, pr, head)[1]
    if (node.get("state") == "OPEN" and isinstance(node.get("autoMergeRequest"), dict)
            and node["autoMergeRequest"].get("enabledAt")):
        return "auto-merge", f"auto-merge enabled for {repo}#{pr}@{head}; waiting on GitHub requirements"
    return "unarmed", f"{repo}#{pr}@{head}: auto-merge is not enabled"


def admission_policy(repo, info, *, gh):
    """Never turn optional CI into an immediate merge at approval."""
    try:
        settings = gh(f"repos/{repo}")
        if settings.get("allow_auto_merge") is not True:
            raise eph.Refused("BLOCKED: repository auto-merge is disabled; repository owner must enable it")
        branch = (info.get("base") or {}).get("ref")
        if not isinstance(branch, str) or not branch:
            raise eph.Refused("BLOCKED: base branch is unproved")
        branch = quote(branch, safe="")
        rules = gh(f"repos/{repo}/rules/branches/{branch}")
        if not isinstance(rules, list) or len(rules) >= 100:
            raise eph.Refused("BLOCKED: complete base branch rules are unproved")
        if any(r.get("type") == "merge_queue" for r in rules):
            return  # Native queue owns admission; never use --admin.
        protection = gh(f"repos/{repo}/branches/{branch}/protection")
        required = protection.get("required_status_checks") or {}
        checks = required.get("checks") or required.get("contexts") or []
        # Conservative for legacy protection: operator credentials may be admin.
        # A ruleset-only setup needs a separately proved bypass policy, not a guess.
        if not checks or (protection.get("enforce_admins") or {}).get("enabled") is not True:
            raise eph.Refused("BLOCKED: no required checks enforced for admins and no merge queue; refusing optional-CI merge")
    except eph.Refused:
        raise
    except Exception as exc:
        raise eph.Refused("BLOCKED: required checks/merge queue policy is unproved") from exc


def arm(repo, pr, head, *, gh, review_mode="non-author", verdict=None,
        run=subprocess.run, dry_run=False):
    info = gh(f"repos/{repo}/pulls/{pr}")
    reviews = gh(f"repos/{repo}/pulls/{pr}/reviews?per_page=100")
    if not isinstance(reviews, list) or len(reviews) >= 100:
        raise eph.Refused("complete review history is unproved")
    if info.get("merged") and (info.get("head") or {}).get("sha") == head:
        return observe(repo, pr, head, run=run)
    if why := eph.auto_merge_gate(head, info, reviews, verdict, review_mode):
        raise eph.Refused(why)
    admission_policy(repo, info, gh=gh)
    if dry_run:
        return "dry-run", f"would enable auto-merge for {repo}#{pr}@{head}"
    state, line = observe(repo, pr, head, run=run)
    if state != "unarmed":
        return state, line
    # --auto lets GitHub wait for required checks and select its merge queue.
    # --match-head-commit prevents a race between our read and this request.
    r = run(["gh", "pr", "merge", str(pr), "--repo", repo, "--auto", "--squash",
             "--match-head-commit", head], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise eph.Refused("GitHub refused auto-merge: " + (r.stderr or r.stdout or "")[:200])
    state, line = observe(repo, pr, head, run=run)
    if state == "unarmed":
        raise eph.Refused(line + "; exit 0 alone does not prove admission")
    return state, line
