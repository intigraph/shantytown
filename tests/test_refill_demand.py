"""Refill demand in the velocity census: what the recruiter could take, or UNKNOWN.

Every case is offline: a temporary ledger, literal ready rows, and a forge
double that records each request.
"""
import json
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from shantytown import cli, crew_velocity as cv, ephemeral as eph, ephemeral_archive
from shantytown import recruit, refill_demand as rd, velocity_forge as vf
from test_crew_velocity import _load, _sources
from test_recruit import finished, policy, row, sprint_task
from test_velocity_forge import GH, NOW, Forge
from test_velocity_work import change, forgejo_inventory, inventory

SPRINT = policy(max_agents=4, require_ready_label="sprint")
OPEN = policy(max_agents=4)
ON = vf.Source("github.com", "o/n", "github")


def evidence(root, rows, pol=SPRINT, *, heads=(), sources=(ON,), live=(), token=False):
    return rd.evidence(root, rows, pol, stamp=NOW, live=list(live), sources=sources,
                       open_heads=lambda source: None if heads is None else list(heads),
                       forge_token=token)


def counts(record, level):
    found = record[level]
    return tuple(found[k] for k in ("eligible", "attempted", "ineligible", "unknown"))


def record_job(root, item, *, archive=False, name="eph-task-aaaaaa", **changes):
    job = dict(finished(name, item, "failed", NOW - 10 * 86400), **changes)
    eph.write(root, job)
    if archive:
        ephemeral_archive.move(root, job)
    return job


# --- the supply cases an alert must tell apart ----------------------------------

def test_valid_p0_and_p1_are_counted_separately_and_once(tmp_path):
    rows = [sprint_task("a"), sprint_task("b", priority=1), sprint_task("c", priority=1),
            sprint_task("d", priority=2), sprint_task("a")]
    got = evidence(tmp_path, rows)
    assert got == {
        "complete": True, "timestamp": NOW, "recruit": True, "label_required": True,
        "room": {"total": 4, "ordinary": 4},
        "p0": dict(eligible=1, attempted=0, ineligible=0, unknown=0, reasons={}),
        "p1": dict(eligible=2, attempted=0, ineligible=0, unknown=0, reasons={})}


def test_the_label_rule_on_and_off(tmp_path):
    rows = [row("a", priority=0, issue_type="task"), row("b", priority=1, issue_type="task")]
    on, off = evidence(tmp_path, rows), evidence(tmp_path, rows, OPEN)
    assert counts(on, "p0") == counts(on, "p1") == (0, 0, 1, 0)
    assert counts(off, "p0") == counts(off, "p1") == (1, 0, 0, 0)
    assert (on["label_required"], off["label_required"]) == (True, False)


def test_a_blank_sprint_is_a_proven_zero_with_its_reason(tmp_path):
    got = evidence(tmp_path, [row(i, priority=0, issue_type="task") for i in "abc"])
    assert got["complete"] and got["p0"] == dict(
        eligible=0, attempted=0, ineligible=3, unknown=0, reasons={"ineligible": 3})
    empty = evidence(tmp_path, [])
    assert empty["complete"] and counts(empty, "p0") == (0, 0, 0, 0)


@pytest.mark.parametrize("archive", [False, True])
@pytest.mark.parametrize("changes", [{}, {"read_only": True}, {"job": "review"}])
def test_an_earlier_job_is_attempted_and_not_ineligible(tmp_path, archive, changes):
    record_job(tmp_path, "a", archive=archive, **changes)
    got = evidence(tmp_path, [sprint_task("a"), sprint_task("b")])
    assert counts(got, "p0") == (1, 1, 0, 0) and got["p0"]["reasons"] == {"attempted": 1}


def test_reserved_room_does_not_hide_p1_demand(tmp_path):
    live = [dict(name="eph-task-bbbbbb", state=eph.LIVE, item="x", priority=1, harness="codex"),
            dict(name="eph-task-cccccc", state=eph.LIVE, item="y", priority=1, harness="codex")]
    for job in live:
        eph.write(tmp_path, job)
    pol = replace(SPRINT, priority_slots=2)
    got = evidence(tmp_path, [sprint_task("a"), sprint_task("b", priority=1)], pol, live=live)
    assert got["room"] == {"total": 2, "ordinary": 0}
    assert counts(got, "p0") == counts(got, "p1") == (1, 0, 0, 0)


def test_a_paused_pool_and_a_recruiter_that_is_off_keep_the_demand(tmp_path):
    with eph.lock(tmp_path):
        eph.set_pool(tmp_path, actor="admin", now=NOW, paused=True)
    got = evidence(tmp_path, [sprint_task("a")], replace(SPRINT, recruit=False))
    assert got["room"] == {"total": 0, "ordinary": 0} and got["recruit"] is False
    assert counts(got, "p0") == (1, 0, 0, 0)


