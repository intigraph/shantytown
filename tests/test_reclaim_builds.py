import fcntl
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, config, disk, ephemeral as eph, reclaim_builds as rb


def age(path):
    old = time.time() - 86400
    for p in [*path.rglob('*'), path]:
        os.utime(p, (old, old))


@pytest.fixture
def case(tmp_path, monkeypatch):
    builds = tmp_path / 'targets'
    builds.mkdir()
    policy = config.Ephemeral(disk_floor_gb=5, build_root=str(builds))
    c = SimpleNamespace(root=tmp_path, item='incident', reason='stalled cleanup', apply=True,
                        actor='operator', role='lead', status='open', comments=[], free=100)
    c.audit = tmp_path / 'reclaim-builds.jsonl'

    def job(i, **changes):
        name = f'eph-task-{i:06x}'
        row = dict(name=name, job='task', workspace=str(tmp_path / 'trees' / name),
                   state=eph.DONE, ended_at=time.time() - 86400)
        row.update(changes)
        eph.write(tmp_path, row)
        path = builds / (name + '-0123456789ab')
        path.mkdir()
        (path / 'CACHEDIR.TAG').touch()
        (path / 'debug').mkdir()
        (path / 'debug/.cargo-lock').touch()
        (path / 'debug/output').write_bytes(b'x' * 8192)
        age(path)
        return path

    c.job = job
    c.path = job(1)
    c.name = c.path.name[:-13]
    c.lock = c.path / 'debug/.cargo-lock'
    monkeypatch.setattr(config, 'load_or_default', lambda root: (SimpleNamespace(ephemeral=policy), None))
    monkeypatch.setattr(cli, '_spawn_actor', lambda **kw: c.actor)
    monkeypatch.setattr(cli, '_spawn_inside', lambda *a, **kw: None)
    monkeypatch.setattr(cli, '_registry', lambda a: SimpleNamespace(get=lambda n: c))
    monkeypatch.setattr(cli, '_tracker', lambda a: SimpleNamespace(get=lambda i: SimpleNamespace(id=i, status=c.status)))
    monkeypatch.setattr(cli, '_post_item_comment', lambda t, i, body, actor: c.comments.append(body))
    monkeypatch.setattr(rb, '_processes', lambda: [Path('/proc/self')])
    monkeypatch.setattr(disk, 'read', lambda *a: disk.Reading(
        disk.LOST if c.free is None else disk.OK if c.free >= 5 * disk.GB else disk.LOW,
        str(tmp_path), 5, None if c.free is None else c.free / disk.GB))
    return c


@pytest.mark.parametrize('rule', [
    'worker', 'anonymous', 'ephemeral', 'enough', 'unknown', 'not stuck', 'closed',
    'missing item', 'blank reason', 'live', 'pid', 'extra worktree', 'open file',
    'cwd', 'cargo lock', 'recent', 'link', 'outside', 'shared', 'ambiguous',
    'audit unavailable', 'untrusted', 'unknown process', 'worktree', 'bad suffix',
])
def test_refuses_without_deletion(case, rule, monkeypatch):
    c = case
    path = c.path
    row = eph.read(c.root, c.name)
    held = None
    if rule == 'worker':
        c.role = 'worker'
    elif rule == 'anonymous':
        c.actor = None
    elif rule == 'ephemeral':
        c.actor = c.name
    elif rule == 'enough':
        c.free = 5 * disk.GB
    elif rule == 'unknown':
        c.free = None
    elif rule == 'not stuck':
        eph.write(c.root, dict(row, ended_at=time.time() - 1000))
    elif rule == 'closed':
        c.status = 'closed'
    elif rule == 'missing item':
        c.item = ''
    elif rule == 'blank reason':
        c.reason = '  '
    elif rule == 'live':
        eph.write(c.root, dict(row, state=eph.LIVE))
    elif rule == 'pid':
        eph.write(c.root, dict(row, pid=os.getpid()))
    elif rule in ('extra worktree', 'ambiguous'):
        extra = dict(workspace=row['workspace'])
        c.job(2, state=eph.LIVE if rule == 'extra worktree' else eph.DONE,
              worktrees=[extra]).rename(c.root / 'other')
    elif rule == 'open file':
        held = (path / 'debug/output').open()
    elif rule == 'cwd':
        monkeypatch.chdir(path / 'debug')
    elif rule == 'cargo lock':
        held = c.lock.open('r+')
        fcntl.flock(held, fcntl.LOCK_EX)
        monkeypatch.setattr(rb, '_processes', lambda: [])
    elif rule == 'recent':
        (path / 'debug/output').touch()
    elif rule == 'link':
        path = path.rename(c.root / 'outside')
        c.path.symlink_to(path)
    elif rule == 'outside':
        path = path.rename(c.root / path.name)
    elif rule == 'shared':
        path = path.rename(path.parent / 'shared')
    elif rule == 'audit unavailable':
        c.audit.mkdir()
    elif rule == 'untrusted':
        eph.record_path(c.root, c.name).chmod(0o666)
    elif rule == 'unknown process':
        monkeypatch.setattr(rb, '_processes', lambda: [c.root])
    elif rule == 'worktree':
        (path / '.git').touch()
        age(path)
    elif rule == 'bad suffix':
        path = path.rename(path.parent / (c.name + '-other'))
    try:
        assert rb.command(c) != 0
        assert (path / 'debug/output').stat().st_size == 8192
        assert not c.comments
    finally:
        if held:
            held.close()


def test_mixed_ledger_and_dry_run(case, capsys):
    c = case
    ended = [c.path] + [c.job(i) for i in range(2, 11)]
    live = c.job(11, state=eph.LIVE)
    bad = c.job(12)
    ledger = eph.ledger_dir(c.root)
    (ledger / (bad.name[:-13] + '.json')).write_text('{')
    for p in ended:
        (ledger / (p.name[:-13] + eph.BINDING_SUFFIX)).write_text('{}')
    c.apply = False
    assert rb.command(c) == 0
    assert not c.audit.exists() and not c.comments and all(p.exists() for p in ended)
    c.apply = True
    assert rb.command(c) == 0
    assert bad.exists() and live.exists() and not any(p.exists() for p in ended)
    assert bad.name[:-13] in capsys.readouterr().out
    assert c.audit.stat().st_mode & 0o777 == 0o600
    rows = [json.loads(line) for line in c.audit.read_text().splitlines()]
    assert rows[0]['caller'] == c.actor and rows[0]['reason'] == c.reason
    assert len(rows[0]['plan']) == 10
    assert sum(r.get('status') == 'removed' for r in rows) == 10
    assert len(c.comments) == 1 and all(str(p) in c.comments[0] for p in ended)


def test_new_claim_after_plan(case, monkeypatch):
    original = rb._append
    def append(fd, row):
        original(fd, row)
        if 'plan' in row:
            eph.write(case.root, dict(eph.read(case.root, case.name), state=eph.LIVE))
    monkeypatch.setattr(rb, '_append', append)
    rb.command(case)
    assert case.path.exists() and 'skipped' in case.audit.read_text()


def test_tracker_outage_after_check(case, monkeypatch, capsys):
    def offline(*args):
        raise OSError('offline')
    monkeypatch.setattr(cli, '_post_item_comment', offline)
    assert rb.command(case) != 0
    assert not case.path.exists() and 'removed' in case.audit.read_text()
    assert 'st work item comment' in capsys.readouterr().err
