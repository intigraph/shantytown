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

NOW = 1_800_000_000


# ---------------------------------------------------------------- lanes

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
    obs = cv.lead_observations(["owen"], rows, recs, {"eph-2"})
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


def _iso(stamp):
    return cv._iso(stamp)


def test_gh_repo_events_reads_merges_reviews_and_comments():
    merged = [{"number": 1, "mergedAt": _iso(NOW - 60)}]
    active = [{"number": 1, "comments": [{"id": "IC_1", "createdAt": _iso(NOW - 30)}],
               "reviews": [{"id": "PRR_1", "submittedAt": _iso(NOW - 20)},
                           {"id": "PRR_old", "submittedAt": _iso(NOW - 86400)}]}]
    inline = [{"node_id": "PRRC_1", "created_at": _iso(NOW - 10)},
              {"node_id": "PRRC_old", "created_at": _iso(NOW - 86400)}]
    run = Run((0, json.dumps(merged)), (0, json.dumps(active)), (0, json.dumps(inline)))
    row = cv.gh_repo_events("o/r", NOW, run=run)
    assert row["merges"] == [NOW - 60] and row["comments"] == [NOW - 10, NOW - 20, NOW - 30]
    assert all(call[:3] == ["gh", "pr", "list"] for call in run.calls[:2])
    assert run.calls[2][:5] == ["gh", "api", "--method", "GET", "repos/o/r/pulls/comments"]


@pytest.mark.parametrize("outputs", [
    [(1, "")],
    [(0, "not json")],
    [(0, json.dumps([{"number": n, "mergedAt": _iso(NOW)} for n in range(cv.PAGE_LIMIT)]))],
    [(0, "[]"), (0, json.dumps([{"comments": [{"createdAt": _iso(NOW)}]}])), (0, "[]")],
    [(0, "[]"), (0, "[]"), (1, "")],
    [(0, "[]"), (0, "[]"), (0, "not json")],
    [(0, "[]"), (0, "[]"), (0, json.dumps([{"created_at": _iso(NOW)}]))],
    [(0, "[]"), (0, "[]"), (0, json.dumps([{"node_id": "PRRC_1", "created_at": "later"}]))],
])
def test_gh_repo_events_partial_reads_are_unknown(outputs):
    with pytest.raises(cv.Unknown):
        cv.gh_repo_events("o/r", NOW, run=Run(*outputs))


# ---------------------------------------------------------------- tend callback

def _sources(**over):
    base = dict(
        lanes=lambda: {"claude": {"live_eph": 1, "allowed": 4}},
        ready_rows=lambda: [{"id": "a", "priority": 0, "assignee": "owen"}],
        leads=lambda: {"owen": cv.LeadObservation(1, 0, None)},
        repo_events=lambda repo, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                     [cutoff], [], cutoff),
        repos=("o/r",),
        stale=lambda rows: {"merged_on_main": 0, "unverified": 0, "closed": 0})
    base.update(over)
    return cv.Sources(**base)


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
    dict(lanes=lambda: {}), dict(repos=()),
    dict(repo_events=lambda repo, cutoff: _boom()),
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


def test_partial_pass_does_not_touch_idle_clock(tmp_path):
    out = tmp_path / "velocity.json"
    cv.tend_callback(tmp_path, out, _sources(), now=NOW)
    idle = tmp_path / "velocity" / "idle.json"
    before = idle.read_text()
    cv.tend_callback(tmp_path, out, _sources(repos=()), now=NOW + 600)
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
    """A fake tracker whose comment bumps the revision, like the real one may."""

    def __init__(self, **items):
        self.items = items
        self.comments, self.closes, self.attempts = [], [], []

    def read(self, item_id):
        return self.items[item_id]

    def comment(self, item_id, body, if_revision):
        item = self.items[item_id]
        assert item.revision == if_revision
        self.comments.append((item_id, body))
        self.items[item_id] = replace(item, revision=item.revision + 1)
        return item.revision + 1

    def close(self, item_id, reason, if_revision):
        self.attempts.append((item_id, if_revision))
        item = self.items[item_id]
        if item.revision != if_revision:
            raise RuntimeError("CONFLICT")
        self.closes.append((item_id, reason))
        self.items[item_id] = replace(item, status="closed", revision=item.revision + 1)


