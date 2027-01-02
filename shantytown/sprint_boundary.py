"""The sprint boundary: one lane report per lead and one compile item.

A sprint ends when the configured usage window (``[dream.sprint]``, default codex
``seven_day`` at 60%) is crossed upward, or when that window resets without having
been crossed. Each sprint is keyed by ``(window, reset epoch)`` and produces at
most one event, so staying above the line or re-reading the same reset does
nothing.

On the event, st creates one "lane report" dream item per lead, with a factual
digest read from the tracker and the local job ledger, and one compile item for
the administrator that lists them. The administrator writes the report to Quipu
through the governed graph-extract path. st itself writes no shapes and no Quipu
facts.

In legacy mode the observation runs at an existing stop boundary
(``stop_event``), and only a reading that was actually seen can move the state:
an unreadable signal, a missing reset time or a first observation produce
nothing. A pending receipt survives an uncertain tracker write and blocks every
later event until an operator establishes what was created and clears it.
Weekly mode uses the fleet tend sweep in weekly_retro instead.
"""
from __future__ import annotations

import fcntl
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from . import dream

STATE_FILE = "dream-sprint.json"
REPORT_LABEL = "sprint-report"
COMPILE_LABEL = "sprint-compile"
# Reset timestamps published by the usage probe drift by seconds between reads.
# Anything closer than this to the recorded reset is the same sprint.
RESET_JITTER_S = 3600
DIGEST_CAP = 50
# The compiler may work without a checkout of this repository, so the item carries
# the template itself. docs/dream.md shows the same text and a test compares them.
PR_FEEDBACK_TEMPLATE = """\
## PR feedback review
Sprint: START to END. Previous report: LINK or none found.
Evidence: SOURCE, HOST, read / partial / unknown (one entry per source).

### Coverage
| Repository | Forge | Lane | Coverage | PRs reviewed | PRs challenged | Heads challenged | Duplicate receipts |
|---|---|---|---|---|---|---|---|

### Comments
| Repository | Forge | Required hold notes | Review chatter |
|---|---|---|---|

### Recurring findings
| Rank | Finding class | Distinct PRs | Repositories | Example links | Earliest prevention step | Regression evidence | Owner | Work item (existing or new) |
|---|---|---|---|---|---|---|---|---|

### Previous sprint actions
| Work item | Owner | State | Finding class: PRs before, PRs now | Merges | Escaped regressions |
|---|---|---|---|---|---|
"""
PR_FEEDBACK_RULES = """\
Review the PR reviews from this sprint and include the completed template below in the report.
- Give every managed repository a coverage row, in every lane and on every forge, including
  repositories with no PRs. Coverage is `read`, `partial`, `unknown` or `no PRs`. Use `no PRs`
  only when a complete read found none. Write `unknown` for a count you could not read, never 0.
- Count each PR once and each challenged head once, however many reviews it received. A head is
  challenged when a review requests changes on it. Repeated verdicts or comments for the same
  head are duplicate receipts.
- Count notes that policy requires to place or release a hold apart from other review chatter.
- A finding class recurs when it appears on two or more distinct PRs. For each one, link examples
  and name the earliest step that could have prevented it, such as the brief, a local check, a
  test or CI. Cite regression evidence or write `unknown`. Name one owner and link a ranked work
  item, reusing an existing one before creating another.
- Compare the previous sprint's actions with this sprint's evidence: whether each was completed,
  whether its finding class came back, and which merges led to escaped regressions.
- Where available, run `python -m shantytown.review_outcomes SNAPSHOT` on a local copy of the
  state root. Its rows are anonymous and cover the whole snapshot, so they cannot supply
  repository coverage or sprint counts. Its `null` means unknown, and `post_merge_ci_red` is a
  signal, not proof of cause.
- Use records that already exist. Do not add polling, PR comments, gates or automatic writes.
  Paraphrase findings and link to them. Do not copy raw private text."""


def _key(window: str, reset: float) -> str:
    return f"{window}:{int(reset)}"


def _day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%MZ")


