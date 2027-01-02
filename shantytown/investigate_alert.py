"""Pure checks on a bound alert and a protected poller observation.

The caller must independently authenticate the owner and generation on each
check. Event data alone cannot establish either. No launch or board writes.
"""
import calendar
from datetime import datetime
import hashlib
import json

from .alert_triage_job import alert_input
from .actor_identity import IdentityError


def episode(identity):
    """The bridge episode, independent of item edits and poll time."""
    alert_input(identity)
    kind = identity['fingerprint_kind']
    if kind != 'escalation-bridge':
        raise IdentityError('bridge fingerprint required')
    # Strip insignificant zeros without collapsing sub-microsecond onsets.
    base, _, fraction = identity['onset_utc'][:-1].partition('.')
    fraction = fraction.rstrip('0')
    return kind, identity['fingerprint'], base + ('.' + fraction if fraction else '') + 'Z'


def episode_key(identity):
    """Name this controller's one reservation per episode.

    The producer's event ID scheme belongs to the producer. A local key keeps a
    second event ID for the same episode from reserving a second job here.
    """
    body = json.dumps(list(episode(identity)), separators=(',', ':'))
    return hashlib.sha256(('shantytown.alert-episode/v1\n' + body).encode()).hexdigest()


def eligible(identity, observation, *, now_ns, interval_ns):
    """Recheck a normalized generation at admission and again at dequeue.

    Times are UTC Unix nanoseconds. The observation must describe the unique
    active row matched across both sources. Missing negative flags are unknown.
    """
    if type(observation) is not dict:
        return False
    current = observation.get('identity')
    try:
        if episode(identity) != episode(current) or identity['item'] != current['item']:
            return False
    except IdentityError:
        return False
    if observation.get('sre_action') != 'investigate':
        return False
    if any(observation.get(k) is not True for k in
           ('complete', 'unique', 'firing', 'ack_known', 'owner_open')):
        return False
    if any(observation.get(k) is not False for k in
           ('acked', 'suppressed', 'adopted', 'test', 'canary')):
        return False
    seen = observation.get('observed_ns')
    deadline = observation.get('ack_deadline_ns')
    if any(type(t) is not int for t in (now_ns, interval_ns, seen, deadline)):
        return False
    start = _start_ns(identity)
    # A pre-deadline observation cannot age into evidence of a missed ACK.
    return (interval_ns > 0 and 0 <= now_ns - seen <= interval_ns
            and start < deadline < seen)


def _start_ns(identity):
    base, _, fraction = identity['onset_utc'][:-1].partition('.')
    start = calendar.timegm(datetime.fromisoformat(base).timetuple()) * 10**9
    return start + int(fraction.ljust(9, '0'))


REASON = 'investigate-unacked'


def parse_hint(event):
    """Validate a normalized job request. A hint never supplies live authority.

    The producer owns its event ID scheme and wire shape, so the ID is opaque
    here and the producer must send this normalized request.
    """
    import re
    if (set(event) != {'reason', 'job', 'alert_identity', 'revision', 'event_id'}
            or event['reason'] != REASON or event['job'] != 'triage'
            or type(event['revision']) is not int or not 0 < event['revision'] < 2**53
            or type(event['event_id']) is not str
            or not re.fullmatch(r'[0-9a-f]{64}', event['event_id'])):
        raise ValueError('invalid investigate alert envelope')
    try:
        episode(event['alert_identity'])
    except IdentityError as exc:
        raise ValueError('invalid investigate alert identity') from exc
    return event


SOURCE = 'chaski:investigate-alert'


def alert_ticket(ticket):
    """Recognize even a partially stripped alert before ordinary pool fallback."""
    recruit = ticket.get('recruit')
    return (ticket.get('source') == SOURCE or 'alert_event' in ticket or 'alert_drainer' in ticket
            or isinstance(recruit, dict) and recruit.get('source') == SOURCE
            or ticket.get('requester') == 'pool' and ticket.get('job') == 'triage'
            and isinstance(recruit, dict) and recruit.get('requester') == 'chaski'
            and not ticket.get('repo'))