OPEN = cv.ItemRead("w-1", 7, "open", open_children=0)
SHA = "a" * 40
WHOLE = cv.MergeProof("merged", "o/r", SHA, whole_scope=True, proof="o/r#5")


def _checker(tmp_path, board, proof=WHOLE, *, write=True):
    proofs = proof if callable(proof) else (lambda _id: proof)
    return cv.StaleReady(tmp_path / "stale.json", board.read, proofs,
                         comment=board.comment if write else None,
                         close=board.close if write else None)


def test_closes_only_after_ref_comment_and_fenced_readback(tmp_path):
    board = Board(**{"w-1": OPEN})
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got == {"merged_on_main": 1, "unverified": 0, "closed": 1}
    assert board.comments == [("w-1", f"Merged on main: o/r {SHA}")]
    assert board.closes and board.items["w-1"].status == "closed"
    row = json.loads((tmp_path / "stale.json").read_text())["w-1"]
    assert row["revision"] == 7 and row["ref"] == SHA and row["repo"] == "o/r"


def test_stale_revision_after_comment_is_unverified_and_not_closed(tmp_path):
    board = Board(**{"w-1": OPEN})
    real_comment = board.comment

    def racing_comment(item_id, body, rev):
        new = real_comment(item_id, body, rev)
        # Someone edits the item between our comment and our close.
        board.items[item_id] = replace(board.items[item_id], revision=new + 1)
        return new
    board.comment = racing_comment
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["closed"] == 0 and got["unverified"] == 1
    # The fence is ours, not only the backend's: no close is even attempted.
    assert board.attempts == [] and board.items["w-1"].status == "open"


def test_partial_merge_is_never_closed(tmp_path):
    board = Board(**{"w-1": OPEN})
    partial = replace(WHOLE, whole_scope=False)
    got = _checker(tmp_path, board, partial).sweep(["w-1"])
    assert got == {"merged_on_main": 1, "unverified": 1, "closed": 0}
    assert board.comments == [] and board.closes == []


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
    assert board.comments == [] and board.closes == []


@pytest.mark.parametrize("item,proof", [
    (replace(OPEN, open_children=None), WHOLE),   # children unreadable
    (replace(OPEN, revision=None), WHOLE),        # revision unknown
    (OPEN, cv.MergeProof("unknown")),             # forge unreadable
    (OPEN, replace(WHOLE, ref="")),               # no exact ref
])
def test_unknowns_fail_closed_to_unverified(tmp_path, item, proof):
    board = Board(**{"w-1": item})
    got = _checker(tmp_path, board, proof).sweep(["w-1"])
    assert got["unverified"] == 1 and got["closed"] == 0
    assert board.comments == [] and board.closes == []


def test_uncertain_comment_is_reconciled_not_retried(tmp_path):
    board = Board(**{"w-1": OPEN})

    def lost(*_a):
        raise TimeoutError
    board.comment = lost
    assert _checker(tmp_path, board).sweep(["w-1"])["unverified"] == 1
    board.comment = Board.comment.__get__(board)
    # Same ref next pass: still waiting for manual reconciliation, no retry.
    got = _checker(tmp_path, board).sweep(["w-1"])
    assert got["unverified"] == 1 and board.comments == [] and board.closes == []


def test_posted_ref_is_not_posted_twice(tmp_path):
    board = Board(**{"w-1": OPEN})

    def refuse(*_a):
        raise RuntimeError("UPDATE_FAILED")
    board.close = refuse
    _checker(tmp_path, board).sweep(["w-1"])
    assert len(board.comments) == 1
    ledger = json.loads((tmp_path / "stale.json").read_text())
    assert ledger["w-1"]["state"] == "unverified"
    _checker(tmp_path, board).sweep(["w-1"])
    assert len(board.comments) == 1


