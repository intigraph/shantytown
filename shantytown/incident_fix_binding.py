"""Freeze controller-owned task scope against an H2 execution receipt.

This source adapter does not grant approval, write a board, or launch a job. The
controller must persist the returned typed binding through its native board path
and supply that reader to incident_task.dispatch. Report prose is never parsed.
"""
import json
import re

from .ephemeral import Request, validate
from .incident_consumer import _canonical, _create_once, _digest, _journal_dir_ok
from .incident_executor import Executed
from .incident_report import Refusal
from .incident_review import _receipt

POLICY = {'repo', 'scope', 'verification'}


def freeze(executed, *, policy, journal):
    """Return the immutable binding for a recorded execution, or a refusal.

    ``policy`` is controller-owned scope, not proposed_fix from report text.
    A changed policy on redelivery refuses rather than authorizing a second task.
    The private H2 receipt must already bind this exact seed/run/intent. Filesystem
    failures propagate; unavailable or conflicting evidence grants no authority.
    """
    if not _journal_dir_ok(journal):
        return Refusal('journal-dir')
    if (not isinstance(executed, Executed)
            or not isinstance(executed.key, str)
            or re.fullmatch('[0-9a-f]{64}', executed.key) is None):
        return Refusal('execution-binding')
    receipt = _receipt(journal, executed.key, prefix='executed-')
    expected = {'version': 1, 'run_id': executed.run_id,
                'key': executed.key, 'seed_id': executed.seed_id}
    if not isinstance(receipt, dict) or _digest(receipt) != _digest(expected):
        return Refusal('execution-binding')
    try:
        policy = json.loads(_canonical(policy))
        if (not isinstance(policy, dict) or set(policy) != POLICY
                or not all(isinstance(v, str) and v and v.strip() == v
                           for v in policy.values())
                or not isinstance(executed.run_id, str) or not executed.run_id
                or executed.run_id.strip() != executed.run_id):
            return Refusal('fix-policy')
        validate(Request(job='task', item=executed.seed_id, repo=policy['repo']))
        binding = {'version': 1, 'item': executed.seed_id, 'repo': policy['repo'],
                   'triage_run_id': executed.run_id, 'intent_key': executed.key,
                   'scope': policy['scope'], 'verification': policy['verification']}
        body = (_canonical(binding) + '\n').encode()
        if len(body) > 4096:
            return Refusal('fix-binding-size')
    except (TypeError, ValueError, RecursionError):
        return Refusal('fix-policy')
    name = 'fix-binding-' + executed.key + '.json'
    _create_once(journal, name, body)
    # Read the winner even after a race; do not substitute current policy for it.
    current = _receipt(journal, executed.key, prefix='fix-binding-')
    if not isinstance(current, dict) or _digest(current) != _digest(binding):
        return Refusal('fix-binding-conflict')
    return current
