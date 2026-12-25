"""Ended homes must disappear only after verifiable session custody."""
import hashlib

import pytest

from shantytown import ephemeral as eph

LINUX_ONLY = pytest.mark.linux_only('/proc process inspection for Codex home custody')


def home(root):
    path = root / 'settings/codex/agent-eph-task-abcdef'
    (path / 'sessions/2026').mkdir(parents=True)
    (path / 'sessions/2026/run.jsonl').write_text('{"session":"retained"}\n')
    (path / 'auth.json').write_text('private')
    (path / 'config.toml').write_text('config')
    return path


def record():
    return dict(name='eph-task-abcdef', state=eph.DONE, harness='codex')


@LINUX_ONLY
@pytest.mark.parametrize('name', ['eph-task-abcdef', 'eph-task-raptor', 'eph-task-raptor-2'])
def test_terminal_retirement_removes_credentials_and_preserves_history(codex_process_namespace, tmp_path, name):
    original = home(tmp_path)
    path = original.with_name(f'agent-{name}')
    original.rename(path)
    rec = dict(record(), name=name)
    data = (path / 'sessions/2026/run.jsonl').read_bytes()
    assert eph.retire_settings(tmp_path, rec) == 'retired'
    assert not path.exists()
    archive = tmp_path / f'history/codex/{name}'
    assert (archive / 'sessions/2026/run.jsonl').read_bytes() == data
    assert not (archive / 'auth.json').exists()
    import json
    manifest = json.loads((archive / 'manifest.json').read_text())
    assert manifest['sessions']['sessions/2026/run.jsonl'] == hashlib.sha256(data).hexdigest()
    assert eph.retire_settings(tmp_path, rec) == 'none'


@pytest.mark.parametrize('state', [eph.LIVE, eph.ENDING, eph.LAUNCHING])
def test_unproven_termination_keeps_home(tmp_path, state):
    path = home(tmp_path)
    assert eph.retire_settings(tmp_path, dict(record(), state=state)).startswith('kept')
    assert (path / 'auth.json').exists()


@LINUX_ONLY
def test_card_and_dry_run_keep_home(codex_process_namespace, tmp_path):
    path = home(tmp_path)
    assert eph.retire_settings(tmp_path, record(), dry_run=True) == 'would retire'
    assert not (tmp_path / 'history').exists()
    card = tmp_path / 'crew/eph-task-abcdef.json'
    card.parent.mkdir()
    card.write_text('{}')
    assert eph.retire_settings(tmp_path, record()).startswith('kept')
    assert path.exists()


@pytest.mark.parametrize('fault', ['holder', 'unknown', 'late-holder', 'copy', 'conflict', 'link', 'mutate'])
def test_custody_failures_keep_credentials_and_source(tmp_path, monkeypatch, fault):
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    calls = []

    def observe():
        calls.append(1)
        if fault == 'unknown':
            raise retention.Refused('unknown')
        if fault == 'holder' or (fault == 'late-holder' and len(calls) == 3):
            return {str(path)}
        if fault == 'mutate' and len(calls) == 2:
            (path / 'sessions/2026/run.jsonl').write_text('late write')
        return set()

    if fault == 'copy':
        monkeypatch.setattr(retention.shutil, 'copyfileobj', lambda *a: (_ for _ in ()).throw(OSError()))
    if fault == 'conflict':
        target = tmp_path / 'history/codex/eph-task-abcdef/sessions/2026/run.jsonl'
        target.parent.mkdir(parents=True)
        target.write_text('older archive')
    if fault == 'link':
        (path / 'external').symlink_to(tmp_path)
    assert retention.retire(tmp_path, record()['name'], observe=observe).startswith('kept')
    assert (path / 'auth.json').read_text() == 'private'
    assert (path / 'sessions/2026/run.jsonl').exists()


@LINUX_ONLY
def test_open_session_is_a_live_holder(codex_process_namespace, tmp_path):
    path = home(tmp_path)
    with (path / 'sessions/2026/run.jsonl').open():
        assert eph.retire_settings(tmp_path, record()).startswith('kept')
    assert eph.retire_settings(tmp_path, record()) == 'retired'


def test_reaper_retries_and_metrics_measure_remaining_homes(tmp_path, monkeypatch):
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    eph.write(tmp_path, record())
    monkeypatch.setattr(retention, 'readers', lambda: {str(path)})
    args = dict(pane_alive=lambda _: True, end=lambda *a: None, now=0)
    assert any('kept' in line for line in eph.reap(tmp_path, **args))
    before = retention.metrics(tmp_path)
    assert 'unreaped_trees 1\n' in before
    assert f'unreaped_bytes {sum(p.stat().st_blocks * 512 for p in path.rglob("*") if p.is_file())}\n' in before
    monkeypatch.setattr(retention, 'readers', lambda: set())
    assert any('retired' in line for line in eph.reap(tmp_path, **args))
    assert 'unreaped_trees 0\n' in retention.metrics(tmp_path)
    assert not path.exists()
    path.parent.rmdir()
    path.parent.symlink_to(tmp_path)
    assert retention.metrics(tmp_path) == 'shantytown_ephemeral_codex_census_complete 0\n'