def _verified_drainer(authenticate, role_of):
    from . import ephemeral as eph
    actor = authenticate(require_verified=True)
    eph.authority(actor, role_of, require_verified=True, admit=eph.JOB_MANAGERS)
    return actor


def build_ticket(event, *, authenticate, role_of, harness, priority, now):
    """Construct a ticket only. The caller owns the locked admission checks."""
    from . import ephemeral as eph
    from .recruit import REQUESTER
    parse_hint(event)
    actor = _verified_drainer(authenticate, role_of)
    req = eph.Request(job='triage', item=event['alert_identity']['item'],
                      harness=harness, request_id=event['event_id'])
    eph.validate(req)
    ticket = eph.ticket_for(req, harness=harness, priority=priority,
                            requester=REQUESTER, now=now)
    ticket.update(source=SOURCE, alert_event=event, alert_drainer=actor, request_id=req.request_id,
                  recruit={'requester': 'chaski', 'source': SOURCE})
    # Keep a separate snapshot so later queue mutation cannot rewrite intent.
    from copy import deepcopy
    return ticket, dict(event=deepcopy(event), drainer=actor, ticket_id=ticket['id'])


def verify_ticket(ticket, intent, *, authenticate, role_of):
    """The original protected intent must be read separately from the ticket."""
    from . import ephemeral as eph
    from .recruit import REQUESTER
    actor = _verified_drainer(authenticate, role_of)
    if not isinstance(intent, dict):
        raise eph.Refused('missing alert intent')
    try:
        event = parse_hint(intent['event'])
        parse_hint(ticket['alert_event'])
    except (KeyError, ValueError, TypeError):
        raise eph.Refused('invalid alert intent or ticket') from None
    if (ticket['alert_event'] != event or ticket.get('alert_drainer') != actor
            or intent.get('drainer') != actor or intent.get('ticket_id') != ticket.get('id')
            or ticket.get('source') != SOURCE or ticket.get('request_id') != event['event_id']
            or ticket.get('requester') != REQUESTER or ticket.get('job') != 'triage'
            or ticket.get('item') != event['alert_identity']['item']
            or ticket.get('recruit') != {'requester': 'chaski', 'source': SOURCE}
            or any(ticket.get(k) is not None for k in
                   ('repo', 'pr', 'head', 'checkout', 'despite_live', 'main_red_event',
                    'external_thread'))):
        raise eph.Refused('alert ticket does not match verified drainer and intent')
    return actor


def bind_request(req, ticket, intent, *, authenticate, role_of):
    """Bind a queued request before planning, preserving the launch authority."""
    from dataclasses import replace
    from . import ephemeral as eph

    verify_ticket(ticket, intent, authenticate=authenticate, role_of=role_of)
    if (req.job != 'triage' or req.item != ticket['item']
            or req.request_id not in (None, ticket['request_id'])
            or any(v is not None for v in (req.repo, req.pr, req.head, req.checkout))):
        raise eph.Refused('alert request conflicts with its ticket')
    return replace(req, request_id=ticket['request_id'])


def attribute_job(record, ticket, graph):
    """Carry verified ticket attribution and the proven board into the job."""
    from . import ephemeral as eph
    from .recruit import REQUESTER

    if (record.get('ticket') != ticket['id'] or record.get('job') != 'triage'
            or record.get('item') != ticket['item']
            or record.get('request_id') != ticket['request_id']
            or ticket.get('requester') != REQUESTER or ticket.get('source') != SOURCE
            or ticket.get('recruit') != {'requester': 'chaski', 'source': SOURCE}):
        raise eph.Refused('alert attribution conflicts with planned job')
    if type(graph) is not str or not graph:
        raise eph.Refused('alert board unproven')
    record.update(requester=REQUESTER, recruit=dict(ticket['recruit']), source=SOURCE,
                  alert_drainer=ticket['alert_drainer'], alert_event=ticket['alert_event'],
                  alert_graph=graph)


