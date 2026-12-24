"""A head the merge queue failed twice gets one fix job and is not armed again.

The auto-merge cron stops arming such a head and appends one ci-red task row
with `queue_run`. Before this the drain dropped the run, keyed the row on the
head's ordinary ci-red task id (so a settled ci-red task swallowed it), the
done-head guard refused the fix because the PR's own checks were green, and
dropped_arm put the same head back in the queue. Each check is shown saying no.
No test arms or enqueues anything live: every forge call is a fake.
"""
from __future__ import annotations

import json
from subprocess import CompletedProcess

import pytest

from shantytown import cli
from shantytown import ephemeral as eph
from shantytown import pr_auto_merge as auto
from shantytown import pr_events as pe

from test_ephemeral import _st, store  # noqa: F401
from test_pr_auto_merge import Forge
from test_pr_events import HEAD, NEWER, _ev, _write
from test_pr_events import no_discovery, offline_source_checkout, _publication_binding  # noqa: F401

# Collection imports this module before any fixture runs, so this is the real
# reader; conftest stubs it to "no failures" for the rest of the suite.
REAL_QUEUE_FAILURES = auto.queue_failures
RUN = "https://github.com/o/n/actions/runs/123456"


def _queue_row(head=HEAD, run=RUN, failing=("check:integration",), **over):
    row = _ev(reason="ci-red", head=head, queue_run=run, **over)
    if failing is not None:
        row["failing"] = list(failing)
    return row


# --- the row

def test_queue_row_keeps_its_run_and_gets_its_own_consumer_id():
    plain = pe.parse(json.dumps(_ev(reason="ci-red")))
    queued = pe.parse(json.dumps(_queue_row()))
    assert queued["queue_run"] == RUN and queued["failing"] == ["check:integration"]
    assert queued["producer_event_id"] == plain["event_id"]
    assert queued["event_id"] == pe.queue_failure_id(plain["event_id"]) != plain["event_id"]
    # A null run is the producer saying it found no failed Actions run.
    assert pe.parse(json.dumps(_queue_row(run=None, failing=None)))["queue_run"] is None
    assert "queue_run" not in plain


@pytest.mark.parametrize("over", [
    dict(job="triage"), dict(reason="changes-requested"), dict(forge="forgejo"),
    dict(queue_run="https://github.com/other/repo/actions/runs/1"),
    dict(queue_run="http://github.com/o/n/actions/runs/1"),
    dict(queue_run="https://github.com/o/n/pull/7"), dict(queue_run=7),
])
def test_queue_row_refuses_what_is_not_a_merge_queue_failure(over):
    row = _queue_row()
    if over.get("job") == "triage":
        row.update(job="triage", event_id=pe.triage_id("o/n", 7, HEAD, row["failing"]))
    elif over.get("forge"):
        row.update(forge="forgejo", event_id=pe.event_id("forgejo:o/n", 7, HEAD, "task"))
    elif "reason" in over:
        row.pop("failing")
        row.update(over)
    else:
        row.update(over)
    with pytest.raises(ValueError):
        pe.parse(json.dumps(row))


def test_queue_evidence_is_checked_against_the_spawn_it_rides_on():
    wire = pe.queue_failure_wire(pe.parse(json.dumps(_queue_row())))
    assert pe.queue_failure_check(wire, "o/n", HEAD) == wire
    for bad in (dict(wire, head=NEWER), dict(wire, extra=1), dict(wire, failing="x")):
        with pytest.raises(ValueError):
            pe.queue_failure_check(bad, "o/n", HEAD)
    with pytest.raises(ValueError):
        pe.queue_failure_check(wire, "o/other", HEAD)


# --- the drain

def _settled_ci_red(root):
    pe.settle(root, pe.parse(json.dumps(_ev(reason="ci-red"))), "admitted", 1.0, "ci-red")