@LINUX_ONLY
def test_interrupted_detach_is_recovered_and_counted(codex_process_namespace, tmp_path):
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    detached = path.with_name('.retiring-' + path.name)
    path.rename(detached)
    assert 'unreaped_trees 1\n' in retention.metrics(tmp_path)
    assert eph.retire_settings(tmp_path, record()) == 'retired'
    assert not detached.exists() and not path.exists()


@LINUX_ONLY
def test_idle_process_environment_holds_home(codex_process_namespace, tmp_path):
    import os
    import subprocess
    import sys
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    child = subprocess.Popen([sys.executable, '-c', 'import sys; print("ready", flush=True); sys.stdin.read()'],
                             env=dict(os.environ, CODEX_HOME=str(path)),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert child.stdout.readline() == b'ready\n'
        (codex_process_namespace / str(child.pid)).symlink_to(f'/proc/{child.pid}')
        assert str(path) in retention.readers()
        assert eph.retire_settings(tmp_path, record()).startswith('kept')
    finally:
        child.communicate(timeout=5)
    assert eph.retire_settings(tmp_path, record()) == 'retired'


@pytest.mark.parametrize('missing_credentials', [False, True])
def test_provisioned_auth_link_is_counted_and_retired(tmp_path, monkeypatch, missing_credentials):
    from shantytown.harness import CodexHarness
    from shantytown import ephemeral_codex_retention as retention

    operator_home = tmp_path / 'operator-codex'
    operator_home.mkdir()
    credential = operator_home / 'auth.json'
    credential.write_text('operator secret')
    monkeypatch.setenv('CODEX_HOME', str(operator_home))
    path = home(tmp_path)
    CodexHarness().provision(str(path / 'config.toml'))
    assert (path / 'auth.json').is_symlink()
    assert (path / 'auth.json').readlink() == credential
    if missing_credentials:
        credential.unlink()
    data = (path / 'sessions/2026/run.jsonl').read_bytes()
    allocated = sum(p.lstat().st_blocks * 512 for p in path.rglob('*')
                    if p.is_file() and not p.is_symlink())
    assert retention.metrics(tmp_path) == (
        'shantytown_ephemeral_codex_census_complete 1\n'
        'shantytown_ephemeral_codex_unreaped_trees 1\n'
        f'shantytown_ephemeral_codex_unreaped_bytes {allocated}\n')
    assert retention.retire(tmp_path, record()['name'], observe=lambda: set()) == 'retired'
    assert not path.exists()
    archive = tmp_path / 'history/codex/eph-task-abcdef'
    assert (archive / 'sessions/2026/run.jsonl').read_bytes() == data
    import json
    manifest = json.loads((archive / 'manifest.json').read_text())
    assert manifest['sessions'] == {'sessions/2026/run.jsonl': hashlib.sha256(data).hexdigest()}
    assert not (archive / 'auth.json').exists()
    if missing_credentials:
        assert not credential.exists()
    else:
        assert credential.read_text() == 'operator secret'
    assert 'unreaped_trees 0\n' in retention.metrics(tmp_path)


def test_session_symlink_still_refuses_archive_and_removal(tmp_path):
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    outside = tmp_path / 'outside.jsonl'
    outside.write_text('external session')
    (path / 'sessions/linked.jsonl').symlink_to(outside)
    assert retention.retire(tmp_path, record()['name'], observe=lambda: set()).startswith('kept')
    assert 'unreaped_trees 1\n' in retention.metrics(tmp_path)
    assert not (tmp_path / 'history').exists()
    assert outside.read_text() == 'external session'
    assert path.exists()


ARG0_NAMES = ('apply_patch', 'applypatch', 'codex-linux-sandbox', 'codex-execve-wrapper')


def arg0_links(path, target):
    directory = path / 'tmp/arg0/codex-arg0fixture'
    directory.mkdir(parents=True)
    for name in ARG0_NAMES:
        (directory / name).symlink_to(target)
    return directory


def linux_arg0_links(path, target):
    leaf = path / 'tmp/arg0-linux/codex-arg0fixture/apply_patch'
    leaf.parent.mkdir(parents=True)
    for name in ('apply_patch', 'applypatch', 'codex-linux-sandbox'):
        (leaf.parent / name).symlink_to(target)
    (leaf.parent / '.lock').touch()
    return leaf


@pytest.mark.parametrize('fault', [
    'missing-link', 'missing-lock', 'foreign', 'directory', 'regular', 'nested',
    'nonempty-lock', 'linked-lock', 'extra', 'extra-link', 'live',
])
def test_linux_arg0_holds_keep_home(tmp_path, codex_process_namespace, fault):
    path = home(tmp_path)
    target = path.parent / 'worker/packages/standalone/releases/v/bin/codex'
    leaf = linux_arg0_links(path, target)
    job = record()
    lock = leaf.parent / '.lock'
    if fault == 'missing-link':
        leaf.unlink()
    elif fault == 'missing-lock':
        lock.unlink()
    elif fault == 'nonempty-lock':
        lock.write_bytes(b'x')
    elif fault == 'linked-lock':
        lock.unlink()
        lock.symlink_to(target)
    elif fault == 'extra':
        (leaf.parent / 'extra').touch()
    elif fault == 'extra-link':
        (leaf.parent / 'codex-execve-wrapper').symlink_to(target)
    elif fault == 'foreign':
        alias = leaf.parent / 'applypatch'
        alias.unlink()
        alias.symlink_to(tmp_path / 'foreign/bin/codex')
    elif fault == 'directory':
        leaf.unlink()
        leaf.mkdir()
    elif fault == 'regular':
        leaf.unlink()
        leaf.touch()
    elif fault == 'nested':
        extra = leaf.parent / 'nested'
        extra.mkdir()
        (extra / 'data').touch()
    else:
        job['state'] = eph.LIVE
    assert eph.retire_settings(tmp_path, job).startswith('kept')
    assert (path / 'auth.json').exists()
    assert not (tmp_path / 'history').exists()


def test_linux_arg0_open_lock_keeps_home(tmp_path):
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    target = path.parent / 'worker/packages/standalone/releases/v/bin/codex'
    lock = linux_arg0_links(path, target).parent / '.lock'
    result = retention.retire(tmp_path, record()['name'], observe=lambda: {str(lock)})
    assert 'live holder' in result
    assert lock.exists()
    assert not (tmp_path / 'history').exists()


@pytest.mark.parametrize('profile', ['worker', 'lead'])
@pytest.mark.parametrize('layout', ['arg0', 'arg0-linux'])
def test_sdk_arg0_links_retire_without_touching_target(tmp_path, profile, layout):
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    target = path.parent / f'{profile}/packages/standalone/releases/0.161.0-test/bin/codex'
    target.parent.mkdir(parents=True)
    target.write_text('shared SDK executable')
    before = target.stat()
    if layout == 'arg0-linux':
        linux_arg0_links(path, target)
    else:
        arg0_links(path, target)
    assert retention.retire(tmp_path, record()['name'], observe=lambda: set()) == 'retired'
    assert not path.exists()
    assert target.stat() == before
    assert target.read_text() == 'shared SDK executable'
    archive = tmp_path / 'history/codex/eph-task-abcdef'
    assert not (archive / 'tmp').exists()
    assert (archive / 'sessions/2026/run.jsonl').is_file()


@pytest.mark.parametrize('profile', ['worker', 'lead'])
@pytest.mark.parametrize('fault', ['unknown-name', 'outside-arg0', 'foreign-target', 'undeclared-profile',
                                 'relative', 'dot', 'parent', 'leaf', 'nested-release',
                                 'empty-release', 'empty-suffix', 'directory-link',
                                 'fifo', 'hardlink'])
def test_unapproved_arg0_links_keep_home(tmp_path, fault, profile):
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    target = path.parent / f'{profile}/packages/standalone/releases/0.161.0-test/bin/codex'
    directory = arg0_links(path, target)
    if fault == 'unknown-name':
        (directory / 'unknown').symlink_to(target)
    elif fault == 'outside-arg0':
        (path / 'tmp/apply_patch').symlink_to(target)
    elif fault == 'empty-suffix':
        directory.rename(directory.with_name('codex-arg0'))
    elif fault == 'directory-link':
        directory.rename(path / 'sdk-links')
        directory.symlink_to(path / 'sdk-links', target_is_directory=True)
    elif fault == 'fifo':
        import os
        os.mkfifo(directory / 'apply_patch-fifo')
    elif fault == 'hardlink':
        import os
        os.link(path / 'config.toml', directory / 'hardlinked-config')
    else:
        (directory / 'apply_patch').unlink()
        targets = {
            'foreign-target': str(tmp_path / 'foreign/codex'),
            'undeclared-profile': str(path.parent / 'unknown/packages/standalone/releases/v/bin/codex'),
            'relative': '../../worker/packages/standalone/releases/v/bin/codex',
            'dot': str(target.parent) + '/./codex',
            'parent': str(target.parent) + '/../bin/codex',
            'leaf': str(target.with_name('other')),
            'nested-release': str(target.parent.parent) + '/nested/bin/codex',
            'empty-release': str(path.parent / 'worker/packages/standalone/releases/bin/codex'),
        }
        (directory / 'apply_patch').symlink_to(targets[fault])
    assert retention.retire(tmp_path, record()['name'], observe=lambda: set()).startswith('kept')
    assert path.exists()
    assert not (tmp_path / 'history').exists()


@pytest.mark.parametrize('profile', ['worker', 'lead'])
def test_arg0_snapshot_never_inspects_even_missing_targets(tmp_path, monkeypatch, profile):
    from pathlib import Path
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    target = path.parent / f'{profile}/packages/standalone/releases/missing/bin/codex'
    arg0_links(path, target)

    def forbidden(*args, **kwargs):
        raise AssertionError('snapshot followed a symlink')

    real_stat = Path.stat

    def stat_without_following(self, *, follow_symlinks=True):
        # Python < 3.14 implements Path.lstat() as stat(follow_symlinks=False).
        if follow_symlinks:
            raise AssertionError('snapshot followed a symlink')
        return real_stat(self, follow_symlinks=False)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'stat', stat_without_following)
        patch.setattr(Path, 'resolve', forbidden)
        patch.setattr(retention.os, 'walk', forbidden)
        rows = retention.snapshot(path)
    import stat
    assert sum(stat.S_ISLNK(row[3]) for row in rows) == 4
    assert retention.retire(tmp_path, record()['name'], observe=lambda: set()) == 'retired'


