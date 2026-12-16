"""Fleet halt: stop feeding, waking and nagging the crew until a lift condition.

WHY THIS EXISTS (the operator, 2026-12-14). With the crew stopped by hand, the
system kept spending tokens on its own supervision: every Stop hook re-woke the
administrator with "assign work" and stale-item notices, `st fleet tend` sent
ranking and refill digests, and the automatic feed dispatched an item to a lead
the operator had just halted. Busy waiting is exactly the spend a halt exists to
prevent, so a halt silences those paths instead of asking each one to behave.

A halt is a single record at `<root>/halt.json`. It is entered by hand
(`st fleet halt --set`) or automatically when governor usage reaches
`[halt] at`. It lifts on whichever comes first:

- `until` passes (a set resume time);
- usage falls below `resume_below` (the token window replenished);
- `st fleet halt --clear`.

Lifting never restarts stopped crew: that stays an operator action.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import time

from .files import write_json_atomic

SCHEMA = "st.halt/1"


@dataclass(frozen=True)
class Policy:
    """[halt]. `at` absent means no automatic halt (a manual one still works)."""
    at: float | None = None
    resume_below: float | None = None

    @property
    def auto(self) -> bool:
        return self.at is not None


def parse(tbl: dict) -> Policy:
    unknown = set(tbl) - {"at", "resume_below"}
    if unknown:
        raise ValueError(f"[halt] unknown key(s) {sorted(unknown)}; expected at, resume_below")
    at = _pct(tbl.get("at"), "at")
    below = _pct(tbl.get("resume_below"), "resume_below")
    if at is not None and below is None:
        # A halt with no replenish condition would hold until a human clears it,
        # which is the stuck state this feature exists to remove.
        below = max(at - 10.0, 0.0)
    if at is not None and below is not None and below >= at:
        raise ValueError("[halt] resume_below must be below at, or the halt flaps every pass")
    if at is None and below is not None:
        raise ValueError("[halt] resume_below requires at")
    return Policy(at=at, resume_below=below)


def _pct(value, key):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 100:
        raise ValueError(f"[halt] {key} must be a percentage in (0, 100]")
    return float(value)


def path(root) -> Path:
    return Path(root) / "halt.json"


def parse_until(text: str) -> float:
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("--until requires an ISO-8601 time with a timezone") from exc
    if stamp.tzinfo is None:
        raise ValueError("--until requires a timezone (e.g. 2026-12-15T06:00:00Z)")
    return stamp.timestamp()


def read(root) -> dict | None:
    """The raw record, or None. An unreadable record is treated as a halt:
    a corrupt file must not silently resume a fleet the operator stopped."""
    p = path(root)
    try:
        raw = json.loads(p.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"schema": SCHEMA, "reason": f"{p} is unreadable; treating as halted",
                "by": "unknown", "at": 0, "auto": False}
    return raw if isinstance(raw, dict) else None


def active(root, *, now: float | None = None) -> dict | None:
    """The halt in force, or None. A passed `until` is not in force even before
    a tend pass deletes the record, so hooks never wait on the supervisor."""
    rec = read(root)
    if rec is None:
        return None
    now = time.time() if now is None else now
    until = rec.get("until")
    if isinstance(until, (int, float)) and now >= until:
        return None
    return rec


def set_halt(root, *, by: str, reason: str, until: float | None = None,
             resume_below: float | None = None, auto: bool = False,
             now: float | None = None) -> dict:
    now = time.time() if now is None else now
    if not reason or not reason.strip():
        raise ValueError("a halt needs a reason")
    if until is not None and until <= now:
        raise ValueError("--until must be in the future")
    rec = {"schema": SCHEMA, "by": by, "at": now, "reason": reason.strip(),
           "until": until, "resume_below": resume_below, "auto": auto}
    write_json_atomic(path(root), rec)
    return rec


def clear(root) -> bool:
    try:
        path(root).unlink()
        return True
    except FileNotFoundError:
        return False


def usage_pct(verdicts) -> float | None:
    """The highest readable window across every governor; None when blind.
    The tightest budget decides, matching the governor's own union rule."""
    seen = [float(p) for v in (verdicts or {}).values()
            for p in (getattr(v, "by_window", None) or {}).values()
            if isinstance(p, (int, float))]
    return max(seen) if seen else None


def evaluate(root, policy: Policy, verdicts, *, now: float | None = None,
             persist: bool = True) -> tuple[dict | None, str]:
    """One tend-pass decision. Returns (halt in force or None, change line).

    A blind governor (no readable window) changes nothing in either direction:
    entering on no evidence would halt the fleet on a dead exporter, and lifting
    on no evidence would resume it the same way.
    """
    now = time.time() if now is None else now
    pct = usage_pct(verdicts)
    rec = read(root)
    if rec is not None:
        until = rec.get("until")
        if isinstance(until, (int, float)) and now >= until:
            if persist:
                clear(root)
            return None, f"halt lifted: resume time {_fmt(until)} reached"
        below = rec.get("resume_below")
        if isinstance(below, (int, float)) and pct is not None and pct < below:
            if persist:
                clear(root)
            return None, f"halt lifted: usage {pct:.0f}% is below {below:.0f}% (replenished)"
        return rec, ""
    if policy.auto and pct is not None and pct >= policy.at:
        reason = f"usage {pct:.0f}% reached the halt threshold {policy.at:.0f}%"
        if not persist:
            return {"reason": reason, "auto": True, "resume_below": policy.resume_below}, \
                "halt would enter (dry run): " + reason
        rec = set_halt(root, by="governor", reason=reason, auto=True,
                       resume_below=policy.resume_below, now=now)
        return rec, "halt entered: " + reason
    return None, ""


def _fmt(epoch) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def render(rec: dict | None) -> str:
    if rec is None:
        return "fleet halt: off"
    lifts = []
    if isinstance(rec.get("until"), (int, float)):
        lifts.append(f"at {_fmt(rec['until'])}")
    if isinstance(rec.get("resume_below"), (int, float)):
        lifts.append(f"when usage < {rec['resume_below']:.0f}%")
    lifts.append("on `st fleet halt --clear`")
    since = _fmt(rec["at"]) if isinstance(rec.get("at"), (int, float)) and rec["at"] else "?"
    return (f"FLEET HALTED since {since} by {rec.get('by', '?')}: {rec.get('reason', '')}. "
            f"No feeds, no stop-hook wakes, no ephemeral launches. Lifts "
            + ", ".join(lifts) + ".")
