from forge_fixtures import GITHUB, FORGEJO
import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, forge_lifecycle as lifecycle, job_reads, pr_events as pe

SHA = 'a' * 40


def no_objection(repo, pr, head):
    """No recorded or running review; tests/test_review_gate.py covers the rest."""
    return '', False


def not_required(info, git):
    """required_review.state when nothing demands a review of this head."""
    return '', ''


@pytest.fixture(autouse=True)
def holds(tmp_path, monkeypatch):
    """Every landing here reads this empty hold directory, never the host's."""
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    directory = tmp_path / 'home/.local/state/merge-hold'
    directory.mkdir(parents=True)
    # This home has no execution copy; tests/test_classifier_currency.py reads real ones.
    monkeypatch.setattr(lifecycle.classifier_currency, 'read', lambda path: (SHA, 'current'))
    return directory


def history(path):
    return '/reviews?' in path or '/comments?' in path


def paged(fake):
    """Serve a fake's one-line `/status` answer as the counted rows a landing reads."""
    def request(path, *, counted=False):
        if not counted:
            return fake(path)
        base, page = path.split('/statuses?')[0], int(path.rsplit('page=', 1)[1])
        answer = fake(base + '/status')
        rows = [dict(row, id=i, context=f'check-{i}', status=answer['state'],
                     url='https://forge.example/statuses/' + answer['sha'])
                for i, row in enumerate(answer['statuses'], 1)]
        return (rows if page == 1 else []), len(rows)
    if hasattr(fake, 'origin_hosts'):
        request.origin_hosts = fake.origin_hosts
    return request



def event(forge='forgejo', job='merge'):
    prefix = 'forgejo:' if forge == FORGEJO else ''
    wire = f'{prefix}owner/repo|7|{SHA}|{job}'
    return dict(forge=forge, repo='owner/repo', pr=7, head=SHA, job=job, item='item-1',
                reason='green-and-approved' if job == 'merge' else 'new-head-unreviewed',
                event_id=hashlib.sha256(wire.encode()).hexdigest())


@pytest.mark.parametrize(('job', 'reason'), [
    ('merge', 'ci-green'), ('review', 'new-head-unreviewed'),
    ('task', 'ci-red'), ('triage', 'pr-old'), ('auto-merge', 'review-satisfied'),
])
def test_forgejo_producer_id_and_legacy_ledger(job, reason):
    wire = dict(event(job=job), reason=reason)
    parsed = pe.parse(json.dumps(wire))
    github_id = event('github', job)['event_id']
    legacy = hashlib.sha256(('forgejo\n' + github_id).encode()).hexdigest()
    assert parsed['event_id'] == legacy
    for bad in (github_id, legacy, '0' * 64, wire['event_id'].upper()):
        with pytest.raises(ValueError, match='event_id'):
            pe.parse(json.dumps(dict(wire, event_id=bad)))
    with pytest.raises(ValueError, match='event_id'):
        pe.parse(json.dumps(dict(wire, head='b' * 40)))


def test_github_refuses_forgejo_digest():
    with pytest.raises(ValueError, match='event_id'):
        pe.parse(json.dumps(dict(event(), forge='github')))


def pull():
    repo = {'full_name': 'owner/repo'}
    return dict(number=7, state='open', head=dict(sha=SHA, repo=repo), base=dict(repo=repo))


def test_forge_identity_and_replay(tmp_path):
    github = pe.parse(json.dumps(event('github')))
    forgejo = pe.parse(json.dumps(event()))
    assert github['event_id'] != forgejo['event_id']
    assert pe.scope(github) != pe.scope(forgejo)
    pe.settle(tmp_path, forgejo, 'admitted', 1)
    assert pe.settled(tmp_path)[forgejo['event_id']]['forge'] == FORGEJO
    assert pe.current_heads([github, forgejo])[pe.scope(forgejo)] == SHA
    with pytest.raises(ValueError, match='forge'):
        pe.parse(json.dumps(event('untrusted')))


@pytest.mark.parametrize('job', ['task', 'review'])
def test_forgejo_own_pr_reads(job):
    rec = dict(forge='forgejo', job=job, harness='codex', state=eph.LIVE,
               repo='owner/repo', pr=7, item='item-1')
    assert json.loads(job_reads.read(rec, 'pr', request=lambda path: json.dumps(pull())))['number'] == 7
    foreign = pull()
    foreign['head']['repo'] = {'full_name': 'fork/repo'}
    with pytest.raises(eph.Refused, match='binding'):
        job_reads.read(rec, 'pr', request=lambda path: json.dumps(foreign))
    run = dict(id=1, index_in_repo=1, commit_sha=SHA,
               repository={'full_name': 'owner/repo'}, prettyref='#7',
               trigger_event='pull_request', is_fork_pull_request=False)
    responses = {
        'repos/owner/repo/pulls/7': pull(),
        f'repos/owner/repo/actions/runs?head_sha={SHA}&limit=50&page=1': {'workflow_runs': [run]},
        'repos/owner/repo/actions/tasks?limit=50&page=1': {
            'workflow_runs': [dict(id=2, run_number=1, head_sha=SHA,
                                   name='tests', status='failure')],
            'total_count': 1,
        },
    }
    def request(path):
        return json.dumps(responses[path])
    result = json.loads(job_reads.read(rec, 'ci-run', '1', request=request))
    assert result['complete'] is True
    assert result['jobs'] == [dict(id=2, name='tests', status='failure')]
    run['commit_sha'] = 'b' * 40
    with pytest.raises(eph.Refused, match='not bound'):
        job_reads.read(rec, 'ci-run', '1', request=request)


@pytest.mark.parametrize('bad', ['pending', 'failure', 'empty', 'head', 'hold', 'fork'])
def test_landing_refuses_before_execute(bad):
    info = pull()
    status = dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
    if bad in ('pending', 'failure'):
        status['state'] = bad
    if bad == 'empty':
        status['statuses'] = []
    if bad == 'head':
        info['head']['sha'] = 'b' * 40
    if bad == 'hold':
        info['labels'] = [{'name': 'hold'}]
    if bad == 'fork':
        info['head']['repo'] = {'full_name': 'fork/repo'}
    with pytest.raises(eph.Refused):
        lifecycle.land('owner/repo', 7, SHA, request=paged(lambda path: status if path.endswith('/status')
                                                               else [] if history(path) else info),
                       run=lambda *a, **k: pytest.fail('executed refused landing'))