@pytest.mark.parametrize('scan', [2, 3])
def test_new_session_during_final_holder_scans_keeps_home(tmp_path, scan):
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    calls = 0

    def observe():
        nonlocal calls
        calls += 1
        current = path if path.exists() else path.with_name('.retiring-' + path.name)
        if calls == scan:
            (current / 'sessions/2026/late.jsonl').write_text('unarchived session')
        return set()

    assert retention.retire(tmp_path, record()['name'], observe=observe).startswith('kept')
    assert (path / 'sessions/2026/late.jsonl').read_text() == 'unarchived session'
    assert (path / 'auth.json').read_text() == 'private'
    assert not path.with_name('.retiring-' + path.name).exists()
    assert not (tmp_path / 'history/codex/eph-task-abcdef/sessions/2026/late.jsonl').exists()


@pytest.mark.parametrize('fault', ['missing', pytest.param('denied', marks=LINUX_ONLY)])
def test_uninspectable_process_keeps_home(tmp_path, codex_process_namespace, fault):
    path = home(tmp_path)
    # A still-present same-UID process with missing inspection data is UNKNOWN.
    process = codex_process_namespace / '999999999'
    process.mkdir()
    if fault == 'denied':
        (process / 'exe').symlink_to('/test-python')
        (process / 'maps').write_text('')
        (process / 'maps').chmod(0)
        # The denial, not a missing entry, is under test; its start time is
        # unreadable too (no stat), so the home stays custody-uncertain.
        (process / 'fd').mkdir()
        (process / 'cwd').symlink_to('/fixture/cwd')
        (process / 'environ').write_bytes(b'')
    expected = 'incomplete' if fault == 'missing' else 'unavailable'
    assert f'inspection {expected}' in eph.retire_settings(tmp_path, record())
    assert (path / 'auth.json').read_text() == 'private'
    assert not (tmp_path / 'history').exists()