def test_observe_only_counts_without_writing(tmp_path):
    board = Board(**{"w-1": OPEN, "w-2": replace(OPEN, id="w-2")})
    proofs = {"w-1": WHOLE, "w-2": cv.MergeProof("none")}
    got = _checker(tmp_path, board, proofs.get, write=False).sweep(["w-1", "w-2"])
    assert got == {"merged_on_main": 1, "unverified": 0, "closed": 0}
    assert board.comments == [] and board.closes == []
    # The item left the ready queue: its observation is dropped.
    assert _checker(tmp_path, board, proofs.get, write=False).sweep([])["merged_on_main"] == 0
    assert json.loads((tmp_path / "stale.json").read_text()) == {}


def test_unreadable_ledger_refuses(tmp_path):
    (tmp_path / "stale.json").write_text("{")
    with pytest.raises(cv.Unknown):
        _checker(tmp_path, Board())


def test_gh_merge_proof():
    merged = json.dumps({"state": "MERGED", "baseRefName": "main", "mergeCommit": {"oid": SHA}})
    other = json.dumps({"state": "MERGED", "baseRefName": "dev", "mergeCommit": {"oid": SHA}})
    got = cv.gh_merge_proof([("o/r", 5)], run=Run((0, merged)))
    assert got == cv.MergeProof("merged", "o/r", SHA, proof="o/r#5") and not got.whole_scope
    assert cv.gh_merge_proof([("o/r", 5)], run=Run((0, other))).state == "none"
    assert cv.gh_merge_proof([("o/r", 4), ("o/r", 5)],
                             run=Run((0, merged), (1, ""))).state == "unknown"


# ---------------------------------------------------------------- config

def _load(tmp_path, body):
    (tmp_path / "shantytown.toml").write_text(body)
    return config.load(tmp_path)


def test_config_defaults_off(tmp_path):
    cfg = _load(tmp_path, "")
    assert cfg.velocity_census == "" and cfg.velocity_writer == "" and cfg.velocity_repos == ()


def test_config_reads_velocity_table(tmp_path):
    cfg = _load(tmp_path, '[velocity]\ncensus = "/run/st/velocity.json"\n'
                          'writer = "/usr/local/libexec/crew-velocity"\nrepos = ["o/a", "o/b"]\n')
    assert cfg.velocity_census == "/run/st/velocity.json"
    assert cfg.velocity_repos == ("o/a", "o/b")


@pytest.mark.parametrize("body", [
    '[velocity]\ncensus = "relative.json"\n',
    '[velocity]\nwriter = "/usr/local/libexec/crew-velocity"\n',
    '[velocity]\nrepos = ["not a repo"]\n',
    '[velocity]\nenabled = true\n',
])
def test_config_refuses_bad_velocity_table(tmp_path, body):
    with pytest.raises(config.ConfigError):
        _load(tmp_path, body)


# ---------------------------------------------------------------- tend binding

def test_tend_binding_is_observe_only_and_governed(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from shantytown import cli
    from shantytown.protocols import WorkItem
    cfg = _load(tmp_path, '[velocity]\ncensus = "%s"\nrepos = ["o/r"]\n'
                % (tmp_path / "out" / "v.json"))
    writes = []

    class Tracker:
        def get(self, item_id):
            return WorkItem(item_id, status="open", revision=3)

        def update(self, *a, **k):
            writes.append((a, k))
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: Tracker())
    monkeypatch.setattr(cli, "_priority_snapshot",
                        lambda a: ([{"id": "w-1", "priority": 1, "assignee": "owen"}], []))
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {"base": 5})
    monkeypatch.setattr(cv, "gh_repo_events",
                        lambda repo, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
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
    assert all(row["allowed"] <= 2 for row in data["lanes"].values())
    assert data["idle_with_ready_seconds"] == {"owen": 0}
    assert writes == []

    blind = SimpleNamespace(max_agents=7, signal_lost=True)
    msg = cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [owen], None,
                             {"base": object()}, {"base": blind})
    assert "PARTIAL" in msg
    assert json.loads((tmp_path / "out" / "v.json").read_text())["complete"] is False


