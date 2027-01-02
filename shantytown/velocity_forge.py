"""Provider-bound forge reads for the crew velocity census.

# arming: library -- called by the tend pass's velocity census only.

Every repository is read from the host its declaration names. A repository that
exists under the same owner/name on two forges is two repositories: answering
for one from the other reported a busy repository as quiet, and could prove a
merge that never happened there. So each response must also name that host and
repository back, and nothing falls through from one provider to another.

GitHub and Forgejo share the listing shapes used here. What differs (page size,
how a listing ends, where inline comments live) is on the provider class.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
import json
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Callable, Iterable
from urllib.parse import urlsplit

from .crew_velocity import (COMMENT_COVERAGE_S, MERGE_COVERAGE_S, BudgetSpent, MergeProof,
                            Unknown, _iso, _stamp, repo_row, write_private_json)

GITHUB_HOST = "github.com"
# The consumer expires a census after 15 minutes and tend runs every 12. The
# reads (90 s) and the textfile writer (30 s) must fit in the 3 minutes between.
CENSUS_BUDGET_S = 90
REQUEST_TIMEOUT_S = 30
WORKERS = 6
MAX_PAGES = 60
# A merge into main does not change, so a proven one is read again only after
# this many days. The PR number adds up to six more, so that the entries of one
# pass do not all expire in the same later pass.
MERGE_KEPT_DAYS = 7
_OID = re.compile(r"[0-9a-f]{40}")
_THREAD = re.compile(r"/(pull|pulls|issues)/\d+")
# A draft review is not submitted, and Forgejo lists review REQUESTS as reviews.
_NOT_SUBMITTED = ("PENDING", "REQUEST_REVIEW")


class Budget:
    """One deadline shared by every read of a pass."""

    def __init__(self, seconds: float = CENSUS_BUDGET_S, *, clock=time.monotonic):
        self._clock, self._end = clock, clock() + seconds

    def timeout(self) -> float:
        left = self._end - self._clock()
        if left <= 0:
            raise BudgetSpent("census read budget spent")
        return min(REQUEST_TIMEOUT_S, left)


@dataclass(frozen=True, order=True)
class Source:
    host: str
    repo: str
    forge: str

    def __str__(self):
        return f"{self.host}/{self.repo}"


class Provider:
    """Reads one forge host. `get(path, timeout=...)` returns decoded JSON."""
    forge = ""
    page_size = 100
    # Whether a page shorter than requested is the last one.
    short_page_ends = False
    pulls_filter = ""
    pull_path = "pulls"
    # (host, path prefix) of pull request API links, when they differ from web links.
    api_link: tuple[str, str] | None = None

    def __init__(self, host: str, hosts: Iterable[str], get: Callable, budget: Budget):
        self.host, self.hosts = host, frozenset(h.lower() for h in hosts)
        self._get, self.budget = get, budget
        self._identity = {}
        # repo -> head branch names of its whole open set, from work()'s own
        # listing. No entry means this pass did not prove the set.
        self.open_heads: dict[str, list[str]] = {}

    def work_timeout(self):
        # Optional reads run last and must leave time to finish the base census.
        left = self.budget.timeout() - 2
        if left <= 0:
            raise BudgetSpent("no time for work inventory")
        return min(5, left)

    def _request(self, path, timeout):
        return self._get(path, timeout=timeout)

    def read(self, repo: str, tail: str = ""):
        timeout = self.budget.timeout()
        try:
            result = self._request(f"repos/{repo}{tail}", timeout)
        except Exception as exc:  # noqa: BLE001 — never echo a forge error body
            self.budget.timeout()  # a request cut short by the deadline says so
            status = getattr(exc, "status", None)
            raise Unknown(f"{self.host}/{repo}: {self.forge} read failed "
                          f"({status or type(exc).__name__})") from None

        self.budget.timeout()
        return result

    def pages(self, repo: str, tail: str) -> list[dict]:
        """Every row of a listing, or Unknown; never a capped prefix.

        Listings are ordered by creation, so concurrent activity shifts rows
        onto a later page (a duplicate) and not past the reader.
        """
        rows: dict[int, dict] = {}
        join = "&" if "?" in tail else "?"
        for page in range(1, MAX_PAGES + 1):
            batch = self.read(repo, f"{tail}{join}per_page={self.page_size}&page={page}")
            if not isinstance(batch, list) or not all(
                    isinstance(r, dict) and type(r.get("id")) is int and r["id"] > 0
                    for r in batch):
                raise Unknown(f"{self.host}/{repo}: malformed listing page")
            if not batch:
                return list(rows.values())
            before = len(rows)
            for row in batch:
                rows.setdefault(row["id"], row)
            if self.short_page_ends and len(batch) < self.page_size:
                return list(rows.values())
            if len(rows) == before:
                raise Unknown(f"{self.host}/{repo}: listing repeated a page")
        raise Unknown(f"{self.host}/{repo}: listing exceeds {MAX_PAGES} pages")

    def bound(self, repo: str, row: dict) -> str:
        """The row's URL path, once it names this host and repository."""
        url = urlsplit(row.get("html_url") if isinstance(row.get("html_url"), str) else "")
        if ((url.hostname or "").lower() not in self.hosts
                or f"/{repo}/".lower() not in url.path.lower() + "/"):
            raise Unknown(f"{self.host}/{repo}: response names another repository")
        return url.path

    def check_pull(self, repo: str, row: dict, number: int | None = None) -> None:
        # GitHub links to its API from a web review. Forgejo uses web
        # links for both fields. Neither link may contradict the other.
        path = self.bound(repo, row)
        prefix = f"/{repo}/{self.pull_path}/"
        match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)(?:/files)?", path, re.I)
        if not match or (number is not None and match[1] != str(number)):
            raise Unknown(f"{self.host}/{repo}: pull request link mismatch")
        if "pull_request_url" in row:
            link = row["pull_request_url"]
            url = urlsplit(link if isinstance(link, str) else "")
            hosts, root = self.hosts, ""
            if self.api_link:
                hosts, root = {self.api_link[0]}, self.api_link[1]
            expected = f"{root}/{repo}/pulls/{match[1]}"
            if url.hostname not in hosts or url.path.lower() != expected.lower():
                raise Unknown(f"{self.host}/{repo}: pull request URL mismatch")

    def _keep_heads(self, repo: str, names: Iterable) -> None:
        names = list(names)
        # One unreadable branch could be the one that names an item.
        if all(isinstance(name, str) and name for name in names):
            self.open_heads[repo] = names

    def identity(self, repo: str) -> None:
        """Prove the repository exists here. A quiet one has only empty lists."""
        info = self.read(repo)
        if not isinstance(info, dict) or str(info.get("full_name")).lower() != repo.lower():
            raise Unknown(f"{self.host}/{repo}: repository identity unproved")
        self.bound(repo, info)
        self._identity[repo] = info

    def work(self, repo, stamp, previous, *, hold_labels=()):
        raise NotImplementedError

    def inline_comments(self, repo: str, reviews: list, since: str) -> list[dict]:
        raise NotImplementedError

    def repo_events(self, repo: str, cutoff: int) -> dict:
        """Merges over the baseline window and every PR comment kind over six hours."""
        # Whole hours, so an unchanged listing keeps its URL between passes and
        # a conditional request can be answered without spending API quota.
        since = (cutoff - MERGE_COVERAGE_S) // 3600 * 3600 - 3600
        window = cutoff - COMMENT_COVERAGE_S
        recent = _iso(window // 3600 * 3600)
        self.identity(repo)
        merges, active = [], []
        for row in self.pages(repo, f"/issues?state=all{self.pulls_filter}&sort=created"
                                    f"&direction=desc&since={_iso(since)}"):
            pull = row.get("pull_request")
            if pull is None and not self.pulls_filter:
                continue  # GitHub lists plain issues here too
            if not isinstance(pull, dict) or "merged_at" not in pull or type(
                    row.get("number")) is not int:
                raise Unknown(f"{self.host}/{repo}: malformed pull request row")
            self.check_pull(repo, row, row["number"])
            if pull["merged_at"]:
                merges.append(_stamp(pull["merged_at"]))
            if _stamp(row.get("updated_at")) > window:
                active.append(row["number"])
        comments = []
        for row in self.pages(repo, f"/issues/comments?sort=created&direction=asc&since={recent}"):
            thread = _THREAD.search(self.bound(repo, row))
            if thread is None:
                raise Unknown(f"{self.host}/{repo}: comment on an unknown thread kind")
            if thread[1] != "issues":
                comments.append((f"comment:{row['id']}", _stamp(row.get("created_at"))))
        reviews = [(number, row) for number in active
                   for row in self.pages(repo, f"/pulls/{number}/reviews")
                   if row.get("state") not in _NOT_SUBMITTED]
        for number, row in reviews:
            self.check_pull(repo, row, number)
            comments.append((f"review:{row['id']}", _stamp(row.get("submitted_at"))))
        comments += [(f"inline:{row['id']}", _stamp(row.get("created_at")))
                     for row in self.inline_comments(repo, reviews, recent)]
        return repo_row(since, merges, comments, cutoff) | {"forge": self.forge,
                                                            "host": self.host}

    def merged_commit(self, repo: str, number: int) -> str | None:
        """The merge commit on main, or None when the PR is not merged there."""
        row = self.read(repo, f"/pulls/{number}")
        base = row.get("base") if isinstance(row, dict) else None
        if (not isinstance(base, dict) or row.get("number") != number
                or type(row.get("merged")) is not bool or not isinstance(base.get("ref"), str)
                or str((base.get("repo") or {}).get("full_name")).lower() != repo.lower()):
            raise Unknown(f"{self.host}/{repo}#{number}: pull request identity unproved")
        self.check_pull(repo, row, number)
        if not row["merged"] or base["ref"] != "main":
            return None
        commit = row.get("merge_commit_sha")
        if not isinstance(commit, str) or not _OID.fullmatch(commit):
            raise Unknown(f"{self.host}/{repo}#{number}: merge commit unproved")
        return commit


# Fetch the open set independently of the event window. A held change can
# outlive that window. Every nested connection must prove its own coverage.
_OPEN = """
query($owner:String!, $name:String!) {
  repository(owner:$owner, name:$name) {
    nameWithOwner isArchived isLocked
    pullRequests(first:50, states:[OPEN]) {
      totalCount nodes {
        number headRefName headRefOid isDraft mergeable mergeStateStatus reviewDecision updatedAt
        baseRef {branchProtectionRule {requiredStatusChecks {context app {id}}}}
        labels(first:50) {totalCount nodes {name}}
        latestReviews(first:50) {totalCount nodes {state commit {oid}}}
        commits(last:1) {nodes {commit {oid statusCheckRollup {
          state contexts(first:100) {totalCount nodes {
            ... on CheckRun {name status conclusion checkSuite {app {id}}}
            ... on StatusContext {context state}
          }}
        }}}}
      }
    }
  }
}
"""


def gh_open(repo, *, timeout, run=subprocess.run):
    owner, name = repo.split("/")
    proc = run(["gh", "api", "--hostname", GITHUB_HOST, "graphql", "-f", f"query={_OPEN}",
                "-f", f"owner={owner}", "-f", f"name={name}"],
               capture_output=True, text=True, timeout=timeout, check=True)
    result = json.loads(proc.stdout)
    if result.get("errors"):
        raise Unknown("partial open pull requests")
    row = result["data"]["repository"]
    if row["nameWithOwner"].casefold() != repo.casefold():
        raise Unknown("open pull request repository mismatch")
    return row


def _nodes(connection):
    rows = connection["nodes"]
    if (not isinstance(rows, list) or type(connection["totalCount"]) is not int
            or len(rows) != connection["totalCount"]):
        raise Unknown("incomplete work inventory")
    return rows


def _flags(*values):
    if not all(type(v) is bool for v in values):
        raise Unknown("unknown work flag")
    return any(values)


def _held(labels, extra=()):
    from .review_hold import HOLD_NAMES
    if not isinstance(labels, list):
        raise Unknown("missing labels")
    names = {label["name"].casefold() for label in labels}
    return bool(names & (HOLD_NAMES | {name.casefold() for name in extra}))


def _require_coverage(row, checks):
    # A successful rollup covers only contexts that have reported. A required
    # check may still be absent, or a namesake may come from a different app.
    if row["mergeStateStatus"] != "CLEAN":
        raise Unknown("unresolved merge state")
    rule = row["baseRef"]["branchProtectionRule"]
    if rule is None:
        return
    required = rule["requiredStatusChecks"]
    if not isinstance(required, list):
        raise Unknown("unknown required checks")
    for requirement in required:
        name, app = requirement["context"], requirement["app"]
        if not isinstance(name, str) or not name:
            raise Unknown("invalid required context")
        matches = [c for c in checks if c.get("name", c.get("context")) == name]
        if len(matches) != 1:
            raise Unknown("missing or ambiguous required check")
        check = matches[0]
        if check.get("state", check.get("conclusion")) != "SUCCESS":
            raise Unknown("required check did not succeed")
        if app is not None and (not app["id"] or check["checkSuite"]["app"]["id"] != app["id"]):
            raise Unknown("wrong check provider")


def _github_state(row):
    if _held(_nodes(row["labels"])):
        return "held"
    if _flags(row["isDraft"]):
        return "draft"
    if row["mergeable"] == "CONFLICTING":
        return "conflict"
    if row["mergeable"] != "MERGEABLE":
        raise Unknown("unresolved mergeability")
    head = row["headRefOid"]
    reviews = _nodes(row["latestReviews"])
    decisions = {r["state"] for r in reviews if r["commit"] and r["commit"]["oid"] == head}
    if "CHANGES_REQUESTED" in decisions:
        return "changes_requested"
    if row["reviewDecision"] == "CHANGES_REQUESTED":
        raise Unknown("unbound review decision")
    commit, = row["commits"]["nodes"]
    if commit["commit"]["oid"] != head:
        raise Unknown("checks on another head")
    rollup = commit["commit"]["statusCheckRollup"]
    if rollup is None:
        if "APPROVED" in decisions and row["reviewDecision"] == "APPROVED":
            _require_coverage(row, [])
            return "approved"
        raise Unknown("no check evidence")
    checks = _nodes(rollup["contexts"])
    if not checks:
        raise Unknown("empty rollup")
    states = set()
    for check in checks:
        if "state" in check:
            states.add(check["state"])
        elif check["status"] == "COMPLETED":
            states.add(check["conclusion"])
        else:
            states.add(check["status"])
    if states & {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"}:
        return "failed"
    if states - {"SUCCESS", "NEUTRAL", "SKIPPED", "IN_PROGRESS", "QUEUED", "PENDING",
                 "WAITING", "REQUESTED"}:
        raise Unknown("unknown check state")
    if rollup["state"] == "PENDING":
        if "IN_PROGRESS" in states:
            return "running"
        if states & {"QUEUED", "PENDING", "WAITING", "REQUESTED"}:
            return "queued"
    if (rollup["state"] == "SUCCESS" and "SUCCESS" in states
            and states <= {"SUCCESS", "NEUTRAL", "SKIPPED"}):
        _require_coverage(row, checks)
        return "green"
    raise Unknown("unresolved checks")


def _work(stamp, frozen, pulls, previous, usual):
    changes, clocks, seen = [], {}, set()
    baseline = None
    for number, head, state in pulls:
        if (type(number) is not int or number <= 0 or number in seen
                or not _OID.fullmatch(head)):
            raise Unknown("invalid change identity")
        seen.add(number)
        change = {"number": number, "state": state}
        pending = state in ("queued", "running")
        if pending or state in ("approved", "green"):
            # Queue -> running and green -> approved retain continuity.
            # Exclusions, a freeze, or a head change retire the old clock.
            key = f"{number}/{head}/{'pending' if pending else 'eligible'}"
            since = previous.get(key, stamp)
            if type(since) is not int or not 0 < since <= stamp:
                raise Unknown("invalid change clock")
            clocks[key] = change["since"] = since
            if pending:
                if baseline is None:
                    baseline = usual()
                change["usual_seconds"] = baseline
        changes.append(change)
    return dict(timestamp=stamp, complete=True, frozen=frozen, changes=changes), clocks


class GitHub(Provider):
    forge = "github"
    api_link = ("api.github.com", "/repos")
    pull_path = "pull"
    short_page_ends = True

    def __init__(self, host, hosts, get, budget, *, open_pulls):
        super().__init__(host, hosts, get, budget)
        self.open_pulls = open_pulls
        # One shared provider per sweep. A widespread outage must not double
        # the request count across all the repository workers.
        self._retry = threading.Lock()

    def _request(self, path, timeout):
        try:
            return self._get(path, timeout=timeout)
        except (subprocess.TimeoutExpired, TimeoutError):
            if not self._retry.acquire(blocking=False):
                raise
            return self._get(path, timeout=self.budget.timeout())

    def _usual(self, repo, stamp):
        start = stamp - 7 * 86400
        result = self._get(f"repos/{repo}/actions/runs?status=success&event=pull_request"
                           f"&created={_iso(start)}..{_iso(stamp)}&per_page=100&page=1",
                           timeout=self.work_timeout())
        runs = result["workflow_runs"]
        if (not isinstance(runs, list) or not runs or type(result["total_count"]) is not int
                or len(runs) != result["total_count"] or len({r["id"] for r in runs}) != len(runs)):
            raise Unknown("incomplete CI history")
        durations = []
        for run in runs:
            self.bound(repo, run)
            begin, end = _stamp(run["created_at"]), _stamp(run["updated_at"])
            if run["conclusion"] != "success" or not start <= begin < end <= stamp:
                raise Unknown("invalid successful run")
            durations.append(end - begin)
        return sorted(durations)[(95 * len(durations) - 1) // 100]

    def work(self, repo, stamp, previous, *, hold_labels=()):
        if self.open_pulls is None:
            raise Unknown("no open pull request reader")
        info = self.open_pulls(repo, timeout=self.work_timeout())
        frozen = _flags(info["isArchived"], info["isLocked"])
        pulls = []
        if not frozen:
            rows = _nodes(info["pullRequests"])
            # Before the states: one change with unresolved checks ends the
            # work record, and its branch name is known all the same.
            self._keep_heads(repo, (row.get("headRefName") for row in rows))
            for row in rows:
                if not 0 < _stamp(row["updatedAt"]) <= stamp:
                    raise Unknown("pull request changed after cutoff")
                pulls.append((row["number"], row["headRefOid"], _github_state(row)))
        return _work(stamp, frozen, pulls, previous, lambda: self._usual(repo, stamp))

    def inline_comments(self, repo, reviews, since):
        rows = self.pages(repo, f"/pulls/comments?sort=created&direction=asc&since={since}")
        for row in rows:
            self.check_pull(repo, row)
        return rows


class Forgejo(Provider):
    forge = "forgejo"
    # A server may cap pages below the requested size, so only an empty page
    # ends a listing.
    page_size = 50
    # The pulls listing computes merge state per row (4-6 s a page); the issue
    # listing answers the same question in a fraction of a second.
    pulls_filter = "&type=pulls"

    def _open_pulls(self, repo):
        # Merge-state computation is expensive. Allow one extra request and
        # use the count to prove completion without an empty trailing page.
        total = None
        seen_ids, heads = set(), []
        for page in (1, 2):
            rows, count = self._get(
                f"repos/{repo}/pulls?state=open&page={page}&limit={self.page_size}",
                counted=True, timeout=self.work_timeout())
            self.work_timeout()  # A late response must leave the census reserve intact.
            if (type(count) is not int or not 0 <= count <= 2 * self.page_size
                    or (total is not None and count != total)):
                raise Unknown("inconsistent pull count")
            total = count
            remaining = total - (page - 1) * self.page_size
            if not isinstance(rows, list) or len(rows) != min(remaining, self.page_size):
                raise Unknown("incomplete pull inventory")
            for row in rows:
                # _work also checks repository-local numbers across all pages.
                if "id" in row:
                    key = row["id"]
                    if type(key) is not int or key <= 0 or key in seen_ids:
                        raise Unknown("invalid pull identity")
                    seen_ids.add(key)
            heads += [(row.get("head") or {}).get("ref") for row in rows]
            # Before the last page is handed out. The reader stops at the first
            # change it cannot judge, and then asks for no further page.
            if remaining <= self.page_size:
                self._keep_heads(repo, heads)
            yield from rows
            if remaining <= self.page_size:
                return

    def work(self, repo, stamp, previous, *, hold_labels=()):
        info = self._identity[repo]
        frozen = _flags(info["archived"]) or not _flags(info["allow_pull_requests"])
        pulls = []
        if not frozen:
            for row in self._open_pulls(repo):
                self.check_pull(repo, row, row["number"])
                if row["state"] != "open" or not 0 < _stamp(row["updated_at"]) <= stamp:
                    raise Unknown("inconsistent pull inventory")
                if _held(row["labels"], hold_labels):
                    state = "held"
                elif _flags(row["draft"]):
                    state = "draft"
                else:
                    # Actions alone cannot prove review and required check
                    # coverage for a Forgejo head. Keep rate alerting here.
                    raise Unknown("missing head checks")
                pulls.append((row["number"], row["head"]["sha"], state))
        return _work(stamp, frozen, pulls, previous, None)

    def inline_comments(self, repo, reviews, since):
        # No repository-wide listing exists. A reply joins its original review,
        # so an old review on an active PR can still hold a new comment.
        out = []
        for number, review in reviews:
            count = review.get("comments_count")
            if type(count) is not int:
                raise Unknown(f"{self.host}/{repo}#{number}: review comment count unreadable")
            if not count:
                continue
            rows = self.read(repo, f"/pulls/{number}/reviews/{review['id']}/comments")
            if not isinstance(rows, list) or len(rows) < count or not all(
                    isinstance(r, dict) and type(r.get("id")) is int for r in rows):
                raise Unknown(f"{self.host}/{repo}#{number}: inline comments incomplete")
            for row in rows:
                self.check_pull(repo, row, number)
                if row.get("pull_request_review_id", review["id"]) != review["id"]:
                    raise Unknown(f"{self.host}/{repo}#{number}: inline review mismatch")
            out += rows
        return out


def gh_get(path: str, *, timeout: float, run=subprocess.run):
    """GET through the GitHub CLI, pinned so GH_HOST cannot redirect it."""
    proc = run(["gh", "api", "--hostname", GITHUB_HOST, path],
               capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError("gh api failed")
    return json.loads(proc.stdout)


def github(budget: Budget, *, get=gh_get, open_pulls=None) -> Provider:
    # An injected REST transport must never silently fall through to a live CLI.
    if open_pulls is None and get is gh_get:
        open_pulls = gh_open
    return GitHub(GITHUB_HOST, (GITHUB_HOST,), get, budget, open_pulls=open_pulls)


def forgejo(api, budget: Budget) -> Provider:
    """`api` is a pr_preflight.ForgejoAPI, which owns the URL, token and aliases."""
    return Forgejo(urlsplit(api.base).hostname, api.origin_hosts, api, budget)


class Forges:
    """The providers one pass may use, built on first use and never substituted."""

    def __init__(self, factories: dict[str, Callable[[], Provider]]):
        self._factories, self._built = factories, {}
        self._lock = threading.Lock()
        self._proofs: dict[tuple, str | None | Unknown] = {}
        self._kept_path: Path | None = None
        self._kept: dict[str, list] = {}

    def remember(self, path: Path) -> None:
        """Keep proven merges in `path` from one pass to the next.

        Only a merge with its exact commit is kept. An open, closed or
        unreadable PR is read on every pass. The file saves reads and nothing
        else: a missing or damaged one, or a damaged entry, means those PRs
        are read again.
        """
        now, kept = time.time(), {}
        try:
            rows = json.loads(Path(path).read_text())
        except (OSError, ValueError):
            rows = {}
        for key, row in (rows.items() if isinstance(rows, dict) else ()):
            number = key.rpartition("#")[2]
            if (not number.isdecimal() or not isinstance(row, list) or len(row) != 2
                    or not isinstance(row[0], str) or not _OID.fullmatch(row[0])
                    or type(row[1]) is not int):
                continue
            days = MERGE_KEPT_DAYS + int(number) % 7
            if 0 <= now - row[1] < days * 86400:
                kept[key] = row
        with self._lock:
            self._kept_path, self._kept = Path(path), kept

    def provider(self, forge: str) -> Provider:
        with self._lock:
            if forge not in self._built:
                factory = self._factories.get(forge)
                if factory is None:
                    raise Unknown(f"no provider for forge {forge!r}")
                try:
                    self._built[forge] = factory()
                except Exception as exc:  # noqa: BLE001 — credential errors stay unprinted
                    self._built[forge] = Unknown(
                        f"{forge} provider unavailable ({type(exc).__name__})")
            found = self._built[forge]
        if isinstance(found, Unknown):
            raise found
        return found

    def inventory(self, declared: Iterable[str]) -> dict[str, Source]:
        """Census name -> source for each declared `host/owner/name`.

        The census name stays `owner/name`, the label existing series carry.
        Two forges with the same owner/name each get a host-qualified label
        instead, in the one-slash form the exporter accepts.
        """
        found = []
        for entry in declared:
            host, _, repo = entry.partition("/")
            if "/" not in repo:
                raise Unknown(f"{entry}: declare the source host as host/{entry}")
            provider = self.provider("github" if host.lower() == GITHUB_HOST else "forgejo")
            if host.lower() not in provider.hosts:
                raise Unknown(f"{entry}: host is not a configured forge")
            found.append(Source(provider.host, repo, provider.forge))
        folded = [str(s).lower() for s in found]
        if len(set(folded)) != len(folded):
            raise Unknown("a repository is declared twice")
        names = [s.repo.lower() for s in found]
        out = {s.repo if names.count(s.repo.lower()) == 1
               else f"{s.host}/{s.repo.replace('/', '.')}": s for s in found}
        if len(out) != len(found):
            raise Unknown("repository census names collide")
        return out

    def repo_events(self, source: Source, cutoff: int) -> dict:
        return self.provider(source.forge).repo_events(source.repo, cutoff)

    def repo_work(self, source: Source, cutoff: int, previous: dict, forge_hold_labels: dict):
        provider = self.provider(source.forge)
        return provider.work(source.repo, cutoff, previous,
                             hold_labels=forge_hold_labels.get(source.repo, ()))

    def open_heads(self, source: Source) -> list[str] | None:
        """Open PR branches that repo_work already listed, or None. Reads nothing."""
        return self.provider(source.forge).open_heads.get(source.repo)

    def _commit(self, link):
        forge, repo, number = link
        try:
            provider = self.provider(forge)
            # The host is part of the key: a namesake elsewhere proves nothing.
            key = f"{forge}:{provider.host}/{repo}#{number}"
            with self._lock:
                known = self._kept.get(key)
            if known:
                return known[0]
            commit = provider.merged_commit(repo, number)
            if commit is not None and self._kept_path:
                with self._lock:
                    self._kept[key] = [commit, int(time.time())]
            return commit
        except BudgetSpent:
            raise
        except Unknown as exc:
            return exc

    def prefetch(self, links: Iterable[tuple]) -> None:
        """Read linked PRs concurrently; one at a time they outlast the budget."""
        todo = sorted(set(links) - set(self._proofs), key=str)
        before = len(self._kept)
        try:
            for link, commit in zip(todo, each(todo, self._commit)):
                self._proofs[link] = commit
        finally:
            # Also when the budget ran out: the next pass then starts further on.
            if self._kept_path and len(self._kept) != before:
                try:
                    write_private_json(self._kept_path, self._kept)
                except OSError:
                    pass  # The next pass reads these PRs again.

    def merge_proof(self, links: Iterable[tuple[str | None, str, int]]) -> MergeProof:
        """Merge state over ALL of an item's linked (forge, repo, PR) links.

        Any unreadable link makes the whole answer UNKNOWN: "none merged" from
        a read that failed halfway is the guess the checker exists to avoid. A
        link with no recorded forge is unreadable too, because the same
        owner/name#number may be a different, merged PR on the other forge.
        """
        links = set(links)
        self.prefetch(links)
        merged = []
        for forge, repo, number in links:
            commit = self._proofs[forge, repo, number]
            if isinstance(commit, Unknown):
                return MergeProof("unknown")
            if commit is not None:
                merged.append((f"{self.provider(forge).host}/{repo}", number, commit))
        if not merged:
            return MergeProof("none")
        merged.sort()
        repo, _number, commit = merged[-1]
        proof = ", ".join(f"{r}#{n}@{c}" for r, n, c in merged)
        whole = len(merged) == len(links)
        return MergeProof("merged" if whole else "partial", repo, commit,
                          whole_scope=whole, proof=proof)


def each(items: Iterable, read: Callable) -> list:
    """read() over items concurrently, in order; the first failure stops the rest."""
    pool = ThreadPoolExecutor(WORKERS)
    try:
        return list(pool.map(read, items))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def forges(forgejo_api: Callable, budget: Budget) -> Forges:
    return Forges({"github": partial(github, budget),
                   "forgejo": lambda: forgejo(forgejo_api(), budget)})
