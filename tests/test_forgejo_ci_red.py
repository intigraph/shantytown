"""Exercise the completed-task guard with offline combined status responses."""
from types import SimpleNamespace

import pytest

from shantytown import ci_red_notify, cli, ephemeral

HEAD = 'a' * 40
EVENT = dict(repo='org/project', head=HEAD, forge='forgejo')
PATH = f'repos/org/project/commits/{HEAD}/status'
RED = dict(context='lint', status='failure', id=30)


def combined(*rows, **fields):
    return dict(dict(sha=HEAD, statuses=list(rows), total_count=len(rows)), **fields)


@pytest.fixture
def guard(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    rec = dict(repo=EVENT['repo'], pr=1, item='work-1', forge='forgejo')
    prior = dict(rec, name='prior', ended_at=1, result=dict(verdict='done'),
                 end_publication=dict(state='published', head=HEAD))
    monkeypatch.setattr(ephemeral, 'latest_task_report', lambda root, item: prior)
    monkeypatch.setattr(cli, '_spawn_changes_requested_since', lambda *args: False)

    def run(api):
        monkeypatch.setattr(cli, '_spawn_api', lambda rec, cfg: api)
        cli._spawn_done_head_guard(SimpleNamespace(root=tmp_path), rec, dict(head=HEAD))
        assert 'despite_done' not in rec

    return run


def test_failure_beyond_default_page_lifts_hold(guard):
    rows = [dict(context=f'test-{i}', status='success', id=i) for i in range(1, 30)]
    rows.append(RED)

    def api(path):
        if path == PATH:
            return combined(*rows[:20], total_count=30, state='failure')
        assert path == PATH + '?limit=50&page=1'
        return combined(*rows, state='failure')

    guard(api)
    assert ci_red_notify.checks(EVENT, api) == ['lint']


def test_second_page_is_bound_to_same_head(guard):
    rows = [dict(context=f'test-{i}', state='success') for i in range(50)]
    pages = {PATH + '?limit=50&page=1': combined(*rows, total_count=51),
             PATH + '?limit=50&page=2': combined(RED, total_count=51)}
    guard(pages.__getitem__)
    pages[PATH + '?limit=50&page=2']['sha'] = 'b' * 40
    with pytest.raises(ephemeral.Refused, match='CI UNKNOWN'):
        guard(pages.__getitem__)


@pytest.mark.parametrize('response', [
    combined(RED, sha='b' * 40),
    combined(dict(RED, sha='b' * 40)),
    combined(dict(RED, context=' ')),
    combined(dict(RED, state='success')),
    combined(RED, dict(context='other', status='mystery')),
    combined(RED, total_count=2),
    combined(RED, total_count=True),
    combined(RED, total_count=101),
    combined(RED, state='success'),
    combined(state='failure'),
    combined(RED, dict(RED, status='success')),
])
def test_unproved_red_keeps_hold(guard, response):
    with pytest.raises(ephemeral.Refused, match='CI UNKNOWN'):
        guard(lambda path: response)


@pytest.mark.parametrize('rows', [
    [dict(RED, status='success')],
    [dict(RED, id=31, status='success'), dict(RED, state='failure')],
])
def test_green_or_superseded_failure_keeps_hold(guard, rows):
    with pytest.raises(ephemeral.Refused, match='CI not red'):
        guard(lambda path: combined(*rows, state='success'))


def test_github_still_uses_exact_commit_rollup():
    contexts = dict(pageInfo=dict(hasNextPage=False), nodes=[
        dict(__typename='StatusContext', context='build', state='ERROR')])
    commit = dict(oid=HEAD, statusCheckRollup=dict(contexts=contexts))

    def api(path, *args):
        assert path == 'graphql'
        return dict(data=dict(repository=dict(object=commit)))

    event = dict(EVENT, forge='github')
    assert ci_red_notify.checks(event, api) == ['build']
    contexts['pageInfo']['hasNextPage'] = True
    with pytest.raises(ValueError, match='incomplete'):
        ci_red_notify.checks(event, api)


@pytest.mark.parametrize('fields', [dict(total_count=52), dict(state='unknown'),
                                    dict(state='success')])
def test_inconsistent_second_page_keeps_hold(guard, fields):
    rows = [dict(context=f'test-{i}', state='success') for i in range(50)]
    second = combined(RED, total_count=51, state='failure')
    second.update(fields)
    pages = {PATH + '?limit=50&page=1': combined(*rows, total_count=51, state='success'),
             PATH + '?limit=50&page=2': second}
    with pytest.raises(ephemeral.Refused, match='CI UNKNOWN'):
        guard(pages.__getitem__)


def test_combined_failure_needs_coverage(guard):
    with pytest.raises(ephemeral.Refused, match='CI UNKNOWN'):
        guard(lambda path: dict(sha=HEAD, state='failure', statuses=[RED]))


def test_matching_abbreviated_heads_are_not_proof():
    event = dict(EVENT, head=HEAD[:8])
    with pytest.raises(ValueError, match='head'):
        ci_red_notify.checks(event, lambda path: combined(RED, sha=event['head']))
