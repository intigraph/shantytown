"""Confirmed stopped owners, persistent attention and revision-fenced release.

# arming: library; opt-in existing fleet-tend sweep, never a second timer.

Lease expiry is not process death. Callers supply a complete board/card census
and checked process evidence. Release is separately admitted, off by default.
"""
from __future__ import annotations

from .ask_visibility import is_ask
from . import operator_policy

from contextlib import contextmanager, nullcontext
from datetime import datetime
import fcntl
import hashlib
import json
import math
from pathlib import Path
import time

from .files import write_json_atomic
from .inbox import is_deploy_operation, is_board_message, is_ops_record
from .owned_work import _agent, _time

T1 = T2 = 3600  # Legacy attention/library defaults; fleet release uses owner priority.
# An uncertain owner notice is resent at most this many times per stop
# generation. Unbounded resends of two undeliverable notices spent the whole
# pass budget every pass and starved a deliverable third record indefinitely.
MAX_NOTICE_ATTEMPTS = 3
# Read-backs have their own seconds, apart from sends and releases. On one
# shared 60s budget, two read-backs that each failed at a 30s client timeout
# left nothing for a third, deliverable owner on any pass.
READBACK_BUDGET = 60  # Uncertain notices, at most MAX_READBACKS per pass.
RECONCILE_BUDGET = 30  # Earlier releases whose outcome is unknown.
MAX_READBACKS = 20
_UNCERTAIN = frozenset({'attempting', 'unknown'})


def owner(row):
    return (row.get('assignee') or '').rsplit('/', 1)[-1]


def _decision_title(row):
    """An 'ASK ...' or 'DESK: ...' title marks a decision held for a person."""
    import re
    return bool(re.match(r'\s*(ASK|DESK)\b', str(row.get('title', '')), re.IGNORECASE))


def eligible(row, *, operator_stopped=False):
    """Malformed parking metadata refuses release rather than ending a hold."""
    labels = row.get('labels') or []
    # Deploy records are phase-CAS reservations, not crew capacity. Even a
    # drained-but-open record must retain its owner for the deploy census.
    if not isinstance(labels, list) or is_deploy_operation(row) or is_ops_record(row) or is_ask(row):
        return False
    if operator_stopped:
        # ASK/desk-class items are decisions held for a person, not capacity:
        # they stay with their owner and stay visible (Sattler, aegis-byt).
        return (row.get('status') in {'open', 'hooked', 'in_progress', 'blocked', 'deferred'}
                and bool(owner(row)) and not is_board_message(row.get('title', ''))
                and not is_ask(row)
                and not _decision_title(row)
                and type(row.get('priority')) is int and row['priority'] in range(5))
    return (row.get('status') in {'open', 'in_progress'}
            and bool(owner(row)) and not is_board_message(row.get('title', ''))
            and not _decision_title(row)
            and not row.get('defer_until') and not row.get('blocker_kind')
            and not any(str(label).startswith(('blocked:', 'deferred', 'parked'))
                        or operator_policy.normalize_label(str(label)) in {'inbox', 'desk', 'decision-needed'} | operator_policy.current().needs_labels
                        for label in labels)
            and type(row.get('priority')) is int and row['priority'] in range(5))


def release_threshold(rows, name):
    return 1800 if any(owner(r) == name and r["priority"] <= 1 for r in rows) else 14400


def resume_exempt(value, now):
    if value is None:
        return False
    # Unknown/malformed intent is a hold, never permission to pool work.
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp.tzinfo is None or stamp.timestamp() > now
    except (ValueError, TypeError, AttributeError):
        return True


