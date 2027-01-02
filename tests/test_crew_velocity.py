"""The velocity census and the revision-fenced stale-ready checker.

Every check here is shown saying no as well as yes: a partial read must make a
partial census, and every uncertain closure step must leave the item open.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from shantytown import config
from shantytown import crew_velocity as cv
from shantytown import velocity_forge as vf

NOW = 1_800_000_000


# ---------------------------------------------------------------- lanes

def _writer_totals(rows):
    return (sum(row["live_eph"] for row in rows.values()),
            sum(row["allowed"] for row in rows.values()))


@pytest.mark.parametrize("rooms, live, paused, expected", [
    ((12, 12), 5, False, (5, 8)),
    ((1, 12), 5, False, (5, 8)),
    ((0, 3), 5, False, (5, 3)),
    ((0, 0), 5, False, (5, 0)),
    ((12, 12), 5, True, (5, 0)),
    ((12, 12), 8, False, (8, 8)),
    ((12, 12), 9, False, (9, 8)),
])
def test_writer_counts_host_once(rooms, live, paused, expected):
    caps = {"claude": 12, "codex": 12}
    jobs = [{"harness": "codex"}] * live
    rows = cv.lane_rows(jobs, caps, host_cap=8, governor_room=dict(zip(caps, rooms)),
                        paused=paused)
    assert _writer_totals(rows) == expected


@pytest.mark.parametrize("urgent, host, cap, room, expected", [
    (2, 10, 12, 12, 8),  # only the reserve occupied
    (3, 10, 12, 12, 7),  # one P0 spills into ordinary capacity
    (1, 10, 4, 12, 2),   # harness reserves independently
    (2, 10, 12, 3, 1),   # governor has no reservation
])
def test_writer_excludes_reserved_occupants(urgent, host, cap, room, expected):
    jobs = [{"harness": "codex", "priority": 0}] * urgent
    rows = cv.lane_rows(jobs, {"codex": cap}, host_cap=host, priority_slots=2,
                        governor_room={"codex": room})
    assert _writer_totals(rows) == (0, expected)


def test_lane_allowance_is_bounded_by_governor_room():
    live = [{"name": "eph-a", "harness": "claude"}, {"name": "eph-b", "harness": "codex"}]
    rows = cv.lane_rows(live, {"claude": 6, "codex": 4}, host_cap=8,
                        governor_room={"claude": 2, "codex": None})
    assert rows == {"claude": {"live_eph": 1, "allowed": 2},
                    "codex": {"live_eph": 1, "allowed": 4}}


def test_lane_room_never_negative_and_pause_zeroes_allowance():
    rows = cv.lane_rows([], {"claude": 6}, host_cap=8, governor_room={"claude": -3})
    assert rows["claude"]["allowed"] == 0
    rows = cv.lane_rows([], {"claude": 6}, host_cap=8, governor_room={"claude": None},
                        paused=True)
    assert rows["claude"]["allowed"] == 0


def test_lane_without_governor_reading_or_unknown_harness_is_unknown():
    with pytest.raises(cv.Unknown):
        cv.lane_rows([], {"claude": 6}, host_cap=8, governor_room={})
    with pytest.raises(cv.Unknown):
        cv.lane_rows([{"name": "x", "harness": "opencode"}], {"claude": 6}, host_cap=8,
                     governor_room={"claude": None})


# ---------------------------------------------------------------- ready & idle

def test_ready_priority_ignores_unstated_priority():
    rows = [{"priority": 0}, {"priority": 1}, {"priority": 1}, {"priority": None}, {}]
    assert cv.ready_priority(rows) == (1, 2)


def test_idle_clock_starts_at_zero_and_accrues():
    obs = {"owen": cv.LeadObservation(ready=2, live_jobs=0, last_dispatch=NOW - 7200)}
    seconds, state = cv.advance_idle({}, obs, NOW)
    assert seconds == {"owen": 0} and state == {"owen": NOW}
    seconds, state = cv.advance_idle(state, obs, NOW + 1260)
    assert seconds == {"owen": 1260} and state == {"owen": NOW}


@pytest.mark.parametrize("obs", [
    cv.LeadObservation(ready=0, live_jobs=0, last_dispatch=None),   # empty queue
    cv.LeadObservation(ready=3, live_jobs=1, last_dispatch=None),   # working
])
def test_idle_clock_resets(obs):
    seconds, state = cv.advance_idle({"owen": NOW - 3600}, {"owen": obs}, NOW)
    assert seconds == {"owen": 0} and "owen" not in state


def test_idle_clock_restarts_on_new_dispatch():
    obs = {"owen": cv.LeadObservation(ready=1, live_jobs=0, last_dispatch=NOW - 60)}
    seconds, state = cv.advance_idle({"owen": NOW - 3600}, obs, NOW)
    assert seconds == {"owen": 60} and state == {"owen": NOW - 60}


def test_lead_observations_count_only_own_work():
    rows = [{"id": "a", "assignee": "owen"}, {"id": "b", "assignee": "grant"}]
    recs = [{"name": "eph-1", "spawned_by": "owen", "spawned_at": NOW - 10},
            {"name": "eph-2", "spawned_by": "grant", "spawned_at": NOW - 5}]
    obs = cv.lead_observations(["owen"], rows, recs, {"eph-2"}, [])
    assert obs == {"owen": cv.LeadObservation(ready=1, live_jobs=0, last_dispatch=NOW - 10)}


# ---------------------------------------------------------------- repositories

def test_repo_windows_exclude_left_endpoint_and_include_cutoff():
    since = NOW - cv.MERGE_COVERAGE_S - 10
    row = cv.repo_row(since, [since, since + 1, NOW, NOW + 1],
                      [("c1", NOW), ("c1", NOW - 5), ("c2", NOW - cv.COMMENT_COVERAGE_S),
                       ("c3", NOW - cv.COMMENT_COVERAGE_S + 1), ("c4", NOW + 1)], NOW)
    assert row["merges"] == [NOW, since + 1]
    # c1 deduplicated by source ID, c2 on the left endpoint, c4 after cutoff.
    assert sorted(row["comments"]) == [NOW - cv.COMMENT_COVERAGE_S + 1, NOW]


def test_repo_short_coverage_is_unknown():
    with pytest.raises(cv.Unknown):
        cv.repo_row(NOW - 7 * 86400, [], [], NOW)


class Run:
    def __init__(self, *outputs):
        self.outputs, self.calls = list(outputs), []

    def __call__(self, argv, **_kw):
        self.calls.append(argv)
        code, out = self.outputs.pop(0)
        return subprocess.CompletedProcess(argv, code, out, "")


# ---------------------------------------------------------------- tend callback

def _sources(**over):
    base = dict(
        lanes=lambda: {"claude": {"live_eph": 1, "allowed": 4}},
        ready_rows=lambda: [{"id": "a", "priority": 0, "assignee": "owen"}],
        leads=lambda: {"owen": cv.LeadObservation(1, 0, None)},
        repo_events=lambda repo, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                     [cutoff], [], cutoff),
        repos=lambda: {"o/r": "source"},
        stale=lambda rows: {"merged_on_main": 0, "unverified": 0, "closed": 0})
    base.update(over)
    return cv.Sources(**base)


@pytest.mark.parametrize("source, step", [
    ("lanes", "lanes"), ("ready_rows", "ready items"), ("leads", "leads"),
    ("repos", "repositories"), ("repo_events", "repositories"), ("stale", "merged items"),
])
def test_a_partial_census_names_the_failed_step_and_its_cause(tmp_path, source, step):
    def broken(*_args):
        raise RuntimeError("read refused")

    out = tmp_path / "census.json"
    msg = cv.tend_callback(tmp_path, out, _sources(**{source: broken}), now=1000)
    assert json.loads(out.read_text())["why"] == f"{step}: RuntimeError: read refused"
    assert f"({step}: RuntimeError: read refused)" in msg


def test_nothing_can_be_closed_before_the_ready_counts_are_proven(tmp_path):
    swept = []
    cv.tend_callback(tmp_path, tmp_path / "census.json", _sources(
        ready_rows=lambda: [None],
        stale=lambda rows: swept.append(rows)), now=1000)
    assert swept == []


def test_callback_writes_complete_census_and_invokes_writer(tmp_path):
    out = tmp_path / "census" / "velocity.json"
    run = Run((0, ""))
    msg = cv.tend_callback(tmp_path, out, _sources(), writer="/usr/local/libexec/crew-velocity",
                           now=NOW, run=run)
    assert msg == "census published"
    data = json.loads(out.read_text())
    assert data["schema"] == "crew-velocity/v1" and data["complete"] is True
    assert data["timestamp"] == NOW and data["ready_p0"] == 1 and data["ready_p1"] == 0
    assert set(data) == {"schema", "complete", "timestamp", "lanes", "ready_p0", "ready_p1",
                         "merged_on_main", "unverified", "idle_with_ready_seconds", "repos"}
    assert run.calls == [["/usr/local/libexec/crew-velocity", str(out)]]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert sorted(p.name for p in out.parent.iterdir()) == ["velocity.json"]


def _boom():
    raise cv.Unknown("tracker unreadable")


@pytest.mark.parametrize("over", [
    dict(lanes=_boom), dict(ready_rows=_boom), dict(leads=lambda: {}),
    dict(lanes=lambda: {}), dict(repos=dict),
    dict(repo_events=lambda repo, cutoff: _boom()),
    dict(repos=_boom),
    dict(stale=lambda rows: _boom()),
    dict(leads=lambda: {'a"b': cv.LeadObservation(1, 0, None)}),
])
def test_any_unknown_source_publishes_partial_census(tmp_path, over):
    out = tmp_path / "velocity.json"
    cv.tend_callback(tmp_path, out, _sources(), now=NOW)        # a good one first
    msg = cv.tend_callback(tmp_path, out, _sources(**over), now=NOW + 300)
    assert msg.startswith("census PARTIAL")
    data = json.loads(out.read_text())
    assert data["complete"] is False and data["timestamp"] == NOW + 300


def test_an_unexpected_failure_logs_its_message_once_bounded_and_masked(tmp_path):
    def refused():
        raise RuntimeError("br ready failed: push read UNKNOWN [reason=proof_budget]\n"
                           "Authorization: Bearer abc123short\n" + "x" * 900)

    out = tmp_path / "velocity.json"
    msg = cv.tend_callback(tmp_path, out, _sources(ready_rows=refused), now=NOW)
    assert msg.startswith("census PARTIAL (ready items: RuntimeError: br ready failed: push read UNKNOWN "
                          "[reason=proof_budget]"), msg
    assert "abc123short" not in msg and "\n" not in msg and len(msg) < 400
    data = json.loads(out.read_text())
    assert data["complete"] is False and "abc123short" not in data["why"]


def test_a_failure_without_a_message_still_names_its_type(tmp_path):
    def silent():
        raise RuntimeError

    msg = cv.tend_callback(tmp_path, tmp_path / "v.json", _sources(lanes=silent), now=NOW)
    assert msg.startswith("census PARTIAL (lanes: RuntimeError)"), msg


def test_partial_pass_does_not_touch_idle_clock(tmp_path):
    out = tmp_path / "velocity.json"
    cv.tend_callback(tmp_path, out, _sources(), now=NOW)
    idle = tmp_path / "velocity" / "idle.json"
    before = idle.read_text()
    cv.tend_callback(tmp_path, out, _sources(repos=dict), now=NOW + 600)
    assert idle.read_text() == before
    cv.tend_callback(tmp_path, out, _sources(), now=NOW + 900)
    assert json.loads(out.read_text())["idle_with_ready_seconds"] == {"owen": 900}


def test_writer_failure_is_reported(tmp_path):
    msg = cv.tend_callback(tmp_path, tmp_path / "v.json", _sources(), writer="/x", now=NOW,
                           run=Run((3, "")))
    assert msg == "writer exited 3"


def test_atomic_write_never_leaves_a_torn_file(tmp_path, monkeypatch):
    target = tmp_path / "v.json"
    cv.write_private_json(target, {"old": True})

    def fail(*_a, **_k):
        raise OSError("disk full")
    monkeypatch.setattr(cv.os, "replace", fail)
    with pytest.raises(OSError):
        cv.write_private_json(target, {"new": True})
    assert json.loads(target.read_text()) == {"old": True}
    assert [p.name for p in tmp_path.iterdir()] == ["v.json"]


# ---------------------------------------------------------------- stale ready

class Board:
    """A fake tracker with seeds' fenced close: one transaction that closes the
    item and commits the comment, refused (nothing written) on a stale fence."""

    def __init__(self, **items):
        self.items = {k: replace(v, comments=v.comments or ()) for k, v in items.items()}
        self.closes, self.attempts = [], []
        self.before_close = lambda item_id: None

    def read(self, item_id):
        return self.items[item_id]

    def close(self, item_id, body, if_revision, closed_children):
        self.attempts.append((item_id, if_revision))
        self.before_close(item_id)
        item = self.items[item_id]
        if (item.revision != if_revision or item.open_children != 0
                or item.closed_children != closed_children):
            raise cv.CloseConflict(item_id)
        self.closes.append((item_id, body))
        self.items[item_id] = replace(item, status="closed", revision=item.revision + 1,
                                      comments=item.comments + (body,))


OPEN = cv.ItemRead("w-1", 7, "open", open_children=0, closed_children=())
SHA = "a" * 40
WHOLE = cv.MergeProof("merged", "o/r", SHA, whole_scope=True, proof=f"o/r#5@{SHA}")
BODY = f"Merged on main: o/r#5@{SHA}"


def _checker(tmp_path, board, proof=WHOLE, *, write=True, fences=True):
    proofs = proof if callable(proof) else (lambda _id: proof)
    return cv.StaleReady(tmp_path / "stale.json", board.read, proofs,
                         close=board.close if write else None, fences_children=fences)


def test_closes_with_one_fenced_write_and_reads_it_back(tmp_path):
    board = Board(**{"w-1": OPEN})
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got == {"merged_on_main": 1, "unverified": 0, "closed": 1}
    assert board.attempts == [("w-1", 7)] and board.closes == [("w-1", BODY)]
    row = json.loads((tmp_path / "stale.json").read_text())["w-1"]
    assert row["state"] == "closed" and row["closed_revision"] == 8 and row["ref"] == SHA


def test_revision_change_before_close_writes_nothing(tmp_path):
    board = Board(**{"w-1": OPEN})

    def edit(item_id):
        # Someone relabels the item between our read and our close.
        board.items[item_id] = replace(board.items[item_id], revision=8)
    board.before_close = edit
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["closed"] == 0 and got["unverified"] == 1
    assert board.closes == [] and board.items["w-1"].status == "open"
    # The refused fence is not retried on the same evidence.
    board.before_close = lambda _id: None
    assert _checker(tmp_path, board).sweep(["w-1"])["closed"] == 0
    assert board.closes == [] and len(board.attempts) == 1


def test_child_opened_during_close_is_flagged_not_hidden(tmp_path):
    board = Board(**{"w-1": OPEN})

    def child(item_id):
        # A child appears; like seeds, the parent's revision does not move.
        board.items[item_id] = replace(board.items[item_id], open_children=1)
    board.before_close = child
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["closed"] == 0 and got["unverified"] == 1
    row = json.loads((tmp_path / "stale.json").read_text())["w-1"]
    assert row["state"] == "unverified" and not board.closes


def test_no_close_when_the_fence_does_not_cover_children(tmp_path):
    board = Board(**{"w-1": OPEN})
    got = _checker(tmp_path, board, fences=False).sweep(["w-1"])
    assert got == {"merged_on_main": 1, "unverified": 1, "closed": 0}
    assert board.attempts == []
    row = json.loads((tmp_path / "stale.json").read_text())["w-1"]
    assert row["why"] == "close fence does not cover children"


def test_duplicate_cycles_close_once(tmp_path):
    board = Board(**{"w-1": OPEN})
    assert _checker(tmp_path, board).sweep(["w-1"])["closed"] == 1
    # A stale ready snapshot offers the item again: it reads closed, no write.
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["closed"] == 0 and got["unverified"] == 0
    assert len(board.attempts) == 1 and len(board.closes) == 1


def test_concurrent_pass_that_already_closed_is_read_back(tmp_path):
    board = Board(**{"w-1": OPEN})

    def other_pass(item_id):
        # Another tend pass closed it first with the same evidence.
        board.items[item_id] = replace(board.items[item_id], status="closed", revision=8,
                                       comments=(BODY,))
    board.before_close = other_pass
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["closed"] == 1 and got["unverified"] == 0 and board.closes == []


def test_close_by_someone_else_is_not_claimed(tmp_path):
    board = Board(**{"w-1": OPEN})

    def human(item_id):
        # Closed by hand for another reason: our merged-ref comment is absent.
        board.items[item_id] = replace(board.items[item_id], status="closed", revision=8,
                                       comments=("superseded",))
    board.before_close = human
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["closed"] == 0 and got["unverified"] == 1 and board.closes == []


def test_lost_acknowledgement_is_read_back_and_never_resent(tmp_path):
    board = Board(**{"w-1": OPEN})
    real = board.close

    def lost(*args):
        real(*args)
        raise TimeoutError
    board.close = lost
    assert _checker(tmp_path, board).sweep(["w-1"])["unverified"] == 1
    board.close = real
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["closed"] == 1 and got["unverified"] == 0
    assert len(board.attempts) == 1


def test_unproven_close_is_reconciled_not_retried(tmp_path):
    board = Board(**{"w-1": OPEN})

    def lost(*_a):
        raise TimeoutError
    board.close = lost
    assert _checker(tmp_path, board).sweep(["w-1"])["unverified"] == 1
    board.close = Board.close.__get__(board)
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["unverified"] == 1 and board.closes == []


def test_crash_after_intent_reads_back_before_any_write(tmp_path):
    board = Board(**{"w-1": OPEN})
    cv.write_private_json(tmp_path / "stale.json", {"w-1": {
        "state": "closing", "fence": 7, "body": BODY, "proof": WHOLE.proof}})
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["unverified"] == 1 and board.attempts == []


@pytest.mark.parametrize("proof", [
    replace(WHOLE, whole_scope=False),                    # a live job still works it
    cv.MergeProof("partial", "o/r", SHA, proof=f"o/r#5@{SHA}"),  # one PR of two
])
def test_partial_merge_is_never_closed(tmp_path, proof):
    board = Board(**{"w-1": OPEN})
    got = _checker(tmp_path, board, proof).sweep(["w-1"])
    # Visible for review, but not counted as finished work left in the queue.
    assert got == {"merged_on_main": 0, "unverified": 1, "closed": 0}
    assert board.attempts == []


@pytest.mark.parametrize("item", [
    replace(OPEN, open_children=2),
    replace(OPEN, labels=("post-merge-acceptance",)),
    replace(OPEN, deferred=True),
    replace(OPEN, blocked=True),
    replace(OPEN, status="in_progress"),
])
def test_exclusions_are_neither_counted_nor_written(tmp_path, item):
    board = Board(**{"w-1": item})
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got == {"merged_on_main": 0, "unverified": 0, "closed": 0}
    assert board.attempts == []


@pytest.mark.parametrize("item,proof", [
    (replace(OPEN, open_children=None), WHOLE),   # children unreadable
    (replace(OPEN, revision=None), WHOLE),        # revision unknown
    (OPEN, cv.MergeProof("unknown")),             # forge unreadable
    (OPEN, replace(WHOLE, ref="")),               # no exact ref
])
def test_unknowns_fail_closed_to_unverified(tmp_path, item, proof):
    board = Board(**{"w-1": item})
    got = _checker(tmp_path, board, proof).sweep(["w-1"])
    assert got == {"merged_on_main": 0, "unverified": 1, "closed": 0}
    assert board.attempts == []


def test_a_proven_merge_whose_close_failed_stays_counted(tmp_path):
    board = Board(**{"w-1": OPEN, "w-2": replace(OPEN, id="w-2")})

    def lost(*_a):
        raise TimeoutError
    board.close = lost
    proofs = {"w-1": WHOLE, "w-2": cv.MergeProof("partial", "o/r", SHA, proof=f"o/r#6@{SHA}")}
    for _pass in range(2):
        got = _checker(tmp_path, board, proofs.get).sweep(["w-1", "w-2"])
        assert got == {"merged_on_main": 1, "unverified": 2, "closed": 0}


def test_observe_only_counts_without_writing(tmp_path):
    board = Board(**{"w-1": OPEN, "w-2": replace(OPEN, id="w-2")})
    proofs = {"w-1": WHOLE, "w-2": cv.MergeProof("none")}
    got = _checker(tmp_path, board, proofs.get, write=False).sweep(["w-1", "w-2"])
    assert got == {"merged_on_main": 1, "unverified": 0, "closed": 0}
    assert board.attempts == []
    # The item left the ready queue: its observation is dropped.
    assert _checker(tmp_path, board, proofs.get, write=False).sweep([])["merged_on_main"] == 0
    assert json.loads((tmp_path / "stale.json").read_text()) == {}


def test_spent_budget_stops_the_sweep_without_marking_items(tmp_path):
    def read(_item_id):
        raise cv.BudgetSpent("spent")
    ledger = tmp_path / "stale.json"
    checker = cv.StaleReady(ledger, read, lambda _id: WHOLE)
    with pytest.raises(cv.BudgetSpent):
        checker.sweep(["w-1", "w-2"])
    assert json.loads(ledger.read_text()) == {}


def test_unreadable_ledger_refuses(tmp_path):
    (tmp_path / "stale.json").write_text("{")
    with pytest.raises(cv.Unknown):
        _checker(tmp_path, Board())


def _row(**over):
    row = {"id": "w-1", "revision": 7, "status": "open", "labels": [], "defer_until": None,
           "dependencies": [], "dependents": [], "comments": [{"text": "hi"}]}
    return row | over


def _edge(kind, status, ident="w-9"):
    return {"id": ident, "status": status, "dependency_type": kind, "title": "t"}


def test_item_from_row_inventories_children_and_blockers():
    item = cv.item_from_row(_row(dependents=[_edge("parent-child", "closed"),
                                             _edge("parent-child", "open", "w-8"),
                                             _edge("blocks", "open", "w-7")]), "w-1")
    assert item.open_children == 1 and not item.blocked and item.comments == ("hi",)
    assert cv.item_from_row(_row(dependencies=[_edge("blocks", "open")]), "w-1").blocked
    assert not cv.item_from_row(_row(dependencies=[_edge("blocks", "closed")]), "w-1").blocked
    assert cv.item_from_row(_row(defer_until="2027-01-01"), "w-1").deferred


@pytest.mark.parametrize("over", [
    {"dependents": None},                                          # not read
    {"dependents": [{"id": "w-9", "status": "open"}]},             # malformed edge
    {"dependents": [_edge("parent-child", "closed", f"w-{i}")
                    for i in range(cv.CHILD_LIMIT + 1)]},          # over the bound
    {"dependents": [_edge("parent-child", "closed")] * 2},         # same edge twice
    {"dependents": [_edge("parent-child", "closed"),
                    _edge("related", "open")]},                    # one item, two statuses
    {"dependents": [_edge("parent-child", "closed", "w-1")]},      # its own child
    {"dependents": [_edge("parent-child", "closed")], "dependents_count": 2},
])
def test_item_from_row_child_inventory_unknown(over):
    item = cv.item_from_row(_row(**over), "w-1")
    assert item.open_children is None and cv.exclusion(item) == "children UNKNOWN"


def test_one_item_under_two_edge_types_keeps_the_child_count():
    linked = [_edge("blocks", "open", "w-7"), _edge("related", "open", "w-7")]
    child = _edge("parent-child", "closed", "w-1.1")
    item = cv.item_from_row(_row(dependents=[*linked, child]), "w-1")
    assert (item.open_children, item.closed_children) == (0, ("w-1.1",))
    item = cv.item_from_row(
        _row(dependents=[*linked, child, _edge("parent-child", "open", "w-1.2")]), "w-1")
    assert item.open_children == 1
    assert cv.exclusion(item) == "parent with 1 open children"
    # The same holds for what the item waits on.
    closed = [_edge("blocks", "closed", "w-7"), _edge("related", "closed", "w-7")]
    assert not cv.item_from_row(_row(dependencies=closed), "w-1").blocked
    assert cv.item_from_row(_row(dependencies=linked), "w-1").blocked


def test_item_from_row_refuses_another_item_and_unknown_revision():
    with pytest.raises(cv.Unknown):
        cv.item_from_row(_row(id="w-2"), "w-1")
    assert cv.item_from_row(_row(revision=0), "w-1").revision is None
    assert cv.item_from_row(_row(dependencies=None), "w-1").blocked


# ---------------------------------------------------------------- config

def _load(tmp_path, body):
    (tmp_path / "shantytown.toml").write_text(body)
    return config.load(tmp_path)


PROOF_BUDGET = ("push read UNKNOWN [reason=proof_budget]: push read UNKNOWN: read exceeded "
                "proof budget (bound 6168 ms, cap 5000 ms); no primary polling fallback")


def _refused_reads(tmp_path, monkeypatch, *replies, seconds=4, seeds=False, config_extra=""):
    """One pass over the real tracker reader. Each reply answers one tracker
    child: a refusal text, or rows. Returns the census, the children run, the
    waits and the pass's elapsed seconds, all on a fake clock."""
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.br import BrTracker
    from shantytown.sd import SdTracker
    tmp_path.mkdir(exist_ok=True)
    cfg = _load(tmp_path, '[velocity]\ncensus = "%s"\nrepos = ["github.com/o/r"]\n'
                % (tmp_path / "out" / "v.json") + config_extra)
    (tmp_path / "dispatch-receipts").mkdir()
    clock, children, waits, replies = [0.0], [], [], list(replies)

    class Tracker(SdTracker if seeds else BrTracker):
        def _bd(self, *args):
            children.append(args[0])
            clock[0] += seconds
            reply = replies.pop(0)
            if isinstance(reply, str):
                return subprocess.CompletedProcess(args, 1, json.dumps(
                    {"error": {"code": "REFUSED", "message": reply}}), "")
            return subprocess.CompletedProcess(args, 0, json.dumps(reply), "")

    def sleep(wait):
        waits.append(wait)
        clock[0] += wait
    monkeypatch.setattr(cv.time, "sleep", sleep)
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: Tracker())
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {})
    # A real forge child would charge subprocess waits to the fake retry clock.
    monkeypatch.setattr(vf.Forges, "repo_work", lambda *args: None)
    monkeypatch.setattr(vf.Forges, "repo_events",
                        lambda self, source, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                         [], [], cutoff))
    lead = SimpleNamespace(name="lead-a", role="lead", retired=False,
                           effective_roles=lambda: ("lead",))
    cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [lead], None,
                       {"base": object()},
                       {"base": SimpleNamespace(max_agents=7, signal_lost=False)},
                       budget=vf.Budget(clock=lambda: clock[0]))
    return json.loads((tmp_path / "out" / "v.json").read_text()), children, waits, clock[0]