# ---------------------------------------------------------------- inline comments

def _inline_page(start, count, step=1):
    return [{"node_id": f"PRRC_{start + i}", "created_at": _iso(NOW - start - i * step)}
            for i in range(count)]


def test_inline_comments_stop_at_the_first_page_that_leaves_the_window():
    run = Run((0, json.dumps(_inline_page(0, cv.INLINE_PAGE))),
              (0, json.dumps(_inline_page(100, cv.INLINE_PAGE, step=600))))
    rows = cv.gh_inline_comments("o/r", NOW, run=run)
    assert len(run.calls) == 2 and len(rows) == 2 * cv.INLINE_PAGE
    assert [c[-1] for c in run.calls] == ["page=1", "page=2"]
    assert f"since={_iso(NOW - cv.COMMENT_COVERAGE_S)}" in run.calls[0]
    # Only the ones inside the window survive into the census row.
    row = cv.repo_row(NOW - cv.MERGE_COVERAGE_S - 1, [], rows, NOW)
    assert all(NOW - cv.COMMENT_COVERAGE_S < t <= NOW for t in row["comments"])


def test_inline_comments_every_page_full_inside_the_window_is_unknown():
    pages = [(0, json.dumps(_inline_page(n * 100, cv.INLINE_PAGE)))
             for n in range(cv.INLINE_PAGES)]
    run = Run(*pages)
    with pytest.raises(cv.Unknown, match="pages"):
        cv.gh_inline_comments("o/r", NOW, run=run)
    assert len(run.calls) == cv.INLINE_PAGES


def test_inline_comment_counted_once_across_listings():
    comments = [("PRRC_1", NOW - 5), ("PRRC_1", NOW - 5), ("PRR_1", NOW - 5)]
    row = cv.repo_row(NOW - cv.MERGE_COVERAGE_S - 1, [], comments, NOW)
    assert row["comments"] == [NOW - 5, NOW - 5]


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
    assert f"<{ITEM}e-1> <{ITEM}e-2>" in text
    assert f"GRAPH <{G}>" in text and f"GRAPH <{G}#seeds-ephemeral>" in text
    assert text.rstrip().endswith(f"LIMIT {plate.CHILD_ROW_LIMIT}")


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


def test_child_counts_prefetch_once_and_reread_on_readback():
    calls = []

    def lookup(ids):
        calls.append(list(ids))
        return {i: (0 if len(calls) == 1 else 1) for i in ids}
    counts = cv.ChildCounts(lookup)
    counts.prefetch(["b", "a", "b"])
    assert counts("a") == 0 and counts("b") == 0
    assert calls == [["a", "b"]]
    # The closure path's second read of the same item asks again.
    assert counts("a") == 1 and calls[-1] == ["a"]


@pytest.mark.parametrize("lookup", [
    lambda ids: (_ for _ in ()).throw(TimeoutError()),
    lambda ids: {i: -1 for i in ids},
    lambda ids: {i: "0" for i in ids},
    lambda ids: {},
], ids=["raises", "negative", "string", "missing"])
def test_child_counts_unreadable_is_unknown(lookup):
    counts = cv.ChildCounts(lookup)
    counts.prefetch(["a"])
    assert counts("a") is None and counts("a") is None


def test_sd_open_children_without_remote_projection_is_unknown():
    from shantytown.sd import SdTracker
    tracker = SdTracker.__new__(SdTracker)
    tracker._use_remote_projection = lambda: False
    assert tracker.open_children(["a", "b"]) == {"a": None, "b": None}
    assert tracker.open_children([]) == {}


# ---------------------------------------------------------------- fenced transition

