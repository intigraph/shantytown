"""What a job start reads before it has its slot: once, side by side, never stale.

The checks before the slot took about 30 s on a busy host. Most of it was the job
ledger, parsed again for each question. These tests hold the two sides together:
the reads stay few, and every check whose read moved can still say no.
"""
import contextlib
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, config, ephemeral as eph, fleet_governor as fg
from test_ephemeral import _task, _two_slots, store  # noqa: F401 (fixture)


@pytest.fixture
def settled(monkeypatch):
    """Files written by the test count as old enough to be kept."""
    monkeypatch.setattr(eph, "_STAMP_SETTLES_NS", -10**18)


@pytest.fixture
def parsed(monkeypatch):
    """The name of every hot record file that is opened, in order."""
    opened, real = [], eph._open_record

    def counting(root, path):
        if path.parent == eph.ledger_dir(root):
            opened.append(path.stem)
        return real(root, path)

    monkeypatch.setattr(eph, "_open_record", counting)
    return opened


def _job(root, name, item="it-old", state=eph.DONE, **fields):
    rec = dict(name=name, job="task", item=item, repo="o/n", state=state, harness="claude",
               spawned_at=1.0, **fields)
    eph.write(root, rec)
    return rec


def _done(root, name, item, verdict, **fields):
    return _job(root, name, item, ended_at=time.time() - 60,
                result=dict(verdict=verdict, cause="report", summary="nothing left"), **fields)


# --- the ledger ---------------------------------------------------------------

def test_a_record_is_parsed_once_for_many_questions(tmp_path, settled, parsed):
    for i in range(5):
        _job(tmp_path, f"eph-task-old{i}")
    _job(tmp_path, "eph-task-live", "it-1", eph.LIVE)
    with eph.parse_once():
        del parsed[:]
        assert eph.task_holders(tmp_path, "it-1") == ["eph-task-live (live)"]
        assert [r["name"] for r in eph.live(tmp_path)] == ["eph-task-live"]
        assert eph.landed_result(tmp_path, "it-old", time.time()) is None
        assert len(eph.records(tmp_path)) == 6
    assert sorted(parsed) == sorted(set(parsed)) and len(parsed) == 6
    eph.live(tmp_path)
    assert len(parsed) == 12, "outside the block nothing is kept"


@pytest.mark.parametrize("change", ["replaced", "in place", "removed", "added", "damaged"])
def test_a_changed_ledger_is_seen_at_the_next_question(tmp_path, settled, change):
    _job(tmp_path, "eph-task-aaa", "it-1", eph.LIVE)
    path = eph.record_path(tmp_path, "eph-task-aaa")
    if change == "in place":
        # settled disables the same-tick safeguard and live and done have equal length.
        os.utime(path, (1, 1))
    with eph.parse_once():
        assert eph.task_holders(tmp_path, "it-1") == ["eph-task-aaa (live)"]
        if change == "replaced":
            _job(tmp_path, "eph-task-aaa", "it-1", eph.DONE)
        elif change == "in place":
            path.write_text(path.read_text().replace('"live"', '"done"'))
        elif change == "removed":
            path.unlink()
        elif change == "damaged":
            path.write_text("{")
        else:
            _job(tmp_path, "eph-task-bbb", "it-1", eph.LAUNCHING)
        expected = (["eph-task-aaa (live)", "eph-task-bbb (launching)"] if change == "added" else [])
        assert eph.task_holders(tmp_path, "it-1") == expected


def test_a_file_written_just_now_is_not_kept(tmp_path, parsed):
    # Two writes inside one clock tick can carry the same stamp.
    _job(tmp_path, "eph-task-aaa", "it-1", eph.LIVE)
    with eph.parse_once():
        eph.live(tmp_path)
        del parsed[:]
        eph.live(tmp_path)
    assert parsed == ["eph-task-aaa"]


def test_a_caller_cannot_change_what_the_next_one_reads(tmp_path, settled):
    _job(tmp_path, "eph-task-aaa", "it-1", eph.LIVE, worktrees=[{"workspace": "/w"}])
    with eph.parse_once():
        rec, = eph.live(tmp_path)
        rec["state"] = eph.DONE
        rec["worktrees"].clear()
        again, = eph.live(tmp_path)
    assert again["state"] == eph.LIVE and again["worktrees"] == [{"workspace": "/w"}]


