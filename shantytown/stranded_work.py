"""Confirmed stopped owners, persistent attention and revision-fenced release.

# arming: library; opt-in existing fleet-tend sweep, never a second timer.

Lease expiry is not process death. Callers supply a complete board/card census
and checked process evidence. Release is separately admitted, off by default.
"""
from __future__ import annotations

from .ask_visibility import is_ask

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


def owner(row):
    return (row.get('assignee') or '').rsplit('/', 1)[-1]


def _decision_title(row):
    """An 'ASK ...' or 'DESK: ...' title marks a decision held for a person."""
    import re
    return bool(re.match(r'\s*(ASK|DESK)\b', str(row.get('title', '')), re.IGNORECASE))


def eligible(row, *, operator_stopped=False):
    """Malformed parking metadata refuses release rather than ending a hold."""
    from .operator_labels import needs_labels
    labels = row.get('labels') or []
    needs = needs_labels()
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
                        or label in {'inbox', 'desk', 'decision-needed'} | needs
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
             priority_tiered=False, census=None):
        """One complete, bounded snapshot; no retries or ownership guesses.

        read/release are revision-aware adapter seams, NOT generic update.
        notify uses the existing keyed inbox. A pending/unknown remote intent
        is never submitted again, even if this process died before its reply.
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
        start = clock()
        deadline, intents = start + budget, 0
        # A recorded operator stop with proven process absence releases a whole
        # owner's work in ONE pass (aegis-byt): one keyed notice per owner and
        # stop generation, and a separate release cap. Under the inferred-class
        # bounds (two intents per item, four per pass) 32 items took 16 passes.
        operator_deadline, operator_releases, operator_notices = start + operator_budget, 0, 0
        owner_notices = {}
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
                result.extend(self._reconcile(data, read, now))
            def save():
                write_json_atomic(self.root / 'attention.json', data)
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
            for identity, row in ordered:
                if clock() >= deadline and not operator_release_only:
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
                if operator_stopped and owner_notices.get(marker) == 'delivered':
                    previous.update(notice='delivered', recipient=owner_notices[marker + ':to'])
                elif operator_stopped and previous['notice'] == 'unknown':
                    # Keyed delivery is idempotent: re-reading by key never sends twice.
                    previous['notice'] = 'pending'
                if previous['notice'] == 'pending':
                    exhausted = (operator_notices >= max_operator_notices
                                 or clock() >= operator_deadline) if operator_stopped else (
                                 intents >= max_intents or clock() >= deadline)
                    if exhausted:
                        result.append((identity, 'attention retained; intent budget exhausted'))
                        continue
                    save()  # Attention survives even a refused/unknown lead route.
                    try:
                        destination = recipient(name, cards)
                    except (ValueError, LookupError):
                        result.append((identity, 'administrator route UNKNOWN; no release'))
                        continue
                    body = (f'{marker} ERROR owner {name} operator-stopped; its assigned '
                            f'work returns to the pool (assignee cleared, in_progress->open, '
                            f'deferrals kept). Ledger {self.root / "attention.json"}; '
                            f'checkpoint/trees retained.') if operator_stopped else (
                            f'{marker} ERROR {identity}: owner {name} {state}; '
                            f'down since {previous["down_since"]}. Persistent attention '
                            f'{self.root / "attention.json"}; checkpoint/trees retained.')
                    # Receipt readers match bodies that START with the marker; an
                    # 'ERROR ' prefix made every notice read back UNKNOWN, and an
                    # UNKNOWN notice refuses release forever (aegis-byt).
                    if len(body.encode()) > 480:
                        raise ValueError('stranded-owner pointer exceeds inbox bound')
                    previous.update(notice='attempting', recipient=destination)
                    save()
                    if operator_stopped:
                        operator_notices += 1
                    else:
                        intents += 1
                    try:
                        notify(destination, body, marker)
                        previous['notice'] = 'delivered'
                        if operator_stopped:
                            owner_notices[marker] = 'delivered'
                            owner_notices[marker + ':to'] = destination
                    except Exception:
                        previous['notice'] = 'unknown'
                    save()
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
                if (operator_releases >= max_operator_releases or clock() >= operator_deadline
                        if operator_stopped else intents >= max_intents or clock() >= deadline):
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
                    try:
                        outcome = (release(current, comment, operator_stopped=True)
                                   if operator_stopped else release(current, comment))
                        if outcome not in {'released', 'conflict'}:
                            raise ValueError('release outcome unproven')
                        previous['release'] = outcome
                    except Exception:
                        previous['release'] = 'unknown'
                    journal[intent_key]['outcome'] = previous['release']
                    write_json_atomic(journal_path, journal)
                    save()
                    result.append((identity, 'release ' + previous['release']))
        return result

    def _reconcile(self, data, read, now, limit=20):
        """Settle earlier 'attempting'/'unknown' releases by exact read-back.

        The release CAS writes its preservation comment atomically, so that
        exact comment, byte for byte, proves the release committed. The item
        must also no longer belong to the stopped owner. It may since have
        been claimed by a live agent from the pool, which is the point of
        releasing it, so "no assignee" is NOT required (Muldoon, aegis-byt).
        Anything else (comment absent, still the stopped owner's, unreadable)
        stays unknown and keeps fencing. No write is made here.
        """
        path = self.root / 'release-intents.json'
        journal = json.loads(path.read_text()) if path.exists() else {}
        if not isinstance(journal, dict) or not callable(read):
            return []
        settled, reads = [], 0
        for marker, entry in sorted(journal.items()):
            if entry.get('outcome') not in {'attempting', 'unknown'} or reads >= limit:
                continue
            reads += 1
            try:
                current = read(entry['item'])
            except Exception:
                continue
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
