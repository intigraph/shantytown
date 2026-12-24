"""Exercise the completed-task guard with offline combined status responses."""
from types import SimpleNamespace

import pytest

from shantytown import ci_red_notify, cli, ephemeral

HEAD = 'a' * 40
EVENT = dict(repo='org/project', head=HEAD, forge='forgejo')
RED = dict(context='lint', status='failure', id=300)


def green(count):
    return [dict(context=f'test-{i}', status='success', id=i) for i in range(1, count + 1)]


def forge(rows, head=HEAD, total=None, cap=50):
    """Serve status rows the way Forgejo pages them, with its row count."""
    rows = [dict(dict(url=f'https://forge.example/statuses/{head}'), **row) for row in rows]

    def api(path, *, counted=False):
        assert counted and path.startswith(f'repos/org/project/commits/{head}/statuses?')
        page = int(path.rsplit('page=', 1)[1])
        return rows[(page - 1) * cap:page * cap], len(rows) if total is None else total

    return api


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


@pytest.mark.parametrize('others', [0, 30, 50, 100, 120])
@pytest.mark.parametrize('first', [True, False])
def test_failure_is_found_on_any_page(guard, others, first):
    rows = [dict(RED, id=1000 if not first else 999), *green(others)]
    api = forge(rows if first else rows[::-1])
    guard(api)
    assert ci_red_notify.checks(EVENT, api) == ['lint']


@pytest.mark.parametrize('rows', [
    [dict(RED, url='https://forge.example/statuses/' + 'b' * 40)],
    [dict(RED, context=' ')],
    [RED, dict(RED, context='other', id=301, status='mystery')],
    [RED, RED],
    [dict(RED, id=None)],
])
def test_unproved_row_keeps_hold(guard, rows):
    with pytest.raises(ephemeral.Refused, match='CI UNKNOWN'):
        guard(forge(rows))
    with pytest.raises(ValueError, match='unproved'):
        ci_red_notify.checks(EVENT, forge(rows))


@pytest.mark.parametrize('total', [0, 2, True])
def test_wrong_count_keeps_hold(guard, total):
    with pytest.raises(ephemeral.Refused, match='CI UNKNOWN'):
        guard(forge([RED], total=total))


@pytest.mark.parametrize('rows', [
    [dict(RED, status='success')],
    [dict(RED, id=301, status='success'), RED],
])
def test_green_or_superseded_failure_keeps_hold(guard, rows):
    with pytest.raises(ephemeral.Refused, match='CI not red'):
        guard(forge(rows))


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


def test_matching_abbreviated_heads_are_not_proof():
    event = dict(EVENT, head=HEAD[:8])
    with pytest.raises(ValueError, match='identity'):
        ci_red_notify.checks(event, forge([RED], head=event['head']))


def test_spawn_api_passes_the_counted_read_through(monkeypatch):
    from shantytown import forge_lifecycle
    monkeypatch.setattr(cli, '_spawn_forge_files', lambda cfg: ['row'])
    monkeypatch.setattr(cli, '_spawn_forge_env', lambda cfg, rows, home: {})
    monkeypatch.setattr(forge_lifecycle, 'api', lambda rec, github, environ=None: forge([RED]))
    assert ci_red_notify.checks(EVENT, cli._spawn_api(dict(forge='forgejo'), object())) == ['lint']
