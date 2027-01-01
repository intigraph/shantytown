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
# Finished task jobs whose report still holds their item: done or merged (in
# review or awaiting acceptance), or blocked within the spawn guard's window.
# A job that ended is absent from KEY, so without this a peer's finished work
# read as "nobody is working on it" here. A census without this key comes from
# an older st: its finished jobs are UNKNOWN, not absent.
REPORTS_KEY = 'item_reports'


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


def report_rows(recs, now):
    """The newest finished task report per item that holds the item, as rows.

    The pool's own reading of the ledger (recruit's finished tasks): a done or
    merged report is in review or awaiting acceptance and the pool never
    recruits it again; a blocked report holds it for the window the spawn guard
    refuses a fresh job in. A newer report of any other verdict releases it."""
    from . import ephemeral as eph
    from . import job_item_status, recruit
    newest = {}
    for rec, verdict, ended in recruit.finished_tasks(recs):
        if rec['item'] not in newest or ended > newest[rec['item']][2]:
            newest[rec['item']] = (rec, verdict, ended)
    rows = []
    for item, (rec, verdict, ended) in sorted(newest.items()):
        if verdict in recruit.DONE_VERDICTS:
            pass
        elif verdict != 'blocked' or not 0 <= now - ended <= eph.AFTER_REPORT_WINDOW_S:
            continue
        repo, pr, head = eph.reported_pr_head(rec)
        # What the ending left on the board. A reader that sees the item open
        # again since knows that it was reopened (report_holds).
        settled = job_item_status.settled_status(rec)
        rows.append(dict(item=item, name=str(rec.get('name') or ''), verdict=verdict,
                         ended_at=ended, repo=repo, pr=pr, head=head,
                         **({'settled': list(settled)} if settled else {})))
    return rows


def report_holds(row, board_row, now):
    """Does this report still hold its item, by the clock and board of the reader?

    A blocked report holds for the spawn guard's window from its own end. Its
    census can be 15 minutes old, and judged when the census was taken it held
    that much longer. A report that left the item in review or closed stops
    holding it once the board shows it open and changed since: a pull request
    closed unmerged and an item put back to open left ready work that nobody was
    offered. `updated_at` guards against a cached board row from before the job."""
    from . import ephemeral as eph
    from .item_status import REVIEW_WAITS
    if row['verdict'] == 'blocked':
        return now - row['ended_at'] <= eph.AFTER_REPORT_WINDOW_S
    settled = row.get('settled')
    if (not isinstance(settled, list) or len(settled) != 2
            or settled[0] not in (*REVIEW_WAITS, *eph.CLOSED_STATUSES)
            or type(settled[1]) not in (int, float)
            or not board_row or board_row.get('status') != 'open'):
        return True
    changed = eph._comment_time(board_row.get('updated_at'))
    return changed is None or changed <= settled[1]


def census_reports(root, *, now=None):
    """This host's report rows (report_rows), or None when the ledger is unreadable."""
    import time
    from . import ephemeral as eph
    try:
        return report_rows(eph.records(root), time.time() if now is None else now)
    except (OSError, ValueError, KeyError, TypeError, eph.Refused):
        return None


def _valid_report(row):
    return (isinstance(row, dict) and isinstance(row.get('item'), str)
            and isinstance(row.get('name'), str) and isinstance(row.get('verdict'), str)
            and type(row.get('ended_at')) in (int, float))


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
        from .ephemeral import DuplicateText
        return DuplicateText(
                f"{item} already has a task job on another host: {', '.join(held)}; "
                "nothing was launched. Wait for it to end, or pass --despite-live REASON "
                "for a deliberate parallel slice"), ''
    if unknown:
        what = f"peer job holdings UNKNOWN for {', '.join(unknown)}"
        if recruit:
            from .ephemeral import PassingText
            return PassingText(f"{item}: {what}; a recruit pick is refused while a peer may hold it"), ''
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
    """(rows, unknown): the job half of cached_census."""
    rows, _reports, unknown, _unreported = cached_census(root, peers, now=now, max_age=max_age)
    return rows, unknown


