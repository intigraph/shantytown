"""stop_policy with a job pool: what blocks a stop, and what does not.

A free crew agent used to block the administrator's stop although the pool
starts the ready work there. And four readings erred: a reopened item stayed
held by the job that had finished it, a queued ticket that cannot launch counted
as taking the free slot, a blocked report was judged by the age of the census,
and rank 2a never saw the parents that only its own board rows name.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from shantytown import config, disk, ephemeral as eph, feed_check, fleet_governor as fg
from shantytown import job_item_status, peer_items
from shantytown import stop_policy as sp

from test_stop_policy_p0_after_queue import _ended, _record_census, _slots, _two_hosts
from test_stop_policy_p0_plate import _Events, _Reg, _gate
from test_stop_policy_p0_plate import _row as _plate_row

POOL = "[ephemeral]\nmax_agents = {size}\nunattended = false\n"


def _row(n, **kw):
    return dict(_plate_row(n, **kw), id=f"item-{n}")


def _deployment(root, toml=POOL.format(size=2)):
    (root / "crew").mkdir(exist_ok=True)
    (root / "crew" / "boss.json").write_text(json.dumps({"role": "administrator"}))
    (root / "shantytown.toml").write_text(toml)


def _board(monkeypatch, rows, *, free=("worker",)):
    """The real reads over a board of `rows`, with `free` crew agents idle."""
    monkeypatch.setattr(sp, "_load_per_core", lambda: 0.0)
    monkeypatch.setattr(feed_check, "free_feedable_workers", lambda *a, **k: list(free))
    monkeypatch.setattr(feed_check, "queue_state", lambda *a, **k: (list(rows), []))
    monkeypatch.setattr(feed_check, "worker_governor_admissions",
                        lambda *a: {w: lambda item: "" for w in free})
    monkeypatch.setattr(feed_check, "governor_admits", lambda root: None)


def _gather(root, **kw):
    return sp.gather(root, "boss", reg=_Reg(), panes=object(), runtime=object(),
                     events=_Events(), **kw)


def _live(root, n, **extra):
    name = f"eph-task-00000{n}"
    eph.write(root, dict(name=name, item=f"job-{n}", state=eph.LIVE, job=extra.pop("job", "task"),
                         repo="example/repo", harness="claude", **extra))


def _ticket(root, n, **extra):
    eph.enqueue(root, dict(dict(id=f"q-{n:012d}", item=f"queued-{n}", job="task",
                                repo="example/repo", state=eph.QUEUED, harness="claude",
                                enqueued_at=time.time() - 60), **extra))


def _stop(root, capsys):
    """One real stop. Returns (block reason or '', the stderr lines)."""
    assert sp.run(root, "boss", reg=_Reg(), panes=object(), runtime=object(),
                  events=_Events()) == 0
    got = capsys.readouterr()
    out = got.out.strip()
    return (json.loads(out)["reason"] if out else ""), got.err


READY = [dict(_row(n), priority=2) for n in (1, 2, 3)]


# --- the rule: a free slot AND nothing that will take it ----------------------

def test_a_free_slot_and_an_empty_queue_block(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path)
    _board(monkeypatch, READY)
    reason, _ = _stop(tmp_path, capsys)
    assert "job pool has 2 free slot(s)" in reason
    assert "3 dispatchable item(s) (item-1, item-2, item-3)" in reason
    # The crew agent is no part of it, and the same state does not block twice.
    assert "feedable" not in reason
    assert _stop(tmp_path, capsys)[0] == ""


def test_an_idle_pool_blocks_without_any_free_crew(tmp_path, monkeypatch, capsys):
    """The slot is what is idle. Busy crew used to hide it."""
    _deployment(tmp_path)
    _board(monkeypatch, READY, free=())
    assert "3 dispatchable item(s)" in _stop(tmp_path, capsys)[0]


def test_a_full_pool_allows_and_says_how_many(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path)
    _board(monkeypatch, READY)
    _live(tmp_path, 1), _live(tmp_path, 2)
    for n in range(1, 4):
        _ticket(tmp_path, n)
    reason, err = _stop(tmp_path, capsys)
    assert reason == ""
    (line,) = [ln for ln in err.splitlines() if "ALLOW" in ln]
    assert f"ALLOW ({sp.BY_POOL})" in line
    assert "Job pool full: 2 of 2 slot(s) in use, 3 ticket(s) queued" in line


def test_one_ticket_leaves_two_of_three_slots(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path, POOL.format(size=3))
    _board(monkeypatch, [*READY, _row(9)])
    _ticket(tmp_path, 1)
    inp = _gather(tmp_path)
    assert inp.pool.startable == inp.pool.ordinary == 2
    assert inp.capacity.spawnable_slots == 2
    assert "job pool has 2 free slot(s)" in _stop(tmp_path, capsys)[0]


def test_four_tickets_take_the_last_slot(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path)
    _live(tmp_path, 1)
    _board(monkeypatch, [*READY, _row(9)])
    for n in range(4):
        _ticket(tmp_path, n)
    reason, err = _stop(tmp_path, capsys)
    assert not reason and "1 free slot(s) and 4 ticket(s) queued, 1 can launch now" in err


@pytest.mark.parametrize("automatic, remaining", [(False, 2), (True, 1)])
def test_shared_harness_room_is_used_once(tmp_path, monkeypatch, automatic, remaining):
    _deployment(tmp_path, POOL.format(size=3) +
                "[ephemeral.max_agents_by_harness]\nclaude = 1\ncodex = 2\n")
    _board(monkeypatch, READY)
    for n in (1, 2):
        _ticket(tmp_path, n, auto_harness=automatic)
    before = eph.tickets(tmp_path)
    assert _gather(tmp_path).pool.startable == remaining
    assert eph.tickets(tmp_path) == before


@pytest.mark.parametrize("priority, ordinary", [(0, 1), (2, 0)])
def test_queued_priority_determines_remaining_reserve(tmp_path, monkeypatch, priority, ordinary):
    _deployment(tmp_path, POOL.format(size=2) + "priority_slots = 1\n")
    _board(monkeypatch, READY)
    _ticket(tmp_path, 1, priority=priority)
    inp = _gather(tmp_path)
    assert inp.pool.startable == 1 and inp.pool.ordinary == ordinary
    assert sp.decide(inp).block == bool(ordinary)


@pytest.mark.parametrize("limit", ["", "[ephemeral.limits.task]\nmax_concurrent = 2\n",
                                   "[ephemeral.max_agents_by_harness]\nclaude = 2\ncodex = 0\n"])
def test_only_p0_can_use_the_reserve(tmp_path, monkeypatch, capsys, limit):
    _deployment(tmp_path, POOL.format(size=3 if limit else 2) + "priority_slots = 1\n" + limit)
    _live(tmp_path, 1, priority=2)
    _board(monkeypatch, READY)
    reason, err = _stop(tmp_path, capsys)
    assert not reason and "0 ordinary task opening(s), 1 more only for P0" in err
    _ticket(tmp_path, 1, priority=2)
    _board(monkeypatch, [*READY, _row(9)])
    inp = _gather(tmp_path)
    assert inp.capacity.spawnable_slots == 1 and not inp.free_feedable
    reason, _ = _stop(tmp_path, capsys)
    assert "1 dispatchable item(s) (item-9)" in reason and "only for P0" in reason
    _ticket(tmp_path, 2, priority=0)
    reason, err = _stop(tmp_path, capsys)
    assert not reason and "1 can launch now" in err


@pytest.mark.parametrize("broken", ["ticket", "job"])
def test_an_unreadable_pool_says_so_and_does_not_block(tmp_path, monkeypatch, capsys, broken):
    _deployment(tmp_path)
    _board(monkeypatch, [*READY, _row(9)])
    if broken == "ticket":
        eph.queue_dir(tmp_path).mkdir(parents=True)
        (eph.queue_dir(tmp_path) / "q-000000000001.json").write_text("{not json")
    else:
        eph.ledger_dir(tmp_path).mkdir(parents=True)
        (eph.ledger_dir(tmp_path) / "eph-task-000001.json").write_text("{not json")
    reason, err = _stop(tmp_path, capsys)
    assert reason == ""
    assert "Job pool UNKNOWN" in err


def test_an_unreadable_configuration_may_hide_a_pool_and_does_not_block(tmp_path, monkeypatch):
    _deployment(tmp_path, "[ephemeral\n")
    _board(monkeypatch, READY)
    v = sp.decide(_gather(tmp_path))
    assert not v.block and "Job pool UNKNOWN (the configuration is unreadable)" in v.reason


@pytest.mark.parametrize("toml", ["", "[ephemeral]\nmax_agents = 0\n"])
def test_a_host_without_a_pool_keeps_the_crew_rule(tmp_path, monkeypatch, capsys, toml):
    _deployment(tmp_path, toml)
    _board(monkeypatch, READY)
    reason, _ = _stop(tmp_path, capsys)
    assert "1 free feedable worker(s) (worker) and 3 dispatchable item(s)" in reason


def test_a_free_crew_agent_does_not_make_a_p0_block_beside_a_full_pool(tmp_path, monkeypatch):
    _deployment(tmp_path)
    _board(monkeypatch, [_row(1)])
    _live(tmp_path, 1), _live(tmp_path, 2)
    inp = _gather(tmp_path)
    assert inp.capacity.free_crew == () and [i.id for i in inp.p0_plate] == ["item-1"]
    assert not sp.decide(inp).block


def test_the_administrators_own_p0_still_blocks_beside_a_full_pool(tmp_path, monkeypatch):
    _deployment(tmp_path)
    _board(monkeypatch, [_row(1, owner="boss")])
    _live(tmp_path, 1), _live(tmp_path, 2)
    v = sp.decide(_gather(tmp_path))
    assert v.block and v.by == sp.BY_P0_PLATE and "item-1" in v.reason


def test_a_recruiting_pool_is_named_and_not_filled_by_hand(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path, POOL.format(size=2) + "recruit = true\n")
    _board(monkeypatch, READY)
    reason, err = _stop(tmp_path, capsys)
    assert reason == "" and "2 free slot(s) and recruits its own work" in err


def test_a_slot_that_fills_and_frees_again_is_the_same_state(tmp_path, monkeypatch, capsys):
    """Slots come and go all day; the unstarted items are what was judged."""
    _deployment(tmp_path)
    _board(monkeypatch, READY)
    assert _stop(tmp_path, capsys)[0]
    _live(tmp_path, 1), _live(tmp_path, 2)
    assert _stop(tmp_path, capsys)[0] == ""
    eph._path(tmp_path, "eph-task-000001").unlink()
    assert _stop(tmp_path, capsys)[0] == ""
    _board(monkeypatch, READY[1:])
    assert "2 dispatchable item(s)" in _stop(tmp_path, capsys)[0]


# --- a queued ticket that cannot launch takes no slot --------------------------

def _wait(harness, at=None):
    return dict(harness=harness, at=time.time() if at is None else at, why="account cap 2/2")


CANNOT = {
    "another job holds the job limit": ("[ephemeral.limits.review]\nmax_concurrent = 1\n",
                                        {"job": "review", "pr": 6}),
    "item blocked": ("", {"waits_on": {"until": time.time() + 3600}}),
    "another job holds the harness limit":
        ("[ephemeral.max_agents_by_harness]\nclaude = 1\n", {}),
    "it waits for an account": ("", {"account_wait": _wait("claude")}),
    "it is not due yet": ("", {"not_before": time.time() + 3600}),
}


@pytest.mark.parametrize("case", CANNOT)
def test_a_ticket_that_cannot_launch_leaves_the_slot_free(tmp_path, monkeypatch, capsys, case):
    extra, fields = CANNOT[case]
    _deployment(tmp_path, POOL.format(size=2) + extra)
    _board(monkeypatch, READY, free=())
    if fields.get("job") == "review":
        _live(tmp_path, 1, job="review")
    else:
        _live(tmp_path, 1)
    _ticket(tmp_path, 1, **fields)
    reason, _ = _stop(tmp_path, capsys)
    assert "job pool has 1 free slot(s)" in reason
    assert "1 queued ticket(s) cannot launch now" in reason
    # The check can say no: the same queue with one launchable ticket allows.
    _ticket(tmp_path, 2, harness="codex")
    assert _stop(tmp_path, capsys)[0] == ""
    assert sp.ephemeral_queued(tmp_path) == 1


def test_an_unlaunchable_ticket_leaves_the_slot_free_without_a_pool_too(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    _ticket(tmp_path, 1, not_before=time.time() + 3600)
    _gate(monkeypatch)
    inp = _gather(tmp_path, p0_reader=lambda: ([_row(1)], []))
    assert inp.pool is None and inp.capacity.queued == 0
    v = sp.decide(inp)
    assert v.block and "1 free ephemeral slot(s), after 0 queued ticket(s)" in v.reason


def test_a_refused_ticket_for_either_harness_is_not_about_to_launch(tmp_path):
    """The drain tried it: its other harness did not admit it either."""
    _deployment(tmp_path)
    _ticket(tmp_path, 1, harness="codex", auto_harness=True, account_wait=_wait("claude"))
    assert sp.ephemeral_queued(tmp_path) == 0
    _ticket(tmp_path, 2, harness="claude", auto_harness=True)   # not tried: codex may take it
    assert sp.ephemeral_queued(tmp_path) == 1


def test_a_job_started_after_the_account_wait_ends_it(tmp_path):
    _deployment(tmp_path)
    _ticket(tmp_path, 1, account_wait=_wait("claude", at=100.0))
    _ticket(tmp_path, 2)            # the same harness: the drain skips it as well
    assert sp.ephemeral_queued(tmp_path) == 0
    _live(tmp_path, 1, spawned_at=200.0)
    assert sp.ephemeral_queued(tmp_path) == 2


def test_a_host_that_takes_no_job_has_no_free_slot(tmp_path, monkeypatch, capsys):
    """Below the disk floor a job started by hand would only join the queue."""
    _deployment(tmp_path, POOL.format(size=2) + "disk_floor_gb = 50\n")
    monkeypatch.setattr(disk.shutil, "disk_usage", lambda p: SimpleNamespace(
        free=10 * disk.GB, total=100 * disk.GB, used=90 * disk.GB))
    _board(monkeypatch, READY)
    _ticket(tmp_path, 1)
    reason, err = _stop(tmp_path, capsys)
    assert reason == ""
    assert "takes no new job now (disk below floor" in err and "1 ticket(s) queued" in err


def test_full_task_limit_leaves_no_hand_start_even_for_p0(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path, POOL.format(size=2) + "[ephemeral.limits.task]\nmax_concurrent = 1\n")
    _board(monkeypatch, [*READY, _row(9)])
    _live(tmp_path, 1)
    _ticket(tmp_path, 1)
    reason, err = _stop(tmp_path, capsys)
    assert not reason and "no task capacity" in err
    assert sp.ephemeral_queued(tmp_path) == 0


def test_a_paused_pool_allows_and_says_so(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path)
    _board(monkeypatch, READY)
    with eph.lock(tmp_path):
        eph.set_pool(tmp_path, actor="boss", now=time.time(), paused=True)
    reason, err = _stop(tmp_path, capsys)
    assert reason == "" and "pool is paused by boss" in err


def test_a_ticket_returned_for_an_account_carries_the_wait_until_it_is_claimed(tmp_path):
    _ticket(tmp_path, 1)
    with eph.lock(tmp_path):
        ticket, _ = eph.claim_next(tmp_path, cap=2, item_state=lambda i: "open", now=time.time())
        eph.give_back(tmp_path, ticket, account_wait=("claude", "account cap 2/2"))
        (kept,) = eph.tickets(tmp_path)
        assert kept["state"] == eph.QUEUED
        assert kept["account_wait"]["harness"] == "claude"
        again, _ = eph.claim_next(tmp_path, cap=2, item_state=lambda i: "open", now=time.time())
        eph.give_back(tmp_path, again)          # returned for another reason
    assert "account_wait" not in eph.tickets(tmp_path)[0]


# --- a reopened item is ready work again ---------------------------------------

def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def _settle(root, name, status, *, at):
    rec = eph.read(root, name)
    rec["item_status"] = {"settle": dict(state="done", reason=f"status {status}",
                                         attempts=1, attempted_at=at)}
    eph.write(root, rec)


@pytest.mark.parametrize("status,changed,held", [
    ("in_review", +60, False),      # closed unmerged, then put back to open
    ("closed", +60, False),         # closed by the report, then reopened
    ("in_review", -60, True),       # a board copy from before the job settled
    ("in_review", None, True),      # no proof of a later change
    ("open", +60, True),            # the job itself left it open: nobody reopened it
])
def test_only_a_reopened_item_is_released_by_a_done_report(
        tmp_path, monkeypatch, status, changed, held):
    _slots(monkeypatch, 1)
    settled = time.time() - 600
    _ended(tmp_path, "eph-task-dddddd", "item-1", ago=610)
    _settle(tmp_path, "eph-task-dddddd", status, at=settled)
    row = _row(1, updated_at=None if changed is None else _iso(settled + changed))
    _gate(monkeypatch)
    inp = _gather(tmp_path, p0_reader=lambda: ([row], []))
    assert [i.id for i in inp.p0_plate] == ([] if held else ["item-1"])


@pytest.mark.parametrize("recruit", [False, True])
def test_each_reopening_blocks_once_across_full_pool_stops(tmp_path, monkeypatch, capsys, recruit):
    _deployment(tmp_path, POOL.format(size=1) + f"recruit = {str(recruit).lower()}\n")
    row = _row(1, prio=1, owner="")
    _board(monkeypatch, [row])
    prompt = "1 dispatchable item(s) (item-1)"
    first, _ = _stop(tmp_path, capsys)
    assert first == "" if recruit else prompt in first

    for n, ago in enumerate((1200, 600), start=1):
        name = f"eph-task-00000{n}"
        eph.write(tmp_path, dict(name=name, item="item-1", state=eph.LIVE, job="task",
                                 repo="example/repo", harness="claude"))
        reason, err = _stop(tmp_path, capsys)
        assert not reason and f"ALLOW ({sp.BY_POOL})" in err

        # No idle stop sees the item in review, so the previous prompt persists.
        settled = time.time() - ago
        _ended(tmp_path, name, "item-1", ago=ago + 10)
        _settle(tmp_path, name, "in_review", at=settled)
        row["updated_at"] = _iso(settled + 60)
        assert prompt in _stop(tmp_path, capsys)[0], n
        assert not _stop(tmp_path, capsys)[0]
        row["updated_at"] = _iso(settled + 90)
        assert not _stop(tmp_path, capsys)[0]


@pytest.mark.parametrize("recruit", [False, True])
def test_a_reserved_slot_does_not_forget_the_reopened_item(tmp_path, monkeypatch, capsys, recruit):
    """With only the P0 reserve open the gate reads no ordinary work, so it
    knows nothing about it. That stop must not make the old prompt new."""
    _deployment(tmp_path, POOL.format(size=2)
                + f"priority_slots = 1\nrecruit = {str(recruit).lower()}\n")
    row = _row(1, prio=1, owner="")
    board = [row]
    _board(monkeypatch, board)

    def reopen(name, ago):
        settled = time.time() - ago
        _ended(tmp_path, name, "item-1", ago=ago + 10)
        _settle(tmp_path, name, "in_review", at=settled)
        row["updated_at"] = _iso(settled + 60)

    def other(state):
        eph.write(tmp_path, dict(name="eph-task-0000ff", item="item-9", state=state, job="task",
                                 repo="example/repo", harness="claude"))

    reopen("eph-task-000001", 1200)
    prompt = "1 dispatchable item(s) (item-1)"
    assert prompt in _stop(tmp_path, capsys)[0]
    other(eph.LIVE)
    assert not _stop(tmp_path, capsys)[0]
    other(eph.DONE)
    assert not _stop(tmp_path, capsys)[0]
    other(eph.LIVE)
    board.append(_row(2, prio=0, owner=""))
    # The reserve still serves a P0, which a recruiting pool starts by itself.
    assert ("item-2" in _stop(tmp_path, capsys)[0]) is not recruit
    board.pop()
    other(eph.DONE)
    reopen("eph-task-000002", 600)
    assert prompt in _stop(tmp_path, capsys)[0]


def test_rule_zero_offers_a_reopened_item(tmp_path, monkeypatch, capsys):
    _deployment(tmp_path)
    settled = time.time() - 600
    for n in (1, 2):
        _ended(tmp_path, f"eph-task-00001{n}", f"item-{n}", ago=610)
        _settle(tmp_path, f"eph-task-00001{n}", "in_review", at=settled)
    _board(monkeypatch, [dict(READY[0], updated_at=_iso(settled + 60)),
                         dict(READY[1], updated_at=_iso(settled - 60))])
    assert "1 dispatchable item(s) (item-1)" in _stop(tmp_path, capsys)[0]


def test_an_item_reopened_after_a_job_on_the_other_host_is_ready(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    peer = _two_hosts(tmp_path)
    settled = time.time() - 600
    _ended(peer, "eph-task-200001", "item-1", ago=610)
    _settle(peer, "eph-task-200001", "in_review", at=settled)
    _record_census(tmp_path, peer)
    _gate(monkeypatch)
    row = _row(1, updated_at=_iso(settled + 60))
    assert [i.id for i in _gather(tmp_path, p0_reader=lambda: ([row], [])).p0_plate] == ["item-1"]


@pytest.mark.parametrize("step,expected", [
    (dict(state="done", reason="status in_review", attempted_at=5.0), ("in_review", 5.0)),
    (dict(state="left", reason="status closed kept", attempted_at=5.0), ("closed", 5.0)),
    (dict(state="pending", attempts=1, attempted_at=5.0), None),
    (dict(state="unsupported", reason="tracker cannot make a guarded status change",
          attempted_at=5.0), None),
    (dict(state="done", reason="status in_review"), None),
])
def test_the_settled_status_is_read_only_from_a_settled_step(step, expected):
    assert job_item_status.settled_status({"item_status": {"settle": step}}) == expected
    assert job_item_status.settled_status({}) is None


# --- a blocked report expires by the clock of this stop ------------------------

def test_an_old_census_does_not_stretch_a_blocked_report(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    peer = _two_hosts(tmp_path)
    now = time.time()
    taken = now - 10 * 60                    # still a valid census
    for name, item, left in (("eph-task-200001", "item-1", 300),
                             ("eph-task-200002", "item-2", 1200)):
        _ended(peer, name, item, verdict="blocked",
               ago=now - taken + eph.AFTER_REPORT_WINDOW_S - left)
    hosts = ["local", "remote"]
    census = fg.snapshot("remote", {}, [], now=taken, hosts=hosts, root=peer)
    assert {r["item"] for r in census[peer_items.REPORTS_KEY]} == {"item-1", "item-2"}
    cfg, _ = config.load_or_default(tmp_path)
    fg.FleetGovernor(fg.snapshot("local", {}, [], now=taken, hosts=hosts), [(census, "")],
                     tmp_path, peer_config=cfg.host_peers, now=taken)
    _gate(monkeypatch)
    inp = _gather(tmp_path, p0_reader=lambda: ([_row(1), _row(2)], []))
    assert [i.id for i in inp.p0_plate] == ["item-1"] and inp.p0_unknown == []


# --- rank 2a sees the parents that only its own rows name ----------------------

def test_a_child_only_in_the_p0_rows_holds_its_parent(tmp_path, monkeypatch):
    """Rule Zero read the holdings first, over a board without the child."""
    _slots(monkeypatch, 1)
    _ticket(tmp_path, 1, item="item-1-child")
    monkeypatch.setattr(sp, "_load_per_core", lambda: 0.0)
    monkeypatch.setattr(feed_check, "governor_admits", lambda root: None)
    monkeypatch.setattr(feed_check, "gate_inputs",
                        lambda *a, **k: (["worker"], [("item-7", "t7")], []))
    child = dict(_row(9), id="item-1-child", priority=1, parent="item-1")
    inp = _gather(tmp_path, p0_reader=lambda: ([_row(1), _row(2), child], []))
    assert inp.dispatchable == 1
    assert [i.id for i in inp.p0_plate] == ["item-2"]


@pytest.mark.parametrize("case", ["expired", "exhausted", "malformed"])
def test_ready_work_with_unusable_queue_or_pool(tmp_path, monkeypatch, capsys, case):
    _deployment(tmp_path)
    _board(monkeypatch, [_row(1), dict(_row(2), priority=1)], free=())
    if case == "malformed":
        path = eph.pool_path(tmp_path)
        path.parent.mkdir(exist_ok=True)
        path.write_text("{")
    elif case == "expired":
        _ticket(tmp_path, 1, enqueued_at=time.time() - 169 * 3600)
    else:
        _ticket(tmp_path, 1, state=eph.CLAIMED, claimed_by=0,
                claimed_at=time.time() - eph.LAUNCH_GRACE_S - 1, recoveries=eph.MAX_RECOVERIES)
    before = eph.tickets(tmp_path)
    reason, err = _stop(tmp_path, capsys)
    assert eph.tickets(tmp_path) == before
    if case == "malformed":
        assert not reason and "Job pool UNKNOWN" in err
    else:
        assert "item-1" in reason and "item-2" in reason


@pytest.mark.parametrize("raw", [None, "[]", '{"paused":"false"}', '{"size":0}',
                                 '{"priority_slots":true}'])
def test_invalid_pool_overrides_allow_with_unknown(tmp_path, monkeypatch, capsys, raw):
    _deployment(tmp_path)
    _board(monkeypatch, [_row(1), dict(_row(2), priority=1)])
    path = eph.pool_path(tmp_path)
    path.parent.mkdir(exist_ok=True)
    if raw is None:
        path.mkdir()
    else:
        path.write_text(raw)
    reason, err = _stop(tmp_path, capsys)
    assert not reason and "Job pool UNKNOWN" in err


@pytest.mark.parametrize("fields, expected", [
    (dict(held_s=7200), True),
    (dict(capacity_ready_at=168 * 3600), True),
    (dict(held_s=3600), False),
    (dict(state=eph.CLAIMED, claimed_by=0, claimed_at=169 * 3600), False),
    (dict(state=eph.CLAIMED, claimed_by=0, claimed_at=169 * 3600, held_s=7200), True),
])
def test_stop_predicts_drain_without_releasing_or_dropping(tmp_path, fields, expected):
    from shantytown import stop_pool
    _deployment(tmp_path)
    policy = config.load_or_default(tmp_path)[0].ephemeral
    now = 169 * 3600 + 1
    _ticket(tmp_path, 1, enqueued_at=1, **fields)
    before = eph.tickets(tmp_path)
    assert bool(stop_pool.queue(tmp_path, [], policy, now)[1]) is expected
    assert eph.tickets(tmp_path) == before
    with eph.lock(tmp_path):
        ticket, _ = eph.claim_next(tmp_path, cap=2, item_state=lambda _: "open", now=now)
    assert bool(ticket) is expected


@pytest.mark.parametrize("overdue", [False, True])
def test_live_claim_reserves_only_through_launch_grace(tmp_path, overdue):
    import os
    from shantytown import stop_pool
    _deployment(tmp_path)
    policy = config.load_or_default(tmp_path)[0].ephemeral
    now = time.time()
    _ticket(tmp_path, 1, state=eph.CLAIMED, claimed_by=os.getpid(),
            claimed_at=now - eph.LAUNCH_GRACE_S - int(overdue), recoveries=eph.MAX_RECOVERIES)
    assert stop_pool.queue(tmp_path, [], policy, now)[1] == int(not overdue)


@pytest.mark.parametrize("changed", [-60, 60])
def test_recruiting_pool_offers_only_reopened_p1(tmp_path, monkeypatch, capsys, changed):
    _deployment(tmp_path, POOL.format(size=2) + "recruit = true\n")
    settled = time.time() - 600
    _ended(tmp_path, "eph-task-dddddd", "item-1", ago=610)
    _settle(tmp_path, "eph-task-dddddd", "in_review", at=settled)
    _board(monkeypatch, [_row(1, prio=1, owner="", updated_at=_iso(settled + changed))])
    reason, _ = _stop(tmp_path, capsys)
    if changed > 0:
        assert "1 dispatchable item(s) (item-1)" in reason
    else:
        assert not reason


@pytest.mark.parametrize("codex", [0, 1])
def test_hand_start_needs_a_harness_with_account_room(tmp_path, monkeypatch, capsys, codex):
    _deployment(tmp_path, POOL.format(size=2) +
                f"[ephemeral.max_agents_by_harness]\nclaude = 2\ncodex = {codex}\n")
    _ticket(tmp_path, 1, account_wait=_wait("claude"))
    _board(monkeypatch, [_row(1, prio=1, owner="")])
    reason, err = _stop(tmp_path, capsys)
    if codex:
        assert "1 dispatchable item(s) (item-1)" in reason
    else:
        assert not reason and "no task capacity" in err


@pytest.mark.parametrize("holders, planned, general, reserve, successors", [
    ([], 1, 1, 1, 0),
    ([1, 1], 0, 0, 1, 1),
    ([1, 1, 0], 0, 0, 0, 1),
])
def test_bound_haul_refill_counts_one_ticket(tmp_path, holders, planned, general, reserve, successors):
    from shantytown import stop_pool

    _deployment(tmp_path, POOL.format(size=3) + "priority_slots = 1\n")
    cfg = config.load(tmp_path)
    for n, priority in enumerate(holders):
        _live(tmp_path, n, priority=priority)
    members = ["item-a", "item-b"]
    _ticket(tmp_path, 1, priority=1, bound_members=members)
    ticket, = eph.tickets(tmp_path)
    for item in [ticket["item"], *members]:
        assert eph.task_holders(tmp_path, item) == [f"{ticket['id']} (queued ticket)"]
        assert not eph.task_holders(tmp_path, item, ticket=ticket["id"])

    now = time.time()
    plan = eph.drain_plan([ticket], eph.live(tmp_path), now=now, **eph.routing(cfg.ephemeral))
    assert plan == ([ticket] if planned else [])
    pool = stop_pool.read(tmp_path, cfg, None, now=now)
    assert (pool.queued, pool.planned, pool.ordinary, pool.p0) == (1, planned, general, general + reserve)
    line = stop_pool.refill_line(tmp_path, cfg, now).line
    assert f"{len(holders) + planned}/3 slots used or planned" in line
    assert f"{general} general, {reserve} P0-only" in line
    assert f"{successors} locally eligible successors, short by {3 - successors}" in line


def test_refill_does_not_plan_automatic_work_on_a_held_harness(tmp_path):
    from shantytown import queue_startup, stop_pool

    _deployment(tmp_path, POOL.format(size=2) + "[ephemeral.max_agents_by_harness]\nclaude = 1\ncodex = 1\n")
    cfg = config.load(tmp_path)
    _live(tmp_path, 0)
    _ticket(tmp_path, 1, requester="boss", auto_harness=True)
    assert "2/2 slots used or planned" in stop_pool.refill_line(tmp_path, cfg, time.time()).line
    for _ in range(2):
        queue_startup.record(tmp_path, "codex", queued=True, delivered=False,
                             failure="no composer on screen; nothing typed")
    line = stop_pool.refill_line(tmp_path, cfg, time.time()).line
    assert "1/2 slots used or planned" in line and "1 locally eligible successors" in line
