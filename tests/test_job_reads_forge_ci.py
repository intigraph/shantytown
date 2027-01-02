"""Forge tasks require fresh PR/run evidence before controller log access."""
import json
import sys

import pytest

from shantytown import ephemeral as eph, job_reads as reads

SHA = 'a' * 40
PREFIX = 'repos/owner/repo'


def task_page(tasks, total=None):
    return {'workflow_runs': tasks, 'total_count': len(tasks) if total is None else total}


@pytest.fixture
def bound():
    rec = dict(name='eph-task-abc123', job='task', harness='codex', forge='forgejo',
               state=eph.LIVE, repo='owner/repo', pr=7)
    repo = {'full_name': 'owner/repo'}
    pr = dict(number=7, head=dict(sha=SHA, repo=repo), base=dict(repo=repo))
    run = dict(id=34, index_in_repo=9, commit_sha=SHA, repository=repo,
               prettyref='#7', trigger_event='pull_request', is_fork_pull_request=False,
               status='failure', workflow_id='check.yml')
    task = dict(id=12, run_number=9, head_sha=SHA, name='tests', status='failure')
    responses = {
        f'{PREFIX}/pulls/7': pr,
        f'{PREFIX}/actions/runs/34': run,
        f'{PREFIX}/actions/tasks?limit=50&page=1': task_page([task]),
        f'{PREFIX}/actions/runs?head_sha={SHA}&limit=50&page=1': {'workflow_runs': [run]},
    }
    calls = []

    def request(path):
        calls.append(path)
        return json.dumps(responses[path])

    return rec, responses, calls, request


def test_run_success(bound):
    rec, _, calls, request = bound
    result = json.loads(reads.read(rec, 'ci-run', '34', request=request))
    assert result['id'] == 34
    assert result['complete'] is True
    assert result['jobs'] == [dict(id=12, name='tests', status='failure')]
    assert calls[-1] == f'{PREFIX}/pulls/7'


def test_log_success(bound, monkeypatch):
    rec, _, calls, request = bound
    def reader(repo, task, *, root):
        assert (repo, task) == ('owner/repo', '12')
        assert calls[-1] == f'{PREFIX}/pulls/7'
        return 'complete log'
    monkeypatch.setattr(reads, 'forge_log', reader)
    assert reads.read(rec, 'ci-log', '12', request=request) == 'complete log'


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
@pytest.mark.parametrize('field,value', [
    ('id', 35), ('commit_sha', 'b' * 40), ('prettyref', '#8'),
    ('is_fork_pull_request', True), ('is_fork_pull_request', None),
    ('repository', {'full_name': 'other/repo'}), ('trigger_event', 'schedule'),
    ('index_in_repo', '9'), ('index_in_repo', True),
])
def test_run_binding_refused(bound, monkeypatch, kind, identifier, field, value):
    rec, responses, _, request = bound
    responses[f'{PREFIX}/actions/runs/34'][field] = value
    monkeypatch.setattr(reads, 'forge_log', lambda *a: pytest.fail('unbound reader'))
    # A changed run ID is only invalid for a direct run read.
    if kind == 'ci-log' and field == 'id':
        responses[f'{PREFIX}/actions/runs/34']['id'] = '35'
    with pytest.raises(eph.Refused):
        reads.read(rec, kind, identifier, request=request)


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
@pytest.mark.parametrize('field,value', [('head_sha', 'b' * 40), ('run_number', 8)])
def test_task_binding_refused(bound, kind, identifier, field, value):
    rec, responses, _, request = bound
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1']['workflow_runs'][0][field] = value
    with pytest.raises(eph.Refused):
        reads.read(rec, kind, identifier, request=request)


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
def test_head_moved(bound, kind, identifier):
    rec, _, _, request = bound
    count = 0
    def moving(path):
        nonlocal count
        raw = request(path)
        if path.endswith('/pulls/7'):
            count += 1
            if count == 2:
                body = json.loads(raw)
                body['head']['sha'] = 'b' * 40
                return json.dumps(body)
        return raw
    with pytest.raises(eph.Refused, match='head moved'):
        reads.read(rec, kind, identifier, request=moving)


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
def test_exhausted_tasks_unknown(bound, monkeypatch, kind, identifier):
    rec, responses, _, request = bound
    monkeypatch.setattr(reads, 'FORGE_TASK_MAX_PAGES', 1)
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = task_page([
        dict(id=100-i, run_number=10, head_sha=SHA) for i in range(50)], total=51)
    with pytest.raises(eph.Refused, match='bound exhausted; response UNKNOWN'):
        reads.read(rec, kind, identifier, request=request)