READY = [{"id": "w-1", "priority": 0, "assignee": "lead-a"}]


def test_a_ready_read_refused_once_still_gives_a_full_census(tmp_path, monkeypatch):
    data, children, waits, _ = _refused_reads(tmp_path, monkeypatch, PROOF_BUDGET, READY)
    assert data["complete"] is True and data["ready_p0"] == 1
    assert children == ["ready", "ready"] and waits == [cv.REFUSED_WAIT_S]


def _ready_row(n, **extra):
    return dict(dict(id=f"r-{n}", title=f"run {n}", assignee="lead-a", status="open",
                     priority=2, issue_type="ops", labels=["example-receipt"]), **extra)


def _idle_for_an_hour(root, *ids):
    """What the pass an hour ago, less one clock gap, left behind."""
    (root / "velocity").mkdir(parents=True)
    (root / "velocity" / "idle.json").write_text(json.dumps({"lead-a": NOW - 3600}))
    (root / "velocity" / "work.json").write_text(json.dumps({
        "timestamp": NOW - 300, "repos": {}, "leads": {
            "lead-a": {"until": 0, "starts": dict.fromkeys(ids, NOW - 3600), "count": len(ids)}}}))


@pytest.mark.parametrize("seeds", [False, True], ids=["br", "sd"])
@pytest.mark.parametrize("rollback", ["1", "0"])
@pytest.mark.parametrize("work", [[], [_ready_row(9, id="w-1", issue_type="task")]],
                         ids=["only-receipts", "beside-real-work"])
