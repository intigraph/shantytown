"""A task job claims its work item at the start and settles it at the end.

Every rule that keeps an item open is shown saying no, because the failure this
feature must never have is closing work that is not done."""
from __future__ import annotations

import json
import subprocess
import types

import pytest

from shantytown import cli, config, job_mailbox
from shantytown import ephemeral as eph
from shantytown import ephemeral_archive as archive
from shantytown import job_item_status as jis
from shantytown.actor_identity import IdentityError
from shantytown.br import UpdateConflict
from shantytown.files import FilesTracker
from shantytown.sd import SdTracker
from shantytown.tmux import NullPanes

NOW = 1_800_000_000.0
NAME = "eph-task-0000aa"
PR = "https://github.com/o/n/pull/7"


@pytest.fixture
def board(tmp_path):
    return FilesTracker(tmp_path / "items")


def put(board, item="it-1", **fields):
    board.update(item, **{"title": "work", "status": "open", **fields})


def row(board, item="it-1"):
    return json.loads(board._path(item).read_text())


def last(board, item="it-1"):
    return row(board, item)["comments"][-1]["text"]


def launch(root, *, job="task", name=NAME, item="it-1", **fields):
    needs_pr = job != "task"
    req = eph.Request(job=job, item=item, repo="o/n", pr=7 if needs_pr else None,
                      head="a" * 40 if job == "merge" else None)
    rec = eph.plan(req, root=root, policy=config.Ephemeral(max_agents=10), actor="boss",
                   administrator="boss", host=None, now=NOW,
                   role_of=lambda n: "administrator", name=name)
    rec.update(fields)
    eph.write(root, rec)
    eph.mark_live(root, name)
    return rec


def end(root, verdict="done", cause="report", said=None, name=NAME, **fields):
    rec = eph.read(root, name)
    rec.update(fields, **({"item_statement": said} if said else {}))
    eph.write(root, rec)
    return eph.record_result(root, name, verdict, "before -> after", cause, NOW + 60)


def attempt(root, board, name=NAME):
    return jis.attempt(root, name, lambda: board)


def run(root, board, *args, **kw):
    """Launch, claim, end and settle one job; the item must be claimed between."""
    launch(root)
    assert attempt(root, board) == ""
    assert (row(board)["status"], row(board)["assignee"]) == ("in_progress", NAME)
    end(root, *args, **kw)
    assert attempt(root, board) == ""
    assert row(board).get("assignee") != NAME
    return row(board)


COMPLETES, WAITS = {"outcome": "completes"}, {"outcome": "waits-for-merge"}
PUBLISHED = {"pr": 7, "end_publication": {"state": "published", "pr": 7, "head": "b" * 40}}
CHECKPOINT = {"repo": "o/n", "branch": f"wt/{NAME}", "head": "b" * 40}
BRANCH = {"state": "pushed", "branch": f"wt/{NAME}", "head": "b" * 40, "branch_only": True}
NOT_MERGED = f"Not merged: branch wt/{NAME}, head {'b' * 40}, needs a pull request."


# --- (a) the claim ------------------------------------------------------------

@pytest.mark.parametrize("verdict, cause", [
    ("done", "report"), ("blocked", "report"), ("failed", "report"),
    ("stopped", "stopped by boss"), ("failed", "timeout"), ("failed", "died"),
])
def test_every_ending_releases_the_claim_to_the_previous_owner(tmp_path, board, verdict, cause):
    put(board, assignee="lea")
    after = run(tmp_path, board, verdict, cause)
    assert (after["status"], after["assignee"]) == ("open", "lea")


def test_a_dead_jobs_stale_claim_is_not_given_back(tmp_path, board):
    put(board, status="in_progress", assignee="eph-task-0000bb")
    after = run(tmp_path, board)
    assert (after["status"], after["assignee"]) == ("open", "")


def test_a_claim_over_an_unsettled_ending_still_knows_the_owner(tmp_path, board):
    put(board, assignee="lea")
    launch(tmp_path)
    attempt(tmp_path, board)
    end(tmp_path, said={"outcome": "completes"})            # its final write is still open
    other = "eph-task-0000bb"
    launch(tmp_path, name=other)
    attempt(tmp_path, board, other)
    assert attempt(tmp_path, board) == ""                   # late: the item is not its own now
    assert (row(board)["status"], row(board)["assignee"]) == ("in_progress", other)
    end(tmp_path, "blocked", name=other)
    attempt(tmp_path, board, other)
    assert (row(board)["status"], row(board)["assignee"]) == ("open", "lea")


@pytest.mark.parametrize("status", ["blocked", "deferred", "closed"])
def test_a_held_or_closed_item_is_not_claimed(tmp_path, board, status):
    put(board, status=status)
    launch(tmp_path)
    assert attempt(tmp_path, board) == ""
    assert row(board)["status"] == status and "assignee" not in row(board)


def test_a_hold_set_during_the_job_survives_its_ending(tmp_path, board):
    put(board)
    launch(tmp_path)
    attempt(tmp_path, board)
    board.update("it-1", status="blocked")
    end(tmp_path, "blocked")
    attempt(tmp_path, board)
    assert (row(board)["status"], row(board)["assignee"]) == ("blocked", "")


def unchanged(root, board, *args, **kw):
    """End and settle a job that does not have the item: a comment, and nothing else."""
    was = row(board)
    end(root, *args, **kw)
    assert attempt(root, board) == ""
    now = row(board)
    assert len(now["comments"]) == len(was.get("comments", [])) + 1
    assert last(board).endswith(jis.marker(eph.read(root, NAME)))
    for key in ("comments", "revision"):
        was.pop(key, None), now.pop(key)
    assert now == was                  # status, owner and external reference
    return last(board)


OUTCOMES = pytest.mark.parametrize("verdict, said, fields, first", [
    ("done", {"outcome": "completes"}, {}, "The job states that every done-line is met."),
    ("done", {"outcome": "waits-for-merge"}, {"pr": 7}, "The work of the job waits in " + PR),
    ("done", {"outcome": "part", "missing": "docs"}, {}, "Not finished: docs"),
    ("done", None, {}, "Not finished: the job did not state"),
    ("blocked", None, {}, "Not finished: the job reported blocked"),
])


@OUTCOMES
@pytest.mark.parametrize("owner", ["lea", "eph-task-0000cc", ""])
def test_an_item_taken_over_during_the_job_gets_only_a_comment(tmp_path, board, owner,
                                                               verdict, said, fields, first):
    put(board, assignee="max")
    launch(tmp_path)
    attempt(tmp_path, board)
    board.update("it-1", assignee=owner)
    text = unchanged(tmp_path, board, verdict, said=said, **fields)
    assert text.startswith(first)
    assert f"Item not changed: {owner or 'it does not carry the claim'}" in text