def test_task_page_order_malformed(bound, monkeypatch):
    rec, responses, _, request = bound
    monkeypatch.setattr(reads, 'FORGE_TASK_MAX_PAGES', 2)
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = task_page([
        dict(id=100-i, run_number=10, head_sha=SHA) for i in range(50)], total=51)
    responses[f'{PREFIX}/actions/tasks?limit=50&page=2'] = task_page([dict(id=50, run_number=9, head_sha=SHA), dict(id=51, run_number=9, head_sha=SHA)], total=52)
    with pytest.raises(eph.Refused, match='ordering'):
        reads.read(rec, 'ci-run', '34', request=request)


@pytest.mark.parametrize('identifier', ['0', '../12', 'abc', '12?x=1'])
def test_non_numeric_refused(bound, identifier):
    rec, _, calls, request = bound
    with pytest.raises(eph.Refused, match='numeric'):
        reads.read(rec, 'ci-log', identifier, request=request)
    assert not calls


def test_reader_undeclared(monkeypatch):
    monkeypatch.delenv('SHANTY_FORGE_LOG_READER', raising=False)
    with pytest.raises(eph.Refused, match='not declared'):
        reads.forge_log('owner/repo', '12')


@pytest.mark.parametrize('program,expected,stalled', [
    ("print('complete')", 'complete\n', False),
    ("import sys; print('secret', file=sys.stderr); sys.exit(1)", None, False),
    ("print('x'*200)", None, False),
    ("import time; time.sleep(2)", None, True),
])
def test_reader_process_bounds(tmp_path, monkeypatch, program, expected, stalled):
    reader = tmp_path / 'reader'
    reader.write_text('#!' + sys.executable + '\n' + program + '\n')
    reader.chmod(0o700)
    monkeypatch.setenv('SHANTY_FORGE_LOG_READER', str(reader))
    monkeypatch.setattr(reads, 'CI_REQUEST_BYTES', 100)
    # Only the stalled reader tests the deadline. The other readers must
    # actually finish or a startup timeout could even pass a refusal case.
    if stalled:
        monkeypatch.setattr(reads, 'CI_REQUEST_SECONDS', 0.2)
    if expected:
        assert reads.forge_log('owner/repo', '12') == expected
    else:
        with pytest.raises(eph.Refused, match='UNKNOWN') as exc:
            reads.forge_log('owner/repo', '12')
        assert 'secret' not in str(exc.value)


def test_event_fallback(bound):
    rec, responses, _, request = bound
    run = responses[f'{PREFIX}/actions/runs/34']
    run['event'] = run.pop('trigger_event')
    assert json.loads(reads.read(rec, 'ci-run', '34', request=request))['id'] == 34


def test_reader_deployment_declaration(tmp_path, monkeypatch):
    reader = tmp_path / 'reader'
    reader.write_text('#!' + sys.executable + "\nprint('declared')\n")
    reader.chmod(0o700)
    (tmp_path / 'shantytown.toml').write_text(
        '[env]\nSHANTY_FORGE_LOG_READER = ' + json.dumps(str(reader)) + '\n')
    monkeypatch.setenv('SHANTY_FORGE_LOG_READER', '/missing/ambient-reader')
    assert reads.forge_log('owner/repo', '12', root=tmp_path) == 'declared\n'


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
def test_forge_main_red_remains_refused(bound, kind, identifier):
    rec, _, calls, request = bound
    from shantytown import pr_events as pe
    rec.update(pr=None, head=SHA, main_red_event=dict(
        repo=rec['repo'], head=SHA, branch='main', pr=None, job='task',
        reason='main-red', failing=['test'], red_at=None,
        observed_at='2026-12-03T06:00:00Z',
        event_id=pe.event_id(rec['repo'], 'main', SHA, 'task')))
    with pytest.raises(eph.Refused, match='forge action-run identity is not admitted'):
        reads.read(rec, kind, identifier, request=request)
    assert not calls


