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
    if isinstance(tracker, SdTracker):
        projected = tracker.feed_rows([lead])
        if projected is not None:
            return projected[0] + projected[1]
    if isinstance(tracker, FilesTracker):
        return [row for row in cli._tracker_rows(tracker)
                if row.get("status") in ("open", "in_progress", "hooked")]
    adapter = feed_check.backend_adapter(root, reg)
    return adapter.ready().exact() + adapter.active().exact()


def _usage(root, card):
    from . import cli
    args = SimpleNamespace(root=Path(root), backend=None, repo=None)
    return cli._governor_verdicts_for(args, [card])[card.name][1]


def _actionable(row, cfg):
    from .ask_visibility import label_names
    from .frozen import is_frozen
    from .inbox import _deferred_until_is_future, is_unfeedable, item_type
    from .plate_capacity import real_work, waiting_label
    labels = label_names(row.get("labels"))
    return (row.get("priority") == 0 and real_work(row)
            and row.get("status", "open") in ("open", "in_progress", "hooked")
            and not row.get("open_blockers")
            and not _deferred_until_is_future(row.get("defer_until"))
            and not waiting_label(row) and not is_frozen(row, config=cfg)
            and not is_unfeedable(row.get("title", ""), labels, item_type(row))
            and not any(label.startswith("waiting-unit:") and label != "waiting-unit:"
                        for label in labels))


def admit(root, cfg, card, event_id, tracker, ready):
    """Queue only; the protected dream job performs execution admission.

    A pending receipt survives an indeterminate tracker write. Another stop
    cannot retry it and create a second cycle; controller reconciliation must
    establish the first write's outcome.
    """
    from . import ephemeral
    from .dream_admission import cycle_membership, usage_refusal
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
        if any(c.get("lane") == card.name and
               (c.get("open", True) or c.get("event_id") == event_id)
               for c in cycles.values()):
            return None
        rows = ready()
        own = [r for r in rows if owner_name(r.get("assignee")) == card.name]
        if any(r.get("unreadable_deps") for r in own if r.get("priority") == 0):
            raise ValueError("P0 dependency state UNKNOWN")
        if any(dream.is_cycle(r) for r in own):
            return None
        candidates = [r for r in own if _actionable(r, cfg)]
        if candidates:
            live = {job["item"] for job in ephemeral.live(root) if job.get("item")}
            if any(r.get("id") not in live for r in candidates):
                return None
        try:
            verdict = _usage(root, card)
        except Exception:
            # A failed fleet read cannot authorize work on a local estimate.
            verdict = None
        refusal = usage_refusal(cfg.governor.dream, verdict, cfg.dream.priority)
        if refusal:
            if lane.get("refusal") != refusal:
                lanes[card.name] = {"event_id": event_id, "domain": lane.get("domain"),
                                    "refusal": refusal}
                _save(path, lanes)
            return None
        domains = cfg.dream.lanes.get(card.name, DEFAULT_DOMAINS)
        previous = lane.get("domain")
        domain = domains[(domains.index(previous) + 1) % len(domains)] if previous in domains else domains[0]
        evidence = {
            "retro": "Review sprint stalls, CI waits, failed or blocked jobs and redispatches "
                     "in the job ledger, deployment results, refusals, overdue items and alert acks.",
            "non-functional": "Measure Quipu /episode p95 and errors, CI queue and run times, "
                              "job hours per closed item, disk and memory pressure.",
            "functional": "Find missing events, hooks and tool gaps in refusals and repeated manual steps.",
        }
        description = (
            f"Producing event: lead-stop {event_id}. One bounded {domain} pass for {card.name}. "
            "Query governed knowledge first. " + evidence.get(domain, "Review measured inefficiencies.") +
            " Return one JSON array of at most five proposals ranked best first for the NEXT sprint. "
            "Each object has string fields change (one line), repo (owner from the stack boundary map), "
            "evidence (counts, time window and source), benefit, cost and done (falsifiable check). "
            "Report unavailable evidence as UNKNOWN. The lead reviews and files approved proposals "
            "with st work dream --file-proposals CYCLE FILE at P2 for credit refresh. "
            "Use a protected scratch dream job. No implementation, PR, push, infra or config changes.")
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


def file_proposals(root, tracker, card, cycle, proposals):
    """File one reviewed batch. Never repeat an indeterminate tracker write."""
    from .plate_capacity import owner_name
    fields = {"change", "repo", "evidence", "benefit", "cost", "done"}
    if not isinstance(proposals, list) or not 1 <= len(proposals) <= 5:
        raise ValueError("expected one to five ranked proposals")
    for row in proposals:
        if (not isinstance(row, dict) or set(row) != fields
                or any(not isinstance(v, str) or not v.strip() for v in row.values())
                or row["change"].splitlines() != [row["change"]]):
            raise ValueError("expected a one-line change, repo, evidence, benefit, cost and done")
    record = dream.State(root).read().get("cycles", {}).get(cycle, {})
    if (card.role != "lead" or record.get("event") != "lead-stop"
            or record.get("lane") != card.name
            or owner_name(tracker.get(cycle).assignee) != card.name):
        raise ValueError("only the owning lead may file proposals from a lead cycle")
    path = Path(root) / "dream-proposals.json"
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        batches = json.loads(path.read_text()) if path.exists() else {}
        if cycle in batches:
            raise ValueError("proposal batch already filed or pending reconciliation")
        batch = batches[cycle] = {"pending": True, "items": []}
        _save(path, batches)
        for rank, row in enumerate(proposals, 1):
            description = (f"Dream cycle {cycle}, proposal {rank} for next sprint.\n"
                           f"Owner repository: {row['repo']}\nEvidence: {row['evidence']}\n"
                           f"Benefit: {row['benefit']}\nCost: {row['cost']}\nDone: {row['done']}")
            item = tracker.create(row["change"], priority=2, rank=str(rank),
                                  labels="sprint:next,work-class:dream-proposal",
                                  description=description)
            if not item.id:
                raise ValueError("proposal receipt UNKNOWN")
            batch["items"].append(item.id)
            _save(path, batches)
        batch["pending"] = False
        _save(path, batches)
        return batch["items"]


def status_lines(root, tracker):
    path = Path(root) / "dream-lead-stops.json"
    if not path.exists():
        return
    batches = path.with_name("dream-proposals.json")
    filed = json.loads(batches.read_text()) if batches.exists() else {}
    for lead, lane in json.loads(path.read_text()).items():
        item = lane.get("item")
        if lane.get("refusal"):
            status = f"refused({lane['refusal']})"
        elif lane.get("pending") or filed.get(item, {}).get("pending"):
            status = "UNKNOWN (pending reconciliation)"
        else:
            try:
                current = tracker.get(item).status
            except Exception:
                current = None
            if current in ("closed", "done"):
                count = len(filed.get(item, {}).get("items", []))
                status = f"done({count} proposals)"
            else:
                status = "open" if current else "UNKNOWN"
        yield f"dream: {lead} cycle {item or lane['event_id']} {status}"
