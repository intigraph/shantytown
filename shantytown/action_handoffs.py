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
        ids = [item] if item else sorted(set(ITEM.findall(body)))
        action = ACTION.search(body)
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
                data['pending'].setdefault(key, dict(item=ident, requester=actor,
                    target=target, action=action[1].lower(), since=now,
                    reference=reference, **bindings(body)))

    def sweep(self, agents, states, active, jobs, deliver, *, retire=None, now=None):
        """Armed by the normal tend sweep; delivery never enters the stop stream."""
        now = time.time() if now is None else now
        admins = [a.name for a in agents if a.role == 'administrator']
        rows = []
        live = set()
        with self.state() as data:
            # Earlier ledgers grouped deliveries by idle start time. Keep
            # the current episode's retry keys intact across the upgrade.
            for old in list(data['sent']):
                name, ident, kind = json.loads(old)
                if kind == 'idle':
                    continue
                recipients = data['sent'].pop(old)
                if kind == data['idle'].get(name):
                    for receipt in recipients.values():
                        if 'pending' in receipt:
                            receipt['pending']['legacy_group'] = old
                    data['sent'][json.dumps([name, ident, 'idle'])] = recipients
            for card in agents:
                state = states.get(card.name)
                if state is None or state.state not in ('idle', 'saturated'):
                    data['idle'].pop(card.name, None)
                    continue
                since = data['idle'].setdefault(card.name, now)
                for item in active:
                    if item.get('assignee') != card.name or item.get('status') != 'in_progress':
                        continue
                    if any(j.get('item') == item['id'] or j.get('requester') == card.name
                           or j.get('spawned_by') == card.name for j in jobs):
                        continue
                    key = json.dumps([card.name, item['id'], 'idle'])
                    recipients = set(admins + ([card.reports_to] if card.reports_to else []))
                    if now - since < 900:
                        # After a pane-read gap, restart the clock without
                        # retiring or duplicating a still-unresolved notice.
                        live.update((key, recipient) for recipient in recipients)
                        continue
                    pending = [r for r in data['pending'].values()
                               if r['item'] == item['id'] and r['requester'] == card.name]
                    pending.sort(key=lambda r: (r['since'], r['target']))
                    age = now - since
                    elapsed = f'{int(age // 3600)}h' if age >= 3600 else f'{int(age // 60)}m'
                    body = f"STALL: {card.name} idle {elapsed} on {item['id']}"
                    if pending:
                        row = pending[0]
                        at = datetime.fromtimestamp(row['since'], timezone.utc).strftime('%H:%MZ')
                        body += (f", waiting on {row['target']}: {row['action']} "
                                 f"{row['reference']} since {at}")
                        body += remedy(row, item | {k: row[k] for k in ('repo', 'head') if row.get(k)})
                    else:
                        body += ', no open handoff and no live job'
                    sent = data['sent'].setdefault(key, {})
                    for recipient in sorted(recipients):
                        live.add((key, recipient))
                        receipt = sent.setdefault(recipient, {})
                        receipt.update(body=body, last_seen=now, ticks=receipt.get('ticks', 0) + 1)
                        if 'at' in receipt and 'pending' not in receipt:
                            continue
                        # Persist the exact payload before sending: an ambiguous
                        # delivery must retry the same receipt, even as age grows.
                        scoped = json.dumps([key, recipient, now])
                        pending_notice = receipt.setdefault('pending', {
                            'body': body, 'key': scoped})
                        write_json_atomic(self.path, data)
                        try:
                            message = deliver(recipient, pending_notice['body'], pending_notice['key'])
                        except RuntimeError as error:
                            # Legacy fan-out reused one global key. Only an explicit
                            # binding conflict proves this envelope did not land.
                            # Timeouts and other unknown outcomes keep the old key.
                            group = pending_notice.get('legacy_group', key)
                            if (not pending_notice['key'].startswith(group + ':')
                                    or str(error) != 'sd msg send failed: CONFLICT: delivery key '
                                                     'is already bound to a different message'):
                                raise
                            pending_notice['key'] = scoped
                            write_json_atomic(self.path, data)
                            message = deliver(recipient, pending_notice['body'], scoped)
                        if message is not None:
                            receipt['id'] = message.id
                            receipt['original'] = pending_notice['body']
                        receipt['at'] = now
                        receipt.pop('pending')
                        write_json_atomic(self.path, data)
                        rows.append((recipient, pending_notice['body']))
            for key, recipients in list(data['sent'].items()):
                for recipient, receipt in list(recipients.items()):
                    if (key, recipient) in live:
                        continue
                    name, ident, _ = json.loads(key)
                    if name not in states and any(
                            i.get('assignee') == name and i.get('id') == ident
                            and i.get('status') == 'in_progress' for i in active):
                        # An unreadable pane cannot prove recovery.
                        continue
                    if 'pending' in receipt:
                        if retire is None:
                            continue
                        # Resolve a lost acknowledgment with the exact original
                        # key so a landed notice cannot outlive the stall.
                        notice = receipt['pending']
                        message = deliver(recipient, notice['body'], notice['key'])
                        receipt.update(id=message.id, original=notice['body'])
                        del receipt['pending']
                    if 'id' in receipt:
                        if retire is None:
                            continue
                        retire(recipient, receipt['id'], receipt['original'])
                    del recipients[recipient]
                if not recipients:
                    del data['sent'][key]
        return rows

    def current_messages(self, messages):
        """Project the mutable notice onto its immutable delivery receipt."""
        if not any((m.body or '').startswith('STALL: ') for m in messages):
            return messages
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return messages
        updates = {}
        for recipients in data['sent'].values():
            for recipient, receipt in recipients.items():
                if 'id' not in receipt:
                    continue
                at = datetime.fromtimestamp(receipt['last_seen'], timezone.utc)
                updates[recipient, receipt['id'], receipt['original']] = (
                    f"{receipt['body']} [last seen {at:%Y-%m-%d %H:%M:%SZ}, ticks {receipt['ticks']}]")
        result = []
        for message in messages:
            body = updates.get((message.to, message.id, message.body))
            result.append(replace(message, body=body) if body else message)
        return result


def remedy(row, item):
    kind = row['action']
    if kind == 'build':
        return '; ' + shlex.join(['st', 'agent', 'spawn', '--ephemeral', '--job',
                                   'task', '--item', row['item']])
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


def tend_sweep(root, agents, panes, runtime, tracker, fallback_active, inbox):
    from . import ephemeral, inbox_count_cache
    from .notify import agent_states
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
        return message

    return Handoffs(root).sweep(agents, agent_states(agents, panes, runtime),
                                active, ephemeral.live(root), deliver, retire=retire)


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