def test_run_task_scan_crosses_pages(bound):
    rec, responses, _, request = bound
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = task_page([
        dict(id=100-i, run_number=10, head_sha=SHA) for i in range(49)
    ] + [dict(id=51, run_number=9, head_sha=SHA, name='one', status='failure')], total=52)
    responses[f'{PREFIX}/actions/tasks?limit=50&page=2'] = task_page([
        dict(id=50, run_number=9, head_sha=SHA, name='two', status='success'),
        dict(id=49, run_number=8, head_sha='b'*40)], total=52)
    result = json.loads(reads.read(rec, 'ci-run', '34', request=request))
    assert [job['id'] for job in result['jobs']] == [51, 50]


def test_cli_passes_controller_root(bound, tmp_path, monkeypatch, capsys):
    from shantytown import cli
    from test_ephemeral import _st
    rec, _, _, request = bound
    root = tmp_path / 'controller'
    (root / 'crew').mkdir(parents=True)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(eph, 'read', lambda *a: rec)
    original = reads.read
    def read(*args, **kwargs):
        assert kwargs['root'] == root
        return original(*args, **kwargs, request=request)
    monkeypatch.setattr(reads, 'read', read)
    assert _st(root, '--read', 'ci-run', '--read-id', '34') == cli.OK
    assert json.loads(capsys.readouterr().out)['jobs'][0]['id'] == 12


def test_reader_argv(tmp_path, monkeypatch):
    reader = tmp_path / 'reader with spaces'
    reader.write_text('#!' + sys.executable + '\nimport sys, json\nprint(json.dumps(sys.argv[1:]))\n')
    reader.chmod(0o700)
    monkeypatch.setenv('SHANTY_FORGE_LOG_READER', str(reader))
    assert json.loads(reads.forge_log('owner/repo', '12')) == ['owner/repo', '12']


@pytest.mark.parametrize('value', ['reader', '/missing/reader'])
def test_reader_invalid_executable(monkeypatch, value):
    monkeypatch.setenv('SHANTY_FORGE_LOG_READER', value)
    with pytest.raises(eph.Refused, match='absolute executable'):
        reads.forge_log('owner/repo', '12')


def test_log_missing_task(bound):
    rec, responses, _, request = bound
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1']['workflow_runs'][0]['id'] = 11
    with pytest.raises(eph.Refused, match='not in the bound run'):
        reads.read(rec, 'ci-log', '12', request=request)


def test_run_page_cap_unknown(bound, monkeypatch):
    rec, responses, _, request = bound
    monkeypatch.setattr(reads, 'CI_MAX_PAGES', 1)
    responses[f'{PREFIX}/actions/runs?head_sha={SHA}&limit=50&page=1'] = {
        'workflow_runs': [dict(index_in_repo=i+10) for i in range(50)]}
    with pytest.raises(eph.Refused, match='run page bound exhausted; response UNKNOWN'):
        reads.read(rec, 'ci-log', '12', request=request)


@pytest.mark.parametrize('body', [[], {}, {'workflow_runs': []},
    {'workflow_runs': [], 'total_count': True},
    {'workflow_runs': [], 'total_count': -1},
    {'workflow_runs': [], 'total_count': 1}])
@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
def test_task_response_shape_refused(bound, body, kind, identifier):
    rec, responses, _, request = bound
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = body
    with pytest.raises(eph.Refused, match='tasks malformed; response UNKNOWN'):
        reads.read(rec, kind, identifier, request=request)


def test_run_scan_interleaved_rerun(bound):
    rec, responses, calls, request = bound
    tasks = [dict(id=100-i, run_number=10, head_sha=SHA) for i in range(48)]
    tasks += [dict(id=52, run_number=8, head_sha=SHA),
              dict(id=51, run_number=9, head_sha=SHA)]
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = task_page(tasks, total=51)
    responses[f'{PREFIX}/actions/tasks?limit=50&page=2'] = task_page([
        dict(id=50, run_number=9, head_sha=SHA)], total=51)
    result = json.loads(reads.read(rec, 'ci-run', '34', request=request))
    assert [job['id'] for job in result['jobs']] == [51, 50]
    assert f'{PREFIX}/actions/tasks?limit=50&page=2' in calls


