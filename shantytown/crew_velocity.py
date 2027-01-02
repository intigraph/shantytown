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

Comment churn counts conversation comments, reviews and inline comments. The
forge reads themselves are in velocity_forge, one provider per host.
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


class Unknown(Exception):
    """A source could not be read completely. The census becomes partial."""


class BudgetSpent(Unknown):
    """The pass ran out of read time. Says nothing about any one item."""


# ---------------------------------------------------------------- lanes

def lane_rows(eph_records: Iterable[dict], harness_caps: dict[str, int], *,
              host_cap: int, governor_room: dict[str, int | None],
              paused: bool = False, priority_slots: int = 0,
              shared_governor_room: int | None = None) -> dict[str, dict]:
    """Ordinary slot holders and their capacity, additive for the v1 writer.

    Governor room already excludes persistent agents. P0 consumes governor
    room immediately, but occupies reserved slots first under each pool cap.
    Keep negative dispatch room in the calculation so a cap reduction can
    show more live jobs than allowed.
    """
    from . import ephemeral as eph

    jobs = list(eph_records)
    by_lane = {lane: [] for lane in harness_caps}
    for rec in jobs:
        lane = rec.get("harness")
        if lane not in by_lane:
            raise Unknown(f"live job {rec.get('name')!r} runs on an undeclared lane {lane!r}")
        by_lane[lane].append(rec)

    def counts(holders, cap, room):
        live = sum(not eph.urgent(job) for job in holders)
        allowed = live + eph.room(holders, cap, priority_slots)
        if room is not None:
            allowed = min(allowed, room - (len(holders) - live))
        return {"live_eph": live, "allowed": 0 if paused else max(0, allowed)}

    rows = {}
    for lane, cap in sorted(harness_caps.items()):
        if lane not in governor_room:
            raise Unknown(f"no governor reading for lane {lane}")
        rows[lane] = counts(by_lane[lane], cap, governor_room[lane])

    pool = counts(jobs, host_cap, shared_governor_room)
    if pool["allowed"] < sum(row["allowed"] for row in rows.values()):
        # Fungible slots have no owner. Assigning them to individual
        # harnesses would advertise a lane limit dispatch never imposed.
        if len(rows) == 1:
            return {next(iter(rows)): pool}
        return {"shared": pool}
    return rows


# ---------------------------------------------------------------- ready & idle

# One ready read refused for exceeding its proof budget ended the whole census
# within seconds and left most of the pass's read time unused, and three such
# passes in a row alert. The refusal can come from a short CPU shortage on the
# host, which a later read outlives. Every other failure ends the pass at once.
REFUSED_REREADS = 2
REFUSED_WAIT_S = 5
_PROOF_BUDGET = "[reason=proof_budget]"


def read_past_refusal(read: Callable, left: Callable[[], float]):
    """`read()`, read again from the start after a proof-budget refusal.

    `left` is the read time the pass still has. Without room for the wait the
    refusal is raised as it is: waiting would only rename it to a spent budget.
    """
    for _ in range(REFUSED_REREADS):
        try:
            return read()
        except RuntimeError as exc:
            if _PROOF_BUDGET not in str(exc) or left() <= REFUSED_WAIT_S:
                raise
        time.sleep(REFUSED_WAIT_S)
    return read()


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
    ready: int                  # ready items assigned to this lead, less the unfeedable
    live_jobs: int              # live ephemeral jobs this lead dispatched
    last_dispatch: float | None  # newest spawn or crew dispatch by this lead, if any
    activity: str | None = None  # TURN or BACKGROUND, only when positively seen


# What a lead's own session is doing. A lead waiting inside a turn for a deploy
# used to be paged as idle, because only dispatches counted as work.
TURN, BACKGROUND = "turn", "background"
# A command left running after its turn ended holds the page this long. Without a
# limit, one forgotten watcher would hide an idle lead for good.
BACKGROUND_HOLD_S = 3600


