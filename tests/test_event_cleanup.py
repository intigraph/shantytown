import json
import time
import os
from pathlib import Path
import subprocess


import pytest

from shantytown import event_cleanup as c


def git(*args):
    p = subprocess.run(['git', *map(str, args)], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    remote = tmp_path / 'remote.git'
    git('init', '--bare', remote)
    primary = tmp_path / 'primary'
    git('clone', remote, primary)
    git('-C', primary, 'config', 'user.name', 'Fixture')
    git('-C', primary, 'config', 'user.email', 'fixture@example.invalid')
    (primary / '.gitignore').write_text('build/\nnode_modules/\ntarget/\n')
    (primary / 'source').write_text('work\n')
    git('-C', primary, 'add', '.')
    git('-C', primary, 'commit', '-m', 'fixture')
    git('-C', primary, 'push', 'origin', 'HEAD')
    tree = tmp_path / 'worker'
    git('-C', primary, 'worktree', 'add', '-b', 'worker', tree)
    return tmp_path / 'state', primary, tree


def sweep(repo, **kw):
    root, primary, tree = repo
    return c.cleanup(root, 'worker', [tree], primary=[primary], trigger='ephemeral', dry_run=False,
                     busy=lambda p: False, log=lambda s: None, **kw)


def test_clean_remote_backed_tree_removed_without_deleting_branch(repo):
    root, primary, tree = repo
    (tree / 'build').mkdir()
    (tree / 'build/output').write_bytes(b'x' * 8192)
    rows = sweep(repo)
    assert not tree.exists()
    assert sum(row['bytes'] for row in rows) > 8192
    assert git('-C', primary, 'rev-parse', 'worker')
    assert 'trigger="ephemeral"' in c.metrics(root)


@pytest.mark.parametrize('case', ['dirty', 'untracked', 'unpushed', 'stash', 'locked'])
def test_work_is_retained(repo, case):
    _, primary, tree = repo
    if case == 'dirty':
        (tree / 'source').write_text('valuable\n')
    elif case == 'untracked':
        (tree / 'new-work').write_text('valuable\n')
    elif case == 'unpushed':
        (tree / 'source').write_text('valuable\n')
        git('-C', tree, 'commit', '-am', 'local-only')
    elif case == 'stash':
        (tree / 'source').write_text('valuable\n')
        git('-C', tree, 'stash', 'push')
    else:
        git('-C', primary, 'worktree', 'lock', tree)
    head = git('-C', tree, 'rev-parse', 'HEAD')
    sweep(repo)
    if case == 'untracked':
        # D3 (aegis-wye3): an ended job's untracked files are archived on this
        # host, noted on HEAD, and dropped; the tree then goes.
        assert not tree.exists()
        note = json.loads(git('-C', primary, 'notes', '--ref=rescue', 'show', head))
        import tarfile
        with tarfile.open(note['archive']) as tar:
            assert tar.getnames() == ['new-work']
        return
    if case == 'unpushed':
        # Job end syncs commits to a rescue branch, then nothing is left to keep.
        assert git('-C', primary, 'ls-remote', '--heads', 'origin',
                   'wt/rescue/worker').split()[0] == head
        assert not tree.exists()
        return
    assert tree.is_dir()
    if case == 'stash':
        assert git('-C', tree, 'stash', 'list')


def test_cycle_on_dirty_tree_retains_ignored_derived_output(repo):
    root, _, tree = repo
    (tree / 'source').write_text('valuable\n')
    (tree / 'build').mkdir()
    (tree / 'build/output').write_text('derived')
    c.cleanup(root, 'worker', [tree], trigger='cycle', dry_run=False, busy=lambda p: False, log=lambda s: None)
    assert (tree / 'source').read_text() == 'valuable\n'
    assert (tree / 'build').exists()


@pytest.mark.parametrize('trigger', ['ephemeral', 'pressure'])
@pytest.mark.parametrize('case', ['dirty', 'untracked', 'unpushed'])
def test_job_end_reaps_build_output_but_keeps_held_work(repo, trigger, case):
    root, primary, tree = repo
    if case == 'dirty':
        (tree / 'source').write_text('valuable\n')
    elif case == 'untracked':
        (tree / 'new-work').write_text('valuable\n')
    else:
        (tree / 'source').write_text('valuable\n')
        git('-C', tree, 'commit', '-am', 'local-only')
        # A rescue that cannot push keeps the commits, and the tree with them.
        git('-C', primary, 'remote', 'set-url', 'origin', str(tree.parent / 'missing.git'))
    for name in ('target', 'node_modules', 'build'):
        (tree / name).mkdir()
        (tree / name / 'blob').write_bytes(b'x' * 8192)
    (tree / 'target/CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n')
    rows = c.cleanup(root, 'worker', [tree], primary=[primary], trigger=trigger, dry_run=False,
                     busy=lambda p: False, log=lambda s: None)
    if case == 'untracked':
        # D3 (aegis-wye3): untracked-only work is archived and the tree goes.
        assert not tree.exists()
        return
    assert tree.is_dir()
    assert not (tree / 'target').exists() and not (tree / 'node_modules').exists()
    assert (tree / 'build/blob').exists()   # ambiguous output stays beside held work
    assert (tree / ('new-work' if case == 'untracked' else 'source')).read_text() == 'valuable\n'
    assert sum(row['bytes'] for row in rows) >= 2 * 8192
    assert any(row['reason'].startswith('workspace retained') for row in rows)
    assert f'trigger="{trigger}"' in c.metrics(root)


def test_job_end_keeps_held_build_output_in_use(repo):
    root, _, tree = repo
    (tree / 'source').write_text('valuable\n')
    (tree / 'target').mkdir()
    (tree / 'target/blob').write_text('in use')
    c.cleanup(root, 'worker', [tree], trigger='ephemeral', dry_run=False, busy=lambda p: None, log=lambda s: None)
    assert (tree / 'target/blob').read_text() == 'in use'


def test_primary_is_retained(repo):
    root, primary, _ = repo
    c.cleanup(root, 'worker', [primary], primary=[primary], trigger='cycle', dry_run=False,
              busy=lambda p: False, log=lambda s: None)
    assert primary.exists()


def test_in_use_and_unknown_are_retained(repo):
    root, _, tree = repo
    output = tree / 'build'
    output.mkdir()
    (output / 'output').write_text('derived')
    for result in (True, None):
        c.cleanup(root, 'worker', [tree], trigger='ephemeral', dry_run=False, busy=lambda p: result,
                  log=lambda s: None)
        assert output.is_dir() and tree.is_dir()


@pytest.mark.parametrize('answer,reason', [(True, 'worktree in use'),
                                             (None, 'worktree process state unknown')])
def test_a_kept_tree_says_whether_it_was_held_or_unreadable(repo, answer, reason):
    # One joint reason hid which: the ended job's own teardown holding its
    # tree read the same as a process table that could not be read.
    root, primary, tree = repo
    rows = c.cleanup(root, 'worker', [tree], primary=[primary], trigger='ephemeral', dry_run=False,
                     busy=lambda p: answer if p == tree else False, log=lambda s: None)
    assert tree.is_dir()
    assert [row['reason'] for row in rows if row['path'] == str(tree)] == [reason]


def test_link_escape_never_removed(repo):
    _, _, tree = repo
    outside = tree.parent / 'precious'
    outside.mkdir()
    (outside / 'data').write_text('preserve')
    (tree / 'build').symlink_to(outside, target_is_directory=True)
    sweep(repo)
    assert (outside / 'data').read_text() == 'preserve'
    assert tree.exists()


def test_external_targets_require_owner_and_keep_newest(repo):
    root, primary, tree = repo
    root.mkdir()
    older, newer, foreign = [tree.parent / n for n in ('old-target', 'new-target', 'foreign')]
    for p in (older, newer, foreign):
        p.mkdir()
        (p / 'CACHEDIR.TAG').write_bytes(c.CACHEDIR_SIGNATURE)
        (p / 'output').write_bytes(b'x' * 4096)
    os.utime(older, (1, 1))
    data = {'version': 1, 'owners': {'worker': {'targets': [
        {'path': str(p), 'repo': str(primary)} for p in (older, newer)]}}}
    (root / 'cleanup.json').write_text(json.dumps(data))
    sweep(repo)
    assert not older.exists()
    assert newer.is_dir() and foreign.is_dir()


def test_process_fd_positive_and_unreadable_proc(tmp_path):
    proc = tmp_path / 'proc'
    fd = proc / '123/fd'
    fd.mkdir(parents=True)
    target = tmp_path / 'target'
    target.mkdir()
    (proc / '123/cwd').symlink_to(tmp_path)
    (fd / '4').symlink_to(target / 'artifact')
    assert c.in_use(target, proc) is True
    assert c.in_use(target, tmp_path / 'missing') is None


def test_failed_fetch_preserves_worktree(repo):
    from types import SimpleNamespace
    _, _, tree = repo
    def failed_fetch(*args):
        if 'fetch' in args:
            return SimpleNamespace(returncode=1, stdout='', stderr='offline')
        return c.git(*args)
    sweep(repo, run=failed_fetch)
    assert tree.is_dir()


def test_dirty_change_during_fetch_preserved(repo):
    _, _, tree = repo
    def changed_fetch(*args):
        result = c.git(*args)
        if 'fetch' in args:
            (tree / 'source').write_text('new work during fetch')
        return result
    sweep(repo, run=changed_fetch)
    assert (tree / 'source').read_text() == 'new work during fetch'


def test_corrupt_counter_does_not_break_metrics(tmp_path):
    (tmp_path / 'cleanup').mkdir()
    (tmp_path / 'cleanup/bytes.json').write_text('bad')
    assert 'unknown' in c.metrics(tmp_path)
    # Worktree counts come from the ledger, not the counter: a true zero there.
    assert ' 0\n' not in ''.join(line + '\n' for line in c.metrics(tmp_path).splitlines()
                                 if not line.startswith('st_eph_worktrees{'))


def test_cycle_keeps_ignored_target_warm_and_receipt_persisted(repo):
    root, primary, tree = repo
    (tree / 'target').mkdir()
    (tree / 'target/artifact').write_text('warm')
    c.cleanup(root, 'worker', [tree], primary=[primary], trigger='cycle', dry_run=False,
              busy=lambda p: False, log=lambda s: None)
    assert (tree / 'target/artifact').read_text() == 'warm'
    rows = [json.loads(line) for line in (root / 'cleanup/events.jsonl').read_text().splitlines()]
    assert any(row['reason'] == 'kept warm' for row in rows)
    assert all(row['owner'] == 'worker' and row['trigger'] == 'cycle' for row in rows)


def test_job_end_does_not_keep_its_own_target_warm(repo):
    root, _, tree = repo
    (tree / 'target').mkdir()
    (tree / 'target/artifact').write_text('warm')
    rows = sweep(repo)
    assert not tree.exists()
    assert not any(row['reason'] == 'kept warm' for row in rows)


def test_locked_tree_preserves_even_ignored_build_output(repo):
    _, primary, tree = repo
    (tree / 'build').mkdir()
    (tree / 'build/output').write_text('retained by lock')
    git('-C', primary, 'worktree', 'lock', tree)
    sweep(repo)
    assert (tree / 'build/output').read_text() == 'retained by lock'


def test_receipt_matches_allocated_du_for_removed_output(repo):
    _, _, tree = repo
    output = tree / 'build'
    output.mkdir()
    (output / 'blob').write_bytes(b'x' * 19001)
    # BSD du (macOS) has no byte block size: `-B1` prints 512-byte blocks
    # there. `-k` means KiB to both, and allocation comes in whole KiB.
    measured = int(subprocess.check_output(['du', '-s', '-k', str(output)], text=True).split()[0]) * 1024
    rows = sweep(repo)
    assert next(row['bytes'] for row in rows if row['path'] == str(output)) == measured
    assert not output.exists() and not tree.exists()


def test_stale_remote_ref_without_peer_is_not_remote_proof(repo):
    _, _, tree = repo
    git('-C', tree, 'remote', 'remove', 'origin')
    git('-C', tree, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    sweep(repo)
    assert tree.exists()


def test_external_non_repository_declaration_cannot_remove_target(repo):
    root, _, tree = repo
    root.mkdir()
    plain = tree.parent / 'not-repository'
    plain.mkdir()
    targets = [tree.parent / name for name in ('older', 'newer')]
    for target in targets:
        target.mkdir()
        (target / 'CACHEDIR.TAG').write_text('cache')
    (root / 'cleanup.json').write_text(json.dumps({'version': 1, 'owners': {'worker': {
        'targets': [{'path': str(t), 'repo': str(plain)} for t in targets]}}}))
    sweep(repo)
    assert all(t.is_dir() for t in targets)


def test_foreign_process_is_skipped_before_reading_private_state(tmp_path, monkeypatch):
    from types import SimpleNamespace
    proc = tmp_path / 'proc'
    foreign = proc / '1'
    foreign.mkdir(parents=True)
    original_stat = Path.stat
    original_iterdir = Path.iterdir
    def stat(path, *args, **kwargs):
        if path == foreign:
            return SimpleNamespace(st_uid=os.getuid() + 1)
        return original_stat(path, *args, **kwargs)
    def iterdir(path):
        if path == foreign / 'fd':
            pytest.fail('foreign descriptors must not be inspected')
        return original_iterdir(path)
    def readlink(path):
        pytest.fail('foreign cwd must not be inspected')
    monkeypatch.setattr(Path, 'stat', stat)
    monkeypatch.setattr(Path, 'iterdir', iterdir)
    monkeypatch.setattr(os, 'readlink', readlink)
    assert c.in_use(tmp_path / 'target', proc) is False


def test_unreadable_own_crew_process_remains_unknown(tmp_path, monkeypatch):
    proc = tmp_path / 'proc'
    own = proc / '123'
    monkeypatch.setattr(c, 'process_exe', lambda process: Path('/usr/bin/python3'))
    (own / 'fd').mkdir(parents=True)
    original = Path.iterdir
    def denied(path):
        if path == own / 'fd':
            raise PermissionError('own process state unavailable')
        return original(path)
    monkeypatch.setattr(Path, 'iterdir', denied)
    assert c.in_use(tmp_path / 'target', proc) is None


def test_unreadable_process_owner_remains_unknown(tmp_path, monkeypatch):
    proc = tmp_path / 'proc'
    process = proc / '123'
    process.mkdir(parents=True)
    original = Path.stat
    def denied(path, *args, **kwargs):
        if path == process:
            raise PermissionError('ownership unavailable')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'stat', denied)
    assert c.in_use(tmp_path / 'target', proc) is None


def test_live_worktree_process_is_in_use_and_preserved(repo):
    import sys
    root, _, tree = repo
    process = subprocess.Popen(
        [sys.executable, '-c',
         "import sys; print('ready', flush=True); sys.stdin.read()"],
        cwd=tree, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == 'ready'
        assert c.in_use(tree) is True
        c.cleanup(root, 'worker', [tree], trigger='ephemeral', dry_run=False, log=lambda s: None)
        assert tree.is_dir()
    finally:
        process.communicate(timeout=10)


def test_unreadable_owned_process_does_not_hide_known_use(tmp_path, monkeypatch):
    proc = tmp_path / 'proc'
    denied = proc / '123'
    visible = proc / '456'
    (denied / 'fd').mkdir(parents=True)
    (visible / 'fd').mkdir(parents=True)
    target = tmp_path / 'target'
    (visible / 'cwd').symlink_to(target)
    original = Path.iterdir
    def entries(path):
        if path == proc:
            return iter((denied, visible))
        if path == denied / 'fd':
            raise PermissionError('own process state unavailable')
        return original(path)
    monkeypatch.setattr(Path, 'iterdir', entries)
    assert c.in_use(target, proc) is True


@pytest.mark.parametrize('case', ['exact', 'wrong-mainpid', 'lookup-unknown', 'wrong-comm',
                                  'wrong-ppid', 'unreadable-comm', 'unreadable-status'])
def test_only_exact_user_manager_is_exempt_from_unreadable_state(tmp_path, monkeypatch, case):
    proc = tmp_path / 'proc'
    manager = proc / '123'
    manager.mkdir(parents=True)
    (manager / 'comm').write_text('other\n' if case == 'wrong-comm' else 'systemd\n')
    (manager / 'status').write_text('PPid:\t2\n' if case == 'wrong-ppid' else 'PPid:\t1\n')
    monkeypatch.setattr(c, 'user_manager_pid', lambda: None if case == 'lookup-unknown' else
                        456 if case == 'wrong-mainpid' else 123, raising=False)
    original_iter = Path.iterdir
    original_read = Path.read_text
    monkeypatch.setattr(c, 'process_exe', lambda process: Path('/usr/bin/python3'))
    def denied(path):
        if path == manager / 'fd':
            if case == 'exact':
                pytest.fail('verified user manager private state must not be inspected')
            raise PermissionError('owned process state unavailable')
        return original_iter(path)
    def read(path, *args, **kwargs):
        if (case == 'unreadable-comm' and path == manager / 'comm' or
                case == 'unreadable-status' and path == manager / 'status'):
            raise PermissionError('manager metadata unavailable')
        return original_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'iterdir', denied)
    monkeypatch.setattr(Path, 'read_text', read)
    assert c.in_use(tmp_path / 'target', proc) is (False if case == 'exact' else None)


def test_non_manager_owned_denial_still_retains_folder(repo, monkeypatch):
    _, _, tree = repo
    proc = tree.parent / 'proc'
    other = proc / '456'
    monkeypatch.setattr(c, 'process_exe', lambda process: Path('/usr/bin/python3'))
    other.mkdir(parents=True)
    monkeypatch.setattr(c, 'user_manager_pid', lambda: 123, raising=False)
    original = Path.iterdir
    def denied(path):
        if path == other / 'fd':
            raise PermissionError('non-manager owned process unavailable')
        return original(path)
    monkeypatch.setattr(Path, 'iterdir', denied)
    assert c.in_use(tree, proc) is None
    c.cleanup(repo[0], 'worker', [tree], primary=[repo[1]], trigger='ephemeral', dry_run=False,
              busy=lambda path: c.in_use(path, proc), log=lambda line: None)
    assert tree.is_dir()


@pytest.mark.parametrize('output,rc,expected', [('123\n', 0, 123), ('0\n', 0, None),
    ('1', 0, None), ('123', 1, None), ('', 0, None), ('123\n456', 0, None), ('garbage', 0, None)])
def test_user_manager_identity_requires_successful_mainpid_lookup(monkeypatch, output, rc, expected):
    from types import SimpleNamespace
    def lookup(argv, **kwargs):
        assert argv == ['systemctl', 'show', f'user@{os.getuid()}.service', '--property=MainPID', '--value']
        assert kwargs['timeout'] == 5
        return SimpleNamespace(stdout=output, returncode=rc)
    monkeypatch.setattr(c.subprocess, 'run', lookup)
    assert c.user_manager_pid() == expected


@pytest.mark.parametrize('error', [OSError('unavailable'), subprocess.TimeoutExpired('systemctl', 5)])
def test_user_manager_lookup_failure_is_unknown(monkeypatch, error):
    def failed(*args, **kwargs):
        raise error
    monkeypatch.setattr(c.subprocess, 'run', failed)
    assert c.user_manager_pid() is None


@pytest.mark.parametrize('case,expected', [('zombie', False), ('sd-pam', False), ('ssh-agent', False),
    ('steam', False), ('name-only-agent', None), ('sd-pam-wrong-parent', None),
    ('steam-prefix', None), ('fourth-noncrew', False), ('fourth-crew', None), ('unknown-exe', False), ('fourth-noncrew-in-use', True)])
def test_unreadable_owned_process_ruling(tmp_path, monkeypatch, case, expected):
    proc = tmp_path / 'proc'
    process = proc / '456'
    (process / 'fd').mkdir(parents=True)
    (process / 'comm').write_text('(sd-pam)\n' if case.startswith('sd-pam') else 'ssh-agent\n')
    if case == 'fourth-noncrew-in-use':
        (process / 'cwd').symlink_to(tmp_path / 'target')
    parent = 123 if case == 'sd-pam' else 999
    state = 'Z' if case == 'zombie' else 'S'
    (process / 'status').write_text(f'PPid:\t{parent}\nState:\t{state} (fixture)\n')
    manager = proc / '123'
    manager.mkdir()
    (manager / 'comm').write_text('systemd\n')
    (manager / 'status').write_text('PPid:\t1\nState:\tS (sleeping)\n')
    monkeypatch.setattr(c, 'user_manager_pid', lambda: 123)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    paths = {'ssh-agent': '/usr/bin/ssh-agent', 'name-only-agent': '/tmp/python',
             'sd-pam-wrong-parent': '/usr/bin/python3',
             'steam': str(tmp_path / '.local/share/Steam/ubuntu12_32/steam'),
             'steam-prefix': str(tmp_path / '.local/share/Steam-other/python'),
             'fourth-noncrew': '/usr/bin/ordinary-app', 'fourth-crew': '/usr/bin/python3.14',
             'fourth-noncrew-in-use': '/usr/bin/ordinary-app'}
    original_iter = Path.iterdir
    original_link = os.readlink
    def denied(path):
        if path == process / 'fd':
            raise PermissionError('owned process fd unavailable')
        return original_iter(path)
    def link(path):
        if path == process / 'exe':
            if case not in paths:
                raise PermissionError('executable unavailable')
            return paths[case]
        return original_link(path)
    monkeypatch.setattr(Path, 'iterdir', denied)
    monkeypatch.setattr(os, 'readlink', link)
    assert c.in_use(tmp_path / 'target', proc) is expected


@pytest.mark.parametrize('name', ['git', 'codex', 'claude', 'node', 'python', 'python3',
                                  'python3.14', 'cargo', 'rustc', 'sd', 'st'])
def test_fourth_class_unreadable_crew_tool_keeps_folder(repo, monkeypatch, name):
    root, primary, tree = repo
    proc = tree.parent / 'proc'
    process = proc / '456'
    process.mkdir(parents=True)
    monkeypatch.setattr(c, 'user_manager_pid', lambda: None)
    original_iter = Path.iterdir
    original_link = os.readlink
    def denied(path):
        if path == process / 'fd':
            raise PermissionError('crew fd unavailable')
        return original_iter(path)
    def link(path):
        return '/usr/bin/' + name if path == process / 'exe' else original_link(path)
    monkeypatch.setattr(Path, 'iterdir', denied)
    monkeypatch.setattr(os, 'readlink', link)
    assert c.in_use(tree, proc) is None
    c.cleanup(root, 'worker', [tree], primary=[primary], trigger='ephemeral', dry_run=False,
              busy=lambda path: c.in_use(path, proc), log=lambda line: None)
    assert tree.is_dir()


@pytest.mark.parametrize('denied', ['cwd', 'fd/3'])
def test_known_descriptor_use_survives_other_unreadable_links(tmp_path, monkeypatch, denied):
    proc = tmp_path / 'proc'
    process = proc / '456'
    (process / 'fd').mkdir(parents=True)
    target = tmp_path / 'target'
    (process / 'cwd').symlink_to(tmp_path)
    (process / 'fd/3').symlink_to(tmp_path)
    (process / 'fd/4').symlink_to(target / 'artifact')
    monkeypatch.setattr(c, 'user_manager_pid', lambda: None)
    original = os.readlink
    def link(path):
        if path == process / denied:
            raise PermissionError('one link unavailable')
        if path == process / 'exe':
            return '/usr/bin/ordinary-app'  # fallback would ignore an unobservable non-crew process
        return original(path)
    monkeypatch.setattr(os, 'readlink', link)
    assert c.in_use(target, proc) is True


@pytest.mark.parametrize('known_use', [None, 'cwd', 'fd/4'])
def test_unidentifiable_owned_pid_only_blocks_known_target_use(tmp_path, monkeypatch, known_use):
    proc = tmp_path / 'proc'
    process = proc / '456'
    (process / 'fd').mkdir(parents=True)
    target = tmp_path / 'target'
    if known_use:
        (process / known_use).symlink_to(target)
    monkeypatch.setattr(c, 'user_manager_pid', lambda: None)
    original = os.readlink
    def readlink(path):
        if path in (process / 'exe', process / 'fd/3'):
            raise PermissionError('non-dumpable process')
        return original(path)
    (process / 'fd/3').touch()
    monkeypatch.setattr(os, 'readlink', readlink)
    assert c.in_use(target, proc) is bool(known_use)


def test_allocation_refusal_retains_link_and_continues_other_output(repo):
    _, _, tree = repo
    outside = tree.parent / 'outside'
    outside.mkdir()
    (outside / 'valuable').write_text('do not follow or delete')
    blocked = tree / 'build'
    blocked.mkdir()
    (blocked / 'lib64').symlink_to(outside, target_is_directory=True)
    disposable = tree / 'node_modules'
    disposable.mkdir()
    (disposable / 'output').write_bytes(b'x' * 8192)

    rows = sweep(repo)

    assert blocked.is_dir() and (blocked / 'lib64').is_symlink()
    assert (outside / 'valuable').read_text() == 'do not follow or delete'
    assert (tree / 'source').read_text() == 'work\n'
    assert not disposable.exists()
    refusal = next(row for row in rows if row['path'] == str(blocked))
    assert refusal['bytes'] == 0
    assert refusal['reason'] == 'allocation refused: ValueError: nested link or filesystem'
    assert not any(row['reason'].startswith('cleanup unknown:') for row in rows)


def test_worktree_allocation_refusal_does_not_abort_next_tree(repo):
    root, primary, tree = repo
    outside = tree.parent / 'outside'
    outside.mkdir()
    blocked = tree / 'build'
    blocked.mkdir()
    (blocked / 'lib64').symlink_to(outside, target_is_directory=True)
    other = tree.parent / 'other'
    git('-C', primary, 'worktree', 'add', '-b', 'other', other)

    rows = c.cleanup(root, 'worker', [tree, other], trigger='ephemeral', dry_run=False,
                     busy=lambda p: False, log=lambda s: None)

    assert tree.is_dir() and blocked.is_dir() and outside.is_dir()
    assert not other.exists()
    refusal = next(row for row in rows if row['path'] == str(tree))
    assert refusal['bytes'] == 0
    assert refusal['reason'] == 'allocation refused: ValueError: nested link or filesystem'
    assert any(row['path'] == str(other) and row['bytes'] > 0 for row in rows)


@pytest.mark.parametrize('route', ['lifecycle', 'spawn', 'orphan'])
@pytest.mark.parametrize('state', ['clean', 'dirty', 'unpushed', 'stash'])
def test_preservation_boundary_routes(repo, monkeypatch, route, state):
    from shantytown import ephemeral as eph, ephemeral_worktrees as ew
    root, primary, old_tree = repo
    tree = old_tree.with_name('eph-task-example')
    git('-C', primary, 'worktree', 'move', old_tree, tree)
    git('-C', tree, 'branch', '-m', 'wt/' + tree.name)
    rec = dict(name=tree.name, state=eph.DONE, repo='example/project', item='example-task',
               workspace=str(tree), worktree_of=str(primary))
    if state != 'clean':
        (tree / 'source').write_text('valuable work\n')
        if state == 'unpushed':
            git('-C', tree, 'commit', '-am', 'unpublished work')
        elif state == 'stash':
            git('-C', tree, 'stash', 'push')
    monkeypatch.setattr(c, 'in_use', lambda _: False)
    head = git('-C', tree, 'rev-parse', 'HEAD')
    if route == 'lifecycle':
        c.cleanup(root, tree.name, [tree], trigger='ephemeral', dry_run=False, rec=rec)
    elif route == 'spawn':
        eph.remove_workspace(rec, root)
    else:
        monkeypatch.setattr(ew, 'inventory', lambda: iter([tree]))
        eph.write(root, rec)
        ew.reap_worktrees(root, pane_alive=lambda _: False)
    # An ended job's verified rescue syncs its commits, so lifecycle cleanup
    # deletes the tree; the orphan reaper and a record-less spawn path keep it.
    released = state == 'unpushed' and route in ('lifecycle', 'spawn')
    assert tree.exists() == (state != 'clean' and not released)
    body = c.metrics(root)
    if state == 'clean' or released:
        assert 'st_eph_workspace_checked_timestamp_seconds{' not in body
        assert 'st_eph_workspace_unpushed_work{' not in body
        assert not (root / 'cleanup/preservation-alerts.jsonl').exists()
    else:
        assert 'st_eph_workspace_unpushed_work{' in body
        assert 'item="example-task"' in body
        alerts = [json.loads(line) for line in (root / 'cleanup/preservation-alerts.jsonl').read_text().splitlines()]
        assert alerts[-1]['job'] == tree.name
        assert alerts[-1]['repo'] == 'example/project'
        assert alerts[-1]['path'] == str(tree)
        assert alerts[-1][state if state != 'stash' else 'stashes']
    if state == 'unpushed':
        assert git('-C', primary, 'ls-remote', '--heads', 'origin', 'wt/rescue/' + tree.name).split()[0] == head
        assert 'st_eph_workspace_rescues_total 1' in body


def test_preservation_unknown_and_rescue_refusal_keep_work(repo):
    from shantytown.workspace_preservation import guard
    root, primary, tree = repo
    def unavailable(*args):
        return subprocess.CompletedProcess(args, 1, '', 'unavailable')
    assert 'UNKNOWN' in guard(root, 'worker', tree, run=unavailable)
    assert tree.exists()
    assert 'st_eph_workspace_state_unknown{' in c.metrics(root)
    (tree / 'source').write_text('local work')
    git('-C', tree, 'commit', '-am', 'unpublished work')
    git('-C', primary, 'remote', 'set-url', 'origin', str(tree.parent / 'missing.git'))
    assert guard(root, 'worker', tree, run=c.git)
    assert tree.exists()
    data = json.loads((root / 'cleanup/preservation.json').read_text())
    assert 'refused or UNKNOWN' in next(iter(data['workspaces'].values()))['rescue']


def test_external_cargo_target_retained_when_repository_dirty(repo):
    root, primary, tree = repo
    targets = [tree.parent / 'old-cache', tree.parent / 'new-cache']
    for target in targets:
        target.mkdir()
        (target / 'CACHEDIR.TAG').write_text('cache')
    root.mkdir()
    (root / 'cleanup.json').write_text(json.dumps({'version': 1, 'owners': {'worker': {
        'targets': [dict(path=str(p), repo=str(primary)) for p in targets]}}}))
    (primary / 'source').write_text('local work')
    sweep(repo)
    assert all(p.exists() for p in targets)
    assert (root / 'cleanup/preservation-alerts.jsonl').exists()


def test_uncertain_rescue_is_not_retried_and_corrupt_receipts_refuse(repo):
    from shantytown.workspace_preservation import guard
    root, primary, tree = repo
    (tree / 'source').write_text('unpublished')
    git('-C', tree, 'commit', '-am', 'local work')
    pushes = []
    def uncertain(*args):
        if 'push' in args:
            pushes.append(args)
            return subprocess.CompletedProcess(args, 1, '', 'lost reply')
        return c.git(*args)
    assert guard(root, 'worker', tree, run=uncertain)
    assert guard(root, 'worker', tree, run=uncertain, attempt_rescue=False)
    assert guard(root, 'worker', tree, run=uncertain)
    assert len(pushes) == 1
    (root / 'cleanup/preservation.json').write_text('corrupt')
    assert 'UNKNOWN' in guard(root, 'worker', tree, run=c.git)
    assert tree.exists()


def test_deleted_observations_retire_while_retained_observations_age(repo, monkeypatch):
    from shantytown import workspace_preservation as preservation
    root, primary, tree = repo
    monkeypatch.setattr(preservation.time, 'time', lambda: 1000)
    sweep(repo)
    assert not tree.exists()
    (primary / 'source').write_text('retained work')
    assert preservation.guard(root, 'retained', primary, run=c.git)
    monkeypatch.setattr(preservation.time, 'time', lambda: 2200)
    body = preservation.metrics(root)
    assert 'job="worker"' not in body
    assert 'job="retained"' in body
    assert ' 1000' in body
    assert 'st_eph_workspace_preservation_timestamp_seconds 2200' in body
    data = json.loads((root / 'cleanup/preservation.json').read_text())
    assert data['refusals'] == 1
    assert any('deleted' in row for row in data['workspaces'].values())


def test_successful_exit_without_removal_does_not_retire_observation(repo, monkeypatch):
    root, primary, tree = repo
    from shantytown import discard
    real = discard.aside
    # A removal that returns without removing: the tree's existence decides.
    monkeypatch.setattr(discard, 'aside', lambda r, p, **k: None if Path(p) == tree else real(r, p, **k))
    rows = sweep(repo)
    assert tree.exists()
    assert any(row['reason'] == 'removal refused' for row in rows)
    data = json.loads((root / 'cleanup/preservation.json').read_text())
    assert all('deleted' not in row for row in data['workspaces'].values())
    assert 'st_eph_workspace_checked_timestamp_seconds{' in c.metrics(root)


def test_a_stash_of_the_primary_checkout_does_not_hold_a_linked_tree(repo):
    # aegis-wye3: the stash list is the repository's; 24 unrelated quipu
    # stashes held 758 ended eph trees (270G) on /srv/fleet2.
    _, primary, tree = repo
    (primary / 'source').write_text('primary work\n')
    git('-C', primary, 'stash', 'push')
    sweep(repo)
    assert not tree.exists()
    assert git('-C', primary, 'stash', 'list')


def test_tracked_edits_beside_untracked_files_still_block(repo):
    _, primary, tree = repo
    (tree / 'source').write_text('valuable\n')
    (tree / 'new-work').write_text('valuable\n')
    sweep(repo)
    assert (tree / 'new-work').exists() and (tree / 'source').read_text() == 'valuable\n'


def test_untracked_evidence_stays_inside_the_diagnosis_window(repo):
    import time
    root, primary, tree = repo
    (tree / 'new-work').write_text('evidence\n')
    c.cleanup(root, 'worker', [tree], primary=[primary], trigger='ephemeral', dry_run=False,
              busy=lambda p: False, log=lambda s: None, retain_until=time.time() + 3600)
    assert (tree / 'new-work').exists()


def test_job_end_archive_drops_the_launcher_kit_without_archiving_it(repo):
    _, primary, tree = repo
    from shantytown.tooling import BEGIN, END
    (tree / 'CLAUDE.md').write_text(f'{BEGIN}\nkit\n{END}\n')
    _receipt(tree, 'CLAUDE.md')
    (tree / 'result.json').write_text('{}\n')
    head = git('-C', tree, 'rev-parse', 'HEAD')
    sweep(repo)
    assert not tree.exists()
    note = json.loads(git('-C', primary, 'notes', '--ref=rescue', 'show', head))
    import tarfile
    with tarfile.open(note['archive']) as tar:
        assert tar.getnames() == ['result.json']


class _LockProbe:
    """Measures the longest continuous hold of cleanup/lock from outside."""

    def __init__(self, state):
        import threading
        self.path = Path(state) / 'cleanup' / 'lock'
        self.longest = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        import fcntl
        import time
        since = None
        while not self._stop.is_set():
            try:
                with self.path.open('a') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock, fcntl.LOCK_UN)
                if since is not None:
                    self.longest = max(self.longest, time.monotonic() - since)
                since = None
            except BlockingIOError:
                since = time.monotonic() if since is None else since
            except FileNotFoundError:
                pass
            time.sleep(0.005)
        if since is not None:
            self.longest = max(self.longest, time.monotonic() - since)

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join()


