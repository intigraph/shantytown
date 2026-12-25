"""Items another declared host already holds as task jobs, read from its census.

The local duplicate guard (ephemeral.task_holders) reads only this host's job
ledger, so two hosts ranking the same board each admitted the same item and
worked it twice. Every host already serves its governor census to its peers
over the admission channel (`st crew --governor --json --local`); the census
now carries the host's live and queued task jobs, and launch admission refuses
an item a peer holds. No second channel: the rows ride the census that the
launch reads anyway.
"""
from __future__ import annotations

# The census key. A peer whose census lacks it runs an older st and cannot say
# what it holds: that is UNKNOWN, never "holds nothing".
KEY = 'item_jobs'


def census_rows(root):
    """This host's source jobs and task tickets, or None when unreadable.

    The same set task_holders reads: live, launching and ending source jobs,
    and queued or claimed source tickets. None travels as UNKNOWN so a peer
    cannot read an unreadable ledger as an empty one."""
    from . import ephemeral as eph
    try:
        rows = [dict(item=r['item'], name=r['name'], state=r.get('state'),
                     members=list(r.get('bound_members') or ()))
                for r in eph.live(root) if eph.source_job(r)]
        rows += [dict(item=t['item'], name=t['id'], state=f"{t.get('state') or 'queued'} ticket",
                      members=list(t.get('bound_members') or ()))
                 for t in eph.tickets(root, strict=True) if eph.source_job(t)]
    except (OSError, ValueError, KeyError, TypeError, eph.Refused):
        return None
    return rows


def _valid(row):
    return (isinstance(row, dict) and isinstance(row.get('item'), str)
            and isinstance(row.get('name'), str) and isinstance(row.get('state'), str)
            and isinstance(row.get('members', []), list))


def holders(fleet, items):
    """(held, unknown) for `items` across every declared peer.

    `held` names each peer job on one of the items as "host job (state)".
    `unknown` names each declared peer whose holdings this census cannot show:
    no fresh census (unreachable, invalid, never seen) or no job list in it. A
    job that ended on a peer is absent from its fresh census, so it no longer
    holds anything."""
    items = {i for i in items if i}
    local = fleet.snapshots[0]
    fresh = {s['host']: s for s in fleet.snapshots[1:]}
    declared = set(local.get('hosts') or ()) | set(fresh) | set(fleet.estimates)
    declared.discard(fleet.local)
    held, unknown = [], []
    for host in sorted(declared):
        census = fresh.get(host)
        if census is None:
            unknown.append(f'{host} (no fresh census)')
            continue
        rows = census.get(KEY)
        if not isinstance(rows, list) or not all(_valid(r) for r in rows):
            unknown.append(f'{host} (census carries no readable job list)')
            continue
        held += [f"{host} {r['name']} ({r['state']})" for r in rows
                 if r['item'] in items or items & set(r.get('members', []))]
    return held, unknown


def admission(fleet, item, *, members=(), recruit=False):
    """(refusal, warning) for launching a task job on `item` here.

    A peer holding the item refuses. A peer whose holdings are UNKNOWN refuses
    a recruit pick, since both hosts rank the same board; an explicit launch
    proceeds and the caller prints the warning naming the unknown."""
    held, unknown = holders(fleet, {item, *members})
    if held:
        return (f"{item} already has a task job on another host: {', '.join(held)}; "
                "nothing was launched. Wait for it to end, or pass --despite-live REASON "
                "for a deliberate parallel slice"), ''
    if unknown:
        what = f"peer job holdings UNKNOWN for {', '.join(unknown)}"
        if recruit:
            return (f"{item}: {what}; a recruit pick is refused while a peer may hold it"), ''
        return '', f"{what}; launching {item} on an explicit request without that check"
    return '', ''


# How old a remembered peer census may be before its job list proves nothing.
# Jobs start and end within minutes, so this is far tighter than the 6 h a
# census may count toward account occupancy. The tend pass refreshes the cache.
JOBS_MAX_AGE = 15 * 60


def _age_text(seconds):
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f'{seconds}s'
    if seconds < 7200:
        return f'{seconds // 60} min'
    return f'{seconds // 3600} h'


def cached_jobs(root, peers, *, now=None, max_age=JOBS_MAX_AGE):
    """(rows, unknown) from the peer censuses this host last saved. No ssh.

    A Stop hook fires every turn, so it reads the census cache that admission
    and the tend pass already keep (`fleet_governor._peer_cache`) instead of
    asking the peer. `rows` lists every readable peer job as (host, row).
    `unknown` names each declared peer whose jobs the cache cannot show, with
    the cache's age when it has one: missing, unreadable, last read invalid,
    older than `max_age`, or a census that carries no job list."""
    import json
    import time
    from . import fleet_governor as fg
    clock = time.time() if now is None else now
    rows, unknown = [], []
    for peer in sorted(peers.values(), key=lambda p: p.name):
        try:
            record = json.loads(fg._peer_cache(root, peer).read_text())
            if not isinstance(record, dict) or record.get('error'):
                raise ValueError('last census read was invalid')
            census = record['snapshot']
            fg.validate(census, peer.name, now=census['observed_at'])
        except FileNotFoundError:
            unknown.append(f'{peer.name} (no census recorded)')
            continue
        except Exception:  # noqa: BLE001 - any unreadable record is UNKNOWN
            unknown.append(f'{peer.name} (census record unreadable)')
            continue
        age = clock - census['observed_at']
        if age > max_age or age < -fg.CLOCK_SKEW_SECONDS:
            unknown.append(f'{peer.name} (census {_age_text(age)} old)')
            continue
        jobs = census.get(KEY)
        if not isinstance(jobs, list) or not all(_valid(r) for r in jobs):
            unknown.append(f'{peer.name} (census carries no readable job list, '
                           f'{_age_text(age)} old)')
            continue
        rows += [(peer.name, r) for r in jobs]
    return rows, unknown
