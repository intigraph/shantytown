import fcntl
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, config, disk, ephemeral as eph, reclaim_builds as rb

LINUX_ONLY = pytest.mark.linux_only('/proc process and descriptor inspection')


REAL_PROCESSES = rb._processes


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
    'audit unavailable', 'untrusted', 'unknown ownership', 'worktree', 'bad suffix',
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
    elif rule == 'unknown ownership':
        def inaccessible():
            raise PermissionError
        monkeypatch.setattr(rb, '_processes', lambda: [SimpleNamespace(stat=inaccessible)])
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


@LINUX_ONLY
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


@LINUX_ONLY
def test_new_claim_after_plan(case, monkeypatch):
    original = rb._append
    def append(fd, row):
        original(fd, row)
        if 'plan' in row:
            eph.write(case.root, dict(eph.read(case.root, case.name), state=eph.LIVE))
    monkeypatch.setattr(rb, '_append', append)
    rb.command(case)
    assert case.path.exists() and 'skipped' in case.audit.read_text()


@LINUX_ONLY
def test_tracker_outage_after_check(case, monkeypatch, capsys):
    def offline(*args):
        raise OSError('offline')
    monkeypatch.setattr(cli, '_post_item_comment', offline)
    assert rb.command(case) != 0
    assert not case.path.exists() and 'removed' in case.audit.read_text()
    assert 'st work item comment' in capsys.readouterr().err


def test_build_policy(tmp_path):
    file = tmp_path / 'shantytown.toml'
    file.write_text(f'[ephemeral]\nbuild_root = "{tmp_path}"\nbuild_idle_minutes = 10\n'
                    'build_stuck_minutes = 45\nbuild_headroom_gb = 2\n')
    policy = config.load(tmp_path).ephemeral
    assert policy.build_root == str(tmp_path)
    assert (policy.build_idle_minutes, policy.build_stuck_minutes, policy.build_headroom_gb) == (10, 45, 2)
    for invalid in ('build_root = "."', 'build_idle_minutes = 0',
                    'build_stuck_minutes = true', 'build_headroom_gb = -1'):
        file.write_text(f'[ephemeral]\n{invalid}\n')
        with pytest.raises(config.ConfigError):
            config.load(tmp_path)


@pytest.mark.parametrize('claim', [pytest.param('none', marks=LINUX_ONLY), 'primary', 'extra', 'ended', 'unknown'])
def test_workspace_key(case, claim):
    import hashlib
    import subprocess

    c = case
    row = eph.read(c.root, c.name)
    path = Path(row['workspace'])
    path.mkdir(parents=True)
    origin = 'https://example.org/sample.git'
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run(['git', '-C', str(path), 'remote', 'add', 'origin', origin], check=True)
    key = hashlib.sha256((origin + '\0' + str(path)).encode()).hexdigest()[:12]
    target = c.path.rename(c.path.parent / ('sample-' + key))
    if claim != 'none':
        args = dict(state={'ended': eph.DONE, 'unknown': 'unknown'}.get(claim, eph.LIVE))
        if claim == 'primary':
            args.update(workspace=str(path))
        else:
            args.update(worktrees=[dict(workspace=str(path))])
        c.job(2, **args).rename(c.root / 'other')
    assert (rb.command(c) == 0) == (claim == 'none')
    assert target.exists() == (claim != 'none')


def test_other_run_holds_root(case):
    with rb._directory(case.path.parent) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert rb.command(case) != 0
    assert case.path.exists() and not case.audit.exists()


@LINUX_ONLY
def test_lock_held_through_unlink(case, monkeypatch):
    original = os.unlink
    checked = []

    def unlink(name, **kwargs):
        if name == '.cargo-lock':
            with case.lock.open('r+') as other, pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            checked.append(name)
        return original(name, **kwargs)

    monkeypatch.setattr(os, 'unlink', unlink)
    assert rb.command(case) == 0
    assert checked == ['.cargo-lock']