def test_slow_git_never_holds_the_cleanup_lock(repo):
    # 2026-12-11 a reap held cleanup/lock across every git call of every ended
    # tree, and each spawn waited behind it in silence. Slow git must now run
    # outside the lock: the hold stays under a second, measured.
    import time
    root, primary, tree = repo
    (tree / 'build').mkdir()
    (tree / 'build/output').write_bytes(b'x' * 8192)
    calls = []

    def slow_git(*args):
        calls.append(args)
        time.sleep(0.15)
        return c.git(*args)
    with _LockProbe(root) as probe:
        rows = sweep(repo, run=slow_git)
    assert not tree.exists(), rows                  # the work still gets done
    assert len(calls) * 0.15 > 2                    # the slow git really ran
    assert probe.longest < 1.0, probe.longest


def test_lock_waiter_names_the_holder_and_refuses_after_the_bound(repo, monkeypatch, capsys):
    import fcntl
    import time
    root, primary, tree = repo
    state = root / 'cleanup'
    state.mkdir(parents=True)
    monkeypatch.setattr(c, 'LOCK_WAIT_S', 0.3)
    with (state / 'lock').open('a') as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        other.write('4242')
        other.flush()
        start = time.monotonic()
        rows = sweep(repo)
        elapsed = time.monotonic() - start
    assert tree.exists()                            # nothing deleted without the lock
    assert elapsed < 5
    assert any(r['reason'].startswith('cleanup refused:') and 'pid 4242' in r['reason'] for r in rows)
    assert 'held by pid 4242' in capsys.readouterr().err
    # Once the holder is gone the same cleanup proceeds.
    rows = sweep(repo)
    assert not tree.exists(), rows


