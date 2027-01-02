"""An approve ends a draft that waited for nothing but that review.

Replayed failure: a pull request st opened as a held draft, because it changed a
listed path, was approved at its current head and stayed a held draft until a
person marked it ready. Every test below runs the real arm path against an
in-memory forge. The refusals share one fixture with the release they refuse, so
each shows a no where the same call would otherwise act.
"""
import json
import time
from datetime import datetime, timezone
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from test_pr_auto_merge import HEAD
from test_pr_hold import GUARD_CHANGE, HOLD_LIST, ending, existing, parse_hold  # noqa: F401
from test_review_gate import live, record, review
from test_review_changes_binding import (  # noqa: F401
    JOB, ReviewForge, a_for, no_identity_service, signed)
from test_task_checkpoint import source  # noqa: F401
from test_task_publication import repair  # noqa: F401

from shantytown import cli, ephemeral as eph, hold_comment, pr_auto_merge, pr_hold, review_hold
from shantytown import files, forge_lifecycle, review_handoff, task_publication as pub

NEW = "d" * 40
AUTHOR = "eph-task-abc123"
BRANCH = f"wt/{AUTHOR}"
EVENT = 41


def hold_words(**change):
    return hold_comment.render(dict(hold_comment.DEFAULT, **change), datetime.now(timezone.utc))


class DraftForge(ReviewForge):
    """A held draft that st opened. `fault` names the one step that goes wrong."""

    def __init__(self, fault=None):
        super().__init__()
        self.fault, self.steps = fault, []
        self.node["autoMergeRequest"] = None
        self.info.update(draft=True, labels=[{"name": "keep"}, {"name": "hold"}],
                         user={"login": self.login})
        self.info["head"]["ref"] = BRANCH
        self.events.append(self.labelled(EVENT))
        self.say(hold_words())

    def labelled(self, number, login=None):
        return {"id": number, "event": "labeled", "label": {"name": "hold"}, "created_at": self.stamp(),
                "actor": {"login": login or self.login}}

    def say(self, body, login=None):
        self.issue_comments.append(dict(
            id=len(self.issue_comments) + 1, body=body, user={"login": login or self.login},
            author_association="MEMBER", created_at="2026-12-31T10:00:00Z"))

    @property
    def names(self):
        return [row["name"] for row in self.info["labels"]]

    def gh(self, path):
        if path == "repos/o/n/issues/7/comments?per_page=100&page=1":
            return self.issue_comments
        # A read is a snapshot: what it returned must not change under the caller.
        return json.loads(json.dumps(super().gh(path)))

    def run(self, argv, **kw):
        if any("markPullRequestReadyForReview" in part for part in argv):
            assert f"id={self.info['node_id']}" in argv
            self.steps.append("ready")
            if self.fault == "ready-refused":
                return CompletedProcess(argv, 1, "", "forbidden")
            self.info["draft"] = False
            if self.fault == "head-moved-after-ready":
                self.info["head"]["sha"] = NEW
            if self.fault == "relabelled-after-ready":
                self.events += [dict(self.labelled(90), event="unlabeled"), self.labelled(91)]
            if self.fault == "ready-reply-lost":
                raise TimeoutError("reply lost")
        elif "DELETE" in argv:
            self.steps.append("unhold")
            if self.fault == "delete-refused":
                return CompletedProcess(argv, 1, "", "HTTP 502")
            super().run(argv, **kw)
            if self.fault == "head-moved-after-delete":
                self.info["head"]["sha"] = NEW
            if self.fault == "delete-reply-lost":
                raise TimeoutError("reply lost")
            return CompletedProcess(argv, 0, "[]", "")
        elif argv[1:3] == ["pr", "merge"]:
            assert not self.info["draft"] and "hold" not in self.names
            self.steps.append("arm")
            return super().run(argv, **kw)
        else:
            return super().run(argv, **kw)
        return CompletedProcess(argv, 0, "{}", "")


