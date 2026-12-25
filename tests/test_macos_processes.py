"""The macOS answer to "is this tree in use", without procfs.

The rule tests run on every platform through a fake process table; the live
tests read the real kernel and only run on macOS.
"""
import errno
import os
from pathlib import Path
import subprocess
import sys

import pytest

from shantytown import event_cleanup as c
from shantytown import macos_processes as m

on_macos = pytest.mark.skipif(sys.platform != 'darwin', reason='reads the macOS kernel through libproc')
ME = os.getuid()
PYTHON = Path('/usr/bin/python3')
SHELL = Path('/bin/zsh')


class Table:
    """A process table: pid -> dict(uid, cwd, files, exe, zombie) or errors."""

    def __init__(self, procs, pids_error=None):
        self.procs, self.pids_error = procs, pids_error

    def pids(self):
        if self.pids_error:
            raise self.pids_error
        return list(self.procs)

    def _get(self, pid, key):
        value = self.procs[pid].get(key)
        if isinstance(value, BaseException):
            raise value
        return value

    def owner(self, pid):
        return self._get(pid, 'uid'), bool(self.procs[pid].get('zombie'))

    def executable(self, pid):
        return self.procs[pid].get('exe')

    def cwd(self, pid):
        return self._get(pid, 'cwd')

    def files(self, pid):
        return iter(self._get(pid, 'files') or [])


def denied():
    return PermissionError(errno.EPERM, 'denied')


@pytest.fixture
def tree(tmp_path):
    path = (tmp_path / 'tree').resolve()
    path.mkdir()
    return path


def proc(**kw):
    return dict(uid=ME, cwd=Path("/elsewhere"), files=[], exe=SHELL) | kw


def test_working_directory_inside_is_in_use(tree):
    assert m.in_use(tree, Table({1: proc(), 2: proc(cwd=tree / 'src')})) is True


def test_open_file_inside_is_in_use(tree):
    assert m.in_use(tree, Table({1: proc(files=[Path('/dev/null'), tree / 'target/lock'])})) is True


def test_no_process_inside_is_not_in_use(tree):
    sibling = tree.parent / (tree.name + '-other')
    assert m.in_use(tree, Table({1: proc(cwd=sibling, files=[sibling / 'f']), 2: proc()})) is False


def test_failed_process_listing_is_unknown(tree):
    assert m.in_use(tree, Table({}, pids_error=denied())) is None


def test_unreadable_owner_is_unknown(tree):
    assert m.in_use(tree, Table({1: proc(uid=denied())})) is None


@pytest.mark.parametrize('key', ['cwd', 'files'])
def test_unreadable_crew_tool_is_unknown(tree, key):
    assert m.in_use(tree, Table({1: proc(exe=PYTHON, **{key: denied()})})) is None


@pytest.mark.parametrize('exe', [SHELL, None])
def test_unreadable_unidentified_process_does_not_block(tree, exe):
    assert m.in_use(tree, Table({1: proc(exe=exe, cwd=denied(), files=denied())})) is False


def test_known_use_wins_over_an_unreadable_process(tree):
    table = Table({1: proc(exe=PYTHON, cwd=denied()), 2: proc(files=[tree])})
    assert m.in_use(tree, table) is True


def test_unreadable_descriptors_do_not_hide_a_known_cwd(tree):
    assert m.in_use(tree, Table({1: proc(exe=PYTHON, cwd=tree, files=denied())})) is True


def test_foreign_zombie_noncrew_and_exited_processes_do_not_count(tree):
    table = Table({
        1: proc(uid=ME + 1, cwd=tree),
        2: proc(zombie=True, cwd=tree),
        3: proc(exe=Path('/usr/bin/ssh-agent'), cwd=tree),
        4: proc(uid=m.Gone('exited')),
        5: proc(exe=PYTHON, cwd=m.Gone('exited')),
    })
    assert m.in_use(tree, table) is False


def test_another_spelling_of_the_tree_is_matched(tree):
    # The kernel reports /private/var/... for a tree named through /var/...
    link = tree.parent / 'alias'
    link.symlink_to(tree)
    assert m.in_use(link, Table({1: proc(cwd=tree / 'x')})) is True


@on_macos
def test_libproc_reads_our_own_cwd_and_open_file(tmp_path):
    procs = m.Libproc()
    assert os.getpid() in procs.pids()
    assert procs.owner(os.getpid()) == (ME, False)
    assert procs.cwd(os.getpid()) == Path.cwd().resolve()
    held = (tmp_path / 'held').resolve()
    with open(held, 'w'):
        assert held in set(procs.files(os.getpid()))
    assert procs.executable(os.getpid()).is_absolute()


@on_macos
def test_host_in_use_on_macos_names_live_and_idle_trees(tmp_path):
    live, idle = (tmp_path / 'live').resolve(), (tmp_path / 'idle').resolve()
    live.mkdir()
    idle.mkdir()
    process = subprocess.Popen(
        [sys.executable, '-c', "import sys; print('ready', flush=True); sys.stdin.read()"],
        cwd=live, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == 'ready'
        assert c.in_use(live) is True
        assert c.in_use(idle) is False
    finally:
        process.communicate(timeout=10)
    assert c.in_use(live) is False


@on_macos
def test_a_failed_probe_on_macos_still_blocks(tmp_path, monkeypatch):
    def broken(self, lib=None):
        raise OSError(errno.ENOENT, 'libproc not found')
    monkeypatch.setattr(m.Libproc, '__init__', broken)
    assert c.in_use(tmp_path) is None


def test_explicit_missing_procfs_stays_unknown(tmp_path):
    # Only the host's own default procfs falls through to the macOS probe.
    assert c.in_use(tmp_path, tmp_path / 'missing') is None
