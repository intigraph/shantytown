"""An ended start ticket that nothing replaced is STRANDED, UNKNOWN, or resolved."""
import json
from types import SimpleNamespace

import pytest

from shantytown import cli, config, ephemeral as eph, governor_metrics, lost_starts as ls
from shantytown import peer_items, stranded_starts as ss
from shantytown.events import FilesEvents

NOW = 1_790_000_000.0
HOUR = 3600
APPROVED = ("launch refused: o/n#7 has an approved head 93f4eb963691; nothing launched. "
            "For deliberate follow-up work pass --despite-landed REASON")
DONE = ("launch refused: it-1: eph-task-aaa111 reported done on o/n#7 at head "
        "93f4eb9636910000000000000000000000000000, and the PR is still open at that head "
        "(CI not red, no changes-requested review since). Review or merge the PR, or re-run "
        "with: --despite-done REASON")
RED = ("launch refused: o/n main is red at a1e9185cf2bd: test (3.11). Fix the base, or, for "
       "work that does not need green CI, re-run with: --despite-red-base REASON")
LIMIT = "launch refused: seven_day 100% · weekly limit; no account-governor override"
EXPIRED = "launch refused: job deadline expired"
HELD = ("launch refused: it-1 already has a task job: eph-task-ddd444 (live); nothing was "
        "launched or queued. Wait for it to end, or pass --despite-live REASON")


@pytest.fixture
def root(tmp_path):
    root = tmp_path / ".shanty"
    (root / "crew").mkdir(parents=True)
    for name, role in (("boss", "administrator"), ("lead1", "lead")):
        (root / "crew" / f"{name}.json").write_text(json.dumps({"role": role, "pane": f"st-{name}"}))
    (root / "shantytown.toml").write_text('[operator]\nname = "operator"\n')
    eph.queue_dir(root).mkdir(parents=True)
    return root


def drop(root, item="it-1", at=NOW - 2 * HOUR, reason=APPROVED, n=1, **extra):
    ticket = {"id": f"q-{n:012x}", "job": "task", "item": item, "repo": "o/n", "pr": 7,
              "priority": 1, "requester": "lead1", "state": "dropped", "dropped_at": at,
              "enqueued_at": at - 60, "reason": reason, **extra}
    place = eph.queue_dir(root) / "dropped"
    place.mkdir(exist_ok=True)
    (place / f"{ticket['id']}.json").write_text(json.dumps(ticket))
    return ticket


def job(root, item="it-1", name="eph-task-abc123", spawned=NOW - HOUR, state=eph.LIVE, **extra):
    rec = {"name": name, "item": item, "job": "task", "harness": "codex", "attempt": 1,
           "spawned_at": spawned, "state": state, "spawned_by": "lead1", **extra}
    eph.write(root, rec)
    return rec


def ended(cause, at, verdict="done"):
    return dict(state=eph.DONE, ended_at=at,
                result={"verdict": verdict, "cause": cause, "summary": "", "at": at})


def board(root, *rows, at=NOW - 300):
    ls.save_board(root, [dict({"status": "open", "priority": 1, "labels": [],
                               "dependency_count": 0}, **row) for row in rows], now=at)


def gh(state="OPEN", head="93f4eb9636910000000000000000000000000000", armed=False, code=0):
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        out = json.dumps({"state": state, "headRefOid": head,
                          "autoMergeRequest": {"enabledAt": "x"} if armed else None})
        return SimpleNamespace(returncode=code, stdout=out if not code else "", stderr="")
    run.calls = calls
    return run


def judged(root, run=None, now=NOW):
    result = ss.evaluate(root, now=now, run=run or gh())
    return {r["item"]: r["state"] for r in result["tickets"]}, result


# --- each class, stranded and resolved ------------------------------------------------

@pytest.mark.parametrize("reason, kind, step", [
    (APPROVED, "approved-head", "arm auto-merge or merge o/n#7 at exact head 93f4eb963691"),
    (DONE, "done-head", "review or merge o/n#7"),
    (RED, "red-base", "fix the base, or requeue with --despite-red-base REASON"),
    (LIMIT, "limit", "requeue after the limit resets"),
    (EXPIRED, "expired", "requeue"),
])
def test_each_refusal_class_is_stranded_with_its_next_step(root, reason, kind, step):
    board(root, {"id": "it-1"})
    drop(root, reason=reason)
    states, result = judged(root)
    assert states == {"it-1": "stranded"}
    (row,) = result["tickets"]
    assert (row["ticket"], row["class"], row["next"]) == ("q-000000000001", kind, step)
    (line,) = ss.render(result)
    assert line == f"q-000000000001  it-1  2h  {kind}  STRANDED  next: {step}"


