"""A supervisory pass must not wait for another process's teardown of one job.

A detached teardown once ran for minutes. The fleet pass
reached the same job, waited for its lock without a limit, and published no census
until the disposal was over. Every lock here is a real one, held by a real process."""
from __future__ import annotations

import contextlib
import fcntl
import os
import subprocess
import sys
import threading
import types

import pytest

from shantytown import cli, config
from shantytown import ephemeral as eph
from shantytown.files import FilesTracker
from shantytown.tmux import NullPanes

from test_result_delivery import board  # noqa: F401

NOW = 1_800_000_000.0
BUSY, OTHER = "eph-task-00000a", "eph-task-00000b"
BEFORE = "eph-task-000009"      # listed ahead of BUSY, as OTHER is behind it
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
    req = eph.Request(job="task", item=f"it-{name[-1]}", repo=None, pr=None)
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


def _list_as(monkeypatch, root, rec):
    """The pass lists this job as it was before something changed its record."""
    real, path = eph._hot_records, eph.record_path(root, rec["name"])

    def hot(where, ended):
        for row in real(where, ended):
            yield (path, rec, None) if row[0] == path and not ended else row
    monkeypatch.setattr(eph, "_hot_records", hot)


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


def test_a_whole_tend_pass_publishes_its_census_while_a_teardown_is_busy(
        tmp_path, owner, quiet, monkeypatch):
    _job(tmp_path, BUSY)
    (tmp_path / "crew").mkdir(exist_ok=True)
    (tmp_path / "shantytown.toml").write_text(
        f'[velocity]\ncensus = "{tmp_path / "census.json"}"\nrepos = ["example.invalid/o/r"]\n')
    disposer, census = owner(tmp_path), []
    monkeypatch.setattr(cli, "Tmux", lambda *_a, **_k: NullPanes())
    monkeypatch.setattr(cli, "runs_fleet_sweeps", lambda *_a, **_k: True)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")     # no tracker program of this host
    monkeypatch.setattr(cli, "_crew_velocity",
                        lambda *_a, **_k: census.append(disposer.holding) or "stub")
    from tests.test_tend import _Args
    cli._tend_once(_Args(tmp_path, backend="files"))
    assert census == [True]
    assert eph.read(tmp_path, BUSY)["state"] == eph.ENDING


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
    eph.write(tmp_path, dict(stale, state=eph.DONE, torn_down_at=NOW))
    _list_as(monkeypatch, tmp_path, stale)
    _reap(tmp_path, lambda *_: pytest.fail("disposed of a finished job"))


def test_a_record_spoiled_since_the_listing_fails_its_own_job_and_not_the_pass(
        tmp_path, quiet, monkeypatch, capsys):
    """The look after the claim must not be the one place where a bad record ends the pass."""
    spoiled, _other = _job(tmp_path, BUSY), _job(tmp_path, OTHER, state=eph.LIVE)
    path = eph.record_path(tmp_path, BUSY)
    path.write_text("{")
    _list_as(monkeypatch, tmp_path, spoiled)
    assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.CANNOT_TELL
    err = capsys.readouterr().err
    assert f"{BUSY}: termination unproven" in err and "Recovery: an administrator" in err
    assert path.read_text() == "{"
    assert eph.read(tmp_path, OTHER)["state"] == eph.DONE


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