@pytest.mark.parametrize("fields, pol, why", [
    ({"labels": ["repo:o/n", "sprint", "hold"]}, SPRINT, "held"),
    ({"assignee": "someone"}, SPRINT, "not-ready"),
    ({"labels": ["sprint"]}, SPRINT, "repo-unknown"),
    ({"priority": 1}, replace(SPRINT, recruit_max_priority=0), "priority"),
    ({"issue_type": "haul"}, OPEN, "haul"),
    ({"bound_members": []}, OPEN, "haul"),
])
def test_a_definite_refusal_is_ineligible(tmp_path, fields, pol, why):
    got = evidence(tmp_path, [sprint_task("a", **fields)], pol)
    level = f"p{fields.get('priority', 0)}"
    assert got["complete"] and counts(got, level) == (0, 0, 1, 0)
    assert got[level]["reasons"] == {why: 1}


def test_an_open_pull_request_in_the_listing_is_ineligible(tmp_path):
    got = evidence(tmp_path, [sprint_task("x-1")], heads=["fix/X-1-repair"])
    assert counts(got, "p0") == (0, 0, 1, 0) and got["p0"]["reasons"] == {"open-pr": 1}


@pytest.mark.parametrize("pol", [SPRINT, OPEN, replace(SPRINT, recruit_max_priority=0)],
                         ids=["label", "no-label", "p0-only"])
def test_the_eligible_count_is_what_the_recruiter_then_queues(tmp_path, pol):
    record_job(tmp_path, "tried")
    rows = [sprint_task("a"), sprint_task("b", priority=1), sprint_task("tried"),
            row("plain", priority=0, issue_type="task"), sprint_task("held", labels=["hold"]),
            sprint_task("x-1"), sprint_task("owned", assignee="someone")]
    pol = replace(pol, max_agents=20)
    got = evidence(tmp_path, rows, pol, heads=["x-1"])
    recruit.fill(tmp_path, pol, read_ready=lambda: rows, admits=lambda h: True,
                 pr_heads=lambda repo: ["x-1"], now=NOW, log=lambda line: None)
    queued = [t["priority"] for t in eph.tickets(tmp_path)]
    assert queued and (got["p0"]["eligible"], got["p1"]["eligible"]) == (
        queued.count(0), queued.count(1))


# --- missing data is never a zero -----------------------------------------------

def _no_labels(rows):
    for each in rows:
        del each["labels"]


def _no_types(rows):
    for each in rows:
        del each["issue_type"]


@pytest.mark.parametrize("damage, over, why", [
    (None, dict(heads=None), "pr-unknown"),
    (None, dict(sources=()), "pr-unknown"),
    # Two forges hold the name, and nothing says which one a launch would use.
    (None, dict(sources=(ON, vf.Source("git.example", "o/n", "forgejo"))), "pr-unknown"),
    (None, dict(pol=replace(SPRINT, ready_hauls=True)), "haul-unknown"),
    (lambda rows: rows[0].update(unreadable_deps=["d"]), {}, "dependencies-unknown"),
    (lambda rows: rows[0].update(id=None), {}, "identity-unknown"),
    (lambda rows: rows.append(dict(rows[0], title="another")), {}, "identity-unknown"),
    (lambda rows: rows[0].update(issue_type=7), {}, "ineligible"),
    (_no_labels, {}, "ineligible"),
    (_no_types, {}, "ineligible"),
    (_no_labels, dict(pol=OPEN), "repo-unknown"),
])
def test_a_row_nobody_could_judge_has_no_eligible_count(tmp_path, damage, over, why):
    rows = [sprint_task("a")]
    if damage:
        damage(rows)
    got = evidence(tmp_path, rows, **over)
    assert got["complete"] is False
    assert counts(got, "p0") == (None, 0, 0, 1) and got["p0"]["reasons"] == {why: 1}
    assert "eligible_at_least" not in got["p0"]
    assert counts(got, "p1") == (0, 0, 0, 0)


def test_a_partly_judged_priority_states_only_its_proven_part(tmp_path):
    rows = [sprint_task("a"), sprint_task("b", labels=["repo:o/other", "sprint"]),
            sprint_task("c", priority=1)]
    got = evidence(tmp_path, rows)
    assert got["complete"] is False
    assert got["p0"]["eligible"] is None and got["p0"]["eligible_at_least"] == 1
    assert counts(got, "p1") == (1, 0, 0, 0)


def test_one_row_without_labels_is_unlabelled_when_others_carry_them(tmp_path):
    # Some trackers omit an empty list. That is an answer, not a gap.
    bare = sprint_task("b")
    del bare["labels"]
    assert counts(evidence(tmp_path, [sprint_task("a"), bare]), "p0") == (1, 0, 1, 0)


