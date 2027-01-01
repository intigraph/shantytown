"""A queued job is lost only for a reason that does not end by itself.

Three states that were gone minutes later each threw waiting jobs away: a done
report that a conflict had overtaken, a red default branch, and an update of st
under a running drain. And a reason known at once is said at once, not after
hours in the queue."""
from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from shantytown import ci_red_notify, cli, governor, recruit, spawn_preflight, task_publication
from shantytown import ephemeral as eph
from shantytown.pr_preflight import GitHubError
from test_ephemeral import BASE, _forge, _st, _task, store  # noqa: F401
from test_launch_survival import quiet  # noqa: F401

HEAD = "a" * 40
BRIEF = "- fix the parser; it's urgent"
SPAWN_API = cli._spawn_api          # the `pull` fixture puts its own in place


@pytest.fixture
def q(quiet, monkeypatch):  # noqa: F811
    """A store whose queue only the test drains, and the messages requesters get."""
    root, panes, launched, kicks = quiet
    notices = []

    def notice(a, ticket, message, *, started=False):
        if not started and message not in notices:
            notices.append(message)
    monkeypatch.setattr(cli, "_spawn_queue_notice", notice)
    return SimpleNamespace(root=root, panes=panes, launched=launched, kicks=kicks, notices=notices)


def _queue(root, item="it-1", **fields):
    ticket = eph.ticket_for(eph.Request("task", item, repo="o/n"), harness="claude",
                            priority=1, requester="boss", now=time.time())
    ticket.update(fields)
    with eph.lock(root):
        eph.enqueue(root, ticket)
    return ticket


def _due(root):
    """The interval has passed."""
    with eph.lock(root):
        for t in eph.tickets(root):
            if t.get("held"):
                eph._put(root, dict(t, not_before=time.time() - 1))


def _one(root):
    (ticket,) = eph.tickets(root)
    return ticket


# --- a done pull request head is refused when it is asked for -------------------------