@pytest.mark.parametrize("condition", ["exact", "other-name", "wrong-parent", "missing-identity"])
def test_protected_user_manager_identity_and_holder_paths(tmp_path, monkeypatch, condition):
    import os
    from pathlib import Path
    from shantytown import ephemeral_codex_retention as retention
    from shantytown import codex_retention as shared
    proc = tmp_path / "proc"
    current = proc / str(os.getpid())
    manager = proc / str(os.getpid() + 100000)
    for process in (current, manager):
        (process / "fd").mkdir(parents=True)
        (process / "exe").symlink_to("/fixture/exe")
        (process / "maps").write_text("")
        (process / "cwd").symlink_to("/fixture/cwd")
        (process / "environ").write_bytes(b"")
    (manager / "comm").write_bytes(b"other\n" if condition == "other-name" else b"systemd\n")
    (manager / "cmdline").write_bytes(b"/usr/lib/systemd/systemd\0--user\0")
    (manager / "status").write_bytes(b"PPid:\t2\n" if condition == "wrong-parent" else b"PPid:\t1\n")
    if condition == "missing-identity":
        (manager / "cmdline").unlink()
    path = home(tmp_path)
    (manager / "fd/10").symlink_to(path / "sessions/2026/run.jsonl")
    readlink = os.readlink
    read_bytes = Path.read_bytes
    def link(entry, *args, **kwargs):
        if entry in (manager / "exe", manager / "cwd"):
            raise PermissionError(13, "PRIVATE payload", "/PRIVATE/target")
        return readlink(entry, *args, **kwargs)
    def read(entry, *args, **kwargs):
        if entry == manager / "environ":
            raise PermissionError(13, "PRIVATE environment")
        return read_bytes(entry, *args, **kwargs)
    monkeypatch.setattr(os, "readlink", link)
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(retention, "process_paths", lambda *_a, **k: shared.process_paths(proc, **k))
    if condition != "exact":
        with pytest.raises(retention.Refused, match="operation=exe-readlink") as error:
            retention.readers(proc)
        assert "PRIVATE" not in str(error.value)
        return
    paths = retention.readers(proc)
    assert str(path / "sessions/2026/run.jsonl") in paths
    assert retention.retire(tmp_path, record()["name"], observe=lambda: paths).startswith("kept")
    assert path.exists()  # readable manager fd still prevents retirement
    (manager / "fd/10").unlink()
    assert retention.readers(proc) == {"/fixture/exe", "/fixture/cwd"}


