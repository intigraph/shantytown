"""Finished work that is only on a pushed branch is marked, listed and counted.

The failure behind this: a comment was the only sign, and nobody saw it. So every way
the sign could get lost or be taken for answered is shown saying no."""
from __future__ import annotations

import json
import subprocess

import pytest

from shantytown import cli, config, governor_metrics
from shantytown import ephemeral as eph
from shantytown import job_item_status as jis
from shantytown import unmerged_branches as ub
from shantytown.files import FilesTracker
from shantytown.sd import SdTracker
from shantytown.tmux import NullPanes
from test_job_item_status import (BRANCH, COMPLETES, NAME, NOW, OTHER, PARTLY, PR, PUBLISHED, WAITS,
                                  _args, _push_lands, _report_completes, _source_job, attempt, end,
                                  last, launch, put, row)

LABEL = "needs-pull-request"
HEAD = "b" * 40
LATER = NOW + 7260                                # two hours after the ending at NOW + 60


@pytest.fixture
def board(tmp_path):
    tracker = FilesTracker(tmp_path / "items")
    put(tracker, labels=["lane:x"])
    return tracker


def job(root, board, name=NAME, verdict="done", cause="report", said=COMPLETES, item="it-1", **fields):
    """One whole job; returns the item's labels after it."""
    launch(root, name=name, item=item)
    assert attempt(root, board, name) == ""
    end(root, verdict, cause, name=name, said=said, **fields)
    assert attempt(root, board, name) == ""
    return row(board, item).get("labels")


def waiting(root, board, **fields):
    assert job(root, board, end_publication=BRANCH, **fields) == ["lane:x", LABEL]


def sweep(root, board, now=LATER):
    return ub.sweep(root, lambda: board, now=now)


def found(root, board):
    return ub.evaluate(root, board, LABEL, now=LATER)


def refuse(monkeypatch, key):
    real = FilesTracker.update

    def update(self, item_id, **fields):
        if fields.get(key):
            raise RuntimeError("label refused")
        return real(self, item_id, **fields)
    monkeypatch.setattr(FilesTracker, "update", update)


# --- the label at the ending --------------------------------------------------

def test_a_no_pr_job_with_a_commit_marks_its_item_and_the_list_names_it(tmp_path, board, monkeypatch, capsys):
    """The whole path: a real commit, --no-pr, the report, then the command."""
    head = _source_job(tmp_path, board, monkeypatch, tmp_path)
    _push_lands(monkeypatch)
    _report_completes(tmp_path)
    assert row(board)["labels"] == ["lane:x", LABEL]
    capsys.readouterr()
    assert cli.main(["--root", str(tmp_path), "agent", "spawn", "--list", "--needs-pull-request"]) == cli.OK
    line, = capsys.readouterr().out.splitlines()
    assert line.split()[0] == "it-1" and f"wt/{NAME}  {head}" in line


def test_the_label_is_in_the_one_write_that_carries_the_comment(tmp_path, board, monkeypatch):
    launch(tmp_path)
    attempt(tmp_path, board)
    end(tmp_path, said=COMPLETES, end_publication=BRANCH)
    writes, real = [], FilesTracker.update
    monkeypatch.setattr(FilesTracker, "update", lambda self, i, **f: writes.append(f) or real(self, i, **f))
    assert attempt(tmp_path, board) == ""
    write, = writes
    assert write["add_labels"] == [LABEL] and ub.sentence(BRANCH["branch"], HEAD) in write["transition_comment"]


@pytest.mark.parametrize("verdict, cause, said, fields", [
    ("done", "report", WAITS, PUBLISHED),                                   # a pull request holds it
    ("done", "report", COMPLETES, {"end_publication": {"state": "no-work", "head": "a" * 40}}),
    ("done", "report", COMPLETES, {}),                                      # nothing was pushed
    ("done", "report", COMPLETES, {"end_publication": {"state": "unpublished", "reason": "x"}}),
    ("blocked", "report", None, {"end_publication": BRANCH}),               # for the next job to resume
    ("failed", "died", None, {"end_publication": BRANCH}),
])
def test_an_ending_without_a_finished_branch_gets_no_label(tmp_path, board, verdict, cause, said, fields):
    assert job(tmp_path, board, verdict=verdict, cause=cause, said=said, **fields) == ["lane:x"]
    assert sweep(tmp_path, board) == [] and found(tmp_path, board)["branches"] == []