def test_damage_is_reported_the_same_way_inside_the_block(tmp_path, settled):
    _job(tmp_path, "eph-task-aaa", "it-1", eph.LIVE)
    eph.record_path(tmp_path, "eph-task-bad").write_text("{")
    (eph.ledger_dir(tmp_path) / "eph-task-link.json").symlink_to(tmp_path / "elsewhere")
    for block in (eph.parse_once, contextlib.nullcontext):
        with block():
            lost = []
            assert [r["name"] for r in eph.records(tmp_path, unreadable=lost)] == ["eph-task-aaa"]
            assert lost == ["eph-task-bad", "eph-task-link"]
            with pytest.raises(ValueError):
                eph.records(tmp_path, strict=True)
    with eph.parse_once():
        assert eph.records(tmp_path / "no-such-root") == []


@pytest.mark.parametrize("block", [eph.parse_once, contextlib.nullcontext])
@pytest.mark.parametrize("include_archive", [False, True])
def test_a_list_name_does_not_hide_a_live_job(tmp_path, settled, block, include_archive):
    job = _job(tmp_path, "eph-task-live", "it-1", eph.LIVE)
    eph.record_path(tmp_path, "eph-task-bad").write_text('{"name": []}')
    with block():
        assert job in eph.records(tmp_path, include_archive=include_archive)
        assert eph.live(tmp_path) == [job]


def test_an_archived_twin_never_stands_in_for_a_hot_record(tmp_path, settled):
    _job(tmp_path, "eph-task-aaa", "it-2", eph.LIVE)
    month = eph.ledger_dir(tmp_path) / "archive" / "2026-01"
    month.mkdir(parents=True)
    (month / "eph-task-aaa.json").write_text(json.dumps(dict(name="eph-task-aaa", item="it-1")))
    with eph.parse_once():
        assert eph.records(tmp_path, include_archive=True,
                           only=lambda r: r.get("item") == "it-1") == []


def test_a_whole_start_parses_each_ended_record_once(store, monkeypatch, settled, parsed):
    root, _panes, launched = store
    for i in range(6):
        _job(root, f"eph-task-old{i}")
    del parsed[:]
    assert _task(root, "it-1") == cli.OK and len(launched) == 1
    counts = {name: parsed.count(name) for name in parsed if name.startswith("eph-task-old")}
    assert counts == {f"eph-task-old{i}": 1 for i in range(6)}


# --- each ledger check still refuses, on a change made after the first read ------

@pytest.mark.parametrize("check,words", [
    ("cap", "over cap"), ("holder", "already has a task job"),
    ("landed", "published nothing"), ("unmerged", "pushed only branch"),
    ("blocked", "verdict blocked")])
def test_a_ledger_check_sees_a_job_that_appears_during_the_start(
        store, monkeypatch, capsys, settled, check, words):
    root, _panes, launched = store
    if check != "cap":
        _two_slots(root)
    monkeypatch.setattr(eph, "kick_drain", lambda r: None)
    _job(root, "eph-task-old")

    def appear():
        if check == "cap":
            _job(root, "eph-task-new", "it-9", eph.LIVE)
        elif check == "holder":
            _job(root, "eph-task-new", "it-1", eph.LIVE)
        elif check == "landed":
            _done(root, "eph-task-new", "it-1", "done")
        elif check == "unmerged":
            _done(root, "eph-task-new", "it-1", "done", publication=dict(
                verified=True, branch="wt/eph-task-new", head="b" * 40))
        else:
            _done(root, "eph-task-new", "it-1", "blocked")

    real, seen = cli._spawn_forge_refusal, []

    def after_first_read(req):
        # The start has read the ledger by now: it proved that no job runs it.
        seen.append(eph._PARSED.get())
        appear()
        return real(req)

    monkeypatch.setattr(cli, "_spawn_forge_refusal", after_first_read)
    capsys.readouterr()
    rc = _task(root, "it-1")
    said = "".join(capsys.readouterr())
    assert seen[0], "the first read did not go through the shared parse"
    assert not launched and words in said
    # Over the cap waits in the queue; the others refuse the start.
    assert (rc, len(eph.tickets(root))) == ((cli.OK, 1) if check == "cap" else (cli.REFUSED, 0))


