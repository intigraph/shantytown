"""Terminal job reconciliation; execution identity never implies item ownership.

# arming: library; result recording and existing tend recovery, no new schedule.
The outbox lives in the job ledger so result and request share one commit.
The consumer is opt-in and never treats a report or a PR URL as acceptance.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

from .job_names import looks_like_job


def capture(item):
    """Keep the exact pre-job owner/revision without changing the board."""
    if item is None:
        return None
    row = item if isinstance(item, dict) else {
        key: getattr(item, key, None) for key in ('id', 'assignee', 'revision')}
    owner, revision = row.get('assignee'), row.get('revision')
    if (not isinstance(owner, str) or not owner or looks_like_job(owner)
            or type(revision) is not int or revision < 1):
        return None
    return dict(item=row['id'], owner=owner, revision=revision)


def request(rec, *, verification_only=False):
    """The outbox entry for a first result, or None when no item is bound.

    A job without a work item (a review or free-standing task) owns nothing to
    reconcile; raising here would lose the terminal result itself.
    """
    if not isinstance(rec.get('item'), str) or not rec['item']:
        return None
    payload = dict(job=rec['name'], item=rec['item'], result=rec['result'])
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    if verification_only:
        # Scoped adapters read these two fields directly from the ledger.
        return dict(key=key, result=rec['result'])
    return dict(version=1, key=key, state='pending', created_at=rec['result']['at'],
                binding=rec.get('item_ownership'), result=rec['result'])


def enabled(root):
    """Removing this marker stops consumption without discarding evidence."""
    try:
        return (Path(root) / 'ephemeral/reconciliation-enabled').read_text() == 'v1\n'
    except (OSError, UnicodeError):
        return False


def acceptance(row, rec, proof):
    """Only an explicit, revision-bound source contract can qualify closure.

    This evaluator returns recommendations. Native close currently has no CAS
    precondition, so qualification must never be converted to an unguarded close.
    """
    from .ask_visibility import is_ask
    if rec.get('read_only'):
        return 'read-only-no-closure'
    labels = row.get('labels')
    if (not isinstance(labels, (list, tuple))
            or any((v.get('name') if isinstance(v, dict) else v) in
                   ('hold', 'do-not-merge') for v in labels)
            or is_ask(row) or row.get('issue_type') == 'epic' or row.get('blocker_kind')
            or row.get('open_blockers') != [] or row.get('unreadable_deps') != 0
            or row.get('defer_until') or row.get('lane') == 'icebox'
            or row.get('status') not in ('open', 'in_progress')):
        return 'acceptance-held'
    try:
        context = row.get('agent_context')
        if isinstance(context, str):
            context = json.loads(context)
        contract = context['terminal_acceptance']
    except (ValueError, KeyError, TypeError):
        return 'legacy-acceptance-unknown'
    if (not isinstance(contract, dict) or contract.get('version') != 1
            or contract.get('scope') != 'source-only'
            or contract.get('revision') != row['revision']
            or contract.get('item') != rec['item']
            or not isinstance(contract.get('verification'), list)
            or not contract['verification']
            or not all(isinstance(v, str) and v for v in contract['verification'])
            or contract.get('criteria_satisfied') is not True):
        return 'acceptance-incomplete'
    if (not proof or any(contract.get(k) != proof.get(k)
                         for k in ('repo', 'pr', 'head', 'base', 'merge_commit'))
            or proof.get('verified') is not True or proof.get('ci') != 'success'):
        return 'merge-proof-unknown'
    return 'source-close-recommended-native-cas-required'


def verified_merge(rec, event, info):
    """Bind a fresh forge response to an explicit job/PR/item relation."""
    import re
    sha = re.compile('[0-9a-f]{40}')
    if (rec.get('read_only') or not isinstance(info, dict) or rec.get('forge', 'github') != event.get('forge', 'github')
            or any(rec.get(k) != event.get(k) for k in ('item', 'repo', 'pr', 'head'))
            or not rec.get('repo') or type(rec.get('pr')) is not int
            or info.get('number') != rec['pr'] or info.get('merged') is not True
            or info.get('state') != 'closed'
            or info.get('head', {}).get('sha') != rec['head']
            or info.get('base', {}).get('repo', {}).get('full_name') != rec['repo']
            or not sha.fullmatch(str(info.get('merge_commit_sha', '')))):
        return None
    base = info.get('base', {}).get('ref')
    default = info.get('base', {}).get('repo', {}).get('default_branch')
    if not base or base != default:
        return None
    return dict(repo=rec['repo'], pr=rec['pr'], head=rec['head'], base=base,
                merge_commit=info['merge_commit_sha'], verified=True)


def consume(root, name, tracker, *, now=None):
    """One bounded attempt. Uncertain submissions are read back, never resent.

    Holding the job lock fences local admission while native revision CAS
    fences board changes. Foreign-host lease coverage must be supplied by the
    tracker; absence of that proof cannot authorize a repair.
    """
    from . import ephemeral as eph
    if not enabled(root):
        return 'disabled'
    with eph.lock(root):
        rec = eph.read(root, name)
        if not rec or not rec.get('result') or not rec.get('terminal_reconciliation'):
            return 'missing-ledger-proof'
        out = rec['terminal_reconciliation']
        if out.get('state') in ('confirmed', 'recommendation', 'superseded'):
            return out['state']
        if rec.get('state') != eph.DONE:
            return 'termination-pending'
        from .terminal_verification import finalized
        if not finalized(rec):
            return 'final-verification-pending'
        if 'state' not in out:
            return 'missing-ledger-proof'
        out['attempted_at'] = time.time() if now is None else now
        try:
            row = tracker.terminal_read(rec['item'])
            if (row.get('id') != rec['item'] or type(row.get('revision')) is not int
                    or row['revision'] < 1 or not isinstance(row.get('assignee'), str)):
                raise ValueError('exact ownership/revision unknown')
            if row.get('status') == 'closed':
                out.update(state='confirmed', reason='already-closed', readback=row)
            elif out.get('prepared'):
                # The prepared native transition is write-ahead evidence. Even
                # after a process crash, recovery reads it before any submission.
                prepared = out['prepared']
                if tracker.terminal_landed(prepared, row):
                    out.update(state='confirmed', reason='owner-restored', readback=row)
                else:
                    out.update(state='unknown', reason='submitted-write-unproven', readback=row)
            elif eph.task_holders(root, rec['item']):
                out.update(state='pending', reason='active-job')
            elif row['assignee'] != name:
                binding = out.get('binding') or {}
                if row['assignee'] == binding.get('owner'):
                    out.update(state='recommendation', reason=acceptance(row, rec, out.get('merge')),
                               readback=row)
                else:
                    out.update(state='superseded', reason='owner-changed', readback=row)
            else:
                binding = out.get('binding') or {}
                owner = binding.get('owner')
                if (binding.get('item') != rec['item'] or not isinstance(owner, str)
                        or not owner or looks_like_job(owner)
                        or type(binding.get('revision')) is not int
                        or binding['revision'] > row['revision']):
                    out.update(state='recommendation', reason='permanent-owner-unknown', readback=row)
                elif not tracker.terminal_unleased(rec['item']):
                    out.update(state='pending', reason='lease-coverage-unknown')
                else:
                    prepared = dict(before=row, owner=owner,
                                    comment='Terminal ownership reconciliation ' + out['key'])
                    out['prepared'] = prepared
                    eph.write(root, rec)
                    try:
                        tracker.terminal_restore(prepared)
                    finally:
                        # An error can follow a committed CAS. Read exactly once
                        # and retain the intent on mismatch; never blind-retry.
                        after = tracker.terminal_read(rec['item'])
                        if tracker.terminal_landed(prepared, after):
                            out.update(state='confirmed', reason='owner-restored', readback=after)
                        else:
                            out.update(state='unknown', reason='submitted-write-unproven', readback=after)
        except Exception as error:
            # Diagnostics may contain service URLs or credentials. Persist only
            # bounded classification; the native adapter preserves its refusal.
            if out.get('state') != 'confirmed':
                out.update(state='unknown', reason=type(error).__name__)
        eph.write(root, rec)
        return out['state']


def recover(root, tracker, *, limit=20):
    from . import ephemeral as eph
    if not enabled(root):
        return []
    # A merge observed while disabled can leave pending evidence archived. Older index
    # rows only tell us whether an outbox existed.
    candidates = eph.records(root, include_archive=True,
                             where=lambda row: row.get('needs_recovery', row.get('has_outbox', True)))
    pending = [r for r in candidates if r.get('state') == eph.DONE
               and (r.get('terminal_reconciliation') or {}).get('state') in ('pending', 'unknown')]
    pending.sort(key=lambda r: ((r['terminal_reconciliation'].get('attempted_at') or 0), r['name']))
    return [(r['name'], consume(root, r['name'], tracker)) for r in pending[:limit]]


def offer_merge(root, event, info):
    """Persist one verified merge observation per explicit terminal job binding."""
    from . import ephemeral as eph
    offered = []
    from .ephemeral_archive import restore

    def matches_binding(row):
        return all(row.get(k) == event.get(k) for k in ('item', 'repo', 'pr', 'head'))

    with eph.lock(root):
        for rec in eph.records(root, include_archive=True, where=matches_binding):
            out = rec.get('terminal_reconciliation')
            if not rec.get('result') or not isinstance(rec.get('item'), str) or not rec['item']:
                continue
            proof = verified_merge(rec, event, info)
            if proof is None:
                continue
            if not out or 'state' not in out:
                # A merge is evidence even for jobs that never queued a repair.
                if rec.get('terminal_merge') != proof:
                    rec['terminal_merge'] = proof
                    eph.write(root, rec)
                    offered.append(rec['name'])
                continue
            if out.get('merge') == proof:
                continue
            # Never rewrite a prepared ownership transaction after submission.
            # A late merge still belongs in its retained evidence.
            out['merge'] = proof
            if not out.get('prepared'):
                out.update(state='pending', reason='merge-observed')
            eph.write(root, rec)
            if out.get('state') in ('pending', 'unknown') and enabled(root):
                restore(root, rec["name"])
            offered.append(rec['name'])
    return offered
