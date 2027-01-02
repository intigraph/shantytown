"""Advisory plate capacity; assignments require no local capacity lock."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timezone
import json
import sys

from .item_status import KNOWN_STATUSES, NONTERMINAL, REVIEW_WAITS
from .inbox import legacy_inbox_enabled, is_anchor, is_board_message, is_ops_record, _deferred_until_is_future
from .ask_visibility import is_ask, label_names
from .seeds_gates import describe

MAX_ACTIVE = 10
ACTIVE = frozenset({'open', 'hooked', 'in_progress', 'blocked'})


class CapacityUnknown(ValueError):
    pass


class PlateFull(ValueError):
    """Legacy exception type; capacity observations no longer raise it."""


def owner_name(owner):
    return (owner or '').strip().rstrip('/').rsplit('/', 1)[-1]


def real_work(row):
    """Count work the holder can perform, excluding delivery and human decisions.

    Match the producers' explicit labels and legacy title prefixes. A bug filed
    to repair an alarm remains work unless it carries a detector record marker.
    """
    title = (row.get('title') or '').lstrip()
    labels = label_names(row.get('labels'))
    return (not is_board_message(title, labels)
            and not is_ask(row)
            and not labels.intersection({'alarm', 'alerting', 'recurring-alarm'})
            and not (legacy_inbox_enabled() and labels.intersection({'inbox-body', 'mail'}))
            and not title.startswith(('Recurring alarm:', 'ALARM:', 'alert:'))
            and not is_anchor(labels)
            and not is_ops_record(row)
            and 'handoff' not in labels
            and not title.startswith('ANCHOR'))


def active(row, owner):
    return (owner_name(row.get('assignee')) == owner_name(owner)
            and row.get('status') in ACTIVE
            and not _deferred_until_is_future(row.get('defer_until'))
            and real_work(row)
            and not waiting_label(row))


def waiting_label(row):
    """Only explicit, structured waits free a slot; prose never does."""
    # blocker_kind is derived by readers and can outlive removed labels in a
    # proposed update. Only the candidate's labels prove an explicit wait.
    labels = label_names(row.get('labels'))
    return (any(label.startswith('parked:') for label in labels)
            or bool(labels & {'blocked:external', 'waiting-on:human'})
            or native_gate_wait(row))


def _utcnow():
    return datetime.now(timezone.utc)


def native_gate_wait(row):
    """Only a validated future native gate frees capacity; UNKNOWN keeps it.

    Seeds retains blocked status after lapse, so status alone cannot prove a
    wait. Read the lean ledger projection on both roster and fresh admission.
    Mixed external declarations need edge validation and remain conservative.
    """
    try:
        return (future_gate(row) is not None
                and json.loads(row['external_blocker_state'])['blockers'] == {})
    except ValueError:
        return False


def future_gate(row):
    """The latest gate still waiting for its recheck date, or None.

    Raises ValueError when the row carries a ledger this parser cannot prove.
    Resuming held work and hiding runnable work are both wrong answers, so the
    caller must be able to tell "no gate" from "gate state UNKNOWN".
    """
    raw = row.get('external_blocker_state')
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > 65536:
        raise ValueError('gate ledger exceeds bounded text shape')
    try:
        return _future_gate(json.loads(raw), row.get('id'))
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError) as error:
        raise ValueError(f'gate ledger unreadable: {error}') from error


def _future_gate(ledger, identifier):
    required = {'version', 'blockers', 'managed_status', 'generation', 'events'}
    if (not isinstance(ledger, dict) or not required <= ledger.keys()
            or ledger.keys() - required - {'gates'}
            or type(ledger['version']) is not int or ledger['version'] != 1
            or not isinstance(ledger['blockers'], dict)
            or type(ledger['managed_status']) is not bool
            or type(ledger['generation']) is not int or ledger['generation'] < 0
            or not isinstance(ledger['events'], list)
            or not isinstance(ledger.get('gates', []), list)):
        raise ValueError('unsupported ledger')
    event_ids = set()
    event_fields = {'event_id', 'issue_id', 'ready_generation', 'observed_at'}
    for event in ledger['events']:
        if (not isinstance(event, dict) or not event_fields <= event.keys()
                or event.keys() - event_fields - {'assignee', 'receipt'}
                or any(not isinstance(event[k], str)
                       for k in ('event_id', 'issue_id', 'observed_at'))
                or any(event.get(k) is not None and not isinstance(event[k], str)
                       for k in ('assignee', 'receipt'))):
            raise ValueError('unsupported event')
        generation = event['ready_generation']
        if (type(generation) is not int or not 0 <= generation <= ledger['generation']
                or event['issue_id'] != identifier
                or event['event_id'] != f"seeds:unlock:{identifier}:{generation}"
                or event['event_id'] in event_ids):
            raise ValueError('inconsistent event')
        event_ids.add(event['event_id'])
    latest, found = _utcnow(), None
    fields = {'who', 'reason', 'actor', 'created_at', 'recheck_at'}
    for gate in ledger.get('gates', []):
        if (not isinstance(gate, dict) or not fields <= gate.keys()
                or gate.keys() - fields - {'lapse_generation'}
                or any(not isinstance(gate[k], str) for k in fields)
                or not gate['who'].strip() or not gate['reason'].strip()):
            raise ValueError('incomplete gate')
        generation = gate.get('lapse_generation')
        if generation is not None and (type(generation) is not int
                or not 0 <= generation <= ledger['generation']):
            raise ValueError('inconsistent gate lapse')
        instant = gate['recheck_at']
        if len(instant) == 10:
            deadline = datetime.combine(date.fromisoformat(instant), datetime.min.time(), timezone.utc)
        else:
            deadline = datetime.fromisoformat(instant.replace('Z', '+00:00'))
            if deadline.tzinfo is None:
                raise ValueError('gate recheck lacks a timezone')
        if deadline > latest:
            latest, found = deadline, gate
    return found


def drop_gated(rows, log=None):
    """Rows the haul may serve: started items without a gate that still waits.

    The ready read applies gates to open items only. A started item never passes
    through it, so the haul served one again on every pass although its gate was
    weeks from its recheck. A row without a status comes from an in-progress
    listing. An unreadable gate leaves its item out by name, as an unreadable
    job record does: a wrong serve costs a full turn.
    """
    log = log or (lambda text: print(text, file=sys.stderr))
    free = []
    for row in rows:
        why = None
        if row.get('status', 'in_progress') == 'in_progress':
            try:
                gate = future_gate(row)
                why = gate and describe(gate)
            except ValueError as error:
                why = f'gate state UNKNOWN ({error})'
        if why:
            log(f"haul: {row.get('id')} left out: {why}")
        else:
            free.append(row)
    return free


def _external_dependencies(tracker, seen, owner, *, admission=False):
    reader = getattr(tracker, 'capacity_waiting_ids', None)
    if callable(reader):
        result = reader(owner, seen, admission=admission).exact()
        if not isinstance(result, set) or not result <= {r['id'] for r in seen}:
            raise ValueError('invalid external dependency evidence')
        return result
    # Legacy backends may already include positive open-blocker evidence.
    # Missing/unreadable dependencies keep their slot; never infer a wait.
    waiting = set()
    for row in seen:
        for identifier in row.get('open_blockers') or ():
            try:
                blocker = tracker.get(identifier)
            except Exception:  # UNKNOWN cannot free capacity
                continue
            if (blocker.status in NONTERMINAL
                    and owner_name(blocker.assignee) != owner_name(owner)):
                waiting.add(row['id'])
                break
    return waiting


def rows(tracker, owner, *, admission=False):
    """Only this owner's rows, complete across the configured stores."""
    from .files import FilesTracker
    from .beads import BeadsTracker, _bd_failure
    scoped = (getattr(tracker, 'capacity_admission_rows', None) if admission else None)
    scoped = scoped or getattr(tracker, 'capacity_rows', None)
    if callable(scoped):
        found = scoped(owner).exact()
        if any(not isinstance(row, dict) or not row.get('assignee')
               or owner_name(row['assignee']) != owner_name(owner) for row in found):
            raise ValueError('owner scope returned ambiguous ownership')
        return found
    if isinstance(tracker, FilesTracker):
        return [json.loads(p.read_text()) | asdict(tracker._read(p, p.stem))
                for p in tracker.root.glob('*.json')]
    if isinstance(tracker, BeadsTracker):
        found = {}
        for repo in tracker.repos or [None]:
            for name in dict.fromkeys((owner, owner_name(owner))):
                run = tracker._bd if repo == tracker.repo else lambda *args: tracker._bd_in(repo, *args)
                result = run('list', '--assignee', name, '--json', '--limit', '0')
                if result.returncode:
                    raise _bd_failure('plate capacity', result, tool=tracker._tool)
                payload = json.loads(result.stdout)
                values = payload.get('issues') if isinstance(payload, dict) else payload
                if not isinstance(values, list) or (isinstance(payload, dict) and
                        (payload.get('has_more') or payload.get('truncated'))):
                    raise ValueError('owner listing completeness unproven')
                for row in values:
                    if not isinstance(row, dict) or not row.get('id'):
                        raise ValueError('invalid owner assignment row')
                    found[repo, row['id']] = row
        return list(found.values())
    raise ValueError('tracker has no complete owner assignment reader')


