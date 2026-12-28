"""Launch contention and recovery with local processes only."""
import os
import select
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, fleet_governor as fg, launch_line
from test_launch_line import _claim, _entry, _tk


def test_track_share_winner_keeps_the_last_general_slot(tmp_path):
    routes = dict(cap=2, priority_slots=1, shares={"ops": 80, "roadmap": 20})
    _tk(tmp_path, "older", rank="1", track="roadmap")
    _tk(tmp_path, "share", rank="2", track="ops")
    assert _claim(tmp_path, **routes)["item"] == "share"
    assert _claim(tmp_path, **routes) is None
    _tk(tmp_path, "urgent", priority=0)
    assert _claim(tmp_path, **routes)["item"] == "urgent"


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires a process handle")
def test_stopped_front_releases_both_locks_only_after_death(tmp_path, capfd, monkeypatch):
    monkeypatch.setattr(launch_line, "HANG_S", 1, raising=False)
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read)
            with (launch_line.turn(tmp_path, _entry(0, 1), time.monotonic() + 30),
                  fg._local_lock(tmp_path)):
                os.write(write, b"x")
                os.kill(os.getpid(), signal.SIGSTOP)
        finally:
            os._exit(1)
    os.close(write)
    try:
        assert select.select([read], [], [], 5)[0] and os.read(read, 1)
        with pytest.raises(fg.AdmissionBusy):
            with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic()):
                pytest.fail("passed a live lock holder")
        with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic() + 4):
            assert os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            with fg._local_lock(tmp_path):
                assert [e["id"] for e in launch_line.waiting(tmp_path)] == ["q-2"]
        assert f"hung launcher pid={pid}" in capfd.readouterr().err
    finally:
        os.close(read)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


@pytest.mark.parametrize("remote", [False, True])
def test_real_busy_is_retried_and_announced_once(tmp_path, monkeypatch, capsys, remote):
    # Only the transport is replaced. Both busy classifications and the retry
    # loop must survive a change to the governor's exception hierarchy.
    if remote:
        popen = subprocess.Popen
        monkeypatch.setattr(fg.subprocess, "Popen", lambda argv, **kw: popen(
            [sys.executable, "-c", f"raise SystemExit({fg.REMOTE_LOCK_BUSY})"], **kw))
    else:
        ticks = iter(range(0, 1000, 11))
        monkeypatch.setattr(fg, "time", SimpleNamespace(
            monotonic=lambda: next(ticks), time=time.time))

    tries = []

    def lock():
        tries.append(1)
        if remote and len(tries) <= 2:
            peer = SimpleNamespace(ssh="example.test", root="/unused")
            return fg.admission_lock(tmp_path, "here", {"there": peer}, owner="there")
        return fg.admission_lock(tmp_path, "here", {}, local_required=len(tries) <= 2)

    with fg._local_lock(tmp_path):
        with cli._job_admission(SimpleNamespace(root=tmp_path), _entry(1, 1), lock):
            assert len(tries) == 3
    assert capsys.readouterr().err.splitlines() == ["  waiting for account admission lock"]