def test_receipts_are_no_ready_work_of_a_lead(tmp_path, monkeypatch, seeds, rollback, work):
    """A lead holding three receipts was published as idle beside ready work.

    The rows come through the census's own tracker read: another reader may
    already leave them out, and a test on that one passes in any case.
    """
    monkeypatch.setenv("SHANTY_ROOT", str(tmp_path))
    # With the record rule rolled back, the configured label decides alone.
    monkeypatch.setenv("ST_OPS_RECORD_EXCLUSION", rollback)
    monkeypatch.setattr(cv.time, "time", lambda: NOW)
    rows = [_ready_row(n) for n in (1, 2, 3)] + work
    _idle_for_an_hour(tmp_path, *(row["id"] for row in rows))
    data, children, _, _ = _refused_reads(
        tmp_path, monkeypatch, rows, seeds=seeds,
        config_extra='[haul]\nreceipt_labels = ["example-receipt"]\n')
    assert data["complete"] is True and children == ["ready"]
    assert data["idle_with_ready_seconds"] == {"lead-a": 3600 if work else 0}
    assert data["lead_work"]["lead-a"]["items"] == [
        {"state": "runnable", "since": NOW - 3600} for _ in work]


@pytest.mark.parametrize("extra", [
    dict(labels=[]), dict(labels=None), dict(labels=["blocked:human"], issue_type="task"),
    dict(labels=["anchor"], issue_type="task"),
], ids=["type-only", "null-labels", "human-only", "anchor"])
def test_a_lead_is_not_idle_beside_an_item_nobody_can_be_handed(extra):
    row = _ready_row(1, **extra)
    assert cv.lead_observations(["lead-a"], [row], [], set(), [])["lead-a"].ready == 0


