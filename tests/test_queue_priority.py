"""A waiting ticket follows the current priority of its item. P0 items waited for up to
17 hours as P2, because the number was written once, when the job was queued."""
from __future__ import annotations

import json
import types

import pytest

from shantytown import br, cli, config, lost_starts, queue_wake, recruit, stop_policy, work_item
from shantytown import ephemeral as eph, queue_priority as qp
from shantytown.protocols import WorkItem
from test_ephemeral import NOW, _rec, _st, _ticket, store  # noqa: F401
from test_ephemeral_spawn_roles import _allow, worker  # noqa: F401

TASK = ("--ephemeral", "--job", "task", "--repo", "o/n", "--item")
WHY = ("--priority-reason", "a person waits")
POLICY = config.Ephemeral(max_agents=2)


def _row(item, level, **kw):
    return {"id": item, "priority": level, "status": "open", "labels": [], **kw}


def _order(root):
    return [(t["item"], t["priority"]) for t in eph.tickets(root)]


def _claim(root, now=NOW, state="open", **kw):
    ticket, notes = eph.claim_next(root, now=now, item_state=lambda i: state,
                                   pid_alive=lambda p: True, **{"cap": 2, **kw})
    return ticket and ticket["item"], notes


# --- the ticket follows, up and down --------------------------------------------

def test_an_item_that_becomes_p0_goes_to_the_front_and_keeps_its_age(tmp_path):
    _ticket(tmp_path, "it-old", 1, NOW - 900, "a" * 12)
    _ticket(tmp_path, "it-up", 2, NOW - 60, "b" * 12)
    became = qp.listed(tmp_path, [_row("it-old", 1), _row("it-up", 0)], NOW, now=NOW)
    assert _order(tmp_path) == [("it-up", 0), ("it-old", 1)]
    assert [t["item"] for t in became] == ["it-up"]
    assert eph.tickets(tmp_path)[0]["enqueued_at"] == NOW - 60
    # Down again: behind the others, still with its age.
    assert qp.listed(tmp_path, [_row("it-old", 1), _row("it-up", 3)], NOW + 60, now=NOW + 60) == []
    assert _order(tmp_path) == [("it-old", 1), ("it-up", 3)]
    assert eph.tickets(tmp_path)[1]["enqueued_at"] == NOW - 60


@pytest.mark.parametrize("grant", ["missing", "requester", "item", "valid", "plain", "stale"])
def test_priority_refresh_preserves_root_grant(tmp_path, grant):
    ticket = _ticket(tmp_path, "it-1", 2, NOW, "a" * 12)
    privileged = dict(ticket, allow_root="maintenance")
    path = eph._root_grant_path(tmp_path, ticket["id"])
    with eph.lock(tmp_path):
        if grant not in ("plain", "stale"):
            ticket = privileged
            eph._put(tmp_path, ticket)
        if grant not in ("missing", "plain"):
            changes = {grant: "other"} if grant in ("requester", "item") else {}
            eph.record_root_grant(tmp_path, dict(privileged, **changes))
            # A rewrite of a valid grant would otherwise produce identical bytes.
            path.write_bytes(path.read_bytes() + b"\n")
    before = path.read_bytes() if path.exists() else None
    refused = grant in ("missing", "requester", "item")
    assert bool(eph.root_grant_refusal(tmp_path, ticket)) == refused

    with eph.lock(tmp_path):
        qp.follow(tmp_path, {"it-1": _row("it-1", 0)}, NOW + 1, NOW + 1)

    updated = eph.read_ticket(tmp_path, ticket["id"])
    assert updated["priority"] == 0
    assert updated.get("allow_root") == ticket.get("allow_root")
    assert bool(eph.root_grant_refusal(tmp_path, updated)) == refused
    assert (path.read_bytes() if path.exists() else None) == before


def test_a_pass_that_changes_nothing_writes_no_ticket(tmp_path, monkeypatch):
    _ticket(tmp_path, "it-1", 2, NOW, "a" * 12)
    qp.listed(tmp_path, [_row("it-1", 2)], NOW, now=NOW)
    monkeypatch.setattr(eph, "_put", lambda *a: pytest.fail("written again"))
    qp.listed(tmp_path, [_row("it-1", 2)], NOW + 60, now=NOW + 60)


def test_an_older_listing_never_undoes_a_newer_number(tmp_path):
    _ticket(tmp_path, "it-1", 2, NOW, "a" * 12)
    qp.listed(tmp_path, [_row("it-1", 0)], NOW + 10, now=NOW + 10)
    qp.listed(tmp_path, [_row("it-1", 2)], NOW + 5, now=NOW + 12)
    assert _order(tmp_path) == [("it-1", 0)]


def test_an_item_missing_from_the_listing_and_a_claimed_ticket_keep_their_number(tmp_path):
    _ticket(tmp_path, "it-gone", 1, NOW, "a" * 12)
    _ticket(tmp_path, "it-run", 0, NOW, "b" * 12)
    assert _claim(tmp_path)[0] == "it-run"
    qp.listed(tmp_path, [_row("it-run", 3)], NOW + 1, now=NOW + 1)
    assert _order(tmp_path) == [("it-run", 0), ("it-gone", 1)]


def test_a_raise_holds_above_the_item_and_never_below_it(tmp_path):
    raised = {"from": 3, "to": 1, "by": "boss", "at": NOW, "reason": "a person waits"}
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-1", 1, NOW, "a" * 12), raised=raised))
    for at, (item, counts, shown) in enumerate(((2, 1, "item is P2"), (4, 1, "item is P4"), (0, 0, ""))):
        qp.listed(tmp_path, [_row("it-1", item)], NOW + at, now=NOW + at)
        (ticket,) = eph.tickets(tmp_path)
        assert (ticket["priority"], ticket["item_priority"]) == (counts, item)
        assert shown in eph.raised_text(ticket) and bool(eph.raised_text(ticket)) == bool(shown)
    # A P0 that is the item's own is nobody's raise.
    assert eph.priority_use(tmp_path, POLICY, NOW)["raised"] == {}


def test_a_raise_from_before_the_upgrade_keeps_the_number_it_asked_for(tmp_path):
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-1", 0, NOW, "a" * 12),
                               raised={"from": 2, "by": "boss", "at": NOW}))
    qp.listed(tmp_path, [_row("it-1", 2)], NOW, now=NOW)
    assert _order(tmp_path) == [("it-1", 0)]


def test_a_bound_haul_follows_its_first_member(tmp_path):
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-h", 2, NOW, "a" * 12),
                               bound_members=["it-a", "it-b"]))
    qp.listed(tmp_path, [_row("it-h", 3), _row("it-a", 0), _row("it-b", 4)], NOW, now=NOW)
    assert _order(tmp_path) == [("it-h", 0)]