def author(root, *, name=AUTHOR, policy=None, hold=None, **change):
    """The record a finished task job leaves after st opened its held draft."""
    receipt = dict(
        repo="o/n", pr=7, branch=BRANCH, head=HEAD, verified=True,
        hold_policy={"sources": ["protected"], "review_only": False, "node_id": "PR_1",
                     "base_ref": "main", "release": "independent-review", **(policy or {})},
        hold={"set": True, "draft": True, "event": EVENT, "actor": "operator", **(hold or {})})
    rec = {**dict(name=name, job="task", state=eph.DONE, repo="o/n", pr=7, item="it-1",
                  spawned_at=1.0, ended_at=2.0, publication=receipt), **change}
    eph.write(root, rec)
    return rec


APPROVED = {"approved": True, "blocking": []}


@pytest.fixture
def approve(tmp_path, monkeypatch):
    """Land one verified approve at HEAD; returns its state and receipt."""
    signed(monkeypatch, APPROVED)

    def go(f, *, head=HEAD, mode="non-author", approval=JOB):
        return cli._spawn_auto_merge(a_for(tmp_path), "o/n", 7, head, gh=f.gh, run=f.run,
                                     quipu=object(), approval=approval,
                                     review_reader=lambda *a, **k: [{"mode": mode}])
    return go


def untouched(f):
    return f.info["draft"] is True and "hold" in f.names and not f.steps


# --- the intent is written down when the hold is made ---------------------------

def test_a_listed_path_records_that_only_a_review_is_awaited(ending):  # noqa: F811
    fake, note, rec = ending(hold=False, listed=HOLD_LIST, files=GUARD_CHANGE)
    policy = rec["publication"]["hold_policy"]
    assert policy["release"] == pr_hold.INDEPENDENT_REVIEW and policy["sources"] == ["protected"]
    assert rec["publication"]["hold"]["event"] == 1 and fake.pull["draft"]
    assert parse_hold(fake.comments[0]["body"])["reason"] == hold_comment.DEFAULT["reason"]
    assert "until an independent review approves its current head" in note


@pytest.mark.parametrize("change", [
    dict(hold=True),
    dict(listed=HOLD_LIST.replace(pr_hold.RELEASE_LINE, "# no such line")),
    dict(listed=f"{pr_hold.RELEASE_LINE}\n"),       # no pattern: the list is unusable
])
def test_any_other_hold_records_no_release(ending, change):  # noqa: F811
    _, note, rec = ending(**{**dict(hold=False, listed=HOLD_LIST, files=GUARD_CHANGE), **change})
    assert "release" not in rec["publication"]["hold_policy"]
    assert "until a person lifts the hold" in note


@pytest.mark.parametrize("words", ["opens with hold", "opens as a draft with hold",
                                   "Open the PR as a draft and add the label `hold`"])
def test_any_words_that_ask_for_a_hold_outlast_the_review(words):
    listed = pr_hold.PathReason("it changes a listed path")
    listed.release = pr_hold.INDEPENDENT_REVIEW
    assert pr_hold.policy(pr_hold.asked("a plain brief"), None, listed)["release"] == "independent-review"
    assert "release" not in pr_hold.policy(pr_hold.asked(words), None, listed)


def test_a_requested_draft_is_not_released_by_a_review():
    because = pr_hold.PathReason("it changes a, listed in b")
    because.release = pr_hold.INDEPENDENT_REVIEW
    assert "release" in pr_hold.policy(False, None, because)
    assert "release" not in pr_hold.policy(False, None, because, draft=True)


@pytest.mark.parametrize("release,reason", [("independent-review", "waits for an independent review"),
                                            ("", "protected path policy requires manual clearance")])
def test_a_later_publication_records_the_same_intent(existing, monkeypatch, release, reason):  # noqa: F811
    because = pr_hold.PathReason("it changes a, listed in b")
    because.release = release
    del existing.rec["hold"]
    existing.info["head"]["ref"] = f"wt/{existing.rec['name']}"
    existing.rec["publication_binding"]["branch"] = existing.info["head"]["ref"]
    monkeypatch.setattr(pr_hold, "branch_reason", lambda *args: because)
    real = existing.git

    def git(*args):
        if args[2] == "ls-remote":
            return CompletedProcess(args, 0, f"{existing.head}\t{args[-1]}\n", "")
        return CompletedProcess(args, 0, "", "") if args[2] == "push" else real(*args)

    receipt = pub.publish(existing.rec, existing.head, gh=existing.gh, git=git)
    assert receipt["hold_policy"].get("release", "") == release
    assert parse_hold(existing.forge.comments[0]["body"])["reason"] == reason


