"""stop_policy ranks 2 and 2a: a free slot the queue is about to take is not
capacity, and an item a finished job's report still holds is not unworked.

Measured on a 5-slot pool: the administrator's Stop blocked with "23 ready P0
item(s) nobody is working on and capacity to start them (1 free ephemeral
slot(s))" while the pool was 5/5 with 4 tickets queued, and every item checked
by hand was held: a ticket on the other host, a merged pull request, or a job
that had ended done with its pull request in review. A later stop said the same
of 26 items with 6 tickets queued; all 8 that a dry-run spawn would have queued
had a job that ended done that day. Rule Zero, meanwhile, printed the whole
ready board (64.5 KB) and named items none of which could start.
"""
from __future__ import annotations

import json
import time

from shantytown import config, ephemeral as eph, fleet_governor as fg, peer_items
from shantytown import stop_policy as sp

from test_stop_policy_p0_plate import _Events, _Reg, _gate, _row

HOSTS = ["local", "remote"]


def _two_hosts(root):
    (root / "shantytown.toml").write_text(
        '[host]\nname = "local"\n'
        '[host.peers.remote]\nssh = "remote"\nroot = "/crew"\n')
    peer = root / "peer-host"
    peer.mkdir()
    return peer


def _ticket(root, ident, item, state=eph.QUEUED):
    eph.enqueue(root, dict(id=ident, item=item, job="task", repo="example/repo",
                           state=state, enqueued_at=1))


def _ended(root, name, item, verdict="done", *, ago=600, pr=12):
    rec = dict(name=name, item=item, state=eph.DONE, job="task", repo="example/repo",
               harness="claude", ended_at=time.time() - ago,
               result=dict(verdict=verdict, cause="report", summary="s"))
    if pr is not None:
        rec["pr"] = pr
    eph.write(root, rec)


def _record_census(root, peer, *, strip_reports=False):
    at = time.time()
    census = fg.snapshot("remote", {}, [], now=at, hosts=HOSTS, root=peer)
    if strip_reports:
        census.pop(peer_items.REPORTS_KEY)
    local = fg.snapshot("local", {}, [], now=at, hosts=HOSTS)
    cfg, err = config.load_or_default(root)
    assert not err
    fg.FleetGovernor(local, [(census, "")], root, peer_config=cfg.host_peers, now=at)


def _slots(monkeypatch, n):
    monkeypatch.setattr(sp, "ephemeral_free_slots", lambda root: n)


def _gather(root, rows, monkeypatch, *, free=()):
    _gate(monkeypatch, free=free)
    return sp.gather(root, "hammond", reg=_Reg(), panes=object(), runtime=object(),
                     events=_Events(), p0_reader=lambda: (rows, []))


ROWS = [_row(1), _row(2), _row(3)]


# --- A: the queue takes a free slot before a hand start can -------------------

