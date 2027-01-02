"""A review's REQUEST CHANGES puts a hold on the PR that the next arm respects.

Replayed failure: a refused head was disarmed once, then the scheduled
auto-merge pass armed it again because the PR carried no hold, and a person
switched auto-merge off by hand. Each test below shows one refusal or one
preserved hold, with a control where the same fixture would otherwise act.
"""
from subprocess import CompletedProcess

import pytest

from test_pr_auto_merge import HEAD
from test_review_changes_binding import JOB, ReviewForge, a_for

from shantytown import cli, ephemeral as eph, pr_auto_merge, review_hold

NEW = "d" * 40


def refuse(f, root, head=HEAD, run=None):
    return cli._spawn_request_changes(JOB, head, "1. a bug", gh=f.gh, run=run or f.run, root=root)


def labels(f):
    return [x["name"] for x in f.info["labels"]]


def test_refused_head_is_held_and_not_armed(tmp_path):
    f = ReviewForge()
    notes, problem = refuse(f, tmp_path)
    assert problem == ""
    assert labels(f) == ["hold"]
    assert f.node["autoMergeRequest"] is None and len(f.disarms) == 1
    assert any("st set the hold label" in n and "(read back)" in n for n in notes)
    record = review_hold.read_record(tmp_path, "o/n", 7)
    assert record["review"] == JOB["name"] and record["head"] == HEAD
    assert record["event"] == f.events[-1]["id"] and record["at"].endswith("Z")


