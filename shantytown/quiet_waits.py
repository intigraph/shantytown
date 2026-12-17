"""Keep recorded CI/install waits quiet without changing their state."""
from datetime import datetime, timezone

from .deferrals import evaluate, parse_conditions, parse_stamp
from .deferral_notes import MARKER_PREFIX
from .resume_kinds import validate


def ready(rows, *, root=None, now=None, log=lambda text: None):
    now = now or datetime.now(timezone.utc)
    candidates = []
    waiting = {}
    events = {}
    observed = None
    for row in rows:
        # Only absent/null notes mean "no wait"; [] or {} are unreadable, not empty.
        notes = row.get("notes"); notes = "" if notes is None else notes
        if not isinstance(notes, str):
            waiting[row["id"]] = "notes UNKNOWN"
            continue
        conditions = parse_conditions(notes)
        if (len(conditions) != 1
                or len(MARKER_PREFIX.findall(notes)) != 1
                or (conditions[0].kind != "ci-terminal" and
                    (conditions[0].kind != "installed" or row.get("status") != "in_progress"))):
            continue
        try:
            validate(conditions[0].kind, conditions[0].arg)
        except ValueError:
            continue  # malformed declarations need an owner's correction
        kind = conditions[0].kind
        if kind == "ci-terminal" and row.get("defer_until") is not None:
            expiry = parse_stamp(row["defer_until"])
            if expiry is None:
                waiting[row["id"]] = "CI wake expiry UNKNOWN"
                continue
            if expiry <= now:
                continue
        if kind == "ci-terminal" and root is not None:
            if observed is None:
                from .pr_events import recent_ci_events
                try:
                    observed = recent_ci_events(root)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    observed = False
            if observed is False:
                waiting[row["id"]] = "CI event ledger UNKNOWN"
                continue
            when = observed.get((row["id"], conditions[0].arg))
            # A same-second rerun can tie the old result, so let the forge decide ties.
            updated = parse_stamp(row.get("updated_at"))
            if updated and when and updated < when <= now:
                continue
        # The event reader expects deferred rows. Never change tracker state.
        candidates.append(dict(row, status="deferred", defer_until=None))
        events[row["id"]] = kind
    if candidates:
        try:
            findings = evaluate(candidates, now, root=root)
            # evaluate omits genuinely pending events and returns read errors.
            results = {f.bead: f for f in findings}
            for identifier, kind in events.items():
                result = results.get(identifier)
                if result and (result.read_error or result.untestable):
                    waiting[identifier] = f"{kind} event UNKNOWN"
                elif not result or result.met is not True:
                    waiting[identifier] = f"{kind} event pending"
        except Exception as exc:
            for identifier, kind in events.items():
                waiting[identifier] = f"{kind} event UNKNOWN ({type(exc).__name__})"
    for identifier, reason in waiting.items():
        log(f"quiet-wait {identifier}: {reason}")
    return [row for row in rows if row.get("id") not in waiting]