# --- the census ---------------------------------------------------------------

PEER = '[host]\nname = "desktop"\nadmission_owner = "desktop"\n' \
       '[host.peers.laptop]\nssh = "user@example.test"\nroot = "/remote"\n'


def _with_peer(root, monkeypatch, collect):
    path = root / "shantytown.toml"
    path.write_text(path.read_text() + "\n" + PEER)
    monkeypatch.setattr(fg, "collect", collect)
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda a, card: "")


def _peer_census(root, tmp_path, item):
    peer = tmp_path / "laptop"
    peer.mkdir(exist_ok=True)
    _job(peer, "eph-task-peer", item, eph.LIVE)
    return fg.snapshot("laptop", {}, [], hosts=["desktop", "laptop"],
                       admission_owner="desktop", root=peer)


def test_balance_only_census_runs_while_the_forge_answers(store, tmp_path, monkeypatch):
    root, _panes, launched = store
    collecting, calls = threading.Event(), []

    def collect(peers):
        calls.append(sorted(peers))
        collecting.set()
        return [(_peer_census(root, tmp_path, "it-other"), "")]

    def forge(*args):
        assert collecting.wait(20), "the forge was asked before the census had started"
        raise RuntimeError("offline fixture")

    _with_peer(root, monkeypatch, collect)
    monkeypatch.setattr(cli, "_gh_json", forge)
    assert _task(root, "it-1", "--despite-live", "parallel slice") == cli.OK and len(launched) == 1
    assert calls == [["laptop"]], "one start asks its peers once"


def test_peer_takes_item_while_forge_answers(store, tmp_path, monkeypatch, capsys):
    root, _panes, launched = store
    holding = False
    start = cli._spawn_start_census

    def collect(peers):
        return [(_peer_census(root, tmp_path, "it-1" if holding else "it-other"), "")]

    def finish_early_read(*args):
        # Force the schedule where any speculative read finishes before the forge.
        started = start(*args)
        if started is not None:
            started.result()
        return started

    def forge(*args):
        nonlocal holding
        holding = True
        raise RuntimeError("offline fixture")

    _with_peer(root, monkeypatch, collect)
    monkeypatch.setattr(cli, "_spawn_start_census", finish_early_read)
    monkeypatch.setattr(cli, "_gh_json", forge)
    assert _task(root, "it-1") == cli.REFUSED
    assert "laptop eph-task-peer (live)" in capsys.readouterr().err
    assert not launched and not eph.records(root) and not eph.tickets(root)


def test_an_item_a_peer_holds_is_still_refused(store, tmp_path, monkeypatch, capsys):
    root, _panes, launched = store
    _with_peer(root, monkeypatch, lambda peers: [(_peer_census(root, tmp_path, "it-1"), "")])
    capsys.readouterr()
    assert _task(root, "it-1") == cli.REFUSED
    assert "laptop eph-task-peer (live)" in capsys.readouterr().err
    assert not launched and not eph.live(root) and not eph.tickets(root)


def test_a_failed_holder_census_is_reported_and_retried_for_balance(store, monkeypatch, capsys):
    root, _panes, launched = store
    calls = []

    def collect(peers):
        calls.append(1)
        raise OSError("no route")

    _with_peer(root, monkeypatch, collect)
    capsys.readouterr()
    assert _task(root, "it-1") == cli.OK and len(launched) == 1
    assert "peer census could not be built (OSError)" in capsys.readouterr().err
    assert len(calls) >= 2


@pytest.mark.parametrize("job,harness,despite,early", [
    ("task", None, None, False), ("task", "claude", None, False), ("triage", None, None, False),
    ("task", None, "parallel slice", True), ("review", None, None, True),
    # These read no census before the slot, so an early one would only be older.
    ("task", "claude", "a parallel slice", False), ("review", "claude", None, False),
    ("review", "opencode", None, False)])