# --- eligible -------------------------------------------------------------------

@pytest.mark.parametrize("after,state", [("queue", "enqueued"), ("auto", "auto-merge")])
def test_an_approve_opens_the_draft_and_arms_it_at_once(tmp_path, approve, after, state):
    f = DraftForge(); f.after = after
    author(tmp_path)
    got, receipt = approve(f)
    assert got == state and f.steps == ["ready", "unhold", "arm"]
    assert f.info["draft"] is False and f.names == ["keep"]
    assert "marked the draft ready and removed the review hold" in receipt
    assert f.calls[0][-2:] == ["--match-head-commit", HEAD] and "--auto" in f.calls[0]


def test_the_attended_report_and_the_mailbox_take_the_same_step(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **k: seen.append((a[1:], k)) or ("enqueued", ""))
    cli._spawn_land_approval(a_for(tmp_path), JOB, HEAD, review_job=JOB)
    cli._spawn_land_approval(a_for(tmp_path), JOB, HEAD)
    assert seen == [(("o/n", 7, HEAD), dict(review_job=JOB, approval=JOB)),
                    (("o/n", 7, HEAD), dict(review_job=None, approval=JOB))]


@pytest.fixture
def land(tmp_path, monkeypatch):
    """One approve through the landing step that every report takes, with the real arm."""
    signed(monkeypatch, APPROVED)
    arm = cli._spawn_auto_merge

    def go(f, **over):
        monkeypatch.setattr(cli, "_gh_json", f.gh)
        monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **k: arm(
            *a, gh=f.gh, run=f.run, quipu=object(), review_reader=lambda *a, **k: [{"mode": "non-author"}], **k))
        return cli._spawn_land_approval(a_for(tmp_path), {**JOB, **over}, HEAD)
    return go


SELF = dict(recruit=dict(review_handoff.RECRUIT))


def test_only_an_approve_that_was_asked_for_opens_the_held_draft(tmp_path, land):
    f = DraftForge()
    author(tmp_path)
    state, receipt = land(f, **SELF)
    assert state == "held" and "a person lifts them" in receipt and untouched(f) and not f.calls
    assert land(f)[0] == "auto-merge" and f.steps == ["ready", "unhold", "arm"]


def test_a_hold_that_returns_after_the_first_look_is_not_released_either(tmp_path, land):
    """The first look saw neither draft nor hold, so the approve went on to the arm."""
    f = DraftForge()
    author(tmp_path)
    shown, reads = f.gh, []

    def gh(path):
        answer = shown(path)
        if path == "repos/o/n/pulls/7" and not reads:
            reads.append(path)
            answer.update(draft=False, labels=[])
        return answer
    f.gh = gh
    with pytest.raises(eph.Refused):
        land(f, **SELF)
    assert reads and untouched(f) and not f.calls


def test_a_second_approve_changes_nothing(tmp_path, approve):
    f = DraftForge(); f.after = "queue"
    author(tmp_path)
    for _ in range(2):
        assert approve(f)[0] == "enqueued"
    assert f.steps == ["ready", "unhold", "arm"]


def test_a_hold_after_a_fix_is_still_released_at_the_new_head(tmp_path, approve):
    """The approve counts for the current head; the hold is older than it."""
    f = DraftForge()
    receipt = author(tmp_path)["publication"]
    author(tmp_path, publication={**receipt, "head": NEW})
    assert approve(f)[0] == "auto-merge"


# --- everything else keeps draft and hold ----------------------------------------

