"""A PR closed at the event's own head ends the event; a reopening offers it again.

A closed PR keeps its hold label, and time on hold never expires an event, so a
review event for one was offered, read and refused on every drain without end."""
import json
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from test_ephemeral import _st, store  # noqa: F401
from test_pr_auto_merge import HEAD, Forge

from shantytown import cli, ephemeral as eph, pr_auto_merge as auto, pr_events as pe

HOUR = 3600
T0 = 1_800_000_000
NEW = "b" * 40
HOLD = [{"name": "hold"}]


def _event(head=HEAD, job="review", reason="new-head-unreviewed"):
    return dict(event_id=pe.event_id("o/n", 7, head, job), repo="o/n", pr=7, head=head,
                job=job, item="it-1", reason=reason)


@pytest.fixture(params=["none", "non-author"])
def mode(request):
    return request.param


@pytest.fixture
def drain(store, tmp_path, monkeypatch, mode):
    """The real drain, arm and disarm over one fake PR; `none` arms a review
    event and `non-author` disarms it before recruiting a review."""
    root, _, launched = store
    with (root / "shantytown.toml").open("a") as config:
        config.write('[ephemeral.harness_by_job]\nreview = "claude"\n')
    f = Forge()
    f.info.update(merged=False, mergeable_state="blocked")
    f.node.update(mergedAt=None, mergeCommit=None)
    d = SimpleNamespace(f=f, root=root, launched=launched, reads=[], writes=[], clock=[T0],
                        answer=None, listed=None, events=[_event()], eid=_event()["event_id"])

    def run(argv, **kw):
        if "--disable-auto" in argv or any("dequeuePullRequest(input:" in x for x in argv):
            d.writes.append(argv)
            f.node.update(autoMergeRequest=None, isInMergeQueue=False, mergeQueueEntry=None)
            return CompletedProcess(argv, 0, '{"data":{"dequeuePullRequest":{}}}', "")
        if argv[1:3] == ["pr", "merge"]:
            d.writes.append(argv)
        elif d.answer is not None:
            return d.answer(argv)
        elif any("REMOVED_FROM_MERGE_QUEUE_EVENT" in x for x in argv):
            return CompletedProcess(argv, 0, json.dumps({"data": {"repository": {"pullRequest": {
                "headRefOid": HEAD, "timelineItems": {"nodes": []},
                "commits": {"nodes": [{"commit": {"oid": HEAD, "checkSuites": {"nodes": []},
                                                  "committedDate": "2026-01-01T00:00:00Z"}}]}}}}}), "")
        return f.run(argv, **kw)

    def gh(path, *args):
        if "pulls?state=open" in path:
            if d.listed is not None:
                return d.listed
            return [f.info] if f.info["state"] == "open" else []
        d.reads.append(path)
        if path.startswith("repos/o/n/issues/7/events?"):
            return [dict(id=1, event="labeled", label={"name": "hold"}, created_at="2027-01-01T00:00:00Z")
                    ] if f.info["labels"] else []
        if path.endswith("/status"):
            return {"sha": f.info["head"]["sha"], "state": "pending", "total_count": 1}
        if "/check-runs?" in path:
            return {"total_count": 0, "check_runs": []}
        return f.gh(path)

    def go(*extra):
        d.reads.clear()
        path = tmp_path / "events.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in d.events))
        return _st(root, "--drain-events", str(path), *extra)

    def close():
        f.info["state"], f.node["state"] = "closed", "CLOSED"

    def reopen():
        f.info["state"], f.node["state"] = "open", "OPEN"

    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr(auto.subprocess, "run", run)
    disarm = auto.disarm                # its `run` default was bound at import
    monkeypatch.setattr(auto, "disarm", lambda *args, **kw: disarm(*args, **{**kw, "run": run}))
    monkeypatch.setattr(cli.time, "time", lambda: d.clock[0])
    monkeypatch.setattr(cli, "_spawn_review_mode", lambda *a, **k: mode)
    monkeypatch.setattr(cli, "_spawn_verdict_approval", lambda *a, **k: {})
    d.go, d.close, d.reopen = go, close, reopen
    d.outcome = lambda eid=d.eid: pe.settled(root).get(eid, {}).get("outcome")
    return d