def test_a_lead_item_that_runs_or_waits_keeps_its_state(tmp_path):
    # These states explain a wait, so the shared rule must not erase them.
    rows = [_ready_row(1), _ready_row(2, issue_type="task", labels=["handoff"]),
            _ready_row(3, issue_type="task", labels=["desk"])]
    live = [dict(item="r-3")]
    details, _ = cv.lead_work(tmp_path, ["lead-a"], rows, live, NOW, {})
    assert details["lead-a"]["items"] == [{"state": "handed_off"}, {"state": "running"}]


# The shapes the census tells apart. No reader may drop, add or reorder one.
MIXED_READY = [
    {"id": "w-1", "priority": 0, "assignee": "lead-a", "status": "open",
     "created_at": "2026-12-01T00:00:00Z", "updated_at": "2026-12-02T00:00:00Z"},
    {"id": "w-2", "priority": 1, "assignee": "lead-a", "status": "open",
     "defer_until": "2999-01-01T00:00:00Z"},
    {"id": "w-3", "priority": 1, "assignee": None, "status": "open"},
    {"id": "w-4", "priority": None, "assignee": "lead-a", "issue_type": "ask"},
    {"id": "w-5", "priority": 0, "assignee": "other", "title": "[message] to lead-a"},
]
ACTIVE = [{"id": "w-9", "priority": 0, "assignee": "lead-a", "status": "in_progress"}]


def _both_halves(monkeypatch):
    """The reader the census used before: both lists, then only the first."""
    from shantytown import cli
    monkeypatch.setattr(cli, "_ready_snapshot",
                        lambda a, tracker: cli._priority_snapshot(a, tracker=tracker)[0])


@pytest.mark.parametrize("seeds", [False, True], ids=["br", "sd"])
def test_the_census_reads_only_the_ready_half_and_publishes_the_same_record(
        tmp_path, monkeypatch, seeds):
    swept = []
    monkeypatch.setattr(cv.time, "time", lambda: NOW)
    monkeypatch.setattr(cv.StaleReady, "sweep", lambda self, candidates: swept.append(
        list(candidates)) or {"merged_on_main": 0, "unverified": 0, "closed": 0})
    from shantytown import ephemeral as eph
    monkeypatch.setattr(eph, "records", lambda root, **kw: [
        {"item": item, "repo": "o/r", "pr": 5, "name": "j", "forge": "github"}
        for item in ("w-1", "w-3", "w-9")])
    monkeypatch.setattr(eph, "live", lambda root: [])
    monkeypatch.setattr(vf.Forges, "prefetch", lambda self, links: None)
    with monkeypatch.context() as patch:
        _both_halves(patch)
        before, both, _, _ = _refused_reads(
            tmp_path / "before", patch, MIXED_READY, ACTIVE, seeds=seeds)
    after, one, waits, _ = _refused_reads(
        tmp_path / "after", monkeypatch, MIXED_READY, seeds=seeds)
    assert both == ["ready", "list"] and one == ["ready"] and waits == []
    assert after == before and after["complete"] is True
    assert (after["ready_p0"], after["ready_p1"]) == (2, 2)
    assert len(after["lead_work"]["lead-a"]["items"]) == 3
    # Stale-ready closure considers the same items in the same order.
    assert swept == [["w-1", "w-3"]] * 2