def test_an_alert_ticket_is_left_as_its_signed_intent_froze_it(tmp_path):
    ticket = dict(_ticket(tmp_path, "it-1", 2, NOW, "a" * 12), alert_event={}, job="triage")
    eph.enqueue(tmp_path, ticket)
    qp.listed(tmp_path, [_row("it-1", 0, labels=["parked"])], NOW, now=NOW)
    assert eph.tickets(tmp_path) == [ticket]


# --- one read, only for a free slot ----------------------------------------------

class Board:
    def __init__(self, **levels):
        self.levels, self.asked, self.fails = levels, [], False

    def __call__(self, items):
        self.asked.append(items)
        if self.fails:
            raise TimeoutError
        return {i: _row(i, self.levels[i]) for i in items if i in self.levels}


def test_a_full_pool_reads_nothing_for_ten_minutes(tmp_path):
    board = Board(**{"it-1": 0})
    running = [_rec(tmp_path, item=f"run-{n}", priority=2) for n in range(2)]
    _ticket(tmp_path, "it-1", 2, NOW, "a" * 12)
    for second in range(0, 600, 20):
        assert not qp.refresh(tmp_path, POLICY, board, now=NOW + second)
    assert board.asked == []
    eph.write(tmp_path, dict(running[0], state=eph.DONE))
    assert qp.refresh(tmp_path, POLICY, board, now=NOW + 600)
    assert board.asked == [["it-1"]] and _order(tmp_path) == [("it-1", 0)]


def test_one_read_for_all_waiting_items_at_most_once_a_minute(tmp_path):
    board = Board(**{f"it-{n}": n for n in range(3)})
    for n in range(3):
        _ticket(tmp_path, f"it-{n}", 2, NOW, str(n) * 12)
    for second in range(0, 121, 5):
        qp.refresh(tmp_path, POLICY, board, now=NOW + second)
    assert [sorted(ids) for ids in board.asked] == [["it-0", "it-1", "it-2"]] * 3
    # The listing of a tend pass is as good as a read of its own.
    qp.listed(tmp_path, [_row("it-0", 1)], NOW + 170, now=NOW + 172)
    assert not qp.refresh(tmp_path, POLICY, board, now=NOW + 200)


def test_a_slot_only_p0_may_use_is_free_for_an_item_that_became_p0(tmp_path):
    policy = config.Ephemeral(max_agents=4, priority_slots=1)
    for n in range(3):
        _rec(tmp_path, item=f"run-{n}", priority=2)
    _ticket(tmp_path, "it-1", 2, NOW, "a" * 12)
    assert _claim(tmp_path, **eph.routing(policy))[0] is None
    assert qp.refresh(tmp_path, policy, Board(**{"it-1": 0}), now=NOW)
    assert _claim(tmp_path, **eph.routing(policy))[0] == "it-1"


def test_no_read_for_an_empty_queue_or_one_that_waits_out_a_limit(tmp_path):
    board = Board()
    assert not qp.refresh(tmp_path, POLICY, board, now=NOW)
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-1", 2, NOW, "a" * 12), not_before=NOW + 60))
    assert not qp.refresh(tmp_path, POLICY, board, now=NOW) and board.asked == []


def test_a_failed_read_keeps_the_last_numbers_and_the_list_says_they_are_old(tmp_path):
    board = Board(**{"it-1": 1, "it-2": 2})
    _ticket(tmp_path, "it-1", 3, NOW, "a" * 12)
    _ticket(tmp_path, "it-2", 3, NOW, "b" * 12)
    qp.refresh(tmp_path, POLICY, board, now=NOW)
    assert "OLD" not in qp.lines(tmp_path, NOW)[0]
    board.fails = True
    assert qp.refresh(tmp_path, POLICY, board, now=NOW + 300)
    assert _order(tmp_path) == [("it-1", 1), ("it-2", 2)]
    (line,) = qp.lines(tmp_path, NOW + 420)
    assert "OLD: the read 2m ago failed (TimeoutError), the numbers were read 7m ago" in line
    # A failure is not asked again at once either.
    assert not qp.refresh(tmp_path, POLICY, board, now=NOW + 330)
    board.fails = False
    qp.refresh(tmp_path, POLICY, board, now=NOW + 480)
    assert "OLD" not in qp.lines(tmp_path, NOW + 480)[0]


@pytest.mark.parametrize("failed", [False, True])
def test_a_newer_unchanged_p0_supersedes_the_whole_batch(tmp_path, monkeypatch, failed):
    _ticket(tmp_path, "it-1", 0, NOW - 100, "a" * 12)
    qp.listed(tmp_path, [_row("it-1", 0)], NOW - 100, now=NOW)
    monkeypatch.setattr(eph, "_put", lambda *a: pytest.fail("written again"))
    accepted = {}

    def read(items):
        qp.listed(tmp_path, [_row("it-1", 0)], NOW + 1, now=NOW + 1)
        accepted.update(qp._state(tmp_path))
        if failed:
            raise TimeoutError
        return {"it-1": _row("it-1", 2)}

    assert qp.refresh(tmp_path, POLICY, read, now=NOW)
    assert _order(tmp_path) == [("it-1", 0)]
    assert qp._state(tmp_path) == accepted
    assert accepted["read_at"] == NOW + 1


def test_a_late_listing_preserves_the_failed_attempt_and_its_warning(tmp_path):
    _ticket(tmp_path, "it-1", 2, NOW - 100, "a" * 12)
    board = Board(**{"it-1": 1})
    board.fails = True
    assert qp.refresh(tmp_path, POLICY, board, now=NOW)
    qp.listed(tmp_path, [_row("it-1", 0)], NOW - 50, now=NOW + 1)
    assert _order(tmp_path) == [("it-1", 0)]
    assert "TimeoutError" in qp.lines(tmp_path, NOW + 10)[0]
    board.fails = False
    for second in (10, 59):
        assert not qp.refresh(tmp_path, POLICY, board, now=NOW + second)
    assert qp.refresh(tmp_path, POLICY, board, now=NOW + 60)
    assert "OLD" not in qp.lines(tmp_path, NOW + 60)[0]


def test_a_slow_success_preserves_a_newer_failure(tmp_path):
    _ticket(tmp_path, "it-1", 2, NOW, "a" * 12)
    board = Board()
    board.fails = True

    def read(items):
        assert qp.refresh(tmp_path, POLICY, board, now=NOW + 60)
        return {"it-1": _row("it-1", 0)}

    assert qp.refresh(tmp_path, POLICY, read, now=NOW)
    assert qp._state(tmp_path)["tried_at"] == NOW + 60
    assert "TimeoutError" in qp.lines(tmp_path, NOW + 61)[0]
    qp.listed(tmp_path, [_row("it-1", 0)], NOW + 61, now=NOW + 62)
    assert "OLD" not in qp.lines(tmp_path, NOW + 62)[0]


