"""End an elapsed task timer only at explicit queue or launch admission."""
import re
from datetime import datetime, timezone

from . import seeds_gates
from .ask_visibility import is_ask, label_names
from .deferral_notes import MARKER_PREFIX, parse_provenance
from .deferrals import _CONDITION, parse_condition
from .ephemeral import Passing, Refused
from .protocols import BLOCKER_KIND_LABELS
from .queue_priority import hold_label
from .unblocked_events import HOLDING_LABEL, TOPIC_LABELS
from .work_item import exact, refuse_open_admission, show_with_comments

HAUL = "a haul is not reopened by its date; set the haul to open first"


def _instant(value):
    try:
        stamp = datetime.fromisoformat(value)
        # The tracker releases a date at the first UTC instant of that day.
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return stamp.replace(tzinfo=timezone.utc)
        if stamp.tzinfo is None:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError(f"unreadable time {value!r}, timezone required") from None
    return stamp


def _elapsed(value, now):
    if _instant(value) > now:
        raise ValueError(f"waiting until {value}")


def _clear(item, raw, tracker, now):
    blockers = getattr(item, "open_blockers", ()) or raw.get("open_blockers") or raw.get("blocked_by")
    if blockers or raw.get("blocked_count"):
        raise ValueError(f"open dependency {blockers or raw['blocked_count']}")
    if getattr(item, "unreadable_deps", 0) or raw.get("unreadable_deps"):
        raise ValueError("dependencies unknown")
    gates, active = seeds_gates.classify(raw)
    external = raw.get("external_blockers", {})
    if gates == seeds_gates.UNKNOWN or external.get("status", "exact") != "exact":
        raise ValueError("holds unknown")
    if active or external.get("blockers"):
        raise ValueError("active gate or external blocker")
    kind = getattr(item, "blocker_kind", None) or raw.get("blocker_kind")
    parked = BLOCKER_KIND_LABELS["parked"]
    if (kind and kind != parked) or is_ask(item) or getattr(item, "lane", None) == "icebox" or raw.get("hold"):
        raise ValueError(f"hold {kind or 'on item'}")
    labels = label_names(getattr(item, "labels", ()))
    for label in sorted(labels - {parked}):
        name = label.casefold()
        if (hold_label((label,)) or name == "do-not-merge"
                or (HOLDING_LABEL.match(name) and name not in TOPIC_LABELS)):
            raise ValueError(f"hold {label}")
    refuse_open_admission(item)

    # The defer writer appends a date marker to the reason. A backstop
    # timestamp cannot stand in for a separate event or an unreadable marker.
    notes = getattr(item, "notes", None) or ""
    markers = MARKER_PREFIX.findall(notes)
    condition = parse_condition(notes)
    # Only the defer writer's timed park owns this label. A standalone
    # deliberate park remains a hold even if an old deadline is present.
    timed_park = kind == parked or parked in labels
    if timed_park:
        setter = parse_provenance(notes.strip().splitlines()[-1]) if notes.strip() else None
        if (not setter or not condition or condition.kind != "date"
                or not (_instant(setter["until"]) == _instant(item.defer_until)
                        == _instant(condition.arg))):
            raise ValueError(f"hold {parked}")
    if not markers:
        return {}
    if (len(markers) != 1 or not condition
            or not any(_CONDITION.fullmatch(line.strip()) for line in notes.splitlines())):
        raise ValueError("ambiguous resume condition")
    if condition.kind == "date":
        _elapsed(condition.arg, now)
    elif condition.kind != "closed" or exact(tracker, condition.arg).status != "closed":
        raise ValueError(f"resume condition unconfirmed: {condition.render()}")
    return {"remove_labels": [parked]} if timed_park else {}


def _ended(item, raw, tracker):
    """The fields that reopening changes besides status and date. ValueError says what holds."""
    until = getattr(item, "defer_until", None)
    if not until:
        raise ValueError("no time given")
    now = datetime.now(timezone.utc)
    _elapsed(until, now)
    if raw is None:
        if callable(getattr(tracker, "show_with_comments", None)):
            # A plain read came back instead. It cannot show a gate.
            raise ValueError("holds unknown")
        raw = {}
    return _clear(item, raw, tracker, now)


def holding(item, tracker):
    """What still holds a deferred item for a queued job, or "". Reads only.

    The drain passed over every deferred item, so a queued job waited past the
    end of the deferral until the queue age limit dropped it."""
    if getattr(item, "issue_type", None) == "haul":
        return HAUL
    try:
        raw = None
        if getattr(item, "defer_until", None):
            _elapsed(item.defer_until, datetime.now(timezone.utc))
            if callable(getattr(tracker, "show_with_comments", None)):
                item, raw = show_with_comments(tracker, item.id)
        _ended(item, raw, tracker)
    except Exception as error:  # noqa: BLE001 -- an unread hold keeps the ticket waiting
        return str(error) or type(error).__name__
    return ""


def refuse_haul(item, *, queued):
    """Nothing reopens a haul, so it started with no reopening and no note of its deferral."""
    until = getattr(item, "defer_until", None) or "(no time)"
    raise (Passing if queued else Refused)(f"{item.id} deferred until {until}: {HAUL}")


def release(item, raw, tracker, *, dry_run, read_only, queued=False):
    """Return the launch note. The caller refreshes its cached snapshot after a write.

    A read-only job starts beside the ended deferral and leaves the item alone. Refusing
    it for the write it may not make kept its ticket from ever starting."""
    until = getattr(item, "defer_until", None)
    prefix = f"{item.id} deferred until {until or '(no time)'}"
    try:
        fields = _ended(item, raw, tracker)
        if not read_only:
            revision = getattr(item, "revision", None)
            if type(revision) is not int or revision < 1:
                raise ValueError("revision unknown")
            if not dry_run:
                tracker.update(item.id, status="open", defer_until="", if_revision=revision, **fields)
    except Exception as error:
        # A timeout may have committed. Never retry against a newer revision. A queued
        # ticket keeps its place: its next check reads the item afresh.
        raise (Passing if queued else Refused)(f"{prefix}: {error}") from error
    return f"deferral ended at {until}"