def test_lock_holder_writes_its_pid_and_clears_it(tmp_path):
    with c.held(tmp_path):
        assert (tmp_path / 'lock').read_text() == str(os.getpid())
    assert (tmp_path / 'lock').read_text() == ''


def test_a_long_hold_is_recorded_and_a_short_one_is_not(tmp_path, monkeypatch):
    from types import SimpleNamespace

    # Lock bookkeeping alone can exceed the short-hold threshold under load.
    now = 0.0
    monkeypatch.setattr(c, 'time', SimpleNamespace(monotonic=lambda: now, time=time.time))
    monkeypatch.setattr(c, 'HOLD_REPORT_S', 0.05)
    with c.held(tmp_path):
        pass
    assert not (tmp_path / 'holds.jsonl').exists()
    with c.held(tmp_path):
        now += 0.1
    row = json.loads((tmp_path / 'holds.jsonl').read_text())
    assert row['pid'] == os.getpid() and row['seconds'] >= 0.1 and row['command']


def _counting(calls):
    def run(*args):
        if 'fetch' in args:
            calls.append(Path(args[1]))
        return c.git(*args)
    return run


def test_one_fetch_per_repository_inside_a_reap_pass(repo):
    """~900 job trees over a handful of repositories each fetched,
    and twice per tend pass. Inside the pass scope a repository fetches once,
    whichever walk asks first; outside it every call still fetches."""
    root, primary, tree = repo
    other = tree.with_name('worker-2')
    git('-C', primary, 'worktree', 'add', '-b', 'worker-2', other)
    calls = []
    run = _counting(calls)
    with c.one_fetch_per_repository():
        assert c.fetch_repository(tree, run).returncode == 0
        assert c.fetch_repository(other, run).returncode == 0
        assert c.tree_refusal(other, run) == ''   # the cleanup walk reuses it
        assert c.tree_refusal(tree, run) == ''
    assert calls == [tree]
    calls.clear()
    c.fetch_repository(tree, run)
    c.fetch_repository(other, run)
    assert calls == [tree, other]


