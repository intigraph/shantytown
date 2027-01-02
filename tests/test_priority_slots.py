"""Slots of the pool that only P0 jobs may use. A P0 that somebody waited for stood
first in the queue for 230 s, because ordinary work held every slot."""
from __future__ import annotations

import dataclasses
import json
import types

import pytest

from shantytown import cli, config, disk, queue_wake, recruit
from shantytown import ephemeral as eph
from test_ephemeral import NOW, _disk, _rec, _st, _ticket, store  # noqa: F401

TASK = ("--ephemeral", "--job", "task", "--repo", "o/n", "--item")
WHY = ("--priority-reason", "a person waits")


def _pol(size=10, slots=2, **kw):
    return config.Ephemeral(max_agents=size, priority_slots=slots, **kw)


def _job(**kw):
    return {"state": eph.LIVE, "harness": "claude", "job": "task", **kw}


def _fill(root, ordinary, urgent=0, **kw):
    return [_rec(root, item=f"run-{p}-{n}", priority=p, harness="claude", **kw)
            for p, count in ((2, ordinary), (0, urgent)) for n in range(count)]


def _claim(root, policy, now=NOW):
    ticket, _notes = eph.claim_next(root, now=now, item_state=lambda i: "open",
                                    pid_alive=lambda p: True, **eph.routing(policy))
    return ticket and ticket["item"]


def _plan(root, policy, priority, item="it-new", harness="claude", **kw):
    return eph.plan(eph.Request(job="task", item=item, harness=harness), root=root, policy=policy,
                    actor="boss", administrator="boss", host=None, now=NOW,
                    role_of=lambda n: "administrator", priority=priority, **kw)


# --- the one rule -------------------------------------------------------------

@pytest.mark.parametrize("cap, wanted, kept", [
    (10, 2, 2), (4, 2, 2), (3, 2, 1), (2, 2, 1), (1, 2, 0), (0, 2, 0), (10, 0, 0), (4, 9, 3)])
def test_the_reserve_shrinks_with_the_pool_and_never_takes_all_of_it(cap, wanted, kept):
    assert eph.reserved_slots(cap, wanted) == kept


@pytest.mark.parametrize("ordinary, urgent, for_ordinary, for_urgent, kept", [
    (0, 0, 8, 10, 2),
    (7, 0, 1, 3, 2),
    (8, 0, 0, 2, 2),
    (8, 1, 0, 1, 1),        # a freed reserved slot is not for ordinary work
    (8, 2, 0, 0, 0),
    (7, 2, 1, 1, 0),        # P0 fills the reserved slots first, so ordinary work keeps its 8
    (5, 3, 2, 2, 0),
    (12, 0, -4, -2, 0),     # the size was lowered below what runs
])
def test_room_under_one_cap(ordinary, urgent, for_ordinary, for_urgent, kept):
    running = [_job(priority=2)] * ordinary + [_job(priority=0)] * urgent
    assert eph.room(running, 10, 2) == for_ordinary
    assert eph.room(running, 10, 2, {"priority": 0}) == for_urgent
    assert eph.reserved_free(running, 10, 2) == kept


def test_only_p0_is_urgent_and_an_unknown_priority_is_not():
    assert eph.urgent({"priority": 0}) and eph.urgent({"priority": -1})
    assert not any(eph.urgent(j) for j in (None, {}, {"priority": None}, {"priority": 1}))


# --- the queue ----------------------------------------------------------------

def test_ordinary_work_fills_the_rest_and_a_p0_starts_at_once(tmp_path):
    policy = _pol()
    _fill(tmp_path, 7)
    _ticket(tmp_path, "it-a", 1, NOW, "a" * 12)
    _ticket(tmp_path, "it-b", 1, NOW, "b" * 12)
    assert _claim(tmp_path, policy) == "it-a"           # the eighth
    assert _claim(tmp_path, policy) is None             # its claim holds the last ordinary slot
    _ticket(tmp_path, "it-p0", 0, NOW + 9, "c" * 12)
    assert _claim(tmp_path, policy, NOW + 9) == "it-p0"