def lead_activity(card, panes, root: Path) -> str | None:
    """TURN while the lead's pane shows one in flight, else BACKGROUND while a
    command from an ended turn still runs, else None.

    None means "not seen working", and the clock then runs as it always did. An
    absent or unreadable pane is None too: a lead who is down with ready work is
    exactly who the page is for.
    """
    from . import codex_shells, notify, triage
    try:
        if not card.pane or not panes.exists(card.pane):
            return None
        screen = panes.capture(card.pane, attrs=True)
        # ui_up=False: only a positive in-flight reading matters here.
        if triage.work_state(screen, False) == triage.BUSY:
            return TURN
        if notify._visible_shell_block(triage.strip_attrs(screen)):
            return BACKGROUND
        if getattr(card, "harness", None) == "codex" and codex_shells.count(card.name, root):
            return BACKGROUND
    except Exception:  # noqa: BLE001 - unread activity is not proof of work
        pass
    return None


# The dispatch path refuses to mint past this many receipts, so a larger ledger
# no longer covers new dispatches.
RECEIPT_LIMIT = 4096


@dataclass(frozen=True)
class Dispatch:
    """One item handed to one crew member, proven by its dispatch receipt."""
    id: str
    lead: str
    recipient: str
    item: str
    at: float


def crew_dispatches(root: Path) -> list[Dispatch]:
    """Every proven `st go` that moved an item to a new recipient, oldest first.

    Only ephemeral spawns used to count, so a lead who handed ready work to crew
    was paged as idle. The receipt ledger is the evidence because a message, a
    dry run or a refused send never reaches `assigned` there: that state needs
    both an observed submission and the tracker's own read-back.

    `created` is the time used. A late reconciliation stamps its own time on the
    submission, and that would make an old send look like a new dispatch.

    A second receipt sending an item back to its last recipient is the same
    handoff repeated, whoever sent it, so only a changed recipient counts.

    An empty ledger is a healthy fleet that dispatched nothing. A missing one,
    or one row that cannot be trusted, is UNKNOWN: skipping the row could page
    the very lead who made that dispatch.
    """
    from .dispatch_binding import digest
    from .dispatch_receipts import ReceiptStore, validate_assignment_proof
    store = ReceiptStore(root)
    found = []
    try:
        # glob can silently turn a failed scan into an empty or partial ledger.
        idents = []
        with os.scandir(store.root) as entries:
            for entry in entries:
                if entry.name.endswith(".json"):
                    if len(idents) >= RECEIPT_LIMIT:
                        raise ValueError("ledger bound exceeded")
                    idents.append(entry.name[:-5])
        for ident in idents:
            row = store.read(ident)
            if row["state"] != "assigned":
                continue
            request, created = row["request"], row["created"]
            validate_assignment_proof(row, row["assignment"])
            submission = row["submission"]
            if not (isinstance(submission, dict)
                    and submission.get("kind") == "adapter-exact-body"
                    and type(submission.get("at")) in (int, float)
                    and digest(request) == row["scope_sha256"]
                    and type(created) in (int, float)
                    # Late reconciliation proves the send but never moves its time.
                    and 0 < created <= submission["at"] <= time.time()):
                raise ValueError("assigned receipt lacks proof")
            found.append(Dispatch(id=ident, lead=request["sender"] or "",
                                  recipient=row["worker"], item=row["item"], at=created))
    except Exception as exc:  # noqa: BLE001 — any unreadable row is missing coverage
        raise Unknown(f"dispatch receipts unreadable ({type(exc).__name__})") from None
    out, holder = [], {}
    for event in sorted(found, key=lambda e: (e.at, e.id)):
        if holder.get(event.item) != event.recipient:
            out.append(event)
        holder[event.item] = event.recipient
    return out


def _startable(row) -> bool:
    """Whether the haul's shared rule lets a worker be handed this ready row.

    A raw count of a lead's rows reported an hour of idleness beside three
    automatic receipts. Keep the rule in inbox, never a second copy of it here.
    """
    from .inbox import is_unfeedable, item_type
    return not is_unfeedable(row.get("title", ""), row.get("labels"), item_type(row))


