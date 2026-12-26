"""Tick-local limits and discovery hints for GitHub PR drains."""
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import cycle, zip_longest
from pathlib import Path
import re
import subprocess
import sys


class Exhausted(Exception):
    """Stop without treating unavailable evidence as a negative verdict."""


class TriagePreflightDeferred(Exhausted):
    """The triage PR read stopped before queueing or launching was possible."""


active = ContextVar("pr_drain_budget", default=None)


@dataclass
class Budget:
    remaining: int
    reserve: int

    def debit(self, quota):
        if self.remaining <= 0:
            raise Exhausted("per-tick REST limit reached")
        try:
            free = quota()["resources"]["core"]["remaining"]
        except (KeyError, TypeError, ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            raise Exhausted("GitHub core quota unknown") from exc
        if type(free) is not int or free <= self.reserve:
            raise Exhausted("GitHub core reserve reached or unknown")
        self.remaining = min(self.remaining, free - self.reserve) - 1


@dataclass
class Discovery:
    """Tick-local inventory for triage scheduling and arm reconciliation.

    A missing row never settles an event. An incomplete listing is UNKNOWN.
    Mutation gates continue to use independent live reads.
    """
    gh: object
    numbers: dict = field(default_factory=dict)
    complete: set = field(default_factory=set)
    details: dict = field(default_factory=dict)
    listings: dict = field(default_factory=dict)
    selected: list = field(default_factory=list)
    deferred: bool = False

    def plan(self, events, settled, tick):
        """Bound inventory and detail reads separately. Only order survives a tick."""
        from .pr_triage import MAX_PAGES, PAGE_SIZE
        from .pr_events import TITLE_FIXED

        pending = {}
        for event in events:
            numbers = pending.setdefault(event["repo"], set())
            if settled.get(event["event_id"], {}).get("outcome") in (None, TITLE_FIXED):
                numbers.add(event["pr"])
        repos = sorted(pending)
        if not repos:
            return
        repo_cycle, start = divmod(tick, len(repos))
        budget = active.get()
        pages = max(1, budget.remaining // 4)
        landing, live, inventory, history = [], [], [], []
        requests = {(e["repo"], e["pr"], e.get("head")): settled.get(e["event_id"], {}).get("outcome")
                    for e in events if e.get("job") == "auto-merge"}
        for repo in rotate(repos, start):
            if len(self.listings) >= pages:
                # This subset repeats once per repository cycle.
                tick = repo_cycle
                self.deferred = True
                break
            try:
                for page in range(1, MAX_PAGES + 1):
                    path = f"repos/{repo}/pulls?state=open&per_page={PAGE_SIZE}&page={page}"
                    rows = self.read(path)
                    self.listings[path] = rows
                    if len(rows) < PAGE_SIZE:
                        break
            except (RuntimeError, ValueError, OSError, KeyError, TypeError) as exc:
                print(f"  events: {repo} inventory UNKNOWN ({exc})", file=sys.stderr)
                self.deferred = True
                continue
            opened = self.numbers.get(repo, set())
            landing.extend((repo, row["number"]) for path, rows in self.listings.items()
                           if path.startswith(f"repos/{repo}/pulls?") for row in rows
                           if _landing(row, requests, repo))
            live.extend((repo, n) for n in opened & pending[repo])
            inventory.extend((repo, n) for n in opened - pending[repo])
            history.extend((repo, n) for n in pending[repo] - opened)
        # Discovery costs PR, status and checks. Leave half the remaining
        # allowance for actions when a full slice fits.
        limit = max(1, budget.remaining // 6)
        ordinary = _schedule(live, inventory, history, tick, limit)
        # Every second place, never the first: the rotation above keeps its order
        # and its first turn, so a request that is always refused starves nobody.
        places = limit // 2
        urgent = rotate(sorted(landing), tick * places)[:places]
        self.selected = list(dict.fromkeys(
            scope for pair in zip_longest(ordinary, urgent) for scope in pair if scope))[:limit]
        self.deferred |= len(self.selected) < len(live) + len(inventory) + len(history)

    def read(self, path, *args):
        if path in self.listings:
            return self.listings[path]
        listing = re.fullmatch(r"repos/([^/]+/[^/]+)/pulls\?state=open&per_page=100&page=(\d+)", path)
        if listing:
            repo = listing.group(1)
            rows = self.gh(path, *args)
            if not isinstance(rows, list) or any(
                not isinstance(r, dict) or type(r.get("number")) is not int for r in rows
            ):
                raise ValueError("open PR inventory unknown")
            self.numbers.setdefault(repo, set()).update(r["number"] for r in rows)
            if len(rows) < 100:
                self.complete.add(repo)
            return rows
        if not args and re.fullmatch(r"repos/[^/]+/[^/]+/pulls/\d+", path):
            if path not in self.details:
                self.details[path] = self.gh(path)
            return self.details[path]
        return self.gh(path, *args)

    def candidate(self, repo, number):
        if repo in self.complete:
            return number in self.numbers[repo]
        if number in self.numbers.get(repo, ()):
            return True
        raise ValueError("incomplete open PR inventory")


def _landing(row, requests, repo):
    """Whether the listed PR's landing request can change something this tick.

    An approved PR waited for its turn among every open PR: its request was
    written, and three drains passed without reading it. The listing already
    names the head, the labels and the arm. It only orders the work; the arm
    path reads all of them again."""
    key = (repo, row["number"], (row.get("head") or {}).get("sha"))
    labels = row.get("labels")
    if (key not in requests or row.get("draft") is not False or not isinstance(labels, list)
            or any(not isinstance(x, dict) or not isinstance(x.get("name"), str) for x in labels)):
        return False
    if any(x["name"].casefold() in {"hold", "do-not-merge"} for x in labels):
        # Queue admission clears REST auto_merge. Give a previously admitted
        # head a turn to check GraphQL even when the listing looks unarmed.
        return bool(row.get("auto_merge")) or requests[key] == "admitted"
    # A settled arm that is gone again, for example after a hold came and went.
    return requests[key] is None or (
        requests[key] == "admitted" and "auto_merge" in row and row["auto_merge"] is None)


def _schedule(live, inventory, history, tick, limit):
    """Give each scope first access even if one held action uses all remaining reads."""
    groups = [live, inventory, history]
    turns = [i for i in (0, 0, 0, 0, 1, 2) if groups[i]]
    if not turns:
        return []
    rounds, offset = divmod(tick, len(turns))
    queues = []
    for i, group in enumerate(groups):
        # Sort globally so rotating the first listing cannot undo PR rotation.
        group.sort()
        turn = rounds * turns.count(i) + turns[:offset].count(i)
        queues.append(deque(rotate(group, turn)))
    selected = []
    size = min(limit, sum(map(len, groups)))
    for i in cycle(rotate(turns, offset)):
        if queues[i]:
            selected.append(queues[i].popleft())
            if len(selected) == size:
                break
    return selected


def next_tick(path, *, preview):
    """Advance under the event lock, even if this pass later exhausts quota."""
    try:
        tick = int(path.read_text())
    except FileNotFoundError:
        tick = 0
    if not preview:
        import tempfile
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            stream.write(str(tick + 1))
        Path(stream.name).replace(path)
    return tick


def rotate(values, tick):
    if not values:
        return values
    start = tick % len(values)
    return values[start:] + values[:start]