def observe(state: dict, pct, reset_at, policy) -> "tuple[dict | None, dict]":
    """Pure transition: (event or None, next state). Never raises on bad input.

    The state records the sprint's reset epoch and the last percentage SEEN. An
    event is returned only for a sprint not already in ``emitted``; the caller
    marks it emitted after observing the tracker writes.
    """
    state = dict(state or {})
    if not isinstance(pct, (int, float)) or isinstance(pct, bool) or not isinstance(
            reset_at, (int, float)) or isinstance(reset_at, bool):
        return None, state  # UNKNOWN: nothing seen, nothing moves
    if state.get("window") not in (None, policy.window):
        state = {"emitted": state.get("emitted", [])}  # a reconfigured window starts fresh
    emitted = list(state.get("emitted", []))
    previous = state.get("reset")
    last = state.get("pct")
    event = None
    if not isinstance(previous, (int, float)):
        previous = reset_at  # first observation: a baseline, never an event
    elif reset_at - previous > RESET_JITTER_S:
        ended = _key(policy.window, previous)
        if ended not in emitted:
            event = {"kind": "reset", "window": policy.window, "key": ended,
                     "end": float(previous), "pct": last}
        previous = reset_at
    elif (isinstance(last, (int, float)) and last < policy.pct <= pct
          and _key(policy.window, previous) not in emitted):
        event = {"kind": "crossing", "window": policy.window,
                 "key": _key(policy.window, previous), "end": float(previous), "pct": pct}
    state.update({"window": policy.window, "reset": float(previous), "pct": float(pct),
                  "emitted": emitted})
    return event, state


def lanes(reg, policy, *, stopped=()) -> "tuple[list[str], str]":
    return _participants(reg.all().exact(), policy, stopped)


def _participants(roster, policy, stopped):
    cards = {c.name: c for c in roster if c.name not in stopped}
    leads = (list(dict.fromkeys(name for name in policy.lanes if name not in stopped))
             if policy.lanes else sorted(name for name, c in cards.items() if c.role == "lead"))
    admin = policy.administrator or next(
        (c.name for c in sorted(cards.values(), key=lambda c: c.name) if c.role == "administrator"), "")
    if not admin:
        raise ValueError("sprint administrator UNKNOWN: no administrator card and none configured")
    if policy.weekly:
        if admin not in cards:
            raise ValueError(f"weekly retro owner {admin} missing or stopped")
        if any(name not in cards or cards[name].role != "lead" for name in leads):
            raise ValueError("weekly retro lane missing or not a lead")
    if not leads and not (policy.weekly and policy.drain_pct):
        raise ValueError("sprint lanes UNKNOWN: no lead cards and none configured")
    return leads, admin


def tracker_digest(tracker, lead: str, since: float) -> str:
    """Closed and in-progress items for one lead, bounded. Failure is stated."""
    lines = []
    for status in ("closed", "in_progress"):
        try:
            result = tracker._bd("list", "--status", status, "--assignee", lead,
                                 "--limit", str(DIGEST_CAP), "--json")
            if result.returncode != 0:
                raise RuntimeError((result.stderr or "").strip()[:120])
            body = json.loads(result.stdout or "{}")
            rows = body.get("issues", []) if isinstance(body, dict) else body
            more = isinstance(body, dict) and bool(body.get("has_more"))
        except Exception as error:
            lines.append(f"- {status}: UNKNOWN ({type(error).__name__}: {error})")
            continue
        if status == "closed":
            rows = [r for r in rows if _epoch(r.get("closed_at")) is not None
                    and _epoch(r.get("closed_at")) >= since]
        ids = ", ".join(f"{r.get('id')} ({str(r.get('title', ''))[:60]})" for r in rows[:20])
        bound = f"; first {DIGEST_CAP} read, more exist" if more else ""
        lines.append(f"- {status}: {len(rows)}{bound}" + (f": {ids}" if ids else ""))
    return "\n".join(lines)