def test_the_previous_owner_who_takes_the_item_back_keeps_it(tmp_path, board):
    put(board, assignee="lea")
    launch(tmp_path)
    attempt(tmp_path, board)
    board.update("it-1", assignee="lea")
    unchanged(tmp_path, board, said={"outcome": "completes"})
    assert (row(board)["status"], row(board)["assignee"]) == ("in_progress", "lea")


@OUTCOMES
@pytest.mark.parametrize("now", [{}, {"status": "in_progress", "assignee": "lea"}])
def test_a_claim_that_never_landed_is_not_the_jobs_claim(tmp_path, board, monkeypatch, now,
                                                         verdict, said, fields, first):
    put(board)
    launch(tmp_path)
    with monkeypatch.context() as down:
        down.setattr(FilesTracker, "update", lambda *a, **k: 1 / 0)
        assert "NOT written (claim)" in attempt(tmp_path, board)
    if now:
        board.update("it-1", **now)
    assert unchanged(tmp_path, board, verdict, said=said, **fields).startswith(first)


def test_a_claim_that_landed_without_an_answer_is_the_jobs_claim(tmp_path, board, monkeypatch):
    put(board, assignee="lea")
    launch(tmp_path)
    real = FilesTracker.update

    def update(self, item_id, **fields):
        real(self, item_id, **fields)
        raise RuntimeError("no answer")

    with monkeypatch.context() as lost:
        lost.setattr(FilesTracker, "update", update)
        assert "no answer" in attempt(tmp_path, board)
    end(tmp_path, said={"outcome": "completes"})
    assert attempt(tmp_path, board) == ""
    assert (row(board)["status"], row(board)["assignee"]) == ("closed", "lea")


def test_an_unreadable_item_is_unknown_and_not_changed(tmp_path, board, monkeypatch):
    put(board)
    launch(tmp_path)
    attempt(tmp_path, board)
    before = row(board)
    end(tmp_path, said={"outcome": "completes"})
    with monkeypatch.context() as down:
        down.setattr(jis, "read_row", lambda *a: 1 / 0)
        assert "item UNKNOWN, nothing changed (ZeroDivisionError" in attempt(tmp_path, board)
    assert row(board) == before
    assert attempt(tmp_path, board) == "" and row(board)["status"] == "closed"


@pytest.mark.parametrize("said, fields", [(None, {}), ({"outcome": "completes"}, {}),
                                          ({"outcome": "waits-for-merge"}, {"pr": 7})])
def test_an_item_a_person_works_on_is_not_claimed(tmp_path, board, said, fields):
    put(board, status="in_progress", assignee="lea")
    before = row(board)
    launch(tmp_path)
    assert attempt(tmp_path, board) == "" and row(board) == before
    assert "lea has it" in unchanged(tmp_path, board, said=said, **fields)


@pytest.mark.parametrize("status", ["in_review", "awaiting_acceptance"])
def test_an_item_in_review_keeps_its_status(tmp_path, board, status):
    put(board, status=status, assignee="lea", external_ref=PR)
    launch(tmp_path)
    assert attempt(tmp_path, board) == ""
    assert (row(board)["status"], row(board)["assignee"]) == (status, NAME)
    end(tmp_path, "blocked")
    assert attempt(tmp_path, board) == ""
    assert (row(board)["status"], row(board)["assignee"]) == (status, "lea")


@pytest.mark.parametrize("before", [("open", "lea"), ("hooked", "lea"), ("in_progress", "")])
def test_a_claim_is_given_back_with_owner_and_status(tmp_path, board, before):
    put(board, status=before[0], assignee=before[1])
    after = run(tmp_path, board, "failed", "died")
    assert (after["status"], after["assignee"]) == before


def test_the_first_of_two_jobs_hands_its_claim_to_the_second(tmp_path, board):
    put(board, assignee="lea")
    launch(tmp_path)
    attempt(tmp_path, board)
    other = "eph-task-0000bb"
    launch(tmp_path, name=other)
    attempt(tmp_path, board, other)
    assert row(board)["assignee"] == NAME
    end(tmp_path, said=COMPLETES)
    attempt(tmp_path, board)
    assert (row(board)["status"], row(board)["assignee"]) == ("in_progress", other)
    assert last(board).startswith("Not closed: another task job")
    end(tmp_path, name=other, said=COMPLETES)
    attempt(tmp_path, board, other)
    assert (row(board)["status"], row(board)["assignee"]) == ("closed", "lea")


def test_a_second_job_without_a_landed_claim_claims_after_the_first(tmp_path, board):
    put(board, assignee="lea")
    launch(tmp_path)
    attempt(tmp_path, board)
    other = "eph-task-0000bb"
    launch(tmp_path, name=other)                  # its claim is still pending
    end(tmp_path, said=COMPLETES)
    attempt(tmp_path, board)
    assert (row(board)["status"], row(board)["assignee"]) == ("open", "lea")
    assert jis.retry(tmp_path, lambda: board, now=NOW + 70) == []
    assert (row(board)["status"], row(board)["assignee"]) == ("in_progress", other)
    end(tmp_path, "blocked", name=other)
    attempt(tmp_path, board, other)
    assert (row(board)["status"], row(board)["assignee"]) == ("open", "lea")


def test_a_second_job_that_ends_first_changes_nothing(tmp_path, board):
    put(board)
    other = "eph-task-0000bb"
    launch(tmp_path, name=other)
    attempt(tmp_path, board, other)
    launch(tmp_path)
    attempt(tmp_path, board)
    assert f"{other} has it" in unchanged(tmp_path, board, said=COMPLETES)


# --- (b) the statement --------------------------------------------------------

def test_completes_closes_with_the_evidence(tmp_path, board):
    put(board)
    after = run(tmp_path, board, said=COMPLETES, report_evidence={"state": "posted", "item": "it-9"})
    assert after["status"] == "closed" and after["close_reason"].startswith("Completed:")
    assert "Evidence: it-9" in last(board)


def test_waits_for_merge_goes_to_review_with_the_pull_request(tmp_path, board):
    put(board)
    after = run(tmp_path, board, said=WAITS, **PUBLISHED)
    assert (after["status"], after["external_ref"]) == ("in_review", PR)
    assert last(board).splitlines()[0] == f"Waiting for merge: {PR}"


def test_another_producers_external_reference_is_kept(tmp_path, board):
    put(board, external_ref="nightly:2027-01-15")
    after = run(tmp_path, board, said=WAITS, **PUBLISHED)
    assert (after["status"], after["external_ref"]) == ("in_review", "nightly:2027-01-15")
    assert PR in last(board)


