"""A job start that nothing replaced stays visible until it is solved."""
import io
import json
import re
import shlex
import time
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, governor_metrics, lost_starts as ls
from shantytown import stop_event, stop_policy, stranded_starts, work_item
from shantytown.seed_notify import NewSeedNotifier

NOW = 1_790_000_000.0        # in the past: a comment is stamped with the real clock
HOUR = 3600
APPROVED = ("launch refused: o/n#7 has an approved head 93f4eb963691; nothing launched. "
            "For deliberate follow-up work pass --despite-landed REASON")


@pytest.fixture
def root(tmp_path):
    root = tmp_path / ".shanty"
    (root / "crew").mkdir(parents=True)
    for name, role in (("boss", "administrator"), ("lead1", "lead"), ("other", "lead")):
        (root / "crew" / f"{name}.json").write_text(json.dumps({"role": role, "pane": f"st-{name}"}))
    (root / "shantytown.toml").write_text('[operator]\nname = "operator"\n')
    eph.queue_dir(root).mkdir(parents=True)
    return root


def drop(root, item="it-1", at=NOW - 7.5 * HOUR, reason=APPROVED, n=1, **extra):
    ticket = {"id": f"q-{n:012x}", "job": "task", "item": item, "repo": "o/n", "pr": 7,
              "priority": 0, "requester": "lead1", "state": "dropped", "dropped_at": at,
              "reason": reason, **extra}
    place = eph.queue_dir(root) / "dropped"
    place.mkdir(exist_ok=True)
    (place / f"{ticket['id']}.json").write_text(json.dumps(ticket))
    return ticket


def job(root, item="it-1", name="eph-task-abc123", spawned=NOW - HOUR, state=eph.LIVE, **extra):
    rec = {"name": name, "item": item, "job": "task", "harness": "codex", "attempt": 1,
           "spawned_at": spawned, "state": state, "spawned_by": "lead1", **extra}
    eph.write(root, rec)
    return rec


def ended(cause, summary="", at=NOW - HOUR, verdict="failed"):
    return dict(state=eph.DONE, ended_at=at,
                result={"verdict": verdict, "cause": cause, "summary": summary, "at": at})


def board(root, *rows, at=NOW - 300):
    ls.save_board(root, [dict({"status": "open", "priority": 0, "labels": [],
                               "dependency_count": 0}, **row) for row in rows], now=at)


def lost(root, now=NOW):
    return [row["item"] for row in ls.evaluate(root, now=now)["lost"]]


def owed(root, now=NOW):
    """What nothing has solved, also when there is no board copy to confirm the item."""
    result = ls.evaluate(root, now=now)
    return [row["item"] for row in (*result["lost"], *result["unreadable"])]


