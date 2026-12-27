"""Own-PR reads succeed; unbound identities, paths and methods say no."""
import json
import subprocess

import pytest

from shantytown import ephemeral as eph, job_reads as reads

SHA = 'a' * 40


@pytest.fixture
def bound():
    rec = dict(name='eph-task-abc123', job='task', harness='codex',
               state=eph.LIVE, repo='owner/repo', pr=7)
    prefix = 'repos/owner/repo'
    repo = {'full_name': rec['repo']}
    responses = {
        f'{prefix}/pulls/7': dict(number=7, head=dict(sha=SHA, repo=repo), base=dict(repo=repo)),
        f'{prefix}/actions/jobs/12': dict(id=12, run_id=34, head_sha=SHA),
        f'{prefix}/actions/runs/34': dict(id=34, head_sha=SHA, repository=repo,
                                        head_repository=repo, pull_requests=[dict(number=7)]),
    }
    calls = []

    def request(path):
        calls.append(path)
        return json.dumps(responses[path]) if path in responses else 'result'

    return rec, responses, calls, request


@pytest.mark.parametrize('kind,identifier,suffix', [
    ('pr', None, 'pulls/7'), ('pr-comments', None, 'issues/7/comments'),
    ('review-comments', None, 'pulls/7/comments'),
    ('reviews', None, 'pulls/7/reviews'), ('commit', SHA, 'commits/' + SHA),
    ('ci-log', '12', 'actions/jobs/12/logs'),
    ('ci-run', '34', 'actions/runs/34/jobs'),
])
def test_own_pr_reads(bound, kind, identifier, suffix):
    rec, _, calls, request = bound
    reads.read(rec, kind, identifier, request=request)
    assert calls[-1] == 'repos/owner/repo/' + suffix
    assert all(p.startswith('repos/owner/repo/') for p in calls)


@pytest.mark.parametrize('kind,identifier', [
    ('POST', None), ('repos/other/repo', None), ('ci-log', '--method=POST'),
    ('ci-log', '12?repo=other/repo'), ('ci-log', '../12'), ('ci-log', '0'),
    ('pr', '--method=POST'), ('commit', 'HEAD'),
])
def test_no_path_or_method_input(bound, kind, identifier):
    rec, _, calls, request = bound
    with pytest.raises(eph.Refused):
        reads.read(rec, kind, identifier, request=request)
    assert calls == []


@pytest.mark.parametrize('part,field,value', [
    ('pulls/7', 'number', 8),
    ('pulls/7', 'head', dict(sha=SHA, repo=dict(full_name='other/repo'))),
    ('actions/jobs/12', 'id', 13), ('actions/jobs/12', 'run_id', '../34'),
    ('actions/jobs/12', 'head_sha', 'b' * 40),
    ('actions/runs/34', 'id', 35), ('actions/runs/34', 'head_sha', 'b' * 40),
    ('actions/runs/34', 'repository', dict(full_name='other/repo')),
    ('actions/runs/34', 'head_repository', dict(full_name='other/repo')),
    ('actions/runs/34', 'pull_requests', [dict(number=8)]),
])
def test_unbound_ci_log_never_requested(bound, part, field, value):
    rec, responses, calls, request = bound
    responses['repos/owner/repo/' + part][field] = value
    with pytest.raises(eph.Refused):
        reads.read(rec, 'ci-log', '12', request=request)
    assert not any(p.endswith('/logs') for p in calls)


@pytest.mark.parametrize('override', [dict(state=eph.DONE), dict(job='review'),
    dict(uid_binding={'uid': 1}), dict(repo='owner/repo/../../other'), dict(pr=None)])
def test_wrong_job_cannot_read(bound, override):
    rec, _, calls, request = bound
    with pytest.raises(eph.Refused):
        reads.read(dict(rec, **override), 'pr', request=request)
    assert calls == []


def test_other_commit_refused(bound):
    rec, _, calls, request = bound
    with pytest.raises(eph.Refused):
        reads.read(rec, 'commit', 'b' * 40, request=request)
    assert len(calls) == 1


def test_transport_is_explicit_get(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kw:
                        calls.append(argv) or subprocess.CompletedProcess(argv, 0, 'log', ''))
    assert reads.get('repos/owner/repo/actions/jobs/12/logs') == 'log'
    assert calls == [['gh', 'api', '--method', 'GET', 'repos/owner/repo/actions/jobs/12/logs']]


def test_transport_error_does_not_print_credentials(monkeypatch):
    monkeypatch.setattr(subprocess, 'run', lambda argv, **kw:
                        subprocess.CompletedProcess(argv, 1, '', 'secret'))
    with pytest.raises(eph.Refused, match='UNKNOWN') as error:
        reads.get('repos/owner/repo/pulls/7')
    assert 'secret' not in str(error.value)


def test_policy_keeps_direct_api_forbidden():
    rec = dict(name='eph-task-abc123', job='task', harness='codex', repo='owner/repo', pr=7)
    rules = eph.codex_job_rules(rec, unattended=False)
    assert 'pattern=["st", "agent", "spawn", "--read"], decision="allow"' in rules
    assert 'pattern=["gh", "api"], decision="forbidden"' in rules
    assert '"--read"' not in eph.codex_job_rules(dict(rec, pr=None), unattended=False)


def test_cli_requires_bound_identity(bound, tmp_path, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    root = tmp_path / 'controller'
    (root / 'crew').mkdir(parents=True)
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: None)
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: None)
    monkeypatch.setattr(reads, 'read', lambda *a: pytest.fail('unbound read'))
    assert _st(root, '--read', 'pr') == cli.REFUSED


def test_cli_dispatches_own_record(bound, tmp_path, monkeypatch, capsys):
    from shantytown import cli
    from test_ephemeral import _st
    rec, _, calls, request = bound
    root = tmp_path / 'controller'
    (root / 'crew').mkdir(parents=True)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(eph, 'read', lambda *a: rec)
    original = reads.read
    monkeypatch.setattr(reads, 'read', lambda *a: original(*a, request=request))
    assert _st(root, '--read', 'ci-log', '--read-id', '12') == cli.OK
    assert calls[-1].endswith('/actions/jobs/12/logs')


@pytest.mark.parametrize('extra', [('--method', 'POST'), ('--read', 'push'),
    ('--publish',)])
def test_cli_rejects_transport_or_write_flags(tmp_path, extra):
    from test_ephemeral import _st
    with pytest.raises(SystemExit):
        _st(tmp_path, '--read', 'pr', *extra)


def test_cli_refuses_cross_repo_override(tmp_path):
    from shantytown import cli
    from test_ephemeral import _st
    root = tmp_path / 'controller'
    (root / 'crew').mkdir(parents=True)
    assert _st(root, '--read', 'pr', '--repo', 'other/repo') == cli.REFUSED