def test_native_landing_and_readback():
    info = pull()
    calls = []
    def request(path):
        if path.endswith('/status'):
            return dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
        if history(path):
            return []
        return dict(info, merged=bool(calls))
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    state, receipt = lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=run)
    assert state == 'merged'
    assert calls[0][0] == sys.executable
    assert calls[0][2:] == ['merge', '--forge', 'forgejo', '--repo', 'owner/repo', '--pr', '7',
                           '--expected-head', SHA, '--execute']
    assert not any('merge_when' in arg for arg in calls[0])
    with pytest.raises(eph.Refused, match='acknowledgement'):
        lifecycle.land('owner/repo', 7, SHA, request=paged(lambda path: request(path) if path.endswith('/status') or history(path) else info),
                       run=run)


@pytest.mark.parametrize('exit_code', [0, 1, 2])
def test_native_landing_runs_read_only_python_helper(tmp_path, exit_code):
    helper = tmp_path / 'landing tool.py'
    marker = tmp_path / 'invocation.json'
    helper.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "Path(__file__).with_name('invocation.json').write_text(json.dumps(sys.argv[1:]))\n"
        f"sys.exit({exit_code})\n"
    )
    helper.chmod(0o444)
    reads = []

    def request(path):
        reads.append(path)
        if path.endswith('/status'):
            return dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
        if history(path):
            return []
        return dict(pull(), merged=marker.exists())

    def run(argv, **kwargs):
        # Replace only the helper path. Exercise the real process boundary
        # without invoking a configured deployment tool.
        prefix = argv[:argv.index('merge')]
        assert prefix[-1].endswith('.py')
        assert not kwargs.get('shell')
        return subprocess.run([*prefix[:-1], str(helper), *argv[len(prefix):]], **kwargs)

    if exit_code:
        with pytest.raises(eph.Refused, match='native landing'):
            lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=run)
        assert len(reads) == 4  # PR, status, review and comment history
    else:
        state, _ = lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=run)
        assert state == 'merged'
        assert reads[-1] == reads[0] and len(reads) == 5
    assert json.loads(marker.read_text()) == [
        'merge', '--forge', 'forgejo', '--repo', 'owner/repo', '--pr', '7',
        '--expected-head', SHA, '--execute',
    ]


def test_drain_routes_forgejo_landing_without_github(store, monkeypatch, tmp_path):
    from test_ephemeral import _st
    from shantytown import pr_triage
    root, _, _ = store
    stream = tmp_path / 'events.jsonl'
    stream.write_text(json.dumps(event()) + '\n')
    seen = []
    monkeypatch.setattr(pr_triage, 'discover', lambda events, **kwargs:
                        (seen.append(list(events)) or [], []))
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: lambda path: pull())
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a, **k: pytest.fail('GitHub landing'))
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **k: ('merged', 'native pinned landing'))
    assert _st(root, '--drain-events', str(stream)) == cli.OK
    assert seen == [[]]
    assert pe.settled(root)[pe.parse(json.dumps(event()))['event_id']]['outcome'] == 'admitted'


from test_ephemeral import store  # noqa: E402, F401


def test_lifecycle_uses_neutral_url_and_refuses_missing_configuration(monkeypatch):
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    monkeypatch.setenv('SHANTY_FORGEJO_URL', 'https://legacy.example')
    assert lifecycle.api({'forge': 'forgejo'}, None).host == 'forge.example'
    monkeypatch.delenv('SHANTY_FORGE_URL')
    monkeypatch.delenv('SHANTY_FORGEJO_URL')
    with pytest.raises(eph.Refused, match='forge lifecycle requires SHANTY_FORGE_URL'):
        lifecycle.api({'forge': 'forgejo'}, None)


def test_request_forge_retains_configured_kind_without_checkout(monkeypatch):
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    assert cli._request_forge(eph.Request('task', 'item-1', forge='forgejo')) == FORGEJO


@pytest.mark.parametrize('setting', ['SHANTY_FORGE_URL', 'SHANTY_FORGEJO_URL'])
def test_request_forge_discovers_repository_without_checkout(monkeypatch, setting):
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    monkeypatch.setenv(setting, 'https://forge.example')
    calls = []
    def api(rec):
        assert rec['forge'] == FORGEJO
        def request(path):
            calls.append(path)
            if path == 'repos/owner/repo':
                return dict(id=1, full_name='owner/repo')
            return dict(pull(), head=dict(sha=SHA, ref='fix', repo={'full_name': 'owner/repo'}),
                        base=dict(ref='main', repo={'full_name': 'owner/repo'}))
        return request
    monkeypatch.setattr(cli, '_lifecycle_api', api)
    forge = cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo', pr=7))
    assert forge == FORGEJO
    binding = cli._spawn_task_publication_binding(dict(forge=forge, repo='owner/repo', pr=7))
    assert binding == dict(repo='owner/repo', pr=7, branch='fix', head=SHA)
    assert calls == ['repos/owner/repo', 'repos/owner/repo/pulls/7']


@pytest.mark.parametrize('status', [401, 403, 404, 500])
def test_request_forge_only_missing_repository_falls_back(monkeypatch, status):
    from shantytown.pr_preflight import ForgejoError
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    def request(path):
        raise ForgejoError('GET', path, 1, status, 'private remote error')
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: request)
    req = eph.Request('task', 'item-1', repo='owner/repo', pr=7)
    if status == 404:
        assert cli._request_forge(req) == GITHUB
    else:
        with pytest.raises(eph.Refused, match=f'HTTP {status}') as error:
            cli._request_forge(req)
        assert 'private remote error' not in str(error.value)


@pytest.mark.parametrize('identity', [{}, {'id': 1, 'full_name': 'other/repo'}])
def test_request_forge_refuses_unproved_repository_identity(monkeypatch, identity):
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: lambda path: identity)
    with pytest.raises(eph.Refused, match='canonical'):
        cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo', pr=7))


def test_request_forge_checkout_origin_precedes_configured_probe(monkeypatch, tmp_path):
    from shantytown import workspace
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: tmp_path)
    monkeypatch.setattr(workspace, 'git_origin', lambda path: 'https://github.com/owner/repo.git')
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: pytest.fail('unexpected probe'))
    assert cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo', pr=7)) == GITHUB


def test_request_forge_transport_error_is_sanitized(monkeypatch):
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    def request(path):
        raise OSError('private transport details')
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: request)
    with pytest.raises(eph.Refused, match='transport OSError') as error:
        cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo', pr=7))
    assert 'private transport details' not in str(error.value)