@pytest.mark.parametrize("reason", [APPROVED, DONE, RED, LIMIT, EXPIRED])
def test_each_refusal_class_is_resolved_by_a_later_job(root, reason):
    board(root, {"id": "it-1"})
    drop(root, reason=reason)
    job(root, spawned=NOW - HOUR)
    assert judged(root)[0] == {}


def test_a_crashed_launch_is_stranded_until_it_starts_again(root):
    board(root, {"id": "it-1"})
    job(root, name="eph-task-eee555", spawned=NOW - 2 * HOUR,
        **ended("launch failed", NOW - 2 * HOUR, "failed"))
    states, result = judged(root)
    assert states == {"it-1": "stranded"}
    assert result["tickets"][0]["next"] == "requeue; the launch failed"


# --- the pull request the refusal names ------------------------------------------------

@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_a_merged_or_closed_named_pull_request_resolves(root, state):
    board(root, {"id": "it-1"})
    drop(root, reason=APPROVED)
    run = gh(state=state)
    assert judged(root, run)[0] == {}
    assert run.calls == [["gh", "pr", "view", "7", "--repo", "o/n", "--json",
                          "state,headRefOid,autoMergeRequest"]]


def test_auto_merge_armed_at_the_named_head_resolves_and_at_another_head_does_not(root):
    board(root, {"id": "it-1"})
    drop(root, reason=APPROVED)
    assert judged(root, gh(armed=True))[0] == {}
    assert judged(root, gh(armed=True, head="0" * 40))[0] == {"it-1": "stranded"}


def test_a_failed_forge_read_is_unknown_never_resolved(root):
    board(root, {"id": "it-1"})
    drop(root, reason=APPROVED)
    states, result = judged(root, gh(code=1))
    assert states == {"it-1": "unknown"}
    assert result["tickets"][0]["why"] == ["o/n#7 read failed (ValueError)"]
    assert "UNKNOWN (o/n#7 read failed (ValueError))" in ss.render(result)[0]


def test_pull_requests_past_the_pass_budget_are_unknown_and_each_is_read_once(root):
    board(root, {"id": "it-1"}, {"id": "it-2"}, {"id": "it-3"})
    drop(root, reason=APPROVED)
    drop(root, item="it-2", reason=APPROVED, n=2)
    drop(root, item="it-3", reason=APPROVED.replace("o/n#7", "o/n#8"), n=3)
    run = gh()
    result = ss.evaluate(root, now=NOW, run=run, reads=1)
    assert len(run.calls) == 1
    assert sorted(r["state"] for r in result["tickets"]) == ["stranded", "stranded", "unknown"]


def test_the_pull_request_read_longest_ago_comes_first(root):
    """The same first twenty had every read of every pass; the others stayed UNKNOWN."""
    ids = [f"it-{n}" for n in range(45)]
    board(root, *({"id": i} for i in ids))
    for n, item in enumerate(ids):
        drop(root, item=item, reason=APPROVED.replace("#7", f"#{100 + n}"), n=n)
    run, stranded = gh(), set()
    for turn in range(3):
        result = ss.evaluate(root, now=NOW + 60 * turn, run=run)
        assert len(run.calls) == 20 * (turn + 1)
        stranded |= {r["item"] for r in result["tickets"] if r["state"] == "stranded"}
    assert stranded == set(ids)
    assert len({argv[3] for argv in run.calls[:45]}) == 45


# --- the item -----------------------------------------------------------------------------

def test_a_closed_or_deferred_item_resolves(root):
    board(root, {"id": "it-1", "status": "closed"}, {"id": "it-2", "status": "deferred"})
    drop(root, reason=RED)
    drop(root, item="it-2", reason=RED, n=2)
    assert judged(root)[0] == {}


def test_a_review_dropped_for_a_closed_item_is_no_stranded_start(root):
    """The plain list shows it as merged without review; no start is owed for it."""
    board(root, {"id": "it-1", "status": "closed"})
    drop(root, reason="item it-1 is closed", job="review", head="93f4eb963691")
    assert [r["class"] for r in ls.evaluate(root, now=NOW)["lost"]] == [ls.UNREVIEWED]
    assert judged(root)[0] == {}


