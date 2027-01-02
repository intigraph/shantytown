"""Optional queue positioning after admission; never grants merge authority."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import subprocess

from . import ephemeral as eph

# Inspect every open PR, including other base branches: the bound is per repo.
_QUEUE = """query($owner:String!, $name:String!, $branch:String!, $cursor:String) {
 repository(owner:$owner, name:$name) {
  nameWithOwner mergeQueue(branch:$branch) { id }
  pullRequests(first:100, after:$cursor, states:OPEN) {
   nodes { mergeQueueEntry { jump } }
   pageInfo { hasNextPage endCursor }
  }
 }
}"""
_ENQUEUE = """mutation($id:ID!, $head:GitObjectID!) {
 enqueuePullRequest(input:{pullRequestId:$id, expectedHeadOid:$head, jump:true}) {
  mergeQueueEntry { jump position state }
 }
}"""


@contextmanager
def lock(root, repo):
    # Separate from spawn admission's lock; hold across the remote read/write
    # so concurrent lifecycle commands cannot both observe an empty jump slot.
    directory = eph.ledger_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(repo.casefold().encode()).hexdigest()
    with open(directory / f'.queue-jump-{key}.lock', 'a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def eligible(info, policy, priority):
    label = policy.queue_jump_label
    labels = info.get('labels')
    if label and isinstance(labels, list) and any(
            isinstance(x, dict) and x.get('name') == label for x in labels):
        return True
    if policy.queue_jump_priority is None:
        return False
    try:
        value = priority()
        return type(value) is int and value == policy.queue_jump_priority
    except Exception:  # noqa: BLE001 — unknown priority cannot grant a jump
        return False


def _answer(run, query, fields):
    argv = ['gh', 'api', 'graphql', '-f', 'query=' + query]
    for key, value in fields.items():
        argv.extend(['-f', f'{key}={value}'])
    result = run(argv, capture_output=True, text=True, timeout=60)
    answer = json.loads(result.stdout or 'null')
    if not isinstance(answer, dict):
        raise ValueError('unreadable GraphQL result')
    return result, answer


def attempt(repo, head, info, *, run, before_enqueue=None):
    """Return (handled, note). Uncertain mutations must never be retried."""
    branch = (info.get('base') or {}).get('ref')
    node = info.get('node_id')
    if not branch or not node:
        return False, 'jump unavailable: target identity unproved; normal enqueue'
    owner, name = repo.split('/', 1)
    fields = dict(owner=owner, name=name, branch=branch)
    cursors = set()
    try:
        for _ in range(20):
            result, answer = _answer(run, _QUEUE, fields)
            repository = (answer.get('data') or {}).get('repository') or {}
            if result.returncode or answer.get('errors') or repository.get('nameWithOwner') != repo:
                raise ValueError('queue coverage unproved')
            if repository.get('mergeQueue') is None:
                return False, ''  # This branch keeps its existing merge path.
            connection = repository['pullRequests']
            nodes, page = connection['nodes'], connection['pageInfo']
            if not isinstance(nodes, list) or type(page.get('hasNextPage')) is not bool:
                raise ValueError('queue coverage unproved')
            for pr in nodes:
                entry = pr['mergeQueueEntry']
                if entry is not None:
                    if type(entry.get('jump')) is not bool:
                        raise ValueError('jump state unproved')
                    if entry['jump']:
                        return False, 'another jumped entry is queued; normal enqueue'
            if not page['hasNextPage']:
                break
            cursor = page.get('endCursor')
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ValueError('queue pagination unproved')
            cursors.add(cursor)
            fields['cursor'] = cursor
        else:
            raise ValueError('queue coverage exceeds bound')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        return False, 'jump unavailable: queue coverage unproved; normal enqueue'
    if before_enqueue is not None:
        before_enqueue()
    try:
        result, answer = _answer(run, _ENQUEUE, dict(id=node, head=head))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise eph.Refused('jump outcome UNKNOWN; reconcile queue before another admission') from exc
    entry = ((answer.get('data') or {}).get('enqueuePullRequest') or {}).get('mergeQueueEntry')
    if entry is not None:
        return True, 'jump requested'  # The caller reads back position and state.
    if answer.get('errors'):
        return False, 'jump refused; normal enqueue'
    # Exit status alone cannot prove whether a mutation was committed.
    raise eph.Refused('jump outcome UNKNOWN; reconcile queue before another admission')