def test_one_free_slot_with_a_queue_is_no_capacity(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    for n in range(4):
        _ticket(tmp_path, f"q-00000000000{n}", f"other-{n}")
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert inp.capacity.ephemeral_slots == 1 and inp.capacity.queued == 4
    assert inp.capacity.spawnable_slots == 0
    assert not sp.decide(inp).block


def test_free_slots_beyond_the_queue_still_count(tmp_path, monkeypatch):
    """The check can say no: more free slots than tickets leaves the difference."""
    _slots(monkeypatch, 3)
    _ticket(tmp_path, "q-000000000001", "other-1")
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert inp.capacity.spawnable_slots == 2
    v = sp.decide(inp)
    assert v.block and v.by == sp.BY_P0_PLATE
    assert "2 free ephemeral slot(s), after 1 queued ticket(s)" in v.reason


def test_a_claimed_ticket_with_its_job_record_is_not_counted_twice(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    _ticket(tmp_path, "q-000000000001", "other-1", state=eph.CLAIMED)
    eph.write(tmp_path, dict(name="eph-task-cccccc", item="other-1", state=eph.LAUNCHING,
                             job="task", repo="example/repo", harness="claude",
                             ticket="q-000000000001"))
    assert sp.ephemeral_queued(tmp_path) == 0
    _ticket(tmp_path, "q-000000000002", "other-2", state=eph.CLAIMED)
    assert sp.ephemeral_queued(tmp_path) == 1


def test_an_empty_queue_and_unworked_items_block_as_today(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    v = sp.decide(inp)
    assert v.block and v.by == sp.BY_P0_PLATE
    assert "3 ready P0 item(s) nobody is working on" in v.reason
    assert "1 free ephemeral slot(s), after 0 queued ticket(s)" in v.reason
    # C: the message says what was read and found holding nothing.
    assert "Why unworked: no live or queued task job or ticket" in v.reason
    assert "pull requests are not read at Stop time" in v.reason


def test_an_unreadable_queue_keeps_the_slot_and_says_unknown(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    eph.queue_dir(tmp_path).mkdir(parents=True, exist_ok=True)
    (eph.queue_dir(tmp_path) / f"{eph.TICKET_PREFIX}broken.json").write_text("{not json")
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert inp.capacity.queued is None and inp.capacity.spawnable_slots == 1
    v = sp.decide(inp)
    assert v.block and "job holdings UNKNOWN" in v.reason
    assert "queue UNKNOWN" in inp.capacity.describe()


# --- B: a finished job's report holds its item --------------------------------

def test_a_done_job_with_an_open_pull_request_is_not_unworked(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    _ended(tmp_path, "eph-task-dddddd", "aegis-1")
    _ended(tmp_path, "eph-task-eeeeee", "aegis-2", verdict="merged", pr=None)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert [i.id for i in inp.p0_plate] == ["aegis-3"]
    v = sp.decide(inp)
    assert v.block and "1 ready P0 item(s) nobody is working on" in v.reason


def test_a_done_report_on_the_other_host_holds_its_item(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    peer = _two_hosts(tmp_path)
    for n in (1, 2, 3):
        _ended(peer, f"eph-task-20000{n}", f"aegis-{n}")
    _record_census(tmp_path, peer)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert inp.p0_plate == [] and inp.p0_unknown == []
    assert not sp.decide(inp).block


def test_a_census_without_reports_keeps_todays_plate_and_says_unknown(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    peer = _two_hosts(tmp_path)
    _ended(peer, "eph-task-300001", "aegis-1")
    _record_census(tmp_path, peer, strip_reports=True)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert [i.id for i in inp.p0_plate] == ["aegis-1", "aegis-2", "aegis-3"]
    v = sp.decide(inp)
    assert v.block and "finished jobs on remote UNKNOWN" in v.reason


def test_a_blocked_report_holds_only_inside_the_spawn_guard_window(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    _ended(tmp_path, "eph-task-ffffff", "aegis-1", verdict="blocked", ago=60)
    _ended(tmp_path, "eph-task-gggggg", "aegis-2", verdict="blocked",
           ago=eph.AFTER_REPORT_WINDOW_S + 60)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert [i.id for i in inp.p0_plate] == ["aegis-2", "aegis-3"]


def test_a_newer_failed_end_releases_an_older_done_report(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    _ended(tmp_path, "eph-task-hhhhhh", "aegis-1", ago=3600)
    _ended(tmp_path, "eph-task-iiiiii", "aegis-1", verdict="failed", ago=60)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert "aegis-1" in [i.id for i in inp.p0_plate]


def test_a_child_holding_a_ticket_holds_its_parent(tmp_path, monkeypatch):
    _slots(monkeypatch, 1)
    rows = [_row(1), _row(2), dict(_row(9), id="aegis-1-child", priority=1, parent="aegis-1")]
    _ticket(tmp_path, "q-000000000003", "aegis-1-child")
    inp = _gather(tmp_path, rows, monkeypatch)
    assert [i.id for i in inp.p0_plate] == ["aegis-2"]


def test_the_measured_stop_replayed_does_not_block(tmp_path, monkeypatch):
    """Before: 23 ready P0s and "1 free ephemeral slot" while 4 tickets were
    queued. After, with the same inputs: the queue takes the slot, and the
    items held by a peer ticket or a done report are off the plate."""
    peer = _two_hosts(tmp_path)
    rows = [_row(n) for n in range(1, 24)]
    for n in range(1, 9):                       # tickets queued on the other host
        _ticket(peer, f"q-1000000000{n:02d}", f"aegis-{n}")
    for n in range(9, 16):                      # done with a pull request in review
        _ended(peer, f"eph-task-4000{n:02d}", f"aegis-{n}")
    _record_census(tmp_path, peer)
    _slots(monkeypatch, 1)
    for n in range(4):                          # this host's queue
        _ticket(tmp_path, f"q-20000000000{n}", f"queued-{n}")
    inp = _gather(tmp_path, rows, monkeypatch)
    assert sorted(i.id for i in inp.p0_plate) == sorted(f"aegis-{n}" for n in range(16, 24))
    assert inp.capacity.spawnable_slots == 0
    assert not sp.decide(inp).block


# --- rank 2 (Rule Zero): same holdings, bounded text, a lead's own worker -----

def _rule_zero(monkeypatch, ready, *, free=("lex",)):
    from shantytown import feed_check as feed_mod
    monkeypatch.setattr(sp, "_load_per_core", lambda: 0.0)
    monkeypatch.setattr(feed_mod, "gate_inputs",
                        lambda *a, **k: (list(free), list(ready), []))
    monkeypatch.setattr(feed_mod, "governor_admits", lambda root: None)


class _LeadReg(_Reg):
    def get(self, n):
        from shantytown.protocols import Agent
        if n == "lex":
            return Agent(name=n, role="worker", pane="p", reports_to="claire")
        return super().get(n)


def _rule_zero_gather(root, reg=None):
    return sp.gather(root, "hammond", reg=reg or _Reg(), panes=object(), runtime=object(),
                     events=_Events(), p0_reader=lambda: ([], []))


def _board(monkeypatch, rows, *, free=("lex",)):
    """Rule Zero through the real gate_inputs, over a board of `rows`."""
    from shantytown import feed_check as feed_mod
    monkeypatch.setattr(sp, "_load_per_core", lambda: 0.0)
    monkeypatch.setattr(feed_mod, "free_feedable_workers", lambda *a, **k: list(free))
    monkeypatch.setattr(feed_mod, "queue_state", lambda *a, **k: (list(rows), []))
    monkeypatch.setattr(feed_mod, "worker_governor_admissions",
                        lambda *a: {w: lambda item: "" for w in free})
    monkeypatch.setattr(feed_mod, "governor_admits", lambda root: None)


def _ready_rows(first, last, **extra):
    return [dict(_row(n), priority=2, title="t" * 200, rank=str(n), **extra)
            for n in range(first, last + 1)]


def _stop(root, capsys):
    """One real stop: gather, decide, emit, record. Returns the block reason or ''."""
    code = sp.run(root, "hammond", reg=_Reg(), panes=object(), runtime=object(),
                  events=_Events())
    assert code == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out)["reason"] if out else ""


def test_300_ready_items_give_a_short_block_with_the_right_number(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SHANTY_BACKEND", "seeds")
    # The board arrives in no order: the first five are by priority, then rank.
    rows = _ready_rows(1, 300)[::-1]
    rows[-9] = dict(rows[-9], priority=1)
    _board(monkeypatch, rows)
    reason = _stop(tmp_path, capsys)
    assert len(reason.encode()) <= 2048
    assert ("300 dispatchable item(s) (aegis-9, aegis-1, aegis-2, aegis-3, aegis-4 "
            "+295 more: `sd ready --unassigned`)") in reason
    assert "say why not" in reason and "ttt" not in reason


def test_zero_ready_items_do_not_block(tmp_path, monkeypatch, capsys):
    _board(monkeypatch, [])
    assert _stop(tmp_path, capsys) == ""


def test_the_same_first_five_block_once(tmp_path, monkeypatch, capsys):
    _board(monkeypatch, _ready_rows(1, 300))
    assert "300 dispatchable" in _stop(tmp_path, capsys)
    # Items beyond the first five come and go: the same plate.
    _board(monkeypatch, _ready_rows(1, 200))
    assert _stop(tmp_path, capsys) == ""
    # The state survives the allow, and one of the first five changes it.
    _board(monkeypatch, _ready_rows(2, 300))
    assert "299 dispatchable" in _stop(tmp_path, capsys)
    assert _stop(tmp_path, capsys) == ""
    # So does another free worker.
    _board(monkeypatch, _ready_rows(2, 300), free=("lex", "kelly"))
    assert "2 free feedable worker(s) (kelly, lex)" in _stop(tmp_path, capsys)


def test_ready_work_that_goes_away_and_returns_blocks_again(tmp_path, monkeypatch, capsys):
    rows = _ready_rows(1, 9)
    _board(monkeypatch, rows)
    assert _stop(tmp_path, capsys)
    _board(monkeypatch, [])
    assert _stop(tmp_path, capsys) == ""
    _board(monkeypatch, rows)
    assert "9 dispatchable" in _stop(tmp_path, capsys)


def test_the_final_allow_names_the_unchanged_ready_work(tmp_path, monkeypatch, capsys):
    _board(monkeypatch, _ready_rows(1, 9))
    _stop(tmp_path, capsys)
    assert sp.run(tmp_path, "hammond", reg=_Reg(), panes=object(), runtime=object(),
                  events=_Events()) == 0
    err = capsys.readouterr().err
    assert f"ALLOW ({sp.BY_ZERO_UNCHANGED})" in err
    assert "9 dispatchable item(s) (aegis-1, " in err


def test_p0s_rule_zero_offered_are_not_a_second_block(tmp_path, monkeypatch, capsys):
    """Rank 2a sees the same unassigned P0s. It still blocks over the
    administrator's own, which Rule Zero never names."""
    rows = [_row(n) for n in range(1, 9)]
    _board(monkeypatch, rows)
    assert "8 dispatchable" in _stop(tmp_path, capsys)
    assert _stop(tmp_path, capsys) == ""
    _board(monkeypatch, [*rows, _row(9, owner="hammond")])
    reason = _stop(tmp_path, capsys)
    assert "1 ready P0 item(s) nobody is working on" in reason and "aegis-9" in reason
    assert _stop(tmp_path, capsys) == ""


def test_a_p0_outside_the_first_five_does_not_change_the_plate():
    def inp(ids, last=None):
        return sp.Inputs(me="hammond", role="administrator", p0_last=last,
                         p0_plate=[sp.P0Item(id=f"p{n}") for n in ids],
                         capacity=sp.Capacity(ephemeral_slots=1))
    last = sp.p0_state(inp(range(1, 9)))
    assert not sp.decide(inp([1, 2, 3, 4, 5, 9], last)).block
    assert sp.decide(inp([1, 2, 3, 4, 9], last)).block


def test_one_malformed_rank_does_not_switch_rule_zero_off(tmp_path, monkeypatch, capsys):
    rows = _ready_rows(1, 3)
    rows[0] = dict(rows[0], rank="not a rank")
    rows[1] = dict(rows[1], priority=None)
    _board(monkeypatch, rows)
    assert "(aegis-3, aegis-1, aegis-2)" in _stop(tmp_path, capsys)


def test_rule_zero_leaves_out_items_a_job_or_report_holds(tmp_path, monkeypatch):
    _ticket(tmp_path, "q-000000000001", "aegis-1")
    _ended(tmp_path, "eph-task-jjjjjj", "aegis-2")
    _rule_zero(monkeypatch, [("aegis-1", "t1"), ("aegis-2", "t2")])
    inp = _rule_zero_gather(tmp_path)
    assert inp.dispatchable == 0 and not sp.decide(inp).block
    _rule_zero(monkeypatch, [("aegis-1", "t1"), ("aegis-3", "t3")])
    v = sp.decide(_rule_zero_gather(tmp_path))
    assert v.block and "1 dispatchable item(s) (aegis-3)" in v.reason


def test_full_pool_leaves_another_leads_worker_to_that_lead(tmp_path, monkeypatch):
    monkeypatch.setattr(sp.job_first, "pool", lambda root: True)
    _slots(monkeypatch, 0)
    _rule_zero(monkeypatch, [("aegis-3", "t3")])
    inp = _rule_zero_gather(tmp_path, _LeadReg())
    assert inp.free_feedable == [] and not sp.decide(inp).block
    # With a free slot and an empty queue the rank still fires.
    _slots(monkeypatch, 1)
    v = sp.decide(_rule_zero_gather(tmp_path, _LeadReg()))
    assert v.block and v.by == sp.BY_RULE_ZERO
