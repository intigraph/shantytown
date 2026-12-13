"""Source-only fix-seed -> task handoff; no production route or launcher.

The controller supplies the frozen, authorized fix binding, native board reader,
explicit administrator admission and ordinary ephemeral jobs boundary. Report text
cannot select callbacks or grant repository access. A durable claim precedes the
one launch; uncertain replies only reconcile by key, including finished jobs.
"""
from dataclasses import dataclass
import json
import os
import re

from .ephemeral import Request, is_ephemeral_name, validate
from .incident_consumer import _canonical, _create_once, _digest, _journal_dir_ok
from .incident_report import Refusal
from .incident_review import Jobs, _receipt

BINDING = {'version', 'item', 'repo', 'triage_run_id', 'intent_key', 'scope', 'verification'}


@dataclass(frozen=True)
class Task:
    key: str
    name: str
    replay: bool


def _bound(row, request):
    return (isinstance(row, dict)
            and all(row.get(k) == v for k, v in {
                'job': 'task', 'item': request.item, 'repo': request.repo,
                'pr': None, 'head': None}.items())
            and isinstance(row.get('name'), str)
            # The shared name rule: a configured names list allocates non-hex tokens.
            and is_ephemeral_name(row['name']) and row['name'].startswith('eph-task-'))


def dispatch(*, frozen, frozen_sha256, journal, read_fix, admit, jobs: Jobs):
    """Admit one task for a frozen fix seed, or retain a refusal/unknown result.

    ``read_fix(item)`` returns exactly the frozen fields plus ``state='open'``
    from native typed provenance, not parsed title/description text. ``admit``
    checks the exact binding against current administrator/repository policy;
    only literal True authorizes. It is rechecked after ordinary job preparation.
    Neither callback is a write. ``jobs`` has H3's ordinary prepare/launch/find
    contract and must durably index attempts by key. No callback is installed here.
    """
    if not _journal_dir_ok(journal):
        return Refusal('journal-dir')
    if _digest(frozen) != frozen_sha256:
        return Refusal('frozen-digest')
    try:
        frozen = json.loads(_canonical(frozen))
        if (set(frozen) != BINDING or type(frozen['version']) is not int
                or frozen['version'] != 1
                or not all(isinstance(frozen[k], str) and frozen[k]
                           and frozen[k].strip() == frozen[k] for k in BINDING - {'version'})
                or re.fullmatch('[0-9a-f]{64}', frozen['intent_key']) is None):
            return Refusal('fix-binding')
        request = Request(job='task', item=frozen['item'], repo=frozen['repo'])
        validate(request)
    except (TypeError, ValueError, RecursionError):
        return Refusal('malformed')

    def admitted():
        row = read_fix(request.item)
        # Separate copies stop callbacks from rebinding the trusted input.
        return (isinstance(row, dict) and _digest(row) == _digest({**frozen, 'state': 'open'})
                and admit(json.loads(_canonical(frozen))) is True)

    if not admitted():
        return Refusal('fix-admission')
    key = _digest(['incident-task/v1', frozen])
    prior = _receipt(journal, key, prefix='task-')
    if prior is not None:
        return (Task(key, prior['name'], True) if _bound(prior, request)
                else Refusal('task-receipt'))
    claim = _receipt(journal, key, prefix='task-claim-')
    existing = jobs.find(key)
    replay = existing is not None
    if existing is not None:
        if (not _bound(existing, request) or not isinstance(claim, dict)
                or claim != {'version': 1, 'key': key, 'name': existing['name']}):
            return Refusal('task-binding')
    else:
        if claim is not None or os.path.lexists(os.path.join(journal, 'task-claim-' + key + '.json')):
            return Refusal('launch-unknown')
        prepared = jobs.prepare(request)
        if not _bound(prepared, request):
            return Refusal('task-binding')
        prepared = json.loads(_canonical(prepared))
        if not admitted():
            return Refusal('fix-admission')
        name = prepared['name']
        body = (_canonical({'version': 1, 'key': key, 'name': name}) + '\n').encode()
        if not _create_once(journal, 'task-claim-' + key + '.json', body):
            return Refusal('launch-unknown')
        jobs.launch(prepared, key)
        existing = jobs.find(key)
        if existing is None:
            return Refusal('launch-unknown')
        if not _bound(existing, request) or existing['name'] != name:
            return Refusal('task-binding')
    body = (_canonical({k: existing[k] for k in ('job', 'item', 'repo', 'pr', 'head', 'name')}) + '\n').encode()
    _create_once(journal, 'task-' + key + '.json', body)
    return Task(key, existing['name'], replay)