@pytest.mark.parametrize('part,field,value', [
    ('actions/runs/34', 'id', 35), ('actions/runs/34', 'head_sha', 'b' * 40),
    ('actions/runs/34', 'repository', dict(full_name='other/repo')),
    ('actions/runs/34', 'head_repository', dict(full_name='other/repo')),
    ('actions/runs/34', 'pull_requests', [dict(number=8)]),
])
def test_unbound_ci_run_jobs_never_requested(bound, part, field, value):
    rec, responses, calls, request = bound
    responses['repos/owner/repo/' + part][field] = value
    with pytest.raises(eph.Refused):
        reads.read(rec, 'ci-run', '34', request=request)
    assert not any(p.endswith('/jobs') for p in calls)


@pytest.mark.parametrize('kind,identifier', [
    ('review-comments', '7'), ('review-comments', '--method=POST'),
    ('ci-run', '34?repo=other/repo'), ('ci-run', '--method=POST'), ('ci-run', None),
])
def test_new_kinds_take_no_path_or_method(bound, kind, identifier):
    rec, _, calls, request = bound
    with pytest.raises(eph.Refused):
        reads.read(rec, kind, identifier, request=request)
    assert calls == []


def test_pr_triage_names_bound_reads_and_keeps_direct_api_forbidden():
    """Triage jobs reached for raw `gh api` when the prompt named no read verb."""
    rec = dict(name='eph-triage-abc123', job='triage', harness='codex',
               state=eph.LIVE, repo='owner/repo', pr=7)
    rules = eph.codex_job_rules(rec, unattended=False)
    assert '["st", "agent", "spawn", "--read"], decision="allow"' in rules
    assert 'pattern=["gh", "api"], decision="forbidden"' in rules
    assert 'review-comments' in eph._PR_TRIAGE and 'ci-run' in eph._PR_TRIAGE


@pytest.fixture
def discovery(bound):
    rec, responses, calls, request = bound
    responses[f'repos/owner/repo/actions/runs?head_sha={SHA}&per_page=100&page=1'] = {
        'total_count': 1, 'workflow_runs': [responses['repos/owner/repo/actions/runs/34']]}
    responses['repos/owner/repo/actions/runs/34/jobs?filter=latest&per_page=100&page=1'] = {
        'total_count': 1, 'jobs': [dict(id=12, run_id=34, head_sha=SHA,
                                      name='test', status='completed', conclusion='failure',
                                      logs='DO NOT RETURN', arbitrary='SECRET')]}
    return bound


def test_exact_head_discovery_metadata_only(discovery):
    rec, _, calls, request = discovery
    body = json.loads(reads.read(rec, 'ci-runs', SHA, request=request))
    assert body['complete'] and body['head_sha'] == SHA
    assert body['runs'][0]['jobs'][0] == dict(id=12, name='test', status='completed', conclusion='failure')
    assert not any(p.endswith('/logs') for p in calls)
    assert 'SECRET' not in str(body)
    assert calls[-1].endswith('/pulls/7')


def test_discovery_foreign_requested_head(discovery):
    rec, _, calls, request = discovery
    with pytest.raises(eph.Refused, match='current job PR head'):
        reads.read(rec, 'ci-runs', 'b'*40, request=request)
    assert len(calls) == 1


@pytest.mark.parametrize('collection', ['workflow_runs', 'jobs'])
def test_discovery_pagination_bound(discovery, collection):
    rec, responses, calls, request = discovery
    key = next(k for k, v in responses.items() if isinstance(v, dict) and collection in v)
    responses[key]['total_count'] = reads.CI_PAGE_SIZE * reads.CI_MAX_PAGES + 1
    with pytest.raises(eph.Refused, match='cap 300 exceeded: total_count 301'):
        reads.read(rec, 'ci-runs', SHA, request=request)
    assert not any('&page=2' in p for p in calls)


@pytest.mark.parametrize('field,value', [('head_sha', 'b'*40),
    ('repository', {'full_name':'foreign/repo'}), ('pull_requests', [])])
def test_discovery_foreign_run_before_jobs(discovery, field, value):
    rec, responses, calls, request = discovery
    responses['repos/owner/repo/actions/runs/34'][field] = value
    with pytest.raises(eph.Refused):
        reads.read(rec, 'ci-runs', SHA, request=request)
    assert not any('/jobs?' in p for p in calls)


def test_discovery_foreign_job(discovery):
    rec, responses, _, request = discovery
    responses['repos/owner/repo/actions/runs/34/jobs?filter=latest&per_page=100&page=1']['jobs'][0]['head_sha']='b'*40
    with pytest.raises(eph.Refused):
        reads.read(rec, 'ci-runs', SHA, request=request)


@pytest.mark.parametrize('wrong_head', [False, True])
def test_discovery_forgejo_combined_status(discovery, wrong_head):
    rec, responses, calls, request = discovery
    row = dict(id=1, context='lint', status='pending',
               url='https://forge.example/statuses/' + ('b' * 40 if wrong_head else SHA))
    counted = lambda path, counted: ([row], 1)
    if wrong_head:
        with pytest.raises(eph.Refused, match='unproved'):
            reads.read(dict(rec, forge='forgejo'), 'ci-runs', SHA, request=request, counted=counted)
    else:
        assert json.loads(reads.read(dict(rec, forge='forgejo'), 'ci-runs', SHA, request=request,
                                    counted=counted)) == dict(
            sha=SHA, state='pending', total_count=1, statuses=[row])
    assert not any('/actions/' in path for path in calls)


def test_discovery_head_movement_invalidates_result(discovery):
    rec, responses, calls, request = discovery
    def moving(path):
        if path.endswith('/pulls/7') and calls:
            return json.dumps({'head': {'sha':'b'*40}})
        return request(path)
    with pytest.raises(eph.Refused, match='head changed'):
        reads.read(rec, 'ci-runs', SHA, request=moving)


@pytest.mark.parametrize('size', [1, 76_000, reads.CI_REQUEST_BYTES, reads.CI_REQUEST_BYTES + 1])
def test_discovery_transport_bounds(monkeypatch, size):
    payload = 'x' * size
    import sys
    original = subprocess.Popen
    monkeypatch.setattr(subprocess, 'Popen', lambda argv, **kw:
                        original([sys.executable, '-c', f'import sys;sys.stdout.write("x" * {size})'], **kw))
    if len(payload) > reads.CI_REQUEST_BYTES:
        with pytest.raises(eph.Refused, match='byte bound'):
            reads.bounded_get('fixed')
    else:
        assert reads.bounded_get('fixed') == payload


def test_discovery_invalid_json_unknown(discovery):
    rec, _, _, request = discovery
    with pytest.raises(eph.Refused, match='malformed'):
        reads.read(rec, 'ci-runs', SHA, request=lambda p: '{' if 'head_sha=' in p else request(p))