@pytest.mark.parametrize("mode", ["none"], indirect=True)
def test_a_held_pr_that_closes_settles_once_and_is_not_read_again(drain):
    drain.f.info["labels"] = HOLD
    assert drain.go() == cli.CANNOT_TELL
    assert drain.outcome() is None, "a hold on an open PR stays pending"
    drain.close()                       # the label stays on the closed PR
    drain.clock[0] += 72 * HOUR         # all of it on hold, so nothing expires
    assert drain.go() == cli.OK
    assert drain.outcome() == pe.PR_CLOSED
    ledger = pe._ledger(drain.root)
    for _ in range(2):
        assert drain.go() == cli.OK
        assert drain.reads == [], "a settled event costs no PR read"
        assert pe._ledger(drain.root) == ledger
    assert not drain.writes and not drain.launched


@pytest.mark.parametrize("labels", [[], HOLD])
def test_a_closed_head_settles_in_either_review_mode(drain, labels):
    drain.f.info["labels"] = labels
    drain.close()
    drain.events *= 2                   # a repeated line settles nothing twice
    for _ in range(2):
        assert drain.go() == cli.OK
    assert [r["outcome"] for r in pe._ledger(drain.root)] == [pe.PR_CLOSED]
    assert not drain.writes and not drain.launched


def test_a_preview_records_nothing(drain):
    drain.close()
    assert drain.go("--dry-run") == cli.OK
    assert pe._ledger(drain.root) == []


UNPROVED = {
    "rest-open": lambda d: d.f.info.update(state="open"),
    "rest-merged-missing": lambda d: d.f.info.pop("merged"),
    "node-open": lambda d: d.f.node.update(state="OPEN"),
    "node-state-missing": lambda d: d.f.node.pop("state"),
    "node-merged-missing": lambda d: d.f.node.pop("merged"),
    "node-merged-at": lambda d: d.f.node.update(mergedAt="2027-01-01T00:00:00Z"),
    "node-merged-at-missing": lambda d: d.f.node.pop("mergedAt"),
    "node-merge-commit": lambda d: d.f.node.update(mergeCommit={"oid": "d" * 40}),
    "node-queued": lambda d: d.f.node.update(isInMergeQueue=True, mergeQueueEntry={"id": "MQ_1"}),
    "node-armed": lambda d: d.f.node.update(autoMergeRequest={"enabledAt": "now"}),
    "node-arm-missing": lambda d: d.f.node.pop("autoMergeRequest"),
    "node-head-moved": lambda d: d.f.node.update(headRefOid=NEW),
    "rest-head-moved": lambda d: d.f.info.update(head={**d.f.info["head"], "sha": NEW}),
    "node-other-pr": lambda d: d.f.node.update(id="PR_2"),
    "node-other-number": lambda d: d.f.node.update(number=8),
    "node-other-base": lambda d: d.f.node.update(baseRefName="release"),
}


@pytest.mark.parametrize("case", sorted(UNPROVED))
def test_an_unproved_or_changed_identity_never_settles_as_closed(drain, mode, case):
    drain.close()
    UNPROVED[case](drain)
    if (mode, case) == ("non-author", "node-open"):
        # Proved unarmed, so the older check before a spawn decides, by its own rule.
        assert drain.go() == cli.OK
        assert drain.outcome() == "superseded" and not drain.launched
        return
    for _ in range(2):
        assert drain.go() == cli.CANNOT_TELL
        assert drain.outcome() is None
    assert not drain.launched
    assert not [w for w in drain.writes if w[1:3] == ["pr", "merge"] and "--auto" in w]


@pytest.mark.parametrize("stdout,code", [
    ("", 1), ("", 0), ('{"data":{"repository":', 0), ('{"data":null}', 0),
    ('{"data":{"repository":{"nameWithOwner":"o/n","pullRequest":null}}}', 0),
    ('{"data":{},"errors":[{"message":"timeout"}]}', 0)])
def test_a_missing_answer_never_settles_as_closed(drain, stdout, code):
    drain.close()
    drain.answer = lambda argv: CompletedProcess(argv, code, stdout, "")
    assert drain.go() == cli.CANNOT_TELL
    assert drain.outcome() is None and not drain.writes
    drain.answer = None                 # the next readable answer does settle it
    assert drain.go() == cli.OK
    assert drain.outcome() == pe.PR_CLOSED


@pytest.mark.parametrize("mode", ["none"], indirect=True)
@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_close_read_after_the_arm_request_stays_pending(drain, exit_code):
    """The request may have taken effect, so that read decides nothing."""
    native = drain.f.run

    def run(argv, **kw):
        if argv[1:3] == ["pr", "merge"]:
            drain.f.node["state"] = "CLOSED"
            return CompletedProcess(argv, exit_code, "", "")
        return native(argv, **kw)

    drain.f.run = run
    assert drain.go() == cli.CANNOT_TELL
    assert len(drain.writes) == 1 and drain.outcome() is None


