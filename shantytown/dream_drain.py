"""Weekly drain receipts share the serialized retrospective sweep."""

from pathlib import Path
import shlex

from . import harness, sprint_boundary as sprint
from .job_names import looks_like_job


def active(root):
    if root is None:
        return None, {}
    from .config import load
    policy = load(Path(root)).dream.sprint
    return policy, _drains(root, policy)


def _drains(root, policy):
    if not policy.enabled or not policy.drain_pct:
        return {}
    drains = sprint._read(Path(root) / sprint.STATE_FILE).get("drains", {})
    return {h: d for h, d in drains.items() if h in policy.drain_pct}


def pool_limit(root, harness):
    if root is None or not (Path(root) / sprint.STATE_FILE).exists():
        return None
    from .config import load
    policy = load(Path(root)).dream.sprint
    # A weekly drain never holds the pool. Reading its state first let one
    # damaged file stop every launch on that host, P0 included.
    if policy.weekly:
        return None
    return policy.priority_max if harness in _drains(root, policy) else None


def limit(root, card, *, snapshot=None):
    if root is None or not (Path(root) / sprint.STATE_FILE).exists():
        return None
    policy, drains = snapshot or active(root)
    if drains and card.name not in policy.keep and not looks_like_job(card.name):
        if harness.name_for(card, root=root) in drains:
            return policy.priority_max
    return None


def _part(root, since, name):
    return Path(root) / "dream-parts" / f"{int(since)}-{name}.md"


def _written(path):
    try:
        return bool(path.read_text().strip())
    except (OSError, UnicodeError):
        return False


def _sources(previous, readings, h, threshold):
    # Several accounts can hold a harness. An absent or stale sibling
    # cannot release another account's remaining window.
    sources = previous.copy()
    crossed = {}
    for name, (kind, sample) in readings.items():
        if kind != h:
            continue
        reset = sample["reset"]
        prior = sources.get(name)
        if prior and (sample["at"] >= prior or (reset and reset > prior + sprint.RESET_JITTER_S)):
            del sources[name]
        if name in sources:
            if prior is None and reset:
                sources[name] = reset
        elif sample["pct"] >= threshold:
            crossed[name] = reset
    return sources, crossed


def _resets(state, inbox, save, alert):
    pending = state.get("reset_notices", {})
    for key, (admin, body) in list(pending.items()):
        try:
            inbox.deliver_once(admin, body, key)
        except Exception:
            alert(f"dream drain reset delivery to {admin} failed")
            continue
        del pending[key]
        save()


def assignments(tracker, name):
    # The ranked plate shows only one item. A parked haul can hide a P0.
    from .item_status import KNOWN_STATUSES
    from .plate_capacity import rows, owner_name, real_work
    projection = getattr(tracker, "stranded_rows", None)
    # Use the same work-only census as the guarded stop where available.
    # Inbox pointers can exhaust the owner projection before work is read.
    seen = projection([name]) if callable(projection) else rows(tracker, name, admission=True)
    owned = []
    for row in seen:
        if owner_name(row.get("assignee")) != name or not real_work(row):
            continue
        if row.get("status") not in KNOWN_STATUSES or not row.get("id"):
            raise ValueError("incomplete drain assignment")
        if isinstance(row.get("labels"), tuple):
            row = dict(row, labels=list(row["labels"]))
        owned.append(row)
    return owned


def unfinished(rows, maximum):
    return any(r["status"] == "in_progress" or
               (r["status"] == "open" and
                (type(r.get("priority")) is not int or not maximum < r["priority"] <= 4))
               for r in rows)


def _overdue(drain, name, tracker, admin, inbox, key, alert, save):
    sent = drain.setdefault("escalated", [])
    if name in sent:
        return
    try:
        active = sorted(r["id"] for r in assignments(tracker, name) if r["status"] == "in_progress")
        items = ", ".join(active) or "none"
    except Exception:
        items = "UNKNOWN"
    body = f"Dream drain: {name} has not stopped. In progress: {items}."
    try:
        receipt = inbox.deliver_once(admin, body, key)
        if not receipt.id or receipt.to != admin or receipt.body != body:
            raise ValueError("unverified receipt")
    except Exception:
        alert(f"dream drain overdue delivery for {name} failed")
        return
    sent.append(name)
    save()


