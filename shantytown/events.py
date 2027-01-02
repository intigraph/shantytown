"""events — the stop-event stream. A TYPED substrate, kept OFF the plate.

arnold's #6 ruling (gt-wisp-w4j2af). A stop event is NOT a work item:

    plate() surfaces tracker items assigned to the agent — so if stop-events were
    plain items, every worker idle-stop would become the lead's "one plate item",
    crowding out real work (and the plate is singular — it cannot hold a flood).
    So stop-events are a DISTINCT TYPE; the drain reads them by that type; plate()
    EXCLUDES them. A stop event is not work you pick up; it is an event the hook
    pushes.

Two halves meet HERE, in this store (arnold's correction to my proposal):
    SEND  — a non-root role, at its own stop, PERSISTS an event addressed to its
            route_stop destination. persist = SURVIVAL: a rise to an absent admin
            cannot vanish, because it is on disk before anyone reads it.
    RECEIVE — a destination (lead/admin), at ITS stop, DRAINS the events addressed
            to it and injects them into its MODEL (decision:block + reason). The
            blocking hook draining this store is DELIVERY. That is why lead/admin
            need blocking_stop and a worker does not — it never receives.

persist is survival; drain is delivery. They are not either/or; they are the two
ends of one durable seam.

RAIL — BLOCK-ONCE (mandatory, the single most likely way to ship a wedged tier).
Claude Code Stop hooks fire on EVERY stop. A drain that re-blocks whenever the
store is non-empty loops the destination forever — it can never go idle. So drain
MARKS each event delivered and returns it ONCE; a later stop with nothing new
drains empty and the destination idles.

WHAT AN EVENT MUST CARRY (aegis-w9z1, measured by sattler 2026-07-19). The rail
above names the fact that makes the naive payload unactionable: a Stop hook fires
per TURN, not per SESSION. So "X stopped" does NOT mean X is idle — sattler was
handed three such events, opened both panes, and found tim in `Envisioning… (39s)`
and kelly in `Musing… (38s)`, both mid-flight, both items still in_progress. Acting
on the event name would have re-dispatched over two working agents — the exact
mid-flight send dispatch/triage exists to refuse. And the payload was
{delivered, frm, reason, rose}: NO timestamp (events cannot be ordered or aged),
NO item (the coordinator must go re-read the tracker per agent), and `reason` is
the ROUTING reason, null in every real event. The event could not be acted on
without redoing by hand the whole investigation it was supposed to save.

So an event now records `ts` (when) and `item`/`item_status` (what it held, and
whether that moved). It deliberately does NOT record a liveness verdict: the
sender is INSIDE its own Stop hook when it persists, so the only pane it could
judge is its own, mid-hook — and any verdict stamped at emit is stale by the time
a destination reads it, which is precisely the failure being fixed. Liveness is
therefore computed at DRAIN time, by the reader, against a live pane
(stop_event._drain). Here we store only facts that are true when written.
"""
from __future__ import annotations
import fcntl
import json
import math
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable


ALREADY_DELIVERED = object()
_BUSY = object()
_FILE_ERRORS = (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError)