def _hot(root):
    (eph.ledger_dir(root) / "eph-task-dddddd.json").write_text("{")


def _ticket(root):
    eph.queue_dir(root).mkdir(parents=True, exist_ok=True)
    (eph.queue_dir(root) / f"{eph.TICKET_PREFIX}bad.json").write_text("{")


def _drop(root):
    (eph.queue_dir(root) / "dropped").mkdir(parents=True, exist_ok=True)
    (eph.queue_dir(root) / "dropped" / f"{eph.TICKET_PREFIX}bad.json").write_text("{")


def _pool(root):
    eph.pool_path(root).write_text("{")


def _archived_file(root):
    ephemeral_archive.archived_path(root, "eph-task-aaaaaa").write_text("{")


def _archived_gone(root):
    ephemeral_archive.archived_path(root, "eph-task-aaaaaa").unlink()


def _index_gone(root):
    ephemeral_archive.index_path(root).unlink()


@pytest.mark.parametrize("damage", [_hot, _ticket, _drop, _pool, _archived_file,
                                    _archived_gone, _index_gone])
def test_damaged_local_evidence_publishes_no_count(tmp_path, damage):
    record_job(tmp_path, "a", archive=True)
    rows = [sprint_task("a")]
    sources = _sources(ready_rows=lambda: rows,
                       refill_demand=lambda ready, stamp: evidence(tmp_path, ready))

    def sample():
        cv.tend_callback(tmp_path, tmp_path / "v.json", sources, now=NOW)
        return json.loads((tmp_path / "v.json").read_text())

    assert counts(sample()["refill_demand"], "p0") == (0, 1, 0, 0)
    damage(tmp_path)
    data = sample()
    # The raw count and the census survive; only the refined record is unknown.
    assert data["complete"] is True and data["ready_p0"] == 1
    assert set(data["refill_demand"]) == {"complete", "timestamp", "reason"}
    assert data["refill_demand"]["complete"] is False
    assert data["refill_demand"]["reason"] in cv.REASONS


def test_a_torn_index_line_from_an_interrupted_move_is_not_a_gap(tmp_path):
    # The record stays hot after such a crash, so nothing is missing.
    record_job(tmp_path, "a", archive=True)
    path = ephemeral_archive.index_path(tmp_path)
    path.write_text('{"name": "eph-task-e\n' + path.read_text())
    assert counts(evidence(tmp_path, [sprint_task("a")]), "p0") == (0, 1, 0, 0)


def test_rows_without_any_priority_are_unknown_not_an_empty_board(tmp_path):
    with pytest.raises(cv.Unknown):
        evidence(tmp_path, [sprint_task("a", priority=None)])


def test_a_partial_census_carries_no_demand(tmp_path):
    def broken():
        raise RuntimeError("ready read failed")
    asked = []
    cv.tend_callback(tmp_path, tmp_path / "v.json", _sources(
        ready_rows=broken, refill_demand=lambda *a: asked.append(a)), now=NOW)
    data = json.loads((tmp_path / "v.json").read_text())
    assert data["complete"] is False and "refill_demand" not in data and asked == []


# --- the open pull request listing is reused, never read again ------------------

def test_github_branches_come_from_the_work_request():
    asked = []

    def opened(repo, timeout):
        asked.append(repo)
        # Unresolved checks end the work record. The branch is known anyway.
        return inventory(change(1) | dict(headRefName="fix/a", mergeable="UNKNOWN"))
    provider = vf.github(vf.Budget(), get=lambda *a, **k: None, open_pulls=opened)
    with pytest.raises(cv.Unknown):
        provider.work("o/r", NOW, {})
    assert provider.open_heads == {"o/r": ["fix/a"]} and asked == ["o/r"]
    assert "headRefName" in vf._OPEN


@pytest.mark.parametrize("info", [
    inventory(change(1)),
    inventory(change(1) | dict(headRefName="")),
    dict(inventory(change(1) | dict(headRefName="a")),
         pullRequests=dict(totalCount=51, nodes=[change(1) | dict(headRefName="a")])),
    dict(inventory(), isArchived=True),
])
def test_an_unproved_github_listing_gives_no_branches(info):
    provider = vf.github(vf.Budget(), get=lambda *a, **k: None,
                         open_pulls=lambda repo, timeout: info)
    try:
        provider.work("o/r", NOW, {})
    except Exception:
        pass
    assert provider.open_heads == {}


@pytest.mark.parametrize("size, stop, requests, known", [
    (8, None, 1, True), (8, 0, 1, True), (71, None, 2, True), (71, 0, 1, False)])