def test_an_item_the_read_did_not_find_is_named(tmp_path):
    _ticket(tmp_path, "it-1", 1, NOW, "a" * 12)
    _ticket(tmp_path, "it-lost", 0, NOW, "b" * 12)
    qp.refresh(tmp_path, POLICY, Board(**{"it-1": 1}), now=NOW)
    (line,) = qp.lines(tmp_path, NOW)
    assert "1 of 2 ticket(s) run on P0 (it-lost)" in line
    assert "not found, so their last number counts: it-lost" in line


@pytest.mark.parametrize("resolved", ["found", "removed"])
def test_only_evidence_for_the_missing_item_ends_its_warning(tmp_path, resolved):
    a = _ticket(tmp_path, "it-a", 0, NOW, "a" * 12)
    _ticket(tmp_path, "it-b", 1, NOW, "b" * 12)
    qp.refresh(tmp_path, POLICY, Board(**{"it-b": 1}), now=NOW)
    qp.listed(tmp_path, [_row("it-b", 2)], NOW + 1, now=NOW + 1)
    assert _order(tmp_path) == [("it-a", 0), ("it-b", 2)]
    line, = qp.lines(tmp_path, NOW + 1)
    assert "OLD" in line and "last number counts: it-a" in line
    if resolved == "found":
        qp.listed(tmp_path, [_row("it-a", 1)], NOW + 2, now=NOW + 2)
    else:
        eph.settle(tmp_path, a["id"])
    assert "OLD" not in qp.lines(tmp_path, NOW + 2)[0]


def test_a_ticket_whose_item_was_never_read_stands_in_the_middle_not_last(tmp_path):
    _ticket(tmp_path, "it-3", 3, NOW - 9, "a" * 12)
    _ticket(tmp_path, "it-none", None, NOW - 9, "b" * 12)
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-new", None, NOW, "c" * 12), item_unread=True))
    assert [i for i, _ in _order(tmp_path)] == ["it-new", "it-3", "it-none"]
    assert "P? (item not read yet, stands as P2)" in eph.render_tickets(eph.tickets(tmp_path), NOW)[0]
    qp.listed(tmp_path, [_row("it-new", 4)], NOW, now=NOW)
    assert [i for i, _ in _order(tmp_path)] == ["it-3", "it-new", "it-none"]


def test_the_read_asks_the_board_for_exactly_these_items_in_any_state(monkeypatch):
    calls = []
    def run(self, *args):
        calls.append(args)
        return types.SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"issues": [_row("it-1", 0), _row("it-other", 0)], "has_more": False}))
    monkeypatch.setattr(br.BrTracker, "_bd", run)
    assert list(qp.read_items(br.BrTracker(), ["it-1", "it-2"])) == ["it-1"]
    assert calls == [("list", "--id", "it-1", "--id", "it-2", "--all", "--deferred", "--json",
                      "--limit", "0")]
    with pytest.raises(TypeError):
        qp.read_items(object(), ["it-1"])


# --- a start condition beats the priority ------------------------------------------

@pytest.mark.parametrize("row, why", [
    ({"status": "blocked"}, "status blocked"),
    ({"status": "deferred"}, "deferred"),
    ({"defer_until": "2099-01-01T00:00:00Z"}, "deferred until 2099"),
    ({"labels": ["parked:by-design"]}, "label parked:by-design"),
    ({"labels": ["Hold"]}, "label Hold"),
    ({"labels": ["blocked:human"]}, "label blocked:human"),
    ({"open_blockers": ("it-9",)}, "open blocker(s) it-9"),
    ({}, ""),
    ({"defer_until": "1970-01-02T00:00:00Z"}, ""),
    ({"defer_until": "soon"}, ""),
    ({"labels": ["household", "lane:ops"], "title": "Alert while waiting for merge"}, ""),
])
def test_start_conditions(row, why):
    found = qp.start_condition(row, NOW)
    assert why in found and bool(found) == bool(why)


def test_a_parked_item_does_not_start_because_it_became_p0(tmp_path):
    _ticket(tmp_path, "it-parked", 2, NOW - 9, "a" * 12)
    _ticket(tmp_path, "it-next", 1, NOW, "b" * 12)
    became = qp.listed(tmp_path, [_row("it-parked", 0, labels=["parked"]), _row("it-next", 1)],
                       NOW, now=NOW)
    assert became == [] and _order(tmp_path)[0] == ("it-parked", 0)
    listing = eph.render_tickets(eph.tickets(tmp_path), NOW)
    assert "passed over: label parked" in listing[0] and "passed over" not in listing[1]
    assert _claim(tmp_path)[0] == "it-next"
    assert _claim(tmp_path)[0] is None
    # The label goes: it starts, and its claim no longer says that it waits.
    assert [t["item"] for t in qp.listed(tmp_path, [_row("it-parked", 0)], NOW + 5, now=NOW + 5)] == [
        "it-parked"]
    assert _claim(tmp_path, NOW + 5)[0] == "it-parked"
    assert all("waits_on" not in t for t in eph.tickets(tmp_path))


def test_a_blocker_seen_at_the_claim_passes_the_slot_on_and_is_asked_again_later(tmp_path):
    _ticket(tmp_path, "it-p0", 0, NOW, "a" * 12)
    _ticket(tmp_path, "it-p1", 1, NOW, "b" * 12)
    blocked, asked = {"it-p0": eph.WAITS + qp.BLOCKER + "it-9"}, []
    def state(item):
        asked.append(item)
        return blocked.get(item, "open")
    ticket, notes = eph.claim_next(tmp_path, cap=1, now=NOW, item_state=state)
    assert ticket["item"] == "it-p1" and "passed over, item it-p0: gated by open blocker(s) it-9" in notes[0]
    eph.settle(tmp_path, ticket["id"])
    # No listing shows dependencies, so none may clear it, and it is not read on every drain.
    qp.listed(tmp_path, [_row("it-p0", 0)], NOW + 9, now=NOW + 9)
    asked.clear()
    assert eph.claim_next(tmp_path, cap=1, now=NOW + 60, item_state=state)[0] is None and asked == []
    # With an idle pool only the tend pass can ask again, and it does when the time is up.
    assert qp.listed(tmp_path, [_row("it-p0", 0)], NOW + 299, now=NOW + 299) == []
    assert [t["item"] for t in qp.listed(tmp_path, [_row("it-p0", 0)], NOW + 300, now=NOW + 300)] == ["it-p0"]
    blocked.clear()
    ticket, _ = eph.claim_next(tmp_path, cap=1, now=NOW + qp.HOLD_S, item_state=state)
    assert ticket["item"] == "it-p0"


