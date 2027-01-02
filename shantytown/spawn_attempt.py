"""Local, best-effort observations of launch requests, including early refusals."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import time
import uuid

from . import drain_log

_ENV = "SEEDS_SPAWN_ATTEMPT_ID"
_current = ContextVar("spawn_attempt", default=None)


@dataclass
class Attempt:
    identifier: str
    item_reads: int = 0
    sd_shows: int = 0
    disposition: str = "error"

    def emit(self, root, phase):
        try:
            row = dict(attempt_id=self.identifier, phase=phase, at_ns=time.time_ns())
            if phase == "end":
                row.update(disposition=self.disposition, item_reads=self.item_reads,
                           sd_shows=self.sd_shows, http_requests=None)
            drain_log.append_segment(root, (json.dumps(row) + "\n").encode(),
                                     name="spawn-attempts.jsonl", wait=0)
        except Exception:  # A lost observation must never decide admission or mask a refusal.
            pass


@contextmanager
def observe(root, *, dry_run):
    attempt = Attempt(uuid.uuid4().hex)
    token = _current.set(attempt)
    try:
        if not dry_run:
            attempt.emit(root, "start")
        yield attempt
    finally:
        _current.reset(token)
        if not dry_run:
            attempt.emit(root, "end")


def disposition(value):
    if (attempt := _current.get()) is not None:
        attempt.disposition = value


def item_read():
    if (attempt := _current.get()) is not None:
        attempt.item_reads += 1


def sd_environment(env, *, show=False):
    """Annotate only the private child environment, after cache selection."""
    env.pop(_ENV, None)
    if (attempt := _current.get()) is not None:
        env[_ENV] = attempt.identifier
        if show:
            attempt.sd_shows += 1