@pytest.mark.parametrize("operation", ["cwd-readlink", "environ-read"])
def test_unknown_holder_permission_error_still_keeps_home(tmp_path, monkeypatch, operation):
    import os
    from pathlib import Path
    from shantytown import ephemeral_codex_retention as retention
    proc = tmp_path / "proc"
    process = proc / str(os.getpid())
    process.mkdir(parents=True)
    (process / "cwd").symlink_to("/fixture/cwd")
    (process / "environ").write_bytes(b"")
    monkeypatch.setattr(retention, "process_paths", lambda *_a, **_k: set())
    original_link, original_read = os.readlink, Path.read_bytes
    def link(entry, *args, **kwargs):
        if entry == process / "cwd" and operation == "cwd-readlink":
            raise PermissionError(13, "PRIVATE payload")
        return original_link(entry, *args, **kwargs)
    def read(entry, *args, **kwargs):
        if entry == process / "environ" and operation == "environ-read":
            raise PermissionError(13, "PRIVATE payload")
        return original_read(entry, *args, **kwargs)
    monkeypatch.setattr(os, "readlink", link)
    monkeypatch.setattr(Path, "read_bytes", read)
    with pytest.raises(retention.Refused) as error:
        retention.readers(proc)
    assert str(error.value) == (f"live process inspection unavailable: operation={operation} "
                                f"pid={process.name} errno=13")
    path = home(tmp_path)
    assert retention.retire(tmp_path, record()["name"], observe=lambda: retention.readers(proc)).startswith("kept")
    assert path.exists()


@pytest.mark.parametrize('kind', ['symlink', 'socket', 'fifo'])
def test_unknown_home_entry_reports_type_without_private_path(tmp_path, monkeypatch, kind):
    import os
    import socket
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    before = retention.metrics(tmp_path)
    assert 'unreaped_trees 1\n' in before
    entry = path / 'PRIVATE-entry'
    sock = socket.socket(socket.AF_UNIX)
    try:
        if kind == 'symlink':
            entry.symlink_to(tmp_path / 'PRIVATE-target')
        elif kind == 'socket':
            monkeypatch.chdir(path)
            sock.bind(entry.name)
        else:
            os.mkfifo(entry)
        result = retention.retire(tmp_path, record()['name'], observe=lambda: set())
        assert f'non-regular home entry: type={kind}' in result
        assert 'PRIVATE' not in result
        assert (path / 'auth.json').exists()
        assert retention.metrics(tmp_path) == before
    finally:
        sock.close()


# aegis-6av (sattler ruling D): an unreadable process that started before an
# ended job's home was created cannot hold that home.
def _fake_process(proc, pid, start_ticks, state="S"):
    import os
    process = proc / str(pid)
    (process / "fd").mkdir(parents=True)
    (process / "stat").write_text(f"{pid} (proc) {state} 1 " + " ".join(["0"] * 17)
                                  + f" {start_ticks} 0 0\n")
    return process


def _btime(proc, boot):
    (proc / "stat").write_text(f"cpu 0 0 0\nbtime {boot}\n")


@pytest.mark.parametrize("references_home", [False, True])
def test_non_utf8_mapped_path_preserves_home_custody(tmp_path, references_home):
    import os

    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    proc = tmp_path / "proc"
    process = _fake_process(proc, os.getpid(), 0)
    (process / "exe").symlink_to("/fixture/exe")
    (process / "cwd").symlink_to("/fixture/cwd")
    (process / "environ").write_bytes(b"")
    prefix = os.fsencode(path) if references_home else b"/unrelated"
    mapped = prefix + b"/library-\xff.so"
    (process / "maps").write_bytes(b"1000-2000 r--p 00000000 00:00 1 " + mapped + b"\n")

    observed = retention.readers(proc)
    assert os.fsdecode(mapped) in observed
    result = retention.retire(tmp_path, record()["name"], observe=lambda: observed)
    assert path.exists() is references_home
    assert result.startswith("kept" if references_home else "retired")


