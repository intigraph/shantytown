"""Launch contention and recovery with local processes only."""
import errno
import gc
import multiprocessing
import os
import select
import signal
import subprocess
import time
from contextlib import contextmanager, nullcontext, suppress
from multiprocessing import resource_tracker
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, fleet_governor as fg, launch_line, recruit
from test_launch_line import _claim, _entry, _tk
from test_recruit import policy, row


@pytest.fixture(autouse=True)
def disable_runner_watchdog(monkeypatch):
    # A competing turn must never arm a kill deadline on the test runner.
    monkeypatch.setattr(launch_line, "_bounded_launch", nullcontext)


@contextmanager
def _own_tracker():
    """End the helper that the first spawned child starts beside itself.

    multiprocessing keeps it as a child of this process until the interpreter
    exits. A later test that asserts "no child is left" then found this one.
    """
    tracker = resource_tracker._resource_tracker
    started_here = tracker._pid is None
    try:
        yield tracker
    finally:
        if started_here:
            gc.collect()        # an event freed later would start the helper again
            tracker._stop()     # closes its pipe and waits for that one process


@pytest.fixture(autouse=True)
def leave_no_tracker():
    with _own_tracker():
        yield


def _nothing():
    pass


def test_a_spawned_child_leaves_no_helper_process():
    with _own_tracker() as tracker:
        child = multiprocessing.get_context("spawn").Process(target=_nothing)
        child.start()
        child.join(timeout=10)
        assert child.exitcode == 0
        child.close()
        helper = tracker._pid
        # Still a running child here: without this the check below proves nothing.
        assert os.waitpid(helper, os.WNOHANG) == (0, 0)
    with pytest.raises(ChildProcessError):
        os.waitpid(helper, os.WNOHANG)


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


def _handles_or_skip():
    fd = launch_line._launcher_handle(os.getpid())
    if fd is None:
        pytest.skip("requires a process handle")
    os.close(fd)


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
        _handles_or_skip()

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
        _handles_or_skip()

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


def _recorded_guards(pipe):
    """Report each guard this child starts, so the test can look for left-overs."""
    popen = launch_line.Popen

    def start(*args, **kw):
        guard = popen(*args, **kw)
        pipe.send(guard.pid)
        return guard

    launch_line.Popen = start


def _reaches(pid, states, within=4):
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            with open(f"/proc/{pid}/stat") as stat:
                state = stat.read().rpartition(")")[2].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            state = "X"
        if state in states:
            return True
        time.sleep(0.01)
    return False


def _gone(pid):
    return _reaches(pid, "ZX")      # an ended orphan may wait for the host's reaper


def _launched(root, name):
    with open(root / "launched", "a") as stream:
        stream.write(f"{name}\n")


def _front_in_own_group(root, ready, pipe, end, limit):
    # Its own group first, so a signal to it reaches nothing else. Not its own
    # session: the kernel drops Ctrl-Z for a group without a parent in its session.
    os.setpgid(0, 0)
    launch_line.HANG_S = limit
    _recorded_guards(pipe)
    with (launch_line.turn(root, _entry(0, 1), time.monotonic() + 30),
          fg._local_lock(root)):
        _launched(root, "q-1")
        ready.set()
        if end == "raise":
            raise SystemExit(3)
        if end == "wait":
            time.sleep(30)


def _successor(root, up, go):
    up.set()
    assert go.wait(20)
    with (launch_line.turn(root, _entry(1, 2), time.monotonic() + 8),
          fg._local_lock(root)):
        _launched(root, "q-2")


@pytest.fixture
def launcher(tmp_path):
    """Start a front launcher alone in a new session; end only what was started."""
    _handles_or_skip()
    ctx = multiprocessing.get_context("spawn")
    started = []

    def start(end, limit):
        ready = ctx.Event()
        reader, writer = ctx.Pipe(duplex=False)
        child = ctx.Process(target=_front_in_own_group,
                            args=(tmp_path, ready, writer, end, limit))
        child.start()
        handles = []
        started.append((child, reader, writer, handles))
        assert reader.poll(10)
        guard = reader.recv()
        with suppress(ProcessLookupError):      # a short launch may be over already
            handles.append(os.pidfd_open(guard))
        assert ready.wait(10)
        assert not reader.poll(), "one launch started two guards"
        return child, guard

    yield start
    for child, reader, writer, handles in started:
        if child.is_alive():
            child.kill()
            child.join(timeout=4)
        child.close()
        for handle in handles:      # a guard that a failed test left stopped
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(handle, signal.SIGKILL)
            os.close(handle)
        reader.close()
        writer.close()


@pytest.mark.parametrize("stop", [signal.SIGTSTP, signal.SIGSTOP], ids=["ctrl-z", "stop"])
def test_stopping_the_launcher_group_does_not_stop_the_watchdog(tmp_path, launcher, stop):
    # Ctrl-Z stops the whole foreground group. The guard was in it, so the one
    # process that could end the stopped launcher was stopped as well.
    ctx = multiprocessing.get_context("spawn")
    up, go = ctx.Event(), ctx.Event()
    successor = ctx.Process(target=_successor, args=(tmp_path, up, go))
    successor.start()
    try:
        assert up.wait(10)          # started first: an import must not use up the limit
        child, guard = launcher("wait", 3)
        # Never signal a group this test did not make.
        assert os.getpgid(child.pid) == child.pid != os.getpgrp()
        os.killpg(child.pid, stop)
        assert _reaches(child.pid, "T")
        go.set()
        successor.join(timeout=12)
        assert successor.exitcode == 0, "the stopped launcher still holds the line"
        child.join(timeout=4)
        assert child.exitcode == -signal.SIGKILL
        # The expired launch is not started again, and its successor ran once.
        assert (tmp_path / "launched").read_text().split() == ["q-1", "q-2"]
        assert launch_line.waiting(tmp_path) == []
        assert _gone(guard)
    finally:
        if successor.is_alive():
            successor.kill()
            successor.join(timeout=4)
        successor.close()


@pytest.mark.parametrize("end, code", [
    ("return", 0), ("raise", 3), ("wait", -signal.SIGKILL), ("wait", -signal.SIGINT)],
    ids=["normal", "exception", "killed", "interrupted-group"])
def test_the_guard_ends_with_its_launcher(tmp_path, launcher, end, code):
    # A guard in its own session gets no terminal signal, so it must leave by itself
    # long before its limit, however the launcher ended.
    child, guard = launcher(end, 60)
    if code == -signal.SIGKILL:
        child.kill()
    elif code == -signal.SIGINT:
        assert os.getpgid(child.pid) == child.pid != os.getpgrp()
        os.killpg(child.pid, signal.SIGINT)
        code = 1                    # multiprocessing reports KeyboardInterrupt so
    child.join(timeout=6)
    assert child.exitcode == code
    assert _gone(guard)
    assert (tmp_path / "launched").read_text().split() == ["q-1"]
    with launch_line.turn(tmp_path, _entry(1, 2), time.monotonic() + 4):
        with fg._local_lock(tmp_path):
            assert [e["id"] for e in launch_line.waiting(tmp_path)] == ["q-2"]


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
