"""A job start that nothing replaced stays visible until it is solved."""
import io
import json
import re
import shlex
from types import SimpleNamespace

import pytest

from shantytown import cli, ephemeral as eph, governor_metrics, lost_starts as ls
from shantytown import stop_event, stop_policy, work_item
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
    assert ls.notice(root, "boss", administrator=True, now=NOW + 60) == ""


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


def test_a_limit_never_teaches_the_override(root):
    drop(root, reason="launch refused: governor: tier is engaged; pass --despite-governor REASON")
    assert "--despite" not in ls.evaluate(root, now=NOW)["lost"][0]["start"]


def test_the_restart_command_is_one_st_accepts_and_keeps_what_the_caller_asked(root):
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


def test_a_start_refused_because_the_work_was_running_lost_nothing(root):
    drop(root, reason="launch refused: it-1 already has a task job on another host: h2 q-1 (live)")
    assert lost(root) == []


@pytest.mark.parametrize("facts", [
    {"status": "deferred"}, {"status": "blocked"}, {"labels": ["parked:later"]},
    {"labels": ["hold"]}, {"defer_until": "2099-01-01T00:00:00Z"}])
def test_a_parked_item_is_not_lost_until_it_is_unparked(root, facts):
    drop(root)
    board(root, {"id": "it-1", **facts})
    assert lost(root) == []
    board(root, {"id": "it-1", "defer_until": "2001-01-01T00:00:00Z"})
    assert lost(root) == ["it-1"]


def test_only_a_listing_taken_after_the_refusal_proves_the_item_closed(root):
    drop(root)
    assert ls.evaluate(root, now=NOW)["lost"][0]["state"] == "unknown"     # no listing at all
    board(root, {"id": "it-9"}, at=NOW - 9 * HOUR)
    (row,) = ls.evaluate(root, now=NOW)["lost"]
    assert row["state"] == "unknown" and "[item state UNKNOWN]" in ls.line(row, NOW)
    board(root, {"id": "it-9"})
    assert lost(root) == []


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
    ("we parked the car", "lead1", False),
    ("PARKED:", "lead1", False),
    ("PARKED: a job's report quotes this", "eph-task-abc123", False)])
def test_a_holders_comment_solves_it_until_the_next_failed_start(
        root, tmp_path, monkeypatch, body, actor, solved):
    drop(root)
    board(root, {"id": "it-1"})
    assert comment(root, tmp_path, body, monkeypatch, actor)["comment"] == "verified"
    assert lost(root) == ([] if solved else ["it-1"])
    import time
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
    drop(root)
    monkeypatch.setattr(config, "load_or_default", lambda _root: 1 / 0)
    result = ls.evaluate(root, now=NOW)
    assert [row["item"] for row in result["lost"]] == ["it-1"]
    assert "jobs on other host(s) UNKNOWN: every peer (ZeroDivisionError)" in ls.render(result)


def test_work_on_another_host_solves_it(root, monkeypatch):
    from shantytown import config, peer_items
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
        return [ls.at_stop(root, who, administrator=admin, now=NOW + i) for i in range(4)]
    first, answer, again, answer2 = stops("lead1", False)
    assert first == again and answer == answer2 == ""
    assert [len(re.findall(rf"^{i}  LOST START", first, re.M)) for i in ("it-1", "it-2")] == [1, 0]
    text = stops("boss", True)[0]
    assert [len(re.findall(rf"^{i}  LOST START", text, re.M)) for i in ("it-1", "it-2")] == [1, 1]
    assert stops("nobody", False) == [""] * 4
    assert ls.at_stop(root, "eph-task-abc123", administrator=False, now=NOW) == ""


def test_many_lost_starts_stay_one_bounded_notice(root):
    items = [f"it-{n}" for n in range(ls.NOTICE_LINES + 5)]
    board(root, *({"id": i} for i in items))
    for n, item in enumerate(items):
        drop(root, item, n=n)
    ls.refresh(root, now=NOW)
    text = ls.notice(root, "boss", administrator=True, now=NOW)
    assert text.count("LOST START  ") == ls.NOTICE_LINES and "+5 more" in text


def test_a_lead_is_blocked_at_the_stop_and_let_go_at_the_next(root, monkeypatch, capsys):
    board(root, {"id": "it-1"})
    drop(root)
    ls.refresh(root)
    monkeypatch.setattr(stop_event, "_haul", lambda *a, **k: 0)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    reg = stop_event.FilesRegistry(root / "crew")
    assert stop_event._dispatch("haul", reg, None, None, "lead1", root) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decision"] == "block" and "it-1  LOST START" in out["reason"]
    assert stop_event._dispatch("haul", reg, None, None, "lead1", root) == 0
    assert capsys.readouterr().out == ""


def test_the_administrators_quiet_stop_becomes_a_block_and_a_stand_down_stays_quiet(root):
    board(root, {"id": "it-1"})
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
    drop(root)
    assert cli.main(["--root", str(root), "agent", "spawn", "--list"]) == cli.OK
    first = capsys.readouterr().out.splitlines()[0]
    assert first.startswith("  it-1  LOST START  P0") and "start again: st agent spawn" in first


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
    sweep(lambda _rows: 1 / 0)
    assert (root / "notify" / "new-seeds.json").exists()
    sweep(lambda listed: ls.save_board(root, listed, now=NOW))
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