def test_request_forge_without_configuration_retains_github(monkeypatch):
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: pytest.fail('unexpected probe'))
    assert cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo', pr=7)) == GITHUB


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
@pytest.mark.parametrize('job', ['review', 'triage', 'task'])
def test_pr_spawn_uses_configured_forge(store, monkeypatch, forge, job):
    from test_ephemeral import _st
    from shantytown import workspace
    root, _, launched = store
    with (root / 'shantytown.toml').open('a') as stream:
        stream.write(f'\n[ephemeral.forge_by_repo]\n"owner/repo" = "{forge}"\n')
    host = 'github.com' if forge == GITHUB else 'forge.example'
    monkeypatch.setattr(workspace, 'git_origin', lambda path: f'https://{host}/owner/repo.git')
    monkeypatch.setenv('SHANTY_FORGE_URL', 'https://forge.example')
    info = dict(pull(), author_association='MEMBER',
                head=dict(sha=SHA, ref='repair', repo={'full_name': 'owner/repo'}),
                base=dict(ref='main', repo={'full_name': 'owner/repo'}))
    if forge == FORGEJO:
        info.pop('author_association')
    calls = []
    page = 'limit=50' if forge == FORGEJO else 'per_page=100'
    evidence = [f'repos/owner/repo/issues/7/comments?{page}', f'repos/owner/repo/pulls/7/reviews?{page}']
    def request(path):
        calls.append(path)
        if path in evidence:
            return []
        if path == 'repos/owner/repo':
            return dict(full_name='owner/repo', archived=False, mirror=False,
                        permissions={'push': True})
        assert path == 'repos/owner/repo/pulls/7'
        return info
    if forge == FORGEJO:
        monkeypatch.setattr(lifecycle, 'ForgejoAPI', lambda host, **kwargs: request)
        monkeypatch.setattr(cli, '_gh_json', lambda *a: pytest.fail('GitHub API called'))
    else:
        monkeypatch.setattr(cli, '_gh_json', request)
        monkeypatch.setattr(lifecycle, 'ForgejoAPI', lambda host, **kwargs: pytest.fail('Forgejo API called'))
    monkeypatch.setattr(cli, '_spawn_canonical_repo', lambda repo, **_: repo)
    monkeypatch.setattr(cli, '_spawn_item_context', lambda *a: '')
    assert _st(root, '--ephemeral', '--job', job, '--repo', 'owner/repo', '--pr', '7',
               '--item', 'item-1', '--head', SHA, '--harness', 'claude', '-n') == cli.OK
    assert bool(calls) == (job != "review" or forge == FORGEJO)
    assert [path for path in calls if path in evidence] == (evidence if job == 'task' else [])
    assert not launched


@pytest.mark.parametrize('value', ['unknown', '42', '{}'])
def test_config_refuses_unknown_forge(tmp_path, value):
    from shantytown import config
    (tmp_path / 'shantytown.toml').write_text(
        '[ephemeral.forge_by_repo]\n"owner/repo" = ' + json.dumps(value) + '\n')
    with pytest.raises(config.ConfigError, match='forge_by_repo'):
        config.load(tmp_path)


def test_request_refuses_unknown_forge_before_read(monkeypatch):
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: pytest.fail('checkout read'))
    with pytest.raises(eph.Refused, match='unknown job forge'):
        cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo', forge='unknown'))


@pytest.mark.parametrize('fault', ['draft', 'hold', 'fork', 'closed', 'unknown'])
def test_triage_forgejo_still_refuses_unsafe_pr(fault):
    from shantytown.pr_triage import eligible
    info = pull()
    if fault == 'draft':
        info['draft'] = True
    elif fault == 'hold':
        info['labels'] = [{'name': 'hold'}]
    elif fault == 'fork':
        info['head']['repo'] = {'full_name': 'outside/repo'}
    elif fault == 'closed':
        info['state'] = 'closed'
    assert not eligible(info, 'owner/repo', forge='unknown' if fault == 'unknown' else 'forgejo')


@pytest.mark.parametrize('forge', ['github', 'forgejo'])
def test_configured_repository_without_checkout_never_probes_other_forge(monkeypatch, forge):
    from shantytown import config
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: None)
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: pytest.fail('unexpected probe'))
    policy = config.Ephemeral(forge_by_repo={'owner/repo': forge})
    assert cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo'), policy) == forge


def test_configured_forge_checkout_mismatch_refuses(monkeypatch, tmp_path):
    from shantytown import config, workspace
    monkeypatch.setattr(cli, '_spawn_checkout', lambda rec: tmp_path)
    monkeypatch.setattr(workspace, 'git_origin', lambda path: 'https://github.com/owner/repo.git')
    with pytest.raises(eph.Refused, match='configured forge'):
        cli._request_forge(eph.Request('task', 'item-1', repo='owner/repo'),
                           config.Ephemeral(forge_by_repo={'owner/repo': 'forgejo'}))


def test_lifecycle_unknown_forge_refuses_before_transport():
    with pytest.raises(eph.Refused, match='unknown job forge'):
        lifecycle.api({'forge': 'unknown'}, lambda path: pytest.fail('GitHub called'))


@pytest.mark.parametrize('kind', job_reads.KINDS)
def test_cli_admits_every_job_read_kind(kind):
    # Forgejo review jobs are told to read pr-diff, pr-commits and pr-status;
    # a parser that rejects any job read leaves the reviewer blind.
    assert cli._parse_args(['agent', 'spawn', '--read', kind]).read == kind


def test_cli_still_refuses_unknown_read_kind():
    with pytest.raises(SystemExit):
        cli._parse_args(['agent', 'spawn', '--read', 'pr-everything'])


def test_landing_dry_run_is_admitted_by_the_drain(store, monkeypatch, tmp_path, capsys):
    from test_ephemeral import _st
    from shantytown import pr_triage
    root, _, _ = store
    stream = tmp_path / 'events.jsonl'
    stream.write_text(json.dumps(event()) + '\n')
    status = dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
    real = lifecycle.land
    monkeypatch.setattr(pr_triage, 'discover', lambda events, **kwargs: ([], []))
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: lambda path: pull())
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a, **k: pytest.fail('GitHub landing'))
    monkeypatch.setattr(cli, '_landing_required', lambda a, ev: not_required)
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **k: real(
        *a, **k, request=paged(lambda path: status if path.endswith('/status') else [] if history(path) else pull()),
        run=lambda *a, **k: pytest.fail('dry run executed the helper')))
    assert _st(root, '--drain-events', str(stream), '--dry-run') == cli.OK
    out = capsys.readouterr().out
    assert 'would land forge owner/repo#7' in out
    assert 'would admit 1' in out and 'pending 0' in out
    assert pe.settled(root) == {}


OLD = 'b' * 40


def review(state, head, at, **over):
    return dict(state=state, commit_id=head, submitted_at=at, user=dict(login='reviewer'), **over)


def landing(reviews=(), comments=()):
    info, calls = pull(), []

    def request(path):
        if path.endswith('/status'):
            return dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
        if '/reviews?' in path:
            return list(reviews)
        if '/comments?' in path:
            return list(comments)
        return dict(info, merged=bool(calls))

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    return request, run, calls