def test_queue_row_after_a_settled_ci_red_task_starts_one_job(store, tmp_path):
    root, _panes, launched = store
    _settled_ci_red(root)
    ordinary = _ev(reason="ci-red")
    # Without queue_run the same line is the settled event and starts nothing.
    assert _st(root, "--drain-events", str(_write(tmp_path / "plain.jsonl", ordinary))) == cli.OK
    assert not launched
    path = _write(tmp_path / "ev.jsonl", ordinary, _queue_row())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 1
    (rec,) = eph.records(root)
    assert rec["merge_queue_failure"] == {"head": HEAD, "queue_run": RUN,
                                          "failing": ["check:integration"]}
    assert rec["request_id"] == pe.queue_failure_id(ordinary["event_id"])
    prompt = cli._spawn_prompt_text(rec)
    assert "MERGE-QUEUE FAILURE" in prompt and RUN in prompt and '"check:integration"' in prompt

    # A second identical row is the same consumer event: no second job.
    rec["state"] = eph.DONE
    eph.write(root, rec)
    path = _write(tmp_path / "ev.jsonl", ordinary, _queue_row(), _queue_row())
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 1

    # A new head is a new count and a new event.
    path = _write(tmp_path / "ev.jsonl", _queue_row(), _queue_row(head=NEWER))
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(launched) == 2
    newest = max(eph.records(root), key=lambda r: r["spawned_at"])
    assert newest["merge_queue_failure"]["head"] == NEWER


def test_ordinary_ci_red_job_carries_no_queue_evidence(store, tmp_path):
    root, _panes, launched = store
    assert _st(root, "--drain-events", str(_write(tmp_path / "ev.jsonl", _ev(reason="ci-red")))) == cli.OK
    (rec,) = eph.records(root)
    assert "merge_queue_failure" not in rec
    assert "MERGE-QUEUE FAILURE" not in cli._spawn_prompt_text(rec)


# --- the done-head guard

def _guard(monkeypatch, tmp_path, rec):
    from types import SimpleNamespace
    prior = {"name": "eph-task-old", "ended_at": 1.0, "result": {"verdict": "done"}}
    monkeypatch.setattr(eph, "latest_task_report", lambda root, item: prior)
    monkeypatch.setattr(eph, "reported_pr_head", lambda p: ("o/n", 7, HEAD))
    # The PR's own checks are green, which is the usual state of a queue failure.
    from shantytown import ci_red_notify
    monkeypatch.setattr(ci_red_notify, "checks", lambda ev, api: [])
    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg: None)
    monkeypatch.setattr(cli, "_spawn_changes_requested_since", lambda *a: False)
    return cli._spawn_done_head_guard(SimpleNamespace(root=tmp_path), rec, {"head": HEAD})


def test_queue_failure_at_the_head_lifts_the_done_head_hold(monkeypatch, tmp_path):
    rec = dict(item="it-1", repo="o/n", pr=7,
               merge_queue_failure={"head": HEAD, "queue_run": RUN, "failing": []})
    assert _guard(monkeypatch, tmp_path, rec) is None


@pytest.mark.parametrize("evidence", [None, {"head": NEWER, "queue_run": RUN, "failing": []}])
def test_done_head_hold_stands_without_queue_evidence_for_that_head(monkeypatch, tmp_path, evidence):
    rec = dict(item="it-1", repo="o/n", pr=7)
    if evidence:
        rec["merge_queue_failure"] = evidence
    with pytest.raises(eph.Refused, match="reported done"):
        _guard(monkeypatch, tmp_path, rec)


# --- the arm path

def _removal(at, reason="failed_checks"):
    return {"__typename": "RemovedFromMergeQueueEvent", "createdAt": at, "reason": reason}


def _queue_answer(removals, *, head=HEAD, suites=("2026-12-21T09:00:00Z",)):
    return {"data": {"repository": {"pullRequest": {
        "headRefOid": head,
        "commits": {"nodes": [{"commit": {"oid": head, "committedDate": "2026-12-21T08:00:00Z",
                                          "checkSuites": {"nodes": [{"createdAt": t} for t in suites]}}}]},
        "timelineItems": {"nodes": removals}}}}}


class QueueForge(Forge):
    """The admission fake, plus the timeline the queue count reads."""

    def __init__(self, removals=(), answer=None):
        super().__init__()
        self.answer = answer if answer is not None else _queue_answer(list(removals))
        self.queue_reads = 0

    def run(self, argv, **kw):
        if argv[1:3] == ["api", "graphql"] and "timelineItems" in argv[4]:
            self.queue_reads += 1
            return CompletedProcess(argv, 0, json.dumps(self.answer), "")
        return super().run(argv, **kw)


@pytest.fixture
def queue_reader(monkeypatch):
    # conftest stubs the count to "no failures"; these tests read the real one.
    monkeypatch.setattr(auto, "queue_failures", REAL_QUEUE_FAILURES)


TWICE = [_removal("2026-12-21T10:00:00Z"), _removal("2026-12-21T11:00:00Z")]


