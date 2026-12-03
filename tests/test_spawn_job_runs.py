"""Spawn must retain the run across trust setup and later ledger updates."""
import pytest

from shantytown import cli, ephemeral as eph, job_runs as jr
from test_ephemeral import _st, codex_store, store  # noqa: F401
from test_job_runs import FakeSigner, published_definitions  # noqa: F401


@pytest.mark.parametrize('route', ['direct', 'queued', 'retry'])
@pytest.mark.parametrize('harness', ['claude', 'codex'])
def test_spawn_retains_run_through_claim_and_report(
        harness, route, request, monkeypatch, published_definitions):
    fixture = request.getfixturevalue('codex_store' if harness == 'codex' else 'store')
    root = fixture[0]
    signer = FakeSigner()
    monkeypatch.setattr(jr, 'signer_for', lambda rec: signer)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n',
               '--item', 'it-1', '--harness', harness) == cli.OK
    (rec,) = eph.records(root)
    if route == 'queued':
        monkeypatch.setattr(cli, '_spawn_item_state', lambda a, item: 'open')
        monkeypatch.setattr(eph, 'kick_drain', lambda root: _st(root, '--drain'))
        assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n',
                   '--item', 'it-2', '--harness', harness) == cli.OK
        assert eph.tickets(root)
        assert _st(root, '--stop', rec['name']) == cli.OK
        (rec,) = eph.live(root)
        assert rec['item'] == 'it-2'
    elif route == 'retry':
        assert _st(root, '--stop', rec['name']) == cli.OK
        assert _st(root, '--retry', rec['name']) == cli.OK
        (rec,) = eph.live(root)
        assert rec['attempt'] == 2
    assert rec['shuttle_run']['state'] == 'claimed'
    assert rec['shuttle_run']['steps'] == ['claim']
    # A writer holding the pre-report snapshot must not regress signed steps.
    stale = dict(rec)
    eph.finish(root, rec['name'], 'done', 'finished', 'report',
               persist_event=lambda *a: None, comment=lambda *a: None,
               schedule_teardown=lambda *a: None, now=rec['spawned_at'] + 1)
    with eph.lock(root):
        eph.write(root, stale)
    run = eph.read(root, rec['name'])['shuttle_run']
    assert run['state'] == 'reported'
    assert run['steps'] == ['claim', 'work', 'report']


def test_spawn_preserves_no_signer_diagnostic(codex_store, monkeypatch):
    root = codex_store[0]
    monkeypatch.setattr(jr, 'signer_for', lambda rec: None)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n',
               '--item', 'it-1') == cli.OK
    (rec,) = eph.records(root)
    assert rec['shuttle_run']['state'] is None
    assert rec['shuttle_run']['steps'] == []
    assert 'no signer configured' in rec['shuttle_run']['error']