def capacity_partition(tracker, owner, *, admission=False):
    source = {}
    try:
        seen = _rows_or_busy_snapshot(tracker, owner, admission=admission, source=source)
        for row in seen:
            if owner_name(row.get('assignee')) == owner_name(owner):
                if (not isinstance(row.get('id'), str) or not row['id']
                        or not isinstance(row.get('title'), str)
                        or row.get('status') not in KNOWN_STATUSES):
                    raise ValueError('owner assignment fields incomplete or unsupported')
        candidates = [row for row in seen if active(row, owner)]
        external = (_external_dependencies(tracker, candidates, owner, admission=admission)
                    if candidates else set())
        counted = [row for row in candidates if row['id'] not in external]
        waiting = [row for row in seen if real_work(row)
                   and owner_name(row.get('assignee')) == owner_name(owner)
                   and (row.get('status') in REVIEW_WAITS
                        or (row.get('status') in ACTIVE
                            and (waiting_label(row) or row['id'] in external)))]
    except Exception as error:
        if admission:
            _record_outcome('unknown_busy' if source.get('busy') else 'unknown_other', owner)
        raise CapacityUnknown(f'{owner_name(owner)} plate size UNKNOWN: {error}') from error
    if admission:
        _record_outcome(source.get('outcome', 'live'), owner)
    return counted, waiting