def test_a_read_only_job_gets_no_label(tmp_path, board):
    before = row(board)
    launch(tmp_path, read_only=True)
    attempt(tmp_path, board)
    end(tmp_path, said=COMPLETES, end_publication=BRANCH)
    assert attempt(tmp_path, board) == "" and row(board) == before
    assert ub.branch_of(eph.read(tmp_path, NAME)) is None


@pytest.mark.parametrize("said", [None, PARTLY])
def test_a_done_job_that_does_not_say_complete_still_names_its_branch(tmp_path, board, said):
    """Recruitment skips the item after any done report, so the branch waits all the same."""
    waiting(tmp_path, board, said=said)
    assert last(board).startswith("Not finished: ")
    assert found(tmp_path, board)["branches"][0]["head"] == HEAD


def test_an_item_that_somebody_else_has_gets_the_label_and_nothing_more(tmp_path, board):
    launch(tmp_path)
    attempt(tmp_path, board)
    board.update("it-1", assignee="lea")
    end(tmp_path, said=COMPLETES, end_publication=BRANCH)
    assert attempt(tmp_path, board) == ""
    after = row(board)
    assert (after["status"], after["assignee"], after["labels"]) == ("in_progress", "lea", ["lane:x", LABEL])
    assert f"Only the label {LABEL} was added: lea has it." in last(board)


def test_a_refused_label_is_listed_and_lands_on_the_next_tick(tmp_path, board, monkeypatch):
    launch(tmp_path)
    attempt(tmp_path, board)
    end(tmp_path, said=COMPLETES, end_publication=BRANCH)
    with monkeypatch.context() as refused:
        refuse(refused, "add_labels")
        assert "label refused" in attempt(tmp_path, board)
    assert row(board)["labels"] == ["lane:x"] and not row(board).get("comments")
    assert "NOT written (final status)" in "\n".join(eph.render(eph.records(tmp_path), NOW + 200))
    assert jis.retry(tmp_path, lambda: board, now=LATER) == []
    assert row(board)["labels"] == ["lane:x", LABEL]


def test_an_unreadable_setting_delays_the_ending_and_is_not_taken_for_off(tmp_path, board):
    launch(tmp_path)
    attempt(tmp_path, board)
    end(tmp_path, said=COMPLETES, end_publication=BRANCH)
    (tmp_path / "shantytown.toml").mkdir()
    assert "pull_request_label UNKNOWN" in attempt(tmp_path, board)
    assert "pull_request_label UNKNOWN" in sweep(tmp_path, board)[0]
    (tmp_path / "shantytown.toml").rmdir()
    assert attempt(tmp_path, board) == "" and row(board)["labels"] == ["lane:x", LABEL]


def test_an_empty_setting_marks_nothing_and_drops_the_old_count(tmp_path, board, capsys, monkeypatch):
    waiting(tmp_path, board)
    sweep(tmp_path, board)
    assert ub.metrics(tmp_path, "h")
    (tmp_path / "shantytown.toml").write_text('[ephemeral]\npull_request_label = ""\n')
    put(board, "it-2")
    assert job(tmp_path, board, OTHER, item="it-2", end_publication=BRANCH) is None
    assert sweep(tmp_path, board) == [] and ub.metrics(tmp_path, "h") == ""
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    assert cli.main(["--root", str(tmp_path), "agent", "spawn", "--list", "--needs-pull-request"]) == cli.CANNOT_TELL
    assert "is empty" in capsys.readouterr().err


def test_the_setting_is_one_label_that_differs_from_the_part_label(tmp_path):
    def parse(**table):
        return config._ephemeral(tmp_path / "c.toml", table).pull_request_label
    assert parse() == LABEL and parse(pull_request_label="") == "" and parse(pull_request_label="x") == "x"
    assert parse(part_label="", pull_request_label="") == ""
    for bad in (dict(pull_request_label="a,b"), dict(pull_request_label=1), dict(part_label=LABEL)):
        with pytest.raises(config.ConfigError, match="pull_request_label"):
            parse(**bad)


# --- the label comes off ------------------------------------------------------

def test_a_pull_request_on_the_item_takes_the_label_off(tmp_path, board):
    waiting(tmp_path, board)
    assert sweep(tmp_path, board) == [] and row(board)["labels"] == ["lane:x", LABEL]
    board.update("it-1", status="in_review", external_ref=PR)
    assert sweep(tmp_path, board) == []
    assert (row(board)["labels"], row(board)["status"]) == (["lane:x"], "in_review")
    assert found(tmp_path, board)["branches"] == []


