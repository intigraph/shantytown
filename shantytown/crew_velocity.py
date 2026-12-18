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
* CLOSING A STALE-READY ITEM IS A MUTATION ON SOMEBODY ELSE'S BOARD. It happens
  only after the exact merged ref is posted, the whole scope is proven, the
  item revision read back matches the fence, and the close is read back. Every
  uncertain step leaves the candidate in `unverified` for manual review instead.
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
    if any(source is None for source, _ in comments):
        raise Unknown(f"{repo}: comment without a source ID")
    return repo_row(since, [_stamp(pr.get("mergedAt")) for pr in merged], comments, cutoff)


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


# ---------------------------------------------------------------- stale ready

@dataclass(frozen=True)
class ItemRead:
    """One exact tracker read. `revision` None means UNKNOWN, never zero."""
    id: str
    revision: int | None
    status: str
    labels: tuple = ()
    open_children: int | None = None
    deferred: bool = False
    blocked: bool = False


@dataclass(frozen=True)
class MergeProof:
    """`state` is "merged" only for an exact ref reachable from main.

    `whole_scope` is a separate claim: one merged slice of a multi-slice item is
    common, so a merged PR alone never licenses closing the item.
    """
    state: str              # merged | partial | open | unknown
    repo: str = ""
    ref: str = ""
    whole_scope: bool = False
    proof: str = ""


def gh_merge_proof(links: Iterable[tuple[str, int]], *, run=subprocess.run,
                   timeout: float = 30) -> MergeProof:
    """The first linked PR merged into main, with its exact merge commit.

    Any unreadable link makes the whole answer UNKNOWN: "none merged" from a
    read that failed halfway is exactly the guess this checker exists to avoid.
    whole_scope stays False; a merged PR is one slice, not proof of the item.
    """
    found = None
    for repo, number in sorted(links):
        try:
            proc = run(["gh", "pr", "view", str(number), "-R", repo, "--json",
                        "state,baseRefName,mergeCommit"],
                       capture_output=True, text=True, timeout=timeout)
            row = json.loads(proc.stdout) if proc.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            row = None
        if not isinstance(row, dict):
            return MergeProof("unknown")
        commit = (row.get("mergeCommit") or {}).get("oid") or ""
        if found is None and row.get("state") == "MERGED" and row.get("baseRefName") == "main":
            found = MergeProof("merged", repo, commit, proof=f"{repo}#{number}")
    return found or MergeProof("none")


class ChildCounts:
    """Open-child counts for stale-ready candidates, None meaning UNKNOWN.

    `lookup(ids) -> {id: int | None}` is one bounded tracker read. A pass
    prefetches every candidate in one call, so the count costs one read per
    tend pass and adds no polling. Only the first read of an item in the pass
    is served from that batch; the closure path's later read-backs ask again,
    so a child filed after the prefetch still holds the parent open.
    """

    def __init__(self, lookup: Callable[[list], dict]):
        self.lookup = lookup
        self._batch: dict = {}
        self._served: set = set()

    @staticmethod
    def _count(value) -> int | None:
        return value if type(value) is int and value >= 0 else None

    def prefetch(self, item_ids: Iterable[str]) -> None:
        ids = sorted(set(item_ids))
        self._served = set()
        try:
            self._batch = dict(self.lookup(ids)) if ids else {}
        except Exception:  # noqa: BLE001 — an unreadable batch is UNKNOWN
            self._batch = dict.fromkeys(ids)

    def __call__(self, item_id: str) -> int | None:
        if item_id in self._batch and item_id not in self._served:
            self._served.add(item_id)
            return self._count(self._batch[item_id])
        try:
            return self._count(dict(self.lookup([item_id])).get(item_id))
        except Exception:  # noqa: BLE001 — an unreadable read-back is UNKNOWN
            return None


def closure_ports(transition) -> tuple[Callable, Callable]:
    """StaleReady's comment and close ports over one revision-fenced write.

    `transition(item_id, if_revision, text, close=bool) -> revision` must
    refuse, writing nothing, when the item is no longer at `if_revision`.
    """
    def comment(item_id: str, body: str, if_revision: int) -> int:
        return transition(item_id, if_revision, body, close=False)

    def close(item_id: str, reason: str, if_revision: int) -> None:
        transition(item_id, if_revision, reason, close=True)

    return comment, close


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
    if POST_MERGE_LABELS & set(item.labels):
        return "post-merge acceptance"
    return None