@pytest.fixture
def pull(q, monkeypatch):
    """One open PR whose head the item's last job reported done."""
    head = subprocess.run(["git", "-C", str(q.root.parent / "fixture-src"), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    q.head = head
    info = {"number": 41, "state": "open", "mergeable": True, "mergeable_state": "blocked",
            "head": {"ref": "wt/x", "sha": head, "repo": {"full_name": "o/n"}},
            "base": {"ref": "main", "repo": {"full_name": "o/n"}}}

    def api(path, *_a, **_k):
        if path == "repos/o/n/pulls/41":
            if info.get("down"):
                raise OSError("no route")
            return info
        if path.startswith(("repos/o/n/pulls/41/", "repos/o/n/issues/41/")):
            return []
        raise RuntimeError("offline fixture")
    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg=None: api)
    monkeypatch.setattr(ci_red_notify, "checks", lambda ev, _api: [])
    monkeypatch.setattr(cli, "_spawn_base_ci", lambda req, cfg=None, api=None: None)
    q.info = info
    q.report = lambda: eph.write(q.root, {
        "name": "eph-task-prior-1", "job": "task", "item": "it-1", "repo": "o/n", "forge": "github",
        "pr": 41, "state": eph.DONE, "spawned_at": 1.0, "ended_at": 2.0,
        "result": {"verdict": "done", "cause": "report", "summary": "s"},
        "end_publication": {"state": "published", "head": head, "pr": 41}})
    with eph.lock(q.root):          # so that every request here would queue
        eph.set_pool(q.root, actor="boss", now=time.time(), paused=True)
    return q


def _resume(root):
    with eph.lock(root):
        eph.set_pool(root, actor="boss", now=time.time(), paused=False)


@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
def test_a_done_head_is_refused_at_the_request_and_in_the_dry_run(pull, capsys, extra):
    pull.report()
    assert _task(pull.root, "it-1", "--pr", "41", *extra) == cli.REFUSED
    said = capsys.readouterr()
    assert "eph-task-prior-1 reported done" in said.err and "--despite-done REASON" in said.err
    assert "would queue" not in said.out and eph.tickets(pull.root) == []


def test_the_option_queues_it_and_travels_with_the_ticket(pull):
    pull.report()
    assert _task(pull.root, "it-1", "--pr", "41", "--despite-done", "second pass") == cli.OK
    assert _one(pull.root)["preflight_overrides"] == {"done": "second pass"}


def test_a_proven_conflict_lifts_the_refusal_and_the_job_record_says_so(pull):
    pull.report()
    pull.info.update(mergeable=False, mergeable_state="dirty")
    assert _task(pull.root, "it-1", "--pr", "41") == cli.OK
    _resume(pull.root)
    assert _st(pull.root, "--drain") == cli.OK
    (job,) = eph.live(pull.root)
    assert job["lifted_by_conflict"] == {"job": "eph-task-prior-1", "repo": "o/n", "pr": 41,
                                         "head": pull.head}


def test_a_conflict_of_another_head_proves_nothing():
    dirty = {"mergeable": False, "mergeable_state": "dirty", "head": {"sha": "b" * 40}}
    rec = {"repo": "o/n", "pr": 41}
    assert cli._spawn_base_conflict(rec, HEAD, lambda _p: dirty) is None
    assert cli._spawn_base_conflict(rec, "b" * 40, lambda _p: dirty) is True


def test_unknown_mergeability_does_not_lift_it(pull, capsys):
    pull.report()
    pull.info.update(mergeable=None, mergeable_state="unknown")
    assert _task(pull.root, "it-1", "--pr", "41") == cli.REFUSED
    assert "mergeability UNKNOWN" in capsys.readouterr().err and eph.tickets(pull.root) == []


def test_a_report_that_arrives_while_the_ticket_waits_still_stops_the_launch(pull):
    assert _task(pull.root, "it-1", "--pr", "41", "--summary", BRIEF) == cli.OK
    pull.report()
    _resume(pull.root)
    assert _st(pull.root, "--drain") == cli.REFUSED
    assert pull.launched == [] and eph.tickets(pull.root) == []
    (gone,) = eph.dropped(pull.root, time.time())
    (told,) = pull.notices
    assert "reported done" in gone["reason"] and "reported done" not in told
    assert "startup failed" in told and str(eph.kept_path(pull.root, gone["id"])) in told
    assert f"st agent spawn --requeue {gone['id']}" in told


def test_an_unread_answer_at_launch_keeps_the_ticket(pull):
    assert _task(pull.root, "it-1", "--pr", "41") == cli.OK
    pull.info["down"] = True
    _resume(pull.root)
    assert _st(pull.root, "--drain") == cli.OK
    assert "binding refused" in _one(pull.root)["held"] and eph.live(pull.root) == []
    log = eph.ledger_dir(pull.root) / "spawn-attempts.jsonl"
    assert json.loads(log.read_text().splitlines()[-1])["disposition"] == "requeued"
    del pull.info["down"]
    _due(pull.root)
    assert _st(pull.root, "--drain") == cli.OK and len(pull.launched) == 1


def test_a_head_that_cannot_be_fetched_at_launch_keeps_the_ticket(pull):
    pull.info["head"]["sha"] = HEAD                 # the forge names it, git cannot get it
    assert _task(pull.root, "it-1", "--pr", "41") == cli.OK
    _resume(pull.root)
    _st(pull.root, "--drain")
    kept = _one(pull.root)
    assert "approved head unavailable" in kept["held"] and eph.on_hold(kept, time.time())
    assert eph.records(pull.root) == [] and eph.dropped(pull.root, time.time()) == []


def test_a_closed_pull_request_is_refused_at_the_request_but_an_unread_one_is_queued(pull, capsys):
    pull.info["down"] = True
    assert _task(pull.root, "it-1", "--pr", "41") == cli.OK
    assert "the launch checks the pull request again" in capsys.readouterr().err
    del pull.info["down"]
    pull.info["state"] = "closed"
    assert _task(pull.root, "it-2", "--pr", "41") == cli.REFUSED
    assert [t["item"] for t in eph.tickets(pull.root)] == ["it-1"]


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["gh", "api"], 60),
                                   subprocess.SubprocessError("no answer")])
