"""One small receipt for each launch whose Codex submission was not verified.

A launch that fails this way is requeued, and the requeue removes its job ledger.
The diagnostic lived only in that ledger, so the failure could not be counted
afterwards: a count over ledgers read 20 of 20 verified while two launches that
never got their Enter were visible only in dropped tickets. The receipt has its own file,
written when the failure is observed, so no ledger removal can take it along.

A receipt holds only the fields built in `_receipt`: identities, times, sizes, and
the stage named by st itself. It must never gain the pane tail, prompt, error text
or anything else that came from a terminal. Receipts outlive the ledger and the
trace, so text kept here would escape the retention that governs those.

What became of the work is read from the ticket and ledgers on demand, not stored:
a stored copy would need every queue path to update it and would drift.

# arming: library; written by the launcher, pruned by the existing ephemeral reaper.
"""
import json
import os
from pathlib import Path
import re
import stat
import sys

MAX_AGE = 90 * 86400
MAX_COUNT = 1024
#: Five frames of 16 KiB, each byte escaped at worst sixfold, fit in this.
TRACE_READ_BYTES = 1024 * 1024
_FILE = re.compile(r'(eph-[a-z]+-[a-z0-9]+(?:-[0-9]+)?)\.([0-9]{1,16})\.json\Z')
_TICKET_REASON = 'startup delivery failed (PaneSubmissionUnverified: '


def directory(root) -> Path:
    return Path(root) / 'ephemeral' / 'launch-failures'


def classify(message, trace_stages=()):
    """(stage, was Enter sent) from st's own wording and the trace's stage names.

    A trace that shows the key outranks the wording: entering copy-mode during the
    key retry raises the "no Enter" text although the first Enter was sent. A trace
    without the key proves nothing, because storing a frame can fail. Wording not
    listed here is unknown, never a guess."""
    message = message or ''
    if 'enter-sent' in trace_stages:
        return 'after-enter', True
    if 'nothing typed' in message or 'nothing added' in message:
        return 'before-typing', False
    if 'before initial submission' in message:
        return 'before-enter', False
    if 'Codex submission in ' in message or 'Codex queued input in ' in message:
        return 'after-enter', True
    return 'unknown', None


def _trace(root, name, spawned):
    """(file name, stage names) of this launch's trace; (None, ()) without one.

    Job names are reused, so a file last written before this launch began belongs
    to an earlier job. Only stage names leave the file, never a screen."""
    if not spawned:
        return None, ()  # nothing says which job of this name a trace belongs to
    found = []
    for path in (Path(root) / 'ephemeral').glob(f'{name}.submission-*.jsonl'):
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_mtime >= spawned:
            found.append((info.st_mtime, path))
    if not found:
        return None, ()
    path = max(found)[1]
    stages = []
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            lines = stream.read(TRACE_READ_BYTES).splitlines()
        for line in lines:
            stages.append(json.loads(line).get('stage'))
    except (OSError, ValueError, AttributeError):
        pass  # the stages read so far still count
    return path.name, tuple(stages)


def _receipt(root, rec, diagnostic, error, now):
    spawned = rec['spawned_at']
    trace, stages = _trace(root, rec['name'], spawned)
    stage, enter = classify(str(error) if error is not None else '', stages)
    return {
        'schema': 1, 'name': rec['name'], 'job': rec.get('job'), 'item': rec.get('item'),
        'harness': rec.get('harness'), 'attempt': rec.get('attempt', 1),
        'ticket': rec.get('ticket'), 'requeued': False,
        'spawned_at': spawned, 'observed_at': now,
        'ms_since_spawn': diagnostic.get('ms_since_spawn'),
        'stage': stage, 'enter_sent': enter,
        'readiness_marker_seen': diagnostic.get('readiness_marker_seen'),
        'prompt_bytes': diagnostic.get('prompt_bytes'),
        'capture_error': diagnostic.get('capture_error'), 'trace': trace,
    }