def ledger_digest(root, lead: str, since: float, until: float) -> str:
    """Ephemeral jobs this lead requested in the sprint, by outcome."""
    try:
        from . import ephemeral
        records = ephemeral.records(root, include_archive=True, where=lambda row: isinstance(
            row.get("ended_at"), (int, float)) and since <= row["ended_at"] <= until)
    except Exception as error:
        return f"- jobs: UNKNOWN ({type(error).__name__})"
    outcomes: dict[str, list[str]] = {}
    for rec in records:
        ended = rec.get("ended_at")
        if (rec.get("requester") or rec.get("by")) != lead or not isinstance(
                ended, (int, float)) or not since <= ended <= until:
            continue
        result = rec.get("result") if isinstance(rec.get("result"), dict) else {}
        verdict = str(result.get("verdict") or rec.get("state") or "unknown")
        outcomes.setdefault(verdict, []).append(str(rec.get("item") or rec.get("id")))
    if not outcomes:
        return "- jobs: none recorded for this lead"
    return "\n".join(f"- jobs {verdict}: {len(items)}: {', '.join(items[:15])}"
                     for verdict, items in sorted(outcomes.items()))


def _epoch(value) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def produce(root, cfg, reg, tracker, event, *, digest=None, now=None, participants=None) -> dict:
    """Create the lane reports and the compile item for one event, or nothing.

    Returns ``{"lanes": {lead: id}, "compile": id}``. Raises on an uncertain or
    wrong-owner write; the pending receipt then blocks every later event.
    """
    from .plate_capacity import owner_name
    policy = cfg.dream.sprint
    now = time.time() if now is None else now
    if participants is None:
        from .stopped import FilesStops
        stopped = FilesStops(Path(root) / "stopped").all().exact()
        participants = lanes(reg, policy, stopped=stopped)
    leads, admin = participants
    end = event["end"]
    start = end - policy.length_hours * 3600
    until = min(end, now)
    digest = digest or (lambda lead: tracker_digest(tracker, lead, start) + "\n"
                        + ledger_digest(root, lead, start, until))
    window = f"{policy.window} sprint {_day(start)} to {_day(end)}"
    path = Path(root) / STATE_FILE
    with _locked(path):
        state = _read(path)
        if state.get("pending") or event["key"] in state.get("emitted", []):
            return {}
        state["pending"] = {"key": event["key"], "created": {}}
        _save(path, state)
        created: dict[str, str] = {}
        labels = f"dream,{dream.CYCLE_LABEL},{REPORT_LABEL},{cfg.dream.class_label}"
        for lead in leads:
            title = f"SPRINT lane report: {lead} ({window})"
            description = (
                f"Producing event: sprint-boundary {event['key']} ({event['kind']}"
                f"{', ' + format(event['pct'], '.0f') + '%' if event.get('pct') is not None else ''}). "
                f"One lane report for {lead}, {window}.\n\n"
                "Factual digest (tracker and job ledger, bounded; verify before quoting):\n"
                f"{digest(lead)}\n\n"
                "Write the lane section in plain language, to be read aloud: what shipped "
                "(item IDs, PR or commit, before -> after, what the operator can now do); what slipped "
                "or stalled and the measured cause; numbers (items closed, cycle time, rework, "
                "review rounds, incidents); the lane's own improvement proposals. Put it on "
                "this item as a comment, then close it. No implementation, PR, push, apply or "
                "configuration change.")
            item = tracker.create(title, assignee=lead, priority=cfg.dream.priority,
                                  labels=labels, description=description)
            if not item.id or owner_name(item.assignee) != lead:
                raise ValueError(f"sprint lane report receipt UNKNOWN for {lead}")
            created[lead] = item.id
            state["pending"]["created"] = dict(created)
            _save(path, state)
            dream.State(root).record(
                dream.Plan(lead, "", 0, "dream", REPORT_LABEL, title, description, labels),
                item.id, now, event="sprint-boundary", event_id=event["key"])
        listing = "\n".join(f"- {lead}: {ident}" for lead, ident in created.items())
        if event.get("parts"):
            listing += "\n" + "\n".join(event["parts"])
        instructions = ""
        if policy.weekly:
            emitted = state.get("emitted") or [None]
            previous = state.get("items", {}).get(emitted[-1], {}).get("compile")
            instructions = (
                f"\n\n{PR_FEEDBACK_RULES}\n"
                f"- Previous report item: {previous or 'none recorded here, so search for one'}.\n\n"
                f"{PR_FEEDBACK_TEMPLATE}\n"
                "Collect and verify all lane reports before closing. Cover high-level epics, "
                "overall process, ephemeral agent outcomes and tracking, Quipu stack usage, "
                "what worked, what failed and corrective actions. Include Grafana graphs and "
                "durable links to the archived graphs and underlying data for week-over-week "
                "comparison. Create or link a normal work item for each gap, assign and rank "
                "it by worklane for next sprint, and have the leads work these through normal "
                "dispatch. Record ranked IDs here. In the item notes, add a separate line "
                "for the podcast using the format 'Report URL: https://...'. "
                "Close only after verification.")
        compile_item = tracker.create(
            f"SPRINT report: compile the {window}", assignee=admin,
            priority=cfg.dream.priority, labels=f"{REPORT_LABEL},{COMPILE_LABEL}",
            description=(
                f"Producing event: sprint-boundary {event['key']}. Compile ONE sprint report "
                f"for {window} from the lane reports:\n{listing}\n\n"
                "One markdown file: each lane's section, then a cross-lane synthesis with the "
                "top 3-5 changes for next sprint and the sprint date window. Record it in Quipu "
                "through the governed graph-extract path, linked to this item and to each lane "
                "report. st writes no Quipu facts." + instructions))
        if not compile_item.id or owner_name(compile_item.assignee) != admin:
            raise ValueError("sprint compile receipt UNKNOWN")
        if policy.weekly:
            state.pop("parts_due", None)
            state.pop("parts_since", None)
            state["last_start"] = now
            state["spent"] = False
            state.pop("crossing", None)
            state["due"] = now + 168 * 3600
            state.setdefault("reports", {})[compile_item.id] = {
                "owner": admin, "podcast": policy.podcast_to, "started": now, "lanes": created}
        state.pop("pending", None)
        state.setdefault("emitted", []).append(event["key"])
        state.setdefault("items", {})[event["key"]] = {"lanes": created,
                                                        "compile": compile_item.id}
        _save(path, state)
        return {"lanes": created, "compile": compile_item.id}


