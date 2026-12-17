"""Tick-local limits and discovery hints for GitHub PR drains."""
from contextvars import ContextVar
from dataclasses import dataclass, field
import re
import subprocess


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
    """Reuse only for deciding whether an admitted arm needs another look.

    A missing row never settles an event. An incomplete listing is UNKNOWN.
    Mutation gates continue to use independent live reads.
    """
    gh: object
    numbers: dict = field(default_factory=dict)
    complete: set = field(default_factory=set)
    details: dict = field(default_factory=dict)

    def read(self, path, *args):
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