def test_a_cron_arm_after_the_refusal_is_refused_by_the_hold(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    # The scheduled pass's own arm path: approval present, CI not the question.
    with pytest.raises(eph.Refused, match="merge hold"):
        pr_auto_merge.arm("o/n", 7, HEAD, gh=f.gh, run=f.run, verdict={"approved": True})
    assert not any("--auto" in argv for argv in f.calls)
    assert f.node["autoMergeRequest"] is None


def test_without_the_hold_the_same_arm_would_have_armed(tmp_path):
    # Control: the refusal above comes from the label, not from the fixture.
    f = ReviewForge()
    f.node["autoMergeRequest"] = None
    state, _ = pr_auto_merge.arm("o/n", 7, HEAD, gh=f.gh, run=f.run, verdict={"approved": True})
    assert state == "auto-merge"


def test_refused_old_head_with_a_newer_head_pushed_sets_nothing(tmp_path):
    f = ReviewForge()
    f.info["head"]["sha"] = NEW
    f.node["headRefOid"] = NEW
    notes, problem = refuse(f, tmp_path, head=HEAD)
    assert labels(f) == [] and f.label_writes == []
    assert review_hold.read_record(tmp_path, "o/n", 7) is None
    assert any("hold not set" in n and "no longer the head" in n for n in notes)
    assert "hold UNKNOWN" not in problem


@pytest.mark.parametrize("fault", ["unreadable", "refused-write", "no-read-back"])
def test_unproved_labels_say_unknown_and_never_held(tmp_path, fault):
    f = ReviewForge()
    real = f.run
    if fault == "unreadable":
        f.info["labels"] = None

    def run(argv, **kw):
        if "repos/o/n/issues/7/labels" in argv:
            if fault == "refused-write":
                return CompletedProcess(argv, 1, "", "HTTP 403: Resource not accessible")
            if fault == "no-read-back":
                return CompletedProcess(argv, 0, "[]", "")
        return real(argv, **kw)

    notes, problem = refuse(f, tmp_path, run=run)
    assert problem.startswith("hold UNKNOWN on o/n#7")
    assert "NOT proved held" in problem
    assert not any("st set the hold" in n for n in notes)
    assert review_hold.read_record(tmp_path, "o/n", 7) is None
    # The disarm still runs: an unproved hold never skips withdrawing the arm.
    assert len(f.disarms) == 1


def test_no_ledger_root_says_unknown_not_held():
    f = ReviewForge()
    notes, problem = cli._spawn_request_changes(JOB, HEAD, "1. a bug", gh=f.gh, run=f.run)
    assert problem.startswith("hold UNKNOWN") and labels(f) == []


def test_approve_at_the_current_head_removes_only_sts_own_hold(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert problem == "" and labels(f) == []
    assert any("removed the hold label st set" in n for n in notes)
    assert review_hold.read_record(tmp_path, "o/n", 7) is None


def test_approve_at_a_newer_head_removes_sts_hold(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    f.info["head"]["sha"] = f.node["headRefOid"] = NEW
    _notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, NEW, gh=f.gh, run=f.run)
    assert problem == "" and labels(f) == []


def test_approve_at_an_older_head_keeps_the_hold(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    f.info["head"]["sha"] = NEW
    notes, _ = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert labels(f) == ["hold"] and any("hold kept" in n for n in notes)


def test_a_persons_hold_stays_after_approve(tmp_path):
    f = ReviewForge()
    f.info["labels"] = [{"name": "hold"}]  # a person held it before the review
    notes, problem = refuse(f, tmp_path)
    assert problem == "" and f.label_writes == []
    assert any("did not set" in n for n in notes)
    assert review_hold.read_record(tmp_path, "o/n", 7) is None
    notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert (notes, problem) == ([], "") and labels(f) == ["hold"]


def test_a_hold_set_again_by_someone_else_stays_after_approve(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    # A person removed st's label and set their own: a newer labelling event.
    f.events.append({"id": 5000, "event": "labeled", "label": {"name": "hold"}})
    notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert problem == "" and labels(f) == ["hold"]
    assert any("not st's to remove" in n for n in notes)
    assert not any(kind == "remove" for kind, _ in f.label_writes)


def test_unreadable_labels_at_approve_keep_the_hold_and_say_unknown(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    f.info["labels"] = None
    _notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert problem.startswith("hold release UNKNOWN") and "the hold stays" in problem
    assert review_hold.read_record(tmp_path, "o/n", 7) is not None


def test_a_second_refusal_under_sts_own_hold_says_the_record_is_kept(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    first = review_hold.read_record(tmp_path, "o/n", 7)
    notes, problem = refuse(f, tmp_path)
    assert problem == "" and len(f.label_writes) == 1
    assert not any("did not set" in n for n in notes)
    assert any("already held" in n and f"record of the hold set earlier by review {JOB['name']}" in n
               for n in notes)
    assert review_hold.read_record(tmp_path, "o/n", 7) == first
    # The kept record still lets the approve remove st's own hold.
    _notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert problem == "" and labels(f) == []


def test_a_hold_labelled_by_another_login_is_never_released(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    assert review_hold.read_record(tmp_path, "o/n", 7)["actor"] == "operator"
    # Same event id st recorded, but the forge says another account made it.
    f.events[-1]["actor"] = {"login": "someone-else"}
    notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert problem == "" and labels(f) == ["hold"]
    assert any("not st's to remove" in n for n in notes)
    assert not any(kind == "remove" for kind, _ in f.label_writes)


def test_a_labelling_by_another_login_records_no_claim(tmp_path):
    f = ReviewForge()
    f.login = "someone-else"  # the label event's actor differs from st's own login
    real = f.gh
    f.gh = lambda path: {"login": "operator"} if path == "user" else real(path)
    notes, _ = refuse(f, tmp_path)
    assert review_hold.read_record(tmp_path, "o/n", 7)["event"] is None
    assert any("st will not remove this hold itself" in n for n in notes)
    notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert problem == "" and labels(f) == ["hold"]


def test_an_unreadable_own_login_at_approve_keeps_the_hold(tmp_path):
    f = ReviewForge()
    refuse(f, tmp_path)
    real = f.gh
    f.gh = lambda path: {} if path == "user" else real(path)
    _notes, problem = cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert problem.startswith("hold release UNKNOWN") and labels(f) == ["hold"]
    assert review_hold.read_record(tmp_path, "o/n", 7) is not None


@pytest.mark.parametrize("change", [{"draft": True}, {"draft": None},
                                    {"labels": [{"name": "hold"}, {"name": "do-not-merge"}]}])
def test_approval_does_not_release_an_ambiguous_hold(tmp_path, change):
    f = ReviewForge()
    refuse(f, tmp_path)
    f.info.update(change)
    for _ in range(2):
        cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=f.gh, run=f.run)
    assert "hold" in labels(f)
    assert not any(kind == "remove" for kind, _ in f.label_writes)


@pytest.mark.parametrize("change", ["removal", "missing-id", "duplicate-id", "same-login", "actor-changed"])
def test_incomplete_or_replaced_label_history_never_releases(tmp_path, change):
    forge = ReviewForge()
    refuse(forge, tmp_path)
    original = forge.events[-1]
    if change == "actor-changed":
        forge.login = "replacement"
        original["actor"]["login"] = forge.login
    else:
        event = dict(original, id=original["id"] + 1)
        if change == "removal":
            event["event"] = "unlabeled"
        elif change == "missing-id":
            del event["id"]
        elif change == "duplicate-id":
            event["id"] = original["id"]
        forge.events.append(event)
    cli._spawn_release_own_hold(a_for(tmp_path), JOB, HEAD, gh=forge.gh, run=forge.run)
    assert labels(forge) == ["hold"]
    assert not any(kind == "remove" for kind, _ in forge.label_writes)