@pytest.fixture(autouse=True)
def one_group(monkeypatch):
    """In every evaluation of this file a start is in one group, and the group fits it."""
    evaluate = ls.evaluate

    def checked(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        assert {r["state"] for r in result["lost"]} <= {"open", "closed"}
        assert {(r["state"], r["unread"] in ls.UNREAD) for r in result["unreadable"]} <= {
            ("unknown", True)}
        sources = [r["source"] for r in (*result["lost"], *result["unreadable"])]
        assert len(sources) == len(set(sources))
        return result
    monkeypatch.setattr(ls, "evaluate", checked)


# --- the case that was missed ---------------------------------------------------

def test_the_missed_case_shows_in_one_pass_and_goes_when_the_work_starts_again(root):
    """Finished task and review jobs, then a refused start, then 7.5 hours of nothing."""
    board(root, {"id": "it-1"})
    job(root, name="eph-task-aaa111", spawned=NOW - 9 * HOUR,
        **ended("report", "part", NOW - 8.6 * HOUR, "done"))
    job(root, name="eph-review-bbb222", spawned=NOW - 8.5 * HOUR, job="review",
        **ended("report", "ok", NOW - 8.4 * HOUR, "approve"))
    drop(root)
    text = ls.metrics(root, now=NOW)
    assert 'st_eph_lost_starts{priority="0",reason="approved-head"} 1\n' in text
    assert 'st_eph_lost_start_oldest_age_seconds{priority="0"} 27000\n' in text
    (line, *_rest) = ls.render(ls.evaluate(root, now=NOW))
    assert line.startswith("it-1  LOST START  P0  task  7h ago  approved-head: ")
    assert line.endswith("start again: st agent spawn --ephemeral --job task --item it-1 "
                         "--repo o/n --pr 7 --despite-landed 'WHY'")
    job(root, name="eph-task-ccc333", spawned=NOW)
    text = ls.metrics(root, now=NOW + 60)
    assert 'st_eph_lost_starts{priority="0",reason="approved-head"} 0\n' in text
    assert 'st_eph_lost_start_oldest_age_seconds{priority="0"} 0\n' in text
    assert ls.notice(root, "boss", administrator=True, now=NOW + 60) == ("", "")


# --- reason classes ----------------------------------------------------------------

@pytest.mark.parametrize("reason, expected", [
    (APPROVED, "approved-head"),
    ("launch refused: it-1: eph-task-x reported done on o/n#7 at head abc", "done-head"),
    ("launch refused: o/n#7 already merged; nothing launched", "done-head"),
    ("launch refused: merged o/n#7 at head abc", "done-head"),
    (eph.base_ci_refusal("o/n", "main", "a" * 40, ["Tests"], None), "red-base"),
    ("launch refused: governor: the usage governor's 60% tier is engaged", "limit"),
    ("launch refused: governor lane codex is at its cap (12/12 live)", "limit"),
    ("launch refused: merge lane for o/n is spacing merges", "limit"),
    ("launch refused (account admission busy; retry after the current launch)", "limit"),
    ("launch crashed: ImportError: no module", "crash"),
    ("claimer died before launch 2 times; not retried", "crash"),
    ("queue age limit: waited 24h without launching", "expired"),
    ("launch refused: --repo o/n resolved no local checkout", "other"),
])
def test_each_refusal_has_its_class(root, reason, expected):
    drop(root, reason=reason)
    board(root, {"id": "it-1"})
    (row,) = ls.evaluate(root, now=NOW)["lost"]
    assert row["class"] == expected
    assert f'st_eph_lost_starts{{priority="0",reason="{expected}"}} 1\n' in ls.metrics(root, now=NOW)


@pytest.mark.parametrize("refusal", [
    "queued bound haul membership changed; launcher log: /example/drain.log",
    "queued bound haul identity unproved",
])
def test_lost_haul_points_to_inspection_until_resolved(root, refusal):
    board(root, {"id": "it-1"})
    ticket = drop(root, reason=f"launch refused: {refusal}", task_brief="work",
                  despite_blocker="old exception")
    for now in (NOW, NOW + 60):
        line = ls.render(ls.evaluate(root, now=now))[0]
        assert "it-1  LOST START" in line and "startup failed" in line
        assert refusal not in line and "drain.log" not in line and "old exception" not in line
        assert line.endswith(f"inspect Haul it-1 and queue ticket {ticket['id']} to verify membership")
        assert "start again" not in line and "st agent spawn" not in line
        assert "--despite" not in line and "--summary" not in line
    job(root, spawned=NOW + 90)
    assert lost(root, now=NOW + 120) == []


def test_unrelated_queue_refusal_still_offers_restart(root):
    drop(root, reason="launch refused: queued task missing its checkout")
    line = ls.render(ls.evaluate(root, now=NOW))[0]
    assert line.endswith("start again: st agent spawn --ephemeral --job task --item it-1 "
                         "--repo o/n --pr 7")


def test_a_limit_never_teaches_the_override(root):
    board(root, {"id": "it-1"})
    drop(root, reason="launch refused: governor: tier is engaged; pass --despite-governor REASON")
    assert "--despite" not in ls.evaluate(root, now=NOW)["lost"][0]["start"]


def test_the_restart_command_is_one_st_accepts_and_keeps_what_the_caller_asked(root):
    board(root, {"id": "it-1"})
    drop(root, reason="launch refused: it-1 is blocked; pass --despite-blocker REASON",
         task_brief="- read 'this'", despite_blocker="the blocker is done", max_context_k=200,
         allow_root="needs root", checkout="/a b/c", head="a" * 40)
    start = ls.evaluate(root, now=NOW)["lost"][0]["start"]
    assert start.count("--despite-blocker") == 1 and "root" not in start.split(" --summary")[0]
    args = cli.build_parser().parse_args(shlex.split(start)[1:])
    assert (args.job, args.item, args.pr, args.max_context_k, args.despite_blocker, args.read_only) == (
        "task", "it-1", 7, 200, "the blocker is done", False)
    assert str(args.checkout) == "/a b/c"


@pytest.mark.parametrize("cause, expected", [
    ("launch refused", "limit"), ("launch failed", "crash"),
    ("launch stalled", "crash"), ("died", "crash")])
def test_a_job_record_that_never_worked_is_a_lost_start(root, cause, expected):
    board(root, {"id": "it-1", "priority": 1})
    job(root, **ended(cause, "launch refused (account admission busy)" if expected == "limit" else "x"))
    (row,) = ls.evaluate(root, now=NOW)["lost"]
    assert (row["class"], row["priority"], row["requester"]) == (expected, 1, "lead1")
    assert row["start"] == "st agent spawn --retry eph-task-abc123"


@pytest.mark.parametrize("cause", ["report", "stopped", "launch requeued", "retried"])
def test_other_endings_are_not_lost_starts(root, cause):
    board(root, {"id": "it-1"})
    job(root, **ended(cause))
    assert lost(root) == []


# --- what solves it -------------------------------------------------------------------

def test_a_later_job_solves_it_live_or_ended_and_an_earlier_one_does_not(root):
    board(root, {"id": "it-1"})
    drop(root, at=NOW - 2 * HOUR)
    job(root, spawned=NOW - 3 * HOUR, **ended("report", at=NOW - 2.5 * HOUR, verdict="done"))
    assert lost(root) == ["it-1"]
    job(root, name="eph-task-def456", spawned=NOW - HOUR)
    assert lost(root) == []
    job(root, name="eph-task-def456", spawned=NOW - HOUR,
        **ended("report", at=NOW - 60, verdict="blocked"))
    assert lost(root) == []
    drop(root, at=NOW - 30, n=2)                       # refused again after that job
    assert lost(root) == ["it-1"]


def test_an_archived_later_job_still_solves_it(root):
    from shantytown.ephemeral_archive import append_index, archive_dir
    board(root, {"id": "it-1"})
    drop(root, at=NOW - 60 * HOUR)
    rec = job(root, spawned=NOW - 50 * HOUR, **ended("report", at=NOW - 49 * HOUR, verdict="done"))
    month = archive_dir(root) / "2026-09"
    month.mkdir(parents=True)
    append_index(root, rec, "2026-09")
    (eph.ledger_dir(root) / "eph-task-abc123.json").rename(month / "eph-task-abc123.json")
    assert lost(root) == []


def test_a_waiting_ticket_solves_it_and_a_cancelled_one_is_a_decision(root):
    board(root, {"id": "it-1"})
    drop(root)
    ticket = dict(drop(root, n=2), state="queued")
    waiting = eph.queue_dir(root) / f"{ticket['id']}.json"
    (eph.queue_dir(root) / "dropped" / waiting.name).unlink()
    waiting.write_text(json.dumps(ticket))
    assert lost(root) == []
    eph.cancel(root, ticket["id"], "lead1", NOW)
    assert lost(root) == []


@pytest.mark.parametrize("what", ["task job on another host: h2 q-1 (live)",
                                  "review of o/n#7 at this head: eph-review-abc123"])
def test_a_start_refused_because_the_work_was_running_lost_nothing(root, what):
    drop(root, reason=f"launch refused: it-1 already has a {what}")
    assert lost(root) == []


def test_a_ticket_dropped_for_a_closed_item_is_no_lost_task(root):
    """No board copy here: the drop itself says that the item is closed."""
    drop(root, at=NOW - 2 * HOUR, reason="item it-1 is closed", n=2)
    assert owed(root) == []
    drop(root, at=NOW - 3 * HOUR)                      # an older failure went with it
    assert owed(root) == []
    drop(root, at=NOW - HOUR, n=3)                     # reopened, and refused again
    assert owed(root) == ["it-1"]


def test_an_alerts_ticket_and_job_are_left_to_their_own_replay(root):
    from shantytown.investigate_alert import SOURCE
    drop(root, source=SOURCE)
    job(root, "it-2", job="triage", source=SOURCE, **ended("launch failed", "x"))
    assert owed(root) == []
    drop(root, n=2)
    assert owed(root) == ["it-1"]


@pytest.mark.parametrize("how", ["ticket", "live job", "ended job"])
def test_a_job_for_several_items_solves_each_of_them(root, how):
    drop(root, "it-2")
    assert owed(root) == ["it-2"]
    if how == "ticket":
        row = {"id": "q-00000000000b", "job": "task", "item": "it-1", "state": "queued",
               "bound_members": ["it-1", "it-2"]}
        (eph.queue_dir(root) / f"{row['id']}.json").write_text(json.dumps(row))
    else:
        job(root, "it-1", bound_members=["it-1", "it-2"],
            **(ended("report", verdict="done") if how == "ended job" else {}))
    assert owed(root) == []


# --- a change that was merged unread ------------------------------------------------------

HEAD, OTHER = "a" * 40, "b" * 40


def closed_review(root, head=HEAD, at=NOW - 2 * HOUR, **extra):
    """A review waited, its own pull request merged, and the merge closed the item."""
    drop(root, at=at, reason="item it-1 is closed", job="review", head=head, **extra)
    board(root, {"id": "it-9"})


def verdict(root, head, spawned, say="approve", pr=7, launched="c" * 40, **extra):
    """A review that REPORTED `head`; the head it was launched on says something else."""
    job(root, name="eph-review-abc123", spawned=spawned, job="review", repo="o/n", pr=pr,
        **{"head": launched, "reviewed_head": head,
           **ended("report", "read it", spawned + 60, say), **extra})


def test_a_review_dropped_by_the_merge_of_its_own_pull_request_is_shown(root):
    closed_review(root)
    result = ls.evaluate(root, now=NOW)
    (row,) = result["lost"]
    assert (row["class"], row["state"], row["priority"]) == ("merged-without-review", "closed", 0)
    line = ls.line(row, NOW)
    assert line.startswith("it-1  LOST START  P0  review  2h ago  "
                           "merged without review, o/n#7 at aaaaaaaaaaaa: item it-1 is closed")
    assert "--head " + HEAD in line and line.endswith("--despite-blocker 'WHY'")
    assert ('st_eph_lost_starts{priority="0",reason="merged-without-review"} 1\n'
            in ls.metrics(root, now=NOW))
    assert "merged without review, o/n#7" in ls.notice(root, "lead1", administrator=False, now=NOW)[0]


@pytest.mark.parametrize("ticket_head, head, spawned, say, solved", [
    (HEAD, HEAD, NOW - HOUR, "approve", True),
    (HEAD, HEAD, NOW - HOUR, "request-changes", True),
    (HEAD, HEAD, NOW - 5 * HOUR, "approve", True),          # read before the merge
    (HEAD, OTHER, NOW - HOUR, "approve", False),
    (HEAD, None, NOW - HOUR, "approve", False),             # which head it read is UNKNOWN
    (HEAD, HEAD, NOW - HOUR, "blocked", False),
    (None, OTHER, NOW - 5 * HOUR, "approve", False),        # the head may have moved since
    (None, OTHER, NOW - HOUR, "approve", True)])            # a merged head moves no more
def test_only_a_verdict_at_the_merged_head_settles_a_lost_review(
        root, ticket_head, head, spawned, say, solved):
    closed_review(root, ticket_head)
    verdict(root, head, spawned, say)
    assert lost(root) == ([] if solved else ["it-1"])


@pytest.mark.parametrize("merged, solved", [(OTHER, True), (HEAD, False)])
def test_a_verdict_counts_at_the_head_the_reviewer_reported_not_the_launch_head(root, merged, solved):
    """Launched on HEAD, the pull request moved, and OTHER is what was read."""
    closed_review(root, merged)
    verdict(root, OTHER, NOW - HOUR, launched=HEAD)
    assert lost(root) == ([] if solved else ["it-1"])


def test_an_approval_recorded_before_the_field_existed_counts_at_its_landing_head(root):
    closed_review(root, OTHER)
    verdict(root, None, NOW - HOUR, launched=HEAD, landing={"state": "auto-merge", "head": OTHER})
    assert lost(root) == []


def test_no_other_event_on_the_item_settles_a_lost_review(root):
    closed_review(root)
    verdict(root, HEAD, NOW - HOUR, pr=8)
    job(root, spawned=NOW - HOUR, **ended("report", verdict="done"))
    job(root, name="eph-task-def456", spawned=NOW - HOUR)
    eph.cancel(root, _queued(root, n=5), "lead1", NOW)
    assert lost(root) == ["it-1"]


def _queued(root, n, **extra):
    row = {"id": f"q-{n:012x}", "job": "task", "item": "it-1", "state": "queued", **extra}
    (eph.queue_dir(root) / f"{row['id']}.json").write_text(json.dumps(row))
    return row["id"]


def test_a_waiting_or_running_review_of_that_pull_request_solves_it(root):
    closed_review(root)
    tid = _queued(root, 5, job="review", repo="o/n", pr=7)
    assert lost(root) == []
    (eph.queue_dir(root) / f"{tid}.json").unlink()
    verdict(root, HEAD, NOW, state=eph.LIVE)
    assert lost(root) == []


def test_an_archived_verdict_settles_a_lost_review(root):
    from shantytown.ephemeral_archive import append_index, archive_dir
    closed_review(root)
    verdict(root, HEAD, NOW - 60 * HOUR)
    path = eph.ledger_dir(root) / "eph-review-abc123.json"
    month = archive_dir(root) / "2026-09"
    month.mkdir(parents=True)
    append_index(root, json.loads(path.read_text()), "2026-09")
    path.rename(month / path.name)
    assert lost(root) == []


@pytest.mark.parametrize("body", ["PARKED: a typo fix", "DONE BY HAND: read the diff"])
def test_a_holder_settles_a_lost_review(root, body):
    closed_review(root)
    assert ls.note_comment(root, "it-1", body, actor="lead1", now=NOW - HOUR)
    assert lost(root) == []


def test_a_crashed_review_is_lost_for_good_once_its_item_closes(root):
    """While the item is open a later job is the answer. Closing it is not a review."""
    board(root, {"id": "it-1", "priority": 1}, at=NOW - 2 * HOUR + 60)
    job(root, name="eph-review-abc123", spawned=NOW - 3 * HOUR, job="review", repo="o/n", pr=7,
        head=HEAD, **ended("launch failed", "x", NOW - 2 * HOUR))
    job(root, name="eph-task-def456", spawned=NOW - HOUR,
        **ended("report", at=NOW - 60, verdict="done"))
    ls.refresh(root, now=NOW)
    assert lost(root) == []
    (eph.ledger_dir(root) / "eph-review-abc123.json").unlink()      # archived meanwhile
    ls.save_board(root, [{"id": "it-1", "status": "closed"}], now=NOW)
    (row,) = ls.refresh(root, now=NOW)["lost"]
    assert (row["class"], row["priority"], row["pull"]) == ("merged-without-review", 1, "o/n#7")
    verdict(root, OTHER, NOW - 600)              # the pull request moved on, and was read
    result = ls.refresh(root, now=NOW)
    assert result["lost"] == result["carried"] == []


# --- a launch that left only a grant -------------------------------------------------------

def grant(root, item="it-1", name="eph-task-fee123", at=NOW - 2 * HOUR, text=None):
    import os
    path = eph.ledger_dir(root) / name / "grant.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"item": item}) if text is None else text)
    os.utime(path, (at, at))


def test_a_launch_that_left_only_a_grant_is_a_lost_start(root):
    board(root, {"id": "it-1", "priority": 1})
    grant(root)
    assert 'st_eph_lost_starts{priority="1",reason="crash"} 1\n' in ls.metrics(root, now=NOW)
    text, _unread = ls.notice(root, "boss", administrator=True, now=NOW)
    assert "it-1  LOST START  P1  task  2h ago  crash: eph-task-fee123 left only a grant" in text
    # Found for one day by the reader of grants, and shown until it is solved.
    board(root, {"id": "it-1", "priority": 1}, at=NOW + 40 * HOUR)
    ls.refresh(root, now=NOW + 40 * HOUR)
    assert lost(root, NOW + 41 * HOUR) == ["it-1"]
    job(root, spawned=NOW + 42 * HOUR)
    assert lost(root, NOW + 43 * HOUR) == []


def test_a_grant_is_settled_like_the_others(root):
    grant(root)
    assert owed(root) == ["it-1"]
    assert ls.note_comment(root, "it-1", "PARKED: later", actor="lead1", now=NOW - HOUR)
    assert owed(root) == []
    grant(root, "it-2", "eph-task-fee456")
    board(root, {"id": "it-2", "status": "closed"})
    assert owed(root) == []


def test_a_grant_that_names_no_item_is_unknown(root):
    grant(root, text="{torn")
    result = ls.evaluate(root, now=NOW)
    assert (result["lost"], result["unknown"]) == ([], ["eph-task-fee123"])


@pytest.mark.parametrize("facts", [
    {"status": "deferred"}, {"status": "blocked"}, {"labels": ["parked:later"]},
    {"labels": ["hold"]}, {"defer_until": "2099-01-01T00:00:00Z"}])
def test_a_parked_item_is_not_lost_until_it_is_unparked(root, facts):
    drop(root)
    board(root, {"id": "it-1", **facts})
    assert lost(root) == []
    board(root, {"id": "it-1", "defer_until": "2001-01-01T00:00:00Z"})
    assert lost(root) == ["it-1"]


def test_a_failed_job_start_outlives_the_archiving_of_its_record(root):
    board(root, {"id": "it-1"})
    job(root, **ended("launch failed", "job not started"))
    ls.refresh(root, now=NOW)
    (eph.ledger_dir(root) / "eph-task-abc123.json").unlink()
    ls.refresh(root, now=NOW + 60)
    assert lost(root, NOW + 120) == ["it-1"]
    job(root, name="eph-task-def456", spawned=NOW + 130)
    assert lost(root, NOW + 180) == []
    job(root, name="eph-task-def456", spawned=NOW + 130,
        **ended("report", at=NOW + 190, verdict="done"))
    assert ls.refresh(root, now=NOW + 200)["carried"] == []


# --- a holder's comment --------------------------------------------------------------

def comment(root, tmp_path, body, monkeypatch, actor):
    (tmp_path / "body").write_text(body)
    item = SimpleNamespace(id="it-1")
    monkeypatch.setattr(work_item, "exact", lambda *a: item)
    monkeypatch.setattr(work_item, "_comments", lambda *a: {})
    monkeypatch.setattr(work_item, "comment_verified", lambda *a: True)
    monkeypatch.setenv("SHANTY_AGENT", actor)
    return work_item._command(SimpleNamespace(
        item_action="comment", item="it-1", file=tmp_path / "body", dry_run=False, root=root), None)


@pytest.mark.parametrize("body, actor, solved", [
    ("checked it\nDONE BY HAND: read the page myself", "lead1", True),
    ("parked: waits for the release", "lead1", True),
    ("boss 23:08Z. PARKED: waits for the release", "boss", True),
    ("boss 2026-12-25 23:08Z. DONE BY HAND: read it", "boss", True),
    ("boss 2026-12-25T23:08:24Z: PARKED: later", "boss", True),
    ("boss 2026-12-25, parked: later", "boss", True),
    ("```\ncode\n```\nPARKED: after the block", "lead1", True),
    ("```x``` is code\nPARKED: that was inline", "lead1", True),
    ("we parked the car", "lead1", False),
    ("boss says PARKED: later", "lead1", False),
    ("boss. PARKED: later", "lead1", False),
    ("PARKED:", "lead1", False),
    ("PARKED:  \nthe next line is no reason", "lead1", False),
    ("PARKED: ...", "lead1", False),
    ("```\nPARKED: why\n```", "lead1", False),
    ("~~~text\n```\nPARKED: why\n~~~", "lead1", False),
    ("````\n```\nPARKED: why\n````", "lead1", False),
    ("> PARKED: why", "lead1", False),
    ("    PARKED: why", "lead1", False),
    ("  PARKED: why", "lead1", False),
    ("`PARKED: why`", "lead1", False),
    ("PARKED: a job's report quotes this", "eph-task-abc123", False)])
def test_a_holders_comment_solves_it_until_the_next_failed_start(
        root, tmp_path, monkeypatch, body, actor, solved):
    drop(root)
    board(root, {"id": "it-1"})
    assert comment(root, tmp_path, body, monkeypatch, actor)["comment"] == "verified"
    assert lost(root) == ([] if solved else ["it-1"])
    drop(root, at=time.time() + 60, n=2)
    board(root, {"id": "it-1"}, at=time.time() + 90)
    assert lost(root, time.time() + 120) == ["it-1"]


# --- UNKNOWN is shown, never zero -------------------------------------------------------

@pytest.mark.parametrize("where", ["queue/q-00000000000a.json", "queue/dropped/q-00000000000a.json",
                                   "eph-task-bad111.json", "lost-starts/board.json",
                                   "lost-starts/latest.json"])
def test_an_unreadable_record_is_counted_as_unknown(root, where):
    path = eph.ledger_dir(root) / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{torn")
    result = ls.evaluate(root, now=NOW)
    assert len(result["unknown"]) == 1
    assert "UNKNOWN: 1 record(s) did not read" in "\n".join(ls.render(result))
    assert "st_eph_lost_start_unknown_records 1\n" in ls.metrics(root, now=NOW)


def test_a_readable_store_reports_no_unknown_and_a_missing_pool_reports_nothing(root, tmp_path):
    text = ls.metrics(root, now=NOW)
    assert "st_eph_lost_start_unknown_records 0\n" in text
    assert f"st_eph_lost_start_evaluated_timestamp_seconds {NOW:.0f}\n" in text
    assert ls.metrics(tmp_path / "none", now=NOW) == ""


def test_a_failed_evaluation_publishes_no_zero(root, monkeypatch):
    monkeypatch.setattr(ls, "evaluate", lambda *a, **k: 1 / 0)
    assert ls.metrics(root, now=NOW) == "# lost starts UNKNOWN (ZeroDivisionError)\n"


def test_a_failed_peer_read_names_the_hosts_unknown_and_keeps_the_local_result(root, monkeypatch):
    from shantytown import config
    board(root, {"id": "it-1"})
    drop(root)
    monkeypatch.setattr(config, "load_or_default", lambda _root: 1 / 0)
    result = ls.evaluate(root, now=NOW)
    assert [row["item"] for row in result["lost"]] == ["it-1"]
    assert "jobs on other host(s) UNKNOWN: every peer (ZeroDivisionError)" in ls.render(result)


def test_work_on_another_host_solves_it(root, monkeypatch):
    from shantytown import config, peer_items
    board(root, {"id": "it-1"})
    drop(root)
    monkeypatch.setattr(config, "load_or_default",
                        lambda _root: (SimpleNamespace(host_peers={"h2": object()}), None))
    live, ended_there = [("h2", {"item": "it-1", "members": []})], [("h2", {"item": "it-1", "ended_at": NOW - 60})]
    for census in ((live, [], [], []), ([], ended_there, [], [])):
        monkeypatch.setattr(peer_items, "cached_census", lambda *a, _census=census, **k: _census)
        assert lost(root) == []
    monkeypatch.setattr(peer_items, "cached_census", lambda *a, **k: ([], [], ["h2 (no census)"], []))
    assert lost(root) == ["it-1"]


# --- silent priority work ------------------------------------------------------------------

def silent(root, now=NOW):
    result = ls.evaluate(root, now=now)
    return ([r["item"] for r in result["silent"]], [r["item"] for r in result["silent_unread"]])


def test_silent_priority_work_needs_every_condition(root):
    row = {"labels": ["operator-directive"]}
    board(root, {"id": "quiet", **row}, {"id": "child", "parent": "p", "dependency_count": 1, **row},
          {"id": "p2", **row, "priority": 2}, {"id": "plain"}, {"id": "epic", "issue_type": "epic", **row},
          {"id": "started", "status": "in_progress", **row}, {"id": "blocked", "status": "blocked", **row},
          {"id": "maybe", "dependency_count": 2, "parent": "p", **row},
          {"id": "live", **row}, {"id": "recent", **row}, {"id": "old", **row})
    job(root, "live")
    job(root, "recent", "eph-task-aaa111", spawned=NOW - 9 * HOUR,
        **ended("report", at=NOW - 3 * HOUR, verdict="done"))
    job(root, "old", "eph-task-bbb222", spawned=NOW - 9 * HOUR,
        **ended("report", at=NOW - 5 * HOUR, verdict="done"))
    assert silent(root) == (["child", "old", "quiet"], ["maybe"])
    text = ls.metrics(root, now=NOW)
    assert 'st_eph_silent_priority_items{priority="0"} 3\n' in text
    assert "st_eph_silent_priority_unread 1\n" in text


def test_silent_priority_resolves_only_blocking_links_at_board_refresh(root, monkeypatch):
    from subprocess import CompletedProcess
    from shantytown.sd import SdTracker

    links = {"held": ("blocks", "open"), "released": ("blocks", "closed"),
             "child": ("parent-child", "open"), "relation": ("relates-to", "open"),
             "missing": ("blocks", "tombstone"), "unknown": ("blocks", None)}
    base = dict(status="open", priority=1, labels=["directive"], dependency_count=1)
    rows = [dict(base, id=item) for item in links] + [dict(base, id="parent", parent="p")]
    details = [dict(base, id=item, dependencies=[
        dict(id="target", dependency_type=kind, status=status)])
        for item, (kind, status) in links.items()]
    calls = []
    def read(*args):
        calls.append(args)
        return CompletedProcess(args, 0, json.dumps(details))

    tracker = SdTracker()
    monkeypatch.setattr(tracker, "_bd", read)
    ls.save_board(root, rows, now=NOW, tracker=tracker)
    for _ in range(2):
        assert silent(root) == (["child", "parent", "relation", "released"], ["missing", "unknown"])
    assert calls == [("show", *sorted(links), "--comments-limit", "0", "--json")]


def test_incomplete_or_failed_blocker_batch_never_reuses_a_clear_answer(root):
    row = dict(id="pending", status="open", priority=0, labels=["directive"], dependency_count=1)
    clear = dict(row, dependencies=[dict(id="other", dependency_type="blocks", status="closed")])
    def failed(ids):
        raise TimeoutError

    tracker = SimpleNamespace(board_dependencies=lambda ids: [clear])
    ls.save_board(root, [row], now=NOW, tracker=tracker)
    assert silent(root) == (["pending"], [])
    for read in (failed, lambda ids: [], lambda ids: [dict(clear, dependencies=[])],
                 lambda ids: [clear, clear], lambda ids: [dict(clear, dependencies=[{}])]):
        tracker.board_dependencies = read
        ls.save_board(root, [row], now=NOW, tracker=tracker)
        assert silent(root) == ([], ["pending"])


def test_board_refresh_caps_the_single_detail_read(root):
    calls = []
    rows = [dict(id=f"item-{i}", status="open", priority=0, labels=["directive"],
                 dependency_count=1) for i in range(130)]
    ls.save_board(root, rows, now=NOW, tracker=SimpleNamespace(board_dependencies=calls.append))
    assert len(calls) == 1 and len(calls[0]) == 125
    assert len(silent(root)[1]) == 130


def test_a_stale_listing_gives_no_silent_count(root):
    board(root, {"id": "quiet", "labels": ["directive"]}, at=NOW - 2 * HOUR)
    assert ls.evaluate(root, now=NOW)["silent"] is None
    assert "st_eph_silent" not in ls.metrics(root, now=NOW)


# --- every stop, one line each, and no loop ------------------------------------------------

def test_a_notice_comes_at_every_stop_but_not_at_the_one_that_answers_it(root):
    board(root, {"id": "it-1"}, {"id": "it-2"})
    drop(root)
    drop(root, "it-2", n=2, requester="other")
    ls.refresh(root, now=NOW)
    def stops(who, admin):
        out = []
        for i in range(4):
            out.append(ls.at_stop(root, who, administrator=admin, now=NOW + i)[0])
            if out[-1]:
                ls.told(root, who, now=NOW + i)
        return out
    first, answer, again, answer2 = stops("lead1", False)
    assert first == again and answer == answer2 == ""
    assert [len(re.findall(rf"^{i}  LOST START", first, re.M)) for i in ("it-1", "it-2")] == [1, 0]
    text = stops("boss", True)[0]
    assert [len(re.findall(rf"^{i}  LOST START", text, re.M)) for i in ("it-1", "it-2")] == [1, 1]
    assert stops("nobody", False) == [""] * 4
    assert ls.at_stop(root, "eph-task-abc123", administrator=False, now=NOW) == ("", "")


@pytest.mark.parametrize("later, quiet", [(ls.ANSWER_S - 1, True), (ls.ANSWER_S + 1, False)])
def test_a_notice_excuses_only_a_stop_that_follows_it_soon(root, later, quiet):
    """An agent that worked for an hour since then is not answering the old notice."""
    board(root, {"id": "it-1"})
    drop(root)
    ls.refresh(root, now=NOW)
    ls.told(root, "lead1", now=NOW)
    text, _unread = ls.at_stop(root, "lead1", administrator=False, now=NOW + later)
    assert (text == "") is quiet


def test_the_first_day_is_one_line_of_counts_and_the_newest_five_urgent_ones(root):
    """Dozens of old cases, silent items and an unreadable record: seven lines in all."""
    rows = [(f"it-{n}", n % 4) for n in range(23)]
    board(root, *({"id": i, "priority": p} for i, p in rows),
          *({"id": f"quiet-{n}", "labels": ["directive"]} for n in range(19)))
    for n, (item, _p) in enumerate(rows):
        drop(root, item, n=n, at=NOW - (n + 1) * HOUR)
    (eph.ledger_dir(root) / "eph-task-bad111.json").write_text("{torn")
    ls.refresh(root, now=NOW)
    text, _unread = ls.notice(root, "boss", administrator=True, now=NOW)
    head, *named, last = text.splitlines()
    assert "23 (P0 6, P1 6, P2 6, P3 5); 19 silent" in head and "`st agent spawn --list`" in head
    assert [line.split()[0] for line in named] == ["it-0", "it-1", "it-4", "it-5", "it-8"]
    assert last.startswith("lost starts UNKNOWN: 1 record(s)")
    assert len(ls.render(ls.evaluate(root, now=NOW))) >= 23 + 19


def test_a_line_break_in_free_text_does_not_add_a_line(root, monkeypatch):
    rows = [f"it-{n}" for n in range(6)]
    board(root, *({"id": i} for i in rows))
    for n, item in enumerate(rows):
        drop(root, item, n=n, reason="launch refused:\nno\r\nroom",
             despite_blocker="first\nsecond\r\nthird\u2028fourth", tags="a\nb")
    drop(root, "it-0", n=9, id="q-\ntorn", dropped_at=None)
    ls.refresh(root, now=NOW)
    text, _aside = ls.notice(root, "boss", administrator=True, now=NOW)
    assert len(text.splitlines()) == 7
    assert "--despite-blocker 'first second third fourth'" in text
    monkeypatch.setattr(ls, "_peers", lambda *a: ([], [], ["h2 (no\ncensus)"]))
    shown = ls.render(ls.evaluate(root, now=NOW))
    assert "jobs on other host(s) UNKNOWN: h2 (no census)" in shown
    assert all(len(line.splitlines()) == 1 for line in shown)


def _haul_stop(root, monkeypatch, capsys, who="lead1"):
    monkeypatch.setattr(stop_event, "_haul", lambda *a, **k: 0)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    reg = stop_event.FilesRegistry(root / "crew")
    assert stop_event._dispatch("haul", reg, None, None, who, root) == 0
    return capsys.readouterr()


@pytest.mark.parametrize("held", ["hold", "stop", "ceiling"])
def test_a_held_or_paused_lead_is_not_blocked(root, monkeypatch, capsys, held):
    from shantytown import agent_hold, session_budget
    from shantytown.stopped import FilesStops
    board(root, {"id": "it-1"}, at=time.time())
    drop(root)
    ls.refresh(root)
    with monkeypatch.context() as during:
        if held == "ceiling":
            during.setattr(session_budget, "gate", lambda *a: (None, None, object()))
            during.setattr(session_budget, "already_reported", lambda *a: True)
        else:
            (FilesStops(root / "stopped") if held == "stop" else agent_hold.store(root)).record(
                "lead1", NOW)
        assert _haul_stop(root, during, capsys).out == ""
    if held != "ceiling":
        (FilesStops(root / "stopped") if held == "stop" else agent_hold.store(root)).forget("lead1")
    # Nothing was shown, so the first stop after the hold is not taken for an answer.
    assert "it-1  LOST START" in json.loads(_haul_stop(root, monkeypatch, capsys).out)["reason"]


@pytest.mark.parametrize("where", ["eph-task-bad111.json", "lost-starts/board.json",
                                   "lost-starts/latest.json"])
def test_an_unreadable_record_alone_never_blocks_a_stop(root, monkeypatch, capsys, where):
    """Shown at each stop, and no turn of an agent can repair it."""
    ls.refresh(root, now=NOW)
    (eph.ledger_dir(root) / where).write_text("{torn")
    if where != "lost-starts/latest.json":
        ls.refresh(root, now=NOW)
    inp = stop_policy.Inputs(me="boss", role="administrator")
    for _ in range(3):
        after = stop_policy._with_lost_starts(
            root, "boss", inp, stop_policy.Verdict(False, "", stop_policy.BY_NOTHING))
        assert not after.block and after.by == stop_policy.BY_NOTHING
        assert after.reason.startswith("lost starts UNKNOWN: 1 record(s)")
        got = _haul_stop(root, monkeypatch, capsys)
        assert got.out == "" and "lost starts UNKNOWN: 1 record(s)" in got.err
    assert "st_eph_lost_start_unknown_records 1\n" in ls.metrics(root, now=NOW)


@pytest.mark.parametrize("listing", ["missing", "torn", "too old", "not the sweep owner", "incomplete"])
def test_a_lost_start_whose_item_state_is_not_known_is_shown_and_never_blocks(
        root, monkeypatch, capsys, listing):
    """Its item was closed since. Without a fresh listing st cannot know, and held each stop."""
    now = time.time()
    path = ls.directory(root) / "board.json"
    drop(root, at=now - 5 * HOUR)
    if listing == "torn":
        path.parent.mkdir()
        path.write_text("{torn")
    elif listing == "too old":          # it still has the item, open as it was then
        board(root, {"id": "it-1"}, at=now - ls.BOARD_STALE_S - 60)
    elif listing == "not the sweep owner":     # nothing here has written it since before the drop
        board(root, {"id": "it-9"}, at=now - 9 * HOUR)
    elif listing == "incomplete":
        board(root, {"id": "it-9"}, at=now - 60)
    text = ls.metrics(root, now=now)
    why = "not-reached" if listing == "incomplete" else "board-old"
    assert 'st_eph_lost_starts{priority="0",reason="approved-head"} 0\n' in text
    assert f'st_eph_unreadable_starts{{priority="0",reason="{why}"}} 1\n' in text
    (line, *_rest) = ls.render(ls.evaluate(root, now=now))
    assert line.startswith("it-1  CANNOT BE READ  P0") and "[item state UNKNOWN: " in line
    said = "job starts whose item cannot be read: 1 (P0 1)"
    for _ in range(3):
        after = stop_policy._with_lost_starts(
            root, "boss", stop_policy.Inputs(me="boss", role="administrator"),
            stop_policy.Verdict(False, "", stop_policy.BY_NOTHING))
        assert not after.block and after.by == stop_policy.BY_NOTHING and said in after.reason
        got = _haul_stop(root, monkeypatch, capsys)
        assert got.out == "" and said in got.err
    # The same start does hold a stop once a fresh listing shows its item open.
    board(root, {"id": "it-1"}, at=now)
    assert "it-1  LOST START" in json.loads(_haul_stop(root, monkeypatch, capsys).out)["reason"]


def test_an_old_listing_does_not_make_an_unread_merge_block_either(root):
    drop(root, job="review", head=HEAD, reason="queue age limit: waited 24h")
    board(root, {"id": "it-9"}, at=NOW - 2 * HOUR)
    ls.refresh(root, now=NOW)
    text, aside = ls.notice(root, "boss", administrator=True, now=NOW)
    assert text == "" and "item cannot be read: 1 (P0 1)" in aside
    board(root, {"id": "it-1", "status": "closed"})
    assert "merged without review" in ls.notice(root, "boss", administrator=True, now=NOW)[0]


def test_a_lead_is_blocked_at_the_stop_and_let_go_at_the_next(root, monkeypatch, capsys):
    board(root, {"id": "it-1"}, at=time.time())
    drop(root)
    ls.refresh(root)
    out = json.loads(_haul_stop(root, monkeypatch, capsys).out)
    assert out["decision"] == "block" and "it-1  LOST START" in out["reason"]
    assert _haul_stop(root, monkeypatch, capsys).out == ""


def test_the_administrators_quiet_stop_becomes_a_block_and_a_stand_down_stays_quiet(root):
    board(root, {"id": "it-1"}, at=time.time())
    drop(root)
    ls.refresh(root)
    inp = stop_policy.Inputs(me="boss", role="administrator")
    def after(verdict):
        return stop_policy._with_lost_starts(root, "boss", inp, verdict)
    down = after(stop_policy.Verdict(False, "stood down", stop_policy.BY_STOOD_DOWN))
    assert not down.block and "it-1  LOST START" in down.reason
    told = after(stop_policy.Verdict(False, "", stop_policy.BY_NOTHING))
    assert told.block and told.by == stop_policy.BY_LOST_START
    assert not after(stop_policy.Verdict(False, "", stop_policy.BY_NOTHING)).block
    both = after(stop_policy.Verdict(True, "2 events", stop_policy.BY_EVENTS))
    assert both.by == stop_policy.BY_EVENTS and both.reason.startswith("2 events\n\nLOST STARTS")


# --- the places that carry it ----------------------------------------------------------------

def test_list_puts_lost_starts_first(root, capsys):
    job(root, "it-5", deadline=None, max_turns=5)
    board(root, {"id": "it-1"}, at=time.time())
    drop(root)
    drop(root, "it-2", n=2)
    assert cli.main(["--root", str(root), "agent", "spawn", "--list"]) == cli.OK
    first, second, *_ = capsys.readouterr().out.splitlines()
    assert first.startswith("  it-1  LOST START  P0") and "start again: st agent spawn" in first
    # Nobody knows whether that item is finished, so the command does not stand alone.
    assert second.startswith("  it-2  CANNOT BE READ  P0") and "LOST" not in second
    assert "read the item first; if it still needs this, start again: st agent spawn" in second


def test_a_failed_evaluation_says_unknown_and_still_lists_the_jobs(root, monkeypatch, capsys):
    job(root, "it-5", deadline=None, max_turns=5)
    monkeypatch.setattr(ls, "evaluate", lambda *a, **k: 1 / 0)
    assert cli.main(["--root", str(root), "agent", "spawn", "--list"]) == cli.OK
    out = capsys.readouterr().out
    assert "lost starts UNKNOWN: evaluation failed (ZeroDivisionError)" in out
    assert "eph-task-abc123" in out


def test_the_seed_sweep_keeps_its_listing_and_a_failed_copy_costs_nothing(root):
    rows = [{"id": "it-1", "status": "open", "priority": 1, "title": "t", "created_at": "2026-01-01T00:00:00Z"}]
    def sweep(listed):
        return NewSeedNotifier(root, None, None, push=lambda *a: "boss", rows=lambda: rows,
                               directive_reader=lambda r: {}, listed=listed).sweep()
    sweep(lambda _rows, tracker: 1 / 0)
    assert (root / "notify" / "new-seeds.json").exists()
    sweep(lambda listed, tracker: ls.save_board(root, listed, now=NOW, tracker=tracker))
    assert ls._board(root, [])[1] == {"it-1": {"status": "open", "priority": 1, "title": "t"}}


def test_the_tend_metrics_push_carries_them_without_an_item_name(root, monkeypatch):
    drop(root)
    board(root, {"id": "it-1", "title": "private words"})
    bodies = {}
    monkeypatch.setattr(governor_metrics, "_push",
                        lambda url, name, instance, body, **k: bodies.update({name: body}))
    governor_metrics.publish(root, [], url="http://gateway", instance="h", now=NOW, env={})
    body = bodies[governor_metrics.JOB]
    assert 'st_eph_lost_starts{priority="0",reason="approved-head"} 1\n' in body
    assert "it-1" not in body and "private words" not in body


def test_exact_read_removes_closed_task_without_a_listing(root):
    drop(root)
    (root / "items").mkdir()
    (root / "items/it-1.json").write_text('{"status":"closed"}')
    assert ls.evaluate(root, now=NOW, reads=1)["lost"] == []


def test_exact_read_failure_keeps_missing_task_unknown(root):
    drop(root)
    board(root, {"id": "it-9"})
    result = ls.evaluate(root, now=NOW, reads=1)
    (row,) = result["unreadable"]
    assert row["unread"] == "read-failed"
    assert "[item state UNKNOWN: the last read failed]" in ls.line(row, NOW)
    assert result["items_unread"] == 0          # it was read, and the read failed


def test_exact_reads_only_for_distinct_uncovered_candidates(root, monkeypatch):
    for n in range(1, 6):
        drop(root, f"it-{n}", n=n)
    drop(root, "it-1", n=6)
    job(root, "it-2")
    board(root, {"id": "it-3"}, {"id": "it-9"})
    ls.note_comment(root, "it-4", "PARKED: later", actor="lead1", now=NOW - HOUR)
    reads = []

    def exact(tracker, item):
        reads.append(item)
        return SimpleNamespace(id=item, status="in_progress", priority=1)

    monkeypatch.setattr(work_item, "exact", exact)
    rows = ls.evaluate(root, now=NOW, reads=20)["lost"]
    assert sorted(reads) == ["it-1", "it-5"]
    assert {r["item"]: r["state"] for r in rows} == dict.fromkeys(
        ["it-1", "it-3", "it-5"], "open")


# --- the limit on exact reads ----------------------------------------------------------------

@pytest.fixture
def exact_reads(monkeypatch):
    """Every exact item read, answered with `answers[item]`, by default an open item."""
    calls, answers = [], {}

    def exact(tracker, item):
        calls.append(item)
        return SimpleNamespace(id=item, status=answers.get(item, "in_progress"), priority=1)
    monkeypatch.setattr(work_item, "exact", exact)
    return SimpleNamespace(calls=calls, answers=answers)


def tend(root, now=NOW):
    """The judgement of one tend pass, the only one that reads by itself."""
    return stranded_starts.evaluate(root, now=now, keep=True, run=lambda *a, **k: 1 / 0)


def test_fifty_missing_items_cost_twenty_reads_a_pass_and_all_are_read_after_three(root, exact_reads):
    items = [f"it-{n}" for n in range(50)]
    for n, item in enumerate(items):
        drop(root, item, n=n, reason="launch refused: no room")
    board(root, {"id": "it-99"})
    left = []
    for turn in range(3):
        before = len(exact_reads.calls)
        result = tend(root, NOW + 60 * turn)
        assert len(exact_reads.calls) - before == 20
        left.append((result["items_unread"],
                     sum(row["state"] == "unknown" for row in result["tickets"])))
    assert left == [(30, 30), (10, 10), (0, 0)]
    assert set(exact_reads.calls) == set(items)
    # The third pass had ten turns over: they went to the items read longest ago.
    assert set(exact_reads.calls[50:]) <= set(exact_reads.calls[:20])


def test_items_not_read_yet_are_counted_where_people_look(root, exact_reads):
    for n in range(21):
        drop(root, f"it-{n}", n=n)
    tend(root)
    assert "1 item(s) not read yet, state UNKNOWN" in "\n".join(ls.render(ls.evaluate(root, now=NOW)))
    assert "st_eph_lost_start_unread_items 1\n" in ls.metrics(root, now=NOW)


def test_equal_read_times_favor_the_oldest_start_before_item_name(root, exact_reads):
    drop(root, "it-0", n=0, at=NOW - HOUR)
    drop(root, "it-1", n=1, at=NOW - 2 * HOUR, priority=2)
    ls.evaluate(root, now=NOW, reads=1)
    assert exact_reads.calls == ["it-1"]


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0)])
def test_slow_reads_end_together_at_the_time_limit_and_the_rest_come_first_next(
        root, monkeypatch, order):
    import threading
    tickets = [drop(root, f"it-{n}", n=n) for n in order]
    # Directory iteration need not follow creation order. Exercise both orders everywhere.
    kept = eph.kept_tickets
    def ordered(*args, **kwargs):
        rows = kept(*args, **kwargs)
        return {t["id"]: rows[t["id"]] for t in tickets}
    monkeypatch.setattr(eph, "kept_tickets", ordered)
    calls = []
    entered, release = threading.Event(), threading.Event()
    began = None

    def exact(tracker, item):
        nonlocal began
        calls.append(item)
        began = time.monotonic()
        entered.set()
        release.wait(20)
        raise TimeoutError

    # Tracker setup can take the entire budget. Start both the deadline
    # clock and the real timed join only once the first read is in flight.
    readers = []

    class Reader(threading.Thread):
        def start(self):
            super().start()
            readers.append(self)
            assert entered.wait(10)

    def elapsed():
        return 0.0 if began is None else time.monotonic() - began

    with monkeypatch.context() as patch:
        patch.setattr(work_item, "exact", exact)
        patch.setattr(ls, "ITEM_READS_SECONDS", 0.2)
        patch.setattr(ls, "time", SimpleNamespace(monotonic=elapsed, time=time.time))
        patch.setattr(threading, "Thread", Reader)
        try:
            result = ls.evaluate(root, now=NOW, reads=20)
            took = elapsed()
        finally:
            release.set()
            for reader in readers:
                reader.join(5)
                assert not reader.is_alive()
        assert 0.2 <= took < 5 and calls == ["it-0"]
    assert {row["item"]: row["unread"] for row in result["unreadable"]} == {
        "it-0": "read-failed", "it-1": "board-old", "it-2": "board-old"}
    assert result["items_unread"] == 2                     # the slow one had its turn
    monkeypatch.setattr(work_item, "exact", lambda _t, item: calls.append(item) or 1 / 0)
    ls.evaluate(root, now=NOW + 60, reads=2)
    assert sorted(calls[1:]) == ["it-1", "it-2"]