def counted_rows(tracker, owner, *, admission=False):
    return capacity_partition(tracker, owner, admission=admission)[0]


def _record_outcome(outcome, owner):
    """Durable admission outcome count (aegis-jve); never changes the decision."""
    try:
        from . import plate_outcomes
        plate_outcomes.record(outcome, owner_name(owner))
    except Exception:  # noqa: BLE001 - counting is best effort
        pass


def _rows_or_busy_snapshot(tracker, owner, *, admission=False, source=None):
    """Live rows; on a TRANSIENT busy failure only, a fresh labelled snapshot (aegis-jve).

    A complete live read is published for later busy moments. A failed read
    falls back ONLY when quipu signalled busy (408/429/503/timeout) and this host
    holds the same owner's rows from the same store at most MAX_AGE seconds old;
    every other failure re-raises and stays UNKNOWN.
    """
    from . import owner_snapshot
    ident = owner_snapshot.identity(tracker)
    name = owner_name(owner)
    try:
        seen = rows(tracker, owner, admission=admission)
    except Exception as error:
        busy = owner_snapshot.transient(error)
        if source is not None:
            source['busy'] = busy
        cached = owner_snapshot.fresh(ident, name) if busy else None
        if cached is None:
            raise
        snapshot, age = cached
        if source is not None:
            source['outcome'] = 'snapshot'
        print(f'plate capacity: quipu busy ({str(error)[:120]}); counted {name} '
              f'from snapshot age={age:.0f}s (max {owner_snapshot.MAX_AGE}s)', file=sys.stderr)
        return snapshot
    owner_snapshot.publish(ident, name, seen)
    return seen


def size(tracker, owner):
    return len(counted_rows(tracker, owner))


def ensure_room(tracker, owner, item=None, *, candidate=None):
    prospective = candidate if candidate is not None else (vars(item) if item is not None else {})
    if prospective and (not real_work(prospective) or waiting_label(prospective)):
        return
    # Resuming one's own haul consumes no new slot, even on an older overfull plate.
    if item is not None and active(vars(item), owner):
        return
    try:
        counted = counted_rows(tracker, owner, admission=True)
    except CapacityUnknown as error:
        print(f"plate capacity warning: {error}; assignment continues", file=sys.stderr)
        return
    count = len(counted)
    if count >= MAX_ACTIVE:
        identifiers = ','.join(sorted(row['id'] for row in counted))
        print(f'plate capacity warning: {owner_name(owner)} plate full ({count}/{MAX_ACTIVE}); '
              f'counted_ids=[{identifiers}]; assignment continues', file=sys.stderr)


def observed_size(tracker, owner):
    try:
        return size(tracker, owner)
    except CapacityUnknown:
        return None


def ensure_update_room(tracker, owner, current, candidate):
    """Admission follows slot membership, including delivery-to-work changes."""
    if active(candidate, owner) and not active(vars(current), owner):
        ensure_room(tracker, owner, current, candidate=candidate)


def guard_producers(tracker, notify):
    """Warn on new assignment without changing the requested mutation.

    Capacity observations are advisory. Backend write failures still propagate
    and are never retried by this wrapper.
    """
    if getattr(tracker, '_capacity_guarded', False):
        return tracker
    create, update = tracker.create, tracker.update

    def create_guarded(title, **fields):
        fields = {k: v for k, v in fields.items() if v is not None}
        owner = fields.get('assignee')
        if owner and active({'status': 'open', 'title': title} | fields, owner):
            ensure_room(tracker, owner, candidate={'status': 'open', 'title': title} | fields)
        return create(title, **fields)

    def update_guarded(item_id, **fields):
        proposed = {k: v for k, v in fields.items() if v is not None}
        if any(k in proposed for k in ('assignee', 'status', 'title', 'labels', 'defer_until')):
            try:
                current = getattr(tracker, 'capacity_read', tracker.get)(item_id)
                owner = proposed.get('assignee', current.assignee)
                if owner:
                    ensure_update_room(tracker, owner, current, vars(current) | proposed)
            except Exception as error:
                print(f'plate capacity warning: observation UNKNOWN ({type(error).__name__}); '
                      'update continues', file=sys.stderr)
        return update(item_id, **fields)

    tracker.create, tracker.update = create_guarded, update_guarded
    tracker._capacity_guarded = True
    return tracker
