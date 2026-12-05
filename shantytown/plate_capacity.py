"""Bounded assignment admission; a partial plate is never spare capacity."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import date, datetime, timezone
import fcntl
from functools import wraps
import hashlib
import json
import sys
import threading
from pathlib import Path

from .inbox import is_anchor, is_message, is_ops_record, _deferred_until_is_future
from .ask_visibility import is_ask, label_names

MAX_ACTIVE = 10
ACTIVE = frozenset({'open', 'hooked', 'in_progress', 'blocked'})


class CapacityUnknown(ValueError):
    pass


class PlateFull(ValueError):
    pass


def owner_name(owner):
    return (owner or '').strip().rstrip('/').rsplit('/', 1)[-1]


def real_work(row):
    """Count work the holder can perform, excluding delivery and human decisions.

    Match the producers' explicit labels and legacy title prefixes. A bug filed
    to repair an alarm remains work unless it carries a detector record marker.
    """
    title = (row.get('title') or '').lstrip()
    labels = label_names(row.get('labels'))
    return (not is_message(title)
            and not is_ask(row)
            and not labels.intersection({'inbox', 'inbox-body', 'mail', 'alarm', 'alerting', 'recurring-alarm'})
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


def native_gate_wait(row):
    """Only a validated future native gate frees capacity; UNKNOWN keeps it.

    Seeds retains blocked status after lapse, so status alone cannot prove a
    wait. Read the lean ledger projection on both roster and fresh admission.
    Mixed external declarations need edge validation and remain conservative.
    """
    raw = row.get('external_blocker_state')
    if not isinstance(raw, str) or len(raw) > 65536:
        return False
    try:
        ledger = json.loads(raw)
        required = {'version', 'blockers', 'managed_status', 'generation', 'events'}
        if (not isinstance(ledger, dict) or not required <= ledger.keys()
                or ledger.keys() - required - {'gates'}
                or type(ledger['version']) is not int or ledger['version'] != 1
                or ledger['blockers'] != {} or not isinstance(ledger['blockers'], dict)
                or type(ledger['managed_status']) is not bool
                or type(ledger['generation']) is not int or ledger['generation'] < 0
                or not isinstance(ledger['events'], list)
                or not isinstance(ledger.get('gates', []), list)):
            return False
        event_ids = set()
        event_fields = {'event_id', 'issue_id', 'ready_generation', 'observed_at'}
        for event in ledger['events']:
            if (not isinstance(event, dict) or not event_fields <= event.keys()
                    or event.keys() - event_fields - {'assignee', 'receipt'}
                    or any(not isinstance(event[k], str)
                           for k in ('event_id', 'issue_id', 'observed_at'))
                    or any(event.get(k) is not None and not isinstance(event[k], str)
                           for k in ('assignee', 'receipt'))):
                return False
            generation = event['ready_generation']
            if (type(generation) is not int or not 0 <= generation <= ledger['generation']
                    or event['issue_id'] != row.get('id')
                    or event['event_id'] != f"seeds:unlock:{row.get('id')}:{generation}"
                    or event['event_id'] in event_ids):
                return False
            event_ids.add(event['event_id'])
        future = False
        now = datetime.now(timezone.utc)
        fields = {'who', 'reason', 'actor', 'created_at', 'recheck_at'}
        for gate in ledger.get('gates', []):
            if (not isinstance(gate, dict) or not fields <= gate.keys()
                    or gate.keys() - fields - {'lapse_generation'}
                    or any(not isinstance(gate[k], str) for k in fields)
                    or not gate['who'].strip() or not gate['reason'].strip()):
                return False
            generation = gate.get('lapse_generation')
            if generation is not None and (type(generation) is not int
                    or not 0 <= generation <= ledger['generation']):
                return False
            instant = gate['recheck_at']
            if len(instant) == 10:
                deadline = datetime.combine(date.fromisoformat(instant), datetime.min.time(), timezone.utc)
            else:
                deadline = datetime.fromisoformat(instant.replace('Z', '+00:00'))
                if deadline.tzinfo is None:
                    return False
            future |= deadline > now
        return future
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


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
            if (blocker.status in ACTIVE | {'deferred'}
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
                        or row.get('status') not in ACTIVE | {'closed', 'tombstone', 'deferred'}):
                    raise ValueError('owner assignment fields incomplete or unsupported')
        candidates = [row for row in seen if active(row, owner)]
        external = (_external_dependencies(tracker, candidates, owner, admission=admission)
                    if candidates else set())
        counted = [row for row in candidates if row['id'] not in external]
        waiting = [row for row in seen if real_work(row)
                   and owner_name(row.get('assignee')) == owner_name(owner)
                   and row.get('status') in ACTIVE
                   and (waiting_label(row) or row['id'] in external)]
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
    counted = counted_rows(tracker, owner, admission=True)
    count = len(counted)
    if count >= MAX_ACTIVE:
        # Urgency changes queue order, not the number of slots a worker holds.
        identifiers = ','.join(sorted(row['id'] for row in counted))
        raise PlateFull(f'{owner_name(owner)} plate full ({count}/{MAX_ACTIVE}); '
                        f'counted_ids=[{identifiers}]; '
                        'new work stays unassigned in the pool')


def observed_size(tracker, owner):
    try:
        return size(tracker, owner)
    except CapacityUnknown:
        return None


def update_lock(tracker, current, fields, *, dry_run=False):
    """Only admission needs the host lock; progress on held work adds no slot.

    Job sandboxes cannot write the controller's runtime lock directory. Keep
    assignments and every possible new slot on the serialized crew path.
    """
    owner = fields.get('assignee', current.assignee)
    candidate = vars(current) | fields
    if ('assignee' not in fields
            and (not active(candidate, owner) or active(vars(current), owner))):
        return nullcontext()
    return assignment_lock(tracker, owner, dry_run=dry_run)


def ensure_update_room(tracker, owner, current, candidate):
    """Admission follows slot membership, including delivery-to-work changes."""
    if active(candidate, owner) and not active(vars(current), owner):
        ensure_room(tracker, owner, current, candidate=candidate)


_locks = threading.local()


def assignment_lock_dir(owner):
    """The owner's private lock directory.

    A sandbox writable root must be a directory: the job sandbox mounts its
    protected paths beneath every writable root, which fails on a plain file.
    Each owner gets its own directory, so granting it exposes no other owner's
    lock.
    """
    key = hashlib.sha256(owner_name(owner).encode()).hexdigest()
    return Path.home() / '.local/state/shantytown/plate-capacity' / key


def assignment_lock_path(owner):
    """One stable inode per owner, shared by controller and sandboxed writers."""
    return assignment_lock_dir(owner) / 'lock'


@contextmanager
def assignment_lock(tracker, owner, *, dry_run=False):
    """Serialize cooperating writers on this host, including separate st processes.

    Remote hosts still need an atomic backend admission contract. This lock does
    not claim to serialize writers on another host or direct tracker commands.
    """
    if dry_run:
        yield
        return
    # Owner-global locally: different commands/cwds/backend wrappers must not
    # acquire different locks for the same worker on the same board.
    key = hashlib.sha256(owner_name(owner).encode()).hexdigest()
    held = getattr(_locks, 'held', set())
    if key in held:
        yield
        return
    path = assignment_lock_path(owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        _locks.held = held | {key}
        try:
            yield
        finally:
            _locks.held = held
            fcntl.flock(handle, fcntl.LOCK_UN)


def serialized_dispatch(method):
    @wraps(method)
    def guarded(self, item_id, agent_name, *args, **kwargs):
        dry_run = kwargs.get('dry_run', args[0] if args else False)
        with assignment_lock(self.tracker, agent_name, dry_run=dry_run):
            return method(self, item_id, agent_name, *args, **kwargs)
    return guarded


def guard_producers(tracker, notify):
    """Guard every create/update producer using this tracker instance.

    Keep the real backend object (and its isinstance/read contracts). Full new
    work is retained in the pool; existing ownership is never stolen. Notification
    failure is reported after the mutation and must never trigger a create retry.
    This host lock serializes cooperating producers, not arbitrary remote SDKs.
    """
    if getattr(tracker, '_capacity_guarded', False):
        return tracker
    create, update = tracker.create, tracker.update

    def inform(owner, item_id):
        try:
            notify(owner, item_id)
        except Exception as error:
            import warnings
            warnings.warn(f'capacity: {item_id} retained in pool; lead notice UNKNOWN: {type(error).__name__}')

    def create_guarded(title, **fields):
        fields = {k: v for k, v in fields.items() if v is not None}
        owner = fields.get('assignee')
        if not owner or not active({'status':'open'} | fields | {'title':title}, owner):
            return create(title, **fields)
        with assignment_lock(tracker, owner):
            full = False
            try:
                ensure_room(tracker, owner, candidate={'status': 'open', 'title': title} | fields)
            except PlateFull:
                fields['assignee'] = None
                full = True
            item = create(title, **fields)  # exactly one write; UNKNOWN propagates
            if full:
                inform(owner, item.id)
            return item

    def update_guarded(item_id, **fields):
        # Backends ignore None, while an empty value explicitly clears a field.
        proposed = {k: v for k, v in fields.items() if v is not None}
        if not any(k in proposed for k in ('assignee', 'status', 'title', 'labels', 'defer_until')):
            return update(item_id, **fields)
        # Capacity needs exact seed fields, not historical comments or reverse
        # dependencies. Keep two fresh observations and the owner lock; only
        # use the bounded field reader when the backend provides it.
        read = getattr(tracker, 'capacity_read', tracker.get)
        previous = read(item_id)
        owner = proposed.get('assignee', previous.assignee)
        if not owner:
            return update(item_id, **fields)
        with update_lock(tracker, previous, proposed):
            current = read(item_id)
            if 'assignee' not in proposed and current.assignee != previous.assignee:
                raise CapacityUnknown('owner changed before producer admission')
            if 'assignee' not in proposed and active(vars(current), owner) != active(vars(previous), owner):
                raise CapacityUnknown('slot membership changed before producer admission')
            if active(vars(current) | proposed, owner):
                try:
                    ensure_update_room(tracker, owner, current, vars(current) | proposed)
                except PlateFull:
                    # Do not move somebody else's work to the pool or another owner.
                    if current.assignee:
                        raise
                    fields['assignee'] = ''
                    fields['status'] = 'open'
                    update(item_id, **fields)
                    inform(owner, item_id)
                    return
            return update(item_id, **fields)

    tracker.create, tracker.update = create_guarded, update_guarded
    tracker._capacity_guarded = True
    return tracker
