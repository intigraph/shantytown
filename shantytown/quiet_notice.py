"""Operational quiet-time transitions, separate from routine budget advice.

No detector, hold, quota or lifecycle mutation. Delivery failures remain pending,
except for ephemeral jobs, which settle with a receipt (see _settle_ephemeral).
"""
from __future__ import annotations

import fcntl
import json
import subprocess
import time
from pathlib import Path

from .files import write_json_atomic

LONG_HOLD_SECONDS = 1800
UNKNOWN_PROBES = 3
DELIVERY_SECONDS = 30
# Every hold/lift notice carries this, so its custody can be told apart from mail.
NOTICE_MARK = ' Re-check st fleet hold all --status before honouring hold notes;'


# How each quiet-time render begins (quiet_time.Status.render, gaming render).
_NOTICE_STARTS = ('GOVERNOR HOLD', 'QUIET-TIME HOLD LIFTED', 'QUIET-TIME HEAVY BUILDS HELD',
                  'quiet-time observation UNKNOWN', 'quiet-time detection off')


def is_notice(text):
    """A hold/lift notice tend itself typed: its own attribution, a quiet-time
    render, and the marker. Mail that merely quotes the marker is still mail."""
    from .attribution import ST_TEND, attribute
    prefix = attribute('', ST_TEND)
    if not text.startswith(prefix):
        return False
    body = text[len(prefix):]
    return body.startswith(_NOTICE_STARTS) and NOTICE_MARK in body


def _pending_reasons(data):
    """reason -> (count, oldest epoch) for every delivery still owed."""
    deferred = data.get('deferred') or {}
    since = data.get('since')
    out = {}
    for name in data.get('pending', []):
        entry = deferred.get(name) or {}
        # Journaled but not yet attempted (a crash between journal and push).
        reason = str(entry.get('reason', 'unattempted'))
        first = entry.get('first_deferred', since)
        count, oldest = out.get(reason, (0, None))
        if isinstance(first, (int, float)):
            oldest = first if oldest is None else min(oldest, first)
        out[reason] = (count + 1, oldest)
    if data.get('page_pending'):
        count, oldest = out.get('page', (0, None))
        out['page'] = (count + 1, since if isinstance(since, (int, float)) else oldest)
    return out


def metrics(root, *, now=None):
    """Pending operational delivery is visible to the normal alerting tier.

    The count alone fired twice for one slow busy-Codex confirmation with no
    way to tell a slow pane from a dead one, so the age and reason ride along."""
    now = time.time() if now is None else now
    path = Path(root)/'notify/quiet_time_delivery.json'
    try:
        data = json.loads(path.read_text())
        reasons = _pending_reasons(data)
    except FileNotFoundError:
        reasons = {}
    except (OSError, ValueError, TypeError, AttributeError):
        # Unreadable is not successful delivery. Its age is the last write we
        # can see, so an alert on age still fires while the ledger stays broken.
        try:
            written = path.stat().st_mtime
        except OSError:
            written = now
        reasons = {'unreadable': (1, written)}
    pending = sum(count for count, _ in reasons.values())
    starts = [oldest for _, oldest in reasons.values() if oldest is not None]
    oldest = max(0, int(now - min(starts))) if starts else 0
    from .deployment_values import metrics_prefix
    p = metrics_prefix(root)
    lines = [f'# TYPE {p}_quiet_time_notice_pending gauge',
             f'{p}_quiet_time_notice_pending {pending}',
             f'# HELP {p}_quiet_time_notice_pending_oldest_seconds Age of the oldest undelivered quiet-time notice.',
             f'# TYPE {p}_quiet_time_notice_pending_oldest_seconds gauge',
             f'{p}_quiet_time_notice_pending_oldest_seconds {oldest}',
             f'# TYPE {p}_quiet_time_notice_pending_by_reason gauge']
    lines += [f'{p}_quiet_time_notice_pending_by_reason{{reason="{reason}"}} {count}'
              for reason, (count, _) in sorted(reasons.items())]
    return '\n'.join(lines) + '\n'