def test_a_second_repository_still_fetches_inside_the_scope(repo, tmp_path):
    root, primary, tree = repo
    remote2 = tmp_path / 'remote2.git'
    git('init', '--bare', remote2)
    second = tmp_path / 'second'
    git('clone', remote2, second)
    calls = []
    run = _counting(calls)
    with c.one_fetch_per_repository():
        c.fetch_repository(tree, run)
        c.fetch_repository(second, run)
        c.fetch_repository(tree, run)
    assert calls == [tree, second]


def test_a_failed_fetch_refuses_every_tree_of_that_repository_in_the_pass(repo):
    from types import SimpleNamespace
    root, primary, tree = repo
    other = tree.with_name('worker-2')
    git('-C', primary, 'worktree', 'add', '-b', 'worker-2', other)
    calls = []

    def offline(*args):
        if 'fetch' in args:
            calls.append(args)
            return SimpleNamespace(returncode=1, stdout='', stderr='offline')
        return c.git(*args)
    with c.one_fetch_per_repository():
        assert c.tree_refusal(tree, offline) == 'remote refresh failed'
        assert c.tree_refusal(other, offline) == 'remote refresh failed'
    assert len(calls) == 1


def test_the_pass_fetch_prunes_a_branch_deleted_upstream(repo, tmp_path):
    """A deleted upstream branch must not keep backing a tree's commits."""
    root, primary, tree = repo
    (tree / 'source').write_text('pushed then deleted\n')
    git('-C', tree, 'commit', '-am', 'work')
    git('-C', tree, 'push', 'origin', 'worker')
    elsewhere = tmp_path / 'elsewhere'
    git('clone', primary / '..' / 'remote.git', elsewhere)
    git('-C', elsewhere, 'push', 'origin', '--delete', 'worker')
    assert git('-C', tree, 'branch', '-r', '--contains', 'HEAD')  # stale copy
    with c.one_fetch_per_repository():
        assert c.tree_refusal(tree) == 'HEAD not backed by a fetched remote'