def test_arm_refuses_a_head_the_queue_failed_twice(queue_reader):
    f = QueueForge(TWICE)
    with pytest.raises(eph.Refused, match="removed o/n#7 at head .* 2 times"):
        f.arm(review_mode="none")
    assert f.calls == [] and f.queue_reads == 1


@pytest.mark.parametrize("removals", [
    [],
    [_removal("2026-12-21T10:00:00Z")],                                  # one more try
    [_removal("2026-12-21T10:00:00Z"), _removal("2026-12-21T11:00:00Z", "manual")],
    [_removal("2026-12-21T08:30:00Z"), _removal("2026-12-21T11:00:00Z")],  # one before this head
])
def test_arm_still_arms_below_two_failures_at_this_head(queue_reader, removals):
    f = QueueForge(removals)
    assert f.arm(review_mode="none")[0] == "auto-merge"
    assert len(f.calls) == 1


@pytest.mark.parametrize("answer", [
    {"errors": [{"message": "boom"}]},
    _queue_answer([{"__typename": "RemovedFromMergeQueueEvent", "createdAt": "2026-12-21T10:00:00Z",
                    "reason": None}]),
    _queue_answer([_removal("yesterday")]),
    {"data": {"repository": {"pullRequest": None}}},
])
def test_an_unreadable_queue_timeline_never_arms(queue_reader, answer):
    f = QueueForge(answer=answer)
    with pytest.raises(eph.Refused, match="merge-queue removals unreadable"):
        f.arm(review_mode="none")
    assert f.calls == []


def test_a_moved_head_never_arms(queue_reader):
    f = QueueForge(answer=_queue_answer([], head=NEWER))
    with pytest.raises(eph.Refused, match="no longer at head"):
        f.arm(review_mode="none")
    assert f.calls == []


def test_dry_run_reads_no_queue_and_arms_nothing(queue_reader):
    f = QueueForge(TWICE)
    assert f.arm(review_mode="none", dry_run=True)[0] == "dry-run"
    assert f.calls == [] and f.queue_reads == 0


def _green_gh(f):
    def gh(path):
        if path.endswith("/status"):
            return {"sha": HEAD, "state": "success", "total_count": 1}
        if "/check-runs?" in path:
            return {"total_count": 1, "check_runs": [dict(
                head_sha=HEAD, status="completed", conclusion="success")]}
        return f.gh(path)
    return gh


@pytest.mark.parametrize("removals,reopens", [(TWICE, False), (TWICE[:1], True), ([], True)])
def test_dropped_arm_does_not_reopen_after_two_queue_failures(queue_reader, removals, reopens):
    f = QueueForge(removals)
    f.info.update(auto_merge=None, mergeable_state="clean")
    assert auto.dropped_arm("o/n", 7, HEAD, gh=_green_gh(f), run=f.run) is reopens
    assert f.calls == []


def test_dropped_arm_on_an_unreadable_timeline_raises_and_arms_nothing(queue_reader):
    f = QueueForge(answer={"errors": [{"message": "boom"}]})
    f.info.update(auto_merge=None, mergeable_state="clean")
    with pytest.raises(eph.Refused):
        auto.dropped_arm("o/n", 7, HEAD, gh=_green_gh(f), run=f.run)
    assert f.calls == []


def test_settled_admission_is_not_rearmed_by_the_drain_after_two_failures(
        store, tmp_path, monkeypatch, queue_reader):
    root, _panes, launched = store
    f = QueueForge(TWICE)
    f.info.update(auto_merge=None, mergeable_state="clean")
    monkeypatch.setattr(auto.subprocess, "run", f.run)

    def gh(path):
        if "pulls?" in path:
            return []
        return _green_gh(f)(path)
    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a: f.arm(review_mode="none"))
    event = dict(event_id=pe.event_id("o/n", 7, HEAD, "auto-merge"), repo="o/n", pr=7,
                 head=HEAD, job="auto-merge", item="it-1", reason="review-satisfied")
    pe.settle(root, event, "admitted", 1, "enqueued; entry MQ_1")
    path = _write(tmp_path / "events.jsonl", event)
    before = pe._ledger(root)
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert f.calls == [] and not launched and pe._ledger(root) == before
    # One failure only: the same drain reopens and arms, as before.
    f.answer = _queue_answer(TWICE[:1])
    assert _st(root, "--drain-events", str(path)) == cli.OK
    assert len(f.calls) == 1