def test_a_later_job_with_a_pull_request_takes_the_label_off(tmp_path, board):
    waiting(tmp_path, board)
    job(tmp_path, board, OTHER, said=PARTLY, **PUBLISHED)       # the item names no reference
    rec = eph.read(tmp_path, OTHER)
    eph.write(tmp_path, dict(rec, spawned_at=NOW + 100, ended_at=NOW + 200))
    assert not row(board).get("external_ref") and LABEL in row(board)["labels"]
    assert sweep(tmp_path, board) == [] and row(board)["labels"] == ["lane:x"]


def test_the_jobs_own_late_pull_request_takes_the_label_off(tmp_path, board):
    waiting(tmp_path, board)
    eph.write(tmp_path, dict(eph.read(tmp_path, NAME), **PUBLISHED))
    assert sweep(tmp_path, board) == [] and row(board)["labels"] == ["lane:x"]


def test_a_job_that_was_already_running_counts_only_what_it_published_afterwards(tmp_path, board):
    waiting(tmp_path, board)
    launch(tmp_path, name=OTHER, pr=7)
    eph.write(tmp_path, dict(eph.read(tmp_path, OTHER), spawned_at=NOW + 1))
    assert sweep(tmp_path, board) == [] and LABEL in row(board)["labels"]
    eph.write(tmp_path, dict(eph.read(tmp_path, OTHER), ended_at=NOW + 90, **PUBLISHED))
    assert sweep(tmp_path, board) == [] and row(board)["labels"] == ["lane:x"]


@pytest.mark.parametrize("ref", [PR, "o/n#7"])
def test_a_pull_request_from_before_the_branch_is_not_the_answer(tmp_path, board, ref):
    board.update("it-1", status="in_review", external_ref=ref)
    waiting(tmp_path, board)
    assert sweep(tmp_path, board) == [] and LABEL in row(board)["labels"]
    board.update("it-1", external_ref=PR + "/")                 # the same one, written differently
    assert sweep(tmp_path, board) == [] and LABEL in row(board)["labels"]
    board.update("it-1", external_ref="https://github.com/o/n/pull/8")
    assert sweep(tmp_path, board) == [] and row(board)["labels"] == ["lane:x"]


def test_another_producers_reference_is_not_a_pull_request(tmp_path, board):
    waiting(tmp_path, board)
    board.update("it-1", external_ref="nightly:2027-01-15")
    assert sweep(tmp_path, board) == [] and LABEL in row(board)["labels"]


@pytest.mark.parametrize("by", ["person", "job"])
def test_closing_the_item_takes_the_label_off(tmp_path, board, by):
    waiting(tmp_path, board)
    if by == "job":
        assert job(tmp_path, board, OTHER, said=COMPLETES) == ["lane:x"]
    else:
        board.update("it-1", status="closed")
        assert sweep(tmp_path, board) == []
    assert (row(board)["status"], row(board)["labels"]) == ("closed", ["lane:x"])


def test_a_refused_removal_is_reported_still_counted_and_tried_again(tmp_path, board, monkeypatch):
    waiting(tmp_path, board)
    board.update("it-1", status="closed")
    with monkeypatch.context() as refused:
        refuse(refused, "remove_labels")
        problem, = sweep(tmp_path, board)
    assert "it-1" in problem and "NOT removed" in problem and "label refused" in problem
    assert 'branch_items{host="h"} 1\n' in ub.metrics(tmp_path, "h", now=LATER)
    assert sweep(tmp_path, board) == [] and row(board)["labels"] == ["lane:x"]
    assert 'branch_items{host="h"} 0\n' in ub.metrics(tmp_path, "h", now=LATER)


def test_a_removal_that_the_tracker_only_claims_is_not_believed(tmp_path, board, monkeypatch):
    waiting(tmp_path, board)
    board.update("it-1", status="closed")
    monkeypatch.setattr(FilesTracker, "update", lambda *a, **k: None)
    assert "label removal unproven" in sweep(tmp_path, board)[0]


def test_an_item_that_changes_during_the_pass_is_judged_again(tmp_path, board, monkeypatch):
    waiting(tmp_path, board)
    board.update("it-1", external_ref=PR)
    real = ub._labelled

    def raced(tracker, label):
        rows = real(tracker, label)
        tracker.update("it-1", notes="changed since")
        return rows
    with monkeypatch.context() as race:
        race.setattr(ub, "_labelled", raced)
        assert "judged again" in sweep(tmp_path, board)[0]
    assert sweep(tmp_path, board) == [] and row(board)["labels"] == ["lane:x"]


