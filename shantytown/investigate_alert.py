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


def episode_id(identity):
    """Hash the bridge episode independently of item edits and poll time."""
    alert_input(identity)
    kind = identity['fingerprint_kind']
    if kind != 'escalation-bridge':
        raise IdentityError('bridge fingerprint required')
    # Strip insignificant zeros without collapsing sub-microsecond onsets.
    base, _, fraction = identity['onset_utc'][:-1].partition('.')
    fraction = fraction.rstrip('0')
    onset = base + ('.' + fraction if fraction else '') + 'Z'
    body = json.dumps([kind, identity['fingerprint'], onset], separators=(',', ':'))
    return hashlib.sha256(('chaski.investigate-unacked/v1\n' + body).encode()).hexdigest()


def eligible(identity, request_id, observation, *, now_ns, interval_ns):
    """Recheck a normalized generation at admission and again at dequeue.

    Times are UTC Unix nanoseconds. The observation must describe the unique
    active row matched across both sources. Missing negative flags are unknown.
    """
    if type(observation) is not dict:
        return False
    current = observation.get('identity')
    try:
        if (episode_id(identity) != request_id or episode_id(current) != request_id
                or identity['item'] != current['item']):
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
    base, _, fraction = identity['onset_utc'][:-1].partition('.')
    start = calendar.timegm(datetime.fromisoformat(base).timetuple()) * 10**9
    start += int(fraction.ljust(9, '0'))
    # A pre-deadline observation cannot age into evidence of a missed ACK.
    return (interval_ns > 0 and 0 <= now_ns - seen <= interval_ns
            and start < deadline < seen)


REASON = 'investigate-unacked'


def parse_hint(event):
    """Validate only episode identity. A hint never supplies live authority."""
    if (set(event) != {'reason', 'job', 'alert_identity', 'revision', 'event_id'}
            or event['reason'] != REASON or event['job'] != 'triage'
            or type(event['revision']) is not int or not 0 < event['revision'] < 2**53):
        raise ValueError('invalid investigate alert envelope')
    try:
        expected = episode_id(event['alert_identity'])
    except IdentityError as exc:
        raise ValueError('invalid investigate alert identity') from exc
    if event['event_id'] != expected:
        raise ValueError('investigate alert episode mismatch')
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


def attribute_job(record, ticket):
    """Carry verified ticket attribution into the job counted by the metric."""
    from . import ephemeral as eph
    from .recruit import REQUESTER

    if (record.get('ticket') != ticket['id'] or record.get('job') != 'triage'
            or record.get('item') != ticket['item']
            or record.get('request_id') != ticket['request_id']
            or ticket.get('requester') != REQUESTER or ticket.get('source') != SOURCE
            or ticket.get('recruit') != {'requester': 'chaski', 'source': SOURCE}):
        raise eph.Refused('alert attribution conflicts with planned job')
    record.update(requester=REQUESTER, recruit=dict(ticket['recruit']), source=SOURCE,
                  alert_drainer=ticket['alert_drainer'], alert_event=ticket['alert_event'])


def _check_current(event, read_current):
    """Controller adapter returns an exact owner read and a protected generation."""
    from .ephemeral import Refused

    if read_current is None:
        raise Refused('alert evidence reader unavailable')
    owner, row, now_ns, interval_ns = read_current(event['alert_identity']['item'])
    identity = event['alert_identity']
    if (type(owner) is not dict or owner.get('item') != identity['item']
            or owner.get('episode') != event['event_id']
            or type(owner.get('revision')) is not int or owner['revision'] < event['revision']
            or owner.get('open') is not True or owner.get('reportable') is not True
            or type(owner.get('keeper')) is not str or not owner['keeper'].strip()
            or owner.get('assignee') != owner['keeper']
            or type(row) is not dict or row.get('keeper') != owner['keeper']
            or not eligible(identity, event['event_id'], row, now_ns=now_ns,
                            interval_ns=interval_ns)):
        raise Refused('alert owner or observation no longer eligible')
    return owner['keeper']


def _intent_bytes(ticket, keeper):
    # Only lease fields may change across a claim or release.
    frozen = {k: v for k, v in ticket.items()
              if k not in ('state', 'claimed_by', 'claimed_at', 'recoveries', 'not_before')}
    return json.dumps(dict(version=1, keeper=keeper, ticket=frozen),
                      sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def check_intent(root, ticket, *, authenticate, role_of, read_current, reserve=False):
    """Reserve once under the controller lock, or verify the exact reservation.

    The deployment must supply a private controller-owned directory under
    the trusted root. A crash leaving even a partial file holds this episode.
    """
    from . import ephemeral as eph

    event = ticket.get('alert_event')
    intent = dict(event=event, drainer=ticket.get('alert_drainer'), ticket_id=ticket.get('id'))
    verify_ticket(ticket, intent, authenticate=authenticate, role_of=role_of)
    try:
        keeper = _check_current(event, read_current)
        expected = _intent_bytes(ticket, keeper)
        name = event['event_id'] + '.json'
        _private_record(root, name, expected, reserve)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise eph.Refused('cannot establish unique alert intent') from exc
    return intent


def _private_record(root, name, expected, reserve):
    import os
    import stat
    from . import ephemeral as eph

    try:
        directory = os.open(root / 'alert-intents', os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise eph.Refused('unsafe alert intent directory')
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
            or not record.get('ticket') or not eph.is_ephemeral_name(record.get('name') or '')
            or any(record.get(k) is not None for k in ('repo', 'pr', 'head', 'checkout'))):
        raise eph.Refused('unbound alert job')
    return identity


def check_job(root, record, *, reserve=False):
    """Permit one job per reservation, retaining the binding after teardown."""
    job_identity(record)
    fields = ('name', 'ticket', 'alert_event', 'alert_drainer', 'harness', 'request_id', 'item')
    expected = json.dumps({k: record[k] for k in fields}, sort_keys=True).encode()
    _private_record(root, record['request_id'] + '.job.json', expected, reserve)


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
        if (not bound_triage(request) or prompt != frozen_prompt(identity)
                or request['request_id'] != episode_id(identity)
                or request['item'] != identity['item']
                or any(request.get(k) is not None for k in ('repo', 'pr', 'head', 'checkout'))
                or spec.get('review') is not None):
            raise IdentityError('alert slot scope mismatch')
        if record is not None and (job_identity(record) != identity
                                   or record['name'] != spec['principal']
                                   or record['harness'] != spec['harness']):
            raise IdentityError('alert slot job mismatch')
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise IdentityError('invalid alert launch binding') from exc
    return True