def test_cli_discovery_kind(discovery, tmp_path, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    rec, _, _, request = discovery
    root = tmp_path / 'controller'
    (root / 'crew').mkdir(parents=True)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(eph, 'read', lambda *a: rec)
    original = reads.read
    monkeypatch.setattr(reads, 'read', lambda *a: original(*a, request=request))
    assert _st(root, '--read', 'ci-runs', '--read-id', SHA) == cli.OK


@pytest.mark.parametrize('collection,count,page_size', [
    ('jobs', 39, 20), ('jobs', 201, 100), ('workflow_runs', 101, 100),
])
def test_discovery_complete_multiple_pages(discovery, monkeypatch, collection, count, page_size):
    rec, responses, calls, request = discovery
    monkeypatch.setattr(reads, 'CI_PAGE_SIZE', page_size)
    run = responses['repos/owner/repo/actions/runs/34']
    job = dict(id=12, run_id=34, head_sha=SHA, name='test')
    if collection == 'workflow_runs':
        rows = [dict(run, id=1000 + i) for i in range(count)]
        for row in rows:
            responses[f"repos/owner/repo/actions/runs/{row['id']}/jobs?filter=latest&per_page={page_size}&page=1"] = {
                'total_count': 0, 'jobs': []}
        path = f'repos/owner/repo/actions/runs?head_sha={SHA}'
    else:
        rows = [dict(job, id=1000 + i) for i in range(count)]
        path = 'repos/owner/repo/actions/runs/34/jobs?filter=latest'
        responses[f'repos/owner/repo/actions/runs?head_sha={SHA}&per_page={page_size}&page=1'] = {
            'total_count': 1, 'workflow_runs': [run]}
    for offset in range(0, count, page_size):
        responses[f'{path}&per_page={page_size}&page={offset // page_size + 1}'] = {
            'total_count': count, collection: rows[offset:offset + page_size]}
    body = json.loads(reads.read(rec, 'ci-runs', SHA, request=request))
    actual = body['runs'] if collection == 'workflow_runs' else body['runs'][0]['jobs']
    assert body['complete'] and len(actual) == count
    assert any('&page=2' in call for call in calls)


def test_discovery_large_run_metadata(discovery):
    rec, responses, _, request = discovery
    responses['repos/owner/repo/actions/runs/34']['unused'] = 'x' * 76_000
    assert json.loads(reads.read(rec, 'ci-runs', SHA, request=request))['complete']


@pytest.mark.parametrize('fault', ['changed-total', 'duplicate', 'short-page'])
def test_discovery_incomplete_pagination(discovery, monkeypatch, fault):
    rec, responses, _, request = discovery
    monkeypatch.setattr(reads, 'CI_PAGE_SIZE', 1)
    path = 'repos/owner/repo/actions/runs/34/jobs?filter=latest&per_page=1'
    job = dict(id=12, run_id=34, head_sha=SHA)
    responses[f'repos/owner/repo/actions/runs?head_sha={SHA}&per_page=1&page=1'] = {
        'total_count': 1, 'workflow_runs': [responses['repos/owner/repo/actions/runs/34']]}
    responses[path + '&page=1'] = {'total_count': 2, 'jobs': [job]}
    responses[path + '&page=2'] = {
        'total_count': 3 if fault == 'changed-total' else 2,
        'jobs': [] if fault == 'short-page' else [dict(job, id=12 if fault == 'duplicate' else 13)]}
    with pytest.raises(eph.Refused, match='pagination'):
        reads.read(rec, 'ci-runs', SHA, request=request)


def test_discovery_total_budget_includes_pr_checks(discovery, monkeypatch):
    rec, _, calls, request = discovery
    # All individual responses fit; the final PR check exceeds the aggregate.
    baseline = reads.read(rec, 'ci-runs', SHA, request=request)
    assert json.loads(baseline)['complete']
    total = sum(len(request(path).encode('utf-8')) for path in list(calls))
    monkeypatch.setattr(reads, 'CI_TOTAL_BYTES', total - 1)
    with pytest.raises(eph.Refused, match='byte bound'):
        reads.read(rec, 'ci-runs', SHA, request=request)


def test_discovery_transport_deadline(monkeypatch):
    import sys
    original = subprocess.Popen
    monkeypatch.setattr(reads, 'CI_REQUEST_SECONDS', 0.05)
    monkeypatch.setattr(subprocess, 'Popen', lambda argv, **kw:
                        original([sys.executable, '-c', 'import time; time.sleep(10)'], **kw))
    with pytest.raises(eph.Refused, match='deadline'):
        reads.bounded_get('fixed')


@pytest.fixture
def main_red(discovery):
    from shantytown import pr_events as pe
    rec, responses, calls, request = discovery
    rec.update(pr=None, head=SHA, main_red_event=dict(
        repo=rec['repo'], head=SHA, branch='main', pr=None, job='task',
        reason='main-red', failing=['test'], red_at=None,
        observed_at='2026-12-03T06:00:00Z',
        event_id=pe.event_id(rec['repo'], 'main', SHA, 'task')))
    responses['repos/owner/repo/actions/runs/34'].update(event='push', head_branch='main')
    old = f'repos/owner/repo/actions/runs?head_sha={SHA}&per_page=100&page=1'
    responses[old.replace('&per_page', '&event=push&per_page')] = responses.pop(old)
    return discovery


@pytest.mark.parametrize('kind,identifier', [
    ('ci-runs', SHA), ('commit', SHA), ('ci-run', '34'), ('ci-log', '12')])
def test_main_red_reads(main_red, kind, identifier):
    rec, _, calls, request = main_red
    result = reads.read(rec, kind, identifier, request=request)
    assert result
    assert not any('/pulls/' in p for p in calls)
    if kind == 'ci-runs':
        assert json.loads(result)['runs'][0]['id'] == 34


@pytest.mark.parametrize('kind', ['pr', 'pr-comments', 'review-comments', 'reviews'])
def test_main_red_has_no_pr(main_red, kind):
    rec, _, calls, request = main_red
    with pytest.raises(eph.Refused, match='no PR on a main-red binding'):
        reads.read(rec, kind, request=request)
    assert calls == []


@pytest.mark.parametrize('kind', ['commit', 'ci-runs'])
def test_main_red_other_sha(main_red, kind):
    rec, _, calls, request = main_red
    with pytest.raises(eph.Refused, match='main-red head'):
        reads.read(rec, kind, 'b' * 40, request=request)
    assert calls == []


@pytest.mark.parametrize('field,value', [('repo', 'other/repo'), ('head', 'b'*40),
    ('event_id', '0'*64), ('reason', 'ci-red'), ('branch', '../main')])
def test_main_red_invalid_event(main_red, field, value):
    rec, _, calls, request = main_red
    rec['main_red_event'][field] = value
    with pytest.raises(eph.Refused):
        reads.read(rec, 'commit', SHA, request=request)
    assert calls == []


@pytest.mark.parametrize('kind,identifier', [('ci-run', '34'), ('ci-log', '12'), ('ci-runs', SHA)])
@pytest.mark.parametrize('field,value', [('head_branch', 'other'), ('event', 'pull_request'),
    ('head_repository', {'full_name': 'fork/repo'}),
    ('repository', {'full_name': 'other/repo'}), ('head_sha', 'b'*40)])
def test_main_red_foreign_run(main_red, kind, identifier, field, value):
    rec, responses, calls, request = main_red
    responses['repos/owner/repo/actions/runs/34'][field] = value
    if kind == 'ci-runs':
        assert json.loads(reads.read(rec, kind, identifier, request=request))['runs'] == []
    else:
        with pytest.raises(eph.Refused, match='main-red head/branch'):
            reads.read(rec, kind, identifier, request=request)
    assert not any(p.endswith('/logs') or p.endswith('/jobs') or '/jobs?' in p for p in calls)


def test_main_red_wrong_job_head(main_red):
    rec, responses, calls, request = main_red
    responses['repos/owner/repo/actions/jobs/12']['head_sha'] = 'b'*40
    with pytest.raises(eph.Refused):
        reads.read(rec, 'ci-log', '12', request=request)
    assert not any(p.endswith('/logs') for p in calls)


def test_main_red_missing_event(main_red):
    rec, _, calls, request = main_red
    del rec['main_red_event']
    with pytest.raises(eph.Refused):
        reads.read(rec, 'ci-runs', SHA, request=request)
    assert calls == []


def test_main_red_codex_rules(main_red):
    rec, _, _, _ = main_red
    rules = eph.codex_job_rules(rec, unattended=False)
    assert '["st", "agent", "spawn", "--read"], decision="allow"' in rules
    assert '["gh", "api"], decision="forbidden"' in rules
    assert '["st", "agent", "spawn", "--publish"], decision="allow"' not in rules
    rec['main_red_event']['head'] = 'b'*40
    assert '"--read"' not in eph.codex_job_rules(rec, unattended=False)


@pytest.mark.parametrize('override', [dict(state=eph.DONE), dict(uid_binding={'uid': 1}),
                                     dict(forge='forgejo'), dict(job='review')])
def test_main_red_common_gates(main_red, override):
    rec, _, calls, request = main_red
    with pytest.raises(eph.Refused):
        reads.read(dict(rec, **override), 'commit', SHA, request=request)
    assert calls == []


def test_main_red_discovery_bound(main_red):
    rec, responses, _, request = main_red
    key = next(k for k in responses if '&event=push' in k)
    responses[key]['total_count'] = 301
    with pytest.raises(eph.Refused, match='UNKNOWN'):
        reads.read(rec, 'ci-runs', SHA, request=request)


@pytest.mark.parametrize('field,value', [('repo', 'other/repo'), ('head', 'b'*40)])
def test_main_red_valid_event_must_match_record(main_red, field, value):
    rec, _, calls, request = main_red
    rec[field] = value
    with pytest.raises(eph.Refused):
        reads.read(rec, 'commit', SHA, request=request)
    assert calls == []


@pytest.fixture
def fake_discovery_gh(tmp_path, monkeypatch):
    executable = tmp_path / 'gh'
    counter = tmp_path / 'attempts'
    monkeypatch.setenv('PATH', str(tmp_path))

    def configure(statuses, diagnostic=''):
        import sys
        executable.write_text(
            f'#!{sys.executable}\n'
            'from pathlib import Path\nimport sys\n'
            f'p = Path({str(counter)!r})\n'
            'n = int(p.read_text()) if p.exists() else 0\n'
            'p.write_text(str(n + 1))\n'
            f'statuses = {statuses!r}\n'
            'status = statuses[min(n, len(statuses) - 1)]\n'
            f'sys.stderr.buffer.write({diagnostic!r}.encode() + '
            'f"gh: Server Error (HTTP {status})".encode())\n'
            'sys.stdout.write("discard" if status else "{}")\n'
            'sys.exit(1 if status else 0)\n')
        executable.chmod(0o755)
        return counter
    return configure


@pytest.mark.parametrize('status', [502, 503, 429])
def test_discovery_transient_retry(fake_discovery_gh, monkeypatch, status):
    monkeypatch.setattr(reads, 'CI_RETRY_DELAYS', (0, 0))
    counter = fake_discovery_gh([status, 0])
    assert reads.bounded_get('repos/owner/repo/actions/runs?head_sha=x') == '{}'
    assert counter.read_text() == '2'


@pytest.mark.parametrize('path,kind', [
    ('repos/owner/repo/actions/runs?head_sha=x', 'runs list'),
    ('repos/owner/repo/actions/runs/1/jobs?filter=latest', 'run jobs'),
    ('repos/owner/repo/actions/runs/1', 'run'),
    ('repos/owner/repo/pulls/1', 'pull')])
def test_discovery_retry_exhausted(fake_discovery_gh, monkeypatch, path, kind):
    monkeypatch.setattr(reads, 'CI_RETRY_DELAYS', (0, 0))
    counter = fake_discovery_gh([502])
    with pytest.raises(eph.Refused, match=f'{kind}.*HTTP 502.*UNKNOWN'):
        reads.bounded_get(path)
    assert counter.read_text() == '3'


def test_discovery_no_retry_404(fake_discovery_gh):
    counter = fake_discovery_gh([404])
    with pytest.raises(eph.Refused, match='HTTP 404.*UNKNOWN'):
        reads.bounded_get('repos/owner/repo/pulls/1')
    assert counter.read_text() == '1'


def test_discovery_backoff_deadline(monkeypatch):
    import time
    from unittest.mock import Mock

    # Deliver the retryable response before evaluating the backoff. A real
    # transport timeout produces the same refusal without testing the retry.
    attempt = Mock(return_value=(1, b'', 'gh: Server Error (HTTP 502)'))
    monkeypatch.setattr(reads, '_bounded_attempt', attempt)
    monkeypatch.setattr(time, 'monotonic', lambda: 0.0)
    monkeypatch.setattr(time, 'sleep', lambda _: pytest.fail('backoff exceeds budget'))
    monkeypatch.setattr(reads, 'CI_REQUEST_SECONDS', 0.3)
    with pytest.raises(eph.Refused, match='deadline.*UNKNOWN'):
        reads.bounded_get('repos/owner/repo/pulls/1')
    attempt.assert_called_once()


def test_discovery_stderr_secret_free(fake_discovery_gh, monkeypatch):
    monkeypatch.setattr(reads, 'CI_RETRY_DELAYS', (0, 0))
    fake_discovery_gh([502], 'https://user:secret@example.com token=secret\n' + 'x' * 100_000)
    with pytest.raises(eph.Refused) as error:
        reads.bounded_get('repos/owner/repo/pulls/1')
    assert 'secret' not in str(error.value)
    assert '\n' not in str(error.value)
    assert len(str(error.value).encode()) <= 2048


def test_discovery_connection_reset_retry(fake_discovery_gh, monkeypatch):
    monkeypatch.setattr(reads, 'CI_RETRY_DELAYS', (0, 0))
    # A reset without a recognized HTTP status is the only non-HTTP retry class.
    counter = fake_discovery_gh([-1, 0], 'read: connection reset by peer')
    assert reads.bounded_get('repos/owner/repo/pulls/1') == '{}'
    assert counter.read_text() == '2'


def test_discovery_stderr_capture_bound(fake_discovery_gh):
    import time
    fake_discovery_gh([404], 'x' * 100_000)
    code, _, diagnostic = reads._bounded_attempt('fixed', time.monotonic() + 5, 'request')
    assert code == 1
    assert len(diagnostic.encode()) == reads.CI_STDERR_BYTES


def test_forgejo_commit_uses_git_endpoint(bound):
    rec, _, calls, request = bound
    reads.read(dict(rec, forge='forgejo'), 'commit', SHA, request=request)
    assert calls[-1] == 'repos/owner/repo/git/commits/' + SHA


def test_large_discovery_prioritizes_red_and_pending(discovery):
    rec, responses, _, request = discovery
    jobs = [dict(id=1000 + i, run_id=34, head_sha=SHA, name=f'test-{i}',
                 status='completed', conclusion='success',
                 steps=[{'output': 'x' * 20_000}]) for i in range(99)]
    jobs[-2].update(conclusion='failure')
    jobs[-1].update(status='queued', conclusion=None)
    responses['repos/owner/repo/actions/runs/34/jobs?filter=latest&per_page=100&page=1'] = {
        'total_count': len(jobs), 'jobs': jobs}
    result = json.loads(reads.read(rec, 'ci-runs', SHA, request=request))
    assert [j['id'] for j in result['runs'][0]['jobs']] == [1097, 1098]
    assert result['truncated'] is True
    assert result['omitted_successful_jobs'] == 97
    assert result['complete'] is False


def test_large_discovery_many_runs(discovery):
    rec, responses, _, request = discovery
    template = responses['repos/owner/repo/actions/runs/34']
    runs = [dict(template, id=1000 + i, unused='x' * 20_000,
                 repository=dict(full_name=rec['repo'], unused='x' * 20_000),
                 head_repository=dict(full_name=rec['repo'], unused='x' * 20_000))
            for i in range(101)]
    path = f'repos/owner/repo/actions/runs?head_sha={SHA}&per_page=100'
    for page, batch in enumerate((runs[:100], runs[100:]), 1):
        responses[f'{path}&page={page}'] = {'total_count': len(runs), 'workflow_runs': batch}
    for i, run in enumerate(runs):
        job = dict(id=2000 + i, run_id=run['id'], head_sha=SHA, name=f'test-{i}',
                   status='queued' if i == 100 else 'completed',
                   conclusion='success' if i < 99 else 'failure')
        responses[f"repos/owner/repo/actions/runs/{run['id']}/jobs?filter=latest&per_page=100&page=1"] = {
            'total_count': 1, 'jobs': [job]}
    result = json.loads(reads.read(rec, 'ci-runs', SHA, request=request))
    assert [j['id'] for run in result['runs'] for j in run['jobs']] == [2099, 2100]
    assert result['truncated'] and result['omitted_successful_jobs'] == 99


def test_transport_projects_before_capture(monkeypatch):
    import sys
    original = subprocess.Popen
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv)
        return original([sys.executable, '-c', 'print("{}")'], **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', popen)
    reads.bounded_get('repos/owner/repo/actions/runs/34/jobs?filter=latest')
    assert calls[0][-2:] == ['--jq',
        '{total_count, jobs: [.jobs[] | {id,run_id,head_sha,name,status,conclusion}]}']
    assert calls[0][:4] == ['gh', 'api', '--method', 'GET']


def test_forgejo_status_read_refuses_head_movement(discovery):
    rec, responses, calls, request = discovery
    def moving(path, counted):
        responses['repos/owner/repo/pulls/7']['head']['sha'] = 'b' * 40
        return [], 0
    with pytest.raises(eph.Refused, match='head moved'):
        reads.read(dict(rec, forge='forgejo'), 'ci-runs', SHA, request=request, counted=moving)


def _forge_reviews(responses, reviews, comments):
    prefix = 'repos/owner/repo/pulls/7/reviews'
    responses[f'{prefix}?limit=50&page=1'] = reviews
    for rid, rows in comments.items():
        responses[f'{prefix}/{rid}/comments'] = rows


def test_forgejo_review_comments_collects_per_review(bound):
    # Forgejo has no pulls/{n}/comments: the GitHub path 404s and blinds review jobs.
    rec, responses, calls, request = bound
    _forge_reviews(responses, [dict(id=3), dict(id=5)], {
        3: [dict(id=30, pull_request_review_id=3, body='fix this')],
        5: [dict(id=50, pull_request_review_id=5, body='and this')]})
    result = json.loads(reads.read(dict(rec, forge='forgejo'), 'review-comments', request=request))
    assert [c['id'] for c in result] == [30, 50]
    assert 'repos/owner/repo/pulls/7/comments' not in calls


@pytest.mark.parametrize('reviews,comments', [
    ([dict(id=3)], {3: [dict(id=30, pull_request_review_id=4)]}),
    ([dict(id='3')], {}),
    ({'message': 'not found'}, {}),
    ([dict(id=3)], {3: {'message': 'not found'}}),
])
def test_forgejo_review_comments_refuses_unbound(bound, reviews, comments):
    rec, responses, _, request = bound
    _forge_reviews(responses, reviews, comments)
    with pytest.raises(eph.Refused):
        reads.read(dict(rec, forge='forgejo'), 'review-comments', request=request)


def test_forgejo_review_comments_pages_reviews(bound):
    rec, responses, _, request = bound
    first = [dict(id=i) for i in range(1, 51)]
    _forge_reviews(responses, first, {i: [] for i in range(1, 52)})
    responses['repos/owner/repo/pulls/7/reviews?limit=50&page=2'] = [dict(id=51)]
    responses['repos/owner/repo/pulls/7/reviews/51/comments'] = [
        dict(id=510, pull_request_review_id=51)]
    result = json.loads(reads.read(dict(rec, forge='forgejo'), 'review-comments', request=request))
    assert [c['id'] for c in result] == [510]


# --- a job reads its own draft's CI before the ledger shows the PR (aegis-n27d.8.2 C1) ---

def _receipt(ws, name, *, pr=7, branch=None, job=None, repo='owner/repo'):
    path = ws / '.work' / 'publication-receipt.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'version': 1, 'job': job or name, 'publication': dict(
        repo=repo, pr=pr, branch=branch or f'wt/{name}', head=SHA, verified=True)}))