def test_a_close_read_after_the_disarm_request_is_not_terminal():
    f = Forge()
    f.node["autoMergeRequest"] = {"enabledAt": "earlier"}

    def run(argv, **kw):
        if "--disable-auto" in argv:
            f.info.update(state="closed", merged=False)
            f.node.update(state="CLOSED", autoMergeRequest=None, mergedAt=None, mergeCommit=None)
            return CompletedProcess(argv, 0, "", "")
        return f.run(argv, **kw)

    with pytest.raises(eph.Refused) as caught:
        auto.disarm("o/n", 7, HEAD, gh=f.gh, run=run, reason="merge hold")
    assert not isinstance(caught.value, auto.ClosedUnmerged)


@pytest.mark.parametrize("mode", ["none"], indirect=True)
def test_reopening_at_the_same_head_offers_the_event_again_with_a_new_clock(drain):
    drain.f.info["labels"] = HOLD
    assert drain.go() == cli.CANNOT_TELL
    drain.close()
    assert drain.go() == cli.OK
    drain.reopen()
    drain.f.info["labels"] = []
    drain.f.after = "refused"
    drain.clock[0] += 72 * HOUR
    assert drain.go("--dry-run") == cli.OK
    assert drain.outcome() == pe.PR_CLOSED, "a preview reopens nothing"
    assert drain.go() == cli.CANNOT_TELL
    assert drain.outcome() is None, "the wait before the close must not expire it"
    drain.f.after = "auto"
    for _ in range(2):
        assert drain.go() == cli.OK
        assert drain.outcome() == "admitted"
    assert len(drain.writes) == 2       # one refused request, one accepted


@pytest.mark.parametrize("mode", ["none"], indirect=True)
def test_closing_again_after_a_reopening_settles_again(drain):
    drain.close()
    assert drain.go() == cli.OK
    drain.reopen()
    drain.f.info["labels"] = HOLD
    assert drain.go() == cli.CANNOT_TELL
    drain.close()
    for _ in range(2):
        assert drain.go() == cli.OK
        assert drain.outcome() == pe.PR_CLOSED


@pytest.mark.parametrize("rows", [
    [{"number": 7}], [{"number": 8, "state": "open", "head": {"sha": HEAD}}],
    [{"number": 7, "state": "open", "head": {"sha": NEW}}],
    [{"number": 7, "state": "open", "head": None}], {"message": "unreadable"}])
def test_a_listing_that_does_not_prove_the_reopening_keeps_the_settlement(drain, rows):
    drain.close()
    assert drain.go() == cli.OK
    drain.listed = rows
    drain.go()
    assert drain.outcome() == pe.PR_CLOSED and not drain.writes and not drain.launched


@pytest.mark.parametrize("mode", ["none"], indirect=True)
def test_a_new_head_after_the_close_is_still_eligible(drain, monkeypatch):
    drain.close()
    assert drain.go() == cli.OK
    drain.reopen()
    drain.f.info["head"] = {**drain.f.info["head"], "sha": NEW}
    armed = []
    monkeypatch.setattr(cli, "_spawn_auto_merge",
                        lambda a, repo, pr, head: armed.append(head) or ("auto-merge", "armed"))
    drain.events.append(_event(NEW))
    assert drain.go() == cli.OK
    assert armed == [NEW]
    assert drain.outcome(_event(NEW)["event_id"]) == "admitted"
    assert drain.outcome() == pe.PR_CLOSED


@pytest.mark.parametrize("mode", ["none"], indirect=True)
def test_the_rest_budget_drain_settles_and_reopens_too(drain, monkeypatch):
    drain.close()
    listed = cli._gh_json
    monkeypatch.setattr(cli, "_gh_request", lambda path, *a: (
        {"resources": {"core": {"remaining": 5000}}} if path == "rate_limit" else listed(path)))
    budget = ("--github-rest-budget", "60", "1000")
    assert drain.go(*budget) == cli.OK
    assert drain.outcome() == pe.PR_CLOSED
    assert drain.go(*budget) == cli.OK and drain.reads == []
    drain.reopen()
    for _ in range(2):                  # listed now, selected by the next tick at the latest
        drain.go(*budget)
    assert drain.outcome() == "admitted" and len(drain.writes) == 1


def test_a_closed_pr_is_still_an_ordinary_refusal_to_an_attended_caller():
    f = Forge()
    f.info.update(state="closed", merged=False)
    f.node.update(state="CLOSED", mergedAt=None, mergeCommit=None)
    with pytest.raises(eph.Refused, match="PR is closed"):
        f.arm(verdict={"approved": True})
    assert not f.calls