def test_a_second_p0_queues_first_and_an_ended_p0_leaves_its_slot_to_p0(tmp_path):
    policy = _pol(size=5, slots=1)
    _fill(tmp_path, 4)
    (held,) = _fill(tmp_path, 0, 1)
    _ticket(tmp_path, "it-old", 1, NOW - 99, "a" * 12)
    _ticket(tmp_path, "it-p0", 0, NOW, "b" * 12)
    assert _claim(tmp_path, policy) is None
    assert eph.tickets(tmp_path)[0]["item"] == "it-p0"
    eph.write(tmp_path, dict(held, state=eph.DONE))
    assert _claim(tmp_path, policy) == "it-p0"
    eph.settle(tmp_path, "q-" + "b" * 12)               # it ended as well
    assert _claim(tmp_path, policy) is None and _claim(tmp_path, _pol(5, 0)) == "it-old"


def test_without_reserved_slots_the_route_is_the_old_one(tmp_path):
    running = [_job(priority=1), _job(priority=2)]
    queue = [_ticket(tmp_path, f"it-{p}", p, NOW, str(p) * 12) for p in (2, 0, 1)]
    routing = eph.routing(_pol(5, 0))
    assert routing["priority_slots"] == 0
    old = {k: v for k, v in routing.items() if k != "priority_slots"}
    assert eph.drain_plan(queue, running, **routing) == eph.drain_plan(queue, running, **old)
    assert [t["item"] for t in eph.drain_plan(queue, running, **routing)] == ["it-0", "it-1", "it-2"]
    assert [t["item"] for t in eph.drain_plan(queue, running, **eph.routing(_pol(5, 2)))] == [
        "it-0", "it-1"]


def test_harness_and_job_caps_keep_the_slots_too(tmp_path):
    policy = _pol(max_agents_by_harness={"claude": 5, "codex": 0},
                  limits={"task": {"max_concurrent": 4}})
    _fill(tmp_path, 2)
    _ticket(tmp_path, "it-1", 1, NOW, "a" * 12)
    assert _claim(tmp_path, policy) is None             # tasks: 4, less the 2 kept
    with pytest.raises(eph.OverCap, match="over task concurrency: 2/4 task job.* live, 2 more only for P0"):
        _plan(tmp_path, policy, 1)
    assert _plan(tmp_path, policy, 0)["priority"] == 0
    policy = dataclasses.replace(policy, limits={})
    _fill(tmp_path, 1, job="review", repo="o/r", pr=1)
    assert _claim(tmp_path, policy) is None             # claude: 5, less the 2 kept
    with pytest.raises(eph.OverCap, match="over claude cap: 3/5"):
        _plan(tmp_path, policy, 1)
    _plan(tmp_path, policy, 0)
    assert eph.harness_rooms(policy, eph.live(tmp_path), [])["claude"] == 0
    assert eph.harness_rooms(policy, eph.live(tmp_path), [], {"priority": 0})["claude"] == 2


def test_an_automatic_p0_task_uses_the_reserved_slot_of_its_own_lane():
    ticket = {"id": "q-1", "state": eph.QUEUED, "job": "task", "harness": "claude", "item": "it",
              "auto_harness": True, "priority": 0, "enqueued_at": NOW}
    routing = eph.routing(_pol(max_agents_by_harness={"claude": 4, "codex": 4}))
    running = [_job(priority=2)] * 2
    (plan,) = eph.drain_plan([ticket], running, **routing)
    assert plan["harness"] == "claude"
    (plan,) = eph.drain_plan([dict(ticket, priority=2)], running, **routing)
    assert plan["harness"] == "codex"


# --- a start by hand ----------------------------------------------------------

def test_the_cap_refusal_names_the_reserved_slots(tmp_path):
    policy = _pol(4, 1)
    _fill(tmp_path, 3)
    with pytest.raises(eph.OverCap, match=r"over cap: 3/4 ephemeral slot\(s\) taken, 1 more only for P0"):
        _plan(tmp_path, policy, 1)
    with pytest.raises(eph.OverCap):
        _plan(tmp_path, policy, None)                   # unknown is ordinary
    eph.write(tmp_path, _plan(tmp_path, policy, 0))
    with pytest.raises(eph.OverCap, match=r"4/4 ephemeral slot\(s\) taken \("):
        _plan(tmp_path, policy, 0)


