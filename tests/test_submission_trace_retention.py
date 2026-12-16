"""Aggregate custody, pressure and dry-run controls; all evidence is temporary."""
import json
import os
from pathlib import Path

import pytest

from shantytown import submission_trace_retention as retention

NOW = 2_000_000
OLD = NOW - 8 * 86400


def trace(root, number=1, *, at=OLD, size=4, state='done', **extra):
    directory = root / 'ephemeral'
    directory.mkdir(mode=0o700, exist_ok=True)
    job = f'eph-task-{number:06x}'
    path = directory / f'{job}.submission-{number:032x}.jsonl'
    path.write_bytes(b'x' * size)
    path.chmod(0o600)
    os.utime(path, (at, at))
    record = dict(name=job, state=state, ended_at=at, torn_down_at=at, **extra)
    (directory / (job + '.json')).write_text(json.dumps(record))
    return path


def prune(root, **kw):
    return retention.prune(root, now=NOW, pane_alive=lambda _: False, **kw)


def test_expired_terminal_trace_and_dry_run_inventory(tmp_path):
    expired = trace(tmp_path, size=9)
    fresh = trace(tmp_path, 2, at=NOW - 5, size=7)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (expired, fresh)}
    plan = prune(tmp_path)
    assert plan['before'] == {'count': 2, 'bytes': 16}
    assert plan['after'] == {'count': 1, 'bytes': 7}
    assert plan['planned'] == [expired.name] and plan['removed'] == []
    assert before == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in (expired, fresh)}
    result = prune(tmp_path, dry_run=False)
    assert result['after'] == plan['after'] and result['removed'] == [expired.name]
    assert not expired.exists() and fresh.exists()
    assert fresh.stat().st_mode & 0o777 == 0o600


def test_count_pressure_keeps_newest_terminal_traces(tmp_path):
    paths = [trace(tmp_path, n, at=NOW - 100 + n) for n in range(1, 5)]
    result = prune(tmp_path, max_count=2, dry_run=False)
    assert result['after'] == {'count': 2, 'bytes': 8}
    assert result['removed'] == [p.name for p in paths[:2]]
    assert [p.exists() for p in paths] == [False, False, True, True]


def test_byte_pressure_and_protected_overflow_are_reported(tmp_path):
    old = trace(tmp_path, at=NOW - 100, size=8)
    protected = trace(tmp_path, 2, size=20, state='live')
    result = prune(tmp_path, max_bytes=16, dry_run=False)
    assert result['removed'] == [old.name]
    assert result['after'] == {'count': 1, 'bytes': 20}
    assert result['protected'] == {'count': 1, 'bytes': 20}
    assert result['over_limit'] and protected.exists()
    assert 'over_limit=True' in retention.summary(result)


@pytest.mark.parametrize('state', ['live', 'launching', 'ending', 'queued', 'unknown'])
def test_active_and_inflight_jobs_survive_even_zero_budget(tmp_path, state):
    path = trace(tmp_path, state=state)
    result = prune(tmp_path, max_count=0, max_bytes=0, dry_run=False)
    assert path.exists() and result['over_limit']
    assert result['reasons'] == {'active-or-inflight': 1}


@pytest.mark.parametrize('flag', ['submission_unverified', 'retain_submission_traces', 'sidecar'])
def test_incident_and_explicit_retention_survive(tmp_path, flag):
    extra = {flag: {'reason': 'incident'}} if flag != 'sidecar' else {}
    path = trace(tmp_path, **extra)
    if flag == 'sidecar':
        marker = Path(str(path) + '.retain')
        marker.write_text('incident proof')
        marker.chmod(0o600)
    result = prune(tmp_path, dry_run=False)
    assert path.exists() and not result['removed']
    assert result['protected']['count'] == 1


@pytest.mark.parametrize('kind', ['missing', 'malformed', 'symlink'])
def test_unknown_ledger_never_authorizes_pruning(tmp_path, kind):
    path = trace(tmp_path)
    ledger = path.parent / 'eph-task-000001.json'
    ledger.unlink()
    target = tmp_path / 'outside'
    target.write_text('do not read or change')
    if kind == 'malformed':
        ledger.write_text('{')
    elif kind == 'symlink':
        ledger.symlink_to(target)
    result = prune(tmp_path, dry_run=False)
    assert path.exists() and result['reasons'] == {'custody-unknown': 1}
    assert target.read_text() == 'do not read or change'


@pytest.mark.parametrize('answer', [None, True, 'error'])
def test_surviving_or_unknown_pane_keeps_terminal_evidence(tmp_path, answer):
    path = trace(tmp_path)
    def alive(_):
        if answer == 'error':
            raise OSError('probe failed')
        return answer
    result = retention.prune(tmp_path, now=NOW, pane_alive=alive, dry_run=False)
    assert path.exists() and result['protected']['count'] == 1


