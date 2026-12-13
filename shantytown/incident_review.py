"""Task PR -> one head-bound review handoff (H3); no runtime route is armed.

As with H2's injected board, the controller supplies the forge reader, repo
policy and jobs boundary. ``prepare`` must use the ordinary ephemeral admission
without launching; ``launch`` must re-enter that admission, preserve the selected
principal/head, and durably index the job by key. ``find`` includes finished jobs.
None of these callbacks may be chosen by event text. This module grants no spawn
identity, signs nothing and does not bypass the normal pool/UID/governor gates.

A durable claim precedes launch. After a lost reply, delivery only reconciles by
key; an absent job is UNKNOWN and never permission to launch the same key again.
"""
from dataclasses import dataclass
import json
import os
import re
import stat
from typing import Protocol

from .ephemeral import Request, is_ephemeral_name, validate
from .incident_consumer import _canonical, _create_once, _digest, _journal_dir_ok
from .incident_report import Refusal

BINDING = {'version', 'item', 'repo', 'pr', 'author_agent', 'task_run_id'}
EVENT = {'action', 'repo', 'pr', 'head'}
SHA = re.compile('[0-9a-f]{40}')


@dataclass(frozen=True)
class Review:
    key: str
    name: str
    head: str
    replay: bool


class Jobs(Protocol):
    def find(self, key: str) -> dict | None: ...
    def prepare(self, request: Request) -> dict: ...
    def launch(self, prepared: dict, key: str) -> None: ...


def _bound(record, request, author):
    return (isinstance(record, dict)
            and all(record.get(k) == v for k, v in {
                'job': 'review', 'item': request.item, 'repo': request.repo,
                'pr': request.pr, 'head': request.head}.items())
            and type(record.get('pr')) is int
            and isinstance(record.get('name'), str)
            # The shared name rule: a configured names list allocates non-hex tokens.
            and is_ephemeral_name(record['name']) and record['name'].startswith('eph-review-')
            and record['name'].casefold() != author.casefold())


def _receipt(journal, key, *, prefix='review-'):
    try:
        fd = os.open(os.path.join(journal, prefix + key + '.json'), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        meta = os.fstat(stream.fileno())
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                or meta.st_mode & 0o077 or meta.st_size > 4096):
            raise ValueError('unsafe review receipt')
        return json.loads(stream.read(4097))


def dispatch(event, *, frozen, frozen_sha256, journal, read_pr, review_mode, jobs: Jobs):
    """Consume a normalized PR event using only controller-owned task state.

    ``read_pr(repo, pr)`` returns exact repo/pr/head/state and author_agent from
    the native task authorship binding, not the shared forge login. Policy is
    read by repo; only explicit ``none`` skips, missing policy means non-author.
    Errors from the forge, admission, ledger or launch propagate to the source.
    No production callback or CLI route is installed by this source-only step.
    """
    if not _journal_dir_ok(journal):
        return Refusal('journal-dir')
    if _digest(frozen) != frozen_sha256:
        return Refusal('frozen-digest')
    try:
        # Callbacks cannot mutate the caller's dictionaries to change the target.
        frozen, event = json.loads(_canonical(frozen)), json.loads(_canonical(event))
        if (set(frozen) != BINDING or type(frozen['version']) is not int or frozen['version'] != 1
                or type(frozen['pr']) is not int or frozen['pr'] < 1
                or not all(isinstance(frozen[k], str) and frozen[k] and frozen[k].strip() == frozen[k]
                           for k in ('item', 'repo', 'author_agent', 'task_run_id'))):
            return Refusal('task-binding')
        if (set(event) != EVENT or event['action'] not in ('opened', 'reopened', 'synchronize')
                or event['repo'] != frozen['repo'] or type(event['pr']) is not int
                or event['pr'] != frozen['pr'] or not isinstance(event['head'], str)
                or SHA.fullmatch(event['head']) is None):
            return Refusal('pr-event')
        request = Request(job='review', item=frozen['item'], repo=frozen['repo'],
                          pr=frozen['pr'], head=event['head'])
        validate(request)
    except (TypeError, ValueError, RecursionError):
        return Refusal('malformed')
    # validate() raises the ordinary ephemeral Refused for invalid target syntax.
    author = frozen['author_agent']

    def current():
        row = read_pr(request.repo, request.pr)
        return (isinstance(row, dict) and row.get('repo') == request.repo
                and type(row.get('pr')) is int and row['pr'] == request.pr
                and row.get('head') == request.head and row.get('state') == 'open'
                and row.get('author_agent') == author)

    if not current():
        return Refusal('pr-binding')
    mode = review_mode(request.repo)
    if mode == 'none':
        return Refusal('review-not-required')
    if mode not in (None, 'non-author'):
        return Refusal('review-policy')
    # Action/delivery IDs deliberately do not participate: opened and synchronize
    # deliveries for the same head are the same job. A moved head gets a new key.
    key = _digest(['task-review/v1', frozen, request.head])
    prior = _receipt(journal, key)
    if prior is not None:
        return (Review(key, prior['name'], request.head, True)
                if _bound(prior, request, author) else Refusal('review-receipt'))
    existing = jobs.find(key)
    replay = existing is not None
    if existing is not None:
        # The ledger alone cannot establish which principal admission selected:
        # a substituted launch record must stay refused after retries/lost replies.
        admitted = _receipt(journal, key, prefix='review-claim-')
        if (not isinstance(admitted, dict)
                or set(admitted) != {'version', 'key', 'head', 'name'}
                or type(admitted['version']) is not int or admitted['version'] != 1
                or admitted['key'] != key or admitted['head'] != request.head
                or not _bound(existing, request, author)
                or existing['name'] != admitted['name']):
            return Refusal('review-binding')
    else:
        claim = 'review-claim-' + key + '.json'
        # Do not ask admission for a new principal after an uncertain attempt.
        if os.path.lexists(os.path.join(journal, claim)):
            return Refusal('launch-unknown')
        prepared = jobs.prepare(request)
        if not _bound(prepared, request, author):
            return Refusal('reviewer-binding')
        # Detach the admitted record too, before handing it back to the launcher.
        prepared = json.loads(_canonical(prepared))
        if not current():
            return Refusal('pr-binding')
        body = (_canonical({'version': 1, 'key': key, 'head': request.head,
                            'name': prepared['name']}) + '\n').encode()
        if not _create_once(journal, claim, body):
            return Refusal('launch-unknown')
        selected_name = prepared['name']
        jobs.launch(prepared, key)
        existing = jobs.find(key)
        if existing is None:
            return Refusal('launch-unknown')
        if not _bound(existing, request, author) or existing['name'] != selected_name:
            return Refusal('review-binding')
    body = (_canonical({k: existing[k] for k in ('job', 'item', 'repo', 'pr', 'head', 'name')}) + '\n').encode()
    _create_once(journal, 'review-' + key + '.json', body)
    return Review(key, existing['name'], request.head, replay)
