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


def update(root, policy, state, readings, cards, stopped, panes, admin, inbox, now, save, alert):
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
    # A slow tracker read can straddle a reset or a policy rollback.
    current, latest = active(root)
    if latest.get(harness.name_for(card, root=root), {}).get("since") == drain["since"] and name not in current.keep:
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