def test_part_reopens_and_the_first_line_names_what_is_missing(tmp_path, board):
    put(board)
    said = {"outcome": "part", "missing": "the Mac half is not tested"}
    after = run(tmp_path, board, said=said, **PUBLISHED)
    assert after["status"] == "open"
    assert last(board).splitlines()[:2] == [
        "Not finished: the Mac half is not tested", f"Pull request: {PR}"]


def test_no_statement_is_part_even_when_the_job_reports_done(tmp_path, board):
    put(board)
    assert run(tmp_path, board)["status"] == "open"
    assert last(board).startswith("Not finished: the job did not state")


@pytest.mark.parametrize("said, fields, verdict, status, first", [
    # The job's words lose against its own ledger.
    (COMPLETES, PUBLISHED, "done", "in_review", "Waiting for merge"),
    (COMPLETES, PUBLISHED, "merged", "closed", "Completed"),
    (COMPLETES, {}, "blocked", "open", "Not finished: the job reported blocked"),
    (WAITS, {}, "done", "open", "Not finished: the job waits for a merge, but no pull request"),
    (WAITS, {"end_publication": BRANCH}, "done", "open", NOT_MERGED),
    (COMPLETES, {"end_publication": BRANCH}, "merged", "open", NOT_MERGED),
    # The newest push counts, also when the ending itself found nothing more to push.
    (COMPLETES, {"end_publication": {"state": "no-work", "head": "a" * 40}, "branch_checkpoint": CHECKPOINT},
     "done", "open", NOT_MERGED),
    (COMPLETES, {"branch_checkpoint": CHECKPOINT}, "done", "open", NOT_MERGED),
    (COMPLETES, {"end_publication": {"state": "unpublished", "reason": "Refused: remote SHA unverified"},
                 "branch_checkpoint": CHECKPOINT}, "done", "open",
     "Not finished: the job's last commits were not published: Refused: remote SHA unverified"),
    (COMPLETES, {"end_publication": {"state": "some-later-state"}}, "done", "open",
     "Not finished: the job's last commits were not published"),
    (COMPLETES, {"publication_receipt_error": "origin unreadable"}, "done", "open",
     "Not finished: what the job published is UNKNOWN, its receipt could not be verified: origin unreadable"),
    (WAITS, {"pr": 7, "end_publication": {"state": "local", "pr": 7}}, "done", "open",
     "Not finished: the job's last commits were not published"),
])
def test_a_statement_the_ledger_contradicts_is_not_believed(tmp_path, board, said, fields,
                                                            verdict, status, first):
    put(board)
    assert run(tmp_path, board, verdict, said=said, **fields)["status"] == status
    assert last(board).startswith(first)


def test_a_statement_needs_what_is_missing_and_a_known_word():
    assert jis.statement(None) is None
    assert jis.statement("part", " a\n b ") == {"outcome": "part", "missing": "a b"}
    for bad in (("part", None), ("part", "  "), ("completes", "x"), (None, "x"), ("done", None),
                ("part", "x" * 301)):
        with pytest.raises(eph.Refused):
            jis.statement(*bad)


# --- the label of unfinished work ---------------------------------------------

LABEL = "work-left"
PARTLY = {"outcome": "part", "missing": "the second host"}
OTHER = "eph-task-0000bb"


@pytest.fixture
def labelled(tmp_path, board):
    (tmp_path / "shantytown.toml").write_text(f'[ephemeral]\npart_label = "{LABEL}"\n')
    put(board, labels=["lane:x"])
    return board


def job(root, board, name=NAME, verdict="done", cause="report", **kw):
    """One whole job on the item; returns the item's labels after it."""
    launch(root, name=name)
    assert attempt(root, board, name) == ""
    end(root, verdict, cause, name=name, **kw)
    assert attempt(root, board, name) == ""
    return row(board).get("labels")


def test_part_adds_the_label_in_the_one_settling_write(tmp_path, labelled, monkeypatch):
    launch(tmp_path)
    attempt(tmp_path, labelled)
    end(tmp_path, said=PARTLY)
    writes, real = [], FilesTracker.update
    monkeypatch.setattr(FilesTracker, "update", lambda self, i, **f: writes.append(f) or real(self, i, **f))
    assert attempt(tmp_path, labelled) == ""
    write, = writes
    assert write["add_labels"] == [LABEL] and write["status"] == "open" and write["transition_comment"]
    assert row(labelled)["labels"] == ["lane:x", LABEL]
    assert last(labelled).splitlines()[0] == "Not finished: the second host"


@pytest.mark.parametrize("said, extra, status", [
    (WAITS, PUBLISHED, "in_review"),
    (COMPLETES, {}, "closed"),
])
def test_a_later_job_that_finishes_takes_the_label_off(tmp_path, labelled, said, extra, status):
    assert job(tmp_path, labelled, said=PARTLY) == ["lane:x", LABEL]
    assert job(tmp_path, labelled, OTHER, said=said, **extra) == ["lane:x"]
    assert row(labelled)["status"] == status


@pytest.mark.parametrize("said, extra", [(WAITS, PUBLISHED), (COMPLETES, {})])
def test_finished_job_removes_only_the_reserved_label_without_history(tmp_path, labelled, said, extra, monkeypatch):
    labelled.update("it-1", labels=["manual-review", LABEL])
    launch(tmp_path)
    assert attempt(tmp_path, labelled) == ""
    end(tmp_path, said=said, **extra)
    reads, real = [], jis.read_row
    monkeypatch.setattr(jis, "read_row", lambda *a: reads.append(a) or real(*a))
    assert attempt(tmp_path, labelled) == ""
    assert len(reads) == 2  # The usual revision read and write verification.
    assert row(labelled)["labels"] == ["manual-review"]


@pytest.mark.parametrize("said", [COMPLETES, WAITS])
@pytest.mark.parametrize("guard", [None, "child", "hold"])
def test_a_pushed_branch_keeps_the_label(tmp_path, labelled, said, guard):
    labels = job(tmp_path, labelled, said=PARTLY)
    assert labels == ["lane:x", LABEL]
    if guard == "child":
        put(labelled, "it-2", parent="it-1")
    elif guard == "hold":
        labels = [*labels, "hold"]
        labelled.update("it-1", labels=labels)
    assert job(tmp_path, labelled, OTHER, said=said, end_publication=BRANCH) == labels
    assert row(labelled)["status"] == "open"
    assert last(labelled).startswith(NOT_MERGED)
    assert "its merge closes" not in last(labelled)


def test_unreadable_config_does_not_prevent_settlement(tmp_path, board):
    put(board)
    (tmp_path / "shantytown.toml").mkdir()
    assert not job(tmp_path, board, said=PARTLY)
    assert row(board)["status"] == "open"
    assert last(board).startswith("Not finished: the second host")


