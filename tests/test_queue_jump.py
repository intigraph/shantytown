"""Queue position is optional; incomplete evidence never grants a jump."""
import json
from types import SimpleNamespace

import pytest

from shantytown import config, ephemeral, queue_jump


@pytest.mark.parametrize('value', ['true', '-1', '5', '"0"'])
def test_invalid_jump_priority(tmp_path, value):
    (tmp_path / 'shantytown.toml').write_text('[ephemeral]\nqueue_jump_priority = ' + value)
    with pytest.raises(config.ConfigError, match='queue_jump_priority'):
        config.load(tmp_path)


def test_jump_configuration(tmp_path):
    (tmp_path / 'shantytown.toml').write_text('[ephemeral]\nqueue_jump_label = ""\nqueue_jump_priority = ""')
    policy = config.load(tmp_path).ephemeral
    assert policy.queue_jump_label == '' and policy.queue_jump_priority is None
    assert not queue_jump.eligible({'labels': [{'name': 'critical-path'}]}, policy, lambda: 0)
    (tmp_path / 'shantytown.toml').write_text('[ephemeral]\nqueue_jump_label = "urgent"\nqueue_jump_priority = 1')
    policy = config.load(tmp_path).ephemeral
    assert queue_jump.eligible({'labels': [{'name': 'urgent'}]}, policy, lambda: 3)
    assert queue_jump.eligible({'labels': []}, policy, lambda: 1)
    assert not queue_jump.eligible({'labels': []}, policy, lambda: False)
    assert not queue_jump.eligible({'labels': []}, policy, lambda: None)


def result(answer, code=0):
    return SimpleNamespace(returncode=code, stdout=json.dumps(answer), stderr='')


def page(nodes=(), more=False, cursor=None, queue=True):
    return {'data': {'repository': {'nameWithOwner': 'o/n', 'mergeQueue': {'id': 'Q'} if queue else None,
        'pullRequests': {'nodes': list(nodes), 'pageInfo': {'hasNextPage': more, 'endCursor': cursor}}}}}


@pytest.mark.parametrize('answer', [None, {'errors': [{}]}, page([{}]),
    page([{'mergeQueueEntry': {}}]), page(more=True), page(queue=False)])
def test_incomplete_queue_or_unprotected_branch_never_jumps(answer):
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return result(answer)
    handled, _ = queue_jump.attempt('o/n', 'a' * 40, {'node_id': 'PR', 'base': {'ref': 'main'}}, run=run)
    assert not handled and len(calls) == 1


def test_jump_on_later_page_blocks_admission():
    calls = []
    answers = iter([page(more=True, cursor='next'), page([{'mergeQueueEntry': {'jump': True}}])])
    def run(argv, **kwargs):
        calls.append(argv)
        return result(next(answers))
    handled, note = queue_jump.attempt('o/n', 'a' * 40, {'node_id': 'PR', 'base': {'ref': 'main'}}, run=run)
    assert not handled and 'another jumped' in note
    assert 'cursor=next' in calls[1]


def test_uncertain_mutation_never_falls_back():
    answers = iter([page(), None])
    with pytest.raises(ephemeral.Refused, match='UNKNOWN'):
        queue_jump.attempt('o/n', 'a' * 40, {'node_id': 'PR', 'base': {'ref': 'main'}},
                           run=lambda *a, **k: result(next(answers)))


def test_receipt_uses_observed_jump_flag():
    node = {'isInMergeQueue': True, 'mergeQueueEntry': {'jump': True, 'position': 1, 'state': 'QUEUED'}}
    assert 'enqueued at front (jump)' in ephemeral.merge_outcome(node, 'o/n', 1, 'a' * 40)[1]
    node['mergeQueueEntry']['jump'] = False
    assert 'front' not in ephemeral.merge_outcome(node, 'o/n', 1, 'a' * 40)[1]