def _sd(code, out):
    from shantytown.sd import SdTracker
    tracker = SdTracker.__new__(SdTracker)
    calls = []

    def bd(*args):
        calls.append(args)
        return subprocess.CompletedProcess(args, code, out, "")
    tracker._bd = bd
    return tracker, calls


def test_fenced_transition_comments_and_closes_on_the_revision():
    tracker, calls = _sd(0, json.dumps({"id": "w-1", "revision": 8, "status": "open"}))
    assert tracker.fenced_transition("w-1", 7, "Merged on main: o/r abc") == 8
    assert calls[-1] == ("update", "w-1", "--if-revision=7",
                         "--transition-comment=Merged on main: o/r abc", "--json")
    tracker, calls = _sd(0, json.dumps([{"id": "w-1", "revision": 9, "status": "closed"}]))
    assert tracker.fenced_transition("w-1", 8, "merged on main", close=True) == 9
    assert calls[-1][:4] == ("update", "w-1", "--status=closed", "--if-revision=8")


def test_fenced_transition_refuses_a_changed_item():
    from shantytown.br import UpdateConflict, UpdateIndeterminate
    tracker, _ = _sd(4, json.dumps({"error": {"code": "CONFLICT"}}))
    with pytest.raises(UpdateConflict):
        tracker.fenced_transition("w-1", 7, "x", close=True)
    tracker, _ = _sd(8, json.dumps({"error": {"code": "INDETERMINATE"}}))
    with pytest.raises(UpdateIndeterminate):
        tracker.fenced_transition("w-1", 7, "x")


@pytest.mark.parametrize("code,out", [
    (1, ""),
    (0, "not json"),
    (0, json.dumps({"id": "w-1"})),
    (0, json.dumps({"id": "w-1", "revision": 7, "status": "closed"})),
    (0, json.dumps({"id": "w-2", "revision": 8, "status": "closed"})),
    (0, json.dumps({"id": "w-1", "revision": 8, "status": "open"})),
], ids=["exit", "non-json", "no-revision", "revision-not-advanced", "other-item", "not-closed"])
def test_fenced_transition_unproven_outcome_raises(code, out):
    tracker, _ = _sd(code, out)
    with pytest.raises(RuntimeError):
        tracker.fenced_transition("w-1", 7, "x", close=True)


def test_fenced_transition_requires_a_revision_and_comment():
    tracker, calls = _sd(0, "{}")
    for revision, text in ((None, "x"), (0, "x"), (True, "x"), (7, "")):
        with pytest.raises(ValueError):
            tracker.fenced_transition("w-1", revision, text)
    assert calls == []


def test_closure_ports_drive_stale_ready_and_refuse_a_moved_revision(tmp_path):
    board = Board(**{"w-1": OPEN})

    def transition(item_id, if_revision, text, *, close):
        return (board.close(item_id, text, if_revision) or board.items[item_id].revision
                if close else board.comment(item_id, text, if_revision))
    comment, close = cv.closure_ports(transition)
    checker = cv.StaleReady(tmp_path / "stale.json", board.read, lambda _id: WHOLE,
                            comment=comment, close=close)
    assert checker.sweep(["w-1"])["closed"] == 1
    assert board.attempts == [("w-1", 8)]

    board = Board(**{"w-1": OPEN})

    def moved(item_id, if_revision, text, *, close):
        if close:
            raise RuntimeError("CONFLICT: expected revision moved")
        return board.comment(item_id, text, if_revision)
    comment, close = cv.closure_ports(moved)
    checker = cv.StaleReady(tmp_path / "moved.json", board.read, lambda _id: WHOLE,
                            comment=comment, close=close)
    assert checker.sweep(["w-1"]) == {"merged_on_main": 1, "unverified": 1, "closed": 0}
    assert board.items["w-1"].status == "open"


# ---------------------------------------------------------------- closure binding