def test_two_unfinished_jobs_keep_one_label_that_st_can_still_take_off(tmp_path, labelled):
    job(tmp_path, labelled, said=PARTLY)
    assert job(tmp_path, labelled, OTHER, said=PARTLY) == ["lane:x", LABEL]
    assert job(tmp_path, labelled, "eph-task-0000cc", said=COMPLETES) == ["lane:x"]


@pytest.mark.parametrize("verdict, cause, said", [
    ("done", "report", None), ("blocked", "report", None), ("failed", "died", None),
    # Not the job's word that something is missing, only a ledger that does not agree.
    ("blocked", "report", COMPLETES), ("done", "report", WAITS),
])
def test_an_ending_without_the_word_part_changes_no_label(tmp_path, labelled, verdict, cause, said):
    assert job(tmp_path, labelled, verdict=verdict, cause=cause, said=said) == ["lane:x"]
    job(tmp_path, labelled, OTHER, said=PARTLY)
    assert job(tmp_path, labelled, "eph-task-0000cc", verdict, cause, said=said) == ["lane:x", LABEL]


def test_a_completes_that_may_not_close_keeps_the_label(tmp_path, labelled):
    job(tmp_path, labelled, said=PARTLY)
    put(labelled, "it-2", parent="it-1")
    assert job(tmp_path, labelled, OTHER, said=COMPLETES) == ["lane:x", LABEL]
    assert "1 open child item" in last(labelled)


@pytest.mark.parametrize("stored", ["hold, lane:x", ["hold", "lane:x"]])
def test_part_preserves_a_hold_that_blocks_later_completion(tmp_path, labelled, stored):
    labelled.update("it-1", labels=stored)
    expected = ["hold", "lane:x", LABEL]
    assert job(tmp_path, labelled, said=PARTLY) == expected
    assert job(tmp_path, labelled, OTHER, said=COMPLETES) == expected
    assert row(labelled)["status"] == "open"
    assert "on hold or blocked" in last(labelled)


@pytest.mark.parametrize("said, extra", [(WAITS, PUBLISHED), (COMPLETES, {})])
def test_a_separate_hold_still_blocks_settlement(tmp_path, labelled, said, extra):
    labelled.update("it-1", labels=["hold", LABEL])
    assert job(tmp_path, labelled, said=said, **extra) == ["hold", LABEL]
    assert row(labelled)["status"] == "open"
    assert "on hold or blocked" in last(labelled)


def test_a_refused_label_write_changes_nothing_is_listed_and_retried(tmp_path, labelled, monkeypatch):
    launch(tmp_path)
    attempt(tmp_path, labelled)
    end(tmp_path, said=PARTLY)
    real, before = FilesTracker.update, row(labelled)

    def update(self, item_id, **fields):
        if fields.get("add_labels"):
            raise RuntimeError("label refused")
        return real(self, item_id, **fields)

    with monkeypatch.context() as refused:
        refused.setattr(FilesTracker, "update", update)
        assert "label refused" in attempt(tmp_path, labelled)
    assert row(labelled) == before
    shown = "\n".join(eph.render(eph.records(tmp_path), NOW + 200))
    assert "item status of it-1 NOT written (final status): RuntimeError: label refused" in shown
    assert jis.retry(tmp_path, lambda: labelled, now=NOW + 1000) == []
    assert (row(labelled)["status"], row(labelled)["labels"]) == ("open", ["lane:x", LABEL])
    assert "NOT written" not in "\n".join(eph.render(eph.records(tmp_path), NOW + 200))


def test_a_label_write_without_an_answer_is_read_back_not_repeated(tmp_path, labelled, monkeypatch):
    launch(tmp_path)
    attempt(tmp_path, labelled)
    end(tmp_path, said=PARTLY)
    real = FilesTracker.update

    def update(self, item_id, **fields):
        real(self, item_id, **fields)
        raise subprocess.TimeoutExpired(["sd"], 15)

    with monkeypatch.context() as lost:
        lost.setattr(FilesTracker, "update", update)
        assert "NOT written" in attempt(tmp_path, labelled)
    landed = row(labelled)
    assert attempt(tmp_path, labelled) == "" and row(labelled) == landed
    assert len(landed["comments"]) == 1
    assert landed["labels"] == ["lane:x", LABEL]
    assert job(tmp_path, labelled, OTHER, said=WAITS, **PUBLISHED) == ["lane:x"]


@pytest.mark.parametrize("toml", ["", '[ephemeral]\npart_label = ""\n'])
def test_without_the_key_no_label_changes_and_the_comment_is_as_before(tmp_path, labelled, toml):
    job(tmp_path, labelled, said=PARTLY)                    # while the key was set
    (tmp_path / "shantytown.toml").write_text(toml)
    assert job(tmp_path, labelled, OTHER, said=COMPLETES) == ["lane:x", LABEL]
    put(labelled, "it-3")
    launch(tmp_path, name="eph-task-0000cc", item="it-3")
    attempt(tmp_path, labelled, "eph-task-0000cc")
    end(tmp_path, name="eph-task-0000cc", said=PARTLY)
    attempt(tmp_path, labelled, "eph-task-0000cc")
    assert "labels" not in row(labelled, "it-3")
    assert last(labelled, "it-3") == ("Not finished: the second host\n"
                                      "Result text: only in the job ledger of eph-task-0000cc.\n"
                                      + jis.marker(eph.read(tmp_path, "eph-task-0000cc")))


@pytest.mark.parametrize("said, extra", [(PARTLY, {}), (WAITS, {"pr": 7})])
def test_an_item_without_the_jobs_claim_keeps_its_labels(tmp_path, labelled, said, extra):
    job(tmp_path, labelled, OTHER, said=PARTLY)
    if said is PARTLY:
        labelled.update("it-1", labels=["lane:x"])
    launch(tmp_path)
    attempt(tmp_path, labelled)
    labelled.update("it-1", assignee="lea")
    unchanged(tmp_path, labelled, said=said, **extra)       # compares every other field


def test_the_label_key_is_off_by_default_and_must_be_one_label(tmp_path):
    def parse(table):
        return config._ephemeral(tmp_path / "c.toml", table).part_label
    assert parse({}) == "" and parse({"part_label": ""}) == "" and parse({"part_label": LABEL}) == LABEL
    for bad in (1, None, "a,b", " a", "a\nb", "x" * 101):
        with pytest.raises(config.ConfigError, match="part_label"):
            parse({"part_label": bad})


def test_seeds_sends_the_label_with_the_status_and_the_comment():
    calls = []

    class Fake(SdTracker):
        def __init__(self):
            self.quipu = None

        def _bd_for(self, item, *args):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

    Fake().job_status("it-1", revision=3, comment="c", status="open", add_labels=["a"], remove_labels=["b"])
    args, = calls
    assert {"--status=open", "--if-revision=3", "--transition-comment=c",
            "--add-label=a", "--remove-label=b"} <= set(args)
    assert not any("labels" in arg for arg in args)