@LINUX_ONLY
def test_headroom_and_demo(case, monkeypatch):
    c = case
    targets = [c.path, c.job(2), c.job(3)]
    original = os.rmdir

    def remove(name, **kwargs):
        original(name, **kwargs)
        if name in {p.name for p in targets}:
            c.free += 8192

    c.free = 5 * disk.GB - 4096
    monkeypatch.setattr(os, 'rmdir', remove)
    print('before:', len(targets), 'temporary targets')
    c.apply = False
    assert rb.command(c) == 0
    c.apply = True
    # Cross the floor on the first removal and the headroom on the second.
    start = c.free
    def free(*args):
        return c.free if c.free < start + 16384 else 6 * disk.GB
    monkeypatch.setattr(rb, '_free', free)
    assert rb.command(c) == 0
    left = sum(p.exists() for p in targets)
    print('after:', left, 'temporary targets')
    assert left == 1 and 'free space restored' in c.comments[0]


def test_exec_in_use(case, monkeypatch):
    proc = case.root / 'process'
    proc.mkdir()
    (proc / 'fd').mkdir()
    (proc / 'exe').symlink_to(case.path / 'debug/output')
    (proc / 'cwd').symlink_to(case.root)
    monkeypatch.setattr(rb, '_processes', lambda: [proc])
    assert rb.command(case) != 0
    assert case.path.exists()


def test_recheck_idle_and_owner(case, monkeypatch):
    original = rb._append
    def append(fd, row):
        original(fd, row)
        if 'plan' in row:
            eph.write(case.root, dict(eph.read(case.root, case.name), ended_at=time.time() - 1900))
    monkeypatch.setattr(rb, '_append', append)
    rb.command(case)
    assert case.path.exists()


def test_workspace_nested_in_target_is_never_build_output(case):
    case.job(2, state=eph.LIVE, worktrees=[dict(workspace=str(case.path / 'debug'))])
    assert rb.command(case) != 0
    assert case.path.exists()


def test_nested_link_preserves_entire_tree(case):
    outside = case.root / 'personal'
    outside.write_text('keep')
    link = case.path / 'debug/link'
    link.symlink_to(outside)
    age(case.path)
    assert rb.command(case) != 0
    assert case.lock.exists() and link.is_symlink() and outside.read_text() == 'keep'


@LINUX_ONLY
def test_new_process_after_plan(case, monkeypatch):
    original = rb._append
    held = []
    def append(fd, row):
        original(fd, row)
        if 'plan' in row:
            held.append((case.path / 'debug/output').open())
    monkeypatch.setattr(rb, '_append', append)
    try:
        rb.command(case)
        assert held and case.path.exists() and 'skipped' in case.audit.read_text()
    finally:
        for stream in held:
            stream.close()


@LINUX_ONLY
def test_process_exits_during_identification(case, monkeypatch, capsys):
    process = case.root / '123'
    process.mkdir()
    (process / 'exe').symlink_to('/usr/bin/cargo')
    identify = rb.event_cleanup.unreadable_blocks

    def exit_after_read(pid):
        blocks = identify(pid)
        (pid / 'exe').unlink()
        pid.rmdir()
        return blocks

    monkeypatch.setattr(rb.event_cleanup, 'unreadable_blocks', exit_after_read)
    monkeypatch.setattr(rb, '_processes', lambda: [process])
    case.apply = False
    assert rb.command(case) == 0
    assert not process.exists()
    assert 'unreadable' not in capsys.readouterr().out


@LINUX_ONLY
@pytest.mark.parametrize('tool', ['cargo', 'python3.11'])
def test_private_processes_and_visible_use(case, monkeypatch, capsys, tool):
    proc = case.root / 'proc'
    foreign, own, reader = [proc / str(i) for i in range(1, 4)]
    for p in (foreign, own, reader):
        (p / 'fd').mkdir(parents=True)
        (p / 'cwd').symlink_to('/')
        (p / 'root').symlink_to('/')
        (p / 'exe').symlink_to('/usr/bin/' + tool)
    original_stat = Path.stat
    original_iter = Path.iterdir

    def owner(path, **kwargs):
        if path == foreign:
            return SimpleNamespace(st_uid=0 if os.getuid() else 1)
        return original_stat(path, **kwargs)

    def descriptors(path):
        if path in (foreign / 'fd', own / 'fd'):
            raise PermissionError(path)
        return original_iter(path)

    monkeypatch.setattr(Path, 'stat', owner)
    monkeypatch.setattr(Path, 'iterdir', descriptors)
    monkeypatch.setattr(rb, '_processes', lambda: [foreign, own, reader])
    case.apply = False
    assert rb.command(case) != 0
    assert f'unreadable process {own}' in capsys.readouterr().out
    original_readlink = os.readlink
    private = {own / 'exe', own / 'cwd'}

    def readlink(path, **kwargs):
        if path in private:
            raise PermissionError(path)
        return original_readlink(path, **kwargs)

    monkeypatch.setattr(os, 'readlink', readlink)
    (own / 'root').unlink()
    (own / 'root').symlink_to(case.path)
    assert rb.command(case) != 0
    assert f'in use by {own}' in capsys.readouterr().out
    private.add(own / 'root')
    link = reader / 'fd/3'
    link.symlink_to(case.path / 'debug/output')
    assert rb.command(case) != 0
    assert f'in use by {reader}' in capsys.readouterr().out
    link.unlink()
    assert rb.command(case) == 0
    output = capsys.readouterr().out
    assert output.count('unreadable foreign processes: 1') == 1
    assert output.count('unreadable owned processes: 1') == 1