def test_an_item_no_listing_covers_is_unknown(root):
    drop(root, reason=RED)
    states, result = judged(root)
    assert states == {"it-1": "unknown"}
    assert result["tickets"][0]["why"] == ["item cannot be read: the last read failed"]
    assert (result["lost"], result["unreadable_starts"]) == (0, 1)


# --- the grace period ------------------------------------------------------------------------

def test_the_grace_period_holds_and_is_a_config_value(root):
    board(root, {"id": "it-1"})
    drop(root, at=NOW - 29 * 60, reason=RED)
    assert judged(root)[0] == {}
    assert judged(root, now=NOW + 120)[0] == {"it-1": "stranded"}
    (root / "shantytown.toml").write_text('[operator]\nname = "operator"\n'
                                          "[ephemeral]\nstranded_grace_minutes = 60\n")
    assert config.load_or_default(root)[0].ephemeral.stranded_grace_minutes == 60
    assert judged(root, now=NOW + 120)[0] == {}


# --- other hosts --------------------------------------------------------------------------

def peers(monkeypatch, starts, unknown=()):
    monkeypatch.setattr(config, "load_or_default",
                        lambda _root: (SimpleNamespace(host_peers={"h2": object()},
                                                       ephemeral=SimpleNamespace(
                                                           stranded_grace_minutes=30)), None))
    monkeypatch.setattr(peer_items, "cached_census", lambda *a, **k: ([], [], [], []))
    monkeypatch.setattr(peer_items, "cached_starts",
                        lambda *a, **k: ([("h2", r) for r in starts], list(unknown)))


def test_a_later_ticket_for_the_item_on_another_host_resolves_the_earlier_one(root, monkeypatch):
    board(root, {"id": "it-1"})
    drop(root, reason=RED)
    peers(monkeypatch, [{"item": "it-1", "started_at": NOW - 3 * HOUR, "done_at": None}])
    assert judged(root)[0] == {"it-1": "stranded"}         # that one came before
    peers(monkeypatch, [{"item": "it-1", "started_at": NOW - HOUR, "done_at": None}])
    assert judged(root)[0] == {}


def test_a_torn_ticket_makes_peer_history_unreadable(root):
    (eph.queue_dir(root) / "q-000000000001.json").write_text("{")
    assert peer_items.start_rows(root, now=NOW) is None


def test_peer_history_expiry_keeps_seen_replacements_and_marks_gaps_unknown(root, monkeypatch):
    board(root, {"id": "it-1"})
    drop(root, reason=RED)
    other = root.parent / "peer"
    eph.queue_dir(other).mkdir(parents=True)
    drop(other, at=NOW - HOUR, reason=RED)
    peers(monkeypatch, peer_items.start_rows(other, now=NOW))
    assert judged(root)[0] == {}

    later = NOW + 2 * eph.DROPPED_VISIBLE_S
    starts = peer_items.start_rows(other, now=later)
    assert starts == []
    peers(monkeypatch, starts)
    drop(root, item="it-2", reason=RED, n=2)
    board(root, {"id": "it-1"}, {"id": "it-2"}, at=later)
    assert judged(root, now=later)[0] == {"it-2": "unknown"}

    drop(root, at=later - HOUR, reason=RED, n=3)
    assert judged(root, now=later)[0]["it-1"] == "stranded"


def test_withdrawal_waiting_for_report_on_unreadable_peer_cannot_tell(root, monkeypatch, capsys):
    board(root, {"id": "it-1"})
    drop(root, reason="withdrawn by x: requeue after other-9 reports")
    monkeypatch.setattr(ls, "_peers", lambda *a: ([], [], ["peer unreadable"]))
    monkeypatch.setattr(ss.time, "time", lambda: NOW)
    argv = ["--root", str(root), "agent", "spawn", "--list", "--stranded", "--json"]
    assert cli.main(argv) == cli.CANNOT_TELL
    ticket, = json.loads(capsys.readouterr().out)["tickets"]
    assert ticket["state"] == "unknown"
    assert "peer unreadable" in ticket["why"][0]