def test_no_stop_hook_metric_or_plain_list_reads_an_item(root, exact_reads, monkeypatch, capsys):
    now = time.time()
    drop(root, at=now - 5 * HOUR)
    tend(root, now - 7 * 60)
    drop(root, "it-2", at=now - 60, n=2)
    assert exact_reads.calls == ["it-1"]
    out = json.loads(_haul_stop(root, monkeypatch, capsys).out)
    # The state is the saved one, with its age. The start since then has none yet.
    assert "it-1  LOST START  P1" in out["reason"]
    assert "Item states from the last tend pass, 7m ago" in out["reason"]
    after = stop_policy._with_lost_starts(
        root, "boss", stop_policy.Inputs(me="boss", role="administrator"),
        stop_policy.Verdict(False, "", stop_policy.BY_NOTHING))
    assert after.block and "last tend pass, 7m ago" in after.reason
    ls.metrics(root, now=now)
    assert cli.main(["--root", str(root), "agent", "spawn", "--list"]) == cli.OK
    assert "it-2  CANNOT BE READ" in capsys.readouterr().out
    assert exact_reads.calls == ["it-1"]


def test_a_saved_state_is_not_used_for_ever(root, exact_reads):
    drop(root)
    tend(root)
    for later, group in ((ls.BOARD_STALE_S - 1, "lost"), (ls.BOARD_STALE_S + 1, "unreadable")):
        assert [r["item"] for r in ls.evaluate(root, now=NOW + later)[group]] == ["it-1"]


