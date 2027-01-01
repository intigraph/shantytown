"""stop_policy rank 2a: a ready P0 with a job on it is not "nobody working".

Measured: the administrator's stop gate blocked twice naming unowned P0s as
"nobody is working on" while a job for one ran on the other host and a ticket
for another was queued there. The gate read only owners. A task job or ticket
on any host now holds the item; another host whose census cannot be read makes
its unheld unassigned items UNKNOWN, never "nobody is working". UNKNOWN blocks
once per unchanged (items, reason) state, then allows that state, named.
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


def _job(root, name, item, state=eph.LIVE):
    eph.write(root, dict(name=name, item=item, state=state, job="task",
                         repo="example/repo", harness="claude"))


def _ticket(root, ident, item):
    eph.enqueue(root, dict(id=ident, item=item, job="task", repo="example/repo",
                           state=eph.QUEUED, enqueued_at=1))


def _record_census(root, peer, *, at=None, strip_jobs=False):
    """Save the other host's census the way admission and tend do."""
    at = time.time() if at is None else at
    census = fg.snapshot("remote", {}, [], now=at, hosts=HOSTS, root=peer)
    if strip_jobs:
        census.pop(peer_items.KEY)
    local = fg.snapshot("local", {}, [], now=at, hosts=HOSTS)
    cfg, err = config.load_or_default(root)
    assert not err
    fg.FleetGovernor(local, [(census, "")], root, peer_config=cfg.host_peers, now=at)


def _gather(root, rows, monkeypatch):
    _gate(monkeypatch, free=("lex",))
    return sp.gather(root, "hammond", reg=_Reg(), panes=object(), runtime=object(),
                     events=_Events(), p0_reader=lambda: (rows, []))


ROWS = [_row(1), _row(2), _row(3)]


# --- single host: unchanged, and a local job now counts ----------------------

def test_single_host_unworked_p0_still_blocks(tmp_path, monkeypatch):
    inp = _gather(tmp_path, ROWS, monkeypatch)
    v = sp.decide(inp)
    assert v.block and v.by == sp.BY_P0_PLATE
    assert "3 ready P0 item(s) nobody is working on" in v.reason
    assert "UNKNOWN" not in v.reason and inp.p0_unknown == []


def test_local_live_job_and_queued_ticket_are_work(tmp_path, monkeypatch):
    _job(tmp_path, "eph-task-aaaaaa", "aegis-1", state=eph.LAUNCHING)
    _ticket(tmp_path, "q-000000000001", "aegis-2")
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert [i.id for i in inp.p0_plate] == ["aegis-3"]
    v = sp.decide(inp)
    assert v.block and "1 ready P0 item(s) nobody is working on" in v.reason
    assert "aegis-1" not in v.reason and "aegis-2" not in v.reason


def test_every_p0_held_locally_allows(tmp_path, monkeypatch):
    for n in (1, 2, 3):
        _job(tmp_path, f"eph-task-00000{n}", f"aegis-{n}")
    v = sp.decide(_gather(tmp_path, ROWS, monkeypatch))
    assert not v.block and v.by == sp.BY_NOTHING


# --- the other host readable: its running and queued jobs are work -----------

def test_running_and_queued_jobs_on_the_other_host_are_not_idle(tmp_path, monkeypatch):
    peer = _two_hosts(tmp_path)
    _job(peer, "eph-task-bbbbbb", "aegis-1")
    _ticket(peer, "q-000000000002", "aegis-2")
    _record_census(tmp_path, peer)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert [i.id for i in inp.p0_plate] == ["aegis-3"] and inp.p0_unknown == []
    v = sp.decide(inp)
    assert v.block and "1 ready P0 item(s) nobody is working on" in v.reason
    assert "aegis-1" not in v.reason and "aegis-2" not in v.reason


def test_other_host_holding_every_p0_allows(tmp_path, monkeypatch):
    peer = _two_hosts(tmp_path)
    for n in (1, 2, 3):
        _job(peer, f"eph-task-10000{n}", f"aegis-{n}")
    _record_census(tmp_path, peer)
    v = sp.decide(_gather(tmp_path, ROWS, monkeypatch))
    assert not v.block and v.by == sp.BY_NOTHING