@pytest.mark.parametrize("refusal,reads", [
    (PROOF_BUDGET, 3),
    ("push read UNKNOWN: local transport or pinned input unavailable", 1),
], ids=["proof-budget", "transport"])
def test_a_failed_ready_read_publishes_the_same_partial_record(
        tmp_path, monkeypatch, refusal, reads):
    """Only the unused list is gone. A ready read that fails still fails."""
    monkeypatch.setattr(cv.time, "time", lambda: NOW)
    with monkeypatch.context() as patch:
        _both_halves(patch)
        before, old, _, _ = _refused_reads(tmp_path / "before", patch, *[refusal] * 9)
    after, new, _, _ = _refused_reads(tmp_path / "after", monkeypatch, *[refusal] * 9)
    # No count survives a failed read: the consumer must drop the sample.
    assert after == before == {"schema": cv.SCHEMA, "complete": False, "timestamp": NOW,
                               "why": after["why"]} and refusal[:40] in after["why"]
    assert new == old == ["ready"] * reads


def test_an_unreadable_active_list_no_longer_ends_the_census(tmp_path, monkeypatch):
    # No census field comes from that list, yet its refusal ended the pass or
    # had the good ready answer read again.
    refusal = "push read UNKNOWN: local transport or pinned input unavailable"
    with monkeypatch.context() as patch:
        _both_halves(patch)
        before, _, _, _ = _refused_reads(tmp_path / "before", patch, READY, refusal)
    after, children, _, _ = _refused_reads(tmp_path / "after", monkeypatch, READY, refusal)
    assert before["complete"] is False
    assert after["complete"] is True and after["ready_p0"] == 1 and children == ["ready"]


def test_every_extra_store_is_still_read_for_ready_work(monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.br import BrTracker
    children = []

    class Tracker(BrTracker):
        def _bd(self, *args):
            return self._bd_in(self.repo, *args)

        def _bd_in(self, repo, *args):
            children.append((repo, args[0]))
            return subprocess.CompletedProcess(args, 0, json.dumps([{"id": repo}]), "")

    tracker = Tracker("/primary")
    tracker.extra_repos = ["/extra"]
    rows = cli._ready_snapshot(SimpleNamespace(root="."), tracker)
    assert rows == [{"id": "/primary"}, {"id": "/extra"}]
    assert children == [("/primary", "ready"), ("/extra", "ready")]


def test_other_backends_keep_their_own_ready_rule(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli, feed_check
    from shantytown.files import FilesTracker
    for row in (dict(id="free", status="open"), dict(id="busy", status="in_progress"),
                dict(id="held", status="open", dependencies=[{"id": "busy"}]),
                dict(id="parked", status="open", defer_until="2999-01-01T00:00:00Z")):
        (tmp_path / f"{row['id']}.json").write_text(json.dumps(row))
    a = SimpleNamespace(root=str(tmp_path))
    assert [r["id"] for r in cli._ready_snapshot(a, FilesTracker(tmp_path))] == ["free"]
    # An unknown backend goes through the shared queue reader, once.
    seen = []
    monkeypatch.setattr(cli, "_registry", lambda a: None)
    monkeypatch.setattr(feed_check, "queue_state",
                        lambda root, reg, tracker: seen.append(tracker) or (READY, ACTIVE))
    other = object()
    assert cli._ready_snapshot(a, other) == READY and seen == [other]


def test_an_always_refused_ready_read_is_partial_inside_the_limit(tmp_path, monkeypatch):
    data, children, waits, elapsed = _refused_reads(tmp_path, monkeypatch, *[PROOF_BUDGET] * 9)
    assert data["complete"] is False and "[reason=proof_budget]" in data["why"]
    assert children == ["ready"] * 3 and len(waits) == 2
    assert elapsed < vf.CENSUS_BUDGET_S


def test_a_refusal_without_time_for_the_wait_is_not_read_again(tmp_path, monkeypatch):
    data, children, waits, elapsed = _refused_reads(
        tmp_path, monkeypatch, *[PROOF_BUDGET] * 9, seconds=vf.CENSUS_BUDGET_S - 4)
    assert data["complete"] is False and "[reason=proof_budget]" in data["why"]
    assert children == ["ready"] and waits == [] and elapsed < vf.CENSUS_BUDGET_S


@pytest.mark.parametrize("refusal", [
    "push read UNKNOWN [reason=freshness_unknown]: replica bounded freshness is UNKNOWN",
    "push read UNKNOWN: local transport or pinned input unavailable",
])
def test_another_ready_error_is_not_read_again(tmp_path, monkeypatch, refusal):
    data, children, waits, _ = _refused_reads(tmp_path, monkeypatch, refusal, READY)
    assert data["complete"] is False and refusal[:40] in data["why"]
    assert children == ["ready"] and waits == []


def test_config_defaults_off(tmp_path):
    cfg = _load(tmp_path, "")
    assert cfg.velocity_census == "" and cfg.velocity_writer == "" and cfg.velocity_repos == ()
    assert cfg.velocity_close_stale is False


def test_config_reads_velocity_table(tmp_path):
    cfg = _load(tmp_path, '[velocity]\ncensus = "/run/st/velocity.json"\n'
                          'writer = "/usr/local/libexec/crew-velocity"\nrepos = ["o/a", "o/b"]\n')
    assert cfg.velocity_census == "/run/st/velocity.json"
    assert cfg.velocity_repos == ("o/a", "o/b") and cfg.velocity_close_stale is False
    cfg = _load(tmp_path, '[velocity]\ncensus = "/run/st/v.json"\nclose_stale = true\n')
    assert cfg.velocity_close_stale is True


@pytest.mark.parametrize("body", [
    '[velocity]\ncensus = "relative.json"\n',
    '[velocity]\nwriter = "/usr/local/libexec/crew-velocity"\n',
    '[velocity]\nrepos = ["not a repo"]\n',
    '[velocity]\nenabled = true\n',
    '[velocity]\ncensus = "/run/st/v.json"\nclose_stale = "yes"\n',
    '[velocity]\nclose_stale = true\n',
])
def test_config_refuses_bad_velocity_table(tmp_path, body):
    with pytest.raises(config.ConfigError):
        _load(tmp_path, body)


# ---------------------------------------------------------------- tend binding

def _tend_census(tmp_path, monkeypatch, *, caps, jobs, limits, lost=(), governors=None, config=""):
    """One tend pass on a ten-slot host that reserves two. `limits` holds each
    governor's reading; `governors` names the configured ones when they differ."""
    from types import SimpleNamespace
    from shantytown import cli, ephemeral as eph

    path = tmp_path / "v.json"
    cfg = _load(tmp_path, f'[velocity]\ncensus = "{path}"\nrepos = ["github.com/o/r"]\n{config}')
    cfg = replace(cfg, ephemeral=replace(cfg.ephemeral, max_agents=10, priority_slots=2,
                                         max_agents_by_harness=caps))
    (tmp_path / "dispatch-receipts").mkdir()
    monkeypatch.setattr(eph, "live", lambda root: jobs)
    monkeypatch.setattr(cli, "_tracker", lambda *a, **k: object())
    monkeypatch.setattr(cli, "_priority_snapshot", lambda *a, **k: ([], []))
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {})
    monkeypatch.setattr(vf.Forges, "repo_work", lambda *args: None)
    monkeypatch.setattr(vf.Forges, "repo_events",
                        lambda self, source, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S,
                                                                 [], [], cutoff))
    lead = SimpleNamespace(name="lead", role="lead", retired=False,
                           effective_roles=lambda: ("lead",))
    governors = dict.fromkeys(limits if governors is None else governors, object())
    verdicts = {name: SimpleNamespace(max_agents=limit, signal_lost=name in lost)
                for name, limit in limits.items()}
    cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [lead], None, governors, verdicts)
    return json.loads(path.read_text())


@pytest.mark.parametrize("limits, expected", [
    ({"claude": 12, "codex": 12}, (5, 8)),
    ({"claude": 4, "codex": 4}, (5, 7)),
    ({"base": 7}, (5, 6)),
    ({"base": 0}, (5, 0)),
    ({"claude": 12}, None),
])
def test_tend_writer_utilization(tmp_path, monkeypatch, limits, expected):
    jobs = [dict(name=f"job-{i}", harness="codex" if i % 2 else "claude",
                 priority=int(i != 0)) for i in range(6)]
    data = _tend_census(tmp_path, monkeypatch, caps={"claude": 12, "codex": 12}, jobs=jobs,
                        limits=limits, governors=("base",) if "base" in limits
                        else ("claude", "codex"))
    if expected is None:
        assert data["complete"] is False and "no governor reading" in data["why"]
        return
    assert data["complete"], data
    live, allowed = _writer_totals(data["lanes"])
    assert (live, allowed) == expected
    if expected == (5, 8):
        assert live / allowed == 0.625