def test_a_newer_refusal_invalidates_an_unexpired_closure(root, exact_reads):
    exact_reads.answers["it-1"] = "closed"
    drop(root)
    for later in (0, 60, 5 * HOUR):
        assert tend(root, NOW + later)["lost"] == 0
    assert exact_reads.calls == ["it-1"]
    exact_reads.answers["it-1"] = "in_progress"            # reopened, and refused again
    drop(root, at=NOW + 5 * HOUR, n=2)
    assert tend(root, NOW + 5 * HOUR)["lost"] == 1
    assert exact_reads.calls == ["it-1", "it-1"]


@pytest.mark.parametrize("lost_update", [False, True])
def test_listing_reopens_one_item_during_another_read(root, exact_reads, monkeypatch, lost_update):
    drop(root, reason="no room")
    exact_reads.answers["it-1"] = "closed"
    tend(root)
    path = ls.directory(root) / "item-reads.json"
    stale = path.read_bytes()
    drop(root, "it-2", n=2, reason="no room")
    exact_reads.answers["it-1"] = "in_progress"
    read = ls._read_items

    def concurrent_listing(root, items):
        assert items == ["it-2"]
        board(root, {"id": "it-1"}, at=NOW + 120)
        return read(root, items)

    with monkeypatch.context() as patch:
        patch.setattr(ls, "_read_items", concurrent_listing)
        tend(root, NOW + 60)
    later = NOW + 121 + ls.BOARD_STALE_S
    if lost_update:
        # Simulate an unlocked writer restoring the snapshot despite the reopening.
        path.write_bytes(stale)
        later = NOW + 6 * HOUR
        assert "it-1" in [r["item"] for r in ls.evaluate(root, now=later)["unreadable"]]
    result = tend(root, later)
    assert exact_reads.calls.count("it-1") == 2
    assert result["lost"] == 2