@pytest.mark.parametrize("why,record,forge", [
    ("--hold", dict(hold=True), {}),
    ("not marked", dict(policy={"release": None}), {}),
    ("not marked", dict(policy={"sources": ["manual", "protected"], "release": None}), {}),
    ("not marked", dict(policy={"sources": ["decision"], "release": None}), {}),
    ("no job record proves", dict(policy={"node_id": "PR_other"}), {}),
    ("no job record proves", dict(policy={"base_ref": "release"}), {}),
    ("did not open it as a draft", dict(hold_={"draft": None}), {}),
    ("not proved to be the one", dict(hold_={"event": None}), {}),
    ("not proved to be the one", dict(hold_={"actor": "somebody"}), {}),
    ("not proved to be the one", {}, dict(user={"login": "a-person"})),
    ("exactly the hold label", {}, dict(labels=[{"name": "hold"}, {"name": "do-not-merge"}])),
    ("exactly the hold label", {}, dict(labels=[])),
])
def test_a_draft_that_waits_for_more_stays_held(tmp_path, approve, why, record, forge):
    f = DraftForge()
    f.info.update(forge)
    record = dict(record)
    author(tmp_path, **{"hold" if k == "hold_" else k: v for k, v in record.items() if k != "hold"})
    if record.get("hold") is True:
        eph.write(tmp_path, {**eph.read(tmp_path, AUTHOR), "hold": True})
    with pytest.raises(eph.Refused, match=why):
        approve(f)
    assert f.info["draft"] is True and not f.steps and not f.label_writes


def test_a_draft_without_any_record_is_a_persons(tmp_path, approve):
    f = DraftForge()
    with pytest.raises(eph.Refused, match="no job record proves"):
        approve(f)
    assert untouched(f)


def test_another_jobs_launch_hold_on_the_same_pr_wins(tmp_path, approve):
    f = DraftForge()
    author(tmp_path)
    eph.write(tmp_path, dict(name="eph-task-def456", job="task", state=eph.LIVE, repo="o/n", pr=7,
                             item="it-1", spawned_at=3.0, hold=True))
    with pytest.raises(eph.Refused, match="eph-task-def456 was launched with --hold"):
        approve(f)
    assert untouched(f)


@pytest.mark.parametrize("change", ["relabelled", "removed", "redrafted", "explained", "silent"])
def test_what_a_person_changed_since_is_kept(tmp_path, approve, change):
    f = DraftForge()
    author(tmp_path)
    if change == "relabelled":                      # even with the shared login
        f.events += [dict(f.labelled(50), event="unlabeled"), f.labelled(51)]
    elif change == "removed":
        f.events.append(dict(f.labelled(50), event="unlabeled"))
    elif change == "redrafted":
        f.events.append({"id": 50, "event": "convert_to_draft", "actor": {"login": "operator"}})
    elif change == "explained":
        f.say(hold_words(kind="decision", reason="needs a maintainer decision", until="decision"))
    else:
        f.issue_comments.clear()
    with pytest.raises(eph.Refused, match="st keeps the draft and hold for a person"):
        approve(f)
    assert untouched(f)


def test_a_moved_head_keeps_the_hold(tmp_path, approve):
    f = DraftForge()
    author(tmp_path)
    f.info["head"]["sha"] = f.node["headRefOid"] = NEW
    with pytest.raises(eph.Refused):
        approve(f)
    assert untouched(f)


@pytest.mark.parametrize("verdict,mode", [({"approved": False, "blocking": []}, "non-author"),
                                          ({"approved": False, "blocking": []}, "none"),
                                          ({"approved": True, "blocking": ["r"]}, "non-author")])
def test_an_unproved_or_refused_review_releases_nothing(tmp_path, approve, monkeypatch, verdict, mode):
    signed(monkeypatch, verdict)
    f = DraftForge()
    author(tmp_path)
    with pytest.raises(eph.Refused):
        approve(f, mode=mode)
    assert untouched(f)


def test_a_standing_change_request_keeps_the_hold(tmp_path, approve):
    f = DraftForge()
    author(tmp_path)
    f.reviews.append(dict(id=1, state="CHANGES_REQUESTED", commit_id=HEAD, user={"login": "peer"},
                          submitted_at="2026-12-31T12:00:00Z", body="no"))
    with pytest.raises(eph.Refused, match="requests changes"):
        approve(f)
    assert untouched(f)


@pytest.mark.parametrize("gate,why", [
    ("workflow", "hold and draft kept.*workflow approval"), ("optional-ci", "no required checks"),
    ("auto-merge-off", "auto-merge is disabled"), ("outside", "outside contribution")])