@pytest.mark.parametrize("change", [{"job": "review"}, {"despite_blocker": "a slice without it"}])
def test_a_review_and_an_override_start_all_the_same(tmp_path, change):
    eph.enqueue(tmp_path, dict(_ticket(tmp_path, "it-1", 0, NOW, "a" * 12), **change))
    qp.listed(tmp_path, [_row("it-1", 0, labels=["parked"])], NOW, now=NOW)
    assert "waits_on" not in eph.tickets(tmp_path)[0]
    assert _claim(tmp_path, state=eph.WAITS + "label parked")[0] == "it-1"


def test_a_ticket_that_is_passed_over_takes_no_slot_from_other_work(tmp_path):
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nmax_agents = 2\n")
    policy = config.load(tmp_path).ephemeral
    _ticket(tmp_path, "it-parked", 0, NOW, "a" * 12)
    def free():
        return (recruit.free_slots(tmp_path, policy), stop_policy.ephemeral_queued(tmp_path),
                eph.harness_rooms(policy, [], eph.tickets(tmp_path))["claude"])
    before = free()
    qp.listed(tmp_path, [_row("it-parked", 0, labels=["parked"])], NOW, now=NOW)
    after = free()
    assert after == (before[0] + 1, before[1] - 1, before[2] + 1)
    assert "it-parked" in recruit.claimed(tmp_path)
    assert eph.priority_use(tmp_path, policy, NOW + 900)["longest"] is None


# --- the spawn ---------------------------------------------------------------------

@pytest.fixture
def board(store, monkeypatch):  # noqa: F811
    """A pool of one that is full, and items whose fields the test sets."""
    root, _panes, launched = store
    items, kicks = {}, []

    def exact(tracker, item):
        if (found := items.get(item)) is None:
            raise RuntimeError("board unreadable")
        return found

    def context(a, item):
        a._spawn_item_snapshot = items.get(item)
        return "context" if item in items else ""
    monkeypatch.setattr(work_item, "exact", exact)
    monkeypatch.setattr(cli, "_spawn_item_context", context)
    monkeypatch.setattr(qp, "read_items", lambda tracker, ids: {
        i: vars(items[i]) for i in ids if i in items})
    monkeypatch.setattr(eph, "kick_drain", lambda *a, **k: kicks.append(a) or True)
    _rec(root, item="run", priority=2, harness="claude")
    def put(item, level, **kw):
        items[item] = WorkItem(item, title="t", priority=level, **kw)
    return types.SimpleNamespace(root=root, items=items, put=put, kicks=kicks, launched=launched)


def _stop_running(root):
    for rec in eph.live(root):
        eph.write(root, dict(rec, state=eph.DONE))


def test_a_number_below_the_item_is_refused_in_one_line(board, capsys):
    board.put("it-1", 1)
    assert _st(board.root, *TASK, "it-1", "--priority", "2") == cli.REFUSED
    err = capsys.readouterr().err
    assert "it-1 is P1" in err and "change the item: st work item update it-1 --priority 2" in err
    assert eph.tickets(board.root) == []
    assert _st(board.root, *TASK, "it-1", "--priority", "1") == cli.OK
    assert "raised" not in eph.tickets(board.root)[0]


@pytest.mark.parametrize("old,current", [(2, 1), (1, 2), (1, 1)])
def test_requeue_follows_the_item_priority(board, old, current):
    board.put("it-1", old)
    assert _st(board.root, *TASK, "it-1") == cli.OK
    (ticket,) = eph.tickets(board.root)
    assert ticket["priority"] == old
    with eph.lock(board.root):
        eph.drop(board.root, ticket["id"], "fixture", cli.time.time())
    board.put("it-1", current)
    assert _st(board.root, "--requeue", ticket["id"]) == cli.OK
    (new,) = eph.tickets(board.root)
    assert new["priority"] == current and "raised" not in new


def test_requeue_revalidates_the_original_raise(board):
    board.put("it-1", 2)
    assert _st(board.root, *TASK, "it-1", "--priority", "1", *WHY) == cli.OK
    # The item briefly outranked the raise before the ticket was dropped.
    qp.listed(board.root, [_row("it-1", 0)], cli.time.time())
    (ticket,) = eph.tickets(board.root)
    assert ticket["priority"] == 0
    with eph.lock(board.root):
        eph.drop(board.root, ticket["id"], "fixture", cli.time.time())
    board.put("it-1", 3)
    assert _st(board.root, "--requeue", ticket["id"]) == cli.OK
    (new,) = eph.tickets(board.root)
    assert new["priority"] == 1
    assert new["raised"]["from"] == 3 and new["raised"]["reason"] == WHY[1]


def test_an_automatic_review_without_a_number_takes_the_items(board):
    board.put("it-1", 1)
    assert _st(board.root, "--ephemeral", "--job", "review", "--repo", "o/n", "--pr", "7",
               "--head", "a" * 40, "--item", "it-1") == cli.OK
    (ticket,) = eph.tickets(board.root)
    assert (ticket["job"], ticket["priority"], ticket["item_priority"]) == ("review", 1, 1)


def test_an_item_nobody_can_read_takes_its_last_known_number_or_the_middle(board):
    lost_starts.save_board(board.root, [_row("it-1", 0)], now=NOW)
    assert _st(board.root, *TASK, "it-1") == cli.OK
    assert _st(board.root, *TASK, "it-2") == cli.OK
    known, unread = eph.tickets(board.root)
    assert (known["item"], known["priority"]) == ("it-1", 0)
    assert unread["item_unread"] and eph._priority(unread) == eph.UNREAD


def test_the_drain_starts_the_item_that_is_highest_now(board):
    board.put("it-first", 1)
    board.put("it-late", 2)
    board.put("it-parked", 2)
    for item in ("it-first", "it-late", "it-parked"):
        assert _st(board.root, *TASK, item) == cli.OK
    board.put("it-late", 0)
    board.put("it-parked", 0, labels=("parked:by-design",))
    _stop_running(board.root)
    assert _st(board.root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(board.root)] == ["it-late"]
    assert eph.live(board.root)[0]["priority"] == 0
    assert _order(board.root) == [("it-parked", 0), ("it-first", 1)]