@pytest.fixture
def drafted(bound, tmp_path):
    rec, responses, calls, request = bound
    rec = {**rec, 'pr': None, 'workspace': str(tmp_path / 'ws')}
    responses['repos/owner/repo/pulls/7']['head']['ref'] = f"wt/{rec['name']}"
    return rec, responses, calls, request, tmp_path / 'ws'


def test_job_reads_its_own_drafts_ci_from_the_pending_receipt(drafted):
    """Without a ledger PR, every read refused 'bound to its own PR', including the
    job's own draft that it had just created."""
    from shantytown import task_publication
    rec, _, calls, request, ws = drafted
    with pytest.raises(eph.Refused, match='bound to its own PR'):
        reads.read(task_publication.adopt_pending_pr(rec), 'ci-run', '34', request=request)
    _receipt(ws, rec['name'])
    adopted = task_publication.adopt_pending_pr(rec)
    reads.read(adopted, 'ci-run', '34', request=request)
    assert calls[-1] == 'repos/owner/repo/actions/runs/34/jobs'
    assert rec['pr'] is None                                   # the caller's record is not mutated


@pytest.mark.parametrize('kw', [dict(job='eph-task-other1'), dict(branch='wt/eph-task-other1'),
                                dict(repo='owner/other'), dict(pr=0)])