def test_run_scan_interleaved_rerun_partial(bound, monkeypatch):
    rec, responses, _, request = bound
    monkeypatch.setattr(reads, 'FORGE_TASK_MAX_PAGES', 1)
    tasks = [dict(id=100-i, run_number=9, head_sha=SHA) for i in range(49)]
    tasks.append(dict(id=51, run_number=8, head_sha=SHA))
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = task_page(tasks, total=51)
    result = json.loads(reads.read(rec, 'ci-run', '34', request=request))
    assert result['complete'] is False
    assert len(result['jobs']) == 49


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
def test_task_scan_growing_shifted_page(bound, monkeypatch, kind, identifier):
    rec, responses, _, request = bound
    monkeypatch.setattr(reads, 'forge_log', lambda *a, **k: 'log')
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = task_page([
        dict(id=62-i, run_number=9, head_sha=SHA) for i in range(50)], total=51)
    responses[f'{PREFIX}/actions/tasks?limit=50&page=2'] = task_page([
        dict(id=13, run_number=9, head_sha=SHA),
        dict(id=12, run_number=9, head_sha=SHA)], total=52)
    result = reads.read(rec, kind, identifier, request=request)
    if kind == 'ci-log':
        assert result == 'log'
    else:
        body = json.loads(result)
        assert [job['id'] for job in body['jobs']] == list(range(62, 11, -1))
        assert body['complete'] is False


def test_task_scan_decreasing_total_refused(bound):
    rec, responses, _, request = bound
    responses[f'{PREFIX}/actions/tasks?limit=50&page=1'] = task_page([
        dict(id=100-i, run_number=9, head_sha=SHA) for i in range(50)], total=52)
    responses[f'{PREFIX}/actions/tasks?limit=50&page=2'] = task_page([
        dict(id=50, run_number=9, head_sha=SHA)], total=51)
    with pytest.raises(eph.Refused, match='tasks malformed; response UNKNOWN'):
        reads.read(rec, 'ci-run', '34', request=request)


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
@pytest.mark.parametrize('older_pages', [3, 7])
def test_internal_push_log_beyond_recent_tasks(bound, monkeypatch, kind, identifier, older_pages):
    rec, responses, calls, request = bound
    run = responses[f'{PREFIX}/actions/runs/34']
    run.update(trigger_event='push', event='push', prettyref='feature')
    for page in range(1, older_pages + 2):
        tasks = ([dict(id=12 + (older_pages - page + 2) * 50 - i,
                       run_number=10, head_sha='b' * 40) for i in range(50)]
                 if page <= older_pages else
                 [dict(id=12, run_number=9, head_sha=SHA, name='tests', status='failure')])
        responses[f'{PREFIX}/actions/tasks?limit=50&page={page}'] = task_page(
            tasks, total=older_pages * 50 + 1)
    monkeypatch.setattr(reads, 'forge_log', lambda repo, task, **kw: f'failing log {task}')
    result = reads.read(rec, kind, identifier, request=request)
    assert f'{PREFIX}/actions/runs/34' not in calls
    if kind == 'ci-log':
        assert result == 'failing log 12'
    else:
        assert json.loads(result)['jobs'] == [dict(id=12, name='tests', status='failure')]
        assert json.loads(result)['complete'] is True


@pytest.mark.parametrize('field,value', [('commit_sha', 'b' * 40),
    ('repository', {'full_name': 'other/repo'}), ('is_fork_pull_request', True)])
@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12')])
def test_internal_push_foreign_binding_refused(bound, monkeypatch, field, value, kind, identifier):
    rec, responses, _, request = bound
    responses[f'{PREFIX}/actions/runs/34'].update(
        trigger_event='push', prettyref='feature', **{field: value})
    monkeypatch.setattr(reads, 'forge_log', lambda *a, **kw: pytest.fail('foreign log read'))
    with pytest.raises(eph.Refused):
        reads.read(rec, kind, identifier, request=request)