def test_only_balance_without_a_holder_check_starts_the_census_early(
        monkeypatch, job, harness, despite, early):
    done = threading.Event()
    monkeypatch.setattr(cli, "_governors", lambda a: done.set())
    cfg = SimpleNamespace(host_peers={"laptop": object()}, ephemeral=config.Ephemeral())
    a = SimpleNamespace(despite_live=despite)
    req = eph.Request(job=job, item="it-1", harness=harness, repo="o/n", pr=7)
    started = cli._spawn_start_census(a, req, cfg)
    assert (started is not None) == early
    if early:
        started.result()
        assert done.is_set()
    assert cli._spawn_start_census(a, req, SimpleNamespace(
        host_peers={}, ephemeral=cfg.ephemeral)) is None


def test_two_lanes_share_one_count_and_the_job_itself_counts_again(monkeypatch):
    cfg = SimpleNamespace(accounts={}, host_name="desktop", governor=None)
    running, reads = {"base": 0}, []

    def count(*args):
        reads.append(1)
        return dict(running)

    verdict = SimpleNamespace(excludes=lambda *a: "", max_agents=1, admits=lambda *a: "")
    governor = SimpleNamespace(evaluate=lambda persist: verdict)
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda a, card: "")
    monkeypatch.setattr(cli, "_governors", lambda a: (cfg, {"base": governor}))
    monkeypatch.setattr(cli, "_governor_for", lambda *a: ("base", governor, None))
    monkeypatch.setattr(cli, "_catalog", lambda a: None)
    monkeypatch.setattr(cli, "_panes", lambda a: None)
    monkeypatch.setattr(cli, "_registry", lambda a: SimpleNamespace(
        all=lambda: SimpleNamespace(exact=list)))
    monkeypatch.setattr(cli, "_live_by_governor", count)
    a = SimpleNamespace(root=".", _spawn_candidate_record=None)
    admits = cli._spawn_admits(a, cfg, "boss")
    assert admits("claude") and admits("codex") and len(reads) == 1
    # Another job took the lane since. The reserved job must find that out.
    running["base"] = 1
    a._spawn_candidate_record = {"job": "task", "name": "eph-task-new"}
    refusal = cli._spawn_governor_refusal(a, SimpleNamespace(name="eph-task-new"))
    assert isinstance(refusal, fg.CapacityWait) and len(reads) == 2


def test_a_census_keeps_the_card_order_and_an_unreadable_pane_fails_it():
    def slow_first(card):
        time.sleep(0.05 if card == 0 else 0)
        return card
    assert cli._each_pane(slow_first, range(20)) == list(range(20))

    def broken(card):
        if card == 7:
            raise OSError("pane unreadable")
        return card
    with pytest.raises(OSError, match="pane unreadable"):
        cli._each_pane(broken, range(20))


# --- the forge's repository row -------------------------------------------------

def _github(row, seen, *, conclusion="SUCCESS"):
    from test_ephemeral import BASE

    def api(*args):
        seen.append(args[0])
        if args[0] == "repos/o/n":
            if isinstance(row, Exception):
                raise row
            return row
        if args[0] == "repos/o/n/commits/main":
            return {"sha": BASE}
        raise RuntimeError("offline fixture")
    return api


ROW = dict(full_name="o/n", default_branch="main", private=True, visibility="private",
           archived=False, permissions=dict(push=True))


def test_one_start_reads_the_repository_row_once(store, monkeypatch):
    root, _panes, launched = store
    seen = []
    monkeypatch.setattr(cli, "_gh_json", _github(ROW, seen))
    assert _task(root, "it-1") == cli.OK and len(launched) == 1
    assert seen.count("repos/o/n") == 1 and "repos/o/n/commits/main" in seen


def test_an_archived_repository_is_still_refused(store, monkeypatch, capsys):
    root, _panes, launched = store
    monkeypatch.setattr(cli, "_gh_json", _github(dict(ROW, archived=True), []))
    capsys.readouterr()
    assert _task(root, "it-1") == cli.REFUSED
    assert "archived or a read-only mirror" in capsys.readouterr().err and not launched


def test_a_failed_row_is_not_kept(store, monkeypatch, capsys):
    root, _panes, launched = store
    seen = []
    monkeypatch.setattr(cli, "_gh_json", _github(RuntimeError("503"), seen))
    capsys.readouterr()
    assert _task(root, "it-1") == cli.OK and len(launched) == 1
    said = capsys.readouterr().err
    assert seen.count("repos/o/n") == 3
    assert "could not confirm" in said and "base CI UNKNOWN" in said