def record(root, rec, diagnostic, *, error=None, now) -> str:
    """Write the launch's receipt once and return its file name. Caller holds the
    ledger lock. The name is the launch itself, so seeing the same failure again
    keeps the first receipt: the first look is the closest to the failure."""
    from . import ephemeral as eph
    spawned = rec.get('spawned_at')
    if type(spawned) not in (int, float) or not spawned > 0:
        raise ValueError('launch time unknown')
    name = f"{rec['name']}.{int(spawned * 1000)}.json"
    if not _FILE.fullmatch(name):
        raise ValueError('invalid launch identity')
    path = directory(root) / name
    if not os.path.lexists(path):
        eph._write_record(root, path, _receipt(root, rec, diagnostic, error, now))
    return name


def requeued(root, rec, ticket_id, *, now) -> None:
    """Name the ticket that carries the work on, just before the ledger goes.

    Caller holds the ledger lock. A launch without this failure has nothing to
    link. Trouble here only warns: a receipt must never cost the job its ticket."""
    from . import ephemeral as eph
    diagnostic = rec.get('submission_unverified')
    if not isinstance(diagnostic, dict):
        return
    try:
        # A launch that failed under an older version has no receipt yet.
        path = directory(root) / record(root, rec, diagnostic, now=now)
        eph._write_record(root, path, dict(eph._read_record(root, path),
                                           ticket=ticket_id, requeued=True))
    except Exception as exc:  # noqa: BLE001
        print(f'  warning: launch failure receipt not linked to {ticket_id} '
              f'({type(exc).__name__})', file=sys.stderr)


def _tickets(root):
    """Every ticket still on disk, by id, with where it is."""
    from . import ephemeral as eph
    out = {}
    for where, place in (('queued', eph.queue_dir(root)),
                         ('cancelled', eph.removed_dir(root)),
                         ('dropped', eph.queue_dir(root) / 'dropped')):
        for path in place.glob(f'{eph.TICKET_PREFIX}*.json'):
            try:
                ticket = json.loads(path.read_text())
                out[ticket['id']] = (where, ticket)
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return out


def _ended(rec):
    verdict = (rec.get('result') or {}).get('verdict')
    return {'disposition': verdict or rec.get('state') or 'unknown', 'final_job': rec['name']}


def _disposition(row, jobs, tickets):
    """What became of the work: a later launch of the ticket, else the ticket."""
    if not row['requeued']:
        own = [r for r in jobs if r['name'] == row['name']
               and r.get('spawned_at') == row['spawned_at']]
        return _ended(own[0]) if own else {'disposition': 'unknown', 'final_job': None}
    later = [r for r in jobs if r.get('ticket') == row['ticket']
             and (r.get('spawned_at') or 0) > (row['spawned_at'] or 0)]
    if later:
        return _ended(max(later, key=lambda r: r['spawned_at']))
    where = tickets.get(row['ticket'], ('unknown', None))[0]
    return {'disposition': where, 'final_job': None}