def test_newer_listing_wins_over_an_in_flight_closure(root, monkeypatch):
    drop(root, reason="no room")

    def late_closure(root, items):
        board(root, {"id": "it-1"}, at=NOW + 60)
        return {"it-1": {"status": "closed"}}

    monkeypatch.setattr(ls, "_read_items", late_closure)
    tend(root)
    assert owed(root, NOW + 61 + ls.BOARD_STALE_S) == ["it-1"]


def test_two_hundred_closures_refresh_in_bounded_hourly_batches(root, exact_reads):
    items = [f"it-{n}" for n in range(200)]
    for n, item in enumerate(items):
        drop(root, item, n=n, reason="no room")
    exact_reads.answers.update(dict.fromkeys(items, "closed"))
    counts = []
    for hour in range(7):
        before = len(exact_reads.calls)
        for minute in range(10):
            result = tend(root, NOW + hour * HOUR + minute * 60)
            assert result["items_unread"] == (180 - minute * 20 if hour == 0 else 0)
        counts.append(len(exact_reads.calls) - before)
    assert counts == [200, 0, 0, 0, 0, 0, 200]
    assert exact_reads.calls[:200] == exact_reads.calls[200:]


# --- a closure is read again before it expires --------------------------------------------------

TTL, AHEAD = 6 * HOUR, 15 * 60