def test_a_resumed_pull_request_nobody_could_read_is_queued_and_then_kept(pull, monkeypatch, capsys, error):
    # Nobody named the PR: it is the one the item's last job published.
    eph.write(pull.root, {
        "name": "eph-task-prior-1", "job": "task", "item": "it-1", "repo": "o/n", "forge": "github",
        "state": eph.DONE, "spawned_at": 1.0, "ended_at": 2.0,
        "result": {"verdict": "failed", "cause": "report", "summary": "s"},
        "publication": {"verified": True, "pr": 41, "head": pull.head}})
    answer, down = cli._spawn_api({}), [True]

    def api(path, *a, **k):
        if down and path == "repos/o/n/pulls/41":
            raise error
        return answer(path, *a, **k)
    monkeypatch.setattr(cli, "_spawn_api", lambda rec, cfg=None: api)
    assert _task(pull.root, "it-1") == cli.OK
    assert "the launch checks the pull request again" in capsys.readouterr().err
    asked = _one(pull.root)
    _resume(pull.root)
    # At launch an unread PR is no crash of st: the drain ends well and hands over to nobody.
    pull.kicks.clear()
    assert _st(pull.root, "--drain") == cli.OK
    kept = _one(pull.root)
    assert "binding refused" in kept["held"] and kept.get("recoveries", 0) == 0
    assert (kept["id"], kept["enqueued_at"]) == (asked["id"], asked["enqueued_at"])
    assert pull.launched == [] and eph.live(pull.root) == [] and pull.kicks == []
    assert eph.dropped(pull.root, time.time()) == []
    down.clear()
    _due(pull.root)
    assert _st(pull.root, "--drain") == cli.OK
    (job,) = eph.live(pull.root)
    assert (job["pr"], job["resumed_from"]) == (41, "eph-task-prior-1")


@pytest.fixture
def slow(pull, monkeypatch):
    """Pull requests 41 and 42 behind the real reader. While `slow.down`, every
    read runs into the time limit of `gh api`, the first one (which repository
    is this?) included: a fixture that failed that one with RuntimeError hid
    that a timeout there never reached the handling of the pull request read."""
    pull.down, pull.reads = True, []

    def gh(path, *_a):
        pull.reads.append(path)
        if pull.down:
            raise subprocess.TimeoutExpired(["gh", "api", path], 60)
        if path == "repos/o/n":
            return {"full_name": "o/n", "default_branch": "main"}
        for number in (41, 42):
            if path == f"repos/o/n/pulls/{number}":
                return dict(pull.info, number=number,
                            head=dict(pull.info["head"], ref=f"wt/x{number}"))
            if path.startswith((f"repos/o/n/pulls/{number}/", f"repos/o/n/issues/{number}/")):
                return []
        raise RuntimeError("offline fixture")
    monkeypatch.setattr(cli, "_gh_json", gh)
    monkeypatch.setattr(cli, "_spawn_api", SPAWN_API)
    return pull


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["gh", "api"], 60),
                                   subprocess.SubprocessError("no answer")])
def test_a_slow_forge_leaves_the_repository_as_it_was_given(monkeypatch, capsys, error):
    def gh(*_a):
        raise error
    monkeypatch.setattr(cli, "_gh_json", gh)
    assert cli._spawn_canonical_repo("o/n") == "o/n"
    assert "could not confirm --repo o/n" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
def test_a_request_while_the_forge_times_out_is_queued_without_a_traceback(slow, capsys, extra):
    assert _task(slow.root, "it-1", "--pr", "41", *extra) == cli.OK
    said = capsys.readouterr()
    assert slow.reads[0] == "repos/o/n" and "could not confirm --repo o/n" in said.err
    assert "the launch checks the pull request again" in said.err and "Traceback" not in said.err
    assert [t["pr"] for t in eph.tickets(slow.root)] == ([] if extra else [41])