@pytest.mark.parametrize("state, dead", [("Z", True), ("X", True), ("S", False)])
def test_process_stat_accepts_non_utf8_names(tmp_path, state, dead):
    from shantytown import codex_retention
    _btime(tmp_path, 1000)
    process = _fake_process(tmp_path, 4242, 0, state=state)
    status = process / "stat"
    status.write_bytes(status.read_bytes().replace(b"(proc)", b"(private\xff ) name)"))
    assert codex_retention.exited(process) is dead
    assert codex_retention.process_start(process) == 1000.0


@pytest.mark.parametrize("started_offset, kept", [
    (-3600, False), (-3, False), (-2, True), (-1, True), (60, True),
])
def test_unreadable_process_holds_only_homes_born_before_it_started(tmp_path, monkeypatch,
                                                                     started_offset, kept):
    import os
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    birth = 1_800_000_000
    hz = os.sysconf("SC_CLK_TCK")
    proc = tmp_path / "proc"
    proc.mkdir()
    _btime(proc, birth - 10_000)
    _fake_process(proc, 4242, (10_000 + started_offset) * hz)
    observed = retention.Readers(set(), {4242: retention.process_start(proc / "4242")},
                                 {4242: ("exe-readlink", 13)})
    monkeypatch.setattr(retention, "home_birth", lambda _path: birth)
    result = retention.retire(tmp_path, record()["name"], observe=lambda: observed)
    if kept:
        assert result == ("kept (Codex home custody uncertain: live process inspection "
                          "unavailable: operation=exe-readlink pid=4242 errno=13 "
                          "(started after home creation))")
        assert path.exists()
    else:
        assert result == "retired"
        assert not path.exists()


def test_unknown_home_birth_keeps_the_home_when_any_process_is_unreadable(tmp_path, monkeypatch):
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    observed = retention.Readers(set(), {7: 1.0}, {7: ("maps-read", 13)})
    monkeypatch.setattr(retention, "home_birth", lambda _path: None)
    assert retention.retire(tmp_path, record()["name"], observe=lambda: observed) == (
        "kept (Codex home custody uncertain: live process inspection unavailable: "
        "operation=maps-read pid=7 errno=13 (home birth time unknown))")
    assert path.exists()


def test_a_readable_reference_still_holds_regardless_of_start_times(tmp_path, monkeypatch):
    from shantytown import ephemeral_codex_retention as retention
    path = home(tmp_path)
    observed = retention.Readers({str(path / "sessions")}, {}, {})
    monkeypatch.setattr(retention, "home_birth", lambda _path: 1)
    assert retention.retire(tmp_path, record()["name"], observe=lambda: observed).startswith("kept")
    assert path.exists()


def test_home_birth_reads_the_filesystem_and_treats_zero_as_unknown(tmp_path, monkeypatch):
    import subprocess
    from shantytown import ephemeral_codex_retention as retention
    birth = retention.home_birth(tmp_path)
    assert birth is None or birth > 0
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, "0\n", ""))
    assert retention.home_birth(tmp_path) is None
    def fail(*a, **k):
        raise subprocess.CalledProcessError(1, a)
    monkeypatch.setattr(subprocess, "run", fail)
    assert retention.home_birth(tmp_path) is None