def pushed(root, monkeypatch, now):
    """The real governor push at `now`: (lost P0 starts, unread items, the whole body)."""
    bodies = {}
    with monkeypatch.context() as patch:
        patch.setattr(governor_metrics, "_push",
                      lambda url, name, instance, body, **k: bodies.update({name: body}))
        assert governor_metrics.publish(root, [], url="http://gateway", instance="h",
                                        now=now, env={}) == governor_metrics.OK
    body = bodies[governor_metrics.JOB]
    count = sum(int(n) for n in re.findall(
        r'st_eph_lost_starts\{priority="0",reason="[^"]+"\} (\d+)', body))
    return count, int(re.search(r"st_eph_lost_start_unread_items (\d+)", body)[1]), body


def test_a_closure_that_would_expire_between_the_reap_and_the_push_is_never_urgent(
        root, exact_reads, monkeypatch):
    """The reap reads, the push of the same pass comes later, and the closure ran out in
    between: finished work was published as an urgent lost start until the next pass."""
    items = [f"it-{n}" for n in range(15)]
    for n, item in enumerate(items):
        drop(root, item, n=n, reason="no room")
    exact_reads.answers.update(dict.fromkeys(items, "closed"))
    # Passes every 5 minutes, each with its push 40 seconds after its reap. The phase puts
    # one reap 20 seconds before the expiry and its push 20 seconds after.
    tend(root)
    for reap in range(int(NOW) + TTL - 20 - 5 * 300, int(NOW) + 2 * TTL + 600, 300):
        tend(root, reap)
        assert pushed(root, monkeypatch, reap + 40)[:2] == (0, 0)
        # Between two passes the Stop hooks and the list use the same evidence.
        assert ls.evaluate(root, now=reap + 299)["lost"] == []
    assert {item: exact_reads.calls.count(item) for item in items} == dict.fromkeys(items, 3)


def test_a_closure_is_read_once_when_due_and_not_before(root, exact_reads):
    exact_reads.answers["it-1"] = "closed"
    drop(root)
    tend(root)
    tend(root, NOW + TTL - AHEAD - 1)
    assert exact_reads.calls == ["it-1"]
    for later in (0, 60, 300):
        assert tend(root, NOW + TTL - AHEAD + later)["lost"] == 0
    assert exact_reads.calls == ["it-1", "it-1"]


def test_an_unreachable_tracker_keeps_a_closure_until_it_expires_and_no_longer(
        root, exact_reads, monkeypatch):
    exact_reads.answers["it-1"] = "closed"
    drop(root)
    tend(root)
    with monkeypatch.context() as down:
        down.setattr(work_item, "exact", lambda *_: 1 / 0)
        for later in (TTL - AHEAD, TTL - 1):
            assert tend(root, NOW + later)["lost"] == 0
            assert pushed(root, monkeypatch, NOW + later)[0] == 0
        # The failed reads did not extend it: from here on nobody knows, and it says so.
        # But nobody knows that it was lost either, and the last read was no "not reached".
        for later in (TTL, TTL + 40):
            assert pushed(root, monkeypatch, NOW + later)[:2] == (0, 0)
            (row,) = ls.evaluate(root, now=NOW + later)["unreadable"]
            assert (row["unread"], row["priority"]) == ("read-failed", 1)     # as it was read
            assert tend(root, NOW + later)["unreadable_starts"] == 1
    tend(root, NOW + TTL + 300)
    assert pushed(root, monkeypatch, NOW + TTL + 340)[:2] == (0, 0)


def test_an_item_reopened_since_is_found_by_the_early_read(root, exact_reads, monkeypatch):
    monkeypatch.setattr(work_item, "exact", lambda _t, item: SimpleNamespace(
        id=item, status=exact_reads.answers[item], priority=0))
    exact_reads.answers["it-1"] = "closed"
    drop(root)
    tend(root)
    exact_reads.answers["it-1"] = "open"
    tend(root, NOW + TTL - AHEAD)
    (row,) = ls.evaluate(root, now=NOW + TTL - AHEAD + 40)["lost"]
    assert (row["state"], row["priority"]) == ("open", 0)
    assert pushed(root, monkeypatch, NOW + TTL - AHEAD + 40)[0] == 1
    job(root, spawned=NOW + TTL)                                # started again: back to zero
    assert pushed(root, monkeypatch, NOW + TTL + 1)[:2] == (0, 0)