# --- unreadable is never "nothing waits" --------------------------------------

def test_an_unreadable_board_keeps_the_last_judgement_and_its_time(tmp_path, board, monkeypatch, capsys):
    waiting(tmp_path, board)
    sweep(tmp_path, board)
    before = ub.metrics(tmp_path, "h", now=LATER)
    monkeypatch.setattr(ub, "_labelled", lambda *a: 1 / 0)
    problem, = sweep(tmp_path, board, now=LATER + 999)
    assert "UNKNOWN (ZeroDivisionError" in problem
    assert ub.metrics(tmp_path, "h", now=LATER) == before
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    assert cli.main(["--root", str(tmp_path), "agent", "spawn", "--list", "--needs-pull-request"]) == cli.CANNOT_TELL
    captured = capsys.readouterr()
    assert not captured.out and "UNKNOWN" in captured.err


def test_a_damaged_item_file_makes_the_count_unknown(tmp_path, board):
    waiting(tmp_path, board)
    board._path("it-9").write_text("{")
    assert "UNKNOWN" in sweep(tmp_path, board)[0] and ub.metrics(tmp_path, "h") == ""


def test_an_unreadable_item_is_unknown_and_the_others_are_still_listed(tmp_path, board, monkeypatch):
    waiting(tmp_path, board)
    put(board, "it-2", labels=["lane:x"])
    waiting(tmp_path, board, name=OTHER, item="it-2")
    real = jis.read_row
    with monkeypatch.context() as down:
        down.setattr(jis, "read_row", lambda t, i: 1 / 0 if i == "it-2" else real(t, i))
        problem, = sweep(tmp_path, board)
        assert problem.startswith("it-2: ")
        judged = found(tmp_path, board)
    assert ub.cannot_tell(judged) and [r["item"] for r in judged["branches"]] == ["it-1", "it-2"]
    assert 'unknown_items{host="h"} 1\n' in ub.metrics(tmp_path, "h", now=LATER)
    assert sweep(tmp_path, board) == [] and not ub.cannot_tell(found(tmp_path, board))


def test_a_label_set_by_hand_is_listed_without_a_branch_and_not_taken_off(tmp_path, board):
    board.update("it-1", add_labels=[LABEL], external_ref=PR)
    assert sweep(tmp_path, board) == [] and LABEL in row(board)["labels"]
    judged = found(tmp_path, board)
    assert ub.cannot_tell(judged) and "branch UNKNOWN (no comment of st" in ub.render(judged)[0]


@pytest.mark.parametrize("text", [
    f"branch wt/x, head {'b' * 39}, needs a pull request.\nWritten by st when task job {NAME} ended (done).",
    f"branch wt/x, head {HEAD}, needs a pull request.",              # not written by st
])
def test_a_truncated_or_foreign_comment_names_no_branch(text):
    assert ub._written({"comments": [{"text": text}, None]}) == {}


def test_an_unchanged_item_is_read_once_and_the_reads_are_bounded(tmp_path, board, monkeypatch):
    waiting(tmp_path, board)
    put(board, "it-2", labels=["lane:x"])
    waiting(tmp_path, board, name=OTHER, item="it-2")
    reads, real = [], jis.read_row
    monkeypatch.setattr(jis, "read_row", lambda t, i: reads.append(i) or real(t, i))
    monkeypatch.setattr(ub, "READS_PER_PASS", 1)
    assert sweep(tmp_path, board) == [] and len(reads) == 1
    assert ub.cannot_tell(found(tmp_path, board)) is False      # the kept answer and one read
    sweep(tmp_path, board), sweep(tmp_path, board)
    assert sorted(reads)[0] == "it-1" and len(reads) == 3       # both sweeps and the list between


@pytest.mark.parametrize("saved", ["{", "[]", "{}", '{"label": "%s", "branches": [{"item": "it-1"}, 3]}' % LABEL])
def test_a_damaged_judgement_is_replaced_by_the_next_pass(tmp_path, board, saved):
    waiting(tmp_path, board)
    sweep(tmp_path, board)
    ub._latest(tmp_path).write_text(saved)
    assert sweep(tmp_path, board) == []
    assert 'branch_items{host="h"} 1\n' in ub.metrics(tmp_path, "h", now=LATER)