@pytest.mark.parametrize('work, refused', [
    (None, False),
    ('untracked', True),
    ('dirty', True),
    ('untracked-beside-ignored', True),
])
def test_tree_status_refuses_work_without_listing_ignored_files(repo, work, refused):
    """Listing every ignored file (`--ignored`) cost ~2s per ended tree with a
    .venv, twice per removal, and never changed the answer: only tracked
    changes and untracked files refuse. The check must still say no to those."""
    root, primary, tree = repo
    (tree / 'build').mkdir()
    for i in range(50):
        (tree / 'build' / f'out-{i}').write_text('ignored\n')
    if work == 'untracked':
        (tree / 'new-work').write_text('valuable\n')
    elif work == 'dirty':
        (tree / 'source').write_text('valuable\n')
    elif work == 'untracked-beside-ignored':
        (tree / 'build' / 'nested').mkdir()
        (tree / 'notes').mkdir()
        (tree / 'notes' / 'keep').write_text('valuable\n')
    statuses = []

    def run(*args):
        if 'status' in args:
            statuses.append(args)
        return c.git(*args)
    reason = c.tree_refusal(tree, run)
    assert (reason == 'dirty or untracked work, or unreadable status') is refused
    if not refused:
        assert reason == ''
    assert statuses and all('--ignored' not in a for a in statuses)


def _receipt(tree, *names):
    from shantytown.kit_projection import RECEIPT, fingerprint
    path = tree / RECEIPT
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(dict(version=1, files={
        name: fingerprint(tree, name) for name in names})))


def test_ignored_instruction_edits_still_hold_the_tree(repo):
    _, primary, tree = repo
    (primary / '.git/info/exclude').write_text('/AGENTS.md\n')
    (tree / 'AGENTS.md').write_text('private notes')
    sweep(repo)
    assert (tree / 'AGENTS.md').read_text() == 'private notes'


def test_empty_projection_receipt_alone_does_not_hold_a_clean_tree(repo):
    _receipt(repo[2])
    sweep(repo)
    assert not repo[2].exists()


def test_changed_remote_tip_cannot_reuse_a_cached_fetch(repo):
    _, primary, tree = repo
    (tree / 'source').write_text('published work')
    git('-C', tree, 'commit', '-am', 'topic')
    git('-C', tree, 'push', 'origin', 'worker')
    with c.one_fetch_per_repository():
        assert c.tree_refusal(tree) == ''
        git('-C', primary.parent / 'remote.git', 'update-ref', 'refs/heads/worker',
            git('-C', primary, 'rev-parse', 'HEAD'))
        assert c.tree_refusal(tree) == 'HEAD not backed by a fetched remote'


def test_unverified_instructions_survive_archive_with_other_output(repo):
    _, _, tree = repo
    (tree / 'CLAUDE.md').write_text('notes')
    (tree / 'other').write_text('other')
    sweep(repo)
    assert (tree / 'CLAUDE.md').read_text() == 'notes'


def _project_kit(primary, tree, skills_src, *, instructions=True):
    """What provisioning leaves in a job tree: skill links outside the tree,
    the tooling receipt naming them (both excluded, as deployments do), and
    untracked instruction files holding only the tooling block."""
    from shantytown.tooling import BEGIN, END
    exclude = Path(git('-C', primary, 'rev-parse', '--path-format=absolute',
                       '--git-common-dir')) / 'info' / 'exclude'
    exclude.parent.mkdir(exist_ok=True)
    exclude.write_text('/.agents/\n/.claude/skills/\n/.shantytown-tooling.json\n')
    skills = {}
    for name in ('bobbin', 'quipu'):
        src = skills_src / name
        src.mkdir(parents=True)
        (src / 'SKILL.md').write_text('skill\n')
        skills[name] = str(src)
        for harness in ('.claude', '.agents'):
            (tree / harness / 'skills').mkdir(parents=True, exist_ok=True)
            (tree / harness / 'skills' / name).symlink_to(src, target_is_directory=True)
    (tree / '.shantytown-tooling.json').write_text(json.dumps({'skills': skills}) + '\n')
    if instructions:
        block = f'{BEGIN}\n## Crew tooling\n{END}\n'
        (tree / 'AGENTS.md').write_text(block)
        (tree / 'CLAUDE.md').write_text(block)
        _receipt(tree, 'AGENTS.md', 'CLAUDE.md')


def test_ended_clean_tree_with_projected_kit_links_is_reaped(repo):
    """Every ended job tree carries st's projected skill links; refusing them
    as nested links kept every clean tree and freed nothing."""
    root, primary, tree = repo
    skills_src = tree.parent / 'skills-src'
    _project_kit(primary, tree, skills_src)
    assert c.tree_refusal(tree) == ''

    rows = sweep(repo)

    assert not tree.exists(), rows
    row = next(r for r in rows if r['path'] == str(tree))
    assert row['reason'] == 'clean remote-backed worktree' and row['bytes'] > 0
    # Links are removed, never followed: the shared sources survive.
    assert (skills_src / 'bobbin' / 'SKILL.md').read_text() == 'skill\n'
    assert (skills_src / 'quipu' / 'SKILL.md').read_text() == 'skill\n'


@pytest.mark.parametrize('case', ['foreign-link', 'retargeted-kit-link', 'no-receipt'])
def test_links_the_receipt_does_not_prove_still_refuse(repo, case):
    root, primary, tree = repo
    skills_src = tree.parent / 'skills-src'
    _project_kit(primary, tree, skills_src)
    outside = tree.parent / 'outside'
    outside.mkdir()
    (outside / 'valuable').write_text('do not follow or delete')
    if case == 'foreign-link':
        # Beside the proven kit links, inside the kit's own directory.
        (tree / '.agents' / 'lib64').symlink_to(outside, target_is_directory=True)
    elif case == 'retargeted-kit-link':
        link = tree / '.claude' / 'skills' / 'quipu'
        link.unlink()
        link.symlink_to(outside, target_is_directory=True)
    else:
        (tree / '.shantytown-tooling.json').unlink()

    links = c.projected_skill_links(tree)
    with pytest.raises(ValueError, match='nested link or filesystem'):
        c.allocated(tree, links)
    rows = sweep(repo)

    assert tree.is_dir()
    assert (outside / 'valuable').read_text() == 'do not follow or delete'
    row = next(r for r in rows if r['path'] == str(tree))
    assert row['bytes'] == 0
    assert row['reason'] == 'allocation refused: ValueError: nested link or filesystem'


def test_allocated_counts_proven_links_without_following_them(repo):
    _, primary, tree = repo
    skills_src = tree.parent / 'skills-src'
    _project_kit(primary, tree, skills_src, instructions=False)
    (skills_src / 'bobbin' / 'large').write_bytes(b'x' * (1 << 20))
    links = c.projected_skill_links(tree)
    assert links == {tree / h / 'skills' / n for h in ('.claude', '.agents')
                     for n in ('bobbin', 'quipu')}
    with pytest.raises(ValueError, match='nested link or filesystem'):
        c.allocated(tree)
    assert c.allocated(tree, links) < (1 << 20)