# One default account and no [governor] table, so nothing meters the other harness.
ONE_ACCOUNT = """
[accounts.team]
harness = "claude"
model = "test-model"
credential_ref = "env:TEAM_TOKEN"
default = true
[accounts.team.governor]
source = "stub"
stub_pct = 20
max_agents = 5
[[accounts.team.governor.tier]]
at = 95
action = "drain"
"""


def _jobs(**counts):
    """`claude=3, codex_p0=1`: ordinary and P0 slot holders by harness."""
    return [dict(name=f"{key}-{i}", harness=key.removesuffix("_p0"),
                 priority=0 if key.endswith("_p0") else 1)
            for key, n in counts.items() for i in range(n)]


@pytest.mark.parametrize("jobs, over, claude, codex", [
    (_jobs(claude=3), dict(limits={"team": 5}, config=ONE_ACCOUNT), (3, 5), (0, 0)),
    (_jobs(claude=3), dict(limits={"claude": 5}), (3, 5), (0, 0)),
    # Its own governor is blind, which cannot change a capacity of zero.
    (_jobs(claude=3), dict(limits={"claude": 5, "codex": 9}, lost=("codex",)), (3, 5), (0, 0)),
    # Work that outlives the cap is still counted, against no capacity.
    (_jobs(claude=3, codex=1), dict(limits={"claude": 5}), (3, 5), (1, 0)),
    # Another provider's P0 spends nothing of this governor's room.
    (_jobs(claude=3, codex_p0=1), dict(limits={"claude": 5, "codex": 9}), (3, 5), (0, 0)),
    # Without any governor the harness cap is the only limit.
    (_jobs(claude=3), dict(limits={}), (3, 6), (0, 0)),
])
def test_a_harness_capped_at_zero_needs_no_governor_reading(
        tmp_path, monkeypatch, jobs, over, claude, codex):
    data = _tend_census(tmp_path, monkeypatch, caps={"claude": 8, "codex": 0}, jobs=jobs, **over)
    assert data["complete"] is True, data
    assert {lane: (row["live_eph"], row["allowed"]) for lane, row in data["lanes"].items()} == {
        "claude": claude, "codex": codex}
    assert data["idle_with_ready_seconds"] == {"lead": 0} and list(data["repos"]) == ["o/r"]


def test_a_p0_on_a_harness_capped_at_zero_still_spends_shared_governor_room(tmp_path, monkeypatch):
    data = _tend_census(tmp_path, monkeypatch, caps={"claude": 8, "codex": 0},
                        jobs=_jobs(claude=3, codex_p0=1), limits={"base": 5})
    assert data["complete"] is True, data
    assert _writer_totals(data["lanes"]) == (3, 4)


@pytest.mark.parametrize("caps, over, why", [
    ({"claude": 6, "codex": 1}, dict(limits={"team": 5}, config=ONE_ACCOUNT),
     "no governor reading for base"),
    ({"claude": 6}, dict(limits={"team": 5}, config=ONE_ACCOUNT), "no governor reading for base"),
    ({"claude": 6, "codex": 0}, dict(limits={}, config=ONE_ACCOUNT),
     "no governor reading for team"),
    ({"claude": 6, "codex": 0}, dict(limits={"codex": 5}), "no governor reading for base"),
    ({"claude": 6, "codex": 0}, dict(limits={"base": 5}, lost=("base",)),
     "governor base cannot read usage"),
])
def test_an_enabled_harness_without_a_reading_stays_unknown(tmp_path, monkeypatch, caps, over, why):
    data = _tend_census(tmp_path, monkeypatch, caps=caps, jobs=_jobs(claude=3), **over)
    assert data["complete"] is False and "lanes" not in data
    assert why in data["why"]


def test_tend_binding_is_observe_only_and_governed(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.protocols import WorkItem
    cfg = _load(tmp_path, '[velocity]\ncensus = "%s"\nrepos = ["github.com/o/r"]\n'
                % (tmp_path / "out" / "v.json"))
    (tmp_path / "dispatch-receipts").mkdir()
    writes = []

    class Tracker:
        def get(self, item_id):
            return WorkItem(item_id, status="open", revision=3)

        def update(self, *a, **k):
            writes.append((a, k))
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: Tracker())
    monkeypatch.setattr(cli, "_priority_snapshot",
                        lambda a, **kw: ([{"id": "w-1", "priority": 1, "assignee": "owen"}], []))
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {"base": 5})
    monkeypatch.setattr(vf.Forges, "repo_work", lambda *args: None)
    monkeypatch.setattr(vf.Forges, "repo_events",
                        lambda self, source, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                         [], [], cutoff))
    owen = SimpleNamespace(name="owen", role="lead", retired=False,
                           effective_roles=lambda: ("lead",))
    verdict = SimpleNamespace(max_agents=7, signal_lost=False)
    msg = cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [owen], None,
                             {"base": object()}, {"base": verdict})
    assert msg.endswith("no writer bound"), msg
    data = json.loads((tmp_path / "out" / "v.json").read_text())
    assert data["complete"] is True and data["ready_p1"] == 1
    # The governor ceiling (7) less five persistent agents leaves two slots.
    assert _writer_totals(data["lanes"]) == (0, 2)
    assert data["idle_with_ready_seconds"] == {"owen": 0}
    assert writes == []

    blind = SimpleNamespace(max_agents=7, signal_lost=True)
    msg = cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [owen], None,
                             {"base": object()}, {"base": blind})
    assert "PARTIAL" in msg
    assert json.loads((tmp_path / "out" / "v.json").read_text())["complete"] is False


class SeedsLike:
    """The seeds tracker surface the binding uses: the exact full read and the
    atomic fenced close, with the fence's child coverage declared."""

    def __init__(self, covers_children):
        self.close_fence_covers_children = covers_children
        self.row = {"id": "w-1", "revision": 7, "status": "open", "labels": [],
                    "dependencies": [], "dependents": [], "comments": []}
        self.closes = []

    def stranded_read(self, item_id):
        assert item_id == "w-1"
        return json.loads(json.dumps(self.row))

    def fenced_close(self, item_id, *, revision, comment, closed_children):
        assert closed_children == ()
        if revision != self.row["revision"]:
            raise cv.CloseConflict(item_id)
        self.closes.append((item_id, revision, comment))
        self.row.update(status="closed", revision=revision + 1,
                        comments=self.row["comments"] + [{"text": comment}])

    def update(self, *a, **k):
        raise AssertionError("the binding must not use the unfenced update path")


def _bind(tmp_path, monkeypatch, tracker, *, close_stale, live=(), accepted=()):
    from types import SimpleNamespace
    from shantytown import cli, ephemeral as eph
    body = '[velocity]\ncensus = "%s"\nrepos = ["github.com/o/r"]\n' % (tmp_path / "out" / "v.json")
    if accepted is not None:
        body += ('accepted_scope."w-1" = { revision = 7, proof = "%s", children = %s }\n'
                 % (WHOLE.proof, json.dumps(accepted)))
    if close_stale:
        body += "close_stale = true\n"
    cfg = _load(tmp_path, body)
    (tmp_path / "dispatch-receipts").mkdir(exist_ok=True)
    records = [{"name": "eph-1", "item": "w-1", "repo": "o/r", "pr": 5,
                "forge": "github"}]
    monkeypatch.setattr(eph, "records", lambda root, include_archive=False, where=None:
                        [r for r in records if where is None or where(r)])
    monkeypatch.setattr(eph, "live", lambda root: [dict(r) for r in live])
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: tracker)
    monkeypatch.setattr(cli, "_ready_snapshot",
                        lambda a, tracker: [{"id": "w-1", "priority": 0, "assignee": "lead-a"}])
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {})
    monkeypatch.setattr(vf.Forges, "repo_work", lambda *args: None)
    monkeypatch.setattr(vf.Forges, "repo_events",
                        lambda self, source, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                         [], [], cutoff))
    monkeypatch.setattr(vf.Forges, "prefetch", lambda self, links: None)
    monkeypatch.setattr(vf.Forges, "merge_proof",
                        lambda self, links: WHOLE if set(links) == {("github", "o/r", 5)}
                        else cv.MergeProof("unknown"))
    lead = SimpleNamespace(name="lead-a", role="lead", retired=False,
                           effective_roles=lambda: ("lead",))
    verdict = SimpleNamespace(max_agents=7, signal_lost=False)
    cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [lead], None,
                       {"base": object()}, {"base": verdict})
    return json.loads((tmp_path / "out" / "v.json").read_text())