@pytest.mark.parametrize('history', [
    dict(),
    dict(reviews=[review('APPROVED', SHA, '2026-12-12T10:00:00Z')]),
    dict(reviews=[review('REQUEST_CHANGES', OLD, '2026-12-12T09:00:00Z'),
                  review('APPROVED', SHA, '2026-12-12T10:00:00Z')]),
    dict(reviews=[review('REQUEST_CHANGES', OLD, '2026-12-12T09:00:00Z', dismissed=True)]),
    dict(comments=[dict(body='COMMENT looks fine', created_at='2026-12-12T09:00:00Z')]),
])
def test_green_head_without_a_standing_change_request_lands(history):
    request, run, calls = landing(**history)
    assert lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=run)[0] == 'merged'
    assert len(calls) == 1


@pytest.mark.parametrize('history,source', [
    (dict(reviews=[review('REQUEST_CHANGES', OLD, '2026-12-12T09:00:00Z')]), 'review by reviewer'),
    (dict(reviews=[review('REQUEST_CHANGES', SHA, '2026-12-12T09:00:00Z')]), 'review by reviewer'),
    (dict(reviews=[review('REQUEST_CHANGES', OLD, '2026-12-12T09:00:00Z'),
                   review('APPROVED', OLD, '2026-12-12T10:00:00Z')]), 'review by reviewer'),
    (dict(comments=[dict(body=f'REQUEST CHANGES at head {OLD}\n\nfix it',
                         created_at='2026-12-12T09:00:00Z')]), 'verdict comment'),
    (dict(reviews=[review('APPROVED', SHA, '2026-12-12T08:00:00Z')],
          comments=[dict(body=f'REQUEST CHANGES at head {SHA}', created_at='2026-12-12T09:00:00Z')]),
     'verdict comment'),
])
def test_a_standing_change_request_refuses_a_green_landing(history, source):
    request, run, calls = landing(**history)
    with pytest.raises(eph.Refused, match=f'outstanding REQUEST CHANGES \\({source}'):
        lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=run)
    assert calls == []


def test_an_approve_comment_cannot_clear_a_change_request():
    request, run, calls = landing(
        reviews=[review('REQUEST_CHANGES', OLD, '2026-12-12T09:00:00Z')],
        comments=[dict(body=f'APPROVE at head {SHA}', created_at='2026-12-12T10:00:00Z')])
    with pytest.raises(eph.Refused, match='outstanding REQUEST CHANGES'):
        lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=run)
    assert calls == []


@pytest.mark.parametrize('which', ['reviews', 'comments'])
@pytest.mark.parametrize('bad', [None, {'error': 'x'}, 'full-page'])
def test_unproved_review_history_refuses(which, bad):
    rows = [review('APPROVED', SHA, '2026-12-12T10:00:00Z')] * 50 if bad == 'full-page' else bad
    request, run, calls = landing(**{which: ()})
    def broken(path):
        return rows if f'/{which}?' in path else request(path)
    with pytest.raises(eph.Refused, match=f'complete {which[:-1]} history is unproved'):
        lifecycle.land('owner/repo', 7, SHA, request=paged(broken), run=run)
    assert calls == []


# The deterministic ci-green lane: classify, dry merge, execute, never an agent.

def ci_green_event(forge='forgejo'):
    return dict(event(forge), reason='ci-green')


def test_ci_green_merge_is_forgejo_only():
    assert pe.parse(json.dumps(ci_green_event()))['reason'] == 'ci-green'
    with pytest.raises(ValueError, match='only a Forgejo PR'):
        pe.parse(json.dumps(ci_green_event('github')))
    with pytest.raises(ValueError, match='never recruits'):
        pe.parse(json.dumps(dict(event(job='review'), forge='forgejo', reason='ci-green')))


class Lane:
    """A fake forge and pr-risk: each step's reply is set per case."""

    def __init__(self, tmp_path, *, tier=1, dry=None, execute=None, merged_after=True,
                 origin='https://forge.example/owner/repo.git'):
        self.checkout = tmp_path / 'checkout'
        (self.checkout / '.git').mkdir(parents=True)
        self.records = tmp_path / 'records'
        self.tier, self.origin, self.merged_after = tier, origin, merged_after
        self.dry = dry if dry is not None else dict(ready=True, head=SHA, executed=False)
        self.execute = execute if execute is not None else (0, dict(ready=True, head=SHA, executed=True))
        self.calls, self.executed = [], False

    def request(self, path):
        if path.endswith('/status'):
            return dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
        if history(path):
            return []
        info = pull()
        info['base']['ref'] = 'main'
        return dict(info, merged=self.executed and self.merged_after)

    def run(self, argv, **kwargs):
        self.calls.append(argv)
        out = lambda rc, body='', err='': SimpleNamespace(returncode=rc, stdout=body, stderr=err)
        if argv[0] == 'git':
            return out(0, self.origin + '\n') if 'get-url' in argv else out(0)
        command = argv[2]
        if command == 'classify':
            return out(0, 'TOOL noise\n' + json.dumps(dict(id='rec-1', tier=self.tier, floor=0, unavailable=None)))
        if '--execute' in argv:
            if self.execute == 'timeout':
                self.executed = True
                raise subprocess.TimeoutExpired(argv, 300)
            rc, body = self.execute
            self.executed = rc == 0 or self.execute[1] == 'lost'
            return out(rc, json.dumps(body) if isinstance(body, dict) else '',
                       '' if rc == 0 else 'REFUSED: HTTPError HTTP 405')
        if isinstance(self.dry, int):
            return out(self.dry, '', 'REFUSED: PR checks not complete green: build pending')
        return out(0, json.dumps(self.dry))

    def land(self, **kw):
        return lifecycle.land_ci_green('owner/repo', 7, SHA, checkout=self.checkout,
                                       records=self.records, request=paged(self.request), run=self.run,
                                       environ={'SHANTY_LANDING_AUTHOR': 'landing-bot'},
                                       **dict(dict(reviews=no_objection, required=not_required), **kw))

    def helper_calls(self):
        return [c[2:] for c in self.calls if c[0] != 'git']


def test_ci_green_lane_classifies_dry_runs_then_executes(tmp_path):
    lane = Lane(tmp_path)
    state, receipt = lane.land()
    assert state == 'merged' and 'exact-main CI' in receipt
    record = str(lane.records / f'owner__repo-7-{SHA}.json')
    merge = ['merge', record, '--checkout', str(lane.checkout), '--diff-bound',
             '--author', 'landing-bot', '--expected-head', SHA]
    assert lane.helper_calls() == [
        ['classify', '--forge', 'forgejo', '--repo', 'owner/repo', '--pr', '7',
         '--checkout', str(lane.checkout), '--output', record, '--author', 'landing-bot'],
        merge, [*merge, '--execute']]
    fetch = next(c for c in lane.calls if 'fetch' in c)
    assert fetch[-2:] == ['refs/heads/main', 'refs/pull/7/head']


