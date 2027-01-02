"""Review completion hands the CI wait to forge, without a merge agent."""
from __future__ import annotations

import json
import re
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import quote

from . import ephemeral as eph
from . import operator_policy
from .pr_drain_budget import Exhausted


@dataclass
class Execution:
    before: str = "unknown"
    command: str = "not-run"

    def receipt(self, state=None):
        # Only the caller knows whether the final REST cross-check passed.
        kind = "unknown"
        if state in {"merged", "auto-merge", "enqueued"}:
            if self.command == "not-run" and self.before == state:
                kind = "observed-existing"
            elif self.before == "unarmed":
                if self.command == "zero":
                    kind = "fresh"
                elif self.command == "nonzero":
                    kind = "reconciled"
        else:
            state = "unknown"
        return dict(kind=kind, before=self.before, command=self.command, after=state)


# Keep evidence scoped to one scheduled call, including exceptions, without
# changing the (state, text) contract shared with attended callers.
_execution = ContextVar("auto_merge_execution", default=None)


@contextmanager
def capture_execution():
    execution = Execution()
    token = _execution.set(execution)
    try:
        yield execution
    finally:
        _execution.reset(token)


class Vetoed(eph.Refused):
    """The veto read immediately before the mutation stands or is UNKNOWN."""


class ClosedUnmerged(eph.Refused):
    """The forge proves this exact PR and head closed and never merged, and this
    call has written nothing. Only `_refuse_closed` raises it: a close read after
    a write stays an ordinary refusal, since that write may have taken effect."""


class ReviewRequired(eph.Refused):
    """Admission needs a review job for the pinned head."""


