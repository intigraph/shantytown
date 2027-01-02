"""inbox — messages addressed to an agent. A THIRD type, kept OFF the plate.

The operator, 2026-07-19: *"an inbox concept we can map to beads or other ticket
modules."* So the concept is a PROTOCOL with two implementations, selected by the
same `--backend {files,beads}` switch the tracker already uses. There is no second
selection mechanism, and there is no hardcoded store.

THREE TYPES, ONE SUBSTRATE — the argument is events.py's, applied again:

    WORK ITEM   something to DO.        Surfaces on the plate. At most one.
    STOP EVENT  something that HAPPENED to a report. Pushed by a hook, drained
                into a destination's model at its own stop. Never on the plate.
    MESSAGE     something someone SAID to you. Read when you look. Never on the
                plate either.

The rule that matters is the one events.py already paid for: a message must not
become a plate item. plate() returns AT MOST ONE item, so every message that
reached it would EVICT the agent's actual work — one `st inbox ellie "nice job"`
and ellie's plate says "nice job" while a P1 sits behind it. For FilesInbox that
exclusion is STRUCTURAL (its own directory, which no plate reader globs, exactly
like events/). For TrackerInbox it CANNOT be structural — the whole point is that
it lives on the ticket system — so it is a marker the plate readers exclude, and
`is_message()` below is that ONE predicate, shared by both plate readers so they
cannot drift about what a message is.

THE SHAPE (three methods, and the split is the same one events.py makes):

    deliver()    write. The survival guarantee — it is on the store before it is
                 read, so a recipient who is down still gets it.
    unread()     PURE READ. Marks nothing. This is what `st inbox --count` polls,
                 and a counter that consumed what it counted would destroy the
                 delivery it was reporting on (see events.py's RAIL comment; we
                 are not making that mistake twice in one codebase).
    mark_read()  the state change, separate from observation. The CLI invokes it
                 explicitly for `--read`, or for the one pointer whose live pane
                 submission it just verified; counting/listing remain pure.

There is no general get(id). The optional ReceiptInbox seam in inbox_bridge.py
adds a narrow marker lookup for cross-harness delivery proof, implemented by
both backends. It includes read messages so a retry cannot resurrect an already
acknowledged handoff. The full payload stays in the bridge spool, not the inbox.
"""
from __future__ import annotations
import json
import os
import hashlib
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable

from .item_status import ITEM_STATUSES, REVIEW_WAITS
from .protocols import WorkItem
from . import operator_policy


@dataclass(frozen=True)
class Message:
    """One thing somebody said to an agent. NOT a WorkItem — it never reaches a
    plate. `frm` is optional because a tracker-backed message may not be able to
    carry it (see TrackerInbox): None means "we do not know who sent this", never
    "the system sent it"."""
    id: str
    to: str
    body: str
    frm: str | None = None
    read: bool = False
    # Where a native inbox row is stored, so its acknowledgment needs no lookup.
    # Not identity: the same message read by ID carries no window.
    window: str | None = field(default=None, compare=False, repr=False)


# The marker a TRACKER-backed message carries, and the ONE place the shape of it
# is written down. A title prefix rather than a label, because it is the only
# field BOTH plate readers can already see: files.plate reads a WorkItem, and a
# WorkItem has no labels. (TrackerInbox also sets a `labels` field so a human can
# `bd list -l inbox`, but the label is convenience — the prefix is the mechanism.
# Two sources of truth for one decision is how they drift.)
PREFIX = "inbox:"

# ...and the prefix `st mail -d` used before the inbox existed. Those items are on
# the live aegis store RIGHT NOW, assigned and open, which means they are on real
# agents' plates today — the exact defect this type exists to prevent. Excluding
# the legacy prefix too is not tidiness; it un-breaks the plates already broken.
_LEGACY_PREFIX = "mail:"
MESSAGE_PREFIXES = (PREFIX, _LEGACY_PREFIX)


def is_message(title: str) -> bool:
    """Is this tracker item a MESSAGE rather than work? The one predicate, shared
    by files.plate and beads.plate so the two backends cannot disagree about what
    belongs on a plate (the two-implementation equivalence rule, aegis-260i)."""
    t = (title or "").lstrip()
    return t.startswith(MESSAGE_PREFIXES)


_legacy_inbox_policy = ContextVar("st_legacy_inbox_policy", default=True)


@contextmanager
def legacy_inbox_policy(enabled: bool):
    """One command's selected configuration; library callers keep seed guards."""
    token = _legacy_inbox_policy.set(enabled)
    try:
        yield
    finally:
        _legacy_inbox_policy.reset(token)


def legacy_inbox_enabled() -> bool:
    return _legacy_inbox_policy.get()


def is_board_message(title: str, labels=()) -> bool:
    marked = is_message(title) or any(str(label).lower() == "inbox" for label in (labels or ()))
    return marked and legacy_inbox_enabled()


# Labels that mean a HUMAN DECISION gates this bead's completion — it is not an
# implementer's to run. The vocabulary is fragmented in the store (all four are
# in live use), so match the FAMILY, not one spelling; a canonicalization is a
# separate cleanup, and until it lands under-matching would silently reopen the
# hole this closes.
_DECISION_LABELS = frozenset({"decision-needed", "decision"})


def _decision_labels():
    operator = operator_policy.current()
    return _DECISION_LABELS | operator.decision_labels | operator.needs_decision_labels


def is_decision(labels) -> bool:
    """Is this bead gated on a human decision, so NOT implementer work?

    A third kind of thing that must never be auto-fed to a worker with "execute
    and close" — the same class of mistake as putting a message on a plate, one
    level up. aegis-2og7d: the haul advance fed two one-way-door forge-token
    revokes on the operator's PERSONAL account (aegis-nmc0 -> weaver, aegis-w4nn ->
    harding) each with "read it and execute; close it when done", during the
    live apz9 approval-forging incident. Both agents held; the trap only has to
    win once. Executing revokes a production credential on a human's identity
    with no ack; closing-without-executing is marks-done-without-doing.

    Shared by the haul advance (stop_event._assigned_to), the Rule Zero feed
    (feed_check.hauls) and coordinator dispatch (feed_check.dispatchable) so the
    three cannot disagree about what a worker may be handed — the same single-
    predicate discipline as is_message, for the same drift reason."""
    return any(operator_policy.normalize_label(lbl or "") in _decision_labels()
               for lbl in (labels or []))


class OperationClaimRefused(RuntimeError):
    """An exact operation/metadata refusal must also stop pane delivery."""


def is_deploy_operation(item) -> bool:
    """Exclude phase-CAS operation records from ordinary dispatch and claims.

    Labels survive lean projections; agent_context covers native admission
    records without that label. Unreadable context cannot prove ordinary work.
    This is a read-only discriminator, never a change to operation state.
    """
    get = item.get if isinstance(item, dict) else lambda key, default=None: getattr(item, key, default)
    if any(str(label).strip().lower() == "deploy-operation"
           for label in (get("labels") or ())):
        return True
    context = get("agent_context")
    if context is None or context == "":
        return False
    if isinstance(context, str):
        try:
            context = json.loads(context)
        except (ValueError, RecursionError):
            return True
    return not isinstance(context, dict) or "deploy_admission" in context