def failures(root):
    """(one row per failed launch, oldest first; receipt files that did not read).

    Launches without a receipt still count once: a ledger that kept its diagnostic,
    and a ticket marked as a submission retry. That mark is set once per ticket, on
    its first unverified launch, so it stands for exactly one failure."""
    from . import ephemeral as eph
    rows, unreadable = [], []
    for path in sorted(directory(root).glob('*.json')):
        if not _FILE.fullmatch(path.name):
            continue
        try:
            row = eph._read_record(root, path)
            rows.append(dict(row, source='receipt', requeued=bool(row['requeued']),
                             ticket=row['ticket'], spawned_at=row['spawned_at'],
                             name=row['name'], stage=row['stage']))
        except (OSError, ValueError, KeyError, TypeError):
            unreadable.append(path.name)
    jobs = [r for r in eph.records(root, include_archive=True) if r.get('name')]
    tickets = _tickets(root)
    seen = {(r['name'], r['spawned_at']) for r in rows}
    for rec in jobs:
        diagnostic = rec.get('submission_unverified')
        if isinstance(diagnostic, dict) and (rec['name'], rec.get('spawned_at')) not in seen:
            spawned = rec.get('spawned_at')
            row = _receipt(root, dict(rec, spawned_at=spawned or 0), diagnostic, None, None)
            rows.append(dict(row, source='ledger', spawned_at=spawned))
    linked = {r['ticket'] for r in rows if r['requeued']}
    kept = {(r['name'], r.get('spawned_at')) for r in jobs}
    # A receipt that lost both its ledger and the link to its ticket. The ticket
    # still names the item: match them, or one failure would count twice.
    loose = [r for r in rows if not r['requeued'] and (r['name'], r['spawned_at']) not in kept]
    for tid, (_, ticket) in tickets.items():
        reason = str(ticket.get('last_reason') or '')
        if not ticket.get('submission_retry') or tid in linked:
            continue
        match = next((r for r in loose if r['ticket'] in (None, tid)
                      and (r.get('item'), r.get('job')) == (ticket.get('item'), ticket.get('job'))),
                     None)
        if match is not None:
            loose.remove(match)
            match.update(ticket=tid, requeued=True)
            continue
        stage, enter = classify(reason if reason.startswith(_TICKET_REASON) else '')
        # The failed job's name and times went with its ledger. The ticket's own
        # age orders the row; it is not a time of failure and is not shown as one.
        rows.append({'source': 'ticket', 'name': None, 'job': ticket.get('job'),
                     'item': ticket.get('item'), 'harness': ticket.get('harness'),
                     'attempt': ticket.get('attempt') or 1, 'ticket': tid, 'requeued': True,
                     'spawned_at': None, 'observed_at': None, 'ms_since_spawn': None,
                     'stage': stage, 'enter_sent': enter, 'readiness_marker_seen': None,
                     'prompt_bytes': None, 'capture_error': None, 'trace': None,
                     'ticket_enqueued_at': ticket.get('enqueued_at')})
    for row in rows:
        row.update(_disposition(row, jobs, tickets))
    rows.sort(key=lambda r: (r['spawned_at'] or r.get('ticket_enqueued_at') or 0, r['ticket'] or ''))
    return rows, unreadable


def render(rows, unreadable) -> list[str]:
    def known(value, yes='yes', no='no'):
        return 'unknown' if value is None else yes if value else no
    lines = []
    for r in rows:
        ms = r.get('ms_since_spawn')
        lines.append(
            f"{r['name'] or 'job name lost'}  {r.get('item')}  {r['stage']}  "
            f"Enter sent: {known(r.get('enter_sent'))}  "
            f"ready: {known(r.get('readiness_marker_seen'))}  "
            f"after: {'unknown' if ms is None else f'{ms / 1000:.1f}s'}  "
            f"ticket: {r['ticket'] or 'none'}  -> {r['disposition']}"
            + (f" ({r['final_job']})" if r['final_job'] and r['final_job'] != r['name'] else '')
            + ('' if r['source'] == 'receipt' else f"  [from the {r['source']}, no receipt]"))
    lines.append(f'{len(rows)} unverified startup(s) on record')
    if unreadable:
        lines.append(f'UNKNOWN: {len(unreadable)} receipt(s) did not read and are not '
                     f"counted: {', '.join(unreadable)}")
    return lines


def prune(root, *, now, dry_run=True, max_age=MAX_AGE, max_count=MAX_COUNT):
    """Names removed (or planned), oldest first. Caller holds the ledger lock.

    Age is the launch time in the file name, so nothing is opened. Only our own
    single-link regular files with an exact receipt name are touched."""
    found = []
    try:
        entries = list(os.scandir(directory(root)))
    except FileNotFoundError:
        return []
    for entry in entries:
        match = _FILE.fullmatch(entry.name)
        info = entry.stat(follow_symlinks=False)
        if (match and stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1):
            found.append((int(match[2]) / 1000, entry.name))
    found.sort()
    over = len(found) - max_count
    gone = [name for i, (at, name) in enumerate(found) if i < over or now - at > max_age]
    if not dry_run:
        for name in gone:
            (directory(root) / name).unlink(missing_ok=True)
    return gone
