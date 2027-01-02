"""A launch survives its client, a dead launcher requeues, and a held queue wakes."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from shantytown import cli, queue_wake, spawn_client
from shantytown import ephemeral as eph
from test_ephemeral import _st, store  # noqa: F401
from test_host_admission import TASK, host, pool  # noqa: F401

REPO = Path(__file__).resolve().parents[1]


class Killed(BaseException):
    """Stands in for SIGKILL: nothing in the launch path may catch it."""


def _die(*_a, **_k):
    raise Killed


def _kill_launch(root, panes, *args, during=_die):
    panes.behaviour["during"] = during
    try:
        with pytest.raises(Killed):
            _st(root, *args)
    finally:
        panes.behaviour["during"] = None


@pytest.fixture
def quiet(store, monkeypatch):  # noqa: F811
    root, panes, launched = store
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    kicks = []
    monkeypatch.setattr(eph, "kick_drain", lambda r, **k: kicks.append(r) or True)
    return root, panes, launched, kicks


# --- 2: a dead launcher -------------------------------------------------------------

def test_a_live_launcher_is_never_judged_gone(quiet):
    root, panes, _launched, _ = quiet
    seen = []

    def during(_a):
        (rec,) = eph.live(root)
        assert rec["state"] == eph.LAUNCHING and rec["relaunch"]["item"] == "it-1"
        seen.append((eph.launcher_gone(root, rec), eph.abandoned_launches(root)))
    panes.behaviour["during"] = during
    assert _st(root, *TASK, "it-1") == cli.OK
    assert seen == [(False, [])]
    (rec,) = eph.live(root)
    assert rec["state"] == eph.LIVE and "relaunch" not in rec and "launcher" not in rec
    assert list(eph.ledger_dir(root).glob(".launcher-*")) == []


def test_a_killed_process_frees_its_launcher_lock(tmp_path):
    code = ("import sys,time; from shantytown import ephemeral as e\n"
            "with e.launching_here(sys.argv[1]) as t:\n print(t, flush=True); time.sleep(60)")
    p = subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE,
                         text=True, env=dict(os.environ, PYTHONPATH=str(REPO)))
    rec = {"launcher": p.stdout.readline().strip()}
    assert not eph.launcher_gone(tmp_path, rec)
    p.kill()
    p.wait()
    assert eph.launcher_gone(tmp_path, rec)


@pytest.mark.parametrize("rec", [{}, {"launcher": None}, {"launcher": "../x"}])
def test_a_record_without_a_launcher_token_proves_nothing(tmp_path, rec):
    assert eph.launcher_gone(tmp_path, rec) is False


def test_a_launch_that_just_succeeded_is_not_taken_for_a_dead_one(quiet, monkeypatch):
    root, panes, _launched, _ = quiet
    stale = []
    panes.behaviour["during"] = lambda _a: stale.extend(eph.records(root))
    assert _st(root, *TASK, "it-1") == cli.OK
    assert stale[0]["state"] == eph.LAUNCHING and eph.launcher_gone(root, stale[0])
    monkeypatch.setattr(eph, "records", lambda *a, **k: stale)
    assert eph.abandoned_launches(root) == []


@pytest.mark.parametrize("settle", ["drain", "reap"])
def test_a_dead_launcher_puts_the_job_back_at_once(quiet, capsys, settle):
    root, panes, launched, kicks = quiet
    _kill_launch(root, panes, *TASK, "it-1", "--priority", "1", "--despite-blocker", "a reason")
    (dead,) = eph.live(root)
    assert dead["state"] == eph.LAUNCHING
    if settle == "reap":
        assert _st(root, "--reap") == cli.OK
        assert kicks and eph.records(root) == []          # no FAILED record, no wait
        (ticket,) = eph.tickets(root)
        assert ticket["last_reason"] == "launcher died before the job started"
        assert (ticket["priority"], ticket["despite_blocker"]) == (1, "a reason")
        assert Path(ticket["checkout"]).is_dir()
    assert _st(root, "--drain") == cli.OK
    assert "launcher died before the job started" in capsys.readouterr().err
    (rec,) = eph.live(root)
    assert rec["state"] == eph.LIVE and rec["item"] == "it-1" and len(launched) == 2
    assert eph.tickets(root) == []


def test_a_job_that_keeps_killing_launchers_ends_with_that_reason(quiet):
    root, panes, launched, _ = quiet
    _kill_launch(root, panes, *TASK, "it-1")
    for _ in range(eph.MAX_RECOVERIES):
        _kill_launch(root, panes, "--drain")
    assert _st(root, "--drain") == cli.OK
    assert eph.tickets(root) == [] and len(launched) == eph.MAX_RECOVERIES + 1
    assert eph.live(root) == []
    (rec,) = eph.records(root)
    assert rec["result"]["verdict"] == "failed" and rec["result"]["cause"] == "launcher died"
    assert rec["startup_incident"]


def test_a_job_that_already_has_its_prompt_is_kept(quiet):
    root, panes, launched, _ = quiet

    def during(_a):
        (rec,) = eph.live(root)
        panes.new_session(f"st-{rec['name']}")
        eph.record_delivery(root, rec["name"], True, time.time())
        raise Killed
    _kill_launch(root, panes, *TASK, "it-1", during=during)
    assert _st(root, "--drain") == cli.OK
    (rec,) = eph.live(root)
    assert rec["state"] == eph.LIVE and len(launched) == 1 and eph.tickets(root) == []


def test_a_recovered_launch_still_meets_the_host_guard(pool):  # noqa: F811
    _kill_launch(pool.root, pool.panes, *TASK, "it-1")
    pool.host.cpu(67, 65)
    assert _st(pool.root, "--drain") == cli.OK
    (ticket,) = eph.tickets(pool.root)
    assert ticket["state"] == eph.QUEUED and len(pool.launched) == 1


def test_a_requeue_cut_short_keeps_its_ticket(quiet, monkeypatch):
    root, panes, launched, _ = quiet
    _kill_launch(root, panes, *TASK, "it-1")
    real = eph._teardown_io
    monkeypatch.setattr(eph, "_teardown_io", _die)
    with pytest.raises(Killed):
        _st(root, "--drain")
    monkeypatch.setattr(eph, "_teardown_io", real)
    panes.job_alive = panes.exists        # the real adapter has it; without it no end is proved
    (rec,) = eph.live(root)
    assert rec["state"] == eph.ENDING and eph.tickets(root) == []
    assert _st(root, "--reap") == cli.OK
    (ticket,) = eph.tickets(root)
    assert ticket["item"] == "it-1" and eph.records(root) == []


def test_a_kick_with_an_empty_queue_still_recovers_a_dead_launch(store, monkeypatch):  # noqa: F811
    root, panes, _launched = store
    started = []
    assert eph.kick_drain(root) is False
    _kill_launch(root, panes, *TASK, "it-1")
    monkeypatch.setattr(eph.subprocess, "Popen", lambda argv, **k: started.append(argv))
    assert eph.kick_drain(root) is True and started[0][-1] == "--drain"


# --- 3: the queue wakes when the host clears ------------------------------------------

@pytest.fixture
def waiters(monkeypatch):
    started = []
    monkeypatch.setattr(queue_wake, "start", started.append)
    return started


def test_every_held_path_leaves_a_waiter_and_a_clear_one_does_not(pool, waiters):  # noqa: F811
    pool.host.cpu(67, 65)
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    assert len(waiters) == 1                     # a spawn queued under pressure
    assert _st(pool.root, "--drain") == cli.OK
    assert len(waiters) == 2                     # a drain that stopped at the guard
    assert _st(pool.root, "--reap") == cli.OK
    assert len(waiters) == 3 and pool.kicks == []
    pool.host.cpu(5, 5)
    assert _st(pool.root, "--drain") == cli.OK
    assert len(waiters) == 3 and len(pool.launched) == 1


def test_the_waiter_kicks_one_drain_when_the_pressure_clears(pool):  # noqa: F811
    pool.host.cpu(67, 65)
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        assert pool.kicks == [] and pool.launched == []
        assert queue_wake.wait(pool.root, sleep=_die) is False      # one waiter per store
        if len(naps) == 3:
            pool.host.cpu(5, 5)
    assert queue_wake.wait(pool.root, sleep=sleep) is True
    assert naps == [queue_wake.POLL_S] * 3 and pool.kicks == [pool.root]


def test_the_waiter_leaves_when_nothing_could_launch(pool):  # noqa: F811
    pool.host.cpu(67, 65)
    assert queue_wake.wait(pool.root, sleep=_die) is False           # empty queue
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    with eph.lock(pool.root):
        eph.set_pool(pool.root, actor="boss", now=time.time(), paused=True)
    assert queue_wake.wait(pool.root, sleep=_die) is False           # paused
    assert pool.kicks == []


def test_the_waiter_hands_over_after_its_limit(pool):  # noqa: F811
    pool.host.cpu(67, 65)
    assert _st(pool.root, *TASK, "it-1") == cli.OK
    now = [0]

    def sleep(_s):
        now[0] += queue_wake.MAX_WAIT_S
    assert queue_wake.wait(pool.root, sleep=sleep, clock=lambda: now[0]) is True
    assert pool.kicks == [pool.root]


# --- 1: the client may die -------------------------------------------------------------

FAKE = '''
import sys, time, pathlib
def main(argv):
    print("launching", *argv, flush=True)
    print("a note", file=sys.stderr, flush=True)
    time.sleep(float(argv[1]))
    pathlib.Path(argv[0]).write_text("launched")
    return int(argv[2])
'''


@pytest.fixture
def client(tmp_path):
    """The real client and keeper around a launcher that only sleeps."""
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "slow_launch.py").write_text(FAKE)
    root = tmp_path / ".shanty"
    root.mkdir()
    runner = tmp_path / "runner.py"
    # The keeper runs as its own process, so the launch entry is swapped there too.
    runner.write_text(
        "import sys, pathlib\nfrom shantytown import spawn_client as c\n"
        "c.ENTRY = 'import sys; from slow_launch import main; sys.exit(main(sys.argv[1:]))'\n"
        "if sys.argv[1] == 'keep':\n"
        "    c.keep(pathlib.Path(sys.argv[2]), sys.argv[3], sys.argv[4:])\n"
        "    sys.exit()\n"
        "real = c.subprocess.run\n"
        "def run(argv, **kw):\n"
        "    i = argv.index('shantytown.spawn_client')\n"
        "    return real([sys.executable, __file__, 'keep', *argv[i + 1:]], **kw)\n"
        "c.subprocess.run = run\n"
        "sys.exit(c.run(sys.argv[1], sys.argv[2:]))\n")
    env = dict(os.environ, PYTHONPATH=f"{REPO}:{fake}")
    out = tmp_path / "launched"

    def start(seconds, code=0, **kw):
        return subprocess.Popen([sys.executable, str(runner), str(root), str(out), str(seconds), str(code)],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                                start_new_session=True, **kw)
    start.root, start.out = root, out
    return start


def _until(true, seconds=20):
    end = time.monotonic() + seconds
    while not true() and time.monotonic() < end:
        time.sleep(0.05)
    return true()


def test_the_client_returns_the_launch_output_and_exit_code(client):
    p = client(0.3, code=2)
    out, err = p.communicate(timeout=30)
    assert p.returncode == 2 and out.startswith("launching") and "a note" in err
    assert client.out.read_text() == "launched"
    assert list((client.root / "ephemeral" / "launches").iterdir()) == []


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
def test_killing_the_client_and_its_group_does_not_stop_the_launch(client, sig):
    p = client(2)
    assert p.stdout.readline().startswith("launching")
    os.killpg(p.pid, sig)
    _out, err = p.communicate(timeout=10)
    assert not client.out.exists()                # it died first
    if sig == signal.SIGTERM:
        assert p.returncode == 128 + sig and "the launch goes on without it" in err
    assert _until(client.out.exists)
    (kept,) = (client.root / "ephemeral" / "launches").iterdir()
    assert _until((kept / "code").exists)


def test_a_killed_launcher_is_not_reported_as_success(client):
    p = client(60)
    assert p.stdout.readline().startswith("launching")
    launchers = subprocess.run(["pgrep", "-f", f"slow_launch.*{client.out}"],
                               capture_output=True, text=True).stdout.split()
    assert launchers
    for pid in launchers:
        os.kill(int(pid), signal.SIGKILL)
    _out, err = p.communicate(timeout=20)
    assert p.returncode == spawn_client.CANNOT_TELL and "launch process was killed" in err


def _console(monkeypatch, root, *args):
    monkeypatch.setattr(sys, "argv", ["st", "--root", str(root), "agent", "spawn", *args])
    return cli.main()


def test_only_the_real_command_detaches_and_never_for_a_job(quiet, monkeypatch):
    root, _panes, launched, _ = quiet
    handed = []
    monkeypatch.setattr(spawn_client, "run", lambda r, argv: handed.append(argv) or 0)
    assert _console(monkeypatch, root, *TASK, "it-1") == cli.OK
    assert handed[0][-1] == "it-1" and launched == []
    assert _console(monkeypatch, root, "--list") == cli.OK
    _console(monkeypatch, root, *TASK, "it-1", "--dry-run")
    # Detaching loses the process ancestry that stops a job from spawning.
    monkeypatch.setattr(cli, "_spawn_inside", lambda a, **k: "eph-task-abcdef")
    assert _console(monkeypatch, root, *TASK, "it-1") == cli.REFUSED
    assert len(handed) == 1 and launched == []
    assert _st(root, "--list") == cli.OK


def test_a_store_that_cannot_hold_the_output_launches_in_place(quiet, monkeypatch, capsys):
    root, _panes, launched, _ = quiet
    monkeypatch.setattr(spawn_client.tempfile, "mkdtemp",
                        lambda **k: (_ for _ in ()).throw(OSError("full")))
    assert _console(monkeypatch, root, *TASK, "it-1") == cli.OK
    assert len(launched) == 1 and "launching inside this command" in capsys.readouterr().err
    assert json.loads(json.dumps(eph.live(root)))[0]["state"] == eph.LIVE


def test_the_shipped_keeper_and_command_entry_work(tmp_path, monkeypatch, capfd):
    """The fixture above swaps the launcher; this runs the real entry points."""
    monkeypatch.setenv("PYTHONPATH", str(REPO))
    assert spawn_client.run(tmp_path, ["--version"]) == 0
    from shantytown import __version__
    assert __version__ in capfd.readouterr().out
    assert spawn_client.run(tmp_path, ["no-such-command"]) == 2      # argparse, passed through
    assert "no-such-command" in capfd.readouterr().err
    assert list((tmp_path / "ephemeral" / "launches").iterdir()) == []


def test_the_shipped_waiter_entry_leaves_an_empty_store(tmp_path):
    done = subprocess.run([sys.executable, "-P", "-m", "shantytown.queue_wake", str(tmp_path)],
                          env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True,
                          text=True, timeout=30)
    assert (done.returncode, done.stderr) == (0, "")


def test_output_nobody_collected_is_removed_after_a_day(tmp_path):
    base = tmp_path / "launches"
    for name in ("launch-old", "launch-new"):
        (base / name).mkdir(parents=True)
        (base / name / "keeper").touch()
    os.utime(base / "launch-old", (0, 0))
    spawn_client._prune(base, time.time())
    assert [p.name for p in base.iterdir()] == ["launch-new"]