# aegis-8dda.1 (Sattler ruling A): machine-produced operations records are
# not backlog work. They leave plates, ranking, feed, counts and reminders;
# each producer owns and closes its own records. A real fix for an alarm is a
# normal linked work item. `ops` is the seeds issue type (phase 2); the labels
# are the producers' existing markers so the count drops before migration.
OPS_RECORD_TYPES = frozenset({"ops"})
OPS_RECORD_LABELS = frozenset({
    "ops-record", "recurring-alarm", "recurring-alarm-fixed", "repo-health",
    "stack-release", "stack-stale-action", "gt:escalation", "escalation-record",
    "orphaned-duty",
})
# deploy-operation is deliberately absent: is_deploy_operation already gives
# those records a structured path that REFUSES them loudly at claim and rank.


def _ops_exclusion_enabled() -> bool:
    return os.environ.get("ST_OPS_RECORD_EXCLUSION", "1").strip() != "0"


def is_ops_label_set(labels) -> bool:
    """Do these labels mark an operations record? (Rollback: ST_OPS_RECORD_EXCLUSION=0.)"""
    if not _ops_exclusion_enabled():
        return False
    return any(str(label or "").strip().lower() in OPS_RECORD_LABELS for label in (labels or ()))


def item_type(item) -> str:
    """The tracker type of a row or item, lower case; "" when it has none."""
    get = item.get if isinstance(item, dict) else lambda key, default=None: getattr(item, key, default)
    return str(get("issue_type") or get("type") or "").strip().lower()


def is_receipt(kind, labels) -> bool:
    """Is this the receipt an unattended producer wrote about its own run?

    Type `ops` AND a label the deployment lists in `[haul] receipt_labels`. Both
    are needed: a label alone must not hide a task somebody filed about the
    producer. The type alone already keeps an item out of ready work
    (is_ops_record); this names the receipts among those, for the log line, and
    still holds when that rule is rolled back. The producer may read a receipt
    back as evidence (status, revision, labels), so closing, deferring or
    relabelling it is not a way to get it out of the ready count; the reader has
    to know it. Measured: a lead was reported as stalled on 33 "ready" items,
    and all 33 were receipts.
    """
    if kind not in OPS_RECORD_TYPES:
        return False        # before the config read, which ordinary work never needs
    return bool({operator_policy.normalize_label(lbl or "") for lbl in (labels or [])}
                & operator_policy.receipt_labels())


def is_ops_record(item) -> bool:
    """Is this tracker row an operations record rather than backlog work?"""
    if not _ops_exclusion_enabled():
        return False
    get = item.get if isinstance(item, dict) else lambda key, default=None: getattr(item, key, default)
    kind = item_type(item)
    labels = get("labels") or ()
    return kind in OPS_RECORD_TYPES or (isinstance(labels, (list, tuple, set, frozenset))
                                        and is_ops_label_set(labels))


def is_anchor(labels) -> bool:
    """A permanent referent record has no completion state; it is not work.

    Use the explicit label, not a title guess: a standing work queue remains
    actionable even when its title describes it as an anchor.
    """
    return any((label or "").strip().lower() == "anchor" for label in (labels or []))


# Labels meaning NO AGENT can clear this bead, whoever it is handed to: the
# action belongs to a human with access crew does not have. Distinct from
# _DECISION_LABELS, which gate a decision an agent could otherwise implement —
# here the WORK itself is out of reach, so "execute and close" is not merely
# unsafe, it is impossible.
# Human-only work can be OPEN/ready on a decision desk without blocked:human.
# Counting it as available work produces false Rule Zero/priority alerts.
_HUMAN_BLOCKED_LABELS = frozenset({"blocked:human", "blocked:external", "desk"})

# Labels/titles for beads that are RECORDS, not work: a session handoff is a
# report someone wrote, and an ANCHOR bead says "do not close" in its own title
# because it exists to be referenced. Feeding either to a worker asks it to
# "complete" something with no completion state.
_RECORD_LABELS = frozenset({"handoff"})
_RECORD_TITLE_PREFIXES = ("ANCHOR",)


def is_unfeedable(title, labels, kind="") -> bool:
    """Is this bead one NO free worker can be handed, beyond message/decision?

    MEASURED 2026-09-12 (aegis-uejki1) against the live store: `dispatchable`
    offered 12 beads and 4 of them could not be done by anyone it would be
    handed to — a 33% false-positive rate on the coordinator's own feed list:

        aegis-z4y0w0  blocked:human   a hypervisor-root resize, human-only
        aegis-btp8uc  blocked:human   a disk reclaim whose owner is a human
        aegis-jyvtts  handoff         a kelly session handoff RECORD
        aegis-9l283s  ANCHOR          "ANCHOR (do not close)" in its own title

    Why this matters more than a tidy list: `st fleet tend`'s feed signal reported
    "12 ready" and an administrator read it as gennaro having work, which fed a
    stop/relaunch decision at the lead tier. A feed count that includes items
    nobody can action does not merely waste a dispatch — it answers "does this
    agent have something to do" with yes when the truth is no.

    Same single-predicate discipline as is_message and is_decision, and shared
    with them by `dispatchable` so the three cannot drift apart.

    `kind` is the row's item_type(). An operations record may carry no label, so
    a caller that has no type gets the answer from title and labels alone. While
    each caller had to add is_ops_record itself, the stop haul did not, and fed
    items that hauls() skipped and `st go` refused.

    NOT included, deliberately:
      * `gt:escalation` — sattler asked for it and it is a NO-OP today: measured
        0 of 93 ready beads carry it, because escalation beads do not reach the
        ready pool at all. Its 304-bead glut distorts the OPEN pool, which is a
        different surface with a different fix. Adding a guard here would imply
        a hazard this function had removed, when it never reached this path.
      * `blocked:external` IS included though it is likewise 0 today: unlike
        the escalation label it is the same KIND of fact as blocked:human and
        the pair is how the store spells one idea, so matching only one half
        would under-match the moment someone uses the other.
    """
    t = (title or "").lstrip()
    if any(t.startswith(p) for p in _RECORD_TITLE_PREFIXES):
        return True
    low = {operator_policy.normalize_label(lbl or "") for lbl in (labels or [])}
    return (is_anchor(labels) or bool(low & (_HUMAN_BLOCKED_LABELS | operator_policy.current().needs_labels | _RECORD_LABELS))
            or is_ops_record({"issue_type": kind, "labels": low}) or is_receipt(kind, low))