def test_a_real_urgent_start_shows_beside_closures_that_are_due(root, exact_reads, monkeypatch):
    for n in range(20):
        drop(root, f"it-{n}", n=n, reason="no room")
        exact_reads.answers[f"it-{n}"] = "closed"
    tend(root)
    due = NOW + TTL - AHEAD
    drop(root, "it-90", n=90, at=due - 60, reason="no room")          # no listing shows it
    drop(root, "it-91", n=91, at=due - 60, reason="no room")
    board(root, {"id": "it-91"}, at=due - 30)
    before = len(exact_reads.calls)
    tend(root, due)
    # The limit of a pass holds, and the item never read before has the first turn.
    assert len(exact_reads.calls) - before == ls.ITEM_READS_PER_PASS
    assert exact_reads.calls[before] == "it-90"
    assert sorted(lost(root, due + 40)) == ["it-90", "it-91"]
    assert pushed(root, monkeypatch, due + 40)[1] == 0


def test_closures_whose_early_read_fails_take_turns(root, exact_reads, monkeypatch):
    for n in range(30):
        drop(root, f"it-{n}", n=n, reason="no room")
        exact_reads.answers[f"it-{n}"] = "closed"
    tend(root)
    tend(root, NOW + 1)
    tried = []
    monkeypatch.setattr(work_item, "exact", lambda _t, item: tried.append(item) or 1 / 0)
    for later in (1, 301):
        assert tend(root, NOW + TTL - AHEAD + later)["lost"] == 0
    assert len(tried) == 40 and len(set(tried)) == 30


def test_a_failed_early_read_does_not_restore_a_closure_a_listing_removed(
        root, exact_reads, monkeypatch):
    exact_reads.answers["it-1"] = "closed"
    drop(root, reason="no room")
    tend(root)
    due = NOW + TTL - AHEAD

    def reopened_meanwhile(root, items):
        assert items == ["it-1"]
        board(root, {"id": "it-1"}, at=due + 5)
        return {"it-1": {}}
    monkeypatch.setattr(ls, "_read_items", reopened_meanwhile)
    tend(root, due)
    assert lost(root, due + 40) == ["it-1"]
    assert owed(root, due + 6 + ls.BOARD_STALE_S) == ["it-1"]


def test_a_newer_refusal_makes_a_failed_read_unknown_although_the_closure_is_due(
        root, exact_reads, monkeypatch):
    exact_reads.answers["it-1"] = "closed"
    drop(root, reason="no room")
    tend(root)
    due = NOW + TTL - AHEAD
    drop(root, n=2, at=due - 60, reason="no room")
    monkeypatch.setattr(work_item, "exact", lambda *_: 1 / 0)
    result = tend(root, due)
    assert (result["lost"], result["unreadable_starts"], result["items_unread"]) == (0, 1, 0)
    assert ls.evaluate(root, now=due)["unreadable"][0]["unread"] == "read-failed"


def test_a_newer_listing_that_shows_a_closed_item_reopens_it(root, exact_reads):
    exact_reads.answers["it-1"] = "closed"
    drop(root)
    tend(root)
    board(root, {"id": "it-1"}, at=NOW - 60)               # listed before that read
    assert lost(root) == []
    board(root, {"id": "it-1"}, at=NOW + 60)
    assert lost(root, NOW + 120) == ["it-1"]
    exact_reads.answers["it-1"] = "in_progress"
    later = NOW + 120 + ls.BOARD_STALE_S
    board(root, at=later)
    assert tend(root, later)["lost"] == 1
    assert exact_reads.calls == ["it-1", "it-1"]



@pytest.mark.parametrize("how", ["settled", "closed"])
def test_a_failed_job_that_is_over_is_not_carried_for_ever(root, exact_reads, how):
    exact_reads.answers["it-1"] = "closed" if how == "closed" else "in_progress"
    job(root, **ended("launch failed", "job not started"))
    ls.refresh(root, now=NOW)
    (eph.ledger_dir(root) / "eph-task-abc123.json").unlink()        # archived meanwhile
    assert owed(root) == ["it-1"]
    if how == "settled":
        ls.note_comment(root, "it-1", "PARKED: later", actor="lead1", now=NOW)
    for later in (60, 120):
        tend(root, NOW + later)
    assert json.loads((ls.directory(root) / "latest.json").read_text())["carried"] == []
    assert exact_reads.calls == (["it-1"] if how == "closed" else [])


@pytest.mark.parametrize("text", [
    "{torn", '{"it-1": {"at": 1, "tried": "soon", "facts": {"status": "closed"}}}',
    '{"it-1": {"at": 1, "priority_at": "soon", "priority": 0, "facts": {}}}'])
def test_a_torn_record_of_the_reads_is_named_and_repaired(root, exact_reads, text):
    drop(root)
    tend(root)
    (ls.directory(root) / "item-reads.json").write_text(text)
    result = ls.evaluate(root, now=NOW)
    assert result["unknown"] == ["item-reads"] and result["unreadable"][0]["item"] == "it-1"
    tend(root, NOW + 60)
    assert ls.evaluate(root, now=NOW + 60)["unknown"] == []


def test_startup_incident_survives_recovery_but_no_longer_counts_as_lost(root):
    from shantytown import startup_alert
    from shantytown.events import FilesEvents

    board(root, {"id": "it-1", "priority": None})
    rec = job(root, spawned=NOW - 2 * HOUR, startup_incident=True, **ended("launcher died"))
    assert startup_alert.stage(root, rec, "launcher died", NOW - HOUR, crashed=True)
    assert lost(root) == ["it-1"]
    job(root, name="eph-task-def456", spawned=NOW - 60)
    startup_alert.flush(root, None)
    assert lost(root) == []
    incident, = FilesEvents(root / "events").pending("boss")
    assert incident.frm == rec["name"] and "recovery" in incident.detail


def test_crash_quoting_a_holder_refusal_still_counts_as_lost(root):
    board(root, {"id": "it-1"})
    drop(root, startup_incident=True, lost=True,
         reason="launch crashed: PRIVATE 'already has a task job'")
    assert lost(root) == ["it-1"]


# --- what cannot be judged is not lost ------------------------------------------------------

PASS = 12 * 60          # a tend pass really comes about every 12 minutes


def samples(body):
    """(metric, labels) -> value, as a scrape of the push reads it."""
    return {(name, tuple(sorted(re.findall(r'(\w+)="([^"]*)"', labels)))): float(value)
            for name, labels, value in re.findall(r"^(\w+)(?:\{(.*)\})? (\S+)$", body, re.M)}


def groups(root, now):
    """(lost, cannot be read) as published: {priority: number}, without the zeroes."""
    found = ({}, {})
    for (name, labels), value in samples(ls.metrics(root, now=now)).items():
        if value and name in ("st_eph_lost_starts", "st_eph_unreadable_starts"):
            group = found[name == "st_eph_unreadable_starts"]
            priority = dict(labels)["priority"]
            group[priority] = group.get(priority, 0) + int(value)
    return found


def age(root, now, priority, unreadable=False):
    labels = dict(priority=priority, **({"evidence": "unreadable"} if unreadable else {}))
    return samples(ls.metrics(root, now=now))[
        "st_eph_lost_start_oldest_age_seconds", tuple(sorted(labels.items()))]


def save_reads(root, **rows):
    ls._write(root, ls.directory(root) / "item-reads.json",
              {name.replace("_", "-"): row for name, row in rows.items()})


CASES = {
    "listed open": ([{"id": "it-1"}], 300, {}, "lost"),
    "listed blocked": ([{"id": "it-1", "status": "blocked"}], 300, {}, "over"),
    "listed closed": ([{"id": "it-1", "status": "closed"}], 300, {}, "over"),
    "listed without a status": ([{"id": "it-1", "status": None}], 300, {}, "not-reached"),
    "listed with a status nobody knows": (
        [{"id": "it-1", "status": "op"}], 300, {}, "not-reached"),
    "listing incomplete": ([{"id": "it-9"}], 300, {}, "not-reached"),
    "listing old": ([{"id": "it-1"}], HOUR + 1, {}, "board-old"),
    "no listing": (None, 0, {}, "board-old"),
    "read open": (None, 0, {"at": NOW - HOUR, "facts": {"status": "open"}}, "lost"),
    "read open too long ago": (
        None, 0, {"at": NOW - HOUR - 1, "facts": {"status": "open"}}, "board-old"),
    "read open, then not": (
        None, 0, {"at": NOW - 60, "tried": NOW, "facts": {"status": "open"}}, "lost"),
    "read open too long ago, then not": (
        None, 0, {"at": NOW - HOUR - 1, "tried": NOW, "facts": {"status": "open"}}, "read-failed"),
    "read without a status": (None, 0, {"at": NOW, "facts": {"priority": 0}}, "board-old"),
    "read closed": (None, 0, {"at": NOW - 5 * HOUR, "facts": {"status": "closed"}}, "over"),
    "closure ran out": (
        None, 0, {"at": NOW - 6 * HOUR, "facts": {"status": "closed"}}, "board-old"),
    "closure ran out, then not read": (
        None, 0, {"at": NOW - 6 * HOUR, "tried": NOW - 60, "facts": {"status": "closed"}},
        "read-failed"),
    "read failed": ([{"id": "it-9"}], 300, {"at": NOW - 60, "facts": {}}, "read-failed"),
    "read failed long ago": (
        [{"id": "it-9"}], 300, {"at": NOW - HOUR - 1, "facts": {}}, "not-reached"),
}