def test_ci_green_lane_dry_run_never_runs_the_helper(tmp_path):
    lane = Lane(tmp_path)
    assert lane.land(dry_run=True)[0] == 'dry-run'
    assert lane.calls == []


@pytest.mark.parametrize('case', ['tier3', 'not-ready', 'other-head', 'dry-refused'])
def test_ci_green_lane_refuses_without_execute(tmp_path, case):
    lane = Lane(tmp_path, tier=3 if case == 'tier3' else 1,
                dry={'not-ready': dict(ready=False, head=SHA), 'other-head': dict(ready=True, head='c' * 40),
                     'dry-refused': 2}.get(case))
    with pytest.raises(lifecycle.LandingSettled) as error:
        lane.land()
    assert error.value.outcome == pe.LANDING_REFUSED
    assert 'no retry' in str(error.value)
    assert not any('--execute' in c for c in lane.calls)
    assert len(lane.helper_calls()) == (1 if case == 'tier3' else 2)


@pytest.mark.parametrize('case', ['405', 'timeout', 'lost'])
def test_ci_green_lane_reads_back_a_failed_execute_once(tmp_path, case):
    lane = Lane(tmp_path, execute={'405': (2, None), 'timeout': 'timeout', 'lost': (0, 'lost')}[case],
                merged_after=case == 'lost')
    if case == 'lost':
        # The reply was unreadable but the forge says merged at the head: that is a merge.
        assert lane.land()[0] == 'merged'
    else:
        with pytest.raises(lifecycle.LandingSettled, match='read back state=open merged=False') as error:
            lane.land()
        assert error.value.outcome == (pe.LANDING_REFUSED if case == '405' else pe.LANDING_UNKNOWN)
        assert error.value.triage == (case == '405')
    assert sum('--execute' in c for c in lane.calls) == 1


def test_ci_green_lane_unreadable_readback_is_unknown(tmp_path):
    lane = Lane(tmp_path, execute=(2, None))
    reads = []
    real = lane.request
    def request(path):
        reads.append(path)
        if any('--execute' in c for c in lane.calls):
            raise OSError('transport')
        return real(path)
    lane.request = request
    with pytest.raises(lifecycle.LandingSettled, match='PR state UNKNOWN') as error:
        lane.land()
    assert error.value.outcome == pe.LANDING_UNKNOWN


@pytest.mark.parametrize('origin', ['https://forge.example/other/repo.git', 'https://elsewhere.example/owner/repo.git'])
def test_ci_green_lane_refuses_a_foreign_checkout_before_classify(tmp_path, origin):
    lane = Lane(tmp_path, origin=origin)
    request = lane.request
    class Forge:
        origin_hosts = frozenset({'forge.example'})
        def __call__(self, path):
            return request(path)
    lane.request = Forge()
    with pytest.raises(eph.Refused, match='origin') as error:
        lane.land()
    assert not isinstance(error.value, lifecycle.LandingSettled)  # a fault stays pending
    assert lane.helper_calls() == []


def test_ci_green_lane_missing_checkout_stays_pending(tmp_path):
    with pytest.raises(eph.Refused, match='local checkout') as error:
        lifecycle.land_ci_green('owner/repo', 7, SHA, checkout=None, records=tmp_path, reviews=no_objection,
                                required=not_required,
                                request=paged(Lane(tmp_path).request), environ={'SHANTY_LANDING_AUTHOR': 'landing-bot'},
                                run=lambda *a, **k: pytest.fail('helper ran'))
    assert not isinstance(error.value, lifecycle.LandingSettled)


@pytest.mark.parametrize('outcome', ['merged', pe.LANDING_REFUSED, pe.LANDING_UNKNOWN])
def test_drain_settles_ci_green_landing_once(store, monkeypatch, tmp_path, outcome):
    from test_ephemeral import _st
    from shantytown import pr_triage
    root, _, launched = store
    stream = tmp_path / 'events.jsonl'
    stream.write_text(json.dumps(ci_green_event()) + '\n')
    calls = []
    def land(repo, pr, head, **kw):
        assert (repo, pr, head) == ('owner/repo', 7, SHA)
        calls.append(kw)
        if outcome == 'merged':
            return 'merged', 'forge owner/repo#7 merged'
        raise lifecycle.LandingSettled(outcome, 'tier 3; no retry')
    monkeypatch.setattr(pr_triage, 'discover', lambda events, **kwargs: ([], []))
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: lambda path: pull())
    monkeypatch.setattr(cli, '_spawn_auto_merge', lambda *a, **k: pytest.fail('GitHub landing'))
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **k: pytest.fail('approval landing for ci-green'))
    monkeypatch.setattr(lifecycle, 'land_ci_green', land)
    rc = _st(root, '--drain-events', str(stream))
    eid = pe.parse(json.dumps(ci_green_event()))['event_id']
    settled = pe.settled(root)[eid]
    assert settled['outcome'] == ('admitted' if outcome == 'merged' else outcome)
    assert rc == (cli.OK if outcome == 'merged' else cli.CANNOT_TELL)
    assert calls[0]['records'].name == 'pr-risk-records'
    # Settled: a second drain neither lands nor retries.
    assert _st(root, '--drain-events', str(stream)) == cli.OK
    assert len(calls) == 1 and not launched


@pytest.mark.parametrize('author', [None, '', 'Not An Agent', '-flag'])
def test_ci_green_lane_refuses_an_unconfigured_author_before_any_read(tmp_path, author):
    environ = {} if author is None else {'SHANTY_LANDING_AUTHOR': author}
    with pytest.raises(eph.Refused, match='SHANTY_LANDING_AUTHOR') as error:
        lifecycle.land_ci_green('owner/repo', 7, SHA, checkout=tmp_path, records=tmp_path, reviews=no_objection,
                                required=not_required,
                                request=lambda path: pytest.fail('forge read'),
                                run=lambda *a, **k: pytest.fail('helper ran'), environ=environ)
    assert not isinstance(error.value, lifecycle.LandingSettled)  # pending until configured