def test_another_gate_keeps_draft_and_hold(tmp_path, approve, gate, why):
    """The release runs after the last gate, never before one that refuses."""
    f = DraftForge()
    author(tmp_path)
    if gate == "workflow":
        f.changed = [{"filename": ".github/workflows/ci.yml", "status": "modified"}]
    elif gate == "optional-ci":
        f.protection = {"required_status_checks": {"contexts": []}}
    elif gate == "auto-merge-off":
        f.settings = {"allow_auto_merge": False}
    else:
        f.info["author_association"] = "NONE"
    with pytest.raises(eph.Refused, match=why):
        approve(f)
    assert untouched(f)


def test_the_ordinary_arm_and_a_dry_run_never_release(tmp_path, approve, monkeypatch):
    f = DraftForge()
    author(tmp_path)
    with pytest.raises(eph.Refused, match="merge hold"):
        approve(f, approval=None)
    release = review_hold.ReviewRelease(tmp_path, JOB, HEAD, gh=f.gh, run=f.run, approved=True,
                                        stands=lambda info: "")
    with pytest.raises(eph.Refused, match="merge hold"):
        pr_auto_merge.arm("o/n", 7, HEAD, gh=f.gh, run=f.run, verdict=APPROVED, dry_run=True,
                          review_release=release)
    assert untouched(f)


# --- a release that stops half way -------------------------------------------------

def later(monkeypatch, seconds=hold_comment.WINDOW + 1):
    """Move the clock behind the window of every removal notice that is on the PR now."""
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + seconds)


def test_a_lost_reply_is_settled_by_the_read_back(tmp_path, approve):
    f = DraftForge("ready-reply-lost")
    author(tmp_path)
    assert approve(f)[0] == "auto-merge" and f.steps == ["ready", "unhold", "arm"]


def test_a_lost_reply_to_the_removal_waits_for_the_end_of_the_window(tmp_path, approve, monkeypatch):
    """The label is gone, and nobody knows whether this or a later removal is still on its way."""
    f = DraftForge("delete-reply-lost")
    author(tmp_path)
    for _ in range(2):
        with pytest.raises(eph.Refused, match="may still arrive until"):
            approve(f)
        assert f.steps == ["ready", "unhold"] and "hold" not in f.names
    later(monkeypatch)
    assert approve(f)[0] == "auto-merge" and f.steps == ["ready", "unhold", "arm"]


@pytest.mark.parametrize("fault", ["ready-refused", "head-moved-after-ready", "relabelled-after-ready"])
def test_a_stop_before_the_label_leaves_the_pr_held(tmp_path, approve, fault):
    f = DraftForge(fault)
    author(tmp_path)
    with pytest.raises(eph.Refused, match="the hold label was not removed"):
        approve(f)
    assert "hold" in f.names and f.steps == ["ready"]


def test_a_repeat_finishes_a_release_that_stopped_at_the_label(tmp_path, approve, monkeypatch):
    f = DraftForge("delete-refused")
    author(tmp_path)
    with pytest.raises(eph.Refused, match="still reads back.*hold label is on the PR again"):
        approve(f)
    assert f.info["draft"] is False and "hold" in f.names and "arm" not in f.steps
    f.fault, f.steps = None, []
    # The first removal got no clear answer, so it can still arrive.
    with pytest.raises(eph.Refused, match="may still arrive until"):
        approve(f)
    assert f.steps == ["unhold"] and "hold" not in f.names
    later(monkeypatch)
    assert approve(f)[0] == "auto-merge" and f.steps == ["unhold", "arm"]


def test_a_head_that_moves_with_the_label_is_held_again(tmp_path, approve, monkeypatch):
    f = DraftForge("head-moved-after-delete")
    author(tmp_path)
    with pytest.raises(eph.Refused, match="head moved.*hold label is on the PR again"):
        approve(f)
    assert "hold" in f.names and "arm" not in f.steps
    # It is a review's own hold now, so the approve of the new head removes it.
    f.fault, f.node["headRefOid"] = None, NEW
    # Not before the window of the first removal is over: in it the new label would look used up.
    (note,), problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, NEW, gh=f.gh, run=f.run)
    assert not problem and "approve again after" in note and "hold" in f.names
    later(monkeypatch)
    note, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, NEW, gh=f.gh, run=f.run)
    assert not problem and "hold" not in f.names, note