def test_two_tickets_outlast_a_forge_that_times_out_again_and_again(slow, capsys):
    (slow.root / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 2\nunattended = false\nrequire_verified_identity = true\n"
        "recruit = false\n")
    asked = [_queue(slow.root, "it-1", pr=41), _queue(slow.root, "it-2", pr=42)]
    _resume(slow.root)
    slow.kicks.clear()
    for _ in range(4):               # the second crash in a row used to drop a ticket
        slow.reads.clear()
        assert _st(slow.root, "--drain") == cli.OK
        assert {"repos/o/n", "repos/o/n/pulls/41", "repos/o/n/pulls/42"} <= set(slow.reads)
        kept = {t["id"]: t for t in eph.tickets(slow.root)}
        assert ({(t["id"], t["enqueued_at"]) for t in kept.values()}
                == {(t["id"], t["enqueued_at"]) for t in asked})
        for t in kept.values():
            assert "binding refused" in t["held"] and eph.on_hold(t, time.time())
            assert t.get("recoveries", 0) == 0
        assert slow.launched == [] and eph.live(slow.root) == [] and slow.kicks == []
        # Inside the interval a drain reads nothing about them.
        slow.reads.clear()
        assert _st(slow.root, "--drain") == cli.OK and slow.reads == []
        _due(slow.root)
    assert eph.dropped(slow.root, time.time()) == [] and slow.notices == []
    slow.down = False
    assert _st(slow.root, "--drain") == cli.OK
    assert {(j["item"], j["pr"]) for j in eph.live(slow.root)} == {("it-1", 41), ("it-2", 42)}
    assert eph.tickets(slow.root) == [] and "Traceback" not in capsys.readouterr().err


def test_an_approved_head_in_conflict_still_gets_its_job(pull, monkeypatch):
    monkeypatch.setattr(cli, "_spawn_task_approval", lambda *a: True)
    rec = {"repo": "o/n", "pr": 41, "forge": "github"}
    with pytest.raises(eph.Refused, match="approved head"):
        cli._spawn_task_publication_binding(rec, task_args=SimpleNamespace())
    pull.info.update(mergeable=False, mergeable_state="dirty")
    cli._spawn_task_publication_binding(rec, task_args=SimpleNamespace())
    assert rec["lifted_by_conflict"] == {"repo": "o/n", "pr": 41, "head": pull.head}


@pytest.mark.parametrize("error,passes", [
    (GitHubError("GET", "p", 1, 502, ""), True), (GitHubError("GET", "p", 1, 404, ""), False),
    (RuntimeError("gh api p failed: Not Found (HTTP 404)"), False), (OSError("no route"), True),
    (RuntimeError("gh api p failed: API rate limit exceeded (HTTP 403)"), True),
    (RuntimeError("gh api p failed: forbidden (HTTP 403)"), False),
    (ValueError("forge lifecycle requires SHANTY_FORGE_URL"), False)])
def test_only_an_outage_passes(error, passes):
    assert isinstance(task_publication.read_refusal(error), eph.Passing) is passes


# --- a red default branch -------------------------------------------------------------

def test_a_red_base_keeps_the_ticket_and_lets_others_pass(q, monkeypatch, capsys):
    _forge(monkeypatch, [("unit", "FAILURE")])
    red, same = _queue(q.root), _queue(q.root, "it-2")
    _queue(q.root, "it-3", priority=2, preflight_overrides={"red-base": "a doc"})
    reads = []
    monkeypatch.setattr(cli, "_spawn_base_ci",
                        lambda req, real=cli._spawn_base_ci, **kw: reads.append(req.item) or real(req, **kw))
    assert _st(q.root, "--drain") == cli.OK
    assert [r["item"] for r in eph.live(q.root)] == ["it-3"] and q.notices == []
    kept = {t["id"]: t for t in eph.tickets(q.root)}
    assert set(kept) == {red["id"], same["id"]} and "it-2" not in reads     # one read for both
    for t in kept.values():
        assert t["held"] == f"o/n main is red at {BASE[:12]}: unit" and t["state"] == eph.QUEUED
        assert 0 < t["not_before"] - time.time() <= eph.HOLD_RETRY_S
        assert t["enqueued_at"] <= time.time() and t.get("recoveries", 0) == 0
    # Before the interval nothing is read again, whatever starts a drain.
    reads.clear()
    assert _st(q.root, "--stop", eph.live(q.root)[0]["name"]) == cli.OK
    assert _st(q.root, "--drain") == cli.OK and reads == []
    capsys.readouterr()
    assert _st(q.root, "--pool", "status") == cli.OK
    shown = capsys.readouterr().out
    assert "0/1 slot(s) live" in shown and "2 of them kept for a passing reason" in shown
    assert "KEPT, next try after" in shown and "main is red" in shown
    # A new result on main.
    _forge(monkeypatch, [("unit", "SUCCESS")])
    _due(q.root)
    assert _st(q.root, "--drain") == cli.OK
    (job,) = eph.live(q.root)
    assert job["ticket"] == red["id"]
    assert "held" not in job.get("relaunch", {})