def test_other_host_readable_without_jobs_still_blocks(tmp_path, monkeypatch):
    """The check can say no: a fresh, empty census proves nobody is working."""
    peer = _two_hosts(tmp_path)
    _record_census(tmp_path, peer)
    v = sp.decide(_gather(tmp_path, ROWS, monkeypatch))
    assert v.block and "3 ready P0 item(s) nobody is working on" in v.reason


# --- the other host unreadable: UNKNOWN blocks once, never "nobody working" --

def _assert_unknown(v, why):
    """First stop over an UNKNOWN state: block, in words that claim no more
    than was read."""
    assert v.block and v.by == sp.BY_P0_PLATE
    assert "nobody is working" not in v.reason
    assert "3 ready P0 item(s), job holdings UNKNOWN" in v.reason
    assert "check or start" in v.reason
    assert why in v.reason


def test_no_census_recorded_is_unknown(tmp_path, monkeypatch):
    _two_hosts(tmp_path)
    _assert_unknown(sp.decide(_gather(tmp_path, ROWS, monkeypatch)),
                    "remote (no census recorded)")


def test_old_census_is_unknown_and_names_its_age(tmp_path, monkeypatch):
    peer = _two_hosts(tmp_path)
    _record_census(tmp_path, peer, at=time.time() - 2 * 60 * 60)
    _assert_unknown(sp.decide(_gather(tmp_path, ROWS, monkeypatch)),
                    "remote (census 2 h old)")


def test_census_without_a_job_list_is_unknown_and_names_its_age(tmp_path, monkeypatch):
    peer = _two_hosts(tmp_path)
    _record_census(tmp_path, peer, strip_jobs=True)
    _assert_unknown(sp.decide(_gather(tmp_path, ROWS, monkeypatch)),
                    "remote (census carries no readable job list, 0s old)")


def test_census_whose_last_read_failed_is_unknown(tmp_path, monkeypatch):
    peer = _two_hosts(tmp_path)
    _record_census(tmp_path, peer)
    cache = next((tmp_path / "governor" / "peers").glob("*.json"))
    cache.write_text(json.dumps(dict(json.loads(cache.read_text()), error="bad")))
    _assert_unknown(sp.decide(_gather(tmp_path, ROWS, monkeypatch)),
                    "remote (census record unreadable)")


def test_unknown_items_are_named_beside_a_known_block(tmp_path, monkeypatch):
    """Own items stay countable; the unassigned ones are reported UNKNOWN."""
    _two_hosts(tmp_path)
    (tmp_path / "shantytown.toml").write_text(
        (tmp_path / "shantytown.toml").read_text() + "[fleet]\nadmin_self_slots = 1\n")
    rows = [_row(1), _row(2, owner="hammond")]
    v = sp.decide(_gather(tmp_path, rows, monkeypatch))
    assert v.block and v.by == sp.BY_P0_PLATE
    assert "1 ready P0 item(s) nobody is working on" in v.reason
    assert "aegis-2" in v.reason.split("UNKNOWN")[0]
    assert "aegis-1" not in v.reason.split("UNKNOWN")[0]
    assert "1 ready P0 item(s), job holdings UNKNOWN" in v.reason
    assert "aegis-1 (t1)" in v.reason and "remote (no census recorded)" in v.reason


def test_unreadable_local_ledger_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(peer_items, "census_rows", lambda root: None)
    _assert_unknown(sp.decide(_gather(tmp_path, ROWS, monkeypatch)),
                    "this host's job ledger is unreadable")


# --- UNKNOWN blocks ONCE per unchanged (items, reason) state -----------------

def _stop(root, rows, monkeypatch, ledger):
    """One stop through the real ledger rule: decide, then record the state."""
    inp = _gather(root, rows, monkeypatch)
    inp.p0_last = ledger.last("hammond")
    v = sp.decide(inp)
    state = sp.p0_ledger_update(inp, v)
    if state is not None and state != inp.p0_last:
        ledger.record("hammond", state)
    return v


