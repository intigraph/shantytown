"""Launch contention and recovery with local processes only."""
import errno
import multiprocessing
import os
import select
import signal
import subprocess
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, fleet_governor as fg, launch_line, recruit
from test_launch_line import _claim, _entry, _tk
from test_recruit import policy, row


@pytest.fixture(autouse=True)
def disable_runner_watchdog(monkeypatch):
    # A competing turn must never arm a kill deadline on the test runner.
    monkeypatch.setattr(launch_line, "_bounded_launch", nullcontext)


def test_track_share_winner_keeps_the_last_general_slot(tmp_path):
    routes = dict(cap=2, priority_slots=1, shares={"ops": 80, "roadmap": 20})
    _tk(tmp_path, "older", rank="1", track="roadmap")
    _tk(tmp_path, "share", rank="2", track="ops")
    assert _claim(tmp_path, **routes)["item"] == "share"
    assert _claim(tmp_path, **routes) is None
    _tk(tmp_path, "urgent", priority=0)
    assert _claim(tmp_path, **routes)["item"] == "urgent"


@pytest.mark.parametrize("shares", [{}, {"ops": 80, "roadmap": 20}])
def test_ready_recruit_respects_claimed_task_slot(tmp_path, shares):
    pol = policy(max_agents=3, track_shares=shares, limits={"task": {"max_concurrent": 1}})
    _tk(tmp_path, "peer", rank="2", track="ops")
    assert _claim(tmp_path, cap=3, shares=shares)["item"] == "peer"
    event = dict(item="ready", event_id="ready", revision="v1")
    ticket, why = recruit.enqueue_ready_work(
        tmp_path, pol, event, row("ready", rank="1"), admits=lambda h: True, capacity=True)
    if shares:
        assert (ticket, why) == (None, "task concurrency cap")
        assert [t["item"] for t in eph.tickets(tmp_path)] == ["peer"]
    else:
        assert ticket and ticket["item"] == "ready", why


def _fill(fd):
    """Leave no room at all, then restore the blocking writes a real stderr has."""
    os.set_blocking(fd, False)
    for size in (4096, 1):
        try:
            while True:
                os.write(fd, b"x" * size)
        except BlockingIOError:
            pass
    os.set_blocking(fd, True)


def _hang_at_front(root, ready, unsupported, stderr=None):
    def unavailable(pid):
        raise OSError(errno.ENOSYS, "pidfd_open unavailable")

    launch_line.HANG_S = 1
    if stderr is not None:
        os.dup2(stderr.fileno(), 2)
        _fill(2)
    if unsupported:
        os.pidfd_open = unavailable
    with (launch_line.turn(root, _entry(0, 1), time.monotonic() + 30),
          fg._local_lock(root)):
        ready.set()
        if unsupported:
            time.sleep(10)
        else:
            os.kill(os.getpid(), signal.SIGSTOP)


@pytest.mark.parametrize("unsupported", [False, True], ids=["stopped", "enosys"])
def test_hung_front_releases_both_locks(tmp_path, capfd, unsupported):
    if not unsupported:
        fd = launch_line._launcher_handle(os.getpid())
        if fd is None:
            pytest.skip("requires a process handle")
        os.close(fd)

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    child = ctx.Process(target=_hang_at_front, args=(tmp_path, ready, unsupported))
    child.start()
    try:
        assert ready.wait(5)
        with pytest.raises(fg.AdmissionBusy):
            with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic()):
                pytest.fail("passed a live lock holder")
        with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic() + 4):
            with fg._local_lock(tmp_path):
                assert [e["id"] for e in launch_line.waiting(tmp_path)] == ["q-2"]
        # Lock release can precede both waitability and the guard's stderr write.
        child.join(timeout=4)
        assert child.exitcode == (1 if unsupported else -signal.SIGKILL)
        deadline = time.monotonic() + 4
        diagnostics = ""
        while f"hung launcher pid={child.pid}" not in diagnostics:
            assert time.monotonic() < deadline, diagnostics
            time.sleep(0.01)
            diagnostics += capfd.readouterr().err
    finally:
        if child.is_alive():
            child.kill()
            child.join(timeout=4)
        child.close()


@pytest.mark.parametrize("unsupported", [False, True], ids=["stopped", "enosys"])
def test_undrained_stderr_cannot_keep_a_hung_launcher_alive(tmp_path, unsupported):
    # The timer wrote its diagnostic before it exited. A reader that was alive but
    # no longer reading blocked that write, and the launcher kept both locks.
    if not unsupported:
        fd = launch_line._launcher_handle(os.getpid())
        if fd is None:
            pytest.skip("requires a process handle")
        os.close(fd)

    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    reader, writer = ctx.Pipe(duplex=False)

    def full():
        return not select.select([], [writer], [], 0)[1]

    child = ctx.Process(target=_hang_at_front, args=(tmp_path, ready, unsupported, writer))
    child.start()
    try:
        assert ready.wait(5)
        assert full()
        # Below the child's own ten-second sleep: only the limit can free the line.
        with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic() + 8):
            with fg._local_lock(tmp_path):
                assert [e["id"] for e in launch_line.waiting(tmp_path)] == ["q-2"]
                assert full()       # admitted although nobody read a byte
        child.join(timeout=4)
        assert child.exitcode == (1 if unsupported else -signal.SIGKILL)
        assert full()
    finally:
        if child.is_alive():
            child.kill()
            child.join(timeout=4)
        child.close()
        writer.close()
        reader.close()              # ends a guard still waiting to write


@pytest.mark.parametrize("remote", [False, True])
def test_real_busy_is_retried_and_announced_once(tmp_path, monkeypatch, capsys, remote):
    # Only the transport is replaced. Both busy classifications and the retry
    # loop must survive a change to the governor's exception hierarchy.
    if remote:
        popen = subprocess.Popen
        monkeypatch.setattr(fg.subprocess, "Popen", lambda argv, **kw: popen(
            ["sh", "-c", f"exit {fg.REMOTE_LOCK_BUSY}"], **kw))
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
