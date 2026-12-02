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