def test_a_host_whose_starts_do_not_read_makes_the_ticket_unknown(root, monkeypatch):
    board(root, {"id": "it-1"})
    drop(root, reason=RED)
    peers(monkeypatch, [], unknown=["h2 (census carries no start list)"])
    states, result = judged(root)
    assert states == {"it-1": "unknown"}
    assert result["tickets"][0]["why"] == [
        "later starts on h2 (census carries no start list) UNKNOWN"]


def test_the_census_carries_every_start_and_an_older_census_is_unknown(root, tmp_path, monkeypatch):
    drop(root, item="it-1", reason=RED)
    job(root, item="it-2", spawned=NOW - HOUR, **ended("report", NOW - 1800))
    job(root, item="it-3", name="eph-task-bbb222", spawned=NOW - HOUR,
        **ended("launch failed", NOW - 1800, "failed"))
    rows = {r["item"]: r for r in peer_items.start_rows(root, now=NOW)}
    assert rows["it-1"] == {"item": "it-1", "started_at": NOW - 2 * HOUR - 60, "done_at": None}
    assert rows["it-2"] == {"item": "it-2", "started_at": NOW - HOUR, "done_at": NOW - 1800}
    assert rows["it-3"] == {"item": "it-3", "started_at": NOW - HOUR, "done_at": None}
    from shantytown import fleet_governor as fg
    census = {"observed_at": NOW, peer_items.STARTS_KEY: list(rows.values())}
    monkeypatch.setattr(peer_items, "_read_census", lambda *a: (census, ""))
    peer = SimpleNamespace(name="h2")
    assert peer_items.cached_starts(root, {"h2": peer}, now=NOW)[0] == [
        ("h2", rows[i]) for i in ("it-1", "it-2", "it-3")]
    census.pop(peer_items.STARTS_KEY)
    assert peer_items.cached_starts(root, {"h2": peer}, now=NOW) == (
        [], ["h2 (census carries no start list)"])
    assert fg.snapshot("h1", {}, [], now=NOW, root=root)[peer_items.STARTS_KEY] is not None


# --- a start refused because a job held the item ------------------------------------------

def test_a_start_refused_for_a_holder_that_ended_without_an_outcome_is_stranded(root, monkeypatch):
    """The holder was another host's queued ticket, and it never ran there either."""
    board(root, {"id": "it-1"})
    drop(root, reason=HELD.replace("job: eph-task-ddd444 (live)",
                                   "job on another host: h2 q-0000000000aa (queued ticket)"))
    held = {"item": "it-1", "started_at": NOW - 3 * HOUR, "done_at": None}
    peers(monkeypatch, [held])
    states, result = judged(root)
    assert states == {"it-1": "stranded"}
    assert result["tickets"][0]["class"] == "live-elsewhere"
    assert result["tickets"][0]["next"] == (
        "the job it waited on ended without an outcome; requeue")
    peers(monkeypatch, [dict(held, done_at=NOW - HOUR)])
    assert judged(root)[0] == {}                           # it ended with its outcome there


def test_a_start_refused_for_a_holder_that_still_works_is_not_listed(root):
    board(root, {"id": "it-1"})
    drop(root, reason=HELD)
    job(root, name="eph-task-ddd444", spawned=NOW - 3 * HOUR, state=eph.LIVE)
    assert judged(root)[0] == {}
    job(root, name="eph-task-ddd444", spawned=NOW - 3 * HOUR, **ended("report", NOW - HOUR))
    assert judged(root)[0] == {}


# --- withdrawn tickets -------------------------------------------------------------------

def test_withdrawn_with_an_unmet_named_condition_waits_and_with_it_met_is_stranded(root):
    board(root, {"id": "demo-q.5"})
    drop(root, item="demo-q.5", reason="withdrawn by lead1: demo-q.6 runs first; "
                                         "requeue after q.6 reports")
    assert judged(root)[0] == {}
    job(root, item="demo-q.6", name="eph-task-fff666", spawned=NOW - 1.5 * HOUR,
        **ended("report", NOW - HOUR))
    states, result = judged(root)
    assert states == {"demo-q.5": "stranded"}
    assert result["tickets"][0]["next"] == "requeue: the condition it was withdrawn for is met"


def test_withdrawn_with_a_condition_st_cannot_read_is_unknown(root):
    board(root, {"id": "it-1"})
    drop(root, reason="withdrawn by lead1: budget at 93%; requeue after reset")
    states, result = judged(root)
    assert states == {"it-1": "unknown"}
    assert result["tickets"][0]["why"] == ["its requeue condition cannot be read"]