def _read_census(root, peer, clock, max_age):
    """(census, problem): a fresh validated census, or None and why it is UNKNOWN."""
    import json
    from . import fleet_governor as fg
    try:
        record = json.loads(fg._peer_cache(root, peer).read_text())
        if not isinstance(record, dict) or record.get('error'):
            raise ValueError('last census read was invalid')
        census = record['snapshot']
        fg.validate(census, peer.name, now=census['observed_at'])
    except FileNotFoundError:
        return None, f'{peer.name} (no census recorded)'
    except Exception:  # noqa: BLE001 - any unreadable record is UNKNOWN
        return None, f'{peer.name} (census record unreadable)'
    age = clock - census['observed_at']
    if age > max_age or age < -fg.CLOCK_SKEW_SECONDS:
        return None, f'{peer.name} (census {_age_text(age)} old)'
    return census, ''


def cached_census(root, peers, *, now=None, max_age=JOBS_MAX_AGE):
    """(rows, reports, unknown, unreported) from the peer censuses this host
    last saved. No ssh.

    A Stop hook fires every turn, so it reads the census cache that admission
    and the tend pass already keep (`fleet_governor._peer_cache`) instead of
    asking the peer. `rows` lists every readable peer job as (host, row).
    `unknown` names each declared peer whose jobs the cache cannot show, with
    the cache's age when it has one: missing, unreadable, last read invalid,
    older than `max_age`, or a census that carries no job list. `reports`
    lists every readable peer report row as (host, row); `unreported` names
    each peer whose otherwise readable census carries no report list (an older
    st), so its finished jobs are UNKNOWN."""
    import time
    clock = time.time() if now is None else now
    rows, reports, unknown, unreported = [], [], [], []
    for peer in sorted(peers.values(), key=lambda p: p.name):
        census, problem = _read_census(root, peer, clock, max_age)
        if census is None:
            unknown.append(problem)
            continue
        age = clock - census['observed_at']
        jobs = census.get(KEY)
        if not isinstance(jobs, list) or not all(_valid(r) for r in jobs):
            unknown.append(f'{peer.name} (census carries no readable job list, '
                           f'{_age_text(age)} old)')
            continue
        rows += [(peer.name, r) for r in jobs]
        done = census.get(REPORTS_KEY)
        if not isinstance(done, list) or not all(_valid_report(r) for r in done):
            unreported.append(peer.name)
            continue
        reports += [(peer.name, r) for r in done]
    return rows, reports, unknown, unreported


# Review jobs and tickets, by pull request. KEY carries only task work, so a
# review that still ran on another host was invisible to the landing here. A
# census without this key comes from an older st: its reviews are UNKNOWN.
REVIEWS_KEY = 'pr_reviews'


def review_rows(root):
    """This host's unfinished review jobs and tickets, and its finished reviews
    whose rejection never reached the tracker; None when unreadable.

    `head` is None while nobody has read it yet. Only a finished review has
    `verdict` and `ended_at`. Without those rows a rejection whose tracker write
    timed out stopped the landing until the teardown, and then no more."""
    from . import ephemeral as eph
    try:
        unreadable = []
        # Hot records only: the archive takes neither kind (keep_reason).
        found = [(r['name'], r) for r in eph.records(
            root, unreadable=unreadable, only=lambda r: eph._is_live(r) or eph.unposted_rejection(r))]
        found += [(t['id'], t) for t in eph.tickets(root, strict=True)]
        if unreadable:
            return None
        return [dict(name=name, state=str(r.get('state') or 'queued'), forge=r.get('forge') or 'github',
                     repo=r['repo'], pr=str(r['pr']),
                     **(dict(head=eph.reported_review_head(r), verdict=r['result']['verdict'],
                             ended_at=float(r['result']['at'])) if eph.unposted_rejection(r)
                        else dict(head=r.get('head') or r.get('seen_head'))))
                for name, r in found if r.get('job') == 'review' and r.get('repo') and r.get('pr')]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, eph.Refused):
        return None