@pytest.mark.parametrize("kind", ["ticket", "job", "grant", "review"])
@pytest.mark.parametrize("case", CASES)
def test_each_start_is_lost_or_cannot_be_read_and_never_both_or_neither(root, case, kind):
    listing, old, read, expected = CASES[case]
    if listing is not None:
        board(root, *listing, at=NOW - old)
    if read:
        save_reads(root, it_1=read)
    if kind == "job":
        job(root, **ended("launch failed", "x", at=NOW - 7 * HOUR))
    elif kind == "grant":
        grant(root, at=NOW - 7 * HOUR)
    else:
        drop(root, **({"job": "review", "head": HEAD} if kind == "review" else {}))
    if kind == "review" and expected == "over" and "closed" in case:
        expected = "lost"                       # nobody read the change
    result = ls.evaluate(root, now=NOW)
    assert [len(result["lost"]), len(result["unreadable"])] == {
        "lost": [1, 0], "over": [0, 0]}.get(expected, [0, 1])
    assert [r["unread"] for r in result["unreadable"]] == (
        [expected] if expected in ls.UNREAD else [])
    lost_now, unread = groups(root, NOW)
    assert sum(lost_now.values()) + sum(unread.values()) == (expected != "over")
    shown = "\n".join(ls.render(result))
    assert ("LOST START" in shown, "CANNOT BE READ" in shown) == (
        expected == "lost", expected in ls.UNREAD)
    judged = stranded_starts.evaluate(root, now=NOW, run=lambda *a, **k: 1 / 0)
    assert (judged["lost"], judged["unreadable_starts"]) == (
        len(result["lost"]), len(result["unreadable"]))


def test_a_closure_that_ran_out_while_every_read_fails_is_never_lost(
        root, exact_reads, monkeypatch):
    """Old finished work became an urgent lost start, for as long as the reads failed."""
    exact_reads.answers["it-1"] = "closed"
    drop(root, priority=3)
    tend(root)
    monkeypatch.setattr(work_item, "exact", lambda *_: 1 / 0)
    for turn in range(15):
        now = NOW + TTL + turn * PASS
        tend(root, now)
        assert groups(root, now + 40) == ({}, {"1": 1})        # P1 when it was last read
        (row,) = ls.evaluate(root, now=now + 40)["unreadable"]
        assert row["unread"] == "read-failed" and row["at"] == NOW - 7.5 * HOUR
        assert (age(root, now, "1"), age(root, now, "1", True)) == (0, now - row["at"])


@pytest.mark.parametrize("old, reason", [(60, "not-reached"), (2 * HOUR, "board-old")])
def test_an_incomplete_or_old_board_copy_loses_nothing(root, old, reason):
    board(root, {"id": "it-9"}, at=NOW - old)
    for n in range(3):
        drop(root, f"it-{n}", n=n, priority=n)
    assert groups(root, NOW) == ({}, {"0": 1, "1": 1, "2": 1})
    assert {r["unread"] for r in ls.evaluate(root, now=NOW)["unreadable"]} == {reason}


@pytest.mark.parametrize("status, left", [("closed", ({}, {})), ("in_progress", ({"1": 1}, {}))])
def test_a_read_that_works_again_settles_it_at_once_with_the_time_of_the_start(
        root, exact_reads, monkeypatch, status, left):
    drop(root)
    with monkeypatch.context() as down:
        down.setattr(work_item, "exact", lambda *_: 1 / 0)
        for turn in range(3):
            tend(root, NOW + turn * PASS)
        assert groups(root, NOW + 3 * PASS) == ({}, {"0": 1})
    exact_reads.answers["it-1"] = status
    now = NOW + 3 * PASS
    tend(root, now)
    assert groups(root, now) == left
    assert age(root, now, "0", True) == age(root, now, "1", True) == 0
    assert age(root, now, "1") == (now - (NOW - 7.5 * HOUR) if left[0] else 0)


def test_a_start_that_was_lost_shows_beside_twenty_that_cannot_be_read(
        root, monkeypatch, capsys):
    now = time.time()
    monkeypatch.setattr(work_item, "exact", lambda *_: 1 / 0)
    for n in range(20):
        drop(root, f"it-{n}", n=n, at=now - 30 * 24 * HOUR)
    drop(root, "it-90", n=90, at=now - 60)
    board(root, {"id": "it-90"}, at=now)
    tend(root, now)
    assert groups(root, now) == ({"0": 1}, {"0": 20})
    assert (age(root, now, "0"), age(root, now, "0", True)) == (60, 30 * 24 * HOUR)
    text, _unread = ls.notice(root, "boss", administrator=True, now=now)
    head, named = text.splitlines()
    assert "until solved: 1 (P0 1); and 20 (P0 20) whose item cannot be read" in head
    assert named.startswith("it-90  LOST START")
    assert "it-90" in json.loads(_haul_stop(root, monkeypatch, capsys).out)["reason"]


def test_one_failed_read_does_not_make_a_known_loss_unreadable(root, exact_reads, monkeypatch):
    """The failed read erased an answer of five minutes ago. While both states counted as
    lost nobody saw it; now it would end the alert for a start that is known to be lost."""
    drop(root)
    tend(root)
    monkeypatch.setattr(work_item, "exact", lambda *_: 1 / 0)
    for later in (300, HOUR):
        tend(root, NOW + later)
        assert groups(root, NOW + later) == ({"1": 1}, {})
    tend(root, NOW + HOUR + 1)                            # the answer is too old now
    assert groups(root, NOW + HOUR + 1) == ({}, {"1": 1})


def test_a_tracker_that_cannot_be_opened_is_a_failed_read(root, monkeypatch):
    drop(root)
    monkeypatch.setattr(cli, "_raw_tracker", lambda *_: (_ for _ in ()).throw(SystemExit(2)))
    result = ls.evaluate(root, now=NOW, reads=20)
    assert [r["unread"] for r in result["unreadable"]] == ["read-failed"]
    assert result["items_unread"] == 0


def test_the_priority_of_an_unreadable_start_is_the_last_one_known(
        root, exact_reads, monkeypatch):
    def priority(now=NOW):
        (row,) = ls.evaluate(root, now=now)["unreadable"]
        return row["priority"]
    job(root, **ended("launch failed", "x"))
    assert priority() is None and groups(root, NOW) == ({}, {"unknown": 1})    # never P0
    assert "it-1  CANNOT BE READ  P?" in ls.render(ls.evaluate(root, now=NOW))[0]
    drop(root, "it-1", at=NOW - 60, priority=3, enqueued_at=NOW - 120)
    board(root, {"id": "it-1", "priority": 2}, at=NOW - 2 * HOUR)
    assert priority() == 3                          # the ticket is newer than the copy
    board(root, {"id": "it-1", "priority": 2}, at=NOW - 2 * HOUR + 1)
    tend(root)                                      # read as P1
    monkeypatch.setattr(work_item, "exact", lambda *_: 1 / 0)
    for later in (HOUR + 1, 2 * HOUR, 9 * HOUR):
        tend(root, NOW + later)
        assert priority(NOW + later) == 1
    board(root, {"id": "it-1", "priority": 0}, at=NOW + 10 * HOUR)
    assert priority(NOW + 12 * HOUR) == 0


def test_a_lost_review_stays_visible_when_its_item_cannot_be_read(root):
    """A later job replaced the start. Only a closed item makes the review lost, so it was
    in no list at all while nobody could read whether the item is closed."""
    drop(root, job="review", head=HEAD)
    job(root, **ended("report", verdict="done"))
    assert groups(root, NOW) == ({}, {"0": 1})
    assert stranded_starts.evaluate(root, now=NOW)["tickets"] == []       # no start is owed
    board(root, {"id": "it-1"})
    assert groups(root, NOW) == ({}, {})
    board(root, {"id": "it-1", "status": "closed"}, at=NOW - 60)
    assert groups(root, NOW) == ({"0": 1}, {})


def test_only_the_requester_and_the_administrator_are_told_of_an_unreadable_start(root):
    drop(root)
    ls.refresh(root, now=NOW)
    for me, administrator, told in (("lead1", False, True), ("boss", True, True),
                                    ("other", False, False)):
        text, aside = ls.notice(root, me, administrator=administrator, now=NOW)
        assert text == "" and ("cannot be read: 1 (P0 1)" in aside) is told
        assert "lost" not in aside.lower()
    # An evaluation saved by an older st has no second list.
    path = ls.directory(root) / "latest.json"
    saved = json.loads(path.read_text())
    path.write_text(json.dumps({**{k: v for k, v in saved.items() if k != "unreadable"},
                                "lost": saved["unreadable"]}))
    assert "cannot be read: 1 (P0 1)" in ls.notice(root, "lead1", administrator=False, now=NOW)[1]


@pytest.mark.parametrize("priority", [0, 1])
@pytest.mark.parametrize("readable", [True, False])
def test_an_urgent_start_can_alert_at_the_same_minute_whether_or_not_it_can_be_read(
        root, monkeypatch, priority, readable):
    """A rule on the maximum age by priority, above 30 minutes, was the only one that saw an
    urgent start nobody could read. It must still see it, and at the same moment."""
    monkeypatch.setattr(work_item, "exact", lambda *_: 1 / 0)
    drop(root, at=NOW, priority=priority)
    first = {}
    for minute in range(0, 61, 12):                         # the start ends just before a pass
        now = NOW + minute * 60
        board(root, {"id": "it-1" if readable else "it-9", "priority": priority}, at=now)
        tend(root, now)
        oldest = {}
        for (name, labels), value in samples(ls.metrics(root, now=now)).items():
            if name == "st_eph_lost_start_oldest_age_seconds":
                key = dict(labels)
                group = key.get("evidence", "confirmed")
                for who in ("any", group):
                    at = who, key["priority"]
                    oldest[at] = max(oldest.get(at, 0), value)
        for (who, which), value in oldest.items():
            if which == str(priority) and value > 1800:
                first.setdefault(who, minute)
    assert first == {"any": 36, "confirmed" if readable else "unreadable": 36}


def test_every_series_is_published_at_zero_too(root):
    """A rule that keeps the last sample of a day clears only when a zero comes."""
    empty = samples(ls.metrics(root, now=NOW))
    drop(root)
    drop(root, "it-2", n=2, priority=None)
    board(root, {"id": "it-1"})
    assert set(empty) <= set(samples(ls.metrics(root, now=NOW)))
    for p in ls.PRIORITIES:
        assert empty["st_eph_lost_start_oldest_age_seconds",
                     (("evidence", "unreadable"), ("priority", p))] == 0
        # The confirmed series keep their labels: rules join them with the evaluation time.
        assert empty["st_eph_lost_start_oldest_age_seconds", (("priority", p),)] == 0
        assert all(empty["st_eph_unreadable_starts", (("priority", p), ("reason", r))] == 0
                   for r in ls.UNREAD)