@dataclass
class StaleReady:
    """Counts the stale-ready signal and, only when asked, closes fenced items.

    Ports are injected so the closure path is exercised with fakes; the tend
    wiring passes no `comment`/`close`, which makes this observe-only.
      read(item_id) -> ItemRead
      proof(item_id) -> MergeProof
      comment(item_id, body, if_revision) -> int   (revision after the comment)
      close(item_id, reason, if_revision) -> None
    """
    ledger: Path
    read: Callable[[str], ItemRead]
    proof: Callable[[str], MergeProof]
    comment: Callable[[str, str, int], int] | None = None
    close: Callable[[str, str, int], None] | None = None
    log: Callable[[str], None] = lambda _msg: None
    _state: dict = field(default_factory=dict, init=False)

    def __post_init__(self):
        try:
            self._state = json.loads(self.ledger.read_text())
        except FileNotFoundError:
            self._state = {}
        except (OSError, ValueError) as exc:
            # An unreadable ledger may hide posted refs; never re-post blind.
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
        # Unverified and commented rows outlive the ready queue: the first waits
        # for manual review, the second remembers a posted ref so it is never
        # posted twice. Plain observations are rebuilt every pass.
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

    def _one(self, item_id: str) -> str:
        item = self.read(item_id)
        if item.revision is None:
            self._unverified(item_id, "revision UNKNOWN")
            return "unverified"
        proof = self.proof(item_id)
        if proof.state != "merged":
            if proof.state == "unknown":
                self._unverified(item_id, "merge proof UNKNOWN")
                return "unverified"
            self._state.pop(item_id, None)
            return "none"
        if not (proof.repo and proof.ref):
            self._unverified(item_id, "merged without an exact ref")
            return "unverified-merged"
        row = self._state.get(item_id, {})
        if row.get("state") == "unverified" and row.get("ref") != proof.ref:
            # A new ref is new evidence; reconcile from scratch.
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
        if self.comment is None or self.close is None:
            self._state[item_id] = dict(row, **record, state=row.get("state", "observed"))
            return "merged"
        if row.get("state") == "unverified":
            # Reconcile before retry: a prior write had an unknown outcome.
            return "unverified-merged"
        if not proof.whole_scope:
            self._unverified(item_id, "whole scope not proven", **record)
            return "unverified-merged"
        if row.get("posted_ref") == proof.ref:
            fence = row.get("revision_after_comment")
        else:
            try:
                fence = self.comment(item_id, f"Merged on main: {proof.repo} {proof.ref}",
                                     item.revision)
            except Exception as exc:  # noqa: BLE001 — outcome unproven
                self._unverified(item_id, f"ref comment outcome UNKNOWN ({type(exc).__name__})",
                                 **record)
                return "unverified-merged"
            self._state[item_id] = dict(record, state="commented", posted_ref=proof.ref,
                                        revision_after_comment=fence)
            self._save()
        after = self.read(item_id)
        if not isinstance(fence, int) or after.revision != fence:
            self._unverified(item_id, f"revision moved ({fence} -> {after.revision})", **record)
            return "unverified-merged"
        if exclusion(after) or self.proof(item_id) != proof:
            self._unverified(item_id, "item or proof changed after the ref comment", **record)
            return "unverified-merged"
        try:
            self.close(item_id, f"merged on main: {proof.repo} {proof.ref}", fence)
        except Exception as exc:  # noqa: BLE001 — outcome unproven
            self._unverified(item_id, f"close outcome UNKNOWN ({type(exc).__name__})", **record)
            return "unverified-merged"
        final = self.read(item_id)
        if final.status != "closed":
            self._unverified(item_id, f"close not read back (status {final.status})", **record)
            return "unverified-merged"
        self._state[item_id] = dict(record, state="closed", posted_ref=proof.ref,
                                    closed_revision=final.revision)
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