_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { nameWithOwner pullRequest(number: $number) {
    id number baseRefName state merged mergedAt headRefOid mergeCommit { oid }
    autoMergeRequest { enabledAt } isInMergeQueue
    mergeQueueEntry { id position enqueuedAt state jump }
  } }
}"""


def observe(repo, pr, head, *, run, node_id, branch):
    node = _read_node(repo, pr, head, run=run, node_id=node_id, branch=branch)
    state, line = _observed_state(node, repo, pr, head)
    execution = _execution.get()
    if execution and execution.command == "not-run":
        execution.before = state
    return state, line


def _read_node(repo, pr, head, *, run, node_id, branch, before_write=False):
    owner, name = repo.split("/", 1)
    r = run(["gh", "api", "graphql", "-f", f"query={_QUERY}",
             "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={pr}"],
            capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise eph.Refused("auto-merge read-back unavailable")
    answer = json.loads(r.stdout)
    repository = (answer.get("data") or {}).get("repository") or {}
    node = repository.get("pullRequest")
    if (answer.get("errors") or repository.get("nameWithOwner") != repo
            or not isinstance(node, dict) or node.get("headRefOid") != head
            or node.get("id") != node_id or type(node.get("number")) is not int
            or node["number"] != pr or node.get("baseRefName") != branch
            or type(node.get("merged")) is not bool
            or type(node.get("isInMergeQueue")) is not bool):
        raise eph.Refused("auto-merge read-back identity/head moved or is unproved")
    if node.get("state") == "CLOSED" and node.get("merged") is False:
        if before_write and not node["isInMergeQueue"] and all(
                key in node and node[key] is None
                for key in ("mergedAt", "mergeCommit", "mergeQueueEntry", "autoMergeRequest")):
            raise ClosedUnmerged("auto-merge PR is closed")
        raise eph.Refused("auto-merge PR is closed")
    if node.get("merged") is True:
        sha = (node.get("mergeCommit") or {}).get("oid")
        if (node.get("state") != "MERGED" or not isinstance(sha, str)
                or not re.fullmatch('[0-9a-f]{40}', sha) or node["isInMergeQueue"]
                or node.get("mergeQueueEntry") is not None):
            raise eph.Refused("auto-merge merged read-back is unproved")
        return node
    entry = node.get("mergeQueueEntry")
    entry_id = entry.get("id") if isinstance(entry, dict) else None
    if (node.get("state") != "OPEN"
            or node["isInMergeQueue"] != bool(isinstance(entry_id, str) and 0 < len(entry_id) <= 512)
            or (not node["isInMergeQueue"] and entry is not None)):
        raise eph.Refused("auto-merge queue read-back is inconsistent")
    return node


def _refuse_closed(info, repo, pr, head, *, run, node_id, branch):
    """Raise ClosedUnmerged when both forge reads prove it; call before any write.

    A closed PR keeps its hold label, so as a plain refusal its event neither
    expired nor settled, and every drain read it again. Both reads must agree
    on the head, and every merge and queue field must be present and empty:
    anything less stays an ordinary refusal, which the caller offers again."""
    if (info.get("state") != "closed" or info.get("merged") is not False
            or (info.get("head") or {}).get("sha") != head):
        return
    _read_node(repo, pr, head, run=run, node_id=node_id, branch=branch, before_write=True)


def _observed_state(node, repo, pr, head):
    if node["merged"]:
        return "merged", eph.merge_outcome(node, repo, pr, head)[1]
    if node["isInMergeQueue"]:
        entry = node["mergeQueueEntry"]
        entry_id = entry["id"]
        if entry.get("state") == "UNMERGEABLE":
            raise eph.Refused("auto-merge queue entry is UNMERGEABLE")
        return "enqueued", eph.merge_outcome(node, repo, pr, head)[1] + f"; entry {entry_id}"
    request = node.get("autoMergeRequest")
    if request is not None and (not isinstance(request, dict)
            or not isinstance(request.get("enabledAt"), str) or not request["enabledAt"]):
        raise eph.Refused("auto-merge enabled read-back is incomplete")
    if request is not None:
        return "auto-merge", f"auto-merge enabled for {repo}#{pr}@{head}; waiting on forge requirements"
    return "unarmed", f"{repo}#{pr}@{head}: auto-merge is not enabled"


# GitHub's RemovedFromMergeQueueEvent.reason for a failed queue check. The
# auto-merge cron stops arming a head after QUEUE_FAILURE_LIMIT of them and raises
# one fix job, but st's own arm path armed it again: dropped_arm reopened the
# settled admission because the PR was green and unarmed, which is exactly what a
# queue failure leaves behind (quipu#1845 failed 42 queue runs at one head).
# The count here is that cron's queue_failures(): same query, same head bound.
QUEUE_FAILED = "failed_checks"
QUEUE_FAILURE_LIMIT = 2
_QUEUE_FAILURE_QUERY = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
pullRequest(number:$number){headRefOid
commits(last:1){nodes{commit{oid committedDate checkSuites(first:100){nodes{createdAt}}}}}
timelineItems(last:100,itemTypes:[REMOVED_FROM_MERGE_QUEUE_EVENT]){
nodes{__typename ... on RemovedFromMergeQueueEvent{createdAt reason}}}}}}"""
_GITHUB_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def queue_failures(repo, pr, head, *, run=subprocess.run):
    """Times the merge queue removed this PR for failed checks at `head`, oldest
    first; None when the PR is no longer at `head`.

    A removal names no head, so the head's own start bounds the count: its first
    check suite, else its commit date, which can only count more. An unreadable
    timeline or reason raises Refused: it must never arm."""
    owner, name = repo.split("/", 1)
    try:
        r = run(["gh", "api", "graphql", "-f", f"query={_QUEUE_FAILURE_QUERY}",
                 "-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={pr}"],
                capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise ValueError("gh exited nonzero")
        data = json.loads(r.stdout)
        if data.get("errors"):
            raise ValueError("GraphQL errors")
        found = data["data"]["repository"]["pullRequest"]
        commit = found["commits"]["nodes"][-1]["commit"]
        if found["headRefOid"] != head or commit["oid"] != head:
            return None
        starts = [suite["createdAt"] for suite in commit["checkSuites"]["nodes"]] or [commit["committedDate"]]
        removals = [(node["createdAt"], node["reason"]) for node in found["timelineItems"]["nodes"]]
        if not all(isinstance(t, str) and _GITHUB_TIME.fullmatch(t)
                   for t in (*starts, *(at for at, _ in removals))):
            raise ValueError("timestamp unreadable")
        since = min(starts)
        removals = [(at, why) for at, why in removals if at >= since]
        if not all(isinstance(why, str) and why for _, why in removals):
            raise ValueError("removal reason unreadable")
    except eph.Refused:
        raise
    except Exception as exc:  # noqa: BLE001 - an unread timeline may hold the failures
        raise eph.Refused(f"merge-queue removals unreadable for {repo}#{pr} "
                          f"({type(exc).__name__}); auto-merge not armed") from exc
    return sorted(at for at, why in removals if why == QUEUE_FAILED)


def queue_refusal(repo, pr, head, *, run=subprocess.run):
    """Why this head must not be armed for the merge queue again, or ""."""
    failures = queue_failures(repo, pr, head, run=run)
    if failures is None:
        return f"{repo}#{pr} is no longer at head {head}"
    if len(failures) >= QUEUE_FAILURE_LIMIT:
        return (f"the merge queue removed {repo}#{pr} at head {head[:12]} for failed checks "
                f"{len(failures)} times (last {failures[-1]}); a new head or a person re-queues it")
    return ""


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
    except (eph.Refused, Exhausted):
        raise
    except Exception as exc:
        raise eph.Refused("BLOCKED: required checks/merge queue policy is unproved") from exc


QUIPU_REPO = operator_policy.QUIPU_REPO


def quipu_ci_authority(repo, pr, head, info, gh):
    """Classifier inputs control required CI; approval cannot authorize auto-arm."""
    # The protected slug is matched directly before any policy read, so an
    # alias that maps it elsewhere cannot unprotect it, and a broken [operator]
    # cannot stop the gate from applying to it.
    if repo.casefold() != QUIPU_REPO:
        try:
            policy = operator_policy.current()
        except operator_policy.Unreadable as exc:
            # A rename can change both owner and basename. Only the forge's
            # canonical base identity can rule out a redirect without aliases.
            base = info.get("base")
            target = base.get("repo") if isinstance(base, dict) else None
            slug = target.get("full_name") if isinstance(target, dict) else None
            if (isinstance(slug, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug)
                    and slug.casefold() == repo.casefold()):
                return
            raise eph.Refused(str(exc)) from None
        if policy.canonical_repo(repo).casefold() != QUIPU_REPO:
            return
    count = info.get("changed_files")
    base = (info.get("base") or {}).get("sha")
    branch, node_id = (info.get("base") or {}).get("ref"), info.get("node_id")
    if (type(count) is not int or not 1 <= count <= 100
            or not isinstance(base, str) or not re.fullmatch('[0-9a-f]{40}', base)):
        raise eph.Refused("Quipu CI classifier input coverage is unproved")
    files = gh(f"repos/{repo}/pulls/{pr}/files?per_page=100")
    if not isinstance(files, list) or len(files) != count:
        raise eph.Refused("Quipu CI classifier input coverage is incomplete")
    names, protected = set(), {"scripts/ci/change-class.py", "ci/change-classes.yml"}
    for file in files:
        if not isinstance(file, dict):
            raise eph.Refused("Quipu CI classifier input coverage is malformed")
        name, previous = file.get("filename"), file.get("previous_filename")
        if (not isinstance(name, str) or not name or name in names
                or file.get("status") not in {"added", "modified", "removed", "renamed", "copied", "changed", "unchanged"}
                or name.startswith('/') or '..' in name.split('/')
                or (file.get("status") == "renamed" and not previous)
                or (previous is not None and (not isinstance(previous, str) or not previous))):
            raise eph.Refused("Quipu CI classifier input coverage is malformed")
        names.add(name)
        if name.casefold() in protected or (previous and previous.casefold() in protected):
            raise eph.Refused("Quipu CI classifier inputs require independent review and manual landing")
    current = gh(f"repos/{repo}/pulls/{pr}")
    if ((current.get("head") or {}).get("sha") != head
            or (current.get("base") or {}).get("sha") != base
            or (current.get("base") or {}).get("ref") != branch
            or current.get("node_id") != node_id
            or type(current.get("number")) is not int or current["number"] != pr):
        raise eph.Refused("Quipu CI classifier input head/base binding moved")


_WORKFLOW_DIRS = (".github/workflows/", ".forgejo/workflows/", ".gitea/workflows/")
_ACTION_FILES = ("action.yml", "action.yaml")


def is_workflow_definition(path):
    """True for a CI workflow or a composite/JS action definition, at any depth."""
    name = path.casefold()
    return (any(name.startswith(d) or f"/{d}" in name for d in _WORKFLOW_DIRS)
            or name.rsplit("/", 1)[-1] in _ACTION_FILES)


def workflow_definition_guard(repo, pr, head, info, gh):
    """Workflow definitions are never auto-merged (aegis-imr), in any repository.

    The changed-file list must be complete and bound to the head that is armed;
    an incomplete or moving list refuses, since it could hide a workflow change."""
    count = info.get("changed_files")
    base = (info.get("base") or {}).get("sha")
    if (type(count) is not int or not 1 <= count <= 3000
            or not isinstance(base, str) or not re.fullmatch('[0-9a-f]{40}', base)):
        raise eph.Refused("workflow-definition guard: changed-file coverage is unproved")
    names = []
    page = 1
    while len(names) < count:
        files = gh(f"repos/{repo}/pulls/{pr}/files?per_page=100&page={page}")
        if not isinstance(files, list) or not files:
            raise eph.Refused("workflow-definition guard: changed-file coverage is incomplete")
        for file in files:
            name = file.get("filename") if isinstance(file, dict) else None
            previous = file.get("previous_filename") if isinstance(file, dict) else None
            if not isinstance(name, str) or not name:
                raise eph.Refused("workflow-definition guard: changed-file coverage is malformed")
            names.append(name)
            if isinstance(previous, str) and previous:
                names.append(previous)
        page += 1
        if page > 31:
            raise eph.Refused("workflow-definition guard: changed-file coverage is unproved")
    current = gh(f"repos/{repo}/pulls/{pr}")
    if (current.get("head") or {}).get("sha") != head:
        raise eph.Refused("workflow-definition guard: the PR head moved while reading files")
    if (current.get("base") or {}).get("sha") != base:
        raise eph.Refused("workflow-definition guard: the PR base moved while reading files")
    hits = sorted({n for n in names if is_workflow_definition(n)})
    if hits:
        raise eph.Refused(
            "workflow definition changes are never auto-merged; land by hand "
            "at complete green: " + ", ".join(hits[:5]) + (" ..." if len(hits) > 5 else ""))


def disarm(repo, pr, head, *, gh, reason, run=subprocess.run, dry_run=False):
    """Remove stale admission only after proving the exact PR identity and head."""
    info = gh(f"repos/{repo}/pulls/{pr}")
    node_id, branch = info.get("node_id"), (info.get("base") or {}).get("ref")
    if (type(info.get("number")) is not int or info["number"] != pr
            or not isinstance(node_id, str) or not node_id
            or not isinstance(branch, str) or not branch):
        raise eph.Refused("auto-merge target node/number/base is unproved")

    if (info.get("head") or {}).get("sha") != head or not re.fullmatch("[0-9a-f]{40}", head or ""):
        raise eph.Refused("auto-merge target head moved or is unproved")
    _refuse_closed(info, repo, pr, head, run=run, node_id=node_id, branch=branch)

    def read_back():
        node = _read_node(repo, pr, head, run=run, node_id=node_id, branch=branch)
        if "mergeQueueEntry" not in node or "autoMergeRequest" not in node:
            raise eph.Refused("queue/auto-merge read-back incomplete")
        return node

    errors = []

    def withdraw(action, argv):
        # A transport failure can follow a successful write. Recheck identity
        # and both controls before deciding whether another action is needed.
        try:
            result = run(argv, capture_output=True, text=True, timeout=60)
            if result.returncode:
                errors.append(f"{action} exited {result.returncode}")
            elif action == "dequeue":
                answer = json.loads(result.stdout)
                if answer.get("errors") or not isinstance(
                        (answer.get("data") or {}).get("dequeuePullRequest"), dict):
                    errors.append("dequeue GraphQL error or missing acknowledgement")
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as exc:
            errors.append(f"{action} {type(exc).__name__}")
        return read_back()

    node = read_back()
    if node["merged"]:
        return _observed_state(node, repo, pr, head)
    if not node["isInMergeQueue"] and node["autoMergeRequest"] is None:
        return "unarmed", f"{repo}#{pr}@{head}: queue and auto-merge off (read back)"
    if dry_run:
        raise eph.Refused(reason + "; would disarm auto-merge/queue")
    if node["isInMergeQueue"]:
        node = withdraw("dequeue", ["gh", "api", "graphql", "-f",
            "query=mutation($id:ID!){dequeuePullRequest(input:{id:$id}){clientMutationId}}",
            "-f", f"id={node_id}"])
    if not node["merged"] and node["autoMergeRequest"] is not None:
        node = withdraw("disable-auto", ["gh", "pr", "merge", str(pr), "--repo", repo, "--disable-auto"])
    if node["merged"]:
        errors.append("merged during disarm")
    if node["isInMergeQueue"]:
        errors.append("still enqueued")
    if node["autoMergeRequest"] is not None:
        errors.append("auto-merge still enabled")
    if errors:
        raise eph.Refused(reason + " disarm is unproved: " + "; ".join(errors))
    return "unarmed", (f"disarmed stale auto-merge on new head {head}; {reason}; "
                       f"{repo}#{pr}: queue and auto-merge off (read back)")


def arm(repo, pr, head, *, gh, review_mode="non-author", verdict=None,
        run=subprocess.run, dry_run=False, release_bots=None, root=None, serial_read=None,
        queue_policy=None, priority=lambda: None, veto=None, serial_selected=None,
        review_release=None):
    """`veto`, when given, is re-read immediately before the forge mutation and
    returns why arming must not happen ("" when nothing stands), or raises it as Vetoed. The gate below
    reads verdicts before the file, release and policy reads; a REQUEST CHANGES
    signed in that window was otherwise armed over.

    `review_release` (review_hold.ReviewRelease) comes only with an approve
    report. When the draft and its hold wait for that review alone, every gate
    below judges the PR as it will read once released, and the release itself
    runs after the last of them: a PR that another gate refuses keeps both."""
    info = gh(f"repos/{repo}/pulls/{pr}")
    node_id = info.get("node_id")
    branch = (info.get("base") or {}).get("ref")
    if (type(info.get("number")) is not int or info["number"] != pr
            or not isinstance(node_id, str) or not node_id
            or not isinstance(branch, str) or not branch):
        raise eph.Refused("auto-merge target node/number/base is unproved")
    def read_back():
        return observe(repo, pr, head, run=run, node_id=node_id, branch=branch)
    labels = info.get("labels")
    held = isinstance(labels, list) and any(
        isinstance(label, dict) and isinstance(label.get("name"), str)
        and label["name"].casefold() in {"hold", "do-not-merge"} for label in labels)
    if held and serial_selected is not None:
        return "approved-waiting", "operator hold"
    _refuse_closed(info, repo, pr, head, run=run, node_id=node_id, branch=branch)
    opened, kept = None, ""
    if review_release is not None and not dry_run and (held or info.get("draft") is not False):
        opened, kept = review_release.plan(info)
    if opened is not None:
        info, held = opened, False
    elif kept and not held:
        raise eph.Refused("the PR is a draft; " + kept)
    if held:
        state, _ = disarm(repo, pr, head, gh=gh, run=run, dry_run=dry_run,
                          reason="merge hold")
        raise eph.Refused(("the PR has a merge hold; auto-merge is unarmed" if state == "unarmed"
                           else "the PR has a merge hold; already merged")
                          + ("; " + kept if kept else ""))
    from .release_author import release_branch
    if release_branch(info):
        raise eph.Refused("release-automerge owns generated release branches; cx2 will not arm publication")
    quipu_ci_authority(repo, pr, head, info, gh)
    reviews = gh(f"repos/{repo}/pulls/{pr}/reviews?per_page=100")
    if not isinstance(reviews, list) or len(reviews) >= 100:
        raise eph.Refused("complete review history is unproved")
    # st's own review verdicts are comments (seeds#468 merged past one).
    comments = eph.pr_comments(gh, repo, pr)
    if info.get("merged") and (info.get("head") or {}).get("sha") == head:
        return read_back()
    from .release_author import DEFAULT_BOTS, release_identity, release_contents
    bots = DEFAULT_BOTS if release_bots is None else release_bots
    release_files = None
    if release_identity(info, repo, bots):
        try:
            release_files = release_contents(
                info, gh(f"repos/{repo}/pulls/{pr}/files?per_page=100"), repo, gh)
        except (RuntimeError, AttributeError, KeyError, TypeError, ValueError, OSError) as exc:
            raise eph.Refused("release metadata contents are unproved") from exc
        current = gh(f"repos/{repo}/pulls/{pr}")
        if (current.get("head") or {}).get("sha") != head:
            raise eph.Refused("the PR head moved while reading release files")
        if (current.get("base") or {}).get("sha") != (info.get("base") or {}).get("sha"):
            raise eph.Refused("the PR base moved while reading release files")
    from . import workflow_approval
    try:
        workflow_change = workflow_approval.workflow_files(repo, pr, info, gh, require=False)
    except eph.Refused as error:
        raise eph.Refused('workflow-definition guard: ' + str(error)) from error
    if workflow_change:
        if opened is not None:
            raise eph.Refused("hold and draft kept: a change under .github/ also needs a lead's "
                              "workflow approval; a person marks it ready and lifts the hold")
        if root is None:
            workflow_definition_guard(repo, pr, head, info, gh)
        return workflow_approval.awaiting(
            root, repo, pr, head, gh=gh, verdict=lambda *args: verdict,
            run=run, dry_run=dry_run)
    workflow_definition_guard(repo, pr, head, info, gh)
    if why := eph.auto_merge_gate(head, info, reviews, verdict, review_mode,
                                  repo=repo, release_files=release_files, release_bots=bots,
                                  comments=comments):
        if why.startswith("no non-author APPROVE on the current head:"):
            raise ReviewRequired(why)
        raise eph.Refused(why)
    admission_policy(repo, info, gh=gh)
    outer = veto

    def standing():
        # A queue failure can land between the gate reads above and the mutation.
        return queue_refusal(repo, pr, head, run=run) or (outer() if outer is not None else "")

    def veto():
        # Immediately before any arm or queue jump, labels included. Not before a
        # review release: there the hold it is about to remove is still set.
        if why := standing():
            return why
        current = gh(f"repos/{repo}/pulls/{pr}")
        if (current.get("node_id") != node_id or current.get("number") != pr
                or (current.get("head") or {}).get("sha") != head
                or (current.get("base") or {}).get("ref") != branch):
            return "the PR identity, head or base changed"
        return eph.merge_label_refusal(current)

    def enable():
        from . import queue_jump
        if root is None or queue_policy is None or dry_run:
            return _enable(repo, pr, head, read_back=read_back, run=run, dry_run=dry_run,
                           veto=veto)
        with queue_jump.lock(root, repo):
            state, line = read_back()
            if state != "unarmed":
                return state, line
            note = ""
            if queue_jump.eligible(info, queue_policy, priority):
                checks = gh(f"repos/{repo}/commits/{head}/check-runs?per_page=100")
                checks = checks.get("check_runs", []) if isinstance(checks, dict) else []
                status = gh(f"repos/{repo}/commits/{head}/status")
                green = (isinstance(checks, list) and 0 < len(checks) < 100
                         and all(c.get("status") == "completed"
                         and c.get("conclusion") in {"success", "neutral", "skipped"}
                         for c in eph.latest_check_runs(checks))
                         and isinstance(status, dict) and status.get("state") == "success")
                # Pending CI still belongs to GitHub's ordinary auto-merge wait.
                if green:
                    if execution := _execution.get():
                        execution.command = "queue-jump"
                    jumped, note = queue_jump.attempt(
                        repo, head, info, run=run, before_enqueue=lambda: _vetoed(veto))
                    if jumped or note == "jump refused; normal enqueue":
                        state, line = read_back()
                        if jumped and state not in {"enqueued", "merged"}:
                            raise eph.Refused("jump admission unproved; no normal enqueue attempted")
                        if state != "unarmed":
                            return state, line + "; " + note
            state, line = _enable(repo, pr, head, read_back=read_back, run=run, dry_run=False, veto=veto)
            return state, line + ("; " + note if note else "")

    def admit():
        from . import serial_landing
        if repo.casefold() == serial_landing.REPO:
            if not dry_run:
                state, line = read_back()
                if state != "unarmed":
                    return state, line  # reconcile only; no new arm is requested
            return serial_landing.admit(
                root, repo, pr, head, read=serial_read, machine=lambda witness: serial_landing.machine_read(gh=gh, run=run, witness=witness),
                perform=enable, dry_run=dry_run, selected=serial_selected)
        return enable()

    if opened is None:
        return admit()
    _vetoed(standing)
    note = review_release.perform()
    try:
        state, line = admit()
    except Vetoed as error:
        if getattr(error, "waits", False):
            # Every pass asks the same question, and the answer changes by itself.
            raise eph.Refused(f"{error}; the PR is ready and its review hold is removed") from error
        # Other passes arm a ready PR without a hold, so a veto needs its label back.
        raise eph.Refused(f"{error}; {review_release.rehold(getattr(error, 'used', False))}") from error
    except Exception as error:
        raise eph.Refused(f"{type(error).__name__}: {error}; the PR is ready and its review hold is "
                          "removed, so the next ordinary pass or a lead arms this head") from error
    return state, line + "; " + note


def _vetoed(veto):
    if veto is None:
        return
    try:
        why = veto()
    except (Exhausted, Vetoed):
        raise                                   # forge_lifecycle.MergeHeld keeps its kind
    except eph.Refused as exc:
        raise Vetoed(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - an unread veto may be the standing one
        raise Vetoed("UNKNOWN veto state immediately before arming ("
                     + type(exc).__name__ + "); auto-merge not armed") from exc
    if why:
        raise Vetoed(why + "; auto-merge not armed")


def _enable(repo, pr, head, *, read_back, run, dry_run, veto=None):
    if dry_run:
        return "dry-run", f"would enable auto-merge for {repo}#{pr}@{head}"
    state, line = read_back()
    if state != "unarmed":
        return state, line
    _vetoed(veto)
    # --auto lets GitHub wait for required checks and select its merge queue.
    # --match-head-commit prevents a race between our read and this request.
    execution = _execution.get()
    if execution:
        execution.before = state
        execution.command = "unknown"
    r = run(["gh", "pr", "merge", str(pr), "--repo", repo, "--auto", "--squash",
             "--match-head-commit", head], capture_output=True, text=True, timeout=120)
    if execution:
        execution.command = "nonzero" if r.returncode else "zero"
    if r.returncode:
        # A repeated request may lose the race to an earlier accepted request.
        # Reconcile by the same strict observer; error text is not admission.
        state, line = read_back()
        if state != "unarmed":
            return state, line + "; reconciled after nonzero command result"
        raise eph.Refused("forge refused auto-merge")
    state, line = read_back()
    if state == "unarmed":
        raise eph.Refused(line + "; exit 0 alone does not prove admission")
    return state, line


def refuse_armed(info, repo, pr, head, *, run):
    """Refused while the forge could land this head by itself as soon as its label goes."""
    node = _read_node(repo, pr, head, run=run, node_id=info.get("node_id"),
                      branch=(info.get("base") or {}).get("ref"))
    if "autoMergeRequest" not in node or node["isInMergeQueue"] or node["autoMergeRequest"] is not None:
        raise eph.Refused("auto-merge is on or the PR is in the merge queue, so the forge would land it "
                          "without another question; switch that off first")


def held_arm(repo, pr, head, *, gh, run=None):
    """Whether a hold label now stands over an arm this head already received.

    A settled admission was only ever reopened to arm again, so a hold set
    after it left the arm in place wherever no workflow removes it, and GitHub
    merged the held PR at green. The caller offers the event to the ordinary
    arm path, whose own hold check disarms and reads back. An already unarmed
    PR needs nothing. An unreadable label set or arm state raises Refused.
    """
    info = gh(f"repos/{repo}/pulls/{pr}")
    if (info.get("number") != pr or (info.get("head") or {}).get("sha") != head
            or info.get("state") != "open" or info.get("merged") is True):
        return False
    labels = info.get("labels")
    if not isinstance(labels, list) or any(
            not isinstance(x, dict) or not isinstance(x.get("name"), str) for x in labels):
        raise eph.Refused("the PR labels are unproved; cannot exclude a merge hold")
    if not any(x["name"].casefold() in {"hold", "do-not-merge"} for x in labels):
        return False
    node_id = info.get("node_id")
    branch = (info.get("base") or {}).get("ref")
    if (not isinstance(node_id, str) or not node_id
            or not isinstance(branch, str) or not branch):
        raise eph.Refused("auto-merge target node/base is unproved")
    # GraphQL, not REST auto_merge: GitHub clears that field for a queued PR.
    node = _read_node(repo, pr, head, run=run or subprocess.run, node_id=node_id, branch=branch)
    return not node["merged"] and (node["isInMergeQueue"] or node.get("autoMergeRequest") is not None)


def dropped_arm(repo, pr, head, *, gh, run=None):
    """Require fresh ready/green evidence before reopening a settled admission.

    The ordinary arm path still rechecks every gate and pins the mutation.
    """
    info = gh(f"repos/{repo}/pulls/{pr}")
    labels = info.get("labels")
    if (info.get("number") != pr or (info.get("head") or {}).get("sha") != head
            or info.get("state") != "open" or info.get("draft") is not False
            or info.get("merged") is True or "auto_merge" not in info
            or info["auto_merge"] is not None or info.get("mergeable_state") != "clean"
            or not isinstance(labels, list)
            or any(not isinstance(x, dict) or not isinstance(x.get("name"), str)
                   or x["name"].casefold() in {"hold", "do-not-merge"} for x in labels)):
        return False
    status = gh(f"repos/{repo}/commits/{head}/status")
    checks = gh(f"repos/{repo}/commits/{head}/check-runs?filter=latest&per_page=100")
    runs = checks.get("check_runs")
    green = (status.get("sha") == head
            and (status.get("state") == "success" or status.get("total_count") == 0)
            and isinstance(runs, list) and type(checks.get("total_count")) is int
            and checks["total_count"] == len(runs) and len(runs) < 100
            and bool(runs or status.get("total_count"))
            and all(isinstance(c, dict) and c.get("head_sha") == head
                    and c.get("status") == "completed"
                    and c.get("conclusion") in {"success", "neutral", "skipped"} for c in runs))
    if not green:
        return False
    # GitHub can clear REST auto_merge when the queue takes ownership.
    # Reopening the ledger requires positive evidence that both are absent.
    node_id = info.get("node_id")
    branch = (info.get("base") or {}).get("ref")
    if (not isinstance(node_id, str) or not node_id
            or not isinstance(branch, str) or not branch):
        raise eph.Refused("auto-merge target node/base is unproved")
    state, _ = observe(repo, pr, head, run=run or subprocess.run,
                       node_id=node_id, branch=branch)
    if state != "unarmed":
        return False
    # Green and unarmed is also what two failed queue runs leave behind; the
    # cron stopped arming that head, and reopening here would arm it again.
    return not queue_refusal(repo, pr, head, run=run or subprocess.run)