@pytest.mark.parametrize("competitor,floor", [(True, None), (True, 1), (False, 1)])
def test_launch_rechecks_order_and_keeps_demoted_ticket(board, monkeypatch, competitor, floor):
    from shantytown import governor as gov
    root = board.root
    for item in (["it-a", "it-b"] if competitor else ["it-a"]):
        board.put(item, 1)
        assert _st(root, *TASK, item) == cli.OK
    qp.listed(root, [vars(i) for i in board.items.values()], cli.time.time())
    first = eph.tickets(root)[0]
    board.put("it-a", 2)
    _stop_running(root)
    checked = []
    tier = gov.Tier(at=50, min_priority=floor)
    verdict = gov.Verdict(gov.Reading(pct=60), pct=60, tier=tier, engaged=(tier,))
    original = cli._spawn_governor_refusal
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda *args: "")
    monkeypatch.setattr(cli, "_governors", lambda a: (types.SimpleNamespace(), {"base": True}))
    monkeypatch.setattr(cli, "_governor_for", lambda *args: ("base", None, verdict))

    def governor(a, card):
        rec = getattr(a, "_spawn_candidate_record", None)
        if rec:
            level = a._spawn_item_snapshot.priority
            checked.append((rec["item"], rec["priority"], level))
            return original(a, card)
        return ""

    monkeypatch.setattr(cli, "_spawn_governor_refusal", governor)
    monkeypatch.setattr(qp, "read_items", lambda *args: pytest.fail("unexpected batch"))
    assert _st(root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(root)] == (["it-b"] if competitor else [])
    assert _order(root) == [("it-a", 2)]
    kept, = eph.tickets(root)
    assert kept["state"] == eph.QUEUED and kept["enqueued_at"] == first["enqueued_at"]
    assert checked == ([("it-b", 1, 1)] if competitor else [("it-a", 2, 2)])
    if not competitor:
        assert kept["not_before"] > cli.time.time()
        monkeypatch.setattr(cli.time, "time", lambda: kept["not_before"] + 1)
        qp.listed(root, [vars(i) for i in board.items.values()], cli.time.time())
        assert _st(root, "--drain") == cli.OK
        assert _order(root) == [("it-a", 2)]
        assert checked == [("it-a", 2, 2)] * 2


def test_an_unreadable_item_starts_nothing_and_its_priority_counts_once_it_is_read(board, monkeypatch):
    for item in ("it-a", "it-b"):
        board.put(item, 1)
        assert _st(board.root, *TASK, item) == cli.OK
    qp.listed(board.root, [vars(i) for i in board.items.values()], cli.time.time())
    board.put("it-a", 2)
    _stop_running(board.root)
    with monkeypatch.context() as gap:
        gap.setattr(cli, "_spawn_item_context", lambda a, item: "")
        assert _st(board.root, "--drain") == cli.OK
    # Only the item may say how its job must work, so neither ticket starts.
    assert eph.live(board.root) == [] and len(_order(board.root)) == 2
    with eph.lock(board.root):
        for ticket in eph.tickets(board.root):
            eph._put(board.root, dict(ticket, not_before=None))
    assert _st(board.root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(board.root)] == ["it-b"]
    assert _order(board.root) == [("it-a", 2)]


@pytest.mark.parametrize("step", ["drain", "retry", "refused", "recover", "pool"])
def test_raise_survives_item_promotion(board, store, monkeypatch, step):
    root, panes, launched = store
    board.put("it-1", 3)
    assert _st(root, *TASK, "it-1", "--harness", "codex", "--priority", "1", *WHY) == cli.OK
    assert _order(root) == [("it-1", 1)]
    raised = eph.tickets(root)[0]["raised"]
    board.put("it-1", 0)
    _stop_running(root)
    now = cli.time.time()
    qp.listed(root, [vars(board.items["it-1"])], now)
    assert _order(root) == [("it-1", 0)]

    if step == "recover":
        assert _claim(root, now)[0] == "it-1"
        _, notes = eph.claim_next(root, now=now, cap=1, item_state=lambda _: "open",
                                  pid_alive=lambda _: False, host_hold="busy")
        assert any("claimer gone" in line for line in notes)
    else:
        if step == "refused":
            panes.behaviour.update(rc=cli.REFUSED, delivered=False,
                                   during=lambda a: setattr(a, "_admission_busy", True))
        elif step == "pool":
            attempts = []

            def full(*args, **kwargs):
                attempts.append(kwargs["priority"])
                raise eph.OverCap("last slot taken")

            monkeypatch.setattr(eph, "plan", full)
        assert _st(root, "--drain") == cli.OK
        if step == "pool":
            assert attempts == [0]
        elif step == "refused":
            assert launched and not eph.live(root)
        else:
            job, = eph.live(root)
            if step == "retry":
                assert _st(root, "--retry", job["name"]) == cli.OK
                job, = eph.live(root)
            assert job["priority"] == 0 and not eph.raised_text(job)
            eph.record_result(root, job["name"], "failed", "ended", "usage limit", cli.time.time())
            eph.teardown(root, job["name"], kill_session=lambda _: None)

    board.put("it-1", 3)
    qp.listed(root, [vars(board.items["it-1"])], cli.time.time() + 1)
    ticket, = eph.tickets(root)
    assert (ticket["priority"], ticket["item_priority"]) == (1, 3)
    assert ticket["raised"] == raised
    assert WHY[1] in eph.raised_text(ticket)


def test_a_requeued_and_a_usage_limited_job_stand_at_the_item(board):
    rec = _rec(board.root, item="it-1", harness="codex", priority=0, ended_at=NOW, spawned_by="boss",
               raised={"from": 3, "to": 1, "by": "boss", "at": NOW, "reason": "x"})
    carried = eph._usage_ticket(dict(rec, item_priority=0, item_priority_at=NOW - 5))
    assert carried["item_priority_at"] == NOW - 5
    assert qp.place(carried, 3, NOW - 10)["priority"] == 0
    ticket = qp.place(eph._usage_ticket(rec), 3, NOW)
    assert (ticket["priority"], ticket["item_priority"]) == (1, 3)
    ticket = qp.place(eph._usage_ticket({k: v for k, v in rec.items() if k != "raised"}), 3, NOW)
    assert ticket["priority"] == 3


def test_a_setting_only_role_gets_the_items_p0_and_may_not_raise(worker, monkeypatch, capsys):  # noqa: F811
    level = {"it-0": 2, "it-p0": 0, "it-2": 2}
    monkeypatch.setattr(cli, "_spawn_item_context", lambda a, item: setattr(
        a, "_spawn_item_snapshot", WorkItem(item, priority=level[item])) or "context")
    _allow(worker.root, 'jobs = ["worker"]\n')
    assert _st(worker.root, *TASK, "it-0") == cli.OK                    # fills the pool
    assert _st(worker.root, *TASK, "it-p0", "--priority", "0") == cli.OK
    for asked in ("0", "1"):
        capsys.readouterr()
        assert _st(worker.root, *TASK, "it-2", "--priority", asked, *WHY) == cli.REFUSED
        assert f"--priority {asked} needs the administrator or a lead" in capsys.readouterr().err
    assert _order(worker.root) == [("it-p0", 0)]


# --- it moves without waiting for a drain ---------------------------------------------

