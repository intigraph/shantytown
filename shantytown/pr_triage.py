"""Discover repair work during the existing PR event drain, never in a new loop."""
from . import publication_providers as providers
import json
import subprocess
import sys

from datetime import datetime, timezone

from . import ephemeral as eph, pr_events as pe
from .pr_binding import primary
from .pr_preflight import Refused

MAX_PAGES = 10
PAGE_SIZE = 100
OLD_AFTER_S = 24 * 3600
RED = {"failure", "timed_out", "action_required"}
# A merge-queue entry in any of these states is GitHub's to land or eject.
# A repair job would only refuse to move the enqueued head (each one did, at a
# full job launch), so discovery skips it. An ejected PR (UNMERGEABLE, or no
# entry) is repair work again.
QUEUED = {"QUEUED", "AWAITING_CHECKS", "MERGEABLE", "LOCKED"}
QUEUE_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    headRefOid isInMergeQueue mergeQueueEntry { state } } } }"""


def queue_state(repo, pr, head, *, gh):
    """The live merge-queue state of this exact head, or None when not queued.

    Raises ValueError when the answer cannot prove either: the caller reports
    UNKNOWN and recruits nothing for this PR.
    """
    owner, name = repo.split("/", 1)
    data = gh("graphql", "-F", f"owner={owner}", "-F", f"name={name}",
              "-F", f"number={pr}", "-f", f"query={QUEUE_QUERY}")
    node = (((data or {}).get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(node, dict) or node.get("headRefOid") != head \
            or type(node.get("isInMergeQueue")) is not bool:
        raise ValueError(f"PR #{pr} merge-queue state is unproved")
    if not node["isInMergeQueue"]:
        return None
    state = (node.get("mergeQueueEntry") or {}).get("state")
    if not isinstance(state, str):
        raise ValueError(f"PR #{pr} merge-queue entry is unproved")
    return state


def eligible(info, repo, *, forge="github"):
    """Only internal, open, non-held PRs with an in-repository head are repairable."""
    return (info.get("state") == "open" and not info.get("merged")
            and not info.get("draft") and forge in providers.SUPPORTED
            and (providers.provider_for(forge).local_trust or info.get("author_association") in eph.INSIDE)
            and (info.get("head", {}).get("repo") or {}).get("full_name") == repo
            and (info.get("base", {}).get("repo") or {}).get("full_name") == repo
            and not {x.get("name") for x in info.get("labels", [])} & {"hold", "do-not-merge"})


def reason(info, now):
    state = str(info.get("mergeable_state", "")).lower()
    # GitHub also reports blocked for missing approvals or pending required
    # checks; treating those as repair work starves the required review.
    if state == "dirty":
        return "pr-dirty"
    created = info.get("created_at")
    if isinstance(created, str):
        try:
            age = now - datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()
            if age > OLD_AFTER_S:
                return "pr-old"
        except ValueError:
            pass
    return None


def conflicted(info, *, forge="github"):
    """Whether this PR read proves a base conflict: True, False, or None while
    the forge has not decided. A head that is only behind is not a conflict."""
    mergeable = info.get("mergeable")
    if not providers.provider_for(forge).mergeable_state:
        # The only conflict signal there; a non-draft PR is unmergeable for no
        # other lasting reason.
        return None if type(mergeable) is not bool else not mergeable
    state = str(info.get("mergeable_state") or "unknown").lower()
    if state == "dirty":
        return None if mergeable is True else True
    return None if state == "unknown" or mergeable is None else False


def failing_checks(repo, pr, head, *, gh):
    """(failing, contested) at this head, as `check:NAME` and `status:CONTEXT`.

    `contested` names a failing check that a newer run of the same name has
    replaced or is replacing: another trigger adds a second run and leaves the
    old red one listed. Raises ValueError on incomplete coverage."""
    status = gh(f"repos/{repo}/commits/{head}/status")
    checks = gh(f"repos/{repo}/commits/{head}/check-runs?filter=latest&per_page=100")
    runs = checks.get("check_runs")
    if (not isinstance(runs, list) or type(checks.get("total_count")) is not int
            or checks['total_count'] != len(runs) or len(runs) > 100):
        raise ValueError(f"PR #{pr} latest-check coverage is incomplete")
    if any(not isinstance(c, dict) for c in runs):
        raise ValueError(f"PR #{pr} latest checks are malformed")
    red, newest = {}, {}
    for c in runs:
        name = c.get('name')
        if c.get('head_sha') != head or not isinstance(name, str) or not name:
            continue
        order = c['id'] if type(c.get('id')) is int else 0
        newest[name] = max(newest.get(name, 0), order)
        if c.get('status') == 'completed' and c.get('conclusion') in RED:
            red[name] = max(red.get(name, 0), order)
    failing = sorted("check:" + name for name in red)
    if status.get("state") in {"failure", "error"}:
        failing.extend(sorted({"status:" + s['context'] for s in status.get('statuses', [])
                               if s.get('state') in {'failure', 'error'} and s.get('context')})
                       or ['status:combined'])
    return failing, {"check:" + name for name in red if newest[name] > red[name]}


def discover(events, *, gh, now, selected=None):
    """Scan open PRs in repositories named by the event stream, including PRs
    with no actionable lifecycle event. Bounded pages are explicit UNKNOWN,
    never an absence claim. Return synthetic events and diagnostic problems.
    """
    found, problems = [], []
    items = {(e["repo"], e["pr"]): e["item"] for e in events if e.get("item")}
    for repo in sorted({e["repo"] for e in events}):
        try:
            for page in range(1, MAX_PAGES + 1):
                rows = gh(f"repos/{repo}/pulls?state=open&per_page={PAGE_SIZE}&page={page}")
                if not isinstance(rows, list):
                    raise ValueError("open-PR list is unreadable")
                for row in rows:
                    # List responses already carry ownership and hold fields;
                    # avoid CI reads for contributions we must never repair.
                    if selected is not None and (repo, row["number"]) not in selected:
                        continue
                    if not eligible(row, repo):
                        continue
                    pr = row["number"]
                    info = gh(f"repos/{repo}/pulls/{pr}")
                    if not eligible(info, repo):
                        continue
                    head = info.get("head", {}).get("sha")
                    if not eph._SHA.fullmatch(head or ""):
                        raise ValueError(f"PR #{pr} head is unproved")
                    why = reason(info, now)
                    failing = []
                    if why in (None, "pr-old"):
                        failing, _contested = failing_checks(repo, pr, head, gh=gh)
                        if failing:
                            why = "ci-red"
                    if why is None:
                        continue
                    try:
                        queued = queue_state(repo, pr, head, gh=gh)
                    except (RuntimeError, ValueError, OSError, KeyError, TypeError) as exc:
                        problems.append(f"{repo}#{pr}: merge-queue state UNKNOWN ({exc}); no triage")
                        continue
                    if queued in QUEUED:
                        print(f"  events: skip triage {repo}#{pr}@{head[:8]} ({why}): "
                              f"in merge queue ({queued})", file=sys.stderr)
                        continue
                    try:
                        item = primary(info.get("body"))
                    except Refused:
                        item = items.get((repo, pr))
                    ev = dict(event_id=pe.event_id(repo, pr, head, "triage"), repo=repo,
                              pr=pr, head=head, job="triage", item=item, reason=why,
                              observed_at=datetime.fromtimestamp(now, timezone.utc).isoformat())
                    if why == "ci-red":
                        ev.update(failing=failing, event_id=pe.triage_id(repo, pr, head, failing))
                    found.append(pe.parse(json.dumps(ev)))
                if len(rows) < PAGE_SIZE:
                    break
            else:
                problems.append(f"{repo}: open-PR coverage UNKNOWN (page bound {MAX_PAGES})")
        except (RuntimeError, ValueError, OSError, KeyError, TypeError) as exc:
            problems.append(f"{repo}: PR triage discovery UNKNOWN ({exc})")
    return found, problems


def _supersession_api(rec, checkout, forge_by_repo, gh):
    from . import forge_lifecycle, pr_preflight
    from .forgejo import parse_remote

    repo = rec['repo']
    source = checkout(rec)
    origin = parse_remote(pr_preflight.git(source, 'remote', 'get-url', 'origin')) if source else None
    if not origin or '/'.join(origin[1:]) != repo:
        raise eph.Refused('supersession repository origin unproved')
    forge = providers.from_host(origin[0]).name
    if rec.get('forge', forge) != forge or forge_by_repo.get(repo, forge) != forge:
        raise eph.Refused('supersession forge disagrees with repository origin')
    # A process-wide GH_HOST must not redirect a github.com lease.
    def github(path, *args, **kwargs):
        return gh(path, *args, '--hostname', 'github.com', **kwargs)

    api = forge_lifecycle.api(dict(rec, forge=forge), github)
    if providers.provider_for(forge).job_token and origin[0].lower() not in api.origin_hosts:
        raise eph.Refused('supersession forge host disagrees with repository origin')
    pr_preflight.canonical_identity(api, repo)
    return forge, api


def _contains_head(api, forge, repo, head, merged):
    if providers.provider_for(forge).compare_merge_base:
        compare = api(f'repos/{repo}/compare/{head}...{merged}')
        return (compare.get('status') in ('ahead', 'identical')
                and (compare.get('merge_base_commit') or {}).get('sha') == head)

    # Forgejo comparisons need not expose a merge base. Follow only parent
    # links rooted at the landed commit, bounding work on unrelated histories.
    from collections import deque
    pending = deque([merged])
    seen = set()
    while pending and len(seen) < 50:
        sha = pending.popleft()
        if sha in seen:
            continue
        seen.add(sha)
        commit = api(f'repos/{repo}/git/commits/{sha}')
        parents = commit.get('parents')
        if commit.get('sha') != sha or not isinstance(parents, list):
            return False
        if sha == head:
            return True
        for parent in parents:
            value = parent.get('sha')
            if not eph._SHA.fullmatch(value or ''):
                return False
            if value == head:
                return True
            pending.append(value)
    return False


def close_superseded(rec, head, replacement, summary, *, gh, checkout, forge_by_repo, root=None):
    """Close only a live attended PR-triage job's own exact head, with forge
    proof that a merged replacement contains it. No retry after a write.
    """
    if (not rec or rec.get('job') != 'triage' or not eph.source_job(rec)
            or rec.get('state') not in (eph.LIVE, eph.LAUNCHING)):
        raise eph.Refused('supersession requires a live attended PR triage job')
    repo, pr = rec['repo'], rec['pr']
    if (not eph._REPO.fullmatch(repo) or type(pr) is not int or pr < 1
            or head != rec.get('head') or not eph._SHA.fullmatch(head or '')
            or type(replacement) is not int or replacement < 1 or replacement == pr
            or not isinstance(summary, str) or not summary.strip() or len(summary) > 1500):
        raise eph.Refused('supersession needs the observed head, another PR and a bounded reason')
    path = f'repos/{repo}/pulls/{pr}'

    def original():
        info = api(path)
        if (info.get('number') != pr or info.get('merged') is not False
                or info.get('draft') is not False or not isinstance(info.get('labels'), list)
                or any(not label.get('name') for label in info['labels'])
                or not eligible(info, repo, forge=forge) or info['head']['sha'] != head
                or not info['base'].get('ref')):
            raise eph.Refused('supersession PR ownership, holds or head changed')
        return info['base']['ref']

    errors = (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired,
              TypeError, KeyError, AttributeError)
    try:
        forge, api = _supersession_api(rec, checkout, forge_by_repo, gh)
        base = original()
        other = api(f'repos/{repo}/pulls/{replacement}')
        merged = other.get('merge_commit_sha')
        if (other.get('number') != replacement or other.get('merged') is not True
                or other.get('state') != 'closed' or not eph._SHA.fullmatch(merged or '')
                or (other.get('base', {}).get('repo') or {}).get('full_name') != repo
                or other.get('base', {}).get('ref') != base):
            raise eph.Refused('replacement is not proved merged into the same repository/base')
        if not _contains_head(api, forge, repo, head, merged):
            raise eph.Refused('merged replacement does not prove it contains this PR head')
        if original() != base:
            raise eph.Refused('supersession PR base changed')
    except errors as exc:
        raise eph.Refused('supersession proof UNKNOWN; no mutation attempted') from exc

    reason = f'Superseded by #{replacement}: {summary.strip()}'
    from . import github_publication
    reason = github_publication.comment(api, repo, pr, reason, forge=forge, job=(root, rec))
    comments = f'repos/{repo}/issues/{pr}/comments'
    try:
        providers.provider_for(forge).close_superseded(api, comments, path, reason)
        closed = api(path)
        if (closed.get('number') != pr or closed.get('state') != 'closed'
                or closed.get('merged') is not False or closed['head']['sha'] != head
                or closed['base']['repo']['full_name'] != repo or closed['base']['ref'] != base):
            raise eph.Refused('supersession read-back UNKNOWN; inspect before any retry')
    except errors as exc:
        raise eph.Refused('supersession acknowledgement UNKNOWN; inspect before any retry') from exc
    return dict(repo=repo, pr=pr, replacement=replacement, closed=True, verified=True)