def test_foreign_receipts_are_not_adopted(drafted, kw):
    from shantytown import task_publication
    rec, _, _, request, ws = drafted
    _receipt(ws, rec['name'], **kw)
    with pytest.raises(eph.Refused, match='bound to its own PR'):
        reads.read(task_publication.adopt_pending_pr(rec), 'pr', request=request)


def test_adopted_pr_must_still_be_on_the_jobs_branch_at_the_forge(drafted):
    from shantytown import task_publication
    rec, responses, calls, request, ws = drafted
    _receipt(ws, rec['name'])
    responses['repos/owner/repo/pulls/7']['head']['ref'] = 'someone-else'
    with pytest.raises(eph.Refused, match="not this job's own published branch"):
        reads.read(task_publication.adopt_pending_pr(rec), 'ci-run', '34', request=request)
    assert calls == ['repos/owner/repo/pulls/7']               # nothing past the PR proof


def test_a_ledger_pr_is_never_replaced_by_a_receipt(bound, tmp_path):
    from shantytown import task_publication
    rec, *_ = bound
    rec = {**rec, 'workspace': str(tmp_path / 'ws')}
    _receipt(tmp_path / 'ws', rec['name'], pr=99)
    assert task_publication.adopt_pending_pr(rec) is rec


def test_cli_read_adopts_the_jobs_own_draft(drafted, tmp_path, monkeypatch):
    from shantytown import cli
    from test_ephemeral import _st
    rec, _, calls, request, ws = drafted
    _receipt(ws, rec['name'])
    root = tmp_path / 'controller'
    (root / 'crew').mkdir(parents=True)
    monkeypatch.setenv('SHANTY_AGENT', rec['name'])
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **k: rec['name'])
    monkeypatch.setattr(cli, '_spawn_actor', lambda **k: rec['name'])
    monkeypatch.setattr(eph, 'read', lambda *a: rec)
    original = reads.read
    monkeypatch.setattr(reads, 'read', lambda *a: original(*a, request=request))
    assert _st(root, '--read', 'ci-run', '--read-id', '34') == cli.OK
    assert calls[-1].endswith('/actions/runs/34/jobs')