def test_a_veto_that_lands_during_the_release_puts_the_hold_back(tmp_path, approve, monkeypatch):
    f = DraftForge()
    author(tmp_path)
    vetoes = iter(["", "a reviewer agent's signed verdict requests changes on this head"])
    monkeypatch.setattr(cli, "_spawn_veto", lambda *a, **k: lambda: next(vetoes))
    with pytest.raises(eph.Refused, match="requests changes.*hold label is on the PR again"):
        approve(f)
    assert f.steps == ["ready", "unhold"] and "hold" in f.names
    assert review_hold.read_record(tmp_path, "o/n", 7)["review"] == JOB["name"]


def test_a_persons_hold_that_lands_after_the_release_stops_the_arm(tmp_path, approve, monkeypatch):
    """The label check waits for the release, and then it must still say no."""
    f = DraftForge()
    author(tmp_path)

    def veto():
        if "unhold" in f.steps:
            f.info["labels"].append({"name": "hold"})
        return ""

    monkeypatch.setattr(cli, "_spawn_veto", lambda *a, **k: veto)
    with pytest.raises(eph.Refused, match="it is on the pull request"):
        approve(f)
    assert f.steps == ["ready", "unhold"] and "hold" in f.names
    assert review_hold.read_record(tmp_path, "o/n", 7) is None


def test_a_refused_arm_after_the_release_says_what_is_left(tmp_path, approve):
    f = DraftForge(); f.after = "refused"
    author(tmp_path)
    with pytest.raises(eph.Refused, match="forge refused auto-merge.*a lead arms this head"):
        approve(f)
    assert f.info["draft"] is False and "hold" not in f.names


# --- a comment that was posted late, and the other forge ---------------------------

def queued(root, **change):
    rec = {**dict(name=JOB["name"], job="review", state=eph.DONE, forge="forgejo", repo="o/n", pr=7,
                  head=HEAD, item="it-1", spawned_at=1.0, result={"verdict": "approve"},
                  review_comment={"state": "posted", "verdict": "approve", "head": HEAD, "at": 2.0},
                  landing={"state": "unproved", "head": HEAD,
                           "error": cli.REVIEW_COMMENT_LANDING_HELD}), **change}
    eph.write(root, rec)
    eph.bind_review_target(root, dict(name=rec["name"], forge="forgejo", repo="o/n", pr=7, head=HEAD))
    return rec


@pytest.fixture
def sweep(tmp_path, monkeypatch):
    notes, landed = [], []
    monkeypatch.setattr(cli, "_spawn_item_comment", lambda a, actor=None: lambda item, body: notes.append(body))
    monkeypatch.setattr(cli, "_spawn_auto_merge", lambda *a, **k: pytest.fail("armed on the other forge"))

    def land(*a, reviews, required, checkout, records):
        # The first question of the real one, which test_required_review runs whole.
        forge_lifecycle.refuse_rejected(*a, reviews)
        landed.append(a)
        return "merged", "landed at the pinned head"
    monkeypatch.setattr(forge_lifecycle, "land", land)
    cfg = SimpleNamespace(ephemeral=SimpleNamespace(forge_review_token_ref="file:/none"), env={})
    return SimpleNamespace(notes=notes, landed=landed, run=lambda: cli._spawn_post_queued_review_comments(
        SimpleNamespace(root=tmp_path), cfg))


def test_an_approve_posted_late_lands_once(tmp_path, sweep):
    queued(tmp_path)
    for _ in range(2):
        assert sweep.run() == []
    assert sweep.landed == [("o/n", 7, HEAD)] and sweep.notes == ["landed at the pinned head"]
    assert eph.read(tmp_path, JOB["name"])["landing"]["state"] == "merged"


def test_a_refused_late_landing_is_reported_and_not_repeated(tmp_path, sweep, monkeypatch):
    queued(tmp_path)
    calls = []

    def refuse(*a, **kw):
        calls.append(a)
        raise eph.Refused("forge combined status is not complete green")
    monkeypatch.setattr(forge_lifecycle, "land", refuse)
    (problem,) = sweep.run()
    assert "not complete green" in problem and "not complete green" in sweep.notes[0]
    assert sweep.run() == [] and len(calls) == 1