class StrandedWork:
    def __init__(self, root):
        self.root = Path(root) / 'stranded-work'

    @contextmanager
    def locked(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.root / 'lock').open('a') as lock:
            # Another tend pass may be in a remote write: skip, never queue it.
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = self.root / 'attention.json'
            data = json.loads(path.read_text()) if path.exists() else {}
            yield data
            write_json_atomic(path, data)

    def snapshot(self):
        path = self.root / 'attention.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def preview(self, rows, cards, *, observe, now):
        """Read-only plan from the same measured generations and release policy.

        No notification, lock, checkpoint, intent journal or tracker mutation.
        This is a candidate plan, not admission to perform the CAS.
        """
        now = _time(now)
        if len(rows) > 5000 or len(cards) > 100 or len({r['id'] for r in rows}) != len(rows):
            raise ValueError('stranded-owner census exceeds bounds or duplicates identities')
        active = [r for r in rows if eligible(r, operator_stopped=True)]
        saved, result = self.snapshot(), []
        for row in active:
            name = owner(row)
            state = observe(name, cards.get(name))
            previous = saved.get(row['id'], {})
            threshold = release_threshold(active, name)
            same = (previous.get('active') and previous.get('owner') == name
                    and previous.get('generation') == state.get('generation'))
            age = now - previous['down_since'] if same else 0
            if state.get('state') != 'operator-stopped' or resume_exempt(state.get('resume_at'), now):
                result.append((row['id'], 'dry-run: no release; owner not admitted stopped class'))
            elif age < threshold:
                result.append((row['id'], f'dry-run: below threshold ({age:g}s/{threshold}s)'))
            else:
                result.append((row['id'], f'dry-run: would repool from {name} ({age:g}s/{threshold}s); CAS gates still required'))
        return result

    def tick(self, rows, cards, *, observe, recipient, notify, read, release,
             checkpoint, fence, now=None, release_admitted=False, t1=T1, t2=T2,
             budget=5, max_intents=4, clock=time.monotonic, operator_release_only=False,
             operator_budget=60, max_operator_releases=40, max_operator_notices=10,
             priority_tiered=False, census=None, confirm=None,
             max_notice_attempts=MAX_NOTICE_ATTEMPTS,
             readback_budget=READBACK_BUDGET, reconcile_budget=RECONCILE_BUDGET):
        """One complete, bounded snapshot; no retries or ownership guesses.

        read/release are revision-aware adapter seams, NOT generic update.
        notify uses the existing keyed inbox. A pending/unknown remote intent
        is never submitted again, even if this process died before its reply.
        An uncertain operator-stop notice is the one bounded exception: the
        keyed inbox makes a resend idempotent, so it is first read back through
        confirm (when given), then resent at most once per pass, after first
        deliveries had their turn. One marker is sent at most
        max_notice_attempts times in total, the first send included. Release
        still requires a proven delivery.

        Time spent on read-backs is not charged to the send and release
        budgets. Each budget stops new work, never a call in flight, so a pass
        starts its last remote call within reconcile_budget + readback_budget +
        operator_budget seconds plus one overrunning read per read budget.
        """
        now = _time(time.time() if now is None else now)
        if any(not math.isfinite(v) or v < 0 for v in (t1, t2)) or t2 < t1:
            raise ValueError('invalid stranded-owner deadlines')
        if not math.isfinite(budget) or not 0 < budget <= 30 or type(max_intents) is not int or not 0 < max_intents <= 4:
            raise ValueError('invalid stranded-owner pass bounds')
        if (not math.isfinite(operator_budget) or not 0 < operator_budget <= 120
                or type(max_operator_releases) is not int or not 0 < max_operator_releases <= 100
                or type(max_operator_notices) is not int or not 0 < max_operator_notices <= 20):
            raise ValueError('invalid operator-stop pass bounds')
        if any(not math.isfinite(v) or not 0 < v <= 120 for v in (readback_budget, reconcile_budget)):
            raise ValueError('invalid stranded-owner read-back bounds')
        if type(max_notice_attempts) is not int or not 0 < max_notice_attempts <= 10:
            raise ValueError('invalid stranded-owner notice retry bound')
        start = clock()
        intents = 0
        # A recorded operator stop with proven process absence releases a whole
        # owner's work in ONE pass (aegis-byt): one keyed notice per owner and
        # stop generation, and a separate release cap. Under the inferred-class
        # bounds (two intents per item, four per pass) 32 items took 16 passes.
        operator_releases, operator_notices = 0, 0
        # Per-pass outcome per marker, failures included: an owner marker
        # shared by several items is sent at most once in a pass.
        pass_notices = {}
        retries = {}
        self.last_pass = timing = dict(delivery_s=0.0, sends=0, readback_s=0.0, readbacks=0,
                                       readbacks_deferred=0, reconcile_s=0.0,
                                       release_s=0.0, retries_deferred=0)
        def spent():
            """Seconds charged to sends and releases: all but the read-backs."""
            return clock() - start - timing['readback_s'] - timing['reconcile_s']
        if len(rows) > 5000 or len(cards) > 100:
            raise ValueError('stranded-owner census exceeds bounds')
        if len({r['id'] for r in rows}) != len(rows):
            raise ValueError('duplicate work identities')
        seen = {r['id']: r for r in rows}
        active = {identity: r for identity, r in seen.items()
                  if eligible(r, operator_stopped=operator_release_only)}
        observations = {}
        result = []
        # A denied launch gets an in-memory observation only. Never reconcile
        # intents or advance the attention ledger on that path.
        if census is not None:
            census.update(self.snapshot())
        with (self.locked() if census is None else nullcontext(census)) as data:
            if census is None:
                result.extend(self._reconcile(data, read, now, clock=clock,
                                              budget=reconcile_budget, timing=timing))
            def save():
                write_json_atomic(self.root / 'attention.json', data)
            ledger = self._notice_ledger(now) if census is None else {}
            def save_ledger():
                write_json_atomic(self.root / 'notice-intents.json', ledger)
            def send(name, destination, body, marker, items):
                record = ledger.setdefault(marker, dict(owner=name, attempts=0))
                record.update(attempts=record.get('attempts', 0) + 1, last_attempt_at=now,
                              recipient=destination, outcome='attempting')
                for item in items:
                    item.update(notice='attempting', recipient=destination)
                save()
                save_ledger()
                began = clock()
                try:
                    notify(destination, body, marker)
                    outcome = 'delivered'
                except Exception:
                    outcome = 'unknown'
                timing['delivery_s'] += clock() - began
                timing['sends'] += 1
                record['outcome'] = outcome
                for item in items:
                    item['notice'] = outcome
                save()
                save_ledger()
                return outcome
            def read_back(name, destination, body, marker):
                """Exact keyed read-back; any failure leaves the notice UNKNOWN.

                None means this pass had no room to ask. That is not an
                answer, so the caller must not resend on it.
                """
                if not callable(confirm) or not destination:
                    return False
                if timing['readbacks'] >= MAX_READBACKS or timing['readback_s'] >= readback_budget:
                    timing['readbacks_deferred'] += 1
                    return None
                timing['readbacks'] += 1
                # Recorded first: a pass killed here must not ask the same
                # unanswered notice first again on every restart. A notice older
                # than this ledger gets an entry too, or it would keep first turn.
                ledger.setdefault(marker, dict(owner=name, attempts=0, recipient=destination,
                                               outcome='unknown'))['last_readback_at'] = now
                save_ledger()
                began = clock()
                try:
                    return confirm(destination, body, marker) is True
                except Exception:
                    return False
                finally:
                    timing['readback_s'] += clock() - began
            for identity, previous in data.items():
                if identity not in active:
                    row = seen.get(identity)
                    # A complete active/deferred projection can prove removal
                    # from scope. Malformed priority/labels cannot prove it.
                    if row is not None and (type(row.get('priority')) is not int
                            or not isinstance(row.get('labels') or [], list)):
                        previous.update(evidence='UNKNOWN', checked_at=now)
                    else:
                        previous.update(active=False, resolved_at=now)
            # Oldest observation first keeps coverage fair across capped passes.
            # Operator-stop release serves priority first (P0 before P4), so the
            # release cap can never leave ready P0/P1 work behind lower-priority
            # parked work (aegis-byt metric: 0 within one pass).
            ordered = sorted(active.items(), key=lambda pair: (
                (pair[1]['priority'] if operator_release_only
                 and type(pair[1].get('priority')) is int else 0),
                data.get(pair[0], {}).get('checked_at', -1), pair[0]))
            due, uncertain = [], {}
            for identity, row in ordered:
                if spent() >= budget and not operator_release_only:
                    result.append((identity, 'pass budget exhausted; remaining evidence unchanged'))
                    break
                name = _agent(owner(row))
                if name not in observations:
                    observations[name] = observe(name, cards.get(name))
                observation = observations[name]
                state = observation.get('state')
                if state not in {'live', 'down', 'missing', 'cycle-blocked', 'unknown', 'operator-stopped'}:
                    raise ValueError('invalid owner observation')
                operator_stopped = operator_release_only and state == 'operator-stopped'
                # Under the operator-only release policy, parked/deferred
                # work still needs attention for a positively down holder.
                # The release_due fence below remains operator-only.
                if not operator_stopped and not eligible(row, operator_stopped=operator_release_only):
                    if identity in data:
                        data[identity].update(active=False, release_due=False, resolved_at=now)
                    continue
                previous = data.get(identity, {})
                if previous and previous.get('owner') != name:
                    previous.update(active=False, resolved_at=now)
                if (state == 'live' or not operator_stopped and (
                        observation.get('intentional_stop') is True
                        or resume_exempt(observation.get('resume_at'), now))):
                    if previous:
                        previous.update(active=False, release_due=False, resolved_at=now)
                    continue
                if state == 'unknown':
                    if previous:
                        previous.update(evidence='UNKNOWN', release_due=False, checked_at=now)
                    result.append((identity, 'owner liveness UNKNOWN'))
                    continue
                generation = observation.get('generation')
                if not isinstance(generation, str) or not generation:
                    raise ValueError('owner generation unproven')
                same = (previous.get('owner') == name
                        and previous.get('generation') == generation
                        and previous.get('active') and previous.get('evidence') != 'UNKNOWN')
                if not same:
                    if previous and census is None:
                        archive = hashlib.sha256(json.dumps(previous, sort_keys=True).encode()).hexdigest()
                        write_json_atomic(self.root / (archive + '.json'), previous)
                    # First confirmed absence starts the clock. Item age and
                    # expired heartbeat are not a manufactured down-since.
                    previous = dict(owner=name, generation=generation, down_since=now,
                                    active=True, item=identity, notice='pending')
                    data[identity] = previous
                previous.update(checked_at=now, evidence=state)
                age = now - previous['down_since']
                threshold = release_threshold(active.values(), name)
                attention_due = operator_stopped or (age >= threshold if priority_tiered else age > t1)
                release_due = age >= threshold if priority_tiered else operator_stopped or age > t2
                previous['attention'] = attention_due
                previous['release_due'] = release_due and (operator_stopped or row['status'] == 'open')
                if operator_release_only and not operator_stopped:
                    previous['release_due'] = False
                if census is not None or not previous['attention']:
                    continue
                if operator_stopped:
                    # The stop generation already binds the stop record's identity.
                    key = hashlib.sha256(json.dumps([name, generation, 'operator-stopped'],
                          separators=(',', ':')).encode()).hexdigest()
                else:
                    key = hashlib.sha256(json.dumps([identity, name, generation,
                          previous['down_since']], separators=(',', ':')).encode()).hexdigest()
                marker = 'stranded-owner:' + key
                previous['marker'] = marker
                body = (f'{marker} ERROR owner {name} operator-stopped; its assigned '
                        f'work returns to the pool (assignee cleared, in_progress->open, '
                        f'deferrals kept). Ledger {self.root / "attention.json"}; '
                        f'checkpoint/trees retained.') if operator_stopped else (
                        f'{marker} ERROR {identity}: owner {name} {state}; '
                        f'down since {previous["down_since"]}. Persistent attention '
                        f'{self.root / "attention.json"}; checkpoint/trees retained.')
                # Receipt readers match bodies that START with the marker; an
                # 'ERROR ' prefix made every notice read back UNKNOWN, and an
                # UNKNOWN notice refuses release forever.
                if len(body.encode()) > 480:
                    raise ValueError('stranded-owner pointer exceeds inbox bound')
                due.append((identity, row, name, observation, operator_stopped, previous, marker, body))
                record = ledger.get(marker) or {}
                if (record.get('outcome') in _UNCERTAIN
                        or previous['notice'] in _UNCERTAIN and record.get('outcome') != 'delivered'):
                    uncertain.setdefault(marker, (
                        name, previous.get('recipient') or record.get('recipient'), body))
            # Read back before any send, least recently asked first: when the
            # read budget covers only some notices, the others go first next pass.
            def last_asked(marker):
                entry = ledger.get(marker, {})
                return entry.get('last_readback_at', entry.get('last_attempt_at', -1)), marker
            proofs = {marker: read_back(*uncertain[marker], marker)
                      for marker in sorted(uncertain, key=last_asked)}
            for identity, row, name, observation, operator_stopped, previous, marker, body in due:
                record = ledger.get(marker) or {}
                if previous['notice'] != 'delivered' and marker in pass_notices:
                    outcome, destination = pass_notices[marker]
                    previous.update(notice=outcome, recipient=destination)
                    if outcome == 'retry':
                        retries[marker]['items'].append((identity, previous))
                        previous['notice'] = 'unknown'
                elif previous['notice'] != 'delivered' and record.get('outcome') == 'delivered':
                    previous.update(notice='delivered', recipient=record.get('recipient'))
                elif previous['notice'] in _UNCERTAIN or record.get('outcome') in _UNCERTAIN:
                    destination = previous.get('recipient') or record.get('recipient')
                    if proofs.get(marker):
                        previous.update(notice='delivered', recipient=destination)
                        if marker in ledger:
                            ledger[marker]['outcome'] = 'delivered'
                            save_ledger()
                        pass_notices[marker] = ('delivered', destination)
                        result.append((identity, 'error delivery reconciled: delivered'))
                    else:
                        previous['notice'] = 'unknown'
                        if operator_stopped and proofs.get(marker) is None:
                            pass_notices[marker] = ('unknown', destination)
                            result.append((identity, 'error delivery UNKNOWN; read-back deferred, not resent'))
                        elif operator_stopped and record.get('attempts', 0) < max_notice_attempts:
                            # Resend after this pass's first deliveries, so an
                            # uncertain notice cannot spend their budget.
                            pass_notices[marker] = ('retry', destination)
                            retries[marker] = dict(name=name, body=body, items=[(identity, previous)])
                        elif operator_stopped:
                            pass_notices[marker] = ('unknown', destination)
                            result.append((identity, 'error delivery UNKNOWN; retry bound '
                                           f'{max_notice_attempts} reached, read-back only'))
                    save()
                if previous['notice'] == 'pending':
                    exhausted = (operator_notices >= max_operator_notices
                                 or spent() >= operator_budget) if operator_stopped else (
                                 intents >= max_intents or spent() >= budget)
                    if exhausted:
                        result.append((identity, 'attention retained; intent budget exhausted'))
                        continue
                    save()  # Attention survives even a refused/unknown lead route.
                    try:
                        destination = recipient(name, cards)
                    except (ValueError, LookupError):
                        result.append((identity, 'administrator route UNKNOWN; no release'))
                        continue
                    if operator_stopped:
                        operator_notices += 1
                    else:
                        intents += 1
                    outcome = send(name, destination, body, marker, [previous])
                    pass_notices[marker] = (outcome, destination)
                result.append((identity, 'needs attention'))
                if not release_admitted or not previous['release_due']:
                    continue
                if previous['notice'] != 'delivered':
                    result.append((identity, 'error delivery UNKNOWN; no release'))
                    continue
                if previous.get('release') in {'attempting', 'unknown', 'released'}:
                    result.append((identity, 'release ' + previous['release'] + '; read-back only'))
                    continue
                if self.unresolved_release(name):
                    result.append((identity, 'earlier release UNKNOWN; no new intent'))
                    continue
                if (operator_releases >= max_operator_releases or spent() >= operator_budget
                        if operator_stopped else intents >= max_intents or spent() >= budget):
                    result.append((identity, 'release due; pass budget exhausted'))
                    continue
                # The sanctioned launch/stop paths share this lock. Recheck
                # after checkpoint I/O; item CAS fences assignment/parking races.
                with fence(name):
                    preserved = checkpoint(name, cards.get(name))
                    if (not isinstance(preserved, dict)
                            or not all(isinstance(preserved.get(k), str) and preserved[k]
                                       for k in ('worktree', 'branch', 'checkpoint'))):
                        result.append((identity, 'checkpoint preservation UNKNOWN'))
                        continue
                    current = read(identity)
                    fresh = observe(name, cards.get(name))
                    if (fresh != observation or not eligible(current, operator_stopped=operator_stopped)
                            or current['status'] != row['status'] or owner(current) != name
                            or current['priority'] != row['priority']):
                        result.append((identity, 'changed evidence; no release'))
                        continue
                    comment = json.dumps(dict(marker=marker, original_owner=current['assignee'],
                        down_since=previous['down_since'], **preserved), sort_keys=True)
                    previous.update(release='attempting', preserved=preserved,
                                    attempted_revision=current.get('revision'))
                    save()
                    journal_path = self.root / 'release-intents.json'
                    journal = json.loads(journal_path.read_text()) if journal_path.exists() else {}
                    # One owner-level notice marker can cover many items, so the
                    # intent journal is keyed per item: never overwrite an audit entry.
                    intent_key = marker + ':' + identity
                    journal[intent_key] = dict(owner=name, item=identity, outcome='attempting',
                                           revision=current.get('revision'), comment=comment)
                    write_json_atomic(journal_path, journal)
                    if operator_stopped:
                        operator_releases += 1
                    else:
                        intents += 1
                    began = clock()
                    try:
                        outcome = (release(current, comment, operator_stopped=True)
                                   if operator_stopped else release(current, comment))
                        if outcome not in {'released', 'conflict'}:
                            raise ValueError('release outcome unproven')
                        previous['release'] = outcome
                    except Exception:
                        previous['release'] = 'unknown'
                    timing['release_s'] += clock() - began
                    journal[intent_key]['outcome'] = previous['release']
                    write_json_atomic(journal_path, journal)
                    save()
                    result.append((identity, 'release ' + previous['release']))
            # Bounded resends of uncertain notices, least recently attempted
            # first, so capped passes rotate across stuck markers. Release of
            # a now-delivered notice waits for the next pass's fresh checks.
            for marker, job in sorted(retries.items(), key=lambda pair: (
                    ledger.get(pair[0], {}).get('last_attempt_at', -1), pair[0])):
                identities = [identity for identity, _ in job['items']]
                if operator_notices >= max_operator_notices or spent() >= operator_budget:
                    timing['retries_deferred'] += 1
                    result.extend((identity, 'error delivery retry deferred; pass budget exhausted')
                                  for identity in identities)
                    continue
                try:
                    destination = recipient(job['name'], cards)
                except (ValueError, LookupError):
                    result.extend((identity, 'administrator route UNKNOWN; no release')
                                  for identity in identities)
                    continue
                operator_notices += 1
                outcome = send(job['name'], destination, job['body'], marker,
                               [item for _, item in job['items']])
                attempt = ledger[marker]['attempts']
                finding = ('error delivery retry delivered; release on a later pass'
                           if outcome == 'delivered' else
                           f'error delivery retry {attempt}/{max_notice_attempts} UNKNOWN; no release')
                result.extend((identity, finding) for identity in identities)
        return result

    def _notice_ledger(self, now, keep=7 * 86400):
        """Durable per-marker notice attempts; settled entries age out."""
        path = self.root / 'notice-intents.json'
        ledger = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(ledger, dict) or not all(isinstance(v, dict) for v in ledger.values()):
            raise ValueError('stranded notice ledger malformed')
        return {marker: entry for marker, entry in ledger.items()
                if entry.get('outcome') in _UNCERTAIN
                or not isinstance(entry.get('last_attempt_at'), (int, float))
                or now - entry['last_attempt_at'] < keep}

    def _reconcile(self, data, read, now, limit=20, *, clock=time.monotonic,
                   budget=RECONCILE_BUDGET, timing=None):
        """Settle earlier 'attempting'/'unknown' releases by exact read-back.

        The release CAS writes its preservation comment atomically, so that
        exact comment, byte for byte, proves the release committed. The item
        must also no longer belong to the stopped owner. It may since have
        been claimed by a live agent from the pool, which is the point of
        releasing it, so "no assignee" is NOT required (Muldoon, aegis-byt).
        Anything else (comment absent, still the stopped owner's, unreadable)
        stays unknown and keeps fencing. No board write is made here.

        Least recently read first, within budget seconds, so reads that keep
        failing cannot hide a later release that would settle.
        """
        path = self.root / 'release-intents.json'
        journal = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(journal, dict) or not callable(read):
            return []
        pending = [entry for _, entry in sorted(journal.items(), key=lambda pair: (
                       pair[1].get('last_read_at', -1), pair[0]))
                   if entry.get('outcome') in {'attempting', 'unknown'}]
        settled, timing = [], dict(reconcile_s=0.0) if timing is None else timing
        for entry in pending[:limit]:
            if timing['reconcile_s'] >= budget:
                break
            entry['last_read_at'] = now
            write_json_atomic(path, journal)
            began = clock()
            try:
                current = read(entry['item'])
            except Exception:
                continue
            finally:
                timing['reconcile_s'] += clock() - began
            comments = current.get('comments')
            if (owner(current) != entry.get('owner') and isinstance(comments, list)
                    and any(isinstance(c, dict) and c.get('text') == entry.get('comment')
                            for c in comments)):
                entry.update(outcome='released', reconciled_at=now)
                if entry['item'] in data:
                    data[entry['item']]['release'] = 'released'
                settled.append((entry['item'], 'release reconciled: released'))
        if settled:
            write_json_atomic(path, journal)
        return settled

    def unresolved_release(self, name):
        """An uncertain server commit must be reconciled before a new launch."""
        path = self.root / 'release-intents.json'
        journal = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(journal, dict):
            raise ValueError('stranded release journal malformed')
        if any(entry.get('owner') == name and entry.get('outcome') in {'attempting', 'unknown'}
               for entry in journal.values()):
            return True
        states = self.snapshot()
        if not isinstance(states, dict):
            raise ValueError('stranded attention ledger malformed')
        return any(entry.get('owner') == name
                   and entry.get('release') in {'attempting', 'unknown'}
                   for entry in states.values())