@pytest.fixture
def own_push(discovery):
    rec, responses, calls, request = discovery
    head = responses['repos/owner/repo/pulls/7']['head']
    head['ref'] = 'wt/eph-task-abc123'
    run = responses['repos/owner/repo/actions/runs/34']
    run.update(event='push', head_branch=head['ref'], pull_requests=[])
    return rec, responses, calls, request


# Fourteen fixture reads represent the incident's refusal count, not a live rate.
PUSH_READS = [('ci-runs', SHA), ('ci-run', '34'), ('ci-log', '12')] * 4 + [
    ('ci-runs', SHA), ('ci-run', '34')]


def test_own_push_fourteen_read_refusal_count(own_push):
    rec, _, _, request = own_push
    refused = 0
    for kind, identifier in PUSH_READS:
        try:
            reads.read(rec, kind, identifier, request=request)
        except eph.Refused:
            refused += 1
    assert refused == 0, f'own-head push CI refused {refused}/14 reads (before: 14/14)'


@pytest.mark.parametrize('kind,identifier', PUSH_READS[:3])
@pytest.mark.parametrize('override', [
    {'pull_requests': [{'number': 8}]}, {'head_sha': 'b' * 40},
    {'head_branch': 'someone-else'}, {'event': 'workflow_dispatch'},
    {'head_branch': None}, {'head_repository': {'full_name': 'other/repo'}},
])
def test_own_push_foreign_binding_refused_before_payload(own_push, kind, identifier, override):
    rec, responses, calls, request = own_push
    responses['repos/owner/repo/actions/runs/34'].update(override)
    with pytest.raises(eph.Refused):
        reads.read(rec, kind, identifier, request=request)
    assert not any(p.endswith('/logs') or p.endswith('/jobs') or '/jobs?filter=' in p for p in calls)


@pytest.mark.parametrize('kind,identifier', PUSH_READS[:3])
def test_pending_draft_receipt_can_read_own_push(own_push, tmp_path, kind, identifier):
    from shantytown import task_publication
    rec, _, _, request = own_push
    ws = tmp_path / 'ws'
    rec = {**rec, 'pr': None, 'workspace': str(ws)}
    _receipt(ws, rec['name'])
    reads.read(task_publication.adopt_pending_pr(rec), kind, identifier, request=request)
    assert rec['pr'] is None


def test_own_push_branch_movement_invalidates_discovery(own_push):
    rec, _, calls, request = own_push
    count = 0

    def moving(path):
        nonlocal count
        raw = request(path)
        if path.endswith('/pulls/7'):
            count += 1
            if count == 2:
                body = json.loads(raw)
                body['head']['ref'] = 'someone-else'
                return json.dumps(body)
        return raw

    with pytest.raises(eph.Refused, match='head changed'):
        reads.read(rec, 'ci-runs', SHA, request=moving)
    assert calls[-1].endswith('/pulls/7')


def _superseding(discovery, newer_conclusion=None, newer_status='in_progress', newer_workflow=5):
    """A cancelled run 34 on the head plus a newer run 40 for the same head."""
    rec, responses, calls, request = discovery
    old = dict(responses['repos/owner/repo/actions/runs/34'], workflow_id=5,
               status='completed', conclusion='cancelled')
    new = dict(old, id=40, workflow_id=newer_workflow, status=newer_status,
               conclusion=newer_conclusion)
    responses[f'repos/owner/repo/actions/runs?head_sha={SHA}&per_page=100&page=1'] = {
        'total_count': 2, 'workflow_runs': [new, old]}
    responses['repos/owner/repo/actions/runs/34/jobs?filter=latest&per_page=100&page=1'] = {
        'total_count': 1, 'jobs': [dict(id=12, run_id=34, head_sha=SHA, name='test',
                                      status='completed', conclusion='cancelled')]}
    responses['repos/owner/repo/actions/runs/40/jobs?filter=latest&per_page=100&page=1'] = {
        'total_count': 1, 'jobs': [dict(id=13, run_id=40, head_sha=SHA, name='test',
                                      status=newer_status, conclusion=newer_conclusion)]}
    return json.loads(reads.read(rec, 'ci-runs', SHA, request=request))