def test_a_p0_passes_the_pool_cap_and_no_other_check(tmp_path, monkeypatch):
    policy = _pol(4, 1, max_agents_by_harness={"codex": 0})
    _fill(tmp_path, 3)
    with pytest.raises(eph.Refused, match="codex ephemeral spawning is off"):
        _plan(tmp_path, policy, 0, harness="codex")
    with pytest.raises(eph.OverCap, match="host is busy"):
        _plan(tmp_path, policy, 0, pressure="host is busy: CPU")
    with monkeypatch.context() as m:
        m.setattr(disk, "read", lambda *a: types.SimpleNamespace(refusal=lambda: "disk is low"))
        with pytest.raises(eph.OverCap, match="disk is low"):
            _plan(tmp_path, policy, 0)
    with eph.lock(tmp_path):
        eph.set_pool(tmp_path, actor="boss", now=NOW, paused=True)
    with pytest.raises(eph.OverCap, match="pool is paused"):
        _plan(tmp_path, policy, 0)
    assert _claim(tmp_path, policy) is None


@pytest.fixture
def pool(store, monkeypatch):  # noqa: F811
    """A pool of 4 with one slot for P0, and items whose priority the test sets."""
    root, panes, launched = store
    toml = root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("max_agents = 1", "max_agents = 4\npriority_slots = 1"))
    level, kicks = {}, []

    def read(a, item):
        a._spawn_item_snapshot = types.SimpleNamespace(
            id=item, title="t", status="open", priority=level.get(item, 2), rank=None,
            open_blockers=[], labels=[], description="", notes=None, assignee=None)
        return "context"
    monkeypatch.setattr(cli, "_spawn_item_context", read)
    from shantytown import work_item
    monkeypatch.setattr(work_item, "exact", lambda tracker, item: types.SimpleNamespace(
        priority=level.get(item, 2)))
    monkeypatch.setattr(cli, "_spawn_item_state", lambda a, i: "open")
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: kicks.append(a))
    return types.SimpleNamespace(root=root, launched=launched, level=level, kicks=kicks)


@pytest.fixture
def low_disk_pool(pool, monkeypatch):
    for n in range(3):
        assert _st(pool.root, *TASK, f"it-{n}") == cli.OK
    toml = pool.root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("priority_slots = 1", "priority_slots = 1\ndisk_floor_gb = 22"))
    _disk(monkeypatch, 21)
    pool.level["it-p0"] = 0
    return pool


def test_reserved_slot_does_not_bypass_the_disk_floor(low_disk_pool):
    pool = low_disk_pool
    assert _st(pool.root, *TASK, "it-p0") == cli.OK
    assert _st(pool.root, "--drain") == cli.OK
    assert len(pool.launched) == 3
    (waiting,) = eph.tickets(pool.root)
    assert waiting["item"] == "it-p0" and waiting["state"] == eph.QUEUED


def test_only_p0_reclaim_can_use_the_reserved_slot(low_disk_pool):
    pool = low_disk_pool
    reclaim = ("--reclaim", "free build output")
    assert _st(pool.root, *TASK, "it-normal", *reclaim) == cli.OK
    assert _st(pool.root, "--drain") == cli.OK
    assert len(pool.launched) == 3
    (waiting,) = eph.tickets(pool.root)
    assert waiting["state"] == eph.QUEUED and eph.reclaims(waiting)
    assert _st(pool.root, *TASK, "it-p0", *reclaim) == cli.OK
    assert len(pool.launched) == 4
    assert [j["item"] for j in eph.live(pool.root) if eph.reclaims(j)] == ["it-p0"]


def test_a_wish_starts_while_ordinary_work_waits_for_a_slot(pool, capsys):
    for n in range(3):
        assert _st(pool.root, *TASK, f"it-{n}") == cli.OK
    assert _st(pool.root, *TASK, "it-3") == cli.OK
    assert "1 more only for P0" in capsys.readouterr().out
    assert len(pool.launched) == 3 and [t["item"] for t in eph.tickets(pool.root)] == ["it-3"]
    pool.level["it-wish"] = 0
    assert _st(pool.root, *TASK, "it-wish") == cli.OK
    assert len(pool.launched) == 4                      # at once, past the ticket that waits
    (wish,) = [r for r in eph.live(pool.root) if r["item"] == "it-wish"]
    assert wish["priority"] == 0 and "raised" not in wish
    pool.level["it-next"] = 0
    assert _st(pool.root, *TASK, "it-next") == cli.OK   # the second one queues, first in line
    assert [t["item"] for t in eph.tickets(pool.root)] == ["it-next", "it-3"]
    # No job was ended for it.
    assert len(eph.live(pool.root)) == 4
    # The freed reserved slot goes to the P0, never to it-3.
    assert _st(pool.root, "--stop", wish["name"]) == cli.OK
    assert _st(pool.root, "--drain") == cli.OK
    assert {r["item"] for r in eph.live(pool.root)} == {"it-0", "it-1", "it-2", "it-next"}
    (rec,) = [r for r in eph.live(pool.root) if r["item"] == "it-next"]
    assert rec["queued_since"] <= rec["spawned_at"]


