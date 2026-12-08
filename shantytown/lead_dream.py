"""One provenance-backed proposal cycle at a lead's stop boundary."""
from __future__ import annotations

import fcntl
import json
from pathlib import Path
from types import SimpleNamespace

from . import dream

DEFAULT_DOMAINS = ("retro", "non-functional", "functional")


def produce(root, reg, lead, event_id):
    from . import cli, config
    cfg = config.load(root)
    card = reg.get(lead)
    if card.role != "lead" or not cfg.dream.lead_stop or not cfg.governor.dream.enabled:
        return None
    args = SimpleNamespace(root=Path(root), backend=None, repo=None)
    tracker = cli._tracker(args)
    return admit(root, cfg, card, event_id, tracker,
                 lambda: _ready(root, reg, tracker, lead))


def _ready(root, reg, tracker, lead):
    from . import cli, feed_check
    from .files import FilesTracker
    from .sd import SdTracker
    from .inbox import is_unworkable, _deferred_until_is_future
    if isinstance(tracker, SdTracker):
        projected = tracker.feed_rows([lead])
        if projected is not None:
            return projected[0] + projected[1]
    if isinstance(tracker, FilesTracker):
        return [row for row in cli._tracker_rows(tracker)
                if row.get("status") in ("open", "in_progress", "hooked")
                and not row.get("open_blockers") and not is_unworkable(row.get("status"))
                and not _deferred_until_is_future(row.get("defer_until"))]
    adapter = feed_check.backend_adapter(root, reg)
    return adapter.ready().exact() + adapter.active().exact()


def admit(root, cfg, card, event_id, tracker, ready):
    """Queue only; the protected dream job performs execution admission.

    A pending receipt survives an indeterminate tracker write. Another stop
    cannot retry it and create a second cycle; controller reconciliation must
    establish the first write's outcome.
    """
    from .dream_admission import cycle_membership
    from .frozen import is_frozen
    from .inbox import is_unfeedable
    from .plate_capacity import owner_name
    if card.role != "lead" or not cfg.dream.lead_stop or not cfg.governor.dream.enabled:
        return None
    state = dream.State(root)
    path = Path(root) / "dream-lead-stops.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        lanes = json.loads(path.read_text()) if path.exists() else {}
        lane = lanes.get(card.name, {})
        if lane.get("pending") or lane.get("event_id") == event_id:
            return None
        # State.read deliberately tolerates corruption for legacy previews.
        # Automatic production must distinguish corruption from first use.
        if state.path.exists():
            raw = json.loads(state.path.read_text())
            if not isinstance(raw, dict) or not isinstance(raw.get("cycles"), dict):
                raise ValueError("dream cycle state UNKNOWN")
        cycles = cycle_membership(state, tracker, card.name) if state.path.exists() else {}
        if cycles is None:
            raise ValueError("dream cycle membership UNKNOWN")
        if any(c.get("lane") == card.name and c.get("open", True) for c in cycles.values()):
            return None
        rows = ready()
        own = [r for r in rows if owner_name(r.get("assignee")) == card.name]
        if any(dream.is_cycle(r) for r in own):
            return None
        if any(r.get("priority") == 0 and not is_frozen(r, config=cfg)
               and not is_unfeedable(r.get("title", ""), r.get("labels", [])) for r in own):
            return None
        domains = cfg.dream.lanes.get(card.name, DEFAULT_DOMAINS)
        previous = lane.get("domain")
        domain = domains[(domains.index(previous) + 1) % len(domains)] if previous in domains else domains[0]
        description = (
            f"Producing event: lead-stop {event_id}. One bounded {domain} pass for {card.name}. "
            "Query governed knowledge first. Retro examines sprint stalls, CI wait, failed jobs and refusals; "
            "non-functional examines knowledge load, CI throughput and cost per item; functional examines "
            "missing capabilities and tool gaps. Produce ranked, reviewable proposal items for the NEXT "
            "sprint at credit refresh, with evidence, expected benefit, cost and acceptance checks. "
            "No implementation, PR, push, apply or configuration changes. Write only item comments, "
            "proposal items and at most one scratch artifact. Execute through a protected dream job; "
            "ordinary crew panes cannot acquire dream authority. Governor drain, freeze, blind signal, "
            "ceiling and fleet caps remain hard gates at job admission.")
        plan = dream.Plan(card.name, card.harness or "claude", 0, "dream", domain,
                          f"DREAM propose: {domain} improvements for next sprint", description,
                          f"dream,dream-cycle,{cfg.dream.class_label}")
        lanes[card.name] = {"event_id": event_id, "domain": previous, "pending": True}
        _save(path, lanes)
        item = tracker.create(plan.title, assignee=card.name, priority=cfg.dream.priority,
                              labels=plan.labels, description=plan.description)
        if not item.id or owner_name(item.assignee) != card.name:
            raise ValueError("dream assignment receipt UNKNOWN")
        state.record(plan, item.id, event="lead-stop", event_id=event_id)
        lanes[card.name] = {"event_id": event_id, "domain": domain, "item": item.id}
        _save(path, lanes)
        return item.id


def _save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, sort_keys=True) + "\n")
    temporary.replace(path)
