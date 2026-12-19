"""Seeds gates as blockers: an ACTIVE gate holds a blocked item.

`sd show --json` carries a `gates` object with a `status` (exact | unknown)
and a `gates` array; each gate has who, reason, recheck_at and a computed
`state` (active | lapsed). The blocked-item alarms and `st work item show`
used to look only at `blocks` dependencies, so four items held by active
gates were paged as "no open blocker" every day until their recheck date.
"""

ABSENT = "absent"     # this backend's row has no gate model at all (br, files)
EXACT = "exact"
UNKNOWN = "unknown"


def classify(row):
    """(status, active gates) from one show row (or alarm detail dict).

    A lapsed gate stays visible but no longer holds, so it is dropped here.
    Any gate whose state is neither active nor lapsed makes the whole set
    UNKNOWN: an exact ledger can still report an indeterminate state without
    a live clock, and guessing "lapsed" is the false-clear direction.
    """
    if not isinstance(row, dict):
        return UNKNOWN, []
    if "gates" not in row:
        return ABSENT, []
    ledger = row["gates"]
    if (not isinstance(ledger, dict) or ledger.get("status") != EXACT
            or not isinstance(ledger.get("gates"), list)):
        return UNKNOWN, []
    active = []
    for gate in ledger["gates"]:
        state = gate.get("state") if isinstance(gate, dict) else None
        if state == "active":
            active.append(gate)
        elif state != "lapsed":
            return UNKNOWN, []
    return EXACT, active


def describe(gate):
    """One line naming who holds the gate, why, and when it is rechecked."""
    who = str(gate.get("who") or "?")
    reason = " ".join(str(gate.get("reason") or "").split())[:120]
    return f"gate {who} until {gate.get('recheck_at') or '?'}: {reason}"