def test_unknown_blocks_once_then_allows_the_same_state_still_named(tmp_path, monkeypatch):
    _two_hosts(tmp_path)
    ledger = sp.P0Ledger(tmp_path)
    first = _stop(tmp_path, ROWS, monkeypatch, ledger)
    _assert_unknown(first, "remote (no census recorded)")
    second = _stop(tmp_path, ROWS, monkeypatch, ledger)
    assert not second.block and second.by == sp.BY_P0_UNKNOWN
    assert "nobody is working" not in second.reason
    assert "3 ready P0 item(s), job holdings UNKNOWN" in second.reason
    assert "remote (no census recorded)" in second.reason
    assert "UNCHANGED since the last block" in second.reason
    # And it stays allowed: a deliberate "not now" is not a loop.
    assert not _stop(tmp_path, ROWS, monkeypatch, ledger).block


def test_a_growing_census_age_is_the_same_state(tmp_path, monkeypatch):
    """The age is named but is not the key, or every stop would block."""
    peer = _two_hosts(tmp_path)
    ledger = sp.P0Ledger(tmp_path)
    _record_census(tmp_path, peer, at=time.time() - 2 * 60 * 60)
    assert _stop(tmp_path, ROWS, monkeypatch, ledger).block
    _record_census(tmp_path, peer, at=time.time() - 3 * 60 * 60)
    v = _stop(tmp_path, ROWS, monkeypatch, ledger)
    assert not v.block and "remote (census 3 h old)" in v.reason


def test_a_changed_unknown_item_set_blocks_once_again(tmp_path, monkeypatch):
    _two_hosts(tmp_path)
    ledger = sp.P0Ledger(tmp_path)
    assert _stop(tmp_path, ROWS, monkeypatch, ledger).block
    assert not _stop(tmp_path, ROWS, monkeypatch, ledger).block
    rows = ROWS + [_row(4)]
    again = _stop(tmp_path, rows, monkeypatch, ledger)
    assert again.block and "4 ready P0 item(s), job holdings UNKNOWN" in again.reason
    assert not _stop(tmp_path, rows, monkeypatch, ledger).block


def test_a_changed_unknown_reason_blocks_once_again(tmp_path, monkeypatch):
    peer = _two_hosts(tmp_path)
    ledger = sp.P0Ledger(tmp_path)
    assert _stop(tmp_path, ROWS, monkeypatch, ledger).block
    assert not _stop(tmp_path, ROWS, monkeypatch, ledger).block
    _record_census(tmp_path, peer, strip_jobs=True)
    again = _stop(tmp_path, ROWS, monkeypatch, ledger)
    assert again.block and "census carries no readable job list" in again.reason
    assert "nobody is working" not in again.reason
    assert not _stop(tmp_path, ROWS, monkeypatch, ledger).block


def test_a_fresh_census_showing_the_jobs_clears_it(tmp_path, monkeypatch):
    peer = _two_hosts(tmp_path)
    ledger = sp.P0Ledger(tmp_path)
    assert _stop(tmp_path, ROWS, monkeypatch, ledger).block
    for n in (1, 2, 3):
        _job(peer, f"eph-task-20000{n}", f"aegis-{n}")
    _record_census(tmp_path, peer)
    v = _stop(tmp_path, ROWS, monkeypatch, ledger)
    assert not v.block and v.by == sp.BY_NOTHING
    assert ledger.last("hammond") == ""


def test_known_holdings_keep_todays_state_key_and_block_once(tmp_path, monkeypatch):
    """With nothing UNKNOWN the key and the once-per-plate rule are unchanged."""
    ledger = sp.P0Ledger(tmp_path)
    inp = _gather(tmp_path, ROWS, monkeypatch)
    assert "unknown=" not in sp.p0_state(inp)
    first = _stop(tmp_path, ROWS, monkeypatch, ledger)
    assert first.block and "3 ready P0 item(s) nobody is working on" in first.reason
    assert "UNKNOWN" not in first.reason
    second = _stop(tmp_path, ROWS, monkeypatch, ledger)
    assert not second.block and second.by == sp.BY_P0_UNCHANGED
