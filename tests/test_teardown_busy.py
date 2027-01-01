"""A supervisory pass must not wait for another process's teardown of one job.

A detached teardown removed a large temporary tree for minutes. The fleet pass
reached the same job, waited for its lock without a limit, and published no census
until the disposal was over. Every lock here is a real one, held by a real process."""
from __future__ import annotations

import subprocess
import sys
import threading
import types

import pytest

from shantytown import cli, config
from shantytown import ephemeral as eph
from shantytown.tmux import NullPanes

NOW = 1_800_000_000.0
BUSY, OTHER = "eph-task-00000a", "eph-task-00000b"
HOLD = ("import fcntl, sys\n"
        "f = open(sys.argv[1], 'w')\n"
        "fcntl.flock(f, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n")


class Owner:
    """Another process that holds one job's teardown lock."""

    def __init__(self, root, name):
        path = eph.ledger_dir(root) / f".teardown-{name}.lock"
        self.process = subprocess.Popen([sys.executable, "-c", HOLD, str(path)], text=True,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        assert self.process.stdout.readline() == "held\n"
        # A caller that waits gets the lock in the end, so a regression fails
        # `holding` below and never hangs the suite.
        self.limit = threading.Timer(8, self.process.kill)
        self.limit.start()

    @property
    def holding(self):
        return self.process.poll() is None

    def leave(self, how="exits"):
        self.limit.cancel()
        if how == "crashes":
            self.process.kill()
        self.process.communicate()


@pytest.fixture
def owner():
    held = []

    def hold(root, name=BUSY):
        held.append(Owner(root, name))
        return held[-1]
    yield hold
    for process in held:
        process.leave("crashes")


@pytest.fixture
def quiet(monkeypatch):
    """No host process scan, no drain process, no peer."""
    from shantytown import event_cleanup
    monkeypatch.setattr(event_cleanup, "in_use", lambda _p: False)
    released = []
    monkeypatch.setattr(eph, "account_slot_released", lambda *a, **k: released.append(a))
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_panes", lambda _a: NullPanes(live=set()))
    return released


def _job(root, name, state=eph.ENDING, **fields):
    req = eph.Request(job="task", item="it-1" if name == BUSY else "it-2", repo=None, pr=None)
    rec = eph.plan(req, root=root, policy=config.Ephemeral(max_agents=10), actor="boss",
                   administrator="boss", host=None, now=NOW, name=name,
                   role_of=lambda n: "administrator" if n == "boss" else None)
    rec.update(state=state, **fields)
    if state == eph.ENDING:
        rec.update(result=dict(verdict="done", summary="own result", cause="report", at=NOW),
                   ended_at=NOW)
    eph.write(root, rec)
    return rec


def _reap(root, end, **kw):
    return eph.reap(root, pane_alive=lambda _pane: False, end=end, now=NOW + 7200, **kw)


def _args(root):
    (root / "crew").mkdir(parents=True, exist_ok=True)
    return cli._parse_args(["--root", str(root), "agent", "spawn", "--reap"])


@pytest.mark.parametrize("how", ["exits", "crashes"])
def test_reap_defers_a_busy_teardown_ends_the_others_and_a_later_pass_finishes_it(
        tmp_path, owner, quiet, how):
    _job(tmp_path, BUSY)
    _job(tmp_path, OTHER, state=eph.LIVE)
    before = eph.read(tmp_path, BUSY)
    disposer, ended = owner(tmp_path), []

    def end(name, *_):
        ended.append(name)
        eph.teardown(tmp_path, name, kill_session=lambda _s: None)
    lines = _reap(tmp_path, end)
    assert disposer.holding, "the pass waited for the other teardown"
    assert ended == [OTHER]
    assert any(BUSY in line and "left to a later pass" in line for line in lines)
    assert not any(BUSY in line and "finishing" in line for line in lines)
    # Untouched: same record, slot still counted, nothing half done.
    assert eph.read(tmp_path, BUSY) == before
    assert BUSY in {r["name"] for r in eph.live(tmp_path)}

    disposer.leave(how)
    lines = _reap(tmp_path, end)
    done = eph.read(tmp_path, BUSY)
    assert ended == [OTHER, BUSY] and f"{BUSY}: finishing interrupted teardown" in lines
    assert done["state"] == eph.DONE and done["torn_down_at"] and done["result"] == before["result"]
    assert BUSY not in {r["name"] for r in eph.live(tmp_path)}
    _reap(tmp_path, end)
    assert ended == [OTHER, BUSY]


def test_tend_reaches_the_steps_after_the_reap_while_a_teardown_is_busy(
        tmp_path, owner, quiet, monkeypatch, capsys):
    from tests.test_tend import _Args
    _job(tmp_path, BUSY)
    (tmp_path / "crew").mkdir(exist_ok=True)
    disposer, reached = owner(tmp_path), []
    monkeypatch.setattr(cli, "_window_launch_gate",
                        lambda _a: reached.append(disposer.holding) or cli.REFUSED)
    assert cli._tend_once(_Args(tmp_path, backend="files")) == cli.REFUSED
    assert reached == [True]
    err = capsys.readouterr().err
    assert f"{BUSY}: another teardown" in err and "reap failed" not in err


def test_a_deferred_teardown_is_no_problem_for_the_reap_command(tmp_path, owner, quiet, capsys):
    _job(tmp_path, BUSY)
    disposer = owner(tmp_path)
    assert cli._spawn_reap(_args(tmp_path)) == cli.OK
    assert disposer.holding and "left to a later pass" in capsys.readouterr().err
    disposer.leave()
    assert cli._spawn_reap(_args(tmp_path)) == cli.OK
    assert eph.read(tmp_path, BUSY)["state"] == eph.DONE


def test_an_expired_job_with_a_busy_teardown_gets_no_second_story(tmp_path, owner, quiet):
    """Deferral comes before the result, the comment and the notice, or each
    later pass would have to guess which of them already happened."""
    rec = _job(tmp_path, BUSY, state=eph.LIVE)
    disposer = owner(tmp_path)
    assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.OK
    assert disposer.holding and eph.read(tmp_path, BUSY) == rec
    disposer.leave("crashes")
    cli._spawn_reap(_args(tmp_path), quiet=True)
    done = eph.read(tmp_path, BUSY)
    assert done["state"] == eph.DONE and done["result"]["verdict"] == "failed"
    assert len(quiet) == 1                          # the freed slot is announced once


def test_a_pending_final_check_is_deferred_too(tmp_path, owner, monkeypatch):
    from shantytown import terminal_verification
    _job(tmp_path, BUSY, state=eph.DONE)
    monkeypatch.setattr(terminal_verification, "finalized", lambda _rec: False)
    disposer, ended = owner(tmp_path), []
    _reap(tmp_path, lambda name, *_: ended.append(name))
    assert disposer.holding and ended == []
    disposer.leave()
    _reap(tmp_path, lambda name, *_: ended.append(name))
    assert ended == [BUSY]


def test_a_job_settled_since_the_listing_is_not_disposed_of_twice(tmp_path, monkeypatch):
    stale = _job(tmp_path, BUSY)
    real = eph.records
    eph.write(tmp_path, dict(stale, state=eph.DONE, torn_down_at=NOW))
    monkeypatch.setattr(eph, "records", lambda root, **kw: real(root, **kw) if kw else [stale])
    _reap(tmp_path, lambda *_: pytest.fail("disposed of a finished job"))


def test_a_busy_mailbox_job_is_left_unread_and_the_next_one_is_drained(
        tmp_path, owner, quiet, monkeypatch):
    from shantytown import job_launch
    bound = {"uid": 51001, "sha256": "a" * 64}
    for name in (BUSY, OTHER):
        _job(tmp_path, name, state=eph.LIVE, uid_binding=bound)
    monkeypatch.setattr(cli, "_panes", lambda _a: types.SimpleNamespace(exists=lambda _s: True))
    monkeypatch.setattr(cli.time, "time", lambda: NOW)
    monkeypatch.setattr(cli, "_spawn_end", lambda _a, name, *_r, **_k: ended.append(name))
    polled, ended = [], []

    def poll(_root, rec):
        polled.append(rec["name"])
        return {"version": 1, **bound, "turns": {},
                "result": {"kind": "report", "verdict": "done", "summary": "own result"}}
    monkeypatch.setattr(job_launch, "poll", poll)
    disposer = owner(tmp_path)
    assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.OK
    assert disposer.holding and polled == ended == [OTHER]
    disposer.leave("crashes")
    cli._spawn_reap(_args(tmp_path), quiet=True)
    assert BUSY in ended


def test_a_dead_launch_with_a_busy_teardown_is_queued_once_by_a_later_pass(
        tmp_path, owner, quiet, monkeypatch):
    rec = _job(tmp_path, BUSY, state=eph.LAUNCHING, launcher="0" * 32)
    monkeypatch.setattr(eph, "abandoned_ticket", lambda _root, r: dict(
        eph.ticket_for(eph.Request(job="task", item=r["item"]), harness=r["harness"], priority=1,
                       requester="boss", now=NOW), last_reason="launcher died"))
    args, disposer = _args(tmp_path), owner(tmp_path)
    (line,) = cli._spawn_recover_launches(args)
    assert disposer.holding and "not settled yet" in line
    assert eph.read(tmp_path, BUSY) == rec and eph.tickets(tmp_path) == []
    disposer.leave("crashes")
    cli._spawn_recover_launches(args)
    cli._spawn_recover_launches(args)
    assert [t["item"] for t in eph.tickets(tmp_path)] == [rec["item"]]


@pytest.mark.parametrize("how", ["exits", "crashes"])
def test_a_teardown_outside_the_pass_still_waits_for_the_owner(tmp_path, owner, quiet, how):
    _job(tmp_path, BUSY)
    disposer, done = owner(tmp_path), []
    worker = threading.Thread(daemon=True, target=lambda: done.append(
        eph.teardown(tmp_path, BUSY, kill_session=lambda _s: None)))
    worker.start()
    worker.join(0.5)
    assert worker.is_alive() and done == [] and eph.read(tmp_path, BUSY)["state"] == eph.ENDING
    disposer.leave(how)
    worker.join(20)
    assert [r["state"] for r in done] == [eph.DONE]


@pytest.mark.parametrize("bound", [False, True])
def test_an_unsafe_lock_file_fails_its_own_job_and_not_the_pass(
        tmp_path, quiet, monkeypatch, capsys, bound):
    """It is no busy teardown: that would be deferred for ever and reported as fine."""
    from shantytown import job_launch
    binding = {"uid_binding": {"uid": 51001, "sha256": "a" * 64}} if bound else {}
    _job(tmp_path, BUSY, state=eph.LIVE if bound else eph.ENDING, **binding)
    _job(tmp_path, OTHER, state=eph.LIVE)
    monkeypatch.setattr(job_launch, "poll", lambda *_: pytest.fail("read an unclaimed mailbox"))
    lock = eph.ledger_dir(tmp_path) / f".teardown-{BUSY}.lock"
    lock.write_text("")
    (tmp_path / "second-link").hardlink_to(lock)
    assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.CANNOT_TELL
    err = capsys.readouterr().err
    assert BUSY in err and "left to a later pass" not in err
    assert eph.read(tmp_path, BUSY)["state"] != eph.DONE
    assert eph.read(tmp_path, OTHER)["state"] == eph.DONE


def test_a_claim_covers_one_job_and_ends_with_its_block(tmp_path, owner, quiet):
    _job(tmp_path, BUSY)
    with eph.claim_teardown(tmp_path, BUSY):
        assert eph.teardown(tmp_path, BUSY, kill_session=lambda _s: None)["state"] == eph.DONE
        disposer = owner(tmp_path, OTHER)
        with pytest.raises(eph.TeardownBusy), eph.claim_teardown(tmp_path, OTHER):
            pytest.fail("claimed a lock that another process holds")
    assert disposer.holding
    owner(tmp_path, BUSY)
    with pytest.raises(eph.TeardownBusy), eph.claim_teardown(tmp_path, BUSY):
        pytest.fail("kept the claim after its block")
