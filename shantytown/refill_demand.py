"""What ranked refill could take from the census's ready rows, by priority.

The raw ready counts say how much urgent work is open. They cannot say whether
the recruiter may start any of it: a board full of P0 items that lack the
required label, or that already had their one automatic attempt, looked the same
as a recruiter that had stopped. This applies the recruiter's own filters
(recruit.refusals) to the rows the census already holds.

It reads no tracker and no forge. Open pull requests come from the listing the
census made for its work records, and everything else from the local job ledger.
What those cannot settle is counted as unknown, and a priority with an unknown
row has no eligible count: a zero from missing data would read as "no supply".

# arming: library; the tend pass's velocity census is the caller.
"""
from __future__ import annotations

from . import ephemeral as eph, publication_providers as providers, recruit
from .crew_velocity import Unknown
from .priority_advisory import priority

#: Recruiter refusals that mean "could not tell" and not "no".
_UNKNOWN = frozenset({"pr-unknown", "dependencies-unknown"})
#: Refusals that an absent field causes as well as a readable one.
_FIELDS = {"ineligible": (("labels", list), ("issue_type", str)),
           "repo-unknown": (("labels", list),)}


def _distinct(rows) -> tuple[list[dict], list[dict]]:
    """(rows to judge, rows whose identity is missing or contradicted)."""
    by_id, unclear = {}, []
    for row in rows:
        key = row.get("id")
        if not isinstance(key, str) or not key:
            unclear.append(row)
        else:
            by_id.setdefault(key, []).append(row)
    judged = []
    for same in by_id.values():
        # Two stores can return one item. Two versions of it prove neither.
        if all(row == same[0] for row in same):
            judged.append(same[0])
        else:
            unclear.append(min(same, key=lambda r: (priority(r) is None, priority(r) or 0)))
    return judged, unclear


def _unproved(row, why, stated) -> bool:
    """Whether `why` rests on a field this snapshot does not prove.

    Some trackers omit an empty label list, so one row without labels has none.
    When no row at all carries the field, the answer itself left it out."""
    return any(not isinstance(row[field], kind) if row.get(field) is not None
               else field not in stated
               for field, kind in _FIELDS.get(why, ()))


def _tally(level, outcomes) -> dict:
    out = {"eligible": 0, "attempted": 0, "ineligible": 0, "unknown": 0}
    reasons = {}
    for at, outcome, why in outcomes:
        if at == level:
            out[outcome] += 1
            if why:
                reasons[why] = reasons.get(why, 0) + 1
    if out["unknown"]:
        if out["eligible"]:
            out["eligible_at_least"] = out["eligible"]
        out["eligible"] = None
    return out | {"reasons": reasons}


def classify(rows, state, *, ready_hauls=False) -> dict:
    """{"p0": ..., "p1": ...} for one ready snapshot and one recruiter State."""
    if rows and all(priority(row) is None for row in rows):
        raise Unknown("no ready row states a priority")
    judged, unclear = _distinct(rows)
    stated = {field for field in ("labels", "issue_type")
              if any(row.get(field) is not None for row in rows)}
    outcomes = [(priority(row), "unknown", "identity-unknown") for row in unclear]
    for row, why in recruit.refusals(judged, state):
        if why is None and recruit.grouped(row):
            why = "haul"
        if why is None and ready_hauls:
            # Only the grouped listing shows which items a haul has bound, and
            # the census does not read it.
            outcome, why = "unknown", "haul-unknown"
        elif why is None:
            outcome = "eligible"
        elif why in _UNKNOWN or _unproved(row, why, stated):
            outcome = "unknown"
        else:
            outcome = "attempted" if why == "attempted" else "ineligible"
        outcomes.append((priority(row), outcome, why))
    return {"p0": _tally(0, outcomes), "p1": _tally(1, outcomes)}


def evidence(root, rows, policy, *, stamp, sources, open_heads, forge_token) -> dict:
    """The census record. Raises when a local input cannot be read in full."""
    pool = eph.pool_state(root, strict=True)
    policy = eph.pooled(policy, pool)
    sources = list(sources)

    def source_of(repo):
        """The one inventory entry a launch would use for `repo`, or None."""
        forge = policy.forge_by_repo.get(repo)
        found = [s for s in sources if s.repo.lower() == repo.lower()
                 and forge in (None, s.forge)]
        return found[0] if len(found) == 1 else None

    def forge_of(repo):
        source = source_of(repo)
        return source.forge if source else None

    def pr_heads(repo):
        source = source_of(repo)
        return open_heads(source) if source else None

    unreadable: list = []
    state = recruit.snapshot(
        root, rows, pr_heads=pr_heads, forge_of=forge_of, forge_token=forge_token, now=stamp,
        forgejo=frozenset(repo for repo, forge in policy.forge_by_repo.items()
                          if providers.provider_for(forge).job_token),
        max_priority=policy.recruit_max_priority,
        require_ready_label=policy.require_ready_label, unreadable=unreadable)
    if unreadable:
        raise Unknown("unreadable job records")
    counts = classify(rows, state, ready_hauls=policy.ready_hauls)
    total = ordinary = 0
    if not eph.pool_refusal(pool):
        # The queue first, then the jobs, both now. With the jobs from the start
        # of the pass, a ticket launched since then would hold no slot at all.
        queued = eph.tickets(root, strict=True)
        total, ordinary = recruit.slot_room(root, policy, None, queued, pool=pool, now=stamp)
    return {"complete": not any(row["unknown"] for row in counts.values()), "timestamp": stamp,
            "recruit": policy.recruit, "label_required": policy.require_ready_label is not None,
            "room": {"total": total, "ordinary": ordinary}, **counts}