def _valid_review(row):
    return (isinstance(row, dict)
            and all(isinstance(row.get(key), str) for key in ('name', 'state', 'forge', 'repo', 'pr'))
            and (row.get('head') is None or isinstance(row['head'], str))
            and ('verdict' not in row or (isinstance(row['verdict'], str)
                                          and type(row.get('ended_at')) in (int, float))))


# Every start a host made per item, whatever its kind or ending. The job and
# report lists above carry only task work that holds an item, so a later review,
# or a later start that also failed, on another host was invisible here, and a
# start refused on this host looked replaced by nothing. A census without this
# key comes from an older st: whether that host started the item again is UNKNOWN.
STARTS_KEY = 'item_starts'


def starts_since(now):
    from . import ephemeral as eph
    return now - eph.DROPPED_VISIBLE_S * 2


def start_rows(root, *, now=None):
    """Per item: the newest start of any job or ticket this host holds, and the
    newest end of a job that ended with an outcome. None when unreadable."""
    import time
    from . import ephemeral as eph
    from .lost_starts import ended_with_outcome
    clock = time.time() if now is None else now
    out: dict[str, dict] = {}

    def note(row, key, at):
        if type(at) not in (int, float):
            return
        for item in {row.get('item'), *(row.get('bound_members') or ())} - {None}:
            entry = out.setdefault(str(item), {'item': str(item), 'started_at': 0.0,
                                               'done_at': None})
            if key == 'started_at':
                entry[key] = max(entry[key], float(at))
            else:
                entry[key] = max(entry[key] or 0.0, float(at))
    try:
        unreadable = []
        for rec in eph.records(root, unreadable=unreadable):
            note(rec, 'started_at', rec.get('spawned_at'))
            if rec.get('state') == eph.DONE and ended_with_outcome(rec):
                note(rec, 'done_at', rec.get('ended_at'))
        for _where, ticket in eph.kept_tickets(root, unreadable=unreadable).values():
            note(ticket, 'started_at', ticket.get('enqueued_at'))
    except (OSError, ValueError, KeyError, TypeError, eph.Refused):
        return None
    if unreadable:
        return None
    horizon = starts_since(clock)
    return [r for r in sorted(out.values(), key=lambda r: r['item'])
            if r['started_at'] >= horizon or (r['done_at'] or 0) >= horizon]


def _valid_start(row):
    return (isinstance(row, dict) and isinstance(row.get('item'), str)
            and type(row.get('started_at')) in (int, float)
            and (row.get('done_at') is None or type(row.get('done_at')) in (int, float)))


def cached_starts(root, peers, *, now=None, max_age=JOBS_MAX_AGE):
    """(rows, unknown): every peer's start rows as (host, row), and each peer
    whose starts the saved census cannot show."""
    return _cached_rows(root, peers, STARTS_KEY, _valid_start, 'start', now, max_age)


def cached_reviews(root, peers, *, now=None, max_age=JOBS_MAX_AGE):
    """(rows, unknown): every peer's review_rows, read as cached_starts."""
    return _cached_rows(root, peers, REVIEWS_KEY, _valid_review, 'review', now, max_age)


def _cached_rows(root, peers, key, valid, what, now, max_age):
    import time
    clock = time.time() if now is None else now
    rows, unknown = [], []
    for peer in sorted(peers.values(), key=lambda p: p.name):
        census, problem = _read_census(root, peer, clock, max_age)
        found = None if census is None else census.get(key)
        if census is not None and (not isinstance(found, list) or not all(valid(r) for r in found)):
            problem = f'{peer.name} (census carries no {what} list)'
        if problem:
            unknown.append(problem)
            continue
        rows += [(peer.name, r) for r in found]
    return rows, unknown