@pytest.mark.parametrize('content, refused', [
    ('block', False),
    ('block-plus-work', True),
    ('other', True),
])
def test_untracked_instruction_files_are_kit_only_as_the_bare_tooling_block(repo, content, refused):
    from shantytown.tooling import BEGIN, END
    _, _, tree = repo
    block = f'{BEGIN}\n## Crew tooling\n{END}\n'
    text = {'block': block, 'block-plus-work': 'notes\n' + block, 'other': 'notes\n'}[content]
    (tree / 'CLAUDE.md').write_text(block)
    (tree / 'AGENTS.md').write_text(block)
    _receipt(tree, 'AGENTS.md', 'CLAUDE.md')
    (tree / 'CLAUDE.md').write_text(text)
    reason = c.tree_refusal(tree)
    assert (reason == 'dirty or untracked work, or unreadable status') is refused
    if not refused:
        assert reason == ''


def _series(body, job):
    return [line for line in body.splitlines() if f'job="{job}"' in line]


def _held(repo, monkeypatch, at=1000, **kw):
    """A dirty tree a deletion path refused at `at`."""
    from shantytown import workspace_preservation as preservation
    root, primary, tree = repo
    monkeypatch.setattr(preservation.time, 'time', lambda: at)
    (tree / 'source').write_text('unpublished\n')
    assert preservation.guard(root, 'worker', tree, run=c.git, **kw)
    return preservation


def test_export_retires_a_held_tree_whose_path_is_gone(repo, monkeypatch):
    # 2026-12-17: 1,810 of 2,102 exported rows named paths already removed.
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    import shutil
    shutil.rmtree(tree)
    assert preservation.sweep(root)
    assert not _series(c.metrics(root), 'worker')
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert row['retired'] == 'path gone'