def test_readers_records_denied_processes_with_their_start_time(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from shantytown import ephemeral_codex_retention as retention
    proc = tmp_path / "proc"
    proc.mkdir()
    _btime(proc, 1000)
    hz = os.sysconf("SC_CLK_TCK")
    me = _fake_process(proc, os.getpid(), 5 * hz)
    (me / "exe").symlink_to("/fixture/executable")
    (me / "maps").write_text("")
    (me / "cwd").symlink_to("/fixture/cwd")
    (me / "environ").write_bytes(b"")
    other = _fake_process(proc, os.getpid() + 100000, 7 * hz)
    for name in ("exe", "cwd"):
        (other / name).symlink_to(f"/fixture/{name}")
    (other / "maps").write_text("")
    (other / "environ").write_bytes(b"")
    original = os.readlink
    def link(entry, *args, **kwargs):
        if Path(entry).parent == other:
            raise PermissionError(13, "PRIVATE payload")
        return original(entry, *args, **kwargs)
    monkeypatch.setattr(os, "readlink", link)
    observed = retention.readers(proc)
    assert observed.started == {int(other.name): 1007.0}
    assert observed.denied[int(other.name)] == ("exe-readlink", 13)
    assert "PRIVATE" not in repr(observed.denied)


def test_a_zombie_holds_nothing_but_a_vanishing_live_process_still_refuses(tmp_path, monkeypatch):
    import os
    from shantytown import codex_retention
    proc = tmp_path / "proc"
    proc.mkdir()
    _btime(proc, 1000)
    me = _fake_process(proc, os.getpid(), 1)
    (me / "exe").symlink_to("/fixture/executable")
    (me / "maps").write_text("")
    zombie = _fake_process(proc, os.getpid() + 100000, 1, state="Z")  # no exe: ENOENT
    assert codex_retention.process_paths(proc) == {"/fixture/executable"}
    (zombie / "stat").write_text((zombie / "stat").read_text().replace(" Z ", " S "))
    with pytest.raises(codex_retention.Refused, match="incomplete"):
        codex_retention.process_paths(proc)


def test_census_counts_live_and_detached_without_opening_leaves(tmp_path, monkeypatch):
    import os
    from shantytown import ephemeral_codex_retention as retention

    live = home(tmp_path)
    eph.write(tmp_path, dict(record(), state=eph.LIVE))
    detached = live.parent / '.retiring-agent-eph-task-raptor-2'
    detached.mkdir()
    sparse = detached / 'sparse'
    with sparse.open('wb') as stream:
        stream.truncate(1 << 24)
    expected = sum(p.stat().st_blocks * 512 for p in live.rglob('*') if p.is_file())
    expected += sparse.stat().st_blocks * 512
    (detached / 'alias').symlink_to(live)
    (live / 'loop').symlink_to(live)
    os.mkfifo(live / 'pipe')
    (live.parent / 'worker').symlink_to(live)
    real_open = os.open

    def directories_only(name, flags, **kwargs):
        assert flags & os.O_DIRECTORY and flags & os.O_NOFOLLOW
        return real_open(name, flags, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'open', directories_only)
        assert retention.metrics(tmp_path) == (
            'shantytown_ephemeral_codex_census_complete 1\n'
            'shantytown_ephemeral_codex_unreaped_trees 2\n'
            f'shantytown_ephemeral_codex_unreaped_bytes {expected}\n')


@pytest.mark.parametrize('failure', ['replacement', 'denied', 'home_alias', 'alias', 'hardlink', 'owner'])
def test_census_omits_partial_totals(tmp_path, monkeypatch, failure):
    import os
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    real_open = os.open

    def race(name, flags, **kwargs):
        if name == 'sessions':
            (path / name).rename(path / 'old')
            (path / name).mkdir()
        return real_open(name, flags, **kwargs)

    real_stat = os.stat

    def denied(name, **kwargs):
        if name == 'codex':
            raise PermissionError
        return real_stat(name, **kwargs)

    with monkeypatch.context() as patch:
        if failure == 'replacement':
            patch.setattr(os, 'open', race)
        elif failure == 'denied':
            patch.setattr(os, 'stat', denied)
        elif failure == 'home_alias':
            path.rename(path.with_name('old'))
            path.symlink_to(path.with_name('old'))
        elif failure == 'alias':
            path.parent.rename(tmp_path / 'old')
            path.parent.symlink_to(tmp_path / 'old')
        elif failure == 'hardlink':
            (path / 'copy').hardlink_to(path / 'config.toml')
        else:
            patch.setattr(os, 'getuid', lambda: -1)
        assert retention.metrics(tmp_path) == 'shantytown_ephemeral_codex_census_complete 0\n'


def _during_listing(monkeypatch, retention, directory, change):
    """Run `change` once, right after the census lists `directory`.

    That is the widest window a live job has: the names are already read, and
    none of them has been inspected yet.
    """
    import os
    real_listdir = os.listdir
    target = directory.stat()
    fired = []

    def listdir(fd):
        names = real_listdir(fd)
        if not fired and isinstance(fd, int) and os.path.samestat(os.fstat(fd), target):
            fired.append(True)
            change()
        return names

    monkeypatch.setattr(retention.os, 'listdir', listdir)
    return fired


@pytest.mark.parametrize('change', ['appears', 'grows', 'file-vanishes', 'directory-vanishes',
                                    'open-directory-vanishes', 'root-and-settings'])
def test_census_survives_normal_writes_in_a_live_home(tmp_path, monkeypatch, change):
    import shutil
    from shantytown import ephemeral_codex_retention as retention

    path = home(tmp_path)
    sessions = path / 'sessions/2026'
    (path / 'tmp').mkdir()
    (path / 'tmp/scratch').write_text('x' * 9000)
    log = sessions / 'run.jsonl'
    listed = sessions

    def write():
        if change == 'appears':
            (sessions / 'new.jsonl').write_text('{}\n')
        elif change == 'grows':
            log.write_text('x' * 70000)
        elif change == 'file-vanishes':
            log.unlink()
        elif change in ('directory-vanishes', 'open-directory-vanishes'):
            shutil.rmtree(path / 'tmp')
        else:
            (tmp_path / 'registry.new').write_text('{}')
            (tmp_path / 'settings/worker.json').write_text('{}')

    if change == 'directory-vanishes':
        listed = path
    elif change == 'open-directory-vanishes':
        listed = path / 'tmp'
    already_listed = [p for p in path.rglob('*') if p.is_file()]
    fired = _during_listing(monkeypatch, retention, listed, write)
    result = retention.metrics(tmp_path)
    assert fired
    # Every file the scan listed and that still exists counts at its size now.
    expected = sum(p.stat().st_blocks * 512 for p in already_listed if p.exists())
    assert result == (
        'shantytown_ephemeral_codex_census_complete 1\n'
        'shantytown_ephemeral_codex_unreaped_trees 1\n'
        f'shantytown_ephemeral_codex_unreaped_bytes {expected}\n')


@pytest.mark.parametrize('change', ['retired', 'detached', 'restored', 'created', 'home-replaced',
                                    'directory-replaced', 'directory-aliased'])
@pytest.mark.parametrize('when', ['before-descent', 'during-descent'])
@pytest.mark.parametrize('clock', ['native', 'same-tick'])
def test_census_refuses_unstable_homes_and_replaced_directories(
        tmp_path, monkeypatch, change, when, clock):
    """A changed set of homes has no single correct total, unlike changed contents."""
    import shutil
    from types import SimpleNamespace
    from shantytown import ephemeral_codex_retention as retention

    if clock == 'same-tick':
        # Kernels with a coarse ctime can stamp the setup and the change alike.
        real_metadata = retention._metadata

        def metadata(parent, name):
            info = real_metadata(parent, name)
            fields = {key: getattr(info, key) for key in dir(info) if key.startswith('st_')}
            return SimpleNamespace(**{**fields, 'st_ctime_ns': 0})

        monkeypatch.setattr(retention, '_metadata', metadata)

    path = home(tmp_path)
    detached = path.with_name('.retiring-' + path.name)
    if change == 'restored':
        path.rename(detached)
        path, detached = detached, path
    sessions = path / 'sessions'

    def alter():
        if change == 'retired':
            shutil.rmtree(path)
        elif change in ('detached', 'restored'):
            path.rename(detached)
        elif change == 'created':
            path.with_name('agent-eph-task-raptor-2').mkdir()
        elif change == 'home-replaced':
            path.rename(tmp_path / 'old')
            path.mkdir()
        else:
            sessions.rename(tmp_path / 'old')
            if change == 'directory-replaced':
                sessions.mkdir()
            else:
                sessions.symlink_to(tmp_path / 'old')

    inner = change.startswith('directory-')
    if when == 'during-descent':
        listed = sessions if inner else path / 'sessions/2026'
    elif inner:
        # Replaced after its metadata was read and before it was opened.
        listed = None
        real_open = retention.os.open
        fired = []

        def race(name, flags, **kwargs):
            if name == 'sessions' and not fired:
                fired.append(True)
                alter()
            return real_open(name, flags, **kwargs)

        monkeypatch.setattr(retention.os, 'open', race)
    else:
        listed = path.parent
    if listed is not None:
        fired = _during_listing(monkeypatch, retention, listed, alter)
    assert retention.metrics(tmp_path) == 'shantytown_ephemeral_codex_census_complete 0\n'
    assert fired


@pytest.mark.parametrize('failure', ['unowned-leaf', 'unreadable-directory'])
def test_census_never_skips_an_entry_it_could_not_account_for(tmp_path, monkeypatch, failure):
    """Only a vanished entry is skipped; any other failure withholds the totals."""
    import os
    from shantytown import ephemeral_codex_retention as retention

    home(tmp_path)
    real_open, real_stat = os.open, os.stat

    def denied(name, flags, **kwargs):
        if name == 'sessions':
            raise PermissionError
        return real_open(name, flags, **kwargs)

    def unowned(name, **kwargs):
        info = real_stat(name, **kwargs)
        if name != 'config.toml':
            return info
        return os.stat_result([*info[:4], info.st_uid + 1, *info[5:]])

    assert 'census_complete 1\n' in retention.metrics(tmp_path)
    with monkeypatch.context() as patch:
        if failure == 'unowned-leaf':
            patch.setattr(os, 'stat', unowned)
        else:
            patch.setattr(os, 'open', denied)
        assert retention.metrics(tmp_path) == 'shantytown_ephemeral_codex_census_complete 0\n'


def test_census_refuses_a_directory_swapped_only_while_it_was_opened(tmp_path, monkeypatch):
    """The original is back before the closing check, so only the opened fd can tell."""
    from shantytown import ephemeral_codex_retention as retention

    sessions = home(tmp_path) / 'sessions'
    real_open = retention.os.open
    fired = []

    def swapped(name, flags, **kwargs):
        if name != 'sessions':
            return real_open(name, flags, **kwargs)
        fired.append(True)
        sessions.rename(tmp_path / 'old')
        sessions.mkdir()
        fd = real_open(name, flags, **kwargs)
        sessions.rmdir()
        (tmp_path / 'old').rename(sessions)
        return fd

    monkeypatch.setattr(retention.os, 'open', swapped)
    assert retention.metrics(tmp_path) == 'shantytown_ephemeral_codex_census_complete 0\n'
    assert fired