def _settle_ephemeral(root, panes, name, message, reason):
    """A receipt that ends an ephemeral job's owed notice, or None to keep it pending.

    Jobs were journaled from their cards, and teardown removes the card, so an
    ended job's notice was deferred as no-card on every tick, forever: three of
    them held QuietTimeTransitionDeliveryPending up for over half an hour.
    Crew keep the retry; a job that is gone will never read its notice."""
    from . import ephemeral
    if not ephemeral.is_ephemeral_name(name):
        return None
    try:
        rec = ephemeral.read(root, name)
    except (OSError, ValueError):
        return None  # an unreadable ledger is not evidence the job ended
    if not isinstance(rec, dict) or rec.get('state') not in (
            ephemeral.LAUNCHING, ephemeral.LIVE, ephemeral.ENDING):
        return 'recipient-ended'
    if reason != 'no-card':
        return None  # a live job's pane is retried like crew
    # A live job without its card still reads the pane its launch named. One
    # try: a cardless job has no later path that would make a retry succeed.
    from .attribution import ST_TEND, attribute
    from .tmux import PaneNotAgent
    pane = f'st-{name}'
    try:
        if panes.exists(pane):
            panes.send(pane, attribute(message, ST_TEND))
            return 'delivered-pane'
    except PaneNotAgent:
        pass
    return 'skipped-no-card'


def _submission_target(reg, panes, name, now):
    """Keep the original process binding so a later session cannot prove this send."""
    if not callable(getattr(panes, 'observed_submission', None)):
        return None
    try:
        pane = reg.get(name).pane
        if not pane:
            return None
        session = panes.session_created(pane)
        runtime = panes.runtime_identity(pane)
    except (LookupError, AttributeError, OSError, ValueError, subprocess.SubprocessError):
        return None
    if session is not None and runtime:
        return dict(pane=pane, session=session, runtime=runtime, created=now)
    return None


def _submission_proven(panes, name, message, target):
    from .attribution import ST_TEND, attribute
    from .protocols import SubmissionObserved

    # Older deferrals have no process binding. Missing evidence is still pending.
    if not target:
        return False
    text = attribute(message, ST_TEND)
    try:
        pane = target['pane']
        proof = panes.observed_submission(pane, text, target['session'],
                                          target['created'], target['runtime'], name)
    except (LookupError, AttributeError, OSError, TypeError, ValueError, subprocess.SubprocessError):
        return False
    return isinstance(proof, SubmissionObserved) and proof.matches(pane, text)