@pytest.mark.parametrize("change", [
    dict(result=None), dict(result={"verdict": "blocked"}), dict(pr=8),
    dict(landing={"state": "unproved", "head": HEAD, "error": cli.REVIEW_LANDING_CLAIMED}),
    dict(landing={"state": "unproved", "head": NEW, "error": cli.REVIEW_COMMENT_LANDING_HELD}),
    dict(review_comment={"state": "posted", "verdict": "request-changes", "head": HEAD, "at": 2.0}),
    dict(review_comment={"state": "unknown", "verdict": "approve", "head": HEAD, "at": 2.0}),
])
def test_a_late_comment_lands_nothing_else(tmp_path, sweep, change):
    queued(tmp_path, **change)
    sweep.run()
    # The step reads the record again under the lock, without the sweep's filter.
    assert cli._spawn_land_queued_approval(a_for(tmp_path), JOB["name"], []) == ""
    assert not sweep.landed


@pytest.fixture
def recorded(tmp_path):
    """Write one finished review of this pull request to the tracker of the sweep."""
    tracker = files.FilesTracker(tmp_path / "items")
    item = tracker.create("the work item").id
    return lambda verdict, name, **over: record(
        tracker, review(verdict, name, **{**dict(head=HEAD, repo="o/n", item=item), **over}))


@pytest.mark.parametrize("verdict", ["request-changes", "blocked"])
def test_a_later_recorded_rejection_stops_a_late_landing(tmp_path, sweep, recorded, verdict):
    """The approve waited for its comment. A second review rejected the head
    meanwhile, and only the tracker has that: the forge shows no veto."""
    queued(tmp_path)
    recorded("approve", JOB["name"])
    evidence = recorded(verdict, "eph-review-ccc333")
    (problem,) = sweep.run()
    assert not sweep.landed and verdict.upper() in problem and f"evidence {evidence}" in sweep.notes[0]
    assert sweep.run() == [] and not sweep.landed


def test_an_approve_after_the_rejection_still_lands_late(tmp_path, sweep, recorded):
    queued(tmp_path)
    recorded("request-changes", "eph-review-ccc333")
    recorded("request-changes", "eph-review-ddd444", head=NEW)
    recorded("approve", JOB["name"])
    assert sweep.run() == [] and sweep.landed == [("o/n", 7, HEAD)]


def test_a_running_second_review_stops_a_late_landing(tmp_path, sweep, recorded):
    queued(tmp_path)
    recorded("approve", JOB["name"])
    eph.write(tmp_path, live("eph-review-ccc333", head=HEAD) | dict(repo="o/n"))
    (problem,) = sweep.run()
    assert "review of this head not finished: eph-review-ccc333" in problem and not sweep.landed


def test_unread_reviews_stop_a_late_landing(tmp_path, sweep, monkeypatch):
    queued(tmp_path)
    monkeypatch.setattr(files, "review_results", lambda *a: (_ for _ in ()).throw(OSError("store")))
    (problem,) = sweep.run()
    assert "UNKNOWN" in problem and "OSError: store" in problem and not sweep.landed


@pytest.mark.parametrize("held", [dict(draft=True), dict(labels=[{"name": "hold"}])])
def test_the_other_forge_never_releases_and_says_who_does(monkeypatch, tmp_path, held):
    monkeypatch.setenv("HOME", str(tmp_path))
    info = {**dict(number=7, state="open", merged=False, draft=False, labels=[],
                   head={"sha": HEAD, "repo": {"full_name": "o/n"}},
                   base={"repo": {"full_name": "o/n"}}), **held}
    with pytest.raises(eph.Refused, match="a person marks it ready and lifts the hold"):
        forge_lifecycle.land("o/n", 7, HEAD, request=lambda path: info, checkout=None, records=tmp_path,
                             reviews=lambda *a: pytest.fail("asked"), required=lambda *a: pytest.fail("asked"),
                             run=lambda *a, **k: pytest.fail("ran the helper"))