def lead_observations(leads: Iterable[str], ready_rows: Iterable[dict],
                      eph_records: Iterable[dict], live_names: set[str],
                      dispatches: Iterable[Dispatch],
                      activity: dict[str, str | None] | None = None) -> dict:
    """What each lead has ready, running and last dispatched.

    Crew dispatches feed only `last_dispatch`. `live_jobs` and the lane rows stay
    ephemeral, because utilization is a separate signal.
    """
    ready_rows, eph_records = list(ready_rows), list(eph_records)
    dispatches = list(dispatches)
    out = {}
    for lead in sorted(set(leads)):
        mine = [r for r in eph_records if r.get("spawned_by") == lead]
        stamps = [r["spawned_at"] for r in mine
                  if isinstance(r.get("spawned_at"), (int, float))]
        # A lead picking up its own item has dispatched nobody.
        stamps += [d.at for d in dispatches if d.lead == lead != d.recipient]
        out[lead] = LeadObservation(
            ready=sum(1 for r in ready_rows if r.get("assignee") == lead and _startable(r)),
            live_jobs=sum(1 for r in mine if r.get("name") in live_names),
            last_dispatch=max(stamps) if stamps else None,
            activity=(activity or {}).get(lead))
    return out


def _job_items(jobs):
    items = set()
    for job in jobs:
        members = job.get("bound_members", [])
        if not isinstance(members, list) or not all(isinstance(m, str) and m for m in members):
            raise ValueError("invalid job members")
        item = job.get("item")
        # As in haul_holds, an itemless sweep cannot reserve haul members.
        if item is None and not members:
            continue
        if not isinstance(item, str) or not item:
            raise ValueError("invalid job item")
        items.add(item)
        items.update(members)
    return items


def _item_state(row, running, queued, now):
    from . import ask_visibility, inbox
    if row.get("unreadable_deps") or row.get("open_blockers"):
        raise ValueError("inconsistent ready row")
    if row["id"] in running:
        return "running"
    if row["id"] in queued:
        return "queued"
    if ask_visibility.is_ask(row):
        return "person"
    if "handoff" in ask_visibility.label_names(row.get("labels")):
        return "handed_off"
    if row.get("defer_until"):
        datetime.fromisoformat(row["defer_until"].replace("Z", "+00:00"))
        if inbox._deferred_until_is_future(row["defer_until"], now):
            return "deferred"
    if row.get("status") == "deferred":
        return "deferred"
    if row.get("status", "open") != "open":
        raise ValueError("inconsistent ready row")
    return "runnable"


def _queue_tickets(root):
    from . import ephemeral as eph
    directory = None
    tickets = []
    try:
        with eph._ledger_directory(root, eph.queue_dir(root)) as directory:
            for name in os.listdir(directory):
                if eph.is_ticket_file(name):
                    with eph._open_record_at(directory, name) as (stream, _):
                        tickets.append(json.load(stream))
    except FileNotFoundError:
        # A never-created queue is empty. A vanished ticket makes the scan uncertain.
        if directory is not None:
            raise
    return tickets


def lead_work(root, leads, rows, live, stamp, previous):
    """Use the same ready and live inventories as raw idle, plus one queue scan."""
    from . import ephemeral as eph, feed_hold
    now = datetime.fromtimestamp(stamp, timezone.utc)
    tickets = _queue_tickets(root)
    if any(t["state"] not in (eph.QUEUED, eph.CLAIMED) or "item" not in t
           for t in tickets):
        raise ValueError("unknown ticket state")
    queued, running = _job_items(tickets), _job_items(live)
    details, clocks = {}, {}
    for lead in leads:
        try:
            old = previous.get(lead, {})
            until = feed_hold.release_time(root, lead, stamp)
            if not until and old.get("until"):
                continue  # A vanished hold without a release receipt is uncertain.
            items, starts, seen = [], {}, set()
            for row in rows:
                if row.get("assignee") != lead:
                    continue
                key = row["id"]
                if not isinstance(key, str) or not key or key in seen:
                    raise ValueError("invalid item identity")
                seen.add(key)
                state = _item_state(row, running, queued, now)
                if state == "runnable" and not _startable(row):
                    continue  # the other states already explain the wait
                item = {"state": state}
                if state == "runnable":
                    since = old.get("starts", {}).get(key, stamp)
                    if type(since) is not int or not 0 < since <= stamp:
                        raise ValueError("invalid runnable clock")
                    starts[key] = item["since"] = max(since, min(until, stamp))
                items.append(item)
            details[lead] = dict(complete=True, timestamp=stamp, items=items,
                                 feed_held_until=until)
            clocks[lead] = dict(until=until, starts=starts, count=len(starts))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
            continue
    return details, clocks