def test_binding_closure_is_off_by_default(tmp_path, monkeypatch):
    tracker = SeedsLike(covers_children=True)
    data = _bind(tmp_path, monkeypatch, tracker, close_stale=False)
    assert data["complete"] and data["merged_on_main"] == 1 and data["unverified"] == 0
    assert tracker.closes == []


def test_binding_refuses_backend_without_child_fence(tmp_path, monkeypatch):
    tracker = SeedsLike(covers_children=False)
    data = _bind(tmp_path, monkeypatch, tracker, close_stale=True)
    # Flagged for manual review through the census, never closed.
    assert data["merged_on_main"] == 1 and data["unverified"] == 1
    assert tracker.closes == [] and tracker.row["status"] == "open"


def test_binding_closes_through_a_child_covering_fence(tmp_path, monkeypatch):
    tracker = SeedsLike(covers_children=True)
    data = _bind(tmp_path, monkeypatch, tracker, close_stale=True)
    assert data["unverified"] == 0
    assert tracker.closes == [("w-1", 7, f"Merged on main: o/r#5@{SHA}")]
    # Duplicate cycle: the next pass reads it closed and writes nothing.
    _bind(tmp_path, monkeypatch, tracker, close_stale=True)
    assert len(tracker.closes) == 1


def test_binding_open_child_and_live_job_block_closure(tmp_path, monkeypatch):
    tracker = SeedsLike(covers_children=True)
    tracker.row["dependents"] = [{"id": "w-1.1", "status": "open", "title": "t",
                                  "dependency_type": "parent-child"}]
    data = _bind(tmp_path, monkeypatch, tracker, close_stale=True)
    assert data["merged_on_main"] == 0 and tracker.closes == []
    tracker.row["dependents"] = []
    (tmp_path / "live").mkdir()
    data = _bind(tmp_path / "live", monkeypatch, tracker, close_stale=True,
                 live=[{"name": "eph-2", "item": "w-1", "harness": "claude"}])
    assert data["unverified"] == 1 and tracker.closes == []


@pytest.mark.parametrize("code,raised", [(4, cv.CloseConflict), (1, RuntimeError),
                                         (8, RuntimeError)])
def test_sd_fenced_close_is_one_conditional_update(code, raised):
    from shantytown.sd import SdTracker
    tracker = SdTracker(quipu="https://example.invalid")
    calls = []

    def bd(item_id, *argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, run_code[0], "", "")
    run_code = [0]
    tracker._bd_for = bd
    tracker.fenced_close("w-1", closed_children=(), revision=7, comment="Merged on main: o/r#5@" + SHA)
    assert calls == [("update", "w-1", "--status=closed", "--if-revision=7",
                      "--if-closed-children=[]",
                      "--transition-comment=Merged on main: o/r#5@" + SHA, "--json")]
    run_code[0] = code
    with pytest.raises(raised):
        tracker.fenced_close("w-1", closed_children=(), revision=7, comment="x")
    with pytest.raises(ValueError):
        tracker.fenced_close("w-1", closed_children=(), revision=None, comment="x")
    assert len(calls) == 2
    assert not SdTracker(store="local").close_fence_covers_children



def test_intent_is_on_disk_before_the_close_is_sent(tmp_path):
    board = Board(**{"w-1": OPEN})
    real = board.close

    def dies(*args):
        real(*args)
        raise KeyboardInterrupt  # the process dies before recording the outcome
    board.close = dies
    with pytest.raises(KeyboardInterrupt):
        _checker(tmp_path, board).sweep(["w-1"])
    row = json.loads((tmp_path / "stale.json").read_text())["w-1"]
    assert row["state"] == "closing" and row["fence"] == 7
    board.close = real
    assert _checker(tmp_path, board).sweep(["w-1"])["closed"] == 1
    assert len(board.attempts) == 1


@pytest.mark.parametrize("change", ["reopen", "reparent", "add", "unsupported", "lost", "stable"])
def test_shared_close_compares_exact_children_once(tmp_path, monkeypatch, change):
    from shantytown.sd import SdTracker
    tracker = SdTracker(quipu="https://example.invalid")
    children = [_edge("parent-child", "closed", i) for i in ("w-3", "w-2")]
    row = _row(dependents=children + [_edge("blocks", "open")])
    attempts = []

    def run(item_id, *args):
        if args[0] == "show":
            return subprocess.CompletedProcess(args, 0, json.dumps([row]), "")
        attempts.append(args)
        if change == "unsupported":
            return subprocess.CompletedProcess(args, 2, "", "unknown option")
        if change == "reopen":
            children[0]["status"] = "open"
        if change == "reparent":
            children.pop()
        if change == "add":
            children.append(_edge("parent-child", "closed", "w-4"))
        expected = json.loads(args[4].split("=", 1)[1])
        if (sorted(c["id"] for c in children) != expected
                or any(c["status"] != "closed" for c in children)):
            return subprocess.CompletedProcess(args, 4, "", "conflict")
        row.update(status="closed", revision=8, comments=[{"text": BODY}])
        if change == "lost":
            raise TimeoutError
        return subprocess.CompletedProcess(args, 0, "", "")

    tracker._bd_for = run
    tracker._native_projection = True
    tracker.prove_store = lambda: _Proof()
    _children(monkeypatch, lambda _: [_parent("w-1")] + [
        _child("w-1", c["id"], c["status"]) for c in children])
    for cycle in range(2):
        result = _bind(tmp_path, monkeypatch, tracker, close_stale=True, accepted=("w-2", "w-3"))
        assert result["unverified"] == int(change != "stable" and (change != "lost" or cycle == 0))
    assert row["status"] == ("closed" if change in ("stable", "lost") else "open")
    assert attempts == [("update", "w-1", "--status=closed", "--if-revision=7",
                         '--if-closed-children=["w-2", "w-3"]',
                         "--transition-comment=" + BODY, "--json")]


@pytest.mark.parametrize("over", [
    {"dependents": None}, {"dependents_complete": False}, {"truncated": True},
    {"dependents_count": 1}, {"dependents_truncated": True}, {"partial": True},
    {"dependents": [_edge("parent-child", "closed")] * 2},
    {"dependents": [_edge("parent-child", "closed"), _edge("parent-child", "open")]},
    {"dependents": [_edge("parent-child", "closed", " ")]},
    {"dependents": [_edge("parent-child", "closed", "w-1")]},
    {"labels": None}, {"revision": True},
])
def test_binding_incomplete_read_never_sends_empty_set(tmp_path, monkeypatch, over):
    tracker = SeedsLike(True)
    tracker.row.update(over)
    result = _bind(tmp_path, monkeypatch, tracker, close_stale=True)
    assert result["unverified"] == 1 and not tracker.closes


@pytest.mark.parametrize("accepted,revision", [(None, 7), ((), 8), (("w-2",), 7)])
def test_matching_merge_alone_does_not_prove_scope(tmp_path, monkeypatch, accepted, revision):
    tracker = SeedsLike(True)
    tracker.row["revision"] = revision
    result = _bind(tmp_path, monkeypatch, tracker, close_stale=True, accepted=accepted)
    assert result["merged_on_main"] == 0 and result["unverified"] == 1 and not tracker.closes


def test_scope_acceptance_requires_an_exact_revision(tmp_path):
    with pytest.raises(config.ConfigError):
        _load(tmp_path, '[velocity]\naccepted_scope.x = { revision = true, proof = "x", children = [] }')


# ---------------------------------------------------------------- open children

class _Proof:
    quipu_url = "http://quipu.invalid"
    graph = "https://seeds.local/project/board"


ITEM = "https://seeds.local/item/"
G = _Proof.graph


def _children(monkeypatch, rows=None, error=None):
    from shantytown import seeds_plate
    from shantytown.query_identity import read_headers
    seen = []

    def query(proof, text, timeout, **_kw):
        seen.append((text, read_headers().get("X-Quipu-Operation")))
        if error is not None:
            raise error
        return {"rows": rows(text) if callable(rows) else rows}
    monkeypatch.setattr(seeds_plate, "_query", query)
    return seeds_plate, seen