def is_blocked(status) -> bool:
    """Is this bead BLOCKED, and therefore not workable by anyone right now?

    The FOURTH kind of thing that must never occupy a plate, and it arrives by
    the same road as the other three: `is_message` (a message is not work),
    `is_decision` (a human's call is not implementer work), and now this.

    MEASURED 2026-08-02: 16 beads with status `blocked` were assigned, ALL 16 of
    them, and the plate reader served them. That does not merely waste a turn —
    it CYCLES the agent. The plate hands over an item that is unworkable by
    definition, the agent burns a turn discovering that, stops, and the next stop
    event hands it straight back. Observed repeatedly in one evening: malcolm on
    one bead three times, plus gennaro, grant and muldoon on others.

    Worse than the wasted turns: an agent holding a blocked bead reads as BUSY to
    the coordinator. So the fleet reports capacity it does not have, and the
    beads themselves are invisible everywhere else — off `bd ready`, off the Rule
    Zero sweep, off every capacity report. `blocked` is the one status that is
    simultaneously on a plate and out of every queue.

    WIRED INTO THE TWO PLATE READERS ONLY, and that scope is measured rather
    than assumed: `bd ready` already excludes blocked (checked live — 126 ready,
    0 blocked), so hauls/dispatchable/Rule Zero were never leaking. `bd list` is
    what the plate readers use, and it DOES carry them (30 assigned to one agent,
    5 of them blocked). Adding the filter to the ready-based paths would be a
    branch that cannot execute, so it is deliberately not there.

    Tolerant of shape (str or a row-like mapping) because the two readers hold
    the bead in different forms — beads.plate a dict row, files.plate a WorkItem
    — and a predicate that only accepted one would grow a second implementation,
    which is the drift this file exists to prevent.
    """
    if isinstance(status, dict):
        status = status.get("status")
    return (status or "").strip().lower() == "blocked"


def is_deferred(status) -> bool:
    """Is this bead DEFERRED — a standing decision NOT to work it now?

    is_blocked's sibling, and the argument transfers verbatim: serving it CYCLES
    the agent. The plate hands over an item somebody deliberately set aside, the
    agent burns a turn discovering that, stops, and the next stop event hands it
    straight back. If anything the case is stronger than blocked's — `blocked`
    can be an accident of a dependency edge, `deferred` is always somebody's
    explicit call.

    MEASURED 2026-08-04 on the live aegis store: 41 deferred beads, 38 of them
    ASSIGNED, and `st anchor ellie` served her aegis-dg5 (deferred) ahead of
    eight workable items — because plate precedence is (hooked, in_progress,
    everything-else) and "everything else" silently included deferred.

    SAME SCOPE AS is_blocked, measured the same way rather than assumed: `bd
    ready` already excludes deferred (checked live 2026-08-04 — 394 ready, all
    394 `open`), so hauls / dispatchable / Rule Zero read through `bd ready` and
    were never leaking. `bd list` is what the plate readers use, and it DOES
    carry deferred. A filter on the ready-based paths would be a branch that
    cannot execute, so it is deliberately not there.

    NOT WIRED INTO DISPATCH, unlike `blocked` — and that asymmetry is the
    judgment, not an omission. dispatch.Blocked refuses because serving writes
    `status=in_progress` and would launder away a gate the dispatcher has no
    standing to lift: blocked means the item cannot be advanced by ANYONE, for a
    reason external to whoever is dispatching. Deferred means "not now", and a
    coordinator typing `st go <item> <agent>` IS the deliberate revision of that
    priority call, naming the item by hand. The plate exclusion is about
    AUTOMATIC service; an explicit dispatch is not automatic and cannot cycle
    anyone. Revisit only if deferral gains an external gate (aegis-8ly5a wants
    the blocker KIND recorded at defer time — if a `deferred` ever means "waiting
    on something outside us", it needs dispatch's refusal too).

    Shape-tolerant for the same reason as is_blocked: beads.plate holds a dict
    row, files.plate a WorkItem.
    """
    if isinstance(status, dict):
        # THE FIELD, NOT ONLY THE STATUS (aegis-vyc3aa). Everything this docstring
        # says about `status == "deferred"` was measured on the DOLT store, where
        # deferral WAS a status. The br store (clbx2 cutover, 2026-08-29) records
        # it as a `defer_until` TIMESTAMP and leaves `status` as `open` — so this
        # predicate went blind at the cutover while continuing to answer, and
        # both plate readers resumed serving deferred beads.
        #
        # MEASURED 2026-09-02: `br show aegis-f46wu` -> status 'open',
        # defer_until '2026-09-03T13:00:00Z'; `br ready --limit 0 | grep -c
        # f46wu` -> 0 (ready correctly excludes it), and `st anchor dearing`
        # served it anyway as "ON YOUR PLATE". A coordinator had deferred that
        # bead SPECIFICALLY so the queue would feed past it.
        #
        # The seam below did its job — one predicate, both backends — and that
        # is exactly why this is worth the comment: the composition was intact
        # and irrelevant, because the REPRESENTATION moved underneath it. A
        # migration kills readers, not writers; `br ready` (a writer-side query)
        # was updated and this reader was not.
        if _deferred_until_is_future(status.get("defer_until")):
            return True
        status = status.get("status")
    return (status or "").strip().lower() == "deferred"


def _deferred_until_is_future(value, now=None) -> bool:
    """Is `defer_until` a timestamp that has NOT yet arrived?

    UNPARSEABLE OR ABSENT IS **NOT** DEFERRED, deliberately. This predicate gates
    whether an agent may be handed work at all, so a value we cannot read must
    fail toward WORKABLE: the cost of misreading a stamp is one turn spent on a
    bead that was going to be workable in a few hours, and the cost of the other
    direction is an agent silently withheld from its own queue with no signal
    anywhere. A lapsed deferral is likewise workable — that is the whole point
    of a deadline.
    """
    if not value:
        return False
    from datetime import datetime, timezone
    try:
        text = str(value).strip().replace("Z", "+00:00")
        when = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when > (now or datetime.now(timezone.utc))


def drop_parked(rows, now=None) -> list:
    """The in_progress rows that are ACTIVE anchors: those not parked by a
    future `defer_until`.

    The plate reader already applies this rule through is_unworkable. The
    tend haul does not go through the plate. It reads `br list --status
    in_progress` directly, and the status alone does not say whether a bead is
    parked. A re-defer that writes defer_until and leaves the status in_progress
    (sattler's 09-25 bulk ruling did exactly that) therefore stayed in the
    active set. Tend re-served aegis-rgvout to wu inside its park (aegis-1d3fze).
    Measured 2026-09-30 05:50Z: 3 of 67 in_progress rows were parked, and all 3
    were in the haul's active set.

    The fix sits on the reader, not the defer verb, so it holds for every writer
    of defer_until. The fail-open rule of _deferred_until_is_future carries
    over: an absent, lapsed or unreadable stamp keeps the row active.
    """
    return [r for r in rows
            if not (isinstance(r, dict)
                    and _deferred_until_is_future(r.get("defer_until"), now))]