def sweep(root, status, reg, panes, *, slowdown_unknown=False, now=None,
          push=None, page=None, log=print):
    from . import notify
    # Only the real pane push can say why it refused; an injected one is opaque.
    deadline = time.monotonic() + DELIVERY_SECONDS
    reasoned = push is None
    push = push or notify.push_to_own_pane
    page = page or notify.push_to_admin
    now = time.time() if now is None else now
    path = Path(root) / 'notify' / 'quiet_time_delivery.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            data = {}
            # Upgrade during a hold must still announce its first observed lift.
            legacy = path.with_name('gaming_hold.json')
            if legacy.exists():
                record = json.loads(legacy.read_text()).get('local', {})
                old_key = record.get('key') if isinstance(record, dict) else record
                if isinstance(old_key, str) and old_key.startswith('held:'):
                    data['legacy_held'] = old_key
        # A corrupt ledger must not silently erase undelivered recipients.
        if not isinstance(data, dict):
            raise ValueError('invalid quiet-time delivery ledger')
        reasons = tuple(getattr(status, 'reasons', ('gaming',) if status.held else ()))
        entries = getattr(status, 'entries', (('gaming', status),))
        unknown = any(value.state == 'unknown' for _, value in entries)
        builds = tuple(getattr(status, 'build_reasons', ()))
        # A builds-only hold is a transition crew must hear about (cargo will be
        # refused), and its end is a lift, but it never starts the long-hold page.
        key = ('held:' + ','.join(reasons) if status.held else
               'unknown' if status.state == 'unknown' else
               'builds:' + ','.join(builds) if builds else
               'clear')
        old = data.get('key', data.get('legacy_held'))
        # Keep the announced key through a brief outage so recovery isn't
        # mistaken for a lift. An upgraded ledger may already owe UNKNOWN.
        data['unknown_probes'] = (data.get('unknown_probes', 0) + 1
                                  if key == 'unknown' else 0)
        waiting = (key == 'unknown' and old != key
                   and data['unknown_probes'] < UNKNOWN_PROBES)
        if not waiting and (key != old or 'key' not in data):
            data['held_since'] = (data.get('held_since', now)
                                  if status.held and str(old).startswith('held:') else now)
            data['key'] = key
            data['since'] = now
            data['warned'] = False
            # Initial clear is no event. A real lift reaches every live pane,
            # including workers who only saw another worker's hold notes.
            if old is not None or status.held or key == 'unknown' or builds:
                cards = reg.all().exact()
                data['pending'] = sorted(c.name for c in cards
                                         if c.pane and panes.exists(c.pane))
                data['message'] = (status.render() + NOTICE_MARK +
                    ' an elapsed note is not current authority.')
                # A hold or lift notice describes state. Once the state moves
                # on, an earlier one still in a composer is wrong and blocks
                # every later send (aegis-185l: 3h and 10h). Supersede it, so it
                # is never resent; the next send clears it from an idle composer.
                from .attribution import ST_TEND, attribute
                from .delivery import supersede
                try:
                    supersede(getattr(panes, 'delivery_root', None) or root, is_notice,
                              keep=attribute(data['message'], ST_TEND))
                except OSError:
                    pass  # custody unreadable: the notice itself still goes out
            else:
                data['pending'] = []
            # A new notice owes a new delivery; an old deferral is not its age.
            data['deferred'] = {}
            data['receipts'] = {}
        # Administrator warnings follow detector health independently of
        # crew transitions. Do not re-page when the third probe arrives.
        if ((data.get('page_kind') == 'unknown' and not unknown)
                or (data.get('page_kind') == 'long' and not status.held)):
            data['page_pending'] = False
        if unknown and not data.get('unknown'):
            data['page_pending'] = True
            data['page_kind'] = 'unknown'
            data['page_message'] = 'quiet-time observation UNKNOWN; inspect scheduled probe and current hold status.'
        data['unknown'] = unknown
        if (status.held and now - data.get('held_since', now) >= LONG_HOLD_SECONDS
                and not data.get('warned')):
            data['page_pending'] = True
            data['page_kind'] = 'long'
            data['page_message'] = ('quiet-time hold has lasted at least 30 minutes;'
                                    ' verify the detector with the operator. Do not clear it automatically.')
        if slowdown_unknown and not data.get('slowdown_unknown'):
            data['page_pending'] = True
            data['page_kind'] = 'slowdown'
            data['page_message'] = ('quiet-time slowdown verification UNKNOWN;'
                                    ' detector state and scope provenance are separate. Inspect the probe journal.')
        data['slowdown_unknown'] = slowdown_unknown
        # Journal the pending event before any delivery; a crash cannot mark an
        # unsent event delivered. Pane arrival remains the caller's acceptance.
        write_json_atomic(path, data)
        sent = []
        if (data.get('page_pending') and time.monotonic() < deadline
                and page(reg, panes, data['page_message'])):
            data['page_pending'] = False
            if data.get('page_kind') == 'long':
                data['warned'] = True
            write_json_atomic(path, data)
        if waiting:
            return sent  # don't retry a stale hold or lift during uncertainty
        deferred = data.setdefault('deferred', {})
        for name in list(data.get('pending', [])):
            # Finish and journal an in-flight push before yielding the probe.
            if time.monotonic() >= deadline:
                break
            why = []
            entry = deferred.setdefault(name, {'first_deferred': now})
            if entry.get('reason') == 'submission-unverified':
                delivered = _submission_proven(panes, name, data['message'], entry.get('target'))
                why.append('submission-unverified')
            elif reasoned:
                # A restart between typing and saving the outcome must also
                # reconcile instead of typing the same transition again.
                entry['reason'] = 'submission-unverified'
                target = _submission_target(reg, panes, name, now)
                if target:
                    entry['target'] = target
                write_json_atomic(path, data)
                delivered = push(reg, panes, name, data['message'], deferred=why)
            else:
                delivered = push(reg, panes, name, data['message'])
            if delivered:
                data['pending'].remove(name)
                deferred.pop(name, None)
                write_json_atomic(path, data)
                sent.append(name)
                continue
            reason = why[-1] if why else 'not-delivered'
            settled = _settle_ephemeral(root, panes, name, data['message'], reason)
            if settled is not None:
                data['pending'].remove(name)
                deferred.pop(name, None)
                data.setdefault('receipts', {})[name] = {'reason': settled, 'at': now}
                write_json_atomic(path, data)
                if settled == 'delivered-pane':
                    sent.append(name)
                else:
                    log(f'quiet-time transition dropped: {name} ({settled})')
                continue
            # A slow busy-Codex confirmation kept this pending, and the pending
            # alert fired twice with nothing saying why: record when and why,
            # and say so on every retry.
            if reason != 'submission-unverified':
                entry.pop('target', None)
            entry['reason'] = reason
            # A slow refusal must not spend every probe's entire budget.
            data['pending'].remove(name)
            data['pending'].append(name)
            write_json_atomic(path, data)
            log(f'quiet-time transition deferred: {name} ({reason})')
        return sent
