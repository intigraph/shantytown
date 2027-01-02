"""The one job record an alert launch may act on, from its reservation to its end.

# arming: library; the alert branch of `st agent spawn` in cli.py is the only caller.

A launch finds its record by name at every step, and between the steps it asks
trackers, tmux and the harness, which takes seconds. A record replaced meanwhile
was then changed, had its error and receipts written, and lost its pane, all
for a launch it did not belong to. Checking each step by hand missed the next
writer every time, so ephemeral.read() and ephemeral.write() ask here instead.

Only alert launches hold custody. Their episode has one permanent reservation,
so nothing may start, end or retry on a record that does not match it.

This proves the record, not the pane: a session replaced under the same name
while the record stays as it was is not seen here.
"""
from __future__ import annotations

import contextlib
import json
from pathlib import Path

from . import ephemeral as eph
from . import investigate_alert

#: What names this launch. The ticket claim separates two launches of one ticket
#: and the launcher token two controllers of one claim.
BINDING = ("name", "job", "item", "harness", "host", "request_id", "ticket", "ticket_claim",
           "source", "requester", "recruit", "spawned_by", "spawned_at",
           "alert_event", "alert_drainer", "alert_graph")
_ORDER = (eph.LAUNCHING, eph.LIVE, eph.ENDING, eph.DONE)
_ABSENT = object()
_UNREADABLE = (*eph._RECORD_ERRORS, KeyError, TypeError)


class Custody:
    def __init__(self, root, rec):
        self.root = Path(root)
        # A copy: the launch goes on changing its own record in memory.
        frozen = json.loads(json.dumps(rec))
        self.name = frozen["name"]
        self.binding = {key: frozen.get(key, _ABSENT) for key in BINDING}
        self.launcher = frozen.get("launcher", _ABSENT)
        self.state = frozen["state"]
        self.reserved = False
        #: Set just before the runtime starts. From then on the job moves its own
        #: record on, and a refusal no longer means that nothing happened.
        self.attempted = False
        self.lost = ""
        self._released = False

    def covers(self, root, name) -> bool:
        return not self._released and name == self.name and Path(root) == self.root

    def _refuse(self, why):
        # Final. A record put back later proves nothing about what happened
        # to the pane in between, so this launch never acts again.
        self.lost = self.lost or why
        raise eph.CustodyRefused(f"alert launch {self.name}: {self.lost}; "
                                 "record, pane and reservation left as they are")

    def _mismatch(self, rec) -> str:
        if not isinstance(rec, dict):
            return "job record is not an object"
        state = rec.get("state")
        if self.attempted:
            known = state in _ORDER and _ORDER.index(state) >= _ORDER.index(self.state)
        else:
            known = state == self.state
        if not known:
            return "job record changed state"
        # Going live or ending takes the launcher token off the record.
        if state == eph.LAUNCHING and rec.get("launcher", _ABSENT) != self.launcher:
            return "job record belongs to another launcher"
        if any(rec.get(key, _ABSENT) != value for key, value in self.binding.items()):
            return "job record binding changed"
        return ""

    def read(self) -> dict:
        """The record, proved to be this launch's own, or CustodyRefused."""
        if self.lost:
            self._refuse(self.lost)
        try:
            # Never the archive: a launch in progress is not archived.
            rec = eph._read_record(self.root, eph._path(self.root, self.name), trusted=True)
            why = self._mismatch(rec)
            if not why and self.reserved:
                investigate_alert.check_job(self.root, rec)
        except FileNotFoundError:
            why = "job record is missing"
        except _UNREADABLE as error:
            why = f"job record or its reservation is unproved ({type(error).__name__})"
        if why:
            self._refuse(why)
        return rec

    def _locked(self):
        return contextlib.nullcontext() if eph.lock_held(self.root) else eph.lock(self.root)

    def check(self) -> None:
        """Prove the record under the ledger lock, after an outside read."""
        try:
            with self._locked():
                eph.read(self.root, self.name)
        except eph.CustodyRefused:
            raise
        except _UNREADABLE as error:
            self._refuse(f"job record is unreadable ({type(error).__name__})")

    @contextlib.contextmanager
    def writing(self, rec):
        """One write: the record on disk is proved and replaced in one lock."""
        with self._locked():
            self.read()
            requeued = bool(rec.get("requeued_as"))
            if not requeued and any(rec.get(key, _ABSENT) != value
                                    for key, value in self.binding.items()):
                self._refuse("write would change the job record binding")
            yield
            self.state = rec["state"]
            # Its ticket has passed to the replacement; this launch is over.
            self._released = requeued

    def reserve(self, expected) -> None:
        """Spend the episode's permanent reservation on the admitted record."""
        with self._locked():
            if self.read() != expected:
                self._refuse("job record changed during admission")
            investigate_alert.check_job(self.root, expected, reserve=True)
            self.reserved = True

    def release(self) -> None:
        """The launch removed its own record."""
        self._released = True


@contextlib.contextmanager
def hold(root, rec):
    custody = Custody(root, rec)
    token = eph._CUSTODY.set(custody)
    try:
        yield custody
    finally:
        eph._CUSTODY.reset(token)