@pytest.mark.parametrize("reply", ["merged", "timeout-merged", "timeout-moved", "unreadable"])
def test_native_auto_merge_exact_head_replay(store, monkeypatch, tmp_path, reply):
    from test_ephemeral import _st
    root, _, launched = store
    stream = tmp_path / "events.jsonl"
    wire = json.dumps(dict(event(job="auto-merge"), reason="review-satisfied"))
    stream.write_text(wire + "\n")
    calls = []

    def request(path):
        if path.endswith("/status"):
            return dict(sha=SHA, state="success", statuses=[{"status": "success"}])
        if history(path):
            return []
        info = pull()
        if calls:
            if reply == "unreadable":
                raise RuntimeError("lost readback")
            info["merged"] = True
            if reply == "timeout-moved":
                info["head"]["sha"] = "b" * 40
        return info

    def run(argv, **kwargs):
        assert argv[-3:] == ["--expected-head", SHA, "--execute"]
        calls.append(argv)
        if reply.startswith("timeout"):
            raise subprocess.TimeoutExpired(argv, 120)
        return SimpleNamespace(returncode=0)

    land = lifecycle.land
    monkeypatch.setattr(cli, '_landing_required', lambda a, ev: not_required)
    monkeypatch.setattr(lifecycle, "land", lambda *a, **kw: land(*a, request=paged(request), run=run, **kw))
    monkeypatch.setattr(cli, "_lifecycle_api", lambda rec: request)
    monkeypatch.setattr(cli, "_gh_json", lambda *a: pytest.fail("GitHub reconciliation"))
    success = reply in ("merged", "timeout-merged")
    args = ("--drain-events", str(stream), "--github-rest-budget", "0", "1000")
    assert _st(root, *args) == (cli.OK if success else cli.CANNOT_TELL)
    assert _st(root, *args) == cli.OK
    assert len(calls) == 1 and not launched
    result = pe.settled(root)[pe.parse(wire)["event_id"]]
    assert result["outcome"] == ("admitted" if success else pe.LANDING_UNKNOWN)
    assert result["head"] == SHA


@pytest.mark.parametrize('fault', ['moved', 'closed', 'missing', 'foreign'])
def test_405_requires_bound_open_unmerged_readback(fault):
    info = dict(pull(), merged=False)
    if fault == 'moved':
        info['head']['sha'] = 'b' * 40
    elif fault == 'closed':
        info['state'] = 'closed'
    elif fault == 'missing':
        del info['merged']
    else:
        info['base']['repo']['full_name'] = 'other/repo'
    with pytest.raises(lifecycle.LandingSettled) as error:
        lifecycle._read_back('owner/repo', 7, SHA, lambda path: info, 'HTTP 405', refused=True)
    assert error.value.outcome == pe.LANDING_UNKNOWN and not error.value.triage


def test_native_405_blocks_both_merge_jobs_and_offers_one_triage(store, monkeypatch, tmp_path):
    from test_ephemeral import _st
    root, _, _ = store
    stream = tmp_path / 'events.jsonl'
    auto = dict(event(job='auto-merge'), reason='review-satisfied')
    stream.write_text(json.dumps(auto) + '\n' + json.dumps(ci_green_event()) + '\n')
    calls, jobs = [], []

    def request(path):
        if history(path):
            return []
        if path.endswith('/status'):
            return dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
        return dict(pull(), merged=False)

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=2, stderr='REFUSED: HTTPError HTTP 405')

    land, spawn = lifecycle.land, cli._cmd_spawn
    def capture(ns):
        if ns.drain_events:
            return spawn(ns)
        jobs.append((ns.job, ns.head, ns._event_forge))
        return cli.OK

    monkeypatch.setattr(cli, '_cmd_spawn', capture)
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: request)
    monkeypatch.setattr(cli, '_landing_required', lambda a, ev: not_required)
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **kw: land(*a, request=paged(request), run=run, **kw))
    monkeypatch.setattr(lifecycle, 'land_ci_green', lambda *a, **kw: pytest.fail('second merge'))
    args = ('--drain-events', str(stream))
    assert _st(root, *args) == cli.CANNOT_TELL
    assert pe.settled(root)[pe.parse(json.dumps(auto))['event_id']]['outcome'] == pe.LANDING_REFUSED
    assert _st(root, *args) == cli.OK
    assert _st(root, *args) == cli.OK
    assert len(calls) == 1 and jobs == [('triage', SHA, 'forgejo')]
    scope = pe.scope(auto)
    assert not pe.landing_repairs(pe.settled(root), {scope: 'b' * 40})


# Operator merge holds: files, checked before the reads and before each execute.

def forge_reply(path):
    if path.endswith('/status'):
        return dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
    return [] if history(path) else pull()


def no_run(*args, **kwargs):
    pytest.fail('a held landing ran a command')


@pytest.mark.parametrize('dry_run', [False, True])
@pytest.mark.parametrize('kind', ['ALL', 'repo', 'dangling', 'directory'])
@pytest.mark.parametrize('lane', ['native', 'ci-green'])
def test_hold_stops_both_landings_before_any_read(holds, tmp_path, lane, kind, dry_run):
    path = holds / ('ALL' if kind == 'ALL' else 'forgejo-owner-repo')
    if kind == 'dangling':
        path.symlink_to(tmp_path / 'absent')
    elif kind == 'directory':
        path.mkdir()
    else:
        path.write_text('private reason')
    def request(path):
        pytest.fail('forge read under a hold')
    with pytest.raises(lifecycle.MergeHeld, match=f'{path.name} present') as error:
        if lane == 'native':
            lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=no_run, dry_run=dry_run)
        else:
            lifecycle.land_ci_green('owner/repo', 7, SHA, checkout=tmp_path, records=tmp_path, reviews=no_objection,
                                required=not_required,
                                    request=paged(request), run=no_run, dry_run=dry_run,
                                    environ={'SHANTY_LANDING_AUTHOR': 'landing-bot'})
    assert not isinstance(error.value, lifecycle.LandingSettled) and not error.value.unreadable
    assert 'private reason' not in str(error.value)


@pytest.mark.parametrize('fault', ['not-a-directory', 'link-loop'])
def test_unreadable_hold_directory_holds(holds, fault):
    holds.rmdir()
    if fault == 'link-loop':
        holds.symlink_to(holds)
    else:
        holds.write_text('')
    with pytest.raises(lifecycle.MergeHeld, match='unreadable') as error:
        lifecycle.land('owner/repo', 7, SHA, request=paged(forge_reply), run=no_run)
    assert error.value.unreadable


@pytest.mark.parametrize('directory', ['unrelated', 'empty', 'missing'])
def test_no_hold_for_this_repository_lands_unchanged(holds, tmp_path, directory):
    if directory == 'missing':
        holds.rmdir()
    elif directory == 'unrelated':
        names = ['forgejo-owner-other', 'forgejo-owner-repo2', 'github-owner-repo', 'all']
        (holds / 'case-probe').touch()
        if (holds / 'CASE-PROBE').exists():
            # A case-insensitive filesystem (macOS default) opens `all` as the ALL
            # hold, so lower case cannot be unrelated there; the rest still are.
            names.remove('all')
        (holds / 'case-probe').unlink()
        for name in names:
            (holds / name).touch()
    lane = Lane(tmp_path)
    assert lane.land()[0] == 'merged'
    assert [c[0] for c in lane.helper_calls()] == ['classify', 'merge', 'merge']
    request, run, calls = landing()
    assert lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=run)[0] == 'merged'
    assert len(calls) == 1


