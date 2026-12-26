"""Deterministic action requests and prompt-idle stalls, independent of stops."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import shlex
import time

from .files import write_json_atomic

ACTION = re.compile(r'\b(apply|merge|review|build)\b', re.I)
ITEM = re.compile(r'\b[A-Za-z][A-Za-z0-9_]*-[A-Za-z0-9_.-]+\b')
DONE = re.compile(r'\b(applied|merged|reviewed|built|apply announce)\b', re.I)
# A lead who has not acted on a stall this long also escalates it to administrators.
ESCALATE_AFTER = 4 * 3600
STALL_AFTER = 900
NOTICE_INTERVAL = 3600
# Pane states in which an agent works through its inbox.
LIVE = frozenset({'busy', 'idle', 'saturated', 'queued'})
# The beads inbox stores a message in a 500-byte title; leave room for framing.
DIGEST_BYTES = 480


class Handoffs:
    def __init__(self, root):
        self.path = Path(root) / 'notify' / 'action_handoffs.json'

    @contextmanager
    def state(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                data = json.loads(self.path.read_text())
            except FileNotFoundError:
                data = {'pending': {}, 'idle': {}, 'sent': {}}
            yield data
            write_json_atomic(self.path, data)

    def observe(self, tracker, actor, body, *, target=None, item=None,
                comment=False, closed=False, now=None, names=()):
        if not actor:
            return
        now = time.time() if now is None else now
        # Require an exact envelope instruction so quoting a withdrawal in
        # ordinary discussion cannot cancel another request.
        withdrawal = re.fullmatch(r'withdrawn\s+(\S+)', body.strip(), re.I)
        if target and not comment and withdrawal:
            with self.state() as data:
                for key, row in list(data['pending'].items()):
                    if (row['item'] == withdrawal[1]
                            and {actor, target} == {row['requester'], row['target']}):
                        del data['pending'][key]
            return
        action = ACTION.search(body)
        # Hyphenated repository, group and tag names can look like held item IDs.
        subject = body
        if action and action[1].lower() == 'apply':
            subject = re.split(r'(?<!\S)--(?:repo|ref|limit|tags)\s+', body, maxsplit=1)[0]
        ids = [item] if item else sorted(set(ITEM.findall(subject)))
        if re.search(r"\b(?:do not|don't|never)\s+(?:apply|merge|review|build)\b", body, re.I):
            action = None
        if target is None and action:
            # Comments have no envelope recipient; require an explicit addressee.
            matches = [name for name in names if re.search(
                rf'(?:@{re.escape(name)}\b|\b{re.escape(name)}\s*:|'
                rf'\b(?:ask|waiting on)\s+{re.escape(name)}\b)', body, re.I)]
            target = matches[0] if len(matches) == 1 else None
        with self.state() as data:
            for ident in ids:
                for key, row in list(data['pending'].items()):
                    if row['item'] == ident and (closed or (
                            row['target'] == actor and (comment or DONE.search(body)))):
                        del data['pending'][key]
                if not action or not target or target == actor or DONE.search(body):
                    continue
                try:
                    held = tracker.get(ident)
                except LookupError:
                    continue
                if held.assignee != actor or held.status not in ('open', 'in_progress'):
                    continue
                key = json.dumps([ident, actor, target])
                ref = re.search(r'(?:!|#)\d+', body)
                url = re.search(r'https://github\.com/[^/]+/[^/]+/pull/(\d+)', body)
                reference = ref[0] if ref else ('#' + url[1] if url else '')
                kind = action[1].lower()
                if kind == 'apply':
                    fields = apply_bindings(body, ident) if len(ids) == 1 else {}
                else:
                    fields = bindings(body)
                previous = data['pending'].get(key)
                # A corrected scope must replace the old command without resetting the clock.
                if not previous or previous['action'] == kind == 'apply':
                    data['pending'][key] = dict(item=ident, requester=actor,
                        target=target, action=kind, since=previous['since'] if previous else now,
                        reference=reference, **fields)

    def sweep(self, agents, states, active, jobs, deliver, *, now=None, unread=None, retire=None,
              tracker=None, pull=None):
        """Armed by the normal tend sweep; delivery never enters the stop stream.

        One digest per recipient, routed to the stalled agent's lead. Fanning
        every (agent, item) pair to every administrator each hour left 259
        unread STALL notices in one admin inbox nobody drained; its bounded
        count then timed out and the bulk ack spiked the store. So a recipient
        that is not live, or still has our previous digest unread, is recorded
        undeliverable here and never sent another.

        `deliver(recipient, body, key)` returns the delivered message id;
        `unread(recipient, message_id)` answers True, False or None (cannot tell).
        """
        now = time.time() if now is None else now
        names = {a.name for a in agents}
        admins = [a.name for a in agents if a.role == 'administrator']
        rows = []
        with self.state() as data:
            # Per-(agent, item, hour) receipts belong to the retired fan-out.
            # Their ambiguous sends are not retried: each stall they described
            # is reported again below, through the drained-inbox checks.
            data.pop('sent', None)
            digests = data.setdefault('digest', {})
            undeliverable = data.setdefault('undeliverable', {})
            lines = {}
            gates = {}
            due = {}
            candidates = list(active)
            active_ids = {item['id'] for item in candidates}
            oldest = {}
            for row in data['pending'].values():
                key = row['requester'], row['item']
                oldest[key] = min(oldest.get(key, row['since']), row['since'])
            # A remote close removes the item from the active projection.
            # Give missing rows the same idle, job and delivery gates, but
            # never manufacture a stall from absence.
            missing = {(r['requester'], r['item']) for r in data['pending'].values()
                       if r['item'] not in active_ids and now - r['since'] >= STALL_AFTER
                       and now >= r.get('check_after', 0)}
            candidates.extend(
                dict(assignee=name, id=ident, status='in_progress')
                for name, ident in sorted(missing))
            # A missing pane restarts the idle clock, but cannot establish
            # recovery. Keep its last observation until we can tell.
            uncertain = set()
            for card in agents:
                state = states.get(card.name)
                if state is None or state.state not in ('idle', 'saturated'):
                    data['idle'].pop(card.name, None)
                    if state is not None:
                        continue
                    since = now
                else:
                    since = data['idle'].setdefault(card.name, now)
                for item in candidates:
                    if item.get('assignee') != card.name or item.get('status') != 'in_progress':
                        continue
                    if any(j.get('item') == item['id'] or j.get('requester') == card.name
                           or j.get('spawned_by') == card.name for j in jobs):
                        continue
                    pair = json.dumps([card.name, item['id']])
                    wait = oldest.get((card.name, item['id']), since)
                    if now - max(since, wait) < STALL_AFTER:
                        uncertain.add(pair)
                        continue
                    age = now - since
                    # A lead missing from the roster cannot act, so it counts as none.
                    lead = card.reports_to if card.reports_to in names else None
                    recipients = [lead] if lead else list(admins)
                    if lead and now - since >= ESCALATE_AFTER:
                        recipients += admins
                    for recipient in dict.fromkeys(recipients):
                        if recipient == card.name:
                            continue
                        digest = digests.get(recipient, {})
                        previous = digest.get('at')
                        if (not digest.get('pending')
                                and (previous is None or now - previous >= NOTICE_INTERVAL)):
                            if recipient not in gates:
                                gates[recipient] = drain_refusal(
                                    recipient, states, digest.get('message'), unread)
                            if not gates[recipient]:
                                due[card.name, item['id']] = item
                        if item['id'] in active_ids:
                            lines.setdefault(recipient, {})[pair] = (card.name, item, age)
            dropped = reconcile(data['pending'], due, tracker, pull, now)
            for current in lines.values():
                for pair, (name, item, age) in list(current.items()):
                    if (name, item['id']) in dropped:
                        del current[pair]
                    else:
                        current[pair] = stall_line(name, item, data['pending'], age)
            for recipient in sorted(set(lines) | set(digests)):
                digest = digests.setdefault(recipient, {'generation': 0})
                current = lines.get(recipient, {})
                observed = bool(current)
                for pair, line in digest.get('lines', {}).items():
                    if pair in uncertain:
                        current[pair] = line
                if observed:
                    digest.update(last_seen=now, ticks=digest.get('ticks', 0) + 1)
                digest['lines'] = current
                if not current and not digest.get('pending'):
                    if retire and digest.get('message') and 'original' in digest:
                        retire(recipient, digest['message'], digest['original'])
                    digests.pop(recipient)
                    undeliverable.pop(recipient, None)
                    continue
                # A lost acknowledgement must retry the immutable envelope,
                # even if its stalls have since cleared.
                notice = digest.get('pending')
                if notice is None:
                    if not observed:
                        continue
                    if recipient not in gates:
                        continue
                    reason = gates[recipient]
                    if reason:
                        undeliverable[recipient] = {'at': now, 'reason': reason,
                                                    'stalls': len(current)}
                        continue
                    generation = digest['generation'] + 1
                    # Persist the exact payload before sending: an ambiguous
                    # delivery must retry the same receipt, even as age grows.
                    # The creation time keeps a lost state file from reusing a
                    # (recipient, generation) key for a different body.
                    notice = digest['pending'] = {
                        'body': digest_body(list(current.values())), 'generation': generation,
                        'key': json.dumps(['stall-digest', recipient, generation, now])}
                    write_json_atomic(self.path, data)
                message = deliver(recipient, notice['body'], notice['key'])
                digest.update(generation=notice['generation'], at=now, message=message,
                              original=notice['body'])
                digest.pop('pending')
                undeliverable.pop(recipient, None)
                write_json_atomic(self.path, data)
                rows.append((recipient, notice['body']))
        return rows

    def current_messages(self, messages):
        """Show the latest digest without changing the transport receipt."""
        if not any((m.body or '').startswith(('STALL: ', 'STALL digest,')) for m in messages):
            return messages
        try:
            digests = json.loads(self.path.read_text()).get('digest', {})
        except FileNotFoundError:
            return messages
        result = []
        for message in messages:
            row = digests.get(message.to)
            if (row and row.get('lines') and row.get('message') == message.id
                    and row.get('original') == message.body):
                at = datetime.fromtimestamp(row['last_seen'], timezone.utc)
                body = digest_body(list(row['lines'].values()))
                message = replace(message, body=(
                    f"{body} [last seen {at:%Y-%m-%d %H:%M:%SZ}, ticks {row['ticks']}]"))
            result.append(message)
        return result


def item_repo(item):
    labels = {label[5:] for label in item.get('labels') or () if label.startswith('repo:')}
    return item.get('repo') or (labels.pop() if len(labels) == 1 else None)


def pull_closed(pull, repo, number):
    from .ephemeral import _REPO
    if not repo or not _REPO.fullmatch(repo) or set(repo.split('/')) & {'.', '..'}:
        return None
    try:
        result = pull(repo, number)
        if (type(result['number']) is not int or result['number'] != number
                or result['base']['repo']['full_name'].lower() != repo.lower()):
            return None
        if result['state'] in ('closed', 'merged'):
            return True
        if result['state'] == 'open' and not result.get('merged'):
            return False
    except Exception:
        return None


def handoff_statuses(tracker, ids):
    from . import files

    if isinstance(tracker, files.FilesTracker):
        return files.handoff_statuses(tracker, ids)
    # All due waits share a single query even above the usual chunk size.
    return tracker.closed_statuses(ids, batch_size=max(1, len(ids)))


def reconcile(pending, due, tracker, pull, now):
    """Check due waits once across all recipients, including escalation."""
    rows = {key: row for key, row in pending.items()
            if (row['requester'], row['item']) in due
            and now - row['since'] >= STALL_AFTER
            and now >= row.get('check_after', 0)}
    if not rows or tracker is None:
        return set()
    ids = sorted({row['item'] for row in rows.values()})
    try:
        statuses = handoff_statuses(tracker, ids).exact()
        if not isinstance(statuses, dict):
            statuses = {}
    except Exception:
        statuses = {}
    pulls = {}
    dropped = set()
    for key, row in rows.items():
        pair = row['requester'], row['item']
        closed = statuses.get(row['item'])
        ref = re.fullmatch(r'[!#]([1-9][0-9]{0,18})', row['reference'])
        if closed is False and row['reference'] and not ref:
            closed = None
        if closed is False and ref:
            repo = row.get('repo') or item_repo(due[pair])
            address = repo, int(ref[1])
            if address not in pulls:
                pulls[address] = pull_closed(pull, *address)
            closed = pulls[address]
        if closed is True:
            del pending[key]
            dropped.add(pair)
        else:
            row['unknown'] = closed is not False
            row['check_after'] = now + NOTICE_INTERVAL
    return dropped - {(r['requester'], r['item']) for r in pending.values()}


def stall_line(name, item, pending, age):
    elapsed = f'{int(age // 3600)}h' if age >= 3600 else f'{int(age // 60)}m'
    body = f"STALL: {name} idle {elapsed} on {item['id']}"
    waits = [r for r in pending.values()
             if r['item'] == item['id'] and r['requester'] == name]
    waits.sort(key=lambda r: (r['since'], r['target']))
    if not waits:
        return body + ', no open handoff and no live job'
    row = waits[0]
    at = datetime.fromtimestamp(row['since'], timezone.utc).strftime('%H:%MZ')
    body += (f", waiting on {row['target']}: {row['action']} "
             f"{row['reference']} since {at}")
    if row.get('unknown'):
        return body + ' (status UNKNOWN)'
    command = remedy(row, item | {k: row[k] for k in ('repo', 'head') if row.get(k)})
    # A truncated tags list can still be a valid but different deployment.
    return body + command if len((body + command).encode()) <= DIGEST_BYTES else body


def digest_body(lines):
    """One notice; the inbox maps each to a tracker title capped at 500 bytes."""
    if len(lines) == 1:
        return lines[0]
    body = f'STALL digest, {len(lines)} stalled: '
    shown = 0
    for line in lines:
        entry = (' | ' if shown else '') + line.removeprefix('STALL: ')
        rest = len(lines) - shown - 1
        tail = f' | +{rest} more' if rest else ''
        if len((body + entry + tail).encode()) > DIGEST_BYTES:
            break
        body += entry
        shown += 1
    if shown < len(lines):
        body += f'{" | " if shown else ""}+{len(lines) - shown} more'
    return body


def drain_refusal(recipient, states, message, unread):
    """Why `recipient` must not get another digest now, or None to send."""
    state = states.get(recipient)
    if state is None or state.state not in LIVE:
        return 'offline'
    if message is None:
        return None
    try:
        answer = None if unread is None else unread(recipient, message)
    except Exception:
        answer = None
    if answer is None:
        # Cannot tell is not drained: piling on is what flooded the inbox.
        return 'unknown'
    return 'undrained' if answer else None


def apply_bindings(body, ident):
    # Require a single explicit scope. Never borrow a PR head or infer a repo from a URL.
    tokens = body.split()
    start = next((i for i, token in enumerate(tokens) if token.startswith('--')), len(tokens))
    args = tokens[start:]
    if args[:3] == ['--ephemeral', '--job', 'apply']:
        args = args[3:]
    if args[:2] == ['--item', ident]:
        args = args[2:]
    if len(args) != 8 or set(args[::2]) != {'--repo', '--ref', '--limit', '--tags'}:
        return {}
    return {flag[2:]: value for flag, value in zip(args[::2], args[1::2])}


def remedy(row, item):
    kind = row['action']
    if kind in ('build', 'apply'):
        from . import ephemeral as eph

        apply = kind == 'apply'
        req = eph.Request(job='apply' if apply else 'task', item=row['item'],
                          repo=row.get('repo') if apply else item.get('repo'),
                          head=row.get('ref'), limit=row.get('limit'), tags=row.get('tags'))
        if not req.repo:
            return ''
        try:
            eph.validate(req)
        except eph.Refused:
            return ''
        args = ['st', 'agent', 'spawn', '--ephemeral', '--job', req.job,
                '--item', req.item, '--repo', req.repo]
        if apply:
            args += ['--ref', req.head, '--limit', req.limit, '--tags', req.tags]
        return '; ' + shlex.join(args)
    if kind not in ('merge', 'review') or not item.get('repo'):
        return ''
    reference = row['reference'].lstrip('!#')
    if not reference.isdigit() or (kind == 'merge' and not re.fullmatch(r'[0-9a-f]{40}', item.get('head', ''))):
        return ''
    args = ['st', 'agent', 'spawn', '--ephemeral', '--job', kind,
            '--item', row['item'], '--repo', item['repo'], '--pr', reference]
    if item.get('head'):
        args += ['--head', item['head']]
    return '; ' + shlex.join(args)


def observe(root, tracker, actor, body, **kwargs):
    """A successful message stays successful if local observation is unavailable."""
    try:
        Handoffs(root).observe(tracker, actor, body, **kwargs)
    except Exception as exc:
        import sys
        print(f'  handoff observation UNKNOWN ({type(exc).__name__})', file=sys.stderr)


def tend_sweep(root, agents, panes, runtime, tracker, fallback_active, inbox, *, pull=None):
    from . import ephemeral, inbox_count_cache
    from .notify import agent_states
    handoffs = Handoffs(root)
    if not agents:
        # No owner can match. Existing digests still need the normal read
        # barrier before retrying delivery or retiring a receipt.
        with handoffs.state() as data:
            if not data.get('digest'):
                return []
    projection = getattr(tracker, 'active_rows', None)
    answer = projection([a.name for a in agents]) if callable(projection) else None
    active = answer.exact() if answer is not None else fallback_active()
    box = None

    def mailbox():
        nonlocal box
        if box is None:
            box = inbox()
        return box

    def retire(recipient, ident, original):
        message = mailbox().get_message(recipient, ident)
        if (message is None or message.id != ident or message.to != recipient
                or message.body != original):
            raise RuntimeError('stall receipt binding UNKNOWN')
        mailbox().mark_read(recipient, [ident])
        inbox_count_cache.invalidate(recipient)

    def deliver(recipient, body, key):
        import hashlib
        key = 'action-stall:' + hashlib.sha256(key.encode()).hexdigest()
        message = mailbox().deliver_once(recipient, body, key, frm='st fleet tend')
        inbox_count_cache.invalidate(recipient)
        return message.id

    def unread(recipient, message):
        # A named-receipt read: listing an undrained inbox is what timed out.
        receipt = mailbox().get_message(recipient, message)
        if receipt is None or receipt.id != message or receipt.to != recipient:
            return None
        return not receipt.read

    return handoffs.sweep(agents, agent_states(agents, panes, runtime),
                                active, ephemeral.live(root), deliver, unread=unread, retire=retire,
                                tracker=tracker, pull=pull)


def bindings(body):
    result = {}
    for name, pattern in (('repo', r'--repo\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)'),
                          ('head', r'--head\s+([0-9a-f]{40})\b')):
        match = re.search(pattern, body)
        if match:
            result[name] = match[1]
    url = re.search(r'https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/\d+', body)
    if url:
        result.setdefault('repo', url[1])
    return result