def is_unworkable(status) -> bool:
    """Is this status one that must never occupy a plate at all?

    THE ONE CALL BOTH PLATE READERS MAKE, and composing it here rather than
    chaining `not is_blocked(...) and not is_deferred(...)` at each reader is the
    whole point. Two predicates times two backends is four edit sites, so the
    next unworkable status gets added to three of them and the fourth is the
    leak — which is exactly the drift the two-implementation rule and
    test_plate_equivalence exist to catch, arrived at one status later. With this
    seam, a new status is ONE edit and both backends move together by
    construction.

    The named predicates stay public and unchanged: `is_blocked` has consumers
    that mean blocked SPECIFICALLY (notify's blocked-stale sweep, dispatch's
    refusal) and must not silently start meaning deferred too.
    """
    state = status.get("status") if isinstance(status, dict) else status
    return state in REVIEW_WAITS or is_blocked(status) or is_deferred(status)


def _body_of(title: str) -> str:
    t = (title or "").lstrip()
    for p in (PREFIX, _LEGACY_PREFIX):
        if t.startswith(p):
            return t[len(p):].strip()
    return t


class MessageTooLong(ValueError):
    """A durable message will not fit the tracker item it maps to. A REFUSAL the
    caller can act on (shorten it, or move the substance to a bead and send a
    pointer) — NOT a store-unreachable "could not tell", which is transient and
    invites a pointless retry. Raised BEFORE the store write, so nothing is half-
    persisted and nothing is silently truncated (aegis-csuo). The inbox is a thin
    pointer channel by design (see the module docstring), not a document store."""

    def __init__(self, message: str, *, budget: int | None = None,
                 unit: str = "chars"):
        super().__init__(message)
        # The UNIT the budget is expressed in. bd counts UTF-8 bytes while
        # saying "characters" (aegis-2bjel), so a caller doing arithmetic on
        # `budget` — cli subtracts its `[from <who>] ` signature — must subtract
        # in the same unit or reintroduce the very mismatch this carries.
        self.unit = unit
        # THE BUDGET, AS A NUMBER AND NOT ONLY AS PROSE. The cap is measured
        # against the text this layer is handed, which is not always the text the
        # human typed — cli attributes a `[from <who>] ` signature onto it first.
        # A caller that wants to say how much budget the SENDER actually has must
        # subtract its own overhead, and parsing that back out of the sentence
        # would be a second source for one number.
        self.budget = budget


class MarkReadIncomplete(RuntimeError):
    """Some pointers were marked, some could not be CONFIRMED (aegis-6sws17).

    A batch ack is N independent closes. One slow close used to raise straight
    out of the loop: the rest were never attempted, and the ones already closed
    were never returned, so `st inbox --read` could not print their bodies — the
    only copy the reader had a right to see (GitHub #14). Measured: 60 of 178
    pointers closed, zero bodies shown, one TimeoutExpired traceback.

    `failed` is NOT "still unread". A close that timed out may have landed, so
    each entry is unconfirmed; the caller must say so rather than promise a
    retry is safe. It carries the whole Message, not just the id: a close that
    timed out but LANDED leaves the unread set, so a re-run will never show its
    body, and this is the last chance to print it (sattler, #93 review)."""

    def __init__(self, marked: list, failed: list[tuple["Message", str]]):
        self.marked = marked
        self.failed = failed
        super().__init__(
            f"{len(failed)} pointer close(s) not confirmed after marking "
            f"{len(marked)}: " + ", ".join(m.id for m, _ in failed[:10]))


@runtime_checkable
class Inbox(Protocol):
    """Messages addressed to an agent. Three methods — see the module docstring
    for why the read and the mark are separate, and why there is no get(id)."""

    def deliver(self, to: str, body: str, frm: str | None = None) -> Message:
        """WRITE: durably record a message for `to`. It is on the store before it
        is read, so a recipient who is down still receives it."""
        ...

    def unread(self, me: str) -> list[Message]:
        """PURE READ: MY unread messages. Marks NOTHING. Counting is len() of
        this — a count must never consume what it counts."""
        ...

    def mark_read(self, me: str, ids: list[str] | None = None) -> list[Message]:
        """Mark my unread messages read (all of them, or just `ids`) and return
        what was marked. The explicit act; nothing else in the system calls it."""
        ...