# --- (c) never closed ---------------------------------------------------------

@pytest.mark.parametrize("fields, why", [
    ({"issue_type": "epic"}, "an epic"),
    ({"issue_type": "ask"}, "decision or a signature"),
    ({"title": "ASK: which colour"}, "decision or a signature"),
    ({"labels": ["decision-needed"]}, "decision or a signature"),
    ({"labels": ["needs-signature"]}, "decision or a signature"),
    ({"labels": ["hold"]}, "on hold"),
    ({"defer_until": "2027-02-01"}, "on hold"),
    ({"open_blockers": ["it-5"]}, "on hold"),
    ({"agent_context": {"deploy_admission": {"phase": "planned"}}}, "deployment admission"),
])
@pytest.mark.parametrize("said, extra", [(COMPLETES, {}), (WAITS, PUBLISHED)])
def test_these_items_are_never_closed_or_promised_to_a_merge(tmp_path, board, fields, why, said, extra):
    put(board, **fields)
    assert run(tmp_path, board, said=said, **extra)["status"] == "open"
    assert last(board).startswith("Not closed: ") and why in last(board).splitlines()[0]


def test_an_open_child_keeps_the_parent_open_and_a_closed_one_does_not(tmp_path, board):
    put(board)
    put(board, "it-2", parent="it-1")
    assert run(tmp_path, board, said=COMPLETES)["status"] == "open"
    assert "1 open child item" in last(board)
    board.update("it-2", status="closed")
    launch(tmp_path, name="eph-task-0000bb")
    attempt(tmp_path, board, "eph-task-0000bb")
    end(tmp_path, name="eph-task-0000bb", said=COMPLETES)
    attempt(tmp_path, board, "eph-task-0000bb")
    assert row(board)["status"] == "closed"


@pytest.mark.parametrize("job", ["review", "merge", "triage"])
def test_other_jobs_do_not_change_the_item(tmp_path, board, job):
    put(board, assignee="lea")
    before, name = row(board), f"eph-{job}-0000aa"
    launch(tmp_path, job=job, name=name)
    attempt(tmp_path, board, name)
    end(tmp_path, name=name)
    attempt(tmp_path, board, name)
    assert row(board) == before and "item_status" not in eph.read(tmp_path, name)
    with pytest.raises(eph.Refused, match="task jobs"):
        cli._spawn_statement(types.SimpleNamespace(item_outcome="completes", missing=None), {"job": job})


@pytest.mark.parametrize("fields", [{"read_only": True}, {"work_class": "dream"},
                                    {"bound_haul": {"members": []}}])
def test_task_jobs_with_another_lifecycle_do_not_change_the_item(fields):
    rec = {"job": "task", "item": "it-1", "name": NAME}
    assert jis.applies(rec) and not jis.applies(dict(rec, **fields))
    assert jis.instructions(rec) and not jis.instructions(dict(rec, **fields))


# --- (d) a failed write -------------------------------------------------------

def _args(root):
    a = cli._parse_args(["--root", str(root), "agent", "spawn", "--reap"])
    a.registry = None
    return a


def test_a_failed_tracker_write_is_listed_and_the_tick_repairs_it(tmp_path, board, monkeypatch, capsys):
    put(board, assignee="lea")
    down = [True]
    real = FilesTracker.update

    def update(self, item_id, **fields):
        if down[0]:
            raise RuntimeError("tracker unavailable")
        return real(self, item_id, **fields)

    monkeypatch.setattr(FilesTracker, "update", update)
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    monkeypatch.setattr(cli, "_panes", lambda a: NullPanes())
    launch(tmp_path)
    assert "NOT written (claim)" in attempt(tmp_path, board)
    down[0] = False
    assert attempt(tmp_path, board) == ""         # the tick lands the claim
    down[0] = True
    end(tmp_path, said=COMPLETES)
    assert "tracker unavailable" in attempt(tmp_path, board)
    assert (row(board)["status"], row(board)["assignee"]) == ("in_progress", NAME)
    rec = eph.read(tmp_path, NAME)
    # No other outbox, so only the open status write can keep the record hot.
    eph.write(tmp_path, dict(rec, state=eph.DONE, torn_down_at=NOW, terminal_reconciliation=None))
    # Visible even behind newer endings, and never archived out of the tick's reach.
    newer = [dict(rec, name=f"eph-task-1{i:05d}", state=eph.DONE, ended_at=NOW + 99 + i, item_status={})
             for i in range(9)]
    shown = "\n".join(eph.render([eph.read(tmp_path, NAME), *newer], NOW + 200))
    assert f"{NAME:<20} item status of it-1 NOT written (final status)" in shown
    assert archive.keep_reason(tmp_path, eph.read(tmp_path, NAME), NOW + 10**6) == "item status write pending"

    assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.CANNOT_TELL
    assert "2 attempt(s)" in capsys.readouterr().err
    down[0] = False
    cli._spawn_reap(_args(tmp_path), quiet=True)
    assert (row(board)["status"], row(board)["assignee"]) == ("closed", "lea")
    assert jis.open_step(eph.read(tmp_path, NAME)) is None
    assert "NOT written" not in "\n".join(eph.render(eph.records(tmp_path), NOW + 200))


def test_the_tick_leaves_a_new_ending_to_its_own_process(tmp_path, board):
    put(board)
    launch(tmp_path)
    attempt(tmp_path, board)
    end(tmp_path, said=COMPLETES)                 # ended at NOW + 60, never tried inline
    assert jis.retry(tmp_path, lambda: board, now=NOW + 70) == [] and row(board)["status"] == "in_progress"
    # Its process died before the inline attempt: the tick settles it after the grace.
    assert jis.retry(tmp_path, lambda: board, now=NOW + 1000) == [] and row(board)["status"] == "closed"


def test_a_write_that_landed_without_an_answer_is_not_sent_twice(tmp_path, board):
    put(board)
    launch(tmp_path)
    attempt(tmp_path, board)
    end(tmp_path)
    real, calls = board.update, []

    def update(item_id, **fields):
        calls.append(fields)
        real(item_id, **fields)
        raise subprocess.TimeoutExpired(["sd", "secret body"], 15)

    board.update = update
    problem = attempt(tmp_path, board)
    assert "TimeoutExpired after 15 s" in problem and "secret" not in problem
    # A person moves the item on before the tick: the late retry must not undo that.
    real("it-1", status="closed", assignee="lea")
    assert attempt(tmp_path, board) == ""
    assert len(calls) == 1 and (row(board)["status"], row(board)["assignee"]) == ("closed", "lea")