def test_regular_private_files_only_and_exact_directory(tmp_path):
    removable = trace(tmp_path)
    linked = trace(tmp_path, 2)
    target = tmp_path / 'target'
    target.write_bytes(b'incident')
    linked.unlink()
    linked.symlink_to(target)
    hard = trace(tmp_path, 3)
    os.link(hard, tmp_path / 'hardlink')
    public = trace(tmp_path, 4)
    public.chmod(0o644)
    unrelated = removable.parent / 'do-not-prune.jsonl'
    unrelated.write_text('not a submission trace')
    nested = removable.parent / 'nested'
    nested.mkdir()
    nested_trace = nested / removable.name
    nested_trace.write_text('nested evidence')
    result = prune(tmp_path, dry_run=False)
    assert result['removed'] == [removable.name]
    assert result['skipped_nonregular'] == 1
    assert linked.is_symlink() and target.read_bytes() == b'incident'
    assert hard.exists() and public.exists() and unrelated.exists() and nested_trace.exists()


def test_trace_replaced_during_custody_recheck_is_retained(tmp_path):
    path = trace(tmp_path)
    calls = 0
    def alive(_):
        nonlocal calls
        calls += 1
        if calls == 2:
            path.unlink()
            path.write_text('new evidence')
            path.chmod(0o600)
        return False
    result = retention.prune(tmp_path, now=NOW, pane_alive=alive, dry_run=False)
    assert path.read_text() == 'new evidence'
    assert not result['removed'] and result['reasons']['changed-or-unknown'] == 1


def test_future_trace_and_incomplete_teardown_are_retained(tmp_path):
    future = trace(tmp_path, at=NOW + 1)
    incomplete = trace(tmp_path, 2)
    ledger = incomplete.parent / 'eph-task-000002.json'
    value = json.loads(ledger.read_text()); del value['torn_down_at']
    ledger.write_text(json.dumps(value))
    result = prune(tmp_path, dry_run=False)
    assert future.exists() and incomplete.exists() and result['protected']['count'] == 2


def test_directory_symlink_is_refused_without_touching_target(tmp_path):
    real = tmp_path / 'real'
    real.mkdir()
    path = trace(real)
    (tmp_path / 'ephemeral').symlink_to(real / 'ephemeral', target_is_directory=True)
    with pytest.raises(OSError):
        prune(tmp_path, dry_run=False)
    assert path.exists()


def test_existing_reaper_dry_run_reports_inventory(tmp_path, monkeypatch):
    from shantytown import ephemeral, ephemeral_worktrees
    path = trace(tmp_path)
    monkeypatch.setattr(ephemeral_worktrees, 'reap_worktrees', lambda *a, **kw: [])
    monkeypatch.setattr(ephemeral, 'records', lambda _: [])
    monkeypatch.setattr(ephemeral, 'live', lambda _: [])
    result = ephemeral.reap(tmp_path, pane_alive=lambda _: False,
                            end=lambda *a: pytest.fail('unexpected teardown'), now=NOW, dry_run=True)
    assert path.exists()
    assert any('would prune 1; count 1 -> 0; bytes 4 -> 0' in line for line in result)


def test_existing_group_shared_layout_keeps_trace_content_private(tmp_path):
    path = trace(tmp_path)
    path.parent.chmod(0o775)
    (path.parent / 'eph-task-000001.json').chmod(0o664)
    assert prune(tmp_path, dry_run=False)['removed'] == [path.name]


def test_world_writable_directory_is_refused(tmp_path):
    path = trace(tmp_path)
    path.parent.chmod(0o777)
    with pytest.raises(ValueError, match='directory'):
        prune(tmp_path, dry_run=False)
    assert path.exists()


def test_pane_census_is_single_scoped_read_and_unknown_is_not_absence(monkeypatch):
    from types import SimpleNamespace
    commands = []
    def run(command, **kwargs):
        commands.append(command)
        assert kwargs['timeout'] == 2
        return SimpleNamespace(returncode=0, stdout='%1\tst-eph-task-000001\t0\n%2\tst-eph-task-000002\t1\n')
    monkeypatch.setattr(retention.subprocess, 'run', run)
    panes = SimpleNamespace(_cmd=lambda *args: ['tmux', '-L', 'declared', *args])
    alive = retention.pane_snapshot(panes)
    for _ in range(100):
        assert alive('st-eph-task-000001') is True
        assert alive('st-eph-task-000002') is False
    assert len(commands) == 1 and commands[0][:3] == ['tmux', '-L', 'declared']
    monkeypatch.setattr(retention.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1))
    assert retention.pane_snapshot(panes)('st-eph-task-000002') is None
    assert retention.pane_snapshot(object())('anything') is None
