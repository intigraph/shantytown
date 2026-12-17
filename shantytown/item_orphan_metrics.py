"""Report the existing sweep's item evidence; no new board query or detector."""
import math
from pathlib import Path

from .duties import _read
from .files import write_json_atomic
from .stranded_work import eligible, owner, release_threshold, resume_exempt


# A pass that crashed before record() left the same complete=false file that
# record() writes for a real gap, so an item projection failure was read as
# "record() decided incomplete" and chased through the wrong code. Each
# incomplete report now names its first cause; the metric is unchanged.
NOT_RECORDED = dict(kind='not-recorded')


def invalidate(root, now):
    path = Path(root) / 'stranded-work/orphans.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, dict(checked_at=now, complete=False, orphaned=0,
                                 incomplete=NOT_RECORDED))


def failed(root, error):
    """Name the exception class that stopped this pass before record().

    Only the placeholder invalidate() wrote is replaced: a failure after
    record() must not overwrite a census it already took. The class name
    alone is kept; messages can carry tracker or gateway detail.
    """
    path = Path(root) / 'stranded-work/orphans.json'
    try:
        report = _read(path)
    except (OSError, ValueError, TypeError):
        return
    if not isinstance(report, dict) or report.get('incomplete') != NOT_RECORDED:
        return
    report['incomplete'] = dict(kind='sweep-failed', error=type(error).__name__)
    try:
        write_json_atomic(path, report)
    except OSError:
        pass  # The placeholder still reads incomplete; the caller re-raises.


def record(root, rows, findings, results, *, observe, cards, now):
    """Count only fresh positive evidence; successful CAS readback wins.

    An unknown/conflicted release or changed owner generation cannot certify
    a count. A stale projection is never queried again by this reporter.
    """
    active = [row for row in rows if eligible(row, operator_stopped=True)]
    released = {ident for ident, state in results
                if state in {'release released', 'release reconciled: released'}}
    report = dict(checked_at=now, complete=True, orphaned=0)

    def incomplete(kind, **detail):
        # The first cause is kept: later ones are usually its consequences.
        if report['complete']:
            report['incomplete'] = dict(kind=kind, **detail)
        report['complete'] = False

    for row in rows:
        if not (type(row.get('priority')) is int and row['priority'] in range(5)
                and isinstance(row.get('labels') or [], list)):
            incomplete('malformed-row', item=row.get('id'))
            break
    observations, thresholds = {}, {}
    row, name = None, None
    try:
        for row in active:
            name = None
            if row['id'] in released:
                continue
            name = owner(row)
            if name not in observations:
                observations[name] = observe(name, cards.get(name))
                thresholds[name] = release_threshold(active, name)
            evidence = observations[name]
            state = evidence.get('state')
            if state == 'live':
                continue
            if state not in {'operator-stopped', 'down', 'missing', 'cycle-blocked'}:
                # observe() puts its reason ('card changed', 'owner is not
                # scoped to this host') in generation; name it with the owner.
                incomplete('owner-unknown', item=row['id'], owner=name, state=str(state),
                           detail=str(evidence.get('generation')))
                continue
            if state != 'operator-stopped' and (evidence.get('intentional_stop') is True
                                               or resume_exempt(evidence.get('resume_at'), now)):
                continue
            entry = findings.get(row['id'], {})
            since = entry.get('down_since')
            mismatch = next((field for field, bad in (
                ('checked_at', entry.get('checked_at') != now),
                ('owner', entry.get('owner') != name),
                ('generation', entry.get('generation') != evidence.get('generation')),
                ('evidence', entry.get('evidence') != state),
                ('active', entry.get('active') is not True),
                ('release', entry.get('release') in {'attempting', 'unknown', 'conflict'}),
                ('down_since', type(since) not in (int, float) or not math.isfinite(since)
                 or not 0 <= since <= now)) if bad), None)
            if mismatch:
                incomplete('finding-mismatch', item=row['id'], owner=name, field=mismatch)
                continue
            if now - since >= thresholds[name]:
                report['orphaned'] += 1
    except Exception as error:
        incomplete('exception', item=None if row is None else row.get('id'),
                   owner=name, error=type(error).__name__)
    write_json_atomic(Path(root) / 'stranded-work/orphans.json', report)


def metrics(root, *, now):
    try:
        report = _read(Path(root) / 'stranded-work/orphans.json')
        stamp = report['checked_at']
        ok = (report['complete'] is True and type(stamp) in (int, float)
              and math.isfinite(stamp) and 0 <= now - stamp <= 900
              and type(report['orphaned']) is int and report['orphaned'] >= 0)
    except (OSError, ValueError, TypeError, KeyError):
        report, stamp, ok = {}, now, False
    if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp > now:
        stamp, ok = now, False
    lines = [f'shantytown_item_census_complete {int(ok)}',
             f'shantytown_item_census_timestamp_seconds {stamp}']
    if ok:
        lines.append(f'shantytown_orphaned_work{{kind="items"}} {report["orphaned"]}')
    return '\n'.join(lines) + '\n'