def test_a_concurrent_change_is_not_overwritten(tmp_path, board, monkeypatch):
    put(board)
    launch(tmp_path)
    attempt(tmp_path, board)
    end(tmp_path, said=COMPLETES)
    real = jis.read_row

    def raced(tracker, item):
        got = real(tracker, item)
        board.update(item, notes="new scope", issue_type="epic")
        return got

    monkeypatch.setattr(jis, "read_row", raced)
    assert "UpdateConflict" in attempt(tmp_path, board)
    monkeypatch.setattr(jis, "read_row", real)
    assert attempt(tmp_path, board) == ""
    assert row(board)["status"] == "open" and "an epic" in last(board)


def test_a_tracker_without_guarded_writes_is_left_alone(tmp_path):
    launch(tmp_path)
    end(tmp_path, said=COMPLETES)
    assert jis.attempt(tmp_path, NAME, lambda: types.SimpleNamespace()) == ""
    rec = eph.read(tmp_path, NAME)
    # The older assignee-only release still runs there.
    assert rec["item_status"]["settle"]["state"] == "unsupported" and not jis.owns(rec)


# --- the wiring ---------------------------------------------------------------

def test_an_ending_settles_the_item_before_the_teardown(tmp_path, board, monkeypatch):
    put(board, assignee="lea")
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    monkeypatch.setattr(cli, "_panes", lambda a: NullPanes())
    launch(tmp_path)
    attempt(tmp_path, board)
    seen = []
    monkeypatch.setattr(eph, "detached_teardown", lambda root, name: seen.append(row(board)["status"]))
    cli._spawn_end(_args(tmp_path), NAME, "done", "before -> after", "report", detached=True,
                   statement=COMPLETES)
    # The detached teardown kills the pane that runs this code.
    assert seen == ["closed"] and row(board)["assignee"] == "lea"
    assert "Evidence: st-" in last(board)


def _source_job(root, board, monkeypatch, tmp_path, *, commit=True, **fields):
    """A live --no-pr job in a real checkout; returns its head."""
    def git(*args):
        return subprocess.run(["git", "-C", str(ws), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               *args], check=True, capture_output=True, text=True).stdout.strip()
    ws = tmp_path / "checkout"
    ws.mkdir()
    git("init", "-q", "-b", f"wt/{NAME}")
    git("commit", "-q", "--allow-empty", "-m", "base")
    base = git("rev-parse", "HEAD")
    if commit:
        (ws / "change.txt").write_text("finished\n")
        git("add", "change.txt")
        git("commit", "-qm", "fix(module): finish the change")
    (root / "shantytown.toml").write_text("[ephemeral]\ntask_publish_first = true\n")
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    monkeypatch.setattr(cli, "_panes", lambda a: NullPanes())
    monkeypatch.setattr(eph, "detached_teardown", lambda root, name: None)
    launch(root, workspace=str(ws), worktree_base_sha=base, no_pr=True, **fields)
    assert attempt(root, board) == ""
    return git("rev-parse", "HEAD")


def _report_completes(root):
    cli._spawn_end(_args(root), NAME, "done", "before -> after", "report", detached=True, statement=COMPLETES)
    return eph.read(root, NAME)["end_publication"]


def _push_lands(monkeypatch):
    from shantytown import task_checkpoint
    monkeypatch.setattr(task_checkpoint, "push_branch", lambda rec, head, **k: {
        "repo": rec["repo"], "branch": f"wt/{rec['name']}", "head": head,
        "verified": True, "pr": None, "branch_only": True})


def test_a_pushed_branch_stays_open_until_its_pull_request_is_merged(tmp_path, board, monkeypatch):
    """Two items were closed by the word `completes` while their work was only on a branch."""
    put(board)
    head = _source_job(tmp_path, board, monkeypatch, tmp_path)
    _push_lands(monkeypatch)
    assert _report_completes(tmp_path)["branch_only"] is True
    after = row(board)
    assert after["status"] == "open" and not after.get("assignee")
    first, how = last(board).splitlines()[:2]
    assert first == f"Not merged: branch wt/{NAME}, head {head}, needs a pull request."
    assert "sd update it-1 --status in_review --external-ref URL" in how

    # Somebody opens the pull request; its squash merge has another head than the branch.
    def ticks():
        assert attempt(tmp_path, board) == ""
        assert jis.retry(tmp_path, lambda: board, now=NOW * 2) == []
    board.update("it-1", status="in_review", external_ref=PR)
    waiting = row(board)
    ticks()
    assert row(board) == waiting
    board.update("it-1", status="closed", close_reason=f"merged: {PR}")      # the merge consumer
    closed = row(board)
    ticks()
    assert row(board) == closed


def test_a_job_that_published_nothing_still_closes(tmp_path, board, monkeypatch):
    put(board)
    _source_job(tmp_path, board, monkeypatch, tmp_path, commit=False)
    assert _report_completes(tmp_path)["state"] == "no-work"
    assert row(board)["status"] == "closed"


def test_a_failed_push_does_not_close(tmp_path, board, monkeypatch):
    from shantytown import task_checkpoint
    put(board)
    _source_job(tmp_path, board, monkeypatch, tmp_path)

    def push(*args, **kwargs):
        raise eph.Refused("branch publication UNKNOWN; remote SHA unverified")
    monkeypatch.setattr(task_checkpoint, "push_branch", push)
    assert _report_completes(tmp_path)["state"] == "unpublished"
    assert row(board)["status"] == "open"
    assert last(board).startswith("Not finished: the job's last commits were not published: ")
    assert "remote SHA unverified" in last(board).splitlines()[0]


def test_the_result_is_routed_to_the_owner_behind_the_claim(tmp_path, board, monkeypatch):
    put(board, assignee="lea")
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    launch(tmp_path)
    attempt(tmp_path, board)
    rec = eph.read(tmp_path, NAME)
    assert cli._spawn_item_assignee(None, rec)("it-1") == "lea"
    assert cli._spawn_item_assignee(None)("it-1") == NAME


def test_an_incomplete_launch_read_never_stops_the_launch(tmp_path, board, monkeypatch):
    put(board)
    put(board, "it-2", assignee="lea", status="in_progress")
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    for name, item, holder in ((NAME, "it-1", NAME), ("eph-task-0000bb", "it-2", "lea")):
        launch(tmp_path, name=name, item=item)
        partial = types.SimpleNamespace(id=item, status="open", revision=1)      # no assignee
        assert cli._spawn_item_status(_args(tmp_path), name, snapshot=partial) == ""
        # The missing owner is read again, never taken for "nobody".
        assert row(board, item)["assignee"] == holder


def test_a_launch_read_that_shows_a_person_is_read_again(tmp_path, board):
    put(board)                                    # lea gave it back after the launch read
    launch(tmp_path)
    seen = {"id": "it-1", "status": "in_progress", "assignee": "lea", "revision": 1}
    assert jis.attempt(tmp_path, NAME, lambda: board, row=seen) == ""
    assert row(board)["assignee"] == NAME