def _check_current(event, read_current):
    """Controller adapter returns an exact owner read and a protected generation."""
    from .ephemeral import Refused

    if read_current is None:
        raise Refused('alert evidence reader unavailable')
    owner, row, now_ns, interval_ns = read_current(event['alert_identity']['item'])
    identity = event['alert_identity']
    if (type(owner) is not dict or owner.get('item') != identity['item']
            or type(owner.get('revision')) is not int or owner['revision'] < event['revision']
            or owner.get('open') is not True or owner.get('reportable') is not True
            or type(owner.get('keeper')) is not str or not owner['keeper'].strip()
            or owner.get('assignee') != owner['keeper']
            or type(owner.get('graph')) is not str or not owner['graph']
            or type(row) is not dict or row.get('keeper') != owner['keeper']
            or not eligible(identity, row, now_ns=now_ns, interval_ns=interval_ns)):
        raise Refused('alert owner or observation no longer eligible')
    return owner['keeper'], owner['graph']


def _intent_bytes(ticket, keeper, graph):
    # Only lease fields may change across a claim or release. The graph pins
    # the board: another board can reuse the same item ID.
    frozen = {k: v for k, v in ticket.items()
              if k not in ('state', 'claimed_by', 'claimed_at', 'claim_id', 'recoveries', 'not_before',
                           'alert_checked_at', 'unknown', 'account_wait')}
    return json.dumps(dict(version=2, keeper=keeper, graph=graph, ticket=frozen),
                      sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def check_intent(root, ticket, *, authenticate, role_of, read_current, reserve=False):
    """Reserve once under the controller lock, or verify the exact reservation.

    The deployment must supply a private controller-owned directory under
    the trusted root. A crash leaving even a partial file holds this episode.
    Returns the intent with the board graph proven at admission.
    """
    from . import ephemeral as eph

    event = ticket.get('alert_event')
    intent = dict(event=event, drainer=ticket.get('alert_drainer'), ticket_id=ticket.get('id'))
    verify_ticket(ticket, intent, authenticate=authenticate, role_of=role_of)
    try:
        keeper, graph = _check_current(event, read_current)
        expected = _intent_bytes(ticket, keeper, graph)
        name = episode_key(event['alert_identity']) + '.json'
        _private_record(root, name, expected, reserve)
    except (OSError, ValueError, TypeError, KeyError, IdentityError) as exc:
        raise eph.Refused('cannot establish unique alert intent') from exc
    return dict(intent, graph=graph)


def _intent_directory(root):
    import os
    from . import ephemeral as eph

    directory = os.open(root / 'alert-intents', os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(directory)
        raise eph.Refused('unsafe alert intent directory')
    return directory


def _private_record(root, name, expected, reserve):
    import os
    import stat
    from . import ephemeral as eph

    try:
        directory = _intent_directory(root)
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL if reserve else os.O_RDONLY
            fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
            with os.fdopen(fd, 'wb' if reserve else 'rb') as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                    raise eph.Refused('unsafe alert intent file')
                if reserve:
                    stream.write(expected)
                    stream.flush()
                    os.fsync(fd)
                    os.fsync(directory)
                elif stream.read(len(expected) + 1) != expected:
                    raise eph.Refused('alert intent mismatch')
        finally:
            os.close(directory)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise eph.Refused('cannot establish unique alert intent') from exc


# A queued alert launches only from an alert drain that has just rechecked it.
# Without this bound, a ticket whose alert resolved and was never replayed kept
# its exclusive intent forever, and no later episode replay could be admitted.
RECHECK_TTL_S = 24 * 3600
# Admission reserves the intent before it takes the queue lock to enqueue. An
# intent younger than this may belong to a drain still between the two steps.
ORPHAN_INTENT_S = 3600


def stale_reason(ticket, item_state, now):
    """Why a queued alert ticket must be dropped, or None to keep it."""
    if item_state in ('closed', 'missing'):
        return f"item {ticket['item']} is {item_state}"
    checked = ticket.get('alert_checked_at') or ticket.get('enqueued_at') or 0
    if now - checked >= RECHECK_TTL_S:
        return f'no passing alert recheck for {RECHECK_TTL_S // 3600}h'
    return None


def release_intent(root, identity, *, ticket_id=None, now=None, older_than=None):
    """Free an episode's admission intent that no job holds.

    With `ticket_id`, only the intent written for that ticket is removed: the
    caller just dropped it. With `older_than`, the caller holds the ledger lock
    and found no ticket or job for the episode, so an intent that old was left
    by a crash between reservation and enqueue. Returns None when released,
    otherwise why the intent stays.
    """
    import os
    import stat

    key = episode_key(identity)
    try:
        directory = _intent_directory(root)
    except Exception as exc:  # noqa: BLE001 — an unproven directory keeps the hold
        return f'intent directory unproven ({type(exc).__name__})'
    try:
        try:
            os.stat(key + '.job.json', dir_fd=directory, follow_symlinks=False)
            return 'a job holds this episode'
        except FileNotFoundError:
            pass
        try:
            fd = os.open(key + '.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory)
        except FileNotFoundError:
            return 'no intent'
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid()):
                return 'unsafe intent file'
            if older_than is not None and (now - info.st_mtime) < older_than:
                return 'intent may still be enqueuing'
            if ticket_id is not None:
                try:
                    owner = json.loads(stream.read(4_194_305))['ticket']['id']
                except (ValueError, TypeError, KeyError):
                    return 'intent unreadable'
                if owner != ticket_id:
                    return 'intent belongs to another ticket'
        os.unlink(key + '.json', dir_fd=directory)
        os.fsync(directory)
        return None
    except OSError as exc:
        return f'intent release failed ({exc.strerror or type(exc).__name__})'
    finally:
        os.close(directory)


def job_identity(record):
    """Only the bound alert carrier may receive a triage report."""
    from . import ephemeral as eph

    try:
        event = parse_hint(record['alert_event'])
    except (KeyError, ValueError, TypeError):
        raise eph.Refused('invalid alert job episode') from None
    identity = event['alert_identity']
    if (record.get('source') != SOURCE or record.get('requester') != 'pool'
            or record.get('recruit') != {'requester': 'chaski', 'source': SOURCE}
            or record.get('job') != 'triage' or record.get('item') != identity['item']
            or record.get('request_id') != event['event_id']
            or not record.get('alert_drainer') or record.get('spawned_by') != record['alert_drainer']
            or type(record.get('alert_graph')) is not str or not record['alert_graph']
            or not record.get('ticket') or not eph.is_ephemeral_name(record.get('name') or '')
            or any(record.get(k) is not None for k in ('repo', 'pr', 'head', 'checkout'))):
        raise eph.Refused('unbound alert job')
    return identity


def check_job(root, record, *, reserve=False):
    """Permit one job per reservation, retaining the binding after teardown."""
    identity = job_identity(record)
    fields = ('name', 'ticket', 'alert_event', 'alert_drainer', 'alert_graph', 'harness',
              'request_id', 'item')
    expected = json.dumps({k: record[k] for k in fields}, sort_keys=True).encode()
    _private_record(root, episode_key(identity) + '.job.json', expected, reserve)


def check_ending(root, record):
    """Before a recovery, a reap or a teardown acts on a launch by its name.

    Its launcher may have left exactly because the record was not its own any
    more. Then nobody knows whose pane has that name, so a person has to look."""
    from .ephemeral import Refused
    if not alert_ticket(record):
        return
    try:
        check_job(root, record)
    except (Refused, KeyError, TypeError) as exc:
        raise Refused(f"alert job {record.get('name')} does not match its reservation; "
                      "nothing was stopped or removed") from exc


def check_board(root, record, tracker):
    """Every board write for an alert job must reach the board proven at admission."""
    from .ephemeral import Refused
    check_job(root, record)
    try:
        graph = tracker.prove_store().graph
    except Exception as exc:
        raise Refused('alert evidence board unproven') from exc
    if type(graph) is not str or graph != record['alert_graph']:
        raise Refused('alert evidence board changed since admission')
    return tracker


def bound_triage(request):
    """A non-PR triage digest must never fall through to ordinary jobs credentials."""
    return (request.get('job') == 'triage' and request.get('request_id') is not None
            and not request.get('repo') and request.get('pr') is None)


def verify_slot(spec, record=None):
    """Match the immutable slot to the frozen prompt and controller record.

    The native helper runs without reading controller-owned paths as root.
    Its caller verifies the private job reservation separately in for_card.
    """
    from .alert_triage_job import frozen_prompt
    request = spec['request']
    prompt = spec['argv'][-1]
    marker = '\nFROZEN ALERT INPUT:\n'
    if not bound_triage(request) and marker not in prompt:
        if record is not None and (alert_ticket(record) or bound_triage(record)):
            raise IdentityError('missing alert launch binding')
        return False
    try:
        identity = json.loads(prompt.split(marker, 1)[1])
        episode(identity)
        if (not bound_triage(request) or prompt != frozen_prompt(identity, spec.get("harness"))
                or not isinstance(request['request_id'], str)
                or request['item'] != identity['item']
                or any(request.get(k) is not None for k in ('repo', 'pr', 'head', 'checkout'))
                or spec.get('review') is not None):
            raise IdentityError('alert slot scope mismatch')
        # The opaque request ID is bound to this episode only by the record.
        if record is not None and (job_identity(record) != identity
                                   or record['request_id'] != request['request_id']
                                   or record['name'] != spec['principal']
                                   or record['harness'] != spec['harness']):
            raise IdentityError('alert slot job mismatch')
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise IdentityError('invalid alert launch binding') from exc
    return True


def _generation(path):
    import os
    import stat
    from .ephemeral import Refused

    # The controller root is trusted. Pin the opened inode across atomic refreshes.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022):
            raise Refused('unsafe alert generation')
        raw = stream.read(4_194_305)
    if len(raw) > 4_194_304:
        raise Refused('oversized alert generation')
    return json.loads(raw)


def current_reader(root, tracker, event):
    """Re-read both sources for every intent check, including after a queue wait."""
    import time
    from .ephemeral import Refused
    from .work_item import exact

    def current(item):
        try:
            graph = tracker.prove_store().graph
            owner = exact(tracker, item)
            snapshot = _generation(root / 'investigate-alert.json')
            if (not graph or snapshot['graph'] != graph or snapshot['complete'] is not True
                    or type(snapshot['alerts']) is not list):
                raise Refused('incomplete alert generation or wrong board')
            identity = event['alert_identity']
            rows = {}
            for row in snapshot['alerts']:
                key = row['kind'], row['fingerprint']
                if key in rows:
                    raise Refused('ambiguous alert generation')
                rows[key] = row
            row = rows[identity['fingerprint_kind'], identity['fingerprint']]
            observed_identity = dict(identity, item=row['item'], onset_utc=row['startsAt'])
            window = row['ack_window_s']
            if (row['active'] is not True or type(window) is not int or window <= 0
                    or episode(observed_identity) != episode(identity)):
                raise Refused('inactive or changed alert episode')
            board = dict(item=owner.id, revision=owner.revision,
                         graph=graph,
                         open=owner.status == 'open', assignee=owner.assignee,
                         keeper=row['keeper'], reportable=bool(owner.issue_type)
                         and owner.issue_type != 'ops')
            observation = dict(row, identity=observed_identity, complete=True, unique=True,
                               owner_open=board['open'], ack_known=row['ack_state'] == 'known',
                               observed_ns=snapshot['observed_ns'],
                               ack_deadline_ns=_start_ns(identity) + window * 10**9)
            return board, observation, time.time_ns(), 600 * 10**9
        except Refused:
            raise
        except Exception as exc:
            raise Refused('cannot verify alert generation or owner') from exc

    return current