def test_forgejo_branches_add_no_page(size, stop, requests, known):
    provider, pages, calls = forgejo_inventory(size)
    for page, _ in pages:
        for pull in page:
            pull["head"]["ref"] = f"b-{pull['number']}"
    if stop is not None:
        # A change the listing cannot judge ends the read at its own page.
        pages[0][0][stop].update(labels=[], draft=False)
        with pytest.raises(cv.Unknown):
            provider.work("o/r", NOW, {})
    else:
        provider.work("o/r", NOW, {})
    assert len(calls) == requests
    assert provider.open_heads == (
        {"o/r": [f"b-{i}" for i in range(1, size + 1)]} if known else {})


# --- the binding in the tend pass ------------------------------------------------

def _pass(tmp_path, monkeypatch, *, demand=True, extra=False, pool='require_ready_label = "sprint"'):
    """One census through the real binding. Returns it and every outside read."""
    from shantytown.br import BrTracker
    tmp_path.mkdir(exist_ok=True)
    cfg = _load(tmp_path, '[velocity]\ncensus = "%s"\nrepos = ["github.com/o/n"]\n'
                '[ephemeral]\nmax_agents = 4\nrecruit = true\n[ephemeral.pool]\n%s\n'
                % (tmp_path / "v.json", pool))
    (tmp_path / "dispatch-receipts").mkdir()
    reads = []
    rows = [sprint_task("a"), sprint_task("b", priority=1), sprint_task("x-1"),
            row("plain", priority=0, issue_type="task")]

    class Tracker(BrTracker):
        def _bd(self, *args):
            return self._bd_in(self.repo, *args)

        def _bd_in(self, repo, *args, stdin=None):
            reads.append(("tracker", repo, *args))
            if repo == "/extra":
                return subprocess.CompletedProcess(args, 1, "", "unavailable")
            return subprocess.CompletedProcess(args, 0, json.dumps(rows), "")

    def tracker(a, **kw):
        found = Tracker("/primary")
        found.extra_repos = ["/extra"] if extra else []
        return found

    rest = Forge(GH, 100).add("o/n")

    def opened(repo, *, timeout):
        reads.append(("open", repo))
        return inventory(change(1, held=True) | dict(headRefName="fix/x-1"))

    def get(path, *, timeout):
        reads.append(("rest", path))
        return rest(path, timeout=timeout)
    with monkeypatch.context() as patch:
        patch.setattr(cli, "_tracker", tracker)
        patch.setattr(cli, "_live_by_governor", lambda *a: {})
        patch.setattr(vf, "forges", lambda api, budget: vf.Forges(
            {"github": lambda: vf.github(budget, get=get, open_pulls=opened)}))
        if not demand:
            real = cv.Sources
            patch.setattr(cv, "Sources", lambda **kw: real(**dict(kw, refill_demand=None)))
        lead = SimpleNamespace(name="lead-a", role="lead", retired=False, pane=None,
                               effective_roles=lambda: ("lead",))
        cli._crew_velocity(SimpleNamespace(root=str(tmp_path)), cfg, [lead], None,
                           {"base": object()},
                           {"base": SimpleNamespace(max_agents=7, signal_lost=False)})
    data = json.loads((tmp_path / "v.json").read_text())
    assert data["complete"], data
    return data, reads


def test_the_pass_reports_demand_with_no_extra_read_and_the_same_raw_record(tmp_path, monkeypatch):
    monkeypatch.setattr(cv.time, "time", lambda: NOW)
    before, old = _pass(tmp_path / "before", monkeypatch, demand=False)
    after, new = _pass(tmp_path / "after", monkeypatch)
    got = after.pop("refill_demand")
    assert sorted(new) == sorted(old) and sum(r[0] == "tracker" for r in new) == 1
    assert sum(r[0] == "open" for r in new) == 1
    assert after == before and after["complete"] is True
    # The raw backlog keeps all three P0 items; one of them is refill demand.
    assert (after["ready_p0"], after["ready_p1"]) == (3, 1)
    assert got["complete"] and counts(got, "p0") == (1, 0, 2, 0)
    assert got["p0"]["reasons"] == {"ineligible": 1, "open-pr": 1}
    assert counts(got, "p1") == (1, 0, 0, 0)
    # Counts only: no item, title or branch leaves the pass.
    assert not any(text in json.dumps(got) for text in ("x-1", "plain", "work ", "o/n"))


def test_an_unread_extra_store_leaves_demand_unknown(tmp_path, monkeypatch, capsys):
    data, reads = _pass(tmp_path, monkeypatch, extra=True)
    assert [r[1] for r in reads if r[0] == "tracker"] == ["/primary", "/extra"]
    assert data["complete"] is True and data["ready_p0"] == 3
    assert data["refill_demand"] == {"complete": False, "timestamp": data["timestamp"],
                                     "reason": "partial"}