def test_export_retires_a_held_tree_proven_clean(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    git('-C', tree, 'checkout', '--', 'source')
    assert preservation.sweep(root)
    assert not _series(c.metrics(root), 'worker')
    assert tree.exists()  # retiring a series never deletes the tree


def test_export_rechecks_held_work_so_it_never_ages_into_unknown(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    assert preservation.sweep(root)
    series = _series(c.metrics(root), 'worker')
    assert any(s.startswith('st_eph_workspace_unpushed_work{') and s.endswith(' 1') for s in series)
    assert any(s.startswith('st_eph_workspace_checked_timestamp_seconds{') and float(s.split()[-1]) > 1000
               for s in series)


def test_export_keeps_unpushed_commits_and_names_them(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch, attempt_rescue=False)
    git('-C', tree, 'commit', '-qam', 'local only')
    monkeypatch.setattr(preservation.time, 'time', lambda: 5000)
    assert preservation.refresh(root) == dict(gone=0, clean=0, work=1, unknown=0,
                                              pruned=0, superseded=0)
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert row['reason'] == 'unpushed' and row['checked'] == 5000


def test_unreadable_git_state_is_unknown_not_retired(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    broken = lambda *a: subprocess.CompletedProcess(a, 128, '', 'fatal')
    preservation.refresh(root, run=broken, now=5000)
    assert 'st_eph_workspace_state_unknown{' in preservation.metrics(root)
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert row['unknown'] and 'deleted' not in row


def test_a_returning_path_is_observed_again_and_tombstones_expire(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    away = tree.with_name('away')
    tree.rename(away)
    preservation.refresh(root, now=5000)
    assert not _series(preservation.metrics(root), 'worker')
    away.rename(tree)  # storage back: its work is still there
    preservation.refresh(root, now=6000)
    assert _series(preservation.metrics(root), 'worker')
    git('-C', tree, 'checkout', '--', 'source')
    preservation.refresh(root, now=7000)
    preservation.refresh(root, now=7000 + preservation.TOMBSTONE_TTL_S)
    assert json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'] == {}


def test_an_exhausted_budget_leaves_rows_to_age(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    preservation.refresh(root, now=5000, budget_s=0)
    assert ' 1000' in preservation.metrics(root)


def test_a_guard_during_refresh_keeps_the_newer_observation(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    raced = []

    def racing(*args):
        if not raced:
            monkeypatch.setattr(preservation.time, 'time', lambda: 3000)
            raced.append(preservation.guard(root, 'worker', tree, run=c.git))
        return c.git(*args)
    git('-C', tree, 'checkout', '--', 'source')
    (tree / 'source').write_text('newer work\n')
    preservation.refresh(root, run=racing, now=5000)
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert row['checked'] == 3000 and 'deleted' not in row


def test_one_series_per_path_across_owners(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    monkeypatch.setattr(preservation.time, 'time', lambda: 2000)
    assert preservation.guard(root, 'reaper', tree, run=c.git)
    preservation.refresh(root, now=2000)
    body = preservation.metrics(root)
    assert not _series(body, 'worker') and _series(body, 'reaper')


def test_a_hung_git_read_cannot_run_past_the_refresh_budget(repo, monkeypatch):
    # Each git call had its own 30 s timeout, so one hung row on stale storage
    # ran up to five of them past the budget, on the governor's publish step.
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    timeouts = []

    def hung(argv, **kw):
        timeouts.append(kw['timeout'])
        raise subprocess.TimeoutExpired(argv, kw['timeout'])
    monkeypatch.setattr(preservation.subprocess, 'run', hung)
    ticks = iter([0, 0, 4, 9])
    preservation.refresh(root, now=5000, budget_s=10, clock=lambda: next(ticks, 99))
    assert timeouts == [6]
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert row['unknown'] and 'deleted' not in row


def test_a_spent_budget_refuses_the_next_git_call():
    from shantytown import workspace_preservation as preservation
    with pytest.raises(subprocess.TimeoutExpired):
        preservation._bounded_git(lambda: 0)('status')


def _index_lock(tree):
    lock = subprocess.run(['git', '-C', str(tree), 'rev-parse', '--git-path', 'index.lock'],
                          check=True, capture_output=True, text=True).stdout.strip()
    return Path(tree) / lock


def _stall_status(tree):
    """`git status` blocks opening this FIFO while it lists untracked files,
    which is where an ordinary status already holds the optional index.lock."""
    (tree / 'stall').mkdir()
    os.mkfifo(tree / 'stall/.gitignore')


def test_a_refresh_killed_mid_status_leaves_no_index_lock(repo, monkeypatch):
    # 2026-12-23: 69 zero-byte index.lock files, all in trees this refresh reads.
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    git('-C', tree, 'commit', '-am', 'work')
    _stall_status(tree)
    lock = _index_lock(tree)

    # Control: the fixture must stall a status that holds the lock.
    plain = subprocess.Popen(['git', '-C', str(tree), 'status', '--porcelain', '--untracked-files=all'],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        waited = time.monotonic() + 60
        while not lock.exists() and plain.poll() is None and time.monotonic() < waited:
            time.sleep(0.01)
    finally:
        plain.kill()
        plain.wait()
    assert lock.stat().st_size == 0
    lock.unlink()

    preservation.refresh(root, now=5000, budget_s=1)
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert row['unknown'] and 'timed out' in row['reason']
    assert not lock.exists()
    git('-C', tree, 'add', 'source')


def test_refresh_reads_match_plain_git_and_respect_a_writer_lock(repo):
    from shantytown import workspace_preservation as preservation
    root, primary, tree = repo
    (tree / 'staged').write_text('staged\n')
    git('-C', tree, 'add', 'staged')
    (tree / 'new file').write_text('untracked\n')
    source = tree / 'source'
    os.utime(source, (1, 1))  # same content, stale stat data
    run = preservation._bounded_git(lambda: 30)
    index = _index_lock(tree).with_name('index')
    before = index.read_bytes()
    lock = _index_lock(tree)
    lock.write_text('writer')
    reads = (('status', '--porcelain', '-z', '--untracked-files=all'),
             ('rev-list', 'HEAD', '--not', '--remotes'),
             ('stash', 'list', '--format=%H%x00%gs'))
    seen = [run('-C', tree, *args) for args in reads]
    assert lock.read_text() == 'writer'
    assert index.read_bytes() == before
    # A write through the same helper still needs the mandatory lock.
    source.write_text('changed\n')
    assert run('-C', tree, 'add', 'source').returncode
    lock.unlink()
    assert not run('-C', tree, 'add', 'source').returncode
    git('-C', tree, 'reset', '-q', '--', 'source')
    source.write_text('work\n')
    for args, result in zip(reads, seen):
        plain = subprocess.run(['git', '-C', str(tree), *args], capture_output=True, text=True)
        assert (result.returncode, result.stdout) == (plain.returncode, plain.stdout)
    assert 'A  staged' in seen[0].stdout and '?? new file' in seen[0].stdout
    assert 'source' not in seen[0].stdout


def test_a_clean_tombstone_that_holds_work_again_is_exported(repo, monkeypatch):
    root, primary, tree = repo
    preservation = _held(repo, monkeypatch)
    git('-C', tree, 'checkout', '--', 'source')
    preservation.refresh(root, now=5000)
    assert not _series(preservation.metrics(root), 'worker')
    preservation.refresh(root, now=6000)  # still clean: the tombstone keeps its age
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert row['deleted'] == 5000 and row['retired'] == 'proven clean'
    (tree / 'source').write_text('dirty again\n')
    preservation.refresh(root, now=7000)
    assert _series(preservation.metrics(root), 'worker')
    row, = json.loads((root / 'cleanup/preservation.json').read_text())['workspaces'].values()
    assert 'deleted' not in row and row['reason'] == 'dirty'


@pytest.mark.parametrize('both_legacy', [False, True])
def test_refresh_preserves_legacy_ownership_order(repo, monkeypatch, both_legacy):
    root, _, tree = repo
    preservation = _held(repo, monkeypatch)
    monkeypatch.setattr(preservation.time, 'time', lambda: 1900)
    assert preservation.guard(root, 'reaper', tree, run=c.git)
    path = root / 'cleanup/preservation.json'
    data = json.loads(path.read_text())
    for row in data['workspaces'].values():
        if both_legacy or row['checked'] == 1000:
            del row['guarded']
    path.write_text(json.dumps(data))

    preservation.refresh(root, now=2500 if both_legacy else 2000)
    body = preservation.metrics(root)
    assert _series(body, 'reaper') and not _series(body, 'worker')
    rows = json.loads(path.read_text())['workspaces'].values()
    assert sorted(row['guarded'] for row in rows) == [1000, 1900]


def test_publish_keeps_stale_evidence_without_waiting_for_refresh(repo, monkeypatch):
    import fcntl
    from shantytown import governor_metrics as gm

    root, _, tree = repo
    preservation = _held(repo, monkeypatch)
    monkeypatch.setattr(preservation.time, 'time', lambda: 5000)
    pushed = {}
    monkeypatch.setattr(gm, '_push', lambda url, job, instance, body, **kw:
                        pushed.update({job: body}))
    def unexpected_probe(path):
        pytest.fail("publish probed a workspace while preservation was locked")

    monkeypatch.setattr(preservation, '_gone', unexpected_probe)
    with (root / 'cleanup/preservation.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        flock = fcntl.flock

        def check_lock(file, operation):
            # Host load can delay unrelated metrics. Check the contended
            # operation directly so a blocking acquisition cannot hang CI.
            fd = file if isinstance(file, int) else file.fileno()
            if os.path.sameopenfile(fd, lock.fileno()) and operation != fcntl.LOCK_UN:
                if not operation & fcntl.LOCK_NB:
                    pytest.fail("blocking preservation lock acquisition")
            return flock(file, operation)

        monkeypatch.setattr(fcntl, 'flock', check_lock)
        gm.publish(root, [dict(lane='base', readings={}, live=1, blocked=0)],
                   url='http://gw.invalid', instance='host-a', now=5000)
        assert preservation.refresh(root) == {}
    series = _series(pushed[gm.JOB], 'worker')
    assert any('unpushed_work{' in line and line.endswith(' 1') for line in series)
    assert any('checked_timestamp_seconds{' in line and line.endswith(' 1000') for line in series)


def test_sweep_bounds_a_stalled_path_probe(repo, monkeypatch):
    import sys
    root, _, _ = repo
    preservation = _held(repo, monkeypatch)

    # Start the sweep clock only once the probe stalls. Interpreter startup
    # can otherwise consume the entire refresh allowance before the first probe.
    code = """
import sys, time
from pathlib import Path
from shantytown import workspace_preservation as p
root = Path(sys.argv[1])
def stall(path):
    (root / 'probing').touch()
    time.sleep(10)
p._gone = stall
p._sweep_worker(root, time.monotonic() + 60)
"""
    worker = subprocess.Popen([sys.executable, '-c', code, str(root)])
    try:
        ready_by = time.monotonic() + 60
        while not (root / 'probing').exists():
            assert worker.poll() is None
            assert time.monotonic() < ready_by, 'worker never entered the probe'
            time.sleep(0.01)

        monkeypatch.setattr(subprocess, 'Popen', lambda argv, **kwargs: worker)
        started = time.monotonic()
        assert not preservation.sweep(root, budget_s=1.5)
        assert worker.wait(timeout=1) < 0
        assert 1.4 <= time.monotonic() - started < 3
        assert ' 1000' in c.metrics(root)
    finally:
        worker.kill()
        worker.wait()


def test_refresh_skips_busy_write_lock(repo, monkeypatch):
    import fcntl
    root, _, _ = repo
    preservation = _held(repo, monkeypatch)
    flock = fcntl.flock
    attempts = []

    def busy_second_lock(fd, flags):
        assert flags & fcntl.LOCK_NB
        attempts.append(flags)
        if len(attempts) == 2:
            raise BlockingIOError
        flock(fd, flags)

    monkeypatch.setattr(fcntl, 'flock', busy_second_lock)
    assert preservation.refresh(root, now=5000) == {}
    assert len(attempts) == 2
    assert ' 1000' in c.metrics(root)


def test_publish_only_uses_recent_persisted_worktree_counts(tmp_path, monkeypatch):
    from shantytown import ephemeral, workspace_preservation
    assert workspace_preservation.sweep(tmp_path)
    monkeypatch.setattr(ephemeral, 'worktree_metrics', lambda root: pytest.fail('live probe'))
    assert 'st_eph_worktrees{state="held"} 0' in c.metrics(tmp_path)
    later = time.time() + 901
    monkeypatch.setattr(time, 'time', lambda: later)
    assert 'worktree counts UNKNOWN' in c.metrics(tmp_path)


def test_default_preview_keeps_clean_tree_and_has_no_side_effects(repo):
    root, primary, tree = repo
    output = tree / 'build'
    output.mkdir()
    (output / 'blob').write_bytes(b'x' * 19001)
    before = c.allocated(tree)
    commands = []

    def read_only(*args):
        commands.append(args)
        assert not {'fetch', 'push', 'remove', 'prune'} & set(map(str, args))
        return c.git(*args)

    rows = c.cleanup(root, 'worker', [tree], trigger='preview', run=read_only,
                     busy=lambda p: False, log=lambda s: None)
    assert tree.is_dir() and (output / 'blob').read_bytes() == b'x' * 19001
    assert not root.exists()
    assert sum(row.get('planned_bytes', 0) for row in rows) == before
    assert all(row['bytes'] == 0 for row in rows)
    assert any(row['reason'].startswith('would remove') for row in rows)
    assert commands
    assert git('-C', primary, 'worktree', 'list')


@pytest.mark.parametrize('case', ['dirty', 'unpushed', 'stash', 'busy'])
def test_preview_preserves_work_without_rescue_or_receipt_changes(repo, case):
    root, _, tree = repo
    if case in ('dirty', 'unpushed', 'stash'):
        (tree / 'source').write_text('valuable\n')
    if case == 'unpushed':
        git('-C', tree, 'commit', '-am', 'local-only')
    if case == 'stash':
        git('-C', tree, 'stash', 'push')
    state = root / 'cleanup'
    state.mkdir(parents=True)
    for name in ('events.jsonl', 'bytes.json', 'preservation.json', 'preservation-alerts.jsonl'):
        (state / name).write_text('retained receipt\n')
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.iterdir()}

    def read_only(*args):
        assert not {'fetch', 'push', 'remove', 'prune'} & set(map(str, args))
        return c.git(*args)

    rows = c.cleanup(root, 'worker', [tree], trigger='preview', run=read_only,
                     busy=lambda p: case == 'busy', log=lambda s: None)
    assert tree.is_dir()
    assert not any(row.get('planned_bytes') for row in rows)
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in state.iterdir()} == before
    assert any(case in row['reason'] or (case == 'busy' and 'in use' in row['reason']) for row in rows)


@pytest.mark.parametrize('alias', [False, True])
def test_apply_retains_cleanup_receipts_inside_derived_output(repo, alias):
    _, _, tree = repo
    root = tree / 'build/state'
    (root / 'cleanup').mkdir(parents=True)
    receipt = root / 'cleanup/events.jsonl'
    receipt.write_text('retained receipt\n')
    log = root / 'logs/build/session.log'
    log.parent.mkdir(parents=True)
    log.write_text('retained log\n')
    if alias:
        link = tree.parent / 'state-alias'
        link.symlink_to(root, target_is_directory=True)
        root = link
    rows = c.cleanup(root, 'worker', [tree], trigger='cycle', dry_run=False,
                     busy=lambda p: False, log=lambda s: None)
    assert receipt.read_text().startswith('retained receipt\n')
    assert log.read_text() == 'retained log\n'
    assert tree.is_dir()
    assert not any(row['bytes'] for row in rows)
    assert any(row['reason'] == 'cleanup receipts or logs retained' for row in rows)


def test_preview_command_lists_without_creating_state(repo, monkeypatch, capsys):
    root, _, tree = repo
    monkeypatch.setattr(c, 'in_use', lambda p: False)
    assert c.main(['--root', str(root), '--owner', 'worker', '--tree', str(tree)]) == 0
    assert 'would remove clean remote-backed worktree' in capsys.readouterr().out
    assert tree.is_dir() and not root.exists()


def test_apply_retains_derived_directory_inside_log_storage(repo):
    root, _, tree = repo
    (tree / 'build').mkdir()
    (tree / 'build/session.log').write_text('retained log')
    root.mkdir()
    (root / 'logs').symlink_to(tree / 'build', target_is_directory=True)
    rows = c.cleanup(root, 'worker', [tree], trigger='cycle', dry_run=False,
                     busy=lambda p: False, log=lambda s: None)
    assert (tree / 'build/session.log').read_text() == 'retained log'
    assert any(row['reason'] == 'cleanup receipts or logs retained' for row in rows)


@pytest.mark.parametrize('name', ['logs', 'log'])
@pytest.mark.parametrize('dry_run', [True, False])
def test_symlink_loop_at_log_storage_refuses_instead_of_raising(repo, name, dry_run):
    # On 3.11/3.12 resolving a looping link raised RuntimeError out of
    # cleanup(); 3.13+ returned it unresolved. Both must refuse, reap nothing.
    root, _, tree = repo
    (tree / 'build').mkdir()
    (tree / 'build/output').write_bytes(b'x' * 8192)
    root.mkdir()
    (root / name).symlink_to(name)
    rows = c.cleanup(root, 'worker', [tree], trigger='cycle', dry_run=dry_run,
                     busy=lambda p: False, log=lambda s: None)
    assert tree.is_dir() and (tree / 'build/output').read_bytes() == b'x' * 8192
    assert not any(row['bytes'] or row.get('planned_bytes') for row in rows)
    assert len(rows) == 1
    assert rows[0]['reason'].startswith(f'cleanup refused: {name} path unresolvable: ')
    assert 'loop' in rows[0]['reason'].lower()


def validation(tree, name='validation-abc'):
    copy = tree / '.work' / name
    copy.mkdir(parents=True)
    git('clone', '--quiet', '--shared', tree, copy / 'source')
    (copy / 'source/target').mkdir()
    (copy / 'source/target/blob').write_bytes(b'x' * 65536)
    (copy / 'candidate-receipts').mkdir()
    return copy


@pytest.fixture
def validated(repo):
    root, primary, tree = repo
    exclude = Path(git('-C', tree, 'rev-parse', '--path-format=absolute', '--git-path', 'info/exclude'))
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text('.work/\n')
    return repo


def reap(repo, trigger='ephemeral', **kw):
    root, primary, tree = repo
    kw = dict(dry_run=False, busy=lambda p: False) | kw
    return c.cleanup(root, 'worker', [tree], primary=[primary], trigger=trigger, log=lambda s: None, **kw)


def test_tree_kept_for_open_work_loses_its_validation_copy(validated):
    _, _, tree = validated
    copy = validation(tree)
    (tree / 'source').write_text('uncommitted\n')
    (tree / '.work/notes.md').write_text('evidence\n')
    rows = reap(validated)
    assert not copy.exists(), rows
    assert (tree / 'source').read_text() == 'uncommitted\n' and (tree / '.work/notes.md').exists()
    assert any(r['path'] == str(copy) and r['bytes'] >= 65536 for r in rows)


def test_validation_copy_swapped_during_listing_survives(validated, monkeypatch):
    _, _, tree = validated
    copy = validation(tree)
    (tree / 'source').write_text('uncommitted\n')
    note = copy / 'notes.md'
    iterdir = Path.iterdir

    def swap_after_listing(path):
        yield from iterdir(path)
        if path == copy and not note.exists():
            copy.rename(copy.with_name('original'))
            copy.mkdir()
            note.write_text('keep')

    monkeypatch.setattr(Path, 'iterdir', swap_after_listing)
    rows = reap(validated)
    assert note.read_text() == 'keep'
    assert any(r['path'] == str(copy) and r['reason'] == 'directory changed' for r in rows), rows


def test_failed_job_loses_the_copy_inside_its_diagnosis_window(validated):
    _, _, tree = validated
    copy = validation(tree)
    reap(validated, retain_until=time.time() + 3600)
    assert tree.exists() and not copy.exists()


def test_validation_copy_stays_when_live_in_use_or_not_ours(validated):
    _, _, tree = validated
    window = dict(retain_until=time.time() + 3600)
    copy = validation(tree)
    reap(validated, trigger='cycle', **window)               # a cycled agent resumes in place
    reap(validated, busy=lambda p: True, **window)
    reap(validated, busy=lambda p: None, **window)
    reap(validated, dry_run=True, **window)
    assert copy.exists()
    (copy / 'my-notes').write_text('not from st\n')
    outside = tree.parent / 'outside'
    outside.mkdir()
    (tree / '.work/validation-link').symlink_to(outside)
    reap(validated, **window)
    assert copy.exists() and outside.exists()


def cache_job(tree, harness='claude'):
    from shantytown import ephemeral
    rec = dict(name='worker', workspace=str(tree), harness=harness, job='task')
    ephemeral.record_job_uv_cache(tree.parent / 'state', rec, unattended=False)
    return rec


def uv_cache(tree):
    cache = tree / '.work/job-env/uv-cache'
    (cache / 'archive-v0/env').mkdir(parents=True)
    (cache / 'archive-v0/env/blob').write_bytes(b'x' * 65536)
    (cache / 'CACHEDIR.TAG').write_bytes(c.CACHEDIR_SIGNATURE)
    wheel = cache / 'wheels-v5/pypi/sample/1.0-py3-none-any'
    wheel.parent.mkdir(parents=True)
    wheel.symlink_to('../../../archive-v0/env', target_is_directory=True)
    assert wheel.is_dir()
    return cache


@pytest.mark.parametrize('held', ['work', 'diagnosis'])
def test_a_kept_tree_loses_the_job_uv_cache(validated, held):
    # A new job gets a new worktree, so no later job reads this cache.
    _, _, tree = validated
    rec = cache_job(tree)
    cache = uv_cache(tree)
    window = {}
    if held == 'work':
        (tree / 'source').write_text('uncommitted\n')
    else:
        window = dict(retain_until=time.time() + 3600)
    rows = reap(validated, rec=rec, **window)
    assert tree.exists() and not cache.exists(), rows
    if held == 'work':
        assert (tree / 'source').read_text() == 'uncommitted\n'
    assert any(r['path'] == str(cache) and r['reason'] == 'job tool cache' for r in rows)


def test_a_clean_tree_goes_with_its_job_uv_cache(validated):
    _, _, tree = validated
    rec = cache_job(tree, 'codex')
    uv_cache(tree)
    reap(validated, rec=rec)
    assert not tree.exists()


def test_job_uv_cache_stays_for_a_cycle_in_use_or_through_a_link(validated):
    _, _, tree = validated
    window = dict(retain_until=time.time() + 3600)
    rec = cache_job(tree)
    cache = uv_cache(tree)
    reap(validated, rec=rec, trigger='cycle', **window)
    reap(validated, rec=rec, busy=lambda p: True, **window)
    assert cache.exists()
    outside = tree.parent / 'outside-cache'
    outside.mkdir()
    (outside / 'kept').write_text('not the job\'s\n')
    import shutil
    shutil.rmtree(cache)
    cache.symlink_to(outside)
    reap(validated, rec=rec, **window)
    assert (outside / 'kept').exists()


@pytest.mark.parametrize('case', [
    'tracked', 'override', 'tracked-override', 'unknown', 'unmarked', 'no-job', 'existing',
])
def test_held_tree_preserves_unproven_uv_cache(validated, case):
    root, _, tree = validated
    cache = tree / '.work/job-env/uv-cache'
    if case in ('override', 'tracked-override'):
        root.mkdir(exist_ok=True)
        (root / 'shantytown.toml').write_text('[env]\nUV_CACHE_DIR = "/operator/uv"\n')
    if case == 'existing':
        cache.mkdir(parents=True)
    rec = cache_job(tree)
    cache.mkdir(parents=True, exist_ok=True)
    note = cache / 'notes'
    note.write_text('original')
    if case != 'unmarked':
        (cache / 'CACHEDIR.TAG').write_bytes(c.CACHEDIR_SIGNATURE)
    if case in ('tracked', 'tracked-override'):
        git('-C', tree, 'add', '-f', note)
    note.write_text('edited')
    (tree / 'source').write_text('uncommitted')

    def run(*args):
        if case == 'unknown' and args[-2:] == ('--', '.work/job-env/uv-cache'):
            return subprocess.CompletedProcess(args, 1, '', 'unreadable')
        return c.git(*args)

    reap(validated, rec=None if case == 'no-job' else rec, run=run)
    assert note.read_text() == 'edited'


def test_uv_cache_links_are_unlinked_without_following_targets(validated):
    _, _, tree = validated
    rec = cache_job(tree)
    cache = uv_cache(tree)
    outside = tree.parent / 'outside'
    outside.mkdir()
    (outside / 'kept').write_text('untouched')
    (cache / 'external').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='nested link'):
        c.allocated(tree)
    reap(validated, rec=rec, retain_until=time.time() + 3600)
    assert tree.exists() and not cache.exists()
    assert (outside / 'kept').read_text() == 'untouched'


@pytest.mark.parametrize('component', ['.work', '.work/job-env'])
def test_held_uv_cache_refuses_linked_ancestor(validated, component):
    _, _, tree = validated
    rec = cache_job(tree)
    cache = uv_cache(tree)
    ancestor = tree / component
    outside = tree.parent / 'outside'
    ancestor.rename(outside)
    ancestor.symlink_to(outside, target_is_directory=True)
    reap(validated, rec=rec, retain_until=time.time() + 3600)
    assert (outside / cache.relative_to(ancestor) / 'archive-v0/env/blob').is_file()


@pytest.mark.parametrize('case', [
    'held-swap', 'clean-swap', 'build-swap', 'staged', 'untagged', 'unknown', 'inventory-swap',
])
def test_cleanup_preserves_changed_candidate(validated, case):
    _, _, tree = validated
    rec = cache_job(tree)
    if case in ('held-swap', 'build-swap'):
        (tree / 'source').write_text('uncommitted')
    if case == 'build-swap':
        path = tree / 'node_modules'
        path.mkdir()
    else:
        path = uv_cache(tree)
        # A nested link would independently block whole-tree removal.
        (path / 'wheels-v5/pypi/sample/1.0-py3-none-any').unlink()
    note = path / 'notes'

    def replace():
        path.rename(tree.parent / 'original')
        path.mkdir()
        if case != 'build-swap':
            (path / 'CACHEDIR.TAG').write_bytes(c.CACHEDIR_SIGNATURE)
        note.write_text('keep')

    def busy(p):
        if p == path and not note.exists():
            if case.endswith('-swap'):
                replace()
            else:
                note.write_text('keep')
                if case == 'staged':
                    git('-C', tree, 'add', '-f', note)
                elif case == 'untagged':
                    (path / 'CACHEDIR.TAG').unlink()
        return False

    def run(*args):
        if args[-2:] == ('--', '.work/job-env/uv-cache'):
            if case == 'unknown' and note.exists():
                return subprocess.CompletedProcess(args, 1, '', 'unreadable')
            if case == 'inventory-swap' and not note.exists():
                replace()
        return c.git(*args)

    rows = reap(validated, rec=rec, busy=busy, run=run)
    assert note.read_text() == 'keep'
    assert any(row['bytes'] == 0 and ('changed' in row['reason'] or 'inventory' in row['reason'])
               for row in rows), rows