def step(root, cfg, reg, tracker, reading, *, now=None) -> dict:
    """Observe one reading of the sprint window and produce on an event."""
    policy = cfg.dream.sprint
    path = Path(root) / STATE_FILE
    with _locked(path):
        state = _read(path)
        if state.get("pending"):
            return {}  # an uncertain earlier write blocks until reconciled
        event, state = observe(state, getattr(reading, "pct", None),
                               getattr(reading, "reset_at", None), policy)
        _save(path, state)
    return produce(root, cfg, reg, tracker, event, now=now) if event else {}


def run(root, reg) -> dict:
    """The stop-boundary entry point. Disabled config reads nothing."""
    from types import SimpleNamespace
    from . import cli, config
    cfg = config.load(root)
    policy = cfg.dream.sprint
    if not policy.enabled or policy.weekly or policy.drain_pct:
        return {}
    _cfg, governors = cli._local_governors(SimpleNamespace(root=Path(root)))
    governor = governors.get(policy.provider) or (
        governors.get("base") if policy.provider == "claude" else None)
    if governor is None:
        raise ValueError(f"sprint provider {policy.provider!r} has no governor")
    reading = governor.reader.read_all().get(policy.window)
    if reading is None or not getattr(reading, "ok", False):
        return {}
    tracker = cli._tracker(SimpleNamespace(root=Path(root), backend=None, repo=None))
    return step(root, cfg, reg, tracker, reading)


class _locked:
    def __init__(self, path: Path):
        self.lock = path.with_suffix(".lock")

    def __enter__(self):
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.lock.open("a+")
        fcntl.flock(self.stream, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.stream.close()


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("sprint state UNKNOWN")
    return data


def _save(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, sort_keys=True) + "\n")
    temporary.replace(path)
