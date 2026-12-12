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