def test_a_kept_ticket_takes_no_slot_from_recruitment(q):
    policy = eph.pooled(cli.config.load_or_default(q.root)[0].ephemeral, eph.pool_state(q.root))
    ticket = _queue(q.root)
    assert recruit.free_slots(q.root, policy) == 0
    with eph.lock(q.root):
        eph.release(q.root, ticket["id"], held="main is red", not_before=time.time() + 60)
    assert recruit.free_slots(q.root, policy) == 1
    _due(q.root)
    assert recruit.free_slots(q.root, policy) == 0


def test_a_read_only_job_needs_no_green_base(q, monkeypatch, capsys):
    _forge(monkeypatch, [("unit", "FAILURE")])
    assert _task(q.root, "it-1", "--dry-run") == cli.REFUSED      # the dry run says so too
    assert "main is red" in capsys.readouterr().err
    assert _task(q.root, "it-1", "--harness", "claude", "--read-only", "--summary", "look") == cli.OK
    assert "main is red" not in capsys.readouterr().err and len(q.launched) == 1


def test_tend_starts_a_drain_for_a_kept_ticket_only_when_it_is_due(q):
    ticket = _queue(q.root)
    with eph.lock(q.root):
        eph.release(q.root, ticket["id"], held="main is red", not_before=time.time() + 60)
    a = SimpleNamespace(root=q.root)
    assert cli._spawn_disk_kick(a) == [] and q.kicks == []
    _due(q.root)
    assert cli._spawn_disk_kick(a) and q.kicks == [q.root]


# --- the governor's answers -------------------------------------------------------------

@pytest.mark.parametrize("answer,kept", [
    (spawn_preflight.GovernorHold("governor: FULL STOP"), True),
    (eph.PassingText("governor admission could not be established (OSError)"), True),
    (spawn_preflight.GovernorExclusion("governor: this harness does no reviews"), False),
    ("account governor unconfigured for claude", False)])
def test_a_governor_answer_keeps_the_ticket_only_while_it_can_change(q, monkeypatch, answer, kept):
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda *a: answer)
    _queue(q.root)
    _st(q.root, "--drain")
    assert q.launched == [] and eph.records(q.root) == []
    assert [t["held"] for t in eph.tickets(q.root)] == ([str(answer)] if kept else [])
    assert len(eph.dropped(q.root, time.time())) == (0 if kept else 1)


def _usage(monkeypatch, **verdict):
    """The real admission over a usage reading, for items that are all P2."""
    monkeypatch.setattr(cli, "_account_launch_refusal", lambda *a: "")
    monkeypatch.setattr(cli, "_governors", lambda a: (cli.config.load_or_default(a.root)[0], {"base": object()}))
    said = governor.Verdict(reading=governor.Reading(source="test"), **verdict)
    monkeypatch.setattr(cli, "_governor_for", lambda *a: (
        "base", SimpleNamespace(evaluate=lambda **kw: said), None))

    def read(a, item):
        a._spawn_item_snapshot = SimpleNamespace(id=item, priority=2)
        return ""
    monkeypatch.setattr(cli, "_spawn_item_context", read)


def _review(root, item):
    ticket = eph.ticket_for(eph.Request("review", item, repo="o/n", pr=7), harness="claude",
                            priority=3, requester="boss", now=time.time())
    with eph.lock(root):
        eph.enqueue(root, ticket)
    return ticket


FLOOR = governor.Tier(at=50, min_priority=1)
STOP = governor.Tier(at=95, action=governor.DRAIN)