def test_a_queued_p0_that_could_start_kicks_the_drain_at_once(pool, monkeypatch):
    # Refused by a reading that has cleared since: no job end would come to start it.
    real, first = eph.plan, []
    def plan(*args, **kw):
        if not first:
            first.append(1)
            raise eph.OverCap("host is busy: CPU")
        return real(*args, **kw)
    monkeypatch.setattr(eph, "plan", plan)
    pool.level["it-wish"] = 0
    assert _st(pool.root, *TASK, "it-wish") == cli.OK
    assert [t["item"] for t in eph.tickets(pool.root)] == ["it-wish"] and len(pool.kicks) == 1
    # Not while nothing could take it, and not for ordinary work.
    for item, state in (("it-wish", queue_wake.HELD), ("it-plain", queue_wake.CLEAR)):
        eph.settle(pool.root, eph.tickets(pool.root)[0]["id"])
        first.clear()
        monkeypatch.setattr(queue_wake, "state", lambda root, state=state: state)
        assert _st(pool.root, *TASK, item) == cli.OK
        assert [t["item"] for t in eph.tickets(pool.root)] == [item] and len(pool.kicks) == 1


# --- who raised it --------------------------------------------------------------

def test_a_raise_to_p0_needs_a_reason_and_the_list_shows_who(pool, capsys):
    assert _st(pool.root, *TASK, "it-1", "--priority", "0") == cli.REFUSED
    err = capsys.readouterr().err
    assert "it-1 is P2" in err and "--priority-reason" in err
    assert _st(pool.root, *TASK, "it-2", "--priority", "1") == cli.REFUSED      # P1 is a raise too
    assert "it-2 is P2" in capsys.readouterr().err
    assert not pool.launched and eph.tickets(pool.root) == []
    assert _st(pool.root, *TASK, "it-1", *WHY) == cli.REFUSED       # a reason for nothing
    capsys.readouterr()
    assert _st(pool.root, *TASK, "it-1", "--priority", "0", *WHY) == cli.OK
    assert _st(pool.root, *TASK, "it-2", "--priority", "1", *WHY) == cli.OK
    pool.level["it-3"] = 0
    assert _st(pool.root, *TASK, "it-3", "--priority", "0") == cli.OK   # its item says so
    by_item = {r["item"]: r for r in eph.live(pool.root)}
    assert {k: v for k, v in by_item["it-1"]["raised"].items() if k != "at"} == {
        "from": 2, "to": 0, "by": "boss", "reason": "a person waits"}
    assert by_item["it-2"]["raised"]["to"] == 1 and "raised" not in by_item["it-3"]
    # The pool is full for the next one: its ticket carries the raise, then its job does.
    pool.level["it-4"] = 0
    assert _st(pool.root, *TASK, "it-4") == cli.OK
    assert _st(pool.root, *TASK, "it-5", "--priority", "0", "--priority-reason", "an outage") == cli.OK
    capsys.readouterr()
    assert _st(pool.root, "--list") == cli.OK
    out = capsys.readouterr().out
    assert "P0 raised by boss, item is P2: a person waits" in out
    assert "P1 raised by boss, item is P2" in out
    assert "P0 raised by boss, item is P2: an outage" in out
    assert "priority slots: 1 only for P0, 0 free" in out and "2 raised to P0 in 24h (boss 2)" in out
    assert _st(pool.root, "--stop", by_item["it-1"]["name"]) == cli.OK
    assert _st(pool.root, "--drain") == cli.OK
    (rec,) = [r for r in eph.live(pool.root) if r["item"] == "it-5"]
    assert rec["raised"]["reason"] == "an outage"


def test_an_item_of_unknown_priority_does_not_prove_a_p0(pool, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_spawn_item_context",
                        lambda a, item: setattr(a, "_spawn_item_snapshot", None) or "")
    assert _st(pool.root, *TASK, "it-1", "--priority", "0") == cli.REFUSED
    assert "UNKNOWN priority" in capsys.readouterr().err
    assert _st(pool.root, *TASK, "it-1", "--priority", "0", *WHY) == cli.OK
    assert eph.live(pool.root)[0]["raised"]["from"] is None