@pytest.mark.parametrize("in_pass", [False, True])
def test_a_claimed_teardown_deletes_files_only_after_the_lock_is_free(
        tmp_path, quiet, monkeypatch, in_pass):
    """A queue drain settles a dead launch too, and it is no reap pass: the files
    would go under the claim, and a stop of that job would wait for all of them."""
    from shantytown import discard
    rec = _job(tmp_path, BUSY, workspace=str(tmp_path / "gone"))
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(eph, "JOB_TMP_PARENT", tmp_path / "tmp")
    eph.make_job_tmpdir(rec)
    (eph.job_tmpdir(rec) / "file").write_text("x")
    real, seen = discard.drain, []

    def drain(root, **kw):
        # Recorded, not raised: a teardown never fails on its late deletion.
        with eph._lock_file(root, f".teardown-{BUSY}.lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
            except BlockingIOError:
                seen.append("held")
        return real(root, **kw)
    monkeypatch.setattr(discard, "drain", drain)
    with eph.reap_pass() if in_pass else contextlib.nullcontext():
        with eph.claim_teardown(tmp_path, BUSY):
            eph.teardown(tmp_path, BUSY, kill_session=lambda _s: None)
            assert seen == [] and not eph.job_tmpdir(rec).exists()
    assert seen == ([] if in_pass else ["free"])
    assert len(list((tmp_path / "cleanup" / "discards").glob("*.json"))) == in_pass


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


def _unsafe_lock(root, kind):
    """BUSY's lock path as no teardown may use it, and what must still be there after."""
    lock, target = eph.ledger_dir(root) / f".teardown-{BUSY}.lock", root / "target"
    target.write_text("not a lock")
    if kind == "hard link":
        lock.hardlink_to(target)
    elif kind == "symlink":
        lock.symlink_to(target)
    elif kind == "dangling symlink":
        lock.symlink_to(root / "missing")
    elif kind == "directory":
        lock.mkdir()
    elif kind == "pipe":
        os.mkfifo(lock)
    else:
        if os.geteuid() == 0:
            pytest.skip("root may write a read-only file")
        lock.write_text("")
        lock.chmod(0o400)

    def state():
        meta = lock.lstat()
        return (meta.st_ino, meta.st_mode, meta.st_nlink, target.read_text(),
                (root / "missing").exists(), lock.is_symlink() and os.readlink(lock))
    return lock, state


UNSAFE = ["hard link", "symlink", "dangling symlink", "directory", "pipe", "not writable"]


@pytest.fixture
def finished(monkeypatch):
    """The name of each job whose teardown went through, once per teardown."""
    real, names = eph.teardown, []

    def teardown(root, name, **kw):
        rec = real(root, name, **kw)
        names.append(name)
        return rec
    monkeypatch.setattr(eph, "teardown", teardown)
    return names


@pytest.fixture
def items(tmp_path):
    """The items of these jobs, on the board of this root. A job's result goes to its item,
    and a pass that cannot read the item says so."""
    tracker = FilesTracker(tmp_path / "items")
    for name in (BEFORE, BUSY, OTHER):
        tracker.update(f"it-{name[-1]}", title="work", status="open")


@pytest.mark.parametrize("kind", UNSAFE)
@pytest.mark.parametrize("state", [eph.ENDING, eph.LIVE])
def test_an_unsafe_lock_file_fails_its_own_job_and_not_the_pass(
        tmp_path, quiet, finished, items, capsys, state, kind):
    """It is no busy teardown: that would be deferred for ever and reported as fine."""
    _job(tmp_path, BEFORE, state=eph.LIVE)
    _job(tmp_path, BUSY, state=state)
    _job(tmp_path, OTHER, state=eph.LIVE)
    lock, now = _unsafe_lock(tmp_path, kind)
    before = now()
    for _pass in range(2):          # the second one tries it again, and only it
        assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.CANNOT_TELL
        err = capsys.readouterr().err
        (why,) = [line for line in err.splitlines() if "lane retained" in line]
        assert BUSY in why and "UNKNOWN" in why and str(lock) in why
        assert f"{BUSY}: termination unproven; retained" in err
        assert "left to a later pass" not in err
        assert finished == [BEFORE, OTHER]
        assert now() == before, "the unsafe lock path was followed or changed"
        assert eph.read(tmp_path, BUSY)["state"] == eph.ENDING
        assert BUSY in {r["name"] for r in eph.live(tmp_path)}      # the slot still counts
    # Only a person clears the path. The next pass then finishes the job, once.
    lock.rmdir() if kind == "directory" else lock.unlink()
    for _pass in range(2):
        assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.OK
    assert finished == [BEFORE, OTHER, BUSY]
    assert eph.read(tmp_path, BUSY)["state"] == eph.DONE


@pytest.mark.parametrize("cleared_first", ["lock", "board"])
@pytest.mark.parametrize("away", ["one item", "whole board"])
@pytest.mark.parametrize("state", [eph.ENDING, eph.LIVE])
@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_an_unsafe_lock_and_an_unproven_result_are_each_named_in_one_pass(
        tmp_path, quiet, finished, board, capsys, kind, state, away, cleared_first):  # noqa: F811
    """One is about the cleanup and one about the board. Repairing either must leave the other visible."""
    jobs = [_job(tmp_path, BEFORE, state=eph.LIVE), _job(tmp_path, BUSY, state=state),
            _job(tmp_path, OTHER, state=eph.LIVE)]
    for rec in jobs:
        board.put(rec["item"])
    lock, now = _unsafe_lock(tmp_path, kind)
    before = now()
    hidden = board.rows.pop("it-b") if away == "one item" else None
    board.away = away == "whole board"
    # A job listed here as ENDING ended under a version that asked for no delivery.
    asked = [BEFORE, OTHER] + [BUSY] * (state == eph.LIVE)

    def reap():
        code = cli._spawn_reap(_args(tmp_path), quiet=True)
        lines = capsys.readouterr().err.splitlines()
        named = {what: sorted(name for line in lines if what in line for name in (BEFORE, BUSY, OTHER)
                              if name in line) for what in ("lane retained", "result not proven")}
        assert not any("lane retained" in line and "result not proven" in line for line in lines)
        return code, named["lane retained"], named["result not proven"]

    unproven = sorted(asked) if board.away else [OTHER]
    for _pass in range(2):
        assert reap() == (cli.CANNOT_TELL, [BUSY], unproven)
        assert finished == [BEFORE, OTHER] and now() == before
        assert eph.read(tmp_path, BUSY)["state"] == eph.ENDING

    def clear_lock():
        lock.rmdir() if kind == "directory" else lock.unlink()

    def answer():
        board.away = False
        board.rows.update({"it-b": hidden} if hidden else {})
    first, second = (clear_lock, answer) if cleared_first == "lock" else (answer, clear_lock)
    first()
    assert reap() == (cli.CANNOT_TELL, *(([], unproven) if cleared_first == "lock" else ([BUSY], [])))
    second()
    for _pass in range(2):
        assert reap() == (cli.OK, [], [])
    assert finished == [BEFORE, OTHER, BUSY]
    assert sorted(child["parent"] for child in board.evidence()) == sorted(f"it-{name[-1]}" for name in asked)
    for name in asked:
        assert len(board.told(f"it-{name[-1]}")) == 1
        assert eph.read(tmp_path, name)["report_evidence"]["state"] == "posted"


@pytest.mark.parametrize("kind", UNSAFE)
def test_an_unsafe_lock_file_leaves_its_mailbox_unread_and_the_next_one_is_drained(
        tmp_path, quiet, monkeypatch, capsys, kind):
    from shantytown import job_launch
    bound = {"uid": 51001, "sha256": "a" * 64}
    for name in (BEFORE, BUSY, OTHER):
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
    lock, now = _unsafe_lock(tmp_path, kind)
    before = now()
    assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.CANNOT_TELL
    (why,) = [line for line in capsys.readouterr().err.splitlines() if "mailbox" in line]
    assert BUSY in why and "UNKNOWN" in why and str(lock) in why
    assert polled == ended == [BEFORE, OTHER] and now() == before


@pytest.mark.parametrize("kind", UNSAFE)
def test_a_dead_launch_with_an_unsafe_lock_file_is_named_and_the_next_one_is_queued(
        tmp_path, quiet, monkeypatch, kind):
    for name in (BEFORE, BUSY, OTHER):
        _job(tmp_path, name, state=eph.LAUNCHING, launcher="0" * 32)
    monkeypatch.setattr(eph, "abandoned_ticket", lambda _root, r: dict(
        eph.ticket_for(eph.Request(job="task", item=r["item"]), harness=r["harness"], priority=1,
                       requester="boss", now=NOW), last_reason="launcher died"))
    kept = eph.read(tmp_path, BUSY)
    lock, now = _unsafe_lock(tmp_path, kind)
    before = now()
    lines = cli._spawn_recover_launches(_args(tmp_path))
    (why,) = [line for line in lines if "not settled yet" in line]
    assert BUSY in why and str(lock) in why
    assert sorted(t["item"] for t in eph.tickets(tmp_path)) == ["it-9", "it-b"]
    assert eph.read(tmp_path, BUSY) == kept and now() == before


def test_tend_reaches_the_steps_after_the_reap_with_an_unsafe_lock_file(
        tmp_path, quiet, monkeypatch, capsys):
    from tests.test_tend import _Args
    _job(tmp_path, BUSY)
    (tmp_path / "crew").mkdir(exist_ok=True)
    lock, _now = _unsafe_lock(tmp_path, "symlink")
    monkeypatch.setattr(cli, "_window_launch_gate", lambda _a: cli.REFUSED)
    assert cli._tend_once(_Args(tmp_path, backend="files")) == cli.REFUSED
    err = capsys.readouterr().err
    assert str(lock) in err and "reap failed" not in err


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
