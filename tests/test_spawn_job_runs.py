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


class _Killed(BaseException):
    """A SIGKILL stand-in: not an Exception, so no run guard swallows it."""


class _ShuttleSigner(FakeSigner):
    """A fake signer that folds its own state the way `shuttle status` does."""

    def __init__(self, kill_at=None):
        super().__init__()
        self.state, self.kill_at = {}, kill_at

    def start(self, defn, run):
        super().start(defn, run)
        self.defn, self.state[run] = defn, defn['initial']

    def advance(self, run, step):
        super().advance(run, step)
        self.state[run] = jr.next_state(self.defn, self.state[run], step)
        if step == self.kill_at:
            raise _Killed()

    def status(self, run):
        return self.state[run]


def _spawn_claimed(root, monkeypatch, signer):
    monkeypatch.setattr(jr, 'signer_for', lambda rec: signer)
    assert _st(root, '--ephemeral', '--job', 'task', '--repo', 'o/n',
               '--item', 'it-1', '--harness', 'claude') == cli.OK
    (rec,) = eph.records(root)
    assert rec['shuttle_run']['steps'] == ['claim']
    return rec


def _report(root, rec):
    eph.finish(root, rec['name'], 'done', 'finished', 'report',
               persist_event=lambda *a: None, comment=lambda *a: None,
               schedule_teardown=lambda *a: None, now=rec['spawned_at'] + 1)


def test_killed_report_keeps_each_signed_step_and_teardown_ends_the_run(
        store, monkeypatch, published_definitions):
    root = store[0]
    signer = _ShuttleSigner(kill_at='work')
    rec = _spawn_claimed(root, monkeypatch, signer)
    with pytest.raises(_Killed):
        _report(root, rec)
    # Live ledgers said `claimed` here while shuttle said `worked`.
    assert signer.state[rec['name']] == 'worked'
    assert eph.read(root, rec['name'])['shuttle_run']['state'] == 'claimed'
    eph.teardown(root, rec['name'], kill_session=lambda s: None)
    run = eph.read(root, rec['name'])['shuttle_run']
    assert run['state'] == 'reported' == signer.state[rec['name']]
    assert run['steps'] == ['claim', 'work', 'report']
    assert run['resynced_from'] == 'claimed'


def test_report_stores_a_step_before_signing_the_next(
        store, monkeypatch, published_definitions):
    root = store[0]
    signer = _ShuttleSigner(kill_at='report')
    seen, advance = {}, signer.advance

    def observed(run, step):
        seen[step] = eph.read(root, run)['shuttle_run']['steps']
        return advance(run, step)
    signer.advance = observed
    rec = _spawn_claimed(root, monkeypatch, signer)
    with pytest.raises(_Killed):
        _report(root, rec)
    # One store at the end of the walk left `work` unrecorded when `report` died.
    assert seen['report'] == ['claim', 'work']


def test_teardown_leaves_an_ended_run_alone(store, monkeypatch, published_definitions):
    root = store[0]
    signer = _ShuttleSigner()
    rec = _spawn_claimed(root, monkeypatch, signer)
    _report(root, rec)
    calls = len(signer.calls)
    eph.teardown(root, rec['name'], kill_session=lambda s: None)
    assert len(signer.calls) == calls
    assert eph.read(root, rec['name'])['shuttle_run']['state'] == 'reported'


def test_ending_without_a_signer_says_so(store, monkeypatch, published_definitions):
    root = store[0]
    rec = _spawn_claimed(root, monkeypatch, _ShuttleSigner())
    monkeypatch.setattr(jr, 'signer_for', lambda rec: None)
    _report(root, rec)
    run = eph.read(root, rec['name'])['shuttle_run']
    assert run['state'] == 'claimed'
    assert 'no signer configured' in run['error']
