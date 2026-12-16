"""Provenance-backed dream admission under a measured usage governor."""
from dataclasses import dataclass, fields
import math


@dataclass(frozen=True)
class Policy:
    enabled: bool = False
    allow_below_floor: bool = True
    ceiling_pct: int = 85
    max_concurrent: int = 1
    max_open_per_lane: int = 1
    turn_bound: int = 12
    lifetime_minutes: int = 20


def parse(raw):
    if not isinstance(raw, dict) or set(raw) - {f.name for f in fields(Policy)}:
        raise ValueError('[governor.dream] must contain only declared policy keys')
    values = {f.name: raw.get(f.name, f.default) for f in fields(Policy)}
    for key, value in values.items():
        if key in ('enabled', 'allow_below_floor'):
            if type(value) is not bool:
                raise ValueError(f'[governor.dream] {key} must be a boolean')
        elif type(value) is not int or value < 1:
            raise ValueError(f'[governor.dream] {key} must be a positive integer')
    if values['ceiling_pct'] > 100:
        raise ValueError('[governor.dream] ceiling_pct must be 1-100')
    return Policy(**values)


def candidate(item, label):
    return label in (getattr(item, 'labels', ()) or ())


def usage_refusal(policy, verdict, priority):
    """Queue and launch must agree about the spend brake."""
    if verdict is None:
        return 'measured governor required'
    if verdict.frozen or verdict.drains or verdict.signal_lost:
        return 'drain, freeze or blind usage signal'
    readings = list(verdict.by_window.values()) or [verdict.pct]
    if any(type(p) not in (int, float) or not math.isfinite(p) for p in readings):
        return 'usage signal UNKNOWN'
    if max(readings) >= policy.ceiling_pct:
        return 'usage at or above ceiling_pct'
    if (not policy.allow_below_floor and verdict.floor is not None
            and (priority is None or priority > verdict.floor)):
        return 'allow_below_floor is false'
    return ''


def decide(policy, verdict, item, *, label, cycles, live_jobs, lane):
    """None for ordinary work; otherwise (admitted, explanation).

    The controller-owned cycle ledger, never a board label, grants membership.
    Callers must keep the existing fleet-cap gate and launch lock around this.
    """
    if not candidate(item, label):
        return None
    def no(why):
        return False, 'governor.dream: ' + why
    if not policy.enabled:
        return no('disabled')
    if not isinstance(cycles, dict):
        return no('cycle membership UNKNOWN')
    cycle = cycles.get(getattr(item, 'id', None))
    if (not isinstance(cycle, dict) or not cycle.get('cycle_id')
            or cycle.get('event') not in ('lead-stop', 'sprint-boundary', 'explicit-request')
            or cycle.get('lane') != lane):
        return no('no producer cycle record names this item and lane')
    if reason := usage_refusal(policy, verdict, getattr(item, "priority", None)):
        return no(reason)
    if live_jobs is None:
        return no('concurrent jobs UNKNOWN')
    members = set(cycles)
    active = [j for j in live_jobs if j.get('work_class') == 'dream' or j.get('item') in members]
    if len(active) >= policy.max_concurrent:
        return no('max_concurrent reached')
    if sum(c.get('lane') == lane and c.get('open', True)
           for c in cycles.values() if isinstance(c, dict)) > policy.max_open_per_lane:
        return no('max_open_per_lane exceeded')
    if refusal := verdict._class_refusal(item, lane):
        return no(refusal)
    return True, 'admitted as dream class by governor.dream'


def dispatch(verdict, item, *, policy, label, cycles, live_jobs, lane):
    result = decide(policy, verdict, item, label=label, cycles=cycles,
                    live_jobs=live_jobs, lane=lane)
    if result is None:
        return verdict.admits(item, lane), ''
    admitted, reason = result
    return ('' if admitted else reason), reason


def fleet_jobs(args, cfg, local):
    """Old or estimated peer censuses cannot establish a free dream slot."""
    if not getattr(cfg, 'host_peers', {}):
        return local
    fleet = getattr(args, '_account_governor', None)
    if fleet is None or fleet.errors or fleet.estimates:
        return None
    rows = []
    for snapshot in fleet.snapshots:
        jobs = snapshot.get('dream_jobs')
        if not isinstance(jobs, list) or any(not isinstance(j, dict) or
                j.get('work_class') != 'dream' for j in jobs):
            return None
        rows.extend(jobs)
    return rows


def cycle_membership(state, tracker, lane):
    cycles = state.read().get('cycles')
    if not isinstance(cycles, dict) or len(cycles) > 128:
        return None
    result = {}
    for item_id, cycle in cycles.items():
        if not isinstance(cycle, dict):
            return None
        row = dict(cycle)
        if row.get('lane') == lane:
            try:
                current = tracker.get(item_id)
                status = getattr(current, 'status', None)
                if status is None:
                    return None
                row['open'] = status not in ('closed', 'done')
            except Exception:
                return None
        result[item_id] = row
    return result