def test_the_tend_listing_moves_the_queue_and_starts_the_drain_for_a_new_p0(board, monkeypatch):
    monkeypatch.setattr(queue_wake, "state", lambda root: queue_wake.CLEAR)
    board.put("it-1", 2)
    _ticket(board.root, "it-1", board.items["it-1"].priority, NOW, "a" * 12)
    board.put("it-1", 0)
    assert _order(board.root) == [("it-1", 2)] and not board.kicks
    log = []
    cli._board_listed(board.root, [vars(board.items["it-1"])], NOW + 1, log.append)
    assert _order(board.root) == [("it-1", 0)] and len(board.kicks) == 1 and log == []
    assert lost_starts._board(board.root, [])[1]["it-1"]["priority"] == 0
    # Once, not on every pass, and not while nothing could start.
    cli._board_listed(board.root, [_row("it-1", 0)], NOW + 2, log.append)
    cli._board_listed(board.root, [_row("it-1", 2)], NOW + 3, log.append)
    monkeypatch.setattr(queue_wake, "state", lambda root: queue_wake.NOTHING)
    cli._board_listed(board.root, [_row("it-1", 0)], NOW + 4, log.append)
    assert len(board.kicks) == 1
    monkeypatch.setattr(qp, "listed", lambda *a: 1 / 0)
    cli._board_listed(board.root, [_row("it-1", 0)], NOW + 5, log.append)
    assert "NOT followed (ZeroDivisionError" in log[0]


def test_the_list_shows_how_many_tickets_run_on_p0(board, capsys):
    board.put("it-1", 0)
    assert _st(board.root, *TASK, "it-1") == cli.OK
    capsys.readouterr()
    assert _st(board.root, "--list") == cli.OK
    assert "queue: 1 of 1 ticket(s) run on P0 (it-1)" in capsys.readouterr().out
    assert _st(board.root, "--list", "--json") == cli.OK
    (ticket,) = [r for r in json.loads(capsys.readouterr().out) if r["state"] == eph.QUEUED]
    assert (ticket["priority"], ticket["item_priority"]) == (0, 0)


def test_newer_listing_wins_during_blocker_resolution(tmp_path, monkeypatch):
    monkeypatch.setattr(eph, "kick_drain", lambda root: True)
    _ticket(tmp_path, "it-1", 2, NOW, "a" * 12)
    log = []

    def dependencies(ids):
        cli._board_listed(tmp_path, [_row("it-1", 0)], NOW + 2, log.append)
        return []

    tracker = types.SimpleNamespace(board_dependencies=dependencies)
    old = _row("it-1", 1, labels=["directive"], dependency_count=1)
    cli._board_listed(tmp_path, [old], NOW + 1, log.append, tracker=tracker)
    assert not log
    assert lost_starts._board(tmp_path, [])[1]["it-1"]["priority"] == 0
    assert _order(tmp_path) == [("it-1", 0)]


def test_late_listing_cannot_replace_fallback_or_newer_claim(board):
    cli._board_listed(board.root, [_row("it-1", 2)], NOW, pytest.fail)
    cli._board_listed(board.root, [_row("it-1", 3)], NOW - 1, pytest.fail)
    assert qp.last_known(board.root, "it-1") == (2, NOW)
    args = types.SimpleNamespace(root=board.root, priority=None)
    req = eph.Request("task", "it-1")
    claimed = qp.place({}, 0, NOW + 1)
    replacement = cli._spawn_relaunch_ticket(
        args, {"harness": "codex"}, req, "boss", claimed, read=True)
    assert (replacement["priority"], replacement["item_priority_at"]) == (0, NOW + 1)


def test_spawn_keeps_the_start_of_the_context_read(board, monkeypatch):
    board.put("it-1", 2)
    context = cli._spawn_item_context
    clock = [NOW]
    monkeypatch.setattr(cli.time, "time", lambda: clock[0])

    def slow_context(a, item):
        clock[0] += 10
        return context(a, item)

    monkeypatch.setattr(cli, "_spawn_item_context", slow_context)
    assert _st(board.root, *TASK, "it-1") == cli.OK
    ticket, = eph.tickets(board.root)
    assert ticket["item_priority_at"] == NOW < ticket["enqueued_at"]
    qp.listed(board.root, [_row("it-1", 0)], NOW + 5)
    assert _order(board.root) == [("it-1", 0)]


def test_ready_event_preserves_observation_across_admission(tmp_path):
    event = dict(item="it-1", event_id="ready", revision="v1")
    ticket, why = recruit.enqueue_ready_work(
        tmp_path, config.Ephemeral(max_agents=10), event, _row("it-1", 2, repo="o/n"),
        admits=lambda h: True, observed_at=NOW, now=NOW + 10)
    assert ticket, why
    assert ticket["item_priority_at"] == NOW and ticket["enqueued_at"] == NOW + 10
    qp.listed(tmp_path, [_row("it-1", 0)], NOW + 5)
    assert _order(tmp_path) == [("it-1", 0)]

@pytest.mark.parametrize("bound", [False, True])
def test_retry_relaunch_uses_the_item_or_first_member_read_time(bound):
    req = eph.Request("task", "it-1", bound_members=("it-2", "it-3") if bound else ())
    args = types.SimpleNamespace(priority=None, _spawn_priority_at=NOW,
                                 _spawn_item_snapshot=WorkItem("it-1", title="t", priority=2),
                                 _bound_first=WorkItem("it-2", title="t", priority=1) if bound else None)
    cli._spawn_keep_priority(args, {"item": "it-1", "priority": 0})
    assert args._kept_priority == 0 and args._raised is None
    ticket = cli._spawn_relaunch_ticket(args, {"harness": "codex", "attempt": 2}, req, "boss", None)
    assert ticket["priority"] == (1 if bound else 2)
    assert ticket["item_priority_at"] == NOW


def _configure_dream_drain(root):
    with (root / "shantytown.toml").open("a") as config:
        config.write("""
[dream.sprint]
enabled = true
drain_pct = { codex = 80 }
priority_max = 1
""")


@pytest.mark.parametrize("level", [1, 2, None])
def test_dream_drain_with_offline_administrator(board, level):
    root = board.root
    _configure_dream_drain(root)
    _stop_running(root)
    (root / "dream-sprint.json").write_text('{"drains":{"codex":{"since":100}}}')
    if level is not None:
        board.put("candidate", level)
    flags = ("--priority", "0", *WHY) if level is None else ()
    assert _st(root, *TASK, "candidate", "--harness", "codex", *flags) == cli.OK
    if level == 1:
        (job,) = eph.live(root)
        assert job["administrator"] == "boss"
        assert board.launched[0].name == job["name"]
    else:
        assert not board.launched
        assert _order(root) == [("candidate", 0 if level is None else level)]


def test_dream_drain_refuses_retry_before_ending_live_job(board, capsys):
    root = board.root
    _configure_dream_drain(root)
    _stop_running(root)
    board.put("routine", 2)
    assert _st(root, *TASK, "routine", "--harness", "codex") == cli.OK
    (job,) = eph.live(root)
    (root / "dream-sprint.json").write_text('{"drains":{"codex":{"since":100}}}')
    assert _st(root, "--retry", job["name"]) == cli.REFUSED
    assert "dream drain" in capsys.readouterr().err
    assert eph.live(root) == [job]
    assert not eph.tickets(root)


