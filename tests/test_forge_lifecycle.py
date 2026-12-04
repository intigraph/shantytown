import json
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, forge_lifecycle as lifecycle, job_reads, pr_events as pe

SHA = 'a' * 40


def event(forge='forgejo', job='merge'):
    return dict(forge=forge, repo='owner/repo', pr=7, head=SHA, job=job, item='item-1',
                reason='green-and-approved' if job == 'merge' else 'new-head-unreviewed',
                event_id=pe.event_id('owner/repo', 7, SHA, job))


def pull():
    repo = {'full_name': 'owner/repo'}
    return dict(number=7, state='open', head=dict(sha=SHA, repo=repo), base=dict(repo=repo))


def test_forge_identity_and_replay(tmp_path):
    github = pe.parse(json.dumps(event('github')))
    forgejo = pe.parse(json.dumps(event()))
    assert github['event_id'] != forgejo['event_id']
    assert pe.scope(github) != pe.scope(forgejo)
    pe.settle(tmp_path, forgejo, 'admitted', 1)
    assert pe.settled(tmp_path)[forgejo['event_id']]['forge'] == 'forgejo'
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
    with pytest.raises(eph.Refused, match='action-run'):
        job_reads.read(rec, 'ci-runs', SHA, request=lambda path: pytest.fail(path))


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
        lifecycle.land('owner/repo', 7, SHA, request=lambda path: status if path.endswith('/status') else info,
                       run=lambda *a, **k: pytest.fail('executed refused landing'))


def test_native_landing_and_readback():
    info = pull()
    calls = []
    def request(path):
        if path.endswith('/status'):
            return dict(sha=SHA, state='success', statuses=[{'status': 'success'}])
        return dict(info, merged=bool(calls))
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0)
    state, receipt = lifecycle.land('owner/repo', 7, SHA, request=request, run=run)
    assert state == 'merged'
    assert calls[0][1:] == ['merge', '--forge', 'forgejo', '--repo', 'owner/repo', '--pr', '7',
                           '--expected-head', SHA, '--execute']
    assert not any('merge_when' in arg for arg in calls[0])
    with pytest.raises(eph.Refused, match='acknowledgement'):
        lifecycle.land('owner/repo', 7, SHA, request=lambda path: request(path) if path.endswith('/status') else info,
                       run=run)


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
    assert cli._request_forge(eph.Request('task', 'item-1', forge='forgejo')) == 'forgejo'