def test_config_close_stale_ready_defaults_off_and_is_validated(tmp_path):
    assert _load(tmp_path, "").velocity_close_stale_ready is False
    cfg = _load(tmp_path, '[velocity]\ncensus = "/run/st/v.json"\nclose_stale_ready = true\n')
    assert cfg.velocity_close_stale_ready is True
    for body in ('[velocity]\nclose_stale_ready = true\n',
                 '[velocity]\ncensus = "/run/st/v.json"\nclose_stale_ready = "yes"\n'):
        with pytest.raises(config.ConfigError):
            _load(tmp_path, body)


def _bound_board(tmp_path, monkeypatch, body, *, seeds=True):
    from types import SimpleNamespace
    from shantytown import cli, ephemeral as eph
    from shantytown.protocols import WorkItem
    cfg = _load(tmp_path, '[velocity]\ncensus = "%s"\nrepos = ["o/r"]\n%s'
                % (tmp_path / "out" / "v.json", body))
    state = {"revision": 3, "status": "open"}
    log = {"transitions": [], "children": []}

    class Tracker:
        def get(self, item_id):
            return WorkItem(item_id, status=state["status"], revision=state["revision"])

        def update(self, *a, **k):
            raise AssertionError("closure must use the fenced transition")

        def open_children(self, ids):
            log["children"].append(list(ids))
            return {i: 0 for i in ids}

    if seeds:
        def fenced_transition(self, item_id, if_revision, text, *, close=False):
            assert if_revision == state["revision"]
            log["transitions"].append((item_id, if_revision, close))
            state["revision"] += 1
            if close:
                state["status"] = "closed"
            return state["revision"]
        Tracker.fenced_transition = fenced_transition
    record = {"item": "w-1", "repo": "o/r", "pr": 5, "name": "eph-x"}
    monkeypatch.setattr(eph, "records", lambda root, include_archive=False, where=None:
                        [r for r in [record] if where is None or where(r)])
    monkeypatch.setattr(eph, "live", lambda root: [])
    monkeypatch.setattr(cli, "_tracker", lambda a, **k: Tracker())
    monkeypatch.setattr(cli, "_priority_snapshot",
                        lambda a: ([{"id": "w-1", "priority": 1, "assignee": "lead-a"}], []))
    monkeypatch.setattr(cli, "_live_by_governor", lambda *a: {"base": 0})
    monkeypatch.setattr(cv, "gh_repo_events",
                        lambda repo, cutoff: cv.repo_row(cutoff - cv.MERGE_COVERAGE_S - 1,
                                                         [], [], cutoff))
    monkeypatch.setattr(cv, "gh_merge_proof", lambda links: WHOLE)
    lead = SimpleNamespace(name="lead-a", role="lead", retired=False,
                           effective_roles=lambda: ("lead",))
    verdict = SimpleNamespace(max_agents=7, signal_lost=False)
    cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [lead], None,
                       {"base": object()}, {"base": verdict})
    return json.loads((tmp_path / "out" / "v.json").read_text()), state, log


def test_tend_binding_reads_children_once_and_stays_observe_only_by_default(tmp_path, monkeypatch):
    data, state, log = _bound_board(tmp_path, monkeypatch, "")
    assert data["complete"] is True
    assert data["merged_on_main"] == 1 and data["unverified"] == 0
    assert log["children"] == [["w-1"]]
    assert log["transitions"] == [] and state["status"] == "open"


def test_tend_binding_closes_through_the_fenced_seeds_transition(tmp_path, monkeypatch):
    data, state, log = _bound_board(tmp_path, monkeypatch, "close_stale_ready = true\n")
    assert log["transitions"] == [("w-1", 3, False), ("w-1", 4, True)]
    assert state["status"] == "closed"
    # The prefetch serves the first read; each closure read-back asks again.
    assert log["children"][0] == ["w-1"] and len(log["children"]) > 1


def test_tend_binding_refuses_closure_without_a_fenced_transition(tmp_path, monkeypatch):
    data, state, log = _bound_board(tmp_path, monkeypatch, "close_stale_ready = true\n",
                                    seeds=False)
    assert data["complete"] is True and state["status"] == "open"
    assert data["unverified"] == 0
