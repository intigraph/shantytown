"""How job launches end, counted where a dashboard and an alert can see it.

Launches once failed one after the other for ten minutes because the systemd
user manager answered seconds late. Each failure was in a job record, none was
counted, and nobody was told. Recording must never decide a launch: every
writer here swallows its own errors and says so on stderr.
"""
from __future__ import annotations

import fcntl
import json
import re
import sys
import time

#: A pane normally has its own scope within 20 ms. Beyond this the user manager
#: is late, which is worth counting even when the launch then succeeds.
SCOPE_LATE_S = 1.0
SCOPE_OUTCOMES = ("in_time", "late", "timeout")
REASONS = ("pane_scope", "source_unavailable", "startup_unverified", "other")


def _path(root):
    from .ephemeral import ledger_dir
    return ledger_dir(root) / "launch-health.json"


def _update(root, change):
    from .files import write_json_atomic
    try:
        path = _path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Its own lock: launches overlap, and some callers hold the ledger lock.
        with open(path.with_suffix(".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(path.read_text()) if path.exists() else {}
            change(state)
            write_json_atomic(path, state)
    except (OSError, ValueError, TypeError, AttributeError) as error:
        print(f"  launch health not recorded ({type(error).__name__})", file=sys.stderr)


def scope_wait(root, seconds, settled):
    """Count one wait for a new pane's own scope."""
    outcome = "timeout" if not settled else "late" if seconds > SCOPE_LATE_S else "in_time"

    def change(state):
        waits = state.setdefault("scope_waits", {})
        waits[outcome] = waits.get(outcome, 0) + 1
    _update(root, change)


def reason_of(a):
    """The failure class of a finished launch, or None when it only has to wait.

    A full host and a busy admission lock are queueing, not failing. They
    neither extend a row of failures nor end one."""
    if getattr(a, "_capacity_wait", None) is not None or getattr(a, "_admission_busy", False):
        return None
    for flag, reason in (("_pane_scope_unsettled", "pane_scope"),
                         ("_source_unavailable", "source_unavailable"),
                         ("_startup_unverified", "startup_unverified")):
        if getattr(a, flag, False):
            return reason
    return "other"


def _same_cause(why):
    """A cause without the names and numbers that differ between two launches."""
    return re.sub(r"\S*\d\S*", "#", why or "")[:300]


def launch_ended(root, a, now=None):
    """Extend or end the row of launches that failed for one reason."""
    if getattr(a, "_startup_delivered", False):
        _update(root, lambda state: state.pop("row", None))
        return
    reason = reason_of(a)
    if reason is None:
        return
    # "other" holds unrelated causes, so three of them are a row only when the
    # text agrees too. The named classes are one cause each by construction.
    cause = _same_cause(getattr(a, "_startup_failure", "")) if reason == "other" else reason

    def change(state):
        totals = state.setdefault("failures", {})
        totals[reason] = totals.get(reason, 0) + 1
        row = state.get("row") or {}
        same = row.get("reason") == reason and row.get("cause") == cause
        state["row"] = dict(reason=reason, cause=cause, at=time.time() if now is None else now,
                            count=row.get("count", 0) + 1 if same else 1)
    _update(root, change)


def metrics(root):
    try:
        path = _path(root)
        if not path.exists():
            return ""
        state = json.loads(path.read_text())
        waits, failures, row = (state.get(k) or {} for k in ("scope_waits", "failures", "row"))
        lines = ["# TYPE st_launch_scope_wait_total counter"]
        lines += [f'st_launch_scope_wait_total{{outcome="{o}"}} {int(waits.get(o, 0))}'
                  for o in SCOPE_OUTCOMES]
        lines.append("# TYPE st_launch_failures_total counter")
        lines += [f'st_launch_failures_total{{reason="{r}"}} {int(failures.get(r, 0))}'
                  for r in REASONS]
        # Every reason is exported, zero included, so an ended row resolves its
        # alert instead of leaving the last value to go stale.
        lines.append("# TYPE st_launch_failures_in_row gauge")
        lines += [f'st_launch_failures_in_row{{reason="{r}"}} '
                  f'{int(row.get("count", 0)) if row.get("reason") == r else 0}' for r in REASONS]
    except (OSError, ValueError, TypeError, AttributeError):
        return "# launch health UNKNOWN\n"
    return "\n".join(lines) + "\n"