def advance_idle(previous: dict, observed: dict[str, LeadObservation],
                 now: float) -> tuple[dict[str, int], dict[str, float]]:
    """Continuous idle-with-ready seconds per lead, and the state to persist.

    The clock resets on an empty ready queue, on a live dispatched job, on the
    lead's own running turn, and on any dispatch newer than the start of the
    idle run. A background command reports zero for BACKGROUND_HOLD_S but keeps
    the start of the run, so the hold cannot renew itself. A lead seen for the first
    time starts at zero rather than at its last dispatch: we cannot know the
    queue was non-empty back then, and an invented hour of idleness pages a lead
    for nothing.
    """
    seconds, state = {}, {}
    for lead, obs in observed.items():
        if obs.ready <= 0 or obs.live_jobs > 0 or obs.activity == TURN:
            seconds[lead] = 0
            continue
        since = previous.get(lead)
        if not isinstance(since, (int, float)) or since > now:
            since = now
        if obs.last_dispatch is not None and obs.last_dispatch > since:
            since = min(obs.last_dispatch, now)
        state[lead] = since
        idle = int(now - since)
        held = obs.activity == BACKGROUND and idle < BACKGROUND_HOLD_S
        seconds[lead] = 0 if held else idle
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


# ---------------------------------------------------------------- stale ready

# A parent whose child list is longer than this is not inventoried: a bounded
# read that might be cut short cannot prove "no open children".
CHILD_LIMIT = 200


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