def test_withdrawn_without_a_condition_is_stranded_until_something_replaces_it(root):
    board(root, {"id": "it-1"})
    drop(root, reason="withdrawn by lead1: these builds stay on the other host")
    assert judged(root)[0] == {"it-1": "stranded"}


@pytest.mark.parametrize("reason, want", [
    ("withdrawn by x: requeue after q.6 reports", ("report", "demo-q.6")),
    ("withdrawn by x: Requeue by hand when q.6 reports (lead 00:53Z)", ("report", "demo-q.6")),
    ("withdrawn by x: requeue when other-9 reports.", ("report", "other-9")),
    ("withdrawn by x: requeue after reset", ("unreadable", None)),
    ("withdrawn by x: done elsewhere", None),
])
def test_the_requeue_condition_is_read_from_the_reason(reason, want):
    assert ss.requeue_condition(reason, "demo-q.5") == want


# --- the alert, once per ticket ---------------------------------------------------------------

def test_the_alert_fires_once_per_ticket_and_goes_to_whoever_queued_it(root):
    board(root, {"id": "it-1"}, {"id": "it-2"})
    drop(root, reason=RED)
    drop(root, item="it-2", reason=RED, n=2, requester="eph-task-123abc")
    # A job has a crew card while it runs, and none of its own inbox once it ended.
    (root / "crew" / "eph-task-123abc.json").write_text(json.dumps({"role": "worker",
                                                                     "pane": "st-eph"}))
    events = FilesEvents(root / "events")
    sent = []

    def persist(**kw):
        sent.append(kw)
        return events.persist(**kw)
    recipient = cli._spawn_stranded_recipient(SimpleNamespace(root=root))
    for _ in range(3):
        result = ss.evaluate(root, now=NOW, run=gh())
        ss.alert(root, result, recipient=recipient, persist_event=persist, now=NOW)
    assert sorted((m["to"], m["frm"]) for m in sent) == [("boss", "q-000000000002"),
                                                          ("lead1", "q-000000000001")]
    (mine,) = events.pending("lead1")
    assert "ticket q-000000000001 for it-1 (red-base)" in mine.detail
    assert "Next step: fix the base" in mine.detail


def test_an_unknown_ticket_is_not_alerted_and_a_failed_write_is_tried_again(root):
    board(root, {"id": "it-1"})
    drop(root, reason=APPROVED)
    calls = []

    def broken(**kw):
        calls.append(kw)
        raise OSError("disk")
    result = ss.evaluate(root, now=NOW, run=gh(code=1))
    assert ss.alert(root, result, recipient=lambda _r: "lead1", persist_event=broken) == []
    result = ss.evaluate(root, now=NOW, run=gh())
    assert ss.alert(root, result, recipient=lambda _r: "lead1", persist_event=broken) == [
        "q-000000000001 stranded: message to lead1 NOT written (OSError)"]
    assert ss.alert(root, result, recipient=lambda _r: "lead1", persist_event=broken)
    assert len(calls) == 2
    assert ss.alert(root, result, recipient=lambda _r: 1 / 0, persist_event=broken) == [
        "q-000000000001 stranded: recipient UNKNOWN (ZeroDivisionError)"]


# --- the gauge --------------------------------------------------------------------------------

def test_the_gauge_counts_stranded_tickets_by_host_with_the_deployment_prefix(root, monkeypatch):
    assert ss.metrics(root, "h1", now=NOW) == ""            # no judgement: no count
    board(root, {"id": "it-1"}, {"id": "it-2"})
    drop(root, reason=RED)
    drop(root, item="it-2", reason=APPROVED, n=2)
    ss.save(root, ss.evaluate(root, now=NOW, run=gh(code=1)))
    text = ss.metrics(root, "h1", now=NOW + 60)
    assert 'st_eph_stranded_tickets{host="h1"} 1\n' in text
    assert 'st_eph_stranded_oldest_age_seconds{host="h1"} 7260\n' in text
    assert 'st_eph_stranded_unknown_tickets{host="h1"} 1\n' in text
    monkeypatch.setenv("SHANTY_METRICS_PREFIX", "acme")
    assert 'acme_eph_stranded_tickets{host="h1"} 1\n' in ss.metrics(root, "h1", now=NOW)
    monkeypatch.setenv("SHANTY_METRICS_PREFIX", "1bad name")
    assert 'st_eph_stranded_tickets{host="h1"} 1\n' in ss.metrics(root, "h1", now=NOW)
    (ss.directory(root) / "latest.json").write_text("{")
    assert ss.metrics(root, "h1", now=NOW) == (
        "# st_eph_stranded_tickets UNKNOWN (unreadable judgement)\n")