def test_without_reserved_slots_the_list_adds_no_line_and_a_raise_still_needs_a_reason(pool, capsys):
    toml = pool.root / "shantytown.toml"
    toml.write_text(toml.read_text().replace("priority_slots = 1", "priority_slots = 0"))
    assert _st(pool.root, *TASK, "it-1", "--priority", "0") == cli.REFUSED
    assert _st(pool.root, *TASK, "it-1", "--priority", "0", *WHY) == cli.OK
    capsys.readouterr()
    assert _st(pool.root, "--list") == cli.OK
    assert "priority slots" not in capsys.readouterr().out


def test_a_retry_keeps_the_slot_its_job_held(pool):
    for n in range(3):
        assert _st(pool.root, *TASK, f"it-{n}") == cli.OK
    assert _st(pool.root, *TASK, "it-wish", "--priority", "0", *WHY) == cli.OK
    (old,) = [r for r in eph.live(pool.root) if r["item"] == "it-wish"]
    assert _st(pool.root, "--retry", old["name"]) == cli.OK
    (new,) = [r for r in eph.live(pool.root) if r["item"] == "it-wish"]
    assert new["name"] != old["name"] and new["priority"] == 0 and new["raised"] == old["raised"]


# --- who is told that a slot is free ---------------------------------------------

def test_held_p0_leaves_the_reserved_slot_for_another_p0(tmp_path, monkeypatch):
    monkeypatch.setattr(recruit.time, "time", lambda: NOW)
    policy = _pol(2, 1)
    held = _ticket(tmp_path, "it-held", 0, NOW, "a" * 12)
    with eph.lock(tmp_path):
        eph.release(tmp_path, held["id"], held="main is red", not_before=NOW + 60)
    _ticket(tmp_path, "it-ready", 0, NOW, "b" * 12)
    assert recruit.free_slots(tmp_path, policy) == 1
    assert recruit.harness_room(tmp_path, policy, "claude") == 1
    assert _claim(tmp_path, policy) == "it-ready"
    monkeypatch.setattr(recruit.time, "time", lambda: NOW + 60)
    assert recruit.free_slots(tmp_path, policy) == 0
    assert recruit.harness_room(tmp_path, policy, "claude") == 0


def test_ordinary_work_never_sees_a_reserved_slot_as_free(tmp_path):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 10\npriority_slots = 2\n")
    policy = config.load(tmp_path).ephemeral
    _fill(tmp_path, 7)
    assert eph.free_slots(tmp_path) == recruit.free_slots(tmp_path, policy) == 1
    _fill(tmp_path, 0, 1)
    assert eph.free_slots(tmp_path) == recruit.free_slots(tmp_path, policy) == 1
    _rec(tmp_path, item="last", priority=2)
    assert eph.free_slots(tmp_path) == recruit.free_slots(tmp_path, policy) == 0
    assert recruit.target(policy) == 8
    kept = dataclasses.replace(policy, recruit_reserve=3)
    assert recruit.target(kept) == 5 and recruit.free_slots(tmp_path, kept) == -3
    # 0 is the old arithmetic: the cap, less the reserve, less everything.
    old = dataclasses.replace(kept, priority_slots=0)
    assert recruit.target(old) == 7 and recruit.free_slots(tmp_path, old) == -2


def test_status_and_metrics_give_the_longest_wait_of_a_p0(tmp_path, monkeypatch):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 10\npriority_slots = 2\n")
    policy = config.load(tmp_path).ephemeral
    assert "no P0 waited in 24h; 0 raised" in eph.priority_lines(tmp_path, policy, NOW)[0]
    _fill(tmp_path, 1, queued_since=NOW - 9000)                             # ordinary: not counted
    _rec(tmp_path, item="it-old", priority=0, spawned_at=NOW - 90000, queued_since=NOW - 99999)
    _rec(tmp_path, item="it-wish", priority=0, spawned_at=NOW - 60, queued_since=NOW - 290)
    status = "\n".join(eph.pool_status(tmp_path, policy, 10, NOW))
    assert "priority slots: 2 only for P0, 0 free; longest P0 wait in 24h 3m50s (it-wish)" in status
    _ticket(tmp_path, "it-now", 0, NOW - 600, "a" * 12)
    assert "10m00s (it-now, still waiting)" in eph.priority_lines(tmp_path, policy, NOW)[0]
    monkeypatch.setattr(recruit.time, "time", lambda: NOW)
    text = recruit.metrics(tmp_path)
    for line in ("st_eph_pool_priority_slots 2", "st_eph_pool_priority_slots_free 0",
                 "st_eph_pool_priority_wait_max_seconds 600", "st_eph_pool_priority_raised 0"):
        assert line + "\n" in text