def update(root, policy, state, readings, cards, stopped, panes, admin, inbox, now, save, alert, tracker):
    drains = state.setdefault("drains", {})
    for h in list(drains):
        if h not in policy.drain_pct:
            del drains[h]
    for h, threshold in policy.drain_pct.items():
        drain = drains.get(h)
        sources, crossed = _sources(drain["sources"] if drain else {}, readings, h, threshold)
        if drain and not sources:
            names = sorted(set(drain["targets"]) & stopped.keys())
            commands = ", ".join(f"st agent new {shlex.quote(n)}" for n in names)
            body = f"{h} dream drain ended. Stopped: {', '.join(names) or 'none'}. {commands}"
            key = f"dream-reset:{h}:{drain['since']}"
            if admin or policy.weekly:
                state.setdefault("reset_notices", {})[key] = [admin, body]
            del drains[h]
            drain = None
            save()
        sources.update(crossed)
        if not sources:
            continue
        if drain:
            drain["sources"] = sources
        else:
            drain = drains[h] = dict(since=now, sources=sources, targets=[], notified=[])
            if policy.retro:
                state.setdefault("parts_since", now)
                (Path(root) / "dream-parts").mkdir(exist_ok=True)
        live = []
        for name, card in cards.items():
            if (name in policy.keep or looks_like_job(name) or not card.pane
                    or harness.name_for(card, root=root) != h or not panes.exists(card.pane)):
                continue
            live.append(name)
            if name not in drain["targets"]:
                drain["targets"].append(name)
        drain["finishing"] = sorted(live)
        save()
        for name in drain["finishing"]:
            times = drain.setdefault("notified_at", {})
            if name in drain["notified"]:
                if now - times.get(name, drain["since"]) >= policy.drain_notice_hours * 3600:
                    _overdue(drain, name, tracker, admin, inbox,
                             f"dream-overdue:{h}:{drain['since']}:{name}", alert, save)
                continue
            body = (f"Dream drain on {h}. Finish what you started. Only P{policy.priority_max} "
                    "or higher may start. For each item you will not finish, write the "
                    "state and next step on it and set it back to open.")
            if name in policy.retro and "parts_since" in state:
                body += f" After finishing, write your retro part to {_part(root, state['parts_since'], name)}."
            body += " Then end the turn."
            try:
                receipt = inbox.deliver_once(name, body, f"dream-drain:{h}:{drain['since']}:{name}")
                if not receipt.id or receipt.to != name or receipt.body != body:
                    raise ValueError("unverified receipt")
            except Exception:
                alert(f"dream drain delivery to {name} failed")
                continue
            times[name] = now
            drain["notified"].append(name)
            save()
    _resets(state, inbox, save, alert)


def ready(root, policy, state, event, now):
    if not policy.retro or not policy.drain_pct:
        return True
    since = state.setdefault("parts_since", now)
    deadline = state.setdefault("parts_due", now + 60 * policy.retro_wait_minutes)
    parts = []
    for name in policy.retro:
        path = _part(root, since, name)
        if _written(path):
            parts.append(f"part from {name}: {path}")
        elif now >= deadline:
            parts.append(f"part missing: {name}")
        else:
            return False
    event["parts"] = parts
    return True


def at_stop(root, name):
    """Only the Stop hook can safely turn drain intent into an after-turn hold."""
    if not (Path(root) / sprint.STATE_FILE).exists():
        return
    from types import SimpleNamespace
    from . import agent_hold, cli
    from .files import FilesRegistry
    policy, drains = active(root)
    if not drains or name in policy.keep:
        return
    card = FilesRegistry(Path(root) / "crew").get(name)
    h = harness.name_for(card, root=root)
    drain = drains.get(h)
    if not drain or name not in drain["notified"]:
        return
    tracker = cli._raw_tracker(SimpleNamespace(root=Path(root)))
    if unfinished(assignments(tracker, name), policy.priority_max):
        return
    # A slow tracker read can straddle a reset or a policy rollback.
    current, latest = active(root)
    if (latest.get(harness.name_for(card, root=root), {}).get("since") == drain["since"]
            and name not in current.keep and current.priority_max == policy.priority_max):
        agent_hold.hold(root, name, "dream", "dream drain",
                        drain_harness=h, drain_since=drain["since"])


def authorized(root, name, record):
    """A persisted hold alone cannot authorize a retry in a later window."""
    import time
    from types import SimpleNamespace
    from . import agent_hold, cli, weekly_retro
    from .deployment import local_host

    if record.by != "dream" or record.reason != "dream drain":
        return False
    try:
        args = SimpleNamespace(root=Path(root))
        cfg, governors = cli._local_governors(args)
        now = time.time()
        readings = weekly_retro._readings(cfg, governors, now, lambda _: None)
        card = cli._registry(args).get(name)
        host = local_host(root)
        policy, drains = active(root)
        h = record.drain_harness
        drain = drains.get(h)
        if (drain and drain["since"] == record.drain_since and name in drain["notified"]
                and name not in policy.keep and not looks_like_job(name)
                and host and card.host == host and card.name == name
                and harness.name_for(card, root=root) == h
                and any(kind == h and reading is not None
                        and reading.pct >= policy.drain_pct[h]
                        and (reset is None or (now < reset and
                             (reading.reset_at is None or reading.reset_at <= reset + sprint.RESET_JITTER_S)))
                        for source, reset in drain["sources"].items()
                        for kind, reading in [readings.get(source, (None, None))])
                and agent_hold.store(root).get(name) == record):
            return True
    except Exception:
        # Missing evidence leaves the harness drained but cannot stop a pane.
        pass
    agent_hold.clear(root, name, expected=record)
    return False


def status(root):
    policy, drains = active(root)
    for h in policy.drain_pct if policy.enabled else ():
        drain = drains.get(h, {})
        yield h, drain.get("since"), ",".join(drain.get("finishing", []))


def show(root):
    for h, since, names in status(root):
        print(f"{h} drained={'yes' if since is not None else 'no'} "
              f"since={since or '-'} finishing={names or '-'}")


def metrics(root):
    import json
    return "".join(
        f'st_dream_drained{{harness="{h}",since="{since or 0}",finishing={json.dumps(names)}}} '
        f'{int(since is not None)}\n' for h, since, names in status(root))