def test_native_landing_rechecks_a_hold_placed_during_the_forge_reads(holds):
    def request(path):
        if '/comments?' in path:    # the last read before the execute
            (holds / 'forgejo-owner-repo').touch()
        return forge_reply(path)
    with pytest.raises(lifecycle.MergeHeld, match='present'):
        lifecycle.land('owner/repo', 7, SHA, request=paged(request), run=no_run)


@pytest.mark.parametrize('step,ran', [('fetch', ['classify']), ('classify', ['classify']),
                                      ('dry', ['classify', 'merge']),
                                      ('dry-refused', ['classify', 'merge'])])
def test_ci_green_lane_rechecks_a_late_hold_before_each_merge(holds, tmp_path, step, ran):
    lane = Lane(tmp_path, dry=2 if step == 'dry-refused' else None)
    run = lane.run
    def held_during(argv, **kwargs):
        reply = run(argv, **kwargs)
        if (step.split('-')[0] in argv) or step.startswith('dry') and 'merge' in argv:
            (holds / 'ALL').touch()
        return reply
    lane.run = held_during
    # Also for a dry run refused under the hold: that must not settle the event.
    with pytest.raises(lifecycle.MergeHeld, match='ALL present'):
        lane.land()
    assert [c[0] for c in lane.helper_calls()] == ran
    assert not any('--execute' in c for c in lane.calls)
    (holds / 'ALL').unlink()
    lane.run, lane.dry = run, dict(ready=True, head=SHA, executed=False)
    before = len(lane.helper_calls())
    assert lane.land()[0] == 'merged'
    assert [c[0] for c in lane.helper_calls()[before:]] == ['classify', 'merge', 'merge']


def test_ci_green_lane_never_asks_a_classifier_that_is_not_current(tmp_path, monkeypatch):
    lane = Lane(tmp_path)
    monkeypatch.setattr(lifecycle.classifier_currency, 'read', lambda path: (None, 'UNKNOWN: behind main'))
    with pytest.raises(lifecycle.MergeHeld, match='UNKNOWN: behind main') as error:
        lane.land()
    assert error.value.unreadable            # the drain exits 2 and offers it again
    assert lane.helper_calls() == []
    monkeypatch.setattr(lifecycle.classifier_currency, 'read', lambda path: (SHA, 'current'))
    assert lane.land()[0] == 'merged'


@pytest.mark.parametrize('lane', ['native', 'ci-green'])
def test_drain_reports_held_and_lands_after_the_lift(store, monkeypatch, tmp_path, capsys, holds, lane):
    from test_ephemeral import _st
    root, _, launched = store
    monkeypatch.setenv('SHANTY_LANDING_AUTHOR', 'landing-bot')
    wire = ci_green_event() if lane == 'ci-green' else dict(event(job='auto-merge'), reason='review-satisfied')
    eid = pe.parse(json.dumps(wire))['event_id']
    stream = tmp_path / 'events.jsonl'
    stream.write_text(json.dumps(wire) + '\n')
    fake = Lane(tmp_path)
    green = [False]
    def request(path):
        reply = fake.request(path)
        return dict(reply, state='success' if green[0] else 'pending') if path.endswith('/status') else reply
    land, land_ci_green = lifecycle.land, lifecycle.land_ci_green
    monkeypatch.setattr(cli, '_landing_required', lambda a, ev: not_required)
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: request)
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **kw: land(*a, request=paged(request), run=fake.run, **kw))
    monkeypatch.setattr(lifecycle, 'land_ci_green', lambda *a, **kw: land_ci_green(
        *a, **dict(kw, checkout=fake.checkout, request=paged(request), run=fake.run)))
    clock = [1_800_000_000.0]
    monkeypatch.setattr(cli.time, 'time', lambda: clock[0])
    args = ('--drain-events', str(stream))

    assert _st(root, *args) == cli.CANNOT_TELL      # CI pending: the expiry clock starts
    assert eid in pe.first_refused(root)
    hold = holds / 'forgejo-owner-repo'
    hold.touch()
    ledger = pe.ledger_path(root)
    before = ledger.read_text()
    assert _st(root, *args, '--dry-run') == cli.OK
    assert ledger.read_text() == before             # a preview records nothing
    capsys.readouterr()
    for _ in range(3):
        clock[0] += pe.PENDING_TTL_S
        assert _st(root, *args) == cli.OK
        out = capsys.readouterr().out
        assert 'held ' in out and 'operator merge hold forgejo-owner-repo present' in out
        assert 'held 1,' in out and 'pending 0' in out
    assert len(ledger.read_text().splitlines()) == len(before.splitlines()) + 1
    assert fake.calls == [] and eid not in pe.settled(root)

    hold.unlink()
    # Lifted while CI is not green: gated afresh, and not expired by the hold.
    assert _st(root, *args) == cli.CANNOT_TELL
    assert fake.calls == [] and eid not in pe.settled(root)
    green[0] = True
    metric = 'st_forge_landing_paused_since_seconds{reason="classifier-currency"} '
    assert metric + '0\n' in lifecycle.landing_metrics(root)
    if lane == 'ci-green':
        monkeypatch.setattr(lifecycle.classifier_currency, 'read', lambda path: (None, 'UNKNOWN'))
        since = int(clock[0])
        for _ in range(2):
            assert _st(root, *args) == cli.CANNOT_TELL
            assert 'classifier-currency: UNKNOWN' in capsys.readouterr().out
            assert metric + str(since) + '\n' in lifecycle.landing_metrics(root)
            assert eid not in pe.first_refused(root) and eid not in pe.settled(root)
            clock[0] += 7201
        monkeypatch.setattr(lifecycle.classifier_currency, 'read', lambda path: (SHA, 'current'))
        assert _st(root, *args, '--dry-run') == cli.OK
        assert metric + str(since) + '\n' in lifecycle.landing_metrics(root)
    assert _st(root, *args) == cli.OK
    assert metric + '0\n' in lifecycle.landing_metrics(root)
    assert pe.settled(root)[eid]['outcome'] == 'admitted'
    assert sum('--execute' in c for c in fake.calls) == 1 and not launched


