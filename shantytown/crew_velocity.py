"""Crew velocity census for the fleet-tend pass, and the stale-ready checker.

The detector that alerts on a velocity lull lives in the monitoring repository
and reads a `crew-velocity/v1` JSON census through its own textfile writer.
That writer has no tracker or forge authority, so everything it needs is
collected HERE, on the existing tend cadence, and nowhere else: no watcher, no
loop, no new credentials.

Two rules govern every function in this module:

* A PARTIAL READ IS NOT A SMALL NUMBER. Any source that could not be read, or
  returned a page that may have been truncated, makes the whole census
  `complete: false`. The exporter then replaces its previous sample with a zero
  timestamp, and a stopped producer simply expires. Reporting zero merges for a
  repository nobody could read would fire the lull alert on our own blindness,
  or worse, hide a real lull behind a stale count.
* CLOSING A STALE-READY ITEM IS A MUTATION ON SOMEBODY ELSE'S BOARD. It is one
  write that closes the item and commits the exact merged refs as its comment,
  conditional on the revision that was read, and only after every linked PR is
  proven merged and the children are inventoried. A check followed by an
  unconditional close would race the very edits that make an item not stale.
  The close is read back, and every uncertain step leaves the candidate in
  `unverified`, which the census exports for manual review.

Comment churn counts conversation comments, reviews and inline comments.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from typing import Callable, Iterable

SCHEMA = "crew-velocity/v1"
# The exporter rejects a repository whose coverage starts after
# cutoff - 7d - 1h: the seven-day baseline needs the hour BEFORE each offset.
MERGE_COVERAGE_S = 7 * 86400 + 3600
COMMENT_COVERAGE_S = 6 * 3600
NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}(?:/[A-Za-z0-9_.-]{1,100})?")
# A page that comes back exactly full may have been truncated.
PAGE_LIMIT = 1000


class Unknown(Exception):
    """A source could not be read completely. The census becomes partial."""


# ---------------------------------------------------------------- lanes

def lane_rows(eph_records: Iterable[dict], harness_caps: dict[str, int], *,
              host_cap: int, governor_room: dict[str, int | None],
              paused: bool = False) -> dict[str, dict]:
    """Live ephemeral jobs and the slots the governor currently allows, per lane.

    Persistent agents are excluded from the numerator by construction (only
    ephemeral ledger records are counted) and from the denominator by
    `governor_room`, which is the governor ceiling minus the persistent agents
    already charged to that lane. The allowance is the strictest of the harness
    cap, the host cap and that room: a lane the governor has held cannot be
    reported as having idle slots, or a deliberate hold would read as a lull.
    """
    live = {lane: 0 for lane in harness_caps}
    for rec in eph_records:
        lane = rec.get("harness")
        if lane not in live:
            raise Unknown(f"live job {rec.get('name')!r} runs on an undeclared lane {lane!r}")
        live[lane] += 1
    rows = {}
    for lane, cap in sorted(harness_caps.items()):
        if lane not in governor_room:
            raise Unknown(f"no governor reading for lane {lane}")
        room = governor_room[lane]
        allowed = 0 if paused else min(cap, host_cap)
        if room is not None:
            allowed = min(allowed, max(0, room))
        rows[lane] = {"live_eph": live[lane], "allowed": max(0, allowed)}
    return rows


# ---------------------------------------------------------------- ready & idle

def ready_priority(rows: Iterable[dict]) -> tuple[int, int]:
    """Ready P0 and P1 counts. An unstated priority is neither, not P2."""
    p0 = p1 = 0
    for row in rows:
        priority = row.get("priority")
        if priority == 0:
            p0 += 1
        elif priority == 1:
            p1 += 1
    return p0, p1


@dataclass(frozen=True)
class LeadObservation:
    ready: int                  # ready items assigned to this lead
    live_jobs: int              # live ephemeral jobs this lead dispatched
    last_dispatch: float | None  # newest spawn by this lead, if any


def lead_observations(leads: Iterable[str], ready_rows: Iterable[dict],
                      eph_records: Iterable[dict], live_names: set[str]) -> dict:
    ready_rows, eph_records = list(ready_rows), list(eph_records)
    out = {}
    for lead in sorted(set(leads)):
        mine = [r for r in eph_records if r.get("spawned_by") == lead]
        stamps = [r["spawned_at"] for r in mine
                  if isinstance(r.get("spawned_at"), (int, float))]
        out[lead] = LeadObservation(
            ready=sum(1 for r in ready_rows if r.get("assignee") == lead),
            live_jobs=sum(1 for r in mine if r.get("name") in live_names),
            last_dispatch=max(stamps) if stamps else None)
    return out


def advance_idle(previous: dict, observed: dict[str, LeadObservation],
                 now: float) -> tuple[dict[str, int], dict[str, float]]:
    """Continuous idle-with-ready seconds per lead, and the state to persist.

    The clock resets on an empty ready queue, on a live dispatched job, and on
    any dispatch newer than the start of the idle run. A lead seen for the first
    time starts at zero rather than at its last dispatch: we cannot know the
    queue was non-empty back then, and an invented hour of idleness pages a lead
    for nothing.
    """
    seconds, state = {}, {}
    for lead, obs in observed.items():
        if obs.ready <= 0 or obs.live_jobs > 0:
            seconds[lead] = 0
            continue
        since = previous.get(lead)
        if not isinstance(since, (int, float)) or since > now:
            since = now
        if obs.last_dispatch is not None and obs.last_dispatch > since:
            since = min(obs.last_dispatch, now)
        state[lead] = since
        seconds[lead] = int(now - since)
    return seconds, state


# ---------------------------------------------------------------- repositories

def repo_row(since: int, merges: Iterable[int], comments: Iterable[tuple[str, int]],
             cutoff: int) -> dict:
    """One repository's events at the common cutoff.

    Windows exclude the left endpoint and include the cutoff, so an event AT the
    cutoff counts and one after it is left for the next pass. Comments are
    deduplicated by source ID: the same review read through two listings is one
    comment, not two, or churn would be double-counted.
    """
    if since > cutoff - MERGE_COVERAGE_S:
        raise Unknown("merge coverage shorter than the seven-day baseline")
    merged = sorted((int(t) for t in merges if since < t <= cutoff), reverse=True)
    seen = {}
    for source_id, stamp in comments:
        if cutoff - COMMENT_COVERAGE_S < stamp <= cutoff:
            seen.setdefault(str(source_id), int(stamp))
    return {"since": int(since), "merges": merged,
            "comments": sorted(seen.values(), reverse=True)}


def _stamp(value) -> int:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        raise Unknown(f"unreadable event time {value!r}") from None


def _iso(stamp: int) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# The repository review-comment listing pages at most 100 rows.
INLINE_PAGE = 100
INLINE_PAGES = 5


def gh_inline_comments(repo: str, cutoff: int, *, run=subprocess.run,
                       timeout: float = 30) -> list[tuple[str, int]]:
    """Inline (diff) review comments created in the six-hour comment window.

    `gh pr list` returns reviews and conversation comments but not the comments
    left on diff lines, so a review of twenty inline remarks counted once and
    review churn read as calm. This reads the repository-wide listing newest
    first, at most INLINE_PAGES pages; it stops at the first page that ends
    before the window. Every page full and still inside the window is UNKNOWN,
    never a capped count. Source IDs are GraphQL node IDs, the same namespace
    as the other comment kinds, so repo_row's deduplication holds across them.
    """
    start = cutoff - COMMENT_COVERAGE_S
    out = []
    for page in range(1, INLINE_PAGES + 1):
        try:
            proc = run(["gh", "api", "--method", "GET", f"repos/{repo}/pulls/comments",
                        "-f", "sort=created", "-f", "direction=desc",
                        "-f", f"since={_iso(start)}", "-f", f"per_page={INLINE_PAGE}",
                        "-f", f"page={page}"],
                       capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unknown(f"{repo}: inline comment read failed ({type(exc).__name__})") from None
        if proc.returncode != 0:
            raise Unknown(f"{repo}: inline comment read exited {proc.returncode}")
        try:
            rows = json.loads(proc.stdout)
        except ValueError:
            raise Unknown(f"{repo}: inline comment read returned non-JSON") from None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise Unknown(f"{repo}: inline comment read returned a non-list")
        stamps = [(row.get("node_id"), _stamp(row.get("created_at"))) for row in rows]
        out.extend(stamps)
        if len(rows) < INLINE_PAGE or min(stamp for _, stamp in stamps) <= start:
            return out
    raise Unknown(f"{repo}: inline comments exceed {INLINE_PAGES} pages")


def gh_repo_events(repo: str, cutoff: int, *, run=subprocess.run, timeout: float = 30) -> dict:
    """Merged PRs over the baseline window and PR comments over six hours.

    Read with the forge CLI the tend host already uses; no new credential. A
    listing that fills its page is treated as truncated and makes the read
    UNKNOWN rather than silently undercounting a busy repository.
    """
    since = cutoff - MERGE_COVERAGE_S - 3600

    def listing(*args):
        try:
            proc = run(["gh", "pr", "list", "-R", repo, "--limit", str(PAGE_LIMIT), *args],
                       capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unknown(f"{repo}: forge read failed ({type(exc).__name__})") from None
        if proc.returncode != 0:
            raise Unknown(f"{repo}: forge read exited {proc.returncode}")
        try:
            rows = json.loads(proc.stdout)
        except ValueError:
            raise Unknown(f"{repo}: forge read returned non-JSON") from None
        if not isinstance(rows, list):
            raise Unknown(f"{repo}: forge read returned a non-list")
        if len(rows) >= PAGE_LIMIT:
            raise Unknown(f"{repo}: forge listing may be truncated")
        return rows

    merged = listing("--state", "merged", "--search", f"merged:>={_iso(since)}",
                     "--json", "number,mergedAt")
    active = listing("--state", "all", "--search",
                     f"updated:>={_iso(cutoff - COMMENT_COVERAGE_S)}",
                     "--json", "number,comments,reviews")
    comments = []
    for pr in active:
        for row in pr.get("comments") or []:
            comments.append((row.get("id") or row.get("url"), _stamp(row.get("createdAt"))))
        for row in pr.get("reviews") or []:
            comments.append((row.get("id"), _stamp(row.get("submittedAt"))))
    comments.extend(gh_inline_comments(repo, cutoff, run=run, timeout=timeout))
    if any(not isinstance(source, str) or not source for source, _ in comments):
        raise Unknown(f"{repo}: comment without a source ID")
    return repo_row(since, [_stamp(pr.get("mergedAt")) for pr in merged], comments, cutoff)


# ---------------------------------------------------------------- stale ready

# A parent whose child list is longer than this is not inventoried: a bounded
# read that might be cut short cannot prove "no open children".
CHILD_LIMIT = 200
_OID = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class ItemRead:
    """One exact tracker read. `revision` None means UNKNOWN, never zero.

    `open_children` None means the child inventory could not be read
    completely; `comments` None means the comment history was not read.
    """
    id: str
    revision: int | None
    status: str
    labels: tuple = ()
    open_children: int | None = None
    deferred: bool = False
    blocked: bool = False
    comments: tuple | None = None
    closed_children: tuple[str, ...] | None = None


def valid_children(parent, ids):
    return (isinstance(ids, tuple) and len(ids) <= CHILD_LIMIT
            and all(isinstance(i, str) and i != parent and re.fullmatch(r"[^\s\x00]+", i)
                    for i in ids)
            and len(set(ids)) == len(ids))


def item_from_row(row: dict, item_id: str) -> ItemRead:
    """An ItemRead from one full `show --json --all-comments` row.

    The child inventory is the row's parent-child dependents. Anything that is
    not a well-formed bounded list leaves it UNKNOWN rather than zero, because
    "no children" is what licenses closing a parent.
    """
    if not isinstance(row, dict) or row.get("id") != item_id:
        raise Unknown(f"{item_id}: read returned a different item")
    revision = row.get("revision")
    if type(revision) is not int or revision < 1:
        revision = None
    status = row.get("status") if isinstance(row.get("status"), str) else "UNKNOWN"
    labels = row.get("labels")
    if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
        raise Unknown("labels unreadable")
    if (any(row.get(key, False) is not False for key in ("partial", "truncated", "has_more"))
            or row.get("complete", True) is not True):
        raise Unknown("partial item read")

    def edges(key):
        rows = row.get(key)
        if not isinstance(rows, list) or len(rows) > CHILD_LIMIT:
            return None
        if any(not isinstance(r, dict) or not all(isinstance(r.get(k), str) and r.get(k)
                                                  for k in ("id", "status", "dependency_type"))
               for r in rows):
            return None
        count = row.get(key + "_count", len(rows))
        if (type(count) is not int or count != len(rows)
                or row.get(key + "_complete", True) is not True
                or any(row.get(key + suffix, False) is not False
                       for suffix in ("_partial", "_truncated", "_has_more"))
                or not valid_children(item_id, tuple(r["id"] for r in rows))):
            return None
        return rows

    dependents, dependencies = edges("dependents"), edges("dependencies")
    open_children = None if dependents is None else sum(
        1 for r in dependents
        if r["dependency_type"] == "parent-child" and r["status"] != "closed")
    closed_children = None
    if open_children == 0:
        closed_children = tuple(sorted(r["id"] for r in dependents
                                       if r["dependency_type"] == "parent-child"))
    # An unreadable blocker list cannot prove the item unblocked.
    blocked = (status == "blocked" or dependencies is None or any(
        r["dependency_type"] == "blocks" and r["status"] != "closed" for r in dependencies))
    comments = row.get("comments")
    texts = (tuple(c.get("text") for c in comments if isinstance(c, dict))
             if isinstance(comments, list) else None)
    return ItemRead(id=item_id, revision=revision, status=status,
                    labels=tuple(labels), open_children=open_children, closed_children=closed_children,
                    deferred=status == "deferred" or bool(row.get("defer_until")),
                    blocked=blocked, comments=texts)


@dataclass(frozen=True)
class MergeProof:
    """`state` is "merged" only when every linked PR merged into main.

    `whole_scope` is a separate claim the binding makes: every linked PR is
    merged with an exact commit AND no job is still working the item. One
    merged slice of a multi-slice item is common, so "merged" alone never
    licenses closing it. `proof` lists every repo#number@commit it rests on.
    """
    state: str              # merged | partial | none | unknown
    repo: str = ""
    ref: str = ""
    whole_scope: bool = False
    proof: str = ""


def gh_merge_proof(links: Iterable[tuple[str, int]], *, run=subprocess.run,
                   timeout: float = 30) -> MergeProof:
    """Merge state over ALL of an item's linked PRs, with exact merge commits.

    Any unreadable link makes the whole answer UNKNOWN: "none merged" from a
    read that failed halfway is exactly the guess this checker exists to avoid.
    Some merged and some not is "partial", which is never closed. A merged PR
    whose merge commit is not a full object id is UNKNOWN, not merged.
    whole_scope is True only when every link is merged; the binding withdraws
    it again while a job for the item is still live.
    """
    links = sorted(set(links))
    merged = []
    for repo, number in links:
        try:
            proc = run(["gh", "pr", "view", str(number), "-R", repo, "--json",
                        "state,baseRefName,mergeCommit"],
                       capture_output=True, text=True, timeout=timeout)
            row = json.loads(proc.stdout) if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            row = None
        if not isinstance(row, dict):
            return MergeProof("unknown")
        if row.get("state") == "MERGED" and row.get("baseRefName") == "main":
            commit = (row.get("mergeCommit") or {}).get("oid") or ""
            if not _OID.fullmatch(commit):
                return MergeProof("unknown")
            merged.append((repo, number, commit))
    if not merged:
        return MergeProof("none")
    repo, _number, commit = merged[-1]
    proof = ", ".join(f"{r}#{n}@{c}" for r, n, c in merged)
    if len(merged) < len(links):
        return MergeProof("partial", repo, commit, proof=proof)
    return MergeProof("merged", repo, commit, whole_scope=True, proof=proof)


# Masrani's exclusions from the sweep that motivated this checker.
POST_MERGE_LABELS = frozenset({"post-merge-acceptance", "acceptance:post-merge",
                               "needs:post-merge-acceptance"})


def exclusion(item: ItemRead) -> str | None:
    if item.status not in ("open", "ready"):
        return f"status {item.status}"
    if item.deferred:
        return "deferred"
    if item.blocked:
        return "blocked"
    if item.open_children is None:
        return "children UNKNOWN"
    if item.open_children:
        return f"parent with {item.open_children} open children"
    if not valid_children(item.id, item.closed_children):
        return "children UNKNOWN"
    if POST_MERGE_LABELS & set(item.labels):
        return "post-merge acceptance"
    return None


class CloseConflict(Exception):
    """The fenced close was refused because the item moved; nothing was written."""


def close_body(proof: MergeProof) -> str:
    return f"Merged on main: {proof.proof}"


@dataclass
class StaleReady:
    """Counts the stale-ready signal and, only when asked, closes fenced items.

    Ports are injected so the closure path is exercised with fakes:
      read(item_id) -> ItemRead
      proof(item_id) -> MergeProof
      close(item_id, body, if_revision, closed_children) -> None
          ONE write: close the item and commit `body` as its comment in the
          same transaction, only at the observed revision and closed child set. Raises
          CloseConflict when the fence refused (nothing written); any other
          raise is an unknown outcome.
    `fences_children` says whether the transaction also covers the item's
    child membership and child status. Without it, a child opened between the
    inventory read and the close would be closed over, so no close is sent.
    """
    ledger: Path
    read: Callable[[str], ItemRead]
    proof: Callable[[str], MergeProof]
    close: Callable[[str, str, int, tuple[str, ...]], None] | None = None
    fences_children: bool = False
    log: Callable[[str], None] = lambda _msg: None
    scope_accepted: Callable[[ItemRead, MergeProof], bool] | None = None
    _state: dict = field(default_factory=dict, init=False)

    def __post_init__(self):
        try:
            self._state = json.loads(self.ledger.read_text())
        except FileNotFoundError:
            self._state = {}
        except (OSError, ValueError) as exc:
            # An unreadable ledger may hide an attempted close; never retry blind.
            raise Unknown(f"stale-ready ledger unreadable ({type(exc).__name__})") from None
        if not isinstance(self._state, dict):
            raise Unknown("stale-ready ledger is not an object")

    def _save(self):
        write_private_json(self.ledger, self._state)

    def _unverified(self, item_id, why, **extra):
        row = self._state.setdefault(item_id, {})
        row.update(extra, state="unverified", why=why)
        self.log(f"stale-ready {item_id}: UNVERIFIED for manual review ({why})")

    def sweep(self, candidates: Iterable[str]) -> dict:
        """Return {"merged_on_main", "unverified", "closed"} for this pass."""
        merged = closed = 0
        candidates = set(candidates)
        # Unverified rows outlive the ready queue: they wait for manual review,
        # and an attempted close is remembered so it is never sent twice.
        # Plain observations are rebuilt every pass.
        for item_id in [k for k, row in self._state.items()
                        if k not in candidates and row.get("state") in ("observed", "closed")]:
            del self._state[item_id]
        for item_id in sorted(candidates):
            try:
                found = self._one(item_id)
            except Exception as exc:  # noqa: BLE001 — any failure is UNKNOWN
                self._unverified(item_id, f"{type(exc).__name__}")
                found = "unverified"
            merged += found in ("merged", "closed", "unverified-merged")
            closed += found == "closed"
        self._save()
        unverified = sum(1 for row in self._state.values() if row.get("state") == "unverified")
        return {"merged_on_main": merged, "unverified": unverified, "closed": closed}

    def _landed(self, item_id: str, body: str, fence: int) -> ItemRead | None:
        """The item as read back, if it shows OUR close: closed, past the fence,
        with the exact body committed. None when that is not proven."""
        after = self.read(item_id)
        if (after.id == item_id and after.status == "closed" and type(after.revision) is int
                and after.open_children == 0 and valid_children(item_id, after.closed_children)
                and list(after.closed_children) == self._state[item_id].get("closed_children")
                and after.revision > fence and after.comments is not None
                and body in after.comments):
            return after
        return None

    def _one(self, item_id: str) -> str:
        row = self._state.get(item_id, {})
        item = self.read(item_id)
        if row.get("state") in ("closing", "unverified") and "fence" in row:
            # A close was sent and its outcome never proven. Read it back
            # before anything else; a lost acknowledgement is not a failure,
            # and an unproven one is never sent a second time.
            after = self._landed(item_id, row["body"], row["fence"])
            if after is not None:
                self._state[item_id] = dict(row, state="closed", closed_revision=after.revision)
                self._state[item_id].pop("why", None)
                return "closed"
            if row.get("state") == "closing":
                self._unverified(item_id, "earlier close outcome UNKNOWN")
            return "unverified-merged"
        if item.id != item_id or type(item.revision) is not int or item.revision < 1:
            self._unverified(item_id, "revision UNKNOWN")
            return "unverified"
        proof = self.proof(item_id)
        if proof.state != "merged":
            if proof.state == "unknown":
                self._unverified(item_id, "merge proof UNKNOWN")
                return "unverified"
            if proof.state == "partial" and not exclusion(item):
                self._unverified(item_id, f"partial merge ({proof.proof})")
                return "unverified-merged"
            self._state.pop(item_id, None)
            return "none"
        if not (proof.repo and proof.ref and proof.proof):
            self._unverified(item_id, "merged without an exact ref")
            return "unverified-merged"
        if row.get("state") == "unverified" and row.get("proof") != proof.proof:
            # New merge evidence; reconcile from scratch.
            row = {}
        excluded = exclusion(item)
        record = {"item": item_id, "revision": item.revision, "repo": proof.repo,
                  "ref": proof.ref, "proof": proof.proof}
        if excluded == "children UNKNOWN":
            self._unverified(item_id, excluded, **record)
            return "unverified-merged"
        if excluded:
            # A parent awaiting children or a post-merge acceptance is open on
            # purpose; counting it would hold the stale signal above zero forever.
            self._state.pop(item_id, None)
            return "excluded"
        if self.scope_accepted is not None and not self.scope_accepted(item, proof):
            self._unverified(item_id, "scope acceptance UNKNOWN", **record)
            return "unverified"
        if self.close is None:
            self._state[item_id] = dict(row, **record, state=row.get("state", "observed"))
            return "merged"
        if row.get("state") == "unverified" and row.get("why") != "scope acceptance UNKNOWN":
            # Waiting for manual review; the same evidence is not retried.
            return "unverified-merged"
        if not proof.whole_scope:
            self._unverified(item_id, "whole scope not proven", **record)
            return "unverified-merged"
        if not self.fences_children:
            self._unverified(item_id, "close fence does not cover children", **record)
            return "unverified-merged"
        record["closed_children"] = list(item.closed_children)
        body, fence = close_body(proof), item.revision
        # Record the intent BEFORE the write: a crash after the send must make
        # the next pass read back, never send a second close.
        self._state[item_id] = dict(record, state="closing", body=body, fence=fence)
        self._save()
        try:
            self.close(item_id, body, fence, item.closed_children)
        except CloseConflict:
            # The item moved after our read. A previous pass may have closed it.
            after = self._landed(item_id, body, fence)
            if after is not None:
                self._state[item_id] = dict(record, state="closed", body=body,
                                            closed_revision=after.revision)
                return "closed"
            self._unverified(item_id, "revision moved before the close", **record)
            return "unverified-merged"
        except Exception as exc:  # noqa: BLE001 — outcome unproven
            self._unverified(item_id, f"close outcome UNKNOWN ({type(exc).__name__})",
                             **record, body=body, fence=fence)
            return "unverified-merged"
        after = self._landed(item_id, body, fence)
        if after is None:
            self._unverified(item_id, "close not read back", **record, body=body, fence=fence)
            return "unverified-merged"
        self._state[item_id] = dict(record, state="closed", body=body,
                                    closed_revision=after.revision)
        return "closed"


# ---------------------------------------------------------------- census & publication

def census(*, timestamp: int, lanes: dict, ready: tuple[int, int], idle: dict,
           repos: dict, stale: dict) -> dict:
    """Assemble and validate one complete census; raise Unknown if it is not."""
    for key, rows in (("lanes", lanes), ("idle_with_ready_seconds", idle), ("repos", repos)):
        if not rows:
            raise Unknown(f"empty {key} inventory")
        bad = [name for name in rows if not NAME.fullmatch(name)]
        if bad:
            raise Unknown(f"unexportable {key} name {bad[0]!r}")
    return {"schema": SCHEMA, "complete": True, "timestamp": int(timestamp),
            "lanes": lanes, "ready_p0": ready[0], "ready_p1": ready[1],
            "merged_on_main": stale["merged_on_main"], "unverified": stale["unverified"],
            "idle_with_ready_seconds": idle, "repos": repos}


def partial(timestamp: int, why: str) -> dict:
    return {"schema": SCHEMA, "complete": False, "timestamp": int(timestamp), "why": why}


def write_private_json(path: Path, data) -> None:
    """Atomically replace `path`; readers see the old file or the new one."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as out:
            os.fchmod(out.fileno(), 0o600)
            json.dump(data, out, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def publish(path: Path, data: dict, writer: str | None, *, run=subprocess.run,
            timeout: float = 30) -> str:
    """Write the census and hand it to the textfile writer, if one is bound."""
    write_private_json(path, data)
    if not writer:
        return "census written; no writer bound"
    try:
        proc = run([writer, str(path)], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"writer failed ({type(exc).__name__})"
    if proc.returncode != 0:
        return f"writer exited {proc.returncode}"
    return "census published"


@dataclass
class Sources:
    """What one pass reads. Every callable may raise; any raise is a partial census."""
    lanes: Callable[[], dict]
    ready_rows: Callable[[], list]
    leads: Callable[[], dict]           # -> {lead: LeadObservation}
    repo_events: Callable[[str, int], dict]
    repos: tuple
    stale: Callable[[list], dict]       # ready rows -> stale counts


def tend_callback(root: Path, census_path: Path, sources: Sources, *,
                  writer: str | None = None, now: float | None = None,
                  run=subprocess.run) -> str:
    """One census at one cutoff. Called from the existing tend pass only."""
    stamp = int(time.time() if now is None else now)
    idle_path = Path(root) / "velocity" / "idle.json"
    try:
        lanes = sources.lanes()
        rows = list(sources.ready_rows())
        observed = sources.leads()
        try:
            previous = json.loads(idle_path.read_text())
        except FileNotFoundError:
            previous = {}
        if not isinstance(previous, dict):
            previous = {}
        idle, idle_state = advance_idle(previous, observed, stamp)
        if not sources.repos:
            raise Unknown("no crew repositories declared")
        repos = {repo: sources.repo_events(repo, stamp) for repo in sources.repos}
        data = census(timestamp=stamp, lanes=lanes, ready=ready_priority(rows),
                      idle=idle, repos=repos, stale=sources.stale(rows))
    except Exception as exc:  # noqa: BLE001 — partial reads invalidate the pass
        why = str(exc) if isinstance(exc, Unknown) else type(exc).__name__
        return f"census PARTIAL ({why}); " + publish(census_path, partial(stamp, why),
                                                     writer, run=run)
    # Persist the idle clock only from a complete pass, so a failed read can
    # neither reset nor extend anyone's idle run.
    write_private_json(idle_path, idle_state)
    return publish(census_path, data, writer, run=run)