def test_the_prompt_asks_a_task_job_for_the_statement(tmp_path):
    text = eph.prompt(launch(tmp_path))
    assert "--item-outcome waits-for-merge" in text and "--item-outcome part --missing" in text
    slim = eph.prompt(launch(tmp_path, name="eph-task-0000bb", harness="opencode"))
    assert "--item-outcome completes" in slim
    assert "--item-outcome" not in eph.prompt(launch(tmp_path, job="review", name="eph-review-0000aa"))


def test_the_protected_mailbox_carries_only_a_valid_statement():
    message = {"kind": "report", "verdict": "done", "summary": "s"}
    for good in (COMPLETES, {"outcome": "part", "missing": "x"}):
        assert job_mailbox.payload(dict(message, item=good))["item"] == good
    for bad in ({}, {"outcome": "part"}, {"outcome": "closed"}, {"outcome": "completes", "by": "x"}, "completes"):
        with pytest.raises(IdentityError):
            job_mailbox.payload(dict(message, item=bad))


def test_the_claim_writes_from_the_launch_read_and_rereads_only_on_a_conflict(tmp_path, board, monkeypatch):
    put(board, assignee="lea")
    reads, real = [], jis.read_row
    monkeypatch.setattr(jis, "read_row", lambda *a: reads.append(a) or real(*a))
    seen = {"id": "it-1", "status": "open", "assignee": "lea", "revision": 1}
    launch(tmp_path)
    assert jis.attempt(tmp_path, NAME, lambda: board, row=seen) == "" and reads == []
    assert (row(board)["status"], row(board)["assignee"]) == ("in_progress", NAME)
    put(board, "it-2", assignee="lea")
    board.update("it-2", assignee="max")          # after the launch read
    launch(tmp_path, name="eph-task-0000bb", item="it-2")
    assert jis.attempt(tmp_path, "eph-task-0000bb", lambda: board, row=dict(seen, id="it-2")) == ""
    assert len(reads) == 1 and row(board, "it-2")["assignee"] == "eph-task-0000bb"
    assert jis.previous_owner(eph.read(tmp_path, "eph-task-0000bb")) == "max"


@pytest.mark.parametrize("quipu", ["http://store.invalid", None])
def test_seeds_closes_and_releases_in_one_guarded_write(quipu):
    calls, code = [], [0]

    class Fake(SdTracker):
        def __init__(self):
            self.quipu = quipu

        def _bd_for(self, item, *args):
            calls.append(args)
            return subprocess.CompletedProcess(args, code[0], "", "")

    def close(children=("it-2",)):
        Fake().job_status("it-1", revision=3, comment="c", closed_children=children,
                          status="closed", assignee="")

    close()
    args, = calls
    assert {"--status=closed", "--if-revision=3", "--assignee=", "--transition-comment=c"} <= set(args)
    # A local store refuses the child fence, so sending it would refuse every close.
    assert ('--if-closed-children=["it-2"]' in args) is bool(quipu)
    for code[0], error in ((4, UpdateConflict), (1, RuntimeError)):
        with pytest.raises(error):
            close()
    with pytest.raises(ValueError):
        close(None)
    assert len(calls) == 3


def prepare_binding(root, board, monkeypatch, *, enabled=True, haul=False, fault=None):
    from shantytown import bound_haul, job_evidence, task_checkpoint

    (root / "shantytown.toml").write_text(f"[ephemeral]\nboard_binding = {str(enabled).lower()}\n")
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    create = cli._spawn_result_evidence(types.SimpleNamespace(root=root))
    put(board)
    launch(root)
    attempt(root, board)
    rec = eph.read(root, NAME)
    rec.update(pr=245, publication=dict(repo="o/n", pr=245, branch=f"wt/{NAME}",
                                        head="a" * 40, verified=True, final=True),
               end_publication=dict(state="published", final=True, pr=245, head="a" * 40))
    if haul:
        rec["bound_haul"] = dict(members=[dict(id=i, outcome="done", summary="done")
                                          for i in ("it-2", "it-3")])
        for index, member in enumerate(rec["bound_haul"]["members"]):
            if fault == "late":
                (root / "shantytown.toml").write_text(
                    f"[ephemeral]\nboard_binding = {str(index > 0).lower()}\n")
            put(board, member["id"])
            bound_haul.result(root, rec, member, create, lambda *_: None)
    if fault == "review":
        rec["job"] = "review"
    elif fault == "refusal":
        rec["publication_refusal"] = "refused"
    elif fault == "interim":
        rec["publication"]["final"] = False
    elif fault == "forge":
        rec["forge"] = "forgejo"
    elif fault == "owner":
        rec["publication"]["branch"] = "wt/eph-task-0000bb"
    eph.write(root, rec)
    if fault in ("interrupt", "repair", "changed_head", "missing"):
        from shantytown import publication_binding

        publish = publication_binding.publish

        def interrupt(*args, **kwargs):
            publish(*args, **kwargs)
            raise SystemExit

        with monkeypatch.context() as patch:
            patch.setattr(publication_binding, "publish", interrupt)
            with pytest.raises(SystemExit):
                task_checkpoint._save(root, rec, publication_items={}, board_binding=enabled)
        path = eph.ledger_dir(root) / (NAME + eph.BINDING_SUFFIX)
        document = json.loads(path.read_text())
        if fault == "repair":
            document["publisher_job"] = "eph-task-0000bb"
        if fault == "changed_head":
            document["head"] = "b" * 40
        if fault == "missing":
            path.unlink()
        elif fault != "interrupt":
            eph._write_record(root, path, document)
    else:
        task_checkpoint._save(root, rec, publication_items={}, board_binding=enabled)
    end(root, said=WAITS)
    saved = job_evidence.deliver(root, NAME, create=create, comment=lambda *_: None)
    if haul:
        return saved["bound_haul"]["members"][0].get("result_child")
    return saved["report_evidence"]["item"]