def _parent(ident, graph=G):
    return {"kind": "parent", "parent": ITEM + ident, "graph": graph}


def _child(ident, child, status, graph=G):
    row = {"kind": "child", "parent": ITEM + ident, "graph": graph, "child": ITEM + child}
    if status is not None:
        row["status"] = status
    return row


def test_open_children_counts_exact_open_children_with_a_labelled_bounded_query(monkeypatch):
    plate, seen = _children(monkeypatch, [
        _parent("e-1"), _child("e-1", "c-1", "open"), _child("e-1", "c-2", "closed"),
        _child("e-1", "c-3", "in_progress", graph=G + "#seeds-ephemeral"),
        _parent("e-2"), _child("e-2", "c-4", "closed")])
    assert plate.open_children(_Proof(), ["e-1", "e-2", "e-1"]) == {"e-1": 2, "e-2": 0}
    (text, operation), = seen
    assert operation == "velocity-open-children"
    # Exact subjects: with the parents in VALUES the query timed out under load.
    assert "VALUES" not in text
    for ident in ("e-1", "e-2"):
        assert f"{{ <{ITEM}{ident}> a <" in text and f"isPartOf> <{ITEM}{ident}> ." in text
    assert f"GRAPH <{G}>" in text and f"GRAPH <{G}#seeds-ephemeral>" in text
    assert text.rstrip().endswith(f"LIMIT {plate.CHILD_ROW_LIMIT}")


def test_open_children_query_finds_the_rows_in_both_graphs(monkeypatch):
    rdflib = pytest.importorskip("rdflib")
    from shantytown.seeds_plate import SCHEMA, SEEDS
    store, uri = rdflib.Dataset(), rdflib.URIRef

    def add(graph, ident, parent=None, status=None):
        where = store.graph(uri(graph))
        where.add((uri(ITEM + ident), rdflib.RDF.type, uri(SCHEMA + "Action")))
        if parent:
            where.add((uri(ITEM + ident), uri(SCHEMA + "isPartOf"), uri(ITEM + parent)))
        if status:
            where.add((uri(ITEM + ident), uri(SEEDS + "ontology/status"), rdflib.Literal(status)))
    for ident in ("e-1", "e-2", "e-3", "other"):
        add(G, ident)
    add(G, "c-1", "e-1", "open"), add(G, "c-2", "e-1", "closed")
    add(G + "#seeds-ephemeral", "c-3", "e-1", "in_progress")
    add(G, "c-4", "e-2", "closed"), add(G, "c-5", "e-3"), add(G, "c-6", "other", "open")

    def rows(text):
        found = store.query(text)
        return [{str(k): str(v) for k, v in row.asdict().items()} for row in found]
    plate, _ = _children(monkeypatch, rows)
    # e-3 has a child without a status; e-9 does not exist. Both are UNKNOWN.
    assert plate.open_children(_Proof(), ["e-1", "e-2", "e-3", "e-9"]) == {
        "e-1": 2, "e-2": 0, "e-3": None, "e-9": None}


@pytest.mark.parametrize("rows", [
    pytest.param([], id="parent-absent"),
    pytest.param([_parent("e-1"), _parent("e-1", G + "#seeds-ephemeral")], id="parent-shadowed"),
    pytest.param([_parent("e-1"), _child("e-1", "c-1", None)], id="child-without-status"),
    pytest.param([_parent("e-1"), _child("e-1", "c-1", "in_pr")], id="child-status-unknown"),
    pytest.param([_parent("e-1"), _child("e-1", "c-1", "open"), _child("e-1", "c-1", "closed")],
                 id="child-status-ambiguous"),
])
def test_open_children_unknown_shapes_are_none_never_zero(monkeypatch, rows):
    plate, _ = _children(monkeypatch, rows)
    assert plate.open_children(_Proof(), ["e-1"]) == {"e-1": None}


@pytest.mark.parametrize("rows", [
    pytest.param([_parent("x-1")], id="unrequested-parent"),
    pytest.param([_parent("e-1", "https://seeds.local/project/other")], id="foreign-graph"),
    pytest.param([{"kind": "sibling", "parent": ITEM + "e-1", "graph": G}], id="unknown-row"),
])
def test_open_children_unexpected_rows_make_the_batch_unknown(monkeypatch, rows):
    plate, _ = _children(monkeypatch, [_parent("e-2"), *rows])
    assert plate.open_children(_Proof(), ["e-1", "e-2"]) == {"e-1": None, "e-2": None}


@pytest.mark.parametrize("error", [TimeoutError("timed out"), OSError("reset"),
                                   ValueError("plate query did not prove completeness")],
                         ids=["timeout", "transport", "partial"])
def test_open_children_failed_or_partial_reads_are_unknown(monkeypatch, error):
    plate, _ = _children(monkeypatch, error=error)
    assert plate.open_children(_Proof(), ["e-1"]) == {"e-1": None}


def test_open_children_row_limit_is_unknown(monkeypatch):
    rows = [_parent("e-1")] + [_child("e-1", f"c-{n}", "closed") for n in range(3)]
    plate, _ = _children(monkeypatch, rows)
    assert plate.open_children(_Proof(), ["e-1"], limit=4) == {"e-1": None}
    assert plate.open_children(_Proof(), ["e-1"], limit=5) == {"e-1": 0}


def test_open_children_batches_fail_independently(monkeypatch):
    def rows(text):
        if f"<{ITEM}p-0>" in text:
            raise TimeoutError("first batch timed out")
        return [_parent(f"p-{n}") for n in range(25, 30)]
    plate, seen = _children(monkeypatch, rows)
    found = plate.open_children(_Proof(), [f"p-{n}" for n in range(30)])
    assert len(seen) == 2
    assert all(found[f"p-{n}"] is None for n in range(25))
    assert all(found[f"p-{n}"] == 0 for n in range(25, 30))


@pytest.mark.parametrize("flag", [{"partial": True}, {"complete": False}, {"has_more": True}])
def test_partial_child_response_never_proves_zero(monkeypatch, flag):
    from shantytown import seeds_plate
    monkeypatch.setattr(seeds_plate, "_query", lambda *_: {"rows": [_parent("e-1")], **flag})
    assert seeds_plate.open_children(_Proof(), ["e-1"]) == {"e-1": None}


def test_sd_open_children_without_remote_projection_is_unknown():
    from shantytown.sd import SdTracker
    tracker = SdTracker.__new__(SdTracker)
    tracker._use_remote_projection = lambda: False
    assert not tracker.open_children(["a", "b"]).complete
    assert tracker.open_children([]).exact() == {}


def test_sd_open_children_requires_every_parent_for_exact_counts(monkeypatch):
    from shantytown.answer import PartialAnswer
    from shantytown.sd import SdTracker
    tracker = SdTracker.__new__(SdTracker)
    tracker._use_remote_projection = lambda: True
    tracker.prove_store = _Proof
    tracker.timeout = 5
    _children(monkeypatch, [_parent("e-1")])
    assert tracker.open_children(["e-1", "e-1"]).exact() == {"e-1": 0}
    partial = tracker.open_children(["e-1", "e-2"])
    assert partial.at_least() == {"e-1": 0}
    with pytest.raises(PartialAnswer):
        partial.exact()


@pytest.mark.parametrize("late", ["children", "item", "publication"])
def test_tracker_deadline_invalidates_success(tmp_path, monkeypatch, late):
    now = [0]
    budget = vf.Budget(clock=lambda: now[0])
    monkeypatch.setattr(vf, "Budget", lambda: budget)
    now[0] = 89
    seen = []

    class Tracker(SeedsLike):
        timeout = 20

        def open_children(self, parents):
            seen.append(("children", self.timeout))
            if late == "children":
                now[0] = 100
            return self

        def exact(self):
            return {"w-1": 0}

        def stranded_read(self, item_id):
            seen.append(("item", self.timeout))
            if late == "item":
                now[0] = 100
            return super().stranded_read(item_id)

    original = cv.census

    def build(**kwargs):
        data = original(**kwargs)
        if late == "publication":
            now[0] = 100
        return data

    monkeypatch.setattr(cv, "census", build)
    tracker = Tracker(True)
    result = _bind(tmp_path, monkeypatch, tracker, close_stale=late != "publication")
    assert seen == ([("children", 1)] if late == "children" else [("children", 1), ("item", 1)])
    assert not tracker.closes
    assert result["complete"] is False and "budget" in result["why"]
    assert not (tmp_path / "velocity" / "idle.json").exists()