def test_cancelled_run_superseded_by_pending_newer_run_does_not_block(discovery):
    """Five reviews blocked on a cancelled run whose newer run was still pending."""
    body = _superseding(discovery)
    old = next(run for run in body['runs'] if run['id'] == 34)
    assert old['superseded_by'] == 40 and old['workflow_id'] == 5
    assert body['superseded_run_ids'] == [34]
    assert body['blocking_run_ids'] == []


def test_cancelled_run_of_another_workflow_still_blocks(discovery):
    body = _superseding(discovery, newer_workflow=6)
    assert body['superseded_run_ids'] == [] and body['blocking_run_ids'] == [34]


def test_failure_on_newer_run_blocks_while_cancelled_one_is_superseded(discovery):
    body = _superseding(discovery, newer_conclusion='failure', newer_status='completed')
    assert body['superseded_run_ids'] == [34] and body['blocking_run_ids'] == [40]


@pytest.mark.parametrize('runs,superseded,blocking', [
    # A cancelled run nothing replaced: green is unproven, so it blocks.
    ([dict(id=1, head_sha=SHA, workflow_id=5, status='completed', conclusion='cancelled')], {}, [1]),
    # Unknown workflow cannot be shown superseded (fail closed).
    ([dict(id=1, head_sha=SHA, workflow_id=None, status='completed', conclusion='cancelled'),
      dict(id=2, head_sha=SHA, workflow_id=None, status='queued', conclusion=None)], {}, [1]),
    # A non-cancelled failure is never superseded, even by a newer run.
    ([dict(id=1, head_sha=SHA, workflow_id=5, status='completed', conclusion='failure'),
      dict(id=2, head_sha=SHA, workflow_id=5, status='completed', conclusion='success')], {}, [1]),
    # A newer run on another head supersedes nothing on this one.
    ([dict(id=1, head_sha=SHA, workflow_id=5, status='completed', conclusion='cancelled'),
      dict(id=2, head_sha='b' * 40, workflow_id=5, status='queued', conclusion=None)], {}, [1]),
    ([dict(id=1, head_sha=SHA, workflow_id=5, status='completed', conclusion='cancelled'),
      dict(id=2, head_sha=SHA, workflow_id=5, status='completed', conclusion='success')], {1: 2}, []),
])
def test_classify_runs(runs, superseded, blocking):
    assert reads.classify_runs(runs) == (superseded, blocking)


def test_review_prompts_name_superseded_cancelled_runs_as_non_blocking():
    for job in ('review', 'review_attended'):
        text = eph._JOBS[job]
        assert 'st agent spawn --read ci-runs --read-id' in text and 'ci_state' in text
        assert 'superseded_job_ids' in text and 'FAILURE included' in text
        assert 'report it as superseded and never block or' in text
        # Judging CI from every check-run on the head is what read superseded reds.
        assert '--json name,workflow,state,bucket,startedAt,link' not in text


def test_github_review_jobs_may_run_the_ci_read():
    rec = dict(name='eph-review-abc123', job='review', repo='owner/repo', pr=7, item='aegis-x1',
               harness='claude', state=eph.LIVE)
    assert 'Bash(st agent spawn --read ci-runs:*)' in eph._attended_rules(rec)['allow']
    assert 'Bash(st agent spawn --read ci-runs:*)' not in eph._attended_rules(dict(rec, job='merge'))['allow']
    rules = eph.codex_job_rules(dict(rec, harness="codex"), unattended=False)
    assert '"--read", "ci-runs"' in rules


# The 2026-12-26 false red: a PR run cancelled by a newer run on the same head
# (ids shaped like 51870290827 -> 51870413809). Its producers were cancelled,
# yet its order-independence aggregate concluded FAILURE, and reviewers blocked.
OLD_RUN, NEW_RUN = 51870290827, 51870413809
PRODUCERS = ['order-whole', 'order-alone (0)', 'order-alone (1)', 'order-alone (2)',
             'order-alone (3)', 'test (3.11)', 'test (3.14)']


def _job(job_id, run_id, name, status, conclusion):
    return dict(id=job_id, run_id=run_id, head_sha=SHA, name=name, status=status, conclusion=conclusion)


def _superseded_head(discovery, *, newer=True, newer_status='completed', newer_conclusion='success',
                     newer_aggregate=('completed', 'success'), aggregate='failure'):
    rec, responses, calls, request = discovery
    base = responses['repos/owner/repo/actions/runs/34']
    old = dict(base, id=OLD_RUN, workflow_id=5, status='completed', conclusion='cancelled')
    runs = [old]
    old_jobs = [_job(100 + n, OLD_RUN, name, 'completed', 'cancelled') for n, name in enumerate(PRODUCERS)]
    old_jobs.append(_job(199, OLD_RUN, 'order-independence', 'completed', aggregate))
    responses[f'repos/owner/repo/actions/runs/{OLD_RUN}/jobs?filter=latest&per_page=100&page=1'] = {
        'total_count': len(old_jobs), 'jobs': old_jobs}
    if newer:
        runs.insert(0, dict(old, id=NEW_RUN, status=newer_status, conclusion=newer_conclusion))
        new_jobs = [_job(200 + n, NEW_RUN, name, newer_status, newer_conclusion)
                    for n, name in enumerate(PRODUCERS)]
        new_jobs.append(_job(299, NEW_RUN, 'order-independence', *newer_aggregate))
        responses[f'repos/owner/repo/actions/runs/{NEW_RUN}/jobs?filter=latest&per_page=100&page=1'] = {
            'total_count': len(new_jobs), 'jobs': new_jobs}
    responses[f'repos/owner/repo/actions/runs?head_sha={SHA}&per_page=100&page=1'] = {
        'total_count': len(runs), 'workflow_runs': runs}
    return json.loads(reads.read(rec, 'ci-runs', SHA, request=request))


def test_failed_aggregate_in_superseded_run_is_superseded_not_red(discovery):
    body = _superseded_head(discovery)
    assert body['ci_state'] == 'green'
    assert 199 in body['superseded_job_ids']
    assert body['blocking_job_ids'] == [] and body['blocking_run_ids'] == []
    old = next(run for run in body['runs'] if run['id'] == OLD_RUN)
    aggregate = next(job for job in old['jobs'] if job['name'] == 'order-independence')
    assert aggregate['conclusion'] == 'failure' and aggregate['superseded_by'] == NEW_RUN


