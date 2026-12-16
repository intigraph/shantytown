"""The administrator's stop reuses its one board read within the ruled ttl.

Each stop ran a full owner projection: three field queries of about 240 KB
plus the candidate read, on every turn end. The run() scope already admitted
300 s old board answers, but projections never used that tier.
"""
import pytest

from shantytown import seeds_read_cache as cache, stop_policy as sp

ROWS = ([{"id": "fixture-1", "status": "open", "labels": ["a"]}],
        [{"id": "fixture-2", "status": "in_progress", "assignee": "admin"}])


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("ST_SEEDS_STALE_TTL", raising=False)
    monkeypatch.delenv("ST_SEEDS_READ_CACHE", raising=False)
    reads = []

    def queue_state(root, reg, owners=None):
        reads.append(list(owners))
        return [dict(row) for row in ROWS[0]], [dict(row) for row in ROWS[1]]
    monkeypatch.setattr(sp.feed_mod, "queue_state", queue_state)
    return tmp_path, reads


def test_stops_within_the_ttl_share_one_board_read(board):
    root, reads = board
    with cache.stale_ok(300):
        first = sp.stop_queue(root, None, ["admin", "w1"], "admin")
        second = sp.stop_queue(root, None, ["admin", "w1"], "admin")
    assert len(reads) == 1
    assert first == second == ROWS
    # A different roster is a different answer.
    with cache.stale_ok(300):
        sp.stop_queue(root, None, ["admin", "w2"], "admin")
    assert len(reads) == 2


def test_without_the_stale_scope_every_stop_reads_the_board(board):
    root, reads = board
    sp.stop_queue(root, None, ["admin"], "admin")
    sp.stop_queue(root, None, ["admin"], "admin")
    assert len(reads) == 2


def test_the_agents_own_write_forces_the_next_read(board, monkeypatch):
    root, reads = board
    with cache.stale_ok(300):
        sp.stop_queue(root, None, ["admin"], "admin")
    monkeypatch.setenv("SHANTY_AGENT", "admin")
    cache.invalidate_stale()
    with cache.stale_ok(300):
        sp.stop_queue(root, None, ["admin"], "admin")
    assert len(reads) == 2


def test_another_agents_write_stays_within_the_admitted_ttl(board, monkeypatch):
    root, reads = board
    with cache.stale_ok(300):
        sp.stop_queue(root, None, ["admin"], "admin")
    monkeypatch.setenv("SHANTY_AGENT", "worker")
    cache.invalidate_stale()
    with cache.stale_ok(300):
        sp.stop_queue(root, None, ["admin"], "admin")
    assert len(reads) == 1


def test_an_expired_answer_is_read_again(board, monkeypatch):
    root, reads = board
    with cache.stale_ok(300):
        sp.stop_queue(root, None, ["admin"], "admin")
    clock = cache.time.time() + 301
    monkeypatch.setattr(cache.time, "time", lambda: clock)
    with cache.stale_ok(300):
        sp.stop_queue(root, None, ["admin"], "admin")
    assert len(reads) == 2


def test_an_agent_scope_is_refused_for_owner_displays(board):
    assert cache.stale_lookup(["x"], lambda v: v, ttl=60, owner_display=True,
                              agent="admin") == (None, None)
    assert cache.stale_lookup(["x"], lambda v: v, ttl=60, agent="") == (None, None)
