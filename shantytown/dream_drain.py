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
    if not policy.enabled or not policy.weekly or not policy.drain_pct:
        return policy, {}
    drains = sprint._read(Path(root) / sprint.STATE_FILE).get("drains", {})
    return policy, {h: d for h, d in drains.items() if h in policy.drain_pct}


def limit(root, card):
    if root is None or not (Path(root) / sprint.STATE_FILE).exists():
        return None
    policy, drains = active(root)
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


def update(root, policy, state, readings, cards, stopped, panes, admin, inbox, now, save, alert):
    drains = state.setdefault("drains", {})
    for h in list(drains):
        if h not in policy.drain_pct:
            del drains[h]
    for h, threshold in policy.drain_pct.items():
        drain = drains.get(h)
        sources = drain["sources"] if drain else {}
        for name, (kind, reading) in readings.items():
            if kind != h or reading is None:
                continue
            sample = state["usage"].get(name, {})
            at = reading.at if reading.at is not None else now
            if reading.cache_age is not None:
                at = min(at, now - reading.cache_age)
            if at != sample.get("at"):
                continue
            reset = reading.reset_at
            prior = sources.get(name)
            if prior and (at >= prior or (reset and reset > prior + sprint.RESET_JITTER_S)):
                del sources[name]
            if reading.pct >= threshold and name not in sources:
                sources[name] = reset
            elif name in sources and prior is None and reset:
                sources[name] = reset
        if drain and not sources:
            names = sorted(set(drain["targets"]) & stopped.keys())
            commands = ", ".join(f"st agent new {shlex.quote(n)}" for n in names)
            inbox.deliver_once(admin, f"{h} dream drain ended. Stopped: {', '.join(names) or 'none'}. "
                               f"{commands}", f"dream-reset:{h}:{drain['since']}")
            del drains[h]
            save()
            continue
        if not sources:
            continue
        if not drain:
            drain = drains[h] = dict(since=now, sources=sources, targets=[], notified=[])
            if policy.retro:
                state.setdefault("parts_since", now)
                (Path(root) / "dream-parts").mkdir(exist_ok=True)
        for name, card in cards.items():
            if (name in policy.keep or looks_like_job(name) or not card.pane
                    or harness.name_for(card, root=root) != h or not panes.exists(card.pane)):
                continue
            if name not in drain["targets"]:
                drain["targets"].append(name)
        drain["finishing"] = sorted(set(drain["targets"]) - stopped.keys() - set(policy.keep))
        save()
        for name in drain["finishing"]:
            if name in drain["notified"]:
                continue
            body = (f"Dream drain on {h}. Finish held work. Only P{policy.priority_max} "
                    "or higher may start. Stop on an empty plate.")
            if name in policy.retro and "parts_since" in state:
                body += f" After finishing, write your retro part to {_part(root, state['parts_since'], name)}."
            try:
                receipt = inbox.deliver_once(name, body, f"dream-drain:{h}:{drain['since']}:{name}")
                if not receipt.id or receipt.to != name or receipt.body != body:
                    raise ValueError("unverified receipt")
            except Exception:
                alert(f"dream drain delivery to {name} failed")
                continue
            drain["notified"].append(name)
            save()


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
    from . import agent_hold, stop_event
    from .files import FilesRegistry
    policy, drains = active(root)
    if not drains or name in policy.keep:
        return
    card = FilesRegistry(Path(root) / "crew").get(name)
    drain = drains.get(harness.name_for(card, root=root))
    if not drain or name not in drain["notified"]:
        return
    if stop_event._plate_reader(Path(root), require_complete=True, owners=[name])(name) is not None:
        return
    agent_hold.hold(root, name, "dream", "dream drain")


def status(root):
    policy, drains = active(root)
    for h in policy.drain_pct if policy.enabled and policy.weekly else ():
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