def test_failure_in_newest_run_still_blocks(discovery):
    body = _superseded_head(discovery, newer_aggregate=('completed', 'failure'))
    assert body['ci_state'] == 'red' and body['blocking_job_ids'] == [299]
    assert 199 in body['superseded_job_ids']


def test_cancelled_run_nothing_replaced_still_blocks(discovery):
    body = _superseded_head(discovery, newer=False)
    assert body['ci_state'] == 'red' and body['superseded_job_ids'] == []
    assert body['blocking_run_ids'] == [OLD_RUN] and 199 in body['blocking_job_ids']


def test_pending_newer_run_is_pending_not_green(discovery):
    body = _superseded_head(discovery, newer_status='in_progress', newer_conclusion=None,
                            newer_aggregate=('queued', None))
    assert body['ci_state'] == 'pending' and 299 in body['pending_job_ids']
    assert body['blocking_job_ids'] == [] and 199 in body['superseded_job_ids']


def test_newer_run_without_checks_yet_is_pending(discovery):
    rec, responses, calls, request = discovery
    body = _superseded_head(discovery, newer_status='queued', newer_conclusion=None,
                            newer_aggregate=('queued', None))
    assert body['ci_state'] == 'pending'
    responses[f'repos/owner/repo/actions/runs/{NEW_RUN}/jobs?filter=latest&per_page=100&page=1'] = {
        'total_count': 0, 'jobs': []}
    body = json.loads(reads.read(rec, 'ci-runs', SHA, request=request))
    assert body['ci_state'] == 'pending' and body['pending_job_ids'] == []


def test_no_runs_on_head_is_pending_never_green():
    assert reads.ci_state([], [], {'superseded': {}, 'blocking': [], 'pending': []}) == 'pending'


def test_non_cancelled_older_failure_is_not_superseded():
    """Only a run a newer run cancelled is superseded; a real failure stays red."""
    runs = [dict(id=1, head_sha=SHA, workflow_id=5, status='completed', conclusion='failure',
                 jobs=[dict(id=11, name='t', status='completed', conclusion='failure')]),
            dict(id=2, head_sha=SHA, workflow_id=5, status='completed', conclusion='success',
                 jobs=[dict(id=21, name='t', status='completed', conclusion='success')])]
    jobs = reads.classify_jobs(runs)
    assert jobs == {'superseded': {}, 'blocking': [11], 'pending': []}
    superseded, blocking = reads.classify_runs(runs)
    assert reads.ci_state(runs, blocking, jobs) == 'red'


def test_github_review_job_reads_only_ci_runs(discovery):
    rec, _, calls, request = discovery
    review = dict(rec, name='eph-review-abc123', job='review')
    body = json.loads(reads.read(review, 'ci-runs', SHA, request=request))
    assert body['ci_state'] == 'red'
    for kind, identifier in [('pr', None), ('ci-log', '12'), ('commit', SHA)]:
        with pytest.raises(eph.Refused, match='live attended source job'):
            reads.read(review, kind, identifier, request=request)


GATE_PATH = '.github/workflows/hold-gate.yml'


@pytest.mark.parametrize('workflow_id,path', [
    (1, '.github/workflows/ci.yml'),
    (1, None),
    (None, GATE_PATH),
])
def test_unrelated_hold_gate_still_blocks_ci(workflow_id, path):
    failed = dict(id=10, head_sha=SHA, workflow_id=workflow_id, path=path,
                  status='completed', conclusion='failure', jobs=[
                      _job(101, 10, 'hold-gate', 'completed', 'failure'),
                      _job(102, 10, 'test', 'completed', 'success')])
    released = dict(id=11, head_sha=SHA, workflow_id=2, path=GATE_PATH,
                    status='completed', conclusion='success',
                    jobs=[_job(103, 11, 'hold-gate', 'completed', 'success')])
    runs = [failed, released]
    superseded, blocking = reads.classify_runs(runs)
    jobs = reads.classify_jobs(runs)
    assert reads.ci_state(runs, blocking, jobs) == 'red'
    assert (superseded, blocking) == ({}, [10])
    assert jobs['blocking'] == [101]
    assert reads.hold_state(runs) == 'released'
    assert reads.hold_state([failed]) == 'unknown'


@pytest.mark.parametrize('label, gates, test, hold, state', [
    (True, ['failure'], 'success', 'held', 'green'),
    (False, ['failure', 'success'], 'success', 'released', 'green'),
    (False, ['failure'], 'success', 'held', 'green'),
    (True, ['failure'], 'failure', 'held', 'red'),
    (False, ['failure', None], 'success', 'unknown', 'green'),
    (False, [], 'success', 'unknown', 'green'),
], ids=['held', 'released', 'awaiting-rerun', 'test-failed', 'pending-gate', 'absent'])
def test_hold_gate_is_separate_from_ci(discovery, label, gates, test, hold, state):
    rec, responses, _, request = discovery
    prefix = 'repos/owner/repo'
    responses[f'{prefix}/pulls/7']['labels'] = [{'name': 'hold'}] if label else []
    listing = responses[f'{prefix}/actions/runs?head_sha={SHA}&per_page=100&page=1']
    runs = listing['workflow_runs']
    base = runs[0]
    base.update(workflow_id=1, status='completed', conclusion=test)
    responses[f'{prefix}/actions/runs/34/jobs?filter=latest&per_page=100&page=1']['jobs'][0]['conclusion'] = test
    for rid, result in enumerate(gates, 35):
        status = 'completed' if result else 'queued'
        runs.insert(0, dict(base, id=rid, workflow_id=2, path=GATE_PATH, status=status, conclusion=result))
        responses[f'{prefix}/actions/runs/{rid}/jobs?filter=latest&per_page=100&page=1'] = {
            'total_count': 1, 'jobs': [_job(rid + 100, rid, 'hold-gate', status, result)]}
    listing['total_count'] = len(runs)
    body = json.loads(reads.read(rec, 'ci-runs', SHA, request=request))
    assert body['ci_state'] == state
    assert body['blocking_run_ids'] == ([34] if test == 'failure' else [])
    assert body['blocking_job_ids'] == ([12] if test == 'failure' else [])
    assert body['pending_job_ids'] == []
    assert body['hold'] == hold


def test_hold_alone_cannot_prove_green_or_hide_sibling_failure():
    gate = _job(1, 10, 'hold-gate', 'completed', 'failure')
    runs = [dict(id=10, head_sha=SHA, workflow_id=2, path=GATE_PATH,
                 status='completed', conclusion='failure', jobs=[gate])]
    _, blocking = reads.classify_runs(runs)
    assert reads.ci_state(runs, blocking, reads.classify_jobs(runs)) == 'pending'
    runs[0]['jobs'].append(_job(2, 10, 'test', 'completed', 'failure'))
    _, blocking = reads.classify_runs(runs)
    assert blocking == [10]
    assert reads.classify_jobs(runs)['blocking'] == [2]