@pytest.mark.parametrize("moment", ["before the original ends", "after the original ends"])
def test_dream_drain_that_starts_during_a_replacement_keeps_the_retry(
        board, monkeypatch, capsys, moment):
    """The original ended, then planning read the new drain and refused its
    replacement. A retry cannot queue, so the work was lost."""
    from concurrent.futures import ThreadPoolExecutor
    from test_weekly_retro import make_fleet
    from shantytown import dream_drain
    root = board.root
    _configure_dream_drain(root)
    _stop_running(root)
    board.put("routine", 2)
    assert _st(root, *TASK, "routine", "--harness", "codex") == cli.OK
    (job,) = eph.live(root)
    fleet, end, swept = make_fleet(root), cli._spawn_end, []
    for card in fleet.reg.all().exact():
        card.harness = "claude"

    def sweep():
        # The real sweep with its own locks, joined here so the order is fixed.
        with ThreadPoolExecutor(1) as tend:
            swept.append(tend.submit(fleet.tick, codex=90).result(timeout=30))
        assert swept == [[]] and dream_drain.pool_limit(root, "codex") == 1

    def racing_end(a, name, *args, **kwargs):
        first = name == job["name"] and not swept
        if first and moment.startswith("before"):
            sweep()
        ended = end(a, name, *args, **kwargs)
        if first and moment.startswith("after"):
            sweep()
        return ended

    monkeypatch.setattr(cli, "_spawn_end", racing_end)
    assert dream_drain.pool_limit(root, "codex") is None
    assert _st(root, "--retry", job["name"]) == cli.OK, capsys.readouterr().err
    (replacement,) = eph.live(root)
    assert (replacement["item"], replacement["retry_of"]) == ("routine", job["name"])
    assert eph.read(root, job["name"])["state"] == eph.DONE
    # The decision covers that one replacement. The next launch meets the drain.
    assert _st(root, "--retry", replacement["name"]) == cli.REFUSED
    assert "dream drain" in capsys.readouterr().err
    assert eph.live(root) == [replacement]
    _stop_running(root)
    board.put("other", 2)
    assert _st(root, *TASK, "other", "--harness", "codex") == cli.OK
    assert not eph.live(root) and _order(root) == [("other", 2)]


@pytest.mark.parametrize("level, finished, rc", [
    (1, False, cli.OK), (1, True, cli.OK), (2, True, cli.REFUSED)])
def test_retry_during_a_dream_drain_follows_the_item_level(board, capsys, level, finished, rc):
    root = board.root
    _configure_dream_drain(root)
    _stop_running(root)
    board.put("candidate", level)
    assert _st(root, *TASK, "candidate", "--harness", "codex") == cli.OK
    (job,) = eph.live(root)
    if finished:
        # Nothing is replaced here, so planning alone decides.
        _stop_running(root)
    (root / "dream-sprint.json").write_text('{"drains":{"codex":{"since":100}}}')
    assert _st(root, "--retry", job["name"]) == rc
    assert [r["retry_of"] for r in eph.live(root)] == ([job["name"]] if rc == cli.OK else [])
    assert ("dream drain" in capsys.readouterr().err) == (rc == cli.REFUSED)


def test_dream_drain_passes_over_raised_routine_item_for_eligible_job(board):
    root = board.root
    _configure_dream_drain(root)
    board.put("routine", 2)
    board.put("urgent", 1)
    assert _st(root, *TASK, "routine", "--harness", "codex", "--priority", "0", *WHY) == cli.OK
    assert _st(root, *TASK, "urgent", "--harness", "codex") == cli.OK
    assert _order(root) == [("routine", 0), ("urgent", 1)]
    (root / "dream-sprint.json").write_text('{"drains":{"codex":{"since":100}}}')
    _stop_running(root)
    assert _st(root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(root)] == ["urgent"]
    assert _order(root) == [("routine", 0)]


def _draining_board(board, *, harnesses=("codex",), extra=""):
    """A real sweep that started a drain, and one routine ticket it holds per harness."""
    from test_weekly_retro import make_fleet
    from test_weekly_retro import NOW as START
    from shantytown.governor import Reading
    root = board.root
    _configure_dream_drain(root)
    path = root / "shantytown.toml"
    path.write_text(path.read_text().replace(
        "{ codex = 80 }", "{ codex = 80, claude = 80 }") + extra)
    _stop_running(root)
    fleet = make_fleet(root)
    for card in fleet.reg.all().exact():
        card.pane = None
    usage = {{"claude": "base"}.get(h, h): Reading(pct=90, at=START, reset_at=START + 100)
             for h in harnesses}
    assert fleet.tick(**usage) == []
    assert set(fleet.state()["drains"]) == set(harnesses)
    for h in harnesses:
        board.put(f"routine-{h}", 2)
        assert _st(root, *TASK, f"routine-{h}", "--harness", h) == cli.OK
    assert not eph.live(root) and len(eph.tickets(root)) == len(harnesses)
    board.kicks.clear()
    return fleet