def test_the_governor_push_carries_the_gauge_for_its_own_host(root, monkeypatch):
    board(root, {"id": "it-1"})
    drop(root, reason=RED)
    ss.save(root, ss.evaluate(root, now=NOW, run=gh()))
    pushed = []
    monkeypatch.setattr(governor_metrics, "_push",
                        lambda url, job, instance, body, env=None: pushed.append((job, body)))
    governor_metrics.publish(root, [], now=NOW, url="http://gw", instance="h1")
    assert any('st_eph_stranded_tickets{host="h1"} 1\n' in body for _job, body in pushed)


# --- the command ---------------------------------------------------------------------------------

def test_list_stranded_shows_only_stranded_and_unknown_tickets(root, monkeypatch, capsys):
    board(root, {"id": "it-1"}, {"id": "it-2"}, {"id": "it-3"})
    drop(root, reason=RED)
    drop(root, item="it-2", reason=RED, n=2)
    job(root, item="it-2", spawned=NOW - HOUR)                # replaced
    drop(root, item="it-3", at=NOW - 60, reason=RED, n=3)     # inside its grace period
    monkeypatch.setattr(ss.time, "time", lambda: NOW)
    monkeypatch.setattr(ss, "evaluate", lambda r, _e=ss.evaluate, **k: _e(r, now=NOW, run=gh()))
    assert cli.main(["--root", str(root), "agent", "spawn", "--list", "--stranded"]) == 0
    out = capsys.readouterr().out
    assert out.count("STRANDED") == 1 and "q-000000000001  it-1" in out
    assert cli.main(["--root", str(root), "agent", "spawn", "--list", "--stranded", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [(r["ticket"], r["state"]) for r in data["tickets"]] == [("q-000000000001", "stranded")]


def test_list_stranded_says_so_when_there_is_none(root, capsys, monkeypatch):
    monkeypatch.setattr(ss, "evaluate", lambda r, _e=ss.evaluate, **k: _e(r, now=NOW, run=gh()))
    assert cli.main(["--root", str(root), "agent", "spawn", "--list", "--stranded"]) == 0
    assert "no stranded or UNKNOWN job start tickets (grace 30 min)" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_list_stranded_is_not_ok_when_all_it_has_is_an_unreadable_record(root, capsys, extra):
    place = eph.queue_dir(root) / "dropped"
    place.mkdir()
    (place / "q-00000000000a.json").write_text("{torn")
    argv = ["--root", str(root), "agent", "spawn", "--list", "--stranded", *extra]
    assert cli.main(argv) == cli.CANNOT_TELL
    assert "q-00000000000a" in capsys.readouterr().out


def test_the_reap_pass_judges_alerts_once_and_saves_the_judgement_for_the_gauge(root, monkeypatch):
    board(root, {"id": "it-1"}, at=NOW - 300)
    drop(root, reason=RED)
    monkeypatch.setattr(ss.time, "time", lambda: NOW)
    monkeypatch.setattr(ls.time, "time", lambda: NOW)
    for _ in range(2):
        cli.main(["--root", str(root), "agent", "spawn", "--reap"])
    (told,) = FilesEvents(root / "events").pending("lead1")
    assert told.reason == "ephemeral-stranded-start" and told.item == "it-1"
    assert json.loads((ls.directory(root) / "latest.json").read_text())["lost"]
    assert 'st_eph_stranded_tickets{host="h1"} 1' in ss.metrics(root, "h1", now=NOW)


def test_the_reap_pass_names_a_start_whose_item_cannot_be_read_and_alerts_nobody(
        root, monkeypatch, capsys):
    drop(root, reason=RED)
    monkeypatch.setattr(ss.time, "time", lambda: NOW)
    monkeypatch.setattr(ls.time, "time", lambda: NOW)
    cli.main(["--root", str(root), "agent", "spawn", "--reap"])
    assert "lost starts: 0, starts whose item cannot be read: 1, unreadable records: 0" in (
        "".join(capsys.readouterr()))
    assert FilesEvents(root / "events").pending("lead1") == []