def warn_delivery(message):
    # A broken diagnostic stream must never interrupt a claimed batch.
    try:
        print(message, file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


def _warn_event(path, exc):
    # Conversion errors can include private event text in their message.
    warn_delivery(f"events: SKIPPING {path.name} ({type(exc).__name__})")


# Allow the normal half-second pane settle, but never wait for an unbounded
# send-keys subprocess. All contended events share this stop-hook budget.
_DRAIN_WAIT = 0.8


@dataclass(frozen=True)
class StopEvent:
    """One agent stopped; this is where its stop went. NOT a WorkItem — it never
    reaches a plate. `reason` is None for a clean finish; route_stop fills it
    (LEAD_UNREACHABLE) on a rise, and a lead fills it on escalate."""
    id: str
    to: str                      # the destination route_stop chose
    frm: str                     # who stopped
    reason: str | None = None
    rose: bool = False           # did it rise past a down lead to the admin?
    delivered: bool = False      # BLOCK-ONCE marker: has the drain handed it over?
    shells: int | None = None    # background shells the sender still owned AT STOP
                                 # (aegis-q73g). "weaver stopped" and "weaver
                                 # stopped, 1 shell still running" are different
                                 # facts and only the second is actionable — a
                                 # stop event carrying only the first invites the
                                 # destination to book turn-end as task-end.
                                 # None = NOT REPORTED, never "zero".
    ts: float = 0.0              # epoch seconds at persist. 0.0 = UNSTAMPED (an
                                 # event written before aegis-w9z1) — the reader
                                 # must render that as "age unknown", never as
                                 # "just now", which is the one wrong answer.
    context_k: float | None = None
                                 # the sender's context depth AT STOP, in k tokens
                                 # (aegis-h562). "gennaro stopped" and "gennaro
                                 # stopped past the 400k cycle threshold at 687k"
                                 # are different facts, and only the second tells
                                 # the destination not to hand it the next item
                                 # until it cycles. None = NOT REPORTED (a turn was
                                 # in flight so the footer was gone), never "fine".
    item: str | None = None      # what `frm` held at its stop, if anything
    detail: str | None = None    # WHY the reason holds, in the words of whoever
                                 # decided it (aegis-jms5s8). `reason` says
                                 # `lead-unreachable`; `detail` says which of the
                                 # four causes, and they want OPPOSITE remedies —
                                 # RESTART a lead with no pane, RELAUNCH one that
                                 # is up but carries no `drain`, and treat an
                                 # unreadable one as UNVERIFIED rather than broken.
                                 # tier.LeadStatus computes exactly that and
                                 # route_stop carries it out as Routing.detail;
                                 # until now persist DROPPED it, so every rise
                                 # reached the coordinator as an anonymous string.
                                 # Measured 2026-09-06: 5 rises in one evening,
                                 # detail=None on all five, and the mechanism had
                                 # to be GUESSED across six rounds because the
                                 # channel discarded its own cause. None = the
                                 # decider supplied none, never "no reason".
    item_status: str | None = None
                                 # its status, or "?" meaning COULD NOT LOOK.
                                 # item=None + status=None is "plate was empty";
                                 # item=None + status="?" is "the tracker did not
                                 # answer". Collapsing those two would let a
                                 # coordinator read a failed lookup as finished
                                 # work — the aegis-mt0r class.

    # API errors bypass normal Stop. Additive fields preserve legacy events.
    kind: str = "stop"
    error: str | None = None
    error_details: str | None = None
    last_assistant_message: str | None = None


@runtime_checkable
class Events(Protocol):
    """The stop-event stream. Two methods, and neither is get/update/create — this
    is deliberately NOT the Tracker (whose three-method surface is pinned by a
    ruling). Sharing the Tracker's SUBSTRATE (one store) does not mean sharing
    its protocol; a stop event and a work item are different types on one store."""
    def persist(self, to: str, frm: str, reason: str | None, rose: bool,
                shells: int | None = None, item: str | None = None,
                item_status: str | None = None,
                context_k: float | None = None,
                detail: str | None = None,
                kind: str = "stop", error: str | None = None,
                error_details: str | None = None,
                last_assistant_message: str | None = None) -> StopEvent:
        """SEND: durably record an event addressed to `to`. Survival guarantee —
        it is on the store before it is read, so it cannot vanish if `to` is down.

        Everything past `rose` is optional so an Events impl written before q73g /
        w9z1 still satisfies this protocol — the fields are additive, and a caller
        that cannot measure one passes nothing and gets None (not reported), which
        is the truth."""
        ...
    def drain(self, me: str, accept: Callable[[StopEvent], bool] | None = None
              ) -> list[StopEvent]:
        """RECEIVE: return MY undelivered events and MARK them delivered (block-
        once). A second drain with nothing new returns [] — the destination idles.

        `accept` DEFERS rather than filters: an event it rejects is neither
        returned NOR marked, so it stays pending for a later drain. That is how a
        reader declines to be woken by a turn boundary (the sender is still
        mid-flight) without ever dropping the event. Rejecting everything is safe:
        drain returns [] and the reader idles, exactly as with an empty store.

        This is a SIGNATURE widening, not a surface one: still two methods, and
        the predicate stays with the CALLER, so the store never learns what
        'busy' means (aegis-w9z1)."""
        ...
    def pending(self, me: str) -> list[StopEvent]:
        """LOOK, don't take: MY undelivered events, marking NOTHING (aegis status
        flags). This is the third method on a protocol that is proud of having two,
        and it earns the slot for one reason — the only other way to ask "how many
        events am I holding?" was drain(), which ANSWERS BY CONSUMING. A status bar
        polling drain() would deliver every event to /dev/null and the destination
        would never be told it had them: the delivery guarantee destroyed by a
        read. So the read exists, separately, and drain() is defined in terms of
        it — pending() and drain() cannot disagree about what is pending."""
        ...


class FilesEvents:
    """The zero-dependency floor, and the leak detector for BeadsEvents. One event
    is one json file under <root>/events/ — a directory the tracker's plate() never
    globs (items live under <root>/items/), so exclusion-from-plate is STRUCTURAL
    here, not a filter that could be forgotten."""

    def __init__(self, root: Path):
        self.root = Path(root)

    @staticmethod
    def _n(stem: str) -> int:
        """ev-10 sorts BEFORE ev-2 as a string. Order events by their number, so
        'oldest first' means what it says — the reader now ages and collapses
        them, and a lexicographic order would hand it the wrong 'latest'."""
        tail = stem[3:]
        return int(tail) if tail.isdigit() else 0

    def _next_id(self) -> str:
        if not self.root.is_dir():
            return "ev-1"
        n = 1 + max(
            (int(f.stem[3:]) for f in self.root.glob("ev-*.json") if f.stem[3:].isdigit()),
            default=0,
        )
        return f"ev-{n}"

    @staticmethod
    def _key_id(key):
        import hashlib
        return "ev-key-" + hashlib.sha256(key.encode()).hexdigest()

    def keyed(self, key) -> StopEvent | None:
        """One producer's event, delivered or not, without scanning the history."""
        try:
            return self._read(self.root / (self._key_id(key) + ".json"))
        except FileNotFoundError:
            return None

    def pending_key(self, me, key):
        event = self.keyed(key)
        return event is not None and event.to == me and not event.delivered

    def persist(self, to: str, frm: str, reason: str | None, rose: bool,
                shells: int | None = None, item: str | None = None,
                item_status: str | None = None,
                context_k: float | None = None,
                detail: str | None = None, *, key: str | None = None,
                kind: str = "stop", error: str | None = None,
                error_details: str | None = None,
                last_assistant_message: str | None = None) -> StopEvent:
        self.root.mkdir(parents=True, exist_ok=True)
        # A stable producer key makes a retried terminal notification idempotent,
        # including after its consumer has marked the first event delivered.
        if key is not None:
            event_id = self._key_id(key)
        else:
            event_id = self._next_id()
        ev = StopEvent(id=event_id, to=to, frm=frm, reason=reason, rose=rose,
                       shells=shells, ts=time.time(), item=item,
                       item_status=item_status, context_k=context_k,
                       detail=detail, kind=kind, error=error,
                       error_details=error_details,
                       last_assistant_message=last_assistant_message)
        # ATOMIC: tmp + rename. write_text() straight to the final name is how
        # the empty ev-172.json happened — a writer killed between open() and
        # write left a 0-byte file that every pending() then choked on. rename
        # within one directory is atomic on POSIX, so a reader sees the old
        # world or the new file, never a torn one.
        payload = {
            "to": ev.to, "frm": ev.frm, "reason": ev.reason,
            "rose": ev.rose, "delivered": ev.delivered, "shells": ev.shells,
            "ts": ev.ts, "item": ev.item, "item_status": ev.item_status,
            "context_k": ev.context_k, "detail": ev.detail,
            "kind": ev.kind, "error": ev.error, "error_details": ev.error_details,
            "last_assistant_message": ev.last_assistant_message,
        }
        path = self.root / f"{ev.id}.json"
        if key is None:
            self._write_json(path, payload)
        else:
            # Publish complete bytes without replacing an existing event. A
            # crash or concurrent producer may repeat this key after delivery.
            fd, temporary = tempfile.mkstemp(dir=self.root, prefix=".event-")
            try:
                with os.fdopen(fd, "w") as stream:
                    json.dump(payload, stream)
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    return self._read(path)
            finally:
                os.unlink(temporary)
        return ev

    @staticmethod
    def _write_json(path: Path, d: dict) -> None:
        # A late confirmation and a timed-out drain can both mark delivery.
        # Their identical updates must never share a temporary inode.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".event-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(d, stream, indent=2, sort_keys=True)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    @staticmethod
    def _load(p: Path) -> dict:
        # Validate before either trusting a receipt or feeding a malformed
        # sender, timestamp or detail into the hook's batch renderer.
        d = json.loads(p.read_text())
        if not isinstance(d, dict) or not isinstance(d["to"], str) or not isinstance(d["frm"], str):
            raise TypeError
        for field in ("delivered", "rose"):
            if not isinstance(d.get(field, False), bool):
                raise TypeError
        for field in ("reason", "item", "item_status", "detail", "kind", "error",
                      "error_details", "last_assistant_message"):
            if d.get(field) is not None and not isinstance(d[field], str):
                raise TypeError
        if d.get("shells") is not None and not isinstance(d["shells"], int):
            raise TypeError
        if d.get("context_k") is not None and not math.isfinite(d["context_k"]):
            raise ValueError
        if not math.isfinite(float(d.get("ts", 0.0))):
            raise ValueError
        return d

    def _read(self, p: Path) -> StopEvent:
        d = self._load(p)
        # shells defaults to None for events written before q73g — an old event
        # genuinely did not report one, so the default IS the correct reading.
        return StopEvent(id=p.stem, to=d["to"], frm=d["frm"], reason=d.get("reason"),
                         rose=d.get("rose", False), delivered=d.get("delivered", False),
                         shells=d.get("shells"),
                         ts=float(d.get("ts") or 0.0), item=d.get("item"),
                         item_status=d.get("item_status"),
                         context_k=d.get("context_k"),
                         detail=d.get("detail"), kind=d.get("kind", "stop"),
                         error=d.get("error"), error_details=d.get("error_details"),
                         last_assistant_message=d.get("last_assistant_message"))

    def pending(self, me: str) -> list[StopEvent]:
        """PURE READ — no mkdir, no rewrite, nothing marked.

        One corrupt file must not dam the store. An EMPTY ev-172.json (a writer
        killed mid-write, before persist() became atomic) made this loop raise on
        every drain for every destination: sattler's Stop hook died 47 events deep,
        her picture of finished work froze, and she re-slung a CLOSED security bead
        twice from the stale list (aegis-jk40, 2026-07-23). latest_by_sender()
        already skipped corrupt files; this loop crashed on them — same store, two
        answers. Skip LOUDLY: a warning names the file so the operator sees the
        corruption, instead of the whole event system silently dying around it."""
        if not self.root.is_dir():
            return []
        mine = []
        for p in sorted(self.root.glob("ev-*.json"), key=lambda q: self._n(q.stem)):
            try:
                ev = self._read(p)
            except _FILE_ERRORS as exc:
                _warn_event(p, exc)
                continue
            # The notice queue owns delivery, but activity readers still need the stop.
            if ev.to == me and not ev.delivered and ev.kind != "bundled-stop":
                mine.append(ev)
        return mine

    def latest_by_sender(self) -> dict:
        """The most recent stop-event timestamp for each SENDER — the closest
        proxy the store has to "when did this agent last do something" (aegis-h4qe
        last-activity, until Part B captures per-tool-call events). A PURE READ
        over the whole store, delivered or not: a stop is a stop regardless of
        whether a coordinator drained it. Senders with only ts=0 events (written
        before timestamps existed) are omitted rather than reported as "just now"
        — a fabricated recency is the one wrong answer (the mt0r lesson)."""
        latest: dict[str, float] = {}
        if not self.root.is_dir():
            return latest
        for p in self.root.glob("ev-*.json"):
            try:
                ev = self._read(p)
            except _FILE_ERRORS:
                continue
            if ev.ts and ev.ts > latest.get(ev.frm, 0.0):
                latest[ev.frm] = ev.ts
        return latest

    def drain(self, me: str, accept=None) -> list[StopEvent]:
        # `accept` DEFERS rather than drops: an event the caller will not take
        # right now is neither returned nor marked, so it stays pending for a
        # later drain. Reading is separated from marking (pending is a pure read)
        # so a caller can look without consuming — the two halves must not be one
        # call, or "I looked" and "I took delivery" become the same act.
        mine = [ev for ev in self.pending(me) if accept is None or accept(ev)]
        deadline = time.monotonic() + _DRAIN_WAIT
        outcomes = {ev.id: self._claim(ev, wait=False) for ev in mine}
        for ev in mine:
            if outcomes[ev.id] is _BUSY:
                outcomes[ev.id] = self._claim(ev, deadline=deadline)
        return [ev for ev in mine if outcomes[ev.id] is True]

    def _claim(self, event, **options):
        # A failed receipt write must not discard earlier committed claims.
        # Live callers still need the exception if a send already took place.
        try:
            return self._deliver(event, lambda: True, **options)
        except _FILE_ERRORS as exc:
            _warn_event(self.root / f"{event.id}.json", exc)
            return False

    def deliver_once(self, event: StopEvent, send: Callable):
        """Serialize a live send with a stop drain of the same event.

        Lock the pending inode and re-read the path after waiting. The atomic
        replacement ends contention because the new inode is already delivered.
        A crash before confirmation releases the lock with the fallback intact.
        """
        return self._deliver(event, send)

    def redirect_pending(self, event: StopEvent, recipients: list[str]) -> None:
        """Move a pending event under the same lock used by receipt writers."""
        path = self.root / f"{event.id}.json"
        with path.open() as stream:
            if not self._lock(stream, False, None):
                return
            data = self._load(path)
            if data.get("delivered") or data["to"] != event.to:
                return
            # Never return to an earlier recipient. A stale drain waiting on
            # the old inode must fail its destination check after replacement.
            previous = data.setdefault("previous_recipients", [])
            for name in recipients:
                if name not in previous and name not in (event.to, data["frm"]):
                    previous.append(event.to)
                    data["to"] = name
                    self._write_json(path, data)
                    return

    def _deliver(self, event, send, *, wait=True, deadline=None):
        path = self.root / f"{event.id}.json"
        try:
            stream = path.open()
        except OSError as exc:
            _warn_event(path, exc)
            return False
        try:
            try:
                if not self._lock(stream, wait, deadline):
                    return _BUSY
                data = self._load(path)
            except _FILE_ERRORS as exc:
                _warn_event(path, exc)
                return False
            if (data["to"] != event.to or data["frm"] != event.frm
                    or data.get("reason") != event.reason or data.get("item") != event.item):
                return False
            if data.get("delivered"):
                return ALREADY_DELIVERED
            confirmed = send()
            if confirmed is True:
                data["delivered"] = True
                self._write_json(path, data)
            return confirmed
        finally:
            # Closing the lock handle cannot undo an atomic receipt replacement.
            try:
                stream.close()
            except OSError as exc:
                warn_delivery(f"events: close failed for {path.name} ({type(exc).__name__})")

    @staticmethod
    def _lock(stream, wait, deadline):
        if wait and deadline is None:
            fcntl.flock(stream, fcntl.LOCK_EX)
            return True
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if not wait:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # Only a drain can time out. Prefer a duplicate to
                    # losing the fallback if the sender never returns.
                    return True
                time.sleep(min(0.01, remaining))


class NullEvents:
    """Second implementation — the leak detector. In-memory, so it proves the
    SEND/RECEIVE logic never reaches for the disk or bd. Tests use it."""

    def __init__(self):
        self._events: list[StopEvent] = []
        self._n = 0

    def persist(self, to: str, frm: str, reason: str | None, rose: bool,
                shells: int | None = None, item: str | None = None,
                item_status: str | None = None,
                context_k: float | None = None,
                detail: str | None = None,
                kind: str = "stop", error: str | None = None,
                error_details: str | None = None,
                last_assistant_message: str | None = None) -> StopEvent:
        self._n += 1
        ev = StopEvent(id=f"ev-{self._n}", to=to, frm=frm, reason=reason, rose=rose,
                       shells=shells, ts=time.time(), item=item,
                       item_status=item_status, context_k=context_k,
                       detail=detail, kind=kind, error=error,
                       error_details=error_details,
                       last_assistant_message=last_assistant_message)
        self._events.append(ev)
        return ev

    def pending(self, me: str) -> list[StopEvent]:
        return [e for e in self._events if e.to == me and not e.delivered]

    def drain(self, me: str, accept=None) -> list[StopEvent]:
        mine = [e for e in self.pending(me)
                if accept is None or accept(e)]        # rejected -> stays pending
        # replace with delivered=True copies (frozen dataclass) — block-once.
        for e in mine:
            self._events[self._events.index(e)] = StopEvent(
                id=e.id, to=e.to, frm=e.frm, reason=e.reason, rose=e.rose,
                delivered=True, shells=e.shells, ts=e.ts, item=e.item,
                item_status=e.item_status, context_k=e.context_k,
                detail=e.detail, kind=e.kind, error=e.error,
                error_details=e.error_details,
                last_assistant_message=e.last_assistant_message)
        return mine