def valid_edges(item_id, rows):
    """One item may be linked by several edge types, such as `blocks` and
    `related`. The same edge twice, or one item with two statuses, is not a
    consistent read."""
    statuses = {r["id"]: r["status"] for r in rows}
    return (valid_children(item_id, tuple(statuses))
            and len({(r["id"], r["dependency_type"]) for r in rows}) == len(rows)
            and all(statuses[r["id"]] == r["status"] for r in rows))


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
                or not valid_edges(item_id, rows)):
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
    licenses closing it. `proof` lists every host/repo#number@commit it rests on.
    """
    state: str              # merged | partial | none | unknown
    repo: str = ""
    ref: str = ""
    whole_scope: bool = False
    proof: str = ""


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
    check_budget: Callable = lambda: None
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
        """Return {"merged_on_main", "unverified", "closed"} for this pass.

        `merged_on_main` counts only items whose merge, whole scope and
        children are proven, including one whose close then went wrong.
        A partial merge or an unknown is not finished work: it is counted in
        `unverified` alone.
        """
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
            except BudgetSpent:
                # Running out of time is not evidence about this item: marking
                # the rest unverified would queue them all for manual review.
                self._save()
                raise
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
                return "unverified"
            self._state.pop(item_id, None)
            return "none"
        if not (proof.repo and proof.ref and proof.proof):
            self._unverified(item_id, "merged without an exact ref")
            return "unverified"
        if row.get("state") == "unverified" and row.get("proof") != proof.proof:
            # New merge evidence; reconcile from scratch.
            row = {}
        excluded = exclusion(item)
        record = {"item": item_id, "revision": item.revision, "repo": proof.repo,
                  "ref": proof.ref, "proof": proof.proof}
        if excluded == "children UNKNOWN":
            self._unverified(item_id, excluded, **record)
            return "unverified"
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
            return "unverified"
        if not self.fences_children:
            self._unverified(item_id, "close fence does not cover children", **record)
            return "unverified-merged"
        record["closed_children"] = list(item.closed_children)
        body, fence = close_body(proof), item.revision
        # Record the intent BEFORE the write: a crash after the send must make
        # the next pass read back, never send a second close.
        self.check_budget()
        self._state[item_id] = dict(record, state="closing", body=body, fence=fence)
        self._save()
        try:
            self.close(item_id, body, fence, item.closed_children)
        except BudgetSpent:
            # Preserve the intent for read-back if the send outlasted the pass.
            raise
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
    repo_events: Callable[[object, int], dict]  # (source, cutoff) -> row
    repos: Callable[[], dict]           # -> {census name: source}
    stale: Callable[[list], dict]       # ready rows -> stale counts
    check_budget: Callable = lambda: None
    live_jobs: list | None = None
    repo_work: Callable | None = None
    refill_demand: Callable | None = None  # (ready rows, cutoff) -> recruiter's view


# A failed census names where it stopped and a short code from fixed sets,
# the vocabulary the idle census uses, so the held-admission log line and any
# label built from it stay bounded. The free-text `why` stays in the partial
# census itself, as before.
STAGES = ("setup", "lanes", "ready", "leads", "idle", "repositories", "stale",
          "assembly", "publish")
REASONS = ("timeout", "partial", "pane_unknown", "unreadable", "malformed",
           "invalid", "error")
_STEP_STAGE = {"lanes": "lanes", "ready items": "ready", "leads": "leads",
               "idle clock": "idle", "repositories": "repositories",
               "ready counts": "ready", "merged items": "stale", "assembly": "assembly"}


def _timed_out(exc: BaseException) -> bool:
    import urllib.error
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return True
    # A connect timeout through urllib arrives as URLError, an OSError, and
    # was read as "unreadable": the reason it carries is the timeout.
    if isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError):
        reason = exc.reason
        return isinstance(reason, TimeoutError) or (
            isinstance(reason, str) and "timed out" in reason.lower())
    return getattr(exc, "code", None) == 408


def reason_code(exc: BaseException) -> str:
    from .answer import PartialAnswer
    # BudgetSpent is an Unknown, but what it says is that time ran out.
    if isinstance(exc, BudgetSpent) or _timed_out(exc):
        return "timeout"
    if isinstance(exc, (Unknown, PartialAnswer)):
        return "partial"
    if isinstance(exc, (json.JSONDecodeError, KeyError, TypeError, AttributeError)):
        return "malformed"
    if isinstance(exc, OSError):
        return "unreadable"
    if isinstance(exc, ValueError):
        return "invalid"
    return "error"


@dataclass(frozen=True)
class Failure:
    stage: str
    reason: str

    def __post_init__(self):
        # Not an assert: `python -O` strips those, and an unbounded value
        # would then reach a log line or label unchecked.
        if self.stage not in STAGES or self.reason not in REASONS:
            raise ValueError("velocity failure outside the fixed stage/reason sets")

    def __str__(self) -> str:
        return f"stage={self.stage} reason={self.reason}"


def failure(stage: str, exc: BaseException) -> Failure:
    return Failure(stage, reason_code(exc))


def _cause(exc: Exception) -> str:
    """An unexpected failure on one bounded line, with credentials masked."""
    from .br import redact_cause
    text = " ".join(redact_cause(str(exc)).split())[:300]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _prior_clocks(old, group):
    # A truncated map looks just like a release. Check the saved size before
    # treating absent keys as newly runnable work, even for an empty map.
    records = old.get(group)
    valid = {}
    if not isinstance(records, dict):
        return valid
    for name, record in records.items():
        if not isinstance(record, dict):
            continue
        starts = record.get("starts")
        if (not isinstance(starts, dict) or type(record.get("count")) is not int
                or len(starts) != record["count"]
                or any(not key or type(t) is not int or not 0 < t <= old["timestamp"]
                       for key, t in starts.items())):
            continue
        if group == "leads" and (type(record.get("until")) is not int or record["until"] < 0):
            continue
        valid[name] = record
    return valid


def _work_evidence(path, sources, data, inventory, rows, observed, stamp):
    from .velocity_forge import each
    try:
        old = json.loads(path.read_text())
        if type(old["timestamp"]) is not int or not 0 < stamp - old["timestamp"] < 900:
            old = {}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}
    leads = _prior_clocks(old, "leads")
    repos = _prior_clocks(old, "repos")
    clocks = {"timestamp": stamp, "repos": {}}
    if sources.live_jobs is not None:
        try:
            data["lead_work"], clocks["leads"] = lead_work(
                path.parent.parent, observed, rows, sources.live_jobs, stamp, leads)
            for lead, state in clocks["leads"].items():
                if (state["starts"] and lead not in leads
                        and state["until"] <= stamp and data["idle_with_ready_seconds"][lead]):
                    del data["lead_work"][lead]
        except Exception:  # An unreadable queue cannot prove any lead idle or busy.
            pass
    if sources.repo_work:
        def read(name):
            try:
                source = inventory[name]
                return sources.repo_work(source, stamp, repos.get(str(source), {}).get("starts", {}))
            except Exception:  # Optional coverage is local to this repository.
                return None

        for name, result in zip(inventory, each(inventory, read)):
            if result is not None:
                key = str(inventory[name])
                detail, starts = result
                clocks["repos"][key] = dict(starts=starts, count=len(starts))
                # A new clock after a coverage gap cannot prove that an
                # existing wait is short. Seed it without muting a raw alert.
                if not starts or key in repos:
                    data["repos"][name]["work"] = detail
    try:
        write_private_json(path, clocks)
    except OSError:
        data.pop("lead_work", None)
        for row in data["repos"].values():
            row.pop("work", None)


def _refill_evidence(sources, rows, stamp) -> dict:
    """The recruiter's view of the same ready rows, or a stated UNKNOWN.

    It never makes the census partial: the raw ready counts stay in force."""
    try:
        return sources.refill_demand(rows, stamp)
    except Exception as exc:  # noqa: BLE001 — no count survives a failed read
        return {"complete": False, "timestamp": stamp, "reason": reason_code(exc)}


def tend_callback(root: Path, census_path: Path, sources: Sources, *,
                  writer: str | None = None, now: float | None = None,
                  run=subprocess.run,
                  on_failure: Callable[[Failure], None] | None = None) -> str:
    """One census at one cutoff, from the tend pass or its held-admission census.

    `on_failure` receives the bounded stage and reason of a partial census.
    """
    stamp = int(time.time() if now is None else now)
    idle_path = Path(root) / "velocity" / "idle.json"
    step = "lanes"
    try:
        lanes = sources.lanes()
        step = "ready items"
        rows = list(sources.ready_rows())
        step = "leads"
        observed = sources.leads()
        step = "idle clock"
        try:
            previous = json.loads(idle_path.read_text())
        except FileNotFoundError:
            previous = {}
        if not isinstance(previous, dict):
            previous = {}
        idle, idle_state = advance_idle(previous, observed, stamp)
        step = "repositories"
        inventory = sources.repos()
        if not inventory:
            raise Unknown("no crew repositories declared")
        # Concurrent, because the fleet's repositories read one after another
        # do not fit between the tend interval and the census expiry.
        from .velocity_forge import each
        repos = dict(zip(inventory, each(
            inventory.values(), lambda source: sources.repo_events(source, stamp))))
        step = "ready counts"
        ready = ready_priority(rows)
        step = "merged items"  # may close items, so everything else is read first
        merged = sources.stale(rows)
        step = "assembly"
        data = census(timestamp=stamp, lanes=lanes, ready=ready,
                      idle=idle, repos=repos, stale=merged)
        if sources.live_jobs is not None or sources.repo_work:
            _work_evidence(idle_path.with_name("work.json"), sources, data, inventory,
                           rows, observed, stamp)
        if sources.refill_demand is not None:
            # After the work evidence, whose open PR listing it reuses.
            data["refill_demand"] = _refill_evidence(sources, rows, stamp)
        sources.check_budget()
    except Exception as exc:  # noqa: BLE001 — partial reads invalidate the pass
        why = str(exc) if isinstance(exc, Unknown) else f"{step}: {_cause(exc)}"
        if on_failure is not None:
            on_failure(failure(_STEP_STAGE.get(step, "setup"), exc))
        return f"census PARTIAL ({why}); " + publish(census_path, partial(stamp, why),
                                                     writer, run=run)
    # Persist the idle clock only from a complete pass, so a failed read can
    # neither reset nor extend anyone's idle run.
    write_private_json(idle_path, idle_state)
    return publish(census_path, data, writer, run=run)