def test_the_newest_branch_of_an_item_is_listed(tmp_path, board):
    waiting(tmp_path, board)
    newer = dict(BRANCH, branch=f"wt/{OTHER}", head="c" * 40)
    assert job(tmp_path, board, OTHER, end_publication=newer) == ["lane:x", LABEL]
    only, = found(tmp_path, board)["branches"]
    assert (only["branch"], only["head"]) == (f"wt/{OTHER}", "c" * 40)


# --- list, metric, wiring -----------------------------------------------------

def test_the_list_has_branch_full_head_and_age_oldest_first(tmp_path, board):
    waiting(tmp_path, board)
    put(board, "it-0", labels=["lane:x"], priority=0)
    waiting(tmp_path, board, name=OTHER, item="it-0")
    eph.write(tmp_path, dict(eph.read(tmp_path, OTHER), ended_at=NOW + 3660))
    assert ub.render(found(tmp_path, board)) == [
        f"it-1  P?  open  wt/{NAME}  {HEAD}  2h", f"it-0  P0  open  wt/{NAME}  {HEAD}  60m"]


def test_the_governor_push_carries_count_and_oldest_age(tmp_path, board, monkeypatch):
    assert ub.metrics(tmp_path, "h") == ""                      # no judgement, no zero
    waiting(tmp_path, board)
    sweep(tmp_path, board)
    text = ub.metrics(tmp_path, 'h"x', now=LATER)
    assert 'st_eph_unmerged_branch_items{host="h_x"} 1\n' in text
    assert 'st_eph_unmerged_branch_oldest_age_seconds{host="h_x"} 7200\n' in text
    assert f'st_eph_unmerged_branch_evaluated_timestamp_seconds{{host="h_x"}} {LATER:.0f}\n' in text
    bodies = {}
    monkeypatch.setattr(governor_metrics, "_push",
                        lambda url, job, instance, body, *a, **k: bodies.setdefault(job, body))
    governor_metrics.publish(tmp_path, [], url="http://gateway", instance="h", now=LATER, env={})
    assert 'st_eph_unmerged_branch_items{host="h"} 1\n' in bodies[governor_metrics.JOB]
    ub._latest(tmp_path).write_text("{")
    assert "UNKNOWN" in ub.metrics(tmp_path, "h") and "gauge" not in ub.metrics(tmp_path, "h")


def test_the_tend_reap_takes_the_label_off_and_reports_a_refusal(tmp_path, board, monkeypatch, capsys):
    waiting(tmp_path, board)
    monkeypatch.setattr(cli, "_tracker", lambda a: board)
    monkeypatch.setattr(cli, "_panes", lambda a: NullPanes())
    board.update("it-1", external_ref=PR)
    with monkeypatch.context() as refused:
        refuse(refused, "remove_labels")
        assert cli._spawn_reap(_args(tmp_path), quiet=True) == cli.CANNOT_TELL
        assert f"label {LABEL} NOT removed" in capsys.readouterr().err
    cli._spawn_reap(_args(tmp_path), quiet=True)
    assert row(board)["labels"] == ["lane:x"]


def test_the_option_belongs_to_the_list(tmp_path, capsys):
    for args in (["--reap"], ["--list", "--stranded"]):
        assert cli.main(["--root", str(tmp_path), "agent", "spawn", *args, "--needs-pull-request"]) != cli.OK
        assert "belongs to --list" in capsys.readouterr().err


@pytest.mark.parametrize("payload, ok", [
    ({"issues": [{"id": "a", "labels": [LABEL]}], "total": 1, "has_more": False}, True),
    ({"issues": [{"id": "a", "labels": [LABEL]}], "total": 2, "has_more": True}, False),
    ({"issues": [{"id": "a", "labels": []}], "total": 1, "has_more": False}, False),
    ([], False),
])
def test_seeds_lists_closed_items_too_and_refuses_a_partial_answer(tmp_path, payload, ok):
    calls = []

    class Fake(SdTracker):
        def __init__(self):
            pass

        def _bd(self, *args):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
    if ok:
        assert ub._labelled(Fake(), LABEL) == payload["issues"]
    else:
        with pytest.raises(ub.Unreadable, match="UNKNOWN"):
            ub.evaluate(tmp_path, Fake(), LABEL)
    assert {"--all", "--deferred", f"--label={LABEL}"} <= set(calls[0])