def test_a_priority_floor_holds_its_task_and_not_the_review_behind_it(q, monkeypatch):
    _usage(monkeypatch, pct=60.0, tier=FLOOR, engaged=(FLOOR,))
    tasks = [_queue(q.root, "it-1", priority=2), _queue(q.root, "it-2", priority=2)]
    review = _review(q.root, "it-3")
    assert _st(q.root, "--drain") == cli.OK                 # one drain, one harness, one free slot
    (job,) = eph.live(q.root)
    assert (job["job"], job["ticket"], job["harness"]) == ("review", review["id"], "claude")
    kept = {t["id"]: t for t in eph.tickets(q.root)}
    # Each task was asked and holds only itself, so the next drain does not start with it again.
    assert set(kept) == {t["id"] for t in tasks}
    assert all("50% tier" in t["held"] and t["not_before"] > time.time() for t in kept.values())
    assert eph.dropped(q.root, time.time()) == []


@pytest.mark.parametrize("verdict,says", [
    (dict(pct=96.0, tier=STOP, engaged=(FLOOR, STOP)), "FULL STOP"),
    (dict(signal_lost=True, frozen=True, why="no reading"), "FROZEN")])
def test_a_full_stop_or_a_freeze_still_holds_the_whole_lane(q, monkeypatch, verdict, says):
    _usage(monkeypatch, **verdict)
    task, review = _queue(q.root, "it-1", priority=2), _review(q.root, "it-3")
    assert _st(q.root, "--drain") == cli.OK
    assert q.launched == [] and eph.live(q.root) == []
    kept = {t["id"]: t for t in eph.tickets(q.root)}
    assert set(kept) == {task["id"], review["id"]}
    assert says in kept[task["id"]]["held"] and "held" not in kept[review["id"]]


# --- a crash of st itself ---------------------------------------------------------------

@pytest.fixture
def code(tmp_path, monkeypatch):
    """The directory st runs from, with one module that an update can replace."""
    where = tmp_path / "code"
    where.mkdir()
    (where / "late.py").write_text("old = 1\n")
    monkeypatch.setattr(cli, "_CODE_DIR", where)

    def update():
        (where / "new").write_text("new = 1\n# a longer file\n")
        os.replace(where / "new", where / "late.py")
    return update


def _crash_on(monkeypatch, item, before=lambda: None):
    real = cli._spawn_item_context

    def read(a, got):
        if got == item:
            before()
            raise ImportError("cannot import name 'late'")
        return real(a, got)
    monkeypatch.setattr(cli, "_spawn_item_context", read)
    return lambda: monkeypatch.setattr(cli, "_spawn_item_context", real)


def test_a_crash_keeps_the_ticket_and_ends_the_drain(q, code, monkeypatch, capsys):
    bad, good = _queue(q.root, "it-bad"), _queue(q.root, "it-good", priority=3)
    _crash_on(monkeypatch, "it-bad")
    assert _st(q.root, "--drain") == cli.CANNOT_TELL
    assert q.launched == [] and q.kicks == [q.root]          # nobody else in this process
    kept = {t["id"]: t for t in eph.tickets(q.root)}
    assert "launch crashed: ImportError" in kept[bad["id"]]["held"] and "held" not in kept[good["id"]]
    assert "one more try by a fresh process" in capsys.readouterr().err
    assert _st(q.root, "--drain") == cli.OK                  # the fresh process
    assert [c["item"] for c in eph.live(q.root)] == ["it-good"] and _one(q.root)["id"] == bad["id"]
    assert _st(q.root, "--stop", eph.live(q.root)[0]["name"]) == cli.OK
    _due(q.root)
    assert _st(q.root, "--drain") == cli.CANNOT_TELL
    (gone,) = eph.dropped(q.root, time.time())
    assert gone["id"] == bad["id"] and "second crash in a row" in gone["reason"] and gone["lost"]
    assert f"--requeue {bad['id']}" in q.notices[-1]


def test_a_clean_answer_between_two_crashes_starts_the_count_again(q, code, monkeypatch):
    _queue(q.root)
    repair = _crash_on(monkeypatch, "it-1")
    _st(q.root, "--drain")
    assert _one(q.root)["recoveries"] == 1
    repair()
    monkeypatch.setattr(cli, "_spawn_governor_refusal", lambda *a: spawn_preflight.GovernorHold("tier"))
    _due(q.root)
    _st(q.root, "--drain")
    assert _one(q.root)["recoveries"] == 0
    _crash_on(monkeypatch, "it-1")
    _due(q.root)
    _st(q.root, "--drain")
    assert _one(q.root)["recoveries"] == 1 and eph.dropped(q.root, time.time()) == []