def test_one_raise_is_counted_once_however_often_it_starts(tmp_path):
    raised = {"from": 2, "by": "ann", "at": NOW, "reason": "x"}
    for state in (eph.DONE, eph.LIVE):
        _rec(tmp_path, item="it-1", priority=0, raised=raised, state=state)
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-1", 0, NOW, "a" * 12), raised=raised))
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-2", 0, NOW, "b" * 12),
                               raised=dict(raised, by="bob")))
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-3", 0, NOW, "c" * 12),
                               raised=dict(raised, at=NOW - 90000)))
    assert eph.priority_use(tmp_path, _pol(), NOW)["raised"] == {"ann": 1, "bob": 1}


# --- the setting ----------------------------------------------------------------

@pytest.mark.parametrize("size, slots, ok", [
    (10, 0, True), (10, 2, True), (10, 9, True), (0, 2, True),
    (10, 10, False), (2, 2, False), (10, -1, False), (10, '"2"', False), (10, "true", False)])
def test_the_config_refuses_a_reserve_as_large_as_the_pool(tmp_path, size, slots, ok):
    (tmp_path / "shantytown.toml").write_text(
        f"[ephemeral]\nmax_agents = {size}\npriority_slots = {slots}\n")
    if ok:
        assert config.load(tmp_path).ephemeral.priority_slots == slots
    else:
        with pytest.raises(config.ConfigError, match="priority_slots"):
            config.load(tmp_path)
    assert config.Ephemeral().priority_slots == 0


def test_the_slots_change_at_run_time_and_a_lowered_size_stops_nothing(pool, capsys):
    assert _st(pool.root, "--pool", "priority-slots", "2") == cli.OK
    assert len(pool.kicks) == 1                         # fewer slots kept may start a ticket
    state = eph.pool_state(pool.root)
    assert (state["priority_slots"], state["priority_slots_by"], state["size"]) == (2, "boss", None)
    for bad in ("4", "-1", "two"):
        assert _st(pool.root, "--pool", "priority-slots", bad) == cli.REFUSED
        assert "below the pool size (4)" in capsys.readouterr().err
    for n in range(2):
        assert _st(pool.root, *TASK, f"it-{n}") == cli.OK
    for n in range(2, 4):
        pool.level[f"it-{n}"] = 0
        assert _st(pool.root, *TASK, f"it-{n}") == cli.OK
    assert len(pool.launched) == 4
    # Two slots of a pool of two would leave none for ordinary work: one is kept.
    assert _st(pool.root, "--pool", "size", "2") == cli.OK
    capsys.readouterr()
    assert _st(pool.root, "--pool", "status") == cli.OK
    out = capsys.readouterr().out
    assert "4/2 slot(s) live" in out and "priority slots: 1 only for P0, 0 free" in out
    assert len(eph.live(pool.root)) == 4 and eph.free_slots(pool.root) == 0
    pool.level["it-9"] = 0
    assert _st(pool.root, *TASK, "it-9") == cli.OK
    assert _st(pool.root, "--drain") == cli.OK
    assert len(pool.launched) == 4 and [t["item"] for t in eph.tickets(pool.root)] == ["it-9"]
    assert _st(pool.root, "--pool", "priority-slots", "config") == cli.OK
    assert "priority_slots" not in eph.pool_state(pool.root)


def test_a_runtime_change_needs_a_pool_that_is_on():
    assert eph.pooled(config.Ephemeral(max_agents=0), {"priority_slots": 1}).priority_slots == 0
    assert eph.pooled(_pol(), {"size": None, "priority_slots": 0}).priority_slots == 0
    assert eph.pooled(_pol(), {"size": 5}).priority_slots == 2


def test_an_unreadable_runtime_value_falls_back_to_the_config(tmp_path):
    eph.pool_path(tmp_path).parent.mkdir(parents=True)
    for bad in (-1, "2", True, None):
        eph.pool_path(tmp_path).write_text(json.dumps({"priority_slots": bad}))
        assert "priority_slots" not in eph.pool_state(tmp_path)
