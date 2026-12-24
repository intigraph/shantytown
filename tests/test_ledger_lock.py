"""The ledger lock under concurrent takers.

On macOS, a process that lost a create race with openat(dir_fd, O_CREAT) on a fresh
ledger lock got ENOENT, which was a lost launch or a lost report. These tests take
the lock from many processes released at the same moment, and show that the retry
gives up on a real ENOENT instead of looping."""
from __future__ import annotations

import errno
import os

import pytest

from shantytown import ephemeral as eph

TAKERS = 16
ROUNDS = 25


def _take_together(root, takers):
    """Fork `takers` processes, release them at once, and return their exit codes."""
    gate_r, gate_w = os.pipe()
    pids = []
    for _ in range(takers):
        pid = os.fork()
        if pid == 0:
            code = 1
            try:
                os.close(gate_w)
                os.read(gate_r, 1)
                with eph._lock_file(root, ".lock"):
                    code = 0
            except FileNotFoundError:
                code = 2
            except BaseException:
                code = 3
            finally:
                os._exit(code)
        pids.append(pid)
    os.close(gate_r)
    os.close(gate_w)  # every child's read returns at once
    return [os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in pids]


# Subprocesses would start too far apart to race. The forked children only read a
# pipe and take the lock, so the pytest process's other threads hold nothing they use.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_lock_taken_by_many_processes_at_once(tmp_path):
    codes = []
    for n in range(ROUNDS):
        # A fresh ledger each round: the race is between the creators of the file.
        codes += _take_together(tmp_path / f"r{n}", TAKERS)
    lost = [code for code in codes if code != 0]
    assert not lost, f"{len(lost)} of {len(codes)} takers failed (2 = ENOENT): {sorted(set(lost))}"


def test_lock_retry_gives_up_on_a_real_enoent(tmp_path, monkeypatch):
    calls = []
    real_open = os.open

    def missing(path, flags, *args, dir_fd=None, **kw):
        if path == ".lock":
            calls.append(path)
            raise FileNotFoundError(errno.ENOENT, "gone", path)
        return real_open(path, flags, *args, dir_fd=dir_fd, **kw)

    monkeypatch.setattr(eph.os, "open", missing)
    with pytest.raises(FileNotFoundError):
        with eph._lock_file(tmp_path, ".lock"):
            pass
    assert len(calls) == eph._LOCK_CREATE_ATTEMPTS


def test_lock_retry_recovers_from_one_spurious_enoent(tmp_path, monkeypatch):
    real_open = os.open
    failed = []

    def once(path, flags, *args, dir_fd=None, **kw):
        if path == ".lock" and not failed:
            failed.append(path)
            raise FileNotFoundError(errno.ENOENT, "spurious", path)
        return real_open(path, flags, *args, dir_fd=dir_fd, **kw)

    monkeypatch.setattr(eph.os, "open", once)
    with eph._lock_file(tmp_path, ".lock") as fh:
        assert os.fstat(fh.fileno()).st_nlink == 1
    assert failed == [".lock"]