def test_an_update_under_a_running_drain_loses_nothing(q, code, monkeypatch, capsys):
    (q.root / "shantytown.toml").write_text(
        "[ephemeral]\nmax_agents = 2\nunattended = false\nrequire_verified_identity = true\n"
        "recruit = false\n")
    _queue(q.root, "it-1"), _queue(q.root, "it-2")
    # The update lands between the start of the drain and a module it loads late.
    repair = _crash_on(monkeypatch, "it-1", before=code)
    assert _st(q.root, "--drain") == cli.CANNOT_TELL
    assert q.launched == [] and len(eph.tickets(q.root)) == 2 and len(q.kicks) == 1
    repair()
    assert _st(q.root, "--drain") == cli.OK                  # no wait: this one has the new code
    assert {j["item"] for j in eph.live(q.root)} == {"it-1", "it-2"} and eph.tickets(q.root) == []


def test_a_drain_older_than_the_code_takes_no_ticket(q, code, monkeypatch, capsys):
    _queue(q.root)
    monkeypatch.setattr(cli, "_sweep_alert_tickets", lambda a: code())   # after the drain began
    assert _st(q.root, "--drain") == cli.OK
    assert q.launched == [] and _one(q.root)["state"] == eph.QUEUED and q.kicks == [q.root]
    assert "st was updated" in capsys.readouterr().err
    monkeypatch.setattr(cli, "_sweep_alert_tickets", lambda a: None)
    assert _st(q.root, "--drain") == cli.OK and len(q.launched) == 1


def test_an_apply_is_never_kept():
    assert cli._spawn_keeps({"job": "task"}) and not cli._spawn_keeps({"job": "apply"})


# --- one command queues a dropped ticket again --------------------------------------------

def _dropped(root, **fields):
    ticket = _queue(root, **fields)
    with eph.lock(root):
        eph.drop(root, ticket["id"], "fixture", time.time())
    return ticket["id"]


def test_requeue_carries_the_text_and_the_earlier_overrides(q, monkeypatch):
    from shantytown.protocols import WorkItem

    def context(a, item):
        a._spawn_item_snapshot = WorkItem(item, priority=1)
        return "context"

    monkeypatch.setattr(cli, "_spawn_item_context", context)
    tid = _dropped(q.root, task_brief=BRIEF, despite_blocker="known", hold=True,
                   preflight_overrides={"red-base": "a doc"})
    with eph.lock(q.root):
        eph.set_pool(q.root, actor="boss", now=time.time(), paused=True)
    assert _st(q.root, "--requeue", tid, "--dry-run") == cli.OK
    assert eph.tickets(q.root) == []
    assert _st(q.root, "--requeue", tid, "--despite-done", "second pass") == cli.OK
    new = _one(q.root)
    assert new["id"] != tid and (new["task_brief"], new["priority"], new["hold"]) == (BRIEF, 1, True)
    assert new["preflight_overrides"] == {"red-base": "a doc", "done": "second pass"}
    assert new["despite_blocker"] == "known"
    assert "queued again since" in eph.render_dropped(eph.dropped(q.root, time.time()), time.time())[0]
    assert _st(q.root, "--requeue", tid) == cli.REFUSED and len(eph.tickets(q.root)) == 1


def test_requeue_runs_the_checks_of_a_new_request(q, monkeypatch, capsys):
    tid = _dropped(q.root)
    _forge(monkeypatch, [("unit", "FAILURE")])
    assert _st(q.root, "--requeue", tid) == cli.REFUSED
    assert "main is red" in capsys.readouterr().err
    _forge(monkeypatch, [("unit", "SUCCESS")])
    assert _st(q.root, "--requeue", tid) == cli.OK and len(q.launched) == 1   # not marked by the refusal