class FilesInbox:
    """The zero-dependency floor, and the leak detector for TrackerInbox. One
    message is one json file under <root>/inbox/ — a directory no plate reader
    globs (items live under <root>/items/), so exclusion-from-plate is STRUCTURAL
    here, not a filter that could be forgotten. Same construction as FilesEvents,
    for the same reason."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def _next_id(self) -> str:
        if not self.root.is_dir():
            return "msg-1"
        n = 1 + max(
            (int(f.stem[4:]) for f in self.root.glob("msg-*.json") if f.stem[4:].isdigit()),
            default=0,
        )
        return f"msg-{n}"

    def _path(self, msg_id: str) -> Path:
        return self.root / f"{msg_id}.json"

    def _read(self, p: Path) -> Message:
        d = json.loads(p.read_text())
        return Message(id=p.stem, to=d["to"], body=d.get("body", ""),
                       frm=d.get("frm"), read=d.get("read", False))

    @contextmanager
    def _delivery_lock(self):
        # Allocation and publication are one local critical section. The old
        # max(id)+1 sequence let concurrent writers overwrite each other's mail.
        import fcntl
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / ".delivery.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

    def _publish(self, msg):
        import os
        import tempfile
        payload = {"to": msg.to, "frm": msg.frm, "body": msg.body, "read": msg.read}
        fd, name = tempfile.mkstemp(prefix=".delivery-", dir=self.root)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self._path(msg.id))
        finally:
            Path(name).unlink(missing_ok=True)

    def deliver(self, to: str, body: str, frm: str | None = None) -> Message:
        with self._delivery_lock():
            msg = Message(id=self._next_id(), to=to, body=body, frm=frm)
            self._publish(msg)
            return msg

    supports_keyed_delivery = True

    def deliver_once(self, to: str, body: str, key: str, frm: str | None = None) -> Message:
        validate_delivery_key(key)
        identity = json.dumps([frm, to, key], separators=(",", ":")).encode()
        msg_id = "msg-" + hashlib.sha256(identity).hexdigest()
        with self._delivery_lock():
            path = self._path(msg_id)
            if path.exists():
                msg = self._read(path)
                if (msg.to, msg.body, msg.frm) != (to, body, frm):
                    raise RuntimeError("delivery key binds a different receipt identity/content")
                return msg
            msg = Message(id=msg_id, to=to, body=body, frm=frm)
            self._publish(msg)
            return msg

    def unread(self, me: str) -> list[Message]:
        """PURE READ — no mkdir, no rewrite, nothing marked."""
        if not self.root.is_dir():
            return []
        return [m for p in sorted(self.root.glob("msg-*.json"))
                if (m := self._read(p)).to == me and not m.read]

    def get_message(self, me, receipt_id):
        if (not isinstance(receipt_id, str) or Path(receipt_id).name != receipt_id
                or receipt_id in ('', '.', '..')):
            raise ValueError('invalid receipt identity')
        path = self._path(receipt_id)
        message = self._read(path) if path.exists() else None
        if message is not None and message.to != me:
            raise ValueError('receipt belongs to another recipient')
        return message

    def find_delivery_receipt(self, me: str, marker: str, receipt_id: str) -> Message | None:
        """A known receipt stays a point read, including after acknowledgement."""
        if (not isinstance(receipt_id, str) or not receipt_id
                or Path(receipt_id).name != receipt_id or receipt_id in ('.', '..')):
            raise ValueError("invalid receipt identity")
        path = self._path(receipt_id)
        if not path.exists():
            return None
        message = self._read(path)
        if message.to != me or not message.body.startswith(marker + " "):
            raise RuntimeError("receipt recipient or marker differs")
        return message

    def find_delivery(self, me: str, marker: str) -> Message | None:
        """Find a bridge receipt, including acknowledged messages. Pure read."""
        matches = [m for p in self.root.glob("msg-*.json")
                   if (m := self._read(p)).to == me
                   and m.body.startswith(marker + " ")]
        if len(matches) > 1:
            raise RuntimeError("ambiguous durable delivery: multiple receipts")
        return matches[0] if matches else None

    def mark_read(self, me: str, ids: list[str] | None = None) -> list[Message]:
        if not self.root.is_dir():
            return []
        marked = []
        with self._delivery_lock():
            for msg in self.unread(me):
                if ids is not None and msg.id not in ids:
                    continue
                acknowledged = Message(id=msg.id, to=msg.to, body=msg.body,
                                       frm=msg.frm, read=True)
                self._publish(acknowledged)
                marked.append(acknowledged)
        return marked


class TrackerInbox:
    """The inbox mapped onto a ticket system — beads, or anything else behind the
    Tracker protocol. This is the "map it to beads or other ticket modules" half.

    THE MAPPING, said out loud because every one of these choices is load-bearing:
        a message      -> a tracker item titled `inbox: <body>`, assigned to the
                          recipient. The prefix is what keeps it OFF the plate.
        unread         -> the item is not closed
        mark_read      -> close the item. Reading a message is finishing it; there
                          is nothing else to do with one.
        frm            -> written as the item's description on the way in, and
                          NOT read back: a WorkItem carries id/title/status/
                          assignee and nothing else, so unread() cannot honestly
                          recover a sender. It reports None (= we do not know)
                          rather than a guess.

    LISTING is injected, not taken off the Tracker protocol. That protocol is
    three functions (get/update/create) and pinned by test_swap; "show me the
    items" is a QUERY, and queries are exactly what it excludes to keep the
    tracker from driving the harness (arnold's aegis-gqr8 ruling). The precedent
    is already here: the plate is a per-backend READER injected the same way
    (files.plate / beads.plate). So is this — files.items / beads.items.
    """

    def __init__(self, tracker, items: Callable[[], list[WorkItem]],
                 all_items: Callable[[], list[WorkItem]] | None = None,
                 items_for: Callable | None = None):
        self._tracker = tracker
        self._items = items
        self._all_items = all_items
        self._items_for = items_for

    def get_message(self, me, receipt_id):
        exact = getattr(self._tracker, 'inbox_receipts', None)
        if callable(exact):
            rows = exact(me, [receipt_id]).exact()
        else:
            item = self._tracker.get(receipt_id)
            rows = [item] if item is not None else []
        if not rows:
            return None
        if len(rows) != 1:
            raise ValueError('exact receipt ambiguous')
        item = rows[0]
        if (item.id != receipt_id or item.assignee != me or not is_message(item.title)
                or item.status not in ITEM_STATUSES):
            raise ValueError('receipt recipient, identity or status differs')
        return Message(item.id, me, _body_of(item.title), read=item.status == 'closed')

    def find_delivery_receipt(self, me: str, marker: str, receipt_id: str) -> Message | None:
        """No history enumeration or marker fallback after a known-ID refusal."""
        exact = getattr(self._tracker, "inbox_receipts", None)
        if callable(exact):
            items = exact(me, [receipt_id]).exact()
        else:
            item = self._tracker.get(receipt_id)
            items = [] if item is None else [item]
        if not items:
            return None
        if len(items) != 1:
            raise RuntimeError("exact receipt answer ambiguous")
        item = items[0]
        if (item.id != receipt_id or item.assignee not in (me, me.split('/')[-1])
                or item.status not in ITEM_STATUSES
                or not is_message(item.title) or not _body_of(item.title).startswith(marker + " ")):
            raise RuntimeError("receipt identity, recipient, status or marker differs")
        return Message(id=item.id, to=me, body=_body_of(item.title), read=item.status == 'closed')

    def find_delivery(self, me: str, marker: str) -> Message | None:
        """Receipt lookup needs CLOSED rows too; an unread-only query lies here."""
        if self._all_items is None and self._items_for is None:
            raise RuntimeError("durable receipt lookup requires an all-status reader")
        scoped = getattr(self._tracker, "inbox_delivery", None)
        source = (scoped(me, marker).exact() if callable(scoped) else
                  self._items_for(me, True).exact() if self._items_for else self._all_items())
        matches = [Message(id=it.id, to=me, body=_body_of(it.title),
                           read=it.status == "closed")
                   for it in source
                   if is_message(it.title) and it.assignee in (me, me.split("/")[-1])
                   and _body_of(it.title).startswith(marker + " ")]
        if len(matches) > 1:
            raise RuntimeError("ambiguous durable delivery: multiple receipts")
        return matches[0] if matches else None

    def deliver(self, to: str, body: str, frm: str | None = None,
                *, slug: str | None = None) -> Message:
        return self._deliver(to, body, frm, None, slug)

    @property
    def supports_keyed_delivery(self) -> bool:
        return callable(getattr(self._tracker, "create_inbox_message", None))

    def deliver_once(self, to: str, body: str, key: str, frm: str | None = None) -> Message:
        validate_delivery_key(key)
        return self._deliver(to, body, frm, key)

    def _deliver(self, to, body, frm, key, slug=None):
        title = f"{PREFIX} {body}"
        # If the concrete tracker declares a title cap, honour it HERE — a clean
        # refusal before the write beats bd rejecting the create with a validation
        # string the caller then misreads as a store outage (aegis-csuo). A tracker
        # with no cap (FilesTracker) skips this and carries any length.
        # MEASURE IN THE UNIT THE TRACKER ENFORCES (aegis-2bjel). bd's cap is 500
        # UTF-8 BYTES while its error message says "characters", and this check
        # used Python's `len`, which counts characters. Every non-ASCII character
        # — em dash, arrow, ✓, curly quote, all routine in crew prose — costs 2-3
        # bytes and was counted as 1, so a message that fit the advertised budget
        # sailed past this pre-flight and was rejected by bd instead. That path
        # surfaces as "could not tell: durable persist FAILED (RuntimeError...)",
        # i.e. a TRANSIENT store problem, for a permanent refusal the sender could
        # have fixed in seconds. The clean-refusal mechanism aegis-csuo added was
        # correct and simply could not see the case it most needed to catch.
        cap = getattr(self._tracker, "_TITLE_MAX", None)
        unit = getattr(self._tracker, "_TITLE_MAX_UNIT", "chars")
        measure = (lambda t: len(t.encode("utf-8"))) if unit == "bytes" else len
        if cap is not None and measure(title) > cap:
            budget = cap - measure(PREFIX) - 1
            typed_size = measure(body)
            # Say the unit, and say it AGAIN when the two disagree — a byte
            # budget quoted at someone counting characters is a number they
            # cannot reconcile against anything they typed, which is the defect
            # this whole check exists to avoid repeating one level down.
            note = ""
            if unit == "bytes" and typed_size != len(body):
                note = (f" NOTE: {len(body)} chars but {typed_size} BYTES "
                        f"(non-ASCII) — the cap counts bytes, so trimming to "
                        f"{budget} chars is not enough.")
            # SHORTENED (aegis-x6yoq). The operator: "can we shorten this ticket in file
            # warning text its hilariously long and fires all the time." It fires on
            # every over-cap durable send, and the sender already knows what an inbox
            # is — what they need is the number and the way out, not the design
            # rationale. That moved to `st ops help inbox`. The byte-vs-character NOTE
            # stays: it is the non-obvious half, and without it a sender trims to the
            # character count and is refused a second time.
            raise MessageTooLong(
                f"too long: {typed_size} {unit}, cap {budget}. Keep qualifiers and evidence "
                f"in the item; send the pointer: `st inbox {to} 'see <item-id>'` "
                f"(`st work item comment <id> --file` for the body). `st ops help inbox`."
                f"{note}",
                budget=budget,
                unit=unit,
            )
        fields = {"assignee": to, "labels": "inbox"}
        if slug is not None:
            fields["slug"] = slug
        if frm:
            fields["description"] = f"from {frm}"
        stable_create = getattr(self._tracker, "create_inbox_message", None)
        if callable(stable_create):
            item = stable_create(title, delivery_key=key or uuid.uuid4().hex, **fields)
        elif key is not None:
            raise RuntimeError("selected tracker lacks stable inbox delivery support")
        else:
            item = self._tracker.create(title, **fields)
        return Message(id=item.id, to=to, body=body, frm=frm,
                       read=item.status == "closed")

    def unread(self, me: str) -> list[Message]:
        """PURE READ. It lists and filters; it closes nothing."""
        return [
            Message(id=it.id, to=me, body=_body_of(it.title), frm=None)
            for it in (self._items_for(me, False).exact() if self._items_for else self._items())
            if is_message(it.title)
            and it.assignee in (me, me.split("/")[-1])
            and it.status != "closed"
        ]

    def unread_count(self, me: str) -> int:
        reader = getattr(self._tracker, "inbox_count", None)
        answer = reader(me) if callable(reader) else None
        return answer.exact() if answer is not None else len(self.unread(me))

    def unread_view(self, me: str, *, limit=100, oldest_first=False):
        reader = getattr(self._tracker, "inbox_page", None)
        answer = reader(me, limit=limit, oldest_first=oldest_first) if callable(reader) else None
        if answer is None:
            values = self.unread(me)
            return len(values), values
        total, items = answer.exact()
        return total, [Message(id=item.id, to=me, body=_body_of(item.title)) for item in items]

    def unread_selected(self, me: str, ids: list[str]) -> list[Message]:
        """Read named receipts without enumerating the recipient's queue.

        Omitted IDs remain visibly missing to the caller's whole-selection
        preflight. Transport failures propagate; they never trigger a listing.
        This is a read, and mark_read still checks each receipt before closing.
        """
        wanted = list(dict.fromkeys(ids))
        if not wanted:
            return []
        reader = getattr(self._tracker, "inbox_receipts", None)
        if callable(reader):
            # The metadata reader is already exact and graph-scoped. Hydrating
            # each selected item here would undo the bounded receipt read.
            items = reader(me, wanted).exact()
            by_id = {item.id: item for item in items}
            if len(by_id) != len(items) or not set(by_id).issubset(wanted):
                raise ValueError("selected receipt identities differ")
        else:
            by_id = {}
            for item_id in wanted:
                try:
                    by_id[item_id] = self._tracker.get(item_id)
                except LookupError:
                    continue
        messages = []
        for item_id in wanted:
            item = by_id.get(item_id)
            if item is None:
                continue
            if item.status not in ("open", "hooked", "in_progress", "blocked",
                                   "deferred", "closed", "tombstone"):
                raise ValueError("selected receipt status unreadable")
            if (item.id == item_id and is_message(item.title)
                    and item.assignee in (me, me.split("/")[-1])
                    and item.status not in ("closed", "tombstone")):
                messages.append(Message(id=item.id, to=me, body=_body_of(item.title)))
        return messages

    def mark_read(self, me: str, ids: list[str] | None = None) -> list[Message]:
        marked, failed = [], []
        if ids is None:
            messages = self.unread(me)
        else:
            # A verified live delivery already names its receipt. Resolve those
            # exact IDs instead of requiring a complete recipient enumeration;
            # a slow listing must not prevent acknowledgment of a known message.
            # Validate the whole selection before closing any of it.
            messages = []
            wanted = list(dict.fromkeys(ids))
            if not wanted:
                return []
            reader = getattr(self._tracker, "inbox_receipts", None)
            if callable(reader):
                items = reader(me, wanted).exact()
                if len(items) != len(wanted) or {it.id for it in items} != set(wanted):
                    raise RuntimeError("exact inbox receipt selection is incomplete")
                by_id = {it.id: it for it in items}
            else:
                by_id = {i: self._tracker.get(i) for i in wanted}
            for item_id in wanted:
                item = by_id[item_id]
                if (item.id != item_id or not is_message(item.title)
                        or item.assignee not in (me, me.split("/")[-1])):
                    raise RuntimeError(f"refused inbox acknowledgment of {item_id}: "
                                       "receipt identity, recipient or message marker differs")
                if item.status != "closed":
                    messages.append(Message(id=item.id, to=me,
                                            body=_body_of(item.title)))
        for msg in messages:
            try:
                self._tracker.update(msg.id, status="closed")
            except Exception as e:  # noqa: BLE001 -- one slow close must not abandon the batch
                failed.append((msg, f"{type(e).__name__}: {str(e)[:120]}"))
                continue
            marked.append(Message(id=msg.id, to=msg.to, body=msg.body,
                                  frm=msg.frm, read=True))
        if failed:
            raise MarkReadIncomplete(marked, failed)
        return marked


# sd msg inbox rejects larger requests even for an empty recipient.
NATIVE_INBOX_LIMIT = 50


class MessageGraphInbox:
    """`[inbox] store = "message-graph"`: NEW mail goes through
    `sd msg` into the per-week message windows, never into the board graph.

    Reading unions the legacy inbox seeds (still closed by mark_read, exactly as
    before) with window messages (marked read by an append-only `sd msg read`;
    nothing is closed or deleted). Set legacy_read=False after the seed cohort
    drains to remove aggregate legacy reads and fallback marker scans. Exact
    retained seed receipt lookups remain available. Message ids distinguish them: windows use
    `msg-…`, seeds use the board prefix. Rollback is the config flip back to
    "seed"; window messages stay readable with `sd msg list`.
    """

    def __init__(self, legacy: "TrackerInbox", tracker, *, legacy_read: bool = True):
        self.view_limit = NATIVE_INBOX_LIMIT if callable(getattr(tracker, "message_inbox", None)) else 100
        self._legacy_read = legacy_read
        self._legacy = legacy
        self._tracker = tracker
        self._inbox_rows: dict[str, Message] = {}  # rows seen with their window

    @staticmethod
    def _is_window(msg_id: str) -> bool:
        return msg_id.startswith("msg-")

    def _as_message(self, me: str, v: dict) -> Message:
        return Message(id=v["id"], to=v.get("to") or me, body=v.get("text", ""),
                       frm=v.get("from"), read=v.get("read_at") is not None,
                       window=v.get("window"))

    def _window_unread(self, me: str) -> list[Message]:
        name = me.split("/")[-1]
        # sd applies its message TTL (seeds [msg] ttl, default 7 days; aegis-9qx):
        # expired mail no longer counts as unread and only the live windows are
        # read. Older sd versions refuse --all-windows rather than hiding mail.
        return [self._as_message(name, v)
                for v in self._tracker.list_messages(name, unread=True, all_windows=True).exact()
                if v.get("to") in (me, name)]

    def deliver(self, to: str, body: str, frm: str | None = None,
                *, slug: str | None = None) -> Message:
        return self._send(to, body, frm, uuid.uuid4().hex)

    supports_keyed_delivery = True

    def deliver_once(self, to: str, body: str, key: str, frm: str | None = None) -> Message:
        validate_delivery_key(key)
        return self._send(to, body, frm, key)

    def _send(self, to, body, frm, key):
        from .inbox_snapshot import invalidate
        invalidate()
        v = self._tracker.send_message(to, body, key=key, frm=frm).exact()
        return Message(id=v["id"], to=to, body=body, frm=frm, read=v.get("read_at") is not None)

    def get_message(self, me, receipt_id):
        if not self._is_window(receipt_id):
            return self._legacy.get_message(me, receipt_id)
        row = self._tracker.get_message(receipt_id).exact()
        if row.get('id') != receipt_id or row.get('to') != me:
            raise ValueError('receipt recipient or identity differs')
        return self._as_message(me, row)

    def find_delivery(self, me: str, marker: str) -> Message | None:
        name = me.split("/")[-1]
        matches = [self._as_message(name, v)
                   for v in self._tracker.list_messages(name, unread=False, all_windows=True,
                                                        include_expired=True).exact()
                   if str(v.get("text", "")).startswith(marker + " ")]
        if len(matches) > 1:
            raise RuntimeError("ambiguous durable delivery: multiple receipts")
        if matches:
            return matches[0]
        return self._legacy.find_delivery(me, marker) if self._legacy_read else None

    def find_delivery_receipt(self, me: str, marker: str, receipt_id: str) -> Message | None:
        """Read an exact retained native receipt; never normalize a missing owner.

        Both read and unread messages count as delivery. Missing/malformed
        identity is UNKNOWN, not evidence that another send is safe.
        """
        if not self._is_window(receipt_id):
            return self._legacy.find_delivery_receipt(me, marker, receipt_id)
        name = me.split("/")[-1]
        point = getattr(self._tracker, "message_receipt", None)
        if callable(point):
            # A known ID is a point read. Listing every window timed out for
            # recipients with long histories (see SdTracker.message_receipt).
            value = point(receipt_id).exact()
            rows = [] if value is None else [value]
        else:
            # Delivery evidence never expires: an old receipt must still be found.
            rows = self._tracker.list_messages(name, unread=False, all_windows=True,
                                               include_expired=True).exact()
        if len(rows) >= 10000:
            raise RuntimeError("message receipt read budget reached")
        found = [v for v in rows if v.get("id") == receipt_id]
        if len(found) > 1:
            raise RuntimeError("ambiguous exact message receipt")
        if not found:
            return None
        value = found[0]
        if (value.get("to") not in (me, name) or not isinstance(value.get("text"), str)
                or not value["text"].startswith(marker + " ")):
            raise RuntimeError("exact message recipient/marker UNKNOWN")
        return self._as_message(name, value)

    def _unread_parts(self, me, *, include_legacy=True, counted=False):
        from dataclasses import asdict
        legacy_read = self._legacy_read and include_legacy
        counted_native = counted and callable(getattr(self._tracker, "message_inbox", None))
        def fetch():
            native = getattr(self._tracker, 'message_inbox', None)
            page = native(me.split('/')[-1]) if callable(native) else None
            if page is not None and (counted or not page['has_more']):
                window = [self._as_message(me.split('/')[-1], row) for row in page['messages']]
                total, more = page['total'], page['has_more']
            elif counted_native:
                # aegis-n1lu: a counted read (the status bar's --count, the
                # bounded list view) never falls back to the unbounded
                # `sd msg list --all-windows`. Without `sd msg inbox` (an older
                # sd) or after its 408, that listing outgrew quipu's 10 s query
                # timeout and timed out on every status refresh. UNKNOWN instead.
                raise RuntimeError('unread count UNKNOWN: bounded `sd msg inbox` is unavailable '
                                   'or timed out; the unbounded message listing is not used for counts')
            else:
                window = self._window_unread(me)
                total, more = len(window), False
            result = {'legacy': [asdict(m) for m in self._legacy.unread(me)]
                      if legacy_read else [], 'window': [asdict(m) for m in window]}
            if counted_native:
                result.update(total=total, has_more=more)
            return result
        reader = getattr(self._tracker, 'inbox_snapshot', None)
        # A bounded snapshot must never satisfy an exhaustive unread reader.
        if counted_native:
            reader = getattr(self._tracker, 'counted_inbox_snapshot', None)
        rows = reader(me, legacy_read, fetch) if callable(reader) else fetch()
        parts = ([Message(**row) for row in rows['legacy']],
                 [Message(**row) for row in rows['window']])
        self._inbox_rows.update((m.id, m) for m in parts[1] if m.window)
        return (*parts, rows.get('total', len(parts[1])), rows.get('has_more', False)) if counted else parts

    def unread(self, me: str) -> list[Message]:
        legacy, window = self._unread_parts(me)
        return legacy + window

    def supervision_unread(self, me: str) -> list[Message] | None:
        """Only a complete page proves a pointer absent or unique."""
        supports = getattr(self._tracker, "supports_message_inbox", None)
        if callable(supports) and not supports():
            return self.unread(me)
        legacy, window, _, more = self._unread_parts(me, counted=True)
        return None if more else legacy + window

    def unread_count(self, me: str) -> int:
        # Counting legacy mail must not hydrate its field-budgeted metadata.
        total = self._legacy.unread_count(me) if self._legacy_read else 0
        _, window, count, _ = self._unread_parts(me, include_legacy=False, counted=True)
        return total + count

    def unread_view(self, me: str, *, limit=100, oldest_first=False):
        limit = min(limit, self.view_limit)
        # Legacy metadata has a whole-queue field budget; a page must keep
        # using its counted bounded reader even when native rows are cached.
        total, legacy = (self._legacy.unread_view(
            me, limit=limit, oldest_first=oldest_first) if self._legacy_read else (0, []))
        # The view is the counted native page and nothing wider. Widening a
        # page that has_more to `sd msg list --all-windows` made every plain
        # `st inbox` cost the whole unread backlog (944 rows for one lead),
        # so the per-window read grew with the backlog the page bounds.
        _, window, count, _ = self._unread_parts(me, include_legacy=False, counted=True)
        if not oldest_first:
            window.reverse()
        merged = (legacy + window) if oldest_first else (window + legacy)
        return total + count, merged[:limit]

    def unread_selected(self, me: str, ids: list[str]) -> list[Message]:
        legacy_ids = [i for i in ids if not self._is_window(i)]
        wanted = {i for i in ids if self._is_window(i)}
        if legacy_ids and not self._legacy_read:
            raise RuntimeError("legacy inbox is drained; seed IDs cannot be selected")
        found = self._legacy.unread_selected(me, legacy_ids) if legacy_ids else []
        if wanted:
            found += self._window_selected(me, [i for i in dict.fromkeys(ids) if i in wanted])
        return found

    def _window_selected(self, me: str, wanted: list[str]) -> list[Message]:
        """Exact unread rows for named IDs; absent, read or foreign ones are omitted.

        `st inbox --read-id` listed every unread message to find a few named
        ones. Exact receipt reads cost per ID, not per backlog row.
        """
        name = me.split("/")[-1]
        reader = getattr(self._tracker, "get_message", None)
        if not callable(reader) or len(wanted) > self.EXACT_ACK_LIMIT:
            return [m for m in self._window_unread(me) if m.id in set(wanted)]
        found = []
        for i in wanted:
            try:
                row = reader(i).exact()
            except RuntimeError as error:
                raise RuntimeError(f"exact receipt {i} UNKNOWN ({error})") from error
            if (row.get("id") == i and row.get("to") in (me, name)
                    and row.get("read_at") is None):
                found.append(self._as_message(name, row))
        return found

    # A named acknowledgment (the live-delivery pointer close on every durable
    # send, --ack-id) used to list the recipient's unread AND full history over
    # every registered window: two `sd msg list --all-windows` calls, one query
    # per weekly window each (13 windows = 26 queries on 2026-11-18, growing a
    # window a week). An exact `sd msg show --all-windows` is 3 queries per id
    # (aegis-xdvg.4, measured on the served store). Past this many ids the two
    # listings are cheaper again, so the original path is kept for them.
    EXACT_ACK_LIMIT = 3

    def _window_to_mark(self, me: str, wanted: list[str]) -> list[Message]:
        """Window messages to mark read; already-read is a quiet no-op.

        A missing message, one addressed to someone else, or an unreadable
        receipt refuses the whole acknowledgment before anything is marked.
        """
        name = me.split("/")[-1]
        reader = getattr(self._tracker, "get_message", None)
        if not callable(reader) or len(wanted) > self.EXACT_ACK_LIMIT:
            mine = {m.id: m for m in self._window_unread(me)}
            read_ids = {v["id"] for v in self._tracker.list_messages(
                name, unread=False, all_windows=True, include_expired=True).exact()}
            window = []
            for i in wanted:
                if i in mine:
                    window.append(mine[i])
                elif i not in read_ids:
                    raise RuntimeError(f"refused inbox acknowledgment of {i}: "
                                       "no such message to this recipient")
            return window
        window = []
        for i in wanted:
            try:
                row = reader(i).exact()
            except RuntimeError as error:
                raise RuntimeError(f"refused inbox acknowledgment of {i}: "
                                   f"exact receipt UNKNOWN ({error})") from error
            if row.get("id") != i or row.get("to") not in (me, name):
                raise RuntimeError(f"refused inbox acknowledgment of {i}: "
                                   "no such message to this recipient")
            if row.get("read_at") is None:
                window.append(self._as_message(name, row))
        return window

    def _ack_rows(self, me: str, wanted: list[str], marked: list[Message]) -> list[Message]:
        """Add to `marked` the messages whose window an inbox row named.

        One `sd msg ack` each: the recipient and unread guards run inside that
        update, so the usual case needs no read. The first error stops the
        batch: against a store that is not answering, each further ID would
        wait out its own timeout.
        """
        name = me.split("/")[-1]
        for at, i in enumerate(wanted):
            row = self._inbox_rows[i]
            try:
                answer = self._tracker.ack_message(i, to=name, window=row.window)
                if answer is None:  # this sd has no `msg ack`; nothing was written
                    return marked + self._read_rows(self._window_to_mark(me, wanted[at:]))
                if answer:
                    marked.append(replace(row, read=True))
                # `marked: false` does not say why. One exact read separates
                # already read (quiet) from absent or foreign (refused).
                elif self._window_to_mark(me, [i]):
                    raise RuntimeError(f"inbox acknowledgment of {i} UNKNOWN: "
                                       "not marked, but its receipt is still unread")
            except Exception as error:
                if not marked:
                    raise
                # Bodies already consumed must still reach the reader.
                raise MarkReadIncomplete(marked, [
                    (row, f"{type(error).__name__}: {str(error)[:120]}"),
                    *((self._inbox_rows[j], "not attempted after the error above")
                      for j in wanted[at + 1:])]) from error
        return marked

    def _read_rows(self, window: list[Message]) -> list[Message]:
        if not window:
            return []
        self._tracker.read_messages([m.id for m in window], all_windows=True).exact()
        return [replace(m, read=True) for m in window]

    def mark_read(self, me: str, ids: list[str] | None = None) -> list[Message]:
        from .inbox_snapshot import invalidate
        invalidate()
        direct: list[str] = []
        if ids is None:
            window = self._window_unread(me)
            marked = self._legacy.mark_read(me, None) if self._legacy_read else []
        else:
            legacy_ids = [i for i in ids if not self._is_window(i)]
            if legacy_ids and not self._legacy_read:
                raise RuntimeError("legacy inbox is drained; seed IDs cannot be marked read")
            wanted = [i for i in dict.fromkeys(ids) if self._is_window(i)]
            if callable(getattr(self._tracker, "ack_message", None)):
                direct = [i for i in wanted if i in self._inbox_rows]
            # IDs that need a lookup go first: one refusal there still refuses
            # the whole selection before anything is marked.
            lookup = [i for i in wanted if i not in direct]
            window = self._window_to_mark(me, lookup) if lookup else []
            marked = self._legacy.mark_read(me, legacy_ids) if legacy_ids else []
        marked += self._read_rows(window)
        return self._ack_rows(me, direct, marked)


def validate_delivery_key(key):
    """An explicit caller operation identity, never a guessed retry of a write."""
    import re
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", key):
        raise ValueError("delivery key must be 1..128 ASCII letters/digits or _.:-")