def linked_output(path):
    deps = path / 'debug/deps'
    deps.mkdir()
    (deps / 'output-copy').hardlink_to(path / 'debug/output')
    age(path)


@LINUX_ONLY
def test_linked_output_removed(case):
    linked_output(case.path)
    assert rb.command(case) == 0
    assert not case.path.exists()


def allocated(path):
    return sum(p.stat().st_blocks * 512 for p in [path, *path.rglob('*')]
               if p.name != 'output-copy')


def read_plan(capsys):
    line, = [line for line in capsys.readouterr().out.splitlines() if line.startswith('plan ')]
    return json.loads(line.removeprefix('plan '))


@LINUX_ONLY
def test_linked_output_counted_once(case, capsys):
    linked_output(case.path)
    case.apply = False
    assert rb.command(case) == 0
    assert read_plan(capsys)['bytes'] == allocated(case.path)


@LINUX_ONLY
def test_old_access_time(case, monkeypatch):
    # Simulate a relatime update even on noatime test filesystems.
    original = os.listdir

    def listing(fd):
        names = original(fd)
        if isinstance(fd, int) and os.path.samestat(os.fstat(fd), case.path.stat()):
            os.utime(fd, (time.time(), os.fstat(fd).st_mtime))
        return names

    monkeypatch.setattr(os, 'listdir', listing)
    for directory in (case.path, case.path / 'debug'):
        os.utime(directory, (1, directory.stat().st_mtime))
    assert rb.command(case) == 0
    assert not case.path.exists()


# The statuses that reach removal need /proc to prove no process holds the tree.
@pytest.mark.parametrize('status', [
    *(pytest.param(s, marks=LINUX_ONLY) for s in
      ('in_progress', 'blocked', 'deferred', 'in_review', 'awaiting_acceptance', 'hooked')),
    'unknown', None, 'tombstone'])
def test_item_status(case, status):
    case.status = status
    refused = status in ('unknown', None, 'tombstone')
    assert (rb.command(case) != 0) == refused
    assert case.path.exists() == refused


@LINUX_ONLY
def test_untrusted_ledger_summary(case, capsys):
    for i in range(2, 12):
        path = case.job(i)
        eph.record_path(case.root, path.name[:-13]).chmod(0o660)
        if i != 11:
            path.rename(case.root / path.name)
    assert rb.command(case) == 0
    out = capsys.readouterr().out
    assert out.count('skipped 10 records: unsafe ledger record') == 1
    assert 'eph-task-000002' not in out
    assert path.name in out and path.exists() and not case.path.exists()


@LINUX_ONLY
def test_real_process_scan_recovery(case, monkeypatch, capsys):
    monkeypatch.setattr(rb, '_processes', REAL_PROCESSES)
    case.status = 'in_progress'
    linked_output(case.path)
    size = allocated(case.path)
    os.utime(case.path, (1, case.path.stat().st_mtime))
    case.apply = False
    assert rb.command(case) == 0
    assert case.path.exists() and not case.audit.exists() and not case.comments
    assert read_plan(capsys)['bytes'] == size
    case.apply = True
    assert rb.command(case) == 0
    assert not case.path.exists()
    plan, result, final = map(json.loads, case.audit.read_text().splitlines())
    assert plan['plan'][0]['bytes'] == result['bytes'] == size
    assert result['status'] == 'removed' and result['path'] == str(case.path)
    assert case.comments == [final['comment']]
    assert result.pop('at') >= plan['at']
    assert json.loads(case.comments[0].splitlines()[-1]) == result
    assert 'Free bytes before 100, after 100' in case.comments[0]