@pytest.mark.parametrize("outcome", [cli.REFUSED, cli.OK])
@pytest.mark.parametrize("mask", [0o022, 0o002])
def test_requeue_finishes_its_claim_after_incident_retry(q, monkeypatch, outcome, mask):
    from shantytown import startup_alert

    ticket = _queue(q.root)
    tid = ticket["id"]
    with monkeypatch.context() as patch, eph.lock(q.root):
        patch.setattr(startup_alert, "stage", lambda *_: None)
        eph.drop(q.root, tid, "private", time.time(), refused=True)
    path = eph.kept_path(q.root, tid)

    def spawn(ns):
        startup_alert.retry_drop(q.root, ticket)
        return outcome

    monkeypatch.setattr(cli, "_cmd_spawn", spawn)
    args = SimpleNamespace(root=q.root, requeue=tid, dry_run=False)
    old = os.umask(mask)
    try:
        assert cli._spawn_requeue(args, "first") == outcome
    finally:
        os.umask(old)
    saved = eph._read_record(q.root, path, trusted=True)
    assert "startup_retry" not in saved and "requeue_claim" not in saved
    assert len(list(startup_alert.directory(q.root).glob("*.json"))) == 1
    if outcome == cli.REFUSED:
        assert cli._spawn_requeue(args, "second") == cli.REFUSED
    else:
        with pytest.raises(eph.Refused, match="already queued"):
            cli._spawn_requeue(args, "second")


def test_requeue_claim_excludes_a_second_caller(q, monkeypatch):
    tid = _dropped(q.root)
    started, release = Event(), Event()

    def spawn(ns):
        assert not started.is_set()
        started.set()
        assert release.wait(10)
        return cli.OK

    monkeypatch.setattr(cli, "_cmd_spawn", spawn)
    args = SimpleNamespace(root=q.root, requeue=tid, dry_run=False)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(cli._spawn_requeue, args, "first")
        try:
            assert started.wait(10)
            claim = json.loads(eph.kept_path(q.root, tid).read_text())["requeue_claim"]
            assert claim["caller"] == "first" and claim["at"] > 0
            with pytest.raises(eph.Refused, match="claimed"):
                cli._spawn_requeue(args, "second")
        finally:
            release.set()
        assert first.result() == cli.OK


def test_crash_after_queueing_leaves_the_claim(q, monkeypatch, capsys):
    tid = _dropped(q.root)
    with eph.lock(q.root):
        eph.set_pool(q.root, actor="boss", now=time.time(), paused=True)
    spawn = cli._cmd_spawn

    def crash(ns):
        assert spawn(ns) == cli.OK
        raise RuntimeError("after admission")

    with monkeypatch.context() as patch:
        patch.setattr(cli, "_cmd_spawn", crash)
        with pytest.raises(RuntimeError, match="after admission"):
            cli._spawn_requeue(SimpleNamespace(root=q.root, requeue=tid, dry_run=False), "boss")
    new = _one(q.root)
    assert _st(q.root, "--requeue", tid) == cli.REFUSED
    err = capsys.readouterr().err
    assert "outcome unknown" in err and "st agent spawn --list" in err
    assert _one(q.root)["id"] == new["id"]


def test_requeue_does_not_carry_root_or_suggest_repeating_it(q, monkeypatch):
    ticket = _queue(q.root)
    tid = ticket["id"]
    with eph.lock(q.root):
        eph._put(q.root, dict(ticket, allow_root="unverified reason"))
    _st(q.root, "--drain")
    notice = q.notices[-1]
    (gone,) = eph.dropped(q.root, time.time())
    assert "no record" in gone["reason"] and "no record" not in notice
    assert "startup failed" in notice and f"--requeue {tid}" in notice
    assert "the ticket asked for root; the administrator decides that again" in notice.lower()
    assert "--allow-root" not in notice and "unverified reason" not in notice
    asked = []
    monkeypatch.setattr(cli, "_cmd_spawn", lambda a: asked.append(a) or cli.REFUSED)
    cli._spawn_requeue(SimpleNamespace(root=q.root, requeue=tid, dry_run=False), "boss")
    assert asked[0].allow_root is None


@pytest.mark.parametrize("tid", ["q-000000000000", "../boss"])
def test_requeue_refuses_what_was_never_dropped(q, tid):
    assert _st(q.root, "--requeue", tid) == cli.REFUSED
    assert q.launched == []