def test_drain_fails_loudly_on_an_unreadable_hold(store, monkeypatch, tmp_path, capsys, holds):
    from test_ephemeral import _st
    root, _, launched = store
    holds.rmdir()
    holds.write_text('')
    stream = tmp_path / 'events.jsonl'
    wire = dict(event(job='auto-merge'), reason='review-satisfied')
    stream.write_text(json.dumps(wire) + '\n')
    land = lifecycle.land
    monkeypatch.setattr(cli, '_lifecycle_api', lambda rec: forge_reply)
    monkeypatch.setattr(lifecycle, 'land', lambda *a, **kw: land(*a, request=paged(forge_reply), run=no_run, **kw))
    assert _st(root, '--drain-events', str(stream)) == cli.CANNOT_TELL
    assert 'unreadable' in capsys.readouterr().out
    assert pe.settled(root) == {} and not launched


# Forgejo's combined status covers one page. A landing must see every check.

def check_rows(count, *, bad=None, state='failure'):
    """Oldest first, as `sort=highestindex` returns them."""
    return [dict(id=i, context=f'check-{i}', status=state if i == bad else 'success',
                 url=f'https://forge.example/api/v1/repos/owner/repo/statuses/{SHA}')
            for i in range(1, count + 1)]


@pytest.fixture
def forge_server(monkeypatch):
    """A forge that pages like Forgejo: 30 rows by default, `cap` at most."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import parse_qs, urlsplit
    world = SimpleNamespace(rows=[], cap=50, count=None, arrive=None, reads=[])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            size, page = min(int(query.get('limit', 30)), world.cap), int(query.get('page', 1))
            total = None
            if url.path.endswith(f'/commits/{SHA}/statuses'):
                assert query['sort'] == 'highestindex'
                world.reads.append(page)
                body = world.rows[(page - 1) * size:page * size]
                total = len(world.rows) if world.count is None else world.count
                if world.arrive and page == 1:
                    world.rows.append(world.arrive)
            elif url.path.endswith(f'/commits/{SHA}/status'):
                newest = {r['context']: r for r in world.rows}
                body = sorted(newest.values(), key=lambda r: -r['id'])[:size]
                state = next((s for s in ('error', 'failure', 'warning', 'pending')
                              if any(r['status'] == s for r in body)), 'success')
                body = dict(sha=SHA, state=state, total_count=len(body), statuses=body)
            else:
                body = [] if history(self.path) else pull()
            self.send_response(200)
            if total is not None and total != 'none':
                self.send_header('X-Total-Count', str(total))
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv('SHANTY_FORGE_URL', f'http://127.0.0.1:{server.server_port}')
        monkeypatch.setenv('SHANTY_FORGE_TOKEN', 'test-token')
        try:
            yield world
        finally:
            server.shutdown()
            thread.join()


def preview():
    return lifecycle.land('owner/repo', 7, SHA, dry_run=True)[0]


@pytest.mark.parametrize('state', ['failure', 'error', 'pending', 'warning'])
@pytest.mark.parametrize('count', [30, 31, 39, 51, 101])
def test_landing_sees_the_oldest_check_beyond_one_page(forge_server, count, state):
    forge_server.rows = check_rows(count, bad=1, state=state)
    with pytest.raises(eph.Refused, match='not complete green'):
        preview()


@pytest.mark.parametrize('cap', [50, 20])
@pytest.mark.parametrize('count', [1, 30, 31, 50, 51, 100, 101])
def test_landing_admits_any_number_of_green_checks(forge_server, count, cap):
    forge_server.rows, forge_server.cap = check_rows(count), cap
    assert preview() == 'dry-run'
    assert lifecycle.commit_status('owner/repo', SHA, lifecycle.api({'forge': 'forgejo'}, None))['total_count'] == count


def test_landing_judges_the_newest_status_of_each_check(forge_server):
    rerun = dict(check_rows(1)[0], id=40)
    forge_server.rows = [*check_rows(39, bad=1), rerun]
    assert preview() == 'dry-run'
    forge_server.rows = [*check_rows(39), dict(rerun, status='failure')]
    with pytest.raises(eph.Refused, match='not complete green'):
        preview()


@pytest.mark.parametrize(('count', 'message'), [
    (32, '31 of 32'), (30, '31 of 30'), (0, '31 of 0'), ('none', 'uncounted'), ('31x', 'uncounted')])
def test_landing_refuses_a_count_that_does_not_match(forge_server, count, message):
    forge_server.rows, forge_server.count = check_rows(31), count
    with pytest.raises(eph.Refused, match=message):
        preview()


def test_landing_refuses_unproved_rows_and_no_checks(forge_server):
    with pytest.raises(eph.Refused, match='not complete green'):
        preview()
    for change in (dict(id=1), dict(id='2'), dict(context=''), dict(status=None),
                   dict(url='https://forge.example/statuses/' + 'b' * 40)):
        rows = check_rows(3)
        rows[1].update(change)
        forge_server.rows = rows
        with pytest.raises(eph.Refused, match='repeated or unproved'):
            preview()


def test_status_that_arrives_during_the_read_is_seen(forge_server):
    forge_server.rows = check_rows(51)
    forge_server.arrive = dict(check_rows(52, bad=52)[-1])
    with pytest.raises(eph.Refused, match='not complete green'):
        preview()


def test_status_read_is_bounded(forge_server):
    forge_server.rows, forge_server.cap = check_rows(41), 1
    with pytest.raises(eph.Refused, match='40 of 41'):
        preview()
    assert len(forge_server.reads) == 40


@pytest.mark.parametrize('kind', ['ci-runs', 'pr-status'])
def test_job_status_reads_cover_every_check(forge_server, kind):
    rec = dict(name='eph-task-abc123', job='task', harness='codex', state=eph.LIVE,
               repo='owner/repo', pr=7, forge='forgejo')
    forge_server.rows = check_rows(39, bad=1)
    result = json.loads(job_reads.read(rec, kind, SHA if kind == 'ci-runs' else None))
    assert result['state'] == 'failure' and result['total_count'] == len(result['statuses']) == 39


def test_classifier_pause_clears_even_after_event_disappears(store, tmp_path, monkeypatch):
    from test_ephemeral import _st
    root, _, _ = store
    records = pe.ledger_path(root).parent / 'pr-risk-records'
    records.mkdir(parents=True, exist_ok=True)
    marker = records / 'classifier-paused-since'
    marker.write_text('broken')
    assert 'UNKNOWN' in lifecycle.landing_metrics(root)
    marker.write_text('123')
    stream = tmp_path / 'empty.jsonl'
    stream.touch()
    args = ('--drain-events', str(stream))
    monkeypatch.setattr(lifecycle.classifier_currency, 'read', lambda path: (None, 'UNKNOWN'))
    assert _st(root, *args) == cli.OK
    assert marker.read_text() == '123'
    monkeypatch.setattr(lifecycle.classifier_currency, 'read', lambda path: (SHA, 'current'))
    assert _st(root, *args) == cli.OK
    assert not marker.exists()