@pytest.mark.parametrize("haul", [True, False])
def test_board_binding_retry(tmp_path, board, monkeypatch, haul):
    child = prepare_binding(tmp_path, board, monkeypatch, haul=haul)
    path = eph.ledger_dir(tmp_path) / (NAME + eph.BINDING_SUFFIX)
    expected = json.loads(path.read_text())
    path.unlink()  # A later repair can replace the branch owner's copy.
    writes = []
    update = board.update

    def refuse_once(item, **fields):
        if "notes" in fields:
            writes.append(fields)
            if len(writes) == 1:
                raise RuntimeError("refused")
        update(item, **fields)

    monkeypatch.setattr(board, "update", refuse_once)
    assert "binding" in attempt(tmp_path, board)
    assert not row(board, child).get("notes")
    assert "binding" in jis.line(eph.read(tmp_path, NAME))
    assert jis.retry(tmp_path, lambda: board) == []
    observed = row(board, child)
    assert observed["status"] == "closed" and observed["created_by"] == NAME
    assert observed["parent"] == expected["items"][0]
    if haul:
        assert expected["items"] == ["it-2", "it-3"]
        assert [p.stem for p in board.root.glob("*.json") if row(board, p.stem).get("notes")] == [child]
    key, payload = observed["notes"].split("\n")
    assert key == "binding-v1 github:o/n#245;" and "github:o/n#24;" not in key
    assert json.loads(payload) == expected
    assert len(writes) == 2 and writes[0] == writes[1]
    assert attempt(tmp_path, board) == "" and len(writes) == 2


@pytest.mark.parametrize("fault", ["off", "refusal", "interim", "forge", "owner", "review"])
def test_board_binding_absent(tmp_path, board, monkeypatch, fault):
    child = prepare_binding(tmp_path, board, monkeypatch, enabled=fault != "off", fault=fault)
    assert attempt(tmp_path, board) == ""
    assert not row(board, child).get("notes")
    assert "binding" not in eph.read(tmp_path, NAME)["item_status"]


def test_board_binding_example():
    from shantytown.publication_binding import board_notes
    document = dict(version=1, forge="github", repo="example/widget", pr=245,
                    branch="wt/raptor-3f9a1c", head="a" * 40, owner_job="raptor-3f9a1c",
                    publisher_job="raptor-3f9a1c", items=["demo-12"], verified=True, final=True)
    key, payload = board_notes(document).split("\n")
    assert key == "binding-v1 github:example/widget#245;"
    assert json.loads(payload) == document
    assert board_notes(dict(document, pr=24)).splitlines()[0] not in key


def test_board_binding_lost_acknowledgement(tmp_path, board, monkeypatch):
    child = prepare_binding(tmp_path, board, monkeypatch)
    update = board.update

    def lost(item, **fields):
        update(item, **fields)
        if "notes" in fields:
            raise subprocess.TimeoutExpired("update", 2)

    monkeypatch.setattr(board, "update", lost)
    assert "TimeoutExpired" in attempt(tmp_path, board)
    landed = row(board, child)
    assert "binding-v1" in landed["notes"]
    assert jis.retry(tmp_path, lambda: board) == []
    assert row(board, child) == landed


@pytest.mark.parametrize("change", [{"status": "open"}, {"created_by": "other"}, {"notes": "occupied"}])
def test_board_binding_refuses_unsafe_child(tmp_path, board, monkeypatch, change):
    child = prepare_binding(tmp_path, board, monkeypatch)
    board.update(child, **change)
    before = row(board, child)
    assert "binding" in attempt(tmp_path, board)
    assert row(board, child) == before
    assert "publication binding" in "\n".join(eph.render([eph.read(tmp_path, NAME)], NOW))


def test_board_binding_config(tmp_path):
    assert not config._ephemeral(tmp_path, {}).board_binding
    assert config._ephemeral(tmp_path, {"board_binding": True}).board_binding
    with pytest.raises(config.ConfigError, match="board_binding"):
        config._ephemeral(tmp_path, {"board_binding": "true"})


def test_board_binding_rollback_stops_retry(tmp_path, board, monkeypatch):
    child = prepare_binding(tmp_path, board, monkeypatch)
    board.update(child, status="open")
    assert "binding" in attempt(tmp_path, board)
    board.update(child, status="closed")
    (tmp_path / "shantytown.toml").write_text("[ephemeral]\nboard_binding = false\n")
    assert jis.retry(tmp_path, lambda: board) == []
    assert not row(board, child).get("notes")
    assert not jis.open_step(eph.read(tmp_path, NAME))


@pytest.mark.parametrize("enabled", [True, False])
def test_board_binding_at_report(tmp_path, board, monkeypatch, enabled):
    from shantytown import task_checkpoint

    put(board)
    head = _source_job(tmp_path, board, monkeypatch, tmp_path)
    rec = eph.read(tmp_path, NAME)
    rec.pop("no_pr")
    eph.write(tmp_path, rec)
    if enabled:
        (tmp_path / "shantytown.toml").write_text("[ephemeral]\nboard_binding = true\n")

    def publish(job, sha, **kwargs):
        assert sha == head and kwargs["verdict"] == "done"
        return dict(repo=job["repo"], head=sha, branch=f"wt/{NAME}", pr=245, final=True, verified=True)

    monkeypatch.setattr(task_checkpoint, "publish", publish)
    assert _report_completes(tmp_path)["final"]
    saved = eph.read(tmp_path, NAME)
    child = row(board, saved["report_evidence"]["item"])
    assert child["description"] == eph.report_text(saved)
    if enabled:
        assert child["notes"].startswith("binding-v1 github:o/n#245;\n")
    else:
        assert "notes" not in child and "board_binding" not in saved


@pytest.mark.parametrize("fault", ["interrupt", "repair", "changed_head", "missing"])
def test_board_binding_interrupted_checkpoint(tmp_path, board, monkeypatch, fault):
    child = prepare_binding(tmp_path, board, monkeypatch, fault=fault)
    assert attempt(tmp_path, board) == ""
    notes = row(board, child).get("notes")
    if fault == "interrupt":
        path = eph.ledger_dir(tmp_path) / (NAME + eph.BINDING_SUFFIX)
        assert notes and json.loads(notes.split("\n")[1]) == json.loads(path.read_text())
    else:
        assert not notes
        assert "binding" not in eph.read(tmp_path, NAME)["item_status"]


def test_board_binding_enabled_mid_haul(tmp_path, board, monkeypatch):
    assert prepare_binding(tmp_path, board, monkeypatch, haul=True, fault="late") is None
    assert attempt(tmp_path, board) == ""
    saved = eph.read(tmp_path, NAME)
    step = saved["item_status"]["binding"]
    assert step["state"] == "left" and "first completed" in step["reason"]
    assert not jis.open_step(saved)
    assert not any(row(board, p.stem).get("notes") for p in board.root.glob("*.json"))


@pytest.mark.parametrize("forge", [None, "github", "forgejo", "", "unknown"])
def test_pull_request_legacy_default_and_receipt(forge):
    url = "https://forge.example/o/n/pulls/7"
    rec = dict(repo="o/n", pr=7, forge=forge, publication=dict(url=url))
    legacy = {None, "github"}
    assert jis.pull_request(rec) == (PR if forge in legacy else url)
    rec.pop("publication")
    assert jis.pull_request(rec) == (PR if forge in legacy else "o/n#7")
    rec.pop("forge")
    assert jis.pull_request(rec) == PR