def test_the_end_of_a_dream_drain_starts_the_held_ticket(board, monkeypatch):
    """Nothing else announces the end of a drain: on an idle host no job ends,
    so the ticket waited in a free slot until an unrelated spawn."""
    import fcntl
    root, fleet = board.root, _draining_board(board)
    seen = []

    def kick(kicked):
        # A drain reads the saved state and may outlive this pass.
        with (root / "weekly-retro.lock").open("r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        seen.append((kicked, fleet.state()["drains"]))
        return _st(kicked, "--drain") == cli.OK

    monkeypatch.setattr(eph, "kick_drain", kick)
    assert fleet.tick(50, codex=91) == [] and not seen      # the same drain goes on
    assert fleet.tick(101, codex=1) == []
    assert seen == [(root, {})]
    assert [r["item"] for r in eph.live(root)] == ["routine-codex"]
    assert not eph.tickets(root)
    assert fleet.tick(102, codex=1) == [] and len(seen) == 1  # once per ended drain


@pytest.mark.parametrize("saves", [0, 1])
def test_a_dream_drain_kicks_only_for_an_end_it_saved(board, monkeypatch, saves):
    from shantytown import sprint_boundary
    fleet, save, done = _draining_board(board), sprint_boundary._save, []

    def failing(path, data):
        if path.name == sprint_boundary.STATE_FILE:
            if len(done) == saves:
                raise OSError("disk full")
            done.append(path)
        save(path, data)

    monkeypatch.setattr(sprint_boundary, "_save", failing)
    assert any("check failed (OSError)" in line for line in fleet.tick(101, codex=1))
    # A later error must not hide an end that is already on disk: no later
    # pass sees that transition again.
    assert ("codex" in fleet.state()["drains"]) == (saves == 0)
    assert len(board.kicks) == saves
    monkeypatch.setattr(sprint_boundary, "_save", save)
    assert fleet.tick(102, codex=1) == []
    assert fleet.state()["drains"] == {} and len(board.kicks) == 1


def test_a_dream_drain_state_lost_during_the_pass_does_not_kick(board, monkeypatch):
    from shantytown import sprint_boundary
    fleet, save = _draining_board(board), sprint_boundary._save

    def torn(path, data):
        save(path, data)
        if path.name == sprint_boundary.STATE_FILE:
            path.write_text("{")

    monkeypatch.setattr(sprint_boundary, "_save", torn)
    fleet.tick(101, codex=1)
    assert not board.kicks      # an unreadable file proves no end


@pytest.mark.parametrize("case", ["unknown", "below the line before reset", "next window", "corrupt"])
def test_a_dream_drain_that_goes_on_does_not_kick(board, case):
    from test_weekly_retro import NOW as START, WEEK
    from shantytown.governor import Reading
    fleet = _draining_board(board)
    if case == "unknown":
        fleet.tick(101)
    elif case == "next window":
        # It ends and starts again within one pass, so nothing may launch.
        fleet.tick(101, codex=Reading(pct=85, at=START + 101, reset_at=START + WEEK))
        assert fleet.state()["drains"]["codex"]["since"] == START + 101
    elif case == "corrupt":
        (board.root / "dream-sprint.json").write_text("{")
        (line,) = fleet.tick(101, codex=1)
        # The administrator still hears about the broken file.
        assert any(line in m.body for m in fleet.box.unread("ops"))
    else:
        fleet.tick(50, codex=1)
    assert not board.kicks


def test_a_weekly_owner_does_not_kick_when_its_dream_drain_ends(board):
    # Its pool was never held by the drain.
    fleet = _draining_board(board)
    path = board.root / "shantytown.toml"
    path.write_text(path.read_text() + 'weekly = true\npodcast_to = "audio"\n')
    from test_weekly_retro import make_fleet
    weekly = make_fleet(board.root)
    for card in weekly.reg.all().exact():
        card.pane = None
    weekly.tick(101, codex=1)
    assert fleet.state()["drains"] == {} and not board.kicks


def test_the_end_of_one_dream_drain_leaves_the_other_harness_held(board, monkeypatch):
    fleet = _draining_board(board, harnesses=("codex", "claude"))
    monkeypatch.setattr(eph, "kick_drain", lambda root: _st(root, "--drain") == cli.OK)
    assert fleet.tick(50, codex=91, base=91) == []
    assert fleet.tick(101, codex=1) == []
    assert set(fleet.state()["drains"]) == {"claude"}
    assert [r["item"] for r in eph.live(board.root)] == ["routine-codex"]
    assert _order(board.root) == [("routine-claude", 2)]


@pytest.mark.parametrize("hold", ["paused", "cap", "disk"])
def test_the_kick_after_a_dream_drain_keeps_the_other_holds(board, monkeypatch, hold):
    from shantytown import disk
    root, fleet = board.root, _draining_board(board)
    if hold == "paused":
        assert _st(root, "--pool", "pause") == cli.OK
    elif hold == "cap":
        _rec(root, item="busy", priority=2, harness="claude")
    else:
        monkeypatch.setattr(disk, "read", lambda *a, **k: disk.Reading(
            disk.LOW, path="/", free_gb=1, floor_gb=10))
    before, ran = eph.live(root), []

    def kick(kicked):
        ran.append(_st(kicked, "--drain"))
        return True

    monkeypatch.setattr(eph, "kick_drain", kick)
    assert fleet.tick(101, codex=1) == [] and fleet.state()["drains"] == {}
    assert ran == [cli.OK]
    assert eph.live(root) == before and _order(root) == [("routine-codex", 2)]


def test_a_failed_kick_after_a_dream_drain_is_reported(board, monkeypatch):
    fleet = _draining_board(board)

    def broken(root):
        raise OSError("no process")

    monkeypatch.setattr(eph, "kick_drain", broken)
    (line,) = fleet.tick(101, codex=1)
    assert "queue" in line and "OSError" in line
    assert fleet.state()["drains"] == {}


DAMAGED = pytest.mark.parametrize("damaged", ["", "{", "[]", '{"drains": []}'])


def _damaged_sprint_state(board, damaged, *, weekly):
    root = board.root
    _configure_dream_drain(root)
    if weekly:
        with (root / "shantytown.toml").open("a") as toml:
            toml.write('weekly = true\npodcast_to = "audio"\n')
    (root / "dream-sprint.json").write_text(damaged)


@DAMAGED
@pytest.mark.parametrize("level", [0, 2])
def test_a_weekly_owner_starts_a_job_with_a_damaged_sprint_state(board, damaged, level):
    """A weekly drain never holds the pool, yet every launch read its state
    first: one damaged file stopped all jobs, P0 included."""
    root = board.root
    _damaged_sprint_state(board, damaged, weekly=True)
    _stop_running(root)
    board.put("candidate", level)
    assert _st(root, *TASK, "candidate", "--harness", "codex") == cli.OK
    (job,) = eph.live(root)
    assert job["item"] == "candidate" and board.launched[0].name == job["name"]
    assert not eph.tickets(root)
    # A replacement asks the same question before it ends the original.
    assert _st(root, "--retry", job["name"]) == cli.OK
    (replacement,) = eph.live(root)
    assert replacement["retry_of"] == job["name"]


def _queued_p1_and_p0(board):
    for item, level in (("next", 1), ("urgent", 0)):
        board.put(item, level)
        assert _st(board.root, *TASK, item, "--harness", "codex") == cli.OK
    assert _order(board.root) == [("urgent", 0), ("next", 1)]
    _stop_running(board.root)


@DAMAGED
def test_a_weekly_owner_drains_its_queue_with_a_damaged_sprint_state(board, damaged):
    root = board.root
    _queued_p1_and_p0(board)
    (_, waiting) = eph.tickets(root)
    _damaged_sprint_state(board, damaged, weekly=True)
    assert _st(root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(root)] == ["urgent"]
    (left,) = eph.tickets(root)
    assert (left["id"], left["item"], left["priority"]) == (waiting["id"], "next", 1)
    _stop_running(root)
    assert _st(root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(root)] == ["next"] and not eph.tickets(root)


@DAMAGED
def test_a_local_drain_starts_nothing_it_cannot_judge(board, damaged):
    """Without weekly the same file decides who may start, so damage still holds."""
    root = board.root
    _queued_p1_and_p0(board)
    before = [t["id"] for t in eph.tickets(root)]
    _damaged_sprint_state(board, damaged, weekly=False)
    _st(root, "--drain")
    assert not eph.live(root) and [t["id"] for t in eph.tickets(root)] == before
    board.put("direct", 0)
    with pytest.raises((ValueError, AttributeError)):
        _st(root, *TASK, "direct", "--harness", "codex")
    assert not eph.live(root) and [t["id"] for t in eph.tickets(root)] == before
