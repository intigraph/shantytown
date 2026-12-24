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
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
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
# A remembered merge is read again after 7 to 13 days. The spread is per PR, so
# the hundreds learned in one pass do not all come due in one later pass.
MERGE_TTL_S = 7 * 86400
MERGE_TTL_SPREAD_S = 6 * 86400
MERGES_SCHEMA = "velocity-merges/v1"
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

    def __init__(self, host: str, hosts: Iterable[str], get: Callable, budget: Budget):
        self.host, self.hosts = host, frozenset(h.lower() for h in hosts)
        self._get, self.budget = get, budget

    def read(self, repo: str, tail: str = ""):
        timeout = self.budget.timeout()
        try:
            result = self._get(f"repos/{repo}{tail}", timeout=timeout)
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
            if self.forge == "github":
                hosts, root = {"api.github.com"}, "/repos"
            expected = f"{root}/{repo}/pulls/{match[1]}"
            if url.hostname not in hosts or url.path.lower() != expected.lower():
                raise Unknown(f"{self.host}/{repo}: pull request URL mismatch")

    def identity(self, repo: str) -> None:
        """Prove the repository exists here. A quiet one has only empty lists."""
        info = self.read(repo)
        if not isinstance(info, dict) or str(info.get("full_name")).lower() != repo.lower():
            raise Unknown(f"{self.host}/{repo}: repository identity unproved")
        self.bound(repo, info)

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


class GitHub(Provider):
    forge = "github"
    pull_path = "pull"
    short_page_ends = True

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


def github(budget: Budget, *, get=gh_get) -> Provider:
    return GitHub(GITHUB_HOST, (GITHUB_HOST,), get, budget)


def forgejo(api, budget: Budget) -> Provider:
    """`api` is a pr_preflight.ForgejoAPI, which owns the URL, token and aliases."""
    return Forgejo(urlsplit(api.base).hostname, api.origin_hosts, api, budget)


class MergeStore:
    """Proven merge commits kept between passes.

    Reading several hundred linked PRs every pass spent a third of the read
    budget to learn again that merged PRs were still merged, and a busy host
    then ran out of time. Only a proven merge into main is kept, because only
    that cannot change. An open, closed or unreadable PR is never stored.

    The file saves reads and is no evidence of its own: damage to it, or to one
    entry, costs a fresh read and never a failed census or an assumed merge.
    """

    def __init__(self, path: Path, *, now: float | None = None):
        self.path, self._now = Path(path), int(time.time() if now is None else now)
        self._lock, self._dirty = threading.Lock(), False
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            data = None
        except (OSError, ValueError, RecursionError) as exc:
            print(f"  velocity: remembered merges unreadable ({type(exc).__name__}); "
                  "reading every linked PR", file=sys.stderr)
            data = None
        rows = (data.get("merges") if isinstance(data, dict)
                and data.get("schema") == MERGES_SCHEMA else None)
        self._rows = {key: row for key, row in rows.items()
                      if self._fresh(key, row)} if isinstance(rows, dict) else {}

    @staticmethod
    def key(provider: Provider, repo: str, number: int) -> str:
        # The forge and its host: a namesake PR elsewhere is a different PR.
        return f"{provider.forge}:{provider.host}/{repo}#{number}"

    def _fresh(self, key: str, row) -> bool:
        if (not isinstance(row, dict) or type(row.get("read_at")) is not int
                or not isinstance(row.get("commit"), str) or not _OID.fullmatch(row["commit"])):
            return False
        spread = int(hashlib.sha256(key.encode()).hexdigest(), 16) % (MERGE_TTL_SPREAD_S + 1)
        # A read time in the future would otherwise never expire.
        return 0 <= self._now - row["read_at"] < MERGE_TTL_S + spread

    def get(self, key: str) -> str | None:
        row = self._rows.get(key)
        return row["commit"] if row else None

    def put(self, key: str, commit: str) -> None:
        with self._lock:
            self._rows[key] = {"commit": commit, "read_at": self._now}
            self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        try:
            write_private_json(self.path, {"schema": MERGES_SCHEMA, "merges": self._rows})
        except OSError as exc:
            print(f"  velocity: merges not remembered ({type(exc).__name__})", file=sys.stderr)
            return
        self._dirty = False


class Forges:
    """The providers one pass may use, built on first use and never substituted."""

    def __init__(self, factories: dict[str, Callable[[], Provider]]):
        self._factories, self._built = factories, {}
        self._lock = threading.Lock()
        self._proofs: dict[tuple, str | None | Unknown] = {}
        self._merges: MergeStore | None = None

    def remember(self, merges: MergeStore) -> None:
        """Answer for merges proven in an earlier pass, and keep new ones."""
        self._merges = merges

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

    def _commit(self, link):
        forge, repo, number = link
        try:
            provider = self.provider(forge)
            if self._merges is None:
                return provider.merged_commit(repo, number)
            key = self._merges.key(provider, repo, number)
            commit = self._merges.get(key)
            if commit is not None:
                provider.budget.timeout()  # a late answer fails the pass, read or not
                return commit
            commit = provider.merged_commit(repo, number)
            if commit is not None:
                self._merges.put(key, commit)
            return commit
        except BudgetSpent:
            raise
        except Unknown as exc:
            return exc

    def prefetch(self, links: Iterable[tuple]) -> None:
        """Read linked PRs concurrently; one at a time they outlast the budget."""
        todo = sorted(set(links) - set(self._proofs), key=str)
        try:
            for link, commit in zip(todo, each(todo, self._commit)):
                self._proofs[link] = commit
        finally:
            # Also when the budget ran out: the next pass then starts from the
            # merges this one did read, rather than failing the same way again.
            if self._merges is not None:
                self._merges.save()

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
